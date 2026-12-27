"""The COSMIC pointer and keyboard: what a (fake) kernel gets from uinput.py and wayland.py, as decoded
events, and where a (fake) cosmic-comp puts the cursor. No real device, display or clipboard."""
from __future__ import annotations

import errno
import re
import struct
import types

import pytest
from test_wayland import make, no_real_processes  # noqa: F401  (autouse fixture)

from desktop_control import uinput
from desktop_control.backends import wayland as wl
from desktop_control.backends.base import BackendError

SYN, KEY, REL, ABS = 0, 1, 2, 3
LEFT, RIGHT = 0x110, 0x111
X, Y = 0, 1
ONE = [{"left": 0, "top": 0, "width": 1920, "height": 1080}]
TWO = [*ONE, {"left": 1920, "top": 0, "width": 1280, "height": 1024}]


class Kernel:
    """/dev/uinput: decodes what is written, and drops an event whose value does not change, as input.c does."""

    def __init__(self):
        self.now, self.next_fd = 0.0, 100
        self.open: dict[int, dict] = {}  # fd -> state of the device
        self.wrote: list[tuple] = []     # (type, code, value) of every event but SYN_REPORT
        self.frames: list[tuple] = []    # what gets through, a tuple of events per SYN_REPORT
        self.at: list[tuple] = []        # (time, event) of what gets through
        self.ioctls: list[tuple] = []
        self.created = 0
        self.fail = lambda events: None  # events -> an OSError to raise
        self.on_frame = lambda fd, state, events: None
        k = self
        self.time = types.SimpleNamespace(monotonic=lambda: k.now, sleep=self.sleep, time=lambda: k.now)
        self.os = types.SimpleNamespace(O_WRONLY=1, O_NONBLOCK=2048, open=self._open, write=self._write, close=self._close)
        self.fcntl = types.SimpleNamespace(ioctl=self._ioctl)

    def sleep(self, s):
        self.now += s

    def _open(self, path, flags):
        assert path == "/dev/uinput" and flags == 2049
        self.next_fd += 1
        self.open[self.next_fd] = {}
        return self.next_fd

    def _close(self, fd):
        if fd not in self.open:
            raise OSError(errno.EBADF, "closed twice")
        del self.open[fd]

    def _ioctl(self, fd, req, arg=0):
        assert fd in self.open
        self.ioctls.append((req, arg))
        self.created += req == 0x5501

    def _write(self, fd, data):
        assert fd in self.open, "written to a closed device"
        data = bytes(data)
        assert len(data) % 24 == 0
        events = [struct.unpack_from("=qqHHi", data, i)[2:] for i in range(0, len(data), 24)]
        err = self.fail(events)
        if err:
            raise err
        frame = []
        for ev in events:
            if ev == (SYN, 0, 0):
                if frame:
                    self.frames.append(tuple(frame))
                    self.at += [(self.now, e) for e in frame]
                    self.on_frame(fd, self.open[fd], frame)
                frame = []
                continue
            self.wrote.append(ev)
            t, code, value = ev
            if t == REL or self.open[fd].get((t, code), 0) != value:
                self.open[fd][(t, code)] = value
                frame.append(ev)
        assert not frame, "a frame without SYN_REPORT"
        return len(data)

    def when(self, event):
        return [t for t, e in self.at if e == event]


@pytest.fixture
def kernel(monkeypatch):
    k = Kernel()
    for name in ("os", "fcntl", "time"):
        monkeypatch.setattr(uinput, name, getattr(k, name))
    return k


@pytest.fixture
def dev(kernel):
    return uinput.UInputDevice(init_delay=0)


# ---------------- the device ----------------

