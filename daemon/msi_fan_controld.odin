package msi_fan_controld

// Privileged helper daemon for MSI Fan Control.
//
// Runs as root on the system bus.  It talks to the msi-ec kernel driver for
// fan modes, temperatures, fan RPM and Cooler Boost, and uses the ACPI EC
// debugfs interface for the fan curve tables (only on the verified
// Prestige 15 A10SC layout, EC firmware 16S3EMS1.x).

import "base:runtime"
import "core:c"
import "core:encoding/json"
import "core:fmt"
import "core:mem"
import "core:os"
import "core:slice"
import "core:strconv"
import "core:strings"

// ----------------------------------------------------------------- systemd sd-bus FFI

foreign import libsystemd "system:systemd"

Bus :: struct {}
Bus_Message :: struct {}
Bus_Slot :: struct {}
Bus_Error :: struct {
	name:      cstring,
	message:   cstring,
	need_free: c.int,
}
Message_Handler :: #type proc "c" (m: ^Bus_Message, userdata: rawptr, ret_error: ^Bus_Error) -> c.int

foreign libsystemd {
	sd_bus_open_system :: proc(ret: ^^Bus) -> c.int ---
	sd_bus_request_name :: proc(bus: ^Bus, name: cstring, flags: u64) -> c.int ---
	sd_bus_add_object :: proc(bus: ^Bus, slot: ^^Bus_Slot, path: cstring, callback: Message_Handler, userdata: rawptr) -> c.int ---
	sd_bus_process :: proc(bus: ^Bus, ret: ^^Bus_Message) -> c.int ---
	sd_bus_wait :: proc(bus: ^Bus, timeout_usec: u64) -> c.int ---
	sd_bus_message_is_method_call :: proc(m: ^Bus_Message, interface: cstring, member: cstring) -> c.int ---
	sd_bus_message_get_member :: proc(m: ^Bus_Message) -> cstring ---
	sd_bus_message_read_basic :: proc(m: ^Bus_Message, kind: u8, p: rawptr) -> c.int ---
	sd_bus_message_new_method_return :: proc(call: ^Bus_Message, m: ^^Bus_Message) -> c.int ---
	sd_bus_message_append_basic :: proc(m: ^Bus_Message, kind: u8, p: rawptr) -> c.int ---
	sd_bus_send :: proc(bus: ^Bus, m: ^Bus_Message, cookie: ^u64) -> c.int ---
	sd_bus_message_unref :: proc(m: ^Bus_Message) -> ^Bus_Message ---
	sd_bus_error_set_const :: proc(e: ^Bus_Error, name: cstring, message: cstring) -> c.int ---
	sd_bus_reply_method_error :: proc(call: ^Bus_Message, e: ^Bus_Error) -> c.int ---
	sd_bus_error_free :: proc(e: ^Bus_Error) ---
	sd_bus_flush_close_unref :: proc(bus: ^Bus) -> ^Bus ---
	sd_bus_slot_unref :: proc(slot: ^Bus_Slot) -> ^Bus_Slot ---
}

// ----------------------------------------------------------------- constants

VERSION      :: "1.0.0"
BUS_NAME     :: "org.msifancontrol.Daemon"
OBJECT_PATH  :: "/org/msifancontrol/Daemon"
IFACE        :: "org.msifancontrol.Daemon1"
ERROR_FAILED :: "org.msifancontrol.Daemon1.Error.Failed"

SYSFS_DIR         :: "/sys/devices/platform/msi-ec"
SYSFS_FW_VERSION  :: SYSFS_DIR + "/fw_version"
SYSFS_FAN_MODE    :: SYSFS_DIR + "/fan_mode"
SYSFS_COOLER      :: SYSFS_DIR + "/cooler_boost"
SYSFS_CPU_TEMP    :: SYSFS_DIR + "/cpu/realtime_temperature"
SYSFS_CPU_RPM     :: SYSFS_DIR + "/cpu/realtime_fan_speed"
SYSFS_GPU_TEMP    :: SYSFS_DIR + "/gpu/realtime_temperature"
SYSFS_GPU_RPM     :: SYSFS_DIR + "/gpu/realtime_fan_speed"

EC_IO_PATH        :: "/sys/kernel/debug/ec/ec0/io"
EC_WRITE_PARAM    :: "/sys/module/ec_sys/parameters/write_support"
MACHINE_ID_PATH   :: "/etc/machine-id"

CONFIG_DIR  :: "/var/lib/msi-fan-control"
CONFIG_FILE :: CONFIG_DIR + "/config.json"

MODEL_NAME          :: "MSI Prestige 15 A10SC (MS-16S3)"
VERIFIED_FW_PREFIX  :: "16S3EMS1."

MIN_SPEED    :: 20
MAX_SPEED    :: 100
MIN_TEMP     :: 35
MAX_TEMP     :: 98
MIN_TEMP_GAP :: 2

MODE_AUTO   :: "auto"
MODE_SILENT :: "silent"
MODE_CUSTOM :: "custom"

// EC register layout verified on the MS-16S3 / 16S3EMS1.103 firmware.
CPU_TEMP_ADDRS  :: [6]i64{0x6A, 0x6B, 0x6C, 0x6D, 0x6E, 0x6F}
CPU_SPEED_ADDRS :: [7]i64{0x72, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78}
GPU_TEMP_ADDRS  :: [6]i64{0x82, 0x83, 0x84, 0x85, 0x86, 0x87}
GPU_SPEED_ADDRS :: [7]i64{0x8A, 0x8B, 0x8C, 0x8D, 0x8E, 0x8F, 0x90}

