"""The scheduler: ``python -m collector serve``.

One cycle at startup, then one an hour at minute ``:17`` local time. The loop is
single-threaded, so a cycle can never overlap the next one by construction: the
following slot is only computed after the current cycle has returned. A cycle
that runs longer than an hour therefore *skips* its slots, and every skipped slot
is logged and counted (``garmin_slots_skipped_total``).

``:17`` and not ``:00``: everything else on the box -- cron, scrapers, other
schedulers -- fires on the hour, and the Garmin request has no reason to queue
behind them.

A cycle can also decline to run because another collector job holds the database
lock (a hand-run ``backfill``, say). That is a skipped slot too: it is logged with
the slot time and added to ``garmin_slots_skipped_total``, and the loop simply
waits for the next slot instead of queueing.

Shutdown is a ``threading.Event``: an idle scheduler wakes immediately, a running
cycle sees the flag through the ``should_stop`` hook that ``sync`` and
``normalize`` accept, and stops before the next file. The only step that cannot be
interrupted is one in-flight HTTP request, bounded by ``REQUEST_TIMEOUT_S``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from collections.abc import Sequence
from typing import Any, Callable

__all__ = [
    "DEFAULT_WAIT_CHUNK_S",
    "MorningSchedule",
    "SCHEDULE_MINUTE",
    "ServeStats",
    "Track",
    "WeeklySchedule",
    "count_due",
    "count_morning_ticks",
    "count_slots",
    "count_slots_upto",
    "next_morning_check",
    "next_slot",
    "next_weekly_check",
    "serve",
    "weekly_window_epochs",
    "window_epochs",
]

log = logging.getLogger("collector.serve")

#: Minute of the hour a cycle is due. Deliberately not 0.
SCHEDULE_MINUTE = 17

#: Longest single wait, so ``SIGTERM`` is noticed quickly even while idle.
DEFAULT_WAIT_CHUNK_S = 1.0


def next_slot(now: datetime, *, minute: int = SCHEDULE_MINUTE) -> datetime:
    """The next ``HH:<minute>`` strictly after ``now``, in ``now``'s timezone."""
    slot = now.replace(minute=minute, second=0, microsecond=0)
    while slot <= now:
        slot = (slot + timedelta(hours=1)).replace(minute=minute, second=0, microsecond=0)
    return slot


def count_slots(first: datetime, after: datetime, *, minute: int = SCHEDULE_MINUTE) -> int:
    """How many ``HH:<minute>`` slots fall in ``[first, after)``."""
    total = 0
    slot = first
    while slot < after:
        total += 1
        slot = (slot + timedelta(hours=1)).replace(minute=minute, second=0, microsecond=0)
    return total


def count_slots_upto(first: datetime, until: datetime, *, minute: int = SCHEDULE_MINUTE) -> int:
    """How many ``HH:<minute>`` slots fall in ``[first, until]`` (inclusive).

    Inclusive on purpose: a slot is missed once its time has *arrived* while the
    loop was busy with something else.
    """
    total = 0
    slot = first
    while slot <= until:
        total += 1
        slot = (slot + timedelta(hours=1)).replace(minute=minute, second=0, microsecond=0)
    return total


@dataclass(frozen=True)
class MorningSchedule:
    """When the morning briefing checks run: a local window, every N minutes."""

    window_start: time
    window_end: time
    every_min: int
    zone: Any  # tzinfo; typed loosely so this module stays importable anywhere

    def ticks(self, day: "date") -> list[datetime]:
        """Every check time on ``day``, from ``window_start`` to ``window_end``."""
        start = datetime.combine(day, self.window_start, tzinfo=self.zone)
        end = datetime.combine(day, self.window_end, tzinfo=self.zone)
        ticks: list[datetime] = []
        tick = start
        step = timedelta(minutes=self.every_min)
        # Wall-clock steps: "+ 15 minutes" means 15 minutes on this zone's clock,
        # which is what a morning window is measured in on both sides of a DST
        # change. The window starts at 06:00, so the 02:00 gap never touches it.
        while tick <= end:
            ticks.append(tick)
            tick = tick + step
        return ticks


def count_morning_ticks(first: datetime, until: datetime, schedule: MorningSchedule) -> int:
    """How many checks fall in ``(first, until]``: the ones a long job swallowed."""
    total = 0
    for day_offset in (0, 1):
        day = first.date() + timedelta(days=day_offset)
        for tick in schedule.ticks(day):
            if first < tick <= until:
                total += 1
    return total


