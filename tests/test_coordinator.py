"""The coordinator's own parts: device tokens and pairing, events, the API and its stream, the feed
reader over HTTP, taking over ta-feedwatch's records, and the nightly copy."""

import http.client
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator import __main__ as main_module, web  # noqa: E402
from media_coordinator.auth import Auth  # noqa: E402
from media_coordinator.backup import backup_now  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.devices import PAIR_MAX, PAIR_SECONDS, Devices  # noqa: E402
from media_coordinator.events import KEEP_SECONDS, Events  # noqa: E402
from media_coordinator.reader import CoordinatorClient, FeedReader, LocalClient, Unauthorized  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from tests.fakes import Clock, FakeTA, FakeYouTube  # noqa: E402
from tests.test_watcher import CH_A, Browser, iso, make_config  # noqa: E402


class DevicesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.devices = Devices(self.db, self.clock)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_tokens_are_kept_only_as_hashes_and_can_be_taken_back(self):
        device_id, token = self.devices.create("  Pixel   7 ", "app")
        self.assertTrue(token.startswith("mc_"))
        self.assertGreaterEqual(len(token), 46)
        row = self.devices.verify(token, "10.0.0.2")
        self.assertEqual((row["id"], row["name"], row["kind"]), (device_id, "Pixel 7", "app"))
        self.assertNotIn(token, json.dumps([dict(r) for r in self.db.all("SELECT * FROM devices")]))
        self.assertIsNone(self.devices.verify(token + "x"))
        self.assertIsNone(self.devices.verify("not-a-token"))
        self.assertTrue(self.devices.revoke(device_id))
        self.assertIsNone(self.devices.verify(token))
        self.assertFalse(self.devices.revoke(device_id))
        with self.assertRaises(ValueError):
            self.devices.create("x", "admin")

    def test_pairing(self):
        request, code, expires = self.devices.request_pairing("ta-feedwatch", "172.20.0.5")
        self.assertRegex(code, r"^[A-Z2-9]{3}-[A-Z2-9]{3}$")
        self.assertEqual(self.devices.collect(request), ("waiting", None))
        self.assertEqual(self.devices.collect("someone-else's-guess"), ("gone", None))
        self.assertEqual(self.devices.answer_pairing(code, allow=True), "ta-feedwatch")
        state, token = self.devices.collect(request)
        self.assertEqual(state, "allowed")
        self.assertEqual(self.devices.verify(token)["kind"], "feeds")
        self.assertEqual(self.devices.collect(request), ("gone", None), "handed out once only")
        self.assertIsNone(self.db.one("SELECT token FROM pair_requests"), "the token isn't left lying about")

    def test_pairing_can_be_turned_down_and_runs_out(self):
        request, code, _ = self.devices.request_pairing(None, None)
        self.assertIsNone(self.devices.answer_pairing(code, allow=False))
        self.assertEqual(self.devices.collect(request), ("gone", None))
        request, code, _ = self.devices.request_pairing("r", None)
        self.clock.advance(PAIR_SECONDS + 1)
        self.assertEqual(self.devices.collect(request), ("gone", None))
        self.assertIsNone(self.devices.answer_pairing(code, allow=True))
        for _ in range(PAIR_MAX):
            self.assertIsNotNone(self.devices.request_pairing("r", None))
        self.assertIsNone(self.devices.request_pairing("r", None), "at most 5 wait at once")


class EventsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.events = Events(self.db, self.clock)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_numbered_kept_a_week_and_gaps_noticed(self):
        self.assertEqual(self.events.last_id(), 0)
        first = self.events.add("video_found", {"youtube_id": "a"})
        second = self.events.add("video_downloaded", {"youtube_id": "a"})
        self.assertEqual([e["id"] for e in self.events.after(0)], [first, second])
        self.assertEqual(self.events.after(first)[0]["type"], "video_downloaded")
        self.assertEqual(self.events.after(None, 1)[0]["id"], second, "without after: the newest")
        self.clock.advance(KEEP_SECONDS + 1)
        third = self.events.add("video_found", {"youtube_id": "b"})
        self.events.prune()
        self.assertEqual([e["id"] for e in self.events.after(0)], [third])
        self.assertTrue(self.events.gap(0))
        self.assertTrue(self.events.gap(first))
        self.assertFalse(self.events.gap(second))
        self.assertEqual(self.events.last_id(), third)

    def test_wait_returns_when_one_is_added(self):
        counter = self.events.counter()
        threading.Timer(0.1, self.events.add, args=("video_found", {})).start()
        started = time.monotonic()
        self.events.wait(counter, 5)
        self.assertLess(time.monotonic() - started, 4)


class TakeOverTest(unittest.TestCase):
    def test_feedwatch_db_becomes_coordinator_db_with_everything_in_it(self):
        with tempfile.TemporaryDirectory() as folder:
            old = DB(os.path.join(folder, "feedwatch.db"))
            old.set_meta("ta_token", "kept-token")
            old.execute("INSERT INTO feeds(channel_id, kind, etag, next_poll) VALUES(?, 'all', 'W/\"1\"', 5)", (CH_A,))
            old.close()
            db, path = main_module.open_database(folder)
            try:
                self.assertEqual(os.path.basename(path), "coordinator.db")
                self.assertFalse(os.path.exists(os.path.join(folder, "feedwatch.db")))
                self.assertEqual(db.get_meta("ta_token"), "kept-token")
                self.assertEqual(db.one("SELECT etag FROM feeds")["etag"], 'W/"1"')
                self.assertEqual(db.get_meta("schema"), main_module.SCHEMA_VERSION)
                Devices(db)
                Events(db)  # the new tables beside the old ones
                self.assertIsNotNone(db.one("SELECT name FROM sqlite_master WHERE name='devices'"))
            finally:
                db.close()
            self.assertFalse(main_module.take_over_old_database(folder), "only once")

    def test_backup_copies_are_whole_and_the_oldest_go(self):
        with tempfile.TemporaryDirectory() as folder:
            db = DB(os.path.join(folder, "coordinator.db"))
            db.set_meta("x", "1")
            backups = os.path.join(folder, "backups")
            for day in range(1, 5):
                backup_now(db.path, backups, keep=2, stamp=f"2026-12-0{day}")
            db.close()
            self.assertEqual(sorted(os.listdir(backups)), ["coordinator-2026-12-03.db", "coordinator-2026-12-04.db"])
            copy = sqlite3.connect(os.path.join(backups, "coordinator-2026-12-04.db"))
            self.assertEqual(copy.execute("SELECT value FROM meta WHERE key='x'").fetchone()[0], "1")
            copy.close()


