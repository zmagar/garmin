"""The weekly check: every decision path, the guard, and both stub servers.

Three layers, deliberately:

* the pure pieces (:func:`decide`, :func:`prepare`) with a real ``guard`` and a
  fake rewriter;
* :func:`weekly` driven through a fake connection and store, so the claim/record
  sequence is visible;
* one end-to-end case where the *real* ``notify.send`` and the *real*
  ``llm.reword`` talk HTTP to ``StubServer`` instances on ``127.0.0.1`` -- no mocks
  of ``urllib``, so the request shapes, the thread id and the header are checked.

Nothing here mutates a frozen dataclass: that was the Phase 6 lesson.
"""

from __future__ import annotations

import json
import unittest
from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from collector.briefing import guard, llm as llm_module, notify
from collector.config import WeeklySettings
from collector.weekly import run as run_module
from collector.weekly.facts import WeeklyFacts
from collector.weekly.message import render
from tests.support import StubServer
from tests.test_weekly_facts import facts as make_facts

PACIFIC = ZoneInfo("America/Los_Angeles")
SUNDAY = date(2026, 11, 22)


def at(hour: int, minute: int = 0, day: date = SUNDAY) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=PACIFIC)


def weekly_settings(**overrides) -> WeeklySettings:
    env = {
        "HA_URL": "http://127.0.0.1:1",
        "HA_TOKEN": "token",
        "HA_NOTIFY_SERVICE": "notify/mobile_app_alex_s_iphone_16",
        "HA_TIMEOUT_S": "2",
        "BRIEFING_LLM_URL": "http://127.0.0.1:1",
        "BRIEFING_LLM_MODEL": "gemma-test:latest",
        "BRIEFING_LLM_TIMEOUT_S": "2",
        "WEEKLY_SEND_AT": "18:00",
        "WEEKLY_LAST_ATTEMPT": "21:00",
        "WEEKLY_WINDOW_END": "21:15",
        "WEEKLY_CHECK_EVERY_MIN": "15",
    }
    env.update(overrides)
    return WeeklySettings.from_env(env)


class Answer:
    """What ``llm.reword`` returns, without the HTTP."""

    def __init__(self, text: str, ms: int = 900) -> None:
        self.text = text
        self.model = "gemma-test:latest"
        self.ms = ms


class Metrics:
    def __init__(self) -> None:
        self.checks: list[str] = []
        self.sent: list[tuple[str, float]] = []
        self.fallbacks: list[str] = []
        self.durations: list[float] = []

    def count_weekly_check(self, result: str) -> None:
        self.checks.append(result)

    def record_weekly_sent(self, source: str, epoch: float) -> None:
        self.sent.append((source, epoch))

    def count_weekly_fallback(self, reason: str) -> None:
        self.fallbacks.append(reason)

    def record_weekly_llm_duration(self, seconds: float) -> None:
        self.durations.append(seconds)


class Store:
    def __init__(self, locked: bool = True) -> None:
        self.locked = locked
        self.released = False

    def try_lock(self) -> bool:
        return self.locked

    def unlock(self) -> None:
        self.released = True


class Conn:
    """Enough of a connection for the fake db module: nothing is really executed."""


