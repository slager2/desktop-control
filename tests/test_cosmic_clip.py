"""Fixes from the COSMIC review: the native data-control clipboard against a fake compositor with several
clients, the order of screenshot methods and the notes of launch(). No real display, clipboard or process list."""
from __future__ import annotations

import io
import os
import socket
import struct
import sys
import threading
import time

import pytest
from PIL import Image
from test_wayland import COMPOSITOR_ENV, make

from desktop_control import desktop_entry, wl_clip_owner
from desktop_control.backends import wayland as wl
from desktop_control.backends.base import SECRET_CLEARED, SECRET_HINT, BackendError
from desktop_control.wl_clip_owner import WlClipOwner
from desktop_control.wl_wire import Connection, Refused

linux = pytest.mark.skipif(sys.platform != "linux", reason="Wayland: Linux only")
EXT, WLR = "ext_data_control_manager_v1", "zwlr_data_control_manager_v1"
UTF8 = "text/plain;charset=utf-8"


@pytest.fixture(autouse=True)
def nothing_real(tmp_path, monkeypatch):
    """No session of the machine running this is reached; the clipboard helper itself may start."""
    for k in COMPOSITOR_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wl-none")
    monkeypatch.setattr(wl.shutil, "which", lambda tool: None)


def ints(*a) -> bytes:
    return struct.pack(f"={len(a)}I", *a)


class Peer:
    """One client of the fake compositor."""

    def __init__(self, comp, conn):
        self.comp, self.conn = comp, conn
        self.kinds, self.devices, self.fds = {1: ("display", 1)}, [], []
        self.sources, self.offers, self.next_offer = {}, {}, 0xff000000

    def event(self, obj, opcode, args=b"", fds=()):
        try:
            socket.send_fds(self.conn, [ints(obj, (8 + len(args)) << 16 | opcode) + args], list(fds))
        except OSError:
            pass

    def error(self, text):
        self.comp.errors.append(text)
        self.event(1, 0, ints(1, 0) + Connection.string(text))

    def show_selection(self, device):
        if not self.comp.selection:
            return self.event(device, 1, ints(0))
        offer, self.next_offer = self.next_offer, self.next_offer + 1
        peer, source = self.offers[offer] = self.comp.selection
        self.event(device, 0, ints(offer))
        for mime in peer.sources[source]:
            self.event(offer, 0, Connection.string(mime))
        self.event(device, 1, ints(offer))

    def run(self):
        buf = b""
        while True:
            try:
                data, fds, _, _ = socket.recv_fds(self.conn, 4096, 16)
            except OSError:
                break
            if not data:
                break
            self.fds += fds
            buf += data
            while len(buf) >= 8 and len(buf) >= (size := struct.unpack_from("=I", buf, 4)[0] >> 16):
                obj, word = struct.unpack_from("=II", buf)
                args, buf = buf[8:size], buf[size:]
                with self.comp.lock:
                    self.request(obj, word & 0xffff, args)
        with self.comp.lock:
            self.comp.peers.remove(self)
            if self.comp.selection and self.comp.selection[0] is self:
                self.comp.select(None)
        self.conn.close()

    def request(self, obj, op, args):
        kind, version = self.kinds.get(obj, ("?", 0))
        n = struct.unpack(f"={len(args) // 4}I", args)
        if (kind, op) == ("display", 1):
            self.kinds[n[0]] = ("registry", 1)
            for i, (name, ver) in enumerate(self.comp.globals):
                self.event(n[0], 0, ints(i) + Connection.string(name) + ints(ver))
        elif kind == "display":
            self.event(n[0], 0, ints(0))
        elif kind == "registry":
            name = self.comp.globals[n[0]][0]
            self.kinds[n[-1]] = ("manager" if "manager" in name else name, n[-2])
        elif (kind, op) == ("manager", 0):
            self.kinds[n[0]], self.sources[n[0]] = ("source", version), []
        elif (kind, op) == ("manager", 1):
            self.kinds[n[0]] = ("device", version)
            self.devices.append(n[0])
            self.show_selection(n[0])
        elif (kind, op) == ("source", 0):
            self.sources[obj].append(Connection.unpack_string(args)[0])
        elif (kind, op) == ("device", 0):
            self.comp.select((self, n[0]) if n[0] else None)
        elif obj in self.offers and op == 0:
            fd, mime = self.fds.pop(0), Connection.unpack_string(args)[0]
            self.comp.reads.append(mime)
            peer, source = self.offers[obj]
            if mime in self.comp.stuck:
                self.comp.held.append(fd)
                return
            if self.comp.selection == (peer, source):
                peer.event(source, 0, args, [fd])
            os.close(fd)
        else:
            self.error(f"bad request {kind} v{version} {op}")


