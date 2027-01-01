"""Whether a video TubeArchivist marks as removed from YouTube is (0.31.0, the user, 2026-12-28).

TubeArchivist marks a video `active: false` after any error from YouTube but bot detection, a "try
again later" too. So the coordinator finds out for itself: the feed reader asks YouTube's internal
API about each (`youtube.fetch_video()`), through its own way out, and only a video that can't be
watched there is on the list the apps get and in the notifications.

- **The first time,** every video marked so is checked; after that each new one. None is on the list,
  or told of, before its first answer.
- **Listed at once,** with a reason: `removed`, `account_terminated`, `private` or `members_only`. It's
  asked again a day later, and taken off the list if it's there after all.
- **Members only is apart** (0.37.0, the user, 2027-01-02): YouTube still has those, so they're not
  unavailable. They're asked about again every week, as one can be opened to everybody or taken down.
  Going from members only to one of the others is listed anew and told of, as it's gone only then.
- **There after all:** it goes on the list of videos to reindex, as only a reindex that works takes
  TubeArchivist's mark off. While the mark stays it's asked about again every month.
- **Slowly** (0.34.0): one about every 5 minutes, at uneven intervals. YouTube's player is where its bot
  detection is, and two a minute (0.31.0) drew it.
- **No answer** (bot detection, too many requests, words it doesn't know) decides nothing.
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time

from . import youtube
from .events import iso

log = logging.getLogger("media_coordinator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS removed_checks (
    youtube_id TEXT PRIMARY KEY,   -- every video in removed_videos
    verdict TEXT,                  -- one of LISTED or available; NULL before the first answer
    words TEXT,                    -- YouTube's own
    checked REAL,                  -- the last answer
    since REAL,                    -- on the list from then
    next REAL,                     -- asked again from then; NULL for not again
    again INTEGER NOT NULL,        -- asked a second time since it was listed
    quiet INTEGER NOT NULL,        -- marked before the coordinator checked, so not news
    told INTEGER NOT NULL
);
"""

LISTED = ("removed", "account_terminated", "private", "members_only")
AGAIN_AFTER = 24 * 3600.0
THERE_EVERY = 30 * 24 * 3600.0
MEMBERS_EVERY = 7 * 24 * 3600.0
UNDECIDED = 6 * 3600.0
GAP = (200.0, 400.0)       # between two, somewhere in here
LEASE = 180.0
RETRY = 900.0              # when YouTube refuses the feed reader; doubled each time, up to RETRY_MOST
RETRY_MOST = 12 * 3600.0
KINDS = {None: LISTED, "unavailable": LISTED[:3], "members_only": LISTED[3:]}    # of GET /api/removed


def in_list(kind: str | None = None) -> str:
    """The SQL for the videos of a kind, `c` being removed_checks."""
    return f"c.verdict IN ({', '.join(repr(verdict) for verdict in KINDS[kind])})"


def size_and_duration(video: dict) -> tuple[int, float]:
    """A TubeArchivist video's file in bytes and its length in seconds, 0 for what it doesn't say."""
    player = video.get("player") if isinstance(video.get("player"), dict) else {}
    size, duration = (value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0
                      for value in (video.get("media_size"), player.get("duration")))
    return int(size), float(duration)


