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

--tokens measures something else: how many calls and how many picture tokens (width * height / 750, the rule of thumb
for Claude) the same small jobs take with full screenshots and with look="changed", wait_for(until=...) and
scroll(until=...). It needs Google Chrome too, which it starts with a throwaway profile.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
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


PAGE = """<!doctype html><html lang=en><meta charset=utf-8><title>dc-tokens</title><style>body{font:18px sans-serif;margin:20px}
#menu,#late{display:none;border:1px solid;width:260px;padding:10px;position:absolute;background:#eee}</style>
<button id=go onclick="this.textContent='Pressed '+(++n)">Press</button>
<button id=more onclick="menu.style.display='block'">Menu</button>
<button id=slow onclick="setTimeout(()=>late.style.display='block',4000)">Load</button>
<div id=menu>Open<br>Save<br>Print<br>Close</div><div id=late>Report is ready</div><div id=text></div><script>
history.scrollRestoration = 'manual'
let n = 0
const w = 'amber birch cedar delta ember fjord grove hazel ivory jumbo koala lemon mango noble ocean pearl'.split(' ')
text.innerHTML = Array.from({length: 120}, (_, i) => '<p>' + (i == 60 ? 'Walrus chapter ' : '') + i + '. '
  + Array.from({length: 9}, (_, j) => w[(i * 7 + j * j * 3 + i * i * j) % 16]).join(' ')).join('')
const p = document.querySelectorAll('p')[60]
setInterval(() => { const y = p.getBoundingClientRect(); document.title = 'dc-tokens' + (late.style.display ? ' ready' : '')
  + (y.top >= 0 && y.bottom <= innerHeight ? ' seen' : '') }, 50)
</script>"""


def tokens(server) -> list[tuple]:
    """[(job, way, calls, picture tokens, characters of text, seconds)]"""
    from PIL import Image

    from desktop_control import ocr as OCR
    folder, rows = tempfile.mkdtemp(prefix="dc-tokens-"), []
    page = os.path.join(folder, "page.html")
    with open(page, "w", encoding="utf-8") as f:
        f.write(PAGE)
    os.makedirs(f"{folder}/profile/Default")
    with open(f"{folder}/profile/Default/Preferences", "w") as f:
        json.dump({"translate": {"enabled": False}}, f)  # its bubble would be the change that is waited for
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    p = subprocess.Popen([chrome, f"--user-data-dir={folder}/profile", "--no-first-run", "--no-default-browser-check",
                          "--password-store=basic", "--force-renderer-accessibility", "--window-size=1200,900",
                          "--simulate-outdated-no-au=Tue, 31 Dec 2099 23:59:59 GMT", f"--app=file://{page}"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def job(name, way, steps):
        """steps(call) does the job; call(tool, ...) counts what a model would get back."""
        got = [0, 0.0, 0]

        def call(tool, *a, **k):
            out = tool(*a, **k)
            got[0] += 1
            for part in out if isinstance(out, list) else [out]:
                if isinstance(part, str):
                    got[2] += len(part)
                else:
                    w, h = Image.open(io.BytesIO(part.data)).size
                    got[1] += w * h / 750
            return out
        t = time.perf_counter()
        steps(call)
        rows.append((name, way, got[0], round(got[1]), got[2], round(time.perf_counter() - t, 1)))

    def title():
        return next((w["title"] for w in server.backend().windows() if w["title"].startswith("dc-tokens")), "")

    def button(name):
        i = server.load_tree("dc-tokens", name, "push button")["items"][0]
        return server.shot(i["x"] + i["w"] // 2, i["y"] + i["h"] // 2)

    def ready():
        end = time.monotonic() + 30
        while not title() or not server.load_tree("dc-tokens", "Load", "push button")["items"]:
            if time.monotonic() > end:
                raise SystemExit("Chrome did not show the page")
            time.sleep(0.3)

    def fresh():
        server.key("F5", window="dc-tokens")
        time.sleep(1)
        ready()
        OCR._cache.clear()
        server.screenshot()

    def poll(call):
        call(server.click, *button("Load"), look=True)
        while "ready" not in title():
            call(server.wait, 2)
            call(server.screenshot)

    def scroll_and_look(call):
        x, y = button("Press")
        while "seen" not in title():
            call(server.scroll, x, y + 500, look=True)
    try:
        ready()
        for name, b in (("press a button", "Press"), ("open a menu in the page", "Menu")):
            for look in (True, "changed"):
                fresh()
                job(name, f"look={look!r}", lambda call, b=b, look=look: call(server.click, *button(b), look=look))
        fresh()
        job("wait for a page that takes 4 s", "wait(2) + screenshot, repeated", poll)
        fresh()
        job("wait for a page that takes 4 s", "batch: click, wait_for(until='changed')", lambda call: call(
            server.batch, [dict(zip("xy", button("Load")), tool="click"), {"tool": "wait_for", "until": "changed", "timeout": 10}],
            look="changed"))
        fresh()
        job("find a text far down the page", "scroll(look=True), repeated", scroll_and_look)
        fresh()
        x, y = button("Press")
        job("find a text far down the page", "scroll(until=...)", lambda call: call(server.scroll, x, y + 500, until="Walrus chapter"))
        if "seen" not in title():
            raise SystemExit("scroll(until=...) did not get there")
        fresh()
        job("... and see it", "scroll(until=..., look=True)", lambda call: call(server.scroll, x, y + 500, until="Walrus chapter", look=True))
    finally:
        p.terminate()
        p.wait()
        shutil.rmtree(folder, ignore_errors=True)
    return rows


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
    ap.add_argument("--tokens", action="store_true", help="count calls and picture tokens instead of milliseconds")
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

    if a.tokens:
        rows = tokens(server)
        if a.json:
            print(json.dumps([dict(zip(("job", "way", "calls", "tokens", "text", "seconds"), r)) for r in rows], indent=1))
        else:
            print(f"{'job':32} {'way':42} {'calls':>5} {'tokens':>7} {'text':>5} {'s':>5}")
            for r in rows:
                print("{:32} {:42} {:5} {:7} {:5} {:5}".format(*r))
        return 0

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
