"""python -m media_coordinator: the coordinator (ROLE=coordinator, the default) or its feed reader
(ROLE=feeds). `python -m media_coordinator health` is the container's health check for either."""

from __future__ import annotations

import logging
import os
import signal
import sqlite3
import sys
import threading
import time
import urllib.request

from . import VERSION, config, web
from .auth import Auth
from .backup import Backups
from .client_configs import ClientConfigs
from .db import DB
from .archiver import ArchiverLink
from .connections import Connections
from .devices import Devices
from .jellyfin import JellyfinFollower
from .links import LinkIndex, Linker
from .lists import Lists
from .account import Account
from .holdings import Holdings
from .reindex import Reindexer
from .removed import RemovedChecks
from .search import Search
from .seen import Seen
from .videos import VideoLookup
from .youtube_channels import YouTubeChannels
from .playlists import Playlists
from .segments import Segments
from .topics import Topics
from .feeds_vpn import FeedsVpn
from .vpn import VpnSwitcher
from .subscribers import SubscriberWatch
from .activity import Activity
from .server_settings import ServerSettings
from .progress import Progress, ProgressStore
from .push import Pusher, Registrations
from .notify import Ntfy
from .events import Events
from .reader import CoordinatorClient, FeedReader, healthy
from .ta import TubeArchivist
from .watcher import Watcher

log = logging.getLogger("media_coordinator")

DB_NAME = "coordinator.db"
OLD_DB_NAME = "feedwatch.db"   # ta-feedwatch's, up to 0.4.0
SCHEMA_VERSION = "2"


def drop_privileges(data_dir: str) -> None:
    """Started as root with PUID set (and PGID): own the data folder, then run as them."""
    puid = os.environ.get("PUID")
    if os.getuid() != 0 or not puid:
        return
    uid, gid = int(puid), int(os.environ.get("PGID") or puid)
    if uid == 0:
        return
    os.makedirs(data_dir, exist_ok=True)
    for root, dirs, files in os.walk(data_dir):
        for name in [root, *(os.path.join(root, item) for item in dirs + files)]:
            os.lchown(name, uid, gid)
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)


def take_over_old_database(data_dir: str) -> bool:
    """ta-feedwatch's feedwatch.db becomes coordinator.db, with everything in it: the password, the
    TubeArchivist token, every feed's schedule, ETag and health, and every followed video."""
    new, old = os.path.join(data_dir, DB_NAME), os.path.join(data_dir, OLD_DB_NAME)
    if os.path.exists(new) or not os.path.exists(old):
        return False
    conn = sqlite3.connect(old, timeout=30)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # everything into the main file first
    finally:
        conn.close()
    os.replace(old, new)
    for suffix in ("-wal", "-shm"):
        try:
            os.remove(old + suffix)
        except OSError:
            pass
    return True


def open_database(data_dir: str) -> tuple[DB, str]:
    moved = take_over_old_database(data_dir)
    path = os.path.join(data_dir, DB_NAME)
    db = DB(path)
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(path + suffix):
            os.chmod(path + suffix, 0o600)
    if moved:
        log.info("Took over ta-feedwatch's records (%s is now %s)", OLD_DB_NAME, DB_NAME)
        db.log("info", "Took over ta-feedwatch's records: password, token, feeds and videos")
    db.set_meta("schema", SCHEMA_VERSION)
    return db, path


def connect_checks(db, events, say) -> RemovedChecks:
    """(0.31.0) At the first start, every video already marked as removed is to be checked, without news
    of those that turn out to be: the versions before told of them."""
    checks = RemovedChecks(db, events, say=say)
    if db.get_meta("removed_checks_from") is None:
        checks.follow([row["youtube_id"] for row in db.all("SELECT youtube_id FROM removed_videos")], quiet=True)
        db.set_meta("removed_checks_from", str(time.time()))
    return checks


def connect_topics(db, events, lists, seen, playlists, subscribers, stopping) -> Topics:
    """(0.27.0) The topics, told of every change they're worked out from."""
    topics = Topics(db, events, lists, seen, playlists, stopping)

    def new_videos(videos):
        playlists.renew(videos)
        lists.note_videos(videos)
    seen.on_videos = new_videos
    subscribers.on_channels = lists.note_channels
    lists.channels_soon = subscribers.wake.set
    lists.topics_of = topics.for_sizes
    lists.on_change = topics.look_soon
    lists.on_read_whole = topics.read_whole
    events.listen(topics.on_event)
    return topics


