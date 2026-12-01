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

        def fake_run_cycle(*, settings, metrics, store_factory, zone_name=None):
            # Exactly how run_cycle uses it: call it, then enter the result.
            with store_factory() as entered:
                seen["store"] = entered
            return mock.Mock(line=lambda: "run: ok", error=None, exit_code=0)

        fake_db = types.SimpleNamespace(
            connect=lambda settings: contextlib.nullcontext(object()),
            DbStateStore=lambda conn, settings=None: store,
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

    def test_the_store_is_built_with_the_db_settings_it_needs_to_refresh(self):
        # Without settings, DbStateStore.refresh_views refuses -- which would leave
        # run_hr_drift stale after every `collector run`. Assert the wiring directly.
        seen = {}

        def store_factory(conn, settings=None):
            seen["settings"] = settings
            store = mock.Mock()
            store.read.return_value = _State()
            return store

        fake_db = types.SimpleNamespace(
            connect=lambda settings: contextlib.nullcontext(object()),
            DbStateStore=store_factory,
        )
        fake_runcycle = types.SimpleNamespace(
            run_cycle=lambda **kwargs: mock.Mock(line=lambda: "run: ok", error=None, exit_code=0)
        )
        with mock.patch.dict(sys.modules, {"collector.db": fake_db, "collector.runcycle": fake_runcycle}), \
             mock.patch.object(cli, "Settings"), \
             mock.patch.object(cli, "DbSettings") as db_settings_cls, \
             mock.patch.object(cli, "_metrics_or_none", return_value=(mock.Mock(), 0)):
            import collector
            with mock.patch.object(collector, "db", fake_db, create=True), \
                 mock.patch.object(collector, "runcycle", fake_runcycle, create=True):
                code = cli._run_once(types.SimpleNamespace())

        self.assertEqual(code, 0)
        self.assertIs(seen["settings"], db_settings_cls.from_env.return_value)


class RefreshViewsCommandTests(unittest.TestCase):
    """`collector refresh-views`: prints the timing, and fails loudly when it must."""

    def run_command(self, *, durations=None, error=None, force=False):
        calls = {}

        def fake_refresh(settings, *, force=False):   # noqa: ARG001 - signature matters
            calls["force"] = force
            if error is not None:
                raise error
            return durations or {}

        fake_db = types.SimpleNamespace(refresh_views=fake_refresh)
        import collector
        import io
        from contextlib import redirect_stdout

        stdout = io.StringIO()
        with mock.patch.object(cli, "DbSettings"), \
             mock.patch.object(collector, "db", fake_db, create=True), \
             redirect_stdout(stdout):
            code = cli._run_refresh_views(types.SimpleNamespace(force=force))
        return code, stdout.getvalue(), calls

    def test_it_prints_one_line_per_view(self):
        code, out, calls = self.run_command(durations={"run_hr_drift": 0.412})
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "refresh-views: run_hr_drift 412 ms")
        self.assertFalse(calls["force"])

    def test_nothing_to_refresh_is_not_an_error(self):
        code, out, _calls = self.run_command(durations={})
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "refresh-views: nothing to refresh")

    def test_force_is_passed_through(self):
        _code, _out, calls = self.run_command(durations={"run_hr_drift": 0.0}, force=True)
        self.assertTrue(calls["force"])

    def test_a_failure_exits_one(self):
        # ``collector.__main__._database_failures()`` imports the real DbError, so
        # the fake module only has to provide refresh_views.
        from collector.db import DbError

        error = DbError("refresh of run_hr_drift failed: deadlock detected")
        code, out, _calls = self.run_command(error=error)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")


if __name__ == "__main__":
    unittest.main()


class FixedTests(unittest.TestCase):
    """The heat-fit dry-run line: numeric columns at fixed places."""

    def test_a_long_numeric_is_cut_to_its_places(self):
        from decimal import Decimal

        from collector.__main__ import _fixed

        long_r2 = Decimal("0.0044459782659548797707274824182400100711392970084920349")
        self.assertEqual(_fixed(long_r2, 4), "0.0044")
        self.assertEqual(_fixed(Decimal("0.00402021186256267"), 5, signed=True), "+0.00402")
        self.assertEqual(_fixed(None, 4), "-")
