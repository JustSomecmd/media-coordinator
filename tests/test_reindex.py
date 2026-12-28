"""Reindexing new downloads: some hours after each download, or the day's downloads at a time."""

import datetime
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
from media_coordinator.reindex import Reindexer, parse_daily  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from tests.fakes import FakeTA, FakeYouTube  # noqa: E402
from tests.test_watcher import CH_A, Browser, make_config  # noqa: E402

HOUR = 3600


def at(day: int, hour: int, minute: int = 0) -> float:
    return datetime.datetime(2026, 12, day, hour, minute).timestamp()


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.ta = FakeTA(page_size=3).start()
        self.stopping = threading.Event()
        self.now = [at(17, 12)]
        self.ta.clock = lambda: self.now[0]
        self.said = []
        self.reindex = Reindexer(self.db, TubeArchivist(self.ta.url, "secret-token"), self.stopping,
                                 clock=lambda: self.now[0], say=lambda level, text: self.said.append((level, text)))

    def tearDown(self):
        self.stopping.set()
        self.ta.stop()
        self.db.close()
        self.tmp.cleanup()

    def download(self, video_id: str, when: float) -> None:
        self.ta.add_video(video_id, downloaded=int(when))

    def states(self) -> dict:
        return {row["youtube_id"]: row["state"] for row in self.db.all("SELECT * FROM reindex_jobs")}

    def later(self, seconds: float) -> None:
        self.now[0] += seconds
        self.reindex.run_once()

    def asked(self) -> list[str]:
        return [i for batch in self.ta.reindexed for i in batch]


class AfterHoursTest(Fixture):
    def test_later_runs_read_only_the_newest_stretch(self):
        """0.18.1: a run reads back to the last run's line (less an hour), not to the setting's start."""
        self.reindex.set(6, None)
        for i in range(12):                                  # four pages, over 12 hours
            self.download(f"vid{i:08d}", at(17, 12, 30) + i * HOUR)
        self.now[0] = at(18, 6)
        self.reindex.run_once()
        self.assertEqual(len(self.asked()), 12)
        lists = lambda: sum(path.startswith("/api/video/?") for path in self.ta.requests)  # noqa: E731
        pages = lists()
        self.now[0] = at(18, 6, 10)
        self.reindex.run_once()
        self.assertEqual(len(self.asked()), 12)              # nothing new to ask
        self.assertLess(lists() - pages, 4)    # not all four pages again
        self.download("vid99999999", at(18, 1))
        self.now[0] = at(18, 7, 10)
        self.reindex.run_once()
        self.assertIn("vid99999999", self.asked())

    def test_each_once_its_hours_after(self):
        self.download("old00000001", at(16, 9))          # before the setting: never
        self.reindex.set(6, None)
        self.download("new00000001", at(17, 12, 30))
        self.download("new00000002", at(17, 14))
        self.now[0] = at(17, 18, 40)
        self.reindex.run_once()
        self.assertEqual(self.asked(), ["new00000001"])
        self.now[0] = at(17, 20, 5)
        self.reindex.run_once()
        self.reindex.run_once()
        self.assertEqual(self.asked(), ["new00000001", "new00000002"])

    def test_off_forgets_the_start(self):
        self.reindex.set(6, None)
        self.reindex.set(None, None)
        self.assertEqual(self.reindex.settings()["after_hours"], None)
        self.assertIsNone(self.reindex.settings()["after_since"])
        with self.assertRaises(ValueError):
            self.reindex.set(0 or 400, None)


