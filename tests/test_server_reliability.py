"""Server fixes from the Linux reliability spec (stages 1-4): no false success, explicit errors.
Fake backend only, no display."""
from __future__ import annotations

import os
import threading

import pytest
from test_server_fake import calls, text_of  # noqa: F401

import desktop_control.server as server

# ---------- 1.1 ui_set_text(enter=True) presses Return only into a confirmed focus ----------


def test_ui_set_text_enter_needs_confirmed_element_focus(fake):
    fake.focus_ok = False
    server.ui_find(role="entry")
    out = server.ui_set_text(1, "запрос", enter=True)
    assert calls(fake, "a11y_set_text") and calls(fake, "a11y_focus")
    assert not calls(fake, "keys")
    assert "Enter was NOT pressed" in out and "+ Enter" not in out


def test_ui_set_text_enter_focus_unsupported_skips_return(fake, monkeypatch):
    def unsupported(w, it):
        raise server.BackendError("fake: focusing an element is not supported")

    monkeypatch.setattr(fake, "a11y_focus", unsupported)
    server.ui_find(role="entry")
    out = server.ui_set_text(1, "запрос", enter=True)
    assert not calls(fake, "keys") and "Enter was NOT pressed" in out


def test_ui_set_text_enter_after_confirmed_focus(fake):
    server.ui_find(role="entry")
    out = server.ui_set_text(1, "запрос", enter=True)
    names = [c[0] for c in fake.calls]
    assert names.index("a11y_set_text") < names.index("a11y_focus") < names.index("keys")
    assert calls(fake, "keys")[-1] == ("keys", ["Return"]) and "+ Enter" in out


# ---------- 1.3 ui_click by mouse: activate the window, then fresh coordinates ----------

def moved(fake, path, **geo):
    for it in fake.items:
        if it["path"] == path:
            it.update(geo)


def test_ui_click_right_button_activates_window_and_refetches(fake):
    server.ui_find("Сохранить", window="Терминал")
    moved(fake, "0/1", x=600, y=300)  # the element moved since ui_find
    server.ui_click(1, button="right")
    names = [c[0] for c in fake.calls]
    assert ("focus", "0x2") in fake.calls and names.index("focus") < names.index("click")
    assert calls(fake, "click")[-1][1:4] == (640, 315, "right")


def test_ui_click_mouse_refuses_when_window_wont_activate(fake):
    fake.focus_sticks = False
    server.ui_find("Сохранить", window="Терминал")
    with pytest.raises(server.BackendError, match="Терминал"):
        server.ui_click(1, clicks=2)
    assert not calls(fake, "click")


def test_ui_click_fallback_in_background_window_refetches_after_activation(fake):
    fake.fresh_bounds = {"ok": False, "x": 1000, "y": 500, "w": 100, "h": 40}  # before activation
    server.ui_find("Сохранить", window="Терминал")
    moved(fake, "0/1", x=700, y=350)  # where it is after the window came forward
    server.ui_click(1)
    names = [c[0] for c in fake.calls]
    assert names.index("focus") < names.index("click")
    assert calls(fake, "click")[-1][1:3] == (740, 365)


def test_ui_click_fallback_refuses_when_window_wont_activate(fake):
    fake.focus_sticks = False
    fake.fresh_bounds = {"ok": False, "x": 1000, "y": 500, "w": 100, "h": 40}
    server.ui_find("Сохранить", window="Терминал")
    with pytest.raises(server.BackendError):
        server.ui_click(1)
    assert not calls(fake, "click")


def test_ui_click_refetch_matches_by_ref(fake):
    server.ui_find("Сохранить", window="Терминал")
    # a row was inserted above: same element, new path; a different element took the old path
    fake.items[0].update(path="0/5", x=900, y=400)
    fake.items.append({"path": "0/1", "role": "push button", "name": "Сохранить", "states": [],
                       "x": 10, "y": 10, "w": 80, "h": 30, "ref": "/org/a11y/99"})
    server.ui_click(1, button="right")
    assert calls(fake, "click")[-1][1:3] == (940, 415)


def test_ui_click_refetch_without_ref_uses_path_role_name(fake):
    for it in fake.items:
        it.pop("ref")
    server.ui_find("Сохранить", window="Терминал")
    fake.items.insert(0, {"path": "0/9", "role": "push button", "name": "Сохранить", "states": [],
                          "x": 10, "y": 10, "w": 80, "h": 30})
    moved(fake, "0/1", x=600, y=300)
    server.ui_click(1, button="right")
    assert calls(fake, "click")[-1][1:3] == (640, 315)


