"""Phase 3: progress and watched."""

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
from media_coordinator.events import Events, iso  # noqa: E402
from media_coordinator.jellyfin import Jellyfin  # noqa: E402
from media_coordinator.links import LinkIndex, Linker  # noqa: E402
from media_coordinator.progress import DEVICE, TA_PLUGIN, Progress, ProgressStore, is_watched, parse_time, ta_hold  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from tests.fakes import FakeArchiver, FakeJellyfin, FakeTA, FakeYouTube  # noqa: E402
from tests.test_watcher import CH_A, Browser, make_config  # noqa: E402

Y1, Y2 = "JRWI136ytAA", "TAonly0001a"
PIXEL = {"id": 1, "name": "Pixel"}


class RulesTest(unittest.TestCase):
    def test_the_archive_rule(self):
        self.assertTrue(is_watched(10800 - 120, 10800, 120))      # 2 minutes left of 3 hours
        self.assertFalse(is_watched(10800 - 121, 10800, 120))
        self.assertTrue(is_watched(600 - 30, 600, 120))           # 5% of ten minutes is 30 s
        self.assertFalse(is_watched(600 - 31, 600, 120))
        self.assertTrue(is_watched(599.5, 600, 0))                # 0: within a second of the end
        self.assertFalse(is_watched(598, 600, 0))
        self.assertIsNone(is_watched(10, None, 120))

    def test_held_short_of_tubearchivists_rule(self):
        self.assertEqual(ta_hold(10800 - 150, 10800), 10800 - 181)  # 3 minutes before the end, less a second
        self.assertEqual(ta_hold(100, 10800), 100)
        self.assertEqual(ta_hold(590, 600), 539)                     # 90%
        self.assertEqual(ta_hold(40, 50), 24)                        # half
        self.assertEqual(ta_hold(40, None), 40)

    def test_times(self):
        self.assertEqual(parse_time("2026-12-02T16:00:00+00:00"), 1796227200.0)
        self.assertEqual(parse_time("2026-12-02T16:00:00.1234567Z"), 1796227200.123456)
        self.assertIsNone(parse_time("2026-12-02T16:00:00"))


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.events = Events(self.db)
        self.connections = Connections(self.db)
        self.stopping = threading.Event()
        self.ta = FakeTA().start()
        self.jf = FakeJellyfin().start()
        self.archiver = FakeArchiver(features=["event_ids", "progress_since"]).start()
        self.ta.videos[Y1] = {"youtube_id": Y1, "title": "Through the Fire", "duration": 10800}
        self.ta.videos[Y2] = {"youtube_id": Y2, "title": "A video", "duration": 600}
        self.jf.add_item("jf-ta1", "TA copy of Y1", ProviderIds={"TubeArchivist": Y1}, RunTimeTicks=10800 * 10**7)
        self.jf.add_item("jf-ta2", "TA copy of Y2", ProviderIds={"TubeArchivist": Y2}, RunTimeTicks=600 * 10**7)
        self.jf.add_item("jf-arch", "Through the Fire", ProviderIds={"jrwi": "300"}, RunTimeTicks=10812 * 10**7)
        self.jf.add_item("jf-film", "Heat", kind="Movie", Path="/movies/Heat.mkv", RunTimeTicks=6000 * 10**7)
        self.archiver.add_post(300, 300, "video", archived=True)
        self.archiver.add_post(298, 300, "audio")
        self.archiver.add_post(301, 300, "youtube", youtube_id=Y1)
        answer = Jellyfin(self.jf.url, None, "dev").sign_in("coord", "pw")
        self.connections.set_jellyfin(self.jf.url, answer["token"], answer["user_id"], answer["user_name"])
        self.connections.set_archiver(self.archiver.url, "arch-token")
        self.index = LinkIndex(self.db)
        linker = Linker(self.index, self.connections, self.stopping)
        linker.settings_changed()
        linker.read_jellyfin()
        linker.read_archiver()
        self.hub = Progress(ProgressStore(self.db, self.events), self.index, self.connections,
                            TubeArchivist(self.ta.url, "secret-token"), self.stopping)
        self.hub.archiver_features = lambda: ["event_ids", "progress_since"]

    def tearDown(self):
        self.stopping.set()
        for fake in (self.ta, self.jf, self.archiver):
            fake.stop()
        self.db.close()
        self.tmp.cleanup()

    def writes(self):
        return [(r["target"], r["key"], r["what"], r["mode"], r["result"]) for r in reversed(self.hub.store.writes(100))]

    def save(self, **body):
        key = "youtube" if "youtube_id" in body else "jellyfin"
        return self.hub.app_save(key, body.pop("youtube_id", None) or body.pop("jellyfin_id"), body, PIXEL)


class AppSaveTest(Fixture):
    def test_log_only_by_default(self):
        self.assertEqual(self.hub.mode(), "log")
        record = self.save(youtube_id=Y2, position=120.0, duration=600.0, player="p1")
        self.assertEqual((record["device"], record["player"], record["finished"]), ("Pixel", "p1", False))
        self.hub.drain()
        self.assertEqual(self.writes(), [
            ("save", Y2, "Pixel (player p1): place 2:00", "log", None),
            ("tubearchivist", Y2, "place 2:00, not watched", "log", None),
            ("jellyfin", "jf-ta2", "place 2:00, not watched", "log", None)])
        self.assertEqual((self.ta.progress_posts, self.ta.watched_posts, self.jf.user_data), ([], [], {}))
        # the save went on the stream, not into the kept events
        self.assertEqual(self.events.flashes_after(0)[-1][1], "progress")
        self.assertEqual(self.events.last_id(), 0)

    def test_writes_when_on(self):
        self.hub.set_mode("on")
        self.save(youtube_id=Y2, position=120.0, duration=600.0)
        self.hub.drain()
        # not knowing TubeArchivist's mark, it's taken off first, then the place
        self.assertEqual(self.ta.watched_posts, [(Y2, False)])
        self.assertEqual(self.ta.progress_posts, [(Y2, 120.0)])
        self.assertEqual(self.jf.user_data["jf-ta2"]["PlaybackPositionTicks"], 120 * 10**7)
        self.assertFalse(self.jf.user_data["jf-ta2"]["Played"])
        # near the end, but not yet by the archive's rule (5% of ten minutes): held short of TubeArchivist's 90%
        self.save(youtube_id=Y2, position=560.0)
        self.hub.drain()
        self.assertEqual(self.ta.progress_posts[-1], (Y2, 539.0))
        self.assertFalse(self.ta.videos[Y2]["player"]["watched"])
        # the archive's rule: watched
        record = self.save(youtube_id=Y2, position=575.0)
        self.assertTrue(record["finished"])
        self.hub.drain()
        self.assertEqual(self.ta.watched_posts[-1], (Y2, True))
        self.assertTrue(self.jf.user_data["jf-ta2"]["Played"])
        # watched again from the start: the mark comes off
        self.save(youtube_id=Y2, position=30.0)
        self.hub.drain()
        self.assertEqual(self.ta.watched_posts[-1], (Y2, False))
        self.assertEqual(self.ta.progress_posts[-1], (Y2, 30.0))
        self.assertTrue(all(r[4] == "ok" for r in self.writes() if r[0] != "save"))

    def test_small_moves_wait(self):
        self.hub.set_mode("on")
        self.save(youtube_id=Y2, position=100.0, duration=600.0)
        self.hub.drain()
        self.save(youtube_id=Y2, position=105.0)
        self.hub.drain()
        self.assertEqual(len(self.ta.progress_posts), 1)
        self.save(youtube_id=Y2, position=115.0)
        self.hub.drain()
        self.assertEqual(len(self.ta.progress_posts), 2)

    def test_newer_wins_and_checks(self):
        self.save(youtube_id=Y2, position=200.0, duration=600.0, updated_at="2026-12-02T16:00:00+00:00")
        record = self.save(youtube_id=Y2, position=50.0, updated_at="2026-12-02T15:00:00+00:00")
        self.assertEqual(record["position"], 200.0)
        for bad in ({"position": -1}, {"position": "x"}, {"position": 1, "finished": "yes"},
                    {"position": 1, "updated_at": "2026-12-02T16:00:00"}, {"position": 1, "duration": 0}):
            with self.assertRaises(ValueError):
                self.save(youtube_id=Y2, **bad)
        with self.assertRaises(ValueError):
            self.save(youtube_id="short", position=1)

    def test_a_jellyfin_copy_is_its_video(self):
        record = self.save(jellyfin_id="jf-ta2", position=60.0, duration=600.0)
        self.assertEqual(record["youtube_id"], Y2)
        film = self.save(jellyfin_id="jf-film", position=60.0)
        self.assertEqual(film["jellyfin_id"], "jf-film")
        self.hub.drain()
        self.assertEqual([(w[0], w[1]) for w in self.writes()],   # Jellyfin's own film: kept only
                         [("save", Y2), ("save", "jf-film"), ("tubearchivist", Y2), ("jellyfin", "jf-ta2")])

    def test_continue_watching(self):
        self.save(youtube_id=Y1, position=600.0, duration=10800.0, updated_at="2026-12-02T15:00:00+00:00")
        self.save(youtube_id=Y2, position=120.0, duration=600.0, updated_at="2026-12-02T16:00:00+00:00")
        self.save(youtube_id="Watched0001", position=599.0, duration=600.0)
        self.save(youtube_id="Plain000001", position=300.0, duration=900.0, updated_at="2026-12-02T14:00:00+00:00")
        self.assertIsNotNone(self.db.one("SELECT 1 FROM jrwi_posts WHERE youtube_id=?", (Y1,)))
        # Y1 is a JRWI episode's YouTube upload (post 301): the archive's, so left out (0.13.1)
        self.assertEqual([r["youtube_id"] for r in self.hub.store.continue_watching(10)], [Y2, "Plain000001"])
        self.assertEqual([r["youtube_id"] for r in self.hub.store.continue_watching(1)], [Y2])