INTROSPECTION_XML :: `<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">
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
  <interface name="org.freedesktop.DBus.Introspectable">
    <method name="Introspect">
      <arg type="s" name="xml_data" direction="out"/>
    </method>
  </interface>
  <interface name="org.freedesktop.DBus.Peer">
    <method name="Ping"/>
    <method name="GetMachineId">
      <arg type="s" name="machine_uuid" direction="out"/>
    </method>
  </interface>
</node>`

// ----------------------------------------------------------------- data types

Curve :: struct {
	cpu_temps:  [6]int,
	gpu_temps:  [6]int,
	cpu_speeds: [7]int,
	gpu_speeds: [7]int,
}

Curve_Input :: struct {
	cpu_temps:  []int `json:"cpu_temps"`,
	gpu_temps:  []int `json:"gpu_temps"`,
	cpu_speeds: []int `json:"cpu_speeds"`,
	gpu_speeds: []int `json:"gpu_speeds"`,
}

Config_File :: struct {
	version:       int         `json:"version"`,
	desired_mode:  string      `json:"desired_mode"`,
	cooler_boost:  bool        `json:"cooler_boost"`,
	curve:         Curve_Input `json:"curve"`,
}

Preset :: struct {
	id:          string,
	name:        string,
	description: string,
	curve:       Curve,
}

Ec_Write :: struct {
	addr:  i64,
	value: u8,
}

FACTORY_CURVE :: Curve{
	cpu_temps  = [6]int{50, 58, 65, 70, 90, 95},
	gpu_temps  = [6]int{50, 60, 70, 82, 90, 93},
	cpu_speeds = [7]int{45, 58, 65, 72, 80, 85, 100},
	gpu_speeds = [7]int{45, 50, 65, 72, 80, 85, 100},
}

PRESETS :: [4]Preset{
	{
		id = "quiet",
		name = "Quiet",
		description = "Gentle at low temperatures, ramping up under load.",
		curve = Curve{
			cpu_temps  = [6]int{50, 58, 65, 70, 90, 95},
			gpu_temps  = [6]int{50, 60, 70, 82, 90, 93},
			cpu_speeds = [7]int{20, 30, 40, 50, 70, 90, 100},
			gpu_speeds = [7]int{20, 30, 40, 50, 70, 90, 100},
		},
	},
	{
		id = "balanced",
		name = "Balanced",
		description = "The factory fan curve.",
		curve = FACTORY_CURVE,
	},
	{
		id = "performance",
		name = "Performance",
		description = "Stronger airflow for games and heavy workloads.",
		curve = Curve{
			cpu_temps  = [6]int{50, 58, 65, 70, 90, 95},
			gpu_temps  = [6]int{50, 60, 70, 82, 90, 93},
			cpu_speeds = [7]int{55, 65, 75, 85, 95, 100, 100},
			gpu_speeds = [7]int{55, 65, 75, 85, 95, 100, 100},
		},
	},
	{
		id = "max",
		name = "Max",
		description = "100% fan speed at every temperature.",
		curve = Curve{
			cpu_temps  = [6]int{50, 58, 65, 70, 90, 95},
			gpu_temps  = [6]int{50, 60, 70, 82, 90, 93},
			cpu_speeds = [7]int{100, 100, 100, 100, 100, 100, 100},
			gpu_speeds = [7]int{100, 100, 100, 100, 100, 100, 100},
		},
	},
}

Controller :: struct {
	desired_mode: string,
	cooler_boost: bool,
	curve:        Curve,
}

g_ctrl: Controller
g_bus: ^Bus

// ----------------------------------------------------------------- logging

log_info :: proc(format: string, args: ..any) {
	fmt.eprintfln("msi-fan-controld: INFO %s", fmt.aprintf(format, ..args))
}

log_warning :: proc(format: string, args: ..any) {
	fmt.eprintfln("msi-fan-controld: WARNING %s", fmt.aprintf(format, ..args))
}

log_error :: proc(format: string, args: ..any) {
	fmt.eprintfln("msi-fan-controld: ERROR %s", fmt.aprintf(format, ..args))
}

// ----------------------------------------------------------------- file / sysfs helpers

read_sysfs :: proc(path: string) -> (string, bool) {
	data, err := os.read_entire_file(path, context.allocator)
	if err != nil {
		return "", false
	}
	return strings.trim_space(string(data)), true
}

read_int_sysfs :: proc(path: string) -> (int, bool) {
	text, ok := read_sysfs(path)
	if !ok {
		return 0, false
	}
	value, parsed := strconv.parse_int(text)
	if !parsed {
		return 0, false
	}
	return value, true
}

write_sysfs :: proc(path: string, value: string) -> os.Error {
	f, oerr := os.open(path, {.Write})
	if oerr != nil {
		return oerr
	}
	_, werr := os.write(f, transmute([]byte)value)
	cerr := os.close(f)
	if werr != nil {
		return werr
	}
	return cerr
}

driver_loaded :: proc() -> bool {
	return os.exists(SYSFS_FW_VERSION)
}

curve_verified :: proc(fw: string, fw_ok: bool) -> bool {
	return fw_ok && strings.has_prefix(fw, VERIFIED_FW_PREFIX)
}

ec_writable :: proc() -> bool {
	cur, ok := read_sysfs(EC_WRITE_PARAM)
	if !ok || cur != "Y" {
		return false
	}
	f, err := os.open(EC_IO_PATH, {.Read, .Write})
	if err != nil {
		return false
	}
	os.close(f)
	return true
}

// ----------------------------------------------------------------- curve validation / conversion

