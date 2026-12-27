"""COSMIC window tracker and idle clock against a fake compositor on a private socket: what is not known must
never look like "no window" or "no human". No real display is touched."""
from __future__ import annotations

import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time

import pytest
from PIL import Image

from desktop_control import wl_cosmic, wl_idle
from desktop_control.app_rules import AppRules
from desktop_control.backends import wayland as wl
from desktop_control.backends.base import BackendError

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Wayland is Linux only")

A, B = 0xFF000001, 0xFF000002  # window handles; A is active
MINIMIZED, ACTIVATED = 1, 2


def text(t: str) -> bytes:
    b = t.encode() + b"\0"
    return struct.pack("=I", len(b)) + b + b"\0" * (-len(b) % 4)


class Client:
    """One connection as the compositor sees it."""

    def __init__(self, comp, sock):
        self.comp, self.sock, self.lock = comp, sock, threading.RLock()
        self.kinds, self.outs, self.handles = {1: "display"}, {}, {}
        self.registry = self.notif = self.idle_op = 0

    def ev(self, obj, op, args=b""):
        with self.lock:
            try:
                self.sock.sendall(struct.pack("=II", obj, (8 + len(args)) << 16 | op) + args)
            except OSError:
                pass

    def loop(self):
        buf = b""
        while True:
            try:
                data = self.sock.recv(65536)
            except OSError:
                return
            if not data:
                self.sock.close()
                return
            buf += data
            while len(buf) >= 8:
                obj, word = struct.unpack_from("=II", buf)
                if len(buf) < word >> 16:
                    break
                args, buf = buf[8:word >> 16], buf[word >> 16:]
                self.request(self.kinds.get(obj), word & 0xFFFF, args)

    def request(self, kind, op, a):
        comp = self.comp
        if kind == "display" and op == 0:
            time.sleep(comp.delay)
            if not comp.mute:
                self.ev(struct.unpack("=I", a)[0], 0, struct.pack("=I", 0))
        elif kind == "display":
            self.registry = struct.unpack("=I", a)[0]
            self.kinds[self.registry] = "registry"
            for iface, name, ver in comp.globals:
                self.announce(iface, name, ver)
        elif kind == "registry":
            name, n = struct.unpack_from("=II", a)
            iface, new = a[8:8 + n - 1].decode(), struct.unpack("=I", a[-4:])[0]
            self.kinds[new] = iface
            if iface == "wl_output":
                self.outs[name] = new
                self.ev(new, 0, struct.pack("=iiiii", *comp.pos[name], 1, 1, 0) + text("a") + text("b") + struct.pack("=i", 0))
            elif iface == "zcosmic_toplevel_manager_v1":
                self.ev(new, 0, struct.pack("=IIIII", 16, 1, 2, 3, 4))
            elif iface == "ext_foreign_toplevel_list_v1":
                self.toplevels = new
                for h in list(comp.wins):
                    self.toplevel(h)
        elif kind == "zxdg_output_manager_v1" and op == 1:
            xid, oid = struct.unpack("=II", a)
            self.ev(xid, 0, struct.pack("=ii", *comp.pos[next(g for g, o in self.outs.items() if o == oid)]))
        elif kind == "zcosmic_toplevel_info_v1" and op == 1:
            cid, h = struct.unpack("=II", a)
            self.kinds[cid], self.handles[h] = "handle", cid
            if comp.describe_after is None:
                return
            if comp.describe_after:
                threading.Timer(comp.describe_after, self.describe, (h,)).start()
            else:
                self.describe(h)
        elif kind == "ext_idle_notifier_v1":
            self.notif, self.idle_op = struct.unpack("=III", a)[0], op

    def announce(self, iface, name, ver):
        self.ev(self.registry, 0, struct.pack("=I", name) + text(iface) + struct.pack("=I", ver))

    def toplevel(self, h):
        wid, app, _, _ = self.comp.wins[h]
        self.kinds[h] = "toplevel"
        self.ev(self.toplevels, 0, struct.pack("=I", h))
        self.ev(h, 4, text(wid))
        self.ev(h, 2, text("title " + wid))
        self.ev(h, 3, text(app))
        self.ev(h, 1)

    def describe(self, h):
        """What cosmic-comp sends at its next refresh, not before a sync is answered."""
        _, _, geo, state = self.comp.wins[h]
        cid = self.handles[h]
        self.ev(cid, 8, struct.pack("=I", 0) if state is None else struct.pack("=II", 4, state))
        if geo:
            self.ev(cid, 4, struct.pack("=I", self.outs[geo[0]]))
            self.geometry(h, *geo)
        self.ev(h, 1)

    def geometry(self, h, out, x, y, w, hh):
        self.ev(self.handles[h], 9, struct.pack("=Iiiii", self.outs[out], x, y, w, hh))

    def leave(self, h, out):
        self.ev(self.handles[h], 5, struct.pack("=I", self.outs[out]))
        self.ev(h, 1)