class Compositor:
    """Selections move between clients as in a real one; a client that leaves takes its selection along."""

    def __init__(self, path, managers):
        self.globals = [("wl_seat", 9), *managers]
        self.lock, self.selection, self.peers = threading.RLock(), None, []
        self.errors, self.reads, self.stuck, self.held = [], [], set(), []
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(path)
        self.listener.listen(20)
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            with self.lock:
                self.peers.append(Peer(self, conn))
                threading.Thread(target=self.peers[-1].run, daemon=True).start()

    def select(self, new):
        old, self.selection = self.selection, new
        if old and old != new:
            old[0].event(old[1], 1)
        for p in self.peers:
            for d in p.devices:
                p.show_selection(d)

    def ask(self, mime) -> int:
        """Ask the owner of the selection for mime; returns the reading end."""
        r, w = os.pipe()
        with self.lock:
            peer, source = self.selection
            peer.event(source, 0, Connection.string(mime), [w])
        os.close(w)
        return r

    def close(self):
        self.listener.close()
        with self.lock:
            for p in self.peers:
                p.conn.shutdown(socket.SHUT_RDWR)
        for fd in self.held:
            os.close(fd)


def drain(fd) -> bytes:
    with os.fdopen(fd, "rb") as f:
        return f.read()


@pytest.fixture
def compositor(tmp_path, monkeypatch):
    made = []

    def start(*managers):
        monkeypatch.setenv("WAYLAND_DISPLAY", "wl-fake")
        made.append(Compositor(str(tmp_path / "wl-fake"), managers))
        return made[0]
    yield start
    for c in made:
        c.close()


# ---------------- wl_clip_owner ----------------

@linux
def test_primary_on_the_old_wlr_version_is_refused_not_empty(compositor):
    c = compositor((WLR, 1))
    for call in (wl_clip_owner.data_control_list_types, wl_clip_owner.data_control_clear):
        with pytest.raises(Refused, match="primary"):
            call(primary=True)
    with pytest.raises(Refused, match="primary"):
        wl_clip_owner.data_control_read("text/plain", primary=True)
    assert wl_clip_owner.data_control_list_types() == [] and c.errors == []  # the clipboard itself works


@linux
def test_a_slow_reader_gets_everything(compositor):
    c = compositor((EXT, 1))
    text = "y" * 400_000
    owner = WlClipOwner({"text/plain": text})
    try:
        fd, got = c.ask("text/plain"), b""
        time.sleep(2.3)  # does not read at all at first
        for _ in range(4):  # then slowly
            got += os.read(fd, 65536)
            time.sleep(0.1)
        assert len(got + drain(fd)) == len(text)
    finally:
        owner.release()


@linux
def test_many_stuck_readers_do_not_leave_a_new_one_empty(compositor):
    c = compositor((EXT, 1))
    text = "y" * 200_000
    owner = WlClipOwner({"text/plain": text})
    try:
        stuck = [c.ask("text/plain") for _ in range(20)]
        assert len(drain(c.ask("text/plain"))) == len(text) and owner.owns()
        for fd in stuck:
            os.close(fd)
    finally:
        owner.release()


@linux
def test_only_time_without_progress_counts(monkeypatch):
    monkeypatch.setattr(wl_clip_owner, "STALL_TIMEOUT", 0.4)
    c = wl_clip_owner.Client.__new__(wl_clip_owner.Client)
    c.offers, c.writers = {"a": b"z" * 600_000}, []
    r, w = os.pipe()
    c._serve("a", w)
    got = 0
    while data := os.read(r, 65536):  # 10 reads, ~1 s in all, each pause shorter than the limit
        got += len(data)
        time.sleep(0.1)
    os.close(r)
    assert got == 600_000
    r, w = os.pipe()
    c._serve("a", w)  # nobody reads: given up
    c.writers[-1].join(3)
    assert not c.writers[-1].is_alive()
    os.close(r)
