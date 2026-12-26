"""Just enough of the Wayland wire protocol for one small client, standard library only.

Objects are numbers; a message is (object, size << 16 | opcode, arguments) in native byte order.
Shared by the clipboard helper (wl_clip_owner.py) and the virtual mouse (wl_pointer.py)."""
from __future__ import annotations

import os
import socket
import struct


class Refused(Exception):
    pass


class Connection:
    def __init__(self, timeout: float | None = None):
        """Connects to $WAYLAND_DISPLAY and reads the list of globals. timeout: how long to wait for
        the compositor each time (None: forever)."""
        self.buf, self.fds = b"", []
        self.next_id = 2          # 1 is wl_display
        self.globals: dict[str, int] = {}
        self.callbacks: set[int] = set()
        self.synced = 0           # the last sync callback that came back
        path = os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        try:
            self.sock.connect(os.path.join(os.environ.get("XDG_RUNTIME_DIR", ""), path))
            self.registry = self.new_id()
            self.send(1, 1, struct.pack("=I", self.registry))
            self.roundtrip()
        except BaseException:
            self.sock.close()
            raise

    # ---- sending ----
    @staticmethod
    def string(s: str) -> bytes:
        b = s.encode() + b"\0"
        return struct.pack("=I", len(b)) + b + b"\0" * (-len(b) % 4)

    def send(self, obj: int, opcode: int, args: bytes = b"") -> None:
        self.sock.sendall(struct.pack("=II", obj, (8 + len(args)) << 16 | opcode) + args)

    def new_id(self) -> int:
        self.next_id += 1
        return self.next_id - 1

    def bind(self, interface: str) -> int:
        new = self.new_id()
        self.send(self.registry, 0, struct.pack("=I", self.globals[interface]) + self.string(interface)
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
            self._dispatch(obj, word & 0xffff, args)

    def _dispatch(self, obj: int, opcode: int, args: bytes) -> None:
        if obj == 1:
            if opcode == 0:  # wl_display.error
                n = struct.unpack_from("=I", args, 8)[0]
                raise Refused("the compositor refused: " + args[12:12 + max(n - 1, 0)].decode(errors="replace"))
        elif obj == self.registry:
            if opcode == 0:
                name, n = struct.unpack_from("=II", args)
                self.globals.setdefault(args[8:8 + n - 1].decode(errors="replace"), name)
        elif obj in self.callbacks:
            self.callbacks.discard(obj)
            self.synced = obj
        else:
            self.event(obj, opcode, args)

    def event(self, obj: int, opcode: int, args: bytes) -> None:
        """An event of an object the subclass made."""

    def roundtrip(self) -> None:
        """Returns when the compositor has handled everything sent so far."""
        cb = self.new_id()
        self.callbacks.add(cb)
        self.send(1, 0, struct.pack("=I", cb))
        while self.synced != cb:
            self.pump()
