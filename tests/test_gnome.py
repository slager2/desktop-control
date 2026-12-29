"""The GNOME backend on mocks: no GNOME, no D-Bus. What only a real shell can answer is in test_gnome_live.py."""
from __future__ import annotations

import importlib
import json
import subprocess
import sys
import time
import types

import pytest
from test_wayland import no_real_processes  # noqa: F401  (autouse fixture)

from desktop_control import app_rules, backends, gnome
from desktop_control.backends import gnome as G
from desktop_control.backends import wayland as wl
from desktop_control.backends.base import ANYWHERE, SECRET_CLEARED, SECRET_HINT, BackendError

MON = {"connector": "eDP-1", "left": 0, "top": 0, "width": 100, "height": 80, "scale": 1, "ui_scale": 1.0, "pw": 100, "ph": 80,
       "primary": True}


def window(wid, title, app, pid, frame, **kw):
    return {"id": wid, "title": title, "app": app, "pid": pid, "frame": frame, "buffer": frame, "kind": 0, "active": False,
            "minimized": False, "maximized": False, "here": True, "scale": 1, "desk": 0, **kw}


class Session:
    """The helper's answers; every request is remembered in asked, the input alone in sent."""

    def __init__(self):
        self.asked, self.sent = [], []
        self.gst, self.layouts, self.missing = "", [["xkb", "us"], ["xkb", "ru"]], set()
        self.state = None  # of the extension
        self.clip, self.turn, self.reads = {}, 1, True
        self.mons, self.overview, self.dead = [MON], False, False

    def ask(self, op, payload=b"", timeout=20, **a):
        self.asked.append((op, a))
        if self.dead:
            raise BackendError("the GNOME helper stopped")
        if op == "ping":
            return {"gst": self.gst}
        if op == "input":
            for e in a["events"]:
                if e[0] == "sym" and e[2] and e[1] in self.missing:
                    raise BackendError("GNOME did not take the key press: it was not carried out")
                self.sent.append(tuple(e))
            return {}
        if op == "shell":
            if self.state is None:
                raise BackendError("no such object")
            if a["method"] == "State":
                return {"value": json.dumps(self.state)}
            return {"value": self.state.get("answer", "")}
        if op == "clip_types":
            return {"types": list(self.clip), "turn": self.turn}
        if op == "clip_read":
            return {"payload": self.clip[a["mime"]]}
        if op == "clip_set":
            self.clip, at = {}, 0
            for t, n in a["offers"]:
                self.clip[t], at = payload[at:at + n], at + n
            self.turn += 1
            return {"turn": self.turn}
        return {"monitors": {"monitors": self.mons}, "layouts": {"sources": self.layouts}, "overview": {"open": self.overview},
                "clip_wait": {"read": self.reads}, "idle": {"idle": 1234},
                "grab": {"parts": [], "payload": b""}}[op]

    def release(self):
        self.asked.append(("release", {}))

    def close(self):
        pass


@pytest.fixture
def be(monkeypatch):
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "ubuntu:GNOME")
    monkeypatch.setattr(time, "sleep", lambda s: None)
    b = G.GnomeBackend()
    b._session = Session()
    b.wait_after_paste = lambda cap: None
    for row in ("_doctor_atspi", "_doctor_launch"):
        monkeypatch.setattr(b, row, lambda: ("other", True, ""))
    return b


@pytest.fixture
def ext(be):
    be._session.state = {"windows": [window("1", "Notes", "org.gnome.TextEditor", 10, [0, 0, 100, 80]),
                                     window("2", "Vault", "org.keepassxc.KeePassXC", 11, [10, 10, 40, 40], active=True)],
                         "pointer": [50, 60], "layout": ["xkb", "us"], "previews": False}
    return be


# ---------------- choosing it ----------------

@pytest.mark.parametrize("desktop, name", [("ubuntu:GNOME", "GnomeBackend"), ("KDE", "WaylandBackend"), ("COSMIC", "WaylandBackend"),
                                           ("sway", "WaylandBackend")])
def test_only_gnome_gets_the_gnome_backend(monkeypatch, desktop, name):
    monkeypatch.setenv("DESKTOP_BACKEND", "wayland")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", desktop)
    assert type(backends.detect()).__name__ == name


