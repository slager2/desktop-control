"""DESKTOP_SCREEN: the agent's own screen. Pure parts and mocks only; test_bg_screen_live.py starts real servers."""
from __future__ import annotations

import os
import struct
import subprocess
import sys

import pytest

from desktop_control import bg_screen as B
from desktop_control import server as SRV
from desktop_control.backends import x11
from desktop_control.backends.base import BackendError

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="an X server of our own: Linux only")


@pytest.mark.parametrize("value", ["", "0", "off", "no", "false", None])
def test_off_by_default(value):
    assert B.mode({} if value is None else {"DESKTOP_SCREEN": value}) == ""


def test_modes_and_an_unknown_value_is_refused_not_ignored():
    assert B.mode({"DESKTOP_SCREEN": " Window "}) == "window"
    assert B.mode({"DESKTOP_SCREEN": "hidden"}) == "hidden"
    with pytest.raises(BackendError, match="window.*hidden"):  # silently using the human's screen would be worse
        B.mode({"DESKTOP_SCREEN": "background"})


def test_size():
    assert B.size({}) == "1366x768"
    assert B.size({"DESKTOP_SCREEN_SIZE": "1920X1080"}) == "1920x1080"
    for bad in ("big", "0x0", "1366", "99999x10", "1366x768 -ac"):
        with pytest.raises(BackendError, match="DESKTOP_SCREEN_SIZE"):
            B.size({"DESKTOP_SCREEN_SIZE": bad})


def test_apps_cannot_reach_the_human_session():
    human = {"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0", "XDG_SESSION_TYPE": "wayland", "DESKTOP_BACKEND": "wayland",
             "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1/bus", "AT_SPI_BUS_ADDRESS": "x", "SESSION_MANAGER": "y",
             "GTK_IM_MODULE": "ibus", "XMODIFIERS": "@im=ibus", "NO_AT_BRIDGE": "1", "HOME": "/home/me"}
    env = B.inner_env(human, ":7", "/x/auth", "unix:abstract=priv")
    assert env["DISPLAY"] == ":7" and env["XAUTHORITY"] == "/x/auth" and env["HOME"] == "/home/me"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:abstract=priv"
    assert env["XDG_SESSION_TYPE"] == "x11" and env["DESKTOP_BACKEND"] == "x11"
    assert env["GDK_BACKEND"] == "x11" and env["QT_QPA_PLATFORM"] == "xcb"
    # without the variable libwayland tries "wayland-0", the human's compositor: it must name one that is not there
    assert env["WAYLAND_DISPLAY"] not in ("", "wayland-0")
    for gone in ("AT_SPI_BUS_ADDRESS", "SESSION_MANAGER", "GTK_IM_MODULE", "XMODIFIERS", "NO_AT_BRIDGE"):
        assert gone not in env


def test_cookie_file_fits_any_display_and_is_private(tmp_path):
    f = tmp_path / "auth"
    B.write_auth(f)
    raw = f.read_bytes()
    assert raw[:6] == struct.pack(">HHH", 0xFFFF, 0, 0)
    assert b"MIT-MAGIC-COOKIE-1" in raw and len(raw) == 6 + 2 + 18 + 2 + 16
    assert f.stat().st_mode & 0o777 == 0o600


def test_missing_programs_are_named(monkeypatch):
    monkeypatch.setattr(B.shutil, "which", lambda p: None)
    with pytest.raises(BackendError, match="Xvfb.*apt install xvfb"):
        B.Screen({"DESKTOP_SCREEN": "hidden"}).start()
    with pytest.raises(BackendError, match="Xephyr.*xserver-xephyr"):
        B.Screen({"DESKTOP_SCREEN": "window"}).start()


def test_only_linux(monkeypatch):
    monkeypatch.setattr(B.sys, "platform", "darwin")
    with pytest.raises(BackendError, match="Linux"):
        B.Screen({"DESKTOP_SCREEN": "hidden"}).start()


# ---- a program of the human must not get the agent's windows, and the other way round ----

def test_browsers_get_a_profile_of_their_own(tmp_path):
    a = B.isolate(["/usr/bin/google-chrome-stable"], tmp_path, tmp_path)
    assert a[0] == "/usr/bin/google-chrome-stable"
    assert f"--user-data-dir={tmp_path}/google-chrome-stable" in a and "--password-store=basic" in a
    f = B.isolate(["env", "A=1", "firefox"], tmp_path, tmp_path)
    assert f == ["env", "A=1", "firefox", "--profile", f"{tmp_path}/firefox"]
    assert (tmp_path / "firefox").is_dir()  # Firefox refuses a profile folder that does not exist


