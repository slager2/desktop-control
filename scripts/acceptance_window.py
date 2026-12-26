#!/usr/bin/env python3
"""The test window of kde_acceptance.py: a grid of buttons, a slider, an area scrollable both ways.

    /usr/bin/python3 scripts/acceptance_window.py TITLE      (system python: needs gi and GTK 3)

Every pointer event the window really receives goes to stdout as one JSON line, taken from GDK
before any widget handles it. x/y count from the window's own top-left corner: a Wayland client
does not know where it is on the screen. "t" is CLOCK_MONOTONIC, comparable with the caller's.
Commands on stdin: "reset" (slider to 0, scroll area to the middle, prints the layout again).
The window closes when stdin does, so it cannot outlive the script that started it.
"""
import json
import os
import sys
import time

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

COLS, ROWS = 5, 3
MIDDLE = 1000  # start offset of the scroll area
STEP = 40  # px per wheel notch in the scroll area
MODS = {"ctrl": Gdk.ModifierType.CONTROL_MASK, "shift": Gdk.ModifierType.SHIFT_MASK,
        "alt": Gdk.ModifierType.MOD1_MASK, "super": Gdk.ModifierType.MOD4_MASK}
HELD = {"left": Gdk.ModifierType.BUTTON1_MASK, "middle": Gdk.ModifierType.BUTTON2_MASK,
        "right": Gdk.ModifierType.BUTTON3_MASK}
NAMES = {1: "left", 2: "middle", 3: "right"}
KINDS = {Gdk.EventType.BUTTON_PRESS: "press", Gdk.EventType.BUTTON_RELEASE: "release",
         Gdk.EventType.DOUBLE_BUTTON_PRESS: "double", Gdk.EventType.TRIPLE_BUTTON_PRESS: "triple",
         Gdk.EventType.MOTION_NOTIFY: "motion", Gdk.EventType.SCROLL: "scroll"}


def emit(kind, **data):
    try:
        print(json.dumps({"type": kind, "t": time.monotonic(), **data}), flush=True)
    except (BrokenPipeError, ValueError):
        os._exit(0)


