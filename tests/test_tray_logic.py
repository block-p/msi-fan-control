"""Unit tests for the cross-desktop StatusNotifierItem/DBusMenu tray."""

import importlib.util
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tray = load_module("msi_fan_tray", ROOT / "tray" / "msi_fan_tray.py")


def performance_curve():
    return {
        "cpu_temps": [50, 58, 65, 70, 90, 95],
        "gpu_temps": [50, 60, 70, 82, 90, 93],
        "cpu_speeds": [55, 65, 75, 85, 95, 100, 100],
        "gpu_speeds": [55, 65, 75, 85, 95, 100, 100],
    }


def make_state(**overrides):
    state = {
        "ok": True,
        "mode": "auto",
        "cooler_boost": False,
        "readings": {"cpu_temp": 56, "cpu_rpm": 5100, "gpu_temp": 0, "gpu_rpm": 0},
        "presets": [
            {"id": "quiet", "curve": {}},
            {"id": "balanced", "curve": {}},
            {"id": "performance", "curve": performance_curve()},
            {"id": "max", "curve": {}},
        ],
        "curve": performance_curve(),
        "errors": [],
    }
    state.update(overrides)
    return state


def plain(props):
    return {key: value.unpack() for key, value in props.items()}


class MenuPropertyTests(unittest.TestCase):
    def test_auto_status_and_toggles(self):
        props = tray.build_menu_properties(make_state())
        self.assertEqual(props[tray.ID_STATUS]["label"].unpack(), "Auto \u00b7 56 \u00b0C \u00b7 5100 RPM")
        self.assertFalse(props[tray.ID_STATUS]["enabled"].unpack())
        self.assertEqual(props[tray.ID_MODE_AUTO]["toggle-state"].unpack(), 1)
        self.assertEqual(props[tray.ID_MODE_SILENT]["toggle-state"].unpack(), 0)
        self.assertEqual(props[tray.ID_MODE_CUSTOM]["toggle-state"].unpack(), 0)
        self.assertEqual(props[tray.ID_COOLER_BOOST]["toggle-state"].unpack(), 0)
        for item_id in tray.MODE_ITEMS:
            self.assertTrue(props[item_id]["enabled"].unpack())
        self.assertTrue(props[tray.ID_OPEN_APP]["enabled"].unpack())
        self.assertTrue(props[tray.ID_QUIT]["enabled"].unpack())

    def test_cooler_boost_takes_over_status_line(self):
        props = tray.build_menu_properties(make_state(mode="silent", cooler_boost=True))
        self.assertEqual(
            props[tray.ID_STATUS]["label"].unpack(),
            "Cooler Boost \u00b7 56 \u00b0C \u00b7 5100 RPM",
        )
        self.assertEqual(props[tray.ID_MODE_SILENT]["toggle-state"].unpack(), 1)
        self.assertEqual(props[tray.ID_COOLER_BOOST]["toggle-state"].unpack(), 1)

    def test_custom_mode_highlights_matching_preset(self):
        props = tray.build_menu_properties(make_state(mode="custom"))
        self.assertEqual(props[tray.ID_MODE_CUSTOM]["toggle-state"].unpack(), 1)
        self.assertEqual(props[tray.ID_PRESET_PERFORMANCE]["toggle-state"].unpack(), 1)
        self.assertEqual(props[tray.ID_PRESET_QUIET]["toggle-state"].unpack(), 0)

    def test_non_custom_mode_never_highlights_presets(self):
        props = tray.build_menu_properties(make_state(mode="auto"))
        for item_id in tray.PRESET_ITEMS:
            self.assertEqual(props[item_id]["toggle-state"].unpack(), 0)

    def test_unavailable_helper_disables_actions_but_keeps_app_and_quit(self):
        props = tray.build_menu_properties(None, "The fan helper service is not installed.")
        self.assertEqual(
            props[tray.ID_STATUS]["label"].unpack(),
            "The fan helper service is not installed.",
        )
        for item_id in list(tray.MODE_ITEMS) + list(tray.PRESET_ITEMS) + [
            tray.ID_COOLER_BOOST,
            tray.ID_RESTORE,
        ]:
            self.assertFalse(props[item_id]["enabled"].unpack(), item_id)
        self.assertTrue(props[tray.ID_OPEN_APP]["enabled"].unpack())
        self.assertTrue(props[tray.ID_QUIT]["enabled"].unpack())

    def test_driver_error_state_is_treated_as_unavailable(self):
        state = {"ok": False, "errors": ["The msi-ec kernel driver is not loaded."]}
        props = tray.build_menu_properties(state)
        self.assertEqual(
            props[tray.ID_STATUS]["label"].unpack(),
            "The msi-ec kernel driver is not loaded.",
        )
        self.assertFalse(props[tray.ID_MODE_AUTO]["enabled"].unpack())
        summary = tray.status_summary(state)
        self.assertEqual(summary, "The msi-ec kernel driver is not loaded.")

    def test_long_errors_are_shortened_for_the_menu(self):
        error = "x" * 100
        props = tray.build_menu_properties(None, error)
        label = props[tray.ID_STATUS]["label"].unpack()
        self.assertLessEqual(len(label), 72)
        self.assertTrue(label.endswith("\u2026"))

    def test_separators_and_root(self):
        props = tray.build_menu_properties(make_state())
        self.assertEqual(props[tray.ID_ROOT]["children-display"].unpack(), "submenu")
        for item_id in tray.SEPARATOR_IDS:
            self.assertEqual(props[item_id]["type"].unpack(), "separator")

    def test_sni_properties(self):
        props = tray.build_sni_properties(make_state())
        self.assertEqual(props["Category"].unpack(), "ApplicationStatus")
        self.assertEqual(props["Id"].unpack(), "msi-fan-control")
        self.assertEqual(props["Menu"].unpack(), "/MenuBar")
        self.assertEqual(props["IconName"].unpack(), "org.msifancontrol.App")
        self.assertTrue(props["ItemIsMenu"].unpack())
        tooltip = props["ToolTip"]
        self.assertEqual(tooltip.get_type_string(), "(sa(iiay)ss)")
        self.assertEqual(tooltip.unpack()[2], "MSI Fan Control")
        self.assertIn("Auto", tooltip.unpack()[3])


