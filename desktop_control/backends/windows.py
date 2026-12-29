"""Windows 10/11 backend: SendInput for input, EnumWindows/DWM for windows, UI Automation (comtypes)
for accessibility, mss for screenshots.

Everything Windows-specific is loaded lazily, so this module imports (and lints) on any OS.
The process is made per-monitor DPI aware, so every coordinate is a physical pixel in the
virtual-desktop space, the same space mss uses.
"""
from __future__ import annotations

import concurrent.futures
import ctypes
import os
import platform
import shlex
import shutil
import subprocess
import sys
import threading
import time

from PIL import Image

from ..a11y import matcher
from ..apps import is_chromium_like
from ..keys import MODIFIERS, PUNCT_CHAR
from .base import UNKNOWN_RESULT_MSG, Backend, BackendError, terminal_line

# Fixed-width types so the struct layouts are right on Windows and checkable on Linux.
DWORD, LONG, WORD, UINT = ctypes.c_uint32, ctypes.c_int32, ctypes.c_uint16, ctypes.c_uint32
ULONG_PTR = ctypes.c_size_t
BOOL, HANDLE = ctypes.c_int, ctypes.c_void_p
HWND = HKL = HANDLE


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", LONG), ("dy", LONG), ("mouseData", DWORD), ("dwFlags", DWORD),
                ("time", DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", WORD), ("wScan", WORD), ("dwFlags", DWORD), ("time", DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", DWORD), ("wParamL", WORD), ("wParamH", WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):  # 40 bytes on 64-bit, 28 on 32-bit
    _fields_ = [("type", DWORD), ("u", _INPUTUNION)]


class POINT(ctypes.Structure):
    _fields_ = [("x", LONG), ("y", LONG)]


class RECT(ctypes.Structure):
    _fields_ = [("left", LONG), ("top", LONG), ("right", LONG), ("bottom", LONG)]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", UINT), ("dwTime", DWORD)]


INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_MOVE, MOUSEEVENTF_ABSOLUTE, MOUSEEVENTF_VIRTUALDESK = 0x0001, 0x8000, 0x4000
MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x0800, 0x1000
BUTTON_FLAGS = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x1, 0x2, 0x4
WHEEL_DELTA = 120

VK = {"Return": 0x0D, "Escape": 0x1B, "Tab": 0x09, "BackSpace": 0x08, "Delete": 0x2E, "space": 0x20,
      "Up": 0x26, "Down": 0x28, "Left": 0x25, "Right": 0x27, "Home": 0x24, "End": 0x23, "Prior": 0x21,
      "Next": 0x22, "Insert": 0x2D, "Menu": 0x5D, "Caps_Lock": 0x14, "Print": 0x2C,
      "ctrl": 0x11, "alt": 0x12, "shift": 0x10, "super": 0x5B}
VK.update({f"F{i}": 0x6F + i for i in range(1, 25)})
EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5D, 0x2C}
VK_SHIFT, VK_RETURN, VK_TAB = 0x10, 0x0D, 0x09
BATCH = 64  # SendInput events per call: some apps drop input from huge bursts

# CreateProcess runs .cmd/.bat through cmd.exe, which re-parses the whole command line: "&" there
# starts a second command. list2cmdline does not quote these, so such arguments are refused.
CMD_SCRIPT_EXT = (".cmd", ".bat")
CMD_METACHARS = set("&|<>^%")

SKIP_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}

# ---- UI Automation ids ----
P_RUNTIME, P_RECT, P_CTYPE, P_NAME, P_FOCUS, P_FOCUSABLE = 30000, 30001, 30003, 30005, 30008, 30009
P_ENABLED, P_PASSWORD, P_OFFSCREEN, P_VALUE, P_READONLY = 30010, 30019, 30022, 30045, 30046
P_EXPAND, P_SELECTED, P_TOGGLE = 30070, 30079, 30086
CACHE_PROPS = (P_RUNTIME, P_RECT, P_CTYPE, P_NAME, P_FOCUS, P_FOCUSABLE, P_ENABLED, P_PASSWORD,
               P_OFFSCREEN, P_VALUE, P_READONLY, P_EXPAND, P_SELECTED, P_TOGGLE)
PAT_INVOKE, PAT_VALUE, PAT_EXPAND, PAT_SELITEM, PAT_TOGGLE = 10000, 10002, 10005, 10010, 10015
ROLE_OF = {50000: "push button", 50031: "push button", 50004: "entry", 50005: "link", 50011: "menu item",
           50002: "check box", 50013: "radio button", 50003: "combo box", 50007: "list item",
           50019: "page tab", 50024: "tree item", 50029: "table cell", 50015: "slider", 50016: "spin button"}
CT_EDIT, CT_DOCUMENT = 50004, 50030
TEXT_ROLES = {"entry", "password text", "text"}
MODIFIER_VKS = {0x10, 0x11, 0x12, 0x5B}
PASSWORD_MSG = "password field: the human must fill it"  # a11y_act; a11y_set_text uses the contract's "password"
LIMIT, BUDGET, SEARCH_BUDGET, TEXT_LIMIT = 80, 4000, 20000, 6000
NO_ACTION = {0x80040204, 0x80004001}  # UIA_E_NOTSUPPORTED, E_NOTIMPL
ELEMENT_DISABLED = 0x80040200  # UIA_E_ELEMENTNOTENABLED


# ---- pure helpers (no Windows API; unit-tested on any OS) ----

# Newline contract, the same on every backend: "\n" in type_text is Shift+Enter, i.e. a new line
# that does not submit in chats and messengers (plain editors treat it as Enter). To submit, use
# enter=True or key("Return"). "\t" is a Tab key press; "\r\n" and "\r" count as one "\n".
# An event spec is (kind, code, up): kind "vk" (virtual key) or "unicode" (one UTF-16 unit).
NEWLINE_GROUP = (("vk", VK_SHIFT, False), ("vk", VK_RETURN, False), ("vk", VK_RETURN, True), ("vk", VK_SHIFT, True))
TAB_GROUP = (("vk", VK_TAB, False), ("vk", VK_TAB, True))


