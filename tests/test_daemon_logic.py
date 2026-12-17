"""Unit tests for the MSI Fan Control daemon logic (no hardware needed)."""

import copy
import importlib.util
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


daemon = load_module("msi_fan_controld", ROOT / "daemon" / "msi_fan_controld.py")


class CurveValidationTests(unittest.TestCase):
    def setUp(self):
        self.factory = copy.deepcopy(daemon.FACTORY_CURVE)

    def assert_invalid(self, curve, fragment):
        with self.assertRaises(daemon.HardwareError) as ctx:
            daemon.validate_curve(curve)
        self.assertIn(fragment, str(ctx.exception).lower())

    def test_factory_curve_is_valid(self):
        self.assertEqual(daemon.validate_curve(self.factory), self.factory)

    def test_all_presets_are_valid(self):
        ids = [preset["id"] for preset in daemon.PRESETS]
        self.assertEqual(ids, ["quiet", "balanced", "performance", "max"])
        for preset in daemon.PRESETS:
            curve = daemon.validate_curve(preset["curve"])
            self.assertEqual(curve, preset["curve"])
        balanced = daemon.PRESET_BY_ID["balanced"]["curve"]
        self.assertEqual(balanced, daemon.FACTORY_CURVE)

    def test_missing_or_non_integer_values_are_rejected(self):
        self.assert_invalid([], "expected format")
        self.assert_invalid({}, "exactly 6")
        curve = copy.deepcopy(self.factory)
        curve["cpu_speeds"] = curve["cpu_speeds"][:-1]
        self.assert_invalid(curve, "exactly 7")
        curve = copy.deepcopy(self.factory)
        curve["cpu_temps"][0] = True
        self.assert_invalid(curve, "whole numbers")
        curve = copy.deepcopy(self.factory)
        curve["gpu_temps"][2] = 80.5
        self.assert_invalid(curve, "whole numbers")

    def test_temperature_range_and_gap(self):
        for bad_temp in (34, 99):
            curve = copy.deepcopy(self.factory)
            curve["cpu_temps"][0] = bad_temp
            self.assert_invalid(curve, "between 35 and 98")
        curve = copy.deepcopy(self.factory)
        curve["gpu_temps"][1] = curve["gpu_temps"][0] + 1
        self.assert_invalid(curve, "at least 2")

    def test_speed_range_and_monotonicity(self):
        curve = copy.deepcopy(self.factory)
        curve["cpu_speeds"][0] = 19
        self.assert_invalid(curve, "between 20% and 100%")
        curve = copy.deepcopy(self.factory)
        curve["gpu_speeds"][2] = curve["gpu_speeds"][1] - 1
        self.assert_invalid(curve, "must not decrease")

    def test_hottest_zone_must_be_full_speed(self):
        curve = copy.deepcopy(self.factory)
        curve["cpu_speeds"][-1] = 99
        self.assert_invalid(curve, "100% in the hottest zone")

    def test_hot_safety_floors(self):
        curve = copy.deepcopy(self.factory)
        curve["cpu_temps"] = [40, 50, 60, 70, 80, 90]
        curve["cpu_speeds"] = [20, 30, 40, 50, 55, 55, 100]
        self.assert_invalid(curve, "at least 60% from 80")

        curve["cpu_temps"] = [40, 50, 60, 70, 90, 95]
        curve["cpu_speeds"] = [20, 30, 40, 50, 60, 80, 100]
        self.assert_invalid(curve, "at least 85% from 90")

        curve["cpu_speeds"] = [20, 30, 40, 50, 60, 85, 100]
        self.assertEqual(daemon.validate_curve(curve), curve)

    def test_validation_returns_a_fresh_curve(self):
        validated = daemon.validate_curve(self.factory)
        validated["cpu_speeds"][0] = 25
        self.assertEqual(self.factory["cpu_speeds"][0], 45)
        self.assertIsNot(validated, self.factory)
        self.assertEqual(daemon.validate_curve(self.factory)["cpu_speeds"][0], 45)


class FirmwareGateTests(unittest.TestCase):
    class FakeController(daemon.FanController):
        def __init__(self, firmware):
            self._fake_firmware = firmware

        @property
        def firmware(self):
            return self._fake_firmware

    def test_verified_prefix_only(self):
        self.assertTrue(self.FakeController("16S3EMS1.103").curve_verified)
        self.assertTrue(self.FakeController("16S3EMS1.").curve_verified)
        self.assertFalse(self.FakeController("16S3EMS1").curve_verified)
        self.assertFalse(self.FakeController("16S3EMS2.103").curve_verified)
        self.assertFalse(self.FakeController(None).curve_verified)


if __name__ == "__main__":
    unittest.main()
