"""YouTube's channel feeds, and what a channel's own page says about it.

A channel's feed lists its 15 newest uploads. Every channel also has playlists that YouTube
keeps by itself, named after the channel's ID with "UC" swapped for a prefix: UU for every
upload, UULF for videos only, UUSH for Shorts and UULV for live streams. Their feeds work
the same way (/feeds/videos.xml?playlist_id=...), so a channel can be watched for only the
kinds of upload TubeArchivist is set to download.

Since December 2025 people have reported the feed address answering 404 or 500 for random
channels at times, while the same address works in a browser. A failed feed is tried again at
its next turn.

The feeds don't have a channel's subscriber count, so that's read as youtube.com's own pages read
it (0.26.0): `POST /youtubei/v1/browse` with the channel's ID, which needs no key and no account.
It isn't documented, so its answer can change; `parse_channel()` goes by the words of the numbers
("2.51M subscribers") rather than only by where they stand. Its shape follows yt-dlp, Invidious,
YouTube.js and the answers recorded in NewPipeExtractor's tests in October 2026.
"""

from __future__ import annotations

import json
import re
import socket
import zlib
from dataclasses import dataclass
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from . import VERSION

KINDS = ("all", "videos", "shorts", "streams")
PREFIXES = {"all": "UU", "videos": "UULF", "shorts": "UUSH", "streams": "UULV"}
KIND_LABELS = {"all": "everything", "videos": "videos", "shorts": "Shorts", "streams": "live streams"}

CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
}
MAX_FEED = 2 * 1024 * 1024
USER_AGENT = f"Mozilla/5.0 (compatible; ta-feedwatch/{VERSION})"

# As youtube.com's own page asks for a channel's Videos tab.
WEB_CLIENT = {"clientName": "WEB", "clientVersion": "2.20261019.01.00", "hl": "en", "gl": "US",
              "platform": "DESKTOP", "utcOffsetMinutes": 0}
WEB_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) Gecko/20100101 Firefox/140.0"
VIDEOS_TAB = "EgZ2aWRlb3PyBgQKAjoA"
MAX_PAGE = 8 * 1024 * 1024
COUNT = r"(no|[\d.,]+)\s*(k|m|b|thousand|million|billion)?\s+"
SUBSCRIBERS = re.compile(COUNT + r"subscribers?", re.I)
VIDEOS = re.compile(COUNT + r"videos?", re.I)
VIEWS = re.compile(COUNT + r"views?", re.I)
UNITS = {"k": 10 ** 3, "thousand": 10 ** 3, "m": 10 ** 6, "million": 10 ** 6, "b": 10 ** 9, "billion": 10 ** 9}


class FeedError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Entry:
    video_id: str
    channel_id: str | None
    title: str
    published: str | None


@dataclass(frozen=True)
class FeedResult:
    entries: list[Entry] | None  # None when the feed hasn't changed (304)
    etag: str | None
    last_modified: str | None


def playlist_id(channel_id: str, kind: str) -> str:
    return PREFIXES[kind] + channel_id[2:]


def feed_url(base: str, channel_id: str, kind: str) -> str:
    if kind == "all":
        return f"{base}/feeds/videos.xml?" + urlencode({"channel_id": channel_id})
    return f"{base}/feeds/videos.xml?" + urlencode({"playlist_id": playlist_id(channel_id, kind)})


def video_ref(video_id: str, kind: str) -> str:
    """What to hand TubeArchivist: a Shorts address makes it file the video as a Short at once."""
    if kind == "shorts":
        return f"https://www.youtube.com/shorts/{video_id}"
    return video_id


def parse_feed(data: bytes) -> list[Entry]:
    head = data.lstrip()[:200].lower()
    if not (head.startswith(b"<?xml") or head.startswith(b"<feed")):
        raise FeedError("YouTube answered with a page, not a feed")
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError as err:
        raise FeedError(f"the feed can't be read: {err}") from err
    if root.tag != f"{{{NS['atom']}}}feed":
        raise FeedError("YouTube answered with something other than a feed")
    entries = []
    for node in root.findall("atom:entry", NS):
        video_id = (node.findtext("yt:videoId", default="", namespaces=NS) or "").strip()
        if not VIDEO_ID.fullmatch(video_id):
            continue
        entries.append(Entry(
            video_id=video_id,
            channel_id=(node.findtext("yt:channelId", default="", namespaces=NS) or "").strip() or None,
            title=(node.findtext("atom:title", default="", namespaces=NS) or "").strip(),
            published=(node.findtext("atom:published", default="", namespaces=NS) or "").strip() or None,
        ))
    return entries


