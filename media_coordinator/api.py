"""The coordinator's API for the apps and the feed reader (docs/contract.md, v0.1).

A part of web.Handler: every path under /api/ except /api/status (the web page's own) comes here.
Apps and the feed reader send a device token in Authorization; the web page uses its cookie and
doesn't call these.
"""

from __future__ import annotations

import json
import logging
import re
import time
from urllib.parse import parse_qs

from . import VERSION
from .events import iso

log = logging.getLogger("media_coordinator")

CONTRACT = "0.2"
FEATURES = ["devices", "events", "stream", "video_events"]
APP_STREAM_LIMIT = 16
STREAM_KEEPALIVE = 15.0
STREAM_LIFETIME = 600.0
STREAM_BATCH = 500
BODY_LIMIT = 4 * 1024 * 1024
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{20,100}")


class ApiMixin:
    """Mixed into web.Handler, which provides send(), the stores and the watcher."""

    # answers

    def api_json(self, status: int, payload, extra: dict | None = None) -> None:
        body = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        self.send(status, body, "application/json", extra)

    def api_error(self, status: int, code: str, message: str) -> None:
        self.api_json(status, {"error": message, "code": code})

    # who's asking

    def bearer(self) -> str | None:
        value = (self.headers.get("Authorization") or "").strip()
        scheme, _, token = value.partition(" ")
        if scheme.lower() in ("bearer", "token") and token.strip():
            return token.strip()
        return None

    def api_device(self, kind: str):
        """The device behind the request's token, if it may make this call; else answers and returns None."""
        device = self.devices.verify(self.bearer(), self.client_address[0])
        if device is None:
            self.api_error(401, "bad_token", "Unknown or taken-back token: make one on the coordinator's Devices page")
            return None
        if device["kind"] != kind:
            self.api_error(403, "wrong_kind", f"This is a {device['kind']} token, which can't make this call")
            return None
        return device

    def query(self) -> dict[str, str]:
        _, _, raw = self.path.partition("?")
        try:
            return {key: values[0] for key, values in parse_qs(raw, max_num_fields=20).items()}
        except ValueError:
            return {}

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > BODY_LIMIT:
            return None
        try:
            return json.loads(self.rfile.read(length))
        except ValueError:
            return None

    # routes

    def api_get(self, path: str) -> None:
        if path == "/api/ping":
            self.api_ping()
        elif path == "/api/events":
            if self.api_device("app") is not None:
                self.api_events()
        elif path == "/api/stream":
            device = self.api_device("app")
            if device is not None:
                self.api_stream(device)
        elif path.startswith("/api/feeds/pair/"):
            self.api_pair_status(path[len("/api/feeds/pair/"):])
        elif path == "/api/feeds/next":
            if self.api_device("feeds") is not None:
                self.api_next_feed()
        else:
            self.api_error(404, "not_found", "No such endpoint")

    def api_post(self, path: str) -> None:
        if path == "/api/feeds/pair":
            self.api_pair()
        elif path == "/api/feeds/read":
            if self.api_device("feeds") is not None:
                self.api_read()
        else:
            self.api_error(404, "not_found", "No such endpoint")

    # ping, events, stream

    def api_ping(self) -> None:
        features = FEATURES + self.page.services.features(self.watcher.ta.has_token())
        answer = {"name": "media-coordinator", "version": VERSION, "contract": CONTRACT, "features": features}
        if self.bearer() is not None:
            device = self.devices.verify(self.bearer(), self.client_address[0])
            if device is None:
                self.api_error(401, "bad_token", "Unknown or taken-back token: make one on the coordinator's Devices page")
                return
            answer["device"] = {"name": device["name"], "kind": device["kind"], "created": iso(device["created"])}
        self.api_json(200, answer)

    def api_events(self) -> None:
        query = self.query()
        try:
            after = int(query["after"]) if "after" in query else None
            limit = min(max(int(query.get("limit") or 100), 1), 500)
        except ValueError:
            self.api_error(400, "bad_request", "after and limit should be whole numbers")
            return
        answer = {"events": self.events.after(after, limit), "last_id": self.events.last_id()}
        if after is not None and self.events.gap(after):
            answer["gap"] = True
        self.api_json(200, answer)

    def api_stream(self, device) -> None:
        if self.command == "HEAD":
            self.send(200, b"", "text/event-stream")
            return
        if not self.app_streams.enter():
            self.api_error(503, "too_many_streams", "Too many streams are open; ask GET /api/events instead")
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            resume = (self.headers.get("Last-Event-ID") or "").strip()
            cursor = int(resume) if resume.isdigit() else None
            ready = {"last_id": self.events.last_id()}
            if cursor is not None and self.events.gap(cursor):
                ready["gap"] = True
            self.wfile.write(b"retry: 3000\n\n")
            self.wfile.write(f"event: ready\ndata: {json.dumps(ready)}\n\n".encode())
            if cursor is None:
                cursor = ready["last_id"]
            started = time.monotonic()
            while not self.watcher.stopping.is_set():
                counter = self.events.counter()
                batch = self.events.after(cursor, STREAM_BATCH)
                for event in batch:
                    payload = json.dumps(event, separators=(",", ":"))
                    self.wfile.write(f"id: {event['id']}\nevent: {event['type']}\ndata: {payload}\n\n".encode())
                    cursor = event["id"]
                if len(batch) == STREAM_BATCH:
                    continue
                if time.monotonic() - started > STREAM_LIFETIME:
                    break
                still = self.devices.get(device["id"])
                if still is None or still["revoked"] is not None:
                    break
                self.events.wait(counter, STREAM_KEEPALIVE)
                if self.events.counter() == counter:
                    self.wfile.write(b": keep-alive\n\n")
        except OSError:  # the app went away
            pass
        finally:
            self.app_streams.leave()

    # the feed reader

    def api_pair(self) -> None:
        body = self.read_json() or {}
        made = self.devices.request_pairing(body.get("name") if isinstance(body, dict) else None,
                                            self.client_address[0])
        if made is None:
            self.api_error(429, "too_many_waiting", "Too many feed readers are waiting to be allowed")
            return
        request, code, expires = made
        self.watcher.say("info", f"A feed reader asks to be allowed, with the code {code}: see the Devices page")
        self.api_json(202, {"request": request, "code": code, "expires": iso(expires)})

    def api_pair_status(self, request: str) -> None:
        if not REQUEST_ID.fullmatch(request):
            self.api_error(404, "not_found", "No such request")
            return
        state, token = self.devices.collect(request)
        if state == "allowed":
            self.api_json(200, {"token": token})
        elif state == "waiting":
            self.api_json(202, {"waiting": True})
        else:
            self.api_error(404, "not_found", "Turned down, ran out or already collected: ask again")

    def api_next_feed(self) -> None:
        query = self.query()
        try:
            wait = min(max(float(query.get("wait") or 0), 0.0), 30.0)
        except ValueError:
            wait = 0.0
        feed = self.watcher.wait_for_feed(wait, query.get("api_key") == "yes")
        if feed is None:
            self.send(204, b"", "application/json")
        else:
            self.api_json(200, {"feed": feed})

    def api_read(self) -> None:
        report = self.read_json()
        if not isinstance(report, dict) or report.get("status") not in ("ok", "not_modified", "error") \
                or not isinstance(report.get("entries", []), list):
            self.api_error(400, "bad_request", "Expected a feed read report (see the contract)")
            return
        self.api_json(200, {"new": self.watcher.report_read(report)})