class DailyTest(Fixture):
    def test_the_days_downloads_at_its_time(self):
        self.reindex.set(None, "23:30")
        self.download("y0000000001", at(17, 0, 30))       # within the first run's 24 hours
        self.download("t0000000001", at(17, 9))
        self.download("t0000000002", at(17, 23, 10))
        self.download("o0000000001", at(16, 20))          # older than 24 hours before the run
        self.reindex.run_once()                          # 12:00: today's run hasn't come, and turning
        first = list(self.asked())                       # it on doesn't run one for a time already past
        self.assertEqual(first, [])
        self.now[0] = at(17, 23, 31)
        self.reindex.run_once()
        self.assertEqual(sorted(self.asked()[len(first):]), ["t0000000001", "t0000000002", "y0000000001"])
        self.reindex.run_once()                          # not twice in a day
        self.download("t0000000003", at(17, 23, 45))     # after today's run: tomorrow's
        self.now[0] = at(18, 23, 30)
        self.reindex.run_once()
        self.assertEqual(self.asked()[-1], "t0000000003")
        self.assertEqual(len(self.ta.reindexed), 2)

    def test_parse(self):
        self.assertEqual(parse_daily("7:05"), (7, 5))
        self.assertIsNone(parse_daily("24:00"))
        with self.assertRaises(ValueError):
            self.reindex.set(None, "noon")

    def test_many_in_batches(self):
        self.reindex.set(None, "11:00")
        self.db.set_meta("reindex_daily_last", str(at(16, 11)))
        for n in range(250):
            self.download(f"b{n:010d}", at(16, 12) + n)
        self.reindex.run_once()
        self.assertEqual([len(b) for b in self.ta.reindexed], [100])   # a batch at a time (0.29.0)
        self.later(600)
        self.later(600)
        self.later(600)
        self.assertEqual([len(b) for b in self.ta.reindexed], [100, 100, 50])
        self.assertEqual(len(set(self.asked())), 250)

    def test_one_listed_only_after_the_run(self):
        """TubeArchivist gives a video its date_downloaded some seconds before it's in the list."""
        self.reindex.set(None, "23:30")
        self.download("t0000000001", at(17, 20))
        self.now[0] = at(17, 23, 30) + 1
        self.reindex.run_once()
        self.download("t0000000002", at(17, 23, 29) + 55)
        self.now[0] = at(18, 23, 30) + 1
        self.reindex.run_once()
        self.assertEqual(self.asked(), ["t0000000001", "t0000000002"])

    def test_the_night_the_clock_goes_back(self):
        old = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        try:
            self.now[0] = datetime.datetime(2026, 10, 31, 12).timestamp()
            self.reindex.set(None, "23:30")
            self.now[0] = datetime.datetime(2026, 10, 31, 23, 31).timestamp()
            self.reindex.run_once()
            self.now[0] = datetime.datetime(2026, 11, 1, 22).timestamp()     # a day of 25 hours
            self.assertIsNone(self.reindex.daily_due(self.now[0]))
        finally:
            os.environ.pop("TZ") if old is None else os.environ.update(TZ=old)
            time.tzset()


BOT = "YouTube bot detection, abort!"


