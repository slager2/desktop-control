"""Wayland screen capture, monitor layout and real cursor position via ext-image-copy-capture-v1
and xdg-output-unstable-v1. Standard library + Pillow over wl_wire.Connection; no grim needed.

Works on COSMIC (cosmic-comp) and any other Wayland compositor that implements
ext_image_copy_capture_manager_v1 (no wlr-screencopy required, no portal permission dialog)."""
from __future__ import annotations

import mmap
import os
import select
import struct
import time

from PIL import Image

from .wl_wire import Connection, Refused

CAP_MANAGER = "ext_image_copy_capture_manager_v1"
SRC_MANAGER = "ext_output_image_capture_source_manager_v1"
XDG_OUTPUT_MGR = "zxdg_output_manager_v1"

# DRM / wl_shm pixel formats (little-endian byte order in memory)
WL_SHM_ARGB8888 = 0
WL_SHM_XRGB8888 = 1
DRM_ABGR8888 = 0x34324241
DRM_XBGR8888 = 0x34324258
PREFERRED_FORMATS = (WL_SHM_XRGB8888, WL_SHM_ARGB8888, DRM_XBGR8888, DRM_ABGR8888)


class CaptureUnsupported(Exception):
    """The compositor does not advertise ext-image-copy-capture-v1."""


class CaptureError(Exception):
    """A capture or output query failed."""


def _raw_mode(fmt: int) -> str:
    if fmt in (WL_SHM_XRGB8888, WL_SHM_ARGB8888):
        return "BGRX"
    if fmt in (DRM_XBGR8888, DRM_ABGR8888):
        return "RGBX"
    raise CaptureError(f"unsupported shm pixel format {hex(fmt)}")


def apply_transform(img: Image.Image, transform: int) -> Image.Image:
    """Undo a wl_output transform (0..7) so the image is upright.
    Flipped transforms apply FLIP_LEFT_RIGHT then CCW rotation, so the inverse rotates first then flips."""
    t = transform & 7
    if t == 0:
        return img
    if t == 1:
        return img.transpose(Image.ROTATE_270)
    if t == 2:
        return img.transpose(Image.ROTATE_180)
    if t == 3:
        return img.transpose(Image.ROTATE_90)
    if t == 4:
        return img.transpose(Image.FLIP_LEFT_RIGHT)
    if t == 5:
        return img.transpose(Image.ROTATE_270).transpose(Image.FLIP_LEFT_RIGHT)
    if t == 6:
        return img.transpose(Image.ROTATE_180).transpose(Image.FLIP_LEFT_RIGHT)
    return img.transpose(Image.ROTATE_90).transpose(Image.FLIP_LEFT_RIGHT)


def untransform_point(px: int, py: int, bw: int, bh: int, transform: int) -> tuple[int, int, int, int]:
    """Undo a wl_output transform (0..7) on a point inside a (bw, bh) buffer.
    Returns (ux, uy, uw, uh) in upright buffer pixel coordinates."""
    t = transform & 7
    if t == 0:
        return px, py, bw, bh
    if t == 1:
        return bh - 1 - py, px, bh, bw
    if t == 2:
        return bw - 1 - px, bh - 1 - py, bw, bh
    if t == 3:
        return py, bw - 1 - px, bh, bw
    if t == 4:
        return bw - 1 - px, py, bw, bh
    if t == 5:
        return py, px, bh, bw
    if t == 6:
        return px, bh - 1 - py, bw, bh
    return bh - 1 - py, bw - 1 - px, bh, bw


def shm_to_image(buf: bytes | bytearray | memoryview | mmap.mmap, width: int, height: int,
                 fmt: int, transform: int = 0) -> Image.Image:
    """Decode a tightly packed 32-bpp wl_shm frame into an RGB Pillow Image (always copies)."""
    mode = _raw_mode(fmt)
    raw = Image.frombuffer("RGB" if mode == "BGRX" else "RGBX", (width, height), buf, "raw", mode, width * 4, 1)
    img = raw.convert("RGB") if raw.mode != "RGB" else raw.copy()
    return apply_transform(img, transform)


