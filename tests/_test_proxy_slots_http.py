"""Proxy-slot HTTP wiring and OAuth login slot selection (panel routes)."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-slot-http-")

import wb_accounts  # noqa: E402
import wb_mihomo  # noqa: E402
import wb_proxy  # noqa: E402
import wb_settings  # noqa: E402


class FakeHandler(object):
    def _json(self, status, body):
        return status, body

    def _error(self, status, message, type_="invalid_request_error"):
        return status, {"error": {"message": message, "type": type_}}

    def _json_panel(self, status, body):
        return status, body

    def _handle_proxy_slots(self, path, payload):
        return wb_proxy.Handler._handle_proxy_slots(self, path, payload)

    def _handle_mihomo(self, path, payload):
        return wb_proxy.Handler._handle_mihomo(self, path, payload)

    def _route_accounts_login_start(self, payload):
        return wb_proxy.Handler._route_accounts_login_start(self, payload)

    def _route_accounts_set(self, payload):
        return wb_proxy.Handler._route_accounts_set(self, payload)


class SlotRouteTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(prefix="wb-slot-http-case-")
        self.addCleanup(self.dir.cleanup)
        self.old_dir = wb_proxy.ACCOUNTS_DIR
        self.old_pool = wb_proxy.POOL
        self.old_mihomo = wb_proxy.MIHOMO
        wb_proxy.ACCOUNTS_DIR = self.dir.name
        wb_proxy.POOL = None
        wb_proxy.MIHOMO = None
        self.addCleanup(setattr, wb_proxy, "ACCOUNTS_DIR", self.old_dir)
        self.addCleanup(setattr, wb_proxy, "POOL", self.old_pool)
        self.addCleanup(setattr, wb_proxy, "MIHOMO", self.old_mihomo)

    def test_save_and_list_slots(self):
        h = FakeHandler()
        status, body = h._handle_proxy_slots("/proxy/slots/save", {
            "slots": [{"id": "", "name": "US 01", "url": "http://mihomo:17901",
                       "enabled": True}]})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(body["slots"]), 1)
        self.assertEqual(body["slots"][0]["id"], "slot-1")
        self.assertEqual(body["slots"][0]["bound"], 0)
        self.assertEqual(body["slots"][0]["label"], "US 01")

        status, body = h._handle_proxy_slots("/proxy/slots", {})
        self.assertEqual(status, 200)
        self.assertEqual([s["id"] for s in body["slots"]], ["slot-1"])

    def test_save_rejects_non_list(self):
        status, _body = FakeHandler()._handle_proxy_slots(
            "/proxy/slots/save", {"slots": "nope"})
        self.assertEqual(status, 400)

    def test_save_rejects_invalid_slot_entry(self):
        for raw in ([{"name": "missing url"}],
                    [{"name": "bad scheme", "url": "ftp://example.com:21"}],
                    ["not-an-object"]):
            status, body = FakeHandler()._handle_proxy_slots(
                "/proxy/slots/save", {"slots": raw})
            self.assertEqual(status, 400, raw)
            self.assertEqual(body["error"]["type"], "invalid_request_error")

    def test_test_slot_probes_and_persists_intel(self):
        wb_settings.set_proxy_slots(self.dir.name, [
            {"id": "", "name": "", "url": "http://mihomo:17901", "enabled": True}])
        probe = {"ok": True, "exit_ip": "203.0.113.9", "latency_ms": 12,
                 "error": "", "intel_ok": True, "country": "Japan",
                 "country_code": "jp", "ip_type": "residential", "isp": "ISP",
                 "asn": "AS1"}
        with mock.patch.object(wb_proxy, "probe_proxy_intel", return_value=probe):
            status, body = FakeHandler()._handle_proxy_slots(
                "/proxy/slots/test", {"id": "slot-1"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["id"], "slot-1")
        self.assertEqual(body["slot"]["ip"], "203.0.113.9")
        self.assertEqual(body["slot"]["country"], "Japan")
        self.assertEqual(body["slot"]["country_code"], "JP")
        stored = wb_settings.proxy_slots(self.dir.name)[0]
        self.assertEqual(stored["ip"], "203.0.113.9")
        self.assertEqual(stored["label"] if "label" in stored else stored["name"], "")

    def test_test_unknown_slot_is_404(self):
        status, _ = FakeHandler()._handle_proxy_slots(
            "/proxy/slots/test", {"id": "slot-404"})
        self.assertEqual(status, 404)

    def test_import_mihomo_registers_ports_and_dedupes_by_url(self):
        wb_settings.set_proxy_slots(self.dir.name, [
            {"id": "", "name": "existing", "url": "http://mihomo:17901",
             "enabled": True}])
        rows = [
            {"key": "k1", "name": "US 01", "port": 17901,
             "url": "http://mihomo:17901"},
            {"key": "k2", "name": "JP 02", "port": 17902,
             "url": "http://mihomo:17902"},
        ]
        with mock.patch.object(wb_mihomo, "slot_port_urls", return_value=rows):
            status, body = FakeHandler()._handle_proxy_slots(
                "/proxy/slots/import-mihomo", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["added"], 1)
        urls = [s["url"] for s in body["slots"]]
        self.assertEqual(urls, ["http://mihomo:17901", "http://mihomo:17902"])
        self.assertEqual(body["slots"][1]["name"], "JP 02")

    def test_import_mihomo_accepts_explicit_ports(self):
        status, body = FakeHandler()._handle_proxy_slots(
            "/proxy/slots/import-mihomo",
            {"ports": [{"key": "k1", "name": "A", "port": 17905,
                        "url": "http://mihomo:17905"}]})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["added"], 1)
        self.assertEqual(body["slots"][0]["url"], "http://mihomo:17905")

    def test_import_mihomo_prunes_stale_listener_slots(self):
        wb_settings.set_proxy_slots(self.dir.name, [
            {"id": "", "name": "keep", "url": "http://mihomo:17901", "enabled": True},
            {"id": "", "name": "stale", "url": "http://mihomo:17902", "enabled": True},
            {"id": "", "name": "manual", "url": "http://127.0.0.1:8080", "enabled": True},
        ])
        rows = [{"key": "k1", "name": "US 01", "port": 17901,
                 "url": "http://mihomo:17901"}]
        with mock.patch.object(wb_mihomo, "slot_port_urls", return_value=rows):
            status, body = FakeHandler()._handle_proxy_slots(
                "/proxy/slots/import-mihomo", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["added"], 0)
        self.assertEqual(body["removed"], 1)
        self.assertEqual([s["url"] for s in body["slots"]],
                         ["http://mihomo:17901", "http://127.0.0.1:8080"])

    def test_prune_mihomo_slots_unbinds_removed_slot_accounts(self):
        wb_settings.set_proxy_slots(self.dir.name, [
            {"id": "", "name": "active", "url": "http://mihomo:17901", "enabled": True},
            {"id": "", "name": "stale", "url": "http://mihomo:17902", "enabled": True},
        ])
        stale_id = wb_settings.proxy_slots(self.dir.name)[1]["id"]

        class FakeAccount(object):
            def __init__(self):
                self.uid = "u1"
                self.proxy_slot = stale_id
                self.enabled = True
                self.saved = 0

            def save(self, _dir):
                self.saved += 1

        class FakePool(object):
            def __init__(self, directory):
                self.dir = directory
                self.accounts = [FakeAccount()]
                self.applied = None

            def apply_proxy_slots(self, slots):
                self.applied = slots

        pool = FakePool(self.dir.name)
        wb_proxy.POOL = pool
        rows = [{"key": "k1", "name": "US 01", "port": 17901,
                 "url": "http://mihomo:17901"}]
        with mock.patch.object(wb_mihomo, "slot_port_urls", return_value=rows):
            status, body = FakeHandler()._handle_proxy_slots(
                "/proxy/slots/prune-mihomo", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["removed"], 1)
        self.assertEqual(body["unbound"], 1)
        self.assertEqual(pool.accounts[0].proxy_slot, "")
        self.assertEqual(pool.accounts[0].saved, 1)
        self.assertEqual([s["url"] for s in body["slots"]],
                         ["http://mihomo:17901"])
        self.assertEqual([s["url"] for s in pool.applied],
                         ["http://mihomo:17901"])

    def test_prune_mihomo_with_no_active_listeners_clears_pool_slots(self):
        wb_settings.set_proxy_slots(self.dir.name, [
            {"id": "", "name": "a", "url": "http://mihomo:17901", "enabled": True},
            {"id": "", "name": "m", "url": "http://127.0.0.1:8080", "enabled": True},
        ])
        with mock.patch.object(wb_mihomo, "slot_port_urls", return_value=[]):
            status, body = FakeHandler()._handle_proxy_slots(
                "/proxy/slots/prune-mihomo", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["removed"], 1)
        self.assertEqual([s["url"] for s in body["slots"]],
                         ["http://127.0.0.1:8080"])

    def test_mihomo_save_prunes_stale_listener_slots(self):
        wb_mihomo.save_state(self.dir.name, {
            "enabled": True,
            "enabled_nodes": ["p:sub1::HK 01"],
            "port_map": {"p:sub1::HK 01": 17901},
            "node_info": {},
        })
        wb_settings.set_proxy_slots(self.dir.name, [
            {"id": "", "name": "HK 01", "url": "http://mihomo:17901", "enabled": True},
            {"id": "", "name": "HK 02", "url": "http://mihomo:17902", "enabled": True},
        ])

        class FakeMihomo(object):
            def save_settings(self, payload):
                return True, ""

            def view(self, pool=None):
                return {"enabled": True, "ports": [
                    {"key": "p:sub1::HK 01", "name": "HK 01", "port": 17901,
                     "url": "http://mihomo:17901"}]}

        wb_proxy.MIHOMO = FakeMihomo()
        status, body = FakeHandler()._handle_mihomo("/mihomo/save", {
            "enabled": True, "enabled_nodes": ["p:sub1::HK 01"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["slot_prune"]["removed"], 1)
        stored = wb_settings.proxy_slots(self.dir.name)
        self.assertEqual([s["url"] for s in stored], ["http://mihomo:17901"])

    def test_corrupt_settings_returns_409(self):
        with open(wb_settings.settings_path(self.dir.name), "w",
                  encoding="utf-8") as fh:
            fh.write("{broken")
        status, body = FakeHandler()._handle_proxy_slots(
            "/proxy/slots/save", {"slots": []})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["type"], "settings_corrupt")


class LoginAndSetSlotRouteTests(unittest.TestCase):
    def setUp(self):
        wb_proxy.ACCOUNTS_DIR = tempfile.mkdtemp(prefix="wb-slot-login-")
        wb_proxy.POOL = None

    def tearDown(self):
        wb_proxy.POOL = None

    def test_login_start_forwards_proxy_slot_auto(self):
        calls = []

        class FakePool(object):
            def start_login(self, realm="intl", platform="CLI", proxy_slot=None):
                calls.append((realm, platform, proxy_slot))
                return {"state": "abc123", "authUrl": "https://auth",
                        "proxySlot": "slot-3"}

        wb_proxy.POOL = FakePool()
        status, body = FakeHandler()._route_accounts_login_start(
            {"realm": "intl", "platform": "CLI", "proxySlot": "auto"})
        self.assertEqual(status, 200, body)
        self.assertEqual(calls, [("intl", "CLI", "auto")])
        self.assertEqual(body["state"], "abc123")

    def test_login_start_defaults_to_direct(self):
        calls = []

        class FakePool(object):
            def start_login(self, realm="intl", platform="CLI", proxy_slot=None):
                calls.append(proxy_slot)
                return {"state": "s", "authUrl": "u"}

        wb_proxy.POOL = FakePool()
        status, _ = FakeHandler()._route_accounts_login_start({})
        self.assertEqual(status, 200)
        self.assertEqual(calls, [None])

    def test_login_start_bad_slot_is_400(self):
        class FakePool(object):
            def start_login(self, realm="intl", platform="CLI", proxy_slot=None):
                raise wb_accounts.LoginProxySlotError("proxy slot slot-9 does not exist")

        wb_proxy.POOL = FakePool()
        status, _ = FakeHandler()._route_accounts_login_start(
            {"proxySlot": "slot-9"})
        self.assertEqual(status, 400)

    def test_accounts_set_proxy_slot(self):
        wb_settings.set_proxy_slots(wb_proxy.ACCOUNTS_DIR, [
            {"id": "", "name": "A", "url": "http://mihomo:17901", "enabled": True}])
        calls = []

        class FakePool(object):
            def set_proxy_slot(self, uid, slot_id):
                calls.append((uid, slot_id))
                return {"uid": uid, "proxySlot": slot_id}

        wb_proxy.POOL = FakePool()
        status, body = FakeHandler()._route_accounts_set(
            {"uid": "u1", "proxySlot": "slot-1"})
        self.assertEqual(status, 200, body)
        self.assertEqual(calls, [("u1", "slot-1")])
        self.assertEqual(body["account"]["proxySlot"], "slot-1")

        status, _ = FakeHandler()._route_accounts_set(
            {"uid": "u1", "proxySlot": "slot-404"})
        self.assertEqual(status, 404)

    def test_accounts_set_proxy_slot_unbind(self):
        calls = []

        class FakePool(object):
            def set_proxy_slot(self, uid, slot_id):
                calls.append(slot_id)
                return {"uid": uid, "proxySlot": ""}

        wb_proxy.POOL = FakePool()
        status, body = FakeHandler()._route_accounts_set(
            {"uid": "u1", "proxySlot": ""})
        self.assertEqual(status, 200, body)
        self.assertEqual(calls, [""])


if __name__ == "__main__":
    unittest.main(verbosity=2)