class AskedAgainTest(Fixture):
    """0.29.0: a video is done when its vid_last_refresh has changed, not when it was asked for."""

    def due(self, *ids: str) -> None:
        self.reindex.set(6, None)
        for n, video_id in enumerate(ids):
            self.download(video_id, at(17, 12, 1) + n)
        self.now[0] = at(17, 19)

    def block(self, **more) -> None:
        self.reindex.heard({"type": "ta_blocked", "data": {
            "name": "check_reindex", "date_done": datetime.datetime.fromtimestamp(
                self.now[0], datetime.timezone.utc).isoformat(), **more}})

    A, B, C = "aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"

    def test_done_once_reindexed(self):
        self.due(self.A)
        self.reindex.run_once()
        self.assertEqual(self.states(), {self.A: "asked"})
        self.later(600)
        self.assertEqual(self.states(), {self.A: "done"})
        self.later(600)
        self.assertEqual(self.asked(), [self.A])

    def test_bot_detection_then_a_new_server(self):
        """The video it stopped on has left TubeArchivist's queue, the others are still in it."""
        self.due(self.A, self.B, self.C)
        self.ta.reindex_stops = {self.B: BOT}
        self.reindex.run_once()
        self.assertEqual(len(self.ta.reindex_queue), 1)
        self.block()
        self.later(30)
        self.assertEqual(sorted(self.states().values()), ["done", "waiting", "waiting"])
        self.assertEqual(len(self.ta.reindexed), 1)            # not while YouTube blocks it
        self.later(600)
        self.assertEqual(len(self.ta.reindexed), 1)
        self.ta.reindex_stops = {}
        self.reindex.heard({"type": "vpn_server_changed", "data": {"same_address": False}})
        self.later(30)
        self.assertIn(self.B, self.ta.reindexed[1])
        self.assertEqual(len(self.ta.reindexed[1]), 2)
        self.later(600)
        self.assertEqual(set(self.states().values()), {"done"})
        self.assertIsNone(self.reindex.hold())
        self.assertEqual({r["tries"] for r in self.db.all("SELECT tries FROM reindex_jobs")}, {0})

    def test_without_a_new_server_it_waits_longer_each_time(self):
        self.due(self.A)
        self.ta.reindex_stops = {self.A: BOT}
        self.reindex.run_once()
        begin, times = self.now[0], []
        for _ in range(6 * 41):
            before = len(self.ta.reindexed)
            self.later(600)
            if len(self.ta.reindexed) > before:
                times.append(round((self.now[0] - begin) / 3600))
        self.assertEqual(times, [1, 3, 8, 16, 28, 40])         # 1, 2, 4, 8, 12 and 12 hours after each block
        self.assertEqual(self.states(), {self.A: "waiting"})
        self.ta.reindex_stops = {}
        for _ in range(6 * 13):
            self.later(600)
        self.assertEqual(self.states(), {self.A: "done"})

    def test_same_address_is_no_new_server(self):
        self.due(self.A)
        self.ta.reindex_stops = {self.A: BOT}
        self.reindex.run_once()
        self.block()
        self.reindex.heard({"type": "vpn_server_changed", "data": {"same_address": True}})
        self.later(60)
        self.assertEqual(len(self.ta.reindexed), 1)

    def test_a_blocked_download_holds_new_ones_too(self):
        self.due(self.A)
        self.block(name="download_pending")
        self.reindex.run_once()
        self.assertEqual((self.ta.reindexed, self.states()), ([], {self.A: "waiting"}))
        self.later(3601)
        self.assertEqual(self.asked(), [self.A])

    def test_restarting_tubearchivist_empties_its_queue(self):
        self.due(self.A, self.B)
        self.ta.reindex_auto = False
        self.reindex.run_once()
        self.later(600)
        self.assertEqual(len(self.ta.reindexed), 1)            # still running: left alone
        self.ta.restart()
        self.later(600)
        self.assertEqual(len(self.ta.reindexed), 2)
        self.ta.run_reindex()
        self.later(600)
        self.assertEqual(set(self.states().values()), {"done"})

    def test_a_task_that_never_began(self):
        self.due(self.A)
        self.ta.reindex_auto = False
        self.reindex.run_once()
        self.ta.restart()
        self.ta.task_results.clear()                           # Redis emptied
        self.later(600)
        self.assertEqual(len(self.ta.reindexed), 1)
        self.later(1300)
        self.assertEqual(len(self.ta.reindexed), 2)

    def test_an_invalid_cookie(self):
        self.due(self.A)
        self.ta.cookie_valid = False
        self.reindex.run_once()
        self.later(600)
        self.assertIn("cookie", self.reindex.hold()["why"])
        self.assertEqual(len(self.ta.reindexed), 1)
        self.ta.cookie_valid = True
        self.later(3600)
        self.later(600)
        self.assertEqual(self.states(), {self.A: "done"})

    def test_marked_as_removed_is_tried_again(self):
        """Any error but bot detection makes TubeArchivist mark the video as removed."""
        self.due(self.A)
        self.ta.reindex_stops = {self.A: "inactive"}
        self.reindex.run_once()
        self.later(600)
        self.assertEqual(self.states(), {self.A: "waiting"})
        self.ta.reindex_stops = {}
        self.later(3601)
        self.later(600)
        self.assertEqual(self.states(), {self.A: "done"})
        self.assertTrue(self.ta.videos[self.A]["active"])

    def test_really_removed_is_given_up(self):
        self.due(self.A)
        self.ta.reindex_stops = {self.A: "inactive"}
        for _ in range(6 * 24 * 3):
            self.later(600)
        self.assertEqual(self.states(), {self.A: "unreadable"})
        self.assertEqual(len(self.ta.reindexed), 4)
        self.assertEqual(sum(level == "warning" for level, _ in self.said), 1)

    def test_many_removed_at_once_is_youtube_refusing(self):
        ids = [f"r{n:010d}" for n in range(4)]
        self.due(*ids)
        self.ta.reindex_stops = dict.fromkeys(ids, "inactive")
        self.reindex.run_once()
        self.later(600)
        self.assertIn("4 videos at once", self.reindex.hold()["why"])

    def test_one_that_breaks_the_task_doesnt_stop_the_rest(self):
        ids = [f"p{n:010d}" for n in range(4)]
        self.due(*ids)
        self.ta.reindex_stops = {ids[2]: "ffprobe error"}
        for _ in range(6 * 24 * 3):
            self.later(600)
        self.assertEqual(self.states(), {ids[0]: "done", ids[1]: "done", ids[2]: "gave_up", ids[3]: "done"})

    def test_deleted_meanwhile(self):
        self.due(self.A)
        self.ta.reindex_auto = False
        self.reindex.run_once()
        del self.ta.videos[self.A]
        self.later(600)
        self.assertEqual(self.states(), {self.A: "gone"})

    def test_a_task_stuck_running_is_told_once(self):
        self.due(self.A)
        self.ta.reindex_auto = False
        self.reindex.run_once()
        for _ in range(30):
            self.later(600)
        self.assertEqual(sum("hasn't got any further" in text for _, text in self.said), 1)

    def test_tubearchivists_own_reindex_goes_on_after_a_block(self):
        self.reindex.set(None, None)
        self.ta.reindex_queue = [self.A]
        self.download(self.A, at(10, 1))
        self.block()
        self.reindex.heard({"type": "vpn_server_changed", "data": {"same_address": False}})
        self.later(10)
        self.assertEqual(self.ta.reindexed, [[]])
        self.assertEqual(self.ta.reindex_queue, [])
        self.later(600)
        self.assertEqual(self.ta.reindexed, [[]])

    def test_downloaded_again(self):
        self.due(self.A)
        self.reindex.run_once()
        self.later(600)
        self.download(self.A, at(18, 1))
        self.now[0] = at(18, 8)
        self.reindex.run_once()
        self.assertEqual(self.asked(), [self.A, self.A])

    def test_the_update_checks_what_was_asked_before(self):
        self.reindex.set(6, None)
        for video_id, reindexed in ((self.A, True), (self.B, False)):
            self.download(video_id, at(16, 1))
            self.db.execute("INSERT INTO reindex_asked VALUES(?, 'after', ?)", (video_id, at(16, 8)))
            if reindexed:
                self.ta.videos[video_id]["vid_last_refresh"] = datetime.datetime.fromtimestamp(
                    at(16, 9), datetime.timezone.utc).isoformat()
        self.db.execute("DELETE FROM meta WHERE key='reindex_checking'")
        self.reindex.take_over()
        self.reindex.run_once()
        self.assertEqual(self.states(), {self.A: "done", self.B: "asked"})
        self.assertEqual(self.asked(), [self.B])
        self.later(600)
        self.assertEqual(self.states()[self.B], "done")


