"""Tests for wb_device_token_feeder.py.

Everything is mocked or built in a temporary directory: no real WorkBuddy
installation, turing-sdk, Node child process, network, or real token is used.

Run with: python tests/_test_device_token_feeder.py
"""
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_accounts
import wb_device_token_feeder as feeder_mod
import wb_settings

DEFAULT_CFG = {
    "enabled": False,
    "interval_seconds": 240,
    "ttl_seconds": 900,
    "sdk_dir": "",
    "client": "workbuddy",
}
TOKEN = "v3:" + "Z" * 40
SECRET = "v3:SECRETTOKENPAYLOAD1234567890"
BARE_TOKEN = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789ABCD"


class FeederTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wb-devtok-feeder-")
        self.directory = self.tmp.name
        self.cfg = dict(DEFAULT_CFG)
        self.push_calls = []
        self.detect_calls = []
        self.logs = []

        cfg_patch = mock.patch.object(
            wb_settings, "device_token_feeder_config",
            side_effect=lambda _d: dict(self.cfg), create=True,
        )
        clean_patch = mock.patch.object(
            wb_accounts, "clean_device_token",
            side_effect=lambda raw: str(raw or "").strip(), create=True,
        )
        push_patch = mock.patch.object(
            wb_accounts, "set_pushed_device_token",
            side_effect=self._record_push, create=True,
        )
        max_ttl_patch = mock.patch.object(
            wb_accounts, "_DEVICE_TOKEN_MAX_TTL_SECONDS", 86400, create=True,
        )
        for patcher in (cfg_patch, clean_patch, push_patch, max_ttl_patch):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def _record_push(self, accounts_dir, token, uid="", ttl_seconds=0):
        self.push_calls.append({
            "accounts_dir": accounts_dir,
            "token": token,
            "uid": uid,
            "ttl_seconds": ttl_seconds,
        })
        return {"ok": True}

    def fake_detect_info(self, **overrides):
        info = {
            "supported": True,
            "found": True,
            "sdk_dir": "C:/fake/turing-sdk",
            "runtime_path": "C:/fake/WorkBuddy-app.exe",
            "runtime_kind": "electron",
            "use_electron_node": True,
            "variant": "domestic",
            "app_version": "5.13.2",
            "script_path": "C:/fake/generate.cjs",
            "reason": "",
        }
        info.update(overrides)
        return info

    def make_detect(self, info=None, exc=None):
        def detect(**kwargs):
            self.detect_calls.append(dict(kwargs))
            if exc is not None:
                raise exc
            return dict(info if info is not None else self.fake_detect_info())
        return detect

    def make_ok_runner(self, token=TOKEN, seen=None):
        def run(cmd, env, timeout):
            if seen is not None:
                seen["cmd"] = list(cmd)
                seen["env"] = dict(env)
                seen["timeout"] = timeout
            out_idx = cmd.index("--out") + 1
            with open(cmd[out_idx], "w", encoding="utf-8") as fh:
                fh.write(token + "\n")
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        return run

    def make_feeder(self, runner=None, detect_fn=None):
        return feeder_mod.LocalDeviceTokenFeeder(
            self.directory,
            log=self.logs.append,
            runner=runner or self.make_ok_runner(),
            detect_fn=detect_fn or self.make_detect(),
        )


class ScriptPathTests(FeederTestBase):
    def test_script_path_finds_repo_generator(self):
        expected = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "scripts", "device-token", "generate.cjs",
        )
        self.assertEqual(feeder_mod.script_path(), expected)
        self.assertTrue(os.path.isfile(feeder_mod.script_path()))

    def test_script_path_missing_returns_empty(self):
        with mock.patch.object(feeder_mod, "ROOT", self.directory):
            self.assertEqual(feeder_mod.script_path(), "")


