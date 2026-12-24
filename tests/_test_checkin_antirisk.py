"""Check-in anti-risk scheduling & token refresh 401 diagnosis.

Covers:
  - scheduler shuffles accounts and inserts the configured random delay between
    adjacent check-in attempts (never before the first one);
  - scheduler runs intl check-in on the fixed check-in hours and honours
    intl_checkin_enabled; intl daily chat is zero-cost skipped unless its own
    switch is explicitly enabled;
  - checkin_jitter_minutes produces a stable per-day/hour trigger minute;
  - refresh 401: bare HTML 401 is transient (no revocation, no token_expired),
    invalid_grant marks refresh_revoked and persists across reload, a successful
    refresh clears diagnostics;
  - _auth_failure_text does not treat 14018 / requestId substrings as auth failures.
"""
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-checkin-antirisk-")

import wb_accounts  # noqa: E402
import wb_proxy  # noqa: E402
import wb_scheduler  # noqa: E402
import wb_settings  # noqa: E402


def temp_dir(name):
    directory = os.path.join(_TMP.name, name)
    os.makedirs(directory, exist_ok=True)
    return directory


class SchedulerFakeAccount:
    def __init__(self, uid, realm="cn", tasks_enabled=True):
        self.uid = uid
        self.realm = realm
        self.tasks_enabled = tasks_enabled
        self.restricted_until = 0.0
        self.expires_at = 0.0
        self.last_error = ""
        self.checkins = []
        self.daily_chats = 0

    def task_active(self):
        return self.tasks_enabled

    def can_checkin(self):
        return True

    def checkin(self, trigger=""):
        self.checkins.append(trigger)
        return {"ok": True, "state": "checked", "msg": "签到成功"}

    def can_report_activity(self):
        return False

    def can_daily_chat(self):
        return True

    def daily_chat(self, trigger=""):
        self.daily_chats += 1
        return {"ok": True, "msg": "ok"}

    def refresh(self):
        return True


class StubPool:
    def __init__(self, directory, accounts):
        self.dir = directory
        self.accounts = list(accounts)


def local_at(hour, minute=0, day=24):
    return time.struct_time((2026, 12, day, hour, minute, 0, 0, 0, -1))


