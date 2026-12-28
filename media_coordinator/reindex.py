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
`date_downloaded`, so a video isn't counted again, and each is taken on once per setting.

**The list (0.30.0, the user, 2026-12-28).** A video due goes on a list, and comes off it once
TubeArchivist has reindexed it: once its `vid_last_refresh` has changed, the only sign of it. What's
still on the list goes along the next time a reindex is asked for, whether for another download or
at the daily time. Nothing is asked for in between.

It has to be checked, as TubeArchivist answers "started" before it has done anything (its v0.6.1
source, appsettings/src/reindex.py): it takes a video out of its queue before reading it, so one that
YouTube's bot detection stops is lost there; starting TubeArchivist empties the queue; with an invalid
cookie the task ends without doing anything. Any other error from YouTube marks the video as removed,
so one marked so stays on the list for a week, in case it wasn't.
"""

from __future__ import annotations

import datetime
import logging
import random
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
CREATE TABLE IF NOT EXISTS reindex_list (
    youtube_id TEXT PRIMARY KEY,
    refresh TEXT,                -- TubeArchivist's vid_last_refresh when it went on the list
    asks INTEGER NOT NULL,       -- how many times a reindex was asked for
    asked REAL,                  -- the last time
    added REAL NOT NULL,
    done REAL                    -- reindexed: off the list, kept a while for the Settings page
);
"""

