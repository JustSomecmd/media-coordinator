"""YouTube's channel feeds, and the Data API as a fallback when a feed fails.

A channel's feed lists its 15 newest uploads. Every channel also has playlists that YouTube
keeps by itself, named after the channel's ID with "UC" swapped for a prefix: UU for every
upload, UULF for videos only, UUSH for Shorts and UULV for live streams. Their feeds work
the same way (/feeds/videos.xml?playlist_id=...), so a channel can be watched for only the
kinds of upload TubeArchivist is set to download.

Since December 2025 people have reported the feed address answering 404 or 500 for random
channels at times, while the same address works in a browser. A failed feed is tried again at
its next turn, and with a Data API key (the coordinator's Settings page, or YOUTUBE_API_KEY), the same playlist is read from the Data API instead
(playlistItems.list, 1 unit of the daily 10,000 per call).
"""

from __future__ import annotations

import json
import re
import socket
from dataclasses import dataclass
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


def _api(base: str, key: str, resource: str, params: dict, timeout: float) -> dict:
    request = Request(f"{base}/youtube/v3/{resource}?{urlencode({**params, 'key': key})}",
                      headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read(MAX_FEED))
    except HTTPError as err:
        # Never put the address in a message: it holds the key.
        reason = ""
        try:
            reason = str(json.loads(err.read(65536)).get("error", {}).get("message") or "")
            reason = re.sub(r"<[^>]+>", "", reason).replace(key, "(the key)")[:400]
        except (ValueError, AttributeError):
            pass
        raise FeedError(f"the Data API answered {err.code}" + (f": {reason}" if reason else ""), err.code) from err
    except (URLError, socket.timeout, ConnectionError, OSError, ValueError) as err:
        raise FeedError(f"the Data API can't be reached: {getattr(err, 'reason', err)}") from err
    if not isinstance(body, dict):
        raise FeedError("the Data API answered with something other than a list")
    return body


def fetch_counts(base: str, key: str, channel_ids: list[str], timeout: float = 20) -> list[dict]:
    """Up to 50 channels' subscriber counts, from the Data API's channels.list (1 unit). YouTube
    rounds them down to three significant figures. A hidden count is None; a channel YouTube
    doesn't have (any more) isn't in the answer."""
    body = _api(base, key, "channels", {"part": "statistics", "id": ",".join(channel_ids), "maxResults": 50}, timeout)
    counts = []
    for item in body.get("items") or []:
        stats = item.get("statistics") or {}
        hidden = bool(stats.get("hiddenSubscriberCount"))
        try:
            subs = None if hidden else int(stats["subscriberCount"])
        except (KeyError, TypeError, ValueError):
            subs = None
        counts.append({"channel_id": item.get("id"), "subscribers": subs, "hidden": hidden})
    return counts


def fetch_api(base: str, key: str, playlist: str, timeout: float = 20) -> list[Entry]:
    """The same 15 newest entries, from the Data API's playlistItems.list."""
    body = _api(base, key, "playlistItems",
                {"part": "snippet,contentDetails", "playlistId": playlist, "maxResults": 15}, timeout)
    entries = []
    for item in body.get("items") or []:
        details = item.get("contentDetails") or {}
        snippet = item.get("snippet") or {}
        video_id = details.get("videoId") or (snippet.get("resourceId") or {}).get("videoId") or ""
        if not VIDEO_ID.fullmatch(video_id):
            continue
        entries.append(Entry(
            video_id=video_id,
            channel_id=snippet.get("videoOwnerChannelId") or snippet.get("channelId"),
            title=snippet.get("title") or "",
            published=details.get("videoPublishedAt") or snippet.get("publishedAt"),
        ))
    return entries