def window_epochs(
    local_now: datetime,
    schedule: MorningSchedule,
    *,
    last_briefing: float | None = None,
) -> tuple[float, float]:
    """``(window start, deadline)`` for ``local_now``'s date, as epoch seconds.

    This is the whole answer to "PromQL has no time zones": the collector knows the
    zone (``analysis_config_text.time_zone``), so it publishes both instants and the
    rule compares epoch numbers. 10:45 is 18:45 UTC in PST and 17:45 UTC in PDT, and
    nothing in the rule changes between them.

    One clamp: a briefing sent *before* today's window opened (only possible with
    ``briefing --force``) still counts as today's, so the start is pulled back to it.
    Without that, the rule would fire at 10:45 on a day whose briefing arrived at
    05:00.
    """
    start = datetime.combine(local_now.date(), schedule.window_start, tzinfo=schedule.zone)
    deadline = datetime.combine(local_now.date(), schedule.window_end, tzinfo=schedule.zone)
    start_epoch = start.timestamp()
    if last_briefing is not None:
        midnight = datetime.combine(
            local_now.date(), time(0, 0), tzinfo=schedule.zone
        ).timestamp()
        if midnight <= last_briefing < start_epoch:
            start_epoch = last_briefing
    return start_epoch, deadline.timestamp()


def next_morning_check(now: datetime, schedule: MorningSchedule) -> datetime:
    """The next check strictly after ``now``, or tomorrow's first one."""
    for tick in schedule.ticks(now.date()):
        if tick > now:
            return tick
    return schedule.ticks(now.date() + timedelta(days=1))[0]


@dataclass(frozen=True)
class WeeklySchedule:
    """When the weekly summary checks run: Sunday, a local window, every N minutes."""

    send_at: time
    every_min: int
    window_end: time
    zone: Any  # tzinfo; typed loosely so this module stays importable anywhere

    def ticks(self, day: "date") -> list[datetime]:
        """Every check time on ``day`` -- empty unless it is a Sunday."""
        if day.isoweekday() != 7:
            return []
        start = datetime.combine(day, self.send_at, tzinfo=self.zone)
        end = datetime.combine(day, self.window_end, tzinfo=self.zone)
        ticks: list[datetime] = []
        tick = start
        step = timedelta(minutes=self.every_min)
        # Wall-clock steps, like the morning window: 18:00-21:15 never touches a
        # DST transition (those are at 02:00), so both sides of the year have the
        # same 14 ticks and only the absolute epochs move.
        while tick <= end:
            ticks.append(tick)
            tick = tick + step
        return ticks


def next_weekly_check(now: datetime, schedule: WeeklySchedule) -> datetime:
    """The next check strictly after ``now``: later today, else next Sunday."""
    for tick in schedule.ticks(now.date()):
        if tick > now:
            return tick
    for offset in range(1, 8):
        ticks = schedule.ticks(now.date() + timedelta(days=offset))
        if ticks:
            return ticks[0]
    raise AssertionError("a week always has a Sunday")  # pragma: no cover


def weekly_window_epochs(
    local_now: datetime,
    schedule: WeeklySchedule,
    *,
    last_weekly: float | None = None,
) -> tuple[float, float]:
    """``(window start, deadline)`` of the ISO week's Sunday, as epoch seconds.

    The same argument as :func:`window_epochs`: the collector knows the zone, so it
    publishes both instants and ``GarminWeeklyMissed`` compares epoch numbers. 21:15
    is 05:15 UTC on Monday in PST and 04:15 UTC in PDT, and the rule is identical.

    Published for the week ``local_now`` belongs to. On Monday the deadline moves to
    the *coming* Sunday, which is what makes the alert stop firing once a missed week
    is a week old -- and it cannot fire early, because the deadline is in the future.

    One clamp, as for the briefing: a summary sent before its Sunday window opened
    (only possible with ``weekly --force``) still counts as this week's, so the start
    is pulled back to it.
    """
    sunday = local_now.date() + timedelta(days=7 - local_now.isoweekday())
    start = datetime.combine(sunday, schedule.send_at, tzinfo=schedule.zone)
    deadline = datetime.combine(sunday, schedule.window_end, tzinfo=schedule.zone)
    start_epoch = start.timestamp()
    if last_weekly is not None:
        monday = sunday - timedelta(days=6)
        week_start = datetime.combine(monday, time(0, 0), tzinfo=schedule.zone).timestamp()
        if week_start <= last_weekly < start_epoch:
            start_epoch = last_weekly
    return start_epoch, deadline.timestamp()


