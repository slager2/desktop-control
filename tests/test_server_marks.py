"""marks=True with look=True on actions: a fresh numbered list, valid for the next ui_click."""
from __future__ import annotations

import pytest

import desktop_control.server as server


@pytest.mark.parametrize("tool,args", [("click", (5, 5)), ("key", ("Tab",)), ("type_text", ("x",)),
                                       ("scroll", (5, 5)), ("focus_window", ("Терминал",))])
def test_marks_with_look_returns_numbered_list_valid_for_ui_click(fake, tool, args):
    out = getattr(server, tool)(*args, look=True, marks=True)
    assert isinstance(out, list) and len(out) == 2
    assert '1. push button "Сохранить"' in out[0]
    server.ui_click(1)
    assert ("a11y_act", "0x1", "0/1") in fake.calls or ("a11y_act", "0x2", "0/1") in fake.calls


def test_marks_without_look_does_not_load_the_tree(fake):
    fake.calls.clear()
    server.click(5, 5, marks=True)
    assert not [c for c in fake.calls if c[0] == "a11y_tree"]
    with pytest.raises(Exception, match="stale"):
        server.ui_click(1)


def test_ui_click_marks(fake):
    server.ui_find()
    out = server.ui_click(1, look=True, marks=True)
    assert '2. entry "Поиск"' in out[0]
    server.ui_click(2)


def test_marks_schema_is_optional_bool():
    import inspect
    for name in ("click", "ui_click", "key", "type_text", "focus_window", "scroll"):
        p = inspect.signature(getattr(server, name)).parameters["marks"]
        assert p.default is False and p.annotation in (bool, "bool")



def test_screenshot_marks_reads_the_window_list_once(fake, monkeypatch):
    n = []
    real = fake.windows
    monkeypatch.setattr(fake, "windows", lambda: n.append(1) or real())
    out = server.screenshot(marks=True)
    assert 'active window: "Mozilla Firefox"' in out[0]
    assert len(n) == 1


def test_font_is_cached():
    assert server.font(12) is server.font(12)
    assert server.font(11) is not server.font(12)


def test_screenshot_downscale_bicubic_zoom_lanczos(fake, monkeypatch):
    from PIL import Image as PILImage
    used = []
    real = PILImage.Image.resize

    def spy(self, size, resample=None, *a, **kw):
        used.append(resample)
        return real(self, size, resample, *a, **kw)
    monkeypatch.setattr(PILImage.Image, "resize", spy)
    server.screenshot()
    assert used[-1] == PILImage.BICUBIC
    server.zoom(0, 0, 100, 50)
    assert used[-1] == PILImage.LANCZOS
