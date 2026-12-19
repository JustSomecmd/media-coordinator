"""The compose file's settings, edited on the Settings page (0.14.0, asked for by the user).

Each setting below can be set in the compose file, as before, or on the Settings page. Which one
counts, at each start:

- **The compose file's value, when it's new:** the first start with this version, or a value
  changed in the compose file since the last start, is taken and saved, so the compose file
  still works as it did.
- **Else the saved value:** what the Settings page saved, or what the compose file gave before.
  A compose value left as it was doesn't undo a change made on the page.
- **Else the default.**

The rest stay in the compose file, as they belong to the container or are secrets: `ROLE`,
`DATA_DIR`, `WEB_HOST`, `WEB_PORT`, `PUID`, `PGID`, `TZ`, `WEB_PASSWORD`, `TA_TOKEN` (set on the
page already), `RESET_PASSWORD`, and the feed reader's own (`COORDINATOR_URL`, `FEEDS_TOKEN`,
`YOUTUBE_API_KEY`, `REQUEST_GAP_SECONDS`).
"""

from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass
from urllib.parse import urlparse

from .config import Config


@dataclass(frozen=True)
class Spec:
    field: str
    env: str
    label: str
    kind: str                 # url, number, whole, bool or choice
    default: object
    low: float = 0
    high: float = 0
    choices: tuple = ()
    live: bool = True         # applies at once; else at the next start
    hint: str = ""


SPECS = (
    Spec("ta_url", "TA_URL", "TubeArchivist's address, as the coordinator reaches it", "url", None, live=False,
         hint="Such as http://tubearchivist:8000. Its host name has to be in TubeArchivist's TA_HOST, "
              "unless it's localhost or tubearchivist."),
    Spec("ta_public_url", "TA_PUBLIC_URL", "TubeArchivist's address in your browser", "url", None, live=False,
         hint="For links on these pages and in notifications. Empty: no links."),
    Spec("poll_minutes", "POLL_MINUTES", "Minutes between two reads of each feed", "number", 5.0, 1, 1440),
    Spec("sync_minutes", "SYNC_MINUTES", "Minutes between reads of TubeArchivist's channels and settings",
         "number", 15.0, 1, 1440),
    Spec("autostart", "AUTOSTART", "New uploads", "choice", "true",
         choices=(("true", "Download at once"), ("false", "Only add to the queue"),
                  ("ta", "As TubeArchivist's \"auto start\" setting says"))),
    Spec("follow_ta_types", "FOLLOW_TA_TYPES", "Watch only the kinds of upload TubeArchivist's subscriptions take",
         "bool", True),
    Spec("max_age_days", "MAX_AGE_DAYS", "Leave alone uploads published more than this many days ago", "number",
         7.0, 0.1, 3650),
    Spec("give_up_hours", "GIVE_UP_HOURS", "Stop trying an upload TubeArchivist won't add after this many hours",
         "number", 48.0, 1, 1440),
    Spec("api_daily_limit", "YOUTUBE_API_DAILY_LIMIT", "Data API calls the feed reader may make a day", "whole",
         9000, 0, 1_000_000, hint="Only used when the feed reader has a YouTube API key."),
    Spec("backup_hour", "BACKUP_HOUR", "Hour of the nightly copy of the database (0 to 23)", "whole", 4, 0, 23,
         live=False),
    Spec("backup_keep", "BACKUP_KEEP", "Nightly copies kept (0 turns them off)", "whole", 7, 0, 365, live=False),
)
BY_FIELD = {spec.field: spec for spec in SPECS}


def _env_text(name: str, environ) -> str | None:
    value = environ.get(name)
    return value.strip() if value is not None and value.strip() != "" else None


