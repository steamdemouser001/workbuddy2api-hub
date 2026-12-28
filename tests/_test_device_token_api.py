"""Device-token management API: auth helper, routes, limits and feeder wiring.

Run with: python tests/_test_device_token_api.py
"""
import email
import io
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

_startup_dir = tempfile.TemporaryDirectory(prefix="device-token-api-")
os.environ["ACCOUNTS_DIR"] = _startup_dir.name
os.environ["WB_PROXY_USAGE_DIR"] = _startup_dir.name
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_accounts
import wb_proxy as proxy
import wb_settings


class DispatchRequest(proxy.Handler):
    """A real Handler driven over an in-memory socket."""

    def __init__(self, path, headers=None, command="GET", body=b""):
        self.path = path
        self.command = command
        self.request_version = "HTTP/1.1"
        self.close_connection = True
        raw = "".join("%s: %s\r\n" % item for item in (headers or {}).items())
        self.headers = email.message_from_string(raw)
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status = None
        self._body_consumed = False
        self._json_etag = None
        self.key_entry = None
        self.client_address = ("127.0.0.1", 0)

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        pass

    def end_headers(self):
        pass

    def log_message(self, fmt, *args):
        pass

    def dispatch(self):
        getattr(self, "do_" + self.command)()
        raw = self.wfile.getvalue().decode("utf-8")
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        return self.status, payload, raw


