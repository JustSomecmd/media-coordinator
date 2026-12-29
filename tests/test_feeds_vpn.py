"""A new VPN server for the feed reader's own gluetun when YouTube turns it away (0.33.0)."""

import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator import web, youtube  # noqa: E402
from media_coordinator.__main__ import connect_checks  # noqa: E402
from media_coordinator.auth import Auth  # noqa: E402
from media_coordinator.connections import Connections  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.devices import Devices  # noqa: E402
from media_coordinator.events import Events  # noqa: E402
from media_coordinator.feeds_vpn import FeedsVpn  # noqa: E402
from media_coordinator.lists import Lists  # noqa: E402
from media_coordinator.notify import message_for  # noqa: E402
from media_coordinator.reader import CoordinatorClient, FeedReader  # noqa: E402
from media_coordinator.subscribers import SubscriberWatch  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.vpn import VpnSwitcher  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from media_coordinator.youtube_channels import YouTubeChannels  # noqa: E402
from tests.fakes import FakeGluetun, FakeTA, FakeYouTube  # noqa: E402
from tests.test_removed import BOT, GONE  # noqa: E402
from tests.test_watcher import CH_A, Browser, make_config  # noqa: E402

VIDEO = "Gone0000001"
OK = {"status": "ok"}


def refused(why="HTTP 429", **more):
    return {"status": "error", "error": "YouTube answered 429", "refused": why, **more}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.events = Events(self.db)
        self.connections = Connections(self.db)
        self.ta, self.yt = FakeTA().start(), FakeYouTube().start()
        self.gluetun = FakeGluetun().start()                      # the feed reader's
        self.connections.set_feeds_gluetun(self.gluetun.url, "gluetun-key")
        self.ta.add_channel(CH_A, "Alpha")
        cfg = self.cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, ta_token=None)
        self.auth = Auth(cfg, self.db)
        self.client = TubeArchivist(cfg.ta_url, self.auth.token)
        self.watcher = Watcher(cfg, self.db, ta=self.client, events=self.events)
        self.watcher.last_loop = time.time() + 10 ** 9
        self.now = [1_900_000_000.0]
        self.said, self.again = [], []
        self.vpn = FeedsVpn(self.db, self.events, self.client, self.connections, threading.Event(),
                            say=lambda level, text: self.said.append(text), clock=lambda: self.now[0],
                            wait=lambda seconds: None, feeds=lambda: self.again.append("feeds"))

    def tearDown(self):
        self.watcher.stop()
        for fake in (self.ta, self.yt, self.gluetun):
            fake.stop()
        self.db.close()
        self.tmp.cleanup()

    def changed(self, kind="feeds_vpn_changed"):
        return [e["data"] for e in self.events.after(0, 100) if e["type"] == kind]

    def block(self, why="bot detection"):
        for video in ("Gone0000001", "Gone0000002"):
            self.vpn.heard_from("videos", refused(why, video_id=video))

    def feeds(self, count):
        for n in range(count):
            self.db.execute("INSERT INTO feeds(channel_id, kind, next_poll) VALUES(?, 'all', 0)", (f"UC{n}",))