class OffTheListTest(Fixture):
    """0.32.0: taking a video off Continue watching, the user by way of the Tubedroid chat, 2026-12-28."""

    A, B = "Plain000001", "Plain000002"

    def setUp(self):
        super().setUp()
        self.now = [1_800_000_000.0]
        self.hub.clock = self.hub.store.clock = lambda: self.now[0]
        self.play(self.A, 300.0)
        self.now[0] += 60
        self.play(self.B, 200.0)
        self.now[0] += 60

    def play(self, key, position, **more):
        return self.save(youtube_id=key, position=position, duration=900.0, player="p1", **more)

    def shown(self):
        return [r["youtube_id"] for r in self.hub.store.continue_watching(10)]

    def off(self, *ids, back=False):
        return self.hub.store.set_off_list(list(ids), not back, "Pixel")

    def test_only_the_list_changes(self):
        before = self.hub.store.get("youtube", self.B)
        seen = self.events.flashes_after(0)
        self.assertEqual(self.off(self.B, self.B, "Unknown0001"), [self.B])
        self.assertEqual(self.off(self.B), [])
        self.assertEqual(self.shown(), [self.A])
        self.assertEqual(self.hub.store.get("youtube", self.B), before)
        self.assertEqual(self.events.flashes_after(0), seen)
        self.now[0] += 60
        self.assertEqual(self.off(self.B, self.A, back=True), [self.B])
        self.assertEqual(self.shown(), [self.B, self.A])       # in its old spot
        self.assertEqual([(e["type"], e["data"]) for e in self.events.after(0, 9)], [
            ("continue_changed", {"youtube_ids": [self.B], "removed": True, "device": "Pixel"}),
            ("continue_changed", {"youtube_ids": [self.B], "removed": False, "device": "Pixel"})])

    def test_played_again_its_back(self):
        self.off(self.A)
        self.now[0] += 60
        self.play(self.A, 310.0)
        self.assertEqual(self.shown(), [self.A, self.B])

    def test_a_mark_by_hand_leaves_it_off(self):
        self.off(self.A)
        self.now[0] += 60
        self.save(youtube_id=self.A, position=300.0, finished=True)
        self.save(youtube_id=self.A, position=300.0, finished=False)
        self.assertEqual(self.shown(), [self.B])

    def test_a_save_from_before_the_removal_leaves_it_off(self):
        self.off(self.A)
        made = self.now[0] - 30
        self.now[0] += 600
        record = self.play(self.A, 350.0, updated_at=iso(made))
        self.assertEqual(record["position"], 350.0)            # the place is taken
        self.assertEqual(self.shown(), [self.B])
        self.play(self.A, 360.0, updated_at=iso(self.now[0] - 60))
        self.assertEqual(self.shown(), [self.A, self.B])

    def test_played_in_jellyfins_own_client(self):
        self.save(youtube_id=Y2, position=100.0, duration=600.0, player="p1")
        self.off(Y2)
        self.now[0] += 7200
        for ticks in (100, 200):
            self.hub.jellyfin_told([{"ItemId": "jf-ta2", "PlaybackPositionTicks": ticks * 10**7, "Played": False}])
        self.assertEqual(self.shown()[0], Y2)


class StartAgainTest(Fixture):
    def test_tubearchivist_drops_a_place_that_goes_back_to_the_start(self):
        """It keeps no place up to 5 seconds, and held on to the one before (0.32.0)."""
        self.hub.set_mode("on")
        self.save(youtube_id=Y2, position=120.0, duration=600.0, player="p1")
        self.hub.drain()
        self.assertEqual(self.ta.videos[Y2]["player"]["position"], 120.0)
        self.save(youtube_id=Y2, position=0.0, finished=False)
        self.hub.drain()
        self.assertEqual(self.ta.progress_cleared, [Y2])
        self.assertNotIn("position", self.ta.videos[Y2]["player"])
        self.assertEqual(self.ta.progress_posts, [(Y2, 120.0)])
        self.assertEqual(self.jf.user_data["jf-ta2"]["PlaybackPositionTicks"], 0)
        # not knowing what it holds, the mark is taken off, which drops the place as well
        self.hub.last_written.clear()
        self.save(youtube_id=Y2, position=1.0, finished=False)
        self.hub.drain()
        self.assertEqual((self.ta.watched_posts[-1], self.ta.progress_cleared), ((Y2, False), [Y2]))


