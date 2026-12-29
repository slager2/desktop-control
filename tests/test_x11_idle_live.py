"""Live: a program that puts off the screen saver (Chrome at its start, video players) is not the human."""
from __future__ import annotations

import os
import shutil
import subprocess
import time

import pytest

import desktop_control.server as server
from desktop_control.backends.base import BackendError

pytestmark = [pytest.mark.live, pytest.mark.skipif(not shutil.which("xdotool") or not shutil.which("xset"), reason="X11 only")]


@pytest.fixture
def be():
    server.set_backend(None)
    b = server.backend()
    if b.name != "x11" or b.idle_ms() is None:
        pytest.skip("X11 with an idle clock only")
    yield b
    server.set_backend(None)


def run(*cmd):
    subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)


def test_a_put_off_screen_saver_is_not_the_human(be):
    server.move_mouse(200, 200)
    for _ in range(3):
        time.sleep(0.7)
        run("xset", "s", "reset")
        time.sleep(0.05)
        server.guard()
    assert be.idle_ms() > 1500


@pytest.mark.parametrize("cmd", [("xdotool", "mousemove", "400", "400"), ("xdotool", "key", "Shift_L")])
def test_real_input_still_pauses(be, cmd):
    server.move_mouse(200, 200)
    time.sleep(0.7)
    run("xset", "s", "reset")
    time.sleep(0.2)
    run(*cmd)
    time.sleep(0.05)
    with pytest.raises(BackendError, match="human touched"):
        server.guard()


def test_input_before_the_put_off_is_seen_if_we_looked(be):
    server.move_mouse(200, 200)
    time.sleep(0.7)
    run("xdotool", "mousemove", "400", "400")
    be.idle_ms()
    time.sleep(0.1)
    run("xset", "s", "reset")
    time.sleep(0.1)
    with pytest.raises(BackendError, match="human touched"):
        server.guard()


def test_new_backends_open_no_more_connections(be):
    """An X server takes 256 clients in all."""
    from desktop_control.backends import x11

    def open_files():
        return len(os.listdir("/proc/self/fd"))
    x11._idle_reader()
    before = open_files()
    readers = [x11._idle_reader() for _ in range(10)]
    assert all(r() is not None for r in readers) and open_files() == before


def test_a_backend_that_is_let_go_closes_its_connections(be):
    def sockets():
        return sum(os.path.realpath(f"/proc/self/fd/{f}").rpartition("/")[2].startswith("socket:") for f in os.listdir("/proc/self/fd"))

    def once():
        server.set_backend(None)
        server.backend().windows()
        server.screenshot()
    once()
    before = sockets()
    for _ in range(5):
        once()
    assert sockets() == before
