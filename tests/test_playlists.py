"""TubeArchivist's playlists for the apps (0.24.0)."""
import os
import random
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator import playlists as playlists_module  # noqa: E402
from media_coordinator.account import Account  # noqa: E402
from media_coordinator.connections import Connections  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.events import Events  # noqa: E402
from media_coordinator.playlists import PlaylistError, Playlists, plan_moves  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.videos import VideoLookup  # noqa: E402
from tests.fakes import FakeTA  # noqa: E402
from tests.test_watcher import make_config  # noqa: E402


def simulate(current, moves):
    order = list(current)
    for action, vid in moves:
        order.remove(vid)
        if action == "top":
            order.insert(0, vid)
        else:
            order.append(vid)
    return order


class PlanTest(unittest.TestCase):
    def test_moves_reach_the_order_wanted(self):
        rng = random.Random(7)
        for _ in range(500):
            n = rng.randint(0, 12)
            current = [f"v{i:010d}" for i in range(n)]
            wanted = current[:]
            rng.shuffle(wanted)
            moves = plan_moves(current, wanted)
            self.assertEqual(simulate(current, moves), wanted)
            self.assertLessEqual(len(moves), max(n - 1, 0) if n else 0)

    def test_few_moves_for_one_video(self):
        current = [f"v{i:010d}" for i in range(100)]
        wanted = current[:]
        wanted.insert(3, wanted.pop(90))                 # near the top: 4 moves to the top
        self.assertEqual(len(plan_moves(current, wanted)), 4)
        wanted = current[:]
        wanted.insert(97, wanted.pop(5))                 # near the end: 3 to the bottom
        self.assertEqual(len(plan_moves(current, wanted)), 3)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.events = Events(self.db)
        from media_coordinator.progress import SCHEMA as PROGRESS_SCHEMA
        self.db.connect().executescript(PROGRESS_SCHEMA)
        self.stopping = threading.Event()
        self.ta = FakeTA(page_size=3).start()
        client = TubeArchivist(self.ta.url, "secret-token")
        cfg = make_config(self.ta.url, "http://youtube.example.test", self.tmp.name)
        self.account = Account(self.db, self.events, Connections(self.db), cfg, self.stopping)
        self.lists = mock.Mock()
        self.playlists = Playlists(self.db, self.events, client, VideoLookup(client, self.db), self.account, self.lists)
        for n in range(10):
            self.ta.add_video(f"vid{n:08d}", title=f"Video {n}")
        self.ta.add_playlist("PLyoutube", "From YouTube", kind="regular")
        self.ta.playlists[-1]["playlist_entries"] = [
            {"youtube_id": f"vid{n:08d}", "title": f"Video {n}", "idx": i, "downloaded": n != 4}
            for i, n in enumerate([3, 4, 1, 7, 0])]

    def tearDown(self):
        self.stopping.set()
        self.ta.stop()
        self.db.close()
        self.tmp.cleanup()

    def made(self, name="Mine", ids=None):
        status, answer = self.playlists.change(None, "make", {"name": name, "youtube_ids": ids or []}, "Pixel")
        self.assertEqual(status, 200, answer)
        return answer["playlist"]["playlist_id"], answer

    def entries(self, playlist_id):
        playlist = next(p for p in self.ta.playlists if p["playlist_id"] == playlist_id)
        return [e["youtube_id"] for e in playlist["playlist_entries"]]

    def told(self):
        return [e["data"] for e in self.events.after(0, 500) if e["type"] == "playlist_changed"]


