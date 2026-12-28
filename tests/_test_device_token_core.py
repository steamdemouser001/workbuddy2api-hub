"""X-Device-Token core logic: five-layer resolution, push state, headers, persistence.

Run with: python tests/_test_device_token_core.py
No upstream credentials or outbound network are used. All tokens are synthetic.
"""
import base64
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

_startup_dir = tempfile.TemporaryDirectory(prefix="device-token-core-")
os.environ["ACCOUNTS_DIR"] = _startup_dir.name
os.environ["WB_PROXY_USAGE_DIR"] = _startup_dir.name
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_accounts
import wb_settings

TOK_PUSHED = "v3:" + "P" * 40
TOK_FILE = "v3:" + "F" * 40
TOK_GLOBAL_PUSH = "v3:" + "G" * 40
TOK_ACCOUNT = "v3:" + "A" * 40
TOK_LITERAL = "v3:" + "L" * 40
TOK_DEFAULT = "v3:" + "D" * 40
TOK_DIR_A = "v3:" + "B" * 40
TOK_DIR_B = "v3:" + "C" * 40
TOK_NEW = "v3:" + "N" * 40
TOK_OTHER = "v3:" + "O" * 40

_real_upstream_config = wb_settings.upstream_config


def intl_enabled_upstream_config(accounts_dir):
    """Wrap the real config and force upstream.device_token_intl=true."""
    cfg = dict(_real_upstream_config(accounts_dir))
    cfg["device_token_intl"] = True
    return cfg


def make_jwt(sub="uid-import"):
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": sub}).encode("utf-8")).decode().rstrip("=")
    return header + "." + payload + ".sig"


def make_account(directory, uid="uid-device", realm="cn", product="workbuddy",
                 device_token=None, extra=None):
    data = {"uid": uid, "accessToken": "t", "realm": realm, "product": product}
    if device_token is not None:
        data["deviceToken"] = device_token
    if extra:
        data.update(extra)
    return wb_accounts.Account(data, os.path.join(directory, uid + ".json"))


