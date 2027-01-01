"""Whether videos TubeArchivist marks as removed are, by the coordinator's own check (0.31.0)."""

import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator import web, youtube  # noqa: E402
from media_coordinator.__main__ import connect_checks  # noqa: E402
from media_coordinator.auth import Auth  # noqa: E402
from media_coordinator.connections import Connections  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.devices import Devices  # noqa: E402
from media_coordinator.events import Events  # noqa: E402
from media_coordinator.lists import Lists  # noqa: E402
from media_coordinator.notify import message_for  # noqa: E402
from media_coordinator.reader import CoordinatorClient, FeedReader  # noqa: E402
from media_coordinator.reindex import Reindexer  # noqa: E402
from media_coordinator.removed import RemovedChecks  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from tests.fakes import BOT, FOR_KIDS, GONE, MEMBERS, PREMIUM, PRIVATE, THERE, FakeTA, FakeYouTube  # noqa: E402
from tests.test_watcher import Browser, make_config  # noqa: E402

HOUR = 3600.0
A, B, C, D = "aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "ddddddddddd"


def web_error(reason: str, subreason: str, status: str = "ERROR") -> dict:
    """As the web client words it (yt-dlp's reading of `errorScreen`)."""
    return {"status": status, "reason": reason, "errorScreen": {"playerErrorMessageRenderer": {
        "reason": {"simpleText": reason}, "subreason": {"runs": [{"text": subreason}]}}}}


class AnswersTest(unittest.TestCase):
    """What YouTube's answer means."""

    def verdict(self, play: dict, details: bool = False) -> str:
        answer = {"playabilityStatus": {k: v for k, v in play.items() if k != "details"}}
        if play.get("details") or details:
            answer["videoDetails"] = {"videoId": A}
        return youtube.parse_video(answer, A)[0]

    def test_recorded_answers(self):
        for play, verdict in ((GONE, "removed"), (PRIVATE, "private"), (MEMBERS, "members_only"),
                              (PREMIUM, "available"), (FOR_KIDS, "available"), (THERE, "available")):
            self.assertEqual(self.verdict(play), verdict, play)

    def test_words_from_other_tools(self):
        for play, verdict in (
                (web_error("Video unavailable", "This video has been removed by the uploader"), "removed"),
                (web_error("Video unavailable", "This video is no longer available because the YouTube account "
                                                "associated with this video has been terminated."), "account_terminated"),
                (web_error("Video unavailable", "This video is no longer available due to a copyright claim by X"),
                 "removed"),
                (web_error("Video unavailable", "The uploader has not made this video available in your country",
                           "UNPLAYABLE"), "available"),
                (web_error("Private video", "Sign in if you've been granted access to this video", "LOGIN_REQUIRED"),
                 "private"),
                ({"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm your age"}, "available"),
                ({"status": "AGE_VERIFICATION_REQUIRED", "reason": "x"}, "available")):
            self.assertEqual(self.verdict(play), verdict, play)

    def test_what_decides_nothing(self):
        later = web_error("Video unavailable", "This content isn't available, try again later.")
        for play, verdict in ((BOT, "refused"), (later, "refused"),
                              ({"status": "ERROR", "errorScreen": {"playerCaptchaViewModel": {}}}, "refused"),
                              ({"status": "LOGIN_REQUIRED", "reason": "Please sign in"}, "unknown"),
                              ({"status": "UNPLAYABLE", "reason": "Video unavailable"}, "unknown"),
                              ({"status": "ERROR", "reason": "Something new"}, "unknown"), ({}, "unknown")):
            self.assertEqual(self.verdict(play), verdict, play)
        self.assertEqual(youtube.parse_video({}, A)[0], "unknown")
        self.assertEqual(youtube.parse_video({"playabilityStatus": THERE, "videoDetails": {"videoId": B}}, A)[0],
                         "refused")


