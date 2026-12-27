"""Where the COSMIC parts meet: the picture of a monitor that is gone, and whose windows need an app id."""
import os
import socket
import sys

import pytest
from PIL import Image

from desktop_control import app_rules, wl_clip_owner, wl_idle, wl_wire
from desktop_control.backends import wayland
from desktop_control.backends.base import BackendError


@pytest.fixture
def be(monkeypatch):
    b = wayland.WaylandBackend.__new__(wayland.WaylandBackend)
    b._shot_method = "portal"
    b._mon_cache = None
    monkeypatch.setattr(b, "_full_shot", lambda skip=None: Image.new("RGB", (100, 100), "white"), raising=False)
    return b


def _screens(monkeypatch, b, *mons):
    monkeypatch.setattr(b, "monitors", lambda: wayland.bbox(
        [{"left": x, "top": y, "width": w, "height": h} for x, y, w, h in mons]), raising=False)


def test_fallback_shot_of_a_removed_monitor_is_an_error(be, monkeypatch):
    _screens(monkeypatch, be, (0, 0, 100, 100))
    with pytest.raises(BackendError, match="outside"):
        be.grab(100, 0, 50, 50)


def test_fallback_shot_of_a_gap_between_monitors_is_an_error(be, monkeypatch):
    _screens(monkeypatch, be, (0, 0, 50, 50), (50, 50, 50, 50))
    with pytest.raises(BackendError, match="outside"):
        be.grab(60, 0, 20, 20)


def test_fallback_shot_that_touches_a_monitor_still_works(be, monkeypatch):
    _screens(monkeypatch, be, (0, 0, 100, 100))
    img = be.grab(90, 90, 20, 20)
    assert img.size == (20, 20) and img.getpixel((0, 0)) == (255, 255, 255)


@pytest.mark.parametrize("compositor, sent", [("cosmic", True), ("kde", False), ("sway", False), ("hyprland", False)])
def test_only_cosmic_windows_are_looked_up_by_app_id(monkeypatch, compositor, sent):
    b = wayland.WaylandBackend.__new__(wayland.WaylandBackend)
    monkeypatch.setattr(b, "compositor", compositor, raising=False)
    seen = {}
    monkeypatch.setattr(wayland, "atspi_call", lambda argv, stdin, env, timeout: seen.update(env) or {})
    monkeypatch.setattr(b, "windows", lambda: [
        {"id": "1", "title": "t", "app": "org.good.Files"}, {"id": "2", "title": "t", "app": "org.bad.Files"},
        {"id": "3", "title": "other", "app": "org.kde.kate"}], raising=False)
    b._atspi({"x": 0, "y": 0, "w": 9, "h": 9, "pid": 0, "title": "t", "app": "org.good.Files"}, "tree")
    assert ("ATSPI_APP_ID" in seen) is sent
    assert seen.get("ATSPI_NAMESAKES") == ("org.bad.Files" if sent else None)


@pytest.mark.parametrize("error, hint", [("window not found in AT-SPI", True), ('ambiguous window "t" in AT-SPI (2 matches)', False)])
def test_no_atspi_hint_only_when_the_window_is_missing(monkeypatch, error, hint):
    b = wayland.WaylandBackend.__new__(wayland.WaylandBackend)
    monkeypatch.setattr(b, "_atspi", lambda *a, **k: {"error": error}, raising=False)
    with pytest.raises(BackendError) as e:
        b.a11y_tree({})
    assert ("has no AT-SPI" in str(e.value)) is hint


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="passes file descriptors as Wayland does")
def test_every_fd_of_a_full_message_arrives():
    """libwayland sends up to 28 fds at once: a clipboard of 28 types read in one go loses none."""
    ours, theirs = socket.socketpair()
    c = wl_wire.Connection.__new__(wl_wire.Connection)
    c.sock, c.buf, c.fds = ours, b"", []
    r, w = os.pipe()
    try:
        socket.send_fds(theirs, [b"\0"], [w] * 28)
        c.pump()
        assert len(c.fds) == 28
    finally:
        for fd in (r, w, *c.fds):
            os.close(fd)
        ours.close()
        theirs.close()


