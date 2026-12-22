"""desktop-control: MCP server that lets Claude see and drive the X11 desktop.

Coordinates in every tool are in SCREENSHOT pixels (the image `screenshot` returns);
the server maps them to real screen pixels. Moving the mouse yourself pauses the agent
until `resume` is called.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import mss
from mcp.server.fastmcp import FastMCP, Image
from PIL import Image as PILImage, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
ATSPI = HERE / "atspi.py"
SHOT_WIDTH = int(os.environ.get("DESKTOP_SHOT_WIDTH", "1366"))  # downscale target
TAKEOVER_PX = 25  # cursor moved this far from where we left it = the user took over
TERMINALS = ("terminal", "kitty", "alacritty", "xterm", "konsole", "tilix", "terminator", "wezterm", "foot", "urxvt")

mcp = FastMCP(
    "desktop",
    instructions=(
        "Control the user's Linux (X11) desktop. Start with `screenshot`; all x/y you pass are in the "
        "pixels of the latest screenshot. Prefer `ui_find` + `ui_click` (accessibility tree) for buttons "
        "and fields, use pixel clicks when an app exposes no tree. Use `zoom` to read small text. "
        "If a tool says the user took over, stop and ask before calling `resume`. "
        "Never type passwords, card numbers or one-time codes, and never solve CAPTCHAs."
    ),
)

_state: dict = {"last_pos": None, "paused": False, "tree": None}


# ---------- helpers ----------

def run(*cmd: str, stdin: str | None = None, timeout: float = 15) -> str:
    p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"{cmd[0]}: {(p.stderr or p.stdout).strip()[:300]}")
    return p.stdout


def screen_size() -> tuple[int, int]:
    with mss.mss() as s:
        m = s.monitors[0]  # all monitors together
        return m["width"], m["height"]


def scale() -> float:
    w, _ = screen_size()
    return min(1.0, SHOT_WIDTH / w)


def to_real(x: float, y: float) -> tuple[int, int]:
    k = scale()
    return round(x / k), round(y / k)


def to_shot(x: float, y: float) -> tuple[int, int]:
    k = scale()
    return round(x * k), round(y * k)


def cursor_real() -> tuple[int, int]:
    out = run("xdotool", "getmouselocation", "--shell")
    vals = dict(line.split("=", 1) for line in out.split() if "=" in line)
    return int(vals["X"]), int(vals["Y"])


def guard() -> None:
    """Refuse to act if the user moved the mouse since our last action."""
    if _state["paused"]:
        raise RuntimeError("Пауза: пользователь взял управление. Спроси его и вызови resume.")
    last = _state["last_pos"]
    if last is not None:
        x, y = cursor_real()
        if abs(x - last[0]) > TAKEOVER_PX or abs(y - last[1]) > TAKEOVER_PX:
            _state["paused"] = True
            raise RuntimeError("Пользователь двигал мышь, агент на паузе. Спроси его и вызови resume.")


def remember() -> None:
    _state["last_pos"] = cursor_real()


def grab(region: tuple[int, int, int, int] | None = None) -> PILImage.Image:
    with mss.mss() as s:
        m = s.monitors[0]
        box = {"left": m["left"], "top": m["top"], "width": m["width"], "height": m["height"]}
        if region:
            x0, y0, x1, y1 = region
            box = {"left": x0, "top": y0, "width": max(1, x1 - x0), "height": max(1, y1 - y0)}
        raw = s.grab(box)
        return PILImage.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def font(size: int):
    for f in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",):
        if os.path.exists(f):
            return ImageFont.truetype(f, size)
    return ImageFont.load_default()


def draw_cursor(img: PILImage.Image, x: int, y: int) -> None:
    d = ImageDraw.Draw(img)
    d.ellipse((x - 9, y - 9, x + 9, y + 9), outline=(255, 0, 80), width=2)
    d.line((x - 14, y, x + 14, y), fill=(255, 0, 80), width=1)
    d.line((x, y - 14, x, y + 14), fill=(255, 0, 80), width=1)


def draw_grid(img: PILImage.Image, step: int = 100) -> None:
    d = ImageDraw.Draw(img, "RGBA")
    f = font(11)
    w, h = img.size
    for x in range(step, w, step):
        d.line((x, 0, x, h), fill=(0, 200, 255, 90))
        d.text((x + 2, 2), str(x), fill=(0, 120, 255, 255), font=f)
    for y in range(step, h, step):
        d.line((0, y, w, y), fill=(0, 200, 255, 90))
        d.text((2, y + 2), str(y), fill=(0, 120, 255, 255), font=f)


def to_image(img: PILImage.Image) -> Image:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return Image(data=buf.getvalue(), format="jpeg")


def active_window() -> tuple[str, str]:
    try:
        wid = run("xdotool", "getactivewindow").strip()
        name = run("xdotool", "getwindowname", wid).strip()
        cls = run("xprop", "-id", wid, "WM_CLASS").split("=", 1)[-1].strip().lower()
        return name, cls
    except Exception:
        return "", ""


def windows() -> list[dict]:
    out = run("wmctrl", "-lpGx")
    res = []
    for line in out.splitlines():
        parts = line.split(None, 9)
        if len(parts) < 9:
            continue
        wid, desk, pid, x, y, w, h, cls = parts[:8]
        title = parts[9] if len(parts) > 9 else ""
        if desk == "-1":
            continue  # panels, desktop
        res.append({"id": wid, "pid": int(pid), "x": int(x), "y": int(y), "w": int(w), "h": int(h), "class": cls, "title": title})
    return res


def find_window(query: str) -> dict:
    ws = windows()
    if not query:
        wid = int(run("xdotool", "getactivewindow").strip())
        for w in ws:
            if int(w["id"], 16) == wid:
                return w
        raise RuntimeError("активное окно не найдено")
    q = query.casefold()
    for w in ws:
        if w["id"].casefold() == q or q in w["title"].casefold() or q in w["class"].casefold():
            return w
    raise RuntimeError(f"окно «{query}» не найдено, вызови list_windows")


def atspi(*args: str) -> dict:
    out = run("/usr/bin/python3", "-I", str(ATSPI), *args, timeout=30)
    return json.loads(out)


def after(look: bool, msg: str):
    """Return a text result, plus a fresh screenshot when asked."""
    remember()
    if not look:
        return msg
    time.sleep(0.4)
    return [msg, _shot(grid=False)]


def _shot(grid: bool) -> Image:
    img = grab()
    cx, cy = cursor_real()
    k = scale()
    if k < 1:
        img = img.resize((round(img.width * k), round(img.height * k)), PILImage.LANCZOS)
    draw_cursor(img, round(cx * k), round(cy * k))
    if grid:
        draw_grid(img)
    return to_image(img)


# ---------- seeing ----------

@mcp.tool()
def screenshot(grid: bool = False):
    """Capture the whole screen. Coordinates for other tools are in this image's pixels.
    The red circle is the mouse cursor. grid=True overlays a labeled 100px grid for precise aiming."""
    w, h = screen_size()
    k = scale()
    name, _ = active_window()
    info = f"экран {w}x{h}, снимок {round(w*k)}x{round(h*k)}; активное окно: «{name}»"
    return [info, _shot(grid)]


@mcp.tool()
def zoom(x0: int, y0: int, x1: int, y1: int):
    """Look closer at a rectangle (screenshot coordinates) at full resolution, to read small text.
    Coordinates for clicks stay in the normal screenshot frame."""
    rx0, ry0 = to_real(x0, y0)
    rx1, ry1 = to_real(x1, y1)
    img = grab((rx0, ry0, rx1, ry1))
    if img.width < 600:
        f = 600 / img.width
        img = img.resize((600, round(img.height * f)), PILImage.LANCZOS)
    return [f"увеличено ({x0},{y0})-({x1},{y1})", to_image(img)]


@mcp.tool()
def cursor_position() -> str:
    """Where the mouse is now, in screenshot coordinates."""
    x, y = to_shot(*cursor_real())
    return f"{x},{y}"


# ---------- mouse ----------

@mcp.tool()
def click(x: int, y: int, button: str = "left", clicks: int = 1, modifiers: str = "", look: bool = False):
    """Click at (x, y) in screenshot coordinates. button: left|right|middle. clicks: 1-3.
    modifiers like "ctrl" or "shift+ctrl". look=True returns a screenshot after the click."""
    guard()
    rx, ry = to_real(x, y)
    b = {"left": "1", "middle": "2", "right": "3"}[button]
    mods = [m for m in modifiers.replace("+", " ").split() if m]
    for m in mods:
        run("xdotool", "keydown", m)
    try:
        run("xdotool", "mousemove", "--sync", str(rx), str(ry), "click", "--repeat", str(max(1, min(clicks, 3))), "--delay", "80", b)
    finally:
        for m in reversed(mods):
            run("xdotool", "keyup", m)
    return after(look, f"клик {button}×{clicks} в {x},{y}")


@mcp.tool()
def move_mouse(x: int, y: int, look: bool = False):
    """Move the pointer to (x, y) without clicking, e.g. to open hover menus or tooltips."""
    guard()
    rx, ry = to_real(x, y)
    run("xdotool", "mousemove", "--sync", str(rx), str(ry))
    return after(look, f"курсор в {x},{y}")


@mcp.tool()
def drag(x0: int, y0: int, x1: int, y1: int, look: bool = False):
    """Drag with the left button from (x0, y0) to (x1, y1)."""
    guard()
    a, b = to_real(x0, y0), to_real(x1, y1)
    run("xdotool", "mousemove", "--sync", str(a[0]), str(a[1]), "mousedown", "1")
    try:
        steps = 12
        for i in range(1, steps + 1):
            x = a[0] + (b[0] - a[0]) * i // steps
            y = a[1] + (b[1] - a[1]) * i // steps
            run("xdotool", "mousemove", "--sync", str(x), str(y))
            time.sleep(0.02)
    finally:
        run("xdotool", "mouseup", "1")
    return after(look, f"перетащено {x0},{y0} → {x1},{y1}")


@mcp.tool()
def scroll(x: int, y: int, direction: str = "down", amount: int = 5, look: bool = False):
    """Turn the mouse wheel over (x, y). direction: up|down|left|right. amount: wheel ticks (1-30)."""
    guard()
    rx, ry = to_real(x, y)
    b = {"up": "4", "down": "5", "left": "6", "right": "7"}[direction]
    run("xdotool", "mousemove", "--sync", str(rx), str(ry), "click", "--repeat", str(max(1, min(amount, 30))), "--delay", "30", b)
    _state["tree"] = None
    return after(look, f"прокрутка {direction}×{amount} в {x},{y}")


# ---------- keyboard ----------

@mcp.tool()
def type_text(text: str, enter: bool = False, look: bool = False):
    """Type text into the focused field (any language: pasted through the clipboard, which is restored after).
    enter=True presses Enter afterwards."""
    guard()
    try:
        old = run("xclip", "-selection", "clipboard", "-o", timeout=2)
    except Exception:
        old = None
    run("xclip", "-selection", "clipboard", stdin=text)
    _, cls = active_window()
    combo = "ctrl+shift+v" if any(t in cls for t in TERMINALS) else "ctrl+v"
    run("xdotool", "key", "--clearmodifiers", combo)
    time.sleep(0.15)
    if enter:
        run("xdotool", "key", "--clearmodifiers", "Return")
    if old is not None:
        time.sleep(0.2)
        subprocess.run(["xclip", "-selection", "clipboard"], input=old, text=True, timeout=5)
    return after(look, f"введено {len(text)} символов" + (" + Enter" if enter else ""))


@mcp.tool()
def key(combo: str, repeat: int = 1, look: bool = False):
    """Press keys, xdotool names: "Return", "Escape", "ctrl+l", "alt+Tab", "super", "Down Down Return".
    Space-separated keys are pressed in sequence."""
    guard()
    run("xdotool", "key", "--clearmodifiers", "--delay", "60", *(combo.split() * max(1, min(repeat, 50))))
    _state["tree"] = None
    return after(look, f"нажато {combo}" + (f" ×{repeat}" if repeat > 1 else ""))


# ---------- windows & apps ----------

@mcp.tool()
def list_windows() -> str:
    """List open windows: id, app class, title, geometry (screenshot coordinates)."""
    lines = []
    for w in windows():
        x, y = to_shot(w["x"], w["y"])
        ww, hh = to_shot(w["w"], w["h"])
        lines.append(f'{w["id"]}  {w["class"]}  «{w["title"]}»  [{x},{y} {ww}x{hh}]')
    return "\n".join(lines) or "окон нет"


@mcp.tool()
def focus_window(window: str, look: bool = False):
    """Bring a window to front. window: id from list_windows, or part of its title or class."""
    guard()
    w = find_window(window)
    run("wmctrl", "-ia", w["id"])
    time.sleep(0.3)
    return after(look, f"активировано «{w['title']}»")


@mcp.tool()
def launch(app: str) -> str:
    """Start an application by .desktop id (e.g. "org.telegram.desktop", "firefox") or command name,
    or open a URL/file with the default handler (anything with :// or a path)."""
    if "://" in app or app.startswith(("/", "~")):
        subprocess.Popen(["xdg-open", os.path.expanduser(app)], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return f"открыто {app}"
    if shutil.which("gtk-launch") and subprocess.run(["gtk-launch", app], capture_output=True, timeout=10).returncode == 0:
        return f"запущено {app}.desktop; подожди 2-3 с и сделай screenshot"
    if shutil.which(app):
        subprocess.Popen([app], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return f"запущена программа {app}; подожди 2-3 с и сделай screenshot"
    found = run("bash", "-c", f"ls /usr/share/applications ~/.local/share/applications /var/lib/flatpak/exports/share/applications 2>/dev/null | grep -i -- {json.dumps(app)} | head -5")
    raise RuntimeError(f"не найдено «{app}». Похожие .desktop: {found.strip() or 'нет'}")


# ---------- accessibility tree ----------

@mcp.tool()
def ui_find(query: str = "", role: str = "", window: str = "") -> str:
    """Find clickable/typeable elements in a window via the accessibility tree (AT-SPI).
    query: text in the element name; role: e.g. "push button", "entry", "link", "menu item".
    Empty query+role lists the window's controls. window: title/class/id, empty = active.
    Results are numbered for ui_click; coordinates are screenshot pixels."""
    w = find_window(window)
    r = atspi("tree", str(w["pid"]), w["title"], query, role)
    if r.get("error"):
        raise RuntimeError(r["error"] + " (приложение может не поддерживать AT-SPI: используй screenshot и click)")
    items = r["items"]
    _state["tree"] = {"win": w, "items": items}
    lines = [f'окно «{r["window"]}», найдено {r["total"]}, показано {len(items)}']
    for i, it in enumerate(items, 1):
        pos = ""
        if "x" in it:
            cx, cy = to_shot(it["x"] + it["w"] / 2, it["y"] + it["h"] / 2)
            pos = f" @{cx},{cy}"
        st = f' [{", ".join(it["states"])}]' if it.get("states") else ""
        val = f' = «{it["value"]}»' if it.get("value") else ""
        lines.append(f'{i}. {it["role"]} «{it["name"]}»{val}{st}{pos}')
    return "\n".join(lines)


@mcp.tool()
def ui_click(index: int, look: bool = False):
    """Activate element number `index` from the last ui_find (its own accessible action, or a mouse click at its center)."""
    guard()
    t = _state["tree"]
    if not t or not 1 <= index <= len(t["items"]):
        raise RuntimeError("нет такого номера, сначала вызови ui_find")
    it, w = t["items"][index - 1], t["win"]
    if it["role"] == "password text":
        raise RuntimeError("это поле пароля: пароль вводит пользователь сам")
    r = atspi("act", str(w["pid"]), w["title"], it["path"], it["role"], it["name"])
    if r.get("error") == "stale":
        raise RuntimeError("интерфейс изменился, вызови ui_find заново")
    _state["tree"] = None
    if r.get("ok"):
        return after(look, f'«{it["name"]}»: выполнено {r["action"]}')
    if it.get("w", 0) <= 0:
        raise RuntimeError("у элемента нет ни действия, ни координат")
    cx, cy = it["x"] + it["w"] // 2, it["y"] + it["h"] // 2
    run("xdotool", "mousemove", "--sync", str(cx), str(cy), "click", "1")
    return after(look, f'«{it["name"]}»: клик мышью')


@mcp.tool()
def read_text(window: str = "") -> str:
    """Read the visible text of a window through the accessibility tree (fast, no screenshot)."""
    w = find_window(window)
    r = atspi("text", str(w["pid"]), w["title"])
    if r.get("error"):
        raise RuntimeError(r["error"])
    return f'«{r["window"]}»:\n{r["text"] or "(текста не видно, используй screenshot)"}'


# ---------- control ----------

@mcp.tool()
def wait(seconds: float = 1.0) -> str:
    """Wait for the UI to settle (max 30 s)."""
    time.sleep(max(0.0, min(seconds, 30.0)))
    return f"подождал {seconds} с"


@mcp.tool()
def resume() -> str:
    """Lift the pause after the user took over the mouse. Call only after the user agreed."""
    _state["paused"] = False
    remember()
    return "продолжаю"


if __name__ == "__main__":
    mcp.run()
