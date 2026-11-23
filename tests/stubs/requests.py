"""Minimal offline stand-in for ``requests``.

``garmin/client.py`` needs three things from the library: a ``Session`` whose
``hooks["response"]`` list is called once per response, ``RequestException`` for
network failures, and responses carrying ``url``/``status_code``/``elapsed``/
``request.method`` for the request log. :class:`Session` provides exactly those
and nothing else -- there is no ``get``/``post``, so a test that tried to reach
the network would fail loudly instead of silently succeeding.

The fake Garmin client in ``garmin_personal_api`` calls :meth:`Session.deliver`
to hand a canned response to the hooks, exactly like a real response would.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

__all__ = ["Request", "RequestException", "Response", "Session"]


class RequestException(Exception):
    """Base class for network-level failures (connection reset, DNS, timeout)."""


class Request:
    """The request a response was produced for."""

    def __init__(self, method: str, url: str) -> None:
        self.method = method
        self.url = url

    def __repr__(self) -> str:
        return f"<Request [{self.method}]>"


class Response:
    """A canned HTTP response."""

    def __init__(
        self,
        method: str,
        url: str,
        status_code: int,
        *,
        elapsed_s: float = 0.0,
        text: str = "",
    ) -> None:
        self.url = url
        self.status_code = status_code
        self.request = Request(method, url)
        self.elapsed = timedelta(seconds=elapsed_s)
        self.text = text
        self.content = text.encode("utf-8")
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return json.loads(self.text)

    def __repr__(self) -> str:
        return f"<Response [{self.status_code}]>"


class Session:
    """Session object with a response hook list and a ``deliver`` entry point."""

    def __init__(self) -> None:
        self.hooks: dict[str, list[Any]] = {"response": []}
        self.closed = False
        self.delivered: list[Response] = []

    def close(self) -> None:
        self.closed = True

    def deliver(
        self,
        method: str,
        url: str,
        status_code: int,
        *,
        text: str = "",
        elapsed_s: float = 0.0,
    ) -> Response:
        """Record a response, run every response hook, and return it."""
        response = Response(
            method, url, status_code, elapsed_s=elapsed_s, text=text
        )
        self.delivered.append(response)
        for hook in list(self.hooks.get("response", [])):
            hook(response)
        return response
