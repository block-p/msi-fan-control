#!/usr/bin/env python3
"""Privileged helper daemon for MSI Fan Control.

Runs as root on the system bus.  It talks to the msi-ec kernel driver for fan
modes, temperatures, fan RPM and Cooler Boost, and uses the ACPI EC debugfs
interface for the fan curve tables (only on the verified Prestige 15 A10SC
layout, EC firmware 16S3EMS1.x).
"""

import json
import logging
import os
import pathlib
import shutil
import signal
import subprocess
import tempfile

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

VERSION = "1.0.0"
BUS_NAME = "org.msifancontrol.Daemon"
OBJECT_PATH = "/org/msifancontrol/Daemon"
IFACE = "org.msifancontrol.Daemon1"

SYSFS = pathlib.Path("/sys/devices/platform/msi-ec")
EC_IO = pathlib.Path("/sys/kernel/debug/ec/ec0/io")
EC_WRITE_PARAM = pathlib.Path("/sys/module/ec_sys/parameters/write_support")
CONFIG_DIR = pathlib.Path("/var/lib/msi-fan-control")
CONFIG_FILE = CONFIG_DIR / "config.json"

MODEL_NAME = "MSI Prestige 15 A10SC (MS-16S3)"
VERIFIED_FW_PREFIX = "16S3EMS1."

# EC register layout verified on the MS-16S3 / 16S3EMS1.103 firmware.
CPU_TEMP_ADDRS = list(range(0x6A, 0x70))   # six temperature thresholds
CPU_SPEED_ADDRS = list(range(0x72, 0x79))  # seven fan speed levels
GPU_TEMP_ADDRS = list(range(0x82, 0x88))
GPU_SPEED_ADDRS = list(range(0x8A, 0x91))

MIN_SPEED = 20
MAX_SPEED = 100
MIN_TEMP = 35
MAX_TEMP = 98
MIN_TEMP_GAP = 2
CURVE_KEYS = ("cpu_temps", "gpu_temps", "cpu_speeds", "gpu_speeds")

FACTORY_CURVE = {
    "cpu_temps": [50, 58, 65, 70, 90, 95],
    "gpu_temps": [50, 60, 70, 82, 90, 93],
    "cpu_speeds": [45, 58, 65, 72, 80, 85, 100],
    "gpu_speeds": [45, 50, 65, 72, 80, 85, 100],
}

def _preset_curve(cpu_speeds, gpu_speeds):
    return {
        "cpu_temps": list(FACTORY_CURVE["cpu_temps"]),
        "gpu_temps": list(FACTORY_CURVE["gpu_temps"]),
        "cpu_speeds": list(cpu_speeds),
        "gpu_speeds": list(gpu_speeds),
    }

PRESETS = [
    {
        "id": "quiet",
        "name": "Quiet",
        "description": "Gentle at low temperatures, ramping up under load.",
        "curve": _preset_curve(
            [20, 30, 40, 50, 70, 90, 100],
            [20, 30, 40, 50, 70, 90, 100],
        ),
    },
    {
        "id": "balanced",
        "name": "Balanced",
        "description": "The factory fan curve.",
        "curve": _preset_curve(
            FACTORY_CURVE["cpu_speeds"],
            FACTORY_CURVE["gpu_speeds"],
        ),
    },
    {
        "id": "performance",
        "name": "Performance",
        "description": "Stronger airflow for games and heavy workloads.",
        "curve": _preset_curve(
            [55, 65, 75, 85, 95, 100, 100],
            [55, 65, 75, 85, 95, 100, 100],
        ),
    },
    {
        "id": "max",
        "name": "Max",
        "description": "100% fan speed at every temperature.",
        "curve": _preset_curve([100] * 7, [100] * 7),
    },
]
PRESET_BY_ID = {p["id"]: p for p in PRESETS}

FAN_MODE_TO_APP = {
    "auto": "auto",
    "silent": "silent",
    "advanced": "custom",
    "basic": "basic",
}

APP_TO_FAN_MODE = {
    "auto": "auto",
    "silent": "silent",
    "custom": "advanced",
}

