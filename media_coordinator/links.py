"""The link table (phase 2): what a video or episode is on each of the other servers.

Three indexes, kept in the coordinator's database:

- **Jellyfin** (`jf_items`): every movie, episode, video and series, read page by page, with
  what ties it to the other servers:
  - TubeArchivist's copies by the TubeArchivist Jellyfin plugin's provider ID (`ProviderIds.
    TubeArchivist`: the YouTube ID on a video, the channel ID on a series; checked in the plugin's
    source), else by TubeArchivist's file name, `<channel ID>/<YouTube ID>.mp4`;
  - the archiver's videos by `ProviderIds.jrwi` (the post ID, `show-<id>` on a show), which its
    NFO files set, else by the `[jrwi-<post ID>]` in the file name.
  Read whole at start and every 6 hours, and kept up to date between from Jellyfin's
  `LibraryChanged` (items added, changed and removed).
- **The archiver** (`jrwi_posts`): every post, with its item, version and YouTube ID, read page
  by page from `GET /api/posts` every 6 hours, and an item again at its `new_item` and
  `video_handed_over` events. A YouTube ID it doesn't know yet is asked with `?youtube_id=`.
- **TubeArchivist** (`ta_videos`): whether it has a video: from the downloads the coordinator
  follows, from Jellyfin's copies, and else asked (`GET /api/video/<id>/`), each answer kept a
  day.

`resolve` answers "what is this on the other servers" from any one of a YouTube ID, a Jellyfin
item ID or a JRWI post ID.
"""

from __future__ import annotations

import logging
import posixpath
import queue
import re
import sqlite3
import threading
import time

from .activity import NO_ACTIVITY
from .archiver import Archiver, ArchiverError
from .connections import Connections
from .db import DB
from .jellyfin import Jellyfin, JellyfinError

