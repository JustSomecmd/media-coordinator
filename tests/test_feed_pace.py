"""Slower feeds once YouTube turns the feed reader away (0.34.0)."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator.db import DB  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from tests.test_watcher import make_config  # noqa: E402

POLL = 300.0      # make_config's 5 minutes


class PaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.now = [1_800_000_000.0]
        self.watcher = self.start()
        for n in range(40):
            self.db.execute("INSERT INTO channels(channel_id, name, subscribed, first_seen, updated) VALUES(?, ?, 1, 0, 0)",
                            (f"UC{n}", f"Chan {n}"))
            self.db.execute("INSERT INTO feeds(channel_id, kind, next_poll) VALUES(?, 'all', ?)", (f"UC{n}", self.now[0]))

    def start(self):
        return Watcher(make_config("http://127.0.0.1:1", "http://127.0.0.1:1", self.tmp.name), self.db,
                       clock=lambda: self.now[0])

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def report(self, n, status=429, refused=True):
        self.watcher.report_read({"channel_id": f"UC{n}", "kind": "all", **(
            {"status": "not_modified"} if status == 304 else
            {"status": "error", "error": f"YouTube answered {status}", "refused": f"HTTP {status}" if refused else None})})

    def due(self):
        return [row["next_poll"] - self.now[0] for row in self.db.all("SELECT next_poll FROM feeds ORDER BY next_poll")]

    def test_three_in_a_row_leave_them_all_alone(self):
        for n in (0, 1, 0):
            self.report(n)
        self.assertEqual(self.due()[0], 0)
        self.report(2)
        due = self.due()
        self.assertGreaterEqual(due[0], 600)
        self.assertGreater(due[-1] - due[0], POLL)               # spread over the slower round
        self.assertLessEqual(due[-1], 600 + 2 * POLL)
        summary = self.watcher.summary()
        self.assertEqual((summary["poll_minutes"], summary["poll_slowed"]), (10, True))
        self.assertEqual(summary["feed_errors"], [("YouTube answered 429", 3)])

    def test_a_404_or_one_that_works_between_changes_nothing(self):
        for n in range(10):
            self.report(n, 404, refused=False)
        for n in (10, 11, 12, 13):
            self.report(n)
            self.report(20, 304)
        self.assertEqual((self.due()[0], self.watcher.pace.factor()), (0, 1))

    def test_longer_each_time_then_back_to_normal(self):
        holds = []
        for _ in range(6):
            for n in range(3):
                self.report(n)
            holds.append(int(self.due()[0] // 600))
            self.now[0] += self.due()[0]
        self.assertEqual([1, 2, 4, 8, 12, 12], [min(h, 12) for h in holds])
        self.assertEqual(self.watcher.pace.factor(), 4)
        self.watcher = self.start()                               # a restart doesn't forget
        self.assertEqual(self.watcher.pace.factor(), 4)
        self.report(0, 304)
        self.assertEqual(self.watcher.pace.holds, 0)
        factors = []
        for _ in range(3):
            self.now[0] += 6 * 3600
            factors.append(self.watcher.pace.factor())
        self.assertEqual(factors, [2, 1, 1])

    def test_a_new_address_ends_the_wait_but_not_all_at_once(self):
        for n in range(3):
            self.report(n)
        self.watcher.failed_feeds_again()
        due = self.due()
        self.assertLess(due[0], 200)
        self.assertLessEqual(due[-1], 2 * POLL)
        self.assertLess(sum(1 for d in due if d < 60), 20)
        self.assertEqual(self.watcher.pace.factor(), 2)           # still slower: it was too much for the last one


if __name__ == "__main__":
    unittest.main()
