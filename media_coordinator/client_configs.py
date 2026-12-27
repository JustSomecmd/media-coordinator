"""Each app's own configuration, kept as plain files (0.28.0, the Tubedroid chat's request of
2026-12-27), so whatever backs up the data folder has them too.

    client-configs/<device>-<device id>/<app>-<date and time>.json

An app sends its whole configuration as one JSON object; the coordinator doesn't know what's in it.
A file is written whole under another name, then renamed, and never changed after that. The folder is
the list: there's no table of the files, so putting the data folder back brings them all back. Only
when an app last sent the same again is in the database, as the file says nothing of that.

No token or password may be in one, as the files go wherever the user's backups go: a configuration
that seems to hold one is refused whole.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import unicodedata
from datetime import datetime

from .events import iso

log = logging.getLogger("media_coordinator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS client_config_checks (
    id TEXT PRIMARY KEY,
    checked REAL NOT NULL          -- when the app last sent the same configuration
);
"""

FOLDER = "client-configs"
SIZE_MAX = 1024 * 1024
APP = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
DEVICE_FOLDER = re.compile(r"[a-z0-9-]{1,60}-([0-9]{1,12})")
FILE = re.compile(r"([a-z0-9][a-z0-9-]{0,31})-([0-9]{8}T[0-9]{6}Z)\.json")
SECRET_KEY = re.compile(r"token|password|passwd|secret|apikey")
# A password in an address, or one of the coordinator's own tokens.
SECRET_TEXT = re.compile(r"[a-z][a-z0-9+.-]*://[^/\s:@]*:[^/\s@]+@|\bmc_[A-Za-z0-9_-]{43}", re.I)


class ConfigError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def bad(message: str) -> ConfigError:
    return ConfigError(400, "bad_request", message)


def folder_name(device: str, device_id: int) -> str:
    """A device's folder: its name with only letters, figures and "-", and its number."""
    text = unicodedata.normalize("NFKD", device).encode("ascii", "ignore").decode().lower()
    return f"{re.sub(r'[^a-z0-9]+', '-', text).strip('-')[:40].strip('-') or 'device'}-{int(device_id)}"


def find_secret(config: dict) -> str | None:
    """Where the configuration has a text that seems a token or a password, or None. Never the text."""
    stack = [("", config, False)]
    while stack:
        where, value, secret = stack.pop()
        if isinstance(value, dict):
            for key, held in value.items():
                named = bool(SECRET_KEY.search(re.sub(r"[^a-z0-9]", "", key.lower())))
                stack.append((f"{where}.{key}" if where else key, held, secret or named))
        elif isinstance(value, list):
            stack.extend((where, held, secret) for held in value)
        elif isinstance(value, str) and value and (secret or SECRET_TEXT.search(value)):
            return where
    return None


def same_text(config) -> str:
    return json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