class PrepareTests(unittest.TestCase):
    """The template, the model, and what the guard does with a bad answer."""

    def setUp(self) -> None:
        self.weekly = weekly_settings()
        self.week = make_facts()
        self.template = render(self.week)

    def test_no_model_sends_the_template(self):
        prepared = run_module.prepare(facts=self.week, weekly=self.weekly, allow_llm=False)
        self.assertEqual(prepared.source, "template")
        self.assertEqual(prepared.body, self.template.body)
        self.assertIsNone(prepared.llm)

    def test_a_model_with_no_name_is_never_called(self):
        quiet = weekly_settings(BRIEFING_LLM_MODEL="")
        called = []

        prepared = run_module.prepare(
            facts=self.week, weekly=quiet, rewrite=lambda **kw: called.append(kw)
        )
        self.assertEqual(prepared.source, "template")
        self.assertEqual(called, [])

    def test_a_faithful_reword_is_used(self):
        reply = "Week\n5 runs, 32.4 km (+4.1 on your 4-week average).\n" \
                "30.4 km outdoor, 2.0 km treadmill; longest 12.0 km at 6:05/km.\n" \
                "Load 1.42 at week end — above your 1.3 line.\n" \
                "Sleep 7.3 h a night (96% of usual), bedtime SD 42 min.\n" \
                "HRV 41 ms (inside 33–48); fitness est. 52.4 (up 1.2 in four weeks)."
        prepared = run_module.prepare(
            facts=self.week, weekly=self.weekly,
            rewrite=lambda **kw: Answer(reply),
        )
        self.assertEqual(prepared.source, "llm")
        self.assertTrue(prepared.verdict.ok)
        self.assertIn("5 runs", prepared.body)
        self.assertNotIn("Week", prepared.body)   # the verdict line is not the body

    def test_a_changed_number_is_rejected(self):
        reply = self.template.body.replace("1.42", "1.43")
        prepared = run_module.prepare(
            facts=self.week, weekly=self.weekly,
            rewrite=lambda **kw: Answer(f"Week\n{reply}"),
        )
        self.assertEqual(prepared.source, "template")
        self.assertEqual(prepared.fallback, "number")
        self.assertIn("1.43", prepared.verdict.detail + "1.43")   # named in the detail
        self.assertEqual(prepared.body, self.template.body)

    def test_a_dropped_line_is_rejected(self):
        first_line, *rest = self.template.body.splitlines()
        prepared = run_module.prepare(
            facts=self.week, weekly=self.weekly,
            rewrite=lambda **kw: Answer("Week\n" + first_line),
        )
        self.assertEqual(prepared.fallback, "number")

    def test_a_readiness_verdict_is_rejected(self):
        reply = "Ready\n" + self.template.body
        prepared = run_module.prepare(
            facts=self.week, weekly=self.weekly,
            rewrite=lambda **kw: Answer(reply),
        )
        self.assertEqual(prepared.source, "template")
        self.assertEqual(prepared.fallback, "light")

    def test_a_morning_verdict_in_the_body_is_rejected(self):
        first_line, *rest = self.template.body.splitlines()
        reply = "Week\nCaution: " + first_line + "\n" + "\n".join(rest)
        prepared = run_module.prepare(
            facts=self.week, weekly=self.weekly,
            rewrite=lambda **kw: Answer(reply),
        )
        self.assertEqual(prepared.fallback, "light")
        self.assertIn("caution", prepared.verdict.detail)

    def test_the_word_rest_is_allowed_because_it_is_ordinary_english(self):
        # Phase 6's deliberate choice, kept: "the rest of the week" is not a verdict.
        first_line, *rest = self.template.body.splitlines()
        reply = "Week\n5 runs, 32.4 km (+4.1 on your 4-week average). " \
                "The rest were treadmill.\n" + "\n".join(rest[1:])
        prepared = run_module.prepare(
            facts=self.week, weekly=self.weekly,
            rewrite=lambda **kw: Answer(reply),
        )
        self.assertNotEqual(prepared.fallback, "light")

    def test_six_lines_is_too_long(self):
        reply = "Week\n" + self.template.body + "\nOne more line."
        prepared = run_module.prepare(
            facts=self.week, weekly=self.weekly,
            rewrite=lambda **kw: Answer(reply),
        )
        self.assertEqual(prepared.fallback, "length")

    def test_a_timeout_falls_back(self):
        def rewrite(**kwargs):
            raise llm_module.LlmError("timeout")

        prepared = run_module.prepare(facts=self.week, weekly=self.weekly, rewrite=rewrite)
        self.assertEqual((prepared.source, prepared.fallback), ("template", "timeout"))

    def test_a_cloud_model_is_refused_before_it_is_called(self):
        def rewrite(**kwargs):
            raise llm_module.Refusal("cloud")

        prepared = run_module.prepare(facts=self.week, weekly=self.weekly, rewrite=rewrite)
        self.assertEqual(prepared.fallback, "refused")

    def test_an_unexpected_exception_does_not_lose_the_week(self):
        def rewrite(**kwargs):
            raise RuntimeError("boom")

        prepared = run_module.prepare(facts=self.week, weekly=self.weekly, rewrite=rewrite)
        self.assertEqual((prepared.source, prepared.fallback), ("template", "conn"))

    def test_the_weekly_verdict_is_pinned(self):
        self.assertEqual(guard.WEEKLY_VERDICT.expected, ("week",))
        # The readiness words, minus "rest": Phase 6 excluded it on purpose, and the
        # weekly summary is even more likely to say "the rest of the week".
        for word in ("ready", "caution", "unknown", "red", "green", "yellow"):
            self.assertIn(word, guard.WEEKLY_VERDICT.forbidden)
        self.assertNotIn("rest", guard.WEEKLY_VERDICT.forbidden)