class JrwiTest(Fixture):
    def item(self, stamp, device="Pixel", handed_over=False):
        versions = [{"post_id": 300, "version": "video", "position": 1000.0, "duration": 10812.0,
                     "handed_over": handed_over},
                    {"post_id": 298, "version": "audio", "position": 983.0, "duration": 10795.0, "handed_over": False}]
        if not handed_over:
            versions.append({"post_id": 301, "version": "youtube", "position": 995.0, "duration": 10800.0,
                             "handed_over": False})
        return {"item_id": 300, "post_id": 300, "position": 1000.0, "duration": 10812.0, "finished": False,
                "updated_at": stamp, "device": device, "player": "x", "versions": versions}

    def test_each_version_where_it_plays(self):
        self.hub.set_mode("on")
        self.db.set_meta("archiver_progress_since", "2026-12-02T16:00:00+00:00")
        self.archiver.progress_items = [self.item("2026-12-02T16:01:00+00:00"),
                                        {**self.item("2026-12-02T16:02:00+00:00", device=DEVICE), "item_id": 999}]
        self.hub.read_archiver(self.hub.archiver_features())
        self.hub.drain()
        # the archived video's place to its Jellyfin item; the YouTube post's to TubeArchivist and its copy
        self.assertEqual(self.jf.user_data["jf-arch"]["PlaybackPositionTicks"], 1000 * 10**7)
        self.assertEqual(self.ta.progress_posts, [(Y1, 995.0)])
        self.assertEqual(self.jf.user_data["jf-ta1"]["PlaybackPositionTicks"], 995 * 10**7)
        self.assertEqual(self.db.get_meta("archiver_progress_since"), "2026-12-02T16:02:00+00:00")
        # asked again from next_since: the same save isn't written twice
        self.hub.read_archiver(self.hub.archiver_features())
        self.hub.drain()
        self.assertEqual(len(self.ta.progress_posts), 1)

    def test_marked_watched_in_an_app(self):
        self.hub.set_mode("on")
        self.db.set_meta("archiver_progress_since", "2026-12-02T16:00:00+00:00")
        self.archiver.progress_items = [{**self.item("2026-12-02T16:01:00+00:00"), "finished": True}]
        self.hub.read_archiver(self.hub.archiver_features())
        self.hub.drain()
        self.assertIn((Y1, True), self.ta.watched_posts)
        self.assertTrue(self.jf.user_data["jf-ta1"]["Played"])
        self.assertTrue(self.jf.user_data["jf-arch"]["Played"])

    def test_marked_watched_never_played(self):
        """An episode marked watched without being played: the archive has no place in any timeline."""
        self.hub.set_mode("on")
        self.db.set_meta("archiver_progress_since", "2026-12-02T16:00:00+00:00")
        item = self.item("2026-12-02T16:01:00+00:00")
        item.update(finished=True, position=None)
        for version in item["versions"]:
            version["position"] = None
        self.archiver.progress_items = [item]
        self.hub.read_archiver(self.hub.archiver_features())
        self.hub.drain()
        self.assertIn((Y1, True), self.ta.watched_posts)
        self.assertTrue(self.jf.user_data["jf-ta1"]["Played"])
        self.assertTrue(self.jf.user_data["jf-arch"]["Played"])

    def test_a_save_sent_later_with_an_older_time(self):
        """A save kept on the phone and sent later carries the time it was made, which can be older than
        the newest save the coordinator has read; `since` alone would never give it."""
        self.hub.set_mode("on")
        self.db.set_meta("archiver_progress_since", "2026-12-02T16:00:00+00:00")
        other = {**self.item("2026-12-02T16:05:00+00:00"), "item_id": 777}
        other["versions"] = []
        self.archiver.progress_items = [other]
        self.hub.read_archiver(self.hub.archiver_features())
        self.assertEqual(self.db.get_meta("archiver_progress_since"), "2026-12-02T16:05:00+00:00")
        late = {**self.item("2026-12-02T16:02:00+00:00"), "finished": True}
        self.archiver.progress_items = [late, other]
        self.hub.read_archiver(self.hub.archiver_features())
        self.hub.drain()
        self.assertIn((Y1, True), self.ta.watched_posts)
        # and not again, nor an older save of the same item after a newer one
        self.archiver.progress_items = [{**self.item("2026-12-02T16:01:00+00:00")}, late, other]
        self.hub.read_archiver(self.hub.archiver_features())
        self.hub.drain()
        self.assertEqual(self.ta.watched_posts.count((Y1, True)), 1)
        self.assertEqual(self.ta.progress_posts, [])

    def test_a_youtube_post_the_link_table_hasnt_read(self):
        self.hub.set_mode("on")
        self.archiver.add_post(302, 300, "youtube", youtube_id=Y2)
        self.db.set_meta("archiver_progress_since", "2026-12-02T16:00:00+00:00")
        item = {**self.item("2026-12-02T16:01:00+00:00"), "finished": True}
        item["versions"] = [v for v in item["versions"] if v["version"] != "youtube"] + [
            {"post_id": 302, "version": "youtube", "position": 995.0, "duration": 10800.0, "handed_over": False}]
        self.archiver.progress_items = [item]
        self.hub.read_archiver(self.hub.archiver_features())
        self.hub.drain()
        self.assertIn((Y2, True), self.ta.watched_posts)
        self.assertEqual(self.db.one("SELECT youtube_id FROM jrwi_posts WHERE post_id=302")["youtube_id"], Y2)

    def test_handed_over(self):
        self.hub.set_mode("on")
        self.archiver.add_post(300, 300, "video", handed_over={"youtube_id": Y1, "post_id": 300})
        Linker(self.index, self.connections, self.stopping).read_item(300)
        self.db.set_meta("archiver_progress_since", "2026-12-02T16:00:00+00:00")
        self.archiver.progress_items = [self.item("2026-12-02T16:01:00+00:00", handed_over=True)]
        self.hub.read_archiver(self.hub.archiver_features())
        self.hub.drain()
        self.assertNotIn("jf-arch", self.jf.user_data)
        self.assertEqual(self.ta.progress_posts, [(Y1, 1000.0)])

    def test_first_read_skips_history(self):
        self.archiver.progress_items = [self.item("2026-12-02T16:01:00+00:00")]
        self.hub.read_archiver(self.hub.archiver_features())
        self.hub.drain()
        self.assertEqual(self.writes(), [])
        self.assertIsNotNone(self.db.get_meta("archiver_progress_since"))

    def test_archive_saves_are_listed(self):
        self.db.set_meta("archiver_progress_since", "2026-12-02T16:00:00+00:00")
        self.archiver.progress_items = [self.item("2026-12-02T16:01:00+00:00")]
        self.hub.read_archiver(self.hub.archiver_features())
        self.hub.drain()
        self.assertEqual(self.writes()[0][:3], ("save", "archive 300", "Pixel, in the archive (player x): place 16:40"))


class JellyfinClientsTest(Fixture):
    def told(self, item_id, seconds, played=False, when="2026-12-02T16:30:00.0000000Z"):
        self.hub.jellyfin_told([{"ItemId": item_id, "PlaybackPositionTicks": int(seconds * 10**7), "Played": played,
                                 "LastPlayedDate": when}])
        self.hub.drain()

    def test_a_tubearchivist_copy_played_in_jellyfin(self):
        self.hub.set_mode("on")
        self.told("jf-ta2", 0)                     # a play starting: first heard of, not news
        self.assertIsNone(self.hub.store.get("youtube", Y2))
        self.told("jf-ta2", 300)                   # stopped at 5 minutes
        record = self.hub.store.get("youtube", Y2)
        self.assertEqual((record["position"], record["device"], record["source"]), (300.0, "Jellyfin", "jellyfin"))
        self.assertEqual(self.ta.progress_posts, [(Y2, 300.0)])
        self.assertNotIn("jf-ta2", self.jf.user_data)   # not written back to where it came from
        self.told("jf-ta2", 0, played=True)        # played to the end
        self.assertTrue(self.hub.store.get("youtube", Y2)["finished"])
        self.assertEqual(self.ta.watched_posts[-1], (Y2, True))

    def test_the_coordinators_own_writes_come_back(self):
        self.hub.set_mode("on")
        self.told("jf-ta2", 50)
        self.save(youtube_id=Y2, position=200.0, duration=600.0)
        self.hub.drain()
        self.assertEqual(self.jf.user_data["jf-ta2"]["PlaybackPositionTicks"], 200 * 10**7)
        posts = len(self.ta.progress_posts)
        self.told("jf-ta2", 200)                   # Jellyfin telling of the coordinator's write
        self.assertEqual(len(self.ta.progress_posts), posts)
        self.assertEqual(self.hub.store.get("youtube", Y2)["device"], "Pixel")

    def test_an_archived_episode_played_in_jellyfin(self):
        self.hub.set_mode("on")
        self.told("jf-arch", 100)
        self.told("jf-arch", 2000, when="2026-12-02T16:40:00.0000000Z")
        self.assertEqual(self.archiver.saves, [(300, {"position": 2000.0, "updated_at": "2026-12-02T16:40:00+00:00",
                                                      "device": DEVICE})])
        self.told("jf-arch", 0, played=True)       # Jellyfin's 90% mark isn't the archive's
        self.assertEqual(len(self.archiver.saves), 1)
        self.told("jf-arch", 0, played=False)      # marked unplayed
        self.assertFalse(self.archiver.saves[-1][1]["finished"])

    def test_jellyfins_own_items_are_kept(self):
        self.told("jf-film", 10)
        self.told("jf-film", 3000)
        self.assertEqual(self.hub.store.get("jellyfin", "jf-film")["position"], 3000.0)
        self.assertEqual(self.writes(), [("save", "jf-film", "Jellyfin: place 50:00", "log", None)])


