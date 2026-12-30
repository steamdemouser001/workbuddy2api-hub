"""Custom per-model three-rate pricing (usage/pricing-custom.json).

OpenRouter's model-level price is the top provider's, usually the cheapest,
and its input/cache/output ratios are not the official vendor ratios. A single
markup factor cannot restore three different rates, so a model can be priced
from a runtime custom table instead:

    {"deepseek-v4.1-flash": {"currency": "CNY", "unit": 1000000,
                             "input_cache_hit": 0.02,
                             "input_cache_miss": 1, "output": 4}}

Custom rates win over OpenRouter policies and pricing-markup.json, are
hot-reloaded from the mounted usage directory, and never rewrite history.

    python tests/_test_pricing_custom.py
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import wb_pricing

MODEL = "deepseek-v4.1-flash"
CNY_ENTRY = {
    "currency": "CNY",
    "unit": 1000000,
    "input_cache_hit": 0.02,
    "input_cache_miss": 1,
    "output": 4,
}


def row(model=MODEL, prompt=1000000, cached=0, completion=1000000):
    return {"model": model, "prompt_tokens": prompt, "cached_tokens": cached,
            "completion_tokens": completion, "at": 0}


class CustomPricingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix="wb-pricing-custom-")
        wb_pricing.set_data_dir(self.directory)

    def tearDown(self):
        wb_pricing.set_data_dir(None)
        shutil.rmtree(self.directory, ignore_errors=True)

    def write(self, payload, name="pricing-custom.json"):
        path = os.path.join(self.directory, name)
        with open(path, "w", encoding="utf-8") as fh:
            if isinstance(payload, str):
                fh.write(payload)
            else:
                json.dump(payload, fh, ensure_ascii=False)
        return path

    def test_cny_rates_are_used_verbatim(self):
        self.write({MODEL: CNY_ENTRY})
        cost = wb_pricing.cost_for_row(row(), details=True, enabled=True)
        self.assertTrue(cost["known"])
        self.assertEqual(cost["source"], "custom")
        self.assertAlmostEqual(cost["cny"], 5.0, places=6)   # 1 input + 4 output
        self.assertEqual(cost["currency"], "CNY")
        self.assertEqual(cost["unit"], 1000000)
        self.assertEqual(cost["via"], "custom")
        self.assertIsNone(cost["usd_cny"])
        self.assertEqual(cost["rates"], {"input_cache_hit": 0.02,
                                         "input_cache_miss": 1.0,
                                         "output": 4.0})
        self.assertEqual(cost["markup"], 1.0)

    def test_cache_hit_rate_is_used(self):
        self.write({MODEL: CNY_ENTRY})
        cost = wb_pricing.cost_for_row(
            row(prompt=1000000, cached=1000000, completion=0),
            details=False, enabled=True)
        self.assertAlmostEqual(cost["cny"], 0.02, places=6)

    def test_missing_cache_hit_falls_back_to_miss_rate(self):
        self.write({MODEL: {"input_cache_miss": 1, "output": 4}})
        cost = wb_pricing.cost_for_row(
            row(prompt=1000000, cached=1000000, completion=0),
            details=False, enabled=True)
        self.assertAlmostEqual(cost["cny"], 1.0, places=6)

    def test_custom_wins_over_policy_and_markup(self):
        self.write({MODEL: CNY_ENTRY})
        self.write({MODEL: 10}, name="pricing-markup.json")
        priced = row()
        priced["cost_policy"] = "some-openrouter-policy"
        cost = wb_pricing.cost_for_row(priced, details=True, enabled=True)
        self.assertEqual(cost["source"], "custom")
        self.assertAlmostEqual(cost["cny"], 5.0, places=6)
        self.assertEqual(cost["markup"], 1.0)
        self.assertIsNone(cost["markup_from"])

    def test_usd_custom_rates_convert_at_snapshot_rate(self):
        self.write({"m": {"currency": "USD", "unit": 1000000,
                          "input_cache_miss": 1, "output": 4}})
        cost = wb_pricing.cost_for_row(row(model="m"), details=True, enabled=True)
        self.assertAlmostEqual(cost["cny"], 5.0 * wb_pricing.usd_cny(), places=6)
        self.assertEqual(cost["currency"], "USD")
        self.assertAlmostEqual(cost["usd_cny"], wb_pricing.usd_cny(), places=6)

    def test_file_changes_are_hot_reloaded(self):
        self.write({MODEL: CNY_ENTRY})
        first = wb_pricing.cost_for_row(row(), details=False, enabled=True)
        self.assertAlmostEqual(first["cny"], 5.0, places=6)
        time.sleep(0.05)
        changed = dict(CNY_ENTRY, output=8)
        self.write({MODEL: changed})
        second = wb_pricing.cost_for_row(row(), details=False, enabled=True)
        self.assertAlmostEqual(second["cny"], 9.0, places=6)

    def test_invalid_entries_are_ignored(self):
        self.write({
            "missing-output": {"input_cache_miss": 1},
            "missing-input": {"output": 4},
            "not-a-dict": 5,
            "negative": {"input_cache_miss": -1, "output": 4},
            "ok": {"input_cache_miss": 1, "output": 4},
        })
        custom = wb_pricing.custom_pricing()
        self.assertEqual(sorted(custom), ["ok"])

    def test_corrupt_or_missing_file_falls_back(self):
        self.write("{not json")
        self.assertEqual(wb_pricing.custom_pricing(), {})
        cost = wb_pricing.cost_for_row(row(model="no-such-model"),
                                       details=False, enabled=True)
        self.assertFalse(cost["known"])

    def test_defaults_to_cny_and_million_unit(self):
        self.write({MODEL: {"input_cache_miss": 1, "output": 4}})
        custom = wb_pricing.custom_pricing()[MODEL]
        self.assertEqual(custom["currency"], "CNY")
        self.assertEqual(custom["unit"], 1000000)


if __name__ == "__main__":
    unittest.main()