log = logging.getLogger("media_coordinator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jf_items (
    id TEXT PRIMARY KEY,
    type TEXT,
    name TEXT,
    series_id TEXT,
    youtube_id TEXT,
    channel_id TEXT,
    jrwi_post INTEGER,
    jrwi_show TEXT,
    path TEXT,
    seen REAL
);
CREATE INDEX IF NOT EXISTS jf_items_youtube ON jf_items(youtube_id);
CREATE INDEX IF NOT EXISTS jf_items_jrwi ON jf_items(jrwi_post);
CREATE TABLE IF NOT EXISTS jrwi_posts (
    post_id INTEGER PRIMARY KEY,
    item_id INTEGER,
    version TEXT,
    youtube_id TEXT,
    archived INTEGER,
    handed_over INTEGER,
    show TEXT,
    title TEXT,
    seen REAL
);
CREATE INDEX IF NOT EXISTS jrwi_posts_item ON jrwi_posts(item_id);
CREATE INDEX IF NOT EXISTS jrwi_posts_youtube ON jrwi_posts(youtube_id);
CREATE TABLE IF NOT EXISTS ta_videos (
    youtube_id TEXT PRIMARY KEY,
    present INTEGER,
    channel_id TEXT,
    checked REAL
);
CREATE TABLE IF NOT EXISTS link_misses (
    kind TEXT,
    key TEXT,
    checked REAL,
    PRIMARY KEY (kind, key)
);
"""

YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
CHANNEL_ID = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
TA_FILE = re.compile(r"(?:^|/)(UC[A-Za-z0-9_-]{22})/([A-Za-z0-9_-]{11})\.[A-Za-z0-9]+$")
JRWI_TAG = re.compile(r"\[jrwi-(\d+)\]")
REBUILD_EVERY = 6 * 3600
TA_KEEP = 24 * 3600          # how long TubeArchivist's answer about a video is kept
MISS_KEEP = 3600             # how long the archiver's "no post has this YouTube ID" is kept
MAX_ASKED = 100              # the most a request may ask about
ASK_LIMIT = 20               # the most videos a request may look up on the other servers
PAGE = 500


def _provider(item: dict, name: str) -> str | None:
    for key, value in (item.get("ProviderIds") or {}).items():
        if key.lower() == name.lower() and value:
            return str(value)
    return None


def jellyfin_row(item: dict) -> dict | None:
    """What ties a Jellyfin item to the other servers, or None when nothing does."""
    item_id = item.get("Id")
    if not item_id:
        return None
    kind = item.get("Type") or ""
    path = (item.get("Path") or "").replace("\\", "/")
    row = {"id": item_id, "type": kind, "name": item.get("Name"), "series_id": item.get("SeriesId"),
           "youtube_id": None, "channel_id": None, "jrwi_post": None, "jrwi_show": None, "path": path or None}
    ta = _provider(item, "TubeArchivist")
    jrwi = _provider(item, "jrwi")
    if kind == "Series":
        if ta and CHANNEL_ID.match(ta):
            row["channel_id"] = ta
        if jrwi and jrwi.startswith("show-"):
            row["jrwi_show"] = jrwi[len("show-"):]
    else:
        if ta and YOUTUBE_ID.match(ta):
            row["youtube_id"] = ta
        elif path and (found := TA_FILE.search(path)):
            row["channel_id"], row["youtube_id"] = found.group(1), found.group(2)
        if jrwi and jrwi.isdigit():
            row["jrwi_post"] = int(jrwi)
        elif path and (found := JRWI_TAG.search(posixpath.basename(path))):
            row["jrwi_post"] = int(found.group(1))
    if not any(row[k] for k in ("youtube_id", "channel_id", "jrwi_post", "jrwi_show")):
        return None
    return row


def post_row(post: dict) -> dict | None:
    post_id = post.get("id")
    if not isinstance(post_id, int):
        return None
    video = post.get("video") if isinstance(post.get("video"), dict) else {}
    handed = post.get("handed_over") if isinstance(post.get("handed_over"), dict) else {}
    youtube_id = video.get("youtube_id") or handed.get("youtube_id")
    if youtube_id and not YOUTUBE_ID.match(str(youtube_id)):
        youtube_id = None
    return {"post_id": post_id, "item_id": post.get("item_id") if isinstance(post.get("item_id"), int) else post_id,
            "version": post.get("version"), "youtube_id": youtube_id,
            "archived": 1 if video.get("jellyfin_path") else 0,
            "handed_over": 1 if (handed or video.get("handed_over")) else 0,
            "show": post.get("show"), "title": post.get("title")}


class LinkIndex:
    def __init__(self, db: DB, clock=time.time):
        self.db = db
        self.clock = clock
        conn = db.connect()
        conn.executescript(SCHEMA)
        if "thumb_url" not in {row[1] for row in conn.execute("PRAGMA table_info(ta_videos)")}:
            conn.execute("ALTER TABLE ta_videos ADD COLUMN thumb_url TEXT")   # 0.23.0

    # -- Jellyfin --------------------------------------------------------------------------

    def put_jellyfin(self, items: list[dict], stamp: float | None = None) -> int:
        stamp = stamp or self.clock()
        conn = self.db.connect()
        count = 0
        conn.execute("BEGIN")
        try:
            for item in items:
                row = jellyfin_row(item)
                if row is None:
                    if item.get("Id"):  # it no longer ties to anything
                        conn.execute("DELETE FROM jf_items WHERE id=?", (item["Id"],))
                    continue
                conn.execute(
                    "INSERT INTO jf_items(id, type, name, series_id, youtube_id, channel_id, jrwi_post, jrwi_show, "
                    "path, seen) VALUES(:id, :type, :name, :series_id, :youtube_id, :channel_id, :jrwi_post, "
                    ":jrwi_show, :path, :seen) ON CONFLICT(id) DO UPDATE SET type=excluded.type, "
                    "name=excluded.name, series_id=excluded.series_id, youtube_id=excluded.youtube_id, "
                    "channel_id=excluded.channel_id, jrwi_post=excluded.jrwi_post, jrwi_show=excluded.jrwi_show, "
                    "path=excluded.path, seen=excluded.seen", {**row, "seen": stamp})
                if row["youtube_id"]:
                    self._ta_present(conn, row["youtube_id"], row["channel_id"], stamp)
                count += 1
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return count

    def remove_jellyfin(self, ids: list[str]) -> None:
        for item_id in ids:
            self.db.execute("DELETE FROM jf_items WHERE id=?", (item_id,))

    def finish_jellyfin(self, started: float) -> None:
        """A whole read is done: what it didn't see is gone from Jellyfin."""
        self.db.execute("DELETE FROM jf_items WHERE seen < ?", (started,))
        self.db.set_meta("links_jellyfin_read", str(self.clock()))

    def forget_jellyfin(self) -> None:
        self.db.execute("DELETE FROM jf_items")
        self.db.set_meta("links_jellyfin_read", None)

    # -- the archiver ----------------------------------------------------------------------

    def put_posts(self, posts: list[dict], stamp: float | None = None) -> int:
        stamp = stamp or self.clock()
        conn = self.db.connect()
        count = 0
        conn.execute("BEGIN")
        try:
            for post in posts:
                row = post_row(post)
                if row is None:
                    continue
                conn.execute(
                    "INSERT INTO jrwi_posts(post_id, item_id, version, youtube_id, archived, handed_over, show, "
                    "title, seen) VALUES(:post_id, :item_id, :version, :youtube_id, :archived, :handed_over, "
                    ":show, :title, :seen) ON CONFLICT(post_id) DO UPDATE SET item_id=excluded.item_id, "
                    "version=excluded.version, youtube_id=excluded.youtube_id, archived=excluded.archived, "
                    "handed_over=excluded.handed_over, show=excluded.show, title=excluded.title, "
                    "seen=excluded.seen", {**row, "seen": stamp})
                if row["youtube_id"]:
                    conn.execute("DELETE FROM link_misses WHERE kind='jrwi' AND key=?", (row["youtube_id"],))
                count += 1
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return count

    def finish_posts(self, started: float) -> None:
        self.db.execute("DELETE FROM jrwi_posts WHERE seen < ?", (started,))
        self.db.set_meta("links_jrwi_read", str(self.clock()))

    def forget_posts(self) -> None:
        self.db.execute("DELETE FROM jrwi_posts")
        self.db.execute("DELETE FROM link_misses WHERE kind='jrwi'")
        self.db.set_meta("links_jrwi_read", None)

    def jrwi_miss(self, youtube_id: str) -> None:
        self.db.execute("INSERT INTO link_misses(kind, key, checked) VALUES('jrwi', ?, ?) "
                        "ON CONFLICT(kind, key) DO UPDATE SET checked=excluded.checked", (youtube_id, self.clock()))

    def jrwi_known(self, youtube_id: str) -> bool:
        """Whether the archiver's answer about this YouTube ID is in hand (a post, or a recent "none")."""
        if self.db.one("SELECT 1 FROM jrwi_posts WHERE youtube_id=? LIMIT 1", (youtube_id,)):
            return True
        row = self.db.one("SELECT checked FROM link_misses WHERE kind='jrwi' AND key=?", (youtube_id,))
        return bool(row and row["checked"] > self.clock() - MISS_KEEP)

    # -- TubeArchivist ---------------------------------------------------------------------

    @staticmethod
    def _ta_present(conn, youtube_id: str, channel_id: str | None, stamp: float) -> None:
        conn.execute("INSERT INTO ta_videos(youtube_id, present, channel_id, checked) VALUES(?, 1, ?, ?) "
                     "ON CONFLICT(youtube_id) DO UPDATE SET present=1, "
                     "channel_id=COALESCE(excluded.channel_id, ta_videos.channel_id), checked=excluded.checked",
                     (youtube_id, channel_id, stamp))

    def ta_answer(self, youtube_id: str, present: bool, channel_id: str | None = None,
                  thumb_url: str | None = None) -> None:
        self.db.execute("INSERT INTO ta_videos(youtube_id, present, channel_id, checked, thumb_url) "
                        "VALUES(?, ?, ?, ?, ?) "
                        "ON CONFLICT(youtube_id) DO UPDATE SET present=excluded.present, "
                        "channel_id=COALESCE(excluded.channel_id, ta_videos.channel_id), checked=excluded.checked, "
                        "thumb_url=COALESCE(excluded.thumb_url, ta_videos.thumb_url)",
                        (youtube_id, 1 if present else 0, channel_id, self.clock(), thumb_url))

    def whole_read(self, youtube_id: str) -> dict | None:
        """(0.23.0) The video's line in the lists' whole read of TubeArchivist (`channel_videos`), if
        that table is there and has it."""
        try:
            return self.db.one("SELECT channel_id, thumb_url FROM channel_videos WHERE youtube_id=?", (youtube_id,))
        except sqlite3.OperationalError:
            return None

    def ta_state(self, youtube_id: str) -> bool | None:
        """True or False from a recent answer, None when TubeArchivist has to be asked."""
        row = self.db.one("SELECT present, checked FROM ta_videos WHERE youtube_id=?", (youtube_id,))
        if row is None or row["checked"] < self.clock() - TA_KEEP:
            if self.db.one("SELECT 1 FROM jf_items WHERE youtube_id=? LIMIT 1", (youtube_id,)):
                return True
            if self.whole_read(youtube_id) is not None:   # (0.23.0) the lists' whole read has it
                return True
            return None
        return bool(row["present"])

    # -- answers ---------------------------------------------------------------------------

    def counts(self) -> dict:
        def when(key):
            value = self.db.get_meta(key)
            return float(value) if value else None

        return {
            "jellyfin": {"read": when("links_jellyfin_read"),
                         "tubearchivist": self.db.one("SELECT COUNT(*) AS n FROM jf_items WHERE youtube_id IS NOT NULL")["n"],
                         "jrwi": self.db.one("SELECT COUNT(*) AS n FROM jf_items WHERE jrwi_post IS NOT NULL")["n"]},
            "jrwi": {"read": when("links_jrwi_read"),
                     "posts": self.db.one("SELECT COUNT(*) AS n FROM jrwi_posts")["n"],
                     "youtube": self.db.one("SELECT COUNT(DISTINCT youtube_id) AS n FROM jrwi_posts "
                                            "WHERE youtube_id IS NOT NULL")["n"]},
        }

    def _jellyfin_entries(self, where: str, params) -> list[dict]:
        rows = self.db.all(f"SELECT * FROM jf_items WHERE {where} ORDER BY type, id", params)
        return [{"id": r["id"], "type": r["type"], "name": r["name"], "series_id": r["series_id"],
                 "source": "tubearchivist" if r["youtube_id"] else "jrwi",
                 "youtube_id": r["youtube_id"], "jrwi_post": r["jrwi_post"]} for r in rows]

    def resolve(self, youtube_id: str | None = None, jellyfin_id: str | None = None,
                jrwi_post: int | None = None) -> dict:
        """The link for one of the three; parts that aren't known are null or empty."""
        item_id = None
        series = None
        if jellyfin_id is not None:
            row = self.db.one("SELECT * FROM jf_items WHERE id=?", (jellyfin_id,))
            if row is not None:
                if row["type"] == "Series":
                    series = {"jellyfin_id": row["id"], "name": row["name"], "channel_id": row["channel_id"],
                              "jrwi_show": row["jrwi_show"]}
                youtube_id = row["youtube_id"]
                jrwi_post = row["jrwi_post"]
        if jrwi_post is not None:
            post = self.db.one("SELECT item_id, youtube_id FROM jrwi_posts WHERE post_id=?", (jrwi_post,))
            if post is not None:
                item_id = post["item_id"]
        if item_id is None and youtube_id:
            post = self.db.one("SELECT item_id FROM jrwi_posts WHERE youtube_id=? ORDER BY post_id LIMIT 1",
                               (youtube_id,))
            if post is not None:
                item_id = post["item_id"]
        posts = self.db.all("SELECT * FROM jrwi_posts WHERE item_id=? ORDER BY post_id", (item_id,)) \
            if item_id is not None else []
        if not youtube_id:
            youtube_id = next((p["youtube_id"] for p in posts if p["youtube_id"]), None)

        jellyfin: list[dict] = []
        if youtube_id:
            jellyfin += self._jellyfin_entries("youtube_id=?", (youtube_id,))
        post_ids = [p["post_id"] for p in posts] or ([jrwi_post] if jrwi_post is not None else [])
        if post_ids:
            marks = ",".join("?" * len(post_ids))
            jellyfin += [e for e in self._jellyfin_entries(f"jrwi_post IN ({marks})", post_ids)
                         if e["id"] not in {j["id"] for j in jellyfin}]
        if series is None and jellyfin_id is not None and not jellyfin:
            jellyfin = self._jellyfin_entries("id=?", (jellyfin_id,))

        ta = None
        listed = self.whole_read(youtube_id) if youtube_id else None
        if youtube_id and self.ta_state(youtube_id):
            row = self.db.one("SELECT channel_id, thumb_url FROM ta_videos WHERE youtube_id=?", (youtube_id,))
            ta = {"youtube_id": youtube_id,
                  "channel_id": (row["channel_id"] if row else None) or (listed["channel_id"] if listed else None),
                  # (0.23.0) TubeArchivist's own path to its thumbnail, from a lookup or the whole read
                  "thumb_url": (row["thumb_url"] if row else None) or (listed["thumb_url"] if listed else None)}

        jrwi = None
        if posts:
            main = next((p for p in posts if p["post_id"] == item_id), posts[0])
            jrwi = {"item_id": item_id, "show": main["show"], "title": main["title"],
                    "posts": [{"post_id": p["post_id"], "version": p["version"], "youtube_id": p["youtube_id"],
                               "archived": bool(p["archived"]), "handed_over": bool(p["handed_over"])}
                              for p in posts]}
        link = {"youtube_id": youtube_id, "tubearchivist": ta, "jellyfin": jellyfin, "jrwi": jrwi}
        if series is not None:
            link["series"] = series
        return link


