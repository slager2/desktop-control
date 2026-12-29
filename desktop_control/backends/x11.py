"""X11 backend: XTest through ctypes (input, xlib.py; xdotool when libXtst is missing or the display
cannot be opened), xclip (clipboard), wmctrl/xprop/xwininfo (windows), AT-SPI (accessibility, through
atspi.py under the system python), libXss (idle time).

Held modifiers (the xdotool --clearmodifiers equivalent): before a key combo, modifiers that are down
(the human holding Ctrl, or one left stuck) are released and NOT pressed again afterwards. Re-pressing
a synthetic modifier the human may have let go of meanwhile would leave it stuck, which is worse than
the human having to press it again. Modifiers and buttons we press ourselves are always released.

type_text pastes through the clipboard (PRIMARY in xterm/urxvt), so newlines arrive as pasted
text: most apps insert a line break. In a terminal (TERMINALS/LEGACY_TERMINALS) a pasted "\n" would
run the line, so there text with newlines is refused, except one trailing "\n": the line is pasted
without it and Return is pressed, which runs it deliberately. Send multi-line commands line by line.
"""
from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import functools
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path

from PIL import Image

from .. import bg_screen, clipboard, deps, desktop_entry
from ..a11y import sanitize
from ..apps import LEGACY_TERMINALS, TERMINALS, chromium_running, is_chromium_like
from ..apps import list_procs as _procs
from ..atspi_client import call as atspi_call
from ..atspi_client import sys_py
from ..clip_owner import ClipOwner, ClipOwnerError
from ..keys import NAMED, PUNCT_NAMES, split
from ..x_clip import XClipOwner
from . import xlib
from .base import SECRET_CLEARED, SECRET_GONE, SECRET_HINT, Backend, BackendError, terminal_line

X_KEYS = {"ctrl": "ctrl", "alt": "alt", "shift": "shift", "super": "super"}
BUTTONS = {"left": 1, "middle": 2, "right": 3}
SCROLL = {"up": 4, "down": 5, "left": 6, "right": 7}
CLICK_DELAY, SCROLL_DELAY, KEY_GAP = 0.08, 0.03, 0.012  # s between repeats / combos (xdotool: 80, 30 ms)


def atspi_path() -> Path:
    here = Path(__file__).resolve().parents[1] / "atspi.py"
    return here if here.exists() else Path(__file__).resolve().parents[2] / "atspi.py"


def x11_env() -> None:
    """MCP clients may start us with a minimal environment: find the X display ourselves."""
    if not os.environ.get("DISPLAY"):
        d = Path("/tmp/.X11-unix")
        socks = sorted(d.glob("X*")) if d.is_dir() else []
        os.environ["DISPLAY"] = ":" + socks[0].name[1:] if socks else ":0"
    if not os.environ.get("XAUTHORITY"):
        uid = os.getuid()
        run_dir = Path(f"/run/user/{uid}")
        for c in (Path.home() / ".Xauthority", run_dir / "gdm/Xauthority",
                  *run_dir.glob(".mutter-Xwaylandauth*"), *run_dir.glob("xauth_*")):
            if c.exists():
                os.environ["XAUTHORITY"] = str(c)
                break


def run(*cmd: str, stdin: bytes | None = None, timeout: float = 15, check: bool = True) -> str:
    """Short command with captured output. Never for programs that fork daemons (xclip, apps)."""
    try:
        p = subprocess.run(cmd, input=stdin, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise BackendError(f"{cmd[0]} did not respond within {timeout:g} s")
    except FileNotFoundError:
        raise BackendError(f"{cmd[0]} is not installed, run doctor")
    out, err = p.stdout.decode(errors="replace"), p.stderr.decode(errors="replace")
    if check and p.returncode != 0:
        raise BackendError(f"{cmd[0]}: {(err or out).strip()[:300]}")
    return out


def xdo(*args: str) -> None:
    """xdotool that fails loudly: it exits 0 on unknown key names and only warns."""
    try:
        p = subprocess.run(("xdotool",) + args, capture_output=True, timeout=15)
    except subprocess.TimeoutExpired:
        raise BackendError("xdotool did not respond")
    except FileNotFoundError:
        raise BackendError(f"xdotool is not installed: {deps.advice(['xdotool'])}")
    err = p.stderr.decode(errors="replace")
    if p.returncode != 0 or "No such key" in err or "Invalid" in err:
        raise BackendError(f"xdotool: {err.strip()[:300] or 'error'}")


def _keysym_checker():
    """XStringToKeysym from libX11 (no display needed): tells which names xdotool will accept."""
    try:
        x11 = ctypes.cdll.LoadLibrary(ctypes.util.find_library("X11") or "libX11.so.6")
        x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
        x11.XStringToKeysym.restype = ctypes.c_ulong
        return lambda name: x11.XStringToKeysym(name.encode()) != 0
    except (OSError, AttributeError):
        return None


_is_keysym = _keysym_checker()


def check_key(k: str) -> None:
    """Raise on a key name xdotool would reject. Canonical names (keys.py) are X keysyms already."""
    if len(k) == 1 or k in NAMED or k in PUNCT_NAMES:
        return
    if _is_keysym is not None and not _is_keysym(k):
        raise BackendError(f'unknown key "{k}"')


# One line of `xwininfo -root -tree`: id, name, "WxH+x+y  +absx+absy" at the end.
_TREE_LINE = re.compile(r"^\s*(0x[0-9a-fA-F]+)\b.*?\s(\d+)x(\d+)[+-]-?\d+[+-]-?\d+\s+\+(-?\d+)\+(-?\d+)\s*$")


_HEX_ID = re.compile(r"0x[0-9a-fA-F]+")


def parse_tree_geometry(out: str) -> dict[int, tuple[int, int, int, int]]:
    """`xwininfo -root -tree` output -> {window id: (abs x, abs y, w, h)} for every window in it."""
    geo = {}
    for line in out.splitlines():
        m = _TREE_LINE.match(line)
        if m:
            wid, w, h, x, y = m.groups()
            geo[int(wid, 16)] = (int(x), int(y), int(w), int(h))
    return geo


def parse_xprop_props(out: str) -> dict[str, str]:
    """`xprop -id W ATOM1 ATOM2` output -> {"ATOM1": "values...", ...} ("" if not set)."""
    props = {}
    for line in out.split("\n"):  # not splitlines(): U+2028 inside a quoted title is not a line end
        name, sep, val = line.partition("=")
        key = name.split("(")[0].split(":")[0].strip()
        if key:
            props[key] = val.strip() if sep else ""
    return props


_XPROP_STR = re.compile(r'"((?:[^"\\]|\\.)*)"')
_ESC = {"n": b"\n", "t": b"\t", "r": b"\r"}


def xprop_strings(val: str) -> list[str]:
    """Quoted strings of an xprop value -> text. xprop escapes '"', '\\' and control chars, and in
    a non-UTF-8 locale prints UTF-8 bytes as octal escapes (\\320\\237): rebuild the bytes, decode."""
    res = []
    for m in _XPROP_STR.finditer(val):
        s, buf, i = m.group(1), bytearray(), 0
        while i < len(s):
            c = s[i]
            if c != "\\" or i + 1 >= len(s):
                buf += c.encode()
                i += 1
                continue
            octal = re.match(r"[0-7]{1,3}", s[i + 1:])
            if octal:
                buf.append(int(octal.group(), 8) & 0xFF)
                i += 1 + len(octal.group())
            else:
                buf += _ESC.get(s[i + 1], s[i + 1].encode())
                i += 2
        res.append(buf.decode(errors="replace"))
    return res


A11Y_ENV = {"ACCESSIBILITY_ENABLED": "1", "GNOME_ACCESSIBILITY": "1"}


def spawn(*cmd: str) -> subprocess.Popen:
    """Start a GUI program fully detached (inherited pipes would make our calls hang), without a
    shell, with accessibility switched on in its environment (gtk-launch passes it through)."""
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True, env={**os.environ, **A11Y_ENV})


