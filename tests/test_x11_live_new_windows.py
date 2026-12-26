"""Live X11 (DESKTOP_LIVE=1, a display nobody is using): a click that opens a dialog says so."""
from __future__ import annotations

import subprocess
import sys

import pytest

import desktop_control.server as server

pytestmark = [pytest.mark.live, pytest.mark.skipif(not sys.platform.startswith("linux"), reason="X11 only")]
WIN = r'''
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk
w = Gtk.Window(title="dc-main")
w.set_default_size(400, 200)
b = Gtk.Button(label="Open")
dialogs = []
def toggle(_):
    if dialogs:
        dialogs.pop().destroy()
        return
    d = Gtk.Window(title="Сохранить изменения?", transient_for=w)
    d.set_default_size(200, 80)
    d.connect("key-press-event", lambda d, e: toggle(None))
    d.show_all()
    dialogs.append(d)
b.connect("clicked", toggle)
w.add(b)
w.show_all()
GLib.timeout_add(500, lambda: print("ready", flush=True) and False)
GLib.timeout_add_seconds(40, Gtk.main_quit)
Gtk.main()
'''


def test_dialog_opens_and_closes():
    if subprocess.run(["/usr/bin/python3", "-c", "import gi; gi.require_version('Gtk', '3.0')"],
                      capture_output=True, timeout=20).returncode:
        pytest.skip("no GTK 3")
    p = subprocess.Popen(["/usr/bin/python3", "-c", WIN], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "ready"
        server.set_backend(None)
        if server.backend().name != "x11":
            pytest.skip("X11 only")
        server.focus_window("dc-main")
        w = server.find_window("dc-main")
        x, y = server.shot(w["x"] + w["w"] / 2, w["y"] + w["h"] / 2)
        out = server.click(x, y)
        # the dialog may come up after the click has answered: then the next call says it
        out += server.screenshot()[0]
        assert 'new window: "Сохранить изменения?" (active)' in out
        out = server.key("space") + server.screenshot()[0]
        assert 'window closed: "Сохранить изменения?"' in out and 'active window is now "dc-main"' in out
    finally:
        p.kill()
        p.wait()
        server.set_backend(None)
