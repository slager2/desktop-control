"""The agent's cursor without a display: settings, states, motion, and the client's promises to the server
(a hung, dead or missing helper never breaks or delays a tool beyond the bounded hide)."""
from __future__ import annotations

import os
import signal
import sys
import time

import pytest
from PIL import Image

import desktop_control.server as server
from desktop_control import agent_cursor as ac
from desktop_control import cursor_overlay as ov
from desktop_control.backends.base import BackendError

posix = pytest.mark.skipif(sys.platform == "win32", reason="the helper runs on Linux only")

# ---------------- settings ----------------


def test_off_by_default_and_defaults():
    s, bad = ac.read_settings({})
    assert not s["on"] and not bad
    assert (s["shape"], s["color"], s["size"], s["glow"], s["trail"], s["label"]) == ("shard", "#14c8a8", 34, 40, 50, "")
    assert ac.read_settings({"DESKTOP_CURSOR": "1"})[0]["on"]
    assert not ac.read_settings({"DESKTOP_CURSOR": "0"})[0]["on"]


def test_values_are_taken():
    s, bad = ac.read_settings({"DESKTOP_CURSOR_SHAPE": "Fin", "DESKTOP_CURSOR_COLOR": "#FF0080", "DESKTOP_CURSOR_SIZE": "64",
                               "DESKTOP_CURSOR_GLOW": "0", "DESKTOP_CURSOR_TRAIL": "100", "DESKTOP_CURSOR_LABEL": '"Клод"'})
    assert not bad
    assert (s["shape"], s["color"], s["size"], s["glow"], s["trail"], s["label"]) == ("fin", "#ff0080", 64, 0, 100, '"Клод"')


@pytest.mark.parametrize("key,value", [("SHAPE", "arrow"), ("COLOR", "red"), ("COLOR", "#12345"), ("SIZE", "19"), ("SIZE", "65"),
                                       ("SIZE", "big"), ("GLOW", "-1"), ("GLOW", "101"), ("TRAIL", "1.5"), ("LABEL", "x" * 17),
                                       ("LABEL", "a\nb")])
def test_a_wrong_value_gives_the_default_and_is_reported(key, value):
    s, bad = ac.read_settings({f"DESKTOP_CURSOR_{key}": value})
    assert s[key.lower()] == ac.read_settings({})[0][key.lower()]
    assert len(bad) == 1 and f"DESKTOP_CURSOR_{key}" in bad[0]


# ---------------- shapes, states, motion ----------------

def test_paths_parse_and_start_at_the_tip():
    for shape in ov.SHAPES.values():
        for d in shape[:3]:
            ops = ov.parse_path(d)
            assert ops[0] == ("M", 0.0, 0.0) and ops[-1] == ("Z",)
    assert ov.parse_path("M0 0Q18 2 27 15Z")[1] == ("Q", 18.0, 2.0, 27.0, 15.0)


def test_states_over_time():
    s = ov.States()
    s.set("work", 0)
    assert s.at(500) == "work"  # a long call is still work
    s.set("idle", 10)
    assert s.at(10) == "think" and s.at(29.9) == "think" and s.at(30.1) == "wait"
    s.set("error", 40)
    assert s.at(41.9) == "error" and s.at(42.1) == "think" and s.at(60.1) == "wait"
    s.set("pause", 70)
    assert s.at(1000) == "pause"
    s.set("done", 1001)
    s.set("work", 1002)
    assert s.at(1003) == "done"  # nothing comes after the end


def flight(m, t0, t1, step=1 / 60):
    return [m.at(t0 + i * step)[0] for i in range(int((t1 - t0) / step) + 1)]


def test_a_flight_starts_and_lands_softly():
    m = ov.Motion()
    m.move(0, 10, 0)
    assert m.at(0) == (0, 10)  # the first position: no flight from nowhere
    m.move(1000, 10, 1)
    assert 0.35 < m.lands - 1 < 0.7
    xs = flight(m, 1, m.lands + 0.1)
    steps = [b - a for a, b in zip(xs, xs[1:])]
    assert min(steps) >= 0 and xs[-1] == 1000  # never back, never beyond
    assert steps[0] < 50 and max(steps) < 110 and max(b - a for a, b in zip(steps[1:], steps)) < 50  # no jump
    m.move(1100, 10, 10)
    assert m.lands - 10 < 0.4  # a short way is quicker


