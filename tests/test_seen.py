"""Seen videos: which videos' pages were opened on any device, and each channel's unseen count."""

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
from media_coordinator.events import Events  # noqa: E402
from media_coordinator.seen import Seen  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from tests.fakes import FakeTA, FakeYouTube  # noqa: E402
from tests.test_watcher import CH_A, make_config  # noqa: E402

START = 1_800_000_000.0


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.ta = FakeTA(page_size=3).start()
        self.stopping = threading.Event()
        self.now = [START]
        self.events = Events(self.db, clock=lambda: self.now[0])
        self.seen = Seen(self.db, self.events, TubeArchivist(self.ta.url, "secret-token"), self.stopping,
                         clock=lambda: self.now[0])

    def tearDown(self):
        self.stopping.set()
        self.ta.stop()
        self.db.close()
        self.tmp.cleanup()

    def told(self):
        return [e for e in self.events.after(0, 100) if e["type"] == "seen_changed"]


class SeenTest(Fixture):
    def test_older_downloads_count_as_seen_and_new_ones_dont(self):
        self.ta.add_video("old00000001", downloaded=int(START - 100), channel_id="UCa")
        self.ta.add_video("new00000001", downloaded=int(START + 100), channel_id="UCa")
        self.ta.add_video("new00000002", downloaded=int(START + 200), channel_id="UCa")
        self.ta.add_video("new00000003", downloaded=int(START + 300), channel_id="UCb")
        self.seen.read()
        answer = self.seen.channels()
        self.assertEqual(answer["channels"], [{"channel_id": "UCa", "unseen": 2}, {"channel_id": "UCb", "unseen": 1}])
        self.assertEqual(answer["unseen"], 3)
        self.assertEqual(self.told(), [])            # the first read tells nothing
        self.assertEqual(self.seen.which(["old00000001", "new00000001", "notthere001"]),
                         {"seen": ["old00000001", "notthere001"], "unseen": ["new00000001"]})

    def test_opening_a_page_marks_it_for_every_device(self):
        self.ta.add_video("new00000001", downloaded=int(START + 100), channel_id="UCa")
        self.ta.add_video("new00000002", downloaded=int(START + 200), channel_id="UCa")
        self.seen.read()
        self.assertEqual(self.seen.opened(["new00000001", "new00000001"], "Pixel"), {"new": 1})
        self.assertEqual(self.seen.opened(["new00000001"], "Desktop"), {"new": 0})   # twice is fine
        told = self.told()
        self.assertEqual(len(told), 1)
        self.assertEqual(told[0]["data"], {"youtube_ids": ["new00000001"], "device": "Pixel",
                                           "channels": [{"channel_id": "UCa", "unseen": 1}]})
        self.seen.opened(["old00000009"], "Pixel")    # not a new download: nothing changes, nothing told
        self.assertEqual(len(self.told()), 1)

    def test_new_and_deleted_downloads_change_counts(self):
        self.ta.add_video("new00000001", downloaded=int(START + 100), channel_id="UCa")
        self.seen.read()
        self.ta.add_video("new00000002", downloaded=int(START + 200), channel_id="UCa")
        self.seen.read()
        self.assertEqual(self.told()[-1]["data"]["channels"], [{"channel_id": "UCa", "unseen": 2}])
        del self.ta.videos["new00000001"]
        self.seen.read()
        self.assertEqual(self.seen.channels()["channels"], [{"channel_id": "UCa", "unseen": 1}])

    def test_marking_everything_seen(self):
        self.ta.add_video("new00000001", downloaded=int(START + 100), channel_id="UCa")
        self.now[0] = START + 1000
        self.seen.read()
        self.seen.mark_all()
        self.assertEqual(self.seen.channels()["channels"], [])
        self.assertEqual(self.told()[-1]["data"]["channels"], [{"channel_id": "UCa", "unseen": 0}])
        self.seen.read()
        self.assertEqual(self.seen.channels()["channels"], [])

    def test_marking_a_new_download_unseen_again(self):
        self.ta.add_video("new00000001", downloaded=int(START + 100), channel_id="UCa")
        self.seen.read()
        self.seen.opened(["new00000001"], "Pixel")
        self.assertEqual(self.seen.channels()["channels"], [])
        self.assertEqual(self.seen.unseen_again(["new00000001", "new00000001"], "Desktop"), {"changed": 1})
        self.assertEqual(self.seen.unseen_again(["new00000001"], "Desktop"), {"changed": 0})   # already unseen
        self.assertEqual(self.seen.channels()["channels"], [{"channel_id": "UCa", "unseen": 1}])
        self.assertEqual(self.told()[-1]["data"], {"youtube_ids": ["new00000001"], "device": "Desktop",
                                                   "channels": [{"channel_id": "UCa", "unseen": 1}]})
        self.assertEqual(self.seen.opened(["new00000001"], "Pixel"), {"new": 1})   # opened anew: seen again
        self.assertEqual(self.seen.channels()["channels"], [])

    def test_marking_an_older_video_unseen(self):
        self.ta.add_video("old00000001", downloaded=int(START - 100), channel_id="UCb")
        self.seen.read()
        self.assertEqual(self.seen.unseen_again(["old00000001", "notthere001"], "Pixel"), {"changed": 1})
        self.assertEqual(self.seen.channels()["channels"], [{"channel_id": "UCb", "unseen": 1}])
        self.assertEqual(self.seen.which(["old00000001"]), {"seen": [], "unseen": ["old00000001"]})
        self.seen.read()                                     # kept across reads while TubeArchivist has it
        self.assertEqual(self.seen.channels()["unseen"], 1)
        self.assertEqual(self.seen.opened(["old00000001"], "Pixel"), {"new": 1})
        self.assertEqual(self.told()[-1]["data"]["channels"], [{"channel_id": "UCb", "unseen": 0}])
        self.assertEqual(self.seen.channels()["channels"], [])
        # marked again, then deleted from TubeArchivist: dropped at the next read
        self.seen.unseen_again(["old00000001"], "Pixel")
        del self.ta.videos["old00000001"]
        self.seen.read()
        self.assertEqual(self.seen.channels()["channels"], [])

    def test_mark_everything_seen_clears_unseen_marks(self):
        self.ta.add_video("old00000001", downloaded=int(START - 100), channel_id="UCb")
        self.seen.unseen_again(["old00000001"], "Pixel")
        self.now[0] = START + 10
        self.seen.mark_all()
        self.assertEqual(self.seen.channels()["channels"], [])

    def test_a_download_tubearchivist_made_itself_is_noticed(self):
        self.ta.add_video("new00000001", downloaded=int(START + 100), channel_id="UCa")
        self.assertFalse(self.seen.newest_changed())       # the first look only notes it
        self.assertFalse(self.seen.newest_changed())
        self.ta.add_video("new00000002", downloaded=int(START + 200), channel_id="UCa")
        self.assertTrue(self.seen.newest_changed())
        self.assertFalse(self.seen.newest_changed())
        del self.ta.videos["new00000002"]                  # the newest deleted: a change too
        self.assertTrue(self.seen.newest_changed())

    def test_the_minutes_look_reads_new_downloads_alone(self):
        """0.18.1: a new download is read alone; a whole read only when the total doesn't add up."""
        for i in range(7):
            self.ta.add_video(f"new0000000{i}", downloaded=int(START + 100 + i), channel_id="UCa")
        self.seen.follow()                                   # first look: a whole read
        self.assertEqual(self.seen.channels()["unseen"], 7)
        asked = len(self.ta.requests)
        self.seen.follow()                                   # nothing changed: one request
        self.assertEqual(len(self.ta.requests) - asked, 1)
        self.ta.add_video("new00000009", downloaded=int(START + 500), channel_id="UCb")
        asked = len(self.ta.requests)
        self.seen.follow()                                   # the look, and one page of what's new
        self.assertEqual(len(self.ta.requests) - asked, 2)
        self.assertEqual(self.seen.channels()["unseen"], 8)
        del self.ta.videos["new00000002"]                    # a deletion: the total is off, so a whole read
        self.seen.follow()
        self.assertEqual(self.seen.channels()["unseen"], 7)
        self.ta.add_video("new0000000x", downloaded=int(START + 600), channel_id="UCb")
        del self.ta.videos["new00000003"]                    # one new and one gone in the same minute
        self.seen.follow()
        self.assertEqual(self.seen.channels()["channels"], [{"channel_id": "UCa", "unseen": 5},
                                                            {"channel_id": "UCb", "unseen": 2}])

    def test_unseen_again_asks_tubearchivist_only_about_youtube_ids(self):
        asked = len(self.ta.requests)
        self.assertEqual(self.seen.unseen_again(["not a video id", "x" * 64], "Pixel"), {"changed": 0})
        self.assertEqual(len(self.ta.requests), asked)

    def test_the_start_is_kept_across_restarts(self):
        again = Seen(self.db, self.events, self.seen.ta, self.stopping, clock=lambda: START + 5000)
        self.assertEqual(again.since(), START)


