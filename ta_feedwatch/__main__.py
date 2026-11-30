"""python -m ta_feedwatch: the watcher and its web app."""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading

from . import VERSION, config, web
from .db import DB
from .watcher import Watcher


def drop_privileges(data_dir: str) -> None:
    """Started as root with PUID set (Unraid: 99, PGID 100): own the data folder, then run as them."""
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


def main() -> int:
    logging.basicConfig(
        level=(os.environ.get("LOG_LEVEL") or "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    log = logging.getLogger("ta_feedwatch")
    try:
        cfg = config.load()
        drop_privileges(cfg.data_dir)
    except config.ConfigError as err:
        print(f"ta-feedwatch: {err}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as err:
        print(f"ta-feedwatch: can't switch to PUID/PGID: {err}", file=sys.stderr)
        return 2

    db = DB(os.path.join(cfg.data_dir, "feedwatch.db"))
    watcher = Watcher(cfg, db)
    server = web.make_server(cfg, db, watcher)

    def shut_down(signum, frame):
        log.info("Stopping")
        watcher.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shut_down)
    signal.signal(signal.SIGINT, shut_down)

    worker = threading.Thread(target=watcher.run, name="watcher", daemon=True)
    worker.start()
    log.info("ta-feedwatch %s: web app on port %s, TubeArchivist at %s",
             VERSION, cfg.web_port, cfg.ta_url)
    try:
        server.serve_forever()
    finally:
        watcher.stop()
        worker.join(10)
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
