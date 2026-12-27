"""Client for the AT-SPI helper (atspi.py, run by the system python that has pyatspi).

call() keeps one long-lived `python3 -I atspi.py serve` worker and sends it JSON-lines requests,
which saves the ~100-250 ms of interpreter start and `import pyatspi` that every one-shot run
costs. oneshot() is the old path: one helper process per request.

    call(argv, stdin, env, timeout) -> dict
      argv  ["tree", PID, TITLE, QUERY, ROLE] / ["act", PID, TITLE, PATH, ROLE, NAME, REF] / ...
      stdin the JSON object the one-shot helper reads on stdin (the text for "set": never argv)
      env   ATSPI_GEOM / _CONTENT / _COORDS / _APP_ID for this request (other keys are ignored;
            ATSPI_* already in os.environ apply too, as with the one-shot run)

The worker starts lazily, one request at a time (a lock), and is killed on a timeout, a broken
pipe or a malformed reply; the next call starts a fresh one. A timeout falls back once to the
one-shot path for that call. A changed DISPLAY / D-Bus address restarts the worker. Errors are
AtspiError (a BackendError). DESKTOP_ATSPI_WORKER=0 forces the one-shot path.
"""
from __future__ import annotations

import atexit
import collections
import itertools
import json
import os
import select
import subprocess
import threading
import time
from pathlib import Path

from .backends.base import BackendError

SCRIPT = Path(__file__).resolve().with_name("atspi.py")
ENV_KEYS = ("ATSPI_GEOM", "ATSPI_CONTENT", "ATSPI_COORDS", "ATSPI_APP_ID", "ATSPI_NAMESAKES")
# The worker talks to the session these point at: a change means a new worker.
SESSION_KEYS = ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "AT_SPI_BUS_ADDRESS", "XDG_RUNTIME_DIR")


class AtspiError(BackendError):
    """The helper failed: no reply in time, died, or answered garbage."""


def sys_py() -> str:
    return os.environ.get("DESKTOP_SYSTEM_PYTHON", "/usr/bin/python3")


def _merged(env: dict | None) -> dict:
    return {**os.environ, **{k: str(v) for k, v in (env or {}).items()}}


def oneshot(argv: list[str], stdin: dict | None = None, env: dict | None = None, timeout: float = 30) -> dict:
    """One helper process for this request (the fallback). stdin is always given: inheriting ours
    would let the helper read the MCP stream."""
    py = sys_py()
    try:
        p = subprocess.run([py, "-I", str(SCRIPT), *map(str, argv)],
                           input=json.dumps(stdin or {}, ensure_ascii=False).encode(),
                           capture_output=True, timeout=timeout, env=_merged(env))
    except subprocess.TimeoutExpired:
        raise AtspiError(f"the accessibility tree did not respond within {timeout:g} s")
    except (FileNotFoundError, PermissionError):
        raise AtspiError(f"no {py} with pyatspi")
    try:
        out = json.loads(p.stdout.decode())
    except (json.JSONDecodeError, UnicodeDecodeError):
        out = None
    if not isinstance(out, dict):
        raise AtspiError(f"AT-SPI: {p.stderr.decode(errors='replace').strip()[-300:] or 'empty reply'}")
    return out


class _Timeout(Exception):
    pass