def test_ioctl_numbers():
    """As in linux/uinput.h on x86-64 and arm64."""
    assert (uinput.UI_DEV_CREATE, uinput.UI_DEV_DESTROY) == (0x5501, 0x5502)
    assert (uinput.UI_DEV_SETUP, uinput.UI_ABS_SETUP) == (0x405C5503, 0x401C5504)
    assert (uinput.UI_SET_EVBIT, uinput.UI_SET_KEYBIT) == (0x40045564, 0x40045565)
    assert (uinput.UI_SET_RELBIT, uinput.UI_SET_ABSBIT) == (0x40045566, 0x40045567)


def test_pointer_setup(kernel, dev):
    dev.move(5, 5, ONE[0])
    calls = kernel.ioctls
    assert {a for r, a in calls if r == 0x40045564} == {SYN, KEY, REL, ABS}
    assert {a for r, a in calls if r == 0x40045565} == {0x110, 0x111, 0x112}
    assert {a for r, a in calls if r == 0x40045566} == {6, 8}
    assert {a for r, a in calls if r == 0x40045567} == {X, Y}
    assert [struct.unpack("=HHiiiiii", a) for r, a in calls if r == 0x401C5504] == [
        (X, 0, 0, 0, 65535, 0, 0, 0), (Y, 0, 0, 0, 65535, 0, 0, 0)]
    assert [r for r, _ in calls][-2:] == [0x405C5503, 0x5501]


def test_keyboard_setup(kernel, dev):
    dev.key_combo([30])
    assert {a for r, a in kernel.ioctls if r == 0x40045564} == {SYN, KEY}
    assert {a for r, a in kernel.ioctls if r == 0x40045565} == set(range(1, 249))
    assert [r for r, _ in kernel.ioctls][-2:] == [0x405C5503, 0x5501]


def test_move_to_the_same_point_still_moves(kernel, dev):
    dev.move(960, 540, ONE[0])
    first = kernel.frames[-1]
    assert [e[:2] for e in first] == [(ABS, X), (ABS, Y)]
    n = len(kernel.frames)
    dev.move(960, 540, ONE[0])  # the human moved the mouse in between
    new = kernel.frames[n:]
    assert len(new) == 2, "the kernel dropped the second move"
    assert all(abs(v - first[c][2]) <= 1 for f in new for _, c, v in f)
    fd = dev._ptr_fd
    assert (kernel.open[fd][(ABS, X)], kernel.open[fd][(ABS, Y)]) == (first[0][2], first[1][2])


@pytest.mark.parametrize("point,end", [((0, 0), (0, 0)), ((1919, 1079), (65535, 65535))])
def test_first_and_repeated_moves_to_a_corner(kernel, dev, point, end):
    for _ in range(2):
        n = len(kernel.frames)
        dev.move(*point, ONE[0])
        assert len(kernel.frames) > n
        state = kernel.open[dev._ptr_fd]
        assert (state.get((ABS, X)), state.get((ABS, Y), 0)) == end
    assert all(0 <= v <= 65535 for t, _, v in kernel.wrote if t == ABS)


def test_click_events_and_debounce(kernel, dev):
    dev.click("right", 2)
    assert kernel.wrote == [(KEY, RIGHT, 1), (KEY, RIGHT, 0)] * 2
    down, up = kernel.when((KEY, RIGHT, 1)), kernel.when((KEY, RIGHT, 0))
    assert all(u - d >= 0.035 for d, u in zip(down, up))
    assert 0.03 <= down[1] - up[0] <= 0.2
    assert not dev._held_buttons


def test_stop_between_clicks(kernel, dev):
    calls = []

    def stop():
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("stopped")

    with pytest.raises(RuntimeError, match="stopped"):
        dev.click("left", 3, check_stop=stop)
    assert kernel.wrote == [(KEY, LEFT, 1), (KEY, LEFT, 0)]


