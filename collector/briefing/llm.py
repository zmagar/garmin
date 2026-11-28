"""The optional Ollama reword, and the two things it refuses to do.

Health data never leaves the house: a model whose name says ``cloud`` is refused,
and a URL that is not on the LAN is refused, both at settings load and again
immediately before every call. The prompt asks for the same content in friendlier
words and nothing else; ``guard`` decides whether the model obeyed.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

__all__ = [
    "DEFAULT_MODEL",
    "LlmError",
    "LlmResult",
    "Refusal",
    "SYSTEM_PROMPT",
    "WEEKLY_SYSTEM_PROMPT",
    "assert_local_model",
    "assert_local_url",
    "build_prompt",
    "reword",
]

log = logging.getLogger("collector.briefing.llm")

#: The model the plan ships. A ``cloud`` model would send the data off the machine,
#: so it is refused by name; this one is local and has no thinking mode.
DEFAULT_MODEL = "hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q4_K_XL"

#: Longest reply body the transport will read (the model has a 200-token budget).
MAX_BYTES = 512 * 1024

SYSTEM_PROMPT = """You are rewording a personal health summary for the person whose data it is.
You are not a doctor and you give no advice.

Follow every rule:
1. Keep every number exactly as it is written. Do not add a number, drop a number,
   round it, convert it, or write it out in words.
2. Do not add any information that is not in the summary.
3. Do not add advice, causes, diagnoses, or medical claims.
4. Your first line is the verdict word on its own: the summary's verdict word is
   repeated exactly, nothing else on that line. Your second line starts the reworded
   summary.
5. Keep it the same length: at most 4 lines, each under 70 characters. Plain text.
   No lists, no markdown, no emoji, no greeting, no sign-off, no questions.
6. If something is missing in the summary, say that it is missing."""


class Refusal(RuntimeError):
    """A model or host the briefing will never talk to."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class LlmError(RuntimeError):
    """The call itself failed: timeout, connection, HTTP status, unreadable body."""

    def __init__(self, reason: str, detail: str | None = None) -> None:
        super().__init__(reason if detail is None else f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def assert_local_model(model: str) -> None:
    """Refuse a model whose name says it runs somewhere else."""
    if "cloud" in (model or "").lower():
        raise Refusal(f"model {model!r} is a cloud model; health data stays here")


def assert_local_url(url: str) -> None:
    """Refuse anything that is not loopback, a private address, or a local name."""
    parsed = urllib.parse.urlsplit(url or "")
    host = (parsed.hostname or "").lower()
    if not host:
        raise Refusal(f"cannot read a host out of {url!r}")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # A name: allowed only when it cannot be a public FQDN.
        local = "." not in host or host.endswith((".local", ".lan", ".internal"))
        if not local:
            raise Refusal(
                f"{host!r} is not a local host name; the model must run on the LAN"
            ) from None
        return
    if not (address.is_loopback or address.is_private or address.is_link_local):
        raise Refusal(f"{host} is not a private address; the model must run on the LAN")


def build_prompt(light_word: str, body: str) -> str:
    """The user turn: the verdict word, the summary, and what to do with them."""
    return (
        f"Verdict word: {light_word}\n\n"
        f"Summary to reword:\n{body}\n\n"
        "Reply with the verdict word on the first line, then the reworded summary in "
        "warmer but equally plain words."
    )


class LlmResult:
    """What came back, and how long it took."""

    __slots__ = ("text", "model", "ms")

    def __init__(self, text: str, model: str, ms: int) -> None:
        self.text = text
        self.model = model
        self.ms = ms

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return f"LlmResult(model={self.model!r}, ms={self.ms}, chars={len(self.text)})"


#: The weekly summary's rules: the same guard, a different first line.
WEEKLY_SYSTEM_PROMPT = """You are rewording a personal summary of one week of running, sleep and recovery
for the person whose data it is. You are not a doctor and you give no advice.

Follow every rule:
1. Keep every number exactly as it is written. Do not add a number, drop a number,
   round it, convert it, or write it out in words.
2. Do not add any information that is not in the summary.
3. Do not add advice, causes, diagnoses, or medical claims.
4. Your first line is the word Week on its own, nothing else on that line. Your
   second line starts the reworded summary. Never say Ready, Caution, Rest or
   Unknown: this is a week, not a morning verdict.
5. Keep it the same length: at most 5 lines, each under 70 characters. Plain text.
   No lists, no markdown, no emoji, no greeting, no sign-off, no questions.
6. If something is missing in the summary, say that it is missing."""


def reword(
    *,
    body: str,
    light_word: str,
    model: str,
    url: str,
    timeout_s: float,
    keep_alive: str,
    system_prompt: str | None = None,
) -> LlmResult:
    """Ask the local model to reword ``body``; raise :class:`LlmError` on failure."""
    assert_local_model(model)
    assert_local_url(url)

    payload = {
        "model": model,
        "system": system_prompt or SYSTEM_PROMPT,
        "prompt": build_prompt(light_word, body),
        "stream": False,
        "think": False,
        "keep_alive": keep_alive,
        "options": {
            "temperature": 0.3,
            "top_p": 0.9,
            "num_predict": 200,
            "seed": 42,
        },
    }
    request = urllib.request.Request(
        f"{url}/api/generate",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    log.debug("llm: asking %s (%d chars in)", model, len(body))
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            raw = response.read(MAX_BYTES)
    except urllib.error.HTTPError as exc:
        raise LlmError("http", str(exc.code)) from None
    except TimeoutError:
        raise LlmError("timeout") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise LlmError("timeout") from None
        raise LlmError("conn", type(exc.reason).__name__) from None
    except OSError as exc:  # pragma: no cover - socket-level failure
        raise LlmError("conn", type(exc).__name__) from None
    elapsed_ms = int((time.monotonic() - started) * 1000)

    try:
        document = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        raise LlmError("parse", "response is not JSON") from None
    if not isinstance(document, dict):
        raise LlmError("parse", "response is not an object")
    text = document.get("response")
    if not isinstance(text, str) or not text.strip():
        raise LlmError("empty", "no response field")
    return LlmResult(text=text.strip(), model=model, ms=elapsed_ms)
