"""wl_capture and WaylandBackend against a fake Wayland compositor on a private socket, and the
cosmic-randr parsers. No real display: the compositor here is a thread of the test."""
from __future__ import annotations

import os
import random
import shutil
import socket
import struct
import sys
import tempfile
import threading
import traceback

import pytest

from desktop_control import wl_capture as cap
from desktop_control import wl_cosmic
from desktop_control.backends import wayland as wl

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="the fake compositor needs memfd and SCM_RIGHTS")

GLOBALS = {"wl_shm": (1, 1), "wl_seat": (2, 9), cap.XDG_OUTPUT_MGR: (3, 3), cap.SRC_MANAGER: (4, 1), cap.CAP_MANAGER: (5, 1)}


def _st(s: str) -> bytes:
    b = s.encode() + b"\0"
    return struct.pack("=I", len(b)) + b + b"\0" * (-len(b) % 4)


def surface_to_buffer(t: int, sx: int, sy: int, w: int, h: int) -> tuple[int, int]:
    """Upright pixel (sx, sy) of a w x h picture -> buffer pixel, written from the wl_output.transform
    definitions (as in weston), not from the code under test."""
    return [(sx, sy), (sy, w - 1 - sx), (w - 1 - sx, h - 1 - sy), (h - 1 - sy, sx),
            (w - 1 - sx, sy), (sy, sx), (sx, h - 1 - sy), (h - 1 - sy, w - 1 - sx)][t]


def output(left, top, uw, uh, transform=0, *, logical=None, scale=1, color=None, mode_size=None) -> dict:
    """One output: an upright picture of uw x uh pixels at a logical position."""
    bw, bh = (uh, uw) if transform & 1 else (uw, uh)
    lw, lh = logical or (uw, uh)
    pix = bytes(color * (uw * uh)) if color else random.Random(uw * 31 + transform).randbytes(uw * uh * 3)
    return {"left": left, "top": top, "lw": lw, "lh": lh, "bw": bw, "bh": bh, "transform": transform,
            "scale": scale, "pix": pix, "mode_size": mode_size}


