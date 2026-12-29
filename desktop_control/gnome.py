"""GNOME: the client of gnome_helper.py (one helper process, kept alive) and the GNOME Shell extension of ours."""
from __future__ import annotations

import json
import os
import select
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .backends.base import BackendError

HELPER = Path(__file__).resolve().with_name("gnome_helper.py")
EXTENSION = Path(__file__).resolve().with_name("gnome_extension")
UUID = "desktop-control@slager2.github.io"
PACKAGES = ("sudo apt install python3-gi gir1.2-gstreamer-1.0 gstreamer1.0-pipewire gstreamer1.0-plugins-base | "
            "sudo dnf install python3-gobject gstreamer1 pipewire-gstreamer gstreamer1-plugins-base")


class GnomeSession:
    """Requests to the helper, one at a time. The helper ends when our end of its stdin closes, whatever way we go."""

    def __init__(self, python: str):
        self.python = python
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.n = 0

    def _start(self) -> subprocess.Popen:
        try:
            return subprocess.Popen([self.python, "-I", str(HELPER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, start_new_session=True, bufsize=0)
        except OSError as e:
            raise BackendError(f"the GNOME helper did not start: {e}")

    def _read(self, n: int, deadline: float) -> bytes:
        """n bytes, or a line when n is 0."""
        out = bytearray()
        fd = self.proc.stdout.fileno()
        while not (out.endswith(b"\n") if not n else len(out) == n):
            if not select.select([fd], [], [], max(0.0, deadline - time.monotonic()))[0]:
                raise TimeoutError
            chunk = os.read(fd, min(n - len(out), 1 << 20) if n else 1)
            if not chunk:
                raise EOFError
            out += chunk
        return bytes(out)

    def ask(self, op: str, payload: bytes = b"", timeout: float = 20, **args) -> dict:
        if not self.lock.acquire(timeout=timeout):
            raise BackendError("the GNOME helper is busy")
        try:
            if self.proc is None or self.proc.poll() is not None:
                self.proc = self._start()
            self.n += 1
            try:
                head = json.dumps({**args, "id": self.n, "op": op, "bytes": len(payload)}).encode() + b"\n"
                for data in (memoryview(head), memoryview(payload)):
                    while data:
                        data = data[self.proc.stdin.write(data):]
                deadline = time.monotonic() + timeout
                reply = json.loads(self._read(0, deadline))
                reply["payload"] = self._read(reply["bytes"], deadline) if reply.get("bytes") else b""
                if reply.get("id") != self.n:
                    raise ValueError
            except TimeoutError:
                self._kill()
                raise BackendError(f"GNOME did not answer within {timeout:g} s: whether it was done is not known")
            except (OSError, EOFError, ValueError):
                self._kill()
                raise BackendError("the GNOME helper stopped: whether it was done is not known, look before you go on")
            except BaseException:  # interrupted half way: the pipe holds a part of an answer
                self._kill()
                raise
        finally:
            self.lock.release()
        if "error" in reply:
            raise BackendError(reply["error"])
        return reply

    def _kill(self) -> None:
        """GNOME lets go of the buttons and keys of a session whose program is gone."""
        p, self.proc = self.proc, None
        if p is not None:
            p.kill()
            p.wait()
            p.stdin.close()
            p.stdout.close()

    def release(self) -> None:
        """Let go of everything; called from a signal handler too, maybe in the middle of a request."""
        if self.proc is None:
            return
        if self.lock.locked():
            self._kill()
            return
        self.ask("release", timeout=2)

    def close(self) -> None:
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            p.stdin.close()
            p.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            p.kill()
            p.wait()
        p.stdout.close()


# ---------------- the extension: a command for the human ----------------

def extension_dir() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "gnome-shell/extensions" / UUID


def install_extension() -> int:
    """`desktop-control gnome-extension`: copy it, switch it on, say what is left to do."""
    if not shutil.which("gsettings"):
        print("gsettings is missing: is this GNOME?")
        return 1
    to, key = extension_dir(), ("org.gnome.shell", "enabled-extensions")
    to.mkdir(parents=True, exist_ok=True)
    for name in ("metadata.json", "extension.js"):
        shutil.copyfile(EXTENSION / name, to / name)
    p = subprocess.run(["gsettings", "get", *key], capture_output=True, text=True)
    if p.returncode:
        print(f"Copied to {to}, but the list of extensions cannot be read: {p.stderr.strip()}")
        return 1
    if f"'{UUID}'" not in p.stdout:
        old = p.stdout.strip().removeprefix("@as").strip().strip("[]").strip()
        new = f"[{old + ', ' if old else ''}'{UUID}']"
        if subprocess.run(["gsettings", "set", *key, new]).returncode:
            print(f"Copied to {to}, but it could not be switched on")
            return 1
    print(f"Installed to {to} and switched on. Log out and in again: GNOME loads new extensions only at login.\n"
          "While it is on, any program of your session can list and control your windows through it.\n"
          f"To remove it: gnome-extensions uninstall {UUID}")
    return 0
