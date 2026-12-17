#!/usr/bin/env bash
# MSI Fan Control uninstaller.
# Normal invocation (as your desktop user): removes the user extension/tray
# autostart, then removes system files through a single pkexec/sudo prompt.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
EXT_UUID="msi-fan-control@msi.local"

die() {
    echo "error: $*" >&2
    exit 1
}

# ----------------------------------------------------------------- root phase
if [[ "${1:-}" == "--root" ]]; then
    if [[ $EUID -ne 0 ]]; then
        die "the --root phase must run as root"
    fi
    TARGET_USER="${2:-}"
    if [[ -z "$TARGET_USER" ]] || ! id "$TARGET_USER" >/dev/null 2>&1; then
        die "missing or invalid target user"
    fi

    export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

    HAVE_SYSTEMD=0
    if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
        HAVE_SYSTEMD=1
    fi

    if [[ $HAVE_SYSTEMD -eq 1 ]]; then
        echo "==> Stopping and disabling msi-fan-controld.service"
        systemctl disable --now msi-fan-controld.service >/dev/null 2>&1 || true
        systemctl reset-failed msi-fan-controld.service >/dev/null 2>&1 || true
    else
        echo "==> Stopping msi-fan-controld"
        if command -v pkill >/dev/null 2>&1; then
            pkill -TERM -f '^/usr/local/bin/msi-fan-controld$' 2>/dev/null || true
            pkill -TERM -f '^(/[^ ]*/)?python3 /usr/local/bin/msi-fan-controld$' 2>/dev/null || true
            sleep 0.3
        fi
    fi

    echo "==> Removing system files"
    rm -f /etc/systemd/system/msi-fan-controld.service
    rm -f /usr/share/dbus-1/system-services/org.msifancontrol.Daemon.service
    rm -f /etc/dbus-1/system.d/org.msifancontrol.Daemon.conf
    rm -f /usr/local/bin/msi-fan-controld
    rm -f /usr/local/bin/msi-fan-control
    rm -f /usr/local/bin/msi-fan-tray
    rm -f /usr/local/share/applications/org.msifancontrol.App.desktop
    rm -f /usr/local/share/icons/hicolor/scalable/apps/org.msifancontrol.App.svg
    rm -f /etc/xdg/autostart/org.msifancontrol.Tray.desktop
    rm -rf /usr/local/share/doc/msi-fan-control
    # Clean up paths used by releases before 1.1 (system-wide /usr/share).
    rm -f /usr/share/applications/org.msifancontrol.App.desktop
    rm -f /usr/share/icons/hicolor/scalable/apps/org.msifancontrol.App.svg
    if [[ -f /etc/modules-load.d/msi-ec.conf ]] && \
       [[ "$(tr -d '[:space:]' < /etc/modules-load.d/msi-ec.conf)" == "msi-ec" ]]; then
        rm -f /etc/modules-load.d/msi-ec.conf
    fi

    if [[ $HAVE_SYSTEMD -eq 1 ]]; then
        systemctl daemon-reload >/dev/null 2>&1 || true
    fi
    if command -v dbus-send >/dev/null 2>&1; then
        dbus-send --system --type=signal / org.freedesktop.DBus.ReloadConfig >/dev/null 2>&1 || true
    elif command -v busctl >/dev/null 2>&1; then
        busctl --system emit / org/freedesktop/DBus ReloadConfig >/dev/null 2>&1 || true
    fi

    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database -q /usr/local/share/applications >/dev/null 2>&1 || true
        update-desktop-database -q /usr/share/applications >/dev/null 2>&1 || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -q -t /usr/local/share/icons/hicolor >/dev/null 2>&1 || true
        gtk-update-icon-cache -q -t /usr/share/icons/hicolor >/dev/null 2>&1 || true
    fi

    echo "==> System files removed"
    echo "    The saved configuration in /var/lib/msi-fan-control was kept."
    echo "    The msi-ec DKMS driver was not removed; remove it separately if desired."
    exit 0
fi

# --------------------------------------------------------------- user phase
if [[ $EUID -eq 0 ]]; then
    die "run ./uninstall.sh as your normal desktop user (it will call pkexec or sudo once)"
fi

TARGET_USER="$(id -un)"

echo "==> Removing user tray process, autostart and GNOME extension"
if command -v pkill >/dev/null 2>&1; then
    pkill -TERM -f '^(/[^ ]*/)?python3 /usr/local/bin/msi-fan-tray$' 2>/dev/null || true
    pkill -TERM -f '^/usr/local/bin/msi-fan-tray$' 2>/dev/null || true
fi
rm -f "$HOME/.config/autostart/org.msifancontrol.Tray.desktop"

if command -v gnome-extensions >/dev/null 2>&1; then
    gnome-extensions disable "$EXT_UUID" >/dev/null 2>&1 || true
fi
rm -rf "$HOME/.local/share/gnome-shell/extensions/$EXT_UUID"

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


for key in ("enabled-extensions", "disabled-extensions"):
    items = get_list(key)
    if uuid in items:
        items = [item for item in items if item != uuid]
        subprocess.run(
            ["gsettings", "set", "org.gnome.shell", key, repr(items)],
            check=False,
        )
PY
fi

PRIV="${MSI_FAN_CONTROL_PRIV:-}"
if [[ -z "$PRIV" ]]; then
    if command -v pkexec >/dev/null 2>&1 && \
       [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" || -n "${XDG_SESSION_TYPE:-}" && "${XDG_SESSION_TYPE:-}" != "tty" ]]; then
        PRIV="pkexec"
    elif command -v sudo >/dev/null 2>&1; then
        PRIV="sudo"
    elif command -v pkexec >/dev/null 2>&1; then
        PRIV="pkexec"
    else
        die "need pkexec or sudo to remove the privileged helper"
    fi
fi
if [[ "$PRIV" != "pkexec" && "$PRIV" != "sudo" ]]; then
    die "MSI_FAN_CONTROL_PRIV must be pkexec or sudo"
fi
command -v "$PRIV" >/dev/null 2>&1 || die "$PRIV was not found"

echo "==> Removing system files (one administrator prompt)"
if [[ "$PRIV" == "pkexec" ]]; then
    pkexec /bin/bash "$SCRIPT_DIR/uninstall.sh" --root "$TARGET_USER"
else
    sudo /bin/bash "$SCRIPT_DIR/uninstall.sh" --root "$TARGET_USER"
fi

echo
echo "Uninstalled MSI Fan Control."
echo "If the extension or tray icon is still visible, log out and back in once."
