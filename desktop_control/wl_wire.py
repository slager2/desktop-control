"""Just enough of the Wayland wire protocol for one small client, standard library only.

Objects are numbers; a message is (object, size << 16 | opcode, arguments) in native byte order.
Shared by the clipboard helper (wl_clip_owner.py) and the virtual mouse (wl_pointer.py)."""
from __future__ import annotations

import os
import select
import socket
import struct
from typing import Sequence


class Refused(Exception):
    pass


MAX_FDS = 253  # the kernel passes no more in one message, and drops those there is no room for


class Connection:
    def __init__(self, timeout: float | None = None):
        """Connects to $WAYLAND_DISPLAY and reads the list of globals. timeout: how long to wait for
        the compositor each time (None: forever)."""
        self.buf, self.fds = b"", []
        self.next_id = 2          # 1 is wl_display
        self.globals: dict[str, int] = {}
        self.global_list: list[tuple[str, int, int]] = []  # (interface, global_name, version)
        self.callbacks: set[int] = set()
        self.synced = 0           # the last sync callback that came back
        path = os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
        if not os.path.isabs(path):
            rt = os.environ.get("XDG_RUNTIME_DIR", "")
            if not rt:
                raise Refused("XDG_RUNTIME_DIR is not set")
            path = os.path.join(rt, path)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        try:
            self.sock.connect(path)
            self.registry = self.new_id()
            self.send(1, 1, struct.pack("=I", self.registry))
            self.roundtrip()
        except BaseException:
            self.close()
            raise

    # ---- sending ----
    @staticmethod
    def string(s: str) -> bytes:
        b = s.encode() + b"\0"
        return struct.pack("=I", len(b)) + b + b"\0" * (-len(b) % 4)

    @staticmethod
    def unpack_string(args: bytes, offset: int = 0) -> tuple[str, int]:
        if offset + 4 > len(args):
            raise Refused("truncated Wayland string length")
        n = struct.unpack_from("=I", args, offset)[0]
        if offset + 4 + n > len(args):
            raise Refused("truncated Wayland string payload")
        end = offset + 4 + max(n - 1, 0)
        return args[offset + 4:end].decode(errors="replace"), offset + 4 + ((n + 3) & ~3)

    def send(self, obj: int, opcode: int, args: bytes = b"", fds: Sequence[int] = ()) -> None:
        size = 8 + len(args)
        if size > 0xFFFF:
            raise ValueError(f"Wayland message too large ({size} bytes)")
        msg = struct.pack("=II", obj, size << 16 | opcode) + args
        if fds:
            anc = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack(f"={len(fds)}i", *fds))]
            sent = self.sock.sendmsg([msg], anc)
            if sent < len(msg):
                self.sock.sendall(msg[sent:])
        else:
            self.sock.sendall(msg)

    def new_id(self) -> int:
        self.next_id += 1
        return self.next_id - 1

    def bind(self, interface: str) -> int:
        new = self.new_id()
        self.send(self.registry, 0, struct.pack("=I", self.globals[interface]) + self.string(interface)
                  + struct.pack("=II", 1, new))
        return new

    def bind_version(self, interface: str, version: int = 1, name: int | None = None) -> tuple[int, int]:
        """Bind `interface` up to `version` (capped at the compositor's advertised version).
        If `name` is given, bind that specific global instance (useful for multiple wl_output)."""
        for iface, gname, avail in self.global_list:
            if iface == interface and (name is None or gname == name):
                bound = min(version, avail)
                new = self.new_id()
                self.send(self.registry, 0, struct.pack("=I", gname) + self.string(interface)
                          + struct.pack("=II", bound, new))
                return new, bound
        raise KeyError(interface if name is None else f"{interface}#{name}")

    def close(self) -> None:
        for fd in self.fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self.fds.clear()
        try:
            self.sock.close()
        except OSError:
            pass

    # ---- receiving ----
    def pump(self) -> None:
        """Read what is there (blocks when nothing is) and handle every whole message."""
        data, fds, _, _ = socket.recv_fds(self.sock, 65536, MAX_FDS)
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

    def on_global_remove(self, name: int) -> None:
        """Hook invoked when wl_registry.global_remove arrives."""

    def dispatch_pending(self, timeout: float = 0.0) -> bool:
        """Pump available messages once if readable within `timeout` seconds."""
        r, _, _ = select.select([self.sock], [], [], max(0.0, timeout))
        if not r:
            return False
        self.pump()
        return True

    def _dispatch(self, obj: int, opcode: int, args: bytes) -> None:
        if obj == 1:
            if opcode == 0:  # wl_display.error
                if len(args) >= 12:
                    n = struct.unpack_from("=I", args, 8)[0]
                    msg = args[12:12 + max(n - 1, 0)].decode(errors="replace")
                else:
                    msg = f"error ({args.hex()})"
                raise Refused("the compositor refused: " + msg)
        elif obj == self.registry:
            if opcode == 0 and len(args) >= 8:
                name = struct.unpack_from("=I", args, 0)[0]
                iface, off = self.unpack_string(args, 4)
                ver = struct.unpack_from("=I", args, off)[0] if off + 4 <= len(args) else 1
                self.globals.setdefault(iface, name)
                self.global_list.append((iface, name, ver))
            elif opcode == 1 and len(args) >= 4:  # wl_registry.global_remove
                name = struct.unpack_from("=I", args, 0)[0]
                self.global_list = [g for g in self.global_list if g[1] != name]
                new_globals: dict[str, int] = {}
                for iface, gname, _ in self.global_list:
                    new_globals.setdefault(iface, gname)
                self.globals = new_globals
                self.on_global_remove(name)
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
        while cb in self.callbacks:
            self.pump()
