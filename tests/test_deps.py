"""deps.py: the one list of system packages, and the one command made from it. Nothing is installed or run here."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from desktop_control import bg_screen, deps

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="system packages: Linux only")
UBUNTU, FEDORA, ARCH = 'ID=ubuntu\nID_LIKE=debian\n', 'ID=fedora\n', 'ID="cachyos"\nID_LIKE="arch"\n'


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """A machine with these programs only: machine(["Xvfb"], release=UBUNTU, uid=0)."""
    def make(have=(), release=UBUNTU, uid=1000, lists=True, parts=False):
        f = tmp_path / "os-release"
        f.write_text(release)
        monkeypatch.setattr(deps, "OS_RELEASE", str(f))
        index = tmp_path / "lists"
        index.mkdir(exist_ok=True)
        if lists:
            (index / "x_InRelease").touch()
        monkeypatch.setattr(deps, "INDEXES", {k: str(index) for k in deps.INDEXES})
        monkeypatch.setattr(deps.shutil, "which", lambda p: f"/usr/bin/{p}" if p in have else None)
        monkeypatch.setattr(deps.os, "geteuid", lambda: uid)
        for name in ("_font", "_library", "_a11y_launcher", "_pyatspi"):
            monkeypatch.setattr(deps, name, lambda *a: parts)
    return make


def test_a_bare_server_gets_everything_in_one_command(machine):
    machine(["sudo"])
    line = deps.command(deps.missing("hidden"))
    assert line.startswith("sudo apt install ") and "\n" not in line and ";" not in line
    for p in ("xvfb", "metacity", "dbus", "at-spi2-core", "python3-pyatspi", "fonts-dejavu-core", "xdotool", "xclip",
              "wmctrl", "x11-utils", "xdg-utils", "libgtk-3-bin", "libxss1", "libglib2.0-bin", "libgl1"):
        assert p in line.split()
    assert not {"xserver-xephyr", "ydotool", "wtype", "grim", "x11vnc"} & set(line.split())
    words = line.split()
    assert len(words) == len(set(words))


@pytest.mark.parametrize("release,manager,xvfb", [(FEDORA, "dnf install", "xorg-x11-server-Xvfb"),
                                                 (ARCH, "pacman -S --needed", "xorg-server-xvfb")])
def test_other_distros(machine, release, manager, xvfb):
    machine(["sudo"], release)
    line = deps.command(deps.missing("hidden"))
    assert line.startswith(f"sudo {manager} ") and xvfb in line.split() and "xvfb" not in line.split()


def test_an_unknown_distro_gets_names_and_no_invented_command(machine):
    machine(["sudo"], "ID=nixos\n")
    assert deps.command(["Xvfb"]) == ""
    assert "xvfb" in deps.advice(["Xvfb"]) and "nixos" in deps.advice(["Xvfb"])
    assert "install " not in deps.advice(["Xvfb"])


def test_root_needs_no_sudo_and_a_fresh_container_needs_the_package_lists(machine):
    machine(uid=0, lists=False)
    assert deps.command(["Xvfb"]).startswith("apt update && apt install xvfb")
    machine(["sudo"], lists=False)
    assert deps.command(["Xvfb"]).startswith("sudo apt update && sudo apt install xvfb")


def test_a_user_without_sudo_goes_through_su(machine):
    machine()
    assert re.fullmatch(r"su -c '(apt update && )?apt install xvfb[^']*'", deps.command(["Xvfb"]))


def test_any_installed_window_manager_will_do(machine):
    assert deps.MANAGERS == tuple(m[0] for m in bg_screen.MANAGERS)
    machine(["Xvfb", "openbox"])
    assert "window manager" not in " ".join(deps.missing("hidden"))


def test_window_and_view(machine):
    machine(["sudo"])
    assert "xserver-xephyr" in deps.command(deps.missing("window")) and "xvfb" not in deps.command(deps.missing("window"))
    assert "x11vnc" in deps.command(deps.missing("hidden", {"DESKTOP_VIEW": "watch"}))


def test_the_users_own_screen(machine):
    machine(["sudo"])
    x11 = deps.command(deps.missing("x11"))
    assert "xdotool" in x11 and "xvfb" not in x11 and "metacity" not in x11
    sway = deps.command(deps.missing("wayland", {"XDG_CURRENT_DESKTOP": "sway"}))
    assert "ydotool" in sway and "xdotool" not in sway
    machine(["sudo", "wtype"])
    assert "ydotool" not in deps.missing("wayland", {})  # one of the two is enough
    machine(["sudo"])
    assert "ydotool" not in deps.missing("wayland", {"XDG_CURRENT_DESKTOP": "pop:COSMIC"})


@pytest.mark.parametrize("env,sockets,want", [
    ({"DESKTOP_SCREEN": "Hidden"}, False, "hidden"), ({"DESKTOP_SCREEN": "off", "DISPLAY": ":0"}, False, "x11"),
    ({"XDG_SESSION_TYPE": "wayland"}, True, "wayland"), ({"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}, False, "wayland"),
    ({"XDG_SESSION_TYPE": "x11", "WAYLAND_DISPLAY": "w", "DISPLAY": ":0"}, False, "x11"),
    ({}, True, "x11"), ({"XDG_SESSION_TYPE": "tty"}, False, ""), ({}, False, "")])
def test_which_screen(monkeypatch, tmp_path, env, sockets, want):
    d = tmp_path / "x"
    d.mkdir()
    if sockets:
        (d / "X0").touch()
    monkeypatch.setattr(deps, "X_SOCKETS", str(d))
    assert deps.screen(env) == want


def test_runs_before_anything_is_installed_and_from_any_folder(tmp_path):
    (tmp_path / "shutil.py").write_text("raise SystemExit('a module of the current folder was loaded')")
    p = subprocess.run([sys.executable, "-I", "-S", deps.__file__, "hidden"], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert p.returncode in (0, 3), p.stderr
    assert bool(p.stdout) == (p.returncode == 3)


def test_doctor_row(machine):
    machine(["sudo"])
    (name, ok, text), = deps.doctor({"DESKTOP_SCREEN": "hidden"})
    assert ok is False and deps.command(deps.missing("hidden")) in text
    machine(["icewm", *deps.PACKAGES], parts=True)
    (_, ok, text), = deps.doctor({"DESKTOP_SCREEN": "hidden"})
    assert ok is True


def test_readme_shows_the_very_command(machine):
    machine(["sudo"], lists=False)
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    assert deps.command(["python", "venv", *deps.missing("hidden")], fresh=True) in readme


def test_gnome_needs_gstreamer_and_none_of_the_wlroots_tools(machine, monkeypatch):
    machine(["sudo"])
    monkeypatch.setattr(deps, "_system_python", lambda code: False)
    gnome = {"XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}
    words = deps.command(deps.missing("wayland", gnome)).split()
    assert {"python3-gi", "gir1.2-gstreamer-1.0", "gstreamer1.0-pipewire", "gstreamer1.0-plugins-base", "python3-pyatspi"} <= set(words)
    assert not {"ydotool", "wl-clipboard", "grim", "wtype"} & set(words)
    assert "gstreamer1.0-pipewire" not in deps.command(deps.missing("wayland", {**gnome, "XDG_CURRENT_DESKTOP": "sway"}))
