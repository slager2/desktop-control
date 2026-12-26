"""Live: ui_set_text into a real Chrome page, which cannot be written through AT-SPI (DESKTOP_LIVE=1, an X
display nobody is using). The page itself reports what its fields hold."""
from __future__ import annotations

import subprocess
import time

import pytest
from test_html_live import clip, clip_set, open_page, pytestmark  # noqa: F401

import desktop_control.server as server
from desktop_control.backends.base import BackendError

TITLE = "dc-fields-test"
PAGE = """<!doctype html><meta charset=utf-8><title>dc-fields-test</title>
<style>.e{border:1px solid;height:70px}</style>
<form id=form><input id=name aria-label=Name value=old><input id=nb aria-label=Neighbour value=keep><button>Send</button></form>
<input id=phone aria-label=Phone><input id=thief aria-label=Thief><input id=limit aria-label=Limit maxlength=3>
<input id=pw type=password aria-label=Password><input id=tok aria-label="API token">
<input id=ro readonly aria-label=ReadOnly value=ro><input id=off disabled aria-label=Off value=off><br>
<textarea id=ta aria-label=Area rows=4 cols=50>old</textarea>
<div class=e id=ed contenteditable role=textbox aria-multiline=true aria-label=Editor>old</div>
<script>
const $ = i => document.getElementById(i)
const ids = ['name', 'nb', 'phone', 'thief', 'limit', 'pw', 'tok', 'ro', 'off', 'ta']
let keys = 0, submits = 0
addEventListener('keydown', e => { if (!['Control', 'Shift'].includes(e.key)) keys++ }, true)
$('form').onsubmit = e => { submits++; e.preventDefault() }
$('thief').onfocus = () => $('nb').focus()
$('phone').oninput = () => { const d = $('phone').value.replace(/\\D/g, ''); $('phone').value = d && '+7 (' + d.slice(0, 3) + ') ' + d.slice(3, 10) }
function state() {
  const s = {ed: $('ed').innerText, keys, submits, focus: document.activeElement.id}
  for (const i of ids) s[i] = $(i).value
  s.done = done
  return s
}
setInterval(() => fetch('/state', {method: 'POST', body: JSON.stringify(state())}), 100)
let done = 0
setInterval(async () => { const c = await (await fetch('/cmd')).json(); if (c.n > done) { eval(c.js); done = c.n } }, 80)
</script>"""


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    yield from open_page(tmp_path_factory.mktemp("chrome"), PAGE, TITLE, "Editor")


@pytest.fixture(autouse=True)
def fresh(page, monkeypatch):
    server.set_backend(None)
    # a nested X server (Xephyr) resets its idle clock now and then with no input at all: a false takeover
    monkeypatch.setattr(server.backend(), "idle_ms", lambda: None)
    server.focus_window(TITLE)
    page.js("$('name').value='old';$('nb').value='keep';$('ta').value='old';$('ed').innerHTML='old';$('phone').value='';"
            "$('limit').value='';window.grab=0;keys=submits=0;$('nb').focus()")
    clip_set("old clipboard")


def put(name, text, **kw):
    t = server.load_tree(TITLE, name)
    n = next(i for i, it in enumerate(t["items"], 1) if it["name"] == name)
    return server.ui_set_text(n, text, **kw)


@pytest.mark.parametrize("name,key,text", [
    ("Name", "name", "Анна Ёлкина"), ("Name", "name", ""), ("Area", "ta", "строка 1\nстрока 2"), ("Area", "ta", ""),
    ("Editor", "ed", "Цели урока"), ("Editor", "ed", ""), ("Editor", "ed", "раз\nдва"),
])
def test_replaced_and_verified(page, name, key, text):
    t0 = time.monotonic()
    out = put(name, text)
    print(f"{name} {text!r}: {(time.monotonic() - t0) * 1000:.0f} ms: {out}")
    s = page.state()
    assert s[key].strip("\n") == text and s["nb"] == "keep", s
    assert "the value matches (typed via keyboard)" in out
    assert clip() == "old clipboard"


def test_enter_submits_only_a_verified_field(page):
    assert "+ Enter" in put("Name", "Анна", enter=True)
    assert page.state()["submits"] == 1
    out = put("Limit", "12345", enter=True)
    assert 'the field contains "123"' in out and "Enter was NOT pressed" in out


def test_mask_gives_the_real_value(page):
    out = put("Phone", "7015551234")
    assert page.state()["phone"] == "+7 (701) 5551234"
    assert 'WARNING: the field contains "+7 (701) 5551234" (typed via keyboard)' in out


@pytest.mark.parametrize("name,why", [("Thief", "did not confirm keyboard focus"), ("Password", "password"), ("API token", "secret"),
                                      ("ReadOnly", "not editable"), ("Off", "not editable")])
def test_refusals_leave_every_field_alone(page, name, why):
    before = {k: v for k, v in page.state().items() if k != "focus"}
    with pytest.raises(BackendError, match=why):
        put(name, "x")
    assert {k: v for k, v in page.state().items() if k != "focus"} == before


def test_line_break_into_a_single_line_field(page):
    with pytest.raises(BackendError, match="single-line"):
        put("Name", "a\nb")
    s = page.state()
    assert s["name"] == "old" and s["keys"] == s["submits"] == 0


def test_redrawn_between_the_steps(page, monkeypatch):
    be = server.backend()
    real = be.a11y_focus

    def focus(w, it):
        r = real(w, it)
        page.js("$('name').outerHTML='<input id=name aria-label=Name value=new>';$('nb').focus()")
        return r
    monkeypatch.setattr(be, "a11y_focus", focus)
    with pytest.raises(BackendError, match="nothing typed"):
        put("Name", "x")
    s = page.state()
    assert s["name"] == "new" and s["nb"] == "keep" and s["keys"] == 0


@pytest.mark.parametrize("delay", [0, 0, 0, 60, 60])  # several times: the tree lags behind the page
def test_focus_stolen_after_select_all(page, delay):
    page.js(f"$('name').onkeydown = e => {{ if (e.code === 'KeyA') setTimeout(() => $('nb').focus(), {delay}) }}")
    try:
        with pytest.raises(BackendError, match="did not confirm keyboard focus"):
            put("Name", "x")
        s = page.state()
        assert s["nb"] == "keep" and s["name"] == "old"
    finally:
        page.js("$('name').onkeydown = null")


def test_click_when_the_tree_cannot_focus(page, monkeypatch):
    monkeypatch.setattr(server.backend(), "a11y_focus", lambda w, it: {"ok": False, "error": "no"})
    assert "the value matches" in put("Name", "клик")
    assert page.state()["name"] == "клик"


def test_background_window_is_brought_forward(page):
    p = subprocess.Popen(["zenity", "--entry", "--title", "dc-cover"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(40):
            if any(w["title"] == "dc-cover" and w["active"] for w in server.backend().windows()):
                break
            time.sleep(0.1)
        else:
            pytest.skip("the covering window did not become active")
        assert "the value matches" in put("Name", "вперёд")
        assert page.state()["name"] == "вперёд"
    finally:
        p.kill()
        p.wait()
