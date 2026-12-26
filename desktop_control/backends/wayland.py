"""Linux Wayland backend.

Wayland has no universal API for screenshots, input or window lists, so every subsystem picks
a tool per compositor (detected from the environment) and doctor() reports each choice:

  screenshots  grim (wlroots) > spectacle (KDE) > org.gnome.Shell.Screenshot > XDG portal > gnome-screenshot
  mouse        hyprctl movecursor > zwlr_virtual_pointer_v1 (sway and other wlroots compositors that list
               it, see wl_pointer.py) > dotool (uinput, absolute device) >
               ydotool (uinput, needs ydotoold; NOT on KDE, see below)
  keys, text   wtype (wlroots virtual keyboard, layout-aware; ASCII text) > ydotool + wl-copy paste
               (non-ASCII text is pasted through wl-copy even with wtype: wtype mangles it in Chromium)
  windows      swaymsg / hyprctl / kdotool / GNOME "Window Calls" extension > AT-SPI frames

Coordinates are compositor LOGICAL pixels (what window rects and cursor commands use). With
output scaling the captured image is resized to logical size, so pixels stay 1:1 with clicks.

Known limits:
- cursor(): Hyprland (hyprctl cursorpos) and KDE with a working kdotool (getmouselocation) report
  the real pointer (cursor_is_real = True). Elsewhere it is the last position WE moved to and
  cursor_is_real = False. Where the pointer is real, every move() reads it back (POINTER_TOLERANCE
  px, up to POINTER_WAIT s) and raises BackendError on a miss, so no click follows a wrong move.
- idle_ms(): no portable idle query on Wayland, returns None. Human-takeover detection therefore
  works only where the pointer is real (Hyprland, KDE+kdotool), and only for the mouse (the server
  compares the pointer with where we left it); keyboard use is never noticed.
- Key codes for ydotool assume a US layout (wtype is layout-aware).
- ydotool moves through a virtual relative mouse: pointer acceleration distorts it, and
  `ydotool mousemove --absolute` on KWin always lands at 0,0 with exit code 0 (the ydotoold device
  has no EV_ABS: it jumps to the corner, then KWin drops the relative offset). So on KDE the mouse
  is dotool only and there is no ydotool fallback: a blind click at 0,0 is worse than an error.
- dotool: `mouseto X Y` takes fractions 0..1 of the whole virtual desktop (monitors()[0]); dotool
  1.6 clamps an out-of-range value badly (y becomes 0), so dotool_mouseto() clamps first. Actions go
  as stdin lines, never through a shell. When dotoold is reading its FIFO ($DOTOOL_PIPE or
  /tmp/dotool-pipe) they are written through dotoolc; otherwise the backend keeps ONE dotool
  process of its own alive and writes to its stdin. A fresh dotool needs time for the compositor to
  register its virtual devices (DOTOOL_INIT_DELAY, env DESKTOP_DOTOOL_DELAY, default 0.5 s, paid
  once), and a long-lived process also keeps a pressed button pressed between calls (drag): a
  dotool per call would destroy its device, and with it the held button.
- KDE windows: kdotool lists them; "hidden" (minimized) comes from org.kde.KWin.getWindowInfo over
  gdbus/qdbus6/qdbus, since KWin keeps a minimized window's geometry. Without that D-Bus call hidden
  is None (unknown). Untitled plasmashell windows (panels, desktop) are dropped.
- AT-SPI extents on Wayland are often window-relative (GTK4, some Qt) or 0: see _fix_items().
  On sway the helper is asked for WINDOW_COORDS (env ATSPI_COORDS=window; it answers "coords":
  "window" when it honours that) and boxes are offset by the client surface origin (node rect +
  window_rect), not the container rect: that was a title bar off and hit the neighbouring element.
- sway without zwlr_virtual_pointer_v1: `swaymsg seat cursor` moves and clicks, but windows see no motion
  while a button is held and no wheel events: drag is refused, and so is scroll without dotool.
- GNOME without the Window Calls extension is the weakest path: windows come from AT-SPI frames,
  whose geometry is frequently 0,0, and focusing relies on AT-SPI grabFocus.
"""
from __future__ import annotations

import ast
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

from PIL import Image

from .. import desktop_entry
from ..a11y import sanitize
from ..apps import is_chromium_like
from ..atspi_client import call as atspi_call
from ..clip_owner import ClipOwnerError
from ..keys import CHAR_PUNCT, MODIFIERS, NAMED, PUNCT_CHAR, PUNCT_NAMES
from ..wl_clip_owner import UNSUPPORTED, WlClipOwner
from ..wl_pointer import MANAGER, PointerError, Unsupported, VirtualPointer
from .base import SECRET_CLEARED, SECRET_GONE, SECRET_HINT, Backend, BackendError, terminal_line, text_plan

SYS_PY = os.environ.get("DESKTOP_SYSTEM_PYTHON", "/usr/bin/python3")  # needs pyatspi + gi
WLROOTS = {"sway", "hyprland", "river", "labwc", "wayfire", "niri", "dwl", "hikari", "cage"}
TERMINALS = ("gnome-terminal", "terminal", "kitty", "alacritty", "konsole", "tilix", "terminator",
             "wezterm", "ptyxis", "ghostty", "tabby", "guake", "yakuake", "foot", "st-256color")
LEGACY_TERMINALS = ("xterm", "urxvt", "rxvt")
INSTALL = {  # package names: apt / dnf / pacman
    "grim": "apt install grim | dnf install grim | pacman -S grim",
    "ydotool": "apt install ydotool | dnf install ydotool | pacman -S ydotool",
    "wtype": "apt install wtype | dnf install wtype | pacman -S wtype",
    "wl-clipboard": "apt install wl-clipboard | dnf install wl-clipboard | pacman -S wl-clipboard",
    "kdotool": "cargo install kdotool (or AUR kdotool-git)",
    "pyatspi": "apt install python3-pyatspi | dnf install python3-pyatspi | pacman -S python-atspi",
    "dotool": ("Arch: pacman -S dotool or from AUR (yay -S dotool); Debian/Ubuntu/Fedora: build from "
               "git.sr.ht/~geb/dotool. Then give access to /dev/uinput: sudo usermod -aG input $USER, "
               "sudo modprobe uinput (permanently: echo uinput | sudo tee /etc/modules-load.d/uinput.conf), "
               "log in again. For speed: systemctl --user enable --now dotoold"),
}
POINTER_TOLERANCE = 2   # px: a move counts as done when the real pointer is this close
POINTER_WAIT = 0.2      # s: how long move() waits for the real pointer to arrive
# Seconds a fresh dotool needs before the compositor sees its virtual devices (events sent earlier
# are lost). Paid once per backend: the dotool process is kept alive afterwards.
DOTOOL_INIT_DELAY = float(os.environ.get("DESKTOP_DOTOOL_DELAY", "0.5"))

# ---- Linux input event codes (linux/input-event-codes.h) ----
EVDEV = {"Escape": 1, "BackSpace": 14, "Tab": 15, "Return": 28, "space": 57, "Caps_Lock": 58, "Print": 99,
         "Home": 102, "Up": 103, "Prior": 104, "Left": 105, "Right": 106, "End": 107, "Down": 108, "Next": 109,
         "Insert": 110, "Delete": 111, "Menu": 127,
         "ctrl": 29, "shift": 42, "alt": 56, "super": 125}
EVDEV.update({f"F{i}": 58 + i for i in range(1, 11)})
EVDEV.update({"F11": 87, "F12": 88})
EVDEV.update({f"F{i}": 170 + i for i in range(13, 25)})  # KEY_F13 = 183
_ROWS = {"1234567890-=": 2, "qwertyuiop[]": 16, "asdfghjkl;'`": 30, "zxcvbnm,./": 44}
CHARS: dict[str, tuple[int, bool]] = {}  # char -> (code, needs shift); ASSUMES A US LAYOUT (evdev codes are positions)
for _row, _start in _ROWS.items():
    for _i, _c in enumerate(_row):
        CHARS[_c] = (_start + _i, False)
CHARS["\\"] = (43, False)
for _c in "abcdefghijklmnopqrstuvwxyz":
    CHARS[_c.upper()] = (CHARS[_c][0], True)
for _shifted, _base in zip('!@#$%^&*()_+{}:"~<>?|', "1234567890-=[];'`,./\\"):
    CHARS[_shifted] = (CHARS[_base][0], True)
CHARS[" "] = (57, False)
WTYPE_MODS = {"ctrl": "ctrl", "alt": "alt", "shift": "shift", "super": "logo"}
# GTK3 ignores a lone Return/BackSpace/ctrl+a from wtype (the virtual keyboard goes away before the
# key is processed); one more no-op key at the end makes it stick. Verified on headless sway 1.9.
WTYPE_FLUSH = ["-k", "VoidSymbol"]


def _split(combo: str) -> tuple[list[str], str]:
    """'ctrl+shift+t' -> (['ctrl', 'shift'], 't'). keys.parse sends the plus key as 'plus'; a raw
    'ctrl++' from an older caller still splits to (['ctrl'], '+')."""
    if combo.endswith("+") and (combo == "+" or combo.endswith("++")):
        return [m for m in combo[:-2].split("+") if m], "+"
    *mods, key = combo.split("+")
    return mods, key


def keycodes(combo: str) -> list[int]:
    """'ctrl+shift+t' -> [29, 42, 20]. Shift is added for shifted characters. Raises on unknown names."""
    mods, key = _split(combo)
    codes = []
    for m in mods:
        if m not in MODIFIERS:
            raise BackendError(f'unknown modifier "{m}"')
        codes.append(EVDEV[m])
    key = PUNCT_CHAR.get(key, key)  # 'plus' -> '+' (shift + KEY_EQUAL on a US layout)
    if key in EVDEV:
        code, shift = EVDEV[key], False
    elif len(key) == 1 and key in CHARS:
        code, shift = CHARS[key]
    else:
        raise BackendError(f'unknown key "{key}": ydotool knows Latin letters, digits, US layout symbols and '
                          "Return/Escape/Tab/F1..F24/arrows (type Cyrillic with type_text)")
    if shift and EVDEV["shift"] not in codes:
        codes.append(EVDEV["shift"])
    return codes + [code]


def ydotool_key_args(combo: str) -> list[str]:
    """ydotool >= 1.0 'key' arguments: press all, release in reverse."""
    codes = keycodes(combo)
    return [f"{c}:1" for c in codes] + [f"{c}:0" for c in reversed(codes)]


