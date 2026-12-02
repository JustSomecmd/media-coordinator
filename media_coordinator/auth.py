"""The web app's password and log-ins, and the TubeArchivist token, kept in the watcher's database.

Both are set on the web app's pages: the first visit asks for a password (and the token), and
Settings changes either. WEB_PASSWORD and TA_TOKEN in the environment still work: a password
from the environment can't be changed on the page, and a token saved on the page wins over one
from the environment.

The password is kept only as an scrypt hash. The token has to be sent to TubeArchivist, so it's
kept as it is, in the data folder, readable by the watcher's own user only.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

from .config import Config
from .db import DB

SESSION_SECONDS = 30 * 86400
MIN_PASSWORD = 8
COOKIE = "feedwatch_session"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    try:
        n, r, p = 2 ** 14, 8, 1
        digest = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
        return f"scrypt${n}${r}${p}${_b64(salt)}${_b64(digest)}"
    except (AttributeError, ValueError):  # a Python built without OpenSSL's scrypt
        rounds = 600_000
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
        return f"pbkdf2${rounds}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        parts = stored.split("$")
        if parts[0] == "scrypt":
            n, r, p = (int(x) for x in parts[1:4])
            salt, expected = base64.b64decode(parts[4]), base64.b64decode(parts[5])
            candidate = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=len(expected))
        elif parts[0] == "pbkdf2":
            rounds = int(parts[1])
            salt, expected = base64.b64decode(parts[2]), base64.b64decode(parts[3])
            candidate = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
        else:
            return False
    except (ValueError, IndexError):
        return False
    return hmac.compare_digest(candidate, expected)


def _session_key(session_id: str) -> str:
    return hashlib.sha256(session_id.encode()).hexdigest()


class Auth:
    def __init__(self, cfg: Config, db: DB, clock=time.time):
        self.cfg = cfg
        self.db = db
        self.clock = clock

    # the TubeArchivist token

    def token(self) -> str | None:
        return self.db.get_meta("ta_token") or self.cfg.ta_token

    def token_source(self) -> str | None:
        if self.db.get_meta("ta_token"):
            return "page"
        return "env" if self.cfg.ta_token else None

    def token_hint(self) -> str:
        token = self.token() or ""
        return f"…{token[-4:]}" if len(token) >= 12 else ""

    def set_token(self, token: str) -> None:
        self.db.set_meta("ta_token", token)
        self.db.set_meta("ta_token_saved", str(self.clock()))

    # the password

    def password_source(self) -> str | None:
        if self.cfg.web_password:
            return "env"
        return "page" if self.db.get_meta("password_hash") else None

    def needs_setup(self) -> bool:
        return self.password_source() is None

    def check_password(self, password: str) -> bool:
        if self.cfg.web_password:
            return hmac.compare_digest(password.encode(), self.cfg.web_password.encode())
        return verify_password(password, self.db.get_meta("password_hash"))

    def set_password(self, password: str) -> None:
        if self.cfg.web_password:
            raise ValueError("The password is set by WEB_PASSWORD in the environment")
        self.db.set_meta("password_hash", hash_password(password))

    def reset_password(self) -> None:
        self.db.execute("DELETE FROM meta WHERE key='password_hash'")
        self.db.execute("DELETE FROM sessions")

    # log-ins

    def new_session(self) -> str:
        session_id = secrets.token_urlsafe(32)
        now = self.clock()
        self.db.execute("INSERT INTO sessions(key, created, last_seen, expires) VALUES(?, ?, ?, ?)",
                        (_session_key(session_id), now, now, now + SESSION_SECONDS))
        self.db.execute("DELETE FROM sessions WHERE expires < ?", (now,))
        return session_id

    def session_valid(self, session_id: str | None) -> bool:
        if not session_id or self.needs_setup():
            return False
        now = self.clock()
        key = _session_key(session_id)
        row = self.db.one("SELECT last_seen, expires FROM sessions WHERE key=?", (key,))
        if not row or row["expires"] < now:
            return False
        if now - row["last_seen"] > 3600:  # in use: keep it for another 30 days
            self.db.execute("UPDATE sessions SET last_seen=?, expires=? WHERE key=?",
                            (now, now + SESSION_SECONDS, key))
        return True

    def end_session(self, session_id: str | None) -> None:
        if session_id:
            self.db.execute("DELETE FROM sessions WHERE key=?", (_session_key(session_id),))

    def end_other_sessions(self, keep: str | None) -> None:
        self.db.execute("DELETE FROM sessions WHERE key != ?", (_session_key(keep or ""),))
