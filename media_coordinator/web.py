"""The coordinator's web app: what's watched, what was found and what happened to it, Settings,
and the Devices page. The API for the apps and the feed reader is in api.py."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from datetime import datetime
from collections import defaultdict, deque
from html import escape
from xml.sax.saxutils import quoteattr
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import VERSION, youtube
from .api import APP_STREAM_LIMIT, PLAYLIST_PATH, SEGMENT_PATH, ApiMixin
from .auth import COOKIE, MIN_PASSWORD, SESSION_SECONDS, Auth
from .config import Config
from .db import DB
from .archiver import Archiver, ArchiverError, ArchiverUnauthorized
from .compare import compare, to_csv
from .connections import NTFY_TYPES, Connections
from .client_configs import folder_name
from .devices import KINDS, Devices
from .jellyfin import Jellyfin, JellyfinError
from .notify import NtfyError, send as ntfy_send, split_topic
from .events import Events
from .server_settings import SPECS as SERVER_SPECS
from .ta import TAError, TAUnreachable, TubeArchivist
from .vpn import Gluetun, GluetunError, valid_url as valid_gluetun_url
from .watcher import STATUS_LABELS, Watcher, parse_time

log = logging.getLogger("media_coordinator.web")

STATIC = os.path.join(os.path.dirname(__file__), "static")
STATIC_TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".svg": "image/svg+xml"}

CSP = ("default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self'; "
       "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")

STATUS_TONE = {
    "downloaded": "ok", "already": "ok", "in_queue": "busy", "queued": "busy", "new": "busy",
    "retry": "warn", "waiting": "warn", "failed": "bad", "removed": "bad",
    "ignored": "muted", "old": "muted", "baseline": "muted",
}
RETRYABLE = {"retry": "Try now", "failed": "Try again", "waiting": "Try now",
             "removed": "Queue again", "old": "Queue anyway"}

THUMB_STATUSES = "'downloaded', 'already'"   # in TubeArchivist's library, so it has a thumbnail

STREAM_LIMIT = 16          # open /events streams at once; past that a page asks every few seconds
STREAM_HEARTBEAT = 15.0    # seconds between sends when nothing changes, so dead streams are noticed
STREAM_LIFETIME = 600.0    # a stream ends after this and the browser opens a new one (and logs in again)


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


def since_text(ts: float, now: float) -> str:
    """To the second, for the bar at the top; app.js keeps it ticking with the same wording."""
    delta = max(0.0, now - ts)
    if delta < 2:
        return "just now"
    if delta < 60:
        return f"{int(delta)} s ago"
    if delta < 3600:
        return f"{int(delta // 60)} min ago"
    if delta < 86400:
        return f"{int(delta // 3600)} h ago"
    return f"{int(delta // 86400)} d ago"


def until_text(ts: float, now: float) -> str:
    delta = ts - now
    if delta < 1:
        return "now"
    if delta < 60:
        return f"in {math.ceil(delta)} s"
    if delta < 600:
        return f"in {int(delta // 60)} min {int(delta % 60)} s"
    if delta < 3600:
        return f"in {round(delta / 60)} min"
    return f"in {int(delta // 3600)} h {int(delta % 3600 // 60)} min"


def parse_iso(text) -> float | None:
    try:
        return datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return None


def has_table(db, table: str) -> bool:
    return db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)) is not None


def plural(count: int, word: str, many: str | None = None) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {many or word + 's'}"


def span_text(seconds: float) -> str:
    """A length of time in a few words: "under a minute", "4 min", "1 h 12 min", "3 days 2 h"."""
    if seconds < 60:
        return "under a minute"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return plural(days, "day") + (f" {hours} h" if hours and days < 7 else "")


def found_after(published: str | None, first_seen: float) -> tuple[str, str]:
    """", 4 min after upload" for the list, and the times behind it for a tooltip."""
    uploaded = parse_time(published)
    if uploaded is None:
        return "", ""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(uploaded))
    delay = first_seen - uploaded
    if delay >= -60:
        text = f", {span_text(max(delay, 0))} after upload"
    else:  # the feed lists a time still to come (a scheduled premiere or stream)
        text = f", {span_text(-delay)} before its listed time"
    return text, f"Uploaded {stamp}, as the feed lists it"


def esc(value) -> str:
    return escape("" if value is None else str(value), quote=True)


def new_password_problem(password: str, again: str) -> str | None:
    if len(password) < MIN_PASSWORD:
        return f"The password needs at least {MIN_PASSWORD} characters."
    if len(password) > 1024:
        return "That password is longer than it needs to be."
    if password != again:
        return "The two passwords aren't the same."
    return None


def check_token(cfg: Config, token: str) -> tuple[str, str, bool]:
    """Ask TubeArchivist whether a token works and is an admin's: (tone, message, may be saved)."""
    client = TubeArchivist(cfg.ta_url, token, timeout=10)
    try:
        info = client.ping()
        client.check_admin()
    except TAUnreachable as err:
        return ("warn", f"Saved, but it couldn't be checked: {err}. The watcher tries again every minute.", True)
    except TAError as err:
        return ("bad", f"Not saved: {err}.", False)
    version = info.get("version") or ""
    return ("ok", f"Saved and checked: TubeArchivist {version} takes it as an admin's token.", True)


# -- the page -------------------------------------------------------------------------------

BRAND = ("<div class=\"brand\"><img src=\"static/icon.svg\" alt=\"\" width=\"28\" height=\"28\">"
         f"<span>Media coordinator</span><small>{esc(VERSION)}</small></div>")


def channel_ref(item: dict, bold: bool = True) -> str:
    """A channel's name for the bar, with the kind of feed when it's one of several."""
    name = esc(item.get("channel") or item.get("channel_id") or "a channel")
    text = f"<b>{name}</b>" if bold else name
    kind = item.get("kind")
    if kind in ("videos", "shorts", "streams"):
        label = youtube.KIND_LABELS[kind]
        text += f" <span class=\"tag\">{esc(label[:1].upper() + label[1:])}</span>"
    return text


def since_span(ts: float, now: float) -> str:
    return f"<span data-ago=\"{ts:.3f}\">{esc(since_text(ts, now))}</span>"


def until_span(ts: float, now: float) -> str:
    return f"<span data-until=\"{ts:.3f}\">{esc(until_text(ts, now))}</span>"


def _short(text: str, limit: int = 90) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def flash_html(flash: tuple[str, str] | None) -> str:
    if not flash:
        return ""
    tone, text = flash
    return f"<p class=\"note {esc(tone)}\" role=\"status\">{esc(text)}</p>"


class Services:
    """The connections beyond TubeArchivist, and the threads that hold them (phase 1)."""

    def __init__(self, connections: Connections, jellyfin=None, archiver=None, ntfy=None, links=None,
                 push=None, progress=None, lists=None, account=None, holdings=None, reindex=None,
                 subscribers=None, activity=None, settings=None, seen=None):
        self.connections = connections
        self.seen = seen
        self.videos = None   # VideoLookup (0.19.0)
        self.vpn = None      # VpnSwitcher (0.21.0)
        self.feeds_vpn = None      # FeedsVpn (0.33.0)
        self.playlists = None   # Playlists (0.24.0)
        self.on_youtube = None  # YouTubeChannels (0.26.0)
        self.removed_checks = None  # RemovedChecks (0.31.0)
        self.topics = None      # Topics (0.27.0)
        self.search = None      # Search (0.28.0)
        self.client_configs = None   # ClientConfigs (0.28.0)
        self.segments = None         # Segments (0.36.0)
        self.subscribers = subscribers
        self.activity = activity
        self.server_settings = settings
        self.restart = None   # set by the coordinator: stop with an exit code Docker restarts on
        self.reindex = reindex
        self.holdings = holdings
        self.lists = lists
        self.account = account
        self.push = push
        self.progress = progress
        self.jellyfin = jellyfin
        self.archiver = archiver
        self.ntfy = ntfy
        self.links = links

    def features(self, ta_ready: bool) -> list[str]:
        extra = ["links"] if self.links is not None else []
        if self.push is not None:
            extra.append("unified_push")
        if self.progress is not None:
            extra += ["progress", "progress_compare", "continue_remove"]
        if ta_ready:
            extra += ["ta_blocked", "subscription_events"]
            if self.lists is not None:
                extra += ["removed_list", "watch_later", "featured_channels", "channel_sizes", "channel_videos"]
                if self.removed_checks is not None:
                    extra += ["removed_checked", "removed_kinds"]
                if self.on_youtube is not None:
                    extra += ["youtube_channels"]
            if self.seen is not None:
                extra += ["seen_videos", "seen_unmark"]
            if self.videos is not None and self.progress is not None:
                extra += ["video_objects"]
            if self.playlists is not None:
                extra += ["playlists", "playlist_edits"]
            if self.topics is not None:
                extra += ["topics", "topic_suggestions", "channels_changed"]
            if self.search is not None:
                extra += ["search"]
        if self.account is not None:
            extra += ["settings", "playlist_sessions", "server_addresses"]
            if ta_ready and self.videos is not None:
                extra += ["playlist_session_videos"]
        if self.holdings is not None:
            extra += ["holdings"]
        if self.client_configs is not None:
            extra += ["client_configs"]
        if self.segments is not None:
            extra += ["segments"]
        if self.progress is not None:
            extra += ["history", "watched_rule"]
        if self.vpn is not None and self.connections.gluetun():
            extra += ["vpn_switch"]
        if self.jellyfin is not None and self.connections.jellyfin():
            extra.append("jellyfin_events")
        return extra


