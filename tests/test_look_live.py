"""Live (DESKTOP_LIVE=1, an X display nobody is using): look="changed", wait_for(until=...) and scroll(until=...) in a
real Chrome page and a GTK list."""
from __future__ import annotations

import io
import re
import subprocess
import time

import pytest
from PIL import Image
from test_html_live import open_page, pytestmark  # noqa: F401

import desktop_control.server as server
from desktop_control import ocr as OCR

TITLE = "dc-look-test"
PAGE = """<!doctype html><meta charset=utf-8><title>dc-look-test</title>
<style>body{font:18px sans-serif;margin:20px}#pop{display:none;border:2px solid;padding:20px;width:400px;height:200px}
#spin{width:32px;height:32px;border:4px solid #ccc;border-top-color:#00f;border-radius:50%}.on{animation:r 1s linear infinite}
@keyframes r{to{transform:rotate(360deg)}}
#box{height:260px;width:500px;overflow:auto;border:1px solid}</style>
<input id=one aria-label=Name><button id=go onclick="n++;this.nextSibling.textContent=' pressed '+n">Press</button><span> pressed 0</span>
<span id=clock></span><div id=spin></div><div id=pop>Hello, I am new here</div><div id=box></div><div id=long></div>
<script>
let n = 0, done = 0, ticking = false
const $ = i => document.getElementById(i)
const words = 'amber birch cedar delta ember fjord grove hazel ivory jumbo koala lemon mango noble ocean pearl quilt river stone tulip'.split(' ')
const lines = (k, seed) => Array.from({length: k}, (_, i) => `<p>${i}. ` + Array.from({length: 7}, (_, j) => words[(i * 7 + j * j * seed + i * i * j) % 20]).join(' ') + '</p>').join('')
$('box').innerHTML = lines(24, 3).replace('<p>17.', '<p>Needle in the box 17.')
$('long').innerHTML = lines(120, 5).replace('<p>47.', '<p>Walrus chapter 47.')
setInterval(() => { if (ticking) $('clock').textContent = new Date().toTimeString().slice(0, 8) }, 200)
const mid = e => { const r = e.getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2] }
const mozX = () => screenX + (outerWidth - innerWidth) / 2, mozY = () => screenY + outerHeight - innerHeight
const state = () => ({n, done, top: scrollY, box: $('box').scrollTop, off: [mozX(), mozY()],
  at: Object.fromEntries(['one', 'go', 'box', 'long'].map(i => [i, mid($(i))]))})
setInterval(() => fetch('/state', {method: 'POST', body: JSON.stringify(state())}), 100)
setInterval(async () => { const c = await (await fetch('/cmd')).json(); if (c.n > done) { eval(c.js); done = c.n } }, 80)
</script>"""


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    yield from open_page(tmp_path_factory.mktemp("chrome"), PAGE, TITLE, "Press")


@pytest.fixture(autouse=True)
def fresh(page, monkeypatch):
    server.set_backend(None)
    monkeypatch.setattr(server.backend(), "idle_ms", lambda: None)  # see test_set_text_live.py
    server.focus_window(TITLE)
    page.js("$('pop').style.display='none'; $('spin').className=''; ticking=false; $('clock').textContent=''; "
            "$('box').scrollTop=0; scrollTo(0,0); document.activeElement.blur()")
    server.screenshot()


def at(page, name):
    s = page.state()
    x, y = s["at"][name]
    return server.to_shot(server.view(), s["off"][0] + x, s["off"][1] + y)


def size(out):
    return Image.open(io.BytesIO(out[1].data)).size


def scroll_on(*a, **k):
    """scroll(until=...), called again as long as it only ran out of time (OCR on a busy machine)."""
    for _ in range(5):
        out = server.scroll(*a, **k)
        if "call again to go on" not in out:
            break
    return out