def count_due(track: "Track", first: datetime, until: datetime) -> int:
    """How many of ``track``'s ticks fall in ``(first, until]``: the swallowed ones."""
    total = 0
    moment = track.next_due(first)
    while moment <= until and total < 10_000:  # the bound is a runaway guard
        total += 1
        moment = track.next_due(moment)
    return total


@dataclass(frozen=True)
class Track:
    """One periodic job the loop serves besides the hourly cycle.

    ``next_due`` returns the next instant strictly after the argument it is given,
    which is what lets :func:`count_due` enumerate the ticks a long job swallowed.
    """

    name: str                                   # morning | weekly
    next_due: Callable[[datetime], datetime]
    job: Callable[[], Any]
    on_outcome: Callable[[Any], None] | None = None
    on_skipped: Callable[[int], None] | None = None


def _wait_until(
    due: datetime,
    clock: Callable[[], datetime],
    stop_event: Any,
    *,
    chunk: float = DEFAULT_WAIT_CHUNK_S,
) -> bool:
    """Sleep until ``due``; return False if a shutdown was requested first."""
    while not stop_event.is_set():
        remaining = (due - clock()).total_seconds()
        if remaining <= 0:
            return True
        stop_event.wait(min(chunk, remaining))
    return False


@dataclass
class ServeStats:
    """How many cycles ran and how many slots were missed."""

    cycles: int = 0
    skipped_slots: int = 0
    busy_slots: int = 0
    morning_checks: int = 0
    morning_skipped: int = 0
    morning_busy: int = 0
    weekly_checks: int = 0
    weekly_skipped: int = 0
    weekly_busy: int = 0

    def line(self) -> str:
        line = (
            f"serve: cycles={self.cycles} slots_skipped={self.skipped_slots} "
            f"busy={self.busy_slots}"
        )
        if self.morning_checks or self.morning_skipped or self.morning_busy:
            line += (
                f" morning={self.morning_checks} morning_skipped={self.morning_skipped}"
                f" morning_busy={self.morning_busy}"
            )
        if self.weekly_checks or self.weekly_skipped or self.weekly_busy:
            line += (
                f" weekly={self.weekly_checks} weekly_skipped={self.weekly_skipped}"
                f" weekly_busy={self.weekly_busy}"
            )
        return line


def serve(
    *,
    cycle: Callable[[], Any],
    clock: Callable[[], datetime],
    stop_event: Any,
    minute: int = SCHEDULE_MINUTE,
    startup_cycle: bool = True,
    on_skipped: Callable[[int], None] | None = None,
    max_cycles: int | None = None,
    morning: Callable[[], Any] | None = None,
    morning_schedule: MorningSchedule | None = None,
    on_morning: Callable[[Any], None] | None = None,
    on_morning_skipped: Callable[[int], None] | None = None,
    extra_tracks: Sequence[Track] = (),
) -> ServeStats:
    """Run ``cycle`` at startup and hourly, and every track inside its window.

    One loop, several deadlines: whichever is due first runs, and the next one is
    computed after it returns. That is the whole overlap guarantee -- a job cannot
    run while another is running, because there is only ever one.

    The morning briefing arrives through ``morning=``/``morning_schedule=`` (the
    Phase 6 signature) and becomes a :class:`Track` named ``morning``; anything else
    -- the weekly summary -- comes in through ``extra_tracks``.
    """
    stats = ServeStats()

    tracks: list[Track] = []
    if morning is not None and morning_schedule is not None:
        schedule = morning_schedule
        tracks.append(
            Track(
                name="morning",
                next_due=lambda now, schedule=schedule: next_morning_check(now, schedule),
                job=morning,
                on_outcome=on_morning,
                on_skipped=on_morning_skipped,
            )
        )
    tracks.extend(extra_tracks)

    if startup_cycle and not stop_event.is_set():
        _run_cycle(cycle, stats, label="startup", on_skipped=on_skipped)
        if max_cycles is not None and stats.cycles >= max_cycles:
            return stats

    hourly_due = next_slot(clock(), minute=minute)
    while not stop_event.is_set():
        now = clock()
        due, chosen = hourly_due, None
        for track in tracks:
            candidate = track.next_due(now)
            if candidate < due:
                due, chosen = candidate, track

        if not _wait_until(due, clock, stop_event):
            break
        if stop_event.is_set():
            break

        if chosen is None:
            _run_cycle(
                cycle, stats, label=due.strftime("%H:%M"), on_skipped=on_skipped, due=due
            )
            if max_cycles is not None and stats.cycles >= max_cycles:
                break
        else:
            _run_track(chosen, stats, due=due)

        finished = clock()
        # Ticks of the other tracks that this job ran straight through. The job's
        # own later ticks are not counted: it is about to see them itself.
        for track in tracks:
            if track is chosen:
                continue
            swallowed = count_due(track, due, finished)
            if swallowed:
                _note_track_skipped(track, stats, swallowed, due=due, finished=finished)

        # Hourly slots that came and went while this job ran. A track check that
        # overruns :17 costs the *hourly* slot, and it is counted as one.
        missed = count_slots_upto(hourly_due, finished, minute=minute) - (
            1 if chosen is None else 0
        )
        if missed > 0:
            stats.skipped_slots += missed
            log.warning(
                "serve: %d slot(s) skipped (%s at %s ran until %s)",
                missed,
                "cycle" if chosen is None else chosen.name,
                due.strftime("%H:%M"),
                finished.strftime("%H:%M"),
            )
            if on_skipped is not None:
                on_skipped(missed)
        hourly_due = next_slot(finished, minute=minute)

    log.info("serve: %s", stats.line())
    return stats