def test_click_interrupted_while_down_is_released(kernel, dev, monkeypatch):
    dev._ensure_pointer()

    def boom(s):
        assert dev._held_buttons == {"left"}
        raise KeyboardInterrupt

    monkeypatch.setattr(kernel.time, "sleep", boom)
    with pytest.raises(KeyboardInterrupt):
        dev.click("left")
    assert kernel.wrote == [(KEY, LEFT, 1), (KEY, LEFT, 0)] and not dev._held_buttons


@pytest.mark.parametrize("direction,event", [("up", (REL, 8, 1)), ("down", (REL, 8, -1)),
                                             ("left", (REL, 6, -1)), ("right", (REL, 6, 1))])
def test_scroll_events(kernel, dev, direction, event):
    dev.scroll(direction, 3)
    assert kernel.frames == [(event,)] * 3


def test_key_combo_order(kernel, dev):
    dev.key_combo([29, 42, 20])
    assert kernel.wrote == [(KEY, 29, 1), (KEY, 42, 1), (KEY, 20, 1), (KEY, 20, 0), (KEY, 42, 0), (KEY, 29, 0)]


def test_release_all_releases_exactly_what_is_down(kernel, dev):
    dev.button("left", True)
    dev.button("right", True)
    dev.button("right", False)
    dev.keys_down([29, 42])
    kernel.wrote.clear()
    dev.release_all()
    assert sorted(kernel.wrote) == [(KEY, 29, 0), (KEY, 42, 0), (KEY, LEFT, 0)]
    dev.release_all()
    assert len(kernel.wrote) == 3


@pytest.mark.parametrize("code", [errno.ENODEV, errno.EIO, errno.EBADF])
def test_a_dead_device_is_closed_and_made_again(kernel, dev, code):
    dev.click("left")
    kernel.fail = lambda evs: OSError(code, "gone")
    with pytest.raises(uinput.UInputError):
        dev.click("left")
    assert dev._ptr_fd is None and not kernel.open and not dev._held_buttons
    kernel.fail = lambda evs: None
    kernel.wrote.clear()
    dev.click("left")
    assert kernel.created == 2 and kernel.wrote == [(KEY, LEFT, 1), (KEY, LEFT, 0)]


def test_a_button_up_that_fails_is_an_error_and_does_not_stick(kernel, dev):
    kernel.fail = lambda evs: OSError(errno.ENODEV, "gone") if (KEY, LEFT, 0) in evs else None
    with pytest.raises(uinput.UInputError):
        dev.click("left")
    assert not kernel.open and not dev._held_buttons  # a device that goes away takes its held buttons along


def test_a_full_queue_on_release_does_not_leave_the_button_down(kernel, dev, monkeypatch):
    monkeypatch.setattr(uinput, "select", types.SimpleNamespace(select=lambda r, w, x, t: kernel.sleep(t)))
    kernel.fail = lambda evs: BlockingIOError() if (KEY, LEFT, 0) in evs else None
    with pytest.raises(uinput.UInputError, match="timed out"):
        dev.click("left")
    assert not kernel.open and not dev._held_buttons


def test_release_all_on_a_dead_device_cleans_up(kernel, dev):
    dev.button("left", True)
    dev.keys_down([29])
    kernel.fail = lambda evs: OSError(errno.ENODEV, "gone")
    dev.release_all()
    assert not kernel.open and dev._ptr_fd is None and dev._kbd_fd is None
    assert not dev._held_buttons and not dev._held_keys


def test_a_failed_press_releases_the_keys_before_it(kernel, dev, monkeypatch):
    monkeypatch.setattr(uinput, "select", types.SimpleNamespace(select=lambda r, w, x, t: kernel.sleep(t)))
    kernel.fail = lambda evs: BlockingIOError() if (KEY, 30, 1) in evs else None
    with pytest.raises(uinput.UInputError):
        dev.key_combo([29, 30])
    assert (KEY, 29, 0) in kernel.wrote or not kernel.open
    assert not dev._held_keys


def test_releasing_never_makes_a_new_device(kernel, dev):
    dev.keys_up([29])
    dev.button("left", False)
    assert kernel.created == 0


