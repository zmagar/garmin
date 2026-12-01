"""The weekly template: five short lines, and the only text that is trusted.

Every line has one job and one source column (see ``docs/PHASE7_PLAN.md`` §11), every
missing input says so in words, and no line ever prints ``None``. The weekly has six
items and five lines, so HRV and the fitness estimate share the last one, and
``_fit`` (the briefing's helper) picks the longest form that fits: a number is only
dropped when there is no shorter way to say it.
"""

from __future__ import annotations

from ..briefing.message import LINE_LIMIT, Message, _fit, above_range
from .facts import WeeklyFacts

__all__ = [
    "FITNESS_MISSING",
    "MAX_LINES",
    "TITLE_LIMIT",
    "VERDICT_WORD",
    "render",
]

#: The word the model must repeat on its first line. The title starts with the week,
#: so the verdict is the period itself -- and the four readiness verdicts are
#: forbidden by ``guard.WEEKLY_VERDICT``.
VERDICT_WORD = "Week"

#: A lock screen shows about this much before it truncates.
TITLE_LIMIT = 40
#: runs+longest, load, sleep, HRV+fitness -- and one more for a week with no runs.
MAX_LINES = 5

#: What the fitness half says when there is no estimate: never a number from fewer
#: runs than ``fitness_trend_min_runs``.
FITNESS_MISSING = "fitness est.: too few runs"


def _title(facts: WeeklyFacts) -> str:
    if facts.runs:
        title = f"{VERDICT_WORD} {facts.iso_week} · {facts.distance_km} km"
    else:
        title = f"{VERDICT_WORD} {facts.iso_week} · no runs"
    if len(title) > TITLE_LIMIT:  # pragma: no cover - a very long distance
        title = title[: TITLE_LIMIT - 1].rstrip(" ·") + "…"
    return title


def _runs_line(facts: WeeklyFacts) -> str:
    if not facts.runs:
        return "No runs this week."
    base = f"{facts.runs} run{'' if facts.runs == 1 else 's'}, {facts.distance_km} km"
    if facts.vs_average:
        return f"{base} ({facts.vs_average})."
    return f"{base}."


def _longest_line(facts: WeeklyFacts) -> str | None:
    if not facts.runs or not facts.split:
        return None
    if not facts.longest_km:
        return f"{facts.split}."
    forms = []
    if facts.longest_pace:      # a run without a pace must not print "None/km"
        forms.append(f"{facts.split}; longest {facts.longest_km} km at {facts.longest_pace}/km.")
    forms += [f"{facts.split}; longest {facts.longest_km} km.", f"{facts.split}."]
    return _fit(forms)


def _load_line(facts: WeeklyFacts) -> str:
    if facts.load_state == "missing":
        return "Load not rated: no data yet."
    if facts.load_state == "guarded":
        return "Load not rated: too little recent training."
    if facts.acwr_above_red:
        return f"Load {facts.acwr} at week end — above your {facts.acwr_red} red line."
    if facts.acwr_above_yellow:
        return f"Load {facts.acwr} at week end — above your {facts.acwr_yellow} line."
    return f"Load {facts.acwr} at week end — comfortably under {facts.acwr_yellow}."


def _sleep_line(facts: WeeklyFacts) -> str:
    if not facts.sleep_nights or not facts.sleep_hours:
        return "No sleep recorded this week."
    if not facts.sleep_pct:
        return f"Sleep {facts.sleep_hours} a night, no baseline yet."
    base = f"Sleep {facts.sleep_hours} a night ({facts.sleep_pct} of usual)"
    if facts.bed_sd:
        return _fit([f"{base}, bedtime SD {facts.bed_sd}.", f"{base}."])
    return f"{base}."


def _hrv_phrase(facts: WeeklyFacts, *, with_delta: bool) -> str | None:
    if not facts.hrv_ms:
        return None
    word = _band_word(facts)
    if with_delta and facts.hrv_delta and facts.hrv_range:
        return (
            f"HRV {facts.hrv_ms} ms ({facts.hrv_delta} on last week, "
            f"{word} {facts.hrv_range})"
        )
    if with_delta and facts.hrv_delta:
        return f"HRV {facts.hrv_ms} ms ({facts.hrv_delta} on last week)"
    if facts.hrv_range:
        return f"HRV {facts.hrv_ms} ms ({word} {facts.hrv_range})"
    return f"HRV {facts.hrv_ms} ms"


def _band_word(facts: WeeklyFacts) -> str:
    """The word follows the band of the printed 7-day mean (computed in FACTS_SQL)."""
    if facts.hrv_band == "green" and above_range(facts.hrv_ms, facts.hrv_range):
        return "above"
    if facts.hrv_band == "green":
        return "inside"
    if facts.hrv_band == "yellow":
        return "below"
    if facts.hrv_band == "red":
        return "well below"
    return "against"   # no band: the range is printed, no verdict claimed


def _fitness_phrase(facts: WeeklyFacts, *, with_delta: bool) -> str:
    if not facts.fitness_est:
        return FITNESS_MISSING
    # Phase 8: when the heat gate is on the number is already corrected, and saying so
    # is the whole point of the correction.
    label = "fitness est. (heat-adjusted)" if facts.heat_adjusted else "fitness est."
    if with_delta and facts.fitness_delta:
        return f"{label} {facts.fitness_est} ({facts.fitness_delta} in four weeks)"
    return f"{label} {facts.fitness_est}"


def _hrv_fitness_line(facts: WeeklyFacts) -> str:
    """HRV and the fitness estimate share one line, longest form first."""
    hrv_full = _hrv_phrase(facts, with_delta=True)
    hrv_short = _hrv_phrase(facts, with_delta=False)
    hrv_compact = (
        f"HRV {facts.hrv_ms} ms ({facts.hrv_delta}, {_band_word(facts)} {facts.hrv_range})"
        if facts.hrv_ms and facts.hrv_delta and facts.hrv_range
        else None
    )
    fit_full = _fitness_phrase(facts, with_delta=True)
    fit_short = _fitness_phrase(facts, with_delta=False)

    if hrv_full and hrv_short:
        candidates = [f"{hrv_full}; {fit_full}."]
        if hrv_compact:
            candidates.append(f"{hrv_compact}; {fit_full}.")
        candidates.extend([
            f"{hrv_short}; {fit_full}.",
            f"{hrv_short}; {fit_short}.",
            f"{hrv_short}.",
            f"HRV {facts.hrv_ms} ms.",
        ])
        return _fit(candidates)
    if fit_short:
        # No HRV line to hang it on: say that, then the estimate (or its absence).
        prefix = "" if facts.hrv_ms else "No HRV; "
        return _fit([f"{prefix}{fit_full}.", f"{prefix}{fit_short}."])
    return "No HRV and no fitness estimate yet."


def render(facts: WeeklyFacts) -> Message:
    """The template: the week in the title, five body lines."""
    lines = [
        _runs_line(facts),
        _longest_line(facts),
        _load_line(facts),
        _sleep_line(facts),
        _hrv_fitness_line(facts),
    ]
    return Message(title=_title(facts), lines=tuple(line for line in lines if line))


def line_limit() -> int:
    """The per-line limit, in one place for the tests and the model's rules."""
    return LINE_LIMIT