def test_a_new_target_in_flight_makes_no_jerk():
    m = ov.Motion()
    m.move(0, 0, 0)
    for i in range(1, 13):  # a drag: a step every 20 ms
        m.move(i * 80, 0, 1 + i * 0.02)
        before, at, later = (m.at(1 + i * 0.02 + d)[0] for d in (0, 0.001, 0.002))
        assert at >= before and abs((later - at) - (at - before)) < 1
    assert m.at(3) == (960, 0)


def test_hide_cancels_and_show_tells_what_happened_unseen():
    m = ov.Motion()
    m.move(10, 10, 0)
    m.move(110, 10, 1)
    m.click(1)
    assert 10 <= m.at(1.05)[0] < 110 and m.busy(1.05)
    m.hide(1.05)
    assert not m.busy(1.05) and m.ring(1.06) is None and not m.trail(1.06) and m.at(1.06) == (110, 10)
    m.show(2)
    assert m.at(2)[0] < 110 and m.busy(2) and m.alpha(2) < 0.5  # it goes on from where it was last seen
    end = m.lands
    assert 2 < end < 2.6 and m.at(end) == (110, 10) and m.ring(end + 0.01) is not None and m.alpha(end) == 1
    assert not m.busy(end + 5)
    m.hide(10)
    m.show(11)
    assert m.lands < 11 and not m.busy(11 + ov.FADE)  # nothing new: no replay


# ---------------- the client ----------------

HELPER = """
import json, os, sys, time
mode, log = sys.argv[1], open(sys.argv[2], "a", buffering=1)
if mode == "missing":
    print(json.dumps({"error": "needs python3-gi-cairo"}), flush=True); sys.exit(3)
log.write(json.dumps({"start": os.getpid()}) + "\\n")
print(json.dumps({"ready": True}), flush=True)
for line in sys.stdin:
    m = json.loads(line); log.write(line)
    if m.get("cmd") == "hide" and mode != "deaf":
        print(json.dumps({"hidden": m["id"]}), flush=True)
    if m.get("cmd") == "fly" and mode != "deaf":
        time.sleep(0.1); log.write('{"cmd": "landed"}\\n'); print(json.dumps({"done": m["id"]}), flush=True)
"""


@pytest.fixture
def make(tmp_path):
    made = []

    def build(mode="ok", env=None, **kw):
        script = tmp_path / "helper.py"
        script.write_text(HELPER)
        c = ac.AgentCursor({"DESKTOP_CURSOR": "1", **(env or {})},
                           command=[sys.executable, str(script), mode, str(tmp_path / "log")], **kw)
        made.append(c)
        return c
    yield build
    for c in made:
        c.kill()


def sent(tmp_path):
    import json
    p = tmp_path / "log"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def wait(pred, t=5.0):
    end = time.monotonic() + t
    while not pred():
        assert time.monotonic() < end, "timeout"
        time.sleep(0.01)


@pytest.fixture
def cur(fake, make, monkeypatch):
    """The server with a cursor over the fake backend."""
    def use(mode="ok", **kw):
        c = make(mode, **kw)
        monkeypatch.setattr(server, "CURSOR", c)
        fake.name = "x11"
        server.set_backend(fake)
        c.start()
        return c
    yield use
    for n in ac.WRAPPED:
        fake.__dict__.pop(n, None)


def ready(c):
    wait(lambda: c.ready)


@posix
def test_a_disabled_cursor_touches_nothing(fake, monkeypatch):
    c = ac.AgentCursor({})
    monkeypatch.setattr(server, "CURSOR", c)
    server.set_backend(fake)
    server.click(10, 10)
    assert c.proc is None and not set(ac.WRAPPED) & set(fake.__dict__)
    assert c.doctor() == []