class DetectLocalSdkTests(FeederTestBase):
    def _make_version(self, root, ver, variant="", app_exe=True, exe_name="WorkBuddy-app.exe"):
        ver_dir = os.path.join(root, "versions", ver)
        sdk_dir = os.path.join(
            ver_dir, "resources", "app.asar.unpacked", "native", "turing-sdk",
        )
        rel_dir = os.path.join(sdk_dir, "build", "Release")
        os.makedirs(rel_dir, exist_ok=True)
        with open(os.path.join(sdk_dir, "index.cjs"), "w", encoding="utf-8") as fh:
            fh.write("module.exports = {};\n")
        if variant:
            with open(os.path.join(rel_dir, "turing-sdk-variant.json"), "w", encoding="utf-8") as fh:
                json.dump({"variant": variant}, fh)
        if app_exe:
            with open(os.path.join(ver_dir, exe_name), "wb") as fh:
                fh.write(b"electron")
        return ver_dir, sdk_dir

    def _fake_script(self):
        path = os.path.join(self.directory, "generate.cjs")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("// stub\n")
        return path

    def test_non_windows_is_unsupported(self):
        res = feeder_mod.detect_local_sdk(platform_name="linux")
        self.assertFalse(res["supported"])
        self.assertFalse(res["found"])
        self.assertIn("Linux", res["reason"])

    def test_detect_prefers_domestic_and_electron_runtime(self):
        root = os.path.join(self.directory, "LocalAppData", "Programs", "WorkBuddy")
        os.makedirs(root, exist_ok=True)
        # Outer Squirrel launcher must never be selected.
        with open(os.path.join(root, "WorkBuddy.exe"), "wb") as fh:
            fh.write(b"stub")
        self._make_version(root, "5.13.1", "domestic")
        v5132_dir, v5132_sdk = self._make_version(root, "5.13.2", "domestic")
        self._make_version(root, "5.13.4", "overseas")
        env = {"LOCALAPPDATA": os.path.join(self.directory, "LocalAppData")}
        res = feeder_mod.detect_local_sdk(
            env=env, platform_name="win32", which_fn=lambda _n: "",
            script_override=self._fake_script(),
        )
        self.assertTrue(res["found"], res["reason"])
        self.assertEqual(res["app_version"], "5.13.2")
        self.assertEqual(res["variant"], "domestic")
        self.assertEqual(res["sdk_dir"], v5132_sdk)
        self.assertEqual(res["runtime_path"], os.path.join(v5132_dir, "WorkBuddy-app.exe"))
        self.assertEqual(res["runtime_kind"], "electron")
        self.assertTrue(res["use_electron_node"])
        self.assertEqual(res["reason"], "")

    def test_only_overseas_refused_for_workbuddy_but_allowed_for_cli(self):
        root = os.path.join(self.directory, "LocalAppData", "Programs", "WorkBuddy")
        os.makedirs(root, exist_ok=True)
        _ver_dir, sdk_dir = self._make_version(root, "5.13.4", "overseas")
        env = {"LOCALAPPDATA": os.path.join(self.directory, "LocalAppData")}
        script = self._fake_script()
        res = feeder_mod.detect_local_sdk(
            client="workbuddy", env=env, platform_name="win32",
            which_fn=lambda _n: "", script_override=script,
        )
        self.assertFalse(res["found"])
        self.assertEqual(res["variant"], "overseas")
        self.assertEqual(res["sdk_dir"], sdk_dir)
        self.assertIn("overseas", res["reason"])
        self.assertIn("国内版", res["reason"])
        # CLI/VSCode clients are not restricted to domestic SDKs.
        res_cli = feeder_mod.detect_local_sdk(
            client="cli", env=env, platform_name="win32",
            which_fn=lambda _n: "", script_override=script,
        )
        self.assertTrue(res_cli["found"], res_cli["reason"])
        self.assertEqual(res_cli["variant"], "overseas")
        self.assertEqual(res_cli["app_version"], "5.13.4")

    def test_app_dir_layout_program_files_and_node_fallback(self):
        root = os.path.join(self.directory, "ProgramFilesX86", "WorkBuddy")
        ver_dir = os.path.join(root, "app-5.14.0")
        sdk_dir = os.path.join(
            ver_dir, "resources", "app.asar.unpacked", "native", "turing-sdk",
        )
        os.makedirs(sdk_dir, exist_ok=True)
        with open(os.path.join(sdk_dir, "index.cjs"), "w", encoding="utf-8") as fh:
            fh.write("module.exports = {};\n")
        env = {"ProgramFiles(x86)": os.path.join(self.directory, "ProgramFilesX86")}
        res = feeder_mod.detect_local_sdk(
            env=env, platform_name="win32",
            which_fn=lambda name: "C:/tools/node.exe" if name == "node" else "",
            script_override=self._fake_script(),
        )
        self.assertTrue(res["found"], res["reason"])
        self.assertEqual(res["app_version"], "5.14.0")
        self.assertEqual(res["sdk_dir"], sdk_dir)
        self.assertEqual(res["runtime_path"], "C:/tools/node.exe")
        self.assertEqual(res["runtime_kind"], "node")
        self.assertFalse(res["use_electron_node"])

    def test_override_reports_missing_sdk_script_and_runtime(self):
        missing = os.path.join(self.directory, "nope")
        res = feeder_mod.detect_local_sdk(
            sdk_override=missing, script_override=self._fake_script(),
            which_fn=lambda _n: "C:/tools/node.exe",
        )
        self.assertFalse(res["found"])
        self.assertIn("指定的 SDK 目录不存在", res["reason"])

        sdk_dir = os.path.join(self.directory, "sdk")
        os.makedirs(sdk_dir, exist_ok=True)
        with open(os.path.join(sdk_dir, "index.cjs"), "w", encoding="utf-8") as fh:
            fh.write("module.exports = {};\n")
        res_script = feeder_mod.detect_local_sdk(
            sdk_override=sdk_dir, script_override="",
            which_fn=lambda _n: "C:/tools/node.exe",
        )
        self.assertFalse(res_script["found"])
        self.assertIn("generate.cjs", res_script["reason"])
        self.assertEqual(res_script["sdk_dir"], sdk_dir)

        res_rt = feeder_mod.detect_local_sdk(
            sdk_override=sdk_dir, script_override=self._fake_script(),
            which_fn=lambda _n: "",
        )
        self.assertFalse(res_rt["found"])
        self.assertIn("运行时", res_rt["reason"])

        res_ok = feeder_mod.detect_local_sdk(
            sdk_override=sdk_dir, script_override=self._fake_script(),
            which_fn=lambda _n: "C:/tools/node.exe",
        )
        self.assertTrue(res_ok["found"], res_ok["reason"])
        self.assertEqual(res_ok["runtime_kind"], "node")
        self.assertFalse(res_ok["use_electron_node"])


