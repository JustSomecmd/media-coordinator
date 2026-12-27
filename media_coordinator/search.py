"""Search that forgives typos (0.28.0, the Tubedroid chat's request of 2026-12-27): channels' and
playlists' names and videos' titles.

TubeArchivist's own search forgives nothing in the last word typed, and mixes everything into 30
results. Here every different word of all names and titles is kept in memory with what it's in, so
only those words are compared with what's typed. The titles and the videos' objects come from the
whole read of TubeArchivist's videos and its look at new downloads (lists.py), so an answer asks
TubeArchivist nothing.

Matching (the contract has the rules, the library follows them): every word typed has to be a word of
the name, the beginning of one, or nearly one. A cost says how well: a typo is TYPO, a beginning
rather than a whole word is 1, and a whole word 0.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import unicodedata
from bisect import bisect_left
from collections import defaultdict

from .events import iso
from .ta import TAError

log = logging.getLogger("media_coordinator")

QUERY_MAX = 200                  # characters looked at
WORDS_MAX = 12                   # words looked at
LIMIT_MAX = 100
TYPO = 1000                      # the cost of a typo; a beginning costs 1
PLAYLISTS_FRESH = 60.0           # read again in the background when asked after this long
PLAYLISTS_EVERY = 1800.0         # and by itself
GATHER = 1.0
KEPT_WORDS = 400                 # typed words whose matches are kept

APOSTROPHES = dict.fromkeys(map(ord, "'’‘ʼ`´ʻ′＇"))
LETTERS = {ord(a): b for a, b in (("ø", "o"), ("ł", "l"), ("đ", "d"), ("ð", "d"), ("þ", "th"), ("æ", "ae"),
                                  ("œ", "oe"), ("ı", "i"))}
# Written without spaces: Thai, Lao, Burmese, Khmer, kana and Chinese characters.
UNSPACED = re.compile("[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff"
                      "\uf900-\ufaff\U00020000-\U0003ffff]")
FIGURE = re.compile(r"\d")


def plain(text) -> str:
    """Small letters, accents off, apostrophes dropped, other punctuation as single spaces."""
    if not isinstance(text, str):
        return ""
    text = unicodedata.normalize("NFKD", text.translate(APOSTROPHES).casefold()).casefold().translate(LETTERS)
    text = "".join(c for c in text if not "\u0300" <= c <= "\u036f")
    text = unicodedata.normalize("NFC", text)
    return " ".join("".join(c if c.isalnum() or unicodedata.category(c)[0] == "M" else " " for c in text).split())


def forgiven(word: str) -> int:
    """How many typos are forgiven in a word as typed."""
    if len(word) < 4 or FIGURE.search(word) or UNSPACED.search(word):
        return 0
    return 1 if len(word) < 8 else 2


def mask(word: str) -> int:
    """Which letters a word has, a bit each."""
    bits = 0
    for c in word:
        n = ord(c) - 97
        bits |= 1 << (n if 0 <= n < 26 else 26 + n % 38)
    return bits


def typos(typed: str, most: int):
    """A function giving a word's (typos from the whole word, typos from its nearest beginning), counting
    a letter wrong, missing or too many, or two neighbours swapped, as one. Bit by bit, as in Hyyrö's
    "A bit-vector algorithm for computing Levenshtein and Damerau edit distances" (2003)."""
    size = len(typed)
    full, top = (1 << size) - 1, 1 << (size - 1)
    where: dict[str, int] = defaultdict(int)
    for n, c in enumerate(typed):
        where[c] |= 1 << n
    where = dict(where)
    longest = size + most

    def measure(word: str) -> tuple[int, int]:
        up, down, diagonal, before, score, least = full, 0, 0, 0, size, size
        for c in word[:longest + 1]:
            here = where.get(c, 0)
            swapped = ((~diagonal & here) << 1) & before
            diagonal = ((((here & up) + up) ^ up) | here | down | swapped) & full
            more = (down | ~(diagonal | up)) & full
            less = diagonal & up
            if more & top:
                score += 1
            elif less & top:
                score -= 1
            more = ((more << 1) | 1) & full
            up = ((less << 1) | ~(diagonal | more)) & full
            down = more & diagonal
            before = here
            if score < least:
                least = score
        return (score if len(word) <= longest else most + 1), least
    return measure


class Words:
    """Names or titles by their words. Two neighbouring words, and all of a name's, count as one too."""

    def __init__(self, texts: list[str], whole_names: bool = False):
        self.texts = texts
        singles: dict[str, list[int]] = defaultdict(list)
        joined: dict[str, list[int]] = defaultdict(list)
        self.unspaced: list[tuple[int, str]] = []
        for n, text in enumerate(texts):
            words = text.split()
            for word in set(words):
                singles[word].append(n)
            pairs = {a + b for a, b in zip(words, words[1:])}
            if whole_names and len(words) > 2:
                pairs.add("".join(words))
            for word in pairs:
                joined[word].append(n)
            if UNSPACED.search(text):
                self.unspaced.append((n, text.replace(" ", "")))
        self.singles, self.joined = dict(singles), dict(joined)
        self.in_order = sorted(self.singles), sorted(self.joined)
        # By length, for typos: (letters, word); words with a figure, or written without spaces, never are.
        self.by_length: tuple[dict, dict] = ({}, {})
        for words, lengths in zip((self.singles, self.joined), self.by_length):
            for word in words:
                if len(word) > 2 and not FIGURE.search(word) and not UNSPACED.search(word):
                    lengths.setdefault(len(word), []).append((mask(word), word))
        self.kept: dict[tuple, tuple[dict, dict]] = {}

    def find(self, typed: str, last: bool, glued: bool = False) -> tuple[dict[int, int], dict[str, int]]:
        """What the typed word matches: {name's number: cost} and {word: cost}. The last word may be
        nearly the beginning of a longer one too. One `glued` from neighbours as typed is nearly a single
        word of a name, never nearly two: that would forgive more than its words do by themselves."""
        held = self.kept.get((typed, last, glued))
        if held is not None:
            return held
        words: dict[str, int] = {}
        most = forgiven(typed)
        if most:
            measure, letters = typos(typed, most), mask(typed)
            for table, lengths in enumerate(self.by_length[:1] if glued else self.by_length):
                beginnings = last and table == 0
                for length, group in lengths.items():
                    if length < len(typed) - most or (length > len(typed) + most and not beginnings):
                        continue
                    # A typo adds or takes away one letter at most, so most words needn't be measured.
                    if beginnings:
                        near = [w for m, w in group if (letters & ~m).bit_count() <= most]
                    else:
                        near = [w for m, w in group if (letters & ~m).bit_count() <= most
                                and (m & ~letters).bit_count() <= most]
                    for word in near:
                        whole, beginning = measure(word)
                        cost = whole * TYPO if whole <= most else None
                        if beginnings and beginning <= most and (cost is None or beginning < whole):
                            cost = beginning * TYPO + 1
                        if cost is not None and cost < words.get(word, cost + 1):
                            words[word] = cost
        for in_order in self.in_order:
            n = bisect_left(in_order, typed)
            while n < len(in_order) and in_order[n].startswith(typed):
                words[in_order[n]] = 0 if in_order[n] == typed else 1
                n += 1
        found: dict[int, int] = {}
        for word, cost in sorted(words.items(), key=lambda item: -item[1]):      # the best is written last
            for table in (self.singles, self.joined):
                if word in table:
                    found.update(dict.fromkeys(table[word], cost))
        if UNSPACED.search(typed):
            found.update({n: 0 for n, text in self.unspaced if typed in text})
        if len(self.kept) > KEPT_WORDS:
            self.kept.clear()
        self.kept[(typed, last, glued)] = found, words
        return found, words