class AppSessionTest(Fixture):
    """Tubedroid plays TubeArchivist videos and archived episodes through Jellyfin and reports the
    play session to Jellyfin, which tells the coordinator when it stops (the Tubedroid chat's note
    of 2026-12-04)."""

    def now(self, plus=0.0):
        from media_coordinator.events import iso
        return iso(self.hub.store.clock() + plus)

    def told(self, item_id, seconds, played=False, plus=0.0):
        self.hub.user_data([{"ItemId": item_id, "PlaybackPositionTicks": int(seconds * 10**7), "Played": played,
                             "LastPlayedDate": self.now(plus)}])
        self.hub.drain()

    def test_jellyfins_90_percent_isnt_taken_from_an_app_session(self):
        self.hub.set_mode("on")
        self.told("jf-ta2", 0)                                   # the session starts (first word: noted)
        self.save(youtube_id=Y2, position=560.0, duration=600.0, player="p1")   # 40 s left: not watched
        self.hub.drain()
        watched_before = list(self.ta.watched_posts)
        self.told("jf-ta2", 0, played=True)                      # stopped past Jellyfin's 90%
        record = self.hub.store.get("youtube", Y2)
        self.assertEqual((record["device"], record["finished"]), ("Pixel", False))
        self.assertEqual(self.ta.watched_posts, watched_before)   # not marked watched in TubeArchivist
        # Jellyfin put back to the app's place, after its own write
        self.assertEqual((self.jf.user_data["jf-ta2"]["Played"], self.jf.user_data["jf-ta2"]["PlaybackPositionTicks"]),
                         (False, 560 * 10**7))
        noted = [w[2] for w in self.writes() if w[0] == "save" and "play session" in w[2]]
        self.assertEqual(noted, ["Jellyfin, from Pixel's play session: played (not what the app saved)"])

    def test_an_app_session_that_agrees_needs_nothing(self):
        self.hub.set_mode("on")
        self.told("jf-ta2", 0)
        self.save(youtube_id=Y2, position=300.0, duration=600.0)
        self.hub.drain()
        writes = len(self.jf.user_data)
        self.jf.user_data.clear()
        self.told("jf-ta2", 305)
        self.assertEqual(self.jf.user_data, {})
        self.assertEqual(writes, 1)

    def test_an_archived_episode_played_by_an_app_through_jellyfin(self):
        self.hub.set_mode("on")
        self.archiver.progress_by_post[300] = {"post_id": 300, "position": 2000.0, "duration": 10812.0,
                                               "finished": False, "updated_at": self.now(), "device": "Pixel"}
        self.told("jf-arch", 100)
        self.told("jf-arch", 0, played=True, plus=5)
        self.assertEqual(self.archiver.saves, [])                # the app saved it to the archive itself
        self.assertEqual((self.jf.user_data["jf-arch"]["Played"], self.jf.user_data["jf-arch"]["PlaybackPositionTicks"]),
                         (False, 2000 * 10**7))

    def test_jellyfins_own_clients_are_still_copied(self):
        self.hub.set_mode("on")
        self.archiver.progress_by_post[300] = {"post_id": 300, "position": 50.0, "finished": False,
                                               "updated_at": self.now(-3600), "device": "Pixel"}
        self.told("jf-arch", 100)
        self.told("jf-arch", 2000)
        self.assertEqual([body["position"] for _, body in self.archiver.saves], [2000.0])

    def test_held_a_moment(self):
        self.hub.user_data([{"ItemId": "jf-ta2", "PlaybackPositionTicks": 0, "Played": False}])
        self.hub.release_held()
        self.assertEqual(len(self.hub.held), 1)                  # not yet: an app's last save may be coming
        self.hub.release_held(everything=True)
        self.assertEqual(len(self.hub.held), 0)


class JrwiYoutubeThroughJellyfinTest(AppSessionTest):
    """A JRWI episode's YouTube upload (post 301, Y1) played by an app through TubeArchivist's copy
    in Jellyfin (jf-ta1): the app saves to the archive, not to the coordinator, so up to 0.10.0
    Jellyfin's word of that session was taken as a play in Jellyfin's own clients and its mark,
    by Jellyfin's own rule, was written to TubeArchivist, undoing the archive's watched mark."""

    def test_jellyfins_mark_doesnt_undo_the_archives(self):
        self.hub.set_mode("on")
        self.told("jf-ta1", 100)                                   # the session starts
        self.archiver.progress_by_post[301] = {"post_id": 301, "position": 10700.0, "duration": 10800.0,
                                               "finished": True, "updated_at": self.now(), "device": "Pixel"}
        self.db.set_meta("archiver_progress_since", self.now(-60))
        self.archiver.progress_items = [{**JrwiTest.item(self, self.now()), "finished": True}]
        self.hub.read_archiver(self.hub.archiver_features())
        self.hub.drain()
        self.assertEqual(self.ta.watched_posts[-1], (Y1, True))
        # Jellyfin's stop where the app's player left it, short of Jellyfin's own mark
        self.told("jf-ta1", 9000, plus=5)
        self.assertEqual(self.ta.watched_posts[-1], (Y1, True))    # not taken off again
        self.assertEqual(self.archiver.saves, [])
        self.assertIsNone(self.hub.store.get("youtube", Y1))        # nothing kept from Jellyfin
        noted = [w[2] for w in self.writes() if w[0] == "save" and "play session" in w[2]]
        self.assertTrue(noted and noted[-1].startswith("Jellyfin, from Pixel's play session"))

    def test_jellyfins_own_clients_go_to_the_archive(self):
        self.hub.set_mode("on")
        self.archiver.progress_by_post[301] = {"post_id": 301, "position": 50.0, "finished": False,
                                               "updated_at": self.now(-7200), "device": "Pixel"}
        self.told("jf-ta1", 100)
        self.told("jf-ta1", 2000)
        self.assertEqual([(post, body["position"]) for post, body in self.archiver.saves], [(301, 2000.0)])
        self.assertNotIn("finished", self.archiver.saves[0][1])
        self.assertEqual(self.ta.progress_posts[-1][0], Y1)        # TubeArchivist gets the place too
        self.assertNotIn((Y1, True), self.ta.watched_posts)

