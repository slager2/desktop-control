"""COSMIC Wayland toplevel listing, window actions and cosmic-randr output parsing.

Speaks ext_foreign_toplevel_list_v1 + zcosmic_toplevel_info_v1 (v2/v3) + zcosmic_toplevel_manager_v1
directly over wl_wire.Connection (standard library only, no subprocesses for window queries)."""
from __future__ import annotations

import os
import re
import select
import struct
import threading
import time

from .wl_wire import Connection, Refused

EXT_TOPLEVEL_LIST = "ext_foreign_toplevel_list_v1"
COSMIC_INFO = "zcosmic_toplevel_info_v1"
COSMIC_MANAGER = "zcosmic_toplevel_manager_v1"
XDG_OUTPUT_MGR = "zxdg_output_manager_v1"

# zcosmic_toplevel_handle_v1.state enum
STATE_MAXIMIZED = 0
STATE_MINIMIZED = 1
STATE_ACTIVATED = 2
STATE_FULLSCREEN = 3
STATE_STICKY = 4

# zcosmic_toplevel_manager_v1 request opcodes
_MGR_OP = {
    "close": 1,
    "activate": 2,
    "maximize": 3,
    "unmaximize": 4,
    "minimize": 5,
    "unminimize": 6,
}


class CosmicUnsupported(Exception):
    """The compositor does not advertise COSMIC toplevel protocols."""


class CosmicError(Exception):
    """A COSMIC window listing or action failed."""


class _Client(Connection):
    def __init__(self, timeout: float = 2.0):
        self.events: list[tuple[int, int, bytes]] = []
        super().__init__(timeout)

    def event(self, obj: int, opcode: int, args: bytes) -> None:
        self.events.append((obj, opcode, args))


def _output_origins(c: _Client) -> dict[int, tuple[int, int]]:
    """Bind all wl_output globals (+ zxdg_output_manager_v1 if present) -> {wl_output_obj_id: (left, top)}."""
    out_globals = [(gname, avail) for iface, gname, avail in c.global_list if iface == "wl_output"]
    xdg_mgr = c.bind_version(XDG_OUTPUT_MGR, 3)[0] if XDG_OUTPUT_MGR in c.globals else None
    origins: dict[int, tuple[int, int]] = {}
    by_xid: dict[int, int] = {}
    for gname, _ in out_globals:
        oid, _ = c.bind_version("wl_output", 4, name=gname)
        origins[oid] = (0, 0)
        if xdg_mgr is not None:
            xid = c.new_id()
            c.send(xdg_mgr, 1, struct.pack("=II", xid, oid))
            by_xid[xid] = oid
    if origins:
        c.roundtrip()
        for obj, op, args in c.events:
            if obj in origins and op == 0 and len(args) >= 8:
                origins[obj] = struct.unpack_from("=ii", args, 0)
            elif obj in by_xid and op == 0 and len(args) >= 8:
                origins[by_xid[obj]] = struct.unpack_from("=ii", args, 0)
        c.events.clear()
    return origins


