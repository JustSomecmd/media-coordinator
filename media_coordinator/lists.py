"""Lists (phase 4): Removed from YouTube, Watch Later and featured channels, kept for the apps.

Each app used to work these out from TubeArchivist itself, on every visit to a page:

- **Removed from YouTube:** TubeArchivist marks a video `active: false` when a reindex finds it
  gone from YouTube. Its search finds those (`video: active:no`), but only 30 at most, so an app
  with more read every video page by page. The coordinator keeps the list instead:
  - it reads the video stats (`GET /api/stats/video/`, `active_false.doc_count`) every
    15 minutes, and reads the list again whole when that count changes, or a day after the last
    whole read, since one video coming back and another going would leave the count as it was;
  - a whole read is the search when it holds them all (30 or fewer), else every video page by page,
    newest first (`GET /api/video/`), or channel by channel when TubeArchivist has 10,000 videos or
    more, as it answers no page past its 10,000th result (`Pagination.MAX_RESULTS`);
  - a video found removed since the last whole read is told as a `video_removed` event.
- **Watch Later:** TubeArchivist's custom playlist named "Watch Later", as both apps find it. Its ID,
  how many of its videos TubeArchivist has, and how many of those aren't watched
  (`GET /api/video/?playlist=<id>&watch=unwatched`, which counts a partly watched video too). Read
  every minute while an app holds the stream, every 10 minutes otherwise, a few seconds after the
  coordinator writes a watched mark to TubeArchivist, and at once when an app says it changed the
  playlist (`POST /api/watch-later/changed`). A change is told as a `watch_later_changed` event.
- **Featured channels:** a few channels picked at random, each with its newest videos, for a Home
  page's carousel. TubeArchivist's channel list is kept 6 hours, each channel's newest videos
  30 minutes.
"""

from __future__ import annotations

import json
import logging
import queue
import random
import threading
import time
from datetime import datetime

from .activity import NO_ACTIVITY
from .events import Events, iso
from .playlists import slim
from .removed import IN_LIST
from .ta import TAError

