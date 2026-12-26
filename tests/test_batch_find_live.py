"""Live: a lesson plan of 8 rich editors filled by one batch in a real Chrome page (DESKTOP_LIVE=1, an X
display nobody is using). The page itself reports the fields and counts presses of its button."""
from __future__ import annotations

import time

import pytest
from test_html_live import OTHER, TABLE, open_page, pytestmark  # noqa: F401

import desktop_control.server as server

TITLE = "dc-plan-test"
NAMES = ["Тема урока", "Цели обучения", "Критерии", "Начало урока", "Середина урока", "Конец урока", "Оценивание", "Ресурсы"]
PAGE = """<!doctype html><meta charset=utf-8><title>dc-plan-test</title>
<style>.e{border:1px solid;min-height:24px}p{margin:2px}</style><div id=form></div>
<button id=apply onclick="presses++">Применить</button>
<script>
const names = """ + repr(NAMES) + """
let presses = 0, done = 0
function build() {
  document.getElementById('form').innerHTML = names.map(n => `<p>${n}</p><div class=e contenteditable></div>`).join('')
}
const state = () => ({presses, done, fields: [...document.querySelectorAll('.e')].map(e => e.innerText.trim()),
  tables: document.querySelectorAll('.e table').length})
setInterval(() => fetch('/state', {method: 'POST', body: JSON.stringify(state())}), 100)
setInterval(async () => { const c = await (await fetch('/cmd')).json(); if (c.n > done) { eval(c.js); done = c.n } }, 80)
</script>"""


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    yield from open_page(tmp_path_factory.mktemp("chrome"), PAGE, TITLE, "Применить")


@pytest.fixture(autouse=True)
def fresh(page, monkeypatch):
    server.set_backend(None)
    monkeypatch.setattr(server.backend(), "idle_ms", lambda: None)  # see test_set_text_live.py
    server.focus_window(TITLE)
    page.js("document.getElementById('form').innerHTML='';presses=0")


READY = {"tool": "wait_for", "text": "Ресурсы", "role": "editor", "timeout": 10}


def fill(name, text="", **kw):
    return {"tool": "ui_set_text", "query": name, "text": text, **kw}


def test_eight_editors_in_one_batch_that_waits_for_the_page(page):
    page.js("setTimeout(build, 1500)")
    steps = [READY]
    steps += [fill(n, f"текст {i}") for i, n in enumerate(NAMES[:6])] + [fill(n, html=TABLE) for n in NAMES[6:]]
    t0 = time.monotonic()
    out = server.batch(steps, look=False)
    print(f"batch: {time.monotonic() - t0:.1f} s")
    s = page.state()
    assert "ERROR" not in out and "WARNING" not in out, out
    assert s["fields"][:6] == [f"текст {i}" for i in range(6)] and s["tables"] == 2 and s["presses"] == 0


def test_the_same_label_twice_stops_the_batch(page):
    page.js("names[2] = 'Тема урока'; build(); names[2] = 'Критерии'")
    out = server.batch([READY, fill("Цели обучения", "a"), fill("Тема урока", "b"), {"tool": "ui_click", "query": "Применить"}], look=False)
    s = page.state()
    assert "3. ERROR" in out and "2 matches" in out and [f for f in s["fields"] if f] == ["a"] and s["presses"] == 0


def test_a_field_that_went_away_stops_the_batch(page):
    page.js("build(); document.querySelectorAll('.e')[0].addEventListener('input', () => document.querySelectorAll('.e')[1].remove())")
    out = server.batch([READY, fill("Тема урока", "a"), fill("Цели обучения", "b")], look=False)
    assert "3. ERROR" in out and [f for f in page.state()["fields"] if f] == ["a"], out


def test_the_button_is_pressed_by_name(page):
    server.batch([{"tool": "ui_click", "query": "Применить"}], look=False)
    assert page.state()["presses"] == 1
