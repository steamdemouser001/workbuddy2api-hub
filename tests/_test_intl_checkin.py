"""International daily check-in (2026-12-10), switches and anti-risk helpers.

Covers:
  - intl realm has_checkin / can_checkin (excluding API-key & enterprise accounts);
  - intl_checkin_enabled (default True) / intl_daily_chat_enabled (default False);
  - checkin_delay_range / checkin_jitter_minutes settings;
  - checkin_state four-state receipt parser and last_checkin write discipline;
  - checkin_with_retry single transient retry and batch_checkin shuffle/delay.
"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-intl-checkin-")

import wb_accounts  # noqa: E402
import wb_settings  # noqa: E402


def temp_dir(name):
    directory = os.path.join(_TMP.name, name)
    os.makedirs(directory, exist_ok=True)
    return directory


def make_account(realm="intl", uid="u1", token="dummy", **extra):
    data = {"uid": uid, "realm": realm, "accessToken": token}
    data.update(extra)
    return wb_accounts.Account(data)


class IntlCheckinEligibilityTests(unittest.TestCase):
    def test_intl_realm_has_checkin(self):
        self.assertTrue(wb_accounts.get_realm_config("intl").get("has_checkin"))
        self.assertTrue(wb_accounts.get_realm_config("cn").get("has_checkin"))

    def test_intl_account_can_checkin_once_per_day(self):
        acc = make_account("intl")
        self.assertTrue(acc.can_checkin())
        acc.last_checkin = time.strftime("%Y-%m-%d 09:00:00")
        self.assertFalse(acc.can_checkin())
        acc.last_checkin = "2020-01-01 09:00:00"
        self.assertTrue(acc.can_checkin())

    def test_api_key_and_enterprise_are_excluded(self):
        api_key = make_account("intl", token="ck_test-key")
        self.assertFalse(api_key.can_checkin())
        enterprise = make_account("intl", enterpriseId="ent-1")
        self.assertFalse(enterprise.can_checkin())
        res = api_key.checkin(trigger="manual")
        self.assertFalse(res.get("ok"))

    def test_checkin_state_receipt_parser(self):
        cases = (
            (0, "请求处理中，请勿重复操作", "pending"),
            (500, "系统繁忙，请稍后再试", "pending"),
            (0, "签到失败，已签到天数不足 7 天", "failed"),
            (10001, "每人限领一次，您已领取过", "failed"),
            (0, "今天已签到，请明天再来", "already"),
            (10001, "今天已签到，请明天再来", "already"),
            (0, "签到成功", "checked"),
            (0, "签到成功，距离 7 天奖励还不足", "checked"),
            (-1, "未知错误", "failed"),
        )
        for code, msg, want in cases:
            self.assertEqual(wb_accounts.checkin_state(code, msg), want,
                             (code, msg))


class CheckinSettingsTests(unittest.TestCase):
    def test_intl_checkin_switch_defaults_on(self):
        directory = temp_dir("switch-checkin")
        self.assertTrue(wb_settings.intl_checkin_enabled(directory))
        self.assertFalse(wb_settings.set_intl_checkin_enabled(directory, False))
        self.assertFalse(wb_settings.intl_checkin_enabled(directory))
        self.assertTrue(wb_settings.set_intl_checkin_enabled(directory, True))
        self.assertTrue(wb_settings.intl_checkin_enabled(directory))

    def test_intl_daily_chat_switch_defaults_off(self):
        directory = temp_dir("switch-daily-chat")
        self.assertFalse(wb_settings.intl_daily_chat_enabled(directory))
        self.assertTrue(wb_settings.set_intl_daily_chat_enabled(directory, True))
        self.assertTrue(wb_settings.intl_daily_chat_enabled(directory))
        self.assertFalse(wb_settings.set_intl_daily_chat_enabled(directory, "false"))
        self.assertFalse(wb_settings.intl_daily_chat_enabled(directory))

    def test_checkin_delay_range_defaults_and_round_trip(self):
        directory = temp_dir("delay-range")
        self.assertEqual(wb_settings.checkin_delay_range(directory), (3.0, 8.0))
        self.assertEqual(wb_settings.set_checkin_delay_range(directory, 1.5, 2.5),
                         (1.5, 2.5))
        self.assertEqual(wb_settings.checkin_delay_range(directory), (1.5, 2.5))
        # 顺序反了自动规整；越界夹取到 0~60
        self.assertEqual(wb_settings.set_checkin_delay_range(directory, 9, 2),
                         (2.0, 9.0))
        self.assertEqual(wb_settings.checkin_delay_range(directory), (2.0, 9.0))
        self.assertEqual(wb_settings.set_checkin_delay_range(directory, -5, 100),
                         (0.0, 60.0))

    def test_checkin_jitter_defaults_range_and_round_trip(self):
        directory = temp_dir("jitter")
        self.assertEqual(wb_settings.checkin_jitter_minutes(directory), 0)
        self.assertEqual(wb_settings.set_checkin_jitter_minutes(directory, 30), 30)
        self.assertEqual(wb_settings.checkin_jitter_minutes(directory), 30)
        self.assertEqual(wb_settings.set_checkin_jitter_minutes(directory, 500), 120)
        self.assertEqual(wb_settings.checkin_jitter_minutes(directory), 120)
        self.assertEqual(wb_settings.set_checkin_jitter_minutes(directory, -3), 0)
        self.assertEqual(wb_settings.checkin_jitter_minutes(directory), 0)
        self.assertEqual(wb_settings.set_checkin_jitter_minutes(directory, "x"), 0)


class CheckinFlowTests(unittest.TestCase):
    def test_pending_and_failed_do_not_write_last_checkin(self):
        directory = temp_dir("flow-no-write")
        acc = make_account("intl")
        acc.path = os.path.join(directory, "acc.json")

        for payload in (
            {"code": 0, "msg": "请求处理中，请勿重复操作"},
            {"code": 500, "msg": "签到失败：活动未开始"},
            {"code": 10001, "msg": "每人限领一次，您已领取过"},
        ):
            with mock.patch.object(wb_accounts, "http_json",
                                   return_value=payload):
                res = acc.checkin(trigger="manual")
            self.assertFalse(res.get("ok"), payload)
            self.assertIsNone(acc.last_checkin, payload)
            self.assertTrue(acc.can_checkin(), payload)

    def test_checked_and_already_update_last_checkin(self):
        directory = temp_dir("flow-write")
        acc = make_account("intl")
        acc.path = os.path.join(directory, "acc.json")
        with mock.patch.object(wb_accounts, "http_json",
                               return_value={"code": 0, "msg": "签到成功"}):
            res = acc.checkin(trigger="manual")
        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("state"), "checked")
        self.assertTrue(str(acc.last_checkin).startswith(time.strftime("%Y-%m-%d")))

        # already 保留当天真实签到时间，不被后一次点击覆盖
        acc.last_checkin = time.strftime("%Y-%m-%d 09:00:00")
        with mock.patch.object(wb_accounts, "http_json",
                               return_value={"code": 0, "msg": "今天已签到"}):
            res = acc.checkin(trigger="manual")
        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("state"), "already")
        self.assertEqual(acc.last_checkin, time.strftime("%Y-%m-%d 09:00:00"))

        # already 且当天没有记录时补写
        acc.last_checkin = None
        with mock.patch.object(wb_accounts, "http_json",
                               return_value={"code": 0, "msg": "今天已签到"}):
            res = acc.checkin(trigger="manual")
        self.assertTrue(res.get("ok"))
        self.assertTrue(str(acc.last_checkin).startswith(time.strftime("%Y-%m-%d")))

    def test_intl_checkin_uses_intl_billing_url_and_checkin_ua(self):
        calls = []

        def fake_http_json(url, **kwargs):
            calls.append((url, kwargs))
            return {"code": 0, "msg": "签到成功"}

        acc = make_account("intl")
        with mock.patch.object(wb_accounts, "http_json", fake_http_json):
            acc.checkin(trigger="manual")
        self.assertEqual(len(calls), 1)
        url, kwargs = calls[0]
        cfg = wb_accounts.get_realm_config("intl")
        self.assertTrue(url.startswith(cfg["billing_upstream"]))
        self.assertTrue(url.endswith(wb_accounts.CHECKIN_PATH))
        headers = kwargs.get("headers") or {}
        self.assertEqual(headers.get("User-Agent"), wb_accounts.checkin_ua("intl"))

    def test_http_400_already_is_treated_as_success(self):
        import io
        import urllib.error

        directory = temp_dir("flow-http-already")
        acc = make_account("intl")
        acc.path = os.path.join(directory, "acc.json")
        body = json.dumps({"code": 10001, "msg": "今天已签到，请明天再来"}).encode("utf-8")
        err = urllib.error.HTTPError(
            "https://www.workbuddy.ai/v2/billing/meter/daily-checkin",
            400, "Bad Request", {}, io.BytesIO(body))
        with mock.patch.object(wb_accounts, "http_json", side_effect=err):
            res = acc.checkin(trigger="manual")
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("state"), "already")
        self.assertTrue(acc.last_checkin)


class RetryAndBatchTests(unittest.TestCase):
    def test_checkin_with_retry_retries_transient_once(self):
        acc = mock.MagicMock()
        acc.uid = "u-retry"
        acc.checkin.side_effect = [
            {"ok": False, "state": "pending", "msg": "请求处理中"},
            {"ok": True, "state": "checked", "msg": "签到成功"},
        ]
        sleeps = []
        with mock.patch.object(wb_accounts, "_checkin_sleep",
                               side_effect=sleeps.append):
            res = wb_accounts.checkin_with_retry(acc, trigger="scheduler")
        self.assertTrue(res.get("ok"))
        self.assertEqual(acc.checkin.call_count, 2)
        self.assertEqual(len(sleeps), 1)
        self.assertTrue(5.0 <= sleeps[0] <= 10.0, sleeps)

    def test_checkin_with_retry_does_not_retry_hard_failure(self):
        acc = mock.MagicMock()
        acc.uid = "u-fail"
        acc.checkin.return_value = {"ok": False, "state": "failed", "msg": "活动未开始"}
        sleeps = []
        with mock.patch.object(wb_accounts, "_checkin_sleep",
                               side_effect=sleeps.append):
            res = wb_accounts.checkin_with_retry(acc, trigger="scheduler")
        self.assertFalse(res.get("ok"))
        self.assertEqual(acc.checkin.call_count, 1)
        self.assertEqual(sleeps, [])

    def test_batch_checkin_shuffles_and_delays_between_attempts(self):
        directory = temp_dir("batch-order")
        wb_settings.set_checkin_delay_range(directory, 0.5, 1.5)
        accounts = []
        for uid in ("u-a", "u-b", "u-c"):
            acc = make_account("intl", uid=uid)
            acc.checkin = lambda trigger="manual": {"ok": True, "state": "checked",
                                                    "msg": "ok"}
            accounts.append(acc)
        skipped = make_account("intl", uid="u-done",
                               lastCheckin=time.strftime("%Y-%m-%d 09:00:00"))
        skipped.checkin = lambda trigger="manual": {"ok": True}
        accounts.append(skipped)

        order = []
        sleeps = []

        def fake_shuffle(items):
            items.reverse()
            order.extend(getattr(a, "uid", "?") for a in items)

        with mock.patch.object(wb_accounts.random, "shuffle", fake_shuffle), \
                mock.patch.object(wb_accounts.random, "uniform", return_value=1.0), \
                mock.patch.object(wb_accounts, "_checkin_sleep",
                                  side_effect=sleeps.append):
            results = wb_accounts.batch_checkin(
                accounts, accounts_dir=directory, trigger="scheduler")

        self.assertEqual(order, ["u-done", "u-c", "u-b", "u-a"])
        self.assertEqual(list(results.keys()), ["u-c", "u-b", "u-a"])
        self.assertEqual(len(sleeps), 2)
        self.assertTrue(all(delay == 1.0 for delay in sleeps))

    def test_batch_checkin_skips_sleep_for_first_or_no_candidates(self):
        directory = temp_dir("batch-single")
        acc = make_account("intl", uid="u-only")
        acc.checkin = lambda trigger="manual": {"ok": True, "state": "checked",
                                                "msg": "ok"}
        sleeps = []
        with mock.patch.object(wb_accounts, "_checkin_sleep",
                               side_effect=sleeps.append):
            results = wb_accounts.batch_checkin(
                [acc], accounts_dir=directory, trigger="manual")
        self.assertEqual(list(results.keys()), ["u-only"])
        self.assertEqual(sleeps, [])

        api_key = make_account("intl", uid="u-key", token="ck_test-key")
        sleeps = []
        with mock.patch.object(wb_accounts, "_checkin_sleep",
                               side_effect=sleeps.append):
            results = wb_accounts.batch_checkin(
                [api_key], accounts_dir=directory, trigger="manual")
        self.assertEqual(results, {})
        self.assertEqual(sleeps, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