def test_without_mutters_interfaces_the_old_ways_are_used(be, monkeypatch):
    be._session.dead = True
    monkeypatch.setattr(be, "_has", lambda tool: tool == "dotool")
    be._mon_cache = (float("inf"), [{"left": 0, "top": 0, "width": 100, "height": 100}] * 2)
    lines = []
    monkeypatch.setattr(be, "_dotool", lambda *a: lines.extend(a))
    be.move(50, 50)
    assert lines == ["mouseto 0.500000 0.500000"]
    assert be.idle_ms() is None and not be.cheap_frames
    assert [op for op, _ in be._session.asked] == ["ping"]  # not started again for every call
    row = be.doctor()[0]
    assert row[0] == "GNOME remote control" and row[1] is False and "apt install python3-gi" in row[2]


# ---------------- pictures ----------------

def test_a_picture_is_put_together_from_the_monitors(be, monkeypatch):
    """Two monitors, the second one at 200 %; between and below them nothing is shown."""
    red, blue = b"\0\0\xff\0", b"\xff\0\0\0"
    parts = [{"box": [90, 0, 100, 10], "src": [0, 0, 10, 10], "size": [10, 10], "stride": 40, "len": 400},
             {"box": [100, 0, 110, 5], "src": [0, 0, 20, 10], "size": [20, 10], "stride": 80, "len": 800}]
    ask = be._session.ask
    monkeypatch.setattr(be._session, "ask", lambda op, *a, **k: {"parts": parts, "payload": red * 100 + blue * 200}
                        if op == "grab" else ask(op, *a, **k))
    img = be.grab(90, 0, 20, 10)
    assert img.size == (20, 10)
    assert [img.getpixel(p) for p in ((0, 9), (10, 0), (19, 4), (10, 5))] == [(255, 0, 0), (0, 0, 255), (0, 0, 255), (0, 0, 0)]


def test_a_picture_of_nowhere_is_refused(be):
    with pytest.raises(BackendError, match="outside every monitor"):
        be.grab(5000, 0, 10, 10)


def test_without_gstreamer_the_portal_way_is_left(be, monkeypatch):
    be._session.gst = "pictures need the GStreamer plugins"
    monkeypatch.setattr(wl.WaylandBackend, "grab", lambda self, *a: "old way")
    assert be.grab(0, 0, 1, 1) == "old way"
    rows = {r[0]: r for r in be.doctor()}
    assert rows["screenshot"][1] is False and "gstreamer1.0-pipewire" in rows["screenshot"][2]


# ---------------- mouse and keys ----------------

def test_click_with_modifiers(be):
    be.click(5, 6, "right", 2, ["ctrl", "shift"])
    b = ("button", 0x111, True), ("sleep", 0.01), ("button", 0x111, False)
    assert be._session.sent == [("move", 5, 6), ("sym", 0xffe3, True), ("sym", 0xffe1, True), *b, *b,
                                ("sym", 0xffe1, False), ("sym", 0xffe3, False)]


def test_a_pointer_that_is_elsewhere_stops_the_click(ext):
    with pytest.raises(BackendError, match="did not reach"):
        ext.click(5, 6)
    assert ext._session.sent == [("move", 5, 6)] and ("release", {}) in ext._session.asked


def test_a_stop_between_two_clicks_lets_go_of_the_modifiers(be):
    def stop():
        raise BackendError("stopped")
    be.check_stop = stop
    with pytest.raises(BackendError, match="stopped"):
        be.click(5, 6, modifiers=["alt"])
    assert be._session.asked[-1][0] == "release"


CTRL, SHIFT = 0xffe3, 0xffe1


