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
import sys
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

# A slider, and below it an area that reports every pointer event it gets.
POINTER_APP = r'''
import json, sys
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk

win = Gtk.Window(title=sys.argv[1])
win.set_default_size(800, 600)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
scale.set_draw_value(False)
area = Gtk.EventBox()
area.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                | Gdk.EventMask.SCROLL_MASK | Gdk.EventMask.SMOOTH_SCROLL_MASK)
box.pack_start(scale, False, False, 0)
box.pack_start(area, True, True, 0)
win.add(box)


def out(**kw):
    sys.stdout.write(json.dumps(kw) + "\n")
    sys.stdout.flush()


def geo(w):
    x, y = w.translate_coordinates(win, 0, 0)
    a = w.get_allocation()
    return {"x": x, "y": y, "w": a.width, "h": a.height}


def ready():
    r = scale.get_range_rect()
    out(event="geometry", slider={**geo(scale), "from": r.x, "len": r.width}, area=geo(area))
    return False


def scrolled(w, e):
    ok, dx, dy = e.get_scroll_deltas()
    if not ok:
        dx, dy = {Gdk.ScrollDirection.UP: (0, -1), Gdk.ScrollDirection.DOWN: (0, 1),
                  Gdk.ScrollDirection.LEFT: (-1, 0), Gdk.ScrollDirection.RIGHT: (1, 0)}[e.direction]
    out(event="wheel", dx=dx, dy=dy)


held = Gdk.ModifierType.BUTTON1_MASK
area.connect("button-press-event", lambda w, e: out(event="press", x=e.x, y=e.y, button=e.button))
area.connect("button-release-event", lambda w, e: out(event="release", x=e.x, y=e.y, button=e.button))
area.connect("motion-notify-event", lambda w, e: out(event="motion", x=e.x, y=e.y, held=bool(e.state & held)))
area.connect("scroll-event", scrolled)
scale.connect("value-changed", lambda s: out(event="slider", value=s.get_value()))
win.connect("destroy", Gtk.main_quit)
win.show_all()
GLib.timeout_add(800, ready)
GLib.timeout_add_seconds(90, Gtk.main_quit)
Gtk.main()
'''


@pytest.fixture(autouse=True)
def real_backend():
    server.set_backend(None)
    yield


class GtkApp:
    def __init__(self, script: str = GTK_APP):
        env = {**os.environ, "GDK_BACKEND": "wayland", "PYTHONIOENCODING": "utf-8", "NO_AT_BRIDGE": "1"}
        self.p = subprocess.Popen([SYS_PY, "-c", script, TITLE], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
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

    def collect(self, quiet: float = 0.7, limit: float = 10) -> list[dict]:
        """Every event until none came for `quiet` s."""
        got, end = [], time.monotonic() + limit
        while time.monotonic() < end:
            try:
                got.append(self.events.get(timeout=quiet))
            except queue.Empty:
                break
        return got

    def close(self):
        if self.p.poll() is None:
            self.p.kill()


@pytest.fixture
def gtk():
    yield from _gtk(GTK_APP)


@pytest.fixture
def pointer():
    yield from _gtk(POINTER_APP)


def _gtk(script):
    if subprocess.run([SYS_PY, "-c", "import gi; gi.require_version('Gtk', '3.0')"],
                      capture_output=True, timeout=20).returncode != 0:
        pytest.skip(f"{SYS_PY} has no python3-gi with GTK 3")
    app = GtkApp(script)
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


@pytest.mark.parametrize("direction,amount,want", [("down", 5, (0, 5)), ("up", 3, (0, -3)),
                                                   ("right", 4, (4, 0)), ("left", 2, (-2, 0))])
def test_scroll_direction_and_amount(pointer, direction, amount, want):
    app, geo, win = pointer
    server.focus_window(TITLE)
    x, y = _center_in_shot(win, geo["area"])
    server.scroll(x, y, direction, amount)
    wheel = [e for e in app.collect() if e["event"] == "wheel"]
    assert len(wheel) == amount
    # GTK 3 divides by 10, and one notch of a real wheel is 15 (libinput): 1.5 for each
    assert (sum(e["dx"] for e in wheel), sum(e["dy"] for e in wheel)) == pytest.approx([1.5 * v for v in want])


def test_drag_moves_a_gtk_slider(pointer):
    app, geo, win = pointer
    server.focus_window(TITLE)
    server.screenshot()
    s = geo["slider"]
    y = win["y"] + s["y"] + s["h"] // 2
    left, right = win["x"] + s["x"] + s["from"], win["x"] + s["x"] + s["from"] + s["len"]
    x0, y0 = server.to_shot(server.view(), left + 8, y)  # the knob of a slider at 0
    x1, y1 = server.to_shot(server.view(), (left + right) // 2, y)
    server.drag(x0, y0, x1, y1)
    values = [e["value"] for e in app.collect() if e["event"] == "slider"]
    assert len(values) >= 5, values  # it moved along, not in one jump
    assert values == sorted(values) and abs(values[-1] - 50) <= 3


def test_drag_is_one_press_motion_with_the_button_held_one_release(pointer):
    app, geo, win = pointer
    server.focus_window(TITLE)
    server.screenshot()
    a = geo["area"]
    p0, p1 = (a["x"] + 100, a["y"] + 100), (a["x"] + 400, a["y"] + 300)
    server.drag(*server.to_shot(server.view(), win["x"] + p0[0], win["y"] + p0[1]),
                *server.to_shot(server.view(), win["x"] + p1[0], win["y"] + p1[1]))
    ev = [e for e in app.collect() if e["event"] in ("press", "motion", "release")]
    kinds = [e["event"] for e in ev]
    assert kinds.count("press") == kinds.count("release") == 1
    i, j = kinds.index("press"), kinds.index("release")
    assert (ev[i]["x"], ev[i]["y"]) == pytest.approx((100, 100), abs=1.5)
    assert (ev[j]["x"], ev[j]["y"]) == pytest.approx((400, 300), abs=1.5)
    moves = ev[i + 1:j]
    assert len(moves) >= 8 and all(e["event"] == "motion" and e["held"] for e in moves)


HOLDER = """
import sys, time
import desktop_control.server as server
x, y = map(int, sys.argv[1:])
server.install_shutdown_handlers()
b = server.backend()
b.move(x, y)
b.button("left", True)
b.move(x + 40, y + 40)
print("held", flush=True)
sys.stdin.read()  # stdin closes: a normal exit
"""


@pytest.mark.parametrize("how", ["exit", "SIGTERM"])  # nothing can release after SIGKILL
def test_a_held_button_does_not_outlive_the_server(pointer, how):
    app, geo, win = pointer
    server.focus_window(TITLE)
    a = geo["area"]
    p = subprocess.Popen([sys.executable, "-c", HOLDER, str(win["x"] + a["x"] + 100), str(win["y"] + a["y"] + 100)],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "held"
        app.wait("press", timeout=5)
        assert not [e for e in app.collect(0.5) if e["event"] == "release"]
        if how == "SIGTERM":
            p.terminate()
        else:
            p.stdin.close()
        app.wait("release", timeout=3)
    finally:
        p.kill()
        p.wait()


def test_buttons_arrive(pointer):
    app, geo, win = pointer
    server.focus_window(TITLE)
    x, y = _center_in_shot(win, geo["area"])
    for button, code in (("left", 1), ("middle", 2), ("right", 3)):
        server.click(x, y, button)
        got = [(e["event"], e["button"]) for e in app.collect(0.4) if e["event"] in ("press", "release")]
        assert got == [("press", code), ("release", code)]
