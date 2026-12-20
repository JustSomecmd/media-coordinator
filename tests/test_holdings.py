"""Phase 6: what each device holds, and word for the devices holding a copy that changed."""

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
from media_coordinator.archiver import Archiver, ArchiverLink  # noqa: E402
from media_coordinator.auth import Auth  # noqa: E402
from media_coordinator.connections import Connections  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.devices import Devices  # noqa: E402
from media_coordinator.events import Events  # noqa: E402
from media_coordinator.holdings import Holdings, HoldingsError  # noqa: E402
from media_coordinator.links import LinkIndex  # noqa: E402
from media_coordinator.push import Pusher, Registrations  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from tests.fakes import FakeArchiver, FakeTA, FakeYouTube  # noqa: E402
from tests.test_watcher import CH_A, Browser, make_config  # noqa: E402

YT = "JRWI136ytAA"


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.events = Events(self.db)
        self.devices = Devices(self.db)
        LinkIndex(self.db)                                   # the jrwi_posts table
        self.stopping = threading.Event()
        self.holdings = Holdings(self.db, self.events, self.devices, self.stopping)
        self.phone, _ = self.devices.create("Pixel", "app")
        self.desktop, _ = self.devices.create("Desktop", "app")
        self.db.execute("INSERT INTO jrwi_posts(post_id, item_id, version, youtube_id, archived, handed_over) "
                        "VALUES(300, 300, 'video', ?, 0, 1)", (YT,))
        self.db.execute("INSERT INTO jrwi_posts(post_id, item_id, version, youtube_id, archived, handed_over) "
                        "VALUES(298, 300, 'audio', NULL, 0, 0)")

    def tearDown(self):
        self.stopping.set()
        self.db.close()
        self.tmp.cleanup()

    def mine(self, device_id, kind):
        return [e for e in self.events.after(0, 500, device_id) if e["type"] == kind]


class ListTest(Fixture):
    def test_a_device_replaces_its_list(self):
        answer = self.holdings.put(self.phone, {"jrwi": [{"item_id": 300, "post_id": 300, "kind": "video"},
                                                         {"item_id": 300, "post_id": 298, "kind": "audio"}],
                                                "youtube_ids": [YT], "jellyfin_ids": ["8F2C-AA"]})
        self.assertEqual(len(answer["jrwi"]), 2)
        self.assertEqual(answer["jellyfin_ids"], ["8f2caa"])
        self.assertIsNotNone(answer["updated"])
        answer = self.holdings.put(self.phone, {"youtube_ids": ["other000001"]})
        self.assertEqual((answer["jrwi"], answer["youtube_ids"]), ([], ["other000001"]))
        self.assertEqual(self.holdings.counts()[self.phone]["youtube"], 1)

    def test_refused(self):
        for body in ([], {"jrwi": [{"item_id": "300", "kind": "video"}]}, {"jrwi": [{"item_id": 3, "kind": "film"}]},
                     {"youtube_ids": "abc"}, {"jellyfin_ids": [7]}):
            with self.assertRaises(HoldingsError, msg=str(body)):
                self.holdings.put(self.phone, body)

    def test_others(self):
        self.holdings.put(self.phone, {"jrwi": [{"item_id": 300, "post_id": 298, "kind": "audio"}], "youtube_ids": [YT]})
        self.holdings.put(self.desktop, {"jrwi": [{"item_id": 300, "post_id": 300, "kind": "video"},
                                                  {"item_id": 300, "post_id": 298, "kind": "audio"}]})
        answer = self.holdings.others(self.phone, [YT], [], [300])
        self.assertEqual(answer[0], {"for": {"youtube_id": YT}, "devices": []})
        self.assertEqual([(d["device"], d["kinds"]) for d in answer[1]["devices"]], [("Desktop", ["audio", "video"])])
        self.assertEqual(self.holdings.others(self.desktop, [YT])[0]["devices"][0]["device"], "Pixel")
        self.devices.revoke(self.desktop)
        self.assertEqual(self.holdings.others(self.phone, [], [], [300])[0]["devices"], [])


