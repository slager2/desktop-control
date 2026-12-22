"""desktop-control: an MCP server that lets Claude see and drive an X11 Linux desktop.

All x/y that tools take and return are pixels of the latest screenshot; the server maps
them to real screen pixels. If the human touches the mouse or keyboard while Claude is
working, actions pause until `resume`.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import io
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import mss
from mcp.server.fastmcp import FastMCP, Image
from mcp.types import ToolAnnotations
from PIL import Image as PILImage, ImageDraw, ImageFont

def _x11_env() -> None:
    """MCP clients may start us with a minimal environment: find the X display ourselves."""
    if not os.environ.get("DISPLAY"):
        socks = sorted(Path("/tmp/.X11-unix").glob("X*")) if Path("/tmp/.X11-unix").is_dir() else []
        os.environ["DISPLAY"] = ":" + socks[0].name[1:] if socks else ":0"
    if not os.environ.get("XAUTHORITY"):
        uid = os.getuid()
        for c in (Path.home() / ".Xauthority", Path(f"/run/user/{uid}/gdm/Xauthority"),
                  *Path(f"/run/user/{uid}").glob(".mutter-Xwaylandauth*"), *Path(f"/run/user/{uid}").glob("xauth_*")):
            if c.exists():
                os.environ["XAUTHORITY"] = str(c)
                break


_x11_env()
_MSS = getattr(mss, "MSS", None) or mss.mss
HERE = Path(__file__).resolve().parent
ATSPI = HERE / "atspi.py"
SYS_PY = os.environ.get("DESKTOP_SYSTEM_PYTHON", "/usr/bin/python3")  # needs pyatspi
SHOT_WIDTH = int(os.environ.get("DESKTOP_SHOT_WIDTH", "1366"))
WATCH_SECONDS = 20  # human input this soon after our last action = takeover
TERMINALS = ("gnome-terminal", "terminal", "kitty", "alacritty", "konsole", "tilix", "terminator",
             "wezterm", "ptyxis", "ghostty", "tabby", "guake", "yakuake", "foot", "st-256color")
LEGACY_TERMINALS = ("xterm", "urxvt", "rxvt")  # no ctrl+shift+v: paste PRIMARY with shift+Insert
KEY_ALIASES = {
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape", "del": "Delete",
    "delete": "Delete", "backspace": "BackSpace", "bksp": "BackSpace", "tab": "Tab", "space": "space",
    "pgup": "Prior", "pageup": "Prior", "pgdn": "Next", "pagedown": "Next", "up": "Up", "down": "Down",
    "left": "Left", "right": "Right", "home": "Home", "end": "End", "ins": "Insert", "insert": "Insert",
    "cmd": "super", "win": "super", "meta": "super", "windows": "super", "control": "ctrl", "option": "alt",
}
MOD_ALIASES = {"cmd": "super", "win": "super", "meta": "super", "windows": "super", "control": "ctrl",
               "option": "alt"}

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
ACT = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)

mcp = FastMCP(
    "desktop",
    instructions=(
        "Control the user's Linux (X11) desktop. Look first: `screenshot` (marks=True numbers the "
        "clickable elements of the active window so you can `ui_click` them). Every x/y is in pixels "
        "of the latest screenshot. Prefer accessibility actions (`ui_find`, `ui_click`, `ui_set_text`) "
        "over pixel clicks; use `zoom` to read small text; pass look=True to get a screenshot back "
        "after an action; use `batch` for short sure sequences. If a tool says the human took over, "
        "stop and ask before `resume`. Never type passwords, card numbers or one-time codes, never "
        "solve CAPTCHAs, and confirm before sending, posting, buying or deleting anything."
    ),
)

_state: dict = {"t_act": None, "paused": False, "tree": None, "view": None, "thumb": None}


# ---------------- process helpers ----------------

def run(*cmd: str, stdin: str | bytes | None = None, timeout: float = 15, check: bool = True) -> str:
    """Run a short command. stdin/stdout are pipes, so never use it for programs that fork daemons."""
    try:
        p = subprocess.run(cmd, input=stdin.encode() if isinstance(stdin, str) else stdin,
                           capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{cmd[0]} не ответил за {timeout:g} с")
    except FileNotFoundError:
        raise RuntimeError(f"нет программы {cmd[0]}, запусти doctor")
    out, err = p.stdout.decode(errors="replace"), p.stderr.decode(errors="replace")
    if check and p.returncode != 0:
        raise RuntimeError(f"{cmd[0]}: {(err or out).strip()[:300]}")
    return out


def xdo(*args: str) -> None:
    """xdotool that fails loudly: it exits 0 on unknown key names and only warns."""
    try:
        p = subprocess.run(("xdotool",) + args, capture_output=True, timeout=15)
    except subprocess.TimeoutExpired:
        raise RuntimeError("xdotool не ответил")
    err = p.stderr.decode(errors="replace")
    if p.returncode != 0 or "No such key" in err or "Invalid" in err:
        raise RuntimeError(f"xdotool: {err.strip()[:300] or 'ошибка'}")


def spawn(*cmd: str) -> None:
    """Start a GUI program fully detached (no inherited pipes, own session)."""
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


# ---------------- clipboard ----------------

def clip_targets() -> list[str]:
    try:
        return run("xclip", "-selection", "clipboard", "-o", "-t", "TARGETS", timeout=2).split()
    except RuntimeError:
        return []


def clip_get() -> tuple[str, bytes] | None:
    """Save the clipboard in its richest restorable form: (target, bytes)."""
    targets = clip_targets()
    for t in ("image/png", "text/html", "UTF8_STRING", "STRING"):
        if t in targets:
            try:
                p = subprocess.run(["xclip", "-selection", "clipboard", "-o", "-t", t],
                                   capture_output=True, timeout=3)
                if p.returncode == 0:
                    return t, p.stdout
            except subprocess.TimeoutExpired:
                return None
    return None


def clip_set(data: bytes, target: str = "UTF8_STRING", selection: str = "clipboard") -> None:
    # xclip forks a daemon that owns the selection: its stdout/stderr must not be our pipes.
    subprocess.run(["xclip", "-selection", selection, "-t", target], input=data,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=True)


# ---------------- screen & coordinates ----------------

def monitors() -> list[dict]:
    with _MSS() as s:
        return [dict(m) for m in s.monitors]  # [0] = all screens, [1..] = each monitor


def cursor_real() -> tuple[int, int]:
    out = run("xdotool", "getmouselocation", "--shell")
    vals = dict(line.split("=", 1) for line in out.split() if "=" in line)
    return int(vals["X"]), int(vals["Y"])


def pick_view(monitor: int | None) -> dict:
    ms = monitors()
    if monitor is None:
        if len(ms) == 2:  # a single monitor: [0] and [1] are the same
            monitor = 0
        else:
            cx, cy = cursor_real()
            monitor = next((i for i, m in enumerate(ms[1:], 1)
                            if m["left"] <= cx < m["left"] + m["width"] and m["top"] <= cy < m["top"] + m["height"]), 1)
    if not 0 <= monitor < len(ms):
        raise RuntimeError(f"нет монитора {monitor}, есть 0..{len(ms) - 1} (0 = все)")
    m = ms[monitor]
    k = min(1.0, SHOT_WIDTH / m["width"])
    return {"monitor": monitor, "left": m["left"], "top": m["top"], "w": m["width"], "h": m["height"], "k": k}


def view() -> dict:
    if _state["view"] is None:
        _state["view"] = pick_view(None)
    return _state["view"]


def to_real(x: float, y: float) -> tuple[int, int]:
    v = view()
    return round(v["left"] + x / v["k"]), round(v["top"] + y / v["k"])


def to_shot(x: float, y: float) -> tuple[int, int]:
    v = view()
    return round((x - v["left"]) * v["k"]), round((y - v["top"]) * v["k"])


def grab(left: int, top: int, w: int, h: int) -> PILImage.Image:
    root = monitors()[0]
    x0, y0 = max(root["left"], left), max(root["top"], top)
    x1 = min(root["left"] + root["width"], left + w)
    y1 = min(root["top"] + root["height"], top + h)
    if x1 <= x0 or y1 <= y0:
        raise RuntimeError("область за пределами экрана")
    with _MSS() as s:
        raw = s.grab({"left": x0, "top": y0, "width": x1 - x0, "height": y1 - y0})
        return PILImage.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def thumb() -> bytes:
    """Tiny fingerprint of the current view, to notice actions that changed nothing."""
    v = view()
    img = grab(v["left"], v["top"], v["w"], v["h"]).resize((96, 54)).convert("L")
    return hashlib.md5(bytes(p // 8 for p in img.tobytes())).digest()


def font(size: int):
    for f in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.exists(f):
            return ImageFont.truetype(f, size)
    return ImageFont.load_default()


def draw_cursor(img: PILImage.Image) -> None:
    try:
        x, y = to_shot(*cursor_real())
    except Exception:
        return
    d = ImageDraw.Draw(img)
    d.ellipse((x - 9, y - 9, x + 9, y + 9), outline=(255, 0, 80), width=2)
    d.line((x - 14, y, x + 14, y), fill=(255, 0, 80))
    d.line((x, y - 14, x, y + 14), fill=(255, 0, 80))


def draw_grid(img: PILImage.Image, step: int = 100) -> None:
    d = ImageDraw.Draw(img, "RGBA")
    f = font(11)
    for x in range(step, img.width, step):
        d.line((x, 0, x, img.height), fill=(0, 200, 255, 90))
        d.text((x + 2, 2), str(x), fill=(0, 120, 255, 255), font=f)
    for y in range(step, img.height, step):
        d.line((0, y, img.width, y), fill=(0, 200, 255, 90))
        d.text((2, y + 2), str(y), fill=(0, 120, 255, 255), font=f)


def draw_marks(img: PILImage.Image, items: list[dict]) -> None:
    d = ImageDraw.Draw(img, "RGBA")
    f = font(12)
    for i, it in enumerate(items, 1):
        if "x" not in it or it.get("w", 0) <= 0:
            continue
        x0, y0 = to_shot(it["x"], it["y"])
        x1, y1 = to_shot(it["x"] + it["w"], it["y"] + it["h"])
        d.rectangle((x0, y0, x1, y1), outline=(255, 170, 0, 230), width=1)
        label = str(i)
        tw = d.textlength(label, font=f)
        d.rectangle((x0, y0, x0 + tw + 4, y0 + 14), fill=(255, 170, 0, 235))
        d.text((x0 + 2, y0), label, fill=(0, 0, 0, 255), font=f)


def to_image(img: PILImage.Image) -> Image:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return Image(data=buf.getvalue(), format="jpeg")


def render(grid: bool = False, marks: list[dict] | None = None) -> Image:
    v = view()
    img = grab(v["left"], v["top"], v["w"], v["h"])
    if v["k"] < 1:
        img = img.resize((round(img.width * v["k"]), round(img.height * v["k"])), PILImage.LANCZOS)
    if marks:
        draw_marks(img, marks)
    draw_cursor(img)
    if grid:
        draw_grid(img)
    return to_image(img)


# ---------------- human takeover guard ----------------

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


_idle = _idle_reader()


def guard() -> None:
    """Refuse to act if the human used mouse or keyboard since our last action.

    xdotool input also resets X idle time, so: idle shorter than the time since our last
    action means someone else touched the machine. Only checked while we are mid-task
    (within WATCH_SECONDS of our last action), so chatting between turns is fine.
    """
    if _state["paused"]:
        raise RuntimeError("Пауза: человек взял управление. Спроси его, потом вызови resume.")
    t = _state["t_act"]
    if _idle is None or t is None:
        return
    since = time.monotonic() - t
    if since < WATCH_SECONDS and _idle() / 1000 < since - 0.4:
        _state["paused"] = True
        raise RuntimeError("Человек тронул мышь или клавиатуру, агент на паузе. Спроси его, потом вызови resume.")


def before() -> None:
    guard()
    try:
        _state["thumb"] = thumb()
    except Exception:
        _state["thumb"] = None


def after(look: bool, msg: str, settle: float = 0.35):
    """Finish an action: forget stale element numbers, note changes, optionally show the screen."""
    _state["tree"] = None
    time.sleep(settle)
    try:
        if _state["thumb"] is not None and thumb() == _state["thumb"]:
            msg += " (экран не изменился: проверь, сработало ли)"
    except Exception:
        pass
    _state["t_act"] = time.monotonic()
    if not look:
        return msg
    return [msg, render()]


# ---------------- windows ----------------

def _window_type(wid: str) -> str:
    try:
        return run("xprop", "-id", wid, "_NET_WM_WINDOW_TYPE", timeout=2, check=False)
    except RuntimeError:
        return ""


def _abs_geometry(wid: str) -> tuple[int, int, int, int] | None:
    try:
        out = run("xwininfo", "-id", wid, timeout=2)
    except RuntimeError:
        return None
    g = {}
    for line in out.splitlines():
        k, _, v = line.strip().partition(":")
        g[k] = v.strip()
    try:
        return (int(g["Absolute upper-left X"]), int(g["Absolute upper-left Y"]), int(g["Width"]), int(g["Height"]))
    except (KeyError, ValueError):
        return None


def windows() -> list[dict]:
    try:
        active = int(run("xdotool", "getactivewindow", check=False).strip() or 0)
    except (RuntimeError, ValueError):
        active = 0
    res = []
    for line in run("wmctrl", "-lpGx").splitlines():
        parts = line.split(None, 9)
        if len(parts) < 9:
            continue
        wid, desk, pid, x, y, w, h, cls = parts[:8]
        wtype = _window_type(wid)
        if "DESKTOP" in wtype or "DOCK" in wtype:
            continue
        geo = _abs_geometry(wid) or (int(x), int(y), int(w), int(h))
        state = run("xprop", "-id", wid, "_NET_WM_STATE", timeout=2, check=False)
        res.append({"id": wid, "num": int(wid, 16), "desk": int(desk), "pid": int(pid), "x": geo[0], "y": geo[1],
                    "w": geo[2], "h": geo[3], "class": cls, "title": parts[9] if len(parts) > 9 else "",
                    "hidden": "HIDDEN" in state, "active": int(wid, 16) == active})
    return res


def find_window(query: str) -> dict:
    ws = windows()
    if not query:
        for w in ws:
            if w["active"]:
                return w
        raise RuntimeError("активное окно не найдено, укажи window")
    try:
        num = int(query, 0)
    except ValueError:
        num = None
    if num is not None:
        for w in ws:
            if w["num"] == num:
                return w
    q = query.casefold()
    ranked = []
    for w in ws:
        t, c = w["title"].casefold(), w["class"].casefold()
        if t == q:
            score = 0
        elif q in t or q in c:
            score = 1 if not w["hidden"] else 2
        else:
            continue
        ranked.append((score, not w["active"], w["num"], w))
    if not ranked:
        raise RuntimeError(f"окно «{query}» не найдено, вызови list_windows")
    return min(ranked, key=lambda r: r[:3])[3]


def active_class() -> str:
    for w in windows():
        if w["active"]:
            return w["class"].casefold()
    return ""


# ---------------- accessibility ----------------

def atspi(w: dict, *args: str) -> dict:
    env = dict(os.environ, ATSPI_GEOM=f'{w["x"]},{w["y"]},{w["w"]},{w["h"]}')
    try:
        p = subprocess.run([SYS_PY, "-I", str(ATSPI), args[0], str(w["pid"]), w["title"], *args[1:]],
                           capture_output=True, timeout=30, env=env)
    except subprocess.TimeoutExpired:
        raise RuntimeError("дерево доступности не ответило за 30 с (страница слишком большая?)")
    try:
        return json.loads(p.stdout.decode())
    except json.JSONDecodeError:
        raise RuntimeError(f"AT-SPI: {p.stderr.decode(errors='replace').strip()[-300:] or 'пустой ответ'}")


def load_tree(window: str, query: str = "", role: str = "") -> dict:
    w = find_window(window)
    r = atspi(w, "tree", query, role)
    if r.get("error"):
        raise RuntimeError(r["error"] + " (приложение без AT-SPI: работай по screenshot)")
    _state["tree"] = {"win": w, "items": r["items"], "total": r["total"], "window": r["window"]}
    return _state["tree"]


def format_tree(t: dict) -> str:
    lines = [f'окно «{t["window"]}», элементов {t["total"]}, показано {len(t["items"])}']
    for i, it in enumerate(t["items"], 1):
        pos = ""
        if "x" in it and it.get("w", 0) > 0:
            cx, cy = to_shot(it["x"] + it["w"] / 2, it["y"] + it["h"] / 2)
            pos = f" @{cx},{cy}"
        st = f' [{", ".join(it["states"])}]' if it.get("states") else ""
        val = f' = «{it["value"]}»' if it.get("value") else ""
        lines.append(f'{i}. {it["role"]} «{it["name"]}»{val}{st}{pos}')
    return "\n".join(lines)


def tree_item(index: int) -> tuple[dict, dict]:
    t = _state["tree"]
    if not t:
        raise RuntimeError("номера устарели после действия: вызови ui_find или screenshot(marks=True)")
    if not 1 <= index <= len(t["items"]):
        raise RuntimeError(f"нет номера {index}, есть 1..{len(t['items'])}")
    return t["items"][index - 1], t["win"]


# ================= tools: looking =================

@mcp.tool(annotations=READ)
def screenshot(grid: bool = False, marks: bool = False, monitor: int | None = None):
    """Capture the screen. The red circle is the mouse cursor. Coordinates for every other tool are
    pixels of this image. grid=True overlays a labeled 100px grid. marks=True numbers the clickable
    elements of the active window (accessibility tree) so you can ui_click(number).
    monitor: 0 = all screens, 1..n = one screen; default = the screen with the cursor."""
    _state["view"] = pick_view(monitor)
    v = view()
    info = (f'монитор {v["monitor"]} из {len(monitors()) - 1}, {v["w"]}x{v["h"]}, '
            f'снимок {round(v["w"] * v["k"])}x{round(v["h"] * v["k"])}')
    items = None
    if marks:
        try:
            t = load_tree("")
            items = t["items"]
            info += "\n" + format_tree(t)
        except RuntimeError as e:
            info += f"\nметки недоступны: {e}"
    try:
        info += f"\nактивное окно: «{find_window('')['title']}»"
    except RuntimeError:
        pass
    return [info, render(grid, items)]


@mcp.tool(annotations=READ)
def zoom(x0: int, y0: int, x1: int, y1: int):
    """Look closer at a rectangle (screenshot coordinates) at full resolution, e.g. to read small text.
    Click coordinates stay in the normal screenshot frame."""
    (ax, ay), (bx, by) = to_real(x0, y0), to_real(x1, y1)
    left, top = min(ax, bx), min(ay, by)
    img = grab(left, top, max(1, abs(bx - ax)), max(1, abs(by - ay)))
    if img.width < 700:
        f = 700 / img.width
        img = img.resize((700, round(img.height * f)), PILImage.LANCZOS)
    return [f"увеличено ({x0},{y0})-({x1},{y1})", to_image(img)]


@mcp.tool(annotations=READ)
def cursor_position() -> str:
    """Where the mouse pointer is, in screenshot coordinates."""
    x, y = to_shot(*cursor_real())
    return f"{x},{y}"


# ================= tools: mouse =================

def _click(x: int, y: int, button: str, clicks: int, modifiers: str) -> None:
    rx, ry = to_real(x, y)
    b = {"left": "1", "middle": "2", "right": "3"}.get(button)
    if b is None:
        raise RuntimeError("button: left, right или middle")
    mods = [MOD_ALIASES.get(m.lower(), m.lower()) for m in modifiers.replace("+", " ").split()]
    pressed = []
    try:
        for m in mods:
            xdo("keydown", m)
            pressed.append(m)
        xdo("mousemove", "--sync", str(rx), str(ry), "click", "--repeat", str(max(1, min(clicks, 3))), "--delay", "80", b)
    finally:
        for m in reversed(pressed):
            subprocess.run(["xdotool", "keyup", m], capture_output=True, timeout=5)


@mcp.tool(annotations=ACT)
def click(x: int, y: int, button: str = "left", clicks: int = 1, modifiers: str = "", look: bool = False):
    """Click at (x, y) in screenshot coordinates. button: left|right|middle; clicks: 1-3 (2 = double);
    modifiers like "ctrl" or "shift+ctrl". look=True returns a screenshot after the click."""
    before()
    _click(x, y, button, clicks, modifiers)
    return after(look, f"клик {button}×{clicks} в {x},{y}")


@mcp.tool(annotations=ACT)
def move_mouse(x: int, y: int, look: bool = False):
    """Move the pointer to (x, y) without clicking, e.g. to open hover menus or tooltips."""
    before()
    rx, ry = to_real(x, y)
    xdo("mousemove", "--sync", str(rx), str(ry))
    return after(look, f"курсор в {x},{y}")


@mcp.tool(annotations=ACT)
def drag(x0: int, y0: int, x1: int, y1: int, look: bool = False):
    """Drag with the left button held from (x0, y0) to (x1, y1)."""
    before()
    a, b = to_real(x0, y0), to_real(x1, y1)
    xdo("mousemove", "--sync", str(a[0]), str(a[1]), "mousedown", "1")
    try:
        for i in range(1, 13):
            xdo("mousemove", "--sync", str(a[0] + (b[0] - a[0]) * i // 12), str(a[1] + (b[1] - a[1]) * i // 12))
            time.sleep(0.02)
    finally:
        subprocess.run(["xdotool", "mouseup", "1"], capture_output=True, timeout=5)
    return after(look, f"перетащено {x0},{y0} → {x1},{y1}")


@mcp.tool(annotations=ACT)
def scroll(x: int, y: int, direction: str = "down", amount: int = 5, look: bool = False):
    """Turn the mouse wheel over (x, y). direction: up|down|left|right; amount: 1-30 ticks."""
    before()
    rx, ry = to_real(x, y)
    b = {"up": "4", "down": "5", "left": "6", "right": "7"}.get(direction)
    if b is None:
        raise RuntimeError("direction: up, down, left или right")
    xdo("mousemove", "--sync", str(rx), str(ry), "click", "--repeat", str(max(1, min(amount, 30))), "--delay", "30", b)
    return after(look, f"прокрутка {direction}×{amount} в {x},{y}")


# ================= tools: keyboard =================

def _type(text: str, enter: bool) -> None:
    saved = clip_get()
    data = text.encode()
    cls = active_class()
    if any(t in cls for t in LEGACY_TERMINALS):
        clip_set(data, selection="primary")
        xdo("key", "--clearmodifiers", "shift+Insert")
    else:
        clip_set(data)
        xdo("key", "--clearmodifiers", "ctrl+shift+v" if any(t in cls for t in TERMINALS) else "ctrl+v")
    if enter:
        time.sleep(0.15)
        xdo("key", "--clearmodifiers", "Return")
    # Electron/Chromium fetch the selection asynchronously: restore only after they had time,
    # and only if the clipboard still holds our text (the user may have copied something since).
    time.sleep(0.6)
    try:
        now = subprocess.run(["xclip", "-selection", "clipboard", "-o"], capture_output=True, timeout=2).stdout
        if now == data:  # still ours: put back what was there (or leave it empty, as it was)
            clip_set(saved[1], saved[0]) if saved and saved[1] else clip_set(b"")
    except Exception:
        pass


@mcp.tool(annotations=ACT)
def type_text(text: str, enter: bool = False, look: bool = False):
    """Type text into the focused field: any language (pasted via the clipboard, which is restored
    afterwards; terminals handled). enter=True presses Enter after. For accessible text fields
    ui_set_text is more reliable because it reads the value back."""
    before()
    _type(text, enter)
    return after(look, f"введено {len(text)} символов" + (" + Enter" if enter else ""), settle=0.1)


def _keys(combo: str) -> list[str]:
    out = []
    for k in combo.split():
        parts = [KEY_ALIASES.get(p.lower(), MOD_ALIASES.get(p.lower(), p)) for p in k.split("+")]
        out.append("+".join(parts))
    return out


@mcp.tool(annotations=ACT)
def key(combo: str, repeat: int = 1, look: bool = False):
    """Press keys (xdotool names, common aliases work): "Return", "Escape", "ctrl+l", "alt+Tab",
    "super", "ctrl+shift+t". Space-separated keys are pressed in order: "Down Down Return".
    repeat repeats the whole sequence. Unknown key names raise an error instead of being skipped."""
    before()
    keys = _keys(combo) * max(1, min(repeat, 50))
    xdo("key", "--clearmodifiers", "--delay", "60", *keys)
    return after(look, f"нажато {' '.join(_keys(combo))}" + (f" ×{repeat}" if repeat > 1 else ""))


# ================= tools: windows & apps =================

@mcp.tool(annotations=READ)
def list_windows() -> str:
    """Open windows: id, app class, title, geometry in screenshot coordinates, workspace, flags."""
    lines = []
    for w in windows():
        x, y = to_shot(w["x"], w["y"])
        k = view()["k"]
        flags = "".join([" АКТИВНО" if w["active"] else "", " свёрнуто" if w["hidden"] else "",
                         " все-столы" if w["desk"] < 0 else f" стол {w['desk']}"])
        lines.append(f'{w["id"]}  {w["class"]}  «{w["title"]}»  [{x},{y} {round(w["w"] * k)}x{round(w["h"] * k)}]{flags}')
    return "\n".join(lines) or "окон нет"


@mcp.tool(annotations=ACT)
def focus_window(window: str, look: bool = False):
    """Bring a window to the front (also un-minimizes). window: id (hex or decimal) or part of title/class."""
    before()
    w = find_window(window)
    run("wmctrl", "-ia", w["id"])
    return after(look, f"активировано «{w['title']}»", settle=0.4)


APP_DIRS = ["/usr/share/applications", "~/.local/share/applications",
            "/var/lib/flatpak/exports/share/applications", "~/.local/share/flatpak/exports/share/applications"]


def _desktop_ids(q: str) -> list[str]:
    found = []
    for d in APP_DIRS:
        d = os.path.expanduser(d)
        if os.path.isdir(d):
            found += [f[:-8] for f in os.listdir(d) if f.endswith(".desktop") and q.lower() in f.lower()]
    return sorted(set(found), key=len)


@mcp.tool(annotations=ACT)
def launch(app: str) -> str:
    """Start an app by .desktop id or part of it ("firefox", "telegram"), by command name, or open a
    URL/file with its default handler (anything with :// or starting with / or ~)."""
    guard()
    if "://" in app or app.startswith(("/", "~")):
        spawn("xdg-open", os.path.expanduser(app))
        msg = f"открыто {app}"
    else:
        ids = _desktop_ids(app)
        exact = [i for i in ids if i.lower() == app.lower() or i.lower().endswith("." + app.lower())]
        if exact or ids:
            target = (exact or ids)[0]
            spawn("gtk-launch", target)
            msg = f"запущено {target}.desktop" + (f" (ещё похожие: {', '.join(ids[1:4])})" if len(ids) > 1 and not exact else "")
        elif shutil.which(app):
            spawn(app)
            msg = f"запущена программа {app}"
        else:
            raise RuntimeError(f"приложение «{app}» не найдено ни среди .desktop, ни в PATH")
    _state["t_act"] = time.monotonic()
    return msg + "; подожди 2-3 с и сделай screenshot"


# ================= tools: accessibility =================

@mcp.tool(annotations=READ)
def ui_find(query: str = "", role: str = "", window: str = "") -> str:
    """Find clickable/typeable elements via the accessibility tree (AT-SPI). query: text in the name;
    role: e.g. "push button", "entry", "link", "menu item", "check box". Empty query+role lists the
    window's controls. window: id or title/class part, empty = active window. Numbers are valid for
    ui_click/ui_set_text until the next action. Chrome/Electron pages need accessibility enabled."""
    return format_tree(load_tree(window, query, role))


@mcp.tool(annotations=ACT)
def ui_click(index: int, look: bool = False):
    """Activate element number `index` from the last ui_find / screenshot(marks=True): uses the
    element's own accessible action, or a mouse click at its current position."""
    before()
    it, w = tree_item(index)
    if it["role"] == "password text":
        raise RuntimeError("это поле пароля: его заполняет человек")
    r = atspi(w, "act", it["path"], it["role"], it["name"])
    if r.get("error") == "stale":
        raise RuntimeError("интерфейс изменился: вызови ui_find заново")
    if r.get("error"):
        raise RuntimeError(r["error"])
    if r.get("ok"):
        return after(look, f'«{it["name"]}»: выполнено {r["action"]}')
    if r.get("w", 0) <= 0:
        raise RuntimeError("у элемента нет ни действия, ни видимой области")
    xdo("mousemove", "--sync", str(r["x"] + r["w"] // 2), str(r["y"] + r["h"] // 2), "click", "1")
    return after(look, f'«{it["name"]}»: клик мышью')


@mcp.tool(annotations=ACT)
def ui_set_text(index: int, text: str, look: bool = False):
    """Replace the text of field number `index` (from ui_find) through AT-SPI and read it back.
    Works with any language and never touches the clipboard. Refuses password fields."""
    before()
    it, w = tree_item(index)
    r = atspi(w, "set", it["path"], it["role"], it["name"], text)
    if r.get("error") == "stale":
        raise RuntimeError("интерфейс изменился: вызови ui_find заново")
    if r.get("error") == "password":
        raise RuntimeError("это поле пароля: его заполняет человек")
    if r.get("error"):
        raise RuntimeError(r["error"] + "; попробуй ui_click по полю и type_text")
    note = "значение совпало" if r.get("match") else f'ВНИМАНИЕ: в поле «{r.get("value", "")[:120]}»'
    return after(look, f'поле «{it["name"]}» заполнено, {note}')


@mcp.tool(annotations=READ)
def read_text(window: str = "") -> str:
    """Read the visible text of a window through the accessibility tree (fast, no screenshot)."""
    w = find_window(window)
    r = atspi(w, "text")
    if r.get("error"):
        raise RuntimeError(r["error"])
    return f'«{r["window"]}»:\n{r["text"] or "(текста не видно, используй screenshot)"}'


# ================= tools: control =================

BATCHABLE = {"click": click, "move_mouse": move_mouse, "drag": drag, "scroll": scroll, "type_text": type_text,
             "key": key, "focus_window": focus_window, "ui_click": ui_click, "ui_set_text": ui_set_text}


@mcp.tool(annotations=ACT)
def batch(actions: list[dict], look: bool = True):
    """Run several actions in one call, stopping at the first error or human takeover.
    actions: [{"tool": "click", "x": 10, "y": 20}, {"tool": "wait", "seconds": 0.5},
    {"tool": "type_text", "text": "привет", "enter": true}]. Allowed tools: click, move_mouse, drag,
    scroll, type_text, key, focus_window, ui_click, ui_set_text, wait. Use only for steps whose
    outcome you are sure of; returns a screenshot at the end when look=True."""
    log = []
    for n, a in enumerate(actions[:50], 1):
        a = dict(a)
        name = a.pop("tool", None)
        try:
            if name == "wait":
                time.sleep(max(0.0, min(float(a.get("seconds", 1)), 10.0)))
                log.append(f"{n}. wait {a.get('seconds', 1)} с")
                continue
            fn = BATCHABLE.get(name)
            if fn is None:
                raise RuntimeError(f"нельзя в batch: {name}")
            a.pop("look", None)
            log.append(f"{n}. {fn(**a)}")
        except Exception as e:
            log.append(f"{n}. ОШИБКА в {name}: {e}. Остальные шаги пропущены.")
            break
    text = "\n".join(log)
    return [text, render()] if look else text


@mcp.tool(annotations=READ)
def wait(seconds: float = 1.0) -> str:
    """Wait for the UI to settle (max 30 s)."""
    time.sleep(max(0.0, min(seconds, 30.0)))
    return f"подождал {seconds} с"


@mcp.tool(annotations=ACT)
def resume() -> str:
    """Lift the pause after the human took over. Call only after the human agreed."""
    _state["paused"] = False
    _state["t_act"] = None
    return "продолжаю"


@mcp.tool(annotations=READ)
def doctor() -> str:
    """Check that everything the server needs is installed and working."""
    rows = []
    rows.append(("сеанс X11", os.environ.get("XDG_SESSION_TYPE", "?") != "wayland" and bool(os.environ.get("DISPLAY")),
                 f'DISPLAY={os.environ.get("DISPLAY")}, XDG_SESSION_TYPE={os.environ.get("XDG_SESSION_TYPE")}'))
    for tool in ("xdotool", "xclip", "wmctrl", "xprop", "xwininfo", "gtk-launch", "xdg-open"):
        rows.append((tool, shutil.which(tool) is not None, shutil.which(tool) or "не установлен"))
    rows.append(("детектор человека (libXss)", _idle is not None, "работает" if _idle else "нет libXss: пауза при вмешательстве не сработает"))
    try:
        p = subprocess.run([SYS_PY, "-I", "-c", "import pyatspi"], capture_output=True, timeout=10)
        rows.append(("pyatspi", p.returncode == 0, SYS_PY if p.returncode == 0 else "sudo apt install python3-pyatspi"))
    except Exception as e:
        rows.append(("pyatspi", False, str(e)))
    try:
        v = pick_view(None)
        rows.append(("снимок экрана", True, f'{len(monitors()) - 1} монитор(а), {v["w"]}x{v["h"]}'))
    except Exception as e:
        rows.append(("снимок экрана", False, str(e)))
    return "\n".join(f'{"✓" if ok else "✗"} {name}: {detail}' for name, ok, detail in rows)


if __name__ == "__main__":
    mcp.run()