def test_a_press_that_fails_is_released(kernel, dev, monkeypatch):
    monkeypatch.setattr(uinput, "select", types.SimpleNamespace(select=lambda r, w, x, t: kernel.sleep(t)))
    kernel.fail = lambda evs: BlockingIOError() if (KEY, LEFT, 1) in evs else None
    with pytest.raises(uinput.UInputError):
        dev.button("left", True)
    assert not dev._held_buttons and kernel.wrote == [(KEY, LEFT, 0)]


# ---------------- the backend on COSMIC ----------------

class Desk:
    """cosmic-comp: an absolute device moves the pointer on the active output, wherever we meant."""

    def __init__(self, kernel, mons):
        self.mons, self.active = mons, mons[0]
        self.pos: tuple[int, int] | None = (400, 300)
        self.presses: list[tuple] = []
        kernel.on_frame = self.frame

    def to(self, fx, fy):
        a = self.active
        self.pos = a["left"] + int(fx * a["width"]), a["top"] + int(fy * a["height"])

    def frame(self, fd, state, events):
        if any(t == ABS for t, _, _ in events):
            self.to(state.get((ABS, X), 0) / 65536, state.get((ABS, Y), 0) / 65536)
        self.presses += [self.pos for t, c, v in events if t == KEY and c >= 0x110 and v]


@pytest.fixture
def cosmic(monkeypatch, tmp_path, kernel):
    """cosmic(mons, tools, config) -> (backend, desk). config: the text of xkb_config."""
    def build(mons=ONE, tools=(), config=None, real=True):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        monkeypatch.delenv("DESKTOP_COSMIC_KEYS", raising=False)
        b = make(monkeypatch, "cosmic")
        desk = Desk(kernel, mons)
        path = b._cosmic_xkb_path()
        if config is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(config)
        monkeypatch.setattr(uinput, "INIT_DELAY", 0)
        monkeypatch.setattr(wl, "time", kernel.time)
        monkeypatch.setattr(b, "_has", lambda tool: tool in tools)
        monkeypatch.setattr(b, "_probe_monitors", lambda: [dict(m) for m in desk.mons])
        monkeypatch.setattr(b, "_has_data_control", lambda: True)
        monkeypatch.setattr(b, "_has_ext_capture", lambda: real)
        monkeypatch.setattr(wl.wl_capture, "cursor_position", lambda *a, **k: desk.pos)
        monkeypatch.setattr(wl.os, "access", lambda path, mode: True)
        monkeypatch.setattr(b, "_run", lambda *cmd, **k: pytest.fail(f"ran {cmd}"))
        b._uinput = uinput.UInputDevice(init_delay=0)
        return b, desk
    return build


def xkb(layout, variant=""):
    return f'(\n    rules: "",\n    model: "pc104",\n    layout: "{layout}",\n    variant: "{variant}",\n    options: None,\n)'


def short(value):
    """A parameter as a one-line test id."""
    return "/".join(re.findall(r'(?:layout|variant): "([^"]*)"', value)) or value if isinstance(value, str) else None


# ---------------- item 1: several monitors ----------------

def test_single_monitor_click(kernel, cosmic):
    b, desk = cosmic()
    b.click(1000, 700)
    assert desk.presses == [(1000, 700)]
    desk.pos = (3, 3)  # the human moved the mouse away
    b.click(1000, 700)
    assert desk.presses == [(1000, 700)] * 2


def test_single_monitor_needs_no_real_cursor(kernel, cosmic):
    b, desk = cosmic(real=False)
    b.click(1000, 700)
    assert desk.presses == [(1000, 700)]


