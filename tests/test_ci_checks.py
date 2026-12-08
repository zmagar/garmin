"""The CI skip contract itself (``.github/check_skips.py``).

The contract is only worth anything if it fails in both directions and if the two allowed
test ids still name tests that exist. Both are checked here, without a database.
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / ".github" / "check_skips.py"

FIT = (
    "tests.test_fit.FitAvailabilityTests"
    ".test_a_missing_fitdecode_is_reported_as_a_parse_error"
)
METRICS = (
    "tests.test_metrics.MetricsUnavailableTests"
    ".test_a_missing_library_is_reported_with_a_usable_message"
)


def load_check_skips():
    spec = importlib.util.spec_from_file_location("check_skips", CHECK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AllowedSetTests(unittest.TestCase):
    def setUp(self):
        self.check = load_check_skips()

    def test_the_allowed_set_is_exactly_the_two_availability_tests(self):
        self.assertEqual(self.check.ALLOWED, frozenset({FIT, METRICS}))

    def test_both_allowed_ids_name_real_tests(self):
        """If a test is renamed, the contract silently stops covering it."""
        for name in sorted(self.check.ALLOWED):
            with self.subTest(name):
                module_name, class_name, method = name.rsplit(".", 2)
                module = importlib.import_module(module_name)
                case = getattr(module, class_name)
                self.assertTrue(callable(getattr(case, method)))


class VerdictTests(unittest.TestCase):
    def setUp(self):
        self.check = load_check_skips()

    def test_a_clean_run_with_both_complements_passes(self):
        self.assertEqual(self.check.verdict([FIT, METRICS]), (set(), set()))

    def test_an_extra_skip_fails(self):
        unexpected, missing = self.check.verdict(
            [FIT, METRICS, "tests.test_db_live.LiveDatabaseTests.test_x"]
        )
        self.assertEqual(unexpected, {"tests.test_db_live.LiveDatabaseTests.test_x"})
        self.assertEqual(missing, set())

    def test_a_missing_complement_fails(self):
        """A dependency that failed to install must not pass unnoticed."""
        unexpected, missing = self.check.verdict([FIT])
        self.assertEqual(unexpected, set())
        self.assertEqual(missing, {METRICS})

    def test_nothing_skipped_fails_because_both_complements_are_expected(self):
        self.assertEqual(self.check.verdict([]), (set(), {FIT, METRICS}))

    def test_pairs_from_a_unittest_result_are_accepted(self):
        """``TestResult.skipped`` holds ``(test, reason)`` pairs, not bare names."""
        pair = (FakeTest(FIT), "fitdecode is installed here")
        self.assertEqual(self.check.verdict([pair, (FakeTest(METRICS), "x")]), (set(), set()))

    def test_a_subtest_id_is_reduced_to_its_case(self):
        self.assertEqual(self.check.test_id(FakeTest(f"{FIT} (night=1)")), FIT)


class FakeTest:
    """The one method ``check_skips.test_id`` uses."""

    def __init__(self, name):
        self._name = name

    def id(self):
        return self._name


if __name__ == "__main__":
    unittest.main()
