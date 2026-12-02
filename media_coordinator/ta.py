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
        status, raw, content_type = self._exchange("GET", f"/media/thumb/video/{quote(video_id)}.jpg",
                                                   accept="image/*")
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