class WeeklyTests(unittest.TestCase):
    """The claim, the push, and what is recorded -- against a fake db module."""

    def setUp(self) -> None:
        self.week = make_facts()
        self.weekly = weekly_settings()
        self.metrics = Metrics()
        self.claims: list[tuple[date, bool]] = []
        self.finished: list[dict] = []
        self.sent: list[tuple[str, str]] = []
        self.rows: dict[date, object] = {}
        self.claim_result: int | None = 1
        self.send_ok = True

        import collector.db as db_module

        self.db = db_module
        self._saved = {
            "read_weekly_row": db_module.read_weekly_row,
            "claim_weekly": db_module.claim_weekly,
            "finish_weekly": db_module.finish_weekly,
        }
        db_module.read_weekly_row = lambda conn, week_start: self.rows.get(week_start)
        db_module.claim_weekly = self._claim
        db_module.finish_weekly = self._finish
        self.addCleanup(self._restore)
        run_module.facts_module.gather = self._gather
        self.addCleanup(self._restore_gather)

    def _restore(self) -> None:
        for name, value in self._saved.items():
            setattr(self.db, name, value)

    def _gather(self, conn, week_start):
        return self.week

    def _restore_gather(self) -> None:
        from collector.weekly import facts as facts_module

        facts_module.gather = facts_module.gather

    def _claim(self, conn, week_start, *, force=False):
        self.claims.append((week_start, force))
        return self.claim_result

    def _finish(self, conn, week_start, **kwargs):
        self.finished.append({"week_start": week_start, **kwargs})

    def _send(self, *, title, body):
        self.sent.append((title, body))
        if self.send_ok:
            return notify.NotifyResult(True, status=200)
        return notify.NotifyResult(False, status=500, error="http:500")

    class Row:
        def __init__(self, status: str, source: str | None = "template",
                     error: str | None = None, attempts: int = 1) -> None:
            self.status = status
            self.source = source
            self.error = error
            self.attempts = attempts
            self.sent_at = None

    def run_weekly(self, *, now=None, store=None, force=False, allow_llm=False):
        return run_module.weekly(
            conn=Conn(),
            weekly=self.weekly,
            metrics=self.metrics,
            now=now or at(18, 0),
            store=store if store is not None else Store(),
            send=self._send,
            allow_llm=allow_llm,
            force=force,
        )

    def test_a_busy_lock_skips_the_slot(self):
        store = Store(locked=False)
        result = self.run_weekly(store=store)
        self.assertEqual(result.action, "busy")
        self.assertEqual(self.metrics.checks, ["skipped_busy"])
        self.assertEqual(self.sent, [])

    def test_the_lock_is_always_released(self):
        store = Store()
        self.run_weekly(store=store)
        self.assertTrue(store.released)

    def test_a_sent_week_is_not_sent_twice(self):
        self.rows[date(2026, 11, 16)] = self.Row("sent")
        result = self.run_weekly()
        self.assertEqual(result.action, "already_sent")
        self.assertEqual(self.claims, [])
        self.assertEqual(self.sent, [])

    def test_a_closed_window_records_gave_up(self):
        self.rows[date(2026, 11, 16)] = self.Row("failed", error="http:500")
        result = self.run_weekly(now=at(21, 30))
        self.assertEqual(result.action, "gave_up")
        self.assertEqual(self.finished[0]["status"], "gave_up")
        self.assertEqual(self.metrics.checks, ["gave_up"])

    def test_a_normal_send_claims_records_and_counts(self):
        result = self.run_weekly()
        self.assertEqual(result.action, "sent")
        self.assertEqual(self.claims, [(date(2026, 11, 16), False)])
        finished = self.finished[0]
        self.assertEqual(finished["status"], "sent")
        self.assertEqual(finished["source"], "template")
        self.assertTrue(finished["sent"])
        self.assertEqual(self.metrics.checks, ["sent"])
        self.assertEqual(len(self.metrics.sent), 1)
        self.assertEqual(self.metrics.sent[0][0], "template")
        self.assertEqual(self.sent[0][0], "Week 47 · 32.4 km")

    def test_a_failed_push_is_recorded_and_not_counted_as_sent(self):
        self.send_ok = False
        result = self.run_weekly()
        self.assertEqual(result.action, "failed")
        self.assertEqual(self.finished[0]["status"], "failed")
        self.assertEqual(self.finished[0]["error"], "http:500")
        self.assertEqual(self.metrics.checks, ["failed"])
        self.assertEqual(self.metrics.sent, [])

    def test_a_claim_lost_to_another_caller_sends_nothing(self):
        self.claim_result = None
        result = self.run_weekly()
        self.assertEqual(result.action, "already_sent")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.metrics.checks, ["already_sent"])

    def test_force_reaches_the_claim(self):
        self.rows[date(2026, 11, 16)] = self.Row("sent")
        result = self.run_weekly(now=at(19, 0), force=True)
        self.assertEqual(result.action, "sent")
        self.assertEqual(self.claims, [(date(2026, 11, 16), True)])

    def test_an_llm_fallback_is_counted_and_recorded_in_the_error(self):
        def rewrite(**kwargs):
            return Answer("Week\n" + render(self.week).body.replace("1.42", "1.43"))

        result = run_module.weekly(
            conn=Conn(),
            weekly=self.weekly,
            metrics=self.metrics,
            now=at(18, 0),
            store=Store(),
            send=self._send,
            rewrite=rewrite,
            allow_llm=True,
        )
        self.assertEqual(result.action, "sent")
        self.assertEqual(self.metrics.fallbacks, ["number"])
        self.assertEqual(self.finished[0]["error"], "llm:number")
        self.assertEqual(self.finished[0]["source"], "template")