def _collect_toplevels(c: _Client, timeout: float) -> tuple[list[dict], dict[str, int]]:
    """Query ext_foreign_toplevel_list_v1 + zcosmic_toplevel_info_v1 (v2/v3).
    Returns (window_dicts, {identifier: cosmic_handle_obj_id})."""
    if EXT_TOPLEVEL_LIST not in c.globals or COSMIC_INFO not in c.globals:
        raise CosmicUnsupported(f"missing {EXT_TOPLEVEL_LIST} or {COSMIC_INFO}")
    info_avail = next(ver for iface, _, ver in c.global_list if iface == COSMIC_INFO)
    if info_avail < 2:
        raise CosmicUnsupported(f"{COSMIC_INFO} v{info_avail} < 2")

    origins = _output_origins(c)
    flist, _ = c.bind_version(EXT_TOPLEVEL_LIST, 1)
    cinfo, _ = c.bind_version(COSMIC_INFO, 3)
    c.roundtrip()

    ext_handles: dict[int, dict] = {}
    for obj, op, args in c.events:
        if obj == flist and op == 0 and len(args) >= 4:  # toplevel(new_id)
            hid = struct.unpack_from("=I", args, 0)[0]
            ext_handles[hid] = {
                "ext_id": hid, "id": "", "title": "", "app": "",
                "states": set(), "geom": None, "out": 0, "done": False, "closed": False,
            }
        elif obj in ext_handles:
            h = ext_handles[obj]
            if op == 0:
                h["closed"] = True
            elif op == 2 and len(args) >= 4:
                h["title"], _ = c.unpack_string(args, 0)
            elif op == 3 and len(args) >= 4:
                h["app"], _ = c.unpack_string(args, 0)
            elif op == 4 and len(args) >= 4:
                h["id"], _ = c.unpack_string(args, 0)
    c.events.clear()

    if not ext_handles:
        return [], {}

    # Request COSMIC extension handle for every mapped foreign toplevel.
    cosmic_to_ext: dict[int, int] = {}
    for hid, h in ext_handles.items():
        if h["closed"]:
            continue
        cid = c.new_id()
        c.send(cinfo, 1, struct.pack("=II", cid, hid))  # get_cosmic_toplevel
        h["cosmic_id"] = cid
        cosmic_to_ext[cid] = hid

    if not cosmic_to_ext:
        return [], {}

    c.roundtrip()
    # cosmic-comp emits state, output_enter, geometry, and ext_foreign_toplevel_handle_v1.done
    # shortly after the roundtrip; pump until every handle reports done or deadline expires.
    deadline = time.monotonic() + min(0.4, max(0.05, timeout))
    pending = set(cosmic_to_ext.values())
    while True:
        for obj, op, args in c.events:
            if obj in cosmic_to_ext:
                h = ext_handles[cosmic_to_ext[obj]]
                if op == 4 and len(args) >= 4:  # output_enter
                    h["out"] = struct.unpack_from("=I", args, 0)[0]
                elif op == 8 and len(args) >= 4:  # state(array)
                    alen = struct.unpack_from("=I", args, 0)[0]
                    count = min(alen, max(0, len(args) - 4)) // 4
                    h["states"] = set(struct.unpack_from(f"={count}I", args, 4)) if count else set()
                elif op == 9 and len(args) >= 20:  # geometry(output, x, y, w, h)
                    out_id, x, y, ww, hh = struct.unpack_from("=Iiiii", args, 0)
                    h["out"] = out_id
                    h["geom"] = (out_id, x, y, ww, hh)
            elif obj in ext_handles:
                h = ext_handles[obj]
                if op == 0:
                    h["closed"] = True
                    pending.discard(obj)
                elif op == 1:
                    h["done"] = True
                    pending.discard(obj)
                elif op == 2 and len(args) >= 4:
                    h["title"], _ = c.unpack_string(args, 0)
                elif op == 3 and len(args) >= 4:
                    h["app"], _ = c.unpack_string(args, 0)
                elif op == 4 and len(args) >= 4:
                    h["id"], _ = c.unpack_string(args, 0)
        c.events.clear()
        if not pending:
            break
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        r, _, _ = select.select([c.sock], [], [], rem)
        if not r:
            break
        c.pump()

    rows: list[dict] = []
    cid_map: dict[str, int] = {}
    for h in ext_handles.values():
        if h["closed"] or not h["id"]:
            continue
        geom = h["geom"]
        if geom is not None:
            out_id, lx, ly, w, hh = geom
            ox, oy = origins.get(out_id, (0, 0))
            x, y = ox + lx, oy + ly
        else:
            x = y = w = hh = 0
        states = h["states"]
        rows.append({
            "id": h["id"],
            "title": h["title"],
            "app": h["app"],
            "pid": 0,
            "x": x,
            "y": y,
            "w": w,
            "h": hh,
            "active": STATE_ACTIVATED in states,
            "hidden": STATE_MINIMIZED in states,
            "maximized": STATE_MAXIMIZED in states,
            "desk": 0,
        })
        if "cosmic_id" in h:
            cid_map[h["id"]] = h["cosmic_id"]
    return rows, cid_map


