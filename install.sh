#!/usr/bin/env bash
# MSI Fan Control installer.
#
# Normal invocation (as your desktop user):
#   ./install.sh [options]
# It prepares the user-side pieces (GNOME extension and/or tray autostart) and
# performs the privileged installation in a single pkexec/sudo prompt.
#
# Internal root invocation:
#   ./install.sh --root <desktop-user> --daemon odin|python

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
EXT_UUID="msi-fan-control@msi.local"
EXT_SRC="$SCRIPT_DIR/extension/$EXT_UUID"

usage() {
    cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --daemon auto|odin|python  Fan helper implementation (default: auto).
                             auto builds the Odin daemon when the compiler and
                             libsystemd are available, otherwise installs the
                             portable Python daemon.
  --odin                     Shortcut for --daemon odin.
  --python                   Shortcut for --daemon python.
  --extension                Install the GNOME Shell extension even if a GNOME
                             session was not detected.
  --no-extension             Do not install the GNOME Shell extension.
  --tray                     Install the StatusNotifierItem tray autostart even
                             on GNOME (useful with the AppIndicator extension).
  --no-tray                  Do not install the tray autostart.
  -h, --help                 Show this help.

By default the GNOME extension is installed on GNOME and the cross-desktop SNI
tray is installed on every other desktop/window manager.
EOF
}

die() {
    echo "error: $*" >&2
    exit 1
}

