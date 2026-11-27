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
from typing import Any, Callable

__all__ = [
    "DEFAULT_WAIT_CHUNK_S",
    "MorningSchedule",
    "SCHEDULE_MINUTE",
    "ServeStats",
    "count_morning_ticks",
    "count_slots",
    "count_slots_upto",
    "next_morning_check",
    "next_slot",
    "window_epochs",
    "serve",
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
) -> ServeStats:
    """Run ``cycle`` at startup and hourly, and ``morning`` inside its window.

    One loop, two deadlines: whichever is due first runs, and the next one is
    computed after it returns. That is the whole overlap guarantee -- a job cannot
    run while another is running, because there is only ever one.
    """
    stats = ServeStats()

    if startup_cycle and not stop_event.is_set():
        _run_cycle(cycle, stats, label="startup", on_skipped=on_skipped)
        if max_cycles is not None and stats.cycles >= max_cycles:
            return stats

    hourly_due = next_slot(clock(), minute=minute)
    while not stop_event.is_set():
        now = clock()
        due, kind = hourly_due, "cycle"
        if morning is not None and morning_schedule is not None:
            candidate = next_morning_check(now, morning_schedule)
            if candidate < hourly_due:
                due, kind = candidate, "morning"

        if not _wait_until(due, clock, stop_event):
            break
        if stop_event.is_set():
            break

        if kind == "morning":
            _run_morning(morning, stats, due=due, on_morning=on_morning)
        else:
            _run_cycle(
                cycle, stats, label=due.strftime("%H:%M"), on_skipped=on_skipped, due=due
            )
            if max_cycles is not None and stats.cycles >= max_cycles:
                break

        finished = clock()
        # Briefing checks a long cycle ran straight through. The loop is single
        # threaded, so they were never due: count them rather than pretend.
        if kind == "cycle" and morning is not None and morning_schedule is not None:
            swallowed = count_morning_ticks(due, finished, morning_schedule)
            if swallowed:
                stats.morning_skipped += swallowed
                log.warning(
                    "serve: %d briefing check(s) skipped (the cycle ran until %s)",
                    swallowed,
                    finished.strftime("%H:%M"),
                )
                if on_morning_skipped is not None:
                    on_morning_skipped(swallowed)

        # Hourly slots that came and went while this job ran. A morning check that
        # overruns :17 costs the *hourly* slot, and it is counted as one.
        missed = count_slots_upto(hourly_due, finished, minute=minute) - (
            1 if kind == "cycle" else 0
        )
        if missed > 0:
            stats.skipped_slots += missed
            log.warning(
                "serve: %d slot(s) skipped (%s at %s ran until %s)",
                missed,
                kind,
                due.strftime("%H:%M"),
                finished.strftime("%H:%M"),
            )
            if on_skipped is not None:
                on_skipped(missed)
        hourly_due = next_slot(finished, minute=minute)

    log.info("serve: %s", stats.line())
    return stats


def _run_morning(
    morning: Callable[[], Any],
    stats: ServeStats,
    *,
    due: datetime,
    on_morning: Callable[[Any], None] | None = None,
) -> None:
    """Run one morning check without letting an error end the scheduler."""
    log.info("serve: morning check due (%s)", due.strftime("%H:%M"))
    try:
        outcome = morning()
    except Exception as exc:  # pragma: no cover - the check handles its own errors
        log.error("serve: morning check raised: %s", " ".join(str(exc).split())[:300])
        outcome = None
    stats.morning_checks += 1
    action = getattr(outcome, "action", None)
    if action == "busy":
        log.warning(
            "serve: skipped the %s briefing check (another collector job holds the lock)",
            due.strftime("%H:%M"),
        )
        stats.morning_busy += 1
        stats.morning_skipped += 1
    if on_morning is not None:
        on_morning(outcome)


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
