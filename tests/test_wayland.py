"""Pure tests of the Wayland backend: no display, no compositor, nothing real is executed."""
from __future__ import annotations

import io
import subprocess

import pytest
from PIL import Image

from desktop_control import desktop_entry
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

    def no_compositor():
        raise wl.PointerError("no compositor in unit tests")
    monkeypatch.setattr(wl, "VirtualPointer", no_compositor)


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
    ("flatpak run com.visualstudio.code %F", "com.visualstudio.code", "code"),
    ("/usr/bin/discord", "discord", "discord"),
    ("/opt/Obsidian/obsidian %u", "obsidian", "obsidian"),
    ("/usr/bin/google-chrome-stable %U", "google-chrome", "chrome"),
    ("env BAMF_DESKTOP_FILE_HINT=/x.desktop /snap/bin/slack %U", "my-chat", "my-chat"),
    ("flatpak run --branch=stable --arch=x86_64 com.discordapp.Discord", "discord-flatpak", "discord-flatpak"),
    ('sh -c "exec /opt/brave.com/brave/brave-browser %U"', "web", "web"),
])
def test_launch_adds_accessibility_flag_for_chromium_like(monkeypatch, tmp_path, exec_line, stem, app):
    (tmp_path / f"{stem}.desktop").write_text(f"[Desktop Entry]\nName=X\nExec={exec_line}\n")
    monkeypatch.setattr(desktop_entry, "APP_DIRS", [str(tmp_path)])
    b = make(monkeypatch, "sway")
    spawned = []
    monkeypatch.setattr(b, "_spawn", lambda *cmd, **k: spawned.append(cmd))
    b.launch(app)
    assert spawned and spawned[0][-1] == "--force-renderer-accessibility"
    assert spawned[0][:-1] == tuple(desktop_entry.parse_exec(exec_line))


@pytest.mark.parametrize("exec_line", [
    "/usr/bin/codeblocks --chrome-theme %F",   # a word in the arguments is not the program
    "env NAME=slack /usr/bin/gedit %U",        # nor an env value
    "sh -c 'notify-send discord'",             # nor an argument inside sh -c
])
def test_launch_classifies_by_program_not_raw_exec_line(monkeypatch, tmp_path, exec_line):
    (tmp_path / "tool.desktop").write_text(f"[Desktop Entry]\nExec={exec_line}\n")
    monkeypatch.setattr(desktop_entry, "APP_DIRS", [str(tmp_path)])
    b = make(monkeypatch, "sway")
    spawned = []
    monkeypatch.setattr(b, "_spawn", lambda *cmd, **k: spawned.append(cmd))
    monkeypatch.setattr(b, "_has", lambda tool: tool == "gtk-launch")
    b.launch("tool")
    assert spawned == [("gtk-launch", "tool")]


def test_launch_plain_app_uses_gtk_launch(monkeypatch, tmp_path):
    (tmp_path / "org.gnome.gedit.desktop").write_text("[Desktop Entry]\nExec=gedit %U\n")
    monkeypatch.setattr(desktop_entry, "APP_DIRS", [str(tmp_path)])
    b = make(monkeypatch, "sway")
    spawned = []
    monkeypatch.setattr(b, "_spawn", lambda *cmd, **k: spawned.append(cmd))
    monkeypatch.setattr(b, "_has", lambda tool: tool == "gtk-launch")
    b.launch("gedit")
    assert spawned == [("gtk-launch", "org.gnome.gedit")]


def test_launch_skips_hidden_and_nodisplay_fuzzy_matches(monkeypatch, tmp_path):
    for name, body in {"tg-url": "Exec=telegram -- %u\nNoDisplay=true\n", "org.telegram.desktop": "Exec=telegram %u\n",
                       "tg-old": "Exec=telegram\nHidden=true\n"}.items():
        (tmp_path / f"{name}.desktop").write_text("[Desktop Entry]\n" + body)
    monkeypatch.setattr(desktop_entry, "APP_DIRS", [str(tmp_path)])
    b = make(monkeypatch, "sway")
    spawned = []
    monkeypatch.setattr(b, "_spawn", lambda *cmd, **k: spawned.append(cmd))
    monkeypatch.setattr(b, "_has", lambda tool: tool == "gtk-launch")
    b.launch("t")
    assert spawned == [("gtk-launch", "org.telegram.desktop")]


