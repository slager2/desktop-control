"""scripts/kde_acceptance.py: parsing, verdicts, and the whole run against a simulated desktop
(no display), including deliberate faults. The live tests run the script on X11 for real."""
from __future__ import annotations

import importlib.util
import itertools
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from desktop_control.backends.base import BackendError

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "kde_acceptance.py"
spec = importlib.util.spec_from_file_location("kde_acceptance", SCRIPT)
ka = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ka)


def ev(kind, t=1.0, x=10, y=10, **kw):
    base = {"type": kind, "t": t, "x": x, "y": y, "mods": [], "held": [], "target": ""}
    if kind in ("press", "release", "double", "triple"):
        base["button"] = "left"
    return {**base, **kw}


# ---------------- parsing ----------------

def test_parse_pointer_keeps_fractions_and_negatives():
    assert ka.parse_pointer("X=99.84\nY=-3\nSCREEN=0\nWINDOW={ab}\n") == (99.84, -3.0)
    with pytest.raises(ValueError):
        ka.parse_pointer("X=5\n")


def test_parse_geometry_of_both_tools():
    assert ka.parse_geometry("Window {a-b}\n  Position: 10.5,-20\n  Geometry: 760x520\n") == (10.5, -20, 760, 520)
    assert ka.parse_geometry("Window 62\n  Position: 225,271 (screen: 0)\n  Geometry: 760x520") == (225, 271, 760, 520)
    with pytest.raises(ValueError):
        ka.parse_geometry("")


def test_parse_scales_skips_disabled_outputs():
    def out(x, scale, enabled=True):
        return {"enabled": enabled, "connected": True, "currentModeId": "1", "pos": {"x": x, "y": 0}, "scale": scale,
                "modes": [{"id": "1", "size": {"width": 1920, "height": 1200}}]}
    got = ka.parse_scales({"outputs": [out(0, 1.25), out(5000, 2, False), out(1536, 1)]})
    assert [(m["left"], m["width"], m["scale"]) for m in got] == [(0, 1536, 1.25), (1536, 1920, 1.0)]


def test_scrub_removes_personal_names_everywhere():
    secrets = {"/home/ann": "~", "ann": "<user>", "box": "<host>"}
    got = ka.scrub({"a": ["/home/ann/x", "ann@box"], "b": ("cannot", 5)}, secrets)
    assert got == {"a": ["~/x", "<user>@<host>"], "b": ["cannot", 5]}


def test_move_points_have_corners_and_stay_inside():
    mons = [{"left": 0, "top": 0, "width": 100, "height": 50}, {"left": 100, "top": 10, "width": 200, "height": 90}]
    pts = ka.move_points(mons)
    assert len(pts) == 20 and {(0, 0), (99, 0), (99, 49), (0, 49), (100, 10), (299, 99)} <= set(pts)
    assert all(ka.monitor_of(mons, *p) is not None for p in pts)


# ---------------- verdicts ----------------

@pytest.mark.parametrize("got, error, status", [
    ((102, 98), None, "PASS"), ((102.1, 100), None, "FAIL"), ((105, 100), None, "FAIL"),
    ((100, 100), "did not reach", "FAIL"), (None, None, "NOT CHECKED")])
def test_judge_moves(got, error, status):
    assert ka.judge_moves([{"sent": (100, 100), "got": got, "error": error}]).status == status


def test_moves_partly_unread_are_not_a_pass():
    ok = {"sent": (1, 1), "got": (1, 1), "error": None}
    assert ka.judge_moves([ok, {**ok, "got": None}]).status == "NOT CHECKED"


DONE = ev("motion", 9)


