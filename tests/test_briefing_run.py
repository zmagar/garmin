"""The orchestration: every decision path, with the world faked.

The database touchpoints are replaced with an in-memory log (the real SQL is
covered by ``tests/test_briefing_live.py``), and the two network calls are plain
callables, so a whole morning can be replayed without a socket or a server.
"""

from __future__ import annotations

import unittest
from datetime import date, datetime, time
from unittest import mock

from collector import db
from collector.briefing import llm as llm_module
from collector.briefing import run as run_module
from collector.briefing.facts import RunFacts
from collector.briefing.message import render
from collector.briefing.notify import NotifyResult
from collector.config import BriefingSettings
from tests.support import QuietLogs
from tests.test_briefing_message import facts as make_facts

DAY = date(2026, 11, 26)
RUN = RunFacts(activity_id=1, distance_km=5.5, pace_s_per_km=402.0,
               avg_hr_bpm=148.0, indoor=False, drift_pct=None, easy=True)
FACTS = make_facts(run=RUN)
NO_SLEEP_FACTS = make_facts(
    run=RUN, sleep_missing=True, sleep_hours=None, sleep_pct=None, deep_rem=None,
    bedtime=None, light="unknown",
)


def at(hour: int, minute: int = 0) -> datetime:
    return datetime.combine(DAY, time(hour, minute))


class FakeStore:
    def __init__(self, busy: bool = False) -> None:
        self.busy = busy
        self.locked = False

    def try_lock(self) -> bool:
        if self.busy:
            return False
        self.locked = True
        return True

    def unlock(self) -> None:
        self.locked = False


class FakeMetrics:
    def __init__(self) -> None:
        self.sent: list[tuple[str, float]] = []
        self.fallbacks: list[str] = []
        self.checks: list[str] = []
        self.llm_seconds: list[float] = []

    def record_briefing_sent(self, source: str, epoch: float) -> None:
        self.sent.append((source, epoch))

    def count_briefing_fallback(self, reason: str) -> None:
        self.fallbacks.append(reason)

    def count_briefing_check(self, result: str) -> None:
        self.checks.append(result)

    def record_briefing_llm_duration(self, seconds: float) -> None:
        self.llm_seconds.append(seconds)


class FakeRow:
    def __init__(self, status: str, source=None, attempts: int = 0) -> None:
        self.status = status
        self.source = source
        self.attempts = attempts
        self.error = None
        self.title = None
        self.body = None
        self.sent_at = None


class BriefingCase(QuietLogs):
    """Patches the four database touchpoints with a dict of rows."""

    def setUp(self) -> None:
        super().setUp()
        self.rows: dict[date, FakeRow] = {}
        self.facts = FACTS
        self.fetches = 0
        self.sends: list[tuple[str, str]] = []
        self.rewrites: list[dict] = []
        self.metrics = FakeMetrics()
        # No model unless a test asks for one: the default model is the real local
        # gemma, and on a host where Ollama answers (.227) the "template" tests would
        # quietly get a reworded body. They only passed elsewhere because the call
        # failed and fell back.
        self.briefing = BriefingSettings.from_env({"HA_TOKEN": "token", "BRIEFING_LLM_MODEL": ""})
        self._patchers = [
            # A test that reaches the real model is a broken test, wherever it runs.
            # The briefing swallows model errors (it falls back to the template), so
            # raising here would pass unnoticed: record the call and fail afterwards.
            mock.patch.object(run_module.llm_module, "reword", self._no_network),
            mock.patch.object(db, "read_briefing_row", self._read),
            mock.patch.object(db, "claim_briefing", self._claim),
            mock.patch.object(db, "finish_briefing", self._finish),
            mock.patch.object(
                run_module.facts_module, "gather", lambda conn, day: self.facts
            ),
        ]
        for patcher in self._patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _no_network(self, **_kwargs):
        if not hasattr(self, "_model_calls"):
            self._model_calls = 0
            self.addCleanup(self._assert_no_model_call)
        self._model_calls += 1
        raise llm_module.LlmError("test called the real model")

    def _assert_no_model_call(self):
        self.assertEqual(self._model_calls, 0,
                         "a briefing test reached the real model; pass rewrite= or no model")

    # -- the fake database -------------------------------------------------

    def _read(self, _conn, day):
        return self.rows.get(day)

    def _claim(self, _conn, day, force: bool = False):
        row = self.rows.get(day)
        if row is not None and row.status == "sent" and not force:
            return None
        if row is None:
            row = FakeRow("sending", attempts=1)
            self.rows[day] = row
        else:
            row.status = "sending"
            row.attempts += 1
        return row.attempts

    def _finish(self, _conn, day, **fields):
        row = self.rows.setdefault(day, FakeRow("sending"))
        for key, value in fields.items():
            if key == "sent":
                if value:
                    row.sent_at = at(7, 5)
                continue
            if value is None:
                continue        # the real SQL coalesces: None leaves the column alone
            setattr(row, key, value)

    # -- injected behaviour ------------------------------------------------

    def fetch_sleep(self, ready: bool = True):
        def fetch() -> bool:
            self.fetches += 1
            return ready

        return fetch

    def send(self, result: NotifyResult | None = None):
        outcome = result or NotifyResult(True, status=200)

        def send(*, title: str, body: str) -> NotifyResult:
            self.sends.append((title, body))
            return outcome

        return send

    def rewrite(self, text: str | None = None, error: Exception | None = None):
        def rewrite(**kwargs):
            self.rewrites.append(kwargs)
            if error is not None:
                raise error
            return llm_module.LlmResult(
                text=text if text is not None else render(self.facts).body,
                model="test-model",
                ms=812,
            )

        return rewrite

    # -- the call ----------------------------------------------------------

    def morning(self, now: datetime, **overrides):
        options = dict(
            conn=object(),
            settings=object(),
            briefing=self.briefing,
            metrics=self.metrics,
            now=now,
            store=FakeStore(),
            fetch_sleep=self.fetch_sleep(),
            send=self.send(),
        )
        options.update(overrides)
        return run_module.morning(**options)


