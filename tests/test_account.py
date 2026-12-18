"""Phase 5: shared settings, playlist places (with Jellyfin's copy) and server addresses."""

import http.client
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator import web  # noqa: E402
from media_coordinator.account import (Account, AccountError, decode_sessions, encode_sessions,  # noqa: E402
                                       merge_sessions, public_address)
from media_coordinator.auth import Auth  # noqa: E402
from media_coordinator.connections import Connections  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.devices import Devices  # noqa: E402
from media_coordinator.events import Events  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from tests.fakes import FakeJellyfin, FakeTA, FakeYouTube  # noqa: E402
from tests.test_watcher import CH_A, Browser, make_config  # noqa: E402

DAY_MS = 24 * 3600 * 1000


def note(playlist, video, at, done=False, name=None):
    return {"playlistId": playlist, "playlistName": name or f"List {playlist}", "videoId": video,
            "updatedAt": at, "done": done}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.events = Events(self.db)
        self.connections = Connections(self.db)
        self.stopping = threading.Event()
        self.cfg = types.SimpleNamespace(ta_public_url=None)
        self.account = Account(self.db, self.events, self.connections, self.cfg, self.stopping)

    def tearDown(self):
        self.stopping.set()
        self.db.close()
        self.tmp.cleanup()

    def told(self, kind):
        return [e["data"] for e in self.events.after(0, 200) if e["type"] == kind]


class SettingsTest(Fixture):
    def test_newest_change_per_key(self):
        answer = self.account.patch_settings({"settings": {"accent_color": "#336699", "autoplay": True},
                                              "updated_at": "2026-12-15T10:00:00+00:00"}, "Pixel")
        self.assertEqual(sorted(answer["applied"]), ["accent_color", "autoplay"])
        # the desktop changed autoplay later while offline; its older accent change loses
        answer = self.account.patch_settings({"settings": {"accent_color": "#000000", "autoplay": False},
                                              "updated": {"accent_color": "2026-12-15T09:00:00+00:00",
                                                          "autoplay": "2026-12-15T11:00:00+00:00"}}, "Desktop")
        self.assertEqual((answer["applied"], answer["kept"]), (["autoplay"], ["accent_color"]))
        self.assertEqual(answer["settings"], {"accent_color": "#336699", "autoplay": False})
        self.assertEqual(answer["updated"]["autoplay"], "2026-12-15T11:00:00+00:00")
        told = self.told("settings_changed")
        self.assertEqual(told[-1], {"keys": ["autoplay"], "settings": {"autoplay": False}, "device": "Desktop"})

    def test_null_takes_a_key_away_and_keeps_its_time(self):
        self.account.patch_settings({"settings": {"jrwi_show_color.7": {"main": "#112233", "accent": None}},
                                     "updated_at": "2026-12-15T10:00:00+00:00"}, "Pixel")
        self.account.patch_settings({"settings": {"jrwi_show_color.7": None},
                                     "updated_at": "2026-12-15T12:00:00+00:00"}, "Pixel")
        held = self.account.settings()
        self.assertNotIn("jrwi_show_color.7", held["settings"])
        self.assertIn("jrwi_show_color.7", held["updated"])
        late = self.account.patch_settings({"settings": {"jrwi_show_color.7": {"main": "#445566"}},
                                            "updated_at": "2026-12-15T11:00:00+00:00"}, "Desktop")
        self.assertEqual(late["kept"], ["jrwi_show_color.7"])
        self.assertNotIn("jrwi_show_color.7", late["settings"])

    def test_a_time_ahead_counts_as_now(self):
        self.account.patch_settings({"settings": {"seek_back_ms": 10000},
                                     "updated_at": "2099-01-01T00:00:00+00:00"}, "Pixel")
        answer = self.account.patch_settings({"settings": {"seek_back_ms": 5000}}, "Desktop")
        self.assertEqual(answer["settings"]["seek_back_ms"], 5000)

    def test_refused(self):
        for body in ({"accent_color": "#fff"}, {"settings": {"": 1}}, {"settings": {"a" * 129: 1}},
                     {"settings": {"a": 1}, "updated_at": "yesterday"},
                     {"settings": {"a": 1}, "updated": {"a": "2026-12-15T10:00:00"}},
                     {"settings": {"big": "x" * 70000}}):
            with self.assertRaises(AccountError, msg=str(body)[:60]):
                self.account.patch_settings(body, "Pixel")
        self.assertEqual(self.account.settings(), {"settings": {}, "updated": {}})


