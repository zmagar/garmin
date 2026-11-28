"""The weekly schedule: Sunday evening, the give-up, DST, and the decision table.

The clock is controlled, so every case is an exact instant. The DST cases are the
real Sundays either side of a change: 18:00 and 21:15 never touch a transition (they
are at 02:00), so both sides have the same fourteen ticks -- and only the absolute
epochs the collector publishes move by an hour.
"""

from __future__ import annotations

import unittest
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from collector.config import WeeklySettings
from collector.serve import (
    Track,
    WeeklySchedule,
    count_due,
    next_weekly_check,
    weekly_window_epochs,
)
from collector.weekly.run import Decision, decide

PACIFIC = ZoneInfo("America/Los_Angeles")


def schedule(**overrides) -> WeeklySchedule:
    settings = dict(
        send_at=time(18, 0),
        every_min=15,
        window_end=time(21, 15),
        zone=PACIFIC,
    )
    settings.update(overrides)
    return WeeklySchedule(**settings)


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=PACIFIC)


SUNDAY = date(2026, 11, 22)
MONDAY = date(2026, 11, 23)
SATURDAY = date(2026, 11, 21)


class TicksTests(unittest.TestCase):
    def test_a_sunday_has_fourteen_checks(self):
        ticks = schedule().ticks(SUNDAY)
        self.assertEqual(len(ticks), 14)          # 18:00 .. 21:15 inclusive
        self.assertEqual(ticks[0], at(SUNDAY, 18, 0))
        self.assertEqual(ticks[-1], at(SUNDAY, 21, 15))

    def test_no_other_day_has_any(self):
        for day in (MONDAY, SATURDAY, date(2026, 11, 25)):
            self.assertEqual(schedule().ticks(day), [])

    def test_the_step_is_wall_clock(self):
        ticks = schedule().ticks(SUNDAY)
        for earlier, later in zip(ticks, ticks[1:]):
            self.assertEqual(later - earlier, timedelta(minutes=15))


class NextCheckTests(unittest.TestCase):
    def test_before_the_window_opens_it_waits_for_that_evening(self):
        self.assertEqual(
            next_weekly_check(at(SUNDAY, 12, 0), schedule()), at(SUNDAY, 18, 0)
        )

    def test_inside_the_window_it_waits_for_the_next_quarter(self):
        self.assertEqual(
            next_weekly_check(at(SUNDAY, 18, 5), schedule()), at(SUNDAY, 18, 15)
        )

    def test_after_the_window_it_waits_for_next_sunday(self):
        self.assertEqual(
            next_weekly_check(at(SUNDAY, 21, 30), schedule()),
            at(SUNDAY + timedelta(days=7), 18, 0),
        )

    def test_from_a_monday_it_is_this_coming_sunday(self):
        self.assertEqual(
            next_weekly_check(at(MONDAY, 9, 0), schedule()), at(SUNDAY + timedelta(days=7), 18, 0)
        )

    def test_the_boundary_is_strict(self):
        # Exactly on a tick means "already handled": the next one is due.
        self.assertEqual(
            next_weekly_check(at(SUNDAY, 18, 0), schedule()), at(SUNDAY, 18, 15)
        )


class WindowEpochTests(unittest.TestCase):
    """The two instants the collector publishes, and the rule's whole arithmetic."""

    def test_winter(self):
        # Sunday 2026-11-22, PST (UTC-8): 18:00 -> 02:00Z Monday, 21:15 -> 05:15Z.
        start, deadline = weekly_window_epochs(at(SUNDAY, 12, 0), schedule())
        self.assertEqual(start, 1795399200.0)
        self.assertEqual(deadline, 1795410900.0)
        self.assertEqual(deadline - start, 11700.0)   # 3 h 15 min of wall clock

    def test_summer(self):
        # Sunday 2027-07-11, PDT (UTC-7): the same wall clock, an hour earlier in UTC.
        summer = date(2027, 7, 11)
        start, deadline = weekly_window_epochs(at(summer, 12, 0), schedule())
        self.assertEqual(start, 1815354000.0)     # 2027-07-12 01:00Z
        self.assertEqual(deadline, 1815365700.0)  # 2027-07-12 04:15Z
        self.assertEqual(deadline - start, 11700.0)

    def test_both_seasons_open_at_the_same_local_time(self):
        winter_start, _ = weekly_window_epochs(at(SUNDAY, 12, 0), schedule())
        summer = date(2027, 7, 11)
        summer_start, _ = weekly_window_epochs(at(summer, 12, 0), schedule())
        # Same wall clock in both, an hour apart in UTC: 02:00Z and 01:00Z.
        self.assertEqual(
            datetime.fromtimestamp(winter_start, PACIFIC).timetz().replace(tzinfo=None),
            time(18, 0),
        )
        self.assertEqual(
            datetime.fromtimestamp(summer_start, PACIFIC).timetz().replace(tzinfo=None),
            time(18, 0),
        )
        utc = ZoneInfo("UTC")
        self.assertEqual(datetime.fromtimestamp(winter_start, utc).hour, 2)
        self.assertEqual(datetime.fromtimestamp(summer_start, utc).hour, 1)

    def test_an_early_force_send_pulls_the_start_back(self):
        early = at(SUNDAY, 6, 30)
        start, deadline = weekly_window_epochs(
            at(SUNDAY, 12, 0), schedule(), last_weekly=early.timestamp()
        )
        self.assertEqual(start, early.timestamp())
        self.assertEqual(deadline, 1795410900.0)

    def test_a_send_inside_the_window_does_not_move_the_start(self):
        inside = at(SUNDAY, 18, 5)
        start, _ = weekly_window_epochs(
            at(SUNDAY, 18, 30), schedule(), last_weekly=inside.timestamp()
        )
        self.assertEqual(start, 1795399200.0)

    def test_a_monday_publishes_the_coming_sunday(self):
        start, deadline = weekly_window_epochs(at(MONDAY, 0, 30), schedule())
        self.assertEqual(
            datetime.fromtimestamp(start, PACIFIC),
            at(SUNDAY + timedelta(days=7), 18, 0),
        )
        self.assertGreater(deadline, start)


