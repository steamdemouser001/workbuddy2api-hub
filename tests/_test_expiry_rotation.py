# -*- coding: utf-8 -*-
"""临期账号轮换（Expiry rotation）。

覆盖四组语义：
1. 设置存读：两个出口独立开关、周期/名额/窗口的范围校验与默认值；
2. 选人：按最早到期升序、窗口过滤、按出口隔离、没有临期账号时清空名单；
3. 开关接管与恢复：被选中的停用账号临时启用，移出名单/关闭功能后恢复原值，
   签到开关永远不动；
4. 派发：名单内账号硬优先、名单全不可用时按 fallback 用备用号、fallback 关闭
   时不再漏到名单外；会话粘性不能把流量带回名单外。

Run with the current interpreter (python tests/run_all.py expiry_rotation).
"""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_accounts
import wb_expiry_rotation
import wb_settings


def credits_blob(days, remain=100, updated_at=None):
    """A cached credit snapshot whose only package lapses in `days` days."""
    stamp = time.time() if updated_at is None else updated_at
    return {
        "remain": remain,
        "used": 0,
        "size": remain,
        "updated_at": stamp,
        "packages": [{
            "name": "pkg",
            "package_code": "package",
            "remain": remain,
            "used": 0,
            "size": remain,
            "days_left": days,
            "no_expiry": False,
            "is_expired": days < 0,
        }],
    }


def account(uid, realm="cn", days=3, enabled=True, credits=None, **extra):
    data = {
        "uid": uid,
        "accessToken": "token-%s" % uid[:4],
        "realm": realm,
        "enabled": enabled,
        "credits": credits_blob(days) if credits is None else credits,
    }
    data.update(extra)
    return wb_accounts.Account(data)


def make_pool(directory, accounts):
    for item in accounts:
        item.save(directory)
    pool = wb_accounts.AccountPool(directory, log=lambda msg: None)
    pool.load()
    pool.apply_expiry_rotation({}, fallback=True)
    return pool


def rotations(directory, **overrides):
    # 默认关掉「选人前刷新积分」：单测不该发网络请求；RefreshTests 里显式打开。
    patch = {"cn": {"enabled": True, "interval_minutes": 60, "accounts": 1,
                    "window_days": 7},
             "refresh_credits": False}
    patch.update(overrides)
    return wb_settings.set_expiry_rotation(directory, patch)


