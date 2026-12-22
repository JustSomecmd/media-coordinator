"""TubeArchivist's own video objects for the apps' lists (0.19.0, the Tubedroid chat's note of 2026-12-20).

`GET /api/continue` and `GET /api/history` give IDs; an app then asked TubeArchivist for each video,
one request a card. With `video=1` the coordinator puts TubeArchivist's video object on each entry
itself: asked of TubeArchivist on the server's own network, four at once, and kept for a few
minutes, so a list shown again costs TubeArchivist nothing. The coordinator's own place and watched
mark go over TubeArchivist's, so the card agrees with the entry it's on.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .ta import TAError

log = logging.getLogger("media_coordinator")

KEEP = 180.0            # how long a looked-up video is kept
KEEP_MAX = 2000         # at most this many kept
AT_ONCE = 4             # lookups at once
ASK_MAX = 60            # at most this many looked up for one answer


class VideoLookup:
    def __init__(self, ta, db=None, clock=time.time):
        self.ta = ta
        self.db = db
        self.clock = clock
        self.lock = threading.Lock()
        self.kept: dict[str, tuple[float, dict | None]] = {}   # YouTube ID -> (when looked up, video or None)
        self.playlists: dict[str, tuple[float, dict | None]] = {}   # (0.23.0) playlist ID -> (when, playlist)

    def _one(self, youtube_id: str) -> tuple[str, float, dict | None, bool]:
        now = self.clock()
        try:
            return youtube_id, now, self.ta.video(youtube_id), True
        except TAError as err:
            log.info("Looking up %s: %s", youtube_id, err)
            return youtube_id, now, None, False

    def get_many(self, youtube_ids: list[str]) -> dict[str, dict | None]:
        """Each ID to TubeArchivist's video, or None when TubeArchivist doesn't have it. An ID that
        couldn't be looked up (TubeArchivist unreachable, or past ASK_MAX) is left out."""
        now = self.clock()
        out: dict[str, dict | None] = {}
        todo: list[str] = []
        with self.lock:
            for youtube_id in dict.fromkeys(youtube_ids):
                held = self.kept.get(youtube_id)
                if held is not None and now - held[0] < KEEP:
                    out[youtube_id] = held[1]
                else:
                    todo.append(youtube_id)
        todo = todo[:ASK_MAX]
        if todo:
            with ThreadPoolExecutor(max_workers=min(AT_ONCE, len(todo))) as pool:
                found = list(pool.map(self._one, todo))
            with self.lock:
                for youtube_id, when, video, ok in found:
                    if ok:
                        self.kept[youtube_id] = (when, video)
                        out[youtube_id] = video
                if len(self.kept) > KEEP_MAX:   # the oldest go first
                    for key, _ in sorted(self.kept.items(), key=lambda item: item[1][0])[:len(self.kept) - KEEP_MAX]:
                        del self.kept[key]
        return {youtube_id: self.fresh(youtube_id, video) if video else video for youtube_id, video in out.items()}

    def fresh(self, youtube_id: str, video: dict) -> dict:
        """A copy, with the coordinator's place and mark where it holds them."""
        video = dict(video)
        if self.db is None:
            return video
        record = self.db.one("SELECT position, finished FROM progress WHERE kind='youtube' AND key=?",
                             (youtube_id,))
        if record is not None:
            player = dict(video.get("player") or {})
            player["watched"] = bool(record["finished"])
            if record["finished"] or not record["position"]:
                player.pop("position", None)
            else:
                player["position"] = record["position"]
            video["player"] = player
        return video

    # -- playlist sessions (0.23.0, the Tubedroid chat's note of 2026-12-22) --------------------

    def _playlist(self, playlist_id: str) -> tuple[str, dict | None, bool]:
        now = self.clock()
        with self.lock:
            held = self.playlists.get(playlist_id)
            if held is not None and now - held[0] < KEEP:
                return playlist_id, held[1], True
        try:
            found = self.ta.playlist(playlist_id)
        except TAError as err:
            log.info("Looking up playlist %s: %s", playlist_id, err)
            return playlist_id, None, False
        with self.lock:
            self.playlists[playlist_id] = (now, found)
            if len(self.playlists) > 200:
                for key, _ in sorted(self.playlists.items(), key=lambda item: item[1][0])[:len(self.playlists) - 200]:
                    del self.playlists[key]
        return playlist_id, found, True

    def session_videos(self, sessions: list[dict]) -> list[dict]:
        """Each playlist session not yet done, with the video to carry on with (`video`, TubeArchivist's
        object with the coordinator's place and mark), its `number` among the playlist's downloaded
        entries and their `count`, and the `playlist`'s name and channel. A session whose playlist
        couldn't be asked comes as it is, without these."""
        todo = [s for s in sessions if not s.get("done") and s.get("playlistId")]
        if not todo:
            return [dict(s) for s in sessions]
        ids = list(dict.fromkeys(s["playlistId"] for s in todo))
        with ThreadPoolExecutor(max_workers=min(AT_ONCE, len(ids))) as pool:
            found = {pid: (pl, ok) for pid, pl, ok in pool.map(self._playlist, ids)}
        firsts = self.get_many([s["videoId"] for s in todo if s.get("videoId")])
        plans: dict[int, tuple[list[str], str | None]] = {}
        nexts: list[str] = []
        for n, session in enumerate(todo):
            playlist, ok = found[session["playlistId"]]
            if not ok or playlist is None:
                continue
            downloaded = [e.get("youtube_id") for e in playlist.get("playlist_entries") or []
                          if isinstance(e, dict) and e.get("downloaded") and e.get("youtube_id")]
            current = session.get("videoId")
            if current and current not in firsts:
                continue                         # couldn't be asked: as before
            video = firsts.get(current) if current else None
            watched = bool(((video or {}).get("player") or {}).get("watched"))
            if current and video is not None and not watched:
                target = current
            elif current in downloaded and downloaded.index(current) + 1 < len(downloaded):
                target = downloaded[downloaded.index(current) + 1]
                nexts.append(target)
            else:
                target = None
            plans[n] = (downloaded, target)
        more = self.get_many(nexts) if nexts else {}
        out = []
        for session in sessions:
            entry = dict(session)
            if session in todo:
                n = todo.index(session)
                playlist, ok = found[session["playlistId"]]
                if ok and playlist is None:
                    entry.update({"video": None, "number": None, "count": None, "playlist": None})
                elif n in plans:
                    downloaded, target = plans[n]
                    video = (firsts.get(target) if target == session.get("videoId") else more.get(target)) \
                        if target else None
                    if target and target not in firsts and target not in more:
                        out.append(entry)        # its video couldn't be asked: as before
                        continue
                    entry.update({
                        "video": video,
                        "number": downloaded.index(target) + 1 if video is not None and target in downloaded else None,
                        "count": len(downloaded),
                        "playlist": {"name": playlist.get("playlist_name"),
                                     "channel_name": playlist.get("playlist_channel")}})
            out.append(entry)
        return out

    def forget(self, youtube_id: str) -> None:
        with self.lock:
            self.kept.pop(youtube_id, None)
