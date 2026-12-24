"""Pure tests of the Wayland backend: no display, no compositor, nothing real is executed."""
from __future__ import annotations

import io
import subprocess

import pytest
from PIL import Image

from desktop_control.backends import wayland as wl
from desktop_control.backends.base import BackendError
from desktop_control.keys import MODIFIERS, NAMED

PUNCT = sorted(wl.PUNCT_NAMES)
ALNUM = list("abcdefghijklmnopqrstuvwxyz0123456789")
CANONICAL = sorted(NAMED) + sorted(MODIFIERS) + PUNCT + ALNUM

COMPOSITOR_ENV = ("HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK", "KDE_FULL_SESSION", "XDG_CURRENT_DESKTOP",
                  "XDG_SESSION_DESKTOP", "DESKTOP_ATSPI_COORDS")


@pytest.fixture(autouse=True)
def no_real_processes(monkeypatch):
    """Any accidental subprocess or tool lookup fails loudly instead of touching the machine."""
    def boom(*a, **k):
        raise AssertionError(f"real process started: {a}")
    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(wl.shutil, "which", lambda tool: None)
    for k in COMPOSITOR_ENV:
        monkeypatch.delenv(k, raising=False)


def make(monkeypatch, compositor: str) -> wl.WaylandBackend:
    env = {"hyprland": {"HYPRLAND_INSTANCE_SIGNATURE": "abc"}, "sway": {"SWAYSOCK": "/run/sway.sock"},
           "kde": {"KDE_FULL_SESSION": "true", "XDG_CURRENT_DESKTOP": "KDE"},
           "gnome": {"XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}, "river": {"XDG_CURRENT_DESKTOP": "river"}}[compositor]
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    b = wl.WaylandBackend()
    assert b.compositor == compositor
    return b


# ---------------- keys ----------------

@pytest.mark.parametrize("key", CANONICAL)
def test_every_canonical_key_has_an_evdev_code(key):
    codes = wl.keycodes(key)
    assert codes and all(isinstance(c, int) and c > 0 for c in codes)


@pytest.mark.parametrize("key", CANONICAL)
def test_every_canonical_key_has_wtype_args(key):
    args = wl.wtype_args(key)
    assert args and not any(a.startswith("-") and a not in ("-k", "-M", "-m") for a in args)


def test_shifted_punctuation_uses_us_layout_shift():
    sh, eq, minus = wl.EVDEV["shift"], wl.CHARS["="][0], wl.CHARS["-"][0]
    assert wl.keycodes("plus") == [sh, eq]
    assert wl.keycodes("ctrl+plus") == [wl.EVDEV["ctrl"], sh, eq]
    assert wl.keycodes("ctrl+minus") == [wl.EVDEV["ctrl"], minus]
    assert wl.keycodes("equal") == [eq]
    assert wl.keycodes("ctrl+shift+plus") == [wl.EVDEV["ctrl"], sh, eq]  # shift not doubled
    assert wl.keycodes("question") == [sh, wl.CHARS["/"][0]]
    assert wl.keycodes("ctrl++") == [wl.EVDEV["ctrl"], sh, eq]  # legacy raw form still works


def test_letters_and_named_keys():
    assert wl.keycodes("ctrl+l") == [29, 38]
    assert wl.keycodes("ctrl+shift+t") == [29, 42, 20]
    assert wl.keycodes("Return") == [28]
    assert wl.keycodes("F13") == [183]
    assert wl.keycodes("super") == [125]


@pytest.mark.parametrize("bad", ["ctrl+Foo", "hyper+a", "ф", "ctrl+ж"])
def test_unknown_keys_raise(bad):
    with pytest.raises(BackendError):
        wl.keycodes(bad)


def test_ydotool_key_args_press_then_release_in_reverse():
    assert wl.ydotool_key_args("ctrl+shift+t") == ["29:1", "42:1", "20:1", "20:0", "42:0", "29:0"]
    assert wl.ydotool_key_args("ctrl+plus") == ["29:1", "42:1", "13:1", "13:0", "42:0", "29:0"]


def test_wtype_args():
    assert wl.wtype_args("ctrl+shift+t") == ["-M", "ctrl", "-M", "shift", "-k", "t", "-m", "shift", "-m", "ctrl"]
    assert wl.wtype_args("ctrl+plus") == ["-M", "ctrl", "-k", "plus", "-m", "ctrl"]
    assert wl.wtype_args("ctrl+minus") == ["-M", "ctrl", "-k", "minus", "-m", "ctrl"]
    assert wl.wtype_args("ctrl++") == ["-M", "ctrl", "-k", "plus", "-m", "ctrl"]
    assert wl.wtype_args("super+Return") == ["-M", "logo", "-k", "Return", "-m", "logo"]
    assert wl.wtype_args("super") == ["-k", "Super_L"]
    assert wl.wtype_args("-") == ["-k", "minus"]
    assert wl.wtype_args("ctrl+ж") == ["-M", "ctrl", "ж", "-m", "ctrl"]  # Unicode typed as text
    with pytest.raises(BackendError):
        wl.wtype_args("ctrl+Nonsense")
    with pytest.raises(BackendError):
        wl.wtype_args("hyper+a")


# ---------------- parsers ----------------

def test_parse_sway_tree_with_scratchpad():
    tree = {"type": "root", "nodes": [
        {"type": "output", "name": "__i3", "nodes": [
            {"type": "workspace", "name": "__i3_scratch", "num": -1, "nodes": [], "floating_nodes": [
                {"type": "floating_con", "id": 9, "pid": 90, "name": "Notes", "app_id": "gedit",
                 "rect": {"x": 0, "y": 0, "width": 500, "height": 400}}]}]},
        {"type": "output", "name": "DP-1", "nodes": [
            {"type": "workspace", "name": "2", "num": 2, "nodes": [
                {"type": "con", "id": 5, "pid": 50, "name": "Firefox", "app_id": "firefox", "focused": True,
                 "visible": True, "rect": {"x": 0, "y": 30, "width": 1920, "height": 1050}},
                {"type": "con", "id": 6, "pid": 60, "name": "xterm", "app_id": None, "visible": False,
                 "window_properties": {"class": "XTerm"}, "rect": {"x": 0, "y": 0, "width": 10, "height": 10}},
                {"type": "con", "id": 7, "name": "split container", "nodes": []}]}]}]}
    wins = {w["id"]: w for w in wl.parse_sway_tree(tree)}
    assert set(wins) == {"9", "5", "6"}
    assert wins["9"]["hidden"] is True and wins["9"]["desk"] == -1
    assert wins["5"] == {"id": "5", "title": "Firefox", "app": "firefox", "pid": 50, "x": 0, "y": 30,
                         "w": 1920, "h": 1050, "active": True, "hidden": False, "desk": 2}
    assert wins["6"]["app"] == "XTerm" and wins["6"]["hidden"] is True and wins["6"]["desk"] == 2


def test_parse_hypr_clients():
    clients = [
        {"address": "0xa", "mapped": True, "title": "Code", "class": "code", "pid": 10, "at": [10, 20],
         "size": [800, 600], "workspace": {"id": 3, "name": "3"}, "focusHistoryID": 1},
        {"address": "0xb", "title": "Scratch", "initialClass": "kitty", "pid": 11, "at": [0, 0], "size": [1, 1],
         "workspace": {"id": -98, "name": "special:magic"}, "focusHistoryID": 0},
        {"address": "0xc", "mapped": False, "title": "unmapped"},
        {"title": "no address"},
    ]
    ws = wl.parse_hypr_clients(clients, active_addr="0xa")
    assert [w["id"] for w in ws] == ["0xa", "0xb"]
    assert ws[0] == {"id": "0xa", "title": "Code", "app": "code", "pid": 10, "x": 10, "y": 20, "w": 800, "h": 600,
                     "active": True, "hidden": False, "desk": 3}
    assert ws[1]["app"] == "kitty" and ws[1]["hidden"] is True and ws[1]["active"] is False
    # without an active address, focusHistoryID 0 is the active one
    assert [w["active"] for w in wl.parse_hypr_clients(clients)] == [False, True]


def test_parse_hypr_monitors_scale_transform_disabled():
    data = [{"x": 0, "y": 0, "width": 3840, "height": 2160, "scale": 2, "transform": 0},
            {"x": 1920, "y": 0, "width": 1920, "height": 1080, "scale": 1, "transform": 1},
            {"x": 0, "y": 0, "width": 800, "height": 600, "disabled": True}]
    assert wl.parse_hypr_monitors(data) == [{"left": 0, "top": 0, "width": 1920, "height": 1080},
                                            {"left": 1920, "top": 0, "width": 1080, "height": 1920}]


def test_parse_sway_outputs():
    data = [{"name": "eDP-1", "active": True, "rect": {"x": 0, "y": 0, "width": 1280, "height": 800}},
            {"name": "HDMI-A-1", "active": False, "rect": {"x": 0, "y": 0, "width": 0, "height": 0}},
            {"name": "DP-1", "rect": {"x": 1280, "y": -200, "width": 1920, "height": 1080}}]
    mons = wl.parse_sway_outputs(data)
    assert mons == [{"left": 0, "top": 0, "width": 1280, "height": 800},
                    {"left": 1280, "top": -200, "width": 1920, "height": 1080}]
    assert wl.bbox(mons)[0] == {"left": 0, "top": -200, "width": 3200, "height": 1080}
    assert wl.bbox([]) == []


def test_parse_wlr_randr():
    data = [{"name": "eDP-1", "enabled": True, "position": {"x": 0, "y": 0}, "scale": 1.5, "transform": "normal",
             "modes": [{"width": 1920, "height": 1080, "current": False}, {"width": 2880, "height": 1800, "current": True}]},
            {"name": "DP-1", "enabled": True, "position": {"x": 1920, "y": 0}, "scale": 1, "transform": "90",
             "modes": [{"width": 2560, "height": 1440, "current": True}]},
            {"name": "DP-2", "enabled": False, "position": {"x": 0, "y": 0},
             "modes": [{"width": 800, "height": 600, "current": True}]},
            {"name": "DP-3", "enabled": True, "position": {"x": 0, "y": 0}, "modes": []}]
    assert wl.parse_wlr_randr(data) == [{"left": 0, "top": 0, "width": 1920, "height": 1200},
                                        {"left": 1920, "top": 0, "width": 1440, "height": 2560}]


def test_parse_kscreen():
    data = {"outputs": [
        {"enabled": True, "connected": True, "currentModeId": "2", "pos": {"x": 0, "y": 0}, "scale": 1.25,
         "rotation": 1, "modes": [{"id": "1", "size": {"width": 1920, "height": 1080}},
                                  {"id": "2", "size": {"width": 2560, "height": 1440}}]},
        {"enabled": True, "connected": True, "currentModeId": 7, "pos": {"x": 2048, "y": 0}, "scale": 1,
         "rotation": 2, "modes": [{"id": 7, "size": {"width": 1920, "height": 1080}}]},
        {"enabled": False, "connected": True, "pos": {"x": 0, "y": 0}, "size": {"width": 1, "height": 1}},
        {"enabled": True, "connected": False, "pos": {"x": 0, "y": 0}, "size": {"width": 1, "height": 1}}]}
    assert wl.parse_kscreen(data) == [{"left": 0, "top": 0, "width": 2048, "height": 1152},
                                      {"left": 2048, "top": 0, "width": 1080, "height": 1920}]


@pytest.mark.parametrize("line,argv", [
    ("firefox %u", ["firefox"]),
    ("/usr/bin/code --unity-launch %F", ["/usr/bin/code", "--unity-launch"]),
    ('"/opt/My App/app" --name "a b" %U', ["/opt/My App/app", "--name", "a b"]),
    ("printf 100%% %f", ["printf", "100%"]),
    ("flatpak run --branch=stable com.visualstudio.code --file-forwarding @@ %F @@",
     ["flatpak", "run", "--branch=stable", "com.visualstudio.code", "--file-forwarding", "@@", "@@"]),
    ('broken "quote %U', ["broken", '"quote']),
])
def test_parse_exec(line, argv):
    assert wl.parse_exec(line) == argv


# ---------------- AT-SPI coordinates ----------------

WIN = {"x": 400, "y": 300, "w": 800, "h": 600}


def test_window_relative_detected_and_fixed():
    items = [{"x": 10, "y": 5, "w": 100, "h": 30}, {"x": 200, "y": 400, "w": 50, "h": 20}]
    assert wl.window_relative(items, WIN) is True
    fixed = wl._fix_items([dict(i) for i in items], WIN)
    assert (fixed[0]["x"], fixed[0]["y"]) == (410, 305)


def test_window_absolute_kept():
    items = [{"x": 410, "y": 305, "w": 100, "h": 30}, {"x": 600, "y": 700, "w": 50, "h": 20}]
    assert wl.window_relative(items, WIN) is False
    assert wl._fix_items([dict(i) for i in items], WIN)[0]["x"] == 410


def test_window_at_origin_and_zero_geometry():
    assert wl.window_relative([{"x": 10, "y": 10, "w": 5, "h": 5}], {"x": 0, "y": 0}) is False
    fixed = wl._fix_items([{"x": 0, "y": 0, "w": 0, "h": 0, "name": "ghost"}], WIN)
    assert "x" not in fixed[0]


def test_window_relative_env_override(monkeypatch):
    absolute_looking = [{"x": 410, "y": 305, "w": 100, "h": 30}]
    monkeypatch.setenv("DESKTOP_ATSPI_COORDS", "window")
    assert wl.window_relative(absolute_looking, WIN) is True
    monkeypatch.setenv("DESKTOP_ATSPI_COORDS", "absolute")
    assert wl.window_relative([{"x": 1, "y": 1, "w": 5, "h": 5}], WIN) is False


# ---------------- backend behaviour (all processes stubbed) ----------------

@pytest.mark.parametrize("compositor,real", [("hyprland", True), ("sway", False), ("kde", False),
                                              ("gnome", False), ("river", False)])
def test_cursor_is_real_per_compositor(monkeypatch, compositor, real):
    assert make(monkeypatch, compositor).cursor_is_real is real


def test_cursor_hyprland_queries_compositor(monkeypatch):
    b = make(monkeypatch, "hyprland")
    monkeypatch.setattr(b, "_run", lambda *cmd, **k: b"123.6, 456\n" if cmd[:2] == ("hyprctl", "cursorpos") else b"")
    assert b.cursor() == (123, 456)


def test_cursor_elsewhere_echoes_last_move_including_origin(monkeypatch):
    b = make(monkeypatch, "sway")
    b._mon_cache = (float("inf"), [{"left": 0, "top": 0, "width": 2000, "height": 1000}] * 2)
    assert b.cursor() == (1000, 500)  # nothing moved yet: centre of the first monitor
    monkeypatch.setattr(b, "_run", lambda *cmd, **k: b"")
    b.move(0, 0)  # (0, 0) is a real position, not "unknown"
    assert b.cursor() == (0, 0)
    b.move(17, 42)
    assert b.cursor() == (17, 42)


def test_type_text_empty_does_nothing(monkeypatch):
    b = make(monkeypatch, "sway")
    b.type_text("")  # the autouse fixture would raise on any process


def test_password_fields_refused_at_backend_level(monkeypatch):
    b = make(monkeypatch, "gnome")
    monkeypatch.setattr(b, "_atspi", lambda *a: pytest.fail("AT-SPI called for a password field"))
    item = {"path": "0/1", "role": "password text", "name": "Пароль"}
    assert b.a11y_act({"x": 0, "y": 0, "w": 1, "h": 1}, item) == {"error": "password"}
    assert b.a11y_set_text({"x": 0, "y": 0, "w": 1, "h": 1}, item, "hunter2") == {"error": "password"}


@pytest.mark.parametrize("exec_line,stem,app", [
    ("/usr/share/code/code --unity-launch %F", "code", "code"),
    ("flatpak run com.visualstudio.code %F", "com.visualstudio.code", "vscode"),
    ("/usr/bin/discord", "discord", "discord"),
    ("/opt/Obsidian/obsidian %u", "obsidian", "obsidian"),
    ("/usr/bin/google-chrome-stable %U", "google-chrome", "chrome"),
])
def test_launch_adds_accessibility_flag_for_chromium_like(monkeypatch, tmp_path, exec_line, stem, app):
    desktop = tmp_path / f"{stem}.desktop"
    desktop.write_text(f"[Desktop Entry]\nName=X\nExec={exec_line}\n")
    b = make(monkeypatch, "sway")
    spawned = []
    monkeypatch.setattr(b, "_desktop_files", lambda q: [desktop])
    monkeypatch.setattr(b, "_spawn", lambda *cmd: spawned.append(cmd))
    b.launch(app)
    assert spawned and spawned[0][-1] == "--force-renderer-accessibility"


def test_launch_plain_app_uses_gtk_launch(monkeypatch, tmp_path):
    desktop = tmp_path / "org.gnome.gedit.desktop"
    desktop.write_text("[Desktop Entry]\nExec=gedit %U\n")
    b = make(monkeypatch, "sway")
    spawned = []
    monkeypatch.setattr(b, "_desktop_files", lambda q: [desktop])
    monkeypatch.setattr(b, "_spawn", lambda *cmd: spawned.append(cmd))
    monkeypatch.setattr(b, "_has", lambda tool: tool == "gtk-launch")
    b.launch("gedit")
    assert spawned == [("gtk-launch", "org.gnome.gedit")]


def _png(w=1, h=1) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h)).save(buf, "PNG")
    return buf.getvalue()