class HistoryTest(AppSessionTest):
    """0.15.0: what was watched each day, in the order first played."""

    def setUp(self):
        super().setUp()
        now = time.localtime()                  # at noon, so that no test is run over midnight
        noon = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 12, 0, 0, 0, 0, -1))
        started = time.monotonic()
        self.hub.clock = self.hub.store.clock = lambda: noon + time.monotonic() - started

    def test_the_days_plays_in_order(self):
        import time as _time
        day = _time.strftime("%Y-%m-%d", _time.localtime(self.hub.clock()))
        self.save(youtube_id="Plain000001", position=30.0, duration=900.0)
        self.save(youtube_id=Y2, position=50.0, duration=900.0)
        self.save(youtube_id="Plain000001", position=60.0, duration=900.0)          # again: listed once
        self.save(youtube_id="Plain000002", position=60.0, duration=900.0, finished=True, player="p1")   # a play to its end
        self.hub.app_save("youtube", "Plain000002", {"position": 60.0, "finished": False}, {"name": "Desktop"})
        self.save(youtube_id=Y1, position=10.0, duration=900.0)                     # a JRWI episode's upload
        items = self.hub.store.history(day)
        self.assertEqual([(i["kind"], i.get("youtube_id") or i.get("jrwi_item")) for i in items],
                         [("youtube", "Plain000001"), ("youtube", Y2), ("youtube", "Plain000002"), ("jrwi", 300)])
        self.assertEqual(items[0]["device"], "Pixel")
        self.assertEqual(self.hub.store.history("1999-01-01"), [])

    def test_a_watched_button_isnt_a_play(self):
        import time as _time
        day = _time.strftime("%Y-%m-%d", _time.localtime(self.hub.clock()))
        self.save(youtube_id="Plain000003", position=0.0, duration=900.0, updated_at="2026-01-01T10:00:00+00:00")
        self.hub.app_save("youtube", "Plain000003", {"position": 0.0, "finished": True}, {"name": "Pixel"})
        self.assertEqual([i["youtube_id"] for i in self.hub.store.history(day)], [])

    def today(self) -> list[str]:
        day = time.strftime("%Y-%m-%d", time.localtime(self.hub.clock()))
        return [i.get("youtube_id") or i.get("jellyfin_id") or i.get("jrwi_item") for i in self.hub.store.history(day)]

    def test_marks_by_hand_arent_plays(self):
        """0.32.0, the Tubedroid chat's request of 2026-12-28."""
        self.save(youtube_id="Plain000001", position=0.0, duration=900.0, finished=True)      # never played
        self.save(youtube_id="Plain000002", position=0.0, duration=900.0, finished=True, player="p1")
        self.save(youtube_id="Plain000003", position=400.0, updated_at="2026-01-01T10:00:00+00:00", player="p1")
        self.save(youtube_id="Plain000003", position=0.0, finished=False)                     # was part way
        self.save(youtube_id="Plain000004", position=900.0, duration=900.0, finished=True)    # at its end
        self.assertEqual(self.today(), [])
        self.save(youtube_id="Plain000005", position=900.0, duration=900.0, finished=True, player="p1")   # played there
        self.assertEqual(self.today(), ["Plain000005"])

    def test_unplayed_in_jellyfin_isnt_a_play(self):
        self.told("jf-film", 0)
        self.told("jf-film", 0, played=True)
        self.told("jf-film", 0)
        self.assertEqual(self.today(), [])
        self.told("jf-film", 3000)
        self.assertEqual(self.today(), ["jf-film"])

    def test_the_update_takes_old_marks_out(self):
        for n, (body, plays) in enumerate((
                ({"position": 0.0, "finished": True}, 1), ({"position": 300.0, "player": "p1"}, 1),
                ({"position": 0.0, "finished": False}, 2))):
            key = f"Plain00000{n}"
            self.save(youtube_id=key, duration=900.0, **body)
            at = self.db.one("SELECT updated_at FROM progress WHERE key=?", (key,))["updated_at"]
            self.db.execute("DELETE FROM watch_history WHERE key=?", (key,))
            for k in range(plays):
                self.hub.store.note_played("youtube", key, at + k * 0.01 - 60 * (plays - 1 - k), "Pixel")
        self.hub.store.forget_marks()
        self.assertEqual(sorted(self.today()), ["Plain000001", "Plain000002"])

    def test_a_late_save_counts_on_its_own_day(self):
        at = self.hub.clock() - 3 * 86400                         # kept 30 days, so not a date of its own
        self.save(youtube_id="Plain000004", position=20.0, duration=900.0, updated_at=iso(at))
        day = time.strftime("%Y-%m-%d", time.localtime(at))
        self.assertTrue(any(i.get("youtube_id") == "Plain000004" for i in self.hub.store.history(day)))


class WatchedRuleTest(AppSessionTest):
    """0.20.0: the coordinator's own rule for TubeArchivist videos, the archive's at first."""

    def test_starts_as_the_archives_then_stays(self):
        self.db.set_meta("archiver_watched_left", "90")
        rule = self.hub.watched_rule()
        self.assertEqual((rule["left_seconds"], rule["short_percent"], rule["source"]), (90.0, 5.0, "saved"))
        self.db.set_meta("archiver_watched_left", "300")            # the archive changes later
        self.assertEqual(self.hub.watched_rule()["left_seconds"], 90.0)
        self.assertEqual(self.hub.watched_left(), 300.0)            # JRWI keeps the archive's own

    def test_the_default_before_the_archiver_is_read(self):
        rule = self.hub.watched_rule()
        self.assertEqual((rule["left_seconds"], rule["source"]), (120.0, "default"))
        self.assertIsNone(self.db.get_meta("watched_rule"))

    def test_a_saved_rule_decides_tubearchivist_videos_only(self):
        self.db.set_meta("archiver_watched_left", "120")
        self.hub.save_rule(600, 20, "Pixel")
        record = self.hub.app_save("youtube", "Plain000009", {"position": 4000 - 500, "duration": 4000},
                                      PIXEL)
        self.assertTrue(record["finished"])                          # 500 s left of 4000, under 600
        record = self.hub.app_save("youtube", "Plain000008", {"position": 1000 - 190, "duration": 1000},
                                      PIXEL)
        self.assertTrue(record["finished"])                          # 20% of 1000 s is 200 s
        record = self.hub.app_save("jellyfin", "jf-film", {"position": 6000 - 500, "duration": 6000}, PIXEL)
        self.assertFalse(record["finished"])                         # Jellyfin's own: the archive's 120 s
        told = [e for e in self.events.after(0, 100) if e["type"] == "watched_rule_changed"]
        self.assertEqual(told[-1]["data"], {"left_seconds": 600.0, "short_percent": 20.0, "device": "Pixel"})
        with self.assertRaises(ValueError):
            self.hub.save_rule(5000, 5, "Pixel")


class IdleStopTest(AppSessionTest):
    """Note 17 of claude/winchivist-notes.md (2026-12-13): "These Items Are Becoming Meta" was saved
    by the coordinator as watched, from Jellyfin, with no app's write beside it. Jellyfin stops a
    session that stopped checking in 5 to 10 minutes later, as played with no place; 0.8.4's
    10-minute window could miss that, and took it for a play in Jellyfin's own clients."""

    def test_an_idle_stop_ten_minutes_on_isnt_a_watch(self):
        self.hub.set_mode("on")
        self.told("jf-ta2", 30)                                          # the session starts
        self.save(youtube_id=Y2, position=397.0, duration=600.0)         # the app's last save
        self.hub.drain()
        watched = list(self.ta.watched_posts)
        self.told("jf-ta2", 0, played=True, plus=600.4)                  # Jellyfin's idle stop
        self.assertFalse(self.hub.store.get("youtube", Y2)["finished"])
        self.assertEqual(self.hub.store.get("youtube", Y2)["device"], "Pixel")
        self.assertEqual(self.ta.watched_posts, watched)
        self.assertFalse(self.jf.user_data["jf-ta2"]["Played"])         # put back

    def test_an_idle_stop_within_half_an_hour(self):
        self.told("jf-ta2", 30)
        self.save(youtube_id=Y2, position=397.0, duration=600.0)
        self.hub.drain()
        self.told("jf-ta2", 0, played=True, plus=1500)
        self.assertFalse(self.hub.store.get("youtube", Y2)["finished"])

    def test_a_place_from_jellyfins_clients_later_still_counts(self):
        self.told("jf-ta2", 30)
        self.save(youtube_id=Y2, position=100.0, duration=600.0)
        self.hub.drain()
        self.told("jf-ta2", 450, plus=1000)                              # a real play elsewhere, later
        record = self.hub.store.get("youtube", Y2)
        self.assertEqual((record["position"], record["device"]), (450.0, "Jellyfin"))


