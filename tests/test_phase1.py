"""Phase 1: YouTube's bot detection, subscription events, Jellyfin, the archiver, ntfy, and their
settings."""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator import notify, web  # noqa: E402
from media_coordinator.archiver import ArchiverLink  # noqa: E402
from media_coordinator.auth import Auth  # noqa: E402
from media_coordinator.connections import Connections  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.devices import Devices  # noqa: E402
from media_coordinator.events import Events  # noqa: E402
from media_coordinator.jellyfin import Jellyfin, JellyfinFollower, map_path  # noqa: E402
from media_coordinator.notify import Ntfy, message_for, split_topic  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.watcher import Watcher, parse_utc  # noqa: E402
from tests.fakes import Clock, FakeArchiver, FakeJellyfin, FakeTA, FakeYouTube, _JsonFake  # noqa: E402
from tests.test_watcher import CH_A, CH_B, Browser, make_config  # noqa: E402


def wait_until(test, timeout=10.0, every=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if test():
            return True
        time.sleep(every)
    return False


class FakeNtfy(_JsonFake):
    def route(self, method, path, query, body, headers):
        if method == "POST" and path == "/":
            if headers.get("authorization") == "Bearer wrong":
                return 403, {"error": "forbidden"}
            return 200, {"id": "x"}
        return 404, {"error": "not found"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.events = Events(self.db)
        self.connections = Connections(self.db)
        self.stopping = threading.Event()
        self.said = []

    def tearDown(self):
        self.stopping.set()
        self.db.close()
        self.tmp.cleanup()

    def say(self, level, text):
        self.said.append((level, text))

    def types(self):
        return [e["type"] for e in self.events.after(0, 1000)]


class WatcherEventsTest(Base):
    def setUp(self):
        super().setUp()
        self.ta = FakeTA().start()
        self.yt = FakeYouTube().start()
        self.ta.add_channel(CH_A, "Alpha")
        self.yt.set_feed(CH_A, "all", [])
        self.clock = Clock(1_800_000_000.0)   # 2027-01-15 08:00 UTC
        cfg = make_config(self.ta.url, self.yt.url, self.tmp.name)
        self.watcher = Watcher(cfg, self.db, clock=self.clock, events=self.events)

    def tearDown(self):
        self.ta.stop()
        self.yt.stop()
        super().tearDown()

    def test_utc_times(self):
        self.assertEqual(parse_utc("2027-01-15T08:00:00"), 1_800_000_000.0)
        self.assertEqual(parse_utc("2027-01-15T09:00:00+01:00"), 1_800_000_000.0)
        self.assertEqual(parse_utc("2027-01-15T08:00:00.123456Z"), 1_800_000_000.123456)
        self.assertIsNone(parse_utc("not a time"))

    def test_bot_detection_is_told_once_and_only_when_new(self):
        self.ta.task_results = [  # before the first check: old news
            {"task_id": "old", "name": "download_pending", "status": "FAILURE",
             "result": "Sign in to confirm you're not a bot", "date_done": "2027-01-15T07:00:00"}]
        self.watcher.check_tasks()
        self.assertEqual(self.types(), [])
        self.ta.task_results += [
            {"task_id": "t1", "name": "update_subscribed", "status": "FAILURE",
             "result": "ERROR: [youtube] abc: Sign in to confirm you’re not a bot.",
             "date_done": "2027-01-15T08:05:00+00:00"},
            {"task_id": "t2", "name": "download_pending", "status": "FAILURE",
             "result": "disk full", "date_done": "2027-01-15T08:06:00"},
            {"task_id": "t3", "name": "something_new", "status": "FAILURE", "result": None,
             "traceback": "... Bot Detection triggered", "date_done": "2027-01-15T08:07:00"}]
        self.clock.advance(600)
        self.watcher.check_tasks()
        self.watcher.check_tasks()
        found = [e for e in self.events.after(0, 100) if e["type"] == "ta_blocked"]
        self.assertEqual([e["data"]["task_id"] for e in found], ["t1", "t3"])
        self.assertEqual(found[0]["data"]["label"], "The subscription rescan")
        self.assertEqual(found[1]["data"]["label"], "A background task")
        self.assertEqual(found[0]["data"]["date_done"], "2027-01-15T08:05:00+00:00")

    def test_subscriptions_are_told_after_the_first_read(self):
        self.watcher.sync_channels()
        self.assertNotIn("channel_subscribed", self.types())
        self.ta.add_channel(CH_B, "Bravo")
        self.yt.set_feed(CH_B, "all", [])
        self.watcher.sync_channels()
        self.ta.channels[0]["channel_subscribed"] = False
        self.watcher.sync_channels()
        events = [(e["type"], e["data"]["channel_id"]) for e in self.events.after(0, 100)
                  if e["type"].startswith("channel_")]
        self.assertEqual(events, [("channel_subscribed", CH_B), ("channel_unsubscribed", CH_A)])


class NtfyTest(Base):
    def setUp(self):
        super().setUp()
        self.server = FakeNtfy().start()

    def tearDown(self):
        self.server.stop()
        super().tearDown()

    def test_topic_and_messages(self):
        self.assertEqual(split_topic("https://ntfy.sh/abc"), ("https://ntfy.sh/", "abc"))
        self.assertEqual(split_topic("http://server.example.test:81/sub/t/"), ("http://server.example.test:81/sub/", "t"))
        with self.assertRaises(notify.NtfyError):
            split_topic("ntfy.sh/abc")
        note = message_for({"type": "video_downloaded", "data": {"youtube_id": "abcdefghijk", "title": "T",
                                                                  "channel": "Alpha"}}, "http://server.example.test:8000")
        self.assertEqual(note["title"], "Downloaded: Alpha")
        self.assertEqual(note["click"], "http://server.example.test:8000/video/abcdefghijk/")
        episode = message_for({"type": "jellyfin_item_added", "data": {"name": "Pilot", "series": "Show",
                                                                       "season": 1, "episode": 2}})
        self.assertEqual(episode["message"], "Show S01E02: Pilot")
        self.assertIsNone(message_for({"type": "something_else", "data": {}}))

    def test_sends_chosen_types_with_the_token(self):
        self.connections.set_ntfy(self.server.url + "/topic-1", "tk", ["video_downloaded", "channel_subscribed"])
        sender = Ntfy(self.connections, self.events, self.stopping, say=self.say)
        sender.start()
        self.events.add("video_found", {"youtube_id": "abcdefghijk", "title": "skip"})
        self.events.add("video_downloaded", {"youtube_id": "abcdefghijk", "title": "keep", "channel": "A"})
        self.events.add("channel_unsubscribed", {"channel_id": CH_A, "channel": "Alpha"})
        self.assertTrue(wait_until(lambda: len(self.server.posts("/")) == 2))
        time.sleep(0.2)
        posts = self.server.posts("/")
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0][3]["topic"], "topic-1")
        self.assertEqual(posts[0][3]["message"], "keep")
        self.assertEqual(posts[0][4]["authorization"], "Bearer tk")
        self.assertEqual(posts[1][3]["message"], "Unsubscribed from Alpha")

    def test_errors(self):
        with self.assertRaises(notify.NtfyError) as caught:
            notify.send(self.server.url + "/t", "wrong", {"message": "x"})
        self.assertIn("403", str(caught.exception))


