"""Pasting HTML: the order of ui_set_text(html=...), what type_text(html=...) promises, and the clipboard
work of the X11 and Wayland backends. Mocked; the real thing is in test_html_live.py."""
from __future__ import annotations

import sys

import pytest
from conftest import FakeBackend
from test_clipboard_secret import WlClip, wl_backend, x11_backend

import desktop_control.server as server
from desktop_control import clip_owner
from desktop_control.backends import x11
from desktop_control.backends.base import SECRET_CLEARED, SECRET_HINT, BackendError

T = "<table><tr><td>Имя</td><td>Год</td></tr></table>"


class HtmlBackend(FakeBackend):
    """One rich field; the tests change what it reports."""

    def __init__(self):
        super().__init__()
        self.items = [{"path": "0/3", "role": "entry", "name": "Редактор", "states": ["editable"], "x": 10, "y": 10,
                       "w": 100, "h": 50, "ref": "/e/3"}]
        self.states, self.value, self.rows = ["editable"], "", []
        self.extra: dict = {}
        self.error = ""
        self.shows = ("Имя\nГод", [["Имя", "Год"]])  # after a paste
        self.focus_works = self.click_works = True
        self.on_paste = lambda: None

    def a11y_field(self, window, item=None):
        self.calls.append(("field",))
        if self.error or (item is None and "focused" not in self.states):
            return {"error": self.error or "no focused field"}
        return {"path": "0/3", "role": "entry", "name": "Редактор", "ref": "/e/3", "states": list(self.states), "secret": False,
                "value": self.value, "rows": self.rows, "truncated": False, **self.extra}

    def a11y_focus(self, window, item):
        self.calls.append(("a11y_focus",))
        if self.focus_works:
            self.states = ["editable", "focused"]
        return {"ok": self.focus_works}

    def click(self, *a, **k):
        super().click(*a, **k)
        if self.click_works:
            self.states = ["editable", "focused"]

    def is_terminal(self, window):
        return "terminal" in window["app"]

    def paste_html(self, html, text, confirm=None):
        self.on_paste()
        if confirm:
            confirm()
        self.calls.append(("paste_html", html, text))
        self.value, self.rows = self.shows
        return ""

    def done(self):
        return [c[0] for c in self.calls if c[0] in ("focus", "a11y_focus", "click", "keys", "paste_html")]


@pytest.fixture
def hb(fake):
    b = HtmlBackend()
    server.set_backend(b)
    return b


def fill(**kw):
    server.ui_find("Редактор")
    return server.ui_set_text(1, "", html=T, **kw)


def test_order_and_enter(hb):
    out = fill(enter=True)
    assert 'pasted HTML, text verified, table rows and cells verified + Enter' in out
    assert hb.done() == ["a11y_focus", "keys", "paste_html", "keys"]
    assert ("keys", ["ctrl+a"]) in hb.calls and ("paste_html", T, "Имя\tГод") in hb.calls
    assert not any(c[0] == "a11y_set_text" for c in hb.calls)


def test_click_once_when_focus_fails_then_error_without_keys(hb):
    hb.focus_works = False
    fill()
    assert hb.done() == ["a11y_focus", "click", "keys", "paste_html"]
    assert next(c for c in hb.calls if c[0] == "click")[1:3] == (60, 35)
    hb.calls.clear()
    hb.states, hb.click_works = ["editable"], False
    with pytest.raises(BackendError, match="did not confirm keyboard focus"):
        fill()
    assert hb.done() == ["a11y_focus", "click"]


def test_no_click_outside_the_window(hb):
    hb.focus_works = False
    hb.items[0]["y"] = 5000
    with pytest.raises(BackendError, match="scrolled out"):
        fill()
    assert hb.done() == ["a11y_focus"]


@pytest.mark.parametrize("change,why", [
    ({"extra": {"secret": True}}, "secret field"), ({"extra": {"role": "password text"}}, "secret field"),
    ({"extra": {"role": "terminal"}}, "terminal"), ({"states": []}, "not editable"),
    ({"states": ["editable", "disabled"]}, "not editable"), ({"error": "stale"}, "stale"),
    ({"extra": {"truncated": True}}, "cannot be read back"),
])
def test_refused_before_anything_is_touched(hb, change, why):
    for k, v in change.items():
        setattr(hb, k, v)
    with pytest.raises(BackendError, match=why):
        fill()
    assert hb.done() == []


