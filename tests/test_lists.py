"""Phase 4: Removed from YouTube, Watch Later and featured channels."""

import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator import web  # noqa: E402
from media_coordinator.auth import Auth  # noqa: E402
from media_coordinator.connections import Connections  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.devices import Devices  # noqa: E402
from media_coordinator.events import Events  # noqa: E402
from media_coordinator.lists import Lists  # noqa: E402
from media_coordinator.notify import message_for  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from tests.fakes import FakeTA, FakeYouTube  # noqa: E402
from tests.test_watcher import CH_A, Browser, make_config  # noqa: E402

WL = "PLwatchlater0000000000000000000000"


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.events = Events(self.db)
        self.stopping = threading.Event()
        self.ta = FakeTA(page_size=3).start()
        self.lists = Lists(self.db, self.events, TubeArchivist(self.ta.url, "secret-token"), self.stopping)

    def tearDown(self):
        self.stopping.set()
        self.ta.stop()
        self.db.close()
        self.tmp.cleanup()

    def library(self, videos: int, removed: list[int]) -> None:
        for n in range(videos):
            self.ta.add_video(f"vid{n:08d}", published=f"2026-01-{n % 28 + 1:02d}T00:{n % 60:02d}:00",
                              active=n not in removed, channel_id=f"UC{n % 3}", channel_name=f"Channel {n % 3}")
        for n in range(3):
            self.ta.add_channel(f"UC{n}", f"Channel {n}")

    def kinds(self) -> list[str]:
        return [e["type"] for e in self.events.after(0, 500)]


class RemovedTest(Fixture):
    def test_few_come_from_the_search(self):
        self.library(10, [2, 7])
        self.lists.check_removed()
        page = self.lists.removed_page()
        self.assertEqual(page["total"], 2)
        self.assertEqual([v["youtube_id"] for v in page["videos"]], ["vid00000007", "vid00000002"])  # newest first
        self.assertNotIn("_index", page["videos"][0])
        self.assertIsNotNone(page["indexed"])
        self.assertFalse(any(path == "/api/video/" for _, path, _, _ in self.ta.calls))
        self.assertEqual(self.kinds(), [])          # the first read tells nothing

    def test_many_read_every_page(self):
        removed = list(range(0, 40))
        self.library(45, removed)
        self.lists.check_removed()
        self.assertEqual(self.lists.removed_page(size=100)["total"], 40)
        pages = self.lists.removed_page(page=2, size=25)
        self.assertEqual((len(pages["videos"]), pages["more"]), (15, False))
        self.assertTrue(self.lists.removed_page(page=1, size=25)["more"])

    def test_past_tubearchivists_result_window_by_channel(self):
        self.ta.result_window = 9                   # stands in for 10,000
        with unittest.mock.patch("media_coordinator.lists.TA_RESULT_WINDOW", 9), \
                unittest.mock.patch("media_coordinator.lists.SEARCH_LIMIT", 0):
            self.library(15, [1, 13])
            self.lists.check_removed()
        self.assertEqual({v["youtube_id"] for v in self.lists.removed_page()["videos"]},
                         {"vid00000001", "vid00000013"})
        self.assertTrue(any(path == "/api/channel/" for _, path, _, _ in self.ta.calls))

    def test_a_change_of_count_reads_again_and_tells_new_ones(self):
        self.library(10, [2])
        self.lists.check_removed()
        self.ta.calls.clear()
        self.lists.check_removed()                  # same count, read today: the stats only
        self.assertEqual([path for _, path, _, _ in self.ta.calls], ["/api/stats/video/"])
        self.ta.videos["vid00000005"]["active"] = False
        self.ta.videos["vid00000002"]["active"] = True    # back on YouTube
        self.ta.videos["vid00000003"]["active"] = False
        self.lists.check_removed()
        self.assertEqual({v["youtube_id"] for v in self.lists.removed_page()["videos"]},
                         {"vid00000005", "vid00000003"})
        told = [e for e in self.events.after(0, 50) if e["type"] == "video_removed"]
        self.assertEqual({e["data"]["youtube_id"] for e in told}, {"vid00000005", "vid00000003"})
        self.assertEqual({e["data"]["youtube_id"]: e["data"]["channel"] for e in told}["vid00000005"], "Channel 2")

    def test_same_count_a_day_later_reads_whole(self):
        self.library(10, [2])
        clock = [1_900_000_000.0]
        self.lists.clock = lambda: clock[0]
        self.lists.check_removed()
        self.ta.videos["vid00000002"]["active"] = True
        self.ta.videos["vid00000004"]["active"] = False   # one back, one gone: the count is the same
        clock[0] += 25 * 3600
        self.lists.check_removed()
        self.assertEqual([v["youtube_id"] for v in self.lists.removed_page()["videos"]], ["vid00000004"])

    def test_the_coordinators_newer_mark_shows(self):
        self.library(5, [1])
        self.lists.check_removed()
        self.lists.progress_record = lambda youtube_id: {"position": 0.0, "finished": 1,
                                                          "updated_at": time.time() + 5}
        self.assertTrue(self.lists.removed_page()["videos"][0]["player"]["watched"])
        self.lists.progress_record = lambda youtube_id: {"position": 0.0, "finished": 1, "updated_at": 1.0}
        self.assertFalse(self.lists.removed_page()["videos"][0]["player"]["watched"])

    def test_the_notification(self):
        note = message_for({"type": "video_removed", "data": {"youtube_id": "vid00000001", "title": "Gone",
                                                              "channel": "Alpha"}}, "http://server.example.test:8000")
        self.assertEqual((note["title"], note["message"]), ("Removed from YouTube: Alpha", "Gone"))