class ArchiverTest(Base):
    def setUp(self):
        super().setUp()
        self.archiver = FakeArchiver().start()
        self.jf = FakeJellyfin().start()
        self.connections.set_archiver(self.archiver.url, "arch-token")
        self.link = ArchiverLink(self.connections, self.events, self.stopping, say=self.say)

    def tearDown(self):
        self.archiver.stop()
        self.jf.stop()
        super().tearDown()

    def test_paths(self):
        self.assertEqual(map_path("/media/jrwi/", "Show/S01/e.mkv"), "/media/jrwi/Show/S01/e.mkv")
        self.assertEqual(map_path("/media/jrwi", "/Show/e.mkv"), "/media/jrwi/Show/e.mkv")
        self.assertIsNone(map_path("/media/jrwi", "../etc/passwd"))
        self.assertIsNone(map_path("/media/jrwi", ""))

    def test_seen_waits_for_the_feature(self):
        client = self.link.client()
        self.link.refresh(client)
        self.events.add("video_downloaded", {"youtube_id": "abcdefghijk"})
        self.link.send_seen(client)
        self.assertEqual(self.archiver.posts("/api/tubearchivist/seen"), [])
        self.assertEqual(len([s for s in self.said if "tubearchivist/seen" in s[1]]), 1)
        self.archiver.features.append("ta_seen")
        self.link.poke()
        self.link.refresh(client)
        self.events.add("video_downloaded", {"youtube_id": "abcdefghijk"})
        self.events.add("video_downloaded", {"youtube_id": "bbcdefghijk"})
        self.events.add("video_downloaded", {"youtube_id": "not an id"})
        self.link.send_seen(client)
        posts = self.archiver.posts("/api/tubearchivist/seen")
        self.assertEqual(posts[0][3], {"videos": [{"youtube_id": "abcdefghijk", "change": "new"},
                                                   {"youtube_id": "bbcdefghijk", "change": "new"}]})
        self.assertEqual(posts[0][4]["authorization"], "Token arch-token")

    def test_files_changed_are_rescanned_in_jellyfin(self):
        self.archiver.events = [{"id": 1, "type": "files_changed", "data": {"all": False, "paths": [{"path": "Old/a.mkv"}]}}]
        client = self.link.client()
        self.link.refresh(client)
        self.link.follow_events(client)          # the first time: history isn't news
        self.assertEqual(self.db.get_meta("archiver_event_id"), "1")
        answer = Jellyfin(self.jf.url, None, "dev").sign_in("coord", "pw")
        self.connections.set_jellyfin(self.jf.url, answer["token"], answer["user_id"], answer["user_name"])
        self.connections.set_media_path("/media/jrwi")
        self.archiver.events += [
            {"id": 2, "type": "post_added", "post_id": 5},
            {"id": 3, "type": "files_changed", "post_id": None, "data": {"all": False, "count": 4, "paths": [
                {"path": "Show/S01/e1.mkv", "change": "created"}, "Show/S01/e1.nfo",
                {"path": "../x", "change": "deleted"}, {"path": "Show/S01/old.mkv", "change": "deleted"}]}},
            {"id": 4, "type": "files_changed", "post_id": None, "data": {"all": True, "count": 900, "paths": []}}]
        self.link.follow_events(client)
        posts = self.jf.posts("/Library/Media/Updated")
        self.assertEqual(posts[0][3], {"Updates": [
            {"Path": "/media/jrwi/Show/S01/e1.mkv", "UpdateType": "Created"},
            {"Path": "/media/jrwi/Show/S01/e1.nfo", "UpdateType": "Modified"},
            {"Path": "/media/jrwi/Show/S01/old.mkv", "UpdateType": "Deleted"}]})
        self.assertEqual(posts[1][3], {"Updates": [{"Path": "/media/jrwi", "UpdateType": "Modified"}]})
        self.assertEqual(self.db.get_meta("archiver_event_id"), "4")
        self.link.follow_events(client)
        self.assertEqual(len(self.jf.posts("/Library/Media/Updated")), 2)

    def test_a_wrong_token_shows(self):
        self.connections.set_archiver(self.archiver.url, "wrong")
        self.link.start()
        self.assertTrue(wait_until(lambda: self.link.state["ok"] is False))
        self.assertIn("token", self.link.state["error"])


