import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from unittest import mock
from urllib.parse import urlencode

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator import web, youtube  # noqa: E402
from media_coordinator.auth import Auth, hash_password, verify_password  # noqa: E402
from media_coordinator.config import Config  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.ta import TAError, TAUnreachable, TubeArchivist  # noqa: E402
from media_coordinator.reader import FeedReader, LocalClient  # noqa: E402
from media_coordinator.watcher import Watcher, feed_kinds, wanted_types  # noqa: E402

from tests.fakes import JPEG, Clock, FakeTA, FakeYouTube, make_feed  # noqa: E402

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

    def test_lengths_of_time(self):
        self.assertEqual([web.span_text(n) for n in (0, 59, 60, 3599, 3600, 4320, 86400, 90000, 8 * 86400 + 3600)],
                         ["under a minute", "under a minute", "1 min", "59 min", "1 h", "1 h 12 min",
                          "1 day", "1 day 1 h", "8 days"])
        self.assertEqual(web.found_after(None, 100.0), ("", ""))
        noon = datetime(2026, 11, 30, 12, tzinfo=timezone.utc).timestamp()
        self.assertEqual(web.found_after("2026-11-30T12:00:00Z", noon + 30)[0], ", under a minute after upload")
        self.assertEqual(web.found_after("2026-11-30T12:00:00+00:00", noon - 30)[0], ", under a minute after upload")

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
        with self.assertRaisesRegex(TAError, "Settings"):
            TubeArchivist(self.ta.url, "wrong").ping()
        self.ta.allowed_hosts = {"tubearchivist"}
        with self.assertRaisesRegex(TAError, "TA_HOST"):
            TubeArchivist(self.ta.url, "secret-token").ping()

    def test_unreachable(self):
        url = self.ta.url
        self.ta.stop()
        with self.assertRaises(TAUnreachable):
            TubeArchivist(url, "secret-token", timeout=2).ping()


class Steps:
    """The coordinator's loop and its feed reader, run in turn in this process, one step at a time."""

    def step(self) -> bool:
        if self.watcher.step():
            return True
        return FeedReader(self.watcher.cfg, LocalClient(self.watcher)).read_one(wait=0)


class WatcherTest(Steps, unittest.TestCase):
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
        self.db.close()
        self.tmp.cleanup()

    def run_idle(self, limit: int = 200) -> None:
        for _ in range(limit):
            if not self.step():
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

    def test_waits_for_a_token(self):
        token = {"value": None}
        self.watcher = Watcher(self.cfg, self.db, ta=TubeArchivist(self.ta.url, lambda: token["value"]),
                               clock=self.clock)
        self.assertFalse(self.step())
        self.assertTrue(self.watcher.summary()["no_token"])
        self.assertEqual(self.watcher.seconds_until_next(), 30.0)
        self.assertEqual(self.ta.calls, [])
        token["value"] = "secret-token"
        self.watcher.token_changed()
        self.run_idle()
        self.assertTrue(self.watcher.summary()["ta"]["ok"])

    def test_says_what_it_is_doing(self):
        seen = []
        fetch = youtube.fetch_feed

        def watched_fetch(*args, **kwargs):
            seen.append(self.watcher.now_state()["activity"])
            return fetch(*args, **kwargs)

        with mock.patch.object(youtube, "fetch_feed", watched_fetch):
            self.assertEqual(self.watcher.activity["what"], "start")
            self.start_watching()
            self.assertEqual({(a["what"], a["channel"], a["kind"]) for a in seen},
                             {("feed", "Alpha", "all"), ("feed", "Bravo", "videos"), ("feed", "Delta", "shorts")})
            self.assertEqual(self.watcher.activity["what"], "idle")
            state = self.watcher.now_state()
            self.assertTrue(state["last"]["first"])
            self.assertEqual(state["due"], 0)
            self.assertGreater(state["next"]["at"], self.clock())

            self.yt.set_feed(CH_A, "all", [("new00000003", "Fresh", iso(self.clock()))] + self.old)
            self.yt.fail_feed(CH_B, "videos", 500)
            self.watcher.request_check()
            self.assertEqual(self.watcher.now_state()["due"], 3)
            sent = []
            handle = self.watcher.handle_video

            def watched_handle(video_id):
                handle(video_id)
                sent.append(dict(self.watcher.activity))

            reads = {}
            with mock.patch.object(self.watcher, "handle_video", watched_handle):
                for _ in range(10):
                    if not self.step():
                        break
                    last = self.watcher.last_read
                    reads[last["channel_id"]] = last
            self.assertEqual(reads[CH_A]["new"], 1)
            self.assertIn("500", reads[CH_B]["error"])
            self.assertEqual((reads[CH_D]["new"], reads[CH_D]["first"]), (0, False))
            # The reader only reports it; the coordinator's own loop hands it to TubeArchivist.
            self.assertEqual([(a["what"], a["action"], a["title"]) for a in sent], [("video", "send", "Fresh")])
            self.assertEqual(self.watcher.activity["what"], "idle")

    def test_change_wakes_a_waiting_page(self):
        seen = self.watcher.version
        self.assertEqual(self.watcher.wait_for_change(seen, 0.01), seen)
        threading.Timer(0.1, self.watcher.set_activity, args=("sync",)).start()
        self.assertGreater(self.watcher.wait_for_change(seen, 5), seen)
        seen = self.watcher.version
        self.watcher.set_activity("sync")  # the same again: nothing new to tell
        self.assertEqual(self.watcher.version, seen)

    def test_autostart_can_follow_tubearchivist(self):
        cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, autostart="ta")
        self.watcher = Watcher(cfg, self.db, clock=self.clock)
        self.start_watching()
        self.yt.set_feed(CH_A, "all", [("noauto00001", "Queued only", iso(self.clock()))] + self.old)
        self.read_all_feeds()
        self.assertEqual(self.ta.posts("/api/download/")[-1][2], {})


