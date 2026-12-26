"""atspi.py "field" mode with a fake pyatspi: a whole field, its table rows, the focused element."""
from __future__ import annotations

import sys

import pytest
from test_atspi_helper import App, Node, atspi  # noqa: F401  (fixture)

OK = ("STATE_SHOWING", "STATE_SENSITIVE", "STATE_EDITABLE")
MULTI = (*OK, "STATE_MULTI_LINE", "STATE_FOCUSED")
O = "\ufffc"


def ask(mod, win, *item):
    sys.modules["pyatspi"].apps = [App(10, [win])]
    return mod.handle(["field", "10", win.name, *item], {}, {})


def cell(text, showing=True):
    st = OK if showing else OK[1:]
    return Node(text, "table cell", [Node(text, "static", text=text, states=st)], text=text, states=st)


def test_table_rows_and_text_scrolled_out_of_view(atspi):  # noqa: F811
    rows = [Node("", "table row", [cell("a"), cell("b")], text=O * 2), Node("", "table row", [cell("в", False)], text=O, states=())]
    ed = Node("Ed", "entry", [Node("", "paragraph", text="top"), Node("", "table", rows, text=O * 2)], text=O * 2, states=MULTI)
    w = Node("W", children=[ed])
    r = ask(atspi, w)  # the focused one
    assert (r["path"], r["name"], r["value"], r["rows"]) == ("0", "Ed", "top\na\nb\nв", [["a", "b"], ["в"]])
    assert "focused" in r["states"] and not r["secret"] and not r["truncated"]
    assert ask(atspi, w, "0", "entry", "Ed") == r
    assert ask(atspi, w, "0", "entry", "Other") == {"error": "stale"}


def test_text_around_children_firefox_style(atspi):  # noqa: F811
    ed = Node("Ed", "entry", [Node("link", "link", text="link")], text=f"see {O} now", states=MULTI)
    assert ask(atspi, Node("W", children=[ed]))["value"].split() == ["see", "link", "now"]


@pytest.mark.parametrize("name,role", [("Пароль", "password text"), ("API token", "entry")])
def test_secret_value_is_never_read(atspi, name, role):  # noqa: F811
    n = Node(name, role, text="hunter2", states=(*OK, "STATE_FOCUSED"))
    r = ask(atspi, Node("W", children=[n]))
    assert r["secret"] and r["value"] == "" and not n.text_queried


def test_no_focused_field_and_truncation(atspi, monkeypatch):  # noqa: F811
    btn = Node("B", "push button", states=("STATE_SHOWING", "STATE_FOCUSED"))
    assert ask(atspi, Node("W", children=[btn])) == {"error": "no focused field"}
    monkeypatch.setattr(atspi, "FIELD_CHARS", 3)
    assert ask(atspi, Node("W", children=[Node("Ed", "entry", text="long text", states=MULTI)]))["truncated"]
