"""The template: deterministic text, and the only text that is trusted.

Four short lines and a title that fits a lock screen. Every line has one job and
one source column (see ``docs/PHASE6_PLAN.md`` §3), every missing input says so in
words, and an unknown light never sounds alarming.

Nothing here is allowed to print ``None``: ``facts`` has already turned every
absence into a sentence, and the tests assert it over the whole matrix.
"""

from __future__ import annotations

from dataclasses import dataclass

from .facts import Facts, fmt_pace, fmt_threshold, fmt_two_places

__all__ = [
    "LIGHT_WORDS",
    "LINE_LIMIT",
    "MAX_LINES",
    "Message",
    "NO_SLEEP_LABEL",
    "REASON_LABELS",
    "TITLE_LIMIT",
    "label_for",
    "render",
]

#: The verdict word for each light. It is also the first word of the title, and the
#: word the model has to repeat on its own first line.
LIGHT_WORDS: dict[str, str] = {
    "green": "Ready",
    "yellow": "Caution",
    "red": "Rest",
    "unknown": "Unknown",
}

#: A lock screen shows about this much before it truncates.
TITLE_LIMIT = 40
MAX_LINES = 4
LINE_LIMIT = 70

#: The title's tail, from ``readiness_daily.reasons`` (which the readiness view
#: already phrases for humans). First match wins; reasons that only say a value is
#: *absent* are skipped, because "HRV low" for a missing HRV would be a lie.
REASON_LABELS: tuple[tuple[str, str], ...] = (
    ("sleep ", "sleep short"),
    ("HRV ", "HRV low"),
    ("load ", "load high"),
)
#: Reasons for an input that is ``unknown``, not bad: never a title label. The load
#: guard's reason is one of these -- on .227 (2026-11-26) a green day after a layoff
#: came out as "Ready · load high" before it was listed here.
_NOT_A_VERDICT: tuple[str, ...] = ("no data", "no baseline", "too little recent training")

#: A day whose sleep has not arrived yet says exactly this, whatever the reasons say.
NO_SLEEP_LABEL = "no sleep yet"


@dataclass(frozen=True)
class Message:
    """Title plus the body lines that will be sent."""

    title: str
    lines: tuple[str, ...]

    @property
    def body(self) -> str:
        return "\n".join(self.lines)

    @property
    def word(self) -> str:
        """The verdict word the title starts with."""
        return self.title.split(" · ", 1)[0]


def label_for(facts: Facts) -> str | None:
    """The title's tail, or ``None`` when the verdict word says enough."""
    if facts.sleep_missing:
        return NO_SLEEP_LABEL
    if facts.light == "green":
        return None             # green means no input is bad; any reason is an "unknown"
    for reason in facts.reasons:
        lowered = reason.lower()
        if any(skip in lowered for skip in _NOT_A_VERDICT):
            continue
        for prefix, label in REASON_LABELS:
            if reason.startswith(prefix):
                return label
    return None


def _fit(candidates: list[str]) -> str:
    """The first candidate that fits a line; the last one is always accepted."""
    for candidate in candidates[:-1]:
        if len(candidate) <= LINE_LIMIT:
            return candidate
    return candidates[-1]


def _sleep_line(facts: Facts) -> str:
    if facts.sleep_missing or not facts.sleep_hours:
        return "No sleep recorded yet."
    if not facts.sleep_pct:
        return _fit([f"Sleep {facts.sleep_hours}, no baseline yet."])
    base = f"Sleep {facts.sleep_hours} ({facts.sleep_pct})"
    if facts.deep_rem:
        base = f"{base}, {facts.deep_rem}"
    candidates = [f"{base}."]
    if facts.deep_rem and facts.bedtime:
        candidates.insert(0, f"{base}, {facts.bedtime}.")
    elif not facts.deep_rem and facts.bedtime:
        candidates.insert(0, f"{base}, {facts.bedtime}.")
    return _fit(candidates)


