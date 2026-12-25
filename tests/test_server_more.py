"""More server behaviour through the fake backend: takeover guard, view sizing, OCR merging,
multi-monitor, batch semantics, ui_* edge cases. No display needed."""
from __future__ import annotations

import enum
import time

import pytest
from test_server_fake import calls, images, text_of

import desktop_control.ocr as ocr
import desktop_control.server as server

OCR_BOX = {"text": "Файл", "score": 0.9, "x": 5, "y": 6, "w": 30, "h": 10}


@pytest.fixture
def fake_ocr(monkeypatch):
    """OCR that always 'sees' one word at (5, 6) of whatever image it gets."""
    seen = []

    def read(img):
        seen.append(img.size)
        return [dict(OCR_BOX)]

    monkeypatch.setattr(server.OCR, "available", lambda: True)
    monkeypatch.setattr(server.OCR, "read", read)
    return seen


TWO_MONITORS = [
    {"left": 0, "top": 0, "width": 3840, "height": 1080},
    {"left": 0, "top": 0, "width": 1920, "height": 1080},
    {"left": 1920, "top": 0, "width": 1920, "height": 1080},
]


# ---------- human takeover guard ----------

def test_guard_idle_shorter_than_since_last_action_pauses(fake):
    server.click(10, 10)
    server._state["t_act"] = time.monotonic() - 5
    fake.idle = 100  # someone touched the machine 0.1 s ago
    with pytest.raises(Exception, match="Paused"):
        server.click(10, 10)
    assert server._state["paused"]
    with pytest.raises(Exception, match="resume"):
        server.key("Return")  # stays paused even if idle looks fine now
    assert len(calls(fake, "click")) == 1 and not calls(fake, "keys")


def test_guard_idle_matching_our_own_input_passes(fake):
    server.click(10, 10)
    server._state["t_act"] = time.monotonic() - 5
    fake.idle = 5000
    server.click(10, 10)
    assert len(calls(fake, "click")) == 2


def test_guard_cursor_fallback(fake):
    fake.idle = None
    server.click(10, 10)
    server.click(12, 12)  # small own moves are fine
    fake.pos = (fake.pos[0] + 300, fake.pos[1])  # the human moved the mouse
    with pytest.raises(Exception, match="Paused"):
        server.click(10, 10)
    assert len(calls(fake, "click")) == 2


def test_resume_lifts_pause(fake):
    fake.idle = 0
    server.click(10, 10)
    server._state["t_act"] = time.monotonic() - 3
    with pytest.raises(Exception):
        server.click(10, 10)
    fake.idle = 5000  # resume refuses while the human is still active (< 3 s idle)
    assert server.resume()
    assert not server._state["paused"]
    server.click(10, 10)
    assert len(calls(fake, "click")) == 2


def test_guard_ignores_input_after_watch_window(fake):
    fake.idle = 0
    server.click(10, 10)
    # no tool call of any kind for longer than the window: a new task starts
    server._state["t_act"] = server._state["t_call"] = time.monotonic() - server.WATCH_SECONDS - 1
    server.click(10, 10)  # the human chatting between turns is not a takeover
    assert len(calls(fake, "click")) == 2


def test_blind_guard_note_once(fake):
    fake.cursor_is_real = False
    first = server.click(10, 10)
    second = server.click(10, 10)
    assert "does not work" in first and "does not work" not in second
    assert "pause on takeover" in server.doctor()


def test_no_guard_note_when_cursor_is_real(fake):
    assert "does not work" not in server.click(10, 10)


# ---------- view sizing ----------

@pytest.mark.parametrize("w, h", [(1080, 1920), (1440, 2560), (1920, 2160), (2560, 2880), (1366, 1700)])
def test_make_view_caps_long_edge(w, h):
    v = server.make_view({"left": 0, "top": 0, "width": w, "height": h}, 1366)
    assert round(w * v["k"]) <= 1366
    assert max(round(w * v["k"]), round(h * v["k"])) <= server.MAX_EDGE
    assert w * h * v["k"] ** 2 <= server.MAX_PIXELS
    assert v["k"] <= 1.0


@pytest.mark.parametrize("w, h", [(0, 1080), (1920, 0), (-5, -5)])
def test_make_view_degenerate_rect(w, h):
    assert server.make_view({"left": 0, "top": 0, "width": w, "height": h}, 1366)["k"] == 1.0


def test_make_view_pixel_cap_follows_setting(monkeypatch):
    monkeypatch.setattr(server, "MAX_PIXELS", 3_750_000)
    monkeypatch.setattr(server, "MAX_EDGE", 2576)
    v = server.make_view({"left": 0, "top": 0, "width": 1080, "height": 1920}, 2000)
    assert v["k"] == 1.0


