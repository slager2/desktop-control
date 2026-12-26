"""Live smoke tests for the Wayland backend under a nested sway (see the live-sway CI job).

Run only with DESKTOP_LIVE=1 inside a sway session (SWAYSOCK and WAYLAND_DISPLAY set), e.g.:
  DISPLAY=:N WLR_BACKENDS=x11 WLR_RENDERER=pixman sway -c tests-sway.conf &   (:N: a hidden X server)
  DESKTOP_LIVE=1 pytest -m "live and wayland"
Not WLR_BACKENDS=headless: without input devices its seat has no pointer, so clicks reach no app.
The sway config must use `default_border none`: the GTK window then fills the output with no title
bar, so window rect + widget offset inside the window = screen position.

The GTK3 window runs under the system python3 (python3-gi), prints its widgets' offsets inside the
window as JSON, then one JSON line per event (clicked, value, scroll).
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time

import pytest

import desktop_control.server as server
from desktop_control.backends import platform_name

pytestmark = [
    pytest.mark.live,
    pytest.mark.wayland,
    pytest.mark.skipif(platform_name() != "wayland" or not os.environ.get("SWAYSOCK"),
                       reason="needs a sway Wayland session (SWAYSOCK set)"),
]

SYS_PY = os.environ.get("DESKTOP_SYSTEM_PYTHON", "/usr/bin/python3")
TITLE = "dc-test-gtk"
TEXT = "Привет мир"

GTK_APP = r'''
import json, sys
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

win = Gtk.Window(title=sys.argv[1])
win.set_default_size(800, 600)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
button = Gtk.Button(label="Press me")
entry = Gtk.Entry()
sw = Gtk.ScrolledWindow()
sw.set_vexpand(True)
lines = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
for i in range(300):
    lines.pack_start(Gtk.Label(label=f"line {i}"), False, False, 0)
sw.add(lines)
for w, grow in ((button, False), (entry, False), (sw, True)):
    box.pack_start(w, grow, grow, 0)
win.add(box)


def out(**kw):
    sys.stdout.write(json.dumps(kw, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def geo(w):
    x, y = w.translate_coordinates(win, 0, 0)
    a = w.get_allocation()
    return {"x": x, "y": y, "w": a.width, "h": a.height}


def report():
    out(event="geometry", button=geo(button), entry=geo(entry), scroll=geo(sw))
    return False


button.connect("clicked", lambda b: out(event="clicked"))
entry.connect("activate", lambda e: out(event="value", text=e.get_text()))
sw.get_vadjustment().connect("value-changed", lambda a: out(event="scroll", value=a.get_value()))
win.connect("destroy", Gtk.main_quit)
win.show_all()
GLib.timeout_add(800, report)
GLib.timeout_add_seconds(90, Gtk.main_quit)
Gtk.main()
'''


@pytest.fixture(autouse=True)
def real_backend():
    server.set_backend(None)
    yield


class GtkApp:
    def __init__(self):
        env = {**os.environ, "GDK_BACKEND": "wayland", "PYTHONIOENCODING": "utf-8", "NO_AT_BRIDGE": "1"}
        self.p = subprocess.Popen([SYS_PY, "-c", GTK_APP, TITLE], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, encoding="utf-8", env=env)
        self.events: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.p.stdout:
            try:
                self.events.put(json.loads(line))
            except ValueError:
                pass

    def wait(self, name: str, timeout: float = 10, pred=lambda e: True) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                e = self.events.get(timeout=max(0.05, end - time.monotonic()))
            except queue.Empty:
                break
            if e.get("event") == name and pred(e):
                return e
        err = self.p.stderr.read() if self.p.poll() is not None else ""
        pytest.fail(f"GTK window: no {name!r} event in {timeout:g} s {err[-500:]}")

    def close(self):
        if self.p.poll() is None:
            self.p.kill()


@pytest.fixture
def gtk():
    if subprocess.run([SYS_PY, "-c", "import gi; gi.require_version('Gtk', '3.0')"],
                      capture_output=True, timeout=20).returncode != 0:
        pytest.skip(f"{SYS_PY} has no python3-gi with GTK 3")
    app = GtkApp()
    try:
        geo = app.wait("geometry", timeout=20)
        win = _wait_window(TITLE)
        yield app, geo, win
    finally:
        app.close()


def _wait_window(title: str, timeout: float = 10) -> dict:
    from desktop_control.backends import detect

    b = detect()
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        hit = [w for w in b.windows() if title in w["title"]]
        if hit:
            return hit[0]
        time.sleep(0.3)
    pytest.fail(f"window {title!r} did not appear in swaymsg get_tree")


def _center_in_shot(win: dict, g: dict) -> tuple[int, int]:
    """Widget offset inside the window -> screenshot pixels of its centre."""
    server.screenshot()
    return server.to_shot(server.view(), win["x"] + g["x"] + g["w"] // 2, win["y"] + g["y"] + g["h"] // 2)


def test_screenshot_via_grim():
    assert shutil.which("grim"), "grim not installed"
    from mcp.server.fastmcp import Image

    parts = server.screenshot()
    parts = parts if isinstance(parts, (list, tuple)) else [parts]
    assert any(isinstance(p, Image) for p in parts)
    from desktop_control.backends import detect

    b = detect()
    img = b.grab(0, 0, 64, 32)
    assert img.size == (64, 32)
    assert b._shot_method == "grim"


def test_click_gtk_button(gtk):
    app, geo, win = gtk
    server.focus_window(TITLE)
    x, y = _center_in_shot(win, geo["button"])
    server.click(x, y)
    app.wait("clicked", timeout=5)


def test_type_cyrillic_into_gtk_entry(gtk):
    app, geo, win = gtk
    server.focus_window(TITLE)
    x, y = _center_in_shot(win, geo["entry"])
    server.click(x, y)
    server.type_text(TEXT, enter=True)
    e = app.wait("value", timeout=10)
    assert e["text"] == TEXT


def test_scroll_gtk_list(gtk):
    app, geo, win = gtk
    server.focus_window(TITLE)
    x, y = _center_in_shot(win, geo["scroll"])
    server.scroll(x, y, "down", 5)
    app.wait("scroll", timeout=5, pred=lambda e: e["value"] > 0)
