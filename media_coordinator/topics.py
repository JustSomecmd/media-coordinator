"""Topics (0.27.0, the Tubedroid chat's request of 2026-12-27): where videos from channels the user
doesn't follow are sorted, so one tutorial doesn't add a whole channel to the list.

A topic holds channels (with all their videos, later downloads included) and single videos, each in
one topic at most. A video's own topic goes before its channel's. What each page shows is worked out
here on every question, from what's kept:

- **A channel is listed** (on the apps' Channels tab) when it's subscribed to in TubeArchivist, or
  pinned, or not in a topic with at least `channel_videos` videos downloaded.
- **Unsorted** is every video with no topic, its own or its channel's, whose channel isn't listed.

Nothing in TubeArchivist changes. The videos come from `channel_videos` (lists.py), the subscriptions
from `channel_sizes`, the unseen marks from seen.py. The thread only watches for what others change
(downloads, deletions, subscriptions, seen marks) and tells it as a `topics_changed` event.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
import time
import unicodedata
from collections import Counter, defaultdict

from .events import iso

log = logging.getLogger("media_coordinator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    same TEXT NOT NULL UNIQUE,     -- the name without its capitals, so no two are the same
    place INTEGER NOT NULL,
    made REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS topic_videos (
    youtube_id TEXT PRIMARY KEY,
    topic_id TEXT NOT NULL,
    at REAL NOT NULL,
    came INTEGER NOT NULL,         -- whether TubeArchivist has had it
    gone REAL                      -- since when TubeArchivist no longer has it
);
CREATE INDEX IF NOT EXISTS topic_videos_topic ON topic_videos(topic_id);
CREATE TABLE IF NOT EXISTS topic_channels (
    channel_id TEXT PRIMARY KEY,
    topic_id TEXT NOT NULL,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS topic_pins (
    channel_id TEXT PRIMARY KEY,
    at REAL NOT NULL
);
"""

UNSORTED = "unsorted"
TOPIC_ID = re.compile(r"t_[a-z0-9]{1,40}")
YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{11}")
CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
NAME_MAX = 100
TOPICS_MAX = 200
IDS_MAX = 500                    # placed, or asked about, at once
RULE = 5                         # videos from which a channel is listed by itself
RULE_MAX = 100_000
PAGE = 25
PAGE_MAX = 100
THUMBS = 4
EVENT_IDS = 200
KEEP_GONE = 30 * 86400.0         # a deleted video's place: a redownload deletes it first
KEEP_NEVER = 365 * 86400.0       # the place of a video TubeArchivist never got
GATHER = 2.0                     # changes within this many seconds go as one event
LOOK_EVERY = 600.0


class TopicError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def bad(message: str) -> TopicError:
    return TopicError(400, "bad_request", message)


def same_name(name: str) -> str:
    return unicodedata.normalize("NFKC", name).casefold()