class ChannelSizesTest(Fixture):
    def test_every_channel_with_its_downloads(self):
        self.library(10, [2])                                  # channels UC0 to UC2, 100 MB a video
        self.ta.add_channel("UCempty", "Nothing downloaded")
        self.ta.videos["vid00000000"]["media_size"] = 2_500_000_000
        self.lists.read_sizes()
        answer = self.lists.channel_sizes()
        self.assertEqual([c["channel_id"] for c in answer["channels"]], ["UC0", "UC1", "UC2", "UCempty"])
        first = answer["channels"][0]
        self.assertEqual((first["media_size"], first["videos"], first["duration"]), (2_800_000_000, 4, 2400.0))
        self.assertEqual(answer["channels"][-1]["media_size"], 0)
        self.assertEqual(answer["channels"][-1]["channel"]["channel_name"], "Nothing downloaded")
        self.assertEqual(answer["total"]["videos"], 10)
        self.assertIsNotNone(answer["indexed"])
        by_name = self.lists.channel_sizes("name", "asc")
        self.assertEqual(by_name["channels"][0]["name"], "Channel 0")
        with self.assertRaises(ValueError):
            self.lists.channel_sizes("colour")

    def test_by_subscribers(self):
        self.library(3, [])
        subs = {"UC0": 500, "UC1": 2_000_000, "UC2": 0}
        for channel in self.ta.channels:
            channel["channel_subs"] = subs[channel["channel_id"]]
        self.lists.read_sizes()
        answer = self.lists.channel_sizes("subscribers")
        self.assertEqual([(c["channel_id"], c["subscribers"]) for c in answer["channels"]],
                         [("UC1", 2_000_000), ("UC0", 500), ("UC2", 0)])
        self.assertEqual(self.lists.channel_sizes("subscribers", "asc")["channels"][0]["channel_id"], "UC2")

    def test_a_kept_count_while_tubearchivist_says_0(self):
        """0.18.0: TubeArchivist's API can't be given a count, so the list keeps the last real one."""
        from media_coordinator.subscribers import SubscriberWatch
        self.library(3, [])
        subs = {"UC0": 500, "UC1": 2_000_000, "UC2": 0}
        for channel in self.ta.channels:
            channel["channel_subs"] = subs[channel["channel_id"]]
        watch = SubscriberWatch(self.db, self.lists.ta, threading.Event(), clock=lambda: 1_900_000_000.0)
        watch.set_tries(0)
        watch.check()
        self.ta.channels[1]["channel_subs"] = 0             # UC1 drops to 0 at a reindex
        watch.check()
        self.lists.read_sizes()
        answer = self.lists.channel_sizes("subscribers")
        self.assertEqual([(c["channel_id"], c["subscribers"], c["subscribers_kept"]) for c in answer["channels"]],
                         [("UC1", 2_000_000, True), ("UC0", 500, False), ("UC2", 0, False)])
        self.assertTrue(answer["channels"][0]["subscribers_as_of"].startswith("2030-03-17"))
        self.assertNotIn("subscribers_as_of", answer["channels"][1])
        self.assertEqual(self.lists.channel_sizes("name", "asc")["channels"][0]["name"], "Channel 0")
        self.ta.channels[1]["channel_subs"] = 1_900_000     # a real count again: TubeArchivist's
        watch.check()
        self.lists.read_sizes()
        first = self.lists.channel_sizes("subscribers")["channels"][0]
        self.assertEqual((first["subscribers"], first["subscribers_kept"]), (1_900_000, False))

    def test_each_channels_newest_download(self):
        """0.19.0: newest_download on each channel, and sort=newest."""
        self.library(3, [])
        self.ta.add_channel("UCnone", "Nothing downloaded")
        for n, video in enumerate(self.ta.videos.values()):
            video["date_downloaded"] = 1_800_000_000 + n * 100   # vid00000002 (UC2) newest
        self.lists.read_sizes()
        answer = self.lists.channel_sizes("newest")
        self.assertEqual([(c["channel_id"], c["newest_download"]) for c in answer["channels"]],
                         [("UC2", 1_800_000_200), ("UC1", 1_800_000_100), ("UC0", 1_800_000_000), ("UCnone", None)])
        from media_coordinator.seen import Seen
        seen = Seen(self.db, self.events, self.lists.ta, threading.Event(), clock=lambda: 1_799_999_000.0)
        self.ta.add_video("vid99999999", channel_id="UC0", downloaded=1_800_000_900)
        seen.read(full=False)                                 # the minute's look keeps it fresh
        self.assertEqual(self.lists.channel_sizes("newest")["channels"][0]["channel_id"], "UC0")

    def test_every_video_of_a_channel(self):
        """0.22.0: a channel's video IDs, newest published first, from the whole read; new downloads
        added within the minute; a deletion reads again soon."""
        self.ta.add_video("old00000000", channel_id="UCx", published="2020-01-01")
        self.ta.add_video("new00000000", channel_id="UCx", published="2026-03-01T10:00:00+00:00")["vid_type"] = "shorts"
        self.ta.add_video("mid00000000", channel_id="UCx", published="2024-05-05")["vid_type"] = "videos"
        self.ta.add_video("other000000", channel_id="UCy", published="2025-01-01")
        self.assertEqual(self.lists.channel_video_ids("UCx"),
                         {"channel_id": "UCx", "youtube_ids": [], "total": 0, "indexed": None})
        self.lists.read_sizes()
        answer = self.lists.channel_video_ids("UCx")
        self.assertEqual(answer["youtube_ids"], ["new00000000", "mid00000000", "old00000000"])
        self.assertEqual(answer["total"], 3)
        self.assertIsNotNone(answer["indexed"])
        self.assertEqual(self.lists.channel_video_ids("UCx", "shorts")["youtube_ids"], ["new00000000"])
        with self.assertRaises(ValueError):
            self.lists.channel_video_ids("UCx", "films")
        from media_coordinator.seen import Seen
        seen = Seen(self.db, self.events, self.lists.ta, threading.Event(), clock=lambda: 1_600_000_000.0)
        seen.on_videos = self.lists.note_videos
        seen.read(full=True)
        self.ta.add_video("late0000000", channel_id="UCx", published="2026-06-01", downloaded=1_800_000_000)
        seen.read(full=False)
        self.assertEqual(self.lists.channel_video_ids("UCx")["youtube_ids"][0], "late0000000")
        # a deletion: the minute's look sees TubeArchivist's total fall and asks for a whole read soon
        asked = []
        seen.on_deleted = lambda: asked.append(True)
        seen.follow()                                          # the first look notes what's there
        del self.ta.videos["old00000000"]
        seen.follow()
        self.assertEqual(asked, [True])
        self.lists.read_sizes()
        self.assertNotIn("old00000000", self.lists.channel_video_ids("UCx")["youtube_ids"])

    def test_a_removed_scan_counts_them_too(self):
        self.library(45, list(range(40)))                      # more than the search holds: a whole read
        self.lists.check_removed()
        self.assertEqual(self.lists.channel_sizes()["total"]["videos"], 45)

    def test_a_download_reads_again_later(self):
        self.lists.downloaded({"type": "video_downloaded"})
        kind, due = self.lists.work.get_nowait()
        self.assertEqual(kind, "sizes")
        self.assertGreater(due, time.monotonic() + 500)


