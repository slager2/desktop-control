"""Defects found by an outside review of 0.3.0, one test or more for each."""
import asyncio
import signal
import sys
import threading
import time

import pytest
import test_atspi_helper as helper

from desktop_control import server
from desktop_control import settle as S
from desktop_control.backends import windows as win
from desktop_control.backends import x11
from desktop_control.backends.base import Backend, BackendError
from desktop_control.backends.wayland import WaylandBackend
from desktop_control.backends.x11 import X11Backend

atspi = helper.atspi  # the fake-pyatspi fixture: CI and Windows have no pyatspi


# ---------------- the screen answers late ----------------

@pytest.mark.parametrize("kind", ["key", "drag"])
def test_a_file_manager_gets_time_to_answer(kind):
    """Nemo shows a new folder 210-236 ms after ctrl+shift+n on an idle machine."""
    p = S.PROFILES[kind]
    assert p.first_ms >= 400 and p.max_ms > p.first_ms
    assert S.in_batch(p, kind).max_ms == S.BATCH_MAX_MS


def test_no_change_is_said_without_a_verdict(fake):
    out = server.key("ctrl+shift+n")
    assert "no visible change within" in out and "may still be working" in out and "before repeating" in out


# ---------------- screenshot: the cheap comparison first ----------------

def test_the_same_screen_is_not_read_again_for_marks(fake, monkeypatch):
    server.screenshot(marks=True)
    monkeypatch.setattr(server, "load_marks", lambda *a, **k: pytest.fail("nothing changed: no tree, no OCR"))
    assert "numbers are still valid" in server.screenshot(marks=True, skip_if_unchanged=True)


def test_marks_are_read_again_after_an_action_or_a_window_switch(fake):
    server.screenshot(marks=True)
    server._state["tree"] = None
    assert "numbers" in server.screenshot(marks=True, skip_if_unchanged=True) and server._state["tree"]
    for w in fake.wins:
        w["active"] = not w["active"]
    fake.calls.clear()
    server.screenshot(marks=True, skip_if_unchanged=True)
    assert any(c[0] == "a11y_tree" for c in fake.calls)


# ---------------- read_text: pages beyond the first ----------------

def test_the_second_page_is_really_read(fake, monkeypatch):
    whole = "".join(f"{n:05d} " for n in range(3000))  # 18000 characters

    def a11y_text(w, limit=6000):
        return whole[:limit]
    monkeypatch.setattr(fake, "a11y_text", a11y_text)
    one = server.read_text()
    assert "read_text(offset=6000)" in one
    assert whole[6000:12000] in server.read_text(offset=6000)
    last = server.read_text(offset=12000)
    assert whole[12000:] in last and "continue" not in last


class Node:
    name, childCount = "", 0

    def __init__(self, text):
        self.text = text

    def getState(self):
        return type("St", (), {"contains": lambda s, x: x == "STATE_SHOWING"})()

    def queryText(self):
        t = self.text
        return type("T", (), {"characterCount": len(t), "getText": lambda s, a, b: t[a:b]})()

    def getRoleName(self):
        return "text"


def test_the_helper_reads_as_much_as_asked(atspi, monkeypatch):
    monkeypatch.setattr(atspi, "role_of", lambda n: "text")
    monkeypatch.setattr(atspi, "secret_role", lambda n, r, s: r)
    monkeypatch.setattr(atspi, "_hide_text", lambda r, s: False)
    for limit in (6000, 20000):
        out = []
        atspi.text(Node("ж" * 50000), out, set(), [100, 0], limit)
        assert limit <= len("\n".join(out)) <= limit + 1


# ---------------- Windows: one press ----------------

class ComError(Exception):
    def __init__(self, code):
        self.hresult = code - (1 << 32)


def windows_press(errors, role="push button"):
    """a11y_act on an element all of whose patterns exist; errors: pattern method -> HRESULT."""
    pressed = []

    class Pattern:
        CurrentExpandCollapseState = 0

        def __getattr__(self, name):
            def run():
                pressed.append(name)
                if name in errors:
                    raise ComError(errors[name])
            return run
    b = object.__new__(win.WindowsBackend)
    b._run_uia = lambda fn, timeout=30: fn()
    b._uia = lambda: (type("U", (), {"__getattr__": lambda s, n: n})(), None, None)
    b._resolve = lambda window, item: (object(), {"role": role, "name": "Удалить", "_password": False, "x": 1, "y": 1, "w": 9, "h": 9})
    b._pattern = lambda UIA, el, pid, iface: Pattern()
    return b.a11y_act({}, {"path": "1", "role": role}), pressed