class Linker(threading.Thread):
    """Keeps the link table: whole reads every 6 hours, and the changes the other threads report."""

    def __init__(self, index: LinkIndex, connections: Connections, stopping: threading.Event, ta=None, say=None):
        super().__init__(name="links", daemon=True)
        self.index = index
        self.connections = connections
        self.stopping = stopping
        self.ta = ta
        self.say = say or (lambda level, text: getattr(log, level, log.info)(text))
        self.work: queue.Queue = queue.Queue()
        self.activity = NO_ACTIVITY
        self.state: dict = {"jellyfin": {"reading": False, "error": None},
                            "jrwi": {"reading": False, "error": None}}
        self._version = connections.version
        self._ta_lock = threading.Lock()

    # -- reports from the other threads ----------------------------------------------------

    def jellyfin_changed(self, items: list[dict], removed: list[str]) -> None:
        self.work.put(("jf_items", items, removed))

    def jellyfin_connected(self) -> None:
        self.work.put(("jf_connected",))

    def jrwi_item(self, event: dict) -> None:
        self.work.put(("jrwi_item", event.get("post_id")))

    def on_event(self, event: dict) -> None:
        if event["type"] == "video_downloaded":
            data = event.get("data") or {}
            if data.get("youtube_id"):
                self.work.put(("ta_has", data["youtube_id"], data.get("channel_id")))

    def rebuild(self) -> None:
        """Read Jellyfin and the archiver whole again, now (the web page's button)."""
        self.work.put(("rebuild",))

    # -- clients ---------------------------------------------------------------------------

    def jellyfin(self) -> Jellyfin | None:
        config = self.connections.jellyfin()
        return Jellyfin(config["url"], config["token"], config["device_id"], config["user_id"]) if config else None

    def archiver(self) -> Archiver | None:
        config = self.connections.archiver()
        return Archiver(config["url"], config["token"]) if config else None

    # -- whole reads -----------------------------------------------------------------------

    def read_jellyfin(self, *args, **kwargs):
        with self.activity.task("links_jellyfin", "Reading Jellyfin's library for the link table",
                                result="Read Jellyfin's library for the link table"):
            return self._read_jellyfin(*args, **kwargs)

    def read_archiver(self, *args, **kwargs):
        with self.activity.task("links_jrwi", "Reading the archiver's posts for the link table",
                                result="Read the archiver's posts for the link table"):
            return self._read_archiver(*args, **kwargs)

    def _read_jellyfin(self) -> None:
        client = self.jellyfin()
        if client is None:
            return
        state = self.state["jellyfin"]
        state.update(reading=True)
        started = self.index.clock()
        try:
            start, count, total = 0, 0, None
            while not self.stopping.is_set():
                items, total = client.library_page(start, PAGE)
                count += self.index.put_jellyfin(items, started)
                start += len(items)
                if not items or start >= total:
                    break
            else:
                return
            self.index.finish_jellyfin(started)
            state.update(error=None)
            log.info("Links: read %d Jellyfin items, %d tied to TubeArchivist or the archiver", start, count)
        except JellyfinError as err:
            if state["error"] != str(err):
                self.say("warning", f"Links: couldn't read Jellyfin's library: {err}")
            state.update(error=str(err))
        finally:
            state.update(reading=False)

    def _read_archiver(self) -> None:
        client = self.archiver()
        if client is None:
            return
        state = self.state["jrwi"]
        state.update(reading=True)
        started = self.index.clock()
        try:
            page, count = 1, 0
            while not self.stopping.is_set():
                posts, total = client.posts_page(page, 200)
                count += self.index.put_posts(posts, started)
                if not posts or page * 200 >= total:
                    break
                page += 1
            else:
                return
            self.index.finish_posts(started)
            state.update(error=None)
            log.info("Links: read %d of the archiver's posts", count)
        except ArchiverError as err:
            if state["error"] != str(err):
                self.say("warning", f"Links: couldn't read the archiver's posts: {err}")
            state.update(error=str(err))
        finally:
            state.update(reading=False)

    def read_item(self, post_id) -> None:
        """An item the archiver reported (new, or handed over): its posts again."""
        client = self.archiver()
        if client is None or not isinstance(post_id, int):
            return
        item = client.item(post_id)
        if item is None:
            return
        post_ids = [v.get("post_id") for v in item.get("versions") or [] if isinstance(v.get("post_id"), int)]
        posts = [p for p in (client.post(pid) for pid in (post_ids or [post_id])) if p]
        self.index.put_posts(posts)

    def _due(self, key: str) -> bool:
        value = self.index.db.get_meta(key)
        return not value or float(value) < self.index.clock() - REBUILD_EVERY

    def run(self) -> None:
        while not self.stopping.is_set():
            if self.connections.version != self._version:
                self._version = self.connections.version
                self.settings_changed()
            try:
                if self.connections.jellyfin() and self._due("links_jellyfin_read"):
                    self.read_jellyfin()
                if self.connections.archiver() and self._due("links_jrwi_read"):
                    self.read_archiver()
            except Exception:  # noqa: BLE001 - keep the thread going
                log.exception("Links: reading went wrong")
            try:
                work = self.work.get(timeout=30)
            except queue.Empty:
                continue
            try:
                self.do(work)
            except (JellyfinError, ArchiverError) as err:
                log.info("Links: %s", err)
            except Exception:  # noqa: BLE001
                log.exception("Links: a change went wrong")

    def do(self, work: tuple) -> None:
        kind = work[0]
        if kind == "jf_items":
            _, items, removed = work
            if items:
                self.index.put_jellyfin(items)
            if removed:
                self.index.remove_jellyfin(removed)
        elif kind == "jf_connected":
            # Items removed while away aren't told: read the library again if the last read is an hour old.
            value = self.index.db.get_meta("links_jellyfin_read")
            if not value or float(value) < self.index.clock() - 3600:
                self.read_jellyfin()
        elif kind == "jrwi_item":
            self.read_item(work[1])
        elif kind == "ta_has":
            self.index.ta_answer(work[1], True, work[2])
        elif kind == "rebuild":
            self.read_jellyfin()
            self.read_archiver()

    def settings_changed(self) -> None:
        """Signed out, or pointed somewhere else: what was read from there no longer holds."""
        jf_url = self.connections.jellyfin_url() if self.connections.jellyfin() else None
        if jf_url != self.index.db.get_meta("links_jellyfin_url"):
            self.index.forget_jellyfin()
            self.index.db.set_meta("links_jellyfin_url", jf_url)
        ar = self.connections.archiver()
        ar_url = ar["url"] if ar else None
        if ar_url != self.index.db.get_meta("links_jrwi_url"):
            self.index.forget_posts()
            self.index.db.set_meta("links_jrwi_url", ar_url)

    # -- lookups for a request -------------------------------------------------------------

    def look_up(self, youtube_ids: list[str]) -> None:
        """Ask TubeArchivist and the archiver about YouTube IDs the tables don't answer (up to ASK_LIMIT)."""
        asked = 0
        archiver = None
        for youtube_id in youtube_ids:
            if asked >= ASK_LIMIT:
                break
            if not YOUTUBE_ID.match(youtube_id):
                continue
            touched = False
            if self.ta is not None and self.ta.has_token() and self.index.ta_state(youtube_id) is None:
                touched = True
                try:
                    with self._ta_lock:
                        video = self.ta.video(youtube_id)
                    channel = ((video or {}).get("channel") or {}).get("channel_id") if video else None
                    thumb = (video or {}).get("vid_thumb_url")
                    self.index.ta_answer(youtube_id, video is not None and bool(video.get("youtube_id")), channel,
                                         thumb if isinstance(thumb, str) and thumb else None)
                except Exception as err:  # noqa: BLE001 - an answer without TubeArchivist's part
                    log.debug("Links: TubeArchivist about %s: %s", youtube_id, err)
            if self.connections.archiver() and not self.index.jrwi_known(youtube_id):
                touched = True
                archiver = archiver or self.archiver()
                try:
                    posts = archiver.posts_for_youtube(youtube_id)
                    if posts:
                        # the whole item, so every version is in the table
                        item_ids = {p.get("item_id") or p.get("id") for p in posts}
                        self.index.put_posts(posts)
                        for item_id in item_ids:
                            self.read_item(item_id)
                    else:
                        self.index.jrwi_miss(youtube_id)
                except ArchiverError as err:
                    log.debug("Links: the archiver about %s: %s", youtube_id, err)
            asked += 1 if touched else 0

