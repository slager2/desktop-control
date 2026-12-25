"""Launch with AT-SPI enabled through the environment (Firefox/Zen, Chromium, GTK). All mocked."""
from __future__ import annotations

import subprocess

import pytest
from test_wayland import make, no_real_processes  # noqa: F401  (autouse fixture)

from desktop_control import desktop_entry
from desktop_control.backends import wayland as wl

A11Y = {"ACCESSIBILITY_ENABLED": "1", "GNOME_ACCESSIBILITY": "1"}


def capture(monkeypatch, b):
    spawned = []
    monkeypatch.setattr(b, "_spawn", lambda *cmd, env=None: spawned.append((cmd, env)))
    return spawned


@pytest.mark.parametrize("has_gtk_launch,expected", [(True, ("gtk-launch", "zen")), (False, ("/opt/zen/zen",))])
def test_desktop_entry_spawns_get_a11y_env(monkeypatch, tmp_path, has_gtk_launch, expected):
    (tmp_path / "zen.desktop").write_text("[Desktop Entry]\nExec=/opt/zen/zen %u\n")
    monkeypatch.setattr(desktop_entry, "APP_DIRS", [str(tmp_path)])
    monkeypatch.setenv("KEEP_ME", "yes")
    b = make(monkeypatch, "kde")
    monkeypatch.setattr(b, "_has", lambda tool: has_gtk_launch and tool == "gtk-launch")
    spawned = capture(monkeypatch, b)
    note = b.launch("zen")
    (cmd, env), = spawned
    assert cmd == expected
    assert env is not None and {k: env[k] for k in A11Y} == A11Y and env["KEEP_ME"] == "yes"
    assert "перезапусти" in note  # an already-running browser ignores the new environment


def test_path_program_and_chromium_flag_get_a11y_env(monkeypatch):
    b = make(monkeypatch, "kde")
    monkeypatch.setattr(wl.shutil, "which", lambda tool: "/usr/bin/" + tool)
    spawned = capture(monkeypatch, b)
    b.launch("chromium")
    (cmd, env), = spawned
    assert cmd == ("chromium", "--force-renderer-accessibility") and env["ACCESSIBILITY_ENABLED"] == "1"


def test_accessibility_false_leaves_env_alone(monkeypatch):
    b = make(monkeypatch, "kde")
    monkeypatch.setattr(wl.shutil, "which", lambda tool: "/usr/bin/" + tool)
    spawned = capture(monkeypatch, b)
    b.launch("gedit", accessibility=False)
    assert spawned == [(("gedit",), None)]


def test_spawn_passes_env_to_popen(monkeypatch):
    seen = {}

    def popen(cmd, **k):
        seen.update(k, cmd=cmd)
    monkeypatch.setattr(subprocess, "Popen", popen)
    wl.WaylandBackend._spawn("gedit", env={"A": "1"})
    assert seen["cmd"] == ("gedit",) and seen["env"] == {"A": "1"} and seen["start_new_session"] is True
