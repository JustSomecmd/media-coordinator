"""TubeArchivist's API, as far as the watcher uses it.

Checked against TubeArchivist's source (backend/, November 2026):
- Auth is Django REST framework's TokenAuthentication: "Authorization: Token <key>".
- Lists answer {"data": [...], "paginate": {"total_hits": n, ...}}, a page at a time (?page=N),
  as many per page as the token's user has set (25 unless changed).
- The download queue (/api/download/) is admin only, so the token must be an admin's.
- POST /api/download/?autostart=true starts an "extract_download" task and answers its task_id.
  The task skips videos already indexed, queued or ignored, and upcoming or live videos;
  for a video already queued it raises it to priority instead. Its result is
  "added N Videos to Queue", or None when it added nothing.
"""

from __future__ import annotations

import json
import socket
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from . import VERSION

MAX_BODY = 10 * 1024 * 1024


class TAError(Exception):
    """TubeArchivist answered, but not with what was asked for."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class TAUnreachable(TAError):
    """TubeArchivist didn't answer at all."""


class TANoToken(TAError):
    """There's no token to ask with yet."""


def _error_text(body: Any) -> str:
    if isinstance(body, dict):
        for key in ("error", "message", "detail"):
            if body.get(key):
                return str(body[key])
    return ""


NO_TOKEN = "No TubeArchivist token yet: add it in Settings"