class Window(Gtk.Window):
    def __init__(self, title):
        super().__init__(title=title)
        self.set_default_size(760, 520)
        self.set_resizable(False)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=16)
        box.pack_start(Gtk.Label(label="desktop-control: mouse acceptance. Please do not touch the mouse "
                                       "until the script asks."), False, False, 0)
        grid = Gtk.Grid(row_spacing=10, column_spacing=10, column_homogeneous=True)
        self.targets = {}
        for i in range(COLS * ROWS):
            b = Gtk.Button(label=f"B{i + 1}", hexpand=True)
            b.set_size_request(-1, 48)
            grid.attach(b, i % COLS, i // COLS, 1, 1)
            self.targets[f"B{i + 1}"] = b
        box.pack_start(grid, False, False, 0)
        self.scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 0.1)
        self.scale.connect("value-changed", lambda s: emit("slider", value=round(s.get_value(), 1)))
        self.targets["slider"] = self.scale
        box.pack_start(self.scale, False, False, 0)
        # Own scroll area, not a ScrolledWindow: without the smooth-scroll mask GDK delivers one
        # event per wheel notch, which is the amount to be checked.
        area = Gtk.EventBox()
        area.add_events(Gdk.EventMask.SCROLL_MASK | Gdk.EventMask.BUTTON_PRESS_MASK
                        | Gdk.EventMask.BUTTON_RELEASE_MASK | Gdk.EventMask.POINTER_MOTION_MASK)
        area.connect("scroll-event", self.on_scroll)
        self.canvas = Gtk.DrawingArea()
        self.canvas.connect("draw", self.on_draw)
        area.add(self.canvas)
        self.targets["scroll"] = area
        self.offset = [MIDDLE, MIDDLE]
        box.pack_start(area, True, True, 0)
        self.add(box)
        self.connect("destroy", Gtk.main_quit)
        self.add_events(Gdk.EventMask.POINTER_MOTION_MASK)

    def on_scroll(self, _w, ev):
        ok, direction = ev.get_scroll_direction()
        dx, dy = {Gdk.ScrollDirection.UP: (0, -1), Gdk.ScrollDirection.DOWN: (0, 1),
                  Gdk.ScrollDirection.LEFT: (-1, 0), Gdk.ScrollDirection.RIGHT: (1, 0)}.get(direction, (0, 0))
        if not ok:
            _, dx, dy = ev.get_scroll_deltas()
        self.offset = [self.offset[0] + dx * STEP, self.offset[1] + dy * STEP]
        self.canvas.queue_draw()
        return True

    def on_draw(self, w, cr):
        a = w.get_allocation()
        cr.set_font_size(13)
        for row in range(a.height // 60 + 2):
            for col in range(a.width // 90 + 2):
                gx, gy = int(self.offset[0] // 90 + col), int(self.offset[1] // 60 + row)
                x, y = gx * 90 - self.offset[0], gy * 60 - self.offset[1]
                shade = 0.85 if (gx + gy) % 2 else 0.95
                cr.set_source_rgb(shade, shade, 1)
                cr.rectangle(x, y, 90, 60)
                cr.fill()
                cr.set_source_rgb(0.2, 0.2, 0.3)
                cr.move_to(x + 8, y + 34)
                cr.show_text(f"{gx}:{gy}")

    def rect(self, w):
        x, y = w.translate_coordinates(self, 0, 0)
        a = w.get_allocation()
        return {"x": x, "y": y, "w": a.width, "h": a.height}

    def layout(self):
        r, trough = self.rect(self.scale), self.scale.get_range_rect()
        start, end = self.scale.get_slider_range()
        display = type(self.get_display()).__name__
        size = self.get_allocation()
        emit("layout", targets={k: self.rect(w) for k, w in self.targets.items()},
             knob={"x": r["x"] + (start + end) / 2, "y": r["y"] + trough.y + trough.height / 2},
             travel=trough.width - (end - start), size=[size.width, size.height],
             wayland="Wayland" in display, gtk=f"{Gtk.get_major_version()}.{Gtk.get_minor_version()}",
             scale_factor=self.get_scale_factor())
        return False

    def reset(self):
        self.scale.set_value(0)
        self.offset = [MIDDLE, MIDDLE]
        self.canvas.queue_draw()
        GLib.timeout_add(60, self.layout)

    def local(self, ev):
        """Event position counted from the toplevel, whatever sub-window GDK reported it for."""
        ok, x, y = ev.get_coords()
        win = ev.get_window()
        while ok and win is not None and win != self.get_window():
            x, y = win.coords_to_parent(x, y)
            win = win.get_parent()
        return (round(x, 2), round(y, 2)) if ok and win is not None else (None, None)

    def log(self, ev):
        kind = KINDS.get(ev.get_event_type())
        if kind is None:
            return
        x, y = self.local(ev)
        if x is None:
            return
        ok, state = ev.get_state()
        data = {"x": x, "y": y, "mods": [m for m, bit in MODS.items() if ok and state & bit],
                "held": [b for b, bit in HELD.items() if ok and state & bit]}
        if kind == "scroll":
            ok, direction = ev.get_scroll_direction()
            smooth, dx, dy = ev.get_scroll_deltas()
            named = ok and direction != Gdk.ScrollDirection.SMOOTH
            data.update(direction=direction.value_nick if named else None,
                        dx=round(dx, 3) if smooth else 0, dy=round(dy, 3) if smooth else 0)
        elif kind != "motion":
            _, n = ev.get_button()
            data["button"] = NAMES.get(n, str(n))
        data["target"] = next((k for k, w in self.targets.items() for r in [self.rect(w)]
                               if r["x"] <= x < r["x"] + r["w"] and r["y"] <= y < r["y"] + r["h"]), "")
        emit(kind, **data)


def main():
    win = Window(sys.argv[1])

    def handler(ev, *_):
        try:
            win.log(ev)
        except Exception as e:
            emit("error", text=f"{type(e).__name__}: {e}")
        Gtk.main_do_event(ev)

    def command(_fd, cond):
        line = sys.stdin.readline() if cond & GLib.IOCondition.IN else ""
        if not line:
            Gtk.main_quit()
            return False
        if line.strip() == "reset":
            win.reset()
        return True

    Gdk.event_handler_set(handler)
    GLib.io_add_watch(sys.stdin.fileno(), GLib.PRIORITY_DEFAULT, GLib.IOCondition.IN | GLib.IOCondition.HUP, command)
    win.show_all()
    GLib.timeout_add(500, win.layout)
    Gtk.main()


if __name__ == "__main__":
    main()