class ReadTest(Fixture):
    def test_a_playlists_videos_in_its_order(self):
        answer = self.playlists.read("PLyoutube")
        self.assertEqual(answer["playlist"]["playlist_name"], "From YouTube")
        self.assertEqual([v["youtube_id"] for v in answer["videos"]], ["vid00000003", "vid00000001", "vid00000007",
                                                                       "vid00000000"])   # not downloaded: left out
        video = answer["videos"][0]
        self.assertEqual(video["title"], "Video 3")
        self.assertNotIn("description", video)
        self.assertIn("player", video)
        self.assertEqual(set(video["channel"]), {"channel_id", "channel_name"})
        # kept: read again, only the playlist is asked
        asked = len(self.ta.requests)
        self.playlists.read("PLyoutube")
        self.assertEqual(len(self.ta.requests) - asked, 1)
        with self.assertRaises(PlaylistError) as caught:
            self.playlists.read("PLnothing")
        self.assertEqual(caught.exception.status, 404)

    def test_the_coordinators_marks_over_player(self):
        self.db.execute("INSERT INTO progress(kind, key, position, duration, finished, updated_at) "
                        "VALUES('youtube', 'vid00000001', 0, 600, 1, 1)")
        video = {v["youtube_id"]: v for v in self.playlists.read("PLyoutube")["videos"]}["vid00000001"]
        self.assertTrue(video["player"]["watched"])

    def test_every_playlist(self):
        pid, _ = self.made("Mine", ["vid00000002", "vid00000005"])
        every = {p["playlist_id"]: p for p in self.playlists.every()["playlists"]}
        self.assertNotIn("playlist_entries", every["PLyoutube"])
        self.assertEqual((every["PLyoutube"]["entry_count"], every["PLyoutube"]["downloaded_count"]), (5, 4))
        self.assertEqual([e["youtube_id"] for e in every[pid]["playlist_entries"]], ["vid00000002", "vid00000005"])
        self.assertEqual([p["playlist_id"] for p in self.playlists.every("custom")["playlists"]], [pid])
        with self.assertRaises(PlaylistError):
            self.playlists.every("films")