def supported(timeout: float = 1.5) -> bool:
    """True when ext_foreign_toplevel_list_v1 + zcosmic_toplevel_info_v1 v2+ are present."""
    try:
        c = _Client(timeout)
    except (Refused, OSError):
        return False
    try:
        if EXT_TOPLEVEL_LIST not in c.globals or COSMIC_INFO not in c.globals:
            return False
        ver = next((v for i, _, v in c.global_list if i == COSMIC_INFO), 0)
        return ver >= 2
    finally:
        c.close()


def windows(timeout: float = 2.0) -> list[dict]:
    """List mapped COSMIC toplevels with active/hidden/maximized states and desktop coordinates."""
    try:
        c = _Client(timeout)
    except (Refused, OSError) as e:
        raise CosmicError(f"cannot talk to compositor ({e})")
    try:
        rows, _ = _collect_toplevels(c, timeout)
        return rows
    except (Refused, OSError) as e:
        raise CosmicError(f"toplevel query failed: {e}")
    finally:
        c.close()


def window_action(wid: str, action: str, timeout: float = 2.0) -> None:
    """Perform activate/close/minimize/unminimize/maximize/unmaximize on a COSMIC window id."""
    op = _MGR_OP.get(action)
    if op is None:
        raise CosmicError(f"unsupported COSMIC window action: {action}")
    try:
        c = _Client(timeout)
    except (Refused, OSError) as e:
        raise CosmicError(f"cannot talk to compositor ({e})")
    try:
        if COSMIC_MANAGER not in c.globals:
            raise CosmicUnsupported(f"missing {COSMIC_MANAGER}")
        if action == "activate" and "wl_seat" not in c.globals:
            raise CosmicUnsupported("missing wl_seat")
        _, cid_map = _collect_toplevels(c, timeout)
        cid = cid_map.get(str(wid))
        if cid is None:
            raise CosmicError(f"window {wid!r} not found")
        mgr, _ = c.bind_version(COSMIC_MANAGER, 4)
        if action == "activate":
            seat, _ = c.bind_version("wl_seat", 5)
            c.send(mgr, op, struct.pack("=II", cid, seat))
        else:
            c.send(mgr, op, struct.pack("=I", cid))
        c.roundtrip()
    except (Refused, OSError) as e:
        raise CosmicError(f"window {action} failed: {e}")
    finally:
        c.close()


def parse_cosmic_randr(text: str) -> list[dict]:
    """Parse `cosmic-randr list` output (coloured or not) into logical monitor dicts."""
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    mons: list[dict] = []
    cur: dict | None = None
    in_modes = False

    def flush() -> None:
        if cur is None or not cur["enabled"] or not cur["mode"]:
            return
        w, h = cur["mode"]
        if cur["transform"].endswith(("90", "270")):
            w, h = h, w
        scale = cur["scale"] or 1.0
        mons.append({
            "left": cur["x"],
            "top": cur["y"],
            "width": round(w / scale),
            "height": round(h / scale),
        })

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not raw.startswith((" ", "\t")):
            flush()
            m = re.match(r"^\S+\s+\((enabled|disabled)\)", line)
            if m:
                cur = {"enabled": m.group(1) == "enabled", "x": 0, "y": 0,
                       "scale": 1.0, "transform": "normal", "mode": None}
                in_modes = False
            else:
                cur = None
            continue
        if cur is None:
            continue
        if line == "Modes:":
            in_modes = True
            continue
        if in_modes:
            if "(current)" in line:
                m = re.match(r"^(\d+)x(\d+)\s+@", line)
                if m:
                    cur["mode"] = (int(m.group(1)), int(m.group(2)))
            continue
        if line.startswith("Position:"):
            m = re.search(r"(-?\d+)\s*,\s*(-?\d+)", line)
            if m:
                cur["x"], cur["y"] = int(m.group(1)), int(m.group(2))
        elif line.startswith("Scale:"):
            m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(%)?", line)
            if m:
                val = float(m.group(1))
                cur["scale"] = val / 100.0 if m.group(2) else val
        elif line.startswith("Transform:"):
            cur["transform"] = line.split(":", 1)[1].strip().lower()
    flush()
    return mons


