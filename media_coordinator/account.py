"""The account's settings and places (phase 5): shared settings, playlist places, server addresses.

- **Shared settings** (`settings`): any JSON value under any key, for the apps to share. The apps
  define the keys (the library's `SharedSettings`); the coordinator only keeps them, newest change
  per key winning by the time the device made it, so two devices changing different settings while
  one was offline both keep theirs. A key set to `null` is taken away, and its time is kept, so an
  older change sent later doesn't bring it back.
- **Playlist places** (`playlist_sessions`): the TubeArchivist playlists being watched through and
  the video each is at, as the library's `TaPlaylistSession`, with its rules (`merge` in
  `TaPlaylistSessionSync`): the newest note of each playlist wins, finished ones are dropped after
  30 days, 20 at most. Until both apps use the coordinator's list, it keeps Jellyfin's copy (the
  user's display preferences `tubedroid`, client `tubedroid`, `CustomPrefs.playlistSessions`) in
  step, as the apps did between themselves: read every 10 minutes and merged in, and written back
  when Jellyfin's is behind.
- **Server addresses** (`server_addresses`): where the apps reach TubeArchivist, the archiver and
  Jellyfin, for a new device to fill in. Never a token (the user's answer to the plan's question 8).
"""

from __future__ import annotations

import ipaddress
import json
import logging
import threading
import time
from urllib.parse import urlsplit

from .events import Events, iso
from .jellyfin import Jellyfin, JellyfinError
from .progress import parse_time

log = logging.getLogger("media_coordinator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS shared_settings (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated REAL NOT NULL,
    device TEXT
);
CREATE TABLE IF NOT EXISTS playlist_sessions (
    playlist_id TEXT PRIMARY KEY,
    note TEXT NOT NULL,
    updated_ms INTEGER NOT NULL
);
"""

SETTINGS_MAX_BYTES = 64 * 1024
SETTING_KEY_MAX = 128
SESSIONS_MAX = 20                          # TaPlaylistSessionSync.MAX_SESSIONS
SESSION_DONE_KEPT_MS = 30 * 24 * 3600 * 1000   # TaPlaylistSessionSync.DONE_KEPT_MS
PREFS_ID = "tubedroid"                     # TaPlaylistSessionSync.PREFERENCES_ID
PREFS_CLIENT = "tubedroid"                 # TaPlaylistSessionSync.CLIENT
PREFS_KEY = "playlistSessions"             # TaPlaylistSessionSync.KEY
BRIDGE_EVERY = 600.0
BRIDGE_AFTER_PUT = 5.0
SERVERS = ("tubearchivist", "archiver", "jellyfin")


class AccountError(ValueError):
    """A request the coordinator won't keep, with words for the app."""


def _ms_now() -> int:
    return int(time.time() * 1000)


def clean_session(note) -> dict:
    """A playlist note as the library's `TaPlaylistSession`, or AccountError."""
    if not isinstance(note, dict):
        raise AccountError("a playlist place is an object")
    out = {}
    for field in ("playlistId", "playlistName", "videoId"):
        value = note.get(field)
        if not isinstance(value, str) or not value or len(value) > 512:
            raise AccountError(f"{field} should be text")
        out[field] = value
    updated = note.get("updatedAt")
    if isinstance(updated, bool) or not isinstance(updated, (int, float)) or updated <= 0:
        raise AccountError("updatedAt should be a time in milliseconds")
    out["updatedAt"] = int(min(updated, _ms_now()))   # a time later than now counts as now
    done = note.get("done", False)
    if not isinstance(done, bool):
        raise AccountError("done should be true or false")
    out["done"] = done
    return out


def encode_sessions(sessions: list[dict]) -> str:
    """As kotlinx-serialization writes the library's list: `done` left out while false."""
    return json.dumps([{k: v for k, v in s.items() if k != "done" or v} for s in sessions],
                      separators=(",", ":"), ensure_ascii=False)


def decode_sessions(text) -> list[dict]:
    """The library's `decode`: unreadable text, or a note that isn't one, gives nothing."""
    if not isinstance(text, str) or not text.strip():
        return []
    try:
        data = json.loads(text)
    except ValueError:
        return []
    out = []
    for note in data if isinstance(data, list) else []:
        try:
            out.append(clean_session(note))
        except AccountError:
            continue
    return out


def merge_sessions(*lists: list[dict], now_ms: int | None = None) -> list[dict]:
    """The library's `merge`: the newest note of each playlist, finished ones kept 30 days, newest
    first, 20 at most. Of two notes with the same time, the first given is kept."""
    now_ms = _ms_now() if now_ms is None else now_ms
    newest: dict[str, dict] = {}
    for notes in lists:
        for note in notes:
            held = newest.get(note["playlistId"])
            if held is None or note["updatedAt"] > held["updatedAt"]:
                newest[note["playlistId"]] = note
    kept = [n for n in newest.values() if not n["done"] or now_ms - n["updatedAt"] < SESSION_DONE_KEPT_MS]
    kept.sort(key=lambda n: n["updatedAt"], reverse=True)
    return kept[:SESSIONS_MAX]


