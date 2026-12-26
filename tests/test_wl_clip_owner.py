"""The Wayland clipboard helper (wl_clip_owner.py) against a small fake compositor, and the order of
WaylandBackend.paste_html around it. The real thing is in test_wl_clip_owner_live.py."""
from __future__ import annotations

import os
import socket
import struct
import sys
import threading
import time

import pytest
from test_clipboard_secret import WlClip, wl_backend

from desktop_control.backends import wayland as wl
from desktop_control.backends.base import SECRET_CLEARED, SECRET_HINT, BackendError
from desktop_control.clip_owner import ClipOwnerError
from desktop_control.wl_clip_owner import UNSUPPORTED, WlClipOwner

T = "<table><tr><td>Имя</td></tr></table>"
OFFERS = {"text/html": T, "text/plain;charset=utf-8": "Имя", "UTF8_STRING": "Имя", SECRET_HINT: "secret"}
EXT, WLR = "ext_data_control_manager_v1", "zwlr_data_control_manager_v1"
linux = pytest.mark.skipif(sys.platform != "linux", reason="Wayland: Linux only")


def pad(s: str) -> bytes:
    b = s.encode() + b"\0"
    return struct.pack("=I", len(b)) + b + b"\0" * (-len(b) % 4)


class Compositor:
    """One client. Checks object ids and opcodes, remembers what was bound and offered."""

    def __init__(self, path, managers):
        self.globals = ["wl_compositor", "wl_seat", *managers]
        self.kinds, self.bound, self.mimes, self.errors = {1: "display"}, [], [], []
        self.source = None
        self.mute = self.closed = False
        self.lsock = socket.socket(socket.AF_UNIX)
        self.lsock.bind(path)
        self.lsock.listen(1)
        threading.Thread(target=self.run, daemon=True).start()

    def event(self, obj, opcode, args=b"", fds=()):
        socket.send_fds(self.conn, [struct.pack("=II", obj, (8 + len(args)) << 16 | opcode) + args], list(fds))

    def run(self):
        self.conn, _ = self.lsock.accept()
        buf = b""
        while data := self.conn.recv(4096):
            buf += data
            while len(buf) >= 8 and len(buf) >= (size := struct.unpack_from("=II", buf)[1] >> 16):
                obj, word = struct.unpack_from("=II", buf)
                self.request(self.kinds.get(obj), obj, word & 0xffff, buf[8:size])
                buf = buf[size:]
        self.closed = True

    def request(self, kind, obj, op, args):
        ints = struct.unpack(f"={len(args) // 4}I", args)
        if (kind, op) == ("display", 1):
            self.kinds[ints[0]] = "registry"
            for i, g in enumerate(self.globals):
                self.event(ints[0], 0, struct.pack("=I", i + 10) + pad(g) + struct.pack("=I", 1))
        elif (kind, op) == ("display", 0):
            if not self.mute:
                self.event(ints[0], 0, struct.pack("=I", 0))
        elif (kind, op) == ("registry", 0):
            n = ints[1]
            name = args[8:8 + n - 1].decode()
            assert name == self.globals[ints[0] - 10]
            self.bound.append(name)
            self.kinds[ints[-1]] = "manager" if name in (EXT, WLR) else name
        elif (kind, op) == ("manager", 1):
            assert self.kinds[ints[1]] == "wl_seat"
            self.kinds[ints[0]] = "device"
        elif (kind, op) == ("manager", 0):
            self.kinds[ints[0]] = "source"
        elif (kind, op) == ("source", 0):
            self.mimes.append(args[4:4 + ints[0] - 1].decode())
        elif (kind, op) == ("device", 0):
            assert self.kinds[ints[0]] == "source"
            self.source = ints[0]
            # what a real one sends: an offer (an id of the server's), then the selection
            self.event(obj, 0, struct.pack("=I", 0xff000000))
            for m in self.mimes:
                self.event(0xff000000, 0, pad(m))
            self.event(obj, 1, struct.pack("=I", 0xff000000))
        else:
            self.errors.append((kind, op))

    def ask(self, mime) -> int:
        r, w = os.pipe2(os.O_NONBLOCK)
        self.event(self.source, 0, pad(mime), [w])
        os.close(w)
        os.set_blocking(r, True)
        return r

    def paste(self, mime) -> bytes:
        with os.fdopen(self.ask(mime), "rb") as f:
            return f.read()


@pytest.fixture
def compositor(tmp_path, monkeypatch):
    def start(*managers):
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
        monkeypatch.setenv("WAYLAND_DISPLAY", "wl-fake")
        return Compositor(str(tmp_path / "wl-fake"), managers)
    return start


def gone(owner, within=3.0):
    end = time.monotonic() + within
    while owner.proc.poll() is None and time.monotonic() < end:
        time.sleep(0.02)
    return owner.proc.poll() is not None


@linux
@pytest.mark.parametrize("managers,used", [((EXT,), EXT), ((WLR,), WLR), ((WLR, EXT), EXT)])
def test_all_types_are_served_through_the_protocol_the_compositor_lists(compositor, managers, used):
    c = compositor(*managers)
    o = WlClipOwner(OFFERS)
    try:
        assert c.bound == ["wl_seat", used] and c.mimes == list(OFFERS) and c.errors == []
        assert {m: c.paste(m).decode() for m in OFFERS} == OFFERS
        assert o.owns()
    finally:
        o.release()
    assert o.proc.poll() is not None


