# -*- coding: utf-8 -*-
"""会话消息记录（Session message log）。

覆盖四组语义：
1. 设置存读：开关默认关闭、保留天数默认 7 天、留空 = 不自动清理、上限夹取；
2. 会话键与正文提取：客户端会话标识优先、缺失时按稳定前缀哈希、多段 content
   展平、只取最后一条 user；
3. 落盘：时间/模型/积分/token/正文/流式/账号/Key 全部写对，超长正文截断；
4. 清理与导出：按天删除过期行且保留新行、read_rows 新的在前、CSV 带 BOM 且
   正确处理逗号/换行/引号。

Run with the current interpreter (python tests/run_all.py session_log).
"""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_session_log
import wb_settings


class SettingsTests(unittest.TestCase):
    def test_defaults_are_off_and_seven_days(self):
        with tempfile.TemporaryDirectory(prefix="session-log-") as directory:
            self.assertFalse(wb_settings.session_log_enabled(directory))
            self.assertEqual(wb_settings.session_log_retention_days(directory), 7)

    def test_round_trip_and_blank_clears(self):
        with tempfile.TemporaryDirectory(prefix="session-log-") as directory:
            self.assertTrue(wb_settings.set_session_log_enabled(directory, True))
            self.assertTrue(wb_settings.session_log_enabled(directory))
            self.assertEqual(
                wb_settings.set_session_log_retention_days(directory, 30), 30)
            self.assertEqual(wb_settings.session_log_retention_days(directory), 30)
            # 留空（None / "" / 0）统一存成「不自动清理」。
            self.assertIsNone(
                wb_settings.set_session_log_retention_days(directory, None))
            self.assertIsNone(wb_settings.session_log_retention_days(directory))
            wb_settings.set_session_log_retention_days(directory, 0)
            self.assertIsNone(wb_settings.session_log_retention_days(directory))

    def test_retention_is_clamped(self):
        with tempfile.TemporaryDirectory(prefix="session-log-") as directory:
            stored = wb_settings.set_session_log_retention_days(
                directory, 10 ** 9)
            self.assertEqual(stored, wb_settings.MAX_SESSION_LOG_RETENTION_DAYS)
            self.assertEqual(wb_settings.session_log_retention_days(directory),
                             wb_settings.MAX_SESSION_LOG_RETENTION_DAYS)


class ExtractionTests(unittest.TestCase):
    def test_provided_session_id_wins(self):
        self.assertEqual(
            wb_session_log.session_id("  client-conv-1  ", [{"role": "user"}]),
            "client-conv-1")

    def test_prefix_hash_is_stable_across_turns(self):
        head = [{"role": "system", "content": "s"},
                {"role": "user", "content": "hello"}]
        first = wb_session_log.session_id(None, head)
        second = wb_session_log.session_id(
            None, head + [{"role": "assistant", "content": "hi"},
                          {"role": "user", "content": "again"}])
        self.assertTrue(first.startswith("conv-"))
        self.assertEqual(first, second)

    def test_different_opening_yields_different_key(self):
        a = wb_session_log.session_id(None, [{"role": "user", "content": "a"}])
        b = wb_session_log.session_id(None, [{"role": "user", "content": "b"}])
        self.assertNotEqual(a, b)

    def test_empty_messages_have_no_key(self):
        self.assertEqual(wb_session_log.session_id(None, []), "")

    def test_content_parts_are_flattened(self):
        text = wb_session_log.content_text([
            {"type": "text", "text": "a"},
            "b",
            {"type": "input_text", "text": "c"},
            {"text": {"value": "d"}},
            {"unknown": "x"},
        ])
        self.assertEqual(text, "abcd")

    def test_last_user_message(self):
        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "old"},
            {"role": "assistant", "content": "a"},
            {"role": "user", "content": [{"type": "text", "text": "new"}]},
        ]
        self.assertEqual(wb_session_log.last_user_message(messages), "new")
        self.assertEqual(wb_session_log.last_user_message([]), "")