def test_clipboard_protocol_is_asked_again_after_no_answer(monkeypatch):
    b = wayland.WaylandBackend.__new__(wayland.WaylandBackend)
    monkeypatch.setattr(b, "compositor", "cosmic", raising=False)
    b._data_ctrl_ok = None
    answers = iter([None, True])
    monkeypatch.setattr(wayland, "data_control_supported", lambda *a, **k: next(answers))
    assert [b._has_data_control() for _ in range(3)] == [False, True, True]


def test_clipboard_protocol_unknown_without_a_compositor(monkeypatch):
    def refuse(*a, **k):
        raise wl_wire.Refused("nobody listens")
    monkeypatch.setattr(wl_clip_owner, "Connection", refuse)
    assert wl_clip_owner.data_control_supported() is None


@pytest.mark.parametrize("compositor, writes", [("sway", 1), ("kde", 1), ("gnome", 1), ("cosmic", 2)])
def test_dotool_double_click_is_one_write_outside_cosmic(monkeypatch, compositor, writes):
    b = wayland.WaylandBackend.__new__(wayland.WaylandBackend)
    sent = []
    for name, value in {"compositor": compositor, "cursor_is_real": True, "move": lambda *a: None,
                        "check_stop": lambda: None, "_check_spot": lambda: None, "_vptr": lambda: None,
                        "_has": lambda t: t == "dotool", "_dotool": lambda *lines: sent.append(lines)}.items():
        monkeypatch.setattr(wayland.WaylandBackend, name, value if name in ("compositor", "cursor_is_real")
                            else staticmethod(value), raising=False)
    b.click(5, 5, clicks=2)
    assert len(sent) == writes and [c for w in sent for c in w] == ["click left"] * 2


def test_idle_since_connecting_does_not_date_the_last_input():
    """The first `idled` comes 200 ms after the request, however long the human has been away."""
    now = [10.0]
    st = wl_idle.IdleTrackerState(200, clock=lambda: now[0])
    now[0] = 10.2
    st.on_idled()
    now[0] = 10.3
    assert st.idle_ms() is None
    st.on_resumed()
    assert st.idle_ms() == 0
    now[0] = 11.0
    st.on_idled()
    assert st.idle_ms() == 200


def test_clipboard_comes_back_when_wl_copy_fails_after_setting_it(monkeypatch):
    b = wayland.WaylandBackend.__new__(wayland.WaylandBackend)
    board = [b"USER DATA"]

    def copy(data, *a, **k):
        board[0] = data
        if data == b"agent text":
            raise BackendError("wl-copy timed out")
    for name, value in {"_clip_get": lambda sel: ("text/plain", b"USER DATA"), "_has_data_control": lambda: False,
                        "_clip_set": copy, "_sensitive": lambda: [], "_has": lambda t: True,
                        "_run": lambda *a, **k: board[0]}.items():
        monkeypatch.setattr(b, name, value, raising=False)
    with pytest.raises(BackendError, match="timed out"):
        b._paste_plan([("text", "agent text")], "ctrl+v")
    assert board == [b"USER DATA"]


def test_a_denied_script_does_not_close_its_interpreter(monkeypatch, tmp_path):
    monkeypatch.setattr(app_rules.sys, "platform", "linux")
    monkeypatch.setattr(app_rules.desktop_entry, "APP_DIRS", [str(tmp_path)])
    (tmp_path / "printers.desktop").write_text("[Desktop Entry]\nName=Printers\nExec=python3 /opt/p.py\n")
    (tmp_path / "org.x.Vault.desktop").write_text("[Desktop Entry]\nName=Vault\nExec=x-vault\n")
    rules = app_rules.AppRules({"DESKTOP_DENY_APPS": "printers,org.x.Vault"})
    rules.check_launch("python3 my.py")
    for closed in ("printers", "x-vault"):
        with pytest.raises(BackendError):
            rules.check_launch(closed)
