"""The guard: the ten worked examples of the plan, the normalisation table, and
generated cases.

Every number below was written by hand from ``docs/PHASE6_PLAN.md`` §5, not from
the function's output. The generated half mutates real-looking facts in ways that
must pass and must fail, which is the part hand-written examples cannot cover.
"""

from __future__ import annotations

import random
import unittest
from datetime import date

from collector.briefing.facts import Facts, RunFacts
from collector.briefing.message import Message
from collector.briefing.guard import WEEKLY_VERDICT, Verdict, canonical_numbers, check
from collector.briefing.message import render

DATE = date(2026, 11, 26)


def facts(**overrides) -> Facts:
    base = dict(
        date=DATE, light="yellow", reasons=("HRV below normal range",),
        sleep_missing=False, sleep_hours="7.5 h", sleep_pct="106% of usual",
        deep_rem="deep+REM 91%", bedtime=None, hrv_missing=False, hrv_ms="27 ms",
        hrv_range="31–40", hrv_band="yellow", load_state="guarded", acwr=None,
        acwr_yellow="1.3", acwr_red="1.5",
        run=RunFacts(activity_id=1, distance_km=5.5, pace_s_per_km=402.0,
                     avg_hr_bpm=148.0, indoor=False, drift_pct=None, easy=True),
    )
    base.update(overrides)
    return Facts(**base)


TEMPLATE = render(facts())
BODY = TEMPLATE.body


class NormalisationTests(unittest.TestCase):
    """§5.1, row by row."""

    def test_trailing_zeros_go(self):
        self.assertEqual(canonical_numbers("7.50"), ["7.5"])
        self.assertEqual(canonical_numbers("7.0"), ["7"])

    def test_a_decimal_comma_is_a_decimal_point(self):
        self.assertEqual(canonical_numbers("7,5"), ["7.5"])

    def test_a_unit_is_not_part_of_the_number(self):
        self.assertEqual(canonical_numbers("106%"), ["106"])
        self.assertEqual(canonical_numbers("106 %"), ["106"])
        self.assertEqual(canonical_numbers("27ms"), ["27"])
        self.assertEqual(canonical_numbers("27 ms"), ["27"])
        self.assertEqual(canonical_numbers("5.5 km"), ["5.5"])

    def test_a_pace_stays_a_pace(self):
        self.assertEqual(canonical_numbers("6:42"), ["6:42"])
        self.assertEqual(canonical_numbers("6:42/km"), ["6:42"])
        self.assertEqual(canonical_numbers("06:42"), ["6:42"])

    def test_a_pace_is_not_the_second_count(self):
        self.assertNotIn("402", canonical_numbers("6:42"))
        self.assertEqual(canonical_numbers("402"), ["402"])

    def test_a_range_is_two_numbers(self):
        for form in ("31–40", "31 - 40", "31 to 40", "31-40"):
            with self.subTest(form):
                self.assertEqual(sorted(canonical_numbers(form)), ["31", "40"])

    def test_a_sign_is_a_direction_not_a_value(self):
        self.assertEqual(canonical_numbers("+12 min later"), ["12"])
        self.assertEqual(canonical_numbers("12 min earlier"), ["12"])

    def test_a_decimal_shift_is_a_different_number(self):
        self.assertEqual(canonical_numbers("0.027 s"), ["0.027"])

    def test_no_numbers_at_all(self):
        self.assertEqual(canonical_numbers("Load not rated: no data yet."), [])


class PassTests(unittest.TestCase):
    """§5.5: five replies that keep every number."""

    def assertPasses(self, text):
        verdict = check(text, template=TEMPLATE, light="yellow")
        self.assertTrue(verdict.ok, f"{verdict.reason}:{verdict.detail}")
        self.assertTrue(verdict.body)

    def test_1_verbatim(self):
        self.assertPasses(f"Caution\n{BODY}")

    def test_2_trailing_zeros_and_unit_spacing(self):
        self.assertPasses(
            "Caution\n"
            "Sleep 7.50 h (106 % of usual), deep+REM 91%.\n"
            "HRV 27 ms, below your 31–40 range.\n"
            "Load not rated: too little recent training.\n"
            "Yesterday: 5.5 km easy, 6:42/km, avg HR 148."
        )

    def test_3_lower_case_verdict_and_reordered_lines(self):
        self.assertPasses(
            "caution\n"
            "HRV 27 ms, below your 31–40 range.\n"
            "Sleep 7.5 h (106% of usual), deep+REM 91%.\n"
            "Yesterday: 5.5 km easy, 6:42/km, avg HR 148.\n"
            "Load not rated: too little recent training."
        )

    def test_4_ascii_hyphen_and_other_wording(self):
        self.assertPasses(
            "Caution\n"
            "Sleep 7.5 h, 106% of usual, 91% deep+REM.\n"
            "HRV 27 ms, under 31-40.\n"
            "Load: too little recent training.\n"
            "Yesterday 5.5 km easy at 6:42/km, avg HR 148."
        )

    def test_5_reworded_but_complete(self):
        self.assertPasses(
            "Caution\n"
            "Sleep 7.5 h (106% of usual).\n"
            "HRV 27 ms — below 31–40.\n"
            "Load not rated: too little training, deep+REM 91%.\n"
            "Yesterday: 5.5 km, 6:42/km, 148 bpm."
        )

    def test_the_body_that_is_returned_has_no_verdict_line(self):
        verdict = check(f"Caution\n{BODY}", template=TEMPLATE, light="yellow")
        self.assertEqual(verdict.body, BODY)
        self.assertNotIn("Caution", verdict.body)