def connect_segments(db, events, lists) -> Segments:
    """(0.36.0) The segments marked by hand, told when TubeArchivist's videos were read whole."""
    segments = Segments(db, events)
    other = lists.on_read_whole

    def read_whole():
        other()
        segments.read_whole()
    lists.on_read_whole = read_whole
    return segments


def connect_search(db, events, ta, lists, videos, stopping) -> Search:
    """(0.28.0) The search, told of every change to what it looks in, beside the topics."""
    search = Search(db, ta, lists, videos, stopping)
    others = lists.on_change, lists.on_read_whole

    def changed():
        others[0]()
        search.look_soon()

    def read_whole():
        others[1]()
        search.look_soon()
    lists.on_change, lists.on_read_whole = changed, read_whole
    events.listen(search.on_event)
    return search


def run_coordinator(cfg: config.Config) -> int:
    db, db_path = open_database(cfg.data_dir)
    server_settings = ServerSettings(db)
    cfg = server_settings.resolve(cfg)
    if not cfg.ta_url:
        print("media-coordinator: TA_URL is required, such as http://tubearchivist:8000. Set it in the compose "
              "file; once the coordinator has run with it, it can be changed on the Settings page.", file=sys.stderr)
        return 2
    auth = Auth(cfg, db)
    if cfg.reset_password:
        auth.reset_password()
        log.warning("RESET_PASSWORD is set: the password is cleared, so the web app asks for a new one. "
                    "Take RESET_PASSWORD out again once it's chosen.")
    events = Events(db)
    events.prune()
    watcher = Watcher(cfg, db, ta=TubeArchivist(cfg.ta_url, auth.token), events=events)
    devices = Devices(db)
    connections = Connections(db)
    follower = JellyfinFollower(connections, events, watcher.stopping, say=watcher.say)
    archiver = ArchiverLink(connections, events, watcher.stopping, say=watcher.say)
    ntfy = Ntfy(connections, events, watcher.stopping, ta_public_url=cfg.ta_public_url, say=watcher.say)
    link_index = LinkIndex(db)
    links = Linker(link_index, connections, watcher.stopping, ta=watcher.ta, say=watcher.say)
    progress = Progress(ProgressStore(db, events), link_index, connections, watcher.ta, watcher.stopping,
                        say=watcher.say)
    progress.archiver_features = lambda: archiver.state.get("features") or []
    follower.on_user_data = progress.user_data
    follower.on_library = links.jellyfin_changed
    follower.on_connect = links.jellyfin_connected
    archiver.on_item = links.jrwi_item
    events.listen(links.on_event)
    lists = Lists(db, events, watcher.ta, watcher.stopping, say=watcher.say)
    checks = lists.checks = connect_checks(db, events, watcher.say)
    account = Account(db, events, connections, cfg, watcher.stopping)
    holdings = Holdings(db, events, devices, watcher.stopping)
    reindex = Reindexer(db, watcher.ta, watcher.stopping, say=watcher.say)
    checks.reindex = reindex.add
    subscribers = SubscriberWatch(db, watcher.ta, watcher.stopping, say=watcher.say)
    seen = Seen(db, events, watcher.ta, watcher.stopping)
    seen.on_deleted = lists.read_soon
    vpn = VpnSwitcher(db, events, watcher.ta, connections, watcher.stopping, say=watcher.say)
    activity = Activity(notify=watcher.notify)
    for part in (lists, links, reindex, subscribers, seen, vpn):
        part.activity = activity
    archiver.on_held = holdings.archiver_event

    def progress_record(youtube_id):
        row = progress.store.row("youtube", youtube_id)
        return dict(row) if row is not None else None
    lists.progress_record = progress_record
    events.listen(lists.downloaded)
    events.listen(seen.downloaded)
    events.listen(vpn.heard)
    progress.after_ta_write = lambda youtube_id: lists.nudge_watch_later()
    pusher = Pusher(Registrations(db), events, watcher.stopping, say=watcher.say)
    services = web.Services(connections, follower, archiver, ntfy, links, pusher, progress, lists, account, holdings,
                            reindex, subscribers, activity, server_settings, seen)
    services.videos = VideoLookup(watcher.ta, db)
    services.playlists = Playlists(db, events, watcher.ta, services.videos, account, lists)
    topics = services.topics = connect_topics(db, events, lists, seen, services.playlists, subscribers,
                                              watcher.stopping)
    search = services.search = connect_search(db, events, watcher.ta, lists, services.videos, watcher.stopping)
    services.client_configs = ClientConfigs(cfg, db)
    services.segments = connect_segments(db, events, lists)
    services.vpn = vpn
    services.on_youtube = YouTubeChannels(db, watcher)
    services.removed_checks = checks
    lists.on_youtube = services.on_youtube.details
    feeds_vpn = services.feeds_vpn = FeedsVpn(
        db, events, watcher.ta, connections, watcher.stopping, say=watcher.say, feeds=watcher.failed_feeds_again,
        channels=services.on_youtube.try_again, videos=checks.try_again,
        holds=lambda: watcher.pace.holds)
    feeds_vpn.activity = activity
    server = web.make_server(cfg, db, watcher, auth, devices, services)
    lists.streams_open = lambda: server.RequestHandlerClass.app_streams.open
    server_settings.holders = [watcher, server.RequestHandlerClass.page, server.RequestHandlerClass,
                               services.client_configs]
    backups = Backups(db_path, os.path.join(cfg.data_dir, "backups"), cfg.backup_hour, cfg.backup_keep,
                      watcher.stopping)
    backups.activity = activity

    def shut_down(signum, frame):
        log.info("Stopping")
        watcher.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    restarting = []

    def restart() -> None:
        """The Settings page's Restart: stop as on SIGTERM, with an exit code Docker restarts on
        (with `restart: unless-stopped`, `always` or `on-failure`)."""
        restarting.append(True)
        shut_down(None, None)

    services.restart = restart
    signal.signal(signal.SIGTERM, shut_down)
    signal.signal(signal.SIGINT, shut_down)

    worker = threading.Thread(target=watcher.run, name="watcher", daemon=True)
    worker.start()
    backups.start()
    for thread in (follower, archiver, ntfy, links, pusher, progress, lists, account, holdings, reindex,
                   subscribers, seen, vpn, feeds_vpn, topics, search):
        thread.start()
    log.info("media-coordinator %s: web app and API on port %s, TubeArchivist at %s",
             VERSION, cfg.web_port, cfg.ta_url)
    try:
        server.serve_forever()
    finally:
        watcher.stop()
        worker.join(10)
        server.server_close()
    if restarting:
        log.info("Restarting, as asked on the Settings page")
        return 3
    return 0


