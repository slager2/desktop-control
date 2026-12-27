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
        self.acceptor = threading.Thread(target=self.accept, daemon=True)
        self.acceptor.start()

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
        self.listener.shutdown(socket.SHUT_RDWR)  # wakes accept(), which would else serve the next test's socket
        self.acceptor.join(5)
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


# ---------------- the user's clipboard around a paste ----------------

def cosmic(monkeypatch, tools=()):
    """A COSMIC backend whose paste key reads the clipboard like an application."""
    b = make(monkeypatch, "cosmic")
    monkeypatch.setattr(wl, "data_control_supported", lambda *a, **k: True)
    monkeypatch.setattr(b, "_has", lambda tool: tool in tools)
    monkeypatch.setattr(b, "_run", lambda *cmd, **k: (_ for _ in ()).throw(BackendError(f"{cmd[0]}: not found")))
    monkeypatch.setattr(b, "_clip_set", lambda *a, **k: (_ for _ in ()).throw(BackendError("wl-copy: not found")))
    monkeypatch.setattr(b, "terminal_paste_combo", lambda: None)
    monkeypatch.setattr(b, "wait_after_paste", lambda cap: None)
    b.pasted = []
    monkeypatch.setattr(b, "keys", lambda combos: b.pasted.append(
        wl_clip_owner.data_control_read(UTF8) if combos == ["ctrl+v"] else combos))
    return b


def offered() -> dict:
    return {t: wl_clip_owner.data_control_read(t) for t in wl_clip_owner.data_control_list_types()}


@linux
@pytest.mark.parametrize("content", [
    {"text/plain": "старый текст"},
    {UTF8: "old", "text/html": "<b>old</b>"},
    {"image/png": b"\x89PNG\0\xff" * 50_000},
    {"text/uri-list": "file:///a%20b\r\n", "x-special/gnome-copied-files": "cut\nfile:///a%20b"},
])
def test_native_paste_brings_every_type_back_without_wl_copy(compositor, monkeypatch, content):
    c = compositor((EXT, 1))
    user = WlClipOwner(content)
    b = cosmic(monkeypatch)
    b.type_text("hi\nthere")
    user.release()
    assert b.pasted == [b"hi", ["shift+Return"], b"there"]
    want = {k: v if isinstance(v, bytes) else v.encode() for k, v in content.items()}
    got = offered()
    assert {k: got.get(k) for k in want} == want and SECRET_HINT not in got
    assert b.take_clip_note() == "" and c.errors == []


@linux
def test_the_restored_clipboard_outlives_the_process_and_ends_with_the_next_copy(compositor):
    import subprocess
    c = compositor((EXT, 1))
    code = ("from desktop_control.wl_clip_owner import WlClipOwner\n"
            "o = WlClipOwner({'text/plain': b'kept'}); assert o.keep(); print('kept')")
    started = time.monotonic()
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                         env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    assert p.communicate(timeout=20)[0].strip() == b"kept"  # returns at EOF: the helper does not hold our pipe either
    assert p.returncode == 0 and time.monotonic() - started < 10
    time.sleep(0.3)
    assert offered() == {"text/plain": b"kept"}
    helper = c.selection[0]
    new = WlClipOwner({"text/plain": "new"})
    end = time.monotonic() + 5
    while helper in c.peers and time.monotonic() < end:
        time.sleep(0.02)
    assert helper not in c.peers and offered() == {"text/plain": b"new"}
    new.release()


@linux
def test_unreadable_clipboard_refuses_before_pasting(compositor, monkeypatch):
    c = compositor((EXT, 1))
    user = WlClipOwner({"text/plain": "precious"})
    b = cosmic(monkeypatch)
    c.stuck.add("text/plain")
    with pytest.raises(BackendError, match="nothing pasted"):
        b.type_text("hi")
    c.stuck.clear()
    assert b.pasted == [] and offered() == {"text/plain": b"precious"} and user.owns()
    monkeypatch.setattr(wl_clip_owner, "MAX_READ_BYTES", 3)
    with pytest.raises(BackendError, match="nothing pasted"):
        b.type_text("hi")
    assert b.pasted == [] and user.owns()
    user.release()


@linux
def test_a_type_that_cannot_be_saved_is_named_in_the_note(compositor, monkeypatch):
    c = compositor((EXT, 1))
    user = WlClipOwner({"text/plain": "main", "text/html": "<b>main</b>"})
    b = cosmic(monkeypatch)
    c.stuck.add("text/html")
    b.type_text("hi")
    user.release()
    assert b.pasted == [b"hi"] and offered()["text/plain"] == b"main"
    assert "text/html" in b.take_clip_note()


@linux
def test_an_owner_that_gives_nothing_is_named_in_the_note(compositor, monkeypatch):
    compositor((EXT, 1))
    user = WlClipOwner({"text/plain": ""})
    b = cosmic(monkeypatch)
    b.type_text("hi")
    user.release()
    assert "restored without text/plain" in b.take_clip_note()


@linux
def test_a_secret_is_still_neither_read_nor_restored(compositor, monkeypatch):
    c = compositor((EXT, 1))
    user = WlClipOwner({"text/plain": "hunter2", SECRET_HINT: "secret"})
    b = cosmic(monkeypatch)
    b.type_text("hi")
    user.release()
    assert b.pasted == [b"hi"] and c.reads == [UTF8] and offered() == {}  # the one read is the paste itself
    assert b.take_clip_note() == SECRET_CLEARED


@linux
def test_what_the_user_copied_meanwhile_stays(compositor, monkeypatch):
    compositor((EXT, 1))
    user, new = WlClipOwner({"text/plain": "old"}), []
    b = cosmic(monkeypatch)
    monkeypatch.setattr(b, "wait_after_paste", lambda cap: new.append(WlClipOwner({"text/plain": "new"})))
    b.type_text("hi")
    assert offered() == {"text/plain": b"new"} and b.take_clip_note() == ""
    user.release()
    new[0].release()


