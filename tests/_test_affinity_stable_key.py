#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""更稳的会话粘滞键（affinity_stable_key_enabled）的单元测试。

背景：会话键原本只用 [system, 首条 user]。两个开场白相同的会话算出同一个键、
共享同一个 SessionAffinity 绑定槽，于是每轮互相覆盖、轮流换账号，缓存每轮归零。
开关打开后键里多算一条「首条 assistant 回复」，两个会话从第 2 轮起分开。

这个套件钉三件事：
  1. 关着时与上游一字不差（键只由前两条消息决定）；
  2. 打开后同开场白的两个会话在第 2 轮之后算出不同的键；
  3. 同一段对话每一轮都算出同一个键（否则粘滞本身就不成立）。

运行：python3 tests/_test_affinity_stable_key.py
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_proxy
import wb_settings

SYS = {"role": "system", "content": "You are a helpful assistant."}
OPENING = {"role": "user", "content": "帮我看看这个项目"}


def turn(first_reply, follow_up="继续", n_extra=0):
    """一段对话：system + 首问 + 首条 assistant 回复 + 追问（+ 若干历史）。"""
    msgs = [SYS, OPENING, {"role": "assistant", "content": first_reply},
            {"role": "user", "content": follow_up}]
    for i in range(n_extra):
        msgs.append({"role": "assistant" if i % 2 == 0 else "user",
                     "content": "历史 %d" % i})
    return msgs


class _Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.dir, "accounts"), exist_ok=True)
        self._old_dir = wb_proxy.ACCOUNTS_DIR
        wb_proxy.ACCOUNTS_DIR = self.dir

    def tearDown(self):
        wb_proxy.ACCOUNTS_DIR = self._old_dir


class TestSwitch(_Base):
    def test_default_is_off(self):
        self.assertFalse(wb_settings.affinity_stable_key_enabled(self.dir))

    def test_roundtrip(self):
        for value in (True, False, True):
            wb_settings.set_affinity_stable_key_enabled(self.dir, value)
            self.assertEqual(wb_settings.affinity_stable_key_enabled(self.dir), value)

    def test_only_json_true_enables(self):
        # 与 egress_backoff 同口径：字符串 "true" 之类不能算打开，且直接拒收
        # （bool("false") 是真值，静默转 bool 会把开关悄悄打开）。
        for bad in ("true", 1, "1", [1], {"a": 1}, 0, None):
            with self.assertRaises(ValueError):
                wb_settings.set_affinity_stable_key_enabled(self.dir, bad)
            self.assertFalse(wb_settings.affinity_stable_key_enabled(self.dir),
                             "%r 不该被写进 settings.json" % (bad,))

    def test_corrupt_value_reads_as_off(self):
        import json
        path = wb_settings.settings_path(self.dir)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"affinity_stable_key_enabled": "yes"}, fh)
        wb_settings._load_cache.update({"key": None, "value": {}})
        self.assertFalse(wb_settings.affinity_stable_key_enabled(self.dir))