def wtype_args(combo: str) -> list[str]:
    mods, key = _split(combo)
    args = []
    for m in mods:
        if m not in WTYPE_MODS:
            raise BackendError(f'unknown modifier "{m}"')
        args += ["-M", WTYPE_MODS[m]]
    if key in MODIFIERS:
        args += ["-k", {"ctrl": "Control_L", "alt": "Alt_L", "shift": "Shift_L", "super": "Super_L"}[key]]
    elif key in NAMED or key in PUNCT_NAMES:
        args += ["-k", key]  # wtype resolves xkb keysym names (plus, minus, Return...) on the active layout
    elif key in CHAR_PUNCT or key == " ":
        args += ["-k", CHAR_PUNCT.get(key, "space")]  # raw '-'/'+' would be misparsed as options
    elif len(key) == 1 and key.isascii() and key.isalnum():
        args += ["-k", key]  # letters and digits are their own keysym names
    elif len(key) == 1:
        args += [key]  # other Unicode: typed as text while the modifiers are held
    else:
        raise BackendError(f'unknown key "{key}"')
    for m in reversed(mods):
        args += ["-m", WTYPE_MODS[m]]
    return args


def wtype_text_calls(text: str) -> list[list[str]]:
    """type_text through wtype -> argument lists, one wtype run each. Text goes after "--" (so a
    leading "-" is not an option), which must end a run; keys before it: "\n" is Shift+Enter, "\t"
    is Tab. Raw "\n" is never sent as text: wtype would turn it into a plain Return."""
    calls: list[list[str]] = []
    cur: list[str] = []
    for kind, chunk in text_plan(text):
        if kind == "text":
            calls.append(cur + ["--", chunk])
            cur = []
        elif kind == "newline":
            cur += ["-M", "shift", "-k", "Return", "-m", "shift"]
        else:
            cur += ["-k", "Tab"]
    if cur:
        calls.append(cur)
    return calls


def dotool_pipe() -> str:
    """The FIFO dotoold reads and dotoolc writes (same rule as both scripts)."""
    return os.environ.get("DOTOOL_PIPE") or "/tmp/dotool-pipe"


def dotool_mouseto(x: int, y: int, root: dict) -> str:
    """Absolute pixel -> dotool `mouseto` with fractions of the whole virtual desktop (root =
    monitors()[0]). Clamped here: dotool 1.6 turns an out-of-range y into 0."""
    fx = min(1.0, max(0.0, (x - root["left"]) / max(1, root["width"])))
    fy = min(1.0, max(0.0, (y - root["top"]) / max(1, root["height"])))
    return f"mouseto {fx:.6f} {fy:.6f}"


# ---- pure parsers (unit-testable on fabricated JSON) ----

def parse_kwin_info(text: str) -> dict:
    """org.kde.KWin.getWindowInfo output -> {key: bool|str}. Understands gdbus
    ("({'minimized': <false>, 'caption': <'x'>},)") and qdbus ("minimized: false") forms;
    only booleans are converted, the rest stays text."""
    out: dict = {}
    for key, val in re.findall(r"'(\w+)': <([^>]*)>", text):
        out[key] = {"true": True, "false": False}.get(val, val.strip("'"))
    if not out:
        for ln in text.splitlines():
            key, sep, val = ln.partition(":")
            if sep and re.fullmatch(r"\w+", key.strip()):
                val = val.strip()
                out[key.strip()] = {"true": True, "false": False}.get(val, val)
    return out


def parse_kdotool_mouse(text: str) -> tuple[int, int]:
    """`kdotool getmouselocation --shell` ("X=..", "Y=..", ...) -> (x, y); ValueError if absent."""
    vals = dict(ln.strip().partition("=")[::2] for ln in text.splitlines() if "=" in ln)
    if "X" not in vals or "Y" not in vals:
        raise ValueError(f"kdotool getmouselocation: {text.strip()[:80]!r}")
    return int(float(vals["X"])), int(float(vals["Y"]))


def bbox(mons: list[dict]) -> list[dict]:
    if not mons:
        return []
    l, t = min(m["left"] for m in mons), min(m["top"] for m in mons)
    r, b = max(m["left"] + m["width"] for m in mons), max(m["top"] + m["height"] for m in mons)
    return [{"left": l, "top": t, "width": r - l, "height": b - t}] + mons


def _mon(x, y, w, h, scale=1.0, swap=False) -> dict:
    scale = float(scale or 1.0)
    w, h = (h, w) if swap else (w, h)
    return {"left": int(x), "top": int(y), "width": round(w / scale), "height": round(h / scale)}


def parse_hypr_monitors(data: list) -> list[dict]:
    return [_mon(m["x"], m["y"], m["width"], m["height"], m.get("scale", 1), m.get("transform", 0) % 2 == 1)
            for m in data if not m.get("disabled")]


def parse_sway_outputs(data: list) -> list[dict]:
    return [{"left": o["rect"]["x"], "top": o["rect"]["y"], "width": o["rect"]["width"], "height": o["rect"]["height"]}
            for o in data if o.get("active", True) and o.get("rect")]


def parse_wlr_randr(data: list) -> list[dict]:
    out = []
    for o in data:
        mode = next((m for m in o.get("modes", []) if m.get("current")), None)
        if not o.get("enabled", True) or not mode:
            continue
        swap = str(o.get("transform", "normal")).endswith(("90", "270"))
        out.append(_mon(o["position"]["x"], o["position"]["y"], mode["width"], mode["height"], o.get("scale", 1), swap))
    return out


def parse_kscreen(data: dict) -> list[dict]:
    out = []
    for o in data.get("outputs", []):
        if not (o.get("enabled") and o.get("connected", True)):
            continue
        mode = next((m for m in o.get("modes", []) if str(m.get("id")) == str(o.get("currentModeId"))), None)
        size = (mode or {}).get("size") or o.get("size")
        if not size:
            continue
        out.append(_mon(o["pos"]["x"], o["pos"]["y"], size["width"], size["height"], o.get("scale", 1),
                        o.get("rotation", 1) in (2, 8)))
    return out


def parse_sway_tree(tree: dict) -> list[dict]:
    """Walk a `swaymsg -t get_tree` dump into window dicts."""
    res, desks = [], {}

    def walk(node, ws_num, ws_name):
        if node.get("type") == "workspace":
            ws_name = node.get("name", "")
            ws_num = node.get("num", desks.setdefault(ws_name, len(desks)))
            if ws_num is None or ws_num < 0:
                ws_num = desks.setdefault(ws_name, len(desks))
        if node.get("type") in ("con", "floating_con") and node.get("pid") and not node.get("nodes"):
            r = node.get("rect", {})
            app = node.get("app_id") or (node.get("window_properties") or {}).get("class") or ""
            win = {"id": str(node["id"]), "title": node.get("name") or "", "app": app, "pid": int(node["pid"]),
                   "x": r.get("x", 0), "y": r.get("y", 0), "w": r.get("width", 0), "h": r.get("height", 0),
                   "active": bool(node.get("focused")),
                   "hidden": ws_name == "__i3_scratch" or node.get("visible") is False,
                   "desk": -1 if ws_name == "__i3_scratch" else int(ws_num or 0)}
            wr = node.get("window_rect")
            if wr:  # the client surface inside the container (past border and title bar)
                win["cx"], win["cy"] = win["x"] + wr.get("x", 0), win["y"] + wr.get("y", 0)
            res.append(win)
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            walk(child, ws_num, ws_name)

    walk(tree, 0, "")
    return res


def parse_hypr_clients(clients: list, active_addr: str = "") -> list[dict]:
    res = []
    for c in clients:
        if not c.get("mapped", True) or not c.get("address"):
            continue
        ws = c.get("workspace") or {}
        at, size = c.get("at") or [0, 0], c.get("size") or [0, 0]
        res.append({"id": c["address"], "title": c.get("title", ""), "app": c.get("class") or c.get("initialClass", ""),
                    "pid": int(c.get("pid") or 0), "x": at[0], "y": at[1], "w": size[0], "h": size[1],
                    "active": c["address"] == active_addr if active_addr else c.get("focusHistoryID") == 0,
                    "hidden": bool(c.get("hidden")) or str(ws.get("name", "")).startswith("special"),
                    "desk": int(ws.get("id", 0))})
    return res


def window_relative(items: list[dict], win: dict) -> bool:
    """Heuristic: AT-SPI extents are window-relative when some element sits left of / above the
    window's on-screen origin (impossible for absolute coordinates of in-window elements).

    A window at or near 0,0 gives no evidence either way and is treated as absolute. A "fits inside
    the window's own size" test adds nothing: any box with x >= win.x that fits in 0..win.w also fits
    in the absolute rect, so the case is ambiguous. Set DESKTOP_ATSPI_COORDS=absolute|window to force it."""
    if os.environ.get("DESKTOP_ATSPI_COORDS") in ("absolute", "window"):
        return os.environ["DESKTOP_ATSPI_COORDS"] == "window"
    boxes = [i for i in items if i.get("w", 0) > 0 and "x" in i]
    if not boxes or (win.get("x", 0) <= 0 and win.get("y", 0) <= 0):
        return False
    if any(b["x"] < win["x"] - 8 or b["y"] < win["y"] - 8 for b in boxes):
        return True
    return False


def _fix_items(items: list[dict], win: dict, coords: str = "") -> list[dict]:
    """Make AT-SPI boxes absolute: drop all-zero geometry, add the window origin to relative boxes.

    coords is what the helper says it returned: "window" (WINDOW_COORDS, asked for with env
    ATSPI_COORDS=window) is always relative, "desktop" never; "" (an older helper) falls back to the
    window_relative() heuristic. Relative boxes count from the client surface: the window's
    content origin "cx","cy" when known (sway window_rect: past border and title bar), else x,y."""
    for i in items:
        if "x" in i and i.get("w", 0) <= 0 and i.get("h", 0) <= 0 and i["x"] == 0 and i["y"] == 0:
            for k in ("x", "y", "w", "h"):
                i.pop(k, None)
    if coords == "window" or (coords != "desktop" and window_relative(items, win)):
        ox, oy = win.get("cx", win["x"]), win.get("cy", win["y"])
        for i in items:
            if "x" in i:
                i["x"] += ox
                i["y"] += oy
    return items


# ---- system-python snippets (pyatspi and gi live in the system python, not the venv) ----

