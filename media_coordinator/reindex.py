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

**Checked, and asked again (0.29.0, the user, 2026-12-28).** TubeArchivist answers "started" before it
has done anything, and a lot can stop it (its v0.6.1 source, appsettings/src/reindex.py):

- It takes a video out of its queue before reading it, so when YouTube's bot detection stops the
  task, that video is lost and the rest wait in the queue until something starts the task again.
- Starting TubeArchivist empties the queue (`ta_startup`).
- With an invalid cookie the task ends without doing anything, and says it went well.
- Any other error from YouTube, such as its "try again later", marks the video as removed.

So each video is a job here until its `vid_last_refresh` has changed, the only sign that it was
reindexed. When the task has ended and it hasn't, it's asked again: at once if it was still in the
queue, later if YouTube refused it. After a block everything waits for a new VPN server, or an hour,
twice as long after each block in a row.
"""

from __future__ import annotations

import datetime
import json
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
CREATE TABLE IF NOT EXISTS reindex_jobs (
    youtube_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,         -- waiting, asked, done, gone, unreadable or gave_up
    refresh TEXT,                -- TubeArchivist's vid_last_refresh when it was taken on
    tries INTEGER NOT NULL,      -- times it was TubeArchivist's turn and it came to nothing
    asks INTEGER NOT NULL,       -- times asked in all
    asked REAL,
    task_id TEXT,
    next REAL NOT NULL,          -- not asked before this
    added REAL NOT NULL,
    updated REAL NOT NULL,
    note TEXT
);
CREATE INDEX IF NOT EXISTS reindex_jobs_state ON reindex_jobs(state);
"""

