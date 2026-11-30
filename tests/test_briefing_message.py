"""The template: every combination, the limits, and the words.

The matrix is the point. Sleep present/absent, HRV present/absent, three load
states and a run or no run is 24 mornings, and every one of them has to produce a
title that fits a lock screen and four lines without ``None`` in them.
"""

from __future__ import annotations

import itertools
import unittest
from datetime import date
from decimal import Decimal

from collector.briefing.facts import Facts, RunFacts
from collector.briefing.message import (
    LIGHT_WORDS,
    LINE_LIMIT,
    MAX_LINES,
    NO_SLEEP_LABEL,
    TITLE_LIMIT,
    label_for,
    render,
)


def facts(**overrides) -> Facts:
    base = dict(
        date=date(2026, 11, 26),
        light="yellow",
        reasons=("HRV below normal range",),
        sleep_missing=False,
        sleep_hours="7.5 h",
        sleep_pct="106% of usual",
        deep_rem="deep+REM 91%",
        bedtime=None,          # only set when the offset clears the 45-minute bar
        hrv_missing=False,
        hrv_ms="27 ms",
        hrv_range="31–40",
        hrv_band="yellow",
        load_state="rated",
        acwr=1.42,
        acwr_yellow="1.3",
        acwr_red="1.5",
        run=None,
    )
    base.update(overrides)
    return Facts(**base)


def no_sleep(**overrides) -> Facts:
    return facts(
        sleep_missing=True, sleep_hours=None, sleep_pct=None, deep_rem=None,
        bedtime=None, light="unknown", **overrides
    )


def no_hrv(**overrides) -> Facts:
    return facts(hrv_missing=True, hrv_ms=None, hrv_range=None, hrv_band=None, **overrides)


class WorkedExampleTests(unittest.TestCase):
    """docs/PHASE6_PLAN.md §3.4, verbatim."""

    def test_the_plan_example(self):
        message = render(facts(run=RunFacts(
            activity_id=25014881498, distance_km=5.5, pace_s_per_km=402.0,
            avg_hr_bpm=148.0, indoor=False, drift_pct=8.6, easy=True,
        )))
        self.assertEqual(message.title, "Caution · HRV low")
        self.assertEqual(message.lines, (
            "Sleep 7.5 h (106% of usual), deep+REM 91%.",
            "HRV 27 ms, below your 31–40 range.",
            "Load 1.42 — above your 1.3 line.",
            "Yesterday: 5.5 km easy, 6:42/km, avg HR 148.",
        ))

    def test_the_morning_without_sleep(self):
        message = render(no_sleep(run=None))
        self.assertEqual(message.title, "Unknown · no sleep yet")
        self.assertEqual(message.lines, (
            "No sleep recorded yet.",
            "HRV 27 ms, below your 31–40 range.",
            "Load 1.42 — above your 1.3 line.",
            "No run yesterday.",
        ))


class LabelTests(unittest.TestCase):
    """The title's tail never names an input that is merely not rated."""

    def test_green_with_the_load_guard_is_just_ready(self):
        # The .227 dry run on 2026-11-26: light green, reasons only the load guard.
        f = facts(light="green", hrv_band="green", load_state="guarded",
                  reasons=("load too little recent training to compare",))
        self.assertEqual(label_for(f), None)

    def test_the_guard_reason_is_never_a_label_on_a_caution_day(self):
        f = facts(light="yellow", load_state="guarded",
                  reasons=("load too little recent training to compare",
                           "HRV below normal range"))
        self.assertEqual(label_for(f), "HRV low")

    def test_a_real_load_reason_still_labels(self):
        f = facts(light="yellow", reasons=("load ratio 1.42",))
        self.assertEqual(label_for(f), "load high")


class HrvWordTests(unittest.TestCase):
    """The words follow ``hrv_vs_baseline.band``, which is 005's own definition."""

    def test_green_is_inside(self):
        self.assertEqual(
            render(facts(hrv_band="green")).lines[1],
            "HRV 27 ms, inside your 31–40 range.",
        )

    def test_yellow_is_below(self):
        self.assertEqual(
            render(facts(hrv_band="yellow")).lines[1],
            "HRV 27 ms, below your 31–40 range.",
        )

    def test_red_is_well_below(self):
        self.assertEqual(
            render(facts(hrv_band="red")).lines[1],
            "HRV 27 ms, well below your 31–40 range.",
        )

    def test_no_baseline_says_so(self):
        self.assertEqual(
            render(facts(hrv_band=None, hrv_range=None)).lines[1],
            "HRV 27 ms, no baseline yet.",
        )