@pytest.mark.parametrize("events, clicks, mods, status", [
    ([ev("press"), ev("release"), DONE], 1, [], "PASS"),
    ([], 1, [], "FAIL"),
    ([ev("press"), DONE], 1, [], "FAIL"),  # never released
    ([ev("press"), ev("release")], 1, [], "NOT CHECKED"),  # what is held afterwards is unknown
    ([ev("press", button="right"), ev("release", button="right"), DONE], 1, [], "FAIL"),
    ([ev("press", x=15), ev("release"), DONE], 1, [], "FAIL"),
    ([ev("press"), ev("release")] * 2 + [ev("double"), DONE], 2, [], "PASS"),
    ([ev("press"), ev("release")] * 2 + [DONE], 2, [], "FAIL"),  # two single clicks
    ([ev("press"), ev("release")] * 2 + [ev("double"), DONE], 3, [], "FAIL"),
    ([ev("press"), ev("release")] * 3 + [ev("double"), ev("triple"), DONE], 3, [], "PASS"),
    ([ev("press", mods=["ctrl"]), ev("release"), DONE], 1, ["ctrl"], "PASS"),
    ([ev("press"), ev("release"), DONE], 1, ["ctrl"], "FAIL"),
    ([ev("press", mods=["ctrl"]), ev("release"), ev("motion", 9, mods=["ctrl"])], 1, ["ctrl"], "FAIL")])
def test_judge_click(events, clicks, mods, status):
    assert ka.judge_click(events, "left", clicks, mods, (10, 10)).status == status


def wheel(direction, n, dx=0, dy=0):
    return [ev("scroll", direction=direction, dx=dx, dy=dy)] * n


@pytest.mark.parametrize("events, status", [
    (wheel("up", 5), "PASS"), (wheel("down", 5), "FAIL"), (wheel("up", 4), "FAIL"), ([], "FAIL"),
    (wheel("up", 5) + wheel("left", 1), "FAIL"),
    (wheel(None, 5, dy=-1.5), "PASS"), (wheel(None, 5, dy=1.5), "FAIL"),
    (wheel("up", 5) + wheel(None, 5, dy=-1), "PASS")])  # both kinds of one notch count once
def test_judge_scroll(events, status):
    assert ka.judge_scroll(events, "up", 5).status == status


def test_judge_drag():
    good = [ev("press"), ev("motion", held=["left"]), {"type": "slider", "t": 2, "value": 70.0}, ev("release", x=710)]
    judge = lambda e: ka.judge_drag(e, (10, 10), (710, 10), 1000).status  # noqa: E731
    assert judge(good) == "PASS"
    assert judge([{**e, "value": 40.0} if e["type"] == "slider" else e for e in good]) == "FAIL"
    assert judge(good[:-1]) == "FAIL"
    assert judge([]) == "FAIL"


@pytest.mark.parametrize("sig, release, where, status", [
    ("SIGTERM", {"t": 5.1}, 0.3, "PASS"), ("SIGTERM", None, None, "FAIL"),
    ("SIGTERM", {"t": 4.9}, 0.3, "NOT CHECKED"), ("SIGTERM", {"t": 5.1}, 1.0, "NOT CHECKED"),
    ("SIGKILL", None, None, "INFO"), ("SIGKILL", {"t": 5.1}, 0.3, "INFO")])
def test_judge_kill(sig, release, where, status):
    v = ka.judge_kill(sig, 5.0, 0.2, release, where, 0.1)
    assert v.status == status
    assert ("STAYS HELD" in v.got) == (release is None)


def test_summary_exit_codes_and_not_checked_is_loud():
    rows = {cid: ka.Verdict("PASS", "", "") for cid, _, _ in ka.CHECKS}
    assert ka.summary(rows, "") == (0, f"{len(rows)} passed, 0 FAILED, 0 NOT CHECKED, 0 for information")
    assert ka.summary(rows, "covered")[0] == 2
    rows["human"] = ka.Verdict("NOT CHECKED", "", "")
    code, text = ka.summary(rows, "")
    assert code == 0 and "NOT CHECKED (this is not a pass): human moves" in text
    rows["drag"] = ka.Verdict("FAIL", "", "")
    assert ka.summary(rows, "covered")[0] == 1


# ---------------- the whole run on a simulated desktop ----------------

