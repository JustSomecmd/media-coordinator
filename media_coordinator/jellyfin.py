"""Jellyfin: signing in, reading items, asking for a rescan of paths, and following its live
connection for new items.

Checked against Jellyfin's source (master, 2026-12-01):
- Requests carry `Authorization: MediaBrowser Client=…, Device=…, DeviceId=…, Version=…, Token=…`
  (`AuthorizationContext`). The token query parameters are legacy and can be switched off.
- The live connection is a WebSocket on any path (`WebSocketHandlerMiddleware`); clients use
  `/socket`. It needs the same Authorization header.
- `LibraryChanged` goes only to sessions with a user (`LibraryChangedNotifier.SendChangeNotifications`
  picks sessions by `UserId`), so an API key's session never hears of new items: the coordinator
  signs in as a user (`POST /Users/AuthenticateByName`) and keeps that session's token.
- A connection that sends no `KeepAlive` for 60 seconds is dropped; at 45 seconds the server sends
  `ForceKeepAlive` (`SessionWebSocketListener`, `WebSocketLostTimeout` 60, factor 0.75). Each
  `KeepAlive` is answered with one.
- `POST /Library/Media/Updated` takes `{"Updates": [{"Path", "UpdateType"}]}` and has each path's
  folder rescanned (`LibraryController.PostUpdatedMedia`); it needs any signed-in user.
"""

from __future__ import annotations

import json
import logging
import posixpath
import socket
import threading
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from . import VERSION
from .connections import Connections
from .events import Events, iso

log = logging.getLogger("media_coordinator")

ITEM_TYPES = "Movie,Episode,Video,MusicVideo"
ITEM_FIELDS = "Path,ProviderIds,DateCreated"
LINK_FIELDS = "Path,ProviderIds"
KEEPALIVE_EVERY = 30
ANNOUNCED_KEPT = 500
MAX_BODY = 8 * 1024 * 1024


class JellyfinError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class JellyfinUnauthorized(JellyfinError):
    pass


def parse_jellyfin_time(text: str | None) -> float | None:
    """Jellyfin writes seven decimals ("…T08:00:00.1234567Z"), more than fromisoformat takes everywhere."""
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    main, dot, rest = text.partition(".")
    if dot:
        digits = "".join(ch for ch in rest if ch.isdigit())
        tail = rest[len(digits):]
        text = f"{main}.{digits[:6]}{tail}"
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()