class JellyfinTest(Base):
    def setUp(self):
        super().setUp()
        self.jf = FakeJellyfin().start()
        self.jf.add_item("old", "Old one", "2027-01-10T10:00:00.0000000Z")
        answer = Jellyfin(self.jf.url, None, self.connections.device_id()).sign_in("coord", "pw")
        self.connections.set_jellyfin(self.jf.url, answer["token"], answer["user_id"], answer["user_name"])
        port = self.jf.socket_port
        self.patch = unittest.mock.patch.object(Jellyfin, "socket_url", lambda client: f"ws://127.0.0.1:{port}/socket")
        self.patch.start()
        self.follower = JellyfinFollower(self.connections, self.events, self.stopping, say=self.say)

    def tearDown(self):
        self.stopping.set()
        self.jf.stop()
        self.patch.stop()
        super().tearDown()

    def added(self):
        return [e["data"]["jellyfin_id"] for e in self.events.after(0, 100) if e["type"] == "jellyfin_item_added"]

    def test_sign_in(self):
        with self.assertRaises(Exception) as caught:
            Jellyfin(self.jf.url, None, "dev").sign_in("coord", "nope")
        self.assertIn("didn't accept", str(caught.exception))
        header = Jellyfin(self.jf.url, "tok", "dev-1").auth_header()
        self.assertTrue(header.startswith('MediaBrowser Client="media-coordinator"'))
        self.assertIn('DeviceId="dev-1"', header)
        self.assertIn('Token="tok"', header)

    def test_live_and_catch_up(self):
        self.follower.start()
        self.assertTrue(wait_until(lambda: self.follower.state["connected"] and self.jf.sockets))
        self.assertEqual(self.added(), [])   # what was there at the first connection isn't news
        self.assertIn("Token=", self.jf.socket_headers[0]["Authorization"])
        self.jf.add_item("new1", "Pilot", "2027-01-15T10:00:00.1234567Z", SeriesName="Show",
                         ParentIndexNumber=1, IndexNumber=1)
        self.jf.add_item("folder", "Season 1", "2027-01-15T10:00:00Z", kind="Season", IsFolder=True)
        self.jf.push({"MessageType": "LibraryChanged", "Data": {"ItemsAdded": ["new1", "folder"]}})
        self.assertTrue(wait_until(lambda: self.added() == ["new1"]))
        self.jf.push({"MessageType": "LibraryChanged", "Data": {"ItemsAdded": ["new1"]}})
        self.jf.push({"MessageType": "ForceKeepAlive", "Data": 60})
        self.assertTrue(wait_until(lambda: [m.get("MessageType") for m in self.jf.received] == ["KeepAlive"] * 2))
        # dropped: what came meanwhile is found when it connects again
        for ws in list(self.jf.sockets):
            self.jf.sockets.remove(ws)
            ws.close()
        self.jf.add_item("new2", "Film", "2027-01-15T11:00:00Z", kind="Movie")
        self.assertTrue(wait_until(lambda: self.added() == ["new1", "new2"], timeout=20))
        event = [e for e in self.events.after(0, 100) if e["type"] == "jellyfin_item_added"][0]
        self.assertEqual((event["data"]["series"], event["data"]["episode"]), ("Show", 1))
        self.assertEqual(event["data"]["created"], "2027-01-15T10:00:00+00:00")


