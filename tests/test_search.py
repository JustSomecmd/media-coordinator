"""The search that forgives typos (0.28.0)."""

import logging
import os
import random
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator.__main__ import connect_search  # noqa: E402
from media_coordinator.lists import Lists  # noqa: E402
from media_coordinator.search import TYPO, Query, Words, forgiven, plain, typos  # noqa: E402
from media_coordinator.videos import VideoLookup  # noqa: E402
from tests.test_topics import BIG, FOLLOWED, OTHER, PIPES, SAW, Fixture, vid  # noqa: E402

DINGHY = "Rebuilding a wooden dinghy, part 2"

# The request's table, and a few more of its rules. The library tests its own matching against these.
EXAMPLES = (
    ("harb", "Harbour Workshop", "yes"), ("harbor workshop", "Harbour Workshop", "near"),
    ("harbuor", "Harbour Workshop", "near"), ("hrabour worksop", "Harbour Workshop", "near"),
    ("harbourworkshop", "Harbour Workshop", "yes"), ("workshop harbour", "Harbour Workshop", "yes"),
    ("cafe", "Café du Port", "yes"), ("dingy", DINGHY, "near"), ("dinghy 2", DINGHY, "yes"),
    ("dinghy 3", DINGHY, "no"), ("cat", "Car repair at home", "no"), ("wooden ship", DINGHY, "no"),
    ("work shop", "Harbour Workshop", "yes"), ("harbuo", "Harbour Workshop", "near"),
    ("harbuo workshop", "Harbour Workshop", "no"),       # two typos in six letters
    ("wrok shop", "Harbour Workshop", "near"), ("cat food", "Car food", "no"),
    ("part 3", "Part 2", "no"), ("dont panic", "Don’t panic!", "yes"), ("strasse", "Große Straße", "yes"),
    ("bold", "𝐁𝐨𝐥𝐝 claims", "yes"), ("東京", "日本、東京の散歩", "yes"), ("大阪", "日本、東京の散歩", "no"),
    ("rock n roll", "Rock 'n' Roll", "yes"), ("har wor", "Harbour Workshop", "yes"), ("wrk", "Harbour Workshop", "no"),
)


def outcome(typed: str, name: str, whole_names: bool = True) -> str:
    found = Query(typed).names(Words([plain(name)], whole_names))
    return "no" if not found else "near" if found[0][0] >= TYPO else "yes"


def slow_typos(a: str, b: str) -> tuple[int, int]:
    """The textbook table, to check the quick one against."""
    rows = [[max(i, j) if not i or not j else 0 for j in range(len(b) + 1)] for i in range(len(a) + 1)]
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            rows[i][j] = min(rows[i - 1][j] + 1, rows[i][j - 1] + 1, rows[i - 1][j - 1] + (a[i - 1] != b[j - 1]))
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                rows[i][j] = min(rows[i][j], rows[i - 2][j - 2] + 1)
    return rows[-1][-1], min(rows[-1])


class MatchingTest(unittest.TestCase):
    def test_the_requests_examples(self):
        for typed, name, wanted in EXAMPLES:
            self.assertEqual(outcome(typed, name), wanted, (typed, name))
        self.assertEqual(outcome("linus tech tips", "LinusTechTips"), "yes")
        self.assertEqual(outcome("onetwothree", "One Two Three"), "yes")
        self.assertEqual(outcome("onetwothree", "One Two Three", whole_names=False), "no")   # a title: neighbours only

    def test_plain(self):
        self.assertEqual(plain("  Café—Über   L'été: ＡＢＣ_1² "), "cafe uber lete abc 12")
        self.assertEqual(plain("Łódź Ærø"), "lodz aero")
        self.assertEqual(plain("한국어 ガイド"), "한국어 ガイド")
        self.assertEqual([plain(x) for x in (None, 5, "!?…", "🎉")], ["", "", "", ""])

    def test_counting_typos(self):
        r = random.Random(1)
        for _ in range(3000):
            a = "".join(r.choice("abcd") for _ in range(r.randint(4, 11)))
            b = "".join(r.choice("abcd") for _ in range(r.randint(1, 16)))
            got, wanted = typos(a, 2)(b), slow_typos(a, b)
            self.assertEqual([min(n, 3) for n in got], [min(n, 3) for n in wanted], (a, b))
        self.assertEqual([forgiven(w) for w in ("abc", "abcd", "abcdefg", "abcdefgh", "part2", "東京大学")],
                         [0, 1, 1, 2, 0, 0])

    def test_the_order(self):
        titles = ["wooden boat dinghy", "dinghy woodens", "a dinghy made of wooden planks", "dinghy wooden", "dinghi wooden",
                  "wooden dingi"]
        found = sorted(Query("dinghy wooden").names(Words(titles)))
        self.assertEqual([titles[n] for _, _, n in found],
                         ["dinghy wooden", "wooden boat dinghy", "a dinghy made of wooden planks", "dinghy woodens",
                          "dinghi wooden"])