def test_ui_click_refetch_element_gone(fake):
    server.ui_find("Сохранить", window="Терминал")
    fake.items = fake.items[1:]
    with pytest.raises(server.BackendError, match="ui_find"):
        server.ui_click(1, button="right")
    assert not calls(fake, "click")


def test_ui_click_ocr_item_does_not_activate(fake, monkeypatch):
    monkeypatch.setattr(server.OCR, "available", lambda: True)
    monkeypatch.setattr(server.OCR, "read", lambda img: [{"text": "Файл", "score": 0.9, "x": 10, "y": 10, "w": 40, "h": 20}])
    server.find_text("Файл")
    server.ui_click(1)
    assert not calls(fake, "focus") and calls(fake, "click")[-1][1:3] == (30, 20)


# ---------- 1.4 focus_window confirms activation ----------

def test_focus_window_raises_when_window_never_activates(fake):
    fake.focus_sticks = False
    with pytest.raises(server.BackendError, match="Терминал"):
        server.focus_window("Терминал")
    assert calls(fake, "focus")


def test_focus_window_polls_until_active(fake, monkeypatch):
    fake.focus_sticks = False
    polls = {"n": 0}
    real_windows = fake.windows

    def windows():
        if calls(fake, "focus"):
            polls["n"] += 1
            if polls["n"] == 4:  # the WM takes a moment
                for w in fake.wins:
                    w["active"] = w["id"] == "0x2"
        return real_windows()

    monkeypatch.setattr(fake, "windows", windows)
    out = server.focus_window("Терминал")
    assert "activated" in out and polls["n"] >= 4


def test_focus_window_unverifiable_says_so(fake):
    fake.focus_sticks = False
    fake.active_is_known = False
    out = server.focus_window("Терминал")
    assert "activation cannot be verified" in out and calls(fake, "focus")


def test_ensure_active_false_when_activation_cannot_be_verified(fake):
    fake.active_is_known = False
    assert not server.ensure_active(fake.windows()[0])  # even "active": the flag may be stale
    server.ui_find("Сохранить")
    with pytest.raises(server.BackendError, match="could not confirm"):
        server.ui_click(1, button="right")
    assert not calls(fake, "click")


# ---------- 1.5 type_text / key into a named window ----------

@pytest.mark.parametrize("act", [lambda: server.type_text("ls", window="Терминал"),
                                 lambda: server.key("ctrl+c", window="Терминал")])
def test_input_with_window_activates_it_first(fake, act):
    act()
    names = [c[0] for c in fake.calls]
    assert ("focus", "0x2") in fake.calls
    assert names.index("focus") < max(i for i, n in enumerate(names) if n in ("type_text", "keys"))


@pytest.mark.parametrize("act", [lambda: server.type_text("ls", window="Терминал"),
                                 lambda: server.key("ctrl+c", window="Терминал")])
def test_input_with_window_types_nothing_when_activation_fails(fake, act):
    fake.focus_sticks = False
    with pytest.raises(server.BackendError, match="Терминал"):
        act()
    assert not calls(fake, "type_text") and not calls(fake, "keys")


def test_input_without_window_does_not_refocus(fake):
    server.type_text("x")
    server.key("Return")
    assert not calls(fake, "focus")


# ---------- 1.8 coordinates outside the screenshot are refused ----------

@pytest.mark.parametrize("act", [
    lambda: server.click(1366, 10), lambda: server.click(-1, 10), lambda: server.click(10, 768),
    lambda: server.move_mouse(2000, 10), lambda: server.scroll(10, -5),
    lambda: server.drag(10, 10, 1400, 10), lambda: server.drag(-3, 10, 100, 10),
])
def test_coordinates_outside_screenshot_raise(fake, act):
    with pytest.raises(server.BackendError, match="1366x768"):
        act()
    assert not [c for c in fake.calls if c[0] in ("click", "move", "scroll", "button")]


def test_coordinates_on_the_last_pixel_are_fine(fake):
    server.click(1365, 767)
    server.drag(0, 0, 1365, 767)
    assert calls(fake, "click") and calls(fake, "button")