IFACE_XML = """
<node>
  <interface name="org.msifancontrol.Daemon1">
    <method name="GetState">
      <arg type="s" name="state_json" direction="out"/>
    </method>
    <method name="SetMode">
      <arg type="s" name="mode" direction="in"/>
      <arg type="s" name="state_json" direction="out"/>
    </method>
    <method name="SetCoolerBoost">
      <arg type="b" name="enabled" direction="in"/>
      <arg type="s" name="state_json" direction="out"/>
    </method>
    <method name="ApplyCurve">
      <arg type="s" name="spec_json" direction="in"/>
      <arg type="s" name="state_json" direction="out"/>
    </method>
    <method name="ApplyPreset">
      <arg type="s" name="preset_id" direction="in"/>
      <arg type="s" name="state_json" direction="out"/>
    </method>
    <method name="RestoreDefaults">
      <arg type="s" name="state_json" direction="out"/>
    </method>
  </interface>
</node>
"""

log = logging.getLogger("msi-fan-controld")


class HardwareError(Exception):
    """A user-presentable hardware or validation error."""


def _as_int_list(value, name, length):
    if not isinstance(value, list) or len(value) != length:
        raise HardwareError(f"{name} must contain exactly {length} numbers.")
    out = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise HardwareError(f"{name} must contain whole numbers only.")
        out.append(item)
    return out


def validate_curve(spec):
    """Validate and normalise a curve, returning a fresh dict.

    Safety rules are deliberately enforced here as well as in the UI:
      * speeds stay between 20% and 100%, are non-decreasing, and end at 100%
      * temperature thresholds are strictly increasing (at least 2 °C apart)
      * hot zones keep a safe minimum speed
    """
    if not isinstance(spec, dict):
        raise HardwareError("The fan curve is not in the expected format.")

    curve = {
        "cpu_temps": _as_int_list(spec.get("cpu_temps"), "CPU temperature thresholds", 6),
        "gpu_temps": _as_int_list(spec.get("gpu_temps"), "GPU temperature thresholds", 6),
        "cpu_speeds": _as_int_list(spec.get("cpu_speeds"), "CPU fan speeds", 7),
        "gpu_speeds": _as_int_list(spec.get("gpu_speeds"), "GPU fan speeds", 7),
    }

    for fan in ("cpu", "gpu"):
        label = "CPU" if fan == "cpu" else "GPU"
        temps = curve[f"{fan}_temps"]
        speeds = curve[f"{fan}_speeds"]

        prev = None
        for i, temp in enumerate(temps):
            if temp < MIN_TEMP or temp > MAX_TEMP:
                raise HardwareError(
                    f"{label} temperature threshold {i + 1} must be between "
                    f"{MIN_TEMP} and {MAX_TEMP} °C."
                )
            if prev is not None and temp - prev < MIN_TEMP_GAP:
                raise HardwareError(
                    f"{label} temperature thresholds must increase by at least "
                    f"{MIN_TEMP_GAP} °C each."
                )
            prev = temp

        prev_speed = None
        for i, speed in enumerate(speeds):
            if speed < MIN_SPEED or speed > MAX_SPEED:
                raise HardwareError(
                    f"{label} fan speed {i + 1} must be between "
                    f"{MIN_SPEED}% and {MAX_SPEED}%."
                )
            if prev_speed is not None and speed < prev_speed:
                raise HardwareError(
                    f"{label} fan speeds must not decrease as temperature rises."
                )
            prev_speed = speed

        if speeds[-1] != 100:
            raise HardwareError(
                f"{label} fan must run at 100% in the hottest zone."
            )

        # Zone 0 covers temperatures below temps[0]; zone i (1..6) starts at
        # temps[i-1].  Keep the hot zones fast enough to protect the hardware.
        starts = [MIN_TEMP] + temps
        for i, start in enumerate(starts):
            if start >= 90 and speeds[i] < 85:
                raise HardwareError(
                    f"{label} fan must be at least 85% from {start} °C upward."
                )
            if start >= 80 and speeds[i] < 60:
                raise HardwareError(
                    f"{label} fan must be at least 60% from {start} °C upward."
                )

    return curve


def _read_text(path):
    try:
        return pathlib.Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _write_text(path, value):
    pathlib.Path(path).write_text(value, encoding="utf-8")