class ContinueRecordingRequest(DispatchRequest):
    """DispatchRequest that records 100 Continue interim responses."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.continuations = []

    def send_response_only(self, code, message=None):
        if int(code) == 100:
            self.continuations.append(int(code))
        else:
            super().send_response_only(code, message)


class FakeFeeder(object):
    def __init__(self, accounts_dir, status=None, refresh=(True, {})):
        self.accounts_dir = accounts_dir
        self._status = status if status is not None else {
            "enabled": False, "found": True, "state": "disabled"}
        self._refresh = refresh
        self.status_calls = []
        self.refresh_calls = []
        self.woke = 0
        self.started = 0
        self.stopped = 0

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1

    def wake(self):
        self.woke += 1

    def status(self, redetect=False):
        self.status_calls.append(bool(redetect))
        return dict(self._status)

    def detect(self):
        return dict(self._status)

    def refresh_once(self, force=False):
        self.refresh_calls.append(bool(force))
        return self._refresh


class DeviceTokenApiBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="device-token-api-")
        self.addCleanup(self._tmp.cleanup)
        self.directory = self._tmp.name
        self._old = {
            "ACCOUNTS_DIR": proxy.ACCOUNTS_DIR,
            "API_KEY": proxy.API_KEY,
            "POOL": proxy.POOL,
            "DEVICE_TOKEN_FEEDER": proxy.DEVICE_TOKEN_FEEDER,
        }
        proxy.ACCOUNTS_DIR = self.directory
        proxy.API_KEY = None
        proxy.POOL = None
        proxy.DEVICE_TOKEN_FEEDER = None
        self.addCleanup(self._restore)

    def _restore(self):
        proxy.ACCOUNTS_DIR = self._old["ACCOUNTS_DIR"]
        proxy.API_KEY = self._old["API_KEY"]
        proxy.POOL = self._old["POOL"]
        proxy.DEVICE_TOKEN_FEEDER = self._old["DEVICE_TOKEN_FEEDER"]

    def configure_key(self, key="valid-key"):
        wb_settings.set_api_key(self.directory, key)

    def session(self):
        return {"X-Panel-Token": proxy.PANEL.create()}

    def key_headers(self, key="valid-key"):
        return {"Authorization": "Bearer " + key}

    def dispatch(self, path, headers=None, command="GET", body=b""):
        request = DispatchRequest(path, headers=headers, command=command, body=body)
        return request.dispatch()

    def put_body(self, payload, key="valid-key"):
        body = json.dumps(payload).encode("utf-8")
        headers = self.key_headers(key)
        headers["Content-Length"] = str(len(body))
        return headers, body


class DeviceTokenKeyValidTests(DeviceTokenApiBase):
    def test_no_keys_configured_rejects_everything(self):
        self.assertFalse(proxy.device_token_key_valid("", self.directory))
        self.assertFalse(proxy.device_token_key_valid("anything", self.directory))

    def test_enabled_key_accepted_wrong_and_disabled_rejected(self):
        wb_settings.set_api_keys(self.directory, [
            {"id": "k1", "name": "enabled", "key": "good-key", "enabled": True},
            {"id": "k2", "name": "disabled", "key": "disabled-key", "enabled": False},
        ])
        self.assertTrue(proxy.device_token_key_valid("good-key", self.directory))
        self.assertTrue(proxy.device_token_key_valid("  good-key  ", self.directory))
        self.assertFalse(proxy.device_token_key_valid("wrong", self.directory))
        self.assertFalse(proxy.device_token_key_valid("disabled-key", self.directory))
        self.assertFalse(proxy.device_token_key_valid("", self.directory))

    def test_deleted_key_is_not_accepted(self):
        wb_settings.set_api_keys(self.directory, [
            {"id": "k1", "name": "live", "key": "live-key", "enabled": True}])
        wb_settings.set_api_keys(self.directory, [], delete_ids=["k1"])
        self.assertFalse(proxy.device_token_key_valid("live-key", self.directory))

    def test_raw_settings_api_key_without_api_key_set_is_accepted(self):
        wb_settings.save(self.directory, {"api_key": "raw-key"})
        self.assertTrue(proxy.device_token_key_valid("raw-key", self.directory))
        self.assertFalse(proxy.device_token_key_valid("wrong", self.directory))


class DeviceTokenGetTests(DeviceTokenApiBase):
    def setUp(self):
        super().setUp()
        self.configure_key()
        self.status = {"source": "literal", "mode": "literal", "loaded": True}
        patcher = mock.patch.object(
            wb_accounts, "device_token_status",
            return_value=dict(self.status), create=True)
        self.status_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def test_anonymous_and_bad_key_are_refused(self):
        for headers in ({}, self.key_headers("wrong")):
            with self.subTest(headers=headers):
                status, payload, _raw = self.dispatch("/settings/device-token", headers)
                self.assertEqual(status, 401)
                self.assertIn("panel password required",
                              payload["error"]["message"])
                self.assertEqual(list(payload), ["error"])

    def test_api_key_and_panel_session_reach_status(self):
        for headers in (self.key_headers(), self.session()):
            with self.subTest(headers=headers):
                status, payload, _raw = self.dispatch(
                    "/settings/device-token", headers)
                self.assertEqual(status, 200)
                self.assertEqual(payload, self.status)
        self.status_mock.assert_called_with(self.directory)

    def test_account_status_route(self):
        account = object()
        pool = types.SimpleNamespace(
            get=lambda uid: account if uid == "uid-1" else None)
        proxy.POOL = pool
        acct_status = {"uid": "uid-1", "effective_source": "literal"}
        with mock.patch.object(
                wb_accounts, "account_device_token_status",
                return_value=acct_status, create=True) as acct_mock:
            status, payload, _raw = self.dispatch(
                "/settings/device-token/accounts/uid-1", self.key_headers())
            self.assertEqual(status, 200)
            self.assertEqual(payload, acct_status)
            acct_mock.assert_called_once_with(self.directory, account)

            status, payload, _raw = self.dispatch(
                "/settings/device-token/accounts/uid%2D1", self.key_headers())
            self.assertEqual(status, 200)
            self.assertEqual(payload, acct_status)

            status, payload, _raw = self.dispatch(
                "/settings/device-token/accounts/nope", self.key_headers())
            self.assertEqual(status, 404)
            self.assertEqual(payload["error"]["message"], "account not found")

            status, payload, _raw = self.dispatch(
                "/settings/device-token/accounts/uid-1")
            self.assertEqual(status, 401)

    def test_account_status_route_rejects_bad_uids_before_auth(self):
        for path in ("/settings/device-token/accounts/",
                     "/settings/device-token/accounts/a/b",
                     "/settings/device-token/accounts/a.b",
                     "/settings/device-token/accounts/a%20b"):
            for headers in ({}, self.key_headers()):
                with self.subTest(path=path, headers=headers):
                    status, payload, _raw = self.dispatch(path, headers)
                    self.assertEqual(status, 400, path)
                    self.assertEqual(payload["error"]["message"],
                                     "invalid account uid")


class DeviceTokenPutTests(DeviceTokenApiBase):
    def setUp(self):
        super().setUp()
        self.configure_key()
        self.status = {"source": "push", "length": 6, "pushed_accounts": 0}
        patcher = mock.patch.object(
            wb_accounts, "set_pushed_device_token",
            return_value=dict(self.status), create=True)
        self.set_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def test_put_global_accepts_token_and_ttl(self):
        headers, body = self.put_body({"token": "v3:abc", "ttl_seconds": 600})
        status, payload, _raw = self.dispatch(
            "/settings/device-token", headers, "PUT", body)
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "device_token_status": self.status})
        self.set_mock.assert_called_once_with(
            self.directory, "v3:abc", uid="", ttl_seconds=600)

    def test_ttl_defaults_to_zero_for_missing_or_null(self):
        for payload_in in ({"token": "v3:abc"}, {"token": "v3:abc", "ttl_seconds": None}):
            self.set_mock.reset_mock()
            headers, body = self.put_body(payload_in)
            status, _payload, _raw = self.dispatch(
                "/settings/device-token", headers, "PUT", body)
            self.assertEqual(status, 200)
            self.assertEqual(self.set_mock.call_args.kwargs["ttl_seconds"], 0)

    def test_put_account_passes_uid_and_rejects_bad_uids(self):
        headers, body = self.put_body({"token": "v3:acct"})
        status, payload, _raw = self.dispatch(
            "/settings/device-token/accounts/uid-1", headers, "PUT", body)
        self.assertEqual(status, 200)
        self.assertEqual(self.set_mock.call_args.kwargs["uid"], "uid-1")

        self.set_mock.reset_mock()
        for path in ("/settings/device-token/accounts/",
                     "/settings/device-token/accounts/a/b",
                     "/settings/device-token/accounts/a.b",
                     "/settings/device-token/accounts/a%20b"):
            headers, body = self.put_body({"token": "v3:acct"})
            status, payload, _raw = self.dispatch(path, headers, "PUT", body)
            self.assertEqual(status, 400, path)
            self.assertIn("invalid account uid", payload["error"]["message"])
        self.set_mock.assert_not_called()

    def test_put_with_expect_continue_sends_interim_once(self):
        headers, body = self.put_body({"token": "v3:abc"})
        headers["Expect"] = "100-continue"
        request = ContinueRecordingRequest(
            "/settings/device-token", headers=headers, command="PUT", body=body)
        status, _payload, _raw = request.dispatch()
        self.assertEqual(status, 200)
        self.assertEqual(request.continuations, [100])

    def test_invalid_json_and_non_object_bodies(self):
        headers = self.key_headers()
        headers["Content-Length"] = "7"
        status, payload, _raw = self.dispatch(
            "/settings/device-token", headers, "PUT", b"{not js")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["message"], "invalid json")

        body = b"[1, 2]"
        headers = self.key_headers()
        headers["Content-Length"] = str(len(body))
        status, payload, _raw = self.dispatch(
            "/settings/device-token", headers, "PUT", body)
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["message"], "body must be a JSON object")
        self.set_mock.assert_not_called()

    def test_body_over_limit_is_rejected(self):
        body = b'{"token":"' + b"x" * (proxy.DEVICE_TOKEN_PUT_MAX_BYTES + 1) + b'"}'
        headers = self.key_headers()
        headers["Content-Length"] = str(len(body))
        status, payload, _raw = self.dispatch(
            "/settings/device-token", headers, "PUT", body)
        self.assertEqual(status, 400)
        self.assertIn("invalid body (max 256 KiB)", payload["error"]["message"])
        self.set_mock.assert_not_called()

    def test_value_error_is_400_and_other_errors_are_sanitized(self):
        self.set_mock.side_effect = ValueError("invalid account uid")
        headers, body = self.put_body({"token": "v3:abc"})
        status, payload, _raw = self.dispatch(
            "/settings/device-token/accounts/bad uid!", headers, "PUT", body)
        self.assertEqual(status, 400)
        self.assertIn("invalid account uid", payload["error"]["message"])

        self.set_mock.side_effect = RuntimeError("boom v3:secret-token")
        headers, body = self.put_body({"token": "v3:secret-token"})
        status, payload, raw = self.dispatch(
            "/settings/device-token", headers, "PUT", body)
        self.assertEqual(status, 500)
        self.assertEqual(payload["error"]["message"], "device token push failed")
        self.assertNotIn("v3:secret-token", raw)

    def test_put_requires_authentication_but_panel_session_works(self):
        headers, body = self.put_body({"token": "v3:abc"})
        headers.pop("Authorization")
        status, payload, _raw = self.dispatch(
            "/settings/device-token", headers, "PUT", body)
        self.assertEqual(status, 401)
        self.set_mock.assert_not_called()

        headers, body = self.put_body({"token": "v3:abc"})
        headers.pop("Authorization")
        headers.update(self.session())
        status, payload, _raw = self.dispatch(
            "/settings/device-token", headers, "PUT", body)
        self.assertEqual(status, 200)


class DeviceTokenDeleteTests(DeviceTokenApiBase):
    def setUp(self):
        super().setUp()
        self.configure_key()
        self.status = {"source": "none", "pushed_accounts": 0}
        patcher = mock.patch.object(
            wb_accounts, "clear_pushed_device_token",
            return_value=dict(self.status), create=True)
        self.clear_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def test_global_delete_and_all_flag(self):
        status, payload, _raw = self.dispatch(
            "/settings/device-token", self.key_headers(), "DELETE")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "device_token_status": self.status})
        self.clear_mock.assert_called_once_with(
            self.directory, uid="", clear_all=False)

        for query, expected in (("?all=1", True), ("?all=true", True),
                                ("?all=0", False)):
            self.clear_mock.reset_mock()
            status, _payload, _raw = self.dispatch(
                "/settings/device-token" + query, self.key_headers(), "DELETE")
            self.assertEqual(status, 200)
            self.assertEqual(self.clear_mock.call_args.kwargs["clear_all"], expected)

    def test_account_delete_and_bad_uid(self):
        status, payload, _raw = self.dispatch(
            "/settings/device-token/accounts/uid-1",
            self.key_headers(), "DELETE")
        self.assertEqual(status, 200)
        self.assertEqual(self.clear_mock.call_args.kwargs["uid"], "uid-1")
        self.assertFalse(self.clear_mock.call_args.kwargs["clear_all"])

        self.clear_mock.reset_mock()
        for path in ("/settings/device-token/accounts/",
                     "/settings/device-token/accounts/a/b",
                     "/settings/device-token/accounts/a.b",
                     "/settings/device-token/accounts/a%20b"):
            status, payload, _raw = self.dispatch(
                path, self.key_headers(), "DELETE")
            self.assertEqual(status, 400, path)
            self.assertIn("invalid account uid", payload["error"]["message"])
        self.clear_mock.assert_not_called()

    def test_clear_value_error_is_400(self):
        self.clear_mock.side_effect = ValueError("invalid account uid")
        status, payload, _raw = self.dispatch(
            "/settings/device-token/accounts/uid-1",
            self.key_headers(), "DELETE")
        self.assertEqual(status, 400)
        self.assertIn("invalid account uid", payload["error"]["message"])

    def test_delete_drains_a_body_and_requires_auth(self):
        request = DispatchRequest(
            "/settings/device-token",
            headers=dict(self.key_headers(), **{"Content-Length": "2"}),
            command="DELETE", body=b"{}")
        status, payload, _raw = request.dispatch()
        self.assertEqual(status, 200)
        self.assertTrue(request._body_consumed)

        self.clear_mock.reset_mock()
        status, payload, _raw = self.dispatch(
            "/settings/device-token", {}, "DELETE")
        self.assertEqual(status, 401)
        self.clear_mock.assert_not_called()


class ExpectContinueTests(DeviceTokenApiBase):
    def test_error_path_sends_only_one_100_continue(self):
        request = ContinueRecordingRequest(
            "/settings/device-token",
            headers={"Expect": "100-continue", "Content-Length": "2"},
            command="DELETE", body=b"{}")
        status, _payload, _raw = request.dispatch()
        self.assertEqual(status, 401)
        self.assertEqual(request.continuations, [100])
        self.assertTrue(request._body_consumed)

    def test_parse_request_100_is_not_repeated(self):
        request = ContinueRecordingRequest(
            "/settings/device-token",
            headers={"Expect": "100-continue"},
            command="DELETE")
        self.assertTrue(request.handle_expect_100())
        self.assertTrue(request._expect_continue_sent)
        status, _payload, _raw = request.dispatch()
        self.assertEqual(status, 401)
        self.assertEqual(request.continuations, [100])

    def test_bodyless_panel_post_with_expect_sends_one_100_and_drains(self):
        request = ContinueRecordingRequest(
            "/settings/device-token/reload",
            headers={"Expect": "100-continue", "Content-Length": "2"},
            command="POST", body=b"{}")
        status, _payload, _raw = request.dispatch()
        self.assertEqual(status, 401)
        self.assertEqual(request.continuations, [100])
        self.assertTrue(request._body_consumed)


class DeviceTokenPostTests(DeviceTokenApiBase):
    def setUp(self):
        super().setUp()
        self.configure_key()
        self.token_status = {"source": "literal", "loaded": True}
        patcher = mock.patch.object(
            wb_accounts, "device_token_status",
            return_value=dict(self.token_status), create=True)
        self.status_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def test_reload_requires_panel_and_returns_status(self):
        with mock.patch.object(
                wb_accounts, "reload_device_token", create=True) as reload_mock:
            status, payload, _raw = self.dispatch(
                "/settings/device-token/reload", self.key_headers(), "POST")
            self.assertEqual(status, 401)
            reload_mock.assert_not_called()

            status, payload, _raw = self.dispatch(
                "/settings/device-token/reload", self.session(), "POST")
            self.assertEqual(status, 200)
            self.assertEqual(payload, {
                "ok": True, "device_token_status": self.token_status})
            reload_mock.assert_called_once_with(self.directory)

    def test_reload_failure_is_500(self):
        with mock.patch.object(
                wb_accounts, "reload_device_token", side_effect=RuntimeError("boom"),
                create=True):
            status, payload, _raw = self.dispatch(
                "/settings/device-token/reload", self.session(), "POST")
            self.assertEqual(status, 500)
            self.assertEqual(payload["error"]["message"], "device token reload failed")

    def test_feeder_detect_success_and_errors(self):
        fake = FakeFeeder(self.directory, status={
            "enabled": False, "found": True, "detected_variant": "domestic"})
        proxy.DEVICE_TOKEN_FEEDER = fake
        fake_mod = types.SimpleNamespace(
            LocalDeviceTokenFeeder=lambda accounts_dir, log=None: FakeFeeder(
                accounts_dir))
        with mock.patch.dict(sys.modules, {"wb_device_token_feeder": fake_mod}):
            status, payload, _raw = self.dispatch(
                "/settings/device-token/feeder/detect", self.session(), "POST")
            self.assertEqual(status, 200)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["device_token_feeder"],
                             {"enabled": False, "found": True,
                              "detected_variant": "domestic"})
            self.assertEqual(fake.status_calls, [True])

            # API key alone is refused on the feeder routes.
            status, payload, _raw = self.dispatch(
                "/settings/device-token/feeder/detect", self.key_headers(), "POST")
            self.assertEqual(status, 401)

            # Constructor / status failures degrade to ok=False, never a crash.
            fake.status = mock.Mock(side_effect=RuntimeError("boom"))
            status, payload, _raw = self.dispatch(
                "/settings/device-token/feeder/detect", self.session(), "POST")
            self.assertEqual(status, 200)
            self.assertFalse(payload["ok"])
            self.assertIn("detect failed", payload["error"])
            self.assertEqual(payload["device_token_feeder"], {})

        with mock.patch.dict(sys.modules, {"wb_device_token_feeder": None}):
            status, payload, _raw = self.dispatch(
                "/settings/device-token/feeder/detect", self.session(), "POST")
            self.assertEqual(status, 200)
            self.assertFalse(payload["ok"])
            self.assertIn("unavailable", payload["error"])
            self.assertEqual(payload["device_token_feeder"], {})

    def test_feeder_refresh_success_and_errors(self):
        fake = FakeFeeder(self.directory,
                          refresh=(True, {"last_error": "", "state": "ok"}))
        proxy.DEVICE_TOKEN_FEEDER = fake
        fake_mod = types.SimpleNamespace(
            LocalDeviceTokenFeeder=lambda accounts_dir, log=None: FakeFeeder(
                accounts_dir))
        with mock.patch.dict(sys.modules, {"wb_device_token_feeder": fake_mod}):
            status, payload, _raw = self.dispatch(
                "/settings/device-token/feeder/refresh", self.session(), "POST")
            self.assertEqual(status, 200)
            self.assertEqual(payload, {
                "ok": True,
                "error": "",
                "device_token_feeder": {"last_error": "", "state": "ok"},
                "device_token_status": self.token_status,
            })
            self.assertEqual(fake.refresh_calls, [True])

            fake._refresh = (False, {"last_error": "no sdk"})
            status, payload, _raw = self.dispatch(
                "/settings/device-token/feeder/refresh", self.session(), "POST")
            self.assertEqual(status, 200)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"], "no sdk")

            fake._refresh = (False, {})
            status, payload, _raw = self.dispatch(
                "/settings/device-token/feeder/refresh", self.session(), "POST")
            self.assertEqual(status, 200)
            self.assertEqual(payload["error"], "刷新失败")

            fake.refresh_once = mock.Mock(side_effect=RuntimeError("boom"))
            status, payload, _raw = self.dispatch(
                "/settings/device-token/feeder/refresh", self.session(), "POST")
            self.assertEqual(status, 200)
            self.assertFalse(payload["ok"])
            self.assertIn("refresh failed", payload["error"])
            self.assertEqual(payload["device_token_feeder"], {})

        with mock.patch.dict(sys.modules, {"wb_device_token_feeder": None}):
            status, payload, _raw = self.dispatch(
                "/settings/device-token/feeder/refresh", self.session(), "POST")
            self.assertEqual(status, 200)
            self.assertFalse(payload["ok"])
            self.assertIn("unavailable", payload["error"])
            self.assertEqual(payload["device_token_feeder"], {})


class DeviceTokenSettingsSaveAndViewTests(DeviceTokenApiBase):
    def setUp(self):
        super().setUp()
        self.token_status = {"source": "literal", "loaded": True}
        patcher = mock.patch.object(
            wb_accounts, "device_token_status",
            return_value=dict(self.token_status), create=True)
        self.status_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def _post_settings(self, payload, headers=None):
        body = json.dumps(payload).encode("utf-8")
        headers = dict(headers or self.session())
        headers["Content-Length"] = str(len(body))
        return self.dispatch("/settings/save", headers, "POST", body)

    def test_feeder_settings_save_wakes_and_returns_status(self):
        fake = FakeFeeder(self.directory, status={
            "enabled": True, "interval_seconds": 120, "found": True})
        proxy.DEVICE_TOKEN_FEEDER = fake
        fake_mod = types.SimpleNamespace(
            LocalDeviceTokenFeeder=lambda accounts_dir, log=None: FakeFeeder(
                accounts_dir))
        with mock.patch.dict(sys.modules, {"wb_device_token_feeder": fake_mod}):
            status, payload, _raw = self._post_settings({
                "device_token_feeder": {"enabled": True, "interval_seconds": 120}})
        self.assertEqual(status, 200, payload)
        self.assertEqual(fake.woke, 1)
        self.assertEqual(payload["device_token_feeder"]["enabled"], True)
        cfg = wb_settings.device_token_feeder_config(self.directory)
        self.assertIs(cfg["enabled"], True)
        self.assertEqual(cfg["interval_seconds"], 120)

    def test_feeder_settings_save_rejects_invalid_patch(self):
        status, payload, _raw = self._post_settings({
            "device_token_feeder": {"interval_seconds": 5}})
        self.assertEqual(status, 400)
        self.assertIn("interval_seconds", payload["error"]["message"])

    def test_upstream_save_redacts_token_and_clears_cache(self):
        with mock.patch.object(
                wb_accounts, "clear_device_token_cache", create=True) as clear_mock:
            status, payload, raw = self._post_settings({
                "upstream": {
                    "device_token": "super-secret-token",
                    "device_token_file": "",
                    "device_token_intl": True,
                }})
        self.assertEqual(status, 200, payload)
        self.assertNotIn("device_token", payload["upstream"])
        self.assertNotIn("super-secret-token", raw)
        self.assertEqual(payload["device_token_status"], self.token_status)
        clear_mock.assert_called_once_with()
        cfg = wb_settings.upstream_config(self.directory)
        self.assertEqual(cfg["device_token"], "super-secret-token")
        self.assertIs(cfg["device_token_intl"], True)

    def test_runtime_settings_view_exposes_status_and_redacts_token(self):
        wb_settings.set_upstream_config(self.directory, {
            "device_token": "super-secret-token", "device_token_file": ""})
        fake = FakeFeeder(self.directory, status={"enabled": False, "found": True})
        proxy.DEVICE_TOKEN_FEEDER = fake
        fake_mod = types.SimpleNamespace(
            LocalDeviceTokenFeeder=lambda accounts_dir, log=None: FakeFeeder(
                accounts_dir))
        with mock.patch.dict(sys.modules, {"wb_device_token_feeder": fake_mod}):
            view = proxy.runtime_settings_view()
        self.assertNotIn("device_token", view["upstream"])
        self.assertEqual(view["device_token_status"], self.token_status)
        self.assertEqual(view["device_token_feeder"],
                         {"enabled": False, "found": True})

    def test_runtime_settings_view_degrades_to_empty_dicts(self):
        self.status_mock.side_effect = RuntimeError("boom")
        with mock.patch.dict(sys.modules, {"wb_device_token_feeder": None}):
            view = proxy.runtime_settings_view()
        self.assertEqual(view["device_token_status"], {})
        self.assertEqual(view["device_token_feeder"], {})


if __name__ == "__main__":
    unittest.main()
