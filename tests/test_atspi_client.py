"""atspi_client with a fake helper script (plain python, no pyatspi): worker lifecycle, timeouts,
malformed replies, id matching, serialized concurrency, one-shot fallback."""
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from desktop_control import atspi_client as client

# The worker is Linux-only; its client select()s on pipes, which Windows cannot do.
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes")

FAKE = textwrap.dedent(r'''
    import json, os, select, sys, time

    def oneshot():
        mode = sys.argv[1]
        if mode == "sleepboth":
            time.sleep(30)
        stdin = json.loads(sys.stdin.read() or "{}")
        env = {k: v for k, v in os.environ.items() if k.startswith("ATSPI_")}
        print(json.dumps({"oneshot": True, "argv": sys.argv[1:], "stdin": stdin, "env": env}))

    def readline():
        buf = b""
        while True:  # byte by byte: select() then tells whether another request is already queued
            c = os.read(0, 1)
            if not c:
                return None
            if c == b"\n":
                return buf
            buf += c

    def serve():
        n = 0
        while True:
            line = readline()
            if line is None:
                return
            n += 1
            msg = json.loads(line)
            mode, rid = msg["argv"][0], msg["id"]
            out = {"pid": os.getpid(), "n": n, "argv": msg["argv"], "stdin": msg["stdin"], "env": msg["env"]}
            if mode in ("sleep", "sleepboth"):
                time.sleep(30)
            elif mode == "slow":
                time.sleep(0.05)
                out["overlap"] = bool(select.select([0], [], [], 0)[0])
            elif mode == "die":
                os._exit(3)
            elif mode == "garbage":
                sys.stdout.write("this is not json\n"); sys.stdout.flush(); continue
            elif mode == "wrongid":
                rid = rid + 1000
            elif mode == "list":
                sys.stdout.write("[1, 2]\n"); sys.stdout.flush(); continue
            elif mode == "log":
                print("noise on stderr", file=sys.stderr, flush=True)
            sys.stdout.write(json.dumps({**out, "id": rid}) + "\n")
            sys.stdout.flush()

    if sys.argv[1] == "serve":
        serve()
    else:
        oneshot()
''')


@pytest.fixture
def fake(tmp_path, monkeypatch):
    script = tmp_path / "fake_atspi.py"
    script.write_text(FAKE)
    monkeypatch.setattr(client, "SCRIPT", script)
    monkeypatch.setenv("DESKTOP_SYSTEM_PYTHON", sys.executable)
    monkeypatch.delenv("DESKTOP_ATSPI_WORKER", raising=False)
    client.shutdown()
    yield script
    client.shutdown()


def call(mode, timeout=5.0, **kw):
    return client.call([mode, "1", "Title"], kw.get("stdin", {}), kw.get("env", {}), timeout)


def test_roundtrip_reuses_one_worker(fake):
    a = call("echo", stdin={"text": "секрет"}, env={"ATSPI_GEOM": "1,2,3,4"})
    b = call("echo")
    assert a["argv"] == ["echo", "1", "Title"] and a["stdin"] == {"text": "секрет"}
    assert a["env"]["ATSPI_GEOM"] == "1,2,3,4" and "id" not in a
    assert a["pid"] == b["pid"] and (a["n"], b["n"]) == (1, 2)
    assert "ATSPI_GEOM" not in b["env"]  # per request, not sticky


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="needs /proc")
def test_secret_text_never_on_worker_argv(fake):
    r = call("echo", stdin={"text": "hunter2"})
    with open(f"/proc/{r['pid']}/cmdline", "rb") as f:
        cmd = f.read().split(b"\0")
    assert b"hunter2" not in b" ".join(cmd) and cmd[-2:] == [b"serve", b""]


def test_restart_after_kill_between_calls(fake):
    pid = call("echo")["pid"]
    os.kill(pid, signal.SIGKILL)
    time.sleep(0.2)
    r = call("echo")
    assert r["pid"] != pid and r["n"] == 1


def test_worker_dying_mid_request_raises_then_recovers(fake):
    pid = call("echo")["pid"]
    with pytest.raises(client.AtspiError, match="worker"):
        call("die")
    r = call("echo")
    assert r["pid"] != pid


