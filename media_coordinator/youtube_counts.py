"""Channels' subscriber counts from the YouTube Data API (0.25.0, asked for by the user, 2026-12-27).

TubeArchivist reads a channel's count at its own reindex, which can be weeks old, and now and then
gets 0. With a Data API key saved on the Settings page, every channel's count is looked up once a
day instead (`channels.list`, 1 unit of the free 10,000 a day for up to 50 channels). YouTube's
feeds don't have the count.

The coordinator never asks YouTube itself: it hands the lookup to the feed reader, between feeds, so
it leaves through the feed reader's own way out. The key is kept in the database (mode 600) and goes
to the feed reader with each job; the reader doesn't keep it.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time

from . import youtube

log = logging.getLogger("media_coordinator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS youtube_counts (
    channel_id TEXT PRIMARY KEY,
    subs INTEGER,              -- NULL while the channel hides its count, or YouTube doesn't give the channel
    hidden INTEGER NOT NULL DEFAULT 0,
    missing INTEGER NOT NULL DEFAULT 0,
    read REAL NOT NULL
);
"""

BATCH = 50                     # channels.list takes at most 50 IDs a call
EVERY = 24 * 3600.0
ALONG = 20 * 3600.0            # ones this old go along with a call that's made anyway
LEASE = 120.0                  # a job not reported back by then is handed out again
RETRY = 3600.0                 # after an error
FRESH = 3 * 24 * 3600.0        # a count older than this gives way to TubeArchivist's again
KEY = re.compile(r"[A-Za-z0-9_.\-]{20,200}")


class YouTubeCounts:
    def __init__(self, db, connections, watcher, clock=time.time):
        self.db = db
        self.connections = connections
        self.watcher = watcher
        self.clock = clock
        self.lock = threading.Lock()
        self.job: tuple[float, list[str]] | None = None    # (handed out, channel IDs)
        self.retry_at = 0.0
        db.connect().executescript(SCHEMA)

    # -- the key ---------------------------------------------------------------------------

    def key(self) -> str | None:
        return self.connections.youtube_key()

    def set_key(self, key: str | None) -> None:
        if key is not None and not KEY.fullmatch(key):
            raise ValueError("that doesn't look like a Google API key")
        self.connections.set_youtube_key(key)
        self.db.execute("DELETE FROM meta WHERE key='youtube_counts_last'")
        if key is None:
            self.db.execute("DELETE FROM youtube_counts")
        else:
            self.read_now()

    def read_now(self) -> None:
        """Every channel's count again, starting with the feed reader's next question."""
        with self.lock:
            self.db.set_meta("youtube_counts_after", str(self.clock()))
            self.retry_at = 0.0
            self.job = None

    # -- the feed reader's calls -------------------------------------------------------------

    def _channels(self) -> list[tuple[str, float | None]]:
        """Every channel TubeArchivist had at the last read of its channels, longest unread first."""
        rows = self.db.all(
            "SELECT c.channel_id, y.read FROM channel_subscribers c LEFT JOIN youtube_counts y USING(channel_id) "
            "WHERE c.seen >= (SELECT MAX(seen) FROM channel_subscribers) - 1 "
            "ORDER BY y.read IS NOT NULL, y.read, c.channel_id")
        return [(r["channel_id"], r["read"]) for r in rows if youtube.CHANNEL_ID.fullmatch(r["channel_id"])]

    def claim(self, reader_has_key: bool = False) -> dict | None:
        """The next channels to look up, or None. `api_key` is null when the reader uses its own."""
        key = self.key()
        if not key and not reader_has_key:
            return None
        with self.lock:
            now = self.clock()
            if now < self.retry_at or (self.job and now - self.job[0] < LEASE):
                return None
            if self.watcher.api_calls_today() >= self.watcher.cfg.api_daily_limit:
                return None
            after = float(self.db.get_meta("youtube_counts_after") or 0)

            def older(read, age):
                return read is None or read < max(now - age, after)
            channels = self._channels()
            if not any(older(read, EVERY) for _, read in channels):
                return None
            ids = [channel_id for channel_id, read in channels if older(read, ALONG)][:BATCH]
            self.job = (now, ids)
        return {"channel_ids": ids, "api_key": key}

    def report(self, report: dict) -> int:
        """What a lookup gave. Returns how many counts were kept."""
        with self.lock:
            self.watcher.count_api_calls(1)
            if self.job is None:
                return 0
            ids, self.job = self.job[1], None
            now = self.clock()
            found = {}
            for item in report.get("counts") or []:
                if not isinstance(item, dict) or item.get("channel_id") not in ids:
                    continue
                subs = item.get("subscribers")
                if isinstance(subs, bool) or not isinstance(subs, int) or not 0 <= subs < 10 ** 12:
                    subs = None
                found[item["channel_id"]] = (subs, bool(item.get("hidden")))
            error = None
            if report.get("status") != "ok":
                error = str(report.get("error") or "the lookup failed")[:500]
            elif not found and len(ids) >= 5:
                error = "the Data API gave none of the channels asked for"
            before = self.last()
            if error:
                self.retry_at = now + RETRY
                self.db.set_meta("youtube_counts_last", json.dumps({"at": now, "error": error}))
                if (before or {}).get("error") != error:
                    self.watcher.say("warning", f"Subscriber counts from YouTube: {error}")
                return 0
            for channel_id in ids:
                subs, hidden = found.get(channel_id, (None, False))
                self.db.execute("INSERT OR REPLACE INTO youtube_counts(channel_id, subs, hidden, missing, read) "
                                "VALUES(?, ?, ?, ?, ?)",
                                (channel_id, subs, int(hidden), int(channel_id not in found), now))
                if subs:
                    # The last count above 0, for when neither YouTube nor TubeArchivist gives one.
                    self.db.execute("UPDATE channel_subscribers SET real_subs=?, real_at=? WHERE channel_id=?",
                                    (subs, now, channel_id))
            self.db.set_meta("youtube_counts_last", json.dumps({"at": now, "error": None}))
            if (before or {}).get("error"):
                self.watcher.say("info", "Subscriber counts from YouTube work again")
            return len(found)

    # -- for the page ------------------------------------------------------------------------

    def last(self) -> dict | None:
        try:
            return json.loads(self.db.get_meta("youtube_counts_last") or "null")
        except ValueError:
            return None

    def summary(self) -> dict:
        channels = {channel_id for channel_id, _ in self._channels()}
        rows = [r for r in self.db.all("SELECT * FROM youtube_counts") if r["channel_id"] in channels]
        return {"channels": len(channels), "counts": sum(1 for r in rows if r["subs"] is not None),
                "hidden": sum(1 for r in rows if r["hidden"]), "missing": sum(1 for r in rows if r["missing"]),
                "last": self.last()}