def char_groups(text: str) -> list[tuple]:
    """Text -> one tuple of event specs per character. A group must be sent in one SendInput call:
    splitting shift+Enter or a surrogate pair across calls can leave shift held or emit half a char."""
    groups = []
    for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
        if ch == "\n":
            groups.append(NEWLINE_GROUP)
        elif ch == "\t":
            groups.append(TAB_GROUP)
        else:
            data = ch.encode("utf-16-le", "surrogatepass")
            units = [int.from_bytes(data[i:i + 2], "little") for i in range(0, len(data), 2)]
            groups.append(tuple(("unicode", u, up) for u in units for up in (False, True)))
    return groups


def batch_groups(groups: list[tuple], limit: int = BATCH) -> list[list]:
    """Pack whole groups into batches of at most `limit` events (a group larger than limit goes alone)."""
    batches, cur = [], []
    for g in groups:
        if cur and len(cur) + len(g) > limit:
            batches.append(cur)
            cur = []
        cur.extend(g)
    if cur:
        batches.append(cur)
    return batches


# US-layout virtual keys of punctuation: (VK_OEM_*, needs shift). Used for shortcuts with ctrl/alt,
# so "ctrl+slash" is the same physical key on every layout, as letters and digits already are.
_US_OEM = {"=": 0xBB, "-": 0xBD, ",": 0xBC, ".": 0xBE, "/": 0xBF, ";": 0xBA, "'": 0xDE, "`": 0xC0,
           "[": 0xDB, "]": 0xDD, "\\": 0xDC}
_US_SHIFTED = {"+": "=", "_": "-", "<": ",", ">": ".", "?": "/", ":": ";", '"': "'", "~": "`", "{": "[",
               "}": "]", "|": "\\", "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7",
               "*": "8", "(": "9", ")": "0"}
US_PUNCT_VK = {**{c: (vk, False) for c, vk in _US_OEM.items()},
               **{c: (_US_OEM.get(b) or ord(b), True) for c, b in _US_SHIFTED.items()}}


def resolve_vk(name: str, scan, shortcut: bool = False) -> tuple[int, bool]:
    """Canonical key name -> (virtual key, needs shift). scan(ch) is VkKeyScanExW for the current
    layout: returns a short, -1 if the char is not on the layout, bit 0x100 = shift.
    Letters and digits use the fixed VK_A..Z / VK_0..9 codes (layout independent) and never add
    shift: "ctrl+L" means ctrl+l, not ctrl+shift+l.

    Punctuation:
    - shortcut=True (the combo holds ctrl or alt): the US key from US_PUNCT_VK, whatever the layout.
      Shortcuts are bound to physical keys, so "ctrl+slash" on a Russian layout is the same key as
      on US (the one that types "." there), like letters.
    - shortcut=False (plain key or only shift): looked up in the foreground window's layout with
      VkKeyScan, since the intent is the character. On a non-US layout a character may sit on another
      key than on US, and characters missing from the layout ("[", "`", "~" on Russian) raise
      BackendError instead of pressing a wrong key: switch the layout or use type_text."""
    if name in VK:
        return VK[name], False
    ch = PUNCT_CHAR.get(name, name)
    if len(ch) != 1:
        raise BackendError(f'unknown key "{name}"')
    if ch.isascii() and ch.isalnum():
        return ord(ch.upper()), False
    if shortcut and ch in US_PUNCT_VK:
        return US_PUNCT_VK[ch]
    r = scan(ch)
    if r is None or r == -1 or (r & 0xFF) == 0xFF:
        raise BackendError(f'the character "{ch}" (key "{name}") is not in the current keyboard layout: '
                           "switch the layout to English for this shortcut or type the text with type_text")
    return r & 0xFF, bool(r & 0x100)


def stuck_modifiers(specs: list, sent: int) -> list[int]:
    """VKs of modifiers pressed by specs[:sent] and not released in that prefix (after a short SendInput)."""
    down = []
    for kind, code, up in specs[:sent]:
        if kind != "vk" or code not in MODIFIER_VKS:
            continue
        if up and code in down:
            down.remove(code)
        elif not up:
            down.append(code)
    return down


# Console hosts and terminal emulators, by executable name (lowercase). Typing "\n" there runs the line.
TERMINAL_EXES = {"windowsterminal.exe", "conhost.exe", "cmd.exe", "powershell.exe", "pwsh.exe", "wt.exe",
                 "mintty.exe", "alacritty.exe", "wezterm-gui.exe"}


def monitor_dict(m) -> dict:
    """One mss monitor -> {"left","top","width","height"}. mss 9/10 give dicts; a mapping without
    keys() or an object with attributes is accepted too, so dict(m) cannot break on a new mss."""
    try:
        return {k: int(m[k]) for k in ("left", "top", "width", "height")}
    except (TypeError, KeyError):
        return {k: int(getattr(m, k)) for k in ("left", "top", "width", "height")}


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


def is_terminal_exe(path: str) -> bool:
    """Full or bare executable path of the foreground window -> is it a terminal."""
    return path.replace("/", "\\").rsplit("\\", 1)[-1].casefold() in TERMINAL_EXES


def is_web_app(path: str) -> bool:
    """Chromium/Electron executable: name check plus an Electron app.asar next to it."""
    base = os.path.basename(path)
    stem = os.path.splitext(base)[0].casefold()
    if is_chromium_like(base) or (stem == "browser" and "yandex" in path.casefold()):
        return True
    res = os.path.join(os.path.dirname(path), "resources")
    return any(os.path.exists(os.path.join(res, f)) for f in ("app.asar", os.path.join("app", "package.json")))


