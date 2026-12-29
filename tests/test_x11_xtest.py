"""X11 input through in-process XTest (xlib.py), with the X connection faked: what is pressed,
in which order, that everything is released, and when the xdotool path takes over."""
import threading

import pytest

from desktop_control.backends import x11
from desktop_control.backends.base import BackendError
from desktop_control.backends.x11 import X11Backend

# A US layout: name -> (keycode, needs shift)
KEYMAP = {"Control_L": (37, False), "Shift_L": (50, False), "Alt_L": (64, False), "Super_L": (133, False),
          "Control_R": (105, False), "Shift_R": (62, False), "a": (38, False), "A": (38, True),
          "v": (55, False), "Insert": (118, False), "plus": (21, True), "Return": (36, False),
          "BackSpace": (22, False), "1": (10, False), "XF86AudioMute": (121, False)}


class FakeX:
    alive = True

    def __init__(self, held=()):
        self.ev, self.lock = [], threading.RLock()
        self.held = set(held)
        self.active, self.hint = 0x42, ("gnome-terminal-server", "Gnome-terminal")

    def motion(self, x, y):
        self.ev.append(("move", x, y))

    def button(self, b, down):
        self.ev.append(("btn", b, down))

    def key(self, kc, down):
        self.ev.append(("key", kc, down))

    def sync(self):
        self.ev.append(("sync",))

    def keycode(self, name):
        return KEYMAP.get(name)

    def pressed_keycodes(self):
        return set(self.held)

    def modifier_keycodes(self):
        return {37, 50, 64, 133, 105, 62}

    def pointer(self):
        return (7, 9)

    def active_window(self):
        return self.active

    def class_hint(self, w):
        return self.hint if w and w == self.active else None


def no_owner(*a):
    raise x11.ClipOwnerError("no display in tests")


def backend(monkeypatch, fx=None):
    b = X11Backend.__new__(X11Backend)
    b._xl = fx or FakeX()
    monkeypatch.setattr(x11, "XClipOwner", no_owner)  # the real one opens a display
    monkeypatch.setattr(x11.time, "sleep", lambda s: None)
    monkeypatch.setattr(x11, "xdo", lambda *a: b._xl.ev.append(("xdo",) + a))
    monkeypatch.setattr(x11, "run", lambda *a, **k: pytest.fail(f"no subprocess expected: {a}"))
    return b, b._xl


def keys_only(ev):
    return [e for e in ev if e[0] in ("key", "xdo")]


def assert_all_released(ev):
    down = set()
    for e in ev:
        if e[0] in ("key", "btn"):
            (down.add if e[2] else down.discard)((e[0], e[1]))
    assert not down, f"left pressed: {down}"


def test_move_and_cursor(monkeypatch):
    b, fx = backend(monkeypatch)
    b.move(10, 20)
    assert fx.ev == [("move", 10, 20)]
    assert b.cursor() == (7, 9)


def test_click_double_with_modifier(monkeypatch):
    b, fx = backend(monkeypatch)
    sleeps = []
    monkeypatch.setattr(x11.time, "sleep", sleeps.append)
    b.click(5, 6, "right", clicks=2, modifiers=["ctrl"])
    ev = [e for e in fx.ev if e[0] != "sync"]
    assert ev == [("key", 37, True), ("move", 5, 6), ("btn", 3, True), ("btn", 3, False),
                  ("btn", 3, True), ("btn", 3, False), ("key", 37, False)]
    assert sleeps == [x11.CLICK_DELAY]  # between repeats only
    assert fx.ev[-1] == ("sync",)


def test_click_rejects_bad_button_before_anything(monkeypatch):
    b, fx = backend(monkeypatch)
    with pytest.raises(BackendError):
        b.click(1, 1, "fourth")
    assert fx.ev == []


def test_click_releases_modifier_when_button_fails(monkeypatch):
    b, fx = backend(monkeypatch)

    def boom(btn, down):
        fx.ev.append(("btn", btn, down))
        raise OSError("x error")
    fx.button = boom
    with pytest.raises(OSError):
        b.click(1, 1, modifiers=["shift", "ctrl"])
    assert [e for e in fx.ev if e[0] == "key"][-2:] == [("key", 37, False), ("key", 50, False)]


def test_scroll_repeats_with_short_delay(monkeypatch):
    b, fx = backend(monkeypatch)
    sleeps = []
    monkeypatch.setattr(x11.time, "sleep", sleeps.append)
    b.scroll(3, 4, "down", 3)
    assert [e for e in fx.ev if e[0] != "sync"] == [("move", 3, 4)] + [("btn", 5, d) for _ in range(3)
                                                                       for d in (True, False)]
    assert sleeps == [x11.SCROLL_DELAY] * 2
    with pytest.raises(BackendError):
        b.scroll(3, 4, "sideways", 1)


