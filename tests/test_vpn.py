"""A new VPN server for TubeArchivist's gluetun when YouTube blocks it, or when asked (0.21.0)."""

import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator.connections import Connections  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.events import Events  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.vpn import Gluetun, GluetunError, VpnSwitcher  # noqa: E402
from media_coordinator import web  # noqa: E402
from media_coordinator.auth import Auth  # noqa: E402
from media_coordinator.devices import Devices  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from tests.fakes import FakeGluetun, FakeTA, FakeYouTube  # noqa: E402
from tests.test_watcher import CH_A, Browser, make_config  # noqa: E402


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.events = Events(self.db)
        self.connections = Connections(self.db)
        self.ta = FakeTA().start()
        self.gluetun = FakeGluetun().start()
        self.connections.set_gluetun(self.gluetun.url, "gluetun-key")
        self.now = [1_900_000_000.0]
        self.said = []
        self.vpn = VpnSwitcher(self.db, self.events, TubeArchivist(self.ta.url, "secret-token"), self.connections,
                               threading.Event(), say=lambda level, text: self.said.append((level, text)),
                               clock=lambda: self.now[0], wait=lambda seconds: None)

    def tearDown(self):
        self.ta.stop()
        self.gluetun.stop()
        self.db.close()
        self.tmp.cleanup()

    def changed(self):
        return [e["data"] for e in self.events.after(0, 100) if e["type"] == "vpn_server_changed"]

    def block_403(self, video_id):
        self.ta.queue[video_id] = {"youtube_id": video_id, "status": "pending", "auto_start": False,
                                   "message": "ERROR: [youtube] x: Unable to download video data: HTTP Error 403: Forbidden"}


class SwitchTest(Fixture):
    def test_a_switch_reconnects_and_carries_on(self):
        result = self.vpn.switch("asked", "Pixel")
        self.assertEqual((result["from"]["public_ip"], result["to"]["public_ip"]), ("203.0.113.1", "203.0.113.2"))
        puts = [body for method, path, body in self.gluetun.calls if method == "PUT"]
        self.assertEqual(puts, [{"status": "stopped"}, {"status": "running"}])
        self.assertEqual(self.ta.started, ["download_pending"])
        self.assertEqual(self.changed()[0]["by"], "Pixel")
        self.assertEqual(self.vpn.history()[0]["to"]["city"], "Stockholm")

    def test_the_same_address_is_tried_again(self):
        self.gluetun.addresses = ["203.0.113.1", "203.0.113.9"]   # lands on the same one first
        result = self.vpn.switch("asked", "Pixel")
        self.assertEqual((result["to"]["public_ip"], result["tries"], result["same_address"]), ("203.0.113.9", 2, False))

    def test_a_wrong_key_is_said(self):
        self.connections.set_gluetun(self.gluetun.url, "wrong")
        with self.assertRaises(GluetunError) as caught:
            self.vpn.switch("asked", "Pixel")
        self.assertIn("refused the API key", str(caught.exception))
        self.assertEqual(self.ta.started, [])

    def test_an_unreachable_gluetun_is_said(self):
        with self.assertRaises(GluetunError):
            Gluetun("http://127.0.0.1:1", "k", timeout=1).status()


class BlocksTest(Fixture):
    def test_bot_detection_switches_up_to_the_attempts(self):
        self.vpn.heard({"type": "ta_blocked", "data": {"name": "download_pending", "label": "The download queue"}})
        self.vpn.handle(*self.vpn.triggers.pop())
        self.assertEqual(len(self.changed()), 1)
        self.now[0] += 60                                     # within the settling time: the same block
        self.vpn.handle("bot detection", {"task": "download_pending"})
        self.assertEqual(len(self.changed()), 1)
        self.now[0] += 600
        self.vpn.handle("bot detection", {"task": "update_subscribed"})
        self.assertEqual(len(self.changed()), 2)
        self.assertIn("update_subscribed", self.ta.started)
        self.now[0] += 600
        self.vpn.handle("bot detection", {"task": "download_pending"})   # 2 of 2 used
        self.assertEqual(len(self.changed()), 2)
        self.assertTrue(any("not switching again" in text for _, text in self.said))
        self.now[0] += 7 * 3600                               # a new spell after 6 quiet hours
        self.vpn.handle("bot detection", {"task": "download_pending"})
        self.assertEqual(len(self.changed()), 3)

    def test_a_download_after_a_switch_ends_the_spell(self):
        self.vpn.set_attempts(1)
        self.vpn.handle("bot detection", {})
        self.now[0] += 600
        self.ta.add_video("Fresh000001", downloaded=int(self.now[0]))
        self.vpn.downloads_again()
        self.assertIsNone(self.vpn.spell())
        self.vpn.handle("bot detection", {})
        self.assertEqual(len(self.changed()), 2)

    def test_0_attempts_never_switches(self):
        self.vpn.set_attempts(0)
        self.vpn.handle("bot detection", {})
        self.assertEqual(self.changed(), [])

    def test_403_downloads_switch_and_go_first(self):
        self.block_403("Old00000001")
        self.vpn.look_for_403s()                              # the first look only notes what's there
        self.assertEqual(self.vpn.triggers, [])
        self.block_403("New00000001")
        self.ta.queue["Other000001"] = {"youtube_id": "Other000001", "status": "pending", "message": "Video unavailable"}
        self.vpn.look_for_403s()
        self.assertEqual(self.vpn.triggers, [("HTTP 403", {"videos": ["New00000001"]})])
        self.vpn.handle(*self.vpn.triggers.pop())
        self.assertEqual(len(self.changed()), 1)
        item = self.ta.queue["New00000001"]
        self.assertEqual((item["message"], item["auto_start"]), (None, True))   # error cleared, put first
        self.assertEqual(self.ta.queue["Other000001"]["message"], "Video unavailable")
        self.now[0] += 600
        self.block_403("New00000001")                         # the same video fails again: a new block
        self.vpn.look_for_403s()
        self.assertEqual(self.vpn.triggers, [("HTTP 403", {"videos": ["New00000001"]})])


