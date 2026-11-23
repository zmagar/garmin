"""Runtime configuration for the collector, read from the environment.

Every value has a documented default; only ``GARMIN_PERSONAL_API_KEY`` is
required. Errors never echo secret values.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Mapping

__all__ = ["ConfigError", "DEFAULT_TOKEN_CACHE_FILE", "Settings"]

DEFAULT_TOKEN_CACHE_FILE = "/data/token.json"
DEFAULT_RAW_DIR = "raw"
DEFAULT_SPACING_S = 2.0
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_TIMEOUT_S = 30.0
DEFAULT_PAGE_LIMIT = 20
DEFAULT_REFRESH_DAYS = 2


class ConfigError(RuntimeError):
    """A required setting is missing or a value is out of range."""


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

        raw_dir = Path(env.get("RAW_DIR") or DEFAULT_RAW_DIR).expanduser()
        if not raw_dir.is_absolute():
            raw_dir = raw_dir.resolve()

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
        )