@linux
def test_a_stuck_reader_does_not_block_the_others(compositor):
    big = "я" * 500_000
    c = compositor(EXT)
    o = WlClipOwner({"text/html": big, "UTF8_STRING": "ok"})
    try:
        stuck = c.ask("text/html")
        assert c.paste("UTF8_STRING") == b"ok" and c.paste("text/html") == big.encode() and o.owns()
        os.close(stuck)
    finally:
        o.release()


@linux
def test_neither_protocol_is_reported_as_unsupported(compositor):
    compositor()
    with pytest.raises(ClipOwnerError, match=UNSUPPORTED):
        WlClipOwner(OFFERS)


@linux
def test_someone_else_copied(compositor):
    c = compositor(EXT)
    o = WlClipOwner(OFFERS)
    c.event(c.source, 1)
    assert not o.owns() and gone(o)  # at once: the cancelled event comes before the round trip's answer
    o.release()


@linux
def test_dead_helper_silent_or_missing_compositor(compositor, monkeypatch):
    c = compositor(EXT)
    o = WlClipOwner(OFFERS)
    o.proc.kill()
    o.proc.wait()
    assert not o.owns()
    o.release()
    monkeypatch.setenv("WAYLAND_DISPLAY", "wl-none")
    with pytest.raises(ClipOwnerError, match="cannot talk to the compositor"):
        WlClipOwner(OFFERS)
    assert c.errors == []


@linux
def test_a_compositor_that_does_not_answer_is_a_timeout(compositor):
    c = compositor(EXT)
    c.mute = True
    with pytest.raises(ClipOwnerError, match="did not answer in time"):
        WlClipOwner(OFFERS, timeout=0.7)


# ---------------- the backend around it ----------------

class Owner:
    """Stands in for WlClipOwner: takes the fake clipboard."""

    def __init__(self, clip, owned=True):
        self.clip, self.owned, self.released = clip, owned, 0

    def __call__(self, offers):
        self.offers = offers
        self.clip.sel = {k: v.encode() for k, v in offers.items()}
        return self

    def owns(self):
        return self.owned and "text/html" in self.clip.sel

    def release(self):
        self.released += 1


def paste(monkeypatch, sel, owner_kw=None, confirm=lambda: None):
    clip = WlClip(sel)
    b = wl_backend(monkeypatch, clip)
    owner, pressed = Owner(clip, **(owner_kw or {})), []
    monkeypatch.setattr(wl, "WlClipOwner", owner)
    monkeypatch.setattr(b, "_active_app", lambda: "org.kde.kate")
    monkeypatch.setattr(b, "keys", lambda combos: pressed.append((combos, dict(clip.sel))))
    try:
        note = b.paste_html(T, "Имя", confirm)
    except BackendError as e:
        note = e
    return b, clip, owner, pressed, note


def test_both_types_at_once_then_the_old_clipboard(monkeypatch):
    _, clip, owner, pressed, note = paste(monkeypatch, {"text/plain": b"old"})
    assert owner.offers == OFFERS and owner.released == 1
    assert pressed == [(["ctrl+v"], {k: v.encode() for k, v in OFFERS.items()})]
    assert clip.sel == {"text/plain": b"old"} and note == ""


def test_a_secret_is_neither_read_nor_restored(monkeypatch):
    b, clip, _, pressed, _ = paste(monkeypatch, {SECRET_HINT: b"secret", "text/plain": b"pw"})
    assert pressed and clip.read == [] and clip.sel == {} and b.take_clip_note() == SECRET_CLEARED


def test_lost_clipboard_presses_nothing_and_is_left_alone(monkeypatch):
    _, clip, owner, pressed, note = paste(monkeypatch, {"text/plain": b"old"}, {"owned": False})
    assert pressed == [] and isinstance(note, BackendError) and "nothing pasted" in str(note)
    assert clip.copies == [] and clip.cleared == 0 and owner.released == 1


def test_unconfirmed_focus_presses_nothing_and_restores(monkeypatch):
    def no():
        raise BackendError("focus moved")
    _, clip, owner, pressed, note = paste(monkeypatch, {"text/plain": b"old"}, confirm=no)
    assert pressed == [] and str(note) == "focus moved" and clip.sel == {"text/plain": b"old"} and owner.released == 1


@pytest.mark.parametrize("why,shown", [(UNSUPPORTED, False), ("the clipboard helper did not answer in time", True)])
def test_without_the_helper_wl_copy_pastes_and_warns(monkeypatch, why, shown):
    clip = WlClip({"text/plain": b"old"})
    b = wl_backend(monkeypatch, clip)
    pressed = []

    def fail(offers):
        raise ClipOwnerError(why)
    monkeypatch.setattr(wl, "WlClipOwner", fail)
    monkeypatch.setattr(b, "_active_app", lambda: "org.kde.kate")
    monkeypatch.setattr(b, "keys", lambda combos: pressed.append(dict(clip.sel)))
    note = b.paste_html(T, "Имя", lambda: None)
    assert pressed == [{"text/html": T.encode()}] and clip.sel == {"text/plain": b"old"}
    assert "without a plain-text form" in note and (why in note) is shown
