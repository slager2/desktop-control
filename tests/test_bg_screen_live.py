"""DESKTOP_SCREEN with real servers: Xvfb and Xephyr, a GTK window, clicks, typing, and nothing left behind."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time

import pytest

pytestmark = [pytest.mark.live, pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")]

DRIVER = textwrap.dedent("""
    import json, os, sys, time
    from desktop_control import server as s
    out = {"outer": os.environ.get("DISPLAY")}
    print("ready", flush=True)
    s.install_shutdown_handlers()
    s.backend()
    out["display"], out["pids"], out["dir"] = os.environ["DISPLAY"], [p.pid for p in s.SCREEN.procs], s.SCREEN.dir
    out["empty"] = s.list_windows()
    import subprocess
    t = time.time()
    subprocess.run(["gdbus", "call", "--session", "--dest", "org.freedesktop.secrets", "--object-path", "/", "--method", "a.b"],
                   capture_output=True)
    out["keyring"] = time.time() - t
    if sys.argv[1] == "hold":
        print(json.dumps(out), flush=True)
        time.sleep(60)
    if sys.argv[1] == "takeover":
        s.click(100, 100)
        print(json.dumps(out), flush=True)
        for _ in range(2):  # the human moves the mouse beside the window, then over it
            sys.stdin.readline()
            try:
                s.click(200, 200); print("clicked", flush=True)
            except Exception as e:
                print(e, flush=True)
        sys.exit()
    if sys.argv[1] == "lost":
        s.backend().idle_ms()
        s.SCREEN.procs[0].kill(); s.SCREEN.procs[0].wait()
        for name, call in (("shot", s.screenshot), ("click", lambda: s.click(5, 5))):
            try:
                call(); out[name] = "no error"
            except Exception as e:
                out[name] = str(e)
        out["idle"] = s._backend.idle_ms()  # libX11 would end the process here
        print(json.dumps(out), flush=True)
        sys.exit()
    s.launch("zenity-entry")
    end = time.time() + 15
    while "Own screen" not in s.list_windows() and time.time() < end:
        time.sleep(0.2)
    out["windows"] = s.list_windows()
    out["field"] = s.ui_find(role="text", window="Own screen") or ""
    out["set"] = str(s.ui_set_text(query="", role="text", window="Own screen", text="привет 42"))
    out["ok"] = str(s.ui_click(query="OK", role="button", window="Own screen"))
    out["doctor"] = s.doctor()
    out["status"] = "alive"
    print(json.dumps(out), flush=True)
""")


def windows(display):
    """All windows with their titles. Not wmctrl: that crashes on GitHub's Ubuntu over the window of Xephyr."""
    return subprocess.run(["xwininfo", "-root", "-tree"], env={**os.environ, "DISPLAY": display}, capture_output=True, text=True,
                          check=True).stdout


@pytest.fixture
def drive(tmp_path):
    """Runs DRIVER on the given screen; a zenity entry is its test program and writes the typed text to a file."""
    d = tmp_path / "bin"
    d.mkdir()
    prog = d / "zenity-entry"
    prog.write_text(f'#!/bin/sh\nexport LC_ALL=C.UTF-8\nzenity --entry --title="Own screen" --text=Name > {tmp_path}/typed\n')
    prog.chmod(0o755)
    env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "XDG_STATE_HOME": str(tmp_path / "state"), "DESKTOP_CURSOR": "0"}
    env.pop("DESKTOP_READ_ONLY", None)
    started = []

    def run(kind, what):
        if not shutil.which({"window": "Xephyr", "hidden": "Xvfb"}[kind]):
            pytest.skip(f"no X server for {kind}")
        p = subprocess.Popen([sys.executable, "-c", DRIVER, what], env={**env, "DESKTOP_SCREEN": kind}, text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        started.append(p)
        assert p.stdout.readline() == "ready\n"
        line = p.stdout.readline()
        assert line, p.stderr.read()
        return p, json.loads(line)
    yield run
    for p in started:
        p.kill()
        p.wait()


def gone(pids, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        left = [p for p in pids if os.path.exists(f"/proc/{p}") and open(f"/proc/{p}/stat").read().rsplit(")")[-1].split()[0] != "Z"]
        if not left:
            return True
        time.sleep(0.1)
    return False


@pytest.mark.parametrize("kind", ["hidden", "window"])
def test_program_field_and_button_work_there_and_not_on_the_outer_screen(drive, kind, tmp_path):
    p, out = drive(kind, "work")
    assert out["display"] != out["outer"]
    assert "Own screen" in out["windows"], out
    assert "Own screen" not in out["empty"]
    assert out["keyring"] < 5  # an answer, if only "no": GTK programs wait for it before their first window
    assert "own screen" in out["doctor"] and "✓ own screen" in out["doctor"]
    p.wait(10)
    assert (tmp_path / "typed").read_text() == "привет 42\n"
    assert "Own screen" not in windows(out["outer"]).replace("Claude's screen", "")
    assert gone(out["pids"]) and not os.path.exists(out["dir"])


def test_the_window_mode_shows_a_window_on_the_outer_screen(drive):
    p, out = drive("window", "hold")
    end = time.time() + 10  # the outer window manager lists it in its own time
    while "Claude's screen" not in windows(out["outer"]) and time.time() < end:
        time.sleep(0.2)
    assert "Claude's screen" in windows(out["outer"])


def test_the_humans_mouse_pauses_the_agent_only_over_its_window(drive):
    p, out = drive("window", "takeover")

    def human(*cmd):
        time.sleep(1)  # not in the same moment as the agent's own input
        subprocess.run(["xdotool", *map(str, cmd)], check=True)
        time.sleep(0.3)
        p.stdin.write("\n")
        p.stdin.flush()
        return p.stdout.readline()
    wid = subprocess.run(["xdotool", "search", "--name", "Claude's screen"], capture_output=True, text=True).stdout.split()[-1]
    subprocess.run(["xdotool", "windowmove", "--sync", wid, "0", "60"], check=True)
    assert human("mousemove", 1800, 1000) == "clicked\n"
    assert "human" in human("mousemove", "--window", wid, 300, 300)


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGHUP", "SIGKILL"])
def test_nothing_is_left_when_the_server_is_killed(drive, sig):
    p, out = drive("hidden", "hold")
    p.send_signal(getattr(signal, sig))
    p.wait(10)
    assert gone(out["pids"])


def test_a_closed_screen_is_an_error_and_never_the_outer_screen(drive):
    p, out = drive("hidden", "lost")
    assert "was closed" in out["shot"] and "was closed" in out["click"], out
