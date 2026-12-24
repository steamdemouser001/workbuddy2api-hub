"""OAuth login proxy-slot selection and binding tests (no network, no sleep).

Run with: python tests/_test_login_proxy_slot.py
"""

import base64
import io
import json
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-login-slots-")

import wb_accounts as A  # noqa: E402
import wb_settings as S  # noqa: E402


def make_jwt(uid):
    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode("utf-8")).decode("ascii").rstrip("=")
    return "%s.%s.%s" % (seg({"alg": "none"}), seg({"sub": uid, "exp": 4102444800}), seg({"s": 1}))


def make_pool(name="main"):
    d = os.path.join(_TMP.name, name)
    os.makedirs(d, exist_ok=True)
    return A.AccountPool(d, log=lambda m: None)


def add_account(pool, uid, slot="", enabled=True, proxy=""):
    acc = A.Account({
        "uid": uid, "nickname": uid, "domain": "www.workbuddy.ai", "realm": "intl",
        "accessToken": make_jwt(uid), "refreshToken": "rt",
        "expiresAt": 4102444800, "proxySlot": slot, "proxy": proxy, "enabled": enabled,
    })
    pool.add(acc)
    return acc


class LoginProxySlotTests(unittest.TestCase):
    def setUp(self):
        self.pool = make_pool(self._testMethodName)

    def _slots(self, n, prefix="http://127.0.0.1:"):
        entries = []
        for i in range(n):
            entries.append({"name": "s%d" % i, "url": "%s%d" % (prefix, 19000 + i), "enabled": True})
        return S.set_proxy_slots(self.pool.dir, entries)

    def test_default_login_is_direct(self):
        self._slots(2)
        calls = []

        def fake_http(url, **kw):
            calls.append((url, kw.get("proxy")))
            return {"code": 0, "data": {"state": "st-direct", "authUrl": "https://login/auth"}}

        with mock.patch.object(A, "http_json", side_effect=fake_http):
            out = self.pool.start_login(realm="intl", platform="CLI")
        self.assertEqual(out["state"], "st-direct")
        self.assertEqual(out["proxySlot"], "")
        self.assertEqual(calls[0][1], "")
        self.assertEqual(self.pool.logins["st-direct"]["proxy_slot"], "")

    def test_explicit_slot_used_for_start_poll_and_profile(self):
        slots = self._slots(2)
        wanted = slots[1]
        calls = []
        profile_urls = []

        def fake_http(url, **kw):
            calls.append((url, kw.get("proxy")))
            if A.AUTH_STATE_PATH in url:
                return {"code": 0, "data": {"state": "st-exp", "authUrl": "https://login/auth"}}
            if A.AUTH_TOKEN_PATH in url:
                return {"code": 0, "data": {
                    "accessToken": make_jwt("u-login-1"), "refreshToken": "rt-1",
                    "expiresAt": 4102444800, "domain": "www.workbuddy.ai",
                }}
            return {}

        class FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.close()
                return False

        def fake_urlopen(req, timeout=30, proxy=""):
            profile_urls.append((req.full_url, proxy))
            return FakeResp(json.dumps({"data": {"nickname": "ViaSlot"}}).encode("utf-8"))

        with mock.patch.object(A, "http_json", side_effect=fake_http), \
                mock.patch.object(A, "urlopen", side_effect=fake_urlopen), \
                mock.patch.object(A.time, "sleep", return_value=None):
            started = self.pool.start_login(realm="intl", platform="CLI", proxy_slot=wanted["id"])
            self.assertEqual(started["state"], "st-exp")
            self.assertEqual(started["proxySlot"], wanted["id"])
            # Not pending-reserved after start, held by the unexpired login entry instead.
            self.assertNotIn(wanted["id"], self.pool._login_slot_reserved)
            self.assertEqual(self.pool.logins["st-exp"]["proxy_slot"], wanted["id"])

            polled = self.pool.poll_login("st-exp")

        self.assertEqual(polled["status"], "ok", polled)
        self.assertEqual(calls[0][1], wanted["url"])
        self.assertEqual(calls[1][1], wanted["url"])
        self.assertTrue(profile_urls and profile_urls[0][1] == wanted["url"], profile_urls)
        self.assertNotIn("st-exp", self.pool.logins)

        acc = self.pool.get("u-login-1")
        self.assertIsNotNone(acc)
        self.assertEqual(acc.proxy_slot, wanted["id"])
        self.assertEqual(acc.proxy, wanted["url"])
        self.assertEqual(acc.public().get("proxySlot"), wanted["id"])
        # Persisted on disk.
        with open(os.path.join(self.pool.dir, "u-login-1.json"), encoding="utf-8") as fh:
            on_disk = json.load(fh)
        self.assertEqual(on_disk["proxySlot"], wanted["id"])
        self.assertNotIn("proxyNode", on_disk)

    def test_explicit_nonexistent_or_disabled_slot_raises(self):
        slots = S.set_proxy_slots(self.pool.dir, [
            {"id": "slot-1", "name": "off", "url": "http://127.0.0.1:19001", "enabled": False},
        ])
        with self.assertRaises(A.LoginProxySlotError):
            self.pool.start_login(proxy_slot="slot-999")
        with self.assertRaises(A.LoginProxySlotError):
            self.pool.start_login(proxy_slot=slots[0]["id"])
        self.assertEqual(self.pool.logins, {})
        self.assertEqual(self.pool._login_slot_reserved, set())

    def test_auto_avoids_enabled_accounts_and_pending_logins(self):
        slots = self._slots(2)
        add_account(self.pool, "u-a", slot=slots[0]["id"], enabled=True)
        # Disabled account's slot is not counted as occupied for traffic isolation?
        # Contract says: "enabled 且未被其他启用账号绑定" -> disabled account does NOT hold a slot.
        add_account(self.pool, "u-dis", slot=slots[1]["id"], enabled=False)

        sid, url = self.pool._login_proxy("auto")
        self.assertEqual(sid, slots[1]["id"], (sid, url, slots))
        self.assertIn(sid, self.pool._login_slot_reserved)

        # Simulate another in-flight reservation on slots[1] and pending login elsewhere.
        self.pool._login_slot_reserved.add(slots[1]["id"])
        sid2, _ = self.pool._login_proxy("auto")
        # Only slots[1] was free among enabled-account-unbound slots; because it is
        # now reserved too, auto falls back to direct ("", "").
        self.assertEqual((sid2, _), ("", ""))

    def test_auto_avoids_unexpired_logins_but_not_expired(self):
        slots = self._slots(2)
        self.pool.logins["old-live"] = {
            "created": A.time.time(), "platform": "CLI", "realm": "intl",
            "proxy_slot": slots[0]["id"], "proxy_url": slots[0]["url"],
        }
        self.pool.logins["ancient"] = {
            "created": A.time.time() - A.LOGIN_TTL_SECONDS - 60, "platform": "CLI", "realm": "intl",
            "proxy_slot": slots[1]["id"], "proxy_url": slots[1]["url"],
        }
        for _ in range(10):
            sid, url = self.pool._login_proxy("auto")
            self.assertEqual(sid, slots[1]["id"], (sid, url))
            self.pool._login_slot_reserved.clear()

    def test_auto_concurrent_reservation_prevents_collision(self):
        slots = self._slots(2)
        seen_ids = []
        errors = []
        gate = threading.Barrier(2)

        def worker():
            try:
                sid, url = self.pool._login_proxy("auto")
                gate.wait(timeout=5)
                seen_ids.append(sid)
                self.pool._login_slot_reserved.discard(sid)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(seen_ids), sorted([slots[0]["id"], slots[1]["id"]]), seen_ids)

    def test_auto_pending_login_holds_slot_until_finished(self):
        slots = self._slots(2)
        add_account(self.pool, "u-a", slot=slots[0]["id"], enabled=True)
        seq = [0]

        def fake_http(url, **kw):
            seq[0] += 1
            return {"code": 0, "data": {"state": "st-%d" % seq[0], "authUrl": "https://login/auth"}}

        with mock.patch.object(A, "http_json", side_effect=fake_http):
            r1 = self.pool.start_login(proxy_slot="auto")
            self.assertEqual(r1["proxySlot"], slots[1]["id"])
            # slots[1] is now in self.logins; a second auto login cannot pick it.
            r2 = self.pool.start_login(proxy_slot="auto")
            self.assertEqual(r2["proxySlot"], "")
            self.assertEqual(self.pool._login_slot_reserved, set())
            # Cancel / expiry releases the slot held by the pending login.
            self.pool.cancel_login(r1["state"])
            r3 = self.pool.start_login(proxy_slot="auto")
            self.assertEqual(r3["proxySlot"], slots[1]["id"])

    def test_login_failure_cleans_auto_reservation(self):
        slots = self._slots(1)
        with mock.patch.object(A, "http_json", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.pool.start_login(proxy_slot="auto")
        self.assertEqual(self.pool._login_slot_reserved, set())

    def test_login_poll_error_still_uses_bound_proxy_and_keeps_login(self):
        slots = self._slots(1)
        wanted = slots[0]
        calls = []

        def fake_http(url, **kw):
            calls.append(kw.get("proxy"))
            if A.AUTH_STATE_PATH in url:
                return {"code": 0, "data": {"state": "st-p", "authUrl": "https://login/auth"}}
            raise A.urllib.error.URLError("temporary tunnel failure")

        with mock.patch.object(A, "http_json", side_effect=fake_http):
            self.pool.start_login(proxy_slot=wanted["id"])
            out = self.pool.poll_login("st-p")
        self.assertEqual(out["status"], "pending")
        self.assertEqual(calls, [wanted["url"], wanted["url"]])

    def test_relogin_without_proxy_slot_keeps_existing_binding(self):
        slots = self._slots(1)
        wanted = slots[0]
        add_account(self.pool, "u-relogin", slot=wanted["id"], proxy="http://legacy:8888")

        def fake_http(url, **kw):
            return {"code": 0, "data": {"state": "st-re", "authUrl": "https://login/auth"}}

        with mock.patch.object(A, "http_json", side_effect=fake_http):
            self.pool.start_login(proxy_slot=None)  # user started direct login
        # Simulate poll success without urlopen profile succeeding.
        self.pool.logins["st-re"].update({"proxy_slot": "", "proxy_url": ""})

        class FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_poll_http(url, **kw):
            return {"code": 0, "data": {"accessToken": make_jwt("u-relogin"), "refreshToken": "r2"}}

        with mock.patch.object(A, "http_json", side_effect=fake_poll_http), \
                mock.patch.object(A, "urlopen", return_value=FakeResp(b"{}")), \
                mock.patch.object(A.Account, "checkin", return_value={"ok": True}):
            res = self.pool.poll_login("st-re")
        self.assertEqual(res["status"], "ok", res)
        acc = self.pool.get("u-relogin")
        self.assertEqual(acc.proxy_slot, wanted["id"])
        self.assertEqual(acc.proxy, wanted["url"])
        self.assertEqual(acc.proxy_legacy, "http://legacy:8888")


if __name__ == "__main__":
    unittest.main(verbosity=2)
