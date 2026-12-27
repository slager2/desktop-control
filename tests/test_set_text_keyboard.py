"""ui_set_text when the accessibility API cannot write (browsers): the field is focused, confirmed and
typed into. No display: a fake field that behaves like a web input."""
from __future__ import annotations

import types

import pytest
from conftest import FakeBackend
from test_atspi_helper import RefNode, act_req, atspi  # noqa: F401  (fixture)

import desktop_control.server as server
from desktop_control.backends.base import BackendError


class WebBackend(FakeBackend):
    """Two inputs. `focused` is where the keys really go; `reply` is what writing through the tree says."""

    def __init__(self):
        super().__init__()
        self.items = [{"path": f"0/{n}", "role": "entry", "name": name, "states": ["editable"], "x": 10, "y": 10 + 50 * n,
                       "w": 100, "h": 30, "ref": f"/e/{n}"} for n, name in enumerate(("Имя", "Город"))]
        self.values, self.multiline = {"/e/0": "old", "/e/1": "keep"}, False
        self.focused, self.selected = "/e/1", False
        self.states = ["editable"]
        self.reply = {"error": "the field does not accept input through AT-SPI: ", "code": "unsupported"}
        self.extra: dict = {}
        self.focus_works = self.click_works = True
        self.mask = lambda s: s
        self.on_key = lambda combo: None

    def a11y_set_text(self, window, item, text):
        self.calls.append(("a11y_set_text",))
        return dict(self.reply)

    def a11y_field(self, window, item=None):
        ref = item["ref"] if item else self.focused
        if ref not in self.values:
            return {"error": "stale"}
        it = next(i for i in self.items if i["ref"] == ref)
        return {**it, "states": self.states + (["focused"] if ref == self.focused else []), "multiline": self.multiline,
                "secret": False, "value": self.values[ref], "rows": [], "truncated": False, **self.extra}

    def a11y_focus(self, window, item):
        self.calls.append(("a11y_focus",))
        if self.focus_works:
            self.focused = item["ref"]
        return {"ok": self.focus_works}

    def click(self, *a, **k):
        super().click(*a, **k)
        if self.click_works:
            self.focused = "/e/0"

    def keys(self, combos):
        super().keys(combos)
        for c in combos:
            if c in ("ctrl+a", "cmd+a"):
                self.selected = True
            elif c == "BackSpace" and self.selected:
                self.values[self.focused] = ""
            self.on_key(c)

    def type_text(self, text):
        super().type_text(text)
        self.values[self.focused] = self.mask(text if self.selected else self.values[self.focused] + text)

    def is_terminal(self, window):
        return "terminal" in window["app"]

    def done(self):
        return [c[0] if c[0] != "keys" else c[1][0] for c in self.calls
                if c[0] in ("focus", "a11y_focus", "click", "keys", "type_text")]


@pytest.fixture
def wb(fake):
    b = WebBackend()
    server.set_backend(b)
    return b


def put(text="Анна", **kw):
    server.ui_find("Имя")
    return server.ui_set_text(1, text, **kw)


def refused(wb, why, **kw):
    """put() fails, nothing was typed and no other field changed."""
    with pytest.raises(BackendError, match=why):
        put(**kw)
    assert not {"type_text", "BackSpace", "Return"} & set(wb.done())
    assert wb.values.get("/e/1", "keep") == "keep"


def test_order_value_and_enter(wb):
    out = put(enter=True)
    assert "the value matches (typed via keyboard) + Enter" in out
    assert wb.done() == ["a11y_focus", "ctrl+a", "type_text", "Return"]
    assert wb.values == {"/e/0": "Анна", "/e/1": "keep"}


def test_empty_text_clears_with_backspace(wb):
    assert "the value matches (typed via keyboard)" in put("")
    assert wb.done() == ["a11y_focus", "ctrl+a", "BackSpace"] and wb.values["/e/0"] == ""


def test_macos_selects_with_cmd(wb):
    wb.name = "macos"
    put()
    assert wb.done()[1] == "cmd+a"


@pytest.mark.parametrize("reply,why", [({"error": "stale"}, "stale"), ({"error": "password"}, "password"),
                                       ({"error": "the bus did not answer"}, "did not answer")])
def test_no_fallback_for_other_errors(wb, reply, why):
    wb.reply = reply
    refused(wb, why)
    assert wb.done() == []


@pytest.mark.parametrize("change,why", [
    ({"extra": {"secret": True}}, "secret field"), ({"extra": {"role": "password text"}}, "secret field"),
    ({"extra": {"role": "terminal"}}, "terminal"), ({"states": []}, "not editable"),
    ({"states": ["editable", "disabled"]}, "not editable"), ({"extra": {"truncated": True, "value": ""}}, "cannot be read back"),
])
def test_refused_before_anything_is_touched(wb, change, why):
    for k, v in change.items():
        setattr(wb, k, v)
    refused(wb, why)
    assert wb.done() == []


def test_terminal_and_background_window(wb):
    wb.wins[0]["app"] = "gnome-terminal"
    refused(wb, "terminal")
    wb.wins[0]["app"] = "firefox"
    server.ui_find("Имя")
    wb.wins[0]["active"], wb.wins[1]["active"], wb.focus_sticks = False, True, False
    with pytest.raises(BackendError, match="is active: nothing typed"):
        server.ui_set_text(1, "x")
    assert wb.done() == ["focus"]
    wb.focus_sticks = True  # it can be brought forward: fine
    server.ui_find("Имя", window="0x1")
    assert "typed via keyboard" in server.ui_set_text(1, "x")


@pytest.mark.parametrize("text", ["a\nb", "a\r", "\n"])
def test_line_break_only_into_a_multi_line_field(wb, text):
    refused(wb, "single-line", text=text)
    assert wb.done() == []
    wb.multiline = True
    assert "typed via keyboard" in put("a\nb")


