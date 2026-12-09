"""Environment-only settings. Credentials have no defaults and fail closed."""
from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

REQUIRED = ("SNOW_INSTANCE_URL", "SNOW_USERNAME", "SNOW_PASSWORD")


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    snow_instance_url: str
    snow_username: str
    snow_password: str
    db_path: Path = Path("data/bridge.db")
    audit_path: Path = Path("data/audit.jsonl")
    poll_interval_seconds: float = 30.0
    sync_lookback_days: int = 7
    page_size: int = 50

    def __repr__(self) -> str:
        return (
            f"Settings(snow_instance_url={self.snow_instance_url!r}, "
            f"snow_username={self.snow_username!r}, snow_password='***', "
            f"db_path={self.db_path!r}, audit_path={self.audit_path!r}, "
            f"poll_interval_seconds={self.poll_interval_seconds!r}, "
            f"sync_lookback_days={self.sync_lookback_days!r}, page_size={self.page_size!r})"
        )


def _parse(env: Mapping[str, str], name: str, cast, default):
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        return cast(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} is invalid: {raw!r}") from exc


def _bounded(name: str, value, low, high, what: str):
    if isinstance(value, float) and not math.isfinite(value):
        raise ConfigError(f"{name} must be {what}, got {value!r}")
    if not low <= value <= high:
        raise ConfigError(f"{name} must be {what}, got {value!r}")
    return value


def load_settings(env: Mapping[str, str] = os.environ) -> Settings:
    missing = [name for name in REQUIRED if not (env.get(name) or "").strip()]
    if missing:
        raise ConfigError("Missing required environment variables: " + ", ".join(missing))
    d = Settings("", "", "")
    poll = _parse(env, "BRIDGE_POLL_INTERVAL_SECONDS", float, d.poll_interval_seconds)
    lookback = _parse(env, "BRIDGE_SYNC_LOOKBACK_DAYS", int, d.sync_lookback_days)
    page_size = _parse(env, "BRIDGE_PAGE_SIZE", int, d.page_size)
    return Settings(
        snow_instance_url=env["SNOW_INSTANCE_URL"].strip().rstrip("/"),
        snow_username=env["SNOW_USERNAME"].strip(),
        snow_password=env["SNOW_PASSWORD"].strip(),
        db_path=_parse(env, "BRIDGE_DB_PATH", Path, d.db_path),
        audit_path=_parse(env, "BRIDGE_AUDIT_PATH", Path, d.audit_path),
        poll_interval_seconds=_bounded("BRIDGE_POLL_INTERVAL_SECONDS", poll, 1.0, math.inf,
                                       "a finite number >= 1"),
        sync_lookback_days=_bounded("BRIDGE_SYNC_LOOKBACK_DAYS", lookback, 0, 365,
                                    "an integer from 0 to 365"),
        page_size=_bounded("BRIDGE_PAGE_SIZE", page_size, 1, 1000, "an integer from 1 to 1000"),
    )
