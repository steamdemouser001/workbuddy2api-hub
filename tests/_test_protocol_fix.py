# -*- coding: utf-8 -*-
"""Tests for wb_protocol_fix.py (pure functions, no network)."""

import copy
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import wb_protocol_fix as pf


class TestSchemaHardening(unittest.TestCase):
    def test_re2_lookarounds_and_backrefs_removed(self):
        bad_patterns = [
            r"foo(?=bar)",
            r"foo(?!bar)",
            r"(?<=foo)bar",
            r"(?<!foo)bar",
            r"(a)\1",
            r"(?<name>a)\k<name>",
            r"(?>abc)",
            r"(?(1)a|b)",
            r"\Gabc",
            r"abc\Z",
        ]
        for pat in bad_patterns:
            self.assertIsNone(pf.normalize_schema_pattern(pat), pat)
            s = {"pattern": pat}
            pf.harden_schema_keywords(s)
            self.assertNotIn("pattern", s, pat)

    def test_re2_valid_patterns_kept_and_unicode_translated(self):
        cases = {
            r"^[a-z]+$": r"^[a-z]+$",
            r"[\d\-]+": r"[\d\-]+",
            r"[\\Q[\E]": r"[\\Q[\E]",
            r"\u0041\u0042": r"\x{41}\x{42}",
            r"\ud83d\ude00": r"\x{1F600}",
            r"\\1": r"\\1",
        }
        # Note: character class containing unescaped backref-like text is literal.
        for pat, expected in cases.items():
            s = {"pattern": pat}
            pf.harden_schema_keywords(s)
            self.assertEqual(s.get("pattern"), expected, pat)

    def test_numeric_and_boolean_coercion(self):
        s = {
            "minimum": "10",
            "maximum": "20.5",
            "multipleOf": float("nan"),
            "minLength": True,
            "maxLength": "bad",
            "minItems": float("inf"),
            "uniqueItems": "true",
            "readOnly": "false",
            "deprecated": "not-bool",
            "enum": "not-a-list",
            "examples": {"a": 1},
            "description": None,
            "additionalProperties": "false",
        }
        pf.harden_schema_keywords(s)
        self.assertEqual(s["minimum"], 10)
        self.assertEqual(s["maximum"], 20.5)
        self.assertNotIn("multipleOf", s)
        self.assertNotIn("minLength", s)
        self.assertNotIn("maxLength", s)
        self.assertNotIn("minItems", s)
        self.assertEqual(s["uniqueItems"], True)
        self.assertEqual(s["readOnly"], False)
        self.assertNotIn("deprecated", s)
        self.assertNotIn("enum", s)
        self.assertNotIn("examples", s)
        self.assertNotIn("description", s)
        self.assertEqual(s["additionalProperties"], False)

    def test_non_dict_ignored(self):
        self.assertEqual(pf.harden_schema_keywords(None), None)
        self.assertEqual(pf.harden_schema_keywords("x"), "x")


class TestTextAndToolFixes(unittest.TestCase):
    def test_fill_empty_text_parts(self):
        msgs = [
            {"role": "user", "content": [{"type": "text", "text": ""},
                                        {"type": "text", "text": "hi"},
                                        {"type": "image_url", "image_url": {}}]},
            {"role": "user", "content": "plain"},
        ]
        orig = copy.deepcopy(msgs)
        out, changed = pf.fill_empty_text_in_messages(msgs)
        self.assertTrue(changed)
        self.assertEqual(out[0]["content"][0]["text"], " ")
        self.assertEqual(out[0]["content"][1]["text"], "hi")
        self.assertEqual(msgs, orig, "input must not be mutated")
        out2, changed2 = pf.fill_empty_text_in_messages(out)
        self.assertFalse(changed2)
        self.assertIs(out2, out)

    def test_duplicate_tool_results_deduped_and_ordered(self):
        msgs = [
            {"role": "assistant", "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "a", "arguments": "{}"}},
                {"id": "call_2", "type": "function", "function": {"name": "b", "arguments": "{}"}},
            ]},
            {"role": "developer", "content": "notice between"},
            {"role": "tool", "tool_call_id": "call_1", "content": "r1"},
            {"role": "tool", "tool_call_id": "call_1", "content": "r1-duplicate"},
            {"role": "tool", "tool_call_id": "call_2", "content": "r2"},
        ]
        orig = copy.deepcopy(msgs)
        out, changed = pf.dedupe_and_order_tool_results(msgs)
        self.assertTrue(changed)
        self.assertEqual([m.get("role") for m in out], ["assistant", "tool", "tool", "developer"])
        self.assertEqual(out[1]["content"], "r1")
        self.assertEqual(out[2]["content"], "r2")
        self.assertEqual(msgs, orig, "input must not be mutated")

    def test_strip_client_only_chat_fields(self):
        body = {"model": "m", "messages": [], "store": False, "prompt_cache_retention": "in_memory"}
        out = pf.strip_client_only_chat_fields(body)
        self.assertNotIn("store", out)
        self.assertNotIn("prompt_cache_retention", out)
        self.assertEqual(out["model"], "m")
        self.assertIn("store", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