class DeviceTokenCoreTests(unittest.TestCase):
    def setUp(self):
        wb_accounts.clear_device_token_cache()

    def test_constants_and_uid_sanitizer(self):
        self.assertEqual(wb_accounts._DEVICE_TOKEN_TTL, 5)
        self.assertEqual(wb_accounts._DEVICE_TOKEN_MAX_BYTES, 131072)
        self.assertEqual(wb_accounts._DEVICE_TOKEN_PUSH_FILE, ".wb-device-tokens.state")
        self.assertEqual(wb_accounts._DEVICE_TOKEN_MAX_PUSHED_UIDS, 2048)
        self.assertEqual(wb_accounts._DEVICE_TOKEN_STALE_SECONDS, 300)
        self.assertEqual(wb_accounts._DEVICE_TOKEN_MAX_TTL_SECONDS, 86400)
        self.assertEqual(wb_accounts._DEVICE_TOKEN_PUSH_MAX_BYTES, 32 * 1024 * 1024)
        self.assertEqual(wb_accounts.sanitize_device_token_uid("abc_123-X"), "abc_123-X")
        for bad in ("", "a b", "a/b", "../x", "x" * 129, "uid.dot"):
            self.assertEqual(wb_accounts.sanitize_device_token_uid(bad), "",
                             msg=repr(bad))

    def test_five_layer_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            token_file = os.path.join(directory, "device_token")
            with open(token_file, "w", encoding="utf-8") as fh:
                fh.write(TOK_FILE)
            wb_settings.set_upstream_config(directory, {
                "device_token": TOK_LITERAL,
                "device_token_file": token_file,
            })
            uid = "uid-layer"
            wb_accounts.set_pushed_device_token(directory, TOK_GLOBAL_PUSH)
            wb_accounts.set_pushed_device_token(directory, TOK_PUSHED, uid=uid)

            # 1. per-UID push beats everything else
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid=uid,
                                                 account_token=TOK_ACCOUNT),
                TOK_PUSHED)

            # 2. file beats global push / account / literal
            wb_accounts.clear_pushed_device_token(directory, uid=uid)
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid=uid,
                                                 account_token=TOK_ACCOUNT),
                TOK_FILE)

            # 3. global push beats account / literal
            wb_settings.set_upstream_config(directory, {"device_token_file": ""})
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid=uid,
                                                 account_token=TOK_ACCOUNT),
                TOK_GLOBAL_PUSH)

            # 4. account saved token beats literal
            wb_accounts.clear_pushed_device_token(directory)
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid=uid,
                                                 account_token=TOK_ACCOUNT),
                TOK_ACCOUNT)

            # 5. global literal is the last resort
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid=uid,
                                                 account_token=""),
                TOK_LITERAL)

            wb_settings.set_upstream_config(directory, {"device_token": ""})
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid=uid,
                                                 account_token=""), "")

    def test_per_uid_push_only_blocks_literal_fallback_for_known_uid(self):
        with tempfile.TemporaryDirectory() as directory:
            wb_settings.set_upstream_config(directory, {"device_token": TOK_LITERAL})
            wb_accounts.set_pushed_device_token(directory, TOK_PUSHED, uid="uid-a")
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid="uid-a"), TOK_PUSHED)
            # Known uid with only another account's push: no literal fallback.
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid="uid-b"), "")
            # Account-level token still applies to the known uid.
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid="uid-b",
                                                 account_token=TOK_ACCOUNT),
                TOK_ACCOUNT)
            # Empty uid (login endpoints) still uses the global literal.
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid=""), TOK_LITERAL)

    def test_directory_mode_missing_uid_never_falls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            token_dir = os.path.join(directory, "devtokens")
            os.makedirs(token_dir)
            with open(os.path.join(token_dir, "default.txt"), "w",
                      encoding="utf-8") as fh:
                fh.write(TOK_DEFAULT)
            with open(os.path.join(token_dir, "uid-a.txt"), "w",
                      encoding="utf-8") as fh:
                fh.write(TOK_DIR_A)
            with open(os.path.join(token_dir, "uid-b"), "w",
                      encoding="utf-8") as fh:
                fh.write(TOK_DIR_B)
            wb_settings.set_upstream_config(directory, {
                "device_token": TOK_LITERAL,
                "device_token_file": token_dir,
            })
            wb_accounts.set_pushed_device_token(directory, TOK_GLOBAL_PUSH)

            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid="uid-a",
                                                 account_token=TOK_ACCOUNT),
                TOK_DIR_A)
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid="uid-b",
                                                 account_token=TOK_ACCOUNT),
                TOK_DIR_B)
            # Missing per-UID file is strict: no default.txt, global push,
            # account token or literal fallback.
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid="uid-missing",
                                                 account_token=TOK_ACCOUNT),
                "")
            # Empty uid reads default.txt.
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid="",
                                                 account_token=TOK_ACCOUNT),
                TOK_DEFAULT)

            status = wb_accounts.device_token_status(directory)
            self.assertEqual(status["mode"], "directory")
            self.assertEqual(status["source"], "directory")
            self.assertTrue(status["loaded"])
            self.assertTrue(status["ready"])

            missing_account = make_account(directory, uid="uid-missing")
            acc_status = wb_accounts.account_device_token_status(
                directory, missing_account)
            self.assertEqual(acc_status["effective_source"], "directory")
            self.assertFalse(acc_status["ready"])
            self.assertEqual(acc_status["length"], 0)
            self.assertEqual(acc_status["token_prefix"], "")
            self.assertIn("严格不回退", acc_status["hint"])

    def test_default_dir_file_without_txt_suffix(self):
        with tempfile.TemporaryDirectory() as directory:
            token_dir = os.path.join(directory, "devtokens")
            os.makedirs(token_dir)
            with open(os.path.join(token_dir, "default"), "w",
                      encoding="utf-8") as fh:
                fh.write(TOK_DEFAULT)
            wb_settings.set_upstream_config(directory, {"device_token_file": token_dir})
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid=""), TOK_DEFAULT)

    def test_push_ttl_expiry_is_pruned(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(wb_accounts.time, "time", return_value=1000.0):
                status = wb_accounts.set_pushed_device_token(
                    directory, TOK_GLOBAL_PUSH, ttl_seconds=10)
            self.assertEqual(status["expires_at"], 1010)
            self.assertEqual(status["updated_at"], 1000)
            with mock.patch.object(wb_accounts.time, "time", return_value=1005.0):
                self.assertEqual(wb_accounts.resolve_device_token(directory),
                                 TOK_GLOBAL_PUSH)
            with mock.patch.object(wb_accounts.time, "time", return_value=1011.0):
                self.assertEqual(wb_accounts.resolve_device_token(directory), "")
                status = wb_accounts.device_token_status(directory)
                self.assertFalse(status["loaded"])
                self.assertEqual(status["pushed_accounts"], 0)

            # Per-UID TTL expiry too.
            with mock.patch.object(wb_accounts.time, "time", return_value=2000.0):
                wb_accounts.set_pushed_device_token(
                    directory, TOK_PUSHED, uid="uid-ttl", ttl_seconds=5)
            with mock.patch.object(wb_accounts.time, "time", return_value=2004.0):
                self.assertEqual(
                    wb_accounts.resolve_device_token(directory, uid="uid-ttl"),
                    TOK_PUSHED)
            with mock.patch.object(wb_accounts.time, "time", return_value=2006.0):
                self.assertEqual(
                    wb_accounts.resolve_device_token(directory, uid="uid-ttl"), "")

    def test_push_validation_and_uid_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            for bad in ("", "   ", "bad token", "tok\nline", "t\u00e9ok"):
                with self.assertRaises(ValueError, msg=repr(bad)):
                    wb_accounts.set_pushed_device_token(directory, bad)
            with self.assertRaises(ValueError):
                wb_accounts.set_pushed_device_token(directory, TOK_GLOBAL_PUSH,
                                                    uid="bad/uid")
            for bad_ttl in (-1, 86401, 1.5, True, "10"):
                with self.assertRaises(ValueError, msg=repr(bad_ttl)):
                    wb_accounts.set_pushed_device_token(
                        directory, TOK_GLOBAL_PUSH, ttl_seconds=bad_ttl)
            with mock.patch.object(wb_accounts, "_DEVICE_TOKEN_MAX_PUSHED_UIDS", 2):
                wb_accounts.set_pushed_device_token(directory, TOK_PUSHED, uid="uid-1")
                wb_accounts.set_pushed_device_token(directory, TOK_PUSHED, uid="uid-2")
                # Updating an existing uid is allowed at the cap.
                wb_accounts.set_pushed_device_token(directory, TOK_OTHER, uid="uid-1")
                with self.assertRaises(ValueError):
                    wb_accounts.set_pushed_device_token(
                        directory, TOK_PUSHED, uid="uid-3")

    def test_clear_pushed_device_token(self):
        with tempfile.TemporaryDirectory() as directory:
            wb_accounts.set_pushed_device_token(directory, TOK_GLOBAL_PUSH)
            wb_accounts.set_pushed_device_token(directory, TOK_PUSHED, uid="uid-1")
            wb_accounts.set_pushed_device_token(directory, TOK_OTHER, uid="uid-2")
            state_path = os.path.join(directory, wb_accounts._DEVICE_TOKEN_PUSH_FILE)
            self.assertTrue(os.path.isfile(state_path))

            status = wb_accounts.clear_pushed_device_token(directory, uid="uid-1")
            self.assertEqual(status["pushed_accounts"], 1)
            self.assertEqual(wb_accounts.resolve_device_token(directory, uid="uid-1"),
                             TOK_GLOBAL_PUSH)

            status = wb_accounts.clear_pushed_device_token(directory)
            self.assertEqual(wb_accounts.resolve_device_token(directory), "")
            self.assertEqual(wb_accounts.resolve_device_token(directory, uid="uid-2"),
                             TOK_OTHER)
            self.assertEqual(status["pushed_accounts"], 1)

            status = wb_accounts.clear_pushed_device_token(directory, clear_all=True)
            self.assertEqual(status["pushed_accounts"], 0)
            self.assertEqual(wb_accounts.resolve_device_token(directory), "")
            self.assertFalse(os.path.exists(state_path))

    def test_token_size_and_ascii_validation(self):
        max_bytes = wb_accounts._DEVICE_TOKEN_MAX_BYTES
        self.assertTrue(wb_accounts.valid_device_token("v3:" + "A" * 40))
        self.assertTrue(wb_accounts.valid_device_token("a" * max_bytes))
        self.assertFalse(wb_accounts.valid_device_token(""))
        self.assertFalse(wb_accounts.valid_device_token("a" * (max_bytes + 1)))
        for bad in ("tok next", "tok\nnext", "tok\rnext", "tok\tnext",
                    "tok\u00e9", "tok\x00"):
            self.assertFalse(wb_accounts.valid_device_token(bad), msg=repr(bad))

        self.assertEqual(wb_accounts.clean_device_token("  " + TOK_PUSHED + "  "),
                         TOK_PUSHED)
        for bad in ("", "   ", "bad token", "t\u00e9ok", "a" * (max_bytes + 1), 123):
            with self.assertRaises(ValueError, msg=repr(bad)):
                wb_accounts.clean_device_token(bad)

        with tempfile.TemporaryDirectory() as directory:
            # A token at the 128 KiB boundary is accepted from a file.
            ok_file = os.path.join(directory, "ok.txt")
            with open(ok_file, "w", encoding="utf-8") as fh:
                fh.write("a" * max_bytes)
            self.assertEqual(wb_accounts._read_device_token_file(ok_file),
                             "a" * max_bytes)
            # One byte over the limit is rejected.
            big_file = os.path.join(directory, "big.txt")
            with open(big_file, "w", encoding="utf-8") as fh:
                fh.write("a" * (max_bytes + 1))
            self.assertEqual(wb_accounts._read_device_token_file(big_file), "")
            # Non-ASCII content is rejected.
            bad_file = os.path.join(directory, "bad.txt")
            with open(bad_file, "w", encoding="utf-8") as fh:
                fh.write("v3:\u00e9" + "A" * 40)
            self.assertEqual(wb_accounts._read_device_token_file(bad_file), "")

    def test_five_second_file_and_push_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            token_file = os.path.join(directory, "device_token")
            with open(token_file, "w", encoding="utf-8") as fh:
                fh.write("tok-old")
            wb_settings.set_upstream_config(directory, {"device_token_file": token_file})
            with mock.patch.object(wb_accounts.time, "time", return_value=1000.0):
                self.assertEqual(wb_accounts.resolve_device_token(directory),
                                 "tok-old")
                status = wb_accounts.device_token_status(directory)
                self.assertEqual(status["cached_at"], 1000)
            with open(token_file, "w", encoding="utf-8") as fh:
                fh.write("tok-new")
            with mock.patch.object(wb_accounts.time, "time", return_value=1004.0):
                self.assertEqual(wb_accounts.resolve_device_token(directory),
                                 "tok-old")
            with mock.patch.object(wb_accounts.time, "time", return_value=1006.0):
                self.assertEqual(wb_accounts.resolve_device_token(directory),
                                 "tok-new")

            # Push state uses the same 5s cache.
            wb_settings.set_upstream_config(directory, {"device_token_file": ""})
            with mock.patch.object(wb_accounts.time, "time", return_value=2000.0):
                wb_accounts.set_pushed_device_token(directory, TOK_GLOBAL_PUSH)
                self.assertEqual(wb_accounts.resolve_device_token(directory),
                                 TOK_GLOBAL_PUSH)
            state_path = os.path.join(directory, wb_accounts._DEVICE_TOKEN_PUSH_FILE)
            with open(state_path, "w", encoding="utf-8") as fh:
                json.dump({"global": {"token": TOK_NEW, "updated_at": 2000.0,
                                      "expires_at": 0}, "accounts": {}}, fh)
            with mock.patch.object(wb_accounts.time, "time", return_value=2004.0):
                self.assertEqual(wb_accounts.resolve_device_token(directory),
                                 TOK_GLOBAL_PUSH)
            with mock.patch.object(wb_accounts.time, "time", return_value=2006.0):
                self.assertEqual(wb_accounts.resolve_device_token(directory),
                                 TOK_NEW)

    def test_clear_cache_and_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            token_file = os.path.join(directory, "device_token")
            with open(token_file, "w", encoding="utf-8") as fh:
                fh.write(TOK_FILE)
            wb_settings.set_upstream_config(directory, {"device_token_file": token_file})
            self.assertEqual(wb_accounts.resolve_device_token(directory), TOK_FILE)
            wb_accounts.set_pushed_device_token(directory, TOK_GLOBAL_PUSH)
            self.assertTrue(wb_accounts._DEVICE_TOKEN_FILE_CACHE)
            self.assertTrue(wb_accounts._DEVICE_TOKEN_PUSH_CACHE)

            wb_accounts.clear_device_token_cache()
            self.assertEqual(wb_accounts._DEVICE_TOKEN_FILE_CACHE, {})
            self.assertEqual(wb_accounts._DEVICE_TOKEN_PUSH_CACHE, {})
            for key in ("key", "token", "at"):
                self.assertIn(key, wb_accounts._DEVICE_TOKEN_CACHE)
            self.assertIsNone(wb_accounts._DEVICE_TOKEN_CACHE["key"])
            self.assertEqual(wb_accounts._DEVICE_TOKEN_CACHE["token"], "")
            self.assertEqual(wb_accounts._DEVICE_TOKEN_CACHE["at"], 0.0)

            self.assertEqual(wb_accounts.reload_device_token(directory), TOK_FILE)

    def test_device_token_status_is_redacted(self):
        with tempfile.TemporaryDirectory() as directory:
            wb_settings.set_upstream_config(directory, {"device_token": TOK_LITERAL})
            status = wb_accounts.device_token_status(directory)
            expected_keys = {
                "source", "mode", "configured_file", "loaded", "ready",
                "stale", "length", "token_prefix", "updated_at", "expires_at",
                "pushed_accounts", "intl_enabled", "cached_at",
            }
            self.assertEqual(set(status.keys()), expected_keys)
            self.assertEqual(status["source"], "literal")
            self.assertEqual(status["mode"], "literal")
            self.assertTrue(status["loaded"])
            self.assertTrue(status["ready"])
            self.assertEqual(status["length"], len(TOK_LITERAL))
            self.assertEqual(status["token_prefix"], TOK_LITERAL[:6] + "...")
            self.assertFalse(status["intl_enabled"])
            blob = json.dumps(status)
            self.assertNotIn(TOK_LITERAL, blob)
            self.assertNotIn(TOK_LITERAL, repr(status))

            # Stale detection on a pushed token.
            wb_settings.set_upstream_config(directory, {"device_token": ""})
            with mock.patch.object(wb_accounts.time, "time", return_value=1000.0):
                wb_accounts.set_pushed_device_token(directory, TOK_GLOBAL_PUSH)
            with mock.patch.object(wb_accounts.time, "time", return_value=1400.0):
                status = wb_accounts.device_token_status(directory)
            self.assertEqual(status["source"], "push")
            self.assertTrue(status["stale"])
            self.assertEqual(status["updated_at"], 1000)
            self.assertNotIn(TOK_GLOBAL_PUSH, json.dumps(status))

    def test_account_device_token_status_and_redaction(self):
        with tempfile.TemporaryDirectory() as directory:
            cn = make_account(directory, uid="uid-cn", realm="cn",
                              device_token=TOK_ACCOUNT)
            status = wb_accounts.account_device_token_status(directory, cn)
            expected_keys = {
                "uid", "realm", "product", "allowed", "blocked_reason",
                "effective_source", "ready", "stale", "length", "token_prefix",
                "updated_at", "expires_at", "has_account_push",
                "has_account_saved", "hint",
            }
            self.assertEqual(set(status.keys()), expected_keys)
            self.assertTrue(status["allowed"])
            self.assertEqual(status["blocked_reason"], "")
            self.assertEqual(status["effective_source"], "account_saved")
            self.assertTrue(status["ready"])
            self.assertTrue(status["has_account_saved"])
            self.assertFalse(status["has_account_push"])
            self.assertEqual(status["length"], len(TOK_ACCOUNT))
            self.assertEqual(status["token_prefix"], TOK_ACCOUNT[:6] + "...")
            self.assertIn("账号凭据", status["hint"])
            self.assertNotIn(TOK_ACCOUNT, json.dumps(status))

            intl = make_account(directory, uid="uid-intl", realm="intl",
                                device_token=TOK_ACCOUNT)
            status = wb_accounts.account_device_token_status(directory, intl)
            self.assertFalse(status["allowed"])
            self.assertEqual(status["blocked_reason"], "intl_disabled")
            self.assertEqual(status["effective_source"], "none")
            self.assertFalse(status["ready"])
            self.assertEqual(status["length"], 0)
            self.assertIn("国际版", status["hint"])
            self.assertNotIn(TOK_ACCOUNT, json.dumps(status))

            with mock.patch.object(wb_settings, "upstream_config",
                                   side_effect=intl_enabled_upstream_config):
                status = wb_accounts.account_device_token_status(directory, intl)
            self.assertTrue(status["allowed"])
            self.assertEqual(status["blocked_reason"], "")
            self.assertEqual(status["effective_source"], "account_saved")
            self.assertTrue(status["ready"])

            # Per-UID push wins and is redacted.
            wb_accounts.set_pushed_device_token(directory, TOK_PUSHED, uid="uid-cn")
            status = wb_accounts.account_device_token_status(directory, cn)
            self.assertEqual(status["effective_source"], "account_push")
            self.assertTrue(status["has_account_push"])
            self.assertTrue(status["ready"])
            self.assertEqual(status["token_prefix"], TOK_PUSHED[:6] + "...")
            self.assertNotIn(TOK_PUSHED, json.dumps(status))

    def test_intl_switch_and_billing_headers(self):
        with tempfile.TemporaryDirectory() as directory:
            wb_settings.set_upstream_config(directory, {"device_token": TOK_LITERAL})
            intl = make_account(directory, uid="uid-intl", realm="intl")
            self.assertFalse(wb_accounts.device_token_allowed_for_realm(
                directory, "intl"))
            self.assertFalse(wb_accounts.device_token_allowed_for_realm(
                directory, "other"))
            self.assertTrue(wb_accounts.device_token_allowed_for_realm(
                directory, "cn"))

            chat = intl.headers("chat")
            self.assertNotIn("X-Device-Token", chat)
            billing = intl.headers("billing")
            self.assertNotIn("X-Device-Token", billing)
            self.assertIn("X-Machine-ID", billing)
            self.assertIn("X-Session-ID", billing)

            with mock.patch.object(wb_settings, "upstream_config",
                                   side_effect=intl_enabled_upstream_config):
                self.assertTrue(wb_accounts.device_token_allowed_for_realm(
                    directory, "intl"))
                chat = intl.headers("chat")
                self.assertEqual(chat["X-Device-Token"], TOK_LITERAL)
                billing = intl.headers("billing")
                self.assertEqual(billing["X-Device-Token"], TOK_LITERAL)
                # Real device token and derived IDs are mutually exclusive.
                self.assertNotIn("X-Machine-ID", billing)
                self.assertNotIn("X-Session-ID", billing)
                status = wb_accounts.device_token_status(directory)
                self.assertTrue(status["intl_enabled"])

    def test_billing_headers_mutual_exclusion_and_cli_sends(self):
        with tempfile.TemporaryDirectory() as directory:
            cn = make_account(directory, uid="uid-cn", realm="cn")
            # No token: derived IDs stay on billing.
            billing = cn.headers("billing")
            self.assertNotIn("X-Device-Token", billing)
            self.assertIn("X-Machine-ID", billing)
            self.assertIn("X-Session-ID", billing)

            wb_settings.set_upstream_config(directory, {"device_token": TOK_LITERAL})
            billing = cn.headers("billing")
            self.assertEqual(billing["X-Device-Token"], TOK_LITERAL)
            self.assertNotIn("X-Machine-ID", billing)
            self.assertNotIn("X-Session-ID", billing)

            # CLI identity is no longer skipped (aligned with upstream 2.9.2).
            cli = make_account(directory, uid="uid-cli", realm="cn", product="cli")
            self.assertEqual(cli.headers("chat")["X-Device-Token"], TOK_LITERAL)
            self.assertEqual(cli.headers("billing")["X-Device-Token"], TOK_LITERAL)

    def test_vscode_error_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            vscode = make_account(directory, uid="uid-vs", realm="cn",
                                  product="vscode")
            chat = vscode.headers("chat")
            self.assertNotIn("X-Device-Token", chat)
            self.assertEqual(chat.get("X-Device-Token-Error"), "sdk_not_initialized")

            # Enterprise VSCode does not emit the error placeholder.
            enterprise = make_account(directory, uid="uid-vs-ent", realm="cn",
                                      product="vscode",
                                      extra={"enterpriseId": "ent-1"})
            chat = enterprise.headers("chat")
            self.assertNotIn("X-Device-Token", chat)
            self.assertNotIn("X-Device-Token-Error", chat)

            # Once a token is available it replaces the error placeholder.
            wb_settings.set_upstream_config(directory, {"device_token": TOK_LITERAL})
            chat = vscode.headers("chat")
            self.assertEqual(chat["X-Device-Token"], TOK_LITERAL)
            self.assertNotIn("X-Device-Token-Error", chat)

            # Intl VSCode has no token by default, so the fallback applies.
            wb_settings.set_upstream_config(directory, {"device_token": ""})
            intl_vscode = make_account(directory, uid="uid-vs-intl", realm="intl",
                                       product="vscode")
            chat = intl_vscode.headers("chat")
            self.assertNotIn("X-Device-Token", chat)
            self.assertEqual(chat.get("X-Device-Token-Error"), "sdk_not_initialized")

    def test_save_persists_device_token_and_updates_accounts_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            acc = wb_accounts.Account({
                "uid": "uid-save",
                "accessToken": "t",
                "realm": "cn",
                "deviceToken": TOK_ACCOUNT,
            })
            self.assertEqual(acc.device_token, TOK_ACCOUNT)
            self.assertEqual(acc.accounts_dir, "")
            path = acc.save(directory)
            self.assertEqual(acc.accounts_dir, os.path.dirname(path))
            with open(path, encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertEqual(saved.get("deviceToken"), TOK_ACCOUNT)

            reloaded = wb_accounts.Account(saved, path)
            self.assertEqual(reloaded.device_token, TOK_ACCOUNT)
            self.assertEqual(reloaded._device_token(), TOK_ACCOUNT)

            # snake_case input is accepted too.
            snake = wb_accounts.Account({"uid": "uid-snake", "accessToken": "t",
                                         "realm": "cn",
                                         "device_token": TOK_PUSHED})
            self.assertEqual(snake.device_token, TOK_PUSHED)

            # Empty device token removes both keys from disk.
            acc.device_token = ""
            acc.save(directory)
            with open(path, encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertNotIn("deviceToken", saved)
            self.assertNotIn("device_token", saved)
            self.assertNotIn("deviceToken", acc.to_dict())

    def test_export_and_import_device_token(self):
        with tempfile.TemporaryDirectory() as directory:
            acc = make_account(directory, uid="uid-export", realm="cn",
                               device_token=TOK_ACCOUNT)
            exported = wb_accounts.account_to_export(acc)
            self.assertEqual(exported["deviceToken"], TOK_ACCOUNT)
            full_doc = wb_accounts.build_export_document([acc], include_secrets=True)
            self.assertEqual(full_doc["accounts"][0]["deviceToken"], TOK_ACCOUNT)
            redacted = wb_accounts.build_export_document([acc], include_secrets=False)
            self.assertNotIn("deviceToken", redacted["accounts"][0])
            self.assertNotIn("accessToken", redacted["accounts"][0])

            token = make_jwt("uid-import")
            row = wb_accounts.normalise_import_row({
                "uid": "uid-import", "accessToken": token,
                "deviceToken": "  " + TOK_PUSHED + "  ",
            })
            self.assertEqual(row["deviceToken"], TOK_PUSHED)
            row = wb_accounts.normalise_import_row({
                "uid": "uid-import2", "accessToken": token,
                "device_token": TOK_OTHER,
            })
            self.assertEqual(row["deviceToken"], TOK_OTHER)

    def test_hot_path_cache_hit_skips_token_revalidation(self):
        with tempfile.TemporaryDirectory() as directory:
            accounts = {
                "uid-%04d" % i: {
                    "token": "v3:" + ("%04d" % i) * 16,
                    "updated_at": 1000.0,
                    "expires_at": 0,
                }
                for i in range(2048)
            }
            state = {
                "global": {"token": TOK_GLOBAL_PUSH, "updated_at": 1000.0,
                           "expires_at": 0},
                "accounts": accounts,
            }
            state_path = os.path.join(directory, wb_accounts._DEVICE_TOKEN_PUSH_FILE)
            with open(state_path, "w", encoding="utf-8") as fh:
                json.dump(state, fh)

            # Disk load validates once and populates the cache.
            with mock.patch.object(wb_accounts.time, "time", return_value=1000.0):
                loaded = wb_accounts._load_pushed_device_tokens(
                    directory, use_cache=False)
            self.assertEqual(len(loaded["accounts"]), 2048)

            # Cache hits must not call valid_device_token at all.
            with mock.patch.object(wb_accounts, "valid_device_token",
                                   wraps=wb_accounts.valid_device_token) as valid_mock:
                with mock.patch.object(wb_accounts.time, "time", return_value=1001.0):
                    for _ in range(5):
                        got = wb_accounts._load_pushed_device_tokens(directory)
                        self.assertEqual(got["global"]["token"], TOK_GLOBAL_PUSH)
                        self.assertEqual(len(got["accounts"]), 2048)
                        self.assertEqual(
                            wb_accounts.resolve_device_token(
                                directory, uid="uid-0007"),
                            accounts["uid-0007"]["token"])
                self.assertEqual(valid_mock.call_count, 0)

            # The returned state is a fresh copy, not the cached object.
            with mock.patch.object(wb_accounts.time, "time", return_value=1001.0):
                first = wb_accounts._load_pushed_device_tokens(directory)
                first["global"]["token"] = "tampered"
                first["global"] = None
                first["accounts"].clear()
                second = wb_accounts._load_pushed_device_tokens(directory)
                self.assertEqual(second["global"]["token"], TOK_GLOBAL_PUSH)
                self.assertEqual(len(second["accounts"]), 2048)

    def test_cache_hit_filters_expired_without_touching_disk(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, wb_accounts._DEVICE_TOKEN_PUSH_FILE)
            with open(state_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "global": {"token": TOK_GLOBAL_PUSH, "updated_at": 1000.0,
                               "expires_at": 1003.0},
                    "accounts": {},
                }, fh)
            with mock.patch.object(wb_accounts.time, "time", return_value=1000.0):
                self.assertEqual(wb_accounts.resolve_device_token(directory),
                                 TOK_GLOBAL_PUSH)
            # 4s later: still a cache hit, expiry filtered in memory only.
            with mock.patch.object(wb_accounts.time, "time", return_value=1004.0):
                self.assertEqual(wb_accounts.resolve_device_token(directory), "")
            with open(state_path, encoding="utf-8") as fh:
                on_disk = json.load(fh)
            self.assertEqual(on_disk["global"]["token"], TOK_GLOBAL_PUSH)
            # Past the 5s window: disk reload prunes and deletes the file.
            with mock.patch.object(wb_accounts.time, "time", return_value=1006.0):
                self.assertEqual(wb_accounts.resolve_device_token(directory), "")
            self.assertFalse(os.path.exists(state_path))

    def test_account_and_literal_validation_is_cached(self):
        with tempfile.TemporaryDirectory() as directory:
            wb_settings.set_upstream_config(directory, {"device_token": TOK_LITERAL})
            with mock.patch.object(wb_accounts, "valid_device_token",
                                   wraps=wb_accounts.valid_device_token) as valid_mock:
                self.assertEqual(
                    wb_accounts.resolve_device_token(directory, uid="uid-a",
                                                     account_token=TOK_ACCOUNT),
                    TOK_ACCOUNT)
                self.assertEqual(valid_mock.call_count, 1)
                for _ in range(3):
                    self.assertEqual(
                        wb_accounts.resolve_device_token(
                            directory, uid="uid-a", account_token=TOK_ACCOUNT),
                        TOK_ACCOUNT)
                self.assertEqual(valid_mock.call_count, 1)

                self.assertEqual(
                    wb_accounts.resolve_device_token(directory, uid="uid-a",
                                                     account_token=""),
                    TOK_LITERAL)
                self.assertEqual(valid_mock.call_count, 2)
                for _ in range(3):
                    self.assertEqual(
                        wb_accounts.resolve_device_token(
                            directory, uid="uid-a", account_token=""),
                        TOK_LITERAL)
                self.assertEqual(valid_mock.call_count, 2)

                # A changed credential value is a cache miss, validated once.
                self.assertEqual(
                    wb_accounts.resolve_device_token(directory, uid="uid-a",
                                                     account_token=TOK_OTHER),
                    TOK_OTHER)
                self.assertEqual(valid_mock.call_count, 3)

            # The memo stays bounded.
            for i in range(wb_accounts._DEVICE_TOKEN_VALID_CACHE_MAX + 10):
                wb_accounts._cached_valid_device_token("v3:%d" % i)
            self.assertLessEqual(
                len(wb_accounts._DEVICE_TOKEN_VALID_CACHE),
                wb_accounts._DEVICE_TOKEN_VALID_CACHE_MAX)

    def test_directory_mode_invalid_uid_never_falls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            token_dir = os.path.join(directory, "devtokens")
            os.makedirs(token_dir)
            with open(os.path.join(token_dir, "default.txt"), "w",
                      encoding="utf-8") as fh:
                fh.write(TOK_DEFAULT)
            with open(os.path.join(token_dir, "uid-ok.txt"), "w",
                      encoding="utf-8") as fh:
                fh.write(TOK_DIR_A)
            wb_settings.set_upstream_config(directory, {
                "device_token": TOK_LITERAL,
                "device_token_file": token_dir,
            })
            wb_accounts.set_pushed_device_token(directory, TOK_GLOBAL_PUSH)

            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid="uid-ok",
                                                 account_token=TOK_ACCOUNT),
                TOK_DIR_A)
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid="",
                                                 account_token=TOK_ACCOUNT),
                TOK_DEFAULT)
            self.assertEqual(
                wb_accounts._read_device_token_source(token_dir, ""),
                (TOK_DEFAULT, True))

            # Raw uid non-empty but unsanitizable: directory mode yields no
            # token and never falls back to default.txt / push / account / literal.
            for bad_uid in ("a.b", "a b", " uid.ok ", "..", "bad/uid"):
                with self.subTest(uid=bad_uid):
                    self.assertEqual(
                        wb_accounts.resolve_device_token(
                            directory, uid=bad_uid, account_token=TOK_ACCOUNT),
                        "")
                    self.assertEqual(
                        wb_accounts._read_device_token_source(token_dir, bad_uid),
                        ("", True))
                    bad_account = make_account(directory, uid=bad_uid)
                    status = wb_accounts.account_device_token_status(
                        directory, bad_account)
                    self.assertEqual(status["effective_source"], "directory")
                    self.assertFalse(status["ready"])
                    self.assertEqual(status["length"], 0)
                    self.assertEqual(status["token_prefix"], "")
                    self.assertIn("uid 非法", status["hint"])
                    self.assertIn("严格不回退", status["hint"])

            # Whitespace-only raw uid is also illegal (not "empty uid").
            self.assertEqual(
                wb_accounts.resolve_device_token(
                    directory, uid="   ", account_token=TOK_ACCOUNT), "")

    def test_concurrent_push_and_clear_do_not_lose_updates(self):
        with tempfile.TemporaryDirectory() as directory:
            wb_accounts.set_pushed_device_token(
                directory, TOK_GLOBAL_PUSH, uid="uid-keep")
            wb_accounts.set_pushed_device_token(
                directory, TOK_OTHER, uid="uid-drop")
            errors = []
            barrier = threading.Barrier(6)

            def push(index):
                try:
                    barrier.wait(timeout=10)
                    wb_accounts.set_pushed_device_token(
                        directory, TOK_PUSHED, uid="uid-new-%d" % index)
                except Exception as exc:  # pragma: no cover - failure path
                    errors.append(exc)

            def clear():
                try:
                    barrier.wait(timeout=10)
                    wb_accounts.clear_pushed_device_token(
                        directory, uid="uid-drop")
                except Exception as exc:  # pragma: no cover - failure path
                    errors.append(exc)

            threads = [threading.Thread(target=push, args=(i,))
                       for i in range(5)]
            threads.append(threading.Thread(target=clear))
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)
            self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertEqual(errors, [])

            state = wb_accounts._load_pushed_device_tokens(
                directory, use_cache=False)
            self.assertNotIn("uid-drop", state["accounts"])
            self.assertEqual(
                state["accounts"].get("uid-keep", {}).get("token"),
                TOK_GLOBAL_PUSH)
            for i in range(5):
                self.assertEqual(
                    state["accounts"].get("uid-new-%d" % i, {}).get("token"),
                    TOK_PUSHED)

    def test_non_finite_ttl_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            for bad_ttl in (float("inf"), float("-inf"), float("nan")):
                with self.subTest(ttl=bad_ttl):
                    with self.assertRaises(ValueError) as ctx:
                        wb_accounts.set_pushed_device_token(
                            directory, TOK_GLOBAL_PUSH, ttl_seconds=bad_ttl)
                    self.assertIn("ttl_seconds out of range",
                                  str(ctx.exception))
            self.assertFalse(os.path.exists(
                os.path.join(directory, wb_accounts._DEVICE_TOKEN_PUSH_FILE)))

    def test_expired_pushed_tokens_are_removed_from_disk_on_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(
                directory, wb_accounts._DEVICE_TOKEN_PUSH_FILE)
            with open(state_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "global": {"token": TOK_GLOBAL_PUSH, "updated_at": 100.0,
                               "expires_at": 200.0},
                    "accounts": {
                        "uid-expired": {"token": TOK_PUSHED,
                                        "updated_at": 100.0,
                                        "expires_at": 200.0},
                        "uid-live": {"token": TOK_DIR_A, "updated_at": 100.0,
                                     "expires_at": 0},
                    },
                }, fh)
            with mock.patch.object(wb_accounts.time, "time", return_value=300.0):
                loaded = wb_accounts._load_pushed_device_tokens(
                    directory, use_cache=False)
            self.assertIsNone(loaded["global"])
            self.assertEqual(set(loaded["accounts"]), {"uid-live"})
            with open(state_path, encoding="utf-8") as fh:
                raw_text = fh.read()
            self.assertNotIn(TOK_GLOBAL_PUSH, raw_text)
            self.assertNotIn(TOK_PUSHED, raw_text)
            on_disk = json.loads(raw_text)
            self.assertIsNone(on_disk["global"])
            self.assertEqual(set(on_disk["accounts"]), {"uid-live"})
            self.assertEqual(on_disk["accounts"]["uid-live"]["token"], TOK_DIR_A)

            # An all-expired state file is deleted on the next disk reload.
            with open(state_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "global": {"token": TOK_GLOBAL_PUSH, "updated_at": 100.0,
                               "expires_at": 200.0},
                    "accounts": {},
                }, fh)
            wb_accounts.clear_device_token_cache()
            with mock.patch.object(wb_accounts.time, "time", return_value=300.0):
                loaded = wb_accounts._load_pushed_device_tokens(
                    directory, use_cache=False)
            self.assertEqual(loaded, {"global": None, "accounts": {}})
            self.assertFalse(os.path.exists(state_path))

    def test_clear_pushed_device_token_rejects_invalid_uid(self):
        with tempfile.TemporaryDirectory() as directory:
            wb_accounts.set_pushed_device_token(directory, TOK_GLOBAL_PUSH)
            wb_accounts.set_pushed_device_token(
                directory, TOK_PUSHED, uid="uid-1")
            for bad_uid in ("a.b", "a b", "bad/uid", " uid.1 "):
                with self.subTest(uid=bad_uid):
                    with self.assertRaises(ValueError) as ctx:
                        wb_accounts.clear_pushed_device_token(
                            directory, uid=bad_uid)
                    self.assertEqual(str(ctx.exception),
                                     "invalid account uid")
            # Rejected calls left the state untouched.
            self.assertEqual(wb_accounts.resolve_device_token(directory),
                             TOK_GLOBAL_PUSH)
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid="uid-1"),
                TOK_PUSHED)
            # clear_all wins over an invalid uid and ignores it.
            status = wb_accounts.clear_pushed_device_token(
                directory, uid="a.b", clear_all=True)
            self.assertEqual(status["pushed_accounts"], 0)
            self.assertEqual(wb_accounts.resolve_device_token(directory), "")
            self.assertEqual(
                wb_accounts.resolve_device_token(directory, uid="uid-1"), "")


if __name__ == "__main__":
    unittest.main()
