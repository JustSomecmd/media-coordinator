"""The coordinator's writes beside the apps' own (phase 3, before leaving log only).

While progress is in log only, the coordinator lists each write it would make (`progress_writes`)
and the apps report each write they really make (`POST /api/progress/writes`, kept in
`client_writes`). This puts the two side by side, per server and item:

- **pair:** a coordinator write and the app write most like it: within 2 minutes, nearest in
  time and place together,
  with the difference in place and whether the watched marks agree;
- **only coordinator / only apps:** writes with nothing on the other side within 2 minutes.
  An app write within 15 seconds of a coordinator write's place in the same few minutes is
  marked `small move`: the coordinator writes a place that moved under 10 seconds once a
  minute at most, where an app may write it each time;
- **jellyfin changed** (0.8.4): Jellyfin read back after an app's play session, found somewhere
  other than the coordinator holds (such as played, with no place), with Jellyfin's place and
  mark in `jellyfin_place` and `jellyfin_played`;
- **final:** for each server and item, the last write on each side in the period: where both
  left it. These say most about whether the coordinator can take over.

Places are compared as saved (`place`), not as sent: the coordinator holds TubeArchivist's
place short of TubeArchivist's own rule, which an app doesn't, and that's meant.
"""

from __future__ import annotations

import csv
import io
from datetime import datetime

from .db import DB

WINDOW = 120.0        # seconds between a coordinator write and an app write that are a pair
PLACE_OK = 15.0       # places this close count as the same
SMALL_MOVE = 15.0
COLUMNS = ["kind", "server", "id", "what", "verdict", "place_difference", "coordinator_time", "coordinator_place",
           "coordinator_sent", "coordinator_watched", "coordinator_mode", "coordinator_result", "app_time",
           "app_device", "app_player", "app_place", "app_watched", "app_played", "app_ok", "app_error",
           "jellyfin_place", "jellyfin_played", "note"]
SERVERS = {"tubearchivist": "TubeArchivist", "jellyfin": "Jellyfin", "archiver": "Archiver"}
TARGETS = tuple(SERVERS)


