"""The apps' own configurations, kept as files (0.28.0)."""

import dataclasses
import json
import os
import shutil
import stat
import unittest

from media_coordinator import web
from media_coordinator.client_configs import ClientConfigs, find_secret, folder_name
from tests.test_topics import Fixture

CONFIG = {"player": {"buttons": ["loop", "speed"], "seek": 10}, "servers": {"tubearchivist": "http://server.example.test"}}


class ConfigsTest(Fixture):
    def setUp(self):
        super().setUp()
        cfg = dataclasses.replace(self.watcher.cfg, client_config_keep=3)
        self.configs = self.services.client_configs = ClientConfigs(cfg, self.db, clock=lambda: self.now[0])
        self.now[0] = 1798394652.0                              # 2026-12-27T18:04:12Z
        self.pixel, self.folder = self.token, folder_name("Pixel", self.id_of("Pixel"))

    def id_of(self, name):
        return self.db.one("SELECT id FROM devices WHERE name=?", (name,))["id"]

    def put(self, config, expect=200, **more):
        return self.call("PUT", "/api/client-configs", {
            "app": "tubedroid", "app_version": "1.2.0-custom.248", "format": 1, "made": "2026-12-27T18:04:10Z",
            "config": config, **more}, expect=expect)

    def files(self):
        root = self.configs.folder
        return sorted(os.path.relpath(os.path.join(at, f), root) for at, _, names in os.walk(root) for f in names)

    def test_the_file(self):
        got = self.put(CONFIG)
        self.assertEqual(got, {"id": f"{self.folder}_tubedroid-20261227T180412Z", "saved": True})
        self.assertEqual(self.files(), [f"{self.folder}/tubedroid-20261227T180412Z.json"])
        path = os.path.join(self.configs.folder, self.files()[0])
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertEqual(json.loads(text), {
            "device": "Pixel", "device_id": self.id_of("Pixel"), "app": "tubedroid", "app_version": "1.2.0-custom.248",
            "format": 1, "made": "2026-12-27T18:04:10+00:00", "saved": "2026-12-27T18:04:12+00:00", "config": CONFIG})
        self.assertIn('\n  "config": {\n', text)
        for where, mode in ((path, 0o600), (os.path.dirname(path), 0o700), (self.configs.folder, 0o700)):
            self.assertEqual(stat.S_IMODE(os.stat(where).st_mode), mode)
        self.assertIn("client_configs", self.call("GET", "/api/ping")["features"])

    def test_the_same_is_not_saved_again(self):
        first = self.put(CONFIG)["id"]
        self.now[0] += 3600
        turned = {"servers": CONFIG["servers"], "player": {"seek": 10, "buttons": ["loop", "speed"]}}
        self.assertEqual(self.put(turned, app_version="1.2.0-custom.249"), {"id": first, "saved": False})
        entry = self.call("GET", "/api/client-configs")["configs"][0]
        self.assertEqual((entry["saved"], entry["checked"], entry["app_version"]),
                         ("2026-12-27T18:04:12+00:00", "2026-12-27T19:04:12+00:00", "1.2.0-custom.248"))
        self.assertTrue(self.put({**CONFIG, "x": 1})["saved"])
        self.assertTrue(self.put(CONFIG)["saved"])               # back to what it was is a change too
        self.assertEqual(len(self.files()), 3)                   # and all three within the same second

    def test_how_many_are_kept(self):
        for n in range(5):
            self.now[0] += 60
            self.put({"n": n})
        self.put({"n": 0}, app="winchivist")
        listed = self.call("GET", "/api/client-configs")["configs"]
        self.assertEqual(sorted(c["app"] for c in listed), ["tubedroid"] * 3 + ["winchivist"])
        kept = [self.call("GET", f"/api/client-configs/{c['id']}")["config"]["n"] for c in listed if c["app"] == "tubedroid"]
        self.assertEqual(kept, [4, 3, 2])

    def test_from_another_device(self):
        self.put(CONFIG)
        _, self.token = self.devices.create("New phone", "app")
        entry = self.call("GET", "/api/client-configs")["configs"][0]
        self.assertEqual((entry["device"], entry["this_device"], "config" in entry), ("Pixel", False, False))
        self.assertEqual(entry["bytes"], os.path.getsize(os.path.join(self.configs.folder, self.files()[0])))
        whole = self.call("GET", f"/api/client-configs/{entry['id']}")
        self.assertEqual((whole["config"], whole["this_device"], whole["id"]), (CONFIG, False, entry["id"]))
        self.token = self.pixel
        self.assertTrue(self.call("GET", "/api/client-configs")["configs"][0]["this_device"])
        # Taking its token back keeps its files.
        self.devices.revoke(self.id_of("Pixel"))
        _, self.token = self.devices.create("Third", "app")
        self.assertEqual(len(self.call("GET", "/api/client-configs")["configs"]), 1)
        _, self.token = self.devices.create("reader", "feeds")
        self.call("GET", "/api/client-configs", expect=403)
        self.put(CONFIG, expect=403)

    def test_no_tokens(self):
        for config in ({"a": {"b": [{"apiToken": "x"}]}}, {"PASSWORD": "x"}, {"client_secret": "x"}, {"api_key": "x"},
                       {"API-Key": "x"}, {"tokens": ["x"]}, {"token": {"value": "x"}},
                       {"address": "http://me:hunter2@server.example.test/"}, {"note": "it was mc_" + "a" * 43}):
            got = self.put(config, expect=400)
            self.assertEqual(got["code"], "has_secret", config)
            self.assertNotIn("hunter2", json.dumps(got))
        self.assertEqual(self.files(), [])
        for config in ({"token": ""}, {"password": None}, {"has_token": True}, {"keys": "x"}, {"url": "http://a.b:80/c@d"}):
            self.assertIsNone(find_secret(config), config)
        self.assertEqual(find_secret({"a": [{"b": {"token": "x"}}]}), "a.b.token")

    def test_what_is_refused(self):
        for more in ({"app": "../x"}, {"app": "Tube Droid"}, {"app": None}, {"app_version": 5}, {"format": "1"},
                     {"format": True}, {"made": "yesterday"}, {"made": 5}):
            self.put(CONFIG, expect=400, **more)
        for config in (None, [], "x", {"n": float("nan")}, {"half": "\ud800"}):
            self.put(config, expect=400)
        self.assertEqual(self.put({"x": "y" * 1024 * 1024}, expect=400)["code"], "too_large")
        self.call("PUT", "/api/client-configs", [1], expect=400)
        deep = "{\"a\":" * 100_000 + "1" + "}" * 100_000
        with self.assertRaises(Exception):
            json.loads(deep)
        self.assertEqual(self.files(), [])
        for config_id in ("..%2F..%2Fcoordinator.db", "nothing", f"{self.folder}_tubedroid-20200101T000000Z", "../x"):
            self.call("GET", f"/api/client-configs/{config_id}", expect=404)
        self.put(CONFIG, app_version=None, format=None, made=None)

    def test_the_folder_is_the_list(self):
        self.put(CONFIG)
        self.now[0] += 60
        self.put({"n": 1})
        self.db.execute("DELETE FROM client_config_checks")
        kept = os.path.join(self.tmp.name, "elsewhere")
        shutil.move(self.configs.folder, kept)
        self.assertEqual(self.call("GET", "/api/client-configs"), {"configs": []})
        shutil.move(kept, self.configs.folder)                    # put back from a backup
        self.assertEqual(len(self.call("GET", "/api/client-configs")["configs"]), 2)
        # What isn't one of its files is left alone, and one it can't read doesn't stop the rest.
        inside = os.path.join(self.configs.folder, self.folder)
        for name, text in (("notes.txt", "x"), ("tubedroid-20261227T190000Z.json", "{"),
                           ("tubedroid-20261227T190001Z.json.part", "{}")):
            with open(os.path.join(inside, name), "w") as out:
                out.write(text)
        os.symlink("/etc/passwd", os.path.join(inside, "tubedroid-20261227T190002Z.json"))
        self.assertEqual(len(self.call("GET", "/api/client-configs")["configs"]), 2)
        self.assertFalse(self.put({"n": 1})["saved"])

    def test_a_folder_that_cannot_be_written(self):
        self.configs.folder = os.path.join(self.tmp.name, "coordinator.db", "configs")
        self.assertEqual(self.put(CONFIG, expect=503)["code"], "cant_save")
        self.assertEqual(self.call("GET", "/api/client-configs"), {"configs": []})

    def test_folder_names(self):
        self.assertEqual([folder_name(n, 7) for n in ("Pixel 9", "../../etc", "Zoë's téléphone", "日本", "a" * 80, "-")],
                         ["pixel-9-7", "etc-7", "zoe-s-telephone-7", "device-7", "a" * 40 + "-7", "device-7"])

    def test_the_devices_page(self):
        config_id = self.put(CONFIG)["id"]
        page = self.browser.get("/devices")[2]
        self.assertIn("tubedroid's settings saved", page.replace("&#x27;", "'"))
        self.assertIn(f"devices/configs/{config_id}", page)
        status, _, body = self.browser.get(f"/devices/configs/{config_id}")[:3]
        self.assertEqual((status, json.loads(body)["config"]), (200, CONFIG))
        self.assertNotEqual(type(self.browser)(self.port).get(f"/devices/configs/{config_id}")[0], 200)   # not logged in
        self.assertEqual(self.browser.get("/devices/configs/nothing")[0], 404)
        self.devices.revoke(self.id_of("Pixel"))
        self.assertIn("Saved settings of devices no longer here", self.browser.get("/devices")[2])
        self.browser.post(f"/devices/forget-configs/{self.folder}", {"go": "1"})
        self.assertEqual((self.files(), os.listdir(self.configs.folder)), ([], []))
        self.assertNotIn("Saved settings", self.browser.get("/devices")[2])

    def test_the_setting(self):
        self.assertTrue(any(s.field == "client_config_keep" and s.live for s in web.SERVER_SPECS))


if __name__ == "__main__":
    unittest.main()