class Query:
    def __init__(self, text: str):
        self.words = plain(text[:QUERY_MAX]).split()[:WORDS_MAX]
        size = len(self.words)
        spans = [(n, n + 1) for n in range(size)] + [(n, n + 2) for n in range(size - 1)]
        if size > 2:
            spans.append((0, size))
        self.spans = [(a, b, "".join(self.words[a:b]), b == size) for a, b in spans]

    def names(self, index: Words) -> list[tuple[int, int, int]]:
        """(cost, 0 for the words next to each other as typed, the name's number) of every name found."""
        return self.titles(index, None, None, None)

    def titles(self, index: Words, channels: Words | None, channel_of: list[int] | None,
               videos_of: list[set[int]] | None) -> list[tuple[int, int, int]]:
        """As names(), where words may also be in the video's channel's name, but not all of them."""
        size = len(self.words)
        if not size:
            return []
        found = [(a, b, *index.find(typed, last, b - a > 1)) for a, b, typed, last in self.spans]
        if size == 1:
            return [(cost, 0, n) for n, cost in found[0][2].items()]
        by_channel = [channels.find(typed, last, b - a > 1)[0] for a, b, typed, last in self.spans] if channels \
            else [{}] * len(found)
        # Every word typed has to be somewhere: what's found by one of the spans over each.
        possible: list[set[int]] = []
        for n in range(size):
            here: set[int] = set()
            for (a, b, costs, _), names in zip(found, by_channel):
                if a <= n < b:
                    here.update(costs)
                    for channel in names:
                        here |= videos_of[channel]
            possible.append(here)
        possible.sort(key=len)
        both = possible[0].intersection(*possible[1:])
        words_of = [words for _, _, _, words in found[:size]]
        together = "".join(self.words)
        far = TYPO * TYPO
        results = []
        for n in both:
            channel = channel_of[n] if channel_of is not None else None
            # The cheapest way to the end from each word, with and without a word in the title so far.
            inside, outside = [far] * (size + 1), [far] * (size + 1)
            outside[0] = 0
            for start in range(size):
                if inside[start] == far and outside[start] == far:
                    continue
                for (a, b, costs, _), names in zip(found, by_channel):
                    if a != start:
                        continue
                    cost = costs.get(n)
                    if cost is not None:
                        inside[b] = min(inside[b], min(inside[a], outside[a]) + cost)
                    cost = names.get(channel)
                    if cost is not None:
                        inside[b] = min(inside[b], inside[a] + cost)
                        outside[b] = min(outside[b], outside[a] + cost)
            if inside[size] < far:
                results.append((inside[size], self._apart(index.texts[n], words_of, together), n))
        return results

    @staticmethod
    def _apart(text: str, words_of: list[dict], together: str) -> int:
        words = text.split()
        size = len(words_of)
        for start in range(len(words) - size + 1):
            if all(words[start + n] in words_of[n] for n in range(size)):
                return 0
        return 0 if together in text.replace(" ", "") else 1


