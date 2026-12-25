"""X11 backend pieces that need no display: parsers, launch decisions, clipboard and windows() logic
with subprocess faked out."""
import subprocess
import types

import pytest

from desktop_control import desktop_entry
from desktop_control.backends import x11
from desktop_control.backends.base import BackendError
from desktop_control.backends.x11 import (
    X11Backend,
    check_key,
    parse_tree_geometry,
    parse_xprop_props,
)
from desktop_control.keys import PUNCT_NAMES

TREE = '''
xwininfo: Window id: 0x546 (the root window) (has no name)

  Root window id: 0x546 (the root window) (has no name)
  Parent window id: 0x0 (none)
     5 children:
     0x5400004 "Orca": ("orca-ide" "orca-ide")  1820x1020+-13+73  +-13+73
     0x4800020 "Review +1+2 | Chrome": ("google-chrome" "Google-chrome")  1920x1080+0+0  +0+0
     0x2800bcb (has no name): ()  834x508+80+82  +80+82
        1 child:
        0x6000052 "◐ Freefall": ("gnome-terminal-server" "Gnome-terminal")  814x458+10+40  +90+122
     0x44032cc "nemo": ("nemo" "Nemo")  1x1+-99+-99  +-99+-99
'''


def test_parse_tree_geometry():
    g = parse_tree_geometry(TREE)
    assert g[0x5400004] == (-13, 73, 1820, 1020)
    assert g[0x4800020] == (0, 0, 1920, 1080)  # "+1+2" inside the title does not confuse it
    assert g[0x6000052] == (90, 122, 814, 458)  # reparented client: absolute, not relative
    assert g[0x44032cc] == (-99, -99, 1, 1)
    assert 0x546 not in g
    assert parse_tree_geometry("") == {}


def test_parse_xprop_props():
    out = ("_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_NORMAL\n"
           "_NET_WM_STATE(ATOM) = _NET_WM_STATE_HIDDEN, _NET_WM_STATE_SKIP_TASKBAR\n")
    p = parse_xprop_props(out)
    assert p["_NET_WM_WINDOW_TYPE"] == "_NET_WM_WINDOW_TYPE_NORMAL"
    assert "HIDDEN" in p["_NET_WM_STATE"]
    p = parse_xprop_props("_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_DOCK\n_NET_WM_STATE:  not found.\n")
    assert "DOCK" in p["_NET_WM_WINDOW_TYPE"] and p["_NET_WM_STATE"] == ""


def test_check_key_accepts_canonical_names():
    for k in ("a", "1", "Return", "F5", "space", "BackSpace", *PUNCT_NAMES):
        check_key(k)


@pytest.mark.skipif(x11._is_keysym is None, reason="no libX11")
def test_check_key_uses_x_keysyms():
    check_key("XF86AudioMute")
    check_key("Pause")
    with pytest.raises(BackendError):
        check_key("NoSuchKeyName")


def bare_backend():
    return X11Backend.__new__(X11Backend)  # skip __init__: no display needed


def test_keys_validates_before_sending(monkeypatch):
    sent = []
    monkeypatch.setattr(x11, "xdo", lambda *a: sent.append(a))
    b = bare_backend()
    b.keys(["ctrl+plus", "ctrl+minus", "Return"])
    assert sent == [("key", "--clearmodifiers", "--delay", "60", "ctrl+plus", "ctrl+minus", "Return")]
    with pytest.raises(BackendError):
        b.keys(["Return", "hyper+a"])
    assert len(sent) == 1


# ---------------- type_text ----------------