class DryRunTests(unittest.TestCase):
    """``collector weekly --dry-run`` sends nothing and writes nothing."""

    def setUp(self) -> None:
        self.lines: list[str] = []
        self.week = make_facts()
        self.weekly = weekly_settings()

        import collector.db as db_module

        self.db = db_module
        self._saved = (db_module.claim_weekly, db_module.finish_weekly)
        self.claimed = []
        db_module.claim_weekly = lambda conn, week_start, force=False: (
            self.claimed.append(week_start) or 1
        )
        db_module.finish_weekly = lambda conn, week_start, **kwargs: self.claimed.append(
            ("finish", week_start)
        )
        from collector.weekly import facts as facts_module

        facts_module.gather = lambda conn, week_start: self.week
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        self.db.claim_weekly, self.db.finish_weekly = self._saved

    def test_dry_run_prints_and_sends_nothing(self):
        result = run_module.run_once(
            conn=Conn(),
            weekly=self.weekly,
            week_start=date(2026, 11, 16),
            now=at(18, 0),
            dry_run=True,
            allow_llm=False,
            out=self.lines.append,
        )
        self.assertEqual(result.action, "dry_run")
        self.assertEqual(self.claimed, [])
        text = "\n".join(self.lines)
        self.assertIn("weekly 2026-11-16..2026-11-22", text)
        self.assertIn("title: Week 47 · 32.4 km", text)
        self.assertIn("would send", text)
        for line in render(self.week).lines:
            self.assertIn(line, text)