validate_curve :: proc(spec: Curve_Input) -> (curve: Curve, err: string) {
	check_len :: proc(items: []int, name: string, expected: int) -> string {
		if len(items) != expected {
			return fmt.aprintf("%s must contain exactly %d numbers.", name, expected)
		}
		return ""
	}

	if msg := check_len(spec.cpu_temps, "CPU temperature thresholds", 6); msg != "" {
		return curve, msg
	}
	if msg := check_len(spec.gpu_temps, "GPU temperature thresholds", 6); msg != "" {
		return curve, msg
	}
	if msg := check_len(spec.cpu_speeds, "CPU fan speeds", 7); msg != "" {
		return curve, msg
	}
	if msg := check_len(spec.gpu_speeds, "GPU fan speeds", 7); msg != "" {
		return curve, msg
	}

	for v, i in spec.cpu_temps {
		curve.cpu_temps[i] = v
	}
	for v, i in spec.gpu_temps {
		curve.gpu_temps[i] = v
	}
	for v, i in spec.cpu_speeds {
		curve.cpu_speeds[i] = v
	}
	for v, i in spec.gpu_speeds {
		curve.gpu_speeds[i] = v
	}

	validate_one :: proc(label: string, temps: [6]int, speeds: [7]int) -> string {
		prev_temp := 0
		for temp, i in temps {
			if temp < MIN_TEMP || temp > MAX_TEMP {
				return fmt.aprintf(
					"%s temperature threshold %d must be between %d and %d °C.",
					label, i + 1, MIN_TEMP, MAX_TEMP,
				)
			}
			if i > 0 && temp - prev_temp < MIN_TEMP_GAP {
				return fmt.aprintf(
					"%s temperature thresholds must increase by at least %d °C each.",
					label, MIN_TEMP_GAP,
				)
			}
			prev_temp = temp
		}

		prev_speed := 0
		for speed, i in speeds {
			if speed < MIN_SPEED || speed > MAX_SPEED {
				return fmt.aprintf(
					"%s fan speed %d must be between %d%% and %d%%.",
					label, i + 1, MIN_SPEED, MAX_SPEED,
				)
			}
			if i > 0 && speed < prev_speed {
				return fmt.aprintf(
					"%s fan speeds must not decrease as temperature rises.",
					label,
				)
			}
			prev_speed = speed
		}

		if speeds[6] != 100 {
			return fmt.aprintf("%s fan must run at 100%% in the hottest zone.", label)
		}

		// Zone 0 covers temperatures below temps[0]; zone i (1..6) starts at
		// temps[i-1].  Keep the hot zones fast enough to protect the hardware.
		for i in 0 ..< 7 {
			start := MIN_TEMP if i == 0 else temps[i - 1]
			if start >= 90 && speeds[i] < 85 {
				return fmt.aprintf(
					"%s fan must be at least 85%% from %d °C upward.",
					label, start,
				)
			}
			if start >= 80 && speeds[i] < 60 {
				return fmt.aprintf(
					"%s fan must be at least 60%% from %d °C upward.",
					label, start,
				)
			}
		}
		return ""
	}

	if msg := validate_one("CPU", curve.cpu_temps, curve.cpu_speeds); msg != "" {
		return curve, msg
	}
	if msg := validate_one("GPU", curve.gpu_temps, curve.gpu_speeds); msg != "" {
		return curve, msg
	}
	return curve, ""
}

curve_to_pairs :: proc(curve: Curve) -> [26]Ec_Write {
	out: [26]Ec_Write
	idx := 0
	for addr, i in CPU_TEMP_ADDRS {
		out[idx] = Ec_Write{addr, u8(curve.cpu_temps[i])}
		idx += 1
	}
	for addr, i in CPU_SPEED_ADDRS {
		out[idx] = Ec_Write{addr, u8(curve.cpu_speeds[i])}
		idx += 1
	}
	for addr, i in GPU_TEMP_ADDRS {
		out[idx] = Ec_Write{addr, u8(curve.gpu_temps[i])}
		idx += 1
	}
	for addr, i in GPU_SPEED_ADDRS {
		out[idx] = Ec_Write{addr, u8(curve.gpu_speeds[i])}
		idx += 1
	}
	return out
}

curves_equal :: proc(a, b: ^Curve) -> bool {
	return slice.equal(a.cpu_temps[:], b.cpu_temps[:]) &&
		slice.equal(a.gpu_temps[:], b.gpu_temps[:]) &&
		slice.equal(a.cpu_speeds[:], b.cpu_speeds[:]) &&
		slice.equal(a.gpu_speeds[:], b.gpu_speeds[:])
}

// ----------------------------------------------------------------- EC access

ec_snapshot :: proc() -> (buf: [256]u8, err: string) {
	f, oerr := os.open(EC_IO_PATH, {.Read})
	if oerr != nil {
		return buf, fmt.aprintf("The EC debugfs interface could not be opened: %v", oerr)
	}
	n, rerr := os.read_at(f, buf[:], 0)
	os.close(f)
	if rerr != nil {
		return buf, fmt.aprintf("The EC could not be read: %v", rerr)
	}
	if n != 256 {
		return buf, "The EC returned an unexpected amount of data."
	}
	return buf, ""
}

curve_from_ec :: proc() -> (curve: Curve, err: string) {
	data, serr := ec_snapshot()
	if serr != "" {
		return curve, serr
	}
	for addr, i in CPU_TEMP_ADDRS {
		curve.cpu_temps[i] = int(data[addr])
	}
	for addr, i in CPU_SPEED_ADDRS {
		curve.cpu_speeds[i] = int(data[addr])
	}
	for addr, i in GPU_TEMP_ADDRS {
		curve.gpu_temps[i] = int(data[addr])
	}
	for addr, i in GPU_SPEED_ADDRS {
		curve.gpu_speeds[i] = int(data[addr])
	}
	return curve, ""
}

