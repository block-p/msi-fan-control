"""Unit tests for the desktop app's optional power-profile helpers."""

import importlib.util
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


app = load_module("msi_fan_control", ROOT / "app" / "msi_fan_control.py")


class PowerProfileHelperTests(unittest.TestCase):
    def test_parse_known_profiles_in_display_order(self):
        reply = {
            "ActiveProfile": "balanced",
            "Profiles": [
                {"Profile": "performance"},
                {"Profile": "power-saver"},
                {"Profile": "balanced"},
                {"Profile": "vendor-custom"},
            ],
        }
        self.assertEqual(
            app.parse_ppd_props(reply),
            {
                "available": True,
                "profiles": ["power-saver", "balanced", "performance"],
                "active": "balanced",
            },
        )

    def test_parse_subset_and_invalid_payloads(self):
        parsed = app.parse_ppd_props({"Profiles": [{"Profile": "balanced"}]})
        self.assertEqual(parsed["profiles"], ["balanced"])
        self.assertIsNone(parsed["active"])
        self.assertIsNone(app.parse_ppd_props({}))
        self.assertIsNone(app.parse_ppd_props(None))
        self.assertIsNone(app.parse_ppd_props({"Profiles": [{"Profile": "other"}]}))

    def test_clean_ppd_error(self):
        self.assertEqual(app.clean_ppd_error(RuntimeError("boom")), "boom")
        self.assertEqual(
            app.clean_ppd_error(None),
            "Power profiles daemon is unavailable.",
        )


if __name__ == "__main__":
    unittest.main()