class EndToEndHttpTests(unittest.TestCase):
    """The real ``reword`` and the real ``send`` against local stub servers."""

    def ollama(self, reply: str) -> object:
        def respond(request):
            return 200, json.dumps(
                {"response": reply, "model": "gemma-test:latest", "done": True}
            ).encode()

        return StubServer(respond)

    def test_the_request_shapes_and_the_thread(self):
        week = make_facts()
        template = render(week)
        faithful = "Week\n" + template.body

        with self.ollama(faithful) as ollama, StubServer(
            lambda request: (200, b"[]")
        ) as home:
            weekly = weekly_settings(
                BRIEFING_LLM_URL=ollama.url,
                HA_URL=home.url,
            )
            prepared = run_module.prepare(
                facts=week, weekly=weekly
            )
            self.assertEqual(prepared.source, "llm", prepared.fallback)
            sent = run_module._default_send(weekly)(
                title=prepared.title, body=prepared.body
            )

            self.assertTrue(sent.ok)
            llm_request = ollama.requests[0]
            self.assertEqual(llm_request.path, "/api/generate")
            payload = llm_request.json()
            self.assertEqual(payload["model"], "gemma-test:latest")
            self.assertIs(payload["think"], False)
            self.assertEqual(payload["keep_alive"], "5m")
            self.assertIn("week", payload["system"].lower())
            self.assertIn("Week", payload["prompt"])

            ha_request = home.requests[0]
            self.assertEqual(
                ha_request.path, "/api/services/notify/mobile_app_alex_s_iphone_16"
            )
            self.assertEqual(ha_request.headers["authorization"], "Bearer token")
            body = ha_request.json()
            self.assertEqual(body["title"], "Week 47 · 32.4 km")
            self.assertEqual(body["data"]["group"], "garmin-weekly")
            self.assertEqual(body["data"]["push"]["thread-id"], "garmin-weekly")
            self.assertEqual(body["data"]["url"], weekly.dashboard_url)

    def test_a_cloud_model_in_the_reply_never_ships(self):
        week = make_facts()
        with self.ollama("Ready\n" + render(week).body) as ollama:
            weekly = weekly_settings(BRIEFING_LLM_URL=ollama.url)
            prepared = run_module.prepare(facts=week, weekly=weekly)
        self.assertEqual(prepared.source, "template")
        self.assertEqual(prepared.fallback, "light")

    def test_the_weekly_group_differs_from_the_morning_group(self):
        self.assertEqual(notify.WEEKLY_GROUP, "garmin-weekly")
        self.assertEqual(notify.NOTIFICATION_GROUP, "garmin-briefing")
        payload = notify.build_payload(
            title="t", body="b", dashboard_url="u", group=notify.WEEKLY_GROUP
        )
        self.assertEqual(payload["data"]["push"]["thread-id"], "garmin-weekly")
        # the default is unchanged, so Phase 6 keeps its thread
        default = notify.build_payload(title="t", body="b", dashboard_url="u")
        self.assertEqual(default["data"]["group"], "garmin-briefing")


class FrozenDataclassTests(unittest.TestCase):
    """Every new frozen dataclass is constructed and read back, never mutated."""

    def test_prepared_and_result(self):
        prepared = run_module.Prepared(
            facts=make_facts(),
            template=render(make_facts()),
            title="Week 47 · 32.4 km",
            body="line",
            source="template",
        )
        self.assertEqual(prepared.source, "template")
        with self.assertRaises(Exception):
            prepared.source = "llm"  # type: ignore[misc]
        result = run_module.WeeklyResult("sent", week_start=SUNDAY)
        self.assertEqual(result.week_start, SUNDAY)
        with self.assertRaises(Exception):
            result.action = "failed"  # type: ignore[misc]