class SettingTests(unittest.TestCase):
    def test_defaults_are_off_for_both_realms(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            config = wb_settings.expiry_rotation_config(directory)
            for realm in ("intl", "cn"):
                self.assertFalse(config[realm]["enabled"])
                self.assertEqual(config[realm]["interval_minutes"], 60)
                self.assertEqual(config[realm]["accounts"], 1)
                self.assertEqual(config[realm]["window_days"], 7)
            self.assertTrue(config["fallback"])
            self.assertTrue(config["include_disabled"])
            self.assertTrue(config["refresh_credits"])

    def test_partial_save_round_trips_and_keeps_other_realm(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            saved = wb_settings.set_expiry_rotation(
                directory, {"intl": {"enabled": True, "interval_minutes": 5,
                                     "accounts": 2, "window_days": 3}})
            self.assertTrue(saved["intl"]["enabled"])
            self.assertEqual(saved["intl"]["interval_minutes"], 5)
            self.assertFalse(saved["cn"]["enabled"])
            again = wb_settings.expiry_rotation_config(directory)
            self.assertEqual(again["intl"]["accounts"], 2)
            self.assertEqual(again["cn"]["window_days"], 7)

    def test_out_of_range_values_are_clamped_on_read(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            # 手改 settings.json 的越界值：读的时候按范围夹住，不能让功能
            # 因为一个坏数字不可用。
            data = wb_settings.load(directory)
            data["expiry_rotation"] = {
                "cn": {"enabled": True, "interval_minutes": 999999,
                       "accounts": 999, "window_days": 9999},
            }
            wb_settings.save(directory, data)
            config = wb_settings.expiry_rotation_config(directory)
            self.assertEqual(config["cn"]["interval_minutes"],
                             wb_settings.EXPIRY_ROTATION_INTERVAL_MAX)
            self.assertEqual(config["cn"]["accounts"],
                             wb_settings.EXPIRY_ROTATION_ACCOUNTS_MAX)
            self.assertEqual(config["cn"]["window_days"],
                             wb_settings.EXPIRY_ROTATION_WINDOW_MAX)

    def test_bad_types_are_rejected_with_readable_errors(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            with self.assertRaises(ValueError):
                wb_settings.set_expiry_rotation(directory, {"cn": {"enabled": "yes"}})
            with self.assertRaises(ValueError):
                wb_settings.set_expiry_rotation(
                    directory, {"cn": {"interval_minutes": True}})
            with self.assertRaises(ValueError):
                wb_settings.set_expiry_rotation(directory, {"fallback": 1})


class SelectionTests(unittest.TestCase):
    def setUp(self):
        wb_expiry_rotation.reset_state()

    def test_soonest_expiring_accounts_take_the_slots(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = make_pool(directory, [
                account("a" * 32, days=5),
                account("b" * 32, days=1),
                account("c" * 32, days=3),
            ])
            rotations(directory, cn={"enabled": True, "interval_minutes": 30,
                                     "accounts": 2, "window_days": 7})
            snapshot = wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertEqual(snapshot["realms"]["cn"]["selected"],
                             ["b" * 32, "c" * 32])
            self.assertEqual(snapshot["realms"]["cn"]["next_at"] > time.time(), True)

    def test_window_drops_far_away_packages(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = make_pool(directory, [
                account("a" * 32, days=2),
                account("b" * 32, days=30),
            ])
            rotations(directory, cn={"enabled": True, "interval_minutes": 60,
                                     "accounts": 2, "window_days": 7})
            snapshot = wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertEqual(snapshot["realms"]["cn"]["selected"], ["a" * 32])
            # 窗口外的那一个仍然可以作为备用被打开，但不进轮换名单。
            self.assertEqual(snapshot["realms"]["cn"]["standby"], "b" * 32)

    def test_window_zero_means_no_upper_bound(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = make_pool(directory, [
                account("a" * 32, days=2),
                account("b" * 32, days=30),
            ])
            rotations(directory, cn={"enabled": True, "interval_minutes": 60,
                                     "accounts": 2, "window_days": 0})
            snapshot = wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertEqual(snapshot["realms"]["cn"]["selected"],
                             ["a" * 32, "b" * 32])

    def test_realms_never_borrow_each_other_accounts(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = make_pool(directory, [
                account("a" * 32, realm="cn", days=1),
                account("b" * 32, realm="intl", days=2),
            ])
            rotations(directory)
            snapshot = wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertEqual(snapshot["realms"]["cn"]["selected"], ["a" * 32])
            self.assertEqual(snapshot["realms"]["intl"]["selected"], [])

    def test_no_expiring_account_clears_the_selection_and_restores(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = make_pool(directory, [
                account("a" * 32, days=3, enabled=False),
                account("b" * 32, days=30, enabled=False),
            ])
            rotations(directory, cn={"enabled": True, "interval_minutes": 60,
                                     "accounts": 1, "window_days": 7})
            first = wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertEqual(first["realms"]["cn"]["selected"], ["a" * 32])
            self.assertTrue(pool.get("a" * 32).enabled)
            # 把 a 的唯一积分包标记成已过期：下一轮没有临期账号，名单清空、
            # 开关恢复。
            target = pool.get("a" * 32)
            target.credits = credits_blob(-1)
            wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertFalse(pool.get("a" * 32).enabled)
            self.assertEqual(pool._rotation_selected.get("cn"), set())

    def test_unknown_credit_data_is_not_guessed(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = make_pool(directory, [
                account("a" * 32, credits={"remain": None, "packages": []}),
            ])
            rotations(directory)
            snapshot = wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertEqual(snapshot["realms"]["cn"]["selected"], [])

    def test_interval_defers_the_next_round(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = make_pool(directory, [
                account("a" * 32, days=1),
                account("b" * 32, days=2),
            ])
            rotations(directory, cn={"enabled": True, "interval_minutes": 10,
                                     "accounts": 1, "window_days": 7})
            base = 1_800_000_000.0
            first = wb_expiry_rotation.run(pool, lambda msg: None, force=True,
                                           now=base)
            self.assertEqual(first["realms"]["cn"]["selected"], ["a" * 32])
            # 到点前重跑：名单不动。
            second = wb_expiry_rotation.run(pool, lambda msg: None,
                                            now=base + 60)
            self.assertEqual(second["realms"]["cn"]["selected"], ["a" * 32])
            self.assertEqual(second["realms"]["cn"]["next_at"], base + 600)
            # 到点后强制/自然命中：重新排序。
            target = pool.get("b" * 32)
            target.credits = credits_blob(0)
            third = wb_expiry_rotation.run(pool, lambda msg: None,
                                           now=base + 601)
            self.assertEqual(third["realms"]["cn"]["selected"], ["b" * 32])

    def test_persisted_selection_survives_a_restart(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = make_pool(directory, [
                account("a" * 32, days=1, enabled=False),
                account("b" * 32, days=2, enabled=False),
            ])
            rotations(directory, cn={"enabled": True, "interval_minutes": 60,
                                     "accounts": 1, "window_days": 7})
            wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertTrue(pool.get("a" * 32).enabled)
            wb_expiry_rotation.reset_state()
            restarted = make_pool(directory, [])
            wb_expiry_rotation.boot(restarted, lambda msg: None)
            self.assertEqual(restarted._rotation_selected.get("cn"), {"a" * 32})
            self.assertTrue(restarted.get("a" * 32).enabled)


class ToggleOwnershipTests(unittest.TestCase):
    def setUp(self):
        wb_expiry_rotation.reset_state()

    def test_selected_disabled_account_is_enabled_and_restored(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = make_pool(directory, [
                account("a" * 32, days=1, enabled=False),
            ])
            rotations(directory)
            wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertTrue(pool.get("a" * 32).enabled)
            wb_settings.set_expiry_rotation(directory, {"cn": {"enabled": False}})
            wb_expiry_rotation.apply_config(pool, lambda msg: None)
            self.assertFalse(pool.get("a" * 32).enabled)

    def test_an_already_enabled_account_is_left_on_when_the_rotation_ends(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = make_pool(directory, [
                account("a" * 32, days=1, enabled=True),
            ])
            rotations(directory)
            wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            wb_settings.set_expiry_rotation(directory, {"cn": {"enabled": False}})
            wb_expiry_rotation.apply_config(pool, lambda msg: None)
            self.assertTrue(pool.get("a" * 32).enabled)

    def test_tasks_enabled_is_never_touched(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = make_pool(directory, [
                account("a" * 32, days=1, enabled=False, tasksEnabled=False),
            ])
            rotations(directory)
            wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertTrue(pool.get("a" * 32).enabled)
            self.assertFalse(pool.get("a" * 32).tasks_enabled)

    def test_include_disabled_off_only_uses_already_enabled_accounts(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = make_pool(directory, [
                account("a" * 32, days=1, enabled=False),
                account("b" * 32, days=2, enabled=True),
            ])
            rotations(directory, include_disabled=False)
            snapshot = wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertEqual(snapshot["realms"]["cn"]["selected"], ["b" * 32])
            self.assertFalse(pool.get("a" * 32).enabled)


class DispatchTests(unittest.TestCase):
    def setUp(self):
        wb_expiry_rotation.reset_state()

    def _pool(self, directory, days=((1, True), (2, True), (3, True))):
        return make_pool(directory, [
            account(("%s" % chr(97 + index)) * 32, days=value[0],
                    enabled=value[1])
            for index, value in enumerate(days)
        ])

    def test_rotation_accounts_are_served_before_manual_weight(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = self._pool(directory)
            rotations(directory, cn={"enabled": True, "interval_minutes": 60,
                                     "accounts": 1, "window_days": 7})
            wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertEqual(pool._rotation_selected["cn"], {"a" * 32})
            # 手动权重 100 的 b 也不能把轮换名单里的 a 挤掉。
            pool.get("b" * 32).weight = 100
            self.assertEqual(pool.pick(realm="cn").uid, "a" * 32)

    def test_all_selected_unavailable_falls_back_to_the_standby(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = self._pool(directory)
            rotations(directory, cn={"enabled": True, "interval_minutes": 60,
                                     "accounts": 1, "window_days": 7})
            wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            pool.get("a" * 32).cooldown_until = time.time() + 600
            self.assertEqual(pool.pick(realm="cn").uid, "b" * 32)

    def test_fallback_off_reports_no_account_instead_of_leaking(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = self._pool(directory)
            rotations(directory, fallback=False,
                      cn={"enabled": True, "interval_minutes": 60,
                          "accounts": 1, "window_days": 7})
            wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertEqual(pool.pick(realm="cn").uid, "a" * 32)
            pool.get("a" * 32).cooldown_until = time.time() + 600
            self.assertIsNone(pool.pick(realm="cn"))

    def test_session_affinity_cannot_pull_traffic_outside_the_rotation(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = self._pool(directory)
            rotations(directory, fallback=False,
                      cn={"enabled": True, "interval_minutes": 60,
                          "accounts": 1, "window_days": 7})
            wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            pool.affinity.bind("conversation", "b" * 32)
            picked = pool.pick_for_session(realm="cn", session_key="conversation")
            self.assertEqual(picked.uid, "a" * 32)

    def test_window_off_restores_the_plain_round_robin(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = self._pool(directory)
            rotations(directory, cn={"enabled": True, "interval_minutes": 60,
                                     "accounts": 1, "window_days": 7})
            wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            wb_settings.set_expiry_rotation(directory, {"cn": {"enabled": False}})
            wb_expiry_rotation.apply_config(pool, lambda msg: None)
            picked = [pool.pick(realm="cn").uid[:1] for _ in range(6)]
            self.assertEqual(sorted(set(picked)), ["a", "b", "c"])


class RefreshTests(unittest.TestCase):
    def setUp(self):
        wb_expiry_rotation.reset_state()
        self._gaps = (wb_expiry_rotation.REFRESH_GAP_MIN,
                      wb_expiry_rotation.REFRESH_GAP_MAX)
        # 单测不需要拟人间隔，否则一次 6 个账号的刷新要等 5 秒。
        wb_expiry_rotation.REFRESH_GAP_MIN = 0.0
        wb_expiry_rotation.REFRESH_GAP_MAX = 0.0

    def tearDown(self):
        wb_expiry_rotation.REFRESH_GAP_MIN, wb_expiry_rotation.REFRESH_GAP_MAX = \
            self._gaps

    def test_only_stale_snapshots_are_refreshed_and_the_batch_is_capped(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            accounts = []
            for index in range(8):
                uid = chr(97 + index) * 32
                accounts.append(account(uid, days=index + 1,
                                        credits=credits_blob(index + 1,
                                                             updated_at=0)))
            pool = make_pool(directory, accounts)
            calls = []
            for item in pool.accounts:
                uid = item.uid
                item.fetch_credits = lambda uid=uid: calls.append(uid) or {
                    "ok": True, "tier": None}
            rotations(directory, refresh_credits=True,
                      cn={"enabled": True, "interval_minutes": 60,
                          "accounts": 2, "window_days": 30})
            wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertEqual(len(calls), wb_expiry_rotation.REFRESH_LIMIT)

    def test_refresh_off_never_touches_the_network(self):
        with tempfile.TemporaryDirectory(prefix="expiry-rotation-") as directory:
            pool = make_pool(directory, [
                account("a" * 32, days=1, credits=credits_blob(1, updated_at=0)),
            ])
            pool.get("a" * 32).fetch_credits = lambda: (_ for _ in ()).throw(
                AssertionError("must not refresh"))
            rotations(directory, refresh_credits=False)
            wb_expiry_rotation.run(pool, lambda msg: None, force=True)
            self.assertEqual(pool._rotation_selected["cn"], {"a" * 32})


if __name__ == "__main__":
    unittest.main(verbosity=2)
