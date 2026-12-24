"""X11 backend: xdotool (input), xclip (clipboard), wmctrl/xprop/xwininfo (windows),
AT-SPI (accessibility, through atspi.py under the system python), libXss (idle time)."""
from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from PIL import Image

from ..apps import is_chromium_like
from ..keys import NAMED, PUNCT_NAMES, split
from .base import Backend, BackendError

TERMINALS = ("gnome-terminal", "terminal", "kitty", "alacritty", "konsole", "tilix", "terminator",
             "wezterm", "ptyxis", "ghostty", "tabby", "guake", "yakuake", "foot", "st-256color")
LEGACY_TERMINALS = ("xterm", "urxvt", "rxvt")  # no ctrl+shift+v: paste PRIMARY with shift+Insert
# XDG order: user entries override (and may hide) system ones with the same id.
APP_DIRS = ["~/.local/share/applications", "~/.local/share/flatpak/exports/share/applications",
            "/var/lib/flatpak/exports/share/applications", "/usr/share/applications"]
X_KEYS = {"ctrl": "ctrl", "alt": "alt", "shift": "shift", "super": "super"}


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
        raise BackendError(f"{cmd[0]} не ответил за {timeout:g} с")
    except FileNotFoundError:
        raise BackendError(f"нет программы {cmd[0]}, запусти doctor")
    out, err = p.stdout.decode(errors="replace"), p.stderr.decode(errors="replace")
    if check and p.returncode != 0:
        raise BackendError(f"{cmd[0]}: {(err or out).strip()[:300]}")
    return out


def xdo(*args: str) -> None:
    """xdotool that fails loudly: it exits 0 on unknown key names and only warns."""
    try:
        p = subprocess.run(("xdotool",) + args, capture_output=True, timeout=15)
    except subprocess.TimeoutExpired:
        raise BackendError("xdotool не ответил")
    except FileNotFoundError:
        raise BackendError("нет xdotool: sudo apt install xdotool")
    err = p.stderr.decode(errors="replace")
    if p.returncode != 0 or "No such key" in err or "Invalid" in err:
        raise BackendError(f"xdotool: {err.strip()[:300] or 'ошибка'}")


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
        raise BackendError(f"неизвестная клавиша «{k}»")


# One line of `xwininfo -root -tree`: id, name, "WxH+x+y  +absx+absy" at the end.
_TREE_LINE = re.compile(r"^\s*(0x[0-9a-fA-F]+)\b.*?\s(\d+)x(\d+)[+-]-?\d+[+-]-?\d+\s+\+(-?\d+)\+(-?\d+)\s*$")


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
    for line in out.splitlines():
        name, sep, val = line.partition("=")
        key = name.split("(")[0].split(":")[0].strip()
        if key:
            props[key] = val.strip() if sep else ""
    return props


def desktop_program(argv: list[str]) -> str:
    """The program an Exec line runs, past `env VAR=x` wrappers."""
    for a in argv:
        base = os.path.basename(a)
        if base == "env" or "=" in a or a.startswith("-"):
            continue
        return a
    return ""


def spawn(*cmd: str) -> None:
    """Start a GUI program fully detached: inherited pipes would make our calls hang."""
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def parse_desktop_entry(content: str) -> dict[str, str]:
    """Unlocalized keys of the [Desktop Entry] group of a .desktop file."""
    entry, in_entry = {}, False
    for line in content.splitlines():
        line = line.strip()
        if line.startswith("["):
            in_entry = line == "[Desktop Entry]"
        elif in_entry and "=" in line and not line.startswith("#"):
            k, _, v = line.partition("=")
            entry.setdefault(k.strip(), v.strip())
    return entry


def parse_exec(line: str) -> list[str] | None:
    """Exec value -> argv: field codes (%f %U...) dropped, "%%" turned into "%", no shell."""
    import shlex
    try:
        parts = shlex.split(line)
    except ValueError:
        return None
    args = [a.replace("%%", "%") for a in parts if not (len(a) == 2 and a.startswith("%") and a != "%%")]
    return args or None


class _XSSInfo(ctypes.Structure):
    _fields_ = [("window", ctypes.c_ulong), ("state", ctypes.c_int), ("kind", ctypes.c_int),
                ("til_or_since", ctypes.c_ulong), ("idle", ctypes.c_ulong), ("eventMask", ctypes.c_ulong)]