class PlaylistSessionsTest(Fixture):
    def test_the_librarys_rules(self):
        now = int(time.time() * 1000)
        merged = merge_sessions([note("a", "v1", now - 10), note("b", "v9", now - 40 * DAY_MS, done=True)],
                                [note("a", "v2", now - 5), note("c", "v3", now - 20)])
        self.assertEqual([(n["playlistId"], n["videoId"]) for n in merged], [("a", "v2"), ("c", "v3")])
        many = merge_sessions([note(f"p{i}", "v", now - i) for i in range(25)])
        self.assertEqual((len(many), many[-1]["playlistId"]), (20, "p19"))

    def test_put_keeps_the_newer(self):
        now = int(time.time() * 1000)
        answer = self.account.put_session("PL1", note("PL1", "v2", now), "Pixel")
        self.assertFalse(answer["kept"])
        answer = self.account.put_session("PL1", note("PL1", "v1", now - 1000), "Desktop")
        self.assertTrue(answer["kept"])
        self.assertEqual(answer["sessions"][0]["videoId"], "v2")
        self.assertEqual(len(self.told("playlist_session_changed")), 1)
        with self.assertRaises(AccountError):
            self.account.put_session("PL2", note("PL1", "v", now), "Pixel")
        with self.assertRaises(AccountError):
            self.account.put_session("PL1", {"playlistId": "PL1", "videoId": "v", "updatedAt": now}, "Pixel")

    def test_kotlinx_text(self):
        text = encode_sessions([note("a", "v", 5), note("b", "w", 6, done=True)])
        self.assertNotIn('"done":false', text)
        self.assertIn('"done":true', text)
        self.assertEqual(decode_sessions(text)[0]["done"], False)
        self.assertEqual(decode_sessions("not json"), [])
        self.assertEqual(decode_sessions('[{"playlistId": "x"}]'), [])


class JellyfinBridgeTest(Fixture):
    def setUp(self):
        super().setUp()
        self.jf = FakeJellyfin().start()
        self.jf.tokens.add("tok")
        self.connections.set_jellyfin(self.jf.url, "tok", "user-1", "coord")
        self.key = ("tubedroid", "user-1", "tubedroid")

    def tearDown(self):
        self.jf.stop()
        super().tearDown()

    def test_import_merge_and_write_back(self):
        now = int(time.time() * 1000)
        self.jf.display_prefs[self.key] = {"Id": "tubedroid", "SortBy": "SortName", "CustomPrefs": {
            "playlistSessions": encode_sessions([note("PL1", "old", now - 5000), note("PL2", "j2", now - 100)]),
            "somethingElse": "kept"}}
        self.account.put_session("PL1", note("PL1", "new", now), "Pixel")
        changed = self.account.sync_jellyfin()
        self.assertEqual(changed, 1)                       # PL2 came from Jellyfin
        self.assertEqual({n["playlistId"]: n["videoId"] for n in self.account.sessions()},
                         {"PL1": "new", "PL2": "j2"})
        written = self.jf.display_prefs[self.key]
        self.assertEqual(written["CustomPrefs"]["somethingElse"], "kept")
        self.assertEqual(written["SortBy"], "SortName")
        self.assertEqual({n["playlistId"]: n["videoId"] for n in decode_sessions(written["CustomPrefs"]["playlistSessions"])},
                         {"PL1": "new", "PL2": "j2"})
        posts = len(self.jf.prefs_posts)
        self.account.sync_jellyfin()                       # in step: nothing written
        self.assertEqual(len(self.jf.prefs_posts), posts)
        self.assertEqual(self.told("playlist_session_changed")[-1]["device"], "Jellyfin")

    def test_bridge_off_still_imports_once(self):
        now = int(time.time() * 1000)
        self.jf.display_prefs[self.key] = {"CustomPrefs": {"playlistSessions": encode_sessions([note("PL9", "x", now)])}}
        self.account.set_bridge(False)
        self.account.start()
        deadline = time.time() + 10
        while not self.account.sessions() and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.account.sessions()[0]["playlistId"], "PL9")
        self.assertEqual(self.jf.prefs_posts, [])


