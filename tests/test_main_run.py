"""`collector run` wiring: the manual path hands run_cycle a *factory*, not a store.

A regression test for a crash found on .227: `_run_once` passed
`_fixed_store(store)` (an already-built context manager) where `run_cycle`
expects a zero-argument callable, so every `collector run` died with
"ContextDecorator.__call__() missing 1 required positional argument". The cycle
tests call run_cycle directly, so nothing exercised this line before.
"""

import contextlib
import sys
import types
import unittest
from unittest import mock

from collector import __main__ as cli


class _State:
    counters: dict = {}
    last_run_success_at = None


class RunOnceWiringTests(unittest.TestCase):
    def test_run_passes_a_callable_store_factory(self):
        store = mock.Mock()
        store.read.return_value = _State()
        seen = {}

        def fake_run_cycle(*, settings, metrics, store_factory):
            # Exactly how run_cycle uses it: call it, then enter the result.
            with store_factory() as entered:
                seen["store"] = entered
            return mock.Mock(line=lambda: "run: ok", error=None, exit_code=0)

        fake_db = types.SimpleNamespace(
            connect=lambda settings: contextlib.nullcontext(object()),
            DbStateStore=lambda conn: store,
        )
        fake_runcycle = types.SimpleNamespace(run_cycle=fake_run_cycle)
        metrics = mock.Mock()

        with mock.patch.dict(sys.modules, {"collector.db": fake_db, "collector.runcycle": fake_runcycle}), \
             mock.patch.object(cli, "Settings") as settings_cls, \
             mock.patch.object(cli, "DbSettings"), \
             mock.patch.object(cli, "_metrics_or_none", return_value=(metrics, 0)):
            import collector
            with mock.patch.object(collector, "db", fake_db, create=True), \
                 mock.patch.object(collector, "runcycle", fake_runcycle, create=True):
                code = cli._run_once(types.SimpleNamespace())

        self.assertEqual(code, 0)
        self.assertIs(seen["store"], store)


if __name__ == "__main__":
    unittest.main()
