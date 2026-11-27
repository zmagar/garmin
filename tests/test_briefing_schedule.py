"""When the briefing runs: the window, its ticks, DST, and the decision table.

All of it is pure arithmetic and pure branching, so all of it is a unit test. The
clock is always passed in -- nothing here reads the real time.
"""

from __future__ import annotations

import unittest
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from collector.serve import (
    MorningSchedule,
    count_morning_ticks,
    next_morning_check,
    window_epochs,
)
from collector.briefing.run import decide

LA = ZoneInfo("America/Los_Angeles")


def schedule(**overrides) -> MorningSchedule:
    base = dict(window_start=time(6, 0), window_end=time(10, 45), every_min=15, zone=LA)
    base.update(overrides)
    return MorningSchedule(**base)


def at(day: date, hour: int, minute: int, zone=LA) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=zone)


@dataclass(frozen=True)
class Row:
    status: str
    source: str | None = None
    attempts: int = 1


@dataclass(frozen=True)
class Briefing:
    window_start: time = time(6, 0)
    send_anyway: time = time(10, 0)
    last_attempt: time = time(10, 30)
    window_end: time = time(10, 45)
    every_min: int = 15
    llm_enabled: bool = False


class TickTests(unittest.TestCase):
    def test_twenty_ticks_every_quarter_hour(self):
        ticks = schedule().ticks(date(2026, 11, 26))
        self.assertEqual(len(ticks), 20)
        self.assertEqual(ticks[0], at(date(2026, 11, 26), 6, 0))
        self.assertEqual(ticks[-1], at(date(2026, 11, 26), 10, 45))
        self.assertEqual(ticks[1] - ticks[0], timedelta(minutes=15))

    def test_the_next_check_is_strictly_after_now(self):
        day = date(2026, 11, 26)
        self.assertEqual(next_morning_check(at(day, 5, 59), schedule()), at(day, 6, 0))
        self.assertEqual(next_morning_check(at(day, 6, 0), schedule()), at(day, 6, 15))
        self.assertEqual(next_morning_check(at(day, 10, 44), schedule()), at(day, 10, 45))

    def test_after_the_window_it_is_tomorrow_morning(self):
        day = date(2026, 11, 26)
        self.assertEqual(
            next_morning_check(at(day, 10, 45), schedule()),
            at(day + timedelta(days=1), 6, 0),
        )
        self.assertEqual(
            next_morning_check(at(day, 23, 30), schedule()),
            at(day + timedelta(days=1), 6, 0),
        )

    def test_ticks_a_long_cycle_swallowed(self):
        day = date(2026, 11, 26)
        self.assertEqual(count_morning_ticks(at(day, 6, 20), at(day, 6, 40), schedule()), 1)
        self.assertEqual(count_morning_ticks(at(day, 6, 20), at(day, 6, 25), schedule()), 0)
        # A cycle that runs from before the window into it swallows the opening.
        self.assertEqual(count_morning_ticks(at(day, 5, 50), at(day, 6, 20), schedule()), 2)


class DstTests(unittest.TestCase):
    """The window is wall-clock, so a 23- and a 25-hour day both work."""

    def test_spring_forward_morning(self):
        day = date(2027, 3, 14)          # 02:00 -> 03:00
        ticks = schedule().ticks(day)
        self.assertEqual(ticks[0].hour, 6)
        self.assertEqual(len(ticks), 20)
        # 06:00 local is 13:00 UTC that day (PDT, UTC-7).
        self.assertEqual(ticks[0].astimezone(ZoneInfo("UTC")).hour, 13)

    def test_fall_back_morning(self):
        day = date(2026, 11, 1)          # 01:00 -> 02:00 repeated
        ticks = schedule().ticks(day)
        self.assertEqual(len(ticks), 20)
        # 06:00 local is 14:00 UTC that day (PST, UTC-8).
        self.assertEqual(ticks[0].astimezone(ZoneInfo("UTC")).hour, 14)

    def test_the_window_spans_the_night_before_a_transition(self):
        # 06:45 the day after the change is still 06:45 local.
        day = date(2027, 3, 15)
        self.assertEqual(next_morning_check(at(day, 6, 40), schedule()), at(day, 6, 45))


