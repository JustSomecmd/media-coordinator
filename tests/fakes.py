"""A made-up TubeArchivist and a made-up YouTube, answering as the real ones do.

The TubeArchivist side follows its source (backend/, November 2026): paged lists with
"paginate", the admin-only download queue, the extract_download task that skips indexed,
queued, ignored, upcoming and live videos and raises a queued one to priority with autostart,
and Django's 400 page for a host name missing from TA_HOST.
"""

from __future__ import annotations

import itertools
import gzip
import json
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse, urlsplit
from xml.sax.saxutils import escape


class Clock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def make_feed(channel_id: str, entries: list[tuple[str, str, str]], name: str = "Channel") -> bytes:
    """An Atom feed shaped like YouTube's /feeds/videos.xml."""
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" '
        'xmlns:media="http://search.yahoo.com/mrss/" xmlns="http://www.w3.org/2005/Atom">\n'
        f' <link rel="self" href="http://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"/>\n'
        f' <id>yt:channel:{channel_id[2:]}</id>\n <yt:channelId>{channel_id[2:]}</yt:channelId>\n'
        f' <title>{escape(name)}</title>\n'
        f' <author>\n  <name>{escape(name)}</name>\n  <uri>https://www.youtube.com/channel/{channel_id}</uri>\n </author>\n'
        ' <published>2015-01-01T00:00:00+00:00</published>\n'
    ]
    for video_id, title, published in entries:
        parts.append(
            ' <entry>\n'
            f'  <id>yt:video:{video_id}</id>\n'
            f'  <yt:videoId>{video_id}</yt:videoId>\n'
            f'  <yt:channelId>{channel_id}</yt:channelId>\n'
            f'  <title>{escape(title)}</title>\n'
            f'  <link rel="alternate" href="https://www.youtube.com/watch?v={video_id}"/>\n'
            f'  <author>\n   <name>{escape(name)}</name>\n   <uri>https://www.youtube.com/channel/{channel_id}</uri>\n  </author>\n'
            f'  <published>{published}</published>\n'
            f'  <updated>{published}</updated>\n'
            '  <media:group>\n'
            f'   <media:title>{escape(title)}</media:title>\n'
            f'   <media:content url="https://www.youtube.com/v/{video_id}?version=3" type="application/x-shockwave-flash" width="640" height="390"/>\n'
            f'   <media:thumbnail url="https://i4.ytimg.com/vi/{video_id}/hqdefault.jpg" width="480" height="360"/>\n'
            '   <media:description></media:description>\n'
            '   <media:community>\n    <media:starRating count="10" average="5.00" min="1" max="5"/>\n'
            '    <media:statistics views="100"/>\n   </media:community>\n'
            '  </media:group>\n'
            ' </entry>\n')
    parts.append('</feed>\n')
    return "".join(parts).encode()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _acceptable(accept: str | None) -> bool:
    """DRF's DefaultContentNegotiation with JSONRenderer and BrowsableAPIRenderer: an Accept header
    has to allow application/json or text/html (a missing header allows anything)."""
    if not accept:
        return True
    for part in accept.split(","):
        kind = part.split(";")[0].strip().lower()
        if kind in ("*/*", "application/*", "application/json", "text/*", "text/html"):
            return True
    return False


