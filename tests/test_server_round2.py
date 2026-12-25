"""Server behaviour added in the second review round: background-window Enter, Chromium OCR
region, batch settle, read_text paging, multi-monitor list_windows, screenshot crop, label
placement. Fake backend only, no display."""
from __future__ import annotations

import time

import pytest
from test_server_fake import calls, images, text_of
from test_server_more import TWO_MONITORS

import desktop_control.server as server


def ocr_boxes(monkeypatch, n=1):
    seen = []

    def read(img):
        seen.append(img.size)
        return [{"text": f"слово{i}", "score": 0.9, "x": 5, "y": 6 + i * 12, "w": 30, "h": 10} for i in range(n)]

    monkeypatch.setattr(server.OCR, "available", lambda: True)
    monkeypatch.setattr(server.OCR, "read", read)
    return seen


# ---------- ui_set_text(enter=True) in a background window ----------

def test_ui_set_text_enter_focuses_background_window_first(fake):
    server.ui_find(role="entry", window="Терминал")
    out = server.ui_set_text(1, "ls", enter=True)
    names = [c[0] for c in fake.calls]
    assert ("focus", "0x2") in fake.calls
    assert names.index("focus") < names.index("keys")
    assert calls(fake, "keys")[-1] == ("keys", ["Return"]) and "+ Enter" in out


def test_ui_set_text_enter_skipped_when_window_wont_activate(fake):
    fake.focus_sticks = False
    server.ui_find(role="entry", window="Терминал")
    out = server.ui_set_text(1, "ls", enter=True)
    assert calls(fake, "a11y_set_text") and not calls(fake, "keys")
    assert "Enter was NOT pressed" in out and "Терминал" in out


def test_ui_set_text_enter_active_window_no_refocus(fake):
    server.ui_find(role="entry")
    server.ui_set_text(1, "x", enter=True)
    assert not calls(fake, "focus") and calls(fake, "keys")


# ---------- Chromium OCR region ----------

ENTRY = {"path": "0/2", "role": "entry", "name": "Адресная строка", "states": [], "x": 100, "y": 40, "w": 900, "h": 30}


def chrome(fake, items):
    fake.wins[0].update(app="google-chrome", title="Новая вкладка - Google Chrome")
    fake.items = items


def test_chromium_decided_by_app_not_title(fake, monkeypatch):
    seen = ocr_boxes(monkeypatch)
    fake.wins[0].update(app="firefox", title="Google Chrome tips - Mozilla Firefox")
    fake.items = [dict(ENTRY)]
    server.screenshot(marks=True)
    assert not seen


def test_chromium_vertical_tabs_do_not_move_toolbar(fake, monkeypatch):
    seen = ocr_boxes(monkeypatch)
    tabs = [{"path": f"t{i}", "role": "page tab", "name": f"tab{i}", "states": [], "x": 0, "y": 100 + 40 * i,
             "w": 200, "h": 30} for i in range(10)]
    chrome(fake, tabs + [dict(ENTRY)])
    out = server.screenshot(marks=True)
    assert seen and calls(fake, "grab")[-1][2] == 70
    assert "OCR" in text_of(out)


def test_chromium_default_toolbar_height_without_entry(fake, monkeypatch):
    ocr_boxes(monkeypatch)
    chrome(fake, [{"path": "b", "role": "push button", "name": "Назад", "states": [], "x": 5, "y": 40, "w": 30, "h": 30}])
    server.screenshot(marks=True)
    assert calls(fake, "grab")[-1][2] == 90


def test_chromium_page_in_tree_means_no_ocr_even_with_few_items(fake, monkeypatch):
    seen = ocr_boxes(monkeypatch)
    link = {"path": "0/9", "role": "link", "name": "Войти", "states": [], "x": 300, "y": 400, "w": 60, "h": 20}
    chrome(fake, [dict(ENTRY), link])
    server.screenshot(marks=True)
    assert not seen


def test_chromium_merged_marks_capped(fake, monkeypatch):
    ocr_boxes(monkeypatch, n=40)
    buttons = [{"path": f"b{i}", "role": "push button", "name": f"b{i}", "states": [], "x": 5 + i, "y": 5, "w": 1,
                "h": 20} for i in range(100)]
    chrome(fake, buttons + [dict(ENTRY)])
    server.screenshot(marks=True)
    assert len(server._state["tree"]["items"]) == server.MAX_MARKS


# ---------- batch settle ----------

def test_batch_keeps_full_settle_for_focus_window(fake, monkeypatch):
    used = []
    real = server.S.wait_for_settle
    monkeypatch.setattr(server.S, "wait_for_settle", lambda g, b, p, **kw: used.append(p) or real(g, b, p, **kw))
    server.batch([{"tool": "focus_window", "window": "Терминал"}, {"tool": "click", "x": 1, "y": 1}], look=False)
    assert used[0] == server.S.PROFILES["focus_window"]
    assert used[1].max_ms == server.S.BATCH_MAX_MS < used[0].max_ms


# ---------- read_text paging ----------

def test_read_text_pages(fake, monkeypatch):
    monkeypatch.setattr(fake, "a11y_text", lambda w: "щ" * 100)
    out = server.read_text(limit=30)
    assert out.count("щ") == 30 and "shown 30 of 100 characters" in out and "read_text(offset=30)" in out
    out = server.read_text(window="Firefox", offset=90, limit=30)
    assert out.count("щ") == 10 and "continue with" not in out and "starting at 90" in out
    assert "cut off" not in out
    assert "read_text(window=\"Firefox\", offset=40)" in server.read_text(window="Firefox", offset=10, limit=30)


