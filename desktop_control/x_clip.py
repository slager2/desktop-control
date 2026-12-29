"""Own an X11 selection from inside this process while a paste is on its way (ctypes, no GTK, no extra process).

xclip offers one form of the content only, so a clipboard manager cannot be told to forget it. This owner offers several
at once: the text and the mark KDE introduced for password managers, which Klipper, GPaste and CopyQ respect. It has an X
connection and a thread of its own, for the half second of one paste."""
from __future__ import annotations

import ctypes
import select
import threading
from ctypes import POINTER, byref, c_char_p, c_int, c_long, c_ulong, c_void_p

from .backends import xlib
from .clip_owner import ClipOwnerError

MAX_BYTES = 200_000  # more needs the INCR protocol: xclip has it
XA_ATOM = 4
SELECTION_CLEAR, SELECTION_REQUEST, SELECTION_NOTIFY = 29, 30, 31


class _Request(ctypes.Structure):
    _fields_ = [("type", c_int), ("serial", c_ulong), ("send_event", c_int), ("display", c_void_p), ("owner", c_ulong),
                ("requestor", c_ulong), ("selection", c_ulong), ("target", c_ulong), ("property", c_ulong), ("time", c_ulong)]


class _Notify(ctypes.Structure):
    _fields_ = [("type", c_int), ("serial", c_ulong), ("send_event", c_int), ("display", c_void_p), ("requestor", c_ulong),
                ("selection", c_ulong), ("target", c_ulong), ("property", c_ulong), ("time", c_ulong)]


class _Event(ctypes.Union):
    _fields_ = [("type", c_int), ("request", _Request), ("notify", _Notify), ("pad", c_long * 24)]


def _setup(x11) -> None:
    D = c_void_p
    for name, args, res in (
            ("XCreateSimpleWindow", [D, c_ulong, c_int, c_int, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, c_ulong, c_ulong], c_ulong),
            ("XSetSelectionOwner", [D, c_ulong, c_ulong, c_ulong], c_int), ("XGetSelectionOwner", [D, c_ulong], c_ulong),
            ("XConnectionNumber", [D], c_int), ("XPending", [D], c_int), ("XNextEvent", [D, POINTER(_Event)], c_int),
            ("XChangeProperty", [D, c_ulong, c_ulong, c_ulong, c_int, c_int, c_char_p, c_int], c_int),
            ("XSendEvent", [D, c_ulong, c_int, c_long, POINTER(_Event)], c_int)):
        fn = getattr(x11, name)
        fn.argtypes, fn.restype = args, res


class XClipOwner:
    """Owns `selection` ("clipboard" or "primary") from the constructor's return until release() or until someone copies."""

    def __init__(self, offers: dict[str, bytes], selection: str = "clipboard"):
        if max(map(len, offers.values())) > MAX_BYTES:
            raise ClipOwnerError("too long for one piece")
        self.xl = xl = xlib.open_display()
        if xl is None:
            raise ClipOwnerError("cannot open the display")
        self._end = threading.Event()
        try:
            _setup(xl.x11)
            self.offers = {xl.atom(name): data for name, data in offers.items()}
            self.targets, self.selection = xl.atom("TARGETS"), xl.atom(selection.upper())
            self.win = xl.x11.XCreateSimpleWindow(xl.dpy, xl.root, 0, 0, 1, 1, 0, 0, 0)
            xl.x11.XSetSelectionOwner(xl.dpy, self.selection, self.win, 0)
            if not self.owns():
                raise ClipOwnerError("could not take the clipboard")
            self.thread = threading.Thread(target=self._serve, name="clipboard-owner", daemon=True)
            self.thread.start()
        except BaseException:
            xl.close()
            raise

    def owns(self) -> bool:
        with self.xl.lock:
            return self.xl.alive and int(self.xl.x11.XGetSelectionOwner(self.xl.dpy, self.selection)) == self.win

    def release(self) -> None:
        """Let go; if the selection is still ours, it becomes empty."""
        self._end.set()
        self.thread.join(2)
        self.xl.close()

    def _serve(self) -> None:
        xl, fd = self.xl, self.xl.x11.XConnectionNumber(self.xl.dpy)
        while not self._end.is_set() and xl.alive:
            with xl.lock:  # owns() may have read events into the queue: ask Xlib, not only the socket
                while xl.alive and xl.x11.XPending(xl.dpy):
                    ev = _Event()
                    xl.x11.XNextEvent(xl.dpy, byref(ev))
                    if ev.type == SELECTION_REQUEST:
                        self._answer(ev.request)
            select.select([fd], [], [], 0.02)

    def _answer(self, r: _Request) -> None:
        x11, dpy, where = self.xl.x11, self.xl.dpy, r.property or r.target  # no property: a client of the old kind
        if r.target == self.targets:
            names = (c_ulong * (len(self.offers) + 1))(self.targets, *self.offers)
            x11.XChangeProperty(dpy, r.requestor, where, XA_ATOM, 32, 0, ctypes.cast(names, c_char_p), len(names))
        elif r.target in self.offers:
            data = self.offers[r.target]
            x11.XChangeProperty(dpy, r.requestor, where, r.target, 8, 0, data, len(data))
        else:
            where = 0  # refused
        out = _Event()
        out.notify = _Notify(SELECTION_NOTIFY, 0, 1, dpy, r.requestor, r.selection, r.target, where, r.time)
        x11.XSendEvent(dpy, r.requestor, 0, 0, byref(out))
        x11.XFlush(dpy)
