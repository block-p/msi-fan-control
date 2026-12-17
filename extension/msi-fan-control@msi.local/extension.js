// MSI Fan Control - GNOME Shell Quick Settings + interactive top-bar menu.
// Talks to the privileged msi-fan-controld helper over the system bus.

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import {QuickMenuToggle, SystemIndicator} from 'resource:///org/gnome/shell/ui/quickSettings.js';

const BUS_NAME = 'org.msifancontrol.Daemon';
const OBJECT_PATH = '/org/msifancontrol/Daemon';
const INTERFACE = 'org.msifancontrol.Daemon1';
const APP_DESKTOP_ID = 'org.msifancontrol.App.desktop';
const FALLBACK_BINARY = 'msi-fan-control';
const POLL_INTERVAL_SECONDS = 2;
const CALL_TIMEOUT_MS = 6000;
const PANEL_ROLE = 'msi-fan-control';

const MODES = [
    ['auto', 'Auto', 'power-profile-balanced-symbolic'],
    ['silent', 'Silent', 'power-profile-power-saver-symbolic'],
    ['custom', 'Custom', 'applications-engineering-symbolic'],
];

const MODE_LABELS = {
    auto: 'Auto',
    silent: 'Silent',
    custom: 'Custom',
    basic: 'Basic',
    unavailable: 'Unavailable',
};

const PRESETS = [
    ['quiet', 'Quiet preset'],
    ['balanced', 'Balanced preset'],
    ['performance', 'Performance preset'],
    ['max', 'Max preset'],
];

const CURVE_KEYS = ['cpu_temps', 'gpu_temps', 'cpu_speeds', 'gpu_speeds'];

function curvesEqual(a, b) {
    if (!a || !b)
        return false;
    for (const key of CURVE_KEYS) {
        if (!Array.isArray(a[key]) || !Array.isArray(b[key]) ||
            a[key].length !== b[key].length)
            return false;
        for (let i = 0; i < a[key].length; i++) {
            if (Number(a[key][i]) !== Number(b[key][i]))
                return false;
        }
    }
    return true;
}

function cleanError(error) {
    const text = error?.message ?? String(error);
    const marker = 'org.msifancontrol.Daemon1.Error.Failed: ';
    const index = text.indexOf(marker);
    if (index >= 0)
        return text.slice(index + marker.length);
    if (text.includes('ServiceUnknown') || text.includes('not provided by any .service'))
        return 'The fan helper service is not installed or could not be started.';
    if (text.includes('NameHasNoOwner'))
        return 'The fan helper service is not running.';
    if (text.includes('Timeout') || text.includes('timed out'))
        return 'The fan helper did not respond in time.';
    return text || 'Unknown fan control error.';
}

function iconForState(state) {
    if (!state)
        return 'weather-windy-symbolic';
    if (state.cooler_boost)
        return 'face-cool-symbolic';
    if (state.mode === 'silent')
        return 'power-profile-power-saver-symbolic';
    return 'weather-windy-symbolic';
}

function openFanControlApp() {
    try {
        Main.panel.closeQuickSettings();
    } catch (_error) {
        // Ignore: menu may already be closed.
    }
    try {
        const appInfo = Gio.DesktopAppInfo.new(APP_DESKTOP_ID);
        if (appInfo) {
            appInfo.launch(null, null);
            return;
        }
    } catch (_error) {
        // Fall through to spawning the binary directly.
    }
    try {
        Gio.Subprocess.new([FALLBACK_BINARY],
            Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE);
    } catch (error) {
        Main.notify('MSI Fan Control', `Could not launch the app: ${error.message}`);
    }
}

// Shared daemon state and actions for all Shell UI surfaces (Quick Settings
// tile and the interactive top-bar menu).
class FanControlModel {
    constructor() {
        this._listeners = new Set();
        this._state = null;
        this._error = null;
        this._pollInFlight = false;
        this._busy = false;
        this._destroyed = false;
        this._timeoutId = 0;
        this._cancellable = new Gio.Cancellable();

        this.refresh();
        this._timeoutId = GLib.timeout_add_seconds(
            GLib.PRIORITY_DEFAULT, POLL_INTERVAL_SECONDS, () => {
                this.refresh();
                return GLib.SOURCE_CONTINUE;
            });
    }