class RefreshOnceTests(FeederTestBase):
    def test_success_pushes_global_slot_with_ttl_and_no_leak(self):
        self.cfg.update({
            "enabled": True, "interval_seconds": 240, "ttl_seconds": 900,
            "sdk_dir": "C:/cfg-sdk", "client": "workbuddy",
        })
        seen = {}
        detect = self.make_detect()
        feeder = self.make_feeder(
            runner=self.make_ok_runner(seen=seen), detect_fn=detect,
        )
        ok, status = feeder.refresh_once(force=False)
        self.assertTrue(ok)
        self.assertEqual(
            self.detect_calls,
            [{"sdk_override": "C:/cfg-sdk", "client": "workbuddy"}],
        )
        self.assertEqual(seen["cmd"][0], "C:/fake/WorkBuddy-app.exe")
        self.assertEqual(seen["cmd"][1], "C:/fake/generate.cjs")
        self.assertEqual(seen["cmd"][2:4], ["--client", "workbuddy"])
        self.assertIn("--sdk", seen["cmd"])
        self.assertEqual(seen["cmd"][seen["cmd"].index("--sdk") + 1], "C:/fake/turing-sdk")
        self.assertEqual(seen["cmd"][-2:], ["--timeout-ms", "15000"])
        self.assertEqual(seen["env"].get("ELECTRON_RUN_AS_NODE"), "1")
        self.assertEqual(seen["timeout"], 25)

        self.assertEqual(len(self.push_calls), 1)
        self.assertEqual(self.push_calls[0], {
            "accounts_dir": self.directory,
            "token": TOKEN,
            "uid": "",
            "ttl_seconds": 900,
        })
        self.assertEqual(status["state"], "ok")
        self.assertEqual(status["last_length"], len(TOKEN))
        self.assertEqual(status["last_prefix"], TOKEN[:6] + "...")
        self.assertEqual(status["last_error"], "")
        self.assertEqual(status["consecutive_failures"], 0)
        self.assertGreater(status["last_ok_at"], 0)
        self.assertGreater(status["next_run_at"], 0)
        self.assertNotIn(TOKEN, json.dumps(status))
        self.assertNotIn(TOKEN, "\n".join(self.logs))
        self.assertIn("TTL 900s", "\n".join(self.logs))
        leftovers = [
            name for name in os.listdir(self.directory)
            if name.startswith(".wb-autofeed-")
        ]
        self.assertEqual(leftovers, [])

    def test_ttl_is_max_of_setting_and_interval_plus_grace_capped_at_max(self):
        cases = (
            (300, 900, 960),
            (900, 240, 900),
            (900, 100000, 86400),
        )
        for ttl, interval, expected in cases:
            with self.subTest(ttl=ttl, interval=interval):
                self.push_calls.clear()
                self.cfg.update({
                    "enabled": True, "ttl_seconds": ttl,
                    "interval_seconds": interval,
                })
                feeder = self.make_feeder()
                ok, _status = feeder.refresh_once(force=False)
                self.assertTrue(ok)
                self.assertEqual(self.push_calls[-1]["ttl_seconds"], expected)
                self.assertEqual(self.push_calls[-1]["uid"], "")

    def test_node_runtime_does_not_set_electron_env(self):
        self.cfg["enabled"] = True
        seen = {}
        detect = self.make_detect(self.fake_detect_info(
            use_electron_node=False, runtime_kind="node",
            runtime_path="C:/tools/node.exe",
        ))
        feeder = self.make_feeder(runner=self.make_ok_runner(seen=seen), detect_fn=detect)
        with mock.patch.dict(os.environ, {"ELECTRON_RUN_AS_NODE": "1"}, clear=False):
            ok, status = feeder.refresh_once(force=False)
        self.assertTrue(ok)
        self.assertEqual(status["state"], "ok")
        self.assertNotIn("ELECTRON_RUN_AS_NODE", seen["env"])

    def test_disabled_skips_detect_unless_forced(self):
        self.cfg["enabled"] = False
        feeder = self.make_feeder()
        # Pre-seed detection so status() does not redetect on its own.
        feeder._detected = self.fake_detect_info()
        ok, status = feeder.refresh_once(force=False)
        self.assertFalse(ok)
        self.assertEqual(status["state"], "disabled")
        self.assertEqual(self.detect_calls, [])
        self.assertEqual(self.push_calls, [])

        # force=True still runs even when the periodic switch is off.
        ok2, status2 = feeder.refresh_once(force=True)
        self.assertTrue(ok2)
        self.assertEqual(status2["state"], "ok")
        self.assertEqual(len(self.detect_calls), 1)
        self.assertEqual(len(self.push_calls), 1)

    def test_locked_refresh_returns_false_without_running(self):
        self.cfg["enabled"] = True
        feeder = self.make_feeder()
        feeder._detected = self.fake_detect_info()
        self.assertTrue(feeder._refresh_lock.acquire(blocking=False))
        try:
            ok, status = feeder.refresh_once(force=False)
        finally:
            feeder._refresh_lock.release()
        self.assertFalse(ok)
        self.assertEqual(self.detect_calls, [])
        self.assertEqual(self.push_calls, [])
        self.assertIn("state", status)

    def test_detect_not_found_is_unavailable_and_cleans_up(self):
        self.cfg["enabled"] = True
        reason = "未检测到本机官方 WorkBuddy native/turing-sdk（可手动指定目录）"
        feeder = self.make_feeder(detect_fn=self.make_detect(
            self.fake_detect_info(found=False, reason=reason),
        ))
        ok, status = feeder.refresh_once(force=False)
        self.assertFalse(ok)
        self.assertEqual(status["state"], "unavailable")
        self.assertEqual(status["last_error"], reason)
        self.assertEqual(status["consecutive_failures"], 1)
        self.assertEqual(self.push_calls, [])
        self.assertIn(reason, "\n".join(self.logs))
        self.assertEqual(
            [n for n in os.listdir(self.directory) if n.startswith(".wb-autofeed-")], [],
        )

    def test_subprocess_failure_redacts_token_and_increments_failures(self):
        self.cfg["enabled"] = True
        bad = lambda _cmd, _env, _timeout: types.SimpleNamespace(
            returncode=1, stdout="", stderr="boom " + SECRET,
        )
        feeder = self.make_feeder(runner=bad)
        ok, status = feeder.refresh_once(force=False)
        self.assertFalse(ok)
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["consecutive_failures"], 1)
        self.assertIn("<redacted>", status["last_error"])
        self.assertNotIn("SECRETTOKENPAYLOAD", status["last_error"])
        self.assertIn("boom", status["last_error"])
        self.assertNotIn(SECRET, "\n".join(self.logs))
        self.assertEqual(
            [n for n in os.listdir(self.directory) if n.startswith(".wb-autofeed-")], [],
        )
        # A second failure keeps counting.
        ok2, status2 = feeder.refresh_once(force=False)
        self.assertFalse(ok2)
        self.assertEqual(status2["consecutive_failures"], 2)

    def test_clean_token_failure_is_redacted(self):
        self.cfg["enabled"] = True
        with mock.patch.object(
            wb_accounts, "clean_device_token",
            side_effect=ValueError("bad token " + SECRET), create=True,
        ):
            feeder = self.make_feeder()
            ok, status = feeder.refresh_once(force=False)
        self.assertFalse(ok)
        self.assertEqual(status["state"], "error")
        self.assertIn("<redacted>", status["last_error"])
        self.assertNotIn("SECRETTOKENPAYLOAD", status["last_error"])
        self.assertEqual(self.push_calls, [])

    def test_subprocess_failure_redacts_bare_and_assigned_tokens(self):
        self.cfg["enabled"] = True
        for stderr in ("boom " + BARE_TOKEN,
                       "token=" + BARE_TOKEN + " rejected",
                       "api_key=sk_live_1234567890abcdef rejected"):
            with self.subTest(stderr=stderr):
                self.logs.clear()
                bad = lambda _cmd, _env, _timeout, text=stderr: types.SimpleNamespace(
                    returncode=1, stdout="", stderr=text,
                )
                feeder = self.make_feeder(runner=bad)
                ok, status = feeder.refresh_once(force=False)
                self.assertFalse(ok)
                self.assertEqual(status["state"], "error")
                self.assertIn("<redacted>", status["last_error"])
                self.assertNotIn(BARE_TOKEN, status["last_error"])
                self.assertNotIn("sk_live_1234567890abcdef", status["last_error"])
                self.assertNotIn(BARE_TOKEN, "\n".join(self.logs))
                self.assertNotIn("sk_live_1234567890abcdef", "\n".join(self.logs))