class EpochTests(unittest.TestCase):
    """What the rule compares: two epoch seconds the collector publishes."""

    def test_the_deadline_is_eighteen_forty_five_utc_in_january(self):
        start, deadline = window_epochs(at(date(2027, 1, 15), 6, 30), schedule())
        self.assertEqual(int(start), 1800021600)      # 2027-01-15T14:00:00Z
        self.assertEqual(int(deadline), 1800038700)   # 2027-01-15T18:45:00Z

    def test_the_deadline_is_seventeen_forty_five_utc_in_july(self):
        start, deadline = window_epochs(at(date(2027, 7, 15), 6, 30), schedule())
        self.assertEqual(int(start), 1815656400)      # 2027-07-15T13:00:00Z
        self.assertEqual(int(deadline), 1815673500)   # 2027-07-15T17:45:00Z

    def test_the_two_seasons_differ_by_exactly_one_hour_in_utc(self):
        _, winter = window_epochs(at(date(2027, 1, 15), 6, 30), schedule())
        _, summer = window_epochs(at(date(2027, 7, 15), 6, 30), schedule())
        winter_local = datetime.fromtimestamp(winter, LA)
        summer_local = datetime.fromtimestamp(summer, LA)
        self.assertEqual((winter_local.hour, winter_local.minute), (10, 45))
        self.assertEqual((summer_local.hour, summer_local.minute), (10, 45))
        # Same local deadline, different UTC offset: that is the whole point.
        self.assertEqual(winter_local.utcoffset(), timedelta(hours=-8))
        self.assertEqual(summer_local.utcoffset(), timedelta(hours=-7))

    def test_a_send_before_the_window_pulls_the_start_back(self):
        # `--force` at 05:00: the rule must not fire at 10:45 because the briefing
        # arrived before 06:00.
        start, _deadline = window_epochs(
            at(date(2027, 1, 15), 7, 0), schedule(),
            last_briefing=datetime.combine(
                date(2027, 1, 15), time(5, 0), tzinfo=LA
            ).timestamp(),
        )
        self.assertEqual(int(start), 1800018000)      # 2027-01-15T13:00:00Z = 05:00 PST

    def test_yesterdays_send_does_not_pull_the_start_back(self):
        start, _deadline = window_epochs(
            at(date(2027, 1, 15), 7, 0), schedule(),
            last_briefing=datetime.combine(
                date(2027, 1, 14), time(7, 0), tzinfo=LA
            ).timestamp(),
        )
        self.assertEqual(int(start), 1800021600)      # today's 06:00 PST

    def test_the_window_is_four_hours_and_forty_five_minutes(self):
        start, deadline = window_epochs(at(date(2026, 11, 26), 7, 0), schedule())
        self.assertEqual(int(deadline - start), 17100)


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.day = date(2026, 11, 26)

    def decide(self, hour, minute, *, have_sleep=True, row=None, force=False):
        return decide(
            now=at(self.day, hour, minute),
            have_sleep=have_sleep,
            row=row,
            briefing=Briefing(),
            force=force,
        )

    def test_already_sent(self):
        self.assertEqual(self.decide(7, 0, row=Row("sent")).action, "already_sent")

    def test_force_ignores_that(self):
        self.assertEqual(self.decide(7, 0, row=Row("sent"), force=True).action, "send")

    def test_no_sleep_waits_before_ten(self):
        self.assertEqual(self.decide(6, 15, have_sleep=False).action, "waiting")
        self.assertEqual(self.decide(9, 45, have_sleep=False).action, "waiting")

    def test_sleep_present_sends_immediately(self):
        self.assertEqual(self.decide(6, 15).action, "send")

    def test_at_ten_it_sends_without_sleep(self):
        self.assertEqual(self.decide(10, 0, have_sleep=False).action, "send")

    def test_a_failed_send_is_retried_until_the_last_attempt(self):
        failed = Row("failed")
        self.assertTrue(self.decide(10, 15, row=failed).retry)
        self.assertEqual(self.decide(10, 30, row=failed).action, "send")

    def test_after_the_last_attempt_it_gives_up(self):
        self.assertEqual(self.decide(10, 45, row=Row("failed")).action, "gave_up")

    def test_after_the_window_it_gives_up_even_from_a_manual_run(self):
        self.assertEqual(self.decide(11, 30, row=None).action, "gave_up")

    def test_a_first_send_is_not_a_retry(self):
        self.assertFalse(self.decide(7, 0).retry)


if __name__ == "__main__":
    unittest.main()
