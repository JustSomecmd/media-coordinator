"""Channels as YouTube's own pages show them, read by the feed reader (0.26.0)."""

import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator import web, youtube  # noqa: E402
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
from media_coordinator.youtube_channels import YouTubeChannels  # noqa: E402
from tests.fakes import FakeTA, FakeYouTube  # noqa: E402
from tests.test_watcher import Browser, make_config  # noqa: E402

ABOUT = {"viewCountText": "421,312,334 views", "videoCountText": "1,117 videos", "country": "United States",
         "joinedDateText": {"content": "Joined Jul 9, 2013"}}
HOURS = 3600


def channel(n: int) -> str:
    return f"UC{n:022d}"


class PagesTest(unittest.TestCase):
    """What's read from a channel's page."""

    def setUp(self):
        self.yt = FakeYouTube().start()

    def tearDown(self):
        self.yt.stop()

    def read(self, about=False, **shown):
        self.yt.channels[channel(1)] = shown
        return youtube.fetch_channel(self.yt.url, channel(1), about)

    def test_counts_as_youtube_writes_them(self):
        for text, count in (("2.51M", 2_510_000), ("8.41K", 8410), ("84", 84), ("No", 0), ("1.02B", 1_020_000_000),
                            ("1,234", 1234), ("25.7m", 25_700_000), ("2.51 million", 2_510_000)):
            self.assertEqual(self.read(subscribers=text)["subscribers"], count, text)
        got = self.read(subscribers="5.04M", videos="18K")
        self.assertEqual((got["videos"], got["videos_rounded"]), (18_000, True))
        # The channel is named "100M subscribers", and describes itself as "5 videos".
        got = self.read()
        self.assertEqual((got["subscribers"], got["videos"], got["unavailable"]), (None, None, None))

    def test_the_about_panel(self):
        got = self.read(about=True, subscribers="2.51M", videos="1.1K", about_=1)
        self.assertIsNone(got["about"])                    # the panel fails: the count still counts
        self.yt.channels[channel(1)] = {"subscribers": "2.51M", "videos": "1.1K", "about": ABOUT}
        got = youtube.fetch_channel(self.yt.url, channel(1), True)
        self.assertEqual(got["about"], {"videos": 1117, "views": 421_312_334, "joined": "2013-07-09",
                                        "country": "United States"})
        self.assertEqual(self.yt.browses[-1]["context"]["client"]["visitorData"], "a-visitor")
        self.assertEqual(youtube._joined("Joined 9 Jul 2013"), "2013-07-09")
        self.assertIsNone(youtube._joined("Joined some day"))
        self.assertNotIn("key=", " ".join(self.yt.requests))

    def test_gone_moved_age_restricted_and_unreadable(self):
        self.assertEqual(self.read(gone="This account has been terminated.")["unavailable"],
                         "This account has been terminated.")
        self.assertIn(channel(2), self.read(subscribers="5", owner=channel(2))["unavailable"])
        got = self.read(raw={"contents": {"tabs": [{"channelAgeGateRenderer": {"channelTitle": "x"}}]}})
        self.assertEqual((got["subscribers"], got["unavailable"]), (None, None))
        for shown in ({"raw": {"contents": {}}}, {"raw": b"<html>"}, {"raw": b"[]"}, {"status": 429}):
            with self.assertRaises(youtube.FeedError):
                self.read(**shown)


