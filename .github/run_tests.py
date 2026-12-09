"""Run the whole suite the way CI does, and enforce the skip contract.

``python -m unittest discover -s tests -t . -v`` prints exactly what a human wants, but its
skip list has to be *reconstructed* from wrapped lines. This runs the same discovery and
reads the skips off the result object instead, then applies ``check_skips.ALLOWED``.

CI runs this one command; locally it works too, with or without a database (without
``GARMIN_TEST_PG`` it will fail the contract, which is the honest answer: 234 skips is what
a machine without Postgres looks like).

Exit codes: 0 = every test passed and only the two availability tests skipped;
1 = a failure, an error, or a skip that is not allowed; 2 = nothing was discovered.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_skips import verdict  # noqa: E402  (after the path fix above)


def main() -> int:
    suite = unittest.defaultTestLoader.discover("tests", top_level_dir=".")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    skipped = list(result.skipped)
    print()
    print(f"RESULT: ran={result.testsRun} failures={len(result.failures)} "
          f"errors={len(result.errors)} skipped={len(skipped)}")

    unexpected, missing = verdict(skipped)
    for test, reason in skipped:
        print(f"SKIPPED: {test.id()} -- {reason}")
    for name in sorted(unexpected):
        print(f"::error::{name} skipped; only the two availability tests may skip")
    for name in sorted(missing):
        print(f"::error::{name} did not skip, which means its dependency is missing")

    if result.testsRun == 0:
        print("::error::no tests were discovered")
        return 2
    if result.failures or result.errors or unexpected or missing:
        return 1
    print("the skip contract holds: exactly the two availability tests skipped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
