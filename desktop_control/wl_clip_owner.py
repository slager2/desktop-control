"""Own the Wayland clipboard and offer several formats at once (HTML together with plain text).

wl-copy serves one type only, and a background process cannot take the clipboard through the core
protocol (that needs keyboard focus). The data-control protocols have no such rule, so this speaks one of
them: ext-data-control-v1, or the older wlr one with the same messages. Which one, the compositor's
own list of protocols says. Two halves, as in clip_owner.py:

  WlClipOwner  the client, used by the Wayland backend;
  serve()      the helper process: `python3 -I wl_clip_owner.py`, standard library only.

The helper reads one JSON line {"offers": {type: text}} on stdin, takes the clipboard and prints
"ready", or "error: ...". Every later line on stdin asks "still ours?": it answers "yes" after a round
trip to the compositor. It exits when another program takes the clipboard over or stdin closes. After
the line "keep" (also answered "yes") stdin no longer matters: it serves until someone else copies, as
wl-copy does. Bytes that are not text travel as {type: {"b64": ...}}.
"""
from __future__ import annotations

import base64
import json
import os
import select
import struct
import sys
import threading
import time
from typing import Collection, Sequence

try:
    from .clip_owner import ClipOwner
    from .wl_wire import Connection, Refused
except ImportError:  # run as a script under -I
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from clip_owner import ClipOwner
    from wl_wire import Connection, Refused

MANAGERS = ("ext_data_control_manager_v1", "zwlr_data_control_manager_v1")  # best first
UNSUPPORTED = "the compositor has no data-control protocol"
START_TIMEOUT = 5.0
CHECK_TIMEOUT = 2.0


class WlClipOwner(ClipOwner):
    """Owns the clipboard from the constructor's return until release() or until someone copies."""

    def __init__(self, offers: dict[str, str | bytes], timeout: float = START_TIMEOUT):
        super().__init__({k: v if isinstance(v, str) else {"b64": base64.b64encode(v).decode()}
                          for k, v in offers.items()}, sys.executable, timeout, script=__file__)

    def owns(self) -> bool:
        """Asks the compositor (through the helper), so a copy made a moment ago is seen."""
        return self._ask(b"?\n")

    def keep(self) -> bool:
        """Let the helper live on its own, past this process too, until someone else copies. False: it did
        not confirm, release() it."""
        if not self._ask(b"keep\n"):
            return False
        self.proc.stdin.close()
        self.proc.stdout.close()
        threading.Thread(target=self.proc.wait, daemon=True).start()  # no zombie, and nothing waits at exit
        return True

    def _ask(self, line: bytes) -> bool:
        try:
            self.proc.stdin.write(line)
            return self._line(CHECK_TIMEOUT) == "yes"
        except (OSError, ValueError):
            return False


MAX_WRITERS = 256     # far below the limit of open files
STALL_TIMEOUT = 30.0  # s a reader may take nothing before it is given up; a slow one that goes on is not limited
MAX_READ_BYTES = 16 * 1024 * 1024  # 16 MiB cap so a huge copied binary cannot exhaust memory
_writer_sem = threading.Semaphore(MAX_WRITERS)


class Client(Connection):
    def __init__(self, offers: dict[str, bytes]):
        self.offers = offers
        self.source = self.device = 0
        self.lost = False
        self.writers: list[threading.Thread] = []
        super().__init__()

    def event(self, obj: int, opcode: int, args: bytes) -> None:
        if obj == self.source:
            if opcode == 0:  # send(type, fd)
                if not self.fds or len(args) < 4:
                    return
                n = struct.unpack_from("=I", args)[0]
                self._serve(args[4:4 + max(n - 1, 0)].decode(errors="replace"), self.fds.pop(0))
            elif opcode == 1:  # cancelled: someone else owns the clipboard now
                self.lost = True
        elif obj == self.device:
            if opcode == 2:  # finished: the seat is gone
                self.lost = True

    def _serve(self, mime: str, fd: int) -> None:
        """Each reader gets its own thread, so a hung one cannot stall the helper or freeze clients like
        cosmic-files (#2136). Giving up looks like the end of the data to the reader: only a long time without
        progress counts, and a new reader is turned away only when MAX_WRITERS others are being served."""
        if not _writer_sem.acquire(blocking=False):
            try:
                os.close(fd)
            except OSError:
                pass
            return

        def write():
            try:
                os.set_blocking(fd, False)
                left = memoryview(self.offers.get(mime, b""))
                while left:
                    if not select.select([], [fd], [], STALL_TIMEOUT)[1]:
                        break
                    try:
                        wrote = os.write(fd, left)
                    except BlockingIOError:
                        continue
                    if wrote <= 0:
                        break
                    left = left[wrote:]
            except OSError:
                pass  # it closed the pipe early
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
                _writer_sem.release()
        t = threading.Thread(target=write, daemon=True)
        t.start()
        self.writers = [w for w in self.writers if w.is_alive()]
        self.writers.append(t)

    def own(self) -> None:
        manager = next((m for m in MANAGERS if m in self.globals), None)
        if manager is None:
            raise Refused(UNSUPPORTED)
        if "wl_seat" not in self.globals:
            raise Refused("the compositor has no seat")
        seat, man = self.bind("wl_seat"), self.bind(manager)
        self.device, self.source = self.new_id(), self.new_id()
        self.send(man, 1, struct.pack("=II", self.device, seat))
        self.send(man, 0, struct.pack("=I", self.source))
        for mime in self.offers:
            self.send(self.source, 0, self.string(mime))
        self.send(self.device, 0, struct.pack("=I", self.source))
        self.roundtrip()
        if self.lost:
            raise Refused("another program took the clipboard")


