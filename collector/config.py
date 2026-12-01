"""Runtime configuration for the collector, read from the environment.

Every value has a documented default; only ``GARMIN_PERSONAL_API_KEY`` is
required. Errors never echo secret values.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, time
from pathlib import Path
from typing import Any, Callable, Mapping

__all__ = [
    "BriefingSettings",
    "ConfigError",
    "DEFAULT_TOKEN_CACHE_FILE",
    "DbSettings",
    "Settings",
    "raw_dir_from_env",
]

DEFAULT_TOKEN_CACHE_FILE = "/data/token.json"
DEFAULT_RAW_DIR = "raw"
DEFAULT_SPACING_S = 2.0
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_TIMEOUT_S = 30.0
DEFAULT_PAGE_LIMIT = 20
DEFAULT_REFRESH_DAYS = 2
DEFAULT_METRICS_PORT = 9466

#: The morning briefing. Everything here is environment, not `analysis_config`:
#: the analysis table exists so the *views* (and Grafana) can read a threshold in
#: SQL, and none of these is read by a view. Timing and HTTP belong to the
#: deployment, exactly like REFRESH_DAYS and METRICS_PORT.
DEFAULT_HA_URL = "http://192.168.0.244:8123"
DEFAULT_HA_NOTIFY_SERVICE = "notify/mobile_app_alex_s_iphone_16"
DEFAULT_HA_TIMEOUT_S = 20.0
DEFAULT_DASHBOARD_URL = "http://192.168.0.244:3000/d/garmin-morning"
DEFAULT_LLM_URL = "http://192.168.0.227:11434"
DEFAULT_LLM_MODEL = "hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q4_K_XL"
DEFAULT_LLM_TIMEOUT_S = 90.0
DEFAULT_LLM_KEEP_ALIVE = "5m"
DEFAULT_WINDOW_START = "06:00"
DEFAULT_SEND_ANYWAY = "10:00"
DEFAULT_LAST_ATTEMPT = "10:30"
DEFAULT_WINDOW_END = "10:45"
DEFAULT_CHECK_EVERY_MIN = 15

#: The weekly summary: Sunday evening, for the ISO week that is ending.
DEFAULT_WEEKLY_SEND_AT = "18:00"
DEFAULT_WEEKLY_LAST_ATTEMPT = "21:00"
DEFAULT_WEEKLY_WINDOW_END = "21:15"
DEFAULT_WEEKLY_CHECK_EVERY_MIN = 15
DEFAULT_WEEKLY_DASHBOARD_URL = "http://192.168.0.244:3000/d/garmin-runs"

#: Weather. Two endpoints: the archive is the source of record and lags, the forecast
#: endpoint fills in the last few days so the briefing can talk about yesterday.
DEFAULT_WEATHER_BASE_URL = "https://archive-api.open-meteo.com/v1/archive"
DEFAULT_WEATHER_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
DEFAULT_WEATHER_MAX_REQUESTS = 5
DEFAULT_WEATHER_SPACING_S = 2.0
DEFAULT_WEATHER_TIMEOUT_S = 30.0

#: Postgres defaults match the `db` service in docker-compose.yml. psycopg reads
#: the same PG* names itself, but they are resolved here so `migrate` can print
#: its target and so a typo fails with a message instead of a stack trace.
DEFAULT_PGHOST = "localhost"
DEFAULT_PGPORT = 5432
DEFAULT_PGDATABASE = "garmin"
DEFAULT_PGUSER = "garmin"
DEFAULT_CONNECT_TIMEOUT_S = 10


class ConfigError(RuntimeError):
    """A required setting is missing or a value is out of range."""


def _clock_setting(env: Mapping[str, str], name: str, default: str) -> time:
    """Read an optional ``HH:MM`` setting (local wall clock)."""
    raw = str(env.get(name) or "").strip() or default
    try:
        hour, minute = raw.split(":")
        return time(int(hour), int(minute))
    except (ValueError, AttributeError):
        raise ConfigError(f"{name}={raw!r} is not a time in HH:MM form") from None


def _iso_date_setting(env: Mapping[str, str], name: str) -> date | None:
    """Read an optional ``YYYY-MM-DD`` setting; empty or absent means ``None``."""
    raw = str(env.get(name) or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ConfigError(f"{name}={raw!r} is not a date in YYYY-MM-DD form") from None


def raw_dir_from_env(environ: Mapping[str, str] | None = None) -> Path:
    """The raw store directory (``RAW_DIR``, default ``raw``), absolute."""
    env = os.environ if environ is None else environ
    raw_dir = Path(env.get("RAW_DIR") or DEFAULT_RAW_DIR).expanduser()
    if not raw_dir.is_absolute():
        raw_dir = raw_dir.resolve()
    return raw_dir


def _number(
    env: Mapping[str, str],
    name: str,
    default: Any,
    cast: Callable[[str], Any],
    *,
    minimum: Any,
    maximum: Any = None,
) -> Any:
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = cast(str(raw).strip())
    except ValueError:
        raise ConfigError(f"{name}={str(raw).strip()!r} is not a valid number") from None
    if value < minimum or (maximum is not None and value > maximum):
        bound = f">= {minimum}" if maximum is None else f"between {minimum} and {maximum}"
        raise ConfigError(f"{name}={value} must be {bound}")
    return value


@dataclass(frozen=True)
class Settings:
    """Everything one sync run needs, resolved from the environment."""

    api_key: str = field(repr=False)
    token_cache_file: Path
    raw_dir: Path
    spacing_s: float
    max_attempts: int
    timeout_s: float
    page_limit: int
    refresh_days: int
    today: date
    #: ``GARMIN_API_KEY_EXPIRES=YYYY-MM-DD``. The API never reports the key's
    #: expiry, so it is configured by hand; ``None`` means "not configured",
    #: which leaves the expiry gauge out of ``/metrics`` entirely.
    api_key_expires: date | None = None
    #: ``METRICS_PORT`` -- where ``collector serve`` publishes ``/metrics``.
    metrics_port: int = DEFAULT_METRICS_PORT

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        today: date | None = None,
    ) -> Settings:
        env = os.environ if environ is None else environ

        api_key = (env.get("GARMIN_PERSONAL_API_KEY") or "").strip()
        if not api_key:
            raise ConfigError(
                "GARMIN_PERSONAL_API_KEY is not set; put it in .env "
                "(see .env.example) and run through docker compose"
            )

        raw_dir = raw_dir_from_env(env)

        return cls(
            api_key=api_key,
            token_cache_file=Path(
                env.get("TOKEN_CACHE_FILE") or DEFAULT_TOKEN_CACHE_FILE
            ).expanduser(),
            raw_dir=raw_dir,
            spacing_s=_number(
                env, "REQUEST_SPACING_S", DEFAULT_SPACING_S, float, minimum=0.0
            ),
            max_attempts=_number(
                env, "MAX_ATTEMPTS", DEFAULT_MAX_ATTEMPTS, int, minimum=1, maximum=10
            ),
            timeout_s=_number(
                env, "REQUEST_TIMEOUT_S", DEFAULT_TIMEOUT_S, float, minimum=0.1
            ),
            page_limit=_number(
                env, "ACTIVITY_PAGE_LIMIT", DEFAULT_PAGE_LIMIT, int, minimum=1
            ),
            refresh_days=_number(
                env, "REFRESH_DAYS", DEFAULT_REFRESH_DAYS, int, minimum=0
            ),
            today=today or date.today(),
            api_key_expires=_iso_date_setting(env, "GARMIN_API_KEY_EXPIRES"),
            metrics_port=_number(
                env, "METRICS_PORT", DEFAULT_METRICS_PORT, int, minimum=1, maximum=65535
            ),
        )


@dataclass(frozen=True)
class DbSettings:
    """Where the collector database lives, resolved from the PG* environment.

    ``sync`` needs none of this: only ``migrate`` and ``normalize`` do, so the
    Garmin API key is not required for them.
    """

    host: str
    port: int
    dbname: str
    user: str
    password: str = field(repr=False)
    connect_timeout_s: int = DEFAULT_CONNECT_TIMEOUT_S

    def describe(self) -> str:
        """``user@host:port/db`` for log lines -- never includes the password."""
        return f"{self.user}@{self.host}:{self.port}/{self.dbname}"

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> DbSettings:
        env = os.environ if environ is None else environ
        return cls(
            host=(env.get("PGHOST") or DEFAULT_PGHOST).strip(),
            port=_number(env, "PGPORT", DEFAULT_PGPORT, int, minimum=1, maximum=65535),
            dbname=(env.get("PGDATABASE") or DEFAULT_PGDATABASE).strip(),
            user=(env.get("PGUSER") or DEFAULT_PGUSER).strip(),
            password=(env.get("PGPASSWORD") or "").strip(),
            connect_timeout_s=_number(
                env,
                "PGCONNECT_TIMEOUT",
                DEFAULT_CONNECT_TIMEOUT_S,
                int,
                minimum=1,
                maximum=60,
            ),
        )


@dataclass(frozen=True)
class BriefingSettings:
    """Everything the morning briefing needs from the environment.

    ``llm_model`` empty means "template only": no request, and no fallback counted,
    because nothing was attempted. A model whose name contains ``cloud`` is refused
    here (and again before every call) so health data cannot leave the house by a
    copy-paste.
    """

    ha_url: str
    ha_token: str = field(repr=False)
    ha_service: str
    ha_timeout_s: float
    dashboard_url: str
    llm_url: str
    llm_model: str
    llm_timeout_s: float
    llm_keep_alive: str
    window_start: time
    send_anyway: time
    last_attempt: time
    window_end: time
    every_min: int

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "BriefingSettings":
        env = os.environ if environ is None else environ
        settings = cls(
            ha_url=(env.get("HA_URL") or DEFAULT_HA_URL).strip().rstrip("/"),
            ha_token=(env.get("HA_TOKEN") or "").strip(),
            ha_service=(env.get("HA_NOTIFY_SERVICE") or DEFAULT_HA_NOTIFY_SERVICE)
            .strip()
            .strip("/"),
            ha_timeout_s=_number(
                env, "HA_TIMEOUT_S", DEFAULT_HA_TIMEOUT_S, float, minimum=1.0
            ),
            dashboard_url=(env.get("BRIEFING_DASHBOARD_URL") or DEFAULT_DASHBOARD_URL).strip(),
            llm_url=(env.get("BRIEFING_LLM_URL") or DEFAULT_LLM_URL).strip().rstrip("/"),
            llm_model=(env.get("BRIEFING_LLM_MODEL", DEFAULT_LLM_MODEL) or "").strip(),
            llm_timeout_s=_number(
                env, "BRIEFING_LLM_TIMEOUT_S", DEFAULT_LLM_TIMEOUT_S, float, minimum=1.0
            ),
            llm_keep_alive=(env.get("BRIEFING_LLM_KEEP_ALIVE") or DEFAULT_LLM_KEEP_ALIVE).strip(),
            window_start=_clock_setting(env, "BRIEFING_WINDOW_START", DEFAULT_WINDOW_START),
            send_anyway=_clock_setting(env, "BRIEFING_SEND_ANYWAY", DEFAULT_SEND_ANYWAY),
            last_attempt=_clock_setting(env, "BRIEFING_LAST_ATTEMPT", DEFAULT_LAST_ATTEMPT),
            window_end=_clock_setting(env, "BRIEFING_WINDOW_END", DEFAULT_WINDOW_END),
            every_min=_number(
                env, "BRIEFING_CHECK_EVERY_MIN", DEFAULT_CHECK_EVERY_MIN, int,
                minimum=1, maximum=180,
            ),
        )
        # A model that lives anywhere but here is refused at load, not at 06:00.
        from .briefing import llm as briefing_llm

        if settings.llm_model:
            briefing_llm.assert_local_model(settings.llm_model)
            briefing_llm.assert_local_url(settings.llm_url)
        return settings

    @property
    def can_send(self) -> bool:
        """A push needs a token; without one, only ``--dry-run`` works."""
        return bool(self.ha_token)

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_model)

    def llm_seconds(self) -> float:
        return self.llm_timeout_s


@dataclass(frozen=True)
class WeatherSettings:
    """Where to ask for weather, and how hard. The thresholds live in the database."""

    base_url: str
    forecast_url: str
    max_requests: int
    spacing_s: float
    timeout_s: float

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "WeatherSettings":
        env = os.environ if environ is None else environ
        return cls(
            base_url=(env.get("WEATHER_BASE_URL") or DEFAULT_WEATHER_BASE_URL).strip(),
            forecast_url=(
                env.get("WEATHER_FORECAST_URL") or DEFAULT_WEATHER_FORECAST_URL
            ).strip(),
            max_requests=_number(
                env, "WEATHER_MAX_REQUESTS_PER_CYCLE", DEFAULT_WEATHER_MAX_REQUESTS, int,
                minimum=0, maximum=100,
            ),
            spacing_s=_number(
                env, "WEATHER_REQUEST_SPACING_S", DEFAULT_WEATHER_SPACING_S, float,
                minimum=0.0,
            ),
            timeout_s=_number(
                env, "WEATHER_TIMEOUT_S", DEFAULT_WEATHER_TIMEOUT_S, float, minimum=1.0
            ),
        )


@dataclass(frozen=True)
class WeeklySettings:
    """The weekly summary's schedule, on top of the briefing's delivery settings.

    The phone, the token and the model are the briefing's: one Ollama, one HA, one
    place a secret lives. Only the timing and the dashboard link are new.
    """

    send_at: time
    last_attempt: time
    window_end: time
    every_min: int
    dashboard_url: str
    delivery: BriefingSettings

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        delivery: BriefingSettings | None = None,
    ) -> "WeeklySettings":
        env = os.environ if environ is None else environ
        return cls(
            send_at=_clock_setting(env, "WEEKLY_SEND_AT", DEFAULT_WEEKLY_SEND_AT),
            last_attempt=_clock_setting(
                env, "WEEKLY_LAST_ATTEMPT", DEFAULT_WEEKLY_LAST_ATTEMPT
            ),
            window_end=_clock_setting(env, "WEEKLY_WINDOW_END", DEFAULT_WEEKLY_WINDOW_END),
            every_min=_number(
                env, "WEEKLY_CHECK_EVERY_MIN", DEFAULT_WEEKLY_CHECK_EVERY_MIN, int,
                minimum=1, maximum=180,
            ),
            dashboard_url=(
                env.get("WEEKLY_DASHBOARD_URL") or DEFAULT_WEEKLY_DASHBOARD_URL
            ).strip(),
            delivery=delivery if delivery is not None else BriefingSettings.from_env(env),
        )

    @property
    def can_send(self) -> bool:
        return self.delivery.can_send

    @property
    def llm_enabled(self) -> bool:
        return self.delivery.llm_enabled