# ---------------- type_text newline contract ----------------

@pytest.mark.parametrize("text,calls", [
    ("hello", [["--", "hello"]]),
    ("-rf", [["--", "-rf"]]),
    ("a\nb", [["--", "a"], ["-M", "shift", "-k", "Return", "-m", "shift", "--", "b"]]),
    ("a\r\nb\rc", [["--", "a"], ["-M", "shift", "-k", "Return", "-m", "shift", "--", "b"],
                    ["-M", "shift", "-k", "Return", "-m", "shift", "--", "c"]]),
    ("x\ty\n", [["--", "x"], ["-k", "Tab", "--", "y"], ["-M", "shift", "-k", "Return", "-m", "shift"]]),
    ("\n\n", [["-M", "shift", "-k", "Return", "-m", "shift", "-M", "shift", "-k", "Return", "-m", "shift"]]),
    ("привет\nмир", [["--", "привет"], ["-M", "shift", "-k", "Return", "-m", "shift", "--", "мир"]]),
])
def test_wtype_text_calls(text, calls):
    assert wl.wtype_text_calls(text) == calls
    assert not any("\n" in a or "\r" in a for c in calls for a in c)


def test_type_text_wtype_runs_each_call(monkeypatch):
    b = make(monkeypatch, "sway")
    runs = []
    monkeypatch.setattr(b, "_has", lambda tool: tool == "wtype")
    monkeypatch.setattr(b, "_run", lambda *cmd, **k: runs.append(cmd) or b"")
    monkeypatch.setattr(b, "terminal_paste_combo", lambda: None)  # not a terminal (asked since 5.1)
    b.type_text("one\ntwo")
    assert runs == [("wtype", "--", "one"), ("wtype", "-M", "shift", "-k", "Return", "-m", "shift", "--", "two")]


def _paste_backend(monkeypatch, terminal):
    b = make(monkeypatch, "gnome")
    log, clip = [], {"data": b"old"}
    monkeypatch.setattr(b, "_has", lambda tool: tool in ("wl-copy", "wl-paste"))
    monkeypatch.setattr(b, "terminal_paste_combo", lambda: terminal)
    monkeypatch.setattr(b, "_clip_get", lambda sel: ("text/plain", b"old"))

    def clip_set(data, sel, mime="text/plain;charset=utf-8"):
        clip["data"] = data
        log.append(("clip", data))
    monkeypatch.setattr(b, "_clip_set", clip_set)
    monkeypatch.setattr(b, "keys", lambda combos: log.append(("keys", *combos)))
    monkeypatch.setattr(b, "_run", lambda *cmd, **k: clip["data"])
    monkeypatch.setattr(wl.time, "sleep", lambda s: None)
    return b, log, clip


def test_type_text_paste_path_follows_newline_contract(monkeypatch):
    b, log, clip = _paste_backend(monkeypatch, None)
    b.type_text("a\r\nb\tc")
    assert log == [("clip", b"a"), ("keys", "ctrl+v"), ("keys", "shift+Return"), ("clip", b"b"), ("keys", "ctrl+v"),
                   ("keys", "Tab"), ("clip", b"c"), ("keys", "ctrl+v"), ("clip", b"old")]
    assert clip["data"] == b"old"


def test_type_text_paste_path_terminal_trailing_newline_is_return(monkeypatch):
    b, log, _ = _paste_backend(monkeypatch, "ctrl+shift+v")
    b.type_text("ls\n")
    assert log == [("clip", b"ls"), ("keys", "ctrl+shift+v"), ("keys", "Return"), ("clip", b"old")]