# ---------- 1.9 only screenshot() changes the coordinate frame ----------

def two_monitor_setup(fake):
    from test_server_more import TWO_MONITORS
    fake.mons = TWO_MONITORS
    fake.wins[1].update(x=2000, y=100, w=800, h=600)
    fake.pos = (100, 100)
    server.screenshot()


def test_focus_window_look_stays_in_current_frame(fake):
    two_monitor_setup(fake)
    server.focus_window("Терминал", look=True)
    assert server.view()["monitor"] == 1
    assert calls(fake, "grab")[-1][1] == 0  # the picture is of monitor 1, like the coordinates


def test_click_after_focus_window_uses_old_frame(fake):
    two_monitor_setup(fake)
    server.focus_window("Терминал")
    server.click(100, 100)
    assert calls(fake, "click")[-1][1] < 1920  # monitor 1, as the last screenshot showed


def test_explicit_monitor_overrides_remembered_one(fake):
    two_monitor_setup(fake)
    server.focus_window("Терминал")
    server.screenshot(monitor=1)
    assert server.view()["monitor"] == 1
    fake.pos = (100, 100)
    server.screenshot()
    assert server.view()["monitor"] == 1  # the remembered monitor was used up


# ---------- 1.10 launch expires element numbers ----------

def test_launch_expires_element_numbers(fake):
    server.ui_find("Сохранить")
    server.launch("gedit")
    with pytest.raises(server.BackendError, match="stale: numbers are out of date"):
        server.ui_click(1)
    assert not calls(fake, "a11y_act")


# ---------- 2.3 no crosshair where the cursor position is a guess ----------

def reddish(img):
    return sum(1 for r, g, b in img.convert("RGB").getdata() if r > 150 and g < 100)


def test_screenshot_without_real_cursor_draws_no_crosshair(fake):
    from test_server_fake import images
    fake.cursor_is_real = False
    out = server.screenshot()
    assert "cursor position unknown" in text_of(out)
    assert reddish(images(out)[0]) == 0


def test_screenshot_with_real_cursor_draws_crosshair(fake):
    from test_server_fake import images
    out = server.screenshot()
    assert "cursor position unknown" not in text_of(out)
    assert reddish(images(out)[0]) > 10


# ---------- 4.1 doctor: works / not verified / broken ----------

def test_doctor_renders_three_states(fake, monkeypatch):
    monkeypatch.setattr(fake, "doctor", lambda: [("input", True, "ydotool"), ("clicks", None, "not tested live"),
                                                 ("clipboard", False, "no wl-copy")])
    out = server.doctor()
    assert "✓ input: ydotool" in out
    assert "? clicks: not tested live" in out
    assert "✗ clipboard: no wl-copy" in out


def test_doctor_takeover_row_decided_by_flag_not_text(fake, monkeypatch):
    fake.cursor_is_real = False  # guard is blind
    monkeypatch.setattr(fake, "doctor", lambda: [("input", True, "takeover is irrelevant here")])
    assert "✗ pause on takeover" in server.doctor()
    fake.doctor_covers_takeover = True
    assert "pause on takeover" not in server.doctor()


def test_doctor_takeover_row_not_decided_by_backend_name(fake, monkeypatch):
    fake.name = "wayland"
    fake.cursor_is_real = False
    monkeypatch.setattr(fake, "doctor", lambda: [])
    assert "✗ pause on takeover" in server.doctor()


def ocr_dir(tmp_path, *names):
    for n in names:
        (tmp_path / n).write_bytes(b"onnx")
    return tmp_path


def test_doctor_ocr_package_and_model_reported_separately(fake, monkeypatch, tmp_path):
    monkeypatch.setattr(server.OCR, "available", lambda: True)
    monkeypatch.delenv("DESKTOP_OCR_LANG", raising=False)
    d = ocr_dir(tmp_path, "ch_PP-OCRv5_det_mobile.onnx", "eslav_PP-OCRv5_rec_mobile.onnx")
    monkeypatch.setattr(server, "ocr_models_dir", lambda: d)
    out = server.doctor()
    assert "✓ OCR package" in out and "✓ OCR model" in out


