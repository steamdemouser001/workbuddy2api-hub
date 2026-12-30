"""models.dev 取价与 apihz 汇率解析的单元测试（无网络）。

钉住：官方 provider 优先、无官方时众数回退（排除免费 0 价）、
cost 字段 → 三档每百万价、context tiers → 条件档位、
apihz 汇率响应解析与运行期汇率缓存回退。
"""
import json
import os
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TMP = tempfile.mkdtemp(prefix="wb-pricing-modelsdev-")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "accounts")
os.environ["WB_PROXY_USAGE_DIR"] = _TMP
os.makedirs(os.environ["ACCOUNTS_DIR"], exist_ok=True)

import wb_pricing


class ModelsDevCatalogTests(unittest.TestCase):
    def test_vendor_provider_wins_over_cheaper_aggregator(self):
        doc = {
            "deepseek": {"models": {"deepseek-v4-pro": {
                "cost": {"input": 0.66, "output": 1.98, "cache_read": 0.022}}}},
            "cheap": {"models": {"deepseek-v4-pro": {
                "cost": {"input": 0.1, "output": 0.2}}}},
        }
        catalog = wb_pricing.build_modelsdev_catalog(doc)
        entry = catalog["deepseek/deepseek-v4-pro"]
        self.assertAlmostEqual(entry["prompt"], 0.66e-6)
        self.assertAlmostEqual(entry["completion"], 1.98e-6)
        self.assertAlmostEqual(entry["input_cache_read"], 0.022e-6)
        self.assertNotIn("cheap/deepseek-v4-pro", catalog)

    def test_no_vendor_falls_back_to_mode_and_skips_free(self):
        doc = {
            "a": {"models": {"foo": {"cost": {"input": 1, "output": 2}}}},
            "b": {"models": {"foo": {"cost": {"input": 1, "output": 2}}}},
            "c": {"models": {"foo": {"cost": {"input": 9, "output": 9}}}},
            "free": {"models": {"bar": {"cost": {"input": 0, "output": 0}}}},
            "x": {"models": {"bar": {"cost": {"input": 1, "output": 2,
                                              "cache_read": 0.1}}}},
        }
        catalog = wb_pricing.build_modelsdev_catalog(doc)
        # Two providers agree on (1, 2); the single (9, 9) loses the vote.
        self.assertIn("a/foo", catalog)
        self.assertNotIn("c/foo", catalog)
        # A 0/0 free entry is ignored, so the paid entry is the only one left.
        self.assertIn("x/bar", catalog)
        self.assertNotIn("free/bar", catalog)

    def test_bad_cost_entries_are_skipped(self):
        doc = {
            "p": {"models": {
                "no-cost": {"cost": None},
                "missing-output": {"cost": {"input": 1}},
                "negative": {"cost": {"input": -1, "output": 2}},
                "nan": {"cost": {"input": "nan", "output": 2}},
            }},
        }
        self.assertEqual(wb_pricing.build_modelsdev_catalog(doc), {})

    def test_tiers_become_sorted_length_bands(self):
        doc = {"p": {"models": {"m": {"cost": {
            "input": 1, "output": 2, "cache_read": 0.1,
            "tiers": [
                {"input": 2, "output": 4, "cache_read": 0.2,
                 "tier": {"type": "context", "size": 200000}},
                {"input": 1.5, "output": 3,
                 "tier": {"type": "context", "size": 100000}},
            ],
        }}}}}
        entry = wb_pricing.build_modelsdev_catalog(doc)["p/m"]
        bands = wb_pricing.bands_from_overrides(entry)
        self.assertEqual([b["min_prompt_tokens"] for b in bands],
                         [100000, 200000])
        self.assertEqual(bands[0]["flat"]["input_cache_miss"], 1.5)
        self.assertEqual(bands[1]["flat"]["output"], 4.0)
        self.assertEqual(bands[0]["flat"]["input_cache_hit"], None)

    def test_context_over_200k_is_used_only_without_tiers(self):
        doc = {"p": {"models": {
            "legacy": {"cost": {
                "input": 1, "output": 2,
                "context_over_200k": {"input": 3, "output": 6}}},
            "tiered": {"cost": {
                "input": 1, "output": 2,
                "context_over_200k": {"input": 3, "output": 6},
                "tiers": [{"input": 4, "output": 8,
                           "tier": {"type": "context", "size": 128000}}]}},
        }}}
        catalog = wb_pricing.build_modelsdev_catalog(doc)
        legacy = wb_pricing.bands_from_overrides(catalog["p/legacy"])
        self.assertEqual(len(legacy), 1)
        self.assertEqual(legacy[0]["min_prompt_tokens"], 200000)
        self.assertEqual(legacy[0]["flat"]["input_cache_miss"], 3.0)
        tiered = wb_pricing.bands_from_overrides(catalog["p/tiered"])
        self.assertEqual(len(tiered), 1)
        self.assertEqual(tiered[0]["min_prompt_tokens"], 128000)


