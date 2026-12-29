"""UnifiedPush: events pushed to a phone while its app is closed.

An app registers where it's pushed (`PUT /api/push`): the endpoint its UnifiedPush distributor
(the ntfy app) gave it, and the public key (`p256dh`) and auth secret (`auth`) its connector made.
For each new event of a type it asked for, the coordinator POSTs the event's JSON to the
endpoint, encrypted for the app as Web Push messages are (RFC 8291, `aes128gcm`, one record).
UnifiedPush's Android spec (AND_3) requires that encryption, and caps a message at 4,096
bytes, so 3,993 bytes of JSON; longer events have their text cut.

No token is sent: the endpoint is the secret. A 404 or 410 from it means the app was removed
or registered elsewhere, so the registration is dropped.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import queue
import socket
import struct
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from . import VERSION
from .db import DB
from .events import Events

log = logging.getLogger("media_coordinator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS push (
    device_id INTEGER PRIMARY KEY,
    endpoint TEXT NOT NULL,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    types TEXT NOT NULL,
    created REAL NOT NULL,
    last_sent REAL,
    last_error TEXT
);
"""

MAX_PLAIN = 3993            # 4,096 bytes less the header (86) and the tag and delimiter (17)
RECORD_SIZE = 4096
TTL = 86400                 # how long the push server may hold a message for a phone that's off
PUSH_TYPES = ["video_found", "video_downloaded", "video_failed", "ta_blocked", "channel_subscribed",
              "channel_unsubscribed", "jellyfin_item_added", "video_removed", "held_video_handed_over",
              "held_transcript_changed", "vpn_server_changed", "feeds_vpn_changed"]
DEFAULT_TYPES = ["video_downloaded", "video_failed", "ta_blocked", "jellyfin_item_added"]


class PushError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def b64url_decode(value: str) -> bytes:
    value = value.strip()
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _hmac(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def encrypt(plaintext: bytes, ua_public: bytes, auth_secret: bytes, *, salt: bytes | None = None,
            as_private_bytes: bytes | None = None) -> bytes:
    """RFC 8291 (Message Encryption for Web Push) with RFC 8188's aes128gcm, as one record.
    `salt` and `as_private_bytes` are for the RFC's worked example only."""
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415 - the coordinator's alone
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: PLC0415
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat  # noqa: PLC0415

    if as_private_bytes is not None:
        as_private = ec.derive_private_key(int.from_bytes(as_private_bytes, "big"), ec.SECP256R1())
    else:
        as_private = ec.generate_private_key(ec.SECP256R1())
    as_public = as_private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    ecdh_secret = as_private.exchange(ec.ECDH(), ua_key)
    salt = salt or os.urandom(16)

    prk_key = _hmac(auth_secret, ecdh_secret)
    ikm = _hmac(prk_key, b"WebPush: info\x00" + ua_public + as_public + b"\x01")
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    ciphertext = AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)
    header = salt + struct.pack("!I", RECORD_SIZE) + bytes([len(as_public)]) + as_public
    return header + ciphertext


def check_keys(p256dh: str, auth: str) -> tuple[bytes, bytes]:
    """The app's keys, decoded, or ValueError saying what's wrong."""
    try:
        public, secret = b64url_decode(p256dh), b64url_decode(auth)
    except (ValueError, TypeError) as err:
        raise ValueError("p256dh and auth are base64url") from err
    if len(public) != 65 or public[0] != 4:
        raise ValueError("p256dh should be an uncompressed P-256 public key (65 bytes)")
    if len(secret) != 16:
        raise ValueError("auth should be 16 bytes")
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), public)
    except ValueError as err:
        raise ValueError("p256dh isn't a point on P-256") from err
    return public, secret


def fit(event: dict) -> bytes:
    """The event as JSON, cut to fit one push message."""
    raw = json.dumps(event, separators=(",", ":")).encode()
    if len(raw) <= MAX_PLAIN:
        return raw
    cut = json.loads(json.dumps(event))

    def shorten(value):
        if isinstance(value, str) and len(value) > 200:
            return value[:199] + "…"
        if isinstance(value, dict):
            return {k: shorten(v) for k, v in value.items()}
        if isinstance(value, list):
            return [shorten(v) for v in value[:20]]
        return value

    cut = shorten(cut)
    cut["cut"] = True
    raw = json.dumps(cut, separators=(",", ":")).encode()
    if len(raw) <= MAX_PLAIN:
        return raw
    return json.dumps({"id": event.get("id"), "type": event.get("type"), "at": event.get("at"),
                       "cut": True}, separators=(",", ":")).encode()


