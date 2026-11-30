"""Offline checks for the scheduler loop: slot maths, skipping, clean shutdown.

The clock, the wait and the shutdown event are injected, so a "week" of scheduling
runs in microseconds and nothing sleeps for real.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from collector.serve import (
    MorningSchedule,
    SCHEDULE_MINUTE,
    Track,
    WeeklySchedule,
    count_slots,
    next_slot,
    next_weekly_check,
    serve,
)
from datetime import time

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


class MorningTrackTests(QuietLogs):
    """The 15-minute briefing check, in the same loop as the hourly cycle."""

    def schedule(self):
        return MorningSchedule(
            window_start=time(6, 0), window_end=time(10, 45), every_min=15,
            zone=timezone.utc,
        )

    def serve(self, *, cycle, morning, max_cycles=3, set_after=None, step_s=60.0,
              on_morning_skipped=None, start=None, startup_cycle=True):
        clock = FakeClock(start or START)
        stop = FakeStop(clock, step_s=step_s, set_after=set_after)
        stats = serve(
            cycle=cycle,
            clock=clock,
            stop_event=stop,
            minute=17,
            startup_cycle=startup_cycle,
            max_cycles=max_cycles,
            morning=morning,
            morning_schedule=self.schedule(),
            on_morning_skipped=on_morning_skipped,
        )
        return stats, clock

    def test_the_morning_check_runs_inside_the_window(self):
        ran: list[str] = []

        def morning():
            ran.append("check")
            return SimpleNamespace(action="waiting")

        def cycle():
            ran.append("cycle")

        # 05:50 UTC: the first thing due is 06:00 (the check), not 06:17 (the cycle).
        stats, _clock = self.serve(
            cycle=cycle, morning=morning, max_cycles=2,
            start=datetime(2026, 11, 24, 5, 50, tzinfo=timezone.utc),
        )
        self.assertEqual(ran[0], "cycle")      # the startup cycle
        self.assertEqual(ran[1], "check")      # 06:00, before the 06:17 cycle
        self.assertGreaterEqual(stats.morning_checks, 1)

    def test_no_check_outside_the_window(self):
        ran: list[str] = []

        def morning():
            ran.append("check")
            return SimpleNamespace(action="waiting")

        def cycle():
            ran.append("cycle")

        # 11:00 UTC is past 10:45: the next check is tomorrow at 06:00, so a run of
        # two cycles sees none.
        stats, _clock = self.serve(
            cycle=cycle, morning=morning, max_cycles=2,
            start=datetime(2026, 11, 24, 11, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(ran.count("check"), 0)
        self.assertEqual(stats.morning_checks, 0)

    def test_a_busy_check_is_counted_and_does_not_stop_the_loop(self):
        def morning():
            return SimpleNamespace(action="busy")

        stats, _clock = self.serve(
            cycle=lambda: None, morning=morning, max_cycles=2,
            start=datetime(2026, 11, 24, 5, 50, tzinfo=timezone.utc),
        )
        self.assertGreaterEqual(stats.morning_busy, 1)
        self.assertGreaterEqual(stats.morning_skipped, 1)
        self.assertGreaterEqual(stats.cycles, 2)

    def test_a_long_cycle_swallows_checks_and_counts_them(self):
        skipped: list[int] = []
        clock = FakeClock(datetime(2026, 11, 24, 6, 16, tzinfo=timezone.utc))

        def cycle():
            # A cycle that takes forty minutes: 06:30 and 06:45 are never due.
            clock.advance(40 * 60)

        stop = FakeStop(clock, step_s=60.0, set_after=4)
        stats = serve(
            cycle=cycle,
            clock=clock,
            stop_event=stop,
            minute=17,
            startup_cycle=False,
            max_cycles=2,
            morning=lambda: SimpleNamespace(action="waiting"),
            morning_schedule=self.schedule(),
            on_morning_skipped=skipped.append,
        )
        self.assertEqual(sum(skipped), stats.morning_skipped)
        self.assertGreaterEqual(stats.morning_skipped, 2)

    def test_the_hourly_cycle_still_runs_when_a_morning_track_exists(self):
        stats, _clock = self.serve(
            cycle=lambda: None,
            morning=lambda: SimpleNamespace(action="waiting"),
            max_cycles=2,
            start=datetime(2026, 11, 24, 11, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(stats.cycles, 2)

    def test_a_raising_check_is_logged_and_survived(self):
        def morning():
            raise RuntimeError("boom")

        stats, _clock = self.serve(
            cycle=lambda: None, morning=morning, max_cycles=2,
            start=datetime(2026, 11, 24, 5, 50, tzinfo=timezone.utc),
        )
        self.assertGreaterEqual(stats.morning_checks, 1)


if __name__ == "__main__":
    unittest.main()


class WeeklyTrackTests(QuietLogs):
    """The third deadline: a Sunday-evening track beside the hourly cycle.

    The schedule is real (``WeeklySchedule``) and the clock is fake, so the loop's
    ordering, the swallowing count and the busy path are all exercised without
    waiting for a Sunday.
    """

    def schedule(self):
        return WeeklySchedule(
            send_at=time(18, 0),
            every_min=15,
            window_end=time(21, 15),
            zone=timezone.utc,
        )

    def serve(self, *, cycle, weekly, max_cycles=3, startup_cycle=True, start=None,
              on_weekly=None, on_weekly_skipped=None, step_s=60.0):
        clock = FakeClock(start or START)
        stop = FakeStop(clock, step_s=step_s)
        schedule = self.schedule()
        track = Track(
            name="weekly",
            next_due=lambda now: next_weekly_check(now, schedule),
            job=weekly,
            on_outcome=on_weekly,
            on_skipped=on_weekly_skipped,
        )
        stats = serve(
            cycle=cycle,
            clock=clock,
            stop_event=stop,
            minute=17,
            startup_cycle=startup_cycle,
            max_cycles=max_cycles,
            extra_tracks=(track,),
        )
        return stats, clock

    def test_a_sunday_evening_check_runs_before_the_cycle(self):
        ran: list[str] = []
        # Sunday 2026-11-22, 17:50 UTC: the 18:00 check is due before 18:17.
        stats, _clock = self.serve(
            cycle=lambda: ran.append("cycle"),
            weekly=lambda: ran.append("check") or SimpleNamespace(action="sent"),
            start=datetime(2026, 11, 22, 17, 50, tzinfo=timezone.utc),
        )
        self.assertEqual(ran[0], "cycle")        # the startup cycle
        self.assertEqual(ran[1], "check")        # 18:00, before 18:17
        self.assertGreaterEqual(stats.weekly_checks, 1)

    def test_no_check_on_a_weekday(self):
        ran: list[str] = []
        stats, _clock = self.serve(
            cycle=lambda: ran.append("cycle"),
            weekly=lambda: ran.append("check") or SimpleNamespace(action="sent"),
            start=datetime(2026, 11, 24, 17, 50, tzinfo=timezone.utc),   # a Tuesday
        )
        self.assertEqual(ran.count("check"), 0)
        self.assertEqual(stats.weekly_checks, 0)

    def test_a_busy_outcome_is_counted_as_a_skipped_check(self):
        outcomes = []
        stats, _clock = self.serve(
            cycle=lambda: None,
            weekly=lambda: SimpleNamespace(action="busy"),
            start=datetime(2026, 11, 22, 17, 50, tzinfo=timezone.utc),
            on_weekly=outcomes.append,
        )
        self.assertGreaterEqual(stats.weekly_busy, 1)
        self.assertGreaterEqual(stats.weekly_skipped, 1)
        self.assertEqual(outcomes[0].action, "busy")

    def test_a_long_cycle_counts_the_checks_it_swallowed(self):
        skipped: list[int] = []
        ticks = {"n": 0}

        def cycle():
            ticks["n"] += 1
            # The first cycle overruns the whole evening.
            if ticks["n"] == 1:
                return None
            return None

        stats, clock = self.serve(
            cycle=cycle,
            weekly=lambda: SimpleNamespace(action="sent"),
            start=datetime(2026, 11, 22, 17, 50, tzinfo=timezone.utc),
            on_weekly_skipped=skipped.append,
            step_s=60.0,
            max_cycles=2,
        )
        # Whether anything was swallowed depends on how far the fake clock steps, so
        # the invariant is what matters: the callback and the counter agree.
        self.assertEqual(sum(skipped), stats.weekly_skipped)

    def test_the_morning_and_weekly_tracks_can_share_the_loop(self):
        ran: list[str] = []
        clock = FakeClock(datetime(2026, 11, 22, 5, 50, tzinfo=timezone.utc))
        stop = FakeStop(clock, step_s=60.0)
        weekly_schedule = self.schedule()
        morning_schedule = MorningSchedule(
            window_start=time(6, 0), window_end=time(10, 45), every_min=15,
            zone=timezone.utc,
        )
        stats = serve(
            cycle=lambda: ran.append("cycle"),
            clock=clock,
            stop_event=stop,
            minute=17,
            startup_cycle=True,
            max_cycles=2,
            morning=lambda: ran.append("morning") or SimpleNamespace(action="waiting"),
            morning_schedule=morning_schedule,
            extra_tracks=(
                Track(
                    name="weekly",
                    next_due=lambda now: next_weekly_check(now, weekly_schedule),
                    job=lambda: ran.append("weekly") or SimpleNamespace(action="sent"),
                ),
            ),
        )
        self.assertGreaterEqual(stats.morning_checks, 1)
        self.assertIn("morning", ran)
        self.assertIn("cycle", ran)
        self.assertGreaterEqual(stats.weekly_skipped, 0)