def public_address(url: str | None) -> str | None:
    """An address a device can use: one with a dotted name or an IP address that isn't loopback.
    A bare name such as a Docker service's is left out, as is anything that isn't http(s)."""
    if not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not host:
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return url.rstrip("/") if "." in host and host != "localhost" else None
    return None if address.is_loopback or address.is_unspecified else url.rstrip("/")


class Account(threading.Thread):
    """Keeps the three, and the bridge to Jellyfin's copy of the playlist places."""

    def __init__(self, db, events: Events, connections, cfg, stopping: threading.Event, clock=time.time):
        super().__init__(name="account", daemon=True)
        self.db = db
        self.events = events
        self.connections = connections
        self.cfg = cfg
        self.stopping = stopping
        self.clock = clock
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.bridge_state = {"error": None, "read": None, "wrote": None}
        db.connect().executescript(SCHEMA)

    # -- shared settings -------------------------------------------------------------------

    def settings(self) -> dict:
        rows = self.db.all("SELECT key, value, updated FROM shared_settings ORDER BY key")
        return {"settings": {r["key"]: json.loads(r["value"]) for r in rows if r["value"] is not None},
                "updated": {r["key"]: iso(r["updated"]) for r in rows}}

    def patch_settings(self, body, device: str | None) -> dict:
        if not isinstance(body, dict) or not isinstance(body.get("settings"), dict):
            raise AccountError("send {\"settings\": {\"key\": value, ...}}")
        changes = body["settings"]
        times = body.get("updated") if isinstance(body.get("updated"), dict) else {}
        now = self.clock()
        default = None
        if body.get("updated_at") is not None:
            default = parse_time(body.get("updated_at"))
            if default is None:
                raise AccountError("updated_at should be a time with a UTC offset")
        when: dict[str, float] = {}
        for key in changes:
            if not isinstance(key, str) or not key or len(key) > SETTING_KEY_MAX:
                raise AccountError(f"a setting's key is text of 1 to {SETTING_KEY_MAX} characters")
            stamp = times.get(key)
            if stamp is not None:
                at = parse_time(stamp) if isinstance(stamp, str) else None
                if at is None:
                    raise AccountError(f"the time for {key} should be a time with a UTC offset")
            else:
                at = default if default is not None else now
            when[key] = min(at, now)
        applied, kept = [], []
        with self.lock:
            held = {r["key"]: r for r in self.db.all("SELECT * FROM shared_settings")}
            after = {k: r["value"] for k, r in held.items() if r["value"] is not None}
            for key, value in changes.items():
                row = held.get(key)
                if row is not None and row["updated"] >= when[key]:
                    kept.append(key)
                    continue
                applied.append(key)
                if value is None:
                    after.pop(key, None)
                else:
                    after[key] = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
            size = sum(len(k) + len(v.encode()) for k, v in after.items())
            if size > SETTINGS_MAX_BYTES:
                raise AccountError(f"the shared settings would be {size:,} bytes; at most {SETTINGS_MAX_BYTES:,}")
            for key in applied:
                value = changes[key]
                self.db.execute(
                    "INSERT INTO shared_settings(key, value, updated, device) VALUES(?, ?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated, "
                    "device=excluded.device",
                    (key, None if value is None else json.dumps(value, separators=(",", ":"), ensure_ascii=False),
                     when[key], device))
        if applied:
            self.events.add("settings_changed", {"keys": applied, "settings": {k: changes[k] for k in applied},
                                                 "device": device})
        return {**self.settings(), "applied": applied, "kept": kept}

    # -- playlist places -------------------------------------------------------------------

    def sessions(self) -> list[dict]:
        held = [json.loads(r["note"]) for r in self.db.all("SELECT note FROM playlist_sessions")]
        return merge_sessions(held)

    def put_session(self, playlist_id: str, note, device: str | None) -> dict:
        note = clean_session(note)
        if note["playlistId"] != playlist_id:
            raise AccountError("playlistId should be the playlist in the address")
        changed = self.take_sessions([note], device)
        if changed:
            self.wake_bridge(BRIDGE_AFTER_PUT)
        return {"sessions": self.sessions(), "kept": not changed}

    def take_sessions(self, notes: list[dict], device: str | None) -> list[dict]:
        """Merge notes in by the library's rules; tell and return those that changed what's kept."""
        with self.lock:
            before = {n["playlistId"]: n for n in self.sessions()}
            after = merge_sessions(list(before.values()), notes)
            conn = self.db.connect()
            conn.execute("BEGIN")
            try:
                conn.execute("DELETE FROM playlist_sessions")
                for note in after:
                    conn.execute("INSERT INTO playlist_sessions(playlist_id, note, updated_ms) VALUES(?, ?, ?)",
                                 (note["playlistId"], json.dumps(note, ensure_ascii=False), note["updatedAt"]))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        changed = [n for n in after if before.get(n["playlistId"]) != n]
        for note in changed:
            self.events.add("playlist_session_changed", {"session": note, "device": device})
        return changed

    def move_session(self, old_id: str, new_id: str, name: str | None, device: str | None) -> None:
        """(0.24.0) A playlist made again under a new ID (a rename): its place goes with it. The old
        note is marked done rather than deleted, so a device or Jellyfin's copy still holding it
        drops it rather than bringing it back."""
        held = next((n for n in self.sessions() if n["playlistId"] == old_id), None)
        if held is None or held.get("done"):
            return
        now = _ms_now()
        moved = dict(held, playlistId=new_id, updatedAt=now)
        if name:
            moved["playlistName"] = name
        self.take_sessions([dict(held, done=True, updatedAt=now), moved], device)
        self.wake_bridge(BRIDGE_AFTER_PUT)

    # -- Jellyfin's copy -------------------------------------------------------------------

    def bridge_on(self) -> bool:
        return (self.db.get_meta("playlist_bridge") or "on") == "on"

    def set_bridge(self, on: bool) -> None:
        self.db.set_meta("playlist_bridge", "on" if on else "off")
        if on:
            self.wake_bridge(0)

    def wake_bridge(self, delay: float = 0.0) -> None:
        self.bridge_due = min(getattr(self, "bridge_due", float("inf")), time.monotonic() + delay)
        self.wake.set()

    def jellyfin(self) -> Jellyfin | None:
        config = self.connections.jellyfin()
        if not config:
            return None
        return Jellyfin(config["url"], config["token"], config["device_id"], config["user_id"])

    def sync_jellyfin(self, write: bool = True) -> int:
        """Read Jellyfin's copy, merge it in; write the merged list back when Jellyfin's is behind.
        Returns how many notes Jellyfin's copy changed here."""
        client = self.jellyfin()
        if client is None:
            return 0
        try:
            prefs = client.display_preferences(PREFS_ID, PREFS_CLIENT)
            custom = prefs.get("CustomPrefs") if isinstance(prefs.get("CustomPrefs"), dict) else {}
            theirs = decode_sessions(custom.get(PREFS_KEY))
            changed = self.take_sessions(theirs, "Jellyfin")
            self.db.set_meta("playlist_imported", str(self.clock()))
            self.bridge_state["read"] = self.clock()
            ours = self.sessions()
            if write and merge_sessions(theirs) != ours:
                prefs["CustomPrefs"] = {**custom, PREFS_KEY: encode_sessions(ours)}
                client.set_display_preferences(PREFS_ID, PREFS_CLIENT, prefs)
                self.bridge_state["wrote"] = self.clock()
            self.bridge_state["error"] = None
            return len(changed)
        except JellyfinError as err:
            self.bridge_state["error"] = str(err)
            log.info("Account: Jellyfin's playlist places: %s", err)
            return 0

    # -- server addresses ------------------------------------------------------------------

    def set_server_address(self, server: str, url: str | None) -> None:
        key = f"server_address_{server}"
        if url:
            self.db.set_meta(key, url.rstrip("/"))
        else:
            self.db.execute("DELETE FROM meta WHERE key=?", (key,))

    def server_address(self, server: str) -> tuple[str | None, str]:
        """The address for apps, and where it came from: `set` (Settings), `from_setup`, or `none`."""
        held = self.db.get_meta(f"server_address_{server}")
        if held:
            return held, "set"
        if server == "tubearchivist":
            guess = public_address(getattr(self.cfg, "ta_public_url", None))
        elif server == "archiver":
            guess = public_address(self.connections.archiver_url())
        else:
            guess = public_address(self.connections.jellyfin_url())
        return (guess, "from_setup") if guess else (None, "none")

    def servers(self) -> dict:
        out = {}
        for server in SERVERS:
            url, _ = self.server_address(server)
            out[server] = {"url": url} if url else None
        return out

    # -- the thread ------------------------------------------------------------------------

    def run(self) -> None:
        self.bridge_due = 0.0
        while not self.stopping.is_set():
            if time.monotonic() >= self.bridge_due:
                self.bridge_due = time.monotonic() + BRIDGE_EVERY
                first = self.db.get_meta("playlist_imported") is None
                if self.bridge_on() or first:
                    try:
                        self.sync_jellyfin(write=self.bridge_on())
                    except Exception:  # noqa: BLE001 - keep the thread going
                        log.exception("Account: Jellyfin's playlist places went wrong")
            self.wake.wait(max(0.2, min(self.bridge_due - time.monotonic(), 60)))
            self.wake.clear()