log = logging.getLogger("media_coordinator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_videos (
    youtube_id TEXT PRIMARY KEY,   -- (0.22.0) every video TubeArchivist holds, with its channel
    channel_id TEXT NOT NULL,
    published REAL,                -- its `published`, as seconds since 1970, for the order
    vid_type TEXT,
    thumb_url TEXT,                -- (0.23.0) its `vid_thumb_url`, for the link table
    downloaded REAL,               -- (0.27.0) its `date_downloaded`
    category TEXT,                 -- (0.27.0) its first YouTube category
    title TEXT                     -- (0.28.0) for the search
);
CREATE TABLE IF NOT EXISTS video_objects (
    youtube_id TEXT PRIMARY KEY,
    video TEXT NOT NULL            -- (0.28.0) TubeArchivist's object without the long fields, for the search
);
CREATE INDEX IF NOT EXISTS channel_videos_channel ON channel_videos(channel_id, published);
CREATE TABLE IF NOT EXISTS removed_videos (
    youtube_id TEXT PRIMARY KEY,
    published TEXT,
    title TEXT,
    channel_id TEXT,
    video TEXT,
    seen REAL,
    since REAL
);
CREATE INDEX IF NOT EXISTS removed_published ON removed_videos(published);
CREATE TABLE IF NOT EXISTS channel_sizes (
    channel_id TEXT PRIMARY KEY,
    name TEXT,
    channel TEXT,
    media_size INTEGER NOT NULL,
    videos INTEGER NOT NULL,
    duration REAL NOT NULL
);
"""

STATS_EVERY = 15 * 60.0          # the video stats' count of removed videos
REMOVED_WHOLE_EVERY = 24 * 3600.0  # a whole read even when the count is the same
SEARCH_LIMIT = 30                # TubeArchivist's search answers at most this many
TA_RESULT_WINDOW = 10_000        # nor a page past this many results
WATCH_LATER_NAME = "watch later"
WATCH_LATER_STREAMED = 60.0      # while an app holds the stream
WATCH_LATER_IDLE = 600.0
WATCH_LATER_AFTER_WRITE = 5.0
CHANNELS_EVERY = 6 * 3600.0
CHANNEL_VIDEOS_KEEP = 1800.0
FEATURED_MAX = 20
FEATURED_VIDEOS_MAX = 25
REMOVED_PAGE = 25
SIZES_EVERY = 6 * 3600.0         # every channel's size, read whole
SIZES_FIRST = 120.0              # after a start
COUNTS_FRESH = 3 * 24 * 3600.0   # YouTube's own subscriber count is used for this long (0.26.0)
SIZES_AFTER_DOWNLOAD = 600.0     # after TubeArchivist downloads something (gathered)
REMOVED_PAGE_MAX = 100


def _published(video: dict) -> str:
    return str(video.get("published") or "")


def _channel(video: dict) -> tuple[str | None, str | None]:
    channel = video.get("channel") if isinstance(video.get("channel"), dict) else {}
    return channel.get("channel_id") or video.get("channel_id"), channel.get("channel_name")


VIDEO_TYPES = ("videos", "shorts", "streams")


def video_row(video: dict) -> tuple | None:
    """A video's line in channel_videos: ID, channel, published (seconds since 1970), type, thumbnail,
    when it was downloaded, its YouTube category and its title."""
    video_id = video.get("youtube_id")
    channel = video.get("channel") if isinstance(video.get("channel"), dict) else {}
    channel_id = channel.get("channel_id") or video.get("channel_id")
    if not video_id or not channel_id:
        return None
    published = video.get("published")
    if isinstance(published, (int, float)) and not isinstance(published, bool):
        when = float(published)
    else:
        try:
            when = datetime.fromisoformat(published.replace("Z", "+00:00")).timestamp() if isinstance(published, str) else None
        except ValueError:
            when = None
    kind = video.get("vid_type")
    thumb = video.get("vid_thumb_url")
    downloaded, category = video.get("date_downloaded"), video.get("category")
    return (video_id, channel_id, when, kind if kind in VIDEO_TYPES else None,
            thumb if isinstance(thumb, str) and thumb else None,
            float(downloaded) if isinstance(downloaded, (int, float)) and not isinstance(downloaded, bool) else None,
            category[0] if isinstance(category, list) and category and isinstance(category[0], str) else None,
            video["title"] if isinstance(video.get("title"), str) else None)


def keep_videos(conn, videos: list[tuple[tuple, str]]) -> None:
    """Keep these videos' lines and their objects (as JSON)."""
    conn.executemany("INSERT OR REPLACE INTO channel_videos(youtube_id, channel_id, published, vid_type, thumb_url, "
                     "downloaded, category, title) VALUES(?, ?, ?, ?, ?, ?, ?, ?)", [row for row, _ in videos])
    conn.executemany("INSERT OR REPLACE INTO video_objects(youtube_id, video) VALUES(?, ?)",
                     [(row[0], video) for row, video in videos])


def kept_video(video: dict) -> tuple[tuple, str] | None:
    row = video_row(video)
    return (row, json.dumps(slim(video), separators=(",", ":"))) if row else None