@pytest.mark.parametrize("sources, combo, down", [
    ([["xkb", "us"]], "ctrl+c", [("sym", CTRL), ("key", 46)]),
    ([["xkb", "ru"], ["xkb", "us"]], "ctrl+c", [("sym", CTRL), ("key", 46)]),  # by position: works under both
    ([["ibus", "libpinyin"]], "ctrl+c", [("sym", CTRL), ("key", 46)]),
    ([["xkb", "us"]], "ctrl+plus", [("sym", CTRL), ("sym", SHIFT), ("key", 13)]),
    ([["xkb", "fr"]], "ctrl+a", [("sym", CTRL), ("sym", 0x61)]),  # by letter: elsewhere on a French keyboard
    ([["xkb", "de+nodeadkeys"], ["xkb", "us"]], "ctrl+z", [("sym", CTRL), ("sym", 0x7a)]),
    ([["xkb", "us"]], "a", [("sym", 0x61)]),  # a plain letter must come out as that letter
    ([["xkb", "us"]], "shift+Tab", [("sym", SHIFT), ("sym", 0xff09)]),
    ([["xkb", "us"]], "F13", [("key", 183)]),
])
def test_which_key_a_combo_presses(be, sources, combo, down):
    be._session.layouts = sources
    be.keys([combo])
    assert [e[:2] for e in be._session.sent if e[2]] == down
    assert sorted(e[:2] for e in be._session.sent if not e[2]) == sorted(down)


def test_a_letter_the_layout_lacks_is_refused_and_modifiers_are_let_go(be):
    be._session.missing = {0x61}
    with pytest.raises(BackendError, match="layout in use has no such key"):
        be.keys(["a"])
    assert be._session.asked[-1][0] == "release"


def test_an_unknown_name_refuses_the_whole_sequence(be):
    with pytest.raises(BackendError, match="unknown key"):
        be.keys(["a", "ctrl+nosuch"])
    assert be._session.sent == []


# ---------------- text and clipboard ----------------

def paste(be, text="Привет"):
    be._paste_plan([("text", text)], "ctrl+v")


def test_the_clipboard_comes_back_whole(be):
    mine = {"text/html": b"<b>x</b>", "text/plain": b"x"}
    be._session.clip = dict(mine)
    paste(be)
    assert be._session.clip == mine and ("key", 47, True) in be._session.sent
    offered = [a["offers"] for op, a in be._session.asked if op == "clip_set"][0]
    assert SECRET_HINT in [t for t, _ in offered]


def test_text_nobody_asked_for_is_an_error_and_the_clipboard_comes_back(be):
    be._session.clip, be._session.reads = {"text/plain": b"x"}, False
    with pytest.raises(BackendError, match="NOT typed"):
        paste(be)
    assert be._session.clip == {"text/plain": b"x"}


def test_a_secret_is_not_read_and_not_kept(be):
    be._session.clip = {SECRET_HINT: b"secret", "text/plain": b"hunter2"}
    paste(be)
    assert not [a for op, a in be._session.asked if op == "clip_read"]
    assert be._session.clip == {} and be.take_clip_note() == SECRET_CLEARED


def test_what_the_human_copied_meanwhile_stays(be):
    def human(cap):
        be._session.clip, be._session.turn = {"text/plain": b"new"}, 99
    be.wait_after_paste = human
    paste(be)
    assert be._session.clip == {"text/plain": b"new"}


def test_clip_write_that_did_not_stick_is_an_error(be, monkeypatch):
    be.clip_write("x")
    assert be.clip_read() == "x"
    monkeypatch.setattr(be, "clip_read", lambda: "other")
    with pytest.raises(BackendError, match="NOT confirmed"):
        be.clip_write("y")


# ---------------- windows and the app rules ----------------

ATSPI = [{"id": "atspi:10:0", "title": "Notes", "app": "TextEditor", "pid": 10, "x": 0, "y": 0, "w": 50, "h": 50, "active": True,
          "hidden": False, "desk": 0}]


def test_without_an_extension_the_rules_refuse(be, monkeypatch):
    monkeypatch.setattr(be, "_atspi_windows", lambda: [dict(w) for w in ATSPI])
    assert not be.active_is_known and not be.lists_all_windows and be.windows()[0]["unplaced"]
    app_rules.AppRules({"DESKTOP_DENY_APPS": "keepassxc"}).attach(be)  # which is not even in the list
    for act in (lambda: be.grab(0, 0, 10, 10), lambda: be.click(5, 5), lambda: be.keys(["a"]), lambda: be.type_text("a")):
        with pytest.raises(BackendError, match="does not tell which windows are open"):
            act()
    assert be._session.sent == []


