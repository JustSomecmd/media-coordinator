"""The coordinator's TubeArchivist side: keeps a feed per subscribed channel, hands each to the
feed reader when it's due, and queues new uploads in TubeArchivist.

The feed reader (ROLE=feeds, reader.py) asks for the next due feed and reports what it found;
it never talks to TubeArchivist. One thread here does all of TubeArchivist's work, one step at a
time, so TubeArchivist is never asked two things at once. A feed reader's report only records the
new videos and wakes that thread; the web app only reads the records and leaves requests for it.

A video's way through (its status):
  new        just found in a feed
  queued     handed to TubeArchivist; its task is looking the video up
  in_queue   in TubeArchivist's download queue (at the front, with autostart)
  downloaded in TubeArchivist's library, after being queued here
  already    in TubeArchivist's library before it was seen here
  ignored    TubeArchivist has it as ignored, so it's left alone
  retry      TubeArchivist didn't add it (a premiere or a live stream not ended yet, or not
             available yet); tried again later
  waiting    TubeArchivist couldn't be reached; tried again soon
  failed     still not added after GIVE_UP_HOURS
  removed    left TubeArchivist's queue without reaching its library
  old        published more than MAX_AGE_DAYS ago, left alone
  baseline   was in the feed when watching it began, left alone
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from datetime import datetime, timezone

from . import youtube
from .config import Config
from .db import DB
from .events import Events, iso
from .feed_pace import FeedPace
from .ta import NO_TOKEN, TAError, TAUnreachable, TubeArchivist

log = logging.getLogger("media_coordinator")

TYPES = ("videos", "shorts", "streams")
SIZE_KEYS = {
    "videos": ("channel_size", "subscriptions_channel_size"),
    "shorts": ("shorts_channel_size", "subscriptions_shorts_channel_size"),
    "streams": ("live_channel_size", "subscriptions_live_channel_size"),
}

VERIFY_FIRST = 45            # seconds after queueing before asking how TubeArchivist's task went
VERIFY_AGAIN = 30
TASK_PATIENCE = 30 * 60      # a task still running after this is looked past
RETRY_STEPS = (5 * 60, 15 * 60, 30 * 60, 60 * 60, 2 * 3600, 3 * 3600)
QUEUE_CHECK_FAST = 120
QUEUE_FAST_FOR = 2 * 3600
QUEUE_CHECK_SLOW = 15 * 60
QUEUE_WATCH_FOR = 3 * 86400
TA_DOWN_WAIT = 120
TASK_CHECK_EVERY = 60        # seconds between reads of TubeArchivist's task results (bot-detection stops)
TASK_IDS_KEPT = 200
# TubeArchivist's task names, as Winchivist words them (its Background.kt)
TASK_LABELS = {"download_pending": "The download queue", "update_subscribed": "The subscription rescan",
               "extract_download": "Adding to the download queue", "check_reindex": "The reindex",
               "subscribe_to": "Adding a subscription"}
FEED_LEASE = 120             # a feed handed to the reader is booked this long
READER_QUIET = 120           # seconds without a word from the feed reader before the page says so

STATUS_LABELS = {
    "new": "Found",
    "queued": "Sent to TubeArchivist",
    "in_queue": "In TubeArchivist's queue",
    "downloaded": "Downloaded",
    "already": "Already in TubeArchivist",
    "ignored": "Ignored in TubeArchivist",
    "retry": "Not added yet",
    "waiting": "Waiting for TubeArchivist",
    "failed": "Gave up",
    "removed": "Left the queue",
    "old": "Too old, left alone",
    "baseline": "In the feed before watching began",
}


def wanted_types(app_config: dict | None, overwrites: dict | None, follow: bool) -> list[str]:
    """The kinds of upload TubeArchivist's subscription scan takes for a channel.

    The same rule as TubeArchivist's VideoQueryBuilder: a channel's own size of 0 turns a kind
    off, any other size of its own turns it on, and otherwise the global size decides (0 off).
    """
    if not follow:
        return list(TYPES)
    subscriptions = (app_config or {}).get("subscriptions") or {}
    overwrites = overwrites or {}
    wanted = []
    for kind in TYPES:
        config_key, overwrite_key = SIZE_KEYS[kind]
        overwrite = overwrites.get(overwrite_key)
        if overwrite == 0:
            continue
        if overwrite:
            wanted.append(kind)
            continue
        if subscriptions.get(config_key) == 0:
            continue
        wanted.append(kind)
    return wanted


def feed_kinds(wanted: list[str], tabs: list[str] | None) -> list[str]:
    """Which feeds cover those kinds: one for everything, or one per kind the channel has."""
    if set(wanted) >= set(TYPES):
        return ["all"]
    tabs = [tab for tab in tabs or [] if tab in TYPES]
    return [kind for kind in wanted if not tabs or kind in tabs]


def parse_time(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_utc(text: str | None) -> float | None:
    """Like parse_time, but a time without an offset is UTC (Celery writes date_done either way)."""
    if not text:
        return None
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()


class Watcher:
    def __init__(self, cfg: Config, db: DB, ta: TubeArchivist | None = None, clock=time.time,
                 events: Events | None = None):
        self.cfg = cfg
        self.db = db
        self.ta = ta or TubeArchivist(cfg.ta_url, cfg.ta_token)
        self.clock = clock
        self.events = events or Events(db, clock)
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.sync_requested = True
        self.next_sync = 0.0
        self.last_loop = 0.0
        self.last_sync: float | None = None
        self.last_sync_error: str | None = None
        self.ta_state: dict = {"ok": None, "version": None, "error": None, "checked": None}
        self.ta_autostart: bool | None = None
        self.ta_down_until = 0.0
        # The feed reader: the feed it's reading now, and when it last asked.
        self.reading: dict | None = None
        self.reader_seen: float | None = None
        self.feeds_changed = threading.Condition()
        self.claim_lock = threading.Lock()
        self.pace = FeedPace(db, self.now)
        self.stopped_at: float | None = float(db.get_meta("feeds_stopped") or 0) or None    # by the stop button
        self.next_task_check = 0.0
        # For the bar at the top of the page: what's being done now, and how the last feed read went.
        # `version` goes up whenever either changes; `revision` when something the page lists changes.
        self.activity: dict = {"what": "start"}
        self.last_read: dict | None = None
        self.version = 0
        self.revision = 0
        self.changed = threading.Condition()

    # -- helpers ---------------------------------------------------------------------------

    def now(self) -> float:
        return self.clock()

    def say(self, level: str, text: str) -> None:
        getattr(log, "warning" if level == "warning" else level, log.info)(text)
        if level != "debug":
            self.db.log(level, text)
            self.notify(revised=True)

    def notify(self, revised: bool = False) -> None:
        with self.changed:
            self.version += 1
            if revised:
                self.revision += 1
            self.changed.notify_all()

    def set_activity(self, what: str, **details) -> None:
        activity = {"what": what, **details}
        if activity == {key: value for key, value in self.activity.items() if key != "since"}:
            return
        activity["since"] = self.now()
        self.activity = activity
        self.notify()

    def wait_for_change(self, seen: int, timeout: float) -> int:
        """Block until `version` differs from `seen` (or `timeout` seconds pass); return it."""
        with self.changed:
            self.changed.wait_for(lambda: self.version != seen or self.stopping.is_set(), timeout)
            return self.version

    def autostart(self) -> bool:
        if self.cfg.autostart == "ta":
            return bool(self.ta_autostart)
        return self.cfg.autostart == "true"

    def channel_name(self, channel_id: str | None) -> str:
        row = self.db.one("SELECT name FROM channels WHERE channel_id=?", (channel_id,))
        return (row["name"] if row else None) or channel_id or "a channel"

    def set_video(self, video_id: str, **fields) -> None:
        fields["updated"] = self.now()
        names = ", ".join(f"{key}=?" for key in fields)
        self.db.execute(f"UPDATE videos SET {names} WHERE video_id=?", (*fields.values(), video_id))
        self.notify(revised=True)

    def video_row(self, video_id: str):
        return self.db.one("SELECT * FROM videos WHERE video_id=?", (video_id,))

    def _ta_down(self, err: Exception) -> None:
        now = self.now()
        self.ta_down_until = now + 60
        if self.ta_state.get("ok") is not False:
            self.say("error", str(err))
        self.ta_state.update(ok=False, error=str(err), checked=now)

    # -- the loop --------------------------------------------------------------------------

    def run(self) -> None:
        self.say("info", f"Started: feeds every {self.cfg.poll_minutes:g} min, "
                         f"channels from TubeArchivist every {self.cfg.sync_minutes:g} min")
        self.respread_overdue()
        while not self.stopping.is_set():
            self.last_loop = self.now()
            busy = False
            try:
                busy = self.step()
            except Exception:  # the thread must not die; the next step may well work
                log.exception("unexpected error")
                self.db.log("error", "Unexpected error, see the container's log")
                self.stopping.wait(10)
            if not busy:
                self.wake.wait(self.seconds_until_next())
                self.wake.clear()
        self.say("info", "Stopped")

    def stop(self) -> None:
        self.stopping.set()
        self.wake.set()
        self.notify()
        self.feeds_wake()
        self.events.wake()  # the apps' streams end too

    def feeds_wake(self) -> None:
        with self.feeds_changed:
            self.feeds_changed.notify_all()

    def step(self) -> bool:
        """Do the next thing that's due; False when nothing was."""
        now = self.now()
        if not self.ta.has_token():
            # Nothing to do until a token is added in Settings, which wakes the loop.
            self.ta_state.update(ok=None, error=NO_TOKEN, version=None)
            self.set_activity("no_token")
            return False
        if self.sync_requested or now >= self.next_sync:
            self.set_activity("sync")
            self.sync_channels()
            return True
        if now >= self.next_task_check:
            self.next_task_check = now + TASK_CHECK_EVERY
            self.check_tasks()
        if self.check_due_videos():
            return True
        self.set_activity("idle")
        return False

    def seconds_until_next(self) -> float:
        if not self.ta.has_token():
            return 30.0
        now = self.now()
        times = [self.next_sync, self.next_task_check]
        row = self.db.one("SELECT MIN(next_check) AS t FROM videos WHERE next_check IS NOT NULL")
        if row and row["t"] is not None:
            times.append(max(row["t"], self.ta_down_until))
        return max(0.2, min(30.0, min(times) - now))

    def respread_overdue(self) -> None:
        """After a restart, spread feeds that came due meanwhile, rather than reading them all at once."""
        now = self.now()
        rows = self.db.all("SELECT channel_id, kind FROM feeds WHERE next_poll < ?", (now,))
        span = min(self.cfg.poll_seconds, max(30.0, len(rows) * self.cfg.request_gap * 2))
        for row in rows:
            self.db.execute("UPDATE feeds SET next_poll=? WHERE channel_id=? AND kind=?",
                            (now + random.uniform(0, span), row["channel_id"], row["kind"]))

    # -- TubeArchivist's task results: bot-detection stops ----------------------------------

    def check_tasks(self) -> None:
        """As Winchivist does (its Background.kt): a failed task whose result or traceback mentions
        YouTube's bot detection is a stop. Each task once; those from before the first check ignored."""
        try:
            results = self.ta.task_results()
        except TAError as err:
            log.debug("Couldn't read TubeArchivist's task results: %s", err)
            return
        since = self.db.get_meta("tasks_since")
        if since is None:
            since = str(self.now())
            self.db.set_meta("tasks_since", since)
        seen = json.loads(self.db.get_meta("tasks_seen", "[]") or "[]")
        stops = []
        for item in results:
            task_id = str(item.get("task_id") or "")
            if not task_id or task_id in seen:
                continue
            text = f"{item.get('result') or ''} {item.get('traceback') or ''}".lower()
            if "bot detection" not in text and "not a bot" not in text:
                continue
            seen.append(task_id)
            done = parse_utc(str(item.get("date_done") or ""))
            if done is not None and done < float(since):
                continue
            stops.append((done or self.now(), item))
        self.db.set_meta("tasks_seen", json.dumps(seen[-TASK_IDS_KEPT:]))
        for done, item in sorted(stops, key=lambda pair: pair[0]):
            name = str(item.get("name") or "")
            label = TASK_LABELS.get(name, "A background task")
            message = " ".join(str(item.get("result") or "").split())[:300]
            self.say("warning", f"YouTube's bot detection stopped a TubeArchivist task: {label} ({name})")
            self.events.add("ta_blocked", {"task_id": str(item.get("task_id")), "name": name, "label": label,
                                           "date_done": iso(done), "message": message})

    # -- requests from the web app ---------------------------------------------------------

    def request_check(self) -> int:
        now = self.now()
        cursor = self.db.execute("UPDATE feeds SET next_poll=?", (now,))
        self.say("info", "Reading every feed now, as asked")
        self.wake.set()
        self.feeds_wake()
        return cursor.rowcount

    def stop_reading(self) -> None:
        """(0.35.0) The stop button: the feed reader gets nothing to ask YouTube, no feed, channel's page or
        video, until it's started again, also after a restart."""
        if not self.stopped_at:
            self.stopped_at = self.now()
            self.db.set_meta("feeds_stopped", str(self.stopped_at))
            self.say("info", "Feed reads stopped, as asked: the feed reader asks YouTube nothing until they're started again")

    def start_reading(self) -> None:
        if self.stopped_at:
            self.stopped_at = None
            self.db.set_meta("feeds_stopped", None)
            self.leave_feeds(0)                 # spread out, not every feed at once
            self.say("info", "Feed reads started again, as asked")

    def request_sync(self) -> None:
        self.sync_requested = True
        self.wake.set()

    def token_changed(self) -> None:
        """A new token was saved in Settings: start over with TubeArchivist at once."""
        self.ta_state.update(ok=None, error=None, version=None, checked=None)
        self.last_sync_error = None
        self.ta_down_until = 0.0
        self.say("info", "New TubeArchivist token saved in Settings")
        self.request_sync()

    def retry_video(self, video_id: str) -> bool:
        row = self.video_row(video_id)
        if not row or row["status"] not in ("retry", "failed", "waiting", "removed", "old"):
            return False
        now = self.now()
        self.set_video(video_id, status="retry", window_start=now, next_check=now, message=None)
        self.say("info", f"Trying again, as asked: {row['title']}")
        self.wake.set()
        return True

    # -- channels --------------------------------------------------------------------------

    def sync_channels(self) -> None:
        self.sync_requested = False
        now = self.now()
        try:
            ping = self.ta.ping()
            app_config = self.ta.app_config()
            channels = self.ta.subscribed_channels()
        except TAError as err:
            if self.last_sync_error != str(err):
                self.say("error", f"Couldn't read the channels from TubeArchivist: {err}")
            self.last_sync_error = str(err)
            self.ta_state.update(ok=False, error=str(err), checked=now)
            if isinstance(err, TAUnreachable):
                self.ta_down_until = now + 60
            self.next_sync = now + min(60 if isinstance(err, TAUnreachable) else 300, self.cfg.sync_seconds)
            return

        if self.ta_state.get("ok") is False:
            self.say("info", "TubeArchivist answers again")
        self.ta_state.update(ok=True, version=ping.get("version"), error=None, checked=now)
        self.ta_down_until = 0.0
        self.ta_autostart = bool((app_config.get("subscriptions") or {}).get("auto_start"))

        added, removed, changed_feeds = [], [], 0
        added_ids, removed_ids = [], []
        first_sync = self.db.one("SELECT COUNT(*) AS n FROM channels WHERE subscribed=1")["n"] == 0
        listed = set()
        conn = self.db.connect()
        conn.execute("BEGIN")
        try:
            for channel in channels:
                channel_id = channel.get("channel_id") or ""
                if not youtube.CHANNEL_ID.fullmatch(channel_id):
                    continue
                listed.add(channel_id)
                name = channel.get("channel_name") or channel_id
                active = channel.get("channel_active", True) is not False
                wanted = wanted_types(app_config, channel.get("channel_overwrites"), self.cfg.follow_ta_types)
                tabs = [tab for tab in channel.get("channel_tabs") or [] if tab in TYPES]
                kinds = feed_kinds(wanted, tabs) if active else []
                known = self.db.one("SELECT subscribed FROM channels WHERE channel_id=?", (channel_id,))
                if known is None:
                    self.db.execute(
                        "INSERT INTO channels(channel_id, name, subscribed, active, wanted, tabs, first_seen, updated) "
                        "VALUES(?, ?, 1, ?, ?, ?, ?, ?)",
                        (channel_id, name, int(active), json.dumps(wanted), json.dumps(tabs), now, now))
                    added.append(name)
                    added_ids.append((channel_id, name))
                else:
                    if not known["subscribed"]:
                        added.append(name)
                        added_ids.append((channel_id, name))
                    self.db.execute(
                        "UPDATE channels SET name=?, subscribed=1, active=?, wanted=?, tabs=?, updated=? "
                        "WHERE channel_id=?",
                        (name, int(active), json.dumps(wanted), json.dumps(tabs), now, channel_id))
                have = {row["kind"] for row in self.db.all("SELECT kind FROM feeds WHERE channel_id=?", (channel_id,))}
                for kind in have - set(kinds):
                    self.db.execute("DELETE FROM feeds WHERE channel_id=? AND kind=?", (channel_id, kind))
                    changed_feeds += 1
                for kind in set(kinds) - have:
                    self.db.execute("INSERT INTO feeds(channel_id, kind, next_poll) VALUES(?, ?, ?)",
                                    (channel_id, kind, now + random.uniform(0, self.cfg.poll_seconds)))
                    changed_feeds += 1
            for row in self.db.all("SELECT channel_id, name FROM channels WHERE subscribed=1"):
                if row["channel_id"] not in listed:
                    self.db.execute("UPDATE channels SET subscribed=0, updated=? WHERE channel_id=?",
                                    (now, row["channel_id"]))
                    self.db.execute("DELETE FROM feeds WHERE channel_id=?", (row["channel_id"],))
                    removed.append(row["name"] or row["channel_id"])
                    removed_ids.append((row["channel_id"], row["name"] or row["channel_id"]))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        self.last_sync = now
        self.last_sync_error = None
        self.next_sync = now + self.cfg.sync_seconds
        if not first_sync:  # the first read lists every channel there is: nothing to tell the apps
            for channel_id, name in added_ids:
                self.events.add("channel_subscribed", {"channel_id": channel_id, "channel": name})
            for channel_id, name in removed_ids:
                self.events.add("channel_unsubscribed", {"channel_id": channel_id, "channel": name})
        if added:
            self.say("info", "Now watching " + _names(added))
        if removed:
            self.say("info", "No longer subscribed in TubeArchivist, so no longer watched: " + _names(removed))
        if added or removed or changed_feeds:
            self.feeds_wake()
            feeds = self.db.one("SELECT COUNT(*) AS n FROM feeds")["n"]
            watched = self.db.one("SELECT COUNT(*) AS n FROM channels WHERE subscribed=1")["n"]
            self.say("info", f"Watching {watched} channel{'' if watched == 1 else 's'} "
                             f"through {feeds} feed{'' if feeds == 1 else 's'}")

    # -- feeds -----------------------------------------------------------------------------

    def feed_seconds(self) -> float:
        """The time between two reads of a feed: longer for some hours after YouTube turned them away."""
        return self.cfg.poll_seconds * self.pace.factor()

    def leave_feeds(self, seconds: float) -> None:
        """No feed is read for so long, and after that they come round spread out as usual."""
        start, span = self.now() + seconds, self.feed_seconds()
        for row in self.db.all("SELECT channel_id, kind FROM feeds WHERE next_poll < ?", (start,)):
            self.db.execute("UPDATE feeds SET next_poll=? WHERE channel_id=? AND kind=?",
                            (start + random.uniform(0, span), row["channel_id"], row["kind"]))
        self.feeds_wake()

    def error_delay(self, errors: int) -> float:
        if errors < 6:
            return self.feed_seconds()
        return min(self.cfg.poll_seconds * 2 ** (errors - 5), max(3600.0, self.cfg.poll_seconds))

    # -- the feed reader's two calls (contract: GET /api/feeds/next, POST /api/feeds/read) ---------

    def claim_feed(self) -> dict | None:
        """The next due feed for the reader, booked for FEED_LEASE seconds; None when none is due."""
        now = self.now()
        self.reader_seen = now
        if not self.ta.has_token() or self.stopped_at:  # nothing could be done with what it finds
            return None
        with self.claim_lock:
            feed = self.db.one(
                "SELECT f.*, c.name FROM feeds f JOIN channels c USING(channel_id) "
                "WHERE f.next_poll <= ? ORDER BY f.next_poll LIMIT 1", (now,))
            if feed is None:
                return None
            self.db.execute("UPDATE feeds SET next_poll=? WHERE channel_id=? AND kind=?",
                            (now + FEED_LEASE, feed["channel_id"], feed["kind"]))
        self.reading = {"channel": feed["name"] or feed["channel_id"], "channel_id": feed["channel_id"],
                        "kind": feed["kind"], "since": now}
        self.notify()
        return {"channel_id": feed["channel_id"], "kind": feed["kind"], "etag": feed["etag"],
                "last_modified": feed["last_modified"]}

    def failed_feeds_again(self) -> None:
        """(0.33.0) The feed reader has a new address: no more waiting for feeds that failed or were left
        alone. (0.34.0) Spread out: all at once is a poor way to start on it."""
        self.pace.new_address()
        now, span = self.now(), self.feed_seconds()
        for row in self.db.all("SELECT channel_id, kind FROM feeds WHERE errors > 0 OR next_poll > ?", (now + span,)):
            self.db.execute("UPDATE feeds SET next_poll=? WHERE channel_id=? AND kind=?",
                            (now + random.uniform(0, span), row["channel_id"], row["kind"]))
        self.feeds_wake()

    def wait_for_feed(self, wait: float) -> dict | None:
        """claim_feed(), waiting up to `wait` seconds for a feed to come due."""
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            feed = self.claim_feed()
            if feed is not None or self.stopping.is_set():
                return feed
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            row = self.db.one("SELECT MIN(next_poll) AS t FROM feeds")
            until_due = (row["t"] - self.now()) if row and row["t"] is not None else left
            if self.stopped_at or not self.ta.has_token():
                until_due = left
            with self.feeds_changed:
                self.feeds_changed.wait(max(0.05, min(left, until_due, 5.0)))

    def report_read(self, report: dict) -> int:
        """What the reader found in a feed. Returns how many new uploads it held."""
        channel_id, kind = report.get("channel_id"), report.get("kind")
        self.reader_seen = self.now()
        feed = self.db.one("SELECT f.*, c.name FROM feeds f JOIN channels c USING(channel_id) "
                           "WHERE f.channel_id=? AND f.kind=?", (channel_id, kind))
        if self.reading and (self.reading["channel_id"], self.reading["kind"]) == (channel_id, kind):
            self.reading = None
        if feed is None:  # unsubscribed meanwhile
            self.notify()
            return 0
        name = feed["name"] or channel_id
        label = youtube.KIND_LABELS[kind]
        now = self.now()
        status = report.get("status")
        if status == "error":
            error = str(report.get("error") or "the feed couldn't be read")[:500]
            errors = feed["errors"] + 1
            self.db.execute(
                "UPDATE feeds SET last_poll=?, last_error=?, errors=?, next_poll=? WHERE channel_id=? AND kind=?",
                (now, error, errors, now + self.error_delay(errors), channel_id, kind))
            if errors in (3, 12, 48):
                self.say("warning", f"{name}'s feed ({label}) has failed {errors} times in a row: {error}")
            if report.get("refused"):
                channels = self.db.one("SELECT COUNT(DISTINCT channel_id) AS n FROM feeds")["n"]
                hold = self.pace.turned_away(channel_id, channels)
                if hold is not None:
                    self.leave_feeds(hold)
                    self.say("warning", f"YouTube turns the feeds away ({error}): none are read for {_duration(hold)}, or "
                                        "until there's a new VPN server, and then for some hours every "
                                        f"{self.feed_seconds() / 60:g} min instead of {self.cfg.poll_minutes:g}")
            self.read_done(feed, error=error)
            return 0
        self.pace.worked()

        entries = []
        if status == "ok":
            for item in report.get("entries") or []:
                video_id = str((item or {}).get("video_id") or "")
                if youtube.VIDEO_ID.fullmatch(video_id):
                    entries.append(youtube.Entry(video_id, channel_id, str(item.get("title") or video_id)[:500],
                                                 str(item.get("published") or "")[:40] or None))
        if feed["errors"] >= 3:
            self.say("info", f"{name}'s feed ({label}) works again")
        etag = report.get("etag") if status == "ok" else feed["etag"]
        modified = report.get("last_modified") if status == "ok" else feed["last_modified"]
        self.db.execute(
            "UPDATE feeds SET last_poll=?, last_ok=?, last_error=NULL, errors=0, etag=?, last_modified=?, "
            "next_poll=? WHERE channel_id=? AND kind=?",
            (now, now, etag, modified, now + self.feed_seconds() * random.uniform(0.9, 1.1),
             channel_id, kind))
        if status != "ok":
            self.read_done(feed, unchanged=True)
            return 0
        first = not feed["baseline"]
        found = self.take_entries(feed, entries)
        self.read_done(feed, new=found, first=first)
        return found

    def read_done(self, feed, **result) -> None:
        self.last_read = {"channel": feed["name"] or feed["channel_id"], "channel_id": feed["channel_id"],
                          "kind": feed["kind"], "at": self.now(), **result}
        self.notify()

    def take_entries(self, feed, entries: list[youtube.Entry]) -> int:
        """Note the feed's videos; queue the new ones. Returns how many new ones were found."""
        channel_id, kind = feed["channel_id"], feed["kind"]
        name = feed["name"] or channel_id
        now = self.now()
        if not feed["baseline"]:
            for entry in entries:
                self.db.execute(
                    "INSERT OR IGNORE INTO videos(video_id, channel_id, kind, title, published, first_seen, "
                    "window_start, status, updated) VALUES(?, ?, ?, ?, ?, ?, ?, 'baseline', ?)",
                    (entry.video_id, channel_id, kind, entry.title, entry.published, now, now, now))
            self.db.execute("UPDATE feeds SET baseline=1 WHERE channel_id=? AND kind=?", (channel_id, kind))
            self.say("debug", f"Watching {name} ({youtube.KIND_LABELS[kind]}): "
                              f"{len(entries)} videos already in the feed left alone")
            return 0

        ids = [entry.video_id for entry in entries]
        if not ids:
            return 0
        found = 0
        marks = ",".join("?" * len(ids))
        known = {row["video_id"] for row in self.db.all(f"SELECT video_id FROM videos WHERE video_id IN ({marks})", ids)}
        cutoff = now - self.cfg.max_age_days * 86400
        for entry in reversed(entries):  # oldest first
            if entry.video_id in known:
                continue
            known.add(entry.video_id)
            published = parse_time(entry.published)
            old = published is not None and published < cutoff
            self.db.execute(
                "INSERT OR IGNORE INTO videos(video_id, channel_id, kind, title, published, first_seen, "
                "window_start, status, updated) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (entry.video_id, channel_id, kind, entry.title, entry.published, now, now,
                 "old" if old else "new", now))
            if old:
                self.say("info", f"Left alone, published over {self.cfg.max_age_days:g} days ago: "
                                 f"{entry.title} ({name})")
                continue
            self.db.execute("UPDATE channels SET last_new=? WHERE channel_id=?", (now, channel_id))
            # Handed to TubeArchivist by the watcher's own thread, which does all of TubeArchivist's work.
            self.db.execute("UPDATE videos SET next_check=? WHERE video_id=?", (now, entry.video_id))
            self.say("info", f"New from {name}: {entry.title}")
            self.video_event("video_found", entry.video_id)
            found += 1
        if found:
            self.wake.set()
        return found

    def video_event(self, type_: str, video_id: str, **extra) -> None:
        row = self.video_row(video_id)
        if row is None:
            return
        self.events.add(type_, {
            "youtube_id": video_id, "title": row["title"], "channel_id": row["channel_id"],
            "channel": self.channel_name(row["channel_id"]), "kind": row["kind"],
            "published": iso(parse_time(row["published"])), "found_at": iso(row["first_seen"]), **extra})

    # -- videos ----------------------------------------------------------------------------

    def check_due_videos(self, limit: int = 20) -> bool:
        now = self.now()
        if now < self.ta_down_until:
            return False
        rows = self.db.all("SELECT video_id FROM videos WHERE next_check IS NOT NULL AND next_check <= ? "
                           "ORDER BY next_check LIMIT ?", (now, limit))
        for row in rows:
            if self.now() < self.ta_down_until:
                break
            try:
                self.handle_video(row["video_id"])
            except Exception:  # one odd video mustn't hold up the rest, or come round every second
                log.exception("unexpected error with video %s", row["video_id"])
                self.set_video(row["video_id"], next_check=self.now() + 600,
                               message="Unexpected error, see the container's log")
        return bool(rows)

    def handle_video(self, video_id: str) -> None:
        row = self.video_row(video_id)
        if not row:
            return
        now = self.now()
        status = row["status"]
        keep = status if status in ("queued", "in_queue") else "waiting"
        if now < self.ta_down_until:
            self.set_video(video_id, status=keep, next_check=self.ta_down_until + TA_DOWN_WAIT,
                           message=self.ta_state.get("error"))
            return
        self.set_activity("video", action={"queued": "verify", "in_queue": "queue"}.get(status, "send"),
                          video_id=video_id, title=row["title"] or video_id,
                          channel=self.channel_name(row["channel_id"]), channel_id=row["channel_id"])
        try:
            if status == "queued":
                self._verify_queued(row)
            elif status == "in_queue":
                self._watch_queue(row)
            else:
                self._queue(row)
        except TAUnreachable as err:
            self._ta_down(err)
            self.set_video(video_id, status=keep, message=str(err), next_check=now + TA_DOWN_WAIT)
        except TAError as err:
            self.say("error", f"{row['title']}: {err}")
            self.set_video(video_id, status=keep, message=str(err), next_check=now + 600)

    def _queue(self, row) -> None:
        video_id = row["video_id"]
        now = self.now()
        if self.ta.video(video_id):
            self._downloaded(row)
            return
        item = self.ta.queue_item(video_id)
        if item:
            self._in_queue(row, item)
            return
        if row["status"] == "retry" and now - row["window_start"] > self.cfg.give_up_hours * 3600:
            self._give_up(row, row["message"])
            return
        autostart = self.autostart()
        task_id = self.ta.add_to_queue(youtube.video_ref(video_id, row["kind"]), autostart)
        self.set_video(video_id, status="queued", queued_at=now, task_id=task_id,
                       attempts=row["attempts"] + 1, next_check=now + VERIFY_FIRST,
                       message="Download starts as soon as TubeArchivist has it" if autostart else None)

    def _verify_queued(self, row) -> None:
        video_id = row["video_id"]
        now = self.now()
        since = now - (row["queued_at"] or now)
        task = None
        if row["task_id"]:
            try:
                task = self.ta.task(row["task_id"])
            except TAUnreachable:
                raise
            except TAError:
                task = None
        state = (task or {}).get("status")
        if state in ("PENDING", "STARTED", "RETRY") and since < TASK_PATIENCE:
            self.set_video(video_id, next_check=now + VERIFY_AGAIN,
                           message="TubeArchivist is looking the video up")
            return
        if self.ta.video(video_id):
            self._downloaded(row)
            return
        item = self.ta.queue_item(video_id)
        if item:
            self._in_queue(row, item)
            return
        if task is None and row["task_id"] and since < 5 * 60:
            # The task isn't listed yet, or this TubeArchivist doesn't list tasks: look again shortly.
            self.set_video(video_id, next_check=now + VERIFY_AGAIN)
            return
        if state == "FAILURE":
            detail = str((task or {}).get("result") or "").strip().splitlines()
            reason = "TubeArchivist's task failed" + (f": {detail[0][:200]}" if detail else "")
        else:
            reason = ("TubeArchivist didn't add it: a premiere or live stream that hasn't ended, "
                      "or a video that isn't available yet")
        if now - row["window_start"] > self.cfg.give_up_hours * 3600:
            self._give_up(row, reason)
            return
        step = RETRY_STEPS[min(max(row["attempts"], 1) - 1, len(RETRY_STEPS) - 1)]
        self.set_video(video_id, status="retry", message=reason, next_check=now + step)
        if row["attempts"] <= 1:
            self.say("info", f"Not added yet, trying again later: {row['title']}")

    def _watch_queue(self, row) -> None:
        video_id = row["video_id"]
        now = self.now()
        if self.ta.video(video_id):
            self._downloaded(row)
            return
        item = self.ta.queue_item(video_id)
        if item is None:
            self.set_video(video_id, status="removed", next_check=None,
                           message="No longer in TubeArchivist's queue, and not in its library")
            self.say("warning", f"Left TubeArchivist's queue without being downloaded: {row['title']}")
            return
        if item.get("status") == "ignore":
            self.set_video(video_id, status="ignored", next_check=None, message=None)
            return
        since = now - (row["queued_at"] or row["first_seen"])
        message = item.get("message") or None
        if since > QUEUE_WATCH_FOR:
            self.set_video(video_id, next_check=None,
                           message=message or "Still in TubeArchivist's queue after 3 days; no longer checked")
            return
        self.set_video(video_id, message=message,
                       next_check=now + (QUEUE_CHECK_FAST if since < QUEUE_FAST_FOR else QUEUE_CHECK_SLOW))

    def _in_queue(self, row, item: dict) -> None:
        video_id = row["video_id"]
        now = self.now()
        if item.get("status") == "ignore":
            self.set_video(video_id, status="ignored", next_check=None, message=None)
            self.say("info", f"Ignored in TubeArchivist, so left alone: {row['title']}")
            return
        message = item.get("message") or None
        if self.autostart() and not item.get("auto_start"):
            self.ta.prioritize(video_id)
            message = message or "Moved to the front of TubeArchivist's queue"
        self.set_video(video_id, status="in_queue", message=message, next_check=now + QUEUE_CHECK_FAST)

    def _downloaded(self, row) -> None:
        now = self.now()
        if row["queued_at"]:
            took = now - row["first_seen"]
            self.set_video(row["video_id"], status="downloaded", next_check=None, done_at=now, message=None)
            self.say("info", f"Downloaded, {_duration(took)} after it was found: {row['title']}")
            self.video_event("video_downloaded", row["video_id"])
        else:
            self.set_video(row["video_id"], status="already", next_check=None, done_at=now, message=None)

    def _give_up(self, row, reason: str | None) -> None:
        hours = self.cfg.give_up_hours
        self.set_video(row["video_id"], status="failed", next_check=None,
                       message=(reason or "TubeArchivist didn't add it") +
                       f". Gave up after {hours:g} hours; TubeArchivist's own scan of the channel can still find it.")
        self.say("warning", f"Gave up after {hours:g} hours: {row['title']}")
        self.video_event("video_failed", row["video_id"], message=self.video_row(row["video_id"])["message"])

    # -- for the web app -------------------------------------------------------------------

    def summary(self) -> dict:
        now = self.now()
        counts = {row["status"]: row["n"] for row in self.db.all(
            "SELECT status, COUNT(*) AS n FROM videos WHERE status != 'baseline' GROUP BY status")}
        feeds = self.db.one("SELECT COUNT(*) AS n, SUM(errors > 0) AS failing, MIN(next_poll) AS next, "
                            "SUM(baseline = 0) AS starting FROM feeds")
        channels = self.db.one("SELECT COUNT(*) AS n FROM channels WHERE subscribed=1")["n"]
        feed_count = feeds["n"] or 0
        return {
            "now": now,
            "alive": now - self.last_loop < 300,
            "no_token": not self.ta.has_token(),
            "activity": dict(self.activity),
            "last_read": dict(self.last_read) if self.last_read else None,
            "ta": dict(self.ta_state),
            "autostart": self.autostart(),
            "autostart_setting": self.cfg.autostart,
            "channels": channels,
            "feeds": feed_count,
            "feeds_failing": feeds["failing"] or 0,
            "feeds_starting": feeds["starting"] or 0,
            "next_poll": feeds["next"],
            "poll_minutes": self.feed_seconds() / 60,
            "poll_slowed": self.pace.factor() > 1,
            "feed_errors": [(row["last_error"], row["n"]) for row in self.db.all(
                "SELECT last_error, COUNT(*) AS n FROM feeds WHERE errors > 0 GROUP BY last_error ORDER BY n DESC LIMIT 3")],
            "too_many_feeds": feed_count * max(self.cfg.request_gap, 0.5) > self.cfg.poll_seconds,
            "last_sync": self.last_sync,
            "last_sync_error": self.last_sync_error,
            "next_sync": self.next_sync,
            "counts": counts,
            "reader": self.reader_state(),
        }

    def reader_state(self) -> dict:
        now = self.now()
        quiet = None if self.reader_seen is None else now - self.reader_seen
        return {"seen": self.reader_seen, "quiet": quiet,
                "ok": quiet is not None and quiet < READER_QUIET}

    def now_state(self) -> dict:
        """For the bar at the top of the page: what's being done, how the last read went, what's next."""
        now = self.now()
        activity = dict(self.activity)
        reading = dict(self.reading) if self.reading else None
        if reading and now - reading["since"] > FEED_LEASE:  # the reader went quiet mid-read
            self.reading = reading = None
        if reading and activity["what"] in ("idle", "start"):
            activity = {"what": "feed", **reading}
        last = dict(self.last_read) if self.last_read else None
        if last is None:  # nothing read since starting: the last read before that, from the records
            row = self.db.one("SELECT f.channel_id, f.kind, f.last_poll, f.last_error, c.name FROM feeds f "
                              "JOIN channels c USING(channel_id) WHERE f.last_poll IS NOT NULL "
                              "ORDER BY f.last_poll DESC LIMIT 1")
            if row:
                last = {"channel": row["name"] or row["channel_id"], "channel_id": row["channel_id"],
                        "kind": row["kind"], "at": row["last_poll"], "error": row["last_error"], "earlier": True}
        reading = (reading["channel_id"], reading["kind"]) if reading else None
        upcoming = None
        for row in self.db.all("SELECT f.channel_id, f.kind, f.next_poll, c.name FROM feeds f "
                               "JOIN channels c USING(channel_id) ORDER BY f.next_poll LIMIT 2"):
            if (row["channel_id"], row["kind"]) != reading:
                upcoming = {"channel": row["name"] or row["channel_id"], "channel_id": row["channel_id"],
                            "kind": row["kind"], "at": row["next_poll"]}
                break
        due = self.db.one("SELECT COUNT(*) AS n FROM feeds WHERE next_poll <= ? AND NOT (channel_id IS ? AND kind IS ?)",
                          (now, *(reading or (None, None))))["n"]
        return {"now": now, "alive": now - self.last_loop < 300, "activity": activity, "last": last,
                "next": upcoming, "due": due, "version": self.version, "revision": self.revision,
                "stopped_at": self.stopped_at,
                "reader": self.reader_state(),
                "feeds": self.db.one("SELECT COUNT(*) AS n FROM feeds")["n"]}


def _names(names: list[str]) -> str:
    if len(names) <= 5:
        return ", ".join(names)
    return ", ".join(names[:5]) + f" and {len(names) - 5} more"


def _duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "under a minute"
    if minutes < 120:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60} min"
