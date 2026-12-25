"""spawn() starts apps with accessibility switched on in the environment; launching a Chromium
browser that already runs says plainly that the flag needs a full browser restart."""
import types

from desktop_control import desktop_entry
from desktop_control.backends import x11
from desktop_control.backends.x11 import X11Backend, chromium_running


def test_spawn_sets_accessibility_env(monkeypatch):
    seen = []
    monkeypatch.setattr(x11.subprocess, "Popen", lambda cmd, **kw: seen.append((cmd, kw)) or types.SimpleNamespace())
    monkeypatch.setenv("KEEP_ME", "1")
    x11.spawn("gtk-launch", "firefox")
    cmd, kw = seen[0]
    assert cmd == ("gtk-launch", "firefox") and "shell" not in kw
    assert kw["env"]["ACCESSIBILITY_ENABLED"] == "1" and kw["env"]["GNOME_ACCESSIBILITY"] == "1"
    assert kw["env"]["KEEP_ME"] == "1" and kw["start_new_session"] is True


def test_chromium_running_matches_wrapper_and_real_binary():
    procs = [("chrome", "/opt/google/chrome/chrome"), ("bash", "/usr/bin/bash")]
    assert chromium_running("/usr/bin/google-chrome-stable", procs)
    assert not chromium_running("/usr/bin/chromium", procs)
    assert chromium_running("chromium", [("chromium", "/usr/lib/chromium/chromium")])
    assert chromium_running("/usr/bin/brave-browser", [("brave", "/opt/brave.com/brave/brave")])
    assert not chromium_running("/usr/bin/google-chrome-stable", [])


def fake_apps(monkeypatch, tmp_path, entries):
    d = tmp_path / "apps"
    d.mkdir()
    for name, body in entries.items():
        (d / f"{name}.desktop").write_text("[Desktop Entry]\n" + body)
    monkeypatch.setattr(desktop_entry, "APP_DIRS", [str(d)])
    spawned = []
    monkeypatch.setattr(x11, "spawn", lambda *a: spawned.append(a))
    return spawned


def test_launch_running_browser_says_restart(monkeypatch, tmp_path):
    fake_apps(monkeypatch, tmp_path, {"google-chrome": "Exec=/usr/bin/google-chrome-stable %U\n"})
    monkeypatch.setattr(x11, "_procs", lambda: [("chrome", "/opt/google/chrome/chrome")])
    note = X11Backend.__new__(X11Backend).launch("google-chrome")
    assert "перезапус" in note


def test_launch_fresh_browser_no_restart_note(monkeypatch, tmp_path):
    fake_apps(monkeypatch, tmp_path, {"google-chrome": "Exec=/usr/bin/google-chrome-stable %U\n"})
    monkeypatch.setattr(x11, "_procs", lambda: [])
    note = X11Backend.__new__(X11Backend).launch("google-chrome")
    assert "перезапус" not in note and "доступност" in note
