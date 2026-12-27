"""Channels whose subscriber count drops to 0 at a reindex (asked for by the user, 2026-12-19).

TubeArchivist reads a channel's subscriber count from YouTube when it reindexes the channel. Now and
then YouTube's page gives none, and TubeArchivist keeps 0 until the next reindex, which by its own
schedule can be weeks away. So the coordinator keeps each channel's last count, and when a channel
that had more than 10,000 subscribers comes back with 0, it asks TubeArchivist to reindex that
channel again, and again after each reindex that still gives 0, up to a number of tries set on the
Settings page (0 turns this off). A try whose reindex hasn't happened 6 hours later counts as done
and the next is asked.

TubeArchivist's channel list is read every 15 minutes (`GET /api/channel/`, `channel_subs` and
`channel_last_refresh`); the reindex is its own (`POST /api/refresh/` with the channel).

TubeArchivist's API can't be given a count: `POST /api/channel/<id>/` takes only `channel_subscribed`
and `channel_overwrites` (v0.6.1, `ChannelUpdateSerializer`). So since 0.18.0 the coordinator keeps
each channel's last count above 0 (`real_subs`, with when it was read), and the apps' channel list
(`GET /api/channels/sizes`) gives that, marked as kept, while TubeArchivist says 0.
"""

from __future__ import annotations

import logging
import threading
import time

from .activity import NO_ACTIVITY
from .ta import TAError