def test_type_text_paste_path_terminal_refuses_multiline(monkeypatch):
    b, log, _ = _paste_backend(monkeypatch, "ctrl+shift+v")
    with pytest.raises(BackendError, match="newline"):
        b.type_text("ls\npwd")
    assert log == []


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
    raise BackendError(f"{cmd[0]}: missing")


def test_doctor_gnome_never_touches_portal(monkeypatch):
    b = make(monkeypatch, "gnome")
    _stub_doctor_env(monkeypatch, b, {"wl-copy", "wl-paste"}, _fail_run)
    rows = {name: (ok, note) for name, ok, note in b.doctor()}
    assert rows["screenshot"][0] is True and "portal" in rows["screenshot"][1]
    assert rows["monitors"][0] is False
    # wl-clipboard present but no ydotool: the row must say paste cannot be pressed, not "the clipboard is restored"
    ok, note = rows["text input"]
    assert ok is False and "restored" not in note and "nothing can press paste" in note
    assert rows["keyboard"][0] is False
    assert rows["human detector"][0] is False and "Hyprland" in rows["human detector"][1]
    assert rows["cursor position"][0] is False


def test_doctor_gnome_shell_dbus_only_introspected(monkeypatch):
    b = make(monkeypatch, "gnome")
    calls = []

    def run(*cmd, **k):
        calls.append(cmd)
        if cmd[:2] == ("gdbus", "introspect"):
            return b"node {}"
        raise BackendError("missing")
    _stub_doctor_env(monkeypatch, b, {"gdbus"}, run)
    rows = {name: (ok, note) for name, ok, note in b.doctor()}
    assert rows["screenshot"][0] is True and "org.gnome.Shell.Screenshot" in rows["screenshot"][1]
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
        raise BackendError("missing")
    _stub_doctor_env(monkeypatch, b, {"grim", "hyprctl", "wtype"}, run)
    rows = {name: (ok, note) for name, ok, note in b.doctor()}
    assert ("grim", "-t", "png", "-g", "0,0 1x1", "-") in calls
    assert rows["screenshot"][0] is True and "1x1" in rows["screenshot"][1]
    assert rows["monitors"] == (True, "1 monitor(s), desktop 1920x1080")
    assert rows["mouse movement"][0] is None  # 4.1: not probed, so not a tick
    assert rows["clicks, scroll, drag"][0] is False  # no ydotool: clicks can't work, say so
    ok, note = rows["human detector"]
    assert ok is True and "mouse" in note and "keyboard" in note
    assert rows["cursor position"] == (True, "hyprctl cursorpos")


def test_doctor_grim_failure_falls_back_to_next_method(monkeypatch):
    b = make(monkeypatch, "river")
    _stub_doctor_env(monkeypatch, b, {"grim"}, _fail_run)
    ok, note = {n: (o, t) for n, o, t in b.doctor()}["screenshot"]
    assert ok is True and "grim failed" in note and "portal" in note


def test_doctor_grim_probe_at_first_monitor_origin(monkeypatch):
    b = make(monkeypatch, "hyprland")
    calls = []

    def run(*cmd, **k):
        calls.append(cmd)
        if cmd[0] == "grim":
            return _png()
        if cmd[:2] == ("hyprctl", "monitors"):
            return (b'[{"x":-1920,"y":200,"width":1920,"height":1080,"scale":1,"transform":0},'
                    b'{"x":0,"y":0,"width":2560,"height":1440,"scale":1,"transform":0}]')
        raise BackendError("missing")
    _stub_doctor_env(monkeypatch, b, {"grim", "hyprctl"}, run)
    b.doctor()
    grims = [c for c in calls if c[0] == "grim"]
    assert grims == [("grim", "-t", "png", "-g", "-1920,200 1x1", "-")]
    assert wl.WaylandBackend.doctor_covers_screenshot is True