# ----------------------------------------------------------------- root phase
if [[ "${1:-}" == "--root" ]]; then
    if [[ $EUID -ne 0 ]]; then
        die "the --root phase must run as root"
    fi
    shift

    TARGET_USER="${1:-}"
    if [[ -z "$TARGET_USER" ]] || ! id "$TARGET_USER" >/dev/null 2>&1; then
        die "missing or invalid target user"
    fi
    if [[ ! "$TARGET_USER" =~ ^[A-Za-z_][A-Za-z0-9_.-]*$ ]]; then
        die "unsupported characters in target user name: $TARGET_USER"
    fi
    shift || true

    DAEMON_KIND="python"
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --daemon)
                DAEMON_KIND="${2:-}"
                shift 2
                ;;
            --daemon=*)
                DAEMON_KIND="${1#*=}"
                shift
                ;;
            *)
                die "unknown root option: $1"
                ;;
        esac
    done
    if [[ "$DAEMON_KIND" != "odin" && "$DAEMON_KIND" != "python" ]]; then
        die "invalid daemon kind: $DAEMON_KIND"
    fi

    export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    cd "$SCRIPT_DIR"

    echo "==> Installing MSI Fan Control system files"

    install -d -m 0755 /usr/local/bin \
        /usr/local/share/applications \
        /usr/local/share/icons/hicolor/scalable/apps \
        /usr/local/share/doc/msi-fan-control \
        /usr/share/dbus-1/system-services \
        /etc/dbus-1/system.d

    if [[ "$DAEMON_KIND" == "odin" ]]; then
        if [[ ! -x "$SCRIPT_DIR/build/msi-fan-controld" ]]; then
            die "$SCRIPT_DIR/build/msi-fan-controld is missing"
        fi
        install -D -m 0755 "$SCRIPT_DIR/build/msi-fan-controld" \
            /usr/local/bin/msi-fan-controld
    else
        # Use the system Python that actually has PyGObject so D-Bus activation
        # does not accidentally pick a local Python from /usr/local/bin.
        DAEMON_PYTHON=""
        for candidate in /usr/bin/python3 /usr/local/bin/python3 "$(command -v python3 2>/dev/null || true)"; do
            if [[ -n "$candidate" && -x "$candidate" ]] && \
               "$candidate" -c 'import gi; gi.require_version("Gio", "2.0"); gi.require_version("GLib", "2.0"); from gi.repository import Gio, GLib' >/dev/null 2>&1; then
                DAEMON_PYTHON="$candidate"
                break
            fi
        done
        if [[ -z "$DAEMON_PYTHON" ]]; then
            die "no Python 3 interpreter with PyGObject (gi/Gio/GLib) was found; install python3-gobject/python3-gi"
        fi
        daemon_tmp="$(mktemp)"
        trap 'rm -f "$daemon_tmp"' EXIT
        sed "1s|^#!.*|#!${DAEMON_PYTHON}|" \
            "$SCRIPT_DIR/daemon/msi_fan_controld.py" > "$daemon_tmp"
        install -D -m 0755 "$daemon_tmp" /usr/local/bin/msi-fan-controld
        rm -f "$daemon_tmp"
        trap - EXIT
    fi

    install -D -m 0755 "$SCRIPT_DIR/app/msi_fan_control.py" \
        /usr/local/bin/msi-fan-control
    install -D -m 0755 "$SCRIPT_DIR/tray/msi_fan_tray.py" \
        /usr/local/bin/msi-fan-tray

    install -D -m 0644 "$SCRIPT_DIR/data/org.msifancontrol.App.desktop" \
        /usr/local/share/applications/org.msifancontrol.App.desktop
    install -D -m 0644 "$SCRIPT_DIR/data/org.msifancontrol.App.svg" \
        /usr/local/share/icons/hicolor/scalable/apps/org.msifancontrol.App.svg
    install -D -m 0644 "$SCRIPT_DIR/README.md" \
        /usr/local/share/doc/msi-fan-control/README.md
    if [[ -f "$SCRIPT_DIR/LICENSE" ]]; then
        install -D -m 0644 "$SCRIPT_DIR/LICENSE" \
            /usr/local/share/doc/msi-fan-control/LICENSE
    fi
    if [[ -d "$SCRIPT_DIR/contrib" ]]; then
        install -d -m 0755 /usr/local/share/doc/msi-fan-control/contrib
        cp -R "$SCRIPT_DIR/contrib/." /usr/local/share/doc/msi-fan-control/contrib/
        chmod -R u=rwX,go=rX /usr/local/share/doc/msi-fan-control/contrib
    fi

    policy_tmp="$(mktemp)"
    trap 'rm -f "$policy_tmp"' EXIT
    sed "s|@TARGET_USER@|${TARGET_USER}|g" \
        "$SCRIPT_DIR/data/org.msifancontrol.Daemon.conf.in" > "$policy_tmp"
    install -D -m 0644 "$policy_tmp" \
        /etc/dbus-1/system.d/org.msifancontrol.Daemon.conf

    HAVE_SYSTEMD=0
    if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
        HAVE_SYSTEMD=1
    fi

    if [[ $HAVE_SYSTEMD -eq 1 ]]; then
        install -D -m 0644 "$SCRIPT_DIR/data/msi-fan-controld.service" \
            /etc/systemd/system/msi-fan-controld.service
        install -D -m 0644 "$SCRIPT_DIR/data/org.msifancontrol.Daemon.service" \
            /usr/share/dbus-1/system-services/org.msifancontrol.Daemon.service
        if install -d -m 0755 /etc/modules-load.d 2>/dev/null; then
            printf 'msi-ec\n' > /etc/modules-load.d/msi-ec.conf
            chmod 0644 /etc/modules-load.d/msi-ec.conf
        fi
    else
        # Portable D-Bus activation: works on OpenRC, runit, s6, SysV, etc.
        rm -f /etc/systemd/system/msi-fan-controld.service
        install -D -m 0644 "$SCRIPT_DIR/data/org.msifancontrol.Daemon.service.direct" \
            /usr/share/dbus-1/system-services/org.msifancontrol.Daemon.service
    fi

    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database -q /usr/local/share/applications >/dev/null 2>&1 || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -q -t /usr/local/share/icons/hicolor >/dev/null 2>&1 || true
    fi

    reload_dbus_config() {
        if command -v dbus-send >/dev/null 2>&1; then
            dbus-send --system --type=signal / org.freedesktop.DBus.ReloadConfig >/dev/null 2>&1 || true
        elif command -v busctl >/dev/null 2>&1; then
            busctl --system emit / org/freedesktop/DBus ReloadConfig >/dev/null 2>&1 || true
        fi
    }

    if [[ $HAVE_SYSTEMD -eq 1 ]]; then
        echo "==> Reloading systemd and D-Bus configuration"
        systemctl daemon-reload
        reload_dbus_config

        echo "==> Enabling and restarting msi-fan-controld.service"
        systemctl enable msi-fan-controld.service >/dev/null 2>&1 || true
        systemctl reset-failed msi-fan-controld.service >/dev/null 2>&1 || true
        systemctl restart msi-fan-controld.service

        if ! systemctl is-active --quiet msi-fan-controld.service; then
            echo "error: msi-fan-controld.service failed to start" >&2
            systemctl status msi-fan-controld.service --no-pager >&2 || true
            exit 1
        fi
    else
        echo "==> Reloading D-Bus configuration (no systemd detected)"
        # Stop a previously running helper so the new binary/script is used.
        if command -v pkill >/dev/null 2>&1; then
            pkill -TERM -f '^/usr/local/bin/msi-fan-controld$' 2>/dev/null || true
            pkill -TERM -f '^(/[^ ]*/)?python3 /usr/local/bin/msi-fan-controld$' 2>/dev/null || true
            sleep 0.5
        fi
        reload_dbus_config

        echo "==> Starting the helper through D-Bus activation"
        if command -v gdbus >/dev/null 2>&1; then
            gdbus call --system --dest org.msifancontrol.Daemon \
                --object-path /org/msifancontrol/Daemon \
                --method org.msifancontrol.Daemon1.GetState >/dev/null 2>&1 || true
        elif command -v dbus-send >/dev/null 2>&1; then
            dbus-send --system --print-reply --reply-timeout=10000 \
                --dest=org.msifancontrol.Daemon \
                /org/msifancontrol/Daemon \
                org.msifancontrol.Daemon1.GetState >/dev/null 2>&1 || true
        fi
    fi

    if ! grep -q '^msi_ec ' /proc/modules 2>/dev/null; then
        echo "warning: the msi-ec kernel module is not loaded; install the msi-ec driver (DKMS) for your kernel." >&2
    fi

    echo "==> Privileged installation complete"
    exit 0
