"""429/14018 & 402 balance protection and free-model exemption.

Covers:
  - is_balance_exhausted_error / is_balance_exhausted_text shape detection;
  - balance_guard_until parks until the next local 04:00 (min 61s from now);
  - note_balance_cooled persists balanceUntil, survives reload, expires cleanly;
  - free models are exempt (only that model cools) and is_free_model is fail-closed;
  - injected free-model checker from the gateway's live catalogue.
"""
import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-balance-guard-")

import wb_accounts  # noqa: E402
import wb_catalog  # noqa: E402


def temp_dir(name):
    directory = os.path.join(_TMP.name, name)
    os.makedirs(directory, exist_ok=True)
    return directory


def load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def local_stamp(year, month, day, hour, minute=0, second=0):
    return time.mktime((year, month, day, hour, minute, second, 0, 0, -1))


class BalanceErrorClassTests(unittest.TestCase):
    def test_429_with_14018_is_balance_exhausted(self):
        self.assertTrue(wb_accounts.is_balance_exhausted_error(429, 14018))
        self.assertTrue(wb_accounts.is_balance_exhausted_error(
            429, None, '{"code":14018,"msg":"credits exhausted"}'))

    def test_402_is_balance_exhausted(self):
        self.assertTrue(wb_accounts.is_balance_exhausted_error(402, None))
        self.assertTrue(wb_accounts.is_balance_exhausted_error(
            400, 402, "insufficient credits"))
        self.assertTrue(wb_accounts.is_balance_exhausted_error(
            400, 402, "积分不足"))

    def test_plain_429_401_and_substring_are_not_balance_exhausted(self):
        self.assertFalse(wb_accounts.is_balance_exhausted_error(429, 6004))
        self.assertFalse(wb_accounts.is_balance_exhausted_error(401, 14018))
        self.assertFalse(wb_accounts.is_balance_exhausted_error(
            429, None, '{"requestId":"abc14018"}'))
        self.assertFalse(wb_accounts.is_balance_exhausted_error(500, None))

    def test_text_variants(self):
        self.assertTrue(wb_accounts.is_balance_exhausted_text(
            "HTTP 429: {\"code\":14018}"))
        self.assertTrue(wb_accounts.is_balance_exhausted_text(
            "HTTP 402 (balance exhausted)"))
        self.assertFalse(wb_accounts.is_balance_exhausted_text("HTTP 429 limit"))
        self.assertFalse(wb_accounts.is_balance_exhausted_text(
            "HTTP 500: {\"requestId\":\"code 14018 in text\"}"))


class BalanceGuardTimeTests(unittest.TestCase):
    def fields(self, stamp):
        lt = time.localtime(stamp)
        return (lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, lt.tm_min, lt.tm_sec)

    def test_before_four_parks_until_same_day_four(self):
        now = local_stamp(2026, 12, 24, 3, 0, 0)
        until = wb_accounts.balance_guard_until(now)
        self.assertEqual(self.fields(until), (2026, 12, 24, 4, 0, 0))

    def test_at_or_after_four_parks_until_next_day_four(self):
        for hour in (4, 12, 23):
            now = local_stamp(2026, 12, 24, hour, 30, 0)
            until = wb_accounts.balance_guard_until(now)
            self.assertEqual(self.fields(until), (2026, 12, 25, 4, 0, 0), hour)

    def test_edge_near_midnight_keeps_minimum_window(self):
        now = local_stamp(2026, 12, 24, 3, 59, 59)
        until = wb_accounts.balance_guard_until(now)
        self.assertGreaterEqual(until - now, 61.0)
        self.assertEqual(self.fields(until)[3], 4)