def test_with_the_extension_the_rules_know_the_order(ext):
    app_rules.AppRules({"DESKTOP_DENY_APPS": "keepassxc"}).attach(ext)
    with pytest.raises(BackendError, match="DESKTOP_DENY_APPS"):
        ext.click(20, 20)
    with pytest.raises(BackendError, match="DESKTOP_DENY_APPS"):
        ext.keys(["a"])
    ext._session.state["pointer"] = [80, 70]
    ext.click(80, 70)
    assert ("button", 0x110, True) in ext._session.sent


def test_previews_and_menus_count_for_their_app(ext):
    rows = ext.windows()
    ext._session.state["windows"].append(window("3", "", "", 11, [60, 60, 20, 10], kind=1))
    assert ext.on_screen(rows) == ([("1", (0, 0, 100, 80)), ("2", (10, 10, 50, 50)), ("2", (60, 60, 80, 70))], True)
    ext._session.state["previews"] = True
    assert ext.on_screen(rows) == ([("1", ANYWHERE), ("2", ANYWHERE)], False)
    ext._session.dead = True
    assert ext.on_screen(rows) == ([("1", ANYWHERE), ("2", ANYWHERE)], False)


def test_an_extension_that_falls_silent_is_not_replaced_by_a_guess(ext, monkeypatch):
    assert ext.active_is_known and ext.windows()
    ext._session.state = None
    monkeypatch.setattr(ext, "_atspi_windows", lambda: ATSPI)
    with pytest.raises(BackendError):
        ext.windows()


def test_window_actions(ext):
    w = ext.windows()[1]
    ext.window_do(w, "move", (3, 4))
    ext.focus(w)
    assert [a["args"] for op, a in ext._session.asked if op == "shell" and a["method"] == "Do"] == [
        [2, "move", 3, 4], [2, "activate", 0, 0]]
    ext._session.state["answer"] = "the window is gone"
    with pytest.raises(BackendError, match="the window is gone: nothing was done"):
        ext.focus(w)
    assert ext.covering(ext.windows()[0]) == ["Vault"] and ext.window_maximized(w) is False


def test_window_actions_need_an_extension(be):
    with pytest.raises(BackendError, match="desktop-control gnome-extension"):
        be.window_do(ATSPI[0], "close")


def test_window_calls_still_works(be, monkeypatch):
    calls = []

    def ask(method, *args):
        calls.append((method, *args))
        return json.dumps([{"id": 7, "title": "T", "wm_class": "app", "pid": 3, "focus": True, "x": 1, "y": 2, "width": 3,
                            "height": 4, "window_type": 0}]) if method == "List" else ""
    monkeypatch.setattr(be, "_gnome_ext", ask)
    assert be.active_is_known and be.lists_all_windows and not be.cursor_is_real
    w = be.windows()[0]
    assert (w["id"], w["app"], w["active"]) == ("7", "app", True) and "unplaced" not in w
    be.window_do(w, "resize", (300, 200))
    be.focus(w)
    # not its Resize, which also moves the window by the width of its shadow
    assert calls[-2:] == [("MoveResize", "--", "7", "1", "2", "300", "200"), ("Activate", "7")]


def test_elements_of_a_window_at_200_percent(be, monkeypatch):
    seen = {}

    def helper(argv, stdin, env, timeout):
        seen.update(stdin, coords=env["ATSPI_COORDS"])
        return {"coords": "window", "items": [{"x": 5, "y": 6, "w": 10, "h": 20}]}
    monkeypatch.setattr(wl, "atspi_call", helper)
    w = {"id": "1", "title": "", "app": "a", "pid": 1, "x": 100, "y": 50, "w": 9, "h": 9, "cx": 90, "cy": 40, "zoom": 2}
    assert be.deny_scan(w, ["x"], (110, 60))["items"] == [{"x": 100, "y": 52, "w": 20, "h": 40}]
    assert seen["points"] == [[10, 10]] and seen["coords"] == "window"


# ---------------- the helper process ----------------

FAKE_HELPER = r'''
import json, sys, time
for line in iter(sys.stdin.buffer.readline, b""):
    r = json.loads(line)
    data = sys.stdin.buffer.read(r["bytes"])
    if r["op"] == "die":
        sys.exit()
    if r["op"] == "hang":
        time.sleep(60)
    out = {"id": r["id"], "bytes": len(data)} if r["op"] != "no" else {"id": r["id"], "error": "refused"}
    sys.stdout.buffer.write(json.dumps(out).encode() + b"\n" + (data if "error" not in out else b""))
    sys.stdout.buffer.flush()
'''