class EventsTest(Fixture):
    def test_hand_over_goes_to_the_devices_holding_the_video(self):
        self.holdings.put(self.phone, {"jrwi": [{"item_id": 300, "post_id": 300, "kind": "video"}]})
        self.holdings.put(self.desktop, {"jrwi": [{"item_id": 300, "post_id": 298, "kind": "audio"}]})
        self.holdings.archiver_event({"id": 9, "type": "video_handed_over", "post_id": 300, "title": "Through the Fire",
                                      "message": f"The archived video was deleted: TubeArchivist has it from YouTube ({YT})"})
        told = self.mine(self.phone, "held_video_handed_over")
        self.assertEqual(told[0]["data"], {"item_id": 300, "post_id": 300, "youtube_id": YT,
                                           "title": "Through the Fire", "archiver_event": 9})
        self.assertEqual(self.mine(self.desktop, "held_video_handed_over"), [])   # holds the audio only
        self.assertEqual(len([e for e in self.events.after(0, 50) if e["type"] == "held_video_handed_over"]), 1)

    def test_transcripts_gathered_per_device(self):
        self.holdings.put(self.phone, {"jrwi": [{"item_id": i, "post_id": i, "kind": "audio"} for i in range(1, 121)]})
        for i in range(1, 121):
            self.holdings.archiver_event({"id": i, "type": "transcript_changed", "post_id": i,
                                          "data": {"item_id": i, "why": "timed", "aligned": True}})
        self.holdings.archiver_event({"id": 999, "type": "transcript_changed", "post_id": 500,
                                      "data": {"item_id": 500, "why": "read"}})        # held by no one
        self.assertEqual(self.mine(self.phone, "held_transcript_changed"), [])          # gathered for a minute
        self.holdings.send_gathered()
        told = self.mine(self.phone, "held_transcript_changed")
        self.assertEqual([len(e["data"]["item_ids"]) for e in told], [50, 50, 20])
        self.assertEqual(told[0]["data"]["items"][0], {"item_id": 1, "why": "timed", "aligned": True})
        self.assertTrue(all(len(json.dumps(e)) < 3900 for e in told))
        self.assertEqual(self.mine(self.desktop, "held_transcript_changed"), [])

    def test_the_gathering_thread_sends(self):
        self.holdings.put(self.phone, {"jrwi": [{"item_id": 7, "kind": "audio"}]})
        import media_coordinator.holdings as module
        old = module.TRANSCRIPT_GATHER
        module.TRANSCRIPT_GATHER = 0.2
        try:
            self.holdings.start()
            self.holdings.archiver_event({"id": 1, "type": "transcript_changed", "post_id": 7, "data": {"item_id": 7}})
            deadline = time.time() + 5
            while not self.mine(self.phone, "held_transcript_changed") and time.time() < deadline:
                time.sleep(0.05)
        finally:
            module.TRANSCRIPT_GATHER = old
        self.assertEqual(self.mine(self.phone, "held_transcript_changed")[0]["data"]["item_ids"], [7])

    def test_from_the_archivers_events(self):
        archiver = FakeArchiver(features=["event_ids"]).start()
        try:
            connections = Connections(self.db)
            connections.set_archiver(archiver.url, "arch-token")
            link = ArchiverLink(connections, self.events, self.stopping)
            link.on_held = self.holdings.archiver_event
            link.state["features"] = ["event_ids"]
            client = Archiver(archiver.url, "arch-token")
            link.follow_events(client)                       # the first time: history isn't news
            self.holdings.put(self.phone, {"jrwi": [{"item_id": 300, "post_id": 300, "kind": "video"}]})
            archiver.events = [{"id": 5, "type": "video_handed_over", "post_id": 300, "title": "T",
                                "message": f"... from YouTube ({YT})", "data": None}]
            link.follow_events(client)
            self.assertEqual(self.mine(self.phone, "held_video_handed_over")[0]["data"]["youtube_id"], YT)
        finally:
            archiver.stop()

    def test_pushed_to_that_device_only(self):
        pusher = Pusher(Registrations(self.db), self.events, self.stopping)
        for device_id in (self.phone, self.desktop):
            self.db.execute("INSERT INTO push(device_id, endpoint, p256dh, auth, types, created) VALUES(?, ?, ?, ?, ?, ?)",
                            (device_id, f"https://push.example.test/{device_id}", "k", "a",
                             json.dumps(["held_video_handed_over"]), time.time()))
        self.holdings.put(self.phone, {"jrwi": [{"item_id": 300, "post_id": 300, "kind": "video"}]})
        self.holdings.archiver_event({"id": 9, "type": "video_handed_over", "post_id": 300, "message": f"({YT})"})
        queued = []
        while not pusher.outbox.empty():
            queued.append(pusher.outbox.get_nowait())
        self.assertEqual([device for device, _ in queued], [self.phone])
        self.assertNotIn("to_device", queued[0][1])