class SendTests(BriefingCase):
    def test_it_sends_the_template_when_no_model_is_configured(self):
        result = self.morning(at(6, 30))
        self.assertEqual(result.action, "sent")
        self.assertEqual(result.source, "template")
        self.assertEqual(self.rows[DAY].status, "sent")
        self.assertIsNotNone(self.rows[DAY].sent_at)
        self.assertEqual(len(self.sends), 1)
        title, body = self.sends[0]
        self.assertEqual(title, "Caution · HRV low")
        self.assertIn("Sleep 7.5 h (106% of usual)", body)
        self.assertEqual(self.metrics.sent[0][0], "template")
        self.assertEqual(self.metrics.checks, ["sent"])

    def test_already_sent_does_not_even_ask_garmin(self):
        self.rows[DAY] = FakeRow("sent", source="template")
        result = self.morning(at(7, 0))
        self.assertEqual(result.action, "already_sent")
        self.assertEqual(self.fetches, 0)
        self.assertEqual(self.sends, [])
        self.assertEqual(self.metrics.checks, ["already_sent"])

    def test_no_sleep_before_ten_waits(self):
        result = self.morning(at(6, 15), fetch_sleep=self.fetch_sleep(ready=False))
        self.assertEqual(result.action, "waiting")
        self.assertEqual(self.fetches, 1)
        self.assertEqual(self.sends, [])
        self.assertEqual(self.metrics.checks, ["waiting"])

    def test_at_ten_it_sends_without_sleep(self):
        self.facts = NO_SLEEP_FACTS
        result = self.morning(
            at(10, 0), fetch_sleep=self.fetch_sleep(ready=False),
            briefing=BriefingSettings.from_env({"HA_TOKEN": "token", "BRIEFING_LLM_MODEL": ""}),
        )
        self.assertEqual(result.action, "sent")
        self.assertIn("No sleep recorded yet.", self.sends[0][1])

    def test_after_the_last_attempt_it_gives_up_and_records_it(self):
        self.rows[DAY] = FakeRow("failed", source="template")
        self.morning(at(10, 30), fetch_sleep=self.fetch_sleep(ready=False), send=self.send(
            NotifyResult(False, status=500, error="http:500")
        ))
        result = self.morning(at(10, 45), fetch_sleep=self.fetch_sleep(ready=False))
        self.assertEqual(result.action, "gave_up")
        self.assertEqual(self.rows[DAY].status, "gave_up")
        self.assertEqual(self.metrics.checks[-1], "gave_up")

    def test_a_failed_push_is_recorded_and_retried_next_tick(self):
        failing = self.send(NotifyResult(False, status=401, error="http:401"))
        first = self.morning(at(6, 30), send=failing)
        self.assertEqual(first.action, "failed")
        self.assertEqual(self.rows[DAY].status, "failed")
        self.assertEqual(self.rows[DAY].error, "http:401")
        self.assertEqual(self.metrics.checks, ["failed"])

        second = self.morning(at(6, 45))
        self.assertEqual(second.action, "sent")
        self.assertEqual(self.rows[DAY].status, "sent")
        self.assertEqual(self.rows[DAY].attempts, 2)

    def test_the_lock_is_released_on_failure(self):
        failing = self.send(NotifyResult(False, error="conn"))
        self.morning(at(6, 30), send=failing)
        # A second call must be able to take it again.
        self.assertEqual(self.morning(at(6, 45)).action, "sent")


class BusyTests(BriefingCase):
    def test_a_held_lock_skips_the_check(self):
        result = self.morning(at(6, 30), store=FakeStore(busy=True))
        self.assertEqual(result.action, "busy")
        self.assertEqual(self.fetches, 0)
        self.assertEqual(self.sends, [])
        self.assertEqual(self.metrics.checks, ["skipped_busy"])


