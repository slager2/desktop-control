"""Live X11 (DESKTOP_LIVE=1, a display nobody is using): the app rules with two overlapping GTK windows of our own."""
from __future__ import annotations

import io
import shutil
import subprocess
import sys
import time

import pytest
from PIL import Image

import desktop_control.app_rules as R
import desktop_control.server as server
from desktop_control.backends import BackendError

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("wmctrl"),
                                 reason="X11 with wmctrl only")]
SECRET = "dc-Family passwords"
WIN = r'''
import sys, gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk
app, title, color, x, y, w, h = *sys.argv[1:4], *map(int, sys.argv[4:8])
Gtk.Settings.get_default().set_property("gtk-cursor-blink", False)
GLib.set_prgname(app)
Gdk.set_program_class(app)
win = Gtk.Window(title=title)
win.set_default_size(w, h)
win.move(x, y)
c = Gdk.RGBA()
c.parse(color)
box = Gtk.EventBox()
box.override_background_color(0, c)
entry = Gtk.Entry(valign=Gtk.Align.END)
box.add(entry)
box.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
box.connect("button-press-event", lambda *a: print("press", flush=True))
entry.connect("changed", lambda e: print("text " + e.get_text(), flush=True))
def key(_, e):
    if e.keyval == Gdk.KEY_F9:
        import subprocess
        subprocess.Popen(["wmctrl", "-a", sys.argv[8]])
win.connect("key-press-event", key)
win.add(box)
win.show_all()
if len(sys.argv) > 9:  # a changing window
    def blink():
        n = blink.n = getattr(blink, "n", 0) + 1
        c.parse("#ff0000" if n % 2 else "#00ff00")
        box.override_background_color(0, c)
        return True
    GLib.timeout_add(60, blink)
GLib.timeout_add(400, lambda: print("ready", flush=True) and False)
GLib.timeout_add_seconds(60, Gtk.main_quit)
Gtk.main()
'''


@pytest.fixture
def desk(monkeypatch, tmp_path):
    if subprocess.run(["/usr/bin/python3", "-c", "import gi; gi.require_version('Gtk', '3.0')"],
                      capture_output=True, timeout=20).returncode:
        pytest.skip("no GTK 3")
    procs, logs = [], []

    def open_window(*args):
        log = tmp_path / f"{len(procs)}.log"
        logs.append(log)
        with log.open("w") as f:
            procs.append(subprocess.Popen(["/usr/bin/python3", "-c", WIN, *map(str, args)], stdout=f))
        for _ in range(100):
            if "ready" in log.read_text():
                return log
            time.sleep(0.1)
        raise AssertionError("the window did not open")

    def rules(**env):
        monkeypatch.setattr(server, "RULES", R.AppRules(env))
        server.set_backend(None)
        if server.backend().name != "x11":
            pytest.skip("X11 only")
        monkeypatch.setattr(server.backend(), "idle_ms", lambda: None)
        server.screenshot()
    yield open_window, rules
    for p in procs:
        p.kill()
        p.wait()
    monkeypatch.undo()
    server.set_backend(None)


def two(open_window, *extra):
    """The secret window at 200,200 500x300, the free one over its right half."""
    secret = open_window("dcsecret", SECRET, "#ff0000", 200, 200, 500, 300, "dc-free", *extra)
    return secret, open_window("dcfree", "dc-free", "#0000ff", 450, 150, 500, 420, SECRET)


def shot():
    out = server.screenshot()
    assert SECRET not in out[0]
    return Image.open(io.BytesIO(out[1].data)).convert("RGB")


def real(img, x, y):
    k = server.view()["k"]
    return img.getpixel((round(x * k), round(y * k)))


def at(x, y):
    return server.shot(x, y)


def dark(c):
    return sum(c) < 60