class SchedulerAntiRiskTests(unittest.TestCase):
    def make_scheduler(self, directory, accounts):
        sched = wb_scheduler.Scheduler(StubPool(directory, accounts))
        sched.log = lambda *a, **k: None
        sched.travel_hours = []
        sched.cat_hours = []
        sched.keepalive_hours = []
        return sched

    def run_cycle(self, sched, trigger="test", force=False, daily_chat_only=False):
        with mock.patch.object(wb_proxy, "restriction_hold_remaining",
                               return_value=0.0), \
                mock.patch.object(wb_scheduler.time, "sleep",
                                  lambda *_: None):
            sched._run_cycle(trigger, force=force,
                             daily_chat_only=daily_chat_only)

    def test_intl_checkin_runs_at_fixed_hour_and_respects_switch(self):
        directory = temp_dir("sched-intl-checkin")
        acc = SchedulerFakeAccount("intl-u1", realm="intl")
        sched = self.make_scheduler(directory, [acc])
        sched.checkin_hours = [9]
        sched.intl_checkin_hours = [9]

        with mock.patch.object(wb_scheduler.time, "localtime",
                               return_value=local_at(9)):
            self.run_cycle(sched)
        self.assertEqual(acc.checkins, ["scheduler"])
        self.assertTrue(wb_settings.intl_checkin_enabled(directory))

        wb_settings.set_intl_checkin_enabled(directory, False)
        acc.checkins = []
        with mock.patch.object(wb_scheduler.time, "localtime",
                               return_value=local_at(9)):
            self.run_cycle(sched)
        self.assertEqual(acc.checkins, [], "开关关闭时不应再自动签到国际版")

    def test_cn_checkin_shuffles_and_adds_random_delay(self):
        directory = temp_dir("sched-shuffle")
        wb_settings.set_checkin_delay_range(directory, 1.0, 2.0)
        accounts = [SchedulerFakeAccount("u-%d" % i) for i in range(3)]
        sched = self.make_scheduler(directory, accounts)
        sched.checkin_hours = [9]
        sched.intl_checkin_hours = [9]

        sleeps = []
        order = []

        def reverse(items):
            items.reverse()
            order.extend(item.uid for item in items)

        with mock.patch.object(wb_scheduler.time, "localtime",
                               return_value=local_at(9)), \
                mock.patch.object(wb_scheduler.random, "shuffle", reverse), \
                mock.patch.object(wb_scheduler.random, "uniform",
                                  return_value=1.5), \
                mock.patch.object(wb_proxy, "restriction_hold_remaining",
                                  return_value=0.0), \
                mock.patch.object(wb_scheduler.time, "sleep",
                                  side_effect=sleeps.append):
            sched._run_cycle("test")

        self.assertEqual(order, ["u-2", "u-1", "u-0"])
        self.assertEqual([acc.checkins for acc in accounts],
                         [["scheduler"]] * 3)
        # 首个签到不延时，其后相邻两次之间各延时一次（1.0s 是签到后的固定间隔）
        self.assertEqual([value for value in sleeps if value == 1.5], [1.5, 1.5])

    def test_jitter_due_hour_keeps_tasks_when_trigger_crosses_hour(self):
        directory = temp_dir("sched-jitter-cross")
        wb_settings.set_checkin_jitter_minutes(directory, 120)
        acc = SchedulerFakeAccount("u-jitter")
        sched = self.make_scheduler(directory, [acc])
        sched._reload_schedule()
        self.assertEqual(sched.checkin_jitter_minutes, 120)
        sched.checkin_hours = [21]
        sched.intl_checkin_hours = [21]
        # _reload_schedule 会用默认排程覆盖，重新关掉其它任务，只验证签到。
        sched.travel_hours = []
        sched.cat_hours = []
        sched.keepalive_hours = []
        with mock.patch.object(wb_scheduler.time, "localtime",
                               return_value=local_at(22)), \
                mock.patch.object(wb_proxy, "restriction_hold_remaining",
                                  return_value=0.0), \
                mock.patch.object(wb_scheduler.time, "sleep", lambda *_: None):
            sched._run_cycle("jitter", due_hour=21)
        self.assertEqual(acc.checkins, ["scheduler"])

    def test_intl_daily_chat_gate_is_zero_cost_when_off(self):
        directory = temp_dir("sched-daily-chat-gate")
        acc = SchedulerFakeAccount("intl-u2", realm="intl")
        sched = self.make_scheduler(directory, [acc])

        self.assertFalse(wb_settings.intl_daily_chat_enabled(directory))
        with mock.patch.object(wb_scheduler.time, "localtime",
                               return_value=local_at(9)):
            self.run_cycle(sched, daily_chat_only=True)
        self.assertEqual(acc.daily_chats, 0)

        wb_settings.set_intl_daily_chat_enabled(directory, True)
        with mock.patch.object(wb_scheduler.time, "localtime",
                               return_value=local_at(9)):
            self.run_cycle(sched, daily_chat_only=True)
        self.assertEqual(acc.daily_chats, 1)

    def test_hour_jitter_is_stable_within_a_day_and_bounded(self):
        directory = temp_dir("sched-jitter")
        wb_settings.set_checkin_jitter_minutes(directory, 30)
        sched = self.make_scheduler(directory, [])
        sched._reload_schedule()
        self.assertEqual(sched.checkin_jitter_minutes, 30)
        first = sched._hour_trigger_minute("2026-12-24", 9)
        self.assertGreaterEqual(first, 9 * 60)
        self.assertLessEqual(first, 9 * 60 + 30)
        self.assertEqual(sched._hour_trigger_minute("2026-12-24", 9), first)
        self.assertEqual(sched._hour_trigger_minute("2026-12-25", 9) >= 9 * 60, True)

        wb_settings.set_checkin_jitter_minutes(directory, 0)
        sched._reload_schedule()
        self.assertEqual(sched._hour_trigger_minute("2026-12-24", 9), 9 * 60)

    def test_hour_jitter_never_crosses_midnight(self):
        sched = self.make_scheduler(temp_dir("sched-jitter-midnight"), [])
        sched.checkin_jitter_minutes = 120
        target = sched._hour_trigger_minute("2026-12-24", 23)
        self.assertGreaterEqual(target, 23 * 60)
        self.assertLessEqual(target, 24 * 60 - 1)


