"""Channels' subscriber counts from the YouTube Data API, looked up by the feed reader (0.25.0)."""

import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator import web  # noqa: E402
from media_coordinator.auth import Auth  # noqa: E402
from media_coordinator.connections import Connections  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.devices import Devices  # noqa: E402
from media_coordinator.events import Events  # noqa: E402
from media_coordinator.lists import Lists  # noqa: E402
from media_coordinator.reader import CoordinatorClient, FeedReader  # noqa: E402
from media_coordinator.subscribers import SubscriberWatch  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from media_coordinator.youtube_counts import YouTubeCounts  # noqa: E402
from tests.fakes import FakeTA, FakeYouTube  # noqa: E402
from tests.test_watcher import Browser, make_config  # noqa: E402

KEY = "a-made-up-key-for-the-tests-0123456789"


def channel(n: int) -> str:
    return f"UC{n:022d}"


class CountsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.events = Events(self.db)
        self.connections = Connections(self.db)
        self.ta = FakeTA().start()
        self.yt = FakeYouTube().start()
        self.yt.api_key = KEY
        for n in range(120):
            self.ta.add_channel(channel(n), f"Channel {n}")
            self.yt.set_feed(channel(n), "all", [])
            self.yt.statistics[channel(n)] = {"subscriberCount": str(1000 + n * 10), "hiddenSubscriberCount": False}
        self.now = [time.time()]
        cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, ta_token=None)
        auth = Auth(cfg, self.db)
        self.watcher = Watcher(cfg, self.db, ta=TubeArchivist(cfg.ta_url, auth.token), events=self.events)
        self.watcher.last_loop = time.time() + 10 ** 9
        self.devices = Devices(self.db)
        self.watch = SubscriberWatch(self.db, self.watcher.ta, threading.Event(), clock=lambda: self.now[0])
        self.lists = Lists(self.db, self.events, self.watcher.ta, threading.Event(), clock=lambda: self.now[0])
        self.counts = YouTubeCounts(self.db, self.connections, self.watcher, clock=lambda: self.now[0])
        services = web.Services(self.connections, lists=self.lists)
        services.counts = self.counts
        self.server = web.make_server(cfg, self.db, self.watcher, auth, self.devices, services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.browser = Browser(self.port)
        self.browser.post("/setup", {"password": "correct horse", "password2": "correct horse",
                                     "token": "secret-token"})
        _, self.feeds_token = self.devices.create("reader", "feeds")
        _, self.app_token = self.devices.create("Pixel", "app")
        self.reader = FeedReader(cfg, CoordinatorClient(f"http://127.0.0.1:{self.port}", timeout=10),
                                 token=self.feeds_token)
        self.watch.check()

    def tearDown(self):
        self.watcher.stop()
        self.server.shutdown()
        self.server.server_close()
        self.ta.stop()
        self.yt.stop()
        self.db.close()
        self.tmp.cleanup()

    def lookups(self) -> list[str]:
        return [r for r in self.yt.requests if r.startswith("/youtube/v3/channels")]

    def call(self, method, path, body=None, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        conn.request(method, path, body=json.dumps(body) if body is not None else None,
                     headers={"Authorization": f"Bearer {token or self.app_token}", "Content-Type": "application/json"})
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, json.loads(raw) if raw else None

    def look_up_all(self):
        while self.counts.claim() is not None:
            self.counts.job = None                       # only a look: hand it out again
            self.assertTrue(self.reader.read_one(wait=0))

    def listed(self) -> dict:
        self.lists.read_sizes()
        return {c["channel_id"]: c for c in self.lists.channel_sizes("subscribers")["channels"]}

    def test_nothing_without_a_key(self):
        self.reader.read_one(wait=0)
        self.assertEqual(self.lookups(), [])
        self.assertIn("No key saved", self.browser.get("/settings")[2])
        self.assertEqual(self.listed()[channel(3)]["subscribers_source"], "tubearchivist")

    def test_every_channel_once_a_day_in_calls_of_50(self):
        self.browser.post("/settings/youtube", {"key": KEY})
        self.assertIn("The feed reader tries it", self.browser.get("/settings")[2])
        self.look_up_all()
        self.assertEqual(len(self.lookups()), 3)          # 120 channels
        self.assertEqual(self.watcher.api_calls_today(), 3)
        page = self.browser.get("/settings")[2]
        self.assertIn("The key works.", page)
        self.assertIn("Counts for 120 of 120 channels", page)
        self.assertNotIn(KEY, page)                       # the key is never shown
        got = self.listed()
        self.assertEqual((got[channel(7)]["subscribers"], got[channel(7)]["subscribers_source"]), (1070, "youtube"))
        self.now[0] += 12 * 3600
        self.watch.check()
        self.assertIsNone(self.counts.claim())
        self.now[0] += 13 * 3600
        self.yt.statistics[channel(7)]["subscriberCount"] = "2510000"
        self.look_up_all()
        self.assertEqual(len(self.lookups()), 6)
        self.assertEqual(self.listed()[channel(7)]["subscribers"], 2_510_000)
        self.now[0] += 5
        self.browser.post("/settings/youtube/read", {"go": "1"})
        self.look_up_all()
        self.assertEqual(len(self.lookups()), 9)

    def test_tubearchivists_0_hidden_and_gone_channels(self):
        self.ta.channels[1]["channel_subs"] = 0            # TubeArchivist got none
        self.ta.channels[2]["channel_subs"] = 0
        self.yt.statistics[channel(2)] = {"subscriberCount": "0", "hiddenSubscriberCount": True}
        del self.yt.statistics[channel(4)]                 # not on YouTube any more
        self.counts.set_key(KEY)
        self.look_up_all()
        got = self.listed()
        self.assertEqual((got[channel(1)]["subscribers"], got[channel(1)]["subscribers_kept"]), (1010, False))
        self.assertEqual((got[channel(2)]["subscribers"], got[channel(2)]["subscribers_source"]), (1000, "kept"))
        self.assertEqual((got[channel(4)]["subscribers"], got[channel(4)]["subscribers_source"]),
                         (1000, "tubearchivist"))
        summary = self.counts.summary()
        self.assertEqual((summary["counts"], summary["hidden"], summary["missing"]), (118, 1, 1))
        # The lookups stop: after 3 days TubeArchivist's count again, or the last one while it says 0.
        self.now[0] += 3 * 24 * 3600 + 60
        got = self.listed()
        self.assertEqual(got[channel(7)]["subscribers_source"], "tubearchivist")
        self.assertEqual((got[channel(1)]["subscribers"], got[channel(1)]["subscribers_source"]), (1010, "kept"))
        # The key forgotten: at once.
        self.browser.post("/settings/youtube", {"remove": "1"})
        self.assertIsNone(self.connections.youtube_key())
        self.assertEqual(self.counts.summary()["counts"], 0)

    def test_a_refused_key_is_said_and_tried_hourly(self):
        self.browser.post("/settings/youtube", {"key": "wrong-key-wrong-key-wrong-key"})
        self.assertTrue(self.reader.read_one(wait=0))
        page = self.browser.get("/settings")[2]
        self.assertIn("API key not valid: (the key)", page)   # the message never holds the key
        self.assertNotIn("wrong-key", page)
        self.assertIsNone(self.counts.claim())
        self.now[0] += 3601
        self.assertIsNotNone(self.counts.claim())
        self.browser.post("/settings/youtube", {"key": KEY})   # a new one is tried at once
        self.look_up_all()
        self.assertIn("The key works.", self.browser.get("/settings")[2])
        self.browser.post("/settings/youtube", {"key": "no"})
        self.browser.post("/settings/youtube", {"key": ""})
        self.assertEqual(self.connections.youtube_key(), KEY)

    def test_the_allowance_and_a_reader_that_dies(self):
        self.counts.set_key(KEY)
        self.assertIsNotNone(self.counts.claim())
        self.assertIsNone(self.counts.claim())             # handed out: not twice
        self.now[0] += 121
        self.assertIsNotNone(self.counts.claim())
        self.now[0] += 121
        self.watcher.count_api_calls(self.watcher.cfg.api_daily_limit)
        self.assertIsNone(self.counts.claim())

    def test_only_channels_asked_for_and_only_the_feed_reader(self):
        self.counts.set_key(KEY)
        self.assertEqual(self.call("GET", "/api/feeds/next?counts=yes")[0], 403)
        self.assertEqual(self.call("POST", "/api/feeds/counts", {"status": "ok"})[0], 403)
        # An older feed reader doesn't say counts=yes, and gets feeds only.
        status, answer = self.call("GET", "/api/feeds/next?wait=0", token=self.feeds_token)
        self.assertNotIn("counts", answer or {})
        status, answer = self.call("GET", "/api/feeds/next?wait=0&counts=yes", token=self.feeds_token)
        ids = answer["counts"]["channel_ids"]
        self.assertEqual((status, len(ids), answer["counts"]["api_key"]), (200, 50, KEY))
        report = {"status": "ok", "counts": [{"channel_id": ids[0], "subscribers": 5, "hidden": False},
                                             {"channel_id": ids[1], "subscribers": -4},
                                             {"channel_id": "UCnobody", "subscribers": 5}, 7]}
        self.assertEqual(self.call("POST", "/api/feeds/counts", report, token=self.feeds_token), (200, {"kept": 2}))
        self.assertEqual(self.call("POST", "/api/feeds/counts", report, token=self.feeds_token), (200, {"kept": 0}))
        rows = {r["channel_id"]: r["subs"] for r in self.db.all("SELECT * FROM youtube_counts")}
        self.assertEqual((rows[ids[0]], rows[ids[1]], "UCnobody" in rows), (5, None, False))
        self.assertEqual(self.call("POST", "/api/feeds/counts", {"status": "maybe"}, token=self.feeds_token)[0], 400)

    def test_a_failed_feed_uses_the_saved_key(self):
        self.counts.set_key(KEY)
        self.look_up_all()
        while self.watcher.step():
            pass
        self.watcher.request_check()
        status, answer = self.call("GET", "/api/feeds/next?wait=0&counts=yes", token=self.feeds_token)
        self.assertEqual((status, answer["feed"]["api_allowed"], answer["feed"]["api_key"]), (200, True, KEY))
        feed = answer["feed"]
        self.yt.set_feed(feed["channel_id"], "all", [], status=404)
        result = self.reader.read({**feed, "kind": "all"})
        self.assertEqual((result["status"], result["source"], result["api_calls"]), ("ok", "api", 1))


if __name__ == "__main__":
    unittest.main()