class Page:
    def __init__(self, cfg: Config, db: DB, watcher: Watcher, auth: Auth, devices: Devices,
                 services: Services | None = None):
        self.cfg, self.db, self.watcher, self.auth, self.devices = cfg, db, watcher, auth, devices
        self.services = services or Services(Connections(db))

    def ta_link(self, path: str) -> str | None:
        return f"{self.cfg.ta_public_url}{path}" if self.cfg.ta_public_url else None

    def document(self, title: str, main: str, nav: str | None = "", main_class: str = "") -> str:
        header = f"<header>{BRAND}<nav>{nav}</nav></header>" if nav is not None else ""
        main_attr = f" class=\"{main_class}\"" if main_class else ""
        return (
            "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>{esc(title)}</title>"
            "<link rel=\"icon\" href=\"static/icon.svg\" type=\"image/svg+xml\">"
            "<link rel=\"stylesheet\" href=\"static/style.css\">"
            "<script src=\"static/app.js\" defer></script></head><body>"
            f"{header}<main{main_attr}>{main}</main></body></html>"
        )

    def dashboard(self, flash: tuple[str, str] | None = None) -> str:
        nav = (("<form method=\"post\" action=\"actions/start\"><button>Start feed reads</button></form>"
                if self.watcher.stopped_at else
                "<form method=\"post\" action=\"actions/check\"><button>Check every feed now</button></form>"
                "<form method=\"post\" action=\"actions/stop\"><button class=\"quiet\">Stop feed reads</button></form>") +
               "<form method=\"post\" action=\"actions/sync\"><button class=\"quiet\">Read channels again</button></form>"
               "<a class=\"button quiet\" href=\"devices\">Devices</a>"
               "<a class=\"button quiet\" href=\"settings\">Settings</a>")
        state = self.now_payload()
        bar = (f"<div id=\"now\" class=\"now {esc(state['tone'])}\" data-now=\"{state['now']:.3f}\" "
               f"data-revision=\"{state['revision']}\">{state['html']}</div>")
        return self.document("Media coordinator", flash_html(flash) + bar + f"<div id=\"live\">{self.main()}</div>", nav)

    # the bar at the top: what the watcher is doing this moment

    def now_payload(self) -> dict:
        state = self.watcher.now_state()
        jobs = self.services.activity.snapshot() if self.services.activity else {"running": [], "recent": []}
        tone, html = self.now_bar(state, jobs)
        return {"now": state["now"], "tone": tone, "html": html, "revision": state["revision"]}

    @staticmethod
    def job_line(job: dict, now: float) -> str:
        """One piece of background work: what, how far, since when."""
        parts = [f"<span class=\"job-text\">{esc(job['text'])}</span>"]
        if job.get("detail"):
            parts.append(f"<span class=\"muted\">{esc(job['detail'])}</span>")
        done, total = job.get("done"), job.get("total")
        if isinstance(total, int) and total > 0 and isinstance(done, int):
            share = max(0.0, min(1.0, done / total))
            parts.append(f"<progress max=\"1\" value=\"{share:.3f}\"></progress>"
                         f"<span class=\"muted\">{done:,} of {total:,}</span>")
        parts.append(f"<span class=\"muted\">started {since_span(job['since'], now)}</span>")
        return "<div class=\"job\">" + " ".join(parts) + "</div>"

    def now_bar(self, n: dict, jobs: dict | None = None) -> tuple[str, str]:
        """The bar: the watcher's own work first (feeds, TubeArchivist's queue), then whatever else the
        coordinator is doing (lists, link table, reindexing, subscriber counts, backups), each with how
        far it has got, then how the last of each went."""
        jobs = jobs or {"running": [], "recent": []}
        now = n["now"]
        act = n["activity"]
        what = act.get("what")
        nxt = n["next"]
        idle = what in ("idle", "start")
        running = jobs["running"]
        if not n["alive"]:
            tone, head = "bad", "Stopped: the watcher hasn't moved for 5 minutes. See the container's log."
        elif what == "no_token":
            tone, head = "warn", "Waiting for a TubeArchivist token. Add it in <a href=\"settings\">Settings</a>."
        elif n["stopped_at"] and what in ("idle", "start"):
            tone, head = "warn", (f"Feed reads are stopped (the button was pressed {since_span(n['stopped_at'], now)}). "
                                  "New videos are left to TubeArchivist's own scan.")
            nxt = None
        elif n["feeds"] and n["reader"]["seen"] is None and what in ("idle", "start"):
            tone, head = "warn", ("No feed reader has asked for feeds yet. Start one with <code>ROLE=feeds</code> "
                                  "and allow it on the <a href=\"devices\">Devices</a> page.")
        elif n["feeds"] and not n["reader"]["ok"] and what in ("idle", "start"):
            tone, head = "warn", ("The feed reader hasn't asked for feeds since "
                                  f"{since_span(n['reader']['seen'], now)}. See its container's log.")
        elif what == "feed":
            tone, head = "busy", f"Checking {channel_ref(act)}"
        elif what == "sync":
            tone, head = "busy", "Reading the subscribed channels from TubeArchivist"
        elif what == "video":
            verb = {"send": "Sending to TubeArchivist", "verify": "Asking TubeArchivist about",
                    "queue": "Checking TubeArchivist's queue for"}.get(act.get("action"), "Checking")
            tone = "busy"
            head = (f"{verb}: <b>{esc(act.get('title'))}</b> "
                    f"<span class=\"muted\">{esc(act.get('channel'))}</span>")
        elif running:
            # The watcher waits; the bar leads with the other work, longest running first.
            first = running[0]
            tone, head = "busy", esc(first["text"])
            running = running[1:] + [{**first, "text": "", "lead": True}]
        elif nxt:
            tone, head = "idle", f"Waiting. Next: {channel_ref(nxt)} {until_span(nxt['at'], now)}"
        else:
            tone, head = "idle", "Starting" if what == "start" else "Waiting: there are no feeds to read"

        sub = []
        last = n["last"]
        if last:
            if last.get("error"):
                result = f"<span class=\"bad\">failed: {esc(_short(last['error']))}</span>"
            elif last.get("unchanged"):
                result = "no change"
            elif last.get("first"):
                result = "first read, nothing queued"
            elif last.get("new"):
                result = f"<span class=\"ok\">{plural(last['new'], 'new video')}</span>"
            elif last.get("earlier"):
                result = "read"
            else:
                result = "nothing new"
            sub.append(f"Last: {channel_ref(last, bold=False)}, {result}, {since_span(last['at'], now)}")
        if nxt and not idle and what != "no_token":
            sub.append(f"Next: {channel_ref(nxt, bold=False)} {until_span(nxt['at'], now)}")
        more = n["due"] - (1 if nxt and nxt["at"] <= now else 0)  # due now, besides the next one
        if more > 0 and not idle and not n["stopped_at"]:
            sub.append(f"{plural(more, 'more feed')} due now")
        lines = []
        for job in running:
            if job.get("lead"):
                # The head's own progress, under it.
                lines.insert(0, self.job_line({**job, "text": ""}, now).replace(
                    "<span class=\"job-text\"></span> ", ""))
            else:
                lines.append(self.job_line({**job, "text": "Also: " + job["text"]}, now))
        recent = [r for r in jobs["recent"] if now - r["at"] < 3600]
        if recent and not running:
            last_job = recent[0]
            text = (f"<span class=\"bad\">{esc(_short(last_job['error']))}</span>" if last_job.get("error")
                    else esc(last_job["text"]))
            sub.append(f"{text} {since_span(last_job['at'], now)}")
        html = ("<span class=\"dot\" aria-hidden=\"true\"></span><div class=\"now-text\">"
                f"<div class=\"now-head\">{head}</div>"
                + "".join(lines) +
                f"<div class=\"now-sub\">{' · '.join(sub) or '&nbsp;'}</div></div>")
        return tone, html

    # pages without the dashboard

    def login(self, error: str | None = None) -> str:
        body = (
            f"<div class=\"panel lone\">{BRAND}"
            f"{flash_html(('bad', error)) if error else ''}"
            "<form method=\"post\" action=\"login\" class=\"stack\">"
            "<label>Password<input type=\"password\" name=\"password\" autocomplete=\"current-password\" "
            "required autofocus></label>"
            "<button>Log in</button></form></div>")
        return self.document("Log in · Media coordinator", body, nav=None, main_class="center")

    def setup(self, error: str | None = None) -> str:
        body = (
            f"<div class=\"panel lone\">{BRAND}"
            "<h1>Set up the coordinator</h1>"
            "<p>Choose a password for this page, and paste TubeArchivist's API token. "
            "Whoever opens this page first sets the password, so do it now.</p>"
            f"{flash_html(('bad', error)) if error else ''}"
            "<form method=\"post\" action=\"setup\" class=\"stack\">"
            f"<label>Password<input type=\"password\" name=\"password\" autocomplete=\"new-password\" "
            f"minlength=\"{MIN_PASSWORD}\" required autofocus></label>"
            f"<label>Repeat it<input type=\"password\" name=\"password2\" autocomplete=\"new-password\" "
            f"minlength=\"{MIN_PASSWORD}\" required></label>"
            "<label>TubeArchivist API token<input type=\"password\" name=\"token\" autocomplete=\"off\" "
            "spellcheck=\"false\"></label>"
            "<p class=\"hint\">It's on TubeArchivist's Settings → Application page, under Integrations, and it "
            "has to be an admin's. It's checked with TubeArchivist before it's saved. You can also add it later "
            "in Settings.</p>"
            "<button>Save and start</button></form></div>")
        return self.document("Set up · Media coordinator", body, nav=None, main_class="center")

    def settings(self, flash: tuple[str, str] | None = None) -> str:
        auth = self.auth
        ta = self.watcher.summary()["ta"]
        source = auth.token_source()
        hint = auth.token_hint()
        if source == "page":
            token_state = f"Saved here{', ending in ' + hint if hint else ''}."
        elif source == "env":
            token_state = (f"From TA_TOKEN in the environment{', ending in ' + hint if hint else ''}. "
                           "A token saved here takes its place.")
        else:
            token_state = "Not set yet. The watcher waits until it has one."
        if ta.get("ok"):
            answer = f"<span class=\"ok\">TubeArchivist {esc(ta.get('version') or '')} takes it.</span>"
        elif ta.get("error") and source:
            answer = f"<span class=\"bad\">{esc(ta['error'])}</span>"
        else:
            answer = ""

        if auth.password_source() == "env":
            password = ("<p>Set by <code>WEB_PASSWORD</code> in the environment. Take it out of the "
                        "environment to set one here.</p>")
        else:
            password = (
                "<form method=\"post\" action=\"settings/password\" class=\"stack\">"
                "<label>Current password<input type=\"password\" name=\"current\" "
                "autocomplete=\"current-password\" required></label>"
                f"<label>New password<input type=\"password\" name=\"password\" autocomplete=\"new-password\" "
                f"minlength=\"{MIN_PASSWORD}\" required></label>"
                f"<label>Repeat it<input type=\"password\" name=\"password2\" autocomplete=\"new-password\" "
                f"minlength=\"{MIN_PASSWORD}\" required></label>"
                "<button>Change password</button></form>"
                "<p class=\"hint\">Changing it logs out every other browser. Forgot it? Start the container once "
                "with <code>RESET_PASSWORD=true</code>, then open this page to choose a new one.</p>")

        body = (
            "<section class=\"narrow\">"
            f"{flash_html(flash)}"
            "<div class=\"panel\"><h2>TubeArchivist token</h2>"
            f"<p>{esc(token_state)} {answer}</p>"
            "<form method=\"post\" action=\"settings/token\" class=\"stack\">"
            "<label>New token<input type=\"password\" name=\"token\" autocomplete=\"off\" spellcheck=\"false\" "
            "required></label><button>Check and save</button></form>"
            "<p class=\"hint\">On TubeArchivist's Settings → Application page, under Integrations. It has to be an "
            "admin's, as only admins may add to the download queue. "
            f"The watcher reaches TubeArchivist at <code>{esc(self.cfg.ta_url)}</code> (<code>TA_URL</code>).</p></div>"
            + self.connection_panels() +
            f"<div class=\"panel\"><h2>Password</h2>{password}</div>"
            "<div class=\"panel\"><h2>Log out</h2>"
            "<form method=\"post\" action=\"logout\"><button class=\"quiet\">Log out of this browser</button></form>"
            "</div></section>")
        return self.document("Settings · Media coordinator", body, self.subnav())

    def progress_panel(self) -> str:
        hub = self.services.progress
        if hub is None:
            return ""
        mode = hub.mode()
        labels = {"off": ("Off", "Saves from the apps are kept, and nothing is written anywhere."),
                  "log": ("Log only", "Every write the coordinator would make is listed below, and none is made. "
                                      "The apps keep writing themselves."),
                  "on": ("On", "The coordinator writes places and watched marks to TubeArchivist, Jellyfin and "
                               "the archiver, and the apps stop writing them themselves.")}
        choices = "".join(
            f"<label class=\"check\"><input type=\"radio\" name=\"mode\" value=\"{key}\" "
            f"{'checked' if key == mode else ''}> <span><b>{label}</b>: {esc(text)}</span></label>"
            for key, (label, text) in labels.items())
        now = self.watcher.now()
        rows = hub.store.writes(40)
        targets = {"tubearchivist": "TubeArchivist", "jellyfin": "Jellyfin", "archiver": "The archiver"}

        def row_html(r) -> str:
            when = f"<span class=\"muted\">{esc(ago(r['at'], now))}</span> "
            if r["target"] == "save":
                return (f"<li class=\"save\">{when}<b>Save</b> <code>{esc(r['key'])}</code> from "
                        f"{esc(r['what'])}</li>")
            return (f"<li class=\"write\">{when}→ {esc(targets.get(r['target'], r['target']))} "
                    f"<code>{esc(r['key'])}</code>: {esc(r['what'])}"
                    + (" <em class=\"muted\">(not made: log only)</em>" if r["mode"] == "log" else "")
                    + (f" <span class=\"bad\">{esc(r['result'])}</span>" if r["result"] and r["result"] != "ok" else "")
                    + "</li>")

        if rows:
            written = ("<h3>Latest saves and writes</h3><p class=\"hint\">Each save that came in, and under it "
                       "(→) what the coordinator wrote, or would have, from it. Saves that moved less than 10 "
                       "seconds within a minute aren't listed. Newest last.</p>"
                       f"<ul class=\"plain writes\">{''.join(row_html(r) for r in reversed(rows))}</ul>")
        else:
            written = "<p class=\"hint\">No saves yet.</p>"
        plugin = hub.plugin_sync()
        if plugin["state"] == "on":
            plugin_html = ("<p class=\"warn\"><b>The TubeArchivist plugin in Jellyfin still copies progress</b> ("
                           + esc(", ".join(plugin["directions"])) + "). Turn its playback sync off before switching "
                           "to On (Jellyfin's Dashboard, Plugins, TubeArchivistMetadata), or the two will race and "
                           "Jellyfin's 90% rule comes back through it.</p>")
        elif plugin["state"] == "off":
            plugin_html = "<p class=\"hint\">The TubeArchivist plugin in Jellyfin doesn't copy progress: ready for On.</p>"
        elif plugin["state"] == "absent":
            plugin_html = ""
        else:
            plugin_html = ("<p class=\"hint\">When switching to On, also turn off the TubeArchivist plugin's playback "
                           "sync in Jellyfin (Dashboard, Plugins, TubeArchivistMetadata), so the two don't race. "
                           f"The coordinator can't check it: {esc(plugin.get('why') or 'unknown')}.</p>")
        rule = hub.watched_rule()
        where = {"saved": f"set {('by ' + rule['device'] + ' ') if rule['device'] else ''}"
                          f"{('on ' + rule['updated'][:10]) if rule['updated'] else ''}".strip(),
                 "default": "the archive's default, until the archiver has been read"}[rule["source"]]
        rule_html = (
            "<h3>When a TubeArchivist video counts as watched</h3>"
            "<form method=\"post\" action=\"settings/watched\" class=\"stack\">"
            f"<label>Seconds left <input type=\"number\" name=\"left_seconds\" min=\"0\" max=\"3600\" step=\"1\" "
            f"value=\"{rule['left_seconds']:g}\"></label>"
            f"<label>Or, for a shorter video, the last <input type=\"number\" name=\"short_percent\" min=\"0\" "
            f"max=\"50\" step=\"0.5\" value=\"{rule['short_percent']:g}\"> % of it</label>"
            "<button>Save</button></form>"
            f"<p class=\"hint\">Now: watched with {rule['left_seconds']:.0f} seconds or less left, or the last "
            f"{rule['short_percent']:g}% of something shorter ({esc(where)}). 0 means within a second of the end. "
            "The coordinator's own rule, which the apps can change too; it started as the archive's. JRWI "
            "episodes keep the archive's rule, and Jellyfin's own movies and episodes too "
            f"({hub.watched_left():.0f} seconds now).</p>")
        until = time.time()
        _, summary = compare(self.db, until - 7 * 86400, until)

        def counts(part: dict) -> str:
            order = ["same", "place differs", "watched differs", "can't compare", "only coordinator", "only apps"]
            listed = [f"{part[k]:,} {k}" for k in order if part.get(k)]
            return ", ".join(listed) if listed else "none yet"

        devices = ", ".join(summary["devices"]) or "no app yet"
        compared = (
            "<h3>Compared with the apps</h3>"
            f"<p>Last 7 days: {summary['coordinator_writes']:,} coordinator writes, {summary['app_writes']:,} "
            f"app writes ({esc(devices)}), over {summary['items']:,} items.</p>"
            "<ul class=\"plain\">"
            f"<li><b>Where each item was left:</b> {esc(counts(summary['final']))}.</li>"
            f"<li><b>Write by write:</b> {esc(counts(summary['pair']))}; {summary['only coordinator']:,} only the "
            f"coordinator's, {summary['only apps']:,} only the apps' "
            f"({summary['small move']:,} more were small moves the coordinator leaves for a minute).</li>"
            f"<li><b>Jellyfin changed during an app's session:</b> {summary['jellyfin_changed']:,} "
            "(read back from Jellyfin after the session; each is put back once writes are on).</li></ul>"
            "<p class=\"hint\">The apps report their own writes once they have their phase 3 versions. "
            "Places within 15 seconds count as the same; TubeArchivist's place is compared as saved, not as "
            "held back.</p>"
            "<p><a class=\"button quiet\" href=\"progress/compare.csv?days=7\" download>Download the last 7 days</a> "
            "<a class=\"button quiet\" href=\"progress/compare.csv?days=30\" download>All 30 days</a></p>")
        return ("<div class=\"panel\"><h2>Progress</h2>"
                "<form method=\"post\" action=\"settings/progress\" class=\"stack\">"
                f"<fieldset><legend>Writing to the other servers</legend>{choices}</fieldset>"
                "<button>Save</button></form>" + plugin_html + rule_html + compared + written + "</div>")

    def links_panel(self) -> str:
        linker = self.services.links
        if linker is None:
            return ""
        counts = linker.index.counts()

        def line(name, part, read, error, reading, connected, text):
            if not connected:
                return f"<li>{name}: not connected</li>"
            if reading:
                return f"<li>{name}: reading now…</li>"
            when = f"read {esc(ago(read, self.watcher.now()))}" if read else "not read yet"
            bad = f" <span class=\"bad\">{esc(error)}</span>" if error else ""
            return f"<li>{name}: {text}, {when}.{bad}</li>"

        jf, jr = counts["jellyfin"], counts["jrwi"]
        jf_state, jr_state = linker.state["jellyfin"], linker.state["jrwi"]
        items = (
            line("Jellyfin", jf, jf["read"], jf_state["error"], jf_state["reading"],
                 bool(self.services.connections.jellyfin()),
                 f"{plural(jf['tubearchivist'], 'TubeArchivist video')} and {plural(jf['jrwi'], 'archived JRWI video')}")
            + line("The archiver", jr, jr["read"], jr_state["error"], jr_state["reading"],
                   bool(self.services.connections.archiver()),
                   f"{plural(jr['posts'], 'post')}, {jr['youtube']:,} of them with a YouTube video"))
        return ("<div class=\"panel\"><h2>Links</h2>"
                "<p>What each video is on the other servers, for the apps (<code>/api/links</code>).</p>"
                f"<ul class=\"plain\">{items}</ul>"
                "<form method=\"post\" action=\"settings/links\"><button class=\"quiet\">Read both again"
                "</button></form><p class=\"hint\">Read whole every 6 hours, and kept up to date between "
                "from Jellyfin's live connection and the archiver's events.</p></div>")

    def connection_panels(self) -> str:
        services = self.services
        conns = services.connections
        parts = []

        # Jellyfin
        jf = conns.jellyfin()
        state = services.jellyfin.state if services.jellyfin else {}
        if jf:
            live = ("<span class=\"ok\">live connection open</span>" if state.get("connected") else
                    f"<span class=\"bad\">{esc(state.get('error') or 'connecting…')}</span>")
            now_text = (f"<p>Signed in as <b>{esc(jf['user_name'] or '?')}</b> at <code>{esc(jf['url'])}</code>"
                        f"{' (Jellyfin ' + esc(state['server']) + ')' if state.get('server') else ''}: {live}.</p>"
                        "<form method=\"post\" action=\"settings/jellyfin/signout\"><button class=\"quiet\">"
                        "Sign out</button></form>")
        else:
            now_text = "<p>Not signed in. New items in Jellyfin aren't followed.</p>"
        parts.append(
            "<div class=\"panel\"><h2>Jellyfin</h2>" + now_text +
            "<form method=\"post\" action=\"settings/jellyfin\" class=\"stack\">"
            f"<label>Address<input type=\"text\" name=\"url\" value=\"{esc(conns.jellyfin_url() or '')}\" "
            "placeholder=\"http://jellyfin:8096\" spellcheck=\"false\" required></label>"
            "<label>User name<input type=\"text\" name=\"username\" autocomplete=\"off\" required></label>"
            "<label>Password<input type=\"password\" name=\"password\" autocomplete=\"off\"></label>"
            "<button>Sign in</button></form>"
            "<p class=\"hint\">The coordinator signs in as this user and keeps only the session's token, not the "
            "password; Jellyfin lists it under Devices as <i>media-coordinator</i>. A user's session is needed, "
            "as Jellyfin tells only users' sessions about new items.</p></div>")

        # the archiver
        ar = conns.archiver()
        astate = services.archiver.state if services.archiver else {}
        if ar:
            if astate.get("ok"):
                features = astate.get("features") or []
                missing = [f for f in ("ta_seen", "event_ids", "files_changed") if f not in features]
                status = (f"<span class=\"ok\">archiver {esc(astate.get('version') or '')} takes the token</span>"
                          + (f"; it doesn't have {esc(', '.join(missing))} yet" if missing else ""))
            elif astate.get("error"):
                status = f"<span class=\"bad\">{esc(astate['error'])}</span>"
            else:
                status = "checking…"
            now_text = (f"<p>At <code>{esc(ar['url'])}</code>: {status}.</p>"
                        "<form method=\"post\" action=\"settings/archiver/forget\"><button class=\"quiet\">"
                        "Forget the token</button></form>")
        else:
            now_text = "<p>Not set. The archiver isn't told of TubeArchivist downloads.</p>"
        parts.append(
            "<div class=\"panel\"><h2>JRWI archiver</h2>" + now_text +
            "<form method=\"post\" action=\"settings/archiver\" class=\"stack\">"
            f"<label>Address<input type=\"text\" name=\"url\" value=\"{esc(conns.archiver_url() or '')}\" "
            "placeholder=\"http://jrwi-archiver:8090\" spellcheck=\"false\" required></label>"
            "<label>The coordinator's token<input type=\"password\" name=\"token\" autocomplete=\"off\" "
            "spellcheck=\"false\" placeholder=\"leave empty to keep the saved one\"></label>"
            "<label>Where Jellyfin sees the archiver's Jellyfin folder<input type=\"text\" name=\"media_path\" "
            f"value=\"{esc(conns.media_path() or '')}\" placeholder=\"/media/jrwi/videos\" spellcheck=\"false\"></label>"
            "<button>Check and save</button></form>"
            "<p class=\"hint\">Make the token on the archiver's Settings page, as its second token, for the "
            "coordinator. The folder is the archiver's <code>JRWI_MEDIA</code> as Jellyfin's container mounts it; "
            "with it, files the archiver changes are rescanned in Jellyfin at once.</p></div>")

        # ntfy
        nt = conns.ntfy()
        nstate = services.ntfy.state if services.ntfy else {}
        types = conns.ntfy_types()
        checks = "".join(
            f"<label class=\"check\"><input type=\"checkbox\" name=\"type_{key}\" "
            f"{'checked' if key in types else ''}> {esc(label)}</label>" for key, label in NTFY_TYPES.items())
        if nt:
            sent = (f" <span class=\"bad\">{esc(nstate['error'])}</span>" if nstate.get("error") else "")
            now_text = (f"<p>Sending to <code>{esc(nt['url'])}</code>"
                        f"{' with an access token' if nt['token'] else ''}.{sent}</p>"
                        "<form method=\"post\" action=\"settings/ntfy/test\"><button class=\"quiet\">"
                        "Send a test</button></form>")
        else:
            now_text = ("<p>Off: no topic address. Apps hear of events on the stream while they run; a topic here "
                        "reaches anything subscribed to it.</p>")
        parts.append(
            "<div class=\"panel\"><h2>Notifications (ntfy)</h2>" + now_text +
            "<form method=\"post\" action=\"settings/ntfy\" class=\"stack\">"
            f"<label>Topic address<input type=\"text\" name=\"url\" value=\"{esc(nt['url'] if nt else '')}\" "
            "placeholder=\"https://ntfy.sh/a-long-random-topic\" spellcheck=\"false\"></label>"
            "<label>Access token<input type=\"password\" name=\"token\" autocomplete=\"off\" "
            "placeholder=\"optional; leave empty to keep the saved one\"></label>"
            f"<fieldset><legend>Send when</legend>{checks}</fieldset>"
            "<button>Save</button></form>"
            "<p class=\"hint\">Anyone who knows a topic on ntfy.sh can read it, so pick a long random name, "
            "or use your own ntfy server with an access token. Empty the address to turn notifications off.</p>"
            "<p class=\"hint\">These are only for a plain ntfy topic. What reaches the phone through UnifiedPush "
            "is chosen in the app itself (Tubedroid's Settings, Media coordinator).</p></div>")
        parts.append(self.progress_panel())
        parts.append(self.links_panel())
        parts.append(self.lists_panel())
        parts.append(self.server_panel())
        parts.append(self.reindex_panel())
        parts.append(self.seen_panel())
        parts.append(self.vpn_panel())
        parts.append(self.feeds_vpn_panel())
        parts.append(self.youtube_panel())
        parts.append(self.subscribers_panel())
        parts.append(self.account_panel())
        return "".join(parts)

    def server_panel(self) -> str:
        store = self.services.server_settings
        if store is None:
            return ""
        current = store.current(self.cfg)
        rows = []
        for spec in SERVER_SPECS:
            value = current[spec.field]
            source = store.sources.get(spec.field, "default")
            whence = {"compose": "from the compose file", "saved": "set here", "default": "the default"}[source]
            if spec.field in store.pending:
                whence = "<span class=\"warn\">saved, used after a restart</span>"
            hint = f"<span class=\"hint\">{esc(spec.hint)} " if spec.hint else "<span class=\"hint\">"
            hint += f"<code>{spec.env}</code>, {whence}{'' if spec.live else '; read at start'}</span>"
            if spec.kind == "bool":
                checked = " checked" if value == "true" else ""
                field = (f"<label class=\"check\"><input type=\"checkbox\" name=\"{spec.field}\"{checked}> "
                         f"{esc(spec.label)}</label>")
            elif spec.kind == "choice":
                options = "".join(f"<option value=\"{v}\"{' selected' if v == value else ''}>{esc(t)}</option>"
                                  for v, t in spec.choices)
                field = f"<label>{esc(spec.label)}<select name=\"{spec.field}\">{options}</select></label>"
            elif spec.kind == "url":
                field = (f"<label>{esc(spec.label)}<input name=\"{spec.field}\" value=\"{esc(value)}\" "
                         f"autocomplete=\"off\"{' required' if spec.field == 'ta_url' else ''}></label>")
            else:
                step = "1" if spec.kind == "whole" else "any"
                field = (f"<label>{esc(spec.label)}<input type=\"number\" name=\"{spec.field}\" "
                         f"value=\"{esc(value)}\" min=\"{spec.low:g}\" max=\"{spec.high:g}\" step=\"{step}\" "
                         "style=\"width:8em\"></label>")
            rows.append(f"<div class=\"setting\">{field}{hint}</div>")
        restart = ""
        if self.services.restart is not None:
            restart = ("<form method=\"post\" action=\"actions/restart\" "
                       "onsubmit=\"return confirm('Restart the coordinator now?')\">"
                       "<button class=\"quiet\">Restart the coordinator</button></form>")
        waiting = (f"<p class=\"warn\">{plural(len(store.pending), 'setting')} saved for the next start.</p>"
                   if store.pending else "")
        return ("<div class=\"panel\"><h2>Coordinator settings</h2>"
                "<p>These were the compose file's. A value changed here is kept; a value changed in the compose "
                "file is taken at the next start. Those read at start are used once the coordinator restarts.</p>"
                f"{waiting}<form method=\"post\" action=\"settings/server\" class=\"stack\">{''.join(rows)}"
                "<button>Save</button></form>" + restart +
                "<p class=\"hint\">The rest stay in the compose file: the container's own (<code>WEB_PORT</code>, "
                "<code>DATA_DIR</code>, <code>PUID</code>, <code>PGID</code>, <code>TZ</code>) and secrets. Restarting "
                "needs Docker to start the container again, as <code>restart: unless-stopped</code> does.</p></div>")

    def youtube_panel(self) -> str:
        on_youtube = self.services.on_youtube
        if on_youtube is None:
            return ""
        now = time.time()
        on = on_youtube.on()
        lines = []
        if on:
            summary = on_youtube.summary()
            last = summary["last"]
            if last and last.get("error"):
                again = f" Tried again {until_span(summary['retry_at'], now)}." if summary["retry_at"] else ""
                lines.append(f"<p class=\"bad\">{esc(last['error'])} ({esc(ago(last['at'], now))}).{again}</p>")
            if not summary["read"]:
                lines.append("<p>No channel read yet. The feed reader starts within about half a minute, one "
                             "channel every 15 to 30 seconds.</p>")
            else:
                extra = [f"{summary['none']} without a count"] if summary["none"] else []
                extra += [f"{summary['unavailable']} not shown by YouTube"] if summary["unavailable"] else []
                when = f", the last {esc(ago(last['at'], now))}" if last and not last.get("error") else ""
                lines.append(f"<p>{summary['read']} of {plural(summary['channels'], 'channel')} read{when}: "
                             f"{plural(summary['counts'], 'subscriber count')}"
                             f"{', ' + ', '.join(extra) if extra else ''}.</p>")
                if summary["none"] >= 5 and not summary["counts"]:
                    lines.append("<p class=\"bad\">None of them shows a count, so YouTube has probably changed its "
                                 "pages. TubeArchivist's counts are used meanwhile.</p>")
            lines.append("<form method=\"post\" action=\"settings/youtube/read\">"
                         "<input type=\"hidden\" name=\"go\" value=\"1\"><button>Read every channel again now</button>"
                         "</form>")
        else:
            lines.append("<p>Off, so subscriber counts are TubeArchivist's own.</p>")
        return ("<div class=\"panel\"><h2>Channels on YouTube</h2>" + "".join(lines) +
                "<form method=\"post\" action=\"settings/youtube\">"
                f"<input type=\"hidden\" name=\"on\" value=\"{'no' if on else 'yes'}\">"
                f"<button class=\"quiet\">Turn {'off' if on else 'on'}</button></form>"
                "<p class=\"hint\">The feed reader reads every channel's page once a day, spread over the day, for "
                "its subscribers and number of videos, and once a week its total views, join date and country. "
                "It asks as youtube.com's own pages do, without a key or an account, through its own way out. "
                "YouTube doesn't document this, so it can stop working when YouTube changes it. When a read is "
                "refused, the next waits an hour, and longer each time after that.</p></div>")

    def subscribers_panel(self) -> str:
        watch = self.services.subscribers
        if watch is None:
            return ""
        now = time.time()
        tries = watch.tries()
        rows = []
        for r in watch.retries()[:10]:
            name = esc(r["name"] or r["channel_id"])
            if r["state"] == "waiting":
                state = f"reindex {r['tries']} of {max(tries, r['tries'])} asked {since_span(r['asked'], now)}"
            elif r["state"] == "fixed":
                state = (f"<span class=\"ok\">{(r['after'] or 0):,} subscribers again</span> after "
                         f"{plural(r['tries'], 'reindex', 'reindexes')}, {since_span(r['updated'], now)}")
            else:
                state = (f"<span class=\"bad\">still 0 after {plural(r['tries'], 'reindex', 'reindexes')}</span>, "
                         f"{since_span(r['updated'], now)}")
            rows.append(f"<li><b>{name}</b> <span class=\"muted\">(was {r['before']:,})</span>: {state}</li>")
        listed = f"<ul class=\"plain\">{''.join(rows)}</ul>" if rows else ""
        error = f"<p class=\"bad\">{esc(watch.state['error'])}</p>" if watch.state["error"] else ""
        return ("<div class=\"panel\"><h2>Channels that lose their subscribers</h2>"
                "<p>When a reindex leaves a channel that had more than 10,000 subscribers with 0, YouTube most "
                "likely gave TubeArchivist no count. The coordinator asks TubeArchivist to reindex the channel "
                "again after each reindex that still gives 0, up to this many times. 0 turns it off.</p>"
                "<form method=\"post\" action=\"settings/subscribers\" class=\"row\">"
                f"<label>Reindexes at most <input type=\"number\" name=\"tries\" min=\"0\" max=\"20\" "
                f"value=\"{tries}\" style=\"width:5em\"></label><button>Save</button></form>"
                f"{listed}{error}<p class=\"hint\">TubeArchivist's channels are read every 15 minutes; a reindex "
                "that hasn't happened 6 hours after it was asked counts as a try.</p></div>")

    def vpn_panel(self) -> str:
        return self.gluetun_panel(self.services.vpn, "gluetun", "TubeArchivist's VPN (gluetun)", "http://gluetun:8000",
                                  "New servers when YouTube blocks TubeArchivist", "",
                                  "When YouTube's bot detection stops a TubeArchivist task, or a download fails "
                                  "with HTTP 403, the coordinator has gluetun reconnect, which picks a server at random from what "
                                  "its settings allow, then starts TubeArchivist's download queue again (with the 403 downloads "
                                  "first). The number above is how many times it does that for one spell of blocks; 0 means "
                                  "never by itself. A spell ends when something downloads again, or after 6 hours without a "
                                  "block. The key is from the role in gluetun's <code>/gluetun/auth/config.toml</code>, which "
                                  "needs <code>GET /v1/vpn/status</code>, <code>PUT /v1/vpn/status</code> and "
                                  "<code>GET /v1/publicip/ip</code>. Empty the address to forget gluetun.")

    def feeds_vpn_panel(self) -> str:
        """(0.33.0)"""
        return self.gluetun_panel(self.services.feeds_vpn, "feeds-gluetun", "The feed reader's VPN (gluetun)",
                                  "http://feeds-vpn:8000", "New servers when YouTube turns the feed reader away",
                                  "leave empty to use the key of TubeArchivist's" if self.services.connections.gluetun() else "",
                                  "For a feed reader behind a gluetun of its own. When YouTube turns it away (bot detection, or "
                                  "HTTP 429 or 403, for three feeds or two videos in a row, or one channel's page), the "
                                  "coordinator has that gluetun reconnect and asks again at once. The number above is how many "
                                  "times it does that for one spell; 0 means never by itself. A spell ends 6 hours after its "
                                  "last new server, or once it has worked again for 10 minutes. It tries again if it "
                                  "lands on TubeArchivist's address. For feeds, HTTP 503 counts too, but only when they still get it "
                                  "after a pause of 10 minutes, as it can also be YouTube's own trouble. A feed's 404 or 500 doesn't count: YouTube gives "
                                  "those to everyone at times. This gluetun needs the same role in its "
                                  "<code>/gluetun/auth/config.toml</code> as TubeArchivist's. Empty the address to forget it.")

    def gluetun_panel(self, vpn, form: str, title: str, example: str, attempts: str, no_key: str, hint: str) -> str:
        if vpn is None:
            return ""
        settings = vpn.settings()
        now = time.time()
        lines = []
        if settings:
            client = Gluetun(settings["url"], settings["key"], timeout=3)
            if vpn.state["switching"]:
                lines.append("<p>Picking a new server now.</p>")
            else:
                try:
                    status = client.status()
                    address = client.public_ip()
                    where = ", ".join(p for p in (address.get("city"), address.get("country")) if p)
                    lines.append(f"<p>The VPN is <b>{esc(status or 'unknown')}</b>, on "
                                 f"<b>{esc(address.get('public_ip') or 'an unknown address')}</b>"
                                 f"{(' in ' + esc(where)) if where else ''}.</p>")
                except GluetunError as err:
                    lines.append(f"<p class=\"bad\">{esc(str(err))}</p>")
            history = vpn.history()
            if history:
                last = history[0]
                lines.append(f"<p>Last new server: {esc(last.get('at', '')[:16].replace('T', ' '))} UTC, "
                             f"{esc(last.get('why') or '')} ({esc(last.get('by') or '')}), "
                             f"{esc((last.get('from') or {}).get('public_ip') or '?')} to "
                             f"{esc((last.get('to') or {}).get('public_ip') or '?')}"
                             f"{' (the same address)' if last.get('same_address') else ''}.</p>")
            spell = vpn.spell()
            if spell and spell.get("used"):
                lines.append(f"<p>Switches for the current blocks: {spell['used']} of {vpn.attempts()} "
                             f"(since {esc(ago(spell.get('started'), now))}).</p>")
            if vpn.state["error"]:
                lines.append(f"<p class=\"bad\">{esc(vpn.state['error'])}</p>")
            lines.append(f"<form method=\"post\" action=\"settings/{form}/switch\">"
                         "<input type=\"hidden\" name=\"go\" value=\"1\"><button>Pick a new VPN server</button></form>")
        else:
            lines.append("<p>Not set up.</p>")
        return (f"<div class=\"panel\"><h2>{title}</h2>" + "".join(lines) +
                f"<form method=\"post\" action=\"settings/{form}\" class=\"stack\">"
                f"<label>Control server address<input type=\"text\" name=\"url\" "
                f"value=\"{esc((settings or {}).get('url') or '')}\" placeholder=\"{example}\" "
                "spellcheck=\"false\"></label>"
                "<label>API key<input type=\"password\" name=\"key\" autocomplete=\"off\" spellcheck=\"false\" "
                f"placeholder=\"{'leave empty to keep the saved one' if settings else no_key}\"></label>"
                f"<label>{attempts} <input type=\"number\" name=\"attempts\" "
                f"min=\"0\" max=\"10\" value=\"{vpn.attempts()}\"></label>"
                "<button>Check and save</button></form>"
                f"<p class=\"hint\">{hint}</p></div>")

    def seen_panel(self) -> str:
        seen = self.services.seen
        if seen is None:
            return ""
        now = time.time()
        counts = seen.channels()
        indexed = seen.indexed()
        since = seen.since()
        opened = seen.db.one("SELECT COUNT(*) AS n FROM seen_videos")["n"]
        line = (f"{plural(counts['unseen'], 'unseen video')} in {plural(len(counts['channels']), 'channel')}, "
                f"{plural(opened, 'video')} opened on a device. ")
        line += f"Counted {esc(ago(indexed, now))}." if indexed else "Not counted yet."
        if seen.state["error"]:
            line += f" <span class=\"bad\">{esc(seen.state['error'])}</span>"
        return ("<div class=\"panel\"><h2>Seen videos</h2>"
                "<p>A video counts as seen once its page has been opened in an app on any device. Playing it or "
                "marking it watched doesn't count. Everything downloaded before "
                f"<b>{esc(time.strftime('%Y-%m-%d %H:%M', time.localtime(since)))}</b> counts as seen.</p>"
                f"<p>{line}</p>"
                "<form method=\"post\" action=\"settings/seen\"><input type=\"hidden\" name=\"mark_all\" value=\"1\">"
                "<button>Mark everything seen</button></form>"
                "<p class=\"hint\">Starts over from now: every video already downloaded counts as seen, and "
                "the apps' channel badges go back to nothing new.</p></div>")

    def reindex_panel(self) -> str:
        reindex = self.services.reindex
        if reindex is None:
            return ""
        settings = reindex.settings()
        now = time.time()
        after_on = " checked" if settings["after_hours"] else ""
        daily_on = " checked" if settings["daily_at"] else ""
        hours = settings["after_hours"] or 6
        daily = settings["daily_at"] or "23:30"
        state = reindex.state
        line = ""
        if state["last"]:
            line = (f"Last found new ones {esc(ago(state['last']['at'], now))}: "
                    f"{plural(state['last']['after'] + state['last']['daily'], 'video')}.")
        if settings["daily_last"]:
            line += f" The last daily run was for {esc(time.strftime('%Y-%m-%d %H:%M', time.localtime(settings['daily_last'])))}."
        if state["error"]:
            line += f" <span class=\"bad\">{esc(state['error'])}</span>"
        listed = reindex.on_the_list()
        went = ""
        if listed["done"] or listed["left"]:
            went = (f"<p>Reindexed in the last 7 days: <b>{listed['done']}</b>. "
                    f"Still on the list: <b>{len(listed['left'])}</b>.</p>")
        if listed["left"]:
            rows = []
            titles = has_table(reindex.db, "channel_videos")
            for job in listed["left"][:50]:
                row = reindex.db.one("SELECT title FROM channel_videos WHERE youtube_id=?", (job["youtube_id"],)) \
                    if titles else None
                asked = f"asked {ago(job['asked'], now)}" if job["asked"] else "not asked yet"
                rows.append(f"<li>{esc(_short((row['title'] if row else None) or job['youtube_id']))} ({esc(asked)})</li>")
            more = f"<li>and {len(listed['left']) - 50} more</li>" if len(listed["left"]) > 50 else ""
            went += f"<details><summary>What's on the list</summary><ul>{''.join(rows)}{more}</ul></details>"
        return ("<div class=\"panel\"><h2>Reindex new downloads</h2>"
                "<p>YouTube's details of a new video often change in its first hours (title, thumbnail, "
                "chapters, SponsorBlock). These ask TubeArchivist to reindex its new downloads, as its own pages do.</p>"
                "<form method=\"post\" action=\"settings/reindex\" class=\"stack\">"
                f"<label class=\"check\"><input type=\"checkbox\" name=\"after_on\"{after_on}> Each video "
                f"<input type=\"number\" name=\"after_hours\" min=\"1\" max=\"336\" value=\"{hours}\" "
                "style=\"width:5em\"> hours after it's downloaded</label>"
                f"<label class=\"check\"><input type=\"checkbox\" name=\"daily_on\"{daily_on}> Every day at "
                f"<input type=\"time\" name=\"daily_at\" value=\"{esc(daily)}\">, every video downloaded since "
                "the last run</label>"
                "<button>Save</button></form>" + went +
                "<p class=\"hint\">A video stays on the list until TubeArchivist has reindexed it. If YouTube's bot "
                "detection stops that, it goes along the next time a reindex is asked for. The first takes only downloads from "
                "when it's turned on, so the library already there isn't reindexed. The daily run's first covers the 24 hours before it; the time is the "
                f"coordinator's own (its <code>TZ</code>). {line}</p></div>")

    def account_panel(self) -> str:
        account = self.services.account
        if account is None:
            return ""
        now = time.time()
        fields = []
        labels = {"tubearchivist": "TubeArchivist", "archiver": "JRWI archiver", "jellyfin": "Jellyfin"}
        for name in ("tubearchivist", "archiver", "jellyfin"):
            url, source = account.server_address(name)
            held = url if source == "set" else ""
            hint = f"from the set-up: {url}" if source == "from_setup" else "not given to apps"
            fields.append(f"<label>{labels[name]} <input name=\"{name}\" value=\"{esc(held)}\" "
                          f"placeholder=\"{esc(hint)}\" autocomplete=\"off\"></label>")
        settings = account.settings()
        shown = len(settings["settings"])
        places = account.sessions()
        state = account.bridge_state
        bridge = []
        if state["read"]:
            bridge.append(f"read {esc(ago(state['read'], now))}")
        if state["wrote"]:
            bridge.append(f"written {esc(ago(state['wrote'], now))}")
        line = ", ".join(bridge) or "not read yet"
        if state["error"]:
            line += f" <span class=\"bad\">{esc(state['error'])}</span>"
        checked = " checked" if account.bridge_on() else ""
        return ("<div class=\"panel\"><h2>Account</h2>"
                f"<p>{plural(shown, 'shared setting')} and {plural(len(places), 'playlist place')} kept for the apps.</p>"
                "<form method=\"post\" action=\"settings/account\"><p><b>Addresses for a new device.</b> "
                "Where the apps reach each server, handed to a device that connects to the coordinator so it "
                "needn't type them; never a token. Left empty, an address from the set-up is given only when it "
                "has a dotted name or an IP address.</p>" + "".join(fields) +
                f"<label class=\"check\"><input type=\"checkbox\" name=\"bridge\"{checked}> Keep Jellyfin's copy "
                "of the playlist places in step, for an app that still keeps them there</label>"
                "<button>Save</button></form>"
                f"<p class=\"hint\">Jellyfin's copy: {line}.</p>"
                "<form method=\"post\" action=\"settings/account/playlists\"><button class=\"quiet\">Read "
                "Jellyfin's playlist places now</button></form></div>")

    def removed_line(self, now: float) -> str:
        """(0.31.0) What YouTube said of the videos TubeArchivist marks as removed."""
        found = self.services.removed_checks.summary()
        if not found["marked"]:
            return ""
        counts = found["counts"]
        said = [text for text in (
            f"{counts.get('removed', 0) + counts.get('account_terminated', 0)} gone",
            f"{counts.get('private', 0)} private" if counts.get("private") else "",
            f"{counts.get('members_only', 0)} for members only, which the apps list apart" if counts.get("members_only") else "",
            f"{found['available']} still there, so not on the apps' list" if found["available"] else "",
            f"{found['checking']} still to be checked" if found["checking"] else "") if text]
        line = f"<br>By the coordinator's own check: {', '.join(said)}."
        last = found["last"] or {}
        if last.get("error"):
            again = f" Tried again {until_span(found['retry_at'], now)}." if found["retry_at"] else ""
            line += f" <span class=\"bad\">{esc(last['error'])} ({esc(ago(last['at'], now))}).{again}</span>"
        elif found["checking"] and now - (last.get("at") or 0) > 1800:
            line += " The feed reader does the checking, from version 0.31.0."
        return line

    def lists_panel(self) -> str:
        lists = self.services.lists
        if lists is None:
            return ""
        now = time.time()
        if not self.watcher.ta.has_token():
            return ("<div class=\"panel\"><h2>Lists</h2><p>Kept once the coordinator has a TubeArchivist token."
                    "</p></div>")
        read = self.db.get_meta("removed_read")
        state = lists.state["removed"]
        count = (self.db.one("SELECT COUNT(*) AS n FROM removed_videos") or {"n": 0})["n"]
        if state["reading"]:
            removed = "<span class=\"ok\">reading now…</span>"
        elif read:
            removed = f"{plural(count, 'video')} marked so in TubeArchivist, read whole {esc(ago(float(read), now))}"
        else:
            removed = "not read yet"
        if state["error"]:
            removed += f" <span class=\"bad\">{esc(state['error'])}</span>"
        if self.services.removed_checks is not None:
            removed += self.removed_line(now)
        wl = lists.watch_later()
        if wl["checked"] is None:
            later = "not read yet"
        elif wl["playlist_id"] is None:
            later = "no custom playlist named Watch Later in TubeArchivist"
        else:
            later = (f"{plural(wl['total'], 'video')}, {wl['unwatched']:,} not watched, "
                     f"read {esc(ago(float(self.db.get_meta('watch_later_read') or 0), now))}")
        if lists.state["watch_later"]["error"]:
            later += f" <span class=\"bad\">{esc(lists.state['watch_later']['error'])}</span>"
        sizes_read = self.db.get_meta("channel_sizes_read")
        if lists.state["sizes"]["reading"]:
            sizes = "<span class=\"ok\">reading now…</span>"
        elif sizes_read:
            totals = lists.channel_sizes()["total"]
            channels = (self.db.one("SELECT COUNT(*) AS n FROM channel_sizes") or {"n": 0})["n"]
            sizes = (f"{plural(channels, 'channel')}, {totals['media_size'] / 1e9:,.1f} GB in "
                     f"{plural(totals['videos'], 'video')}, read {esc(ago(float(sizes_read), now))}")
        else:
            sizes = "not read yet"
        if lists.state["sizes"]["error"]:
            sizes += f" <span class=\"bad\">{esc(lists.state['sizes']['error'])}</span>"
        topics = ""
        if self.services.topics is not None:
            counted = self.services.topics.counts()
            topics = (f"<li><b>Topics:</b> {plural(counted['topics'], 'topic')}, "
                      f"{plural(counted['unsorted'], 'video')} in Unsorted, "
                      f"{plural(counted['listed'], 'channel')} on the Channels tab</li>")
        return ("<div class=\"panel\"><h2>Lists</h2>"
                "<p>Kept for the apps' pages (<code>/api/removed</code>, <code>/api/watch-later</code>, "
                "<code>/api/channels/featured</code>, <code>/api/channels/sizes</code>).</p>"
                f"<ul class=\"plain\"><li><b>Removed from YouTube:</b> {removed}</li>"
                f"<li><b>Watch Later:</b> {later}</li>"
                f"<li><b>Channel sizes:</b> {sizes}</li>{topics}</ul>"
                "<form method=\"post\" action=\"settings/lists\"><button class=\"quiet\">Read them again"
                "</button></form>"
                + ("<form method=\"post\" action=\"settings/lists\"><input type=\"hidden\" name=\"check\" value=\"1\">"
                   "<button class=\"quiet\">Check every removed video on YouTube again</button></form>"
                   if self.services.removed_checks is not None else "")
                + "<p class=\"hint\">TubeArchivist marks a video as removed after almost any error from YouTube, so the "
                "feed reader asks YouTube itself, and again a day later. The apps' list, and the notification, have "
                "only what isn't there any more, or is private. Videos for a channel's members only aren't counted with "
                "those: the apps can list them apart, and they're asked about again every week. TubeArchivist's "
                "marks are looked at every 15 minutes, and read whole when they change and once a day. Watch Later is read "
                "every minute while an app holds the stream, else every 10 minutes. Channel sizes are read whole every "
                "6 hours and 10 minutes after a download.</p></div>")

    def subnav(self) -> str:
        return ("<a class=\"button quiet\" href=\"./\">Back to the coordinator</a>"
                "<a class=\"button quiet\" href=\"devices\">Devices</a>"
                "<a class=\"button quiet\" href=\"settings\">Settings</a>")

    # the Devices page

    def devices_page(self, flash: tuple[str, str] | None = None, new_token: tuple[str, str, str] | None = None) -> str:
        now = time.time()
        parts = ["<section class=\"narrow\">", flash_html(flash)]
        if new_token:
            name, kind, token = new_token
            where = ("Put it in the app's Settings, under Coordinator." if kind == "app" else
                     "Give it to the feed reader as <code>FEEDS_TOKEN</code>.")
            parts.append(
                "<div class=\"panel token-once\"><h2>Token for " + esc(name) + "</h2>"
                "<p>Shown only now: it isn't kept, so copy it before leaving this page. " + where + "</p>"
                f"<p><code class=\"token\">{esc(token)}</code></p></div>")
        waiting = self.devices.waiting_requests()
        if waiting:
            rows = "".join(
                "<li class=\"pair\"><div><span><b>" + esc(row["name"]) + "</b> asks to be allowed</span>"
                f"<span class=\"muted\">from {esc(row['address'] or 'an unknown address')}, {esc(ago(row['created'], now))}</span>"
                f"<span>Code <code class=\"code\">{esc(row['code'])}</code>. Allow it only if its log shows the same code.</span></div>"
                "<div class=\"actions\">"
                f"<form method=\"post\" action=\"devices/allow/{esc(row['code'])}\"><button>Allow</button></form>"
                f"<form method=\"post\" action=\"devices/deny/{esc(row['code'])}\"><button class=\"quiet\">Turn down</button></form>"
                "</div></li>" for row in waiting)
            parts.append(f"<div class=\"panel\"><h2>Waiting to be allowed</h2><ul class=\"plain\">{rows}</ul></div>")
        listed = self.devices.listed()
        pushed = self.services.push.registrations.devices_with_push() if self.services.push else set()
        held = self.services.holdings.counts() if self.services.holdings else {}

        def holds(device_id: int) -> str:
            count = held.get(device_id)
            if not count:
                return ""
            said = f", said {esc(ago(count['at'], now))}" if count["at"] else ""
            return (f"<span class=\"muted\">holds {plural(count['jrwi'], 'JRWI download')}, "
                    f"{plural(count['youtube'], 'TubeArchivist video')}, {plural(count['jellyfin'], 'Jellyfin item')}"
                    f"{said}</span>")
        configs = self.services.client_configs.by_folder() if self.services.client_configs else {}

        def saved(entries: list[dict]) -> str:
            """The newest configuration of each app, with a link to it."""
            newest: dict[str, list[dict]] = {}
            for entry in entries:
                newest.setdefault(entry["app"], []).append(entry)
            return "".join(
                f"<span class=\"muted\">{esc(app)}'s settings saved {esc(ago(parse_iso(kept[0]['saved']), now))}, "
                f"{len(kept)} kept. <a href=\"devices/configs/{esc(kept[0]['id'])}\" download>Download the newest</a></span>"
                for app, kept in sorted(newest.items()))

        def forget(folder: str) -> str:
            return ("<details class=\"take-back\"><summary class=\"button quiet\">Delete its saved settings</summary>"
                    f"<form method=\"post\" action=\"devices/forget-configs/{esc(folder)}\">"
                    "<p>Every saved copy of this device's app settings is deleted from the server.</p>"
                    "<button class=\"danger\">Delete them</button></form></details>")
        if listed:
            rows = "".join(
                "<li class=\"device\"><div><b>" + esc(row["name"]) + "</b>"
                f"<span class=\"chip\">{'Feed reader' if row['kind'] == 'feeds' else 'App'}</span>"
                + ("<span class=\"chip\">Push</span>" if row["id"] in pushed else "") +
                f"<span class=\"muted\">made {esc(ago(row['created'], now))}; "
                + (f"last used {esc(ago(row['last_used'], now))} from {esc(row['last_address'] or '?')}"
                   if row["last_used"] else "not used yet") + "</span>" + holds(row["id"])
                + saved(configs.get(folder_name(row["name"], row["id"]), [])) + "</div>"
                "<details class=\"take-back\"><summary class=\"button quiet\">Take back</summary>"
                f"<form method=\"post\" action=\"devices/revoke/{row['id']}\">"
                "<p>Its token stops working at once, and can't be given back.</p>"
                "<button class=\"danger\">Take back its token</button></form></details>"
                + (forget(folder_name(row["name"], row["id"])) if folder_name(row["name"], row["id"]) in configs else "")
                + "</li>" for row in listed)
            parts.append(f"<div class=\"panel\"><h2>Devices</h2><ul class=\"plain\">{rows}</ul></div>")
        else:
            parts.append("<div class=\"panel\"><h2>Devices</h2><p>None yet.</p></div>")
        here = {folder_name(row["name"], row["id"]) for row in listed}
        gone = "".join(
            f"<li class=\"device\"><div><b>{esc(entries[0]['device'] or folder)}</b>{saved(entries)}</div>{forget(folder)}</li>"
            for folder, entries in configs.items() if folder not in here)
        if gone:
            parts.append("<div class=\"panel\"><h2>Saved settings of devices no longer here</h2>"
                         f"<ul class=\"plain\">{gone}</ul></div>")
        kinds = "".join(f"<option value=\"{kind}\">{'App' if kind == 'app' else 'Feed reader'}</option>" for kind in KINDS)
        parts.append(
            "<div class=\"panel\"><h2>Add a device</h2>"
            "<form method=\"post\" action=\"devices/add\" class=\"stack\">"
            "<label>Name<input type=\"text\" name=\"name\" maxlength=\"40\" required placeholder=\"Pixel, Desktop\"></label>"
            f"<label>Kind<select name=\"kind\">{kinds}</select></label>"
            "<button>Make a token</button></form>"
            "<p class=\"hint\">Apps (Tubedroid, Winchivist) use an App token. The feed reader needs no token "
            "made here: started with <code>ROLE=feeds</code>, it asks to be allowed above.</p></div>"
            "</section>")
        return self.document("Devices · Media coordinator", "".join(parts), self.subnav())

    def main(self) -> str:
        s = self.watcher.summary()
        return self.status(s) + self.videos(s) + self.channels(s) + self.log(s)

    # status cards

    def status(self, s: dict) -> str:
        now = s["now"]
        ta = s["ta"]
        if s["no_token"]:
            ta_body = "<b class=\"warn\">No token yet</b><span><a href=\"settings\">Add it in Settings</a></span>"
        elif ta["ok"]:
            ta_body = f"<b class=\"ok\">Connected</b><span>TubeArchivist {esc(ta['version'] or '')}</span>"
        elif ta["ok"] is None:
            ta_body = "<b>Connecting</b><span>&nbsp;</span>"
        else:
            ta_body = f"<b class=\"bad\">Can't reach it</b><span>{esc(ta['error'])}</span>"

        watching = f"<b>{plural(s['channels'], 'channel')}</b><span>{plural(s['feeds'], 'feed')}"
        if s["feeds_failing"]:
            why = "; ".join(f"{n} × {_short(error or 'no reason', 60)}" for error, n in s["feed_errors"])
            watching += f" · <em class=\"warn\">{s['feeds_failing']} failing</em> ({esc(why)})"
        if s["feeds_starting"]:
            watching += f" · {s['feeds_starting']} not read yet"
        watching += "</span>"

        poll = (f"<b>Every {s['poll_minutes']:g} min</b>"
                + ("<span class=\"warn\">slower for some hours, as YouTube turned feeds away</span>" if s["poll_slowed"] else
                   f"<span>channels read from TubeArchivist {esc(ago(s['last_sync'], now))}</span>"))
        if s["last_sync_error"]:
            poll = f"<b>Every {s['poll_minutes']:g} min</b><span class=\"bad\">{esc(s['last_sync_error'])}</span>"

        if s["autostart_setting"] == "ta":
            auto = f"<b>{'Start at once' if s['autostart'] else 'Queue only'}</b><span>as TubeArchivist's own setting says</span>"
        elif s["autostart"]:
            auto = "<b>Start at once</b><span>new videos go to the front of the queue</span>"
        else:
            auto = "<b>Queue only</b><span>TubeArchivist starts them when it's told to</span>"

        reader = s["reader"]
        if reader["seen"] is None:
            reader_body = "<b class=\"warn\">Not yet</b><span><a href=\"devices\">Devices</a></span>"
        elif reader["ok"]:
            reader_body = f"<b class=\"ok\">In touch</b><span>last asked {esc(ago(reader['seen'], now))}</span>"
        else:
            reader_body = f"<b class=\"bad\">Quiet</b><span>last asked {esc(ago(reader['seen'], now))}</span>"

        conns = self.services.connections
        if not conns.jellyfin():
            jf_body = "<b>Not signed in</b><span><a href=\"settings\">Settings</a></span>"
        elif self.services.jellyfin and self.services.jellyfin.state.get("connected"):
            jf_body = "<b class=\"ok\">Live</b><span>new items are announced</span>"
        else:
            error = (self.services.jellyfin.state.get("error") if self.services.jellyfin else None) or "connecting"
            jf_body = f"<b class=\"bad\">Not connected</b><span>{esc(_short(error, 60))}</span>"
        astate = self.services.archiver.state if self.services.archiver else {}
        if not conns.archiver():
            ar_body = "<b>Not set</b><span><a href=\"settings\">Settings</a></span>"
        elif astate.get("ok"):
            ar_body = f"<b class=\"ok\">Connected</b><span>archiver {esc(astate.get('version') or '')}</span>"
        elif astate.get("ok") is False:
            ar_body = f"<b class=\"bad\">Unreachable</b><span>{esc(_short(astate.get('error') or '', 60))}</span>"
        else:
            ar_body = "<b>Checking</b><span></span>"

        cards = [("TubeArchivist", ta_body), ("Watching", watching), ("Feeds", poll),
                 ("Downloads", auto), ("Feed reader", reader_body), ("Jellyfin", jf_body), ("Archiver", ar_body)]
        html = "<section class=\"cards\">" + "".join(
            f"<div class=\"card\"><h3>{esc(title)}</h3>{body}</div>" for title, body in cards) + "</section>"

        notes = []
        waiting = self.devices.waiting_requests()
        if waiting:
            codes = ", ".join(row["code"] for row in waiting)
            notes.append(f"<p class=\"note warn\">A feed reader asks to be allowed (code {esc(codes)}): "
                         "see the <a href=\"devices\">Devices</a> page.</p>")
        if s["too_many_feeds"]:
            notes.append("<p class=\"note warn\">There are more feeds than fit in one round at a second apart, "
                         "so each is read less often than POLL_MINUTES says. Raise POLL_MINUTES to match.</p>")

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
            after, uploaded = found_after(row["published"], row["first_seen"])
            # Thumbnails come from TubeArchivist, so only once the video is in its library.
            after_html = f"<span class=\"after\" title={quoteattr(uploaded)}>{esc(after)}</span>" if after else ""
            picture = (f"<img src=\"thumb/{esc(video_id)}.jpg\" alt=\"\" loading=\"lazy\">"
                       if status in ("downloaded", "already") else "")
            took = ""
            if status == "downloaded" and row["done_at"]:
                took = f" · downloaded {clock(row['done_at'], now)}"
            items.append(
                "<li class=\"video\">"
                f"<a class=\"thumb\" href=\"{esc(watch)}\">{picture}</a>"
                "<div class=\"what\">"
                f"<a class=\"title\" href=\"{esc(watch)}\">{esc(row['title'] or video_id)}</a>"
                f"<span class=\"meta\">{esc(row['channel_name'] or row['channel_id'] or '')} · found "
                f"<time title=\"{esc(time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(row['first_seen'])))}\">"
                f"{esc(clock(row['first_seen'], now))}</time>"
                f"{after_html}"
                f"{esc(took)}"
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
            " (SELECT MIN(baseline) FROM feeds f WHERE f.channel_id=c.channel_id) AS baseline "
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
                    state = f"<span class=\"ok\">OK</span><small>read {esc(ago(row['last_ok'], now))}</small>"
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

class Handler(ApiMixin, BaseHTTPRequestHandler):
    server_version = f"media-coordinator/{VERSION}"
    sys_version = ""
    page: Page
    cfg: Config
    watcher: Watcher
    auth: Auth
    failures: dict = defaultdict(deque)
    flashes: dict = {}
    lock = threading.Lock()
    streams: "Streams"
    app_streams: "Streams"
    devices: Devices
    events: Events
    new_tokens: dict = {}

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):  # the browser went away mid-answer
            pass

    def log_message(self, format, *args):  # noqa: A002 - the base class's name
        line = format % args
        if "/api/search?" in line:       # what's searched for isn't kept, in the log neither (0.28.0)
            line = "a search"
        log.debug("%s %s", self.address_string(), line)

    def finish(self):
        try:
            super().finish()
        finally:
            self.page.db.close()

    # answers

    def send(self, status: int, body: bytes, content_type: str, extra: dict | None = None,
             cache: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        if cache is None:
            cache = ("no-store" if not content_type.startswith(("text/css", "text/javascript", "image/"))
                     else "max-age=300")
        self.send_header("Cache-Control", cache)
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_text(self, status: int, text: str) -> None:
        self.send(status, text.encode(), "text/plain; charset=utf-8")

    def send_html(self, html: str, status: int = 200) -> None:
        self.send(status, html.encode(), "text/html; charset=utf-8")

    def relative(self, target: str) -> str:
        """`target` ("", "login", "settings") as an address relative to this one, so a proxy's sub-path works."""
        depth = urlparse(self.path).path.count("/") - 1
        return ("../" * depth or "./") + target

    def redirect(self, target: str, cookie: str | None = None) -> None:
        extra = {"Location": self.relative(target)}
        if cookie:
            extra["Set-Cookie"] = cookie
        self.send(303, b"", "text/plain; charset=utf-8", extra)

    # log-ins

    def session_id(self) -> str | None:
        try:
            cookie = SimpleCookie(self.headers.get("Cookie") or "")
        except CookieError:
            return None
        morsel = cookie.get(COOKIE)
        return morsel.value if morsel else None

    def logged_in(self) -> bool:
        return self.auth.session_valid(self.session_id())

    def cookie(self, session_id: str) -> str:
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        return f"{COOKIE}={session_id}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_SECONDS}{secure}"

    def cleared_cookie(self) -> str:
        return f"{COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"

    def too_many_tries(self) -> bool:
        now = time.monotonic()
        with self.lock:
            tries = self.failures[self.client_address[0]]
            while tries and now - tries[0] > 900:
                tries.popleft()
            return len(tries) >= 10

    def note_failure(self) -> None:
        with self.lock:
            self.failures[self.client_address[0]].append(time.monotonic())

    def set_flash(self, session_id: str | None, tone: str, text: str) -> None:
        if session_id:
            with self.lock:
                self.flashes[session_id] = (tone, text)

    def take_flash(self) -> tuple[str, str] | None:
        session_id = self.session_id()
        with self.lock:
            return self.flashes.pop(session_id, None) if session_id else None

    def same_origin(self) -> bool:
        """Refuse changes sent by a page on another site (other services on the same box count)."""
        source = self.headers.get("Origin") or self.headers.get("Referer")
        if not source:
            return True
        if source == "null":
            return False
        hosts = {self.headers.get("Host"), self.headers.get("X-Forwarded-Host")}
        return urlparse(source).netloc in hosts

    def read_chunked(self, limit: int) -> bytes:
        """A body sent in chunks (no Content-Length), as some proxies send it."""
        out = b""
        while len(out) <= limit:
            line = self.rfile.readline(65537).split(b";")[0].strip()
            try:
                size = int(line or b"0", 16)
            except ValueError:
                break
            if size == 0:
                while self.rfile.readline(65537).strip():
                    pass
                break
            if size > limit - len(out) + 1:
                break   # past the limit: not read into memory (0.18.1)
            out += self.rfile.read(size)
            self.rfile.readline(3)
        return out[:limit]

    def read_form(self) -> dict[str, str]:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            raw = self.read_chunked(65536)
        else:
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 65536)
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""   # a negative length would read to the end
        try:
            fields = parse_qs(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=20)
        except (UnicodeDecodeError, ValueError):
            return {}
        return {key: values[0] for key, values in fields.items()}

    # routes

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/restarting":
            self.send_html(self.page.document(
                "Restarting · Media coordinator",
                "<div class=\"panel lone\"><h1>Restarting</h1><p>The coordinator stops and Docker starts it again, "
                "which takes a few seconds. This page goes back to Settings once it's up.</p>"
                "<p id=\"restarting\" class=\"muted\">Waiting for it…</p></div>",
                nav=None, main_class="center"))
            return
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
        if path.startswith("/api/") and path != "/api/status":
            self.api_get(path)
            return
        if path == "/setup":
            if self.auth.needs_setup():
                self.send_html(self.page.setup())
            else:
                self.redirect("")
            return
        if path == "/login":
            if self.auth.needs_setup():
                self.redirect("setup")
            elif self.logged_in():
                self.redirect("")
            else:
                self.send_html(self.page.login())
            return
        if not self.logged_in():
            if path in ("/partial", "/api/status", "/now", "/events") or path.startswith("/thumb/"):
                self.send_text(401, "Log in first")
            else:
                self.redirect("setup" if self.auth.needs_setup() else "login")
            return
        if path == "/":
            self.send_html(self.page.dashboard(self.take_flash()))
        elif path == "/partial":
            self.send_html(self.page.main())
        elif path.startswith("/thumb/") and path.endswith(".jpg"):
            self.send_thumb(path[len("/thumb/"):-len(".jpg")])
        elif path == "/now":
            self.send(200, json.dumps(self.page.now_payload()).encode(), "application/json")
        elif path == "/events":
            self.stream_now()
        elif path == "/settings":
            self.send_html(self.page.settings(self.take_flash()))
        elif path == "/progress/compare.csv" and self.page.services.progress is not None:
            try:
                days = min(max(int(self.query().get("days") or 7), 1), 30)
            except ValueError:
                days = 7
            until = time.time()
            rows, _ = compare(self.page.db, until - days * 86400, until)
            stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
            data = to_csv(rows)
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="progress-compare-{stamp}.csv"')
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        elif path.startswith("/devices/configs/") and self.page.services.client_configs is not None:
            found = self.page.services.client_configs.raw(path[len("/devices/configs/"):])
            if found is None:
                self.send_text(404, "No such configuration")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{found[0]}"')
            self.send_header("Content-Length", str(len(found[1])))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(found[1])
        elif path == "/devices":
            session_id = self.session_id()
            with self.lock:
                new_token = self.new_tokens.pop(session_id, None)
            self.send_html(self.page.devices_page(self.take_flash(), new_token))
        elif path == "/api/status":
            self.send(200, json.dumps(self.page.status_json()).encode(), "application/json")
        else:
            self.send_text(404, "Not found")

    def send_thumb(self, video_id: str) -> None:
        """A downloaded video's thumbnail, from TubeArchivist with the watcher's token.

        Only for videos the watcher found that are in TubeArchivist's library, so the browser
        never asks YouTube, and this can't be used to read anything else from TubeArchivist."""
        if not youtube.VIDEO_ID.fullmatch(video_id) or not self.page.db.one(
                f"SELECT 1 FROM videos WHERE video_id=? AND status IN ({THUMB_STATUSES})", (video_id,)):
            self.send_text(404, "Not found")
            return
        try:
            found = self.watcher.ta.thumbnail(video_id)
        except (TAError, TAUnreachable) as err:
            log.debug("No thumbnail for %s: %s", video_id, err)
            self.send(502, b"", "text/plain; charset=utf-8", cache="no-store")
            return
        if found is None:  # TubeArchivist has no file for it: the page shows an empty box
            self.send(404, b"", "text/plain; charset=utf-8", cache="private, max-age=600")
            return
        data, content_type = found
        self.send(200, data, content_type, cache="private, max-age=86400")

    def stream_now(self) -> None:
        """Server-sent events: the bar's contents each time the watcher moves on to something else."""
        if self.command == "HEAD" or not self.streams.enter():
            # Refused when too many are open: the page then asks /now every few seconds instead.
            self.send_text(200 if self.command == "HEAD" else 503, "")
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")  # nginx and the like: pass it on as it comes
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(b"retry: 3000\n\n")
            session_id = self.session_id()
            started = checked = time.monotonic()
            seen = -1
            while True:
                seen = self.watcher.wait_for_change(seen, STREAM_HEARTBEAT)
                if self.watcher.stopping.is_set() or time.monotonic() - started > STREAM_LIFETIME:
                    break
                if time.monotonic() - checked > STREAM_HEARTBEAT:
                    if not self.auth.session_valid(session_id):  # logged out meanwhile
                        break
                    checked = time.monotonic()
                payload = json.dumps(self.page.now_payload(), separators=(",", ":"))
                self.wfile.write(f"data: {payload}\n\n".encode())
                time.sleep(0.2)  # a burst of changes goes out as one
        except OSError:  # the page was closed or reloaded
            pass
        finally:
            self.streams.leave()

    def do_PUT(self):
        self.api_write("PUT")

    def do_DELETE(self):
        self.api_write("DELETE")

    def do_PATCH(self):
        self.api_write("PATCH")

    def api_write(self, method: str) -> None:
        path = urlparse(self.path).path
        if not path.startswith("/api/"):
            self.send_text(405, "Not allowed")
        elif not self.same_origin():
            self.api_error(403, "other_site", "Refused: sent from another site")
        elif path == "/api/push":
            self.api_push(method)
        elif path == "/api/progress" and method == "PUT":
            device = self.api_device("app")
            if device is not None:
                self.api_progress_put(device)
        elif path == "/api/client-configs" and method == "PUT":
            device = self.api_device("app")
            if device is not None:
                self.api_client_configs("PUT", None, device)
        elif SEGMENT_PATH.fullmatch(path) and method in ("PUT", "DELETE"):
            device = self.api_device("app")
            if device is not None:
                self.api_segment_change(method, *SEGMENT_PATH.fullmatch(path).groups(), device)
        elif path == "/api/watched-rule" and method == "PUT":
            device = self.api_device("app")
            if device is not None:
                self.api_watched_rule("PUT", device)
        elif path == "/api/holdings" and method == "PUT":
            device = self.api_device("app")
            if device is not None:
                self.api_holdings(path, "PUT", device)
        elif method == "DELETE" and PLAYLIST_PATH.fullmatch(path):
            device = self.api_device("app")
            if device is not None:
                self.api_playlist_change(PLAYLIST_PATH.fullmatch(path).group(1), "delete", device)
        elif path.startswith("/api/topics/"):
            device = self.api_device("app")
            if device is not None:
                self.api_topics_change(method, path, device)
        elif (path == "/api/settings" and method == "PATCH") or \
                (path.startswith("/api/playlist-sessions/") and method == "PUT"):
            device = self.api_device("app")
            if device is not None:
                self.api_account_write(path, device)
        else:
            self.api_error(404, "not_found", "No such endpoint")

    def do_POST(self):
        path = urlparse(self.path).path
        if not self.same_origin():
            if path.startswith("/api/"):
                self.api_error(403, "other_site", "Refused: sent from another site")
            else:
                self.send_text(403, "Refused: sent from another site")
            return
        if path.startswith("/api/"):
            self.api_post(path)
            return
        form = self.read_form()
        if path == "/setup":
            self.post_setup(form)
            return
        if path == "/login":
            self.post_login(form)
            return
        if not self.logged_in():
            self.send_text(401, "Log in first")
            return
        session_id = self.session_id()
        if path == "/logout":
            self.auth.end_session(session_id)
            self.redirect("login", self.cleared_cookie())
            return
        if path == "/settings/token":
            self.post_token(form, session_id)
            return
        if path == "/settings/password":
            self.post_password(form, session_id)
            return
        if path.startswith("/settings/") and path[len("/settings/"):].split("/")[0] in ("jellyfin", "archiver", "ntfy",
                                                                                     "links", "progress", "lists",
                                                                                     "account", "account/playlists",
                                                                                     "reindex", "subscribers", "seen", "watched", "gluetun",
                                                                                     "feeds-gluetun",
                                                                                     "youtube",
                                                                                     "server"):
            self.post_connection(path[len("/settings/"):], form, session_id)
            return
        if path.startswith("/devices/"):
            self.post_devices(path, form, session_id)
            return
        if path == "/actions/restart":
            if self.page.services.restart is None:
                self.send_text(404, "Not found")
                return
            self.redirect("restarting")
            threading.Timer(0.5, self.page.services.restart).start()
            return
        if path == "/actions/check":
            if not self.watcher.stopped_at:              # a page from before it was stopped
                self.watcher.request_check()
        elif path == "/actions/stop":
            self.watcher.stop_reading()
        elif path == "/actions/start":
            self.watcher.start_reading()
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
            self.redirect("")

    def post_devices(self, path: str, form: dict, session_id: str | None) -> None:
        action, _, arg = path[len("/devices/"):].partition("/")
        if action == "add":
            kind = form.get("kind") if form.get("kind") in KINDS else "app"
            device_id, token = self.devices.create(form.get("name", ""), kind)
            name = self.devices.get(device_id)["name"]
            with self.lock:
                self.new_tokens[session_id] = (name, kind, token)
            self.watcher.say("info", f"New device token made on the Devices page: {name}")
        elif action == "revoke" and arg.isdigit():
            row = self.devices.get(int(arg))
            if row and self.devices.revoke(int(arg)):
                self.set_flash(session_id, "ok", f"{row['name']}'s token is taken back.")
                self.watcher.say("info", f"Device token taken back: {row['name']}")
        elif action == "forget-configs" and self.page.services.client_configs is not None:
            count = self.page.services.client_configs.delete(arg)
            if count:
                self.set_flash(session_id, "ok", f"Deleted {plural(count, 'configuration')}.")
                self.watcher.say("info", f"Deleted {plural(count, 'configuration')} of an app on the Devices page")
        elif action in ("allow", "deny"):
            name = self.devices.answer_pairing(arg, allow=action == "allow")
            if action == "allow" and name:
                self.set_flash(session_id, "ok", f"{name} is allowed. It picks up its token within a few seconds.")
                self.watcher.say("info", f"Feed reader allowed on the Devices page: {name}")
            elif action == "allow":
                self.set_flash(session_id, "bad", "That request ran out. The feed reader asks again with a new code.")
        else:
            self.send_text(404, "Not found")
            return
        self.redirect("devices")

    def post_setup(self, form: dict) -> None:
        if not self.auth.needs_setup():
            self.redirect("")
            return
        password, again = form.get("password", ""), form.get("password2", "")
        token = form.get("token", "").strip()
        problem = new_password_problem(password, again)
        if problem:
            self.send_html(self.page.setup(problem), 400)
            return
        message = None
        if token:
            tone, message, saveable = check_token(self.cfg, token)
            if not saveable:
                self.send_html(self.page.setup(message), 400)
                return
        self.auth.set_password(password)
        session_id = self.auth.new_session()
        if token:
            self.auth.set_token(token)
            self.watcher.token_changed()
            self.set_flash(session_id, tone, f"Set up. {message}")
        else:
            self.set_flash(session_id, "warn", "Set up. Add TubeArchivist's API token in Settings to start watching.")
        self.watcher.say("info", "Set up: password chosen on the page")
        self.redirect("", self.cookie(session_id))

    def post_login(self, form: dict) -> None:
        if self.auth.needs_setup():
            self.redirect("setup")
            return
        if self.too_many_tries():
            self.send_html(self.page.login("Too many wrong passwords. Try again in 15 minutes."), 429)
            return
        if not self.auth.check_password(form.get("password", "")):
            self.note_failure()
            self.send_html(self.page.login("That's not the password."), 401)
            return
        self.redirect("", self.cookie(self.auth.new_session()))

    def post_connection(self, what: str, form: dict, session_id: str | None) -> None:
        conns = self.page.services.connections
        services = self.page.services
        flash = None
        if not form and what in ("jellyfin", "archiver", "ntfy", "progress", "account", "reindex", "subscribers",
                                 "server", "seen", "watched", "gluetun", "gluetun/switch", "youtube", "youtube/read",
                                 "feeds-gluetun", "feeds-gluetun/switch"):
            # Nothing arrived (a body the coordinator couldn't read): saving would empty these settings.
            self.set_flash(session_id, "bad", "The form arrived empty, so nothing was changed. Reload the page "
                                              "and try again.")
            self.redirect("settings")
            return
        if what == "jellyfin":
            url = form.get("url", "").strip().rstrip("/")
            if not re.match(r"^https?://[^\s/]+", url):
                flash = ("bad", "The address should start with http:// or https://")
            else:
                try:
                    answer = Jellyfin(url, None, conns.device_id()).sign_in(form.get("username", "").strip(),
                                                                           form.get("password", ""))
                    conns.set_jellyfin(url, answer["token"], answer["user_id"], answer["user_name"])
                    flash = ("ok", f"Signed in to Jellyfin as {answer['user_name']}.")
                    self.watcher.say("info", f"Signed in to Jellyfin as {answer['user_name']} on the Settings page")
                except JellyfinError as err:
                    flash = ("bad", str(err))
        elif what == "jellyfin/signout":
            conns.clear_jellyfin()
            flash = ("ok", "Signed out of Jellyfin. Its session stays listed under Devices in Jellyfin until removed there.")
        elif what == "archiver":
            url = form.get("url", "").strip().rstrip("/")
            token = form.get("token", "").strip() or (conns.archiver() or {}).get("token")
            media_path = form.get("media_path", "").strip()
            if not re.match(r"^https?://[^\s/]+", url):
                flash = ("bad", "The address should start with http:// or https://")
            elif not token:
                flash = ("bad", "Paste the token made for the coordinator on the archiver's Settings page.")
            elif media_path and not media_path.startswith("/"):
                flash = ("bad", "The folder should be a full path, starting with /")
            else:
                try:
                    ping = Archiver(url, token).check_token()
                    conns.set_archiver(url, token)
                    conns.set_media_path(media_path or None)
                    if services.archiver:
                        services.archiver.poke()
                    flash = ("ok", f"Saved: archiver {ping.get('version') or ''} takes the token.")
                except ArchiverUnauthorized:
                    flash = ("bad", "The archiver doesn't accept that token. Make one for the coordinator on its Settings page.")
                except ArchiverError as err:
                    flash = ("bad", str(err))
        elif what == "archiver/forget":
            conns.clear_archiver()
            flash = ("ok", "The archiver's token is forgotten. Take it back on the archiver's Settings page too.")
        elif what == "ntfy":
            url = form.get("url", "").strip()
            types = [key for key in NTFY_TYPES if form.get(f"type_{key}")]
            token = form.get("token", "").strip()
            try:
                if url:
                    split_topic(url)
                conns.set_ntfy(url or None, token or None, types, keep_token=not token and bool(url))
                flash = ("ok", "Saved." if url else
                         "Saved. There's no topic address, so nothing is sent to ntfy until one is set; the "
                         "choices are kept for then.")
            except NtfyError as err:
                flash = ("bad", str(err).capitalize() + ".")
        elif what == "progress":
            if services.progress is None:
                flash = ("bad", "Progress isn't running.")
            elif form.get("mode") not in ("off", "log", "on"):
                flash = ("bad", "Choose one.")
            else:
                services.progress.set_mode(form["mode"])
                self.watcher.say("info", f"Progress writes set to {form['mode']} on the Settings page")
                flash = ("ok", {"off": "Progress writes are off.", "log": "Writes are listed, not made.",
                                "on": "The coordinator now writes progress."}[form["mode"]])
                if form["mode"] == "on":
                    plugin = services.progress.plugin_sync(fresh=True)
                    if plugin["state"] == "on":
                        flash = ("bad", "The coordinator now writes progress, and the TubeArchivist plugin in "
                                        "Jellyfin still copies it too. Turn the plugin's playback sync off now "
                                        "(Jellyfin's Dashboard, Plugins, TubeArchivistMetadata).")
                    elif plugin["state"] == "unknown":
                        flash = ("ok", "The coordinator now writes progress. Turn off the TubeArchivist plugin's "
                                       "playback sync in Jellyfin too (Dashboard, Plugins, TubeArchivistMetadata).")
        elif what == "account":
            if services.account is None:
                flash = ("bad", "The account's settings aren't kept.")
            else:
                bad = [name for name in ("tubearchivist", "archiver", "jellyfin")
                       if form.get(name, "").strip() and not re.match(r"^https?://[^\s/]+", form.get(name, "").strip())]
                if bad:
                    flash = ("bad", "Each address should start with http:// or https://")
                else:
                    for name in ("tubearchivist", "archiver", "jellyfin"):
                        services.account.set_server_address(name, form.get(name, "").strip() or None)
                    services.account.set_bridge(form.get("bridge") == "on")
                    flash = ("ok", "Saved.")
        elif what == "account/playlists":
            if services.account is None or services.account.jellyfin() is None:
                flash = ("bad", "Sign in to Jellyfin first.")
            else:
                changed = services.account.sync_jellyfin(write=services.account.bridge_on())
                error = services.account.bridge_state["error"]
                flash = ("bad", error) if error else ("ok", f"Read Jellyfin's playlist places: {plural(changed, 'change')}.")
        elif what == "server":
            store = services.server_settings
            if store is None:
                flash = ("bad", "These settings aren't kept here.")
            else:
                try:
                    cfg, now_live, waiting = store.save(self.cfg, form)
                    self.watcher.notify(revised=True)
                    said = []
                    if now_live:
                        said.append("in use now: " + ", ".join(now_live))
                    if waiting:
                        said.append("used after a restart: " + ", ".join(waiting))
                    flash = ("ok", ("Saved; " + "; ".join(said) + ".") if said else "Nothing changed.")
                except ValueError as err:
                    flash = ("bad", f"Nothing saved. {err}.")
        elif what == "subscribers":
            if services.subscribers is None:
                flash = ("bad", "The subscriber watch isn't running.")
            else:
                try:
                    tries = int(form.get("tries", "").strip() or "x")
                    services.subscribers.set_tries(tries)
                    flash = ("ok", f"Saved: up to {plural(tries, 'reindex', 'reindexes')} each." if tries
                             else "Saved: off.")
                except ValueError:
                    flash = ("bad", "The tries should be a whole number from 0 to 20.")
        elif what in ("youtube", "youtube/read"):
            on_youtube = services.on_youtube
            if on_youtube is None:
                flash = ("bad", "This coordinator can't read channels' pages.")
            elif what == "youtube/read":
                on_youtube.read_now()
                flash = ("ok", "The feed reader reads every channel again, one every 15 to 30 seconds.")
            else:
                on_youtube.turn(form.get("on") == "yes")
                flash = ("ok", "Saved: channels' pages are read once a day." if on_youtube.on() else
                         "Saved: channels' pages aren't read any more. Counts already read are used for 3 days.")
        elif what in ("gluetun", "feeds-gluetun"):
            vpn, save = ((services.vpn, services.connections.set_gluetun) if what == "gluetun" else
                         (services.feeds_vpn, services.connections.set_feeds_gluetun))
            url = form.get("url", "").strip()
            key = form.get("key", "").strip()
            try:
                attempts = int(form.get("attempts", "2"))
                if vpn is None:
                    raise ValueError("this coordinator can't switch servers")
                vpn.set_attempts(attempts)
                if not url:
                    save(None, None)
                    flash = ("ok", "Gluetun forgotten: no more new servers.")
                else:
                    if not valid_gluetun_url(url):
                        raise ValueError("the address should start with http:// or https://")
                    held = vpn.settings() or (services.connections.gluetun() if what == "feeds-gluetun" else None)
                    if not key and not held:
                        raise ValueError("an API key is needed")
                    key = key or held["key"]
                    check = Gluetun(url, key, timeout=5)
                    try:
                        address = check.public_ip()
                        status = check.status()
                    except GluetunError as err:
                        raise ValueError(str(err)) from err
                    save(url, key)
                    flash = ("ok", f"Saved and checked: the VPN is {status or 'unknown'}, on "
                                   f"{address.get('public_ip') or 'an unknown address'}.")
            except ValueError as err:
                flash = ("bad", f"Nothing saved: {err}.")
        elif what in ("gluetun/switch", "feeds-gluetun/switch"):
            vpn = services.vpn if what == "gluetun/switch" else services.feeds_vpn
            if vpn is None or not vpn.settings():
                flash = ("bad", "Gluetun isn't set up.")
            elif vpn.state["switching"]:
                flash = ("bad", "A new server is already being picked.")
            else:
                def go():
                    try:
                        vpn.switch("asked", "the web page")
                    except GluetunError:
                        pass
                threading.Thread(target=go, name="vpn-switch", daemon=True).start()
                flash = ("ok", "Picking a new server: the bar at the top of the coordinator's page follows it.")
        elif what == "watched":
            hub = services.progress
            try:
                left = float(form.get("left_seconds", ""))
                share = float(form.get("short_percent", ""))
                if hub is None:
                    raise ValueError("progress isn't kept here")
                hub.save_rule(left, share, "the web page")
                flash = ("ok", f"Saved: watched with {left:.0f} seconds left, or the last {share:g}% of a shorter video.")
            except ValueError as err:
                flash = ("bad", f"Nothing saved: {err}.")
        elif what == "seen":
            if services.seen is None:
                flash = ("bad", "Seen videos aren't kept here.")
            elif form.get("mark_all"):
                services.seen.mark_all()
                flash = ("ok", "Every video downloaded until now counts as seen.")
        elif what == "reindex":
            if services.reindex is None:
                flash = ("bad", "Reindexing isn't running.")
            else:
                hours_text = form.get("after_hours", "").strip()
                daily = form.get("daily_at", "").strip()
                try:
                    hours = int(hours_text) if form.get("after_on") and hours_text else None
                    if form.get("after_on") and not hours_text:
                        raise ValueError("give the hours")
                    services.reindex.set(hours, daily if form.get("daily_on") else None)
                    settings = services.reindex.settings()
                    said = []
                    if settings["after_hours"]:
                        said.append(f"each new download {settings['after_hours']} hours after it's downloaded")
                    if settings["daily_at"]:
                        said.append(f"the day's downloads at {settings['daily_at']}")
                    flash = ("ok", ("Saved: TubeArchivist reindexes " + " and ".join(said) + ".") if said
                             else "Saved: new downloads aren't reindexed by the coordinator.")
                except ValueError as err:
                    flash = ("bad", str(err).capitalize() + ".")
        elif what == "lists":
            if services.lists is None:
                flash = ("bad", "The lists aren't kept.")
            elif form.get("check") and services.removed_checks is not None:
                count = services.removed_checks.check_all()
                flash = ("ok", f"Checking {plural(count, 'video')} on YouTube again, one every 5 minutes or so. What's on the "
                               "apps' list stays there meanwhile.")
            else:
                services.lists.read_again()
                flash = ("ok", "Reading Removed from YouTube, Watch Later and the channel sizes again; a big library takes a few minutes.")
        elif what == "links":
            if services.links is None:
                flash = ("bad", "The link table isn't running.")
            else:
                services.links.rebuild()
                flash = ("ok", "Reading Jellyfin and the archiver again; it takes a minute or so.")
        elif what == "ntfy/test":
            config = conns.ntfy()
            if not config:
                flash = ("bad", "Set a topic address first.")
            else:
                try:
                    ntfy_send(config["url"], config["token"], {"title": "Media coordinator",
                                                               "message": "A test notification from the Settings page.",
                                                               "tags": ["white_check_mark"]})
                    flash = ("ok", "Sent. It should be on the phone in a moment.")
                except NtfyError as err:
                    flash = ("bad", str(err).capitalize() + ".")
        else:
            self.send_text(404, "Not found")
            return
        if flash:
            self.set_flash(session_id, *flash)
        self.redirect("settings")

    def post_token(self, form: dict, session_id: str | None) -> None:
        token = form.get("token", "").strip()
        if not token:
            self.set_flash(session_id, "bad", "Paste a token first.")
        else:
            tone, message, saveable = check_token(self.cfg, token)
            if saveable:
                self.auth.set_token(token)
                self.watcher.token_changed()
            self.set_flash(session_id, tone, message)
        self.redirect("settings")

    def post_password(self, form: dict, session_id: str | None) -> None:
        if self.auth.password_source() == "env":
            self.set_flash(session_id, "bad", "The password is set by WEB_PASSWORD in the environment.")
        elif self.too_many_tries():
            self.set_flash(session_id, "bad", "Too many wrong passwords. Try again in 15 minutes.")
        elif not self.auth.check_password(form.get("current", "")):
            self.note_failure()
            self.set_flash(session_id, "bad", "The current password isn't right, so nothing changed.")
        else:
            problem = new_password_problem(form.get("password", ""), form.get("password2", ""))
            if problem:
                self.set_flash(session_id, "bad", problem)
            else:
                self.auth.set_password(form["password"])
                self.auth.end_other_sessions(keep=session_id)
                self.set_flash(session_id, "ok", "Password changed. Every other browser is logged out.")
                self.watcher.say("info", "Password changed on the Settings page")
        self.redirect("settings")


class Streams:
    """Counts the open /events streams, so a pile of open tabs can't take every thread."""

    def __init__(self, limit: int):
        self.limit = limit
        self.open = 0
        self.lock = threading.Lock()

    def enter(self) -> bool:
        with self.lock:
            if self.open >= self.limit:
                return False
            self.open += 1
            return True

    def leave(self) -> None:
        with self.lock:
            self.open -= 1


def make_server(cfg: Config, db: DB, watcher: Watcher, auth: Auth,
                devices: Devices | None = None, services: Services | None = None) -> ThreadingHTTPServer:
    devices = devices or Devices(db, watcher.clock)
    handler = type("BoundHandler", (Handler,), {
        "page": Page(cfg, db, watcher, auth, devices, services), "cfg": cfg, "watcher": watcher, "auth": auth,
        "failures": defaultdict(deque), "flashes": {}, "lock": threading.Lock(),
        "streams": Streams(STREAM_LIMIT), "app_streams": Streams(APP_STREAM_LIMIT),
        "devices": devices, "events": watcher.events, "new_tokens": {},
    })
    server = ThreadingHTTPServer((cfg.web_host, cfg.web_port), handler)
    server.daemon_threads = True
    return server
