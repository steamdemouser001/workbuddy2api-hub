"""X-Device-Token on OAuth login endpoints, login persistence, and refresh headers.

Run with: python tests/_test_device_token_login.py
All HTTP is mocked; tokens are synthetic and no credentials/network are used.
"""
import base64
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

_startup_dir = tempfile.TemporaryDirectory(prefix="device-token-login-")
os.environ["ACCOUNTS_DIR"] = _startup_dir.name
os.environ["WB_PROXY_USAGE_DIR"] = _startup_dir.name
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_accounts
import wb_settings

TOK_LITERAL = "v3:" + "L" * 40
TOK_OTHER = "v3:" + "O" * 40
TOK_FILE = "v3:" + "F" * 40

_real_upstream_config = wb_settings.upstream_config


def intl_enabled_upstream_config(accounts_dir):
    cfg = dict(_real_upstream_config(accounts_dir))
    cfg["device_token_intl"] = True
    return cfg


def make_jwt(sub="uid-login", exp=None):
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    claims = {"sub": sub}
    if exp is not None:
        claims["exp"] = exp
    payload = base64.urlsafe_b64encode(
        json.dumps(claims).encode("utf-8")).decode().rstrip("=")
    return header + "." + payload + ".sig"


class FakeResponse(object):
    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class DeviceTokenLoginTests(unittest.TestCase):
    def setUp(self):
        wb_accounts.clear_device_token_cache()
        self.checkin_patch = mock.patch.object(
            wb_accounts.Account, "checkin", lambda self, *a, **k: None)
        self.checkin_patch.start()

    def tearDown(self):
        self.checkin_patch.stop()

    def test_login_endpoints_carry_device_token_and_persist(self):
        with tempfile.TemporaryDirectory() as pool_dir:
            wb_settings.set_upstream_config(pool_dir, {"device_token": TOK_LITERAL})
            pool = wb_accounts.AccountPool(pool_dir)
            token = make_jwt("uid-login-1", exp=int(time.time()) + 3600)
            calls = []
            acct_requests = []

            def fake_http_json(url, data=None, method=None, headers=None,
                               timeout=30, retries=3, backoff=1.0, log=None,
                               proxy=""):
                calls.append({"url": url, "headers": dict(headers or {})})
                if "auth/state" in url:
                    return {"data": {"state": "st-1",
                                     "authUrl": "https://example.invalid/auth"}}
                if "auth/token" in url:
                    return {"code": 0, "data": {
                        "accessToken": token,
                        "refreshToken": "refresh-1",
                        "expiresAt": int(time.time()) + 3600,
                        "domain": "copilot.tencent.com",
                    }}
                raise AssertionError("unexpected http_json url: %s" % url)

            def fake_urlopen(req, timeout=30, proxy=""):
                acct_requests.append(req)
                return FakeResponse({"data": {"nickname": "Login Nick"}})

            with mock.patch.object(wb_accounts, "http_json",
                                   side_effect=fake_http_json), \
                    mock.patch.object(wb_accounts, "urlopen",
                                      side_effect=fake_urlopen):
                started = pool._start_login("cn", "CLI", "", "")
                self.assertEqual(started["state"], "st-1")
                self.assertEqual(
                    pool.logins["st-1"]["device_token"], TOK_LITERAL)
                self.assertEqual(calls[0]["headers"].get("X-Device-Token"),
                                 TOK_LITERAL)

                result = pool.poll_login("st-1")

            self.assertEqual(result["status"], "ok")
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1]["headers"].get("X-Device-Token"),
                             TOK_LITERAL)
            # The profile lookup must not carry the device token.
            self.assertEqual(len(acct_requests), 1)
            acct_headers = {k.lower(): v for k, v in acct_requests[0].headers.items()}
            self.assertNotIn("x-device-token", acct_headers)
            self.assertEqual(acct_headers.get("authorization"),
                             "Bearer " + token)

            account = pool.get("uid-login-1")
            self.assertIsNotNone(account)
            self.assertEqual(account.device_token, TOK_LITERAL)
            self.assertEqual(account.nickname, "Login Nick")
            self.assertEqual(account.accounts_dir, pool_dir)
            self.assertTrue(result["account"]["hasDeviceToken"])
            saved_path = os.path.join(pool_dir, "uid-login-1.json")
            with open(saved_path, encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertEqual(saved.get("deviceToken"), TOK_LITERAL)

    def test_poll_uses_token_stored_at_login_start(self):
        with tempfile.TemporaryDirectory() as pool_dir:
            wb_settings.set_upstream_config(pool_dir, {"device_token": TOK_LITERAL})
            pool = wb_accounts.AccountPool(pool_dir)
            token = make_jwt("uid-login-2", exp=int(time.time()) + 3600)
            token_headers = []

            def fake_http_json(url, data=None, method=None, headers=None,
                               timeout=30, retries=3, backoff=1.0, log=None,
                               proxy=""):
                if "auth/state" in url:
                    return {"data": {"state": "st-2",
                                     "authUrl": "https://example.invalid/auth"}}
                if "auth/token" in url:
                    token_headers.append(dict(headers or {}))
                    return {"code": 0, "data": {
                        "accessToken": token, "refreshToken": "refresh-2",
                        "expiresAt": int(time.time()) + 3600,
                    }}
                raise AssertionError("unexpected http_json url: %s" % url)

            def fake_urlopen(req, timeout=30, proxy=""):
                return FakeResponse({"data": {"nickname": "N"}})

            with mock.patch.object(wb_accounts, "http_json",
                                   side_effect=fake_http_json), \
                    mock.patch.object(wb_accounts, "urlopen",
                                      side_effect=fake_urlopen):
                pool._start_login("cn", "CLI", "", "")
                # Rotate the configured token after auth/state was started:
                # poll must reuse the token captured in login state.
                wb_settings.set_upstream_config(pool_dir,
                                                {"device_token": TOK_OTHER})
                result = pool.poll_login("st-2")

            self.assertEqual(result["status"], "ok")
            self.assertEqual(token_headers[0].get("X-Device-Token"), TOK_LITERAL)

    def test_poll_falls_back_to_login_token_when_state_has_none(self):
        with tempfile.TemporaryDirectory() as pool_dir:
            wb_settings.set_upstream_config(pool_dir, {"device_token": TOK_LITERAL})
            pool = wb_accounts.AccountPool(pool_dir)
            pool.logins["st-legacy"] = {
                "created": time.time(), "platform": "CLI", "realm": "cn",
                "proxy_slot": "", "proxy_url": "",
            }
            token = make_jwt("uid-login-3", exp=int(time.time()) + 3600)
            token_headers = []

            def fake_http_json(url, data=None, method=None, headers=None,
                               timeout=30, retries=3, backoff=1.0, log=None,
                               proxy=""):
                if "auth/token" in url:
                    token_headers.append(dict(headers or {}))
                    return {"code": 0, "data": {
                        "accessToken": token, "refreshToken": "refresh-3",
                        "expiresAt": int(time.time()) + 3600,
                    }}
                raise AssertionError("unexpected http_json url: %s" % url)

            with mock.patch.object(wb_accounts, "http_json",
                                   side_effect=fake_http_json), \
                    mock.patch.object(wb_accounts, "urlopen",
                                      side_effect=lambda req, **kw: FakeResponse({})):
                result = pool.poll_login("st-legacy")

            self.assertEqual(result["status"], "ok")
            self.assertEqual(token_headers[0].get("X-Device-Token"), TOK_LITERAL)

    def test_env_device_token_override_and_env_file(self):
        with tempfile.TemporaryDirectory() as pool_dir:
            wb_settings.set_upstream_config(pool_dir, {"device_token": TOK_LITERAL})
            pool = wb_accounts.AccountPool(pool_dir)
            with mock.patch.dict(os.environ, {
                    "CODEBUDDY_LOGIN_DEVICE_TOKEN": TOK_OTHER,
                    "CODEBUDDY_LOGIN_DEVICE_TOKEN_FILE": "",
            }):
                self.assertEqual(pool._login_device_token("cn"), TOK_OTHER)
            # Invalid env token is ignored and resolution falls through.
            with mock.patch.dict(os.environ, {
                    "CODEBUDDY_LOGIN_DEVICE_TOKEN": "bad token",
                    "CODEBUDDY_LOGIN_DEVICE_TOKEN_FILE": "",
            }):
                self.assertEqual(pool._login_device_token("cn"), TOK_LITERAL)
            # Env file is the second override step.
            token_file = os.path.join(pool_dir, "login-token.txt")
            with open(token_file, "w", encoding="utf-8") as fh:
                fh.write("  " + TOK_FILE + "\n")
            with mock.patch.dict(os.environ, {
                    "CODEBUDDY_LOGIN_DEVICE_TOKEN": "",
                    "CODEBUDDY_LOGIN_DEVICE_TOKEN_FILE": token_file,
            }):
                self.assertEqual(pool._login_device_token("cn"), TOK_FILE)
            # Intl is disabled by default, opt-in works.
            self.assertEqual(pool._login_device_token("intl"), "")
            with mock.patch.object(wb_settings, "upstream_config",
                                   side_effect=intl_enabled_upstream_config):
                self.assertEqual(pool._login_device_token("intl"), TOK_LITERAL)

    def test_start_login_header_uses_env_override(self):
        with tempfile.TemporaryDirectory() as pool_dir:
            wb_settings.set_upstream_config(pool_dir, {"device_token": TOK_LITERAL})
            pool = wb_accounts.AccountPool(pool_dir)
            seen = {}

            def fake_http_json(url, data=None, method=None, headers=None,
                               timeout=30, retries=3, backoff=1.0, log=None,
                               proxy=""):
                seen.update(headers or {})
                return {"data": {"state": "st-env",
                                 "authUrl": "https://example.invalid/auth"}}

            with mock.patch.dict(os.environ, {
                    "CODEBUDDY_LOGIN_DEVICE_TOKEN": TOK_OTHER,
                    "CODEBUDDY_LOGIN_DEVICE_TOKEN_FILE": "",
            }), mock.patch.object(wb_accounts, "http_json",
                                  side_effect=fake_http_json):
                pool._start_login("cn", "CLI", "", "")
            self.assertEqual(seen.get("X-Device-Token"), TOK_OTHER)
            self.assertEqual(pool.logins["st-env"]["device_token"], TOK_OTHER)

    def test_refresh_carries_device_token_and_plugin_source(self):
        with tempfile.TemporaryDirectory() as directory:
            wb_settings.set_upstream_config(directory, {"device_token": TOK_LITERAL})
            old_token = make_jwt("uid-refresh", exp=int(time.time()) + 100)
            new_token = make_jwt("uid-refresh", exp=int(time.time()) + 3600)
            account = wb_accounts.Account({
                "uid": "uid-refresh",
                "accessToken": old_token,
                "refreshToken": "refresh-old",
                "realm": "cn",
                "deviceToken": TOK_OTHER,
            }, os.path.join(directory, "uid-refresh.json"))
            account.save(directory)
            captured = {}

            def fake_http_json(url, data=None, method=None, headers=None,
                               timeout=30, retries=3, backoff=1.0, log=None,
                               proxy=""):
                captured["url"] = url
                captured["headers"] = dict(headers or {})
                return {"data": {"accessToken": new_token,
                                 "refreshToken": "refresh-new"}}

            with mock.patch.object(wb_accounts, "http_json",
                                   side_effect=fake_http_json):
                self.assertTrue(account.refresh())

            headers = captured["headers"]
            # Account-saved token beats the global literal fallback.
            self.assertEqual(headers.get("X-Device-Token"), TOK_OTHER)
            self.assertEqual(headers.get("X-Auth-Refresh-Source"), "plugin")
            self.assertEqual(headers.get("X-Refresh-Token"), "refresh-old")
            self.assertIn("X-Client-Version", headers)
            self.assertTrue("X-Trace-ID" in headers or "traceparent" in headers)
            with open(os.path.join(directory, "uid-refresh.json"),
                      encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertEqual(saved.get("deviceToken"), TOK_OTHER)
            self.assertEqual(saved.get("accessToken"), new_token)

    def test_intl_refresh_token_gated_by_switch(self):
        with tempfile.TemporaryDirectory() as directory:
            wb_settings.set_upstream_config(directory, {"device_token": TOK_LITERAL})
            old_token = make_jwt("uid-intl-refresh", exp=int(time.time()) + 100)
            new_token = make_jwt("uid-intl-refresh", exp=int(time.time()) + 3600)

            def run_refresh():
                account = wb_accounts.Account({
                    "uid": "uid-intl-refresh",
                    "accessToken": old_token,
                    "refreshToken": "refresh-old",
                    "realm": "intl",
                }, os.path.join(directory, "uid-intl-refresh.json"))
                captured = {}

                def fake_http_json(url, data=None, method=None, headers=None,
                                   timeout=30, retries=3, backoff=1.0, log=None,
                                   proxy=""):
                    captured.update(headers or {})
                    return {"data": {"accessToken": new_token,
                                     "refreshToken": "refresh-new"}}

                with mock.patch.object(wb_accounts, "http_json",
                                       side_effect=fake_http_json):
                    self.assertTrue(account.refresh())
                return captured

            headers = run_refresh()
            self.assertNotIn("X-Device-Token", headers)
            self.assertEqual(headers.get("X-Auth-Refresh-Source"), "plugin")

            with mock.patch.object(wb_settings, "upstream_config",
                                   side_effect=intl_enabled_upstream_config):
                headers = run_refresh()
            self.assertEqual(headers.get("X-Device-Token"), TOK_LITERAL)
            self.assertEqual(headers.get("X-Auth-Refresh-Source"), "plugin")


if __name__ == "__main__":
    unittest.main()
