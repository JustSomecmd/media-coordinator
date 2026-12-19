"""0.14.0: channels whose subscriber count drops to 0 at a reindex, and the bar's background work."""

import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator.activity import Activity  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.subscribers import SubscriberWatch  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from tests.fakes import FakeTA  # noqa: E402


class SubscribersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "c.db"))
        self.ta = FakeTA().start()
        self.ta.add_channel("UCbig", "Big")
        self.ta.add_channel("UCsmall", "Small")
        self.channel("UCbig")["channel_subs"] = 250_000
        self.channel("UCsmall")["channel_subs"] = 9_000
        self.now = [1_900_000_000.0]
        self.watch = SubscriberWatch(self.db, TubeArchivist(self.ta.url, "secret-token"), threading.Event(),
                                     clock=lambda: self.now[0])
        self.activity = Activity()
        self.watch.activity = self.activity

    def tearDown(self):
        self.ta.stop()
        self.db.close()
        self.tmp.cleanup()

    def channel(self, channel_id):
        return next(c for c in self.ta.channels if c["channel_id"] == channel_id)

    def reindexed(self, channel_id, subs, when):
        self.channel(channel_id)["channel_subs"] = subs
        self.channel(channel_id)["channel_last_refresh"] = when

    def test_drop_retried_until_a_count(self):
        self.watch.check()
        self.reindexed("UCbig", 0, "2026-12-19T10:00:00+00:00")
        self.reindexed("UCsmall", 0, "2026-12-19T10:00:00+00:00")   # under 10,000: left alone
        self.watch.check()
        self.assertEqual(self.ta.reindexed_channels, [["UCbig"]])
        self.now[0] += 900
        self.watch.check()                                          # not reindexed yet: waits
        self.assertEqual(len(self.ta.reindexed_channels), 1)
        self.reindexed("UCbig", 0, "2026-12-19T10:20:00+00:00")     # reindexed, still 0: again
        self.watch.check()
        self.assertEqual(len(self.ta.reindexed_channels), 2)
        self.reindexed("UCbig", 251_000, "2026-12-19T10:40:00+00:00")
        self.watch.check()
        retry = self.watch.retries()[0]
        self.assertEqual((retry["state"], retry["tries"], retry["after"], retry["before"]), ("fixed", 2, 251_000, 250_000))
        self.assertEqual(self.activity.snapshot()["recent"], [])     # the read isn't worth a line

    def test_gives_up_after_the_set_tries(self):
        self.watch.set_tries(2)
        self.watch.check()
        for n, when in enumerate(("10:00", "10:20", "10:40")):
            self.reindexed("UCbig", 0, f"2026-12-19T{when}:00+00:00")
            self.watch.check()
        retry = self.watch.retries()[0]
        self.assertEqual((retry["state"], retry["tries"]), ("gave_up", 2))
        self.assertEqual(len(self.ta.reindexed_channels), 2)
        self.watch.check()                                          # and not again
        self.assertEqual(len(self.ta.reindexed_channels), 2)

    def test_a_try_that_never_happens_counts(self):
        self.watch.check()
        self.reindexed("UCbig", 0, "2026-12-19T10:00:00+00:00")
        self.watch.check()
        self.now[0] += 7 * 3600
        self.watch.check()
        self.assertEqual(len(self.ta.reindexed_channels), 2)

    def test_zero_turns_it_off(self):
        self.watch.set_tries(0)
        self.watch.check()
        self.reindexed("UCbig", 0, "2026-12-19T10:00:00+00:00")
        self.watch.check()
        self.assertEqual(self.ta.reindexed_channels, [])
        with self.assertRaises(ValueError):
            self.watch.set_tries(21)


class ActivityTest(unittest.TestCase):
    def test_running_and_recent(self):
        told = []
        activity = Activity(notify=lambda: told.append(1), clock=lambda: 100.0)
        with activity.task("sizes", "Adding up", result="Added up"):
            activity.update("sizes", done=5, total=20)
            self.assertEqual(activity.snapshot()["running"][0]["done"], 5)
        self.assertEqual(activity.snapshot()["recent"][0]["text"], "Added up")
        with self.assertRaises(RuntimeError):
            with activity.task("x", "Failing"):
                raise RuntimeError("no")
        self.assertEqual(activity.snapshot()["recent"][0]["error"], "Failing: no")
        self.assertEqual(activity.snapshot()["running"], [])
        self.assertGreaterEqual(len(told), 4)


if __name__ == "__main__":
    unittest.main()