class Browser:
    """A browser enough for the web app: forms, its cookie, and no following of redirects."""

    def __init__(self, port: int):
        self.port = port
        self.cookie = None

    def request(self, method, path, form=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        sent = dict(headers or {})
        body = None
        if form is not None:
            body = urlencode(form)
            sent["Content-Type"] = "application/x-www-form-urlencoded"
        if self.cookie:
            sent["Cookie"] = self.cookie
        conn.request(method, path, body=body, headers=sent)
        response = conn.getresponse()
        self.body = response.read()
        text = self.body.decode(errors="replace")
        got = {key.lower(): value for key, value in response.getheaders()}
        if "set-cookie" in got:
            pair = got["set-cookie"].split(";", 1)[0]
            self.cookie = pair if pair.split("=", 1)[1] else None
        conn.close()
        return response.status, got, text

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, form=None, **kwargs):
        return self.request("POST", path, form=form or {}, **kwargs)


class WebTest(Steps, unittest.TestCase):
    password = "correct horse"

    def setUp(self, **config):
        self.tmp = tempfile.TemporaryDirectory()
        self.ta = FakeTA().start()
        self.ta.tokens.update({"viewer-token-0000": False, "second-token-1234": True})
        self.yt = FakeYouTube().start()
        self.clock = Clock()
        self.ta.add_channel(CH_A, "Alpha <b>")
        self.yt.set_feed(CH_A, "all", [])
        self.cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, ta_token=None, **config)
        self.db = DB(os.path.join(self.tmp.name, "feedwatch.db"))
        self.auth = Auth(self.cfg, self.db)
        self.watcher = Watcher(self.cfg, self.db, ta=TubeArchivist(self.cfg.ta_url, self.auth.token), clock=self.clock)
        self.watcher.last_loop = time.time() + 10 ** 9   # the page takes the loop for alive
        self.server = web.make_server(self.cfg, self.db, self.watcher, self.auth)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.browser = Browser(self.port)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.ta.stop()
        self.yt.stop()
        self.db.close()
        self.tmp.cleanup()

    def set_up(self, token="secret-token"):
        status, headers, _ = self.browser.post("/setup", {"password": self.password, "password2": self.password,
                                                          "token": token})
        self.assertEqual((status, headers["location"]), (303, "./"))
        self.assertIsNotNone(self.browser.cookie)

    def run_watcher(self):
        while self.step():
            pass

    def test_first_visit_asks_for_setup(self):
        self.assertEqual(self.browser.get("/")[1]["location"], "./setup")
        self.assertEqual(self.browser.get("/login")[1]["location"], "./setup")
        self.assertEqual(self.browser.get("/partial")[0], 401)
        status, headers, body = self.browser.get("/setup")
        self.assertEqual(status, 200)
        self.assertIn("default-src 'none'", headers["content-security-policy"])
        self.assertIn("Whoever opens this page first sets the password", body)

    def test_setup_refuses_bad_input(self):
        cases = [
            ({"password": "short", "password2": "short", "token": ""}, "at least 8"),
            ({"password": self.password, "password2": "something else", "token": ""}, "aren&#x27;t the same"),
            ({"password": self.password, "password2": self.password, "token": "wrong"}, "refused the token"),
            ({"password": self.password, "password2": self.password, "token": "viewer-token-0000"}, "admin"),
        ]
        for form, expected in cases:
            status, _, body = self.browser.post("/setup", form)
            self.assertEqual(status, 400)
            self.assertIn(expected, body)
        self.assertTrue(self.auth.needs_setup())
        self.assertIsNone(self.auth.token())
        self.assertIsNone(self.browser.cookie)

    def test_setup_saves_both_and_starts_watching(self):
        self.set_up()
        status, _, body = self.browser.get("/")
        self.assertEqual(status, 200)
        self.assertIn("Saved and checked", body)
        self.assertEqual(self.auth.token(), "secret-token")
        self.assertNotIn("secret-token", self.db.get_meta("password_hash"))
        self.run_watcher()
        self.assertTrue(self.watcher.summary()["ta"]["ok"])
        self.assertEqual(self.browser.get("/setup")[1]["location"], "./")

    def test_setup_without_a_token_waits_for_one(self):
        self.set_up(token="")
        self.assertFalse(self.step())
        self.assertEqual(self.ta.calls, [])
        self.assertIn("No token yet", self.browser.get("/")[2])
        self.browser.post("/settings/token", {"token": "secret-token"})
        self.assertIn("Saved and checked", self.browser.get("/settings")[2])
        self.run_watcher()
        self.assertTrue(self.watcher.summary()["ta"]["ok"])

    def test_token_saved_while_tubearchivist_is_down(self):
        self.set_up(token="")
        self.ta.stop()
        self.browser.post("/settings/token", {"token": "second-token-1234"})
        self.assertIn("couldn&#x27;t be checked", self.browser.get("/settings")[2])
        self.assertEqual(self.auth.token(), "second-token-1234")

    def test_changing_the_token(self):
        self.set_up()
        self.browser.post("/settings/token", {"token": "viewer-token-0000"})
        self.assertIn("admin", self.browser.get("/settings")[2])
        self.assertEqual(self.auth.token(), "secret-token")
        self.browser.post("/settings/token", {"token": "second-token-1234"})
        body = self.browser.get("/settings")[2]
        self.assertIn("Saved and checked", body)
        self.assertIn("ending in …1234", body)
        self.assertNotIn("second-token-1234", body)
        self.assertEqual(self.auth.token(), "second-token-1234")
        self.assertTrue(self.watcher.sync_requested)

    def test_log_in_and_out(self):
        self.set_up()
        other = Browser(self.port)
        self.assertEqual(other.get("/")[1]["location"], "./login")
        status, _, body = other.post("/login", {"password": "nope nope"})
        self.assertEqual(status, 401)
        self.assertIn("not the password", body)
        status, headers, _ = other.post("/login", {"password": self.password})
        self.assertEqual((status, headers["location"]), (303, "./"))
        self.assertEqual(other.get("/")[0], 200)
        self.assertEqual(other.get("/login")[1]["location"], "./")
        status, headers, _ = other.post("/logout")
        self.assertEqual(headers["location"], "./login")
        self.assertIsNone(other.cookie)
        self.assertEqual(self.browser.get("/")[0], 200, "the other browser stays logged in")

    def test_too_many_wrong_passwords(self):
        self.set_up()
        other = Browser(self.port)
        for _ in range(10):
            other.post("/login", {"password": "nope nope"})
        self.assertEqual(other.post("/login", {"password": self.password})[0], 429)

    def test_changing_the_password(self):
        self.set_up()
        other = Browser(self.port)
        other.post("/login", {"password": self.password})
        self.browser.post("/settings/password", {"current": "wrong one", "password": "new password", "password2": "new password"})
        self.assertIn("isn&#x27;t right", self.browser.get("/settings")[2])
        self.browser.post("/settings/password", {"current": self.password, "password": "new password", "password2": "different"})
        self.assertIn("aren&#x27;t the same", self.browser.get("/settings")[2])
        self.browser.post("/settings/password", {"current": self.password, "password": "new password", "password2": "new password"})
        self.assertIn("Password changed", self.browser.get("/settings")[2])
        self.assertEqual(self.browser.get("/")[0], 200)
        self.assertEqual(other.get("/")[1]["location"], "./login")
        self.assertEqual(other.post("/login", {"password": self.password})[0], 401)
        self.assertEqual(other.post("/login", {"password": "new password"})[0], 303)

    def test_other_sites_are_refused(self):
        self.set_up()
        for path in ("/login", "/actions/check", "/settings/token", "/setup"):
            self.assertEqual(self.browser.post(path, {}, headers={"Origin": "http://server.example.test:8090"})[0], 403)
        status, headers, _ = self.browser.post("/actions/check", {}, headers={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual((status, headers["location"]), (303, "../"))

    def test_page_shows_videos_escaped(self):
        self.set_up()
        self.run_watcher()
        self.watcher.request_check()
        self.run_watcher()
        self.yt.set_feed(CH_A, "all", [("xss00000001", "<script>alert(1)</script>", iso(self.clock()))])
        self.watcher.request_check()
        self.run_watcher()
        body = self.browser.get("/")[2]
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
        self.assertNotIn("<script>alert", body)
        self.assertIn("Alpha &lt;b&gt;", body)
        self.assertIn("Sent to TubeArchivist", body)
        self.assertEqual(self.browser.get("/partial")[0], 200)
        self.assertIn('"channels": 1', self.browser.get("/api/status")[2])

    def test_page_says_how_long_after_upload_a_video_was_found(self):
        self.set_up()
        self.run_watcher()
        self.watcher.request_check()
        self.run_watcher()
        now = self.clock()
        self.yt.set_feed(CH_A, "all", [("late0000001", "Late", iso(now - 2 * 3600 - 300)),
                                       ("fast0000001", "Fast", iso(now - 250)),
                                       ("soon0000001", "Premiere", iso(now + 3 * 86400))])
        self.watcher.request_check()
        self.run_watcher()
        body = self.browser.get("/")[2]
        self.assertIn(", 4 min after upload</span>", body)
        self.assertIn(", 2 h 5 min after upload</span>", body)
        self.assertIn(", 3 days before its listed time</span>", body)

    def test_thumbnails_come_from_tubearchivist_once_downloaded(self):
        self.assertEqual(self.browser.get("/thumb/fast0000001.jpg")[0], 401)
        self.set_up()
        self.run_watcher()
        self.watcher.request_check()
        self.run_watcher()
        self.yt.set_feed(CH_A, "all", [("fast0000001", "Fast", iso(self.clock()))])
        self.watcher.request_check()
        self.run_watcher()
        body = self.browser.get("/")[2]
        self.assertNotIn("thumb/fast", body)   # not in TubeArchivist's library yet
        self.assertNotIn("ytimg", body)
        self.assertIn("img-src 'self';", self.browser.get("/")[1]["content-security-policy"])
        self.assertEqual(self.browser.get("/thumb/fast0000001.jpg")[0], 404)

        self.ta.videos["fast0000001"] = {"youtube_id": "fast0000001", "title": "Fast"}
        self.watcher.set_video("fast0000001", status="downloaded")
        self.assertIn('<img src="thumb/fast0000001.jpg"', self.browser.get("/")[2])
        status, headers, _ = self.browser.get("/thumb/fast0000001.jpg")
        self.assertEqual((status, headers["content-type"]), (200, "image/jpeg"))
        self.assertEqual(self.browser.body, JPEG)
        self.assertIn("private", headers["cache-control"])
        thumb_calls = [call for call in self.ta.calls if call[1].startswith("/media/")]
        self.assertEqual([call[1] for call in thumb_calls], ["/media/thumb/video/fast0000001.jpg"])

        self.ta.no_thumb.add("fast0000001")
        self.assertEqual(self.browser.get("/thumb/fast0000001.jpg")[0], 404)
        self.ta.stop()
        self.assertEqual(self.browser.get("/thumb/fast0000001.jpg")[0], 502)
        # Only videos the watcher found, and only by ID.
        self.assertEqual(self.browser.get("/thumb/xxxxxxxxxxx.jpg")[0], 404)
        self.assertEqual(self.browser.get("/thumb/..%2Fapi%2Fping.jpg")[0], 404)

    def test_bar_says_what_the_watcher_is_doing(self):
        self.assertEqual(self.browser.get("/now")[0], 401)
        self.assertEqual(self.browser.get("/events")[0], 401)
        self.set_up()
        self.run_watcher()
        self.watcher.request_check()
        self.run_watcher()
        state = json.loads(self.browser.get("/now")[2])
        self.assertEqual(state["tone"], "idle")
        self.assertIn("Waiting. Next: <b>Alpha &lt;b&gt;</b>", state["html"])
        self.assertIn("Last: Alpha &lt;b&gt;, first read", state["html"])
        page = self.browser.get("/")[2]
        self.assertIn('id="now" class="now idle"', page)

        self.watcher.set_activity("feed", channel="Alpha <b>", channel_id=CH_A, kind="shorts")
        state = json.loads(self.browser.get("/now")[2])
        self.assertEqual(state["tone"], "busy")
        self.assertIn('Checking <b>Alpha &lt;b&gt;</b> <span class="tag">Shorts</span>', state["html"])

    def test_bar_is_sent_as_it_changes(self):
        self.set_up()
        self.run_watcher()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/events", headers={"Cookie": self.browser.cookie})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertTrue(response.getheader("Content-Type").startswith("text/event-stream"))

        def next_event():
            while True:
                line = response.fp.readline().decode()
                if line.startswith("data: "):
                    return json.loads(line[6:])

        self.assertEqual(next_event()["tone"], "idle")
        self.watcher.set_activity("sync")
        self.assertIn("Reading the subscribed channels", next_event()["html"])
        conn.close()
        self.watcher.stop()
        for _ in range(100):
            if self.server.RequestHandlerClass.streams.open == 0:
                break
            time.sleep(0.05)
        self.assertEqual(self.server.RequestHandlerClass.streams.open, 0)

    def test_static_and_health_need_no_log_in(self):
        status, headers, _ = self.browser.get("/static/style.css")
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("text/css"))
        self.assertEqual(self.browser.get("/static/../web.py")[0], 404)
        self.assertEqual(self.browser.get("/healthz")[0], 200)


class EnvPasswordTest(WebTest):
    """WEB_PASSWORD in the environment: no setup, and the page can't change it."""

    def setUp(self):
        super().setUp(web_password="from the environment")

    def test_env_password(self):
        self.assertEqual(self.browser.get("/")[1]["location"], "./login")
        self.assertEqual(self.browser.get("/setup")[1]["location"], "./")
        self.assertEqual(self.browser.post("/login", {"password": "from the environment"})[0], 303)
        self.assertIn("WEB_PASSWORD", self.browser.get("/settings")[2])
        self.browser.post("/settings/password", {"current": "from the environment", "password": "new password",
                                                 "password2": "new password"})
        self.assertIn("set by WEB_PASSWORD", self.browser.get("/settings")[2])
        self.assertTrue(self.auth.check_password("from the environment"))

    # The setup-based tests don't apply when the environment sets the password.
    for _name in [n for n in dir(WebTest) if n.startswith("test_") and n != "test_static_and_health_need_no_log_in"]:
        locals()[_name] = None
    del _name


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.cfg = make_config("http://ta", "http://yt", self.tmp.name, ta_token="from-env")
        self.db = DB(os.path.join(self.tmp.name, "feedwatch.db"))
        self.auth = Auth(self.cfg, self.db, clock=self.clock)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_password_hash(self):
        stored = hash_password("correct horse")
        self.assertTrue(verify_password("correct horse", stored))
        self.assertFalse(verify_password("correct hors", stored))
        self.assertNotEqual(stored, hash_password("correct horse"), "each hash has its own salt")
        self.assertFalse(verify_password("x", "nonsense"))

    def test_sessions_expire_and_reset_clears_everything(self):
        self.auth.set_password("correct horse")
        session = self.auth.new_session()
        self.assertTrue(self.auth.session_valid(session))
        self.clock.advance(29 * 86400)
        self.assertTrue(self.auth.session_valid(session), "use keeps it alive")
        self.clock.advance(29 * 86400)
        self.assertTrue(self.auth.session_valid(session))
        self.clock.advance(31 * 86400)
        self.assertFalse(self.auth.session_valid(session))
        session = self.auth.new_session()
        self.auth.reset_password()
        self.assertTrue(self.auth.needs_setup())
        self.assertFalse(self.auth.session_valid(session))

    def test_token_saved_on_the_page_wins(self):
        self.assertEqual((self.auth.token(), self.auth.token_source()), ("from-env", "env"))
        self.auth.set_token("from-the-page")
        self.assertEqual((self.auth.token(), self.auth.token_source()), ("from-the-page", "page"))


if __name__ == "__main__":
    unittest.main()
