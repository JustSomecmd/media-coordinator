"""Downloads across devices (phase 6): what each device holds, and word for the devices holding a copy
that changed.

- **What a device holds** (`holdings`): each device sends its whole list of downloads
  (`PUT /api/holdings`), replacing the last: the archiver's own (archived videos and audio, by item
  and post), TubeArchivist videos (by YouTube ID, held through TubeArchivist or Jellyfin's copy) and
  Jellyfin's own movies and episodes. A device that never sent one gets nothing from here, and keeps
  finding out for itself.
- **Word for the devices holding the old copy:** from the archiver's events, which the coordinator
  reads already (phase 1):
  - `video_handed_over` (the archived video deleted because TubeArchivist has it from YouTube):
    `held_video_handed_over` to each device holding that item's video, with the item, the archived
    post and the YouTube ID, so it swaps its copy for TubeArchivist's;
  - `transcript_changed`: `held_transcript_changed` to each device holding the item, gathered over a
    minute into one event per device with a list, as a show timed again changes hundreds at once.
  Kept and numbered like other events, but each for one device: on its stream, in its
  `GET /api/events`, and through UnifiedPush when it registered for the type.
- **Where else it's downloaded** (`GET /api/holdings/others`): the other devices holding a video or
  episode, for an app's "Also downloaded on Desktop".
"""

from __future__ import annotations

import logging
import re
import threading
import time

from .events import Events, iso

log = logging.getLogger("media_coordinator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS holdings (
    device_id INTEGER NOT NULL,
    kind TEXT NOT NULL,          -- jrwi, youtube or jellyfin
    ref TEXT NOT NULL,           -- the item ID for jrwi, else the YouTube or Jellyfin ID
    post_id INTEGER,
    jrwi_kind TEXT,              -- video or audio
    PRIMARY KEY (device_id, kind, ref, jrwi_kind)
);
CREATE INDEX IF NOT EXISTS holdings_ref ON holdings(kind, ref);
CREATE INDEX IF NOT EXISTS holdings_post ON holdings(post_id);
CREATE TABLE IF NOT EXISTS holdings_sent (
    device_id INTEGER PRIMARY KEY,
    at REAL NOT NULL
);
"""

HOLDINGS_MAX = 20_000            # entries in one device's list
TRANSCRIPT_GATHER = 60.0         # transcript changes within this go as one event per device
TRANSCRIPT_EVENT_MAX = 50        # items in one event, to stay within UnifiedPush's 4 KB
YOUTUBE_IN_MESSAGE = re.compile(r"\(([A-Za-z0-9_-]{11})\)")


class HoldingsError(ValueError):
    """A list the coordinator won't keep, with words for the app."""


