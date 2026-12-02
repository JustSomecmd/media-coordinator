"""The watcher's own records: channels, their feeds, every video seen, and a short log."""

from __future__ import annotations

import os
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    channel_id TEXT PRIMARY KEY,
    name TEXT,
    subscribed INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1,
    wanted TEXT NOT NULL DEFAULT '[]',
    tabs TEXT NOT NULL DEFAULT '[]',
    first_seen REAL,
    updated REAL,
    last_new REAL
);
CREATE TABLE IF NOT EXISTS feeds (
    channel_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    baseline INTEGER NOT NULL DEFAULT 0,
    etag TEXT,
    last_modified TEXT,
    next_poll REAL NOT NULL DEFAULT 0,
    last_poll REAL,
    last_ok REAL,
    last_error TEXT,
    errors INTEGER NOT NULL DEFAULT 0,
    last_source TEXT,
    PRIMARY KEY (channel_id, kind)
);
CREATE TABLE IF NOT EXISTS videos (
    video_id TEXT PRIMARY KEY,
    channel_id TEXT,
    kind TEXT,
    title TEXT,
    published TEXT,
    first_seen REAL NOT NULL,
    window_start REAL NOT NULL,
    status TEXT NOT NULL,
    message TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    queued_at REAL,
    task_id TEXT,
    next_check REAL,
    updated REAL,
    done_at REAL,
    source TEXT
);
CREATE INDEX IF NOT EXISTS videos_next ON videos(next_check);
CREATE INDEX IF NOT EXISTS videos_seen ON videos(first_seen);
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    level TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    key TEXT PRIMARY KEY,
    created REAL NOT NULL,
    last_seen REAL NOT NULL,
    expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


class DB:
    def __init__(self, path: str):
        self.path = path
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._local = threading.local()
        with self.connect() as conn:
            conn.executescript(SCHEMA)

    def connect(self) -> sqlite3.Connection:
        """This thread's connection."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        """Close this thread's connection (each web request runs in a thread of its own)."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def execute(self, sql: str, params=()) -> sqlite3.Cursor:
        return self.connect().execute(sql, params)

    def one(self, sql: str, params=()) -> sqlite3.Row | None:
        return self.execute(sql, params).fetchone()

    def all(self, sql: str, params=()) -> list[sqlite3.Row]:
        return self.execute(sql, params).fetchall()

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else default

    def set_meta(self, key: str, value: str | None) -> None:
        self.execute("INSERT INTO meta(key, value) VALUES(?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def log(self, level: str, text: str) -> None:
        self.execute("INSERT INTO log(at, level, text) VALUES(?, ?, ?)", (time.time(), level, text))
        if self.one("SELECT COUNT(*) AS n FROM log")["n"] > 1200:
            self.execute("DELETE FROM log WHERE id <= (SELECT MAX(id) FROM log) - 1000")