def test_doctor_ocr_model_not_downloaded(fake, monkeypatch, tmp_path):
    monkeypatch.setattr(server.OCR, "available", lambda: True)
    monkeypatch.delenv("DESKTOP_OCR_LANG", raising=False)
    d = ocr_dir(tmp_path, "ch_PP-OCRv5_det_mobile.onnx", "cyrillic_PP-OCRv5_rec_mobile.onnx")  # no ESLAV rec
    monkeypatch.setattr(server, "ocr_models_dir", lambda: d)
    out = server.doctor()
    assert "✓ OCR package" in out
    line = next(ln for ln in out.splitlines() if "OCR model" in ln)
    assert not line.startswith("✓") and "eslav" in line.lower()


def test_doctor_ocr_det_model_missing(fake, monkeypatch, tmp_path):
    monkeypatch.setattr(server.OCR, "available", lambda: True)
    monkeypatch.delenv("DESKTOP_OCR_LANG", raising=False)
    d = ocr_dir(tmp_path, "eslav_PP-OCRv5_rec_mobile.onnx")
    monkeypatch.setattr(server, "ocr_models_dir", lambda: d)
    line = next(ln for ln in server.doctor().splitlines() if "OCR model" in ln)
    assert not line.startswith("✓") and "det" in line


def test_doctor_ocr_not_installed(fake, monkeypatch):
    monkeypatch.setattr(server.OCR, "available", lambda: False)
    out = server.doctor()
    assert "✗ OCR package" in out and "OCR model" not in out


def test_ocr_models_dir_does_not_import_rapidocr(monkeypatch):
    import sys
    monkeypatch.delitem(sys.modules, "rapidocr", raising=False)
    d = server.ocr_models_dir()
    assert "rapidocr" not in sys.modules
    assert d is None or d.name == "models"


def test_doctor_ocr_det_of_another_generation_does_not_count(fake, monkeypatch, tmp_path):
    monkeypatch.setattr(server.OCR, "available", lambda: True)
    monkeypatch.delenv("DESKTOP_OCR_LANG", raising=False)
    d = ocr_dir(tmp_path, "eslav_PP-OCRv5_rec_mobile.onnx", "PP-OCRv6_det_small.onnx")
    monkeypatch.setattr(server, "ocr_models_dir", lambda: d)
    line = next(ln for ln in server.doctor().splitlines() if "OCR model" in ln)
    assert not line.startswith("✓")


# ---------- 4.4 no silent clamping, batch validated before anything runs ----------

def test_batch_over_50_actions_raises_before_running(fake):
    steps = [{"tool": "click", "x": 1, "y": 1}] * 51
    with pytest.raises(server.BackendError, match="50"):
        server.batch(steps, look=False)
    assert not calls(fake, "click")


def test_batch_50_actions_run(fake):
    server.batch([{"tool": "key", "combo": "Tab"}] * 50, look=False)
    assert len(calls(fake, "keys")) == 50


@pytest.mark.parametrize("repeat", [51, 0, -1])
def test_key_repeat_out_of_range_raises(fake, repeat):
    with pytest.raises(server.BackendError, match="repeat"):
        server.key("Down", repeat=repeat)
    assert not calls(fake, "keys")


def test_key_repeat_50_is_fine(fake):
    server.key("Down", repeat=50)
    assert calls(fake, "keys")[-1] == ("keys", ["Down"] * 50)


@pytest.mark.parametrize("seconds", [30.5, 600, -1])
def test_wait_out_of_range_raises(fake, seconds):
    with pytest.raises(server.BackendError, match="30"):
        server.wait(seconds)


def test_batch_wait_over_10_raises_before_running(fake):
    with pytest.raises(server.BackendError, match="10"):
        server.batch([{"tool": "click", "x": 1, "y": 1}, {"tool": "wait", "seconds": 11}], look=False)
    assert not calls(fake, "click")


@pytest.mark.parametrize("bad", [
    {"tool": "type_text", "text": "x", "enter": "false"},  # a string is not a bool
    {"tool": "click", "x": "10", "y": 10},
    {"tool": "click", "x": 10.5, "y": 10},
    {"tool": "click", "x": True, "y": 10},  # bool is not an int here
    {"tool": "key", "combo": "Tab", "repeat": "3"},
    {"tool": "type_text", "text": 5},
    {"tool": "click", "x": 10},  # y missing
    {"tool": "click", "x": 10, "y": 10, "dx": 3},  # unknown argument
    {"tool": "wait", "seconds": "2"},
    {"tool": "launch", "app": "rm"},  # not allowed in batch
    {"x": 1, "y": 1},  # no tool
])
def test_batch_validates_every_step_before_running(fake, bad):
    with pytest.raises(server.BackendError):
        server.batch([{"tool": "key", "combo": "Tab"}, bad], look=False)
    assert not calls(fake, "keys")


