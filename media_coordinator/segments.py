"""Segments of TubeArchivist's videos marked by hand in an app, to skip as SponsorBlock's are (0.36.0,
the Tubedroid chat's request of 2026-12-29, asked for by the user).

TubeArchivist can't take them: its segments come from sponsor.ajay.app alone and are read anew at every
reindex. So they're kept here, and the apps read both. Nothing here goes to SponsorBlock, where a segment
would be public.

- **The app makes each one's ID,** so a mark sent twice after a bad connection is one segment.
- **How long:** as topics keep a video's place, 30 days after TubeArchivist's video is deleted, and a year
  for a video TubeArchivist never got.
"""

from __future__ import annotations

import math
import re
import threading
import time

from .events import iso

CATEGORIES = ("sponsor", "selfpromo", "interaction", "intro", "outro", "preview", "filler", "music_offtopic")
MOST = 100                       # for one video
SHORTEST = 1.0
KEEP_GONE = 30 * 86400.0
KEEP_NEVER = 365 * 86400.0
YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{11}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS segments (
    youtube_id TEXT NOT NULL,
    id TEXT NOT NULL,              -- made by the app
    start_at REAL NOT NULL,
    end_at REAL NOT NULL,
    category TEXT NOT NULL,
    device TEXT,                   -- which made it, or changed it last
    changed REAL NOT NULL,
    PRIMARY KEY (youtube_id, id)
);
CREATE TABLE IF NOT EXISTS segment_videos (
    youtube_id TEXT PRIMARY KEY,
    at REAL NOT NULL,              -- when it last got a segment
    came INTEGER NOT NULL,         -- whether TubeArchivist has had it
    gone REAL                      -- since when TubeArchivist no longer has it
);
"""


class SegmentError(Exception):
    def __init__(self, message: str, code: str = "bad_request", status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


def seconds(value) -> float | None:
    """A number of seconds, to the millisecond, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return round(value, 3) if math.isfinite(value) and 0 <= value < 1e7 else None


class Segments:
    def __init__(self, db, events, clock=time.time):
        self.db, self.events, self.clock = db, events, clock
        self.lock = threading.Lock()
        db.connect().executescript(SCHEMA)

    @staticmethod
    def shape(row) -> dict:
        return {"id": row["id"], "start": row["start_at"], "end": row["end_at"], "category": row["category"],
                "device": row["device"], "changed": iso(row["changed"])}

    def of(self, youtube_ids: list[str]) -> dict[str, list[dict]]:
        """Each video's segments, the earliest first; a video without any has no entry."""
        found: dict[str, list[dict]] = {}
        if youtube_ids:
            for row in self.db.all(f"SELECT * FROM segments WHERE youtube_id IN ({','.join('?' * len(youtube_ids))}) "
                                   "ORDER BY start_at, end_at, id", tuple(youtube_ids)):
                found.setdefault(row["youtube_id"], []).append(self.shape(row))
        return found

    def put(self, youtube_id: str, segment_id: str, body, device: str) -> dict:
        body = body if isinstance(body, dict) else {}
        start, end, category = seconds(body.get("start")), seconds(body.get("end")), body.get("category")
        if start is None or end is None:
            raise SegmentError("start and end should be numbers of seconds, 0 or more")
        if round(end - start, 3) < SHORTEST:
            raise SegmentError("end should be at least a second after start")
        if category not in CATEGORIES:
            raise SegmentError("category should be one of " + ", ".join(CATEGORIES))
        with self.lock:
            old = self._one(youtube_id, segment_id)
            if old is not None and (old["start_at"], old["end_at"], old["category"]) == (start, end, category):
                return self.shape(old)                    # sent twice
            if old is None and self.db.one("SELECT COUNT(*) AS n FROM segments WHERE youtube_id=?",
                                           (youtube_id,))["n"] >= MOST:
                raise SegmentError(f"This video has {MOST} segments already", "too_many", 409)
            now = self.clock()
            here = self.db.one("SELECT 1 FROM channel_videos WHERE youtube_id=?", (youtube_id,)) is not None
            self.db.execute("INSERT INTO segment_videos(youtube_id, at, came) VALUES(?, ?, ?) ON CONFLICT(youtube_id) "
                            "DO UPDATE SET at=excluded.at, came=MAX(came, excluded.came)", (youtube_id, now, int(here)))
            self.db.execute("INSERT OR REPLACE INTO segments(youtube_id, id, start_at, end_at, category, device, "
                            "changed) VALUES(?, ?, ?, ?, ?, ?, ?)", (youtube_id, segment_id, start, end, category, device, now))
            segment = self.shape(self._one(youtube_id, segment_id))
        self._tell(youtube_id, device)
        return segment

    def delete(self, youtube_id: str, segment_id: str, device: str) -> bool:
        with self.lock:
            if not self.db.execute("DELETE FROM segments WHERE youtube_id=? AND id=?", (youtube_id, segment_id)).rowcount:
                return False
            self.db.execute("DELETE FROM segment_videos WHERE youtube_id NOT IN (SELECT youtube_id FROM segments)")
        self._tell(youtube_id, device)
        return True

    def _one(self, youtube_id: str, segment_id: str):
        return self.db.one("SELECT * FROM segments WHERE youtube_id=? AND id=?", (youtube_id, segment_id))

    def _tell(self, youtube_id: str, device: str) -> None:
        self.events.add("segments_changed", {"youtube_id": youtube_id, "device": device})

    def read_whole(self) -> None:
        """TubeArchivist's videos were read whole: which of these it has, and those gone too long go."""
        now = self.clock()
        there = "youtube_id IN (SELECT youtube_id FROM channel_videos)"
        with self.lock:
            self.db.execute(f"UPDATE segment_videos SET came=1, gone=NULL WHERE {there}")
            self.db.execute(f"UPDATE segment_videos SET gone=? WHERE came=1 AND gone IS NULL AND NOT {there}", (now,))
            self.db.execute("DELETE FROM segment_videos WHERE (came=1 AND gone < ?) OR (came=0 AND at < ?)",
                            (now - KEEP_GONE, now - KEEP_NEVER))
            self.db.execute("DELETE FROM segments WHERE youtube_id NOT IN (SELECT youtube_id FROM segment_videos)")
