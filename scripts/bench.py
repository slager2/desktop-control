#!/usr/bin/env python3
"""Time the desktop tools on an X display: click, type_text, key, screenshot, ui_find, find_text.

Run it against a display nobody is using, e.g. a hidden nested X server:

    Xephyr :63 -screen 1920x1080 &                     # or Xvfb :63
    DISPLAY=:63 metacity --replace &                   # a window manager (focus, _NET_ACTIVE_WINDOW)
    dbus-run-session -- sh -c '/usr/libexec/at-spi-bus-launcher --launch-immediately & \
        python scripts/bench.py --display :63 -n 30'

It opens its own GTK test window (a button that changes a label, an entry, a large text line),
drives it through the server's tool functions exactly as the MCP client would, and prints the
median and p90 of each tool in milliseconds. It refuses DISPLAY=:0 (your real screen: it would
click and type there) unless --i-know is given.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time

WINDOW = r'''
import json, gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib
w = Gtk.Window(title="dc-bench")
w.set_default_size(640, 360)
w.move(120, 120)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
box.set_border_width(20)
label = Gtk.Label(label="count 0")
n = [0]
def press(_b):
    n[0] += 1
    label.set_text(f"count {n[0]}")
button = Gtk.Button(label="Bench button")
button.connect("clicked", press)
entry = Gtk.Entry()
target = Gtk.Label()
target.set_markup('<span size="xx-large">Bench OCR target</span>')
blank = Gtk.EventBox()
blank.set_size_request(600, 80)
for wd in (button, label, entry, target, blank):
    box.pack_start(wd, False, False, 0)
w.add(box)
w.connect("destroy", Gtk.main_quit)
def report():
    def geo(wd):
        _, x, y = wd.get_window().get_origin()
        a = wd.get_allocation()
        return {"x": x + a.x, "y": y + a.y, "w": a.width, "h": a.height}
    print(json.dumps({"button": geo(button), "entry": geo(entry), "target": geo(target), "blank": geo(blank)}), flush=True)
    return False
w.show_all()
w.present()
GLib.timeout_add(600, report)
GLib.timeout_add(600000, Gtk.main_quit)
Gtk.main()
'''


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    i = min(len(xs) - 1, max(0, round(p * (len(xs) - 1))))
    return xs[i]


def timed(fn, n: int, between=None) -> list[float]:
    out = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t) * 1000)
        if between:
            between()
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--display", default=os.environ.get("DISPLAY", ""), help="X display (default: $DISPLAY)")
    ap.add_argument("-n", "--runs", type=int, default=20, help="runs per tool (default 20)")
    ap.add_argument("--no-ocr", action="store_true", help="skip find_text")
    ap.add_argument("--json", action="store_true", help="print the results as JSON")
    ap.add_argument("--i-know", action="store_true", help="allow DISPLAY :0 (clicks and types on your real screen)")
    a = ap.parse_args(argv)
    disp = a.display.strip()
    if not disp:
        print("no display: pass --display :N or set DISPLAY", file=sys.stderr)
        return 2
    if disp.split(".")[0] in (":0", "localhost:0", "unix:0") and not a.i_know:
        print(f"refusing to run on DISPLAY={disp}: that is your real screen, the bench clicks and types there. "
              "Use a nested X server (Xephyr/Xvfb) or pass --i-know.", file=sys.stderr)
        return 2
    os.environ["DISPLAY"] = disp
    os.environ.setdefault("DESKTOP_BACKEND", "x11")
    os.environ.pop("WAYLAND_DISPLAY", None)
    os.environ["XDG_SESSION_TYPE"] = "x11"
    os.environ.setdefault("GTK_A11Y", "atspi")

    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    from desktop_control import ocr as OCR
    from desktop_control import server

    proc = subprocess.Popen([sys.executable, "-c", WINDOW], stdout=subprocess.PIPE, text=True)
    try:
        geo = json.loads(proc.stdout.readline())
        time.sleep(0.5)
        server.screenshot()
        server.focus_window("dc-bench")
        server.screenshot()

        def center(g):
            return server.shot(g["x"] + g["w"] // 2, g["y"] + g["h"] // 2)

        bx, by = center(geo["button"])
        nx, ny = center(geo["blank"])
        ex, ey = center(geo["entry"])
        t = geo["target"]
        (tx0, ty0), (tx1, ty1) = server.shot(t["x"] - 10, t["y"] - 10), server.shot(t["x"] + t["w"] + 10, t["y"] + t["h"] + 10)
        n = a.runs
        res: dict[str, list[float]] = {}
        res["click (button, screen changes)"] = timed(lambda: server.click(bx, by), n)
        res["click (blank, no change)"] = timed(lambda: server.click(nx, ny), n)
        server.click(ex, ey)
        res["type_text ascii (5 chars)"] = timed(lambda: server.type_text("hello"), n)
        res["type_text unicode (paste)"] = timed(lambda: server.type_text("привет"), n,
                                                 between=lambda: server.key("ctrl+a BackSpace"))
        res["key (Left)"] = timed(lambda: server.key("Left"), n)
        res["click look=True"] = timed(lambda: server.click(bx, by, look=True), n)
        res["screenshot"] = timed(lambda: server.screenshot(), n)
        try:
            server.ui_find("Bench", window="dc-bench")
            res["ui_find"] = timed(lambda: server.ui_find("Bench", window="dc-bench"), n)
        except Exception as e:
            print(f"ui_find skipped: {e}", file=sys.stderr)
        if not a.no_ocr and OCR.available():
            server.find_text("OCR", tx0, ty0, tx1, ty1)  # load the model once
            res["find_text (region, cached)"] = timed(lambda: server.find_text("OCR", tx0, ty0, tx1, ty1), n)
            res["find_text (region)"] = timed(lambda: (OCR._cache.clear(), server.find_text("OCR", tx0, ty0, tx1, ty1)), n)
    finally:
        proc.terminate()

    rows = {k: {"median": statistics.median(v), "p90": pct(v, 0.9), "n": len(v)} for k, v in res.items()}
    if a.json:
        print(json.dumps(rows, indent=1))
    else:
        print(f"DISPLAY={disp}, backend {server.backend().name}, {n} runs each (ms)")
        print(f"{'tool':34} {'median':>8} {'p90':>8}")
        for k, r in rows.items():
            print(f"{k:34} {r['median']:8.1f} {r['p90']:8.1f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
