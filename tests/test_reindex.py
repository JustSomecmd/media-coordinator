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
        self.reindex = Reindexer(self.db, TubeArchivist(self.ta.url, "secret-token"), self.stopping,
                                 clock=lambda: self.now[0])

    def tearDown(self):
        self.stopping.set()
        self.ta.stop()
        self.db.close()
        self.tmp.cleanup()

    def download(self, video_id: str, when: float) -> None:
        self.ta.add_video(video_id, downloaded=int(when))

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
        pages = len(self.ta.requests)
        self.now[0] = at(18, 6, 10)
        self.reindex.run_once()
        self.assertEqual(len(self.asked()), 12)              # nothing new to ask
        self.assertLess(len(self.ta.requests) - pages, 4)    # not all four pages again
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
        finally:
            watcher.stop()
            server.shutdown()
            server.server_close()
            yt.stop()


if __name__ == "__main__":
    unittest.main()
