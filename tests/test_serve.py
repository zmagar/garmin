"""Offline checks for the scheduler loop: slot maths, skipping, clean shutdown.

The clock, the wait and the shutdown event are injected, so a "week" of scheduling
runs in microseconds and nothing sleeps for real.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from collector.serve import SCHEDULE_MINUTE, count_slots, next_slot, serve
from tests.support import QuietLogs


class FakeClock:
    """A clock that only moves when somebody waits on it."""

    def __init__(self, start: datetime) -> None:
        self.now = start
        self.waits: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


class FakeStop:
    """Stands in for ``threading.Event``: each wait moves the clock on."""

    def __init__(self, clock: FakeClock, *, step_s: float = 60.0, set_after: int | None = None) -> None:
        self._clock = clock
        self._step = step_s
        self._set = False
        self._set_after = set_after
        self.waited = 0

    def is_set(self) -> bool:
        return self._set

    def set(self) -> None:
        self._set = True

    def wait(self, timeout: float) -> bool:
        self.waited += 1
        self._clock.waits.append(timeout)
        # Jump further than the loop asked for, so a test does not have to wait
        # 840 one-second chunks to reach the next slot.
        self._clock.advance(max(timeout, self._step))
        if self._set_after is not None and self.waited >= self._set_after:
            self._set = True
        return self._set


START = datetime(2026, 11, 24, 10, 3, tzinfo=timezone.utc)


class NextSlotTests(unittest.TestCase):
    def test_the_slot_is_minute_seventeen(self):
        self.assertEqual(next_slot(START), datetime(2026, 11, 24, 10, 17, tzinfo=timezone.utc))

    def test_a_time_past_the_slot_moves_to_the_next_hour(self):
        now = datetime(2026, 11, 24, 10, 17, tzinfo=timezone.utc)
        self.assertEqual(next_slot(now), datetime(2026, 11, 24, 11, 17, tzinfo=timezone.utc))

    def test_seconds_inside_the_slot_minute_still_move_on(self):
        now = datetime(2026, 11, 24, 10, 17, 30, tzinfo=timezone.utc)
        self.assertEqual(next_slot(now), datetime(2026, 11, 24, 11, 17, tzinfo=timezone.utc))

    def test_just_before_the_slot_stays_in_the_same_hour(self):
        now = datetime(2026, 11, 24, 10, 16, 59, tzinfo=timezone.utc)
        self.assertEqual(next_slot(now), datetime(2026, 11, 24, 10, 17, tzinfo=timezone.utc))

    def test_a_cross_midnight_walk(self):
        now = datetime(2026, 11, 24, 23, 40, tzinfo=timezone.utc)
        self.assertEqual(next_slot(now), datetime(2026, 11, 25, 0, 17, tzinfo=timezone.utc))

    def test_counting_slots_between_two_times(self):
        first = datetime(2026, 11, 24, 10, 17, tzinfo=timezone.utc)
        self.assertEqual(count_slots(first, first + timedelta(minutes=1)), 1)
        self.assertEqual(count_slots(first, first + timedelta(hours=1)), 1)
        self.assertEqual(count_slots(first, first + timedelta(hours=3)), 3)


class ServeTests(QuietLogs):
    def serve(self, *, cycle, max_cycles=3, startup_cycle=True, set_after=None,
              step_s=60.0, on_skipped=None):
        clock = FakeClock(START)
        stop = FakeStop(clock, step_s=step_s, set_after=set_after)
        stats = serve(
            cycle=cycle,
            clock=clock,
            stop_event=stop,
            minute=17,
            startup_cycle=startup_cycle,
            max_cycles=max_cycles,
            on_skipped=on_skipped,
        )
        return stats, clock, stop

    def test_a_startup_cycle_then_one_per_slot(self):
        starts: list[datetime] = []
        clock: FakeClock | None = None

        def cycle() -> None:
            starts.append(clock.now)  # type: ignore[union-attr]

        clock = FakeClock(START)
        stop = FakeStop(clock, set_after=None)
        stats = serve(
            cycle=cycle, clock=clock, stop_event=stop, minute=17, max_cycles=4
        )

        self.assertEqual(stats.cycles, 4)
        self.assertEqual(stats.skipped_slots, 0)
        # The first cycle is immediate; the rest land exactly on :17.
        for moment in starts[1:]:
            self.assertEqual((moment.minute, moment.second), (17, 0))

    def test_an_idle_scheduler_waits_in_short_chunks_so_sigterm_is_prompt(self):
        _stats, clock, stop = self.serve(cycle=lambda: None, set_after=1, startup_cycle=False)
        self.assertTrue(clock.waits, "the loop never waited")
        self.assertTrue(all(wait <= 1.0 for wait in clock.waits), clock.waits)
        self.assertLessEqual(stop.waited, 2)

    def test_a_cycle_that_overruns_its_slot_skips_and_counts_it(self):
        clock = FakeClock(START)
        stop = FakeStop(clock, step_s=60.0)
        skipped: list[int] = []

        def cycle() -> None:
            clock.advance(2.5 * 3600)  # two slots pass while it runs

        stats = serve(
            cycle=cycle,
            clock=clock,
            stop_event=stop,
            minute=17,
            startup_cycle=False,
            max_cycles=3,
            on_skipped=skipped.append,
        )

        self.assertEqual(stats.cycles, 3)
        self.assertGreater(stats.skipped_slots, 0)
        self.assertEqual(sum(skipped), stats.skipped_slots)

    def test_a_quick_cycle_skips_nothing(self):
        clock = FakeClock(START)
        stop = FakeStop(clock)
        stats = serve(
            cycle=lambda: clock.advance(30),
            clock=clock,
            stop_event=stop,
            minute=17,
            max_cycles=3,
        )
        self.assertEqual(stats.skipped_slots, 0)
        self.assertEqual(stats.cycles, 3)

    def test_a_cycle_that_raises_does_not_kill_the_loop(self):
        calls: list[int] = []

        def cycle() -> None:
            calls.append(1)
            raise RuntimeError("boom")

        stats, _clock, _stop = self.serve(cycle=cycle, max_cycles=3)
        self.assertEqual(stats.cycles, 3)
        self.assertEqual(len(calls), 3)

    def test_a_cycle_that_declines_because_of_the_lock_counts_as_a_skipped_slot(self):
        clock = FakeClock(START)
        stop = FakeStop(clock)
        skipped: list[int] = []
        busy = SimpleNamespace(busy=True)

        stats = serve(
            cycle=lambda: busy,
            clock=clock,
            stop_event=stop,
            minute=17,
            startup_cycle=False,
            max_cycles=3,
            on_skipped=skipped.append,
        )

        self.assertEqual(stats.busy_slots, 3)
        self.assertEqual(stats.skipped_slots, 3)
        self.assertEqual(sum(skipped), 3)
        self.assertEqual(stats.cycles, 3)

    def test_a_normal_cycle_is_never_counted_as_busy_or_skipped(self):
        from collector.runcycle import CycleResult, StageOutcome

        clean = CycleResult(since=None, sync=StageOutcome(ran=True))
        stats, _clock, _stop = self.serve(cycle=lambda: clean, max_cycles=3)
        self.assertEqual((stats.busy_slots, stats.skipped_slots), (0, 0))

    def test_a_stop_before_the_first_cycle_runs_nothing(self):
        clock = FakeClock(START)
        stop = FakeStop(clock)
        stop.set()
        ran: list[int] = []
        stats = serve(cycle=lambda: ran.append(1), clock=clock, stop_event=stop, minute=17)
        self.assertEqual(ran, [])
        self.assertEqual(stats.cycles, 0)

    def test_the_loop_ends_promptly_when_the_stop_arrives(self):
        stats, _clock, stop = self.serve(
            cycle=lambda: None, set_after=2, startup_cycle=False
        )
        self.assertEqual(stats.cycles, 0)
        self.assertLessEqual(stop.waited, 2)


class ServeConstantsTests(unittest.TestCase):
    def test_the_schedule_minute_is_seventeen(self):
        # Deliberately not :00 -- everything else on the box fires on the hour.
        self.assertEqual(SCHEDULE_MINUTE, 17)


if __name__ == "__main__":
    unittest.main()