def _stub_doctor_env(monkeypatch, b, tools: set[str], run):
    monkeypatch.setattr(b, "_has", lambda tool: tool in tools)
    monkeypatch.setattr(b, "_run", run)
    monkeypatch.setattr(b, "_syspy", lambda *a, **k: pytest.fail("system python (portal) called by doctor"))
    monkeypatch.setattr(b, "_shot_once", lambda m: pytest.fail(f"doctor took a full {m} screenshot"))
    monkeypatch.setattr(b, "_full_shot", lambda: pytest.fail("doctor took a full screenshot"))
    monkeypatch.setattr(b, "_ydo_is_legacy", lambda: False)
    monkeypatch.setattr(b, "_gnome_ext", lambda *a: None)

    class Done:
        returncode = 0
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Done())  # only `python -c "import pyatspi"`


def _fail_run(*cmd, **k):
    raise BackendError(f"{cmd[0]}: нет")


def test_doctor_gnome_never_touches_portal(monkeypatch):
    b = make(monkeypatch, "gnome")
    _stub_doctor_env(monkeypatch, b, {"wl-copy", "wl-paste"}, _fail_run)
    rows = {name: (ok, note) for name, ok, note in b.doctor()}
    assert rows["скриншот"][0] is True and "портал" in rows["скриншот"][1]
    assert rows["мониторы"][0] is False
    # wl-clipboard present but no ydotool: the row must say paste cannot be pressed, not "буфер восстанавливается"
    ok, note = rows["ввод текста"]
    assert ok is False and "восстанавливается" not in note and "нечем нажать" in note
    assert rows["клавиатура"][0] is False
    assert rows["детектор человека"][0] is False and "Hyprland" in rows["детектор человека"][1]
    assert rows["позиция курсора"][0] is False