def test_one_click_when_the_tree_cannot_focus(wb):
    wb.focus_works = False
    put()
    assert wb.done() == ["a11y_focus", "click", "ctrl+a", "type_text"]
    assert next(c for c in wb.calls if c[0] == "click")[1:3] == (60, 25)


def test_another_field_keeps_the_focus(wb):
    wb.focus_works = wb.click_works = False
    refused(wb, "did not confirm keyboard focus: nothing typed")
    assert wb.done() == ["a11y_focus", "click"]


def test_focus_taken_after_select_all(wb):
    wb.on_key = lambda c: setattr(wb, "focused", "/e/1")
    refused(wb, "did not confirm keyboard focus")
    assert wb.done() == ["a11y_focus", "ctrl+a"] and wb.values["/e/0"] == "old"


def test_focus_that_leaves_a_moment_later_is_noticed(wb):
    """The tree still shows the old focus right after the grab and right after ctrl+a."""
    real, late = wb.a11y_field, []

    def field(w, item=None):
        r = real(w, item)
        if late:
            late[0] -= 1
            if late[0] == 0:
                wb.focused = "/e/1"
        return r
    wb.a11y_field = field
    wb.on_key = lambda c: late.append(2)
    refused(wb, "did not confirm keyboard focus")
    assert wb.done() == ["a11y_focus", "ctrl+a"]


def test_page_redrawn_between_the_steps(wb):
    real = wb.a11y_focus

    def focus_then_redraw(w, it):
        r = real(w, it)
        del wb.values["/e/0"]
        return r
    wb.a11y_focus = focus_then_redraw
    refused(wb, "nothing typed")
    assert wb.done() == ["a11y_focus"]


def test_paused_or_cancelled_before_the_keys(wb, monkeypatch):
    real = wb.a11y_focus

    def focus_then_pause(w, it):
        server._state["paused"] = True
        return real(w, it)
    wb.a11y_focus = focus_then_pause
    try:
        refused(wb, "Paused")
    finally:
        server._state["paused"] = False
    assert wb.done() == ["a11y_focus"]


def test_mask_returns_the_real_value_no_retry_no_enter(wb):
    wb.mask = lambda s: "+7 (701) 555"
    out = put("7701555", enter=True)
    assert 'WARNING: the field contains "+7 (701) 555" (typed via keyboard)' in out and "Enter was NOT pressed" in out
    assert wb.done() == ["a11y_focus", "ctrl+a", "type_text"]


def test_enter_needs_the_focus_after_typing(wb):
    real = wb.type_text

    def jump(text):  # like a page that moves on when the field is full
        real(text)
        wb.focused = "/e/1"
    wb.type_text = jump
    out = put(enter=True)
    assert "the value matches" in out and "Enter was NOT pressed" in out and "Return" not in wb.done()


def test_atspi_helper_says_unsupported_as_a_code(atspi, monkeypatch, capsys):  # noqa: F811
    class ReadOnlyApi(RefNode):
        def queryEditableText(self):
            raise NotImplementedError

    class Broken(RefNode):
        def queryEditableText(self):
            raise RuntimeError("timeout")
    item = {"path": "0", "role": "entry", "name": "Имя", "ref": "/a/1", "text": "x"}
    for cls, code in ((ReadOnlyApi, "unsupported"), (Broken, None)):
        r = act_req(atspi, monkeypatch, capsys, atspi_window(cls), item, mode="set")
        assert r["error"] and r.get("code") == code


@pytest.mark.parametrize("toolkit,want", [("Gecko", {"code": "unsupported"}), ("gtk", {"value": "old", "match": False})])
def test_firefox_that_agrees_and_writes_nothing_is_typed_into(atspi, monkeypatch, capsys, toolkit, want):  # noqa: F811
    """Firefox 146 returns True from setTextContents and leaves the field as it was."""
    class Deaf(RefNode):
        _text = "old"

        def queryEditableText(self):
            return types.SimpleNamespace(setTextContents=lambda t: True)

        def getApplication(self):
            return types.SimpleNamespace(get_toolkit_name=lambda: toolkit, get_toolkit_version=lambda: "1")
    win = atspi_window(Deaf)
    win.children[0]._text = "old"
    item = {"path": "0", "role": "entry", "name": "Имя", "ref": "/a/1", "text": "x"}
    r = act_req(atspi, monkeypatch, capsys, win, item, mode="set")
    assert {k: r.get(k) for k in want} == want
    r = act_req(atspi, monkeypatch, capsys, win, {**item, "text": "old"}, mode="set")
    assert r["match"] is True  # it already holds the text: nothing to type


def atspi_window(cls):
    from test_atspi_helper import Node
    return Node("Win", children=[cls("Имя", role="entry", path="/a/1")])


# ---------------- editors found by a label from the nearby text ----------------

def test_editor_is_shown_and_filled_by_its_label(wb):
    wb.items[0].update(name="", role="section", label="Цели обучения", kind="editor")
    out = server.ui_find()
    assert '1. editor "Цели обучения" (label from nearby text) [editable]' in out
    seen = []
    real = wb.a11y_field

    def field(w, item=None):
        seen.append((item["name"], item["role"]))
        return real(w, item)
    wb.a11y_field = field
    out = server.ui_set_text(1, "Знать формулы")
    assert out.startswith('field "Цели обучения" filled, the value matches (typed via keyboard)')
    assert set(seen) == {("", "section")}  # the real name and role go to the helper


def test_editor_without_a_label(wb):
    wb.items[0].update(name="", role="section", kind="editor")
    assert '1. editor "" [editable]' in server.ui_find()
