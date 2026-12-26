"""The virtual mouse (wl_pointer.py) against a small fake compositor, and how WaylandBackend uses it.
The real thing is in test_wayland_live.py."""
from __future__ import annotations

import socket
import struct
import sys
import threading
import time

import pytest
from test_wayland import make, no_real_processes  # noqa: F401  (autouse fixture)

from desktop_control import wl_pointer
from desktop_control.backends import wayland as wl
from desktop_control.backends.base import BackendError
from desktop_control.wl_pointer import MANAGER, PointerError, Unsupported, VirtualPointer

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Wayland: Linux only")
MOVE, BUTTON, FRAME, SOURCE, DISCRETE = 1, 2, 4, 5, 7
LEFT = 0x110


def pad(s: str) -> bytes:
    b = s.encode() + b"\0"
    return struct.pack("=I", len(b)) + b + b"\0" * (-len(b) % 4)


class Compositor:
    """Remembers what the virtual pointer was told: (opcode, arguments without the time)."""

    def __init__(self, path, *extra):
        self.globals = ["wl_seat", *extra]
        self.kinds, self.got, self.clients = {}, [], 0
        self.mute = self.refuse = self.closed = False
        self.lsock = socket.socket(socket.AF_UNIX)
        self.lsock.bind(path)
        self.lsock.listen(4)
        threading.Thread(target=self.run, daemon=True).start()

    def event(self, obj, opcode, args=b""):
        self.conn.sendall(struct.pack("=II", obj, (8 + len(args)) << 16 | opcode) + args)

    def run(self):
        while True:
            self.conn, _ = self.lsock.accept()
            self.clients += 1
            self.kinds, buf, self.closed = {1: "display"}, b"", False
            while data := self.conn.recv(4096):
                buf += data
                while len(buf) >= 8 and len(buf) >= (size := struct.unpack_from("=II", buf)[1] >> 16):
                    obj, word = struct.unpack_from("=II", buf)
                    self.request(self.kinds[obj], word & 0xffff, buf[8:size])
                    buf = buf[size:]
            self.closed = True

    def request(self, kind, op, args):
        if kind == "display":
            new = struct.unpack("=I", args)[0]
            if op == 1:
                self.kinds[new] = "registry"
                for i, g in enumerate(self.globals):
                    self.event(new, 0, struct.pack("=I", i + 10) + pad(g) + struct.pack("=I", 1))
            elif self.refuse:
                self.event(1, 0, struct.pack("=II", 3, 0) + pad("bad axis"))
            elif not self.mute:
                self.event(new, 0, struct.pack("=I", 0))
        elif kind == "registry":
            self.kinds[struct.unpack("=I", args[-4:])[0]] = self.globals[struct.unpack_from("=I", args)[0] - 10]
        elif kind == MANAGER:
            seat, new = struct.unpack("=II", args)
            assert op == 0 and self.kinds[seat] == "wl_seat"
            self.kinds[new] = "pointer"
        else:
            assert kind == "pointer"
            form = {MOVE: "=IIIII", BUTTON: "=III", FRAME: "=", SOURCE: "=I", DISCRETE: "=IIii"}[op]
            v = struct.unpack(form, args)
            self.got.append((op, *(v if op == SOURCE else v[1:])))


@pytest.fixture
def compositor(tmp_path, monkeypatch, no_real_processes):  # noqa: F811
    def start(*extra):
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
        monkeypatch.setenv("WAYLAND_DISPLAY", "wl-fake")
        monkeypatch.setattr(wl, "VirtualPointer", VirtualPointer)
        monkeypatch.setattr(wl_pointer, "TIMEOUT", 0.3)
        return Compositor(str(tmp_path / "wl-fake"), *extra)
    return start


def sway(monkeypatch, compositor="sway"):
    b = make(monkeypatch, compositor)
    b._mon_cache = (float("inf"), wl.bbox([{"left": -100, "top": 0, "width": 100, "height": 50},
                                           {"left": 0, "top": 0, "width": 1000, "height": 500}]))
    monkeypatch.setattr(b, "_run", lambda *cmd, **k: pytest.fail(f"process started: {cmd}"))
    return b


# ---------------- the protocol ----------------

def test_move_button_and_scroll_are_sent_as_the_protocol_says(compositor):
    c = compositor(MANAGER)
    p = VirtualPointer()
    p.move(30, 40, 1920, 1080)
    p.move(-5, 5000, 1920, 1080)  # clamped to the last pixel
    p.button("left", True)
    p.button("left", False)
    p.scroll("up", 1)
    p.scroll("right", 2)
    right = [(SOURCE, 0), (DISCRETE, 1, 15 * 256, 1), (FRAME,)]
    assert c.got == [(MOVE, 30, 40, 1920, 1080), (FRAME,), (MOVE, 0, 1079, 1920, 1080), (FRAME,),
                     (BUTTON, LEFT, 1), (FRAME,), (BUTTON, LEFT, 0), (FRAME,),
                     (SOURCE, 0), (DISCRETE, 0, -15 * 256, -1), (FRAME,), *right, *right]