    get state() {
        return this._state;
    }

    get error() {
        return this._error;
    }

    connect(callback) {
        this._listeners.add(callback);
        callback(this);
        return () => this._listeners.delete(callback);
    }

    _notify() {
        for (const callback of [...this._listeners]) {
            try {
                callback(this);
            } catch (error) {
                logError(error, 'MSI Fan Control: state listener failed');
            }
        }
    }

    destroy() {
        if (this._destroyed)
            return;
        this._destroyed = true;
        if (this._timeoutId) {
            GLib.source_remove(this._timeoutId);
            this._timeoutId = 0;
        }
        this._cancellable.cancel();
        this._listeners.clear();
    }

    // -- D-Bus plumbing ------------------------------------------------------

    _call(method, parameters, onSuccess, onError) {
        if (this._destroyed)
            return;
        try {
            Gio.DBus.system.call(
                BUS_NAME, OBJECT_PATH, INTERFACE, method, parameters,
                new GLib.VariantType('(s)'), Gio.DBusCallFlags.NONE,
                CALL_TIMEOUT_MS, this._cancellable,
                (connection, result) => {
                    if (this._destroyed)
                        return;
                    try {
                        const reply = connection.call_finish(result);
                        const unpacked = reply.deepUnpack();
                        const state = JSON.parse(unpacked[0]);
                        onSuccess?.(state);
                    } catch (error) {
                        if (error?.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                            return;
                        onError?.(error);
                    }
                });
        } catch (error) {
            if (onError)
                onError(error);
        }
    }

    refresh() {
        if (this._destroyed || this._pollInFlight || this._busy)
            return;
        this._pollInFlight = true;
        this._call('GetState', null, state => {
            this._pollInFlight = false;
            if (this._destroyed)
                return;
            if (state.ok === false) {
                this._state = null;
                this._error = state.errors?.join(' ') ?? 'Fan helper error.';
            } else {
                this._state = state;
                this._error = null;
            }
            this._notify();
        }, error => {
            this._pollInFlight = false;
            if (this._destroyed)
                return;
            this._state = null;
            this._error = cleanError(error);
            this._notify();
        });
    }

    _runAction(method, parameters, successMessage) {
        if (this._destroyed || this._busy)
            return;
        this._busy = true;
        this._call(method, parameters, state => {
            this._busy = false;
            if (this._destroyed)
                return;
            if (state.ok === false) {
                const message = state.errors?.join(' ') || 'The fan helper reported an error.';
                Main.notify('MSI Fan Control', message);
                this.refresh();
                return;
            }
            this._state = state;
            this._error = null;
            this._notify();
            if (successMessage)
                Main.notify('MSI Fan Control', successMessage);
        }, error => {
            this._busy = false;
            if (this._destroyed)
                return;
            Main.notify('MSI Fan Control', cleanError(error));
            this.refresh();
        });
    }

    // -- actions -------------------------------------------------------------

    setCoolerBoost(active) {
        if (this._destroyed)
            return;
        if (!this._state) {
            this.refresh();
            return;
        }
        this._runAction('SetCoolerBoost', new GLib.Variant('(b)', [!!active]), null);
    }

    setMode(mode) {
        if (this._destroyed || !this._state)
            return;
        if (this._state.mode === mode)
            return;
        this._runAction('SetMode', new GLib.Variant('(s)', [mode]), null);
    }

    applyPreset(presetId) {
        if (this._destroyed || !this._state)
            return;
        const label = PRESETS.find(([id]) => id === presetId)?.[1] ?? `${presetId} preset`;
        this._runAction('ApplyPreset', new GLib.Variant('(s)', [presetId]),
            `${label} applied \u00b7 Custom mode enabled`);
    }

    restoreDefaults() {
        if (this._destroyed || !this._state)
            return;
        this._runAction('RestoreDefaults', null,
            'Factory defaults restored \u00b7 Auto mode');
    }
}

// Popup menu contents shared by the Quick Settings tile menu and the
// standalone top-bar menu button.
class FanMenuView {
    constructor(menu, model, {nativeHeader = false} = {}) {
        this._menu = menu;
        this._model = model;
        this._modeItems = new Map();
        this._presetItems = new Map();
        this._syncingMenu = false;

        if (nativeHeader) {
            this._menu.setHeader('weather-windy-symbolic', 'Fan Control',
                'MSI Prestige 15 A10SC \u00b7 MS-16S3');
        } else {
            this._addCustomHeader();
        }

        this._statusItem = new PopupMenu.PopupMenuItem('Connecting to fan helper\u2026', {
            reactive: false,
            can_focus: false,
        });
        this._statusItem.label.add_style_class_name('msi-fan-status');
        this._menu.addMenuItem(this._statusItem);
        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        for (const [id, label, iconName] of MODES) {
            const item = new PopupMenu.PopupImageMenuItem(label, iconName);
            item.setOrnament(PopupMenu.Ornament.NONE);
            item.connect('activate', () => this._model.setMode(id));
            this._menu.addMenuItem(item);
            this._modeItems.set(id, item);
            item.setSensitive(false);
        }

        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        for (const [id, label] of PRESETS) {
            const item = new PopupMenu.PopupMenuItem(label);
            item.setOrnament(PopupMenu.Ornament.NONE);
            item.connect('activate', () => this._model.applyPreset(id));
            this._menu.addMenuItem(item);
            this._presetItems.set(id, item);
            item.setSensitive(false);
        }

        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        this._boostItem = new PopupMenu.PopupSwitchMenuItem('Cooler Boost', false);
        this._boostItem.connect('toggled', (item, active) => {
            if (this._syncingMenu)
                return;
            this._model.setCoolerBoost(active);
        });
        this._menu.addMenuItem(this._boostItem);
        this._boostItem.setSensitive(false);

        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        this._restoreItem = new PopupMenu.PopupMenuItem('Restore Factory Defaults');
        this._restoreItem.connect('activate', () => this._model.restoreDefaults());
        this._menu.addMenuItem(this._restoreItem);
        this._restoreItem.setSensitive(false);

        this._openItem = new PopupMenu.PopupImageMenuItem(
            'Open Fan Control', 'preferences-system-symbolic');
        this._openItem.connect('activate', () => this._openApp());
        this._menu.addMenuItem(this._openItem);
    }

