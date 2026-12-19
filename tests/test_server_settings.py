"""0.14.0: the compose file's settings edited on the Settings page, and which value counts."""

import dataclasses
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_coordinator import config  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.server_settings import ServerSettings  # noqa: E402


def load(env: dict) -> config.Config:
    old = dict(os.environ)
    try:
        for key in [k for k in os.environ if k in ("TA_URL", "POLL_MINUTES", "AUTOSTART", "BACKUP_KEEP",
                                                   "TA_PUBLIC_URL", "FOLLOW_TA_TYPES")]:
            del os.environ[key]
        os.environ.update(env)
        return config.load()
    finally:
        os.environ.clear()
        os.environ.update(old)


class Holder:
    def __init__(self, cfg):
        self.cfg = cfg


class ResolveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "c.db"))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def start(self, env: dict) -> tuple[config.Config, ServerSettings]:
        store = ServerSettings(self.db, environ=env)
        return store.resolve(load(env)), store

    def test_compose_first_then_the_page_then_a_compose_change(self):
        env = {"TA_URL": "http://tubearchivist:8000", "POLL_MINUTES": "7"}
        cfg, store = self.start(env)
        self.assertEqual((cfg.poll_minutes, store.sources["poll_minutes"]), (7.0, "compose"))
        self.assertEqual((cfg.sync_minutes, store.sources["sync_minutes"]), (15.0, "default"))
        # changed on the page: kept at the next start though the compose file still says 7
        holder = Holder(cfg)
        store.holders = [holder]
        cfg, live, waiting = store.save(cfg, {**store.current(cfg), "poll_minutes": "10", "ta_url": "http://ta:8000",
                                              "follow_ta_types": "on"})
        self.assertEqual((cfg.poll_minutes, holder.cfg.poll_minutes), (10.0, 10.0))
        self.assertEqual(cfg.ta_url, "http://tubearchivist:8000")        # read at start: waits
        self.assertEqual(len(waiting), 1)
        cfg, store = self.start(env)
        self.assertEqual((cfg.poll_minutes, cfg.ta_url), (10.0, "http://ta:8000"))
        self.assertEqual(store.sources["poll_minutes"], "saved")
        # the compose file changed: its new value is taken
        cfg, store = self.start({**env, "POLL_MINUTES": "3"})
        self.assertEqual((cfg.poll_minutes, store.sources["poll_minutes"]), (3.0, "compose"))
        # taken out of the compose file: the saved value stays
        cfg, store = self.start({"TA_URL": "http://tubearchivist:8000"})
        self.assertEqual(cfg.poll_minutes, 3.0)

    def test_saved_only_and_ta_url_from_what_is_saved(self):
        self.start({"TA_URL": "http://tubearchivist:8000", "AUTOSTART": "ta"})
        cfg, store = self.start({})
        self.assertEqual((cfg.ta_url, cfg.autostart), ("http://tubearchivist:8000", "ta"))

    def test_refused_whole(self):
        cfg, store = self.start({"TA_URL": "http://tubearchivist:8000"})
        for bad in ({"poll_minutes": "0"}, {"ta_url": "tubearchivist"}, {"backup_keep": "1.5"},
                    {"autostart": "maybe"}, {"ta_url": ""}):
            with self.assertRaises(ValueError, msg=str(bad)):
                store.save(cfg, {**store.current(cfg), **bad, "follow_ta_types": "on"})
        self.assertEqual(store.current(cfg)["poll_minutes"], "5")
        cfg2, live, waiting = store.save(cfg, {**store.current(cfg), "follow_ta_types": ""})   # box unticked
        self.assertFalse(cfg2.follow_ta_types)
        self.assertEqual(dataclasses.replace(cfg2, follow_ta_types=True), cfg)


if __name__ == "__main__":
    unittest.main()