class WhenTest(Fixture):
    def test_bot_detection_on_two_videos(self):
        self.vpn.heard_from("videos", refused("bot detection", video_id="Gone0000001"))
        self.vpn.heard_from("videos", refused("bot detection", video_id="Gone0000001"))
        self.assertFalse(self.vpn.paused())                       # it may be that video alone
        self.vpn.heard_from("videos", refused("bot detection", video_id="Gone0000002"))
        self.assertTrue(self.vpn.paused())
        self.vpn.run_pending()
        self.assertFalse(self.vpn.paused())
        data = self.changed()[0]
        self.assertEqual((data["why"], data["by"], data["to"]["public_ip"]),
                         ("bot detection", "automatic, 1 of 2", "203.0.113.2"))
        self.assertEqual(self.again, ["feeds"])                   # what failed is asked again
        self.assertEqual((self.ta.started, self.changed("vpn_server_changed")), ([], []))   # nothing of TubeArchivist's
        self.assertIsNone(VpnSwitcher(self.db, None, None, self.connections, threading.Event()).spell())

    def test_three_feeds_in_a_row(self):
        self.feeds(9)
        for channel in ("UC1", "UC1", "UC1", "UC2"):              # the same channel over and over isn't a block
            self.vpn.heard_from("feeds", refused(channel_id=channel))
        self.vpn.heard_from("feeds", OK)
        for channel in ("UC3", "UC4"):
            self.vpn.heard_from("feeds", refused(channel_id=channel))
        self.assertFalse(self.vpn.paused())
        self.vpn.heard_from("feeds", refused(channel_id="UC5"))
        self.assertTrue(self.vpn.paused())

    def test_other_errors_dont_count(self):
        self.feeds(1)
        for part in ("feeds", "channels", "videos"):
            self.vpn.heard_from(part, {"status": "error", "error": "YouTube answered 404", "refused": None})
            self.vpn.heard_from(part, {"status": "error", "error": "from an older feed reader"})
        self.assertFalse(self.vpn.paused())
        self.assertEqual([youtube.FeedError("", s).refused for s in (None, 404, 500, 403, 429, 503)],
                         [None, None, None, "HTTP 403", "HTTP 429", "HTTP 503"])

    def test_503_only_after_the_feeds_were_left_alone_once(self):
        """0.35.0: it can be YouTube's own trouble, which a new server doesn't help."""
        self.feeds(9)
        holds = [1]
        self.vpn.holds = lambda: holds[0]
        for part in ("channels", "videos", "videos"):
            self.vpn.heard_from(part, refused("HTTP 503", video_id=str(len(self.said)), channel_id="UC1"))
        for channel in ("UC1", "UC2", "UC3"):
            self.vpn.heard_from("feeds", refused("HTTP 503", channel_id=channel))
        self.assertFalse(self.vpn.paused())
        holds[0] = 2
        for channel in ("UC4", "UC5"):
            self.vpn.heard_from("feeds", refused("HTTP 503", channel_id=channel))
        self.assertFalse(self.vpn.paused())
        self.vpn.heard_from("feeds", refused("HTTP 503", channel_id="UC6"))
        self.assertTrue(self.vpn.paused())

    def test_up_to_the_attempts(self):
        def block(after):
            self.now[0] += after
            self.block()
            self.vpn.run_pending()
            return len(self.changed())
        self.assertEqual([block(1), block(60), block(3600), block(3600)], [1, 2, 2, 2])
        self.assertEqual(sum("not switching again" in text for text in self.said), 1)
        self.assertEqual(block(5 * 3600), 3)                      # 6 hours after the last new server

    def test_working_again_ends_the_spell(self):
        self.block()
        self.vpn.run_pending()
        self.now[0] += 60
        self.vpn.heard_from("videos", OK)                         # too soon to say
        self.assertEqual(self.vpn.spell()["used"], 1)
        self.now[0] += 600
        self.vpn.heard_from("feeds", OK)                          # not what was turned away
        self.assertIsNotNone(self.vpn.spell())
        self.vpn.heard_from("videos", OK)
        self.assertIsNone(self.vpn.spell())

    def test_never_by_itself_with_0_or_without_gluetun(self):
        self.vpn.set_attempts(0)
        self.block()
        self.vpn.set_attempts(2)
        self.connections.set_feeds_gluetun(None, None)
        self.block()
        self.assertFalse(self.vpn.paused())

    def test_not_on_tubearchivists_address(self):
        other = FakeGluetun(addresses=["203.0.113.2"]).start()
        try:
            self.connections.set_gluetun(other.url, "gluetun-key")
            result = self.vpn.switch("asked", "the web page")
            self.assertEqual((result["to"]["public_ip"], result["tries"]), ("203.0.113.3", 2))
            self.assertEqual([c for c in other.calls if c[0] == "PUT"], [])
        finally:
            other.stop()

    def test_a_gluetun_that_fails_lets_the_reader_go_on(self):
        self.connections.set_feeds_gluetun(self.gluetun.url, "wrong")
        self.block()
        self.vpn.run_pending()
        self.assertFalse(self.vpn.paused())
        self.assertIn("for the feed reader", self.said[-1])
        self.assertEqual(self.again, [])

    def test_the_notification(self):
        self.assertEqual(message_for({"type": "feeds_vpn_changed", "data": {
            "why": "bot detection", "by": "automatic, 1 of 2", "to": {"public_ip": "203.0.113.2"}}}, None)["title"],
            "New VPN server for the feed reader")