def test_timeout_kills_worker_and_falls_back_to_oneshot(fake):
    pid = call("echo")["pid"]
    t = time.monotonic()
    r = call("sleep", timeout=0.5)
    assert r["oneshot"] is True and r["argv"] == ["sleep", "1", "Title"]
    assert time.monotonic() - t < 4
    assert _gone(pid)
    assert call("echo")["pid"] != pid


def _gone(pid):
    """No such process any more (or only a zombie awaiting its parent)."""
    stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return not stat or stat.startswith("Z")


def test_timeout_of_both_paths_is_a_clear_error(fake):
    with pytest.raises(client.AtspiError, match="did not respond within"):
        call("sleepboth", timeout=0.5)
    assert call("echo")["n"] == 1  # a fresh worker


@pytest.mark.parametrize("mode", ["garbage", "wrongid", "list"])
def test_malformed_reply_kills_and_restarts(fake, mode):
    pid = call("echo")["pid"]
    with pytest.raises(client.AtspiError, match="malformed|reply"):
        call(mode)
    r = call("echo")
    assert r["pid"] != pid and r["n"] == 1


def test_stderr_noise_does_not_break_replies(fake):
    for _ in range(3):
        assert call("log")["argv"][0] == "log"


def test_concurrent_calls_are_serialized_and_matched(fake):
    results, errors = {}, []

    def worker(i):
        try:
            results[i] = client.call(["slow", str(i), f"T{i}"], {"i": i}, {}, 10)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert all(results[i]["argv"] == ["slow", str(i), f"T{i}"] and results[i]["stdin"] == {"i": i} for i in range(8))
    assert not any(r["overlap"] for r in results.values())
    assert len({r["pid"] for r in results.values()}) == 1


def test_switch_off_forces_oneshot(fake, monkeypatch):
    monkeypatch.setenv("DESKTOP_ATSPI_WORKER", "0")
    r = call("echo", stdin={"text": "x"}, env={"ATSPI_GEOM": "5,6,7,8"})
    assert r == {"oneshot": True, "argv": ["echo", "1", "Title"], "stdin": {"text": "x"},
                 "env": {"ATSPI_GEOM": "5,6,7,8"}}
    assert client._worker is None


def test_oneshot_direct(fake):
    r = client.oneshot(["set", "1", "T", "0", "entry", "Name"], {"text": "секрет"}, {"ATSPI_CONTENT": "1,1,1,1"}, 5)
    assert r["oneshot"] and r["stdin"] == {"text": "секрет"} and r["env"]["ATSPI_CONTENT"] == "1,1,1,1"
    assert "секрет" not in r["argv"]


def test_oneshot_errors(fake, monkeypatch, tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("import sys; print('boom', file=sys.stderr)")
    monkeypatch.setattr(client, "SCRIPT", bad)
    with pytest.raises(client.AtspiError, match="boom"):
        client.oneshot(["tree", "1", "T"], {}, {}, 5)
    monkeypatch.setenv("DESKTOP_SYSTEM_PYTHON", str(tmp_path / "no-python"))
    with pytest.raises(client.AtspiError, match="no-python"):
        client.oneshot(["tree", "1", "T"], {}, {}, 5)
    with pytest.raises(client.AtspiError, match="no-python"):
        client.call(["tree", "1", "T"], {}, {}, 5)


def test_display_change_restarts_worker(fake, monkeypatch):
    pid = call("echo")["pid"]
    monkeypatch.setenv("DISPLAY", ":999")
    assert call("echo")["pid"] != pid


def test_worker_killed_at_exit(fake, tmp_path):
    code = textwrap.dedent(f"""
        from desktop_control import atspi_client as c
        from pathlib import Path
        c.SCRIPT = Path({str(fake)!r})
        print(c.call(["echo", "1", "T"], {{}}, {{}}, 5)["pid"])
    """)
    root = str(Path(client.__file__).resolve().parents[1])
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20,
                       env={**os.environ, "PYTHONPATH": root})
    pid = int(p.stdout.strip())
    time.sleep(0.3)
    assert _gone(pid)