class ClientConfigs:
    def __init__(self, cfg, db, clock=time.time):
        self.cfg = cfg                    # its `client_config_keep`, which the Settings page changes
        self.db = db
        self.clock = clock
        self.folder = os.path.join(cfg.data_dir, FOLDER)
        self.lock = threading.Lock()
        self.heads: dict[str, tuple] = {}  # path -> (its mtime and size, what the list says of it)
        db.connect().executescript(SCHEMA)

    # -- the files -----------------------------------------------------------------------------

    def _files(self, folder: str | None = None) -> list[tuple[str, str, str, str]]:
        """(folder, app, date and time, path) of every file there, newest first. Only what's named as
        the coordinator names them, and no links."""
        found = []
        try:
            devices = [d for d in os.scandir(self.folder) if d.is_dir(follow_symlinks=False)
                       and DEVICE_FOLDER.fullmatch(d.name) and folder in (None, d.name)]
            for device in devices:
                for entry in os.scandir(device.path):
                    match = FILE.fullmatch(entry.name)
                    if match and entry.is_file(follow_symlinks=False):
                        found.append((device.name, match.group(1), match.group(2), entry.path))
        except FileNotFoundError:
            pass
        except OSError as err:
            log.warning("The apps' configurations can't be read: %s", err)
        return sorted(found, key=lambda f: (f[2], f[0], f[1]), reverse=True)

    @staticmethod
    def _load(path: str) -> dict | None:
        try:
            with open(path, encoding="utf-8") as handle:
                held = json.load(handle)
        except (OSError, ValueError, RecursionError):
            return None
        return held if isinstance(held, dict) and isinstance(held.get("config"), dict) else None

    def _head(self, folder: str, app: str, stamp: str, path: str) -> dict | None:
        try:
            stat = os.stat(path)
        except OSError:
            return None
        mark = (stat.st_mtime_ns, stat.st_size)
        held = self.heads.get(path)
        if held is None or held[0] != mark:
            whole = self._load(path)
            head = None if whole is None else {
                "id": f"{folder}_{app}-{stamp}", "device": whole.get("device"), "device_id": whole.get("device_id"),
                "app": app, "app_version": whole.get("app_version"), "format": whole.get("format"),
                "made": whole.get("made"), "saved": whole.get("saved"), "bytes": stat.st_size}
            self.heads[path] = held = (mark, head)
        return held[1]

    # -- for the apps ----------------------------------------------------------------------------

    def save(self, body, device: str, device_id: int) -> dict:
        if not isinstance(body, dict):
            raise bad('Send JSON: {"app", "app_version", "format", "made", "config"}')
        app, version, layout, made, config = (body.get(k) for k in ("app", "app_version", "format", "made", "config"))
        if not isinstance(app, str) or not APP.fullmatch(app):
            raise bad("app should be the app's name in small letters, figures and -, up to 32")
        if version is not None and (not isinstance(version, str) or len(version) > 64):
            raise bad("app_version should be text of up to 64 characters")
        if layout is not None and (isinstance(layout, bool) or not isinstance(layout, int) or abs(layout) > 10 ** 9):
            raise bad("format should be a whole number")
        now = self.clock()
        if made is not None:
            try:
                made = iso(datetime.fromisoformat(made.replace("Z", "+00:00")).timestamp())
            except (ValueError, AttributeError, OverflowError, OSError):
                raise bad("made should be a time, such as 2026-12-27T18:04:10+00:00") from None
        if not isinstance(config, dict):
            raise bad("config should be a JSON object")
        try:
            text = same_text(config)
            size = len(text.encode())
        except (ValueError, RecursionError):              # NaN, half a character, or nested without end
            raise bad("config can't be written as JSON") from None
        if size > SIZE_MAX:
            raise ConfigError(400, "too_large", f"config is {size:,} bytes; at most {SIZE_MAX:,}")
        where = find_secret(config)
        if where is not None:
            raise ConfigError(400, "has_secret", f"config seems to have a token or a password in it, at {where[:200]}")
        folder = folder_name(device, device_id)
        with self.lock:
            files = [f for f in self._files(folder) if f[1] == app]
            for held_folder, _, stamp, path in files:
                held = self._load(path)
                if held is None:
                    continue                              # not readable: go by the one before
                if same_text(held["config"]) == text:
                    found = f"{held_folder}_{app}-{stamp}"
                    self.db.execute("INSERT OR REPLACE INTO client_config_checks(id, checked) VALUES(?, ?)", (found, now))
                    return {"id": found, "saved": False}
                break
            stamp = self._stamp(now, files)
            whole = {"device": device, "device_id": device_id, "app": app, "app_version": version, "format": layout,
                     "made": made or iso(now), "saved": iso(now), "config": config}
            try:
                self._write(folder, f"{app}-{stamp}.json", json.dumps(whole, indent=2, ensure_ascii=False) + "\n")
            except OSError as err:
                log.warning("%s's configuration can't be saved: %s", device, err)
                raise ConfigError(503, "cant_save", "The coordinator can't write to its data folder") from err
            self._trim(folder, app)
        return {"id": f"{folder}_{app}-{stamp}", "saved": True}

    @staticmethod
    def _stamp(now: float, files: list) -> str:
        """The date and time in the file's name: later than every other's, also within the same second."""
        newest = files[0][2] if files else ""
        while True:
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
            if stamp > newest:
                return stamp
            now = max(now + 1, datetime.strptime(newest + "+0000", "%Y%m%dT%H%M%SZ%z").timestamp() + 1)

    def _write(self, folder: str, name: str, text: str) -> None:
        for path in (self.folder, os.path.join(self.folder, folder)):
            os.makedirs(path, mode=0o700, exist_ok=True)
        target = os.path.join(self.folder, folder, name)
        part = target + ".part"
        try:
            handle = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                out.write(text)
                out.flush()
                os.fsync(out.fileno())
            os.replace(part, target)
        except OSError:
            try:
                os.remove(part)
            except OSError:
                pass
            raise

    def _trim(self, folder: str, app: str) -> None:
        for _, _, stamp, path in [f for f in self._files(folder) if f[1] == app][self.cfg.client_config_keep:]:
            self._remove(path, f"{folder}_{app}-{stamp}")

    def _remove(self, path: str, config_id: str) -> None:
        try:
            os.remove(path)
        except OSError as err:
            log.warning("An old configuration can't be deleted: %s", err)
            return
        self.heads.pop(path, None)
        self.db.execute("DELETE FROM client_config_checks WHERE id=?", (config_id,))

    def listed(self, device: str | None = None, device_id: int | None = None) -> list[dict]:
        """Every one kept, newest first, without `config`; `this_device` for the device asking."""
        mine = folder_name(device, device_id) if device_id is not None else None
        checked = {r["id"]: r["checked"] for r in self.db.all("SELECT id, checked FROM client_config_checks")}
        out = []
        for folder, app, stamp, path in self._files():
            head = self._head(folder, app, stamp, path)
            if head is not None:
                when = checked.get(head["id"])
                out.append({**head, "this_device": folder == mine, "checked": iso(when) if when else head["saved"]})
        return out

    def _path(self, config_id: str) -> str | None:
        """The file with this ID, found among those there: an ID never becomes a path."""
        return next((path for folder, app, stamp, path in self._files() if f"{folder}_{app}-{stamp}" == config_id), None)

    def one(self, config_id: str, device: str, device_id: int) -> dict:
        path = self._path(config_id)
        whole = self._load(path) if path else None
        if whole is None:
            raise ConfigError(404, "not_found", "No such configuration")
        return {**whole, "id": config_id, "this_device": config_id.startswith(folder_name(device, device_id) + "_")}

    # -- for the Devices page --------------------------------------------------------------------

    def raw(self, config_id: str) -> tuple[str, bytes] | None:
        """A file as it is, to download: its name and its bytes."""
        path = self._path(config_id)
        try:
            with open(path, "rb") as handle:
                return config_id + ".json", handle.read()
        except (OSError, TypeError):
            return None

    def by_folder(self) -> dict[str, list[dict]]:
        found: dict[str, list[dict]] = {}
        for entry in self.listed():
            found.setdefault(entry["id"].partition("_")[0], []).append(entry)
        return found

    def delete(self, folder: str) -> int:
        """Every configuration in one device's folder."""
        with self.lock:
            files = self._files(folder)
            for name, app, stamp, path in files:
                self._remove(path, f"{name}_{app}-{stamp}")
            if files:
                try:
                    os.rmdir(os.path.dirname(files[0][3]))
                except OSError:
                    pass                                  # something else is in it
        return len(files)