ec_write_pairs :: proc(pairs: []Ec_Write) -> string {
	for p in pairs {
		f, oerr := os.open(EC_IO_PATH, {.Read, .Write})
		if oerr != nil {
			return fmt.aprintf("EC write failed at 0x%x: %v", p.addr, oerr)
		}
		b := [1]u8{p.value}
		n, werr := os.write_at(f, b[:], p.addr)
		os.close(f)
		if werr != nil {
			return fmt.aprintf("EC write failed at 0x%x: %v", p.addr, werr)
		}
		if n != 1 {
			return fmt.aprintf("EC write failed at 0x%x: short write", p.addr)
		}
	}
	return ""
}

restore_curve_raw :: proc(previous: Curve) {
	pairs := curve_to_pairs(previous)
	// Best-effort rollback; callers report the original failure.
	for p in pairs[:] {
		f, oerr := os.open(EC_IO_PATH, {.Read, .Write})
		if oerr != nil {
			return
		}
		b := [1]u8{p.value}
		_, _ = os.write_at(f, b[:], p.addr)
		os.close(f)
	}
}

write_curve_raw :: proc(curve: Curve) -> string {
	// Snapshot first so a partial write can be rolled back to real old bytes.
	previous, perr := curve_from_ec()
	if perr != "" {
		return perr
	}
	pairs := curve_to_pairs(curve)
	if werr := ec_write_pairs(pairs[:]); werr != "" {
		restore_curve_raw(previous)
		return werr
	}
	readback, rerr := curve_from_ec()
	if rerr != "" {
		restore_curve_raw(previous)
		return rerr
	}
	expected := curve
	if !curves_equal(&readback, &expected) {
		restore_curve_raw(previous)
		return "The EC did not accept the fan curve (verification failed)."
	}
	return ""
}

// ----------------------------------------------------------------- hardware actions

require_driver :: proc() -> string {
	if !driver_loaded() {
		return "The msi-ec kernel driver is not loaded. Install it and restart the fan helper."
	}
	return ""
}

set_fan_mode :: proc(value: string) -> string {
	if derr := require_driver(); derr != "" {
		return derr
	}
	if werr := write_sysfs(SYSFS_FAN_MODE, value); werr != nil {
		return fmt.aprintf("Could not set fan mode to %s: %v", value, werr)
	}
	raw, ok := read_sysfs(SYSFS_FAN_MODE)
	if !ok || raw != value {
		reported := raw if ok else "unknown"
		return fmt.aprintf("The EC did not accept fan mode '%s' (it reports '%s').", value, reported)
	}
	return ""
}

set_cooler_boost_hw :: proc(enabled: bool) -> string {
	if derr := require_driver(); derr != "" {
		return derr
	}
	value := "on" if enabled else "off"
	if werr := write_sysfs(SYSFS_COOLER, value); werr != nil {
		return fmt.aprintf("Could not change Cooler Boost: %v", werr)
	}
	raw, ok := read_sysfs(SYSFS_COOLER)
	if !ok || raw != value {
		reported := raw if ok else "unknown"
		return fmt.aprintf("The EC did not accept Cooler Boost '%s' (it reports '%s').", value, reported)
	}
	return ""
}

apply_curve_hw :: proc(curve: Curve) -> string {
	if derr := require_driver(); derr != "" {
		return derr
	}
	fw, fw_ok := read_sysfs(SYSFS_FW_VERSION)
	if !curve_verified(fw, fw_ok) {
		reported := fw if fw_ok && len(fw) > 0 else "unknown"
		return fmt.aprintf(
			"Custom fan curves are only verified for the MSI Prestige 15 A10SC (EC firmware 16S3EMS1.x); this EC reports %s.",
			reported,
		)
	}
	if !ec_writable() {
		return "EC write access is not available. The fan helper could not open the EC debugfs interface (/sys/kernel/debug/ec/ec0/io)."
	}

	prev_raw, prev_raw_ok := read_sysfs(SYSFS_FAN_MODE)
	if !prev_raw_ok {
		prev_raw = "auto"
	}
	prev_curve, perr := curve_from_ec()
	if perr != "" {
		return perr
	}

	if werr := write_curve_raw(curve); werr != "" {
		return werr
	}
	if merr := set_fan_mode("advanced"); merr != "" {
		// Put the old curve and mode back.
		restore_curve_raw(prev_curve)
		if prev_raw == "auto" || prev_raw == "silent" || prev_raw == "basic" || prev_raw == "advanced" {
			_ = set_fan_mode(prev_raw)
		}
		return merr
	}
	return ""
}

// ----------------------------------------------------------------- config persistence

write_json_string :: proc(b: ^strings.Builder, s: string) {
	hex := "0123456789abcdef"
	strings.write_byte(b, '"')
	for i := 0; i < len(s); i += 1 {
		ch := s[i]
		switch ch {
		case '"':
			strings.write_string(b, `\"`)
		case '\\':
			strings.write_string(b, `\\`)
		case '\n':
			strings.write_string(b, `\n`)
		case '\r':
			strings.write_string(b, `\r`)
		case '\t':
			strings.write_string(b, `\t`)
		case:
			if ch < 0x20 {
				strings.write_string(b, `\u00`)
				strings.write_byte(b, hex[ch >> 4])
				strings.write_byte(b, hex[ch & 0x0F])
			} else {
				strings.write_byte(b, ch)
			}
		}
	}
	strings.write_byte(b, '"')
}

