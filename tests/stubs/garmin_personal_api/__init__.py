"""Offline stand-in for the official ``garmin_personal_api`` package.

``garmin/client.py`` imports ``GarminPersonalApiClient``, ``HttpError`` and
``PersonalApiAuthenticator``; this module provides those three, with the same
call signatures but no network. Every call is answered by a test-installed
:class:`StubServer`, which records the call and returns a canned payload or
raises a canned error.

Responses are delivered through the shared stub ``requests.Session`` so the
client's own request log and ``requests_made`` counter see them, exactly as they
would see real ones. A network failure raises ``requests.RequestException``
without delivering anything, which is what really happens too.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import requests

__all__ = [
    "BASE_URL",
    "GarminPersonalApiClient",
    "GarminPersonalApiError",
    "HttpError",
    "PersonalApiAuthenticator",
    "StubServer",
    "Token",
    "install",
    "server",
]

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"


class GarminPersonalApiError(Exception):
    """Base error of the official client."""


class HttpError(GarminPersonalApiError):
    """An HTTP response the official client refused to turn into data."""

    def __init__(self, status_code: int, response_text: str = "", path: str = "/"):
        super().__init__(f"HTTP {status_code} for {path}")
        self.status_code = status_code
        self.response_text = response_text


class Token:
    """Bearer token with a lifetime, like the library's ``Token``."""

    def __init__(
        self, access_token: str = "stub-token", expires_at: float | None = None
    ) -> None:
        self.access_token = access_token
        self.expires_at = time.time() + 3600.0 if expires_at is None else expires_at

    def __repr__(self) -> str:
        return f"Token(access_token={self.access_token!r})"


class StubServer:
    """Canned answers for one test, keyed by operation name.

    Each entry in :attr:`answers` is returned to the caller; an ``Exception``
    instance is raised instead, and a callable is invoked with the request's
    parameters (useful for "fail once, then succeed" cases). Every call is
    appended to :attr:`calls` as ``(operation, params)``.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answers: dict[str, Any] = {"token": Token()}

    def answer(self, operation: str, value: Any) -> StubServer:
        self.answers[operation] = value
        return self

    def handle(self, operation: str, **params: Any) -> Any:
        self.calls.append((operation, params))
        value = self.answers.get(operation)
        if isinstance(value, BaseException):
            raise value
        if callable(value):
            return value(**params)
        if value is None:
            raise HttpError(404, f"no stub answer for {operation}", path=operation)
        return value

    # -- assertions helpers ------------------------------------------------

    def count(self, operation: str) -> int:
        """Number of calls made to ``operation``."""
        return sum(1 for name, _ in self.calls if name == operation)

    def params(self, operation: str) -> list[dict[str, Any]]:
        """Parameters of every call to ``operation``, oldest first."""
        return [params for name, params in self.calls if name == operation]


_DEFAULT_SERVER = StubServer()
_SERVER = _DEFAULT_SERVER


def server() -> StubServer:
    """The server every fake client call goes to."""
    return _SERVER


def install(replacement: StubServer | None = None) -> StubServer:
    """Install ``replacement`` (or a fresh server) and return the previous one."""
    global _SERVER
    previous = _SERVER
    _SERVER = _DEFAULT_SERVER if replacement is None else replacement
    return previous


def _deliver(
    session: requests.Session | None,
    method: str,
    path: str,
    status_code: int,
    *,
    text: str = "",
) -> None:
    """Hand one response to the client's response hook, if there is a session."""
    if session is not None:
        session.deliver(method, BASE_URL + path, status_code, text=text)


def _write_cache(cache_file: Any) -> None:
    """Create the token cache file with a permissive mode on purpose.

    The collector is expected to tighten it to 600 itself, so the tests can see
    that happen instead of inheriting the library's good behaviour.
    """
    if not cache_file:
        return
    path = Path(cache_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o644)


