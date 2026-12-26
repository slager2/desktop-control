"""Live: rich editors without a role in a real Chrome page (DESKTOP_LIVE=1, an X display nobody is using):
found by the text before them, filled, and the page itself reports what they hold."""
from __future__ import annotations

import time

import pytest
from test_html_live import OTHER, TABLE, clip, clip_set, open_page, pytestmark  # noqa: F401

import desktop_control.server as server
from desktop_control.backends.base import BackendError

TITLE = "dc-editors-test"
PAGE = """<!doctype html><meta charset=utf-8><title>dc-editors-test</title>
<style>.e{border:1px solid;min-height:40px}iframe{height:80px;width:500px}p,h3{margin:4px}</style>
<p>Цели <b>обучения</b>:</p><div class=e id=a contenteditable></div>
<div><button>Bold</button></div>
<h3>Ход урока</h3><div class=e id=b contenteditable></div>
<table><tr><td>Итог</td><td><div class=e id=c contenteditable style="width:300px">z</div></td></tr></table>
<p>Заметка</p><div class=e id=d1 contenteditable>1</div><p>Заметка</p><div class=e id=d2 contenteditable>2</div>
<h3>Рамка</h3><iframe id=f srcdoc="<body contenteditable>старое</body>"></iframe>
<input id=nb aria-label=Neighbour value=keep>
<script>
const $ = i => document.getElementById(i)
const body = () => $('f').contentDocument.body
let cellOnly = 0
$('b').onkeydown = e => {  // some editors select only the cell the caret is in
  if (cellOnly && e.ctrlKey && e.code === 'KeyA') { e.preventDefault(); getSelection().selectAllChildren($('b').querySelector('td')) }
}
const rows = e => [...e.querySelectorAll('tr')].map(r => [...r.cells].map(c => c.innerText.trim()))
function state() {
  const s = {nb: $('nb').value, f: body().innerText, frows: rows(body())}
  for (const i of ['a', 'b', 'c', 'd1', 'd2']) { s[i] = $(i).innerText; s[i + 'rows'] = rows($(i)) }
  s.done = done
  return s
}
setInterval(() => fetch('/state', {method: 'POST', body: JSON.stringify(state())}), 100)
let done = 0
setInterval(async () => { const c = await (await fetch('/cmd')).json(); if (c.n > done) { eval(c.js); done = c.n } }, 80)
</script>"""
T_ROWS, O_ROWS = [["Имя", "Год"], ["Анна", "1990"]], [["Город", "Код"], ["Уфа", "347"]]


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    yield from open_page(tmp_path_factory.mktemp("chrome"), PAGE, TITLE, "Neighbour")


@pytest.fixture(autouse=True)
def fresh(page, monkeypatch):
    server.set_backend(None)
    monkeypatch.setattr(server.backend(), "idle_ms", lambda: None)  # see test_set_text_live.py
    server.focus_window(TITLE)
    page.js("$('a').innerHTML=$('b').innerHTML='';$('c').innerHTML='z';$('d1').innerHTML='1';$('d2').innerHTML='2';"
            "body().innerHTML='старое';cellOnly=0;$('nb').focus()")
    clip_set("old clipboard")


def editors(query=""):
    return [(it["label"], it["role"], it["name"], it.get("value")) for it in server.load_tree(TITLE, query)["items"] if it.get("kind")]


def put(label, text="", which=0, **kw):
    server.ui_find(label, "editor", TITLE)
    return server.ui_set_text(which + 1, text, **kw)


def test_every_editor_is_listed_with_its_label(page):
    page.js(f"$('b').innerHTML='{TABLE}'")
    t0 = time.monotonic()
    got = editors()
    print(f"ui_find: {(time.monotonic() - t0) * 1000:.0f} ms")
    assert got == [("Цели обучения", "section", "", ""), ("Ход урока", "section", "", "Имя Год Анна 1990"), ("Итог", "section", "", "z"),
                   ("Заметка", "section", "", "1"), ("Заметка", "section", "", "2"), ("Рамка", "section", "", "старое")]
    assert not [i for i in server.load_tree(TITLE)["items"] if i["role"] == "table cell"]
    assert [e[0] for e in editors("Ход урока")] == ["Ход урока"]
    assert 'editor "Ход урока" (label from nearby text)' in server.ui_find("ход", window=TITLE)


@pytest.mark.parametrize("label,key", [("Цели обучения", "a"), ("Итог", "c"), ("Рамка", "f")])
def test_text_by_label_is_not_stale(page, label, key):
    out = put(label, "Знать формулы")
    assert f'field "{label}" filled, the value matches (typed via keyboard)' in out
    s = page.state()
    assert s[key].strip() == "Знать формулы" and s["nb"] == "keep" and s["d1"] == "1"


@pytest.mark.parametrize("label,key", [("Ход урока", "b"), ("Рамка", "f")])
def test_table_and_another_over_it(page, label, key):
    assert "table rows and cells verified" in put(label, html=TABLE)
    assert page.state()[key + "rows"] == T_ROWS
    assert "table rows and cells verified" in put(label, html=OTHER)
    s = page.state()
    assert s[key + "rows"] == O_ROWS and "Анна" not in s[key] and s["nb"] == "keep"


def test_same_label_twice_is_told_apart_by_number(page):
    assert "the value matches" in put("Заметка", "вторая", which=1)
    s = page.state()
    assert (s["d1"], s["d2"]) == ("1", "вторая")


def test_select_all_that_takes_only_a_cell_is_a_warning(page):
    page.js(f"$('b').innerHTML='{TABLE}';cellOnly=1;$('b').focus()")
    out = put("Ход урока", html="<b>новое</b>")
    assert "WARNING" in out and "Анна" in page.state()["b"]
    out = put("Ход урока", "новое")
    assert "WARNING: the field contains" in out


def test_replaced_by_hand_and_inserted_next_to_the_old(page):
    page.js(f"$('b').innerHTML='{TABLE}<p>хвост</p>'")
    server.ui_find("Ход урока", "editor", TITLE)
    server.ui_click(1)
    server.key("ctrl+a")
    out = server.type_text("", html=TABLE)
    assert "table rows and cells verified, replaced the previous content" in out
    assert page.state()["brows"] == T_ROWS and "хвост" not in page.state()["b"]
    page.js("$('a').innerHTML='было ';$('a').focus();getSelection().selectAllChildren($('a'));getSelection().collapseToEnd()")
    out = server.type_text("", html="<b>стало</b>")
    assert "text verified" in out and "replaced" not in out and "WARNING" not in out
    text = page.state()["a"]
    assert text.startswith("было") and text.endswith("стало")


def test_editor_gone_between_find_and_set(page):
    server.ui_find("Цели обучения", "editor", TITLE)
    page.js("$('a').outerHTML='<div class=e id=a contenteditable>другой</div>'")
    with pytest.raises(BackendError, match="stale"):
        server.ui_set_text(1, "x")
    assert page.state()["a"] == "другой"
