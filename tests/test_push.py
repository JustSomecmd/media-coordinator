"""UnifiedPush: registrations, RFC 8291 encryption, and sending."""

import hashlib
import hmac
import http.client
import json
import os
import struct
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat  # noqa: E402

from media_coordinator import web  # noqa: E402
from media_coordinator.auth import Auth  # noqa: E402
from media_coordinator.connections import Connections  # noqa: E402
from media_coordinator.db import DB  # noqa: E402
from media_coordinator.devices import Devices  # noqa: E402
from media_coordinator.events import Events  # noqa: E402
from media_coordinator.push import MAX_PLAIN, Pusher, Registrations, b64url, encrypt, fit  # noqa: E402
from media_coordinator.push import b64url_decode as unb64  # noqa: E402
from media_coordinator.ta import TubeArchivist  # noqa: E402
from media_coordinator.watcher import Watcher  # noqa: E402
from tests.fakes import FakeTA, FakeYouTube, _JsonFake  # noqa: E402
from tests.test_watcher import CH_A, make_config  # noqa: E402


class Phone:
    """What a UnifiedPush connector holds: a key pair and an auth secret, and decryption."""

    def __init__(self):
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.public = self.private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        self.auth = os.urandom(16)

    def keys(self):
        return {"p256dh": b64url(self.public), "auth": b64url(self.auth)}

    def decrypt(self, body: bytes) -> bytes:
        salt, rs, idlen = body[:16], struct.unpack("!I", body[16:20])[0], body[20]
        as_public = body[21:21 + idlen]
        assert rs == 4096
        secret = self.private.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))

        def mac(k, d):
            return hmac.new(k, d, hashlib.sha256).digest()

        ikm = mac(mac(self.auth, secret), b"WebPush: info\x00" + self.public + as_public + b"\x01")
        prk = mac(salt, ikm)
        cek = mac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
        nonce = mac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
        plain = AESGCM(cek).decrypt(nonce, body[21 + idlen:], None)
        assert plain.endswith(b"\x02")
        return plain[:-1]


class FakePushServer(_JsonFake):
    def __init__(self):
        super().__init__()
        self.gone: set[str] = set()

    def route(self, method, path, query, body, headers):
        if path in self.gone:
            return 410, None
        return 201, None


class CryptoTest(unittest.TestCase):
    def test_rfc_8291_worked_example(self):
        body = encrypt(b"When I grow up, I want to be a watermelon",
                       unb64("BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"),
                       unb64("BTBZMqHH6r4Tts7J_aSIgg"), salt=unb64("DGv6ra1nlYgDCS1FRnbzlw"),
                       as_private_bytes=unb64("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"))
        self.assertEqual(b64url(body),
                         "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml"
                         "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT"
                         "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")

    def test_round_trip_and_size(self):
        phone = Phone()
        raw = fit({"id": 1, "type": "video_found", "data": {"title": "x" * 10000}})
        self.assertLessEqual(len(raw), MAX_PLAIN)
        self.assertTrue(json.loads(raw)["cut"])
        body = encrypt(raw, phone.public, phone.auth)
        self.assertLessEqual(len(body), 4096)
        self.assertEqual(phone.decrypt(body), raw)
        full = fit({"id": 2, "type": "video_found", "data": {"title": "y" * (MAX_PLAIN - 60)}})
        self.assertLessEqual(len(encrypt(full, phone.public, phone.auth)), 4096)