class ApiTest(Fixture):
    password = "correct horse"

    def setUp(self):
        super().setUp()
        self.ta = FakeTA().start()
        self.yt = FakeYouTube().start()
        self.ta.add_channel(CH_A, "Alpha")
        self.yt.set_feed(CH_A, "all", [])
        cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, ta_token=None)
        auth = Auth(cfg, self.db)
        self.watcher = Watcher(cfg, self.db, ta=TubeArchivist(cfg.ta_url, auth.token))
        self.watcher.last_loop = time.time() + 10 ** 9
        services = web.Services(Connections(self.db), holdings=self.holdings)
        self.server = web.make_server(cfg, self.db, self.watcher, auth, self.devices, services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.browser = Browser(self.port)
        self.phone, self.token = self.devices.create("Phone 2", "app")
        self.desktop_id, self.desktop_token = self.devices.create("Desktop 2", "app")

    def tearDown(self):
        self.watcher.stop()
        self.server.shutdown()
        self.server.server_close()
        self.ta.stop()
        self.yt.stop()
        super().tearDown()

    def call(self, method, path, body=None, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request(method, path, body=json.dumps(body) if body is not None else None,
                     headers={"Authorization": f"Bearer {token or self.token}"})
        response = conn.getresponse()
        answer = json.loads(response.read() or b"null")
        conn.close()
        return response.status, answer

    def test_the_calls(self):
        _, ping = self.call("GET", "/api/ping")
        self.assertEqual(ping["contract"], "0.13")
        self.assertIn("holdings", ping["features"])
        status, answer = self.call("PUT", "/api/holdings", {"jrwi": [{"item_id": 300, "post_id": 300, "kind": "video"}],
                                                            "youtube_ids": [YT]})
        self.assertEqual((status, answer["youtube_ids"]), (200, [YT]))
        self.assertEqual(self.call("GET", "/api/holdings")[1]["jrwi"][0]["item_id"], 300)
        self.assertEqual(self.call("PUT", "/api/holdings", {"jrwi": "x"})[0], 400)
        status, answer = self.call("GET", f"/api/holdings/others?youtube_id={YT}&jrwi_item=300", token=self.desktop_token)
        self.assertEqual([h["devices"][0]["device"] for h in answer["holdings"]], ["Phone 2", "Phone 2"])
        status, answer = self.call("POST", "/api/holdings/others", {"jrwi_items": [300]}, token=self.desktop_token)
        self.assertEqual(answer["holdings"][0]["devices"][0]["kinds"], ["video"])
        # an event for the phone alone isn't in the desktop's events
        self.holdings.archiver_event({"id": 9, "type": "video_handed_over", "post_id": 300, "message": f"({YT})"})
        mine = [e["type"] for e in self.call("GET", "/api/events?after=0")[1]["events"]]
        theirs = [e["type"] for e in self.call("GET", "/api/events?after=0", token=self.desktop_token)[1]["events"]]
        self.assertIn("held_video_handed_over", mine)
        self.assertNotIn("held_video_handed_over", theirs)

    def test_the_devices_page(self):
        self.browser.post("/setup", {"password": self.password, "password2": self.password, "token": "secret-token"})
        self.call("PUT", "/api/holdings", {"youtube_ids": [YT, "other000001"]})
        _, _, page = self.browser.get("/devices")
        self.assertIn("holds 0 JRWI downloads, 2 TubeArchivist videos, 0 Jellyfin items", page)


if __name__ == "__main__":
    unittest.main()
