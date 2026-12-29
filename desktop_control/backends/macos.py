"""macOS backend: Quartz events for input, mss for screenshots, the AX API for windows and accessibility.

Coordinates. Quartz events, CGWindowList and AX all use POINTS with the origin at the top-left corner
of the main display (y grows down, displays left of / above it have negative coordinates). NSScreen's
bottom-left origin is never used. The contract wants real pixels, so this backend defines
pixel = point * S, where S is the largest backing scale of the active displays (2.0 on any Retina Mac).
On a single display that is exactly its physical pixel grid; on a mixed 1x/2x setup the 1x display is
upscaled in screenshots, but the mapping stays linear and lossless for input. Every value going to
Quartz/AX is divided by S, everything coming back is multiplied by S.

Needs: pip install mss pyobjc-framework-Quartz pyobjc-framework-ApplicationServices pyobjc-framework-Cocoa
and the Accessibility + Screen Recording permissions for the terminal app that runs Claude Code.
pyobjc is imported lazily, so this module imports on any OS.
"""
from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from PIL import Image

from ..a11y import matcher
from ..apps import is_chromium_like
from ..keys import PUNCT_CHAR, canon_key, split
from .base import Backend, BackendError

# ---- keys (Carbon kVK_* virtual keycodes, ANSI layout) ----
ANSI = {
    "a": 0x00, "s": 0x01, "d": 0x02, "f": 0x03, "h": 0x04, "g": 0x05, "z": 0x06, "x": 0x07, "c": 0x08,
    "v": 0x09, "b": 0x0B, "q": 0x0C, "w": 0x0D, "e": 0x0E, "r": 0x0F, "y": 0x10, "t": 0x11, "1": 0x12,
    "2": 0x13, "3": 0x14, "4": 0x15, "6": 0x16, "5": 0x17, "=": 0x18, "9": 0x19, "7": 0x1A, "-": 0x1B,
    "8": 0x1C, "0": 0x1D, "]": 0x1E, "o": 0x1F, "u": 0x20, "[": 0x21, "i": 0x22, "p": 0x23, "l": 0x25,
    "j": 0x26, "'": 0x27, "k": 0x28, ";": 0x29, "\\": 0x2A, ",": 0x2B, "/": 0x2C, "n": 0x2D, "m": 0x2E,
    ".": 0x2F, "`": 0x32, " ": 0x31,
}
SHIFTED = {"!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
           "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\", ":": ";", '"': "'", "<": ",", ">": ".", "?": "/",
           "~": "`"}
FN, PAD = 0x800000, 0x200000  # kCGEventFlagMaskSecondaryFn / NumericPad, as a real keyboard sets them
NAMED = {
    "Return": (0x24, 0), "Tab": (0x30, 0), "space": (0x31, 0), "BackSpace": (0x33, 0), "Escape": (0x35, 0),
    "Delete": (0x75, FN), "Insert": (0x72, FN), "Home": (0x73, FN), "End": (0x77, FN), "Prior": (0x74, FN),
    "Next": (0x79, FN), "Left": (0x7B, FN | PAD), "Right": (0x7C, FN | PAD), "Down": (0x7D, FN | PAD),
    "Up": (0x7E, FN | PAD), "Caps_Lock": (0x39, 0), "Menu": (0x6E, 0),
}
FKEYS = [0x7A, 0x78, 0x63, 0x76, 0x60, 0x61, 0x62, 0x64, 0x65, 0x6D, 0x67, 0x6F, 0x69, 0x6B, 0x71, 0x6A,
         0x40, 0x4F, 0x50, 0x5A]  # F1..F20; Macs have no F21-F24
NAMED.update({f"F{i + 1}": (c, FN) for i, c in enumerate(FKEYS)})
MOD_KEY = {"ctrl": 0x3B, "alt": 0x3A, "shift": 0x38, "super": 0x37}
MOD_FLAG = {"ctrl": 0x40000, "alt": 0x80000, "shift": 0x20000, "super": 0x100000}
UNICODE_CHUNK = 20  # UTF-16 units per CGEventKeyboardSetUnicodeString event (longer strings get cut)

# Newline contract, the same on every backend: "\n" in type_text is Shift+Enter, i.e. a new line
# that does not submit in chats and messengers (plain editors treat it as Enter). To submit, use
# enter=True or key("Return"). "\t" is a Tab key press; "\r\n" and "\r" count as one "\n".


def keycode_for(name: str) -> tuple[int, int]:
    """Canonical key name -> (kVK code, extra event flags). Static ANSI table: punctuation names
    (plus = shift+kVK_ANSI_Equal, minus = kVK_ANSI_Minus...) map to the US key position, which is
    what shortcuts use. Letters never add shift: "ctrl+L" means ctrl+l. Raises BackendError."""
    if name in NAMED:
        return NAMED[name]
    if name in MOD_KEY:
        return MOD_KEY[name], MOD_FLAG[name]
    ch = PUNCT_CHAR.get(name, name)
    if len(ch) == 1:
        if ch.isascii() and ch.isalpha():
            ch = ch.lower()
        if ch in ANSI:
            return ANSI[ch], 0
        if ch in SHIFTED:
            return ANSI[SHIFTED[ch]], MOD_FLAG["shift"]
    raise BackendError(f'unknown key "{name}" for macOS (use type_text for text)')


def text_plan(text: str, limit: int = UNICODE_CHUNK) -> list[tuple[str, str]]:
    """Text -> [("text", chunk) | ("newline", "") | ("tab", "")]. Chunks hold at most `limit` UTF-16
    units and never split a surrogate pair (an astral char counts as 2)."""
    plan, buf, units = [], "", 0
    for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
        if ch in "\n\t":
            if buf:
                plan.append(("text", buf))
            buf, units = "", 0
            plan.append(("newline" if ch == "\n" else "tab", ""))
            continue
        u = 2 if ord(ch) > 0xFFFF else 1
        if units + u > limit and buf:
            plan.append(("text", buf))
            buf, units = "", 0
        buf, units = buf + ch, units + u
    if buf:
        plan.append(("text", buf))
    return plan