class ChangeTest(Fixture):
    def test_make_add_move_remove(self):
        ids = [f"vid{n:08d}" for n in range(6)]
        pid, answer = self.made("Mine", ids[:4] + ["notthere000"])
        self.assertEqual(self.entries(pid), ids[:4])
        self.assertEqual(answer["not_added"], ["notthere000"])
        self.assertEqual(self.told()[-1]["what"], "made")
        # add after a video: the undo's way back
        status, answer = self.playlists.change(pid, "add", {"youtube_ids": [ids[5]], "after": ids[0]}, "Pixel")
        self.assertEqual((status, answer["complete"]), (200, True))
        self.assertEqual(self.entries(pid), [ids[0], ids[5], ids[1], ids[2], ids[3]])
        self.playlists.change(pid, "add", {"youtube_ids": [ids[4]], "after": None}, "Pixel")
        self.assertEqual(self.entries(pid)[0], ids[4])
        self.playlists.change(pid, "add", {"youtube_ids": ["vid00000009"]}, "Pixel")
        self.assertEqual(self.entries(pid)[-1], "vid00000009")
        # move
        self.playlists.change(pid, "move", {"youtube_id": "vid00000009", "after": ids[5]}, "Pixel")
        self.assertEqual(self.entries(pid), [ids[4], ids[0], ids[5], "vid00000009", ids[1], ids[2], ids[3]])
        self.playlists.change(pid, "move", {"youtube_id": ids[3], "after": None}, "Pixel")
        self.assertEqual(self.entries(pid)[0], ids[3])
        # remove: never a video that isn't there (TubeArchivist would take the last one)
        before = self.entries(pid)
        self.playlists.change(pid, "remove", {"youtube_ids": [ids[0], "vid00000008"]}, "Pixel")
        self.assertEqual(self.entries(pid), [v for v in before if v != ids[0]])
        # remove the watched ones, by the coordinator's marks
        self.db.execute("INSERT INTO progress(kind, key, position, duration, finished, updated_at) "
                        "VALUES('youtube', ?, 0, 600, 1, 1)", (ids[2],))
        status, answer = self.playlists.change(pid, "remove", {"watched": True}, "Pixel")
        self.assertEqual(answer["removed"], [ids[2]])
        self.assertNotIn(ids[2], self.entries(pid))
        # only TubeArchivist's own playlists change, and bad requests are refused before anything
        for what, body in (("add", {"youtube_ids": [ids[0]]}),):
            with self.assertRaises(PlaylistError) as caught:
                self.playlists.change("PLyoutube", what, body, "Pixel")
            self.assertEqual(caught.exception.code, "not_custom")
        for body in ({"youtube_ids": []}, {"youtube_ids": ["short"]}, {"youtube_ids": [ids[0]], "after": 5}):
            with self.assertRaises(PlaylistError):
                self.playlists.change(pid, "add", body, "Pixel")
        status, answer = self.playlists.change(pid, "move", {"youtube_id": "vid00000008", "after": None}, "Pixel")
        self.assertEqual(status, 400)
        self.assertTrue(all(e["device"] == "Pixel" for e in self.told()))

    def test_rename_takes_the_place_along(self):
        ids = [f"vid{n:08d}" for n in range(5)]
        pid, _ = self.made("Old name", ids)
        self.account.put_session(pid, {"playlistId": pid, "playlistName": "Old name", "videoId": ids[2],
                                       "updatedAt": 1_700_000_000_000}, "Pixel")
        status, answer = self.playlists.change(pid, "rename", {"name": "New name"}, "Pixel")
        self.assertEqual((status, answer["complete"]), (200, True), answer)
        new_id = answer["playlist"]["playlist_id"]
        self.assertNotEqual(new_id, pid)
        self.assertEqual(self.entries(new_id), ids)
        self.assertNotIn(pid, [p["playlist_id"] for p in self.ta.playlists])
        sessions = {s["playlistId"]: s for s in self.account.sessions()}
        self.assertTrue(sessions[pid]["done"])
        self.assertEqual((sessions[new_id]["videoId"], sessions[new_id]["playlistName"]), (ids[2], "New name"))
        self.assertEqual((self.told()[-1]["what"], self.told()[-1]["new_id"]), ("renamed", new_id))
        # Watch Later isn't renamed, nor is anything renamed to it
        wl, _ = self.made("Watch Later", ids[:1])
        self.assertEqual(self.playlists.change(wl, "rename", {"name": "Later"}, "Pixel")[0], 400)
        self.assertEqual(self.playlists.change(new_id, "rename", {"name": "watch later"}, "Pixel")[0], 400)

    def test_a_rename_that_fails_keeps_the_old_playlist(self):
        ids = [f"vid{n:08d}" for n in range(5)]
        pid, _ = self.made("Old", ids)
        real = self.playlists.ta.edit_playlist
        calls = []

        def flaky(playlist_id, action, video_id):
            calls.append(1)
            if len(calls) == 3:
                from media_coordinator.ta import TAError
                raise TAError("TubeArchivist answered 500", 500)
            return real(playlist_id, action, video_id)
        with mock.patch.object(self.playlists.ta, "edit_playlist", side_effect=flaky):
            status, answer = self.playlists.change(pid, "rename", {"name": "New"}, "Pixel")
        self.assertEqual((status, answer["complete"]), (200, False))
        self.assertEqual(answer["playlist"]["playlist_id"], pid)
        self.assertEqual(self.entries(pid), ids)

    def test_delete_and_watch_later(self):
        pid, _ = self.made("Watch Later", ["vid00000001"])
        self.lists.nudge_watch_later.assert_called()
        status, answer = self.playlists.change(pid, "delete", {}, "Desktop")
        self.assertEqual((status, answer["deleted"]), (200, pid))
        self.assertNotIn(pid, [p["playlist_id"] for p in self.ta.playlists])
        self.assertTrue(self.ta.videos["vid00000001"])           # its videos stay
        self.assertEqual(self.told()[-1]["what"], "deleted")

    def test_a_long_change_answers_202_and_carries_on(self):
        ids = [f"vid{n:08d}" for n in range(10)]
        with mock.patch.object(playlists_module, "WAIT", 0.0):
            self.ta.delay = 0.05
            status, answer = self.playlists.change(None, "make", {"name": "Long", "youtube_ids": ids}, "Pixel")
        self.assertEqual((status, answer["pending"]), (202, True))
        for _ in range(200):
            if self.told():
                break
            threading.Event().wait(0.05)
        self.ta.delay = 0.0
        self.assertEqual(self.told()[-1]["what"], "made")
        made = self.told()[-1]["playlist_id"]
        self.assertEqual(self.entries(made), ids)

    def test_changed_by_an_app_itself(self):
        answer = self.playlists.changed_elsewhere("PLyoutube", "Desktop")
        self.assertEqual(answer["playlist"]["playlist_id"], "PLyoutube")
        self.assertEqual(self.told()[-1], {"playlist_id": "PLyoutube", "what": "changed", "new_id": None,
                                           "device": "Desktop", "complete": True, "error": None})


if __name__ == "__main__":
    unittest.main()