@pytest.mark.parametrize("n,point", [(0, (1000, 700)), (1, (2500, 1000)), (1, (1920, 0)), (0, (1919, 1079))])
def test_two_monitors_map_to_the_active_one(kernel, cosmic, n, point):
    b, desk = cosmic(TWO)
    desk.active = TWO[n]
    desk.pos = (TWO[n]["left"] + 9, 9)
    b.click(*point)
    assert len(desk.presses) == 1
    assert all(abs(p - q) <= 2 for p, q in zip(desk.presses[0], point))


def test_the_other_monitor_is_refused_before_a_press(kernel, cosmic):
    b, desk = cosmic(TWO)
    for act in (lambda: b.click(2500, 500), lambda: b.click(1920, 500, modifiers=["ctrl"]),
                lambda: b.scroll(2500, 500, "down", 2)):
        with pytest.raises(BackendError, match="monitor"):
            act()
    assert not [e for e in kernel.wrote if e[0] in (KEY, REL)]


def test_a_landing_next_door_does_not_count(kernel, cosmic, monkeypatch):
    b, desk = cosmic(TWO)
    monkeypatch.setattr(desk, "to", lambda fx, fy: setattr(desk, "pos", (1919, 500)))
    with pytest.raises(BackendError):
        b.click(1920, 500)  # one pixel off, but on the other monitor
    assert not desk.presses


@pytest.mark.parametrize("tools", [(), ("dotool",), ("ydotool",)])
def test_two_monitors_without_a_real_cursor_are_refused(kernel, cosmic, monkeypatch, tools):
    b, desk = cosmic(TWO, tools, real=False)
    sent = []
    monkeypatch.setattr(b, "_dotool", lambda *lines: sent.extend(lines))
    monkeypatch.setattr(b, "_ydo_checked", lambda *a: sent.append(a))
    monkeypatch.setattr(b, "_ydo_is_legacy", lambda: False)
    for act in (lambda: b.click(100, 100), lambda: b.button("left", True)):
        with pytest.raises(BackendError, match="nothing was pressed"):
            act()
    assert not kernel.wrote and not sent


def test_unknown_monitors_without_a_real_cursor_are_refused(kernel, cosmic, monkeypatch):
    b, desk = cosmic([*ONE], real=False)
    monkeypatch.setattr(b, "_probe_monitors", lambda: [])
    monkeypatch.setattr(b, "_full_shot", lambda *a, **k: types.SimpleNamespace(width=3200, height=1080))
    with pytest.raises(BackendError, match="nothing was pressed"):
        b.click(100, 100)
    assert not kernel.wrote


def test_two_monitors_a_point_on_none_is_refused(kernel, cosmic):
    b, desk = cosmic(TWO)
    with pytest.raises(BackendError, match="monitor"):
        b.click(2000, 1070)  # below the shorter monitor
    assert not kernel.wrote


def test_the_mouse_moved_between_clicks(kernel, cosmic, monkeypatch):
    b, desk = cosmic(TWO)
    frame = desk.frame

    def jolt(fd, state, events):
        frame(fd, state, events)
        if (KEY, LEFT, 0) in events:
            desk.pos = (50, 50)

    kernel.on_frame = jolt
    with pytest.raises(BackendError):
        b.click(1000, 700, clicks=2)
    assert desk.presses == [(1000, 700)] and kernel.wrote[-1] == (KEY, LEFT, 0)


def test_drag_on_one_of_two_monitors(kernel, cosmic):
    b, desk = cosmic(TWO)
    b.move(100, 100)
    b.button("left", True)
    b.move(300, 200)
    assert desk.pos == (300, 200)
    b.button("left", False)
    assert [e for e in kernel.wrote if e[0] == KEY] == [(KEY, LEFT, 1), (KEY, LEFT, 0)]


def test_drag_to_the_other_monitor_is_refused_and_released_where_it_is(kernel, cosmic):
    b, desk = cosmic(TWO)
    b.move(100, 100)
    b.button("left", True)
    kernel.wrote.clear()
    with pytest.raises(BackendError, match="monitor"):
        b.move(2500, 500)
    assert kernel.wrote == [(KEY, LEFT, 0)] and desk.pos == (100, 100)
    b.button("left", False)  # what the server does in its finally