def test_portrait_screenshot_fits_vision_limit(fake):
    fake.mons = [{"left": 0, "top": 0, "width": 1440, "height": 2560}] * 2
    img = images(server.screenshot())[0]
    assert max(img.size) <= server.MAX_EDGE
    assert img.width / img.height == pytest.approx(1440 / 2560, rel=0.01)


def test_pick_view_two_monitors_follows_cursor(fake):
    fake.mons = TWO_MONITORS
    fake.pos = (2500, 500)
    v = server.pick_view(None)
    assert v["monitor"] == 2 and v["left"] == 1920
    fake.pos = (100, 100)
    assert server.pick_view(None)["monitor"] == 1
    assert server.pick_view(0)["w"] == 3840
    with pytest.raises(Exception, match="monitor"):
        server.pick_view(3)


def test_focus_window_switches_monitor(fake):
    """focus_window keeps the coordinate frame; the NEXT screenshot() comes from the window's monitor."""
    fake.mons = TWO_MONITORS
    fake.wins[1].update(x=2000, y=100, w=800, h=600)
    fake.pos = (100, 100)
    server.screenshot()
    assert server.view()["monitor"] == 1
    out = server.focus_window("Терминал")
    assert server.view()["monitor"] == 1  # old coordinates stay valid until the next screenshot
    assert "monitor 2" in out
    server.screenshot()
    assert server.view()["monitor"] == 2
    server.focus_window("Firefox")  # window at x=0 -> back to monitor 1, on the next screenshot
    assert server.view()["monitor"] == 2
    server.screenshot()
    assert server.view()["monitor"] == 1


def test_focus_window_with_marks_shows_the_windows_monitor(fake):
    fake.mons = TWO_MONITORS
    fake.wins[1].update(x=2000, y=100, w=800, h=600)
    fake.pos = (100, 100)
    server.screenshot()
    out = server.focus_window("Терминал", look=True, marks=True)
    assert server.view()["monitor"] == 2 and "are now of monitor 2" in out[0]
    v = server.view()
    assert [c for c in fake.calls if c[0] == "grab"][-1][1:] == (v["left"], v["top"], v["w"], v["h"])


def test_resume_takes_the_pointer_where_the_human_left_it(fake):
    """No idle clock (Hyprland, KDE): the next action must not pause again at once."""
    server.click(10, 10)
    fake.pos = (900, 700)
    with pytest.raises(server.BackendError, match="Paused"):
        server.click(10, 10)
    server.resume()
    assert "clicked" in server.click(10, 10)


def test_batch_names_an_unexpected_parameter(fake):
    with pytest.raises(server.BackendError, match="unexpected parameter foo"):
        server.batch([{"tool": "click", "x": 1, "y": 1, "foo": 2}])


def test_focus_window_keeps_all_screens_view(fake):
    fake.mons = TWO_MONITORS
    fake.wins[1].update(x=2000, y=100, w=800, h=600)
    server.screenshot(monitor=0)
    server.focus_window("Терминал")
    assert server.view()["monitor"] == 0


# ---------- zoom ----------

def test_zoom_thin_region_is_capped(fake):
    server.screenshot()
    img = images(server.zoom(0, 0, 2, 760))[0]  # 4 x 1520 real pixels
    assert max(img.size) <= server.MAX_EDGE
    assert min(img.size) >= 1


def test_zoom_upscale_at_most_4x(fake):
    server.screenshot()
    img = images(server.zoom(0, 0, 5, 5))[0]  # 10 x 10 real pixels
    assert img.size == (40, 40)


def test_zoom_size_pure():
    assert server.zoom_size(350, 100) == (700, 200)
    assert server.zoom_size(2000, 100) == (server.MAX_EDGE, round(100 * server.MAX_EDGE / 2000))
    w, h = server.zoom_size(1, 5000)
    assert h <= server.MAX_EDGE and w >= 1


# ---------- OCR ----------

def test_load_ocr_uses_clamped_origin(fake, fake_ocr):
    t = server.load_ocr(region=(-100, -50, 400, 300))
    assert calls(fake, "grab")[-1] == ("grab", 0, 0, 300, 250)
    it = t["items"][0]
    assert (it["x"], it["y"]) == (5, 6)


def test_ui_click_ocr_item_left_and_right(fake, fake_ocr):
    server.screenshot()
    server.find_text("Файл")
    server.ui_click(1)
    assert calls(fake, "click")[-1][1:5] == (5 + 15, 6 + 5, "left", 1)
    server.find_text("Файл")
    out = server.ui_click(1, button="right")
    assert calls(fake, "click")[-1][1:5] == (20, 11, "right", 1)
    assert "right" in out
    assert not calls(fake, "a11y_act")