class BalanceProtectionTests(unittest.TestCase):
    def make_account(self, directory, uid="u-balance", **extra):
        data = {"uid": uid, "realm": "intl", "accessToken": "dummy"}
        data.update(extra)
        acc = wb_accounts.Account(data)
        acc.path = os.path.join(directory, uid + ".json")
        return acc

    def test_note_balance_cooled_parks_persists_and_expires(self):
        directory = temp_dir("park")
        acc = self.make_account(directory)
        now = local_stamp(2026, 12, 24, 12, 0, 0)

        until = acc.note_balance_cooled("HTTP 402 (insufficient credits)",
                                        detail="credits exhausted",
                                        model="deepseek-v4.1-pro", now=now)
        expected = wb_accounts.balance_guard_until(now)
        self.assertEqual(until, expected)
        self.assertEqual(acc.balance_until, expected)
        self.assertTrue(acc.balance_blocked(model="deepseek-v4.1-pro", now=now))
        # ready()/unavailable_reason() 没有 now 参数，用真实时钟；固定时钟避免
        # 测试在 2026-12-25 04:00 之后因停泊期自然到期而变成时间炸弹。
        with mock.patch.object(wb_accounts.time, "time", return_value=now):
            self.assertFalse(acc.ready(model="deepseek-v4.1-pro"))
            self.assertIn("余额保护", acc.unavailable_reason(model="deepseek-v4.1-pro"))

        on_disk = load_json(os.path.join(directory, "u-balance.json"))
        self.assertEqual(on_disk.get("balanceUntil"), expected)
        reloaded = wb_accounts.Account(on_disk)
        self.assertEqual(reloaded.balance_until, expected)
        self.assertTrue(reloaded.balance_blocked(model="deepseek-v4.1-pro", now=now))

        # 到期自动清除并落盘
        self.assertEqual(acc.clear_expired_balance(now=expected + 1), 0.0)
        self.assertEqual(acc.balance_until, 0.0)
        self.assertTrue(acc.balance_blocked(model="deepseek-v4.1-pro",
                                            now=expected + 1) is False)
        on_disk = load_json(os.path.join(directory, "u-balance.json"))
        self.assertEqual(on_disk.get("balanceUntil"), 0.0)

    def test_free_model_is_exempt_and_keeps_paid_models_parked(self):
        directory = temp_dir("free-exempt")
        acc = self.make_account(directory, free_models=["hy3"])
        now = local_stamp(2026, 12, 24, 12, 0, 0)

        # 免费模型触发 402：只冷却该模型，不停泊整个账号
        until = acc.note_balance_cooled("HTTP 402", model="hy3", now=now)
        self.assertEqual(acc.balance_until, 0.0)
        self.assertGreaterEqual(acc.model_cooldowns.get("hy3", 0.0), until)
        self.assertFalse(acc.balance_blocked(model="deepseek-v4.1-pro", now=now))

        # 付费模型触发：整个账号停泊，但已确认的免费模型仍放行
        acc.note_balance_cooled("HTTP 429: 14018", model="deepseek-v4.1-pro", now=now)
        self.assertGreater(acc.balance_until, now)
        self.assertTrue(acc.balance_blocked(model="deepseek-v4.1-pro", now=now))
        self.assertFalse(acc.balance_blocked(model="hy3", now=now))
        self.assertFalse(acc.balance_blocked(model="hy3-free", now=now))

    def test_free_model_detection_is_fail_closed_and_extensible(self):
        self.assertTrue(wb_accounts.is_free_model("hy3"))
        self.assertTrue(wb_accounts.is_free_model("some-model-free"))
        self.assertFalse(wb_accounts.is_free_model("deepseek-v4.1-pro"))
        self.assertFalse(wb_accounts.is_free_model(""))
        self.assertFalse(wb_accounts.is_free_model("mystery-model"))
        self.assertTrue(wb_accounts.is_free_model("m", {"m": "x0.00"}))
        self.assertFalse(wb_accounts.is_free_model("m", {"m": "x0.11"}))
        self.assertFalse(wb_accounts.is_free_model("m", {"other": "x0.00"}))

        try:
            wb_accounts.set_free_model_checker(lambda name: name == "custom-free")
            self.assertTrue(wb_accounts.is_free_model("custom-free"))
            self.assertFalse(wb_accounts.is_free_model("deepseek-v4.1-pro"))
            self.assertFalse(wb_accounts.is_free_model("hy3"))
            # 钩子返回 None（目录未收录）时继续走静态/显式名单兜底；返回 False 才是一票否决
            wb_accounts.set_free_model_checker(lambda name: None)
            self.assertTrue(wb_accounts.is_free_model("some-model-free"))
            self.assertTrue(wb_accounts.is_free_model("hy3"))
            wb_accounts.set_free_model_checker(lambda name: False)
            self.assertFalse(wb_accounts.is_free_model("hy3"))
        finally:
            wb_accounts.set_free_model_checker(None)
        self.assertTrue(wb_accounts.is_free_model("hy3"))

    def test_note_success_does_not_lift_balance_park(self):
        directory = temp_dir("park-success")
        acc = self.make_account(directory)
        now = local_stamp(2026, 12, 24, 12, 0, 0)
        acc.note_balance_cooled("HTTP 402", model="deepseek-v4.1-pro", now=now)
        until = acc.balance_until
        self.assertGreater(until, now)
        # 免费模型请求成功不应解除付费模型的余额停泊
        acc.note_success(model="hy3")
        self.assertEqual(acc.balance_until, until)
        self.assertTrue(acc.balance_blocked(model="deepseek-v4.1-pro", now=now))

    def test_cached_catalogue_hook_does_not_recurse_and_falls_back(self):
        import wb_proxy
        old_cache = wb_proxy._models_cache
        try:
            wb_proxy._models_cache = {}
            wb_accounts.set_free_model_checker(wb_proxy.cached_free_model_lookup)
            # 缓存为空：钩子返回 None，静态名单与 -free 后缀兜底仍然生效
            self.assertTrue(wb_accounts.is_free_model("hy3"))
            self.assertTrue(wb_accounts.is_free_model("some-model-free"))
            wb_proxy._models_cache = {
                "intl": {"at": 1, "data": [
                    ("mfree", {"credits": "x0.00"}),
                    ("mpaid", {"credits": "x0.11"}),
                ]}}
            self.assertTrue(wb_accounts.is_free_model("mfree"))
            self.assertFalse(wb_accounts.is_free_model("mpaid"))
            # 目录未收录的记录继续走静态兜底
            self.assertTrue(wb_accounts.is_free_model("hy3"))
        finally:
            wb_accounts.set_free_model_checker(None)
            wb_proxy._models_cache = old_cache

    def test_persisted_balance_until_is_kept_on_save(self):
        directory = temp_dir("persist")
        acc = self.make_account(directory)
        future = time.time() + 86400
        acc.balance_until = future
        acc.note_error("unrelated")  # to_dict/save must not strip balanceUntil
        acc.save(directory)
        on_disk = load_json(os.path.join(directory, "u-balance.json"))
        self.assertEqual(on_disk.get("balanceUntil"), future)

    def test_free_models_from_static_catalog_are_not_treated_as_paid(self):
        self.assertIn("hy3", [item.get("id") for item in
                              getattr(wb_catalog, "STATIC_CN_MODELS", ()) or ()])
        self.assertTrue(wb_accounts.is_free_model("hy3"))
        self.assertTrue(wb_accounts.is_free_model("deepseek-v4.1-flash"))
        self.assertFalse(wb_accounts.is_free_model("deepseek-v4.1-pro"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