# ---- accessibility ----
ROLE_MAP = {
    "AXButton": "push button", "AXMenuButton": "push button", "AXDisclosureTriangle": "toggle button",
    "AXTextField": "entry", "AXTextArea": "entry", "AXSecureTextField": "password text", "AXLink": "link",
    "AXMenuItem": "menu item", "AXMenuBarItem": "menu item", "AXCheckBox": "check box",
    "AXRadioButton": "radio button", "AXComboBox": "combo box", "AXPopUpButton": "combo box",
    "AXRow": "list item", "AXCell": "table cell", "AXStaticText": "text", "AXSlider": "slider",
    "AXIncrementor": "spin button",
}
SUBROLE_MAP = {"AXSecureTextField": "password text", "AXTabButton": "page tab", "AXOutlineRow": "tree item",
               "AXSwitch": "check box", "AXToggle": "toggle button", "AXSearchField": "entry"}
TEXT_ROLES = {"entry", "password text", "text"}
# AXError codes (HIServices/AXError.h)
AX_ERR_INVALID_ELEMENT = -25202
AX_ERR_CANNOT_COMPLETE = -25204  # also what a messaging timeout returns: the action may have run
AX_ERR_ACTION_UNSUPPORTED = -25206
UNKNOWN_RESULT_MSG = "result unknown: the press may have worked, check a screenshot"
PASSWORD_MSG = "password field: the human must fill it"  # a11y_act; a11y_set_text uses the contract's "password"
CHILD_NAMED = {"push button", "link", "list item", "table cell", "tree item", "menu item", "page tab", "check box",
               "radio button"}
ATTRS = ["AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXValue", "AXPosition", "AXSize", "AXFocused",
         "AXEnabled", "AXSelected", "AXExpanded", "AXPlaceholderValue", "AXChildren"]
LIMIT, BUDGET, SEARCH_BUDGET, TEXT_LIMIT, WALK_SECONDS = 80, 4000, 12000, 6000, 20.0

CHROMIUM_IDS = ("com.google.Chrome", "com.microsoft.edgemac", "com.brave.Browser", "company.thebrowser.Browser",
                "org.chromium.Chromium", "com.vivaldi.Vivaldi", "com.operasoftware.Opera", "com.yandex.desktop")
CHROMIUM_NAMES = ("chrome", "chromium", "edge", "brave", "arc", "vivaldi", "opera", "yandex")
TERMINAL_IDS = ("com.apple.Terminal", "com.googlecode.iterm2", "net.kovidgoyal.kitty", "io.alacritty",
                "com.github.wez.wezterm", "com.mitchellh.ghostty", "dev.warp.Warp-Stable", "co.zeit.hyper",
                "org.tabby")
APP_DIRS = ("/Applications", "/Applications/Utilities", "/System/Applications", "/System/Applications/Utilities",
            "~/Applications")


def _s(v) -> str:
    """AX string attribute -> str ('' for numbers, elements, None)."""
    return str(v) if isinstance(v, str) else ""


def monitor_dict(m) -> dict:
    """One mss monitor -> {"left","top","width","height"}. mss 9/10 give dicts; a mapping without
    keys() or an object with attributes is accepted too, so dict(m) cannot break on a new mss."""
    try:
        return {k: int(m[k]) for k in ("left", "top", "width", "height")}
    except (TypeError, KeyError):
        return {k: int(getattr(m, k)) for k in ("left", "top", "width", "height")}



def patch_native_capture() -> bool:
    """Capture at the native (Retina) resolution. mss.darwin.IMAGE_OPTIONS is private: mss passes it
    to CGWindowListCreateImage at every grab (a module global read at call time, so a kept mss
    instance sees the patch too), and its default includes kCGWindowImageNominalResolution
    (half-size shots on Retina). Dropping that flag gives native pixels. If a future mss renames or
    removes it, nothing breaks: grab() resizes whatever mss returns to the expected pixel size
    (blurrier on Retina, but coordinates stay right). Returns whether the patch applied."""
    try:
        import mss.darwin as mss_darwin
        if hasattr(mss_darwin, "IMAGE_OPTIONS"):
            mss_darwin.IMAGE_OPTIONS = 1 | 2  # BoundsIgnoreFraming | ShouldBeOpaque
            return True
    except Exception:
        pass
    return False


