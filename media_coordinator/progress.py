"""Progress and watched (phase 3).

Three ways a place reaches the coordinator:

- **Apps' saves** (`PUT /api/progress`): a TubeArchivist video by its YouTube ID, or a Jellyfin
  item of Jellyfin's own (a movie or episode) by its ID. Kept with the time, device and player,
  and passed on to the stream (not kept as events: apps save every few seconds).
- **The archiver** (`GET /api/progress?since=`, archiver feature `progress_since`): JRWI saves,
  read every 15 seconds, each with every version's place.
- **Jellyfin's own clients** (`UserDataChanged` on Jellyfin's live connection): plays outside
  the apps, as Jellyfin saves them when a play starts and stops (not while it plays).

and where it's written, through the link table:

- **TubeArchivist** (`POST /api/video/<id>/progress/`, `POST /api/watched/`): the place, held
  just short of TubeArchivist's own watched rule so it doesn't mark early, and the watched mark
  from the archive's rule (`watched_left` in the archiver's ping), on and off.
- **Jellyfin** (`POST /UserItems/{id}/UserData`): the place and played mark as given, which
  Jellyfin saves without its own 90% rule.
- **The archiver** (`PUT /api/progress/{post}`): plays of archived episodes in Jellyfin's own
  clients, with `device` "media-coordinator", `updated_at` from Jellyfin, and `finished` left
  out so the archive decides.

What the coordinator writes is set on its Settings page: **off**, **log only** (the default:
every write it would make is logged and not made, to compare with what the apps write now), or
**on**. Apps keep writing themselves until the ping says `progress_writes: "on"`.

No loops: the coordinator's own saves to the archiver carry its device name and are skipped when
they come back; its writes to Jellyfin are remembered for two minutes and skipped when Jellyfin
tells of them.
"""

from __future__ import annotations

import collections
import itertools
import json
import logging
import queue
import threading
import time
from datetime import datetime

from .archiver import Archiver, ArchiverError
from .connections import Connections
from .db import DB
from .events import Events, iso
from .jellyfin import Jellyfin, JellyfinError
from .links import LinkIndex, YOUTUBE_ID, post_row

log = logging.getLogger("media_coordinator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_history (
    day TEXT NOT NULL,          -- the coordinator's local date of the play
    kind TEXT NOT NULL,         -- youtube, jellyfin or jrwi
    key TEXT NOT NULL,          -- the YouTube ID, the Jellyfin item, or the archiver's item
    first_at REAL NOT NULL,     -- the first play that day
    last_at REAL NOT NULL,
    device TEXT,                -- the device of that first play
    PRIMARY KEY (day, kind, key)
);
CREATE TABLE IF NOT EXISTS progress (
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    position REAL,
    duration REAL,
    finished INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    device TEXT,
    player TEXT,
    source TEXT,
    PRIMARY KEY (kind, key)
);
CREATE INDEX IF NOT EXISTS progress_updated ON progress(updated_at);
CREATE TABLE IF NOT EXISTS progress_writes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    target TEXT NOT NULL,
    key TEXT NOT NULL,
    what TEXT NOT NULL,
    mode TEXT NOT NULL,
    result TEXT
);
CREATE INDEX IF NOT EXISTS progress_writes_at ON progress_writes(at);
CREATE TABLE IF NOT EXISTS client_writes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    received REAL NOT NULL,
    device TEXT,
    player TEXT,
    target TEXT NOT NULL,
    key TEXT NOT NULL,
    position REAL,
    watched INTEGER,
    played TEXT,
    ok INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS client_writes_at ON client_writes(at);
