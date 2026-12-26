"""Own the Wayland clipboard and offer several formats at once (HTML together with plain text).

wl-copy serves one type only, and a background process cannot take the clipboard through the core
protocol (that needs keyboard focus). The data-control protocols have no such rule, so this speaks one of
them: ext-data-control-v1, or the older wlr one with the same messages. Which one, the compositor's
own list of protocols says. Two halves, as in clip_owner.py:

  WlClipOwner  the client, used by the Wayland backend;
  serve()      the helper process: `python3 -I wl_clip_owner.py`, standard library only.

The helper reads one JSON line {"offers": {type: text}} on stdin, takes the clipboard and prints
"ready", or "error: ...". Every later line on stdin asks "still ours?": it answers "yes" after a round
trip to the compositor. It exits when another program takes the clipboard over or stdin closes.
"""
from __future__ import annotations

import json
import os
import select
import socket
import struct
import sys
import threading
import time

try:
    from .clip_owner import ClipOwner, ClipOwnerError
except ImportError:  # run as a script: serve() needs neither
    ClipOwner, ClipOwnerError = object, RuntimeError

MANAGERS = ("ext_data_control_manager_v1", "zwlr_data_control_manager_v1")  # best first
UNSUPPORTED = "the compositor has no data-control protocol"
START_TIMEOUT = 5.0
CHECK_TIMEOUT = 2.0


class WlClipOwner(ClipOwner):
    """Owns the clipboard from the constructor's return until release() or until someone copies."""

    def __init__(self, offers: dict[str, str], timeout: float = START_TIMEOUT):
        super().__init__(offers, sys.executable, timeout, script=__file__)

    def owns(self) -> bool:
        """Asks the compositor (through the helper), so a copy made a moment ago is seen."""
        try:
            self.proc.stdin.write(b"?\n")
            return self._line(CHECK_TIMEOUT) == "yes"
        except (OSError, ValueError):
            return False


class Refused(Exception):
    pass


class Client:
    """Just enough of the Wayland wire protocol: objects are numbers, a message is
    (object, size << 16 | opcode, arguments) in native byte order."""

    def __init__(self, offers: dict[str, bytes]):
        self.offers = offers
        self.buf, self.fds = b"", []
        self.next_id = 2          # 1 is wl_display
        self.globals: dict[str, int] = {}
        self.synced = 0           # the last sync callback that came back
        self.source = self.device = 0
        self.lost = False
        self.writers: list[threading.Thread] = []
        path = os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(os.path.join(os.environ.get("XDG_RUNTIME_DIR", ""), path))

    # ---- sending ----
    @staticmethod
    def _str(s: str) -> bytes:
        b = s.encode() + b"\0"
        return struct.pack("=I", len(b)) + b + b"\0" * (-len(b) % 4)

    def _send(self, obj: int, opcode: int, args: bytes = b"") -> None:
        self.sock.sendall(struct.pack("=II", obj, (8 + len(args)) << 16 | opcode) + args)

    def _new(self) -> int:
        self.next_id += 1
        return self.next_id - 1

    def _bind(self, interface: str) -> int:
        new = self._new()
        self._send(self.registry, 0, struct.pack("=I", self.globals[interface]) + self._str(interface)
                   + struct.pack("=II", 1, new))
        return new

    # ---- receiving ----
    def pump(self) -> None:
        """Read what is there (blocks when nothing is) and handle every whole message."""
        data, fds, _, _ = socket.recv_fds(self.sock, 65536, 16)
        self.fds += fds
        if not data:
            raise Refused("the compositor closed the connection")
        self.buf += data
        while len(self.buf) >= 8:
            obj, word = struct.unpack_from("=II", self.buf)
            size = word >> 16
            if size < 8:
                raise Refused("the compositor sent a broken message")
            if len(self.buf) < size:
                break
            args, self.buf = self.buf[8:size], self.buf[size:]
            self._event(obj, word & 0xffff, args)

    def _event(self, obj: int, opcode: int, args: bytes) -> None:
        if obj == 1:
            if opcode == 0:  # wl_display.error
                n = struct.unpack_from("=I", args, 8)[0]
                raise Refused("the compositor refused: " + args[12:12 + max(n - 1, 0)].decode(errors="replace"))
        elif obj == self.registry:
            if opcode == 0:
                name, n = struct.unpack_from("=II", args)
                self.globals.setdefault(args[8:8 + n - 1].decode(errors="replace"), name)
        elif obj == self.source:
            if opcode == 0:  # send(type, fd)
                n = struct.unpack_from("=I", args)[0]
                self._serve(args[4:4 + n - 1].decode(errors="replace"), self.fds.pop(0))
            elif opcode == 1:  # cancelled: someone else owns the clipboard now
                self.lost = True
        elif obj == self.device:
            if opcode == 2:  # finished: the seat is gone
                self.lost = True
        elif obj in self.callbacks:
            self.callbacks.discard(obj)
            self.synced = obj

    def _serve(self, mime: str, fd: int) -> None:
        """Each reader gets its own thread: a slow or stuck one must not hold up the others."""
        def write():
            try:
                os.set_blocking(fd, True)
                left = memoryview(self.offers.get(mime, b""))
                while left:
                    left = left[os.write(fd, left):]
            except OSError:
                pass  # it closed the pipe early
            finally:
                os.close(fd)
        t = threading.Thread(target=write, daemon=True)
        t.start()
        self.writers.append(t)

    def roundtrip(self) -> None:
        """Returns when the compositor has handled everything sent so far."""
        cb = self._new()
        self.callbacks.add(cb)
        self._send(1, 0, struct.pack("=I", cb))
        while self.synced != cb:
            self.pump()

    def own(self) -> None:
        self.callbacks: set[int] = set()
        self.registry = self._new()
        self._send(1, 1, struct.pack("=I", self.registry))
        self.roundtrip()
        manager = next((m for m in MANAGERS if m in self.globals), None)
        if manager is None:
            raise Refused(UNSUPPORTED)
        if "wl_seat" not in self.globals:
            raise Refused("the compositor has no seat")
        seat, man = self._bind("wl_seat"), self._bind(manager)
        self.device, self.source = self._new(), self._new()
        self._send(man, 1, struct.pack("=II", self.device, seat))
        self._send(man, 0, struct.pack("=I", self.source))
        for mime in self.offers:
            self._send(self.source, 0, self._str(mime))
        self._send(self.device, 0, struct.pack("=I", self.source))
        self.roundtrip()
        if self.lost:
            raise Refused("another program took the clipboard")


def serve() -> None:
    line = b""
    while not line.endswith(b"\n"):  # nothing follows the line until "ready" is printed
        chunk = os.read(0, 1 << 20)
        if not chunk:
            return
        line += chunk
    offers = {k: v.encode() for k, v in json.loads(line)["offers"].items()}
    c = None
    try:
        c = Client(offers)
        c.own()
        print("ready", flush=True)
        while not c.lost:
            if c.sock in (ready := select.select([c.sock, 0], [], [])[0]):
                c.pump()
            elif 0 in ready:
                asked = os.read(0, 4096)
                if not asked:
                    break
                c.roundtrip()
                if not c.lost:
                    print("yes", flush=True)
    except (Refused, OSError) as e:
        print(f"error: {e if isinstance(e, Refused) else f'cannot talk to the compositor ({e})'}", flush=True)
    end = time.monotonic() + 0.5  # let readers that already began finish
    for t in c.writers if c else ():
        t.join(max(0.0, end - time.monotonic()))


if __name__ == "__main__":
    serve()
