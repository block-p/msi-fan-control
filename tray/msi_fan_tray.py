#!/usr/bin/env python3
"""Cross-desktop tray indicator for MSI Fan Control.

Implements the freedesktop StatusNotifierItem (SNI) and DBusMenu protocols
using only Python 3, PyGObject and GLib.  It works with any SNI host, for
example KDE Plasma, XFCE's Status Tray plugin, Cinnamon, MATE, LXQt, Budgie,
Deepin, Waybar/Polybar trays, and GNOME Shell with the AppIndicator extension.

Run it once per desktop session (the installer adds an XDG autostart entry):

    msi-fan-tray
"""

import argparse
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile

try:
    import gi

    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import Gio, GLib  # noqa: E402
except (ImportError, ValueError) as exc:  # pragma: no cover - dependency guard
    sys.stderr.write(
        "msi-fan-tray requires Python 3 and PyGObject (Gio/GLib): %s\n" % exc
    )
    sys.exit(1)

VERSION = "1.0.0"

DAEMON_BUS_NAME = "org.msifancontrol.Daemon"
DAEMON_OBJECT_PATH = "/org/msifancontrol/Daemon"
DAEMON_INTERFACE = "org.msifancontrol.Daemon1"
DAEMON_ERROR_INTERFACE = "org.msifancontrol.Daemon1.Error.Failed"

APP_ID = "org.msifancontrol.App"
APP_DESKTOP_ID = APP_ID + ".desktop"
APP_BINARY = "msi-fan-control"

SNI_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"
SNI_INTERFACE = "org.kde.StatusNotifierItem"
MENU_INTERFACE = "com.canonical.dbusmenu"
PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
INTROSPECT_INTERFACE = "org.freedesktop.DBus.Introspectable"

PPD_BUS_NAME = "net.hadess.PowerProfiles"
PPD_OBJECT_PATH = "/net/hadess/PowerProfiles"
PPD_INTERFACE = "net.hadess.PowerProfiles"
PPD_TIMEOUT_MS = 1200

WATCHER_NAMES = ("org.kde.StatusNotifierWatcher", "org.freedesktop.StatusNotifierWatcher")
WATCHER_PATH = "/StatusNotifierWatcher"
WATCHER_INTERFACE = "org.kde.StatusNotifierWatcher"

POLL_INTERVAL_SECONDS = 2
CALL_TIMEOUT_MS = 3500
WATCHER_CALL_TIMEOUT_MS = 3000

# --------------------------------------------------------------------------- menu layout

# Stable item ids.  Keeping ids stable lets tray hosts update labels and
# checkmarks in place instead of rebuilding the whole menu.
ID_ROOT = 0
ID_STATUS = 1
ID_SEP_TOP = 2
ID_MODE_AUTO = 10
ID_MODE_SILENT = 11
ID_MODE_CUSTOM = 12
ID_SEP_MODES = 13
ID_PRESET_QUIET = 20
ID_PRESET_BALANCED = 21
ID_PRESET_PERFORMANCE = 22
ID_PRESET_MAX = 23
ID_SEP_PRESETS = 24
ID_COOLER_BOOST = 30
ID_SEP_BOOST = 31
ID_SEP_POWER = 32
ID_POWER_HEADER = 33
ID_RESTORE = 40
ID_OPEN_APP = 50
ID_SEP_BOTTOM = 41
ID_QUIT = 51
ID_POWER_SAVER = 60
ID_POWER_BALANCED = 61
ID_POWER_PERFORMANCE = 62

MODE_ITEMS = {
    ID_MODE_AUTO: "auto",
    ID_MODE_SILENT: "silent",
    ID_MODE_CUSTOM: "custom",
}

PRESET_ITEMS = {
    ID_PRESET_QUIET: "quiet",
    ID_PRESET_BALANCED: "balanced",
    ID_PRESET_PERFORMANCE: "performance",
    ID_PRESET_MAX: "max",
}

POWER_ITEMS = {
    ID_POWER_SAVER: "power-saver",
    ID_POWER_BALANCED: "balanced",
    ID_POWER_PERFORMANCE: "performance",
}

POWER_ORDER = ("power-saver", "balanced", "performance")
POWER_LABELS = {
    "power-saver": "Power Saver",
    "balanced": "Balanced",
    "performance": "Performance",
}

MENU_ORDER = [
    ID_STATUS,
    ID_SEP_TOP,
    ID_MODE_AUTO,
    ID_MODE_SILENT,
    ID_MODE_CUSTOM,
    ID_SEP_MODES,
    ID_PRESET_QUIET,
    ID_PRESET_BALANCED,
    ID_PRESET_PERFORMANCE,
    ID_PRESET_MAX,
    ID_SEP_PRESETS,
    ID_COOLER_BOOST,
    ID_SEP_BOOST,
    ID_POWER_HEADER,
    ID_POWER_SAVER,
    ID_POWER_BALANCED,
    ID_POWER_PERFORMANCE,
    ID_SEP_POWER,
    ID_RESTORE,
    ID_OPEN_APP,
    ID_SEP_BOTTOM,
    ID_QUIT,
]