class ApiTest(Fixture):
    def setUp(self):
        super().setUp()
        self.yt = FakeYouTube().start()
        self.ta.add_channel(CH_A, "Alpha")
        self.yt.set_feed(CH_A, "all", [])
        cfg = make_config(self.ta.url, self.yt.url, self.tmp.name)
        auth = Auth(cfg, self.db)
        self.watcher = Watcher(cfg, self.db, ta=TubeArchivist(cfg.ta_url, auth.token))
        self.watcher.last_loop = time.time() + 10 ** 9
        self.devices = Devices(self.db)
        services = web.Services(Connections(self.db), seen=self.seen)
        self.server = web.make_server(cfg, self.db, self.watcher, auth, self.devices, services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        _, self.token = self.devices.create("Phone", "app")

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

    def raw(self, request: bytes) -> bytes:
        import socket
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(request)
            sock.shutdown(socket.SHUT_WR)
            out = b""
            while chunk := sock.recv(65536):
                out += chunk
        return out

    def test_bad_form_bodies_are_answered_at_once(self):
        """0.18.1: a negative length read nothing, and a huge chunk isn't read into memory."""
        answer = self.raw(b"POST /login HTTP/1.1\r\nHost: x\r\nContent-Length: -1\r\n\r\npassword=a")
        self.assertTrue(answer.startswith(b"HTTP/1."))
        answer = self.raw(b"POST /login HTTP/1.1\r\nHost: x\r\nContent-Length: nope\r\n\r\n")
        self.assertTrue(answer.startswith(b"HTTP/1."))
        answer = self.raw(b"POST /login HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
                          b"7fffffff\r\npassword=a")
        self.assertTrue(answer.startswith(b"HTTP/1."))

    def test_the_calls(self):
        self.ta.add_video("new00000001", downloaded=int(START + 100), channel_id="UCa")
        self.ta.add_video("new00000002", downloaded=int(START + 200), channel_id="UCa")
        self.seen.read()
        _, ping = self.call("GET", "/api/ping")
        self.assertIn("seen_videos", ping["features"])
        self.assertIn("seen_unmark", ping["features"])
        self.assertEqual(self.call("POST", "/api/seen", {"youtube_ids": ["new00000001"]}), (200, {"new": 1}))
        self.assertEqual(self.call("POST", "/api/seen", {"youtube_ids": "x"})[0], 400)
        status, answer = self.call("GET", "/api/seen/channels")
        self.assertEqual(answer["channels"], [{"channel_id": "UCa", "unseen": 1}])
        self.assertTrue(answer["since"].startswith("2027-01-15"))
        status, answer = self.call("GET", "/api/seen?youtube_ids=new00000001,new00000002")
        self.assertEqual(answer, {"seen": ["new00000001"], "unseen": ["new00000002"]})
        self.assertEqual(self.call("POST", "/api/seen/unseen", {"youtube_ids": ["new00000001"]}), (200, {"changed": 1}))
        self.assertEqual(self.call("GET", "/api/seen?youtube_ids=new00000001")[1]["unseen"], ["new00000001"])
        self.call("POST", "/api/seen", {"youtube_ids": ["new00000001"]})
        panel = self.server.RequestHandlerClass.page.seen_panel()
        self.assertIn("1 unseen video in 1 channel, 1 video opened on a device", panel)
        self.assertIn("Mark everything seen", panel)


if __name__ == "__main__":
    unittest.main()