def _hrv_line(facts: Facts) -> str:
    if facts.hrv_missing or not facts.hrv_ms:
        return "No HRV recorded yet."
    if not facts.hrv_range or not facts.hrv_band:
        return f"HRV {facts.hrv_ms}, no baseline yet."
    # The band is the view's own verdict; the range is its yellow edge
    # (mean ± readiness_hrv_yellow_sd × SD), so the words cannot disagree with it.
    if facts.hrv_band == "green" and above_range(facts.hrv_ms, facts.hrv_range):
        tail = f"above your {facts.hrv_range} range"
    elif facts.hrv_band == "green":
        tail = f"inside your {facts.hrv_range} range"
    elif facts.hrv_band == "yellow":
        tail = f"below your {facts.hrv_range} range"
    else:
        tail = f"well below your {facts.hrv_range} range"
    return f"HRV {facts.hrv_ms}, {tail}."


def _load_line(facts: Facts) -> str:
    if facts.load_state == "missing":
        return "Load not rated: no data yet."
    if facts.load_state == "guarded":
        return "Load not rated: too little recent training."
    acwr = fmt_two_places(facts.acwr)
    try:
        red = float(facts.acwr_red)
        yellow = float(facts.acwr_yellow)
    except ValueError:  # pragma: no cover - only if analysis_config is unreadable
        return f"Load {acwr}."
    if facts.acwr is not None and facts.acwr > red:
        return f"Load {acwr} — above your {fmt_threshold(facts.acwr_red)} red line."
    if facts.acwr is not None and facts.acwr > yellow:
        return f"Load {acwr} — above your {fmt_threshold(facts.acwr_yellow)} line."
    return f"Load {acwr} — comfortably under {facts.acwr_yellow}."


def _run_line(facts: Facts) -> str:
    run = facts.run
    if run is None:
        return "No run yesterday."
    km = f"{run.distance_km:.1f} km"
    kind = "treadmill" if run.indoor else ("easy" if run.easy else "run")
    pace = fmt_pace(run.pace_s_per_km)
    base = f"Yesterday: {km} {kind}, {pace}/km" if pace else f"Yesterday: {km} {kind}"
    candidates: list[str] = []
    # Phase 8: the heat clause is optional like every other clause -- `_fit` drops it
    # when the line would not fit, and never drops a number that has no shorter form.
    warm = f", {run.warm}" if getattr(run, "warm", None) else ""
    if run.drift_pct is not None and run.drift_pct >= 10:
        candidates.append(f"{base}, HR drift {run.drift_pct:.1f}%{warm}.")
    if run.avg_hr_bpm is not None:
        candidates.append(f"{base}, avg HR {int(round(run.avg_hr_bpm))}{warm}.")
    if warm:
        candidates.append(f"{base}{warm}.")
    candidates.append(f"{base}.")
    return _fit(candidates)


def render(facts: Facts) -> Message:
    """The template: title from the light and its worst reason, four body lines."""
    word = LIGHT_WORDS.get(facts.light, LIGHT_WORDS["unknown"])
    label = label_for(facts)
    title = f"{word} · {label}" if label else word
    if len(title) > TITLE_LIMIT:
        title = title[: TITLE_LIMIT - 1].rstrip(" ·") + "…"
    lines = (
        _sleep_line(facts),
        _hrv_line(facts),
        _load_line(facts),
        _run_line(facts),
    )
    strain = strain_line(facts)
    if strain:
        lines = (strain, *lines)        # first, so it is visible on the lock screen
    return Message(title=title, lines=lines)


def strain_line(facts: Facts) -> str | None:
    """Resting HR up, HRV low and breathing up together (``strain_daily``, 011).

    Worded as strain, not illness: on real data the three move together on
    illness, travel, holidays and hard efforts alike, and on the one confirmed
    illness they arrived with the first symptoms, not before.
    """
    if not facts.strain_rhr_up or not facts.strain_resp_up:
        return None
    return _fit([
        f"Strain signs: resting HR {facts.strain_rhr_up}, HRV low, breathing "
        f"{facts.strain_resp_up}. Go easy today.",
        f"Strain signs: resting HR {facts.strain_rhr_up}, breathing {facts.strain_resp_up}.",
    ])


def above_range(value: str | None, hrv_range: str | None) -> bool:
    """True when the printed value is above the printed range's top edge.

    The bands only have a LOW side (yellow/red = below), so a high night is
    "green", and "39 ms, inside your 28–37 range" was printed on .227 on
    2026-11-30. Compared on the printed integers, so the words always agree with
    the numbers the reader sees.
    """
    if not value or not hrv_range or "–" not in hrv_range:
        return False
    try:
        shown = int(str(value).split()[0])
        top = int(hrv_range.split("–")[1])
    except ValueError:
        return False
    return shown > top