write_int_array :: proc(b: ^strings.Builder, items: []int) {
	strings.write_byte(b, '[')
	for v, i in items {
		if i > 0 {
			strings.write_byte(b, ',')
		}
		strings.write_int(b, v)
	}
	strings.write_byte(b, ']')
}

write_curve_json :: proc(b: ^strings.Builder, curve_in: Curve) {
	curve := curve_in
	strings.write_string(b, `{"cpu_temps":`)
	write_int_array(b, curve.cpu_temps[:])
	strings.write_string(b, `,"gpu_temps":`)
	write_int_array(b, curve.gpu_temps[:])
	strings.write_string(b, `,"cpu_speeds":`)
	write_int_array(b, curve.cpu_speeds[:])
	strings.write_string(b, `,"gpu_speeds":`)
	write_int_array(b, curve.gpu_speeds[:])
	strings.write_byte(b, '}')
}

load_config :: proc() {
	g_ctrl.desired_mode = MODE_AUTO
	g_ctrl.cooler_boost = false
	g_ctrl.curve = FACTORY_CURVE

	data, rerr := os.read_entire_file(CONFIG_FILE, context.allocator)
	if rerr != nil {
		if !os.exists(CONFIG_FILE) {
			save_config()
		} else {
			log_warning("Ignoring unreadable config: %v", rerr)
		}
		return
	}

	cfg: Config_File
	if uerr := json.unmarshal(data, &cfg); uerr != nil {
		log_warning("Ignoring unreadable config: %v", uerr)
		return
	}

	switch cfg.desired_mode {
	case MODE_SILENT:
		g_ctrl.desired_mode = MODE_SILENT
	case MODE_CUSTOM:
		g_ctrl.desired_mode = MODE_CUSTOM
	case:
		g_ctrl.desired_mode = MODE_AUTO
	}
	g_ctrl.cooler_boost = cfg.cooler_boost

	curve, verr := validate_curve(cfg.curve)
	if verr == "" {
		g_ctrl.curve = curve
	} else {
		log_warning("Saved fan curve is invalid (%s); using factory curve", verr)
		g_ctrl.curve = FACTORY_CURVE
	}
}

save_config :: proc() {
	b := strings.builder_make()
	strings.write_string(&b, "{\n  \"version\": 1,\n  \"desired_mode\": ")
	write_json_string(&b, g_ctrl.desired_mode)
	strings.write_string(&b, ",\n  \"cooler_boost\": ")
	strings.write_string(&b, "true" if g_ctrl.cooler_boost else "false")
	strings.write_string(&b, ",\n  \"curve\": ")
	write_curve_json(&b, g_ctrl.curve)
	strings.write_string(&b, "\n}\n")
	payload := strings.to_string(b)

	if !os.exists(CONFIG_DIR) {
		if derr := os.make_directory_all(CONFIG_DIR, os.perm(0o700)); derr != nil {
			log_warning("Could not create config directory: %v", derr)
			return
		}
	}
	_ = os.chmod(CONFIG_DIR, os.perm(0o700))

	tmp_path := CONFIG_FILE + ".tmp"
	f, oerr := os.open(tmp_path, {.Write, .Create, .Trunc}, os.perm(0o600))
	if oerr != nil {
		log_warning("Could not save config: %v", oerr)
		return
	}
	_, werr := os.write(f, transmute([]byte)payload)
	serr := os.sync(f)
	cerr := os.close(f)
	if werr != nil || serr != nil || cerr != nil {
		_ = os.remove(tmp_path)
		log_warning("Could not save config: write failed")
		return
	}
	_ = os.chmod(tmp_path, os.perm(0o600))
	if rerr := os.rename(tmp_path, CONFIG_FILE); rerr != nil {
		_ = os.remove(tmp_path)
		log_warning("Could not save config: %v", rerr)
	}
}

// ----------------------------------------------------------------- startup

enable_ec_write :: proc() {
	cur, ok := read_sysfs(EC_WRITE_PARAM)
	if !ok {
		log_warning("Could not read ec_sys write_support parameter")
		return
	}
	if cur == "Y" {
		return
	}
	if werr := write_sysfs(EC_WRITE_PARAM, "Y"); werr != nil {
		log_warning("Could not enable ec_sys write_support: %v", werr)
		return
	}
	log_info("Enabled ec_sys write_support for this boot")
}

restore_startup_state :: proc() {
	if !driver_loaded() {
		log_warning("msi-ec driver not loaded; starting in read-only mode")
		return
	}
	mode := g_ctrl.desired_mode
	err := ""
	if mode == MODE_CUSTOM {
		err = apply_curve_hw(g_ctrl.curve)
	} else if mode == MODE_AUTO || mode == MODE_SILENT {
		err = set_fan_mode(mode)
	} else {
		err = set_fan_mode(MODE_AUTO)
	}
	if err != "" {
		log_warning("Could not restore fan mode '%s': %s", mode, err)
	}

	if cerr := set_cooler_boost_hw(g_ctrl.cooler_boost); cerr != "" {
		log_warning("Could not restore Cooler Boost: %s", cerr)
	}
	log_info("Startup settings restored (mode=%s, cool=%v)", mode, g_ctrl.cooler_boost)
}

init_controller :: proc() {
	load_config()
	enable_ec_write()
	restore_startup_state()
}

// ----------------------------------------------------------------- state JSON

add_error_json :: proc(b: ^strings.Builder, first: ^bool, message: string) {
	if !first^ {
		strings.write_byte(b, ',')
	}
	first^ = false
	write_json_string(b, message)
}

