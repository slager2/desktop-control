"""Thin ctypes wrapper over libX11 + libXtst: synthetic input (XTest), the pointer, EWMH window
properties. Replaces one xdotool/xprop process per action with in-process calls.

One Display connection, every call under one lock (Xlib connections are not thread-safe).
X protocol errors (BadWindow from a window that closed mid-call, ...) must never kill the server:
a process-wide error handler records and ignores them, and every query checks its own status.
A lost connection (X server gone) marks the display dead where libX11 lets us (XSetIOErrorExitHandler,
libX11 >= 1.7); callers then fall back to the xdotool path.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import threading
from ctypes import POINTER, byref, c_char_p, c_int, c_long, c_ubyte, c_uint, c_ulong, c_void_p

Window = c_ulong
Atom = c_ulong
KeySym = c_ulong
XA_ANY = 0  # AnyPropertyType
SUCCESS = 0

MOD_KEYSYMS = {"ctrl": "Control_L", "alt": "Alt_L", "shift": "Shift_L", "super": "Super_L"}
# Everything that counts as a held modifier for the --clearmodifiers equivalent.
ALL_MOD_KEYSYMS = ("Control_L", "Control_R", "Shift_L", "Shift_R", "Alt_L", "Alt_R", "Super_L", "Super_R",
                   "Meta_L", "Meta_R", "Hyper_L", "Hyper_R", "ISO_Level3_Shift")


class XErrorEvent(ctypes.Structure):
    _fields_ = [("type", c_int), ("display", c_void_p), ("resourceid", c_ulong), ("serial", c_ulong),
                ("error_code", c_ubyte), ("request_code", c_ubyte), ("minor_code", c_ubyte)]


class XClassHint(ctypes.Structure):
    _fields_ = [("res_name", c_void_p), ("res_class", c_void_p)]


_ERROR_HANDLER = ctypes.CFUNCTYPE(c_int, c_void_p, POINTER(XErrorEvent))
_IO_HANDLER = ctypes.CFUNCTYPE(c_int, c_void_p)
_IO_EXIT_HANDLER = ctypes.CFUNCTYPE(None, c_void_p, c_void_p)

errors: list[int] = []  # error codes seen by the handler (last few), for diagnostics


def _on_error(dpy, ev) -> int:
    try:
        errors.append(int(ev.contents.error_code))
        del errors[:-20]
    except Exception:
        pass
    return 0  # ignore: BadWindow, BadMatch, BadAtom... never abort the process


_dead: set[int] = set()  # Display pointers whose connection broke


def _on_io_error(dpy) -> int:
    _dead.add(int(dpy or 0))
    return 0


def _on_io_exit(dpy, _data) -> None:
    _dead.add(int(dpy or 0))  # returning (instead of exit()) leaves the display unusable, not the process dead


# Kept referenced for the life of the process: libX11 calls them from C.
_error_cb, _io_cb, _io_exit_cb = _ERROR_HANDLER(_on_error), _IO_HANDLER(_on_io_error), _IO_EXIT_HANDLER(_on_io_exit)


def survive(x11, dpy) -> None:
    """For a connection opened elsewhere: when the X server goes away, libX11 must not end our process."""
    x11.XSetIOErrorHandler.argtypes, x11.XSetIOErrorHandler.restype = [_IO_HANDLER], c_void_p
    x11.XSetIOErrorHandler(_io_cb)
    if hasattr(x11, "XSetIOErrorExitHandler"):
        x11.XSetIOErrorExitHandler.argtypes, x11.XSetIOErrorExitHandler.restype = [c_void_p, _IO_EXIT_HANDLER, c_void_p], None
        x11.XSetIOErrorExitHandler(dpy, _io_exit_cb, None)


def lost(dpy) -> bool:
    return int(dpy or 0) in _dead


def _load(name: str, soname: str):
    return ctypes.cdll.LoadLibrary(ctypes.util.find_library(name) or soname)


def _setup(x11, xtst) -> None:
    def f(lib, name, argtypes, restype=c_int):
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = argtypes, restype
    D = c_void_p
    f(x11, "XOpenDisplay", [c_char_p], D)
    f(x11, "XCloseDisplay", [D])
    f(x11, "XDefaultRootWindow", [D], Window)
    f(x11, "XFlush", [D])
    f(x11, "XSync", [D, c_int])
    f(x11, "XStringToKeysym", [c_char_p], KeySym)
    f(x11, "XKeysymToKeycode", [D, KeySym], c_ubyte)
    f(x11, "XkbKeycodeToKeysym", [D, c_ubyte, c_int, c_int], KeySym)
    f(x11, "XQueryPointer", [D, Window, POINTER(Window), POINTER(Window), POINTER(c_int), POINTER(c_int),
                             POINTER(c_int), POINTER(c_int), POINTER(c_uint)])
    f(x11, "XQueryKeymap", [D, ctypes.c_char * 32])
    f(x11, "XInternAtom", [D, c_char_p, c_int], Atom)
    f(x11, "XGetAtomName", [D, Atom], c_void_p)
    f(x11, "XGetWindowProperty", [D, Window, Atom, c_long, c_long, c_int, Atom, POINTER(Atom), POINTER(c_int),
                                  POINTER(c_ulong), POINTER(c_ulong), POINTER(c_void_p)])
    f(x11, "XFree", [c_void_p])
    f(x11, "XGetClassHint", [D, Window, POINTER(XClassHint)])
    f(x11, "XGetGeometry", [D, Window, POINTER(Window), POINTER(c_int), POINTER(c_int), POINTER(c_uint),
                            POINTER(c_uint), POINTER(c_uint), POINTER(c_uint)])
    f(x11, "XTranslateCoordinates", [D, Window, Window, c_int, c_int, POINTER(c_int), POINTER(c_int),
                                     POINTER(Window)])
    f(x11, "XSetErrorHandler", [_ERROR_HANDLER], c_void_p)
    f(x11, "XSetIOErrorHandler", [_IO_HANDLER], c_void_p)
    if hasattr(x11, "XSetIOErrorExitHandler"):
        f(x11, "XSetIOErrorExitHandler", [D, _IO_EXIT_HANDLER, c_void_p], None)
    f(xtst, "XTestQueryExtension", [D, POINTER(c_int), POINTER(c_int), POINTER(c_int), POINTER(c_int)])
    f(xtst, "XTestFakeMotionEvent", [D, c_int, c_int, c_int, c_ulong])
    f(xtst, "XTestFakeButtonEvent", [D, c_uint, c_int, c_ulong])
    f(xtst, "XTestFakeKeyEvent", [D, c_uint, c_int, c_ulong])


class XDisplay:
    """One X connection. Every public method takes the lock; queries return None when a window is
    gone (or the property is missing) instead of raising."""

    def __init__(self, x11, xtst, dpy: int) -> None:
        self.x11, self.xtst, self.dpy = x11, xtst, dpy
        self.lock = threading.RLock()
        self.root = x11.XDefaultRootWindow(dpy)
        self._atoms: dict[str, int] = {}
        self._atom_names: dict[int, str] = {}

    @property
    def alive(self) -> bool:
        return bool(self.dpy) and self.dpy not in _dead

    # ---------------- input ----------------
    def motion(self, x: int, y: int) -> None:
        with self.lock:
            self.xtst.XTestFakeMotionEvent(self.dpy, -1, int(x), int(y), 0)  # -1: the pointer's screen
            self.x11.XFlush(self.dpy)

    def button(self, b: int, down: bool) -> None:
        with self.lock:
            self.xtst.XTestFakeButtonEvent(self.dpy, int(b), 1 if down else 0, 0)
            self.x11.XFlush(self.dpy)

    def key(self, keycode: int, down: bool) -> None:
        with self.lock:
            self.xtst.XTestFakeKeyEvent(self.dpy, int(keycode), 1 if down else 0, 0)
            self.x11.XFlush(self.dpy)

    def sync(self) -> None:
        """Wait until the server processed everything sent so far (ordering against other clients)."""
        with self.lock:
            self.x11.XSync(self.dpy, 0)

    def keysym(self, name: str) -> int:
        return int(self.x11.XStringToKeysym(name.encode()))

    def keycode(self, name: str) -> tuple[int, bool] | None:
        """(keycode, needs Shift) for a key name (keysym name or one character) in the current
        layout's first group; None when the layout has no plain or shifted key for it."""
        ks = self.keysym(name)
        if not ks and len(name) == 1:
            ks = ord(name) if 0x20 <= ord(name) <= 0x7E or 0xA0 <= ord(name) <= 0xFF else 0x1000000 + ord(name)
        if not ks:
            return None
        with self.lock:
            kc = int(self.x11.XKeysymToKeycode(self.dpy, ks))
            if not kc:
                return None
            for level, shift in ((0, False), (1, True)):
                if int(self.x11.XkbKeycodeToKeysym(self.dpy, kc, 0, level)) == ks:
                    return kc, shift
        return None  # only on another group/level (AltGr, second layout): let xdotool handle it

    def pressed_keycodes(self) -> set[int]:
        """Keys down right now, physically or synthetically (XQueryKeymap)."""
        buf = (ctypes.c_char * 32)()
        with self.lock:
            self.x11.XQueryKeymap(self.dpy, buf)
        raw = bytes(buf)
        return {i * 8 + b for i in range(32) for b in range(8) if raw[i] >> b & 1}

    def pressed_buttons(self) -> list[int]:
        """Mouse buttons 1-5 down right now."""
        w, i, mask = Window(), c_int(), c_uint()
        with self.lock:
            self.x11.XQueryPointer(self.dpy, self.root, byref(w), byref(w), byref(i), byref(i), byref(i), byref(i), byref(mask))
        return [b for b in range(1, 6) if mask.value >> (7 + b) & 1]

    def modifier_keycodes(self) -> set[int]:
        out = set()
        for name in ALL_MOD_KEYSYMS:
            kc = self.keycode(name)
            if kc:
                out.add(kc[0])
        return out

    # ---------------- queries ----------------
    def pointer(self) -> tuple[int, int] | None:
        r, c = Window(), Window()
        rx, ry, wx, wy, mask = c_int(), c_int(), c_int(), c_int(), c_uint()
        with self.lock:
            ok = self.x11.XQueryPointer(self.dpy, self.root, byref(r), byref(c), byref(rx), byref(ry),
                                        byref(wx), byref(wy), byref(mask))
        return (rx.value, ry.value) if ok else None

    def atom(self, name: str) -> int:
        a = self._atoms.get(name)
        if a is None:
            with self.lock:
                a = self._atoms[name] = int(self.x11.XInternAtom(self.dpy, name.encode(), 0))
        return a

    def atom_name(self, a: int) -> str:
        n = self._atom_names.get(a)
        if n is None:
            with self.lock:
                p = self.x11.XGetAtomName(self.dpy, a)
                n = ctypes.string_at(p).decode(errors="replace") if p else ""
                if p:
                    self.x11.XFree(p)
            self._atom_names[a] = n
        return n

    def prop(self, w: int, name: str) -> tuple[int, int, bytes] | None:
        """(type atom, format, raw items) of a window property, None if missing or the window is gone.
        Format-32 items come back as C longs (8 bytes on 64-bit), as Xlib returns them."""
        atype, afmt, n, after, data = Atom(), c_int(), c_ulong(), c_ulong(), c_void_p()
        with self.lock:
            st = self.x11.XGetWindowProperty(self.dpy, w, self.atom(name), 0, 1 << 20, 0, XA_ANY, byref(atype),
                                             byref(afmt), byref(n), byref(after), byref(data))
            if st != SUCCESS:
                return None
            try:
                if not atype.value or not data.value:
                    return None
                size = {8: 1, 16: ctypes.sizeof(ctypes.c_short), 32: ctypes.sizeof(c_long)}.get(afmt.value, 1)
                return atype.value, afmt.value, ctypes.string_at(data.value, n.value * size)
            finally:
                if data.value:
                    self.x11.XFree(data)

    def prop_ints(self, w: int, name: str) -> list[int] | None:
        """CARDINAL/WINDOW/ATOM property as unsigned 32-bit values."""
        p = self.prop(w, name)
        if p is None or p[1] != 32:
            return None
        arr = (c_ulong * (len(p[2]) // ctypes.sizeof(c_ulong))).from_buffer_copy(p[2])
        return [v & 0xFFFFFFFF for v in arr]

    def prop_atoms(self, w: int, name: str) -> list[str]:
        return [self.atom_name(a) for a in self.prop_ints(w, name) or []]

    def prop_text(self, w: int, name: str) -> str | None:
        p = self.prop(w, name)
        if p is None or p[1] != 8:
            return None
        raw = p[2].split(b"\0", 1)[0]
        try:
            return raw.decode()
        except UnicodeDecodeError:
            return raw.decode("latin-1")

    def active_window(self) -> int:
        v = self.prop_ints(self.root, "_NET_ACTIVE_WINDOW")
        return v[0] if v else 0

    def client_list(self) -> list[int] | None:
        """_NET_CLIENT_LIST, None without an EWMH window manager."""
        return self.prop_ints(self.root, "_NET_CLIENT_LIST")

    def class_hint(self, w: int) -> tuple[str, str] | None:
        h = XClassHint()
        with self.lock:
            if not w or not self.x11.XGetClassHint(self.dpy, w, byref(h)):
                return None
            try:
                return tuple(ctypes.string_at(p).decode(errors="replace") if p else ""
                             for p in (h.res_name, h.res_class))
            finally:
                for p in (h.res_name, h.res_class):
                    if p:
                        self.x11.XFree(p)

    def geometry(self, w: int) -> tuple[int, int, int, int] | None:
        """Absolute (x, y, w, h) like `xwininfo -root -tree` prints it: outer corner (border
        included) translated to root coordinates, inner size."""
        r, gx, gy, gw, gh, bw, depth = Window(), c_int(), c_int(), c_uint(), c_uint(), c_uint(), c_uint()
        ax, ay, child = c_int(), c_int(), Window()
        with self.lock:
            if not self.x11.XGetGeometry(self.dpy, w, byref(r), byref(gx), byref(gy), byref(gw), byref(gh),
                                         byref(bw), byref(depth)):
                return None
            b = int(bw.value)
            if not self.x11.XTranslateCoordinates(self.dpy, w, r.value, -b, -b, byref(ax), byref(ay), byref(child)):
                return None
        return ax.value, ay.value, int(gw.value), int(gh.value)

    def windows_at(self, x: int, y: int) -> list[int]:
        """The windows a click at root (x, y) goes through, outermost first; the root itself is left out.
        The X server answers, so stacking and windows that let the pointer through are accounted for."""
        chain, w = [], self.root
        ax, ay, child = c_int(), c_int(), Window()
        with self.lock:
            while len(chain) < 50 and self.x11.XTranslateCoordinates(self.dpy, self.root, w, x, y, byref(ax), byref(ay),
                                                                     byref(child)) and child.value:
                w = int(child.value)
                chain.append(w)
        return chain

    def root_size(self) -> tuple[int, int] | None:
        g = self.geometry(self.root)
        return (g[2], g[3]) if g else None

    def close(self) -> None:
        with self.lock:
            if self.dpy and self.alive:
                self.x11.XCloseDisplay(self.dpy)
            self.dpy = 0


_install_lock = threading.Lock()
_installed = False


def open_display(name: str | None = None) -> XDisplay | None:
    """Open the display with XTest available, or None (libs missing, no display, no XTEST)."""
    global _installed
    try:
        x11, xtst = _load("X11", "libX11.so.6"), _load("Xtst", "libXtst.so.6")
        _setup(x11, xtst)
    except (OSError, AttributeError):
        return None
    with _install_lock:
        if not _installed:
            x11.XSetErrorHandler(_error_cb)
            x11.XSetIOErrorHandler(_io_cb)
            _installed = True
    dpy = x11.XOpenDisplay(name.encode() if name else None)
    if not dpy:
        return None
    if hasattr(x11, "XSetIOErrorExitHandler"):
        x11.XSetIOErrorExitHandler(dpy, _io_exit_cb, None)
    a, b, c, d = c_int(), c_int(), c_int(), c_int()
    if not xtst.XTestQueryExtension(dpy, byref(a), byref(b), byref(c), byref(d)):
        x11.XCloseDisplay(dpy)
        return None
    return XDisplay(x11, xtst, dpy)