def _kdl_tokens(line: str) -> tuple[list[str], int, int]:
    """One KDL line -> (words, opening braces, closing braces). Quoted strings, alone or as the value
    of a property, may hold spaces, braces, // and backslash escapes."""
    tokens: list[str] = []
    opens = closes = 0
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if ch.isspace():
            i += 1
            continue
        if line.startswith("//", i):
            break
        if ch in "{}":
            opens += ch == "{"
            closes += ch == "}"
            i += 1
            continue
        buf: list[str] = []
        quoted = False
        while i < n and (quoted or not (line[i].isspace() or line[i] in "{}")):
            if line[i] == '"':
                quoted = not quoted
            elif quoted and line[i] == "\\" and i + 1 < n:
                i += 1
                buf.append({"n": "\n", "r": "\r", "t": "\t"}.get(line[i], line[i]))
            else:
                buf.append(line[i])
            i += 1
        tokens.append("".join(buf))
    return tokens, opens, closes


def parse_cosmic_randr_kdl(text: str) -> list[dict]:
    """Parse `cosmic-randr list --kdl` output into logical monitor dicts."""
    mons: list[dict] = []
    depth = 0
    in_modes = False
    cur: dict | None = None

    def flush() -> None:
        if cur is None or not cur["enabled"] or not cur["mode"]:
            return
        w, h = cur["mode"]
        if cur["transform"].endswith(("90", "270")):
            w, h = h, w
        scale = cur["scale"] or 1.0
        mons.append({
            "left": cur["x"],
            "top": cur["y"],
            "width": round(w / scale),
            "height": round(h / scale),
        })

    for raw in text.splitlines():
        toks, opens, closes = _kdl_tokens(raw)
        head = toks[0] if toks else ""
        if depth == 0 and head == "output":
            enabled = "enabled=#false" not in toks and "enabled=false" not in toks  # KDL v2, v1
            cur = {"enabled": enabled, "x": 0, "y": 0, "scale": 1.0, "transform": "normal", "mode": None}
            in_modes = False
        elif cur is not None and depth == 1:
            if head == "modes":
                in_modes = True
            elif head == "position" and len(toks) >= 3:
                try:
                    cur["x"], cur["y"] = int(float(toks[1])), int(float(toks[2]))
                except ValueError:
                    pass
            elif head == "scale" and len(toks) >= 2:
                try:
                    cur["scale"] = float(toks[1])
                except ValueError:
                    pass
            elif head == "transform" and len(toks) >= 2:
                cur["transform"] = toks[1].lower()
        elif cur is not None and in_modes and head == "mode" and len(toks) >= 3:
            if "current=#true" in toks or "current=true" in toks:
                try:
                    cur["mode"] = (int(toks[1]), int(toks[2]))
                except ValueError:
                    pass
        depth = max(0, depth + opens - closes)
        if depth == 1 and closes:
            in_modes = False
        if depth == 0 and closes and cur is not None:
            flush()
            cur = None
            in_modes = False
    flush()
    return mons


# zcosmic_toplevel_manager_v1 capability enum values
_CAP_FOR_ACTION = {
    "close": 1,
    "activate": 2,
    "maximize": 3,
    "unmaximize": 3,
    "minimize": 4,
    "unminimize": 4,
}