class PowerProfileTests(unittest.TestCase):
    def ppd_reply(self):
        return {
            "ActiveProfile": "balanced",
            "Profiles": [
                {"Profile": "power-saver", "Driver": "intel_pstate"},
                {"Profile": "balanced", "Driver": "intel_pstate"},
                {"Profile": "performance", "Driver": "intel_pstate"},
                {"Profile": "vendor-unknown", "Driver": "vendor"},
            ],
        }

    def test_parse_power_profiles_orders_known_profiles(self):
        parsed = tray.parse_power_profiles(self.ppd_reply())
        self.assertEqual(
            parsed,
            {
                "available": True,
                "profiles": ["power-saver", "balanced", "performance"],
                "active": "balanced",
            },
        )

    def test_parse_power_profiles_handles_subset_and_missing_active(self):
        parsed = tray.parse_power_profiles(
            {"Profiles": [{"Profile": "performance"}, {"Profile": "balanced"}]}
        )
        self.assertEqual(parsed["profiles"], ["balanced", "performance"])
        self.assertIsNone(parsed["active"])
        self.assertIsNone(tray.parse_power_profiles(None))
        self.assertIsNone(tray.parse_power_profiles({}))
        self.assertIsNone(tray.parse_power_profiles({"Profiles": []}))

    def test_power_items_are_hidden_without_ppd(self):
        props = tray.build_menu_properties(make_state())
        self.assertFalse(props[tray.ID_POWER_HEADER]["visible"].unpack())
        self.assertFalse(props[tray.ID_SEP_POWER]["visible"].unpack())
        for item_id in tray.POWER_ITEMS:
            self.assertFalse(props[item_id]["visible"].unpack())
            self.assertFalse(props[item_id]["enabled"].unpack())

    def test_power_items_follow_active_profile_and_disable_actions_when_offline(self):
        power = tray.parse_power_profiles(self.ppd_reply())
        props = tray.build_menu_properties(None, "The fan helper service is not installed.", power)
        self.assertTrue(props[tray.ID_POWER_HEADER]["visible"].unpack())
        self.assertFalse(props[tray.ID_POWER_HEADER]["enabled"].unpack())
        self.assertTrue(props[tray.ID_SEP_POWER]["visible"].unpack())
        for item_id in tray.POWER_ITEMS:
            self.assertTrue(props[item_id]["visible"].unpack())
            self.assertTrue(props[item_id]["enabled"].unpack())
        self.assertEqual(props[tray.ID_POWER_SAVER]["toggle-state"].unpack(), 0)
        self.assertEqual(props[tray.ID_POWER_BALANCED]["toggle-state"].unpack(), 1)
        self.assertEqual(props[tray.ID_POWER_PERFORMANCE]["toggle-state"].unpack(), 0)

    def test_unsupported_power_profile_is_hidden(self):
        power = tray.parse_power_profiles({"Profiles": [{"Profile": "balanced"}]})
        props = tray.build_menu_properties(make_state(), None, power)
        self.assertFalse(props[tray.ID_POWER_SAVER]["visible"].unpack())
        self.assertFalse(props[tray.ID_POWER_SAVER]["enabled"].unpack())
        self.assertTrue(props[tray.ID_POWER_BALANCED]["visible"].unpack())
        self.assertTrue(props[tray.ID_POWER_BALANCED]["enabled"].unpack())
        self.assertFalse(props[tray.ID_POWER_PERFORMANCE]["visible"].unpack())


class LayoutTests(unittest.TestCase):
    def test_layout_contains_every_menu_item(self):
        service = tray.TrayService()
        service.props = tray.build_menu_properties(make_state())
        root = service._layout_variant(tray.ID_ROOT, -1, [])
        unpacked = root.unpack()
        self.assertEqual(unpacked[0], tray.ID_ROOT)
        children = unpacked[2]
        self.assertEqual([child[0] for child in children], tray.MENU_ORDER)
        labels = {child[0]: child[1].get("label") for child in children}
        self.assertEqual(labels[tray.ID_MODE_SILENT], "Silent")
        self.assertEqual(labels[tray.ID_OPEN_APP], "Open Fan Control")

    def test_property_filter_and_depth(self):
        service = tray.TrayService()
        service.props = tray.build_menu_properties(make_state())
        shallow = service._layout_variant(tray.ID_ROOT, 0, ["label"]).unpack()
        self.assertEqual(shallow[2], [])
        filtered = service._layout_variant(tray.ID_ROOT, 1, ["label"]).unpack()
        first_child = filtered[2][0]
        self.assertEqual(set(first_child[1].keys()), {"label"})
        self.assertEqual(first_child[2], [])

    def test_property_diff_detects_changes(self):
        old = tray.build_menu_properties(make_state())
        new = tray.build_menu_properties(make_state(mode="silent"))
        changed = tray.TrayService._diff_props(old, new)
        changed_ids = {item_id for item_id, _ in changed}
        self.assertIn(tray.ID_STATUS, changed_ids)
        self.assertIn(tray.ID_MODE_AUTO, changed_ids)
        self.assertIn(tray.ID_MODE_SILENT, changed_ids)
        self.assertEqual(tray.TrayService._diff_props(old, old), [])


if __name__ == "__main__":
    unittest.main()