def test_ui_set_text_refuses_ocr_item(fake, fake_ocr):
    server.find_text("Файл")
    with pytest.raises(Exception, match="OCR"):
        server.ui_set_text(1, "x")


def test_screenshot_marks_adds_ocr_for_chromium_without_page_tree(fake, fake_ocr):
    fake.wins[0].update(app="google-chrome", title="Новая вкладка - Google Chrome")
    fake.items = [
        {"path": "0/1", "role": "page tab", "name": "Новая вкладка", "states": [], "x": 10, "y": 5, "w": 200, "h": 30},
        {"path": "0/2", "role": "entry", "name": "Адресная строка", "states": [], "x": 100, "y": 40, "w": 900, "h": 30},
    ]
    out = server.screenshot(marks=True)
    txt = text_of(out)
    assert "OCR" in txt and "Файл" in txt and "Адресная строка" in txt
    g = calls(fake, "grab")[-1]
    assert g[2] == 70  # OCR only below the address bar
    t = server._state["tree"]
    assert len(t["items"]) == 3 and t["items"][2]["ocr"] and (t["items"][2]["x"], t["items"][2]["y"]) == (5, 76)
    server.ui_click(3)
    assert calls(fake, "click")[-1][1:3] == (20, 81)


def test_screenshot_marks_no_ocr_for_regular_app(fake, fake_ocr):
    server.screenshot(marks=True)
    assert not fake_ocr
    assert len(server._state["tree"]["items"]) == 2


# ---------- ui_click / ui_set_text edge cases ----------

PASSWORD = {"path": "0/3", "role": "password text", "name": "Пароль", "states": [], "x": 400, "y": 200, "w": 300, "h": 30}


def test_ui_click_refuses_password(fake):
    fake.items.append(dict(PASSWORD))
    server.ui_find(role="password")
    with pytest.raises(Exception, match="password field"):
        server.ui_click(1)
    assert not calls(fake, "a11y_act") and not calls(fake, "click")


def test_ui_set_text_refuses_password(fake):
    fake.items.append(dict(PASSWORD))
    server.ui_find(role="password")
    with pytest.raises(Exception, match="password field"):
        server.ui_set_text(1, "secret")
    assert not calls(fake, "a11y_set_text")


def test_ui_click_stale(fake, monkeypatch):
    monkeypatch.setattr(fake, "a11y_act", lambda w, it: {"error": "stale"})
    server.ui_find("Сохранить")
    with pytest.raises(Exception, match="ui_find"):
        server.ui_click(1)


def test_ui_click_mouse_fallback_uses_fresh_bounds(fake, monkeypatch):
    monkeypatch.setattr(fake, "a11y_act", lambda w, it: {"ok": False, "x": 1000, "y": 500, "w": 100, "h": 40})
    server.ui_find("Сохранить")
    out = server.ui_click(1)
    assert calls(fake, "click")[-1][1:3] == (1050, 520)
    assert "mouse" in out


def test_ui_click_right_button_uses_mouse(fake):
    server.ui_find("Сохранить")
    server.ui_click(1, button="right", clicks=5)
    assert calls(fake, "click")[-1][1:5] == (240, 115, "right", 3)
    assert not calls(fake, "a11y_act")


def test_ui_click_bad_button(fake):
    server.ui_find("Сохранить")
    with pytest.raises(Exception, match="button"):
        server.ui_click(1, button="side")


def test_ui_set_text_mismatch_warns_and_skips_enter(fake, monkeypatch):
    monkeypatch.setattr(fake, "a11y_set_text", lambda w, it, text: {"ok": True, "value": "прив", "match": False})
    server.ui_find(role="entry")
    out = server.ui_set_text(1, "привет", enter=True)
    assert "WARNING" in out and "прив" in out
    assert not calls(fake, "keys")


def test_ui_set_text_enter(fake):
    server.ui_find(role="entry")
    out = server.ui_set_text(1, "запрос", enter=True)
    assert calls(fake, "keys")[-1] == ("keys", ["Return"])
    assert "Enter" in out


# ---------- batch ----------

def test_batch_indexes_refer_to_list_before_batch(fake):
    server.ui_find()
    out = server.batch([
        {"tool": "ui_set_text", "index": 2, "text": "abc"},
        {"tool": "wait", "seconds": 0.1},
        {"tool": "ui_click", "index": 1},
    ], look=False)
    assert "ERROR" not in out
    assert calls(fake, "a11y_set_text")[-1][2] == "0/2"
    assert calls(fake, "a11y_act")[-1][2] == "0/1"
    with pytest.raises(Exception, match="stale: numbers are out of date"):
        server.ui_click(1)  # numbers expire when the batch ends