build_state_json :: proc() -> string {
	b := strings.builder_make()

	driver := driver_loaded()
	fw := ""
	fw_ok := false
	raw_mode := ""
	raw_mode_ok := false
	cooler_raw := ""
	cooler_ok := false
	cpu_temp, cpu_temp_ok := 0, false
	cpu_rpm, cpu_rpm_ok := 0, false
	gpu_temp, gpu_temp_ok := 0, false
	gpu_rpm, gpu_rpm_ok := 0, false

	if driver {
		fw, fw_ok = read_sysfs(SYSFS_FW_VERSION)
		raw_mode, raw_mode_ok = read_sysfs(SYSFS_FAN_MODE)
		cooler_raw, cooler_ok = read_sysfs(SYSFS_COOLER)
		cpu_temp, cpu_temp_ok = read_int_sysfs(SYSFS_CPU_TEMP)
		cpu_rpm, cpu_rpm_ok = read_int_sysfs(SYSFS_CPU_RPM)
		gpu_temp, gpu_temp_ok = read_int_sysfs(SYSFS_GPU_TEMP)
		gpu_rpm, gpu_rpm_ok = read_int_sysfs(SYSFS_GPU_RPM)
	}

	verified := curve_verified(fw, fw_ok)
	writable := false
	if driver {
		writable = ec_writable()
	}
	curve_supported := driver && verified && writable

	current_curve: Curve
	current_curve_ok := false
	if driver && verified && os.exists(EC_IO_PATH) {
		c, cerr := curve_from_ec()
		if cerr == "" {
			current_curve = c
			current_curve_ok = true
		}
	}

	app_mode := "unavailable"
	if raw_mode_ok && len(raw_mode) > 0 {
		app_mode = "custom" if raw_mode == "advanced" else raw_mode
	}
	gpu_active := (gpu_temp_ok && gpu_temp > 0) || (gpu_rpm_ok && gpu_rpm > 0)

	strings.write_string(&b, "{\"ok\":")
	strings.write_string(&b, "true" if driver else "false")
	strings.write_string(&b, ",\"version\":")
	write_json_string(&b, VERSION)
	strings.write_string(&b, ",\"hardware\":{\"model\":")
	write_json_string(&b, MODEL_NAME)
	strings.write_string(&b, ",\"firmware\":")
	if fw_ok {
		write_json_string(&b, fw)
	} else {
		strings.write_string(&b, "null")
	}
	strings.write_string(&b, ",\"driver_loaded\":")
	strings.write_string(&b, "true" if driver else "false")
	strings.write_string(&b, ",\"ec_writable\":")
	strings.write_string(&b, "true" if writable else "false")
	strings.write_string(&b, ",\"curve_supported\":")
	strings.write_string(&b, "true" if curve_supported else "false")
	strings.write_string(&b, "}")

	strings.write_string(&b, ",\"readings\":{\"cpu_temp\":")
	if cpu_temp_ok {
		strings.write_int(&b, cpu_temp)
	} else {
		strings.write_string(&b, "null")
	}
	strings.write_string(&b, ",\"cpu_rpm\":")
	if cpu_rpm_ok {
		strings.write_int(&b, cpu_rpm)
	} else {
		strings.write_string(&b, "null")
	}
	strings.write_string(&b, ",\"gpu_temp\":")
	if gpu_temp_ok {
		strings.write_int(&b, gpu_temp)
	} else {
		strings.write_string(&b, "null")
	}
	strings.write_string(&b, ",\"gpu_rpm\":")
	if gpu_rpm_ok {
		strings.write_int(&b, gpu_rpm)
	} else {
		strings.write_string(&b, "null")
	}
	strings.write_string(&b, ",\"gpu_active\":")
	strings.write_string(&b, "true" if gpu_active else "false")
	strings.write_string(&b, "}")

	strings.write_string(&b, ",\"mode\":")
	write_json_string(&b, app_mode)
	strings.write_string(&b, ",\"fan_mode_raw\":")
	if raw_mode_ok {
		write_json_string(&b, raw_mode)
	} else {
		strings.write_string(&b, "null")
	}
	strings.write_string(&b, ",\"cooler_boost\":")
	strings.write_string(&b, "true" if (cooler_ok && cooler_raw == "on") else "false")

	strings.write_string(&b, ",\"curve\":")
	if current_curve_ok {
		write_curve_json(&b, current_curve)
	} else {
		strings.write_string(&b, "null")
	}
	strings.write_string(&b, ",\"saved_curve\":")
	write_curve_json(&b, g_ctrl.curve)
	strings.write_string(&b, ",\"factory_curve\":")
	write_curve_json(&b, FACTORY_CURVE)

	strings.write_string(&b, ",\"presets\":[")
	for preset, idx in PRESETS {
		if idx > 0 {
			strings.write_byte(&b, ',')
		}
		strings.write_string(&b, "{\"id\":")
		write_json_string(&b, preset.id)
		strings.write_string(&b, ",\"name\":")
		write_json_string(&b, preset.name)
		strings.write_string(&b, ",\"description\":")
		write_json_string(&b, preset.description)
		strings.write_string(&b, ",\"curve\":")
		write_curve_json(&b, preset.curve)
		strings.write_byte(&b, '}')
	}
	strings.write_byte(&b, ']')

	strings.write_string(&b, ",\"desired_mode\":")
	write_json_string(&b, g_ctrl.desired_mode)

	strings.write_string(&b, ",\"errors\":[")
	first_error := true
	if !driver {
		add_error_json(&b, &first_error, "The msi-ec kernel driver is not loaded.")
	} else if !verified {
		reported := fw if fw_ok && len(fw) > 0 else "unknown"
		add_error_json(
			&b, &first_error,
			fmt.aprintf("Custom curves are not verified for EC firmware %s.", reported),
		)
	} else if !writable {
		add_error_json(&b, &first_error, "EC write access is unavailable; custom curves are disabled.")
	}
	strings.write_byte(&b, ']')

	strings.write_byte(&b, '}')
	return strings.to_string(b)
}