class Library:
    """Everything searched, as it was at one moment: never changed, only replaced."""

    def __init__(self, videos: list[tuple], names: dict[str, str]):
        self.channel_ids = sorted(names)
        number = {channel_id: n for n, channel_id in enumerate(self.channel_ids)}
        self.channels = Words([plain(names[c]) for c in self.channel_ids], whole_names=True)
        self.ids = [v[0] for v in videos]
        self.newest = [v[3] or 0.0 for v in videos]
        self.channel_of = [number.get(v[1], -1) for v in videos]
        self.videos_of: list[set[int]] = [set() for _ in self.channel_ids]
        for n, channel in enumerate(self.channel_of):
            if channel >= 0:
                self.videos_of[channel].add(n)
        self.titles = Words([plain(v[2]) for v in videos])


class Search(threading.Thread):
    def __init__(self, db, ta, lists, videos, stopping: threading.Event, clock=time.time):
        super().__init__(name="search", daemon=True)
        self.db = db
        self.ta = ta
        self.lists = lists
        self.videos = videos             # VideoLookup, for the coordinator's places over `player`
        self.stopping = stopping
        self.clock = clock
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.library: Library | None = None
        self.changed = True              # the library is behind what's kept
        self.playlists: tuple[float, list[dict], Words] | None = None
        self.playlists_wanted = True

    # -- keeping up ----------------------------------------------------------------------------

    def look_soon(self) -> None:
        """What's searched changed: a whole read, a new download, a channel's name."""
        self.changed = True
        self.wake.set()

    def on_event(self, event: dict) -> None:
        if event.get("type") == "playlist_changed":
            self.playlists_wanted = True
            self.wake.set()

    def build(self) -> Library:
        with self.lock:
            if self.library is None or self.changed:
                self.changed = False
                videos = [tuple(r) for r in self.db.all(
                    "SELECT youtube_id, channel_id, title, downloaded FROM channel_videos WHERE title IS NOT NULL")]
                names = {r["channel_id"]: r["name"] for r in self.db.all(
                    "SELECT channel_id, name FROM channel_sizes WHERE name IS NOT NULL")}
                self.library = Library(videos, names)
            return self.library

    def read_playlists(self) -> None:
        self.playlists_wanted = False
        items = []
        for playlist in self.ta.playlists():
            entries = [e for e in playlist.get("playlist_entries") or [] if isinstance(e, dict)]
            entry = {**playlist, "entry_count": len(entries),
                     "downloaded_count": sum(1 for e in entries if e.get("downloaded"))}
            if playlist.get("playlist_type") != "custom":
                entry.pop("playlist_entries", None)       # as in GET /api/playlists
            items.append(entry)
        held = self.playlists
        words = held[2] if held and [p.get("playlist_name") for p in held[1]] == [
            p.get("playlist_name") for p in items] else Words([plain(p.get("playlist_name")) for p in items], True)
        self.playlists = (self.clock(), items, words)

    def indexed(self) -> str | None:
        """When the videos were last read whole; None until that kept their titles."""
        read = self.db.get_meta("channel_videos_read")
        return iso(float(read)) if read and self.db.get_meta("channel_videos_titles") else None

    def run(self) -> None:
        while not self.stopping.is_set():
            try:
                if self.changed:
                    self.build()
                held = self.playlists
                if self.ta.has_token() and (self.playlists_wanted or held is None
                                            or self.clock() - held[0] > PLAYLISTS_EVERY):
                    self.read_playlists()
            except TAError as err:
                log.info("Search: the playlists: %s", err)
            except Exception:  # noqa: BLE001 - keep the thread going
                log.exception("Search went wrong")
            self.wake.wait(60)
            if self.stopping.wait(GATHER):
                return
            self.wake.clear()

    # -- asking --------------------------------------------------------------------------------

    def find(self, text: str, channels: int = 10, playlists: int = 10, videos: int = 30, videos_page: int = 1) -> dict:
        query = Query(text)
        library = self.library or self.build()           # the last one, while a new one is made
        answer: dict = {"q": text, "channels": [], "playlists": [], "videos": [],
                        "total": {}, "exact": {}, "indexed": self.indexed()}

        def shown(kind: str, limit: int, found: list, order, page: int = 1) -> list[tuple[int, bool]]:
            answer["total"][kind] = len(found)
            answer["exact"][kind] = sum(1 for f in found if f[0] < TYPO)
            found.sort(key=lambda f: (f[0], f[1], order(f[2])))
            return [(f[2], f[0] >= TYPO) for f in found[(page - 1) * limit:page * limit]]

        picked = shown("channels", channels, query.names(library.channels) if channels else [],
                       lambda n: (-len(library.videos_of[n]), library.channels.texts[n], library.channel_ids[n]))
        if picked:
            ids = {library.channel_ids[n] for n, _ in picked}
            sizes = {c["channel_id"]: c for c in self.lists.channel_sizes(only=ids)["channels"]}
            answer["channels"] = [{**sizes[c], "videos": len(library.videos_of[n]), "near": near} for n, near in picked
                                  if (c := library.channel_ids[n]) in sizes]

        held = self.playlists
        if held is not None and playlists and self.clock() - held[0] > PLAYLISTS_FRESH:
            self.playlists_wanted = True                 # for the next letter typed
            self.wake.set()
        items = held[1] if held else []
        picked = shown("playlists", playlists, query.names(held[2]) if held and playlists else [],
                       lambda n: (-items[n]["downloaded_count"], -items[n]["entry_count"], held[2].texts[n], n))
        answer["playlists"] = [{"playlist": items[n], "near": near} for n, near in picked]

        found = query.titles(library.titles, library.channels, library.channel_of, library.videos_of) if videos else []
        picked = shown("videos", videos, found, lambda n: (-library.newest[n], library.ids[n]), videos_page)
        objects = self._objects([library.ids[n] for n, _ in picked])
        answer["videos"] = [{**objects[v], "near": near} for n, near in picked if (v := library.ids[n]) in objects]
        return answer

    def _objects(self, youtube_ids: list[str]) -> dict[str, dict]:
        marks = ",".join("?" * len(youtube_ids))
        rows = self.db.all(f"SELECT youtube_id, video FROM video_objects WHERE youtube_id IN ({marks})",
                           tuple(youtube_ids)) if youtube_ids else []
        return {r["youtube_id"]: self.videos.fresh(r["youtube_id"], json.loads(r["video"])) for r in rows}
