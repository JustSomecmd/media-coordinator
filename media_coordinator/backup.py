"""A nightly copy of the coordinator's database, through SQLite's own backup.

The database runs in WAL mode, so copying the file while it runs can catch it half-written unless
its -wal file is copied with it. These copies are always whole, so a plain file backup of the data
folder always has a good one.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger("media_coordinator")


def backup_now(db_path: str, folder: str, keep: int, stamp: str | None = None) -> str:
    os.makedirs(folder, mode=0o700, exist_ok=True)
    stamp = stamp or time.strftime("%Y-%m-%d")
    target = os.path.join(folder, f"coordinator-{stamp}.db")
    part = target + ".part"
    source = sqlite3.connect(db_path, timeout=30)
    try:
        copy = sqlite3.connect(part)
        try:
            source.backup(copy)
        finally:
            copy.close()
    finally:
        source.close()
    os.chmod(part, 0o600)
    os.replace(part, target)
    copies = sorted(name for name in os.listdir(folder) if name.startswith("coordinator-") and name.endswith(".db"))
    for name in copies[:-max(keep, 1)]:  # the dates sort in order, so these are the oldest
        try:
            os.remove(os.path.join(folder, name))
        except OSError:
            pass
    return target


class Backups(threading.Thread):
    """Makes one copy a day, at `hour` local time, keeping the newest `keep`."""

    activity = None   # set by the coordinator: the bar at the top of its page

    def __init__(self, db_path: str, folder: str, hour: int, keep: int, stopping: threading.Event):
        super().__init__(name="backups", daemon=True)
        self.db_path, self.folder, self.hour, self.keep = db_path, folder, hour, keep
        self.stopping = stopping

    def seconds_until_next(self) -> float:
        now = time.time()
        local = time.localtime(now)
        target = time.mktime((local.tm_year, local.tm_mon, local.tm_mday, self.hour, 0, 0, 0, 0, -1))
        if target <= now:
            target = time.mktime((local.tm_year, local.tm_mon, local.tm_mday + 1, self.hour, 0, 0, 0, 0, -1))
        return target - now

    def run(self) -> None:
        if self.keep <= 0:
            return
        while not self.stopping.wait(self.seconds_until_next()):
            if self.activity is not None:
                self.activity.begin("backup", "Making the nightly copy of the database")
            try:
                path = backup_now(self.db_path, self.folder, self.keep)
                log.info("Nightly copy of the database: %s", path)
                if self.activity is not None:
                    self.activity.end("backup", "Made the nightly copy of the database")
            except (OSError, sqlite3.Error) as err:
                log.error("The nightly copy of the database failed: %s", err)
                if self.activity is not None:
                    self.activity.end("backup", error=f"The nightly copy of the database failed: {err}")