class CosmicTracker:
    """Persistent push-based Wayland observer/controller for COSMIC toplevels.

    Maintains a live snapshot of windows in memory so `windows()` and `window_ids()` take <0.1 ms
    instead of reconnecting on every call. Reconnects automatically if the socket drops."""

    def __init__(self, conn_timeout: float = 2.0):
        self._conn_timeout = conn_timeout
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._stop_ev = threading.Event()
        self._wake_r, self._wake_w = os.pipe()
        self._c: _Client | None = None
        self._thread: threading.Thread | None = None
        self._closed = False
        self._error: str = ""
        self._origins: dict[int, tuple[int, int]] = {}
        self._by_xid: dict[int, int] = {}
        self._xdg_origins: set[int] = set()
        self._out_names: dict[int, int] = {}  # wl_output global_name -> oid
        self._xdg_mgr = 0
        self._ext: dict[int, dict] = {}
        self._cosmic_to_ext: dict[int, int] = {}
        self._cid_map: dict[str, int] = {}
        self._snapshot: list[dict] = []
        self._flist = self._cinfo = self._mgr = self._seat = 0
        self._caps: set[int] = set()
        self._caps_seen = False

    def start(self) -> None:
        with self._lock:
            already = self._thread is not None and self._thread.is_alive()
            if not already:
                self._ready.clear()
                self._stop_ev.clear()
                self._closed = False
                self._thread = threading.Thread(target=self._run, daemon=True)
                self._thread.start()
        self._ready.wait(timeout=self._conn_timeout)
        if self._error and not self._snapshot and self._c is None:
            raise CosmicUnsupported(self._error)

    def _bind_outputs(self, c: _Client) -> tuple[dict[int, tuple[int, int]], dict[int, int], set[int], dict[int, int], int]:
        out_globals = [(gname, avail) for iface, gname, avail in c.global_list if iface == "wl_output"]
        xdg_mgr = c.bind_version(XDG_OUTPUT_MGR, 3)[0] if XDG_OUTPUT_MGR in c.globals else 0
        origins: dict[int, tuple[int, int]] = {}
        by_xid: dict[int, int] = {}
        xdg_origins: set[int] = set()
        out_names: dict[int, int] = {}
        for gname, _ in out_globals:
            oid, _ = c.bind_version("wl_output", 4, name=gname)
            origins[oid] = (0, 0)
            out_names[gname] = oid
            if xdg_mgr:
                xid = c.new_id()
                c.send(xdg_mgr, 1, struct.pack("=II", xid, oid))
                by_xid[xid] = oid
        if origins:
            c.roundtrip()
            for obj, op, args in c.events:
                if obj in origins and op == 0 and len(args) >= 8 and obj not in xdg_origins:
                    origins[obj] = struct.unpack_from("=ii", args, 0)
                elif obj in by_xid and op == 0 and len(args) >= 8:
                    oid = by_xid[obj]
                    origins[oid] = struct.unpack_from("=ii", args, 0)
                    xdg_origins.add(oid)
            c.events.clear()
        return origins, by_xid, xdg_origins, out_names, xdg_mgr

    def _connect(self) -> _Client:
        c = _Client(self._conn_timeout)
        if EXT_TOPLEVEL_LIST not in c.globals or COSMIC_INFO not in c.globals:
            c.close()
            raise CosmicUnsupported(f"missing {EXT_TOPLEVEL_LIST} or {COSMIC_INFO}")
        info_avail = next((ver for iface, _, ver in c.global_list if iface == COSMIC_INFO), 0)
        if info_avail < 2:
            c.close()
            raise CosmicUnsupported(f"{COSMIC_INFO} v{info_avail} < 2")
        origins, by_xid, xdg_origins, out_names, xdg_mgr = self._bind_outputs(c)
        flist, _ = c.bind_version(EXT_TOPLEVEL_LIST, 1)
        cinfo, _ = c.bind_version(COSMIC_INFO, 3)
        mgr = c.bind_version(COSMIC_MANAGER, 4)[0] if COSMIC_MANAGER in c.globals else 0
        seat = c.bind_version("wl_seat", 5)[0] if "wl_seat" in c.globals else 0
        c.on_global_remove = lambda gname: self._on_global_remove(gname)
        c.roundtrip()
        with self._lock:
            self._origins, self._by_xid, self._xdg_origins = origins, by_xid, xdg_origins
            self._out_names, self._xdg_mgr = out_names, xdg_mgr
            self._flist, self._cinfo, self._mgr, self._seat = flist, cinfo, mgr, seat
            self._ext.clear()
            self._cosmic_to_ext.clear()
            self._caps.clear()
            self._caps_seen = False
        self._handle_events(c)
        c.roundtrip()
        self._handle_events(c)
        # Wait briefly for cosmic-comp's initial done burst so first snapshot has geometry/state.
        deadline = time.monotonic() + 0.2
        while time.monotonic() < deadline:
            with self._lock:
                if self._ext and all(h["done"] or h["closed"] for h in self._ext.values()):
                    break
            if not c.dispatch_pending(max(0.01, deadline - time.monotonic())):
                break
            self._handle_events(c)
        c.sock.settimeout(None)
        return c

    def _on_global_remove(self, gname: int) -> None:
        with self._lock:
            oid = self._out_names.pop(gname, None)
            if oid is not None:
                self._origins.pop(oid, None)
                self._xdg_origins.discard(oid)
                self._by_xid = {x: o for x, o in self._by_xid.items() if o != oid}

    def _rebuild_snapshot_locked(self) -> None:
        rows: list[dict] = []
        cid_map: dict[str, int] = {}
        for h in self._ext.values():
            if h["closed"] or not h["id"]:
                continue
            if not h["done"] and h["geom"] is None:
                continue
            geom = h["geom"]
            if geom is not None:
                out_id, lx, ly, w, hh = geom
                ox, oy = self._origins.get(out_id, (0, 0))
                x, y = ox + lx, oy + ly
            else:
                x = y = w = hh = 0
            states = h["states"]
            rows.append({
                "id": h["id"],
                "title": h["title"],
                "app": h["app"],
                "pid": 0,
                "x": x,
                "y": y,
                "w": w,
                "h": hh,
                "active": STATE_ACTIVATED in states,
                "hidden": STATE_MINIMIZED in states,
                "maximized": STATE_MAXIMIZED in states,
                "desk": 0,
            })
            if "cosmic_id" in h:
                cid_map[h["id"]] = h["cosmic_id"]
        self._snapshot = rows
        self._cid_map = cid_map

    def _handle_events(self, c: _Client) -> None:
        new_ext: list[int] = []
        closed_ext: list[int] = []
        with self._lock:
            # Bind any hotplugged wl_output globals announced after initial _connect()
            for iface, gname, _ in c.global_list:
                if iface == "wl_output" and gname not in self._out_names:
                    try:
                        oid, _ = c.bind_version("wl_output", 4, name=gname)
                    except (KeyError, OSError):
                        continue
                    self._origins[oid] = (0, 0)
                    self._out_names[gname] = oid
                    if self._xdg_mgr:
                        xid = c.new_id()
                        try:
                            c.send(self._xdg_mgr, 1, struct.pack("=II", xid, oid))
                            self._by_xid[xid] = oid
                        except OSError:
                            pass
            for obj, op, args in c.events:
                if obj == self._flist and op == 0 and len(args) >= 4:
                    hid = struct.unpack_from("=I", args, 0)[0]
                    self._ext[hid] = {
                        "ext_id": hid, "id": "", "title": "", "app": "",
                        "states": set(), "geom": None, "out": 0, "done": False, "closed": False,
                    }
                    new_ext.append(hid)
                elif obj == self._mgr and op == 0 and len(args) >= 4:  # capabilities(array)
                    alen = struct.unpack_from("=I", args, 0)[0]
                    cnt = min(alen, max(0, len(args) - 4)) // 4
                    self._caps = set(struct.unpack_from(f"={cnt}I", args, 4)) if cnt else set()
                    self._caps_seen = True
                elif obj in self._cosmic_to_ext:
                    h = self._ext.get(self._cosmic_to_ext[obj])
                    if h is None:
                        continue
                    if op == 4 and len(args) >= 4:
                        h["out"] = struct.unpack_from("=I", args, 0)[0]
                    elif op == 8 and len(args) >= 4:
                        alen = struct.unpack_from("=I", args, 0)[0]
                        cnt = min(alen, max(0, len(args) - 4)) // 4
                        h["states"] = set(struct.unpack_from(f"={cnt}I", args, 4)) if cnt else set()
                    elif op == 9 and len(args) >= 20:
                        out_id, x, y, ww, hh = struct.unpack_from("=Iiiii", args, 0)
                        h["out"] = out_id
                        h["geom"] = (out_id, x, y, ww, hh)
                elif obj in self._ext:
                    h = self._ext[obj]
                    if op == 0:
                        h["closed"] = True
                        closed_ext.append(obj)
                    elif op == 1:
                        h["done"] = True
                    elif op == 2 and len(args) >= 4:
                        try:
                            h["title"], _ = c.unpack_string(args, 0)
                        except Refused:
                            pass
                    elif op == 3 and len(args) >= 4:
                        try:
                            h["app"], _ = c.unpack_string(args, 0)
                        except Refused:
                            pass
                    elif op == 4 and len(args) >= 4:
                        try:
                            h["id"], _ = c.unpack_string(args, 0)
                        except Refused:
                            pass
                elif obj in self._by_xid and op == 0 and len(args) >= 8:
                    oid = self._by_xid[obj]
                    self._origins[oid] = struct.unpack_from("=ii", args, 0)
                    self._xdg_origins.add(oid)
                elif obj in self._origins and op == 0 and len(args) >= 8 and obj not in self._xdg_origins:
                    self._origins[obj] = struct.unpack_from("=ii", args, 0)
            c.events.clear()
            for hid in new_ext:
                h = self._ext.get(hid)
                if h is None or h["closed"]:
                    continue
                cid = c.new_id()
                try:
                    c.send(self._cinfo, 1, struct.pack("=II", cid, hid))
                except OSError:
                    continue
                h["cosmic_id"] = cid
                h["done"] = False  # wait for the post-get_cosmic_toplevel done with state/geometry
                self._cosmic_to_ext[cid] = hid
            for hid in closed_ext:
                h = self._ext.pop(hid, None)
                if h is None:
                    continue
                cid = h.get("cosmic_id")
                if cid is not None:
                    self._cosmic_to_ext.pop(cid, None)
                    try:
                        c.send(cid, 0)  # zcosmic_toplevel_handle_v1.destroy
                    except OSError:
                        pass
                try:
                    c.send(hid, 0)  # ext_foreign_toplevel_handle_v1.destroy
                except OSError:
                    pass
            self._rebuild_snapshot_locked()

    def _run(self) -> None:
        try:
            c = self._connect()
        except Exception as e:
            self._error = str(e)
            self._ready.set()
            return
        with self._lock:
            self._c = c
            self._error = ""
        self._ready.set()
        try:
            while not self._stop_ev.is_set():
                r, _, _ = select.select([c.sock, self._wake_r], [], [])
                if self._wake_r in r or self._stop_ev.is_set():
                    break
                if c.sock in r:
                    c.pump()
                    self._handle_events(c)
        except (Refused, OSError, ValueError) as e:
            self._error = str(e)
        finally:
            with self._lock:
                self._c = None
            c.close()

    def windows(self) -> list[dict]:
        if self._c is None:
            self.start()
        with self._lock:
            return [dict(w) for w in self._snapshot]

    def action(self, wid: str, action: str) -> None:
        op = _MGR_OP.get(action)
        if op is None:
            raise CosmicError(f"unsupported COSMIC window action: {action}")
        if self._c is None:
            self.start()
        with self._lock:
            c = self._c
            if c is None:
                raise CosmicError(self._error or "COSMIC tracker disconnected")
            if not self._mgr:
                raise CosmicUnsupported(f"missing {COSMIC_MANAGER}")
            cap = _CAP_FOR_ACTION.get(action)
            if self._caps_seen and cap is not None and cap not in self._caps:
                raise CosmicError(f"COSMIC compositor does not advertise capability for {action}")
            cid = self._cid_map.get(str(wid))
            if cid is None:
                raise CosmicError(f"window {wid!r} not found")
            try:
                if action == "activate":
                    if not self._seat:
                        raise CosmicUnsupported("missing wl_seat")
                    c.send(self._mgr, op, struct.pack("=II", cid, self._seat))
                else:
                    c.send(self._mgr, op, struct.pack("=I", cid))
            except OSError as e:
                raise CosmicError(f"window {action} failed: {e}")

    def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_ev.set()
        try:
            os.write(self._wake_w, b"x")
        except OSError:
            pass
        if self._thread is not None:
            self._thread.join(timeout=0.5)
        for fd in (self._wake_w, self._wake_r):
            try:
                os.close(fd)
            except OSError:
                pass