fi

# --------------------------------------------------------------- user phase
if [[ $EUID -eq 0 ]]; then
    die "run ./install.sh as your normal desktop user (it will call pkexec or sudo once)"
fi

DAEMON_CHOICE="auto"
EXT_CHOICE="auto"
TRAY_CHOICE="auto"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --daemon)
            DAEMON_CHOICE="${2:-}"
            shift 2
            ;;
        --daemon=*)
            DAEMON_CHOICE="${1#*=}"
            shift
            ;;
        --odin)
            DAEMON_CHOICE="odin"
            shift
            ;;
        --python)
            DAEMON_CHOICE="python"
            shift
            ;;
        --extension)
            EXT_CHOICE="yes"
            shift
            ;;
        --no-extension)
            EXT_CHOICE="no"
            shift
            ;;
        --tray)
            TRAY_CHOICE="yes"
            shift
            ;;
        --no-tray)
            TRAY_CHOICE="no"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "error: unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

case "$DAEMON_CHOICE" in
    auto|odin|python) ;;
    *) die "--daemon must be auto, odin or python" ;;
esac

TARGET_USER="$(id -un)"

# --------------------------------------------------------- dependency checks
if ! command -v python3 >/dev/null 2>&1; then
    die "python3 is required (install Python 3 first)"
fi
if ! python3 -c 'import gi; gi.require_version("Gio", "2.0"); gi.require_version("GLib", "2.0"); from gi.repository import Gio, GLib' >/dev/null 2>&1; then
    cat >&2 <<'EOF'
error: Python PyGObject (gi with Gio/GLib) is required for the daemon and tray.
  Debian/Ubuntu : sudo apt install python3-gi gir1.2-glib-2.0
  Fedora        : sudo dnf install python3-gobject
  Arch          : sudo pacman -S python-gobject
  openSUSE      : sudo zypper install python3-gobject
EOF
    exit 1
fi
if ! python3 -c 'import gi; gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1"); from gi.repository import Gtk, Adw' >/dev/null 2>&1; then
    echo "warning: GTK4/libadwaita Python bindings were not found; the daemon and tray will work, but the desktop app needs:" >&2
    echo "         python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 (Debian/Ubuntu), python3-gobject gtk4 libadwaita (Fedora), python-gobject gtk4 libadwaita (Arch)" >&2
fi