class _Api:
    """ctypes bindings with explicit argtypes/restype (64-bit safe)."""

    def __init__(self):
        from ctypes import wintypes as wt
        self.user32 = u = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.dwmapi = d = ctypes.WinDLL("dwmapi")
        self.WNDENUMPROC = ctypes.WINFUNCTYPE(BOOL, HWND, wt.LPARAM)
        sig = [
            (u, "SendInput", UINT, [UINT, ctypes.POINTER(INPUT), ctypes.c_int]),
            (u, "GetCursorPos", BOOL, [ctypes.POINTER(POINT)]),
            (u, "SetCursorPos", BOOL, [ctypes.c_int, ctypes.c_int]),
            (u, "GetSystemMetrics", ctypes.c_int, [ctypes.c_int]),
            (u, "VkKeyScanExW", ctypes.c_short, [ctypes.c_wchar, HKL]),
            (u, "MapVirtualKeyW", UINT, [UINT, UINT]),
            (u, "GetKeyboardLayout", HKL, [DWORD]),
            (u, "EnumWindows", BOOL, [self.WNDENUMPROC, wt.LPARAM]),
            (u, "IsWindow", BOOL, [HWND]),
            (u, "IsWindowVisible", BOOL, [HWND]),
            (u, "IsIconic", BOOL, [HWND]),
            (u, "GetWindow", HWND, [HWND, UINT]),
            (u, "GetWindowLongW", LONG, [HWND, ctypes.c_int]),
            (u, "GetWindowTextLengthW", ctypes.c_int, [HWND]),
            (u, "GetWindowTextW", ctypes.c_int, [HWND, wt.LPWSTR, ctypes.c_int]),
            (u, "GetClassNameW", ctypes.c_int, [HWND, wt.LPWSTR, ctypes.c_int]),
            (u, "GetWindowRect", BOOL, [HWND, ctypes.POINTER(RECT)]),
            (u, "GetWindowThreadProcessId", DWORD, [HWND, ctypes.POINTER(DWORD)]),
            (u, "GetForegroundWindow", HWND, []),
            (u, "SetForegroundWindow", BOOL, [HWND]),
            (u, "BringWindowToTop", BOOL, [HWND]),
            (u, "ShowWindow", BOOL, [HWND, ctypes.c_int]),
            (u, "AttachThreadInput", BOOL, [DWORD, DWORD, BOOL]),
            (u, "GetLastInputInfo", BOOL, [ctypes.POINTER(LASTINPUTINFO)]),
            (k, "GetCurrentThreadId", DWORD, []),
            (k, "GetTickCount", DWORD, []),
            (k, "OpenProcess", HANDLE, [DWORD, BOOL, DWORD]),
            (k, "CloseHandle", BOOL, [HANDLE]),
            (k, "QueryFullProcessImageNameW", BOOL, [HANDLE, DWORD, wt.LPWSTR, ctypes.POINTER(DWORD)]),
            (d, "DwmGetWindowAttribute", LONG, [HWND, DWORD, ctypes.c_void_p, DWORD]),
        ]
        for dll, name, res, args in sig:
            f = getattr(dll, name)
            f.restype, f.argtypes = res, args
            setattr(self, name, f)


def _keep_mta() -> None:
    """Keep COM's multithreaded apartment alive until the process exits. Without this it is torn down with
    the last UIA worker thread, and an element that Python frees later, in any thread, is an access violation."""
    try:
        ctypes.WinDLL("ole32").CoIncrementMTAUsage(ctypes.byref(ctypes.c_void_p()))
    except (OSError, AttributeError):
        pass  # before Windows 8


