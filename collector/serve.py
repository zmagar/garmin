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
from datetime import datetime, timedelta
from typing import Any, Callable

__all__ = ["DEFAULT_WAIT_CHUNK_S", "SCHEDULE_MINUTE", "ServeStats", "count_slots", "next_slot", "serve"]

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

    def line(self) -> str:
        return (
            f"serve: cycles={self.cycles} slots_skipped={self.skipped_slots} "
            f"busy={self.busy_slots}"
        )


def serve(
    *,
    cycle: Callable[[], Any],
    clock: Callable[[], datetime],
    stop_event: Any,
    minute: int = SCHEDULE_MINUTE,
    startup_cycle: bool = True,
    on_skipped: Callable[[int], None] | None = None,
    max_cycles: int | None = None,
) -> ServeStats:
    """Run ``cycle`` at startup and then hourly; return when asked to stop."""
    stats = ServeStats()

    if startup_cycle and not stop_event.is_set():
        _run_cycle(cycle, stats, label="startup", on_skipped=on_skipped)
        if max_cycles is not None and stats.cycles >= max_cycles:
            return stats

    due = next_slot(clock(), minute=minute)
    while not stop_event.is_set():
        if not _wait_until(due, clock, stop_event):
            break
        if stop_event.is_set():
            break

        _run_cycle(
            cycle, stats, label=due.strftime("%H:%M"), on_skipped=on_skipped, due=due
        )
        if max_cycles is not None and stats.cycles >= max_cycles:
            break

        finished = clock()
        following = next_slot(finished, minute=minute)
        # Slots in [due, following) minus the one just served: every remaining one
        # passed while this cycle was still running.
        missed = count_slots(due, following, minute=minute) - 1
        if missed > 0:
            stats.skipped_slots += missed
            log.warning(
                "serve: %d slot(s) skipped (cycle at %s ran until %s)",
                missed,
                due.strftime("%H:%M"),
                finished.strftime("%H:%M"),
            )
            if on_skipped is not None:
                on_skipped(missed)
        due = following

    log.info("serve: %s", stats.line())
    return stats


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