@pytest.fixture
def session(tmp_path, monkeypatch):
    if sys.platform != "linux":
        pytest.skip("Linux only")
    monkeypatch.undo()
    helper = tmp_path / "helper.py"
    helper.write_text(FAKE_HELPER)
    monkeypatch.setattr(gnome, "HELPER", helper)
    s = gnome.GnomeSession(sys.executable)
    yield s
    s.close()


def test_one_helper_serves_all_requests_and_ends_with_us(session):
    big = bytes(range(256)) * 20000
    assert session.ask("echo", big)["payload"] == big
    p = session.proc
    with pytest.raises(BackendError, match="refused"):
        session.ask("no")
    assert session.ask("echo")["payload"] == b"" and session.proc is p
    session.close()
    assert p.returncode == 0  # it saw the end of its input


def test_a_dead_or_silent_helper_is_an_error_and_is_replaced(session):
    with pytest.raises(BackendError, match="not known"):
        session.ask("die")
    assert session.ask("echo", b"x")["payload"] == b"x"
    with pytest.raises(BackendError, match="did not answer"):
        session.ask("hang", timeout=0.3)
    assert session.ask("echo", b"y")["payload"] == b"y"


@pytest.fixture
def helper(monkeypatch):
    """gnome_helper.py without gi."""
    gi = types.ModuleType("gi")
    gi.require_version = lambda *a: None
    gi.repository = types.ModuleType("gi.repository")
    gi.repository.Gio = gi.repository.GLib = types.SimpleNamespace(Error=OSError)
    monkeypatch.setitem(sys.modules, "gi", gi)
    monkeypatch.setitem(sys.modules, "gi.repository", gi.repository)
    monkeypatch.delitem(sys.modules, "desktop_control.gnome_helper", raising=False)
    yield importlib.import_module("desktop_control.gnome_helper")
    sys.modules.pop("desktop_control.gnome_helper", None)


def monitor(name, w, h):
    return ((name, "v", "p", "s"), [("old", 640, 480, 60.0, 1.0, [1.0], {}), ("m", w, h, 60.0, 1.0, [1.0], {"is-current": True})], {})


def test_monitor_geometry(helper):
    state = (1, [monitor("DP-1", 2560, 1440), monitor("DP-2", 1920, 1080)],
             [(2048, 0, 1.0, 1, False, [("DP-2", "v", "p", "s")], {}), (0, 0, 1.25, 0, True, [("DP-1", "v", "p", "s")], {})],
             {"layout-mode": 1})
    a, b = helper.geometry(state)
    assert (a["connector"], a["width"], a["height"], a["pw"], a["scale"]) == ("DP-1", 2048, 1152, 2560, 1.25)
    assert (b["left"], b["width"], b["height"]) == (2048, 1080, 1920)  # turned by 90 degrees
    a, _ = helper.geometry((*state[:3], {"layout-mode": 2}))
    assert (a["width"], a["scale"], a["ui_scale"]) == (2560, 1, 1.25)
    with pytest.raises(helper.Refused, match="which mode"):
        helper.geometry((1, [], state[2], {}))


# ---------------- installing the extension ----------------

@pytest.mark.parametrize("before, after", [
    ("@as []", f"['{gnome.UUID}']"),
    ("['a@b']", f"['a@b', '{gnome.UUID}']"),
    (f"['{gnome.UUID}']", None),
])
def test_install_extension(monkeypatch, tmp_path, capsys, before, after):
    sets = []

    def run(cmd, **kw):
        if cmd[1] == "set":
            sets.append(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, before + "\n", "")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(gnome.shutil, "which", lambda t: t)
    assert gnome.install_extension() == 0
    assert sets == ([after] if after else [])
    there = tmp_path / "gnome-shell/extensions" / gnome.UUID
    assert json.loads((there / "metadata.json").read_text())["uuid"] == gnome.UUID and (there / "extension.js").exists()
    assert "Log out" in capsys.readouterr().out
