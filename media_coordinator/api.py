"""The coordinator's API for the apps and the feed reader (docs/contract.md, v0.1).

A part of web.Handler: every path under /api/ except /api/status (the web page's own) comes here.
Apps and the feed reader send a device token in Authorization; the web page uses its cookie and
doesn't call these.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from urllib.parse import parse_qs, unquote

from . import VERSION
from .events import iso
from .progress import CLIENT_TARGETS, parse_time
from .account import AccountError
from .holdings import HoldingsError
from .ta import TAError
from .vpn import GluetunError
from .client_configs import ConfigError
from .playlists import PlaylistError
from .removed import KINDS
from .search import LIMIT_MAX
from .segments import YOUTUBE_ID, SegmentError
from .topics import TopicError
from .push import DEFAULT_TYPES, PUSH_TYPES, PushError, check_endpoint, check_keys
from .push import fit as push_fit, send as push_send

log = logging.getLogger("media_coordinator")

CONTRACT = "0.28"
FEATURES = ["devices", "events", "stream", "video_events"]
APP_STREAM_LIMIT = 16
MAX_ASKED = 100
CLIENT_WRITES_MAX = 200
STREAM_KEEPALIVE = 15.0
STREAM_LIFETIME = 600.0
STREAM_BATCH = 500
BODY_LIMIT = 4 * 1024 * 1024
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{20,100}")
CHANNEL_VIDEOS = re.compile(r"/api/channels/([A-Za-z0-9_-]{1,64})/videos")
TOPIC_PATH = re.compile(r"/api/topics/(t_[a-z0-9]{1,40}|unsorted)(/videos)?")
TOPIC_PIN = re.compile(r"/api/topics/pins/([A-Za-z0-9_-]{1,64})")
SEGMENTS_PATH = re.compile(r"/api/segments/([A-Za-z0-9_-]{11})")
SEGMENT_PATH = re.compile(r"/api/segments/([A-Za-z0-9_-]{11})/([A-Za-z0-9_-]{1,64})")
PLAYLIST_PATH = re.compile(r"/api/playlists/([A-Za-z0-9_-]{1,80})")
PLAYLIST_ACTION = re.compile(r"/api/playlists/([A-Za-z0-9_-]{1,80})/(add|remove|move|rename|changed)")


class ApiMixin:
    """Mixed into web.Handler, which provides send(), the stores and the watcher."""

    # answers

    def api_json(self, status: int, payload, extra: dict | None = None) -> None:
        body = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        self.send(status, body, "application/json", extra)

    def api_error(self, status: int, code: str, message: str) -> None:
        self.api_json(status, {"error": message, "code": code})

    # who's asking

    def bearer(self) -> str | None:
        value = (self.headers.get("Authorization") or "").strip()
        scheme, _, token = value.partition(" ")
        if scheme.lower() in ("bearer", "token") and token.strip():
            return token.strip()
        return None

    def api_device(self, kind: str):
        """The device behind the request's token, if it may make this call; else answers and returns None."""
        device = self.devices.verify(self.bearer(), self.client_address[0])
        if device is None:
            self.api_error(401, "bad_token", "Unknown or taken-back token: make one on the coordinator's Devices page")
            return None
        if device["kind"] != kind:
            self.api_error(403, "wrong_kind", f"This is a {device['kind']} token, which can't make this call")
            return None
        return device

    def query(self) -> dict[str, str]:
        _, _, raw = self.path.partition("?")
        try:
            return {key: values[0] for key, values in parse_qs(raw, max_num_fields=20).items()}
        except ValueError:
            return {}

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > BODY_LIMIT:
            return None
        try:
            return json.loads(self.rfile.read(length))
        except (ValueError, RecursionError):
            return None

    # routes

    def api_get(self, path: str) -> None:
        if path == "/api/ping":
            self.api_ping()
        elif path == "/api/events":
            device = self.api_device("app")
            if device is not None:
                self.api_events(device)
        elif path == "/api/stream":
            device = self.api_device("app")
            if device is not None:
                self.api_stream(device)
        elif path.startswith("/api/feeds/pair/"):
            self.api_pair_status(path[len("/api/feeds/pair/"):])
        elif path == "/api/feeds/next":
            if self.api_device("feeds") is not None:
                self.api_next_feed()
        elif path == "/api/links":
            if self.api_device("app") is not None:
                self.api_links(None)
        elif path == "/api/push":
            self.api_push("GET")
        elif path == "/api/progress":
            if self.api_device("app") is not None:
                self.api_progress_get()
        elif path == "/api/search":
            if self.api_device("app") is not None:
                self.api_search()
        elif path == "/api/client-configs" or path.startswith("/api/client-configs/"):
            device = self.api_device("app")
            if device is not None:
                self.api_client_configs("GET", path[len("/api/client-configs/"):] or None, device)
        elif path == "/api/segments" or SEGMENTS_PATH.fullmatch(path):
            if self.api_device("app") is not None:
                self.api_segments(path)
        elif path == "/api/vpn":
            if self.api_device("app") is not None:
                self.api_vpn()
        elif path == "/api/watched-rule":
            device = self.api_device("app")
            if device is not None:
                self.api_watched_rule("GET", device)
        elif path == "/api/history":
            if self.api_device("app") is not None:
                self.api_history()
        elif path == "/api/continue":
            if self.api_device("app") is not None:
                self.api_continue()
        elif path == "/api/playlists" or PLAYLIST_PATH.fullmatch(path):
            if self.api_device("app") is not None:
                self.api_playlists_read(PLAYLIST_PATH.fullmatch(path).group(1) if path != "/api/playlists" else None)
        elif path == "/api/topics" or path.startswith("/api/topics/"):
            if self.api_device("app") is not None:
                self.api_topics_read(path)
        elif CHANNEL_VIDEOS.fullmatch(path):
            if self.api_device("app") is not None:
                self.api_channel_videos(CHANNEL_VIDEOS.fullmatch(path).group(1))
        elif path in ("/api/removed", "/api/watch-later", "/api/channels/featured", "/api/channels/sizes"):
            if self.api_device("app") is not None:
                self.api_lists(path)
        elif path in ("/api/holdings", "/api/holdings/others"):
            device = self.api_device("app")
            if device is not None:
                self.api_holdings(path, "GET", device)
        elif path in ("/api/seen", "/api/seen/channels"):
            device = self.api_device("app")
            if device is not None:
                self.api_seen(path, "GET", device)
        elif path in ("/api/settings", "/api/playlist-sessions", "/api/servers"):
            if self.api_device("app") is not None:
                account = self.page.services.account
                if account is None:
                    self.api_error(404, "not_found", "No such endpoint")
                elif path == "/api/settings":
                    self.api_json(200, account.settings())
                elif path == "/api/playlist-sessions":
                    sessions = account.sessions()
                    lookup = self.page.services.videos
                    if (self.query().get("video") or "") in ("1", "true") and lookup is not None \
                            and self.watcher.ta.has_token():
                        sessions = lookup.session_videos(sessions)   # (0.23.0)
                    self.api_json(200, {"sessions": sessions})
                else:
                    self.api_json(200, account.servers())
        else:
            self.api_error(404, "not_found", "No such endpoint")

    def api_post(self, path: str) -> None:
        if path == "/api/feeds/pair":
            self.api_pair()
        elif path == "/api/feeds/read":
            if self.api_device("feeds") is not None:
                self.api_read()
        elif path == "/api/feeds/channel":
            if self.api_device("feeds") is not None:
                self.api_channel_read()
        elif path == "/api/feeds/video":
            if self.api_device("feeds") is not None:
                self.api_video_check()
        elif path == "/api/push/test":
            self.api_push("TEST")
        elif path in ("/api/watch-later/changed", "/api/channels/changed"):
            if self.api_device("app") is not None:
                self.api_lists(path)
        elif path in ("/api/topics", "/api/topics/place"):
            device = self.api_device("app")
            if device is not None:
                self.api_topics_change("POST", path, device)
        elif path == "/api/holdings/others":
            device = self.api_device("app")
            if device is not None:
                self.api_holdings(path, "POST", device)
        elif path in ("/api/seen", "/api/seen/unseen"):
            device = self.api_device("app")
            if device is not None:
                self.api_seen(path, "POST", device)
        elif path in ("/api/continue/remove", "/api/continue/restore"):
            device = self.api_device("app")
            if device is not None:
                self.api_continue_change(path.endswith("/remove"), device)
        elif path == "/api/vpn/switch":
            device = self.api_device("app")
            if device is not None:
                self.api_vpn_switch(device)
        elif path == "/api/progress/writes":
            device = self.api_device("app")
            if device is not None:
                self.api_client_writes(device)
        elif path == "/api/playlists" or PLAYLIST_ACTION.fullmatch(path):
            device = self.api_device("app")
            if device is not None:
                match = PLAYLIST_ACTION.fullmatch(path)
                if match is None:
                    self.api_playlist_change(None, "make", device)
                elif match.group(2) == "changed":
                    self.api_playlist_changed(match.group(1), device)
                else:
                    self.api_playlist_change(match.group(1), match.group(2), device)
        elif path == "/api/links":
            if self.api_device("app") is not None:
                body = self.read_json()
                if not isinstance(body, dict):
                    self.api_error(400, "bad_request", "Send JSON: {\"youtube_ids\": [...], \"jellyfin_ids\": [...], "
                                                       "\"jrwi_posts\": [...]}")
                else:
                    self.api_links(body)
        else:
            self.api_error(404, "not_found", "No such endpoint")

    # TubeArchivist's VPN (0.21.0)

    def vpn_state(self, live: bool = True) -> dict | None:
        vpn = self.page.services.vpn
        if vpn is None or not self.page.services.connections.gluetun():
            return None
        answer = {"status": None, "address": None, "switching": vpn.state["switching"],
                  "error": vpn.state["error"], "attempts": vpn.attempts(), "spell": vpn.spell(),
                  "last": (vpn.history() or [None])[0]}
        if live and not vpn.state["switching"]:
            try:
                client = vpn.client()
                answer["status"] = client.status()
                answer["address"] = client.public_ip()
            except GluetunError as err:
                answer["error"] = str(err)
        return answer

    def api_vpn(self) -> None:
        state = self.vpn_state()
        if state is None:
            self.api_error(404, "not_found", "Gluetun isn't set up on the coordinator's Settings page")
            return
        self.api_json(200, state)

    def api_vpn_switch(self, device: dict) -> None:
        vpn = self.page.services.vpn
        if vpn is None or not self.page.services.connections.gluetun():
            self.api_error(404, "not_found", "Gluetun isn't set up on the coordinator's Settings page")
            return
        if vpn.state["switching"]:
            self.api_error(409, "busy", "A new server is already being picked")
            return
        def go():
            try:
                vpn.switch("asked", device["name"])
            except GluetunError:
                pass   # said in the log and in GET /api/vpn's error
        threading.Thread(target=go, name="vpn-switch", daemon=True).start()
        self.api_json(202, {"started": True})

    # the watched rule for TubeArchivist videos (0.20.0)

    def api_watched_rule(self, method: str, device: dict) -> None:
        hub = self.page.services.progress
        if hub is None:
            self.api_error(404, "not_found", "No such endpoint")
            return
        if method == "PUT":
            body = self.read_json()
            if not isinstance(body, dict):
                self.api_error(400, "bad_request", "Send {\"left_seconds\": 120, \"short_percent\": 5}")
                return
            old = hub.watched_rule()
            values = {}
            for field in ("left_seconds", "short_percent"):
                value = body.get(field, old[field])
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    self.api_error(400, "bad_request", f"{field} should be a number")
                    return
                values[field] = float(value)
            try:
                hub.save_rule(values["left_seconds"], values["short_percent"], device["name"])
            except ValueError as err:
                self.api_error(400, "bad_request", str(err))
                return
        rule = hub.watched_rule()
        self.api_json(200, {key: rule[key] for key in ("left_seconds", "short_percent", "source", "updated", "device")})

    # watch history (0.15.0)

    # playlists (0.24.0)

    def _playlists(self):
        playlists = self.page.services.playlists
        if playlists is None or not self.watcher.ta.has_token():
            self.api_error(404, "not_found", "The coordinator has no TubeArchivist token, so it reads no playlists")
            return None
        return playlists

    def api_playlists_read(self, playlist_id: str | None) -> None:
        playlists = self._playlists()
        if playlists is None:
            return
        try:
            if playlist_id is None:
                answer = playlists.every(self.query().get("type") or None)
            else:
                answer = playlists.read(playlist_id)
        except PlaylistError as err:
            self.api_error(err.status, err.code, str(err))
            return
        self.api_json(200, answer)

    def api_playlist_change(self, playlist_id: str | None, what: str, device: dict) -> None:
        playlists = self._playlists()
        if playlists is None:
            return
        body = self.read_json() if what != "delete" else {}
        if what != "delete" and not isinstance(body, dict):
            self.api_error(400, "bad_request", "Send a JSON object")
            return
        try:
            status, answer = playlists.change(playlist_id, what, body, device["name"])
        except PlaylistError as err:
            self.api_error(err.status, err.code, str(err))
            return
        self.api_json(status, answer)

    def api_playlist_changed(self, playlist_id: str, device: dict) -> None:
        playlists = self._playlists()
        if playlists is None:
            return
        try:
            answer = playlists.changed_elsewhere(playlist_id, device["name"])
        except PlaylistError as err:
            self.api_error(err.status, err.code, str(err))
            return
        self.api_json(200, answer)

    # the search, and the apps' configurations (0.28.0)

    def api_search(self) -> None:
        search = self.page.services.search
        if search is None or not self.watcher.ta.has_token():
            self.api_error(404, "not_found", "The coordinator has no TubeArchivist token, so there's nothing to search")
            return
        query = self.query()
        try:
            limits = [int(query.get(name) or usual) for name, usual in (("channels", 10), ("playlists", 10), ("videos", 30))]
            page = int(query.get("videos_page") or 1)
        except ValueError:
            limits, page = [-1], 1
        if not all(0 <= limit <= LIMIT_MAX for limit in limits) or not 1 <= page <= 100_000:
            self.api_error(400, "bad_request", f"channels, playlists and videos are 0 to {LIMIT_MAX}, videos_page 1 or more")
            return
        self.api_json(200, search.find(query.get("q") or "", *limits, page))

    def api_client_configs(self, method: str, config_id: str | None, device) -> None:
        configs = self.page.services.client_configs
        if configs is None:
            self.api_error(404, "not_found", "No such endpoint")
            return
        try:
            if method == "PUT":
                answer = configs.save(self.read_json(), device["name"], device["id"])
            elif config_id is None:
                answer = {"configs": configs.listed(device["name"], device["id"])}
            else:
                answer = configs.one(config_id, device["name"], device["id"])
        except ConfigError as err:
            self.api_error(err.status, err.code, str(err))
            return
        self.api_json(200, answer)

    # topics (0.27.0)

    def _topics(self):
        topics = self.page.services.topics
        if topics is None or not self.watcher.ta.has_token():
            self.api_error(404, "not_found", "The coordinator has no TubeArchivist token, so it keeps no topics")
            return None
        return topics

    def api_topics_read(self, path: str) -> None:
        topics = self._topics()
        if topics is None:
            return
        query = self.query()
        match = TOPIC_PATH.fullmatch(path)
        try:
            if path == "/api/topics":
                answer = topics.every()
            elif path == "/api/topics/of":
                asked = [list(dict.fromkeys(v for v in (query.get(name) or "").split(",") if v))
                         for name in ("youtube_ids", "channel_ids")]
                answer = topics.of(*asked)
            elif match is None:
                self.api_error(404, "not_found", "No such topic")
                return
            elif match.group(2):
                try:
                    page, size = int(query.get("page") or 1), int(query.get("size") or 25)
                except ValueError:
                    self.api_error(400, "bad_request", "page and size should be whole numbers")
                    return
                answer = topics.videos(match.group(1), page, size, query.get("sort") or "downloaded",
                                       query.get("order") or "desc", query.get("only") == "ids")
            else:
                answer = topics.one(match.group(1))
        except (TopicError, PlaylistError) as err:
            self.api_error(err.status, err.code, str(err))
            return
        self.api_json(200, answer)

    def api_topics_change(self, method: str, path: str, device: dict) -> None:
        topics = self._topics()
        if topics is None:
            return
        body = {} if method == "DELETE" else self.read_json()
        if not isinstance(body, dict):
            self.api_error(400, "bad_request", "Send a JSON object")
            return
        name = device["name"]
        topic, pin = TOPIC_PATH.fullmatch(path), TOPIC_PIN.fullmatch(path)
        try:
            if method == "POST":
                answer = topics.make(body, name) if path == "/api/topics" else topics.place(body, name)
            elif method == "PUT" and path == "/api/topics/rule":
                answer = topics.set_rule(body, name)
            elif method == "PUT" and pin:
                answer = topics.pin(pin.group(1), body, name)
            elif method in ("PATCH", "DELETE") and topic and not topic.group(2):
                answer = topics.change(topic.group(1), body, name) if method == "PATCH" \
                    else topics.delete(topic.group(1), name)
            else:
                self.api_error(404, "not_found", "No such endpoint")
                return
        except TopicError as err:
            self.api_error(err.status, err.code, str(err))
            return
        self.api_json(200, answer)

    def api_channel_videos(self, channel_id: str) -> None:
        """(0.22.0) Every video ID TubeArchivist holds for a channel, newest published first."""
        lists = self.page.services.lists
        if lists is None or not self.watcher.ta.has_token():
            self.api_error(404, "not_found", "The coordinator has no TubeArchivist token, so it keeps no lists")
            return
        query = self.query()
        try:
            answer = lists.channel_video_ids(channel_id, query.get("type") or None)
        except ValueError as err:
            self.api_error(400, "bad_request", str(err))
            return
        self.api_json(200, answer)

    def api_history(self) -> None:
        store = self.page.services.progress.store if self.page.services.progress else None
        if store is None:
            self.api_error(404, "not_found", "No such endpoint")
            return
        day = (self.query().get("date") or "").strip() or time.strftime("%Y-%m-%d")
        try:
            time.strptime(day, "%Y-%m-%d")
        except ValueError:
            self.api_error(400, "bad_request", "date should be like 2026-12-20")
            return
        days = [r["day"] for r in store.db.all("SELECT DISTINCT day FROM watch_history ORDER BY day DESC")]
        items = store.history(day)
        videos = self.video_objects([item["youtube_id"] for item in items if item["kind"] == "youtube"])
        if videos:
            items = [{**item, "video": videos[item["youtube_id"]]}
                     if item["kind"] == "youtube" and videos.get(item.get("youtube_id")) else item for item in items]
        self.api_json(200, {"date": day, "items": items, "days": days})

    # holdings (phase 6)

    def api_seen(self, path: str, method: str, device: dict) -> None:
        seen = self.page.services.seen
        if seen is None or not self.watcher.ta.has_token():
            self.api_error(404, "not_found", "No such endpoint")
            return
        if path == "/api/seen/channels":
            self.api_json(200, seen.channels())
            return
        if method == "GET":
            ids = [v.strip() for v in (self.query().get("youtube_ids") or self.query().get("youtube_id") or "").split(",")
                   if v.strip()]
            if len(ids) > 500:
                self.api_error(400, "bad_request", "At most 500 at once")
                return
            self.api_json(200, seen.which(ids))
            return
        body = self.read_json()
        ids = body.get("youtube_ids") if isinstance(body, dict) else None
        if not isinstance(ids, list) or not all(isinstance(v, str) and 0 < len(v) <= 64 for v in ids):
            self.api_error(400, "bad_request", "Send {\"youtube_ids\": [\"...\"]}")
            return
        if len(ids) > 500:
            self.api_error(400, "bad_request", "At most 500 at once")
            return
        if path == "/api/seen/unseen":
            try:
                self.api_json(200, seen.unseen_again(ids, device["name"]))
            except TAError as err:
                self.api_error(502, "ta_error", f"TubeArchivist couldn't be read: {err}")
            return
        self.api_json(200, seen.opened(ids, device["name"]))

    def api_holdings(self, path: str, method: str, device: dict) -> None:
        holdings = self.page.services.holdings
        if holdings is None:
            self.api_error(404, "not_found", "No such endpoint")
            return
        if path == "/api/holdings" and method == "GET":
            self.api_json(200, holdings.get(device["id"]))
            return
        if path == "/api/holdings":
            body = self.read_json()
            if body is None:
                self.api_error(400, "bad_request", f"Send JSON, at most {BODY_LIMIT:,} bytes")
                return
            try:
                self.api_json(200, holdings.put(device["id"], body))
            except HoldingsError as err:
                self.api_error(400, "bad_request", str(err))
            return
        if method == "GET":
            query = self.query()
            def listed(name):
                return [v for v in (query.get(name) or "").split(",") if v.strip()]
            youtube_ids, jellyfin_ids, items = listed("youtube_id"), listed("jellyfin_id"), listed("jrwi_item")
        else:
            body = self.read_json()
            if not isinstance(body, dict):
                self.api_error(400, "bad_request", "Send {\"youtube_ids\": [...], \"jellyfin_ids\": [...], \"jrwi_items\": [...]}")
                return
            youtube_ids = body.get("youtube_ids") or []
            jellyfin_ids = body.get("jellyfin_ids") or []
            items = body.get("jrwi_items") or []
        try:
            items = [int(i) for i in items]
        except (TypeError, ValueError):
            self.api_error(400, "bad_request", "jrwi_item should be whole numbers")
            return
        if not all(isinstance(v, str) for v in [*youtube_ids, *jellyfin_ids]):
            self.api_error(400, "bad_request", "youtube_ids and jellyfin_ids should be text")
            return
        if len(youtube_ids) + len(jellyfin_ids) + len(items) > 200:
            self.api_error(400, "bad_request", "At most 200 at once")
            return
        self.api_json(200, {"holdings": holdings.others(device["id"], youtube_ids, jellyfin_ids, items)})

    # the account (phase 5)

    def api_account_write(self, path: str, device: dict) -> None:
        account = self.page.services.account
        if account is None:
            self.api_error(404, "not_found", "No such endpoint")
            return
        body = self.read_json()
        if body is None:
            self.api_error(400, "bad_request", f"Send JSON, at most {BODY_LIMIT:,} bytes")
            return
        try:
            if path == "/api/settings":
                self.api_json(200, account.patch_settings(body, device["name"]))
            else:
                playlist_id = unquote(path[len("/api/playlist-sessions/"):])
                if not playlist_id or "/" in playlist_id:
                    self.api_error(404, "not_found", "No such endpoint")
                    return
                self.api_json(200, account.put_session(playlist_id, body, device["name"]))
        except AccountError as err:
            self.api_error(400, "bad_request", str(err))

    # lists (phase 4)

    def api_lists(self, path: str) -> None:
        lists = self.page.services.lists
        if lists is None or not self.watcher.ta.has_token():
            self.api_error(404, "not_found", "The coordinator has no TubeArchivist token, so it keeps no lists")
            return
        query = self.query()
        try:
            if path == "/api/removed":
                try:
                    page = int(query.get("page") or 1)
                    size = int(query.get("size") or 25)
                except ValueError:
                    self.api_error(400, "bad_request", "page and size should be whole numbers")
                    return
                kind = query.get("kind") or None
                if kind not in KINDS:
                    self.api_error(400, "bad_request", "kind should be unavailable or members_only, or left out for both")
                    return
                self.api_json(200, lists.removed_page(page, size, kind))
            elif path == "/api/watch-later":
                answer = lists.watch_later()
                if answer["checked"] is None:
                    answer = lists.read_watch_later()
                self.api_json(200, answer)
            elif path == "/api/watch-later/changed":
                self.api_json(200, lists.read_watch_later())
            elif path == "/api/channels/changed":    # (0.27.0) an app subscribed or unsubscribed
                lists.note_channels(self.watcher.ta.channels())
                self.watcher.request_sync()
                self.api_json(200, {"read": True})
            elif path == "/api/channels/sizes":
                try:
                    answer = lists.channel_sizes(query.get("sort") or "size", query.get("order") or "desc")
                except ValueError as err:
                    self.api_error(400, "bad_request", str(err))
                    return
                self.api_json(200, answer)
            else:
                try:
                    count = int(query.get("count") or 6)
                    videos = int(query.get("videos") or 10)
                except ValueError:
                    self.api_error(400, "bad_request", "count and videos should be whole numbers")
                    return
                seed = (query.get("seed") or "").strip()[:64] or None
                self.api_json(200, lists.featured(count, videos, seed))
        except TAError as err:
            self.api_error(502, "ta_error", str(err))

    # links (phase 2)

    def api_links(self, body: dict | None) -> None:
        linker = self.page.services.links
        if linker is None:
            self.api_error(404, "not_found", "No such endpoint")
            return
        asked: list[tuple[str, object]] = []
        if body is None:
            _, _, raw = self.path.partition("?")
            try:
                fields = parse_qs(raw, max_num_fields=MAX_ASKED + 10)
            except ValueError:
                self.api_error(400, "bad_request", "Ask about at most 100 at once")
                return
            lists = {key: [v for value in fields.get(key, []) for v in value.split(",") if v]
                     for key in ("youtube_id", "jellyfin_id", "jrwi_post")}
        else:
            lists = {"youtube_id": body.get("youtube_ids") or [], "jellyfin_id": body.get("jellyfin_ids") or [],
                     "jrwi_post": body.get("jrwi_posts") or []}
            if not all(isinstance(v, list) for v in lists.values()):
                self.api_error(400, "bad_request", "youtube_ids, jellyfin_ids and jrwi_posts are lists")
                return
        for key, values in lists.items():
            for value in values:
                if key == "jrwi_post":
                    try:
                        value = int(value)
                    except (TypeError, ValueError):
                        self.api_error(400, "bad_request", f"jrwi_post should be a number: {value!r}")
                        return
                elif not isinstance(value, str) or not value or len(value) > 64:
                    self.api_error(400, "bad_request", f"{key} should be text")
                    return
                asked.append((key, value))
        if not asked:
            self.api_error(400, "bad_request", "Ask with youtube_id, jellyfin_id or jrwi_post")
            return
        if len(asked) > MAX_ASKED:
            self.api_error(400, "bad_request", f"Ask about at most {MAX_ASKED} at once")
            return
        linker.look_up([value for key, value in asked if key == "youtube_id"])
        links = []
        for key, value in asked:
            link = linker.index.resolve(**{key: value})
            links.append({"for": {key: value}, **link})
        counts = linker.index.counts()
        self.api_json(200, {"links": links, "indexed": {
            "jellyfin": iso(counts["jellyfin"]["read"]) if counts["jellyfin"]["read"] else None,
            "jrwi": iso(counts["jrwi"]["read"]) if counts["jrwi"]["read"] else None}})

    # progress (phase 3)

    def progress_hub(self):
        hub = self.page.services.progress
        if hub is None:
            self.api_error(404, "not_found", "No such endpoint")
        return hub

    def api_progress_put(self, device) -> None:
        hub = self.progress_hub()
        if hub is None:
            return
        body = self.read_json()
        if not isinstance(body, dict):
            self.api_error(400, "bad_request", 'Send JSON: {"youtube_id" or "jellyfin_id", "position", ...}')
            return
        keys = [k for k in ("youtube_id", "jellyfin_id") if body.get(k)]
        if len(keys) != 1 or not isinstance(body[keys[0]], str) or len(body[keys[0]]) > 64:
            self.api_error(400, "bad_request", "Give one of youtube_id or jellyfin_id")
            return
        key_name = keys[0]
        try:
            record = hub.app_save("youtube" if key_name == "youtube_id" else "jellyfin", body[key_name], body, device)
        except ValueError as err:
            self.api_error(400, "bad_request", str(err))
            return
        self.api_json(200, record)

    def api_client_writes(self, device) -> None:
        """POST /api/progress/writes: what the app wrote itself, to set beside the coordinator's log."""
        hub = self.progress_hub()
        if hub is None:
            return
        body = self.read_json()
        writes = body.get("writes") if isinstance(body, dict) else None
        if not isinstance(writes, list) or not writes or len(writes) > CLIENT_WRITES_MAX:
            self.api_error(400, "bad_request", f'Send JSON: {{"writes": [...]}}, 1 to {CLIENT_WRITES_MAX} at a time')
            return
        now = time.time()
        checked = []
        for n, w in enumerate(writes):
            where = f"writes[{n}]"
            if not isinstance(w, dict):
                self.api_error(400, "bad_request", f"{where} should be an object")
                return
            target, key = w.get("target"), w.get("id")
            if target not in CLIENT_TARGETS:
                self.api_error(400, "bad_request", f"{where}.target should be one of " + ", ".join(CLIENT_TARGETS))
                return
            if isinstance(key, int) and not isinstance(key, bool):
                key = str(key)
            if not isinstance(key, str) or not key or len(key) > 64:
                self.api_error(400, "bad_request", f"{where}.id should be the YouTube ID, Jellyfin item ID or post ID")
                return
            at = parse_time(w.get("at"))
            if at is None:
                self.api_error(400, "bad_request", f"{where}.at should be a time with a UTC offset")
                return
            position = w.get("position")
            if position is not None and (isinstance(position, bool) or not isinstance(position, (int, float))
                                         or position < 0):
                self.api_error(400, "bad_request", f"{where}.position should be seconds, or null")
                return
            entry = {"target": target, "id": key, "at": min(at, now),
                     "position": None if position is None else float(position)}
            for name in ("watched", "ok"):
                if w.get(name) is not None and not isinstance(w.get(name), bool):
                    self.api_error(400, "bad_request", f"{where}.{name} should be true, false or null")
                    return
                entry[name] = w.get(name)
            for name, size in (("player", 64), ("played", 64), ("error", 300)):
                value = w.get(name)
                if value is not None and not isinstance(value, (str, int)):
                    self.api_error(400, "bad_request", f"{where}.{name} should be text")
                    return
                entry[name] = None if value is None else str(value)[:size]
            checked.append(entry)
        if hub.mode() == "off":
            self.api_json(200, {"kept": 0})
            return
        self.api_json(200, {"kept": hub.store.add_client_writes(device["name"], checked)})

    def api_progress_get(self) -> None:
        hub = self.progress_hub()
        if hub is None:
            return
        _, _, raw = self.path.partition("?")
        try:
            fields = parse_qs(raw, max_num_fields=MAX_ASKED + 10)
        except ValueError:
            self.api_error(400, "bad_request", f"Ask about at most {MAX_ASKED} at once")
            return
        try:
            limit = min(max(int((fields.get("limit") or ["200"])[0]), 1), 500)
        except ValueError:
            self.api_error(400, "bad_request", "limit should be a number")
            return
        if fields.get("since"):
            since = parse_time(fields["since"][0])
            if since is None:
                self.api_error(400, "bad_request", "since should be a time with a UTC offset (+ written %2B)")
                return
            items, more = hub.store.since(since, limit)
            next_since = items[-1]["updated_at"] if items else iso(since)
            self.api_json(200, {"items": items, "more": more, "next_since": next_since})
            return
        asked = [(kind, v) for name, kind in (("youtube_id", "youtube"), ("jellyfin_id", "jellyfin"))
                 for value in fields.get(name, []) for v in value.split(",") if v]
        if not asked:
            self.api_error(400, "bad_request", "Ask with youtube_id, jellyfin_id or since")
            return
        if len(asked) > MAX_ASKED:
            self.api_error(400, "bad_request", f"Ask about at most {MAX_ASKED} at once")
            return
        found = []
        for kind, key in asked:
            record = hub.store.get(kind, key)
            found.append(record or {("youtube_id" if kind == "youtube" else "jellyfin_id"): key, "position": None,
                                    "duration": None, "finished": False, "updated_at": None, "device": None,
                                    "player": None, "source": None})
        self.api_json(200, {"progress": found})

    def api_continue(self) -> None:
        hub = self.progress_hub()
        if hub is None:
            return
        try:
            limit = min(max(int(self.query().get("limit") or 12), 1), 50)
        except ValueError:
            self.api_error(400, "bad_request", "limit should be a number")
            return
        items = hub.store.continue_watching(limit)
        videos = self.video_objects([item["youtube_id"] for item in items])
        if videos is not None:
            # with video=1 (0.19.0): TubeArchivist's video on each, and those it no longer has left out
            kept = []
            for item in items:
                if item["youtube_id"] not in videos:
                    kept.append(item)            # couldn't be looked up: as before, without a video
                elif videos[item["youtube_id"]] is not None:
                    kept.append({**item, "video": videos[item["youtube_id"]]})
            items = kept
        self.api_json(200, {"items": items})

    def api_segments(self, path: str) -> None:
        """(0.36.0) The segments marked by hand: one video's, or many videos' at once."""
        segments = self.page.services.segments
        if segments is None:
            self.api_error(404, "not_found", "No such endpoint")
            return
        one = SEGMENTS_PATH.fullmatch(path)
        if one:
            self.api_json(200, {"youtube_id": one.group(1), "segments": segments.of([one.group(1)]).get(one.group(1), [])})
            return
        ids = list(dict.fromkeys(v for v in (self.query().get("youtube_ids") or "").split(",") if v))
        if not ids or len(ids) > MAX_ASKED or not all(YOUTUBE_ID.fullmatch(v) for v in ids):
            self.api_error(400, "bad_request", f"Send youtube_ids=a,b, up to {MAX_ASKED} YouTube IDs")
            return
        found = segments.of(ids)
        self.api_json(200, {"videos": [{"youtube_id": v, "segments": found[v]} for v in ids if v in found]})

    def api_segment_change(self, method: str, youtube_id: str, segment_id: str, device: dict) -> None:
        segments = self.page.services.segments
        if segments is None:
            self.api_error(404, "not_found", "No such endpoint")
        elif method == "DELETE":
            if segments.delete(youtube_id, segment_id, device["name"]):
                self.api_json(200, {"deleted": True})
            else:
                self.api_error(404, "not_found", "No such segment")
        else:
            try:
                self.api_json(200, segments.put(youtube_id, segment_id, self.read_json(), device["name"]))
            except SegmentError as err:
                self.api_error(err.status, err.code, str(err))

    def api_continue_change(self, off: bool, device: dict) -> None:
        """(0.32.0) Takes videos off Continue watching, or puts them back."""
        hub = self.progress_hub()
        if hub is None:
            return
        body = self.read_json()
        ids = body.get("youtube_ids") if isinstance(body, dict) else None
        if not isinstance(ids, list) or not all(isinstance(v, str) and 0 < len(v) <= 64 for v in ids):
            self.api_error(400, "bad_request", "Send {\"youtube_ids\": [\"...\"]}")
        elif len(ids) > 500:
            self.api_error(400, "bad_request", "At most 500 at once")
        else:
            self.api_json(200, {"changed": len(hub.store.set_off_list(ids, off, device["name"]))})

    def video_objects(self, youtube_ids: list[str]) -> dict | None:
        """With `video=1` and the feature on: TubeArchivist's video for each ID (None: it hasn't
        got it; left out: it couldn't be asked). Otherwise None."""
        lookup = self.page.services.videos
        if (self.query().get("video") or "") not in ("1", "true") or lookup is None \
                or not self.watcher.ta.has_token() or not youtube_ids:
            return None
        return lookup.get_many(youtube_ids)

    # UnifiedPush

    def api_push(self, method: str) -> None:
        pusher = self.page.services.push
        if pusher is None:
            self.api_error(404, "not_found", "No such endpoint")
            return
        device = self.api_device("app")
        if device is None:
            return
        registrations = pusher.registrations

        def shown(reg):
            return {"endpoint": reg["endpoint"], "types": reg["types"],
                    "last_sent": iso(reg["last_sent"]) if reg["last_sent"] else None, "last_error": reg["last_error"]}

        if method == "GET":
            reg = registrations.get(device["id"])
            self.api_json(200, {"push": shown(reg) if reg else None, "types": PUSH_TYPES})
        elif method == "DELETE":
            registrations.remove(device["id"])
            self.api_json(200, {"push": None})
        elif method == "PUT":
            body = self.read_json()
            if not isinstance(body, dict):
                self.api_error(400, "bad_request", 'Send JSON: {"endpoint", "p256dh", "auth", "types"}')
                return
            types = body.get("types", DEFAULT_TYPES)
            if not isinstance(types, list) or any(t not in PUSH_TYPES for t in types):
                self.api_error(400, "bad_request", "types should be a list of: " + ", ".join(PUSH_TYPES))
                return
            try:
                endpoint = check_endpoint(str(body.get("endpoint") or ""))
                check_keys(str(body.get("p256dh") or ""), str(body.get("auth") or ""))
            except ValueError as err:
                self.api_error(400, "bad_request", str(err))
                return
            reg = registrations.put(device["id"], endpoint, body["p256dh"], body["auth"], list(dict.fromkeys(types)))
            log.info("Device %s registered for push (%s)", device["name"], ", ".join(reg["types"]) or "nothing")
            self.api_json(200, {"push": shown(reg), "types": PUSH_TYPES})
        else:  # TEST
            reg = registrations.get(device["id"])
            if reg is None:
                self.api_error(404, "not_found", "This device isn't registered for push")
                return
            note = {"id": None, "type": "push_test", "at": iso(time.time()),
                    "data": {"message": "A test from the media coordinator"}}
            try:
                push_send(reg["endpoint"], reg["p256dh"], reg["auth"], push_fit(note))
                registrations.sent(device["id"], None)
                self.api_json(200, {"sent": True})
            except (PushError, ValueError) as err:
                registrations.sent(device["id"], str(err))
                if getattr(err, "status", None) in (404, 410):
                    registrations.remove(device["id"])
                self.api_error(502, "push_failed", f"Couldn't push: {err}")

    # ping, events, stream

    def api_ping(self) -> None:
        features = FEATURES + self.page.services.features(self.watcher.ta.has_token())
        answer = {"name": "media-coordinator", "version": VERSION, "contract": CONTRACT, "features": features}
        if self.page.services.progress is not None:
            answer["progress_writes"] = self.page.services.progress.mode()
            rule = self.page.services.progress.watched_rule()   # (v0.15)
            answer["watched_rule"] = {"left_seconds": rule["left_seconds"], "short_percent": rule["short_percent"]}
        if self.bearer() is not None:
            device = self.devices.verify(self.bearer(), self.client_address[0])
            if device is None:
                self.api_error(401, "bad_token", "Unknown or taken-back token: make one on the coordinator's Devices page")
                return
            answer["device"] = {"name": device["name"], "kind": device["kind"], "created": iso(device["created"])}
        self.api_json(200, answer)

    def api_events(self, device) -> None:
        query = self.query()
        try:
            after = int(query["after"]) if "after" in query else None
            limit = min(max(int(query.get("limit") or 100), 1), 500)
        except ValueError:
            self.api_error(400, "bad_request", "after and limit should be whole numbers")
            return
        answer = {"events": self.events.after(after, limit, device["id"]), "last_id": self.events.last_id()}
        if after is not None and self.events.gap(after):
            answer["gap"] = True
        self.api_json(200, answer)

    def api_stream(self, device) -> None:
        if self.command == "HEAD":
            self.send(200, b"", "text/event-stream")
            return
        if not self.app_streams.enter():
            self.api_error(503, "too_many_streams", "Too many streams are open; ask GET /api/events instead")
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            resume = (self.headers.get("Last-Event-ID") or "").strip()
            cursor = int(resume) if resume.isdigit() else None
            ready = {"last_id": self.events.last_id()}
            if cursor is not None and self.events.gap(cursor):
                ready["gap"] = True
            self.wfile.write(b"retry: 3000\n\n")
            self.wfile.write(f"event: ready\ndata: {json.dumps(ready)}\n\n".encode())
            if cursor is None:
                cursor = ready["last_id"]
            flash_cursor = self.events.flash_cursor()
            started = time.monotonic()
            while not self.watcher.stopping.is_set():
                counter = self.events.counter()
                batch = self.events.after(cursor, STREAM_BATCH, device["id"])
                for event in batch:
                    payload = json.dumps(event, separators=(",", ":"))
                    self.wfile.write(f"id: {event['id']}\nevent: {event['type']}\ndata: {payload}\n\n".encode())
                    cursor = event["id"]
                for seq, kind, data in self.events.flashes_after(flash_cursor):
                    self.wfile.write(f"event: {kind}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode())
                    flash_cursor = seq
                if len(batch) == STREAM_BATCH:
                    continue
                if time.monotonic() - started > STREAM_LIFETIME:
                    break
                still = self.devices.get(device["id"])
                if still is None or still["revoked"] is not None:
                    break
                self.events.wait(counter, STREAM_KEEPALIVE)
                if self.events.counter() == counter:
                    self.wfile.write(b": keep-alive\n\n")
        except OSError:  # the app went away
            pass
        finally:
            self.app_streams.leave()

    # the feed reader

    def api_pair(self) -> None:
        body = self.read_json() or {}
        made = self.devices.request_pairing(body.get("name") if isinstance(body, dict) else None,
                                            self.client_address[0])
        if made is None:
            self.api_error(429, "too_many_waiting", "Too many feed readers are waiting to be allowed")
            return
        request, code, expires = made
        self.watcher.say("info", f"A feed reader asks to be allowed, with the code {code}: see the Devices page")
        self.api_json(202, {"request": request, "code": code, "expires": iso(expires)})

    def api_pair_status(self, request: str) -> None:
        if not REQUEST_ID.fullmatch(request):
            self.api_error(404, "not_found", "No such request")
            return
        state, token = self.devices.collect(request)
        if state == "allowed":
            self.api_json(200, {"token": token})
        elif state == "waiting":
            self.api_json(202, {"waiting": True})
        else:
            self.api_error(404, "not_found", "Turned down, ran out or already collected: ask again")

    def api_next_feed(self) -> None:
        query = self.query()
        try:
            wait = min(max(float(query.get("wait") or 0), 0.0), 30.0)
        except ValueError:
            wait = 0.0
        if self.watcher.stopped_at:                                     # (0.35.0) the stop button
            self.watcher.wait_for_feed(wait)
            self.send(204, b"", "application/json")
            return
        vpn = self.page.services.feeds_vpn
        if vpn is not None and vpn.paused():                            # (0.33.0) its VPN is reconnecting
            self.watcher.reader_seen = self.watcher.now()
            if vpn.hold(wait):
                self.send(204, b"", "application/json")
                return
        checks = self.page.services.removed_checks
        if checks is not None and query.get("videos") == "yes":         # (0.31.0)
            video = checks.claim()
            if video is not None:
                self.api_json(200, {"video": video})
                return
        on_youtube = self.page.services.on_youtube
        if on_youtube is not None and query.get("channels") == "yes":   # (0.26.0)
            channel = on_youtube.claim()
            if channel is not None:
                self.api_json(200, {"channel": channel})
                return
        feed = self.watcher.wait_for_feed(wait)
        if feed is None:
            self.send(204, b"", "application/json")
        else:
            self.api_json(200, {"feed": feed})

    def reported(self, part: str, report: dict, take, nothing):
        """(0.33.0) `take(report)`, unless a new VPN server for the feed reader cut this read off: what
        was handed out then comes round again by itself. The feed reader's VPN hears of the rest."""
        vpn = self.page.services.feeds_vpn
        if vpn is None:
            return take(report)
        if vpn.cut_off(report):
            return nothing
        result = take(report)
        vpn.heard_from(part, report)
        return result

    def api_channel_read(self) -> None:
        """(0.26.0) What the feed reader found on a channel's page."""
        report = self.read_json()
        on_youtube = self.page.services.on_youtube
        if on_youtube is None:
            self.api_error(404, "not_found", "No such endpoint")
        elif not isinstance(report, dict) or report.get("status") not in ("ok", "error"):
            self.api_error(400, "bad_request", "Expected what a channel's page gave (see the contract)")
        else:
            self.api_json(200, {"kept": self.reported("channels", report, on_youtube.report, False)})

    def api_video_check(self) -> None:
        """(0.31.0) What YouTube told the feed reader about a video."""
        report = self.read_json()
        checks = self.page.services.removed_checks
        if checks is None:
            self.api_error(404, "not_found", "No such endpoint")
        elif not isinstance(report, dict) or report.get("status") not in ("ok", "error"):
            self.api_error(400, "bad_request", "Expected what YouTube said of a video (see the contract)")
        else:
            self.api_json(200, {"kept": self.reported("videos", report, checks.report, False)})

    def api_read(self) -> None:
        report = self.read_json()
        if not isinstance(report, dict) or report.get("status") not in ("ok", "not_modified", "error") \
                or not isinstance(report.get("entries", []), list):
            self.api_error(400, "bad_request", "Expected a feed read report (see the contract)")
            return
        self.api_json(200, {"new": self.reported("feeds", report, self.watcher.report_read, 0)})