class _Worker:
    def __init__(self, py: str, env: dict, session: tuple):
        self.session = session
        self.proc = subprocess.Popen([py, "-I", str(SCRIPT), "serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, env=env, bufsize=0, start_new_session=True)
        self.buf = b""
        self.err: collections.deque[str] = collections.deque(maxlen=20)
        threading.Thread(target=self._drain_stderr, daemon=True).start()

    def _drain_stderr(self):
        try:
            for line in iter(self.proc.stderr.readline, b""):
                self.err.append(line.decode(errors="replace").rstrip())
        except (OSError, ValueError):
            pass

    def stderr_tail(self) -> str:
        time.sleep(0.05)  # let the drain thread catch the last words of a dying worker
        return " | ".join(self.err)[-300:]

    def alive(self) -> bool:
        return self.proc.poll() is None

    def send(self, line: bytes):
        self.proc.stdin.write(line)
        self.proc.stdin.flush()

    def readline(self, deadline: float) -> bytes:
        fd = self.proc.stdout.fileno()
        while b"\n" not in self.buf:
            left = deadline - time.monotonic()
            if left <= 0:
                raise _Timeout
            ready, _, _ = select.select([fd], [], [], left)
            if not ready:
                raise _Timeout
            chunk = os.read(fd, 65536)
            if not chunk:
                raise EOFError
            self.buf += chunk
        line, _, self.buf = self.buf.partition(b"\n")
        return line

    def kill(self):
        try:
            self.proc.kill()
            self.proc.wait(timeout=2)
        except Exception:
            pass
        for f in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                f.close()
            except Exception:
                pass

    def close(self, wait: float = 1.0):
        """Graceful stop: EOF on stdin ends the serve loop; kill if it lingers."""
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=wait)
        except Exception:
            pass
        self.kill()


_lock = threading.Lock()
_worker: _Worker | None = None
_ids = itertools.count(1)


def _kill_worker():
    global _worker
    if _worker is not None:
        _worker.kill()
        _worker = None


def _ensure(full_env: dict) -> _Worker:
    global _worker
    session = (sys_py(),) + tuple(full_env.get(k, "") for k in SESSION_KEYS)
    if _worker is not None and (not _worker.alive() or _worker.session != session):
        _kill_worker()  # died while idle, or the session moved: nothing was sent, start afresh
    if _worker is None:
        env = {k: v for k, v in full_env.items() if k not in ENV_KEYS}
        try:
            _worker = _Worker(session[0], env, session)
        except (FileNotFoundError, PermissionError):
            raise AtspiError(f"no {session[0]} with pyatspi")
    return _worker


def call(argv: list[str], stdin: dict | None = None, env: dict | None = None, timeout: float = 30) -> dict:
    """The helper's reply for this request, through the worker (see the module docstring)."""
    if os.environ.get("DESKTOP_ATSPI_WORKER", "").strip() == "0":
        return oneshot(argv, stdin, env, timeout)
    full = _merged(env)
    req_env = {k: full[k] for k in ENV_KEYS if full.get(k)}
    with _lock:
        deadline = time.monotonic() + timeout
        w = _ensure(full)
        rid = next(_ids)
        line = json.dumps({"id": rid, "argv": [str(a) for a in argv], "stdin": stdin or {}, "env": req_env},
                          ensure_ascii=False).encode() + b"\n"
        try:
            w.send(line)
            raw = w.readline(deadline)
        except _Timeout:
            _kill_worker()
            try:
                return oneshot(argv, stdin, env, timeout)
            except AtspiError as e:
                raise AtspiError(f"the accessibility tree did not respond within {timeout:g} s "
                                 f"(worker restarted; one-shot retry: {e})")
        except (BrokenPipeError, ConnectionError, EOFError, OSError, ValueError) as e:
            tail = w.stderr_tail()
            _kill_worker()
            raise AtspiError(f"AT-SPI worker died during the request ({type(e).__name__}); it restarts on the next "
                             f"call{': ' + tail if tail else ''}")
        try:
            reply = json.loads(raw.decode())
        except (json.JSONDecodeError, UnicodeDecodeError):
            reply = None
        if not isinstance(reply, dict) or reply.pop("id", None) != rid:
            _kill_worker()
            raise AtspiError(f"AT-SPI worker sent a malformed reply ({raw[:120].decode(errors='replace')!r}); "
                             "it restarts on the next call")
        return reply


def shutdown():
    """Stop the worker (also at exit). A later call() starts a new one."""
    global _worker
    got = _lock.acquire(timeout=2)
    try:
        if _worker is not None:
            _worker.close()
            _worker = None
    finally:
        if got:
            _lock.release()


atexit.register(shutdown)