CHECK_EVERY = 600.0
HOURS_MAX = 24 * 14
BATCH = 100
LOOK_BACK_MAX = 15 * 24 * 3600.0   # never reach further back than this for one run
KEEP_ASKED = 60 * 24 * 3600.0
OVERLAP = 3600.0             # each look reads this much before the last one's end again
REMOVED_KEPT = 7 * 24 * 3600.0   # how long one TubeArchivist marks as removed stays on the list
STILL_RUNNING = 12 * 3600.0  # asked this recently, a running task may still get to it
DAILY_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def parse_time(text) -> float | None:
    """An ISO time of TubeArchivist's; one without an offset is UTC, as Celery writes some."""
    try:
        when = datetime.datetime.fromisoformat(str(text or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return (when if when.tzinfo else when.replace(tzinfo=datetime.timezone.utc)).timestamp()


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
        self.take_over()

    def take_over(self) -> None:
        """The first start with the list: 0.29.0's jobs that weren't done go on it. Without those, so does
        what was asked in the last two weeks, as nothing checked it; the first look takes off what
        TubeArchivist did reindex."""
        if self.db.get_meta("reindex_listed") is not None:
            return
        now = self.clock()
        settings = self.settings()
        on = settings["after_hours"] or settings["daily_at"]
        if self.db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reindex_jobs'"):
            if on:
                self.db.execute("INSERT OR IGNORE INTO reindex_list(youtube_id, refresh, asks, asked, added) "
                                "SELECT youtube_id, refresh, asks, asked, added FROM reindex_jobs "
                                "WHERE state IN ('waiting', 'asked', 'gave_up')")
            self.db.execute("DROP TABLE reindex_jobs")
            self.db.execute("DELETE FROM meta WHERE key IN ('reindex_hold', 'reindex_checking')")
        elif on:
            self.db.execute("INSERT OR IGNORE INTO reindex_list(youtube_id, refresh, asks, asked, added) "
                            "SELECT youtube_id, NULL, 1, MAX(at), ? FROM reindex_asked WHERE at >= ? "
                            "GROUP BY youtube_id", (now, now - LOOK_BACK_MAX))
        self.db.set_meta("reindex_listed", str(now))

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
        if not after_hours and not daily_at:
            self.db.execute("DELETE FROM reindex_list WHERE done IS NULL")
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
                    run = self.local(now, (hour, minute), days=-1)
                if held["daily_last"] is None or held["daily_last"] < run:
                    self.db.set_meta("reindex_daily_last", str(run))
            self.db.set_meta("reindex_daily_at", text)
        else:
            self.db.execute("DELETE FROM meta WHERE key IN ('reindex_daily_at', 'reindex_daily_last')")
        self.wake.set()

    @staticmethod
    def local(now: float, when: tuple[int, int], days: int = 0) -> float:
        """That time of day, today or some days on, by the clock on the wall (summer time and all)."""
        day = datetime.datetime.fromtimestamp(now) + datetime.timedelta(days=days)
        return day.replace(hour=when[0], minute=when[1], second=0, microsecond=0).timestamp()

    # -- the work --------------------------------------------------------------------------

    def downloads_since(self, since: float) -> list[tuple[str, float, str | None]]:
        """TubeArchivist's downloads at or after a time, newest first: (YouTube ID, when, last refresh)."""
        found: list[tuple[str, float, str | None]] = []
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
                    found.append((video["youtube_id"], float(when), video.get("vid_last_refresh")))
            if not data or not paginate.get("last_page") or page >= 400:
                return found
            page += 1
        return found

    def take_on(self, videos: list[tuple[str, float, str | None]], why: str) -> int:
        """Puts each video on the list that this setting hasn't put there since it was downloaded."""
        now = self.clock()
        new = 0
        for youtube_id, downloaded, refresh in videos:
            held = self.db.one("SELECT at FROM reindex_asked WHERE youtube_id=? AND why=?", (youtube_id, why))
            if held and held["at"] >= downloaded:
                continue
            # On the list already (the other setting's): one reindex does for both.
            self.db.execute("INSERT INTO reindex_list(youtube_id, refresh, asks, added) VALUES(?, ?, 0, ?) "
                            "ON CONFLICT(youtube_id) DO UPDATE SET refresh=excluded.refresh, asks=0, asked=NULL, "
                            "added=excluded.added, done=NULL WHERE done IS NOT NULL", (youtube_id, refresh, now))
            self.db.execute("INSERT OR REPLACE INTO reindex_asked(youtube_id, why, at) VALUES(?, ?, ?)",
                            (youtube_id, why, now))
            new += 1
        return new

    def add(self, youtube_id: str, refresh: str | None) -> None:
        """(0.31.0) A video TubeArchivist marks as removed that's on YouTube after all: a reindex that works
        takes the mark off. It goes along with the next one, and doesn't start one."""
        settings = self.settings()
        if settings["after_hours"] or settings["daily_at"]:
            self.db.execute("INSERT INTO reindex_list(youtube_id, refresh, asks, added) VALUES(?, ?, 1, ?) "
                            "ON CONFLICT(youtube_id) DO UPDATE SET refresh=excluded.refresh, asks=1, asked=NULL, "
                            "added=excluded.added, done=NULL WHERE done IS NOT NULL",
                            (youtube_id, refresh, self.clock()))

    def check(self) -> None:
        """Takes off the list what TubeArchivist has reindexed since it went on, or doesn't have any more."""
        now = self.clock()
        for row in self.db.all("SELECT * FROM reindex_list WHERE done IS NULL"):
            if self.stopping.is_set():
                return
            video = self.ta.video(row["youtube_id"])
            if video is None:
                self.db.execute("DELETE FROM reindex_list WHERE youtube_id=?", (row["youtube_id"],))
                continue
            refresh = video.get("vid_last_refresh")
            if refresh and (refresh != row["refresh"] if row["refresh"]
                            else (parse_time(refresh) or 0) >= (row["asked"] or row["added"]) - 60):
                self.db.execute("UPDATE reindex_list SET done=? WHERE youtube_id=?", (now, row["youtube_id"]))
            elif video.get("active") is False and now - row["added"] >= REMOVED_KEPT:
                self.db.execute("DELETE FROM reindex_list WHERE youtube_id=?", (row["youtube_id"],))
                log.info("Reindex: %s stays removed from YouTube, off the list", row["youtube_id"])

    def send(self) -> int:
        """Asks TubeArchivist for everything on the list: the new ones first, then what's left of before."""
        rows = self.db.all("SELECT * FROM reindex_list WHERE done IS NULL ORDER BY added, youtube_id")
        new = [row["youtube_id"] for row in rows if not row["asks"]]
        left = [row for row in rows if row["asks"]]
        now = self.clock()
        if left and any(task.get("name") == "check_reindex" and task.get("status") == "PENDING"
                        for task in self.ta.task_results()):
            # Still at it: asked for again, the one being read now would be reindexed twice.
            left = [row for row in left if now - (row["asked"] or 0) >= STILL_RUNNING]
        before = [row["youtube_id"] for row in left]
        random.shuffle(before)   # one that breaks TubeArchivist's task mustn't always come before the same others
        ids = new + before
        if not ids:
            return 0
        what = " and ".join(part for part in (
            f"{len(new)} new download{'' if len(new) == 1 else 's'}" if new else "",
            f"{len(before)} it hadn't reindexed before" if before else "") if part)
        with self.activity.task("reindex", f"Asking TubeArchivist to reindex {what}",
                                f"Asked TubeArchivist to reindex {what}"):
            for start in range(0, len(ids), BATCH):
                part = ids[start:start + BATCH]
                self.ta.reindex_videos(part)
                for youtube_id in part:
                    self.db.execute("UPDATE reindex_list SET asks=asks+1, asked=? WHERE youtube_id=?", (now, youtube_id))
        self.say("info", f"Asked TubeArchivist to reindex {what}")
        return len(ids)

    def on_the_list(self, days: float = 7) -> dict:
        """For the Settings page: how many were reindexed in the last days, and what was asked for and
        is still on the list."""
        done = self.db.one("SELECT COUNT(*) AS n FROM reindex_list WHERE done >= ?",
                           (self.clock() - days * 24 * 3600,))["n"]
        left = [dict(row) for row in self.db.all(
            "SELECT * FROM reindex_list WHERE done IS NULL ORDER BY added DESC, youtube_id")]
        return {"done": done, "left": left}

    def daily_due(self, now: float) -> float | None:
        """Today's run time when it has come and hasn't run, else None."""
        settings = self.settings()
        when = parse_daily(settings["daily_at"])
        if when is None:
            return None
        run = self.local(now, when)
        if run > now:
            run = self.local(now, when, days=-1)   # yesterday's, in case it was missed (the coordinator was down)
        last = settings["daily_last"]
        if last is not None and last >= run:
            return None
        return run

    def run_once(self) -> dict:
        """One look: what TubeArchivist has reindexed goes off the list, what's due goes on it, and when
        there's something new or it's the daily time, TubeArchivist is asked for all of the list."""
        with self.lock:
            self.check()
            done = self.look()
            self.state["error"] = None
            return done

    def look(self) -> dict:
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
                              float(done_to) - OVERLAP if done_to else 0.0)
            starts.append(after_start)
        if run is not None:
            last = settings["daily_last"]
            # An hour of the last run's again: TubeArchivist lists a video some seconds after the
            # `date_downloaded` it gives it, so one could fall between two runs (0.29.0).
            daily_start = max(last - OVERLAP if last is not None else run - 24 * 3600, run - LOOK_BACK_MAX)
            starts.append(daily_start)
        if not starts:
            return done
        downloads = self.downloads_since(min(starts))
        if settings["after_hours"]:
            due_before = now - settings["after_hours"] * 3600
            due = [v for v in downloads if (settings["after_since"] or now) <= v[1] <= due_before]
            done["after"] = self.take_on(due, "after")
            self.db.set_meta("reindex_after_done", str(due_before))
        if run is not None:
            done["daily"] = self.take_on([v for v in downloads if daily_start <= v[1] <= run], "daily")
        if run is not None or self.db.one("SELECT 1 FROM reindex_list WHERE done IS NULL AND asks=0"):
            self.send()
        if run is not None:
            self.db.set_meta("reindex_daily_last", str(run))   # once asked, so that it isn't skipped for an error
        self.db.execute("DELETE FROM reindex_asked WHERE at < ?", (now - KEEP_ASKED,))
        self.db.execute("DELETE FROM reindex_list WHERE done < ?", (now - KEEP_ASKED,))
        if done["after"] or done["daily"]:
            self.state["last"] = {"at": now, **done}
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
                run = self.local(now, when)
                if run <= now:
                    run = self.local(now, when, days=1)
                wait = min(wait, max(1.0, run - now + 1))
            self.wake.wait(wait)
            self.wake.clear()