class FakeTA:
    def __init__(self, token: str = "secret-token", page_size: int = 2):
        self.tokens = {token: True}          # token -> whether its user is an admin
        self.page_size = page_size
        self.allowed_hosts = {"127.0.0.1"}
        self.config = {"subscriptions": {"channel_size": 50, "live_channel_size": 50,
                                         "shorts_channel_size": 50, "auto_start": False}}
        self.channels: list[dict] = []
        self.videos: dict[str, dict] = {}
        self.progress_posts: list[tuple[str, float]] = []
        self.watched_posts: list[tuple[str, bool]] = []
        self.progress_cleared: list[str] = []      # DELETE /api/video/<id>/progress/
        self.queue: dict[str, dict] = {}
        self.tasks: dict[str, dict] = {}
        self.unavailable: set[str] = set()   # upcoming or live: the task adds nothing
        self.no_thumb: set[str] = set()      # in the library without a thumbnail file
        self.task_results: list[dict] = []  # /api/task/by-name/ (stored task results)
        self.started: list[str] = []         # POST /api/task/by-name/<name>/ (0.21.0)
        self.task_pending_reads = 0          # how many times a new task answers PENDING first
        self.playlists: list[dict] = []
        self.made_playlists = 0
        self.playlist_edits: list[tuple] = []
        self.reindexed: list[list[str]] = []   # each POST /api/refresh/'s video IDs
        self.reindexed_channels: list[list[str]] = []   # and its channel IDs
        self.reindex_queue: list[str] = []   # Redis's reindex:ta_video
        self.reindex_stops: dict[str, str] = {}   # video ID -> what stops the task there (its words), or
        #                                   "inactive" for an error TubeArchivist takes as removed
        self.reindex_auto = True             # False: a task stays running until run_reindex()
        self.reindex_running: dict | None = None
        self.cookie_valid = True
        self.clock = time.time
        self.result_window = 10_000          # Pagination.MAX_RESULTS
        self.calls: list[tuple[str, str, dict, object]] = []
        self.lock = threading.Lock()
        self._ids = itertools.count(1)
        self.requests: list[str] = []        # every path asked, in order
        self.server: _Server | None = None
        self.port: int | None = None

    # control

    def start(self, port: int = 0) -> "FakeTA":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                fake.requests.append(self.path)
                fake._handle(self, "GET")

            def do_POST(self):
                fake.requests.append(self.path)
                fake._handle(self, "POST")

            def do_DELETE(self):
                fake.requests.append(self.path)
                fake._handle(self, "DELETE")

        self.server = _Server(("127.0.0.1", port), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def add_channel(self, channel_id: str, name: str, *, overwrites: dict | None = None,
                    tabs: list[str] | None = None, active: bool = True) -> None:
        self.channels.append({
            "channel_id": channel_id, "channel_name": name, "channel_active": active,
            "channel_subscribed": True, "channel_overwrites": overwrites or {},
            "channel_tabs": tabs if tabs is not None else ["videos", "streams", "shorts"],
            "channel_last_refresh": "2026-11-29T00:00:00+00:00", "channel_subs": 1000,
        })

    def add_video(self, video_id: str, *, title: str | None = None, channel_id: str = "UCa",
                  channel_name: str = "A channel", published: str = "2026-01-01", active: bool = True,
                  playlists: tuple = (), watched: bool = False, duration: float = 600,
                  downloaded: int | None = None, size: int = 100_000_000) -> dict:
        video = {"youtube_id": video_id, "title": title or f"Title of {video_id}", "active": active,
                 "published": published, "channel": {"channel_id": channel_id, "channel_name": channel_name},
                 "playlist": list(playlists), "player": {"watched": watched, "duration": duration},
                 "vid_thumb_url": f"/media/thumb/video/{video_id}.jpg",
                 "date_downloaded": downloaded if downloaded is not None else 1_700_000_000,
                 "media_size": size}
        video["vid_last_refresh"] = datetime.fromtimestamp(video["date_downloaded"], timezone.utc).isoformat()
        self.videos[video_id] = video
        return video

    def add_playlist(self, playlist_id: str, name: str, kind: str = "custom") -> None:
        self.playlists.append({"playlist_id": playlist_id, "playlist_name": name, "playlist_type": kind,
                               "playlist_entries": []})

    def _custom_edit(self, playlist_id: str, body: dict) -> tuple[int, dict]:
        """PlaylistCustomApiView.post and YoutubePlaylist's add_video_to_playlist and move_video, as
        in TubeArchivist v0.6.0's playlist/src/index.py."""
        self.playlist_edits.append((playlist_id, body.get("action"), body.get("video_id")))
        playlist = next((p for p in self.playlists if p["playlist_id"] == playlist_id), None)
        if playlist is None:
            return 404, {"error": "playlist not found"}
        if playlist["playlist_type"] != "custom":
            return 400, {"error": f"playlist with ID {playlist_id} is not custom"}
        action, video_id = body.get("action"), body.get("video_id")
        entries = playlist["playlist_entries"]
        if action == "create":
            video = self.videos.get(video_id)
            if video is None:
                return 400, {"error": f"failed to add video {video_id} to playlist"}
            if not any(e["youtube_id"] == video_id for e in entries):
                entries.append({"youtube_id": video_id, "title": video.get("title"), "uploader": None,
                                "idx": len(entries), "downloaded": True})
                video.setdefault("playlist", []).append(playlist_id)
            return 200, playlist
        index = next((i for i, e in enumerate(entries) if e["youtube_id"] == video_id), -1)
        item = entries.pop(index)          # -1: the last one, as TubeArchivist does
        if action == "remove":
            video = self.videos.get(item["youtube_id"])
            if video and playlist_id in (video.get("playlist") or []):
                video["playlist"].remove(playlist_id)
        else:
            if index == -1:
                index = len(entries)
            if action == "up":
                index = max(0, index - 1)
            elif action == "down":
                index = min(len(entries), index + 1)
            elif action == "top":
                index = 0
            else:
                index = len(entries)
            entries.insert(index, item)
        for i, entry in enumerate(entries):
            entry["idx"] = i
        return 200, playlist

    def _page(self, items: list, query: dict) -> tuple[int, dict]:
        # common/src/index_generic.py's Pagination: no page past the 10,000th result
        page = int(query.get("page", 1) or 1)
        start = (max(page, 1) - 1) * self.page_size
        if start >= self.result_window:
            return 400, {"error": f"Page exceeds the {self.result_window}-result window."}
        data = items[start:start + min(self.page_size, self.result_window - start)]
        pages = -(-min(len(items), self.result_window) // self.page_size)
        return 200, {"data": data, "paginate": {
            "page_size": self.page_size, "page_from": start, "current_page": page,
            "last_page": pages if page < pages and pages > 1 else False,
            "total_hits": min(len(items), self.result_window), "max_hits": len(items) >= self.result_window,
            "prev_pages": None, "next_pages": [], "params": ""}}

    def start_reindex(self, ids: list[str]) -> str:
        """check_reindex in v0.6.1's task/tasks.py: the IDs into the queue (one already there goes to
        the end), then nothing more when one is running."""
        for video_id in ids:
            if video_id in self.reindex_queue:
                self.reindex_queue.remove(video_id)
            self.reindex_queue.append(video_id)
        task = {"task_id": f"reindex-{next(self._ids)}", "name": "check_reindex", "status": "PENDING",
                "result": None, "traceback": None, "date_done": "False"}
        self.task_results.append(task)
        if self.reindex_running is not None:
            self._end_reindex(task, "SUCCESS")
        else:
            self.reindex_running = task
            if self.reindex_auto:
                self.run_reindex()
        return task["task_id"]

    def _end_reindex(self, task: dict, status: str, result: str | None = None) -> None:
        task.update(status=status, result=result,
                    date_done=datetime.fromtimestamp(self.clock(), timezone.utc).isoformat())

    def run_reindex(self) -> None:
        """Reindex.reindex_all: each video out of the queue first, then read from YouTube."""
        task, self.reindex_running = self.reindex_running, None
        while self.reindex_queue and self.cookie_valid:
            video_id = self.reindex_queue.pop(0)
            video, stop = self.videos.get(video_id), self.reindex_stops.get(video_id)
            if stop == "inactive":
                video["active"] = False
            elif stop:
                self._end_reindex(task, "FAILURE", stop)
                return
            elif video is not None:
                video["active"] = True
                video["vid_last_refresh"] = datetime.fromtimestamp(int(self.clock()), timezone.utc).isoformat()
        self._end_reindex(task, "SUCCESS", "")

    def restart(self) -> None:
        """ta_startup: the reindex queue emptied, a running task marked FAILED."""
        self.reindex_queue.clear()
        if self.reindex_running is not None:
            self.reindex_running["status"] = "FAILED"
            self.reindex_running = None

    def finish_download(self, video_id: str) -> None:
        with self.lock:
            item = self.queue.pop(video_id)
            self.videos[video_id] = {"youtube_id": video_id, "title": item["title"]}

    def posts(self, path: str) -> list[tuple[str, str, dict, object]]:
        return [call for call in self.calls if call[0] == "POST" and call[1] == path]

    # answers

    def _send(self, handler, status: int, body, content_type: str = "application/json") -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        if status == 204:
            raw = b""
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    delay = 0.0   # seconds before each answer, to see slow work on the page

    def _handle(self, handler, method: str) -> None:
        if self.delay:
            time.sleep(self.delay)
        parsed = urlparse(handler.path)
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        body = None
        if method == "POST":
            length = int(handler.headers.get("Content-Length") or 0)
            body = json.loads(handler.rfile.read(length) or b"null")
        with self.lock:
            self.calls.append((method, parsed.path, query, body))
            host = (handler.headers.get("Host") or "").rsplit(":", 1)[0]
            if host not in self.allowed_hosts:
                self._send(handler, 400, b"<!doctype html>\n<html lang=\"en\">\n<head>\n  <title>Bad Request (400)</title>\n"
                           b"</head>\n<body>\n  <h1>Bad Request (400)</h1><p></p>\n</body>\n</html>\n", "text/html")
                return
            given = (handler.headers.get("Authorization") or "").removeprefix("Token ")
            if given not in self.tokens:
                self._send(handler, 401, {"detail": "Invalid token."})
                return
            if not _acceptable(handler.headers.get("Accept")):
                # Every TubeArchivist view is a DRF APIView, thumbnails included: its content
                # negotiation runs first and knows only JSON and HTML (v0.6.1, DRF 3.18.3).
                self._send(handler, 406, {"detail": "Could not satisfy the request Accept header."})
                return
            if parsed.path.startswith("/api/download/") and not self.tokens[given]:
                self._send(handler, 403, {"detail": "You do not have permission to perform this action."})
                return
            status, answer = self._route(method, parsed.path, query, body)
        self._send(handler, status, answer, "image/jpeg" if isinstance(answer, bytes) else "application/json")

    def _route(self, method, path, query, body):
        parts = [part for part in path.split("/") if part]
        if parts[:3] == ["media", "thumb", "video"] and len(parts) == 4 and parts[3].endswith(".jpg"):
            # TubeArchivist keeps a thumbnail for each video in its library (VideoThumbView)
            video_id = parts[3][:-4]
            if video_id in self.videos and video_id not in self.no_thumb:
                return 200, JPEG
            return 404, {"error": "file not found"}
        if path == "/api/task/by-name/" and method == "GET":
            return 200, list(self.task_results)
        if len(parts) == 4 and parts[:2] == ["api", "video"] and parts[3] == "progress" and method == "POST":
            # VideoProgressView: a place over 5 seconds is kept; past calc_is_watched it's marked watched
            video = self.videos.get(parts[2])
            if video is None:
                return 404, {"error": "video not found"}
            position = float((body or {}).get("position") or 0)
            self.progress_posts.append((parts[2], position))
            player = video.setdefault("player", {"watched": False, "duration": video.get("duration", 0)})
            if not player["watched"] and ta_watched(player.get("duration") or 0, position):
                player["watched"] = True
            if position > 5:
                player["position"] = position
            return 200, {"youtube_id": parts[2], "position": position, "watched": player["watched"]}
        if len(parts) == 4 and parts[:2] == ["api", "video"] and parts[3] == "progress" and method == "DELETE":
            self.progress_cleared.append(parts[2])
            (self.videos.get(parts[2], {}).get("player") or {}).pop("position", None)
            return 204, None
        if path == "/api/watched/" and method == "POST":
            video = self.videos.get((body or {}).get("id"))
            if video is None:
                return 400, {"error": "not found"}
            self.watched_posts.append((body["id"], body["is_watched"]))
            player = video.setdefault("player", {"watched": False, "duration": video.get("duration", 0)})
            player["watched"] = bool(body["is_watched"])
            player.pop("position", None)
            return 200, body
        if path == "/api/ping/":
            return 200, {"response": "pong", "user": 1, "version": "v0.6.0", "ta_update": None}
        if path == "/api/appsettings/config/":
            return 200, self.config
        if path == "/api/channel/" and method == "GET":
            subscribed = [c for c in self.channels if c["channel_subscribed"]] if query.get("filter") == "subscribed" else self.channels
            page = int(query.get("page", 1))
            start = (page - 1) * self.page_size
            data = subscribed[start:start + self.page_size]
            pages = -(-len(subscribed) // self.page_size)
            return 200, {"data": data, "paginate": {
                "page_size": self.page_size, "page_from": start, "current_page": page,
                "last_page": pages if page < pages and pages > 1 else False,
                "total_hits": len(subscribed), "max_hits": False, "prev_pages": None, "next_pages": [], "params": ""}}
        if path == "/api/video/" and method == "GET":
            # VideoApiListView with QueryBuilder: channel, playlist, watch, sort, order
            items = list(self.videos.values())
            if query.get("channel"):
                items = [v for v in items if (v.get("channel") or {}).get("channel_id") == query["channel"]]
            if query.get("playlist"):
                items = [v for v in items if query["playlist"] in (v.get("playlist") or [])]
            if query.get("watch") in ("watched", "unwatched"):
                want = query["watch"] == "watched"
                items = [v for v in items if bool((v.get("player") or {}).get("watched")) == want]
            if query.get("sort") == "published":
                items.sort(key=lambda v: v.get("published") or "", reverse=query.get("order") != "asc")
            elif query.get("sort") == "downloaded":       # SortEnum.DOWNLOADED: date_downloaded
                items.sort(key=lambda v: v.get("date_downloaded") or 0, reverse=query.get("order") != "asc")
            return self._page(items, query)
        if path == "/api/refresh/" and method == "POST":
            if (body or {}).get("video") is not None:
                self.reindexed.append(list(body["video"]))
                return 200, {"message": "reindex task started", "task_id": self.start_reindex(body["video"])}
            if (body or {}).get("channel"):
                self.reindexed_channels.append(list(body["channel"]))
            return 200, {"task_id": f"reindex-{len(self.reindexed)}", "status": "PENDING"}
        if path == "/api/stats/video/":
            inactive = [v for v in self.videos.values() if v.get("active") is False]
            answer = {"doc_count": len(self.videos)}
            if inactive:
                answer["active_false"] = {"doc_count": len(inactive)}
            if len(inactive) < len(self.videos):
                answer["active_true"] = {"doc_count": len(self.videos) - len(inactive)}
            return 200, answer
        if path == "/api/search/":
            words = (query.get("query") or "").lower().split()
            found = []
            if words[:2] == ["video:", "active:no"]:
                found = [{**v, "_index": "ta_video", "_score": 1.0}
                         for v in self.videos.values() if v.get("active") is False][:30]
            return 200, {"results": {"video_results": found, "channel_results": [], "playlist_results": [],
                                     "fulltext_results": []}, "queryType": "video"}
        if path == "/api/playlist/" and method == "GET":
            items = [p for p in self.playlists if not query.get("type") or p["playlist_type"] == query["type"]]
            return self._page(items, query)
        if parts[:2] == ["api", "playlist"] and len(parts) == 3 and method == "GET":
            found = next((p for p in self.playlists if p["playlist_id"] == parts[2]), None)
            return (200, found) if found else (404, {"error": "playlist not found"})
        if parts[:2] == ["api", "playlist"] and len(parts) == 3 and method == "DELETE":
            # PlaylistApiView.delete with delete_videos=false: delete_metadata, the videos stay
            found = next((p for p in self.playlists if p["playlist_id"] == parts[2]), None)
            if found:
                for entry in found["playlist_entries"]:
                    video = self.videos.get(entry["youtube_id"])
                    if video and parts[2] in (video.get("playlist") or []):
                        video["playlist"].remove(parts[2])
                self.playlists.remove(found)
            return 204, None
        if path == "/api/playlist/custom/" and method == "POST":
            # PlaylistCustomApiListView.post: YoutubePlaylist.create(name)
            self.made_playlists += 1
            playlist = {"playlist_id": f"TA_playlist_{self.made_playlists:08d}", "playlist_active": False,
                        "playlist_name": (body or {}).get("playlist_name"), "playlist_entries": [],
                        "playlist_type": "custom", "playlist_channel": None, "playlist_channel_id": None,
                        "playlist_subscribed": False, "playlist_sort_order": "top"}
            self.playlists.append(playlist)
            return 200, playlist
        if parts[:3] == ["api", "playlist", "custom"] and len(parts) == 4 and method == "POST":
            return self._custom_edit(parts[3], body or {})
        if parts[:2] == ["api", "video"] and len(parts) == 3:
            video = self.videos.get(parts[2])
            return (200, video) if video else (404, {"error": "video not found"})
        if parts[:2] == ["api", "download"] and len(parts) == 3:
            video_id = parts[2]
            item = self.queue.get(video_id)
            if method == "GET":
                return (200, item) if item else (404, {"error": "Download item not found"})
            if not item:
                return 404, {"error": "Download item not found"}
            if body["status"] == "priority":
                item.update(status="pending", auto_start=True, message=None)
            else:
                item["status"] = body["status"]
            return 200, body
        if parts[:3] == ["api", "task", "by-name"] and len(parts) == 4 and method == "POST":
            if parts[3] not in ("download_pending", "update_subscribed", "run_backup", "thumbnail_check",
                                "resync_metadata"):   # TASK_CONFIG's api_start
                return 404, {"error": "can not start task through this endpoint"}
            self.started.append(parts[3])
            return 200, {"task_id": f"task-{next(self._ids)}", "status": "PENDING", "task_name": parts[3]}
        if path == "/api/download/" and method == "GET":
            items = [item for item in self.queue.values() if item["status"] == query.get("filter", item["status"])]
            if query.get("error") in ("true", "false"):   # DownloadListQuerySerializer's error
                items = [i for i in items if bool(i.get("message")) == (query["error"] == "true")]
            return 200, {"data": items, "paginate": {"total_hits": len(items), "last_page": False}}
        if path == "/api/download/" and method == "POST":
            autostart = query.get("autostart") == "true"
            added = 0
            for entry in body["data"]:
                ref = entry["youtube_id"]
                video_id = ref.rsplit("/", 1)[-1].split("=")[-1]
                kind = "shorts" if "/shorts/" in ref else "videos"
                if video_id in self.videos:
                    continue
                if video_id in self.queue:
                    if autostart and self.queue[video_id]["status"] == "pending":
                        self.queue[video_id]["auto_start"] = True
                    continue
                if video_id in self.unavailable:
                    continue
                self.queue[video_id] = {"youtube_id": video_id, "status": "pending", "auto_start": autostart,
                                        "title": f"Title of {video_id}", "vid_type": kind, "channel_id": "UC",
                                        "channel_name": "x", "channel_indexed": True, "duration": "1:00",
                                        "published": None, "timestamp": 0, "vid_thumb_url": None}
                added += 1
            task_id = f"task-{next(self._ids)}"
            self.tasks[task_id] = {"status": "SUCCESS", "result": f"added {added} Videos to Queue" if added else None,
                                   "pending_reads": self.task_pending_reads, "name": "extract_download",
                                   "traceback": None, "date_done": "2026-11-30T00:00:00"}
            return 200, {"message": "add to queue task started", "task_id": task_id}
        if parts[:3] == ["api", "task", "by-id"] and len(parts) == 4:
            task = self.tasks.get(parts[3])
            if not task:
                return 404, {"error": "task ID not found"}
            if task["pending_reads"] > 0:
                task["pending_reads"] -= 1
                return 200, {**task, "status": "PENDING", "result": None}
            return 200, task
        return 404, {"error": "not found"}


# A video's playabilityStatus, recorded (NewPipeExtractor's youtubestreamextractordefault/notavailable).
GONE = {"status": "ERROR", "reason": "This video is unavailable"}
PRIVATE = {"status": "LOGIN_REQUIRED", "reason": "Please sign in",
           "messages": ["This is a private video. Please sign in to verify that you may see it."]}
MEMBERS = {"status": "UNPLAYABLE", "details": True,
           "reason": "This video is available to this channel's members on level: Magnificent Members (or any higher "
                     "level). Join this YouTube channel from your computer or mobile app."}
PREMIUM = {"status": "UNPLAYABLE", "reason": "This video is only available to Music Premium members", "details": True}
FOR_KIDS = {"status": "UNPLAYABLE", "reason": "This video is not available", "details": True}
# By yt-dlp's and NewPipeExtractor's code, not recorded.
BOT = {"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm you\u2019re not a bot"}
THERE = {"status": "OK"}


class FakeYouTube:
    def __init__(self):
        self.feeds: dict[str, tuple[int, bytes]] = {}   # "channel_id=UC..." or "playlist_id=UULF..." -> answer
        # Channel ID -> what its page shows: {"subscribers": "2.51M", "videos": "117"} (either may be
        # left out) with "about", {"gone": "YouTube's words"}, or {"status": 429}.
        self.channels: dict[str, dict] = {}
        # (0.31.0) Video ID -> its playabilityStatus, for both clients or as {"VISIONOS": ..., "WEB": ...};
        # one that isn't here doesn't exist.
        self.videos: dict[str, dict] = {}
        self.players: list[tuple[str, str]] = []        # (client, video ID) of what was asked of /player
        self.browses: list[dict] = []                   # the bodies of what was asked of /youtubei/v1/browse
        self.requests: list[str] = []
        self.server: _Server | None = None

    def start(self) -> "FakeYouTube":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                fake.requests.append(self.path)
                call = urlparse(self.path).path.removeprefix("/youtubei/v1/")
                if call == "player":
                    status, answer = fake.player(body)
                elif call == "visitor_id":
                    client = body["context"]["client"]["clientName"]
                    status, answer = 200, {"responseContext": {"visitorData": f"visitor-{client}"}}
                else:
                    fake.browses.append(body)
                    status, answer = fake.browse(body) if call == "browse" else (404, {})
                data = gzip.compress(answer if isinstance(answer, bytes) else json.dumps(answer).encode())
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=UTF-8")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                parsed = urlparse(self.path)
                query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
                fake.requests.append(self.path)
                if parsed.path == "/feeds/videos.xml":
                    key = "&".join(f"{k}={v}" for k, v in query.items())
                    status, body = fake.feeds.get(key, (404, b"<!DOCTYPE html><html><body>404</body></html>"))
                    self.send_response(status)
                    self.send_header("Content-Type", "text/xml; charset=UTF-8" if status == 200 else "text/html")
                else:
                    status, body = 404, b""
                    self.send_response(404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = _Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def browse(self, body: dict) -> tuple[int, dict | bytes]:
        """As YouTube answers, by the answers recorded in NewPipeExtractor's tests (October 2026) and,
        for the About panel, the fields YouTube.js reads."""
        context = {"visitorData": "a-visitor"}
        if "continuation" in body:
            channel = self.channels.get(body["continuation"].removeprefix("about-"), {})
            if "about" not in channel:
                return 400, {"error": {"code": 400}}
            return 200, {"responseContext": context, "onResponseReceivedEndpoints": [{"appendContinuationItemsAction": {
                "continuationItems": [{"aboutChannelRenderer": {"metadata": {"aboutChannelViewModel": {
                    "description": "9 videos", "subscriberCountText": channel.get("subscribers", "") + " subscribers",
                    "channelId": body["continuation"].removeprefix("about-"), **channel["about"]}}}}]}}]}
        channel_id = body.get("browseId")
        channel = self.channels.get(channel_id)
        if channel is None or "gone" in channel:
            words = channel["gone"] if channel else "This channel does not exist."
            return 200, {"responseContext": context, "header": {"c4TabbedHeaderRenderer": {}}, "alerts": [
                {"alertRenderer": {"type": "ERROR", "text": {"simpleText": words}}}]}
        if "status" in channel:
            return channel["status"], {"error": {"code": channel["status"]}}
        if "raw" in channel:
            return 200, channel["raw"]
        parts = []
        if "subscribers" in channel:
            parts.append({"text": {"content": f"{channel['subscribers']} subscribers"},
                          "accessibilityLabel": f"{channel['subscribers']} subscribers"})
        if "videos" in channel:
            parts.append({"text": {"content": f"{channel['videos']} videos"}})
        token = {"continuationCommand": {"token": "about-" + channel_id, "request": "CONTINUATION_REQUEST_TYPE_BROWSE"}}
        return 200, {
            "responseContext": context, "contents": {"twoColumnBrowseResultsRenderer": {"tabs": []}},
            "metadata": {"channelMetadataRenderer": {"externalId": channel.get("owner", channel_id)}},
            "header": {"pageHeaderRenderer": {"pageTitle": "100M subscribers", "content": {"pageHeaderViewModel": {
                "title": {"dynamicTextViewModel": {"text": {"content": "100M subscribers"}}},
                "metadata": {"contentMetadataViewModel": {"metadataRows": [
                    {"metadataParts": [{"text": {"content": "@handle"}}]}, {"metadataParts": parts}]}},
                "description": {"descriptionPreviewViewModel": {
                    "description": {"content": "5 videos"},
                    "rendererContext": {"commandContext": {"onTap": {"innertubeCommand": {
                        "showEngagementPanelEndpoint": {"continuationEndpoint": token}}}}}}}}}}}}

    def player(self, body: dict) -> tuple[int, dict]:
        """As YouTube answers, by the answers recorded in NewPipeExtractor's tests (December 2026): 200 for a
        video that's gone too, and `videoDetails` only for one that exists."""
        client, video_id = body["context"]["client"], body["videoId"]
        name = client["clientName"]
        assert client.get("visitorData") == f"visitor-{name}", "asked without a visitor's ID"
        self.players.append((name, video_id))
        play = self.videos.get(video_id, GONE)
        play = play.get(name, GONE) if "status" not in play else play
        if isinstance(play["status"], int):
            return play["status"], {"error": {"code": play["status"]}}
        answer = {"responseContext": {}, "playabilityStatus": {k: v for k, v in play.items() if k != "details"}}
        if play.get("details", play["status"] == "OK"):
            answer["videoDetails"] = {"videoId": video_id}
        return 200, answer

    def set_feed(self, channel_id: str, kind: str, entries: list[tuple[str, str, str]], status: int = 200) -> None:
        prefixes = {"videos": "UULF", "shorts": "UUSH", "streams": "UULV"}
        key = f"channel_id={channel_id}" if kind == "all" else f"playlist_id={prefixes[kind]}{channel_id[2:]}"
        self.feeds[key] = (status, make_feed(channel_id, entries))

    def fail_feed(self, channel_id: str, kind: str, status: int = 404) -> None:
        prefixes = {"videos": "UULF", "shorts": "UUSH", "streams": "UULV"}
        key = f"channel_id={channel_id}" if kind == "all" else f"playlist_id={prefixes[kind]}{channel_id[2:]}"
        self.feeds[key] = (status, b"<!DOCTYPE html><html><body>Error 404 (Not Found)</body></html>")


JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + bytes(64) + b"\xff\xd9"   # enough of a JPEG to pass as one


def ta_watched(duration: float, position: float) -> bool:
    """TubeArchivist's calc_is_watched (common/src/helper.py)."""
    if not duration or duration <= 0:
        return False
    threshold = 0.5 if duration < 60 else (1 - 180 / duration if duration > 900 else 0.9)
    return position >= duration * threshold


class _JsonFake:
    """A small JSON server: subclasses answer route(method, path, query, body, headers)."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict, object, dict]] = []
        self.lock = threading.Lock()
        self.server: _Server | None = None
        self.port: int | None = None

    def start(self) -> "_JsonFake":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _go(self, method):
                parsed = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw) if raw else None
                except ValueError:
                    body = raw
                headers = {k.lower(): v for k, v in self.headers.items()}
                with fake.lock:
                    fake.calls.append((method, parsed.path, query, body, headers))
                status, answer = fake.route(method, parsed.path, query, body, headers)
                data = b"" if answer is None else json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._go("GET")

            def do_POST(self):
                self._go("POST")

            def do_PUT(self):
                self._go("PUT")

            def do_DELETE(self):
                self._go("DELETE")

        self.server = _Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def posts(self, path: str) -> list:
        with self.lock:
            return [call for call in self.calls if call[0] == "POST" and call[1] == path]

    def route(self, method, path, query, body, headers):
        return 404, {"error": "not found"}


class FakeArchiver(_JsonFake):
    """The archiver's parts the coordinator uses: ping, status, events after an ID, and seen."""

    def __init__(self, token: str = "arch-token", features: list[str] | None = None):
        super().__init__()
        self.token = token
        self.features = features if features is not None else ["event_ids", "coordinator_token"]
        self.events: list[dict] = []
        self.archive: dict[int, dict] = {}
        self.progress_items: list[dict] = []     # what GET /api/progress?since= gives, oldest first
        self.saves: list[tuple[int, dict]] = []  # PUT /api/progress/{post}
        self.progress_by_post: dict[int, dict] = {}  # GET /api/progress/{post}       # post ID -> Post, as GET /api/posts/{id} gives it

    def add_post(self, post_id: int, item_id: int, version: str, *, youtube_id: str | None = None,
                 archived: bool = False, handed_over: dict | None = None, show: str = "riptide",
                 title: str = "Episode") -> None:
        video = None
        if archived:
            video = {"post_id": post_id, "jellyfin_path": f"/media/jrwi/Show/E [jrwi-{post_id}].mp4"}
        elif youtube_id and not handed_over:
            video = {"post_id": post_id, "youtube_id": youtube_id}
        self.archive[post_id] = {"id": post_id, "item_id": item_id, "version": version, "video": video,
                               "handed_over": handed_over, "show": show, "title": title}

    def route(self, method, path, query, body, headers):
        if path == "/api/ping":
            return 200, {"name": "jrwi-archiver", "version": "0.16.0", "contract": "0.34", "features": self.features}
        if headers.get("authorization") != f"Token {self.token}":
            return 401, {"error": "Sign in again", "code": "bad_token"}
        if path == "/api/status":
            return 200, {"ok": True}
        parts = [p for p in path.split("/") if p]
        if path == "/api/progress" and method == "GET":
            since = query.get("since") or ""
            items = [i for i in self.progress_items if i["updated_at"] >= since]
            limit = int(query.get("limit") or 200)
            return 200, {"items": items[:limit], "more": len(items) > limit,
                         "next_since": items[:limit][-1]["updated_at"] if items else since}
        if parts[:2] == ["api", "progress"] and len(parts) == 3 and method == "GET":
            place = self.progress_by_post.get(int(parts[2]))
            return (200, place) if place else (404, {"error": "not found"})
        if parts[:2] == ["api", "progress"] and len(parts) == 3 and method == "PUT":
            self.saves.append((int(parts[2]), dict(body or {})))
            return 200, {"post_id": int(parts[2]), **(body or {})}
        if path == "/api/posts":
            posts = sorted(self.archive.values(), key=lambda p: p["id"])
            if query.get("youtube_id"):
                wanted = query["youtube_id"]
                posts = [p for p in posts if (p["video"] or {}).get("youtube_id") == wanted
                         or (p["handed_over"] or {}).get("youtube_id") == wanted]
            size = int(query.get("page_size") or 50)
            page = int(query.get("page") or 1)
            return 200, {"items": posts[(page - 1) * size:page * size], "page": page, "page_size": size,
                         "total": len(posts)}
        if parts[:2] == ["api", "posts"] and len(parts) == 3:
            post = self.archive.get(int(parts[2]))
            return (200, post) if post else (404, {"error": "not found"})
        if parts[:2] == ["api", "items"] and len(parts) == 3:
            post = self.archive.get(int(parts[2]))
            if not post:
                return 404, {"error": "not found"}
            versions = [{"post_id": p["id"], "version": p["version"]} for p in self.archive.values()
                        if p["item_id"] == post["item_id"]]
            return 200, {"id": post["item_id"], "versions": versions}
        if path == "/api/events":
            after = int(query.get("after") or 0)
            return 200, {"events": [e for e in self.events if e["id"] > after][:1000]}
        if path == "/api/tubearchivist/seen" and method == "POST":
            if "ta_seen" not in self.features:
                return 404, {"error": "not found"}
            videos = (body or {}).get("videos") or []
            return 202, {"queued": len(videos), "check_running": False}
        return 404, {"error": "not found"}


class FakeJellyfin(_JsonFake):
    """Jellyfin's sign-in, items and Media/Updated over HTTP, and its live connection (a
    WebSocket on /socket, on a second port) that sends what push() is given."""

    def __init__(self, username: str = "coord", password: str = "pw"):
        super().__init__()
        self.username, self.password = username, password
        self.tokens: set[str] = set()
        self.items: dict[str, dict] = {}
        self.sockets: list = []
        self.socket_headers: list[dict] = []
        self.received: list[dict] = []
        self.user_data: dict[str, dict] = {}
        self.plugins: dict[str, dict] = {}   # plugin GUID -> its configuration
        self.states: dict[str, dict] = {}    # item -> the user's data, as GET /Items gives it
        self.admin = False                   # whether the signed-in user is an administrator
        self.display_prefs: dict[tuple, dict] = {}   # (id, user, client) -> DisplayPreferencesDto
        self.prefs_posts: list[dict] = []
        self.ws_server = None

    def start(self) -> "FakeJellyfin":
        super().start()
        from websockets.sync.server import serve

        def handler(ws):
            auth = ws.request.headers.get("Authorization") or ""
            self.socket_headers.append({"Authorization": auth})
            if not any(f'Token="{t}"' in auth for t in self.tokens):
                ws.close(4401, "unauthorized")
                return
            with self.lock:
                self.sockets.append(ws)
            try:
                for raw in ws:
                    self.received.append(json.loads(raw))
            except Exception:  # noqa: BLE001
                pass

        self.ws_server = serve(handler, "127.0.0.1", 0)
        threading.Thread(target=self.ws_server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self.ws_server:
            self.ws_server.shutdown()
        super().stop()

    @property
    def socket_port(self) -> int:
        return self.ws_server.socket.getsockname()[1]

    def add_item(self, item_id: str, name: str, created: str = "2026-11-01T00:00:00Z", kind: str = "Episode",
                 **extra) -> None:
        self.items[item_id] = {"Id": item_id, "Name": name, "Type": kind, "DateCreated": created,
                               "IsFolder": kind == "Series", "Path": f"/media/{name}.mkv", **extra}

    def state_of(self, item_id: str) -> dict:
        return {"PlaybackPositionTicks": 0, "Played": False, **self.states.get(item_id, {})}

    def push(self, message: dict) -> None:
        with self.lock:
            sockets = list(self.sockets)
        for ws in sockets:
            try:
                ws.send(json.dumps(message))
            except Exception:  # noqa: BLE001
                pass

    def route(self, method, path, query, body, headers):
        if path == "/System/Info/Public":
            return 200, {"Version": "10.11.4", "ServerName": "media"}
        if path == "/Users/AuthenticateByName" and method == "POST":
            if (body or {}).get("Username") == self.username and (body or {}).get("Pw") == self.password:
                token = f"jf-token-{len(self.tokens) + 1}"
                self.tokens.add(token)
                return 200, {"AccessToken": token, "User": {"Id": "user-1", "Name": self.username,
                                                            "Policy": {"IsAdministrator": False}}}
            return 401, None
        auth = headers.get("authorization") or ""
        if not any(f'Token="{t}"' in auth for t in self.tokens):
            return 401, None
        if path == "/Items":
            if query.get("ids"):
                wanted = query["ids"].split(",")
                return 200, {"Items": [{**self.items[i], "UserData": self.state_of(i)}
                                       for i in wanted if i in self.items]}
            types = (query.get("includeItemTypes") or "").split(",")
            items = [i for i in self.items.values() if not types[0] or i["Type"] in types]
            if query.get("sortBy") == "DateCreated":
                items.sort(key=lambda i: i["DateCreated"], reverse=True)
            else:
                items.sort(key=lambda i: (i["Name"], i["Id"]))
            start = int(query.get("startIndex") or 0)
            return 200, {"Items": items[start:start + int(query.get("limit") or 100)], "TotalRecordCount": len(items)}
        if path == "/Library/Media/Updated" and method == "POST":
            return 204, None
        if path.startswith("/Plugins/") and path.endswith("/Configuration") and method == "GET":
            # PluginsController is RequiresElevation: plugin settings are for administrators only
            if not self.admin:
                return 403, None
            plugin = self.plugins.get(path.split("/")[2])
            return (200, plugin) if plugin is not None else (404, None)
        if path.startswith("/DisplayPreferences/"):
            # DisplayPreferencesController: per user, ID and client; a POST replaces the custom prefs
            key = (path.split("/")[2], query.get("userId"), query.get("client"))
            if method == "GET":
                held = self.display_prefs.get(key) or {"Id": key[0], "CustomPrefs": {}, "Client": key[2],
                                                       "SortBy": "SortName", "ShowBackdrop": True}
                return 200, json.loads(json.dumps(held))
            if method == "POST":
                self.display_prefs[key] = body
                self.prefs_posts.append(body)
                return 204, None
        if path.startswith("/UserItems/") and path.endswith("/UserData") and method == "POST":
            item_id = path.split("/")[2]
            if item_id not in self.items:
                return 404, None
            self.user_data[item_id] = dict(body or {})
            self.states[item_id] = {k: (body or {}).get(k) for k in ("PlaybackPositionTicks", "Played",
                                                                     "LastPlayedDate")}
            return 200, {**(body or {}), "ItemId": item_id}
        return 404, None


class FakeGluetun:
    """Gluetun's control server (v3.41, with an API key role): GET and PUT /v1/vpn/status and
    GET /v1/publicip/ip. Each start of the VPN takes the next address from `addresses`."""

    def __init__(self, key: str = "gluetun-key", addresses: list[str] | None = None):
        self.key = key
        self.addresses = list(addresses or ["203.0.113.1", "203.0.113.2", "203.0.113.3", "203.0.113.4"])
        self.address = self.addresses.pop(0)
        self.status = "running"
        self.calls: list[tuple[str, str, object]] = []
        self.lock = threading.Lock()

    def start(self, port: int = 0) -> "FakeGluetun":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def handle_any(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"null") if length else None
                with fake.lock:
                    fake.calls.append((method, self.path, body))
                    if self.headers.get("X-API-Key") != fake.key:
                        self.answer(401, {"error": "unauthorized"})
                        return
                    if self.path == "/v1/vpn/status" and method == "GET":
                        self.answer(200, {"status": fake.status})
                    elif self.path == "/v1/vpn/status" and method == "PUT":
                        if body == {"status": "running"} and fake.status != "running":
                            fake.address = fake.addresses.pop(0) if fake.addresses else fake.address
                        fake.status = body["status"]
                        self.answer(200, {"outcome": body["status"]})
                    elif self.path == "/v1/publicip/ip" and method == "GET":
                        running = fake.status == "running"
                        self.answer(200, {"public_ip": fake.address if running else "",
                                          "country": "Sweden" if running else "",
                                          "city": "Stockholm" if running else ""})
                    else:
                        self.answer(404, {"error": "not found"})

            def do_GET(self):
                self.handle_any("GET")

            def do_PUT(self):
                self.handle_any("PUT")

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