class Topics(threading.Thread):
    def __init__(self, db, events, lists, seen, playlists, stopping: threading.Event, clock=time.time):
        super().__init__(name="topics", daemon=True)
        self.db = db
        self.events = events
        self.lists = lists
        self.seen = seen
        self.playlists = playlists       # its kept video objects (Playlists.slim_videos)
        self.stopping = stopping
        self.clock = clock
        self.lock = threading.RLock()    # one change, with its event, at a time
        self.wake = threading.Event()
        self.held: dict | None = None    # what was last told: see _snapshot()
        db.connect().executescript(SCHEMA)

    # -- what's where ------------------------------------------------------------------------

    def rule(self) -> int | None:
        value = self.db.get_meta("topics_rule")
        return RULE if value is None else None if value == "never" else int(value)

    def _channels(self) -> dict:
        """Every channel's own topic, the pins, and the channels that are listed."""
        topic = {r["channel_id"]: r["topic_id"] for r in self.db.all("SELECT channel_id, topic_id FROM topic_channels")}
        pins = {r["channel_id"] for r in self.db.all("SELECT channel_id FROM topic_pins")}
        listed = pins | {r["channel_id"] for r in self.db.all("SELECT channel_id FROM channel_sizes WHERE subscribed=1")}
        rule = self.rule()
        if rule is not None:
            listed |= {r["channel_id"] for r in self.db.all(
                "SELECT channel_id FROM channel_videos GROUP BY channel_id HAVING COUNT(*) >= ?", (rule,))
                if r["channel_id"] not in topic}
        return {"topic": topic, "pins": pins, "listed": listed}

    def _videos(self, channels: dict) -> dict[str, list[dict]]:
        """The videos of every topic and of Unsorted, in no order."""
        found: dict[str, list[dict]] = defaultdict(list)
        for row in self.db.all("SELECT v.youtube_id, v.channel_id, v.published, v.downloaded, v.category, "
                               "v.thumb_url, t.topic_id AS own FROM channel_videos v "
                               "LEFT JOIN topic_videos t ON t.youtube_id = v.youtube_id"):
            of_channel = channels["topic"].get(row["channel_id"])
            topic_id = row["own"] or of_channel
            if topic_id is None and row["channel_id"] in channels["listed"]:
                continue
            found[topic_id or UNSORTED].append(
                {**dict(row), "topic_by": "video" if row["own"] else "channel" if of_channel else None})
        return found

    @staticmethod
    def _ordered(videos: list[dict], sort: str = "downloaded", order: str = "desc") -> list[dict]:
        sign = -1 if order == "desc" else 1
        return sorted(videos, key=lambda v: (v[sort] is None, sign * (v[sort] or 0), v["youtube_id"]))

    def _shape(self, topic_id: str, name: str | None, videos: list[dict], channels: dict, unseen: set[str]) -> dict:
        newest = self._ordered(videos)
        shaped = {"id": topic_id, "name": name, "videos": len(videos),
                  "unseen": sum(1 for v in videos if v["youtube_id"] in unseen),
                  "channels": sum(1 for t in channels["topic"].values() if t == topic_id),
                  "newest_download": int(newest[0]["downloaded"]) if newest and newest[0]["downloaded"] else None,
                  "thumbs": [v["thumb_url"] for v in newest if v["thumb_url"]][:THUMBS]}
        if topic_id == UNSORTED:
            del shaped["name"], shaped["channels"]
        return shaped

    def _rows(self) -> list:
        return self.db.all("SELECT * FROM topics ORDER BY place, made, id")

    def _topic(self, topic_id) -> dict:
        known = isinstance(topic_id, str) and TOPIC_ID.fullmatch(topic_id)
        row = self.db.one("SELECT * FROM topics WHERE id=?", (topic_id,)) if known else None
        if row is None:
            raise TopicError(404, "not_found", "No such topic")
        return dict(row)

    def indexed(self) -> str | None:
        """When TubeArchivist's videos were last read whole; None before the first read that kept
        when each was downloaded."""
        read = self.db.get_meta("channel_videos_read")
        return iso(float(read)) if read and self.db.get_meta("channel_videos_downloads") else None

    # -- reading -----------------------------------------------------------------------------

    def every(self) -> dict:
        channels = self._channels()
        videos, unseen = self._videos(channels), self.seen.unseen_ids()
        return {"topics": [self._shape(r["id"], r["name"], videos.get(r["id"], []), channels, unseen)
                           for r in self._rows()],
                "unsorted": self._shape(UNSORTED, None, videos.get(UNSORTED, []), channels, unseen),
                "rule": {"channel_videos": self.rule()}, "indexed": self.indexed()}

    def one(self, topic_id: str) -> dict:
        name = None if topic_id == UNSORTED else self._topic(topic_id)["name"]
        channels = self._channels()
        shaped = self._shape(topic_id, name, self._videos(channels).get(topic_id, []), channels,
                             self.seen.unseen_ids())
        names = {r["channel_id"]: r["name"] for r in self.db.all("SELECT channel_id, name FROM channel_sizes")}
        counts = {r["channel_id"]: r["n"] for r in self.db.all(
            "SELECT channel_id, COUNT(*) AS n FROM channel_videos GROUP BY channel_id")}
        placed = [{"channel_id": c, "name": names.get(c), "videos": counts.get(c, 0)}
                  for c, t in channels["topic"].items() if t == topic_id]
        placed.sort(key=lambda c: (c["name"] is None, (c["name"] or "").casefold(), c["channel_id"]))
        return {"topic": shaped, "placed": placed}

    def videos(self, topic_id: str, page: int = 1, size: int = PAGE, sort: str = "downloaded", order: str = "desc",
               only_ids: bool = False) -> dict:
        if sort not in ("downloaded", "published") or order not in ("asc", "desc"):
            raise bad("sort is downloaded or published; order asc or desc")
        if topic_id != UNSORTED:
            self._topic(topic_id)
        channels = self._channels()
        placed = self._videos(channels)
        found = self._ordered(placed.get(topic_id, []), sort, order)
        if only_ids:
            return {"youtube_ids": [v["youtube_id"] for v in found], "total": len(found), "indexed": self.indexed()}
        page, size = max(page, 1), min(max(size, 1), PAGE_MAX)
        shown = found[(page - 1) * size:page * size]
        objects = self.playlists.slim_videos([v["youtube_id"] for v in shown])
        suggest = self._suggester(placed) if topic_id == UNSORTED and shown else None
        videos = []
        for video in shown:
            if video["youtube_id"] not in objects:
                continue                             # deleted from TubeArchivist a moment ago
            entry = {**objects[video["youtube_id"]], "topic_by": video["topic_by"]}
            if suggest is not None:
                entry["suggested"] = suggest(video)
            videos.append(entry)
        return {"videos": videos, "page": page, "size": size, "total": len(found), "indexed": self.indexed()}

    def _suggester(self, placed: dict[str, list[dict]]):
        """What an Unsorted video's topic could be: where its channel's other videos were put, else the
        topic with the most videos of its YouTube category, else the category's name for a new one."""
        rows = self._rows()
        by_channel: dict[str, Counter] = defaultdict(Counter)
        by_category: dict[str, Counter] = defaultdict(Counter)
        for row in rows:                              # in the user's order, which settles a tie
            for video in placed.get(row["id"], []):
                if video["topic_by"] == "video":
                    by_channel[video["channel_id"]][row["id"]] += 1
                if video["category"]:
                    by_category[video["category"]][row["id"]] += 1
        names = {r["id"]: r["name"] for r in rows}
        by_name = {r["same"]: r["id"] for r in rows}

        def suggest(video: dict) -> dict | None:
            category = video["category"]
            counted = by_channel.get(video["channel_id"]) or by_category.get(category)
            topic_id = counted.most_common(1)[0][0] if counted else by_name.get(same_name(category or ""))
            if topic_id:
                return {"topic_id": topic_id, "name": names[topic_id]}
            return {"topic_id": None, "name": category} if category else None
        return suggest

    def of(self, youtube_ids: list[str], channel_ids: list[str]) -> dict:
        if len(youtube_ids) + len(channel_ids) > IDS_MAX:
            raise bad(f"At most {IDS_MAX} at once")
        channels = self._channels()
        own, home = {}, {}
        if youtube_ids:
            marks = ",".join("?" * len(youtube_ids))
            own = {r["youtube_id"]: r["topic_id"] for r in self.db.all(
                f"SELECT youtube_id, topic_id FROM topic_videos WHERE youtube_id IN ({marks})", tuple(youtube_ids))}
            home = {r["youtube_id"]: channels["topic"].get(r["channel_id"]) for r in self.db.all(
                f"SELECT youtube_id, channel_id FROM channel_videos WHERE youtube_id IN ({marks})", tuple(youtube_ids))}
        return {"videos": [{"youtube_id": y, "topic_id": own.get(y) or home.get(y),
                            "topic_by": "video" if own.get(y) else "channel" if home.get(y) else None}
                           for y in youtube_ids],
                "channels": [{"channel_id": c, **self._of_channel(c, channels)} for c in channel_ids]}

    @staticmethod
    def _of_channel(channel_id: str, channels: dict) -> dict:
        return {"topic_id": channels["topic"].get(channel_id), "pinned": channel_id in channels["pins"],
                "listed": channel_id in channels["listed"]}

    def for_sizes(self):
        """For GET /api/channels/sizes: a function giving each channel's topic, pin and whether it's listed."""
        channels = self._channels()
        return lambda channel_id: self._of_channel(channel_id, channels)

    def counts(self) -> dict:
        channels = self._channels()
        return {"topics": len(self._rows()), "unsorted": len(self._videos(channels).get(UNSORTED, [])),
                "listed": len(channels["listed"])}

    # -- changing ----------------------------------------------------------------------------

    def _checked_name(self, value, but: str | None = None) -> str:
        name = " ".join(value.split()) if isinstance(value, str) else ""
        if not 1 <= len(name) <= NAME_MAX or any(unicodedata.category(c) in ("Cc", "Cs") for c in name):
            raise bad(f"name should be text of 1 to {NAME_MAX} characters")
        held = self.db.one("SELECT id FROM topics WHERE same=?", (same_name(name),))
        if same_name(name) == UNSORTED or (held is not None and held["id"] != but):
            raise TopicError(409, "name_taken", f"There is a topic named {name} already")
        return name

    def _in_one_go(self, work) -> None:
        conn = self.db.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            work(conn)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def _shown(self, topic_id: str) -> dict:
        return self.one(topic_id)["topic"]

    def make(self, body: dict, device: str | None) -> dict:
        with self.lock:
            name = self._checked_name(body.get("name"))
            rows = self._rows()
            if len(rows) >= TOPICS_MAX:
                raise TopicError(400, "too_many", f"At most {TOPICS_MAX} topics")
            topic_id = "t_" + secrets.token_hex(5)
            self.db.execute("INSERT INTO topics(id, name, same, place, made) VALUES(?, ?, ?, ?, ?)",
                            (topic_id, name, same_name(name), rows[-1]["place"] + 1 if rows else 0, self.clock()))
            self._tell("made", device, [topic_id])
            return {"topic": self._shown(topic_id)}

    def change(self, topic_id: str, body: dict, device: str | None) -> dict:
        with self.lock:
            held = self._topic(topic_id)
            if not {"name", "after"} & set(body):
                raise bad('Send {"name"}, {"after"} or both')
            name = self._checked_name(body["name"], topic_id) if "name" in body else held["name"]
            before = [r["id"] for r in self._rows()]
            order = before
            if "after" in body:
                after = body["after"]
                order = [t for t in before if t != topic_id]
                if after is not None and after not in order:
                    raise bad("after should be another topic's ID, or null for the top")
                order.insert(0 if after is None else order.index(after) + 1, topic_id)
            if name != held["name"] or order != before:
                def work(conn):
                    conn.execute("UPDATE topics SET name=?, same=? WHERE id=?", (name, same_name(name), topic_id))
                    conn.executemany("UPDATE topics SET place=? WHERE id=?", list(enumerate(order)))
                self._in_one_go(work)
                self._tell("changed", device, [topic_id])
            return {"topic": self._shown(topic_id)}

    def delete(self, topic_id: str, device: str | None) -> dict:
        with self.lock:
            self._topic(topic_id)

            def work(conn):
                for table, column in (("topic_videos", "topic_id"), ("topic_channels", "topic_id"), ("topics", "id")):
                    conn.execute(f"DELETE FROM {table} WHERE {column}=?", (topic_id,))
            self._in_one_go(work)
            self._tell("deleted", device, [topic_id])
            return {"topic": None, "deleted": topic_id}

    def place(self, body: dict, device: str | None) -> dict:
        asked = {}
        for field in ("youtube_ids", "channel_ids"):
            values = body.get(field)
            values = [] if values is None else values
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise bad(f"{field} should be a list of IDs")
            asked[field] = list(dict.fromkeys(values))
        if not 1 <= sum(map(len, asked.values())) <= IDS_MAX:
            raise bad(f"Send 1 to {IDS_MAX} youtube_ids and channel_ids together")
        if "topic_id" not in body:
            raise bad("topic_id should be a topic's ID, or null to take these out of theirs")
        topic_id = body["topic_id"]
        videos = [v for v in asked["youtube_ids"] if YOUTUBE_ID.fullmatch(v)]
        channels = [c for c in asked["channel_ids"] if CHANNEL_ID.fullmatch(c)]
        refused = [v[:64] for v in asked["youtube_ids"] + asked["channel_ids"] if v not in videos and v not in channels]
        with self.lock:
            if topic_id is not None:
                self._topic(topic_id)
            now = self.clock()
            changed: dict[str, list[str]] = {"youtube_id": [], "channel_id": []}
            from_topics: set[str] = set()

            def work(conn):
                for table, column, ids in (("topic_videos", "youtube_id", videos),
                                           ("topic_channels", "channel_id", channels)):
                    for key in ids:
                        held = conn.execute(f"SELECT topic_id FROM {table} WHERE {column}=?", (key,)).fetchone()
                        if (held["topic_id"] if held else None) == topic_id:
                            continue
                        changed[column].append(key)
                        if held:
                            from_topics.add(held["topic_id"])
                        conn.execute(f"DELETE FROM {table} WHERE {column}=?", (key,))
                        if topic_id is None:
                            continue
                        if table == "topic_channels":
                            conn.execute("INSERT INTO topic_channels(channel_id, topic_id, at) VALUES(?, ?, ?)",
                                         (key, topic_id, now))
                        else:
                            conn.execute("INSERT INTO topic_videos(youtube_id, topic_id, at, came) VALUES(?, ?, ?, "
                                         "EXISTS(SELECT 1 FROM channel_videos WHERE youtube_id=?))",
                                         (key, topic_id, now, key))
            self._in_one_go(work)
            if changed["youtube_id"] or changed["channel_id"]:
                self._tell("placed", device, [*([topic_id] if topic_id else []), *sorted(from_topics)],
                           changed["youtube_id"], changed["channel_id"])
            return {"topic": self._shown(topic_id) if topic_id else None,
                    "changed": len(changed["youtube_id"]) + len(changed["channel_id"]), "not_taken": refused}

    def pin(self, channel_id: str, body: dict, device: str | None) -> dict:
        pinned = body.get("pinned")
        if not isinstance(pinned, bool):
            raise bad('Send {"pinned": true} or {"pinned": false}')
        if not CHANNEL_ID.fullmatch(channel_id):
            raise TopicError(404, "not_found", "That isn't a channel's ID")
        with self.lock:
            if pinned:
                cur = self.db.execute("INSERT OR IGNORE INTO topic_pins(channel_id, at) VALUES(?, ?)",
                                      (channel_id, self.clock()))
            else:
                cur = self.db.execute("DELETE FROM topic_pins WHERE channel_id=?", (channel_id,))
            if cur.rowcount:
                self._tell("pinned", device, [], [], [channel_id])
                self.lists.know(channel_id)
            return {"channel_id": channel_id, **self._of_channel(channel_id, self._channels())}

    def set_rule(self, body: dict, device: str | None) -> dict:
        value = body.get("channel_videos", False)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= RULE_MAX):
            raise bad(f"channel_videos should be a whole number of 1 to {RULE_MAX:,}, or null for never")
        with self.lock:
            if value != self.rule():
                self.db.set_meta("topics_rule", "never" if value is None else str(value))
                self._tell("rule", device, [])
            return {"rule": {"channel_videos": self.rule()}}

    # -- telling -----------------------------------------------------------------------------

    def _snapshot(self) -> dict:
        """What the pages show, to find what a change touched: every topic's videos and whether each
        is unseen, and the listed channels."""
        channels = self._channels()
        unseen = self.seen.unseen_ids()
        topics = {r["id"]: {} for r in self._rows()}
        topics[UNSORTED] = {}
        for topic_id, videos in self._videos(channels).items():
            topics[topic_id] = {v["youtube_id"]: v["youtube_id"] in unseen for v in videos}
        return {"topics": topics, "listed": set(channels["listed"])}

    @staticmethod
    def _marks(snapshot: dict) -> dict:
        def mark(value) -> str:
            return hashlib.sha256(json.dumps(sorted(value)).encode()).hexdigest()[:16]
        return {**{t: mark(v.items()) for t, v in snapshot["topics"].items()}, "": mark(snapshot["listed"])}

    def _differences(self) -> tuple[bool, list[str], list[str], list[str]]:
        """Whether anything changed since the last event, and which topics, videos and channels; they
        count as told now. After a restart only the topics are known, from their marks."""
        now = self._snapshot()
        marks = self._marks(now)
        held = json.loads(self.db.get_meta("topics_told") or "null")
        before, self.held = self.held, now
        if marks != held:
            self.db.set_meta("topics_told", json.dumps(marks))
        if held is None or marks == held:
            return False, [], [], []
        topics = [t for t in marks if t and marks[t] != held.get(t)]
        if before is None:
            return True, topics, [], []
        videos = {y for t in topics for y, _ in
                  before["topics"].get(t, {}).items() ^ now["topics"][t].items()}
        return True, topics, sorted(videos), sorted(before["listed"] ^ now["listed"])

    def _tell(self, what: str, device: str | None, topic_ids: list[str], youtube_ids: list[str] | None = None,
              channel_ids: list[str] | None = None) -> None:
        _, topics, _, channels = self._differences()
        self.events.add("topics_changed", {
            "what": what, "topic_ids": list(dict.fromkeys([*topic_ids, *topics])),
            "youtube_ids": (youtube_ids or [])[:EVENT_IDS],
            "channel_ids": list(dict.fromkeys([*(channel_ids or []), *channels]))[:EVENT_IDS], "device": device})

    def look(self) -> bool:
        """Tell what others changed: a download, a deletion, a subscription or a seen mark."""
        with self.lock:
            changed, topics, videos, channels = self._differences()
            if not changed:
                return False
            self.events.add("topics_changed", {"what": "videos", "topic_ids": topics,
                                               "youtube_ids": videos[:EVENT_IDS], "channel_ids": channels[:EVENT_IDS],
                                               "device": None})
            return True

    def look_soon(self) -> None:
        self.wake.set()

    def on_event(self, event: dict) -> None:
        if event.get("type") == "seen_changed":
            self.look_soon()

    def read_whole(self) -> None:
        """TubeArchivist's videos were read whole: which placed ones it has, and the places of those gone
        too long are dropped."""
        now = self.clock()
        there = "youtube_id IN (SELECT youtube_id FROM channel_videos)"
        with self.lock:
            def work(conn):
                conn.execute(f"UPDATE topic_videos SET came=1, gone=NULL WHERE {there} AND (came=0 OR gone IS NOT NULL)")
                conn.execute(f"UPDATE topic_videos SET gone=? WHERE came=1 AND gone IS NULL AND NOT {there}", (now,))
                conn.execute("DELETE FROM topic_videos WHERE (came=1 AND gone < ?) OR (came=0 AND at < ?)",
                             (now - KEEP_GONE, now - KEEP_NEVER))
            self._in_one_go(work)
        self.look_soon()

    def run(self) -> None:
        while not self.stopping.is_set():
            self.wake.wait(LOOK_EVERY)
            if self.stopping.wait(GATHER):
                return
            self.wake.clear()
            try:
                if self.indexed():
                    self.look()
            except Exception:  # noqa: BLE001 - keep the thread going
                log.exception("Topics went wrong")
