"""What install.sh, README and doctor advise on COSMIC: a udev rule for /dev/uinput alone, hotkeys that are
free there, no apt ydotool. install.sh runs with stub commands only: nothing is installed."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_wayland import COMPOSITOR_ENV, _fail_run, _stub_doctor_env, make

from desktop_control.backends import wayland as wl

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
INSTALL_SH = (ROOT / "install.sh").read_text(encoding="utf-8")
RULE = 'KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput"'


def cosmic_rows(monkeypatch, tools, uinput):
    for k in COMPOSITOR_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(wl.shutil, "which", lambda *a, **k: None)
    b = make(monkeypatch, "cosmic")
    _stub_doctor_env(monkeypatch, b, set(tools), _fail_run)
    monkeypatch.setattr(wl.os, "access", lambda path, mode: uinput if path == "/dev/uinput" else True)
    for name, value in (("_probe_monitors", []), ("_doctor_shot", (True, "stub")), ("_has_data_control", False),
                        ("_has_cosmic_windows", False), ("_vptr", None), ("_ensure_idle", None),
                        ("_cosmic_xkb_ok", True)):
        monkeypatch.setattr(b, name, lambda *a, _v=value, **k: _v)
    monkeypatch.setattr(type(b), "cursor_is_real", False)
    return {name: (ok, note) for name, ok, note in b.doctor()}


# ---------------- access to /dev/uinput ----------------

def test_the_rule_is_for_uinput_only_and_early_enough_for_uaccess():
    assert wl.UINPUT_RULE == RULE
    number = re.search(r"/etc/udev/rules\.d/(\d+)-desktop-control-uinput\.rules", wl.UINPUT_ACCESS)
    assert number and int(number[1]) < 73  # 73-seat-late.rules acts on the uaccess tag
    for part in (RULE, "/etc/modules-load.d/desktop-control-uinput.conf", "modprobe uinput",
                 "udevadm control --reload", "udevadm trigger --name-match=uinput"):
        assert part in wl.UINPUT_ACCESS


def test_doctor_on_cosmic_advises_the_rule_and_not_the_input_group(monkeypatch):
    rows = cosmic_rows(monkeypatch, {"wtype", "ydotool"}, uinput=False)
    ok, note = rows["/dev/uinput"]
    assert ok is False and wl.UINPUT_ACCESS in note and "any program" in note
    text = "\n".join(n for _, n in rows.values())
    assert "usermod" not in text and "input group" not in text


def test_doctor_on_cosmic_does_not_send_to_apt_ydotool(monkeypatch):
    rows = cosmic_rows(monkeypatch, {"wtype"}, uinput=False)
    ok, note = rows["mouse"]
    assert ok is False and "/dev/uinput" in note
    assert "apt install ydotool" not in "\n".join(n for _, n in rows.values())


def test_readme_and_installer_print_the_same_commands():
    for text in (README, INSTALL_SH):
        assert RULE in text
        assert "any program" in text
        for part in ("/etc/udev/rules.d/60-desktop-control-uinput.rules", "/etc/modules-load.d/desktop-control-uinput.conf",
                     "sudo modprobe uinput", "sudo udevadm control --reload", "sudo udevadm trigger --name-match=uinput"):
            assert part in text and part in wl.UINPUT_ACCESS
    assert "usermod" not in INSTALL_SH


# ---------------- README ----------------

def test_every_readme_table_row_has_as_many_cells_as_its_header():
    header = None
    for n, line in enumerate(README.splitlines(), 1):
        if not line.startswith("|"):
            header = None
            continue
        cells = len(re.findall(r"(?<!\\)\|", line))  # GitHub splits at | inside `code` too
        header = header or cells
        assert cells == header, f"README line {n}: {cells - 1} cells, the header has {header - 1}"


def test_readme_settings_name_the_cosmic_variables():
    settings = README.split("### Settings")[1].split("### Stopping")[0]
    assert "| `DESKTOP_COSMIC_KEYS` |" in settings and "| `DESKTOP_UINPUT_DELAY` |" in settings


def test_hotkeys_do_not_take_a_default_of_cosmic():
    # cosmic-comp data/keybindings.ron: Super+Escape locks the screen, with Shift it logs out
    cosmic = README.split("**Hotkeys in Pop!_OS COSMIC:**")[1].split("\n### ")[0]
    assert "desktop-control stop` | `Super+Backspace`" in cosmic
    assert "desktop-control unlock` | `Super+Shift+U`" in cosmic
    assert "Super+Backspace" in INSTALL_SH and "Super+Escape" not in INSTALL_SH


# ---------------- install.sh with stub commands ----------------

def run_installer(tmp_path, tools=(), uinput=False, desktop="COSMIC"):
    """Run a copy of install.sh; PATH has only stubs and four harmless coreutils. No command can install anything."""
    repo, bin_, home = tmp_path / "repo", tmp_path / "bin", tmp_path / "home"
    for d in (repo / ".venv" / "bin", repo / "skill", repo / "scripts", repo / "desktop_control", bin_, home):
        d.mkdir(parents=True)
    shutil.copy(ROOT / "scripts/venv.sh", repo / "scripts")
    shutil.copy(ROOT / "desktop_control/deps.py", repo / "desktop_control")
    dev = tmp_path / "uinput"
    if uinput:
        dev.touch()
    (repo / "install.sh").write_text(INSTALL_SH.replace("-w /dev/uinput", f"-w {dev}"), encoding="utf-8")

    def stub(path, body="exit 0"):
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(0o755)
    for name in ("claude", *tools):
        stub(bin_ / name)
    stub(bin_ / "python3", f'case "$*" in *deps.py*) exec {sys.executable} "$@";; esac')
    release = tmp_path / "os-release"
    release.write_text("ID=ubuntu\n")
    deps_py = repo / "desktop_control/deps.py"
    deps = deps_py.read_text(encoding="utf-8").replace("/etc/os-release", str(release))
    assert "ctypes.CDLL(name)" in deps
    deps_py.write_text(deps.replace("ctypes.CDLL(name)", "pass"), encoding="utf-8")  # libGL: a Mac has none
    stub(bin_ / "uname", "echo Linux")
    stub(repo / ".venv" / "bin" / "python")
    for name in ("dirname", "mkdir", "ln", "cat"):
        os.symlink(shutil.which(name), bin_ / name)
    p = subprocess.run([shutil.which("bash"), str(repo / "install.sh")], capture_output=True, text=True, timeout=30,
                       env={"PATH": str(bin_), "HOME": str(home), "XDG_SESSION_TYPE": "wayland",
                            "DESKTOP_SYSTEM_PYTHON": str(bin_ / "python3"),
                            "XDG_CURRENT_DESKTOP": desktop})
    assert p.returncode == 0, p.stderr
    return p.stdout


BASE = ("wl-copy", "wl-paste", "gtk-launch", "xdg-open")
needs_bash = pytest.mark.skipif(sys.platform == "win32", reason="install.sh is for Linux and macOS")


@needs_bash
def test_installer_says_the_mouse_will_not_work_though_wtype_is_there(tmp_path):
    out = run_installer(tmp_path, (*BASE, "wtype"))
    assert "Missing:" not in out
    assert "/dev/uinput is not writable" in out and "mouse will not work" in out and RULE in out


@needs_bash
def test_installer_does_not_call_ydotool_missing_on_cosmic(tmp_path):
    out = run_installer(tmp_path, BASE)
    assert "Missing:" not in out and RULE in out
    assert "sudo apt install wtype" in out  # nothing can type yet


@needs_bash
def test_installer_lists_real_gaps_on_cosmic_without_ydotool(tmp_path):
    out = run_installer(tmp_path, ("gtk-launch", "xdg-open"))
    assert "Missing: wl-copy wl-paste\n" in out and out.count(RULE) == 1


@needs_bash
def test_installer_is_quiet_when_cosmic_has_everything(tmp_path):
    out = run_installer(tmp_path, (*BASE, "wtype"), uinput=True)
    assert "Missing:" not in out and "/dev/uinput" not in out


@needs_bash
def test_installer_still_asks_for_ydotool_elsewhere(tmp_path):
    out = run_installer(tmp_path, BASE, desktop="sway")
    assert "Missing: ydotool\n" in out and RULE not in out