RESTART_NOTE = (". The browser was already running: the new window opened in the old process, and the web page"
                " accessibility flag was not applied. To see pages through the accessibility tree,"
                " restart the browser fully: close all its windows and launch it again.")


ONE_COPY_NOTE = (". It uses the human's own settings and accounts. If no window appears here, the app allows one copy and that one runs on the human's screen:"
                 " say so, do not start it again")

_ATOMS = ("_NET_WM_WINDOW_TYPE", "_NET_WM_STATE", "WM_CLASS", "_NET_WM_NAME", "WM_NAME")


def class_and_title(props: dict[str, str]) -> tuple[str | None, str | None]:
    """("instance.Class", title) from xprop properties; None where a property is missing."""
    classes = xprop_strings(props.get("WM_CLASS", ""))
    names = xprop_strings(props.get("_NET_WM_NAME", "")) or xprop_strings(props.get("WM_NAME", ""))
    return (".".join(classes) if classes else None), (names[0] if names else None)


_MON_KEYS = ("left", "top", "width", "height")


def mon_dict(m) -> dict:
    """One mss monitor as a plain dict: a dict in mss 10, possibly an object in mss 11 (never dict(m))."""
    try:
        return {k: int(m[k]) for k in _MON_KEYS}
    except (TypeError, KeyError):
        return {k: int(getattr(m, k)) for k in _MON_KEYS}


class _XSSInfo(ctypes.Structure):
    _fields_ = [("window", ctypes.c_ulong), ("state", ctypes.c_int), ("kind", ctypes.c_int),
                ("til_or_since", ctypes.c_ulong), ("idle", ctypes.c_ulong), ("eventMask", ctypes.c_ulong)]


class _SyncValue(ctypes.Structure):
    _fields_ = [("hi", ctypes.c_int), ("lo", ctypes.c_uint)]


class _SystemCounter(ctypes.Structure):
    _fields_ = [("name", ctypes.c_char_p), ("counter", ctypes.c_ulong), ("resolution", _SyncValue)]


class InputClock:
    """The time of the last real input, from the idle counter of each device (XSync).

    A program that puts off the screen saver (Chrome soon after its start, a video player) sets the common idle
    clock to zero, and with it the counters of ALL devices, untouched ones too. Input sets only those of the device
    it came from. So the largest counter tells when all were last set together, and only a smaller one is input.
    Input that came just before such a reset, with no look in between, cannot be told any more."""
    SLACK = 30  # ms between the first and the last counter of one look

    def __init__(self) -> None:
        self.last: int | None = None  # server time of the last input known

    def idle(self, now: int, devices: list[int]) -> int:
        together = max(devices)
        own = [d for d in devices if d < together - self.SLACK]
        if own:
            self.last = max(now - min(own), self.last if self.last is not None else now - together)
        elif self.last is None:
            self.last = now - together
        return max(0, now - self.last)


def _device_idle_reader():
    """idle_ms() by InputClock; None where the X server has no counters of single devices."""
    look = _device_looker(os.environ.get("DISPLAY", ""))
    if look is None:
        return None
    clock = InputClock()

    def idle_ms() -> int | None:
        seen = look()
        return None if seen is None else clock.idle(*seen)
    return idle_ms if idle_ms() is not None else None


@functools.lru_cache(maxsize=None)
def _device_looker(display: str):
    """What reads the counters, over one connection for the whole process: the X server takes 256 clients in all."""
    try:
        x11 = ctypes.cdll.LoadLibrary(ctypes.util.find_library("X11") or "libX11.so.6")
        ext = ctypes.cdll.LoadLibrary(ctypes.util.find_library("Xext") or "libXext.so.6")
        p_int = ctypes.POINTER(ctypes.c_int)
        x11.XOpenDisplay.restype = ctypes.c_void_p
        ext.XSyncInitialize.argtypes = [ctypes.c_void_p, p_int, p_int]
        ext.XSyncListSystemCounters.argtypes = [ctypes.c_void_p, p_int]
        ext.XSyncListSystemCounters.restype = ctypes.POINTER(_SystemCounter)
        ext.XSyncFreeSystemCounterList.argtypes = [ctypes.POINTER(_SystemCounter)]
        ext.XSyncFreeSystemCounterList.restype = None
        ext.XSyncQueryCounter.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_SyncValue)]
        dpy = x11.XOpenDisplay(None)
        n, m = ctypes.c_int(), ctypes.c_int()
        if not dpy or not ext.XSyncInitialize(dpy, ctypes.byref(n), ctypes.byref(m)):
            return None
        xlib.survive(x11, dpy)

        def look() -> tuple[int, list[int]] | None:
            """(server time, idle ms of every device). Listed anew each time: devices come and go."""
            if xlib.lost(dpy):
                return None
            found = ext.XSyncListSystemCounters(dpy, ctypes.byref(n))
            if not found or xlib.lost(dpy):
                return None
            try:
                now, devices = None, []
                for i in range(n.value):
                    name, v = found[i].name or b"", _SyncValue()
                    if name == b"SERVERTIME" or name.startswith(b"DEVICEIDLETIME"):
                        if ext.XSyncQueryCounter(dpy, found[i].counter, ctypes.byref(v)):
                            value = (v.hi << 32) + v.lo
                            if name == b"SERVERTIME":
                                now = value
                            else:
                                devices.append(value)
                return None if now is None or len(devices) < 4 else (now, devices)
            finally:
                ext.XSyncFreeSystemCounterList(found)
        return look
    except (OSError, AttributeError):
        return None


def _idle_reader():
    """How long nobody has used mouse or keyboard, in ms; by device if possible, else the common idle clock."""
    common, single = _common_idle_reader(os.environ.get("DISPLAY", "")), _device_idle_reader()
    if single is None:
        return common

    def idle_ms() -> int | None:
        ms = single()
        return ms if ms is not None or common is None else common()
    return idle_ms


@functools.lru_cache(maxsize=None)
def _common_idle_reader(display: str):
    try:
        x11 = ctypes.cdll.LoadLibrary(ctypes.util.find_library("X11") or "libX11.so.6")
        xss = ctypes.cdll.LoadLibrary(ctypes.util.find_library("Xss") or "libXss.so.1")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        xss.XScreenSaverAllocInfo.restype = ctypes.POINTER(_XSSInfo)
        xss.XScreenSaverQueryInfo.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_XSSInfo)]
        dpy = x11.XOpenDisplay(None)
        if not dpy:
            return None
        root, info = x11.XDefaultRootWindow(dpy), xss.XScreenSaverAllocInfo()
        xlib.survive(x11, dpy)

        def idle_ms() -> int | None:
            if xlib.lost(dpy) or not xss.XScreenSaverQueryInfo(dpy, root, info) or xlib.lost(dpy):
                return None
            return int(info.contents.idle)
        return idle_ms
    except OSError:
        return None