class RepeatedNumberTests(unittest.TestCase):
    """A number the template repeats only has to survive once."""

    def test_saying_a_repeated_number_once_passes(self):
        # .227 weekly dry run, 2026-11-27: the template said 5.5 three times
        # (total, outdoor, longest) and the model, naturally, once.
        template = Message("Week", ("1 run, 5.5 km.", "5.5 km outdoor; longest 5.5 km at 6:42/km."))
        verdict = check("Week\n1 run of 5.5 km outdoor this week, at 6:42/km.",
                        template=template, verdict=WEEKLY_VERDICT, max_lines=5)
        self.assertTrue(verdict.ok, f"{verdict.reason}:{verdict.detail}")

    def test_dropping_it_entirely_still_fails(self):
        template = Message("Week", ("1 run, 5.5 km.", "longest 5.5 km at 6:42/km."))
        verdict = check("Week\n1 run this week, at 6:42/km.", template=template,
                        verdict=WEEKLY_VERDICT, max_lines=5)
        self.assertEqual((verdict.reason, verdict.detail), ("number", "missing:5.5"))


class FailTests(unittest.TestCase):
    """§5.6: five replies that do not."""

    def assertFails(self, text, reason, detail=None):
        verdict = check(text, template=TEMPLATE, light="yellow")
        self.assertFalse(verdict.ok, f"expected a rejection, got {verdict}")
        self.assertEqual(verdict.reason, reason)
        if detail is not None:
            self.assertEqual(verdict.detail, detail)

    def test_1_a_changed_number(self):
        self.assertFails(
            "Caution\n"
            "Sleep 7.5 h (106% of usual), deep+REM 90%.\n"
            "HRV 27 ms, below your 31–40 range.\n"
            "Load not rated: too little recent training.\n"
            "Yesterday: 5.5 km easy, 6:42/km, avg HR 148.",
            "number", "extra:90",
        )

    def test_2_a_converted_number(self):
        self.assertFails(
            "Caution\n"
            "Sleep 7.5 h (106% of usual), deep+REM 91%.\n"
            "HRV 0.027 s, below your 31–40 range.\n"
            "Load not rated: too little recent training.\n"
            "Yesterday: 5.5 km easy, 6:42/km, avg HR 148.",
            "number", "extra:0.027",
        )

    def test_3_the_wrong_verdict(self):
        self.assertFails(f"Ready\n{BODY}", "light")

    def test_4_an_invented_number_in_advice(self):
        self.assertFails(
            f"Caution\n{BODY} Aim for 8 h tonight.",
            "number", "extra:8",
        )

    def test_5_too_long(self):
        self.assertFails(
            f"Caution\n{BODY}\nTry to sleep earlier.", "length"
        )

    def test_no_output(self):
        self.assertFails("", "empty")
        self.assertFails("   \n\n ", "empty")

    def test_no_verdict_line(self):
        self.assertFails(BODY, "light")

    def test_a_dropped_number(self):
        self.assertFails(
            "Caution\n"
            "Sleep 7.5 h (106% of usual), deep+REM 91%.\n"
            "HRV 27 ms, below your 31–40 range.\n"
            "Load not rated: too little recent training.\n"
            "Yesterday: 5.5 km easy, avg HR 148.",
            "number", "missing:6:42",
        )

    def test_another_lights_word_anywhere(self):
        self.assertFails(f"Caution\n{BODY.replace('below your', 'green:')}", "light")

    def test_a_line_that_is_too_wide(self):
        self.assertFails(
            f"Caution\n{BODY}\n" + "x" * 71, "length"
        )