class Compositor:
    def __init__(self, path):
        self.path, self.clients = path, []
        self.globals = [("wl_output", 1, 4), ("zxdg_output_manager_v1", 2, 3), ("ext_foreign_toplevel_list_v1", 3, 1),
                        ("zcosmic_toplevel_info_v1", 4, 3), ("zcosmic_toplevel_manager_v1", 5, 4), ("wl_seat", 6, 9),
                        ("ext_idle_notifier_v1", 7, 2)]
        self.pos = {1: (0, 0), 11: (1920, 0)}
        self.wins = {A: ("A", "org.editor", (1, 0, 0, 800, 600), ACTIVATED),
                     B: ("B", "org.secret", (1, 900, 0, 500, 500), None)}
        self.delay, self.describe_after, self.mute = 0, 0, False
        self.up()

    def up(self):
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(self.path)
        self.listener.listen(9)
        threading.Thread(target=self.accept, args=(self.listener,), daemon=True).start()

    def accept(self, listener):
        while True:
            try:
                sock, _ = listener.accept()
            except OSError:
                return
            c = Client(self, sock)
            self.clients.append(c)
            threading.Thread(target=c.loop, daemon=True).start()

    def drop(self):
        for c in self.clients:
            try:
                c.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.clients = []

    def die(self):
        os.unlink(self.path)
        self.listener.shutdown(socket.SHUT_RDWR)
        self.listener.close()
        self.drop()

    def tracked(self) -> Client:
        return [c for c in self.clients if c.handles][-1]


def until(ok, cap=3.0):
    end = time.monotonic() + cap
    while not ok():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.01)


@pytest.fixture
def comp(monkeypatch):
    d = tempfile.mkdtemp(prefix="dc-wl-")  # a short path: a socket name has a limit
    monkeypatch.setenv("XDG_RUNTIME_DIR", d)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wl-fake")
    for k in wl_env():
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "COSMIC")
    c = Compositor(os.path.join(d, "wl-fake"))
    yield c
    if os.path.exists(c.path):
        c.die()
    shutil.rmtree(d, ignore_errors=True)


def wl_env():
    return ("SWAYSOCK", "HYPRLAND_INSTANCE_SIGNATURE", "KDE_FULL_SESSION", "GNOME_DESKTOP_SESSION_ID",
            "XDG_SESSION_DESKTOP", "DESKTOP_ATSPI_COORDS")


@pytest.fixture
def be(comp, monkeypatch):
    b = wl.WaylandBackend()
    assert b.compositor == "cosmic"
    b._cosmic_tracker = wl_cosmic.CosmicTracker(conn_timeout=0.6)
    done = []
    monkeypatch.setattr(b, "monitors", lambda: [{"left": 0, "top": 0, "width": 1920, "height": 1080}] * 2)
    monkeypatch.setattr(b, "grab", lambda x, y, w, h: Image.new("RGB", (w, h), (9, 9, 9)))
    monkeypatch.setattr(b, "click", lambda *a, **k: done.append("click"))
    monkeypatch.setattr(b, "keys", lambda c: done.append("keys"))
    b.done = done
    yield b
    b._cleanup_helpers()


def ruled(b, **env):
    r = AppRules({f"DESKTOP_{k.upper()}_APPS": v for k, v in env.items()})
    r.attach(b)
    return r


def boxes(rows):
    return {w["id"]: (w["x"], w["y"], w["w"], w["h"]) for w in rows}


# ---------------- the list is live and whole, or an error ----------------