def test_button_down_up(monkeypatch):
    b, fx = backend(monkeypatch)
    b.button("left", True)
    b.button("left", False)
    assert [e for e in fx.ev if e[0] == "btn"] == [("btn", 1, True), ("btn", 1, False)]


def test_keys_presses_modifiers_first_and_releases_in_reverse(monkeypatch):
    b, fx = backend(monkeypatch)
    b.keys(["ctrl+shift+a", "Return"])
    assert keys_only(fx.ev) == [("key", 37, True), ("key", 50, True), ("key", 38, True),
                                ("key", 38, False), ("key", 50, False), ("key", 37, False),
                                ("key", 36, True), ("key", 36, False)]


def test_keys_shift_level_symbols_get_shift(monkeypatch):
    b, fx = backend(monkeypatch)
    b.keys(["ctrl+plus", "A"])
    assert keys_only(fx.ev) == [("key", 37, True), ("key", 50, True), ("key", 21, True), ("key", 21, False),
                                ("key", 50, False), ("key", 37, False),
                                ("key", 50, True), ("key", 38, True), ("key", 38, False), ("key", 50, False)]


def test_keys_unknown_name_raises_before_anything(monkeypatch):
    b, fx = backend(monkeypatch)
    with pytest.raises(BackendError):
        b.keys(["Return", "hyper+a"])
    if x11._is_keysym is not None:
        with pytest.raises(BackendError):
            b.keys(["a", "NoSuchKeyName"])
    assert fx.ev == []


def test_keys_without_keycode_fall_back_to_xdotool_in_order(monkeypatch):
    b, fx = backend(monkeypatch)
    b.keys(["a", "Cyrillic_ef", "Return"])
    ev = keys_only(fx.ev)
    assert ev == [("key", 38, True), ("key", 38, False), ("xdo", "key", "--clearmodifiers", "Cyrillic_ef"),
                  ("key", 36, True), ("key", 36, False)]
    i = fx.ev.index(("xdo", "key", "--clearmodifiers", "Cyrillic_ef"))
    assert fx.ev[i - 1] == ("sync",)  # our keys reached the server before xdotool's


def test_keys_release_held_modifiers_and_do_not_repress(monkeypatch):
    b, fx = backend(monkeypatch, FakeX(held={37, 22}))  # ctrl held (and a non-modifier key)
    b.keys(["a"])
    ev = keys_only(fx.ev)
    assert ev == [("key", 37, False), ("key", 38, True), ("key", 38, False)]


def test_keys_release_everything_when_a_press_fails(monkeypatch):
    b, fx = backend(monkeypatch)
    orig = fx.key

    def key(kc, down):
        orig(kc, down)
        if kc == 38 and down:
            raise OSError("x")
    fx.key = key
    with pytest.raises(OSError):
        b.keys(["ctrl+a"])
    assert_all_released(fx.ev)


def test_type_text_paste_combo_goes_through_xtest(monkeypatch):
    b, fx = backend(monkeypatch)
    fx.hint = ("gedit", "Gedit")
    monkeypatch.setattr(X11Backend, "_clip_get", staticmethod(lambda selection="clipboard": None))
    monkeypatch.setattr(X11Backend, "_clip_set", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(x11.subprocess, "run", lambda *a, **k: type("P", (), {"stdout": b"other"})())
    b.type_text("hi")
    assert keys_only(fx.ev) == [("key", 37, True), ("key", 55, True), ("key", 55, False), ("key", 37, False)]


def test_active_class_from_xlib(monkeypatch):
    b, fx = backend(monkeypatch)
    assert b._active_class() == '"gnome-terminal-server", "gnome-terminal"'
    assert b.terminal_paste_combo() == "ctrl+shift+v"
    fx.active = 0
    assert b._active_class() == ""


def test_release_all_uses_xtest(monkeypatch):
    b, fx = backend(monkeypatch)
    monkeypatch.setattr(x11.subprocess, "run", lambda *a, **k: pytest.fail("no xdotool"))
    b.release_all()
    assert {("btn", n, False) for n in (1, 2, 3)} <= set(fx.ev)
    assert {("key", kc, False) for kc in fx.modifier_keycodes()} <= set(fx.ev)
    assert not any(e[0] in ("btn", "key") and e[2] for e in fx.ev)


def test_dead_display_falls_back_to_xdotool(monkeypatch):
    b, fx = backend(monkeypatch)
    fx.alive = False
    b.move(1, 2)
    b.keys(["Return"])
    assert fx.ev == [("xdo", "mousemove", "1", "2"), ("xdo", "key", "--clearmodifiers", "--delay", "60", "Return")]


def test_doctor_reports_input_path(monkeypatch):
    b, fx = backend(monkeypatch)
    assert "XTest" in b.input_path()
    b._xl = None
    assert "xdotool" in b.input_path()