def test_doctor_gnome_shell_dbus_only_introspected(monkeypatch):
    b = make(monkeypatch, "gnome")
    calls = []

    def run(*cmd, **k):
        calls.append(cmd)
        if cmd[:2] == ("gdbus", "introspect"):
            return b"node {}"
        raise BackendError("нет")
    _stub_doctor_env(monkeypatch, b, {"gdbus"}, run)
    rows = {name: (ok, note) for name, ok, note in b.doctor()}
    assert rows["скриншот"][0] is True and "org.gnome.Shell.Screenshot" in rows["скриншот"][1]
    assert not any("org.gnome.Shell.Screenshot.Screenshot" in c for cmd in calls for c in cmd)


def test_doctor_hyprland_grim_1x1_and_takeover_row(monkeypatch):
    b = make(monkeypatch, "hyprland")
    calls = []

    def run(*cmd, **k):
        calls.append(cmd)
        if cmd[0] == "grim":
            return _png()
        if cmd[:2] == ("hyprctl", "monitors"):
            return b'[{"x":0,"y":0,"width":1920,"height":1080,"scale":1,"transform":0}]'
        raise BackendError("нет")
    _stub_doctor_env(monkeypatch, b, {"grim", "hyprctl", "wtype"}, run)
    rows = {name: (ok, note) for name, ok, note in b.doctor()}
    assert ("grim", "-t", "png", "-g", "0,0 1x1", "-") in calls
    assert rows["скриншот"][0] is True and "1x1" in rows["скриншот"][1]
    assert rows["мониторы"] == (True, "1 шт., рабочий стол 1920x1080")
    assert rows["движение мыши"][0] is True
    assert rows["клики, прокрутка, drag"][0] is False  # no ydotool: clicks can't work, say so
    ok, note = rows["детектор человека"]
    assert ok is True and "мышь" in note and "клавиатур" in note
    assert rows["позиция курсора"] == (True, "hyprctl cursorpos")


def test_doctor_grim_failure_falls_back_to_next_method(monkeypatch):
    b = make(monkeypatch, "river")
    _stub_doctor_env(monkeypatch, b, {"grim"}, _fail_run)
    ok, note = {n: (o, t) for n, o, t in b.doctor()}["скриншот"]
    assert ok is True and "grim не сработал" in note and "портал" in note
