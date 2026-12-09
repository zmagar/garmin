"""The CI skip contract: which tests may skip, and whether a run kept to it.

Everything here is pure so it can be unit-tested without a database
(``tests/test_ci_checks.py``). The skip **set** is read from the real
``unittest.TestResult`` by ``.github/run_tests.py`` -- never parsed out of the pretty
verbose log, where a long id or a docstring wraps onto extra lines and a reason string can
itself contain the word "skipped".
"""

from __future__ import annotations

import sys

#: The whole by-design set. Both are complements: they fire because the dependency IS
#: installed, so the "dependency is missing" path cannot be exercised in CI.
ALLOWED = frozenset(
    {
        "tests.test_fit.FitAvailabilityTests"
        ".test_a_missing_fitdecode_is_reported_as_a_parse_error",
        "tests.test_metrics.MetricsUnavailableTests"
        ".test_a_missing_library_is_reported_with_a_usable_message",
    }
)


def test_id(test: object) -> str:
    """``tests.test_mod.Class.method`` for a ``unittest`` test case.

    ``unittest`` gives no single attribute with the whole path: ``id()`` has it, but a
    ``_SubTest`` prefixes its parent, so both are normalised here.
    """
    name = test.id() if hasattr(test, "id") else str(test)
    if " " in name:                      # "_SubTest" style: "id (param=1)"
        name = name.split(" ", 1)[0]
    return name


def verdict(skipped: object) -> tuple[set[str], set[str]]:
    """``(unexpected, missing)`` for an iterable of skipped tests or ids.

    Both must be empty. ``unexpected`` is the obvious failure; ``missing`` means an
    allowed test did **not** skip, which means its dependency is absent and the two
    complements have quietly stopped being complements.
    """
    found = {test_id(item[0] if isinstance(item, tuple) else item) for item in skipped}
    return found - ALLOWED, ALLOWED - found


def main(args: list[str]) -> int:
    """Read skipped ids (one per line) and apply the contract.

    Kept for checking a saved list by hand; CI uses ``run_tests.py`` so the ids come from
    the run itself.
    """
    if len(args) != 1:
        print("usage: check_skips.py <file with one skipped test id per line>")
        return 2
    with open(args[0], encoding="utf-8") as handle:
        found = {line.strip() for line in handle if line.strip()}
    unexpected, missing = verdict(found)
    for name in sorted(unexpected):
        print(f"::error::{name} skipped; only the two availability tests may skip")
    for name in sorted(missing):
        print(f"::error::{name} did not skip, which means its dependency is missing")
    return 1 if unexpected or missing else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