log = logging.getLogger("media_coordinator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_subscribers (
    channel_id TEXT PRIMARY KEY,
    name TEXT,
    subs INTEGER,
    last_refresh TEXT,
    seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS subscriber_retries (
    channel_id TEXT PRIMARY KEY,
    name TEXT,
    before INTEGER NOT NULL,     -- the count before it dropped to 0
    tries INTEGER NOT NULL,      -- reindexes asked so far
    asked REAL NOT NULL,         -- when the last was asked
    refresh_at_ask TEXT,         -- TubeArchivist's channel_last_refresh then
    state TEXT NOT NULL,         -- waiting, fixed or gave_up
    after INTEGER,               -- the count it came back with
    updated REAL NOT NULL
);
"""

THRESHOLD = 10_000
READ_EVERY = 15 * 60.0
TRY_TIMEOUT = 6 * 3600.0
DEFAULT_TRIES = 3
TRIES_MAX = 20
KEEP_DONE = 30 * 24 * 3600.0


def add_real_columns(conn) -> None:
    """0.18.0: the last count above 0, kept for the apps while TubeArchivist says 0."""
    have = {row[1] for row in conn.execute("PRAGMA table_info(channel_subscribers)")}
    if "real_subs" not in have:
        conn.execute("ALTER TABLE channel_subscribers ADD COLUMN real_subs INTEGER")
        conn.execute("ALTER TABLE channel_subscribers ADD COLUMN real_at REAL")
        conn.execute("UPDATE channel_subscribers SET real_subs=subs, real_at=seen WHERE subs > 0")


class SubscriberWatch(threading.Thread):
    def __init__(self, db, ta, stopping: threading.Event, say=None, clock=time.time):
        super().__init__(name="subscribers", daemon=True)
        self.db = db
        self.ta = ta
        self.stopping = stopping
        self.clock = clock
        self.say = say or (lambda level, text: getattr(log, level, log.info)(text))
        self.activity = NO_ACTIVITY
        self.on_channels = lambda channels: None   # (0.27.0) Lists.note_channels
        self.wake = threading.Event()
        self.state = {"error": None, "read": None}
        conn = db.connect()
        conn.executescript(SCHEMA)
        add_real_columns(conn)

    def tries(self) -> int:
        held = self.db.get_meta("subscriber_retries")
        return int(held) if held is not None else DEFAULT_TRIES

    def set_tries(self, tries: int) -> None:
        if not 0 <= tries <= TRIES_MAX:
            raise ValueError(f"the tries should be 0 to {TRIES_MAX}")
        self.db.set_meta("subscriber_retries", str(tries))
        self.wake.set()

    def retries(self) -> list[dict]:
        return [dict(r) for r in self.db.all("SELECT * FROM subscriber_retries ORDER BY updated DESC LIMIT 50")]

    def ask(self, channel_id: str) -> None:
        self.ta.reindex_channels([channel_id])

    def check(self) -> dict:
        """One read of the channel list: new drops, and the retries already going."""
        now = self.clock()
        tries = self.tries()
        with self.activity.task("subscribers", "Reading TubeArchivist's channels for subscriber counts"):
            channels = self.ta.channels()
        self.on_channels(channels)
        held = {r["channel_id"]: r for r in self.db.all("SELECT * FROM channel_subscribers")}
        going = {r["channel_id"]: r for r in self.db.all("SELECT * FROM subscriber_retries WHERE state='waiting'")}
        done = {"started": 0, "asked": 0, "fixed": 0, "gave_up": 0}
        for channel in channels:
            channel_id = channel.get("channel_id")
            subs = channel.get("channel_subs")
            if not channel_id or not isinstance(subs, int) or isinstance(subs, bool):
                continue
            name = channel.get("channel_name")
            refresh = channel.get("channel_last_refresh")
            before = held.get(channel_id)
            retry = going.get(channel_id)
            if retry is not None:
                if subs > 0:
                    self.finish(channel_id, "fixed", subs, now)
                    self.say("info", f"{name or channel_id}: {subs:,} subscribers again after "
                                     f"{retry['tries']} reindex{'' if retry['tries'] == 1 else 'es'}")
                    done["fixed"] += 1
                elif refresh != retry["refresh_at_ask"] or now - retry["asked"] > TRY_TIMEOUT:
                    # Reindexed (or the try timed out) and still 0: again, or give up.
                    if tries and retry["tries"] < tries:
                        self.ask(channel_id)
                        self.db.execute("UPDATE subscriber_retries SET tries=tries+1, asked=?, refresh_at_ask=?, "
                                        "updated=? WHERE channel_id=?", (now, refresh, now, channel_id))
                        done["asked"] += 1
                    else:
                        self.finish(channel_id, "gave_up", 0, now)
                        # Taken as the count from now on, so it isn't started again until it has one.
                        self.db.execute("UPDATE channel_subscribers SET subs=0 WHERE channel_id=?", (channel_id,))
                        held[channel_id] = {**dict(held.get(channel_id) or {}), "subs": 0}
                        before = held[channel_id]
                        self.say("warning", f"{name or channel_id} still has 0 subscribers after "
                                            f"{retry['tries']} reindex{'' if retry['tries'] == 1 else 'es'}; gave up")
                        done["gave_up"] += 1
            elif tries and subs == 0 and before is not None and (before["subs"] or 0) > THRESHOLD:
                self.ask(channel_id)
                self.db.execute(
                    "INSERT OR REPLACE INTO subscriber_retries(channel_id, name, before, tries, asked, refresh_at_ask, "
                    "state, after, updated) VALUES(?, ?, ?, 1, ?, ?, 'waiting', NULL, ?)",
                    (channel_id, name, before["subs"], now, refresh, now))
                self.say("info", f"{name or channel_id} went from {before['subs']:,} subscribers to 0 at a reindex; "
                                 "asked TubeArchivist to reindex it again")
                done["started"] += 1
            # Keep the last real count, so a drop to 0 is measured against it, not against an earlier 0.
            if subs > 0 or before is None:
                # the last count above 0 stays in real_subs, never set back to 0 (0.18.0)
                self.db.execute("INSERT INTO channel_subscribers(channel_id, name, subs, last_refresh, seen, real_subs, "
                                "real_at) VALUES(?, ?, ?, ?, ?, ?, ?) ON CONFLICT(channel_id) DO UPDATE SET "
                                "name=excluded.name, subs=excluded.subs, last_refresh=excluded.last_refresh, "
                                "seen=excluded.seen, real_subs=COALESCE(excluded.real_subs, real_subs), "
                                "real_at=COALESCE(excluded.real_at, real_at)",
                                (channel_id, name, subs, refresh, now, subs if subs > 0 else None,
                                 now if subs > 0 else None))
            else:
                self.db.execute("UPDATE channel_subscribers SET name=?, last_refresh=?, seen=? WHERE channel_id=?",
                                (name, refresh, now, channel_id))
        self.db.execute("DELETE FROM subscriber_retries WHERE state != 'waiting' AND updated < ?", (now - KEEP_DONE,))
        self.state.update(error=None, read=now)
        return done

    def finish(self, channel_id: str, state: str, after: int, now: float) -> None:
        self.db.execute("UPDATE subscriber_retries SET state=?, after=?, updated=? WHERE channel_id=?",
                        (state, after, now, channel_id))

    def run(self) -> None:
        while not self.stopping.is_set():
            if self.ta.has_token():
                try:
                    self.check()
                except TAError as err:
                    self.state["error"] = str(err)
                    log.info("Subscribers: %s", err)
                except Exception:  # noqa: BLE001 - keep the thread going
                    log.exception("Subscribers went wrong")
            self.wake.wait(READ_EVERY)
            self.wake.clear()