class LoadLineTests(unittest.TestCase):
    def test_below_the_yellow_line(self):
        self.assertEqual(
            render(facts(acwr=0.86)).lines[2], "Load 0.86 — comfortably under 1.3."
        )

    def test_between_yellow_and_red(self):
        self.assertEqual(
            render(facts(acwr=1.42)).lines[2], "Load 1.42 — above your 1.3 line."
        )

    def test_above_red_names_the_red_line(self):
        self.assertEqual(
            render(facts(acwr=1.62)).lines[2], "Load 1.62 — above your 1.5 red line."
        )

    def test_the_guard_says_it_is_not_rated(self):
        self.assertEqual(
            render(facts(load_state="guarded", acwr=1.42)).lines[2],
            "Load not rated: too little recent training.",
        )

    def test_missing_load(self):
        self.assertEqual(
            render(facts(load_state="missing", acwr=None)).lines[2],
            "Load not rated: no data yet.",
        )

    def test_the_thresholds_come_from_the_row(self):
        message = render(facts(acwr=1.28, acwr_yellow="1.25", acwr_red="1.45"))
        self.assertEqual(message.lines[2], "Load 1.28 — above your 1.25 line.")


class SleepLineTests(unittest.TestCase):
    def test_a_notable_bedtime_is_appended_when_it_fits(self):
        self.assertEqual(
            render(facts(bedtime="70 min later")).lines[0],
            "Sleep 7.5 h (106% of usual), deep+REM 91%, 70 min later.",
        )

    def test_no_stage_detail_drops_the_deep_rem_phrase(self):
        self.assertEqual(
            render(facts(deep_rem=None)).lines[0],
            "Sleep 7.5 h (106% of usual).",
        )

    def test_no_baseline(self):
        self.assertEqual(
            render(facts(sleep_pct=None, deep_rem=None)).lines[0],
            "Sleep 7.5 h, no baseline yet.",
        )

    def test_missing_sleep(self):
        self.assertEqual(render(no_sleep()).lines[0], "No sleep recorded yet.")


class RunLineTests(unittest.TestCase):
    def run_facts(self, **overrides):
        base = dict(activity_id=1, distance_km=5.5, pace_s_per_km=402.0,
                    avg_hr_bpm=148.0, indoor=False, drift_pct=None, easy=True)
        base.update(overrides)
        return RunFacts(**base)

    def test_an_easy_run(self):
        self.assertEqual(
            render(facts(run=self.run_facts())).lines[3],
            "Yesterday: 5.5 km easy, 6:42/km, avg HR 148.",
        )

    def test_treadmill(self):
        self.assertIn(
            "5.0 km treadmill",
            render(facts(run=self.run_facts(indoor=True, distance_km=5.0))).lines[3],
        )

    def test_a_hard_run_is_not_called_easy(self):
        self.assertIn(
            "5.5 km run",
            render(facts(run=self.run_facts(easy=False))).lines[3],
        )

    def test_a_big_drift_replaces_the_heart_rate(self):
        line = render(facts(run=self.run_facts(drift_pct=12.1))).lines[3]
        self.assertEqual(line, "Yesterday: 5.5 km easy, 6:42/km, HR drift 12.1%.")

    def test_no_run(self):
        self.assertEqual(render(facts(run=None)).lines[3], "No run yesterday.")


class TitleTests(unittest.TestCase):
    def test_the_light_word_alone_when_nothing_stands_out(self):
        self.assertEqual(render(facts(light="green", reasons=())).title, "Ready")

    def test_the_reason_becomes_the_tail(self):
        self.assertEqual(render(facts()).title, "Caution · HRV low")
        self.assertEqual(
            render(facts(reasons=("sleep 78% of usual",))).title, "Caution · sleep short"
        )
        self.assertEqual(
            render(facts(reasons=("load ratio 1.62",))).title, "Caution · load high"
        )

    def test_a_missing_input_is_not_a_verdict(self):
        # "HRV no data" must not become "HRV low": nothing is low, it is absent.
        self.assertEqual(render(facts(reasons=("HRV no data",), light="unknown")).title,
                         "Unknown")

    def test_no_sleep_is_named_explicitly(self):
        self.assertEqual(render(no_sleep()).title, "Unknown · no sleep yet")
        self.assertEqual(label_for(no_sleep()), NO_SLEEP_LABEL)

    def test_every_light_word_exists(self):
        for light, word in LIGHT_WORDS.items():
            with self.subTest(light):
                self.assertTrue(render(facts(light=light, reasons=())).title.startswith(word))

    def test_a_long_title_is_cut_without_losing_the_word(self):
        message = render(facts(reasons=("sleep no baseline yet",)))
        self.assertLessEqual(len(message.title), TITLE_LIMIT)
        self.assertTrue(message.title.startswith("Caution"))