class PagesTest(Fixture):
    password = "correct horse"

    def setUp(self):
        super().setUp()
        import http.client
        import time
        self.http = http.client
        self.yt = FakeYouTube().start()
        self.ta.add_channel(CH_A, "Alpha")
        self.yt.set_feed(CH_A, "all", [])
        cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, ta_token=None)
        auth = Auth(cfg, self.db)
        self.watcher = Watcher(cfg, self.db, ta=TubeArchivist(cfg.ta_url, auth.token), events=self.events)
        self.watcher.last_loop = time.time() + 10 ** 9
        self.devices = Devices(self.db)
        services = web.Services(self.connections)
        services.vpn = self.vpn
        self.server = web.make_server(cfg, self.db, self.watcher, auth, self.devices, services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.browser = Browser(self.port)
        self.browser.post("/setup", {"password": self.password, "password2": self.password, "token": "secret-token"})
        _, self.token = self.devices.create("Pixel", "app")

    def tearDown(self):
        self.watcher.stop()
        self.server.shutdown()
        self.server.server_close()
        self.yt.stop()
        super().tearDown()

    def call(self, method, path):
        conn = self.http.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request(method, path, headers={"Authorization": f"Bearer {self.token}"})
        response = conn.getresponse()
        answer = json.loads(response.read() or b"null")
        conn.close()
        return response.status, answer

    def wait_for_switch(self):
        import time
        for _ in range(100):
            if self.changed() and not self.vpn.state["switching"]:
                return
            time.sleep(0.05)
        self.fail("no switch")

    def test_the_api(self):
        self.assertIn("vpn_switch", self.call("GET", "/api/ping")[1]["features"])
        status, state = self.call("GET", "/api/vpn")
        self.assertEqual((status, state["status"], state["address"]["public_ip"], state["attempts"]),
                         (200, "running", "203.0.113.1", 2))
        self.assertEqual(self.call("POST", "/api/vpn/switch"), (202, {"started": True}))
        self.wait_for_switch()
        self.assertEqual(self.call("GET", "/api/vpn")[1]["last"]["by"], "Pixel")
        self.connections.set_gluetun(None, None)
        self.assertEqual(self.call("GET", "/api/vpn")[0], 404)
        self.assertNotIn("vpn_switch", self.call("GET", "/api/ping")[1]["features"])

    def test_the_settings_page(self):
        page = self.browser.get("/settings")[2]
        self.assertIn("on <b>203.0.113.1</b> in Stockholm, Sweden", page)
        self.assertNotIn("gluetun-key", page)                               # the key is never shown
        self.browser.post("/settings/gluetun", {"url": self.gluetun.url, "key": "", "attempts": "3"})
        self.assertEqual((self.vpn.attempts(), self.connections.gluetun()["key"]), (3, "gluetun-key"))
        self.browser.post("/settings/gluetun", {"url": self.gluetun.url, "key": "wrong", "attempts": "3"})
        self.assertEqual(self.connections.gluetun()["key"], "gluetun-key")  # refused: not saved
        self.browser.post("/settings/gluetun/switch", {"go": "1"})
        self.wait_for_switch()
        self.assertEqual(self.vpn.history()[0]["by"], "the web page")


if __name__ == "__main__":
    unittest.main()
