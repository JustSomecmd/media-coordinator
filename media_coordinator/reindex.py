"""Reindexing new downloads (asked for by the user, 2026-12-17).

A video's details on YouTube often change in its first hours: the title and thumbnail are
swapped, chapters and SponsorBlock segments come in, and comments and likes grow. TubeArchivist
keeps what it read at the download and refreshes a video only by its own schedule. Two settings,
each on its own, ask TubeArchivist to reindex new downloads:

- **Some hours after each download:** every video TubeArchivist downloaded since the setting was
  turned on is reindexed once, that many hours after its download (checked every 10 minutes).
- **Every day at a time:** at that time (the server's local time) every video downloaded since the
  last such run is reindexed together; the first run takes the 24 hours before it.

The downloads come from TubeArchivist's own list newest first (`GET /api/video/?sort=downloaded`,
`date_downloaded`), so every download counts, whoever queued it. The reindex is TubeArchivist's
(`POST /api/refresh/` with the video IDs), as its pages ask for it. A reindex doesn't change
`date_downloaded`, so a video isn't counted again, and each is asked once per setting.
"""

from __future__ import annotations

import datetime
import logging
import re
import threading
import time

from .activity import NO_ACTIVITY
from .ta import TAError

log = logging.getLogger("media_coordinator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS reindex_asked (
    youtube_id TEXT NOT NULL,
    why TEXT NOT NULL,           -- after or daily
    at REAL NOT NULL,
    PRIMARY KEY (youtube_id, why)
);
"""

CHECK_EVERY = 600.0
HOURS_MAX = 24 * 14
BATCH = 100
LOOK_BACK_MAX = 15 * 24 * 3600.0   # never reach further back than this for one run
KEEP_ASKED = 60 * 24 * 3600.0
DAILY_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def parse_daily(text: str | None) -> tuple[int, int] | None:
    match = DAILY_RE.match((text or "").strip())
    return (int(match.group(1)), int(match.group(2))) if match else None


class Reindexer(threading.Thread):
    def __init__(self, db, ta, stopping: threading.Event, say=None, clock=time.time):
        super().__init__(name="reindex", daemon=True)
        self.db = db
        self.ta = ta
        self.stopping = stopping
        self.clock = clock
        self.say = say or (lambda level, text: getattr(log, level, log.info)(text))
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.state = {"error": None, "last": None}
        self.activity = NO_ACTIVITY
        db.connect().executescript(SCHEMA)

    # -- settings --------------------------------------------------------------------------

    def settings(self) -> dict:
        hours = self.db.get_meta("reindex_after_hours")
        return {"after_hours": int(hours) if hours else None,
                "daily_at": self.db.get_meta("reindex_daily_at") or None,
                "after_since": float(self.db.get_meta("reindex_after_since") or 0) or None,
                "daily_last": float(self.db.get_meta("reindex_daily_last") or 0) or None}

    def set(self, after_hours: int | None, daily_at: str | None) -> None:
        """Turn either on or off. Turning 'after' on counts downloads from now on, so the library
        already there isn't reindexed all at once."""
        now = self.clock()
        held = self.settings()
        if after_hours:
            if not 1 <= after_hours <= HOURS_MAX:
                raise ValueError(f"the hours should be 1 to {HOURS_MAX}")
            self.db.set_meta("reindex_after_hours", str(after_hours))
            if held["after_hours"] is None:
                self.db.set_meta("reindex_after_since", str(now))
        else:
            self.db.execute("DELETE FROM meta WHERE key IN ('reindex_after_hours', 'reindex_after_since')")
        if daily_at:
            if parse_daily(daily_at) is None:
                raise ValueError("the time should be like 23:30")
            hour, minute = parse_daily(daily_at)
            text = f"{hour:02d}:{minute:02d}"
            if text != held["daily_at"]:
                # From the last time that came, so turning it on doesn't run at once for a time
                # already past; the first run then covers the 24 hours before it.
                local = datetime.datetime.fromtimestamp(now)
                run = local.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp()
                if run > now:
                    run -= 24 * 3600
                if held["daily_last"] is None or held["daily_last"] < run:
                    self.db.set_meta("reindex_daily_last", str(run))
            self.db.set_meta("reindex_daily_at", text)
        else:
            self.db.execute("DELETE FROM meta WHERE key IN ('reindex_daily_at', 'reindex_daily_last')")
        self.wake.set()

    # -- the work --------------------------------------------------------------------------

    def downloads_since(self, since: float) -> list[tuple[str, float]]:
        """TubeArchivist's downloads at or after a time, newest first: (YouTube ID, when)."""
        found: list[tuple[str, float]] = []
        page = 1
        while not self.stopping.is_set():
            data, paginate = self.ta.video_page(page, sort="downloaded", order="desc")
            for video in data:
                when = video.get("date_downloaded")
                if not isinstance(when, (int, float)):
                    continue
                if when < since:
                    return found
                if video.get("youtube_id"):
                    found.append((video["youtube_id"], float(when)))
            if not data or not paginate.get("last_page") or page >= 400:
                return found
            page += 1
        return found

    def ask(self, ids: list[str], why: str) -> int:
        asked = {row["youtube_id"] for row in self.db.all(
            f"SELECT youtube_id FROM reindex_asked WHERE why=? AND youtube_id IN ({','.join('?' * len(ids))})",
            (why, *ids))} if ids else set()
        todo = [i for i in dict.fromkeys(ids) if i not in asked]
        if todo:
            self.activity.begin("reindex", f"Asking TubeArchivist to reindex {len(todo)} new "
                                           f"download{'' if len(todo) == 1 else 's'}", done=0, total=len(todo))
        for start in range(0, len(todo), BATCH):
            part = todo[start:start + BATCH]
            self.ta.reindex_videos(part)
            now = self.clock()
            for youtube_id in part:
                self.db.execute("INSERT OR REPLACE INTO reindex_asked(youtube_id, why, at) VALUES(?, ?, ?)",
                                (youtube_id, why, now))
            self.activity.update("reindex", done=start + len(part))
        if todo:
            self.activity.end("reindex", f"Asked TubeArchivist to reindex {len(todo)} new "
                                         f"download{'' if len(todo) == 1 else 's'}")
        return len(todo)

    def daily_due(self, now: float) -> float | None:
        """Today's run time when it has come and hasn't run, else None."""
        settings = self.settings()
        when = parse_daily(settings["daily_at"])
        if when is None:
            return None
        local = datetime.datetime.fromtimestamp(now)
        run = local.replace(hour=when[0], minute=when[1], second=0, microsecond=0).timestamp()
        if run > now:
            run -= 24 * 3600   # yesterday's, in case it was missed (the coordinator was down)
        last = settings["daily_last"]
        if last is not None and last >= run:
            return None
        return run

    def run_once(self) -> dict:
        """One look: the 'after' videos due, and the day's run when its time has come."""
        with self.lock:
            now = self.clock()
            settings = self.settings()
            done = {"after": 0, "daily": 0}
            run = self.daily_due(now)
            starts = []
            if settings["after_hours"]:
                # Only back to where the last run's "due" line was (less an hour), not the whole
                # look-back each time: what's older was asked already (0.18.1).
                done_to = self.db.get_meta("reindex_after_done")
                after_start = max(settings["after_since"] or now, now - LOOK_BACK_MAX,
                                  float(done_to) - 3600 if done_to else 0.0)
                starts.append(after_start)
            if run is not None:
                last = settings["daily_last"]
                daily_start = max(last if last is not None else run - 24 * 3600, run - LOOK_BACK_MAX)
                starts.append(daily_start)
            if not starts:
                return done
            downloads = self.downloads_since(min(starts))
            if settings["after_hours"]:
                due_before = now - settings["after_hours"] * 3600
                ids = [i for i, when in downloads if (settings["after_since"] or now) <= when <= due_before]
                done["after"] = self.ask(ids, "after")
                self.db.set_meta("reindex_after_done", str(due_before))
            if run is not None:
                ids = [i for i, when in downloads if daily_start <= when <= run]
                done["daily"] = self.ask(ids, "daily")
                self.db.set_meta("reindex_daily_last", str(run))
            self.db.execute("DELETE FROM reindex_asked WHERE at < ?", (now - KEEP_ASKED,))
            if done["after"] or done["daily"]:
                parts = []
                if done["after"]:
                    parts.append(f"{done['after']} {settings['after_hours']} hours after their download")
                if done["daily"]:
                    parts.append(f"{done['daily']} downloaded since the last daily run")
                self.say("info", "Asked TubeArchivist to reindex " + " and ".join(parts))
            self.state.update(error=None, last={"at": now, **done})
            return done

    def run(self) -> None:
        while not self.stopping.is_set():
            if self.ta.has_token():
                try:
                    self.run_once()
                except TAError as err:
                    self.state["error"] = str(err)
                    log.info("Reindex: %s", err)
                except Exception:  # noqa: BLE001 - keep the thread going
                    log.exception("Reindex went wrong")
            now = self.clock()
            wait = CHECK_EVERY
            when = parse_daily(self.settings()["daily_at"])
            if when is not None:
                local = datetime.datetime.fromtimestamp(now)
                run = local.replace(hour=when[0], minute=when[1], second=0, microsecond=0).timestamp()
                if run <= now:
                    run += 24 * 3600
                wait = min(wait, max(1.0, run - now + 1))
            self.wake.wait(wait)
            self.wake.clear()