def test_batch_accepts_well_typed_steps(fake):
    out = server.batch([{"tool": "type_text", "text": "x", "enter": False, "look": True},
                        {"tool": "wait", "seconds": 0}, {"tool": "wait", "seconds": 0.01},
                        {"tool": "click", "x": 1, "y": 2, "modifiers": "ctrl"}], look=False)
    assert "ERROR" not in out and calls(fake, "type_text") and calls(fake, "click")


def test_launch_failure_is_not_reported_as_started(fake):
    fake.launch_error = 'app "nope" not found'
    with pytest.raises(server.BackendError, match="not found"):
        server.launch("nope")


# ---------- 4.3 takeover guard ----------

def test_guard_window_counts_from_last_call_of_any_tool(fake):
    import time
    server.click(10, 10)
    # last click 25 s ago (past WATCH_SECONDS), but a screenshot 10 s ago: still mid-task
    server._state.update(t_act=time.monotonic() - 25, t_call=time.monotonic() - 10)
    fake.idle = 1000  # the human touched the machine 1 s ago
    with pytest.raises(server.BackendError, match="Paused"):
        server.click(10, 10)
    assert len(calls(fake, "click")) == 1


def test_read_only_tool_keeps_the_task_going(fake):
    import time
    server.click(10, 10)
    server._state.update(t_act=time.monotonic() - 25, t_call=time.monotonic() - 15)
    server.cursor_position()  # any tool call, even a read
    fake.idle = 1000
    with pytest.raises(server.BackendError, match="Paused"):
        server.click(10, 10)


def test_guard_new_task_after_quiet_gap_ignores_older_input(fake):
    import time
    server.click(10, 10)
    server._state.update(t_act=time.monotonic() - 60, t_call=time.monotonic() - 30)
    fake.idle = 500  # the human typed the next request
    server.click(10, 10)
    assert len(calls(fake, "click")) == 2


def test_wait_stops_when_the_human_takes_over(fake, monkeypatch):
    import time
    server.click(10, 10)
    server._state.update(t_act=time.monotonic() - 2)
    polls = {"n": 0}

    def idle():
        polls["n"] += 1
        return 10_000 if polls["n"] < 3 else 0  # the human moves the mouse mid-wait

    monkeypatch.setattr(fake, "idle_ms", idle)
    with pytest.raises(server.BackendError, match="Paused"):
        server.wait(5)
    assert polls["n"] >= 3 and server._state["paused"]


def test_wait_without_human_input_completes(fake):
    fake.idle = None
    assert "waited" in server.wait(1)


def test_resume_refuses_while_human_is_active(fake):
    server._state["paused"] = True
    fake.idle = 1200
    with pytest.raises(server.BackendError, match="still active"):
        server.resume()
    assert server._state["paused"]


@pytest.mark.parametrize("idle", [None, 3000, 60_000])
def test_resume_when_human_is_idle_or_unknown(fake, idle):
    server._state["paused"] = True
    fake.idle = idle
    server.resume()
    assert not server._state["paused"]


# ---------- 4.5 release held input on shutdown ----------

@pytest.fixture
def hooks(monkeypatch):
    """main() with mcp.run stubbed; captures the signal handlers and atexit hooks it installs."""
    import atexit
    import signal
    got = {"signals": {}, "atexit": []}
    monkeypatch.setattr(signal, "signal", lambda sig, h: got["signals"].__setitem__(sig, h))
    monkeypatch.setattr(atexit, "register", lambda f, *a, **k: got["atexit"].append(f))
    monkeypatch.setattr(server.mcp, "run", lambda *a, **k: None)
    monkeypatch.setattr(server, "exit_soon", lambda code, grace=1.0: got.__setitem__("exit_soon", code) or threading.Timer(grace, print), raising=False)
    return got


