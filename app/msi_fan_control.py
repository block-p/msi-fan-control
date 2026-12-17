#!/usr/bin/env python3
"""MSI Fan Control - GTK4/libadwaita front-end for msi-fan-controld."""

import json
import math
import sys

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402
except (ImportError, ValueError) as exc:  # pragma: no cover - dependency guard
    sys.stderr.write(
        "MSI Fan Control needs Python 3, PyGObject, GTK 4 and libadwaita\n"
        "(Adw). Missing dependency: %s\n"
        "Install your distribution's packages for python3-gi, gtk4 and\n"
        "libadwaita (for example python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 on\n"
        "Debian/Ubuntu, python3-gobject gtk4 libadwaita on Fedora, or\n"
        "python-gobject gtk4 libadwaita on Arch).\n" % exc
    )
    sys.exit(1)

APP_ID = "org.msifancontrol.App"
VERSION = "1.0.0"
BUS_NAME = "org.msifancontrol.Daemon"
OBJECT_PATH = "/org/msifancontrol/Daemon"
INTERFACE = "org.msifancontrol.Daemon1"

# Curve axis ranges (fan speed % on the vertical axis, temperature on X).
X_MIN, X_MAX = 35, 100
Y_MIN, Y_MAX = 20, 100
MIN_TEMP, MAX_TEMP = 35, 98
MIN_GAP = 2
MIN_SPEED, MAX_SPEED = 20, 100

MODE_DESCRIPTIONS = {
    "auto": "Firmware-controlled fan curve. Recommended for everyday use.",
    "silent": "Favors lower noise. The embedded controller stays in its quiet limits.",
    "custom": "Uses the CPU and GPU fan curves below.",
    "basic": "Basic mode is active (set outside this app).",
    "unavailable": "Fan mode is unavailable.",
}

MODE_LABELS = {
    "auto": "Auto",
    "silent": "Silent",
    "custom": "Custom",
}

PPD_BUS_NAME = "net.hadess.PowerProfiles"
PPD_OBJECT_PATH = "/net/hadess/PowerProfiles"
PPD_INTERFACE = "net.hadess.PowerProfiles"
PPD_PROPERTIES = "org.freedesktop.DBus.Properties"
PPD_TIMEOUT_MS = 1500
POWER_PROFILES = (
    ("power-saver", "Power Saver"),
    ("balanced", "Balanced"),
    ("performance", "Performance"),
)
POWER_LABELS = dict(POWER_PROFILES)

PRESET_DESCRIPTIONS = {
    "quiet": "Gentle at low temperatures, ramping up under load.",
    "balanced": "The factory fan curve.",
    "performance": "Stronger airflow for games and heavy workloads.",
    "max": "100% fan speed at every temperature.",
}


class DaemonError(Exception):
    pass


_bus = None


def get_bus():
    global _bus
    if _bus is None:
        _bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
    return _bus


def clean_error(err):
    """Turn a GLib D-Bus error into a human-friendly single line."""
    text = str(err)
    if isinstance(err, GLib.Error):
        try:
            Gio.DBusError.strip_remote_error(err)
            if err.message:
                text = err.message
        except Exception:
            pass
    if "ServiceUnknown" in text or "not provided by any .service files" in text:
        return "The fan helper service is not available. Install and start msi-fan-controld."
    if "NameHasNoOwner" in text or "No such name" in text:
        return "The fan helper service is not running."
    return text.strip()


def dbus_sync(method, params=None, timeout=10000):
    try:
        conn = get_bus()
        reply = conn.call_sync(
            BUS_NAME, OBJECT_PATH, INTERFACE, method, params,
            GLib.VariantType.new("(s)"), Gio.DBusCallFlags.NONE, timeout, None,
        )
    except GLib.Error as exc:
        raise DaemonError(clean_error(exc)) from exc
    try:
        return json.loads(reply.unpack()[0])
    except Exception as exc:
        raise DaemonError("The fan helper returned malformed data.") from exc


def dbus_async(method, params, callback, timeout=8000):
    """Call a daemon method asynchronously; callback(state, error_message)."""

    def done(conn, res):
        try:
            reply = conn.call_finish(res)
            state = json.loads(reply.unpack()[0])
        except GLib.Error as exc:
            callback(None, clean_error(exc))
            return
        except Exception:
            callback(None, "The fan helper returned malformed data.")
            return
        callback(state, None)

    try:
        conn = get_bus()
        conn.call(
            BUS_NAME, OBJECT_PATH, INTERFACE, method, params,
            GLib.VariantType.new("(s)"), Gio.DBusCallFlags.NONE, timeout, None, done,
        )
    except GLib.Error as exc:
        GLib.idle_add(lambda: (callback(None, clean_error(exc)), False)[1])


# --------------------------------------------------------------------------- power profiles


def clean_ppd_error(error):
    if isinstance(error, GLib.Error):
        try:
            Gio.DBusError.strip_remote_error(error)
        except Exception:
            pass
        if error.message:
            return error.message.strip()
    text = str(error or "").strip()
    return text or "Power profiles daemon is unavailable."


def parse_ppd_props(props):
    """Normalize a power-profiles-daemon Properties.GetAll reply."""
    if not isinstance(props, dict):
        return None
    entries = props.get("Profiles") or []
    if not isinstance(entries, list):
        return None
    found = set()
    for entry in entries:
        if isinstance(entry, dict):
            profile = entry.get("Profile")
            if isinstance(profile, str) and profile in POWER_LABELS:
                found.add(profile)
    profiles = [profile for profile, _label in POWER_PROFILES if profile in found]
    if not profiles:
        return None
    active = props.get("ActiveProfile")
    if not isinstance(active, str):
        active = None
    return {"available": True, "profiles": profiles, "active": active}


def ppd_get_async(callback, timeout=PPD_TIMEOUT_MS):
    """Read power-profiles-daemon profiles via the system bus."""

    def done(conn, res):
        try:
            reply = conn.call_finish(res)
            props = reply.unpack()[0]
            callback(parse_ppd_props(props), None)
        except GLib.Error as exc:
            callback(None, exc)
        except Exception as exc:
            callback(None, exc)

    try:
        conn = get_bus()
        conn.call(
            PPD_BUS_NAME, PPD_OBJECT_PATH, PPD_PROPERTIES, "GetAll",
            GLib.Variant("(s)", (PPD_INTERFACE,)),
            GLib.VariantType.new("(a{sv})"), Gio.DBusCallFlags.NONE,
            timeout, None, done,
        )
    except Exception as exc:
        GLib.idle_add(lambda: (callback(None, exc), False)[1])


def ppd_set_async(profile, callback, timeout=PPD_TIMEOUT_MS):
    """Set power-profiles-daemon ActiveProfile; callback(ok, error)."""

    def done(conn, res):
        try:
            conn.call_finish(res)
        except GLib.Error as exc:
            callback(False, exc)
            return
        except Exception as exc:
            callback(False, exc)
            return
        callback(True, None)

    try:
        conn = get_bus()
        conn.call(
            PPD_BUS_NAME, PPD_OBJECT_PATH, PPD_PROPERTIES, "Set",
            GLib.Variant(
                "(ssv)",
                (PPD_INTERFACE, "ActiveProfile", GLib.Variant("s", profile)),
            ),
            None, Gio.DBusCallFlags.NONE, timeout, None, done,
        )
    except Exception as exc:
        GLib.idle_add(lambda: (callback(False, exc), False)[1])


# --------------------------------------------------------------------------- curve helpers

CURVE_KEYS = ("cpu_temps", "gpu_temps", "cpu_speeds", "gpu_speeds")


def curve_copy(curve):
    return {key: [int(v) for v in curve[key]] for key in CURVE_KEYS}


def curve_valid_shape(curve):
    if not isinstance(curve, dict):
        return False
    if len(curve.get("cpu_temps", [])) != 6 or len(curve.get("gpu_temps", [])) != 6:
        return False
    if len(curve.get("cpu_speeds", [])) != 7 or len(curve.get("gpu_speeds", [])) != 7:
        return False
    return True


