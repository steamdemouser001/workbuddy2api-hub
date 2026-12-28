"""device_token_intl and device_token_feeder settings validation/persistence.

Run with: python tests/_test_device_token_settings.py
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_settings


class UpstreamDeviceTokenIntlTests(unittest.TestCase):
    def test_default_is_false(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(wb_settings.upstream_config(directory), {
                "header_timeout_seconds": 120,
                "idle_timeout_seconds": 300,
                "device_token": "",
                "device_token_file": "",
                "device_token_intl": False,
            })

    def test_validation_requires_a_real_boolean(self):
        self.assertEqual(
            wb_settings.validate_upstream_patch({"device_token_intl": True}),
            {"device_token_intl": True})
        self.assertEqual(
            wb_settings.validate_upstream_patch({"device_token_intl": False}),
            {"device_token_intl": False})
        for bad in (1, 0, "true", "false", None, [], {}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                wb_settings.validate_upstream_patch({"device_token_intl": bad})

    def test_round_trip_persists_the_switch(self):
        with tempfile.TemporaryDirectory() as directory:
            wb_settings.set_upstream_config(directory, {"device_token_intl": True})
            self.assertIs(wb_settings.upstream_config(directory)["device_token_intl"], True)
            with open(wb_settings.settings_path(directory), encoding="utf-8") as fh:
                stored = json.load(fh)
            self.assertIs(stored["upstream"]["device_token_intl"], True)

            wb_settings.set_upstream_config(directory, {"device_token_intl": False})
            self.assertIs(wb_settings.upstream_config(directory)["device_token_intl"], False)
            # A partial save that does not mention the switch keeps its value.
            wb_settings.set_upstream_config(directory, {"device_token_intl": True})
            wb_settings.set_upstream_config(directory, {"idle_timeout_seconds": 600})
            self.assertIs(wb_settings.upstream_config(directory)["device_token_intl"], True)

    def test_corrupt_stored_value_falls_back_to_false(self):
        with tempfile.TemporaryDirectory() as directory:
            with open(wb_settings.settings_path(directory), "w", encoding="utf-8") as fh:
                json.dump({"upstream": {"device_token_intl": "yes"}}, fh)
            self.assertIs(wb_settings.upstream_config(directory)["device_token_intl"], False)
        with tempfile.TemporaryDirectory() as directory:
            with open(wb_settings.settings_path(directory), "w", encoding="utf-8") as fh:
                json.dump({"upstream": {"device_token_intl": 1}}, fh)
            self.assertIs(wb_settings.upstream_config(directory)["device_token_intl"], False)


class DeviceTokenFeederSettingsTests(unittest.TestCase):
    EXPECTED_DEFAULTS = {
        "enabled": False,
        "interval_seconds": 240,
        "ttl_seconds": 900,
        "sdk_dir": "",
        "client": "workbuddy",
    }

    def test_defaults_when_unset(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(wb_settings.device_token_feeder_config(directory),
                             self.EXPECTED_DEFAULTS)

    def test_validation_rejects_bad_shapes_and_values(self):
        for bad in (
            "nope",
            [],
            None,
            {"unknown": 1},
            {"enabled": "yes"},
            {"enabled": 1},
            {"interval_seconds": True},
            {"interval_seconds": "240"},
            {"interval_seconds": 59},
            {"interval_seconds": 1801},
            {"ttl_seconds": True},
            {"ttl_seconds": "900"},
            {"ttl_seconds": 119},
            {"ttl_seconds": 86401},
            {"sdk_dir": 123},
            {"client": 123},
            {"client": "invalid"},
        ):
            with self.assertRaises(ValueError, msg=repr(bad)):
                wb_settings.validate_device_token_feeder_patch(bad)

    def test_validation_accepts_boundaries_and_normalizes(self):
        self.assertEqual(
            wb_settings.validate_device_token_feeder_patch({
                "enabled": True,
                "interval_seconds": 60,
                "ttl_seconds": 120,
                "sdk_dir": "  C:/sdk  ",
                "client": "CLI",
            }),
            {"enabled": True, "interval_seconds": 60, "ttl_seconds": 120,
             "sdk_dir": "C:/sdk", "client": "cli"})
        self.assertEqual(
            wb_settings.validate_device_token_feeder_patch({
                "interval_seconds": 1800, "ttl_seconds": 86400,
                "client": "VSCode",
            }),
            {"interval_seconds": 1800, "ttl_seconds": 86400, "client": "vscode"})
        self.assertEqual(wb_settings.validate_device_token_feeder_patch({}), {})

    def test_save_merges_patch_and_persists(self):
        with tempfile.TemporaryDirectory() as directory:
            saved = wb_settings.set_device_token_feeder_config(directory, {
                "enabled": True,
                "interval_seconds": 180,
                "ttl_seconds": 600,
                "sdk_dir": " C:/sdk ",
                "client": "CLI",
            })
            self.assertEqual(saved, {
                "enabled": True,
                "interval_seconds": 180,
                "ttl_seconds": 600,
                "sdk_dir": "C:/sdk",
                "client": "cli",
            })
            self.assertEqual(wb_settings.device_token_feeder_config(directory), saved)
            with open(wb_settings.settings_path(directory), encoding="utf-8") as fh:
                stored = json.load(fh)
            self.assertEqual(stored["device_token_feeder"], saved)

            # A later partial patch keeps the other saved fields.
            partial = wb_settings.set_device_token_feeder_config(
                directory, {"ttl_seconds": 1200})
            self.assertEqual(partial, {
                "enabled": True,
                "interval_seconds": 180,
                "ttl_seconds": 1200,
                "sdk_dir": "C:/sdk",
                "client": "cli",
            })

    def test_invalid_patch_does_not_overwrite_saved_config(self):
        with tempfile.TemporaryDirectory() as directory:
            wb_settings.set_device_token_feeder_config(directory, {"enabled": True})
            with self.assertRaises(ValueError):
                wb_settings.set_device_token_feeder_config(
                    directory, {"interval_seconds": 5})
            self.assertIs(wb_settings.device_token_feeder_config(directory)["enabled"], True)
            self.assertEqual(
                wb_settings.device_token_feeder_config(directory)["interval_seconds"], 240)

    def test_corrupt_stored_values_fall_back_per_field(self):
        with tempfile.TemporaryDirectory() as directory:
            with open(wb_settings.settings_path(directory), "w", encoding="utf-8") as fh:
                json.dump({"device_token_feeder": {
                    "enabled": "yes",
                    "interval_seconds": 30,
                    "ttl_seconds": 90000,
                    "sdk_dir": 123,
                    "client": "bad",
                }}, fh)
            self.assertEqual(wb_settings.device_token_feeder_config(directory),
                             self.EXPECTED_DEFAULTS)

        with tempfile.TemporaryDirectory() as directory:
            with open(wb_settings.settings_path(directory), "w", encoding="utf-8") as fh:
                json.dump({"device_token_feeder": {
                    "enabled": True,
                    "interval_seconds": 30,
                    "ttl_seconds": 600,
                    "sdk_dir": "  C:/sdk  ",
                    "client": "WORKBUDDY",
                }}, fh)
            self.assertEqual(wb_settings.device_token_feeder_config(directory), {
                "enabled": True,
                "interval_seconds": 240,
                "ttl_seconds": 600,
                "sdk_dir": "C:/sdk",
                "client": "workbuddy",
            })

        with tempfile.TemporaryDirectory() as directory:
            with open(wb_settings.settings_path(directory), "w", encoding="utf-8") as fh:
                json.dump({"device_token_feeder": ["not", "an", "object"]}, fh)
            self.assertEqual(wb_settings.device_token_feeder_config(directory),
                             self.EXPECTED_DEFAULTS)


if __name__ == "__main__":
    unittest.main()