def _logical_buffer(out: dict, transform: int) -> tuple[int, int]:
    """Buffer size of an output at scale 1, for when the real one is unknown."""
    return (out["height"], out["width"]) if transform & 1 else (out["width"], out["height"])


def _scale_down(v: int, logical: int, physical: int) -> int:
    """Physical pixel -> the logical pixel it lies in. One pixel past an edge is rounding and is put on
    the edge; farther out stays out, so that a move check does not take it for the edge."""
    v = v * logical // physical
    return min(max(v, 0), logical - 1) if -1 <= v <= logical else v


def cursor_to_logical(px: int, py: int, out: dict, buf_size: tuple[int, int] | None = None,
                      transform: int = 0) -> tuple[int, int]:
    """Map a cursor_session position on `out` (in transformed buffer pixels) into global logical coordinates."""
    lw, lh = out["width"], out["height"]
    bw, bh = buf_size if buf_size and buf_size[0] > 0 and buf_size[1] > 0 else _logical_buffer(out, transform)
    px, py, uw, uh = untransform_point(px, py, bw, bh, transform)
    return out["left"] + _scale_down(px, lw, uw), out["top"] + _scale_down(py, lh, uh)


class _Client(Connection):
    def __init__(self, timeout: float = 2.0):
        self.events: list[tuple[int, int, bytes]] = []
        super().__init__(timeout)

    def event(self, obj: int, opcode: int, args: bytes) -> None:
        self.events.append((obj, opcode, args))


def _require_globals(c: _Client, *names: str) -> None:
    missing = [n for n in names if n not in c.globals]
    if missing:
        raise CaptureUnsupported(f"missing Wayland protocol(s): {', '.join(missing)}")


def _query_outputs(c: _Client) -> list[dict]:
    """Bind all wl_output globals (and zxdg_output_manager_v1 if present) and return logical dicts."""
    out_globals = [(gname, avail) for iface, gname, avail in c.global_list if iface == "wl_output"]
    if not out_globals:
        raise CaptureError("the compositor advertised no wl_output")
    xdg_mgr = c.bind_version(XDG_OUTPUT_MGR, 3)[0] if XDG_OUTPUT_MGR in c.globals else None
    by_oid: dict[int, dict] = {}
    by_xid: dict[int, dict] = {}
    for gname, _ in out_globals:
        oid, _ = c.bind_version("wl_output", 4, name=gname)
        info = {"oid": oid, "global_name": gname, "left": 0, "top": 0, "width": 0, "height": 0,
                "name": "", "transform": 0, "phys_w": 0, "phys_h": 0, "scale": 1,
                "has_xdg_pos": False, "has_xdg_size": False}
        by_oid[oid] = info
        if xdg_mgr is not None:
            xid = c.new_id()
            c.send(xdg_mgr, 1, struct.pack("=II", xid, oid))  # get_xdg_output
            by_xid[xid] = info
    c.roundtrip()
    for obj, op, args in c.events:
        if obj in by_oid:
            info = by_oid[obj]
            if op == 0 and len(args) >= 24:  # wl_output.geometry(x, y, pw, ph, subpixel, make, model, transform)
                info["left_fb"], info["top_fb"] = struct.unpack_from("=ii", args, 0)
                try:
                    _, off = c.unpack_string(args, 20)  # make
                    _, off = c.unpack_string(args, off)  # model
                    if off + 4 <= len(args):
                        info["transform"] = struct.unpack_from("=i", args, off)[0]
                except Refused:
                    pass
            elif op == 1 and len(args) >= 12:  # wl_output.mode
                flags, w, h = struct.unpack_from("=Iii", args, 0)
                if flags & 1:  # WL_OUTPUT_MODE_CURRENT
                    info["phys_w"], info["phys_h"] = w, h
            elif op == 3 and len(args) >= 4:  # wl_output.scale
                info["scale"] = max(1, struct.unpack_from("=i", args, 0)[0])
            elif op == 4 and len(args) >= 4:  # wl_output.name
                info["name"], _ = c.unpack_string(args, 0)
        elif obj in by_xid:
            info = by_xid[obj]
            if op == 0 and len(args) >= 8:  # zxdg_output_v1.logical_position
                info["left"], info["top"] = struct.unpack_from("=ii", args, 0)
                info["has_xdg_pos"] = True
            elif op == 1 and len(args) >= 8:  # zxdg_output_v1.logical_size
                info["width"], info["height"] = struct.unpack_from("=ii", args, 0)
                info["has_xdg_size"] = True
            elif op == 3 and len(args) >= 4:  # zxdg_output_v1.name
                info["name"], _ = c.unpack_string(args, 0)
    c.events.clear()
    res = []
    for info in by_oid.values():
        if not info["has_xdg_pos"] and "left_fb" in info:
            info["left"], info["top"] = info["left_fb"], info["top_fb"]
        if not info["has_xdg_size"]:
            w, h = info["phys_w"], info["phys_h"]
            if info["transform"] & 1:
                w, h = h, w
            info["width"], info["height"] = w // info["scale"], h // info["scale"]
        if info["width"] > 0 and info["height"] > 0:
            res.append(info)
    if not res:
        raise CaptureError("no active Wayland outputs with non-zero size")
    return res