class WindowsBackend(Backend):
    name = "windows"
    doctor_covers_screenshot = True  # doctor() grabs 32x32 through mss
    cheap_frames = True  # a grab is a fast, silent mss call: the server may poll frames to settle
    doctor_covers_takeover = True  # doctor() reports "human detector" (GetLastInputInfo)
    cursor_is_real = True  # GetCursorPos
    active_is_known = True  # GetForegroundWindow

    def __init__(self):
        if sys.platform != "win32":
            raise BackendError("windows backend runs only on Windows")
        self.api = _Api()
        self.dpi_note = self._set_dpi_awareness()
        self._tls = threading.local()
        self._pool = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="uia")

    @staticmethod
    def _set_dpi_awareness() -> str:
        try:  # Win10 1703+: per-monitor v2
            u = ctypes.WinDLL("user32", use_last_error=True)
            u.SetProcessDpiAwarenessContext.restype, u.SetProcessDpiAwarenessContext.argtypes = BOOL, [HANDLE]
            if u.SetProcessDpiAwarenessContext(HANDLE(-4)):
                return "per-monitor v2"
        except (OSError, AttributeError):
            pass
        try:
            shcore = ctypes.WinDLL("shcore")
            shcore.SetProcessDpiAwareness.restype, shcore.SetProcessDpiAwareness.argtypes = LONG, [ctypes.c_int]
            if shcore.SetProcessDpiAwareness(2) == 0:
                return "per-monitor"
        except (OSError, AttributeError):
            pass
        return "already set by the process"  # E_ACCESSDENIED: someone (manifest, mss) set it first

    # ================= screen =================

    def _screens(self) -> MssCache:
        cache = self.__dict__.get("_mss_cache")
        if cache is None:
            def factory():
                import mss
                return (getattr(mss, "MSS", None) or mss.mss)()
            cache = self.__dict__.setdefault("_mss_cache", MssCache(factory, self._screen_sig))
        return cache

    def _screen_sig(self):
        """Virtual-desktop bounds and monitor count: a change means mss's cached monitors are stale."""
        api = getattr(self, "api", None)
        if api is None:
            return None
        g = api.GetSystemMetrics
        return tuple(g(i) for i in (76, 77, 78, 79, 80))  # SM_[XY]VIRTUALSCREEN, SM_C[XY]VIRTUALSCREEN, SM_CMONITORS

    def monitors(self) -> list[dict]:
        return self._screens().call(lambda s: [monitor_dict(m) for m in s.monitors])

    def grab(self, left: int, top: int, width: int, height: int) -> Image.Image:
        def shot(s):
            raw = s.grab({"left": left, "top": top, "width": width, "height": height})
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        return self._screens().call(shot)

    def cursor(self) -> tuple[int, int]:
        p = POINT()
        if not self.api.GetCursorPos(ctypes.byref(p)):
            raise BackendError("GetCursorPos failed (secure desktop, UAC?)")
        return p.x, p.y

    # ================= input =================

    def _send(self, events: list[INPUT]) -> int:
        if not events:
            return 0
        arr = (INPUT * len(events))(*events)
        sent = self.api.SendInput(len(events), arr, ctypes.sizeof(INPUT))
        if sent != len(events):
            raise BackendError(f"SendInput sent {sent} of {len(events)} events (error "
                               f"{ctypes.get_last_error()}): the window runs as administrator, or UAC or the lock screen is open")
        return sent

    @staticmethod
    def _mouse(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
        return INPUT(INPUT_MOUSE, _INPUTUNION(mi=MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)))

    def _key(self, vk: int, up: bool) -> INPUT:
        flags = (KEYEVENTF_KEYUP if up else 0) | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED else 0)
        scan = self.api.MapVirtualKeyW(vk, 0) & 0xFFFF
        return INPUT(INPUT_KEYBOARD, _INPUTUNION(ki=KEYBDINPUT(vk, scan, flags, 0, 0)))

    def move(self, x: int, y: int) -> None:
        g = self.api.GetSystemMetrics
        vl, vt, vw, vh = g(76), g(77), max(g(78), 2), max(g(79), 2)  # SM_[XY]VIRTUALSCREEN, SM_C[XY]VIRTUALSCREEN
        nx = round((x - vl) * 65535 / (vw - 1))
        ny = round((y - vt) * 65535 / (vh - 1))
        self._send([self._mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)])
        if self.cursor() != (x, y):  # normalization can be off by a pixel on odd layouts
            self.api.SetCursorPos(x, y)

    def button(self, button: str, down: bool) -> None:
        if button not in BUTTON_FLAGS:
            raise BackendError("button: left, right or middle")
        self._send([self._mouse(BUTTON_FLAGS[button][0 if down else 1])])

    def click(self, x: int, y: int, button: str = "left", clicks: int = 1, modifiers: list[str] | None = None) -> None:
        if button not in BUTTON_FLAGS:
            raise BackendError("button: left, right or middle")
        vks = [self._vk(m)[0] for m in (modifiers or [])]
        pressed = []
        try:
            for vk in vks:
                self._send([self._key(vk, False)])
                pressed.append(vk)
            self.move(x, y)
            down, up = BUTTON_FLAGS[button]
            for i in range(max(1, min(clicks, 3))):
                if i:
                    time.sleep(0.05)
                self._send([self._mouse(down), self._mouse(up)])
        finally:
            for vk in reversed(pressed):
                try:
                    self._send([self._key(vk, True)])
                except BackendError:
                    pass

    def scroll(self, x: int, y: int, direction: str, amount: int) -> None:
        spec = {"up": (MOUSEEVENTF_WHEEL, 1), "down": (MOUSEEVENTF_WHEEL, -1),
                "right": (MOUSEEVENTF_HWHEEL, 1), "left": (MOUSEEVENTF_HWHEEL, -1)}.get(direction)
        if spec is None:
            raise BackendError("direction: up, down, left or right")
        self.move(x, y)
        for _ in range(max(1, min(int(amount), 30))):
            self.check_stop()
            self._send([self._mouse(spec[0], data=spec[1] * WHEEL_DELTA)])
            time.sleep(0.02)

    def _vk(self, name: str, shortcut: bool = False) -> tuple[int, bool]:
        """Canonical key name -> (virtual key, needs shift); see resolve_vk for punctuation."""
        def scan(ch: str) -> int:
            tid = self.api.GetWindowThreadProcessId(self.api.GetForegroundWindow(), None)
            return self.api.VkKeyScanExW(ch, self.api.GetKeyboardLayout(tid))
        return resolve_vk(name, scan, shortcut)

    def keys(self, combos: list[str]) -> None:
        plans = []
        for combo in combos:  # resolve everything first, so an unknown name presses nothing
            parts = combo.split("+")
            mods = [VK[m] for m in parts[:-1] if m in MODIFIERS]
            if len(mods) != len(parts) - 1:
                raise BackendError(f'in "{combo}" the modifiers must be ctrl/alt/shift/super')
            vk, shift = self._vk(parts[-1], shortcut=bool({VK["ctrl"], VK["alt"]} & set(mods)))
            if shift and VK["shift"] not in mods:
                mods.append(VK["shift"])
            plans.append((mods, vk))
        for i, (mods, vk) in enumerate(plans):
            if i:
                time.sleep(0.06)
            self.check_stop()
            seq = [m for m in mods if m != vk]
            down = [self._key(m, False) for m in seq] + [self._key(vk, False)]
            up = [self._key(vk, True)] + [self._key(m, True) for m in reversed(seq)]
            try:
                self._send(down)
            finally:
                self._send(up)

    def _spec_input(self, spec: tuple) -> INPUT:
        kind, code, up = spec
        if kind == "vk":
            return self._key(code, up)
        flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0)
        return INPUT(INPUT_KEYBOARD, _INPUTUNION(ki=KEYBDINPUT(0, code, flags, 0, 0)))

    def _send_specs(self, specs: list) -> None:
        """One SendInput call for whole character groups; never leaves shift held on a short send."""
        events = [self._spec_input(sp) for sp in specs]
        arr = (INPUT * len(events))(*events)
        sent = self.api.SendInput(len(events), arr, ctypes.sizeof(INPUT))
        if sent != len(events):
            err = ctypes.get_last_error()
            for vk in stuck_modifiers(specs, sent):  # never leave shift held
                try:
                    self._send([self._key(vk, True)])
                except BackendError:
                    pass
            raise BackendError(f"SendInput sent {sent} of {len(events)} events (error {err}): "
                               "the window runs as administrator, or UAC or the lock screen is open")

    def _foreground_exe(self) -> str:
        pid = DWORD(0)
        self.api.GetWindowThreadProcessId(self.api.GetForegroundWindow(), ctypes.byref(pid))
        return self._exe(pid.value) if pid.value else ""

    def type_text(self, text: str) -> None:
        # KEYEVENTF_UNICODE per UTF-16 unit: any script, emoji (surrogate pairs), no clipboard.
        # "\n" is Shift+Enter (see NEWLINE_GROUP). Batches hold whole characters only.
        # In a terminal a newline runs the line: the same rule as on Linux (base.terminal_line), only
        # one trailing "\n" is allowed and it becomes a plain Return; more lines raise BackendError.
        press_return = False
        try:
            terminal = is_terminal_exe(self._foreground_exe())
        except Exception:
            terminal = False
        if terminal:
            text, press_return = terminal_line(text)
        groups = char_groups(text)
        if press_return:
            groups.append((("vk", VK_RETURN, False), ("vk", VK_RETURN, True)))
        for specs in batch_groups(groups):
            self.check_stop()
            self.check_target()
            self._send_specs(specs)
            time.sleep(0.005)

    # ================= windows & apps =================

    def _exe(self, pid: int) -> str:
        h = self.api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf, size = ctypes.create_unicode_buffer(1024), DWORD(1024)
            return buf.value if self.api.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) else ""
        finally:
            self.api.CloseHandle(h)

    def _bounds(self, hwnd: int) -> tuple[int, int, int, int]:
        r = RECT()
        if self.api.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(r), ctypes.sizeof(r)) != 0:  # EXTENDED_FRAME_BOUNDS
            self.api.GetWindowRect(hwnd, ctypes.byref(r))
        return r.left, r.top, r.right - r.left, r.bottom - r.top

    def _is_app_window(self, hwnd: int) -> bool:
        a = self.api
        # Owned windows are kept: "Save As" and other dialogs are owned by their main window and must
        # be listable and focusable. Owned palettes and popups are dropped by the tool-window and
        # cloaked checks below (and most have no title).
        if not a.IsWindowVisible(hwnd) or a.GetWindowTextLengthW(hwnd) <= 0:
            return False
        ex = a.GetWindowLongW(hwnd, -20) & 0xFFFFFFFF  # GWL_EXSTYLE
        if ex & 0x80 and not ex & 0x40000:  # WS_EX_TOOLWINDOW without WS_EX_APPWINDOW
            return False
        cloaked = DWORD(0)  # DWMWA_CLOAKED: suspended UWP apps and other virtual desktops
        if a.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4) == 0 and cloaked.value:
            return False
        cls = ctypes.create_unicode_buffer(256)
        a.GetClassNameW(hwnd, cls, 256)
        return cls.value not in SKIP_CLASSES

    def windows(self) -> list[dict]:
        a, found = self.api, []

        def cb(hwnd, _):
            try:
                if hwnd and self._is_app_window(hwnd):
                    found.append(hwnd)
            except Exception:
                pass
            return True
        a.EnumWindows(a.WNDENUMPROC(cb), 0)
        fg = a.GetForegroundWindow() or 0
        out = []
        for hwnd in found:
            n = a.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 2)
            a.GetWindowTextW(hwnd, buf, n + 2)
            pid = DWORD(0)
            a.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            app = os.path.splitext(os.path.basename(self._exe(pid.value)))[0]
            x, y, w, h = self._bounds(hwnd)
            out.append({"id": str(hwnd), "title": buf.value, "app": app, "pid": pid.value, "x": x, "y": y,
                        "w": w, "h": h, "active": hwnd == fg, "hidden": bool(a.IsIconic(hwnd)), "desk": 0})
        return out

    def _hwnd(self, window: dict) -> int:
        try:
            hwnd = int(window["id"], 0)
        except (KeyError, TypeError, ValueError):
            raise BackendError("the window has no valid id")
        if not self.api.IsWindow(hwnd):
            raise BackendError(f"window {hwnd} is already closed")
        return hwnd

    def focus(self, window: dict) -> None:
        a, hwnd = self.api, self._hwnd(window)
        if a.IsIconic(hwnd):
            a.ShowWindow(hwnd, 9)  # SW_RESTORE
        if a.SetForegroundWindow(hwnd) and a.GetForegroundWindow() == hwnd:
            return
        # Foreground lock: an ALT tap makes us "the last input source", then attach to the owner thread.
        self._send([self._key(0x12, False), self._key(0x12, True)])
        fg_thread = a.GetWindowThreadProcessId(a.GetForegroundWindow(), None)
        me = a.GetCurrentThreadId()
        attached = bool(fg_thread) and fg_thread != me and a.AttachThreadInput(me, fg_thread, True)
        try:
            a.BringWindowToTop(hwnd)
            a.SetForegroundWindow(hwnd)
        finally:
            if attached:
                a.AttachThreadInput(me, fg_thread, False)
        for _ in range(10):
            if a.GetForegroundWindow() == hwnd:
                return
            time.sleep(0.03)
        raise BackendError("Windows refused to bring the window to the front (focus lock); click it")

    @staticmethod
    def _find_app(name: str) -> tuple[str, str] | None:
        """(path, how) via App Paths, PATH, then Start Menu shortcuts."""
        import winreg
        exe = name if name.lower().endswith(".exe") else name + ".exe"
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}") as k:
                    path = os.path.expandvars(winreg.QueryValueEx(k, "")[0]).strip('"')
                if os.path.isfile(path):
                    return path, "App Paths"
            except OSError:
                pass
        if p := shutil.which(name):
            return p, "PATH"
        q, hits = name.casefold(), []
        for base in (os.environ.get("APPDATA"), os.environ.get("PROGRAMDATA")):
            d = os.path.join(base or "", "Microsoft", "Windows", "Start Menu", "Programs")
            for dirpath, _, files in os.walk(d) if base else ():
                for f in files:
                    stem = f[:-4].casefold()
                    if f.lower().endswith(".lnk") and q in stem and "uninstall" not in stem:
                        hits.append((stem != q, len(stem), os.path.join(dirpath, f)))
        return (min(hits)[2], "Start menu shortcut") if hits else None

    def launch(self, app: str, accessibility: bool = True) -> str:
        app = app.strip()
        target = os.path.expandvars(os.path.expanduser(app))
        if "://" in app or app.lower().startswith("mailto:") or (os.path.exists(target) and not target.lower().endswith(".exe")):
            os.startfile(target)
            return f"opened {app}"
        found, args = self._find_app(target), []
        if not found and " " in app:  # "chrome --incognito", '"C:\\x y\\a.exe" arg'
            parts = [p.strip('"') for p in shlex.split(app, posix=False)]
            found, args = self._find_app(os.path.expandvars(parts[0])), parts[1:]
        if not found:
            raise BackendError(f'app "{app}" not found in App Paths, PATH or the Start menu')
        path, how = found
        if path.lower().endswith(CMD_SCRIPT_EXT):
            bad = [a for a in args if CMD_METACHARS & set(a)]
            if bad:
                raise BackendError(f'{os.path.basename(path)} runs through cmd.exe, and the argument "{bad[0]}" contains '
                                   "& | < > ^ or %: cmd would run it as a command. Remove these characters from the arguments")
        if accessibility and is_web_app(path):
            args.append("--force-renderer-accessibility")
        if path.lower().endswith(".lnk"):  # ShellExecute resolves the shortcut; no cmd.exe involved
            os.startfile(path, arguments=subprocess.list2cmdline(args)) if args else os.startfile(path)
        else:
            subprocess.Popen([path, *args], close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, cwd=os.path.dirname(path) or None,
                             creationflags=0x00000008 | 0x00000200)  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        note = " (if the program was already open, the accessibility flag will not apply)" if "--force-renderer-accessibility" in args else ""
        return f"launched {os.path.basename(path)} ({how}){note}"

    # ================= accessibility (UI Automation) =================

    def _uia(self):
        """(module, IUIAutomation, cache request) for the UIA worker thread, created on first use."""
        ctx = getattr(self._tls, "ctx", None)
        if ctx is None:
            import comtypes
            import comtypes.client
            try:
                comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            except (OSError, AttributeError):
                pass  # already initialised in this thread
            _keep_mta()
            comtypes.client.GetModule("UIAutomationCore.dll")
            from comtypes.gen import UIAutomationClient as UIA
            auto = comtypes.client.CreateObject(UIA.CUIAutomation, interface=UIA.IUIAutomation)
            cr = auto.CreateCacheRequest()
            for pid in CACHE_PROPS:
                cr.AddProperty(pid)
            ctx = self._tls.ctx = (UIA, auto, cr)
        return ctx

    def _run_uia(self, fn, timeout: float = 30):
        """All COM objects live on one worker thread; a hung provider gets the worker replaced."""
        fut = self._pool.submit(fn)
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            self._pool.shutdown(wait=False)
            self._pool = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="uia")
            raise BackendError(f"UI Automation did not respond within {timeout:.0f} s (the app hangs or a modal dialog is open)")
        except ImportError:
            raise BackendError("comtypes is not installed: pip install comtypes")
        except BackendError:
            raise
        except Exception as e:
            raise BackendError(f"UI Automation: {e}")

    @staticmethod
    def _cached(el, pid, kind=None, default=None):
        try:
            v = el.GetCachedPropertyValue(pid)
        except Exception:
            return default
        if kind is not None and not isinstance(v, kind):
            return default  # the "not supported" sentinel is a COM object
        return v

    def _item(self, el) -> dict | None:
        """Cached element -> a11y item dict (role "" for non-interactive nodes)."""
        c = self._cached
        ctype = c(el, P_CTYPE, int, 0)
        password = c(el, P_PASSWORD, bool, False)
        readonly = c(el, P_READONLY, bool, None)
        role = ROLE_OF.get(ctype, "")
        if ctype == CT_DOCUMENT and readonly is False and c(el, P_FOCUSABLE, bool, False):
            role = "text"
        if password and ctype in (CT_EDIT, CT_DOCUMENT):
            role = "password text"
        rid = c(el, P_RUNTIME, (tuple, list), None)
        if rid is None:
            try:
                rid = tuple(el.GetRuntimeId())
            except Exception:
                rid = ()
        item = {"path": ".".join(str(int(i)) for i in rid), "role": role,
                "name": (c(el, P_NAME, str, "") or "")[:80], "states": []}
        r = c(el, P_RECT, (tuple, list), None)
        if r and len(r) == 4:
            item.update(x=round(r[0]), y=round(r[1]), w=round(r[2]), h=round(r[3]))
        for state, ok in (("focused", c(el, P_FOCUS, bool, False)), ("checked", c(el, P_TOGGLE, int, 0) == 1),
                          ("selected", c(el, P_SELECTED, bool, False)), ("expanded", c(el, P_EXPAND, int, -1) == 1),
                          ("editable", role in TEXT_ROLES and readonly is False)):
            if ok:
                item["states"].append(state)
        if not c(el, P_ENABLED, bool, True):
            item["states"].append("disabled")
        if not password:  # never read a password field
            value = c(el, P_VALUE, str, "")
            if value and (role in TEXT_ROLES or role == "combo box"):
                item["value"] = value[:80]
        item["_offscreen"] = c(el, P_OFFSCREEN, bool, False)
        item["_password"] = password
        item["_text"] = "" if password else (c(el, P_VALUE, str, "") or "")[:200_000]
        return item

    def _walk(self, window: dict, budget: int, visit) -> str:
        """Pre-order walk of the window's ControlView with cached properties; visit(el, item) -> True stops."""
        hwnd = self._hwnd(window)
        _, auto, cr = self._uia()
        walker = auto.ControlViewWalker
        root = auto.ElementFromHandleBuildCache(hwnd, cr)
        title = self._cached(root, P_NAME, str, "") or window.get("title", "")
        stack, left = [(root, True)], budget
        while stack and left > 0:
            el, is_root = stack.pop()
            left -= 1
            try:
                item = self._item(el)
            except Exception:
                continue
            if item["_offscreen"] and not is_root:
                continue  # like STATE_SHOWING in AT-SPI: skip the whole hidden subtree
            if visit(el, item):
                break
            kids = []
            try:
                child = walker.GetFirstChildElementBuildCache(el, cr)
                while child and len(kids) < 500:
                    kids.append(child)
                    child = walker.GetNextSiblingElementBuildCache(child, cr)
            except Exception:
                pass
            stack.extend((k, False) for k in reversed(kids))
        return title

    @staticmethod
    def _public(item: dict) -> dict:
        return {k: v for k, v in item.items() if not k.startswith("_")}

    def _usable(self, item: dict) -> bool:
        named = item["name"] or item.get("value") or item["role"] in TEXT_ROLES
        return bool(item["role"] and named and item.get("w", 1) > 0 and item.get("h", 1) > 0)

    def a11y_tree(self, window: dict, query: str = "", role: str = "") -> dict:
        def work():
            out, total = [], [0]
            match = matcher(query, role) if (query or role) else None

            def visit(_, item):
                if not self._usable(item):
                    return False
                total[0] += 1
                if match is None:
                    if len(out) < LIMIT:
                        out.append(self._public(item))
                elif (rank := match(item)) is not None:
                    out.append((rank, len(out), self._public(item)))
                return False
            title = self._walk(window, SEARCH_BUDGET if match else BUDGET, visit)
            if match is not None:
                out.sort(key=lambda x: x[:2])
                total[0] = len(out)  # total = matches, not all elements
                out = [x[2] for x in out[:LIMIT]]
            return {"window": title, "items": out, "total": total[0]}
        return self._run_uia(work, timeout=60)

    def _resolve(self, window: dict, item: dict):
        """Find the live element by runtime id; None if it is gone or no longer the same control."""
        found = []

        def visit(el, it):
            if it["path"] == item.get("path"):
                if it["role"] == item.get("role") and it["name"] == item.get("name"):
                    found.append((el, it))
                return True
            return False
        self._walk(window, SEARCH_BUDGET, visit)
        return found[0] if found else (None, None)

    @staticmethod
    def _pattern(UIA, el, pat_id, iface):
        try:
            p = el.GetCurrentPattern(pat_id)
            return p.QueryInterface(iface) if p else None
        except Exception:
            return None

    def a11y_act(self, window: dict, item: dict) -> dict:
        if item.get("role") == "password text":  # refused here too, not only in the server
            return {"error": PASSWORD_MSG}

        def work():
            UIA = self._uia()[0]
            el, it = self._resolve(window, item)
            if el is None:
                return {"error": "stale"}
            if it["_password"] or it["role"] == "password text":
                return {"error": PASSWORD_MSG}
            if it["role"] not in TEXT_ROLES:  # invoking an entry could submit it; a click just focuses
                def expand(p):
                    if p.CurrentExpandCollapseState == 1:
                        p.Collapse()
                        return "collapse"
                    p.Expand()
                    return "expand"
                for pid, iface, act in ((PAT_INVOKE, UIA.IUIAutomationInvokePattern, lambda p: p.Invoke() or "invoke"),
                                        (PAT_TOGGLE, UIA.IUIAutomationTogglePattern, lambda p: p.Toggle() or "toggle"),
                                        (PAT_SELITEM, UIA.IUIAutomationSelectionItemPattern, lambda p: p.Select() or "select"),
                                        (PAT_EXPAND, UIA.IUIAutomationExpandCollapsePattern, expand)):
                    if not (p := self._pattern(UIA, el, pid, iface)):
                        continue
                    try:
                        return {"ok": True, "action": act(p)}
                    except Exception as e:
                        code = (getattr(e, "hresult", None) or 0) & 0xFFFFFFFF
                        if code in NO_ACTION:
                            continue  # nothing happened: try the next
                        if code == ELEMENT_DISABLED:
                            return {"error": "the element is disabled: nothing was pressed"}
                        return {"error": UNKNOWN_RESULT_MSG}  # another pattern or a click could press it twice
            out = {"ok": False}
            try:  # fresh position for the mouse fallback
                r = el.CurrentBoundingRectangle
                out.update(x=r.left, y=r.top, w=r.right - r.left, h=r.bottom - r.top)
            except Exception:
                out.update({k: it[k] for k in ("x", "y", "w", "h") if k in it})
            return out
        return self._run_uia(work, timeout=20)

    def a11y_set_text(self, window: dict, item: dict, text: str) -> dict:
        if item.get("role") == "password text":  # refused before touching UIA
            return {"error": "password"}

        def work():
            UIA = self._uia()[0]
            el, it = self._resolve(window, item)
            if el is None:
                return {"error": "stale"}
            if it["_password"] or it["role"] == "password text":
                return {"error": "password"}
            p = self._pattern(UIA, el, PAT_VALUE, UIA.IUIAutomationValuePattern)
            if p is None:
                return {"error": "the field does not accept input through UI Automation (no ValuePattern)"}
            try:
                p.SetValue(text)
                got = p.CurrentValue or ""
            except Exception as e:
                return {"error": f"UI Automation could not write the text: {e}"}
            return {"ok": True, "value": got, "match": got == text}
        return self._run_uia(work, timeout=20)

    def a11y_focus(self, window: dict, item: dict) -> dict:
        """UIA SetFocus, then HasKeyboardFocus must read True (polled briefly: focus moves async)."""
        def work():
            self._uia()
            el, _ = self._resolve(window, item)
            if el is None:
                return {"error": "stale"}
            try:
                el.SetFocus()
            except Exception as e:
                return {"ok": False, "error": f"UI Automation could not set focus: {e}"}
            for _ in range(10):
                try:
                    if el.CurrentHasKeyboardFocus:
                        return {"ok": True}
                except Exception:
                    pass
                time.sleep(0.03)
            return {"ok": False, "error": "focus not confirmed: the element does not report HasKeyboardFocus after SetFocus"}
        return self._run_uia(work, timeout=20)

    def a11y_text(self, window: dict, limit: int = TEXT_LIMIT) -> str:
        def work():
            out, seen, size = [], set(), [0]

            def visit(_, item):
                for part in (item["name"] if not item["_password"] else "", item["_text"]):
                    part = " ".join(part.split())
                    if part and part not in seen:
                        seen.add(part)
                        out.append(part)
                        size[0] += len(part) + 1
                return size[0] >= limit
            self._walk(window, SEARCH_BUDGET, visit)
            return "\n".join(out)[:limit]
        return self._run_uia(work, timeout=60)

    # ================= misc =================

    def release_all(self) -> None:
        """Mouse up for every button and key up for every modifier (left and right variants), one
        SendInput each so one refusal (UAC, secure desktop) does not keep the rest held. Never raises."""
        makers = [lambda up=up: self._mouse(up) for _, up in BUTTON_FLAGS.values()]
        makers += [lambda vk=vk: self._key(vk, True)  # shift/ctrl/alt (generic, left, right), win L+R
                   for vk in (0x10, 0xA0, 0xA1, 0x11, 0xA2, 0xA3, 0x12, 0xA4, 0xA5, 0x5B, 0x5C)]
        for make in makers:
            try:
                self._send([make()])
            except Exception:
                pass

    def idle_ms(self) -> int | None:
        info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
        if not self.api.GetLastInputInfo(ctypes.byref(info)):
            return None
        return (self.api.GetTickCount() - info.dwTime) & 0xFFFFFFFF  # both wrap after 49.7 days

    def terminal_paste_combo(self) -> str | None:
        return None  # type_text sends Unicode keystrokes, terminals included

    def doctor(self) -> list[tuple[str, bool | None, str]]:
        """ok is True (works), False (broken) or None (could not be checked)."""
        rows = []
        ver = sys.getwindowsversion()
        rows.append(("Windows", ver.major >= 10, f"{platform.platform()} (build {ver.build})"))
        try:
            u = self.api.user32
            u.GetThreadDpiAwarenessContext.restype = HANDLE
            u.GetAwarenessFromDpiAwarenessContext.restype, u.GetAwarenessFromDpiAwarenessContext.argtypes = ctypes.c_int, [HANDLE]
            aw = u.GetAwarenessFromDpiAwarenessContext(u.GetThreadDpiAwarenessContext())
            rows.append(("DPI awareness", aw == 2, {0: "unaware: coordinates will be distorted at a scale other than 100%",
                                                     1: "system aware: coordinates will drift on monitors with a different scale",
                                                     2: f"per-monitor ({self.dpi_note})"}.get(aw, str(aw))))
        except (OSError, AttributeError) as e:
            rows.append(("DPI awareness", None, f"not checked: {e}"))
        try:
            ms = self.monitors()
            img = self.grab(ms[0]["left"], ms[0]["top"], 32, 32)  # a real grab, not just the monitor list
            if img.size != (32, 32):
                raise BackendError(f"the capture returned {img.size[0]}x{img.size[1]} instead of 32x32")
            rows.append(("mss / screenshot", True, f"{len(ms) - 1} monitor(s), desktop {ms[0]['width']}x{ms[0]['height']}"))
        except Exception as e:
            rows.append(("mss / screenshot", False, f"{e} (pip install mss)"))
        try:
            hkl = self.api.GetKeyboardLayout(self.api.GetWindowThreadProcessId(self.api.GetForegroundWindow(), None))
            lang = (hkl or 0) & 0xFFFF
            us = lang == 0x0409
            rows.append(("keyboard layout", True, "English (US)" if us else
                         f"LANGID 0x{lang:04x}: ctrl/alt shortcuts press keys by the US layout; a single punctuation "
                         "mark in key() follows the current layout (an error if it is not there)"))
        except Exception as e:
            rows.append(("keyboard layout", None, f"not detected: {e}"))
        try:
            self._run_uia(lambda: self._uia() and True, timeout=20)
            rows.append(("UI Automation (comtypes)", True, "works"))
        except BackendError as e:
            rows.append(("UI Automation (comtypes)", False, str(e)))
        try:
            admin = bool(ctypes.WinDLL("shell32").IsUserAnAdmin())
        except (OSError, AttributeError):
            admin = False
        rows.append(("privileges", True, "administrator" if admin else
                     "regular user: windows that run as administrator cannot be controlled (UIPI)"))
        rows.append(("human detector", self.idle_ms() is not None, "GetLastInputInfo"))
        return rows