def test_terminal_window_and_inactive_window_refused(hb):
    hb.wins[0]["app"] = "gnome-terminal"
    with pytest.raises(BackendError, match="terminal"):
        fill()
    with pytest.raises(BackendError, match="terminal"):
        server.type_text("", html=T)
    assert hb.done() == []
    hb.wins[0]["app"] = "firefox"
    server.ui_find("Редактор")
    hb.wins[0]["active"], hb.focus_sticks = False, False
    with pytest.raises(BackendError, match="is active"):
        server.ui_set_text(1, "", html=T)
    assert hb.done() == ["focus"]


def test_focus_lost_before_the_paste_key(hb):
    hb.on_paste = lambda: setattr(hb, "states", ["editable"])
    with pytest.raises(BackendError, match="nothing pasted"):
        fill()
    assert hb.done() == ["a11y_focus", "keys"]  # ctrl+a only


def test_mismatch_gives_the_value_no_retry_no_enter(hb):
    hb.shows = ("Имя", [])
    out = fill(enter=True)
    assert "WARNING" in out and 'the field contains "Имя"' in out and "Enter was NOT pressed" in out
    assert hb.done() == ["a11y_focus", "keys", "paste_html"]


def test_type_text_html_says_what_it_knows(hb):
    out = server.type_text("", html=T, enter=True)  # nothing readable has focus
    assert "result NOT verified" in out and "Enter was NOT pressed" in out
    hb.states = ["editable", "focused"]
    hb.value = ""
    assert "table rows and cells verified + Enter" in server.type_text("", html=T, enter=True)
    out = server.type_text("", html=T)  # the field shows the same as before the paste
    assert "had no effect" in out


def test_type_text_html_refuses_a_focused_secret_field(hb):
    hb.states, hb.extra = ["editable", "focused"], {"secret": True}
    with pytest.raises(BackendError, match="secret field"):
        server.type_text("", html=T)
    assert hb.done() == []


def test_unsupported_backend_never_types_the_markup(fake):
    with pytest.raises(BackendError, match="not supported"):
        server.type_text("", html=T)
    server.ui_find("Поиск")
    with pytest.raises(BackendError, match="not supported"):
        server.ui_set_text(1, "", html=T)
    assert not any(c[0] in ("type_text", "keys", "click") for c in fake.calls)


def test_plain_text_paths_are_unchanged(hb):
    server.type_text("hi")
    server.ui_find("Редактор")
    server.ui_set_text(1, "hi")
    assert ("type_text", "hi") in hb.calls and not any(c[0] in ("paste_html", "field", "keys") for c in hb.calls)


# ---------------- X11 ----------------

class Owner:
    made: list = []

    def __init__(self, offers, python):
        self.offers, self.alive = offers, True
        Owner.made.append(self)
        Owner.clip.sel = dict(offers)

    def owns(self):
        return self.alive

    def release(self):
        self.alive = False


@pytest.fixture
def owner(monkeypatch):
    Owner.made = []
    monkeypatch.setattr(x11, "ClipOwner", Owner)
    return Owner


def test_x11_offers_all_forms_and_restores(monkeypatch, owner):
    b, clip = x11_backend(monkeypatch, {"UTF8_STRING": b"old"})
    Owner.clip = clip
    monkeypatch.setattr(b, "_clip_holds", lambda data, sel: True)
    b.paste_html(T, "Имя\tГод", lambda: None)
    assert Owner.made[0].offers == {"text/html": T, "text/plain;charset=utf-8": "Имя\tГод", "UTF8_STRING": "Имя\tГод",
                                    SECRET_HINT: "secret"}
    assert [k for k, _ in clip.keys] == ["ctrl+v"]
    assert clip.sel == {"UTF8_STRING": b"old"} and not Owner.made[0].alive


def test_x11_confirm_failure_presses_nothing_and_restores(monkeypatch, owner):
    b, clip = x11_backend(monkeypatch, {SECRET_HINT: b"secret", "UTF8_STRING": b"pw"})
    Owner.clip = clip
    monkeypatch.setattr(b, "_clip_holds", lambda data, sel: True)

    def no():
        raise BackendError("focus moved")
    with pytest.raises(BackendError, match="focus moved"):
        b.paste_html(T, "x", no)
    assert clip.keys == [] and clip.sel == {"UTF8_STRING": b""} and b.take_clip_note() == SECRET_CLEARED


