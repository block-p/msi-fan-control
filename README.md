# MSI Fan Control

Fan control for the **MSI Prestige 15 A10SC (MS-16S3 / MS-16S3 EMS1)** on Linux.

The project has a privileged helper daemon and three unprivileged clients:

| Component | Technology | Installed as |
| --- | --- | --- |
| Privileged helper daemon | Odin (sd-bus) or portable Python 3 + PyGObject | `/usr/local/bin/msi-fan-controld` |
| Desktop app | Python 3 + GTK 4 / libadwaita | `/usr/local/bin/msi-fan-control` |
| Cross-desktop tray indicator | Python 3 + PyGObject (StatusNotifierItem + DBusMenu) | `/usr/local/bin/msi-fan-tray` |
| GNOME Shell extension (GNOME 45–49) | JavaScript ESM | `~/.local/share/gnome-shell/extensions/msi-fan-control@msi.local` |
| Out-of-tree EC driver | [`msi-ec`](https://github.com/BeardOverflow/msi-ec) 0.19 via DKMS | kernel module `msi_ec` |

The daemon owns all hardware access. The app, tray and GNOME extension talk to it
over the system D-Bus (`org.msifancontrol.Daemon`), so day-to-day fan changes
never ask for a password.

It works on any classic Linux distribution with D-Bus and either systemd or
direct D-Bus activation, and on any X11/Wayland desktop or window manager that
can run GTK 4 apps and show a StatusNotifierItem tray (or GNOME with the
extension).

## Features

- Live CPU temperature / fan RPM readout and GPU status (shown as inactive when
  the disabled NVIDIA GPU reports nothing).
- Fan modes: **Auto** (firmware curve), **Silent**, and **Custom** (the user
  curve table below).
- **Cooler Boost** switch (forces both fans to maximum speed).
- Interactive CPU and GPU fan-curve editor in the app:
  - drag speed points and temperature thresholds in the graph, or fine-tune
    with the spin buttons;
  - presets: **Quiet**, **Balanced** (factory table), **Performance**, **Max**;
  - **Apply Curve**, **Revert**, live validation messages, **Restore Defaults**.
- GNOME Shell Quick Settings tile + top-bar menu (GNOME 45–49, ESM).
- Cross-desktop **StatusNotifierItem / DBusMenu** tray with the same mode,
  preset, Cooler Boost, Restore Defaults and **Open Fan Control** actions for
  KDE Plasma, XFCE, Cinnamon, MATE, LXQt, Budgie, Deepin, Waybar/Polybar tray
  hosts, and GNOME with an AppIndicator/KStatusNotifierItem extension.
- Optional **Power Mode (CPU)** control in the app and tray when
  `power-profiles-daemon` is available on the system bus (`Power Saver`,
  `Balanced`, `Performance`); the control is hidden automatically when PPD is
  not installed or not running. This is independent of the MSI fan mode.
- Single administrator prompt during installation; automatic D-Bus activation
  after that.

## Fan curve rules

The daemon validates every custom curve and writes it to the EC only on the
verified firmware prefix **`16S3EMS1.`**:

- six temperature thresholds per fan, strictly ascending from **35 °C to 98 °C**,
  at least **2 °C** apart;
- seven fan speeds per fan, **20 % to 100 %**, non-decreasing as temperature
  rises, and the hottest zone must be **100 %**;
- safety floors: **at least 60 %** for zones starting at **80 °C or above**, and
  **at least 85 %** for zones starting at **90 °C or above**.

Factory tables:

| Fan | Temperatures (°C) | Speeds (%) |
| --- | --- | --- |
| CPU | 50, 58, 65, 70, 90, 95 | 45, 58, 65, 72, 80, 85, 100 |
| GPU | 50, 60, 70, 82, 90, 93 | 45, 50, 65, 72, 80, 85, 100 |

Other firmware versions can use Auto, Silent and Cooler Boost, but custom curve
writes stay disabled.

## Requirements

### Hardware and kernel

- MSI Prestige 15 A10SC (MS-16S3). Other MSI laptops using `msi-ec` might work
  for read-only modes, but the EC register offsets and curve tables here are
  specific to this model.
- The [`msi-ec`](https://github.com/BeardOverflow/msi-ec) kernel driver
  (0.19 recommended) installed for the running kernel, for example through
  DKMS. Verify with `dkms status` and `ls /sys/devices/platform/msi-ec`.
- `ec_sys` with `write_support` available for custom curve writes. On kernels
  where `ec_sys` is a module, the daemon loads it at start; where the parameter
  is read-only, custom curves stay disabled while read-only modes keep working.
- `msi-ec` is loaded at boot (the systemd installer writes
  `/etc/modules-load.d/msi-ec.conf`; the daemon also runs `modprobe msi-ec`
  best-effort on non-systemd systems).

### Software

You need Python 3, PyGObject (`gi`) with Gio/GLib, and for the desktop app
GTK 4 + libadwaita typelibs. Package names by distribution:

| Distribution | Daemon + tray | Desktop app |
| --- | --- | --- |
| Debian / Ubuntu | `python3-gi gir1.2-glib-2.0` | `gir1.2-gtk-4.0 gir1.2-adw-1` |
| Fedora | `python3-gobject` | `gtk4 libadwaita` |
| Arch Linux / Manjaro | `python-gobject` | `gtk4 libadwaita` |
| openSUSE | `python3-gobject` | `gtk4 typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1` |
| Alpine Linux | `py3-gobject3` | GTK 4 + libadwaita packages providing the Gtk-4.0/Adw-1 typelibs |
| Void Linux | `python3-gobject` | `gtk4 libadwaita` |

The installer also needs `bash`, `sed` and GNU coreutils (`install`, `mktemp`),
plus `pkexec` (polkit) or `sudo` for the single privileged step. `desktop-file-utils`
and `hicolor-icon-theme` are optional but recommended. On Alpine, install
`bash coreutils` if they are not already present.

For the GNOME Shell extension (optional, GNOME 45–49) you only need GNOME
itself and `gsettings`. On older GNOME versions, or any non-GNOME desktop, use
the tray instead.

Optional: **power-profiles-daemon** (package `power-profiles-daemon` on most
distributions, usually preinstalled on GNOME and KDE) enables the CPU Power
Mode selector in the app and tray. No extra setup is needed; it is read and
changed over the system bus `net.hadess.PowerProfiles` for the active local
session without a password. If PPD is absent or conflicts with another power
daemon, the rest of MSI Fan Control works unchanged.

To build the native Odin daemon instead of using the Python one, install
[Odin](https://odin-lang.org/) and the libsystemd development files
(`libsystemd-dev` on Debian/Ubuntu, `systemd-devel` on Fedora/openSUSE,
`systemd-libs` on Arch) and have `odin` in `PATH` (or set `ODIN_BIN=/path/to/odin`).
Building is optional: the installer automatically falls back to the portable
Python daemon, which implements the same D-Bus API, validation and config file.

## Installation

Run from the repository checkout as your normal desktop user:

```sh
./install.sh
```

You will be asked for your administrator password **once**. The installer:

1. detects GNOME vs. another desktop/window manager;
2. builds the Odin daemon with `odin build ... -file -o:speed` when possible,
   otherwise selects the Python daemon and pins its shebang to a system Python
   that has PyGObject;
3. installs the daemon, app and tray under `/usr/local`, the desktop entry and
   icon under `/usr/local/share`, the D-Bus policy/activation files under
   `/etc/dbus-1/system.d` and `/usr/share/dbus-1/system-services`, and docs under
   `/usr/local/share/doc/msi-fan-control`;
4. on systemd systems installs and starts the hardened
   `msi-fan-controld.service`; on OpenRC/runit/SysV/s6 systems uses direct
   D-Bus activation (`Exec=/usr/local/bin/msi-fan-controld`, no systemd needed)
   and optionally offers OpenRC/runit service files in `contrib/`;
5. on **GNOME** installs the GNOME Shell extension into your user directory and
   adds `msi-fan-control@msi.local` to `org.gnome.shell enabled-extensions`;
   on **every other desktop / window manager** installs an XDG autostart entry
   for `msi-fan-tray` (`~/.config/autostart/org.msifancontrol.Tray.desktop`);
6. verifies the helper with `GetState` and starts the tray when one was installed.

### Options

```text
./install.sh [options]

  --daemon auto|odin|python  Fan helper implementation (default: auto)
  --odin                     Shortcut for --daemon odin
  --python                   Shortcut for --daemon python
  --extension                Install the GNOME Shell extension even if GNOME was not detected
  --no-extension             Do not install the GNOME Shell extension
  --tray                     Install the tray autostart even on GNOME
                             (useful together with an AppIndicator extension)
  --no-tray                  Do not install/restart the tray; removes its autostart
  -h, --help                 Show help
```

Useful environment variables:

- `MSI_FAN_CONTROL_PRIV=pkexec|sudo` — choose the privilege escalation tool.
  By default the installer uses `pkexec` in a graphical session and `sudo` on
  headless/tty/minimal sessions.
- `MSI_FAN_CONTROL_NO_START=1` — install the tray autostart but do not launch
  the tray immediately.
- `ODIN_BIN=/path/to/odin` — explicit Odin compiler path.

### GNOME first login

GNOME Shell only scans extension directories at session start. If the
extension is not listed right after installation, log out and back in (or
reboot) once. It is already enabled in GSettings and will then appear in Quick
Settings and as a top-bar menu. On GNOME with an AppIndicator extension, you
can opt into the SNI tray with `./install.sh --tray` (install both is harmless).

### Updating

Pull the repository and run `./install.sh` again. The user-side extension/tray
files are replaced without root; the privileged files need the usual single
administrator prompt. Existing saved fan settings in `/var/lib/msi-fan-control`
are preserved.

### Uninstalling

```sh
./uninstall.sh
```

This stops and removes the systemd unit (or the D-Bus-activated helper on
non-systemd systems), system files, user extension and tray autostart using a
single `pkexec`/`sudo` prompt. `/var/lib/msi-fan-control` is kept; remove it
manually if you want a clean slate. The `msi-ec` DKMS driver is not removed.

## Using the desktop app

Launch **MSI Fan Control** from the application menu or run `msi-fan-control`.
The app is a normal GTK 4 / libadwaita application, so it runs on X11 or Wayland
under any desktop or window manager with those libraries installed.

- The top cards show CPU temperature/RPM, GPU status, and hardware state
  (driver, EC writability, firmware, active mode).
- **Fan Mode** switches Auto / Silent / Custom. Custom requires a verified EC
  and a valid curve.
- **Cooler Boost** overrides the fan table while active; turn it off to return
  to the selected mode.
- **Fan Curve** edits the CPU or GPU table. Click **Apply Curve** to write the
  curve and switch to Custom mode; **Revert** discards unsaved changes.
  **Restore Defaults…** in the main menu returns to Auto, Cooler Boost off, and
  the factory table.
- **Power Mode** (when `power-profiles-daemon` is available) switches the
  system CPU profile between Power Saver, Balanced and Performance. It talks
  to `net.hadess.PowerProfiles` and does not require the fan helper to be
  running.

## Tray and desktop integration

### GNOME Shell 45–49

The extension adds:

- a **Fan Control** tile in Quick Settings showing the current mode and CPU
  temperature; its check state is Cooler Boost; clicking the tile toggles
  Cooler Boost and the arrow opens the menu;
- a menu with fan modes (check mark on the active mode), curve presets, a
  **Cooler Boost** switch, **Restore Factory Defaults**, and **Open Fan Control**;
- a top-bar status icon that changes with mode/Cooler Boost and opens Quick
  Settings when clicked.

### Other desktops and window managers

`msi-fan-tray` is a standalone StatusNotifierItem (SNI) + DBusMenu process that
only needs Python 3 and PyGObject Gio/GLib — no GTK, AppIndicator library or
desktop-specific code. It registers with `org.kde.StatusNotifierWatcher` (and
`org.freedesktop.StatusNotifierWatcher`) and implements the same menu as the
GNOME extension plus **Quit**, and adds a **Power Mode (CPU)** section (Power
Saver / Balanced / Performance with check marks) whenever
`power-profiles-daemon` is available. Power Mode items remain usable even if
the fan helper service is temporarily unavailable.

It is known to fit these SNI hosts:

- KDE Plasma (system tray)
- XFCE (`xfce4-panel` Status Tray Plugin)
- Cinnamon, MATE, LXQt, Budgie, Deepin
- Waybar (`tray` module) and Polybar (`tray` module) on panels with an SNI host
- GNOME with the AppIndicator/KStatusNotifierItem extension (run
  `./install.sh --tray`, or start `msi-fan-tray` manually)

The tray menu is polled from the daemon and power-profiles-daemon every 2
seconds and updates mode, checkmarks, Cooler Boost, Power Mode and the tooltip.
**Open Fan Control** launches the
installed desktop entry (or `msi-fan-control`), and **Quit** exits the tray for
the current session. A single-instance lock in `$XDG_RUNTIME_DIR` prevents
duplicate tray processes. The tray icon uses the installed
`org.msifancontrol.App` icon from the hicolor theme.

> **Panel requirement:** a tray indicator can only appear if your panel/bar
> provides a StatusNotifierItem host. On a bare window manager with no panel
> and no tray host, use the app launcher or bind `msi-fan-control` to a
> shortcut; the daemon, app and D-Bus API still work normally.

### Mixed / unusual setups

- **Sway/Hyprland/i3/bspwm** with Waybar or Polybar tray: use the tray
  autostart (installed by default because GNOME was not detected). Make sure
  the bar's tray module is enabled.
- **KDE Plasma Wayland/X11**: tray autostart and SNI host work out of the box.
- **XFCE/Cinnamon/MATE/LXQt**: tray autostart works out of the box.
- **GNOME on Wayland or X11**: extension is installed by default; add
  `--tray` if you prefer the SNI tray with an AppIndicator extension.

## D-Bus API

- Bus name: `org.msifancontrol.Daemon` (root only; calls allowed for the
  installing desktop user in `/etc/dbus-1/system.d/org.msifancontrol.Daemon.conf`)
- Object path: `/org/msifancontrol/Daemon`
- Interface: `org.msifancontrol.Daemon1`
- Every method returns a JSON state string `(s)`; failures return
  `org.msifancontrol.Daemon1.Error.Failed`.

| Method | Arguments | Purpose |
| --- | --- | --- |
| `GetState` | — | Read current hardware state, active curve, presets |
| `SetMode` | `(s)` `auto` \| `silent` \| `custom` | Switch EC fan mode (`custom` maps to EC `advanced`) |
| `SetCoolerBoost` | `(b)` | Enable/disable Cooler Boost |
| `ApplyCurve` | `(s)` JSON curve | Validate, write EC curve and enter Custom mode |
| `ApplyPreset` | `(s)` `quiet` \| `balanced` \| `performance` \| `max` | Apply preset curve and enter Custom mode |
| `RestoreDefaults` | — | Auto mode, Cooler Boost off, factory curve |

Example:

```sh
gdbus call --system --dest org.msifancontrol.Daemon \
  --object-path /org/msifancontrol/Daemon \
  --method org.msifancontrol.Daemon1.GetState
```

## Files and service management

| Path | Role |
| --- | --- |
| `/usr/local/bin/msi-fan-controld` | Privileged daemon (Odin binary or Python script) |
| `/usr/local/bin/msi-fan-control` | GTK 4 app |
| `/usr/local/bin/msi-fan-tray` | SNI/DBusMenu tray indicator |
| `/etc/systemd/system/msi-fan-controld.service` | Hardened systemd unit (systemd systems only) |
| `/usr/share/dbus-1/system-services/org.msifancontrol.Daemon.service` | D-Bus activation (systemd or direct `Exec`) |
| `/etc/dbus-1/system.d/org.msifancontrol.Daemon.conf` | D-Bus policy (root owns service, target user may call) |
| `/var/lib/msi-fan-control/config.json` | Saved desired mode, Cooler Boost and curve (root only) |
| `/usr/local/share/applications/org.msifancontrol.App.desktop` | Desktop entry |
| `/usr/local/share/icons/hicolor/scalable/apps/org.msifancontrol.App.svg` | App/tray icon |
| `/usr/local/share/doc/msi-fan-control/` | Documentation and `contrib/` service examples |
| `/etc/modules-load.d/msi-ec.conf` | Loads `msi-ec` at boot (written when available) |
| `~/.local/share/gnome-shell/extensions/msi-fan-control@msi.local` | GNOME extension |
| `~/.config/autostart/org.msifancontrol.Tray.desktop` | Tray autostart on non-GNOME desktops |

Useful commands:

```sh
# systemd systems
systemctl status msi-fan-controld.service
journalctl -u msi-fan-controld.service   # may need admin/journal access
systemctl restart msi-fan-controld.service

# any system
busctl introspect org.msifancontrol.Daemon /org/msifancontrol/Daemon
gdbus call --system --dest org.msifancontrol.Daemon \
  --object-path /org/msifancontrol/Daemon \
  --method org.msifancontrol.Daemon1.GetState
```

If the daemon is stopped, a D-Bus call auto-starts it through the activation
file, so the app and tray recover without a password.

### Non-systemd init systems

The installer always supports direct D-Bus activation on non-systemd systems:
the activation file runs `/usr/local/bin/msi-fan-controld` as root on first
call, and the daemon runs best-effort `modprobe msi-ec`, mounts debugfs if
needed, and enables `ec_sys` `write_support` itself. For boot-time startup
(optional), copy the example from `contrib/` into your init system:

- OpenRC (Alpine, Gentoo): `contrib/openrc/msi-fan-controld`
- runit (Void Linux, Artix): `contrib/runit/msi-fan-controld/run`

On systemd systems the unit is installed and enabled automatically.

## Building the daemon manually

```sh
# using the Makefile (needs odin)
make daemon

# or directly
odin build daemon/msi_fan_controld.odin -file -o:speed -out:build/msi-fan-controld
```

`build/` is ignored by git. Release/source archives do not include a prebuilt
binary so the installer cannot accidentally ship a binary linked against a
different distribution's libraries; it builds with Odin when available and
otherwise installs the Python daemon.

## Development and testing

```sh
make test    # unit tests: curve validation, firmware gate, tray/PPD menu, app PPD helpers
make check   # tests + py_compile + bash -n + desktop-file-validate + extension syntax
```

The test suite does not touch hardware or require root. CI runs on Ubuntu with
system PyGObject; the tray's D-Bus protocol was also exercised against a live
StatusNotifierWatcher during development.

Project layout:

```text
app/msi_fan_control.py        GTK 4 / libadwaita desktop app
daemon/msi_fan_controld.odin  Native Odin daemon (sd-bus)
daemon/msi_fan_controld.py    Portable Python daemon (same D-Bus API)
tray/msi_fan_tray.py          StatusNotifierItem + com.canonical.dbusmenu tray
extension/msi-fan-control@msi.local/  GNOME Shell 45–49 extension
data/                         systemd/D-Bus/desktop templates and icon
contrib/                      optional OpenRC/runit service examples
tests/                        unit tests
install.sh, uninstall.sh      cross-distro installers
```

## Troubleshooting

- **“The fan helper service is not available”** — on systemd, check
  `systemctl status msi-fan-controld.service`; on non-systemd systems check that
  D-Bus is running, the activation file is in `/usr/share/dbus-1/system-services`,
  and try the `gdbus call ... GetState` command above. The Python daemon logs to
  stderr (captured by the init system/D-Bus activation).
- **`msi-ec` driver missing / Sysfs not found** — install the `msi-ec` DKMS
  driver for your kernel and reload (`sudo modprobe msi-ec`). On distributions
  without DKMS support you must build the module against your kernel yourself.
- **“EC write access is not available” / curve not supported** — custom curves
  need the `msi-ec` driver, the `ec_sys` debugfs interface and firmware starting
  with `16S3EMS1.`. Read-only Auto/Silent/Cooler Boost still work.
- **App window does not start** — the installer checks for GTK 4 / libadwaita
  typelibs and prints a warning if missing; install your distribution's
  `gir1.2-gtk-4.0` / `gir1.2-adw-1` (or `gtk4` / `libadwaita`) packages.
- **GNOME extension missing from Quick Settings** — log out and back in once
  after installation so GNOME Shell scans the user extension directory; confirm
  with `gnome-extensions info msi-fan-control@msi.local`. On GNOME versions
  outside 45–49, use `./install.sh --tray` with an AppIndicator extension.
- **No tray icon on a tiling WM** — your bar must run a StatusNotifierItem
  host (for example Waybar's `tray` module or Polybar's `tray` module). Start
  `msi-fan-tray` manually to see its stderr diagnostics.
- **No fan changes after suspend/resume** — the daemon re-applies its saved
  desired state on start; restart it (`systemctl restart msi-fan-controld.service`
  or D-Bus activation on non-systemd) if a firmware event reset the EC.

## Scope and limitations

- Developed and hardware-verified on the MSI Prestige 15 A10SC (MS-16S3,
  firmware `16S3EMS1.`) with Debian 13 and GNOME 48; the cross-distro/cross-DE
  pieces (installer, Python daemon, SNI tray, D-Bus activation) are written to
  be distribution- and desktop-agnostic but only the Debian/GNOME combination
  was verified on the physical laptop.
- Classic FHS distributions are supported. Immutable/atomic distributions
  (Fedora Silverblue/Kinoite, SteamOS, etc.) do not allow writing to
  `/usr/local` and `/etc` from an installer script without an overlay; install
  the files manually from a custom image or use `rpm-ostree`/`systemd-sysext`.
- The installer writes system files to `/usr/local`, `/etc` and `/usr/share`;
  it does not use your distribution's package manager and will not create a
  package.
- This is not affiliated with MSI or the `msi-ec` project. Writing fan curves
  touches embedded-controller registers; use at your own risk.

## License

MIT — see [LICENSE](LICENSE).