class FakeCompositor:
    """fault: fail / fail-second (frame.failed), no-ready, no-constraints, stopped.
    cursor: (output, (x, y)) in buffer pixels. missing: globals that are not advertised."""

    def __init__(self, path):
        self.outs, self.fault, self.cursor, self.missing = [], None, None, set()
        self.errors: list[str] = []
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.bind(path)
        self.sock.listen(8)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()

    def _serve(self, conn):
        objs, buf, fds = {1: ("display", None)}, b"", []
        try:
            while True:
                data, got, _, _ = socket.recv_fds(conn, 65536, 16)
                if not data:
                    return
                fds += got
                buf += data
                while len(buf) >= 8:
                    obj, word = struct.unpack_from("=II", buf)
                    if len(buf) < word >> 16:
                        break
                    args, buf = buf[8:word >> 16], buf[word >> 16:]
                    self._request(conn, objs, fds, obj, word & 0xFFFF, args)
        except OSError:
            pass
        except Exception:
            self.errors.append(traceback.format_exc())
        finally:
            for fd in fds + [d[0] for kind, d in objs.values() if kind == "pool"]:
                os.close(fd)
            conn.close()

    def _request(self, conn, objs, fds, obj, op, args):
        def ev(o, code, payload=b""):
            conn.sendall(struct.pack("=II", o, (8 + len(payload)) << 16 | code) + payload)

        def ints(fmt):
            return struct.unpack("=" + fmt, args)

        kind, d = objs[obj]
        req = (kind, op)
        if req == ("display", 0):
            ev(ints("I")[0], 0, struct.pack("=I", 0))
        elif req == ("display", 1):
            reg, = ints("I")
            objs[reg] = ("registry", None)
            for name, (gid, ver) in GLOBALS.items():
                if name not in self.missing:
                    ev(reg, 0, struct.pack("=I", gid) + _st(name) + struct.pack("=I", ver))
            for i in range(len(self.outs)):
                ev(reg, 0, struct.pack("=I", 10 + i) + _st("wl_output") + struct.pack("=I", 4))
        elif req == ("registry", 0):
            gid, n = struct.unpack_from("=II", args)
            new = struct.unpack("=I", args[-4:])[0]
            if gid < 10:
                objs[new] = (args[8:8 + n - 1].decode(), None)
                return
            x = self.outs[gid - 10]
            objs[new] = ("wl_output", x)
            ev(new, 0, struct.pack("=iiiii", x["left"], x["top"], 300, 200, 0) + _st("Mk") + _st("Model X")
               + struct.pack("=i", x["transform"]))
            ev(new, 1, struct.pack("=Iiii", 1, *(x["mode_size"] or (x["bw"], x["bh"])), 60000))
            ev(new, 1, struct.pack("=Iiii", 2, 7, 5, 60000))  # a preferred mode that is not the current one
            ev(new, 3, struct.pack("=i", x["scale"]))
            ev(new, 2)
        elif req == (cap.XDG_OUTPUT_MGR, 1):
            new, out = ints("II")
            x = objs[out][1]
            objs[new] = ("xdg_output", x)
            ev(new, 0, struct.pack("=ii", x["left"], x["top"]))
            ev(new, 1, struct.pack("=ii", x["lw"], x["lh"]))
        elif req == (cap.SRC_MANAGER, 0):
            new, out = ints("II")
            objs[new] = ("source", objs[out][1])
        elif req == (cap.CAP_MANAGER, 0):
            new, src, options = ints("III")
            assert objs[src][0] == "source" and options == 0
            x = objs[src][1]
            objs[new] = ("session", x)
            if self.fault == "stopped":
                ev(new, 5)
            elif self.fault != "no-constraints":
                ev(new, 1, struct.pack("=I", cap.WL_SHM_XRGB8888))
                ev(new, 0, struct.pack("=II", x["bw"], x["bh"]))
                ev(new, 4)
        elif req == (cap.CAP_MANAGER, 1):
            new, src, ptr = ints("III")
            assert objs[src][0] == "source" and objs[ptr][0] == "pointer"
            objs[new] = ("cursor_session", None)
            if self.cursor and self.cursor[0] is objs[src][1]:
                ev(new, 0)
                ev(new, 2, struct.pack("=ii", *self.cursor[1]))
        elif req == ("wl_seat", 0):
            objs[ints("I")[0]] = ("pointer", None)
        elif req == ("wl_shm", 0):
            new, size = ints("Ii")
            objs[new] = ("pool", (fds.pop(0), size))
        elif req == ("pool", 0):
            new, off, w, h, stride, fmt = ints("IiiiiI")
            assert off == 0 and stride == w * 4 and stride * h <= d[1] and fmt == cap.WL_SHM_XRGB8888
            objs[new] = ("buffer", (d[0], w, h))
        elif req == ("pool", 1):
            os.close(d[0])
            del objs[obj]
        elif req == ("session", 0):
            objs[ints("I")[0]] = ("frame", {"out": d})
        elif req == ("frame", 1):
            d["buffer"] = objs[ints("I")[0]][1]
        elif req == ("frame", 2):
            assert ints("iiii") == (0, 0, d["out"]["bw"], d["out"]["bh"])
        elif req == ("frame", 3):
            x = d["out"]
            if self.fault == "fail" or (self.fault == "fail-second" and x is self.outs[1]):
                ev(obj, 4, struct.pack("=I", 1))
                return
            fd, bw, bh = d["buffer"]
            assert (bw, bh) == (x["bw"], x["bh"])
            uw, uh = (bh, bw) if x["transform"] & 1 else (bw, bh)
            raw = bytearray(bw * bh * 4)
            for sy in range(uh):
                for sx in range(uw):
                    bx, by = surface_to_buffer(x["transform"], sx, sy, uw, uh)
                    r, g, b = x["pix"][(sy * uw + sx) * 3:(sy * uw + sx) * 3 + 3]
                    raw[(by * bw + bx) * 4:(by * bw + bx) * 4 + 4] = bytes((b, g, r, 7))
            os.pwrite(fd, raw, 0)
            ev(obj, 0, struct.pack("=I", x["transform"]))
            if self.fault != "no-ready":
                ev(obj, 3)
        elif req in (("frame", 0), ("buffer", 0), ("session", 1), ("source", 0)):
            del objs[obj]
        else:
            raise AssertionError(f"unexpected request {req}")