@pytest.mark.skipif(os.name == "nt", reason="no SIGTERM handler runs on Windows")
def test_sigterm_ends_the_server_while_stdin_stays_open():
    """The stdin reader thread blocks a normal interpreter exit: the server used to hang on."""
    import select
    import signal
    import subprocess
    import sys
    p = subprocess.Popen([sys.executable, "-c", "import desktop_control.server as s; s.main()"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         env={**os.environ, "DESKTOP_BACKEND": "x11", "DISPLAY": ":987"})
    try:
        p.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26",'
                      b'"capabilities":{},"clientInfo":{"name":"t","version":"1"}}}\n')
        p.stdin.flush()
        assert select.select([p.stdout], [], [], 30)[0], "the server did not start"
        p.send_signal(signal.SIGTERM)
        assert p.wait(timeout=5) == 128 + signal.SIGTERM
    finally:
        p.kill()
        p.wait()
        p.stdin.close()
        p.stdout.close()


def test_import_installs_no_signal_handlers():
    import subprocess
    import sys
    code = ("import signal, desktop_control.server; "
            "print(signal.getsignal(signal.SIGTERM) is signal.SIG_DFL, "
            "signal.getsignal(signal.SIGINT) is signal.default_int_handler)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["True", "True"], out.stderr


def test_sigterm_releases_input_once(fake, hooks):
    import signal
    server.main()
    assert signal.SIGTERM in hooks["signals"] and signal.SIGINT in hooks["signals"] and hooks["atexit"]
    with pytest.raises(SystemExit):
        hooks["signals"][signal.SIGTERM](signal.SIGTERM, None)
    for f in hooks["atexit"]:
        f()
    assert calls(fake, "release_all") == [("release_all",)]


def test_sigint_releases_input_and_interrupts(fake, hooks):
    import signal
    server.main()
    with pytest.raises(KeyboardInterrupt):
        hooks["signals"][signal.SIGINT](signal.SIGINT, None)
    assert calls(fake, "release_all") == [("release_all",)]


def test_atexit_releases_input(fake, hooks):
    server.main()
    for f in hooks["atexit"]:
        f()
    assert calls(fake, "release_all") == [("release_all",)]


def test_shutdown_without_backend_is_quiet(hooks, monkeypatch):
    server.set_backend(None)
    server.main()
    for f in hooks["atexit"]:
        f()  # no backend was ever created: nothing to release, no detect()


# ---------- a server without a screen ----------

def test_doctor_ocr_reads_the_detector_rapidocr_really_uses(fake, monkeypatch, tmp_path):
    """rapidocr 3.10 finds text with PP-OCRv6 whatever reads it: the row said "not downloaded" for ever."""
    monkeypatch.setattr(server.OCR, "available", lambda: True)
    monkeypatch.delenv("DESKTOP_OCR_LANG", raising=False)
    models = tmp_path / "models"
    models.mkdir()
    ocr_dir(models, "eslav_PP-OCRv5_rec_mobile.onnx", "PP-OCRv6_det_small.onnx")
    monkeypatch.setattr(server, "ocr_models_dir", lambda: models)
    (tmp_path / "config.yaml").write_text('Det:\n    engine_type: "onnxruntime"\n    ocr_version: "PP-OCRv6"\n\nCls:\n    ocr_version: "PP-OCRv4"\n')
    assert "✓ OCR model" in server.doctor()
    (tmp_path / "config.yaml").write_text('Det:\n    ocr_version: "PP-OCRv4"\n')
    assert "✓ OCR model" not in server.doctor()


def test_ocr_that_does_not_load_is_not_called_not_installed(fake, monkeypatch):
    import builtins
    real = builtins.__import__

    def broken(name, *a, **k):
        if name == "rapidocr":
            raise ImportError("libGL.so.1: cannot open shared object file")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", broken)
    line = next(ln for ln in server.doctor().splitlines() if "OCR package" in ln)
    assert line.startswith("✗") and "libGL.so.1" in line and "pip install" not in line


def test_ocr_model_that_cannot_be_downloaded_says_what_to_do(monkeypatch):
    class DownloadFileException(Exception):
        pass

    def no_net(*a, **k):
        raise DownloadFileException("Failed to download https://host/x/eslav_rec.onnx")
    from PIL import Image
    monkeypatch.setattr(server.OCR, "_get", lambda: no_net)
    with pytest.raises(RuntimeError, match="https://host/x/eslav_rec.onnx.*internet.*models"):
        server.OCR.read(Image.new("RGB", (31, 17), "white"))