class TestKeyDerivation(_Base):
    def test_off_ignores_the_assistant_reply(self):
        # 关闭时：两个同开场白的会话共用同一个键（这正是要修的行为）。
        a = wb_proxy.affinity_route(turn("好的，先看目录结构"))
        b = wb_proxy.affinity_route(turn("请问具体要看哪部分"))
        self.assertEqual(a[0], b[0])
        # 而且与只取前两条消息的老算法逐字节一致。
        self.assertEqual(a[0], wb_proxy.affinity_route([SYS, OPENING])[0])

    def test_on_separates_same_opening(self):
        wb_settings.set_affinity_stable_key_enabled(self.dir, True)
        a = wb_proxy.affinity_route(turn("好的，先看目录结构"))
        b = wb_proxy.affinity_route(turn("请问具体要看哪部分"))
        self.assertNotEqual(a[0], b[0], "首条回复不同就该是两个会话")

    def test_on_keeps_one_conversation_stable(self):
        wb_settings.set_affinity_stable_key_enabled(self.dir, True)
        first = wb_proxy.affinity_route(turn("好的，先看目录结构"))
        later = wb_proxy.affinity_route(turn("好的，先看目录结构", n_extra=40))
        self.assertEqual(first[0], later[0], "同一段对话每一轮必须算出同一个键")

    def test_on_differs_from_off(self):
        off = wb_proxy.affinity_route(turn("好的"))[0]
        wb_settings.set_affinity_stable_key_enabled(self.dir, True)
        on = wb_proxy.affinity_route(turn("好的"))[0]
        self.assertNotEqual(off, on)

    def test_on_falls_back_to_two_messages_on_first_turn(self):
        # 第 1 轮还没有 assistant 回复：只能退回前两条消息。两个同开场白的会话
        # 在这一轮仍会撞，这是已知且可接受的（从第 2 轮起分开）。
        wb_settings.set_affinity_stable_key_enabled(self.dir, True)
        a = wb_proxy.affinity_route([SYS, OPENING])[0]
        self.assertEqual(a, wb_proxy.affinity_route([SYS, OPENING])[0])
        self.assertIsNotNone(a)

    def test_on_still_distinguishes_different_openings(self):
        wb_settings.set_affinity_stable_key_enabled(self.dir, True)
        other = [SYS, {"role": "user", "content": "写一个快速排序"},
                 {"role": "assistant", "content": "好"}, {"role": "user", "content": "加注释"}]
        self.assertNotEqual(wb_proxy.affinity_route(turn("好的"))[0],
                            wb_proxy.affinity_route(other)[0])

    def test_switch_can_be_turned_back_off(self):
        wb_settings.set_affinity_stable_key_enabled(self.dir, True)
        on = wb_proxy.affinity_route(turn("好的"))[0]
        wb_settings.set_affinity_stable_key_enabled(self.dir, False)
        off = wb_proxy.affinity_route(turn("好的"))[0]
        self.assertNotEqual(on, off)
        self.assertEqual(off, wb_proxy.affinity_route([SYS, OPENING])[0])

    def test_empty_and_none_are_safe(self):
        wb_settings.set_affinity_stable_key_enabled(self.dir, True)
        self.assertEqual(wb_proxy.affinity_route(None), (None, None))
        self.assertEqual(wb_proxy.affinity_route([]), (None, None))


class TestPoolBinding(_Base):
    """开关打开后，两个同开场白的会话在池子里不再互相挤号。"""

    def _pool(self, count=8):
        import wb_accounts as A
        accounts = [A.Account({"uid": "u%02d" % i, "accessToken": "t",
                               "realm": "intl"},
                              os.path.join(self.dir, "u%02d.json" % i))
                    for i in range(count)]
        pool = A.AccountPool(self.dir)
        pool.accounts = accounts
        return pool

    def test_off_makes_two_conversations_swap_accounts(self):
        """共享键 + 两轮同时在飞：每轮互相把对方的账号抢走（这正是问题）。"""
        pool = self._pool()
        key = wb_proxy.affinity_route(turn("回复 A"))[0]
        self.assertEqual(key, wb_proxy.affinity_route(turn("回复 B"))[0])
        seq_a, seq_b = [], []
        for _ in range(4):
            # 两个会话这一轮同时在飞：第二个必须避开第一个刚占的账号。
            first = pool.pick_for_session(realm="intl", session_key=key)
            second = pool.pick_for_session(realm="intl", session_key=key,
                                           exclude={first.uid})
            seq_a.append(first.uid)
            seq_b.append(second.uid)
        # 每一轮都互换：A 上一轮的账号成了 B 这一轮的账号。
        self.assertEqual(seq_a[1:], seq_b[:-1], "共享键时每轮互换账号")
        self.assertGreater(len(set(seq_a)), 1, "共享键时每轮都会换号（这正是问题）")

    def test_on_keeps_each_conversation_on_its_own_account(self):
        wb_settings.set_affinity_stable_key_enabled(self.dir, True)
        pool = self._pool()
        key_a = wb_proxy.affinity_route(turn("回复 A"))[0]
        key_b = wb_proxy.affinity_route(turn("回复 B"))[0]
        self.assertNotEqual(key_a, key_b)
        seen_a, seen_b = [], []
        for _ in range(4):
            seen_a.append(pool.pick_for_session(realm="intl", session_key=key_a).uid)
            seen_b.append(pool.pick_for_session(realm="intl", session_key=key_b).uid)
        self.assertEqual(len(set(seen_a)), 1, "同一段对话必须钉住一个账号")
        self.assertEqual(len(set(seen_b)), 1, "同一段对话必须钉住一个账号")
        self.assertNotEqual(seen_a[0], seen_b[0], "两个会话应落在不同账号")


def _conversation(length):
    """A conversation of exactly `length` messages with a stable prefix."""
    msgs = [SYS]
    for i in range(max(0, length - 1)):
        msgs.append({"role": "user" if i % 2 == 0 else "assistant",
                     "content": "turn %d" % i})
    return msgs


