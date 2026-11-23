"""Polite, retrying wrapper around Garmin's official Personal API client.

The ``garmin-connect-personal-api-python`` package owns the protocol: it
exchanges the Personal API key for a bearer token, caches that token, knows the
endpoint paths and decodes the JSON. This module adds the four things Phase 1
needs on top of it:

* one log line per HTTP request -- method, path, status, duration in ms -- and
  never the API key, the bearer token, the query string or any header;
* a minimum delay between requests (``REQUEST_SPACING_S``, default 2 s);
* exponential backoff on HTTP 429 and 5xx, at most ``MAX_ATTEMPTS`` (5) tries;
* a single forced token refresh and one retry when a request returns HTTP 401.

Response payloads are passed through untouched: this layer never rewrites what
Garmin sent, so the raw store stays faithful.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import date
from pathlib import Path
from time import monotonic, sleep
from typing import Any, Callable, TypeVar
from urllib.parse import urlparse

import requests
from garmin_personal_api import (
    GarminPersonalApiClient,
    HttpError,
    PersonalApiAuthenticator,
)

__all__ = [
    "AuthError",
    "ClientConfigError",
    "TransportError",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_SPACING_S",
    "DEFAULT_TIMEOUT_S",
    "DEFAULT_TOKEN_CACHE_FILE",
    "GarminClient",
]

log = logging.getLogger("collector.http")

DEFAULT_TOKEN_CACHE_FILE = "/data/token.json"
DEFAULT_SPACING_S = 2.0
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_TIMEOUT_S = 30.0

#: First retry delay; doubled per attempt. Garmin sends no Retry-After header.
BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 30.0

_T = TypeVar("_T")


def _hours_left(token: Any) -> str:
    """Human-readable token lifetime; never raises and never prints the token."""
    try:
        return f"{(float(token.expires_at) - time.time()) / 3600:.1f} h"
    except (AttributeError, TypeError, ValueError):
        return "an unknown period"


class ClientConfigError(RuntimeError):
    """The client cannot be built from the local configuration.

    Raised for a missing/empty API key or out-of-range tuning values. Never
    contains the key itself.
    """


class AuthError(RuntimeError):
    """Garmin rejected the API key, or a fresh token was rejected again."""


class TransportError(RuntimeError):
    """The network failed repeatedly; no HTTP response was ever received."""


class GarminClient:
    """Context manager around ``PersonalApiAuthenticator`` + ``GarminPersonalApiClient``.

    One ``requests.Session`` is shared by both official objects so that a single
    response hook sees every HTTP request the process makes -- including the
    token exchange -- which is what produces the one-line-per-request log and
    the ``requests_made`` counter.
    """

    def __init__(
        self,
        *,
        api_key: str,
        token_cache_file: str | Path = DEFAULT_TOKEN_CACHE_FILE,
        spacing_s: float = DEFAULT_SPACING_S,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ClientConfigError("GARMIN_PERSONAL_API_KEY is empty")
        if spacing_s < 0:
            raise ClientConfigError("REQUEST_SPACING_S must be zero or greater")
        if max_attempts < 1:
            raise ClientConfigError("MAX_ATTEMPTS must be at least 1")
        if timeout_s <= 0:
            raise ClientConfigError("REQUEST_TIMEOUT_S must be greater than zero")

        self._api_key = api_key.strip()
        self.token_cache_file = Path(token_cache_file).expanduser()
        self._spacing_s = float(spacing_s)
        self._max_attempts = int(max_attempts)
        self._timeout_s = float(timeout_s)

        self._session = requests.Session()
        self._session.hooks["response"].append(self._log_response)
        self._last_response_at: float | None = None
        self._requests_made = 0
        self._token: Any = None
        self._auth: PersonalApiAuthenticator | None = None
        self._client: GarminPersonalApiClient | None = None

    # -- lifecycle ---------------------------------------------------------

    def __enter__(self) -> GarminClient:
        self._auth = PersonalApiAuthenticator(
            session=self._session,
            timeout=self._timeout_s,
            bearer_token_cache_file=self.token_cache_file,
        )
        self._login(force=False)
        self._client = GarminPersonalApiClient(
            self._token.access_token,
            session=self._session,
            timeout=self._timeout_s,
        )
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the shared HTTP session (idempotent)."""
        self._session.close()

    def __repr__(self) -> str:
        # Deliberately excludes the API key and the bearer token.
        return (
            f"{type(self).__name__}(token_cache_file={str(self.token_cache_file)!r}, "
            f"spacing_s={self._spacing_s!r}, max_attempts={self._max_attempts!r}, "
            f"timeout_s={self._timeout_s!r})"
        )

    @property
    def requests_made(self) -> int:
        """Number of HTTP responses received, retries included (0 on a pure re-run)."""
        return self._requests_made

    # -- request plumbing --------------------------------------------------

    def _log_response(
        self, response: requests.Response, *args: Any, **kwargs: Any
    ) -> None:
        """Log one line per request. Path only: no query string, no headers."""
        try:
            self._requests_made += 1
            path = urlparse(response.url).path
            elapsed = getattr(response, "elapsed", None)
            millis = int(elapsed.total_seconds() * 1000) if elapsed is not None else -1
            request = getattr(response, "request", None)
            method = request.method if request is not None else "?"
            log.info("%s %s %s %dms", method, path, response.status_code, millis)
        except Exception:  # a broken log line must never break a sync
            pass
        finally:
            self._last_response_at = monotonic()

    def _wait_for_slot(self) -> None:
        """Sleep so consecutive requests are at least ``REQUEST_SPACING_S`` apart."""
        if self._spacing_s <= 0 or self._last_response_at is None:
            return
        remaining = self._spacing_s - (monotonic() - self._last_response_at)
        if remaining > 0:
            sleep(remaining)

    def _attempt(self, what: str, call: Callable[[], _T]) -> _T:
        """Run ``call`` with spacing and exponential backoff on 429/5xx."""
        for attempt in range(1, self._max_attempts + 1):
            self._wait_for_slot()
            try:
                return call()
            except HttpError as exc:
                status = exc.status_code or 0
                if not (status == 429 or status >= 500):
                    raise
                if attempt >= self._max_attempts:
                    log.error(
                        "%s: HTTP %d, giving up after %d attempts",
                        what,
                        status,
                        attempt,
                    )
                    raise
                delay = min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** (attempt - 1))
                log.warning(
                    "%s: HTTP %d, retrying in %.0fs (attempt %d/%d)",
                    what,
                    status,
                    delay,
                    attempt + 1,
                    self._max_attempts,
                )
                sleep(delay)
            except requests.RequestException as exc:
                if attempt >= self._max_attempts:
                    raise TransportError(
                        f"{what}: network error after {attempt} attempts "
                        f"({type(exc).__name__}: {str(exc)[:200]})"
                    ) from None
                delay = min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** (attempt - 1))
                log.warning(
                    "%s: network error (%s), retrying in %.0fs (attempt %d/%d)",
                    what,
                    type(exc).__name__,
                    delay,
                    attempt + 1,
                    self._max_attempts,
                )
                sleep(delay)
            finally:
                self._last_response_at = monotonic()
        raise AssertionError("unreachable: retry loop always returns or raises")

    def _login(self, *, force: bool) -> None:
        """Obtain a bearer token (cached unless ``force``) and hand it to the client."""

        def call() -> Any:
            assert self._auth is not None, "GarminClient must be used as a context manager"
            return self._auth.obtain_token(self._api_key, force_refresh=force)

        try:
            token = self._attempt("token request", call)
        except HttpError as exc:
            if exc.status_code == 401:
                raise AuthError(
                    "Garmin rejected the API key (HTTP 401); "
                    "check GARMIN_PERSONAL_API_KEY and whether the key expired"
                ) from None
            raise
        self._token = token
        if self._client is not None:
            self._client.update_bearer_token(token.access_token)
        self._tighten_token_cache()
        log.info("auth ok: token valid for %s", _hours_left(token))

    def _tighten_token_cache(self) -> None:
        """Best-effort mode 600 on the token cache.

        The client library already creates the file with 0600, but it does not
        fix the mode of a file that already exists, so an older copy could stay
        group/other-readable. A failure here is a warning, never fatal.
        """
        try:
            if self.token_cache_file.exists():
                os.chmod(self.token_cache_file, 0o600)
        except OSError as exc:
            log.warning(
                "could not set mode 600 on %s (%s)", self.token_cache_file, exc
            )

    def _request(self, what: str, call: Callable[[], _T]) -> _T:
        """Run a data request; on HTTP 401 refresh the token once and retry."""
        try:
            return self._attempt(what, call)
        except HttpError as exc:
            if exc.status_code != 401:
                raise
            log.warning("%s: HTTP 401, forcing a token refresh and retrying once", what)
        self._login(force=True)
        try:
            return self._attempt(what, call)
        except HttpError as exc:
            if exc.status_code == 401:
                raise AuthError(
                    f"{what}: HTTP 401 again after a forced token refresh; "
                    "the API key is probably revoked or expired"
                ) from None
            raise

    @property
    def _api(self) -> GarminPersonalApiClient:
        if self._client is None:
            raise ClientConfigError("GarminClient must be used as a context manager")
        return self._client

    # -- endpoints used by Phase 1 ----------------------------------------

    def sleep_summaries(self, start: date, end: date) -> Any:
        """``GET /sleep-service/sleep/dailySleepSummariesByDate`` for a range."""
        return self._request(
            f"sleep summaries {start}..{end}",
            lambda: self._api.get_daily_sleep_summaries(start, end),
        )

    def sleep_day(self, day: date) -> Any:
        """``GET /sleep-service/sleep/dailySleep`` for one night."""
        return self._request(
            f"daily sleep {day}",
            lambda: self._api.get_daily_sleep(day),
        )

    def hrv_summaries(self, start: date, end: date) -> Any:
        """``GET /hrv-service/hrv/daily/{start}/{end}``."""
        return self._request(
            f"hrv summaries {start}..{end}",
            lambda: self._api.get_daily_hrv_summaries(start, end),
        )

    def body_battery(self, start: date, end: date) -> Any:
        """``GET /wellness-service/wellness/bodyBattery/reports/daily``."""
        return self._request(
            f"body battery {start}..{end}",
            lambda: self._api.get_daily_body_battery(start, end),
        )

    def daily_summaries(self, start: date, end: date) -> Any:
        """``GET /usersummary-service/v2/dailysummaries``."""
        return self._request(
            f"daily summaries {start}..{end}",
            lambda: self._api.get_daily_summaries(start, end),
        )

    def stress(self, start: date, end: date) -> Any:
        """``GET /usersummary-service/stats/stress/daily/{start}/{end}``."""
        return self._request(
            f"stress {start}..{end}",
            lambda: self._api.get_daily_stress(start, end),
        )

    def activities(
        self, *, offset: int, limit: int, start: date, end: date
    ) -> Any:
        """``GET /activitylist-service/activities/search/activities`` for an inclusive range.

        ``offset`` is the API's ``start`` parameter; results are newest first.
        """
        return self._request(
            f"activity search {start}..{end} offset={offset}",
            lambda: self._api.search_activities(
                start=offset,
                limit=limit,
                start_date=start,
                end_date=end,
            ),
        )

    def activity(self, activity_id: int | str) -> Any:
        """``GET /activity-service/activity/{id}``."""
        return self._request(
            f"activity detail {activity_id}",
            lambda: self._api.get_activity(activity_id),
        )

    def activity_fit(self, activity_id: int | str) -> bytes:
        """``GET /download-service/files/activity/{id}`` -- the ZIP bytes."""
        return self._request(
            f"activity fit {activity_id}",
            lambda: self._api.download_activity(activity_id),
        )