@posix
def test_a_click_is_shown_and_one_hide_covers_each_series(cur, tmp_path):
    c = cur()
    ready(c)
    server.click(10, 10)
    wait(lambda: any(m.get("state") == "idle" for m in sent(tmp_path)))
    cmds = [m.get("cmd") for m in sent(tmp_path)][1:]
    tail = [x for x in cmds if x in ("hide", "show", "click")]
    assert tail == ["hide", "show", "click", "hide", "show"], cmds  # before-frames, the click, the settle series
    click = next(m for m in sent(tmp_path) if m.get("cmd") == "click")
    assert (click["x"], click["y"]) == (20, 20)  # real pixels


@posix
def test_the_cursor_lands_before_the_click(cur, tmp_path, fake):
    c = cur()
    ready(c)
    server.click(10, 10)
    server.click(200, 100)
    end = time.monotonic() + 3
    while True:  # the last command may still be on its way to the helper's log
        cmds = [m.get("cmd") for m in sent(tmp_path)]
        rest = [x for x in cmds[cmds.index("landed"):] if x in ("hide", "show", "click")]
        if len(rest) >= 5 or time.monotonic() > end:
            break
        time.sleep(0.02)
    assert cmds.count("fly") == 1 and cmds.index("fly") < cmds.index("landed")
    assert rest == ["hide", "show", "click", "hide", "show"]


@posix
def test_a_takeover_during_the_flight_stops_the_click(cur, fake, monkeypatch):
    c = cur()
    ready(c)
    server.click(10, 10)
    n = len([x for x in fake.calls if x[0] == "click"])
    monkeypatch.setattr(c, "fly", lambda x, y: server._state.update(paused=True))
    with pytest.raises(BackendError, match="Paused"):
        server.click(200, 100)
    assert len([x for x in fake.calls if x[0] == "click"]) == n


@posix
def test_a_deaf_helper_delays_a_click_only_shortly(cur, fake):
    c = cur("deaf")
    ready(c)
    c.send("move", x=1, y=1)
    t0 = time.monotonic()
    c.fly(500, 500)
    assert time.monotonic() - t0 < ac.FLY_TIMEOUT + 0.3


@posix
def test_a_failed_grab_shows_the_cursor_again(cur, tmp_path, fake):
    c = cur()
    ready(c)

    def boom(*a):
        raise BackendError("no picture")
    fake.__dict__.pop("grab", None)
    fake.grab = boom
    c.attach(fake)
    with pytest.raises(BackendError, match="no picture"):
        server.zoom(0, 0, 50, 50)
    wait(lambda: any(m.get("state") == "error" for m in sent(tmp_path)))
    assert [m["cmd"] for m in sent(tmp_path) if m.get("cmd") in ("hide", "show")] == ["hide", "show"]


@posix
def test_a_deaf_helper_is_killed_and_the_picture_is_taken(cur, fake):
    c = cur("deaf")
    ready(c)
    p, t0 = c.proc, time.monotonic()
    assert isinstance(fake.grab(0, 0, 10, 10), Image.Image)
    assert time.monotonic() - t0 < ac.HIDE_TIMEOUT + 0.5
    assert p.poll() is not None and not c.ready


@posix
def test_a_dead_helper_never_breaks_a_drag_and_restarts_after_30_s(cur, fake, tmp_path, monkeypatch):
    c = cur()
    ready(c)
    now = [1000.0]
    monkeypatch.setattr(c, "clock", lambda: now[0])
    c.started = 1000.0
    os.kill(c.proc.pid, signal.SIGKILL)
    c.proc.wait()
    server.drag(10, 10, 100, 100)
    assert ("button", "left", False) in fake.calls
    server.move_mouse(5, 5)
    assert len([m for m in sent(tmp_path) if "start" in m]) == 1  # not at once
    now[0] += ac.RESTART_AFTER + 1
    server.move_mouse(6, 6)
    ready(c)
    assert len([m for m in sent(tmp_path) if "start" in m]) == 2


@posix
def test_a_stopped_helper_does_not_block_sending(cur):
    c = cur()
    ready(c)
    os.kill(c.proc.pid, signal.SIGSTOP)
    t0 = time.monotonic()
    for i in range(5000):
        c.send("move", x=i, y=i)
    assert time.monotonic() - t0 < 2