class Jellyfin:
    def __init__(self, base_url: str, token: str | None, device_id: str, user_id: str | None = None,
                 timeout: float = 15):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.device_id = device_id
        self.user_id = user_id
        self.timeout = timeout

    def auth_header(self) -> str:
        parts = ['Client="media-coordinator"', 'Device="media-coordinator"',
                 f'DeviceId="{self.device_id}"', f'Version="{VERSION}"']
        if self.token:
            parts.append(f'Token="{self.token}"')
        return "MediaBrowser " + ", ".join(parts)

    def _request(self, method: str, path: str, query: dict | None = None, body=None):
        url = self.base_url + path + (("?" + urlencode(query)) if query else "")
        headers = {"Authorization": self.auth_header(), "Accept": "application/json",
                   "User-Agent": f"media-coordinator/{VERSION}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, method=method, headers=headers)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                status, raw = response.status, response.read(MAX_BODY)
        except HTTPError as err:
            status, raw = err.code, err.read(64 * 1024)
        except (URLError, socket.timeout, ConnectionError, OSError) as err:
            raise JellyfinError(f"Jellyfin can't be reached at {self.base_url}: {getattr(err, 'reason', err)}") from err
        if status == 401:
            raise JellyfinUnauthorized("Jellyfin no longer accepts the coordinator's sign-in: sign in again in Settings")
        if status >= 400:
            raise JellyfinError(f"Jellyfin answered {status} to {path}", status)
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None

    def server_info(self) -> dict:
        return self._request("GET", "/System/Info/Public") or {}

    def sign_in(self, username: str, password: str) -> dict:
        """A new session for the user. Returns its token, the user's ID and name, and whether they're an admin."""
        self.token = None
        try:
            answer = self._request("POST", "/Users/AuthenticateByName", body={"Username": username, "Pw": password})
        except JellyfinUnauthorized as err:
            raise JellyfinUnauthorized("Jellyfin didn't accept that user name and password") from err
        user = (answer or {}).get("User") or {}
        token = (answer or {}).get("AccessToken")
        if not token or not user.get("Id"):
            raise JellyfinError("Jellyfin's answer to signing in had no token")
        return {"token": token, "user_id": user["Id"], "user_name": user.get("Name") or username,
                "admin": bool((user.get("Policy") or {}).get("IsAdministrator"))}

    def me(self) -> dict:
        return self._request("GET", "/Users/Me") or {}

    def items(self, ids: list[str]) -> list[dict]:
        found = []
        for start in range(0, len(ids), 50):
            answer = self._request("GET", "/Items", {"ids": ",".join(ids[start:start + 50]), "userId": self.user_id or "",
                                                     "fields": ITEM_FIELDS, "enableImages": "false"})
            found.extend((answer or {}).get("Items") or [])
        return found

    def recent(self, limit: int = 100) -> list[dict]:
        answer = self._request("GET", "/Items", {
            "userId": self.user_id or "", "recursive": "true", "sortBy": "DateCreated", "sortOrder": "Descending",
            "includeItemTypes": ITEM_TYPES, "limit": str(limit), "fields": ITEM_FIELDS, "enableImages": "false"})
        return (answer or {}).get("Items") or []

    def set_user_data(self, item_id: str, position: float, played: bool, last_played: str) -> dict:
        """POST /UserItems/{id}/UserData: the place and played mark as given, saved as they are
        (UserDataSaveReason.UpdateUserData), so Jellyfin's own 90% rule doesn't act on them."""
        return self._request("POST", f"/UserItems/{item_id}/UserData", {"userId": self.user_id or ""}, {
            "PlaybackPositionTicks": 0 if played else int(round(position * 10_000_000)),
            "Played": bool(played), "LastPlayedDate": last_played}) or {}

    def plugin_configuration(self, plugin_id: str) -> dict | None:
        """GET /Plugins/{id}/Configuration. Jellyfin keeps the plugins' pages to admins
        (PluginsController is RequiresElevation), so a user who isn't gets 403; None when the
        plugin isn't installed."""
        try:
            answer = self._request("GET", f"/Plugins/{plugin_id}/Configuration")
        except JellyfinError as err:
            if err.status == 404:
                return None
            raise
        return answer if isinstance(answer, dict) else {}

    def library_page(self, start: int, limit: int = 500) -> tuple[list[dict], int]:
        """One page of every movie, episode, video and series, with what the link table needs."""
        answer = self._request("GET", "/Items", {
            "userId": self.user_id or "", "recursive": "true", "includeItemTypes": ITEM_TYPES + ",Series",
            "fields": LINK_FIELDS, "enableImages": "false", "enableUserData": "false",
            "sortBy": "SortName", "sortOrder": "Ascending", "startIndex": str(start), "limit": str(limit)}) or {}
        return answer.get("Items") or [], int(answer.get("TotalRecordCount") or 0)

    def media_updated(self, updates: list[tuple[str, str]]) -> None:
        self._request("POST", "/Library/Media/Updated",
                      body={"Updates": [{"Path": path, "UpdateType": kind} for path, kind in updates]})

    def display_preferences(self, prefs_id: str, client: str) -> dict:
        """GET /DisplayPreferences/{id}?userId=&client=: the whole DisplayPreferencesDto, with its
        `CustomPrefs`, which Jellyfin keeps per user, ID and client."""
        return self._request("GET", f"/DisplayPreferences/{quote(prefs_id)}",
                             {"userId": self.user_id, "client": client}) or {}

    def set_display_preferences(self, prefs_id: str, client: str, prefs: dict) -> None:
        """POST it back whole: Jellyfin replaces every custom pref of that ID and client with the
        ones sent (`SetCustomItemDisplayPreferences` in DisplayPreferencesController), so send what
        `display_preferences` gave, changed."""
        self._request("POST", f"/DisplayPreferences/{quote(prefs_id)}", {"userId": self.user_id, "client": client},
                      prefs)

    def socket_url(self) -> str:
        parts = urlsplit(self.base_url)
        scheme = "wss" if parts.scheme == "https" else "ws"
        return urlunsplit((scheme, parts.netloc, parts.path.rstrip("/") + "/socket", "", ""))

    def watch_url(self, item_id: str) -> str:
        return f"{self.base_url}/web/#/details?id={quote(item_id)}"


def item_event(item: dict) -> dict:
    data = {"jellyfin_id": item.get("Id"), "name": item.get("Name"), "type": item.get("Type"),
            "created": iso(parse_jellyfin_time(item.get("DateCreated"))), "path": item.get("Path"),
            "provider_ids": item.get("ProviderIds") or {}}
    if item.get("SeriesName"):
        data.update(series=item.get("SeriesName"), season=item.get("ParentIndexNumber"),
                    episode=item.get("IndexNumber"))
    if item.get("ProductionYear"):
        data["year"] = item.get("ProductionYear")
    return data


def playable(item: dict) -> bool:
    return item.get("Type") in ITEM_TYPES.split(",") and not item.get("IsFolder")


class JellyfinFollower(threading.Thread):
    """Holds Jellyfin's live connection, and announces new items (event jellyfin_item_added).

    After each (re)connection it reads the newest items and announces those created since the
    last one it knew, so a dropped connection loses nothing."""

    def __init__(self, connections: Connections, events: Events, stopping: threading.Event, say=None):
        super().__init__(name="jellyfin", daemon=True)
        self.connections = connections
        self.events = events
        self.db = events.db
        self.stopping = stopping
        self.say = say or (lambda level, text: getattr(log, level, log.info)(text))
        self.state: dict = {"connected": False, "since": None, "error": None, "server": None}
        self.on_library = None   # the link table's: (items added or changed, IDs removed)
        self.on_connect = None   # the link table's: called after each (re)connection
        self.on_user_data = None  # progress's: Jellyfin's UserDataChanged entries

    def client(self) -> Jellyfin | None:
        config = self.connections.jellyfin()
        if not config:
            return None
        return Jellyfin(config["url"], config["token"], config["device_id"], config["user_id"])

    # new items

    def _announced(self) -> list[str]:
        try:
            return json.loads(self.db.get_meta("jf_announced", "[]") or "[]")
        except ValueError:
            return []

    def announce(self, items: list[dict]) -> int:
        announced = self._announced()
        marker = float(self.db.get_meta("jf_last_created", "0") or 0)
        count = 0
        for item in sorted(items, key=lambda i: parse_jellyfin_time(i.get("DateCreated")) or 0):
            if not playable(item) or item.get("Id") in announced:
                continue
            announced.append(item["Id"])
            created = parse_jellyfin_time(item.get("DateCreated")) or 0
            marker = max(marker, created)
            self.events.add("jellyfin_item_added", item_event(item))
            count += 1
        self.db.set_meta("jf_announced", json.dumps(announced[-ANNOUNCED_KEPT:]))
        self.db.set_meta("jf_last_created", str(marker))
        return count

    def catch_up(self, client: Jellyfin) -> None:
        items = [item for item in client.recent(100) if playable(item)]
        marker = self.db.get_meta("jf_last_created")
        if marker is None:  # the first time: what's there now isn't news
            newest = max((parse_jellyfin_time(i.get("DateCreated")) or 0 for i in items), default=time.time())
            self.db.set_meta("jf_last_created", str(newest))
            self.db.set_meta("jf_announced", json.dumps([i["Id"] for i in items][:ANNOUNCED_KEPT]))
            return
        newer = [i for i in items if (parse_jellyfin_time(i.get("DateCreated")) or 0) > float(marker)]
        if newer:
            self.announce(newer)

    def handle(self, client: Jellyfin, message: dict) -> bool:
        """One message from the live connection; True when it asks for a KeepAlive."""
        kind = message.get("MessageType")
        if kind == "ForceKeepAlive":
            return True
        if kind == "LibraryChanged":
            data = message.get("Data") or {}

            def ids(key):
                return [i for i in (data.get(key) or []) if isinstance(i, str)]

            added, updated, removed = ids("ItemsAdded"), ids("ItemsUpdated"), ids("ItemsRemoved")
            items = client.items(added + [i for i in updated if i not in added]) if (added or updated) else []
            if added:
                self.announce([item for item in items if item.get("Id") in added])
            if self.on_library and (items or removed):
                self.on_library(items, removed)
        elif kind == "UserDataChanged" and self.on_user_data:
            data = message.get("Data") or {}
            changed = [entry for entry in data.get("UserDataList") or [] if isinstance(entry, dict) and entry.get("ItemId")]
            if changed:
                self.on_user_data(changed)
        return False

    # the connection

    def listen(self, client: Jellyfin, version: int) -> None:
        from websockets.exceptions import ConnectionClosed  # noqa: PLC0415 - only the coordinator needs it
        from websockets.sync.client import connect  # noqa: PLC0415

        with connect(client.socket_url(), additional_headers={"Authorization": client.auth_header()},
                     user_agent_header=f"media-coordinator/{VERSION}", proxy=None, open_timeout=15,
                     ping_interval=None, max_size=MAX_BODY) as ws:
            self.catch_up(client)
            if self.on_connect:
                self.on_connect()
            if not self.state["connected"]:
                self.say("info", "Connected to Jellyfin's live connection")
            self.state.update(connected=True, since=time.time(), error=None)
            last_keepalive = float("-inf")
            while not self.stopping.is_set() and self.connections.version == version:
                if time.monotonic() - last_keepalive >= KEEPALIVE_EVERY:
                    ws.send(json.dumps({"MessageType": "KeepAlive"}))
                    last_keepalive = time.monotonic()
                try:
                    raw = ws.recv(timeout=5)
                except TimeoutError:
                    continue
                except ConnectionClosed:
                    break
                try:
                    message = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if isinstance(message, dict) and self.handle(client, message):
                    last_keepalive = float("-inf")

    def run(self) -> None:
        delay = 5.0
        while not self.stopping.is_set():
            version = self.connections.version
            client = self.client()
            if client is None:
                self.state.update(connected=False, since=None, error=None)
                self.connections.wait_for_change(version, 30)
                continue
            try:
                self.state["server"] = client.server_info().get("Version")
                self.listen(client, version)
                delay = 5.0
            except JellyfinUnauthorized as err:
                self._lost(str(err))
                self.connections.wait_for_change(version, 300)
                continue
            except Exception as err:  # noqa: BLE001 - any failure: try again after a while
                self._lost(f"{err.__class__.__name__}: {err}" if str(err) else err.__class__.__name__)
                delay = min(delay * 2, 120)
            if self.state["connected"] and self.connections.version == version and not self.stopping.is_set():
                self._lost("the live connection closed")
            self.stopping.wait(delay if self.connections.version == version else 0)

    def _lost(self, error: str) -> None:
        if self.state["connected"] or self.state["error"] != error:
            self.say("warning", f"Jellyfin: {error}")
        self.state.update(connected=False, error=error)


def map_path(root: str, relative: str) -> str | None:
    """Join a path the archiver gives (relative to its Jellyfin folder) to where Jellyfin sees that folder."""
    relative = (relative or "").replace("\\", "/").lstrip("/")
    if not relative or any(part == ".." for part in relative.split("/")):
        return None
    return posixpath.join(root.rstrip("/") or "/", relative)