def test_a_compositor_without_the_protocol(compositor):
    compositor("zwlr_data_control_manager_v1")
    with pytest.raises(Unsupported):
        VirtualPointer()


def test_no_compositor(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wl-none")
    with pytest.raises(PointerError, match="cannot talk"):
        VirtualPointer()


@pytest.mark.parametrize("fault,why", [("mute", "did not confirm"), ("refuse", "bad axis")])
def test_an_unconfirmed_action_is_an_error_and_releases_the_button(compositor, fault, why):
    c = compositor(MANAGER)
    p = VirtualPointer()
    p.button("left", True)
    setattr(c, fault, True)
    with pytest.raises(PointerError, match=why):
        p.move(5, 5, 100, 100)
    assert p.closed
    end = time.monotonic() + 2
    while not c.closed and time.monotonic() < end:
        time.sleep(0.01)
    assert c.closed and (BUTTON, LEFT, 0) in c.got


def test_release_waits_for_the_compositor_and_can_be_repeated(compositor):
    c = compositor(MANAGER)
    p = VirtualPointer()
    p.button("left", True)
    p.release()
    assert (BUTTON, LEFT, 0) in c.got  # already handled, not only sent
    p.release()
    with pytest.raises(PointerError):
        p.button("left", True)


def test_release_from_a_signal_handler_in_mid_action_does_not_hang(compositor):
    c = compositor(MANAGER)
    p = VirtualPointer()
    p.button("left", True)
    with p._lock:  # what an interrupted action holds
        t = time.monotonic()
        p.release()
    assert time.monotonic() - t < 1
    assert (BUTTON, LEFT, 0) in c.got


# ---------------- the backend ----------------

def test_sway_uses_it_for_everything_in_layout_coordinates(compositor, monkeypatch):
    c = compositor(MANAGER)
    b = sway(monkeypatch)
    monkeypatch.setattr(b, "_has", lambda tool: tool == "dotool")  # not needed, not used
    monkeypatch.setattr(b, "_dotool", lambda *a: pytest.fail("dotool used"))
    b.click(10, 20, clicks=2)
    b.scroll(10, 20, "down", 1)
    at = [(MOVE, 110, 20, 1100, 500), (FRAME,)]  # the layout starts at -100
    press = [(BUTTON, LEFT, 1), (FRAME,), (BUTTON, LEFT, 0), (FRAME,)]
    assert c.got == at + press + press + at + [(SOURCE, 0), (DISCRETE, 0, 15 * 256, 1), (FRAME,)]
    assert b.cursor() == (10, 20) and c.clients == 1


def test_the_registry_decides_not_the_name(compositor, monkeypatch):
    c = compositor(MANAGER)
    sway(monkeypatch, "river").move(0, 0)
    assert c.got[0] == (MOVE, 100, 0, 1100, 500)


@pytest.mark.parametrize("name", ["kde", "gnome", "hyprland"])
def test_other_desktops_are_not_asked(monkeypatch, name):
    b = make(monkeypatch, name)
    monkeypatch.setattr(wl, "VirtualPointer", lambda: pytest.fail("asked"))
    assert b._vptr() is None


def test_unsupported_is_an_error_that_names_the_protocol_and_is_asked_once(compositor, monkeypatch):
    c = compositor()
    b = sway(monkeypatch)
    for act in (lambda: b.scroll(5, 5, "down", 3), lambda: b.button("left", True)):
        with pytest.raises(BackendError, match=f"{MANAGER}; nothing was pressed"):
            act()
    assert c.clients == 1
    assert dict((n, (ok, d)) for n, ok, d in b._doctor_mouse(False, False, "", False))["drag, scroll"][0] is False


def test_failure_in_mid_drag_is_an_error_and_the_next_action_reconnects(compositor, monkeypatch):
    c = compositor(MANAGER)
    b = sway(monkeypatch)
    b.button("left", True)
    c.mute = True
    with pytest.raises(BackendError, match="did not confirm"):
        b.move(5, 5)
    c.mute = False
    b.move(6, 6)
    assert c.clients == 2


def test_release_all_releases_the_held_button(compositor, monkeypatch):
    c = compositor(MANAGER)
    b = sway(monkeypatch)
    monkeypatch.setattr(b, "_run", lambda *cmd, **k: b"")
    b.button("left", True)
    b.release_all()
    assert (BUTTON, LEFT, 0) in c.got