def local_time(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds") if ts else ""


def mark(value) -> str:
    return "" if value is None else ("yes" if value else "no")


def verdict(coord, app) -> tuple[str, float | None]:
    c_watched = None if coord["watched"] is None else bool(coord["watched"])
    a_watched = None if app["watched"] is None else bool(app["watched"])
    difference = None
    if coord["place"] is not None and app["position"] is not None:
        difference = round(abs(coord["place"] - app["position"]), 1)
    if c_watched is not None and a_watched is not None and c_watched != a_watched:
        return "watched differs", difference
    if c_watched and (a_watched or (app["position"] is None)):
        return "same", difference
    if difference is None:
        return "can't compare", None
    return ("same" if difference <= PLACE_OK else "place differs"), difference


def cost(coord, app) -> float:
    """How unlike two writes are: seconds apart in time, plus seconds apart in place. While
    something plays, both grow together, so the write of the same moment costs least."""
    gap = abs(coord["at"] - app["at"])
    if coord["place"] is None or app["position"] is None:
        return gap + WINDOW
    return gap + abs(coord["place"] - app["position"])


def titles(db: DB, keys: set[tuple[str, str]]) -> dict[tuple[str, str], str]:
    found: dict[tuple[str, str], str] = {}
    for target, key in keys:
        row = None
        if target == "tubearchivist":
            try:
                row = db.one("SELECT title FROM videos WHERE video_id=?", (key,))
            except Exception:  # noqa: BLE001 - an older table; the title is only a help
                row = None
            name = row["title"] if row else None
        elif target == "jellyfin":
            row = db.one("SELECT name FROM jf_items WHERE id=?", (key,))
            name = row["name"] if row else None
        else:
            row = db.one("SELECT title FROM jrwi_posts WHERE post_id=?", (int(key),)) if key.isdigit() else None
            name = row["title"] if row else None
        if name:
            found[(target, key)] = name
    return found


def compare(db: DB, since: float, until: float) -> tuple[list[dict], dict]:
    coords = db.all("SELECT * FROM progress_writes WHERE at >= ? AND at <= ? AND target IN (?, ?, ?) ORDER BY at, id",
                    (since, until, *TARGETS))
    apps = db.all("SELECT * FROM client_writes WHERE at >= ? AND at <= ? ORDER BY at, id", (since, until))
    groups: dict[tuple[str, str], tuple[list, list]] = {}
    for row in coords:
        groups.setdefault((row["target"], row["key"]), ([], []))[0].append(row)
    for row in apps:
        groups.setdefault((row["target"], row["key"]), ([], []))[1].append(row)
    names = titles(db, set(groups))

    changed = db.all("SELECT * FROM progress_writes WHERE at >= ? AND at <= ? AND target='jellyfin_state' "
                     "ORDER BY at, id", (since, until))
    rows: list[dict] = []
    summary = {"jellyfin_changed": len(changed),"final": {}, "pair": {}, "only coordinator": 0, "only apps": 0, "small move": 0,
               "items": len(groups), "coordinator_writes": len(coords), "app_writes": len(apps),
               "devices": sorted({r["device"] for r in apps if r["device"]}),
               "modes": sorted({r["mode"] for r in coords})}

    def line(kind, target, key, coord=None, app=None, said=None, difference=None) -> dict:
        return {
            "kind": kind, "server": SERVERS[target], "id": key, "what": names.get((target, key), ""),
            "verdict": said or "", "place_difference": "" if difference is None else difference,
            "coordinator_time": local_time(coord["at"]) if coord else "",
            "coordinator_place": "" if not coord or coord["place"] is None else round(coord["place"], 1),
            "coordinator_sent": "" if not coord or coord["sent"] is None else round(coord["sent"], 1),
            "coordinator_watched": mark(coord["watched"]) if coord else "",
            "coordinator_mode": coord["mode"] if coord else "",
            "coordinator_result": (coord["result"] or "") if coord else "",
            "app_time": local_time(app["at"]) if app else "", "app_device": (app["device"] or "") if app else "",
            "app_player": (app["player"] or "") if app else "",
            "app_place": "" if not app or app["position"] is None else round(app["position"], 1),
            "app_watched": mark(app["watched"]) if app else "", "app_played": (app["played"] or "") if app else "",
            "app_ok": mark(app["ok"]) if app else "", "app_error": (app["error"] or "") if app else "",
            "jellyfin_place": "", "jellyfin_played": "", "note": "",
        }

    finals: list[dict] = []
    timeline: list[tuple[float, dict]] = []
    for (target, key), (c_rows, a_rows) in sorted(groups.items()):
        # where both left it
        c_last = c_rows[-1] if c_rows else None
        a_last = a_rows[-1] if a_rows else None
        if c_last and a_last:
            said, difference = verdict(c_last, a_last)
        else:
            said, difference = ("only coordinator" if c_last else "only apps"), None
        summary["final"][said] = summary["final"].get(said, 0) + 1
        finals.append(line("final", target, key, c_last, a_last, said, difference))

        # pairs, nearest in time first
        candidates = sorted(((cost(c, a), i, j) for i, c in enumerate(c_rows)
                             for j, a in enumerate(a_rows) if abs(c["at"] - a["at"]) <= WINDOW))
        used_c: set[int] = set()
        used_a: set[int] = set()
        for _, i, j in candidates:
            if i in used_c or j in used_a:
                continue
            used_c.add(i)
            used_a.add(j)
            said, difference = verdict(c_rows[i], a_rows[j])
            summary["pair"][said] = summary["pair"].get(said, 0) + 1
            timeline.append((min(c_rows[i]["at"], a_rows[j]["at"]),
                             line("pair", target, key, c_rows[i], a_rows[j], said, difference)))
        for i, c in enumerate(c_rows):
            if i not in used_c:
                summary["only coordinator"] += 1
                timeline.append((c["at"], line("only coordinator", target, key, coord=c, said="only coordinator")))
        for j, a in enumerate(a_rows):
            if j in used_a:
                continue
            near = [c for c in c_rows if abs(c["at"] - a["at"]) <= 3 * WINDOW and c["place"] is not None
                    and a["position"] is not None and abs(c["place"] - a["position"]) <= SMALL_MOVE]
            kind = "small move" if near else "only apps"
            summary[kind] += 1
            timeline.append((a["at"], line(kind, target, key, app=a, said=kind)))
    for row in changed:
        # Jellyfin read back after an app's session, and found elsewhere than the coordinator holds
        item = db.one("SELECT name FROM jf_items WHERE id=?", (row["key"],))
        timeline.append((row["at"], {
            **{c: "" for c in COLUMNS}, "kind": "jellyfin changed", "server": "Jellyfin", "id": row["key"],
            "what": item["name"] if item else "", "verdict": "Jellyfin changed it during an app's session",
            "place_difference": "" if row["jf_place"] is None or row["place"] is None or row["jf_played"]
            else round(abs(row["jf_place"] - row["place"]), 1),
            "coordinator_time": local_time(row["at"]),
            "coordinator_place": "" if row["place"] is None else round(row["place"], 1),
            "coordinator_watched": mark(row["watched"]), "coordinator_mode": row["mode"],
            "jellyfin_place": "" if row["jf_place"] is None else round(row["jf_place"], 1),
            "jellyfin_played": mark(row["jf_played"]), "note": row["what"]}))
    timeline.sort(key=lambda t: t[0])
    rows = finals + [r for _, r in timeline]
    summary["since"], summary["until"] = since, until
    return rows, summary


def to_csv(rows: list[dict]) -> bytes:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=COLUMNS, lineterminator="\r\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return ("﻿" + out.getvalue()).encode("utf-8")  # the mark lets Excel read it as UTF-8