def _idle_reader():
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

        def idle_ms() -> int:
            xss.XScreenSaverQueryInfo(dpy, root, info)
            return int(info.contents.idle)
        return idle_ms
    except OSError:
        return None


class X11Backend(Backend):
    name = "x11"

    def __init__(self) -> None:
        x11_env()
        import mss
        self._mss_cls = getattr(mss, "MSS", None) or mss.mss
        self._idle = _idle_reader()
        self._sys_py = os.environ.get("DESKTOP_SYSTEM_PYTHON", "/usr/bin/python3")

    # ---------------- screen ----------------
    def monitors(self) -> list[dict]:
        with self._mss_cls() as s:
            return [{k: m[k] for k in ("left", "top", "width", "height")} for m in s.monitors]

    def grab(self, left: int, top: int, width: int, height: int) -> Image.Image:
        with self._mss_cls() as s:
            raw = s.grab({"left": left, "top": top, "width": width, "height": height})
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    def cursor(self) -> tuple[int, int]:
        out = run("xdotool", "getmouselocation", "--shell")
        vals = dict(line.split("=", 1) for line in out.split() if "=" in line)
        return int(vals["X"]), int(vals["Y"])

    # ---------------- input ----------------
    def move(self, x: int, y: int) -> None:
        xdo("mousemove", "--sync", str(x), str(y))

    def click(self, x, y, button="left", clicks=1, modifiers=None) -> None:
        b = {"left": "1", "middle": "2", "right": "3"}.get(button)
        if b is None:
            raise BackendError("button: left, right или middle")
        pressed = []
        try:
            for m in modifiers or []:
                xdo("keydown", X_KEYS.get(m, m))
                pressed.append(X_KEYS.get(m, m))
            xdo("mousemove", "--sync", str(x), str(y), "click", "--repeat", str(max(1, min(clicks, 3))),
                "--delay", "80", b)
        finally:
            for m in reversed(pressed):
                subprocess.run(["xdotool", "keyup", m], capture_output=True, timeout=5)

    def button(self, button: str, down: bool) -> None:
        b = {"left": "1", "middle": "2", "right": "3"}[button]
        xdo("mousedown" if down else "mouseup", b)

    def scroll(self, x, y, direction, amount) -> None:
        b = {"up": "4", "down": "5", "left": "6", "right": "7"}.get(direction)
        if b is None:
            raise BackendError("direction: up, down, left или right")
        xdo("mousemove", "--sync", str(x), str(y), "click", "--repeat", str(max(1, min(amount, 30))), "--delay", "30", b)

    def keys(self, combos: list[str]) -> None:
        for c in combos:  # validate first so nothing half-happens
            mods, k = split(c)
            for m in mods:
                if m not in X_KEYS:
                    raise BackendError(f"неизвестный модификатор {m}")
            check_key(k)
        xdo("key", "--clearmodifiers", "--delay", "60", *combos)

    # clipboard (xclip forks a daemon that owns the selection: never give it our pipes)
    @staticmethod
    def _clip_set(data: bytes, target: str = "UTF8_STRING", selection: str = "clipboard") -> None:
        subprocess.run(["xclip", "-selection", selection, "-t", target], input=data,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=True)

    @staticmethod
    def _clip_get(selection: str = "clipboard") -> tuple[str, bytes] | None:
        try:
            targets = run("xclip", "-selection", selection, "-o", "-t", "TARGETS", timeout=2).split()
        except BackendError:
            return None
        for t in ("image/png", "text/html", "UTF8_STRING", "STRING"):
            if t in targets:
                try:
                    p = subprocess.run(["xclip", "-selection", selection, "-o", "-t", t], capture_output=True, timeout=3)
                    if p.returncode == 0:
                        return t, p.stdout
                except subprocess.TimeoutExpired:
                    return None
        return None

    def type_text(self, text: str) -> None:
        if not text:
            return
        data = text.encode()
        cls = self._active_class()
        legacy = any(t in cls for t in LEGACY_TERMINALS)
        sel = "primary" if legacy else "clipboard"  # save, use and restore the same selection
        saved = self._clip_get(sel)
        self._clip_set(data, selection=sel)
        if legacy:
            xdo("key", "--clearmodifiers", "shift+Insert")
        else:
            xdo("key", "--clearmodifiers", "ctrl+shift+v" if any(t in cls for t in TERMINALS) else "ctrl+v")
        # Electron/Chromium fetch the selection asynchronously: restore only after they had time,
        # and only if the selection still holds our text (the user may have copied something since).
        time.sleep(0.6)
        try:
            now = subprocess.run(["xclip", "-selection", sel, "-o"], capture_output=True,
                                 stdin=subprocess.DEVNULL, timeout=2).stdout
            if now == data:
                if saved and saved[1]:
                    self._clip_set(saved[1], saved[0], selection=sel)
                else:
                    self._clip_set(b"", selection=sel)
        except Exception:
            pass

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
        """_NET_WM_WINDOW_TYPE and _NET_WM_STATE of every window: one xprop each, run in parallel."""
        procs = {}
        for wid in wids:
            try:
                procs[wid] = subprocess.Popen(["xprop", "-id", wid, "_NET_WM_WINDOW_TYPE", "_NET_WM_STATE"],
                                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                              stderr=subprocess.DEVNULL)
            except FileNotFoundError:
                raise BackendError("нет программы xprop: sudo apt install x11-utils")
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
        try:
            active = int(run("xdotool", "getactivewindow", check=False).strip() or 0)
        except (BackendError, ValueError):
            active = 0
        try:
            p = subprocess.run(["wmctrl", "-lpGx"], capture_output=True, stdin=subprocess.DEVNULL, timeout=5)
        except FileNotFoundError:
            raise BackendError("нет программы wmctrl: sudo apt install wmctrl")
        except subprocess.TimeoutExpired:
            raise BackendError("оконный менеджер не отвечает (wmctrl): нет ответа за 5 с")
        err = p.stderr.decode(errors="replace").strip()
        if p.returncode != 0:
            if "Cannot get client list" in err:  # no EWMH window manager (yet): no managed windows
                return []
            if p.returncode < 0:  # wmctrl crashes (SIGSEGV) on some windows, e.g. Tk ones: ask X directly
                rows = self._rows_via_xprop()
            else:
                raise BackendError(f"оконный менеджер не отвечает (wmctrl): {err[:300] or p.returncode}")
        else:
            rows = [parts for parts in (line.split(None, 9) for line in p.stdout.decode(errors="replace").splitlines())
                    if len(parts) >= 9]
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
            res.append({"id": wid, "title": parts[9] if len(parts) > 9 else "", "app": cls, "pid": int(pid),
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
            for line in info.splitlines():
                name, sep, val = line.partition("=")
                if sep:
                    vals[name.split("(")[0].strip()] = val.strip()
            def num(key: str, default: str, vals: dict = vals) -> str:
                v = vals.get(key, "")
                return v if v.lstrip("-").isdigit() else default
            classes = [c.strip().strip('"') for c in vals.get("WM_CLASS", "").split(",") if c.strip()]
            cls = ".".join(classes) if classes else "N/A"
            title = vals.get("_NET_WM_NAME") or vals.get("WM_NAME") or ""
            if title.startswith('"') and title.endswith('"'):
                title = title[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape", "replace")
            desk = vals.get("_NET_WM_DESKTOP", "0")
            desk = str(int(desk) - 2**32) if desk.isdigit() and int(desk) >= 2**31 else num("_NET_WM_DESKTOP", "0")
            rows.append([wid, desk, num("_NET_WM_PID", "0"), "0", "0", "0", "0", cls, "-", title])
        return rows

    def _active_class(self) -> str:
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

    @staticmethod
    def _desktop_ids(q: str) -> list[str]:
        found = []
        for d in APP_DIRS:
            d = os.path.expanduser(d)
            if os.path.isdir(d):
                found += [f[:-8] for f in os.listdir(d) if f.endswith(".desktop") and q.lower() in f.lower()]
        return sorted(set(found), key=len)

    @staticmethod
    def _desktop_entry(desktop_id: str) -> dict[str, str]:
        """Keys of the [Desktop Entry] group of the first (highest-priority) file with this id."""
        for d in APP_DIRS:
            p = Path(os.path.expanduser(d)) / f"{desktop_id}.desktop"
            if p.exists():
                try:
                    return parse_desktop_entry(p.read_text(errors="replace"))
                except OSError:
                    return {}
        return {}

    @classmethod
    def _desktop_hidden(cls, desktop_id: str) -> bool:
        e = cls._desktop_entry(desktop_id)
        return e.get("Hidden", "").lower() == "true" or e.get("NoDisplay", "").lower() == "true"

    @classmethod
    def _desktop_exec(cls, desktop_id: str) -> list[str] | None:
        """Exec line of a .desktop file without field codes, split without a shell."""
        line = cls._desktop_entry(desktop_id).get("Exec")
        return parse_exec(line) if line else None

    def launch(self, app: str, accessibility: bool = True) -> str:
        if "://" in app or app.startswith(("/", "~")):
            spawn("xdg-open", os.path.expanduser(app))
            return f"открыто {app}"
        ids = self._desktop_ids(app)
        exact = [i for i in ids if i.lower() == app.lower() or i.lower().endswith("." + app.lower())]
        if not exact:  # among fuzzy matches skip helper entries hidden from menus
            ids = [i for i in ids if not self._desktop_hidden(i)]
        target = (exact or ids or [None])[0]
        if target:
            argv = self._desktop_exec(target) if accessibility else None
            if argv and not (is_chromium_like(target) or is_chromium_like(desktop_program(argv))):
                argv = None
            if argv:
                spawn(*argv, "--force-renderer-accessibility")
                return f"запущено {target} с доступностью веб-страниц"
            spawn("gtk-launch", target)
            more = f" (ещё похожие: {', '.join(ids[1:4])})" if len(ids) > 1 and not exact else ""
            return f"запущено {target}.desktop{more}"
        if shutil.which(app):
            extra = ["--force-renderer-accessibility"] if accessibility and is_chromium_like(app) else []
            spawn(app, *extra)
            return f"запущена программа {app}"
        raise BackendError(f"приложение «{app}» не найдено ни среди .desktop, ни в PATH")

    # ---------------- accessibility ----------------
    def _atspi(self, w: dict, *args: str) -> dict:
        env = dict(os.environ, ATSPI_GEOM=f'{w["x"]},{w["y"]},{w["w"]},{w["h"]}')
        try:
            p = subprocess.run([self._sys_py, "-I", str(atspi_path()), args[0], str(w["pid"]), w["title"], *args[1:]],
                               capture_output=True, timeout=30, env=env)
        except subprocess.TimeoutExpired:
            raise BackendError("дерево доступности не ответило за 30 с")
        try:
            return json.loads(p.stdout.decode())
        except json.JSONDecodeError:
            raise BackendError(f"AT-SPI: {p.stderr.decode(errors='replace').strip()[-300:] or 'пустой ответ'}")

    def a11y_tree(self, window, query="", role=""):
        r = self._atspi(window, "tree", query, role)
        if r.get("error"):
            raise BackendError(r["error"])
        return r

    def a11y_act(self, window, item):
        if item.get("role") == "password text":
            return {"error": "password"}
        return self._atspi(window, "act", item["path"], item["role"], item["name"])

    def a11y_set_text(self, window, item, text):
        if item.get("role") == "password text":
            return {"error": "password"}
        return self._atspi(window, "set", item["path"], item["role"], item["name"], text)

    def a11y_text(self, window):
        r = self._atspi(window, "text")
        if r.get("error"):
            raise BackendError(r["error"])
        return r.get("text", "")

    # ---------------- misc ----------------
    def idle_ms(self) -> int | None:
        return self._idle() if self._idle else None

    def doctor(self):
        rows = [("сеанс X11", bool(os.environ.get("DISPLAY")),
                 f'DISPLAY={os.environ.get("DISPLAY")}, XDG_SESSION_TYPE={os.environ.get("XDG_SESSION_TYPE")}')]
        for tool, pkg in (("xdotool", "xdotool"), ("xclip", "xclip"), ("wmctrl", "wmctrl"), ("xprop", "x11-utils"),
                          ("xwininfo", "x11-utils"), ("gtk-launch", "libgtk-3-bin"), ("xdg-open", "xdg-utils")):
            path = shutil.which(tool)
            rows.append((tool, path is not None, path or f"sudo apt install {pkg}"))
        rows.append(("детектор человека (libXss)", self._idle is not None,
                     "работает" if self._idle else "нет libXss: пауза при вмешательстве не сработает"))
        try:
            p = subprocess.run([self._sys_py, "-I", "-c", "import pyatspi"], capture_output=True, timeout=10)
            rows.append(("AT-SPI (pyatspi)", p.returncode == 0, self._sys_py if p.returncode == 0 else "sudo apt install python3-pyatspi"))
        except Exception as e:
            rows.append(("AT-SPI (pyatspi)", False, str(e)))
        return rows