class SearchTest(Fixture):
    def setUp(self):
        super().setUp()
        self.renamed = {"follow1": "Sailing home", "saw1": DINGHY, "saw2": "Harbour tour", "pipe1": "Café du Port",
                        "other1": "Harbour Workshop visit"}
        for name, title in self.renamed.items():
            self.ta.videos[vid(name)]["title"] = title
        for n, name in enumerate(("Followed Boats", "Big Music", "Harbour Workshop", "Pipes", "Other")):
            self.ta.channels[n]["channel_name"] = name
        self.ta.add_playlist("PLharbour", "Harbours of the North")
        self.ta.add_playlist("PLregular", "Boat building", "regular")
        self.search = self.services.search = connect_search(
            self.db, self.events, self.watcher.ta, self.lists, VideoLookup(self.watcher.ta, self.db), threading.Event())
        self.search.clock = lambda: self.now[0]
        self.lists.read_sizes()
        self.search.read_playlists()

    def ask(self, q, more="", expect=200):
        from urllib.parse import quote
        return self.call("GET", f"/api/search?q={quote(q)}{more}", expect=expect)

    def titles(self, q, more=""):
        return [v["title"] for v in self.ask(q, more)["videos"]]

    def test_all_three_kinds(self):
        got = self.ask("harbor")
        self.assertEqual([(c["channel_id"], c["videos"], c["near"], c["channel"]["channel_name"]) for c in got["channels"]],
                         [(SAW, 2, True, "Harbour Workshop")])
        self.assertIn("listed", got["channels"][0])
        self.assertEqual([(p["playlist"]["playlist_id"], p["near"]) for p in got["playlists"]], [("PLharbour", True)])
        self.assertEqual(got["playlists"][0]["playlist"]["entry_count"], 0)
        self.assertEqual([(v["title"], v["near"]) for v in got["videos"]],
                         [("Harbour Workshop visit", True), ("Harbour tour", True)])          # newest download first
        self.assertEqual((got["total"], got["exact"]), ({"channels": 1, "playlists": 1, "videos": 2},
                                                        {"channels": 0, "playlists": 0, "videos": 0}))
        self.assertEqual(got["q"], "harbor")
        self.assertIsNotNone(got["indexed"])
        self.assertEqual(self.ask("harbour")["exact"], {"channels": 1, "playlists": 1, "videos": 2})
        self.assertIn("search", self.call("GET", "/api/ping")["features"])

    def test_words_in_the_channels_name(self):
        self.assertEqual(self.titles("harbour dinghy"), [DINGHY])
        self.assertEqual(self.titles("workshop dinghi"), [DINGHY])
        self.assertEqual(self.titles("harbourworkshop dinghy"), [DINGHY])
        # The channel's name alone doesn't bring all its videos.
        self.assertEqual(self.titles("harbour workshop"), ["Harbour Workshop visit", "Harbour tour"])
        self.assertEqual(self.titles("pipes"), [])

    def test_what_comes_back_asks_tubearchivist_nothing(self):
        self.db.execute("INSERT INTO progress(kind, key, position, finished, updated_at) "
                        "VALUES('youtube', ?, 42.0, 0, 1)", (vid("saw1"),))
        asked = len(self.ta.requests)
        got = self.ask("dingy")["videos"][0]
        self.assertEqual(len(self.ta.requests), asked)
        self.assertEqual((got["player"]["position"], got["channel"]["channel_id"], got["near"]), (42.0, SAW, True))
        self.assertNotIn("description", got)

    def test_limits_pages_and_nothing_typed(self):
        for n in range(7):
            self.add(f"many{n}", BIG)["title"] = f"Many things {n}"
        self.lists.read_sizes()
        got = self.ask("many", "&videos=3&channels=0&playlists=0")
        self.assertEqual(([v["title"][-1] for v in got["videos"]], got["total"]["videos"]), (["6", "5", "4"], 7))
        self.assertEqual([t[-1] for t in self.titles("many", "&videos=3&videos_page=3")], ["0"])
        self.assertEqual(self.titles("many", "&videos=3&videos_page=4"), [])
        got = self.ask("many", "&videos=0")
        self.assertEqual((got["videos"], got["total"]["videos"]), ([], 0))
        for q in ("", "?!", "  "):
            got = self.ask(q)
            self.assertEqual((got["channels"], got["playlists"], got["videos"], got["total"]),
                             ([], [], [], {"channels": 0, "playlists": 0, "videos": 0}))
        for more in ("&videos=101", "&channels=-1", "&playlists=x", "&videos_page=0"):
            self.ask("many", more, expect=400)
        self.ask("x" * 5000)
        self.ask(" ".join(["harbour"] * 300))

    def test_follows_what_changes(self):
        self.search.build()
        self.base = 0
        self.add("fresh", OTHER)["title"] = "Varnishing the mast"
        self.seen.follow()                                       # the minute's look at new downloads
        self.assertTrue(self.search.changed and self.search.wake.is_set())
        self.search.build()
        self.assertEqual(self.titles("varnishing mats"), ["Varnishing the mast"])
        del self.ta.videos[vid("fresh")]
        self.lists.read_sizes()
        self.search.build()
        self.assertEqual(self.titles("varnishing"), [])
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM video_objects")["n"], len(self.ta.videos))
        self.ta.channels[4]["channel_name"] = "Rigging and sails"
        self.watch.check()
        self.search.build()
        self.assertEqual([c["channel_id"] for c in self.ask("riging")["channels"]], [OTHER])
        self.search.playlists_wanted = False
        self.events.add("playlist_changed", {"playlist_id": "x"})
        self.assertTrue(self.search.playlists_wanted)

    def test_playlists_are_read_again_after_a_minute(self):
        self.ta.add_playlist("PLnew", "Knots")
        self.now[0] += 50
        self.assertEqual(self.ask("knots")["playlists"], [])
        self.assertFalse(self.search.playlists_wanted)
        self.now[0] += 20
        self.ask("knots")
        self.assertTrue(self.search.playlists_wanted)            # for the thread, not while the app waits
        self.search.read_playlists()
        self.assertEqual(len(self.ask("knots")["playlists"]), 1)

    def test_before_the_first_whole_read_with_titles(self):
        self.db.execute("DELETE FROM meta WHERE key='channel_videos_titles'")
        self.db.execute("UPDATE channel_videos SET title=NULL")
        self.search.look_soon()
        self.search.build()
        got = self.ask("harbour")
        self.assertEqual((got["indexed"], got["videos"], len(got["channels"])), (None, [], 1))
        self.lists.read_sizes()
        self.search.build()
        self.assertIsNotNone(self.ask("harbour")["indexed"])

    def test_from_a_database_before_0_28(self):
        conn = self.db.connect()
        conn.executescript("""
            CREATE TABLE old (youtube_id TEXT PRIMARY KEY, channel_id TEXT NOT NULL, published REAL, vid_type TEXT,
                thumb_url TEXT, downloaded REAL, category TEXT  -- (0.27.0) its first YouTube category
            );
            INSERT INTO old SELECT youtube_id, channel_id, published, vid_type, thumb_url, downloaded, category
                FROM channel_videos;
            DROP TABLE channel_videos; ALTER TABLE old RENAME TO channel_videos; DROP TABLE video_objects;""")
        lists = Lists(self.db, self.events, self.watcher.ta, threading.Event())
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM channel_videos WHERE title IS NULL")["n"], len(self.ta.videos))
        lists.read_sizes()
        self.search.look_soon()
        self.search.build()
        self.assertEqual(self.titles("dingy"), [DINGHY])

    def test_what_is_searched_for_is_not_logged(self):
        with self.assertLogs("media_coordinator", logging.DEBUG) as logs:
            self.ask("harbour secrets")
        self.assertNotIn("secrets", "\n".join(logs.output))
        _, self.token = self.devices.create("reader", "feeds")
        self.ask("harbour", expect=403)

    def test_channels_without_videos(self):
        self.assertEqual({FOLLOWED, PIPES} & {c["channel_id"] for c in self.ask("followed")["channels"]}, {FOLLOWED})


if __name__ == "__main__":
    unittest.main()