def test_sandboxed_browsers_get_a_folder_they_can_write(tmp_path):
    s = B.isolate(["/snap/bin/firefox"], tmp_path / "p", tmp_path)
    assert s[-1] == f"{tmp_path}/snap/firefox/common/desktop-control"
    f = B.isolate(["flatpak", "run", "org.mozilla.firefox"], tmp_path / "p", tmp_path)
    assert f[-1] == f"{tmp_path}/.var/app/org.mozilla.firefox/data/desktop-control"
    c = B.isolate(["flatpak", "run", "com.google.Chrome"], tmp_path / "p", tmp_path)
    assert f"--user-data-dir={tmp_path}/.var/app/com.google.Chrome/data/desktop-control" in c


def test_other_programs_are_left_alone(tmp_path):
    assert B.isolate(["gedit", "a.txt"], tmp_path, tmp_path) is None
    assert B.isolate(["sh", "-c", "a | b"], tmp_path, tmp_path) is None


def test_flags_stand_before_a_double_dash(tmp_path):
    a = B.isolate(["/usr/bin/discord", "--url", "--"], tmp_path, tmp_path, accessibility=True)
    assert a[0] == "/usr/bin/discord" and a[-2:] == ["--url", "--"]
    assert a[1].startswith("--user-data-dir=") and "--force-renderer-accessibility" in a[1:-2]


def test_wrappers(tmp_path):
    p = ["--profile", f"{tmp_path}/firefox"]
    assert B.isolate(["bash", "-c", "exec firefox -new-window"], tmp_path, tmp_path) == ["firefox", *p, "-new-window"]
    assert B.isolate(["sh", "-c", "A=1 firefox"], tmp_path, tmp_path) == ["env", "A=1", "firefox", *p]
    with pytest.raises(BackendError, match="profile of its own"):
        B.isolate(["sh", "-c", "firefox; true"], tmp_path, tmp_path, "firefox")
    s = B.isolate(["snap", "run", "chromium"], tmp_path, tmp_path)
    assert s[:3] == ["snap", "run", "chromium"] and s[3] == f"--user-data-dir={tmp_path}/snap/chromium/common/desktop-control"


@pytest.mark.parametrize("argv,did", [(["/opt/Cursor-1.2-x86_64.AppImage"], ""), (["/opt/x/start"], "cursor"),
                                      (["/opt/zen-x86_64.AppImage"], ""), (["thunderbird"], ""), (["floorp"], "")])
def test_more_names_are_recognized(tmp_path, argv, did):
    assert len(B.isolate(argv, tmp_path, tmp_path, did)) > 1


def test_two_servers_never_share_a_profile(tmp_path):
    first = B.isolate(["firefox"], tmp_path, tmp_path)[-1]
    assert B.isolate(["firefox"], tmp_path, tmp_path)[-1] == first
    code = ("import sys; from pathlib import Path; from desktop_control import bg_screen as B; p = Path(sys.argv[1]);"
            "print(B.isolate(['firefox'], p, p)[-1])")
    other = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True, check=True).stdout.strip()
    assert other == first + "-2"


def test_leftovers_of_killed_servers_are_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(B.tempfile, "gettempdir", lambda: str(tmp_path))
    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait()
    old, live, other = (tmp_path / f"{B.DIR_PREFIX}{n}" for n in (f"{dead.pid}-a", f"{os.getpid()}-b", "abc"))
    for d in (old, live, other):
        d.mkdir()
    B._sweep()
    assert not old.exists() and live.exists() and other.exists()