    _addCustomHeader() {
        const headerItem = new PopupMenu.PopupBaseMenuItem({
            reactive: false,
            activate: false,
            can_focus: false,
            style_class: 'msi-fan-menu-header-item',
        });

        const headerBox = new St.BoxLayout({
            style_class: 'msi-fan-menu-header-box',
            x_expand: true,
        });

        const headerIcon = new St.Icon({
            icon_name: 'weather-windy-symbolic',
            style_class: 'msi-fan-menu-header-icon',
            y_align: Clutter.ActorAlign.CENTER,
        });
        headerBox.add_child(headerIcon);

        const titleBox = new St.BoxLayout({
            orientation: Clutter.Orientation.VERTICAL,
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });
        const title = new St.Label({
            text: 'Fan Control',
            style_class: 'msi-fan-menu-title',
            x_align: Clutter.ActorAlign.START,
        });
        const subtitle = new St.Label({
            text: 'MSI Prestige 15 A10SC \u00b7 MS-16S3',
            style_class: 'msi-fan-menu-subtitle',
            x_align: Clutter.ActorAlign.START,
        });
        titleBox.add_child(title);
        titleBox.add_child(subtitle);
        headerBox.add_child(titleBox);

        headerItem.add_child(headerBox);
        this._menu.addMenuItem(headerItem);
    }

    _openApp() {
        try {
            this._menu.close();
        } catch (_error) {
            // Ignore: menu may already be closed.
        }
        openFanControlApp();
    }