class FanController:
    """Owns all EC access and persisted settings."""

    def __init__(self):
        self.config = self._default_config()
        self._load_config()
        self._prepare_environment()
        self._restore_startup_state()

    # ------------------------------------------------------------------ config
    @staticmethod
    def _default_config():
        return {
            "version": 1,
            "desired_mode": "auto",
            "cooler_boost": False,
            "curve": json.loads(json.dumps(FACTORY_CURVE)),
        }

    def _load_config(self):
        try:
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("not an object")
        except FileNotFoundError:
            self._save_config()
            return
        except (OSError, ValueError) as exc:
            log.warning("Ignoring unreadable config: %s", exc)
            return

        mode = raw.get("desired_mode", "auto")
        if mode not in ("auto", "silent", "custom"):
            mode = "auto"
        try:
            curve = validate_curve(raw.get("curve"))
        except HardwareError as exc:
            log.warning("Saved fan curve is invalid (%s); using factory curve", exc)
            curve = json.loads(json.dumps(FACTORY_CURVE))
        self.config = {
            "version": 1,
            "desired_mode": mode,
            "cooler_boost": bool(raw.get("cooler_boost", False)),
            "curve": curve,
        }

    def _save_config(self):
        try:
            CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".config.", dir=str(CONFIG_DIR))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(self.config, handle, indent=2)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(tmp_name, 0o600)
                os.replace(tmp_name, CONFIG_FILE)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError as exc:
            log.warning("Could not save config: %s", exc)

    # ----------------------------------------------------------------- hardware
    @staticmethod
    def _run_helper(argv):
        """Best-effort root helper invocation used on non-systemd systems."""
        try:
            result = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            return result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _prepare_environment(self):
        """Load the kernel driver/debugfs and enable EC raw writes if possible.

        systemd units normally run modprobe/mount before starting the daemon.
        On other init systems the helper is D-Bus activated, so it does the
        same best-effort setup itself.  Failures are never fatal: read-only
        fan modes keep working and custom curve writes stay disabled.
        """
        if os.geteuid() != 0:
            return
        modprobe = shutil.which("modprobe") or "/usr/sbin/modprobe"
        if not self.driver_loaded and os.path.exists(modprobe):
            if self._run_helper([modprobe, "msi-ec"]):
                log.info("Loaded the msi-ec kernel driver")
        if not EC_IO.exists() and os.path.isdir("/sys/kernel/debug"):
            mount = shutil.which("mount") or "/usr/bin/mount"
            if os.path.exists(mount):
                self._run_helper([mount, "-t", "debugfs", "debugfs", "/sys/kernel/debug"])
        self._prepare_ec_write()

    def _prepare_ec_write(self):
        """Enable ec_sys raw writes for this boot (root only).

        ec_sys is built into many distribution kernels, so the module parameter
        can be flipped at runtime.  If ec_sys is a loadable module, load it
        first.  If the parameter is read-only on another kernel, custom curve
        writes simply remain unavailable and are reported as such.
        """
        try:
            current = _read_text(EC_WRITE_PARAM)
            if current is None and os.geteuid() == 0:
                modprobe = shutil.which("modprobe") or "/usr/sbin/modprobe"
                if os.path.exists(modprobe):
                    self._run_helper([modprobe, "ec_sys"])
                    current = _read_text(EC_WRITE_PARAM)
            if current is not None and current != "Y":
                _write_text(EC_WRITE_PARAM, "Y")
                log.info("Enabled ec_sys write_support for this boot")
        except OSError as exc:
            log.warning("Could not enable ec_sys write_support: %s", exc)

    @property
    def driver_loaded(self):
        return (SYSFS / "fw_version").exists()

    @property
    def firmware(self):
        return _read_text(SYSFS / "fw_version")

    @property
    def curve_verified(self):
        fw = self.firmware
        return bool(fw and fw.startswith(VERIFIED_FW_PREFIX))

    def ec_writable(self):
        if _read_text(EC_WRITE_PARAM) != "Y" or not EC_IO.exists():
            return False
        try:
            with open(EC_IO, "r+b", buffering=0):
                return True
        except OSError:
            return False

    def _require_driver(self):
        if not self.driver_loaded:
            raise HardwareError(
                "The msi-ec kernel driver is not loaded. Install it and "
                "restart the fan helper."
            )

    def _require_curve_access(self):
        self._require_driver()
        if not self.curve_verified:
            fw = self.firmware or "unknown"
            raise HardwareError(
                f"Custom fan curves are only verified for the MSI Prestige 15 "
                f"A10SC (EC firmware 16S3EMS1.x); this EC reports {fw}."
            )
        if not self.ec_writable():
            raise HardwareError(
                "EC write access is not available. The fan helper could not "
                "open the EC debugfs interface (/sys/kernel/debug/ec/ec0/io)."
            )

    def _ec_snapshot(self):
        with open(EC_IO, "rb", buffering=0) as handle:
            data = handle.read(256)
        if len(data) != 256:
            raise HardwareError("The EC returned an unexpected amount of data.")
        return data

    def _ec_write(self, writes):
        """Write (address, byte) pairs to the EC, one byte at a time."""
        for addr, value in writes:
            try:
                with open(EC_IO, "r+b", buffering=0) as handle:
                    handle.seek(addr)
                    written = handle.write(bytes([value]))
                if written != 1:
                    raise OSError("short write")
            except OSError as exc:
                raise HardwareError(f"EC write failed at 0x{addr:02x}: {exc}") from exc

    @staticmethod
    def _curve_to_writes(curve):
        return (
            list(zip(CPU_TEMP_ADDRS, curve["cpu_temps"]))
            + list(zip(CPU_SPEED_ADDRS, curve["cpu_speeds"]))
            + list(zip(GPU_TEMP_ADDRS, curve["gpu_temps"]))
            + list(zip(GPU_SPEED_ADDRS, curve["gpu_speeds"]))
        )

    def _curve_from_ec(self):
        data = self._ec_snapshot()
        return {
            "cpu_temps": [data[a] for a in CPU_TEMP_ADDRS],
            "gpu_temps": [data[a] for a in GPU_TEMP_ADDRS],
            "cpu_speeds": [data[a] for a in CPU_SPEED_ADDRS],
            "gpu_speeds": [data[a] for a in GPU_SPEED_ADDRS],
        }

    def _write_curve_raw(self, curve):
        """Write a validated curve to the EC and verify every byte."""
        previous = self._curve_from_ec()
        writes = self._curve_to_writes(curve)
        try:
            self._ec_write(writes)
        except HardwareError:
            self._restore_curve_raw(previous, writes)
            raise
        readback = self._curve_from_ec()
        for key in CURVE_KEYS:
            if readback[key] != curve[key]:
                self._restore_curve_raw(previous, writes)
                raise HardwareError(
                    "The EC did not accept the fan curve (verification failed)."
                )

    def _restore_curve_raw(self, previous_curve, writes):
        """Best-effort rollback of the addresses touched by ``writes``."""
        try:
            old = dict(self._curve_to_writes(previous_curve))
            self._ec_write([(addr, old[addr]) for addr, _value in writes])
        except (OSError, HardwareError):
            pass

    def _set_fan_mode(self, value):
        self._require_driver()
        try:
            _write_text(SYSFS / "fan_mode", value)
        except OSError as exc:
            raise HardwareError(f"Could not set fan mode to {value}: {exc}") from exc
        raw = _read_text(SYSFS / "fan_mode")
        if raw != value:
            raise HardwareError(
                f"The EC did not accept fan mode '{value}' (it reports '{raw}')."
            )

    def _set_cooler_boost(self, enabled):
        self._require_driver()
        value = "on" if enabled else "off"
        try:
            _write_text(SYSFS / "cooler_boost", value)
        except OSError as exc:
            raise HardwareError(f"Could not change Cooler Boost: {exc}") from exc
        raw = _read_text(SYSFS / "cooler_boost")
        if raw != value:
            raise HardwareError(
                f"The EC did not accept Cooler Boost '{value}' (it reports '{raw}')."
            )

    def _apply_curve_hw(self, curve):
        """Write the curve table and switch the EC to the custom fan mode."""
        self._require_curve_access()
        previous_raw_mode = _read_text(SYSFS / "fan_mode") or "auto"
        previous_curve = self._curve_from_ec()

        self._write_curve_raw(curve)
        try:
            self._set_fan_mode("advanced")
        except HardwareError:
            # Put the old curve and mode back.
            try:
                self._ec_write(self._curve_to_writes(previous_curve))
                if previous_raw_mode in ("auto", "silent", "basic", "advanced"):
                    self._set_fan_mode(previous_raw_mode)
            except HardwareError:
                pass
            raise

    def _restore_startup_state(self):
        if not self.driver_loaded:
            log.warning("msi-ec driver not loaded; starting in read-only mode")
            return
        mode = self.config["desired_mode"]
        try:
            if mode == "custom":
                self._apply_curve_hw(self.config["curve"])
            elif mode in ("auto", "silent"):
                self._set_fan_mode(mode)
            else:
                self._set_fan_mode("auto")
        except HardwareError as exc:
            log.warning("Could not restore fan mode '%s': %s", mode, exc)

        try:
            self._set_cooler_boost(self.config["cooler_boost"])
        except HardwareError as exc:
            log.warning("Could not restore Cooler Boost: %s", exc)
        log.info("Startup settings restored (mode=%s, cool=%s)", mode, self.config["cooler_boost"])

    # -------------------------------------------------------------------- state
    def get_state(self):
        driver = self.driver_loaded
        fw = self.firmware if driver else None
        raw_mode = _read_text(SYSFS / "fan_mode") if driver else None
        cooler_raw = _read_text(SYSFS / "cooler_boost") if driver else None
        app_mode = FAN_MODE_TO_APP.get(raw_mode, raw_mode or "unavailable")

        def _int(rel):
            raw = _read_text(SYSFS / rel) if driver else None
            try:
                return int(raw) if raw is not None else None
            except ValueError:
                return None

        cpu_temp = _int("cpu/realtime_temperature")
        cpu_rpm = _int("cpu/realtime_fan_speed")
        gpu_temp = _int("gpu/realtime_temperature")
        gpu_rpm = _int("gpu/realtime_fan_speed")
        gpu_active = bool(
            (gpu_temp is not None and gpu_temp > 0) or (gpu_rpm is not None and gpu_rpm > 0)
        )

        current_curve = None
        if driver and self.curve_verified and EC_IO.exists():
            try:
                current_curve = self._curve_from_ec()
            except (OSError, HardwareError):
                current_curve = None

        errors = []
        if not driver:
            errors.append("The msi-ec kernel driver is not loaded.")
        elif not self.curve_verified:
            errors.append(
                f"Custom curves are not verified for EC firmware {fw or 'unknown'}."
            )
        elif not self.ec_writable():
            errors.append("EC write access is unavailable; custom curves are disabled.")

        return {
            "ok": driver,
            "version": VERSION,
            "hardware": {
                "model": MODEL_NAME,
                "firmware": fw,
                "driver_loaded": driver,
                "ec_writable": self.ec_writable() if driver else False,
                "curve_supported": bool(driver and self.curve_verified and self.ec_writable()),
            },
            "readings": {
                "cpu_temp": cpu_temp,
                "cpu_rpm": cpu_rpm,
                "gpu_temp": gpu_temp,
                "gpu_rpm": gpu_rpm,
                "gpu_active": gpu_active,
            },
            "mode": app_mode,
            "fan_mode_raw": raw_mode,
            "cooler_boost": cooler_raw == "on",
            "curve": current_curve,
            "saved_curve": self.config["curve"],
            "factory_curve": FACTORY_CURVE,
            "presets": PRESETS,
            "desired_mode": self.config["desired_mode"],
            "errors": errors,
        }

    # ------------------------------------------------------------------ actions
    def set_mode(self, mode):
        if mode not in ("auto", "silent", "custom"):
            raise HardwareError(f"Unknown fan mode: {mode!r}.")
        if mode == "custom":
            curve = validate_curve(self.config["curve"])
            self._apply_curve_hw(curve)
            self.config["curve"] = curve
        else:
            self._set_fan_mode(mode)
        self.config["desired_mode"] = mode
        self._save_config()
        return self.get_state()

    def set_cooler_boost(self, enabled):
        self._set_cooler_boost(bool(enabled))
        self.config["cooler_boost"] = bool(enabled)
        self._save_config()
        return self.get_state()

    def apply_curve(self, spec):
        curve = validate_curve(spec)
        self._apply_curve_hw(curve)
        self.config["curve"] = curve
        self.config["desired_mode"] = "custom"
        self._save_config()
        return self.get_state()

    def apply_preset(self, preset_id):
        preset = PRESET_BY_ID.get(preset_id)
        if preset is None:
            raise HardwareError(f"Unknown preset: {preset_id!r}.")
        return self.apply_curve(preset["curve"])

    def restore_defaults(self):
        self._require_driver()
        # Order matters: leave custom mode first, then restore the table.
        self._set_fan_mode("auto")
        if self.curve_verified and self.ec_writable():
            try:
                self._write_curve_raw(FACTORY_CURVE)
            except HardwareError as exc:
                log.warning("Could not restore factory curve table: %s", exc)
                raise
        self._set_cooler_boost(False)
        self.config = self._default_config()
        self._save_config()
        return self.get_state()