class PersonalApiAuthenticator:
    """Token exchange + on-disk bearer cache, without the network."""

    def __init__(
        self,
        session: requests.Session | None = None,
        timeout: float | None = None,
        bearer_token_cache_file: Any = None,
        **kwargs: Any,
    ) -> None:
        self.session = session
        self.timeout = timeout
        self.cache_file = bearer_token_cache_file
        self.token_requests = 0
        self.force_refreshes = 0

    def obtain_token(self, api_key: str, force_refresh: bool = False) -> Token:
        try:
            token = server().handle(
                "token", api_key=api_key, force_refresh=force_refresh
            )
        except HttpError as exc:
            _deliver(
                self.session, "POST", TOKEN_PATH, exc.status_code, text=exc.response_text
            )
            raise
        self.token_requests += 1
        if force_refresh:
            self.force_refreshes += 1
        _deliver(self.session, "POST", TOKEN_PATH, 200)
        _write_cache(self.cache_file)
        return token if isinstance(token, Token) else Token(access_token=str(token))


class GarminPersonalApiClient:
    """Data endpoints, answered by the installed :class:`StubServer`."""

    def __init__(
        self,
        bearer_token: str,
        session: requests.Session | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> None:
        self.bearer_token = bearer_token
        self.session = session
        self.timeout = timeout

    def update_bearer_token(self, token: str) -> None:
        self.bearer_token = token

    # -- plumbing ----------------------------------------------------------

    def _get(self, operation: str, path: str, **params: Any) -> Any:
        try:
            payload = server().handle(operation, **params)
        except HttpError as exc:
            _deliver(self.session, "GET", path, exc.status_code, text=exc.response_text)
            raise
        _deliver(self.session, "GET", path, 200)
        return payload

    # -- endpoints ---------------------------------------------------------

    def get_daily_sleep_summaries(self, start: Any, end: Any) -> Any:
        path = (
            "/sleep-service/sleep/dailySleepSummariesByDate"
            f"?startDate={start}&endDate={end}"
        )
        return self._get("sleep_summaries", path, start=start, end=end)

    def get_daily_sleep(self, day: Any) -> Any:
        return self._get(
            "sleep_day", f"/sleep-service/sleep/dailySleep?date={day}", day=day
        )

    def get_daily_hrv_summaries(self, start: Any, end: Any) -> Any:
        return self._get(
            "hrv_summaries",
            f"/hrv-service/hrv/daily/{start}/{end}",
            start=start,
            end=end,
        )

    def get_daily_body_battery(self, start: Any, end: Any) -> Any:
        path = (
            "/wellness-service/wellness/bodyBattery/reports/daily"
            f"?startDate={start}&endDate={end}"
        )
        return self._get("body_battery", path, start=start, end=end)

    def get_daily_summaries(self, start: Any, end: Any) -> Any:
        path = (
            "/usersummary-service/v2/dailysummaries"
            f"?startDate={start}&endDate={end}"
        )
        return self._get("daily_summaries", path, start=start, end=end)

    def get_daily_stress(self, start: Any, end: Any) -> Any:
        return self._get(
            "stress",
            f"/usersummary-service/stats/stress/daily/{start}/{end}",
            start=start,
            end=end,
        )

    def search_activities(
        self,
        *,
        start: int,
        limit: int,
        start_date: Any,
        end_date: Any,
    ) -> Any:
        path = (
            "/activitylist-service/activities/search/activities"
            f"?start={start}&limit={limit}&startDate={start_date}&endDate={end_date}"
        )
        return self._get(
            "activities",
            path,
            offset=start,
            limit=limit,
            start=start_date,
            end=end_date,
        )

    def get_activity(self, activity_id: Any) -> Any:
        return self._get(
            "activity",
            f"/activity-service/activity/{activity_id}",
            activity_id=activity_id,
        )

    def download_activity(self, activity_id: Any) -> Any:
        return self._get(
            "activity_fit",
            f"/download-service/files/activity/{activity_id}",
            activity_id=activity_id,
        )
