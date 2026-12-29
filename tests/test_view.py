"""DESKTOP_VIEW: watching the agent's own screen over VNC. Pure parts and mocks; test_view_live.py runs a real x11vnc."""
from __future__ import annotations

import json
import os
import socket
import sys
import threading

import pytest
from rfb_client import des

from desktop_control import bg_screen as B
from desktop_control import cli
from desktop_control import view as V
from desktop_control.backends.base import BackendError

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="an X server of our own: Linux only")


@pytest.fixture(autouse=True)
def installed(monkeypatch):
    monkeypatch.setattr(V.shutil, "which", lambda p: "/usr/bin/" + p)


def env(**kw):
    return {"DESKTOP_VIEW": "control", **kw}


def secret_file(tmp_path, text, mode=0o600):
    p = tmp_path / "pw"
    p.write_text(text)
    p.chmod(mode)
    return env(DESKTOP_VIEW_PASSWORD_FILE=str(p))


def test_des_of_the_test_viewer():
    assert des(bytes.fromhex("133457799BBCDFF1"), bytes.fromhex("0123456789ABCDEF")).hex() == "85e813540f0ab405"


def test_off_by_default_and_an_unknown_value_is_refused():
    assert [V.mode({"DESKTOP_VIEW": v}) for v in ("", "0", "off", " No ")] == [""] * 4 and V.mode({}) == ""
    assert V.mode({"DESKTOP_VIEW": " Watch "}) == "watch"
    with pytest.raises(BackendError, match="watch.*control"):
        V.mode({"DESKTOP_VIEW": "1"})


@pytest.mark.parametrize("screen", [{}, {"DESKTOP_SCREEN": "off"}])
def test_never_the_humans_screen(screen):
    with pytest.raises(BackendError, match="DESKTOP_SCREEN"):
        B.Screen(env(**screen)).start()


def test_a_wrong_setting_or_a_missing_program_stops_before_anything_starts(monkeypatch):
    monkeypatch.setattr(B.Screen, "_start", lambda *a: pytest.fail("started"))
    monkeypatch.setattr(B.shutil, "which", lambda p: None if p == "x11vnc" else "/usr/bin/" + p)
    with pytest.raises(BackendError, match="sudo apt install x11vnc"):
        B.Screen(env(DESKTOP_SCREEN="hidden")).start()
    monkeypatch.setattr(B.shutil, "which", lambda p: "/usr/bin/" + p)
    with pytest.raises(BackendError, match="DESKTOP_VIEW_LISTEN"):
        B.Screen(env(DESKTOP_SCREEN="hidden", DESKTOP_VIEW_LISTEN="everywhere")).start()


def test_only_this_machine_unless_told_otherwise():
    assert V.View(env()).listen == "127.0.0.1"
    assert V.View(env(DESKTOP_VIEW_LISTEN="0.0.0.0")).listen == "0.0.0.0"
    for bad in ("localhost", "::", "0.0.0.0:5900", "*"):
        with pytest.raises(BackendError, match="DESKTOP_VIEW_LISTEN"):
            V.View(env(DESKTOP_VIEW_LISTEN=bad))


def test_random_password_every_time():
    seen = {V.View(env()).password for _ in range(50)}
    assert len(seen) == 50 and all(len(p) == 8 and p.isalnum() for p in seen)


def test_password_from_a_file_only_the_part_vnc_uses(tmp_path):
    assert V.View(secret_file(tmp_path, "correct-horse\nsecond\n")).password == "correct-"


@pytest.mark.parametrize("text, mode, why", [
    ("goodpass\n", 0o640, "chmod 600"), ("goodpass\n", 0o604, "chmod 600"), ("", 0o600, "at least 8"), ("short\n", 0o600, "at least 8"),
    ("with space\n", 0o600, "at least 8"), ("парольпароль\n", 0o600, "at least 8"), ("#comment1\n", 0o600, "#"), ("__SKIP__x\n", 0o600, "__")])
