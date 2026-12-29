"""Live tests on a headless GNOME Shell: scripts/gnome/run.sh runs them in a container, in three sessions:
without our extension, with it and two monitors, and with fractional scaling. A test skips itself where its session
is not the one it needs.

A second remote-control session plays the human: Mutter gives both the same kind of virtual devices.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time

import pytest

import desktop_control.server as server
from desktop_control import app_rules
from desktop_control.backends import detect, platform_name
from desktop_control.backends.base import BackendError
from desktop_control.gnome import GnomeSession

GNOME = sys.platform == "linux" and platform_name() == "wayland" and "gnome" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
pytestmark = [pytest.mark.live, pytest.mark.wayland, pytest.mark.skipif(not GNOME, reason="needs a GNOME Wayland session")]

SYS_PY = os.environ.get("DESKTOP_SYSTEM_PYTHON", "/usr/bin/python3")
EXT = bool(os.environ.get("EXTENSION"))
with_ext = pytest.mark.skipif(not EXT, reason="needs the extension (EXTENSION=1)")
without_ext = pytest.mark.skipif(EXT, reason="needs a session without the extension")
fractional = pytest.mark.skipif(not os.environ.get("FRACTIONAL"), reason="needs FRACTIONAL=1")

APP = r'''
import json, sys
import gi
V = sys.argv[4]
gi.require_version("Gtk", V)
gi.require_version("Gdk", V)
from gi.repository import Gdk, GLib, Gtk
def out(**k): print(json.dumps(k, ensure_ascii=False), flush=True)
GLib.set_prgname(sys.argv[2])
if V == "4.0":
    app = Gtk.Application(application_id=sys.argv[2])
    def start(a):
        win = Gtk.ApplicationWindow(application=a, title=sys.argv[1]); win.set_default_size(500, 300)
        box = Gtk.Box(orientation=1); b = Gtk.Button(label="Press me"); e = Gtk.Entry()
        b.connect("clicked", lambda *_: out(ev="clicked"))
        box.append(e); box.append(b); win.set_child(box); win.present()
        GLib.timeout_add(500, lambda: out(ev="ready"))
    app.connect("activate", start); app.run([])
    sys.exit()
win = Gtk.Window(title=sys.argv[1]); win.set_default_size(500, 300)
box = Gtk.Box(orientation=1); entry = Gtk.Entry(); area = Gtk.EventBox(); area.add_events(Gdk.EventMask.ALL_EVENTS_MASK)
button = Gtk.Button(label="Press me"); button.connect("clicked", lambda *_: out(ev="clicked"))
box.pack_start(entry, False, False, 0); box.pack_start(button, False, False, 0); box.pack_start(area, True, True, 0); win.add(box)
def at(w, e): return w.translate_coordinates(win, int(e.x), int(e.y))
def mouse(name): return lambda w, e: out(ev=name, x=at(w, e)[0], y=at(w, e)[1], b=e.button, n=int(e.type), st=int(e.state))
area.connect("button-press-event", mouse("press")); area.connect("button-release-event", mouse("release"))
area.connect("motion-notify-event", lambda w, e: out(ev="motion", x=at(w, e)[0], y=at(w, e)[1], held=bool(e.state & 256)))
area.connect("scroll-event", lambda w, e: out(ev="scroll", d=e.get_scroll_deltas()[1:]))
win.connect("key-press-event", lambda w, e: out(ev="key", name=Gdk.keyval_name(e.keyval), st=int(e.state) & 0x4d) and False)
win.connect("key-release-event", lambda w, e: out(ev="keyup", name=Gdk.keyval_name(e.keyval)) and False)
entry.connect("changed", lambda x: out(ev="text", t=x.get_text()))
win.connect("destroy", Gtk.main_quit)
if sys.argv[3] != "-": win.fullscreen_on_monitor(Gdk.Screen.get_default(), int(sys.argv[3]))
win.show_all(); entry.grab_focus()
GLib.timeout_add(500, lambda: out(ev="ready")); Gtk.main()
'''


class App:
    def __init__(self, title="dc-gnome", app="org.test.Target", monitor="0", gtk="3.0"):
        self.p = subprocess.Popen([SYS_PY, "-c", APP, title, app, str(monitor), gtk], stdout=subprocess.PIPE, text=True)
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=lambda: [self.q.put(json.loads(ln)) for ln in self.p.stdout], daemon=True).start()
        self.wait("ready", 15)
        time.sleep(0.3)

    def wait(self, ev, timeout=3.0):
        """The next event of this kind; earlier ones are dropped."""
        end = time.monotonic() + timeout
        while True:
            try:
                e = self.q.get(timeout=max(0.01, end - time.monotonic()))
            except queue.Empty:
                raise AssertionError(f"no {ev!r} event within {timeout} s")
            if e["ev"] == ev:
                return e

    def all(self, wait=0.3):
        time.sleep(wait)
        out = []
        while not self.q.empty():
            out.append(self.q.get())
        return out

    def close(self):
        self.p.kill()
        self.p.wait()


def overview(state):
    subprocess.run(["gdbus", "call", "--session", "--dest", "org.gnome.Shell", "--object-path", "/org/gnome/Shell", "--method",
                    "org.freedesktop.DBus.Properties.Set", "org.gnome.Shell", "OverviewActive", f"<{state}>"],
                   check=True, stdout=subprocess.DEVNULL, timeout=10)


@pytest.fixture(scope="module")
def human_session():
    s = GnomeSession(SYS_PY)
    yield s
    s.close()


@pytest.fixture
def human(human_session):
    here = [["move", 5, 400], ["sym", 0xffe1, True], ["sym", 0xffe1, False]]
    try:
        human_session.ask("input", events=here)
    except BackendError:  # an earlier test ended every session from the panel
        human_session.ask("input", events=here)
    time.sleep(0.2)
    return human_session


@pytest.fixture
def be(human):
    b = detect()
    for _ in range(20):  # it would get the clicks
        if not b._session.ask("overview")["open"]:
            break
        overview("false")
        time.sleep(0.3)
    server.set_backend(b)
    server._state.update(paused=False, t_act=None, t_call=None, last_pos=None)
    yield b
    b.release_all()
    b._cleanup_helpers()
    server.set_backend(None)


@pytest.fixture
def app(be):
    a = App()
    yield a
    a.close()


@pytest.fixture(autouse=True)
def us_layout():
    layouts("[('xkb', 'us'), ('xkb', 'ru')]")
    yield


def layouts(value):
    subprocess.run(["gsettings", "set", "org.gnome.desktop.input-sources", "sources", value], check=True)
    time.sleep(0.2)


def near(e, x, y, d=1):
    assert abs(e["x"] - x) <= d and abs(e["y"] - y) <= d, (e, x, y)


# ---------------- pictures ----------------

def test_screenshot_shows_what_is_on_the_screen_now(be, app):
    m = be.monitors()[1]
    first = be.grab(m["left"], m["top"], m["width"], m["height"])
    assert first.size == (m["width"], m["height"]) and len(set(first.resize((64, 64)).get_flattened_data())) > 1
    entry = (m["left"], m["top"], 400, 30)
    for _ in range(15):  # not once: with too few buffers every second picture was the one before
        before = be.grab(*entry).tobytes()
        be.keys(["x"])
        app.wait("text")
        time.sleep(0.15)
        assert be.grab(*entry).tobytes() != before
    crop = be.grab(m["left"] + 101, m["top"] + 53, 201, 99)
    assert crop.size == (201, 99)
    assert crop.tobytes() == be.grab(m["left"], m["top"], m["width"], m["height"]).crop((101, 53, 302, 152)).tobytes()


def test_a_region_outside_every_monitor_is_refused(be):
    with pytest.raises(BackendError, match="outside every monitor"):
        be.grab(90000, 0, 10, 10)


# ---------------- mouse ----------------

def test_clicks_land_where_they_were_sent(be, app):
    for x, y in ((300, 300), (1, 200), (1364, 767)):
        app.all(0)
        be.click(x, y)
        near(app.wait("press"), x, y)
        near(app.wait("release"), x, y)
    be.click(400, 300, "right", 1, ["ctrl"])
    e = app.wait("press")
    assert e["b"] == 3 and e["st"] & 4
    be.click(400, 350, clicks=2)
    assert any(e["ev"] == "press" and e["n"] == 5 for e in app.all())  # GDK_2BUTTON_PRESS


def test_drag_and_scroll(be, app):
    be.move(300, 300)
    be.button("left", True)
    be.move(420, 380)
    near(next(e for e in app.all() if e["ev"] == "motion" and e["held"]), 420, 380)
    be.button("left", False)
    for direction, d in (("up", [0, -1]), ("down", [0, 1]), ("left", [-1, 0]), ("right", [1, 0])):
        app.all(0.1)
        be.scroll(300, 300, direction, 3)
        got = [e["d"] for e in app.all() if e["ev"] == "scroll"]
        assert [sum(c) for c in zip(*got)] == [3 * v for v in d], (direction, got)


def test_a_position_on_no_monitor_presses_nothing(be, app):
    app.all(0)
    with pytest.raises(BackendError, match="on no monitor"):
        be.click(90000, 10)
    assert not [e for e in app.all() if e["ev"] == "press"]


def test_buttons_and_keys_are_let_go_when_the_helper_dies(be, app):
    be.move(300, 300)
    be.button("left", True)
    app.wait("press")
    be._session.proc.kill()
    app.wait("release")
    be.click(310, 300)
    app.wait("press")


# ---------------- keyboard ----------------

def test_shortcuts_and_keys(be, app):
    app.all(0)
    be.keys(["ctrl+shift+t", "plus", "F5", "alt+Left"])
    got = [(e["name"], e["st"]) for e in app.all() if e["ev"] == "key" and not e["name"].endswith(("_L", "_R"))]
    assert got == [("T", 5), ("plus", 1), ("F5", 0), ("Left", 8)]
    with pytest.raises(BackendError, match="unknown key"):
        be.keys(["a", "ctrl+nosuchkey"])
    assert not [e for e in app.all() if e["ev"] == "key"]


def test_hold_keeps_the_key_down(be, app):
    app.all(0)
    be.hold("w", 300, lambda: time.sleep(0.3))
    names = [e["ev"] for e in app.all() if e.get("name") == "w"]
    assert names[0] == "key" and names[-1] == "keyup" and names.count("keyup") == 1


def test_under_a_russian_layout(be, app):
    """ctrl+v works by position, a plain letter the layout does not have is refused, not typed as another one."""
    layouts("[('xkb', 'ru'), ('xkb', 'us')]")
    be.keys(["super+space"])  # to the other one, whichever is on, until it is the Russian one
    for _ in range(3):
        app.all(0.3)
        be._send(["key", 30, True], ["key", 30, False])
        if app.wait("key")["name"] == "Cyrillic_ef":
            break
        be.keys(["super+space"])
    be.keys(["ctrl+a", "Delete"])
    app.all()
    with pytest.raises(BackendError, match="layout in use has no such key"):
        be.keys(["a"])
    assert not [e for e in app.all() if e["ev"] == "text"]
    be.type_text("Привет, world")
    assert app.wait("text")["t"] == "Привет, world"


def test_on_another_latin_layout_the_letter_counts_not_the_place(be, app):
    layouts("[('xkb', 'fr')]")
    app.all(0.3)
    be.keys(["ctrl+a", "a"])
    assert [e["name"] for e in app.all() if e["ev"] == "key" and len(e["name"]) == 1] == ["a", "a"]


# ---------------- text and clipboard ----------------

def test_typing_puts_the_clipboard_back(be, app):
    subprocess.run("printf mine | wl-copy > /dev/null 2>&1", shell=True, check=True)
    time.sleep(0.2)
    be.type_text("Привет €🙂")
    assert app.wait("text")["t"] == "Привет €🙂"
    assert be.clip_read() == "mine"
    assert subprocess.run(["wl-paste", "-n"], capture_output=True, timeout=5).stdout == b"mine"
    be._cleanup_helpers()  # the server ends: GNOME itself keeps the text
    time.sleep(0.2)
    assert subprocess.run(["wl-paste", "-n"], capture_output=True, timeout=5).stdout == b"mine"


def test_text_nobody_took_is_an_error(be, app):
    be.keys(["Tab"])  # to the button
    app.all()
    with pytest.raises(BackendError, match="NOT typed"):
        be.type_text("lost")
    assert not [e for e in app.all() if e["ev"] == "text"]


def test_clipboard_tool(be, app):
    be.clip_write("два слова")
    assert subprocess.run(["wl-paste", "-n"], capture_output=True, timeout=5).stdout.decode() == "два слова"
    be.clip_write("")
    assert be.clip_read() is None
    subprocess.run("printf secret | wl-copy --type x-kde-passwordManagerHint > /dev/null 2>&1", shell=True, check=True)
    time.sleep(0.2)
    with pytest.raises(BackendError, match="secret"):
        be.clip_read()


@with_ext
def test_html_is_offered_with_its_plain_text(be, app):
    be.clip_write("mine")
    assert be.paste_html("<b>жирный</b>", "жирный") == ""
    assert app.wait("text")["t"] == "жирный"  # an entry takes the plain form
    assert be.clip_read() == "mine"


# ---------------- the human ----------------

def test_our_own_input_is_not_the_human_and_the_humans_is(be, app, human):
    server.click(300, 300)
    server.key("a")
    server.type_text("text")
    time.sleep(0.7)
    server.click(320, 300)  # nobody took over
    time.sleep(0.7)
    human.ask("input", events=[["sym", 0xffe1, True], ["sym", 0xffe1, False]])  # the keyboard alone
    with pytest.raises(Exception, match="human touched"):
        server.click(300, 300)
    server._state.update(paused=False, t_act=None)
    server.click(300, 300)
    time.sleep(0.7)
    human.ask("input", events=[["move", 700, 500]])
    with pytest.raises(Exception, match="human touched"):
        server.key("a")


def test_stopping_the_session_in_the_panel_stops_us_once(be):
    """The human presses the orange mark; only the call after the refusal starts a new session."""
    other = GnomeSession(SYS_PY)
    m = be.monitors()[1]
    try:
        bar = be.grab(m["left"], m["top"], m["width"], 32)
        orange = [(x, y) for x in range(bar.width) for y in range(bar.height)
                  if (c := bar.getpixel((x, y)))[0] > 220 and 80 < c[1] < 150 and c[2] < 60]
        assert orange, "no screen-sharing mark in the panel"
        x, y = orange[len(orange) // 2]
        other.ask("input", events=[["move", m["left"] + x, m["top"] + y], ["button", 0x110, True]])  # it ends this session too
        time.sleep(0.5)
        with pytest.raises(BackendError, match="Nothing was done"):
            be.click(300, 300)
        be.click(300, 300)
    finally:
        other.close()


# ---------------- windows ----------------

@without_ext
def test_without_the_extension_unknown_stays_unknown(be, app, monkeypatch):
    assert not be.active_is_known and not be.cursor_is_real
    rows = {r[0]: r for r in be.doctor()}
    assert rows["windows"][1] is False and "desktop-control gnome-extension" in rows["windows"][2]
    assert rows["mouse"][1] is None and rows["screenshot"][1] is True and rows["human detector"][1] is True
    with pytest.raises(BackendError, match="without an extension"):
        be.window_do({"id": "atspi:1:0", "hidden": False}, "close")
    rules = app_rules.AppRules({"DESKTOP_DENY_APPS": "org.test.Other"})
    rules.attach(be)
    app.all(0)
    for act in (lambda: be.grab(0, 0, 100, 100), lambda: be.click(300, 300), lambda: be.keys(["a"]), lambda: be.type_text("a")):
        with pytest.raises(BackendError, match="DESKTOP_DENY_APPS is set"):
            act()
    assert not [e for e in app.all() if e["ev"] in ("press", "key", "text")]


@with_ext
def test_windows_list_focus_move_close(be, app):
    second = App("вторая", "org.test.Second", "-")
    try:
        rows = {w["title"]: w for w in be.windows()}
        w = rows["вторая"]
        assert w["app"] == "org.test.Second" and w["pid"] == second.p.pid and w["active"] and not rows["dc-gnome"]["active"]
        assert be.covering(rows["dc-gnome"]) == ["вторая"] and be.covering(w) == []
        be.window_do(w, "move", (150, 120))
        be.window_do(w, "resize", (600, 400))
        time.sleep(0.3)
        w = next(x for x in be.windows() if x["id"] == w["id"])
        assert (w["x"], w["y"], w["w"], w["h"]) == (150, 120, 600, 400)
        be.window_do(w, "maximize")
        time.sleep(0.3)
        assert be.window_maximized(w) is True
        be.window_do(w, "restore")
        be.window_do(w, "minimize")
        time.sleep(0.3)
        assert next(x for x in be.windows() if x["id"] == w["id"])["hidden"]
        be.focus(w)
        time.sleep(0.3)
        assert next(x for x in be.windows() if x["active"])["id"] == w["id"]
        be.window_do(w, "close")
        second.p.wait(5)
        with pytest.raises(BackendError, match="gone"):
            be.focus(w)
    finally:
        second.close()


@with_ext
def test_the_pointer_is_read_back(be, app, human):
    be.move(333, 222)
    assert be.cursor() == (333, 222)
    human.ask("input", events=[["move", 700, 500]])
    assert be.cursor() == (700, 500)


@with_ext
def test_a_closed_app_is_black_and_out_of_reach(be, app, human):
    other = App("секрет", "org.test.Closed", "-")
    try:
        w = next(x for x in be.windows() if x["title"] == "секрет")
        m = be.monitors()[1]
        app_rules.AppRules({"DESKTOP_DENY_APPS": "org.test.closed"}).attach(be)
        img = be.grab(m["left"], m["top"], m["width"], m["height"])
        x, y = w["x"] - m["left"], w["y"] - m["top"]
        assert set(img.crop((x, y, x + w["w"], y + w["h"])).get_flattened_data()) == {(0, 0, 0)}
        assert (0, 0, 0) != img.getpixel((5, m["height"] - 5))
        with pytest.raises(BackendError, match="DESKTOP_DENY_APPS"):
            be.click(w["x"] + 20, w["y"] + 60)
        with pytest.raises(BackendError, match="DESKTOP_DENY_APPS"):
            be.keys(["a"])
        be.click(5, 700)  # beside it
        app.wait("press")
        overview("true")
        time.sleep(0.3)
        try:  # the closed window is a preview somewhere now
            assert set(be.grab(m["left"], m["top"], m["width"], m["height"]).get_flattened_data()) == {(0, 0, 0)}
        finally:
            overview("false")
            time.sleep(0.3)
        human.ask("input", events=[["sym", 0xffe9, True], ["sym", 0xff09, True], ["sym", 0xff09, False], ["sleep", 0.4]])
        try:  # alt+Tab shows previews too
            assert set(be.grab(m["left"], m["top"], m["width"], m["height"]).get_flattened_data()) == {(0, 0, 0)}
        finally:
            human.ask("input", events=[["sym", 0xff1b, True], ["sym", 0xff1b, False], ["sym", 0xffe9, False]])
    finally:
        other.close()


@with_ext
@pytest.mark.parametrize("gtk", ["3.0", "4.0"])
def test_an_element_is_where_the_tree_says(be, gtk):
    a = App("elements", "org.test.Elements", "-", gtk)
    try:
        w = next(x for x in be.windows() if x["title"] == "elements")
        be.window_do(w, "move", (210, 140))
        time.sleep(0.3)
        w = next(x for x in be.windows() if x["title"] == "elements")
        b = next(i for i in be.a11y_tree(w, "Press me")["items"] if i["name"] == "Press me")
        be.click(b["x"] + b["w"] // 2, b["y"] + b["h"] // 2)
        a.wait("clicked")
    finally:
        a.close()


# ---------------- monitors ----------------

@pytest.mark.skipif(" " not in os.environ.get("MONITORS", ""), reason="needs two monitors (MONITORS)")
def test_the_second_monitor(be):
    _, _, m = be.monitors()
    a = App(monitor=1)
    try:
        be.click(m["left"] + 200, m["top"] + 300)
        near(a.wait("press"), 200, 300)
        whole, *_ = be.monitors()
        img = be.grab(whole["left"], whole["top"], whole["width"], whole["height"])
        assert img.getpixel((m["left"] + 200, m["top"] + 300)) != img.getpixel((10, 400))
    finally:
        a.close()


def set_scale(scale, layout_mode):
    """Both monitors side by side, the first one scaled."""
    script = r'''
import sys
from gi.repository import Gio, GLib
bus = Gio.bus_get_sync(Gio.BusType.SESSION)
N = "org.gnome.Mutter.DisplayConfig"
def call(m, a=None): return bus.call_sync(N, "/org/gnome/Mutter/DisplayConfig", N, m, a, None, 0, 5000, None)
serial, monitors, _, _ = call("GetCurrentState").unpack()
want, mode, x, out = float(sys.argv[1]), int(sys.argv[2]), 0, []
for i, (spec, modes, _) in enumerate(monitors):
    m = next(m for m in modes if m[6].get("is-current"))
    s = min(m[5], key=lambda v: abs(v - (want if i == 0 else 1)))
    out.append((x, 0, s, 0, i == 0, [(spec[0], m[0], {})]))
    x += round(m[1] / (s if mode == 1 else 1))
call("ApplyMonitorsConfig", GLib.Variant("(uua(iiduba(ssa{sv}))a{sv})", (serial, 1, out, {"layout-mode": GLib.Variant("u", mode)})))
'''
    subprocess.run([SYS_PY, "-c", script, str(scale), str(layout_mode)], check=True, timeout=20)
    time.sleep(1.5)


@fractional
@pytest.mark.parametrize("scale, mode", [(1.25, 1), (1.5, 1), (2, 1), (2, 2)])
def test_scaled_monitors(be, scale, mode):
    """The scale changes while the session runs. mode 2: the desktop is counted in physical pixels."""
    be.move(100, 100)
    set_scale(scale, mode)
    a = App(monitor=0)
    b = App(monitor=1)
    try:
        _, first, second = be.monitors()
        real = be._session.ask("monitors")["monitors"][0]["ui_scale"]
        assert abs(real - scale) < 0.2  # GNOME offers what gives whole pixels: 1.495 or 1.67 for 1.5
        div = real if mode == 1 else 1
        assert (first["width"], first["height"]) == (round(2560 / div), round(1440 / div)) and second["left"] == first["width"]
        zoom = 1 if mode == 1 else 2  # a window counts in its own pixels
        be.click(first["width"] - 40, first["height"] - 30)
        near(a.wait("press"), (first["width"] - 40) / zoom, (first["height"] - 30) / zoom)
        be.click(second["left"] + 50, 200)
        near(b.wait("press"), 50, 200)
        img = be.grab(first["left"], first["top"], first["width"], first["height"])
        assert img.size == (first["width"], first["height"])
        if EXT:
            w = next(x for x in be.windows() if x["pid"] == a.p.pid)
            assert (w["w"], w["h"]) == (first["width"], first["height"])
            i = next(i for i in be.a11y_tree(w, "Press me")["items"] if i["name"] == "Press me")
            be.click(i["x"] + i["w"] - 9, i["y"] + i["h"] // 2)
            a.wait("clicked")
    finally:
        a.close()
        b.close()