    update() {
        const state = this._model.state;
        const error = this._model.error;

        if (!state) {
            this._applyDisconnected(error);
            return;
        }

        const mode = state.mode ?? 'unavailable';
        const modeLabel = MODE_LABELS[mode] ?? mode;
        const hardware = state.hardware ?? {};
        const readings = state.readings ?? {};
        const driverOk = !!hardware.driver_loaded;
        const curveOk = !!hardware.curve_supported;
        const boost = !!state.cooler_boost;

        // Status line inside the menu.
        const statusParts = [];
        const temp = readings.cpu_temp;
        const rpm = readings.cpu_rpm;
        if (temp != null)
            statusParts.push(`CPU ${temp} \u00b0C`);
        if (rpm != null)
            statusParts.push(`${rpm} RPM`);
        statusParts.push(`${modeLabel} mode`);
        statusParts.push(boost ? 'Cooler Boost on' : 'Cooler Boost off');
        if (!driverOk)
            statusParts.push('driver missing');
        else if (!curveOk)
            statusParts.push('EC write unavailable');
        this._statusItem.label.text = statusParts.join(' \u00b7 ');

        // Modes.
        for (const [id, item] of this._modeItems) {
            item.setOrnament(id === mode ? PopupMenu.Ornament.CHECK : PopupMenu.Ornament.NONE);
            const available = driverOk && (id !== 'custom' || curveOk);
            item.setSensitive(available);
        }

        // Presets: highlight the one matching the active curve table.
        const presets = Array.isArray(state.presets) ? state.presets : [];
        const activeCurve = state.curve ?? state.saved_curve;
        let matchingPreset = null;
        for (const preset of presets) {
            if (this._presetItems.has(preset.id) && curvesEqual(activeCurve, preset.curve))
                matchingPreset = preset.id;
        }
        for (const [id, item] of this._presetItems) {
            item.setOrnament(id === matchingPreset
                ? PopupMenu.Ornament.CHECK
                : PopupMenu.Ornament.NONE);
            item.setSensitive(driverOk && curveOk);
        }

        // Cooler Boost switch.
        this._syncingMenu = true;
        try {
            this._boostItem.setToggleState(boost);
        } finally {
            this._syncingMenu = false;
        }
        this._boostItem.setSensitive(driverOk);
        this._restoreItem.setSensitive(driverOk);
    }