class FakeClip:
    def __init__(self, cls):
        self.cls = cls
        self.sel = {"clipboard": b"old clipboard", "primary": b"old primary"}
        self.keys = []

    def install(self, monkeypatch, b):
        monkeypatch.setattr(b, "_active_class", lambda: self.cls)
        monkeypatch.setattr(x11, "xdo", lambda *a: self.keys.append(a[-1]))
        monkeypatch.setattr(x11.time, "sleep", lambda s: None)
        monkeypatch.setattr(X11Backend, "_clip_get",
                            staticmethod(lambda selection="clipboard": ("UTF8_STRING", self.sel[selection])))

        def clip_set(data, target="UTF8_STRING", selection="clipboard"):
            self.sel[selection] = data
        monkeypatch.setattr(X11Backend, "_clip_set", staticmethod(clip_set))

        def fake_run(cmd, **kw):
            assert kw.get("stdin") is subprocess.DEVNULL or "input" in kw
            sel = cmd[cmd.index("-selection") + 1]
            return types.SimpleNamespace(stdout=self.sel[sel], returncode=0)
        monkeypatch.setattr(x11.subprocess, "run", fake_run)


def test_type_text_legacy_terminal_restores_primary(monkeypatch):
    b, f = bare_backend(), FakeClip('"xterm", "XTerm"')
    f.install(monkeypatch, b)
    b.type_text("hello")
    assert f.keys == ["shift+Insert"]
    assert f.sel == {"clipboard": b"old clipboard", "primary": b"old primary"}


def test_type_text_restores_clipboard(monkeypatch):
    b, f = bare_backend(), FakeClip('"gedit", "Gedit"')
    f.install(monkeypatch, b)
    b.type_text("привет")
    assert f.keys == ["ctrl+v"]
    assert f.sel == {"clipboard": b"old clipboard", "primary": b"old primary"}


def test_type_text_terminal_uses_ctrl_shift_v(monkeypatch):
    b, f = bare_backend(), FakeClip('"gnome-terminal-server", "Gnome-terminal"')
    f.install(monkeypatch, b)
    b.type_text("ls")
    assert f.keys == ["ctrl+shift+v"]


def test_type_text_terminal_trailing_newline_pastes_line_then_return(monkeypatch):
    b, f = bare_backend(), FakeClip('"gnome-terminal-server", "Gnome-terminal"')
    f.install(monkeypatch, b)
    pasted = []
    orig = X11Backend._clip_set

    def spy(data, target="UTF8_STRING", selection="clipboard"):
        pasted.append(data)
        orig(data, target, selection)
    monkeypatch.setattr(X11Backend, "_clip_set", staticmethod(spy))
    b.type_text("ls -la\r\n")
    assert pasted[0] == b"ls -la"
    assert f.keys == ["ctrl+shift+v", "Return"]


def test_type_text_terminal_lone_newline_is_just_return(monkeypatch):
    b, f = bare_backend(), FakeClip('"xterm", "XTerm"')
    f.install(monkeypatch, b)
    b.type_text("\n")
    assert f.keys == ["Return"]


@pytest.mark.parametrize("cls", ['"gnome-terminal-server", "Gnome-terminal"', '"kitty", "kitty"', '"xterm", "XTerm"'])
@pytest.mark.parametrize("text", ["ls\npwd", "ls\n\n", "\nls", "a\rb\n"])
def test_type_text_terminal_refuses_inner_newlines(monkeypatch, cls, text):
    b, f = bare_backend(), FakeClip(cls)
    f.install(monkeypatch, b)
    with pytest.raises(BackendError, match="newline"):
        b.type_text(text)
    assert f.keys == [] and f.sel == {"clipboard": b"old clipboard", "primary": b"old primary"}


def test_type_text_newlines_pasted_as_is_outside_terminals(monkeypatch):
    b, f = bare_backend(), FakeClip('"gedit", "Gedit"')
    f.install(monkeypatch, b)
    pasted = []
    orig = X11Backend._clip_set

    def spy(data, target="UTF8_STRING", selection="clipboard"):
        pasted.append(data)
        orig(data, target, selection)
    monkeypatch.setattr(X11Backend, "_clip_set", staticmethod(spy))
    b.type_text("one\ntwo\n")
    assert pasted[0] == b"one\ntwo\n" and f.keys == ["ctrl+v"]


def test_doctor_covers_screenshot_flag():
    assert X11Backend.doctor_covers_screenshot is True