class PageTest(Fixture):
    password = "correct horse"

    def test_the_settings(self):
        yt = FakeYouTube().start()
        self.ta.add_channel(CH_A, "Alpha")
        yt.set_feed(CH_A, "all", [])
        cfg = make_config(self.ta.url, yt.url, self.tmp.name, ta_token=None)
        auth = Auth(cfg, self.db)
        watcher = Watcher(cfg, self.db, ta=TubeArchivist(cfg.ta_url, auth.token))
        watcher.last_loop = time.time() + 10 ** 9
        server = web.make_server(cfg, self.db, watcher, auth, Devices(self.db),
                                 web.Services(Connections(self.db), reindex=self.reindex))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            browser = Browser(server.server_address[1])
            browser.post("/setup", {"password": self.password, "password2": self.password, "token": "secret-token"})
            browser.post("/settings/reindex", {"after_on": "on", "after_hours": "6", "daily_at": "23:30"})
            self.assertEqual(self.reindex.settings()["after_hours"], 6)
            self.assertIsNone(self.reindex.settings()["daily_at"])
            browser.post("/settings/reindex", {"after_hours": "6", "daily_on": "on", "daily_at": "22:15"})
            self.assertEqual((self.reindex.settings()["after_hours"], self.reindex.settings()["daily_at"]),
                             (None, "22:15"))
            browser.post("/settings/reindex", {"after_hours": "6", "daily_on": "on", "daily_at": "late"})
            _, _, page = browser.get("/settings")
            self.assertIn("The time should be like 23:30", page)
            self.assertIn("<h2>Reindex new downloads</h2>", page)
            self.assertIn('name="daily_at" value="22:15"', page)
            now = time.time()
            self.db.execute("INSERT INTO reindex_jobs(youtube_id, state, tries, asks, next, added, updated, note) "
                            "VALUES('aaaaaaaaaaa', 'waiting', 0, 1, ?, ?, ?, 'stopped <by> YouTube')", (now, now, now))
            self.reindex.clock = time.time
            self.reindex.blocked(now, "YouTube blocked TubeArchivist")
            _, _, page = browser.get("/settings")
            self.assertIn("1 waiting to be asked", page)
            self.assertIn("YouTube blocked TubeArchivist: asking again", page)
            self.assertIn("stopped &lt;by&gt; YouTube (will be asked again)", page)
        finally:
            watcher.stop()
            server.shutdown()
            server.server_close()
            yt.stop()


if __name__ == "__main__":
    unittest.main()
