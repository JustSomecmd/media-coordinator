"""Phase 2: the link table."""

import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator import web  # noqa: E402
from media_coordinator.auth import Auth  # noqa: E402
from media_coordinator.connections import Connections  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.devices import Devices  # noqa: E402
from media_coordinator.events import Events  # noqa: E402
from media_coordinator.jellyfin import Jellyfin, JellyfinFollower  # noqa: E402
from media_coordinator.links import LinkIndex, Linker, jellyfin_row  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from tests.fakes import FakeArchiver, FakeJellyfin, FakeTA, FakeYouTube  # noqa: E402
from tests.test_watcher import CH_A, Browser, make_config  # noqa: E402

Y1, Y2, Y3, Y4 = "JRWI136ytAA", "TAonly0001a", "YTonly0001b", "Unknown0001"
CHAN = "UC" + "x" * 22


class RowTest(unittest.TestCase):
    def test_what_ties_an_item(self):
        row = jellyfin_row({"Id": "a", "Type": "Episode", "ProviderIds": {"TubeArchivist": Y1},
                            "Path": "/youtube/whatever.mp4"})
        self.assertEqual((row["youtube_id"], row["jrwi_post"]), (Y1, None))
        # no provider ID: TubeArchivist's file name
        row = jellyfin_row({"Id": "b", "Type": "Episode", "Path": f"/youtube/{CHAN}/{Y2}.mp4"})
        self.assertEqual((row["youtube_id"], row["channel_id"]), (Y2, CHAN))
        # the archiver's provider ID, any case, else the tag in the file name
        self.assertEqual(jellyfin_row({"Id": "c", "Type": "Episode", "ProviderIds": {"Jrwi": "300"}})["jrwi_post"], 300)
        row = jellyfin_row({"Id": "d", "Type": "Episode",
                            "Path": "/media/jrwi/Riptide/Season 01/Riptide - S01E136 - Fire [jrwi-300].mp4"})
        self.assertEqual(row["jrwi_post"], 300)
        # shows
        self.assertEqual(jellyfin_row({"Id": "e", "Type": "Series", "ProviderIds": {"TubeArchivist": CHAN}})["channel_id"],
                         CHAN)
        self.assertEqual(jellyfin_row({"Id": "f", "Type": "Series", "ProviderIds": {"jrwi": "show-riptide"}})["jrwi_show"],
                         "riptide")
        # nothing ties it
        self.assertIsNone(jellyfin_row({"Id": "g", "Type": "Movie", "Path": "/movies/Heat (1995).mkv"}))
        self.assertIsNone(jellyfin_row({"Id": "h", "Type": "Episode", "ProviderIds": {"TubeArchivist": "short"}}))


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.connections = Connections(self.db)
        self.stopping = threading.Event()
        self.ta = FakeTA().start()
        self.jf = FakeJellyfin().start()
        self.archiver = FakeArchiver().start()
        # Jellyfin: TubeArchivist's copies (by provider ID and by path), an archived JRWI video, shows, a film
        self.jf.add_item("jf-ta1", "Through the Fire (YouTube)", ProviderIds={"TubeArchivist": Y1}, SeriesId="jf-chan")
        self.jf.add_item("jf-ta2", "A TubeArchivist video", Path=f"/youtube/{CHAN}/{Y2}.mp4")
        self.jf.add_item("jf-arch", "Through the Fire", ProviderIds={"jrwi": "300"}, SeriesId="jf-rip")
        self.jf.add_item("jf-chan", "A channel", kind="Series", ProviderIds={"TubeArchivist": CHAN})
        self.jf.add_item("jf-rip", "Riptide", kind="Series", ProviderIds={"jrwi": "show-riptide"})
        self.jf.add_item("jf-film", "Heat", kind="Movie", Path="/movies/Heat.mkv")
        # the archiver: item 300 (archived video, audio, and its YouTube post), item 500 (YouTube only)
        self.archiver.add_post(300, 300, "video", archived=True, title="Through the Fire")
        self.archiver.add_post(298, 300, "audio")
        self.archiver.add_post(301, 300, "youtube", youtube_id=Y1)
        self.archiver.add_post(500, 500, "video", youtube_id=Y3, title="YouTube only")
        self.ta.videos[Y1] = {"youtube_id": Y1, "title": "x", "vid_thumb_url": f"/media/thumb/video/{Y1}.jpg"}
        self.ta.videos[Y2] = {"youtube_id": Y2, "title": "y"}
        answer = Jellyfin(self.jf.url, None, "dev").sign_in("coord", "pw")
        self.connections.set_jellyfin(self.jf.url, answer["token"], answer["user_id"], answer["user_name"])
        self.connections.set_archiver(self.archiver.url, "arch-token")
        self.index = LinkIndex(self.db)
        self.linker = Linker(self.index, self.connections, self.stopping,
                             ta=TubeArchivist(self.ta.url, "secret-token"))
        self.linker.settings_changed()

    def tearDown(self):
        self.stopping.set()
        for fake in (self.ta, self.jf, self.archiver):
            fake.stop()
        self.db.close()
        self.tmp.cleanup()

    def read(self):
        self.linker.read_jellyfin()
        self.linker.read_archiver()


