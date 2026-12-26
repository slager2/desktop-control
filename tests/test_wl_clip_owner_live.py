"""Live: the Wayland clipboard helper under a nested sway (DESKTOP_LIVE=1, see test_wayland_live.py)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time

import pytest

from desktop_control.backends import platform_name
from desktop_control.wl_clip_owner import WlClipOwner

pytestmark = [
    pytest.mark.live,
    pytest.mark.wayland,
    pytest.mark.skipif(platform_name() != "wayland" or not os.environ.get("SWAYSOCK") or not shutil.which("wl-paste"),
                       reason="needs a sway Wayland session (SWAYSOCK set) and wl-clipboard"),
]
T = "<table><tr><td>Имя</td></tr></table>"
HINT = "x-kde-passwordManagerHint"
# A window that prints what a paste into a rich editor (HTML) and into a plain field (text) would get.
READER = r'''
import json
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk
w = Gtk.Window(title="dc-clip-reader")
v = Gtk.TextView()
w.add(v)
w.show_all()
def read():
    c = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    got = c.wait_for_contents(Gdk.Atom.intern("text/html", False))
    v.get_buffer().paste_clipboard(c, None, True)
    def show():
        b = v.get_buffer()
        print(json.dumps([got.get_data().decode() if got else None, b.get_text(*b.get_bounds(), True)]), flush=True)
        Gtk.main_quit()
    GLib.timeout_add(500, show)
v.connect("focus-in-event", lambda *a: GLib.timeout_add(300, read) and False)
GLib.timeout_add_seconds(15, Gtk.main_quit)
Gtk.main()
'''


def wl_paste(*args) -> str:
    return subprocess.run(["wl-paste", "--no-newline", *args], capture_output=True, text=True, timeout=5).stdout


def test_both_types_without_focus_and_until_someone_copies():
    o = WlClipOwner({"text/html": T, "text/plain;charset=utf-8": "Имя", "UTF8_STRING": "Имя", HINT: "secret"})
    try:
        assert set(wl_paste("--list-types").split()) >= {"text/html", "text/plain;charset=utf-8", "UTF8_STRING", HINT}
        assert wl_paste("--type", "text/html") == T and wl_paste("--type", "text/plain;charset=utf-8") == "Имя"
        assert wl_paste("--type", "UTF8_STRING") == "Имя" and wl_paste("--type", HINT) == "secret" and o.owns()
        subprocess.run(["wl-copy", "other"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=True)
        assert not o.owns()
    finally:
        o.release()
    assert wl_paste() == "other"


def test_a_gtk_window_reads_html_and_text_and_release_empties():
    o = WlClipOwner({"text/html": T, "text/plain;charset=utf-8": "Имя", "UTF8_STRING": "Имя", HINT: "secret"})
    try:
        p = subprocess.run(["/usr/bin/python3", "-c", READER], capture_output=True, text=True, timeout=20)
        assert json.loads(p.stdout) == [T, "Имя"], p.stderr[-500:]
        assert o.owns()
    finally:
        o.release()
    time.sleep(0.1)
    assert T not in wl_paste()


def test_a_large_table():
    big = "<table>" + "<tr><td>ячейка</td></tr>" * 30_000 + "</table>"
    o = WlClipOwner({"text/html": big, "UTF8_STRING": "x"})
    try:
        assert wl_paste("--type", "text/html") == big
    finally:
        o.release()


FIELD = r'''
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk
w = Gtk.Window(title="dc-plain-field")
v = Gtk.TextView()
w.add(v)
b = v.get_buffer()
b.connect("changed", lambda *_: print("TEXT " + b.get_text(*b.get_bounds(), True), flush=True))
seen = []  # focus may come twice while the window is laid out: say "ready" once
v.connect("focus-in-event", lambda *a: bool(seen or seen.append(1) or print("ready", flush=True)) and False)
w.show_all()
GLib.timeout_add_seconds(20, Gtk.main_quit)
Gtk.main()
'''


def test_paste_html_gives_a_plain_field_the_text_and_restores_the_clipboard():
    from desktop_control.backends.wayland import WaylandBackend
    subprocess.run(["wl-copy", "old clipboard"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=True)
    p = subprocess.Popen(["/usr/bin/python3", "-c", FIELD], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "ready"
        time.sleep(0.3)
        assert WaylandBackend().paste_html(T, "Имя", lambda: None) == ""
        assert p.stdout.readline().strip() == "TEXT Имя"
        assert wl_paste() == "old clipboard"
    finally:
        p.kill()
        p.wait()