def curves_equal(a, b):
    if not curve_valid_shape(a) or not curve_valid_shape(b):
        return False
    return all(a[key] == b[key] for key in CURVE_KEYS)


def validate_fan(label, temps, speeds):
    for i, temp in enumerate(temps):
        if temp < MIN_TEMP or temp > MAX_TEMP:
            return f"{label} temperature threshold {i + 1} must be between {MIN_TEMP} and {MAX_TEMP} \u00b0C."
        if i > 0 and temp - temps[i - 1] < MIN_GAP:
            return f"{label} temperature thresholds must increase by at least {MIN_GAP} \u00b0C each."
    for i, speed in enumerate(speeds):
        if speed < MIN_SPEED or speed > MAX_SPEED:
            return f"{label} fan speed {i + 1} must be between {MIN_SPEED}% and {MAX_SPEED}%."
        if i > 0 and speed < speeds[i - 1]:
            return f"{label} fan speeds must not decrease as temperature rises."
    if speeds[6] != 100:
        return f"{label} fan must run at 100% in the hottest zone."
    for i in range(7):
        start = MIN_TEMP if i == 0 else temps[i - 1]
        if start >= 90 and speeds[i] < 85:
            return f"{label} fan must be at least 85% from {start} \u00b0C upward."
        if start >= 80 and speeds[i] < 60:
            return f"{label} fan must be at least 60% from {start} \u00b0C upward."
    return None


def validate_curve(curve):
    if not curve_valid_shape(curve):
        return "The fan curve is incomplete."
    err = validate_fan("CPU", curve["cpu_temps"], curve["cpu_speeds"])
    if err:
        return err
    return validate_fan("GPU", curve["gpu_temps"], curve["gpu_speeds"])


def clamp(value, low, high):
    return max(low, min(high, value))


# --------------------------------------------------------------------------- curve editor