class LoopBackoffTests(FeederTestBase):
    def _run_one_loop(self, failures, interval):
        self.cfg.update({"enabled": True, "interval_seconds": interval})
        feeder = feeder_mod.LocalDeviceTokenFeeder(self.directory, log=self.logs.append)
        feeder._consecutive_failures = failures
        feeder.refresh_once = lambda force=False: (False, {})
        waits = []
        stop_event = feeder._stop

        class FakeWake:
            def wait(self, timeout=None):
                waits.append(timeout)
                stop_event.set()
                return True

            def clear(self):
                pass

        feeder._wake = FakeWake()
        with mock.patch.object(feeder_mod.time, "time", return_value=1000.0):
            feeder._loop()
        return waits, feeder._next_run_at

    def test_failure_backoff_doubles_and_caps_at_interval(self):
        cases = (
            (1, 240, 60.0, 1060.0),
            (2, 240, 120.0, 1120.0),
            (3, 240, 240.0, 1240.0),
            (5, 240, 240.0, 1240.0),
            (3, 200, 200.0, 1200.0),
        )
        for failures, interval, expected_wait, expected_next in cases:
            with self.subTest(failures=failures, interval=interval):
                waits, next_run = self._run_one_loop(failures, interval)
                self.assertEqual(waits, [expected_wait])
                self.assertEqual(next_run, expected_next)

    def test_success_schedules_interval(self):
        self.cfg.update({"enabled": True, "interval_seconds": 180})
        feeder = feeder_mod.LocalDeviceTokenFeeder(self.directory, log=self.logs.append)
        feeder.refresh_once = lambda force=False: (True, {})
        waits = []
        stop_event = feeder._stop

        class FakeWake:
            def wait(self, timeout=None):
                waits.append(timeout)
                stop_event.set()
                return True

            def clear(self):
                pass

        feeder._wake = FakeWake()
        with mock.patch.object(feeder_mod.time, "time", return_value=1000.0):
            feeder._loop()
        self.assertEqual(waits, [180.0])
        self.assertEqual(feeder._next_run_at, 1180.0)