def run_feeds(cfg: config.Config) -> int:
    reader = FeedReader(cfg, CoordinatorClient(cfg.coordinator_url), token=cfg.feeds_token,
                        token_path=os.path.join(cfg.data_dir, "feeds-token"))

    def shut_down(signum, frame):
        log.info("Stopping")
        reader.stop()

    signal.signal(signal.SIGTERM, shut_down)
    signal.signal(signal.SIGINT, shut_down)
    reader.run()
    return 0


def health() -> int:
    if (os.environ.get("ROLE") or "coordinator").lower() in ("feeds", "feedwatch"):
        return 0 if healthy() else 1
    port = os.environ.get("WEB_PORT", "8095")
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=4)
        return 0
    except OSError:
        return 1


def main() -> int:
    if sys.argv[1:] == ["health"]:
        return health()
    logging.basicConfig(
        level=(os.environ.get("LOG_LEVEL") or "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        cfg = config.load()
        drop_privileges(cfg.data_dir)
    except config.ConfigError as err:
        print(f"media-coordinator: {err}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as err:
        print(f"media-coordinator: can't switch to PUID/PGID: {err}", file=sys.stderr)
        return 2
    os.umask(0o077)  # the database holds tokens: for the service's own user only
    if cfg.role == "feeds":
        return run_feeds(cfg)
    return run_coordinator(cfg)


if __name__ == "__main__":
    sys.exit(main())
