"""Topics: where videos from channels the user doesn't follow are sorted (0.27.0)."""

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
from media_coordinator.__main__ import connect_topics  # noqa: E402
from media_coordinator.auth import Auth  # noqa: E402
from media_coordinator.connections import Connections  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.devices import Devices  # noqa: E402
from media_coordinator.events import Events  # noqa: E402
from media_coordinator.lists import Lists  # noqa: E402
from media_coordinator.playlists import Playlists  # noqa: E402
from media_coordinator.progress import SCHEMA as PROGRESS_SCHEMA  # noqa: E402
from media_coordinator.seen import Seen  # noqa: E402
from media_coordinator.subscribers import SubscriberWatch  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.videos import VideoLookup  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from tests.fakes import FakeTA, FakeYouTube  # noqa: E402
from tests.test_watcher import Browser, make_config  # noqa: E402

DAY = 86400

# The two tables as 0.26.0 made them, with what's in them now.
OLD_TABLES = """
ALTER TABLE channel_videos RENAME TO new_videos;
ALTER TABLE channel_sizes RENAME TO new_sizes;
CREATE TABLE channel_videos (
    youtube_id TEXT PRIMARY KEY,   -- (0.22.0) every video TubeArchivist holds, with its channel
    channel_id TEXT NOT NULL,
    published REAL,                -- its `published`, as seconds since 1970, for the order
    vid_type TEXT,
    thumb_url TEXT                 -- (0.23.0) its `vid_thumb_url`, for the link table
);
CREATE TABLE channel_sizes (
    channel_id TEXT PRIMARY KEY,
    name TEXT,
    channel TEXT,
    media_size INTEGER NOT NULL,
    videos INTEGER NOT NULL,
    duration REAL NOT NULL
);
ALTER TABLE channel_sizes ADD COLUMN subscribers INTEGER;
ALTER TABLE channel_sizes ADD COLUMN newest REAL;
INSERT INTO channel_videos SELECT youtube_id, channel_id, published, vid_type, thumb_url FROM new_videos;
INSERT INTO channel_sizes SELECT channel_id, name, channel, media_size, videos, duration, subscribers, newest
    FROM new_sizes;
DROP TABLE new_videos;
DROP TABLE new_sizes;
"""


def channel(name: str) -> str:
    return "UC" + name.ljust(22, "0")


def vid(name: str) -> str:
    return name.ljust(11, "_")


FOLLOWED, BIG, SAW, PIPES, OTHER = map(channel, ("followed", "big", "saw", "pipes", "other"))


