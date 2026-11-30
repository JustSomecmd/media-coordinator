import base64
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ta_feedwatch import web, youtube  # noqa: E402
from ta_feedwatch.config import Config  # noqa: E402
from ta_feedwatch.db import DB  # noqa: E402
from ta_feedwatch.ta import TAError, TAUnreachable, TubeArchivist  # noqa: E402
from ta_feedwatch.watcher import Watcher, feed_kinds, wanted_types  # noqa: E402

from tests.fakes import Clock, FakeTA, FakeYouTube, make_feed  # noqa: E402

CH_A = "UC" + "a" * 22   # everything wanted
CH_B = "UC" + "b" * 22   # Shorts off for this channel
CH_C = "UC" + "c" * 22   # gone from YouTube
CH_D = "UC" + "d" * 22   # only Shorts wanted


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def make_config(ta_url: str, yt_url: str, data_dir: str, **changes) -> Config:
    values = dict(
        ta_url=ta_url, ta_token="secret-token", ta_public_url="http://server.example.test:8000",
        poll_minutes=5, sync_minutes=15, autostart="true", follow_ta_types=True,
        max_age_days=7, give_up_hours=48, youtube_api_key=None, api_daily_limit=9000,
        web_host="127.0.0.1", web_port=0, web_password=None, data_dir=data_dir,
        feed_base=yt_url, api_base=yt_url, request_gap=0,
    )
    values.update(changes)
    return Config(**values)


class RulesTest(unittest.TestCase):
    def test_wanted_types_follow_tubearchivists_rule(self):
        config = {"subscriptions": {"channel_size": 50, "live_channel_size": 0, "shorts_channel_size": None}}
        self.assertEqual(wanted_types(config, {}, True), ["videos", "shorts"])
        # A channel's own size wins over the global one, both ways.
        self.assertEqual(wanted_types(config, {"subscriptions_live_channel_size": 5}, True),
                         ["videos", "shorts", "streams"])
        self.assertEqual(wanted_types(config, {"subscriptions_channel_size": 0}, True), ["shorts"])
        self.assertEqual(wanted_types(config, {"subscriptions_channel_size": 0}, False),
                         ["videos", "shorts", "streams"])

    def test_feed_kinds(self):
        self.assertEqual(feed_kinds(["videos", "shorts", "streams"], ["videos"]), ["all"])
        self.assertEqual(feed_kinds(["videos", "streams"], ["videos", "shorts"]), ["videos"])
        self.assertEqual(feed_kinds(["videos", "streams"], []), ["videos", "streams"])
        self.assertEqual(feed_kinds([], ["videos"]), [])

    def test_playlist_ids(self):
        self.assertEqual(youtube.playlist_id(CH_A, "videos"), "UULF" + "a" * 22)
        self.assertEqual(youtube.playlist_id(CH_A, "shorts"), "UUSH" + "a" * 22)
        self.assertEqual(youtube.playlist_id(CH_A, "streams"), "UULV" + "a" * 22)
        self.assertIn("channel_id=" + CH_A, youtube.feed_url("https://www.youtube.com", CH_A, "all"))

    def test_parse_feed(self):
        entries = youtube.parse_feed(make_feed(CH_A, [("abcdefghijk", "A & B <x>", "2026-11-29T10:00:00+00:00"),
                                                      ("bad id", "skipped", "2026-11-29T10:00:00+00:00")]))
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].video_id, "abcdefghijk")
        self.assertEqual(entries[0].title, "A & B <x>")
        self.assertEqual(entries[0].published, "2026-11-29T10:00:00+00:00")
        with self.assertRaises(youtube.FeedError):
            youtube.parse_feed(b"<!DOCTYPE html><html><body>Error 404</body></html>")
        with self.assertRaises(youtube.FeedError):
            youtube.parse_feed(b"<?xml version='1.0'?><rss></rss>")