SEPARATOR_IDS = {
    ID_SEP_TOP,
    ID_SEP_MODES,
    ID_SEP_PRESETS,
    ID_SEP_BOOST,
    ID_SEP_POWER,
    ID_SEP_BOTTOM,
}

MODE_LABELS = {
    "auto": "Auto",
    "silent": "Silent",
    "custom": "Custom",
    "basic": "Basic",
    "unavailable": "Unavailable",
}

CURVE_KEYS = ("cpu_temps", "gpu_temps", "cpu_speeds", "gpu_speeds")

# --------------------------------------------------------------------------- D-Bus XML

SNI_NODE_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionMovieName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <method name="ContextMenu">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Activate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Scroll">
      <arg name="delta" type="i" direction="in"/>
      <arg name="orientation" type="s" direction="in"/>
    </method>
    <method name="ProvideXdgActivationToken">
      <arg name="token" type="s" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus">
      <arg name="status" type="s"/>
    </signal>
  </interface>
</node>
"""

SNI_IFACE_XML = """
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionMovieName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <method name="ContextMenu">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Activate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Scroll">
      <arg name="delta" type="i" direction="in"/>
      <arg name="orientation" type="s" direction="in"/>
    </method>
    <method name="ProvideXdgActivationToken">
      <arg name="token" type="s" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus">
      <arg name="status" type="s"/>
    </signal>
  </interface>
"""

MENU_IFACE_XML = """
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" name="parentId" direction="in"/>
      <arg type="i" name="recursionDepth" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="u" name="revision" direction="out"/>
      <arg type="(ia{sv}av)" name="layout" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="a(ia{sv})" name="properties" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="name" direction="in"/>
      <arg type="v" name="value" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="eventId" direction="in"/>
      <arg type="v" name="data" direction="in"/>
      <arg type="u" name="timestamp" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" name="events" direction="in"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg type="i" name="id" direction="in"/>
      <arg type="b" name="needUpdate" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="ai" name="updatesNeeded" direction="out"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg type="a(ia{sv})" name="updatedProps" direction="out"/>
      <arg type="a(ias)" name="removedProps" direction="out"/>
    </signal>
    <signal name="LayoutUpdated">
      <arg type="u" name="revision" direction="out"/>
      <arg type="i" name="parent" direction="out"/>
    </signal>
    <signal name="ItemActivationRequested">
      <arg type="i" name="id" direction="out"/>
      <arg type="u" name="timestamp" direction="out"/>
    </signal>
  </interface>
"""

PROPERTIES_IFACE_XML = """
  <interface name="org.freedesktop.DBus.Properties">
    <method name="Get">
      <arg type="s" name="interface_name" direction="in"/>
      <arg type="s" name="property_name" direction="in"/>
      <arg type="v" name="value" direction="out"/>
    </method>
    <method name="GetAll">
      <arg type="s" name="interface_name" direction="in"/>
      <arg type="a{sv}" name="values" direction="out"/>
    </method>
    <method name="Set">
      <arg type="s" name="interface_name" direction="in"/>
      <arg type="s" name="property_name" direction="in"/>
      <arg type="v" name="value" direction="in"/>
    </method>
    <signal name="PropertiesChanged">
      <arg type="s" name="interface_name" direction="out"/>
      <arg type="a{sv}" name="changed_properties" direction="out"/>
      <arg type="as" name="invalidated_properties" direction="out"/>
    </signal>
  </interface>
"""

INTROSPECT_IFACE_XML = """
  <interface name="org.freedesktop.DBus.Introspectable">
    <method name="Introspect">
      <arg name="xml_data" type="s" direction="out"/>
    </method>
  </interface>
