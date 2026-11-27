"""The morning check: decide whether to send, build the text, send it, record it.

Three things are pure and are tested as such -- :func:`decide`, :func:`prepare`
and the guard -- and everything else is plumbing that the tests drive with fakes:
a store that may or may not hold the lock, a ``fetch_sleep`` that may find
nothing, a ``send`` that may fail.

The order matters. ``already_sent`` and ``gave_up`` are decided **before** the
Garmin request, so the nineteen quiet ticks of a normal morning cost nothing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Callable

from . import facts as facts_module
from . import guard, llm as llm_module, notify
from .facts import Facts
from .message import Message, render

__all__ = [
    "Decision",
    "MorningResult",
    "Prepared",
    "decide",
    "morning",
    "prepare",
    "run_once",
]

log = logging.getLogger("collector.briefing.run")


@dataclass(frozen=True)
class Prepared:
    """The text that will be sent, and how it was produced."""

    facts: Facts
    template: Message
    title: str
    body: str
    source: str                      # template | llm
    llm: Any | None = None           # llm.LlmResult when a model answered
    verdict: guard.Verdict | None = None
    fallback: str | None = None      # the reason the model's text was rejected


@dataclass(frozen=True)
class Decision:
    """What one check should do."""

    action: str                      # already_sent | waiting | send | gave_up
    retry: bool = False              # a previous attempt failed


@dataclass(frozen=True)
class MorningResult:
    """What one check did."""

    action: str                      # plus busy | failed | dry_run
    source: str | None = None
    title: str | None = None
    body: str | None = None
    error: str | None = None
    llm_ms: int | None = None
    attempts: int | None = None


def decide(
    *,
    now: datetime,
    have_sleep: bool,
    row: Any | None,
    briefing: Any,
    force: bool = False,
) -> Decision:
    """Whether this check should send, wait, or stop for the day.

    ``window_end`` is the last check *and* the alert's deadline; ``last_attempt``
    is the last one that may still send. Between them a failed send is retried;
    after it the day is given up on and ``GarminBriefingMissed`` takes over.
    """
    sent = row is not None and getattr(row, "status", None) == "sent"
    if sent and not force:
        return Decision("already_sent")
    retry = row is not None and getattr(row, "status", None) == "failed"
    local = now.timetz().replace(tzinfo=None) if now.tzinfo else now.time()
    if not force:
        if local > briefing.window_end or local > briefing.last_attempt:
            return Decision("gave_up")
        if not have_sleep and local < briefing.send_anyway:
            return Decision("waiting")
    return Decision("send", retry=retry)


def prepare(
    *,
    facts: Facts,
    briefing: Any,
    allow_llm: bool = True,
    rewrite: Callable[..., Any] | None = None,
) -> Prepared:
    """Render the template, then let the model try -- and check what it said."""
    template = render(facts)
    base = Prepared(
        facts=facts,
        template=template,
        title=template.title,
        body=template.body,
        source="template",
    )
    if not allow_llm or not getattr(briefing, "llm_enabled", False):
        return base

    rewriter = rewrite or llm_module.reword
    try:
        answer = rewriter(
            body=template.body,
            light_word=template.word,
            model=briefing.llm_model,
            url=briefing.llm_url,
            timeout_s=briefing.llm_timeout_s,
            keep_alive=briefing.llm_keep_alive,
        )
    except llm_module.Refusal as exc:
        log.warning("briefing: model refused (%s)", exc.reason)
        return Prepared(**{**base.__dict__, "fallback": "refused"})
    except llm_module.LlmError as exc:
        log.warning("briefing: model failed (%s)", exc.reason)
        return Prepared(**{**base.__dict__, "fallback": exc.reason})
    except Exception as exc:  # pragma: no cover - a surprise must not lose the briefing
        log.error("briefing: model raised %s", type(exc).__name__)
        return Prepared(**{**base.__dict__, "fallback": "conn"})

    verdict = guard.check(answer.text, template=template, light=facts.light)
    log.debug("briefing: model reply (%d ms):\n%s", answer.ms, answer.text)
    if not verdict.ok:
        log.info(
            "briefing: model reply rejected (%s %s), sending the template",
            verdict.reason,
            verdict.detail,
        )
        return Prepared(
            facts=facts,
            template=template,
            title=template.title,
            body=template.body,
            source="template",
            llm=answer,
            verdict=verdict,
            fallback=verdict.reason,
        )
    return Prepared(
        facts=facts,
        template=template,
        title=template.title,
        body=verdict.body or template.body,
        source="llm",
        llm=answer,
        verdict=verdict,
    )


def _default_send(briefing: Any) -> Callable[..., Any]:
    def send(*, title: str, body: str) -> notify.NotifyResult:
        return notify.send(
            title=title,
            body=body,
            ha_url=briefing.ha_url,
            service=briefing.ha_service,
            token=briefing.ha_token,
            dashboard_url=briefing.dashboard_url,
            timeout_s=briefing.ha_timeout_s,
        )

    return send


def _count(metrics: Any, result: str) -> None:
    if metrics is not None:
        metrics.count_briefing_check(result)


def _deliver(
    *,
    conn: Any,
    day: date,
    prepared: Prepared,
    briefing: Any,
    metrics: Any,
    send: Callable[..., Any],
    now: datetime,
    force: bool = False,
) -> MorningResult:
    """Claim the day, push, and record what happened."""
    from .. import db

    attempts = db.claim_briefing(conn, day, force=force)
    if attempts is None:
        _count(metrics, "already_sent")
        log.info("briefing: %s was already sent by another caller", day)
        return MorningResult("already_sent")

    result = send(title=prepared.title, body=prepared.body)
    llm = prepared.llm
    if result.ok:
        db.finish_briefing(
            conn,
            day,
            status="sent",
            source=prepared.source,
            title=prepared.title,
            body=prepared.body,
            llm_model=None if llm is None else llm.model,
            llm_ms=None if llm is None else llm.ms,
            error=None if prepared.fallback is None else f"llm:{prepared.fallback}",
            sent=True,
        )
        if metrics is not None:
            metrics.record_briefing_sent(prepared.source, now.timestamp())
            if llm is not None:
                metrics.record_briefing_llm_duration(llm.ms / 1000.0)
        _count(metrics, "sent")
        log.info(
            "briefing: sent for %s source=%s chars=%d attempts=%d",
            day,
            prepared.source,
            len(prepared.body),
            attempts,
        )
        return MorningResult(
            "sent",
            source=prepared.source,
            title=prepared.title,
            body=prepared.body,
            llm_ms=None if llm is None else llm.ms,
            attempts=attempts,
        )

    db.finish_briefing(
        conn,
        day,
        status="failed",
        source=prepared.source,
        title=prepared.title,
        body=prepared.body,
        llm_model=None if llm is None else llm.model,
        llm_ms=None if llm is None else llm.ms,
        error=result.error or "send failed",
    )
    if metrics is not None and llm is not None:
        metrics.record_briefing_llm_duration(llm.ms / 1000.0)
    _count(metrics, "failed")
    log.error("briefing: send failed for %s (%s)", day, result.error)
    return MorningResult(
        "failed",
        source=prepared.source,
        title=prepared.title,
        body=prepared.body,
        error=result.error,
        attempts=attempts,
    )


def morning(
    *,
    conn: Any,
    settings: Any,
    briefing: Any,
    metrics: Any = None,
    now: datetime,
    store: Any = None,
    fetch_sleep: Callable[[], bool] | None = None,
    send: Callable[..., Any] | None = None,
    rewrite: Callable[..., Any] | None = None,
    allow_llm: bool = True,
    force: bool = False,
) -> MorningResult:
    """One check of the morning window, with the collector lock held."""
    from .. import db

    day = now.date()
    if store is not None and not store.try_lock():
        _count(metrics, "skipped_busy")
        log.warning("briefing: skipped %s (another collector job holds the lock)", day)
        return MorningResult("busy")

    try:
        row = db.read_briefing_row(conn, day)
        # Cheap decisions first: neither needs a Garmin request.
        early = decide(now=now, have_sleep=True, row=row, briefing=briefing, force=force)
        if early.action == "already_sent":
            _count(metrics, "already_sent")
            return MorningResult("already_sent")
        if early.action == "gave_up":
            _count(metrics, "gave_up")
            if row is not None and row.status != "sent":
                db.finish_briefing(
                    conn,
                    day,
                    status="gave_up",
                    source=row.source,
                    error=row.error or "no attempt succeeded before the deadline",
                )
            log.warning("briefing: giving up on %s (the window is closed)", day)
            return MorningResult("gave_up")

        have_sleep = True if force else bool(fetch_sleep and fetch_sleep())
        decision = decide(
            now=now,
            have_sleep=have_sleep,
            row=db.read_briefing_row(conn, day),
            briefing=briefing,
            force=force,
        )
        if decision.action == "already_sent":
            _count(metrics, "already_sent")
            return MorningResult("already_sent")
        if decision.action == "gave_up":
            _count(metrics, "gave_up")
            return MorningResult("gave_up")
        if decision.action == "waiting":
            _count(metrics, "waiting")
            log.debug("briefing: no sleep yet for %s, waiting", day)
            return MorningResult("waiting")

        prepared = prepare(
            facts=facts_module.gather(conn, day),
            briefing=briefing,
            allow_llm=allow_llm,
            rewrite=rewrite,
        )
        if metrics is not None and prepared.fallback is not None:
            metrics.count_briefing_fallback(prepared.fallback)
        if prepared.llm is not None and metrics is not None:
            metrics.record_briefing_llm_duration(prepared.llm.ms / 1000.0)
        return _deliver(
            conn=conn,
            day=day,
            prepared=prepared,
            briefing=briefing,
            metrics=metrics,
            send=send or _default_send(briefing),
            now=now,
            force=force,
        )
    finally:
        if store is not None:
            store.unlock()


def run_once(
    *,
    conn: Any,
    briefing: Any,
    day: date,
    metrics: Any = None,
    now: datetime,
    allow_llm: bool = True,
    force: bool = False,
    dry_run: bool = False,
    rewrite: Callable[..., Any] | None = None,
    send: Callable[..., Any] | None = None,
    out: Callable[[str], None] = print,
) -> MorningResult:
    """``collector briefing``: one explicit run, optionally without sending."""
    prepared = prepare(
        facts=facts_module.gather(conn, day),
        briefing=briefing,
        allow_llm=allow_llm,
        rewrite=rewrite,
    )
    if metrics is not None and prepared.fallback is not None and not dry_run:
        metrics.count_briefing_fallback(prepared.fallback)

    out(f"briefing {day.isoformat()}: light={prepared.facts.light} "
        f"source={prepared.source} llm={'yes' if prepared.llm else 'no'}")
    facts_line = ", ".join(
        f"{key}={value}"
        for key, value in prepared.facts.as_dict().items()
        if key in {"sleep_hours", "sleep_pct", "deep_rem", "bedtime", "hrv_ms",
                   "hrv_range", "hrv_band", "load_state", "acwr"}
    )
    out(f"facts: {facts_line}")
    out(f"title: {prepared.title}")
    out("body:")
    for line in prepared.body.splitlines():
        out(f"  {line}")
    if prepared.llm is not None:
        verdict = prepared.verdict
        state = "ok" if prepared.source == "llm" else f"rejected ({verdict.reason} {verdict.detail})"
        out(f"llm: {prepared.llm.ms} ms, {len(prepared.llm.text)} chars, verdict={state}")
    elif briefing.llm_enabled:
        out("llm: not called")
    else:
        out("llm: disabled (BRIEFING_LLM_MODEL is empty)")

    if dry_run:
        out(
            f"would send: source={prepared.source}, ha={briefing.ha_service}, "
            f"url={briefing.dashboard_url} (dry run, nothing sent)"
        )
        return MorningResult("dry_run", source=prepared.source, title=prepared.title,
                             body=prepared.body)

    return _deliver(
        conn=conn,
        day=day,
        prepared=prepared,
        briefing=briefing,
        metrics=metrics,
        send=send or _default_send(briefing),
        now=now,
        force=force,
    )