def test_read_text_flags_backend_cap(fake, monkeypatch):
    monkeypatch.setattr(fake, "a11y_text", lambda w: "б" * server.TEXT_CAP)
    out = server.read_text()
    assert "cut off" in out and "shown" not in out


def test_read_text_short_text_unchanged(fake):
    assert server.read_text() == '"Mozilla Firefox":\nПривет из фейкового окна'


# ---------- guard ----------

def test_guard_skips_cursor_when_not_real(fake, monkeypatch):
    fake.idle = None
    fake.cursor_is_real = False
    server._state.update(t_act=time.monotonic(), last_pos=(0, 0))
    monkeypatch.setattr(fake, "cursor", lambda: pytest.fail("cursor() must not be called"))
    server.guard()


# ---------- list_windows with several monitors ----------

def test_list_windows_tags_monitor_and_uses_its_frame(fake):
    fake.mons = TWO_MONITORS
    fake.wins[1].update(x=2000, y=100, w=800, h=600)
    fake.pos = (100, 100)
    out = server.list_windows()
    head, *rows = out.splitlines()
    assert "[mon N]" in head and "monitor 1" in head
    term = next(r for r in rows if "Терминал" in r)
    k = 1366 / 1920
    assert "[mon 2]" in term and f"[{round(80 * k)},{round(100 * k)} {round(800 * k)}x{round(600 * k)}]" in term
    assert "[mon 1]" in next(r for r in rows if "Firefox" in r)


def test_list_windows_all_screens_view_keeps_global_frame(fake):
    fake.mons = TWO_MONITORS
    fake.wins[1].update(x=2000, y=100, w=800, h=600)
    server.screenshot(monitor=0)
    out = server.list_windows()
    term = next(r for r in out.splitlines() if "Терминал" in r)
    k = server.view()["k"]
    assert "[mon 2]" in term and f"[{round(2000 * k)},{round(100 * k)} " in term


def test_list_windows_single_monitor_has_no_tag(fake):
    assert "[mon" not in server.list_windows()


# ---------- screenshot crop ----------

def test_screenshot_crop_keeps_full_frame_coordinates(fake):
    fake.pos = (300, 200)  # shot (150, 100)
    out = server.screenshot(x0=300, y0=150, x1=100, y1=50)
    img = images(out)[0]
    assert img.size == (200, 100)
    assert "crop (100,50)-(300,150), coordinates as on the full screenshot" in text_of(out)
    px = [img.getpixel((50 + dx, 50))[0] for dx in range(-12, 13)]
    assert max(px) > 150  # the cursor cross, drawn at its full-frame spot
    server.click(150, 100)
    assert calls(fake, "click")[-1][1:3] == (300, 200)


def test_screenshot_crop_clipped_and_rejected(fake):
    img = images(server.screenshot(x0=1300, y0=700, x1=5000, y1=5000))[0]
    assert img.size == (66, 68)
    with pytest.raises(Exception, match="crop"):
        server.screenshot(x0=2000, y0=10, x1=3000, y1=20)


def test_screenshot_crop_with_marks_and_grid(fake):
    out = server.screenshot(marks=True, grid=True, x0=150, y0=0, x1=450, y1=120)
    assert images(out)[0].size == (300, 120)
    assert "Сохранить" in text_of(out)


def test_draw_grid_labels_follow_crop_offset():
    from PIL import Image

    img = Image.new("RGB", (120, 60), (0, 0, 0))
    server.draw_grid(img, ox=150, oy=0)
    assert img.getpixel((50, 30)) != (0, 0, 0)  # the x=200 line sits 50 px into the crop
    assert img.getpixel((49, 30)) == (0, 0, 0)


# ---------- label placement ----------

def test_place_label_default_top_left():
    assert server.place_label((10, 10, 100, 40), (12, 14), []) == (10, 10, 22, 24)


def test_place_label_falls_back_to_bottom_left_then_right():
    taken = [(10, 10, 22, 24)]
    assert server.place_label((10, 10, 100, 40), (12, 14), taken) == (10, 26, 22, 40)
    taken.append((10, 26, 22, 40))
    assert server.place_label((10, 10, 100, 40), (12, 14), taken) == (101, 10, 113, 24)


def test_place_label_stays_inside_the_image():
    taken = [(10, 10, 22, 24), (10, 26, 22, 40)]
    assert server.place_label((10, 10, 100, 40), (12, 14), taken, 113) == (101, 10, 113, 24)
    assert server.place_label((10, 10, 100, 40), (12, 14), taken, 112) is None


def test_place_label_gives_up_when_all_spots_taken():
    taken = [(0, 0, 200, 50)]
    assert server.place_label((10, 10, 100, 40), (12, 14), taken) is None


def test_draw_marks_dense_items_skip_colliding_labels(fake):
    from PIL import Image

    server.screenshot()
    items = [{"x": 100, "y": 100, "w": 20, "h": 20} for _ in range(5)]  # identical boxes
    img = Image.new("RGB", (1366, 768), (0, 0, 0))
    server.draw_marks(img, items)  # must not raise; at most three labels fit
