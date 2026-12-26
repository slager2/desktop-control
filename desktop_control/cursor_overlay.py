"""The agent's cursor: a helper process that draws where the agent points and what it is doing.

Run by agent_cursor.py under the system Python (GTK 3, pycairo; on Wayland also gtk-layer-shell):
`python3 -I cursor_overlay.py`. One transparent surface per monitor, above everything, with an empty input
region: every click and key goes through it. The first stdin line is the configuration, then one JSON object
per line: move, click, state, hide, show, marker, exclude, quit. Only hide, marker and exclude are answered.

hide answers when the compositor has taken an EMPTY frame. GTK's first tick comes before painting, so one
tick is not enough; at the second one the empty frame has been sent and the compositor asked for the next.

The top half (settings of the drawing, states, motion) needs no GTK and is unit-tested.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time

WATCH = 20.0       # s after the last tool call the agent counts as thinking (WATCH_SECONDS of the server)
ERROR_SHOWN = 2.0
DONE_SHOWN = 1.5
GLIDE = 0.18       # s of flight between two points
RING = 0.45        # s of the click ring
TRAIL = 0.35       # s a trail point lives

# On a 32x32 field with the tip at 0,0: outline, light facet, dark facet, centre of the badge.
SHAPES = {
    "shard": ("M0 0L25 11L14.5 14.5L11 25Z", "M0 0L25 11L14.5 14.5Z", "M0 0L14.5 14.5L11 25Z", (25, 25)),
    "fin": ("M0 0Q18 2 27 15Q17 12 13 15Q10 19 12 28Q1 17 0 0Z", "M0 0Q18 2 27 15Q17 12 13 15Z",
            "M0 0L13 15Q10 19 12 28Q1 17 0 0Z", (26, 27)),
    "notch": ("M0 0L22 8L17 13L24 20L20 24L13 17L8 22Z", "M0 0L22 8L17 13L24 20L22 22Z",
              "M0 0L22 22L20 24L13 17L8 22Z", (31, 29)),
}
MARKER = ((255, 0, 200), (0, 230, 60), (20, 60, 255), (255, 220, 0))  # quarters: no desktop looks like this
MARKER_SIZE = 32
KWIN_SCRIPT = "desktop-control-agent-cursor"


def parse_path(d: str) -> list[tuple]:
    """SVG path data with M, L, Q and Z (absolute) as a list of operations."""
    ops = []
    for cmd, args in re.findall(r"([MLQZ])([^MLQZ]*)", d):
        n = [float(x) for x in re.findall(r"-?[\d.]+", args)]
        size = {"M": 2, "L": 2, "Q": 4, "Z": 0}[cmd]
        ops += [(cmd, *n[i:i + size]) for i in range(0, len(n), size)] if size else [(cmd,)]
    return ops


class States:
    """What the server said (work, idle, pause, error, done) -> what is shown at a moment. Nothing is
    invented: idle turns from thinking into waiting by the clock alone."""

    def __init__(self):
        self.said, self.since, self.ended = "idle", None, False

    def set(self, state: str, t: float) -> None:
        if not self.ended:
            self.said, self.since, self.ended = state, t, state == "done"

    def at(self, t: float) -> str:
        age = math.inf if self.since is None else t - self.since
        if self.said == "error" and age < ERROR_SHOWN:
            return "error"
        if self.said in ("idle", "error"):
            return "think" if age < WATCH else "wait"
        return self.said


class Motion:
    """Where the tip is at a moment. hide() ends every animation; show() starts a new flight over what
    happened while nothing could be seen, so the human still sees where the agent went and clicked."""

    def __init__(self):
        self.src = self.dst = None
        self.t0 = self.clicked = -math.inf
        self.visible, self.seen, self.unseen_click = True, None, False
        self.points: list[tuple[float, tuple[float, float]]] = []

    def at(self, t: float):
        if self.dst is None:
            return None
        k = min(1.0, max(0.0, (t - self.t0) / GLIDE))
        k = 1 - (1 - k) ** 3
        return tuple(a if a == b else a + (b - a) * k if k < 1 else b for a, b in zip(self.src, self.dst))

    def move(self, x: float, y: float, t: float) -> None:
        if (x, y) == self.dst:
            return
        self.src = self.at(t) if self.visible and self.dst else (x, y)
        self.dst, self.t0 = (x, y), t if self.src != (x, y) else -math.inf

    def click(self, t: float) -> None:
        if self.visible:
            self.clicked = max(t, self.t0 + GLIDE)
        else:
            self.unseen_click = True

    def hide(self, t: float) -> None:
        if not self.visible:
            return
        self.seen, self.unseen_click = self.at(t), t < self.clicked + RING / 3 and self.clicked > 0
        self.visible, self.t0, self.clicked, self.points = False, -math.inf, -math.inf, []

    def show(self, t: float) -> None:
        if self.visible:
            return
        self.visible = True
        if self.dst is not None and self.seen not in (None, self.dst):
            self.src, self.t0 = self.seen, t
        if self.unseen_click:
            self.click(t)
        self.unseen_click = False

    def sample(self, t: float) -> None:
        """Remember a trail point (called for every drawn frame)."""
        if t < self.t0 + GLIDE:
            self.points.append((t, self.at(t)))
        self.points = self.trail(t)

    def trail(self, t: float) -> list:
        return [p for p in self.points if t - p[0] < TRAIL]

    def ring(self, t: float) -> float | None:
        """0..1 while the click ring grows."""
        k = (t - self.clicked) / RING
        return k if 0 <= k < 1 else None

    def busy(self, t: float) -> bool:
        return self.visible and (t < self.t0 + GLIDE or t < self.clicked + RING or bool(self.trail(t)))


# ---------------- drawing (cairo) ----------------

def rgb(color: str) -> tuple[float, float, float]:
    return tuple(int(color[i:i + 2], 16) / 255 for i in (1, 3, 5))


def mix(c, other, k):
    return tuple(a * (1 - k) + b * k for a, b in zip(c, other))


def trace(cr, d: str) -> None:
    for op in parse_path(d):
        if op[0] == "M":
            cr.move_to(*op[1:])
        elif op[0] == "L":
            cr.line_to(*op[1:])
        elif op[0] == "Q":
            (x0, y0), (qx, qy, x, y) = cr.get_current_point(), op[1:]
            cr.curve_to(x0 + (qx - x0) * 2 / 3, y0 + (qy - y0) * 2 / 3, x + (qx - x) * 2 / 3, y + (qy - y) * 2 / 3, x, y)
        else:
            cr.close_path()


class Painter:
    """Draws one frame at (0,0) = the tip. Used by the windows and by the preview alike."""

    def __init__(self, conf: dict):
        self.c = conf
        self.k = conf["size"] / 32
        self.color = rgb(conf["color"])
        self.shape = SHAPES[conf["shape"]]
        self._label = None

    def label(self, cr):
        """(layout, plate width, plate height), measured by Pango: letters differ in width."""
        import gi
        gi.require_version("Pango", "1.0")
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import Pango, PangoCairo
        if self._label is None:
            lay = PangoCairo.create_layout(cr)
            lay.set_font_description(Pango.FontDescription(f"Sans Bold {max(9, round(11 * self.k))}px"))
            lay.set_text(self.c["label"], -1)
            w, h = lay.get_pixel_size()
            self._label = (lay, w + 14 * self.k, h + 6 * self.k)
        return self._label

    def extent(self, cr) -> tuple[float, float, float, float]:
        """x0, y0, x1, y1 around the tip that a still cursor may touch."""
        x1 = y1 = 42 * self.k
        if self.c["label"]:
            _, w, h = self.label(cr)
            x1, y1 = max(x1, 38 * self.k + w), max(y1, 25 * self.k + h)
        m = max(6 * self.k, 14 * self.k * (self.c["glow"] > 0), 30 * self.k)  # 30: the ring
        return -m, -m, x1 + 8, y1 + 8

    def trail(self, cr, points, now) -> None:
        """points: (time, (x, y)) in the coordinates of cr."""
        k = self.c["trail"] / 100
        for (t, a), (_, b) in zip(points, points[1:]):
            life = 1 - (now - t) / TRAIL
            cr.set_source_rgba(*self.color, max(0.0, 0.75 * k * life))
            cr.set_line_width(max(1.0, 9 * self.k * k * life))
            cr.set_line_cap(0)  # butt: round ends of translucent pieces overlap into beads
            cr.move_to(*a)
            cr.line_to(*b)
            cr.stroke()

    def ring(self, cr, k: float) -> None:
        r = (5 + 21 * k) * self.k
        for width, color, alpha in ((5, (0, 0, 0), 0.35), (2.5, mix(self.color, (1, 1, 1), 0.25), 1)):
            cr.set_source_rgba(*color, alpha * (1 - k))
            cr.set_line_width(width * self.k)
            cr.arc(0, 0, r, 0, math.tau)
            cr.stroke()

    def cursor(self, cr, state: str, phase: float, room: float = math.inf) -> None:
        """phase: seconds, turns the badge. room: how far right of the tip the monitor reaches."""
        import cairo
        color = mix(self.color, (0.5, 0.53, 0.56), 0.65) if state == "pause" else self.color
        outline, light, dark, badge = self.shape
        cr.save()
        cr.scale(self.k, self.k)
        if self.c["glow"]:
            g = cairo.RadialGradient(11, 11, 2, 11, 11, 25)
            g.add_color_stop_rgba(0, *color, 0.9 * self.c["glow"] / 100)
            g.add_color_stop_rgba(1, *color, 0)
            cr.set_source(g)
            cr.arc(11, 11, 25, 0, math.tau)
            cr.fill()
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for width, paint in ((5, (0, 0, 0, 0.55)), (3, (1, 1, 1, 1))):
            trace(cr, outline)
            cr.set_source_rgba(*paint)
            cr.set_line_width(width)
            cr.stroke()
        for d, c in ((outline, color), (light, mix(color, (1, 1, 1), 0.22)), (dark, mix(color, (0, 0, 0), 0.24))):
            trace(cr, d)
            cr.set_source_rgb(*c)
            cr.fill()
        cr.save()
        cr.translate(*badge)
        self.badge(cr, state, phase, color)
        cr.restore()
        cr.restore()
        if self.c["label"]:
            self.plate(cr, badge, color, room)

    def badge(self, cr, state, phase, color) -> None:
        import cairo
        bad = state == "error"
        cr.arc(0, 0, 7.2, 0, math.tau)
        cr.set_source_rgba(0, 0, 0, 0.55)
        cr.fill()
        cr.arc(0, 0, 6.4, 0, math.tau)
        cr.set_source_rgb(*((0.88, 0.16, 0.2) if bad else (0.09, 0.11, 0.13)))
        cr.fill_preserve()
        cr.set_source_rgba(*((1, 1, 1) if bad else color), 0.8)  # a rim: the dark disc on a dark screen
        cr.set_line_width(0.9)
        cr.stroke()
        cr.set_source_rgb(*((1, 1, 1) if bad or state in ("pause", "done") else mix(color, (1, 1, 1), 0.35)))
        cr.set_line_width(1.7)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        if state == "work":
            a = phase * math.tau * 1.1
            cr.arc(0, 0, 3.7, a, a + 4.2)
            cr.stroke()
        elif state == "think":
            for i in range(3):
                a = phase * math.tau * 0.45 + i * math.tau / 3
                cr.arc(3.1 * math.cos(a), 3.1 * math.sin(a), 1.25, 0, math.tau)
                cr.fill()
        elif state == "wait":
            cr.arc(0, 0, 1.8, 0, math.tau)
            cr.fill()
        elif state == "pause":
            for x in (-1.7, 1.7):
                cr.move_to(x, -2.5)
                cr.line_to(x, 2.5)
                cr.stroke()
        elif state == "error":
            cr.move_to(0, -3.4)
            cr.line_to(0, 0.7)
            cr.stroke()
            cr.arc(0, 3.3, 1.05, 0, math.tau)
            cr.fill()
        elif state == "done":
            cr.move_to(-3, 0.2)
            cr.line_to(-0.8, 2.5)
            cr.line_to(3.2, -2.3)
            cr.stroke()

    def plate(self, cr, badge, color, room) -> None:
        import gi
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import PangoCairo
        lay, w, h = self.label(cr)
        x, y = (badge[0] + 10) * self.k, badge[1] * self.k - h / 2
        if x + w + 2 > room:  # at the right edge: under the cursor, shifted left as far as needed
            x, y = room - w - 2, (badge[1] + 10) * self.k
        r = h / 2
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, math.pi / 2)
        cr.arc(x + r, y + r, r, math.pi / 2, 3 * math.pi / 2)
        cr.close_path()
        cr.set_source_rgba(0.09, 0.11, 0.13, 0.92)
        cr.fill_preserve()
        cr.set_source_rgb(*color)
        cr.set_line_width(1.5)
        cr.stroke()
        _, th = lay.get_pixel_size()
        cr.move_to(x + 7 * self.k, y + (h - th) / 2)
        cr.set_source_rgb(1, 1, 1)
        PangoCairo.show_layout(cr, lay)


# ---------------- the process ----------------

def missing(wayland: bool) -> str:
    """What the system Python lacks, as a readable text; "" when all is there."""
    lack = []
    try:
        import gi
    except ImportError:
        return "python3-gi, python3-gi-cairo, GTK 3" + (", gtk-layer-shell (gir1.2-gtklayershell-0.1)" if wayland else "")
    try:
        gi.require_foreign("cairo")
    except (ImportError, AttributeError):
        lack.append("python3-gi-cairo")
    for name, ver, package in (("Gdk", "3.0", "GTK 3 (gir1.2-gtk-3.0)"), ("Gtk", "3.0", "GTK 3 (gir1.2-gtk-3.0)"),
                               ("PangoCairo", "1.0", "Pango (gir1.2-pango-1.0)"),
                               *([("GtkLayerShell", "0.1", "gtk-layer-shell (gir1.2-gtklayershell-0.1)")] if wayland else [])):
        try:
            gi.require_version(name, ver)
        except ValueError:
            lack.append(package)
    return ", ".join(dict.fromkeys(lack))


def say(**kw) -> None:
    try:
        print(json.dumps(kw), flush=True)
    except OSError:
        pass  # the server is gone: stdin will say so too


def main() -> None:
    wayland = bool(os.environ.get("WAYLAND_DISPLAY")) and os.environ.get("GDK_BACKEND") != "x11"
    lack = missing(wayland)
    if "--check" in sys.argv:
        print(lack)
        return
    if lack:
        say(error=f"needs {lack}", fatal=True)
        return
    import cairo
    from gi.repository import Gdk, Gio, GLib, Gtk
    if wayland:
        from gi.repository import GtkLayerShell as Layer
    line = sys.stdin.buffer.raw.readline() if hasattr(sys.stdin.buffer, "raw") else sys.stdin.buffer.readline()
    if not line:
        return
    paint = Painter(json.loads(line))
    if not Gtk.init_check()[0]:
        say(error="cannot open the display", fatal=True)
        return
    if wayland and not Layer.is_supported():
        say(error="the compositor has no layer-shell protocol", fatal=True)
        return
    display = Gdk.Display.get_default()
    if not wayland and not display.get_default_screen().is_composited():
        say(error="X11 without a compositing window manager cannot show a transparent cursor", fatal=True)
        return

    now = time.monotonic
    states, motion = States(), Motion()
    windows: list = []
    marker: list = [None]
    timer: list = [0, 0]  # source id, period
    kwin: list = [None]
    greeted: list = []  # "ready" is said once, with the first painted frame

    class Surface:
        def __init__(self, monitor):
            g = monitor.get_geometry()
            self.x, self.y, self.w, self.h = g.x, g.y, g.width, g.height
            self.drawn = None  # what the last painted frame touched
            self.win = win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL if wayland else Gtk.WindowType.POPUP)
            win.set_title("desktop-control agent cursor")
            win.set_app_paintable(True)
            win.set_accept_focus(False)
            win.set_visual(win.get_screen().get_rgba_visual())
            win.set_size_request(self.w, self.h)
            if wayland:
                Layer.init_for_window(win)
                Layer.set_namespace(win, "desktop-control-cursor")
                Layer.set_layer(win, Layer.Layer.OVERLAY)
                Layer.set_monitor(win, monitor)
                for e in (Layer.Edge.LEFT, Layer.Edge.RIGHT, Layer.Edge.TOP, Layer.Edge.BOTTOM):
                    Layer.set_anchor(win, e, True)
                Layer.set_exclusive_zone(win, -1)
                Layer.set_keyboard_mode(win, Layer.KeyboardMode.NONE)
            else:
                win.move(self.x, self.y)
            win.connect("draw", self.draw)
            win.connect("realize", lambda w: w.input_shape_combine_region(cairo.Region()))
            win.show_all()
            win.input_shape_combine_region(cairo.Region())

        def area(self, t):
            """The rectangle (this window's coordinates) the next frame may touch, or None."""
            if marker[0]:
                mx, my = marker[0][0] - self.x, marker[0][1] - self.y
                return mx, my, mx + MARKER_SIZE, my + MARKER_SIZE
            at = motion.at(t)
            if at is None or not motion.visible:
                return None
            if self.cr is None:
                return 0, 0, self.w, self.h
            x0, y0, x1, y1 = paint.extent(self.cr)
            pts = [at] + [p for _, p in motion.trail(t)]
            left = min(p[0] for p in pts) - self.x + x0
            if paint.c["label"]:  # it moves left at the edge
                left = min(left, self.w - paint.label(self.cr)[1] - 4)
            box = (left, min(p[1] for p in pts) - self.y + y0, max(p[0] for p in pts) - self.x + x1,
                   max(p[1] for p in pts) - self.y + y1)
            return box if box[0] < self.w and box[1] < self.h and box[2] > 0 and box[3] > 0 else None

        cr = None

        def refresh(self, t):
            boxes = [b for b in (self.drawn, self.area(t)) if b]
            if boxes:
                x0, y0 = math.floor(min(b[0] for b in boxes)), math.floor(min(b[1] for b in boxes))
                x1, y1 = math.ceil(max(b[2] for b in boxes)), math.ceil(max(b[3] for b in boxes))
                self.win.queue_draw_area(x0 - 1, y0 - 1, x1 - x0 + 2, y1 - y0 + 2)

        def draw(self, _w, cr):
            t = now()
            if not greeted:
                greeted.append(1)
                GLib.idle_add(lambda: say(ready=True) and False)
            if self.cr is None:
                self.cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))  # to measure the label
            cr.set_operator(cairo.OPERATOR_CLEAR)
            cr.paint()
            cr.set_operator(cairo.OPERATOR_OVER)
            self.drawn = self.area(t)
            if not self.drawn:
                return True
            if marker[0]:
                half = MARKER_SIZE // 2
                for i, c in enumerate(MARKER):
                    cr.set_source_rgb(*(v / 255 for v in c))
                    cr.rectangle(self.drawn[0] + i % 2 * half, self.drawn[1] + i // 2 * half, half, half)
                    cr.fill()
                return True
            x, y = motion.at(t)
            if paint.c["trail"]:
                paint.trail(cr, [(s, (px - self.x, py - self.y)) for s, (px, py) in motion.trail(t)], t)
            cr.translate(x - self.x, y - self.y)
            ring = motion.ring(t)
            if ring is not None:
                paint.ring(cr, ring)
            if -40 * paint.k < x - self.x < self.w + 40 * paint.k:
                paint.cursor(cr, states.at(t), t, self.w - (x - self.x))
            return True

        def confirm(self, done):
            """Call done() once the compositor took the frame that shows the present state."""
            if self.drawn is None:
                done()
                return
            left = [CONFIRM_TICKS]

            def tick(*_):
                left[0] -= 1
                if left[0] > 0:
                    self.win.queue_draw_area(0, 0, 1, 1)  # keeps the frames coming
                    return True
                done()
                return False
            self.refresh(now())
            self.win.add_tick_callback(tick)

    CONFIRM_TICKS = 2 if wayland else 3  # X11: the compositor paints the frame one refresh after us

    def build(*_):
        for s in windows:
            s.win.destroy()
        windows[:] = [Surface(display.get_monitor(i)) for i in range(display.get_n_monitors())]

    def frame():
        t = now()
        motion.sample(t)
        for s in windows:
            s.refresh(t)
        plan()
        return timer[0] != 0

    def plan():
        """Frames only while something moves: fast for a flight, slower for a turning badge, one single
        shot for the moment a state changes by itself."""
        t = now()
        state = states.at(t)
        if not motion.visible or motion.dst is None:
            want = 0
        elif motion.busy(t):
            want = 16
        elif state in ("work", "think"):
            want = 40
        elif state == "error":
            want = 100
        else:
            want = 0
        if want != timer[1]:
            if timer[0]:
                GLib.source_remove(timer[0])
            timer[:] = [GLib.timeout_add(want, frame) if want else 0, want]

    def answer(remaining, reply):
        n = [len(remaining)]

        def one():
            n[0] -= 1
            if n[0] == 0:
                say(**reply)
        for s in list(remaining):
            s.confirm(one)
        if not remaining:
            say(**reply)

    def exclude() -> bool:
        """Ask KWin to leave our surfaces out of every capture. By PID: a layer surface has no app id.
        The script stays loaded: surfaces appear later and again after a monitor change."""
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)

        def call(path, iface, method, args=None):
            return bus.call_sync("org.kde.KWin", path, iface, method, args, None, 0, 2000, None)
        code = (f"const mark = w => {{ if (w.pid === {os.getpid()}) w.excludeFromCapture = true; }};\n"
                "workspace.windowList().forEach(mark);\nworkspace.windowAdded.connect(mark);\n")
        path = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", f"{KWIN_SCRIPT}-{os.getpid()}.js")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(code)
        kwin[0] = (call, path)
        iface = "org.kde.kwin.Scripting"
        call("/Scripting", iface, "unloadScript", GLib.Variant("(s)", (KWIN_SCRIPT,)))
        num = call("/Scripting", iface, "loadScript", GLib.Variant("(ss)", (path, KWIN_SCRIPT))).unpack()[0]
        if num < 0:
            return False
        call(f"/Scripting/Script{num}", "org.kde.kwin.Script", "run")
        return True

    def leave(*_):
        if kwin[0]:
            call, path = kwin[0]
            try:
                call("/Scripting", "org.kde.kwin.Scripting", "unloadScript", GLib.Variant("(s)", (KWIN_SCRIPT,)))
            except GLib.Error:
                pass
            try:
                os.unlink(path)
            except OSError:
                pass
        Gtk.main_quit()
        return False

    def handle(m):
        t, cmd = now(), m.get("cmd")
        if cmd == "move":
            motion.move(m["x"], m["y"], t)
        elif cmd == "click":
            motion.move(m["x"], m["y"], t)
            motion.click(t)
        elif cmd == "state":
            states.set(m["state"], t)
            if states.ended:
                motion.show(t)
                GLib.timeout_add(int(DONE_SHOWN * 1000), leave)
        elif cmd == "hide":
            motion.hide(t)
            answer(windows, {"hidden": m["id"]})
        elif cmd == "show":
            motion.show(t)
            if not wayland:
                for s in windows:
                    s.win.get_window().raise_()
        elif cmd == "marker":
            marker[0] = m.get("at")
            for s in windows:
                s.drawn = s.drawn or (0, 0, 1, 1)  # so that it waits for a frame
            answer(windows, {"done": m["id"]})
        elif cmd == "exclude":
            try:
                ok = exclude()
            except (GLib.Error, OSError):
                ok = False
            say(**({"done": m["id"]} if ok else {"failed": m["id"]}))
        elif cmd == "quit":
            leave()
            return
        for s in windows:
            s.refresh(t)
        plan()

    buf = [b""]

    def read(_fd, _cond):
        try:
            data = os.read(0, 65536)
        except BlockingIOError:
            return True
        if not data:
            if not states.ended:
                leave()
            return False
        *lines, buf[0] = (buf[0] + data).split(b"\n")
        for one in lines:
            try:
                handle(json.loads(one))
            except (ValueError, KeyError, TypeError):
                pass
        return True

    build()
    display.connect("monitor-added", build)
    display.connect("monitor-removed", build)
    if not wayland:
        display.get_default_screen().connect("size-changed", build)
        display.get_default_screen().connect(
            "composited-changed", lambda s: s.is_composited() or leave())  # it would turn into a black sheet
    GLib.unix_fd_add_full(0, 0, GLib.IOCondition.IN | GLib.IOCondition.HUP, read)

    def later():  # "wait" comes by the clock while nothing else is drawn
        frame()
        return True
    GLib.timeout_add_seconds(1, lambda: (states.at(now()) != "wait" and later()) or True)
    Gtk.main()


if __name__ == "__main__":
    main()