class StatusAndCleanupTests(FeederTestBase):
    def test_status_exposes_expected_fields(self):
        self.cfg.update({
            "enabled": True, "interval_seconds": 180, "ttl_seconds": 600,
            "sdk_dir": "C:/sdk", "client": "cli",
        })
        detect = self.make_detect()
        feeder = self.make_feeder(detect_fn=detect)
        status = feeder.status(redetect=True)
        expected_keys = {
            "enabled", "interval_seconds", "ttl_seconds", "sdk_dir", "client",
            "supported", "found", "detected_sdk_dir", "detected_runtime_kind",
            "detected_app_version", "detected_variant", "reason", "state",
            "running", "last_ok_at", "last_error", "last_length", "last_prefix",
            "consecutive_failures", "next_run_at",
        }
        self.assertEqual(set(status), expected_keys)
        self.assertEqual(status["enabled"], True)
        self.assertEqual(status["interval_seconds"], 180)
        self.assertEqual(status["ttl_seconds"], 600)
        self.assertEqual(status["sdk_dir"], "C:/sdk")
        self.assertEqual(status["client"], "cli")
        self.assertEqual(status["supported"], True)
        self.assertEqual(status["found"], True)
        self.assertEqual(status["detected_sdk_dir"], "C:/fake/turing-sdk")
        self.assertEqual(status["detected_runtime_kind"], "electron")
        self.assertEqual(status["detected_app_version"], "5.13.2")
        self.assertEqual(status["detected_variant"], "domestic")
        self.assertEqual(status["reason"], "")
        self.assertEqual(status["state"], "disabled")
        self.assertEqual(status["running"], False)
        self.assertEqual(status["last_ok_at"], 0)
        self.assertEqual(status["last_error"], "")
        self.assertEqual(status["last_length"], 0)
        self.assertEqual(status["last_prefix"], "")
        self.assertEqual(status["consecutive_failures"], 0)
        self.assertEqual(status["next_run_at"], 0)
        self.assertEqual(self.detect_calls, [{"sdk_override": "C:/sdk", "client": "cli"}])

    def test_status_redacts_detect_exception(self):
        feeder = self.make_feeder(detect_fn=self.make_detect(
            exc=RuntimeError("detect failed " + SECRET),
        ))
        status = feeder.status(redetect=True)
        self.assertFalse(status["supported"])
        self.assertFalse(status["found"])
        self.assertIn("<redacted>", status["reason"])
        self.assertNotIn("SECRETTOKENPAYLOAD", status["reason"])
        self.assertEqual(status["state"], "disabled")

    def test_detect_updates_cache_and_wake_invalidates_it(self):
        self.cfg.update({"sdk_dir": "C:/x", "client": "cli"})
        detect = self.make_detect()
        feeder = self.make_feeder(detect_fn=detect)
        status = feeder.detect()
        self.assertTrue(status["found"])
        self.assertEqual(len(self.detect_calls), 1)
        # status() without redetect reuses the cached detection.
        feeder.status()
        self.assertEqual(len(self.detect_calls), 1)
        feeder._next_run_at = 123.0
        feeder.wake()
        self.assertIsNone(feeder._detected)
        self.assertEqual(feeder._next_run_at, 0.0)

    def test_sanitize_error_redacts_collapses_and_truncates(self):
        cleaned = feeder_mod._sanitize_error("  boom\n " + SECRET + " tail  ")
        self.assertIn("<redacted>", cleaned)
        self.assertNotIn("SECRETTOKENPAYLOAD", cleaned)
        self.assertNotIn("\n", cleaned)
        self.assertIn("boom", cleaned)
        long_err = feeder_mod._sanitize_error("x" * 400)
        self.assertEqual(len(long_err), 200)

    def test_sanitize_error_redacts_non_v3_token_and_assignments(self):
        cleaned = feeder_mod._sanitize_error("boom " + BARE_TOKEN)
        self.assertIn("<redacted>", cleaned)
        self.assertNotIn(BARE_TOKEN, cleaned)
        self.assertIn("boom", cleaned)

        cases = (
            ("token=abc123secret", "abc123secret"),
            ("api_key=sk_live_1234567890abcdef", "sk_live_1234567890abcdef"),
            ("Authorization: Bearer abcdef1234567890", "abcdef1234567890"),
            ("Bearer abcdef1234567890", "abcdef1234567890"),
        )
        for raw, secret in cases:
            with self.subTest(raw=raw):
                cleaned = feeder_mod._sanitize_error(raw)
                self.assertIn("<redacted>", cleaned)
                self.assertNotIn(secret, cleaned)

    def test_sanitize_error_keeps_normal_messages_readable(self):
        for raw in (
            "未检测到本机官方 WorkBuddy native/turing-sdk（可手动指定目录）",
            "cannot open C:/Users/Administrator/AppData/Local/Programs/WorkBuddy/resources/app.asar.unpacked/index.cjs",
            "generate.cjs exited with code 1",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(feeder_mod._sanitize_error(raw), raw)

    def test_status_and_refresh_sanitize_detect_reason(self):
        reason = "detect failed " + BARE_TOKEN
        feeder = self.make_feeder(detect_fn=self.make_detect(
            self.fake_detect_info(found=False, reason=reason)))
        status = feeder.status(redetect=True)
        self.assertIn("<redacted>", status["reason"])
        self.assertNotIn(BARE_TOKEN, status["reason"])
        ok, status2 = feeder.refresh_once(force=True)
        self.assertFalse(ok)
        self.assertEqual(status2["state"], "unavailable")
        self.assertIn("<redacted>", status2["last_error"])
        self.assertNotIn(BARE_TOKEN, status2["last_error"])
        self.assertNotIn(BARE_TOKEN, "\n".join(self.logs))

    def test_cleanup_tmp_removes_target_and_siblings_only(self):
        tmp_path = os.path.join(self.directory, ".wb-autofeed-abc.tmp")
        sibling = os.path.join(self.directory, ".wb-autofeed-abc.tmp.999.tmp")
        other = os.path.join(self.directory, ".wb-autofeed-other.tmp")
        keep = os.path.join(self.directory, "keep.txt")
        for path in (tmp_path, sibling, other, keep):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("x")
        feeder = self.make_feeder()
        feeder._cleanup_tmp(tmp_path)
        self.assertFalse(os.path.exists(tmp_path))
        self.assertFalse(os.path.exists(sibling))
        self.assertTrue(os.path.exists(other))
        self.assertTrue(os.path.exists(keep))
        # Empty path and missing path are no-ops.
        feeder._cleanup_tmp("")
        feeder._cleanup_tmp(os.path.join(self.directory, "missing.tmp"))

    def test_start_stop_wake_is_alive_and_join(self):
        self.cfg["enabled"] = False
        feeder = self.make_feeder()
        feeder.start()
        try:
            self.assertTrue(feeder.is_alive())
            feeder.wake()
            self.assertTrue(feeder.is_alive())
        finally:
            feeder.stop()
            feeder.join(2)
        self.assertFalse(feeder.is_alive())
        # Calling start twice must not spawn a second thread.
        feeder.start()
        try:
            self.assertTrue(feeder.is_alive())
            feeder.start()
            self.assertTrue(feeder.is_alive())
        finally:
            feeder.stop()
            feeder.join(2)


if __name__ == "__main__":
    unittest.main()