class Fixture(unittest.TestCase):
    """A subscribed channel with one video, one not subscribed to with six, and three with one or two."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.db.connect().executescript(PROGRESS_SCHEMA)
        self.events = Events(self.db)
        self.ta = FakeTA(page_size=4).start()
        self.yt = FakeYouTube().start()
        self.now = [time.time()]
        self.day, self.base = 0, -10_000
        for name, channel_id in (("Followed", FOLLOWED), ("Big", BIG), ("Saw", SAW), ("Pipes", PIPES), ("Other", OTHER)):
            self.add_channel(channel_id, name, channel_id == FOLLOWED)
        self.add("follow1", FOLLOWED, "Gaming")
        for n in range(6):
            self.add(f"big{n}", BIG, "Music")
        self.add("saw1", SAW, "Howto & Style")
        self.add("saw2", SAW, "Howto & Style")
        self.add("pipe1", PIPES, "Howto & Style")
        self.add("other1", OTHER, "Education")
        cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, ta_token=None)
        auth = Auth(cfg, self.db)
        self.watcher = Watcher(cfg, self.db, ta=TubeArchivist(cfg.ta_url, auth.token), events=self.events)
        self.watcher.last_loop = time.time() + 10 ** 9
        self.devices = Devices(self.db)
        ta = self.watcher.ta
        clock = lambda: self.now[0]  # noqa: E731
        self.lists = Lists(self.db, self.events, ta, threading.Event(), clock=clock)
        self.seen = Seen(self.db, self.events, ta, threading.Event(), clock=clock)
        self.watch = SubscriberWatch(self.db, ta, threading.Event(), clock=clock)
        self.playlists = Playlists(self.db, self.events, ta, VideoLookup(ta, self.db), clock=clock)
        self.connect()
        self.services = web.Services(Connections(self.db), lists=self.lists, seen=self.seen)
        self.services.topics = self.topics
        self.server = web.make_server(cfg, self.db, self.watcher, auth, self.devices, self.services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.browser = Browser(self.port)
        self.browser.post("/setup", {"password": "correct horse", "password2": "correct horse",
                                     "token": "secret-token"})
        _, self.token = self.devices.create("Pixel", "app")
        self.lists.read_sizes()
        self.seen.follow()
        self.topics.look()
        self.after = self.events.last_id()
        self.base = 0                                      # what's added from here on is a new download

    def tearDown(self):
        self.watcher.stop()
        self.server.shutdown()
        self.server.server_close()
        self.ta.stop()
        self.yt.stop()
        self.db.close()
        self.tmp.cleanup()

    def connect(self):
        self.topics = connect_topics(self.db, self.events, self.lists, self.seen, self.playlists, self.watch,
                                     threading.Event())
        self.topics.clock = lambda: self.now[0]

    def add_channel(self, channel_id, name, subscribed=False):
        self.ta.add_channel(channel_id, name)
        self.ta.channels[-1]["channel_subscribed"] = subscribed

    def add(self, name, channel_id, category=None, **more):
        self.day += 1
        video = self.ta.add_video(vid(name), title=name, channel_id=channel_id, published=f"2025-12-{31 - self.day:02d}",
                                  downloaded=int(self.now[0]) + self.base + self.day * 10, **more)
        video.update(category=[category] if category else [], description="long " * 100, vid_type="videos")
        return video

    def call(self, method, path, body=None, expect=200):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        conn.request(method, path, body=json.dumps(body) if body is not None else None,
                     headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        self.assertEqual(response.status, expect, raw[:300])
        return json.loads(raw) if raw else None

    def make(self, name):
        return self.call("POST", "/api/topics", {"name": name})["topic"]["id"]

    def place(self, topic_id, videos=(), channels=(), **more):
        return self.call("POST", "/api/topics/place", {"topic_id": topic_id, "youtube_ids": [vid(v) for v in videos],
                                                       "channel_ids": list(channels)}, **more)

    def inside(self, topic_id="unsorted", query="only=ids"):
        return [v.rstrip("_") for v in self.call("GET", f"/api/topics/{topic_id}/videos?{query}")["youtube_ids"]]

    def listed(self):
        return {c["name"] for c in self.call("GET", "/api/channels/sizes?sort=name")["channels"] if c["listed"]}

    def told(self):
        found = [e["data"] for e in self.events.after(self.after, 500) if e["type"] == "topics_changed"]
        self.after = self.events.last_id()
        return found


class PagesTest(Fixture):
    def test_everything_is_somewhere(self):
        """A listed channel, a topic or Unsorted: no video drops out of sight, whatever is done."""
        self.assertEqual(self.listed(), {"Followed", "Big"})
        self.assertEqual(self.inside(), ["other1", "pipe1", "saw2", "saw1"])
        wood, home = self.make("Woodworking"), self.make("Home")

        def check():
            places = {c["channel_id"] for c in self.call("GET", "/api/channels/sizes")["channels"] if c["listed"]}
            seen = {v.rstrip("_") for v, video in self.ta.videos.items() if video["channel"]["channel_id"] in places}
            for topic_id in (wood, home, "unsorted"):
                seen |= set(self.inside(topic_id))
            self.assertEqual(seen, {v.rstrip("_") for v in self.ta.videos})
        steps = [
            lambda: self.place(wood, ["big1"], [SAW]),
            lambda: self.place(home, ["saw1", "pipe1"], [BIG]),
            lambda: self.call("PUT", f"/api/topics/pins/{OTHER}", {"pinned": True}),
            lambda: self.call("PUT", "/api/topics/rule", {"channel_videos": None}),
            lambda: self.place(None, ["pipe1"], [BIG]),
            lambda: self.call("PUT", "/api/topics/rule", {"channel_videos": 1}),
            lambda: self.call("PUT", f"/api/topics/pins/{OTHER}", {"pinned": False}),
            lambda: self.call("PUT", "/api/topics/rule", {"channel_videos": 3}),
            lambda: self.place(None, [], [SAW]),
        ]
        check()
        for step in steps:
            step()
            check()

    def test_the_topics_tab(self):
        wood = self.make("Woodworking")
        empty = self.make("Empty")
        self.place(wood, ["pipe1"], [SAW])
        got = self.call("GET", "/api/topics")
        self.assertEqual([(t["id"], t["name"], t["videos"], t["channels"]) for t in got["topics"]],
                         [(wood, "Woodworking", 3, 1), (empty, "Empty", 0, 0)])
        self.assertEqual(got["topics"][0]["thumbs"], [f"/media/thumb/video/{vid(v)}.jpg" for v in ("pipe1", "saw2", "saw1")])
        self.assertEqual(got["topics"][0]["newest_download"], self.ta.videos[vid("pipe1")]["date_downloaded"])
        self.assertEqual((got["topics"][1]["newest_download"], got["topics"][1]["thumbs"]), (None, []))
        self.assertEqual((got["unsorted"]["id"], got["unsorted"]["videos"]), ("unsorted", 1))
        self.assertEqual(got["rule"], {"channel_videos": 5})
        self.assertIsNotNone(got["indexed"])
        one = self.call("GET", f"/api/topics/{wood}")
        self.assertEqual(one["topic"], got["topics"][0])
        self.assertEqual(one["placed"], [{"channel_id": SAW, "name": "Saw", "videos": 2}])
        self.assertEqual(self.call("GET", "/api/topics/unsorted")["placed"], [])
        ping = self.call("GET", "/api/ping")
        self.assertTrue({"topics", "topic_suggestions", "channels_changed"} <= set(ping["features"]))
        self.assertIn("2 topics, 1 video in Unsorted, 2 channels on the Channels tab", self.browser.get("/settings")[2])

    def test_a_topics_videos(self):
        wood = self.make("Woodworking")
        self.place(wood, ["pipe1", "saw1"], [SAW])
        self.db.execute("INSERT INTO progress(kind, key, position, finished, updated_at) "
                        "VALUES('youtube', ?, 42.0, 0, 1)", (vid("saw2"),))
        got = self.call("GET", f"/api/topics/{wood}/videos?size=2")
        self.assertEqual((got["page"], got["size"], got["total"]), (1, 2, 3))
        self.assertEqual([(v["youtube_id"], v["topic_by"]) for v in got["videos"]],
                         [(vid("pipe1"), "video"), (vid("saw2"), "channel")])
        self.assertEqual(got["videos"][1]["player"]["position"], 42.0)
        self.assertNotIn("description", got["videos"][0])
        self.assertNotIn("suggested", got["videos"][0])
        got = self.call("GET", f"/api/topics/{wood}/videos?size=2&page=2")
        self.assertEqual([(v["youtube_id"], v["topic_by"]) for v in got["videos"]], [(vid("saw1"), "video")])
        self.assertEqual(self.call("GET", f"/api/topics/{wood}/videos?page=9")["videos"], [])
        self.assertEqual(self.inside(wood, "only=ids&order=asc"), ["saw1", "saw2", "pipe1"])
        self.assertEqual(self.inside(wood, "only=ids&sort=published"), ["saw1", "saw2", "pipe1"])
        # Shown again: TubeArchivist isn't asked again.
        asked = len(self.ta.requests)
        self.call("GET", f"/api/topics/{wood}/videos")
        self.assertEqual(len(self.ta.requests), asked)
        for query in ("sort=size", "order=up", "page=x"):
            self.call("GET", f"/api/topics/{wood}/videos?{query}", expect=400)
        self.call("GET", "/api/topics/t_0000/videos", expect=404)
        self.call("GET", "/api/topics/nothing", expect=404)
        self.playlists.kept.clear()
        self.ta.stop()
        self.assertEqual(self.call("GET", f"/api/topics/{wood}/videos", expect=502)["code"], "ta_error")

    def test_where_things_are(self):
        wood = self.make("Woodworking")
        self.place(wood, ["pipe1", "later"], [SAW])
        self.call("PUT", f"/api/topics/pins/{PIPES}", {"pinned": True})
        ids = ",".join(vid(v) for v in ("pipe1", "saw1", "other1", "later"))
        got = self.call("GET", f"/api/topics/of?youtube_ids={ids}&channel_ids={SAW},{PIPES},{BIG}")
        self.assertEqual([(v["topic_id"], v["topic_by"]) for v in got["videos"]],
                         [(wood, "video"), (wood, "channel"), (None, None), (wood, "video")])
        self.assertEqual(got["channels"], [
            {"channel_id": SAW, "topic_id": wood, "pinned": False, "listed": False},
            {"channel_id": PIPES, "topic_id": None, "pinned": True, "listed": True},
            {"channel_id": BIG, "topic_id": None, "pinned": False, "listed": True}])
        many = ",".join(f"v{n:010d}" for n in range(501))
        self.call("GET", f"/api/topics/of?youtube_ids={many}", expect=400)
        self.assertEqual(self.call("GET", "/api/topics/of"), {"videos": [], "channels": []})

    def test_suggestions(self):
        def suggested():
            return {v["title"]: v["suggested"] for v in self.call("GET", "/api/topics/unsorted/videos")["videos"]}
        self.add("plain", OTHER)
        self.lists.read_sizes()
        got = suggested()
        self.assertEqual(got["saw1"], {"topic_id": None, "name": "Howto & Style"})
        self.assertIsNone(got["plain"])
        style = self.make("howto & style")                 # a topic of the category's name
        self.assertEqual(suggested()["saw1"], {"topic_id": style, "name": "howto & style"})
        tools, pipes = self.make("Tools"), self.make("Plumbing")
        self.place(tools, ["saw1"])
        self.place(pipes, ["pipe1", "big1"])
        self.add("pipe2", PIPES, "Howto & Style")
        self.lists.read_sizes()
        got = suggested()
        self.assertEqual(got["saw2"]["name"], "Tools")     # its channel's other video is there
        self.assertEqual(got["pipe2"]["name"], "Plumbing")
        self.assertEqual(got["other1"], {"topic_id": None, "name": "Education"})
        fresh = channel("fresh")
        self.add_channel(fresh, "Fresh")
        self.add("fresh1", fresh, "Music")
        self.lists.read_sizes()
        self.assertEqual(suggested()["fresh1"]["name"], "Plumbing")   # by its category (big1 is Music)


class ChangesTest(Fixture):
    def test_making_naming_and_ordering(self):
        a, b, c = self.make("  A   topic "), self.make("B"), self.make("👨‍👩‍👧 C")
        self.assertEqual([t["name"] for t in self.call("GET", "/api/topics")["topics"]], ["A topic", "B", "👨‍👩‍👧 C"])
        self.assertEqual([(e["what"], e["topic_ids"], e["device"]) for e in self.told()],
                         [("made", [t], "Pixel") for t in (a, b, c)])
        for name in ("a TOPIC", "Unsorted"):
            self.assertEqual(self.call("POST", "/api/topics", {"name": name}, expect=409)["code"], "name_taken")
        for name in ("", "  ", None, 5, "x" * 101, "a\u0000b", "\ud800"):
            self.call("POST", "/api/topics", {"name": name}, expect=400)
        self.call("PATCH", f"/api/topics/{c}", {"after": None})
        self.call("PATCH", f"/api/topics/{a}", {"name": "a", "after": b})

        def order():
            return [t["id"] for t in self.call("GET", "/api/topics")["topics"]]
        self.assertEqual(order(), [c, b, a])
        self.assertEqual([e["what"] for e in self.told()], ["changed", "changed"])
        self.assertEqual(self.call("PATCH", f"/api/topics/{a}", {"name": "A"})["topic"]["name"], "A")   # its own name
        self.told()
        self.call("PATCH", f"/api/topics/{a}", {"name": "A", "after": b})                                 # nothing new
        self.assertEqual(self.told(), [])
        self.call("PATCH", f"/api/topics/{a}", {"name": "b"}, expect=409)
        for body in ({}, {"after": a}, {"after": "t_0000"}, {"after": 3}, [1]):
            self.call("PATCH", f"/api/topics/{a}", body, expect=400)
        for method, path in (("PATCH", "/api/topics/t_0000"), ("PATCH", "/api/topics/unsorted"),
                             ("DELETE", "/api/topics/unsorted"), ("DELETE", "/api/topics/t_0000"),
                             ("PUT", f"/api/topics/{a}"), ("DELETE", f"/api/topics/{a}/videos")):
            self.call(method, path, {"name": "x"}, expect=404)
        self.make("D")
        self.assertEqual(len(order()), 4)

    def test_placing_and_deleting(self):
        wood, home = self.make("Woodworking"), self.make("Home")
        self.told()
        got = self.place(wood, ["saw1", "saw1", "not an ID!"], [PIPES, "UCshort"])
        self.assertEqual((got["changed"], got["topic"]["videos"], len(got["not_taken"])), (2, 2, 2))
        self.assertEqual(self.told(), [{"what": "placed", "topic_ids": [wood, "unsorted"], "youtube_ids": [vid("saw1")],
                                        "channel_ids": [PIPES], "device": "Pixel"}])
        self.assertEqual(self.place(wood, ["saw1"], [PIPES])["changed"], 0)      # safe to send twice
        self.assertEqual(self.told(), [])
        self.place(home, ["pipe1"])                        # a video's own topic goes before its channel's
        self.assertEqual((self.inside(wood), self.inside(home)), (["saw1"], ["pipe1"]))
        self.assertEqual(set(self.told()[0]["topic_ids"]), {wood, home})
        self.assertIsNone(self.place(None, ["pipe1"])["topic"])                 # back to its channel's
        self.assertEqual(self.inside(wood), ["pipe1", "saw1"])
        self.add("pipe2", PIPES)
        self.lists.read_sizes()
        self.assertIn("pipe2", self.inside(wood))          # later downloads of a placed channel
        self.place(home, [], [BIG])                        # a channel with many videos leaves the Channels tab
        self.assertEqual(self.listed(), {"Followed"})
        self.assertIn(BIG, self.told()[-1]["channel_ids"])
        self.place(home, [], [FOLLOWED])                   # one subscribed to is in both places
        self.assertEqual((self.listed(), len(self.inside(home))), ({"Followed"}, 7))
        videos = len(self.ta.videos)
        self.assertEqual(self.call("DELETE", f"/api/topics/{home}"), {"topic": None, "deleted": home})
        self.assertEqual(self.listed(), {"Followed", "Big"})
        self.call("DELETE", f"/api/topics/{wood}")
        self.assertEqual(self.inside(), ["pipe2", "other1", "pipe1", "saw2", "saw1"])
        self.assertEqual(len(self.ta.videos), videos)
        self.assertEqual([e["what"] for e in self.told()][-2:], ["deleted", "deleted"])
        self.assertEqual(self.db.one("SELECT (SELECT COUNT(*) FROM topic_videos) + (SELECT COUNT(*) FROM topic_channels) "
                                     "AS n")["n"], 0)
        self.place(wood, ["saw1"], expect=404)
        for body in ({}, {"topic_id": None}, {"youtube_ids": [vid("saw1")]}, {"topic_id": None, "youtube_ids": "x"},
                     {"topic_id": None, "youtube_ids": [1]},
                     {"topic_id": None, "youtube_ids": [f"v{n:010d}" for n in range(501)]}):
            self.call("POST", "/api/topics/place", body, expect=400)

    def test_pins_and_the_rule(self):
        got = self.call("PUT", f"/api/topics/pins/{SAW}", {"pinned": True})
        self.assertEqual(got, {"channel_id": SAW, "topic_id": None, "pinned": True, "listed": True})
        self.assertEqual(self.inside(), ["other1", "pipe1"])
        self.assertEqual(self.told(), [{"what": "pinned", "topic_ids": ["unsorted"], "youtube_ids": [],
                                        "channel_ids": [SAW], "device": "Pixel"}])
        self.call("PUT", f"/api/topics/pins/{SAW}", {"pinned": True})
        self.assertEqual(self.told(), [])
        self.assertEqual(self.call("PUT", "/api/topics/rule", {"channel_videos": None}), {"rule": {"channel_videos": None}})
        self.assertEqual(self.listed(), {"Followed", "Saw"})
        told = self.told()
        self.assertEqual((told[0]["what"], told[0]["channel_ids"]), ("rule", [BIG]))
        self.call("PUT", "/api/topics/rule", {"channel_videos": 1})
        self.assertEqual(self.inside(), [])
        for value in (0, -1, True, 1.5, "5", 10 ** 9):
            self.call("PUT", "/api/topics/rule", {"channel_videos": value}, expect=400)
        self.call("PUT", "/api/topics/rule", {}, expect=400)
        self.call("PUT", f"/api/topics/pins/{SAW}", {}, expect=400)
        self.call("PUT", "/api/topics/pins/nochannel", {"pinned": True}, expect=404)

    def test_only_an_apps_token(self):
        _, self.token = self.devices.create("reader", "feeds")
        for method, path in (("GET", "/api/topics"), ("POST", "/api/topics"), ("POST", "/api/topics/place"),
                             ("PUT", "/api/topics/rule"), ("DELETE", "/api/topics/t_00"), ("POST", "/api/channels/changed")):
            self.call(method, path, {}, expect=403)


class FollowingTest(Fixture):
    """What changes in TubeArchivist, and what's told of it."""

    def test_downloads_and_deletions(self):
        wood = self.make("Woodworking")
        self.place(wood, ["later"], [SAW])                 # placed as its link is queued
        self.told()
        self.add("later", OTHER)
        self.add("saw3", SAW)
        self.add("pipe2", PIPES)
        self.seen.follow()                                 # the minute's look
        self.assertTrue(self.topics.look())
        event = self.told()[0]
        self.assertEqual((event["what"], set(event["topic_ids"]), event["device"]), ("videos", {wood, "unsorted"}, None))
        self.assertEqual(event["youtube_ids"], sorted(vid(v) for v in ("later", "saw3", "pipe2")))
        self.assertFalse(self.topics.look())
        self.assertEqual(self.inside(wood), ["saw3", "later", "saw2", "saw1"])
        self.lists.read_sizes()                            # deleted, and downloaded again within 30 days
        video = self.ta.videos.pop(vid("later"))
        self.lists.read_sizes()
        self.assertNotIn("later", self.inside(wood))
        self.now[0] += 29 * DAY
        self.lists.read_sizes()
        self.ta.videos[vid("later")] = video
        self.lists.read_sizes()
        self.assertIn("later", self.inside(wood))
        del self.ta.videos[vid("later")]
        self.lists.read_sizes()
        self.now[0] += 31 * DAY
        self.lists.read_sizes()
        self.ta.videos[vid("later")] = video
        self.lists.read_sizes()
        self.assertNotIn("later", self.inside(wood))
        self.assertIn("later", self.inside())

    def test_a_channel_that_grows(self):
        for n in range(3, 6):
            self.assertEqual(self.listed(), {"Followed", "Big"})
            self.add(f"saw{n}", SAW)
            self.seen.follow()
        self.assertEqual(self.listed(), {"Followed", "Big", "Saw"})
        self.topics.look()
        event = self.told()[-1]
        self.assertEqual((event["topic_ids"], event["channel_ids"]), (["unsorted"], [SAW]))

    def test_subscriptions(self):
        self.ta.channels[3]["channel_subscribed"] = True   # Pipes, in TubeArchivist itself
        self.watch.check()
        self.assertEqual(self.listed(), {"Followed", "Big", "Pipes"})
        self.assertTrue(self.topics.look())
        self.assertEqual(self.told()[0]["channel_ids"], [PIPES])
        self.ta.channels[0]["channel_subscribed"] = False
        self.assertEqual(self.call("POST", "/api/channels/changed"), {"read": True})
        self.assertEqual(self.listed(), {"Big", "Pipes"})
        self.assertIn("follow1", self.inside())
        # One TubeArchivist hasn't told of before is on the list without waiting for the next whole read.
        fresh = channel("fresh")
        self.add_channel(fresh, "Fresh", True)
        self.call("POST", "/api/channels/changed")
        self.assertIn("Fresh", self.listed())
        self.assertTrue(self.topics.look())
        event = self.told()[0]
        self.assertEqual((event["what"], fresh in event["channel_ids"]), ("videos", True))

    def test_a_new_channels_download(self):
        """The channels are read again at once for one that isn't in the list."""
        fresh = channel("fresh")
        self.add_channel(fresh, "Fresh")
        self.add("fresh1", fresh)
        self.watch.wake.clear()
        self.seen.follow()
        self.assertTrue(self.watch.wake.is_set())
        self.watch.check()
        got = next(c for c in self.call("GET", "/api/channels/sizes")["channels"] if c["channel_id"] == fresh)
        self.assertEqual((got["name"], got["videos"], got["listed"], got["topic_id"]), ("Fresh", 1, False, None))
        self.assertEqual(self.inside()[0], "fresh1")
        self.watch.wake.clear()
        self.add("fresh2", fresh)
        self.seen.follow()
        self.assertFalse(self.watch.wake.is_set())

    def test_seen_marks(self):
        self.add("saw3", SAW)
        self.seen.follow()
        self.topics.look()
        self.told()
        self.assertEqual(self.call("GET", "/api/topics")["unsorted"]["unseen"], 1)
        self.topics.wake.clear()
        self.seen.opened([vid("saw3")], "Desktop")
        self.assertTrue(self.topics.wake.is_set())
        self.topics.look()
        self.assertEqual(self.told(), [{"what": "videos", "topic_ids": ["unsorted"], "youtube_ids": [vid("saw3")],
                                        "channel_ids": [], "device": None}])
        self.assertEqual(self.call("GET", "/api/topics")["unsorted"]["unseen"], 0)

    def test_after_a_restart(self):
        wood = self.make("Woodworking")
        self.place(wood, [], [SAW])
        self.told()
        self.connect()                                     # nothing changed meanwhile
        self.assertFalse(self.topics.look())
        self.connect()
        self.add("saw3", SAW)
        self.lists.read_sizes()
        self.assertTrue(self.topics.look())
        self.assertEqual([(e["what"], e["topic_ids"], e["youtube_ids"]) for e in self.told()], [("videos", [wood], [])])

    def test_from_a_database_before_0_27(self):
        conn = self.db.connect()
        conn.executescript(OLD_TABLES)
        self.db.execute("DELETE FROM meta WHERE key='channel_videos_downloads'")
        ta = self.watcher.ta
        lists = Lists(self.db, self.events, ta, threading.Event())
        self.assertEqual({r["channel_id"] for r in self.db.all("SELECT channel_id FROM channel_sizes WHERE subscribed=1")},
                         {FOLLOWED})
        self.assertIsNone(self.call("GET", "/api/topics")["indexed"])
        self.assertEqual(len(self.inside()), 4)            # known, though not yet in the order of their downloads
        lists.read_sizes()
        self.assertIsNotNone(self.call("GET", "/api/topics")["indexed"])
        self.assertEqual(self.inside()[0], "other1")


if __name__ == "__main__":
    unittest.main()