@pytest.mark.parametrize("code", [0x80131505, 0x80004005, 0x80040201])  # timeout, E_FAIL, element gone
def test_a_press_that_may_have_worked_is_not_repeated(code):
    r, pressed = windows_press({"Invoke": code})
    assert "result unknown" in r["error"] and pressed == ["Invoke"]


def test_only_a_missing_action_leads_to_the_next(monkeypatch):
    r, pressed = windows_press({"Invoke": 0x80040204})  # UIA_E_NOTSUPPORTED
    assert r == {"ok": True, "action": "toggle"} and pressed == ["Invoke", "Toggle"]


def test_a_disabled_button_is_an_error():
    r, pressed = windows_press({"Invoke": 0x80040200})
    assert "disabled" in r["error"] and pressed == ["Invoke"]


# ---------------- letting go while something hangs ----------------

def test_a_hanging_tool_does_not_keep_the_button_down(fake, monkeypatch):
    monkeypatch.setattr(server, "RELEASE_AFTER", 0.1)
    end, started = threading.Event(), threading.Event()

    def hang():
        started.set()
        end.wait(5)

    async def go():
        t = asyncio.create_task(server.mcp_wrapper(hang)())
        await asyncio.to_thread(started.wait, 5)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        for _ in range(100):
            if ("release_all",) in fake.calls:
                return True
            await asyncio.sleep(0.02)
        return False
    try:
        assert asyncio.run(go())
    finally:
        end.set()


def test_the_watchdog_is_armed_before_the_release(fake, monkeypatch):
    order, got = [], {}
    monkeypatch.setattr(signal, "signal", lambda sig, h: got.__setitem__(sig, h))
    monkeypatch.setattr(server.atexit, "register", lambda f, *a, **k: None)
    monkeypatch.setattr(server, "exit_soon", lambda *a, **k: order.append("watchdog") or threading.Timer(0, lambda: None))
    monkeypatch.setattr(server, "shutdown_release", lambda: order.append("release"))
    server.install_shutdown_handlers()
    with pytest.raises(SystemExit):
        got[signal.SIGTERM](signal.SIGTERM, None)
    assert order[:2] == ["watchdog", "release"]


class Stuck:
    """An X connection whose lock another thread holds."""
    alive = True

    def __init__(self):
        self.lock = threading.RLock()
        t = threading.Thread(target=self.lock.acquire)
        t.start()
        t.join()

    def __getattr__(self, name):
        pytest.fail(f"{name} would wait for ever")


def test_x11_lets_go_through_xdotool_when_the_connection_is_stuck(monkeypatch):
    sent = []
    b = X11Backend.__new__(X11Backend)
    b._xl = Stuck()
    monkeypatch.setattr(x11, "RELEASE_LOCK_WAIT", 0.05)
    monkeypatch.setattr(x11.subprocess, "run", lambda cmd, **k: sent.append(tuple(cmd)))
    b.release_all()
    assert ("xdotool", "mouseup", "1") in sent


def test_x11_a_key_held_by_xdotool_is_let_go(monkeypatch):
    sent = []
    b = X11Backend.__new__(X11Backend)
    monkeypatch.setattr(b, "_x", lambda: None)
    monkeypatch.setattr(x11, "xdo", lambda *a: None)
    monkeypatch.setattr(x11.subprocess, "run", lambda cmd, **k: sent.append(tuple(cmd)))
    b.hold("Right", 100, b.release_all)
    assert ("xdotool", "keyup", "Right") in sent
    sent.clear()
    b.release_all()
    assert ("xdotool", "keyup", "Right") not in sent


# ---------------- the focus check does not read the field ----------------

def test_the_focus_check_reads_no_text(monkeypatch):
    seen = []
    for cls in (X11Backend, WaylandBackend):
        b = object.__new__(cls)
        monkeypatch.setattr(b, "_atspi", lambda w, mode, *a: seen.append((mode, *a)) or {"states": ["focused"]}, raising=False)
        assert b.a11y_focused({}, {"path": "0.1", "role": "entry", "name": "Тема", "ref": "/r"})["states"] == ["focused"]
    assert seen == [("field", "0.1", "entry", "Тема", "/r", "brief")] * 2


# ---------------- app rules between pieces of text ----------------

