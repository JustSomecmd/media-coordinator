"""Addresses and keys for Jellyfin, the JRWI archiver and ntfy, set on the Settings page.

Kept in the database (mode 600), as TubeArchivist's token is. Jellyfin's password is never kept:
signing in gives an access token, which is. Each change raises `version`, so the parts that hold
a connection open start over with the new settings.
"""

from __future__ import annotations

import json
import secrets
import threading

from .db import DB

NTFY_TYPES = {
    "video_found": "A new upload is found",
    "video_downloaded": "A video is downloaded",
    "video_failed": "A video couldn't be downloaded",
    "ta_blocked": "YouTube's bot detection stops TubeArchivist",
    "jellyfin_item_added": "Something new is in Jellyfin",
    "channel_subscribed": "A channel is subscribed or unsubscribed in TubeArchivist",
    "video_removed": "A video is found removed from YouTube",
    "vpn_server_changed": "TubeArchivist's VPN gets a new server",
}
NTFY_DEFAULT = ["video_downloaded", "video_failed", "ta_blocked"]


class Connections:
    def __init__(self, db: DB):
        self.db = db
        self.version = 0
        self.changed = threading.Condition()

    def _bump(self) -> None:
        with self.changed:
            self.version += 1
            self.changed.notify_all()

    def wait_for_change(self, seen: int, timeout: float) -> int:
        with self.changed:
            self.changed.wait_for(lambda: self.version != seen, timeout)
            return self.version

    def _get(self, key: str) -> str | None:
        return self.db.get_meta(key) or None

    def _set(self, **values) -> None:
        for key, value in values.items():
            if value is None:
                self.db.execute("DELETE FROM meta WHERE key=?", (key,))
            else:
                self.db.set_meta(key, str(value))
        self._bump()

    # Jellyfin

    def device_id(self) -> str:
        value = self._get("jf_device_id")
        if not value:
            value = "media-coordinator-" + secrets.token_hex(8)
            self.db.set_meta("jf_device_id", value)
        return value

    def jellyfin(self) -> dict | None:
        url, token = self._get("jf_url"), self._get("jf_token")
        if not url or not token:
            return None
        return {"url": url, "token": token, "user_id": self._get("jf_user_id"),
                "user_name": self._get("jf_user_name"), "device_id": self.device_id()}

    def set_jellyfin(self, url: str, token: str, user_id: str, user_name: str) -> None:
        self._set(jf_url=url, jf_token=token, jf_user_id=user_id, jf_user_name=user_name)

    def clear_jellyfin(self) -> None:
        self._set(jf_token=None, jf_user_id=None, jf_user_name=None)

    def jellyfin_url(self) -> str | None:
        return self._get("jf_url")

    # the archiver

    def archiver(self) -> dict | None:
        url, token = self._get("archiver_url"), self._get("archiver_token")
        if not url or not token:
            return None
        return {"url": url, "token": token, "media_path": self._get("archiver_media_path")}

    def archiver_url(self) -> str | None:
        return self._get("archiver_url")

    def set_archiver(self, url: str, token: str) -> None:
        self._set(archiver_url=url, archiver_token=token)

    def clear_archiver(self) -> None:
        self._set(archiver_token=None)

    def media_path(self) -> str | None:
        """Where Jellyfin sees the archiver's Jellyfin folder (the archiver's paths are relative to it)."""
        return self._get("archiver_media_path")

    def set_media_path(self, path: str | None) -> None:
        self._set(archiver_media_path=path or None)

    # the YouTube Data API's key (0.25.0), handed to the feed reader with what it's needed for

    def youtube_key(self) -> str | None:
        return self._get("youtube_api_key")

    def set_youtube_key(self, key: str | None) -> None:
        self._set(youtube_api_key=key or None)

    # gluetun (0.21.0): TubeArchivist's VPN, for a new server when YouTube blocks it

    def gluetun(self) -> dict | None:
        url, key = self._get("gluetun_url"), self._get("gluetun_key")
        if not url or not key:
            return None
        return {"url": url, "key": key}

    def gluetun_url(self) -> str | None:
        return self._get("gluetun_url")

    def set_gluetun(self, url: str | None, key: str | None, keep_key: bool = False) -> None:
        values = {"gluetun_url": url or None}
        if not keep_key:
            values["gluetun_key"] = key or None
        self._set(**values)

    # ntfy

    def ntfy(self) -> dict | None:
        url = self._get("ntfy_url")
        if not url:
            return None
        try:
            types = json.loads(self._get("ntfy_types") or "null")
        except ValueError:
            types = None
        return {"url": url, "token": self._get("ntfy_token"),
                "types": [t for t in (types if isinstance(types, list) else NTFY_DEFAULT) if t in NTFY_TYPES]}

    def ntfy_types(self) -> list[str]:
        """The chosen types, kept whether or not a topic is set (up to 0.11.0 the defaults were shown
        while there was no topic, so a choice saved without one seemed lost)."""
        try:
            types = json.loads(self._get("ntfy_types") or "null")
        except ValueError:
            types = None
        return [t for t in (types if isinstance(types, list) else NTFY_DEFAULT) if t in NTFY_TYPES]

    def set_ntfy(self, url: str | None, token: str | None, types: list[str], keep_token: bool = False) -> None:
        values = {"ntfy_url": url or None, "ntfy_types": json.dumps([t for t in types if t in NTFY_TYPES])}
        if not keep_token:
            values["ntfy_token"] = token or None
        self._set(**values)
