# -*- coding: utf-8 -*-
"""Tests for wb_rescue.py (pure logic + fake response stream, no network)."""

import io
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import wb_prompt
import wb_rescue as wr


class FakeHTTPResp(io.BytesIO):
    def __init__(self, data, status=200):
        super().__init__(data)
        self.status = status
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


class TestChannelDetection(unittest.TestCase):
    def test_is_channel_rejection(self):
        self.assertTrue(wr.is_channel_rejection(400, '{"code":11-128,"msg":"x"}'))
        self.assertTrue(wr.is_channel_rejection(400, '{"code":"11-128","msg":"x"}'))
        self.assertTrue(wr.is_channel_rejection(403, '{"code":11128}'))
        self.assertTrue(wr.is_channel_rejection(
            400, '{"msg":"Illegal API invocation from an unapproved channel"}'))
        self.assertFalse(wr.is_channel_rejection(429, '{"code":11-128}'))
        self.assertFalse(wr.is_channel_rejection(400, "print('11-128') normal text"))
        self.assertFalse(wr.is_channel_rejection(400, '{"code":11129}'))

    def test_prefetch_and_wrap_stream(self):
        body = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'
        raw = FakeHTTPResp(body)
        wrapped, ok = wr.peek_non_channel_response(raw, is_stream=True)
        self.assertTrue(ok)
        # readline roundtrip must return exact original lines without loss/dup
        lines = list(wrapped)
        self.assertEqual(b"".join(lines), body)

    def test_prefetch_detects_stream_embedded_11_128(self):
        body = b'data: {"code":11-128,"msg":"Illegal API invocation"}\n\n'
        wrapped, ok = wr.peek_non_channel_response(FakeHTTPResp(body), is_stream=True)
        self.assertFalse(ok)
        # caller closing wrapper must close underlying without leaking
        with wrapped:
            pass


class TestRescueStages(unittest.TestCase):
    def test_stage1_folds_system_into_first_user(self):
        body = {
            "model": "deepseek-v4-flash",
            "messages": [
                {"role": "system", "content": "CLIENT_SYSTEM_FINGERPRINT"},
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "hi"},
            ],
            "tools": [{"type": "function", "function": {"name": "f", "description": "d" * 500}}],
        }
        out = wr.apply_rescue_stage(body, 1)
        sys_msgs = [m for m in out["messages"] if m["role"] == "system"]
        self.assertEqual(len(sys_msgs), 1)
        self.assertEqual(sys_msgs[0]["content"], wb_prompt.DEGRADED_PROMPT)
        users = [m for m in out["messages"] if m["role"] == "user"]
        self.assertIn("CLIENT_SYSTEM_FINGERPRINT", users[0]["content"])
        self.assertIn("hello", users[0]["content"])
        self.assertEqual(body["messages"][0]["role"], "system")  # unmodified

    def test_stage2_strips_system_and_stage3_compacts_tools(self):
        body = {
            "messages": [
                {"role": "system", "content": "SYS"},
                {"role": "user", "content": "q"},
            ],
            "tools": [{"type": "function", "function": {"name": "f", "description": "d" * 500}}],
        }
        s2 = wr.apply_rescue_stage(body, 2)
        self.assertEqual(len([m for m in s2["messages"] if m["role"] == "system"]), 1)
        self.assertNotIn("SYS", str(s2["messages"]))
        self.assertEqual(len(s2["tools"][0]["function"]["description"]), 500)

        s3 = wr.apply_rescue_stage(body, 3)
        self.assertLessEqual(len(s3["tools"][0]["function"]["description"]), 120)


class TestMemoryCache(unittest.TestCase):
    def test_memory_ttl_lru_and_invalidate(self):
        mem = wr.ContentRescueMemory(ttl=100, max_entries=2)
        self.assertTrue(mem.is_empty())
        self.assertEqual(mem.get("missing"), 0)
        self.assertTrue(mem.remember("k1", 1, now=100.0))
        self.assertTrue(mem.remember("k2", 2, now=101.0))
        self.assertFalse(mem.is_empty())
        # k3 evicts oldest (k1)
        self.assertTrue(mem.remember("k3", 3, now=102.0))
        self.assertEqual(mem.get("k1", now=103.0), 0)
        self.assertEqual(mem.get("k3", now=103.0), 3)
        # ttl expiry
        self.assertEqual(mem.get("k2", now=201.0), 0)
        # invalidate
        self.assertTrue(mem.invalidate("k3"))
        self.assertFalse(mem.invalidate("k3"))
        self.assertEqual(mem.stats()["entries"], 0)

    def test_rescue_key_ignores_non_system_differences(self):
        m1 = [{"role": "system", "content": "S"}, {"role": "user", "content": "u1"}]
        m2 = [{"role": "system", "content": "S"}, {"role": "user", "content": "u2"}]
        self.assertEqual(wr.rescue_key("cn", "m", "passthrough", m1, None),
                         wr.rescue_key("cn", "m", "passthrough", m2, None))
        m3 = [{"role": "system", "content": "DIFF"}, {"role": "user", "content": "u1"}]
        self.assertNotEqual(wr.rescue_key("cn", "m", "passthrough", m1, None),
                            wr.rescue_key("cn", "m", "passthrough", m3, None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