@linux
def test_an_empty_clipboard_ends_empty(compositor, monkeypatch):
    compositor((EXT, 1))
    b = cosmic(monkeypatch)
    b.type_text("hi")
    assert b.pasted == [b"hi"] and offered() == {} and b.take_clip_note() == ""


@linux
def test_clip_write_without_wl_copy(compositor, monkeypatch):
    compositor((EXT, 1))
    b = cosmic(monkeypatch)
    b.clip_write("Привет")
    assert b.clip_read() == "Привет" and SECRET_HINT not in offered()
    b.clip_write("")
    assert b.clip_read() is None


class FakeOwner:
    """fail: the numbers of the owners (from 1) that cannot start."""
    made: list = []
    fail: tuple = ()

    def __init__(self, offers):
        self.made.append(self)
        self.offers, self.released = offers, False
        if len(self.made) in self.fail:
            raise wl.ClipOwnerError("no helper")

    def owns(self):
        return not self.released

    def keep(self):
        return True

    def release(self):
        self.released = True


def with_fake_owner(monkeypatch, fail):
    monkeypatch.setattr(FakeOwner, "made", [])
    monkeypatch.setattr(FakeOwner, "fail", fail)
    monkeypatch.setattr(wl, "WlClipOwner", FakeOwner)
    b = cosmic(monkeypatch)
    monkeypatch.setattr(b, "keys", lambda combos: None)
    monkeypatch.setattr(b, "_clip_get", lambda sel: ("text/plain", b"old"))
    return b


def test_a_failed_restore_is_said_in_the_note(monkeypatch):
    b = with_fake_owner(monkeypatch, (2,))
    b.type_text("hi")
    assert "could not be restored" in b.take_clip_note()


def test_the_clipboard_comes_back_when_the_second_chunk_cannot_be_copied(monkeypatch):
    b = with_fake_owner(monkeypatch, (2,))  # and there is no wl-copy
    with pytest.raises(BackendError, match="no helper"):
        b.type_text("one\ntwo")
    assert FakeOwner.made[-1].offers["text/plain"] == b"old" and b.take_clip_note() == ""


# ---------------- screenshots ----------------

def png(w, h) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h)).save(buf, "PNG")
    return buf.getvalue()


def shots(monkeypatch, compositor, full_ok):
    b = make(monkeypatch, compositor)
    b._mon_cache = (float("inf"), [{"left": 0, "top": 0, "width": 800, "height": 600}] * 2)
    calls = []

    def run(*cmd, **k):
        calls.append(cmd)
        if cmd[0] == "grim" and "-g" not in cmd and full_ok:
            return png(800, 600)
        raise BackendError(f"{cmd[0]}: broken")
    monkeypatch.setattr(b, "_has", lambda tool: tool == "grim")
    monkeypatch.setattr(b, "_run", run)
    monkeypatch.setattr(b, "_syspy", lambda *a, **k: calls.append(("portal",)) or {"code": 2})
    return b, calls


REGION, FULL = ("grim", "-t", "png", "-g", "5,6 70x80", "-"), ("grim", "-t", "png", "-")


@pytest.mark.parametrize("compositor", ["sway", "hyprland", "river"])
def test_a_failed_region_is_followed_by_a_full_grim_shot(monkeypatch, compositor):
    b, calls = shots(monkeypatch, compositor, True)
    assert b.grab(5, 6, 70, 80).size == (70, 80)
    assert calls == [REGION, FULL] and b._shot_method == "grim"


@pytest.mark.parametrize("compositor", ["sway", "hyprland"])
def test_the_error_names_grim_when_everything_fails(monkeypatch, compositor):
    b, calls = shots(monkeypatch, compositor, False)
    with pytest.raises(BackendError, match="grim: grim: broken.*portal"):
        b.grab(5, 6, 70, 80)
    assert calls == [REGION, FULL, ("portal",)]


def test_cosmic_does_not_repeat_the_failed_native_capture_but_tries_grim(monkeypatch):
    b, calls = shots(monkeypatch, "cosmic", True)
    b._capture_ok, b._grim_ver = True, (1, 5, 0)

    def broken(*a, **k):
        calls.append(("native",))
        raise wl.wl_capture.CaptureError("broken")
    monkeypatch.setattr(wl.wl_capture, "capture_region", broken)
    monkeypatch.setattr(wl.wl_capture, "capture_screen", broken)
    assert b.grab(5, 6, 70, 80).size == (70, 80)
    assert calls == [("native",), FULL]


# ---------------- launch ----------------

@pytest.mark.parametrize("procs,definite", [
    ([("chrome", "/opt/google/chrome/chrome")], True),
    ([], False),
    ([("vivaldi-bin", "/opt/vivaldi/vivaldi-bin")], False),  # not recognised: the general note must stay
])
def test_a_chromium_app_always_gets_a_restart_note(monkeypatch, tmp_path, procs, definite):
    (tmp_path / "google-chrome.desktop").write_text("[Desktop Entry]\nExec=/usr/bin/google-chrome-stable %U\n")
    monkeypatch.setattr(desktop_entry, "APP_DIRS", [str(tmp_path)])
    b = make(monkeypatch, "sway")
    monkeypatch.setattr(b, "_spawn", lambda *cmd, env=None: None)
    monkeypatch.setattr(wl, "_procs", lambda: procs)
    note = b.launch("google-chrome")
    assert (wl.RESTART_NOTE in note) is definite
    assert ("if it was already running, close and restart it" in note) is not definite
    assert "running" not in b.launch("google-chrome", accessibility=False)