def _note_track_skipped(
    track: Track,
    stats: ServeStats,
    count: int,
    *,
    due: datetime,
    finished: datetime,
) -> None:
    """Log and count a track's checks that another job swallowed."""
    log.warning(
        "serve: %d %s check(s) skipped (the job at %s ran until %s)",
        count,
        _label(track),
        due.strftime("%H:%M"),
        finished.strftime("%H:%M"),
    )
    if track.name == "morning":
        stats.morning_skipped += count
    elif track.name == "weekly":
        stats.weekly_skipped += count
    if track.on_skipped is not None:
        track.on_skipped(count)


def _label(track: Track) -> str:
    """How a track is named in a log line. ``morning`` is the briefing."""
    return "briefing" if track.name == "morning" else track.name


def _run_track(track: Track, stats: ServeStats, *, due: datetime) -> None:
    """Run one track's job without letting an error end the scheduler."""
    log.info("serve: %s check due (%s)", _label(track), due.strftime("%H:%M"))
    try:
        outcome = track.job()
    except Exception as exc:  # pragma: no cover - the job handles its own errors
        log.error(
            "serve: %s check raised: %s", _label(track), " ".join(str(exc).split())[:300]
        )
        outcome = None
    if track.name == "morning":
        stats.morning_checks += 1
    elif track.name == "weekly":
        stats.weekly_checks += 1
    action = getattr(outcome, "action", None)
    if action == "busy":
        log.warning(
            "serve: skipped the %s %s check (another collector job holds the lock)",
            due.strftime("%H:%M"),
            _label(track),
        )
        if track.name == "morning":
            stats.morning_busy += 1
            stats.morning_skipped += 1
        elif track.name == "weekly":
            stats.weekly_busy += 1
            stats.weekly_skipped += 1
    if track.on_outcome is not None:
        track.on_outcome(outcome)


def _run_morning(
    morning: Callable[[], Any],
    stats: ServeStats,
    *,
    due: datetime,
    on_morning: Callable[[Any], None] | None = None,
) -> None:
    """One morning check, kept for the Phase 6 call sites and tests."""
    _run_track(
        Track(name="morning", next_due=lambda now: due, job=morning, on_outcome=on_morning),
        stats,
        due=due,
    )


def _run_cycle(
    cycle: Callable[[], Any],
    stats: ServeStats,
    *,
    label: str,
    on_skipped: Callable[[int], None] | None = None,
    due: datetime | None = None,
) -> None:
    """Run one cycle, never letting an unexpected error kill the scheduler."""
    log.info("serve: cycle due (%s)", label)
    try:
        outcome = cycle()
    except Exception as exc:  # pragma: no cover - run_cycle handles its own errors
        log.error("serve: cycle raised: %s", " ".join(str(exc).split())[:300])
        outcome = None
    stats.cycles += 1

    # The cycle returned without doing anything because another collector job
    # (a hand-run backfill, a manual `run`) held the lock.
    if outcome is not None and getattr(outcome, "busy", False):
        moment = due.strftime("%H:%M") if due is not None else label
        log.warning("serve: skipped %s (another collector job holds the lock)", moment)
        stats.busy_slots += 1
        stats.skipped_slots += 1
        if on_skipped is not None:
            on_skipped(1)
