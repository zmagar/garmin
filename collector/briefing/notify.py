"""The phone: one POST to Home Assistant's notify service.

Two rules, both tested:

* the token is only ever in the ``Authorization`` header -- never in a log line,
  never in an exception message, never in a recorded error token;
* the briefing text is health data, so it is logged at DEBUG and nowhere else. INFO
  carries the shape (source, characters, milliseconds, status).

``data.url`` opens the Grafana morning dashboard on tap; ``data.group`` and
``data.push["thread-id"]`` both name the notification thread, because Android reads
``group`` and iOS reads ``thread-id`` and unknown keys are ignored by both.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

__all__ = [
    "NOTIFICATION_GROUP",
    "NotifyResult",
    "WEEKLY_GROUP",
    "build_payload",
    "send",
]

log = logging.getLogger("collector.briefing.notify")

#: The thread both platforms group the briefing under.
NOTIFICATION_GROUP = "garmin-briefing"
#: The thread the Sunday weekly summary is grouped under.
WEEKLY_GROUP = "garmin-weekly"

#: Statuses worth one immediate retry: a 5xx or a dropped connection can be a blip;
#: a 4xx will fail again in the same millisecond.
_RETRY = (500, 502, 503, 504)


@dataclass(frozen=True)
class NotifyResult:
    """``ok`` plus the short token recorded in ``briefing_log.error``."""

    ok: bool
    status: int | None = None
    error: str | None = None


def build_payload(
    *,
    title: str,
    body: str,
    dashboard_url: str,
    group: str = NOTIFICATION_GROUP,
) -> dict:
    """The JSON body Home Assistant's notify service expects."""
    return {
        "title": title,
        "message": body,
        "data": {
            "url": dashboard_url,
            "group": group,
            "push": {"thread-id": group},
        },
    }


def _post(*, url: str, token: str, payload: dict, timeout_s: float) -> int:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        response.read(1024)  # drain, but never log it
        return int(response.status)


def send(
    *,
    title: str,
    body: str,
    ha_url: str,
    service: str,
    token: str,
    dashboard_url: str,
    timeout_s: float = 20.0,
    attempts: int = 2,
    group: str = NOTIFICATION_GROUP,
) -> NotifyResult:
    """Push one notification. Returns a result; never raises for a remote failure."""
    if not token:
        return NotifyResult(False, error="no token")
    url = f"{ha_url}/api/services/{service.strip('/')}"
    payload = build_payload(
        title=title, body=body, dashboard_url=dashboard_url, group=group
    )
    log.debug("notify: %s title=%r body=%r", url, title, body)

    last = NotifyResult(False, error="conn")
    for attempt in range(1, max(1, attempts) + 1):
        started = time.monotonic()
        try:
            status = _post(url=url, token=token, payload=payload, timeout_s=timeout_s)
        except urllib.error.HTTPError as exc:
            # The code, never the body: a remote service's text has no business in
            # a health-data log, and it cannot help anyone debug a 401 anyway.
            last = NotifyResult(False, status=exc.code, error=f"http:{exc.code}")
            if exc.code not in _RETRY or attempt == attempts:
                break
            log.warning("notify: HTTP %d, retrying once", exc.code)
            continue
        except TimeoutError:
            last = NotifyResult(False, error="timeout")
            if attempt == attempts:
                break
            log.warning("notify: timed out, retrying once")
            continue
        except urllib.error.URLError as exc:
            last = NotifyResult(False, error=f"conn:{type(exc.reason).__name__}")
            if attempt == attempts:
                break
            log.warning("notify: connection failed, retrying once")
            continue
        except OSError as exc:  # pragma: no cover - socket-level failure
            last = NotifyResult(False, error=f"conn:{type(exc).__name__}")
            break
        elapsed_ms = int((time.monotonic() - started) * 1000)
        log.info("notify: sent status=%d in %d ms (%d chars)", status, elapsed_ms, len(body))
        return NotifyResult(True, status=status)
    log.error("notify: failed (%s)", last.error)
    return last
