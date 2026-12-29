"""A new VPN server for TubeArchivist's gluetun (0.21.0, asked for by the user on 2026-12-22).

Gluetun can't be told which server to use while it runs, but its control server can stop the VPN
and start it again, and it then picks a server at random from what its settings allow. The
coordinator does that:

- **By itself,** when YouTube blocks TubeArchivist: a task stopped by YouTube's bot detection
  (the watcher's `ta_blocked`), or a download that failed with HTTP 403 (kept by TubeArchivist on
  the queue item as its `message`). At most `attempts` switches (a setting, 2 unless changed, 0 for
  none) for one spell of blocks; a spell ends when a video downloads after a switch, or after 6
  hours without a block. Blocks within 3 minutes of a switch belong to the switch before.
- **When asked:** the Settings page's button, or `POST /api/vpn/switch` from an app.

After each switch the 403 downloads are moved to the front of the queue (which clears their error)
and TubeArchivist's download queue is started again, as is the subscription rescan if bot
detection stopped it.

Gluetun's control server (`http://gluetun:8000` on the Docker network) takes an API key in
`X-API-Key`, from the role in its `/gluetun/auth/config.toml`; that role needs `GET /v1/vpn/status`,
`PUT /v1/vpn/status` and `GET /v1/publicip/ip`.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import VERSION
from .activity import NO_ACTIVITY
from .events import Events, iso
from .ta import TAError

log = logging.getLogger("media_coordinator")

DEFAULT_ATTEMPTS = 2
ATTEMPTS_MAX = 10
SPELL_GAP = 6 * 3600.0       # a block after this long without one starts a new spell
SETTLE = 180.0               # blocks this soon after a switch are the switch before's
CHECK_EVERY = 120.0          # the download queue's errors looked at
CONNECT_WAIT = 90.0          # how long a new connection may take
SAME_SERVER_TRIES = 3        # stop and start again when it lands on the same address
HISTORY_KEPT = 20
RESTARTABLE = {"download_pending", "update_subscribed"}


class GluetunError(Exception):
    pass


class _NoRedirect(HTTPRedirectHandler):
    """The API key mustn't follow a redirect to another address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Gluetun:
    def __init__(self, url: str, key: str, timeout: float = 10.0):
        self.url = url.rstrip("/")
        self.key = key
        self.timeout = timeout
        self.opener = build_opener(_NoRedirect)

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        request = Request(self.url + path, data=data, method=method,
                          headers={"X-API-Key": self.key, "Accept": "application/json",
                                   "User-Agent": f"media-coordinator/{VERSION}",
                                   **({"Content-Type": "application/json"} if data else {})})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read(65536)
        except HTTPError as err:
            if err.code in (401, 403):
                raise GluetunError("gluetun refused the API key: check it, and that its role in "
                                   "/gluetun/auth/config.toml lists this route") from err
            raise GluetunError(f"gluetun answered {err.code} for {method} {path}") from err
        except (URLError, socket.timeout, ConnectionError, OSError) as err:
            raise GluetunError(f"gluetun can't be reached at {self.url}: {getattr(err, 'reason', err)}") from err
        try:
            answer = json.loads(raw or b"{}")
        except ValueError as err:
            raise GluetunError(f"gluetun's answer to {path} isn't JSON") from err
        return answer if isinstance(answer, dict) else {}

    def status(self) -> str:
        return str(self._call("GET", "/v1/vpn/status").get("status") or "")

    def set_status(self, status: str) -> None:
        self._call("PUT", "/v1/vpn/status", {"status": status})

    def public_ip(self) -> dict:
        """`public_ip`, and where gluetun's lookup places it (`country`, `region`, `city`, ...)."""
        answer = self._call("GET", "/v1/publicip/ip")
        keep = ("public_ip", "country", "region", "city", "organization", "hostname")
        return {key: answer[key] for key in keep if isinstance(answer.get(key), str) and answer[key]}


def valid_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.hostname)