class LightTests(unittest.TestCase):
    def test_the_verdict_must_be_the_first_line(self):
        verdict = check(f"Caution: {BODY}", template=TEMPLATE, light="yellow")
        self.assertEqual(verdict.reason, "light")

    def test_synonyms_are_accepted(self):
        for line, light in (("Ready", "green"), ("Caution", "yellow"),
                            ("Rest", "red"), ("Unknown", "unknown")):
            template = render(facts(light=light, reasons=(), sleep_missing=False))
            with self.subTest(light):
                verdict = check(f"{line}\n{template.body}", template=template, light=light)
                self.assertTrue(verdict.ok, f"{verdict.reason}:{verdict.detail}")

    def test_rest_is_not_scanned_anywhere(self):
        """A good rewording must not be rejected for "the rest of the night"."""
        template = render(facts(light="red", reasons=("HRV well below normal range",)))
        text = f"Rest\nSleep 7.5 h (106% of usual), deep+REM 91% is the rest of the story."
        # Longer than one line is fine to *not* be rejected for the word "rest":
        # whatever the verdict, it must not be the light check.
        verdict = check(text, template=template, light="red")
        self.assertNotEqual(verdict.detail, "other verdict 'rest'")

    def test_a_red_day_still_accepts_its_own_word(self):
        template = render(facts(light="red"))
        verdict = check(f"Rest\n{template.body}", template=template, light="red")
        self.assertTrue(verdict.ok, f"{verdict.reason}:{verdict.detail}")


class GeneratedTests(unittest.TestCase):
    """§5.7: mutating real-looking facts, in ways that must pass and must fail."""

    def build(self, rng: random.Random) -> Facts:
        hours = rng.choice(["5.0 h", "6.5 h", "7.5 h", "8.0 h", "9.5 h"])
        pace = rng.choice([280, 300, 330, 359.6, 402, 450])
        from collector.briefing.facts import fmt_pace

        return facts(
            light=rng.choice(["green", "yellow", "red"]),
            sleep_hours=hours,
            sleep_pct=f"{rng.randint(60, 140)}% of usual",
            deep_rem=f"deep+REM {rng.randint(60, 99)}%",
            hrv_ms=f"{rng.randint(18, 90)} ms",
            hrv_range=f"{rng.randint(20, 40)}–{rng.randint(41, 60)}",
            hrv_band=rng.choice(["green", "yellow", "red"]),
            load_state=rng.choice(["rated", "guarded", "missing"]),
            acwr=rng.choice([0.42, 0.86, 1.12, 1.42, 1.62, 2.18]),
            run=RunFacts(activity_id=1, distance_km=rng.choice([3.2, 5.5, 10.0, 21.1]),
                         pace_s_per_km=float(pace), avg_hr_bpm=float(rng.randint(120, 170)),
                         indoor=rng.random() < 0.2, drift_pct=None, easy=True),
        )

    def verdict_for(self, template, light, body):
        return check(f"{template.word}\n{body}", template=template, light=light)

    def test_a_hundred_and_twenty_mornings(self):
        rng = random.Random(20261126)
        checked = 0
        for _ in range(120):
            fact_set = self.build(rng)
            template = render(fact_set)

            # The template itself always passes.
            self.assertTrue(self.verdict_for(template, fact_set.light, template.body).ok)

            # Whitespace and unit spacing never break it.
            loosened = template.body.replace(" h", "  h").replace("% of", " % of")
            self.assertTrue(self.verdict_for(template, fact_set.light, loosened).ok)

            # Every number plus one is caught.
            numbers = canonical_numbers(template.body)
            if numbers:
                number = rng.choice(numbers)
                if number.isdigit():
                    mutated = template.body.replace(number, str(int(number) + 1), 1)
                    if mutated != template.body:
                        verdict = self.verdict_for(template, fact_set.light, mutated)
                        self.assertFalse(verdict.ok, mutated)
                        self.assertEqual(verdict.reason, "number")

            # Dropping a number is caught.
            if numbers:
                number = numbers[0]
                without = template.body.replace(number, "", 1)
                if without != template.body:
                    verdict = self.verdict_for(template, fact_set.light, without)
                    self.assertFalse(verdict.ok, without)
                    self.assertEqual(verdict.reason, "number")

            # A fifth line is caught.
            longer = f"{template.body}\nOne more line."
            self.assertEqual(
                self.verdict_for(template, fact_set.light, longer).reason, "length"
            )

            # Swapping the verdict is caught.
            other = "Ready" if fact_set.light != "green" else "Rest"
            swapped = check(f"{other}\n{template.body}", template=template, light=fact_set.light)
            self.assertFalse(swapped.ok)
            self.assertEqual(swapped.reason, "light")
            checked += 1
        self.assertEqual(checked, 120)


class VerdictShapeTests(unittest.TestCase):
    def test_a_verdict_is_frozen_and_has_no_state(self):
        verdict = Verdict(True, body="x")
        with self.assertRaises(Exception):
            verdict.ok = False  # type: ignore[misc]

    def test_ok_carries_the_body_and_the_rest_does_not(self):
        ok = check(f"Caution\n{BODY}", template=TEMPLATE, light="yellow")
        bad = check("nope", template=TEMPLATE, light="yellow")
        self.assertIsNotNone(ok.body)
        self.assertIsNone(bad.body)


if __name__ == "__main__":
    unittest.main()