class _SettingsDirCase(unittest.TestCase):
    """Isolated accounts dir + settings cache, restored after every test."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="affinity-max-msgs-")
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name
        self._cache = {"key": wb_settings._load_cache.get("key"),
                       "value": dict(wb_settings._load_cache.get("value") or {})}
        self._errors = dict(wb_settings._load_errors)
        wb_settings._load_cache.update({"key": None, "value": {}})
        wb_settings._load_errors.clear()

    def tearDown(self):
        wb_settings._load_cache.clear()
        wb_settings._load_cache.update(self._cache)
        wb_settings._load_errors.clear()
        wb_settings._load_errors.update(self._errors)


class TestAffinityMaxMsgsSetting(_SettingsDirCase):
    def test_default_is_none(self):
        self.assertIsNone(wb_settings.affinity_max_msgs(self.dir))

    def test_roundtrip(self):
        for value in (0, 3, 1000):
            wb_settings.set_affinity_max_msgs(self.dir, value)
            self.assertEqual(wb_settings.affinity_max_msgs(self.dir), value)

    def test_rejects_non_integers_and_negatives(self):
        for bad in (True, False, "3", "0", 3.0, 1.5, -1, None, [3], {"a": 1}):
            with self.assertRaises(ValueError) as ctx:
                wb_settings.set_affinity_max_msgs(self.dir, bad)
            self.assertEqual(str(ctx.exception),
                             "affinity_max_msgs must be a non-negative integer")
            self.assertIsNone(wb_settings.affinity_max_msgs(self.dir),
                              "%r must not be written" % (bad,))

    def test_corrupt_stored_values_read_as_none(self):
        import json
        path = wb_settings.settings_path(self.dir)
        for bad in (True, False, "400", 4.0, 1.5, -1, None, [400], {"n": 400}):
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"affinity_max_msgs": bad}, fh)
            wb_settings._load_cache.update({"key": None, "value": {}})
            self.assertIsNone(wb_settings.affinity_max_msgs(self.dir),
                              "%r must read as unset" % (bad,))

    def test_setter_preserves_other_settings(self):
        import json
        path = wb_settings.settings_path(self.dir)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"custom_key": {"keep": 1}}, fh)
        wb_settings._load_cache.update({"key": None, "value": {}})
        wb_settings.set_affinity_max_msgs(self.dir, 800)
        with open(path, encoding="utf-8") as fh:
            stored = json.load(fh)
        self.assertEqual(stored["custom_key"], {"keep": 1})
        self.assertEqual(stored["affinity_max_msgs"], 800)


class TestAffinityMaxMsgsLimit(_SettingsDirCase):
    def setUp(self):
        super(TestAffinityMaxMsgsLimit, self).setUp()
        self._old_dir = wb_proxy.ACCOUNTS_DIR
        self._old_max = wb_proxy.AFFINITY_MAX_MSGS
        self._old_page = wb_proxy.AFFINITY_PAGE_SIZE
        self._old_prefix = wb_proxy.AFFINITY_BY_PREFIX
        wb_proxy.ACCOUNTS_DIR = self.dir
        wb_proxy.AFFINITY_PAGE_SIZE = 3
        wb_proxy.AFFINITY_BY_PREFIX = True

    def tearDown(self):
        wb_proxy.ACCOUNTS_DIR = self._old_dir
        wb_proxy.AFFINITY_MAX_MSGS = self._old_max
        wb_proxy.AFFINITY_PAGE_SIZE = self._old_page
        wb_proxy.AFFINITY_BY_PREFIX = self._old_prefix
        super(TestAffinityMaxMsgsLimit, self).tearDown()

    def test_falls_back_to_module_constant(self):
        wb_proxy.AFFINITY_MAX_MSGS = 123
        self.assertEqual(wb_proxy.affinity_max_msgs_limit(), 123)
        # Nothing stored yet: the environment default is what wins.
        self.assertIsNone(wb_settings.affinity_max_msgs(self.dir))

    def test_setting_overrides_module_constant(self):
        wb_proxy.AFFINITY_MAX_MSGS = 123
        wb_settings.set_affinity_max_msgs(self.dir, 55)
        self.assertEqual(wb_proxy.affinity_max_msgs_limit(), 55)

    def test_setting_failure_falls_back_to_module_constant(self):
        wb_proxy.AFFINITY_MAX_MSGS = 400
        original = wb_settings.affinity_max_msgs

        def boom(_accounts_dir):
            raise RuntimeError("settings unreadable")

        wb_settings.affinity_max_msgs = boom
        try:
            self.assertEqual(wb_proxy.affinity_max_msgs_limit(), 400)
        finally:
            wb_settings.affinity_max_msgs = original

    def test_custom_threshold_takes_effect_on_the_route(self):
        wb_proxy.AFFINITY_MAX_MSGS = 400
        wb_settings.set_affinity_max_msgs(self.dir, 3)
        key, page = wb_proxy.affinity_route(_conversation(4))
        self.assertTrue(key and key.startswith("pfx-"))
        self.assertIsNotNone(page, "4 msgs > custom cap of 3 must page rotate")
        self.assertEqual(page[1], 3)
        short_key, short_page = wb_proxy.affinity_route(_conversation(3))
        self.assertTrue(short_key and short_key.startswith("pfx-"))
        self.assertIsNone(short_page, "3 msgs == cap stays pinned")

    def test_route_uses_new_threshold_without_restart(self):
        wb_proxy.AFFINITY_MAX_MSGS = 400
        self.assertIsNone(wb_proxy.affinity_route(_conversation(5))[1])
        wb_settings.set_affinity_max_msgs(self.dir, 4)
        self.assertIsNotNone(wb_proxy.affinity_route(_conversation(5))[1],
                             "settings write should change the next request")

    def test_custom_threshold_can_also_raise_the_limit(self):
        wb_proxy.AFFINITY_MAX_MSGS = 400
        wb_settings.set_affinity_max_msgs(self.dir, 800)
        self.assertIsNone(wb_proxy.affinity_route(_conversation(500))[1],
                          "500 msgs <= 800 must stay pinned")
        self.assertIsNotNone(wb_proxy.affinity_route(_conversation(801))[1])

    def test_zero_means_unlimited_even_past_400(self):
        wb_proxy.AFFINITY_MAX_MSGS = 400
        wb_settings.set_affinity_max_msgs(self.dir, 0)
        key, page = wb_proxy.affinity_route(_conversation(500))
        self.assertTrue(key and key.startswith("pfx-"),
                        "0 must keep the conversation sticky")
        self.assertIsNone(page)


class TestAffinityMaxMsgsSaveRoute(_SettingsDirCase):
    class FakeHandler(object):
        def __init__(self, payload):
            self.payload = payload

        def _payload_or_error(self, allow_list=False):
            return self.payload

        def _json(self, status, body):
            return status, body

        def _error(self, status, message, type_="invalid_request_error"):
            return status, {"error": {"message": message, "type": type_}}

        def _handle_settings_save(self):
            return wb_proxy.Handler._handle_settings_save(self)

        def _apply_settings_save(self, payload):
            return wb_proxy.Handler._apply_settings_save(self, payload)

    def setUp(self):
        super(TestAffinityMaxMsgsSaveRoute, self).setUp()
        self._old_dir = wb_proxy.ACCOUNTS_DIR
        wb_proxy.ACCOUNTS_DIR = self.dir

    def tearDown(self):
        wb_proxy.ACCOUNTS_DIR = self._old_dir
        super(TestAffinityMaxMsgsSaveRoute, self).tearDown()

    def _save(self, payload):
        return self.FakeHandler(payload)._handle_settings_save()

    def test_save_roundtrip_and_view(self):
        status, body = self._save({"affinity_max_msgs": 800})
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("affinity_max_msgs"), 800)
        self.assertEqual(wb_settings.affinity_max_msgs(self.dir), 800)
        status, body = self._save({"affinity_max_msgs": 0})
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("affinity_max_msgs"), 0)
        self.assertEqual(wb_settings.affinity_max_msgs(self.dir), 0)
        view = wb_proxy.runtime_settings_view()
        self.assertEqual(view.get("affinity_max_msgs"), 0)
        self.assertEqual(view.get("affinity_max_msgs_default"),
                         wb_proxy.AFFINITY_MAX_MSGS)

    def test_invalid_values_are_rejected(self):
        self._save({"affinity_max_msgs": 0})
        for bad in (True, False, -1, "800", 8.5, None, [800], {"n": 800}):
            status, body = self._save({"affinity_max_msgs": bad})
            self.assertEqual(status, 400, bad)
            self.assertEqual(body["error"]["type"], "invalid_request_error")
            self.assertEqual(body["error"]["message"],
                             "affinity_max_msgs must be a non-negative integer")
            self.assertEqual(wb_settings.affinity_max_msgs(self.dir), 0,
                             "%r must not overwrite the stored value" % (bad,))


if __name__ == "__main__":
    unittest.main(verbosity=2)