class PushTest(unittest.TestCase):
    password = "correct horse"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "coordinator.db"))
        self.ta = FakeTA().start()
        self.yt = FakeYouTube().start()
        self.ta.add_channel(CH_A, "Alpha")
        self.yt.set_feed(CH_A, "all", [])
        self.push_server = FakePushServer().start()
        self.cfg = make_config(self.ta.url, self.yt.url, self.tmp.name)
        self.auth = Auth(self.cfg, self.db)
        self.events = Events(self.db)
        self.watcher = Watcher(self.cfg, self.db, ta=TubeArchivist(self.cfg.ta_url, self.auth.token), events=self.events)
        self.watcher.last_loop = time.time() + 10 ** 9
        self.devices = Devices(self.db)
        self.stopping = threading.Event()
        self.pusher = Pusher(Registrations(self.db), self.events, self.stopping)
        services = web.Services(Connections(self.db), push=self.pusher)
        self.server = web.make_server(self.cfg, self.db, self.watcher, self.auth, self.devices, services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.device_id, self.token = self.devices.create("Pixel", "app")
        self.phone = Phone()

    def tearDown(self):
        self.stopping.set()
        self.watcher.stop()
        self.server.shutdown()
        self.server.server_close()
        for fake in (self.ta, self.yt, self.push_server):
            fake.stop()
        self.db.close()
        self.tmp.cleanup()

    def call(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"Authorization": f"Bearer {self.token}"}
        data = json.dumps(body) if body is not None else None
        if data:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        answer = json.loads(response.read() or b"null")
        conn.close()
        return response.status, answer

    def register(self, types=None, path="/up/abc"):
        body = {"endpoint": self.push_server.url + path, **self.phone.keys()}
        if types is not None:
            body["types"] = types
        return self.call("PUT", "/api/push", body)

    def pushed(self):
        return [json.loads(self.phone.decrypt(call[3])) for call in self.push_server.posts("/up/abc")]

    def test_registering(self):
        self.assertIn("unified_push", self.call("GET", "/api/ping")[1]["features"])
        self.assertIsNone(self.call("GET", "/api/push")[1]["push"])
        status, answer = self.register()
        self.assertEqual(status, 200)
        self.assertEqual(answer["push"]["types"], ["video_downloaded", "video_failed", "ta_blocked",
                                                   "jellyfin_item_added"])
        self.assertNotIn("auth", answer["push"])
        self.assertEqual(self.register(types=["nonsense"])[0], 400)
        self.assertEqual(self.call("PUT", "/api/push", {"endpoint": "ftp://x/y", **self.phone.keys()})[0], 400)
        self.assertEqual(self.call("PUT", "/api/push", {"endpoint": self.push_server.url, "p256dh": "AAAA",
                                                        "auth": self.phone.keys()["auth"]})[0], 400)
        self.assertEqual(self.call("PUT", "/api/push", {"endpoint": self.push_server.url, "p256dh": self.phone.keys()["p256dh"],
                                                        "auth": "short"})[0], 400)
        self.assertEqual(self.call("POST", "/api/push/test")[1], {"sent": True})
        sent = self.push_server.posts("/up/abc")[0]
        self.assertEqual((sent[4]["content-encoding"], sent[4]["ttl"]), ("aes128gcm", "86400"))
        self.assertNotIn("authorization", sent[4])
        self.assertEqual(self.pushed()[0]["type"], "push_test")
        self.assertEqual(self.call("DELETE", "/api/push")[1], {"push": None})
        self.assertEqual(self.call("POST", "/api/push/test")[0], 404)

    def test_events_are_pushed_by_type(self):
        self.pusher.start()
        self.register(types=["video_found", "ta_blocked"])
        self.events.add("video_downloaded", {"youtube_id": "abcdefghijk"})
        self.events.add("video_found", {"youtube_id": "abcdefghijk", "title": "New"})
        self.events.add("ta_blocked", {"task_id": "t", "name": "download_pending"})
        end = time.monotonic() + 10
        while len(self.push_server.posts("/up/abc")) < 2 and time.monotonic() < end:
            time.sleep(0.05)
        time.sleep(0.2)
        got = self.pushed()
        self.assertEqual([e["type"] for e in got], ["video_found", "ta_blocked"])
        self.assertEqual(got[0]["data"]["title"], "New")
        self.assertEqual(self.push_server.posts("/up/abc")[1][4]["urgency"], "high")

    def test_gone_and_taken_back(self):
        self.pusher.start()
        self.register()
        self.push_server.gone.add("/up/abc")
        self.events.add("video_downloaded", {"youtube_id": "abcdefghijk"})
        end = time.monotonic() + 10
        while self.pusher.registrations.get(self.device_id) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertIsNone(self.pusher.registrations.get(self.device_id))
        self.push_server.gone.clear()
        self.register()
        self.devices.revoke(self.device_id)
        self.assertIsNone(self.pusher.registrations.get(self.device_id))


if __name__ == "__main__":
    unittest.main()
