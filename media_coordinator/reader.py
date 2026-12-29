"""The feed reader (ROLE=feeds): reads YouTube's channel feeds for the coordinator.

It runs behind its own VPN exit and holds no key to TubeArchivist, Jellyfin or the archiver. It
asks the coordinator for the next due feed, reads it from YouTube, and reports what it found. The
coordinator keeps every feed's schedule, health and ETag, and decides what's new. Since 0.26.0 it
also reads channels' own pages, for their subscriber counts, when the coordinator asks, and since
0.31.0 asks YouTube whether a video TubeArchivist marks as removed is.

Its one credential is a "feeds" token, got by pairing (see devices.py) and kept in its data
folder, or given as FEEDS_TOKEN.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from . import VERSION, youtube
from .config import Config

log = logging.getLogger("media_coordinator.reader")

ALIVE_FILE = "/tmp/feeds-alive"   # touched every turn of the loop, for the container's health check
LONG_POLL = 25                    # seconds the coordinator may hold "next feed" open
PAIR_POLL = 3


class CoordinatorError(Exception):
    pass


class Unauthorized(CoordinatorError):
    pass


class CoordinatorClient:
    """The coordinator's feed-reader calls, over HTTP."""

    def __init__(self, base_url: str, timeout: float = LONG_POLL + 15):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _call(self, method: str, path: str, body: dict | None = None, token: str | None = None):
        headers = {"Accept": "application/json", "User-Agent": f"ta-feedwatch/{VERSION}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(self.base_url + path, data=data, method=method, headers=headers)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                status, raw = response.status, response.read(4 * 1024 * 1024)
        except HTTPError as err:
            status, raw = err.code, err.read(64 * 1024)
        except (URLError, socket.timeout, ConnectionError, OSError) as err:
            raise CoordinatorError(f"the coordinator can't be reached at {self.base_url}: "
                                   f"{getattr(err, 'reason', err)}") from err
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = None
        if status == 401:
            raise Unauthorized((parsed or {}).get("error") or "the coordinator doesn't know this token")
        if status >= 500 or status in (400, 403, 405):
            raise CoordinatorError(f"the coordinator answered {status}: {(parsed or {}).get('error') or ''}")
        return status, parsed

    def pair(self, name: str) -> tuple[int, dict | None]:
        return self._call("POST", "/api/feeds/pair", {"name": name})

    def pair_status(self, request: str) -> tuple[int, dict | None]:
        return self._call("GET", f"/api/feeds/pair/{request}")

    def next_job(self, token: str, wait: float) -> dict | None:
        """{"feed": ...} to read, (0.26.0) {"channel": ...} whose page to read, or (0.31.0) {"video": ...}
        to ask YouTube about."""
        status, data = self._call("GET", f"/api/feeds/next?wait={int(wait)}&channels=yes&videos=yes", token=token)
        return data if status == 200 and isinstance(data, dict) else None

    def report_channel(self, token: str, result: dict) -> bool:
        _, data = self._call("POST", "/api/feeds/channel", result, token=token)
        return bool((data or {}).get("kept"))

    def report_video(self, token: str, result: dict) -> bool:
        _, data = self._call("POST", "/api/feeds/video", result, token=token)
        return bool((data or {}).get("kept"))

    def report(self, token: str, result: dict) -> int:
        _, data = self._call("POST", "/api/feeds/read", result, token=token)
        return int((data or {}).get("new") or 0)


class LocalClient:
    """The same calls made straight on a watcher in this process (for the tests)."""

    def __init__(self, watcher):
        self.watcher = watcher

    def next_job(self, token: str, wait: float) -> dict | None:
        feed = self.watcher.wait_for_feed(wait)
        return {"feed": feed} if feed else None

    def report(self, token: str, result: dict) -> int:
        return self.watcher.report_read(result)


class FeedReader:
    def __init__(self, cfg: Config, client, token: str | None = None, token_path: str | None = None):
        self.cfg = cfg
        self.client = client
        self.token_from_env = bool(token)
        self.token_path = token_path
        self.token = token or self._load_token()
        self.stopping = threading.Event()
        self._last_youtube = 0.0
        self._down_since: float | None = None
        self._visitors: dict = {}          # YouTube's visitor IDs, while they work

    # -- the token ---------------------------------------------------------------------------

    def _load_token(self) -> str | None:
        if not self.token_path:
            return None
        try:
            with open(self.token_path, encoding="utf-8") as handle:
                return handle.read().strip() or None
        except OSError:
            return None

    def _save_token(self, token: str) -> None:
        self.token = token
        if not self.token_path:
            return
        folder = os.path.dirname(self.token_path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        part = self.token_path + ".part"
        with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
            handle.write(token)
        os.replace(part, self.token_path)

    def _forget_token(self) -> None:
        self.token = None
        if self.token_path:
            try:
                os.remove(self.token_path)
            except OSError:
                pass

    def pair(self) -> None:
        """Ask the coordinator for a token and wait until it's allowed on the Devices page."""
        status, data = self.client.pair("ta-feedwatch")
        if status == 429:
            log.warning("Too many feed readers are waiting to be allowed on the coordinator's Devices page; "
                        "asking again in a minute")
            self.stopping.wait(60)
            return
        if status != 202 or not data:
            raise CoordinatorError(f"the coordinator answered {status} to pairing")
        request, code = data["request"], data["code"]
        log.warning("Allow this feed reader on the coordinator's Devices page. Its code is %s", code)
        while not self.stopping.is_set():
            touch_alive()
            self.stopping.wait(PAIR_POLL)
            status, data = self.client.pair_status(request)
            if status == 200 and data and data.get("token"):
                self._save_token(data["token"])
                log.info("Allowed on the coordinator's Devices page; reading feeds")
                return
            if status == 404:
                log.warning("The request was turned down or ran out; asking again")
                self.stopping.wait(10)
                return

    # -- reading -----------------------------------------------------------------------------

    def wait_gap(self) -> None:
        elapsed = time.monotonic() - self._last_youtube
        if elapsed < self.cfg.request_gap:
            self.stopping.wait(self.cfg.request_gap - elapsed)

    def read(self, feed: dict) -> dict:
        """Read one feed from YouTube: what POST /api/feeds/read takes."""
        channel_id, kind = feed["channel_id"], feed["kind"]
        result = {"channel_id": channel_id, "kind": kind,
                  "etag": None, "last_modified": None, "error": None, "entries": []}
        self.wait_gap()
        self._last_youtube = time.monotonic()
        try:
            fetched = youtube.fetch_feed(youtube.feed_url(self.cfg.feed_base, channel_id, kind),
                                         feed.get("etag"), feed.get("last_modified"))
        except youtube.FeedError as err:
            return {**result, "status": "error", "error": str(err), "refused": err.refused}
        if fetched.entries is None:
            return {**result, "status": "not_modified", "etag": fetched.etag, "last_modified": fetched.last_modified}
        return {**result, "status": "ok", "etag": fetched.etag, "last_modified": fetched.last_modified,
                "entries": _entries(fetched.entries)}

    def read_channel(self, job: dict) -> dict:
        """(0.26.0) A channel's own page: what POST /api/feeds/channel takes."""
        def gap():
            self.wait_gap()
            self._last_youtube = time.monotonic()
        gap()
        try:
            found = youtube.fetch_channel(self.cfg.feed_base, job["channel_id"], bool(job.get("about")), gap)
        except youtube.FeedError as err:
            return {"channel_id": job["channel_id"], "status": "error", "error": str(err),
                    "refused": err.refused}
        return {"channel_id": job["channel_id"], "status": "ok", "error": None, **found}

    def check_video(self, job: dict) -> dict:
        """(0.31.0) Whether a video is still on YouTube: what POST /api/feeds/video takes."""
        def gap():
            self.wait_gap()
            self._last_youtube = time.monotonic()
        result = {"video_id": job["video_id"], "status": "error", "error": None}
        try:
            verdict, words = youtube.fetch_video(self.cfg.feed_base, job["video_id"], self._visitors, gap)
        except youtube.FeedError as err:
            self._visitors.clear()
            return {**result, "error": str(err), "refused": err.refused}
        if verdict == "refused":
            self._visitors.clear()           # the next try is as someone new, maybe from another address
            return {**result, "error": f"YouTube turned the feed reader away: {words}", "refused": "bot detection"}
        return {**result, "status": "ok", "verdict": verdict, "words": words}

    def read_one(self, wait: float = LONG_POLL) -> bool:
        """Ask for the next feed (or channel, or video), read it and report it. False when none was due."""
        job = self.client.next_job(self.token, wait) or {}
        if job.get("channel"):
            result = self.read_channel(job["channel"])
            self.client.report_channel(self.token, result)
            log.debug("%s's page: %s", result["channel_id"], result["error"] or "read")
            return True
        if job.get("video"):
            result = self.check_video(job["video"])
            self.client.report_video(self.token, result)
            log.debug("%s on YouTube: %s", result["video_id"], result["error"] or result["verdict"])
            return True
        feed = job.get("feed")
        if not feed:
            return False
        result = self.read(feed)
        found = self.client.report(self.token, result)
        log.debug("%s (%s): %s, %d new", feed["channel_id"], feed["kind"], result["status"], found)
        return True

    def run(self) -> None:
        log.info("ta-feedwatch (feed reader) %s: asking the coordinator at %s", VERSION,
                 getattr(self.client, "base_url", "?"))
        while not self.stopping.is_set():
            touch_alive()
            try:
                if not self.token:
                    self.pair()
                    continue
                self.read_one()
                if self._down_since is not None:
                    log.info("The coordinator answers again")
                    self._down_since = None
            except Unauthorized as err:
                if self.token_from_env:
                    log.error("The coordinator refuses FEEDS_TOKEN (%s). Make a new one on its Devices page, "
                              "or take FEEDS_TOKEN out to pair instead.", err)
                    self.stopping.wait(60)
                else:
                    log.warning("The coordinator no longer knows this feed reader's token; pairing again")
                    self._forget_token()
            except CoordinatorError as err:
                if self._down_since is None:
                    log.warning("%s; trying again every 10 seconds", err)
                    self._down_since = time.monotonic()
                self.stopping.wait(10)
            except Exception:  # the loop must not die
                log.exception("unexpected error")
                self.stopping.wait(10)
        log.info("Stopped")

    def stop(self) -> None:
        self.stopping.set()


def _entries(entries: list[youtube.Entry]) -> list[dict]:
    return [{"video_id": e.video_id, "title": e.title, "published": e.published} for e in entries]


def touch_alive() -> None:
    try:
        with open(ALIVE_FILE, "a"):
            os.utime(ALIVE_FILE)
    except OSError:
        pass


def healthy(max_age: float = 120) -> bool:
    try:
        return time.time() - os.path.getmtime(ALIVE_FILE) < max_age
    except OSError:
        return False