class WatchLaterTest(Fixture):
    def test_counts_and_changes(self):
        self.assertEqual(self.lists.read_watch_later()["playlist_id"], None)
        self.ta.add_playlist("PLother", "Music")
        self.ta.add_playlist(WL, "Watch Later")
        for n in range(4):
            self.ta.add_video(f"wl{n:09d}", playlists=(WL,), watched=n == 0)
        self.ta.add_video("elsewhere00", playlists=("PLother",))
        answer = self.lists.read_watch_later()
        self.assertEqual((answer["playlist_id"], answer["total"], answer["unwatched"]), (WL, 4, 3))
        changed = [e for e in self.events.after(0, 50) if e["type"] == "watch_later_changed"]
        self.assertEqual(changed[-1]["data"], {"playlist_id": WL, "name": "Watch Later", "total": 4, "unwatched": 3})
        before = len(self.events.after(0, 50))
        self.lists.read_watch_later()               # nothing changed: nothing told
        self.assertEqual(len(self.events.after(0, 50)), before)
        self.ta.videos["wl000000001"]["player"]["watched"] = True
        self.assertEqual(self.lists.read_watch_later()["unwatched"], 2)
        self.assertEqual(self.events.after(0, 50)[-1]["data"]["unwatched"], 2)

    def test_the_name_in_any_case(self):
        self.ta.add_playlist("PLx", "watch later ")
        self.assertEqual(self.lists.read_watch_later()["playlist_id"], "PLx")

    def test_a_write_nudges_a_read(self):
        self.ta.add_playlist(WL, "Watch Later")
        self.ta.add_video("wl000000000", playlists=(WL,))
        self.lists.next_stats = float("inf")
        self.lists.start()
        deadline = time.time() + 10
        while self.db.get_meta("watch_later_read") is None and time.time() < deadline:
            time.sleep(0.05)
        first = self.db.get_meta("watch_later_read")
        self.ta.videos["wl000000000"]["player"]["watched"] = True
        self.lists.nudge_watch_later(0.1)
        while self.lists.watch_later()["unwatched"] != 0 and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.lists.watch_later()["unwatched"], 0)
        self.assertNotEqual(self.db.get_meta("watch_later_read"), first)


