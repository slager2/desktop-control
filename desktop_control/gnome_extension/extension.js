// What GNOME Shell tells nobody else: the windows with their order, the pointer, the keyboard layout in use.
// D-Bus: org.gnome.Shell, /org/desktop_control/Shell, org.desktop_control.Shell
import Gio from 'gi://Gio';
import Meta from 'gi://Meta';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {getInputSourceManager} from 'resource:///org/gnome/shell/ui/status/keyboard.js';

const XML = `<node><interface name="org.desktop_control.Shell">
  <method name="State"><arg type="s" direction="out"/></method>
  <method name="Do"><arg type="t" direction="in"/><arg type="s" direction="in"/>
    <arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="s" direction="out"/></method>
</interface></node>`;

const T = Meta.WindowType;
const WINDOWS = [T.NORMAL, T.DIALOG, T.MODAL_DIALOG, T.UTILITY];
const NOBODY = [T.DESKTOP, T.DOCK];

// GNOME 49 dropped the flags and get_maximized()
const maximized = w => w.get_maximized ? w.get_maximized() === Meta.MaximizeFlags.BOTH : w.is_maximized();

export default class DesktopControl {
    enable() {
        this._dbus = Gio.DBusExportedObject.wrapJSObject(XML, this);
        this._dbus.export(Gio.DBus.session, '/org/desktop_control/Shell');
    }

    disable() {
        this._dbus.unexport();
        this._dbus = null;
    }

    // windows: bottom to top, "kind" 0 for a window, 1 for a menu or tooltip of one
    State() {
        const here = global.workspace_manager.get_active_workspace();
        const focus = global.display.focus_window;
        const windows = global.get_window_actors().map(a => a.meta_window)
            .filter(w => w && !NOBODY.includes(w.get_window_type())).map(w => {
                const f = w.get_frame_rect(), b = w.get_buffer_rect();
                return {
                    id: String(w.get_id()), title: w.get_title() ?? '', app: w.get_wm_class() ?? '', pid: w.get_pid(),
                    frame: [f.x, f.y, f.width, f.height], buffer: [b.x, b.y, b.width, b.height],
                    kind: WINDOWS.includes(w.get_window_type()) ? 0 : 1, active: w === focus,
                    minimized: w.minimized, maximized: maximized(w), here: w.located_on_workspace(here),
                    scale: global.display.get_monitor_scale(w.get_monitor()), desk: w.get_workspace()?.index() ?? 0,
                };
            });
        const source = getInputSourceManager().currentSource;
        return JSON.stringify({
            windows, pointer: global.get_pointer().slice(0, 2).map(Math.floor),
            layout: source ? [source.type, source.id] : null,
            // window previews may be anywhere on the screen now
            previews: Main.overview.visible || Main.modalCount > 0,
        });
    }

    Do(id, action, a, b) {
        const w = global.get_window_actors().map(x => x.meta_window).find(x => x && x.get_id() === id);
        if (!w)
            return 'the window is gone';
        const f = w.get_frame_rect(), both = Meta.MaximizeFlags.BOTH;
        switch (action) {
        case 'activate': Main.activateWindow(w); break;
        case 'close': w.delete(global.get_current_time()); break;
        case 'minimize': w.minimize(); break;
        case 'maximize': w.get_maximized ? w.maximize(both) : w.maximize(); break;
        case 'restore':
            if (w.minimized)
                w.unminimize();
            else if (w.get_maximized)
                w.unmaximize(both);
            else
                w.unmaximize();
            break;
        case 'move':
            if (!w.allows_move())
                return 'GNOME does not let this window be moved now';
            w.move_frame(true, a, b);
            break;
        case 'resize':
            if (!w.allows_resize())
                return 'GNOME does not let this window be resized now';
            w.move_resize_frame(true, f.x, f.y, a, b);
            break;
        default: return `unknown action ${action}`;
        }
        return '';
    }
}