def test_drag_with_a_cursor_that_went_astray_is_released(kernel, cosmic):
    b, desk = cosmic(TWO)
    b.move(100, 100)
    b.button("left", True)
    desk.active = TWO[1]  # a keyboard shortcut switched the active output
    n = len(kernel.wrote)
    with pytest.raises(BackendError):
        b.move(110, 100)
    assert len([e for e in kernel.wrote[n:] if e[0] == ABS]) == 2, "one try only"
    assert kernel.wrote[-1] == (KEY, LEFT, 0)


def test_button_needs_a_verified_place(kernel, cosmic):
    b, desk = cosmic(TWO)
    with pytest.raises(BackendError, match="nothing was pressed"):
        b.button("left", True)  # nobody moved yet
    b.move(100, 100)
    desk.pos = None
    with pytest.raises(BackendError, match="nothing was pressed"):
        b.button("left", True)
    assert not desk.presses


def dotool(monkeypatch, b, desk, kernel):
    """dotool with its own absolute device: the kernel drops a repeated mouseto."""
    sent, last = [], ["mouseto 0.000000 0.000000"]

    def run(*lines):
        for ln in lines:
            sent.append((kernel.now, ln))
            if ln.startswith("mouseto") and ln != last[0]:
                last[0] = ln
                desk.to(*map(float, ln.split()[1:]))
    monkeypatch.setattr(b, "_dotool", run)
    return sent


def test_dotool_on_two_monitors(kernel, cosmic, monkeypatch):
    b, desk = cosmic(TWO, ("dotool",))
    sent = dotool(monkeypatch, b, desk, kernel)
    desk.active, desk.pos = TWO[1], (1950, 20)
    for _ in range(2):  # the second one after the human moved the mouse
        b.click(2560, 512)
        assert abs(desk.pos[0] - 2560) <= 1 and abs(desk.pos[1] - 512) <= 1
        desk.pos = (1930, 5)
    b.move(1920, 0)
    sent.clear()
    with pytest.raises(BackendError, match="monitor"):
        b.click(100, 100)
    assert all(ln.startswith("mouseto") for _, ln in sent)


# ---------------- items 4 and 5: modifiers and holding ----------------

@pytest.mark.parametrize("tools", [(), ("dotool",)])
def test_modifier_click_outlives_the_debounce(kernel, cosmic, monkeypatch, tools):
    b, desk = cosmic(tools=tools)
    if tools:
        sent = dotool(monkeypatch, b, desk, kernel)
        b.click(10, 10, modifiers=["ctrl", "shift"])
        at = {ln: t for t, ln in sent}
        assert [ln for _, ln in sent][1:] == ["keydown k:29 k:42", "click left", "keyup k:42 k:29"]
        assert at["keyup k:42 k:29"] - at["click left"] >= 0.03
        return
    b.click(10, 10, modifiers=["ctrl", "shift"])
    assert [e for e in kernel.wrote if e[0] == KEY] == [
        (KEY, 29, 1), (KEY, 42, 1), (KEY, LEFT, 1), (KEY, LEFT, 0), (KEY, 42, 0), (KEY, 29, 0)]
    assert kernel.when((KEY, LEFT, 0))[0] - kernel.when((KEY, LEFT, 1))[0] >= 0.035
    assert kernel.when((KEY, 42, 0))[0] - kernel.when((KEY, LEFT, 0))[0] >= 0.03


def test_a_modifier_that_stays_down_is_reported(kernel, cosmic):
    b, desk = cosmic()
    kernel.fail = lambda evs: OSError(errno.ENODEV, "gone") if (KEY, 29, 0) in evs else None
    with pytest.raises(BackendError, match="uinput"):
        b.click(10, 10, modifiers=["ctrl"])