def test_only_the_changed_part(page):
    x, y = at(page, "go")
    out = server.click(x, y, look="changed")
    x0, y0, x1, y1 = map(int, re.search(r"changed part \((\d+),(\d+)\)-\((\d+),(\d+)\)", out[0]).groups())
    assert x0 <= x < x1 and y0 <= y < y1 and size(out) == (x1 - x0, y1 - y0)
    assert size(out)[0] * size(out)[1] < 0.2 * server.shot_size(server.view())[0] * server.shot_size(server.view())[1]


def test_wait_changed_ignores_caret_clock_and_spinner(page):
    page.js("$('one').focus(); $('spin').className='on'; ticking=true")
    out = server.wait_for(until="changed", timeout=4)
    assert out.startswith("no change within 4 s") and "keeps moving" in out
    page.js("setTimeout(() => $('pop').style.display='block', 1500)")
    assert server.wait_for(until="changed", timeout=8).startswith("changed after")


def test_wait_quiet(page):
    page.js("$('one').focus()")
    assert server.wait_for(until="quiet", timeout=5).startswith("quiet")  # the caret blinks
    page.js("$('spin').className='on'")
    assert "still moving at" in server.wait_for(until="quiet", timeout=3)
    page.js("setTimeout(() => $('spin').className='', 1500)")
    assert server.wait_for(until="quiet", timeout=8).startswith("quiet")


def test_wait_window():
    p = subprocess.Popen(["/usr/bin/python3", "-c", """
import gi; gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib
w = Gtk.Window(title="dc-late-window")
GLib.timeout_add(1200, w.show_all); GLib.timeout_add(4000, Gtk.main_quit); Gtk.main()"""])
    try:
        assert " is open after" in server.wait_for(until="window", window="dc-late-window", timeout=10)
        assert " closed after" in server.wait_for(until="window", window="dc-late-window", gone=True, timeout=10)
    finally:
        p.kill()
        p.wait()


@pytest.mark.parametrize("ocr", [False, pytest.param(True, marks=pytest.mark.ocr)])
def test_scroll_to_text(page, monkeypatch, ocr):
    if ocr:
        monkeypatch.setattr(server.backend(), "a11y_tree", lambda w, *a: {"window": "", "items": [], "total": 0})
    else:
        monkeypatch.setattr(OCR, "available", lambda: False)
        page.js("document.querySelectorAll('#long p')[47].innerHTML='<button>Walrus chapter</button>'")
    x, y = at(page, "go")
    out = scroll_on(x, y + 500, until="Walrus chapter")
    assert out.startswith("found"), out
    assert page.state()["top"] > 500 and "Walrus chapter" in out


@pytest.mark.ocr
def test_scroll_an_inner_box_and_to_the_end(page):
    x, y = at(page, "box")
    out = scroll_on(x, y, until="Needle in the box")
    s = page.state()
    assert out.startswith("found") and s["box"] > 200, out
    out = scroll_on(x, y, until="Zebra crossing", amount=200)
    assert "not found: reached the end" in out and "passed" not in out, out


GTK_LIST = r'''
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib
w = Gtk.Window(title="dc-gtk-list")
w.set_default_size(600, 500)
s, box = Gtk.ScrolledWindow(), Gtk.ListBox()
for i in range(60):
    box.add(Gtk.Label(label=f"Row {i * 7919 % 1000:03d} of {i}" if i != 40 else "Marmot row", xalign=0))
s.add(box); w.add(s); w.show_all(); w.present()
GLib.timeout_add(600, lambda: print("ready", flush=True)); GLib.timeout_add_seconds(90, Gtk.main_quit); Gtk.main()
'''


@pytest.mark.ocr
def test_scroll_a_gtk_list():
    p = subprocess.Popen(["/usr/bin/python3", "-c", GTK_LIST], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "ready"
        w = server.find_window("dc-gtk-list")
        server.focus_window("dc-gtk-list")
        time.sleep(0.3)
        x, y = server.to_shot(server.view(), w["x"] + w["w"] // 2, w["y"] + w["h"] // 2)
        out = scroll_on(x, y, until="Marmot row")
        assert out.startswith("found"), out
        out = scroll_on(x, y, "up", until="Zebra")
        assert "reached the end" in out and "passed" not in out, out
    finally:
        p.kill()
        p.wait()
