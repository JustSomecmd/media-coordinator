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

    def forget(self, youtube_id: str) -> None:
        with self.lock:
            self.kept.pop(youtube_id, None)