@pytest.mark.skipif(sys.platform != "linux", reason="elsewhere doctor says that the cursor is for Linux only")
def test_missing_packages_are_said_in_doctor_and_not_retried(cur, tmp_path):
    c = cur("missing")
    wait(lambda: c.error)
    server.move_mouse(5, 5)
    assert not c.ready and c.fatal
    c.check = lambda: ""
    ok, text = c.doctor()[0][1:]
    assert ok is False and "python3-gi-cairo" in text


@posix
def test_states_follow_the_tools(cur, tmp_path, fake):
    c = cur()
    ready(c)
    server.move_mouse(5, 5)
    with pytest.raises(BackendError):
        server.move_mouse(-5, 5)
    server._state["paused"] = True
    with pytest.raises(BackendError, match="Paused"):
        server.move_mouse(5, 5)
    server.cursor_position()  # a reading tool works, but the pause is still on
    c.close()
    wait(lambda: any(m.get("state") == "done" for m in sent(tmp_path)))
    assert [m["state"] for m in sent(tmp_path) if m.get("cmd") == "state"][-9:] == [
        "work", "idle", "work", "error", "work", "pause", "work", "pause", "done"]


@posix
def test_batch_is_one_piece_of_work(cur, tmp_path):
    c = cur()
    ready(c)
    server.batch([{"tool": "move_mouse", "x": 5, "y": 5}, {"tool": "move_mouse", "x": 9, "y": 9}])
    wait(lambda: any(m.get("state") == "idle" for m in sent(tmp_path)))
    assert [m["state"] for m in sent(tmp_path) if m.get("cmd") == "state"][-2:] == ["work", "idle"]


def test_doctor_reports_wrong_values_and_unsupported_systems():
    c = ac.AgentCursor({"DESKTOP_CURSOR": "1", "DESKTOP_CURSOR_SIZE": "900"}, command=["x"])
    c.kind = "windows"
    text = " ".join(r[2] for r in c.doctor())
    assert "DESKTOP_CURSOR_SIZE" in text and "Linux only" in text


# ---------------- KWin: excluded from capture, believed only after a look ----------------

class Kde:
    """grab() shows the marker or not, step by step."""
    name, compositor, _shot_method = "wayland", "kde", "spectacle"

    def __init__(self, seen):
        self.seen = list(seen)

    def _shot_methods(self):
        return ["spectacle"]

    def monitors(self):
        return [{"left": 0, "top": 0, "width": 800, "height": 600}] * 2

    def grab(self, left, top, w, h):
        img = Image.new("RGB", (w, h), (30, 30, 30))
        if self.seen.pop(0):
            for i, col in enumerate(ov.MARKER):
                img.paste(col, (i % 2 * w // 2, i // 2 * h // 2, (i % 2 + 1) * w // 2, (i // 2 + 1) * h // 2))
        return img


@pytest.mark.parametrize("seen,answers,excluded", [
    ([True, False], True, True),     # seen without the KWin script, gone with it
    ([True, True], True, False),     # the script changed nothing
    ([False, False], True, False),   # never seen: proves nothing
    ([True, False], False, False),   # the helper could not load the script
])
def test_exclusion_needs_proof(seen, answers, excluded):
    c = ac.AgentCursor({"DESKTOP_CURSOR": "1"}, command=["x"])
    b = Kde(seen)
    c.ready, c.be, c.raw_grab = True, b, b.grab
    c.ask = lambda cmd, timeout, **kw: answers or cmd != "exclude"
    c.probe_exclusion()
    assert c.excluded is excluded


def test_another_way_of_taking_pictures_ends_the_exclusion():
    c = ac.AgentCursor({"DESKTOP_CURSOR": "1"}, command=["x"])
    c.ready, c.be, c.excluded, c.proven = True, Kde([]), True, "spectacle"
    assert c.is_excluded()
    c.be._shot_method = "portal"
    assert not c.is_excluded()


def test_doctor_names_a_wrong_setting_and_works_without_a_backend(monkeypatch):
    monkeypatch.setattr(server, "CURSOR", ac.AgentCursor({"DESKTOP_CURSOR": "1", "DESKTOP_CURSOR_SIZE": "900"}))
    monkeypatch.setattr(server, "_backend", None)  # detect() refuses in unit tests
    out = server.doctor()
    assert out.splitlines()[0].startswith("desktop-control") and "DESKTOP_CURSOR_SIZE: a number from 20 to 64, using 34" in out