class ApiTest(unittest.TestCase):
    """The API and the feed reader over HTTP, against a running coordinator."""

    password = "correct horse"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ta = FakeTA().start()
        self.yt = FakeYouTube().start()
        self.ta.add_channel(CH_A, "Alpha")
        self.yt.set_feed(CH_A, "all", [])
        self.cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, ta_token=None)
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.auth = Auth(self.cfg, self.db)
        self.watcher = Watcher(self.cfg, self.db, ta=TubeArchivist(self.cfg.ta_url, self.auth.token))
        self.watcher.last_loop = time.time() + 10 ** 9
        self.devices = Devices(self.db)
        self.server = web.make_server(self.cfg, self.db, self.watcher, self.auth, self.devices)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.browser = Browser(self.port)
        self.browser.post("/setup", {"password": self.password, "password2": self.password, "token": "secret-token"})
        self.app_id, self.app_token = self.devices.create("Pixel", "app")
        _, self.feeds_token = self.devices.create("reader", "feeds")

    def tearDown(self):
        self.watcher.stop()
        self.server.shutdown()
        self.server.server_close()
        self.ta.stop()
        self.yt.stop()
        self.db.close()
        self.tmp.cleanup()

    def call(self, method, path, token=None, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        sent = dict(headers or {})
        if token:
            sent["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body)
            sent["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=sent)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, (json.loads(raw) if raw else None)

    def run_coordinator(self):
        while self.watcher.step():
            pass

    def test_ping(self):
        status, ping = self.call("GET", "/api/ping")
        self.assertEqual(status, 200)
        self.assertEqual((ping["name"], ping["contract"]), ("media-coordinator", "0.14"))
        self.assertIn("stream", ping["features"])
        self.assertNotIn("device", ping)
        status, ping = self.call("GET", "/api/ping", token=self.app_token)
        self.assertEqual(ping["device"]["name"], "Pixel")
        status, error = self.call("GET", "/api/ping", token="mc_wrong")
        self.assertEqual((status, error["code"]), (401, "bad_token"))
        status, _ = self.call("GET", "/api/ping", headers={"Authorization": f"Token {self.app_token}"})
        self.assertEqual(status, 200, "the archiver's Token form works too")

    def test_tokens_and_kinds(self):
        self.assertEqual(self.call("GET", "/api/events")[1]["code"], "bad_token")
        self.assertEqual(self.call("GET", "/api/events", token=self.feeds_token)[1]["code"], "wrong_kind")
        self.assertEqual(self.call("GET", "/api/feeds/next", token=self.app_token)[1]["code"], "wrong_kind")
        self.assertEqual(self.call("GET", "/api/nothing", token=self.app_token)[1]["code"], "not_found")
        status, error = self.call("POST", "/api/feeds/read", token=self.feeds_token, body={"status": "ok"},
                                  headers={"Origin": "http://elsewhere:9000"})
        self.assertEqual((status, error["code"]), (403, "other_site"))
        status, error = self.call("GET", "/api/events?after=x", token=self.app_token)
        self.assertEqual((status, error["code"]), (400, "bad_request"))
        self.devices.revoke(self.app_id)
        self.assertEqual(self.call("GET", "/api/events", token=self.app_token)[0], 401)
        # The page's cookie isn't a way into the API.
        self.assertEqual(self.browser.get("/api/events")[0], 401)

    def test_reader_pairs_reads_and_the_app_hears_of_the_new_upload(self):
        self.run_coordinator()  # channels from TubeArchivist
        client = CoordinatorClient(self.url, timeout=10)
        token_path = os.path.join(self.tmp.name, "reader", "feeds-token")
        reader = FeedReader(self.cfg, client, token_path=token_path)
        allowed = threading.Event()

        def allow_when_asked():
            for _ in range(100):
                waiting = self.devices.waiting_requests()
                if waiting:
                    page = self.browser.get("/devices")[2]
                    self.assertIn(waiting[0]["code"], page)
                    self.browser.post(f"/devices/allow/{waiting[0]['code']}")
                    allowed.set()
                    return
                time.sleep(0.05)

        helper = threading.Thread(target=allow_when_asked, daemon=True)
        helper.start()
        with unittest.mock.patch("media_coordinator.reader.PAIR_POLL", 0.05):
            reader.pair()
        helper.join(5)
        self.assertTrue(allowed.is_set())
        self.assertTrue(reader.token.startswith("mc_"))
        self.assertEqual(oct(os.stat(token_path).st_mode & 0o777), "0o600")
        self.assertEqual(FeedReader(self.cfg, client, token_path=token_path).token, reader.token)

        self.watcher.request_check()
        self.assertTrue(reader.read_one(wait=0))   # the first read only notes what's there
        self.assertFalse(reader.read_one(wait=0))  # nothing due

        status, ready = self.call("GET", "/api/events", token=self.app_token)
        start = ready["last_id"]
        self.yt.set_feed(CH_A, "all", [("new00000001", "Brand new", iso(time.time() - 60))])
        self.watcher.request_check()
        self.assertTrue(reader.read_one(wait=5))
        self.assertEqual(self.watcher.last_read["new"], 1)
        self.run_coordinator()  # the coordinator's own loop queues it
        self.assertEqual(len(self.ta.posts("/api/download/")), 1)
        status, answer = self.call("GET", f"/api/events?after={start}", token=self.app_token)
        self.assertEqual([e["type"] for e in answer["events"]], ["video_found"])
        found = answer["events"][0]["data"]
        self.assertEqual((found["youtube_id"], found["channel"], found["title"]), ("new00000001", "Alpha", "Brand new"))

        # Taken back on the Devices page: the reader notices.
        device = self.devices.verify(reader.token)
        self.browser.post(f"/devices/revoke/{device['id']}")
        with self.assertRaises(Unauthorized):
            reader.read_one(wait=0)

    def test_next_feed_waits_for_one_to_come_due(self):
        self.run_coordinator()
        self.watcher.request_check()
        reader = FeedReader(self.cfg, LocalClient(self.watcher))
        self.assertTrue(reader.read_one(wait=0))  # the one feed is read, and next due in minutes
        threading.Timer(0.3, self.watcher.request_check).start()
        started = time.monotonic()
        status, answer = self.call("GET", "/api/feeds/next?wait=10&api_key=no", token=self.feeds_token)
        self.assertEqual(status, 200)
        self.assertEqual(answer["feed"]["channel_id"], CH_A)
        self.assertLess(time.monotonic() - started, 5, "woken when the feeds came due, not at the end of the wait")
        status, _ = self.call("GET", "/api/feeds/next?wait=0", token=self.feeds_token)
        self.assertEqual(status, 204, "booked: not handed out twice")
        self.assertEqual(self.call("POST", "/api/feeds/read", token=self.feeds_token,
                                   body={"status": "maybe"})[1]["code"], "bad_request")

    def test_stream(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/stream", headers={"Authorization": f"Bearer {self.app_token}"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertTrue(response.getheader("Content-Type").startswith("text/event-stream"))

        def next_message():
            message = {}
            while True:
                line = response.fp.readline().decode()
                if line in ("\n", ""):
                    if "event" in message:
                        return message
                    message = {}  # "retry: 3000" on its own
                    continue
                if line.startswith(":"):
                    continue
                key, _, value = line.rstrip("\n").partition(": ")
                message[key] = value

        ready = next_message()
        self.assertEqual(ready["event"], "ready")
        event_id = self.watcher.events.add("video_found", {"youtube_id": "abc"})
        message = next_message()
        self.assertEqual((message["id"], message["event"]), (str(event_id), "video_found"))
        self.assertEqual(json.loads(message["data"])["data"]["youtube_id"], "abc")
        conn.close()

        # Reconnecting with Last-Event-ID gets what came meanwhile.
        later = self.watcher.events.add("video_downloaded", {"youtube_id": "abc"})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/stream", headers={"Authorization": f"Bearer {self.app_token}",
                                                    "Last-Event-ID": str(event_id)})
        response = conn.getresponse()
        self.assertEqual(next_message()["event"], "ready")
        self.assertEqual(next_message()["id"], str(later))
        conn.close()
        self.watcher.stop()
        for _ in range(100):
            if self.server.RequestHandlerClass.app_streams.open == 0:
                break
            time.sleep(0.05)
        self.assertEqual(self.server.RequestHandlerClass.app_streams.open, 0)

    def test_devices_page(self):
        status, headers, _ = self.browser.post("/devices/add", {"name": "Desktop", "kind": "app"})
        self.assertEqual((status, headers["location"]), (303, "../devices"))
        page = self.browser.get("/devices")[2]
        token = page.split('<code class="token">')[1].split("</code>")[0]
        self.assertEqual(self.devices.verify(token)["name"], "Desktop")
        self.assertNotIn(token, self.browser.get("/devices")[2], "shown once only")
        # A page on another site can't make tokens.
        status, _, _ = self.browser.post("/devices/add", {"name": "Evil"}, headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