class ReadBackTest(AppSessionTest):
    """The Tubedroid chat's note of 2026-12-11: Jellyfin had an item played, with no place, after
    the phone left it at 277.5 s, and nothing in the comparison showed it."""

    def test_found_while_logging(self):
        from media_coordinator.compare import compare
        start = self.hub.store.clock()
        self.save(youtube_id=Y1, position=277.5, duration=2400.0, player="p1")
        self.jf.items["jf-ta1"].pop("RunTimeTicks", None)                 # run time unknown in Jellyfin
        self.jf.states["jf-ta1"] = {"Played": True, "PlaybackPositionTicks": 0, "LastPlayedDate": self.now(60)}
        self.hub.drain(readbacks=True)                                     # as if 10 minutes had passed
        rows, summary = compare(self.db, start - 60, start + 600)
        changed = [r for r in rows if r["kind"] == "jellyfin changed"]
        self.assertEqual(summary["jellyfin_changed"], 1)
        self.assertEqual((changed[0]["jellyfin_played"], changed[0]["coordinator_place"],
                          changed[0]["coordinator_watched"]), ("yes", 277.5, "no"))
        self.assertIn("doesn't know its run time", changed[0]["note"])
        self.assertEqual("put back after Jellyfin's change: place 4:38, not watched",
                         [w[2] for w in self.writes() if w[1] == "jf-ta1"][-1])
        self.assertNotIn("jf-ta1", self.jf.user_data)                    # log only: nothing written

    def test_put_back_when_on(self):
        self.hub.set_mode("on")
        self.save(youtube_id=Y1, position=277.5, duration=2400.0)
        self.hub.drain()
        self.jf.states["jf-ta1"] = {"Played": True, "PlaybackPositionTicks": 0, "LastPlayedDate": self.now(60)}
        self.hub.schedule_readback("jf-ta1", "youtube", Y1, 0)
        self.hub.drain()
        self.assertEqual((self.jf.user_data["jf-ta1"]["Played"], self.jf.user_data["jf-ta1"]["PlaybackPositionTicks"]),
                         (False, 2775000000))
        self.hub.schedule_readback("jf-ta1", "youtube", Y1, 0)           # now it agrees: nothing more
        before = len(self.writes())
        self.hub.drain()
        self.assertEqual(len(self.writes()), before)

    def test_a_later_play_elsewhere_isnt_flagged(self):
        self.save(youtube_id=Y1, position=277.5, duration=2400.0)
        self.jf.states["jf-ta1"] = {"Played": True, "LastPlayedDate": self.now(7200)}
        self.hub.drain(readbacks=True)
        self.assertEqual([w for w in self.writes() if w[0] == "jellyfin_state"], [])

    def test_waits_for_the_window(self):
        self.save(youtube_id=Y1, position=277.5, duration=2400.0)
        self.assertEqual(self.hub.due_readbacks(), [])                     # 10 minutes from the last save
        self.assertIn("jf-ta1", self.hub.readbacks)