class Daemon:
    def __init__(self):
        self.controller = FanController()
        self.loop = GLib.MainLoop()
        self.connection = None
        self.owner_id = None

    def _on_method_call(self, _connection, _sender, _object_path, _interface_name,
                        method_name, parameters, invocation):
        try:
            args = parameters.unpack()
            if method_name == "GetState":
                state = self.controller.get_state()
            elif method_name == "SetMode":
                state = self.controller.set_mode(str(args[0]))
            elif method_name == "SetCoolerBoost":
                state = self.controller.set_cooler_boost(bool(args[0]))
            elif method_name == "ApplyCurve":
                try:
                    spec = json.loads(str(args[0]))
                except (ValueError, TypeError) as exc:
                    raise HardwareError("The fan curve data could not be parsed.") from exc
                state = self.controller.apply_curve(spec)
            elif method_name == "ApplyPreset":
                state = self.controller.apply_preset(str(args[0]))
            elif method_name == "RestoreDefaults":
                state = self.controller.restore_defaults()
            else:
                raise HardwareError(f"Unknown method: {method_name}")
            invocation.return_value(GLib.Variant("(s)", (json.dumps(state),)))
        except HardwareError as exc:
            log.warning("%s failed: %s", method_name, exc)
            invocation.return_dbus_error(
                "org.msifancontrol.Daemon1.Error.Failed", str(exc)
            )
        except Exception as exc:  # keep the service alive on unexpected errors
            log.exception("Unexpected error in %s", method_name)
            invocation.return_dbus_error(
                "org.msifancontrol.Daemon1.Error.Failed",
                f"Unexpected helper error: {exc}",
            )

    def _on_bus_acquired(self, connection, _name):
        self.connection = connection
        node_info = Gio.DBusNodeInfo.new_for_xml(IFACE_XML)
        connection.register_object(
            OBJECT_PATH,
            node_info.interfaces[0],
            self._on_method_call,
            None,
            None,
        )
        log.info("D-Bus object registered at %s", OBJECT_PATH)

    def _on_name_acquired(self, _connection, name):
        log.info("Acquired bus name %s", name)

    def _on_name_lost(self, _connection, name):
        log.error("Lost bus name %s (is another instance running?)", name)
        self.loop.quit()

    def run(self):
        self.owner_id = Gio.bus_own_name(
            Gio.BusType.SYSTEM,
            BUS_NAME,
            Gio.BusNameOwnerFlags.NONE,
            self._on_bus_acquired,
            self._on_name_acquired,
            self._on_name_lost,
        )

        def _quit(_signum=None):
            log.info("Shutting down")
            self.loop.quit()
            return GLib.SOURCE_REMOVE

        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _quit)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _quit)
        log.info("msi-fan-controld %s starting", VERSION)
        self.loop.run()
        if self.owner_id:
            Gio.bus_unown_name(self.owner_id)


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="msi-fan-controld: %(levelname)s %(message)s",
    )
    try:
        Daemon().run()
    except Exception:
        log.exception("Fatal error")
        raise


if __name__ == "__main__":
    main()
