"""Notifications to an ntfy topic, for the phone while its app is closed.

Sent as JSON to the server's root (ntfy's "publish as JSON"), so titles with any characters
work; the topic address on the Settings page is split into server and topic. An access token,
when set, goes as `Authorization: Bearer`.
"""

from __future__ import annotations

import json
import logging
import queue
import socket
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

from . import VERSION
from .connections import Connections
from .events import Events

log = logging.getLogger("media_coordinator")


class NtfyError(Exception):
    pass


def split_topic(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    server_path, _, topic = path.rpartition("/")
    if parts.scheme not in ("http", "https") or not parts.netloc or not topic:
        raise NtfyError("the topic address should look like https://ntfy.sh/your-topic")
    return urlunsplit((parts.scheme, parts.netloc, server_path + "/", "", "")), topic


def message_for(event: dict, ta_public_url: str | None = None) -> dict | None:
    data = event.get("data") or {}
    kind = event["type"]
    channel, title = data.get("channel") or "", data.get("title") or data.get("youtube_id") or ""
    click = None
    if ta_public_url and data.get("youtube_id"):
        click = f"{ta_public_url.rstrip('/')}/video/{data['youtube_id']}/"
    if kind == "video_downloaded":
        return {"title": f"Downloaded: {channel}" if channel else "Downloaded", "message": title,
                "tags": ["arrow_down"], "click": click}
    if kind == "video_found":
        return {"title": f"New from {channel}" if channel else "New upload", "message": title,
                "tags": ["new"], "click": click}
    if kind == "video_failed":
        reason = data.get("message") or "TubeArchivist didn't take it"
        return {"title": "Not downloaded", "message": f"{title} ({channel}): {reason}", "tags": ["x"],
                "click": click}
    if kind == "ta_blocked":
        return {"title": "YouTube's bot detection", "priority": 4, "tags": ["warning"],
                "message": f"{data.get('label') or 'A task'} stopped in TubeArchivist."}
    if kind == "jellyfin_item_added":
        name = data.get("name") or "Something new"
        if data.get("series"):
            season, episode = data.get("season"), data.get("episode")
            where = f" S{season:02d}E{episode:02d}" if isinstance(season, int) and isinstance(episode, int) else ""
            name = f"{data['series']}{where}: {name}"
        return {"title": "New in Jellyfin", "message": name, "tags": ["tv"]}
    if kind == "video_removed":
        what = {"private": "Private on YouTube now", "members_only": "Members only on YouTube now"}.get(
            data.get("reason"), "Removed from YouTube")
        return {"title": f"{what}: {channel}" if channel else what,
                "message": title, "tags": ["wastebasket"], "click": click}
    if kind in ("vpn_server_changed", "feeds_vpn_changed"):
        to = data.get("to") or {}
        where = ", ".join(part for part in (to.get("city"), to.get("country")) if part)
        address = to.get("public_ip") or "a new address"
        whose = "TubeArchivist" if kind == "vpn_server_changed" else "the feed reader"
        return {"title": f"New VPN server for {whose}",
                "message": f"{address}{' in ' + where if where else ''} ({data.get('why') or 'asked'}, "
                           f"{data.get('by') or ''})".replace(", )", ")"),
                "tags": ["globe_with_meridians"]}
    if kind in ("channel_subscribed", "channel_unsubscribed"):
        verb = "Subscribed to" if kind == "channel_subscribed" else "Unsubscribed from"
        return {"title": "TubeArchivist", "message": f"{verb} {data.get('channel') or data.get('channel_id')}",
                "tags": ["bell"]}
    return None


def send(url: str, token: str | None, note: dict, timeout: float = 15) -> None:
    server, topic = split_topic(url)
    body = {"topic": topic, **{key: value for key, value in note.items() if value is not None}}
    headers = {"Content-Type": "application/json", "User-Agent": f"media-coordinator/{VERSION}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(server, data=json.dumps(body).encode(), method="POST", headers=headers)
    try:
        with urlopen(request, timeout=timeout) as response:
            response.read(4096)
    except HTTPError as err:
        detail = ""
        try:
            detail = (json.loads(err.read(4096)) or {}).get("error") or ""
        except (ValueError, AttributeError):
            pass
        raise NtfyError(f"ntfy answered {err.code}" + (f": {detail}" if detail else "")) from err
    except (URLError, socket.timeout, ConnectionError, OSError) as err:
        raise NtfyError(f"ntfy can't be reached: {getattr(err, 'reason', err)}") from err


class Ntfy(threading.Thread):
    def __init__(self, connections: Connections, events: Events, stopping: threading.Event,
                 ta_public_url: str | None = None, say=None):
        super().__init__(name="ntfy", daemon=True)
        self.connections = connections
        self.stopping = stopping
        self.ta_public_url = ta_public_url
        self.say = say or (lambda level, text: getattr(log, level, log.info)(text))
        self.outbox: queue.Queue = queue.Queue(maxsize=500)
        self.state: dict = {"ok": None, "error": None, "sent": 0}
        events.listen(self.on_event)

    def on_event(self, event: dict) -> None:
        config = self.connections.ntfy()
        if not config:
            return
        kind = "channel_subscribed" if event["type"] == "channel_unsubscribed" else event["type"]
        if kind not in config["types"]:
            return
        note = message_for(event, self.ta_public_url)
        if note:
            try:
                self.outbox.put_nowait(note)
            except queue.Full:
                pass

    def run(self) -> None:
        while not self.stopping.is_set():
            try:
                note = self.outbox.get(timeout=5)
            except queue.Empty:
                continue
            config = self.connections.ntfy()
            if not config:
                continue
            for attempt in range(3):
                try:
                    send(config["url"], config["token"], note)
                    if self.state["ok"] is False:
                        self.say("info", "ntfy takes notifications again")
                    self.state.update(ok=True, error=None, sent=self.state["sent"] + 1)
                    break
                except NtfyError as err:
                    if attempt == 2:
                        if self.state["ok"] is not False or self.state["error"] != str(err):
                            self.say("warning", f"Couldn't send a notification: {err}")
                        self.state.update(ok=False, error=str(err))
                    elif self.stopping.wait(5 * (attempt + 1)):
                        return