def test_type_text_empty_does_nothing(monkeypatch):
    b = bare_backend()
    monkeypatch.setattr(b, "_active_class", lambda: pytest.fail("must not touch anything"))
    b.type_text("")


# ---------------- windows ----------------

WMCTRL = ("0x02e00003  0 2008   0    0    1920 1080 nemo-desktop.Nemo-desktop  host Рабочий стол\n"
          "0x05400004  0 26932  -26  146  1820 1020 orca-ide.orca-ide     host Orca\n"
          "0x06000052  1 4558   100  162  814  458  gnome-terminal-server.Gnome-terminal  host ◐ Freefall\n")


class FakePopen:
    props = {"0x02e00003": b"_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_DESKTOP\n",
             "0x05400004": b"_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_NORMAL\n_NET_WM_STATE:  not found.\n",
             "0x06000052": b"_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_NORMAL\n"
                           b"_NET_WM_STATE(ATOM) = _NET_WM_STATE_HIDDEN\n"}
    calls = []

    def __init__(self, cmd, **kw):
        assert cmd[:2] == ["xprop", "-id"] and {"_NET_WM_WINDOW_TYPE", "_NET_WM_STATE"} <= set(cmd[3:])
        FakePopen.calls.append(cmd[2])
        self.out = self.props[cmd[2]]

    def communicate(self, timeout=None):
        return self.out, b""