def test_hold_reports_a_failed_release_uinput(kernel, cosmic):
    b, desk = cosmic()
    b.hold("ctrl+Right", 100, lambda: kernel.sleep(0.1))
    assert kernel.wrote == [(KEY, 29, 1), (KEY, 106, 1), (KEY, 106, 0), (KEY, 29, 0)]
    kernel.fail = lambda evs: OSError(errno.ENODEV, "gone") if (KEY, 106, 0) in evs else None
    with pytest.raises(BackendError, match="uinput"):
        b.hold("ctrl+Right", 100, lambda: None)
    assert b._down == ()


def test_hold_reports_a_failed_release_dotool(kernel, cosmic, monkeypatch):
    b, desk = cosmic(tools=("dotool",))
    monkeypatch.setenv("DESKTOP_COSMIC_KEYS", "dotool")

    def run(line):
        if line.startswith("keyup"):
            raise BackendError("dotool: gone")
    monkeypatch.setattr(b, "_dotool", run)
    with pytest.raises(BackendError, match="gone"):
        b.hold("Right", 100, lambda: None)
    assert b._down == ()


def test_release_all_lets_go_of_a_key_held_through_dotoold(kernel, cosmic, monkeypatch):
    b, desk = cosmic(tools=("dotool",))
    monkeypatch.setenv("DESKTOP_COSMIC_KEYS", "dotool")
    monkeypatch.setattr(b, "_dotoold_pipe", lambda: "/tmp/pipe")
    sent = []
    monkeypatch.setattr(b, "_dotool", lambda *lines: sent.extend(lines))
    b.hold("Right", 100, b.release_all)
    assert sent[:2] == ["keydown k:106", "buttonup left"]
    assert "k:106" in sent[4].split() and sent[4].startswith("keyup ")


def test_release_all_of_the_backend(kernel, cosmic):
    b, desk = cosmic(TWO)
    b.move(100, 100)
    b.button("left", True)
    b.release_all()
    assert kernel.wrote[-1] == (KEY, LEFT, 0) and not b._buttons_down


# ---------------- item 6: layouts ----------------

@pytest.mark.parametrize("config,combo", [
    (xkb("fr"), "ctrl+a"), (xkb("fr"), "ctrl+z"), (xkb("be"), "a"), (xkb("de"), "ctrl+z"), (xkb("de"), "ctrl+minus"),
    (xkb("us", "dvorak"), "ctrl+c"), (xkb("us", "colemak"), "ctrl+s"), (xkb("fr", "bepo"), "ctrl+c"),
    (xkb("us,fr"), "ctrl+a"), (xkb("us,us", ",dvorak"), "ctrl+c"), (xkb("ru"), "ctrl+c"), (xkb("xx"), "ctrl+c"),
    (xkb("cz"), "ctrl+1"), (xkb("gb"), "ctrl+at"), (xkb("tr"), "ctrl+i")], ids=short)
@pytest.mark.parametrize("mode", ["uinput", "dotool", "ydotool"])
def test_a_moved_character_is_refused(kernel, cosmic, monkeypatch, config, combo, mode):
    b, desk = cosmic(tools=(mode,), config=config)
    monkeypatch.setenv("DESKTOP_COSMIC_KEYS", mode)
    monkeypatch.setattr(b, "_dotool", lambda *a: pytest.fail("pressed"))
    monkeypatch.setattr(b, "_ydo_checked", lambda *a: pytest.fail("pressed"))
    monkeypatch.setattr(b, "_ydo_is_legacy", lambda: False)
    with pytest.raises(BackendError, match="wtype"):
        b.keys(["Return", combo])  # refused before the first one
    with pytest.raises(BackendError, match="wtype"):
        b.hold(combo, 10, lambda: pytest.fail("held"))
    assert not kernel.wrote