def test_pictures(desk):
    open_window, rules = desk
    two(open_window)
    rules()
    img = shot_plain = Image.open(io.BytesIO(server.screenshot()[1].data)).convert("RGB")
    assert real(img, 250, 330)[0] > 200  # the secret window is there and red
    rules(DESKTOP_DENY_APPS="dcsecret")
    w = next(w for w in server.backend().windows() if "dcsecret" in w["app"].lower())
    img = shot()
    assert dark(real(img, 250, 330)) and real(img, 600, 330)[2] > 200  # its free part black, the free window whole
    assert dark(real(img, w["x"] + 60, w["y"] - 10)) and not dark(real(shot_plain, w["x"] + 60, w["y"] - 10))  # the title bar
    server.focus_window("dcfree")
    subprocess.run(["wmctrl", "-ia", w["id"]], check=True, timeout=5)
    time.sleep(0.5)
    assert dark(real(shot(), 600, 330))  # on top now: black there too
    rules(DESKTOP_ALLOW_APPS="dcfree")
    assert dark(real(shot(), 250, 330))


def test_mouse_and_keyboard(desk):
    open_window, rules = desk
    secret, free = two(open_window)
    rules(DESKTOP_DENY_APPS="dcsecret")
    server.click(*at(600, 330))
    assert free.read_text().count("press") == 1
    for act in (lambda: server.click(*at(250, 330)), lambda: server.drag(*at(600, 330), *at(250, 330)),
                lambda: server.focus_window("dcsecret"), lambda: server.read_text("dcsecret"),
                lambda: server.ui_find(window="dcsecret"), lambda: server.screenshot(window="dcsecret")):
        with pytest.raises(BackendError, match="DESKTOP_DENY_APPS") as e:
            act()
        assert SECRET not in str(e.value)
    assert "press" not in secret.read_text() and free.read_text().count("press") == 1
    server.type_text("abc")
    assert "text abc" in free.read_text()
    out = server.batch([{"tool": "key", "combo": "F9"}, {"tool": "type_text", "text": "leak"}], look=False)  # F9 raises the secret one
    assert "skipped" in out and SECRET not in out
    time.sleep(0.5)
    with pytest.raises(BackendError):
        server.type_text("leak")
    assert "leak" not in secret.read_text() + free.read_text()
    assert SECRET not in server.list_windows() and "[hidden]" in server.list_windows()


def test_changes_inside_the_black_do_not_count(desk):
    open_window, rules = desk
    two(open_window, "blink")
    rules()
    seen = []
    for _ in range(12):  # one look can meet the same phase of the blinking
        seen.append(isinstance(server.screenshot(skip_if_unchanged=True), str))
        time.sleep(0.13)
    assert not all(seen)  # without the rules the blinking does count
    rules(DESKTOP_DENY_APPS="dcsecret")
    server.focus_window("dcfree")
    time.sleep(0.5)
    server.move_mouse(*at(800, 400))
    server.screenshot()
    for _ in range(5):
        assert isinstance(server.screenshot(skip_if_unchanged=True), str)
    assert "no visible change" in server.move_mouse(*at(810, 400))


def test_allow_list(desk):
    open_window, rules = desk
    _, free = two(open_window)
    rules(DESKTOP_ALLOW_APPS="dcfree")
    server.click(*at(600, 330))
    server.type_text("abc")
    assert "text abc" in free.read_text()
    for act in (lambda: server.click(*at(250, 330)), lambda: server.click(*at(1500, 900)), lambda: server.key("alt+Tab"),
                lambda: server.launch("xterm")):
        with pytest.raises(BackendError, match="DESKTOP_ALLOW_APPS"):
            act()


def test_news_of_a_new_window(desk):
    open_window, rules = desk
    open_window("dcfree", "dc-free", "#0000ff", 450, 150, 500, 420, SECRET)
    rules(DESKTOP_DENY_APPS="dcsecret")
    server.click(*at(600, 330))
    open_window("dcsecret", SECRET, "#ff0000", 1200, 200, 300, 300, "dc-free")
    out = server.move_mouse(*at(610, 330))
    assert "new window" in out and "[hidden]" in out and SECRET not in out