class ApiTest(Fixture):
    password = "correct horse"

    def setUp(self):
        super().setUp()
        self.yt = FakeYouTube().start()
        self.ta.add_channel(CH_A, "Alpha")
        self.yt.set_feed(CH_A, "all", [])
        self.cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, ta_token=None)
        self.auth = Auth(self.cfg, self.db)
        self.watcher = Watcher(self.cfg, self.db, ta=TubeArchivist(self.cfg.ta_url, self.auth.token), events=self.events)
        self.watcher.last_loop = time.time() + 10 ** 9
        self.devices = Devices(self.db)
        services = web.Services(self.connections, progress=self.hub)
        self.server = web.make_server(self.cfg, self.db, self.watcher, self.auth, self.devices, services)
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

    def call(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"Authorization": f"Bearer {self.token}"}
        data = json.dumps(body) if body is not None else None
        if data:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        answer = json.loads(response.read() or b"null")
        conn.close()
        return response.status, answer

    def test_progress_api(self):
        ping = self.call("GET", "/api/ping")[1]
        self.assertIn("progress", ping["features"])
        self.assertEqual(ping["progress_writes"], "log")
        status, record = self.call("PUT", "/api/progress", {"youtube_id": Y2, "position": 61.5, "duration": 600,
                                                            "player": "abc"})
        self.assertEqual(status, 200)
        self.assertEqual((record["device"], record["player"], record["youtube_id"]), ("Pixel", "abc", Y2))
        self.assertEqual(self.call("PUT", "/api/progress", {"position": 1})[0], 400)
        self.assertEqual(self.call("PUT", "/api/progress", {"youtube_id": Y2, "jellyfin_id": "x", "position": 1})[0], 400)
        got = self.call("GET", f"/api/progress?youtube_id={Y2},{Y1}")[1]["progress"]
        self.assertEqual((got[0]["position"], got[1]["position"]), (61.5, None))
        since = self.call("GET", "/api/progress?since=2020-01-01T00:00:00%2B00:00")[1]
        self.assertEqual(([i["youtube_id"] for i in since["items"]], since["more"]), ([Y2], False))
        self.assertEqual(self.call("GET", "/api/progress?since=yesterday")[0], 400)
        self.assertEqual([i["youtube_id"] for i in self.call("GET", "/api/continue")[1]["items"]], [Y2])

    def test_continue_remove_and_restore(self):
        self.assertIn("continue_remove", self.call("GET", "/api/ping")[1]["features"])
        self.call("PUT", "/api/progress", {"youtube_id": "Plain000001", "position": 100, "duration": 900})
        ids = {"youtube_ids": ["Plain000001"]}
        self.assertEqual(self.call("POST", "/api/continue/remove", ids), (200, {"changed": 1}))
        self.assertEqual(self.call("GET", "/api/continue")[1]["items"], [])
        self.assertEqual(self.call("POST", "/api/continue/restore", ids), (200, {"changed": 1}))
        self.assertEqual(len(self.call("GET", "/api/continue")[1]["items"]), 1)
        self.assertEqual(self.call("POST", "/api/continue/remove", {"youtube_ids": "Plain000001"})[0], 400)
        self.assertEqual(self.call("POST", "/api/continue/remove", {"youtube_ids": ["x"] * 501})[0], 400)

    def test_video_objects_with_continue_and_history(self):
        """0.19.0: with video=1, TubeArchivist's video on each entry; ones it no longer has left out."""
        from media_coordinator.videos import VideoLookup
        self.server.RequestHandlerClass.page.services.videos = VideoLookup(self.watcher.ta, self.db)
        self.assertIn("video_objects", self.call("GET", "/api/ping")[1]["features"])
        gone = "Gone0000001"
        self.call("PUT", "/api/progress", {"youtube_id": gone, "position": 30, "duration": 600})
        self.call("PUT", "/api/progress", {"youtube_id": Y2, "position": 61.5, "duration": 600})
        plain = self.call("GET", "/api/continue")[1]["items"]
        self.assertEqual([(i["youtube_id"], "video" in i) for i in plain], [(Y2, False), (gone, False)])
        items = self.call("GET", "/api/continue?video=1")[1]["items"]
        self.assertEqual([i["youtube_id"] for i in items], [Y2])
        self.assertEqual(items[0]["video"]["title"], "A video")
        self.assertEqual(items[0]["video"]["player"]["position"], 61.5)   # the coordinator's place
        asked = len(self.ta.requests)
        self.call("GET", "/api/continue?video=1")                         # kept: TubeArchivist not asked
        self.assertEqual(len(self.ta.requests), asked)
        history = self.call("GET", "/api/history?video=1")[1]["items"]
        by_id = {i["youtube_id"]: i for i in history}
        self.assertEqual(by_id[Y2]["video"]["title"], "A video")
        self.assertNotIn("video", by_id[gone])                            # history keeps it, without one

    def test_playlist_sessions_with_their_video(self):
        """0.23.0: GET /api/playlist-sessions?video=1, each session with the video to carry on with."""
        from media_coordinator.videos import VideoLookup
        page = self.server.RequestHandlerClass.page
        page.services.videos = VideoLookup(self.watcher.ta, self.db)
        sessions = [
            {"playlistId": "PLa", "playlistName": "A", "videoId": "pla00000001", "updatedAt": 3, "done": False},
            {"playlistId": "PLb", "playlistName": "B", "videoId": "plb00000001", "updatedAt": 2, "done": False},
            {"playlistId": "PLgone", "playlistName": "G", "videoId": "x", "updatedAt": 1, "done": False},
            {"playlistId": "PLc", "playlistName": "C", "videoId": "plc00000002", "updatedAt": 0, "done": True}]
        page.services.account = type("A", (), {"sessions": lambda self: sessions})()
        self.assertIn("playlist_session_videos", self.call("GET", "/api/ping")[1]["features"])

        def playlist(pid, entries):
            self.ta.add_playlist(pid, "Name " + pid)
            self.ta.playlists[-1].update({"playlist_channel": "Chan", "playlist_entries": [
                {"youtube_id": vid, "idx": n, "downloaded": down, "title": vid, "uploader": None}
                for n, (vid, down) in enumerate(entries)]})
        playlist("PLa", [("pla00000000", True), ("pla00000001", True), ("pla00000002", True)])
        playlist("PLb", [("plb00000001", True), ("plb0skipped", False), ("plb00000003", True)])
        for vid in ("pla00000000", "pla00000001", "pla00000002", "plb00000001", "plb00000003"):
            self.ta.add_video(vid)
        self.ta.videos["plb00000001"]["player"]["watched"] = True           # watched: on to the next downloaded
        plain = self.call("GET", "/api/playlist-sessions")[1]["sessions"]
        self.assertNotIn("video", plain[0])
        got = {s["playlistId"]: s for s in self.call("GET", "/api/playlist-sessions?video=1")[1]["sessions"]}
        self.assertEqual((got["PLa"]["video"]["youtube_id"], got["PLa"]["number"], got["PLa"]["count"]),
                         ("pla00000001", 2, 3))
        self.assertEqual(got["PLa"]["playlist"], {"name": "Name PLa", "channel_name": "Chan"})
        self.assertEqual((got["PLb"]["video"]["youtube_id"], got["PLb"]["number"], got["PLb"]["count"]),
                         ("plb00000003", 2, 2))
        self.assertEqual((got["PLgone"]["video"], got["PLgone"]["playlist"]), (None, None))
        self.assertNotIn("video", got["PLc"])                                # done: as it is
        # the last one watched (the coordinator's mark): nothing left
        self.call("PUT", "/api/progress", {"youtube_id": "pla00000001", "position": 600, "duration": 600})
        page.services.videos = VideoLookup(self.watcher.ta, self.db)
        sessions[0]["videoId"] = "pla00000002"
        self.ta.videos["pla00000002"]["player"]["watched"] = True
        got = {s["playlistId"]: s for s in self.call("GET", "/api/playlist-sessions?video=1")[1]["sessions"]}
        self.assertEqual((got["PLa"]["video"], got["PLa"]["number"], got["PLa"]["count"]), (None, None, 3))

    def test_the_playlist_calls(self):
        """0.24.0: the routes of /api/playlists."""
        from media_coordinator.playlists import Playlists
        from media_coordinator.videos import VideoLookup
        page = self.server.RequestHandlerClass.page
        page.services.playlists = Playlists(self.db, self.events, self.watcher.ta, VideoLookup(self.watcher.ta, self.db))
        features = self.call("GET", "/api/ping")[1]["features"]
        self.assertIn("playlists", features)
        self.assertIn("playlist_edits", features)
        self.ta.add_video("plv00000001")
        self.ta.add_video("plv00000002")
        status, made = self.call("POST", "/api/playlists", {"name": "Mine", "youtube_ids": ["plv00000001"]})
        self.assertEqual((status, made["complete"]), (200, True))
        pid = made["playlist"]["playlist_id"]
        self.assertEqual(self.call("POST", f"/api/playlists/{pid}/add",
                                   {"youtube_ids": ["plv00000002"], "after": None})[0], 200)
        read = self.call("GET", f"/api/playlists/{pid}")[1]
        self.assertEqual([v["youtube_id"] for v in read["videos"]], ["plv00000002", "plv00000001"])
        self.assertEqual(self.call("POST", f"/api/playlists/{pid}/move",
                                   {"youtube_id": "plv00000002", "after": "plv00000001"})[0], 200)
        self.assertEqual(self.call("POST", f"/api/playlists/{pid}/remove", {"youtube_ids": ["plv00000001"]})[0], 200)
        self.assertEqual(self.call("POST", f"/api/playlists/{pid}/changed")[0], 200)
        self.assertEqual([p["playlist_id"] for p in self.call("GET", "/api/playlists?type=custom")[1]["playlists"]],
                         [pid])
        status, renamed = self.call("POST", f"/api/playlists/{pid}/rename", {"name": "Ours"})
        new_id = renamed["playlist"]["playlist_id"]
        self.assertEqual((status, renamed["old_id"]), (200, pid))
        self.assertEqual(self.call("GET", f"/api/playlists/{pid}")[0], 404)
        self.assertEqual(self.call("DELETE", f"/api/playlists/{new_id}")[0], 200)
        self.assertEqual(self.call("POST", "/api/playlists", {"name": ""})[0], 400)
        self.assertEqual(self.call("POST", f"/api/playlists/{new_id}/add", [1])[0], 400)

    def test_the_watched_rule_calls(self):
        """0.20.0: GET and PUT /api/watched-rule, and the rule in the ping."""
        self.db.set_meta("archiver_watched_left", "120")
        ping = self.call("GET", "/api/ping")[1]
        self.assertIn("watched_rule", ping["features"])
        self.assertEqual(ping["watched_rule"], {"left_seconds": 120.0, "short_percent": 5.0})
        status, rule = self.call("PUT", "/api/watched-rule", {"left_seconds": 60})
        self.assertEqual((status, rule["left_seconds"], rule["short_percent"], rule["device"]), (200, 60.0, 5.0, "Pixel"))
        self.assertEqual(self.call("GET", "/api/watched-rule")[1]["left_seconds"], 60.0)
        self.assertEqual(self.call("PUT", "/api/watched-rule", {"left_seconds": "a minute"})[0], 400)
        self.assertEqual(self.call("PUT", "/api/watched-rule", {"short_percent": 90})[0], 400)
        self.assertEqual(self.call("PUT", "/api/watched-rule", [1])[0], 400)

    def test_on_the_stream(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/stream", headers={"Authorization": f"Bearer {self.token}"})
        response = conn.getresponse()
        seen = b""
        while b"event: ready" not in seen:
            seen += response.fp.readline()
        self.call("PUT", "/api/progress", {"youtube_id": Y2, "position": 42, "duration": 600, "player": "p"})
        while b"event: progress" not in seen:
            seen += response.fp.readline()
        line = response.fp.readline()
        self.assertIn(b'"position":42', line)
        self.assertNotIn(b"id:", seen.split(b"event: progress")[1])
        conn.close()

    def test_settings(self):
        page = self.browser.get("/settings")[2]
        self.assertIn('value="log" checked', page)
        self.assertIn("Now: watched with 120 seconds or less left", page)
        self.browser.post("/settings/watched", {"left_seconds": "300", "short_percent": "10"})
        page = self.browser.get("/settings")[2]
        self.assertIn("Now: watched with 300 seconds or less left, or the last 10%", page)
        self.assertEqual(self.hub.watched_rule()["device"], "the web page")
        self.browser.post("/settings/watched", {"left_seconds": "-5", "short_percent": "10"})
        self.assertEqual(self.hub.watched_rule()["left_seconds"], 300.0)   # refused
        self.browser.post("/settings/progress", {"mode": "on"})
        self.assertEqual(self.hub.mode(), "on")
        self.assertEqual(self.call("GET", "/api/ping")[1]["progress_writes"], "on")
        self.save(youtube_id=Y2, position=120.0, duration=600.0)
        self.hub.drain()
        self.assertIn("place 2:00, not watched", self.browser.get("/settings")[2])
        self.browser.post("/settings/progress", {"mode": "nonsense"})
        self.assertEqual(self.hub.mode(), "on")


class SwitchOverTest(Fixture):
    def test_an_event_when_the_mode_changes(self):
        self.hub.set_mode("log")                  # no change, no event
        self.hub.set_mode("on")
        self.hub.set_mode("log")
        events = [e for e in self.events.after(0, 100) if e["type"] == "progress_writes_changed"]
        self.assertEqual([e["data"] for e in events], [{"from": "log", "to": "on"}, {"from": "on", "to": "log"}])

    def test_the_plugins_sync(self):
        self.assertEqual(self.hub.plugin_sync()["state"], "unknown")   # not an administrator
        self.assertIn("administrator", self.hub.plugin_sync()["why"])
        self.jf.admin = True
        self.assertEqual(self.hub.plugin_sync()["state"], "unknown")   # kept for 5 minutes
        self.assertEqual(self.hub.plugin_sync(fresh=True)["state"], "absent")
        self.jf.plugins[TA_PLUGIN] = {"JFTAProgressSync": True, "TAJFProgressSync": False}
        state = self.hub.plugin_sync(fresh=True)
        self.assertEqual((state["state"], state["directions"]), ("on", ["Jellyfin to TubeArchivist"]))
        self.jf.plugins[TA_PLUGIN] = {"JFTAProgressSync": False, "TAJFProgressSync": False}
        self.assertEqual(self.hub.plugin_sync(fresh=True)["state"], "off")

    def test_saves_are_listed_beside_writes(self):
        self.save(youtube_id=Y2, position=120.0, duration=600.0, player="3f0c9a2b77")
        self.save(youtube_id=Y2, position=124.0)  # a small move: not listed again
        self.hub.drain()
        self.assertEqual([(w[0], w[2]) for w in self.writes()], [
            ("save", "Pixel (player 3f0c9a2b): place 2:00"),
            ("tubearchivist", "place 2:04, not watched"),   # the latest place waiting when the write is made
            ("jellyfin", "place 2:04, not watched")])


class CompareTest(Fixture):
    def app_wrote(self, target, key, at, position=None, watched=None, device="Pixel"):
        self.hub.store.add_client_writes(device, [{"target": target, "id": key, "at": at, "position": position,
                                                   "watched": watched, "player": "p1", "ok": True}])

    def test_side_by_side(self):
        from media_coordinator.compare import compare, to_csv
        now = self.hub.store.clock()
        self.save(youtube_id=Y2, position=120.0, duration=600.0, player="p1")
        self.hub.drain()          # the coordinator would write TubeArchivist and Jellyfin
        self.app_wrote("tubearchivist", Y2, now + 2, 121.0, False)       # the same, by the app
        self.app_wrote("jellyfin", "jf-ta2", now + 3, 160.0)             # a place 40 s on
        self.app_wrote("tubearchivist", Y2, now + 9, 125.0)              # a small move
        self.app_wrote("jellyfin", "jf-film", now + 4, 30.0)             # the coordinator writes nothing here
        rows, summary = compare(self.db, now - 60, now + 60)
        finals = {(r["server"], r["id"]): r for r in rows if r["kind"] == "final"}
        self.assertEqual(finals[("TubeArchivist", Y2)]["verdict"], "same")
        self.assertEqual(finals[("Jellyfin", "jf-ta2")]["verdict"], "place differs")
        self.assertEqual(finals[("Jellyfin", "jf-ta2")]["place_difference"], 40.0)
        self.assertEqual(finals[("Jellyfin", "jf-film")]["verdict"], "only apps")
        self.assertEqual(summary["pair"], {"same": 1, "place differs": 1})
        self.assertEqual((summary["small move"], summary["only apps"]), (1, 1))
        self.assertEqual(finals[("TubeArchivist", Y2)]["what"], "")
        data = to_csv(rows).decode("utf-8-sig")
        self.assertTrue(data.startswith("kind,server,id,what,verdict"))
        self.assertIn("final,Jellyfin,jf-ta2,TA copy of Y2,place differs,40.0", data)

    def test_watched_differs(self):
        from media_coordinator.compare import compare
        now = self.hub.store.clock()
        self.save(youtube_id=Y2, position=590.0, duration=600.0)      # watched by the archive's rule
        self.hub.drain()
        self.app_wrote("tubearchivist", Y2, now + 1, 590.0, False)
        rows, summary = compare(self.db, now - 60, now + 60)
        self.assertEqual(summary["final"].get("watched differs"), 1)


class ClientWritesApiTest(ApiTest):
    def test_the_apps_writes(self):
        self.assertIn("progress_compare", self.call("GET", "/api/ping")[1]["features"])
        ok = {"target": "tubearchivist", "id": Y2, "at": "2026-12-03T20:00:00+00:00", "position": 61.5,
              "watched": False, "player": "abc", "ok": True}
        status, answer = self.call("POST", "/api/progress/writes", {"writes": [ok, {**ok, "target": "archiver",
                                                                                     "id": 300, "position": None}]})
        self.assertEqual((status, answer), (200, {"kept": 2}))
        row = self.db.one("SELECT * FROM client_writes ORDER BY id LIMIT 1")
        self.assertEqual((row["device"], row["key"], row["position"], row["watched"]), ("Pixel", Y2, 61.5, 0))
        for bad in ({"writes": []}, {"writes": [{**ok, "target": "youtube"}]}, {"writes": [{**ok, "at": "now"}]},
                    {"writes": [{**ok, "position": -2}]}, {"writes": [{**ok, "watched": "no"}]}, {"x": 1}):
            self.assertEqual(self.call("POST", "/api/progress/writes", bad)[0], 400, bad)

    def test_the_download(self):
        self.save(youtube_id=Y2, position=120.0, duration=600.0)
        self.hub.drain()
        page = self.browser.get("/settings")[2]
        self.assertIn("Compared with the apps", page)
        self.assertIn("2 coordinator writes, 0 app writes (no app yet)", page)
        status, headers, body = self.browser.get("/progress/compare.csv?days=7")
        self.assertEqual(status, 200)
        self.assertIn("attachment; filename=\"progress-compare-", headers.get("content-disposition"))
        self.assertIn("only coordinator", body)


if __name__ == "__main__":
    unittest.main()