def send(endpoint: str, p256dh: str, auth: str, payload: bytes, urgency: str = "normal",
         timeout: float = 15) -> int:
    public, secret = check_keys(p256dh, auth)
    body = encrypt(payload, public, secret)
    request = Request(endpoint, data=body, method="POST", headers={
        "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream", "TTL": str(TTL),
        "Urgency": urgency, "User-Agent": f"media-coordinator/{VERSION}"})
    try:
        with urlopen(request, timeout=timeout) as response:
            response.read(4096)
            return response.status
    except HTTPError as err:
        raise PushError(f"the push server answered {err.code}", err.code) from err
    except (URLError, socket.timeout, ConnectionError, OSError) as err:
        raise PushError(f"the push server can't be reached: {getattr(err, 'reason', err)}") from err


def check_endpoint(endpoint: str) -> str:
    parts = urlsplit(endpoint or "")
    if parts.scheme not in ("https", "http") or not parts.netloc or len(endpoint) > 1000:
        raise ValueError("endpoint should be the http(s) address the distributor gave")
    return endpoint


class Registrations:
    def __init__(self, db: DB, clock=time.time):
        self.db = db
        self.clock = clock
        db.connect().executescript(SCHEMA)

    def put(self, device_id: int, endpoint: str, p256dh: str, auth: str, types: list[str]) -> dict:
        self.db.execute(
            "INSERT INTO push(device_id, endpoint, p256dh, auth, types, created) VALUES(?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(device_id) DO UPDATE SET endpoint=excluded.endpoint, p256dh=excluded.p256dh, "
            "auth=excluded.auth, types=excluded.types, created=excluded.created, last_error=NULL",
            (device_id, endpoint, p256dh, auth, json.dumps(types), self.clock()))
        return self.get(device_id)

    def get(self, device_id: int) -> dict | None:
        row = self.db.one("SELECT * FROM push WHERE device_id=?", (device_id,))
        return self._shape(row) if row else None

    @staticmethod
    def _shape(row) -> dict:
        return {"device_id": row["device_id"], "endpoint": row["endpoint"], "p256dh": row["p256dh"],
                "auth": row["auth"], "types": json.loads(row["types"]), "created": row["created"],
                "last_sent": row["last_sent"], "last_error": row["last_error"]}

    def remove(self, device_id: int) -> bool:
        return self.db.execute("DELETE FROM push WHERE device_id=?", (device_id,)).rowcount > 0

    def for_type(self, kind: str) -> list[dict]:
        rows = self.db.all("SELECT p.* FROM push p JOIN devices d ON d.id = p.device_id WHERE d.revoked IS NULL")
        return [r for r in (self._shape(row) for row in rows) if kind in r["types"]]

    def devices_with_push(self) -> set[int]:
        return {row["device_id"] for row in self.db.all("SELECT device_id FROM push")}

    def sent(self, device_id: int, error: str | None) -> None:
        if error is None:
            self.db.execute("UPDATE push SET last_sent=?, last_error=NULL WHERE device_id=?", (self.clock(), device_id))
        else:
            self.db.execute("UPDATE push SET last_error=? WHERE device_id=?", (error, device_id))


class Pusher(threading.Thread):
    def __init__(self, registrations: Registrations, events: Events, stopping: threading.Event, say=None):
        super().__init__(name="push", daemon=True)
        self.registrations = registrations
        self.stopping = stopping
        self.say = say or (lambda level, text: getattr(log, level, log.info)(text))
        self.outbox: queue.Queue = queue.Queue(maxsize=1000)
        events.listen(self.on_event)

    def on_event(self, event: dict) -> None:
        if event["type"] not in PUSH_TYPES:
            return
        target = event.get("to_device")
        event = {k: v for k, v in event.items() if k != "to_device"}
        for registration in self.registrations.for_type(event["type"]):
            if target is not None and registration["device_id"] != target:
                continue
            try:
                self.outbox.put_nowait((registration["device_id"], event))
            except queue.Full:
                return

    def push(self, device_id: int, event: dict) -> None:
        registration = self.registrations.get(device_id)
        if registration is None:
            return
        urgency = "high" if event["type"] == "ta_blocked" else "normal"
        payload = fit(event)
        for attempt in range(3):
            try:
                send(registration["endpoint"], registration["p256dh"], registration["auth"], payload, urgency)
                self.registrations.sent(device_id, None)
                return
            except PushError as err:
                if err.status in (404, 410):
                    self.registrations.remove(device_id)
                    self.say("info", "A device's push address is gone (the app was removed or registered "
                                     "again elsewhere), so it's no longer pushed to")
                    return
                if attempt == 2 or (err.status is not None and 400 <= err.status < 500 and err.status != 429):
                    self.registrations.sent(device_id, str(err))
                    log.info("Push to device %s: %s", device_id, err)
                    return
                if self.stopping.wait(5 * (attempt + 1)):
                    return
            except ValueError as err:  # keys that no longer decode
                self.registrations.sent(device_id, str(err))
                return

    def run(self) -> None:
        while not self.stopping.is_set():
            try:
                device_id, event = self.outbox.get(timeout=5)
            except queue.Empty:
                continue
            try:
                self.push(device_id, event)
            except Exception:  # noqa: BLE001 - keep the thread going
                log.exception("Push went wrong")