PORTAL_SHOT = r'''
import json, os, gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib
bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
token = "dc%d" % os.getpid()
path = "/org/freedesktop/portal/desktop/request/%s/%s" % (bus.get_unique_name()[1:].replace(".", "_"), token)
loop, res = GLib.MainLoop(), {"code": -1}
def on(conn, sender, obj, iface, sig, params, *a):
    code, results = params.unpack()
    res.update(code=code, uri=results.get("uri", ""))
    loop.quit()
bus.signal_subscribe("org.freedesktop.portal.Desktop", "org.freedesktop.portal.Request", "Response", path,
                     None, Gio.DBusSignalFlags.NONE, on)
bus.call_sync("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop", "org.freedesktop.portal.Screenshot",
              "Screenshot", GLib.Variant("(sa{sv})", ("", {"handle_token": GLib.Variant("s", token),
              "interactive": GLib.Variant("b", False)})), GLib.VariantType("(o)"), Gio.DBusCallFlags.NONE, -1, None)
GLib.timeout_add_seconds(60, loop.quit)
loop.run()
print(json.dumps(res))
'''

ATSPI_FRAMES = r'''
import json, sys, pyatspi
out = []
for app in pyatspi.Registry.getDesktop(0):
    try:
        pid, aname = app.get_process_id(), app.name or ""
        n = app.childCount
    except Exception:
        continue
    if aname in ("gnome-shell", "mutter-x11-frames", "xdg-desktop-portal-gnome"):
        continue
    for i in range(min(n, 50)):
        try:
            w = app.getChildAtIndex(i)
            if w is None or w.getRoleName() not in ("frame", "dialog", "file chooser", "alert"):
                continue
            st = w.getState()
            e = w.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
            out.append({"pid": pid, "app": aname, "idx": i, "title": w.name or "", "x": e.x, "y": e.y,
                        "w": e.width, "h": e.height, "active": st.contains(pyatspi.STATE_ACTIVE),
                        "hidden": st.contains(pyatspi.STATE_ICONIFIED) or not st.contains(pyatspi.STATE_SHOWING)})
        except Exception:
            continue
print(json.dumps(out, ensure_ascii=False))
'''

ATSPI_FOCUS = r'''
import json, sys, pyatspi
pid, idx = int(sys.argv[1]), int(sys.argv[2])
for app in pyatspi.Registry.getDesktop(0):
    try:
        if app.get_process_id() != pid:
            continue
        w = app.getChildAtIndex(idx)
        ok = bool(w.queryComponent().grabFocus())
        print(json.dumps({"ok": ok}))
        sys.exit(0)
    except SystemExit:
        raise
    except Exception as e:
        print(json.dumps({"error": str(e)}))
        sys.exit(0)
print(json.dumps({"error": "window not found in AT-SPI"}))
'''


def _atspi_path() -> Path:
    pkg = Path(__file__).resolve().parents[1] / "atspi.py"
    return pkg if pkg.exists() else Path(__file__).resolve().parents[2] / "atspi.py"