def test_batch_takes_no_screenshots_per_step(fake, monkeypatch):
    """Steps render no picture; they only grab the small settle frames, bounded by the batch
    profile (250 ms at 20 ms polls), and one picture comes at the end with look=True."""
    rendered = []
    real_render = server.render
    monkeypatch.setattr(server, "render", lambda *a, **kw: rendered.append(1) or real_render(*a, **kw))
    server.screenshot()
    fake.calls.clear()
    rendered.clear()
    out = server.batch([{"tool": "click", "x": 1, "y": 1}, {"tool": "key", "combo": "Tab"},
                        {"tool": "type_text", "text": "x"}], look=False)
    assert isinstance(out, str) and not rendered
    assert len(calls(fake, "grab")) <= 3 * 14
    fake.calls.clear()
    out = server.batch([{"tool": "click", "x": 1, "y": 1}, {"tool": "click", "x": 2, "y": 2}], look=True)
    assert len(rendered) == 1 and len(images(out)) == 1


def test_batch_without_tree_reports_expired_numbers(fake):
    out = server.batch([{"tool": "ui_click", "index": 1}], look=False)
    assert "ERROR" in out and "stale: numbers are out of date" in out


# ---------- small replies ----------

def test_click_and_scroll_report_clamped_values(fake):
    assert "×3" in server.click(10, 10, clicks=7)
    assert "×30" in server.scroll(10, 10, amount=99)


@pytest.mark.parametrize("name, label", [("x11", "all-desktops"), ("wayland", "scratchpad"), ("fake", None)])
def test_list_windows_negative_desk_labels(fake, name, label):
    fake.name = name
    fake.wins[1]["desk"] = -1
    out = server.list_windows()
    line = next(x for x in out.splitlines() if "Терминал" in x)
    for lab in ("all-desktops", "scratchpad"):
        assert (lab in line) == (lab == label)


def test_doctor_probes_a_real_grab(fake):
    out = server.doctor()
    assert "test capture 32x32" in out
    assert ("grab", 0, 0, 32, 32) in fake.calls


def test_doctor_does_not_duplicate_backend_screenshot_row(fake, monkeypatch):
    # the REAL row text of the Wayland backend: a name match once missed it
    monkeypatch.setattr(fake, "doctor", lambda: [("screenshot", True, "grim")])
    fake.doctor_covers_screenshot = True
    monkeypatch.setattr(server, "pick_view", lambda m: pytest.fail("pick_view may hit the portal"))
    out = server.doctor()
    assert out.count("screenshot:") == 1 and "screenshot: grim" in out and "test capture" not in out
    assert not calls(fake, "grab")


def test_doctor_row_names_do_not_matter(fake, monkeypatch):
    """Without the flag the server probes, whatever the backend rows are called."""
    monkeypatch.setattr(fake, "doctor", lambda: [("screenshot (grim)", True, "ok")])
    out = server.doctor()
    assert "test capture" in out and calls(fake, "grab")


@pytest.mark.parametrize("name, rows", [
    ("wayland", []),
    ("fake", [("input", False, "no libXss: the pause on human takeover will not work")]),
])
def test_doctor_no_duplicate_takeover_row(fake, monkeypatch, name, rows):
    fake.name = name
    fake.cursor_is_real = False
    fake.doctor_covers_takeover = True  # the backend's own rows report takeover detection
    monkeypatch.setattr(fake, "doctor", lambda: list(rows))
    out = server.doctor()
    assert "✗ pause on takeover" not in out


# ---------- ocr module ----------

def test_ocr_lang_error_lists_valid_names():
    class Lang(enum.Enum):
        EN = 1
        ESLAV = 2

    assert ocr.lang_type(Lang, "eslav") is Lang.ESLAV
    with pytest.raises(RuntimeError, match="EN, ESLAV"):
        ocr.lang_type(Lang, "klingon")
    with pytest.raises(RuntimeError):
        ocr.lang_type(Lang, "__class__")


def test_ocr_drops_low_score_boxes(monkeypatch):
    pytest.importorskip("numpy")
    from PIL import Image

    class Result:
        txts = ("good", "junk")
        scores = (0.95, 0.2)
        boxes = ([[0, 0], [10, 0], [10, 5], [0, 5]], [[0, 20], [10, 20], [10, 25], [0, 25]])

    monkeypatch.setattr(ocr, "_get", lambda: (lambda arr: Result()))
    monkeypatch.setattr(ocr, "_cache", {})
    img = Image.new("RGB", (17, 23), (1, 2, 3))
    assert [b["text"] for b in ocr.read(img)] == ["good"]
    monkeypatch.setenv("DESKTOP_OCR_MIN_SCORE", "0.1")
    assert [b["text"] for b in ocr.read(img)] == ["good", "junk"]  # cached raw, filtered on the way out
