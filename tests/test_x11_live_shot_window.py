"""Live X11 (DESKTOP_LIVE=1, a display nobody is using): screenshot(window=...) of our own GTK windows."""
from __future__ import annotations

import io
import shutil
import subprocess
import sys
import time

import pytest
from PIL import Image

import desktop_control.server as server
from desktop_control.backends import BackendError

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("wmctrl"),
                                 reason="X11 with wmctrl only")]
WIN = r'''
import sys, gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk
title, color, x, y, w, h = sys.argv[1], sys.argv[2], *map(int, sys.argv[3:7])
win = Gtk.Window(title=title)
win.set_default_size(w, h)
win.move(x, y)
c = Gdk.RGBA()
c.parse(color)
box = Gtk.EventBox()
box.override_background_color(0, c)
win.add(box)
win.show_all()
GLib.timeout_add(400, lambda: print("ready", flush=True) and False)
GLib.timeout_add_seconds(40, Gtk.main_quit)
Gtk.main()
'''


def open_window(*args) -> subprocess.Popen:
    if subprocess.run(["/usr/bin/python3", "-c", "import gi; gi.require_version('Gtk', '3.0')"],
                      capture_output=True, timeout=20).returncode:
        pytest.skip("no GTK 3")
    p = subprocess.Popen(["/usr/bin/python3", "-c", WIN, *map(str, args)], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "ready"
    return p


def test_window_shot_covered_and_minimized():
    procs = []
    try:
        server.set_backend(None)
        if server.backend().name != "x11":
            pytest.skip("X11 only")
        procs.append(open_window("dc-red", "#ff0000", 100, 100, 500, 300))
        info, img = server.screenshot(window="dc-red")
        assert "covered" not in info and "order" not in info
        pic = Image.open(io.BytesIO(img.data))
        r, g, b = pic.getpixel((pic.width - 20, pic.height - 20))
        assert r > 230 and g < 40 and b < 40
        same = server.screenshot(window="dc-red", skip_if_unchanged=True)
        assert isinstance(same, str) and "not changed" in same
        procs.append(open_window("dc-blue", "#0000ff", 300, 200, 500, 300))
        out = server.screenshot(window="dc-red", skip_if_unchanged=True)
        assert not isinstance(out, str) and 'covered by "dc-blue"' in out[0]
        assert 'active window: "dc-red"' not in server.screenshot(window="dc-red")[0]  # it was not brought forward
        subprocess.run(["xdotool", "windowminimize", server.find_window("dc-red")["id"]], check=True, timeout=5)
        time.sleep(0.5)
        with pytest.raises(BackendError, match="minimized"):
            server.screenshot(window="dc-red")
    finally:
        for p in procs:
            p.kill()
            p.wait()
        server.set_backend(None)