def _public_output(info: dict) -> dict:
    return {"left": info["left"], "top": info["top"], "width": info["width"],
            "height": info["height"], "name": info["name"], "global_name": info["global_name"]}


def _desktop_bbox(outs: list[dict]) -> tuple[int, int, int, int]:
    l = min(o["left"] for o in outs)
    t = min(o["top"] for o in outs)
    r = max(o["left"] + o["width"] for o in outs)
    b = max(o["top"] + o["height"] for o in outs)
    return l, t, r - l, b - t


def _capture_output(c: _Client, cap_mgr: int, src_mgr: int, shm_id: int, out_info: dict,
                    deadline: float) -> tuple[Image.Image, tuple[int, int]]:
    src_id = c.new_id()
    c.send(src_mgr, 0, struct.pack("=II", src_id, out_info["oid"]))  # create_source
    sess_id = c.new_id()
    c.send(cap_mgr, 0, struct.pack("=III", sess_id, src_id, 0))  # create_session(options=0)
    bw = bh = 0
    fmts: list[int] = []
    done = False
    stopped = False
    while not done and not stopped:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise CaptureError("timed out waiting for capture session constraints")
        c.sock.settimeout(max(0.05, rem))
        c.pump()
        for obj, op, args in c.events:
            if obj == sess_id:
                if op == 0 and len(args) >= 8:
                    bw, bh = struct.unpack_from("=II", args, 0)
                elif op == 1 and len(args) >= 4:
                    fmts.append(struct.unpack_from("=I", args, 0)[0])
                elif op == 4:
                    done = True
                elif op == 5:
                    stopped = True
        c.events.clear()
    if stopped or bw <= 0 or bh <= 0:
        raise CaptureError("capture session stopped or returned empty buffer size")
    fmt = next((f for f in PREFERRED_FORMATS if f in fmts), None)
    if fmt is None:
        raise CaptureError(f"no supported shm format among {[hex(f) for f in fmts]}")

    stride = bw * 4
    size = stride * bh
    fd = os.memfd_create("dc-cap", os.MFD_CLOEXEC)
    mm = None
    pool_id = buf_id = frame_id = 0
    try:
        os.ftruncate(fd, size)
        pool_id = c.new_id()
        c.send(shm_id, 0, struct.pack("=Ii", pool_id, size), fds=[fd])  # wl_shm.create_pool
        buf_id = c.new_id()
        c.send(pool_id, 0, struct.pack("=IiiiiI", buf_id, 0, bw, bh, stride, fmt))  # create_buffer
        frame_id = c.new_id()
        c.send(sess_id, 0, struct.pack("=I", frame_id))  # create_frame
        c.send(frame_id, 1, struct.pack("=I", buf_id))  # attach_buffer
        c.send(frame_id, 2, struct.pack("=iiii", 0, 0, bw, bh))  # damage_buffer
        c.send(frame_id, 3)  # capture

        ready = False
        failed: int | None = None
        transform = 0
        while not ready and failed is None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise CaptureError("timed out waiting for captured frame")
            c.sock.settimeout(max(0.05, rem))
            c.pump()
            for obj, op, args in c.events:
                if obj == frame_id:
                    if op == 0 and len(args) >= 4:
                        transform = struct.unpack_from("=I", args, 0)[0]
                    elif op == 3:
                        ready = True
                    elif op == 4:
                        failed = struct.unpack_from("=I", args, 0)[0] if len(args) >= 4 else 0
            c.events.clear()
        if failed is not None:
            raise CaptureError(f"frame capture failed (reason={failed})")
        mm = mmap.mmap(fd, size, mmap.PROT_READ)
        img = shm_to_image(mm, bw, bh, fmt, transform)
        return img, (bw, bh)
    finally:
        if mm is not None:
            mm.close()
        os.close(fd)
        for obj, destroy_op in ((frame_id, 0), (buf_id, 0), (pool_id, 1)):
            if obj:
                try:
                    c.send(obj, destroy_op)
                except OSError:
                    pass
        try:
            c.send(sess_id, 1)  # ext_image_copy_capture_session_v1.destroy
            c.send(src_id, 0)   # ext_image_capture_source_v1.destroy
        except OSError:
            pass


