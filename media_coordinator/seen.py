"""Seen videos (asked for by the user through the Tubedroid chat, 2026-12-20).

A video is seen once its video page has been opened on any device. Playing it or marking it
watched doesn't count, by the user's choice. The apps send `POST /api/seen` as a page opens, and
the account's list is kept here, so every device's badges agree.

- **A starting point (`since`):** set when the feature first starts. Every video downloaded before
  it counts as seen, so the first start marks everything already there as seen. The Settings page
  can set it to now again ("mark everything seen"), which also clears the list.
- **Unseen per channel:** the downloads after `since` (TubeArchivist's own list newest first,
  `GET /api/video/?sort=downloaded`, `date_downloaded`) less the seen ones. TubeArchivist's first
  page is looked at every minute (0.17.1), which catches downloads TubeArchivist does by itself as
  well as those the coordinator queued. Since 0.18.1 a new download is read alone (the pages down
  to the newest already held), and the downloads are read whole only when TubeArchivist's total
  isn't what the new ones make it (a video deleted), at the start, and every 6 hours.
- **`seen_changed` event:** when a device opens unseen videos, and when a read changes a channel's
  count, with the channels' new counts.
- **Unseen again (0.17.0, the Tubedroid chat's note of 2026-12-20):** `POST /api/seen/unseen` takes
  the seen mark off, until a device opens the page anew. A video downloaded before `since` is seen
  by its date alone, so one marked unseen is kept in `seen_unmarked` with its channel (looked up in
  TubeArchivist) and counted there until it's opened, deleted from TubeArchivist, or everything is
  marked seen.
"""

from __future__ import annotations

import logging
import re
import threading
import time

from .activity import NO_ACTIVITY
from .events import Events, iso
from .ta import TAError

