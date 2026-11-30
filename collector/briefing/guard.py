"""The guard: does the model's reply carry exactly the template's facts?

Two strings go in — the template and the reply — and a verdict comes out. It is
pure, so every example in ``docs/PHASE6_PLAN.md`` §5 can be a unit test.

What it rejects, in this order: nothing at all; a wrong (or missing) verdict word
on the first line; another light's word anywhere; a reply that is too long; a
number the template did not print; a number the template *did* print and the reply
dropped. A rejection is never fatal: the caller sends the template instead and
counts the reason.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from .message import LINE_LIMIT, MAX_LINES, Message

__all__ = [
    "SCAN_WORDS",
    "VERDICT_SYNONYMS",
    "Verdict",
    "VerdictWords",
    "canonical_numbers",
    "check",
]

#: Words accepted as the verdict on the *first line* (``Rest`` is the template's
#: own word for red, so it belongs here).
VERDICT_SYNONYMS: dict[str, tuple[str, ...]] = {
    "green": ("ready", "green"),
    "yellow": ("caution", "yellow"),
    "red": ("rest", "red"),
    "unknown": ("unknown",),
}

#: Words that must not appear anywhere in the reply unless they are this light's
#: own verdict. Deliberately without "rest": "the rest of the night" is not a
#: verdict, and rejecting a good rewording for it would be a false positive.
SCAN_WORDS: dict[str, tuple[str, ...]] = {
    "green": ("ready", "green"),
    "yellow": ("caution", "yellow"),
    "red": ("red",),
    "unknown": ("unknown",),
}

#: ``6:42`` -- a pace, which stays ``m:ss`` and never becomes ``402``.
_PACE = re.compile(r"(?<![\d:])(\d{1,3}):([0-5]\d)(?![\d:])")
#: ``31–40``, ``31-40``, ``31 to 40`` -- a range is two numbers.
_RANGE = re.compile(
    r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*(?:[–—-]\s*|\bto\b\s*)(\d+(?:[.,]\d+)?)"
)
#: Everything else: integers, decimals, percentages, ``+12``.
_NUMBER = re.compile(r"(?<![\d.,])[+-]?\d+(?:[.,]\d+)?")
_PUNCTUATION = " \t.:;,·—–-!?\"'()[]"


@dataclass(frozen=True)
class VerdictWords:
    """The first-line words a reply must use, and the verdict words it may not.

    The morning briefing derives both from the day's light; the weekly summary has
    no light, so it names its own word (``Week``) and forbids the four readiness
    verdicts -- a weekly summary must never claim to be ``Ready`` or ``Rest``.
    """

    expected: tuple[str, ...]
    forbidden: tuple[str, ...]


#: The weekly summary's verdict: its own first line, none of the day's four.
WEEKLY_VERDICT = VerdictWords(
    expected=("week",),
    forbidden=("ready", "green", "caution", "yellow", "red", "unknown"),
)


@dataclass(frozen=True)
class Verdict:
    """``ok`` plus the body to send, or the reason it was rejected."""

    ok: bool
    reason: str | None = None
    detail: str | None = None
    body: str | None = None


def _canonical(raw: str) -> str | None:
    """``7.50 -> 7.5``, ``106,5 -> 106.5``, ``+12 -> 12``, ``-3 -> 3``."""
    text = raw.strip().lstrip("+-").replace(",", ".").rstrip(".")
    if not text:
        return None
    try:
        value = Decimal(text)
    except ArithmeticError:  # pragma: no cover - the regex only emits numbers
        return None
    if value == value.to_integral_value():
        return str(int(value))
    return format(value.normalize(), "f")


def canonical_numbers(text: str) -> list[str]:
    """Every number in ``text``, as the forms two spellings have to share.

    A pace stays a pace (``6:42``, never ``402``); a range becomes its two ends;
    percentages and units drop away; trailing zeros and a decimal comma go.
    """
    numbers: list[str] = []

    def take_pace(match: re.Match) -> str:
        numbers.append(f"{int(match.group(1))}:{int(match.group(2)):02d}")
        return " "

    def take_range(match: re.Match) -> str:
        for group in (match.group(1), match.group(2)):
            value = _canonical(group)
            if value is not None:
                numbers.append(value)
        return " "

    rest = _PACE.sub(take_pace, text)
    rest = _RANGE.sub(take_range, rest)
    for match in _NUMBER.finditer(rest):
        value = _canonical(match.group(0))
        if value is not None:
            numbers.append(value)
    return numbers


def _clean(word: str) -> str:
    return word.strip().strip(_PUNCTUATION).lower()


def check(
    reply: str,
    *,
    template: Message,
    light: str | None = None,
    verdict: VerdictWords | None = None,
    max_lines: int = MAX_LINES,
    line_limit: int = LINE_LIMIT,
) -> Verdict:
    """Accept the reply only if it is the template's content, in other words.

    ``light`` is the morning briefing's way in; ``verdict`` is the general one the
    weekly summary uses. Exactly one of them is required.
    """
    if verdict is None and light is None:
        raise ValueError("check() needs either light= or verdict=")
    if verdict is None:
        accepted = VERDICT_SYNONYMS.get(str(light), VERDICT_SYNONYMS["unknown"])
        forbidden = tuple(
            word
            for other, words in SCAN_WORDS.items()
            if other != light
            for word in words
        )
    else:
        accepted = verdict.expected
        forbidden = verdict.forbidden

    text = (reply or "").strip()
    if not text:
        return Verdict(False, "empty", "no output")

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return Verdict(False, "empty", "no output")

    first, body = lines[0], lines[1:]
    if _clean(first) not in accepted:
        return Verdict(False, "light", f"first line {first!r}")

    # The template itself may use another light's word in a sentence -- "above
    # your 1.5 red line" is the load line -- so a word the template already uses
    # is not evidence that the model changed the verdict.
    template_text = f"{template.title}\n{template.body}"
    own_words = {
        word
        for word in forbidden
        if re.search(rf"\b{re.escape(word)}\b", template_text, re.IGNORECASE)
    }
    for word in forbidden:
        if word in own_words or word in accepted:
            continue
        if re.search(rf"\b{re.escape(word)}\b", text, re.IGNORECASE):
            return Verdict(False, "light", f"other verdict {word!r}")

    if not body:
        return Verdict(False, "empty", "no body")
    # A template may carry one extra line on an unusual day (the strain line, 011);
    # the reply may be as long as the template it rewords, never longer.
    max_lines = max(max_lines, len(template.lines))
    if len(body) > max_lines:
        return Verdict(False, "length", f"{len(body)} lines")
    for line in body:
        if len(line) > line_limit:
            return Verdict(False, "length", f"{len(line)} chars")

    allowed = Counter(canonical_numbers(f"{template.title}\n{template.body}"))
    got = Counter(canonical_numbers(text))
    # Invented or changed first: a number the template never printed is the
    # failure worth naming, and a substitution (91 -> 90) reports it as extra:90
    # rather than as the dropped 91 it also is.
    for number in got:
        if number not in allowed:
            return Verdict(False, "number", f"extra:{number}")
    # Every number must survive at least ONCE. Not as often as the template
    # printed it: "5.5 km ... outdoor 5.5 km ... longest 5.5 km" said once in a
    # natural sentence is not a dropped fact (the .227 weekly dry run, 2026-11-27).
    for number in allowed:
        if got[number] < 1:
            return Verdict(False, "number", f"missing:{number}")

    return Verdict(True, body="\n".join(body))