class FeaturedTest(Fixture):
    def test_random_channels_with_their_newest(self):
        self.library(12, [])
        self.ta.add_channel("UCempty", "Nothing downloaded")
        answer = self.lists.featured(count=3, videos=2, seed="2026-12-15")
        self.assertEqual(len(answer["channels"]), 3)
        self.assertNotIn("UCempty", [c["channel"]["channel_id"] for c in answer["channels"]])
        for entry in answer["channels"]:
            self.assertEqual(len(entry["videos"]), 2)
            published = [v["published"] for v in entry["videos"]]
            self.assertEqual(published, sorted(published, reverse=True))
            self.assertTrue(all(v["channel"]["channel_id"] == entry["channel"]["channel_id"] for v in entry["videos"]))
        # the same seed picks the same, in the same order
        again = self.lists.featured(count=3, videos=2, seed="2026-12-15")
        self.assertEqual([c["channel"]["channel_id"] for c in again["channels"]],
                         [c["channel"]["channel_id"] for c in answer["channels"]])


class ApiTest(Fixture):
    password = "correct horse"

    def setUp(self):
        super().setUp()
        self.yt = FakeYouTube().start()
        self.ta.add_channel(CH_A, "Alpha")
        self.yt.set_feed(CH_A, "all", [])
        self.cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, ta_token=None)
        self.auth = Auth(self.cfg, self.db)
        self.watcher = Watcher(self.cfg, self.db, ta=TubeArchivist(self.cfg.ta_url, self.auth.token))
        self.watcher.last_loop = time.time() + 10 ** 9
        self.devices = Devices(self.db)
        self.lists.ta = self.watcher.ta
        services = web.Services(Connections(self.db), lists=self.lists)
        self.server = web.make_server(self.cfg, self.db, self.watcher, self.auth, self.devices, services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.browser = Browser(self.port)
        _, self.token = self.devices.create("Pixel", "app")

    def tearDown(self):
        self.watcher.stop()
        self.server.shutdown()
        self.server.server_close()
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

    def test_without_a_token_no_lists(self):
        _, ping = self.call("GET", "/api/ping")
        self.assertNotIn("removed_list", ping["features"])
        self.assertEqual(self.call("GET", "/api/removed")[0], 404)

    def test_the_lists(self):
        self.browser.post("/setup", {"password": self.password, "password2": self.password, "token": "secret-token"})
        _, ping = self.call("GET", "/api/ping")
        self.assertEqual(ping["contract"], "0.18")
        for name in ("removed_list", "watch_later", "featured_channels", "channel_sizes"):
            self.assertIn(name, ping["features"])
        self.library(6, [4])
        self.lists.check_removed()
        status, removed = self.call("GET", "/api/removed?page=1&size=10")
        self.assertEqual((status, removed["total"], removed["videos"][0]["youtube_id"]), (200, 1, "vid00000004"))
        self.assertEqual(self.call("GET", "/api/removed?page=x")[0], 400)
        self.ta.add_playlist(WL, "Watch Later")
        self.ta.add_video("wl000000000", playlists=(WL,))
        status, later = self.call("GET", "/api/watch-later")   # never read: read now
        self.assertEqual((status, later["playlist_id"], later["unwatched"]), (200, WL, 1))
        self.ta.add_video("wl000000001", playlists=(WL,))
        status, later = self.call("POST", "/api/watch-later/changed")
        self.assertEqual((status, later["total"]), (200, 2))
        self.lists.read_sizes()
        status, sizes = self.call("GET", "/api/channels/sizes?sort=videos")
        self.assertEqual((status, sizes["total"]["videos"]), (200, len(self.ta.videos)))
        self.assertEqual(self.call("GET", "/api/channels/sizes?order=up")[0], 400)
        status, ids = self.call("GET", f"/api/channels/{sizes['channels'][0]['channel_id']}/videos")
        self.assertEqual((status, ids["total"], len(ids["youtube_ids"])), (200, sizes["channels"][0]["videos"],
                                                                          sizes["channels"][0]["videos"]))
        self.assertIsNotNone(ids["indexed"])
        self.assertEqual(self.call("GET", "/api/channels/UC0/videos?type=films")[0], 400)
        self.assertEqual(self.call("GET", "/api/channels/UCnobody/videos")[1]["youtube_ids"], [])
        status, featured = self.call("GET", "/api/channels/featured?count=2&videos=1&seed=a")
        self.assertEqual((status, len(featured["channels"]), featured["seed"]), (200, 2, "a"))
        # the Settings page shows both
        status, _, page = self.browser.get("/settings")
        self.assertIn("Removed from YouTube:</b> 1 video", page)
        self.assertIn("2 videos, 2 not watched", page)
        # TubeArchivist gone: a 502 with the reason
        self.ta.stop()
        self.lists.channel_list = None
        status, answer = self.call("GET", "/api/channels/featured")
        self.assertEqual((status, answer["code"]), (502, "ta_error"))


if __name__ == "__main__":
    unittest.main()