// ----------------------------------------------------------------- controller actions

controller_set_mode :: proc(mode: string) -> string {
	if mode != MODE_AUTO && mode != MODE_SILENT && mode != MODE_CUSTOM {
		return fmt.aprintf("Unknown fan mode: '%s'.", mode)
	}
	if mode == MODE_CUSTOM {
		curve, verr := validate_curve(Curve_Input{
			cpu_temps  = g_ctrl.curve.cpu_temps[:],
			gpu_temps  = g_ctrl.curve.gpu_temps[:],
			cpu_speeds = g_ctrl.curve.cpu_speeds[:],
			gpu_speeds = g_ctrl.curve.gpu_speeds[:],
		})
		if verr != "" {
			return verr
		}
		if err := apply_curve_hw(curve); err != "" {
			return err
		}
		g_ctrl.curve = curve
	} else {
		if err := set_fan_mode(mode); err != "" {
			return err
		}
	}
	// Never store the D-Bus argument string itself: it is owned by the
	// incoming message and is freed as soon as this call returns.  Store
	// one of the static constants instead.
	switch mode {
	case MODE_SILENT:
		g_ctrl.desired_mode = MODE_SILENT
	case MODE_CUSTOM:
		g_ctrl.desired_mode = MODE_CUSTOM
	case:
		g_ctrl.desired_mode = MODE_AUTO
	}
	save_config()
	return ""
}

controller_set_cooler_boost :: proc(enabled: bool) -> string {
	if err := set_cooler_boost_hw(enabled); err != "" {
		return err
	}
	g_ctrl.cooler_boost = enabled
	save_config()
	return ""
}

apply_curve_struct :: proc(curve: Curve) -> string {
	if err := apply_curve_hw(curve); err != "" {
		return err
	}
	g_ctrl.curve = curve
	g_ctrl.desired_mode = MODE_CUSTOM
	save_config()
	return ""
}

controller_apply_curve :: proc(spec: Curve_Input) -> string {
	curve, verr := validate_curve(spec)
	if verr != "" {
		return verr
	}
	return apply_curve_struct(curve)
}

controller_apply_preset :: proc(preset_id: string) -> string {
	for preset in PRESETS {
		if preset.id == preset_id {
			return apply_curve_struct(preset.curve)
		}
	}
	return fmt.aprintf("Unknown preset: '%s'.", preset_id)
}

controller_restore_defaults :: proc() -> string {
	if derr := require_driver(); derr != "" {
		return derr
	}
	// Order matters: leave custom mode first, then restore the table.
	if err := set_fan_mode(MODE_AUTO); err != "" {
		return err
	}
	fw, fw_ok := read_sysfs(SYSFS_FW_VERSION)
	if curve_verified(fw, fw_ok) && ec_writable() {
		if werr := write_curve_raw(FACTORY_CURVE); werr != "" {
			log_warning("Could not restore factory curve table: %s", werr)
			return werr
		}
	}
	if err := set_cooler_boost_hw(false); err != "" {
		return err
	}
	g_ctrl.desired_mode = MODE_AUTO
	g_ctrl.cooler_boost = false
	g_ctrl.curve = FACTORY_CURVE
	save_config()
	return ""
}

// ----------------------------------------------------------------- D-Bus replies

reply_string :: proc(call: ^Bus_Message, value: string) -> c.int {
	cstr, cerr := strings.clone_to_cstring(value)
	if cerr != nil {
		return send_error_named(call, "org.freedesktop.DBus.Error.NoMemory", "Out of memory.")
	}
	reply: ^Bus_Message
	r := sd_bus_message_new_method_return(call, &reply)
	if r < 0 {
		log_error("new_method_return failed: %d", r)
		return 1
	}
	r = sd_bus_message_append_basic(reply, 's', rawptr(cstr))
	if r < 0 {
		log_error("append_basic failed: %d", r)
		sd_bus_message_unref(reply)
		return send_error(call, "The fan helper produced an internal error.")
	}
	r = sd_bus_send(g_bus, reply, nil)
	if r < 0 {
		log_error("sd_bus_send failed: %d", r)
	}
	sd_bus_message_unref(reply)
	return 1
}

reply_empty :: proc(call: ^Bus_Message) -> c.int {
	reply: ^Bus_Message
	r := sd_bus_message_new_method_return(call, &reply)
	if r < 0 {
		log_error("new_method_return failed: %d", r)
		return 1
	}
	r = sd_bus_send(g_bus, reply, nil)
	if r < 0 {
		log_error("sd_bus_send failed: %d", r)
	}
	sd_bus_message_unref(reply)
	return 1
}

send_error_named :: proc(call: ^Bus_Message, name: string, message: string) -> c.int {
	err: Bus_Error
	cname, _ := strings.clone_to_cstring(name)
	cmsg, _ := strings.clone_to_cstring(message)
	sd_bus_error_set_const(&err, cname, cmsg)
	r := sd_bus_reply_method_error(call, &err)
	if r < 0 {
		log_error("reply_method_error failed: %d", r)
	}
	sd_bus_error_free(&err)
	return 1
}

send_error :: proc(call: ^Bus_Message, message: string) -> c.int {
	return send_error_named(call, ERROR_FAILED, message)
}