RELEASE_LOCK_WAIT = 1.0  # s


class X11Backend(Backend):
    name = "x11"
    types_newlines = False  # the clipboard, in one paste
    doctor_covers_screenshot = True
    doctor_covers_takeover = True  # doctor() reports the libXss idle detector
    cursor_is_real = True  # xdotool getmouselocation reads the real pointer
    active_is_known = True  # _NET_ACTIVE_WINDOW (Xlib, or xdotool getactivewindow)
    _xl: xlib.XDisplay | None = None  # in-process Xlib/XTest; None: the xdotool/xprop path

    def __init__(self) -> None:
        x11_env()
        import mss
        self._mss_cls = getattr(mss, "MSS", None) or mss.mss
        self._idle = _idle_reader()
        self._sys_py = os.environ.get("DESKTOP_SYSTEM_PYTHON", "/usr/bin/python3")
        if os.environ.get("DESKTOP_X11_XDOTOOL") != "1":  # escape hatch: force the subprocess path
            self._xl = xlib.open_display()

    def _x(self) -> xlib.XDisplay | None:
        """The Xlib connection while it works; None means use xdotool/xprop."""
        xl = self._xl
        return xl if xl is not None and xl.alive else None

    def close(self) -> None:
        """Let go of the connections (an X server takes 256 clients in all). What still uses this object goes through xdotool."""
        if self._xl is not None:
            self._xl.close()
        tl = self._local()
        if getattr(tl, "mss", None) is not None:
            with contextlib.suppress(Exception):
                tl.mss.close()
            tl.mss = None

    def input_path(self) -> str:
        return "XTest (libXtst, in process)" if self._x() else "xdotool (subprocess)"

    # ---------------- screen ----------------
    # One mss instance per thread (mss is not thread-safe; opening one costs ~5 ms), recreated after
    # an error or when the root window size (the monitor layout) changes.
    def _local(self) -> threading.local:
        tl = self.__dict__.get("_tls")
        if tl is None:
            tl = self.__dict__.setdefault("_tls", threading.local())
        return tl

    def _layout(self):
        xl = self._x()
        try:
            return xl.root_size() if xl else None
        except Exception:
            return None

    def _mss(self, renew: bool = False):
        tl, key = self._local(), self._layout()
        s = getattr(tl, "mss", None)
        if s is not None and (renew or getattr(tl, "key", None) != key):
            try:
                s.close()
            except Exception:
                pass
            s = None
        if s is None:
            s = tl.mss = self._mss_cls()
            tl.key = key
        return s

    def monitors(self) -> list[dict]:
        if self._layout() is None:  # no cheap way to see a layout change: read it fresh
            with self._mss_cls() as s:
                return [mon_dict(m) for m in s.monitors]
        try:
            return [mon_dict(m) for m in self._mss().monitors]
        except Exception:
            return [mon_dict(m) for m in self._mss(renew=True).monitors]

    def grab(self, left: int, top: int, width: int, height: int) -> Image.Image:
        box = {"left": left, "top": top, "width": width, "height": height}
        try:
            raw = self._mss().grab(box)
        except Exception:
            raw = self._mss(renew=True).grab(box)
        return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    def cursor(self) -> tuple[int, int]:
        xl = self._x()
        if xl:
            pos = xl.pointer()
            if pos:
                return pos
        out = run("xdotool", "getmouselocation", "--shell")
        vals = dict(line.split("=", 1) for line in out.split() if "=" in line)
        return int(vals["X"]), int(vals["Y"])

    # ---------------- input ----------------
    def move(self, x: int, y: int) -> None:
        xl = self._x()
        if xl:
            xl.motion(x, y)
            return
        xdo("mousemove", str(x), str(y))

    def _mod_keycodes(self, xl: xlib.XDisplay, mods) -> list[int] | None:
        """Keycodes of our modifier names, None if the layout lacks one."""
        out = []
        for m in mods or []:
            kc = xl.keycode(xlib.MOD_KEYSYMS.get(m, m))
            if kc is None:
                return None
            out.append(kc[0])
        return out

    def _repeat(self, xl: xlib.XDisplay, b: int, n: int, delay: float) -> None:
        for i in range(n):
            if i:
                time.sleep(delay)
            self.check_stop()
            xl.button(b, True)
            xl.button(b, False)

    def click(self, x, y, button="left", clicks=1, modifiers=None) -> None:
        if button not in BUTTONS:
            raise BackendError("button: left, right or middle")
        xl = self._x()
        mods = self._mod_keycodes(xl, modifiers) if xl else None
        if xl and mods is not None:
            pressed: list[int] = []
            try:
                for kc in mods:
                    pressed.append(kc)
                    xl.key(kc, True)
                xl.motion(x, y)
                self._repeat(xl, BUTTONS[button], max(1, min(clicks, 3)), CLICK_DELAY)
            finally:
                for kc in reversed(pressed):
                    xl.key(kc, False)
                xl.sync()
            return
        b = str(BUTTONS[button])
        pressed = []
        try:
            for m in modifiers or []:
                xdo("keydown", X_KEYS.get(m, m))
                pressed.append(X_KEYS.get(m, m))
            xdo("mousemove", str(x), str(y), "click", "--repeat", str(max(1, min(clicks, 3))),
                "--delay", "80", b)
        finally:
            for m in reversed(pressed):
                subprocess.run(["xdotool", "keyup", m], capture_output=True, timeout=5)

    def button(self, button: str, down: bool) -> None:
        b = BUTTONS[button]
        xl = self._x()
        if xl:
            xl.button(b, down)
            xl.sync()
            return
        xdo("mousedown" if down else "mouseup", str(b))

    def scroll(self, x, y, direction, amount) -> None:
        if direction not in SCROLL:
            raise BackendError("direction: up, down, left or right")
        xl = self._x()
        if xl:
            xl.motion(x, y)
            self._repeat(xl, SCROLL[direction], max(1, min(amount, 30)), SCROLL_DELAY)
            xl.sync()
            return
        b = str(SCROLL[direction])
        xdo("mousemove", str(x), str(y), "click", "--repeat", str(max(1, min(amount, 30))), "--delay", "30", b)

    @staticmethod
    def _check_combos(combos: list[str]) -> None:
        for c in combos:
            mods, k = split(c)
            for m in mods:
                if m not in X_KEYS:
                    raise BackendError(f"unknown modifier {m}")
            check_key(k)

    _down: tuple[int, ...] = ()  # keycodes that hold() keeps down right now
    _down_combo = ""  # ... or the combo, when xdotool holds it

    def hold(self, combo: str, ms: int, wait) -> None:
        self._check_combos([combo])
        xl = self._x()
        codes = xl and self._resolve(xl, combo)
        if not codes:
            self._down_combo = combo
            try:
                xdo("keydown", combo)
                wait()
            finally:
                xdo("keyup", combo)
                self._down_combo = ""
            return
        for kc in xl.pressed_keycodes() & xl.modifier_keycodes():  # as in _xtest_keys
            xl.key(kc, False)
        self._down = tuple(codes)
        try:
            for kc in codes:
                xl.key(kc, True)
            xl.sync()
            wait()
        finally:
            for kc in reversed(codes):
                xl.key(kc, False)
            xl.sync()
            self._down = ()

    def keys(self, combos: list[str]) -> None:
        self._check_combos(combos)  # first, so nothing half-happens
        xl = self._x()
        if xl is None:
            xdo("key", "--clearmodifiers", "--delay", "60", *combos)
            return
        self._xtest_keys(xl, combos)

    def _resolve(self, xl: xlib.XDisplay, combo: str) -> list[int] | None:
        """Keycodes to press in order (modifiers first) for a validated combo, None when the
        current layout cannot type it with plain keys (AltGr level, another group, exotic symbol)."""
        mods, k = split(combo)
        codes = self._mod_keycodes(xl, mods)
        kc = xl.keycode(k)
        if codes is None or kc is None:
            return None
        if kc[1]:  # the symbol sits on the Shift level of its key
            shift = xl.keycode("Shift_L")
            if shift is None:
                return None
            if shift[0] not in codes:
                codes.append(shift[0])
        return codes + [kc[0]]

    def _xtest_keys(self, xl: xlib.XDisplay, combos: list[str]) -> None:
        plan = [(c, self._resolve(xl, c)) for c in combos]
        held = xl.pressed_keycodes() & xl.modifier_keycodes()
        for kc in held:  # see the module docstring: released, not restored
            xl.key(kc, False)
        for i, (combo, codes) in enumerate(plan):
            if i:
                time.sleep(KEY_GAP)
            self.check_stop()
            if codes is None:
                xl.sync()  # keep the order against the xdotool process
                xdo("key", "--clearmodifiers", combo)
                continue
            pressed: list[int] = []
            try:
                for kc in codes:
                    pressed.append(kc)  # first: a press that raised may still have reached the server
                    xl.key(kc, True)
            finally:
                for kc in reversed(pressed):
                    xl.key(kc, False)
                xl.sync()

    # clipboard (xclip forks a daemon that owns the selection: never give it our pipes)
    @staticmethod
    def _clip_set(data: bytes, target: str = "UTF8_STRING", selection: str = "clipboard") -> None:
        subprocess.run(["xclip", "-selection", selection, "-t", target], input=data,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=True)

    @staticmethod
    def _clip_get(selection: str = "clipboard") -> tuple[str, bytes] | None:
        """(target, data) to restore later, (SECRET_HINT, b"") without reading anything when a
        password manager marked the content as secret, None when there is nothing to restore."""
        try:
            targets = run("xclip", "-selection", selection, "-o", "-t", "TARGETS", timeout=2).split()
        except BackendError:
            return None
        if SECRET_HINT in targets:
            return SECRET_HINT, b""
        # Plain text before HTML: an HTML-only restore would paste markup into plain-text fields
        # (rich formatting of a copied fragment is lost on restore, plain text survives).
        for t in ("image/png", "UTF8_STRING", "STRING", "text/html"):
            if t in targets:
                try:
                    p = subprocess.run(["xclip", "-selection", selection, "-o", "-t", t], capture_output=True, timeout=3)
                    if p.returncode == 0:
                        return t, p.stdout
                except subprocess.TimeoutExpired:
                    return None
        return None

    def clip_read(self) -> str | None:
        def types() -> list[str]:
            try:
                return run("xclip", "-selection", "clipboard", "-o", "-t", "TARGETS", timeout=2).split()
            except BackendError as e:
                if "not available" in str(e):  # xclip's words for a clipboard nobody owns
                    return []
                raise
        return clipboard.read(types, self._clip_bytes)

    @staticmethod
    def _clip_bytes(target: str) -> bytes:
        try:
            p = subprocess.run(["xclip", "-selection", "clipboard", "-o", "-t", target], capture_output=True,
                               stdin=subprocess.DEVNULL, timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            raise BackendError("the program that owns the clipboard did not give its text")
        if p.returncode:
            raise BackendError("the clipboard changed while it was read: try again")
        return p.stdout

    def clip_write(self, text: str) -> None:
        data = text.encode("utf-8", "replace")
        try:
            self._clip_set(data)
        except FileNotFoundError:
            raise BackendError("xclip is not installed, run doctor")
        except subprocess.SubprocessError:
            raise BackendError("xclip did not take the text: nothing was copied")
        if self._clip_bytes("UTF8_STRING") != data:
            raise BackendError("copying is NOT confirmed: the clipboard holds something else now")

    def type_text(self, text: str) -> None:
        if not text:
            return
        cls = self._active_class()
        legacy = any(t in cls for t in LEGACY_TERMINALS)
        terminal = legacy or any(t in cls for t in TERMINALS)
        press_return = False
        if terminal:
            text, press_return = terminal_line(text)
        if text:
            self._paste(text, cls, legacy)
        if press_return:
            self._combo("Return")

    def _combo(self, combo: str) -> None:
        """One key combo, modifiers cleared (paste shortcuts, Return)."""
        xl = self._x()
        if xl:
            self._xtest_keys(xl, [combo])
        else:
            xdo("key", "--clearmodifiers", combo)

    def _paste(self, text: str, cls: str, legacy: bool) -> None:
        data = text.encode()
        sel = "primary" if legacy else "clipboard"  # save, use and restore the same selection
        saved = self._clip_get(sel)
        owner = None
        if self._x():  # clipboard managers forget what is marked; xclip cannot mark
            with contextlib.suppress(ClipOwnerError, OSError, AttributeError):
                owner = XClipOwner({"UTF8_STRING": data, "text/plain;charset=utf-8": data, SECRET_HINT: b"secret"}, sel)
        if owner is None:
            self._clip_set(data, selection=sel)
        try:
            if legacy:
                self._combo("shift+Insert")
            else:
                self._combo("ctrl+shift+v" if any(t in cls for t in TERMINALS) else "ctrl+v")
            # Electron/Chromium fetch the selection asynchronously: restore only after they had time,
            # and only if the selection still holds our text (the user may have copied something since).
            # The server's paste_settle hook ends the wait early once the screen reacted (cap 0.6 s).
            self.wait_after_paste(0.6)
        finally:
            self._clip_restore(saved, sel, owner.owns if owner else lambda: self._clip_holds(data, sel))
            if owner:
                owner.release()

    @staticmethod
    def _clip_holds(data: bytes, selection: str) -> bool:
        return subprocess.run(["xclip", "-selection", selection, "-o"], capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=2).stdout == data

    def paste_html(self, html: str, text: str, confirm=None) -> str:
        cls = self._active_class()
        if not cls:
            raise BackendError("could not tell which window is active: nothing pasted")
        if any(t in cls for t in TERMINALS + LEGACY_TERMINALS):
            raise BackendError("a terminal does not take HTML: nothing pasted, use type_text without html")
        saved = self._clip_get()
        try:
            owner = ClipOwner({"text/html": html, "text/plain;charset=utf-8": text, "UTF8_STRING": text,
                               SECRET_HINT: "secret"}, sys_py())
        except ClipOwnerError as e:
            raise BackendError(f"nothing pasted: HTML needs GTK 3 for the system python ({deps.advice(['GTK'])}): {e}")
        try:
            if confirm:
                confirm()
            self._combo("ctrl+v")
            self.wait_after_paste(0.6)
        finally:
            # the content too: the helper needs a moment to notice that someone else took over
            self._clip_restore(saved, "clipboard",
                               lambda: owner.owns() and self._clip_holds(text.encode(), "clipboard"))
            owner.release()
        return ""

    def is_terminal(self, window: dict) -> bool:
        return any(t in str(window.get("app", "")).lower() for t in TERMINALS + LEGACY_TERMINALS)

    def _clip_restore(self, saved: tuple[str, bytes] | None, sel: str, ours) -> None:
        """Put the saved content back if the selection is still ours (ours() is True). A secret was
        never read, so the selection is emptied instead and clip_note says so. Never raises."""
        secret = saved is not None and saved[0] == SECRET_HINT
        done = False
        try:
            if ours():
                if saved and saved[1]:
                    self._clip_set(saved[1], saved[0], selection=sel)
                else:
                    self._clip_set(b"", selection=sel)
                done = True
        except Exception:
            pass
        if secret:
            self.clip_note = SECRET_CLEARED if done else SECRET_GONE

    # ---------------- windows ----------------
    @staticmethod
    def _abs_geometry(wid: str):
        try:
            out = run("xwininfo", "-id", wid, timeout=2)
        except BackendError:
            return None
        g = {}
        for line in out.splitlines():
            k, _, v = line.strip().partition(":")
            g[k] = v.strip()
        try:
            return int(g["Absolute upper-left X"]), int(g["Absolute upper-left Y"]), int(g["Width"]), int(g["Height"])
        except (KeyError, ValueError):
            return None

    @staticmethod
    def _props_all(wids: list[str]) -> dict[str, dict[str, str]]:
        """Type, state, class and title of every window: one xprop each, run in parallel."""
        procs = {}
        for wid in wids:
            try:
                procs[wid] = subprocess.Popen(["xprop", "-id", wid, *_ATOMS],
                                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                              stderr=subprocess.DEVNULL)
            except FileNotFoundError:
                raise BackendError(f"xprop is not installed: {deps.advice(['xprop'])}")
        out = {}
        deadline = time.time() + 3
        for wid, p in procs.items():
            try:
                stdout, _ = p.communicate(timeout=max(0.1, deadline - time.time()))
                out[wid] = parse_xprop_props(stdout.decode(errors="replace"))
            except subprocess.TimeoutExpired:
                p.kill()
                p.communicate()
                out[wid] = {}
        return out

    def windows(self) -> list[dict]:
        xl = self._x()
        if xl:
            try:
                return self._windows_xlib(xl)
            except Exception:
                pass  # the subprocess path below reports the real problem, if any
        return self._windows_subprocess()

    @staticmethod
    def _windows_xlib(xl: xlib.XDisplay) -> list[dict]:
        """The same rows as _windows_subprocess, read from EWMH properties in process: no wmctrl
        (which segfaults on some Tk windows), xprop or xwininfo. Windows that close meanwhile drop out."""
        ids = xl.client_list()
        if not ids:  # None: no EWMH window manager (yet), so no managed windows
            return []
        active = xl.active_window()
        res = []
        for w in ids:
            if any("DESKTOP" in t or "DOCK" in t for t in xl.prop_atoms(w, "_NET_WM_WINDOW_TYPE")):
                continue
            geo = xl.geometry(w)  # absolute, like the `xwininfo -root -tree` line of the window
            if geo is None:
                continue
            hint = xl.class_hint(w)
            title = xl.prop_text(w, "_NET_WM_NAME")
            if title is None:
                title = xl.prop_text(w, "WM_NAME") or ""
            pid = (xl.prop_ints(w, "_NET_WM_PID") or [0])[0]
            desk = (xl.prop_ints(w, "_NET_WM_DESKTOP") or [0])[0]
            desk = desk - 2**32 if desk >= 2**31 else desk  # 0xFFFFFFFF: on all desktops, -1 like wmctrl
            res.append({"id": f"0x{w:08x}", "title": sanitize(title), "app": sanitize(".".join(hint) if hint else "N/A"),
                        "pid": int(pid), "x": geo[0], "y": geo[1], "w": geo[2], "h": geo[3], "active": w == active,
                        "hidden": "_NET_WM_STATE_HIDDEN" in xl.prop_atoms(w, "_NET_WM_STATE"), "desk": int(desk)})
        return res

    def covering(self, window: dict) -> list[str] | None:
        """From _NET_CLIENT_LIST_STACKING (bottom to top). Menus and tooltips are not in that list."""
        xl = self._x()
        if not xl:
            return None
        me = int(window["id"], 16)
        stack = xl.prop_ints(xl.root, "_NET_CLIENT_LIST_STACKING") or []
        if me not in stack:
            return None
        current = (xl.prop_ints(xl.root, "_NET_CURRENT_DESKTOP") or [None])[0]

        def elsewhere(w: int) -> bool:
            desk = (xl.prop_ints(w, "_NET_WM_DESKTOP") or [None])[0]
            return None not in (desk, current) and desk not in (current, 0xFFFFFFFF)

        def box(w: int, geo) -> tuple[int, int, int, int]:
            left, right, top, bottom = (*(xl.prop_ints(w, "_GTK_FRAME_EXTENTS") or ()), 0, 0, 0, 0)[:4]
            return geo[0] + left, geo[1] + top, geo[0] + geo[2] - right, geo[1] + geo[3] - bottom
        if elsewhere(me):
            raise BackendError(f'window "{window["title"]}" is on another desktop: it is not on the screen')
        a = box(me, (window["x"], window["y"], window["w"], window["h"]))
        over = []
        for w in stack[stack.index(me) + 1:]:
            geo = xl.geometry(w)
            if geo is None or elsewhere(w) or "_NET_WM_STATE_HIDDEN" in xl.prop_atoms(w, "_NET_WM_STATE"):
                continue
            b = box(w, geo)
            if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]:
                over.append(sanitize(xl.prop_text(w, "_NET_WM_NAME") or ""))
        return over

    def on_screen(self, rows):
        """Order from _NET_CLIENT_LIST_STACKING; boxes with the window manager's frame, without a CSD shadow."""
        xl = self._x()
        if not xl:
            return super().on_screen(rows)
        stack = xl.prop_ints(xl.root, "_NET_CLIENT_LIST_STACKING") or []
        current = (xl.prop_ints(xl.root, "_NET_CURRENT_DESKTOP") or [None])[0]
        boxes, known = {}, True
        for r in rows:
            w = int(r["id"], 16)
            desk = (xl.prop_ints(w, "_NET_WM_DESKTOP") or [None])[0]
            if r["hidden"] or (None not in (desk, current) and desk not in (current, 0xFFFFFFFF)):
                continue
            known = known and w in stack
            fl, fr, ft, fb = (*(xl.prop_ints(w, "_NET_FRAME_EXTENTS") or ()), 0, 0, 0, 0)[:4]
            sl, sr, st, sb = (*(xl.prop_ints(w, "_GTK_FRAME_EXTENTS") or ()), 0, 0, 0, 0)[:4]
            boxes[w] = r["id"], (r["x"] - fl + sl, r["y"] - ft + st, r["x"] + r["w"] + fr - sr, r["y"] + r["h"] + fb - sb)
        return [boxes[w] for w in sorted(boxes, key=stack.index if known else None)], known

    def _windows_subprocess(self) -> list[dict]:
        try:
            active = int(run("xdotool", "getactivewindow", check=False).strip() or 0)
        except (BackendError, ValueError):
            active = 0
        try:
            p = subprocess.run(["wmctrl", "-lpGx"], capture_output=True, stdin=subprocess.DEVNULL, timeout=5)
        except FileNotFoundError:
            raise BackendError(f"wmctrl is not installed: {deps.advice(['wmctrl'])}")
        except subprocess.TimeoutExpired:
            raise BackendError("the window manager is not responding (wmctrl): no reply within 5 s")
        err = p.stderr.decode(errors="replace").strip()
        if p.returncode != 0:
            if "Cannot get client list" in err:  # no EWMH window manager (yet): no managed windows
                return []
            if p.returncode < 0:  # wmctrl crashes (SIGSEGV) on some windows, e.g. Tk ones: ask X directly
                rows = self._rows_via_xprop()
            else:
                raise BackendError(f"the window manager is not responding (wmctrl): {err[:300] or p.returncode}")
        else:
            # split("\n"), not splitlines(): a U+2028 in a title would start a fake row; a raw newline
            # in a title gives a continuation line, dropped since it does not start with a hex id.
            rows = [parts for parts in (line.split(None, 9) for line in p.stdout.decode(errors="replace").split("\n"))
                    if len(parts) >= 9 and _HEX_ID.fullmatch(parts[0])]
        if not rows:
            return []
        try:
            tree = parse_tree_geometry(run("xwininfo", "-root", "-tree", timeout=5))
        except BackendError:
            tree = {}
        props = self._props_all([r[0] for r in rows])
        res = []
        for parts in rows:
            wid, desk, pid, x, y, w, h, cls = parts[:8]
            pr = props.get(wid, {})
            wtype = pr.get("_NET_WM_WINDOW_TYPE", "")
            if "DESKTOP" in wtype or "DOCK" in wtype:
                continue
            geo = tree.get(int(wid, 16)) or self._abs_geometry(wid) or (int(x), int(y), int(w), int(h))
            # Class and title from xprop: a WM_CLASS with spaces shifts the columns of the wmctrl line.
            # The wmctrl text is only a fallback when xprop gave nothing (timeout).
            xcls, xtitle = class_and_title(pr)
            title = xtitle if xtitle is not None else (parts[9] if len(parts) > 9 else "")
            res.append({"id": wid, "title": sanitize(title), "app": sanitize(xcls or cls), "pid": int(pid),
                        "x": geo[0], "y": geo[1], "w": geo[2], "h": geo[3], "active": int(wid, 16) == active,
                        "hidden": "HIDDEN" in pr.get("_NET_WM_STATE", ""), "desk": int(desk)})
        return res

    @staticmethod
    def _rows_via_xprop() -> list[list[str]]:
        """wmctrl -lpGx rows built from _NET_CLIENT_LIST with xprop (geometry is filled in later)."""
        out = run("xprop", "-root", "_NET_CLIENT_LIST", timeout=5)
        ids = [t.strip(", ") for t in out.split("#", 1)[-1].split()] if "#" in out else []
        rows = []
        for wid in ids:
            if not wid.startswith("0x"):
                continue
            wid = f"0x{int(wid, 16):08x}"
            info = run("xprop", "-id", wid, "_NET_WM_DESKTOP", "_NET_WM_PID", "WM_CLASS", "_NET_WM_NAME", "WM_NAME",
                       timeout=3, check=False)
            vals: dict[str, str] = {}
            for line in info.split("\n"):
                name, sep, val = line.partition("=")
                if sep:
                    vals[name.split("(")[0].strip()] = val.strip()
            def num(key: str, default: str, vals: dict = vals) -> str:
                v = vals.get(key, "")
                return v if v.lstrip("-").isdigit() else default
            xcls, title = class_and_title(vals)
            cls, title = xcls or "N/A", title or ""
            desk = vals.get("_NET_WM_DESKTOP", "0")
            desk = str(int(desk) - 2**32) if desk.isdigit() and int(desk) >= 2**31 else num("_NET_WM_DESKTOP", "0")
            rows.append([wid, desk, num("_NET_WM_PID", "0"), "0", "0", "0", "0", cls, "-", title])
        return rows

    def _active_class(self) -> str:
        """WM_CLASS of the active window, lower-cased, as xprop prints it: '"name", "class"'."""
        xl = self._x()
        if xl:
            hint = xl.class_hint(xl.active_window())
            return ", ".join(f'"{v}"' for v in hint).lower() if hint else ""
        try:
            wid = run("xdotool", "getactivewindow").strip()
            return run("xprop", "-id", wid, "WM_CLASS", timeout=2).split("=", 1)[-1].strip().lower()
        except BackendError:
            return ""

    def terminal_paste_combo(self) -> str | None:
        cls = self._active_class()
        if any(t in cls for t in LEGACY_TERMINALS):
            return "shift+Insert"
        return "ctrl+shift+v" if any(t in cls for t in TERMINALS) else None

    def focus(self, window: dict) -> None:
        try:
            run("wmctrl", "-ia", window["id"])
        except BackendError:  # wmctrl can crash on odd windows; xdotool sends the same EWMH request
            xdo("windowactivate", "--sync", str(int(window["id"], 16)))

    def _states(self, window: dict, prop: str) -> list[str] | None:
        """The atoms of a window property, None if they cannot be read."""
        xl = self._x()
        if xl:
            return xl.prop_atoms(int(window["id"], 16), prop)
        try:
            out = run("xprop", "-id", window["id"], prop, timeout=2)
        except BackendError:
            return None
        return re.findall(r"\w+", out.partition("=")[2] or out.partition("protocols")[2])

    def window_do(self, window: dict, action: str, box: tuple[int, int] | None = None) -> None:
        wid = window["id"]
        if action == "close":
            # without this protocol the window manager would cut the program's connection: a kill
            if "WM_DELETE_WINDOW" not in (self._states(window, "WM_PROTOCOLS") or []):
                raise BackendError(f'window "{window["title"]}" cannot be asked to close, only killed: nothing was done')
            run("wmctrl", "-ic", wid)
        elif action == "minimize":
            xdo("windowminimize", str(int(wid, 16)))
        elif action == "restore" and window["hidden"]:
            self.focus(window)
        elif action in ("maximize", "restore"):
            run("wmctrl", "-ir", wid, "-b", ("add" if action == "maximize" else "remove") + ",maximized_vert,maximized_horz")
        elif action == "move":  # gravity 10 (static): the place of the window itself, not of its frame
            run("wmctrl", "-ir", wid, "-e", f"10,{box[0]},{box[1]},-1,-1")
        else:
            run("wmctrl", "-ir", wid, "-e", f"0,-1,-1,{box[0]},{box[1]}")

    def window_maximized(self, window: dict) -> bool | None:
        states = self._states(window, "_NET_WM_STATE")
        return None if states is None else {"_NET_WM_STATE_MAXIMIZED_VERT", "_NET_WM_STATE_MAXIMIZED_HORZ"} <= set(states)

    def _launch_own(self, argv: list[str], accessibility: bool, *targets: str, did: str = "") -> str | None:
        """On the agent's own screen: a browser with a profile of its own. None: not a browser, start it as usual."""
        own = bg_screen.isolate(argv, bg_screen.profiles_dir(), Path.home(), did, accessibility)
        if own is None:
            return None
        p = spawn(*own, *targets)
        bg_screen.browsers.append(p)
        bg_screen.started(p, argv[0], own)
        return f"launched {argv[0]} with a profile of its own: the human's logins and tabs are not there"

    def _open_own(self, target: str) -> str:
        if target.lower().startswith("file://"):
            target = urllib.parse.unquote(urllib.parse.urlsplit(target).path)
        if "://" not in target and not os.path.exists(target):
            raise BackendError(f"no such file: {target}")
        did = bg_screen.default_app(target)
        argv = desktop_entry.exec_for(did) if did else None
        msg = self._launch_own(argv, True, target, did=did) if argv else None
        if msg:
            return f"opened {target}: {msg}"
        if not argv or target.lower().startswith(("http://", "https://")):  # xdg-open would try browsers by itself
            raise BackendError(f"cannot open {target} on your own screen: what opens it by default ({did or 'nothing'}) could do that on "
                               "the human's. Launch a program there and open it from inside: a browser, an editor")
        spawn("xdg-open", target)
        return f"opened {target}" + ONE_COPY_NOTE

    def launch(self, app: str, accessibility: bool = True) -> str:
        if self.own_screen:
            if "://" in app or app.startswith(("/", "~")):
                return self._open_own(os.path.expanduser(app))
            found = desktop_entry.find_ids(app)
            argv = desktop_entry.exec_for(found[0]) if found else [app] if shutil.which(app) else None
            msg = self._launch_own(argv, accessibility, did=found[0] if found else "") if argv else None
            return msg or self._launch(app, accessibility) + ONE_COPY_NOTE
        return self._launch(app, accessibility)

    def _launch(self, app: str, accessibility: bool = True) -> str:
        if "://" in app or app.startswith(("/", "~")):
            spawn("xdg-open", os.path.expanduser(app))
            return f"opened {app}"
        ids = desktop_entry.find_ids(app)
        a = app.lower()
        exact = [i for i in ids if i.lower() == a or i.lower().endswith("." + a)]
        target = ids[0] if ids else None
        if target:
            argv = desktop_entry.exec_for(target) if accessibility else None
            if argv and not (is_chromium_like(target) or is_chromium_like(desktop_entry.desktop_program(argv))):
                argv = None
            if argv:
                running = chromium_running(argv[0], _procs())
                spawn(*argv, "--force-renderer-accessibility")
                return f"launched {target} with web page accessibility" + (RESTART_NOTE if running else "")
            spawn("gtk-launch", target)
            more = f" (other matches: {', '.join(ids[1:4])})" if len(ids) > 1 and not exact else ""
            return f"launched {target}.desktop{more}"
        if shutil.which(app):
            extra = ["--force-renderer-accessibility"] if accessibility and is_chromium_like(app) else []
            running = bool(extra) and chromium_running(app, _procs())
            spawn(app, *extra)
            return f"launched program {app}" + (RESTART_NOTE if running else "")
        raise BackendError(f'app "{app}" not found among .desktop files or in PATH')

    # ---------------- accessibility ----------------
    def _atspi(self, w: dict, *args: str, req: dict | None = None) -> dict:
        """Run atspi.py: argv MODE PID TITLE [PATH ROLE NAME REF]; text only as stdin JSON (never
        argv: `ps` shows argv). stdin is always given: inheriting ours would let the helper read
        the MCP stream."""
        left, right, top, bottom = self._frame_extents(w["id"]) if w.get("id") else (0, 0, 0, 0)
        env = {"ATSPI_GEOM": f'{w["x"]},{w["y"]},{w["w"]},{w["h"]}',
               "ATSPI_CONTENT": f'{w["x"] + left},{w["y"] + top},{w["w"] - left - right},{w["h"] - top - bottom}'}
        # One long-lived helper process (JSON lines) instead of a fresh python per call (~85 ms
        # -> ~6 ms per tree); one-shot fallback on timeout. Secrets travel in the stdin field.
        return atspi_call([args[0], str(w["pid"]), w["title"], *args[1:]], req or {}, env, 30)

    def _frame_extents(self, wid: str) -> tuple[int, int, int, int]:
        """_GTK_FRAME_EXTENTS (left, right, top, bottom): the CSD shadow inside the X window."""
        xl = self._x()
        if xl:
            try:
                v = xl.prop_ints(int(wid, 16), "_GTK_FRAME_EXTENTS")
                return tuple(v) if v and len(v) == 4 else (0, 0, 0, 0)
            except Exception:
                pass
        return self._frame_extents_xprop(wid)

    @staticmethod
    def _frame_extents_xprop(wid: str) -> tuple[int, int, int, int]:
        """_GTK_FRAME_EXTENTS (left, right, top, bottom): the CSD shadow inside the X window."""
        try:
            out = run("xprop", "-id", wid, "_GTK_FRAME_EXTENTS", timeout=2, check=False)
        except BackendError:
            return 0, 0, 0, 0
        vals = [v.strip() for v in out.partition("=")[2].split(",")]
        return tuple(int(v) for v in vals) if len(vals) == 4 and all(v.isdigit() for v in vals) else (0, 0, 0, 0)

    @staticmethod
    def _item_args(item: dict) -> tuple[str, ...]:
        return tuple(str(item.get(k) or "") for k in ("path", "role", "name", "ref"))

    def a11y_tree(self, window, query="", role=""):
        r = self._atspi(window, "tree", query, role)
        if r.get("error"):
            raise BackendError(r["error"])
        return r

    def a11y_act(self, window, item):
        if item.get("role") == "password text":
            return {"error": "password"}
        return self._atspi(window, "act", *self._item_args(item))

    def a11y_set_text(self, window, item, text):
        if item.get("role") == "password text":
            return {"error": "password"}
        return self._atspi(window, "set", *self._item_args(item), req={"text": text})

    def a11y_focus(self, window, item):
        if item.get("role") == "password text":
            return {"error": "password"}
        return self._atspi(window, "focus", *self._item_args(item))

    def a11y_field(self, window, item=None):
        return self._atspi(window, "field", *(self._item_args(item) if item else ()))

    def deny_scan(self, window, names, point=None, hidden=False):
        r = self._atspi(window, "deny", req={"names": list(names), "points": [list(point)] if point else [], "hidden": hidden})
        if r.get("error"):
            raise BackendError(r["error"])
        return r

    def windows_at(self, x, y):
        """The X server knows which window gets a click. A menu (not managed by the window manager)
        comes with the windows of its process, whose tree may hold it."""
        xl = self._x()
        if xl is None:
            return super().windows_at(x, y)
        managed, chain = set(xl.client_list() or ()), xl.windows_at(x, y)
        wid = next((c for c in reversed(chain) if c in managed), None)
        rows = self.windows()
        if wid is not None:
            row = next((w for w in rows if int(w["id"], 16) == wid), None)
            return [row or self._bare_row(xl, wid)]
        if not chain:
            return []
        menu = self._bare_row(xl, next((c for c in chain if xl.prop_ints(c, "_NET_WM_PID")), chain[0]))
        return [{**menu, "popup": True}] + [w for w in rows if menu["pid"] and w["pid"] == menu["pid"] and not w["hidden"]]

    @staticmethod
    def _bare_row(xl: xlib.XDisplay, w: int) -> dict:
        g = xl.geometry(w) or (0, 0, 0, 0)
        return {"id": f"0x{w:08x}", "title": sanitize(xl.prop_text(w, "_NET_WM_NAME") or xl.prop_text(w, "WM_NAME") or ""),
                "app": "", "pid": int((xl.prop_ints(w, "_NET_WM_PID") or [0])[0]), "x": g[0], "y": g[1], "w": g[2], "h": g[3],
                "active": False, "hidden": False, "desk": 0}

    def a11y_glance(self, window):
        r = self._atspi(window, "glance")
        return None if r.get("error") else r

    def a11y_reveal(self, window, query, role):
        r = self._atspi(window, "reveal", query, role)
        return {"found": 0, "shown": False} if r.get("error") else r

    def a11y_choose(self, window, item, option):
        return self._atspi(window, "choose", req={**{k: str(item.get(k) or "") for k in ("path", "role", "name", "ref")}, "option": option})

    def a11y_focused(self, window, item):
        return self._atspi(window, "field", *self._item_args(item), "brief")

    def a11y_text(self, window, limit=6000):
        r = self._atspi(window, "text", req={"limit": limit})
        if r.get("error"):
            raise BackendError(r["error"])
        return r.get("text", "")

    # ---------------- misc ----------------
    def release_all(self) -> None:
        """Release mouse buttons 1-3 and every modifier; each step on its own, errors ignored."""
        held = [("keyup", self._down_combo)] if self._down_combo else []
        xl = self._x()
        if xl and xl.lock.acquire(timeout=RELEASE_LOCK_WAIT):  # else another thread hangs in Xlib
            try:
                for b in (1, 2, 3):
                    xl.button(b, False)  # the server drops releases of buttons/keys that are not down
                for kc in {*self._down, *xl.modifier_keycodes()}:
                    xl.key(kc, False)
                xl.sync()
                if not held:
                    return
            except Exception:
                pass
            finally:
                xl.lock.release()
        for cmd in held + [("mouseup", b) for b in "123"] + [("keyup", k) for k in ("ctrl", "alt", "shift", "super")]:
            try:
                subprocess.run(["xdotool", *cmd], capture_output=True, stdin=subprocess.DEVNULL, timeout=2)
            except Exception:
                pass

    def idle_ms(self) -> int | None:
        return self._idle() if self._idle else None

    def _a11y_enabled(self) -> tuple[bool | None, str]:
        """org.a11y.Status IsEnabled on the session bus (the AT-SPI switch toolkits look at)."""
        try:
            p = subprocess.run(["gdbus", "call", "--session", "--dest", "org.a11y.Bus", "--object-path", "/org/a11y/bus",
                                "--method", "org.freedesktop.DBus.Properties.Get", "org.a11y.Status", "IsEnabled"],
                               capture_output=True, stdin=subprocess.DEVNULL, timeout=5)
        except FileNotFoundError:
            return None, "gdbus is not installed: not checked"
        except subprocess.TimeoutExpired:
            return False, "the accessibility bus did not respond within 5 s"
        out = (getattr(p, "stdout", b"") or b"").decode(errors="replace")
        if p.returncode != 0:
            return False, "no accessibility bus org.a11y.Bus: install at-spi2-core and log in again"
        if "true" in out:
            return True, "enabled"
        return False, ("disabled: gsettings set org.gnome.desktop.interface toolkit-accessibility true, "
                       "then restart the apps")

    def _probe_mouse(self) -> tuple[bool, str]:
        """Move the pointer 10 px and back, reading the position each time. Moves the real mouse."""
        try:
            x, y = self.cursor()
            root = self.monitors()[0]
            tx = x + 10 if x + 10 < root["left"] + root["width"] else x - 10
            try:
                self.move(tx, y)
                time.sleep(0.1)
                got = self.cursor()
            finally:
                self.move(x, y)
            if got == (tx, y):
                return True, "the pointer moved 10 px and came back"
            return False, f"the pointer did not move: expected {(tx, y)}, got {got}"
        except Exception as e:
            return False, f"mouse check failed: {e}"

    def doctor(self, probe_mouse: bool | None = None):
        """[(check, ok, detail)], ok True/False, or None when not verified. probe_mouse moves the real
        pointer (10 px and back); by default only when env DESKTOP_DOCTOR_PROBE=1."""
        if probe_mouse is None:
            probe_mouse = self.may_probe()
        rows = [("X11 session", bool(os.environ.get("DISPLAY")),
                 f'DISPLAY={os.environ.get("DISPLAY")}, XDG_SESSION_TYPE={os.environ.get("XDG_SESSION_TYPE")}')]
        for tool in ("xdotool", "xclip", "wmctrl", "xprop", "xwininfo", "gtk-launch", "xdg-open"):
            path = shutil.which(tool)
            rows.append((tool, path is not None, path or "not installed, see system packages"))
        try:
            root = self.monitors()[0]
            img = self.grab(root["left"], root["top"], 32, 32)
            rows.append(("screenshot", img.size == (32, 32), f"mss, test capture {img.width}x{img.height}"))
        except Exception as e:
            rows.append(("screenshot", False, f"mss cannot capture the screen: {e}"))
            if not self._x():
                rows[0] = ("X11 session", False, f"{rows[0][2]}: this display does not answer")
        rows.append(("input path", True, self.input_path() + ("" if self._x() else
                     ": libX11/libXtst missing, display not opened or DESKTOP_X11_XDOTOOL=1")))
        if probe_mouse:
            rows.append(("mouse", *self._probe_mouse()))
        else:
            rows.append(("mouse", None, "not checked: the check moves the pointer, set DESKTOP_DOCTOR_PROBE=1"))
        rows.append(("human detector (libXss)", self._idle is not None,
                     "works" if self._idle else "no libXss: the pause on human takeover will not work"))
        try:
            p = subprocess.run([self._sys_py, "-I", "-c", "import pyatspi"], capture_output=True, timeout=10)
            rows.append(("AT-SPI (pyatspi)", p.returncode == 0, self._sys_py if p.returncode == 0 else "not installed, see system packages"))
        except Exception as e:
            rows.append(("AT-SPI (pyatspi)", False, str(e)))
        rows.append(("AT-SPI enabled (org.a11y.Status IsEnabled)", *self._a11y_enabled()))
        return rows