class ServersTest(Fixture):
    def test_addresses(self):
        self.assertEqual(self.account.servers(), {"tubearchivist": None, "archiver": None, "jellyfin": None})
        self.cfg.ta_public_url = "http://192.168.1.10:8000"
        self.connections.set_archiver("http://jrwi-archiver:8090", "t")        # a Docker-only name
        self.connections.set_jellyfin("http://media.example.test:8096/", "t", "u", "n")
        servers = self.account.servers()
        self.assertEqual(servers["tubearchivist"], {"url": "http://192.168.1.10:8000"})
        self.assertIsNone(servers["archiver"])
        self.assertEqual(servers["jellyfin"], {"url": "http://media.example.test:8096"})
        self.account.set_server_address("archiver", "http://archive.example.test:8090/")
        self.assertEqual(self.account.servers()["archiver"], {"url": "http://archive.example.test:8090"})
        self.assertNotIn("token", json.dumps(self.account.servers()))

    def test_public_address(self):
        for url, ok in (("http://127.0.0.1:8000", False), ("http://localhost:8000", False), ("http://tubearchivist:8000", False),
                        ("ftp://a.example", False), ("http://10.0.0.2", True), ("https://a.example.test/", True)):
            self.assertEqual(public_address(url) is not None, ok, url)


