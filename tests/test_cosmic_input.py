"""The COSMIC pointer and keyboard: what a (fake) kernel gets from uinput.py and wayland.py, as decoded
events, and where a (fake) cosmic-comp puts the cursor. No real device, display or clipboard."""
from __future__ import annotations

import errno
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