class ThroughTheApiTest(Fixture):
    def setUp(self):
        super().setUp()
        self.vpn.clock = time.time
        self.watch = SubscriberWatch(self.db, self.client, threading.Event())
        self.lists = Lists(self.db, self.events, self.client, threading.Event())
        services = web.Services(self.connections, lists=self.lists)
        self.checks = self.lists.checks = services.removed_checks = connect_checks(self.db, self.events, lambda *a: None)
        self.on_youtube = services.on_youtube = YouTubeChannels(self.db, self.watcher)
        services.feeds_vpn = self.vpn
        self.vpn.again = [self.watcher.failed_feeds_again, self.on_youtube.try_again, self.checks.try_again]
        self.devices = Devices(self.db)
        self.server = web.make_server(self.cfg, self.db, self.watcher, self.auth, self.devices, services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.browser = Browser(self.server.server_address[1])
        self.browser.post("/setup", {"password": "correct horse", "password2": "correct horse", "token": "secret-token"})
        self.reader = FeedReader(self.cfg, CoordinatorClient(f"http://127.0.0.1:{self.server.server_address[1]}"),
                                 token=self.devices.create("ta-feedwatch", "feeds")[1])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def test_videos_turned_away_are_asked_again_from_the_new_address(self):
        self.checks.follow([VIDEO, "Gone0000002"], quiet=True)
        self.yt.videos[VIDEO] = self.yt.videos["Gone0000002"] = BOT
        self.assertTrue(self.reader.read_one(wait=0))
        self.assertGreater(self.checks.retry_at, time.time() + 800)
        self.assertFalse(self.vpn.paused())
        self.checks.retry_at = self.checks.next_job = 0
        self.assertTrue(self.reader.read_one(wait=0))
        self.assertFalse(self.reader.read_one(wait=0))            # nothing while the VPN is down
        self.vpn.run_pending()
        self.assertEqual(self.checks.retry_at, 0)
        self.yt.videos[VIDEO] = self.yt.videos["Gone0000002"] = GONE
        self.checks.next_job = 0
        self.assertTrue(self.reader.read_one(wait=0))
        self.assertEqual(self.checks.summary()["listed"], 1)

    def test_a_channels_page_turned_away(self):
        self.watch.check()
        self.yt.channels[CH_A] = {"status": 429}
        self.assertTrue(self.reader.read_one(wait=0))
        self.assertGreater(self.on_youtube.retry_at, 0)
        self.vpn.run_pending()
        self.assertEqual((self.changed()[0]["why"], self.on_youtube.retry_at), ("HTTP 429", 0))

    def test_feeds_turned_away(self):
        self.watcher.sync_channels()
        self.db.execute("UPDATE feeds SET next_poll=0")
        self.yt.feeds[f"channel_id={CH_A}"] = (429, b"")
        self.assertTrue(self.reader.read_one(wait=0))
        self.assertTrue(self.vpn.paused())                        # the only feed there is
        self.vpn.run_pending()
        self.assertEqual(self.changed()[0]["why"], "HTTP 429")
        self.yt.set_feed(CH_A, "all", [])
        due = self.db.one("SELECT next_poll FROM feeds")["next_poll"]
        self.assertLess(due, time.time() + 600)                   # not after the wait, nor all at once
        self.db.execute("UPDATE feeds SET next_poll=0")
        self.assertTrue(self.reader.read_one(wait=0))
        self.assertEqual(self.db.one("SELECT errors FROM feeds")["errors"], 0)

    def test_503_leaves_the_feeds_alone_then_a_new_server(self):
        self.watcher.sync_channels()
        self.vpn.holds = lambda: self.watcher.pace.holds
        self.yt.feeds[f"channel_id={CH_A}"] = (503, b"")
        self.db.execute("UPDATE feeds SET next_poll=0")
        self.assertTrue(self.reader.read_one(wait=0))
        self.assertGreater(self.db.one("SELECT next_poll FROM feeds")["next_poll"], time.time() + 590)
        self.assertFalse(self.vpn.paused())
        self.db.execute("UPDATE feeds SET next_poll=0")           # ten minutes later
        self.assertTrue(self.reader.read_one(wait=0))
        self.assertTrue(self.vpn.paused())
        self.vpn.run_pending()
        self.assertEqual((self.changed()[0]["why"], self.watcher.pace.holds), ("HTTP 503", 0))

    def test_the_stop_button(self):
        self.watcher.sync_channels()
        self.watch.check()
        self.checks.follow([VIDEO], quiet=True)
        self.db.execute("UPDATE feeds SET next_poll=0")
        self.assertIn("Stop feed reads", self.browser.get("/")[2])
        self.browser.post("/actions/stop")
        page = self.browser.get("/")[2]
        self.assertIn("Feed reads are stopped", page)
        self.assertIn("Start feed reads", page)
        self.assertNotIn("Check every feed now", page)
        self.browser.post("/actions/check")                       # from a page opened before
        before = len(self.yt.requests)
        started, used = time.monotonic(), time.process_time()
        self.assertFalse(self.reader.read_one(wait=1))            # held, without spinning
        self.assertGreater(time.monotonic() - started, 0.9)
        self.assertLess(time.process_time() - used, 0.5)
        self.assertEqual(len(self.yt.requests), before)           # no feed, page or video
        self.assertTrue(self.watcher.reader_state()["ok"])
        self.assertIsNotNone(Watcher(self.cfg, self.db, ta=self.client).stopped_at)     # a restart keeps it
        self.browser.post("/actions/start")
        self.assertIn("Stop feed reads", self.browser.get("/")[2])
        self.assertGreater(self.db.one("SELECT next_poll FROM feeds")["next_poll"], time.time() - 5)
        self.assertIsNone(Watcher(self.cfg, self.db, ta=self.client).stopped_at)
        self.assertTrue(self.reader.read_one(wait=0))
        self.assertGreater(len(self.yt.requests), before)

    def test_a_read_the_switch_cut_off_isnt_an_error(self):
        self.watcher.sync_channels()
        report = {"channel_id": CH_A, "kind": "all", "status": "error", "error": "YouTube can't be reached", "refused": None}
        self.vpn.switch("asked", "the web page")
        self.reader.client.report(self.reader.token, report)
        self.assertEqual(self.db.one("SELECT errors FROM feeds")["errors"], 0)
        self.vpn.last_done -= 61
        self.reader.client.report(self.reader.token, report)
        self.assertEqual(self.db.one("SELECT errors FROM feeds")["errors"], 1)

    def test_the_settings_page(self):
        page = self.browser.get("/settings")[2]
        self.assertIn("The feed reader's VPN (gluetun)", page)
        self.assertIn("on <b>203.0.113.1</b> in Stockholm, Sweden", page)
        self.assertNotIn("gluetun-key", page)
        self.browser.post("/settings/feeds-gluetun", {"url": self.gluetun.url, "key": "", "attempts": "4"})
        self.assertEqual((self.vpn.attempts(), self.connections.feeds_gluetun()["key"]), (4, "gluetun-key"))
        self.browser.post("/settings/feeds-gluetun", {"url": self.gluetun.url, "key": "wrong", "attempts": "4"})
        self.assertEqual(self.connections.feeds_gluetun()["key"], "gluetun-key")
        self.browser.post("/settings/feeds-gluetun/switch", {"go": "1"})
        for _ in range(100):
            if self.vpn.history() and not self.vpn.paused():
                break
            time.sleep(0.05)
        self.assertEqual(self.vpn.history()[0]["by"], "the web page")
        self.browser.post("/settings/feeds-gluetun", {"url": "", "key": "", "attempts": "4"})
        self.assertIsNone(self.connections.feeds_gluetun())
        self.browser.post("/settings/feeds-gluetun", {"url": self.gluetun.url, "key": "", "attempts": "4"})
        self.assertIsNone(self.connections.feeds_gluetun())       # no key to take
        self.connections.set_gluetun("http://127.0.0.1:1", "gluetun-key")
        self.browser.post("/settings/feeds-gluetun", {"url": self.gluetun.url, "key": "", "attempts": "4"})
        self.assertEqual(self.connections.feeds_gluetun(), {"url": self.gluetun.url, "key": "gluetun-key"})
        self.assertEqual(self.connections.gluetun_url(), "http://127.0.0.1:1")


if __name__ == "__main__":
    unittest.main()