class ChannelsTest(unittest.TestCase):
    COUNT = 40

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.events = Events(self.db)
        self.ta = FakeTA().start()
        self.yt = FakeYouTube().start()
        for n in range(self.COUNT):
            self.ta.add_channel(channel(n), f"Channel {n}")
            self.yt.set_feed(channel(n), "all", [])
            self.yt.channels[channel(n)] = {"subscribers": f"{1000 + n}", "videos": f"{n + 1}", "about": ABOUT}
        self.now = [time.time()]
        cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, ta_token=None)
        auth = Auth(cfg, self.db)
        self.watcher = Watcher(cfg, self.db, ta=TubeArchivist(cfg.ta_url, auth.token), events=self.events)
        self.watcher.last_loop = time.time() + 10 ** 9
        self.devices = Devices(self.db)
        self.watch = SubscriberWatch(self.db, self.watcher.ta, threading.Event(), clock=lambda: self.now[0])
        self.lists = Lists(self.db, self.events, self.watcher.ta, threading.Event(), clock=lambda: self.now[0])
        self.channels = self.make()
        services = web.Services(Connections(self.db), lists=self.lists)
        services.on_youtube = self.channels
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

    def make(self) -> YouTubeChannels:
        made = YouTubeChannels(self.db, self.watcher, clock=lambda: self.now[0])
        self.lists.on_youtube = made.details
        return made

    def call(self, method, path, body=None, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        conn.request(method, path, body=json.dumps(body) if body is not None else None,
                     headers={"Authorization": f"Bearer {token or self.app_token}", "Content-Type": "application/json"})
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, json.loads(raw) if raw else None

    def pages(self) -> list[str]:
        return [b["browseId"] for b in self.yt.browses if "browseId" in b]

    def abouts(self) -> int:
        return sum(1 for b in self.yt.browses if "continuation" in b)

    def pass_time(self, seconds: float, step: float = 20.0) -> None:
        """The feed reader asking all the while."""
        end = self.now[0] + seconds
        while self.now[0] < end:
            self.now[0] += step
            job = self.channels.claim()
            if job:
                self.channels.report(self.reader.read_channel(job))

    def listed(self) -> dict:
        self.lists.read_sizes()
        return {c["channel_id"]: c for c in self.lists.channel_sizes("subscribers")["channels"]}

    def test_through_the_api(self):
        self.assertTrue(self.reader.read_one(wait=0))
        self.assertEqual(self.pages(), [channel(0)])
        self.assertEqual(self.listed()[channel(0)]["subscribers_source"], "youtube")
        page = self.browser.get("/settings")[2]
        self.assertIn(f"1 of {self.COUNT} channels read", page)
        self.assertNotIn("Data API", page)
        self.assertIsNone(self.channels.claim())           # not two within 15 seconds
        self.now[0] += 16
        self.assertEqual(self.call("GET", "/api/feeds/next?channels=yes")[0], 403)
        self.assertEqual(self.call("POST", "/api/feeds/channel", {"status": "ok"})[0], 403)
        # An older feed reader doesn't say channels=yes, and gets feeds only.
        _, answer = self.call("GET", "/api/feeds/next?wait=0&counts=yes&api_key=no", token=self.feeds_token)
        self.assertNotIn("channel", answer or {})
        _, answer = self.call("GET", "/api/feeds/next?wait=0&channels=yes", token=self.feeds_token)
        self.assertEqual(answer, {"channel": {"channel_id": channel(1), "about": True}})
        # Only the channel handed out is kept, once, and only numbers that are numbers.
        self.assertEqual(self.call("POST", "/api/feeds/channel", {"status": "ok", "channel_id": channel(9)},
                                   token=self.feeds_token), (200, {"kept": False}))
        report = {"status": "ok", "channel_id": channel(1), "subscribers": -5, "videos": True,
                  "about": {"views": "many", "joined": 7, "country": "x" * 500}}
        self.assertEqual(self.call("POST", "/api/feeds/channel", report, token=self.feeds_token), (200, {"kept": True}))
        self.assertEqual(self.call("POST", "/api/feeds/channel", report, token=self.feeds_token), (200, {"kept": False}))
        row = self.db.one("SELECT * FROM youtube_channels WHERE channel_id=?", (channel(1),))
        self.assertEqual((row["subs"], row["videos"], row["views"], row["joined"], len(row["country"])),
                         (None, None, None, None, 80))
        self.assertEqual(self.call("POST", "/api/feeds/channel", {"status": "maybe"}, token=self.feeds_token)[0], 400)
        self.assertEqual(self.call("GET", "/api/ping")[1]["contract"], "0.24")
        self.assertIn("youtube_channels", self.call("GET", "/api/ping")[1]["features"])

    def test_every_channel_once_a_day_spread_over_it(self):
        self.pass_time(self.COUNT * 20)                    # the first time: one after another
        self.assertEqual(sorted(self.pages()), [channel(n) for n in range(self.COUNT)])
        self.assertEqual(self.abouts(), self.COUNT)
        got = self.listed()[channel(7)]
        self.assertEqual((got["subscribers"], got["subscribers_source"]), (1007, "youtube"))
        self.assertEqual({k: got["youtube"][k] for k in ("videos", "views", "joined", "country", "unavailable")},
                         {"videos": 1117, "views": 421_312_334, "joined": "2013-07-09", "country": "United States",
                          "unavailable": None})
        self.pass_time(23 * HOURS, 300)
        self.assertEqual(len(self.pages()), self.COUNT)
        for day in range(2, 7):                            # then each once a day, and not all at once
            self.yt.channels[channel(7)]["subscribers"] = f"{day}.51M"
            self.watch.check()
            before = len(self.pages())
            self.pass_time(24 * HOURS, 300)
            self.assertLessEqual(abs(len(self.pages()) - before - self.COUNT), 4)
        self.assertEqual(self.abouts(), self.COUNT)        # its About panel once a week
        self.assertGreaterEqual(self.listed()[channel(7)]["subscribers"], 5_510_000)
        self.pass_time(48 * HOURS, 300)
        self.assertEqual(self.abouts(), 2 * self.COUNT)
        times = [r["read"] for r in self.db.all("SELECT read FROM youtube_channels ORDER BY read")]
        self.assertGreater(times[-1] - times[0], 12 * HOURS)
        # Asked for on the page: every one again, at once.
        before = len(self.pages())
        self.browser.post("/settings/youtube/read", {"go": "1"})
        self.pass_time(self.COUNT * 20)
        self.assertEqual(len(self.pages()) - before, self.COUNT)

    def test_a_rounded_number_of_videos_keeps_the_exact_one(self):
        self.yt.channels[channel(0)]["videos"] = "1.1K"
        self.pass_time(20)
        self.pass_time(26 * HOURS, 300)
        self.assertGreaterEqual(self.pages().count(channel(0)), 2)
        self.assertEqual(self.listed()[channel(0)]["youtube"]["videos"], 1117)

    def test_refused_waits_longer_each_time(self):
        for n in range(self.COUNT):
            self.yt.channels[channel(n)] = {"status": 429}
        self.pass_time(24 * HOURS, 60)
        self.assertEqual(len(self.pages()), 5)             # at 0, 1, 3, 7 and 15 hours
        self.assertEqual(len(set(self.pages())), 5)
        page = self.browser.get("/settings")[2]
        self.assertIn("YouTube answered 429", page)
        self.assertIn("<span data-until=", page)
        self.assertEqual(self.listed()[channel(0)]["subscribers_source"], "tubearchivist")
        for n in range(self.COUNT):
            self.yt.channels[channel(n)] = {"subscribers": "5"}
        self.pass_time(12 * HOURS, 60)
        self.assertEqual(self.channels.summary()["counts"], self.COUNT)
        self.assertIsNone(self.channels.last()["error"])

    def test_one_that_fails_does_not_hold_up_the_rest(self):
        self.yt.channels[channel(0)] = {"raw": b"<html>"}
        self.pass_time(3 * HOURS)
        self.assertEqual(self.pages().count(channel(0)), 1)
        self.assertEqual(self.channels.summary()["counts"], self.COUNT - 1)

    def test_tubearchivists_0_hidden_and_gone_channels(self):
        self.ta.channels[1]["channel_subs"] = 0            # TubeArchivist got none
        self.ta.channels[2]["channel_subs"] = 0
        self.yt.channels[channel(2)] = {"videos": "4"}     # hides its count
        self.yt.channels[channel(4)] = {"gone": "This channel does not exist."}
        self.pass_time(self.COUNT * 20)
        got = self.listed()
        self.assertEqual((got[channel(1)]["subscribers"], got[channel(1)]["subscribers_kept"]), (1001, False))
        self.assertEqual((got[channel(2)]["subscribers"], got[channel(2)]["subscribers_source"]), (1000, "kept"))
        self.assertEqual((got[channel(4)]["subscribers"], got[channel(4)]["subscribers_source"]),
                         (1000, "tubearchivist"))
        self.assertEqual(got[channel(4)]["youtube"]["unavailable"], "This channel does not exist.")
        self.assertIn("1 without a count, 1 not shown by YouTube", self.browser.get("/settings")[2])
        # Turned off: YouTube's counts for 3 days more, then TubeArchivist's, or the last one while it says 0.
        self.browser.post("/settings/youtube", {"on": "no"})
        before = len(self.pages())
        self.pass_time(3 * 24 * HOURS + 1000, 600)
        self.assertEqual(len(self.pages()), before)
        got = self.listed()
        self.assertEqual(got[channel(7)]["subscribers_source"], "tubearchivist")
        self.assertEqual((got[channel(1)]["subscribers"], got[channel(1)]["subscribers_source"]), (1001, "kept"))
        self.browser.post("/settings/youtube", {"on": "yes"})
        self.assertIsNotNone(self.channels.claim())

    def test_a_reader_that_dies(self):
        self.assertIsNotNone(self.channels.claim())
        self.now[0] += 60
        self.assertIsNone(self.channels.claim())
        self.now[0] += 61
        self.assertEqual(self.channels.claim()["channel_id"], channel(1))

    def test_a_page_without_counts_anywhere_is_said(self):
        for n in range(self.COUNT):
            self.yt.channels[channel(n)] = {"videos": "3"}
        self.pass_time(self.COUNT * 20)
        self.assertIn("YouTube has probably changed its pages", self.browser.get("/settings")[2])

    def test_the_data_api_key_is_deleted(self):
        self.db.set_meta("youtube_api_key", "a-key-saved-with-0.25.0")
        self.db.set_meta("setting.api_daily_limit", "50")
        self.db.execute("CREATE TABLE youtube_counts (channel_id TEXT)")
        self.make()
        self.assertIsNone(self.db.get_meta("youtube_api_key"))
        self.assertIsNone(self.db.get_meta("setting.api_daily_limit"))
        self.assertIsNone(self.db.one("SELECT 1 FROM sqlite_master WHERE name='youtube_counts'"))


if __name__ == "__main__":
    unittest.main()