class Sim:
    """Backend, desk and test window in one: input becomes window events at once."""
    title, wid = "sim", "7"
    LEFT, TOP = 300, 200

    def __init__(self):
        self.events, self.pos, self.active, self.covered = [], (0, 0), True, False
        self.held, self.mods, self.value, self.pressed = [], [], 0.0, 0
        self.cheap_frames, self.cursor_is_real, self.paste_settle = False, True, None
        self.mons = [{"left": 0, "top": 0, "width": 1300, "height": 900}]

    # window
    def layout(self):
        targets = {f"B{i + 1}": {"x": 10 + 100 * (i % 5), "y": 10 + 50 * (i // 5), "w": 90, "h": 40} for i in range(15)}
        targets.update(slider={"x": 10, "y": 200, "w": 600, "h": 40}, scroll={"x": 10, "y": 250, "w": 600, "h": 200})
        return {"type": "layout", "t": time.monotonic(), "targets": targets, "knob": {"x": 20, "y": 220}, "travel": 500}

    def emit(self, kind, **kw):
        x, y = self.pos[0] - self.LEFT, self.pos[1] - self.TOP
        if self.covered or not (self.held or (0 <= x < 640 and 0 <= y < 480)):
            return
        target = next((k for k, r in self.layout()["targets"].items()
                       if r["x"] <= x < r["x"] + r["w"] and r["y"] <= y < r["y"] + r["h"]), "")
        self.events.append(ev(kind, time.monotonic(), x, y, mods=list(self.mods), held=list(self.held), target=target, **kw))

    def alive(self):
        return True

    def mark(self):
        return len(self.events)

    def since(self, m):
        return self.events[m:]

    def wait(self, pred, m, timeout):
        return next((e for e in self.events[m:] if pred(e)), None)

    def reset(self):
        self.value = 0.0
        return self.layout()

    # desk
    def pointer(self):
        return self.pos

    def state(self, wid):
        return self.active, (self.LEFT, self.TOP, 640, 480)

    # backend
    def windows(self):
        return [{"id": self.wid, "title": self.title}]

    def focus(self, w):
        pass

    def monitors(self):
        return [self.mons[0], *self.mons]

    def cursor(self):
        return self.pos

    def idle_ms(self):
        return None

    def release_all(self):
        for b in list(self.held):
            self.button(b, False)
        self.mods = []

    def _hold(self, mods, down):
        self.mods = mods if down else []

    def move(self, x, y):
        still, self.pos = self.pos == (x, y), (x, y)
        if still:
            return  # like a real compositor: no motion, no event
        self.emit("motion")
        if "left" in self.held:
            self.value = max(0, min(100, (x - self.LEFT - 20) / 5))
            self.events.append({"type": "slider", "t": time.monotonic(), "value": self.value})

    def button(self, button, down):
        self.pressed += down
        self.emit("press" if down else "release", button=button)
        self.held = [button] if down else []

    def click(self, x, y, button="left", clicks=1, modifiers=None):
        self.move(x, y)
        self.mods = list(modifiers or [])
        for i in range(clicks):
            self.button(button, True)
            if i:
                self.emit({1: "double", 2: "triple"}[i], button=button)
            self.button(button, False)
        self.mods = []

    def scroll(self, x, y, direction, amount):
        self.move(x, y)
        for _ in range(amount):
            self.emit("scroll", direction=direction, dx=0, dy=0)


@pytest.fixture
def sim(monkeypatch):
    monkeypatch.setattr(ka, "SETTLE", 0.0)
    # every reading is later than the one before: the Windows clock stands still for up to 16 ms, and
    # with sleep() stubbed whole gestures would share one timestamp
    ticks = itertools.count(1)
    start = time.monotonic()

    def clock():
        return start + next(ticks) * 1e-4
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(ka.time, "monotonic", clock)
    yield Sim()
    ka.server.set_backend(None)


def run(sim, fault="", groups=("moves", "clicks", "drag", "scroll"), **kw):
    be = ka.Faulty(sim, fault) if fault else sim
    acc = ka.Acceptance(be, sim, sim, fault=fault, **kw)
    stopped = acc.run(groups)
    return acc.rows, stopped


def failed(rows):
    return {cid for cid, v in rows.items() if v.status == "FAIL"}


CLICKS = {"click-left", "click-right", "click-middle", "double", "triple", "ctrl", "shift"}
SCROLLS = {"scroll-up", "scroll-down", "scroll-left", "scroll-right"}


def test_clean_run_passes(sim):
    rows, stopped = run(sim)
    assert not stopped
    assert {c for c, v in rows.items() if v.status == "PASS"} == {"moves", "drag"} | CLICKS | SCROLLS
    assert rows["human"].status == rows["sigterm"].status == "NOT CHECKED"


@pytest.mark.parametrize("fault, want", [
    ("offset", {"moves", "drag"} | CLICKS), ("invert-scroll", SCROLLS), ("short-scroll", SCROLLS),
    ("lost-click", CLICKS), ("extra-click", CLICKS), ("lost-modifier", {"ctrl", "shift"}),
    ("stuck-modifier", {"ctrl", "shift"}), ("dead-drag", {"drag"})])
def test_every_fault_is_caught(sim, fault, want):
    rows, stopped = run(sim, fault)
    assert not stopped
    assert failed(rows) == want


@pytest.mark.parametrize("break_it", ["inactive", "covered"])
def test_nothing_is_pressed_when_the_window_is_not_on_top(sim, monkeypatch, break_it):
    moves = ka.Acceptance.moves

    def then_break(self):
        v = moves(self)
        sim.active, sim.covered = break_it != "inactive", break_it == "covered"
        return v
    monkeypatch.setattr(ka.Acceptance, "moves", then_break)
    rows, stopped = run(sim)
    assert "nothing was clicked" in stopped and sim.pressed == 0
    assert {rows[c].status for c in CLICKS | SCROLLS | {"drag"}} == {"NOT CHECKED"}


def test_backend_error_is_a_failure_and_the_run_goes_on(sim, monkeypatch):
    def refuse(*a):
        raise BackendError("no wheel")
    monkeypatch.setattr(sim, "scroll", refuse)
    rows, stopped = run(sim)
    assert not stopped and failed(rows) == SCROLLS and "no wheel" in rows["scroll-up"].got


def test_pointer_already_at_the_calibration_point(sim):
    sim.pos = (sim.LEFT + 320, sim.TOP + 240)  # the middle of the window
    rows, stopped = run(sim, groups=("clicks",))
    assert not stopped and rows["click-left"].status == "PASS"


def test_human_step(sim, monkeypatch):
    def ask(_):  # answering takes place before the aim; the human moves after "Move the mouse now"
        monkeypatch.setattr("builtins.print", lambda *a, **k: "Move" in str(a) and setattr(sim, "pos", (0, 0)))
        return True
    rows, _ = run(sim, groups=("human",), ask=ask)
    assert rows["human"].status == "PASS", rows["human"]


def test_human_step_catches_a_missing_guard(sim, monkeypatch):
    def ask(_):
        monkeypatch.setattr("builtins.print", lambda *a, **k: "Move" in str(a) and setattr(sim, "pos", (0, 0)))
        return True
    monkeypatch.setattr(ka.server, "guard", lambda: None)
    rows, _ = run(sim, groups=("human",), ask=ask)
    assert rows["human"].status == "FAIL"


def test_human_step_skipped_is_not_checked(sim):
    assert run(sim, groups=("human",), ask=lambda _: False)[0]["human"].status == "NOT CHECKED"
    assert run(sim, groups=("human",))[0]["human"].status == "NOT CHECKED"


def test_second_and_scaled_monitor(sim):
    assert run(sim, groups=("monitors",))[0]["monitor2-moves"].status == "NOT CHECKED"
    sim.mons = sim.mons + [{"left": 1300, "top": 0, "width": 800, "height": 600}]
    rows, _ = run(sim, groups=("monitors",), scales=[{**sim.mons[0], "scale": 1.25}, {**sim.mons[1], "scale": 1}])
    assert rows["monitor2-moves"].status == rows["scale-moves"].status == rows["scale-click"].status == "PASS"
    assert rows["monitor2-click"].status == "NOT CHECKED"  # nobody moved the window there


@pytest.mark.parametrize("mouse, proc, status", [
    ("own", object(), "PASS"), ("dotoold", None, "PASS"), ("dotoold", object(), "FAIL"), ("own", None, "NOT CHECKED")])
def test_route_notices_a_silent_fallback(sim, mouse, proc, status):
    sim._dotool_proc = proc
    assert ka.Acceptance(sim, sim, sim, mouse=mouse).route().status == status


# ---------------- start conditions ----------------

@pytest.fixture
def kde(monkeypatch):
    monkeypatch.setattr(ka.os, "environ", {"WAYLAND_DISPLAY": "w", "XDG_CURRENT_DESKTOP": "KDE"})
    monkeypatch.setattr(ka.shutil, "which", lambda t: "/bin/" + t)
    monkeypatch.setattr(ka.os, "access", lambda *a: True)
    monkeypatch.setattr(ka, "dotoold_running", lambda: False)
    return monkeypatch


def test_prepare_chooses_the_mode(kde):
    args = ka.parse_args([])
    assert ka.prepare(args) == "" and args.mouse == "own"
    assert ka.os.environ["DOTOOL_PIPE"] == ka.NO_PIPE  # a running dotoold must not be used
    assert "dotoold is not running" in ka.prepare(ka.parse_args(["--mouse", "dotoold"]))
    kde.setattr(ka, "dotoold_running", lambda: True)
    args = ka.parse_args([])
    del ka.os.environ["DOTOOL_PIPE"]
    assert ka.prepare(args) == "" and args.mouse == "dotoold" and "DOTOOL_PIPE" not in ka.os.environ


def test_prepare_refuses_the_wrong_session(kde):
    kde.setattr(ka.shutil, "which", lambda t: None)
    assert "kdotool" in ka.prepare(ka.parse_args([]))
    assert "X11" in ka.prepare(ka.parse_args(["--backend", "x11"]))
    ka.os.environ["XDG_CURRENT_DESKTOP"] = "sway"
    assert "not a KDE" in ka.prepare(ka.parse_args([]))
    del ka.os.environ["WAYLAND_DISPLAY"]
    assert "not a Wayland" in ka.prepare(ka.parse_args([]))


@pytest.mark.skipif(sys.platform == "win32", reason="no FIFOs")
def test_a_leftover_fifo_is_not_a_running_dotoold(tmp_path, monkeypatch):
    pipe = tmp_path / "p"
    monkeypatch.setenv("DOTOOL_PIPE", str(pipe))
    assert not ka.dotoold_running()
    os.mkfifo(pipe)
    assert not ka.dotoold_running()
    fd = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
    try:
        assert ka.dotoold_running()
    finally:
        os.close(fd)


def test_without_confirmation_nothing_starts(monkeypatch):
    monkeypatch.setattr(ka, "prepare", lambda a: "")
    monkeypatch.setattr(ka.sys, "stdin", type("S", (), {"isatty": lambda s: True})())
    monkeypatch.setattr("builtins.input", lambda _: "")
    assert ka.main(["--backend", "x11"]) == 2  # conftest: a detect() here would raise


# ---------------- live, X11 ----------------

@pytest.mark.live
@pytest.mark.skipif(sys.platform != "linux" or os.environ.get("XDG_SESSION_TYPE") != "x11" or not shutil.which("xdotool"),
                    reason="needs X11 and xdotool")
@pytest.mark.parametrize("fault, only, bad", [
    ("", "moves,clicks,drag,scroll,kill", set()), ("invert-scroll", "scroll", SCROLLS), ("no-release", "kill", {"sigterm"})])
def test_live_script(tmp_path, fault, only, bad):
    report = tmp_path / "r.json"
    cmd = [sys.executable, str(SCRIPT), "--backend", "x11", "--yes", "--only", only, "--report", str(report)]
    p = subprocess.run(cmd + (["--inject", fault] if fault else []), capture_output=True, text=True, timeout=100,
                       stdin=subprocess.DEVNULL)
    r = json.loads(report.read_text())
    assert not r["stopped"], r["stopped"]
    assert {c["id"] for c in r["checks"] if c["status"] == "FAIL"} == bad, p.stdout
    assert p.returncode == (1 if bad else 0)
