"""A small status page: what's watched, what was found, and what happened to it."""

from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import threading
import time
from collections import defaultdict, deque
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

from . import VERSION, youtube
from .config import Config
from .db import DB
from .watcher import STATUS_LABELS, Watcher

log = logging.getLogger("ta_feedwatch.web")

STATIC = os.path.join(os.path.dirname(__file__), "static")
STATIC_TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".svg": "image/svg+xml"}

CSP = ("default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self' https://i.ytimg.com; "
       "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")

STATUS_TONE = {
    "downloaded": "ok", "already": "ok", "in_queue": "busy", "queued": "busy", "new": "busy",
    "retry": "warn", "waiting": "warn", "failed": "bad", "removed": "bad",
    "ignored": "muted", "old": "muted", "baseline": "muted",
}
RETRYABLE = {"retry": "Try now", "failed": "Try again", "waiting": "Try now",
             "removed": "Queue again", "old": "Queue anyway"}


# -- formatting -----------------------------------------------------------------------------

def ago(ts: float | None, now: float) -> str:
    if not ts:
        return "never"
    delta = now - ts
    if delta < 0:
        return until(ts, now)
    if delta < 45:
        return "just now"
    if delta < 3600:
        return f"{max(1, round(delta / 60))} min ago"
    if delta < 86400:
        return f"{int(delta // 3600)} h ago"
    days = int(delta // 86400)
    return "yesterday" if days == 1 else f"{days} days ago"


def until(ts: float | None, now: float) -> str:
    if not ts:
        return "not planned"
    delta = ts - now
    if delta <= 30:
        return "now"
    if delta < 3600:
        return f"in {max(1, round(delta / 60))} min"
    return f"in {int(delta // 3600)} h {int(delta % 3600 // 60)} min"


def clock(ts: float | None, now: float) -> str:
    if not ts:
        return ""
    local = time.localtime(ts)
    if time.strftime("%Y-%m-%d", local) == time.strftime("%Y-%m-%d", time.localtime(now)):
        return time.strftime("%H:%M", local)
    return time.strftime("%d %b %H:%M", local)


def plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def esc(value) -> str:
    return escape("" if value is None else str(value), quote=True)


# -- the page -------------------------------------------------------------------------------

class Page:
    def __init__(self, cfg: Config, db: DB, watcher: Watcher):
        self.cfg, self.db, self.watcher = cfg, db, watcher

    def ta_link(self, path: str) -> str | None:
        return f"{self.cfg.ta_public_url}{path}" if self.cfg.ta_public_url else None

    def document(self) -> str:
        return (
            "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            "<title>TA feed watcher</title>"
            "<link rel=\"icon\" href=\"static/icon.svg\" type=\"image/svg+xml\">"
            "<link rel=\"stylesheet\" href=\"static/style.css\">"
            "<script src=\"static/app.js\" defer></script></head><body>"
            "<header><div class=\"brand\"><img src=\"static/icon.svg\" alt=\"\" width=\"28\" height=\"28\">"
            f"<span>TA feed watcher</span><small>{esc(VERSION)}</small></div>"
            "<nav><form method=\"post\" action=\"actions/check\"><button>Check every feed now</button></form>"
            "<form method=\"post\" action=\"actions/sync\"><button class=\"quiet\">Read channels again</button></form>"
            "</nav></header>"
            f"<main>{self.main()}</main></body></html>"
        )

    def main(self) -> str:
        s = self.watcher.summary()
        return self.status(s) + self.videos(s) + self.channels(s) + self.log(s)

    # status cards

    def status(self, s: dict) -> str:
        now = s["now"]
        ta = s["ta"]
        if ta["ok"]:
            ta_body = f"<b class=\"ok\">Connected</b><span>TubeArchivist {esc(ta['version'] or '')}</span>"
        elif ta["ok"] is None:
            ta_body = "<b>Connecting</b><span>&nbsp;</span>"
        else:
            ta_body = f"<b class=\"bad\">Can't reach it</b><span>{esc(ta['error'])}</span>"

        watching = f"<b>{plural(s['channels'], 'channel')}</b><span>{plural(s['feeds'], 'feed')}"
        if s["feeds_failing"]:
            watching += f" · <em class=\"warn\">{s['feeds_failing']} failing</em>"
        if s["feeds_starting"]:
            watching += f" · {s['feeds_starting']} not read yet"
        watching += "</span>"

        poll = (f"<b>Every {s['poll_minutes']:g} min</b><span>next feed {esc(until(s['next_poll'], now))}"
                f" · channels read {esc(ago(s['last_sync'], now))}</span>")
        if s["last_sync_error"]:
            poll = f"<b>Every {s['poll_minutes']:g} min</b><span class=\"bad\">{esc(s['last_sync_error'])}</span>"

        if s["autostart_setting"] == "ta":
            auto = f"<b>{'Start at once' if s['autostart'] else 'Queue only'}</b><span>as TubeArchivist's own setting says</span>"
        elif s["autostart"]:
            auto = "<b>Start at once</b><span>new videos go to the front of the queue</span>"
        else:
            auto = "<b>Queue only</b><span>TubeArchivist starts them when it's told to</span>"

        api = s["api"]
        if api["enabled"]:
            api_body = f"<b>{api['calls_today']} calls today</b><span>of {api['limit']}, when a feed fails</span>"
        else:
            api_body = "<b>Off</b><span>no YOUTUBE_API_KEY</span>"

        cards = [("TubeArchivist", ta_body), ("Watching", watching), ("Feeds", poll),
                 ("Downloads", auto), ("Data API fallback", api_body)]
        html = "<section class=\"cards\">" + "".join(
            f"<div class=\"card\"><h3>{esc(title)}</h3>{body}</div>" for title, body in cards) + "</section>"

        notes = []
        if not s["alive"]:
            notes.append("<p class=\"note bad\">The watcher hasn't moved for 5 minutes. See the container's log.</p>")
        if s["too_many_feeds"]:
            notes.append("<p class=\"note warn\">There are more feeds than fit in one round at a second apart, "
                         "so each is read less often than POLL_MINUTES says. Raise POLL_MINUTES to match.</p>")
        if s["doing"]:
            notes.append(f"<p class=\"doing\">{esc(s['doing'])}…</p>")

        counts = s["counts"]
        order = ["downloaded", "in_queue", "queued", "retry", "waiting", "failed", "removed", "already", "ignored", "old"]
        chips = "".join(
            f"<span class=\"chip {STATUS_TONE.get(key, '')}\">{esc(STATUS_LABELS[key])} <b>{counts[key]}</b></span>"
            for key in order if counts.get(key))
        if chips:
            notes.append(f"<p class=\"chips\">{chips}</p>")
        return "<section class=\"status\">" + html + "".join(notes) + "</section>"

    # videos

    def videos(self, s: dict) -> str:
        now = s["now"]
        rows = self.db.all(
            "SELECT v.*, c.name AS channel_name FROM videos v LEFT JOIN channels c USING(channel_id) "
            "WHERE v.status != 'baseline' ORDER BY v.first_seen DESC LIMIT 80")
        if not rows:
            starting = s["feeds_starting"]
            text = ("Nothing new yet. The first read of each feed only notes what's already there"
                    + (f"; {starting} feeds still to read." if starting else "; new uploads show here."))
            return f"<section><h2>New videos</h2><p class=\"empty\">{esc(text)}</p></section>"
        items = []
        for row in rows:
            video_id = row["video_id"]
            watch = (f"https://www.youtube.com/shorts/{video_id}" if row["kind"] == "shorts"
                     else f"https://www.youtube.com/watch?v={video_id}")
            status = row["status"]
            tone = STATUS_TONE.get(status, "")
            label = STATUS_LABELS.get(status, status)
            detail = row["message"] or ""
            if status == "retry" and row["next_check"]:
                detail = (detail + " · " if detail else "") + f"next try {until(row['next_check'], now)}"
            actions = []
            if status in ("downloaded", "already", "in_queue"):
                link = self.ta_link(f"/video/{video_id}") if status != "in_queue" else self.ta_link("/downloads/")
                if link:
                    actions.append(f"<a class=\"button quiet\" href=\"{esc(link)}\">Open in TubeArchivist</a>")
            if status in RETRYABLE:
                actions.append(f"<form method=\"post\" action=\"actions/retry/{esc(video_id)}\">"
                               f"<button class=\"quiet\">{esc(RETRYABLE[status])}</button></form>")
            took = ""
            if status == "downloaded" and row["done_at"]:
                took = f" · downloaded {clock(row['done_at'], now)}"
            items.append(
                "<li class=\"video\">"
                f"<a class=\"thumb\" href=\"{esc(watch)}\"><img src=\"https://i.ytimg.com/vi/{esc(video_id)}/mqdefault.jpg\" "
                "alt=\"\" loading=\"lazy\" referrerpolicy=\"no-referrer\"></a>"
                "<div class=\"what\">"
                f"<a class=\"title\" href=\"{esc(watch)}\">{esc(row['title'] or video_id)}</a>"
                f"<span class=\"meta\">{esc(row['channel_name'] or row['channel_id'] or '')} · found "
                f"<time title=\"{esc(time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(row['first_seen'])))}\">"
                f"{esc(clock(row['first_seen'], now))}</time>{esc(took)}"
                f"{' · ' + esc(youtube.KIND_LABELS.get(row['kind'], '')) if row['kind'] in ('shorts', 'streams') else ''}</span>"
                f"<span class=\"state\"><span class=\"pill {tone}\">{esc(label)}</span>"
                f"{'<span class=detail>' + esc(detail) + '</span>' if detail else ''}</span>"
                "</div>"
                f"<div class=\"actions\">{''.join(actions)}</div>"
                "</li>")
        return "<section><h2>New videos</h2><ul class=\"videos\">" + "".join(items) + "</ul></section>"

    # channels

    def channels(self, s: dict) -> str:
        now = s["now"]
        rows = self.db.all(
            "SELECT c.*, "
            " (SELECT GROUP_CONCAT(kind) FROM feeds f WHERE f.channel_id=c.channel_id) AS kinds, "
            " (SELECT MAX(errors) FROM feeds f WHERE f.channel_id=c.channel_id) AS errors, "
            " (SELECT MAX(last_ok) FROM feeds f WHERE f.channel_id=c.channel_id) AS last_ok, "
            " (SELECT last_error FROM feeds f WHERE f.channel_id=c.channel_id AND errors > 0 LIMIT 1) AS last_error, "
            " (SELECT MIN(baseline) FROM feeds f WHERE f.channel_id=c.channel_id) AS baseline, "
            " (SELECT GROUP_CONCAT(last_source) FROM feeds f WHERE f.channel_id=c.channel_id) AS sources "
            "FROM channels c WHERE c.subscribed=1 "
            "ORDER BY (SELECT MAX(errors) FROM feeds f WHERE f.channel_id=c.channel_id) > 0 DESC, "
            "c.name COLLATE NOCASE")
        body = []
        for row in rows:
            kinds = [k for k in (row["kinds"] or "").split(",") if k]
            if not row["active"]:
                watching, state = "—", "<span class=\"muted\">Gone from YouTube, not watched</span>"
            elif not kinds:
                watching = "—"
                state = "<span class=\"muted\">TubeArchivist takes none of its uploads</span>"
            else:
                watching = esc(", ".join(youtube.KIND_LABELS[k] for k in kinds))
                if row["errors"]:
                    state = (f"<span class=\"bad\">Failed {row['errors']}× · {esc(row['last_error'])}</span>"
                             f"<small>last worked {esc(ago(row['last_ok'], now))}</small>")
                elif not row["baseline"]:
                    state = "<span class=\"muted\">Not read yet</span>"
                else:
                    via = " through the Data API" if "api" in (row["sources"] or "") else ""
                    state = f"<span class=\"ok\">OK</span><small>read {esc(ago(row['last_ok'], now))}{via}</small>"
            link = self.ta_link(f"/channel/{row['channel_id']}") or f"https://www.youtube.com/channel/{row['channel_id']}"
            body.append(
                f"<tr><td><a href=\"{esc(link)}\">{esc(row['name'] or row['channel_id'])}</a></td>"
                f"<td>{watching}</td><td class=\"state\">{state}</td>"
                f"<td>{esc(ago(row['last_new'], now)) if row['last_new'] else '<span class=muted>—</span>'}</td></tr>")
        failing = f" · {s['feeds_failing']} failing" if s["feeds_failing"] else ""
        return (f"<section><details id=\"channels\"><summary><h2>Channels <small>{len(rows)}{failing}</small></h2></summary>"
                "<div class=\"scroll\"><table><thead><tr><th>Channel</th><th>Watching</th><th>Feed</th><th>Last new video</th>"
                f"</tr></thead><tbody>{''.join(body)}</tbody></table></div>"
                "<p class=\"hint\">Taken from TubeArchivist's subscribed channels. A channel is watched for the kinds "
                "of upload TubeArchivist's subscription settings take for it (its own sizes, or the global ones).</p>"
                "</details></section>")

    # log

    def log(self, s: dict) -> str:
        now = s["now"]
        rows = self.db.all("SELECT * FROM log ORDER BY id DESC LIMIT 60")
        lines = "".join(
            f"<li class=\"{esc(row['level'])}\"><time>{esc(clock(row['at'], now))}</time>{esc(row['text'])}</li>"
            for row in rows)
        return (f"<section><details id=\"log\"><summary><h2>Log</h2></summary>"
                f"<ul class=\"log\">{lines}</ul></details></section>")

    def status_json(self) -> dict:
        s = self.watcher.summary()
        rows = self.db.all("SELECT video_id, channel_id, kind, title, published, first_seen, status, message, "
                           "done_at FROM videos WHERE status != 'baseline' ORDER BY first_seen DESC LIMIT 30")
        s["videos"] = [dict(row) for row in rows]
        return s


# -- the server -----------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = f"ta-feedwatch/{VERSION}"
    sys_version = ""
    page: Page
    cfg: Config
    watcher: Watcher
    failures: dict = defaultdict(deque)
    failures_lock = threading.Lock()

    def log_message(self, format, *args):  # noqa: A002 - the base class's name
        log.debug("%s %s", self.address_string(), format % args)

    # answers

    def send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store" if not content_type.startswith(("text/css", "text/javascript", "image/"))
                         else "max-age=300")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_text(self, status: int, text: str) -> None:
        self.send(status, text.encode(), "text/plain; charset=utf-8")

    def back(self) -> None:
        depth = self.path.split("?")[0].count("/") - 1
        self.send(303, b"", "text/plain; charset=utf-8", {"Location": "../" * depth or "./"})

    # checks

    def authorized(self) -> bool:
        password = self.cfg.web_password
        if not password:
            return True
        client = self.client_address[0]
        now = time.monotonic()
        with self.failures_lock:
            tries = self.failures[client]
            while tries and now - tries[0] > 900:
                tries.popleft()
            if len(tries) >= 10:
                self.send_text(429, "Too many wrong passwords. Try again in 15 minutes.")
                return False
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                _, _, given = base64.b64decode(header[6:]).decode("utf-8").partition(":")
            except (ValueError, UnicodeDecodeError):
                given = ""
            if hmac.compare_digest(given.encode(), password.encode()):
                return True
            with self.failures_lock:
                self.failures[client].append(now)
        self.send(401, b"Password needed", "text/plain; charset=utf-8",
                  {"WWW-Authenticate": 'Basic realm="TA feed watcher", charset="UTF-8"'})
        return False

    def same_origin(self) -> bool:
        """Refuse changes sent by a page on another site (other services on the same box count)."""
        source = self.headers.get("Origin") or self.headers.get("Referer")
        if not source:
            return True
        if source == "null":
            return False
        hosts = {self.headers.get("Host"), self.headers.get("X-Forwarded-Host")}
        return urlparse(source).netloc in hosts

    # routes

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/healthz":
            ok = self.watcher.summary()["alive"]
            self.send_text(200 if ok else 503, "ok" if ok else "the watcher has stopped moving")
            return
        if path.startswith("/static/"):
            name = os.path.basename(unquote(path[len("/static/"):]))
            ext = os.path.splitext(name)[1]
            full = os.path.join(STATIC, name)
            if ext in STATIC_TYPES and os.path.isfile(full):
                with open(full, "rb") as handle:
                    self.send(200, handle.read(), STATIC_TYPES[ext])
            else:
                self.send_text(404, "Not found")
            return
        if not self.authorized():
            return
        if path == "/":
            self.send(200, self.page.document().encode(), "text/html; charset=utf-8")
        elif path == "/partial":
            self.send(200, self.page.main().encode(), "text/html; charset=utf-8")
        elif path == "/api/status":
            self.send(200, json.dumps(self.page.status_json()).encode(), "application/json")
        else:
            self.send_text(404, "Not found")

    def do_POST(self):
        path = urlparse(self.path).path
        if not self.authorized():
            return
        if not self.same_origin():
            self.send_text(403, "Refused: sent from another site")
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(min(length, 65536))
        if path == "/actions/check":
            self.watcher.request_check()
        elif path == "/actions/sync":
            self.watcher.request_sync()
        elif path.startswith("/actions/retry/"):
            video_id = path[len("/actions/retry/"):]
            if not youtube.VIDEO_ID.fullmatch(video_id) or not self.watcher.retry_video(video_id):
                self.send_text(404, "No such video to try again")
                return
        else:
            self.send_text(404, "Not found")
            return
        if "application/json" in (self.headers.get("Accept") or ""):
            self.send(202, b'{"ok": true}', "application/json")
        else:
            self.back()


def make_server(cfg: Config, db: DB, watcher: Watcher) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {
        "page": Page(cfg, db, watcher), "cfg": cfg, "watcher": watcher,
        "failures": defaultdict(deque), "failures_lock": threading.Lock(),
    })
    server = ThreadingHTTPServer((cfg.web_host, cfg.web_port), handler)
    server.daemon_threads = True
    return server