    _applyDisconnected(error) {
        this._statusItem.label.text = error || 'Connecting to fan helper\u2026';
        for (const item of this._modeItems.values()) {
            item.setOrnament(PopupMenu.Ornament.NONE);
            item.setSensitive(false);
        }
        for (const item of this._presetItems.values()) {
            item.setOrnament(PopupMenu.Ornament.NONE);
            item.setSensitive(false);
        }
        this._syncingMenu = true;
        try {
            this._boostItem.setToggleState(false);
        } finally {
            this._syncingMenu = false;
        }
        this._boostItem.setSensitive(false);
        this._restoreItem.setSensitive(false);
    }
}

const MsiFanToggle = GObject.registerClass(
class MsiFanToggle extends QuickMenuToggle {
    _init(model) {
        super._init({
            title: 'Fan Control',
            subtitle: 'Connecting\u2026',
            iconName: 'weather-windy-symbolic',
        });

        this._model = model;
        this._destroyed = false;
        this._view = new FanMenuView(this.menu, model, {nativeHeader: true});

        this.connect('clicked', () => this._onToggleClicked());
        this.menu.connect('open-state-changed', (menu, open) => {
            if (open)
                this._model.refresh();
        });

        this.connect('destroy', () => this._cleanup());
        this._disconnectModel = model.connect(() => this._sync());
    }

    _cleanup() {
        if (this._destroyed)
            return;
        this._destroyed = true;
        if (this._disconnectModel) {
            this._disconnectModel();
            this._disconnectModel = null;
        }
    }

    destroy() {
        this._cleanup();
        super.destroy();
    }

    _sync() {
        if (this._destroyed)
            return;
        this._view.update();

        const state = this._model.state;
        const error = this._model.error;
        if (!state) {
            this.checked = false;
            this.set({
                subtitle: error ? 'Helper unavailable' : 'Connecting\u2026',
                iconName: error ? 'dialog-warning-symbolic' : 'weather-windy-symbolic',
            });
            return;
        }

        const mode = state.mode ?? 'unavailable';
        const modeLabel = MODE_LABELS[mode] ?? mode;
        const temp = state.readings?.cpu_temp;
        const boost = !!state.cooler_boost;

        this.checked = boost;
        this.set({
            subtitle: temp != null
                ? `${modeLabel} \u00b7 ${temp} \u00b0C`
                : `${modeLabel} mode`,
            iconName: iconForState(state),
        });
    }

    _onToggleClicked() {
        if (!this._model.state) {
            if (this._model.error)
                Main.notify('MSI Fan Control', 'The fan helper service is unavailable.');
            this.checked = false;
            this._model.refresh();
            return;
        }
        // `checked` mirrors the current Cooler Boost state from the daemon.
        this._model.setCoolerBoost(!this.checked);
    }
});

const MsiFanPanelButton = GObject.registerClass(
class MsiFanPanelButton extends PanelMenu.Button {
    _init(model) {
        super._init(0.0, 'MSI Fan Control', false);

        this._model = model;
        this._destroyed = false;

        const box = new St.BoxLayout({
            style_class: 'panel-status-menu-box msi-fan-panel-box',
        });
        this._icon = new St.Icon({
            icon_name: 'weather-windy-symbolic',
            style_class: 'system-status-icon',
        });
        box.add_child(this._icon);
        this.add_child(box);

        this._view = new FanMenuView(this.menu, model, {nativeHeader: false});
        this.menu.connect('open-state-changed', (menu, open) => {
            if (open)
                this._model.refresh();
        });

        this.connect('destroy', () => this._cleanup());
        this._disconnectModel = model.connect(() => this._sync());
    }

    _cleanup() {
        if (this._destroyed)
            return;
        this._destroyed = true;
        if (this._disconnectModel) {
            this._disconnectModel();
            this._disconnectModel = null;
        }
    }

    destroy() {
        this._cleanup();
        super.destroy();
    }

    _sync() {
        if (this._destroyed)
            return;
        this._view.update();

        const state = this._model.state;
        const error = this._model.error;
        this._icon.icon_name = error ? 'dialog-warning-symbolic' : iconForState(state);

        const parts = ['MSI Fan Control'];
        if (state) {
            const mode = state.mode ?? 'unavailable';
            parts.push(`${MODE_LABELS[mode] ?? mode} mode`);
            const temp = state.readings?.cpu_temp;
            if (temp != null)
                parts.push(`${temp} \u00b0C`);
            if (state.cooler_boost)
                parts.push('Cooler Boost on');
        } else if (error) {
            parts.push('helper unavailable');
        }
        this.accessible_name = parts.join(' \u00b7 ');
    }
});

export default class MsiFanControlExtension extends Extension {
    enable() {
        this._model = new FanControlModel();

        // Quick Settings tile (its own menu button opens the full options).
        this._qsIndicator = new SystemIndicator();
        this._toggle = new MsiFanToggle(this._model);
        this._qsIndicator.quickSettingsItems.push(this._toggle);
        Main.panel.statusArea.quickSettings.addExternalIndicator(this._qsIndicator);

        // Interactive top-bar icon with a direct dropdown menu.
        this._panelButton = new MsiFanPanelButton(this._model);
        Main.panel.addToStatusArea(PANEL_ROLE, this._panelButton, 0, 'right');
    }

    disable() {
        if (this._panelButton) {
            this._panelButton.destroy();
            this._panelButton = null;
        }
        if (this._toggle) {
            this._toggle.destroy();
            this._toggle = null;
        }
        if (this._qsIndicator) {
            this._qsIndicator.quickSettingsItems = [];
            this._qsIndicator.destroy();
            this._qsIndicator = null;
        }
        if (this._model) {
            this._model.destroy();
            this._model = null;
        }
    }
}