class RefreshDiagnosisTests(unittest.TestCase):
    def make_account(self, directory, refresh_revoked=False):
        uid = "u-refresh"
        acc = wb_accounts.Account({
            "uid": uid,
            "realm": "intl",
            "accessToken": "old-access",
            "refreshToken": "old-refresh",
            "refreshRevoked": refresh_revoked,
        })
        acc.path = os.path.join(directory, uid + ".json")
        return acc

    def saved(self, directory, uid="u-refresh"):
        with open(os.path.join(directory, uid + ".json"), encoding="utf-8") as fh:
            return json.load(fh)

    def test_bare_html_401_is_transient_and_keeps_credential_usable(self):
        directory = temp_dir("refresh-html401")
        acc = self.make_account(directory)
        body = b"<html><body>Just a moment... Cloudflare</body></html>"

        def fake_http_json(url, **kwargs):
            raise urllib.error.HTTPError(
                url, 401, "Unauthorized",
                {"Content-Type": "text/html"}, io.BytesIO(body))

        with mock.patch.object(wb_accounts, "http_json", fake_http_json):
            ok = acc.refresh()
        self.assertFalse(ok)
        self.assertFalse(acc.refresh_revoked)
        self.assertFalse(acc.token_expired)
        self.assertTrue(acc.last_auth_error)
        self.assertIn("401", acc.last_auth_error)
        self.assertGreater(acc.last_auth_error_at, 0)
        on_disk = self.saved(directory)
        self.assertFalse(on_disk.get("refreshRevoked", False))
        self.assertIn("401", on_disk.get("lastAuthError", ""))
        self.assertNotIn("old-refresh", on_disk.get("lastAuthError", ""))
        self.assertNotIn("old-refresh", on_disk.get("lastErrorDetail", ""))

    def test_invalid_grant_marks_revoked_and_persists(self):
        directory = temp_dir("refresh-invalid-grant")
        acc = self.make_account(directory)
        body = json.dumps({"code": 401, "error": "invalid_grant",
                           "error_description": "refresh token revoked"}).encode("utf-8")

        def fake_http_json(url, **kwargs):
            raise urllib.error.HTTPError(
                url, 401, "Unauthorized",
                {"Content-Type": "application/json"}, io.BytesIO(body))

        with mock.patch.object(wb_accounts, "http_json", fake_http_json):
            ok = acc.refresh()
        self.assertFalse(ok)
        self.assertTrue(acc.refresh_revoked)
        self.assertTrue(acc.token_expired)
        on_disk = self.saved(directory)
        self.assertTrue(on_disk.get("refreshRevoked"))
        reloaded = wb_accounts.Account(on_disk)
        self.assertTrue(reloaded.refresh_revoked)
        self.assertTrue(reloaded.token_expired)

    def test_14018_is_not_treated_as_revocation(self):
        directory = temp_dir("refresh-14018")
        acc = self.make_account(directory)
        body = json.dumps({"code": 14018, "msg": "insufficient credits"}).encode("utf-8")

        def fake_http_json(url, **kwargs):
            raise urllib.error.HTTPError(
                url, 429, "Too Many Requests",
                {"Content-Type": "application/json"}, io.BytesIO(body))

        with mock.patch.object(wb_accounts, "http_json", fake_http_json):
            ok = acc.refresh()
        self.assertFalse(ok)
        self.assertFalse(acc.refresh_revoked)
        self.assertFalse(acc.token_expired)

    def test_successful_refresh_clears_diagnostics(self):
        directory = temp_dir("refresh-success")
        acc = self.make_account(directory)
        acc.last_auth_error = "old error"
        acc.last_auth_error_at = 123.0
        acc.refresh_revoked = True
        acc.token_expired = True

        with mock.patch.object(wb_accounts, "http_json",
                               return_value={"data": {"accessToken": "new-access",
                                                      "refreshToken": "new-refresh"}}):
            ok = acc.refresh()
        self.assertTrue(ok)
        self.assertEqual(acc.access_token, "new-access")
        self.assertEqual(acc.refresh_token, "new-refresh")
        self.assertFalse(acc.refresh_revoked)
        self.assertFalse(acc.token_expired)
        self.assertEqual(acc.last_auth_error, "")
        self.assertEqual(acc.last_auth_error_at, 0.0)
        on_disk = self.saved(directory)
        self.assertFalse(on_disk.get("refreshRevoked"))
        self.assertFalse(on_disk.get("lastAuthError"))
        self.assertEqual(on_disk.get("accessToken"), "new-access")

    def test_invalid_token_is_confirmed_revocation_evidence(self):
        self.assertTrue(wb_accounts._is_confirmed_refresh_revocation(
            401, {"error": "invalid_token"}, "", ""))
        self.assertTrue(wb_accounts._is_confirmed_refresh_revocation(
            401, None, 'Bearer error="invalid_token"', ""))
        self.assertFalse(wb_accounts._is_confirmed_refresh_revocation(
            429, {"code": 14018}, "", ""))

    def test_auth_failure_text_ignores_14018_and_request_id_substrings(self):
        self.assertFalse(wb_accounts._auth_failure_text(
            'HTTP 429: {"code":14018,"requestId":"req-401-xyz"}'))
        self.assertFalse(wb_accounts._auth_failure_text(
            'HTTP 402: {"requestId":"abc401def"}'))
        self.assertFalse(wb_accounts._auth_failure_text(
            "<html>401 Authorization Required</html>"))
        self.assertTrue(wb_accounts._auth_failure_text("HTTP 401: Unauthorized"))
        self.assertTrue(wb_accounts._auth_failure_text('Bearer error="invalid_token"'))
        self.assertTrue(wb_accounts._auth_failure_text("token expired"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