@pytest.mark.parametrize("rule", [{"deny": "org.secret"}, {"allow": "org.editor"}])
@pytest.mark.parametrize("fault", ["dead", "mute", "never described"])
def test_no_live_list_refuses_everything(comp, be, rule, fault):
    r = ruled(be, **rule)
    be.click(100, 100)
    be.keys(["a"])
    assert be.done == ["click", "keys"]
    if fault == "dead":
        comp.die()
    elif fault == "mute":
        comp.mute = True
        comp.drop()
    else:
        comp.describe_after = None
        comp.drop()
    until(lambda: be._cosmic_tracker._c is None or fault == "never described")
    time.sleep(0.05)
    for do in (be.windows, lambda: be.click(100, 100), lambda: be.keys(["a"]), lambda: r.check_path((0, 0), (5, 5)),
               lambda: be.grab(0, 0, 50, 50)):
        t = time.monotonic()
        with pytest.raises(BackendError, match="window list cannot be read"):
            do()
        assert time.monotonic() - t < 2
    assert be.done == ["click", "keys"]
    assert be._cosmic_tracker._snapshot == [] and be._cosmic_tracker._cid_map == {} or fault == "never described"


def test_dropped_connection_is_replaced_and_the_list_is_new(comp, be):
    assert boxes(be.windows())["B"] == (900, 0, 500, 500)
    comp.die()
    until(lambda: be._cosmic_tracker._c is None)
    with pytest.raises(BackendError):
        be.windows()
    comp.wins[B] = ("B", "org.secret", (1, 100, 0, 500, 500), None)
    comp.up()
    assert boxes(be.windows())["B"] == (100, 0, 500, 500)
    comp.drop()
    until(lambda: be._cosmic_tracker._c is None)
    assert len(be.windows()) == 2


def test_first_list_waits_for_a_slow_description(comp, be):
    comp.describe_after = 0.35
    assert boxes(be.windows()) == {"A": (0, 0, 800, 600), "B": (900, 0, 500, 500)}


def test_new_window_is_never_listed_half_described(comp, be):
    be.windows()
    comp.describe_after = 0.2
    comp.wins[B + 1] = ("C", "org.new", (1, 5, 5, 50, 50), None)
    c = comp.tracked()
    c.toplevel(B + 1)
    until(lambda: B + 1 in c.handles)
    assert boxes(be.windows())["C"] == (5, 5, 50, 50)


def test_unasked_compositor_is_not_taken_for_one_without_window_lists(comp, be):
    comp.die()
    with pytest.raises(BackendError):
        be.windows()  # not the AT-SPI list
    comp.up()
    assert len(be.windows()) == 2


def test_stopped_tracker_raises(comp):
    tr = wl_cosmic.CosmicTracker()
    assert len(tr.windows()) == 2
    tr.stop()
    tr.stop()
    with pytest.raises(wl_cosmic.CosmicError):
        tr.windows()


# ---------------- monitors ----------------

def test_leaving_a_monitor_drops_its_geometry(comp, be):
    comp.globals.append(("wl_output", 11, 4))
    be.windows()
    c = comp.tracked()
    c.geometry(B, 11, -1020, 0, 500, 500)  # the same place, told by the second monitor
    c.leave(B, 1)
    until(lambda: list(be._cosmic_tracker._ext[B]["geoms"]) == [c.outs[11]])
    assert boxes(be.windows())["B"] == (900, 0, 500, 500)
    c.leave(B, 11)
    until(lambda: not be._cosmic_tracker._ext[B]["geoms"])
    assert next(w for w in be.windows() if w["id"] == "B")["unplaced"]


def test_old_geometry_of_another_monitor_does_not_come_back(comp, be):
    comp.globals.append(("wl_output", 11, 4))
    be.windows()
    c = comp.tracked()
    c.geometry(B, 11, 100, 0, 500, 500)
    until(lambda: boxes(be.windows())["B"] == (2020, 0, 500, 500))
    c.leave(B, 11)
    until(lambda: not be._cosmic_tracker._ext[B]["geoms"])


