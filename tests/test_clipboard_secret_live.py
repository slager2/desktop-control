"""Live X11: type_text while a password manager owns the clipboard (DESKTOP_LIVE=1)."""
from __future__ import annotations

import os
import shutil
import subprocess

import pytest
from test_x11_live_xtest import entry, last_text  # noqa: F401  (fixture)

import desktop_control.server as server

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not os.environ.get("DISPLAY") or not shutil.which("xclip"), reason="X11 only")]
PASSWORD = "correct-horse-battery"

OWNER = r'''
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk
offers = {"x-kde-passwordManagerHint": b"secret", "UTF8_STRING": b"%s"}
w = Gtk.Invisible()
for i, n in enumerate(offers):
    Gtk.selection_add_target(w, Gdk.SELECTION_CLIPBOARD, Gdk.Atom.intern(n, False), i)
w.connect("selection-get", lambda w, sd, info, t: sd.set(sd.get_target(), 8, list(offers.values())[info]))
w.connect("selection-clear-event", lambda *a: Gtk.main_quit())
Gtk.selection_owner_set(w, Gdk.SELECTION_CLIPBOARD, 0)
print("ready", flush=True)
GLib.timeout_add_seconds(40, Gtk.main_quit)
Gtk.main()
''' % PASSWORD


def xclip(*args) -> str:
    return subprocess.run(["xclip", "-selection", "clipboard", "-o", *args], capture_output=True, timeout=5).stdout.decode()


def test_password_does_not_come_back_as_plain_text(entry):  # noqa: F811
    b, p = entry
    owner = subprocess.Popen(["/usr/bin/python3", "-c", OWNER], stdout=subprocess.PIPE, text=True)
    try:
        assert owner.stdout.readline().strip() == "ready"
        assert xclip("-t", "UTF8_STRING") == PASSWORD  # the owner really serves it
        server.set_backend(b)
        out = server.type_text("Привет")
    finally:
        server.set_backend(None)
        owner.terminate()
        owner.wait(5)
    assert "clipboard held a secret and was cleared" in out
    assert PASSWORD not in xclip()
    assert last_text(p) == "Привет"