@pytest.fixture
def own(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(x11, "spawn", lambda *c: ran.append(c) or subprocess.Popen(["true"]))
    monkeypatch.setattr(B, "profiles_dir", lambda: tmp_path)
    monkeypatch.setattr(x11, "_procs", lambda: [("chrome", "/opt/google/chrome/chrome")])
    be = x11.X11Backend.__new__(x11.X11Backend)
    be.own_screen = True
    return be, ran


def test_launch_uses_the_own_profile_and_does_not_ask_to_restart_the_humans_chrome(own, monkeypatch):
    be, ran = own
    monkeypatch.setattr(x11.desktop_entry, "find_ids", lambda q: ["google-chrome"])
    monkeypatch.setattr(x11.desktop_entry, "exec_for", lambda i: ["/usr/bin/google-chrome-stable"])
    msg = be.launch("google-chrome")
    assert any(a.startswith("--user-data-dir=") for a in ran[0]) and "--force-renderer-accessibility" in ran[0]
    assert "already running" not in msg and "profile of its own" in msg
    be.launch("google-chrome", accessibility=False)
    assert any(a.startswith("--user-data-dir=") for a in ran[1]) and "--force-renderer-accessibility" not in ran[1]


def test_a_link_opens_in_the_own_browser_or_not_at_all(own, monkeypatch, tmp_path):
    be, ran = own
    monkeypatch.setattr(x11.desktop_entry, "exec_for", lambda i: ["firefox"] if i == "firefox" else ["odd-browser"])
    monkeypatch.setattr(B, "default_app", lambda t: "firefox")
    be.launch("https://example.org")
    assert ran[-1][0] == "firefox" and ran[-1][-1] == "https://example.org" and "--profile" in ran[-1]
    n = len(ran)
    (tmp_path / "a b.html").write_text("x")
    be.launch(f"file://{tmp_path}/a%20b.html")
    with pytest.raises(BackendError, match="no such file"):
        be.launch("/no/such.txt")
    assert ran[-1][-1] == f"{tmp_path}/a b.html" and "--profile" in ran[-1]
    n = len(ran)
    for handler in ("odd", None):
        monkeypatch.setattr(B, "default_app", lambda t, h=handler: h)
        with pytest.raises(BackendError, match="your own screen"):
            be.launch("https://example.org")
    assert len(ran) == n


def test_launch_of_other_apps_warns_about_single_instance(own, monkeypatch):
    be, ran = own
    monkeypatch.setattr(x11.desktop_entry, "find_ids", lambda q: ["telegram"])
    monkeypatch.setattr(x11.desktop_entry, "exec_for", lambda i: ["Telegram"])
    assert "human's screen" in be.launch("telegram")
    assert ran == [("gtk-launch", "telegram")]


# ---- the server ----

class FakeScreen:
    def __init__(self):
        self.log, self.on, self.lost = [], True, ""

    def start(self):
        self.log.append("start")

    def check(self):
        if self.lost:
            raise BackendError(self.lost)

    def close(self):
        self.log.append("close")


def test_server_starts_the_screen_before_the_backend_and_only_when_needed(monkeypatch):
    s = FakeScreen()
    made = type("Be", (x11.X11Backend,), {"__init__": lambda self: s.log.append("backend")})
    monkeypatch.setattr(SRV, "SCREEN", s)
    monkeypatch.setattr(SRV, "_backend", None)
    monkeypatch.setattr(SRV, "detect", made)
    monkeypatch.setattr(SRV.CURSOR, "attach", lambda b: None)
    assert s.log == []
    assert SRV.backend().own_screen is True
    SRV.backend()
    assert s.log == ["start", "backend"]
    s.lost = "the agent's own screen was closed"
    with pytest.raises(BackendError, match="was closed"):  # never fall back to the human's screen
        SRV.backend()


# ---- containers and servers ----

def test_all_that_is_missing_is_named_at_once(monkeypatch):
    monkeypatch.setattr(B.shutil, "which", lambda p: None)
    with pytest.raises(BackendError) as e:
        B.Screen({"DESKTOP_SCREEN": "hidden"}).start()
    line = B.deps.command(B.deps.missing("hidden"))
    assert "metacity" in line and line in str(e.value) and str(e.value).count(" install ") == 1


def test_chrome_as_root_is_refused_and_its_sandbox_is_never_dropped_silently(tmp_path, monkeypatch):
    monkeypatch.delenv("DESKTOP_BROWSER_SANDBOX", raising=False)
    monkeypatch.setattr(B.os, "geteuid", lambda: 0)
    with pytest.raises(BackendError, match="root.*DESKTOP_BROWSER_SANDBOX=off"):
        B.isolate(["google-chrome"], tmp_path, tmp_path)
    assert "--no-sandbox" not in B.isolate(["firefox"], tmp_path, tmp_path)
    monkeypatch.setenv("DESKTOP_BROWSER_SANDBOX", "off")
    assert "--no-sandbox" in B.isolate(["google-chrome"], tmp_path, tmp_path)
    monkeypatch.setattr(B.os, "geteuid", lambda: 1000)
    monkeypatch.setenv("DESKTOP_BROWSER_SANDBOX", "maybe")  # not understood: the sandbox stays
    assert "--no-sandbox" not in B.isolate(["google-chrome"], tmp_path, tmp_path)


@pytest.mark.parametrize("megabytes,flag", [(64, True), (8000, False)])
def test_a_small_dev_shm_does_not_crash_chrome(tmp_path, monkeypatch, megabytes, flag):
    monkeypatch.setattr(B, "_shm_size", lambda: megabytes << 20)
    assert ("--disable-dev-shm-usage" in B.isolate(["chromium"], tmp_path, tmp_path)) is flag


def test_a_browser_that_ends_at_once_was_not_launched(own, monkeypatch):
    be, _ = own
    monkeypatch.setattr(x11.desktop_entry, "find_ids", lambda q: [])
    monkeypatch.setattr(x11.shutil, "which", lambda p: "/usr/bin/" + p)
    monkeypatch.setattr(x11, "spawn", lambda *c: subprocess.Popen(["sh", "-c", "exit 133"]))
    with pytest.raises(BackendError, match="ended at once.*133.*sandbox"):
        be.launch("chromium")
    with pytest.raises(BackendError, match="ended at once.*133") as e:
        be.launch("firefox")
    assert "sandbox" not in str(e.value)
    monkeypatch.setattr(x11, "spawn", lambda *c: subprocess.Popen(["true"]))  # a launcher that hands over and leaves
    assert "launched" in be.launch("chromium")