# wl_output global_name -> (mode and transform at the last capture, its (bw, bh))
_buf_sizes: dict[int, tuple[tuple[int, int, int], tuple[int, int]]] = {}


def _mode_key(o: dict) -> tuple[int, int, int]:
    return o["phys_w"], o["phys_h"], o["transform"]


def _buffer_size(o: dict) -> tuple[int, int] | None:
    """Buffer size of `o`: as last captured if the mode is still the same, else the current mode."""
    key, size = _buf_sizes.get(o["global_name"], (None, None))
    if size is not None and key == _mode_key(o):
        return size
    return (o["phys_w"], o["phys_h"]) if o["phys_w"] > 0 and o["phys_h"] > 0 else None


def supported(timeout: float = 1.5) -> bool | None:
    """True when the compositor exposes ext-image-copy-capture-v1 + wl_shm + wl_output, False when it
    answered without them, None when it could not be asked (no connection, no answer in time)."""
    try:
        c = _Client(timeout)
    except (Refused, OSError):
        return None
    try:
        return all(n in c.globals for n in (CAP_MANAGER, SRC_MANAGER, "wl_shm", "wl_output"))
    finally:
        c.close()


def outputs(timeout: float = 2.0) -> list[dict]:
    """Logical monitor rectangles from wl_output + zxdg_output_manager_v1."""
    try:
        c = _Client(timeout)
    except (Refused, OSError) as e:
        raise CaptureError(f"cannot talk to compositor ({e})")
    try:
        return [_public_output(o) for o in _query_outputs(c)]
    except (Refused, OSError) as e:
        raise CaptureError(f"output query failed: {e}")
    finally:
        c.close()


def capture_screen(timeout: float = 5.0) -> Image.Image:
    """Capture the whole logical virtual desktop silently using ext-image-copy-capture-v1."""
    return capture_region(None, None, None, None, timeout=timeout)


