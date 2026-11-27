"""Shared test helpers (no fixtures, no health data).

``QuietLogs`` keeps the loader's deliberately noisy paths -- one log line per
broken file -- off the terminal, while leaving ``assertLogs`` working: it
installs its own handler.
"""

from __future__ import annotations

import logging
import unittest


def _restore_logging(handlers: list[logging.Handler], level: int) -> None:
    root = logging.getLogger()
    root.handlers[:] = handlers
    root.setLevel(level)


class QuietLogs(unittest.TestCase):
    """Base class that swaps the root handlers for a null one."""

    def setUp(self) -> None:
        root = logging.getLogger()
        handlers, level = list(root.handlers), root.level
        # Replace (not add to) the handlers: a StreamHandler left behind by a
        # previous test would still print.
        root.handlers[:] = [logging.NullHandler()]
        self.addCleanup(_restore_logging, handlers, level)


# ---------------------------------------------------------------------------
# A real HTTP server on 127.0.0.1, for the two clients that speak HTTP
# ---------------------------------------------------------------------------
#
# The Phase 6 tests do not mock ``urllib``: they point the real client at a real
# socket and assert on what arrived. A mock would prove that our code calls our
# mock; this proves that a real request is well formed.

import http.server
import threading
from dataclasses import dataclass, field


@dataclass(frozen=True)
class RecordedRequest:
    """One request the stub received."""

    method: str
    path: str
    headers: dict[str, str]
    body: bytes

    def json(self) -> object:
        import json

        return json.loads(self.body.decode("utf-8"))


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _serve(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        recorded = RecordedRequest(
            method=self.command,
            path=self.path,
            headers={key.lower(): value for key, value in self.headers.items()},
            body=body,
        )
        self.server.requests.append(recorded)
        status, payload = self.server.responder(recorded)
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            # The client timed out and hung up; that is the test, not a failure.
            return

    do_POST = _serve
    do_GET = _serve

    def log_message(self, *args: object) -> None:  # keep the test output clean
        return


class _StubServer(http.server.HTTPServer):
    def __init__(self, responder, address=("127.0.0.1", 0)) -> None:
        super().__init__(address, _Handler)
        self.responder = responder
        self.requests: list[RecordedRequest] = []


class StubServer:
    """``with StubServer(responder) as stub: ... stub.url``.

    ``responder`` takes the :class:`RecordedRequest` and returns
    ``(status, body_bytes)``; it may sleep, which is how the timeout case is
    tested. Every request is kept in ``stub.requests``.
    """

    def __init__(self, responder) -> None:
        self._responder = responder
        self._server: _StubServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "StubServer":
        self._server = _StubServer(self._responder)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    @property
    def url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def requests(self) -> list[RecordedRequest]:
        assert self._server is not None
        return self._server.requests
