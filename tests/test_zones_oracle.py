"""The zone oracle: `run_hr_zones` against an independent Python recomputation.

`tests/test_zones_live.py` proves *which* number is right on a fixture small enough to
check by hand. This module is the other half: ~40 generated runs covering the awkward
cases, with every second re-derived in Python from `docs/PHASE9_PLAN.md` §2.3–§2.4 and
compared with the view row by row.

The generator is seeded, so a failure is reproducible, and it asserts that the edge
cases it is supposed to contain are actually present — a generator that quietly stops
producing pauses would keep passing while testing nothing.
"""

from __future__ import annotations

import random
import unittest
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from collector import db
from tests.livedb import LiveDatabaseCase

LA = ZoneInfo("America/Los_Angeles")
UTC = ZoneInfo("UTC")

HR_MAX = 200                 # pinned through the override, so the boundaries are exact
PCTS = (0.50, 0.60, 0.70, 0.80, 0.90)
GAP_CAP_S = 10
SAMPLE_STEP_S = 5


def zone_of(hr: int, bounds) -> int:
    """Lower bound inclusive, upper bound exclusive; the top band has no ceiling."""
    zone = 0
    for boundary in bounds:
        if hr >= boundary:
            zone += 1
    return zone


def zones_for(samples, hr_max, pcts=PCTS, gap_cap=GAP_CAP_S):
    """``{zone: seconds}`` for one run. ``samples``: ``[(t_s, hr_or_None), ...]``."""
    out = {zone: 0.0 for zone in range(6)}
    if hr_max is None:
        return {}
    bounds = [pct * hr_max for pct in pcts]
    answered = False
    for index, (t_s, hr) in enumerate(samples):
        if hr is None:
            continue                                  # a sample without a pulse
        answered = True
        if index == len(samples) - 1:
            weight = SAMPLE_STEP_S                    # the closing sample
        else:
            weight = min(samples[index + 1][0] - t_s, gap_cap)
        out[zone_of(int(hr), bounds)] += weight
    return out if answered else {}


def generate(seed: int = 9, runs: int = 40):
    """Seeded runs, each a list of ``(t_s, hr)`` with the awkward cases included."""
    rng = random.Random(seed)
    plan = []
    start = date(2026, 3, 2)
    for index in range(runs):
        kind = index % 8
        samples = []
        t_s = 0
        hr = 120 + index % 25
        count = rng.randint(12, 90)
        for step in range(count):
            hr = max(70, min(205, hr + rng.randint(-6, 6)))
            if kind == 3 and step % 9 == 4:           # a pause
                samples.append((t_s, hr))
                t_s += GAP_CAP_S * rng.choice((2, 3, 6))   # 20, 30 or 60 s hole
                continue
            if kind == 4 and step % 7 == 3:
                samples.append((t_s, None))           # a lost pulse
            elif kind == 5 and step % 11 == 5:
                samples.append((t_s, int(bounds_hr(index % 6))))   # exactly on a bound
            else:
                samples.append((t_s, hr))
            t_s += SAMPLE_STEP_S
        if kind == 6:                                 # never leaves zone 0
            samples = [(t_s, 75 + (t_s % 10)) for t_s, _ in samples]
        if kind == 7:                                 # no pulse anywhere
            samples = [(t_s, None) for t_s, _ in samples]
        plan.append({
            "activity_id": 5000 + index,
            "samples": samples,
            "indoor": index % 5 == 1,
            "start": datetime.combine(start + timedelta(days=index * 2),
                                      time(9, 0), tzinfo=LA),
            "moving_s": t_s,
            "kind": kind,
        })
    return plan


def bounds_hr(index: int) -> float:
    """A boundary value, chosen per sample so both sides of each edge get used."""
    return PCTS[index % len(PCTS)] * HR_MAX


