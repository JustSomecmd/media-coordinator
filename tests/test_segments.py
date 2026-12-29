"""Segments marked by hand (0.36.0)."""

import os
import sqlite3
import unittest

from media_coordinator.__main__ import connect_segments
from media_coordinator.db import DB
from media_coordinator.segments import Segments
from tests.test_topics import Fixture, vid

ONE, TWO = "1b4e28ba-2fa1-11d2-883f-0016d3cca427", "6fa459ea-ee8a-3ca4-894e-db77e160355e"
DAY = 86400.0
MARK = {"start": 252.0, "end": 311.5, "category": "sponsor"}


class SegmentsTest(Fixture):
    def setUp(self):
        super().setUp()
        self.segments = self.services.segments = connect_segments(self.db, self.events, self.lists)
        self.segments.clock = lambda: self.now[0]
        self.video = vid("saw1")
        self.after = self.events.last_id()

    def put(self, body=MARK, segment=ONE, video=None, expect=200):
        return self.call("PUT", f"/api/segments/{video or self.video}/{segment}", body, expect=expect)

    def get(self, video=None):
        got = self.call("GET", f"/api/segments/{video or self.video}")
        self.assertEqual(got["youtube_id"], video or self.video)
        return got["segments"]

    def told(self):
        return [e["data"] for e in self.events.after(self.after, 200) if e["type"] == "segments_changed"]

    def test_made_changed_and_deleted(self):
        self.assertIn("segments", self.call("GET", "/api/ping")["features"])
        self.assertEqual(self.get(), [])
        self.now[0] = 1798561800.0
        made = self.put()
        self.assertEqual(made, {"id": ONE, "start": 252.0, "end": 311.5, "category": "sponsor", "device": "Pixel",
                                "changed": "2026-12-29T16:30:00+00:00"})
        self.put({"start": 10, "end": 311.25, "category": "intro"}, TWO)            # they may overlap
        self.assertEqual([s["id"] for s in self.get()], [TWO, ONE])
        self.now[0] += 60
        self.assertEqual(self.put(), made)                                          # sent twice
        self.assertEqual(self.told(), [{"youtube_id": self.video, "device": "Pixel"}] * 2)
        changed = self.put({"start": 5.1234, "end": 9, "category": "filler"})
        self.assertEqual((changed["start"], changed["changed"]), (5.123, "2026-12-29T16:31:00+00:00"))
        self.assertEqual([s["id"] for s in self.get()], [ONE, TWO])
        self.assertEqual(self.call("DELETE", f"/api/segments/{self.video}/{ONE}"), {"deleted": True})
        self.assertEqual(self.call("DELETE", f"/api/segments/{self.video}/{ONE}", expect=404)["code"], "not_found")
        self.assertEqual((len(self.get()), len(self.told())), (1, 4))

    def test_what_it_wont_take(self):
        for change in ({"category": "chapter"}, {"category": None}, {"category": []}, {"start": -1}, {"start": "1"},
                       {"start": True}, {"end": 252.999}, {"end": None}, {"end": float("nan")}, {"end": float("inf")},
                       {"end": 10 ** 400}):
            self.assertEqual(self.put({**MARK, **change}, expect=400)["code"], "bad_request", change)
        self.assertEqual(self.put([], expect=400)["code"], "bad_request")
        self.put(video="short", expect=404)
        self.put(segment="a.b", expect=404)
        self.assertEqual((self.get(), self.told()), ([], []))
        self.put({"start": 0.1, "end": 1.1, "category": "outro"})                   # a second, whatever floats make of it

    def test_at_most_100(self):
        for n in range(100):
            self.put({**MARK, "start": n}, f"s{n}")
        self.assertEqual(self.put(expect=409)["code"], "too_many")
        self.put({**MARK, "category": "outro"}, "s5")                               # one that's there can change
        self.put(video=vid("saw2"))

    def test_many_videos_at_once(self):
        other, none = vid("saw2"), vid("big1")
        self.put()
        self.put(video=other)
        got = self.call("GET", f"/api/segments?youtube_ids={other},{none},{self.video},{other}")["videos"]
        self.assertEqual([v["youtube_id"] for v in got], [other, self.video])
        self.assertEqual(got[1]["segments"], self.get())
        for asked in ("", "?youtube_ids=", "?youtube_ids=no.good", "?youtube_ids=" + ",".join(f"v{n:010d}" for n in range(101))):
            self.assertEqual(self.call("GET", "/api/segments" + asked, expect=400)["code"], "bad_request")
        self.call("GET", "/api/segments?youtube_ids=" + ",".join(f"v{n:010d}" for n in range(100)))

    def test_only_an_apps_token(self):
        self.token = self.devices.create("reader", "feeds")[1]
        self.put(expect=403)
        self.call("GET", f"/api/segments/{self.video}", expect=403)
        self.call("DELETE", f"/api/segments/{self.video}/{ONE}", expect=403)

    def test_30_days_after_the_video_is_deleted(self):
        coming = "Coming00001"
        self.put()
        self.put(video=coming)                                                      # TubeArchivist hasn't got it yet
        kept = self.ta.videos.pop(self.video)
        self.lists.read_sizes()
        self.now[0] += 29 * DAY
        self.lists.read_sizes()
        self.assertEqual(len(self.get()), 1)
        self.ta.videos[self.video] = kept                                           # downloaded again
        self.lists.read_sizes()
        self.now[0] += 40 * DAY
        self.lists.read_sizes()
        self.assertEqual(len(self.get()), 1)
        del self.ta.videos[self.video]
        self.lists.read_sizes()
        self.now[0] += 31 * DAY
        self.lists.read_sizes()
        self.assertEqual((self.get(), len(self.get(coming))), ([], 1))
        self.now[0] += 300 * DAY
        self.lists.read_sizes()
        self.assertEqual(self.get(coming), [])

    def test_in_the_backup(self):
        self.put()
        path = os.path.join(self.tmp.name, "copy.db")
        copy = sqlite3.connect(path)
        self.db.connect().backup(copy)
        copy.close()
        db = DB(path)
        self.assertEqual(Segments(db, self.events).of([self.video])[self.video], self.get())
        db.close()


if __name__ == "__main__":
    unittest.main()