"""

# Columns added to progress_writes in 0.8.2, for the comparison with the apps' own writes.
WRITE_COLUMNS = (("place", "REAL"), ("sent", "REAL"), ("watched", "INTEGER"),
                 ("jf_place", "REAL"), ("jf_played", "INTEGER"))   # 0.8.4: Jellyfin read back
CLIENT_TARGETS = ("tubearchivist", "jellyfin", "archiver")
HISTORY_DAYS = 30                  # (0.15.0) days of watch history kept
LOG_DAYS = 30                      # how long the coordinator's writes and the apps' are kept
LOG_ROWS = 100_000

MODES = ("off", "log", "on")
DEFAULT_MODE = "log"
DEVICE = "media-coordinator"       # the device name on the coordinator's saves to the archiver
WATCHED_LEFT_DEFAULT = 120.0       # the archive's default, used until its ping has been read
SHORT_PERCENT_DEFAULT = 5.0         # the archive's share of a short video (fixed there)
LEFT_MAX = 3600.0                   # the coordinator's own rule (0.20.0): seconds left, 0 to an hour
PERCENT_MAX = 50.0                  # and the share of a shorter video, 0 to half
ARCHIVER_EVERY = 15
ARCHIVER_OVERLAP = 6 * 3600.0  # (0.9.1) look back this far for archive saves sent later with an older time
ECHO_SECONDS = 120
MIN_MOVE = 10.0                    # a place that moved less than this isn't written again...
MIN_GAP = 60.0                     # ...unless this long has passed since the last write
KINDS = {"youtube_id": "youtube", "jellyfin_id": "jellyfin"}
TA_PLUGIN = "dc97d0c6-28b0-4242-afb4-5833ae1b3715"   # TubeArchivistMetadata's GUID (its Constants.cs)
PLUGIN_CHECK_EVERY = 300
APP_SESSION_WAIT = 20.0    # Jellyfin's word is held this long, so an app's last save can come first
# An app saved within this of Jellyfin's change: it's that app's play session. Jellyfin stops a
# session that hasn't checked in for over 5 minutes, at its 5-minute idle check, so up to 10
# minutes after the app last reported, as a stop with the last reported place, which is "played,
# no place" when the reports carried none (CheckForIdlePlayback in its SessionManager). 600 s
# (up to 0.8.4) sat right on that edge; 15 minutes leaves room.
APP_SESSION_WINDOW = 900.0
# Jellyfin's "played, no place" is also what that idle stop leaves; for it, an app's unfinished
# save this recent is still taken as the session's (0.8.5).
IDLE_STOP_WINDOW = 1800.0
PLACE_OK = 15.0
TA_KEEPS_FROM = 5.0        # TubeArchivist keeps no place up to this many seconds (its VideoProgressView)
READBACK_AFTER_SESSION = 30.0  # Jellyfin is read back this long after it tells of an app's session


def parse_time(value) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    if "." in text:  # Jellyfin writes 7 decimals
        head, _, tail = text.partition(".")
        digits = "".join(itertools.takewhile(str.isdigit, tail))
        rest = tail[len(digits):]
        text = f"{head}.{digits[:6]}{rest}"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.timestamp()


def clock_text(seconds: float) -> str:
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"


def is_watched(position: float | None, duration: float | None, watched_left: float,
               short_percent: float = 5.0) -> bool | None:
    """The archive's rule (its contract v0.22), and the coordinator's own for TubeArchivist videos
    since 0.20.0: watched when what's left is at most `watched_left` seconds, or `short_percent` of
    the length when that's shorter; at most a second when either is 0. None when there's no length
    to go by."""
    if position is None or not duration or duration <= 0:
        return None
    window = 1.0 if watched_left <= 0 or short_percent <= 0 else min(watched_left, short_percent / 100 * duration)
    return duration - position <= window


def ta_hold(position: float, duration: float | None) -> float:
    """A place TubeArchivist keeps without marking the video watched by its own rule
    (calc_is_watched: half of a video under a minute, 90% up to 15 minutes, else 3 minutes
    before the end)."""
    if not duration or duration <= 0:
        return position
    if duration < 60:
        threshold = 0.5
    elif duration > 900:
        threshold = 1 - 180 / duration
    else:
        threshold = 0.9
    limit = duration * threshold - 1.0
    return min(position, max(limit, 0.0))


class ProgressStore:
    def __init__(self, db: DB, events: Events | None = None, clock=time.time):
        self.db = db
        self.events = events
        self.clock = clock
        self.history_trimmed = ""
        conn = db.connect()
        conn.executescript(SCHEMA)
        have = {r[1] for r in conn.execute("PRAGMA table_info(progress_writes)")}
        for name, kind in WRITE_COLUMNS:
            if name not in have:
                conn.execute(f"ALTER TABLE progress_writes ADD COLUMN {name} {kind}")
        if "off_list" not in {r[1] for r in conn.execute("PRAGMA table_info(progress)")}:
            # (0.32.0) when it was taken off Continue watching; NULL once it's played again
            conn.execute("ALTER TABLE progress ADD COLUMN off_list REAL")
            self.forget_marks()

    def forget_marks(self) -> None:
        """Up to 0.31.0 a mark by hand on a video without a place counted as a play. The days' lists lose
        those: a day's only play that's the very save of a mark, at the start and by no player."""
        gone = self.db.execute(
            "DELETE FROM watch_history WHERE kind='youtube' AND first_at=last_at AND EXISTS (SELECT 1 FROM progress p "
            "WHERE p.kind='youtube' AND p.key=watch_history.key AND p.source='app' AND p.player IS NULL "
            "AND p.position < 1 AND ABS(p.updated_at - watch_history.first_at) < 2)").rowcount
        if gone:
            log.info("Took %d marks by hand out of the watch history", gone)

    @staticmethod
    def shape(row) -> dict:
        key_name = "youtube_id" if row["kind"] == "youtube" else "jellyfin_id"
        return {key_name: row["key"], "position": row["position"], "duration": row["duration"],
                "finished": bool(row["finished"]), "updated_at": iso(row["updated_at"]),
                "device": row["device"], "player": row["player"], "source": row["source"]}

    def get(self, kind: str, key: str) -> dict | None:
        row = self.db.one("SELECT * FROM progress WHERE kind=? AND key=?", (kind, key))
        return self.shape(row) if row else None

    def row(self, kind: str, key: str):
        return self.db.one("SELECT * FROM progress WHERE kind=? AND key=?", (kind, key))

    def save(self, kind: str, key: str, position, duration, finished: bool, updated_at: float | None,
             device: str | None, player: str | None, source: str, play: bool = True) -> tuple[dict, bool]:
        """Keeps the save unless what's kept is newer. Answers what's kept, and whether it changed. A
        `play` made after the video was taken off Continue watching puts it back there."""
        now = self.clock()
        stamp = min(updated_at, now) if updated_at else now
        old = self.row(kind, key)
        if old is not None and old["updated_at"] > stamp:
            return self.shape(old), False
        if duration is None and old is not None:
            duration = old["duration"]
        self.db.execute(
            "INSERT INTO progress(kind, key, position, duration, finished, updated_at, device, player, source) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(kind, key) DO UPDATE SET position=excluded.position, "
            "duration=excluded.duration, finished=excluded.finished, updated_at=excluded.updated_at, "
            "device=excluded.device, player=excluded.player, source=excluded.source",
            (kind, key, position, duration, 1 if finished else 0, stamp, device, player, source))
        if play:
            self.db.execute("UPDATE progress SET off_list=NULL WHERE kind=? AND key=? AND off_list < ?",
                            (kind, key, stamp))
        record = self.get(kind, key)
        if self.events is not None:
            self.events.flash("progress", record)
        return record, True

    def set_off_list(self, youtube_ids: list[str], off: bool, device: str | None) -> list[str]:
        """(0.32.0) Takes videos off Continue watching, or puts them back. Nothing else about them
        changes, `updated_at` least of all. Answers those it changed."""
        changed = []
        for youtube_id in dict.fromkeys(youtube_ids):
            if self.db.execute("UPDATE progress SET off_list=? WHERE kind='youtube' AND key=? AND off_list IS "
                               + ("NULL" if off else "NOT NULL"),
                               (self.clock() if off else None, youtube_id)).rowcount:
                changed.append(youtube_id)
        if changed and self.events is not None:
            self.events.add("continue_changed", {"youtube_ids": changed, "removed": off, "device": device})
        return changed

    def since(self, since: float, limit: int) -> tuple[list[dict], bool]:
        rows = self.db.all("SELECT * FROM progress WHERE updated_at >= ? ORDER BY updated_at, kind, key LIMIT ?",
                           (since, limit + 1))
        return [self.shape(r) for r in rows[:limit]], len(rows) > limit

    def continue_watching(self, limit: int) -> list[dict]:
        """TubeArchivist videos started and not finished, last played first, without those taken off the
        list since they were last played (0.32.0). A JRWI episode's video
        (an episode's YouTube upload, or a members-only video handed over to TubeArchivist, as the
        link table knows them) is left out (0.13.1, the user's choice): it's the archive's, and
        shows in the apps' JRWI section from the archiver's own Continue watching."""
        jrwi = ("AND NOT EXISTS (SELECT 1 FROM jrwi_posts j WHERE j.youtube_id = progress.key) "
                if self.db.one("SELECT name FROM sqlite_master WHERE type='table' AND name='jrwi_posts'") else "")
        rows = self.db.all("SELECT * FROM progress WHERE kind='youtube' AND finished=0 AND position >= 10 "
                           "AND off_list IS NULL "
                           "AND (duration IS NULL OR position < duration - 1) " + jrwi +
                           "ORDER BY updated_at DESC LIMIT ?", (limit,))
        return [self.shape(r) for r in rows]

    # what the coordinator wrote, or would have

    def note_write(self, target: str, key: str, what: str, mode: str, result: str | None,
                   place: float | None = None, sent: float | None = None, watched: bool | None = None,
                   jf_place: float | None = None, jf_played: bool | None = None) -> None:
        self.db.execute("INSERT INTO progress_writes(at, target, key, what, mode, result, place, sent, watched, "
                        "jf_place, jf_played) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (self.clock(), target, key, what, mode, result, place, sent,
                         None if watched is None else int(watched), jf_place,
                         None if jf_played is None else int(jf_played)))
        self.trim("progress_writes")

    # -- what was watched each day (0.15.0) ---------------------------------------------------

    def note_played(self, kind: str, key: str, at: float, device: str | None) -> None:
        """A play of a video or episode at a time: kept once a day, with the day's first play's time."""
        day = time.strftime("%Y-%m-%d", time.localtime(at))
        self.db.execute("INSERT INTO watch_history(day, kind, key, first_at, last_at, device) VALUES(?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(day, kind, key) DO UPDATE SET "
                        "device=CASE WHEN excluded.first_at < first_at THEN excluded.device ELSE device END, "
                        "first_at=MIN(first_at, excluded.first_at), last_at=MAX(last_at, excluded.last_at)",
                        (day, kind, key, at, at, device))
        oldest = time.strftime("%Y-%m-%d", time.localtime(self.clock() - HISTORY_DAYS * 86400))
        if oldest != self.history_trimmed:   # once a day, not at every save (0.18.1)
            self.history_trimmed = oldest
            self.db.execute("DELETE FROM watch_history WHERE day < ?", (oldest,))

    def history(self, day: str) -> list[dict]:
        rows = self.db.all("SELECT * FROM watch_history WHERE day=? ORDER BY first_at, kind, key", (day,))
        out = []
        for row in rows:
            entry = {"kind": row["kind"], "first_played": iso(row["first_at"]), "last_played": iso(row["last_at"]),
                     "device": row["device"]}
            entry[{"youtube": "youtube_id", "jellyfin": "jellyfin_id", "jrwi": "jrwi_item"}[row["kind"]]] = (
                int(row["key"]) if row["kind"] == "jrwi" else row["key"])
            out.append(entry)
        return out

    def trim(self, table: str) -> None:
        self.db.execute(f"DELETE FROM {table} WHERE at < ?", (self.clock() - LOG_DAYS * 86400,))
        self.db.execute(f"DELETE FROM {table} WHERE id <= (SELECT MAX(id) FROM {table}) - ?", (LOG_ROWS,))

    def add_client_writes(self, device: str, writes: list[dict]) -> int:
        """What an app wrote to TubeArchivist, Jellyfin or the archiver itself (already checked)."""
        now = self.clock()
        conn = self.db.connect()
        conn.execute("BEGIN")
        try:
            for w in writes:
                conn.execute(
                    "INSERT INTO client_writes(at, received, device, player, target, key, position, watched, played, "
                    "ok, error) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (w["at"], now, device, w.get("player"), w["target"], w["id"], w.get("position"),
                     None if w.get("watched") is None else int(w["watched"]), w.get("played"),
                     None if w.get("ok") is None else int(w["ok"]), w.get("error")))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        self.trim("client_writes")
        return len(writes)

    def writes(self, limit: int = 50) -> list:
        return self.db.all("SELECT * FROM progress_writes ORDER BY id DESC LIMIT ?", (limit,))


class Progress(threading.Thread):
    """Takes saves in, decides watched, and writes them to the other servers (or logs that it would)."""

    def __init__(self, store: ProgressStore, links: LinkIndex, connections: Connections, ta,
                 stopping: threading.Event, say=None, clock=time.time):
        super().__init__(name="progress", daemon=True)
        self.store = store
        self.db = store.db
        self.links = links
        self.connections = connections
        self.ta = ta
        self.stopping = stopping
        self.say = say or (lambda level, text: getattr(log, level, log.info)(text))
        self.clock = clock
        self.work: queue.Queue = queue.Queue(maxsize=5000)
        self.pending: dict[tuple, dict] = {}       # (target, key) -> the latest write wanted
        self.pending_lock = threading.Lock()
        self.last_written: dict[tuple, tuple] = {}  # (target, key) -> (position, finished, monotonic time)
        self.echoes: dict[str, tuple] = {}          # Jellyfin item -> (ticks, played, monotonic time)
        self.jf_seen: dict[str, tuple] = {}         # Jellyfin item -> (ticks, played) last told
        self.archiver_items_seen: dict[int, str] = {}
        self.next_archiver = 0.0
        self.state = {"archiver": {"error": None, "read": None}}
        self.after_ta_write = lambda youtube_id: None   # (0.9.0) Watch Later's counts may have changed
        self.saves_noted: dict[tuple, tuple] = {}
        self.held: collections.deque = collections.deque()   # (due, Jellyfin's entries)
        self.held_lock = threading.Lock()
        self.readbacks: dict[str, dict] = {}   # Jellyfin item -> what to compare it with, and when
        self.readback_lock = threading.Lock()
        self._plugin: tuple[float, dict] | None = None
        self.archiver_features = lambda: []   # the archiver link's ping features, set where it's started

    # -- settings ---------------------------------------------------------------------------

    def mode(self) -> str:
        value = self.db.get_meta("progress_mode")
        return value if value in MODES else DEFAULT_MODE

    def set_mode(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(mode)
        before = self.mode()
        self.db.set_meta("progress_mode", mode)
        if before != mode and self.store.events is not None:
            # Kept and numbered, so apps that read progress_writes switch at once, or when they open.
            self.store.events.add("progress_writes_changed", {"from": before, "to": mode})
        if mode != "off" and not self.db.get_meta("archiver_progress_since"):
            self.db.set_meta("archiver_progress_since", iso(self.clock()))

    def plugin_sync(self, fresh: bool = False) -> dict:
        """Whether the TubeArchivist Jellyfin plugin (TubeArchivistMetadata) copies progress
        between the two, which would race the coordinator's writes once they're on.
        `state`: `on`, `off`, `absent` (not installed), or `unknown` (the coordinator's Jellyfin
        user isn't an admin, so Jellyfin won't show plugin settings, or Jellyfin can't be asked)."""
        if not fresh and self._plugin and time.monotonic() - self._plugin[0] < PLUGIN_CHECK_EVERY:
            return self._plugin[1]
        config = self.connections.jellyfin()
        if not config:
            answer = {"state": "unknown", "why": "not signed in to Jellyfin"}
        else:
            client = Jellyfin(config["url"], config["token"], config["device_id"], config["user_id"])
            try:
                plugin = client.plugin_configuration(TA_PLUGIN)
                if plugin is None:
                    answer = {"state": "absent"}
                else:
                    directions = [name for key, name in (("JFTAProgressSync", "Jellyfin to TubeArchivist"),
                                                         ("TAJFProgressSync", "TubeArchivist to Jellyfin"))
                                  if plugin.get(key)]
                    answer = {"state": "on" if directions else "off", "directions": directions}
            except JellyfinError as err:
                why = ("the coordinator's Jellyfin user isn't an administrator, and Jellyfin shows plugin "
                       "settings only to administrators") if err.status == 403 else str(err)
                answer = {"state": "unknown", "why": why}
        self._plugin = (time.monotonic(), answer)
        return answer

    def note_save(self, key: str, who: str, player: str | None, position: float, finished: bool) -> None:
        """A save that came in, listed beside the writes it led to (log only and on)."""
        if self.mode() == "off":
            return
        last = self.saves_noted.get((who, key))
        now = time.monotonic()
        if last and last[1] == finished and abs(last[0] - position) < MIN_MOVE and now - last[2] < MIN_GAP:
            return
        self.saves_noted[(who, key)] = (position, finished, now)
        if len(self.saves_noted) > 5000:
            self.saves_noted.clear()
        text = f"{who}{f' (player {player[:8]})' if player else ''}: place {clock_text(position)}"
        self.store.note_write("save", key, text + (", watched" if finished else ""), self.mode(), None)

    def watched_left(self) -> float:
        """The archive's rule, for JRWI episodes and Jellyfin's own items."""
        value = self.db.get_meta("archiver_watched_left")
        try:
            return float(value) if value is not None else WATCHED_LEFT_DEFAULT
        except ValueError:
            return WATCHED_LEFT_DEFAULT

    # -- the coordinator's own rule for TubeArchivist videos (0.20.0) ----------------------------

    def watched_rule(self) -> dict:
        """When a TubeArchivist video counts as watched: kept by the coordinator, set on its page or
        by an app. Until one is saved it's the archive's (`watched_left`, and its 5%), saved as the
        coordinator's own as soon as the archiver's ping has been read, so a later change in the
        archive no longer moves it."""
        raw = self.db.get_meta("watched_rule")
        if raw:
            try:
                rule = json.loads(raw)
                return {"left_seconds": float(rule["left_seconds"]), "short_percent": float(rule["short_percent"]),
                        "source": "saved", "updated": rule.get("updated"), "device": rule.get("device")}
            except (ValueError, KeyError, TypeError):
                pass
        if self.db.get_meta("archiver_watched_left") is not None:
            self.save_rule(self.watched_left(), SHORT_PERCENT_DEFAULT, "the archive", tell=False)
            return self.watched_rule()
        return {"left_seconds": WATCHED_LEFT_DEFAULT, "short_percent": SHORT_PERCENT_DEFAULT,
                "source": "default", "updated": None, "device": None}

    def save_rule(self, left_seconds: float, short_percent: float, device: str | None, tell: bool = True) -> dict:
        if not (0 <= left_seconds <= LEFT_MAX) or not (0 <= short_percent <= PERCENT_MAX):
            raise ValueError(f"seconds left is 0 to {LEFT_MAX:.0f}, the share 0 to {PERCENT_MAX:.0f}%")
        self.db.set_meta("watched_rule", json.dumps({"left_seconds": float(left_seconds),
                                                     "short_percent": float(short_percent),
                                                     "updated": iso(self.clock()), "device": device}))
        rule = self.watched_rule()
        if tell and self.store.events is not None:
            self.store.events.add("watched_rule_changed", {"left_seconds": rule["left_seconds"],
                                                           "short_percent": rule["short_percent"],
                                                           "device": device})
        return rule

    def ta_watched(self, position: float | None, duration: float | None) -> bool | None:
        rule = self.watched_rule()
        return is_watched(position, duration, rule["left_seconds"], rule["short_percent"])

    # -- saves from the apps ---------------------------------------------------------------

    def app_save(self, kind: str, key: str, body: dict, device: dict) -> dict:
        """PUT /api/progress. `kind` is youtube or jellyfin. Raises ValueError for a bad save."""
        position = body.get("position")
        if not isinstance(position, (int, float)) or isinstance(position, bool) or position < 0:
            raise ValueError("position should be a number of seconds, 0 or more")
        duration = body.get("duration")
        if duration is not None and (not isinstance(duration, (int, float)) or isinstance(duration, bool) or duration <= 0):
            raise ValueError("duration should be a number of seconds above 0")
        finished = body.get("finished")
        if finished is not None and not isinstance(finished, bool):
            raise ValueError("finished should be true, false or left out")
        player = body.get("player")
        if player is not None:
            if not isinstance(player, (str, int)):
                raise ValueError("player should be text")
            player = str(player)[:64]
        updated_at = None
        if body.get("updated_at") is not None:
            updated_at = parse_time(body.get("updated_at"))
            if updated_at is None:
                raise ValueError("updated_at should be a time with a UTC offset")
        if kind == "youtube" and not YOUTUBE_ID.match(key):
            raise ValueError("youtube_id should be a YouTube video ID")
        if kind == "jellyfin":
            row = self.links.db.one("SELECT youtube_id, jrwi_post FROM jf_items WHERE id=?", (key,))
            if row is not None and row["youtube_id"]:
                kind, key = "youtube", row["youtube_id"]   # TubeArchivist's copy: the video is the thing
        if duration is None:
            old = self.store.row(kind, key)
            duration = old["duration"] if old is not None else None
        old = self.store.row(kind, key)
        # A watched button, not a play: it says `finished`, and comes from no player, or leaves the place
        # where it was, or at the start (0.32.0; before, only the place told, so the mark of a video
        # without one counted as a play, and so did taking the mark off one that was part way).
        mark_only = body.get("finished") is not None and (
            player is None or position < 1
            or (old is not None and abs(float(position) - (old["position"] or 0)) < 1))
        if finished is None:
            finished = bool(self.ta_watched(float(position), duration) if kind == "youtube"
                            else is_watched(float(position), duration, self.watched_left()))
        record, changed = self.store.save(kind, key, float(position), duration, finished, updated_at,
                                          device["name"], player, "app", play=not mark_only)
        if not mark_only:
            self.played(kind, key, updated_at or self.clock(), device["name"])
        if changed:
            self.note_save(key, device["name"], player, record["position"], record["finished"])
        if changed and kind == "youtube":
            self.plan_youtube(key, record)
            for entry in self.links.db.all("SELECT id FROM jf_items WHERE youtube_id=?", (key,)):
                self.schedule_readback(entry["id"], "youtube", key, APP_SESSION_WINDOW)
        return record

    # -- deciding the writes ---------------------------------------------------------------

    def want(self, target: str, key: str, job: dict) -> None:
        with self.pending_lock:
            self.pending[(target, key)] = job
        try:
            self.work.put_nowait(("write", target, key))
        except queue.Full:
            pass

    def plan_youtube(self, youtube_id: str, record: dict, skip_jellyfin: str | None = None) -> None:
        """A TubeArchivist video's place: to TubeArchivist and to its copies in Jellyfin."""
        if self.mode() == "off":
            return
        job = {"position": record["position"], "duration": record["duration"], "finished": record["finished"],
               "updated_at": record["updated_at"]}
        self.want("tubearchivist", youtube_id, job)
        for entry in self.links.db.all("SELECT id FROM jf_items WHERE youtube_id=?", (youtube_id,)):
            if entry["id"] != skip_jellyfin:
                self.want("jellyfin", entry["id"], job)

    # -- JRWI, from the archiver -----------------------------------------------------------

    def archiver(self) -> Archiver | None:
        config = self.connections.archiver()
        return Archiver(config["url"], config["token"]) if config else None

    def read_archiver(self, features: list[str]) -> None:
        if self.mode() == "off" or "progress_since" not in features:
            return
        client = self.archiver()
        if client is None:
            return
        since = self.db.get_meta("archiver_progress_since")
        if not since:  # the first time: what's already there isn't news
            self.db.set_meta("archiver_progress_since", iso(self.clock()))
            return
        # Ask from a while back: a save sent later with the time it was made (`updated_at`, as apps
        # do for saves kept while offline or queued) can be older than the last one seen, and
        # `since` alone would never give it. What was handled already is skipped by its time.
        asked = since
        if self.archiver_items_seen:   # not on the first read after a start, which would write them again
            since = iso(max(0.0, (parse_time(since) or self.clock()) - ARCHIVER_OVERLAP))
        for _ in range(20):
            answer = client.progress_since(since, 500)
            for item in answer.get("items") or []:
                self.jrwi_saved(item)
            since = answer.get("next_since") or since
            if since > asked:
                self.db.set_meta("archiver_progress_since", since)
            if not answer.get("more"):
                break
        self.state["archiver"].update(error=None, read=self.clock())

    def jrwi_saved(self, item: dict) -> None:
        item_id = item.get("item_id")
        stamp = item.get("updated_at")
        if not isinstance(item_id, int) or not isinstance(stamp, str):
            return
        handled = self.archiver_items_seen.get(item_id)
        if handled is not None and stamp <= handled:
            return  # asked again (next_since, or the look back): already handled, or older than what was
        self.archiver_items_seen[item_id] = stamp
        if len(self.archiver_items_seen) > 5000:
            self.archiver_items_seen.clear()
        if item.get("device") == DEVICE:
            return  # the coordinator's own save, back again
        finished = bool(item.get("finished"))
        place = item.get("position")
        if isinstance(place, (int, float)) and place > 0:
            self.played("jrwi", str(item_id), parse_time(stamp) or self.clock(), item.get("device"))
        self.note_save(f"archive {item_id}", f"{item.get('device') or 'The archive'}, in the archive",
                       item.get("player"), float(place) if isinstance(place, (int, float)) else 0.0, finished)
        done_youtube: set[str] = set()
        for version in item.get("versions") or []:
            post_id = version.get("post_id")
            if not isinstance(post_id, int):
                continue
            place = version.get("position")
            if not isinstance(place, (int, float)):
                # No place in any timeline: an episode marked watched (or not) in an app without
                # being played. Up to 0.9.0 these were skipped, so the mark never reached
                # TubeArchivist or Jellyfin; the mark is what the save is about, so it goes, from
                # the start.
                place = 0.0
            job = {"position": float(place), "duration": version.get("duration"),
                   "finished": finished, "updated_at": stamp}
            kind = version.get("version")
            row = self.links.db.one("SELECT youtube_id FROM jrwi_posts WHERE post_id=?", (post_id,))
            youtube_id = row["youtube_id"] if row else None
            if youtube_id is None and (kind == "youtube" or version.get("handed_over")):
                # A post the link table hasn't read yet (it reads the archiver whole every 6 hours,
                # and on new_item): its YouTube ID from the archiver now, so the mark isn't lost.
                youtube_id = self.post_youtube_id(post_id)
            if kind == "video" and not version.get("handed_over"):
                for entry in self.links.db.all("SELECT id FROM jf_items WHERE jrwi_post=?", (post_id,)):
                    self.want("jellyfin", entry["id"], job)
                    self.schedule_readback(entry["id"], "jrwi", str(post_id), APP_SESSION_WINDOW)
            elif kind in ("youtube", "video") and youtube_id and youtube_id not in done_youtube:
                # the YouTube version, or a video handed over to TubeArchivist's copy
                if kind == "video" and any(v.get("version") == "youtube" for v in item.get("versions") or []):
                    continue
                done_youtube.add(youtube_id)
                self.want("tubearchivist", youtube_id, job)
                for entry in self.links.db.all("SELECT id FROM jf_items WHERE youtube_id=?", (youtube_id,)):
                    self.want("jellyfin", entry["id"], job)
                    self.schedule_readback(entry["id"], "jrwi", str(post_id), APP_SESSION_WINDOW)

    def post_youtube_id(self, post_id: int) -> str | None:
        client = self.archiver()
        if client is None:
            return None
        try:
            post = client.post(post_id)
        except ArchiverError as err:
            log.info("Progress: reading the archiver's post %s: %s", post_id, err)
            return None
        if not post:
            return None
        self.links.put_posts([post])
        row = post_row(post)
        return row["youtube_id"] if row else None

    # -- Jellyfin's own clients ------------------------------------------------------------

    def user_data(self, entries: list[dict]) -> None:
        """From the Jellyfin follower's thread. Held for APP_SESSION_WAIT seconds first: when an app
        plays through Jellyfin and stops, its last save to the coordinator (or the archiver) and
        Jellyfin's word of the stopped session come at about the same time, and the save has to be
        in hand to tell the app's session from a play in Jellyfin's own clients."""
        with self.held_lock:
            self.held.append((time.monotonic() + APP_SESSION_WAIT, entries))

    def release_held(self, everything: bool = False) -> None:
        while True:
            with self.held_lock:
                if not self.held or (not everything and self.held[0][0] > time.monotonic()):
                    return
                _, entries = self.held.popleft()
            self.jellyfin_told(entries)

    def next_held(self) -> float | None:
        with self.held_lock:
            return self.held[0][0] if self.held else None

    def jellyfin_told(self, entries: list[dict]) -> None:
        mode = self.mode()
        for entry in entries:
            item_id = str(entry.get("ItemId") or "")
            if len(item_id) == 36 and item_id.count("-") == 4:  # a GUID written with dashes; Jellyfin's IDs have none
                item_id = item_id.replace("-", "")
            if not item_id:
                continue
            ticks = int(entry.get("PlaybackPositionTicks") or 0)
            played = bool(entry.get("Played"))
            before = self.jf_seen.get(item_id)
            self.jf_seen[item_id] = (ticks, played)
            echo = self.echoes.get(item_id)
            if echo and echo[1] == played and abs(echo[0] - ticks) <= 20_000_000 \
                    and time.monotonic() - echo[2] < ECHO_SECONDS:
                continue  # the coordinator's own write
            if before is None or before == (ticks, played):
                # Nothing moved, or first heard of since the coordinator started: a play starting
                # tells the old place again with a new time, which isn't news.
                continue
            row = self.links.db.one("SELECT * FROM jf_items WHERE id=?", (item_id,))
            if row is not None and row["type"] == "Series":
                continue
            stamp = parse_time(entry.get("LastPlayedDate")) or self.clock()
            position = ticks / 10_000_000
            window = IDLE_STOP_WINDOW if (played and ticks == 0) else APP_SESSION_WINDOW
            if row is not None and row["youtube_id"]:
                saved = self.store.row("youtube", row["youtube_id"])
                if saved is not None and saved["source"] == "app" \
                        and abs(stamp - saved["updated_at"]) <= (window if not saved["finished"] else APP_SESSION_WINDOW):
                    # An app's own play session through this Jellyfin copy (Tubedroid's way): the app's
                    # saves have the place. Jellyfin's mark (at its own 90%) isn't taken; Jellyfin is
                    # put back to the app's place and the archive's rule instead.
                    self.app_session(item_id, row["youtube_id"], saved["position"], saved["duration"],
                                     bool(saved["finished"]), ticks, played, saved["device"])
                    continue
            if row is not None and row["jrwi_post"] is not None:
                if mode == "off":
                    continue
                saved = self.archive_place(row["jrwi_post"])
                if saved is not None and saved.get("device") not in (None, DEVICE):
                    saved_at = parse_time(saved.get("updated_at"))
                    if saved_at is not None and abs(stamp - saved_at) <= window \
                            and isinstance(saved.get("position"), (int, float)):
                        # An app's play session through the archived video in Jellyfin: the app saved
                        # it to the archive itself, so nothing goes there; Jellyfin is put back to
                        # the archive's place.
                        self.app_session(item_id, f"archive post {row['jrwi_post']}", float(saved["position"]),
                                         saved.get("duration"), bool(saved.get("finished")), ticks, played,
                                         saved.get("device"))
                        continue
                if played:
                    continue  # Jellyfin's 90% mark isn't the archive's; mark watched in the apps
                self.note_save(f"archive post {row['jrwi_post']}", "Jellyfin", None, position, False)
                body = {"position": position, "updated_at": iso(stamp), "device": DEVICE}
                if before[1] and not played and ticks == 0:
                    body["finished"] = False  # marked unplayed in Jellyfin
                self.want("archiver", str(row["jrwi_post"]), {"body": body})
                continue
            jrwi_post = self.jrwi_post_for(row["youtube_id"]) if row is not None and row["youtube_id"] else None
            if jrwi_post is not None:
                # TubeArchivist's copy of a JRWI episode's YouTube upload (or of a handed-over video).
                # Its place is the archive's: apps save it there, not here, so up to 0.10.0 an app's
                # session through this copy was taken for a play in Jellyfin's own clients, and
                # Jellyfin's mark, by Jellyfin's rule, went to TubeArchivist, undoing the archive's.
                if mode == "off":
                    continue
                saved = self.archive_place(jrwi_post)
                if saved is not None and saved.get("device") not in (None, DEVICE):
                    saved_at = parse_time(saved.get("updated_at"))
                    if saved_at is not None and abs(stamp - saved_at) <= window \
                            and isinstance(saved.get("position"), (int, float)):
                        self.app_session(item_id, f"archive post {jrwi_post}", float(saved["position"]),
                                         saved.get("duration"), bool(saved.get("finished")), ticks, played,
                                         saved.get("device"))
                        continue
                if played:
                    continue  # Jellyfin's mark isn't the archive's; mark watched in the apps
                # Jellyfin's own clients: the place to the archive, which decides the mark, and to
                # TubeArchivist with the archive's rule (the archive's answer comes back as the
                # coordinator's own save, which isn't copied again).
                self.note_save(f"archive post {jrwi_post}", "Jellyfin", None, position, False)
                if ticks > 0:
                    self.played("youtube", row["youtube_id"], stamp, "Jellyfin")
                body = {"position": position, "updated_at": iso(stamp), "device": DEVICE}
                if before[1] and ticks == 0:
                    body["finished"] = False  # marked unplayed in Jellyfin
                self.want("archiver", str(jrwi_post), {"body": body})
                duration = self.item_duration(item_id)
                self.want("tubearchivist", row["youtube_id"], {
                    "position": position, "duration": duration, "updated_at": stamp,
                    "finished": False if "finished" in body else bool(is_watched(position, duration, self.watched_left()))})
                continue
            duration = self.item_duration(item_id)
            kind, key = ("youtube", row["youtube_id"]) if row is not None and row["youtube_id"] else ("jellyfin", item_id)
            finished = played or bool(self.ta_watched(position, duration) if kind == "youtube"
                                      else is_watched(position, duration, self.watched_left()))
            if played:
                position = duration or position
            record, changed = self.store.save(kind, key, position, duration, finished, stamp, "Jellyfin", None,
                                              "jellyfin", play=ticks > 0)
            if changed and ticks > 0:     # without a place it's Jellyfin's mark that changed, on or off
                self.played(kind, key, stamp, "Jellyfin")
            if changed:
                self.note_save(key, "Jellyfin", None, record["position"], record["finished"])
            if changed and kind == "youtube":
                self.plan_youtube(key, record, skip_jellyfin=item_id)

    def played(self, kind: str, key: str, at: float, device: str | None) -> None:
        """Into the day's watch history. A JRWI episode's video counts as its episode, so one played
        both ways is listed once."""
        if kind == "youtube":
            row = self.links.db.one("SELECT item_id FROM jrwi_posts WHERE youtube_id=? AND item_id IS NOT NULL "
                                    "LIMIT 1", (key,))
            if row is not None:
                kind, key = "jrwi", str(row["item_id"])
        try:
            self.store.note_played(kind, key, at, device)
        except Exception:  # noqa: BLE001 - history is a nicety; a play is never lost over it
            log.exception("Noting a play in the watch history went wrong")

    def jrwi_post_for(self, youtube_id: str) -> int | None:
        """The archive's post for a YouTube video: the episode's YouTube post, else a members-only
        post handed over to it. None for a video that isn't a JRWI episode's."""
        row = self.links.db.one("SELECT post_id FROM jrwi_posts WHERE youtube_id=? "
                                "ORDER BY (version='youtube') DESC, handed_over DESC, post_id LIMIT 1", (youtube_id,))
        return row["post_id"] if row else None

    def archive_place(self, post_id: int) -> dict | None:
        client = self.archiver()
        if client is None:
            return None
        try:
            return client.progress(post_id)
        except ArchiverError as err:
            log.info("Progress: asking the archiver about post %s: %s", post_id, err)
            return None

    def app_session(self, item_id: str, key: str, place: float, duration, finished: bool, ticks: int,
                    played: bool, device: str | None) -> None:
        """Jellyfin told of an app's own play session. If it left the item elsewhere than the app's
        place and the archive's rule say (such as played at Jellyfin's 90%), write that back to it.
        This write comes after Jellyfin's own, as it answers it."""
        if self.mode() == "off":
            return
        here = ticks / 10_000_000
        agrees = (played == finished) and (finished or abs(here - place) <= PLACE_OK)
        state = "played" if played else f"place {clock_text(here)}"
        self.store.note_write("save", key, f"Jellyfin, from {device or 'an app'}'s play session: {state}"
                              + ("" if agrees else " (not what the app saved)"), self.mode(), None)
        kind, ref = ("jrwi", key[len("archive post "):]) if key.startswith("archive post ") else ("youtube", key)
        self.schedule_readback(item_id, kind, ref, 0.0 if not agrees else READBACK_AFTER_SESSION)

    # -- reading Jellyfin back after an app's session (0.8.4, the Tubedroid chat's note of 2026-12-11) --

    def schedule_readback(self, item_id: str, kind: str, key: str, delay: float) -> None:
        """Read the item's user data from Jellyfin once, `delay` seconds from now (a later call for
        the same item moves it), and compare it with what the coordinator holds. Covers changes
        Jellyfin makes on its own during an app's play session, which it may not tell of in a way
        the coordinator can tie to the session (such as marking an item of unknown run time played)."""
        if self.mode() == "off" or not self.connections.jellyfin():
            return
        with self.readback_lock:
            self.readbacks[item_id] = {"due": time.monotonic() + delay, "kind": kind, "key": key,
                                       "since": self.clock()}

    def due_readbacks(self, everything: bool = False) -> list[tuple[str, dict]]:
        now = time.monotonic()
        with self.readback_lock:
            due = [(k, v) for k, v in self.readbacks.items() if everything or v["due"] <= now]
            for k, _ in due:
                del self.readbacks[k]
        return due

    def next_readback(self) -> float | None:
        with self.readback_lock:
            return min((v["due"] for v in self.readbacks.values()), default=None)

    def expected(self, kind: str, key: str) -> tuple[float, float | None, bool, float] | None:
        """What the coordinator holds for it: (place, length, watched, when saved), or None."""
        if kind == "youtube":
            row = self.store.row("youtube", key)
            if row is None or row["position"] is None:
                return None
            return float(row["position"]), row["duration"], bool(row["finished"]), row["updated_at"]
        saved = self.archive_place(int(key))
        if not saved or not isinstance(saved.get("position"), (int, float)):
            return None
        return (float(saved["position"]), saved.get("duration"), bool(saved.get("finished")),
                parse_time(saved.get("updated_at")) or self.clock())

    def read_back(self, item_id: str, job: dict) -> None:
        mode = self.mode()
        config = self.connections.jellyfin()
        if mode == "off" or not config:
            return
        held = self.expected(job["kind"], job["key"])
        if held is None:
            return
        place, duration, finished, saved_at = held
        client = Jellyfin(config["url"], config["token"], config["device_id"], config["user_id"])
        try:
            items = client.items([item_id])
        except JellyfinError as err:
            log.info("Progress: reading Jellyfin's item %s back: %s", item_id, err)
            return
        if not items:
            return
        data = items[0].get("UserData") or {}
        jf_played = bool(data.get("Played"))
        jf_place = int(data.get("PlaybackPositionTicks") or 0) / 10_000_000
        jf_last = parse_time(data.get("LastPlayedDate"))
        if jf_last is not None and jf_last > saved_at + APP_SESSION_WINDOW:
            return  # played since, elsewhere: Jellyfin's own clients are handled when Jellyfin tells of them
        if jf_played == finished and (finished or abs(jf_place - place) <= PLACE_OK):
            return
        echo = self.echoes.get(item_id)
        if echo and time.monotonic() - echo[2] < ECHO_SECONDS and echo[1] == jf_played \
                and abs(echo[0] / 10_000_000 - jf_place) <= PLACE_OK:
            return  # the coordinator's own write, which differs only because it was newer
        runtime = items[0].get("RunTimeTicks")
        state = "played" + (", no place" if not jf_place else "") if jf_played else f"place {clock_text(jf_place)}"
        held_text = "watched" if finished else f"place {clock_text(place)}, not watched"
        why = " Jellyfin doesn't know its run time, so it counts any stopped play as played." if not runtime else ""
        label = f"archive post {job['key']}" if job["kind"] == "jrwi" else job["key"]
        self.store.note_write("jellyfin_state", item_id,
                              f"Jellyfin changed it during an app's session ({label}): {state}; the coordinator "
                              f"holds {held_text}.{why}", mode, None, place=place, watched=finished,
                              jf_place=jf_place, jf_played=jf_played)
        self.want("jellyfin", item_id, {"position": place, "duration": duration, "finished": finished,
                                        "updated_at": iso(self.clock()), "force": True})

    def item_duration(self, item_id: str) -> float | None:
        config = self.connections.jellyfin()
        if not config:
            return None
        try:
            items = Jellyfin(config["url"], config["token"], config["device_id"], config["user_id"]).items([item_id])
        except JellyfinError:
            return None
        ticks = (items[0].get("RunTimeTicks") if items else None) or 0
        return ticks / 10_000_000 if ticks else None

    # -- writing ---------------------------------------------------------------------------

    def write(self, target: str, key: str) -> None:
        with self.pending_lock:
            job = self.pending.pop((target, key), None)
        if job is None:
            return
        mode = self.mode()
        if mode == "off":
            return
        if target != "archiver" and not job.get("force"):
            last = self.last_written.get((target, key))
            position = job["position"]
            if last and last[1] == job["finished"] and abs(last[0] - position) < MIN_MOVE \
                    and time.monotonic() - last[2] < MIN_GAP:
                return
        what = self.describe(target, job)
        fields = self.fields(target, job)
        if mode == "log":
            self.store.note_write(target, key, what, mode, None, **fields)
            if target != "archiver":
                self.last_written[(target, key)] = (job["position"], job["finished"], time.monotonic())
            return
        try:
            if target == "tubearchivist":
                self.write_ta(key, job)
            elif target == "jellyfin":
                self.write_jellyfin(key, job)
            else:
                self.write_archiver(int(key), job)
            self.store.note_write(target, key, what, mode, "ok", **fields)
            if target != "archiver":
                self.last_written[(target, key)] = (job["position"], job["finished"], time.monotonic())
        except Exception as err:  # noqa: BLE001 - one failed write doesn't stop the others
            self.store.note_write(target, key, what, mode, f"failed: {err}", **fields)
            log.info("Progress: writing to %s failed: %s", target, err)

    @staticmethod
    def fields(target: str, job: dict) -> dict:
        """The write in numbers, for the comparison: the place saved, the place sent, the mark."""
        if target == "archiver":
            body = job["body"]
            return {"place": body["position"], "sent": body["position"],
                    "watched": body.get("finished")}  # None: left to the archive
        if job["finished"]:
            return {"place": job["position"], "sent": None, "watched": True}
        sent = ta_hold(job["position"], job["duration"]) if target == "tubearchivist" else job["position"]
        return {"place": job["position"], "sent": sent, "watched": False}

    @staticmethod
    def describe(target: str, job: dict) -> str:
        if target == "archiver":
            body = job["body"]
            text = f"place {clock_text(body['position'])}"
            if "finished" in body:
                text += ", not watched"
            return text
        back = "put back after Jellyfin's change: " if job.get("force") else ""
        if job["finished"]:
            return back + "watched"
        text = back + f"place {clock_text(job['position'])}"
        if target == "tubearchivist":
            held = ta_hold(job["position"], job["duration"])
            if held < job["position"]:
                text += f" (held at {clock_text(held)}, short of TubeArchivist's own rule)"
        return text + ", not watched"

    def write_ta(self, youtube_id: str, job: dict) -> None:
        if self.ta is None or not self.ta.has_token():
            raise RuntimeError("no TubeArchivist token")
        last = self.last_written.get(("tubearchivist", youtube_id))
        if job["finished"]:
            self.ta.set_watched(youtube_id, True)
            self.after_ta_write(youtube_id)
            return
        place = ta_hold(job["position"], job["duration"])
        if last is None or last[1]:
            # Taking the mark off (a rewatch), or not knowing: TubeArchivist keeps a watched
            # video's mark whatever place it's sent. This drops its place too.
            self.ta.set_watched(youtube_id, False)
        elif place <= TA_KEEPS_FROM:
            # TubeArchivist doesn't keep a place this near the start, and holds on to the one before,
            # so the video would stay where it was on its own Continue watching (0.32.0).
            self.ta.clear_progress(youtube_id)
        if place > TA_KEEPS_FROM:
            self.ta.set_progress(youtube_id, place)
        self.after_ta_write(youtube_id)

    def write_jellyfin(self, item_id: str, job: dict) -> None:
        config = self.connections.jellyfin()
        if not config:
            raise RuntimeError("not signed in to Jellyfin")
        client = Jellyfin(config["url"], config["token"], config["device_id"], config["user_id"])
        when = job.get("updated_at") or iso(self.clock())
        ticks = 0 if job["finished"] else int(round(job["position"] * 10_000_000))
        self.echoes[item_id] = (ticks, bool(job["finished"]), time.monotonic())
        client.set_user_data(item_id, job["position"], bool(job["finished"]), when)

    def write_archiver(self, post_id: int, job: dict) -> None:
        client = self.archiver()
        if client is None:
            raise RuntimeError("the archiver isn't set up")
        client.save_progress(post_id, job["body"])

    # -- the thread ------------------------------------------------------------------------

    def run(self) -> None:
        while not self.stopping.is_set():
            now = time.monotonic()
            if now >= self.next_archiver:
                self.next_archiver = now + ARCHIVER_EVERY
                try:
                    self.read_archiver(self.archiver_features())
                except ArchiverError as err:
                    if self.state["archiver"]["error"] != str(err):
                        log.info("Progress: reading the archiver's saves: %s", err)
                    self.state["archiver"]["error"] = str(err)
                except Exception:  # noqa: BLE001
                    log.exception("Progress: reading the archiver's saves went wrong")
            try:
                self.release_held()
            except Exception:  # noqa: BLE001
                log.exception("Progress: Jellyfin's change went wrong")
            try:
                for item_id, job in self.due_readbacks():
                    self.read_back(item_id, job)
            except Exception:  # noqa: BLE001
                log.exception("Progress: reading Jellyfin back went wrong")
            wake = self.next_archiver
            for soon in (self.next_held(), self.next_readback()):
                if soon is not None:
                    wake = min(wake, soon)
            try:
                kind, a, b = self.work.get(timeout=max(0.1, wake - time.monotonic()))
            except queue.Empty:
                continue
            try:
                if kind == "write":
                    self.write(a, b)
                elif kind == "user_data":
                    self.jellyfin_told(a)
            except Exception:  # noqa: BLE001
                log.exception("Progress: a change went wrong")

    def drain(self, readbacks: bool = False) -> None:
        """For tests: do what's queued now, and Jellyfin's held word; read-backs when due, or all."""
        self.release_held(everything=True)
        for item_id, job in self.due_readbacks(everything=readbacks):
            self.read_back(item_id, job)
        while True:
            try:
                kind, a, b = self.work.get_nowait()
            except queue.Empty:
                return
            if kind == "write":
                self.write(a, b)
            elif kind == "user_data":
                self.jellyfin_told(a)