class SettingsTest(Base):
    password = "correct horse"

    def setUp(self):
        super().setUp()
        self.ta = FakeTA().start()
        self.yt = FakeYouTube().start()
        self.jf = FakeJellyfin(password="jelly-secret-pass").start()
        self.archiver = FakeArchiver().start()
        self.ntfy = FakeNtfy().start()
        self.ta.add_channel(CH_A, "Alpha")
        self.yt.set_feed(CH_A, "all", [])
        self.cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, ta_token=None)
        self.auth = Auth(self.cfg, self.db)
        self.watcher = Watcher(self.cfg, self.db, ta=TubeArchivist(self.cfg.ta_url, self.auth.token),
                               events=self.events)
        self.watcher.last_loop = time.time() + 10 ** 9
        self.devices = Devices(self.db)
        services = web.Services(self.connections, JellyfinFollower(self.connections, self.events, self.stopping))
        self.server = web.make_server(self.cfg, self.db, self.watcher, self.auth, self.devices, services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.browser = Browser(self.server.server_address[1])
        self.browser.post("/setup", {"password": self.password, "password2": self.password, "token": "secret-token"})

    def tearDown(self):
        self.watcher.stop()
        self.server.shutdown()
        self.server.server_close()
        for fake in (self.ta, self.yt, self.jf, self.archiver, self.ntfy):
            fake.stop()
        super().tearDown()

    def page(self):
        return self.browser.get("/settings")[2]

    def ping_features(self):
        return json.loads(self.browser.get("/api/ping")[2])["features"]

    def test_jellyfin(self):
        self.assertIn("ta_blocked", self.ping_features())
        self.assertNotIn("jellyfin_events", self.ping_features())
        status, headers, _ = self.browser.post("/settings/jellyfin", {"url": self.jf.url + "/", "username": "coord",
                                                                     "password": "nope"})
        self.assertEqual(status, 303)
        self.assertIn("didn&#x27;t accept", self.page())
        self.browser.post("/settings/jellyfin", {"url": self.jf.url, "username": "coord",
                                                 "password": "jelly-secret-pass"})
        self.assertIn("Signed in to Jellyfin as coord", self.page())
        self.assertEqual(self.connections.jellyfin()["url"], self.jf.url)
        self.assertNotIn("jelly-secret-pass", json.dumps([dict(r) for r in self.db.all("SELECT * FROM meta")]))
        self.assertIn("jellyfin_events", self.ping_features())
        self.browser.post("/settings/jellyfin/signout", {})
        self.assertIsNone(self.connections.jellyfin())

    def test_archiver(self):
        self.browser.post("/settings/archiver", {"url": self.archiver.url, "token": "nope", "media_path": ""})
        self.assertIn("doesn&#x27;t accept that token", self.page())
        self.browser.post("/settings/archiver", {"url": self.archiver.url, "token": "arch-token",
                                                 "media_path": "relative"})
        self.assertIn("full path", self.page())
        self.browser.post("/settings/archiver", {"url": self.archiver.url, "token": "arch-token",
                                                 "media_path": "/media/jrwi"})
        self.assertIn("takes the token", self.page())
        self.assertEqual(self.connections.media_path(), "/media/jrwi")
        # an empty token keeps the saved one
        self.browser.post("/settings/archiver", {"url": self.archiver.url, "token": "", "media_path": "/m"})
        self.assertEqual(self.connections.archiver()["token"], "arch-token")
        self.browser.post("/settings/archiver/forget", {})
        self.assertIsNone(self.connections.archiver())

    def test_ntfy(self):
        page = self.page()
        self.assertIn('name="type_video_downloaded" checked', page)
        self.assertIn('name="type_video_found" >', page)
        self.browser.post("/settings/ntfy", {"url": "nonsense", "token": ""})
        self.assertIn("should look like", self.page())
        self.browser.post("/settings/ntfy", {"url": self.ntfy.url + "/mine", "token": "tk",
                                             "type_video_found": "on", "type_ta_blocked": "on"})
        config = self.connections.ntfy()
        self.assertEqual((config["token"], config["types"]), ("tk", ["video_found", "ta_blocked"]))
        self.browser.post("/settings/ntfy", {"url": self.ntfy.url + "/mine", "token": "", "type_ta_blocked": "on"})
        self.assertEqual(self.connections.ntfy()["token"], "tk")
        self.browser.post("/settings/ntfy/test", {})
        self.assertIn("Sent.", self.page())
        self.assertEqual(self.ntfy.posts("/")[0][3]["topic"], "mine")
        self.browser.post("/settings/ntfy", {"url": "", "token": ""})
        self.assertIsNone(self.connections.ntfy())

    def test_dashboard_cards(self):
        page = self.browser.get("/")[2]
        self.assertIn("Jellyfin", page)
        self.assertIn("Archiver", page)


if __name__ == "__main__":
    unittest.main()