def fetch_feed(url: str, etag: str | None = None, last_modified: str | None = None,
               timeout: float = 20) -> FeedResult:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/atom+xml, application/xml;q=0.9, */*;q=0.1",
        # YouTube's answer to EU visitors without a consent cookie can be its consent page;
        # TubeArchivist sends the same cookie for the same reason.
        "Cookie": "SOCS=CAI",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    try:
        with urlopen(Request(url, headers=headers), timeout=timeout) as response:
            data = response.read(MAX_FEED + 1)
            new_etag = response.headers.get("ETag")
            new_modified = response.headers.get("Last-Modified")
    except HTTPError as err:
        if err.code == 304:
            return FeedResult(None, etag, last_modified)
        raise FeedError(f"YouTube answered {err.code}", err.code) from err
    except (URLError, socket.timeout, ConnectionError, OSError) as err:
        raise FeedError(f"YouTube can't be reached: {getattr(err, 'reason', err)}") from err
    if len(data) > MAX_FEED:
        raise FeedError("the feed is larger than a feed should be")
    return FeedResult(parse_feed(data), new_etag, new_modified)


# -- a channel's own page -------------------------------------------------------------------------

def _browse(base: str, body: dict, visitor: str | None = None, timeout: float = 20) -> dict:
    client = {**WEB_CLIENT, **({"visitorData": visitor} if visitor else {})}
    request = Request(f"{base}/youtubei/v1/browse?prettyPrint=false", method="POST",
                      data=json.dumps({"context": {"client": client}, **body}).encode(), headers={
                          "Content-Type": "application/json", "Accept": "application/json",
                          "Accept-Encoding": "gzip", "User-Agent": WEB_AGENT, "Origin": base, "Referer": base + "/",
                          "X-YouTube-Client-Name": "1", "X-YouTube-Client-Version": WEB_CLIENT["clientVersion"],
                          "Cookie": "SOCS=CAI"})
    try:
        with urlopen(request, timeout=timeout) as response:
            data = response.read(MAX_PAGE + 1)
            if (response.headers.get("Content-Encoding") or "").lower() == "gzip":
                data = zlib.decompressobj(31).decompress(data, MAX_PAGE + 1)
    except HTTPError as err:
        raise FeedError(f"YouTube answered {err.code} for a channel's page", err.code) from err
    except (URLError, socket.timeout, ConnectionError, OSError, zlib.error) as err:
        raise FeedError(f"YouTube can't be reached: {getattr(err, 'reason', err)}") from err
    if len(data) > MAX_PAGE:
        raise FeedError("the channel's page is larger than one should be")
    try:
        answer = json.loads(data)
    except ValueError as err:
        raise FeedError("YouTube answered with something other than a channel's page") from err
    if not isinstance(answer, dict):
        raise FeedError("YouTube answered with something other than a channel's page")
    return answer


def _dig(node, *path):
    for key in path:
        if isinstance(node, dict):
            node = node.get(key)
        elif isinstance(node, list) and isinstance(key, int) and key < len(node):
            node = node[key]
        else:
            return None
    return node


def _walk(node, skip: tuple = ()):
    """Every (key, value) under a node, in the page's order, leaving out what's under `skip`."""
    stack = [(None, node)]
    while stack:
        key, value = stack.pop()
        yield key, value
        if isinstance(value, dict):
            stack.extend(reversed([(k, v) for k, v in value.items() if k not in skip]))
        elif isinstance(value, list):
            stack.extend(reversed([(key, v) for v in value]))


def _text(node) -> str:
    """The words of YouTube's text objects: a plain one, {"content"}, {"simpleText"} or {"runs"}."""
    if isinstance(node, dict):
        node = node.get("content") or node.get("simpleText") or "".join(
            str(run.get("text") or "") for run in node.get("runs") or [] if isinstance(run, dict))
    return node.strip() if isinstance(node, str) else ""


def _count(pattern: re.Pattern, text) -> tuple[int, bool] | None:
    """(the number, whether it's rounded) when the text is only that count, such as "2.51M subscribers"."""
    match = pattern.fullmatch(text.strip()) if isinstance(text, str) else None
    if not match:
        return None
    number, unit = match.group(1).lower(), (match.group(2) or "").lower()
    if number == "no":
        return 0, False
    try:
        if unit:
            return round(float(number.replace(",", "")) * UNITS[unit]), True
        return int(re.sub(r"[.,]", "", number)), False
    except ValueError:
        return None


def _joined(text: str) -> str | None:
    text = re.sub(r"^joined\s+", "", text.strip(), flags=re.I)
    for form in ("%b %d, %Y", "%d %b %Y", "%B %d, %Y", "%d %B %Y"):
        try:
            return datetime.strptime(text, form).date().isoformat()
        except ValueError:
            pass
    return None


def parse_channel(page: dict, channel_id: str) -> dict:
    """What a channel's page says: its subscribers (None when it shows no count), its videos and
    whether that number is rounded, `unavailable` with YouTube's words when it isn't there any more, and
    the token its About panel is asked with."""
    found = {"subscribers": None, "videos": None, "videos_rounded": False, "unavailable": None, "about_token": None}
    for alert in page.get("alerts") or []:
        alert = _dig(alert, "alertRenderer")
        if isinstance(alert, dict) and alert.get("type") == "ERROR":
            return {**found, "unavailable": (_text(alert.get("text")) or "YouTube doesn't give this channel")[:300]}
    owner = _dig(page, "metadata", "channelMetadataRenderer", "externalId")
    if owner and owner != channel_id:
        return {**found, "unavailable": f"YouTube sends it on to another channel ({str(owner)[:40]})"}
    header = page.get("header")
    if not isinstance(header, dict):
        for key, _ in _walk(page.get("contents")):
            if key == "channelAgeGateRenderer":      # an age-restricted channel shows no numbers
                return found
        raise FeedError("a channel's page has changed: there's no header to read")
    # A channel can call itself or describe itself as anything, so its own words are left out.
    for key, value in _walk(header, skip=("title", "pageTitle", "description", "descriptionPreviewViewModel",
                                          "tagline", "channelHandleText")):
        if isinstance(value, str):
            if found["subscribers"] is None and (count := _count(SUBSCRIBERS, value)):
                found["subscribers"] = count[0]
            elif found["videos"] is None and (count := _count(VIDEOS, value)):
                found["videos"], found["videos_rounded"] = count
    for key, value in _walk(header):
        if key == "continuationCommand" and isinstance(value, dict) and isinstance(value.get("token"), str):
            found["about_token"] = value["token"]
            break
    return found


def parse_about(page: dict) -> dict | None:
    """A channel's About panel: exact videos and total views, the day it joined and its country."""
    for key, value in _walk(page):
        if key == "aboutChannelViewModel" and isinstance(value, dict):
            videos = _count(VIDEOS, _text(value.get("videoCountText")))
            views = _count(VIEWS, _text(value.get("viewCountText")))
            return {"videos": videos[0] if videos and not videos[1] else None,
                    "views": views[0] if views else None,
                    "joined": _joined(_text(value.get("joinedDateText"))),
                    "country": _text(value.get("country"))[:80] or None}
    return None


def fetch_channel(base: str, channel_id: str, about: bool = False, gap=lambda: None, timeout: float = 20) -> dict:
    """A channel's page, and with `about` its About panel (a second request, `gap()` before it).
    `about` in the answer is None when it wasn't asked or couldn't be read."""
    page = _browse(base, {"browseId": channel_id, "params": VIDEOS_TAB}, timeout=timeout)
    found = parse_channel(page, channel_id)
    token = found.pop("about_token")
    found["about"] = None
    if about and token:
        gap()
        try:
            found["about"] = parse_about(_browse(
                base, {"continuation": token}, _dig(page, "responseContext", "visitorData"), timeout))
        except FeedError:
            pass                                     # the count is what matters; asked again next time
    return found