@pytest.mark.parametrize("change", ["plugged", "unplugged", "moved"])
def test_monitor_changes_start_afresh(comp, be, change):
    if change == "unplugged":
        comp.globals.append(("wl_output", 11, 4))
        comp.wins[B] = ("B", "org.secret", (11, 100, 0, 500, 500), None)
    be.windows()
    c = comp.tracked()
    if change == "plugged":
        comp.globals.append(("wl_output", 11, 4))
        comp.wins[B] = ("B", "org.secret", (11, 100, 0, 500, 500), None)
        c.announce("wl_output", 11, 4)
    elif change == "unplugged":
        comp.globals.pop()
        comp.wins[B] = ("B", "org.secret", (1, 7, 0, 500, 500), None)
        c.ev(c.registry, 1, struct.pack("=I", 11))
    else:
        comp.pos[1] = (300, 0)
        xid = next(x for x, o in be._cosmic_tracker._by_xid.items() if o == c.outs[1])
        c.ev(xid, 0, struct.pack("=ii", 300, 0))
    until(lambda: comp.clients[-1] is not c and comp.clients[-1].handles)
    assert boxes(be.windows())["B"][0] == {"plugged": 2020, "unplugged": 7, "moved": 1200}[change]


# ---------------- a window whose place is not known ----------------

def lose(comp, h, state=None):
    wid, app, _, _ = comp.wins[h]
    comp.wins[h] = (wid, app, None, state)


def test_denied_window_without_geometry_may_be_anywhere(comp, be):
    lose(comp, B)
    ruled(be, deny="org.secret")
    row = next(w for w in be.windows() if w["id"] == "B")
    assert row["unplaced"] and boxes([row])["B"] == (0, 0, 1920, 1080)  # not 0x0 for whoever forgets the mark
    with pytest.raises(BackendError, match="org.secret"):
        be.click(1000, 1000)
    assert be.grab(0, 0, 50, 50).getextrema() == ((0, 0),) * 3
    be.keys(["a"])  # the allowed window is the active one
    assert be.done == ["keys"]


def test_unplaced_window_is_listed_without_monitors_too(comp, be, monkeypatch):
    lose(comp, B)
    monkeypatch.setattr(be, "monitors", lambda: (_ for _ in ()).throw(BackendError("cosmic-randr failed")))
    x, y, w, h = boxes(be.windows())["B"]
    assert x <= -100000 and y <= -100000 and x + w >= 100000 and y + h >= 100000


def test_minimized_window_without_geometry_closes_nothing(comp, be):
    lose(comp, B, MINIMIZED)
    ruled(be, deny="org.secret")
    be.click(1000, 1000)
    assert be.done == ["click"] and be.grab(0, 0, 5, 5).getpixel((0, 0)) == (9, 9, 9)


def test_allowed_window_without_geometry_opens_nothing(comp, be):
    lose(comp, A, ACTIVATED)
    ruled(be, allow="org.editor")
    for x in (10, 1000):  # nothing known there, and the closed window
        with pytest.raises(BackendError):
            be.click(x, 100)
    be.keys(["a"])
    assert be.done == ["keys"]


def test_placed_windows_are_ruled_as_before(comp, be):
    ruled(be, allow="org.editor")
    be.click(10, 10)
    with pytest.raises(BackendError, match="org.secret"):
        be.click(1000, 100)
    with pytest.raises(BackendError, match="no window"):
        be.click(1500, 900)
    assert be.done == ["click"] and not any("unplaced" in w for w in be.windows())


def test_window_list_says_the_geometry_is_unknown(comp, be, monkeypatch):
    from desktop_control import server
    lose(comp, B)
    monkeypatch.setattr(server, "backend", lambda: be)
    monkeypatch.setitem(server._state, "view", server.make_view(be.monitors()[1], server.SHOT_WIDTH, 1))
    lines = {ln.split()[0]: ln for ln in server.list_windows().splitlines()}
    assert "[geometry unknown]" in lines["B"] and "geometry unknown" not in lines["A"]
    assert "place on the screen is not known" in server.window_on_screen("B")[1]


def test_elements_of_an_unplaced_window_have_no_place():
    win = {"id": "B", "x": 0, "y": 0, "w": 1920, "h": 1080, "unplaced": True}
    assert wl._fix_items([{"name": "OK", "x": 10, "y": 5, "w": 60, "h": 24}], win) == [{"name": "OK"}]