# ---------------- native ext-data-control / wlr-data-control read & clear ----------------

class _DataReader(Connection):
    """Short-lived data-control client for list_types / read / clear (no wl-paste subprocess)."""

    def __init__(self, primary: bool = False, timeout: float = 2.0):
        self.primary = primary
        self.device = 0
        self.offers: dict[int, list[str]] = {}
        self.sel_offer: int | None = None
        self.got_sel = False
        super().__init__(timeout)

    def event(self, obj: int, opcode: int, args: bytes) -> None:
        if obj == self.device:
            if opcode == 0 and len(args) >= 4:  # data_offer(new_id)
                oid = struct.unpack_from("=I", args, 0)[0]
                self.offers[oid] = []
            elif opcode == (3 if self.primary else 1):  # primary_selection / selection
                self.sel_offer = struct.unpack_from("=I", args, 0)[0] if len(args) >= 4 else 0
                self.got_sel = True
        elif obj in self.offers and opcode == 0 and len(args) >= 4:  # offer(mime_type)
            mime, _ = self.unpack_string(args, 0)
            self.offers[obj].append(mime)

    def _bind_device(self) -> int:
        manager = next((m for m in MANAGERS if m in self.globals), None)
        if manager is None:
            raise Refused(UNSUPPORTED)
        if "wl_seat" not in self.globals:
            raise Refused("the compositor has no seat")
        seat, _ = self.bind_version("wl_seat", 1)
        man, version = self.bind_version(manager, 2 if manager == MANAGERS[1] else 1)
        if self.primary and manager == MANAGERS[1] and version < 2:
            raise Refused(f"the compositor's {manager} is version {version}: it has no primary selection")
        self.device = self.new_id()
        self.send(man, 1, struct.pack("=II", self.device, seat))  # get_data_device
        self.roundtrip()
        # A second roundtrip ensures any offer mime events queued right after data_offer arrived.
        self.roundtrip()
        return self.sel_offer or 0

    def receive(self, offer: int, mime: str, deadline: float, room: int | None = None) -> bytes:
        """The bytes of one type. TimeoutError past the deadline, Refused over room (MAX_READ_BYTES) bytes."""
        room = MAX_READ_BYTES if room is None else room
        r_fd, w_fd = os.pipe()
        try:
            self.send(offer, 0, self.string(mime), fds=[w_fd])  # receive(mime_type, fd)
            os.close(w_fd)
            w_fd = -1
            os.set_blocking(r_fd, False)
            chunks: list[bytes] = []
            total = 0
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0 or not select.select([r_fd], [], [], rem)[0]:
                    raise TimeoutError("timed out reading Wayland clipboard")
                try:
                    data = os.read(r_fd, 65536)
                except BlockingIOError:
                    continue
                if not data:
                    return b"".join(chunks)
                total += len(data)
                if total > room:
                    raise Refused(f"clipboard content exceeds {MAX_READ_BYTES} bytes")
                chunks.append(data)
        finally:
            if w_fd >= 0:
                os.close(w_fd)
            os.close(r_fd)