class TubeArchivist:
    def __init__(self, base_url: str, token: str | None | Callable[[], str | None], timeout: float = 30):
        """`token` can be a function, so a token changed on the Settings page is used at once."""
        self.base_url = base_url.rstrip("/")
        self._token = token if callable(token) else (lambda: token)
        self.timeout = timeout

    def has_token(self) -> bool:
        return bool(self._token())

    def _request(self, method: str, path: str, query: dict | None = None,
                 body: Any = None) -> tuple[int, Any]:
        status, raw, _ = self._exchange(method, path, query, body)
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = None
        return status, parsed

    def _exchange(self, method: str, path: str, query: dict | None = None, body: Any = None,
                  accept: str = "application/json") -> tuple[int, bytes, str]:
        url = self.base_url + path
        if query:
            url += "?" + urlencode(query)
        token = self._token()
        if not token:
            raise TANoToken(NO_TOKEN)
        headers = {
            "Authorization": f"Token {token}",
            "Accept": accept,
            "User-Agent": f"media-coordinator/{VERSION}",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                status, raw = response.status, response.read(MAX_BODY)
                content_type = response.headers.get("Content-Type") or ""
        except HTTPError as err:
            status, raw = err.code, err.read(MAX_BODY)
            content_type = (err.headers.get("Content-Type") if err.headers else None) or ""
        except (URLError, socket.timeout, ConnectionError, OSError) as err:
            reason = getattr(err, "reason", err)
            raise TAUnreachable(f"TubeArchivist can't be reached at {self.base_url}: {reason}") from err
        if status == 400 and b"Bad Request" in raw[:400] and "json" not in content_type:
            raise TAError("TubeArchivist refused the address it was asked at: add this host name "
                          "to TA_HOST in TubeArchivist's environment", status)
        if status == 401:
            raise TAError("TubeArchivist refused the token (401): add the current one in Settings", status)
        if status == 403:
            raise TAError("TubeArchivist says this token may not do that (403): "
                          "the token must belong to an admin", status)
        return status, raw, content_type

    def _expect(self, status: int, body: Any, what: str, ok=(200,)) -> Any:
        if status not in ok:
            detail = _error_text(body)
            raise TAError(f"{what}: TubeArchivist answered {status}" + (f" ({detail})" if detail else ""), status)
        return body

    # -- what the watcher asks ----------------------------------------------------------

    def ping(self) -> dict:
        status, body = self._request("GET", "/api/ping/")
        return self._expect(status, body, "ping") or {}

    def check_admin(self) -> None:
        """The download queue is admin only, so listing it says whether the token is an admin's."""
        status, body = self._request("GET", "/api/download/", {"filter": "pending", "page": 1})
        self._expect(status, body, "reading the download queue")

    def app_config(self) -> dict:
        status, body = self._request("GET", "/api/appsettings/config/")
        return self._expect(status, body, "reading TubeArchivist's settings") or {}

    def subscribed_channels(self, max_pages: int = 400) -> list[dict]:
        channels: list[dict] = []
        page = 1
        while page <= max_pages:
            status, body = self._request("GET", "/api/channel/", {"filter": "subscribed", "page": page})
            if status == 404:
                break
            body = self._expect(status, body, "listing subscribed channels") or {}
            data = body.get("data") or []
            channels.extend(data)
            paginate = body.get("paginate") or {}
            total = paginate.get("total_hits")
            if not data:
                break
            if total is not None:
                if len(channels) >= total:
                    break
            elif not paginate.get("last_page"):
                break
            page += 1
        return channels

    def video(self, video_id: str) -> dict | None:
        status, body = self._request("GET", f"/api/video/{quote(video_id)}/")
        if status == 404:
            return None
        return self._expect(status, body, "looking up a video")

    def playlist(self, playlist_id: str) -> dict | None:
        """(0.23.0) GET /api/playlist/<id>/ (PlaylistApiView): the playlist with its
        `playlist_entries` (`youtube_id`, `idx`, `downloaded`, ...) in the playlist's order; None
        when TubeArchivist hasn't got it."""
        status, body = self._request("GET", f"/api/playlist/{quote(playlist_id)}/")
        if status == 404:
            return None
        return self._expect(status, body, "looking up a playlist")

    def create_playlist(self, name: str) -> dict:
        """(0.24.0) POST /api/playlist/custom/ (PlaylistCustomApiListView): a new, empty custom
        playlist named so; TubeArchivist gives it the ID `TA_playlist_<uuid>`."""
        status, body = self._request("POST", "/api/playlist/custom/", body={"playlist_name": name})
        return self._expect(status, body, "making a playlist") or {}

    def edit_playlist(self, playlist_id: str, action: str, video_id: str) -> dict:
        """(0.24.0) POST /api/playlist/custom/<id>/ (PlaylistCustomApiView) with an `action`:
        `create` adds the video at the end (nothing when it's in already; 400 when TubeArchivist
        hasn't the video), `remove` takes it out, `top` and `bottom` move it to either end. (`up`
        and `down` skip watched videos when the token's user hides them, so they aren't used.) A
        video not in the playlist moves or removes the playlist's last one instead
        (`get_video_index` gives -1), so callers check first. Answers the playlist as it is."""
        status, body = self._request("POST", f"/api/playlist/custom/{quote(playlist_id)}/",
                                     body={"action": action, "video_id": video_id})
        return self._expect(status, body, f"changing a playlist ({action})") or {}

    def delete_playlist(self, playlist_id: str) -> None:
        """(0.24.0) DELETE /api/playlist/<id>/?delete_videos=false: the playlist goes, its videos stay."""
        status, body = self._request("DELETE", f"/api/playlist/{quote(playlist_id)}/", {"delete_videos": "false"})
        self._expect(status, body, "deleting a playlist", ok=(200, 204, 404))

    def set_progress(self, video_id: str, position: float) -> dict:
        """POST /api/video/<id>/progress/: TubeArchivist keeps a place over 5 seconds, and marks the
        video watched itself once the place passes its own rule (calc_is_watched)."""
        status, body = self._request("POST", f"/api/video/{quote(video_id)}/progress/", body={"position": position})
        return self._expect(status, body, "saving a place") or {}

    def set_watched(self, video_id: str, watched: bool) -> None:
        """POST /api/watched/: marks a video watched or not; either way its kept place is dropped."""
        status, body = self._request("POST", "/api/watched/", body={"id": video_id, "is_watched": watched})
        self._expect(status, body, "marking a video watched" if watched else "taking a watched mark off")

    def thumbnail(self, video_id: str) -> tuple[bytes, str] | None:
        """The thumbnail TubeArchivist keeps for a video in its library, with its type; None if it has none."""
        # Not "image/*" alone: the thumbnail view is a DRF APIView, whose content negotiation knows
        # only JSON and HTML and answers 406 to anything else, before the view runs (0.19.1).
        status, raw, content_type = self._exchange("GET", f"/media/thumb/video/{quote(video_id)}.jpg",
                                                   accept="image/jpeg, */*;q=0.5")
        if status == 404:
            return None
        if status != 200 or not content_type.startswith("image/"):
            raise TAError(f"getting a thumbnail: TubeArchivist answered {status}", status)
        return raw, content_type.split(";")[0].strip()

    def queue_item(self, video_id: str) -> dict | None:
        status, body = self._request("GET", f"/api/download/{quote(video_id)}/")
        if status == 404:
            return None
        return self._expect(status, body, "looking up the download queue")

    def add_to_queue(self, ref: str, autostart: bool) -> str | None:
        """Queue one video (an ID or a youtube.com address); answers the task's ID."""
        query = {"autostart": "true"} if autostart else None
        status, body = self._request("POST", "/api/download/", query,
                                     {"data": [{"youtube_id": ref, "status": "pending"}]})
        body = self._expect(status, body, "adding to the download queue") or {}
        return body.get("task_id")

    def prioritize(self, video_id: str) -> None:
        status, body = self._request("POST", f"/api/download/{quote(video_id)}/", body={"status": "priority"})
        self._expect(status, body, "moving a video to the front of the queue")

    def queue_errors(self, max_pages: int = 20) -> list[dict]:
        """(0.21.0) The download queue's items whose last try failed, with TubeArchivist's `message`
        (a failed download keeps it, and TubeArchivist skips such items until it's cleared)."""
        items: list[dict] = []
        page = 1
        while page <= max_pages:
            status, body = self._request("GET", "/api/download/", {"filter": "pending", "error": "true", "page": page})
            body = self._expect(status, body, "reading the download queue's errors") or {}
            data = body.get("data") or []
            items += [item for item in data if isinstance(item, dict)]
            last = int((body.get("paginate") or {}).get("last_page") or 0)
            if not data or not last or page >= last:
                break
            page += 1
        return items

    def start_task(self, name: str) -> None:
        """(0.21.0) Starts one of TubeArchivist's tasks that its API may start (download_pending,
        update_subscribed): POST /api/task/by-name/<name>/. One that's already running isn't doubled."""
        status, body = self._request("POST", f"/api/task/by-name/{quote(name)}/")
        self._expect(status, body, f"starting {name}")

    def task_results(self) -> list[dict]:
        """Every task result TubeArchivist keeps (a day's worth, in Redis). Admin-only.

        TubeArchivist answers an error rather than an empty list when none are kept
        (TaskManager.get_all_results returns False), so any error here means "nothing to report"."""
        status, body = self._request("GET", "/api/task/by-name/")
        if status != 200 or not isinstance(body, list):
            return []
        return [item for item in body if isinstance(item, dict)]

    def task(self, task_id: str) -> dict | None:
        status, body = self._request("GET", f"/api/task/by-id/{quote(task_id)}/")
        if status == 404:
            return None
        return self._expect(status, body, "looking up a task")

    # -- lists (phase 4) -----------------------------------------------------------------

    def video_page(self, page: int = 1, **query) -> tuple[list[dict], dict]:
        """One page of GET /api/video/ (VideoApiListView): `sort`, `order`, `channel`, `playlist`,
        `watch` (watched, unwatched or continue), `type`. As many per page as the token's user has
        set; TubeArchivist answers no page past its 10,000th result (Pagination.MAX_RESULTS)."""
        params = {key: value for key, value in query.items() if value is not None}
        params["page"] = page
        status, body = self._request("GET", "/api/video/", params)
        body = self._expect(status, body, "listing videos") or {}
        return [item for item in body.get("data") or [] if isinstance(item, dict)], body.get("paginate") or {}

    def video_count(self, **query) -> int:
        """How many videos a list holds (its first page's `paginate.total_hits`)."""
        _, paginate = self.video_page(1, **query)
        return int(paginate.get("total_hits") or 0)

    def video_stats(self) -> dict:
        """GET /api/stats/video/: `doc_count`, and `active_true` / `active_false` with their
        `doc_count` (each left out when no video has it), from stats/src/aggs.py's Video."""
        status, body = self._request("GET", "/api/stats/video/")
        return self._expect(status, body, "reading the video stats") or {}

    def search_videos(self, words: str) -> list[dict]:
        """GET /api/search/?query=video: <words>: at most 30 videos (the search's own `size`),
        as video objects with `_index` and `_score` added."""
        status, body = self._request("GET", "/api/search/", {"query": f"video: {words}"})
        body = self._expect(status, body, "searching") or {}
        found = (body.get("results") or {}).get("video_results") or []
        return [{k: v for k, v in item.items() if k not in ("_index", "_score")}
                for item in found if isinstance(item, dict)]

    def _all_pages(self, path: str, query: dict, what: str, max_pages: int = 400) -> list[dict]:
        items: list[dict] = []
        page = 1
        while page <= max_pages:
            status, body = self._request("GET", path, {**query, "page": page})
            if status == 404:
                break
            body = self._expect(status, body, what) or {}
            data = [item for item in body.get("data") or [] if isinstance(item, dict)]
            items.extend(data)
            paginate = body.get("paginate") or {}
            total = paginate.get("total_hits")
            if not data or (total is not None and len(items) >= total) \
                    or (total is None and not paginate.get("last_page")):
                break
            page += 1
        return items

    def playlists(self, kind: str | None = None) -> list[dict]:
        """Every playlist, or those of one `type` (regular or custom), from GET /api/playlist/."""
        return self._all_pages("/api/playlist/", {"type": kind} if kind else {}, "listing playlists")

    def channels(self) -> list[dict]:
        """Every channel TubeArchivist has, subscribed or not."""
        return self._all_pages("/api/channel/", {}, "listing channels")

    def reindex_videos(self, video_ids: list[str]) -> str | None:
        """POST /api/refresh/ with {"video": [...]}: TubeArchivist adds them to its reindex queue and
        starts the reindex task, or leaves them for the one already running (`check_reindex` in its
        task/tasks.py adds the IDs before it looks). Answers the task's ID. An empty list starts the
        task on what's in the queue already, and adds nothing."""
        status, body = self._request("POST", "/api/refresh/", body={"video": list(video_ids)})
        body = self._expect(status, body, "asking for a reindex")
        return body.get("task_id") if isinstance(body, dict) else None

    def reindex_queue(self) -> int:
        """(0.29.0) GET /api/refresh/: how many videos, channels and playlists wait to be reindexed."""
        status, body = self._request("GET", "/api/refresh/")
        return int((self._expect(status, body, "reading the reindex queue") or {}).get("total_queued") or 0)

    def reindex_state(self, video_id: str) -> str:
        """(0.29.0) `in_queue` or `not_in_queue`. The video being worked on is `not_in_queue` too: v0.6.1
        writes its mark under another key than it reads."""
        status, body = self._request("GET", "/api/refresh/", {"type": "video", "id": video_id})
        return str((self._expect(status, body, "looking in the reindex queue") or {}).get("state") or "")

    def reindex_channels(self, channel_ids: list[str]) -> None:
        """POST /api/refresh/ with {"channel": [...]}: the channels' own details read from YouTube
        again (name, banner, subscriber count), not their videos (`extract_videos` left out)."""
        status, body = self._request("POST", "/api/refresh/", body={"channel": list(channel_ids)})
        self._expect(status, body, "asking for a channel reindex")