@pytest.fixture
def wayland_socket(monkeypatch):
    """A private socket path (short: sun_path holds 108 bytes); nothing listens there yet."""
    d = tempfile.mkdtemp(prefix="dc-wl-")
    path = os.path.join(d, "s")
    monkeypatch.setenv("WAYLAND_DISPLAY", path)
    monkeypatch.setattr(cap, "_buf_sizes", {})
    yield path
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def comp(wayland_socket):
    c = FakeCompositor(wayland_socket)
    yield c
    c.close()
    assert c.errors == []


# ---------------- frames ----------------

@linux_only
@pytest.mark.parametrize("transform", range(8))
def test_capture_undoes_every_transform(comp, transform):
    comp.outs = [output(-5, 3, 13, 7, transform)]
    img = cap.capture_screen()
    assert img.size == (13, 7) and img.tobytes() == comp.outs[0]["pix"]


@linux_only
def test_monitors_are_pasted_at_their_own_offsets(comp):
    a, b = output(0, 0, 20, 10), output(-9, -4, 9, 14, 3)
    comp.outs = [a, b]
    img = cap.capture_screen()
    assert img.size == (29, 14)
    assert img.crop((9, 4, 29, 14)).tobytes() == a["pix"]
    assert img.crop((0, 0, 9, 14)).tobytes() == b["pix"]
    assert cap.capture_region(-3, 1, 8, 5).tobytes() == img.crop((6, 5, 14, 10)).tobytes()


@linux_only
@pytest.mark.parametrize("fault,message", [
    ("fail", "frame capture failed"), ("fail-second", "frame capture failed"),
    ("no-ready", "timed out"),
    ("no-constraints", "timed out"), ("stopped", "stopped"),
])
def test_a_frame_that_never_arrived_is_an_error(comp, fault, message):
    comp.outs, comp.fault = [output(0, 0, 8, 8), output(8, 0, 8, 8)], fault
    with pytest.raises(cap.CaptureError, match=message):
        cap.capture_region(None, None, None, None, timeout=0.4)


# ---------------- cursor ----------------

@linux_only
@pytest.mark.parametrize("transform", range(8))
def test_cursor_maps_back_through_every_transform(comp, transform):
    comp.outs = [output(-50, 0, 10, 10), output(100, 50, 13, 7, transform)]
    for sx, sy in ((0, 0), (12, 0), (0, 6), (12, 6), (4, 2)):
        comp.cursor = (comp.outs[1], surface_to_buffer(transform, sx, sy, 13, 7))
        assert cap.cursor_position() == (100 + sx, 50 + sy)


@linux_only
def test_cursor_outside_every_output_is_none(comp):
    comp.outs = [output(0, 0, 10, 10)]
    assert cap.cursor_position() is None


# ---------------- a region no monitor shows ----------------

@linux_only
def test_region_outside_every_output_is_an_error_not_black(comp):
    comp.outs = [output(0, 0, 40, 20, color=(200, 0, 0)), output(40, 0, 40, 20, color=(0, 200, 0))]
    assert cap.capture_region(40, 0, 40, 20).getcolors() == [(800, (0, 200, 0))]
    comp.outs.pop()  # the second monitor was unplugged
    with pytest.raises(cap.CaptureError, match="outside every monitor"):
        cap.capture_region(40, 0, 40, 20)
    # a partly missing area keeps its size, and what no monitor shows is black
    assert sorted(cap.capture_region(30, 0, 20, 20).getcolors()) == [(200, (0, 0, 0)), (200, (200, 0, 0))]


# ---------------- is the protocol there? ----------------

@pytest.fixture
def cosmic(monkeypatch):
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "COSMIC")
    monkeypatch.setattr(wl.WaylandBackend, "_has", staticmethod(lambda tool: False))
    return wl.WaylandBackend()


@linux_only
def test_supported_tells_missing_from_unreachable(wayland_socket):
    assert cap.supported() is None  # nothing listens
    silent = socket.socket(socket.AF_UNIX)
    silent.bind(wayland_socket)
    silent.listen(1)
    assert cap.supported(timeout=0.1) is None  # connected, no answer
    silent.close()
    os.unlink(wayland_socket)
    comp = FakeCompositor(wayland_socket)
    comp.outs = [output(0, 0, 8, 8)]
    assert cap.supported() is True
    comp.missing = {cap.CAP_MANAGER}
    assert cap.supported() is False
    comp.close()