class TAClientTest(unittest.TestCase):
    def setUp(self):
        self.ta = FakeTA(page_size=2).start()
        for n in range(5):
            self.ta.add_channel("UC" + str(n) * 22, f"Channel {n}")

    def tearDown(self):
        self.ta.stop()

    def test_pages_through_channels(self):
        client = TubeArchivist(self.ta.url, "secret-token")
        self.assertEqual(len(client.subscribed_channels()), 5)
        pages = [call[2]["page"] for call in self.ta.calls if call[1] == "/api/channel/"]
        self.assertEqual(pages, ["1", "2", "3"])

    def test_explains_refusals(self):
        with self.assertRaisesRegex(TAError, "TA_TOKEN"):
            TubeArchivist(self.ta.url, "wrong").ping()
        self.ta.allowed_hosts = {"tubearchivist"}
        with self.assertRaisesRegex(TAError, "TA_HOST"):
            TubeArchivist(self.ta.url, "secret-token").ping()

    def test_unreachable(self):
        url = self.ta.url
        self.ta.stop()
        with self.assertRaises(TAUnreachable):
            TubeArchivist(url, "secret-token", timeout=2).ping()


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ta = FakeTA().start()
        self.yt = FakeYouTube().start()
        self.clock = Clock()
        self.ta.add_channel(CH_A, "Alpha")
        self.ta.add_channel(CH_B, "Bravo", overwrites={"subscriptions_shorts_channel_size": 0},
                            tabs=["videos", "shorts"])
        self.ta.add_channel(CH_C, "Charlie", active=False)
        self.ta.add_channel(CH_D, "Delta", overwrites={"subscriptions_channel_size": 0,
                                                       "subscriptions_live_channel_size": 0})
        now = self.clock()
        self.old = [(f"old{n:08d}", f"Old {n}", iso(now - 86400 * n)) for n in range(1, 4)]
        self.yt.set_feed(CH_A, "all", self.old)
        self.yt.set_feed(CH_B, "videos", [])
        self.yt.set_feed(CH_D, "shorts", [])
        self.cfg = make_config(self.ta.url, self.yt.url, self.tmp.name)
        self.db = DB(os.path.join(self.tmp.name, "feedwatch.db"))
        self.watcher = Watcher(self.cfg, self.db, clock=self.clock)

    def tearDown(self):
        self.ta.stop()
        self.yt.stop()
        self.tmp.cleanup()

    def run_idle(self, limit: int = 200) -> None:
        for _ in range(limit):
            if not self.watcher.step():
                return
        self.fail("the watcher never ran out of things to do")

    def read_all_feeds(self) -> None:
        self.watcher.request_check()
        self.run_idle()

    def status(self, video_id: str) -> str:
        return self.db.one("SELECT status FROM videos WHERE video_id=?", (video_id,))["status"]

    def later(self, seconds: float) -> None:
        self.clock.advance(seconds)
        self.run_idle()

    def start_watching(self) -> None:
        self.run_idle()          # reads the channels
        self.read_all_feeds()    # first read of each feed: nothing is queued

    def test_feeds_follow_tubearchivists_settings(self):
        self.run_idle()
        feeds = {(row["channel_id"], row["kind"]) for row in self.db.all("SELECT * FROM feeds")}
        self.assertEqual(feeds, {(CH_A, "all"), (CH_B, "videos"), (CH_D, "shorts")})

    def test_first_read_queues_nothing(self):
        self.start_watching()
        self.assertEqual(self.ta.posts("/api/download/"), [])
        self.assertEqual(self.status("old00000001"), "baseline")

    def test_new_upload_is_queued_with_autostart_and_followed_to_the_library(self):
        self.start_watching()
        now = self.clock()
        self.yt.set_feed(CH_A, "all", [("new00000001", "Brand new", iso(now - 60))] + self.old)
        self.read_all_feeds()
        posts = self.ta.posts("/api/download/")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][2], {"autostart": "true"})
        self.assertEqual(posts[0][3], {"data": [{"youtube_id": "new00000001", "status": "pending"}]})
        self.assertEqual(self.status("new00000001"), "queued")

        self.later(60)
        self.assertEqual(self.status("new00000001"), "in_queue")
        self.ta.finish_download("new00000001")
        self.later(130)
        self.assertEqual(self.status("new00000001"), "downloaded")

    def test_waits_for_tubearchivists_task(self):
        self.start_watching()
        self.ta.task_pending_reads = 2
        self.yt.set_feed(CH_A, "all", [("new00000002", "Slow", iso(self.clock()))] + self.old)
        self.read_all_feeds()
        self.later(50)
        self.assertEqual(self.status("new00000002"), "queued")
        self.later(31)
        self.assertEqual(self.status("new00000002"), "queued")
        self.later(31)
        self.assertEqual(self.status("new00000002"), "in_queue")

    def test_shorts_are_handed_over_as_shorts(self):
        self.start_watching()
        self.yt.set_feed(CH_D, "shorts", [("short000001", "A Short", iso(self.clock()))])
        self.read_all_feeds()
        posts = self.ta.posts("/api/download/")
        self.assertEqual(posts[-1][3]["data"][0]["youtube_id"], "https://www.youtube.com/shorts/short000001")

    def test_known_videos_are_left_alone(self):
        self.start_watching()
        self.ta.videos["have0000001"] = {"youtube_id": "have0000001"}
        self.ta.queue["ign00000001"] = {"youtube_id": "ign00000001", "status": "ignore"}
        self.ta.queue["pend0000001"] = {"youtube_id": "pend0000001", "status": "pending", "auto_start": False}
        now = self.clock()
        self.yt.set_feed(CH_A, "all", [("have0000001", "Have", iso(now)), ("ign00000001", "Ignored", iso(now)),
                                       ("pend0000001", "Pending", iso(now))] + self.old)
        self.read_all_feeds()
        self.assertEqual(self.status("have0000001"), "already")
        self.assertEqual(self.status("ign00000001"), "ignored")
        self.assertEqual(self.status("pend0000001"), "in_queue")
        self.assertTrue(self.ta.queue["pend0000001"]["auto_start"], "a queued video goes to the front")
        self.assertEqual(self.ta.posts("/api/download/"), [])

    def test_old_videos_coming_into_the_feed_are_left_alone(self):
        self.start_watching()
        self.yt.set_feed(CH_A, "all", self.old + [("ancient0001", "Ancient", iso(self.clock() - 86400 * 30))])
        self.read_all_feeds()
        self.assertEqual(self.status("ancient0001"), "old")
        self.assertEqual(self.ta.posts("/api/download/"), [])

    def test_upcoming_video_is_tried_again_until_tubearchivist_takes_it(self):
        self.start_watching()
        self.ta.unavailable.add("live0000001")
        self.yt.set_feed(CH_A, "all", [("live0000001", "Live soon", iso(self.clock()))] + self.old)
        self.read_all_feeds()
        self.later(50)
        self.assertEqual(self.status("live0000001"), "retry")
        self.later(5 * 60)
        self.later(50)
        self.assertEqual(self.status("live0000001"), "retry")
        self.assertEqual(len(self.ta.posts("/api/download/")), 2)
        self.ta.unavailable.discard("live0000001")
        self.later(15 * 60)
        self.later(50)
        self.assertEqual(self.status("live0000001"), "in_queue")

    def test_gives_up_after_the_window(self):
        self.start_watching()
        self.ta.unavailable.add("never000001")
        self.yt.set_feed(CH_A, "all", [("never000001", "Never", iso(self.clock()))] + self.old)
        self.read_all_feeds()
        for _ in range(40):
            self.later(3 * 3600)
        self.assertEqual(self.status("never000001"), "failed")
        self.assertTrue(self.watcher.retry_video("never000001"))
        self.ta.unavailable.discard("never000001")
        self.run_idle()
        self.later(50)
        self.assertEqual(self.status("never000001"), "in_queue")

    def test_tubearchivist_down_then_back(self):
        self.start_watching()
        port = self.ta.port
        self.ta.stop()
        self.yt.set_feed(CH_A, "all", [("down0000001", "While down", iso(self.clock()))] + self.old)
        self.read_all_feeds()
        self.assertEqual(self.status("down0000001"), "waiting")
        self.assertFalse(self.watcher.summary()["ta"]["ok"])
        self.ta.start(port)
        self.later(200)
        self.later(50)
        self.assertEqual(self.status("down0000001"), "in_queue")

    def test_failed_feed_falls_back_to_the_data_api(self):
        cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, youtube_api_key="api-key")
        self.watcher = Watcher(cfg, self.db, clock=self.clock)
        self.start_watching()
        self.yt.fail_feed(CH_A, "all")
        self.yt.api["UU" + "a" * 22] = [
            {"snippet": {"title": "Through the API", "channelId": CH_A},
             "contentDetails": {"videoId": "api00000001", "videoPublishedAt": iso(self.clock())}}]
        self.read_all_feeds()
        self.assertEqual(self.status("api00000001"), "queued")
        self.assertEqual(self.watcher.api_calls_today(), 1)
        feed = self.db.one("SELECT * FROM feeds WHERE channel_id=?", (CH_A,))
        self.assertEqual((feed["errors"], feed["last_source"]), (0, "api"))

    def test_failed_feed_is_counted_and_tried_again(self):
        self.start_watching()
        self.yt.fail_feed(CH_B, "videos", 500)
        self.read_all_feeds()
        feed = self.db.one("SELECT * FROM feeds WHERE channel_id=?", (CH_B,))
        self.assertEqual(feed["errors"], 1)
        self.assertIn("500", feed["last_error"])
        self.yt.set_feed(CH_B, "videos", [("back0000001", "Back", iso(self.clock()))])
        self.later(6 * 60)
        self.assertEqual(self.status("back0000001"), "queued")

    def test_unsubscribed_channel_stops_being_watched(self):
        self.start_watching()
        self.ta.channels = [c for c in self.ta.channels if c["channel_id"] != CH_B]
        self.watcher.request_sync()
        self.run_idle()
        self.assertIsNone(self.db.one("SELECT * FROM feeds WHERE channel_id=?", (CH_B,)))
        self.assertEqual(self.db.one("SELECT subscribed FROM channels WHERE channel_id=?", (CH_B,))["subscribed"], 0)

    def test_autostart_can_follow_tubearchivist(self):
        cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, autostart="ta")
        self.watcher = Watcher(cfg, self.db, clock=self.clock)
        self.start_watching()
        self.yt.set_feed(CH_A, "all", [("noauto00001", "Queued only", iso(self.clock()))] + self.old)
        self.read_all_feeds()
        self.assertEqual(self.ta.posts("/api/download/")[-1][2], {})


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ta = FakeTA().start()
        self.yt = FakeYouTube().start()
        self.clock = Clock()
        self.ta.add_channel(CH_A, "Alpha <b>")
        self.yt.set_feed(CH_A, "all", [])
        self.cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, web_password="pw")
        self.db = DB(os.path.join(self.tmp.name, "feedwatch.db"))
        self.watcher = Watcher(self.cfg, self.db, clock=self.clock)
        while self.watcher.step():
            pass
        self.watcher.request_check()
        while self.watcher.step():
            pass
        self.yt.set_feed(CH_A, "all", [("xss00000001", "<script>alert(1)</script>", iso(self.clock()))])
        self.watcher.request_check()
        while self.watcher.step():
            pass
        self.watcher.last_loop = time.time() + 10 ** 9   # the page thinks the loop is alive
        self.server = web.make_server(self.cfg, self.db, self.watcher)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.ta.stop()
        self.yt.stop()
        self.tmp.cleanup()

    def get(self, path, password="pw", method="GET", headers=None):
        request = Request(self.base + path, method=method, headers=headers or {})
        if password:
            request.add_header("Authorization", "Basic " + base64.b64encode(f"admin:{password}".encode()).decode())
        try:
            with urlopen(request) as response:
                return response.status, dict(response.headers), response.read().decode()
        except HTTPError as err:
            return err.code, dict(err.headers), err.read().decode()

    def test_page_needs_the_password(self):
        status, headers, _ = self.get("/", password=None)
        self.assertEqual(status, 401)
        self.assertIn("Basic", headers["WWW-Authenticate"])
        self.assertEqual(self.get("/", password="nope")[0], 401)

    def test_page_shows_videos_escaped(self):
        status, headers, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
        self.assertNotIn("<script>alert", body)
        self.assertIn("Alpha &lt;b&gt;", body)
        self.assertIn("Sent to TubeArchivist", body)

    def test_actions_refuse_other_sites(self):
        status, _, _ = self.get("/actions/check", method="POST", headers={"Origin": "http://server.example.test:8090"})
        self.assertEqual(status, 403)
        request = Request(self.base + "/actions/check", method="POST", data=b"",
                          headers={"Origin": self.base,
                                   "Authorization": "Basic " + base64.b64encode(b"admin:pw").decode()})

        class NoRedirect(__import__("urllib.request").request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        opener = __import__("urllib.request").request.build_opener(NoRedirect)
        try:
            opener.open(request)
            self.fail("expected a redirect")
        except HTTPError as err:
            self.assertEqual(err.code, 303)
            self.assertEqual(err.headers["Location"], "../")

    def test_static_and_health_need_no_password(self):
        status, headers, _ = self.get("/static/style.css", password=None)
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/css"))
        self.assertEqual(self.get("/static/../web.py", password=None)[0], 404)
        self.assertEqual(self.get("/healthz", password=None)[0], 200)

    def test_status_json(self):
        status, _, body = self.get("/api/status")
        self.assertEqual(status, 200)
        self.assertIn('"channels": 1', body)

    def test_too_many_wrong_passwords(self):
        for _ in range(10):
            self.get("/", password="nope")
        self.assertEqual(self.get("/")[0], 429)


if __name__ == "__main__":
    unittest.main()
