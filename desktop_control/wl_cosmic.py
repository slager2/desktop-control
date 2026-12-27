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


def supported(timeout: float = 1.5) -> bool:
    """True when ext_foreign_toplevel_list_v1 + zcosmic_toplevel_info_v1 v2+ are present.
    Raises CosmicError when the compositor could not be asked."""
    try:
        c = _Client(timeout)
    except (Refused, OSError) as e:
        raise CosmicError(f"cannot talk to the compositor ({e})")
    try:
        if EXT_TOPLEVEL_LIST not in c.globals or COSMIC_INFO not in c.globals:
            return False
        ver = next((v for i, _, v in c.global_list if i == COSMIC_INFO), 0)
        return ver >= 2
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


class _OutputsChanged(Exception):
    """A monitor came, went or moved: the positions of this connection cannot be trusted any more."""


class CosmicTracker:
    """Persistent push-based Wayland observer/controller for COSMIC toplevels.

    Maintains a live snapshot of windows in memory so `windows()` and `window_ids()` take <0.1 ms
    instead of reconnecting on every call. A snapshot is served only while the connection lives and every
    window of it has been described; otherwise windows() and action() reconnect once, wait up to
    conn_timeout and raise: an empty or old list would open the closed windows of the app rules."""

    def __init__(self, conn_timeout: float = 2.0):
        self._conn_timeout = conn_timeout
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._stop_ev = threading.Event()
        self._wake_r, self._wake_w = os.pipe()
        self._c: _Client | None = None  # set while the connection is live
        self._handled = 0  # the last sync callback whose events are all in the snapshot
        self._thread: threading.Thread | None = None
        self._running = False           # the thread is connected or connecting
        self._closed = False
        self._error: Exception | None = None  # why the thread ended
        self._origins: dict[int, tuple[int, int]] = {}
        self._by_xid: dict[int, int] = {}
        self._xdg_origins: set[int] = set()
        self._out_names: dict[int, int] = {}  # wl_output global_name -> oid
        self._ext: dict[int, dict] = {}
        self._cosmic_to_ext: dict[int, int] = {}
        self._cid_map: dict[str, int] = {}
        self._snapshot: list[dict] = []
        self._flist = self._cinfo = self._mgr = self._seat = 0
        self._caps: set[int] = set()
        self._caps_seen = False

    def start(self) -> None:
        """Connect and wait for the complete first list; raises when there is none in time."""
        with self._lock:
            self._live_locked()

    def _live_locked(self) -> _Client:
        """The live connection, once every window it announced is described. Raises instead of waiting long."""
        deadline = time.monotonic() + self._conn_timeout
        tried = False
        while True:
            if self._closed:
                raise CosmicError("the COSMIC window tracker is stopped")
            if self._c is not None:
                if all(h["done"] and h["id"] for h in self._ext.values()):
                    return self._c
            elif not self._running:
                if tried:
                    if isinstance(self._error, CosmicUnsupported):
                        raise CosmicUnsupported(str(self._error))
                    raise CosmicError(f"the COSMIC window list cannot be read: {self._error or 'disconnected'}")
                tried = self._running = True
                self._thread = threading.Thread(target=self._run, daemon=True)
                self._thread.start()
            left = deadline - time.monotonic()
            if left <= 0:
                raise CosmicError("the COSMIC window list cannot be read: the compositor did not send it "
                                  f"whole within {self._conn_timeout:g} s")
            self._changed.wait(left)

    def _bind_outputs(self, c: _Client) -> None:
        self._out_names = {gname: c.bind_version("wl_output", 4, name=gname)[0]
                           for iface, gname, _ in c.global_list if iface == "wl_output"}
        if XDG_OUTPUT_MGR in c.globals:
            xdg_mgr = c.bind_version(XDG_OUTPUT_MGR, 3)[0]
            for oid in self._out_names.values():
                xid = c.new_id()
                c.send(xdg_mgr, 1, struct.pack("=II", xid, oid))
                self._by_xid[xid] = oid
        c.roundtrip()
        for obj, op, args in c.events:
            if op != 0 or len(args) < 8:
                continue
            if obj in self._by_xid:
                self._origins[self._by_xid[obj]] = struct.unpack_from("=ii", args, 0)
                self._xdg_origins.add(self._by_xid[obj])
            elif obj in self._out_names.values() and obj not in self._xdg_origins:
                self._origins[obj] = struct.unpack_from("=ii", args, 0)
        c.events.clear()

    def _connect(self, c: _Client) -> None:
        if EXT_TOPLEVEL_LIST not in c.globals or COSMIC_INFO not in c.globals:
            raise CosmicUnsupported(f"missing {EXT_TOPLEVEL_LIST} or {COSMIC_INFO}")
        info_avail = next((ver for iface, _, ver in c.global_list if iface == COSMIC_INFO), 0)
        if info_avail < 2:
            raise CosmicUnsupported(f"{COSMIC_INFO} v{info_avail} < 2")
        self._bind_outputs(c)
        self._flist, _ = c.bind_version(EXT_TOPLEVEL_LIST, 1)
        self._cinfo, _ = c.bind_version(COSMIC_INFO, 3)
        self._mgr = c.bind_version(COSMIC_MANAGER, 4)[0] if COSMIC_MANAGER in c.globals else 0
        self._seat = c.bind_version("wl_seat", 5)[0] if "wl_seat" in c.globals else 0
        c.roundtrip()  # after it every open window is announced; _live_locked waits for their descriptions
        self._handle_events(c)

    def _forget_locked(self) -> None:
        self._c = None
        self._origins, self._by_xid, self._xdg_origins, self._out_names = {}, {}, set(), {}
        self._ext, self._cosmic_to_ext, self._cid_map, self._snapshot = {}, {}, {}, []
        self._flist = self._cinfo = self._mgr = self._seat = 0
        self._caps, self._caps_seen = set(), False

    def _rebuild_snapshot_locked(self) -> None:
        rows: list[dict] = []
        cid_map: dict[str, int] = {}
        for h in self._ext.values():
            if not h["id"]:
                continue
            geom = next(reversed(h["geoms"].values()), None)
            states = h["states"]
            x, y, w, hh = geom or (0, 0, 0, 0)
            row = {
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
            }
            if geom is None:
                row["unplaced"] = True  # it may be anywhere: not a window of size 0x0
            rows.append(row)
            if "cosmic_id" in h:
                cid_map[h["id"]] = h["cosmic_id"]
        self._snapshot = rows
        self._cid_map = cid_map

    def _place(self, h: dict, out_id: int, box: tuple[int, int, int, int]) -> None:
        """A window on two monitors gets its geometry once for each of them. The newest wins; one that puts
        the window elsewhere is old and goes, so that it does not come back when the newest monitor is left."""
        old = h["geoms"]
        old.pop(out_id, None)
        if out_id not in self._origins or box[2] <= 0 or box[3] <= 0:
            old.clear()
            return
        ox, oy = self._origins[out_id]
        new = (ox + box[0], oy + box[1], box[2], box[3])
        h["geoms"] = {**{o: g for o, g in old.items() if g == new}, out_id: new}

    def _moved_output_locked(self, oid: int, args: bytes) -> None:
        if self._origins.get(oid) != struct.unpack_from("=ii", args, 0):
            raise _OutputsChanged

    def _handle_events(self, c: _Client) -> None:
        new_ext: list[int] = []
        closed_ext: list[int] = []
        with self._lock:
            # cosmic-comp does not repeat output_enter and geometry for a wl_output bound later: start afresh
            if {gname for iface, gname, _ in c.global_list if iface == "wl_output"} != set(self._out_names):
                raise _OutputsChanged
            for obj, op, args in c.events:
                if obj == self._flist and op == 0 and len(args) >= 4:
                    hid = struct.unpack_from("=I", args, 0)[0]
                    self._ext[hid] = {
                        "ext_id": hid, "id": "", "title": "", "app": "",
                        "states": set(), "described": False, "geoms": {}, "done": False, "closed": False,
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
                    if op == 5 and len(args) >= 4:  # output_leave
                        h["geoms"].pop(struct.unpack_from("=I", args, 0)[0], None)
                    elif op == 8 and len(args) >= 4:
                        alen = struct.unpack_from("=I", args, 0)[0]
                        cnt = min(alen, max(0, len(args) - 4)) // 4
                        h["states"] = set(struct.unpack_from(f"={cnt}I", args, 4)) if cnt else set()
                        h["described"] = True
                    elif op == 9 and len(args) >= 20:
                        out_id, *box = struct.unpack_from("=Iiiii", args, 0)
                        self._place(h, out_id, tuple(box))
                elif obj in self._ext:
                    h = self._ext[obj]
                    if op == 0:
                        h["closed"] = True
                        closed_ext.append(obj)
                    elif op == 1:
                        # the first done may belong to title and app alone: state always comes with the rest
                        h["done"] = h["described"]
                    elif op == 2 and len(args) >= 4:
                        h["title"], _ = c.unpack_string(args, 0)
                    elif op == 3 and len(args) >= 4:
                        h["app"], _ = c.unpack_string(args, 0)
                    elif op == 4 and len(args) >= 4:
                        h["id"], _ = c.unpack_string(args, 0)
                elif obj in self._by_xid and op == 0 and len(args) >= 8:
                    self._moved_output_locked(self._by_xid[obj], args)
                elif obj in self._out_names.values() and op == 0 and len(args) >= 8 and obj not in self._xdg_origins:
                    self._moved_output_locked(obj, args)
            c.events.clear()
            for hid in new_ext:
                h = self._ext[hid]
                if h["closed"]:
                    continue
                cid = c.new_id()
                c.send(self._cinfo, 1, struct.pack("=II", cid, hid))
                h["cosmic_id"] = cid
                self._cosmic_to_ext[cid] = hid
            for hid in closed_ext:
                h = self._ext.pop(hid, None)
                if h is None:
                    continue
                cid = h.get("cosmic_id")
                if cid is not None:
                    self._cosmic_to_ext.pop(cid, None)
                    c.send(cid, 0)  # zcosmic_toplevel_handle_v1.destroy
                c.send(hid, 0)  # ext_foreign_toplevel_handle_v1.destroy
            self._rebuild_snapshot_locked()
            self._handled = c.synced
            self._changed.notify_all()

    def _session(self) -> None:
        """One connection, until it ends (raises) or stop()."""
        c = _Client(self._conn_timeout)
        try:
            self._connect(c)
            with self._lock:
                self._c, self._handled = c, 0
                self._changed.notify_all()
            while not self._stop_ev.is_set():
                r, _, _ = select.select([c.sock, self._wake_r], [], [])
                if self._wake_r in r:
                    break
                c.pump()
                self._handle_events(c)
        finally:
            with self._lock:
                self._forget_locked()
            c.close()

    def _run(self) -> None:
        error: Exception | None = None
        try:
            while not self._stop_ev.is_set():
                try:
                    self._session()
                except _OutputsChanged:
                    continue
        except Exception as e:
            error = e
        finally:
            with self._lock:
                self._error, self._running = error, False
                self._changed.notify_all()

    def windows(self) -> list[dict]:
        """The list as of now: whatever the compositor sent before its answer to our sync is in it. Without
        that a key could go to a closed app that has just got the focus."""
        deadline = time.monotonic() + self._conn_timeout
        with self._lock:
            while True:
                c = self._live_locked()
                cb = c.new_id()
                c.callbacks.add(cb)
                try:
                    c.send(1, 0, struct.pack("=I", cb))  # wl_display.sync
                except OSError:
                    pass  # the connection broke: its thread is about to notice
                while self._c is c and self._handled < cb:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise CosmicError("the COSMIC window list cannot be read: the compositor does not answer")
                    self._changed.wait(left)
                if self._c is c and self._live_locked() is c:
                    return [dict(w) for w in self._snapshot]

    def action(self, wid: str, action: str) -> None:
        op = _MGR_OP.get(action)
        if op is None:
            raise CosmicError(f"unsupported COSMIC window action: {action}")
        with self._lock:
            c = self._live_locked()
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
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._stop_ev.set()
            self._changed.notify_all()
        try:
            os.write(self._wake_w, b"x")
        except OSError:
            pass
        if self._thread is not None:
            self._thread.join(timeout=0.5)
            if self._thread.is_alive():
                return  # still connecting: it may yet look at the pipe
        for fd in (self._wake_w, self._wake_r):
            try:
                os.close(fd)
            except OSError:
                pass