class ModelTests(BriefingCase):
    def brief(self):
        return BriefingSettings.from_env(
            {"HA_TOKEN": "token", "BRIEFING_LLM_MODEL": llm_module.DEFAULT_MODEL}
        )

    def test_a_good_reword_is_sent(self):
        good = "Caution\nSleep 7.5 h (106% of usual), deep+REM 91%.\n" \
               "HRV 27 ms, below your 31–40 range.\n" \
               "Load 1.42 — above your 1.3 line.\n" \
               "Yesterday: 5.5 km easy, 6:42/km, avg HR 148."
        result = self.morning(at(6, 30), briefing=self.brief(), rewrite=self.rewrite(good))
        self.assertEqual(result.source, "llm")
        self.assertEqual(result.llm_ms, 812)
        self.assertEqual(self.rows[DAY].llm_ms, 812)
        self.assertEqual(self.rows[DAY].llm_model, "test-model")
        self.assertEqual(self.metrics.sent[0][0], "llm")
        self.assertIn("6:42/km", self.sends[0][1])

    def test_a_changed_number_falls_back_to_the_template(self):
        bad = "Caution\nSleep 7.5 h (106% of usual), deep+REM 90%.\n" \
              "HRV 27 ms, below your 31–40 range.\n" \
              "Load 1.42 — above your 1.3 line.\n" \
              "Yesterday: 5.5 km easy, 6:42/km, avg HR 148."
        result = self.morning(at(6, 30), briefing=self.brief(), rewrite=self.rewrite(bad))
        self.assertEqual(result.source, "template")
        self.assertEqual(self.metrics.fallbacks, ["number"])
        self.assertEqual(self.rows[DAY].error, "llm:number")
        self.assertIn("deep+REM 91%", self.sends[0][1])

    def test_a_timeout_falls_back_with_its_own_reason(self):
        result = self.morning(
            at(6, 30), briefing=self.brief(),
            rewrite=self.rewrite(error=llm_module.LlmError("timeout")),
        )
        self.assertEqual(result.source, "template")
        self.assertEqual(self.metrics.fallbacks, ["timeout"])

    def test_a_cloud_model_that_slipped_through_is_a_refusal(self):
        result = self.morning(
            at(6, 30), briefing=self.brief(),
            rewrite=self.rewrite(error=llm_module.Refusal("cloud")),
        )
        self.assertEqual(self.metrics.fallbacks, ["refused"])
        self.assertEqual(result.source, "template")

    def test_no_llm_flag_never_calls_the_model(self):
        result = self.morning(
            at(6, 30), briefing=self.brief(), rewrite=self.rewrite(), allow_llm=False
        )
        self.assertEqual(self.rewrites, [])
        self.assertEqual(result.source, "template")


class RunOnceTests(BriefingCase):
    def test_a_dry_run_prints_everything_and_sends_nothing(self):
        printed: list[str] = []
        result = run_module.run_once(
            conn=object(), briefing=self.briefing, day=DAY, now=at(7, 0),
            dry_run=True, out=printed.append,
        )
        self.assertEqual(result.action, "dry_run")
        self.assertEqual(self.rows, {})
        self.assertEqual(self.sends, [])
        text = "\n".join(printed)
        self.assertIn("title: Caution · HRV low", text)
        self.assertIn("Sleep 7.5 h (106% of usual), deep+REM 91%.", text)
        self.assertIn("would send:", text)
        self.assertIn("dry run, nothing sent", text)

    def test_a_real_run_sends(self):
        result = run_module.run_once(
            conn=object(), briefing=self.briefing, day=DAY, now=at(7, 0),
            send=self.send(), out=lambda _line: None,
        )
        self.assertEqual(result.action, "sent")
        self.assertEqual(self.rows[DAY].status, "sent")

    def test_an_already_sent_day_is_reported_not_resent(self):
        self.rows[DAY] = FakeRow("sent")
        result = run_module.run_once(
            conn=object(), briefing=self.briefing, day=DAY, now=at(7, 0),
            send=self.send(), out=lambda _line: None,
        )
        self.assertEqual(result.action, "already_sent")
        self.assertEqual(self.sends, [])

    def test_force_really_resends_an_already_sent_day(self):
        self.rows[DAY] = FakeRow("sent", source="template", attempts=1)
        result = run_module.run_once(
            conn=object(), briefing=self.briefing, day=DAY, now=at(7, 0),
            send=self.send(), out=lambda _line: None, force=True,
        )
        self.assertEqual(result.action, "sent")
        self.assertEqual(len(self.sends), 1)
        self.assertEqual(self.rows[DAY].attempts, 2)

    def test_giving_up_keeps_the_text_of_the_last_attempt(self):
        self.rows[DAY] = FakeRow("failed", source="template")
        self.rows[DAY].title = "Caution · HRV low"
        self.rows[DAY].body = "Sleep 7.5 h (106% of usual)."
        self.morning(at(10, 45), fetch_sleep=self.fetch_sleep(ready=False))
        self.assertEqual(self.rows[DAY].status, "gave_up")
        self.assertEqual(self.rows[DAY].title, "Caution · HRV low")
        self.assertEqual(self.rows[DAY].body, "Sleep 7.5 h (106% of usual).")


if __name__ == "__main__":
    unittest.main()