PRIV="${MSI_FAN_CONTROL_PRIV:-}"
if [[ -z "$PRIV" ]]; then
    # pkexec needs a graphical polkit agent; on headless/minimal window
    # managers sudo is the safer default. Override with MSI_FAN_CONTROL_PRIV.
    if command -v pkexec >/dev/null 2>&1 && \
       [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" || -n "${XDG_SESSION_TYPE:-}" && "${XDG_SESSION_TYPE:-}" != "tty" ]]; then
        PRIV="pkexec"
    elif command -v sudo >/dev/null 2>&1; then
        PRIV="sudo"
    elif command -v pkexec >/dev/null 2>&1; then
        PRIV="pkexec"
    else
        die "need pkexec or sudo to install the privileged helper"
    fi
fi
if [[ "$PRIV" != "pkexec" && "$PRIV" != "sudo" ]]; then
    die "MSI_FAN_CONTROL_PRIV must be pkexec or sudo"
fi
command -v "$PRIV" >/dev/null 2>&1 || die "$PRIV was not found"

# ------------------------------------------------------- choose daemon build
find_odin() {
    if [[ -n "${ODIN_BIN:-}" && -x "${ODIN_BIN}" ]]; then
        echo "$ODIN_BIN"
    elif command -v odin >/dev/null 2>&1; then
        command -v odin
    elif [[ -x "$HOME/odin/odin" ]]; then
        echo "$HOME/odin/odin"
    elif [[ -x "$SCRIPT_DIR/../odin/odin" ]]; then
        echo "$SCRIPT_DIR/../odin/odin"
    fi
}

build_odin_daemon() {
    local odin_bin
    odin_bin="$(find_odin || true)"
    if [[ -z "$odin_bin" ]]; then
        return 1
    fi
    mkdir -p "$SCRIPT_DIR/build"
    "$odin_bin" build "$SCRIPT_DIR/daemon/msi_fan_controld.odin" \
        -file -o:speed -out:"$SCRIPT_DIR/build/msi-fan-controld"
}

DAEMON_KIND=""
if [[ "$DAEMON_CHOICE" == "python" ]]; then
    echo "==> Using the portable Python daemon"
    DAEMON_KIND="python"
elif [[ "$DAEMON_CHOICE" == "odin" ]]; then
    echo "==> Building the Odin daemon"
    if ! build_odin_daemon; then
        die "Odin daemon build failed; install Odin + libsystemd headers or use --daemon python"
    fi
    DAEMON_KIND="odin"
else
    echo "==> Preparing the fan helper daemon"
    if build_odin_daemon; then
        echo "    built with Odin (native binary)"
        DAEMON_KIND="odin"
    else
        echo "    Odin toolchain not available; using the portable Python daemon"
        DAEMON_KIND="python"
    fi
fi
python3 - "$SCRIPT_DIR/daemon/msi_fan_controld.py" <<'PY'
import sys
source = open(sys.argv[1], encoding="utf-8").read()
compile(source, sys.argv[1], "exec")
PY

# --------------------------------------------------------- GNOME extension
GNOME_SESSION=0
case "${XDG_CURRENT_DESKTOP:-}:${XDG_SESSION_DESKTOP:-}:${GDMSESSION:-}" in
    *GNOME*|*gnome*) GNOME_SESSION=1 ;;
esac
if [[ $GNOME_SESSION -eq 0 ]] && command -v pgrep >/dev/null 2>&1; then
    if pgrep -u "$(id -u)" -x gnome-shell >/dev/null 2>&1; then
        GNOME_SESSION=1
    fi
fi

if [[ "$EXT_CHOICE" == "yes" ]]; then
    INSTALL_EXT=1
elif [[ "$EXT_CHOICE" == "no" ]]; then
    INSTALL_EXT=0
else
    INSTALL_EXT="$GNOME_SESSION"
fi

if [[ $INSTALL_EXT -eq 1 ]]; then
    echo "==> Installing GNOME Shell extension for $TARGET_USER"
    EXT_DST="$HOME/.local/share/gnome-shell/extensions/$EXT_UUID"
    install -d -m 0755 "$EXT_DST"
    install -m 0644 \
        "$EXT_SRC/metadata.json" \
        "$EXT_SRC/extension.js" \
        "$EXT_SRC/stylesheet.css" \
        "$EXT_DST/"

    if command -v gsettings >/dev/null 2>&1; then
        python3 - "$EXT_UUID" <<'PY'
import ast
import subprocess
import sys

uuid = sys.argv[1]


def get_list(key):
    try:
        out = subprocess.check_output(
            ["gsettings", "get", "org.gnome.shell", key], text=True
        ).strip()
        value = ast.literal_eval(out)
        return list(value) if isinstance(value, (list, tuple)) else []
    except Exception:
        return []


enabled = get_list("enabled-extensions")
if uuid not in enabled:
    enabled.append(uuid)
    subprocess.run(
        ["gsettings", "set", "org.gnome.shell", "enabled-extensions", repr(enabled)],
        check=False,
    )

disabled = get_list("disabled-extensions")
if uuid in disabled:
    disabled = [item for item in disabled if item != uuid]
    subprocess.run(
        ["gsettings", "set", "org.gnome.shell", "disabled-extensions", repr(disabled)],
        check=False,
    )
PY
    else
        echo "warning: gsettings not found; enable $EXT_UUID manually in GNOME." >&2
    fi
else
    echo "==> GNOME Shell not detected; skipping the GNOME extension"
fi

# --------------------------------------------------------- tray autostart
if [[ "$TRAY_CHOICE" == "yes" ]]; then
    INSTALL_TRAY=1
elif [[ "$TRAY_CHOICE" == "no" ]]; then
    INSTALL_TRAY=0
