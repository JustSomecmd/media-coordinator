"""Events for the apps: kept for a week, numbered so an app can pick up where it left off."""

from __future__ import annotations

import collections
import json
import logging
import threading
import time
from datetime import datetime, timezone

from .db import DB

KEEP_SECONDS = 7 * 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    type TEXT NOT NULL,
    data TEXT NOT NULL
);
"""


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


class Events:
    def __init__(self, db: DB, clock=time.time):
        self.db = db
        self.clock = clock
        self.changed = threading.Condition()
        self.added = 0
        self.listeners: list = []   # called with each new event (ntfy, the archiver link); must not block
        self.flashes: collections.deque = collections.deque(maxlen=500)
        self.flash_seq = 0
        conn = db.connect()
        conn.executescript(SCHEMA)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
        if "device_id" not in columns:   # 0.11.0: events meant for one device
            conn.execute("ALTER TABLE events ADD COLUMN device_id INTEGER")

    def listen(self, callback) -> None:
        self.listeners.append(callback)

    def add(self, type_: str, data: dict, device_id: int | None = None) -> int:
        """`device_id`: an event for that device alone (0.11.0, phase 6), left out of every other
        device's events, stream and pushes."""
        cursor = self.db.execute("INSERT INTO events(at, type, data, device_id) VALUES(?, ?, ?, ?)",
                                 (self.clock(), type_, json.dumps(data, separators=(",", ":")), device_id))
        with self.changed:
            self.added += 1
            prune = self.added % 100 == 0
            self.changed.notify_all()
        if prune:
            self.prune()
        if self.listeners:
            event = self.shape(self.db.one("SELECT * FROM events WHERE id=?", (cursor.lastrowid,)))
            for callback in self.listeners:
                try:
                    callback({**event, "to_device": device_id} if device_id is not None else event)
                except Exception:  # one listener's trouble mustn't lose the event for the others
                    logging.getLogger("media_coordinator").exception("event listener failed")
        return cursor.lastrowid

    def prune(self) -> None:
        cutoff = self.clock() - KEEP_SECONDS
        row = self.db.one("SELECT MAX(id) AS id FROM events WHERE at < ?", (cutoff,))
        if row and row["id"] is not None:
            self.db.execute("DELETE FROM events WHERE id <= ?", (row["id"],))
            through = max(int(self.db.get_meta("events_pruned_through", "0") or 0), row["id"])
            self.db.set_meta("events_pruned_through", str(through))

    def last_id(self) -> int:
        row = self.db.one("SELECT MAX(id) AS id FROM events")
        if row and row["id"] is not None:
            return row["id"]
        return int(self.db.get_meta("events_pruned_through", "0") or 0)

    def gap(self, after: int) -> bool:
        """Whether events after `after` were removed before they could be read."""
        return after < int(self.db.get_meta("events_pruned_through", "0") or 0)

    def after(self, after: int | None, limit: int = 100, device_id: int | None = None) -> list[dict]:
        """Events after an ID. With `device_id`, the events another device's alone are left out."""
        mine = "" if device_id is None else " AND (device_id IS NULL OR device_id = ?)"
        extra = () if device_id is None else (device_id,)
        if after is None:
            rows = self.db.all(f"SELECT * FROM (SELECT * FROM events WHERE 1=1{mine} ORDER BY id DESC LIMIT ?) ORDER BY id",
                               (*extra, limit))
        else:
            rows = self.db.all(f"SELECT * FROM events WHERE id > ?{mine} ORDER BY id LIMIT ?", (after, *extra, limit))
        return [self.shape(row) for row in rows]

    @staticmethod
    def shape(row) -> dict:
        return {"id": row["id"], "type": row["type"], "at": iso(row["at"]), "data": json.loads(row["data"])}

    def counter(self) -> int:
        """Take this before reading events; wait() then returns at once if one came meanwhile."""
        with self.changed:
            return self.added

    def wait(self, counter: int, timeout: float) -> None:
        """Block until an event is added after counter() gave `counter` (or `timeout` seconds pass)."""
        with self.changed:
            self.changed.wait_for(lambda: self.added != counter, timeout)

    def flash(self, kind: str, data: dict) -> None:
        """A message for the streams that isn't kept and has no ID (progress saves come every few seconds)."""
        with self.changed:
            self.flash_seq += 1
            self.flashes.append((self.flash_seq, kind, data))
            self.added += 1
            self.changed.notify_all()

    def flashes_after(self, seq: int) -> list[tuple[int, str, dict]]:
        with self.changed:
            return [f for f in self.flashes if f[0] > seq]

    def flash_cursor(self) -> int:
        with self.changed:
            return self.flash_seq

    def wake(self) -> None:
        with self.changed:
            self.added += 1
            self.changed.notify_all()