log = logging.getLogger("media_coordinator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_videos (
    youtube_id TEXT PRIMARY KEY,
    at REAL NOT NULL,
    device TEXT
);
CREATE TABLE IF NOT EXISTS seen_downloads (
    youtube_id TEXT PRIMARY KEY,
    channel_id TEXT,
    downloaded REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS seen_downloads_channel ON seen_downloads(channel_id);
CREATE TABLE IF NOT EXISTS seen_unmarked (
    youtube_id TEXT PRIMARY KEY,
    channel_id TEXT,
    at REAL NOT NULL,
    device TEXT
);
"""

# what counts as unseen if no device opened it: new downloads, and older videos marked unseen
CANDIDATES = ("(SELECT youtube_id, channel_id FROM seen_downloads UNION "
              "SELECT youtube_id, channel_id FROM seen_unmarked WHERE youtube_id NOT IN "
              "(SELECT youtube_id FROM seen_downloads))")

READ_EVERY = 6 * 3600.0     # a whole read; the minute's look catches the rest (0.18.1)
READ_AFTER_DOWNLOAD = 30.0
YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{11}")   # only these are looked up in TubeArchivist
NEWEST_EVERY = 60.0          # a look at TubeArchivist's newest download
PAGES_MAX = 400
POST_MAX = 500
EVENT_IDS_MAX = 200          # so an event fits UnifiedPush's 4 KB with its channels
EVENT_CHANNELS_MAX = 40


class Seen(threading.Thread):
    def __init__(self, db, events: Events, ta, stopping: threading.Event, clock=time.time):
        super().__init__(name="seen", daemon=True)
        self.db = db
        self.events = events
        self.ta = ta
        self.stopping = stopping
        self.on_videos = None   # (0.22.0) Lists.note_videos: new downloads into the channels' lists
        self.on_deleted = None  # (0.22.0) Lists.read_soon: a video was deleted
        self.clock = clock
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.activity = NO_ACTIVITY
        self.next_read = 0.0
        self.next_look = 0.0
        self.state = {"error": None}
        db.connect().executescript(SCHEMA)
        if not self.db.get_meta("seen_since"):
            self.db.set_meta("seen_since", str(self.clock()))

    # -- what's kept ---------------------------------------------------------------------------

    def since(self) -> float:
        return float(self.db.get_meta("seen_since") or self.clock())

    def indexed(self) -> float | None:
        value = self.db.get_meta("seen_read")
        return float(value) if value else None

    def counts(self, channel_ids: list[str] | None = None) -> dict[str, int]:
        sql = (f"SELECT d.channel_id AS channel_id, COUNT(*) AS unseen FROM {CANDIDATES} d "
               "WHERE d.channel_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM seen_videos s WHERE s.youtube_id = d.youtube_id)")
        args: tuple = ()
        if channel_ids is not None:
            if not channel_ids:
                return {}
            sql += f" AND d.channel_id IN ({','.join('?' * len(channel_ids))})"
            args = tuple(channel_ids)
        rows = self.db.all(sql + " GROUP BY d.channel_id", args)
        return {row["channel_id"]: int(row["unseen"]) for row in rows}

    def unseen_ids(self) -> set[str]:
        """(0.27.0) Every unseen video, for the topics' counts."""
        return {r["youtube_id"] for r in self.db.all(
            f"SELECT d.youtube_id FROM {CANDIDATES} d WHERE d.channel_id IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM seen_videos s WHERE s.youtube_id = d.youtube_id)")}

    def channels(self) -> dict:
        counts = self.counts()
        listed = [{"channel_id": key, "unseen": value} for key, value in counts.items() if value > 0]
        listed.sort(key=lambda entry: (-entry["unseen"], entry["channel_id"]))
        indexed = self.indexed()
        return {"since": iso(self.since()), "indexed": iso(indexed) if indexed else None,
                "unseen": sum(entry["unseen"] for entry in listed), "channels": listed}

    def which(self, youtube_ids: list[str]) -> dict:
        """Seen: opened on a device, or not a download after `since` (older, or not on the server)."""
        if not youtube_ids:
            return {"seen": [], "unseen": []}
        marks = ",".join("?" * len(youtube_ids))
        unseen = {row["youtube_id"] for row in self.db.all(
            f"SELECT d.youtube_id FROM {CANDIDATES} d WHERE d.youtube_id IN ({marks}) "
            "AND NOT EXISTS (SELECT 1 FROM seen_videos s WHERE s.youtube_id = d.youtube_id)", tuple(youtube_ids))}
        return {"seen": [y for y in youtube_ids if y not in unseen], "unseen": [y for y in youtube_ids if y in unseen]}

    # -- an app opened pages -------------------------------------------------------------------

    def opened(self, youtube_ids: list[str], device: str | None) -> dict:
        now = self.clock()
        new: list[str] = []
        ids = list(dict.fromkeys(youtube_ids))
        if ids:
            marks = ",".join("?" * len(ids))
            was_unmarked = [(r["youtube_id"], r["channel_id"]) for r in self.db.all(
                f"SELECT youtube_id, channel_id FROM seen_unmarked WHERE youtube_id IN ({marks}) "
                "AND channel_id IS NOT NULL", tuple(ids))]
        else:
            was_unmarked = []
        with self.lock:
            for youtube_id in dict.fromkeys(youtube_ids):
                cur = self.db.execute("INSERT OR IGNORE INTO seen_videos(youtube_id, at, device) VALUES(?, ?, ?)",
                                      (youtube_id, now, device))
                if cur.rowcount:
                    new.append(youtube_id)
                self.db.execute("DELETE FROM seen_unmarked WHERE youtube_id=?", (youtube_id,))
        if not new:
            return {"new": 0}
        marks = ",".join("?" * len(new))
        touched = [row["channel_id"] for row in self.db.all(
            f"SELECT DISTINCT channel_id FROM seen_downloads WHERE youtube_id IN ({marks}) AND channel_id IS NOT NULL",
            tuple(new))]
        touched += [c for y, c in was_unmarked if y in new and c not in touched]
        if touched:   # only a video that was unseen changes a count
            self.tell(new, device, touched)
        return {"new": len(new)}

    def unseen_again(self, youtube_ids: list[str], device: str | None) -> dict:
        """Take the seen mark off: the videos count as unseen until a device opens their page anew.
        A video TubeArchivist doesn't have is ignored."""
        changed: list[str] = []
        channels: list[str] = []
        for youtube_id in dict.fromkeys(youtube_ids):
            with self.lock:
                download = self.db.one("SELECT channel_id FROM seen_downloads WHERE youtube_id=?", (youtube_id,))
                marked = self.db.one("SELECT channel_id FROM seen_unmarked WHERE youtube_id=?", (youtube_id,))
            if download is None and marked is None:
                if not YOUTUBE_ID.fullmatch(youtube_id):
                    continue    # no YouTube ID, so TubeArchivist can't have it: not asked (0.18.1)
                video = self.ta.video(youtube_id)    # outside the lock: a request to TubeArchivist
                if not video:
                    continue
                channel = video.get("channel") if isinstance(video.get("channel"), dict) else {}
                channel_id = channel.get("channel_id") or video.get("channel_id")
                with self.lock:
                    self.db.execute("INSERT OR IGNORE INTO seen_unmarked(youtube_id, channel_id, at, device) "
                                    "VALUES(?, ?, ?, ?)", (youtube_id, channel_id, self.clock(), device))
                    self.db.execute("DELETE FROM seen_videos WHERE youtube_id=?", (youtube_id,))
                changed.append(youtube_id)
                if channel_id and channel_id not in channels:
                    channels.append(channel_id)
                continue
            with self.lock:
                cur = self.db.execute("DELETE FROM seen_videos WHERE youtube_id=?", (youtube_id,))
            if cur.rowcount:
                changed.append(youtube_id)
                channel_id = (download or marked)["channel_id"]
                if channel_id and channel_id not in channels:
                    channels.append(channel_id)
        if changed and channels:
            self.tell(changed, device, channels)
        return {"changed": len(changed)}

    def tell(self, youtube_ids: list[str], device: str | None, channel_ids: list[str]) -> None:
        counts = self.counts(channel_ids)
        channels = [{"channel_id": c, "unseen": counts.get(c, 0)} for c in channel_ids][:EVENT_CHANNELS_MAX]
        self.events.add("seen_changed", {"youtube_ids": youtube_ids[:EVENT_IDS_MAX], "device": device,
                                         "channels": channels})

    def mark_all(self) -> None:
        """Everything downloaded until now counts as seen: a clean start (the Settings page)."""
        with self.lock:
            before = self.counts()
            now = self.clock()
            self.db.set_meta("seen_since", str(now))
            self.db.execute("DELETE FROM seen_videos")
            self.db.execute("DELETE FROM seen_unmarked")
            self.db.execute("DELETE FROM seen_downloads WHERE downloaded < ?", (now,))
        changed = [c for c, n in before.items() if n]
        if changed:
            self.tell([], None, changed)

    # -- reading TubeArchivist -----------------------------------------------------------------

    def read(self, full: bool = True) -> int:
        """TubeArchivist's downloads after `since`, newest first. A whole read replaces the table, so
        deleted videos drop out; a read of what's new (0.18.1) stops at the newest already held and
        only adds. Answers how many downloads were added."""
        since = self.since()
        with self.lock:
            held = self.db.one("SELECT MAX(downloaded) AS newest, COUNT(*) AS n FROM seen_downloads")
        stop_at = since if full or not held["n"] else max(since, float(held["newest"]))
        found: dict[str, tuple[str | None, float]] = {}
        videos: list[dict] = []
        reached_end = False
        with self.activity.task("seen", "Counting unseen videos" if full else "Counting new downloads as unseen") as job:
            page = 1
            while not self.stopping.is_set():
                data, paginate = self.ta.video_page(page, sort="downloaded", order="desc")
                done = not data
                for video in data:
                    when = video.get("date_downloaded")
                    if not isinstance(when, (int, float)):
                        continue
                    # the newest held can share its second with one not held yet, so not "<="
                    if when < stop_at:
                        done = True
                        break
                    channel = video.get("channel") if isinstance(video.get("channel"), dict) else {}
                    if video.get("youtube_id"):
                        found[video["youtube_id"]] = (channel.get("channel_id") or video.get("channel_id"), float(when))
                        videos.append(video)
                job.update("seen", detail=f"{len(found)} downloaded since the start" if full
                           else f"{len(found)} new")
                last = int(paginate.get("last_page") or 0)
                if done or not last or page >= last:
                    reached_end = True
                    break
                if page >= PAGES_MAX:
                    log.info("Seen videos: stopped after %d pages of downloads", PAGES_MAX)
                    break
                page += 1
            else:
                return 0
        oldest = min((when for _, when in found.values()), default=None)
        with self.lock:
            if float(self.db.get_meta("seen_since") or 0) != since:
                return 0  # marked all seen meanwhile: read again later
            before = self.counts()
            held_ids = {r["youtube_id"] for r in self.db.all("SELECT youtube_id FROM seen_downloads")}
            added = len(set(found) - held_ids)
            conn = self.db.connect()
            conn.execute("BEGIN")
            try:
                if full:
                    # a read cut short at PAGES_MAX replaces only what it covered
                    floor = since if reached_end or oldest is None else oldest
                    conn.execute("DELETE FROM seen_downloads WHERE downloaded >= ?", (floor,))
                conn.executemany("INSERT OR REPLACE INTO seen_downloads(youtube_id, channel_id, downloaded) "
                                 "VALUES(?, ?, ?)", [(y, c, w) for y, (c, w) in found.items()])
                if full:
                    # seen videos no longer on the server and from before the start need no keeping
                    conn.execute("DELETE FROM seen_videos WHERE at < ? AND youtube_id NOT IN "
                                 "(SELECT youtube_id FROM seen_downloads)", (self.clock() - 30 * 86400,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            if full:
                self.db.set_meta("seen_read", str(self.clock()))
            after = self.counts()
        self.note_newest(found)
        if self.on_videos and videos:
            self.on_videos(videos)
        if full:
            self.check_unmarked(set(found))
        first = self.db.get_meta("seen_told")
        self.db.set_meta("seen_told", "1")
        changed = [c for c in set(before) | set(after) if before.get(c, 0) != after.get(c, 0)]
        if changed and first:
            self.tell([], None, sorted(changed))
        return added

    def note_newest(self, found: dict[str, tuple[str | None, float]]) -> None:
        """Each channel's newest download into the apps' channel list (0.19.0), so it's fresh within
        the minute rather than at the list's next whole read."""
        newest: dict[str, float] = {}
        for channel_id, when in found.values():
            if channel_id and when > newest.get(channel_id, 0.0):
                newest[channel_id] = when
        if not newest:
            return
        if "newest" not in {r[1] for r in self.db.all("PRAGMA table_info(channel_sizes)")}:
            return
        self.db.connect().executemany(
            "UPDATE channel_sizes SET newest=? WHERE channel_id=? AND (newest IS NULL OR newest < ?)",
            [(when, channel_id, when) for channel_id, when in newest.items()])

    def check_unmarked(self, downloads: set[str]) -> None:
        """Older videos marked unseen: dropped once TubeArchivist no longer has them."""
        for row in self.db.all("SELECT youtube_id FROM seen_unmarked ORDER BY at LIMIT 500"):
            if row["youtube_id"] in downloads or self.stopping.is_set():
                continue
            try:
                gone = self.ta.video(row["youtube_id"]) is None
            except TAError:
                return
            if gone:
                self.db.execute("DELETE FROM seen_unmarked WHERE youtube_id=?", (row["youtube_id"],))

    def look(self) -> tuple[str, int]:
        """One page of TubeArchivist's videos, newest downloaded first: its newest download, and how
        many videos TubeArchivist has in all (`paginate.total_hits`)."""
        data, paginate = self.ta.video_page(1, sort="downloaded", order="desc")
        newest = ""
        for video in data:
            if isinstance(video.get("date_downloaded"), (int, float)):
                newest = f"{video['date_downloaded']}:{video.get('youtube_id') or ''}"
                break
        return newest, int(paginate.get("total_hits") or 0)

    def newest_changed(self) -> bool:
        """Has TubeArchivist's newest download changed since the last look? The first look only
        notes it (the read at the start covers it)."""
        newest, _ = self.look()
        held = self.db.get_meta("seen_newest")
        if held == newest:
            return False
        self.db.set_meta("seen_newest", newest)
        return held is not None

    def follow(self) -> None:
        """The minute's look (0.18.1): a new download is read alone (what's new, stopping at the newest
        held); a whole read only when TubeArchivist's total isn't what the new ones make it, as
        when a video was deleted."""
        newest, total = self.look()
        held_newest = self.db.get_meta("seen_newest")
        held_total = self.db.get_meta("seen_total")
        if held_newest == newest and held_total == str(total):
            return
        if held_newest is None or held_total is None:
            self.read(full=True)
        else:
            added = self.read(full=False) if held_newest != newest else 0
            if int(held_total) + added != total:
                self.read(full=True)
                if self.on_deleted:
                    self.on_deleted()  # (0.22.0) a channel's video list reads again soon
        self.db.set_meta("seen_newest", newest)
        self.db.set_meta("seen_total", str(total))

    def downloaded(self, event: dict) -> None:
        """An events listener: a new download is unseen; look again shortly."""
        if event.get("type") == "video_downloaded":
            self.next_look = min(self.next_look, time.monotonic() + READ_AFTER_DOWNLOAD)
            self.wake.set()

    def run(self) -> None:
        self.next_look = time.monotonic() + NEWEST_EVERY
        while not self.stopping.is_set():
            try:
                if time.monotonic() >= self.next_read and self.ta.has_token():
                    self.next_read = time.monotonic() + READ_EVERY
                    self.next_look = time.monotonic() + NEWEST_EVERY
                    self.read(full=True)
                    newest, total = self.look()
                    self.db.set_meta("seen_newest", newest)
                    self.db.set_meta("seen_total", str(total))
                    self.state["error"] = None
                elif time.monotonic() >= self.next_look and self.ta.has_token():
                    self.next_look = time.monotonic() + NEWEST_EVERY
                    self.follow()
                    self.state["error"] = None
            except TAError as err:
                self.state["error"] = str(err)
                log.info("Seen videos: %s", err)
            except Exception:  # noqa: BLE001 - keep the thread going
                log.exception("Seen videos went wrong")
            self.wake.wait(max(1.0, min(self.next_look, self.next_read) - time.monotonic()))
            self.wake.clear()