def test_denied_buttons_of_an_unplaced_window_are_left_to_ocr(be, monkeypatch):
    monkeypatch.setattr(be, "_atspi", lambda *a, **k: {"items": [], "focus": [], "silent": False, "truncated": False})
    win = {"id": "B", "x": 0, "y": 0, "w": 1920, "h": 1080}
    assert be.deny_scan(win, ["Pay"], (5, 5))["silent"] is False
    assert be.deny_scan({**win, "unplaced": True}, ["Pay"], (5, 5))["silent"] is True


# ---------------- idle clock ----------------

def fds():
    return len(os.listdir("/proc/self/fd"))


def test_idle_v1_is_no_clock_and_doctor_says_so(comp, be, monkeypatch):
    comp.globals[-1] = ("ext_idle_notifier_v1", 7, 1)
    with pytest.raises(wl_idle.IdleUnsupported, match="v1"):
        wl_idle.WaylandIdle()
    assert be.idle_ms() is None
    n = len(comp.clients)
    assert be.idle_ms() is None and len(comp.clients) == n  # the answer will not change: not asked again
    monkeypatch.setattr(wl.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no processes in tests")))
    monkeypatch.setattr(wl.shutil, "which", lambda tool: None)
    row = next(r for r in be.doctor() if r[0] == "human detector")
    assert "video" in row[2] and "v1" in row[2]


def test_silence_after_connecting_means_the_human_is_active(comp, be):
    assert be.idle_ms() is None  # too early to tell
    until(lambda: be.idle_ms() is not None)
    assert be.idle_ms() == 0
    c = next(c for c in comp.clients if c.notif)
    c.ev(c.notif, 0)
    until(lambda: be.idle_ms() >= 200)
    c.ev(c.notif, 1)
    until(lambda: be.idle_ms() == 0)


def test_failed_idle_connection_is_tried_again_after_a_pause(comp, be, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(wl, "_idle_clock", lambda: now[0])
    tries = []

    class Real(wl_idle.WaylandIdle):
        def __init__(self, *a, **k):
            tries.append(now[0])
            super().__init__(*a, **k)
    monkeypatch.setattr(wl, "WaylandIdle", Real)
    be.idle_ms()
    first = be._idle
    comp.die()
    until(lambda: first.closed)
    for _ in range(100):
        assert be.idle_ms() is None
        now[0] += 0.5
    assert 4 <= len(tries) <= 9  # 1, 2, 4... s apart, not at every action
    comp.up()
    now[0] += 60
    be.idle_ms()
    assert be._idle is not None and not be._idle.closed


def test_dropped_idle_connections_leak_no_descriptors(comp, be):
    be.idle_ms()
    until(lambda: be._idle.notif_id)
    n = fds()
    for _ in range(8):
        old = be._idle
        comp.drop()
        until(lambda old=old: old.closed)
        be.idle_ms()
        assert be._idle is not old
    until(lambda: fds() <= n + 1)
    be._idle.stop()
    be._idle.stop()


def test_idle_without_a_runtime_dir_says_why(monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wl-fake")
    with pytest.raises(wl_idle.Refused, match="XDG_RUNTIME_DIR"):
        wl_idle.WaylandIdle()


def test_a_list_is_never_older_than_what_the_compositor_has_sent(comp, be, monkeypatch):
    """The tracker's thread may be late: windows() asks the compositor and waits until all before the answer is in."""
    assert [w["app"] for w in be.windows() if w["active"]] == ["org.editor"]
    handle = wl_cosmic.CosmicTracker._handle_events

    def late(self, c):
        time.sleep(0.05)
        handle(self, c)
    monkeypatch.setattr(wl_cosmic.CosmicTracker, "_handle_events", late)
    k = comp.tracked()
    for h, on in ((A, 0), (B, 1)):
        k.ev(k.handles[h], 8, struct.pack("=II", 4, 2) if on else struct.pack("=I", 0))
        k.ev(h, 1)
    assert [w["app"] for w in be.windows() if w["active"]] == ["org.secret"]


def test_a_connection_lost_while_asking_is_replaced(comp, be):
    be.windows()
    for _ in range(20):
        comp.drop()
        assert len(be.windows()) == 2
