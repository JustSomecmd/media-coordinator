"""The JRWI archiver: telling it of TubeArchivist downloads, and following its events.

The coordinator uses a token of its own in the archiver (made on the archiver's Settings page,
contract v0.33, feature `coordinator_token`). What it does, each only when the archiver's ping
lists the feature:

- `tubearchivist_seen`: every video the coordinator sees downloaded in TubeArchivist goes to
  `POST /api/tubearchivist/seen` as `{"youtube_ids": [...]}`, so the archiver can hand an episode
  over at once rather than at its next check. Any YouTube ID; the archiver ignores the rest.
- `event_ids` (v0.33): the archiver's events are read with `GET /api/events?after=<id>`, and a
  `files_changed` event has the paths it names rescanned in Jellyfin (`POST /Library/Media/Updated`),
  joined to where Jellyfin sees the archiver's Jellyfin folder (set on the Settings page).

`tubearchivist_seen` and `files_changed` are the archiver's phase 1 parts; until it has them, the
coordinator only notes they're missing. The shapes it expects are written up in
`claude/media-coordinator.md` for the archiver chat.
"""

from __future__ import annotations

import json
import logging
import queue
import socket
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import VERSION, youtube
from .connections import Connections
from .events import Events
from .jellyfin import Jellyfin, JellyfinError, map_path

log = logging.getLogger("media_coordinator")

POLL_EVENTS = 20          # seconds between reads of the archiver's events
PING_EVERY = 900          # seconds between reads of its ping (features, version)
SEEN_BATCH = 100
CHANGE_TYPES = {"created": "Created", "added": "Created", "modified": "Modified", "changed": "Modified",
                "moved": "Modified", "deleted": "Deleted", "removed": "Deleted"}


class ArchiverError(Exception):
    pass


class ArchiverUnauthorized(ArchiverError):
    pass


class Archiver:
    def __init__(self, base_url: str, token: str | None, timeout: float = 20):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, query: dict | None = None, body=None, token: bool = True):
        url = self.base_url + path + (("?" + urlencode(query)) if query else "")
        headers = {"Accept": "application/json", "User-Agent": f"media-coordinator/{VERSION}"}
        if token and self.token:
            headers["Authorization"] = f"Token {self.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, method=method, headers=headers)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                status, raw = response.status, response.read(8 * 1024 * 1024)
        except HTTPError as err:
            status, raw = err.code, err.read(64 * 1024)
        except (URLError, socket.timeout, ConnectionError, OSError) as err:
            raise ArchiverError(f"the archiver can't be reached at {self.base_url}: {getattr(err, 'reason', err)}") from err
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = None
        if status == 401:
            raise ArchiverUnauthorized("the archiver doesn't accept the coordinator's token")
        if status >= 400:
            message = parsed.get("error") if isinstance(parsed, dict) else None
            raise ArchiverError(f"the archiver answered {status} to {path}" + (f": {message}" if message else ""))
        return parsed

    def ping(self) -> dict:
        answer = self._request("GET", "/api/ping", token=False)
        if not isinstance(answer, dict) or answer.get("name") != "jrwi-archiver":
            raise ArchiverError("that address doesn't answer as the JRWI archiver")
        return answer

    def check_token(self) -> dict:
        """The ping, once the token is known to work (the status needs it)."""
        ping = self.ping()
        self._request("GET", "/api/status")
        return ping

    def events_after(self, after: int) -> list[dict]:
        answer = self._request("GET", "/api/events", {"after": str(after)})
        if isinstance(answer, dict):
            answer = answer.get("events") or answer.get("items") or []
        return [event for event in answer or [] if isinstance(event, dict)]

    def seen(self, youtube_ids: list[str]) -> None:
        self._request("POST", "/api/tubearchivist/seen", body={"youtube_ids": youtube_ids})