@pytest.mark.parametrize("config,combo,codes", [
    (None, "ctrl+a", [29, 30]), ("", "ctrl+a", [29, 30]), ("()", "ctrl+a", [29, 30]), (xkb(""), "ctrl+a", [29, 30]),
    (xkb("us,ru"), "ctrl+a", [29, 30]), (xkb("us,ru", ",phonetic"), "ctrl+comma", [29, 51]), (xkb("gb,ua"), "ctrl+z", [29, 44]),
    (xkb("ru,us"), "ctrl+v", [29, 47]), (xkb("us", "intl"), "ctrl+a", [29, 30]), (xkb("de"), "ctrl+a", [29, 30]),
    (xkb("de", "nodeadkeys"), "ctrl+c", [29, 46]), (xkb("fr"), "ctrl+c", [29, 46]),
    (xkb("fr"), "ctrl+Return", [29, 28]), (xkb("ru"), "alt+F4", [56, 62]), (xkb("fr"), "Down", [108]),
    (xkb("fr"), "space", [57]), (xkb("xx"), "ctrl+shift", [29, 42])], ids=short)
def test_what_stays_in_place_is_pressed(kernel, cosmic, config, combo, codes):
    b, desk = cosmic(config=config)
    b.keys([combo])
    assert kernel.wrote == [(KEY, c, 1) for c in codes] + [(KEY, c, 0) for c in reversed(codes)]


def test_a_layout_does_not_matter_to_wtype(kernel, cosmic, monkeypatch):
    b, desk = cosmic(tools=("wtype",), config=xkb("fr"))
    ran = []
    monkeypatch.setattr(b, "_run", lambda *cmd, **k: ran.append(cmd))
    b.keys(["ctrl+a"])
    assert ran and ran[0][:5] == ("wtype", "-M", "ctrl", "-k", "a")


def test_paste_shortcuts_are_checked_before_the_clipboard_is_touched(kernel, cosmic, monkeypatch):
    b, desk = cosmic(tools=("wl-copy", "wl-paste"), config=xkb("us", "dvorak"))
    for name in ("_clip_get", "_clip_set", "_clip_restore"):
        monkeypatch.setattr(b, name, lambda *a, **k: pytest.fail("clipboard touched"))
    monkeypatch.setattr(wl, "WlClipOwner", lambda *a: pytest.fail("clipboard touched"))
    for app in ("editor", "com.system76.CosmicTerm"):
        monkeypatch.setattr(b, "_active_app", lambda app=app: app)
        with pytest.raises(BackendError, match="wtype"):
            b.type_text("hello")
    monkeypatch.setattr(b, "_active_app", lambda: "editor")
    with pytest.raises(BackendError, match="wtype"):
        b.paste_html("<b>x</b>", "x")
    assert not kernel.wrote


def test_other_compositors_have_no_layout_check(kernel, monkeypatch, cosmic):
    b, desk = cosmic(tools=("ydotool",), config=xkb("fr"))
    b.compositor = "gnome"
    sent = []
    monkeypatch.setattr(b, "_ydo_checked", lambda *a: sent.append(a))
    monkeypatch.setattr(b, "_ydo_is_legacy", lambda: False)
    b.keys(["ctrl+a"])
    assert sent == [("key", "29:1", "30:1", "30:0", "29:0")]


# ---------------- item 7: DESKTOP_COSMIC_KEYS ----------------

@pytest.mark.parametrize("value", ["auto", "", "nonsense", " AUTO "])
@pytest.mark.parametrize("config,wtype", [(None, True), (xkb("us"), True), ("garbage", False), ("", False)])
def test_an_unknown_value_is_auto(kernel, cosmic, monkeypatch, value, config, wtype):
    b, desk = cosmic(tools=("wtype", "dotool"), config=config)
    monkeypatch.setenv("DESKTOP_COSMIC_KEYS", value)
    assert (b._use_wtype(), b._use_uinput_keys(), b._use_dotool_keys()) == (wtype, True, False)