"""

PROPERTIES_NODE_XML = "<node>%s</node>" % PROPERTIES_IFACE_XML
INTROSPECT_NODE_XML = "<node>%s</node>" % INTROSPECT_IFACE_XML
MENU_NODE_XML = "<node>%s</node>" % MENU_IFACE_XML

SNI_INTROSPECTION_XML = "<node>%s%s%s</node>" % (
    SNI_IFACE_XML,
    PROPERTIES_IFACE_XML,
    INTROSPECT_IFACE_XML,
)
MENU_INTROSPECTION_XML = "<node>%s%s%s</node>" % (
    MENU_IFACE_XML,
    PROPERTIES_IFACE_XML,
    INTROSPECT_IFACE_XML,
)

# --------------------------------------------------------------------------- small helpers


def _s(value):
    return GLib.Variant("s", str(value))


def _b(value):
    return GLib.Variant("b", bool(value))


def _i(value):
    return GLib.Variant("i", int(value))


def _empty_pixmaps():
    return GLib.Variant("a(iiay)", [])


def curves_equal(a, b):
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    for key in CURVE_KEYS:
        left = a.get(key)
        right = b.get(key)
        if not isinstance(left, list) or not isinstance(right, list):
            return False
        if len(left) != len(right):
            return False
        for x, y in zip(left, right):
            if int(x) != int(y):
                return False
    return True


def clean_error(err):
    """Turn a GLib D-Bus error into a single human-friendly line."""
    text = str(err)
    if isinstance(err, GLib.Error):
        try:
            Gio.DBusError.strip_remote_error(err)
            if err.message:
                text = err.message
        except Exception:
            pass
    marker = DAEMON_ERROR_INTERFACE + ": "
    index = text.find(marker)
    if index >= 0:
        return text[index + len(marker):].strip()
    if "ServiceUnknown" in text or "not provided by any .service" in text:
        return "The fan helper service is not installed or could not be started."
    if "NameHasNoOwner" in text or "No such name" in text:
        return "The fan helper service is not running."
    if "Timeout" in text or "timed out" in text:
        return "The fan helper did not respond in time."
    return text.strip() or "Unknown fan control error."


def is_usable_state(state):
    return isinstance(state, dict) and state.get("ok") is not False


def state_error_text(state, fallback=None):
    if isinstance(state, dict):
        errors = state.get("errors") or []
        if errors:
            return " ".join(str(item) for item in errors)
        if state.get("ok") is False:
            return "The msi-ec kernel driver is not loaded."
    return fallback or "The fan helper service is not available."


def active_preset_id(state):
    if not is_usable_state(state) or state.get("mode") != "custom":
        return None
    curve = state.get("curve") or state.get("saved_curve")
    for preset in state.get("presets") or []:
        if isinstance(preset, dict) and curves_equal(curve, preset.get("curve")):
            return preset.get("id")
    return None


def status_summary(state, error=None):
    """Return a short status line for menus and tooltips."""
    if not is_usable_state(state):
        text = state_error_text(state, error)
        return text if len(text) <= 72 else text[:69].rstrip() + "\u2026"

    parts = []
    if state.get("cooler_boost"):
        parts.append("Cooler Boost")
    else:
        parts.append(MODE_LABELS.get(state.get("mode"), str(state.get("mode") or "Unknown")))
    readings = state.get("readings") or {}
    temp = readings.get("cpu_temp")
    rpm = readings.get("cpu_rpm")
    if temp is not None:
        parts.append("%s \u00b0C" % temp)
    if rpm is not None:
        parts.append("%s RPM" % rpm)
    return " \u00b7 ".join(parts)


def parse_power_profiles(props):
    """Normalize a power-profiles-daemon GetAll reply for menu building.

    Returns ``None`` when power-profiles-daemon is unavailable or exposes no
    known profile.  Otherwise returns a dict with ``available``, ``profiles``
    (in Power Saver / Balanced / Performance order) and ``active``.
    """
    if not isinstance(props, dict):
        return None
    entries = props.get("Profiles") or []
    if not isinstance(entries, list):
        return None
    found = set()
    for entry in entries:
        if isinstance(entry, dict):
            profile = entry.get("Profile")
            if isinstance(profile, str) and profile in POWER_ORDER:
                found.add(profile)
    profiles = [profile for profile in POWER_ORDER if profile in found]
    if not profiles:
        return None
    active = props.get("ActiveProfile")
    if not isinstance(active, str):
        active = None
    return {"available": True, "profiles": profiles, "active": active}


def build_menu_properties(state, error=None, power=None):
    """Build the DBusMenu property map for the current daemon state.

    Returns a dictionary mapping numeric item ids to ``{name: GLib.Variant}``.
    All labels and sensitive flags are disabled while the helper is
    unavailable; Open Fan Control and Quit always stay usable.  The optional
    ``power`` dict (from :func:`parse_power_profiles`) adds CPU power profile
    items when power-profiles-daemon is available.
    """
    connected = is_usable_state(state)
    summary = status_summary(state, error)
    power_ok = bool(
        isinstance(power, dict)
        and power.get("available")
        and power.get("profiles")
    )
    power_profiles = list(power.get("profiles") or []) if power_ok else []
    power_active = power.get("active") if power_ok else None

    def standard(item_id, label, enabled=True, toggle=False, checked=False, visible=True):
        props = {
            "type": _s("standard"),
            "label": _s(label),
            "enabled": _b(enabled),
            "visible": _b(visible),
        }
        if toggle:
            props["toggle-type"] = _s("checkmark")
            props["toggle-state"] = _i(1 if checked else 0)
        return props

    def separator(visible=True):
        return {"type": _s("separator"), "visible": _b(visible)}

    mode = state.get("mode") if connected else None
    boost = bool(state.get("cooler_boost")) if connected else False
    preset = active_preset_id(state) if connected else None

    props = {
        ID_ROOT: {"children-display": _s("submenu")},
        ID_STATUS: standard(ID_STATUS, summary, enabled=False),
        ID_SEP_TOP: separator(),
        ID_MODE_AUTO: standard(
            ID_MODE_AUTO, "Auto", enabled=connected, toggle=True, checked=mode == "auto"
        ),
        ID_MODE_SILENT: standard(
            ID_MODE_SILENT, "Silent", enabled=connected, toggle=True, checked=mode == "silent"
        ),
        ID_MODE_CUSTOM: standard(
            ID_MODE_CUSTOM, "Custom", enabled=connected, toggle=True, checked=mode == "custom"
        ),
        ID_SEP_MODES: separator(),
        ID_PRESET_QUIET: standard(
            ID_PRESET_QUIET, "Quiet", enabled=connected, toggle=True, checked=preset == "quiet"
        ),
        ID_PRESET_BALANCED: standard(
            ID_PRESET_BALANCED, "Balanced", enabled=connected, toggle=True, checked=preset == "balanced"
        ),
        ID_PRESET_PERFORMANCE: standard(
            ID_PRESET_PERFORMANCE,
            "Performance",
            enabled=connected,
            toggle=True,
            checked=preset == "performance",
        ),
        ID_PRESET_MAX: standard(
            ID_PRESET_MAX, "Max", enabled=connected, toggle=True, checked=preset == "max"
        ),
        ID_SEP_PRESETS: separator(),
        ID_COOLER_BOOST: standard(
            ID_COOLER_BOOST, "Cooler Boost", enabled=connected, toggle=True, checked=boost
        ),
        ID_SEP_BOOST: separator(),
        ID_POWER_HEADER: standard(
            ID_POWER_HEADER, "Power Mode (CPU)", enabled=False, visible=power_ok
        ),
        ID_POWER_SAVER: standard(
            ID_POWER_SAVER,
            POWER_LABELS["power-saver"],
            enabled=power_ok and "power-saver" in power_profiles,
            toggle=True,
            checked=power_active == "power-saver",
            visible=power_ok and "power-saver" in power_profiles,
        ),
        ID_POWER_BALANCED: standard(
            ID_POWER_BALANCED,
            POWER_LABELS["balanced"],
            enabled=power_ok and "balanced" in power_profiles,
            toggle=True,
            checked=power_active == "balanced",
            visible=power_ok and "balanced" in power_profiles,
        ),
        ID_POWER_PERFORMANCE: standard(
            ID_POWER_PERFORMANCE,
            POWER_LABELS["performance"],
            enabled=power_ok and "performance" in power_profiles,
            toggle=True,
            checked=power_active == "performance",
            visible=power_ok and "performance" in power_profiles,
        ),
        ID_SEP_POWER: separator(visible=power_ok),
        ID_RESTORE: standard(ID_RESTORE, "Restore Factory Defaults", enabled=connected),
        ID_OPEN_APP: standard(ID_OPEN_APP, "Open Fan Control", enabled=True),
        ID_SEP_BOTTOM: separator(),
        ID_QUIT: standard(ID_QUIT, "Quit", enabled=True),
    }
    return props


def build_sni_properties(state, error=None, summary=None):
    """Build the org.kde.StatusNotifierItem property map."""
    if summary is None:
        summary = status_summary(state, error)
    description = "Fan mode, Cooler Boost and fan curves for MSI Prestige 15 A10SC"
    if is_usable_state(state):
        description = summary
    elif error or state:
        description = state_error_text(state, error)
    tooltip = GLib.Variant(
        "(sa(iiay)ss)",
        (APP_ID, [], "MSI Fan Control", "%s \u2014 %s" % (summary, description)
         if description and description != summary else summary),
    )
    return {
        "Category": _s("ApplicationStatus"),
        "Id": _s("msi-fan-control"),
        "Title": _s("MSI Fan Control"),
        "Status": _s("Active"),
        "WindowId": _i(0),
        "IconThemePath": _s(""),
        "Menu": GLib.Variant("o", MENU_PATH),
        "ItemIsMenu": _b(True),
        "IconName": _s(APP_ID),
        "IconPixmap": _empty_pixmaps(),
        "OverlayIconName": _s(""),
        "OverlayIconPixmap": _empty_pixmaps(),
        "AttentionIconName": _s(""),
        "AttentionIconPixmap": _empty_pixmaps(),
        "AttentionMovieName": _s(""),
        "ToolTip": tooltip,
    }


def menu_children(parent_id):
    if parent_id == ID_ROOT:
        return list(MENU_ORDER)
    return []


def menu_property_map():
    return {
        "Version": GLib.Variant("u", 3),
        "TextDirection": _s("ltr"),
        "Status": _s("normal"),
        "IconThemePath": GLib.Variant("as", []),
    }


# --------------------------------------------------------------------------- D-Bus error helpers


class DaemonCallError(Exception):
    pass


def _return_dbus_error(invocation, name, message):
    invocation.return_dbus_error(name, message)


# --------------------------------------------------------------------------- tray service


class TrayService:
    def __init__(self):
        self.loop = GLib.MainLoop()
        self.session_bus = None
        self.system_bus = None
        self.bus_name = "org.kde.StatusNotifierItem-%d-1" % os.getpid()
        self.owner_id = 0
        self.watcher_watch_ids = []
        self.registrations = []
        self.ready = False
        self.name_acquired = False
        self.poll_id = 0
        self.refreshing = False
        self.pending_refresh = True
        self.revision = 1
        self.state = None
        self.error = "Connecting to the fan helper\u2026"
        self.power = None
        self.props = {}
        self.sni_props = {}
        self.xdg_activation_token = None
        self.quitting = False

        self.props = build_menu_properties(self.state, self.error, self.power)
        self.sni_props = build_sni_properties(self.state, self.error)

    # -- daemon communication ------------------------------------------------

    def _call_daemon(self, method, params=None, timeout=CALL_TIMEOUT_MS):
        if self.system_bus is None:
            try:
                self.system_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            except GLib.Error as exc:
                raise DaemonCallError(clean_error(exc))
        try:
            reply = self.system_bus.call_sync(
                DAEMON_BUS_NAME,
                DAEMON_OBJECT_PATH,
                DAEMON_INTERFACE,
                method,
                params,
                GLib.VariantType.new("(s)"),
                Gio.DBusCallFlags.NONE,
                timeout,
                None,
            )
        except GLib.Error as exc:
            raise DaemonCallError(clean_error(exc))
        try:
            return json.loads(reply.unpack()[0])
        except Exception:
            raise DaemonCallError("The fan helper returned malformed data.")

    def _read_power_profiles(self):
        """Read power-profiles-daemon state; returns None when unavailable."""
        if self.system_bus is None:
            return None
        try:
            reply = self.system_bus.call_sync(
                PPD_BUS_NAME,
                PPD_OBJECT_PATH,
                PROPERTIES_INTERFACE,
                "GetAll",
                GLib.Variant("(s)", (PPD_INTERFACE,)),
                GLib.VariantType.new("(a{sv})"),
                Gio.DBusCallFlags.NONE,
                PPD_TIMEOUT_MS,
                None,
            )
            props = reply.unpack()[0]
        except Exception:
            return None
        return parse_power_profiles(props)

    def refresh(self):
        """Read daemon state and publish any menu/tooltip changes."""
        if self.refreshing:
            return False
        self.refreshing = True
        try:
            state = self._call_daemon("GetState")
            error = None
        except DaemonCallError as exc:
            state = None
            error = str(exc)
        finally:
            self.refreshing = False
        power = self._read_power_profiles()
        return self._set_state(state, error, power)

    def _set_state(self, state, error, power=None):
        new_props = build_menu_properties(state, error, power)
        new_sni = build_sni_properties(state, error)
        changed = self._diff_props(self.props, new_props)
        sni_changed = any(
            not self._variants_equal(self.sni_props.get(key), value)
            for key, value in new_sni.items()
        )
        self.state = state
        self.error = error
        self.power = power
        self.props = new_props
        self.sni_props = new_sni

        if changed:
            self.pending_refresh = True
            self.revision += 1
        if self.ready and self.session_bus is not None:
            if changed:
                self._emit_properties_updated(changed)
            if sni_changed:
                self._emit_sni_updates()
        return bool(changed)

    @staticmethod
    def _variants_equal(left, right):
        if left is None or right is None:
            return left is right
        try:
            return left.equal(right)
        except Exception:
            return False

    @classmethod
    def _diff_props(cls, old_props, new_props):
        changed = []
        for item_id in sorted(new_props):
            old = old_props.get(item_id, {})
            new = new_props[item_id]
            diff = {}
            for name, value in new.items():
                if name not in old or not cls._variants_equal(old[name], value):
                    diff[name] = value
            if diff:
                changed.append((item_id, diff))
        return changed

    def _emit_properties_updated(self, changed):
        try:
            self.session_bus.emit_signal(
                None,
                MENU_PATH,
                MENU_INTERFACE,
                "ItemsPropertiesUpdated",
                GLib.Variant("(a(ia{sv})a(ias))", (changed, [])),
            )
        except GLib.Error as exc:
            _log("Could not emit ItemsPropertiesUpdated: %s" % exc)

    def _emit_sni_updates(self):
        # The SNI spec uses New* signals instead of PropertiesChanged.  A
        # signal without arguments asks hosts to re-read that property.
        for name in ("NewTitle", "NewIcon", "NewToolTip"):
            try:
                self.session_bus.emit_signal(None, SNI_PATH, SNI_INTERFACE, name, None)
            except GLib.Error:
                pass

    def _run_action(self, method, params):
        try:
            state = self._call_daemon(method, params)
        except DaemonCallError as exc:
            _log("%s failed: %s" % (method, exc))
            self.refresh()
            return
        if isinstance(state, dict) and state.get("ok") is False:
            self._set_state(state, state_error_text(state), self.power)
        else:
            self._set_state(state, None, self.power)

    def poll_tick(self):
        if not self.quitting:
            self.refresh()
        return GLib.SOURCE_CONTINUE

    # -- user actions --------------------------------------------------------

    def activate_item(self, item_id):
        if item_id in MODE_ITEMS:
            self._run_action("SetMode", GLib.Variant("(s)", (MODE_ITEMS[item_id],)))
        elif item_id in PRESET_ITEMS:
            self._run_action("ApplyPreset", GLib.Variant("(s)", (PRESET_ITEMS[item_id],)))
        elif item_id == ID_COOLER_BOOST:
            enabled = isinstance(self.state, dict) and bool(self.state.get("cooler_boost"))
            self._run_action("SetCoolerBoost", GLib.Variant("(b)", (not enabled,)))
        elif item_id in POWER_ITEMS:
            self.set_power_profile(POWER_ITEMS[item_id])
        elif item_id == ID_RESTORE:
            self._run_action("RestoreDefaults", None)
        elif item_id == ID_OPEN_APP:
            self.open_app()
        elif item_id == ID_QUIT:
            self.quit()
        return item_id in MODE_ITEMS or item_id in PRESET_ITEMS or item_id in POWER_ITEMS or item_id in (
            ID_COOLER_BOOST,
            ID_RESTORE,
            ID_OPEN_APP,
            ID_QUIT,
        )

    def set_power_profile(self, profile):
        if self.system_bus is None or profile not in POWER_ORDER:
            return
        if isinstance(self.power, dict) and self.power.get("active") == profile:
            self.refresh()
            return
        try:
            self.system_bus.call_sync(
                PPD_BUS_NAME,
                PPD_OBJECT_PATH,
                PROPERTIES_INTERFACE,
                "Set",
                GLib.Variant(
                    "(ssv)",
                    (PPD_INTERFACE, "ActiveProfile", GLib.Variant("s", profile)),
                ),
                None,
                Gio.DBusCallFlags.NONE,
                2500,
                None,
            )
        except GLib.Error as exc:
            _log("Could not set power profile %s: %s" % (profile, exc.message or exc))
        self.refresh()

    def open_app(self):
        override = os.environ.get("MSI_FAN_CONTROL_BIN")
        if override:
            self._spawn([override])
            return
        try:
            app_info = Gio.DesktopAppInfo.new(APP_DESKTOP_ID)
        except Exception:
            app_info = None
        if app_info is not None:
            try:
                app_info.launch([], None)
                return
            except Exception as exc:
                _log("Could not launch desktop entry: %s" % exc)
        binary = shutil.which(APP_BINARY)
        if binary:
            self._spawn([binary])
        else:
            _log("Could not find %s or %s" % (APP_BINARY, APP_DESKTOP_ID))

    @staticmethod
    def _spawn(argv):
        try:
            subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            _log("Could not launch %s: %s" % (argv[0], exc))

    def quit(self):
        if self.quitting:
            return
        self.quitting = True
        if self.poll_id:
            GLib.source_remove(self.poll_id)
            self.poll_id = 0
        if self.loop is not None:
            self.loop.quit()

    def _on_signal(self, _signum=None):
        self.quit()
        return GLib.SOURCE_REMOVE

    # -- object registration -------------------------------------------------

    def _register_objects(self, connection):
        for path, node_xml, handler in (
            (SNI_PATH, SNI_NODE_XML, self._on_sni_call),
            (MENU_PATH, MENU_NODE_XML, self._on_menu_call),
        ):
            node = Gio.DBusNodeInfo.new_for_xml(node_xml)
            self.registrations.append(
                connection.register_object(path, node.interfaces[0], handler, None, None)
            )
            prop_info = Gio.DBusNodeInfo.new_for_xml(PROPERTIES_NODE_XML).interfaces[0]
            self.registrations.append(
                connection.register_object(
                    path, prop_info, self._on_properties_call, None, None
                )
            )
            intro_info = Gio.DBusNodeInfo.new_for_xml(INTROSPECT_NODE_XML).interfaces[0]
            self.registrations.append(
                connection.register_object(
                    path, intro_info, self._on_introspect_call, None, None
                )
            )
        self.ready = True

    def _on_bus_acquired(self, connection, _name):
        self.session_bus = connection
        self._register_objects(connection)

    def _on_name_acquired(self, _connection, _name):
        self.name_acquired = True
        self.refresh()
        if self.poll_id == 0:
            self.poll_id = GLib.timeout_add_seconds(
                POLL_INTERVAL_SECONDS, self.poll_tick, priority=GLib.PRIORITY_DEFAULT
            )
        self._register_with_running_watchers()

    def _on_name_lost(self, _connection, _name):
        if not self.quitting:
            _log("Lost bus name %s (is another tray running?)" % self.bus_name)
        self.quit()

    # -- StatusNotifierWatcher registration ----------------------------------

    def _watch_watchers(self):
        for name in WATCHER_NAMES:
            watch_id = Gio.bus_watch_name(
                Gio.BusType.SESSION,
                name,
                Gio.BusNameWatcherFlags.NONE,
                self._on_watcher_appeared,
                self._on_watcher_vanished,
            )
            self.watcher_watch_ids.append(watch_id)

    def _on_watcher_appeared(self, _connection, name, owner):
        if not self.name_acquired or not owner:
            return
        self._register_with_watcher(name)

    def _on_watcher_vanished(self, _connection, _name):
        pass

    def _register_with_running_watchers(self):
        if not self.name_acquired or self.session_bus is None:
            return
        for name in WATCHER_NAMES:
            try:
                reply = self.session_bus.call_sync(
                    "org.freedesktop.DBus",
                    "/org/freedesktop/DBus",
                    "org.freedesktop.DBus",
                    "GetNameOwner",
                    GLib.Variant("(s)", (name,)),
                    GLib.VariantType.new("(s)"),
                    Gio.DBusCallFlags.NONE,
                    1000,
                    None,
                )
                if reply.unpack()[0]:
                    self._register_with_watcher(name)
            except GLib.Error:
                continue

    def _register_with_watcher(self, watcher_name, as_path=False):
        if self.session_bus is None or not self.name_acquired:
            return
        service = SNI_PATH if as_path else self.bus_name

        def done(conn, result):
            try:
                conn.call_finish(result)
            except GLib.Error as exc:
                if not as_path:
                    self._register_with_watcher(watcher_name, as_path=True)
                else:
                    _log("Watcher %s rejected the tray: %s" % (watcher_name, clean_error(exc)))

        try:
            self.session_bus.call(
                watcher_name,
                WATCHER_PATH,
                WATCHER_INTERFACE,
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (service,)),
                None,
                Gio.DBusCallFlags.NONE,
                WATCHER_CALL_TIMEOUT_MS,
                None,
                done,
            )
        except GLib.Error as exc:
            _log("Could not register with %s: %s" % (watcher_name, clean_error(exc)))

    # -- property access -----------------------------------------------------

    def _properties_for(self, path, interface_name):
        if path == SNI_PATH:
            if interface_name in (SNI_INTERFACE, ""):
                return self.sni_props
            return None
        if path == MENU_PATH:
            if interface_name in (MENU_INTERFACE, ""):
                return menu_property_map()
            return None
        return None

    def _on_properties_call(
        self, _connection, _sender, object_path, _iface, method_name, parameters, invocation
    ):
        try:
            args = parameters.unpack()
            if method_name == "Get":
                interface_name, property_name = args[0], args[1]
                props = self._properties_for(object_path, interface_name)
                if props is None or property_name not in props:
                    _return_dbus_error(
                        invocation,
                        "org.freedesktop.DBus.Error.UnknownProperty",
                        "Unknown property %s.%s" % (interface_name, property_name),
                    )
                    return
                invocation.return_value(GLib.Variant("(v)", (props[property_name],)))
            elif method_name == "GetAll":
                interface_name = args[0]
                props = self._properties_for(object_path, interface_name)
                if props is None:
                    _return_dbus_error(
                        invocation,
                        "org.freedesktop.DBus.Error.UnknownInterface",
                        "Unknown interface %s" % interface_name,
                    )
                    return
                invocation.return_value(GLib.Variant("(a{sv})", (props,)))
            elif method_name == "Set":
                _return_dbus_error(
                    invocation,
                    "org.freedesktop.DBus.Error.PropertyReadOnly",
                    "MSI Fan Control tray properties are read-only",
                )
            else:
                _return_dbus_error(
                    invocation, "org.freedesktop.DBus.Error.UnknownMethod", method_name
                )
        except Exception as exc:
            _log("Properties handler error: %s" % exc)
            _return_dbus_error(invocation, "org.freedesktop.DBus.Error.Failed", str(exc))

    def _on_introspect_call(
        self, _connection, _sender, object_path, _iface, method_name, _parameters, invocation
    ):
        if method_name != "Introspect":
            _return_dbus_error(
                invocation, "org.freedesktop.DBus.Error.UnknownMethod", method_name
            )
            return
        xml = SNI_INTROSPECTION_XML if object_path == SNI_PATH else MENU_INTROSPECTION_XML
        invocation.return_value(GLib.Variant("(s)", (xml,)))

    # -- StatusNotifierItem methods ------------------------------------------

    def _on_sni_call(
        self, _connection, _sender, _object_path, _iface, method_name, parameters, invocation
    ):
        try:
            args = parameters.unpack() if parameters is not None else ()
            if method_name in ("Activate", "SecondaryActivate"):
                self.open_app()
            elif method_name == "ProvideXdgActivationToken":
                self.xdg_activation_token = args[0] if args else None
            # ContextMenu and Scroll are intentionally no-ops: the host shows
            # our DBusMenu directly because ItemIsMenu is true.
            elif method_name not in ("ContextMenu", "Scroll"):
                _return_dbus_error(
                    invocation, "org.freedesktop.DBus.Error.UnknownMethod", method_name
                )
                return
            invocation.return_value(GLib.Variant("()", ()))
        except Exception as exc:
            _log("StatusNotifierItem handler error: %s" % exc)
            _return_dbus_error(invocation, "org.freedesktop.DBus.Error.Failed", str(exc))

    # -- DBusMenu methods ----------------------------------------------------

    def _filtered_props(self, props, property_names):
        if not property_names:
            return dict(props)
        wanted = set(property_names)
        return {name: value for name, value in props.items() if name in wanted}

    def _layout_variant(self, item_id, depth, property_names):
        props = self._filtered_props(self.props.get(item_id, {}), property_names)
        children = []
        if depth != 0:
            next_depth = -1 if depth < 0 else depth - 1
            for child_id in menu_children(item_id):
                children.append(
                    self._layout_variant(child_id, next_depth, property_names)
                )
        return GLib.Variant("(ia{sv}av)", (item_id, props, children))

    def _on_menu_call(
        self, _connection, _sender, _object_path, _iface, method_name, parameters, invocation
    ):
        try:
            args = parameters.unpack() if parameters is not None else ()
            if method_name == "GetLayout":
                parent_id, depth, property_names = args[0], args[1], args[2]
                if parent_id != ID_ROOT and parent_id not in self.props:
                    _return_dbus_error(
                        invocation,
                        "org.freedesktop.DBus.Error.InvalidArgs",
                        "Unknown menu item %s" % parent_id,
                    )
                    return
                if parent_id == ID_ROOT:
                    self.pending_refresh = False
                layout = self._layout_variant(parent_id, depth, property_names)
                invocation.return_value(
                    GLib.Variant.new_tuple(GLib.Variant("u", self.revision), layout)
                )
            elif method_name == "GetGroupProperties":
                ids, property_names = args[0], args[1]
                if not ids:
                    ids = [ID_ROOT] + list(MENU_ORDER)
                entries = []
                for item_id in ids:
                    if item_id in self.props:
                        entries.append(
                            (
                                item_id,
                                self._filtered_props(self.props[item_id], property_names),
                            )
                        )
                invocation.return_value(GLib.Variant("(a(ia{sv}))", (entries,)))
            elif method_name == "GetProperty":
                item_id, property_name = args[0], args[1]
                prop = self.props.get(item_id, {}).get(property_name)
                if prop is None:
                    _return_dbus_error(
                        invocation,
                        "org.freedesktop.DBus.Error.InvalidArgs",
                        "Unknown property %s on item %s" % (property_name, item_id),
                    )
                    return
                invocation.return_value(GLib.Variant("(v)", (prop,)))
            elif method_name == "Event":
                item_id, event_id = args[0], args[1]
                if event_id == "clicked":
                    self.activate_item(item_id)
                elif event_id in ("opened", "closed"):
                    pass
                invocation.return_value(GLib.Variant("()", ()))
            elif method_name == "EventGroup":
                events = args[0]
                errors = []
                for event in events:
                    item_id, event_id = event[0], event[1]
                    if event_id == "clicked" and not self.activate_item(item_id):
                        errors.append(item_id)
                invocation.return_value(GLib.Variant("(ai)", (errors,)))
            elif method_name == "AboutToShow":
                self.refresh()
                need_update = bool(self.pending_refresh)
                self.pending_refresh = False
                invocation.return_value(GLib.Variant("(b)", (need_update,)))
            elif method_name == "AboutToShowGroup":
                self.refresh()
                self.pending_refresh = False
                invocation.return_value(GLib.Variant("(aiai)", ([], [])))
            else:
                _return_dbus_error(
                    invocation, "org.freedesktop.DBus.Error.UnknownMethod", method_name
                )
        except Exception as exc:
            _log("DBusMenu handler error: %s" % exc)
            _return_dbus_error(invocation, "org.freedesktop.DBus.Error.Failed", str(exc))

    # -- lifecycle -----------------------------------------------------------

    def run(self):
        try:
            self.system_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        except GLib.Error as exc:
            self.system_bus = None
            self.error = clean_error(exc)

        self.owner_id = Gio.bus_own_name(
            Gio.BusType.SESSION,
            self.bus_name,
            Gio.BusNameOwnerFlags.NONE,
            self._on_bus_acquired,
            self._on_name_acquired,
            self._on_name_lost,
        )
        self._watch_watchers()

        for signum in (signal.SIGTERM, signal.SIGINT):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, self._on_signal)

        self.loop.run()

        for watch_id in self.watcher_watch_ids:
            try:
                Gio.bus_unwatch_name(watch_id)
            except Exception:
                pass
        self.watcher_watch_ids = []
        if self.owner_id:
            try:
                Gio.bus_unown_name(self.owner_id)
            except Exception:
                pass
            self.owner_id = 0
        for registration in self.registrations:
            try:
                self.session_bus.unregister_object(registration)
            except Exception:
                pass
        self.registrations = []
        return 0


# --------------------------------------------------------------------------- entry point


def _log(message):
    sys.stderr.write("msi-fan-tray: %s\n" % message)
    sys.stderr.flush()


def acquire_single_instance_lock():
    """Return an open lock file, or None if another tray is already running."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    lock_path = os.path.join(runtime_dir, "msi-fan-tray-%d.lock" % os.getuid())
    try:
        handle = open(lock_path, "w")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    handle.write("%d\n" % os.getpid())
    handle.flush()
    return handle


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="StatusNotifierItem tray indicator for MSI Fan Control."
    )
    parser.add_argument(
        "--version", action="version", version="msi-fan-tray %s" % VERSION
    )
    parser.parse_args(argv)

    lock = acquire_single_instance_lock()
    if lock is None:
        _log("already running")
        return 0
    try:
        return TrayService().run()
    finally:
        try:
            lock.close()
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