class MssCache:
    """One mss instance per thread, kept between grabs (opening mss costs DCs and a monitor scan
    every time). It is recreated when the monitor layout signature changes or a call raised; a
    failed call is retried once on a fresh instance. The server runs every tool call on one
    worker thread, so in practice there is one instance; another thread simply gets its own."""

    def __init__(self, factory, signature):
        self._factory, self._signature = factory, signature
        self._tls = threading.local()

    def _get(self):
        sig = self._signature()
        inst = getattr(self._tls, "inst", None)
        if inst is not None and self._tls.sig != sig:
            self.drop()
            inst = None
        if inst is None:
            inst = self._tls.inst = self._factory()
            self._tls.sig = sig
        return inst

    def drop(self) -> None:
        inst, self._tls.inst = getattr(self._tls, "inst", None), None
        close = getattr(inst, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                pass

    def call(self, fn):
        try:
            return fn(self._get())
        except Exception:
            self.drop()
        try:
            return fn(self._get())
        except Exception:
            self.drop()
            raise


class MacBackend(Backend):
    name = "macos"
    doctor_covers_screenshot = True  # doctor() checks Screen Recording and grabs 32x32
    cheap_frames = True  # a grab is a fast, silent mss call: the server may poll frames to settle
    doctor_covers_takeover = True  # doctor() reports "human detector" (CGEventSource idle time)
    cursor_is_real = True  # CGEventGetLocation

    @property
    def active_is_known(self) -> bool:
        """With Accessibility the active window is the app's AXFocusedWindow; without it, a guess."""
        try:
            return bool(self.AS.AXIsProcessTrusted())
        except Exception:
            return False

    def __init__(self) -> None:
        try:
            import AppKit
            import ApplicationServices as AS
            import CoreFoundation as CF
            import Quartz as Q
        except ImportError as e:
            raise BackendError(f"pyobjc is not installed ({e}): pip install pyobjc-framework-Quartz "
                               "pyobjc-framework-ApplicationServices pyobjc-framework-Cocoa") from e
        import mss
        self.native_capture = patch_native_capture()
        self.AS, self.AppKit, self.CF, self.Q = AS, AppKit, CF, Q
        self._mss = getattr(mss, "MSS", None) or mss.mss
        self._scale_cache = (0.0, 1.0)
        self._held: str | None = None
        self._web_enabled: set[int] = set()
        try:  # a hung app must not freeze every AX call
            AS.AXUIElementSetMessagingTimeout(AS.AXUIElementCreateSystemWide(), 1.5)
        except Exception:
            pass

    # ================= coordinates & screen =================
    def _scale(self) -> float:
        t, s = self._scale_cache
        if time.monotonic() - t < 5:
            return s
        Q, scales = self.Q, []
        try:
            err, ids, n = Q.CGGetActiveDisplayList(32, None, None)
            for d in (ids or [])[:n]:
                mode = Q.CGDisplayCopyDisplayMode(d)
                if mode and Q.CGDisplayModeGetWidth(mode):
                    scales.append(Q.CGDisplayModeGetPixelWidth(mode) / Q.CGDisplayModeGetWidth(mode))
        except Exception:
            pass
        if not scales:
            try:
                scales = [float(sc.backingScaleFactor()) for sc in self.AppKit.NSScreen.screens()]
            except Exception:
                scales = [1.0]
        s = max(1.0, max(scales))
        self._scale_cache = (time.monotonic(), s)
        return s

    def _pt(self, x: float, y: float) -> tuple[float, float]:
        s = self._scale()
        return x / s, y / s

    def _px(self, *v: float) -> list[int]:
        s = self._scale()
        return [round(a * s) for a in v]

    def _screens(self) -> MssCache:
        cache = self.__dict__.get("_mss_cache")
        if cache is None:
            cache = self.__dict__.setdefault("_mss_cache", MssCache(lambda: self._mss(), self._screen_sig))
        return cache

    def _screen_sig(self):
        """Active display ids and their bounds: a change means mss's cached monitors are stale."""
        Q = getattr(self, "Q", None)
        if Q is None:
            return None
        try:
            err, ids, n = Q.CGGetActiveDisplayList(32, None, None)
            return tuple((d, str(Q.CGDisplayBounds(d))) for d in (ids or [])[:n])
        except Exception:
            return None

    def monitors(self) -> list[dict]:
        mons = self._screens().call(lambda m: [monitor_dict(x) for x in m.monitors])
        out = []
        for mon in mons:
            l, t, w, h = self._px(mon["left"], mon["top"], mon["width"], mon["height"])
            out.append({"left": l, "top": t, "width": w, "height": h})
        return out

    def grab(self, left: int, top: int, width: int, height: int) -> Image.Image:
        s = self._scale()
        pl, pt = math.floor(left / s), math.floor(top / s)
        pr, pb = math.ceil((left + width) / s), math.ceil((top + height) / s)
        def shot(m):
            raw = m.grab({"left": pl, "top": pt, "width": max(1, pr - pl), "height": max(1, pb - pt)})
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        img = self._screens().call(shot)
        full = (round((pr - pl) * s), round((pb - pt) * s))
        if img.size != full:
            img = img.resize(full, Image.LANCZOS)
        ox, oy = left - round(pl * s), top - round(pt * s)
        return img.crop((ox, oy, ox + width, oy + height))

    def cursor(self) -> tuple[int, int]:
        p = self.Q.CGEventGetLocation(self.Q.CGEventCreate(None))
        x, y = self._px(p.x, p.y)
        return x, y

    # ================= input =================
    def _post(self, ev, flags: int | None = None) -> None:
        if ev is None:
            raise BackendError("Quartz did not create the event (no Accessibility permission?)")
        if flags is not None:
            self.Q.CGEventSetFlags(ev, flags)
        self.Q.CGEventPost(self.Q.kCGHIDEventTap, ev)

    def _mouse_types(self, button: str):
        Q = self.Q
        t = {"left": (Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp, Q.kCGEventLeftMouseDragged, Q.kCGMouseButtonLeft),
             "right": (Q.kCGEventRightMouseDown, Q.kCGEventRightMouseUp, Q.kCGEventRightMouseDragged, Q.kCGMouseButtonRight),
             "middle": (Q.kCGEventOtherMouseDown, Q.kCGEventOtherMouseUp, Q.kCGEventOtherMouseDragged, Q.kCGMouseButtonCenter)}
        if button not in t:
            raise BackendError("button: left, right or middle")
        return t[button]

    def _move_pt(self, p: tuple[float, float], flags: int = 0) -> None:
        Q = self.Q
        if self._held:
            _, _, drag, b = self._mouse_types(self._held)
            self._post(Q.CGEventCreateMouseEvent(None, drag, p, b), flags)
        else:
            self._post(Q.CGEventCreateMouseEvent(None, Q.kCGEventMouseMoved, p, Q.kCGMouseButtonLeft), flags)

    def move(self, x: int, y: int) -> None:
        self._move_pt(self._pt(x, y))
        time.sleep(0.02)

    def _mods(self, modifiers) -> list[str]:
        out = []
        for m in modifiers or []:
            c = canon_key(m)
            if c not in MOD_FLAG:
                raise BackendError(f'unknown modifier "{m}": ctrl/alt/shift/super')
            out.append(c)
        return out

    def _key_event(self, code: int, down: bool, flags: int) -> None:
        self._post(self.Q.CGEventCreateKeyboardEvent(None, code, down), flags)
        time.sleep(0.008)

    def click(self, x, y, button="left", clicks=1, modifiers=None) -> None:
        down_t, up_t, _, b = self._mouse_types(button)
        mods, Q = self._mods(modifiers), self.Q
        p, flags, pressed = self._pt(x, y), 0, []
        try:
            for m in mods:
                flags |= MOD_FLAG[m]
                self._key_event(MOD_KEY[m], True, flags)
                pressed.append(m)
            self._move_pt(p, flags)
            time.sleep(0.03)
            for n in range(1, max(1, min(int(clicks), 3)) + 1):
                for t in (down_t, up_t):
                    ev = Q.CGEventCreateMouseEvent(None, t, p, b)
                    if ev is not None:
                        Q.CGEventSetIntegerValueField(ev, Q.kCGMouseEventClickState, n)
                    self._post(ev, flags)
                    time.sleep(0.015)
                time.sleep(0.04)
        finally:
            for m in reversed(pressed):
                flags &= ~MOD_FLAG[m]
                try:
                    self._key_event(MOD_KEY[m], False, flags)
                except Exception:
                    pass

    def button(self, button: str, down: bool) -> None:
        down_t, up_t, _, b = self._mouse_types(button)
        p = self.Q.CGEventGetLocation(self.Q.CGEventCreate(None))
        if not down:  # forget the held button even if posting the release fails
            self._held = None
        self._post(self.Q.CGEventCreateMouseEvent(None, down_t if down else up_t, (p.x, p.y), b), 0)
        if down:  # only after the press really went out
            self._held = button
        time.sleep(0.03)

    def scroll(self, x, y, direction, amount) -> None:
        Q = self.Q
        dy, dx = {"up": (1, 0), "down": (-1, 0), "left": (0, 1), "right": (0, -1)}.get(direction, (None, None))
        if dy is None:
            raise BackendError("direction: up, down, left or right")
        # Same semantics as the other backends: "up" scrolls toward the top (content moves down), as a
        # physical wheel rotated away from the user without natural scrolling. The "natural scrolling"
        # setting inverts the device's deltas in the HID layer, before the event is created; synthetic
        # CGEvent scroll deltas are delivered as given on the macOS versions we know, so no correction
        # for that setting is applied here. If a future macOS starts inverting them, flip dy/dx here.
        self.move(x, y)
        make = getattr(Q, "CGEventCreateScrollWheelEvent2", None)  # 10.13+, not variadic
        for _ in range(max(1, min(int(amount), 30))):  # one notch ~ 3 lines, like an X11 wheel click
            self.check_stop()
            if make is not None:
                ev = make(None, Q.kCGScrollEventUnitLine, 2, dy * 3, dx * 3, 0)
            else:
                ev = Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitLine, 2, dy * 3, dx * 3)
            self._post(ev)
            time.sleep(0.02)

    @staticmethod
    def _keycode(name: str) -> tuple[int, int]:
        return keycode_for(name)

    def keys(self, combos: list[str]) -> None:
        plan = []
        for combo in combos:  # validate everything before pressing anything
            mods, key = split(combo)
            mods = self._mods(mods)
            key = canon_key(key)
            plan.append((mods, key, *self._keycode(key)))
        for mods, key, code, extra in plan:
            self.check_stop()
            flags, pressed = 0, []
            try:
                for m in mods:
                    flags |= MOD_FLAG[m]
                    self._key_event(MOD_KEY[m], True, flags)
                    pressed.append(m)
                if key in MOD_KEY:
                    self._key_event(code, True, flags | extra)
                    self._key_event(code, False, flags)
                else:
                    self._key_event(code, True, flags | extra)
                    self._key_event(code, False, flags | extra)
            finally:
                for m in reversed(pressed):
                    flags &= ~MOD_FLAG[m]
                    try:
                        self._key_event(MOD_KEY[m], False, flags)
                    except Exception:
                        pass
            time.sleep(0.06)

    def type_text(self, text: str) -> None:
        """Unicode keyboard events, at most 20 UTF-16 units each: no clipboard, any script or emoji.
        "\n" is Shift+Enter (new line without submitting), "\t" is Tab."""
        Q = self.Q

        def send(chunk: str) -> None:
            if not chunk:
                return
            n = len(chunk.encode("utf-16-le")) // 2
            for down in (True, False):
                ev = Q.CGEventCreateKeyboardEvent(None, 0, down)
                if ev is None:
                    raise BackendError("Quartz did not create the event (no Accessibility permission?)")
                Q.CGEventSetFlags(ev, 0)
                try:
                    Q.CGEventKeyboardSetUnicodeString(ev, n, chunk)
                except (TypeError, ValueError):  # bridge wants one str item per UTF-16 unit
                    raw = chunk.encode("utf-16-le", "surrogatepass")
                    units = "".join(chr(int.from_bytes(raw[i:i + 2], "little")) for i in range(0, len(raw), 2))
                    Q.CGEventKeyboardSetUnicodeString(ev, n, units)
                Q.CGEventPost(Q.kCGHIDEventTap, ev)
            time.sleep(0.012)

        shift = MOD_FLAG["shift"]
        for kind, chunk in text_plan(text):
            self.check_stop()
            if kind == "text":
                send(chunk)
            elif kind == "tab":
                self._key_event(NAMED["Tab"][0], True, 0)
                self._key_event(NAMED["Tab"][0], False, 0)
            else:  # Shift+Enter; shift is always released
                self._key_event(MOD_KEY["shift"], True, shift)
                try:
                    self._key_event(NAMED["Return"][0], True, shift)
                    self._key_event(NAMED["Return"][0], False, shift)
                finally:
                    self._key_event(MOD_KEY["shift"], False, 0)

    # ================= AX primitives =================
    def _get(self, el, attr):
        try:
            err, v = self.AS.AXUIElementCopyAttributeValue(el, attr, None)
        except Exception:
            return None
        return v if err == 0 else None

    def _set(self, el, attr, value) -> int:
        try:
            return self.AS.AXUIElementSetAttributeValue(el, attr, value)
        except Exception:
            return -1

    def _settable(self, el, attr) -> bool:
        try:
            err, ok = self.AS.AXUIElementIsAttributeSettable(el, attr, None)
            return err == 0 and bool(ok)
        except Exception:
            return False

    def _is_err_value(self, v) -> bool:
        try:
            return (self.CF.CFGetTypeID(v) == self.AS.AXValueGetTypeID()
                    and self.AS.AXValueGetType(v) == getattr(self.AS, "kAXValueAXErrorType", 5))
        except Exception:
            return False

    def _attrs(self, el) -> dict:
        try:
            err, vals = self.AS.AXUIElementCopyMultipleAttributeValues(el, ATTRS, 0, None)
            if err == 0 and vals is not None and len(vals) == len(ATTRS):
                return {k: (None if v is None or self._is_err_value(v) else v) for k, v in zip(ATTRS, vals)}
        except Exception:
            pass
        return {k: self._get(el, k) for k in ATTRS}

    def _vec(self, v, kind: int) -> tuple[float, float] | None:
        """AXValue CGPoint (kind 1) / CGSize (kind 2) -> (a, b)."""
        if v is None:
            return None
        try:
            ok, val = self.AS.AXValueGetValue(v, kind, None)
            if ok:
                return (val.x, val.y) if kind == 1 else (val.width, val.height)
        except Exception:
            pass
        m = re.search(r"[xw]:(-?[\d.]+) [yh]:(-?[\d.]+)", str(v))
        return (float(m.group(1)), float(m.group(2))) if m else None

    def _rect(self, a: dict) -> tuple[float, float, float, float] | None:
        p, s = self._vec(a.get("AXPosition"), 1), self._vec(a.get("AXSize"), 2)
        return (p[0], p[1], s[0], s[1]) if p and s else None

    def _pid_of(self, el) -> int | None:
        try:
            err, pid = self.AS.AXUIElementGetPid(el, None)
            return pid if err == 0 else None
        except Exception:
            return None

    def _bundle(self, pid: int) -> tuple[str, str]:
        try:
            app = self.AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            return str(app.bundleIdentifier() or ""), str(app.bundleURL().path() if app.bundleURL() else "")
        except Exception:
            return "", ""

    def _enable_web_a11y(self, pid: int, app) -> None:
        """Chromium and Electron build their web accessibility tree only when asked to."""
        if pid in self._web_enabled:
            return
        self._web_enabled.add(pid)
        bid, path = self._bundle(pid)
        chromium = bid.startswith(CHROMIUM_IDS)  # browsers: AXEnhancedUserInterface fallback is safe there
        electron = bool(path) and Path(path, "Contents/Frameworks/Electron Framework.framework").exists()
        named = is_chromium_like(bid) or (bool(path) and is_chromium_like(os.path.basename(path)))
        if not (chromium or electron or named):
            return
        if self._set(app, "AXManualAccessibility", True) != 0 and chromium:
            self._set(app, "AXEnhancedUserInterface", True)
        time.sleep(0.6)  # the renderer needs a moment to publish the tree

    def _ax_window(self, win: dict):
        AS = self.AS
        if not AS.AXIsProcessTrusted():
            raise BackendError("no Accessibility permission: System Settings → Privacy & Security → Accessibility, "
                               "enable the terminal that runs Claude Code")
        app = AS.AXUIElementCreateApplication(int(win["pid"]))
        self._enable_web_a11y(int(win["pid"]), app)
        wins = list(self._get(app, "AXWindows") or [])
        s = self._scale()
        want = (win["x"] / s, win["y"] / s, win["w"] / s, win["h"] / s)
        best, best_score = None, None
        for w in wins:
            r = self._rect({"AXPosition": self._get(w, "AXPosition"), "AXSize": self._get(w, "AXSize")})
            geo = sum(abs(a - b) for a, b in zip(r, want)) if r else 10**6
            score = geo + (0 if _s(self._get(w, "AXTitle")) == win.get("title") else 50)
            if best_score is None or score < best_score:
                best, best_score = w, score
        if best is None or best_score > 200:
            best = self._get(app, "AXFocusedWindow") or self._get(app, "AXMainWindow") or best
        if best is None:
            raise BackendError("window not found in the accessibility tree (AX): work from screenshots")
        return app, best

    # ================= windows =================
    def _front_pid(self) -> int | None:
        AS = self.AS
        try:  # NSWorkspace goes stale in a process without a run loop; AX does not
            app = self._get(AS.AXUIElementCreateSystemWide(), "AXFocusedApplication")
            pid = self._pid_of(app) if app is not None else None
            if pid:
                return pid
        except Exception:
            pass
        try:
            return int(self.AppKit.NSWorkspace.sharedWorkspace().frontmostApplication().processIdentifier())
        except Exception:
            return None

    def _regular(self, pid: int) -> bool:
        try:
            app = self.AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            return app is not None and int(app.activationPolicy()) == 0  # NSApplicationActivationPolicyRegular
        except Exception:
            return False

    def _cg_windows(self, option: int) -> list:
        Q = self.Q
        try:
            return list(Q.CGWindowListCopyWindowInfo(option, Q.kCGNullWindowID) or [])
        except Exception:
            return []

    def _ax_list(self, pid: int) -> list[dict]:
        app = self.AS.AXUIElementCreateApplication(pid)
        out = []
        for w in list(self._get(app, "AXWindows") or [])[:50]:
            r = self._rect({"AXPosition": self._get(w, "AXPosition"), "AXSize": self._get(w, "AXSize")})
            out.append({"el": w, "title": _s(self._get(w, "AXTitle")), "rect": r,
                        "min": bool(self._get(w, "AXMinimized"))})
        return out

    def windows(self) -> list[dict]:
        Q = self.Q
        s = self._scale()
        trusted = bool(self.AS.AXIsProcessTrusted())
        front = self._front_pid()
        onscreen = self._cg_windows(Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements)
        res, ax_cache = [], {}

        def ax(pid):
            if pid not in ax_cache:
                ax_cache[pid] = self._ax_list(pid) if trusted else []
            return ax_cache[pid]

        def entry(info, hidden):
            b = info.get("kCGWindowBounds") or {}
            r = (float(b.get("X", 0)), float(b.get("Y", 0)), float(b.get("Width", 0)), float(b.get("Height", 0)))
            pid, title = int(info.get("kCGWindowOwnerPID", 0)), _s(info.get("kCGWindowName"))
            if not title and trusted:  # no Screen Recording permission: take the title from AX
                near = [w for w in ax(pid) if w["rect"] and sum(abs(a - c) for a, c in zip(w["rect"], r)) < 8]
                title = near[0]["title"] if near else ""
            x, y, w, h = (round(v * s) for v in r)
            return {"id": str(info.get("kCGWindowNumber", 0)), "title": title, "app": _s(info.get("kCGWindowOwnerName")),
                    "pid": pid, "x": x, "y": y, "w": w, "h": h, "active": False, "hidden": hidden, "desk": 0, "_r": r}

        for info in onscreen:
            b = info.get("kCGWindowBounds") or {}
            if int(info.get("kCGWindowLayer", 1)) != 0 or float(info.get("kCGWindowAlpha", 1)) <= 0:
                continue
            if float(b.get("Width", 0)) < 40 or float(b.get("Height", 0)) < 20:
                continue
            res.append(entry(info, False))
        # Minimized windows are off screen: find them through AX and give them their CG number.
        if trusted:
            seen = {w["id"] for w in res}
            everything = [i for i in self._cg_windows(Q.kCGWindowListOptionAll)
                          if int(i.get("kCGWindowLayer", 1)) == 0 and str(i.get("kCGWindowNumber")) not in seen]
            for pid in {int(i.get("kCGWindowOwnerPID", 0)) for i in everything}:
                if pid == os.getpid() or not self._regular(pid):
                    continue
                for aw in ax(pid):
                    if not aw["min"]:
                        continue
                    cands = [i for i in everything if int(i.get("kCGWindowOwnerPID", 0)) == pid
                             and (_s(i.get("kCGWindowName")) == aw["title"] or not _s(i.get("kCGWindowName")))]
                    if cands:
                        e = entry(cands[0], True)
                        e["title"] = e["title"] or aw["title"]
                        everything.remove(cands[0])
                        res.append(e)
        # Active: the focused window of the frontmost app, else its frontmost on-screen window.
        mine = [w for w in res if w["pid"] == front and not w["hidden"]]
        if mine:
            target = mine[0]
            if trusted:
                fw = self._get(self.AS.AXUIElementCreateApplication(front), "AXFocusedWindow")
                fr = self._rect({"AXPosition": self._get(fw, "AXPosition"), "AXSize": self._get(fw, "AXSize")}) if fw else None
                if fr:
                    target = min(mine, key=lambda w: sum(abs(a - b) for a, b in zip(w["_r"], fr)))
            target["active"] = True
        for w in res:
            w.pop("_r", None)
        return res

    def focus(self, window: dict) -> None:
        pid = int(window["pid"])
        try:
            app = self.AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            if app is None:
                raise BackendError(f"process {pid} has already exited")
            if app.isHidden():
                app.unhide()
            app.activateWithOptions_(1 << 1)  # NSApplicationActivateIgnoringOtherApps
        except BackendError:
            raise
        except Exception as e:
            raise BackendError(f"could not activate the app: {e}") from e
        w = None
        if self.AS.AXIsProcessTrusted():
            try:
                ax_app, w = self._ax_window(window)
                self._set(w, "AXMinimized", False)
                self.AS.AXUIElementPerformAction(w, "AXRaise")
                self._set(w, "AXMain", True)
                self._set(ax_app, "AXFrontmost", True)
            except BackendError:
                w = None
        # activateWithOptions_ only asks: macOS 14+ may refuse (focus stealing prevention). Confirm that
        # the app is frontmost and, when AX sees the window, that it is the main/focused one.
        for _ in range(20):
            time.sleep(0.05)
            if self._front_pid() == pid and (w is None or self._get(w, "AXMain") or self._get(w, "AXFocused")):
                return
        if self._front_pid() != pid:
            raise BackendError("macOS did not bring the app to the front (activation refused); click the window")
        raise BackendError("the app is active, but another of its windows is in front; click the window you need")

    # ================= launch =================
    def _find_app(self, name: str) -> str | None:
        want = name.lower().removesuffix(".app")
        for d in APP_DIRS:
            d = os.path.expanduser(d)
            try:
                for f in os.listdir(d):
                    if f.lower() == want + ".app":
                        return os.path.join(d, f)
            except OSError:
                continue
        return None

    def launch(self, app: str, accessibility: bool = True) -> str:
        target = app.strip()
        if not target:
            raise BackendError("empty app name")
        if "://" in target or target.startswith(("/", "~")) or os.path.exists(target):
            path = os.path.expanduser(target)
            if path.endswith(".app") and os.path.isdir(path):
                return self._open_app(["-a", path], path, accessibility)
            self._run_open([path])
            return f"opened {target}"
        bundle = self._find_app(target)
        if bundle:
            return self._open_app(["-a", bundle], bundle, accessibility)
        if re.fullmatch(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+){2,}", target):  # bundle id: com.google.Chrome
            try:
                return self._open_app(["-b", target], target, accessibility)
            except BackendError:
                pass
        try:
            return self._open_app(["-a", target], target, accessibility)
        except BackendError as e:
            exe = shutil.which(target)
            if not exe:
                raise BackendError(f'app "{target}" not found: {e}') from None
            subprocess.Popen([exe], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            return f"launched program {exe}"

    def _run_open(self, args: list[str]) -> None:
        try:
            p = subprocess.run(["open", *args], capture_output=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise BackendError(f"open: {e}") from e
        if p.returncode != 0:
            raise BackendError(p.stderr.decode(errors="replace").strip()[-300:] or f"open returned {p.returncode}")

    def _open_app(self, args: list[str], ident: str, accessibility: bool) -> str:
        low = ident.lower()
        words = set(re.split(r"[\s.\-_]+", os.path.basename(low).removesuffix(".app")))
        web = (bool(words & set(CHROMIUM_NAMES)) or low.startswith(tuple(i.lower() for i in CHROMIUM_IDS))
               or is_chromium_like(os.path.basename(ident)))
        if not web and low.endswith(".app"):
            web = Path(ident, "Contents/Frameworks/Electron Framework.framework").exists()
        extra = ["--args", "--force-renderer-accessibility"] if accessibility and web else []
        self._run_open(args + extra)
        note = f"launched {os.path.basename(ident)}"
        if extra:
            note += " with --force-renderer-accessibility (if it was already open, the flag will not apply; " \
                    "the tree is turned on through AXManualAccessibility anyway)"
        return note

    # ================= accessibility =================
    def _role(self, a: dict, parent_role: str) -> str | None:
        raw, sub = _s(a.get("AXRole")), _s(a.get("AXSubrole"))
        if sub in SUBROLE_MAP:
            return SUBROLE_MAP[sub]
        if raw == "AXRadioButton" and parent_role == "AXTabGroup":
            return "page tab"
        return ROLE_MAP.get(raw)

    def _child_text(self, el, budget: int = 12) -> str:
        """Name for unnamed rows/cells/links/buttons: the text of their first descendants."""
        out, stack = [], list(self._get(el, "AXChildren") or [])[:8]
        while stack and budget > 0 and len(" ".join(out)) < 80:
            budget -= 1
            n = stack.pop(0)
            t = _s(self._get(n, "AXValue")) or _s(self._get(n, "AXTitle")) or _s(self._get(n, "AXDescription"))
            if t.strip():
                out.append(" ".join(t.split()))
            else:
                stack.extend(list(self._get(n, "AXChildren") or [])[:8])
        return " ".join(out)

    def _describe(self, el, a: dict, parent_role: str) -> dict | None:
        role = self._role(a, parent_role)
        if role is None:
            return None
        value = a.get("AXValue")
        if role == "text":
            name = _s(value)
        else:
            name = _s(a.get("AXTitle")) or _s(a.get("AXDescription"))
            if not name and role == "entry":
                name = _s(a.get("AXPlaceholderValue"))
                if not name:
                    lab = self._get(el, "AXTitleUIElement")
                    name = _s(self._get(lab, "AXValue")) if lab is not None else ""
            if not name and role in ("push button", "combo box", "radio button", "page tab"):
                name = _s(value)
            if not name and role in CHILD_NAMED:
                name = self._child_text(el)
        item = {"role": role, "name": " ".join(name.split())[:80], "states": []}
        if a.get("AXFocused"):
            item["states"].append("focused")
        if role in ("check box", "radio button", "toggle button", "page tab") and isinstance(value, int) and value:
            item["states"].append("checked")
        if a.get("AXSelected"):
            item["states"].append("selected")
        if a.get("AXExpanded"):
            item["states"].append("expanded")
        if a.get("AXEnabled") is not None and not a.get("AXEnabled"):
            item["states"].append("disabled")
        elif role == "entry" and self._settable(el, "AXValue"):  # read-only fields are entries too
            item["states"].append("editable")
        if role in ("entry", "combo box") and isinstance(value, str):
            item["value"] = value[:80]
        return item

    def _roots(self, app, win, search: bool) -> list[tuple[str, object, str]]:
        """(path prefix, element, its AX role). Open popup menus live under the app, not the window."""
        roots = [("", win, "AXWindow")]
        for i, ch in enumerate(list(self._get(app, "AXChildren") or [])[:40]):
            r = _s(self._get(ch, "AXRole"))
            if r == "AXMenu" or (search and r == "AXMenuBar"):
                roots.append((f"a{i}", ch, r))
        return roots

    def _walk(self, el, path, parent_role, clip, out, count, match, deadline) -> None:
        if count[1] <= 0 or time.monotonic() > deadline:
            return
        count[1] -= 1
        a = self._attrs(el)
        r = self._rect(a)
        if path and r and clip and r[2] > 0 and r[3] > 0 and (
                r[0] >= clip[0] + clip[2] or r[1] >= clip[1] + clip[3] or r[0] + r[2] <= clip[0] or r[1] + r[3] <= clip[1]):
            return  # entirely outside the window: scrolled away
        item = self._describe(el, a, parent_role) if path else None
        if item and (item["role"] != "text" or match is not None) and r and r[2] > 0 and r[3] > 0:
            x, y, w, h = self._px(*r)
            item.update(path=".".join(map(str, path)), x=x, y=y, w=w, h=h)
            if item["name"] or item.get("value") or item["role"] in TEXT_ROLES:
                count[0] += 1
                if match is not None:
                    rank = match(item)
                    if rank is not None:
                        out.append((rank, len(out), item))
                elif len(out) < LIMIT:
                    out.append(item)
        role = _s(a.get("AXRole"))
        for i, ch in enumerate(list(a.get("AXChildren") or [])[:500]):
            self._walk(ch, path + [i], role, clip, out, count, match, deadline)

    def a11y_tree(self, window: dict, query: str = "", role: str = "") -> dict:
        app, win = self._ax_window(window)
        wr = self._rect({"AXPosition": self._get(win, "AXPosition"), "AXSize": self._get(win, "AXSize")})
        search = bool(query or role)
        out, count = [], [0, SEARCH_BUDGET if search else BUDGET]
        match = matcher(query, role) if search else None
        deadline = time.monotonic() + WALK_SECONDS
        for prefix, root, rrole in self._roots(app, win, search):
            start = [prefix] if prefix else []
            if prefix:  # the root itself is a menu: walk its children
                for i, ch in enumerate(list(self._get(root, "AXChildren") or [])[:200]):
                    self._walk(ch, start + [i], rrole, None, out, count, match, deadline)
            else:
                self._walk(root, start, "", wr, out, count, match, deadline)
        if search:
            out.sort(key=lambda t: t[:2])
            count[0] = len(out)
            out = [t[2] for t in out[:LIMIT]]
        return {"window": _s(self._get(win, "AXTitle")) or window.get("title", ""), "items": out, "total": count[0]}

    def _resolve(self, window: dict, item: dict):
        """Re-walk the path and check role+name, like atspi.py: a changed UI gives 'stale'."""
        app, win = self._ax_window(window)
        parts = [p for p in item.get("path", "").split(".") if p != ""]
        if not parts:
            return None
        node, parent_role = win, "AXWindow"
        if parts[0].startswith("a"):
            kids = list(self._get(app, "AXChildren") or [])
            node = kids[int(parts[0][1:])]
            parent_role = _s(self._get(node, "AXRole"))
            parts = parts[1:]
        for p in parts:
            parent_role = _s(self._get(node, "AXRole"))
            node = list(self._get(node, "AXChildren") or [])[int(p)]
        d = self._describe(node, self._attrs(node), parent_role)
        if d is None or d["role"] != item.get("role") or d["name"] != item.get("name", ""):
            return None
        return node

    def _resolve_safe(self, window: dict, item: dict):
        try:
            return self._resolve(window, item)
        except (IndexError, ValueError, TypeError):
            return None

    def _bounds(self, node) -> dict:
        r = self._rect({"AXPosition": self._get(node, "AXPosition"), "AXSize": self._get(node, "AXSize")})
        if not r:
            return {}
        x, y, w, h = self._px(*r)
        return {"x": x, "y": y, "w": w, "h": h}

    def _secure(self, node) -> bool:
        return "AXSecureTextField" in (_s(self._get(node, "AXRole")), _s(self._get(node, "AXSubrole")))

    def a11y_act(self, window: dict, item: dict) -> dict:
        if item.get("role") == "password text":  # refused here too, not only in the server
            return {"error": PASSWORD_MSG}
        node = self._resolve_safe(window, item)
        if node is None:
            return {"error": "stale"}
        if self._secure(node):
            return {"error": PASSWORD_MSG}
        if item.get("role") not in TEXT_ROLES:  # AXConfirm on a field would submit it; a click only focuses
            try:
                err, names = self.AS.AXUIElementCopyActionNames(node, None)
                names = list(names or []) if err == 0 else []
            except Exception:
                names = []
            for action in ("AXPress", "AXConfirm", "AXPick"):
                if names and action not in names:
                    continue
                try:
                    err = self.AS.AXUIElementPerformAction(node, action)
                except Exception:
                    return {"error": UNKNOWN_RESULT_MSG}  # the call may have reached the app
                if err == 0:
                    return {"ok": True, "action": action}
                if err == AX_ERR_ACTION_UNSUPPORTED:
                    continue  # this action does not exist here: nothing happened, try the next
                if err == AX_ERR_INVALID_ELEMENT:
                    return {"error": "stale"}
                if err == AX_ERR_CANNOT_COMPLETE:
                    return {"error": UNKNOWN_RESULT_MSG}
                # Any other failure of an action the element has: a mouse click could press it twice.
                return {"error": f"{action} returned AX error {err}: the press is not confirmed, check a screenshot"}
        # Only here: the element has no press action at all, so a mouse click is the only way.
        return {"ok": False, **self._bounds(node)}

    def a11y_set_text(self, window: dict, item: dict, text: str) -> dict:
        if item.get("role") == "password text":  # refused before touching the element
            return {"error": "password"}
        node = self._resolve_safe(window, item)
        if node is None:
            return {"error": "stale"}
        if self._secure(node):
            return {"error": "password"}
        self._set(node, "AXFocused", True)
        err = self._set(node, "AXValue", text)
        if err != 0:
            return {"error": f"the field does not accept input through AX (code {err}): click it and use type_text"}
        time.sleep(0.05)
        got = _s(self._get(node, "AXValue"))
        return {"ok": True, "value": got, "match": got == text}

    def a11y_focus(self, window: dict, item: dict) -> dict:
        """Set AXFocused=true, then read it back (polled briefly): {"ok": True} only when confirmed."""
        node = self._resolve_safe(window, item)
        if node is None:
            return {"error": "stale"}
        err = self._set(node, "AXFocused", True)
        for _ in range(10):
            time.sleep(0.03)
            if self._get(node, "AXFocused"):  # CFBoolean comes back as bool (or NSNumber)
                return {"ok": True}
        if err != 0:
            return {"ok": False, "error": f"the element did not take focus through AX (code {err})"}
        return {"ok": False, "error": "focus not confirmed: AXFocused stayed false"}

    def a11y_text(self, window: dict, limit: int = TEXT_LIMIT) -> str:
        _, win = self._ax_window(window)
        clip = self._rect({"AXPosition": self._get(win, "AXPosition"), "AXSize": self._get(win, "AXSize")})
        out, seen, budget, deadline = [], set(), [SEARCH_BUDGET], time.monotonic() + WALK_SECONDS
        total = [0]

        def visit(el):
            if budget[0] <= 0 or total[0] >= limit or time.monotonic() > deadline:
                return
            budget[0] -= 1
            a = self._attrs(el)
            r = self._rect(a)
            if r and clip and r[2] > 0 and r[3] > 0 and (r[0] >= clip[0] + clip[2] or r[1] >= clip[1] + clip[3]
                                                       or r[0] + r[2] <= clip[0] or r[1] + r[3] <= clip[1]):
                return
            secure = "AXSecureTextField" in (_s(a.get("AXRole")), _s(a.get("AXSubrole")))
            for key in ("AXValue", "AXTitle", "AXDescription"):
                t = "" if secure and key == "AXValue" else " ".join(_s(a.get(key))[:limit].split())
                if t and t not in seen:
                    seen.add(t)
                    out.append(t)
                    total[0] += len(t) + 1
                    break
            for ch in list(a.get("AXChildren") or [])[:500]:
                visit(ch)

        visit(win)
        return "\n".join(out)[:limit]

    # ================= misc =================
    def release_all(self) -> None:
        """Mouse up for every button and key up for every modifier (left and right), each posted on
        its own so one failure does not keep the rest held. Never raises."""
        self._held = None
        try:
            Q = self.Q
            loc = Q.CGEventGetLocation(Q.CGEventCreate(None))
            p = (loc.x, loc.y)
        except Exception:
            return
        makers = [lambda t=t, btn=btn: Q.CGEventCreateMouseEvent(None, t, p, btn)
                  for t, btn in ((getattr(Q, "kCGEventLeftMouseUp", 2), getattr(Q, "kCGMouseButtonLeft", 0)),
                                 (getattr(Q, "kCGEventRightMouseUp", 4), getattr(Q, "kCGMouseButtonRight", 1)),
                                 (getattr(Q, "kCGEventOtherMouseUp", 26), getattr(Q, "kCGMouseButtonCenter", 2)))]
        # MOD_KEY holds the left keycodes; 0x3E/0x3D/0x3C/0x36 are right ctrl/alt/shift/cmd
        makers += [lambda c=c: Q.CGEventCreateKeyboardEvent(None, c, False)
                   for c in [*MOD_KEY.values(), 0x3E, 0x3D, 0x3C, 0x36]]
        for make in makers:
            try:
                self._post(make(), 0)
            except Exception:
                pass

    def idle_ms(self) -> int | None:
        Q = self.Q
        try:
            sec = Q.CGEventSourceSecondsSinceLastEventType(Q.kCGEventSourceStateCombinedSessionState,
                                                           getattr(Q, "kCGAnyInputEventType", 0xFFFFFFFF))
            return int(sec * 1000)
        except Exception:
            return None

    def terminal_paste_combo(self) -> str | None:
        pid = self._front_pid()
        return "super+v" if pid and self._bundle(pid)[0] in TERMINAL_IDS else None

    def doctor(self) -> list[tuple[str, bool | None, str]]:
        """ok is True (works), False (broken) or None (could not be checked)."""
        import platform
        term = os.environ.get("TERM_PROGRAM", "") or "the terminal"
        where = f"(enable {term}, which runs Claude Code, then restart it)"
        rows = [("macOS", True, platform.mac_ver()[0] or "?")]
        try:
            ok = bool(self.AS.AXIsProcessTrusted())
            rows.append(("Accessibility", ok, "allowed" if ok else
                         f"System Settings → Privacy & Security → Accessibility {where}"))
        except Exception as e:
            rows.append(("Accessibility", None, f"not checked ({e}); if clicks do not work: "
                         f"System Settings → Privacy & Security → Accessibility {where}"))
        try:
            rec = bool(self.Q.CGPreflightScreenCaptureAccess())
            rows.append(("Screen Recording", rec, "allowed" if rec else
                         f"System Settings → Privacy & Security → Screen Recording {where}; "
                         "without it screenshots show only the wallpaper, and windows have no titles"))
        except Exception as e:
            rows.append(("Screen Recording", None, f'not checked ({e}); see the "screenshot" row'))
        try:
            infos = [i for i in self._cg_windows(self.Q.kCGWindowListOptionOnScreenOnly)
                     if int(i.get("kCGWindowLayer", 1)) == 0 and int(i.get("kCGWindowOwnerPID", 0)) != os.getpid()]
            named = sum(1 for i in infos if _s(i.get("kCGWindowName")))
            rows.append(("window titles", named > 0 or not infos,
                         f"{named} of {len(infos)} have a title" + ("" if named or not infos else
                         ": needs Screen Recording (titles come from AX if Accessibility is allowed)")))
        except Exception as e:
            rows.append(("window titles", None, f"not checked: {e}"))
        try:
            mons = self.monitors()
            img = self.grab(mons[0]["left"], mons[0]["top"], 32, 32)  # a real grab, not just the display list
            if img.size[0] < 1 or img.size[1] < 1:
                raise BackendError("empty screenshot")
            rows.append(("screenshot", True, f"{len(mons) - 1} display(s), {mons[0]['width']}x{mons[0]['height']} px, "
                                               f"scale {self._scale():g}"))
        except Exception as e:
            rows.append(("screenshot", False, f"mss: {e}"))
        idle = self.idle_ms()
        rows.append(("human detector", idle is not None, "works" if idle is not None else "unavailable"))
        return rows
