"""Environment-only settings. Credentials have no defaults and fail closed."""
from __future__ import annotations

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


def load_settings(env: Mapping[str, str] = os.environ) -> Settings:
    missing = [name for name in REQUIRED if not env.get(name)]
    if missing:
        raise ConfigError("Missing required environment variables: " + ", ".join(missing))
    d = Settings("", "", "")
    return Settings(
        snow_instance_url=env["SNOW_INSTANCE_URL"].rstrip("/"),
        snow_username=env["SNOW_USERNAME"],
        snow_password=env["SNOW_PASSWORD"],
        db_path=_parse(env, "BRIDGE_DB_PATH", Path, d.db_path),
        audit_path=_parse(env, "BRIDGE_AUDIT_PATH", Path, d.audit_path),
        poll_interval_seconds=_parse(env, "BRIDGE_POLL_INTERVAL_SECONDS", float, d.poll_interval_seconds),
        sync_lookback_days=_parse(env, "BRIDGE_SYNC_LOOKBACK_DAYS", int, d.sync_lookback_days),
        page_size=_parse(env, "BRIDGE_PAGE_SIZE", int, d.page_size),
    )