def data_control_supported(timeout: float = 1.5) -> bool | None:
    """True when the compositor exposes ext_data_control_manager_v1 or zwlr_data_control_manager_v1,
    False when it answered without them, None when it could not be asked."""
    try:
        c = Connection(timeout)
    except (Refused, OSError):
        return None
    try:
        return any(m in c.globals for m in MANAGERS) and "wl_seat" in c.globals
    finally:
        c.close()


def data_control_list_types(primary: bool = False, timeout: float = 2.0) -> list[str]:
    """List MIME types offered by the current Wayland selection (or primary selection)."""
    c = _DataReader(primary=primary, timeout=timeout)
    try:
        offer = c._bind_device()
        return list(c.offers.get(offer, ())) if offer else []
    finally:
        c.close()


def data_control_read(mime: str, primary: bool = False, timeout: float = 2.0) -> bytes:
    """Read raw bytes of `mime` from the current Wayland selection."""
    c = _DataReader(primary=primary, timeout=timeout)
    try:
        offer = c._bind_device()
        if not offer or mime not in c.offers.get(offer, ()):
            raise Refused(f"selection has no type {mime!r}")
        return c.receive(offer, mime, time.monotonic() + timeout)
    finally:
        c.close()


def data_control_save(prefer: Sequence[str], secret: str, skip: Collection[str] = (),
                      timeout: float = 3.0) -> tuple[dict[str, bytes], list[str]]:
    """The clipboard to put back later: ({type: bytes}, [types that could not be read]). The main type (the
    first of prefer that is offered, else the first offered) must be readable, or this raises; the rest share
    one more timeout. ({}, []) when empty, ({secret: b""}, []) without reading when that type is offered.
    Next to image/png other image types are left out: the same picture, often huge."""
    c = _DataReader(timeout=timeout)
    try:
        offer = c._bind_device()
        types = [t for t in dict.fromkeys(c.offers.get(offer, ())) if t not in skip]
        if secret in types:
            return {secret: b""}, []
        if not types:
            return {}, []
        main = next((t for t in prefer if t in types), types[0])
        got = {main: c.receive(offer, main, time.monotonic() + timeout)}
        lost = [] if got[main] else [main]  # nothing came: its owner may have turned us away
        deadline = time.monotonic() + timeout
        for t in types:
            if t == main or (main == "image/png" and t.startswith("image/")):
                continue
            try:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                got[t] = c.receive(offer, t, deadline, MAX_READ_BYTES - sum(map(len, got.values())))
            except (TimeoutError, Refused):
                lost.append(t)
        c.roundtrip()
        if c.sel_offer != offer:
            raise Refused("the clipboard changed while it was being read")
        return got, lost
    finally:
        c.close()


def data_control_clear(primary: bool = False, timeout: float = 2.0) -> None:
    """Clear the current Wayland selection (or primary selection)."""
    c = _DataReader(primary=primary, timeout=timeout)
    try:
        c._bind_device()
        op = 2 if primary else 0  # set_primary_selection / set_selection
        c.send(c.device, op, struct.pack("=I", 0))
        c.roundtrip()
    finally:
        c.close()


def serve() -> None:
    line = bytearray()
    while not line.endswith(b"\n"):  # nothing follows the line until "ready" is printed
        chunk = os.read(0, 1 << 20)
        if not chunk:
            return
        line += chunk
    offers = {k: v.encode() if isinstance(v, str) else base64.b64decode(v["b64"])
              for k, v in json.loads(line)["offers"].items()}
    c, kept = None, False
    try:
        c = Client(offers)
        c.own()
        print("ready", flush=True)
        while not c.lost:
            ready = select.select([c.sock] if kept else [c.sock, 0], [], [])[0]
            if c.sock in ready:
                c.pump()
            if 0 in ready and not c.lost:
                asked = os.read(0, 4096)
                if not asked:
                    break
                c.roundtrip()
                if not c.lost:
                    print("yes", flush=True)
                    if b"keep" in asked:
                        kept = True
                        os.chdir("/")  # hold no directory and no pipe of the program that started us
                        null = os.open(os.devnull, os.O_RDWR)
                        os.dup2(null, 0)
                        os.dup2(null, 1)
                        os.close(null)
    except (Refused, OSError) as e:
        print(f"error: {e if isinstance(e, Refused) else f'cannot talk to the compositor ({e})'}", flush=True)
    # let readers that already began finish; nobody waits for a kept helper
    end = time.monotonic() + (STALL_TIMEOUT if kept else 0.5)
    for t in c.writers if c else ():
        t.join(max(0.0, end - time.monotonic()))


if __name__ == "__main__":
    serve()
