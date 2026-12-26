"""Rich editors without a role (contenteditable): listed as fields with a label from the nearby text, and
their inner cells and paragraphs not listed. Fake pyatspi, laid out like Chrome shows such pages."""
from __future__ import annotations

import sys

import pytest
from test_atspi_helper import App, Node, atspi  # noqa: F401  (fixture)

SHOW = ("STATE_SHOWING", "STATE_SENSITIVE")
IN = (*SHOW, "STATE_EDITABLE")
EDITOR = (*IN, "STATE_FOCUSABLE", "STATE_MULTI_LINE")
O = "\ufffc"


class T(Node):
    """Node with a path, a parent and an index, as real elements have."""
    count = 0

    def __init__(self, *a, **kw):
        super().__init__(*a, **{"states": SHOW, **kw})
        T.count += 1
        self.path, self.parent, self.index = f"/a/{T.count}", None, -1
        for i, c in enumerate(self.children):
            c.parent, c.index = self, i

    def getIndexInParent(self):
        return self.index


def say(text, role="paragraph"):
    return T("", role, [T(text, "static", text=text)], text=text)


def editor(*children, **kw):
    return T("", "section", children, **{"states": EDITOR, "text": O * len(children), **kw})


def page(*children):
    return T("dc", "frame", [T("Tab title", "page tab"), T("Doc", "document web", children)])


def ask(mod, win, mode="tree", *args, req=None):
    sys.modules["pyatspi"].apps = [App(10, [win])]
    return mod.handle([mode, "10", win.name, *args], req or {}, {})


def fields(mod, win, *q):
    return [(i.get("label", ""), i["kind"], i["role"], i["name"]) for i in ask(mod, win, "tree", *q)["items"] if i.get("kind")]


def test_editor_is_a_field_with_its_real_role_and_a_label(atspi):  # noqa: F811
    w = page(say("Цели обучения: "), editor(), say("Ход урока *", "heading"), editor(say("было")))
    assert fields(atspi, w) == [("Цели обучения", "editor", "section", ""), ("Ход урока", "editor", "section", "")]
    items = [i for i in ask(atspi, w)["items"] if i.get("kind")]
    assert "value" not in items[0] or items[0]["value"] == ""
    assert items[1]["value"] == "было"


def test_search_by_label_and_kind(atspi):  # noqa: F811
    w = page(say("Цели обучения"), editor(), say("Ход урока"), editor())
    assert [f[0] for f in fields(atspi, w, "ход урока")] == ["Ход урока"]
    assert len(fields(atspi, w, "", "editor")) == len(fields(atspi, w, "", "section")) == 2


def test_found_editor_is_not_stale(atspi):  # noqa: F811
    w = page(say("Цели обучения"), editor())
    it = next(i for i in ask(atspi, w)["items"] if i.get("kind"))
    f = ask(atspi, w, "field", it["path"], it["role"], it["name"], it["ref"])
    assert not f.get("error") and f["multiline"] and not f["secret"]


def test_inner_cells_and_paragraphs_are_not_listed(atspi):  # noqa: F811
    cell = T("c1", "table cell", [T("c1", "static", states=IN, text="c1")], text="c1", states=IN)
    table = T("", "table", [T("", "table row", [cell], text=O, states=IN)], text=O, states=IN)
    w = page(T("вне", "table cell", text="вне"), editor(table))
    got = [(i["role"], i["name"]) for i in ask(atspi, w)["items"]]
    assert got == [("page tab", "Tab title"), ("table cell", "вне"), ("section", "")]
    w = page(T("Rich", "entry", [table], text=O, states=EDITOR))
    assert [(i["role"], i["name"]) for i in ask(atspi, w)["items"]] == [("page tab", "Tab title"), ("entry", "Rich")]


def test_body_of_an_iframe(atspi):  # noqa: F811
    w = page(say("Рамка", "heading"), T("", "internal frame", [T("", "document web", [editor(text="in", states=EDITOR)], text=O)], text=O))
    assert fields(atspi, w) == [("Рамка", "editor", "section", "")]


def test_label_in_the_neighbour_cell_of_a_layout_table(atspi):  # noqa: F811
    w = page(T("", "section", [say("Итог", "section"), T("z", "section", [editor()], text=O)], text=O * 2))
    assert fields(atspi, w)[0][0] == "Итог"


def test_toolbar_buttons_are_skipped_and_another_field_ends_the_search(atspi):  # noqa: F811
    bar = T("", "tool bar", [T("Bold", "push button", text="Bold")], text=O)
    w = page(say("Цели"), bar, editor(), editor(), T("Имя", "entry", states=EDITOR), editor())
    assert [f[0] for f in fields(atspi, w)] == ["Цели", "", ""]


def test_same_labels_are_both_shown_and_browser_chrome_is_no_label(atspi):  # noqa: F811
    w = page(say("Цели"), editor(), say("Цели"), editor())
    assert [f[0] for f in fields(atspi, w)] == ["Цели", "Цели"]
    assert fields(atspi, page(editor()))[0][0] == ""  # never "Tab title"


def test_named_editor_needs_no_label(atspi):  # noqa: F811
    e = editor()
    e.name = "План"
    assert fields(atspi, page(say("Цели"), e)) == [("", "editor", "section", "План")]


def test_mixed_text_and_children(atspi):  # noqa: F811
    p = T("", "section", [T("x", "link", text="x")], text=f"до {O} после")
    assert fields(atspi, page(p, editor()))[0][0] == "после"


@pytest.mark.parametrize("states,secret", [(EDITOR, False), (tuple(s for s in EDITOR if "MULTI" not in s), True)])
def test_single_line_editor_labelled_as_a_secret(atspi, states, secret):  # noqa: F811
    f = editor(states=states, text="abc")
    w = page(say("Введите токен"), f)
    it = next(i for i in ask(atspi, w)["items"] if i.get("kind"))
    r = ask(atspi, w, "field", it["path"], it["role"], it["name"], it["ref"])
    assert r["secret"] is secret and (r["value"] == "") is secret
    assert ("abc" in str(it)) is not secret


def test_act_on_an_editor_is_left_to_the_mouse(atspi):  # noqa: F811
    e = editor(actions=["click"])
    r = ask(atspi, page(e), "act", "1.0", "section", "", e.path)
    assert r["ok"] is False and e.done == [] and r["w"] > 0