@pytest.mark.parametrize("cls,why", [('"xterm", "XTerm"', "terminal"), ('"kitty", "kitty"', "terminal"), ("", "which window")])
def test_x11_refuses_terminal_and_unknown_window(monkeypatch, owner, cls, why):
    b, clip = x11_backend(monkeypatch, {"UTF8_STRING": b"old"}, cls)
    with pytest.raises(BackendError, match=why):
        b.paste_html(T, "x")
    assert clip.keys == [] and clip.sel == {"UTF8_STRING": b"old"} and not Owner.made


@pytest.mark.parametrize("python", ["/nonexistent/python3", pytest.param("no-gtk", marks=pytest.mark.skipif(
    sys.platform == "win32", reason="the X11 helper is read with select() on a pipe: POSIX only"))])
def test_x11_missing_helper_or_gtk_is_an_error_with_the_install_command(monkeypatch, tmp_path, python):
    if python == "no-gtk":  # a real interpreter that cannot import gi: a stand-in script, run instead of the helper
        fake_script = tmp_path / "clip_owner.py"
        fake_script.write_text("print('error: no GTK 3 for python')")
        monkeypatch.setattr(clip_owner, "__file__", str(fake_script))
        python = sys.executable
    b, clip = x11_backend(monkeypatch, {"UTF8_STRING": b"old"})
    monkeypatch.setattr(x11, "sys_py", lambda: python)
    with pytest.raises(BackendError, match="nothing pasted: .*python3-gi gir1.2-gtk-3.0"):
        b.paste_html(T, "x")
    assert clip.keys == [] and clip.sel == {"UTF8_STRING": b"old"}


# ---------------- Wayland ----------------

def test_wayland_offers_html_restores_and_warns(monkeypatch):
    clip = WlClip({"text/plain": b"old"})
    b = wl_backend(monkeypatch, clip)
    pressed = []
    monkeypatch.setattr(b, "_active_app", lambda: "org.kde.kate")
    monkeypatch.setattr(b, "keys", lambda combos: pressed.append((combos, dict(clip.sel))))
    note = b.paste_html(T, "x", lambda: None)
    assert pressed == [(["ctrl+v"], {"text/html": T.encode()})]
    assert clip.sel == {"text/plain": b"old"} and "without a plain-text form" in note
    assert all(c.count("--type") == 1 for c, _ in clip.copies)


@pytest.mark.parametrize("app,why", [("foot", "terminal"), ("org.kde.konsole", "terminal"), ("", "which window")])
def test_wayland_refuses_terminal_and_unknown_window(monkeypatch, app, why):
    clip = WlClip({"text/plain": b"old"})
    b = wl_backend(monkeypatch, clip)
    monkeypatch.setattr(b, "_active_app", lambda: app)
    monkeypatch.setattr(b, "keys", lambda combos: pytest.fail("pressed"))
    with pytest.raises(BackendError, match=why):
        b.paste_html(T, "x")
    assert clip.copies == []


# ---------------- size limit, scripts and styles ----------------

@pytest.mark.parametrize("call", [lambda h: server.type_text("", html=h, window="Editor"),
                                  lambda h: server.ui_set_text(1, "", html=h)])
def test_html_over_1_mb_is_refused_before_anything_is_touched(hb, call):
    server.ui_find("Редактор")
    hb.calls.clear()
    big = "<p>" + "я" * (server.MAX_HTML // 2) + "</p>"  # fewer characters than the limit, more UTF-8 bytes
    assert len(big) < server.MAX_HTML
    with pytest.raises(BackendError, match="1 MB.*nothing pasted"):
        call(big)
    assert hb.calls == []


def test_html_of_exactly_1_mb_is_pasted(hb):
    hb.states = ["editable", "focused"]
    big = "<p>" + "x" * (server.MAX_HTML - 7) + "</p>"
    server.type_text("", html=big)
    assert [c[1] for c in hb.calls if c[0] == "paste_html"] == [big]


def test_scripts_and_styles_do_not_reach_the_plain_text_form(hb):
    hb.states = ["editable", "focused"]
    html = f"<style>td{{color:red}}</style><script>if (a < b) steal('td')</script>{T}<script>x()</script>"
    out = server.type_text("", html=html)
    assert ("paste_html", html, "Имя\tГод") in hb.calls
    assert "text verified, table rows and cells verified" in out
