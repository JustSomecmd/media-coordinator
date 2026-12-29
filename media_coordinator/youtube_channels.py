"""Channels as YouTube's own pages show them: subscribers, videos, views, joined, country (0.26.0).

TubeArchivist reads a channel's subscribers at its own reindex, which can be weeks old, and now and
then gets 0. So every channel's page is read about once a day, as youtube.com reads it, with no key
and no account (0.25.0 did this with a YouTube Data API key, which is gone). The number of
subscribers and videos comes with every read; the About panel, a second request, once a week.

The coordinator never asks YouTube itself: it hands the feed reader one channel at a time, between
feeds, so it leaves through the feed reader's own way out. The reads are spread over the day. When
YouTube refuses one, the next waits an hour, then two, up to twelve: the feeds matter more, and they
leave from the same address.
"""

from __future__ import annotations

import json
import logging
import threading
import time

from . import youtube
from .events import iso

log = logging.getLogger("media_coordinator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS youtube_channels (
    channel_id TEXT PRIMARY KEY,
    subs INTEGER,              -- NULL when its page shows no count, or it has no page
    videos INTEGER,
    views INTEGER,
    joined TEXT,
    country TEXT,
    unavailable TEXT,          -- YouTube's words when it doesn't show the channel
    read REAL,                 -- the last read that worked
    about_read REAL,
    tried REAL NOT NULL        -- the last one handed out
);
"""

EVERY = 24 * 3600.0
ABOUT_EVERY = 7 * 24 * 3600.0
GAP = 15.0                     # the least time between two, for channels never read or asked again
LEASE = 120.0                  # one not reported back by then is handed out again
RETRY = 3600.0                 # after an error; doubled with each one more, up to RETRY_MOST
RETRY_MOST = 12 * 3600.0
SAME_AGAIN = 6 * 3600.0        # a channel whose read failed waits this long, so it doesn't hold up the rest
FRESH = 3 * 24 * 3600.0        # a count older than this gives way to TubeArchivist's again


class YouTubeChannels:
    def __init__(self, db, watcher, clock=time.time):
        self.db = db
        self.watcher = watcher
        self.clock = clock
        self.lock = threading.Lock()
        self.job: tuple[float, str] | None = None        # (handed out, channel ID)
        self.last_job = 0.0
        self.errors = 0
        self.retry_at = 0.0
        conn = db.connect()
        conn.executescript(SCHEMA)
        # What 0.25.0 kept for the Data API, its key first of all.
        conn.execute("DROP TABLE IF EXISTS youtube_counts")
        conn.execute("DELETE FROM meta WHERE key IN ('youtube_api_key', 'youtube_counts_last', 'youtube_counts_after', "
                     "'api_calls', 'api_day', 'setting.api_daily_limit', 'setting_env.api_daily_limit')")

    # -- the settings ------------------------------------------------------------------------

    def on(self) -> bool:
        return self.db.get_meta("youtube_channels") != "off"

    def turn(self, on: bool) -> None:
        with self.lock:
            self.db.set_meta("youtube_channels", "on" if on else "off")
            self.errors, self.retry_at, self.job = 0, 0.0, None

    def read_now(self) -> None:
        """Every channel again, starting with the feed reader's next question."""
        with self.lock:
            self.db.set_meta("youtube_channels_after", str(self.clock()))
            self.errors, self.retry_at, self.job = 0, 0.0, None

    # -- the feed reader's calls -------------------------------------------------------------

    def _channels(self) -> list[dict]:
        """Every channel TubeArchivist had at the last read of its channels, longest untried first."""
        rows = self.db.all(
            "SELECT c.channel_id, y.subs, y.unavailable, y.read, y.about_read, y.tried FROM channel_subscribers c "
            "LEFT JOIN youtube_channels y USING(channel_id) "
            "WHERE c.seen >= (SELECT MAX(seen) FROM channel_subscribers) - 1 "
            "ORDER BY y.read IS NOT NULL, y.tried IS NOT NULL, y.tried, c.channel_id")
        return [dict(r) for r in rows if youtube.CHANNEL_ID.fullmatch(r["channel_id"])]

    def try_again(self) -> None:
        """(0.33.0) The feed reader leaves from another address now: no more waiting after a refusal."""
        with self.lock:
            self.errors, self.retry_at = 0, 0.0

    def claim(self) -> dict | None:
        """The next channel to read, or None when none is due."""
        if not self.on():
            return None
        with self.lock:
            now = self.clock()
            if now < self.retry_at or now - self.last_job < GAP or (self.job and now - self.job[0] < LEASE):
                return None
            after = float(self.db.get_meta("youtube_channels_after") or 0)
            channels = self._channels()
            if not channels:
                return None

            def waiting(c):         # never read, or asked for again since
                return (c["read"] is None or c["read"] < after) and (
                    c["tried"] is None or c["tried"] < max(after, now - SAME_AGAIN))
            due = next((c for c in channels if waiting(c)), None)
            if due is None:
                # The daily round: a little faster than one a day each, so it's done within the day.
                if now - self.last_job < 0.8 * EVERY / len(channels):
                    return None
                due = next((c for c in sorted(channels, key=lambda c: c["read"] or 0)
                            if now - (c["read"] or 0) >= EVERY and now - (c["tried"] or 0) >= SAME_AGAIN), None)
            if due is None:
                return None
            channel_id = due["channel_id"]
            self.job, self.last_job = (now, channel_id), now
            self.db.execute("INSERT INTO youtube_channels(channel_id, tried) VALUES(?, ?) "
                            "ON CONFLICT(channel_id) DO UPDATE SET tried=excluded.tried", (channel_id, now))
        return {"channel_id": channel_id,
                "about": due["about_read"] is None or due["about_read"] < max(now - ABOUT_EVERY, after)}

    def report(self, report: dict) -> bool:
        """What a read gave. Returns whether it was kept (only the channel handed out is)."""
        def number(value):
            return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10 ** 15 else None

        def words(value, most):
            return value.strip()[:most] or None if isinstance(value, str) else None

        with self.lock:
            if self.job is None or report.get("channel_id") != self.job[1]:
                return False
            channel_id, self.job = self.job[1], None
            now = self.clock()
            before = self.last() or {}
            if report.get("status") != "ok":
                error = words(report.get("error"), 500) or "the read failed"
                self.retry_at = now + min(RETRY * 2 ** min(self.errors, 10), RETRY_MOST)
                self.errors += 1
                self.db.set_meta("youtube_channels_last", json.dumps({"at": now, "error": error}))
                if before.get("error") != error:
                    self.watcher.say("warning", f"Channels on YouTube: {error}")
                return False
            self.errors = 0
            subs, videos = number(report.get("subscribers")), number(report.get("videos"))
            unavailable = words(report.get("unavailable"), 300)
            self.db.execute("UPDATE youtube_channels SET subs=?, unavailable=?, read=? WHERE channel_id=?",
                            (subs, unavailable, now, channel_id))
            about = report.get("about")
            if isinstance(about, dict):
                self.db.execute(
                    "UPDATE youtube_channels SET views=?, joined=?, country=?, about_read=? WHERE channel_id=?",
                    (number(about.get("views")), words(about.get("joined"), 10), words(about.get("country"), 80), now,
                     channel_id))
                exact = number(about.get("videos"))
                if exact is not None:
                    videos, report = exact, {**report, "videos_rounded": False}
            if videos is not None:
                # A rounded "18K videos" doesn't replace an exact number the About panel gave.
                self.db.execute("UPDATE youtube_channels SET videos=? WHERE channel_id=? AND (videos IS NULL OR ?)",
                                (videos, channel_id, int(not report.get("videos_rounded"))))
            if subs:
                # The last count above 0, for when neither YouTube nor TubeArchivist gives one.
                self.db.execute("UPDATE channel_subscribers SET real_subs=?, real_at=? WHERE channel_id=?",
                                (subs, now, channel_id))
            self.db.set_meta("youtube_channels_last", json.dumps({"at": now, "error": None}))
            if before.get("error"):
                self.watcher.say("info", "Channels on YouTube can be read again")
            return True

    # -- for the apps and the page -------------------------------------------------------------

    def details(self) -> dict[str, dict]:
        """What GET /api/channels/sizes gives as each channel's `youtube` (contract v0.21)."""
        return {r["channel_id"]: {
            "videos": r["videos"], "views": r["views"], "joined": r["joined"], "country": r["country"],
            "unavailable": r["unavailable"], "read": iso(r["read"]),
            "about_read": iso(r["about_read"]) if r["about_read"] else None,
        } for r in self.db.all("SELECT * FROM youtube_channels WHERE read IS NOT NULL")}

    def last(self) -> dict | None:
        try:
            return json.loads(self.db.get_meta("youtube_channels_last") or "null")
        except ValueError:
            return None

    def summary(self) -> dict:
        channels = self._channels()
        after = float(self.db.get_meta("youtube_channels_after") or 0)
        read = [c for c in channels if c["read"] is not None and c["read"] >= after]
        return {"channels": len(channels), "read": len(read),
                "counts": sum(1 for c in read if c["subs"] is not None),
                "unavailable": sum(1 for c in read if c["unavailable"]),
                "none": sum(1 for c in read if c["subs"] is None and not c["unavailable"]),
                "retry_at": self.retry_at if self.retry_at > self.clock() else None, "last": self.last()}
