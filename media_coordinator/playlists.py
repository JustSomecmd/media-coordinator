"""TubeArchivist's playlists for the apps (0.24.0, the Tubedroid chat's request of 2026-12-23).

Reading: a playlist with its downloaded videos in the playlist's order, every playlist in one
answer. Changing TubeArchivist's own (custom) playlists: make, add (at a place), remove, move,
rename and delete, with the few moves TubeArchivist has (`create` appends, `remove`, `top`,
`bottom`; checked in its playlist/src/index.py at v0.6.0).

Every change runs on a thread of its own, one at a time per playlist, and carries on when the app
goes away. The call waits up to WAIT seconds; a change still running then is answered 202 and
told by the `playlist_changed` event when it's done.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .ta import TAError

log = logging.getLogger(__name__)

YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{11}")
PLAYLIST_ID = re.compile(r"[A-Za-z0-9_-]{2,80}")
NAME_MAX = 200
IDS_MAX = 2000
WAIT = 20.0                      # seconds a call waits for its change before answering 202
VIDEOS_KEEP = 3600.0             # a playlist's video objects are kept this long
VIDEOS_KEPT_MAX = 20000
FEW = 6                          # missing videos up to this many are looked up one by one
LIST_KEEP = 60.0
AT_ONCE = 4                      # lookups at once
WATCH_LATER_NAME = "watch later"

# The fields of a video a list needs (the Tubedroid chat's request); the long ones are left out.
SLIM_FIELDS = ("youtube_id", "title", "published", "date_downloaded", "vid_thumb_url", "vid_type",
               "player", "stats", "active", "vid_last_refresh")


class PlaylistError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def slim(video: dict) -> dict:
    out = {key: video[key] for key in SLIM_FIELDS if key in video}
    channel = video.get("channel") if isinstance(video.get("channel"), dict) else {}
    out["channel"] = {"channel_id": channel.get("channel_id"), "channel_name": channel.get("channel_name")}
    return out


def plan_moves(current: list[str], wanted: list[str]) -> list[tuple[str, str]]:
    """The fewest `top` or `bottom` moves that turn `current` into `wanted` (the same videos).

    Moving videos to the bottom in `wanted`'s order leaves the others in their order, followed by
    the moved: so it works once the unmoved first part of `wanted` is already in that order in
    `current`. Moving videos to the top in reverse order works the same way from the end."""
    if current == wanted:
        return []
    pos = {vid: i for i, vid in enumerate(current)}
    # bottom: the longest start of `wanted` that is in order in `current`
    head, last = 0, -1
    while head < len(wanted) and pos[wanted[head]] > last:
        last = pos[wanted[head]]
        head += 1
    # top: the longest end of `wanted` that is in order in `current`
    tail, first = len(wanted), len(current)
    while tail > 0 and pos[wanted[tail - 1]] < first:
        first = pos[wanted[tail - 1]]
        tail -= 1
    if len(wanted) - head <= tail:
        return [("bottom", vid) for vid in wanted[head:]]
    return [("top", vid) for vid in reversed(wanted[:tail])]


def is_watch_later(playlist: dict | None) -> bool:
    return str((playlist or {}).get("playlist_name") or "").strip().lower() == WATCH_LATER_NAME


def order(playlist: dict) -> list[str]:
    return [e.get("youtube_id") for e in playlist.get("playlist_entries") or []
            if isinstance(e, dict) and e.get("youtube_id")]


class Playlists:
    def __init__(self, db, events, ta, videos=None, account=None, lists=None, clock=time.time):
        self.db = db
        self.events = events
        self.ta = ta
        self.videos = videos          # VideoLookup, for the coordinator's places over `player`
        self.account = account
        self.lists = lists            # Watch Later's counts
        self.clock = clock
        self.lock = threading.Lock()
        self.kept: dict[str, tuple[float, dict]] = {}       # YouTube ID -> (read, slim video)
        self.read_for: dict[str, float] = {}                 # playlist ID -> when its videos were read whole
        self.locks: dict[str, threading.Lock] = {}
        self.listing: tuple[float, str | None, list] | None = None
        self.running: dict[str, str] = {}                    # playlist ID -> what's under way

    # -- reading -------------------------------------------------------------------------

    def _playlist(self, playlist_id: str) -> dict:
        if not PLAYLIST_ID.fullmatch(playlist_id or ""):
            raise PlaylistError(404, "not_found", "No such playlist")
        try:
            found = self.ta.playlist(playlist_id)
        except TAError as err:
            raise PlaylistError(502, "ta_error", str(err)) from err
        if not found:
            raise PlaylistError(404, "not_found", "TubeArchivist has no such playlist")
        return found

    def _overlay(self, youtube_id: str, video: dict) -> dict:
        return self.videos.fresh(youtube_id, video) if self.videos is not None else dict(video)

    def _fill(self, playlist_id: str, wanted: list[str]) -> None:
        """Have each of `wanted` kept and fresh: a few looked up one by one, more read page by page
        from TubeArchivist's video list for the playlist."""
        now = self.clock()
        with self.lock:
            missing = [vid for vid in wanted
                       if vid not in self.kept or now - self.kept[vid][0] > VIDEOS_KEEP]
        if not missing:
            return
        found: dict[str, dict] = {}
        if len(missing) <= FEW:
            for vid in missing:
                try:
                    video = self.ta.video(vid)
                except TAError as err:
                    raise PlaylistError(502, "ta_error", str(err)) from err
                if video:
                    found[vid] = slim(video)
        else:
            page = 1
            while True:
                try:
                    items, paginate = self.ta.video_page(page, playlist=playlist_id)
                except TAError as err:
                    raise PlaylistError(502, "ta_error", str(err)) from err
                for video in items:
                    if video.get("youtube_id"):
                        found[video["youtube_id"]] = slim(video)
                last = paginate.get("last_page")
                if not items or not last or page >= int(last) or page >= 400:
                    break
                page += 1
            self.read_for[playlist_id] = now
        with self.lock:
            for vid, video in found.items():
                self.kept[vid] = (now, video)
            self._trim()

    def slim_videos(self, youtube_ids: list[str]) -> dict[str, dict]:
        """(0.27.0) These videos' objects without the long fields, with the coordinator's place and mark,
        for a topic's page. Those not kept are asked of TubeArchivist four at once; one it doesn't have
        is left out."""
        now = self.clock()
        with self.lock:
            missing = [v for v in dict.fromkeys(youtube_ids)
                       if v not in self.kept or now - self.kept[v][0] > VIDEOS_KEEP]
        if missing:
            try:
                with ThreadPoolExecutor(max_workers=min(AT_ONCE, len(missing))) as pool:
                    found = [v for v in pool.map(self.ta.video, missing) if v]
            except TAError as err:
                raise PlaylistError(502, "ta_error", str(err)) from err
            with self.lock:
                for youtube_id in missing:
                    self.kept.pop(youtube_id, None)
            self.renew(found)
        with self.lock:
            held = {v: self.kept[v][1] for v in youtube_ids if v in self.kept}
        return {v: self._overlay(v, video) for v, video in held.items()}

    def renew(self, videos: list[dict]) -> None:
        """(0.27.0) Keep these as TubeArchivist gave them just now (a new download, or one downloaded again)."""
        now = self.clock()
        with self.lock:
            for video in videos:
                if video.get("youtube_id"):
                    self.kept[video["youtube_id"]] = (now, slim(video))
            self._trim()

    def _trim(self) -> None:
        if len(self.kept) > VIDEOS_KEPT_MAX:
            for key, _ in sorted(self.kept.items(), key=lambda kv: kv[1][0])[:len(self.kept) - VIDEOS_KEPT_MAX]:
                del self.kept[key]

    def read(self, playlist_id: str) -> dict:
        """The playlist as TubeArchivist has it (one request, so the order is always right) and its
        downloaded videos in that order, each with the coordinator's place and mark."""
        playlist = self._playlist(playlist_id)
        entries = [e for e in playlist.get("playlist_entries") or [] if isinstance(e, dict) and e.get("youtube_id")]
        downloaded = [e["youtube_id"] for e in entries if e.get("downloaded")]
        self._fill(playlist_id, downloaded)
        titles = {e["youtube_id"]: e.get("title") for e in entries}
        videos = []
        with self.lock:
            held = {vid: self.kept[vid][1] for vid in downloaded if vid in self.kept}
        for vid in downloaded:
            video = held.get(vid)
            videos.append(self._overlay(vid, video) if video else {"youtube_id": vid, "title": titles.get(vid)})
        return {"playlist": playlist, "videos": videos}

    def every(self, kind: str | None = None) -> dict:
        """Every playlist, or those of one type. Custom ones keep their entries; regular ones get
        counts in their place, to keep the answer small."""
        if kind not in (None, "regular", "custom"):
            raise PlaylistError(400, "bad_request", "type is regular or custom")
        now = self.clock()
        with self.lock:
            held = self.listing
        if held is None or held[1] != kind or now - held[0] > LIST_KEEP:
            try:
                items = self.ta.playlists(kind)
            except TAError as err:
                raise PlaylistError(502, "ta_error", str(err)) from err
            with self.lock:
                self.listing = (now, kind, items)
        else:
            items = held[2]
        out = []
        for playlist in items:
            entry = dict(playlist)
            entries = [e for e in playlist.get("playlist_entries") or [] if isinstance(e, dict)]
            entry["entry_count"] = len(entries)
            entry["downloaded_count"] = sum(1 for e in entries if e.get("downloaded"))
            if playlist.get("playlist_type") != "custom":
                entry.pop("playlist_entries", None)
            out.append(entry)
        return {"playlists": out}

    def forget(self, playlist_id: str | None = None) -> None:
        with self.lock:
            self.listing = None
            if playlist_id:
                self.read_for.pop(playlist_id, None)

    def changed_elsewhere(self, playlist_id: str, device: str | None) -> dict:
        """An app changed a playlist in TubeArchivist itself."""
        playlist = self._playlist(playlist_id)
        self.forget(playlist_id)
        self._tell(playlist_id, "changed", device)
        self._after(playlist)
        return {"playlist": playlist}

    # -- changing ------------------------------------------------------------------------

    def _lock(self, playlist_id: str) -> threading.Lock:
        with self.lock:
            return self.locks.setdefault(playlist_id, threading.Lock())

    def _custom(self, playlist_id: str) -> dict:
        playlist = self._playlist(playlist_id)
        if playlist.get("playlist_type") != "custom":
            raise PlaylistError(400, "not_custom", "Only TubeArchivist's own playlists can be changed")
        return playlist

    def _tell(self, playlist_id: str, what: str, device: str | None, new_id: str | None = None,
              complete: bool = True, error: str | None = None) -> None:
        self.events.add("playlist_changed", {"playlist_id": playlist_id, "what": what, "new_id": new_id,
                                             "device": device, "complete": complete, "error": error})

    def _after(self, *playlists) -> None:
        if self.lists is not None and any(is_watch_later(p) for p in playlists if p):
            try:
                self.lists.nudge_watch_later(0.0)
            except Exception:   # Watch Later's counts are read again at its next look anyway
                log.exception("Asking for Watch Later's counts")

    def _arrange(self, playlist_id: str, playlist: dict, wanted: list[str]) -> dict:
        for action, vid in plan_moves(order(playlist), wanted):
            playlist = self.ta.edit_playlist(playlist_id, action, vid)
        return playlist

    @staticmethod
    def _ids(values, what: str = "youtube_ids") -> list[str]:
        if not isinstance(values, list) or not values or len(values) > IDS_MAX \
                or not all(isinstance(v, str) and YOUTUBE_ID.fullmatch(v) for v in values):
            raise PlaylistError(400, "bad_request", f"{what} should be a list of 1 to {IDS_MAX} YouTube IDs")
        return list(dict.fromkeys(values))

    @staticmethod
    def _name(value) -> str:
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > NAME_MAX:
            raise PlaylistError(400, "bad_request", f"name should be text of 1 to {NAME_MAX} characters")
        return value.strip()

    def change(self, playlist_id: str | None, what: str, body, device: str | None) -> tuple[int, dict]:
        """Check the request, then run the change on its own thread; wait up to WAIT seconds."""
        if not isinstance(body, dict):
            body = {}
        if what == "make":
            name = self._name(body.get("name"))
            ids = self._ids(body.get("youtube_ids")) if body.get("youtube_ids") else []
            work = lambda: self._make(name, ids, device)   # noqa: E731
            key = None
        else:
            if what == "add":
                ids = self._ids(body.get("youtube_ids"))
                after = self._after_id(body)
                work = lambda: self._add(playlist_id, ids, after, device)   # noqa: E731
            elif what == "remove":
                if body.get("watched") is True:
                    ids = None
                else:
                    ids = self._ids(body.get("youtube_ids"))
                work = lambda: self._remove(playlist_id, ids, device)   # noqa: E731
            elif what == "move":
                vid = body.get("youtube_id")
                if not isinstance(vid, str) or not YOUTUBE_ID.fullmatch(vid):
                    raise PlaylistError(400, "bad_request", "youtube_id should be a YouTube ID")
                after = self._after_id(body, required=True)
                work = lambda: self._move(playlist_id, vid, after, device)   # noqa: E731
            elif what == "rename":
                name = self._name(body.get("name"))
                work = lambda: self._rename(playlist_id, name, device)   # noqa: E731
            elif what == "delete":
                work = lambda: self._delete(playlist_id, device)   # noqa: E731
            else:
                raise PlaylistError(404, "not_found", "No such endpoint")
            self._custom(playlist_id)       # 404, 400 or 502 now, before anything is changed
            key = playlist_id
        result: dict = {}
        done = threading.Event()

        def run():
            lock = self._lock(key) if key else None
            if lock:
                lock.acquire()
            try:
                if key:
                    self.running[key] = what
                result.update(work())
            except PlaylistError as err:
                result.update({"error": str(err), "code": err.code, "status": err.status, "complete": False})
            except Exception as err:   # a TubeArchivist that stops answering halfway, among others
                log.exception("Changing playlist %s (%s)", playlist_id, what)
                result.update({"error": str(err), "code": "ta_error", "status": 502, "complete": False})
            finally:
                if key:
                    self.running.pop(key, None)
                if lock:
                    lock.release()
                done.set()

        threading.Thread(target=run, name=f"playlist-{what}", daemon=True).start()
        if not done.wait(WAIT):
            return 202, {"pending": True, "playlist_id": playlist_id}
        status = result.pop("status", 200)
        if "complete" not in result:
            result["complete"] = True
        if not result.get("playlist") and status != 200:
            return status, {"error": result.get("error"), "code": result.get("code", "ta_error")}
        result.pop("code", None)
        return 200, {"error": None, **result}

    @staticmethod
    def _after_id(body: dict, required: bool = False):
        """`after`: a YouTube ID, null for the top, or left out for the end ("end")."""
        if "after" not in body:
            if required:
                raise PlaylistError(400, "bad_request", "after should be a YouTube ID, or null for the top")
            return "end"
        after = body["after"]
        if after is not None and not (isinstance(after, str) and YOUTUBE_ID.fullmatch(after)):
            raise PlaylistError(400, "bad_request", "after should be a YouTube ID, or null for the top")
        return after

    def _put_in(self, playlist_id: str, playlist: dict, ids: list[str]) -> tuple[dict, list[str]]:
        """Append each video not in yet; those TubeArchivist hasn't got are given back."""
        have = set(order(playlist))
        refused = []
        for vid in ids:
            if vid in have:
                continue
            try:
                playlist = self.ta.edit_playlist(playlist_id, "create", vid)
            except TAError as err:
                if err.status == 400:
                    refused.append(vid)
                    continue
                raise
        return playlist, refused

    def _make(self, name: str, ids: list[str], device: str | None) -> dict:
        try:
            playlist = self.ta.create_playlist(name)
        except TAError as err:
            raise PlaylistError(502, "ta_error", str(err)) from err
        playlist_id = playlist.get("playlist_id")
        if not playlist_id:
            raise PlaylistError(502, "ta_error", "TubeArchivist made the playlist without giving its ID")
        refused: list[str] = []
        error = None
        with self._lock(playlist_id):
            try:
                playlist, refused = self._put_in(playlist_id, playlist, ids)
            except TAError as err:
                error = f"Made, but not every video went in: {err}"
        self.forget()
        self._tell(playlist_id, "made", device, complete=error is None, error=error)
        self._after(playlist)
        return {"playlist": playlist, "not_added": refused, "complete": error is None, "error": error}

    def _finish(self, playlist_id: str, what: str, device: str | None, playlist: dict, err=None,
                **extra) -> dict:
        error = None
        if err is not None:
            error = f"Only part of it went through: {err}"
            try:
                playlist = self.ta.playlist(playlist_id) or playlist
            except TAError:
                pass
        self.forget(playlist_id)
        self._tell(playlist_id, what, device, complete=error is None, error=error)
        self._after(playlist)
        return {"playlist": playlist, "complete": error is None, "error": error, **extra}

    def _add(self, playlist_id: str, ids: list[str], after, device: str | None) -> dict:
        playlist = self._custom(playlist_id)
        before = order(playlist)
        if after not in (None, "end") and after not in before:
            raise PlaylistError(400, "bad_request", "after isn't in the playlist")
        refused: list[str] = []
        try:
            playlist, refused = self._put_in(playlist_id, playlist, ids)
            if after != "end":
                added = [vid for vid in ids if vid not in before and vid in order(playlist)]
                cut = 0 if after is None else before.index(after) + 1
                wanted = before[:cut] + added + before[cut:]
                now = order(playlist)
                wanted += [vid for vid in now if vid not in wanted]   # anything else stays at the end
                playlist = self._arrange(playlist_id, playlist, wanted)
        except TAError as err:
            return self._finish(playlist_id, "changed", device, playlist, err, not_added=refused)
        return self._finish(playlist_id, "changed", device, playlist, not_added=refused)

    def _remove(self, playlist_id: str, ids: list[str] | None, device: str | None) -> dict:
        playlist = self._custom(playlist_id)
        if ids is None:   # every watched one, by the coordinator's marks
            read = self.read(playlist_id)
            ids = [v["youtube_id"] for v in read["videos"] if (v.get("player") or {}).get("watched")]
        present = set(order(playlist))
        try:
            for vid in ids:
                if vid in present:        # never one that isn't there: TubeArchivist would take the last
                    playlist = self.ta.edit_playlist(playlist_id, "remove", vid)
        except TAError as err:
            return self._finish(playlist_id, "changed", device, playlist, err)
        return self._finish(playlist_id, "changed", device, playlist, removed=[v for v in ids if v in present])

    def _move(self, playlist_id: str, vid: str, after, device: str | None) -> dict:
        playlist = self._custom(playlist_id)
        now = order(playlist)
        if vid not in now:
            raise PlaylistError(400, "bad_request", "That video isn't in the playlist")
        if after is not None and after not in now:
            raise PlaylistError(400, "bad_request", "after isn't in the playlist")
        if after == vid:
            return self._finish(playlist_id, "changed", device, playlist)
        rest = [v for v in now if v != vid]
        cut = 0 if after is None else rest.index(after) + 1
        wanted = rest[:cut] + [vid] + rest[cut:]
        try:
            playlist = self._arrange(playlist_id, playlist, wanted)
        except TAError as err:
            return self._finish(playlist_id, "changed", device, playlist, err)
        return self._finish(playlist_id, "changed", device, playlist)

    def _rename(self, playlist_id: str, name: str, device: str | None) -> dict:
        """TubeArchivist can't rename a custom playlist, so: a new one by that name with every video
        in order, checked, and only then the old one deleted. The ID changes."""
        old = self._custom(playlist_id)
        if is_watch_later(old) or name.lower() == WATCH_LATER_NAME:
            raise PlaylistError(400, "bad_request", "Watch Later is found by its name, so it isn't renamed, "
                                                    "and no other playlist is renamed to it")
        ids = order(old)
        try:
            new = self.ta.create_playlist(name)
        except TAError as err:
            raise PlaylistError(502, "ta_error", str(err)) from err
        new_id = new.get("playlist_id")
        if not new_id:
            raise PlaylistError(502, "ta_error", "TubeArchivist made the playlist without giving its ID")
        try:
            with self._lock(new_id):
                new, refused = self._put_in(new_id, new, ids)
                new = self.ta.playlist(new_id) or new
        except TAError as err:
            error = f"The new playlist {new_id} isn't complete, so the old one is kept: {err}"
            self.forget(playlist_id)
            self._tell(playlist_id, "renamed", device, new_id=None, complete=False, error=error)
            return {"playlist": old, "complete": False, "error": error}
        kept = [vid for vid in ids if vid not in refused]
        if order(new) != kept:
            error = f"The new playlist {new_id} didn't come out the same, so the old one is kept"
            self._tell(playlist_id, "renamed", device, new_id=None, complete=False, error=error)
            return {"playlist": old, "complete": False, "error": error}
        try:
            self.ta.delete_playlist(playlist_id)
        except TAError as err:
            error = f"Renamed as {new_id}, but the old playlist couldn't be deleted: {err}"
        else:
            error = None
        if self.account is not None:
            self.account.move_session(playlist_id, new_id, name, device)
        self.forget(playlist_id)
        self._tell(playlist_id, "renamed", device, new_id=new_id, complete=error is None, error=error)
        self._after(old, new)
        return {"playlist": new, "old_id": playlist_id, "not_added": refused,
                "complete": error is None, "error": error}

    def _delete(self, playlist_id: str, device: str | None) -> dict:
        old = self._custom(playlist_id)
        try:
            self.ta.delete_playlist(playlist_id)
        except TAError as err:
            raise PlaylistError(502, "ta_error", str(err)) from err
        self.forget(playlist_id)
        self._tell(playlist_id, "deleted", device)
        self._after(old)
        return {"playlist": None, "deleted": playlist_id}