class CurveEditor(Gtk.DrawingArea):
    """Interactive step-curve graph with draggable speed and temperature handles."""

    PAD_L = 52
    PAD_R = 20
    PAD_T = 24
    PAD_B = 52

    def __init__(self, curve, on_changed):
        super().__init__()
        self.curve = curve
        self.fan = "cpu"
        self.on_changed = on_changed
        self.active = None
        self.hover = None
        self._drag_origin = (0.0, 0.0)
        self.set_hexpand(True)
        self.set_size_request(-1, 280)
        self.set_draw_func(self._draw)

        drag = Gtk.GestureDrag.new()
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        drag.connect("cancel", self._on_drag_end)
        self.add_controller(drag)

        motion = Gtk.EventControllerMotion.new()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_leave)
        self.add_controller(motion)

    # -- data access ---------------------------------------------------------
    def set_curve(self, curve):
        self.curve = curve
        self.queue_draw()

    def set_fan(self, fan):
        self.fan = fan
        self.active = None
        self.hover = None
        self.queue_draw()

    def _temps(self):
        return self.curve[f"{self.fan}_temps"]

    def _speeds(self):
        return self.curve[f"{self.fan}_speeds"]

    # -- geometry ------------------------------------------------------------
    def _geometry(self, width, height):
        plot_x = self.PAD_L
        plot_y = self.PAD_T
        plot_w = max(40.0, width - self.PAD_L - self.PAD_R)
        plot_h = max(40.0, height - self.PAD_T - self.PAD_B)
        return plot_x, plot_y, plot_w, plot_h

    def _x_of(self, temp, width):
        plot_x, _, plot_w, _ = self._geometry(width, self.get_height())
        return plot_x + (temp - X_MIN) / (X_MAX - X_MIN) * plot_w

    def _y_of(self, speed, height):
        _, plot_y, _, plot_h = self._geometry(self.get_width(), height)
        return plot_y + (1.0 - (speed - Y_MIN) / (Y_MAX - Y_MIN)) * plot_h

    def _temp_of(self, x, width):
        plot_x, _, plot_w, _ = self._geometry(width, self.get_height())
        return X_MIN + (x - plot_x) / plot_w * (X_MAX - X_MIN)

    def _speed_of(self, y, height):
        _, plot_y, _, plot_h = self._geometry(self.get_width(), height)
        return Y_MIN + (1.0 - (y - plot_y) / plot_h) * (Y_MAX - Y_MIN)

    def _zone_mid_x(self, index, width):
        temps = self._temps()
        start = X_MIN if index == 0 else temps[index - 1]
        end = X_MAX if index == 6 else temps[index]
        return self._x_of((start + end) / 2.0, width)

    def _track_y(self, height):
        _, plot_y, _, plot_h = self._geometry(self.get_width(), height)
        return plot_y + plot_h + 21.0

    def _handle_points(self, width, height):
        """Return list of (kind, index, x, y) for all draggable handles."""
        temps = self._temps()
        speeds = self._speeds()
        points = []
        for i in range(6):
            points.append(("speed", i, self._zone_mid_x(i, width), self._y_of(speeds[i], height)))
        track_y = self._track_y(height)
        for i in range(6):
            points.append(("temp", i, self._x_of(temps[i], width), track_y))
        return points

    def _handle_at(self, x, y):
        width = self.get_width()
        height = self.get_height()
        best = None
        best_dist = 9999.0
        for kind, index, px, py in self._handle_points(width, height):
            dist = math.hypot(x - px, y - py)
            limit = 18.0 if kind == "speed" else 16.0
            if dist <= limit and dist < best_dist:
                best = (kind, index)
                best_dist = dist
        return best

    # -- interaction ---------------------------------------------------------
    def _on_motion(self, controller, x, y):
        found = self._handle_at(x, y)
        if found != self.hover:
            self.hover = found
            if found and self.active is None:
                self.set_cursor_from_name("grab")
            elif self.active is None:
                self.set_cursor_from_name("default")
            self.queue_draw()

    def _on_leave(self, controller):
        if self.hover is not None:
            self.hover = None
            if self.active is None:
                self.set_cursor_from_name("default")
            self.queue_draw()

    def _on_drag_begin(self, gesture, start_x, start_y):
        self.active = self._handle_at(start_x, start_y)
        self._drag_origin = (start_x, start_y)
        if self.active:
            self.set_cursor_from_name("grabbing")
        self.queue_draw()

    def _on_drag_update(self, gesture, offset_x, offset_y):
        if not self.active:
            return
        kind, index = self.active
        x = self._drag_origin[0] + offset_x
        y = self._drag_origin[1] + offset_y
        width = self.get_width()
        height = self.get_height()
        temps = self._temps()
        speeds = self._speeds()

        if kind == "temp":
            low = MIN_TEMP if index == 0 else temps[index - 1] + MIN_GAP
            high = MAX_TEMP if index == 5 else temps[index + 1] - MIN_GAP
            value = clamp(int(round(self._temp_of(x, width))), low, high)
            if value != temps[index]:
                temps[index] = value
                self.queue_draw()
                self.on_changed()
        elif kind == "speed":
            low = MIN_SPEED if index == 0 else speeds[index - 1]
            high = MAX_SPEED if index == 5 else speeds[index + 1]
            value = clamp(int(round(self._speed_of(y, height))), low, high)
            if value != speeds[index]:
                speeds[index] = value
                self.queue_draw()
                self.on_changed()

    def _on_drag_end(self, gesture, *args):
        if self.active is not None:
            self.active = None
            self.set_cursor_from_name("grab" if self.hover else "default")
            self.queue_draw()

    # -- drawing -------------------------------------------------------------
    def _draw(self, area, cr, width, height):
        if width < 80 or height < 80:
            return
        accent = Adw.StyleManager.get_default().get_accent_color_rgba()
        fg = self.get_color()
        ar, ag, ab = accent.red, accent.green, accent.blue
        fr, fgr, fb = fg.red, fg.green, fg.blue
        plot_x, plot_y, plot_w, plot_h = self._geometry(width, height)
        plot_bottom = plot_y + plot_h
        plot_right = plot_x + plot_w

        temps = self._temps()
        speeds = self._speeds()

        # Plot background.
        cr.set_source_rgba(fr, fgr, fb, 0.035)
        self._rounded_rect(cr, plot_x, plot_y, plot_w, plot_h, 10)
        cr.fill()

        # Grid lines and labels.
        cr.select_font_face("Sans", 0, 0)
        cr.set_font_size(10.5)
        cr.set_line_width(1.0)

        for speed in (20, 40, 60, 80, 100):
            gy = self._y_of(speed, height)
            cr.set_source_rgba(fr, fgr, fb, 0.09)
            cr.move_to(plot_x, gy)
            cr.line_to(plot_right, gy)
            cr.stroke()
            label = f"{speed}%"
            ext = cr.text_extents(label)
            cr.set_source_rgba(fr, fgr, fb, 0.48)
            cr.move_to(plot_x - 9 - ext.width, gy + ext.height / 2 - 1)
            cr.show_text(label)

        for temp in (40, 50, 60, 70, 80, 90, 100):
            gx = self._x_of(temp, width)
            cr.set_source_rgba(fr, fgr, fb, 0.07)
            cr.move_to(gx, plot_y)
            cr.line_to(gx, plot_bottom)
            cr.stroke()
            label = f"{temp}\u00b0"
            ext = cr.text_extents(label)
            cr.set_source_rgba(fr, fgr, fb, 0.42)
            cr.move_to(gx - ext.width / 2, plot_y - 10)
            cr.show_text(label)

        # Safety floor markers (80 °C -> 60 %, 90 °C -> 85 %).
        for boundary, floor in ((80, 60), (90, 85)):
            bx = self._x_of(boundary, width)
            by = self._y_of(floor, height)
            cr.set_source_rgba(fr, fgr, fb, 0.28)
            cr.set_line_width(1.2)
            cr.set_dash([3.0, 4.0])
            cr.move_to(bx, plot_y)
            cr.line_to(bx, plot_bottom)
            cr.stroke()
            cr.move_to(plot_x, by)
            cr.line_to(plot_right, by)
            cr.stroke()
            cr.set_dash([])

        # Step curve path.
        def y_of(speed):
            return self._y_of(speed, height)

        def x_of(temp):
            return self._x_of(temp, width)

        cr.new_path()
        cr.move_to(x_of(X_MIN), y_of(speeds[0]))
        for i in range(6):
            tx = x_of(temps[i])
            cr.line_to(tx, y_of(speeds[i]))
            cr.line_to(tx, y_of(speeds[i + 1]))
        cr.line_to(x_of(X_MAX), y_of(speeds[6]))

        # Translucent fill under the curve.
        cr.save()
        cr.line_to(x_of(X_MAX), plot_bottom)
        cr.line_to(x_of(X_MIN), plot_bottom)
        cr.close_path()
        cr.set_source_rgba(ar, ag, ab, 0.12)
        cr.fill()
        cr.restore()

        # Stroke the step curve.
        cr.new_path()
        cr.move_to(x_of(X_MIN), y_of(speeds[0]))
        for i in range(6):
            tx = x_of(temps[i])
            cr.line_to(tx, y_of(speeds[i]))
            cr.line_to(tx, y_of(speeds[i + 1]))
        cr.line_to(x_of(X_MAX), y_of(speeds[6]))
        cr.set_source_rgba(ar, ag, ab, 0.95)
        cr.set_line_width(2.6)
        cr.set_line_join(1)  # round
        cr.set_line_cap(1)   # round
        cr.stroke()

        # Temperature handle track.
        track_y = self._track_y(height)
        cr.set_source_rgba(fr, fgr, fb, 0.16)
        cr.set_line_width(2.0)
        cr.move_to(x_of(X_MIN), track_y)
        cr.line_to(x_of(X_MAX), track_y)
        cr.stroke()

        for i in range(6):
            hx = x_of(temps[i])
            cr.set_source_rgba(fr, fgr, fb, 0.20)
            cr.set_line_width(1.0)
            cr.move_to(hx, plot_bottom)
            cr.line_to(hx, track_y)
            cr.stroke()

            selected = self.active == ("temp", i)
            hovered = self.hover == ("temp", i)
            radius = 6.5 if selected else (5.8 if hovered else 5.0)
            diamond = [
                (hx, track_y - radius),
                (hx + radius, track_y),
                (hx, track_y + radius),
                (hx - radius, track_y),
            ]
            cr.new_path()
            cr.move_to(*diamond[0])
            for point in diamond[1:]:
                cr.line_to(*point)
            cr.close_path()
            cr.set_source_rgba(ar, ag, ab, 1.0 if (selected or hovered) else 0.85)
            cr.fill_preserve()
            cr.set_source_rgba(fr, fgr, fb, 0.85)
            cr.set_line_width(1.4)
            cr.stroke()

            label = f"{temps[i]}\u00b0"
            ext = cr.text_extents(label)
            cr.set_source_rgba(fr, fgr, fb, 0.62 if selected or hovered else 0.45)
            cr.move_to(hx - ext.width / 2, track_y + 6 + ext.height + 2)
            cr.show_text(label)

        # Speed handles (zones 0..5 are draggable; zone 6 is locked at 100 %).
        for i in range(6):
            hx = self._zone_mid_x(i, width)
            hy = y_of(speeds[i])
            selected = self.active == ("speed", i)
            hovered = self.hover == ("speed", i)
            if selected or hovered:
                cr.set_source_rgba(ar, ag, ab, 0.20)
                cr.arc(hx, hy, 13.0, 0, 2 * math.pi)
                cr.fill()
            cr.set_source_rgba(ar, ag, ab, 1.0)
            cr.arc(hx, hy, 6.5 if selected else (6.0 if hovered else 5.4), 0, 2 * math.pi)
            cr.fill()
            cr.set_source_rgba(fr, fgr, fb, 0.92)
            cr.arc(hx, hy, 2.0, 0, 2 * math.pi)
            cr.fill()

        # Locked final zone marker.
        last_x = self._zone_mid_x(6, width)
        last_y = y_of(speeds[6])
        cr.set_source_rgba(fr, fgr, fb, 0.55)
        cr.arc(last_x, last_y, 4.2, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgba(ar, ag, ab, 0.9)
        cr.set_line_width(1.8)
        cr.arc(last_x, last_y, 4.2, 0, 2 * math.pi)
        cr.stroke()

        # Active/hovered readout.
        focus = self.active or self.hover
        if focus:
            kind, index = focus
            if kind == "speed":
                start = X_MIN if index == 0 else temps[index - 1]
                text = f"Zone {index + 1}  \u00b7  from {start}\u00b0C  \u2192  {speeds[index]}%"
            else:
                text = f"Threshold {index + 1}  \u00b7  {temps[index]}\u00b0C"
            cr.set_font_size(11.5)
            ext = cr.text_extents(text)
            pill_w = ext.width + 20
            pill_h = ext.height + 12
            px, py = plot_x + 10, plot_y + 10
            self._rounded_rect(cr, px, py, pill_w, pill_h, pill_h / 2)
            cr.set_source_rgba(ar, ag, ab, 0.16)
            cr.fill()
            cr.set_source_rgba(fr, fgr, fb, 0.88)
            cr.move_to(px + 10, py + pill_h / 2 + ext.height / 2 - 2)
            cr.show_text(text)
        else:
            hint = "Drag the dots to adjust \u00b7 upper track: fan speed zone \u00b7 lower diamonds: temperature thresholds"
            cr.set_font_size(10.5)
            cr.set_source_rgba(fr, fgr, fb, 0.42)
            cr.move_to(plot_x + 10, plot_bottom - 12)
            cr.show_text(hint)

    @staticmethod
    def _rounded_rect(cr, x, y, w, h, r):
        r = min(r, w / 2, h / 2)
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()


# --------------------------------------------------------------------------- main window


class FanControlWindow(Adw.ApplicationWindow):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._alive = True
        self._state = None
        self._connected = False
        self._busy = False
        self._poll_inflight = False
        self._poll_id = 0
        self._syncing_mode = False
        self._syncing_boost = False
        self._syncing_spins = False
        self._power_available = False
        self._power_profiles = []
        self._power_active = None
        self._power_poll_inflight = False
        self._power_busy = False
        self._syncing_power = False
        self._power_toggles = {}
        self._fan = "cpu"
        self._banner_text = ""
        self._daemon_curve = curve_copy({
            "cpu_temps": [50, 58, 65, 70, 90, 95],
            "gpu_temps": [50, 60, 70, 82, 90, 93],
            "cpu_speeds": [45, 58, 65, 72, 80, 85, 100],
            "gpu_speeds": [45, 50, 65, 72, 80, 85, 100],
        })
        self.curve = curve_copy(self._daemon_curve)
        self._dirty = False
        self._preset_buttons = {}
        self._preset_curves = {}
        self._spin_temps = []
        self._spin_speeds = []

        self.set_title("MSI Fan Control")
        self.set_default_size(1040, 900)
        self.set_size_request(760, 600)

        self._build_ui()
        self._sync_spins_from_curve()
        self._update_curve_status()
        self._update_actions_sensitivity()
        self._apply_state_visuals(initial=True)

        self.connect("close-request", self._on_close_request)
        self._poll_id = GLib.timeout_add(2000, self._poll_tick)
        GLib.idle_add(self._initial_refresh)
        GLib.idle_add(self._initial_power_refresh)

    # -- UI construction -----------------------------------------------------
    def _build_ui(self):
        root = Adw.ToolbarView()
        self.set_content(root)

        header = Adw.HeaderBar()
        title = Adw.WindowTitle(title="MSI Fan Control", subtitle="Prestige 15 A10SC \u00b7 MS-16S3")
        header.set_title_widget(title)

        refresh_button = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        refresh_button.set_tooltip_text("Refresh now")
        refresh_button.connect("clicked", lambda *_: self.refresh())
        header.pack_start(refresh_button)

        menu = Gio.Menu()
        menu.append("Refresh", "win.refresh")
        menu.append("Restore Defaults\u2026", "win.restore-defaults")
        menu.append("About MSI Fan Control", "win.about")
        menu_button = Gtk.MenuButton.new()
        menu_button.set_icon_name("open-menu-symbolic")
        menu_button.set_tooltip_text("Main menu")
        menu_button.set_menu_model(menu)
        menu_button.set_primary(True)
        header.pack_end(menu_button)
        root.add_top_bar(header)

        for name, callback in (
            ("refresh", lambda *_: self.refresh()),
            ("restore-defaults", lambda *_: self._confirm_restore_defaults()),
            ("about", lambda *_: self._show_about()),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            self.add_action(action)

        self.toast_overlay = Adw.ToastOverlay()
        root.set_content(self.toast_overlay)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_hexpand(True)
        scrolled.set_vexpand(True)
        self.toast_overlay.set_child(scrolled)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(1000)
        clamp.set_tightening_threshold(760)
        scrolled.set_child(clamp)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        content.set_margin_top(14)
        content.set_margin_bottom(22)
        content.set_margin_start(18)
        content.set_margin_end(18)
        clamp.set_child(content)

        self.banner = Adw.Banner(title="", button_label="Retry")
        self.banner.set_revealed(False)
        self.banner.connect("button-clicked", lambda *_: self.refresh())
        content.append(self.banner)

        # Overview cards: CPU, GPU, hardware status.
        overview = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        overview.set_homogeneous(True)
        content.append(overview)

        cpu_card, _, self.cpu_temp_label, self.cpu_unit_label, self.cpu_rpm_label, self.cpu_progress = \
            self._build_metric_card("CPU", "PROCESSOR", "applications-engineering-symbolic")
        gpu_card, self.gpu_header_row, self.gpu_temp_label, self.gpu_unit_label, self.gpu_rpm_label, self.gpu_progress = \
            self._build_metric_card("GPU", "GRAPHICS", "video-display-symbolic")
        self.gpu_badge = Gtk.Label(label="INACTIVE")
        self.gpu_badge.add_css_class("badge")
        self.gpu_header_row.append(self.gpu_badge)
        status_card = self._build_status_card()
        overview.append(cpu_card)
        overview.append(gpu_card)
        overview.append(status_card)

        # Controls: fan mode and Cooler Boost.
        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        content.append(controls)

        mode_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        mode_card.add_css_class("card")
        mode_card.add_css_class("msi-card")
        mode_card.set_hexpand(True)
        mode_card.set_valign(Gtk.Align.FILL)
        mode_title = Gtk.Label(label="Fan Mode", xalign=0)
        mode_title.add_css_class("section-title")
        mode_card.append(mode_title)
        mode_sub = Gtk.Label(label="Choose how the embedded controller spins the fans.", xalign=0, wrap=True)
        mode_sub.add_css_class("card-subtitle")
        mode_card.append(mode_sub)

        self.mode_group = Adw.ToggleGroup()
        self.mode_group.set_orientation(Gtk.Orientation.HORIZONTAL)
        self.mode_group.set_homogeneous(True)
        self.mode_group.set_can_shrink(False)
        for name, label in (("auto", "Auto"), ("silent", "Silent"), ("custom", "Custom")):
            toggle = Adw.Toggle()
            toggle.set_name(name)
            toggle.set_label(label)
            self.mode_group.add(toggle)
        self.mode_group.set_active_name(None)
        self.mode_group.connect("notify::active-name", self._on_mode_changed)
        mode_card.append(self.mode_group)

        self.mode_description = Gtk.Label(label="", xalign=0, wrap=True)
        self.mode_description.add_css_class("card-subtitle")
        mode_card.append(self.mode_description)
        controls.append(mode_card)

        boost_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        boost_card.add_css_class("card")
        boost_card.add_css_class("msi-card")
        boost_card.set_size_request(300, -1)
        boost_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        boost_text.set_hexpand(True)
        boost_title = Gtk.Label(label="Cooler Boost", xalign=0)
        boost_title.add_css_class("section-title")
        boost_text.append(boost_title)
        boost_sub = Gtk.Label(
            label="Force both fans to maximum speed. Overrides the fan curve while active.",
            xalign=0, wrap=True,
        )
        boost_sub.add_css_class("card-subtitle")
        boost_text.append(boost_sub)
        boost_card.append(boost_text)
        self.boost_switch = Gtk.Switch()
        self.boost_switch.set_valign(Gtk.Align.CENTER)
        self.boost_switch.set_tooltip_text("Toggle Cooler Boost")
        self.boost_switch.connect("notify::active", self._on_boost_changed)
        boost_card.append(self.boost_switch)
        self.boost_card = boost_card
        controls.append(boost_card)

        # CPU power mode (power-profiles-daemon); hidden when unavailable.
        power_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        power_card.add_css_class("card")
        power_card.add_css_class("msi-card")
        power_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        power_text.set_hexpand(True)
        power_title = Gtk.Label(label="Power Mode", xalign=0)
        power_title.add_css_class("section-title")
        power_text.append(power_title)
        power_sub = Gtk.Label(
            label="System-wide CPU power profile from power-profiles-daemon.",
            xalign=0, wrap=True,
        )
        power_sub.add_css_class("card-subtitle")
        power_text.append(power_sub)
        power_card.append(power_text)

        self.power_group = Adw.ToggleGroup()
        self.power_group.set_orientation(Gtk.Orientation.HORIZONTAL)
        self.power_group.set_homogeneous(True)
        self.power_group.set_can_shrink(False)
        self.power_group.set_valign(Gtk.Align.CENTER)
        for profile_id, label in POWER_PROFILES:
            toggle = Adw.Toggle()
            toggle.set_name(profile_id)
            toggle.set_label(label)
            self.power_group.add(toggle)
            self._power_toggles[profile_id] = toggle
        self.power_group.set_active_name(None)
        self.power_group.set_sensitive(False)
        self.power_group.connect("notify::active-name", self._on_power_changed)
        power_card.append(self.power_group)
        self.power_card = power_card
        self.power_card.set_visible(False)
        content.append(power_card)

        # Curve editor card.
        curve_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        curve_card.add_css_class("card")
        curve_card.add_css_class("msi-card")
        content.append(curve_card)

        curve_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        curve_titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        curve_titles.set_hexpand(True)
        curve_title = Gtk.Label(label="Fan Curve", xalign=0)
        curve_title.add_css_class("section-title")
        curve_titles.append(curve_title)
        curve_sub = Gtk.Label(
            label="Custom mode uses these thresholds and speeds. Drag the points or fine-tune them below.",
            xalign=0, wrap=True,
        )
        curve_sub.add_css_class("card-subtitle")
        curve_titles.append(curve_sub)
        curve_header.append(curve_titles)

        self.fan_group = Adw.ToggleGroup()
        self.fan_group.set_orientation(Gtk.Orientation.HORIZONTAL)
        self.fan_group.set_homogeneous(True)
        self.fan_group.set_valign(Gtk.Align.CENTER)
        for name, label in (("cpu", "CPU"), ("gpu", "GPU")):
            toggle = Adw.Toggle()
            toggle.set_name(name)
            toggle.set_label(label)
            self.fan_group.add(toggle)
        self.fan_group.set_active_name("cpu")
        self.fan_group.connect("notify::active-name", self._on_fan_changed)
        curve_header.append(self.fan_group)
        curve_card.append(curve_header)

        preset_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        preset_label = Gtk.Label(label="Presets")
        preset_label.add_css_class("card-subtitle")
        preset_row.append(preset_label)
        for preset_id, label in (
            ("quiet", "Quiet"),
            ("balanced", "Balanced"),
            ("performance", "Performance"),
            ("max", "Max"),
        ):
            button = Gtk.Button(label=label)
            button.add_css_class("flat")
            button.add_css_class("preset-button")
            button.set_tooltip_text(PRESET_DESCRIPTIONS[preset_id])
            button.connect("clicked", self._on_preset_clicked, preset_id)
            preset_row.append(button)
            self._preset_buttons[preset_id] = button
        preset_spacer = Gtk.Box()
        preset_spacer.set_hexpand(True)
        preset_row.append(preset_spacer)
        self.preset_hint = Gtk.Label(label="Applies a preset and switches to Custom mode")
        self.preset_hint.add_css_class("card-subtitle")
        preset_row.append(self.preset_hint)
        curve_card.append(preset_row)

        self.curve_frame = Gtk.Box()
        self.curve_frame.add_css_class("curve-frame")
        self.editor = CurveEditor(self.curve, self._on_editor_changed)
        self.curve_frame.append(self.editor)
        curve_card.append(self.curve_frame)

        grid = Gtk.Grid(column_spacing=8, row_spacing=8)
        grid.set_halign(Gtk.Align.CENTER)
        temps_label = Gtk.Label(label="Temp \u00b0C", xalign=1)
        temps_label.add_css_class("card-subtitle")
        speeds_label = Gtk.Label(label="Speed %", xalign=1)
        speeds_label.add_css_class("card-subtitle")
        grid.attach(temps_label, 0, 0, 1, 1)
        grid.attach(speeds_label, 0, 1, 1, 1)
        for i in range(7):
            if i < 6:
                spin = Gtk.SpinButton.new_with_range(MIN_TEMP, MAX_TEMP, 1)
                spin.set_numeric(True)
                spin.set_width_chars(3)
                spin.set_max_width_chars(3)
                spin.set_halign(Gtk.Align.CENTER)
                spin.add_css_class("compact-spin")
                spin.set_tooltip_text(f"Temperature threshold {i + 1}")
                spin.connect("value-changed", self._on_temp_spin_changed, i)
                self._spin_temps.append(spin)
                grid.attach(spin, i + 1, 0, 1, 1)
            speed_spin = Gtk.SpinButton.new_with_range(MIN_SPEED, MAX_SPEED, 1)
            speed_spin.set_numeric(True)
            speed_spin.set_width_chars(3)
            speed_spin.set_max_width_chars(3)
            speed_spin.set_halign(Gtk.Align.CENTER)
            speed_spin.add_css_class("compact-spin")
            if i == 6:
                speed_spin.set_sensitive(False)
                speed_spin.set_tooltip_text("Hottest zone is locked at 100%")
            else:
                speed_spin.set_tooltip_text(f"Fan speed in zone {i + 1}")
            speed_spin.connect("value-changed", self._on_speed_spin_changed, i)
            self._spin_speeds.append(speed_spin)
            grid.attach(speed_spin, i + 1, 1, 1, 1)
        curve_card.append(grid)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.curve_status = Gtk.Label(label="", xalign=0, wrap=True)
        self.curve_status.set_hexpand(True)
        footer.append(self.curve_status)
        self.revert_button = Gtk.Button(label="Revert")
        self.revert_button.add_css_class("flat")
        self.revert_button.set_tooltip_text("Discard edits and show the active curve")
        self.revert_button.connect("clicked", lambda *_: self._revert_curve())
        footer.append(self.revert_button)
        self.apply_button = Gtk.Button(label="Apply Curve")
        self.apply_button.add_css_class("suggested-action")
        self.apply_button.set_tooltip_text("Write the curve to the EC and switch to Custom mode")
        self.apply_button.connect("clicked", lambda *_: self._apply_curve())
        footer.append(self.apply_button)
        curve_card.append(footer)

    def _build_metric_card(self, title_text, kicker, icon_name):
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        card.add_css_class("card")
        card.add_css_class("msi-card")
        card.set_hexpand(True)
        header_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        icon = Gtk.Image.new_from_icon_name(icon_name)
        icon.add_css_class("metric-icon")
        header_row.append(icon)
        title_label = Gtk.Label(label=kicker, xalign=0)
        title_label.add_css_class("metric-title")
        title_label.set_hexpand(True)
        header_row.append(title_label)
        card.append(header_row)

        value_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        value_row.set_valign(Gtk.Align.END)
        temp_label = Gtk.Label(label="\u2014")
        temp_label.add_css_class("metric-value")
        unit_label = Gtk.Label(label="\u00b0C")
        unit_label.add_css_class("metric-unit")
        unit_label.set_valign(Gtk.Align.END)
        unit_label.set_margin_bottom(5)
        value_row.append(temp_label)
        value_row.append(unit_label)
        card.append(value_row)

        rpm_label = Gtk.Label(label="\u2014 RPM", xalign=0)
        rpm_label.add_css_class("metric-sub")
        card.append(rpm_label)

        progress = Gtk.ProgressBar()
        progress.set_valign(Gtk.Align.CENTER)
        progress.set_hexpand(True)
        card.append(progress)

        return card, header_row, temp_label, unit_label, rpm_label, progress

    def _build_status_card(self):
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.add_css_class("card")
        card.add_css_class("msi-card")
        card.set_size_request(250, -1)
        header_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        icon = Gtk.Image.new_from_icon_name("preferences-system-symbolic")
        icon.add_css_class("metric-icon")
        header_row.append(icon)
        title = Gtk.Label(label="HARDWARE", xalign=0)
        title.add_css_class("metric-title")
        header_row.append(title)
        card.append(header_row)

        self.hw_state_label = Gtk.Label(label="Connecting\u2026", xalign=0, wrap=True)
        self.hw_state_label.add_css_class("status-good")
        card.append(self.hw_state_label)

        self.hw_fw_label = Gtk.Label(label="Firmware \u2014", xalign=0, wrap=True)
        self.hw_fw_label.add_css_class("card-subtitle")
        card.append(self.hw_fw_label)

        self.hw_summary_label = Gtk.Label(label="Mode \u2014", xalign=0, wrap=True)
        self.hw_summary_label.add_css_class("card-subtitle")
        card.append(self.hw_summary_label)
        return card

    # -- helpers -------------------------------------------------------------
    @staticmethod
    def _set_css_class(widget, css_class, enabled):
        if enabled:
            widget.add_css_class(css_class)
        else:
            widget.remove_css_class(css_class)

    def _toast(self, message):
        if not self._alive:
            return
        toast = Adw.Toast.new(message)
        toast.set_timeout(3)
        self.toast_overlay.add_toast(toast)

    def _set_busy(self, busy):
        self._busy = busy
        self._update_actions_sensitivity()

    def _update_actions_sensitivity(self):
        curve_ok = bool(self._connected and self._state and
                        self._state.get("hardware", {}).get("curve_supported"))
        idle = not self._busy
        self.apply_button.set_sensitive(curve_ok and idle and self._dirty and
                                        validate_curve(self.curve) is None)
        self.revert_button.set_sensitive(idle and self._dirty and self._daemon_curve is not None)
        for button in self._preset_buttons.values():
            button.set_sensitive(curve_ok and idle)
        self.fan_group.set_sensitive(idle)
        self.curve_frame.set_sensitive(curve_ok and idle)
        for spin in self._spin_temps:
            spin.set_sensitive(curve_ok and idle)
        for index, spin in enumerate(self._spin_speeds):
            spin.set_sensitive(curve_ok and idle and index != 6)
        self.editor.set_sensitive(curve_ok and idle)

        if self._state:
            hardware = self._state.get("hardware", {})
            driver_ok = bool(hardware.get("driver_loaded"))
            self.mode_group.set_sensitive(idle and driver_ok)
            self.boost_switch.set_sensitive(idle and driver_ok)
            custom_toggle = self.mode_group.get_toggles()[-1] if self.mode_group.get_toggles() else None
            if custom_toggle is not None:
                custom_toggle.set_enabled(curve_ok)
        else:
            self.mode_group.set_sensitive(False)
            self.boost_switch.set_sensitive(False)

    def _load_curve_into_editor(self, curve):
        copied = curve_copy(curve)
        for key in CURVE_KEYS:
            self.curve[key][:] = copied[key]
        self.editor.queue_draw()
        self._sync_spins_from_curve()
        self._update_dirty()
        self._update_curve_status()
        self._update_preset_highlight()
        self._update_actions_sensitivity()

    def _sync_spins_from_curve(self):
        self._syncing_spins = True
        try:
            for i, spin in enumerate(self._spin_temps):
                spin.set_value(self.curve[f"{self._fan}_temps"][i])
            for i, spin in enumerate(self._spin_speeds):
                spin.set_value(self.curve[f"{self._fan}_speeds"][i])
        finally:
            self._syncing_spins = False

    def _update_dirty(self):
        self._dirty = (self._daemon_curve is not None and
                       not curves_equal(self.curve, self._daemon_curve))

    def _on_fan_changed(self, group, pspec):
        name = group.get_active_name()
        if name not in ("cpu", "gpu") or name == self._fan:
            return
        self._fan = name
        self.editor.set_fan(name)
        self._sync_spins_from_curve()

    # -- curve editing -------------------------------------------------------
    def _on_editor_changed(self):
        self._sync_spins_from_curve()
        self._after_curve_edit()

    def _on_temp_spin_changed(self, spin, index):
        if self._syncing_spins:
            return
        temps = self.curve[f"{self._fan}_temps"]
        low = MIN_TEMP if index == 0 else temps[index - 1] + MIN_GAP
        high = MAX_TEMP if index == 5 else temps[index + 1] - MIN_GAP
        value = clamp(int(round(spin.get_value())), low, high)
        if value != int(round(spin.get_value())):
            self._syncing_spins = True
            try:
                spin.set_value(value)
            finally:
                self._syncing_spins = False
        if temps[index] != value:
            temps[index] = value
            self.editor.queue_draw()
            self._after_curve_edit()

    def _on_speed_spin_changed(self, spin, index):
        if self._syncing_spins:
            return
        speeds = self.curve[f"{self._fan}_speeds"]
        if index == 6:
            value = 100
        else:
            low = MIN_SPEED if index == 0 else speeds[index - 1]
            high = MAX_SPEED if index == 5 else speeds[index + 1]
            value = clamp(int(round(spin.get_value())), low, high)
        if value != int(round(spin.get_value())):
            self._syncing_spins = True
            try:
                spin.set_value(value)
            finally:
                self._syncing_spins = False
        if speeds[index] != value:
            speeds[index] = value
            self.editor.queue_draw()
            self._after_curve_edit()

    def _after_curve_edit(self):
        self._update_dirty()
        self._update_curve_status()
        self._update_preset_highlight()
        self._update_actions_sensitivity()

    def _update_curve_status(self):
        error = validate_curve(self.curve) if self._dirty else None
        if error:
            self.curve_status.set_text(error)
            self.curve_status.remove_css_class("status-note")
            self.curve_status.add_css_class("error-note")
        elif self._dirty:
            self.curve_status.set_text("Unsaved changes \u2014 click Apply Curve to write them to the EC.")
            self.curve_status.remove_css_class("error-note")
            self.curve_status.add_css_class("status-note")
        elif self._state and self._state.get("mode") == "custom":
            self.curve_status.set_text("Custom curve is active. Edits are applied only when you click Apply Curve.")
            self.curve_status.remove_css_class("error-note")
            self.curve_status.add_css_class("status-note")
        elif self._connected:
            self.curve_status.set_text("Showing the active fan curve table. Apply Curve switches to Custom mode.")
            self.curve_status.remove_css_class("error-note")
            self.curve_status.add_css_class("status-note")
        else:
            self.curve_status.set_text("Waiting for the fan helper service\u2026")
            self.curve_status.remove_css_class("error-note")
            self.curve_status.add_css_class("status-note")

    def _update_preset_highlight(self):
        active_id = None
        if self._connected and not self._dirty:
            for preset_id, preset_curve in self._preset_curves.items():
                if curves_equal(self.curve, preset_curve):
                    active_id = preset_id
                    break
        if self._dirty:
            self.preset_hint.set_text("Presets replace the editor curve and switch to Custom mode")
        else:
            self.preset_hint.set_text("Applies a preset and switches to Custom mode")
        for preset_id, button in self._preset_buttons.items():
            self._set_css_class(button, "preset-active", preset_id == active_id)

    # -- state rendering -----------------------------------------------------
    def _apply_state_visuals(self, initial=False):
        state = self._state
        if state is None:
            self._render_disconnected()
            return
        hardware = state.get("hardware", {})
        readings = state.get("readings", {})
        driver_ok = bool(hardware.get("driver_loaded"))
        curve_supported = bool(hardware.get("curve_supported"))
        ec_writable = bool(hardware.get("ec_writable"))

        # Readings.
        cpu_temp = readings.get("cpu_temp")
        cpu_rpm = readings.get("cpu_rpm")
        if cpu_temp is not None:
            self.cpu_temp_label.set_text(str(cpu_temp))
            self.cpu_temp_label.remove_css_class("temp-warm")
            self.cpu_temp_label.remove_css_class("temp-hot")
            if cpu_temp >= 90:
                self.cpu_temp_label.add_css_class("temp-hot")
            elif cpu_temp >= 80:
                self.cpu_temp_label.add_css_class("temp-warm")
            self.cpu_progress.set_fraction(clamp((cpu_temp - 30) / 70.0, 0.0, 1.0))
        else:
            self.cpu_temp_label.set_text("\u2014")
            self.cpu_progress.set_fraction(0.0)
        self.cpu_rpm_label.set_text(f"{cpu_rpm:,} RPM" if cpu_rpm is not None else "\u2014 RPM")

        gpu_active = bool(readings.get("gpu_active"))
        gpu_temp = readings.get("gpu_temp")
        gpu_rpm = readings.get("gpu_rpm")
        if gpu_active:
            self.gpu_temp_label.set_text(str(gpu_temp) if gpu_temp is not None else "\u2014")
            self.gpu_unit_label.set_text("\u00b0C")
            self.gpu_unit_label.set_visible(True)
            self.gpu_rpm_label.set_text(f"{gpu_rpm:,} RPM" if gpu_rpm is not None else "\u2014 RPM")
            fraction = clamp(((gpu_temp or 0) - 30) / 70.0, 0.0, 1.0) if gpu_temp else 0.0
            self.gpu_progress.set_fraction(fraction)
            self.gpu_badge.set_visible(False)
            self._set_css_class(self.gpu_temp_label, "metric-value-inactive", False)
        else:
            self.gpu_temp_label.set_text("Inactive")
            self.gpu_temp_label.add_css_class("metric-value-inactive")
            self.gpu_unit_label.set_visible(False)
            self.gpu_rpm_label.set_text("GPU is disabled or powered off")
            self.gpu_progress.set_fraction(0.0)
            self.gpu_badge.set_visible(True)

        # Hardware card.
        if not driver_ok:
            self.hw_state_label.set_text("Driver not loaded")
            self.hw_state_label.remove_css_class("status-good")
            self.hw_state_label.add_css_class("status-bad")
        elif not curve_supported:
            if not ec_writable:
                self.hw_state_label.set_text("Read-only \u00b7 EC write unavailable")
                self.hw_state_label.remove_css_class("status-good")
                self.hw_state_label.add_css_class("status-warn")
            else:
                self.hw_state_label.set_text("Connected \u00b7 unverified EC")
                self.hw_state_label.remove_css_class("status-good")
                self.hw_state_label.add_css_class("status-warn")
        else:
            self.hw_state_label.set_text("Connected \u00b7 EC writable")
            self.hw_state_label.remove_css_class("status-warn")
            self.hw_state_label.remove_css_class("status-bad")
            self.hw_state_label.add_css_class("status-good")
        firmware = hardware.get("firmware") or "\u2014"
        self.hw_fw_label.set_text(f"Firmware {firmware}")
        mode_label = MODE_LABELS.get(state.get("mode"), str(state.get("mode", "\u2014")).capitalize())
        boost_text = "on" if state.get("cooler_boost") else "off"
        self.hw_summary_label.set_text(f"Mode {mode_label} \u00b7 Cooler Boost {boost_text}")

        # Mode toggle + description.
        mode = state.get("mode")
        self._syncing_mode = True
        try:
            if mode in ("auto", "silent", "custom"):
                if self.mode_group.get_active_name() != mode:
                    self.mode_group.set_active_name(mode)
            else:
                self.mode_group.set_active_name(None)
        finally:
            self._syncing_mode = False
        self.mode_description.set_text(MODE_DESCRIPTIONS.get(mode, MODE_DESCRIPTIONS["unavailable"]))

        # Cooler Boost switch.
        self._syncing_boost = True
        try:
            self.boost_switch.set_active(bool(state.get("cooler_boost")))
        finally:
            self._syncing_boost = False
        self._set_css_class(self.boost_card, "boost-active", bool(state.get("cooler_boost")))

        # Banner.
        errors = list(state.get("errors") or [])
        if self._busy and self._banner_text == "Working\u2026":
            pass
        self._set_banner(" ".join(errors), bool(errors))

    def _set_banner(self, text, reveal):
        self._banner_text = text
        self.banner.set_title(text)
        self.banner.set_revealed(bool(reveal and text))

    def _render_disconnected(self, message=None):
        self.cpu_temp_label.set_text("\u2014")
        self.cpu_rpm_label.set_text("\u2014 RPM")
        self.cpu_progress.set_fraction(0.0)
        self.gpu_temp_label.set_text("Inactive")
        self.gpu_temp_label.add_css_class("metric-value-inactive")
        self.gpu_unit_label.set_visible(False)
        self.gpu_rpm_label.set_text("GPU is disabled or powered off")
        self.gpu_progress.set_fraction(0.0)
        self.gpu_badge.set_visible(True)
        self.hw_state_label.set_text("Helper unavailable")
        self.hw_state_label.remove_css_class("status-good")
        self.hw_state_label.add_css_class("status-bad")
        self.hw_fw_label.set_text("Firmware \u2014")
        self.hw_summary_label.set_text("Mode \u2014")
        self.mode_description.set_text("Waiting for the privileged helper service.")
        self._set_banner(message or "The fan helper service is unavailable.", True)
        self._update_actions_sensitivity()
        self._update_curve_status()

    # -- applying state ------------------------------------------------------
    def _handle_state(self, state, allow_editor_sync=True):
        if not self._alive:
            return
        self._connected = True
        self._state = state
        hardware = state.get("hardware", {})

        daemon_curve = state.get("curve")
        if not curve_valid_shape(daemon_curve):
            daemon_curve = state.get("saved_curve")
        if curve_valid_shape(daemon_curve):
            self._daemon_curve = curve_copy(daemon_curve)
            was_dirty = self._dirty
            if allow_editor_sync and not was_dirty and not curves_equal(self.curve, self._daemon_curve):
                self._load_curve_into_editor(self._daemon_curve)
            else:
                self._update_dirty()

        # Preset curves are used for the active highlight and tooltips.
        presets = state.get("presets") or []
        for preset in presets:
            pid = preset.get("id")
            if pid in self._preset_buttons and curve_valid_shape(preset.get("curve")):
                self._preset_curves[pid] = curve_copy(preset["curve"])
                if preset.get("description"):
                    self._preset_buttons[pid].set_tooltip_text(preset["description"])

        self._apply_state_visuals()
        self._update_curve_status()
        self._update_preset_highlight()
        self._update_actions_sensitivity()

    # -- D-Bus requests ------------------------------------------------------
    def _initial_refresh(self):
        self._start_get_state(initial=True)
        return False

    def refresh(self):
        self._start_get_state(initial=False)

    def _start_get_state(self, initial=False):
        if not self._alive:
            return

        def reply(state, error):
            if not self._alive:
                return
            if error:
                self._connected = False
                self._state = None
                self._render_disconnected(error)
            else:
                self._handle_state(state)

        dbus_async("GetState", None, reply, timeout=6000 if initial else 4000)

    def _poll_tick(self):
        if not self._alive:
            return False
        if not self._power_poll_inflight and not self._power_busy:
            self._refresh_power_mode()
        if not self._poll_inflight and not self._busy:
            self._poll_inflight = True

            def reply(state, error):
                self._poll_inflight = False
                if not self._alive or self._busy:
                    return
                if error:
                    self._connected = False
                    self._state = None
                    self._render_disconnected(error)
                else:
                    self._handle_state(state)

            dbus_async("GetState", None, reply, timeout=3000)
        return True

    def _initial_power_refresh(self):
        self._refresh_power_mode()
        return False

    def _refresh_power_mode(self):
        if not self._alive or self._power_poll_inflight or self._power_busy:
            return
        self._power_poll_inflight = True

        def reply(data, error):
            self._power_poll_inflight = False
            if not self._alive:
                return
            if error is not None or not data:
                self._set_power_unavailable()
                return
            self._apply_power_mode(data)

        ppd_get_async(reply)

    def _set_power_unavailable(self):
        self._power_available = False
        self._power_profiles = []
        self._power_active = None
        self._syncing_power = True
        try:
            self.power_group.set_active_name(None)
        finally:
            self._syncing_power = False
        for toggle in self._power_toggles.values():
            toggle.set_enabled(False)
        self.power_group.set_sensitive(False)
        self.power_card.set_visible(False)

    def _apply_power_mode(self, data):
        profiles = list(data.get("profiles") or [])
        if not profiles:
            self._set_power_unavailable()
            return
        active = data.get("active")
        if active not in profiles:
            active = None
        self._power_available = True
        self._power_profiles = profiles
        self._power_active = active
        for profile_id, toggle in self._power_toggles.items():
            toggle.set_enabled(profile_id in profiles)
        self._syncing_power = True
        try:
            self.power_group.set_active_name(active)
        finally:
            self._syncing_power = False
        self.power_group.set_sensitive(not self._power_busy)
        self.power_card.set_visible(True)

    def _on_power_changed(self, group, pspec):
        if self._syncing_power or self._power_busy or not self._alive or not self._power_available:
            return
        profile = group.get_active_name()
        if not profile or profile == self._power_active or profile not in self._power_profiles:
            return
        self._power_busy = True
        self.power_group.set_sensitive(False)

        def reply(ok, error):
            if not self._alive:
                return
            self._power_busy = False
            if not ok:
                self._toast(f"Could not change power mode: {clean_ppd_error(error)}")
                self._apply_power_mode({
                    "profiles": self._power_profiles,
                    "active": self._power_active,
                })
                return
            self._power_active = profile
            self._apply_power_mode({
                "profiles": self._power_profiles,
                "active": profile,
            })
            self._toast(f"Power mode set to {POWER_LABELS.get(profile, profile)}.")
            self._refresh_power_mode()

        ppd_set_async(profile, reply)

    def _run_action(self, method, params, success_message, on_success=None):
        if self._busy or not self._alive:
            return
        self._set_busy(True)
        self.mode_group.set_sensitive(False)
        self.boost_switch.set_sensitive(False)

        def reply(state, error):
            if not self._alive:
                return
            self._set_busy(False)
            if error:
                self._toast(error)
                if self._state is not None:
                    self._apply_state_visuals()
                self._update_actions_sensitivity()
                return
            self._handle_state(state, allow_editor_sync=on_success is None)
            if on_success is not None:
                on_success(state)
            elif success_message:
                self._toast(success_message)

        dbus_async(method, params, reply, timeout=10000)

    # -- user actions --------------------------------------------------------
    def _on_mode_changed(self, group, pspec):
        if self._syncing_mode or self._busy or not self._alive or not self._connected:
            return
        name = group.get_active_name()
        if not name or self._state is None or name == self._state.get("mode"):
            return
        mode_label = MODE_LABELS.get(name, name.capitalize())
        self._run_action(
            "SetMode", GLib.Variant("(s)", (name,)),
            f"Fan mode set to {mode_label}.",
        )

    def _on_boost_changed(self, switch, pspec):
        if self._syncing_boost or self._busy or not self._alive or not self._connected:
            return
        if self._state is None:
            return
        want = bool(switch.get_active())
        if want == bool(self._state.get("cooler_boost")):
            return
        self._run_action(
            "SetCoolerBoost", GLib.Variant("(b)", (want,)),
            "Cooler Boost enabled." if want else "Cooler Boost disabled.",
        )

    def _on_preset_clicked(self, button, preset_id):
        if self._busy or not self._alive or not self._connected:
            return
        name = preset_id.capitalize()

        def loaded(state):
            self._load_curve_into_editor(self._daemon_curve)
            self._toast(f"{name} preset applied.")

        self._run_action(
            "ApplyPreset", GLib.Variant("(s)", (preset_id,)),
            None, on_success=loaded,
        )

    def _apply_curve(self):
        if self._busy or not self._alive or not self._connected:
            return
        error = validate_curve(self.curve)
        if error:
            self._toast(error)
            return
        spec = function_curve_json(self.curve)

        def applied(state):
            self._load_curve_into_editor(self._daemon_curve)
            self._toast("Custom fan curve applied.")

        self._run_action(
            "ApplyCurve", GLib.Variant("(s)", (spec,)),
            None, on_success=applied,
        )

    def _revert_curve(self):
        if self._busy or self._daemon_curve is None:
            return
        self._load_curve_into_editor(self._daemon_curve)
        self._update_preset_highlight()
        self._toast("Reverted to the active fan curve.")

    def _confirm_restore_defaults(self):
        if self._busy or not self._alive:
            return
        if not self._connected:
            self._toast("The fan helper service is unavailable.")
            return
        dialog = Adw.AlertDialog.new(
            "Restore factory defaults?",
            "This switches to Auto mode, turns off Cooler Boost, and restores the factory fan curve table.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("restore", "Restore Defaults")
        try:
            dialog.set_response_appearance("restore", Adw.ResponseAppearance.DESTRUCTIVE)
        except Exception:
            pass
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_restore_response)
        dialog.present(self)

    def _on_restore_response(self, dialog, response):
        if response != "restore":
            return
        def restored(state):
            self._load_curve_into_editor(self._daemon_curve)
            self._toast("Factory defaults restored.")

        self._run_action("RestoreDefaults", None, None, on_success=restored)

    def _show_about(self):
        about = Adw.AboutWindow(
            transient_for=self,
            modal=True,
            application_name="MSI Fan Control",
            application_icon=APP_ID,
            developer_name="MSI Fan Control",
            version=VERSION,
            comments="Fan control and fan-curve editor for the MSI Prestige 15 A10SC (MS-16S3).",
        )
        try:
            fw = (self._state or {}).get("hardware", {}).get("firmware") or "unknown"
            power = (f"{self._power_active} (power-profiles-daemon)"
                     if self._power_available else "power-profiles-daemon unavailable")
            about.set_debug_info(
                f"Daemon: msi-fan-controld {BUS_NAME}\nInterface: {INTERFACE}\n"
                f"EC firmware: {fw}\nPower mode: {power}"
            )
        except Exception:
            pass
        about.present()

    def _on_close_request(self, *args):
        self._alive = False
        if self._poll_id:
            GLib.source_remove(self._poll_id)
            self._poll_id = 0
        return False


def function_curve_json(curve):
    return json.dumps({key: list(curve[key]) for key in CURVE_KEYS}, separators=(",", ":"))


# --------------------------------------------------------------------------- CSS


CSS = """
.msi-card {
    padding: 13px 16px;
}
.metric-icon {
    opacity: 0.62;
}
.metric-title {
    font-size: 0.74rem;
    font-weight: 800;
    letter-spacing: 0.08em;
    opacity: 0.6;
}
.metric-value {
    font-size: 2.15rem;
    font-weight: 800;
    line-height: 1.0;
}
.metric-value-inactive {
    font-size: 1.55rem;
    font-weight: 700;
    opacity: 0.55;
}
.metric-unit {
    font-size: 1.1rem;
    font-weight: 600;
    opacity: 0.65;
}
.metric-sub {
    font-size: 0.9rem;
    opacity: 0.68;
}
.temp-warm {
    color: @warning_color;
}
.temp-hot {
    color: @error_color;
}
.badge {
    font-size: 0.66rem;
    font-weight: 800;
    letter-spacing: 0.07em;
    padding: 2px 7px;
    border-radius: 999px;
    background-color: alpha(@view_fg_color, 0.08);
    opacity: 0.62;
}
.section-title {
    font-size: 1.06rem;
    font-weight: 750;
}
.card-subtitle {
    font-size: 0.88rem;
    opacity: 0.62;
}
.status-good {
    font-size: 0.98rem;
    font-weight: 650;
    color: @success_color;
}
.status-warn {
    font-size: 0.98rem;
    font-weight: 650;
    color: @warning_color;
}
.status-bad {
    font-size: 0.98rem;
    font-weight: 650;
    color: @error_color;
}
.status-note {
    font-size: 0.86rem;
    opacity: 0.66;
}
.error-note {
    font-size: 0.86rem;
    color: @error_color;
    font-weight: 600;
}
.preset-button {
    border-radius: 999px;
    padding: 5px 14px;
    font-weight: 600;
    min-height: 30px;
}
.preset-active {
    background-color: alpha(@accent_bg_color, 0.20);
    color: @accent_color;
}
.curve-frame {
    border-radius: 14px;
    background-color: alpha(@view_fg_color, 0.03);
    border: 1px solid alpha(@borders, 0.8);
}
.compact-spin {
    font-size: 0.88rem;
    min-height: 30px;
    padding: 2px 4px;
}
.boost-active {
    box-shadow: inset 0 0 0 1px alpha(@accent_bg_color, 0.75);
}
"""


class FanControlApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.window = None

    def do_startup(self):
        Adw.Application.do_startup(self)
        try:
            Gtk.Window.set_default_icon_name(APP_ID)
        except Exception:
            pass
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS.encode("utf-8"))
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.DEFAULT)

    def do_activate(self):
        if self.window is None:
            self.window = FanControlWindow(application=self)
        self.window.present()

    def do_shutdown(self):
        if self.window is not None:
            self.window._alive = False
        Adw.Application.do_shutdown(self)


def main():
    app = FanControlApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