def test_wtype_looks_at_the_target_between_pieces(monkeypatch):
    ran, b = [], object.__new__(WaylandBackend)
    monkeypatch.setattr(b, "_use_wtype", lambda: True, raising=False)
    monkeypatch.setattr(b, "terminal_paste_combo", lambda: None, raising=False)
    monkeypatch.setattr(b, "_has_data_control", lambda: False, raising=False)
    monkeypatch.setattr(b, "_has", lambda t: False, raising=False)
    monkeypatch.setattr(b, "_run", lambda *a, **k: ran.append(a), raising=False)

    def check():
        if ran:
            raise BackendError("the window is closed to the agent")
    b.check_target = check
    with pytest.raises(BackendError, match="closed to the agent"):
        b.type_text("one\ttwo\tthree")
    assert len(ran) == 1


def test_the_rules_set_that_check(fake, monkeypatch):
    from desktop_control import app_rules
    r = app_rules.AppRules({"DESKTOP_DENY_APPS": "keepassxc"})
    r.attach(fake)
    monkeypatch.setattr(r, "active_app", lambda: "keepassxc")
    with pytest.raises(BackendError):
        fake.check_target()
    fake.wins[0]["app"] = "keepassxc"
    fake.windows()
    with pytest.raises(BackendError):
        fake.window_maximized(fake.wins[0])


def test_backends_have_a_harmless_default():
    assert Backend.check_target() is None


# ---------------- fields that hold a secret ----------------

@pytest.mark.parametrize("label", ["Private key", "Приватный ключ", "Seed phrase", "Сид-фраза", "Мнемоническая фраза", "SMS code",
                                   "Код из СМС", "СМС-код", "Verification code", "Security code", "Backup code", "Резервный код"])
def test_more_names_of_secrets(atspi, label):
    assert atspi.SECRET.search(label)


@pytest.mark.parametrize("label", ["Сидоров", "Код товара", "Postal code", "Номер карты пациента", "Ключевые слова", "Фраза дня"])
def test_ordinary_fields_stay_ordinary(atspi, label):
    assert not atspi.SECRET.search(label)


# ---------------- typing on X11 tells clipboard managers to forget it ----------------

def test_x11_typing_marks_the_clipboard(monkeypatch):
    made, b = [], X11Backend.__new__(X11Backend)

    class Owner:
        def __init__(self, offers, selection):
            made.append((offers, selection))

        def owns(self):
            return True

        def release(self):
            made.append("released")
    sets = []
    monkeypatch.setattr(x11, "XClipOwner", Owner)
    monkeypatch.setattr(b, "_x", lambda: object())
    monkeypatch.setattr(b, "_combo", lambda c: made.append(c))
    monkeypatch.setattr(b, "_active_class", lambda: '"gedit", "Gedit"')
    monkeypatch.setattr(b, "wait_after_paste", lambda s: None)
    monkeypatch.setattr(X11Backend, "_clip_get", staticmethod(lambda sel="clipboard": ("UTF8_STRING", b"old")))
    monkeypatch.setattr(X11Backend, "_clip_set", staticmethod(lambda *a, **k: sets.append(a[0])))
    b.type_text("Привет")
    offers, sel = made[0]
    assert sel == "clipboard" and offers["UTF8_STRING"] == "Привет".encode() and x11.SECRET_HINT in offers
    assert made[1:] == ["ctrl+v", "released"] and sets == [b"old"]


@pytest.mark.live
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the X11 clipboard")
def test_owner_on_a_real_display():
    from desktop_control.clip_owner import ClipOwnerError
    from desktop_control.x_clip import MAX_BYTES, XClipOwner
    text = "Привет 😀".encode()
    for sel in ("clipboard", "primary"):
        o = XClipOwner({"UTF8_STRING": text, x11.SECRET_HINT: b"secret"}, sel)
        targets = x11.run("xclip", "-selection", sel, "-o", "-t", "TARGETS").split()
        assert {"UTF8_STRING", x11.SECRET_HINT, "TARGETS"} == set(targets)
        assert X11Backend._clip_holds(text, sel) and o.owns()
        X11Backend._clip_set(b"other", selection=sel)
        time.sleep(0.1)
        assert not o.owns()
        o.release()
        assert X11Backend._clip_holds(b"other", sel)
    big = b"x" * MAX_BYTES
    o = XClipOwner({"UTF8_STRING": big})
    assert X11Backend._clip_holds(big, "clipboard")
    o.release()
    with pytest.raises(ClipOwnerError):
        XClipOwner({"UTF8_STRING": big + b"x"})