def fake_wm(monkeypatch, rc=0, out=WMCTRL, err=""):
    FakePopen.calls = []

    def fake_sub_run(cmd, **kw):
        assert cmd[0] == "wmctrl"
        return types.SimpleNamespace(returncode=rc, stdout=out.encode(), stderr=err.encode())

    def fake_run(*cmd, **kw):
        if cmd[0] == "xdotool":
            return str(0x05400004)
        if cmd[:3] == ("xwininfo", "-root", "-tree"):
            return TREE
        raise AssertionError(cmd)
    monkeypatch.setattr(x11.subprocess, "run", fake_sub_run)
    monkeypatch.setattr(x11.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(x11, "run", fake_run)


def test_windows(monkeypatch):
    fake_wm(monkeypatch)
    ws = bare_backend().windows()
    assert [w["title"] for w in ws] == ["Orca", "◐ Freefall"]  # desktop window dropped
    orca, term = ws
    assert (orca["x"], orca["y"], orca["w"], orca["h"]) == (-13, 73, 1820, 1020)
    assert (term["x"], term["y"], term["w"], term["h"]) == (90, 122, 814, 458)
    assert orca["active"] and not term["active"]
    assert term["hidden"] and not orca["hidden"]
    assert term["desk"] == 1 and term["pid"] == 4558 and term["app"] == "gnome-terminal-server.Gnome-terminal"
    assert sorted(FakePopen.calls) == ["0x02e00003", "0x05400004", "0x06000052"]  # one xprop per window


def test_windows_empty_list(monkeypatch):
    fake_wm(monkeypatch, out="")
    assert bare_backend().windows() == []
    assert FakePopen.calls == []


def test_windows_without_window_manager(monkeypatch):
    fake_wm(monkeypatch, rc=1, out="", err="Cannot get client list properties. \n(_NET_CLIENT_LIST or _WIN_CLIENT_LIST)")
    assert bare_backend().windows() == []


def test_windows_real_failure(monkeypatch):
    fake_wm(monkeypatch, rc=1, out="", err="Cannot open display.")
    with pytest.raises(BackendError, match="the window manager is not responding"):
        bare_backend().windows()


# ---------------- launch ----------------

def fake_apps(monkeypatch, tmp_path, entries):
    d = tmp_path / "apps"
    d.mkdir()
    for name, body in entries.items():
        (d / f"{name}.desktop").write_text("[Desktop Entry]\n" + body)
    monkeypatch.setattr(desktop_entry, "APP_DIRS", [str(d)])
    spawned = []
    monkeypatch.setattr(x11, "spawn", lambda *a: spawned.append(a))
    return spawned


def test_launch_codeblocks_gets_no_chromium_flag(monkeypatch, tmp_path):
    spawned = fake_apps(monkeypatch, tmp_path, {"codeblocks": "Exec=codeblocks %F\n"})
    bare_backend().launch("codeblocks")
    assert spawned == [("gtk-launch", "codeblocks")]


def test_launch_chromium_by_exec_line(monkeypatch, tmp_path):
    spawned = fake_apps(monkeypatch, tmp_path, {"my-browser": "Exec=/usr/bin/google-chrome-stable %U\n"})
    bare_backend().launch("my-browser")
    assert spawned == [("/usr/bin/google-chrome-stable", "--force-renderer-accessibility")]


def test_launch_chromium_by_id(monkeypatch, tmp_path):
    spawned = fake_apps(monkeypatch, tmp_path, {"com.visualstudio.code": "Exec=/app/bin/launcher --x=100%% %F\n"})
    bare_backend().launch("code")
    assert spawned == [("/app/bin/launcher", "--x=100%", "--force-renderer-accessibility")]


def test_launch_accessibility_off(monkeypatch, tmp_path):
    spawned = fake_apps(monkeypatch, tmp_path, {"google-chrome": "Exec=/usr/bin/google-chrome-stable %U\n"})
    bare_backend().launch("google-chrome", accessibility=False)
    assert spawned == [("gtk-launch", "google-chrome")]


def test_launch_skips_hidden_fuzzy_matches(monkeypatch, tmp_path):
    spawned = fake_apps(monkeypatch, tmp_path, {
        "tg-url": "Exec=telegram -- %u\nNoDisplay=true\n",
        "org.telegram.desktop": "Exec=telegram %u\n",
        "tg-old": "Exec=telegram\nHidden=true\n",
    })
    bare_backend().launch("t")
    assert spawned == [("gtk-launch", "org.telegram.desktop")]


def test_launch_exact_hidden_entry_still_wins(monkeypatch, tmp_path):
    spawned = fake_apps(monkeypatch, tmp_path, {"helper": "Exec=helper\nNoDisplay=true\n",
                                                "helper-gui": "Exec=helper-gui\n"})
    bare_backend().launch("helper")
    assert spawned == [("gtk-launch", "helper")]


# ---------------- accessibility ----------------

def test_a11y_refuses_password_fields_before_the_helper(monkeypatch):
    b = bare_backend()
    monkeypatch.setattr(b, "_atspi", lambda *a: pytest.fail("helper must not run"))
    item = {"path": "0.1", "role": "password text", "name": "Пароль"}
    assert b.a11y_act({}, item) == {"error": "password"}
    assert b.a11y_set_text({}, item, "secret") == {"error": "password"}


def test_windows_fall_back_to_xprop_when_wmctrl_crashes(monkeypatch):
    """wmctrl segfaults on some Tk windows; windows() must still list them via _NET_CLIENT_LIST."""
    import subprocess as sp

    from desktop_control.backends import x11

    def fake_run(*cmd, **kw):
        if cmd[:2] == ("xdotool", "getactivewindow"):
            return "16777222\n"
        if cmd[:3] == ("xprop", "-root", "_NET_CLIENT_LIST"):
            return "_NET_CLIENT_LIST(WINDOW): window id # 0x1000006\n"
        if cmd[:3] == ("xprop", "-id", "0x01000006"):
            return ('_NET_WM_DESKTOP(CARDINAL) = 0\n_NET_WM_PID(CARDINAL) = 4242\n'
                    'WM_CLASS(STRING) = "tk_entry", "Tk"\n_NET_WM_NAME(UTF8_STRING) = "dc-test-entry"\n')
        if cmd[:2] == ("xwininfo", "-root"):
            return ""
        if cmd[0] == "xwininfo":
            return "  Absolute upper-left X:  10\n  Absolute upper-left Y:  20\n  Width: 300\n  Height: 80\n"
        return ""

    class Crash:
        returncode, stdout, stderr = -11, b"", b""

    monkeypatch.setattr(x11, "run", fake_run)
    monkeypatch.setattr(sp, "run", lambda *a, **k: Crash())
    b = x11.X11Backend.__new__(x11.X11Backend)
    monkeypatch.setattr(b, "_props_all", lambda ids: {}, raising=False)
    ws = b.windows()
    assert [(w["id"], w["title"], w["app"], w["pid"], w["active"]) for w in ws] == [
        ("0x01000006", "dc-test-entry", "tk_entry.Tk", 4242, True)]
    assert (ws[0]["x"], ws[0]["y"], ws[0]["w"], ws[0]["h"]) == (10, 20, 300, 80)


def test_doctor_reports_screenshot_at_root_origin(monkeypatch):
    from PIL import Image
    b = bare_backend()
    b._idle, b._sys_py = None, "/usr/bin/python3"
    grabs = []
    monkeypatch.setattr(b, "monitors", lambda: [{"left": -1920, "top": 0, "width": 3840, "height": 1080}])
    monkeypatch.setattr(b, "grab", lambda *a: grabs.append(a) or Image.new("RGB", (32, 32)))
    monkeypatch.setattr(x11.shutil, "which", lambda t: None)
    monkeypatch.setattr(x11.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=1))
    rows = {n: (ok, note) for n, ok, note in b.doctor()}
    assert grabs == [(-1920, 0, 32, 32)]
    assert rows["screenshot"][0] is True