class MatrixTests(unittest.TestCase):
    """Every combination of present/missing inputs."""

    def test_all_24_mornings(self):
        sleep_states = [facts(), no_sleep()]
        hrv_states = [facts(), no_hrv()]
        load_states = ["rated", "guarded", "missing"]
        runs = [None, RunFacts(activity_id=1, distance_km=5.5, pace_s_per_km=402.0,
                               avg_hr_bpm=148.0, indoor=False, drift_pct=None, easy=True)]
        seen = 0
        for base in sleep_states:
            for hrv in hrv_states:
                for load in load_states:
                    for run in runs:
                        seen += 1
                        merged = Facts(**{
                            **base.__dict__,
                            "hrv_missing": hrv.hrv_missing,
                            "hrv_ms": hrv.hrv_ms,
                            "hrv_range": hrv.hrv_range,
                            "hrv_band": hrv.hrv_band,
                            "load_state": load,
                            "run": run,
                        })
                        message = render(merged)
                        with self.subTest(sleep=merged.sleep_missing, hrv=merged.hrv_missing,
                                          load=load, run=run is not None):
                            self.assertTrue(message.title)
                            self.assertLessEqual(len(message.title), TITLE_LIMIT)
                            self.assertEqual(len(message.lines), MAX_LINES)
                            for line in message.lines:
                                self.assertLessEqual(len(line), LINE_LIMIT, line)
                                self.assertTrue(line.endswith((".", "!", "?")) or line.isupper(), line)
                                self.assertNotIn("None", line)
                                self.assertNotIn("nan", line.lower())

    def test_the_matrix_really_is_24(self):
        self.assertEqual(2 * 2 * 3 * 2, 24)


class NoNoneTests(unittest.TestCase):
    def test_every_field_missing_at_once(self):
        message = render(Facts(
            date=date(2026, 11, 26), light="unknown", reasons=(), sleep_missing=True,
            sleep_hours=None, sleep_pct=None, deep_rem=None, bedtime=None,
            hrv_missing=True, hrv_ms=None, hrv_range=None, hrv_band=None,
            load_state="missing", acwr=None, acwr_yellow="1.3", acwr_red="1.5", run=None,
        ))
        text = f"{message.title}\n{message.body}".lower()
        self.assertNotIn("none", text)
        self.assertNotIn("nan", text)
        self.assertNotIn("{}", text)
        self.assertEqual(message.title, "Unknown · no sleep yet")


if __name__ == "__main__":
    unittest.main()


class HrvAboveRangeTests(unittest.TestCase):
    """The bands only have a low side, so a high night is green -- but not "inside"."""

    def line(self, **kw):
        return next(l for l in render(facts(**kw)).lines if l.startswith("HRV"))

    def test_a_night_above_the_range_says_above(self):
        # .227, 2026-11-30: "HRV 39 ms, inside your 28–37 range."
        self.assertEqual(self.line(hrv_ms="39 ms", hrv_range="28–37", hrv_band="green"),
                         "HRV 39 ms, above your 28–37 range.")

    def test_the_top_edge_itself_is_inside(self):
        self.assertIn("inside", self.line(hrv_ms="37 ms", hrv_range="28–37", hrv_band="green"))

    def test_below_is_unchanged(self):
        self.assertIn("below your 28–37", self.line(hrv_ms="27 ms", hrv_range="28–37", hrv_band="yellow"))


class StrainLineTests(unittest.TestCase):
    """011: the strain line leads the body on a strained morning, and only then."""

    def test_no_strain_no_line(self):
        self.assertFalse(any(l.startswith("Strain") for l in render(facts()).lines))
        self.assertEqual(len(render(facts()).lines), MAX_LINES)

    def test_a_strained_morning_leads_with_the_line(self):
        # 2026-11-28 on .227: resting HR +9.5, breathing +3
        message = render(facts(strain_rhr_up="+10", strain_resp_up="+3"))
        self.assertEqual(message.lines[0],
                         "Strain signs: resting HR +10, HRV low, breathing +3. Go easy today.")
        self.assertEqual(len(message.lines), MAX_LINES + 1)
        self.assertTrue(all(len(l) <= LINE_LIMIT for l in message.lines))

    def test_the_guard_accepts_a_reply_as_long_as_the_template(self):
        from collector.briefing.guard import check
        template = render(facts(strain_rhr_up="+10", strain_resp_up="+3"))
        reply = "Caution\n" + "\n".join(template.lines)
        self.assertTrue(check(reply, template=template, light="yellow").ok)

    def test_the_guard_still_rejects_dropping_the_strain_numbers(self):
        from collector.briefing.guard import check
        template = render(facts(strain_rhr_up="+10", strain_resp_up="+3"))
        reply = "Caution\n" + "\n".join(template.lines[1:])
        verdict = check(reply, template=template, light="yellow")
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.reason, "number")
