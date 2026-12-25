"""Live X11 check of in-process XTest input (DESKTOP_LIVE=1, an X display nobody is using):
keys with Shift-level symbols, shortcuts, and type_text arrive in a GTK entry; nothing stays pressed."""
from __future__ import annotations

import shutil
import subprocess
import sys
import time

import pytest

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("xdotool"),
                                 reason="X11 only")]

ENTRY = r'''
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib
w = Gtk.Window(title="dc-xtest-entry")
w.set_default_size(400, 80)
w.move(220, 220)
e = Gtk.Entry()
w.add(e)
e.connect("changed", lambda *_: print("TEXT " + e.get_text(), flush=True))
w.connect("destroy", Gtk.main_quit)
w.show_all()
GLib.timeout_add(300, lambda: print("ready", flush=True) and False)
GLib.timeout_add(30000, Gtk.main_quit)
Gtk.main()
'''


@pytest.fixture
def entry(tmp_path):
    if subprocess.run(["/usr/bin/python3", "-c", "import gi; gi.require_version('Gtk', '3.0')"],
                      capture_output=True, timeout=20).returncode:
        pytest.skip("no GTK 3")
    from desktop_control.backends.x11 import X11Backend
    b = X11Backend()
    if b._x() is None:
        pytest.skip("XTest not available")
    script = tmp_path / "entry.py"
    script.write_text(ENTRY)
    p = subprocess.Popen(["/usr/bin/python3", str(script)], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "ready"
        time.sleep(0.5)
        w = next(w for w in b.windows() if w["title"] == "dc-xtest-entry")
        b.focus(w)
        time.sleep(0.4)
        b.click(w["x"] + w["w"] // 2, w["y"] + w["h"] // 2)
        time.sleep(0.2)
        yield b, p
    finally:
        p.terminate()


def last_text(p) -> str:
    time.sleep(0.4)
    p.terminate()
    out, _ = p.communicate(timeout=5)
    lines = [ln[5:] for ln in out.splitlines() if ln.startswith("TEXT ")]
    return lines[-1] if lines else ""


def test_keys_and_type_text_arrive(entry):
    b, p = entry
    b.keys(["H", "i", "plus", "1", "space"])
    b.type_text("Привет, мир")
    b.keys(["Home", "Delete"])  # drop the "H": the shortcut path really moves the caret
    xl = b._x()
    mods = xl.modifier_keycodes()
    assert not (xl.pressed_keycodes() & mods), "a modifier stayed pressed"
    assert last_text(p) == "i+1 Привет, мир"


def test_ctrl_a_backspace_clears(entry):
    b, p = entry
    b.type_text("something")
    b.keys(["ctrl+a", "BackSpace"])
    b.keys(["x"])
    assert last_text(p) == "x"