class ZoneOracleTests(LiveDatabaseCase):
    """Generated runs, every zone second recomputed in Python."""

    def setUp(self) -> None:
        super().setUp()
        self.set_config(fitness_hr_max_bpm=HR_MAX,
                        **{f"hr_zone_{n}_pct": pct for n, pct in enumerate(PCTS, 1)})
        self.plan = generate()
        for run in self.plan:
            self.conn.execute(
                "insert into runs (activity_id, type_key, indoor, start_time, "
                "start_time_local, duration_s, moving_duration_s, distance_m, avg_hr_bpm, "
                "max_hr_bpm, avg_speed_m_per_s, source_file) "
                "values (%s, %s, %s, %s, %s, %s, %s, 6000, 140, 190, 3.0, 'oracle')",
                (
                    run["activity_id"],
                    "treadmill_running" if run["indoor"] else "running",
                    run["indoor"],
                    run["start"].astimezone(UTC),
                    run["start"].replace(tzinfo=None),
                    run["moving_s"],
                    run["moving_s"],
                ),
            )
            with self.conn.cursor() as cur:
                with cur.copy(
                    "copy run_samples (activity_id, t_s, hr_bpm, speed_m_per_s, source_file) "
                    "from stdin"
                ) as copy:
                    for t_s, hr in run["samples"]:
                        copy.write_row((run["activity_id"], t_s, hr, 3.0, "oracle"))
        self.conn.commit()
        db.refresh_views(self.scratch_settings, force=True)

    # -- the comparison ---------------------------------------------------

    def test_every_zone_second_matches_the_oracle(self):
        expected = {
            run["activity_id"]: zones_for(run["samples"], HR_MAX) for run in self.plan
        }
        actual = {}
        for row in self.rows("select activity_id, zone, seconds from run_hr_zones"):
            actual.setdefault(row["activity_id"], {})[row["zone"]] = row["seconds"]

        self.assertEqual(set(actual), {key for key, value in expected.items() if value})
        for activity_id, zones in expected.items():
            if not zones:
                continue
            self.assertEqual(set(actual[activity_id]), set(range(6)),
                             f"run {activity_id} is missing a band")
            for zone in range(6):
                self.assertAlmostEqual(
                    actual[activity_id][zone], float(zones[zone]), places=9,
                    msg=f"run {activity_id} zone {zone}",
                )

    def test_the_bands_of_a_run_sum_to_its_zoned_time(self):
        for row in self.rows(
            "select activity_id, sum(seconds) as total from run_hr_zones group by 1"
        ):
            run = next(r for r in self.plan if r["activity_id"] == row["activity_id"])
            total = sum(zones_for(run["samples"], HR_MAX).values())
            self.assertAlmostEqual(row["total"], float(total), places=9)
            self.assertLessEqual(row["total"], run["moving_s"] + GAP_CAP_S)

    def test_weekly_aggregates_match_the_oracle(self):
        expected = {}
        for run in self.plan:
            zones = zones_for(run["samples"], HR_MAX)
            if not zones:
                continue
            day = run["start"].date()
            week = day - timedelta(days=day.weekday())
            for zone, seconds in zones.items():
                key = (week, zone)
                expected[key] = expected.get(key, 0.0) + seconds

        actual = {
            (date.fromisoformat(row["week"]), row["zone"]): row["seconds"]
            for row in self.rows(
                "select to_char(week_start, 'YYYY-MM-DD') as week, zone, seconds "
                "  from weekly_hr_zones"
            )
        }
        self.assertEqual(set(actual), set(expected))
        for key, seconds in expected.items():
            self.assertAlmostEqual(actual[key], float(seconds), places=9, msg=str(key))

    # -- the generator actually covers what it claims ---------------------

    def test_the_fixture_contains_the_edge_cases(self):
        pauses = [
            run for run in self.plan
            if any(b[0] - a[0] > SAMPLE_STEP_S
                   for a, b in zip(run["samples"], run["samples"][1:]))
        ]
        self.assertTrue(pauses, "no run has a pause, so the gap cap is untested")
        self.assertTrue(
            any(hr is None for run in self.plan for _, hr in run["samples"]),
            "no sample lacks a pulse",
        )
        self.assertTrue(
            any(hr is not None and hr in {pct * HR_MAX for pct in PCTS}
                for run in self.plan for _, hr in run["samples"]),
            "no sample sits exactly on a boundary",
        )
        self.assertTrue(any(run["kind"] == 7 for run in self.plan), "no silent run")
        self.assertTrue(any(run["indoor"] for run in self.plan), "no treadmill run")
        empty_bands = sum(
            1 for run in self.plan
            for zone, seconds in zones_for(run["samples"], HR_MAX).items()
            if seconds == 0
        )
        self.assertGreater(empty_bands, 0, "every band has seconds in every run")


if __name__ == "__main__":
    unittest.main()
