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
from media_coordinator.ta import TAError, TubeArchivist  # noqa: E402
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

    def left(self) -> list[str]:
        return sorted(row["youtube_id"] for row in self.reindex.on_the_list()["left"])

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


class ListTest(Fixture):
    """0.30.0: a video is on the list until its vid_last_refresh has changed, and goes along with the
    next reindex that's asked for."""

    A, B, C, D = "aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "ddddddddddd"

    def due(self, *ids: str) -> None:
        self.reindex.set(6, None)
        for n, video_id in enumerate(ids):
            self.download(video_id, at(17, 12, 1) + n)
        self.now[0] = at(17, 19)

    def test_off_the_list_once_reindexed(self):
        self.due(self.A)
        self.reindex.run_once()
        self.assertEqual(self.left(), [self.A])
        self.later(600)
        self.assertEqual((self.left(), self.reindex.on_the_list()["done"]), ([], 1))
        self.later(600)
        self.assertEqual(self.asked(), [self.A])

    def test_bot_detection_leaves_them_for_the_next_reindex(self):
        self.due(self.A, self.B, self.C)
        self.ta.reindex_stops = {self.B: BOT}
        self.reindex.run_once()
        self.ta.reindex_stops = {}
        for _ in range(6 * 24):                                # a day without a new download: nothing
            self.later(600)
        self.assertEqual(len(self.ta.reindexed), 1)
        left = self.left()
        self.assertEqual(len(left), 2)
        self.assertIn(self.B, left)
        self.download(self.D, self.now[0] - 7 * HOUR)
        self.later(600)
        self.assertEqual(self.ta.reindexed[1][0], self.D)      # the new one first
        self.assertEqual(sorted(self.ta.reindexed[1][1:]), left)
        self.later(600)
        self.assertEqual(self.left(), [])

    def test_the_daily_run_takes_them_along_with_nothing_new(self):
        self.reindex.set(None, "23:30")
        self.download(self.A, at(17, 20))
        self.ta.reindex_stops = {self.A: BOT}
        self.now[0] = at(17, 23, 31)
        self.reindex.run_once()
        self.ta.reindex_stops = {}
        self.now[0] = at(18, 23, 20)
        self.reindex.run_once()
        self.assertEqual(self.asked(), [self.A])
        self.now[0] = at(18, 23, 31)
        self.reindex.run_once()
        self.assertEqual(self.asked(), [self.A, self.A])
        self.later(600)
        self.assertEqual(self.left(), [])

    def test_a_daily_run_that_couldnt_ask_isnt_skipped(self):
        self.reindex.set(None, "23:30")
        self.download(self.A, at(17, 20))
        self.now[0] = at(17, 23, 31)
        ask, self.reindex.ta.reindex_videos = self.reindex.ta.reindex_videos, self.refuse
        with self.assertRaises(TAError):
            self.reindex.run_once()
        self.reindex.ta.reindex_videos = ask
        self.later(600)
        self.assertEqual(self.asked(), [self.A])

    @staticmethod
    def refuse(ids):
        raise TAError("TubeArchivist answered 500")

    def test_while_it_is_still_running_only_new_ones(self):
        self.due(self.A)
        self.ta.reindex_auto = False
        self.reindex.run_once()
        self.download(self.B, self.now[0] - 6 * HOUR)
        self.later(600)
        self.assertEqual(self.ta.reindexed, [[self.A], [self.B]])
        self.ta.run_reindex()
        self.later(600)
        self.assertEqual(self.left(), [])

    def test_restarting_tubearchivist_empties_its_queue(self):
        self.due(self.A)
        self.ta.reindex_auto = False
        self.reindex.run_once()
        self.ta.restart()
        self.ta.reindex_auto = True
        self.download(self.B, self.now[0] - 6 * HOUR)
        self.later(600)
        self.assertEqual(self.ta.reindexed[1], [self.B, self.A])
        self.later(600)
        self.assertEqual(self.left(), [])

    def test_marked_as_removed_stays_a_week(self):
        self.due(self.A)
        self.ta.reindex_stops = {self.A: "inactive"}
        self.reindex.run_once()
        self.later(6 * 24 * HOUR)
        self.assertEqual(self.left(), [self.A])
        self.later(24 * HOUR)
        self.assertEqual((self.left(), self.reindex.on_the_list()["done"]), ([], 0))

    def test_marked_as_removed_by_mistake(self):
        self.due(self.A)
        self.ta.reindex_stops = {self.A: "inactive"}
        self.reindex.run_once()
        self.ta.reindex_stops = {}
        self.download(self.B, self.now[0] - 6 * HOUR)
        self.later(600)
        self.later(600)
        self.assertEqual(self.left(), [])
        self.assertTrue(self.ta.videos[self.A]["active"])

    def test_deleted_from_tubearchivist(self):
        self.due(self.A)
        self.ta.reindex_auto = False
        self.reindex.run_once()
        del self.ta.videos[self.A]
        self.later(600)
        self.assertEqual(self.left(), [])

    def test_one_that_breaks_the_task_doesnt_keep_the_rest(self):
        ids = [f"p{n:010d}" for n in range(4)]
        self.reindex.set(None, "23:30")
        for video_id in ids:
            self.download(video_id, at(17, 20))
        self.ta.reindex_stops = {ids[0]: "ffprobe error"}
        for day in range(40):
            self.now[0] = at(17, 23, 31) + day * 24 * HOUR
            self.reindex.run_once()
        self.assertEqual(self.left(), [ids[0]])

    def test_downloaded_again(self):
        self.due(self.A)
        self.reindex.run_once()
        self.later(600)
        self.download(self.A, at(18, 1))
        self.now[0] = at(18, 8)
        self.reindex.run_once()
        self.assertEqual(self.asked(), [self.A, self.A])

    def test_turned_off_the_list_is_emptied(self):
        self.due(self.A)
        self.ta.reindex_stops = {self.A: BOT}
        self.reindex.run_once()
        self.reindex.set(None, None)
        self.assertEqual(self.left(), [])

    def test_from_0_28(self):
        """What was asked before was never checked: only what wasn't reindexed stays."""
        self.reindex.set(6, None)
        for video_id, reindexed in ((self.A, True), (self.B, False)):
            self.download(video_id, at(16, 1))
            self.db.execute("INSERT INTO reindex_asked VALUES(?, 'after', ?)", (video_id, at(16, 8)))
            if reindexed:
                self.ta.videos[video_id]["vid_last_refresh"] = datetime.datetime.fromtimestamp(
                    at(16, 9), datetime.timezone.utc).isoformat()
        self.db.execute("DELETE FROM meta WHERE key='reindex_listed'")
        self.reindex.take_over()
        self.reindex.run_once()
        self.assertEqual((self.left(), self.asked()), ([self.B], []))

    def test_from_0_29(self):
        self.reindex.set(6, None)
        self.db.execute("CREATE TABLE reindex_jobs (youtube_id TEXT PRIMARY KEY, state TEXT, refresh TEXT, "
                        "tries INTEGER, asks INTEGER, asked REAL, task_id TEXT, next REAL, added REAL, updated REAL, "
                        "note TEXT)")
        for video_id, state, asks in ((self.A, "waiting", 2), (self.B, "done", 1), (self.C, "unreadable", 4)):
            self.db.execute("INSERT INTO reindex_jobs(youtube_id, state, tries, asks, asked, next, added, updated) "
                            "VALUES(?, ?, 0, ?, ?, 0, ?, 0)", (video_id, state, asks, self.now[0], self.now[0]))
        self.db.set_meta("reindex_hold", "{}")
        self.db.execute("DELETE FROM meta WHERE key='reindex_listed'")
        self.reindex.take_over()
        self.assertEqual(self.left(), [self.A])
        self.assertIsNone(self.db.get_meta("reindex_hold"))
        self.reindex.take_over()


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
            self.db.execute("INSERT INTO reindex_list(youtube_id, asks, asked, added) VALUES('aaaaaaaaaaa', 1, ?, ?)",
                            (now, now))
            _, _, page = browser.get("/settings")
            self.assertIn("Still on the list: <b>1</b>", page)
            self.assertIn("<li>aaaaaaaaaaa (asked just now)</li>", page)
        finally:
            watcher.stop()
            server.shutdown()
            server.server_close()
            yt.stop()


if __name__ == "__main__":
    unittest.main()