class RemovedChecks:
    def __init__(self, db, events=None, say=None, clock=time.time):
        self.db = db
        self.events = events
        self.say = say or (lambda level, text: getattr(log, level, log.info)(text))
        self.clock = clock
        self.reindex = lambda youtube_id, refresh: None
        self.lock = threading.Lock()
        self.job: tuple[float, str] | None = None
        self.next_job = 0.0
        self.refused: str | None = None        # the video YouTube last refused to answer about
        self.errors = 0
        self.retry_at = 0.0
        db.connect().executescript(SCHEMA)
        # Up to 0.36.0 these weren't asked about after the second day. Spread over the week.
        db.execute("UPDATE removed_checks SET next=? + ABS(RANDOM() % ?) WHERE next IS NULL AND verdict='members_only'",
                   (clock(), int(MEMBERS_EVERY)))

    def follow(self, youtube_ids: list[str], quiet: bool) -> None:
        """The videos TubeArchivist marks as removed now. `quiet`: they were so before, so no news."""
        now = self.clock()
        held = {row["youtube_id"] for row in self.db.all("SELECT youtube_id FROM removed_checks")}
        conn = self.db.connect()
        conn.execute("BEGIN")
        try:
            conn.executemany("DELETE FROM removed_checks WHERE youtube_id=?",
                             [(i,) for i in held - set(youtube_ids)])
            conn.executemany("INSERT INTO removed_checks(youtube_id, next, again, quiet, told) VALUES(?, ?, 0, ?, 0)",
                             [(i, now, int(quiet)) for i in dict.fromkeys(youtube_ids) if i not in held])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def check_all(self) -> int:
        """Every one again, listed or not, starting with the feed reader's next question."""
        with self.lock:
            self.errors, self.retry_at, self.job, self.refused = 0, 0.0, None, None
            return self.db.execute("UPDATE removed_checks SET next=?, again=0", (self.clock(),)).rowcount

    # -- the feed reader's calls -------------------------------------------------------------

    def try_again(self) -> None:
        """(0.33.0) The feed reader leaves from another address now: no more waiting after a refusal."""
        with self.lock:
            self.errors, self.retry_at = 0, 0.0

    def claim(self) -> dict | None:
        """The next video to ask YouTube about: new ones first, then those never asked about. One YouTube
        refused to answer about goes last, as another may tell whether it's the video or the address."""
        with self.lock:
            now = self.clock()
            if now < self.retry_at or now < self.next_job or (self.job and now - self.job[0] < LEASE):
                return None
            for row in self.db.all("SELECT youtube_id FROM removed_checks WHERE next <= ? "
                                   "ORDER BY youtube_id IS ?, verdict IS NOT NULL, quiet, next, youtube_id",
                                   (now, self.refused)):
                if youtube.VIDEO_ID.fullmatch(row["youtube_id"]):
                    self.job, self.next_job = (now, row["youtube_id"]), now + random.uniform(*GAP)
                    return {"video_id": row["youtube_id"]}
        return None

    def report(self, report: dict) -> bool:
        """What YouTube said. Returns whether it was kept (only the video handed out is)."""
        tell = None
        with self.lock:
            if self.job is None or report.get("video_id") != self.job[1]:
                return False
            youtube_id, self.job = self.job[1], None
            now = self.clock()
            words = report.get("words") if isinstance(report.get("words"), str) else ""
            words = " ".join(words.split())[:300] or None
            before = self.last() or {}
            if report.get("status") != "ok":
                error = str(report.get("error") or "the check failed")[:300]
                self.retry_at = now + min(RETRY * 2 ** min(self.errors, 10), RETRY_MOST)
                self.errors += 1
                self.refused = youtube_id
                self.db.set_meta("removed_checks_last", json.dumps({"at": now, "error": error}))
                if before.get("error") != error:
                    self.say("warning", f"Checking videos removed from YouTube: {error}")
                return False
            self.errors, self.refused = 0, None
            self.db.set_meta("removed_checks_last", json.dumps({"at": now, "error": None}))
            row = self.db.one("SELECT * FROM removed_checks WHERE youtube_id=?", (youtube_id,))
            if row is None:              # TubeArchivist took its mark off meanwhile
                return False
            verdict = report.get("verdict")
            if verdict in LISTED:
                was = row["verdict"] if row["verdict"] in LISTED else None
                members = verdict == "members_only"
                # from members only to gone, or back: another list, so as new there
                listed = was is not None and (was == "members_only") == members
                gone_now = was == "members_only" and not members
                second = listed and now - (row["since"] or now) >= AGAIN_AFTER / 2
                self.db.execute(
                    "UPDATE removed_checks SET verdict=?, words=?, checked=?, since=?, next=?, again=?, told=1 "
                    "WHERE youtube_id=?",
                    (verdict, words, now, row["since"] if listed else now,
                     now + AGAIN_AFTER if not second else now + MEMBERS_EVERY if members else None,
                     int(second), youtube_id))
                if gone_now or (not row["told"] and not row["quiet"]):
                    tell = (youtube_id, verdict, words, was)
            elif verdict == "available":
                if row["verdict"] != "available":
                    log.info("%s is marked as removed in TubeArchivist, but it's on YouTube", youtube_id)
                self.db.execute(
                    "UPDATE removed_checks SET verdict='available', words=?, checked=?, since=NULL, next=?, again=0, "
                    "quiet=0, told=0 WHERE youtube_id=?", (words, now, now + THERE_EVERY, youtube_id))
                self.reindex(youtube_id, self._video(youtube_id).get("vid_last_refresh"))
            else:
                self.db.execute("UPDATE removed_checks SET next=?, words=COALESCE(words, ?) WHERE youtube_id=?",
                                (now + UNDECIDED, words, youtube_id))
                log.info("YouTube's answer about %s decides nothing: %s", youtube_id, words)
        if tell:
            self.tell(*tell)
        return True

    def _video(self, youtube_id: str) -> dict:
        row = self.db.one("SELECT video FROM removed_videos WHERE youtube_id=?", (youtube_id,))
        return json.loads(row["video"]) if row else {}

    def tell(self, youtube_id: str, reason: str, words: str | None, was: str | None = None) -> None:
        video = self._video(youtube_id)
        channel = video.get("channel") if isinstance(video.get("channel"), dict) else {}
        what = {"private": "Private on YouTube now", "members_only": "For members only on YouTube now"}.get(
            reason, "Removed from YouTube")
        self.say("info", f"{what}: {video.get('title') or youtube_id}")
        if self.events is not None:
            self.events.add("video_removed", {
                "youtube_id": youtube_id, "title": video.get("title"), "channel_id": channel.get("channel_id"),
                "channel": channel.get("channel_name"), "published": video.get("published"),
                "reason": reason, "words": words, "was": was})

    # -- for the apps and the page -------------------------------------------------------------

    @staticmethod
    def details(row) -> dict:
        """What each video of GET /api/removed has as `unavailable` (contract v0.24)."""
        return {"reason": row["verdict"], "words": row["words"], "since": iso(row["listed_since"]),
                "checked": iso(row["checked"])}

    def counts(self) -> dict:
        """(0.37.0) How many videos there are for each reason, with their size and playing time."""
        found = {reason: {"videos": 0, "media_size": 0, "duration": 0.0} for reason in LISTED}
        for row in self.db.all("SELECT c.verdict, v.video FROM removed_videos v JOIN removed_checks c "
                               f"ON c.youtube_id=v.youtube_id AND {in_list()}"):
            size, duration = size_and_duration(json.loads(row["video"]))
            entry = found[row["verdict"]]
            entry["videos"] += 1
            entry["media_size"] += size
            entry["duration"] = round(entry["duration"] + duration, 3)
        return found

    def last(self) -> dict | None:
        try:
            return json.loads(self.db.get_meta("removed_checks_last") or "null")
        except ValueError:
            return None

    def summary(self) -> dict:
        counts = {row["verdict"]: row["n"] for row in self.db.all(
            "SELECT verdict, COUNT(*) AS n FROM removed_checks GROUP BY verdict")}
        return {"marked": sum(counts.values()), "checking": counts.get(None, 0),
                "available": counts.get("available", 0), "listed": sum(counts.get(v, 0) for v in LISTED),
                "counts": counts, "last": self.last(),
                "retry_at": self.retry_at if self.retry_at > self.clock() else None}
