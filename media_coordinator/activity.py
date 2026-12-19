"""What the coordinator is doing now, for the bar at the top of its main page (0.14.0).

The watcher (feeds and TubeArchivist's queue) has kept its own state for the bar since ta-feedwatch.
The coordinator's other work (the lists, the link table, reindexing, subscriber counts, backups)
reports here: what it's doing, how far it has got when it knows, and how the last run of each went,
so the bar says it all in one place, as TubeArchivist's and the archiver's pages do.
"""

from __future__ import annotations

import contextlib
import threading
import time

RECENT_KEPT = 8


class Activity:
    def __init__(self, notify=lambda: None, clock=time.time):
        self.notify = notify
        self.clock = clock
        self.lock = threading.Lock()
        self.running: dict[str, dict] = {}
        self.recent: list[dict] = []

    def begin(self, key: str, text: str, done: int | None = None, total: int | None = None,
              detail: str | None = None) -> None:
        with self.lock:
            self.running[key] = {"key": key, "text": text, "since": self.clock(), "done": done, "total": total,
                                 "detail": detail}
        self.notify()

    def update(self, key: str, done: int | None = None, total: int | None = None, detail: str | None = None,
               text: str | None = None) -> None:
        with self.lock:
            job = self.running.get(key)
            if job is None:
                return
            for name, value in (("done", done), ("total", total), ("detail", detail), ("text", text)):
                if value is not None:
                    job[name] = value
        self.notify()

    def end(self, key: str, result: str | None = None, error: str | None = None) -> None:
        with self.lock:
            job = self.running.pop(key, None)
            if job is None:
                return
            if result or error:
                self.recent.insert(0, {"key": key, "text": result or job["text"], "error": error,
                                       "at": self.clock(), "took": self.clock() - job["since"]})
                del self.recent[RECENT_KEPT:]
        self.notify()

    @contextlib.contextmanager
    def task(self, key: str, text: str, result: str | None = None, **progress):
        """`with activity.task(...)`: begun, and ended when the block ends, failed or not."""
        self.begin(key, text, **progress)
        try:
            yield self
        except Exception as err:  # noqa: BLE001 - noted, then passed on
            self.end(key, error=f"{text}: {err}")
            raise
        self.end(key, result)

    def snapshot(self) -> dict:
        with self.lock:
            return {"running": sorted((dict(j) for j in self.running.values()), key=lambda j: j["since"]),
                    "recent": [dict(r) for r in self.recent]}


class _NoActivity(Activity):
    """For a part made without one (tests): every call does nothing."""

    def begin(self, *args, **kwargs) -> None:
        return None

    def update(self, *args, **kwargs) -> None:
        return None

    def end(self, *args, **kwargs) -> None:
        return None


NO_ACTIVITY = _NoActivity()