def capture_region(left: int | None, top: int | None, width: int | None, height: int | None,
                   timeout: float = 5.0) -> Image.Image:
    """Capture only the outputs intersecting (left, top, width, height) and return the cropped
    logical-pixel RGB image; the parts no output shows are black. Pass None for full virtual desktop."""
    deadline = time.monotonic() + timeout
    try:
        c = _Client(timeout)
    except (Refused, OSError) as e:
        raise CaptureError(f"cannot talk to compositor ({e})")
    try:
        _require_globals(c, CAP_MANAGER, SRC_MANAGER, "wl_shm", "wl_output")
        outs = _query_outputs(c)
        cap_mgr, _ = c.bind_version(CAP_MANAGER, 1)
        src_mgr, _ = c.bind_version(SRC_MANAGER, 1)
        shm_id, _ = c.bind_version("wl_shm", 1)
        dl, dt, dw, dh = _desktop_bbox(outs)
        if left is None or top is None or width is None or height is None:
            rl, rt, rw, rh = dl, dt, dw, dh
            target_outs = outs
        else:
            rl, rt, rw, rh = int(left), int(top), int(width), int(height)
            rr, rb = rl + rw, rt + rh
            target_outs = [o for o in outs if o["left"] < rr and o["left"] + o["width"] > rl
                           and o["top"] < rb and o["top"] + o["height"] > rt]
            if not target_outs:
                raise CaptureError(f"the area {rw}x{rh} at ({rl}, {rt}) is outside every monitor")
        if len(target_outs) == 1 and (rl, rt, rw, rh) == (target_outs[0]["left"], target_outs[0]["top"],
                                                          target_outs[0]["width"], target_outs[0]["height"]):
            o = target_outs[0]
            img, bsz = _capture_output(c, cap_mgr, src_mgr, shm_id, o, deadline)
            _buf_sizes[o["global_name"]] = (_mode_key(o), bsz)
            if img.size != (rw, rh):
                img = img.resize((rw, rh), Image.LANCZOS)
            return img
        canvas = Image.new("RGB", (rw, rh), (0, 0, 0))
        for o in target_outs:
            img, bsz = _capture_output(c, cap_mgr, src_mgr, shm_id, o, deadline)
            _buf_sizes[o["global_name"]] = (_mode_key(o), bsz)
            if img.size != (o["width"], o["height"]):
                img = img.resize((o["width"], o["height"]), Image.LANCZOS)
            canvas.paste(img, (o["left"] - rl, o["top"] - rt))
        return canvas
    except (Refused, OSError) as e:
        raise CaptureError(f"screen capture failed: {e}")
    finally:
        c.close()


def cursor_position(timeout: float = 1.5) -> tuple[int, int] | None:
    """Real pointer position via ext_image_copy_capture_cursor_session_v1, or None if outside outputs."""
    try:
        c = _Client(timeout)
    except (Refused, OSError) as e:
        raise CaptureError(f"cannot talk to compositor ({e})")
    try:
        _require_globals(c, CAP_MANAGER, SRC_MANAGER, "wl_seat", "wl_output")
        outs = _query_outputs(c)
        cap_mgr, _ = c.bind_version(CAP_MANAGER, 1)
        src_mgr, _ = c.bind_version(SRC_MANAGER, 1)
        seat_id, _ = c.bind_version("wl_seat", 5)
        ptr_id = c.new_id()
        c.send(seat_id, 0, struct.pack("=I", ptr_id))  # wl_seat.get_pointer
        sessions: dict[int, dict] = {}
        state: dict[int, dict] = {}
        for o in outs:
            src_id = c.new_id()
            c.send(src_mgr, 0, struct.pack("=II", src_id, o["oid"]))
            csess = c.new_id()
            c.send(cap_mgr, 1, struct.pack("=III", csess, src_id, ptr_id))  # create_pointer_cursor_session
            sessions[csess] = o
            state[csess] = {"entered": False, "pos": None}
        c.roundtrip()
        deadline = time.monotonic() + min(0.15, timeout)
        while True:
            for obj, op, args in c.events:
                if obj in state:
                    if op == 0:
                        state[obj]["entered"] = True
                    elif op == 1:
                        state[obj]["entered"] = False
                        state[obj]["pos"] = None
                    elif op == 2 and len(args) >= 8:
                        state[obj]["pos"] = struct.unpack_from("=ii", args, 0)
            c.events.clear()
            fallback = None
            for csess, st in state.items():
                if st["entered"] and st["pos"] is not None:
                    o = sessions[csess]
                    bsz = _buffer_size(o)
                    px, py = st["pos"]
                    bw, bh = bsz or _logical_buffer(o, o["transform"])
                    pt = cursor_to_logical(px, py, o, bsz, transform=o["transform"])
                    if 0 <= px < bw and 0 <= py < bh:
                        return pt
                    if fallback is None:
                        fallback = pt
            if fallback is not None:
                return fallback
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            r, _, _ = select.select([c.sock], [], [], rem)
            if not r:
                return None
            c.pump()
    except (Refused, OSError) as e:
        raise CaptureError(f"cursor query failed: {e}")
    finally:
        c.close()