class ModelsDevFetchTests(unittest.TestCase):
    def setUp(self):
        self._cache = dict(wb_pricing._MODELSDEV_CACHE)
        wb_pricing._MODELSDEV_CACHE.update({"etag": None, "models": None})

    def tearDown(self):
        wb_pricing._MODELSDEV_CACHE.update(self._cache)

    def test_etag_304_reuses_the_cached_catalog(self):
        doc = {"deepseek": {"models": {"m": {"cost": {
            "input": 1, "output": 2}}}}}
        body = json.dumps(doc).encode("utf-8")

        class Resp(object):
            headers = {"ETag": '"abc"'}

            def read(self, *args):
                return body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req.headers.get("If-none-match")
                        or req.headers.get("If-None-Match"))
            if len(seen) == 1:
                return Resp()
            raise urllib.error.HTTPError(req.full_url, 304, "Not Modified",
                                         {}, None)

        original = wb_pricing.urllib.request.urlopen
        wb_pricing.urllib.request.urlopen = fake_urlopen
        try:
            first = wb_pricing.fetch_modelsdev()
            second = wb_pricing.fetch_modelsdev()
        finally:
            wb_pricing.urllib.request.urlopen = original
        self.assertIn("deepseek/m", first)
        self.assertEqual(first, second)
        self.assertIsNone(seen[0])
        self.assertEqual(seen[1], '"abc"')


class ExchangeRateTests(unittest.TestCase):
    def test_parse_standard_response(self):
        self.assertEqual(
            wb_pricing.parse_usd_cny(
                {"code": 200, "rate": "6.6822", "result": 66.822,
                 "money": "10"}),
            6.6822)

    def test_parse_falls_back_to_result_over_money(self):
        self.assertEqual(
            wb_pricing.parse_usd_cny({"code": 200, "result": 66.8,
                                      "money": "10"}),
            6.68)

    def test_parse_rejects_bad_payloads(self):
        for payload in (None, {}, {"code": 400, "rate": "6.6"},
                        {"code": 200, "rate": "0"},
                        {"code": 200, "rate": "abc"}, []):
            self.assertIsNone(wb_pricing.parse_usd_cny(payload), payload)

    def test_runtime_rate_is_saved_and_preferred(self):
        previous = wb_pricing.data_dir()
        temp = tempfile.mkdtemp(prefix="wb-pricing-fx-")
        wb_pricing.set_data_dir(temp)
        try:
            wb_pricing._fx_cache.update({"key": None, "data": None})
            self.assertTrue(wb_pricing.save_usd_cny(6.5))
            self.assertTrue(os.path.isfile(wb_pricing.fx_path()))
            self.assertEqual(wb_pricing.usd_cny(), 6.5)
            # A cached rate survives a fresh module-level cache (restart).
            wb_pricing._fx_cache.update({"key": None, "data": None})
            self.assertEqual(wb_pricing.usd_cny(), 6.5)
            # An invalid rate never overwrites the good one.
            self.assertFalse(wb_pricing.save_usd_cny(0))
            self.assertEqual(wb_pricing.usd_cny(), 6.5)
        finally:
            wb_pricing.set_data_dir(previous)


if __name__ == "__main__":
    unittest.main()