# ---------------- pointer: no `mousemove --sync` (hangs ~15 s when the pointer is already there) ----------------

def test_pointer_moves_never_use_sync(monkeypatch):
    sent = []
    monkeypatch.setattr(x11, "xdo", lambda *a: sent.append(a))
    b = bare_backend()
    b.move(10, 20)
    b.click(10, 20)
    b.scroll(10, 20, "down", 3)
    assert sent == [("mousemove", "10", "20"),
                    ("mousemove", "10", "20", "click", "--repeat", "1", "--delay", "80", "1"),
                    ("mousemove", "10", "20", "click", "--repeat", "3", "--delay", "30", "5")]


# ---------------- clipboard: plain text before HTML ----------------

@pytest.mark.parametrize("targets,want", [
    ("TARGETS\ntext/html\nUTF8_STRING\nSTRING\n", "UTF8_STRING"),
    ("TARGETS\ntext/html\nSTRING\n", "STRING"),
    ("TARGETS\ntext/html\n", "text/html"),
    ("TARGETS\ntext/html\nimage/png\nUTF8_STRING\n", "image/png"),
])
def test_clip_get_prefers_plain_text_over_html(monkeypatch, targets, want):
    monkeypatch.setattr(x11, "run", lambda *cmd, **kw: targets)
    asked = []

    def fake_run(cmd, **kw):
        asked.append(cmd[-1])
        return types.SimpleNamespace(returncode=0, stdout=b"data")
    monkeypatch.setattr(x11.subprocess, "run", fake_run)
    assert X11Backend._clip_get() == (want, b"data")
    assert asked == [want]


def test_type_text_waits_through_paste_settle_hook_before_restoring(monkeypatch):
    b, f = bare_backend(), FakeClip('"gedit", "Gedit"')
    f.install(monkeypatch, b)
    monkeypatch.setattr(x11.time, "sleep", lambda s: pytest.fail("no blind sleep: use wait_after_paste"))
    seen = []
    b.paste_settle = lambda cap: seen.append((cap, f.keys[:], f.sel["clipboard"]))
    b.type_text("hello")
    assert seen == [(0.6, ["ctrl+v"], b"hello")]  # after the paste, before the restore
    assert f.sel["clipboard"] == b"old clipboard"


def test_type_text_keeps_clipboard_the_user_changed_meanwhile(monkeypatch):
    b, f = bare_backend(), FakeClip('"gedit", "Gedit"')
    f.install(monkeypatch, b)
    b.paste_settle = lambda cap: f.sel.__setitem__("clipboard", b"user copied this")
    b.type_text("hello")
    assert f.sel["clipboard"] == b"user copied this"
