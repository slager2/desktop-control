"""Server tools exercised through a fake backend: no display, runs on every OS.

What these tests need from `desktop_control.server`:

    set_backend(backend: Backend | None) -> None
        Use this backend for every tool from now on and reset all cached state (current view,
        last ui_find items, pause flag, last-action time). None means "auto-detect again on next
        use" (desktop_control.backends.detect()). Importing the server must NOT touch the display
        or call detect(); the backend is resolved lazily on first use.
    SHOT_WIDTH: int          screenshot width (env DESKTOP_SHOT_WIDTH, default 1366)
    make_view / to_real / to_shot   see test_coords.py
    view() -> dict           the current view (picked on first use, refreshed by screenshot())

The tool functions stay plain callables after @mcp.tool (FastMCP returns the function), with the
same names and parameters as today: screenshot, zoom, cursor_position, click, move_mouse, drag,
scroll, type_text, key, list_windows, focus_window, launch, ui_find, ui_click, ui_set_text,
read_text, batch, wait, resume, doctor. A tool returns str, or [str, Image] when look=True; errors
are raised as exceptions. The human-takeover guard must treat Backend.idle_ms() == None as
"cannot tell" and never block.
"""
from __future__ import annotations

import io
import re

import pytest
from conftest import FAKE_H, FAKE_W, NoA11yBackend
from PIL import Image as PILImage

import desktop_control.server as server


def view_for_fake():
    return server.make_view({"left": 0, "top": 0, "width": FAKE_W, "height": FAKE_H}, server.SHOT_WIDTH)


def real(x, y):
    return server.to_real(view_for_fake(), x, y)


def calls(fake, name):
    return [c for c in fake.calls if c[0] == name]


def images(result):
    """Decode every mcp Image in a tool result to PIL."""
    from mcp.server.fastmcp import Image

    parts = result if isinstance(result, (list, tuple)) else [result]
    return [PILImage.open(io.BytesIO(p.data)) for p in parts if isinstance(p, Image)]


def text_of(result):
    parts = result if isinstance(result, (list, tuple)) else [result]
    return "\n".join(p for p in parts if isinstance(p, str))


# ---------- looking ----------

def test_screenshot_is_scaled_to_shot_width(fake):
    imgs = images(server.screenshot())
    assert len(imgs) == 1
    w, h = imgs[0].size
    assert w == min(server.SHOT_WIDTH, FAKE_W)
    assert w / h == pytest.approx(FAKE_W / FAKE_H, rel=0.01)


def test_zoom_grabs_real_rectangle(fake):
    server.screenshot()
    server.zoom(10, 20, 110, 70)
    g = calls(fake, "grab")[-1]
    (x0, y0), (x1, y1) = real(10, 20), real(110, 70)
    assert g[1:] == (x0, y0, x1 - x0, y1 - y0)


def test_cursor_position_in_shot_coords(fake):
    fake.pos = real(300, 150)
    assert server.cursor_position().replace(" ", "") == "300,150"


# ---------- mouse ----------

def test_click_maps_coordinates(fake):
    server.click(100, 50)
    c = calls(fake, "click")[-1]
    assert c[1:3] == real(100, 50)
    assert c[3] == "left" and c[4] == 1 and c[5] == []


def test_click_options(fake):
    server.click(10, 10, button="right", clicks=2, modifiers="ctrl+shift")
    c = calls(fake, "click")[-1]
    assert c[3] == "right" and c[4] == 2 and sorted(c[5]) == ["ctrl", "shift"]


def test_click_rejects_bad_button(fake):
    with pytest.raises(Exception):
        server.click(10, 10, button="side")
    assert not calls(fake, "click")


def test_move_mouse(fake):
    server.move_mouse(683, 384)
    assert calls(fake, "move")[-1][1:] == real(683, 384)


def test_drag_presses_and_releases(fake):
    server.drag(10, 10, 200, 100)
    btn = calls(fake, "button")
    assert btn[0][2] is True and btn[-1][2] is False
    assert calls(fake, "move")[-1][1:] == real(200, 100)


def test_scroll(fake):
    server.scroll(50, 60, direction="up", amount=3)
    assert calls(fake, "scroll")[-1] == ("scroll", *real(50, 60), "up", 3)


# ---------- keyboard ----------

