"""Device tokens, and the feed reader's way of getting one (pairing).

Each app or feed reader gets a token of its own, made on the Devices page and shown once. Only a
SHA-256 of it is kept, so the database doesn't hold usable tokens. A token has a kind: "app" (the
apps' API and stream) or "feeds" (the feed reader's two calls, nothing else).

Pairing: the feed reader has no page of its own, so it asks for a token with a short code it
writes to its log; the Devices page shows the same code, and the token is handed over once the
user allows it there. The request's ID is long and random, so only the reader that asked can
collect the token.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import string
import time

from .db import DB

KINDS = ("app", "feeds")
TOKEN_PREFIX = "mc_"
PAIR_SECONDS = 15 * 60
PAIR_MAX = 5
TOUCH_EVERY = 60            # seconds between updates of a token's "last used"
NAME_MAX = 40
CODE_LETTERS = "".join(c for c in string.ascii_uppercase + string.digits if c not in "0O1IL")

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created REAL NOT NULL,
    last_used REAL,
    last_address TEXT,
    revoked REAL
);
CREATE TABLE IF NOT EXISTS pair_requests (
    request_hash TEXT PRIMARY KEY,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    address TEXT,
    created REAL NOT NULL,
    expires REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'waiting',
    token TEXT,
    device_id INTEGER
);
"""


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def clean_name(name: str | None, default: str) -> str:
    name = " ".join(str(name or "").split())[:NAME_MAX]
    return name or default


class Devices:
    def __init__(self, db: DB, clock=time.time):
        self.db = db
        self.clock = clock
        db.connect().executescript(SCHEMA)

    # -- tokens ----------------------------------------------------------------------------

    def create(self, name: str, kind: str = "app") -> tuple[int, str]:
        """A new device and its token, which isn't kept and can't be shown again."""
        if kind not in KINDS:
            raise ValueError(f"kind should be one of {KINDS}")
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        cursor = self.db.execute(
            "INSERT INTO devices(name, kind, token_hash, created) VALUES(?, ?, ?, ?)",
            (clean_name(name, "Device"), kind, _hash(token), self.clock()))
        return cursor.lastrowid, token

    def verify(self, token: str | None, address: str | None = None):
        """The device a token belongs to, or None when it's unknown or taken back."""
        if not token or not token.startswith(TOKEN_PREFIX) or len(token) > 200:
            return None
        row = self.db.one("SELECT * FROM devices WHERE token_hash=? AND revoked IS NULL", (_hash(token),))
        if row is None or not hmac.compare_digest(row["token_hash"], _hash(token)):
            return None
        now = self.clock()
        if row["last_used"] is None or now - row["last_used"] > TOUCH_EVERY or row["last_address"] != address:
            self.db.execute("UPDATE devices SET last_used=?, last_address=? WHERE id=?", (now, address, row["id"]))
        return row

    def revoke(self, device_id: int) -> bool:
        cursor = self.db.execute("UPDATE devices SET revoked=? WHERE id=? AND revoked IS NULL",
                                 (self.clock(), device_id))
        if cursor.rowcount and self.db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='push'"):
            self.db.execute("DELETE FROM push WHERE device_id=?", (device_id,))
        return cursor.rowcount > 0

    def rename(self, device_id: int, name: str) -> bool:
        cursor = self.db.execute("UPDATE devices SET name=? WHERE id=? AND revoked IS NULL",
                                 (clean_name(name, "Device"), device_id))
        return cursor.rowcount > 0

    def listed(self) -> list:
        return self.db.all("SELECT * FROM devices WHERE revoked IS NULL ORDER BY created")

    def get(self, device_id: int):
        return self.db.one("SELECT * FROM devices WHERE id=?", (device_id,))

    # -- pairing ---------------------------------------------------------------------------

    def _expire(self) -> None:
        now = self.clock()
        self.db.execute("DELETE FROM pair_requests WHERE expires < ?", (now,))

    def request_pairing(self, name: str | None, address: str | None) -> tuple[str, str, float] | None:
        """A new pairing request: its secret ID, its code and when it expires. None when too many wait."""
        self._expire()
        waiting = self.db.one("SELECT COUNT(*) AS n FROM pair_requests WHERE state='waiting'")["n"]
        if waiting >= PAIR_MAX:
            return None
        request = secrets.token_urlsafe(32)
        code = "".join(secrets.choice(CODE_LETTERS) for _ in range(6))
        code = f"{code[:3]}-{code[3:]}"
        now = self.clock()
        expires = now + PAIR_SECONDS
        self.db.execute(
            "INSERT INTO pair_requests(request_hash, code, name, address, created, expires) VALUES(?, ?, ?, ?, ?, ?)",
            (_hash(request), code, clean_name(name, "Feed reader"), address, now, expires))
        return request, code, expires

    def waiting_requests(self) -> list:
        self._expire()
        return self.db.all("SELECT * FROM pair_requests WHERE state='waiting' ORDER BY created")

    def answer_pairing(self, code: str, allow: bool) -> str | None:
        """Allow or turn down the waiting request with this code; the device's name when allowed."""
        self._expire()
        row = self.db.one("SELECT * FROM pair_requests WHERE code=? AND state='waiting'", (code,))
        if row is None:
            return None
        if not allow:
            self.db.execute("DELETE FROM pair_requests WHERE request_hash=?", (row["request_hash"],))
            return None
        device_id, token = self.create(row["name"], "feeds")
        # Kept only until the reader collects it, a few seconds later; gone after that or on expiry.
        self.db.execute("UPDATE pair_requests SET state='allowed', token=?, device_id=?, expires=? "
                        "WHERE request_hash=?", (token, device_id, self.clock() + PAIR_SECONDS, row["request_hash"]))
        return row["name"]

    def collect(self, request: str) -> tuple[str, str | None]:
        """("waiting", None), ("allowed", token) once only, or ("gone", None)."""
        self._expire()
        row = self.db.one("SELECT * FROM pair_requests WHERE request_hash=?", (_hash(request or ""),))
        if row is None:
            return "gone", None
        if row["state"] != "allowed":
            return "waiting", None
        self.db.execute("DELETE FROM pair_requests WHERE request_hash=?", (row["request_hash"],))
        return "allowed", row["token"]