read_string_arg :: proc(m: ^Bus_Message) -> (string, bool) {
	cstr: cstring
	r := sd_bus_message_read_basic(m, 's', rawptr(&cstr))
	if r <= 0 || cstr == nil {
		return "", false
	}
	return string(cstr), true
}

read_bool_arg :: proc(m: ^Bus_Message) -> (bool, bool) {
	value: i32
	r := sd_bus_message_read_basic(m, 'b', rawptr(&value))
	if r <= 0 {
		return false, false
	}
	return value != 0, true
}

reply_state :: proc(m: ^Bus_Message) -> c.int {
	return reply_string(m, build_state_json())
}

// ----------------------------------------------------------------- D-Bus request handler

message_handler :: proc "c" (m: ^Bus_Message, userdata: rawptr, ret_error: ^Bus_Error) -> c.int {
	context = runtime.default_context()
	arena: mem.Dynamic_Arena
	mem.dynamic_arena_init(&arena)
	defer mem.dynamic_arena_destroy(&arena)
	context.allocator = mem.dynamic_arena_allocator(&arena)

	if sd_bus_message_is_method_call(m, IFACE, "GetState") > 0 {
		return reply_state(m)
	}

	if sd_bus_message_is_method_call(m, IFACE, "SetMode") > 0 {
		mode, ok := read_string_arg(m)
		if !ok {
			return send_error(m, "Expected a string mode argument.")
		}
		if err := controller_set_mode(mode); err != "" {
			log_warning("SetMode failed: %s", err)
			return send_error(m, err)
		}
		return reply_state(m)
	}

	if sd_bus_message_is_method_call(m, IFACE, "SetCoolerBoost") > 0 {
		enabled, ok := read_bool_arg(m)
		if !ok {
			return send_error(m, "Expected a boolean enabled argument.")
		}
		if err := controller_set_cooler_boost(enabled); err != "" {
			log_warning("SetCoolerBoost failed: %s", err)
			return send_error(m, err)
		}
		return reply_state(m)
	}

	if sd_bus_message_is_method_call(m, IFACE, "ApplyCurve") > 0 {
		spec_json, ok := read_string_arg(m)
		if !ok {
			return send_error(m, "Expected a string curve specification.")
		}
		spec: Curve_Input
		if uerr := json.unmarshal(transmute([]byte)spec_json, &spec); uerr != nil {
			return send_error(m, "The fan curve data could not be parsed.")
		}
		if err := controller_apply_curve(spec); err != "" {
			log_warning("ApplyCurve failed: %s", err)
			return send_error(m, err)
		}
		return reply_state(m)
	}

	if sd_bus_message_is_method_call(m, IFACE, "ApplyPreset") > 0 {
		preset_id, ok := read_string_arg(m)
		if !ok {
			return send_error(m, "Expected a string preset id.")
		}
		if err := controller_apply_preset(preset_id); err != "" {
			log_warning("ApplyPreset failed: %s", err)
			return send_error(m, err)
		}
		return reply_state(m)
	}

	if sd_bus_message_is_method_call(m, IFACE, "RestoreDefaults") > 0 {
		if err := controller_restore_defaults(); err != "" {
			log_warning("RestoreDefaults failed: %s", err)
			return send_error(m, err)
		}
		return reply_state(m)
	}

	if sd_bus_message_is_method_call(m, "org.freedesktop.DBus.Introspectable", "Introspect") > 0 {
		return reply_string(m, INTROSPECTION_XML)
	}

	if sd_bus_message_is_method_call(m, "org.freedesktop.DBus.Peer", "Ping") > 0 {
		return reply_empty(m)
	}

	if sd_bus_message_is_method_call(m, "org.freedesktop.DBus.Peer", "GetMachineId") > 0 {
		machine_id, ok := read_sysfs(MACHINE_ID_PATH)
		if !ok || len(machine_id) == 0 {
			return send_error_named(m, "org.freedesktop.DBus.Error.Failed", "Could not read machine id.")
		}
		return reply_string(m, machine_id)
	}

	member_cstr := sd_bus_message_get_member(m)
	member := string(member_cstr) if member_cstr != nil else "unknown"
	return send_error_named(
		m,
		"org.freedesktop.DBus.Error.UnknownMethod",
		fmt.aprintf("Unknown method: %s", member),
	)
}

// ----------------------------------------------------------------- main

main :: proc() {
	log_info("msi-fan-controld %s starting", VERSION)
	init_controller()

	r := sd_bus_open_system(&g_bus)
	if r < 0 {
		log_error("Could not connect to the system bus: %d", r)
		os.exit(1)
	}
	defer sd_bus_flush_close_unref(g_bus)

	r = sd_bus_request_name(g_bus, BUS_NAME, 0)
	if r < 0 {
		log_error("Could not acquire bus name %s: %d", BUS_NAME, r)
		os.exit(1)
	}

	slot: ^Bus_Slot
	r = sd_bus_add_object(g_bus, &slot, OBJECT_PATH, message_handler, nil)
	if r < 0 {
		log_error("Could not register D-Bus object %s: %d", OBJECT_PATH, r)
		os.exit(1)
	}
	defer sd_bus_slot_unref(slot)

	log_info("Ready on %s", BUS_NAME)
	for {
		r = sd_bus_process(g_bus, nil)
		if r < 0 {
			log_error("Bus process error: %d", r)
			break
		}
		if r > 0 {
			continue
		}
		r = sd_bus_wait(g_bus, 250_000)
		if r < 0 {
			log_error("Bus wait error: %d", r)
			break
		}
	}
}