def test_a_bad_password_file_is_refused_and_never_quoted(tmp_path, text, mode, why):
    with pytest.raises(BackendError, match=why) as e:
        V.View(secret_file(tmp_path, text, mode))
    assert not text.strip() or text.strip() not in str(e.value)


def test_no_password_file_no_view(tmp_path):
    for path in (tmp_path / "none", tmp_path):
        with pytest.raises(BackendError, match="DESKTOP_VIEW_PASSWORD_FILE"):
            V.View(env(DESKTOP_VIEW_PASSWORD_FILE=str(path)))


def serve_once(offer: bytes) -> int:
    s = socket.create_server(("127.0.0.1", 0))

    def run():
        c, _ = s.accept()
        c.sendall(b"RFB 003.008\n")
        c.recv(12)
        c.sendall(offer)
        c.close()
        s.close()
    threading.Thread(target=run, daemon=True).start()
    return s.getsockname()[1]


def test_the_door_is_tried_before_it_is_called_locked():
    V.check_locked("127.0.0.1", serve_once(b"\x01\x02"))
    for offer in (b"\x02\x01\x02", b"\x01\x01", b"\x00", b""):
        with pytest.raises(BackendError, match="password"):
            V.check_locked("127.0.0.1", serve_once(offer))


def test_sockets_of_a_process():
    with socket.create_server(("127.0.0.1", 0)) as s, socket.create_server(("::", 0), family=socket.AF_INET6) as six:
        got = V.sockets(os.getpid())
        assert (V.LISTENING, "127.0.0.1", s.getsockname()[1]) in got and (V.LISTENING, "::", six.getsockname()[1]) in got
    with pytest.raises(OSError):
        V.sockets(2 ** 30)


# ---------------- desktop-control view ----------------

@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setattr(V, "places", lambda: [str(tmp_path)])

    def make(pid=None, vnc=None, listen="127.0.0.1", kind="control"):
        d = tmp_path / f"{B.DIR_PREFIX}{pid or os.getpid()}-abc"
        d.mkdir(mode=0o700)
        (d / V.PASSWORD).write_text("s3cretpw\n")
        (d / V.INFO).write_text(json.dumps({"pid": vnc or os.getpid(), "listen": listen, "port": 5907, "mode": kind}))
        return d
    return make


def run(capsys, *args):
    with pytest.raises(SystemExit) as e:
        cli.command(["view", *args])
    return e.value.code, *capsys.readouterr()


def test_view_command_tells_the_way_in_but_not_the_password(session, capsys):
    session()
    code, out, _ = run(capsys)
    assert code == 0 and "ssh -N -L 5999:127.0.0.1:5907 " in out and "view --password" in out and " stop" in out
    assert "s3cretpw" not in out and "not encrypted" not in out
    assert run(capsys, "--password") == (0, "s3cretpw\n", "")


def test_view_command_warns_about_an_open_address(session, capsys):
    session(listen="0.0.0.0", kind="watch")
    out = run(capsys)[1]
    assert "0.0.0.0:5907" in out and "not encrypted" in out and "watch only" in out and "-L 5999:127.0.0.1:5907" in out


def test_view_command_without_a_live_screen_is_an_error(session, capsys):
    session(pid=2 ** 30)
    session(vnc=2 ** 30)
    for args in ((), ("--password",)):
        code, out, err = run(capsys, *args)
        assert code == 1 and out == "" and "DESKTOP_VIEW" in err


def test_two_screens_need_a_choice(session, capsys):
    session()
    session(pid=os.getppid())
    code, out, err = run(capsys, "--password")
    assert code == 1 and out == "" and str(os.getppid()) in err
    assert run(capsys, "--password", str(os.getppid()))[:2] == (0, "s3cretpw\n")
    assert run(capsys, "--password", "1")[0] == 1
    assert run(capsys)[1].count("ssh -N") == 2


def test_view_command_ignores_a_folder_others_can_write(session, capsys):
    session().chmod(0o777)
    assert run(capsys)[0] == 1


def test_view_command_knows_its_arguments(session, capsys):
    assert run(capsys, "--pasword")[0] == 2