class Lists(threading.Thread):
    def __init__(self, db, events: Events, ta, stopping: threading.Event, clock=time.time, say=None):
        super().__init__(name="lists", daemon=True)
        self.db = db
        self.events = events
        self.ta = ta
        self.stopping = stopping
        self.clock = clock
        self.say = say or (lambda level, text: getattr(log, level, log.info)(text))
        self.streams_open = lambda: 0        # set once the web server exists
        self.checks = None              # (0.31.0) RemovedChecks: which of the marked videos are gone
        self.on_youtube = None          # what channels' own pages say, by channel (youtube_channels, 0.26.0)
        # (0.27.0) the topics: each channel's place for the sizes, and word of what changed
        self.topics_of = None
        self.on_change = lambda: None
        self.on_read_whole = lambda: None
        self.channels_soon = lambda: None    # have TubeArchivist's channels read again now
        self.progress_record = lambda youtube_id: None  # what the coordinator holds of a video's place
        self.work: queue.Queue = queue.Queue()
        self.activity = NO_ACTIVITY
        self.scan_key = "lists"
        self.lock = threading.Lock()         # one TubeArchivist read of a list at a time
        self.state = {"removed": {"reading": False, "error": None},
                      "watch_later": {"error": None},
                      "sizes": {"reading": False, "error": None}}
        self.next_sizes = time.monotonic() + SIZES_FIRST
        self.next_stats = 0.0
        self.next_watch_later = 0.0
        self.channel_list: tuple[float, list[dict]] | None = None
        self.channel_videos: dict[str, tuple[float, list[dict]]] = {}
        conn = db.connect()
        conn.executescript(SCHEMA)
        if "subscribers" not in {row[1] for row in conn.execute("PRAGMA table_info(channel_sizes)")}:
            conn.execute("ALTER TABLE channel_sizes ADD COLUMN subscribers INTEGER")   # 0.14.0
        if "newest" not in {row[1] for row in conn.execute("PRAGMA table_info(channel_sizes)")}:
            conn.execute("ALTER TABLE channel_sizes ADD COLUMN newest REAL")           # 0.19.0
        if "thumb_url" not in {row[1] for row in conn.execute("PRAGMA table_info(channel_videos)")}:
            conn.execute("ALTER TABLE channel_videos ADD COLUMN thumb_url TEXT")       # 0.23.0
        if "downloaded" not in {row[1] for row in conn.execute("PRAGMA table_info(channel_videos)")}:
            conn.execute("ALTER TABLE channel_videos ADD COLUMN downloaded REAL")      # 0.27.0
            conn.execute("ALTER TABLE channel_videos ADD COLUMN category TEXT")
        if "title" not in {row[1] for row in conn.execute("PRAGMA table_info(channel_videos)")}:
            conn.execute("ALTER TABLE channel_videos ADD COLUMN title TEXT")           # 0.28.0
        if "subscribed" not in {row[1] for row in conn.execute("PRAGMA table_info(channel_sizes)")}:
            conn.execute("ALTER TABLE channel_sizes ADD COLUMN subscribed INTEGER")    # 0.27.0
            held = conn.execute("SELECT channel_id, channel FROM channel_sizes WHERE channel IS NOT NULL").fetchall()
            conn.executemany("UPDATE channel_sizes SET subscribed=? WHERE channel_id=?",
                             [(int(bool(json.loads(r["channel"]).get("channel_subscribed"))), r["channel_id"])
                              for r in held])

    # -- Removed from YouTube --------------------------------------------------------------

    def removed_count_now(self) -> int:
        stats = self.ta.video_stats()
        inactive = stats.get("active_false")
        if isinstance(inactive, dict):
            return int(inactive.get("doc_count") or 0)
        return 0

    def check_removed(self, force: bool = False) -> None:
        """The stats' count; a whole read when it changed, a day has passed, or `force`."""
        count = self.removed_count_now()
        last = self.db.get_meta("removed_read")
        held = self.db.get_meta("removed_count")
        if force or not last or held is None or int(held) != count \
                or float(last) < self.clock() - REMOVED_WHOLE_EVERY:
            self.read_removed(count)

    def _scan(self) -> list[dict]:
        """Every video, keeping those marked inactive; every channel's size counted on the way."""
        found: list[dict] = []
        sizes: dict[str, list] = {}
        self._each_video(lambda video: (found.append(video) if video.get("active") is False else None,
                                        self._count(sizes, video)))
        if not self.stopping.is_set():
            self.store_sizes(sizes)
        return found

    @staticmethod
    def _count(sizes: dict, video: dict) -> None:
        channel_id, _ = _channel(video)
        if not channel_id:
            return
        held = sizes.setdefault(channel_id, [0, 0, 0.0, None])
        size = video.get("media_size")
        held[0] += int(size) if isinstance(size, (int, float)) and not isinstance(size, bool) else 0
        held[1] += 1
        duration = (video.get("player") or {}).get("duration")
        held[2] += float(duration) if isinstance(duration, (int, float)) and not isinstance(duration, bool) else 0.0
        when = video.get("date_downloaded")
        if isinstance(when, (int, float)) and not isinstance(when, bool) and (held[3] is None or when > held[3]):
            held[3] = float(when)

    def _each_video(self, take) -> None:
        """Every video TubeArchivist has, page by page, newest first; channel by channel past its
        10,000-result window."""
        total = self.ta.video_count()
        self._read_so_far = 0
        if total < TA_RESULT_WINDOW:
            groups = [{}]
        else:
            groups = [{"channel": c["channel_id"]} for c in self.ta.channels() if c.get("channel_id")]
        for query in groups:
            page = 1
            seen = 0
            while not self.stopping.is_set():
                data, paginate = self.ta.video_page(page, sort="published", order="desc", **query)
                seen += len(data)
                for video in data:
                    take(video)
                read_so_far = getattr(self, "_read_so_far", 0) + len(data)
                self._read_so_far = read_so_far
                self.activity.update(self.scan_key, done=read_so_far, total=total)
                hits = paginate.get("total_hits")
                if not data or (hits is not None and seen >= min(int(hits), TA_RESULT_WINDOW)) \
                        or (hits is None and not paginate.get("last_page")):
                    break
                page += 1

    # -- every channel's size ----------------------------------------------------------------

    def read_sizes(self) -> None:
        with self.lock:
            self.state["sizes"]["reading"] = True
            try:
                sizes: dict[str, list] = {}
                videos: list[tuple[tuple, str]] = []
                self.scan_key = "sizes"

                def take(video):
                    self._count(sizes, video)
                    kept = kept_video(video)
                    if kept:
                        videos.append(kept)
                with self.activity.task("sizes", "Adding up every channel's downloaded size",
                                        result="Added up every channel's downloaded size"):
                    self._each_video(take)
                    if not self.stopping.is_set():
                        self.store_sizes(sizes, videos)
                self.state["sizes"]["error"] = None
            except TAError as err:
                self.state["sizes"]["error"] = str(err)
                raise
            finally:
                self.state["sizes"]["reading"] = False

    def store_sizes(self, sizes: dict[str, list], videos: list[tuple[tuple, str]] | None = None) -> None:
        """Every channel TubeArchivist has, with what its downloaded videos come to (0 for none), and
        (0.22.0) each video's channel."""
        channels = {c["channel_id"]: c for c in self.ta.channels() if c.get("channel_id")}
        conn = self.db.connect()
        conn.execute("BEGIN")
        try:
            if videos is not None:
                conn.execute("DELETE FROM channel_videos")
                conn.execute("DELETE FROM video_objects")
                keep_videos(conn, videos)
            conn.execute("DELETE FROM channel_sizes")
            for channel_id in set(channels) | set(sizes):
                size, count, duration, newest = sizes.get(channel_id, (0, 0, 0.0, None))
                conn.execute("INSERT INTO channel_sizes(name, channel, subscribers, subscribed, channel_id, media_size, "
                             "videos, duration, newest) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (*self._channel_row(channels.get(channel_id)), channel_id, size, count, duration, newest))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        self.db.set_meta("channel_sizes_read", str(self.clock()))
        if videos is not None:
            self.db.set_meta("channel_videos_read", str(self.clock()))
            self.db.set_meta("channel_videos_downloads", "1")
            self.db.set_meta("channel_videos_titles", "1")
            self.on_read_whole()

    @staticmethod
    def _channel_row(channel: dict | None) -> tuple:
        """TubeArchivist's channel as channel_sizes keeps it: name, the object, subscribers, subscribed."""
        if not channel:
            return None, None, None, None
        subs = channel.get("channel_subs")
        return (channel.get("channel_name"), json.dumps(channel, separators=(",", ":")),
                subs if isinstance(subs, int) and not isinstance(subs, bool) else None,
                int(bool(channel.get("channel_subscribed"))))

    def note_channels(self, channels: list[dict]) -> bool:
        """(0.27.0) TubeArchivist's channels, read every 15 minutes for their subscribers (or at an app's
        word): a new one joins the list now rather than at the next whole read, and a channel subscribed
        to or unsubscribed from shows so. Its size waits for the whole read, its videos are counted from
        what's known."""
        held = {r["channel_id"]: r["channel"] for r in self.db.all("SELECT channel_id, channel FROM channel_sizes")}
        rows = [(*self._channel_row(c), c["channel_id"]) for c in channels if c.get("channel_id")]
        rows = [row for row in rows if held.get(row[-1]) != row[1]]
        if not rows or not self.db.get_meta("channel_sizes_read"):
            return False
        conn = self.db.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for row in rows:
                cur = conn.execute("UPDATE channel_sizes SET name=?, channel=?, subscribers=?, subscribed=? "
                                   "WHERE channel_id=?", row)
                if not cur.rowcount:
                    conn.execute("INSERT INTO channel_sizes(name, channel, subscribers, subscribed, channel_id, "
                                 "media_size, videos, duration, newest) VALUES(?, ?, ?, ?, ?, 0, "
                                 "(SELECT COUNT(*) FROM channel_videos WHERE channel_id=?), 0, "
                                 "(SELECT MAX(downloaded) FROM channel_videos WHERE channel_id=?))",
                                 (*row, row[-1], row[-1]))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        self.on_change()
        return True

    def know(self, *channel_ids: str | None) -> None:
        """(0.27.0) Have the channels read again now when one of these isn't in the list yet."""
        if self.db.get_meta("channel_sizes_read") and any(
                c and not self.db.one("SELECT 1 FROM channel_sizes WHERE channel_id=?", (c,)) for c in set(channel_ids)):
            self.channels_soon()

    def channel_video_ids(self, channel_id: str, vid_type: str | None = None) -> dict:
        """(0.22.0) Every video ID TubeArchivist holds for a channel, newest published first."""
        if vid_type is not None and vid_type not in VIDEO_TYPES:
            raise ValueError("type is videos, shorts or streams")
        sql = "SELECT youtube_id FROM channel_videos WHERE channel_id=?"
        args: tuple = (channel_id,)
        if vid_type:
            sql += " AND vid_type=?"
            args += (vid_type,)
        ids = [r["youtube_id"] for r in self.db.all(sql + " ORDER BY published IS NULL, published DESC, youtube_id", args)]
        read = self.db.get_meta("channel_videos_read")
        return {"channel_id": channel_id, "youtube_ids": ids, "total": len(ids),
                "indexed": iso(float(read)) if read else None}

    def note_videos(self, videos: list[dict]) -> None:
        """New downloads seen between whole reads (the seen counts' minute look), added at once."""
        kept = [k for k in map(kept_video, videos) if k]
        if kept:
            keep_videos(self.db.connect(), kept)
            self.know(*(row[1] for row, _ in kept))
            self.on_change()

    def channel_sizes(self, sort: str = "size", order: str = "desc", only: set[str] | None = None) -> dict:
        """Every channel, or those of `only` (0.28.0), which the total then sums."""
        column = {"size": "media_size", "name": "name COLLATE NOCASE", "videos": "videos",
                  "duration": "duration", "subscribers": "subscribers", "newest": "newest"}.get(sort)
        if column is None or order not in ("asc", "desc"):
            raise ValueError("sort is size, name, videos, duration, subscribers or newest; order asc or desc")
        # While TubeArchivist says 0, the last count above 0 the coordinator read, marked as kept
        # (0.18.0): TubeArchivist's API can't be given a count.
        kept = self.db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_subscribers'") \
            and "real_subs" in {r[1] for r in self.db.all("PRAGMA table_info(channel_subscribers)")}
        # YouTube's own count, read daily from the channel's page, comes before both (0.26.0).
        looked_up = self.db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='youtube_channels'")
        youtube = "y.subs" if looked_up else "NULL"
        real = "k.real_subs" if kept else "NULL"
        select = (f"SELECT s.*, (CASE WHEN {youtube} IS NOT NULL THEN {youtube} WHEN s.subscribers = 0 AND {real} > 0 "
                  f"THEN {real} ELSE s.subscribers END) AS shown, "
                  f"({youtube} IS NULL AND s.subscribers = 0 AND {real} > 0) AS kept, "
                  f"({youtube} IS NOT NULL) AS from_youtube, {'k.real_at' if kept else 'NULL'} AS kept_at "
                  "FROM channel_sizes s")
        args: tuple = ()
        if kept:
            select += " LEFT JOIN channel_subscribers k ON k.channel_id = s.channel_id"
        if looked_up:
            select += " LEFT JOIN youtube_channels y ON y.channel_id = s.channel_id AND y.read > ?"
            args = (self.clock() - COUNTS_FRESH,)
        column = "shown" if column == "subscribers" else "s." + column
        # A channel without a count (only its videos name it) goes last either way.
        rows = self.db.all(f"{select} ORDER BY ({column.split()[0]} IS NULL), "
                           f"{column} {order.upper()}, s.channel_id", args)
        read = self.db.get_meta("channel_sizes_read")
        details = self.on_youtube() if self.on_youtube is not None else {}
        topic_of = self.topics_of() if self.topics_of is not None else lambda channel_id: {}
        channels = []
        for r in rows:
            if only is not None and r["channel_id"] not in only:
                continue
            entry = {"channel_id": r["channel_id"], "name": r["name"], "media_size": r["media_size"],
                     "videos": r["videos"], "duration": r["duration"], "subscribers": r["shown"],
                     "subscribers_kept": bool(r["kept"]),
                     "subscribers_source": None if r["shown"] is None else "youtube" if r["from_youtube"]
                     else "kept" if r["kept"] else "tubearchivist",
                     "newest_download": int(r["newest"]) if r["newest"] is not None else None,
                     "youtube": details.get(r["channel_id"]),
                     **topic_of(r["channel_id"]),
                     "channel": json.loads(r["channel"]) if r["channel"] else None}
            if r["kept"]:
                entry["subscribers_as_of"] = iso(float(r["kept_at"]))
            channels.append(entry)
        return {"channels": channels,
                "total": {"media_size": sum(c["media_size"] for c in channels),
                          "videos": sum(c["videos"] for c in channels),
                          "duration": sum(c["duration"] for c in channels)},
                "indexed": iso(float(read)) if read else None}

    def downloaded(self, event: dict) -> None:
        """An events listener: a download changes a channel's size; read again a little later."""
        if event.get("type") == "video_downloaded":
            self.work.put(("sizes", time.monotonic() + SIZES_AFTER_DOWNLOAD))

    def read_removed(self, count: int | None = None) -> int:
        with self.lock:
            self.state["removed"]["reading"] = True
            try:
                if count is None:
                    count = self.removed_count_now()
                videos: list[dict] | None = None
                if count == 0:
                    videos = []
                elif count <= SEARCH_LIMIT:
                    found = [v for v in self.ta.search_videos("active:no") if v.get("active") is False]
                    if len(found) == count:
                        videos = found
                if videos is None:
                    self.scan_key = "removed"
                    with self.activity.task("removed", "Reading every video for Removed from YouTube",
                                            result="Read every video for Removed from YouTube"):
                        videos = self._scan()
                if self.stopping.is_set():
                    return 0
                new = self.store_removed(videos)
                self.db.set_meta("removed_count", str(count))
                self.state["removed"]["error"] = None
            except TAError as err:
                self.state["removed"]["error"] = str(err)
                raise
            finally:
                self.state["removed"]["reading"] = False
        return new

    def store_removed(self, videos: list[dict]) -> int:
        stamp = self.clock()
        first = not self.db.get_meta("removed_read")
        before = {row["youtube_id"]: row["since"] for row in self.db.all("SELECT youtube_id, since FROM removed_videos")}
        conn = self.db.connect()
        added: list[dict] = []
        conn.execute("BEGIN")
        try:
            conn.execute("DELETE FROM removed_videos")
            for video in videos:
                youtube_id = video.get("youtube_id")
                if not youtube_id:
                    continue
                channel_id, _ = _channel(video)
                since = before.get(youtube_id, stamp)
                conn.execute("INSERT OR REPLACE INTO removed_videos(youtube_id, published, title, channel_id, video, "
                             "seen, since) VALUES(?, ?, ?, ?, ?, ?, ?)",
                             (youtube_id, _published(video), video.get("title"), channel_id,
                              json.dumps(video, separators=(",", ":")), stamp, since))
                if youtube_id not in before:
                    added.append(video)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        self.db.set_meta("removed_read", str(stamp))
        if self.checks is not None:     # told of once YouTube has said so
            self.checks.follow([v["youtube_id"] for v in videos if v.get("youtube_id")], quiet=first)
        elif not first:
            for video in added:
                channel_id, channel_name = _channel(video)
                self.events.add("video_removed", {
                    "youtube_id": video["youtube_id"], "title": video.get("title"), "channel_id": channel_id,
                    "channel": channel_name, "published": video.get("published")})
        if added or len(before) != len(videos):
            self.say("info", f"Marked as removed from YouTube in TubeArchivist: {len(videos)} "
                             f"video{'' if len(videos) == 1 else 's'}"
                             + (f", {len(added)} new" if added and not first else ""))
        return len(added)

    def removed_page(self, page: int = 1, size: int = REMOVED_PAGE) -> dict:
        size = min(max(size, 1), REMOVED_PAGE_MAX)
        page = max(page, 1)
        # (0.31.0) Only what YouTube doesn't show any more, by the coordinator's own check.
        table = "removed_videos v" if self.checks is None else \
            f"removed_videos v JOIN removed_checks c ON c.youtube_id=v.youtube_id AND {IN_LIST}"
        total = (self.db.one(f"SELECT COUNT(*) AS n FROM {table}") or {"n": 0})["n"]
        kept = "" if self.checks is None else ", c.verdict, c.words, c.since AS listed_since, c.checked"
        rows = self.db.all(f"SELECT v.youtube_id, v.video, v.seen{kept} FROM {table} ORDER BY v.published DESC, v.youtube_id LIMIT ? OFFSET ?",
                           (size, (page - 1) * size))
        videos = [self.fresh(row) for row in rows]
        if self.checks is not None:
            videos = [{**video, "unavailable": self.checks.details(row)} for video, row in zip(videos, rows)]
        read = self.db.get_meta("removed_read")
        pages = -(-total // size) if total else 0
        return {"videos": videos, "total": total, "page": page, "page_size": size,
                "more": page < pages, "indexed": iso(float(read)) if read else None,
                **({"checking": self.checks.summary()["checking"]} if self.checks is not None else {})}

    def fresh(self, row) -> dict:
        """The kept video, with the coordinator's own place and mark when they're newer than the read."""
        video = json.loads(row["video"])
        record = self.progress_record(row["youtube_id"])
        if record is not None and record.get("updated_at") and record["updated_at"] > (row["seen"] or 0):
            player = dict(video.get("player") or {})
            player["watched"] = bool(record["finished"])
            if record["finished"] or not record.get("position"):
                player.pop("position", None)
            else:
                player["position"] = record["position"]
            video["player"] = player
        return video

    # -- Watch Later -----------------------------------------------------------------------

    def watch_later(self) -> dict:
        read = self.db.get_meta("watch_later_read")
        held = json.loads(self.db.get_meta("watch_later") or "null")
        if held is None:
            held = {"playlist_id": None, "name": None, "total": 0, "unwatched": 0}
        return {**held, "checked": iso(float(read)) if read else None}

    def read_watch_later(self) -> dict:
        with self.lock:
            try:
                found = [p for p in self.ta.playlists("custom")
                         if str(p.get("playlist_name") or "").strip().lower() == WATCH_LATER_NAME]
                if found:
                    # Two of that name: the one named exactly so, else the first TubeArchivist lists.
                    exact = [p for p in found if p.get("playlist_name") == "Watch Later"]
                    playlist = (exact or found)[0]
                    playlist_id = playlist.get("playlist_id")
                    now = {"playlist_id": playlist_id, "name": playlist.get("playlist_name"),
                           "total": self.ta.video_count(playlist=playlist_id),
                           "unwatched": self.ta.video_count(playlist=playlist_id, watch="unwatched")}
                else:
                    now = {"playlist_id": None, "name": None, "total": 0, "unwatched": 0}
                self.state["watch_later"]["error"] = None
            except TAError as err:
                self.state["watch_later"]["error"] = str(err)
                raise
            before = json.loads(self.db.get_meta("watch_later") or "null")
            self.db.set_meta("watch_later", json.dumps(now))
            self.db.set_meta("watch_later_read", str(self.clock()))
        if before is not None and before != now:
            self.events.add("watch_later_changed", now)
        return self.watch_later()

    def nudge_watch_later(self, delay: float = WATCH_LATER_AFTER_WRITE) -> None:
        """Something may have changed Watch Later's counts: read it again within `delay`."""
        self.work.put(("watch_later", time.monotonic() + delay))

    # -- featured channels -----------------------------------------------------------------

    def featured(self, count: int = 6, videos: int = 10, seed: str | None = None) -> dict:
        count = min(max(count, 1), FEATURED_MAX)
        videos = min(max(videos, 0), FEATURED_VIDEOS_MAX)
        now = time.monotonic()
        if self.channel_list is None or now - self.channel_list[0] > CHANNELS_EVERY:
            self.channel_list = (now, self.ta.channels())
        channels = [c for c in self.channel_list[1] if c.get("channel_id")]
        picker = random.Random(seed) if seed else random.SystemRandom()
        order = sorted(channels, key=lambda c: c["channel_id"])
        picker.shuffle(order)
        picked: list[dict] = []
        for channel in order:
            if len(picked) >= count:
                break
            newest = self.newest(channel["channel_id"])
            if not newest:
                continue  # nothing downloaded from it: nothing to show
            picked.append({"channel": channel, "videos": newest[:videos]})
        return {"channels": picked, "seed": seed}

    def newest(self, channel_id: str) -> list[dict]:
        now = time.monotonic()
        held = self.channel_videos.get(channel_id)
        if held is not None and now - held[0] < CHANNEL_VIDEOS_KEEP:
            return held[1]
        data, _ = self.ta.video_page(1, channel=channel_id, sort="published", order="desc")
        self.channel_videos[channel_id] = (now, data)
        return data

    # -- the thread ------------------------------------------------------------------------

    def read_soon(self) -> None:
        """(0.22.0) Read every channel's size and videos again within a minute (a video was deleted)."""
        self.work.put(("sizes", time.monotonic() + 60))

    def read_again(self) -> None:
        """Read both lists again now (the web page's button)."""
        self.work.put(("all",))

    def run(self) -> None:
        pending_watch_later: float | None = None
        while not self.stopping.is_set():
            now = time.monotonic()
            if self.ta.has_token():
                if now >= self.next_sizes:
                    self.next_sizes = now + SIZES_EVERY
                    try:
                        self.read_sizes()
                    except TAError as err:
                        log.info("Lists: channel sizes: %s", err)
                    except Exception:  # noqa: BLE001
                        log.exception("Lists: channel sizes went wrong")
                if now >= self.next_stats:
                    self.next_stats = now + STATS_EVERY
                    try:
                        self.check_removed()
                    except TAError as err:
                        log.info("Lists: Removed from YouTube: %s", err)
                    except Exception:  # noqa: BLE001 - keep the thread going
                        log.exception("Lists: Removed from YouTube went wrong")
                due = now >= self.next_watch_later or (pending_watch_later is not None and now >= pending_watch_later)
                if due:
                    pending_watch_later = None
                    self.next_watch_later = now + (WATCH_LATER_STREAMED if self.streams_open() else WATCH_LATER_IDLE)
                    try:
                        self.read_watch_later()
                    except TAError as err:
                        log.info("Lists: Watch Later: %s", err)
                    except Exception:  # noqa: BLE001
                        log.exception("Lists: Watch Later went wrong")
            wait = min(self.next_stats, self.next_watch_later, self.next_sizes,
                       pending_watch_later if pending_watch_later is not None else float("inf")) - time.monotonic()
            try:
                work = self.work.get(timeout=min(max(wait, 0.2), 30))
            except queue.Empty:
                continue
            if work[0] == "sizes":
                self.next_sizes = min(self.next_sizes, work[1])
            elif work[0] == "watch_later":
                pending_watch_later = work[1] if pending_watch_later is None else min(pending_watch_later, work[1])
            elif work[0] == "all":
                self.next_watch_later = 0.0
                self.next_sizes = time.monotonic() + 1
                try:
                    self.read_removed()
                except TAError as err:
                    log.info("Lists: Removed from YouTube: %s", err)
                except Exception:  # noqa: BLE001
                    log.exception("Lists: Removed from YouTube went wrong")