def parse(spec: Spec, text: str | None):
    """A value from text (the page's or what's saved), or ValueError with words for the page."""
    text = (text or "").strip()
    if spec.kind == "url":
        if not text:
            if spec.field == "ta_url":
                raise ValueError(f"{spec.label}: needed")
            return None
        parsed = urlparse(text)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"{spec.label}: an http:// or https:// address")
        return text.rstrip("/")
    if spec.kind == "bool":
        if text.lower() in ("1", "true", "yes", "on"):
            return True
        if text.lower() in ("", "0", "false", "no", "off"):
            return False
        raise ValueError(f"{spec.label}: on or off")
    if spec.kind == "choice":
        if text in (value for value, _ in spec.choices):
            return text
        raise ValueError(f"{spec.label}: one of the choices")
    try:
        number = float(text)
    except ValueError:
        raise ValueError(f"{spec.label}: a number") from None
    if spec.kind == "whole" and number != int(number):
        raise ValueError(f"{spec.label}: a whole number")
    if not spec.low <= number <= spec.high:
        raise ValueError(f"{spec.label}: from {spec.low:g} to {spec.high:g}")
    return int(number) if spec.kind == "whole" else number


def as_text(spec: Spec, value) -> str:
    if value is None:
        return ""
    if spec.kind == "bool":
        return "true" if value else "false"
    if spec.kind == "number":
        return f"{float(value):g}"
    return str(value)


class ServerSettings:
    def __init__(self, db, environ=None):
        self.db = db
        self.environ = os.environ if environ is None else environ
        self.sources: dict[str, str] = {}
        self.pending: set[str] = set()     # saved here, waiting for a start to apply
        self.holders: list = []            # objects with a `cfg` to change at once (the watcher, the page)

    def resolve(self, cfg: Config) -> Config:
        """At start: the compose file's new values saved, then every setting from what's saved."""
        values = {}
        for spec in SPECS:
            env = _env_text(spec.env, self.environ)
            seen = self.db.get_meta(f"setting_env.{spec.field}")
            saved = self.db.get_meta(f"setting.{spec.field}")
            if env is not None and env != seen:
                value = getattr(cfg, spec.field)            # config.load() has read and checked it
                self.db.set_meta(f"setting.{spec.field}", as_text(spec, value))
                self.db.set_meta(f"setting_env.{spec.field}", env)
                self.sources[spec.field] = "compose"
            elif saved is not None:
                try:
                    value = parse(spec, saved)
                    self.sources[spec.field] = "compose" if env is not None and saved == as_text(
                        spec, getattr(cfg, spec.field)) else "saved"
                except ValueError:
                    value = getattr(cfg, spec.field)
                    self.sources[spec.field] = "default"
            else:
                value = getattr(cfg, spec.field) if env is not None else spec.default
                self.sources[spec.field] = "default"
            values[spec.field] = value
        return dataclasses.replace(cfg, **values)

    def current(self, cfg: Config) -> dict:
        """Each setting's value as the page shows it: saved, else what this start runs with."""
        out = {}
        for spec in SPECS:
            saved = self.db.get_meta(f"setting.{spec.field}")
            out[spec.field] = saved if saved is not None else as_text(spec, getattr(cfg, spec.field))
        return out

    def save(self, cfg: Config, form: dict) -> tuple[Config, list[str], list[str]]:
        """The page's form: checked whole, then saved. Returns the config to run with now, the
        settings changed at once, and those that wait for a start. ValueError when any is wrong."""
        values, errors = {}, []
        for spec in SPECS:
            text = form.get(spec.field)
            if spec.kind == "bool":
                text = "true" if form.get(spec.field) else "false"
            elif text is None:
                continue
            try:
                values[spec.field] = parse(spec, text)
            except ValueError as err:
                errors.append(str(err))
        if errors:
            raise ValueError("; ".join(errors))
        now_live, waiting = [], []
        live = {}
        for field, value in values.items():
            spec = BY_FIELD[field]
            if as_text(spec, value) == self.current(cfg)[field]:
                continue
            self.db.set_meta(f"setting.{field}", as_text(spec, value))
            self.sources[field] = "saved"
            if spec.live:
                live[field] = value
                now_live.append(spec.label)
            else:
                self.pending.add(field)
                waiting.append(spec.label)
        cfg = dataclasses.replace(cfg, **live) if live else cfg
        for holder in self.holders:
            holder.cfg = dataclasses.replace(holder.cfg, **live) if live else holder.cfg
        return cfg, now_live, waiting