CHECK_EVERY = 600.0
HOURS_MAX = 24 * 14
BATCH = 100
LOOK_BACK_MAX = 15 * 24 * 3600.0   # never reach further back than this for one run
KEEP_ASKED = 60 * 24 * 3600.0
OVERLAP = 3600.0             # each look reads this much before the last one's end again
UNSTARTED = 1800.0           # how long TubeArchivist may take to begin a task
TRIES = 4                    # this many tries that came to nothing, blocks not counted
RETRY_AFTER = (3600.0, 6 * 3600.0, 24 * 3600.0)
GIVE_UP = 7 * 24 * 3600.0
HOLD_FIRST = 3600.0          # after a block with no new VPN server
HOLD_MOST = 12 * 3600.0
SAME_BLOCK = 180.0           # blocks this close together are one
STUCK = 3 * 3600.0           # a task that says it's running while nothing moves
REFUSED_TOGETHER = 3         # this many videos "removed" at once: YouTube refusing, more likely
DAILY_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def parse_time(text) -> float | None:
    """An ISO time of TubeArchivist's; one without an offset is UTC, as Celery writes some."""
    try:
        when = datetime.datetime.fromisoformat(str(text or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return (when if when.tzinfo else when.replace(tzinfo=datetime.timezone.utc)).timestamp()


def ended_how(task: dict) -> tuple[str, str]:
    """How a reindex task of TubeArchivist's ended, and its own words: `blocked`, `offline` (its
    connection was gone, as during a change of VPN server), `restart`, `error` or `ended`."""
    text = f"{task.get('result') or ''} {task.get('traceback') or ''}".lower()
    words = " ".join(str(task.get("result") or "").split())[:200]
    if "bot detection" in text or "not a bot" in text or "getting blocked" in text:
        return "blocked", words
    if "lost the internet" in text or "name resolution" in text:
        return "offline", words
    if task.get("status") == "FAILED":       # TaskManager.fail_pending, as TubeArchivist starts
        return "restart", words
    return ("ended" if task.get("status") == "SUCCESS" else "error"), words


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
        self.hold_lock = threading.Lock()
        self.state = {"error": None, "last": None}
        self.activity = NO_ACTIVITY
        self.moved: tuple | None = None      # (what the queue looked like, since when)
        self.stuck_told = False
        db.connect().executescript(SCHEMA)
        self.take_over()

    def take_over(self) -> None:
        """The first start of 0.29.0: what was asked in the last two weeks was never checked, so it's
        checked now, and asked again where nothing came of it."""
        if self.db.get_meta("reindex_checking") is not None:
            return
        now = self.clock()
        settings = self.settings()
        rows = [] if not (settings["after_hours"] or settings["daily_at"]) else self.db.all(
            "SELECT youtube_id, MAX(at) AS at FROM reindex_asked WHERE at >= ? GROUP BY youtube_id",
            (now - LOOK_BACK_MAX,))
        for row in rows:
            self.db.execute("INSERT OR IGNORE INTO reindex_jobs(youtube_id, state, refresh, tries, asks, asked, next, "
                            "added, updated) VALUES(?, 'asked', NULL, 0, 1, ?, ?, ?, ?)",
                            (row["youtube_id"], row["at"], now, now, now))
        self.db.set_meta("reindex_checking", str(now))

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
            self.db.execute("DELETE FROM reindex_jobs WHERE state IN ('waiting', 'asked')")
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

    # -- after a block ---------------------------------------------------------------------

    def hold(self) -> dict | None:
        """While set and `until` is ahead, nothing is asked. `wait` is how long the next one lasts;
        it's forgotten as soon as a video is reindexed again."""
        try:
            return json.loads(self.db.get_meta("reindex_hold") or "null")
        except ValueError:
            return None

    def blocked(self, at: float, why: str, resume: bool = False) -> None:
        with self.hold_lock:
            held = self.hold()
            if held and at <= held["at"] + SAME_BLOCK:
                if resume and not held.get("resume"):
                    self.db.set_meta("reindex_hold", json.dumps({**held, "resume": True}))
                return
            in_a_row = held and at - held["at"] < 2 * HOLD_MOST
            wait = min(HOLD_MOST, held["wait"] * 2) if in_a_row else HOLD_FIRST
            self.db.set_meta("reindex_hold", json.dumps(
                {"at": at, "until": max(at, self.clock()) + wait, "wait": wait, "why": why,
                 "resume": resume or bool(held and held.get("resume"))}))

    def let_go(self) -> None:
        """A new VPN server: no more waiting, but a block right after it still waits longer."""
        with self.hold_lock:
            held = self.hold()
            if held:
                now = self.clock()
                self.db.set_meta("reindex_hold", json.dumps({**held, "until": now}))

    def heard(self, event: dict) -> None:
        """An events listener: YouTube blocked TubeArchivist (whichever task), or it has a new server."""
        data = event.get("data") or {}
        if event.get("type") == "ta_blocked":
            self.blocked(parse_time(data.get("date_done")) or self.clock(), "YouTube blocked TubeArchivist",
                         resume=data.get("name") == "check_reindex")
            self.wake.set()
        elif event.get("type") == "vpn_server_changed" and not data.get("same_address"):
            self.let_go()
            self.wake.set()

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
        """A job for each video this setting hasn't had one for since it was downloaded."""
        now = self.clock()
        new = 0
        for youtube_id, downloaded, refresh in videos:
            held = self.db.one("SELECT at FROM reindex_asked WHERE youtube_id=? AND why=?", (youtube_id, why))
            if held and held["at"] >= downloaded:
                continue
            # One still open does for both settings: it isn't reindexed yet.
            self.db.execute("INSERT INTO reindex_jobs(youtube_id, state, refresh, tries, asks, next, added, updated) "
                            "VALUES(?, 'waiting', ?, 0, 0, ?, ?, ?) ON CONFLICT(youtube_id) DO UPDATE SET "
                            "state='waiting', refresh=excluded.refresh, tries=0, asks=0, asked=NULL, task_id=NULL, "
                            "next=excluded.next, added=excluded.added, updated=excluded.updated, note=NULL "
                            "WHERE state NOT IN ('waiting', 'asked')", (youtube_id, refresh, now, now, now))
            self.db.execute("INSERT OR REPLACE INTO reindex_asked(youtube_id, why, at) VALUES(?, ?, ?)",
                            (youtube_id, why, now))
            new += 1
        return new

    def _set(self, youtube_id: str, **values) -> None:
        values["updated"] = self.clock()
        self.db.execute(f"UPDATE reindex_jobs SET {', '.join(f'{k}=?' for k in values)} WHERE youtube_id=?",
                        (*values.values(), youtube_id))

    def follow(self) -> None:
        """What came of the videos asked for."""
        jobs = self.db.all("SELECT * FROM reindex_jobs WHERE state='asked' ORDER BY asked, youtube_id")
        if not jobs:
            self.moved = None
            return
        # The tasks before the videos: a task over by now has left each video as it stays.
        tasks = [t for t in self.ta.task_results() if t.get("name") == "check_reindex"]
        running = any(t.get("status") == "PENDING" for t in tasks)
        known = {str(t.get("task_id")) for t in tasks}
        missed, done, last_done = [], 0, 0.0
        for job in jobs:
            if self.stopping.is_set():
                return
            video = self.ta.video(job["youtube_id"])
            if video is None:
                self._set(job["youtube_id"], state="gone", note="not in TubeArchivist any more")
                continue
            refresh = video.get("vid_last_refresh")
            when = parse_time(refresh) or 0.0
            if refresh and (refresh != job["refresh"] if job["refresh"] else when >= job["asked"] - 60):
                self._set(job["youtube_id"], state="done", note=None)
                done += 1
                last_done = max(last_done, when)
            else:
                missed.append((job, video))
        if done:
            log.info("TubeArchivist reindexed %d of the %d videos asked for", done, len(jobs))
            with self.hold_lock:
                held = self.hold()
                if held and last_done > held["at"]:      # it works again
                    self.db.set_meta("reindex_hold", None)
        if not missed:
            return
        if running:
            self.watch_stuck(len(missed))
            return
        self.moved, self.stuck_told = None, False
        self.miss([(job, video) for job, video in missed
                   if str(job["task_id"]) in known or self.clock() - job["asked"] >= UNSTARTED], tasks)

    def watch_stuck(self, left: int) -> None:
        """A task that died without a word stays "running" until TubeArchivist is started again, and
        every new one gives way to it."""
        now = self.clock()
        looks = (left, self.ta.reindex_queue())
        if self.moved is None or self.moved[0] != looks:
            self.moved, self.stuck_told = (looks, now), False
        elif now - self.moved[1] >= STUCK and not self.stuck_told:
            self.stuck_told = True
            self.say("warning", "TubeArchivist says a reindex is running, but it hasn't got any further for "
                                f"{STUCK / 3600:.0f} hours. Restarting TubeArchivist clears it; the coordinator "
                                "then asks again for what's left.")

    def miss(self, missed: list, tasks: list[dict]) -> None:
        """TubeArchivist's task is over and these weren't reindexed: when to ask again, or give up."""
        now = self.clock()
        ended = [(parse_time(t.get("date_done")), *ended_how(t)) for t in tasks]
        refused = 0
        lost: dict[str, list[str]] = {"unreadable": [], "gave_up": []}
        stalled = ""
        queued = self.ta.reindex_queue()
        for job, video in missed:
            since = [(when, how, words) for when, how, words in ended if when is None or when >= job["asked"] - 1]
            block = max((when or now for when, how, _ in since if how == "blocked"), default=None)
            if block is not None:
                self.blocked(block, "YouTube blocked TubeArchivist", resume=True)
            tries, wait, note = job["tries"], 0.0, "TubeArchivist stopped before it got to it"
            if video.get("active") is False:
                refused += 1
                tries += 1
                wait = RETRY_AFTER[min(tries, len(RETRY_AFTER)) - 1]
                note = "YouTube didn't give it to TubeArchivist, which marked it as removed"
            elif queued and self.ta.reindex_state(job["youtube_id"]) == "in_queue":
                if since and all(how == "ended" for _, how, _ in since):
                    stalled = ("TubeArchivist ended its reindex without working through the queue, as it does "
                               "when its YouTube cookie isn't valid")
            elif block is not None:
                note = "YouTube's bot detection stopped TubeArchivist"
            elif any(how in ("offline", "restart") for _, how, _ in since) or not since:
                note = "TubeArchivist lost it when it was restarted, or had no connection"
            else:
                tries += 1
                wait = RETRY_AFTER[min(tries, len(RETRY_AFTER)) - 1] if tries > 1 else 0.0
                words = next((words for _, how, words in since if how == "error" and words), "")
                note = "TubeArchivist's reindex stopped on it" + (f": {words}" if words else "")
            if tries >= TRIES or now - job["added"] >= GIVE_UP:
                state = "unreadable" if video.get("active") is False else "gave_up"
                self._set(job["youtube_id"], state=state, tries=tries, note=note)
                lost[state].append(video.get("title") or job["youtube_id"])
            else:
                self._set(job["youtube_id"], state="waiting", tries=tries, next=now + wait, note=note,
                          refresh=video.get("vid_last_refresh"))
        if refused >= REFUSED_TOGETHER:
            self.blocked(now, f"YouTube refused {refused} videos at once")
        elif stalled:
            self.blocked(now, stalled)
        for state, titles in lost.items():
            if titles:
                more = f" and {len(titles) - 3} more" if len(titles) > 3 else ""
                self.say("warning", ("YouTube doesn't give TubeArchivist these any more, so they weren't reindexed: "
                                     if state == "unreadable" else "Gave up on having these reindexed: ")
                         + "; ".join(titles[:3]) + more)

    def send(self) -> int:
        """Asks TubeArchivist for what's waiting, at most a batch under way at a time, so that a block
        leaves the rest here."""
        now = self.clock()
        held = self.hold()
        if held and held["until"] > now:
            return 0
        under_way = self.db.one("SELECT COUNT(*) AS n FROM reindex_jobs WHERE state='asked'")["n"]
        rows = self.db.all("SELECT * FROM reindex_jobs WHERE state='waiting' AND next <= ? "
                           "ORDER BY tries, added, youtube_id LIMIT ?", (now, max(0, BATCH - under_way)))
        if rows:
            ids = [row["youtube_id"] for row in rows]
            what = f"{len(ids)} new download{'' if len(ids) == 1 else 's'}"
            with self.activity.task("reindex", f"Asking TubeArchivist to reindex {what}",
                                    f"Asked TubeArchivist to reindex {what}"):
                task_id = self.ta.reindex_videos(ids)
            for youtube_id in ids:
                self.db.execute("UPDATE reindex_jobs SET state='asked', asked=?, task_id=?, asks=asks+1, updated=? "
                                "WHERE youtube_id=?", (now, task_id, now, youtube_id))
            again = sum(1 for row in rows if row["asks"])
            self.say("info", f"Asked TubeArchivist to reindex {what}"
                             + (f", {again} of them again" if again else ""))
        if held and held.get("resume"):
            # Its own reindex was stopped too. Asking for videos starts it again; so does asking for none.
            if not rows and self.ta.reindex_queue():
                self.ta.reindex_videos([])
                self.say("info", "Started TubeArchivist's reindex again after the block")
            with self.hold_lock:
                latest = self.hold()
                if latest and latest["at"] == held["at"]:
                    self.db.set_meta("reindex_hold", json.dumps({**latest, "resume": False}))
        return len(rows)

    def counts(self, days: float = 7) -> dict:
        """For the Settings page: how the last days' videos fared, and those with trouble."""
        since = self.clock() - days * 24 * 3600
        counts = {row["state"]: row["n"] for row in self.db.all(
            "SELECT state, COUNT(*) AS n FROM reindex_jobs WHERE updated >= ? OR state IN ('waiting', 'asked') "
            "GROUP BY state", (since,))}
        trouble = [dict(row) for row in self.db.all(
            "SELECT * FROM reindex_jobs WHERE note IS NOT NULL AND ((state IN ('unreadable', 'gave_up') AND updated >= ?) "
            "OR state IN ('waiting', 'asked')) ORDER BY updated DESC, youtube_id LIMIT 8", (since,))]
        return {"counts": counts, "trouble": trouble}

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
        """One look: what came of the videos asked for, the 'after' videos due, the day's run when its
        time has come, and then TubeArchivist asked for what's waiting."""
        with self.lock:
            self.follow()
            done = self.look()
            self.send()
            self.state["error"] = None
            return done

    def look(self) -> dict:
        """Takes on the videos due."""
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
            self.db.set_meta("reindex_daily_last", str(run))
        self.db.execute("DELETE FROM reindex_asked WHERE at < ?", (now - KEEP_ASKED,))
        self.db.execute("DELETE FROM reindex_jobs WHERE updated < ? AND state NOT IN ('waiting', 'asked')",
                        (now - KEEP_ASKED,))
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
            held = self.hold()
            if held and held["until"] > now:
                wait = min(wait, held["until"] - now + 1)
            self.wake.wait(wait)
            self.wake.clear()