class RecordTests(unittest.TestCase):
    def test_writes_one_row_with_all_fields(self):
        with tempfile.TemporaryDirectory(prefix="session-log-") as directory:
            row = wb_session_log.record(
                directory, "conv-1", "deepseek-v4-flash", "hello", "world",
                usage={"prompt_tokens": 12, "completion_tokens": 3,
                       "total_tokens": 15, "credit": 1.5},
                stream=True, account="u" * 32, key="k1", realm="cn", msgs=2)
            self.assertIsNotNone(row)
            rows = wb_session_log.read_rows(directory)
            self.assertEqual(len(rows), 1)
            stored = rows[0]
            self.assertEqual(stored["session"], "conv-1")
            self.assertEqual(stored["model"], "deepseek-v4-flash")
            self.assertEqual(stored["credit"], 1.5)
            self.assertEqual(stored["prompt_tokens"], 12)
            self.assertEqual(stored["completion_tokens"], 3)
            self.assertEqual(stored["total_tokens"], 15)
            self.assertEqual(stored["input"], "hello")
            self.assertEqual(stored["output"], "world")
            self.assertIs(stored["stream"], True)
            self.assertEqual(stored["account"], "u" * 32)
            self.assertEqual(stored["key"], "k1")
            self.assertEqual(stored["realm"], "cn")
            self.assertEqual(stored["msgs"], 2)
            self.assertTrue(stored["at"] > 0)
            self.assertTrue(stored["iso"])

    def test_long_text_is_clipped(self):
        with tempfile.TemporaryDirectory(prefix="session-log-") as directory:
            long_text = "x" * (wb_session_log.MAX_TEXT_CHARS + 10)
            wb_session_log.record(directory, "s", "m", long_text, "")
            stored = wb_session_log.read_rows(directory)[0]
            self.assertEqual(len(stored["input"]),
                             wb_session_log.MAX_TEXT_CHARS + len("\n…[已截断 10 字]"))
            self.assertIn("已截断", stored["input"])

    def test_record_triggers_cleanup(self):
        with tempfile.TemporaryDirectory(prefix="session-log-") as directory:
            path = wb_session_log.session_log_path(directory)
            old = {"at": time.time() - 30 * 86400, "session": "old"}
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(old) + "\n")
            wb_session_log.record(directory, "new", "m", "i", "o",
                                  retention_days=7)
            rows = wb_session_log.read_rows(directory)
            self.assertEqual([r.get("session") for r in rows], ["new"])


class CleanupTests(unittest.TestCase):
    def test_cleanup_drops_only_expired_rows(self):
        with tempfile.TemporaryDirectory(prefix="session-log-") as directory:
            path = wb_session_log.session_log_path(directory)
            now = time.time()
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"at": now - 10 * 86400}) + "\n")
                fh.write(json.dumps({"at": now - 2 * 86400}) + "\n")
                fh.write("not json\n")
                fh.write(json.dumps({"at": now}) + "\n")
            result = wb_session_log.cleanup(directory, 7)
            self.assertEqual(result["removed"], 2)
            self.assertEqual(result["kept"], 2)
            rows = wb_session_log.read_rows(directory)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["at"], now)

    def test_cleanup_missing_file_is_noop(self):
        with tempfile.TemporaryDirectory(prefix="session-log-") as directory:
            self.assertEqual(wb_session_log.cleanup(directory, 7),
                             {"removed": 0, "kept": 0})

    def test_read_rows_filters_by_days_and_reverses(self):
        with tempfile.TemporaryDirectory(prefix="session-log-") as directory:
            path = wb_session_log.session_log_path(directory)
            now = time.time()
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"at": now - 5 * 86400, "session": "old"}) + "\n")
                fh.write(json.dumps({"at": now, "session": "new"}) + "\n")
            self.assertEqual([r["session"] for r in wb_session_log.read_rows(directory)],
                             ["new", "old"])
            self.assertEqual(
                [r["session"] for r in wb_session_log.read_rows(directory, days=1)],
                ["new"])


class CsvTests(unittest.TestCase):
    def test_csv_has_bom_header_and_escaped_text(self):
        rows = [{
            "iso": "2026-12-12T10:00:00",
            "session": "conv-1",
            "model": "m",
            "credit": 2,
            "prompt_tokens": 10,
            "completion_tokens": 4,
            "total_tokens": 14,
            "msgs": 2,
            "stream": False,
            "account": "uid",
            "realm": "cn",
            "key": "k",
            "input": "a,b\nc",
            "output": 'say "hi"',
        }]
        body = wb_session_log.csv_bytes(rows)
        self.assertTrue(body.startswith(b"\xef\xbb\xbf"))
        text = body.decode("utf-8-sig")
        lines = text.splitlines()
        self.assertIn("时间,会话,模型,积分消耗", lines[0])
        self.assertIn("a,b", text)
        self.assertIn("\n", text)
        self.assertIn('"say ""hi"""', text)

    def test_empty_csv_still_has_header(self):
        text = wb_session_log.csv_bytes([]).decode("utf-8-sig")
        self.assertTrue(text.startswith("时间,会话,模型,积分消耗"))
        self.assertEqual(len(text.strip().splitlines()), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