class CountDueTests(unittest.TestCase):
    """What a long job swallowed, which is what the loop logs and counts."""

    def setUp(self) -> None:
        self.track = Track(
            name="weekly",
            next_due=lambda now: next_weekly_check(now, schedule()),
            job=lambda: None,
        )

    def test_a_long_cycle_swallows_every_check_it_ran_through(self):
        self.assertEqual(
            count_due(self.track, at(SUNDAY, 17, 50), at(SUNDAY, 19, 20)), 6
        )   # 18:00, 18:15, 18:30, 18:45, 19:00, 19:15

    def test_a_short_job_swallows_nothing(self):
        self.assertEqual(count_due(self.track, at(SUNDAY, 18, 46), at(SUNDAY, 18, 50)), 0)

    def test_the_boundary_is_inclusive_on_the_later_end(self):
        self.assertEqual(count_due(self.track, at(SUNDAY, 18, 44), at(SUNDAY, 18, 45)), 1)


class DecideTests(unittest.TestCase):
    """The Monday-morning equivalent of the briefing's decision table."""

    def setUp(self) -> None:
        self.weekly = WeeklySettings.from_env(
            {"HA_TOKEN": "t", "WEEKLY_SEND_AT": "18:00", "WEEKLY_LAST_ATTEMPT": "21:00",
             "WEEKLY_WINDOW_END": "21:15"}
        )

    def row(self, status: str):
        class Row:
            pass

        row = Row()
        row.status = status
        row.source = "template"
        row.error = None
        row.sent_at = None
        return row

    def test_sent_means_done(self):
        decision = decide(now=at(SUNDAY, 18, 30), row=self.row("sent"), weekly=self.weekly)
        self.assertEqual(decision.action, "already_sent")

    def test_sent_and_forced_means_send_again(self):
        decision = decide(
            now=at(SUNDAY, 19, 0), row=self.row("sent"), weekly=self.weekly, force=True
        )
        self.assertEqual(decision.action, "send")

    def test_nothing_yet_sends(self):
        decision = decide(now=at(SUNDAY, 18, 0), row=None, weekly=self.weekly)
        self.assertEqual(decision.action, "send")
        self.assertFalse(decision.retry)

    def test_a_failed_attempt_is_retried(self):
        decision = decide(now=at(SUNDAY, 19, 0), row=self.row("failed"), weekly=self.weekly)
        self.assertEqual((decision.action, decision.retry), ("send", True))

    def test_after_the_last_attempt_it_gives_up(self):
        decision = decide(
            now=at(SUNDAY, 21, 5), row=self.row("failed"), weekly=self.weekly
        )
        self.assertEqual(decision.action, "gave_up")

    def test_after_the_window_it_gives_up_even_with_nothing_tried(self):
        decision = decide(now=at(SUNDAY, 21, 30), row=None, weekly=self.weekly)
        self.assertEqual(decision.action, "gave_up")

    def test_forced_sends_outside_the_window(self):
        decision = decide(
            now=at(MONDAY, 9, 0), row=None, weekly=self.weekly, force=True
        )
        self.assertEqual(decision.action, "send")


class FrozenTests(unittest.TestCase):
    """The dataclasses are frozen, and the tests construct them for real."""

    def test_a_track_is_frozen(self):
        track = Track(name="weekly", next_due=lambda now: now, job=lambda: None)
        with self.assertRaises(Exception):
            track.name = "morning"  # type: ignore[misc]
        self.assertEqual(track.name, "weekly")

    def test_a_decision_is_frozen(self):
        decision = Decision("send", retry=True)
        with self.assertRaises(Exception):
            decision.action = "gave_up"  # type: ignore[misc]
        self.assertEqual((decision.action, decision.retry), ("send", True))

    def test_a_weekly_schedule_is_frozen(self):
        sched = schedule()
        with self.assertRaises(Exception):
            sched.every_min = 30  # type: ignore[misc]
        self.assertEqual(sched.every_min, 15)