class VpnSwitcher(threading.Thread):
    """TubeArchivist's gluetun; the feed reader's own is `FeedsVpn` in feeds_vpn.py (0.33.0)."""

    WHOSE = "TubeArchivist"
    PREFIX = "vpn"                     # of what it keeps in `meta`
    EVENT = "vpn_server_changed"

    def __init__(self, db, events: Events | None, ta, connections, stopping: threading.Event, say=None,
                 clock=time.time, gluetun_factory=Gluetun, wait=None):
        super().__init__(name="vpn", daemon=True)
        self.db = db
        self.events = events
        self.ta = ta
        self.connections = connections
        self.stopping = stopping
        self.say = say or (lambda level, text: getattr(log, level, log.info)(text))
        self.clock = clock
        self.gluetun_factory = gluetun_factory
        self.wait = wait or (lambda seconds: self.stopping.wait(seconds))
        self.activity = NO_ACTIVITY
        self.lock = threading.Lock()       # one switch at a time
        self.wake = threading.Event()
        self.triggers: list[tuple[str, dict]] = []
        self.triggers_lock = threading.Lock()
        self.state = {"error": None, "switching": False}

    # -- settings ------------------------------------------------------------------------------

    def settings(self) -> dict | None:
        return self.connections.gluetun()

    def avoid(self) -> set[str]:
        """Addresses that count as the old one when it lands on them."""
        return set()

    def client(self) -> Gluetun | None:
        settings = self.settings()
        if not settings:
            return None
        return self.gluetun_factory(settings["url"], settings["key"])

    def attempts(self) -> int:
        value = self.db.get_meta(self.PREFIX + "_attempts")
        try:
            return max(0, min(ATTEMPTS_MAX, int(value))) if value is not None else DEFAULT_ATTEMPTS
        except ValueError:
            return DEFAULT_ATTEMPTS

    def set_attempts(self, attempts: int) -> None:
        if not 0 <= attempts <= ATTEMPTS_MAX:
            raise ValueError(f"attempts are 0 to {ATTEMPTS_MAX}")
        self.db.set_meta(self.PREFIX + "_attempts", str(attempts))

    def _json(self, key: str, default):
        try:
            value = json.loads(self.db.get_meta(key) or "null")
        except ValueError:
            value = None
        return value if value is not None else default

    def history(self) -> list[dict]:
        return self._json(self.PREFIX + "_history", [])

    def spell(self) -> dict | None:
        return self._json(self.PREFIX + "_spell", None)

    # -- what's told to it ---------------------------------------------------------------------

    def heard(self, event: dict) -> None:
        """An events listener: bot detection starts a switch; a download after one ends the spell."""
        if event.get("type") == "ta_blocked":
            data = event.get("data") or {}
            self.trigger("bot detection", {"task": data.get("name"), "label": data.get("label")})
        elif event.get("type") == "video_downloaded":
            spell = self.spell()
            if spell and spell.get("last_switch") and self.clock() - spell["last_switch"] > 60:
                self.db.set_meta("vpn_spell", None)   # downloads work again: a new block starts afresh

    def trigger(self, why: str, detail: dict) -> None:
        with self.triggers_lock:
            self.triggers.append((why, detail))
        self.wake.set()

    # -- the switch -----------------------------------------------------------------------------

    def switch(self, why: str, by: str, detail: dict | None = None) -> dict:
        """Stops gluetun's VPN and starts it again, until it's on another address (a few tries), then
        tells TubeArchivist to carry on. Raises GluetunError; refuses a second switch at once."""
        client = self.client()
        if client is None:
            raise GluetunError("gluetun isn't set up on the Settings page")
        if not self.lock.acquire(blocking=False):
            raise GluetunError("a switch is already under way")
        self.state["switching"] = True
        started = self.clock()
        try:
            with self.activity.task(self.PREFIX, f"Picking a new VPN server for {self.WHOSE}") as job:
                try:
                    before = client.public_ip()
                except GluetunError:
                    before = {}
                avoid = self.avoid()
                after: dict = {}
                tries = 0
                for tries in range(1, SAME_SERVER_TRIES + 1):
                    job.update(self.PREFIX, detail=f"Reconnecting (try {tries})")
                    client.set_status("stopped")
                    self.wait(2)
                    client.set_status("running")
                    after = self.connected(client)
                    if after.get("public_ip") not in avoid | {before.get("public_ip")}:
                        break
                    log.info("Gluetun came back on an address to avoid; trying again")
            result = {"at": iso(self.clock()), "why": why, "by": by, "from": before, "to": after,
                      "tries": tries, "seconds": round(self.clock() - started, 1), **(detail or {})}
            same = before.get("public_ip") and after.get("public_ip") == before.get("public_ip")
            result["same_address"] = bool(same)
            self.db.set_meta(self.PREFIX + "_history", json.dumps(([result] + self.history())[:HISTORY_KEPT]))
            where = ", ".join(part for part in (after.get("city"), after.get("country")) if part)
            self.say("info" if not same else "warning",
                     f"New VPN server for {self.WHOSE} ({why}): {after.get('public_ip') or 'address unknown'}"
                     + (f" in {where}" if where else "") + (" (the same address as before)" if same else ""))
            if self.events is not None:
                self.events.add(self.EVENT, {k: result[k] for k in ("why", "by", "from", "to", "same_address")})
            self.state["error"] = None
            self.carry_on(why, detail or {})
            return result
        except GluetunError as err:
            self.state["error"] = str(err)
            self.say("warning", f"Couldn't pick a new VPN server for {self.WHOSE}: {err}")
            raise
        finally:
            self.state["switching"] = False
            self.lock.release()

    def connected(self, client: Gluetun) -> dict:
        """Waits for the VPN to run again and gluetun to know its new address."""
        deadline = self.clock() + CONNECT_WAIT
        while self.clock() < deadline and not self.stopping.is_set():
            try:
                if client.status() == "running":
                    address = client.public_ip()
                    if address.get("public_ip"):
                        return address
            except GluetunError as err:
                log.debug("Waiting for gluetun: %s", err)
            self.wait(3)
        raise GluetunError(f"gluetun's VPN wasn't back with an address within {CONNECT_WAIT:.0f} seconds")

    def carry_on(self, why: str, detail: dict) -> None:
        """TubeArchivist's work stopped by the block, started again."""
        videos = detail.get("videos") or []
        if videos:   # a 403 again after this is a new block
            seen = [v for v in self._json("vpn_403_seen", []) if v not in videos]
            self.db.set_meta("vpn_403_seen", json.dumps(seen))
        try:
            for video_id in videos:
                self.ta.prioritize(video_id)   # clears the 403 and puts it first
            task = detail.get("task")
            if task in RESTARTABLE and task != "download_pending":
                self.ta.start_task(task)
            self.ta.start_task("download_pending")
        except TAError as err:
            self.say("warning", f"After the new VPN server, TubeArchivist couldn't be told to carry on: {err}")

    # -- blocks seen ----------------------------------------------------------------------------

    def look_for_403s(self) -> None:
        """Downloads that failed with HTTP 403 since the last look."""
        seen = set(self._json("vpn_403_seen", []))
        new = []
        for item in self.ta.queue_errors():
            video_id = item.get("youtube_id")
            message = str(item.get("message") or "")
            if video_id and video_id not in seen and ("HTTP Error 403" in message or "403: Forbidden" in message):
                new.append(video_id)
        if self.db.get_meta("vpn_403_seen") is None:
            seen |= set(new)   # the first look only notes what's there
            self.db.set_meta("vpn_403_seen", json.dumps(sorted(seen)[-500:]))
            return
        if new:
            self.db.set_meta("vpn_403_seen", json.dumps((sorted(seen) + new)[-500:]))
            self.trigger("HTTP 403", {"videos": new})

    def downloads_again(self) -> None:
        """A spell ends once TubeArchivist has downloaded something after the last switch."""
        spell = self.spell()
        if not spell or not spell.get("last_switch"):
            return
        data, _ = self.ta.video_page(1, sort="downloaded", order="desc")
        newest = max((v.get("date_downloaded") for v in data if isinstance(v.get("date_downloaded"), (int, float))),
                     default=None)
        if newest is not None and newest > spell["last_switch"] + 60:
            self.db.set_meta("vpn_spell", None)

    def handle(self, why: str, detail: dict) -> None:
        """A block: a switch, if this spell has attempts left."""
        now = self.clock()
        allowed = self.attempts()
        if allowed == 0:
            return
        spell = self.spell()
        if spell is None or now - spell.get("last_block", 0) > SPELL_GAP:
            spell = {"started": now, "last_block": now, "used": 0, "last_switch": None, "told": False}
        spell["last_block"] = now
        if spell.get("last_switch") and now - spell["last_switch"] < SETTLE:
            if detail.get("videos"):
                self.carry_on(why, {"videos": detail["videos"]})   # from before the switch: try them again
            self.db.set_meta("vpn_spell", json.dumps(spell))
            return
        if spell["used"] >= allowed:
            if not spell.get("told"):
                self.say("warning", f"YouTube still blocks TubeArchivist after {allowed} new VPN "
                                    f"server{'s' if allowed != 1 else ''}; not switching again for now")
                spell["told"] = True
            self.db.set_meta("vpn_spell", json.dumps(spell))
            return
        spell["used"] += 1
        spell["last_switch"] = now
        self.db.set_meta("vpn_spell", json.dumps(spell))
        try:
            self.switch(why, f"automatic, {spell['used']} of {allowed}", detail)
        except GluetunError:
            pass

    def run(self) -> None:
        next_check = 0.0
        while not self.stopping.is_set():
            with self.triggers_lock:
                waiting, self.triggers = self.triggers, []
            for why, detail in waiting:
                if self.connections.gluetun():
                    try:
                        self.handle(why, detail)
                    except Exception:  # noqa: BLE001 - keep the thread going
                        log.exception("Picking a new VPN server went wrong")
            if time.monotonic() >= next_check:
                next_check = time.monotonic() + CHECK_EVERY
                if self.connections.gluetun() and self.attempts() > 0 and self.ta.has_token():
                    try:
                        self.look_for_403s()
                        self.downloads_again()
                    except TAError as err:
                        log.debug("Couldn't read the download queue's errors: %s", err)
            self.wake.wait(max(1.0, next_check - time.monotonic()))
            self.wake.clear()