else
    if [[ $INSTALL_EXT -eq 1 ]]; then
        INSTALL_TRAY=0
    else
        INSTALL_TRAY=1
    fi
fi

if [[ $INSTALL_TRAY -eq 1 ]]; then
    echo "==> Installing StatusNotifierItem tray autostart for $TARGET_USER"
    install -d -m 0755 "$HOME/.config/autostart"
    install -m 0644 "$SCRIPT_DIR/data/org.msifancontrol.Tray.desktop" \
        "$HOME/.config/autostart/org.msifancontrol.Tray.desktop"
else
    if [[ "$TRAY_CHOICE" == "no" ]]; then
        rm -f "$HOME/.config/autostart/org.msifancontrol.Tray.desktop"
    fi
    echo "==> Tray autostart not installed (GNOME extension handles the tray; use --tray to add it)"
fi

# ------------------------------------------------------------ privileged step
echo "==> Installing privileged components (one administrator prompt)"
if [[ "$PRIV" == "pkexec" ]]; then
    pkexec /bin/bash "$SCRIPT_DIR/install.sh" --root "$TARGET_USER" --daemon "$DAEMON_KIND"
else
    sudo /bin/bash "$SCRIPT_DIR/install.sh" --root "$TARGET_USER" --daemon "$DAEMON_KIND"
fi

# ------------------------------------------------------------- verification
echo "==> Verifying the fan control helper"
HAVE_SYSTEMD=0
if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
    HAVE_SYSTEMD=1
fi
if ! python3 - <<'PY'
import json
import sys

try:
    import gi
    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import Gio, GLib

    bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
    reply = bus.call_sync(
        "org.msifancontrol.Daemon",
        "/org/msifancontrol/Daemon",
        "org.msifancontrol.Daemon1",
        "GetState",
        None,
        GLib.VariantType.new("(s)"),
        Gio.DBusCallFlags.NONE,
        10000,
        None,
    )
    state = json.loads(reply.unpack()[0])
    hw = state.get("hardware", {})
    readings = state.get("readings", {})
    print(
        "    helper OK: firmware={fw} mode={mode} cpu={temp}°C/{rpm}RPM "
        "driver={driver} ec_writable={ec}".format(
            fw=hw.get("firmware"),
            mode=state.get("mode"),
            temp=readings.get("cpu_temp"),
            rpm=readings.get("cpu_rpm"),
            driver=hw.get("driver_loaded"),
            ec=hw.get("ec_writable"),
        )
    )
except Exception as exc:
    print("    warning: GetState failed: %s" % exc, file=sys.stderr)
    sys.exit(1)
PY
then
    if [[ $HAVE_SYSTEMD -eq 1 ]]; then
        echo "    check: systemctl status msi-fan-controld.service" >&2
    else
        echo "    check: make sure dbus is running and the msi-ec driver is installed" >&2
    fi
fi

# Start the tray now when it is enabled and a session bus is available.
if [[ $INSTALL_TRAY -eq 1 && -n "${DBUS_SESSION_BUS_ADDRESS:-}" && -z "${MSI_FAN_CONTROL_NO_START:-}" ]]; then
    # Restart any stale tray process so the newly installed script is used.
    if command -v pkill >/dev/null 2>&1; then
        pkill -TERM -f '^(/[^ ]*/)?python3 /usr/local/bin/msi-fan-tray$' 2>/dev/null || true
        pkill -TERM -f '^/usr/local/bin/msi-fan-tray$' 2>/dev/null || true
        sleep 0.3
    fi
    if [[ -x /usr/local/bin/msi-fan-tray ]]; then
        nohup /usr/local/bin/msi-fan-tray >/dev/null 2>&1 &
    fi
fi

if [[ $INSTALL_EXT -eq 1 ]] && command -v gnome-extensions >/dev/null 2>&1; then
    if ! gnome-extensions list 2>/dev/null | grep -qx "$EXT_UUID"; then
        echo
        echo "NOTE: GNOME Shell has not scanned the new extension yet."
        echo "      Log out and back in once; it is already enabled and will appear"
        echo "      in Quick Settings and as a top-bar menu."
    fi
fi

echo
echo "Done. You can now:"
echo "  * launch 'MSI Fan Control' from the app menu or run: msi-fan-control"
if [[ $INSTALL_EXT -eq 1 ]]; then
    echo "  * use the Fan Control tile/menu in GNOME Quick Settings and the top bar"
fi
if [[ $INSTALL_TRAY -eq 1 ]]; then
    echo "  * use the MSI Fan Control tray icon (started now and on next login)"
fi
