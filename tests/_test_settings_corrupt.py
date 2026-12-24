"""settings.json corruption protection and new check-in settings save route."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-settings-corrupt-")

import wb_proxy  # noqa: E402
import wb_settings  # noqa: E402


class FakeHandler(object):
    def __init__(self, payload=None):
        self.payload = payload if payload is not None else {}

    def _payload_or_error(self):
        return self.payload

    def _json(self, status, body):
        return status, body

    def _error(self, status, message, type_="invalid_request_error"):
        return status, {"error": {"message": message, "type": type_}}

    def _handle_settings_save(self):
        return wb_proxy.Handler._handle_settings_save(self)

    def _apply_settings_save(self, payload):
        return wb_proxy.Handler._apply_settings_save(self, payload)


class SettingsCorruptTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(prefix="wb-settings-corrupt-case-")
        self.addCleanup(self.dir.cleanup)
        self.old_dir = wb_proxy.ACCOUNTS_DIR
        wb_proxy.ACCOUNTS_DIR = self.dir.name
        self.addCleanup(setattr, wb_proxy, "ACCOUNTS_DIR", self.old_dir)

    def corrupt(self, text="{broken json"):
        path = wb_settings.settings_path(self.dir.name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def test_corrupt_file_is_detected_and_backed_up(self):
        path = self.corrupt()
        err = wb_settings.settings_load_error(self.dir.name)
        self.assertIsNotNone(err)
        self.assertIn("error", err)
        self.assertTrue(err.get("backup"))
        self.assertTrue(os.path.exists(err["backup"]))
        with open(err["backup"], encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "{broken json")
        # load itself stays non-raising so background callers keep working with {}.
        self.assertEqual(wb_settings.load(self.dir.name), {})

    def test_corrupt_blocks_save_and_password_fallback(self):
        self.corrupt()
        with self.assertRaises(wb_settings.SettingsCorrupt):
            wb_settings.save(self.dir.name, {"ok": True})
        with self.assertRaises(wb_settings.SettingsCorrupt):
            wb_settings.verify_panel_password(self.dir.name, "admin")
        self.assertFalse(wb_settings.panel_password_is_default(self.dir.name))

    def test_settings_save_route_returns_409_on_corrupt(self):
        self.corrupt()
        status, body = FakeHandler({})._handle_settings_save()
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["type"], "settings_corrupt")
        self.assertIn("settings.json", body["error"]["message"])

    def test_bom_settings_are_read_and_bak_is_written(self):
        path = wb_settings.settings_path(self.dir.name)
        with open(path, "w", encoding="utf-8-sig") as fh:
            json.dump({"daily_chat_budget": 777}, fh)
        self.assertEqual(wb_settings.daily_chat_budget(self.dir.name), 777)
        wb_settings.set_intl_checkin_enabled(self.dir.name, False)
        self.assertTrue(os.path.exists(path + ".bak"))
        with open(path, encoding="utf-8") as fh:
            stored = json.load(fh)
        self.assertIs(stored.get("intl_checkin_enabled"), False)

    def test_settings_view_exposes_parse_error_and_new_keys(self):
        self.corrupt()
        view = wb_proxy.runtime_settings_view()
        self.assertIsNotNone(view.get("settings_parse_error"))
        self.assertIn("intl_checkin_enabled", view)
        self.assertIn("intl_daily_chat_enabled", view)
        self.assertIn("checkin_delay_min", view)
        self.assertIn("checkin_delay_max", view)
        self.assertIn("checkin_jitter_minutes", view)


class CheckinSettingsSaveTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(prefix="wb-checkin-settings-")
        self.addCleanup(self.dir.cleanup)
        self.old_dir = wb_proxy.ACCOUNTS_DIR
        wb_proxy.ACCOUNTS_DIR = self.dir.name
        self.addCleanup(setattr, wb_proxy, "ACCOUNTS_DIR", self.old_dir)

    def save(self, payload):
        return FakeHandler(payload)._handle_settings_save()

    def test_save_controls_round_trip(self):
        status, body = self.save({
            "intl_checkin_enabled": False,
            "intl_daily_chat_enabled": True,
            "checkin_delay_min": 1.5,
            "checkin_delay_max": 4,
            "checkin_jitter_minutes": 15,
        })
        self.assertEqual(status, 200, body)
        self.assertIs(body["intl_checkin_enabled"], False)
        self.assertIs(body["intl_daily_chat_enabled"], True)
        self.assertEqual((body["checkin_delay_min"], body["checkin_delay_max"]),
                         (1.5, 4.0))
        self.assertEqual(body["checkin_jitter_minutes"], 15)
        self.assertFalse(wb_settings.intl_checkin_enabled(self.dir.name))
        self.assertTrue(wb_settings.intl_daily_chat_enabled(self.dir.name))
        self.assertEqual(wb_settings.checkin_delay_range(self.dir.name), (1.5, 4.0))
        self.assertEqual(wb_settings.checkin_jitter_minutes(self.dir.name), 15)

    def test_invalid_values_are_rejected(self):
        bad_payloads = (
            {"intl_checkin_enabled": "yes"},
            {"intl_daily_chat_enabled": 1},
            {"checkin_delay_min": -1},
            {"checkin_delay_max": 99},
            {"checkin_delay_min": 5, "checkin_delay_max": 2},
            {"checkin_jitter_minutes": -1},
            {"checkin_jitter_minutes": 500},
        )
        for payload in bad_payloads:
            status, _body = self.save(payload)
            self.assertEqual(status, 400, payload)


if __name__ == "__main__":
    unittest.main(verbosity=2)