@linux_only
def test_backend_finds_capture_and_the_real_cursor_after_a_failed_start(wayland_socket, cosmic):
    assert not cosmic._has_ext_capture() and not cosmic.cursor_is_real
    assert cosmic._shot_methods() == ["portal"]
    cosmic._shot_method = "portal"  # what a screenshot taken meanwhile leaves behind
    cosmic._capture_retry = 1e-9  # the pause after the failure is over, however slow this machine is
    comp = FakeCompositor(wayland_socket)
    comp.outs = [output(0, 0, 40, 20)]
    comp.cursor = (comp.outs[0], (30, 10))
    assert cosmic.cursor_is_real and cosmic.cursor() == (30, 10)
    assert cosmic._shot_method is None and cosmic._shot_methods()[0] == "ext-copy-capture"
    comp.close()
    assert comp.errors == []


def _probe(monkeypatch, answers, took):
    """wl_capture.supported() that answers in turn and takes `took` s on a clock of our own."""
    now, calls = [100.0], []

    def supported(*a, **k):
        calls.append(now[0])
        now[0] += took
        return answers[min(len(calls), len(answers)) - 1]
    monkeypatch.setattr(wl.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(wl.wl_capture, "supported", supported)
    return now, calls


def test_missing_protocol_is_remembered(monkeypatch, cosmic):
    _, calls = _probe(monkeypatch, [False], 0.0)
    assert [cosmic._has_ext_capture() for _ in range(3)] == [False] * 3 and len(calls) == 1
    assert cosmic.cursor_is_real is False and cosmic._cursor_real is False


def test_a_hanging_compositor_is_not_asked_on_every_call(monkeypatch, cosmic):
    now, calls = _probe(monkeypatch, [None, True], 1.5)
    assert [cosmic._has_ext_capture() for _ in range(5)] == [False] * 5 and len(calls) == 1
    assert cosmic.cursor_is_real is False and cosmic._cursor_real is None  # unknown, not "never"
    now[0] += 5
    assert cosmic._has_ext_capture() is True and len(calls) == 2
    assert cosmic._has_ext_capture() is True and len(calls) == 2


# ---------------- cursor after a mode change ----------------

@linux_only
def test_cursor_uses_the_current_mode_not_the_last_captured_size(comp):
    o = output(0, 0, 40, 20, logical=(20, 10))
    comp.outs, comp.cursor = [o], (o, (20, 10))
    cap.capture_screen()
    assert cap.cursor_position() == (10, 5)
    o.update(bw=20, bh=10)  # half the resolution, scale 1: the same logical size
    comp.cursor = (o, (10, 5))
    assert cap.cursor_position() == (10, 5)


@linux_only
def test_cursor_keeps_a_captured_size_that_differs_from_the_mode(comp):
    o = output(0, 0, 40, 20, logical=(20, 10), mode_size=(80, 40))  # frames smaller than the mode
    comp.outs, comp.cursor = [o], (o, (20, 10))
    cap.capture_screen()
    assert cap.cursor_position() == (10, 5)


def test_cursor_without_any_known_size_still_undoes_the_rotation():
    out = {"left": 100, "top": 50, "width": 13, "height": 7}
    for t in range(8):
        assert cap.cursor_to_logical(*surface_to_buffer(t, 4, 2, 13, 7), out, None, transform=t) == (104, 52)


# ---------------- rounding at the edges ----------------

@pytest.mark.parametrize("logical,buffer", [((1920, 1080), (3840, 2160)), ((2560, 1440), (3840, 2160)),
                                            ((3072, 1728), (3840, 2160)), ((1920, 1200), (1920, 1200))])
@pytest.mark.parametrize("transform", range(8))
def test_every_edge_pixel_stays_on_its_monitor(logical, buffer, transform):
    out = {"left": -100, "top": 70, "width": logical[0], "height": logical[1]}
    bsz = buffer[::-1] if transform & 1 else buffer
    for sx, sy, want in ((0, 0, (-100, 70)), (buffer[0] - 1, buffer[1] - 1, (-101 + logical[0], 69 + logical[1]))):
        px = surface_to_buffer(transform, sx, sy, *buffer)
        assert cap.cursor_to_logical(*px, out, bsz, transform=transform) == want


def test_one_pixel_past_the_edge_is_rounding_but_far_outside_is_not():
    out = {"left": 0, "top": 0, "width": 1920, "height": 1080}
    assert cap.cursor_to_logical(3840, 2160, out, (3840, 2160)) == (1919, 1079)
    assert cap.cursor_to_logical(-1, -1, out, (3840, 2160)) == (0, 0)
    assert cap.cursor_to_logical(5000, 10, out, (3840, 2160)) == (2500, 5)  # not "at the edge": a move check must fail


@linux_only
def test_cursor_in_the_last_pixel_at_scale_2(comp):
    comp.outs = [output(0, 0, 80, 40, logical=(40, 20))]
    comp.cursor = (comp.outs[0], (79, 39))
    assert cap.cursor_position() == (39, 19)


# ---------------- no zxdg_output_manager_v1 ----------------

@linux_only
@pytest.mark.parametrize("transform,size", [(0, (40, 20)), (1, (40, 20)), (2, (40, 20))])
def test_without_xdg_output_the_logical_size_uses_the_scale(comp, transform, size):
    comp.missing = {cap.XDG_OUTPUT_MGR}
    comp.outs = [output(0, 0, 10, 10), output(10, 5, 80, 40, transform, scale=2, color=(9, 8, 7))]
    o = cap.outputs()[1]
    assert (o["left"], o["top"], o["width"], o["height"]) == (10, 5, *size)
    comp.cursor = (comp.outs[1], surface_to_buffer(transform, 20, 10, 80, 40))
    assert cap.cursor_position() == (20, 10)
    assert cap.capture_region(10, 5, *size).getcolors() == [(800, (9, 8, 7))]


@linux_only
def test_xdg_output_size_wins_over_the_scale(comp):
    comp.outs = [output(0, 0, 60, 30, logical=(40, 20), scale=2)]  # 150%: wl_output can only say 2
    assert (cap.outputs()[0]["width"], cap.outputs()[0]["height"]) == (40, 20)


# ---------------- cosmic-randr ----------------

KDL = """output "DP-1" enabled=#true {
  description make="Dell" model="U2723QE"
  position 0 0
  scale 1.25
  transform "rotate90"
  modes {
    mode 3840 2160 60000 current=#true
    mode 1920 1080 60000 current=#false
  }
}
output "DP-2" enabled=#true {
  position 1728 0
  scale 1.00
  transform "normal"
  modes {
    mode 1920 1080 60000 current=#true
  }
}
output "DP-3" enabled=#false {
  modes {
    mode 800 600 60000 current=#true
  }
}
"""
KDL_MONITORS = [{"left": 0, "top": 0, "width": 1728, "height": 3072},
                {"left": 1728, "top": 0, "width": 1920, "height": 1080}]


@pytest.mark.parametrize("make", ['make="Dell {"', 'make="} Dell"', 'make="A // B"', r'make="27\" {"', '"{"', '"}" "{" "{"'])
def test_kdl_braces_and_slashes_inside_strings(make):
    assert wl_cosmic.parse_cosmic_randr_kdl(KDL.replace('make="Dell"', make)) == KDL_MONITORS


def test_kdl_v1_booleans():
    assert wl_cosmic.parse_cosmic_randr_kdl(KDL.replace("#", "")) == KDL_MONITORS


def test_text_with_ansi_colours():
    text = ("\x1b[1mDP-1\x1b[0m \x1b[32m(enabled)\x1b[0m\n"
            "\x1b[36m  Position:\x1b[0m 1920,-10\n"
            "  \x1b[36mScale:\x1b[0m \x1b[1;35m150%\x1b[0m\n"
            "  \x1b[36mTransform:\x1b[0m rotate90\x1b[0m\n"
            "\n  \x1b[36mModes:\x1b[0m\n"
            "    \x1b[35m3840x2160\x1b[0m @ \x1b[36m 60.000 Hz\x1b[0m \x1b[1;33m(current)\x1b[0m\n"
            "\x1b[1mDP-2\x1b[0m \x1b[31m(disabled)\x1b[0m\n")
    assert wl_cosmic.parse_cosmic_randr(text) == [{"left": 1920, "top": -10, "width": 1440, "height": 2560}]