def _text_ids(values, what: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise HoldingsError(f"{what} should be a list")
    out = []
    for value in values:
        if not isinstance(value, str) or not value or len(value) > 64:
            raise HoldingsError(f"each of {what} should be text")
        out.append(value)
    return out


class Holdings(threading.Thread):
    def __init__(self, db, events: Events, devices, stopping: threading.Event, clock=time.time):
        super().__init__(name="holdings", daemon=True)
        self.db = db
        self.events = events
        self.devices = devices
        self.stopping = stopping
        self.clock = clock
        self.lock = threading.Lock()
        self.gathered: dict[int, dict[int, dict]] = {}   # device -> item -> what changed
        self.gather_due: float | None = None
        self.wake = threading.Event()
        db.connect().executescript(SCHEMA)

    # -- a device's list -------------------------------------------------------------------

    def put(self, device_id: int, body) -> dict:
        if not isinstance(body, dict):
            raise HoldingsError("send {\"jrwi\": [...], \"youtube_ids\": [...], \"jellyfin_ids\": [...]}")
        jrwi = body.get("jrwi") or []
        if not isinstance(jrwi, list):
            raise HoldingsError("jrwi should be a list")
        rows: set[tuple] = set()
        for entry in jrwi:
            if not isinstance(entry, dict):
                raise HoldingsError("each of jrwi should be an object")
            item_id, post_id, kind = entry.get("item_id"), entry.get("post_id"), entry.get("kind")
            if isinstance(item_id, bool) or not isinstance(item_id, int):
                raise HoldingsError("jrwi's item_id should be a whole number")
            if post_id is not None and (isinstance(post_id, bool) or not isinstance(post_id, int)):
                raise HoldingsError("jrwi's post_id should be a whole number")
            if kind not in ("video", "audio"):
                raise HoldingsError("jrwi's kind should be video or audio")
            rows.add(("jrwi", str(item_id), post_id, kind))
        for youtube_id in _text_ids(body.get("youtube_ids"), "youtube_ids"):
            rows.add(("youtube", youtube_id, None, ""))
        for jellyfin_id in _text_ids(body.get("jellyfin_ids"), "jellyfin_ids"):
            rows.add(("jellyfin", jellyfin_id.replace("-", "").lower(), None, ""))
        if len(rows) > HOLDINGS_MAX:
            raise HoldingsError(f"at most {HOLDINGS_MAX:,} downloads in one list")
        conn = self.db.connect()
        with self.lock:
            conn.execute("BEGIN")
            try:
                conn.execute("DELETE FROM holdings WHERE device_id=?", (device_id,))
                conn.executemany("INSERT OR IGNORE INTO holdings(device_id, kind, ref, post_id, jrwi_kind) "
                                 "VALUES(?, ?, ?, ?, ?)", [(device_id, *row) for row in rows])
                conn.execute("INSERT INTO holdings_sent(device_id, at) VALUES(?, ?) "
                             "ON CONFLICT(device_id) DO UPDATE SET at=excluded.at", (device_id, self.clock()))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return self.get(device_id)

    def get(self, device_id: int) -> dict:
        rows = self.db.all("SELECT * FROM holdings WHERE device_id=? ORDER BY kind, ref", (device_id,))
        sent = self.db.one("SELECT at FROM holdings_sent WHERE device_id=?", (device_id,))
        jrwi = sorted(({"item_id": int(r["ref"]), "post_id": r["post_id"], "kind": r["jrwi_kind"]}
                       for r in rows if r["kind"] == "jrwi"), key=lambda e: (e["item_id"], e["kind"]))
        return {"jrwi": jrwi,
                "youtube_ids": [r["ref"] for r in rows if r["kind"] == "youtube"],
                "jellyfin_ids": [r["ref"] for r in rows if r["kind"] == "jellyfin"],
                "updated": iso(sent["at"]) if sent else None}

    def counts(self) -> dict[int, dict]:
        """For the Devices page: per device, how many of each, and when it last sent its list."""
        out: dict[int, dict] = {}
        for row in self.db.all("SELECT device_id, at FROM holdings_sent"):
            out[row["device_id"]] = {"jrwi": 0, "youtube": 0, "jellyfin": 0, "at": row["at"]}
        for row in self.db.all("SELECT device_id, kind, COUNT(*) AS n FROM holdings GROUP BY device_id, kind"):
            out.setdefault(row["device_id"], {"jrwi": 0, "youtube": 0, "jellyfin": 0, "at": None})[row["kind"]] = row["n"]
        return out

    # -- where else ------------------------------------------------------------------------

    def others(self, device_id: int, youtube_ids=(), jellyfin_ids=(), jrwi_items=()) -> list[dict]:
        """One answer per thing asked, in order: the other devices holding it (not revoked)."""
        asked = [("youtube", str(y), {"youtube_id": y}) for y in youtube_ids] + \
                [("jellyfin", str(j).replace("-", "").lower(), {"jellyfin_id": j}) for j in jellyfin_ids] + \
                [("jrwi", str(i), {"jrwi_item": i}) for i in jrwi_items]
        out = []
        for kind, ref, label in asked:
            rows = self.db.all(
                "SELECT h.device_id, h.jrwi_kind, d.name, s.at FROM holdings h JOIN devices d ON d.id = h.device_id "
                "LEFT JOIN holdings_sent s ON s.device_id = h.device_id "
                "WHERE h.kind=? AND h.ref=? AND h.device_id != ? AND d.revoked IS NULL ORDER BY d.name, h.jrwi_kind",
                (kind, ref, device_id))
            devices: dict[int, dict] = {}
            for row in rows:
                entry = devices.setdefault(row["device_id"], {"device": row["name"], "kinds": [],
                                                              "updated": iso(row["at"]) if row["at"] else None})
                if row["jrwi_kind"]:
                    entry["kinds"].append(row["jrwi_kind"])
            out.append({"for": label, "devices": list(devices.values())})
        return out

    # -- the archiver's events -------------------------------------------------------------

    def holders(self, item_id: int, kind: str | None = None) -> list[int]:
        """The devices holding an item (by its item ID or any post of it named in their list)."""
        query = ("SELECT DISTINCT h.device_id FROM holdings h JOIN devices d ON d.id = h.device_id "
                 "WHERE h.kind='jrwi' AND (h.ref=? OR h.post_id IN (SELECT post_id FROM jrwi_posts WHERE item_id=?)) "
                 "AND d.revoked IS NULL")
        params: list = [str(item_id), item_id]
        if kind:
            query += " AND h.jrwi_kind=?"
            params.append(kind)
        try:
            return [row["device_id"] for row in self.db.all(query, tuple(params))]
        except Exception:  # noqa: BLE001 - no link table (tests without one): by the item alone
            rows = self.db.all("SELECT DISTINCT device_id FROM holdings WHERE kind='jrwi' AND ref=?"
                               + (" AND jrwi_kind=?" if kind else ""), (str(item_id), kind) if kind else (str(item_id),))
            return [row["device_id"] for row in rows]

    def archiver_event(self, event: dict) -> None:
        """From the archiver's event reader, after the link table has read the item again."""
        kind = event.get("type")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if kind == "video_handed_over":
            item_id = event.get("post_id") or data.get("item_id")
            if not isinstance(item_id, int):
                return
            youtube_id, post_id = None, item_id
            try:
                row = self.db.one("SELECT post_id, youtube_id FROM jrwi_posts WHERE item_id=? AND handed_over=1 "
                                  "ORDER BY post_id LIMIT 1", (item_id,))
                if row:
                    post_id, youtube_id = row["post_id"], row["youtube_id"]
            except Exception:  # noqa: BLE001
                pass
            if youtube_id is None:
                found = YOUTUBE_IN_MESSAGE.search(str(event.get("message") or ""))
                youtube_id = found.group(1) if found else None
            for device_id in self.holders(item_id, "video"):
                self.events.add("held_video_handed_over", {
                    "item_id": item_id, "post_id": post_id, "youtube_id": youtube_id,
                    "title": event.get("title"), "archiver_event": event.get("id")}, device_id)
        elif kind == "transcript_changed":
            item_id = data.get("item_id") or event.get("post_id")
            if not isinstance(item_id, int):
                return
            change = {"item_id": item_id, "why": data.get("why")}
            if "aligned" in data:
                change["aligned"] = data.get("aligned")
            holders = self.holders(item_id)
            if not holders:
                return
            with self.lock:
                for device_id in holders:
                    self.gathered.setdefault(device_id, {})[item_id] = change
                if self.gather_due is None:
                    self.gather_due = time.monotonic() + TRANSCRIPT_GATHER
            self.wake.set()

    def send_gathered(self) -> None:
        with self.lock:
            gathered, self.gathered, self.gather_due = self.gathered, {}, None
        for device_id, changes in gathered.items():
            items = sorted(changes.values(), key=lambda c: c["item_id"])
            for start in range(0, len(items), TRANSCRIPT_EVENT_MAX):
                part = items[start:start + TRANSCRIPT_EVENT_MAX]
                self.events.add("held_transcript_changed",
                                {"item_ids": [c["item_id"] for c in part], "items": part}, device_id)

    def run(self) -> None:
        while not self.stopping.is_set():
            due = self.gather_due
            if due is not None and time.monotonic() >= due:
                try:
                    self.send_gathered()
                except Exception:  # noqa: BLE001
                    log.exception("Holdings: telling of changed transcripts went wrong")
                continue
            self.wake.wait(30 if due is None else max(0.1, due - time.monotonic()))
            self.wake.clear()
        if self.gathered:
            self.send_gathered()