class ArchiverLink(threading.Thread):
    def __init__(self, connections: Connections, events: Events, stopping: threading.Event, say=None):
        super().__init__(name="archiver", daemon=True)
        self.connections = connections
        self.events = events
        self.db = events.db
        self.stopping = stopping
        self.say = say or (lambda level, text: getattr(log, level, log.info)(text))
        self.seen_queue: queue.Queue[str] = queue.Queue()
        self.wake = threading.Event()
        self.state: dict = {"ok": None, "version": None, "features": [], "error": None, "checked": None}
        self._ping_at: float | None = None
        self._warned: set[str] = set()
        events.listen(self.on_event)

    def on_event(self, event: dict) -> None:
        if event["type"] == "video_downloaded":
            video_id = (event.get("data") or {}).get("youtube_id")
            if video_id and youtube.VIDEO_ID.fullmatch(video_id):
                self.seen_queue.put(video_id)
                self.wake.set()

    def client(self) -> Archiver | None:
        config = self.connections.archiver()
        return Archiver(config["url"], config["token"]) if config else None

    def warn_once(self, key: str, text: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            self.say("info", text)

    def refresh(self, client: Archiver) -> None:
        if self._ping_at is not None and time.monotonic() - self._ping_at < PING_EVERY and self.state["ok"]:
            return
        ping = client.check_token()
        if self.state["ok"] is False:
            self.say("info", "The archiver answers again")
        self.state.update(ok=True, version=ping.get("version"), features=list(ping.get("features") or []),
                          error=None, checked=time.time())
        self._ping_at = time.monotonic()

    def send_seen(self, client: Archiver) -> None:
        ids = []
        while len(ids) < SEEN_BATCH:
            try:
                ids.append(self.seen_queue.get_nowait())
            except queue.Empty:
                break
        if not ids:
            return
        if "tubearchivist_seen" not in self.state["features"]:
            self.warn_once("seen", "The archiver doesn't take tubearchivist/seen yet (its phase 1); "
                                   "it finds new TubeArchivist videos at its own checks, as before")
            return
        try:
            client.seen(sorted(set(ids)))
        except ArchiverError:
            for video_id in ids:  # tried again at the next turn
                self.seen_queue.put(video_id)
            raise

    def follow_events(self, client: Archiver) -> None:
        if "event_ids" not in self.state["features"]:
            return
        cursor = self.db.get_meta("archiver_event_id")
        if cursor is None:  # the first time: what's happened before isn't news
            last = 0
            while True:
                batch = client.events_after(last)
                if not batch:
                    break
                newest = max(int(e.get("id") or 0) for e in batch)
                if newest <= last:  # no further: don't go round forever
                    break
                last = newest
            self.db.set_meta("archiver_event_id", str(last))
            return
        cursor = int(cursor)
        while not self.stopping.is_set():
            batch = client.events_after(cursor)
            if not batch or max(int(e.get("id") or 0) for e in batch) <= cursor:
                return
            for event in batch:
                if int(event.get("id") or 0) <= cursor:
                    continue
                if event.get("type") == "files_changed":
                    self.files_changed(event)
                cursor = max(cursor, int(event.get("id") or 0))
                self.db.set_meta("archiver_event_id", str(cursor))

    def files_changed(self, event: dict) -> None:
        root = self.connections.media_path()
        jellyfin = self.connections.jellyfin()
        if not root or not jellyfin:
            self.warn_once("files", "The archiver changed files in its Jellyfin folder; set Jellyfin and "
                                    "\"Jellyfin's path to the archiver's folder\" in Settings to have Jellyfin rescan them at once")
            return
        updates = []
        for item in event.get("files") or event.get("paths") or []:
            path, change = (item, "modified") if isinstance(item, str) else (item.get("path"), item.get("change"))
            full = map_path(root, str(path or ""))
            if full:
                updates.append((full, CHANGE_TYPES.get(str(change or "").lower(), "Modified")))
        if not updates:
            return
        client = Jellyfin(jellyfin["url"], jellyfin["token"], jellyfin["device_id"], jellyfin["user_id"])
        try:
            client.media_updated(updates)
            log.info("Asked Jellyfin to rescan %d path(s) the archiver changed", len(updates))
        except JellyfinError as err:
            self.say("warning", f"Couldn't ask Jellyfin to rescan the archiver's files: {err}")

    def run(self) -> None:
        while not self.stopping.is_set():
            version = self.connections.version
            client = self.client()
            if client is None:
                self.state.update(ok=None, error=None)
                while not self.seen_queue.empty():  # nothing to send them to
                    self.seen_queue.get_nowait()
                self.connections.wait_for_change(version, 30)
                continue
            try:
                self.refresh(client)
                self.send_seen(client)
                self.follow_events(client)
            except ArchiverError as err:
                if self.state["ok"] is not False or self.state["error"] != str(err):
                    self.say("warning", f"Archiver: {err}")
                self.state.update(ok=False, error=str(err), checked=time.time())
                self._ping_at = None
            self.wake.wait(POLL_EVENTS)
            self.wake.clear()

    def poke(self) -> None:
        """Settings changed: ping again now."""
        self._ping_at = None
        self.wake.set()