class FetchTest(unittest.TestCase):
    def setUp(self):
        self.yt = FakeYouTube().start()
        self.visitors = {}

    def tearDown(self):
        self.yt.stop()

    def fetch(self, play: dict):
        self.yt.videos[A] = play
        self.yt.players.clear()
        return youtube.fetch_video(self.yt.url, A, self.visitors)

    def test_one_question_when_the_answer_is_clear(self):
        self.assertEqual(self.fetch(THERE)[0], "available")
        self.assertEqual(self.yt.players, [("VISIONOS", A)])
        self.assertEqual(self.fetch(PRIVATE)[0], "private")
        self.assertEqual(len(self.yt.players), 1)
        self.assertEqual(sum("visitor_id" in path for path in self.yt.requests), 1)

    def test_gone_is_asked_of_the_web_page_too(self):
        by = web_error("Video unavailable", "This video has been removed by the uploader")
        self.assertEqual(self.fetch({"VISIONOS": GONE, "WEB": by}),
                         ("removed", "Video unavailable. This video has been removed by the uploader."))
        self.assertEqual(self.fetch({"VISIONOS": GONE, "WEB": THERE})[0], "available")
        for refused in (BOT, {"status": 429}):
            self.assertEqual(self.fetch({"VISIONOS": GONE, "WEB": refused}), ("removed", "This video is unavailable."))

    def test_refused(self):
        self.assertEqual(self.fetch(BOT)[0], "refused")
        self.assertEqual(self.yt.players, [("VISIONOS", A)])   # not asked in another way
        self.assertEqual(self.visitors, {})
        with self.assertRaises(youtube.FeedError):
            self.fetch({"status": 429})


class ChecksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.ta = FakeTA(page_size=25).start()
        self.yt = FakeYouTube().start()
        self.events = Events(self.db)
        self.now = [1_800_000_000.0]
        self.said = []
        self.stopping = threading.Event()
        client = TubeArchivist(self.ta.url, "secret-token")
        self.lists = Lists(self.db, self.events, client, self.stopping)
        self.reindex = Reindexer(self.db, client, self.stopping, clock=lambda: self.now[0])
        self.visitors = {}
        for video_id in (A, B, C, D):
            self.ta.add_video(video_id, title=f"Title {video_id[0]}", channel_name="Alpha")
            self.yt.videos[video_id] = THERE

    def tearDown(self):
        self.stopping.set()
        self.ta.stop()
        self.yt.stop()
        self.db.close()
        self.tmp.cleanup()

    def update(self) -> None:
        """The first start of 0.31.0."""
        self.checks = self.lists.checks = connect_checks(
            self.db, self.events, lambda level, text: self.said.append((level, text)))
        self.checks.clock = lambda: self.now[0]
        self.db.execute("UPDATE removed_checks SET next=?", (self.now[0],))
        self.checks.reindex = self.reindex.add

    def mark(self, video_id: str, play: dict) -> None:
        self.ta.videos[video_id]["active"] = False
        self.yt.videos[video_id] = play
        self.lists.check_removed(force=True)

    def ask(self, seconds: float = 400) -> str | None:
        """The feed reader's next question, asked and reported."""
        self.now[0] += seconds
        job = self.checks.claim()
        if job is None:
            return None
        try:
            verdict, words = youtube.fetch_video(self.yt.url, job["video_id"], self.visitors)
        except youtube.FeedError as err:
            self.checks.report({**job, "status": "error", "error": str(err)})
        else:
            self.checks.report({**job, "status": "ok", "verdict": verdict, "words": words} if verdict != "refused"
                               else {**job, "status": "error", "error": words})
        return job["video_id"]

    def listed(self) -> dict:
        return {v["youtube_id"]: v["unavailable"]["reason"] for v in self.lists.removed_page()["videos"]}

    def told(self) -> list[dict]:
        return [e["data"] for e in self.events.after(0, 100) if e["type"] == "video_removed"]

    def test_the_first_time_every_one_without_news(self):
        self.mark(A, GONE)
        self.mark(B, THERE)
        self.mark(C, PRIVATE)
        before = len(self.told())
        self.update()
        self.assertEqual((self.listed(), self.lists.removed_page()["checking"]), ({}, 3))
        self.assertEqual({self.ask(), self.ask(), self.ask()}, {A, B, C})
        self.assertIsNone(self.ask())
        page = self.lists.removed_page()
        self.assertEqual((self.listed(), page["total"], page["checking"]), ({A: "removed", C: "private"}, 2, 0))
        self.assertEqual(len(self.told()), before)

    def test_a_new_one_is_listed_and_told_once_checked(self):
        self.lists.check_removed()
        self.update()
        self.mark(A, MEMBERS)
        self.assertEqual((self.listed(), self.told()), ({}, []))
        self.ask()
        self.assertEqual(self.listed(), {A: "members_only"})
        told = self.told()
        self.assertEqual([(t["youtube_id"], t["reason"], t["title"], t["channel"]) for t in told],
                         [(A, "members_only", "Title a", "Alpha")])
        self.assertIn("Magnificent", told[0]["words"])
        unavailable = self.lists.removed_page()["videos"][0]["unavailable"]
        self.assertEqual(set(unavailable), {"reason", "words", "since", "checked"})
        self.assertEqual(unavailable["since"], unavailable["checked"])

    def test_one_thats_there_is_never_told_and_goes_to_the_reindex_list(self):
        self.reindex.set(6, None)
        self.lists.check_removed()
        self.update()
        self.mark(A, THERE)
        self.ask()
        self.assertEqual((self.listed(), self.told()), ({}, []))
        self.assertEqual([v["youtube_id"] for v in self.reindex.on_the_list()["left"]], [A])
        self.reindex.run_once()
        self.assertEqual(self.ta.reindexed, [])              # it waits for the next one
        self.ta.add_video("new00000001", downloaded=int(self.now[0]))
        self.now[0] += 7 * HOUR
        self.reindex.run_once()
        self.assertEqual(self.ta.reindexed, [["new00000001", A]])
        self.assertTrue(self.ta.videos[A]["active"])

    def test_the_next_day_it_comes_off_when_its_back(self):
        self.lists.check_removed()
        self.update()
        self.mark(A, GONE)
        self.mark(B, PRIVATE)
        self.ask()
        self.ask()
        self.assertIsNone(self.ask(20 * HOUR))
        self.yt.videos[A] = THERE
        self.assertEqual({self.ask(4 * HOUR), self.ask()}, {A, B})
        self.assertEqual(self.listed(), {B: "private"})
        self.assertIsNone(self.ask(3 * 24 * HOUR))           # asked twice is enough
        self.assertEqual(len(self.told()), 2)
        self.yt.videos[A] = GONE                             # gone after all, a month on
        self.assertIsNone(self.ask(4 * 24 * HOUR))
        self.assertEqual(self.ask(24 * 24 * HOUR), A)
        self.assertEqual((self.listed(), len(self.told())), ({A: "removed", B: "private"}, 3))

    def test_refused_decides_nothing_and_waits(self):
        self.lists.check_removed()
        self.update()
        self.mark(A, BOT)
        self.ask()
        self.assertEqual((self.listed(), self.told()), ({}, []))
        self.assertIn("bot", self.checks.summary()["last"]["error"])
        self.assertIsNone(self.ask(0.2 * HOUR))
        self.assertEqual(self.ask(0.1 * HOUR), A)
        self.assertIsNone(self.ask(0.4 * HOUR))              # then half an hour
        self.yt.videos[A] = GONE
        self.assertEqual(self.ask(0.2 * HOUR), A)
        self.assertEqual(self.listed(), {A: "removed"})
        self.assertEqual(len(self.said), 2)                  # refused once, and the video

    def test_after_a_refusal_another_video_first(self):
        self.lists.check_removed()
        self.update()
        self.mark(A, BOT)
        self.mark(B, GONE)
        self.assertEqual([self.ask(), self.ask(0.3 * HOUR), self.ask()], [A, B, A])
        self.assertEqual(self.listed(), {B: "removed"})

    def test_one_every_five_minutes_or_so(self):
        self.lists.check_removed()
        self.update()
        for video in (A, B, C, D):
            self.mark(video, GONE)
        asked = []
        for _ in range(200):
            if self.ask(10):
                asked.append(self.now[0])
        gaps = [b - a for a, b in zip(asked, asked[1:])]
        self.assertEqual(len(gaps), 3)
        self.assertTrue(all(200 <= gap <= 410 for gap in gaps), gaps)

    def test_an_answer_it_doesnt_know(self):
        self.lists.check_removed()
        self.update()
        self.mark(A, {"status": "ERROR", "reason": "Something new"})
        self.mark(B, GONE)
        self.assertEqual({self.ask(), self.ask()}, {A, B})   # doesn't hold up the others
        self.assertEqual((self.listed(), self.lists.removed_page()["checking"]), ({B: "removed"}, 1))
        self.assertEqual(self.ask(6 * HOUR), A)

    def test_a_reindex_that_works_takes_it_off(self):
        self.lists.check_removed()
        self.update()
        self.mark(A, PRIVATE)
        self.ask()
        self.ta.videos[A]["active"] = True
        self.lists.check_removed(force=True)
        self.assertEqual((self.listed(), self.checks.summary()["marked"]), ({}, 0))
        self.mark(A, GONE)                                   # and gone again later is news again
        self.ask()
        self.assertEqual([t["reason"] for t in self.told()], ["private", "removed"])

    def test_only_the_one_handed_out_is_kept(self):
        self.lists.check_removed()
        self.update()
        self.mark(A, GONE)
        self.now[0] += 60
        self.assertEqual(self.checks.claim(), {"video_id": A})
        self.assertIsNone(self.checks.claim())
        self.assertFalse(self.checks.report({"video_id": B, "status": "ok", "verdict": "removed"}))
        self.assertEqual(self.ask(400), A)                   # a reader that died: handed out again

    def test_check_all(self):
        self.lists.check_removed()
        self.update()
        self.mark(A, GONE)
        self.ask()
        self.ask(25 * HOUR)
        self.assertIsNone(self.ask(48 * HOUR))
        self.assertEqual(self.checks.check_all(), 1)
        self.assertEqual(self.listed(), {A: "removed"})
        self.assertEqual(self.ask(), A)
        self.assertEqual(len(self.told()), 1)

    def set_up_kinds(self):
        self.lists.check_removed()
        self.update()
        for n, (video, play) in enumerate(((A, GONE), (B, PRIVATE), (C, MEMBERS), (D, MEMBERS))):
            self.ta.videos[video].update(media_size=10 ** (n + 9), published=f"2026-01-0{n + 1}")
            self.ta.videos[video]["player"]["duration"] = 100.5 + n
            self.mark(video, play)
        for _ in range(4):
            self.ask()

    def test_members_only_apart(self):
        """0.37.0, the Tubedroid chat's request of 2027-01-02."""
        self.set_up_kinds()

        def ids(**more):
            page = self.lists.removed_page(**more)
            return [v["youtube_id"] for v in page["videos"]], page["total"], page["more"]
        self.assertEqual(ids(), ([D, C, B, A], 4, False))
        self.assertEqual(ids(kind="unavailable"), ([B, A], 2, False))
        self.assertEqual(ids(kind="members_only"), ([D, C], 2, False))
        self.assertEqual(ids(kind="unavailable", size=1), ([B], 2, True))
        self.assertEqual(ids(kind="unavailable", size=1, page=2), ([A], 2, False))
        counts = {"removed": {"videos": 1, "media_size": 10 ** 9, "duration": 100.5},
                  "account_terminated": {"videos": 0, "media_size": 0, "duration": 0.0},
                  "private": {"videos": 1, "media_size": 10 ** 10, "duration": 101.5},
                  "members_only": {"videos": 2, "media_size": 11 * 10 ** 11, "duration": 206.0}}
        for kind in (None, "unavailable", "members_only"):
            self.assertEqual(self.lists.removed_page(size=1, kind=kind)["counts"], counts)

    def test_members_only_is_asked_about_every_week(self):
        self.set_up_kinds()
        self.assertEqual({self.ask(24 * HOUR)} | {self.ask() for _ in range(3)}, {A, B, C, D})
        self.assertIsNone(self.ask(6 * 24 * HOUR))
        self.yt.videos[C] = THERE                            # opened to everybody
        self.assertEqual({self.ask(25 * HOUR), self.ask()}, {C, D})
        self.assertIsNone(self.ask())
        self.assertEqual(self.listed(), {A: "removed", B: "private", D: "members_only"})
        self.assertEqual(self.ask(7 * 24 * HOUR), D)
        self.assertEqual(len(self.told()), 4)

    def test_from_members_only_to_gone_is_told(self):
        self.lists.check_removed()
        self.mark(A, MEMBERS)
        self.update()                                        # marked before the coordinator checked: no news
        before = len(self.told())
        self.ask()
        self.ask(25 * HOUR)
        self.assertEqual(len(self.told()), before)
        since = self.lists.removed_page()["videos"][0]["unavailable"]["since"]
        self.yt.videos[A] = PRIVATE
        self.assertEqual(self.ask(8 * 24 * HOUR), A)
        told = self.told()[before:]
        self.assertEqual([(t["youtube_id"], t["reason"], t["was"]) for t in told], [(A, "private", "members_only")])
        unavailable = self.lists.removed_page(kind="unavailable")["videos"][0]["unavailable"]
        self.assertGreater(unavailable["since"], since)      # from when it's unavailable
        self.yt.videos[A] = GONE                             # asked again a day later, as any new one
        self.assertEqual(self.ask(25 * HOUR), A)
        self.assertEqual(self.listed(), {A: "removed"})
        self.assertIsNone(self.ask(30 * 24 * HOUR))
        self.assertEqual(len(self.told()), before + 1)       # from one kind of gone to another isn't news

    def test_the_first_told_has_no_was(self):
        self.set_up_kinds()
        self.assertEqual([t["was"] for t in self.told()], [None] * 4)

    def test_at_the_update_members_only_is_asked_about_again(self):
        self.set_up_kinds()
        self.db.execute("UPDATE removed_checks SET next=NULL")
        start = self.now[0]
        RemovedChecks(self.db, clock=lambda: start)
        due = {row["youtube_id"]: row["next"] for row in self.db.all("SELECT youtube_id, next FROM removed_checks")}
        self.assertEqual((due[A], due[B]), (None, None))
        self.assertTrue(all(0 <= due[v] - start <= 7 * 24 * HOUR for v in (C, D)), due)

    def test_the_notification_says_which(self):
        def title(reason):
            return message_for({"type": "video_removed", "data": {"title": "x", "channel": "Alpha", "reason": reason}},
                               None)["title"]
        self.assertEqual([title(r) for r in ("removed", "account_terminated", "private", "members_only")],
                         ["Removed from YouTube: Alpha", "Removed from YouTube: Alpha",
                          "Private on YouTube now: Alpha", "Members only on YouTube now: Alpha"])

    def test_through_the_api_with_the_feed_reader(self):
        self.lists.check_removed()
        self.update()
        self.checks.clock = time.time
        cfg = make_config(self.ta.url, self.yt.url, self.tmp.name, ta_token=None)
        auth, devices = Auth(cfg, self.db), Devices(self.db)
        watcher = Watcher(cfg, self.db, ta=TubeArchivist(cfg.ta_url, auth.token))
        watcher.last_loop = time.time() + 10 ** 9
        services = web.Services(Connections(self.db), lists=self.lists)
        services.removed_checks = self.checks
        server = web.make_server(cfg, self.db, watcher, auth, devices, services)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        try:
            browser = Browser(port)
            browser.post("/setup", {"password": "correct horse", "password2": "correct horse", "token": "secret-token"})
            self.mark(A, {"VISIONOS": GONE, "WEB": web_error("Video <b>unavailable", "Removed by the uploader")})
            self.db.execute("UPDATE removed_checks SET next=0")
            token = devices.create("ta-feedwatch", "feeds")[1]
            reader = FeedReader(cfg, CoordinatorClient(f"http://127.0.0.1:{port}"), token=token)
            self.assertIn("1 still to be checked", browser.get("/settings")[2])
            self.assertTrue(reader.read_one(wait=0))
            self.assertEqual(self.listed(), {A: "removed"})
            self.assertFalse(reader.read_one(wait=0))
            page = browser.get("/settings")[2]
            self.assertIn("By the coordinator's own check: 1 gone.", page)
            self.assertIn("Check every removed video on YouTube again", page)
            browser.post("/settings/lists", {"check": "1"})
            self.assertLessEqual(self.db.one("SELECT next FROM removed_checks")["next"], time.time())

            def call(method, path, body=None, kind="app"):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request(method, path, json.dumps(body) if body is not None else None,
                             {"Authorization": f"Bearer {token if kind == 'feeds' else app}"})
                response = conn.getresponse()
                return response.status, json.loads(response.read() or b"null")
            app = devices.create("Pixel", "app")[1]
            self.assertIn("removed_checked", call("GET", "/api/ping")[1]["features"])
            self.assertIn("removed_kinds", call("GET", "/api/ping")[1]["features"])
            self.assertEqual(call("GET", "/api/removed?kind=members_only")[1]["total"], 0)
            self.assertEqual(call("GET", "/api/removed?kind=unavailable&size=1")[1]["counts"]["removed"]["videos"], 1)
            self.assertEqual(call("GET", "/api/removed?kind=private")[1]["code"], "bad_request")
            answer = call("GET", "/api/removed")[1]
            self.assertEqual((answer["total"], answer["checking"], answer["videos"][0]["unavailable"]["words"]),
                             (1, 0, "Video <b>unavailable. Removed by the uploader."))
            self.assertEqual(call("POST", "/api/feeds/video", {"status": "ok"})[0], 403)
            self.assertEqual(call("POST", "/api/feeds/video", {"status": "x"}, "feeds")[0], 400)
        finally:
            watcher.stop()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
