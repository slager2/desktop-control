"""DESKTOP_VIEW with a real x11vnc and a real VNC viewer: who gets in, what the agent makes of it, and nothing left behind."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time

import pytest
from rfb_client import Refused, Viewer

pytestmark = [pytest.mark.live, pytest.mark.skipif(not all(map(shutil.which, ("Xvfb", "x11vnc"))), reason="needs Xvfb and x11vnc")]

SERVER = textwrap.dedent("""
    import json, os, sys, threading
    from desktop_control import server as s
    s.install_shutdown_handlers()
    def run():  # tools run on a thread of their own, as under MCP
        for line in sys.stdin:
            try:
                out = str(eval(line))
            except BaseException as e:
                out = "error: " + str(e)
            print(json.dumps(out), flush=True)
        os._exit(0)
    t = threading.Thread(target=run)
    t.start()
    while t.is_alive():
        t.join(0.2)
""")


class Agent:
    """The server in a process of its own, on a hidden screen; call("click(1, 2)") runs a tool there."""

    def __init__(self, env: dict) -> None:
        self.env = env
        self.p = subprocess.Popen([sys.executable, "-c", SERVER], env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE)
        self.said = ""

    def eval(self, code: str) -> str:
        self.p.stdin.write(code + "\n")
        self.p.stdin.flush()
        line = self.p.stdout.readline()
        assert line, self.p.stderr.read()
        out = json.loads(line)
        self.said += out
        return out

    def call(self, tool: str) -> str:
        return self.eval("s." + tool)

    def begin(self) -> Agent:
        doctor = self.call("doctor()")
        found = re.search(r"✓ view: VNC on ([\d.]+):(\d+), ", doctor)
        assert found, doctor
        self.listen, self.port = found[1], int(found[2])
        self.dir = self.eval("s.SCREEN.dir")
        self.pids = json.loads(self.eval("[p.pid for p in s.SCREEN.procs]"))
        with open(self.dir + "/vnc-password") as f:
            self.password = f.read().strip()
        return self

    def watch(self) -> Viewer:
        v = Viewer(self.port, self.password)
        v.picture()
        return v


@pytest.fixture
def start(tmp_path):
    started, short = [], tempfile.mkdtemp(prefix="dcv", dir="/tmp")  # the path of a D-Bus socket has a limit
    base = {k: v for k, v in os.environ.items() if not k.startswith("DESKTOP_")}
    base |= {"DESKTOP_SCREEN": "hidden", "DESKTOP_SCREEN_SIZE": "800x600", "DESKTOP_VIEW": "control",
             "XDG_STATE_HOME": str(tmp_path / "state"), "XDG_RUNTIME_DIR": str(tmp_path), "TMPDIR": short}

    def run(begin=True, **kw):
        a = Agent({**base, **kw})
        started.append(a)
        return a.begin() if begin else a
    yield run
    for a in started:
        a.p.stdin.close()
        try:
            a.p.wait(10)
        except subprocess.TimeoutExpired:
            a.p.kill()
            a.p.wait()
    shutil.rmtree(short, ignore_errors=True)


def until(what, timeout=10.0):
    end = time.monotonic() + timeout
    while not (got := what()) and time.monotonic() < end:
        time.sleep(0.05)
    return got


def ended(pid) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] == "Z"
    except FileNotFoundError:
        return True


def closed(port) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), 1).close()
        return False
    except OSError:
        return True


def entry(agent, tmp_path):
    """A text field with the keyboard focus; what is typed there goes to the returned file."""
    typed = tmp_path / "typed"
    agent.eval(f"__import__('subprocess').Popen('zenity --entry --title=Field --text=Name > {typed}', shell=True) and 1")
    assert until(lambda: "Field" in agent.call("list_windows()"), 15)
    time.sleep(0.5)  # the focus
    return typed


# ---------------- who gets in ----------------

def test_listens_here_only_with_a_password_nobody_is_told(start, tmp_path):
    log = tmp_path / "journal"
    a = start(DESKTOP_AUDIT_LOG=str(log))
    a.call("screenshot()")
    a.call("launch('xclock')")
    assert a.listen == "127.0.0.1" and re.fullmatch(r"\w{8}", a.password)
    vnc = a.pids[-1]
    out = subprocess.run(["ss", "-ltnpH"], capture_output=True, text=True).stdout
    assert [row.split()[3] for row in out.splitlines() if f"pid={vnc}," in row] == [f"127.0.0.1:{a.port}"]
    assert stat.S_IMODE(os.stat(a.dir + "/vnc-password").st_mode) == 0o600 and stat.S_IMODE(os.stat(a.dir).st_mode) == 0o700
    for pid in (*a.pids, a.p.pid):
        for part in ("cmdline", "environ"):
            with open(f"/proc/{pid}/{part}", "rb") as f:
                assert a.password.encode() not in f.read()
    assert a.password not in a.eval("dict(os.environ)") and a.password not in a.said
    assert log.exists() and a.password not in log.read_text()


def test_only_the_password_opens(start):
    a = start()
    for wrong in ("", "00000000", a.password[:7], a.password.swapcase()):
        with pytest.raises(Refused, match="password"):
            Viewer(a.port, wrong)
    assert Viewer(a.port, a.password).offered == [2]


def test_a_password_file_and_a_taken_port(start, tmp_path):
    secret = tmp_path / "mine"
    secret.write_text("correct-horse\nother-password\n")
    secret.chmod(0o600)
    a, b = start(DESKTOP_VIEW_PASSWORD_FILE=str(secret)), start()
    assert a.port != b.port
    a.watch().close()
    Viewer(a.port, "correct-horse").close()
    for other in ("other-password", b.password):
        with pytest.raises(Refused):
            Viewer(a.port, other)


def test_hostile_settings_of_x11vnc_change_nothing(start, tmp_path):
    (tmp_path / ".x11vncrc").write_text("nopw\nviewonly\n")
    a = start(HOME=str(tmp_path), X11VNC_REVERSE_CONNECTION_NO_AUTH="1", X11VNC_FINDDISPLAY_ALWAYS_FAILS="1")
    subprocess.run(["xprop", "-root", "-f", "X11VNC_REMOTE", "8s", "-set", "X11VNC_REMOTE", "cmd=passwd:hacked12"],
                   env={**os.environ, "DISPLAY": a.eval("os.environ['DISPLAY']"), "XAUTHORITY": a.dir + "/auth"}, check=True)
    time.sleep(1)
    with pytest.raises(Refused):
        Viewer(a.port, "hacked12")
    a.watch().close()


# ---------------- what the human sees and does ----------------

def test_the_viewer_sees_the_screen_and_takes_over(start, tmp_path):
    a = start()
    v = a.watch()
    typed = entry(a, tmp_path)
    seen = until(lambda: len(set(v.picture().values())) > 3)
    assert seen, "the window is not in the picture"
    assert "error" not in a.call("click(5, 5)")
    time.sleep(1)
    v.mouse(400, 300)
    assert until(lambda: "400" in a.call("cursor_position()"))
    assert "human touched" in a.call("click(5, 5)")
    v.type("hi я ")
    time.sleep(0.5)
    assert "still active" in a.call("resume()")
    time.sleep(3.2)  # the server wants three quiet seconds
    assert a.call("resume()") == "resumed"
    a.call("focus_window('Field')")
    assert "error" not in a.call("type_text('агент ok')")  # x11vnc has put keys of its own on the keyboard by now
    assert "error" not in a.call("key('Return')")
    assert until(lambda: typed.exists() and typed.read_text()) == "hi я агент ok\n"
    v.close()


@pytest.mark.parametrize("event, screen", [("mouse", "hidden"), ("key", "hidden"), ("mouse", "window")])
def test_each_kind_of_input_pauses(start, event, screen):
    if screen == "window" and not (os.environ.get("DISPLAY") and shutil.which("Xephyr")):
        pytest.skip("needs Xephyr and a screen for its window")
    a = start(DESKTOP_SCREEN=screen)
    v = a.watch()
    a.call("click(5, 5)")
    time.sleep(1.5)
    v.mouse(300, 300) if event == "mouse" else v.key(0xFFE1, True) or v.key(0xFFE1, False)
    time.sleep(0.5)
    assert "human touched" in a.call("click(5, 5)")


def test_a_viewer_that_only_looks_never_pauses_the_agent(start, tmp_path):
    a = start()
    entry(a, tmp_path)
    idle = a.watch()  # and another that stays
    looking, wrong, pictures = True, [], []

    def look():
        v = None
        try:
            while looking:  # comes, looks at ten pictures, goes, and comes again
                v = Viewer(a.port, a.password)
                for _ in range(10):
                    v.picture()
                    pictures.append(1)
                    time.sleep(0.05)
                v.close()
        except Exception as e:
            wrong.append(e)
    t = threading.Thread(target=look)
    t.start()
    try:
        steps = ("click(400, 5)", "type_text('ab я')", "scroll(300, 300, 'down', 2)", "move_mouse(200, 200)", "key('shift+Left')", "wait(1.5)",
                 "drag(100, 500, 200, 550)", "doctor()", "wait(2)", "launch('xclock')")
        for step in steps * 2:
            out = a.call(step)
            assert "Paused" not in out and "human touched" not in out, (step, out)
    finally:
        looking = False
        t.join()
    assert not wrong and len(pictures) > 20
    idle.close()


def test_watch_only_takes_no_input(start):
    a = start(DESKTOP_VIEW="watch")
    v = a.watch()
    a.call("move_mouse(50, 50)")
    before = a.call("cursor_position()")
    time.sleep(1)
    v.mouse(400, 300, 1)
    v.type("x")
    v.picture()
    time.sleep(1)
    assert a.call("cursor_position()") == before
    assert "error" not in a.call("move_mouse(60, 60)")


def test_the_clipboards_stay_apart(start):
    a = start(DESKTOP_ALLOW_CLIPBOARD_READ="1")
    v = a.watch()
    assert "error" not in a.call("clipboard('write', 'of the agent')")
    v.cut_text("of the human")
    v.picture()
    time.sleep(0.5)
    assert "of the agent" in a.call("clipboard('read')")


def test_a_viewer_lost_in_mid_press_does_not_block_the_agent(start):
    a = start()
    v = a.watch()
    a.call("move_mouse(50, 50)")
    time.sleep(0.6)
    v.mouse(300, 300, 1)
    v.key(ord("a"), True)
    v.key(0xFFE1, True)
    time.sleep(0.5)
    v.close()
    assert "human touched" in a.call("move_mouse(60, 60)")
    a.call("resume()")
    down = "[(x.pressed_keycodes(), x.pressed_buttons()) for x in [__import__('desktop_control.backends.xlib', fromlist=['x']).open_display()]]"
    assert a.eval(down) == "[(set(), [])]"
    time.sleep(3.2)
    assert a.call("resume()") == "resumed"


# ---------------- the end ----------------

@pytest.mark.parametrize("sig", ["SIGTERM", "SIGKILL"])
def test_the_view_dies_with_the_server(start, sig):
    a = start()
    v = a.watch()
    a.p.send_signal(getattr(signal, sig))
    a.p.wait(10)
    assert until(lambda: all(map(ended, a.pids))) and closed(a.port)
    v.close()


def test_the_view_dies_with_the_screen(start):
    a = start()
    os.kill(a.pids[0], signal.SIGKILL)
    assert until(lambda: ended(a.pids[-1])) and closed(a.port)
    assert "was closed" in a.call("doctor()")


def test_a_dead_view_is_told_and_the_agent_goes_on(start):
    a = start()
    os.kill(a.pids[-1], signal.SIGKILL)
    assert until(lambda: ended(a.pids[-1]))
    assert "✗ view" in a.call("doctor()") and "error" not in a.call("click(5, 5)")


REAL = shutil.which("x11vnc")


@pytest.mark.parametrize("script, why", [
    ("exit 3", "did not start"),
    (f'for a; do case "$a" in -passwdfile|*/vnc-password) ;; *) set -- "$@" "$a";; esac; shift; done; exec {REAL} "$@"', "password"),
    (f'for a; do case "$a" in -no6) ;; *) set -- "$@" "$a";; esac; shift; done; exec {REAL} "$@"', "listens on")])
def test_a_view_that_is_not_as_it_should_be_is_no_view(start, tmp_path, script, why):
    d = tmp_path / "bin"
    d.mkdir()
    (d / "x11vnc").write_text(f"#!/bin/bash\n{script}\n")
    (d / "x11vnc").chmod(0o755)
    a = start(begin=False, PATH=f"{d}:{os.environ['PATH']}")
    assert why in a.call("screenshot()")
    assert a.eval("(s.SCREEN.procs, s.SCREEN.dir)") == "([], None)"
    left = subprocess.run(["pgrep", "-P", str(a.p.pid)], capture_output=True, text=True).stdout.split()
    assert left == [] and os.listdir(a.env["TMPDIR"]) == []


# ---------------- the commands, as over SSH: another environment ----------------

def test_commands_from_an_ssh_session(start, tmp_path):
    a = start(TMPDIR="/tmp")

    def ssh(*args):
        env = {k: a.env[k] for k in ("HOME", "XDG_STATE_HOME") if k in a.env} | {"PATH": "/usr/bin:/bin"}
        return subprocess.run([sys.executable, "-m", "desktop_control.cli", *args], env=env, capture_output=True, text=True)
    out = ssh("view").stdout
    assert f"-L 5999:127.0.0.1:{a.port} " in out and a.password not in out
    assert a.password in ssh("view", "--password", str(a.p.pid)).stdout.split()
    assert ssh("stop").returncode == 0
    assert "Stopped by the human" in a.call("click(5, 5)")
    v = a.watch()  # the human can still look and work
    v.mouse(200, 200)
    assert ssh("unlock").returncode == 0
    time.sleep(3.5)
    assert "error" not in a.call("click(5, 5)")