def test_type_text_unicode(fake):
    server.type_text("Привет 123 — ✓")
    assert calls(fake, "type_text")[-1] == ("type_text", "Привет 123 — ✓")


def test_type_text_enter(fake):
    server.type_text("abc", enter=True)
    assert calls(fake, "type_text")[-1] == ("type_text", "abc")
    assert calls(fake, "keys")[-1][1][-1] == "Return"


def test_key_canonicalises(fake):
    server.key("ctrl+L Down enter")
    assert calls(fake, "keys")[-1] == ("keys", ["ctrl+l", "Down", "Return"])  # letters lowercased


def test_key_repeat(fake):
    server.key("Down", repeat=3)
    pressed = [k for c in calls(fake, "keys") for k in c[1]]
    assert pressed == ["Down", "Down", "Down"]


def test_key_bad_modifier_raises_and_sends_nothing(fake):
    with pytest.raises(Exception, match="modifier"):
        server.key("foo+l")
    assert not calls(fake, "keys")


# ---------- windows & apps ----------

def test_list_windows(fake):
    out = server.list_windows()
    assert "Mozilla Firefox" in out and "Терминал" in out


def test_focus_window_by_title_part(fake):
    server.focus_window("термин")
    assert calls(fake, "focus")[-1] == ("focus", "0x2")


def test_focus_window_unknown(fake):
    with pytest.raises(Exception):
        server.focus_window("нет такого окна xyz")
    assert not calls(fake, "focus")


def test_launch(fake):
    out = server.launch("gedit")
    assert calls(fake, "launch")[-1][1] == "gedit"
    assert isinstance(out, str)


# ---------- accessibility ----------

def test_ui_find_gives_the_place_only_of_twins(fake):
    out = server.ui_find("сохр")
    assert "Сохранить" in out and "@" not in out
    assert calls(fake, "a11y_tree")[-1][1] == "0x1"  # active window by default
    fake.items.append({**fake.items[0], "x": 600, "path": "0/9"})
    cx, cy = server.to_shot(view_for_fake(), 600 + 40, 100 + 15)
    assert f"@{cx},{cy}" in server.ui_find("сохр")


def test_ui_click_uses_accessible_action(fake):
    server.ui_find("Сохранить")
    server.ui_click(1)
    assert calls(fake, "a11y_act")[-1] == ("a11y_act", "0x1", "0/1")


def test_ui_numbers_expire_after_an_action(fake):
    server.ui_find("Сохранить")
    server.ui_click(1)
    with pytest.raises(Exception):
        server.ui_click(1)


def test_ui_click_out_of_range(fake):
    server.ui_find("Сохранить")
    with pytest.raises(Exception):
        server.ui_click(5)


def test_ui_set_text(fake):
    server.ui_find(role="entry")
    out = server.ui_set_text(1, "Привет 123")
    assert calls(fake, "a11y_set_text")[-1] == ("a11y_set_text", "0x1", "0/2", "Привет 123")
    assert isinstance(out, str)


def test_ui_find_without_a11y_raises_readable_error(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    server.set_backend(NoA11yBackend())
    try:
        with pytest.raises(Exception, match="not supported|screenshot"):
            server.ui_find("x")
    finally:
        server.set_backend(None)


def test_read_text(fake):
    assert "фейкового" in server.read_text()


# ---------- control ----------

def test_batch_runs_in_order_and_stops_on_error(fake):
    out = server.batch([
        {"tool": "click", "x": 10, "y": 10},
        {"tool": "type_text", "text": "привет"},
        {"tool": "key", "combo": "bad+x"},
        {"tool": "type_text", "text": "не должно"},
    ], look=False)
    assert [c[0] for c in fake.calls if c[0] in ("click", "type_text")] == ["click", "type_text"]
    assert re.search(r"3\..*ERROR", text_of(out))


def test_batch_rejects_non_batchable_tool(fake):
    # the whole batch is validated before any step runs, so this is an error, not a log line
    with pytest.raises(Exception, match="launch"):
        server.batch([{"tool": "launch", "app": "rm"}], look=False)
    assert not calls(fake, "launch")


def test_look_returns_screenshot(fake):
    out = server.click(5, 5, look=True)
    assert len(images(out)) == 1


def test_doctor_includes_backend_rows(fake):
    out = server.doctor()
    assert "fake backend" in out and "fake optional" in out