class IndexTest(Fixture):
    def test_links_from_each_side(self):
        with unittest.mock.patch("media_coordinator.links.PAGE", 2):   # several pages
            self.read()
        by_youtube = self.index.resolve(youtube_id=Y1)
        self.assertEqual(by_youtube["youtube_id"], Y1)
        self.assertEqual(by_youtube["tubearchivist"], {"youtube_id": Y1, "channel_id": None, "thumb_url": None})
        self.assertEqual({(j["id"], j["source"]) for j in by_youtube["jellyfin"]},
                         {("jf-ta1", "tubearchivist"), ("jf-arch", "jrwi")})
        self.assertEqual(by_youtube["jrwi"]["item_id"], 300)
        self.assertEqual([(p["post_id"], p["version"], p["archived"]) for p in by_youtube["jrwi"]["posts"]],
                         [(298, "audio", False), (300, "video", True), (301, "youtube", False)])
        # the same link from the archived video in Jellyfin, and from the audio post
        self.assertEqual(self.index.resolve(jellyfin_id="jf-arch"), by_youtube)
        self.assertEqual(self.index.resolve(jrwi_post=298), by_youtube)
        # TubeArchivist only, by its path in Jellyfin
        only = self.index.resolve(youtube_id=Y2)
        self.assertEqual((only["tubearchivist"]["channel_id"], only["jrwi"]), (CHAN, None))
        self.assertEqual([j["id"] for j in only["jellyfin"]], ["jf-ta2"])
        # a YouTube-only episode TubeArchivist doesn't have (not asked yet)
        yt = self.index.resolve(jrwi_post=500)
        self.assertEqual((yt["youtube_id"], yt["tubearchivist"], yt["jellyfin"]), (Y3, None, []))
        # shows
        self.assertEqual(self.index.resolve(jellyfin_id="jf-rip")["series"]["jrwi_show"], "riptide")
        self.assertEqual(self.index.resolve(jellyfin_id="jf-chan")["series"]["channel_id"], CHAN)
        # nothing known
        self.assertEqual(self.index.resolve(jellyfin_id="jf-film"),
                         {"youtube_id": None, "tubearchivist": None, "jellyfin": [], "jrwi": None})
        counts = self.index.counts()
        self.assertEqual((counts["jellyfin"]["tubearchivist"], counts["jellyfin"]["jrwi"]), (2, 1))
        self.assertEqual((counts["jrwi"]["posts"], counts["jrwi"]["youtube"]), (4, 2))

    def test_changes_between_reads(self):
        self.read()
        # Jellyfin: one removed, one added (LibraryChanged)
        self.jf.add_item("jf-new", "New", ProviderIds={"TubeArchivist": Y3})
        self.linker.do(("jf_items", [self.jf.items["jf-new"]], ["jf-ta2"]))
        self.assertEqual([j["id"] for j in self.index.resolve(jrwi_post=500)["jellyfin"]], ["jf-new"])
        self.assertIsNotNone(self.index.resolve(jrwi_post=500)["tubearchivist"])
        self.assertEqual(self.index.resolve(youtube_id=Y2)["jellyfin"], [])
        # an item no longer tied to anything goes
        self.jf.items["jf-new"]["ProviderIds"] = {}
        self.linker.do(("jf_items", [self.jf.items["jf-new"]], []))
        self.assertEqual(self.index.resolve(jrwi_post=500)["jellyfin"], [])
        # the archiver: a hand-over of item 300 (its archived video is gone)
        self.archiver.add_post(300, 300, "video", handed_over={"youtube_id": Y1, "post_id": 300})
        self.linker.do(("jrwi_item", 300))
        posts = {p["post_id"]: p for p in self.index.resolve(youtube_id=Y1)["jrwi"]["posts"]}
        self.assertTrue(posts[300]["handed_over"])
        self.assertFalse(posts[300]["archived"])
        self.assertEqual(posts[300]["youtube_id"], Y1)
        # a whole read drops what's gone
        del self.jf.items["jf-arch"]
        del self.archiver.archive[500]
        self.clock_bump()
        self.read()
        self.assertEqual([j["id"] for j in self.index.resolve(youtube_id=Y1)["jellyfin"]], ["jf-ta1"])
        self.assertIsNone(self.index.resolve(youtube_id=Y3)["jrwi"])

    def clock_bump(self):
        time.sleep(0.01)

    def test_asking_the_other_servers(self):
        # nothing read yet: TubeArchivist and the archiver are asked for a YouTube ID
        self.linker.look_up([Y1, Y4, "not-an-id"])
        link = self.index.resolve(youtube_id=Y1)
        self.assertIsNotNone(link["tubearchivist"])
        self.assertEqual(sorted(p["post_id"] for p in link["jrwi"]["posts"]), [298, 300, 301])
        self.assertIsNone(self.index.resolve(youtube_id=Y4)["tubearchivist"])
        calls = len(self.ta.calls) + len(self.archiver.calls)
        self.linker.look_up([Y1, Y4])   # answers are kept
        self.assertEqual(len(self.ta.calls) + len(self.archiver.calls), calls)
        # 0.23.0: TubeArchivist's own thumbnail path, from the lookup
        self.assertEqual(link["tubearchivist"]["thumb_url"], f"/media/thumb/video/{Y1}.jpg")

    def test_the_lists_whole_read_answers_for_tubearchivist(self):
        """0.23.0: a video the lists' whole read has needs no lookup, and brings its thumbnail."""
        from media_coordinator.lists import SCHEMA as LISTS_SCHEMA
        self.db.connect().executescript(LISTS_SCHEMA)
        self.db.execute("INSERT INTO channel_videos(youtube_id, channel_id, published, vid_type, thumb_url) "
                        "VALUES(?, ?, 0, 'videos', ?)", (Y2, CHAN, "/cache/videos/x/" + Y2 + ".jpg"))
        calls = len(self.ta.calls)
        self.linker.look_up([Y2])
        self.assertEqual(len(self.ta.calls), calls)
        ta = self.index.resolve(youtube_id=Y2)["tubearchivist"]
        self.assertEqual(ta, {"youtube_id": Y2, "channel_id": CHAN, "thumb_url": "/cache/videos/x/" + Y2 + ".jpg"})

    def test_a_new_server_starts_over(self):
        self.read()
        self.connections.set_archiver("http://other:8090", "t")
        self.linker.settings_changed()
        self.assertEqual(self.index.counts()["jrwi"]["posts"], 0)
        self.connections.clear_jellyfin()
        self.linker.settings_changed()
        self.assertEqual(self.index.counts()["jellyfin"]["tubearchivist"], 0)

    def test_the_thread_reads_and_follows_jellyfin(self):
        port = self.jf.socket_port
        with unittest.mock.patch.object(Jellyfin, "socket_url", lambda c: f"ws://127.0.0.1:{port}/socket"):
            events = Events(self.db)
            follower = JellyfinFollower(self.connections, events, self.stopping)
            follower.on_library = self.linker.jellyfin_changed
            follower.on_connect = self.linker.jellyfin_connected
            self.linker.start()
            follower.start()
            self.assertTrue(self._wait(lambda: self.index.counts()["jrwi"]["posts"] == 4
                                       and self.index.counts()["jellyfin"]["read"]))
            self.assertTrue(self._wait(lambda: self.jf.sockets))
            self.jf.add_item("jf-new", "New", ProviderIds={"TubeArchivist": Y3})
            self.jf.push({"MessageType": "LibraryChanged",
                          "Data": {"ItemsAdded": ["jf-new"], "ItemsRemoved": ["jf-ta2"], "ItemsUpdated": []}})
            self.assertTrue(self._wait(lambda: [j["id"] for j in self.index.resolve(youtube_id=Y3)["jellyfin"]]
                                       == ["jf-new"]))
            self.assertEqual(self.index.resolve(youtube_id=Y2)["jellyfin"], [])

    @staticmethod
    def _wait(test, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if test():
                return True
            time.sleep(0.05)
        return False


class ApiTest(Fixture):
    password = "correct horse"

    def setUp(self):
        super().setUp()
        self.yt = FakeYouTube().start()
        self.ta.add_channel(CH_A, "Alpha")
        self.yt.set_feed(CH_A, "all", [])
        self.cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, ta_token=None)
        self.auth = Auth(self.cfg, self.db)
        self.watcher = Watcher(self.cfg, self.db, ta=TubeArchivist(self.cfg.ta_url, self.auth.token))
        self.watcher.last_loop = time.time() + 10 ** 9
        self.devices = Devices(self.db)
        self.linker.ta = self.watcher.ta
        services = web.Services(self.connections, links=self.linker)
        self.server = web.make_server(self.cfg, self.db, self.watcher, self.auth, self.devices, services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.browser = Browser(self.port)
        self.browser.post("/setup", {"password": self.password, "password2": self.password, "token": "secret-token"})
        _, self.token = self.devices.create("Pixel", "app")
        _, self.feeds_token = self.devices.create("reader", "feeds")
        self.read()

    def tearDown(self):
        self.watcher.stop()
        self.server.shutdown()
        self.server.server_close()
        self.yt.stop()
        super().tearDown()

    def call(self, method, path, body=None, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"Authorization": f"Bearer {token or self.token}"}
        data = None
        if body is not None:
            data = json.dumps(body)
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        answer = json.loads(response.read() or b"null")
        conn.close()
        return response.status, answer

    def test_links(self):
        self.assertIn("links", self.call("GET", "/api/ping")[1]["features"])
        status, answer = self.call("GET", f"/api/links?youtube_id={Y1},{Y2}&jrwi_post=298&jellyfin_id=jf-film")
        self.assertEqual(status, 200)
        links = answer["links"]
        self.assertEqual([link["for"] for link in links],
                         [{"youtube_id": Y1}, {"youtube_id": Y2}, {"jellyfin_id": "jf-film"}, {"jrwi_post": 298}])
        self.assertEqual(links[0]["jrwi"]["item_id"], 300)
        self.assertEqual(links[3]["youtube_id"], Y1)
        self.assertIsNotNone(answer["indexed"]["jellyfin"])
        status, answer = self.call("POST", "/api/links", {"youtube_ids": [Y3], "jrwi_posts": [301]})
        self.assertEqual([link["youtube_id"] for link in answer["links"]], [Y3, Y1])

    def test_errors(self):
        self.assertEqual(self.call("GET", "/api/links")[0], 400)
        self.assertEqual(self.call("GET", "/api/links?jrwi_post=abc")[1]["code"], "bad_request")
        many = ",".join(f"{n:011d}" for n in range(101))
        self.assertEqual(self.call("GET", f"/api/links?youtube_id={many}")[0], 400)
        self.assertEqual(self.call("POST", "/api/links", {"youtube_ids": "x"})[0], 400)
        self.assertEqual(self.call("GET", f"/api/links?youtube_id={Y1}", token=self.feeds_token)[1]["code"],
                         "wrong_kind")

    def test_settings_panel(self):
        page = self.browser.get("/settings")[2]
        self.assertIn("2 TubeArchivist videos and 1 archived JRWI video", page)
        self.assertIn("4 posts, 2 of them with a YouTube video", page)
        self.browser.post("/settings/links", {})
        self.assertIn("Reading Jellyfin and the archiver again", self.browser.get("/settings")[2])


if __name__ == "__main__":
    unittest.main()