class ApiTest(Fixture):
    password = "correct horse"

    def setUp(self):
        super().setUp()
        self.ta = FakeTA().start()
        self.yt = FakeYouTube().start()
        self.ta.add_channel(CH_A, "Alpha")
        self.yt.set_feed(CH_A, "all", [])
        cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, ta_token=None)
        auth = Auth(cfg, self.db)
        self.watcher = Watcher(cfg, self.db, ta=TubeArchivist(cfg.ta_url, auth.token))
        self.watcher.last_loop = time.time() + 10 ** 9
        devices = Devices(self.db)
        services = web.Services(self.connections, account=self.account)
        self.server = web.make_server(cfg, self.db, self.watcher, auth, devices, services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.browser = Browser(self.port)
        _, self.token = devices.create("Pixel", "app")

    def tearDown(self):
        self.watcher.stop()
        self.server.shutdown()
        self.server.server_close()
        self.ta.stop()
        self.yt.stop()
        super().tearDown()

    def call(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request(method, path, body=json.dumps(body) if body is not None else None,
                     headers={"Authorization": f"Bearer {self.token}"})
        response = conn.getresponse()
        answer = json.loads(response.read() or b"null")
        conn.close()
        return response.status, answer

    def test_the_calls(self):
        _, ping = self.call("GET", "/api/ping")
        self.assertEqual(ping["contract"], "0.10")
        for name in ("settings", "playlist_sessions", "server_addresses"):
            self.assertIn(name, ping["features"])
        status, answer = self.call("PATCH", "/api/settings", {"settings": {"autoplay": True}})
        self.assertEqual((status, answer["settings"], answer["applied"]), (200, {"autoplay": True}, ["autoplay"]))
        self.assertEqual(self.told("settings_changed")[-1]["device"], "Pixel")
        self.assertEqual(self.call("GET", "/api/settings")[1]["settings"], {"autoplay": True})
        status, answer = self.call("PATCH", "/api/settings", {"autoplay": True})
        self.assertEqual((status, answer["code"]), (400, "bad_request"))
        now = int(time.time() * 1000)
        status, answer = self.call("PUT", "/api/playlist-sessions/PL%201", note("PL 1", "v", now))
        self.assertEqual((status, answer["sessions"][0]["playlistId"]), (200, "PL 1"))
        self.assertEqual(self.call("GET", "/api/playlist-sessions")[1]["sessions"][0]["videoId"], "v")
        self.assertEqual(self.call("GET", "/api/servers"), (200, {"tubearchivist": None, "archiver": None,
                                                                  "jellyfin": None}))

    def test_the_settings_page(self):
        self.browser.post("/setup", {"password": self.password, "password2": self.password, "token": "secret-token"})
        status, _, _ = self.browser.post("/settings/account", {"tubearchivist": "http://192.168.1.10:8000",
                                                               "archiver": "", "jellyfin": "", "bridge": "on"})
        self.assertEqual(self.account.servers()["tubearchivist"], {"url": "http://192.168.1.10:8000"})
        self.assertTrue(self.account.bridge_on())
        self.browser.post("/settings/account", {"tubearchivist": "server:8000"})
        self.assertEqual(self.account.servers()["tubearchivist"], {"url": "http://192.168.1.10:8000"})
        self.browser.post("/settings/account", {"tubearchivist": ""})       # bridge box unticked
        self.assertFalse(self.account.bridge_on())
        _, _, page = self.browser.get("/settings")
        self.assertIn("<h2>Account</h2>", page)
        self.assertIn("Read Jellyfin's playlist places now", page)


    def test_notification_choices_without_a_topic(self):
        """0.11.1: choices saved with no topic address were shown as the defaults again."""
        self.browser.post("/setup", {"password": self.password, "password2": self.password, "token": "secret-token"})
        _, _, page = self.browser.post("/settings/ntfy", {"url": "", "token": "", "type_video_removed": "on"})
        self.assertEqual(self.connections.ntfy_types(), ["video_removed"])
        _, _, page = self.browser.get("/settings")
        self.assertIn("there's no topic address", page.replace("There&#x27;s", "there's").replace("There's", "there's"))
        self.assertIn('name="type_video_removed" checked', page)
        self.assertIn('name="type_video_downloaded" >', page)

    def test_an_empty_form_changes_nothing(self):
        self.browser.post("/setup", {"password": self.password, "password2": self.password, "token": "secret-token"})
        self.browser.post("/settings/account", {"tubearchivist": "http://192.168.1.10:8000", "bridge": "on"})
        self.connections.set_ntfy("https://ntfy.example.test/topic", None, ["ta_blocked"])
        for what in ("ntfy", "account", "progress", "archiver", "jellyfin"):
            self.browser.post(f"/settings/{what}", {})
        self.assertEqual(self.connections.ntfy()["url"], "https://ntfy.example.test/topic")
        self.assertEqual(self.account.servers()["tubearchivist"], {"url": "http://192.168.1.10:8000"})
        self.assertTrue(self.account.bridge_on())
        _, _, page = self.browser.get("/settings")
        self.assertIn("The form arrived empty", page)

    def test_a_chunked_form(self):
        self.browser.post("/setup", {"password": self.password, "password2": self.password, "token": "secret-token"})
        body = b"url=https%3A%2F%2Fntfy.example.test%2Fchunked&token=&type_ta_blocked=on"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.putrequest("POST", "/settings/ntfy")
        conn.putheader("Cookie", self.browser.cookie)
        conn.putheader("Content-Type", "application/x-www-form-urlencoded")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        for part in (body[:20], body[20:]):
            conn.send(f"{len(part):x}\r\n".encode() + part + b"\r\n")
        conn.send(b"0\r\n\r\n")
        conn.getresponse().read()
        conn.close()
        self.assertEqual(self.connections.ntfy()["url"], "https://ntfy.example.test/chunked")


if __name__ == "__main__":
    unittest.main()
