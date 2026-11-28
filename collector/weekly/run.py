"""The weekly check: decide whether to send, build the text, send it, record it.

The same three pure pieces as the briefing -- :func:`decide`, :func:`prepare` and
the guard -- and the same plumbing the tests drive with fakes: a store that may or
may not hold the lock, a ``send`` that may fail, a model that may answer nonsense.

The weekly has no "waiting" state. Unlike sleep on a weekday morning, a week's data
is already in the database when the check is due, so there is nothing to wait for:
either the summary was sent, or the window has closed, or it is time to send.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Callable

from ..briefing import guard, llm as llm_module, notify
from ..briefing.message import Message
from . import facts as facts_module
from .facts import WeeklyFacts, week_bounds
from .message import MAX_LINES, VERDICT_WORD, render

__all__ = [
    "Decision",
    "Prepared",
    "WeeklyResult",
    "decide",
    "prepare",
    "run_once",
    "weekly",
]

log = logging.getLogger("collector.weekly.run")


@dataclass(frozen=True)
class Prepared:
    """The text that will be sent, and how it was produced."""

    facts: WeeklyFacts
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

    action: str                      # already_sent | send | gave_up
    retry: bool = False              # a previous attempt failed


@dataclass(frozen=True)
class WeeklyResult:
    """What one check did."""

    action: str                      # plus busy | failed | dry_run
    source: str | None = None
    week_start: date | None = None
    title: str | None = None
    body: str | None = None
    error: str | None = None
    llm_ms: int | None = None
    attempts: int | None = None


def decide(
    *,
    now: datetime,
    row: Any | None,
    weekly: Any,
    force: bool = False,
) -> Decision:
    """Whether this check should send, or has missed its chance for the week.

    ``window_end`` is the last check *and* the alert's deadline; ``last_attempt``
    is the last one that may still send, so a failed push is retried for a while
    before the week is given up on and ``GarminWeeklyMissed`` takes over.
    """
    sent = row is not None and getattr(row, "status", None) == "sent"
    if sent and not force:
        return Decision("already_sent")
    retry = row is not None and getattr(row, "status", None) == "failed"
    local = now.timetz().replace(tzinfo=None) if now.tzinfo else now.time()
    if not force and (local > weekly.window_end or local > weekly.last_attempt):
        return Decision("gave_up")
    return Decision("send", retry=retry)


def prepare(
    *,
    facts: WeeklyFacts,
    weekly: Any,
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
    delivery = weekly.delivery
    if not allow_llm or not weekly.llm_enabled:
        return base

    rewriter = rewrite or llm_module.reword
    try:
        answer = rewriter(
            body=template.body,
            light_word=VERDICT_WORD,
            model=delivery.llm_model,
            url=delivery.llm_url,
            timeout_s=delivery.llm_timeout_s,
            keep_alive=delivery.llm_keep_alive,
            system_prompt=llm_module.WEEKLY_SYSTEM_PROMPT,
        )
    except llm_module.Refusal as exc:
        log.warning("weekly: model refused (%s)", exc.reason)
        return Prepared(**{**base.__dict__, "fallback": "refused"})
    except llm_module.LlmError as exc:
        log.warning("weekly: model failed (%s)", exc.reason)
        return Prepared(**{**base.__dict__, "fallback": exc.reason})
    except Exception as exc:  # pragma: no cover - a surprise must not lose the week
        log.error("weekly: model raised %s", type(exc).__name__)
        return Prepared(**{**base.__dict__, "fallback": "conn"})

    # The model is given the body, never the title, so the numbers it must keep are
    # the body's. The title carries the week number and the kilometres, and the
    # reply's first line is the bare verdict word: comparing against the title too
    # would demand numbers the reply is not allowed to print.
    verdict = guard.check(
        answer.text,
        template=Message(title=VERDICT_WORD, lines=template.lines),
        verdict=guard.WEEKLY_VERDICT,
        max_lines=MAX_LINES,
    )
    log.debug("weekly: model reply (%d ms):\n%s", answer.ms, answer.text)
    if not verdict.ok:
        log.info(
            "weekly: model reply rejected (%s %s), sending the template",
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


def _default_send(weekly: Any) -> Callable[..., Any]:
    delivery = weekly.delivery

    def send(*, title: str, body: str) -> notify.NotifyResult:
        return notify.send(
            title=title,
            body=body,
            ha_url=delivery.ha_url,
            service=delivery.ha_service,
            token=delivery.ha_token,
            dashboard_url=weekly.dashboard_url,
            timeout_s=delivery.ha_timeout_s,
            group=notify.WEEKLY_GROUP,
        )

    return send


def _count(metrics: Any, result: str) -> None:
    if metrics is not None:
        metrics.count_weekly_check(result)


def _deliver(
    *,
    conn: Any,
    week_start: date,
    prepared: Prepared,
    weekly: Any,
    metrics: Any,
    send: Callable[..., Any],
    now: datetime,
    force: bool = False,
) -> WeeklyResult:
    """Claim the week, push, and record what happened."""
    from .. import db

    attempts = db.claim_weekly(conn, week_start, force=force)
    if attempts is None:
        _count(metrics, "already_sent")
        log.info("weekly: %s was already sent by another caller", week_start)
        return WeeklyResult("already_sent", week_start=week_start)

    result = send(title=prepared.title, body=prepared.body)
    llm = prepared.llm
    if result.ok:
        db.finish_weekly(
            conn,
            week_start,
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
            metrics.record_weekly_sent(prepared.source, now.timestamp())
            if llm is not None:
                metrics.record_weekly_llm_duration(llm.ms / 1000.0)
        _count(metrics, "sent")
        log.info(
            "weekly: sent for the week of %s source=%s chars=%d attempts=%d",
            week_start,
            prepared.source,
            len(prepared.body),
            attempts,
        )
        return WeeklyResult(
            "sent",
            source=prepared.source,
            week_start=week_start,
            title=prepared.title,
            body=prepared.body,
            llm_ms=None if llm is None else llm.ms,
            attempts=attempts,
        )

    db.finish_weekly(
        conn,
        week_start,
        status="failed",
        source=prepared.source,
        title=prepared.title,
        body=prepared.body,
        llm_model=None if llm is None else llm.model,
        llm_ms=None if llm is None else llm.ms,
        error=result.error or "send failed",
    )
    if metrics is not None and llm is not None:
        metrics.record_weekly_llm_duration(llm.ms / 1000.0)
    _count(metrics, "failed")
    log.error("weekly: send failed for the week of %s (%s)", week_start, result.error)
    return WeeklyResult(
        "failed",
        source=prepared.source,
        week_start=week_start,
        title=prepared.title,
        body=prepared.body,
        error=result.error,
        attempts=attempts,
    )


def weekly(
    *,
    conn: Any,
    weekly: Any,
    metrics: Any = None,
    now: datetime,
    store: Any = None,
    send: Callable[..., Any] | None = None,
    rewrite: Callable[..., Any] | None = None,
    allow_llm: bool = True,
    force: bool = False,
) -> WeeklyResult:
    """One check of the Sunday window, with the collector lock held."""
    from .. import db

    week_start, _ = week_bounds(now.date())
    if store is not None and not store.try_lock():
        _count(metrics, "skipped_busy")
        log.warning(
            "weekly: skipped %s (another collector job holds the lock)",
            now.strftime("%H:%M"),
        )
        return WeeklyResult("busy", week_start=week_start)

    try:
        row = db.read_weekly_row(conn, week_start)
        decision = decide(now=now, row=row, weekly=weekly, force=force)
        if decision.action == "already_sent":
            _count(metrics, "already_sent")
            return WeeklyResult("already_sent", week_start=week_start)
        if decision.action == "gave_up":
            _count(metrics, "gave_up")
            if row is not None and row.status != "sent":
                db.finish_weekly(
                    conn,
                    week_start,
                    status="gave_up",
                    source=row.source,
                    error=row.error or "no attempt succeeded before the deadline",
                )
            log.warning(
                "weekly: giving up on the week of %s (the window is closed)", week_start
            )
            return WeeklyResult("gave_up", week_start=week_start)

        prepared = prepare(
            facts=facts_module.gather(conn, week_start),
            weekly=weekly,
            allow_llm=allow_llm,
            rewrite=rewrite,
        )
        if metrics is not None and prepared.fallback is not None:
            metrics.count_weekly_fallback(prepared.fallback)
        if prepared.llm is not None and metrics is not None:
            metrics.record_weekly_llm_duration(prepared.llm.ms / 1000.0)
        return _deliver(
            conn=conn,
            week_start=week_start,
            prepared=prepared,
            weekly=weekly,
            metrics=metrics,
            send=send or _default_send(weekly),
            now=now,
            force=force,
        )
    finally:
        if store is not None:
            store.unlock()


def run_once(
    *,
    conn: Any,
    weekly: Any,
    week_start: date,
    metrics: Any = None,
    now: datetime,
    allow_llm: bool = True,
    force: bool = False,
    dry_run: bool = False,
    rewrite: Callable[..., Any] | None = None,
    send: Callable[..., Any] | None = None,
    out: Callable[[str], None] = print,
) -> WeeklyResult:
    """``collector weekly``: one explicit run, optionally without sending."""
    prepared = prepare(
        facts=facts_module.gather(conn, week_start),
        weekly=weekly,
        allow_llm=allow_llm,
        rewrite=rewrite,
    )
    if metrics is not None and prepared.fallback is not None and not dry_run:
        metrics.count_weekly_fallback(prepared.fallback)

    out(
        f"weekly {week_start.isoformat()}..{prepared.facts.week_end.isoformat()}: "
        f"week={prepared.facts.iso_week} source={prepared.source} "
        f"llm={'yes' if prepared.llm else 'no'}"
    )
    out(
        "facts: "
        + ", ".join(
            f"{key}={value}"
            for key, value in prepared.facts.as_dict().items()
            if key
            in {
                "runs",
                "distance_km",
                "vs_average",
                "longest_km",
                "load_state",
                "acwr",
                "sleep_hours",
                "sleep_pct",
                "bed_sd",
                "hrv_ms",
                "hrv_band",
                "fitness_est",
            }
        )
    )
    out(f"title: {prepared.title}")
    out("body:")
    for line in prepared.body.splitlines():
        out(f"  {line}")
    if prepared.llm is not None:
        verdict = prepared.verdict
        state = (
            "ok"
            if prepared.source == "llm"
            else f"rejected ({verdict.reason} {verdict.detail})"
        )
        out(f"llm: {prepared.llm.ms} ms, {len(prepared.llm.text)} chars, verdict={state}")
    elif weekly.llm_enabled:
        out("llm: not called")
    else:
        out("llm: disabled (BRIEFING_LLM_MODEL is empty)")

    if dry_run:
        out(
            f"would send: source={prepared.source}, ha={weekly.delivery.ha_service}, "
            f"url={weekly.dashboard_url} (dry run, nothing sent)"
        )
        return WeeklyResult(
            "dry_run",
            source=prepared.source,
            week_start=week_start,
            title=prepared.title,
            body=prepared.body,
        )

    return _deliver(
        conn=conn,
        week_start=week_start,
        prepared=prepared,
        weekly=weekly,
        metrics=metrics,
        send=send or _default_send(weekly),
        now=now,
        force=force,
    )
