"""Settings, read from the environment once at start."""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse


class ConfigError(ValueError):
    """A setting is missing or can't be used."""


def _env(name: str, default: str | None = None) -> str | None:
    """A variable's value, or the contents of the file named by NAME_FILE (Docker secrets)."""
    value = os.environ.get(name)
    if value is not None and value.strip() != "":
        return value.strip()
    path = os.environ.get(name + "_FILE")
    if path:
        try:
            with open(path, encoding="utf-8") as handle:
                return handle.read().strip() or default
        except OSError as err:
            raise ConfigError(f"{name}_FILE can't be read: {err}") from err
    return default


def _bool(name: str, default: bool) -> bool:
    value = _env(name)
    if value is None:
        return default
    lowered = value.lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} should be true or false, not {value!r}")


def _number(name: str, default: float, low: float, high: float) -> float:
    value = _env(name)
    if value is None:
        return default
    try:
        number = float(value)
    except ValueError as err:
        raise ConfigError(f"{name} should be a number, not {value!r}") from err
    if not low <= number <= high:
        raise ConfigError(f"{name} should be between {low:g} and {high:g}, not {number:g}")
    return number


def _url(name: str, value: str | None) -> str | None:
    if value is None:
        return None
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError(f"{name} should be an http:// or https:// address, not {value!r}")
    return value.rstrip("/")


ROLES = ("coordinator", "feeds")


@dataclass(frozen=True)
class Config:
    ta_url: str | None
    ta_token: str | None  # optional: usually set on the web app's Settings page
    ta_public_url: str | None
    poll_minutes: float
    sync_minutes: float
    autostart: str  # "true", "false" or "ta" (follow TubeArchivist's own setting)
    follow_ta_types: bool
    max_age_days: float
    give_up_hours: float
    youtube_api_key: str | None
    api_daily_limit: int
    web_host: str
    web_port: int
    web_password: str | None
    data_dir: str
    feed_base: str
    api_base: str
    request_gap: float
    reset_password: bool = False
    role: str = "coordinator"
    coordinator_url: str | None = None   # the feed reader's way to the coordinator
    feeds_token: str | None = None       # the feed reader's token, when not paired on the Devices page
    backup_hour: int = 4                 # local hour of the nightly copy of the database
    backup_keep: int = 7                 # nightly copies kept

    @property
    def poll_seconds(self) -> float:
        return self.poll_minutes * 60

    @property
    def sync_seconds(self) -> float:
        return self.sync_minutes * 60


def load() -> Config:
    role = (_env("ROLE", "coordinator") or "coordinator").lower()
    if role == "feedwatch":
        role = "feeds"
    if role not in ROLES:
        raise ConfigError(f"ROLE should be coordinator or feeds, not {role!r}")
    ta_url = _url("TA_URL", _env("TA_URL"))
    coordinator_url = _url("COORDINATOR_URL", _env("COORDINATOR_URL"))
    # TA_URL may also come from the Settings page since 0.14.0; the coordinator checks it once it has
    # read what's saved (server_settings).
    if role == "feeds" and not coordinator_url:
        raise ConfigError("COORDINATOR_URL is required for ROLE=feeds, such as http://media-coordinator:8095")

    autostart = (_env("AUTOSTART", "true") or "true").lower()
    if autostart in ("1", "yes", "on"):
        autostart = "true"
    if autostart in ("0", "no", "off"):
        autostart = "false"
    if autostart not in ("true", "false", "ta"):
        raise ConfigError(f"AUTOSTART should be true, false or ta, not {autostart!r}")

    return Config(
        ta_url=ta_url,
        ta_token=_env("TA_TOKEN"),
        ta_public_url=_url("TA_PUBLIC_URL", _env("TA_PUBLIC_URL")),
        poll_minutes=_number("POLL_MINUTES", 5, 1, 1440),
        sync_minutes=_number("SYNC_MINUTES", 15, 1, 1440),
        autostart=autostart,
        follow_ta_types=_bool("FOLLOW_TA_TYPES", True),
        max_age_days=_number("MAX_AGE_DAYS", 7, 0.1, 3650),
        give_up_hours=_number("GIVE_UP_HOURS", 48, 1, 24 * 60),
        youtube_api_key=_env("YOUTUBE_API_KEY"),
        api_daily_limit=int(_number("YOUTUBE_API_DAILY_LIMIT", 9000, 0, 1_000_000)),
        web_host=_env("WEB_HOST", "0.0.0.0") or "0.0.0.0",
        web_port=int(_number("WEB_PORT", 8095, 1, 65535)),
        web_password=_env("WEB_PASSWORD"),
        data_dir=_env("DATA_DIR", "/data") or "/data",
        feed_base=_url("YOUTUBE_FEED_BASE", _env("YOUTUBE_FEED_BASE", "https://www.youtube.com")),
        api_base=_url("YOUTUBE_API_BASE", _env("YOUTUBE_API_BASE", "https://www.googleapis.com")),
        request_gap=_number("REQUEST_GAP_SECONDS", 1.0, 0, 60),
        reset_password=_bool("RESET_PASSWORD", False),
        role=role,
        coordinator_url=coordinator_url,
        feeds_token=_env("FEEDS_TOKEN"),
        backup_hour=int(_number("BACKUP_HOUR", 4, 0, 23)),
        backup_keep=int(_number("BACKUP_KEEP", 7, 0, 365)),
    )