class WaylandBackend(Backend):
    name = "wayland"
    doctor_covers_screenshot = True  # the "screenshot" row; never triggers the portal
    doctor_covers_takeover = True  # the "human detector" row

    def __init__(self) -> None:
        env = os.environ
        desk = (env.get("XDG_CURRENT_DESKTOP") or env.get("XDG_SESSION_DESKTOP") or "").lower()
        if env.get("HYPRLAND_INSTANCE_SIGNATURE"):
            self.compositor = "hyprland"
        elif env.get("SWAYSOCK"):
            self.compositor = "sway"
        elif env.get("KDE_FULL_SESSION") or "kde" in desk:
            self.compositor = "kde"
        elif "gnome" in desk or "unity" in desk:
            self.compositor = "gnome"
        else:
            self.compositor = next((w for w in WLROOTS if w in desk), desk.split(":")[0] or "unknown")
        self.wlroots = self.compositor in WLROOTS
        self._shot_method: str | None = None
        self._mon_cache: tuple[float, list[dict]] | None = None
        self._last = (0, 0)
        self._moved = False  # has move() run yet? until then _last means nothing
        # True only where cursor() asks the compositor; elsewhere it echoes our own last move, so the
        # server's "pointer moved away" takeover check must not trust it. KDE: probed lazily.
        self._cursor_real: bool | None = True if self.compositor == "hyprland" else (
            None if self.compositor == "kde" else False)
        self._ydo_legacy: bool | None = None
        self._dotool_proc: subprocess.Popen | None = None
        self._pointer: VirtualPointer | None = None
        self._pointer_why = ""  # why there is no virtual pointer
        self._wtype_holder: subprocess.Popen | None = None  # background wtype holding modifiers
        self._kwin_dbus: bool | None = None  # does org.kde.KWin.getWindowInfo answer?
        self._gnome_ext_ok: bool | None = None
        self._dotool_err: list[str] = []

    # ---------------- process helpers ----------------
    @staticmethod
    def _run(*cmd: str, stdin: bytes | None = None, timeout: float = 15, check: bool = True,
             env: dict | None = None) -> bytes:
        try:
            p = subprocess.run(cmd, input=stdin, capture_output=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            raise BackendError(f"{cmd[0]} did not respond within {timeout:g} s")
        except FileNotFoundError:
            raise BackendError(f"{cmd[0]} is not installed, run doctor")
        if check and p.returncode != 0:
            raise BackendError(f"{cmd[0]}: {(p.stderr or p.stdout).decode(errors='replace').strip()[:300] or 'error'}")
        return p.stdout

    def _json(self, *cmd: str):
        try:
            return json.loads(self._run(*cmd, timeout=5))
        except json.JSONDecodeError:
            raise BackendError(f"{cmd[0]}: unexpected reply")

    def _syspy(self, script: str, *args: str, timeout: float = 30):
        out = self._run(SYS_PY, "-I", "-c", script, *args, timeout=timeout)
        try:
            return json.loads(out.decode())
        except json.JSONDecodeError:
            raise BackendError("the system python did not return JSON (no pyatspi/gi?)")

    @staticmethod
    def _spawn(*cmd: str, env: dict | None = None) -> None:
        """Fully detached: inherited pipes make the MCP stdio transport hang on exit."""
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, env=env)

    @staticmethod
    def _has(tool: str) -> bool:
        return shutil.which(tool) is not None

    # ---------------- screen ----------------
    def monitors(self) -> list[dict]:
        if self._mon_cache and time.monotonic() - self._mon_cache[0] < 2:
            return self._mon_cache[1]
        mons = self._probe_monitors()
        if not mons:  # last resort: one monitor the size of a full screenshot
            img = self._full_shot()
            mons = [{"left": 0, "top": 0, "width": img.width, "height": img.height}]
        res = bbox(mons)
        self._mon_cache = (time.monotonic(), res)
        return res

    def _probe_monitors(self) -> list[dict]:
        """Monitors from compositor IPC / wlr-randr; [] when none answers (never takes a screenshot)."""
        mons: list[dict] = []
        probes = []
        if self.compositor == "hyprland":
            probes.append((("hyprctl", "monitors", "-j"), parse_hypr_monitors))
        if self.compositor == "sway":
            probes.append((("swaymsg", "-r", "-t", "get_outputs"), parse_sway_outputs))
        if self.compositor == "kde":
            probes.append((("kscreen-doctor", "-j"), parse_kscreen))
        probes.append((("wlr-randr", "--json"), parse_wlr_randr))
        for cmd, parser in probes:
            if not self._has(cmd[0]):
                continue
            try:
                mons = parser(self._json(*cmd))
            except (BackendError, KeyError, TypeError, ValueError):
                mons = []
            if mons:
                break
        return mons

    def _shot_methods(self) -> list[str]:
        order = []
        if self._has("grim") and self.compositor not in ("gnome", "kde"):
            order.append("grim")
        if self._has("spectacle") and self.compositor == "kde":
            order.append("spectacle")
        if self.compositor == "gnome" and self._has("gdbus"):
            order.append("gnome-shell")
        order.append("portal")
        if self._has("gnome-screenshot"):
            order.append("gnome-screenshot")
        if self._has("grim") and "grim" not in order:  # GNOME/KDE lack wlr-screencopy: grim is a long shot there
            order.append("grim")
        return order

    def _shot_once(self, method: str) -> Image.Image:
        if method == "grim":
            return Image.open(io.BytesIO(self._run("grim", "-t", "png", "-", timeout=10)))
        if method == "portal":
            r = self._syspy(PORTAL_SHOT, timeout=70)
            if r.get("code") != 0 or not r.get("uri"):
                raise BackendError("the screenshot portal refused (code %s): grant permission in the dialog" % r.get("code"))
            path = Path(unquote(urlparse(r["uri"]).path))
            try:
                img = Image.open(path)
                img.load()
                return img
            finally:
                path.unlink(missing_ok=True)
        fd, tmp = tempfile.mkstemp(suffix=".png", prefix="dc-shot-")
        os.close(fd)
        try:
            if method == "spectacle":
                self._run("spectacle", "-b", "-n", "-f", "-o", tmp, timeout=15)
            elif method == "gnome-shell":
                self._run("gdbus", "call", "--session", "--dest", "org.gnome.Shell.Screenshot", "--object-path",
                          "/org/gnome/Shell/Screenshot", "--method", "org.gnome.Shell.Screenshot.Screenshot",
                          "false", "false", tmp, timeout=10)
            else:
                self._run("gnome-screenshot", "-f", tmp, timeout=15)
            img = Image.open(tmp)
            img.load()
            if img.width <= 1:
                raise BackendError(f"{method}: empty screenshot")
            return img
        finally:
            Path(tmp).unlink(missing_ok=True)

    def _full_shot(self) -> Image.Image:
        methods = [self._shot_method] if self._shot_method else self._shot_methods()
        errors = []
        for m in methods:
            try:
                img = self._shot_once(m)
                self._shot_method = m
                return img.convert("RGB")
            except (BackendError, OSError) as e:
                errors.append(f"{m}: {e}")
        self._shot_method = None
        raise BackendError("screenshot failed: " + "; ".join(errors) + ". Run doctor")

    def grab(self, left: int, top: int, width: int, height: int) -> Image.Image:
        # grim captures just the requested region (`-g "x,y wxh"`): on 4K a small region is far
        # cheaper than a full shot plus crop. Tried first only where grim leads the method order
        # (wlroots); on GNOME/KDE it is a long shot, used once it has actually worked.
        if self._shot_method == "grim" or (self._shot_method is None and self._shot_methods()[:1] == ["grim"]):
            try:
                raw = self._run("grim", "-t", "png", "-g", f"{left},{top} {width}x{height}", "-", timeout=10)
                img = Image.open(io.BytesIO(raw)).convert("RGB")
                self._shot_method = "grim"
                return img if img.size == (width, height) else img.resize((width, height), Image.LANCZOS)
            except (BackendError, OSError):
                if self._shot_method == "grim":
                    raise
        full = self._full_shot()
        root = self.monitors()[0]
        if full.size != (root["width"], root["height"]):  # HiDPI: physical -> logical pixels
            full = full.resize((root["width"], root["height"]), Image.LANCZOS)
        x0, y0 = left - root["left"], top - root["top"]
        return full.crop((x0, y0, x0 + width, y0 + height))

    @property
    def cheap_frames(self) -> bool:
        """Is grabbing a frame fast and silent? Only grim (wlr-screencopy) is. The portal may show
        a permission dialog, and spectacle / gnome-shell / gnome-screenshot spawn a process and
        write a PNG file per frame, so the server skips settle polling (repeated grabs) and uses a
        short fixed sleep instead. Follows the method in use, or the one that would be tried first."""
        method = self._shot_method or (self._shot_methods()[:1] or [None])[0]
        return method == "grim"

    @property
    def cursor_is_real(self) -> bool:
        """Does cursor() read the real pointer? KDE: only if `kdotool getmouselocation` answers."""
        if self._cursor_real is None:
            self._cursor_real = False
            if self._has("kdotool"):
                try:
                    self._real_cursor()
                    self._cursor_real = True
                except (BackendError, ValueError):
                    pass
        return self._cursor_real

    @cursor_is_real.setter
    def cursor_is_real(self, value: bool) -> None:
        self._cursor_real = bool(value)

    def _real_cursor(self) -> tuple[int, int]:
        if self.compositor == "kde":
            return parse_kdotool_mouse(self._run("kdotool", "getmouselocation", "--shell", timeout=3).decode())
        x, y = self._run("hyprctl", "cursorpos", timeout=3).decode().split(",")
        return int(float(x)), int(float(y))

    def _verify_pointer(self, x: int, y: int) -> None:
        """Read the real pointer back after a move; raise (before any click) if it is not there."""
        deadline = time.monotonic() + POINTER_WAIT
        got, err = None, ""
        while True:
            try:
                got = self._real_cursor()
                if abs(got[0] - x) <= POINTER_TOLERANCE and abs(got[1] - y) <= POINTER_TOLERANCE:
                    return
            except (BackendError, ValueError) as e:
                got, err = None, str(e)
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        where = f"it is at ({got[0]}, {got[1]})" if got else f"position cannot be read ({err[:150]})"
        raise BackendError(f"the cursor did not reach ({x}, {y}): {where}; action cancelled, nothing was pressed. "
                           "Run doctor (DESKTOP_DOCTOR_PROBE=1 checks the mouse)")

    def cursor(self) -> tuple[int, int]:
        """Real pointer position on Hyprland/KDE+kdotool; elsewhere the last position we moved to."""
        if self.cursor_is_real:
            try:
                return self._real_cursor()
            except (BackendError, ValueError):
                pass
        if not self._moved:  # nothing known yet: report the centre of the first monitor
            mons = self.monitors()
            m = mons[1] if len(mons) > 1 else mons[0]
            return m["left"] + m["width"] // 2, m["top"] + m["height"] // 2
        return self._last

    # ---------------- ydotool ----------------
    def _ydo_is_legacy(self) -> bool:
        """ydotool 0.1.x (Debian/Ubuntu) has key NAMES, `click 1` and no ydotoold; 1.x uses codes."""
        if self._ydo_legacy is None:
            try:
                out = subprocess.run(["ydotool", "help"], capture_output=True, timeout=5)
                text = (out.stdout + out.stderr).decode(errors="replace")
                self._ydo_legacy = "recorder" in text
            except (OSError, subprocess.TimeoutExpired):
                self._ydo_legacy = False
        return self._ydo_legacy

    def _ydo_checked(self, *args: str) -> None:
        if not self._has("ydotool"):
            raise BackendError(f"ydotool is needed for input ({INSTALL['ydotool']}); it needs a running ydotoold and access to /dev/uinput")
        try:
            p = subprocess.run(["ydotool", *args], capture_output=True, timeout=10)
        except subprocess.TimeoutExpired:
            raise BackendError("ydotool did not respond (is ydotoold running?)")
        err = p.stderr.decode(errors="replace")
        if p.returncode != 0 or "failed to" in err.lower() or "terminate called" in err:
            raise BackendError(f"ydotool: {err.strip()[-300:] or 'error'} (needs ydotoold and access to /dev/uinput)")

    # ---------------- dotool ----------------
    def _dotoold_pipe(self) -> str | None:
        """dotoold's FIFO when it exists and we may write it (dotoolc itself checks for a reader)."""
        p = dotool_pipe()
        try:
            st = os.stat(p)
        except OSError:
            return None
        return p if stat.S_ISFIFO(st.st_mode) and os.access(p, os.W_OK) and self._has("dotoolc") else None

    def _no_dotool(self) -> BackendError:
        return BackendError(f"the mouse on {self.compositor} works only through dotool, which is not installed "
                            f"(ydotool --absolute sends the cursor to 0,0 there). Install: {INSTALL['dotool']}")

    def _dotool(self, *lines: str) -> None:
        """Send dotool actions (one per line, via stdin, no shell): dotoold if it runs, else our own
        long-lived dotool. dotool exits 0 even on bad input, so callers validate names first."""
        if not self._has("dotool"):
            raise self._no_dotool()
        if any("\n" in ln or "\r" in ln for ln in lines):
            raise BackendError("dotool: newline inside a command")
        data = ("\n".join(lines) + "\n").encode()
        if self._dotoold_pipe():
            try:
                self._run("dotoolc", stdin=data, timeout=5)
                return
            except BackendError:
                pass  # the FIFO is left over but nobody reads it: use our own dotool
        self._dotool_child(data)

    @staticmethod
    def _drain(stream, sink: list[str]) -> None:
        try:
            for raw in iter(stream.readline, b""):
                sink.append(raw.decode(errors="replace").strip())
        except (OSError, ValueError):
            pass

    def _dotool_child(self, data: bytes) -> None:
        p = self._dotool_proc
        if p is None or p.poll() is not None:
            try:
                p = subprocess.Popen(["dotool"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE)
            except OSError as e:
                raise BackendError(f"dotool failed to start: {e}")
            self._dotool_proc, self._dotool_err = p, []
            threading.Thread(target=self._drain, args=(p.stderr, self._dotool_err), daemon=True).start()
            time.sleep(DOTOOL_INIT_DELAY)  # let the compositor register the new virtual devices
            if p.poll() is not None:
                self._dotool_proc = None
                time.sleep(0.05)  # let the drain thread catch the last words
                err = "; ".join(e for e in self._dotool_err if e) or f"code {p.poll()}"
                raise BackendError(f"dotool exited: {err[-300:]}. It needs access to /dev/uinput: {INSTALL['dotool']}")
        try:
            p.stdin.write(data)
            p.stdin.flush()
        except (OSError, ValueError) as e:
            self._dotool_proc = None
            raise BackendError(f"dotool did not accept the command ({e}): retry, the process will be restarted")
        bad = [e for e in self._dotool_err if "WARNING" in e]
        if bad:
            del self._dotool_err[:]
            raise BackendError("dotool: " + "; ".join(bad)[-300:])

    def _mouse_via_dotool(self) -> bool:
        """dotool moves the pointer everywhere except where the compositor has an exact native
        command (Hyprland movecursor, sway seat cursor)."""
        return self.compositor not in ("hyprland", "sway") and self._has("dotool")

    # ---------------- virtual pointer (wlroots) ----------------
    def _vptr(self) -> VirtualPointer | None:
        """The virtual mouse if the compositor lists the protocol (its registry decides), else None and
        the reason in _pointer_why. Hyprland, KDE and GNOME have their own ways and are not asked."""
        if self.compositor in ("hyprland", "kde", "gnome") or self._pointer_why == MANAGER:
            return None
        if self._pointer is None or self._pointer.closed:
            self._pointer = None
            try:
                self._pointer, self._pointer_why = VirtualPointer(), ""
            except Unsupported:
                self._pointer_why = MANAGER  # it will not appear later: do not ask again
            except PointerError as e:
                self._pointer_why = str(e)
        return self._pointer

    def _via_pointer(self, action, *args) -> None:
        try:
            action(*args)
        except PointerError as e:
            raise BackendError(str(e))

    def _no_pointer(self, what: str) -> BackendError:
        why = f"the compositor has no {MANAGER}" if self._pointer_why == MANAGER else self._pointer_why
        return BackendError(f"{what} is not possible here: {why}; nothing was pressed")

    # ---------------- input ----------------
    def move(self, x: int, y: int) -> None:
        if self.compositor == "hyprland":
            out = self._run("hyprctl", "dispatch", "movecursor", str(x), str(y), timeout=5).decode().strip()
            if out and out != "ok":
                raise BackendError(f"hyprctl movecursor: {out[:200]}")
        elif (ptr := self._vptr()) is not None:
            root = self.monitors()[0]
            self._via_pointer(ptr.move, x - root["left"], y - root["top"], root["width"], root["height"])
        elif self.compositor == "sway":
            # `seat cursor set` counts from the layout's top-left corner (verified on sway 1.9), and a
            # negative number would be read as an option anyway: send positions relative to it.
            root = self.monitors()[0]
            self._run("swaymsg", "seat", "-", "cursor", "set", str(max(0, x - root["left"])),
                      str(max(0, y - root["top"])), timeout=5)
        elif self._mouse_via_dotool():
            self._dotool(dotool_mouseto(x, y, self.monitors()[0]))
        elif self.compositor == "kde":
            raise self._no_dotool()
        elif self._ydo_is_legacy():
            self._ydo_checked("mousemove", str(x), str(y))  # 0.1.x mousemove is absolute (reset + relative)
        else:
            try:
                self._ydo_checked("mousemove", "--absolute", "-x", str(x), "-y", str(y))
            except BackendError:  # older 1.0 builds: slam into the top-left corner, then move relative
                self._ydo_checked("mousemove", "-x", "-10000", "-y", "-10000")
                self._ydo_checked("mousemove", "-x", str(x), "-y", str(y))
        self._last = (x, y)
        self._moved = True
        if self.cursor_is_real:
            self._verify_pointer(x, y)

    def _hold(self, mods: list[str], down: bool) -> None:
        codes = [EVDEV[m] for m in mods if m in EVDEV]
        if not codes:
            return
        if self._has("dotool"):  # k:CODE is unambiguous on any layout; press in order, release reversed
            order = codes if down else list(reversed(codes))
            self._dotool(("keydown " if down else "keyup ") + " ".join(f"k:{c}" for c in order))
            return
        if self._ydo_is_legacy():
            raise BackendError("ydotool 0.1.x cannot hold modifiers: install ydotool >= 1.0")
        self._ydo_checked("key", *[f"{c}:{1 if down else 0}" for c in (codes if down else reversed(codes))])

    def button(self, button: str, down: bool) -> None:
        idx = {"left": 0, "right": 1, "middle": 2}.get(button)
        if idx is None:
            raise BackendError("button: left, right or middle")
        if (ptr := self._vptr()) is not None:
            self._via_pointer(ptr.button, button, down)
        elif self.compositor == "sway":  # a held button is for a drag, and windows would see no motion
            raise self._no_pointer("holding a mouse button (drag)")
        elif self._has("dotool"):
            self._dotool(f"button{'down' if down else 'up'} {button}")
        elif self.compositor == "kde":
            raise self._no_dotool()
        elif self._ydo_is_legacy():
            raise BackendError("ydotool 0.1.x cannot hold a mouse button (drag): install ydotool >= 1.0")
        else:
            self._ydo_checked("click", hex(idx | (0x40 if down else 0x80)))

    def click(self, x: int, y: int, button: str = "left", clicks: int = 1, modifiers: list[str] | None = None) -> None:
        if button not in ("left", "right", "middle"):
            raise BackendError("button: left, right or middle")
        mods = list(modifiers or [])
        bad = [m for m in mods if m not in MODIFIERS]
        if bad:
            raise BackendError(f"unknown modifiers: {bad}")
        self.move(x, y)
        if not self.cursor_is_real:  # a verified move already saw the pointer arrive: no blind wait
            time.sleep(0.03)
        held = holder = None
        try:
            if mods and self._use_wtype_holder():
                holder = self._wtype_hold(mods)
            elif mods:
                held = True  # before pressing: a half-done press is released too
                self._hold(mods, True)
            n = max(1, min(clicks, 3))
            if self._vptr() is None and self._has("dotool"):  # one write: dotool spaces clicks by 30 ms, a sure double click
                self._dotool(*[f"click {button}"] * n)
                n = 0
            for i in range(n):
                if i:
                    time.sleep(0.08)
                if self._vptr() is not None:
                    try:
                        self.button(button, True)
                    finally:
                        self.button(button, False)
                elif self.compositor == "sway":
                    b = {"left": "button1", "right": "button3", "middle": "button2"}[button]
                    self._run("swaymsg", "seat", "-", "cursor", "press", b)
                    self._run("swaymsg", "seat", "-", "cursor", "release", b)
                elif self._ydo_is_legacy():
                    self._ydo_checked("click", str({"left": 1, "right": 2, "middle": 3}[button]))
                else:
                    idx = {"left": 0, "right": 1, "middle": 2}[button]
                    self._ydo_checked("click", hex(idx | 0xC0))
        finally:
            if holder is not None:
                self._wtype_release(holder)
            if held:
                try:
                    self._hold(mods, False)
                except BackendError:
                    pass

    def _use_wtype_holder(self) -> bool:
        """wlroots without dotool/ydotool: modifiers for a click come from a background wtype."""
        return self._use_wtype() and not self._has("dotool") and not self._has("ydotool")

    def _wtype_hold(self, mods: list[str]) -> subprocess.Popen:
        """Hold modifiers with a background `wtype -M ... -s N -m ...` (verified on sway 1.9). Its
        virtual keyboard keeps them down until we stop it; the trailing -m releases them anyway
        if we never get to (the sleep is the upper bound)."""
        names = [WTYPE_MODS[m] for m in mods]
        cmd = ["wtype"] + [a for n in names for a in ("-M", n)] + ["-s", "20000"] + \
              [a for n in reversed(names) for a in ("-m", n)]
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            raise BackendError(f"wtype failed to start: {e}")
        time.sleep(0.15)  # let it press
        if p.poll() is not None:
            raise BackendError(f"wtype did not hold the modifiers (code {p.poll()}); nothing was pressed")
        self._wtype_holder = p
        return p

    def _wtype_release(self, p) -> None:
        try:
            p.terminate()
            p.wait(timeout=2)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        self._wtype_holder = None

    def scroll(self, x: int, y: int, direction: str, amount: int) -> None:
        if direction not in ("up", "down", "left", "right"):
            raise BackendError("direction: up, down, left or right")
        ptr = self._vptr()
        if ptr is None and self.compositor == "sway" and not self._has("dotool"):
            raise self._no_pointer("scroll (without dotool)")
        self.move(x, y)
        n = max(1, min(amount, 30))
        if ptr is not None:
            self._via_pointer(ptr.scroll, direction, n)
            return
        if self._has("dotool"):
            # dotool 1.6 writes `wheel N` as REL_WHEEL = N and `hwheel N` as REL_HWHEEL = N: by the
            # evdev convention positive is up / right. (Read from dotool's source, not yet seen live.)
            line = {"up": "wheel 1", "down": "wheel -1", "left": "hwheel -1", "right": "hwheel 1"}[direction]
            self._dotool(*[line] * n)
            return
        if self._ydo_is_legacy():
            raise BackendError("ydotool 0.1.x cannot scroll: install ydotool >= 1.0 or use the Page_Down key")
        # REL_WHEEL > 0 is up, REL_HWHEEL > 0 is right
        dx, dy = {"up": (0, 1), "down": (0, -1), "left": (-1, 0), "right": (1, 0)}[direction]
        for _ in range(n):
            self._ydo_checked("mousemove", "--wheel", "-x", str(dx), "-y", str(dy))
            time.sleep(0.02)

    def _use_wtype(self) -> bool:
        return self.wlroots and self._has("wtype")

    def keys(self, combos: list[str]) -> None:
        wtype = self._use_wtype()
        for i, combo in enumerate(combos):
            if i:
                time.sleep(0.06)
            if wtype:
                self._run("wtype", *wtype_args(combo), *WTYPE_FLUSH, timeout=10)
            elif self._ydo_is_legacy():
                raise BackendError("ydotool 0.1.x does not accept key codes: install ydotool >= 1.0 or wtype")
            else:
                self._ydo_checked("key", *ydotool_key_args(combo))

    def type_text(self, text: str) -> None:
        """Newline contract (as on Windows/macOS): "\n" is Shift+Enter, "\t" is Tab, "\r\n"/"\r" are
        one "\n". In a terminal (wtype and paste paths alike) only one trailing "\n" is allowed and
        it is sent as Return: Shift+Enter prints garbage in foot, and a pasted newline runs the line."""
        if not text:
            return
        wtype = self._use_wtype()
        if not wtype and not (self._has("wl-copy") and self._has("wl-paste")):
            raise BackendError(f"typing text needs wl-clipboard ({INSTALL['wl-clipboard']}) or wtype")
        terminal = self.terminal_paste_combo()
        combo = terminal or "ctrl+v"
        if terminal:
            line, enter = terminal_line(text)
            plan = ([("text", line)] if line else []) + ([("return", "")] if enter else [])
        else:
            plan = text_plan(text)
        clip = self._has("wl-copy") and self._has("wl-paste")
        if wtype and clip and any(k == "text" and not c.isascii() for k, c in plan):
            wtype = False  # wtype 0.4 mangles non-ASCII in Chromium ("Привет" -> "ривет"): paste instead
        if wtype:
            calls = wtype_text_calls(text) if not terminal else (
                ([["--", plan[0][1]]] if plan[0][0] == "text" else []) + ([["-k", "Return"]] if enter else []))
            for args in calls:
                tail = [] if "--" in args else WTYPE_FLUSH  # a call that ends with a key press
                self._run("wtype", *args, *tail, timeout=max(10, len(text) / 20))
            return
        self._paste_plan(plan, combo)

    def _paste_plan(self, plan: list[tuple[str, str]], combo: str) -> None:
        """Run a text_plan through the clipboard: each text chunk is copied and pasted with combo,
        the other steps are keys. The previous clipboard comes back in `finally`, so the agent's
        text never stays there, even when a paste or key press fails halfway."""
        sel = ["--primary"] if combo == "shift+Insert" else []
        saved = self._clip_get(sel) if any(k == "text" for k, _ in plan) else None
        data = None
        try:
            for kind, chunk in plan:
                if kind == "text":
                    data = chunk.encode()
                    self._clip_set(data, sel + self._sensitive())
                    time.sleep(0.05)
                    self.keys([combo])
                    # Electron/Chromium read the clipboard asynchronously: wait until the screen
                    # reacted (server hook) or 0.6 s passed, before the clipboard changes again
                    self.wait_after_paste(0.6)
                else:
                    self.keys([{"newline": "shift+Return", "tab": "Tab", "return": "Return"}[kind]])
        finally:
            if data is not None:
                self._clip_restore(data, saved, sel)

    def paste_html(self, html: str, text: str, confirm=None) -> str:
        """Through the data-control helper the clipboard offers HTML and plain text at once. Without it
        wl-copy offers the HTML only, and the returned note warns about that."""
        if not (self._has("wl-copy") and self._has("wl-paste")):
            raise BackendError(f"nothing pasted: HTML needs wl-clipboard ({INSTALL['wl-clipboard']})")
        app = self._active_app()
        if not app:
            raise BackendError("could not tell which window is active: nothing pasted")
        if self._paste_combo_for(app):
            raise BackendError("a terminal does not take HTML: nothing pasted, use type_text without html")
        saved = self._clip_get([])
        try:
            owner = WlClipOwner({"text/html": html, "text/plain;charset=utf-8": text, "UTF8_STRING": text,
                                 SECRET_HINT: "secret"})
        except ClipOwnerError as e:
            return self._paste_html_wl_copy(html.encode(), saved, "" if str(e) == UNSUPPORTED else f" ({e})", confirm)
        try:
            if confirm:
                confirm()
            if not owner.owns():
                raise BackendError("something else took the clipboard over: nothing pasted")
            self.keys(["ctrl+v"])
            self.wait_after_paste(0.6)
        finally:
            self._clip_restore(b"", saved, [], ours=owner.owns)
            owner.release()
        return ""

    def _paste_html_wl_copy(self, data: bytes, saved: tuple[str, bytes] | None, why: str, confirm) -> str:
        try:
            self._clip_set(data, self._sensitive(), "text/html")
            time.sleep(0.05)
            if confirm:
                confirm()
            self.keys(["ctrl+v"])
            self.wait_after_paste(0.6)
        finally:
            self._clip_restore(data, saved, [], "text/html")
        return ("Wayland: the clipboard offered the HTML without a plain-text form, a plain-text field may get "
                "nothing or the markup" + why)

    def is_terminal(self, window: dict) -> bool:
        return self._paste_combo_for(str(window.get("app", "")).casefold()) is not None

    def _clip_restore(self, data: bytes, saved: tuple[str, bytes] | None, sel: list[str], mime: str = "", ours=None) -> None:
        """Put the saved clipboard back if it still holds our text (else someone copied since): ours()
        says so, or without it the content is compared with data. A
        secret was never read: the clipboard is cleared instead and clip_note says so. Never raises."""
        secret = saved is not None and saved[0] == SECRET_HINT
        if secret:
            saved, self.clip_note = None, SECRET_GONE
        try:
            kind = ["--type", mime] if mime else []
            if ours() if ours else self._run("wl-paste", "--no-newline", *kind, *sel, timeout=2, check=False) == data:
                if saved:
                    self._clip_set(saved[1], sel, saved[0])
                else:
                    self._run("wl-copy", "--clear", *sel, timeout=3)
                    if secret:
                        self.clip_note = SECRET_CLEARED
        except BackendError:
            pass

    def _sensitive(self) -> list[str]:
        """["--sensitive"] when wl-copy has it (wl-clipboard >= 2.3.0): it adds the password-manager
        mark, so clipboard histories do not keep the agent's temporary text."""
        if self._wl_sensitive is None:
            try:
                self._wl_sensitive = b"--sensitive" in self._run("wl-copy", "--help", timeout=3, check=False)
            except BackendError:
                self._wl_sensitive = False
        return ["--sensitive"] if self._wl_sensitive else []

    _wl_sensitive: bool | None = None  # does wl-copy know --sensitive (asked once)

    def _clip_get(self, sel: list[str]) -> tuple[str, bytes] | None:
        """(type, data) to restore later, (SECRET_HINT, b"") without reading anything when a
        password manager marked the content as secret, None when there is nothing to restore."""
        try:
            types = self._run("wl-paste", "--list-types", *sel, timeout=2, check=False).decode().split()
        except BackendError:
            return None
        if SECRET_HINT in types:
            return SECRET_HINT, b""
        # text before text/html: restoring HTML alone loses the plain text many apps paste
        for t in ("image/png", "text/plain;charset=utf-8", "text/plain", "UTF8_STRING", "text/html"):
            if t in types:
                try:
                    return t, self._run("wl-paste", "--no-newline", "--type", t, *sel, timeout=3)
                except BackendError:
                    return None
        return None

    @staticmethod
    def _clip_set(data: bytes, sel: list[str], mime: str = "text/plain;charset=utf-8") -> None:
        # wl-copy forks a daemon that serves the selection: it must not hold our pipes.
        try:
            subprocess.run(["wl-copy", "--type", mime, *sel], input=data, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5, check=True)
        except (subprocess.SubprocessError, OSError) as e:
            raise BackendError(f"wl-copy: {e}")

    # ---------------- windows ----------------
    def windows(self) -> list[dict]:
        """Open windows. Titles and app names are free text from other programs: sanitized."""
        return [{**w, "title": sanitize(w["title"]), "app": sanitize(w["app"])} for w in self._windows()]

    def _windows(self) -> list[dict]:
        if self.compositor == "sway":
            return parse_sway_tree(self._json("swaymsg", "-r", "-t", "get_tree"))
        if self.compositor == "hyprland":
            try:
                active = (self._json("hyprctl", "activewindow", "-j") or {}).get("address", "")
            except BackendError:
                active = ""
            return parse_hypr_clients(self._json("hyprctl", "clients", "-j"), active)
        if self.compositor == "kde" and self._has("kdotool"):
            return self._kde_windows()
        if self.compositor == "gnome":
            ws = self._gnome_ext_windows()
            if ws is not None:
                return ws
        return self._atspi_windows()

    def window_ids(self, active_only: bool = False) -> dict | None:
        """KDE: two kdotool calls (one for the active window alone) instead of several per window.
        GNOME: one call to the extension; the AT-SPI list is too slow to read around every action."""
        if self.compositor in ("sway", "hyprland"):
            return super().window_ids(active_only)
        if self.compositor == "kde" and self._has("kdotool"):
            active = self._run("kdotool", "getactivewindow", timeout=5, check=False).decode().strip()
            if active_only:
                return {"active": active, "ids": None}
            ids = self._run("kdotool", "search", "--limit", "200", ".*", timeout=5).decode().split()
            return {"active": active, "ids": dict.fromkeys(ids)} if ids else None
        raw = self._gnome_ext("List") if self.compositor == "gnome" and not active_only else None
        rows = [w for w in json.loads(raw or "[]") if w.get("window_type", 0) in (0, "0", "NORMAL", None)]
        return {"active": next((str(w["id"]) for w in rows if w.get("focus")), ""),
                "ids": {str(w["id"]): w.get("title") for w in rows}} if rows else None

    def window_title(self, wid: str) -> str | None:
        if self.compositor != "kde":
            return super().window_title(wid)
        title = self._run("kdotool", "getwindowname", wid, timeout=5).decode().strip()
        if not title and "plasmashell" in self._run("kdotool", "getwindowclassname", wid, timeout=5).decode().lower():
            return None  # panels, desktop, OSDs
        return title

    @property
    def active_is_known(self) -> bool:
        """Does windows() mark the active window reliably? sway/Hyprland IPC and kdotool
        getactivewindow do; the GNOME Window Calls extension does; AT-SPI STATE_ACTIVE does not."""
        if self.compositor in ("sway", "hyprland"):
            return True
        if self.compositor == "kde":
            return self._has("kdotool")
        if self.compositor == "gnome":
            if self._gnome_ext_ok is None:
                self._gnome_ext_ok = self._gnome_ext("List") is not None
            return self._gnome_ext_ok
        return False

    def _kwin_info(self, wid: str) -> dict | None:
        """KWin's own window info (has "minimized"), or None when no D-Bus tool answers."""
        if self._kwin_dbus is False:
            return None
        cmds = []
        if self._has("gdbus"):
            cmds.append(("gdbus", "call", "--session", "--dest", "org.kde.KWin", "--object-path", "/KWin",
                         "--method", "org.kde.KWin.getWindowInfo", wid))
        cmds += [(q, "org.kde.KWin", "/KWin", "org.kde.KWin.getWindowInfo", wid)
                 for q in ("qdbus6", "qdbus") if self._has(q)]
        for cmd in cmds:
            try:
                info = parse_kwin_info(self._run(*cmd, timeout=3).decode(errors="replace"))
            except BackendError:
                continue
            if "minimized" in info:
                self._kwin_dbus = True
                return info
        if self._kwin_dbus is None:
            self._kwin_dbus = False  # don't pay for failing calls on every window
        return None

    def _kde_windows(self) -> list[dict]:
        """kdotool has no minimized flag and KWin keeps a minimized window's geometry, so
        "hidden" comes from org.kde.KWin.getWindowInfo; without it hidden is None (unknown)."""
        k = lambda *a: self._run("kdotool", *a, timeout=5, check=False).decode().strip()  # noqa: E731
        active = k("getactivewindow")
        res = []
        for wid in k("search", "--limit", "200", ".*").split():
            title, app = k("getwindowname", wid), k("getwindowclassname", wid)
            if not title and "plasmashell" in app.lower():
                continue  # panels, desktop, OSDs
            geo = {}
            for line in k("getwindowgeometry", wid).splitlines():
                key, _, val = line.strip().partition(":")
                geo[key.strip().lower()] = val.strip()
            try:
                x, y = (int(float(v)) for v in geo.get("position", "0,0").split(","))
                w, h = (int(float(v)) for v in geo.get("geometry", "0x0").split("x"))
            except ValueError:
                x = y = w = h = 0
            pid = k("getwindowpid", wid)
            info = self._kwin_info(wid)
            res.append({"id": wid, "title": title, "app": app,
                        "pid": int(pid) if pid.isdigit() else 0, "x": x, "y": y, "w": w, "h": h,
                        "active": wid == active, "hidden": info["minimized"] if info else None, "desk": 0})
        return res

    def _gnome_ext(self, method: str, *args: str) -> str | None:
        """Call the 'Window Calls' GNOME Shell extension; None when it is not installed."""
        if not self._has("gdbus"):
            return None
        try:
            out = self._run("gdbus", "call", "--session", "--dest", "org.gnome.Shell", "--object-path",
                            "/org/gnome/Shell/Extensions/Windows", "--method",
                            f"org.gnome.Shell.Extensions.Windows.{method}", *args, timeout=5).decode().strip()
        except BackendError:
            return None
        try:
            val = ast.literal_eval(out)
            return val[0] if isinstance(val, tuple) and val else ""
        except (ValueError, SyntaxError):
            return None

    def _gnome_ext_windows(self) -> list[dict] | None:
        raw = self._gnome_ext("List")
        if raw is None:
            return None
        try:
            items = json.loads(raw)
        except json.JSONDecodeError:
            return None
        res = []
        for it in items:
            if it.get("window_type", 0) not in (0, "0", "NORMAL", None):
                continue
            wid = str(it.get("id"))
            if "x" not in it:
                try:
                    it.update(json.loads(self._gnome_ext("Details", wid) or "{}"))
                except json.JSONDecodeError:
                    pass
            res.append({"id": wid, "title": it.get("title", ""), "app": it.get("wm_class") or "",
                        "pid": int(it.get("pid") or 0), "x": int(it.get("x", 0)), "y": int(it.get("y", 0)),
                        "w": int(it.get("width", 0)), "h": int(it.get("height", 0)), "active": bool(it.get("focus")),
                        "hidden": bool(it.get("minimized")) or it.get("in_current_workspace") is False, "desk": 0})
        return res

    def _atspi_windows(self) -> list[dict]:
        return [{"id": f"atspi:{f['pid']}:{f['idx']}", "title": f["title"], "app": f["app"], "pid": f["pid"],
                 "x": f["x"], "y": f["y"], "w": f["w"], "h": f["h"], "active": f["active"], "hidden": f["hidden"],
                 "desk": 0} for f in self._syspy(ATSPI_FRAMES, timeout=20)]

    def focus(self, window: dict) -> None:
        wid = str(window["id"])
        if wid.startswith("atspi:"):
            _, pid, idx = wid.split(":")
            r = self._syspy(ATSPI_FOCUS, pid, idx, timeout=15)
            if not r.get("ok"):
                raise BackendError(f"could not activate the window through AT-SPI ({r.get('error', 'grabFocus refused')}); "
                                   "on GNOME install the Window Calls extension or switch with alt+Tab")
        elif self.compositor == "sway":
            self._run("swaymsg", f"[con_id={int(wid)}] focus", timeout=5)
        elif self.compositor == "hyprland":
            self._run("hyprctl", "dispatch", "focuswindow", f"address:{wid}", timeout=5)
        elif self.compositor == "kde":
            self._run("kdotool", "windowactivate", wid, timeout=5)
        elif self.compositor == "gnome":
            if self._gnome_ext("Activate", wid) is None:
                raise BackendError("the Window Calls extension did not answer Activate")
        else:
            raise BackendError(f"window activation is not supported on {self.compositor}")

    # ---------------- launch ----------------
    def launch(self, app: str, accessibility: bool = True) -> str:
        """accessibility=True also sets ACCESSIBILITY_ENABLED=1 and GNOME_ACCESSIBILITY=1 for the new
        process (Firefox/Zen, GTK and Qt read them to expose AT-SPI), through gtk-launch and Exec alike.
        An app that is ALREADY running (e.g. the browser) keeps its old environment: gtk-launch only
        signals the existing instance, so it must be closed and started again. D-Bus-activated apps
        are started by the session bus and do not get the variables either."""
        env = dict(os.environ, ACCESSIBILITY_ENABLED="1", GNOME_ACCESSIBILITY="1") if accessibility else None
        restart = (" (if it was already running, close and restart it: otherwise accessibility will not turn on)"
                   if accessibility else "")
        if "://" in app or app.startswith(("/", "~")):
            self._spawn("xdg-open", os.path.expanduser(app), env=env)
            return f"opened {app}"
        ids = desktop_entry.find_ids(app)
        a = app.lower()
        exact = [i for i in ids if i.lower() == a or i.lower().endswith("." + a)]
        target = ids[0] if ids else None
        if target is not None:
            more = f" (other matches: {', '.join(ids[1:4])})" if len(ids) > 1 and not exact else ""
            argv = desktop_entry.exec_for(target)
            # classify by the real program (past env/flatpak run/sh -c) and the id, never the raw line
            if accessibility and argv and (is_chromium_like(target)
                                           or is_chromium_like(desktop_entry.desktop_program(argv))):
                self._spawn(*argv, "--force-renderer-accessibility", env=env)
                return f"launched {target}.desktop with --force-renderer-accessibility{more}{restart}"
            if self._has("gtk-launch"):
                self._spawn("gtk-launch", target, env=env)
            elif argv:
                self._spawn(*argv, env=env)
            else:
                raise BackendError(f"{target}.desktop has no Exec line, and gtk-launch is not installed")
            return f"launched {target}.desktop{more}{restart}"
        if shutil.which(app):
            extra = ["--force-renderer-accessibility"] if accessibility and is_chromium_like(app) else []
            self._spawn(app, *extra, env=env)
            return f"launched program {app}{restart}"
        raise BackendError(f'app "{app}" not found among .desktop files or in PATH')

    # ---------------- accessibility ----------------
    def _atspi(self, w: dict, *args: str, stdin: dict | None = None) -> dict:
        """Run the helper. stdin is always given (the helper may read a JSON request from it and
        must never touch the MCP stream); secrets such as the text for `set` travel only there."""
        script = _atspi_path()
        if not script.exists():
            raise BackendError("atspi.py not found")
        env = {"ATSPI_GEOM": f'{w["x"]},{w["y"]},{w["w"]},{w["h"]}'}
        if self.compositor == "sway" and "cx" in w:
            # Ask for WINDOW_COORDS: we know exactly where the client surface sits (sway window_rect).
            # A helper that honours it answers with "coords": "window"; an older one ignores it.
            env["ATSPI_COORDS"] = "window"
        # One long-lived helper process (JSON lines) instead of a fresh python per call; it falls
        # back to a one-shot run on timeout. Secrets (the set text) travel in the stdin field.
        return atspi_call([args[0], str(w.get("pid", 0)), w.get("title", ""), *args[1:]], stdin or {}, env, 30)

    def a11y_tree(self, window: dict, query: str = "", role: str = "") -> dict:
        r = self._atspi(window, "tree", query, role)
        if r.get("error"):
            raise BackendError(r["error"] + " (the app has no AT-SPI: work from screenshots)")
        return {"window": r.get("window", ""), "items": _fix_items(r.get("items", []), window, r.get("coords", "")),
                "total": r.get("total", 0)}

    def a11y_act(self, window: dict, item: dict) -> dict:
        if item.get("role") == "password text":
            return {"error": "password"}
        r = self._atspi(window, "act", item["path"], item["role"], item["name"], item.get("ref", ""))
        if not r.get("ok") and "x" in r:
            r = _fix_items([r], window, r.pop("coords", ""))[0]
            r.setdefault("x", 0)
            r.setdefault("y", 0)
            r.setdefault("w", 0)
            r.setdefault("h", 0)
        return r

    def a11y_set_text(self, window: dict, item: dict, text: str) -> dict:
        if item.get("role") == "password text":
            return {"error": "password"}
        return self._atspi(window, "set", item["path"], item["role"], item["name"], item.get("ref", ""),
                           stdin={"text": text})

    def a11y_focus(self, window: dict, item: dict) -> dict:
        """Focus the element through the helper's "focus" mode (it compares path, role, name and
        ref, grabs focus and reads STATE_FOCUSED back): {"ok": True} only when confirmed."""
        if item.get("role") == "password text":
            return {"error": "password"}
        r = self._atspi(window, "focus", item["path"], item["role"], item["name"], item.get("ref", ""))
        if r.get("error"):
            return r
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error") or "the element did not confirm focus"}
        return {"ok": True}

    def a11y_field(self, window: dict, item: dict | None = None) -> dict:
        args = (item["path"], item["role"], item["name"], item.get("ref", "")) if item else ()
        return self._atspi(window, "field", *args)

    def a11y_text(self, window: dict) -> str:
        r = self._atspi(window, "text")
        if r.get("error"):
            raise BackendError(r["error"])
        return r.get("text", "")

    # ---------------- misc ----------------
    def release_all(self) -> None:
        """Release every button and modifier we may hold (shutdown, SIGTERM mid-drag). Never raises.
        Only through tools that could have pressed something: no dotool is started just for this."""
        mods = [EVDEV[m] for m in ("super", "alt", "shift", "ctrl")]
        steps = []
        if self._pointer is not None:
            steps.append(self._pointer.release)
        if self._wtype_holder is not None:
            steps.append(lambda: self._wtype_release(self._wtype_holder))
        try:
            p = self._dotool_proc
            if self._has("dotool") and ((p is not None and p.poll() is None) or self._dotoold_pipe()):
                steps.append(lambda: self._dotool("buttonup left", "buttonup right", "buttonup middle",
                                                  "keyup " + " ".join(f"k:{c}" for c in mods)))
            if self.compositor == "sway":
                steps += [lambda n=n: self._run("swaymsg", "seat", "-", "cursor", "release", f"button{n}",
                                                timeout=3, check=False) for n in (1, 2, 3)]
            if self._has("ydotool") and not self._ydo_is_legacy():
                steps += [lambda c=c: self._ydo_checked("click", c) for c in ("0x80", "0x81", "0x82")]
                steps.append(lambda: self._ydo_checked("key", *[f"{c}:0" for c in mods]))
        except Exception:
            pass
        for step in steps:
            try:
                step()
            except Exception:
                pass

    def idle_ms(self) -> int | None:
        return None

    def terminal_paste_combo(self) -> str | None:
        return self._paste_combo_for(self._active_app())

    def _active_app(self) -> str:
        """App name of the active window, casefolded; "" when unknown."""
        try:
            if self.compositor == "kde" and self._has("kdotool"):  # two calls, not the whole list
                k = lambda *a: self._run("kdotool", *a, timeout=5, check=False).decode().strip()  # noqa: E731
                wid = k("getactivewindow")
                return k("getwindowclassname", wid).casefold() if wid else ""
            return next((w["app"] for w in self.windows() if w["active"]), "").casefold()
        except BackendError:
            return ""

    @staticmethod
    def _paste_combo_for(app: str) -> str | None:
        if any(t in app for t in LEGACY_TERMINALS):
            return "shift+Insert"
        if any(t in app for t in TERMINALS) or app.endswith(("ptyxis", "console")):
            return "ctrl+shift+v"
        return None

    def _doctor_shot(self, mons: list[dict] | None = None) -> tuple[bool, str]:
        """Which screenshot method grab() would use, testing only cheap paths. Never calls the portal:
        on GNOME it can open a permission dialog and block an unattended install for a minute.
        grim grabs 1x1 at the first monitor's origin (0,0 may lie outside every output)."""
        mons = self._probe_monitors() if mons is None else mons
        ox, oy = (mons[0]["left"], mons[0]["top"]) if mons else (0, 0)
        methods = self._shot_methods()
        failed: list[str] = []
        for i, m in enumerate(methods):
            rest = f" (fallbacks: {', '.join(methods[i + 1:])})" if methods[i + 1:] else ""
            rest += "; " + "; ".join(failed) if failed else ""
            if m == "grim":
                try:
                    Image.open(io.BytesIO(self._run("grim", "-t", "png", "-g", f"{ox},{oy} 1x1", "-",
                                                         timeout=5))).load()
                    return True, f"grim, test capture 1x1{rest}"
                except (BackendError, OSError) as e:
                    failed.append(f"grim failed: {e}")
            elif m == "gnome-shell":
                try:
                    self._run("gdbus", "introspect", "--session", "--dest", "org.gnome.Shell.Screenshot",
                              "--object-path", "/org/gnome/Shell/Screenshot", timeout=5)
                    return True, ("org.gnome.Shell.Screenshot is on the bus (not tested with a capture; GNOME 41+ may "
                                  f"refuse third-party programs, then the next method is used){rest}")
                except BackendError as e:
                    failed.append(f"org.gnome.Shell.Screenshot unavailable: {e}")
            elif m == "portal":
                return True, ("XDG portal (not tested: the first screenshot may ask for permission in a dialog; "
                              f"install grim/spectacle to avoid it){rest}")
            else:
                return True, f"{m} (installed, not tested to avoid taking a screenshot){rest}"
        return False, "; ".join(failed) or "no method available"

    def _doctor_probe(self) -> tuple[bool | None, str]:
        """DESKTOP_DOCTOR_PROBE=1: move the pointer 10 px and back, reading it back where possible.
        Moves only, never clicks."""
        try:
            root = self.monitors()[0]
            x0, y0 = self._real_cursor() if self.cursor_is_real else self.cursor()
            x1 = x0 + 10 if x0 + 10 < root["left"] + root["width"] else x0 - 10
            try:
                self.move(x1, y0)
            finally:
                try:
                    self.move(x0, y0)
                except BackendError:
                    pass
        except (BackendError, ValueError) as e:
            return False, str(e)
        if self.cursor_is_real:
            return True, f"the cursor moved 10 px and back, position confirmed ({x0}, {y0})"
        return None, "the commands ran, but nothing can read the position: the target was not verified"

    def _doctor_mouse(self, ydo_ok: bool, ydo_full: bool, ydo_note: str, uinput: bool) -> list:
        """Mouse rows. The mouse itself is never ✓ without DESKTOP_DOCTOR_PROBE=1: until then it is
        None (not verified) when the tools exist and False when they don't."""
        rows: list[tuple[str, bool | None, str]] = []
        dotool = self._has("dotool")
        unprobed = " (not checked: DESKTOP_DOCTOR_PROBE=1 moves the cursor 10 px and back)"
        name = "mouse"
        if self.compositor == "kde":
            mouse = ((None, "dotool: mouseto, clicks, scroll, drag, modifiers" + unprobed) if dotool else
                     (False, f"dotool is needed (ydotool --absolute sends the cursor to 0,0 on KWin): {INSTALL['dotool']}"))
        elif self._vptr() is not None:
            mouse = (None, "zwlr_virtual_pointer_v1: movement, clicks, scroll, drag" + unprobed)
        elif self.compositor == "sway":
            mouse = (None, "swaymsg seat cursor: movement, clicks" + ("; dotool: scroll" if dotool else "") + unprobed)
            rows.append(("drag" if dotool else "drag, scroll", False, str(self._no_pointer("this"))))
        elif self.compositor == "hyprland":
            name, mouse = "mouse movement", (None, "hyprctl movecursor" + unprobed)
            rows.append(("clicks, scroll, drag", None if (dotool or ydo_full) else False,
                         "through dotool" if dotool else f"through {ydo_note}"))
        elif dotool:
            mouse = (None, f"dotool (not tested live on {self.compositor})" + unprobed)
        else:
            mouse = ((None, ydo_note + unprobed) if ydo_ok else (False, ydo_note))
        if os.environ.get("DESKTOP_DOCTOR_PROBE") == "1" and mouse[0] is not False:
            probe = self._doctor_probe()
            rows.append(("mouse probe", *probe))
            mouse = (probe[0], mouse[1].replace(unprobed, ""))
        rows.insert(0, (name, *mouse))
        if dotool:
            rows.append(("dotool", True, "installed; commands go line by line through stdin"))
        else:
            rows.append(("dotool", False if self.compositor == "kde" else None,
                         f"not installed{'' if self.compositor == 'kde' else ' (optional)'}: "
                         f"{INSTALL['dotool']}"))
        pipe = self._dotoold_pipe() if dotool else None
        if pipe and self._has("pgrep"):
            try:
                if not self._run("pgrep", "-x", "dotoold", timeout=3, check=False).strip():
                    pipe = None
            except BackendError:
                pass
        if not dotool:
            rows.append(("dotoold", None, "not needed without dotool"))
        elif pipe:
            rows.append(("dotoold", True, f"running, FIFO {pipe}: commands go through dotoolc"))
        else:
            rows.append(("dotoold", None, f"not running: using our own dotool process, the first command waits "
                         f"{DOTOOL_INIT_DELAY:g} s. Faster: systemctl --user enable --now dotoold"))
        if self.compositor == "kde":
            if not self._has("kdotool"):
                rows.append(("kdotool", False, f"missing: windows, the active window and the cursor position are unavailable ({INSTALL['kdotool']})"))
            elif self.cursor_is_real:
                rows.append(("kdotool", True, "windows, active window, cursor position (every move is verified)"))
            else:
                rows.append(("kdotool", False, "installed, but getmouselocation did not respond (old version or "
                             "the KWin script failed): mouse moves are not verified"))
        rows.append(("/dev/uinput", uinput, "writable" if uinput else
                     "not writable (needed by dotool/ydotool): sudo usermod -aG input $USER, sudo modprobe uinput, "
                     "log in again"))
        return rows

    def doctor(self) -> list[tuple[str, bool | None, str]]:
        """Rows (name, ok, detail); ok None means "not verified" (e.g. the mouse without a probe)."""
        env = os.environ
        rows: list[tuple[str, bool | None, str]] = []
        rows.append(("Wayland session", bool(env.get("WAYLAND_DISPLAY")),
                     f'WAYLAND_DISPLAY={env.get("WAYLAND_DISPLAY")}, compositor: {self.compositor}'))
        mons = self._probe_monitors()  # no screenshot fallback here
        if mons:
            root = bbox(mons)[0]
            rows.append(("monitors", True, f"{len(mons)} monitor(s), desktop {root['width']}x{root['height']}"))
        else:
            rows.append(("monitors", False, "none of hyprctl/swaymsg/kscreen-doctor/wlr-randr responded: the size "
                         "comes from a full screenshot, multiple monitors are not told apart"))
        ok, note = self._doctor_shot(mons)
        if not ok:
            note += "; install: " + {"kde": "spectacle", "gnome": "gnome-screenshot or allow the portal"}.get(
                self.compositor, INSTALL["grim"])
        rows.append(("screenshot", ok, note))

        ydo = self._has("ydotool")
        legacy = ydo and self._ydo_is_legacy()
        sock = env.get("YDOTOOL_SOCKET") or next((s for s in (f'{env.get("XDG_RUNTIME_DIR", "")}/.ydotool_socket',
                                                              "/tmp/.ydotool_socket") if os.path.exists(s)), "")
        uinput = os.access("/dev/uinput", os.W_OK)
        ydo_note = (f"ydotool {'0.1.x (movement and clicks only; keys, drag, scroll need 1.x)' if legacy else '1.x'}"
                    f", ydotoold socket: {sock or 'not found'}, /dev/uinput {'writable' if uinput else 'not writable'}"
                    if ydo else f"ydotool is not installed: {INSTALL['ydotool']}")
        ydo_ok = ydo and (bool(sock) if not legacy else uinput)
        ydo_full = ydo_ok and not legacy  # keys, held buttons/modifiers and wheel need ydotool 1.x
        rows += self._doctor_mouse(ydo_ok, ydo_full, ydo_note, uinput)
        if ydo:
            rows.append(("ydotool", ydo_ok, ydo_note + "; start ydotoold (systemctl --user enable --now ydotool or "
                         "sudo ydotoold) and give access to /dev/uinput (input group or a udev rule). "
                         "Pointer acceleration distorts moves: use the flat profile"))
        if self._use_wtype():
            clip = self._has("wl-copy") and self._has("wl-paste")
            rows.append(("keyboard and text", True, "wtype (layout-aware); non-ASCII text is " + (
                "pasted through wl-copy, the clipboard is restored" if clip else
                f"also typed by wtype: Chromium mangles it, install wl-clipboard ({INSTALL['wl-clipboard']})")))
        else:
            clip = self._has("wl-copy") and self._has("wl-paste")
            rows.append(("keyboard", ydo_full, "ydotool (US layout key codes)" if ydo_full else
                         f"needs a working ydotool >= 1.0: {ydo_note}"))
            if clip and ydo_full:
                text_note = "wl-copy + paste keys through ydotool, the clipboard is restored"
            elif clip:
                text_note = f"wl-clipboard is there, but nothing can press paste: {ydo_note}"
            else:
                text_note = f"no wl-clipboard: {INSTALL['wl-clipboard']}"
            rows.append(("text input", clip and ydo_full, text_note))
            if self.wlroots:
                rows.append(("wtype", False, f"better for wlroots: {INSTALL['wtype']}"))
        src = "kdotool getmouselocation" if self.compositor == "kde" else "hyprctl cursorpos"
        rows.append(("cursor position", self.cursor_is_real,
                     src if self.cursor_is_real else "cannot be read: the last position we moved to is remembered"))
        win = {"sway": "swaymsg get_tree", "hyprland": "hyprctl clients"}.get(self.compositor)
        if self.compositor == "kde":
            win = "kdotool" if self._has("kdotool") else None
            if not win:
                rows.append(("windows", False, f"no kdotool ({INSTALL['kdotool']}), fallback: AT-SPI"))
        elif self.compositor == "gnome":
            win = "Window Calls extension" if self._gnome_ext("List") is not None else None
            if not win:
                rows.append(("windows", False, "fallback AT-SPI (geometry is often 0, focus is unreliable); "
                             "install the GNOME extension Window Calls (extensions.gnome.org/extension/4724)"))
        if win:
            rows.append(("windows", True, win))
        try:
            p = subprocess.run([SYS_PY, "-I", "-c", "import pyatspi"], capture_output=True, timeout=10)
            ok = p.returncode == 0 and _atspi_path().exists()
            rows.append(("AT-SPI", ok, f"{SYS_PY}; window-relative coordinates are fixed by a heuristic "
                         "(DESKTOP_ATSPI_COORDS=absolute|window to set it explicitly)" if ok else INSTALL["pyatspi"]))
        except (OSError, subprocess.TimeoutExpired) as e:
            rows.append(("AT-SPI", False, str(e)))
        if self.cursor_is_real:
            rows.append(("human detector", True, "mouse only: pauses if the pointer left the spot where the agent "
                         "left it; the human's keyboard is not noticed (Wayland has no common idle counter)"))
        else:
            rows.append(("human detector", False, f"does not work on {self.compositor}: no idle counter and no "
                         "cursor position (works only on Hyprland and on KDE with kdotool, and only for the mouse; "
                         "the keyboard is not noticed anywhere)"))
        rows.append(("app launch", self._has("gtk-launch") and self._has("xdg-open"),
                     "gtk-launch + xdg-open" if self._has("gtk-launch") else "no gtk-launch (package libgtk-3-bin / gtk3)"))
        return rows
