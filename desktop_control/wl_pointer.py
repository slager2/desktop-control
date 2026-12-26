"""A virtual mouse through zwlr_virtual_pointer_v1 (sway and other wlroots compositors): absolute
moves, buttons and wheel notches that reach the windows like those of a real mouse.

`swaymsg seat - cursor set` only warps the picture: with a button held no window sees a motion, and
its button4..7 presses are not wheel events. Every action here ends with a round trip, so when it
returns the compositor has handled it, and its refusal is an error. No subprocess, no /dev/uinput.
"""
from __future__ import annotations

import struct
import threading
import time

from .wl_wire import Connection, Refused

MANAGER = "zwlr_virtual_pointer_manager_v1"
TIMEOUT = 2.0  # s to wait for the compositor
BUTTONS = {"left": 0x110, "right": 0x111, "middle": 0x112}  # BTN_LEFT...
# axis (0 vertical, 1 horizontal) and sign: positive is down / right
WHEEL = {"up": (0, -1), "down": (0, 1), "left": (1, -1), "right": (1, 1)}
NOTCH = 15  # what one wheel notch scrolls, in the units libinput uses


class Unsupported(Exception):
    """The compositor does not list the protocol."""


class PointerError(Exception):
    """An action was not confirmed by the compositor. The connection is closed."""


class VirtualPointer:
    def __init__(self):
        """Raises Unsupported, or PointerError when there is no compositor to talk to."""
        self.held: set[str] = set()
        self.closed = False
        self._lock = threading.Lock()
        try:
            self._c = Connection(TIMEOUT)
        except (Refused, OSError) as e:
            raise PointerError(f"cannot talk to the compositor ({e})")
        try:
            if MANAGER not in self._c.globals or "wl_seat" not in self._c.globals:
                raise Unsupported
            seat, manager = self._c.bind("wl_seat"), self._c.bind(MANAGER)
            self._ptr = self._c.new_id()
            self._c.send(manager, 0, struct.pack("=II", seat, self._ptr))
            self._c.roundtrip()
        except (Refused, OSError) as e:
            self._c.sock.close()
            raise PointerError(f"no virtual mouse: {e}")
        except Unsupported:
            self._c.sock.close()
            raise

    @staticmethod
    def _now() -> int:
        return int(time.monotonic() * 1000) & 0xffffffff

    def _do(self, *requests: tuple[int, bytes]) -> None:
        """Send requests and wait until they are handled."""
        with self._lock:
            if self.closed:
                raise PointerError("the virtual mouse is closed")
            try:
                for opcode, args in requests:
                    self._c.send(self._ptr, opcode, args)
                self._c.roundtrip()
            except (Refused, OSError) as e:
                self._drop()
                raise PointerError(f"the compositor did not confirm the mouse action: {e or type(e).__name__}")

    def _drop(self) -> None:
        """Give the connection up. Nothing may stay pressed: try to release first."""
        if not self.closed:
            self._send_release()
            if self.held:
                time.sleep(0.05)  # a closed connection drops what the compositor has not read yet
            self.closed = True
            self._c.sock.close()

    def _send_release(self) -> None:
        try:
            for b in sorted(self.held):
                self._c.send(self._ptr, 2, struct.pack("=III", self._now(), BUTTONS[b], 0))
            self._c.send(self._ptr, 4)
        except OSError:
            pass

    def move(self, x: int, y: int, width: int, height: int) -> None:
        """To pixel (x, y) of the whole layout, counted from its top-left corner."""
        x, y = min(max(x, 0), width - 1), min(max(y, 0), height - 1)
        self._do((1, struct.pack("=IIIII", self._now(), x, y, width, height)), (4, b""))

    def button(self, button: str, down: bool) -> None:
        if down:
            self.held.add(button)  # before sending: a press without an answer is released too
        self._do((2, struct.pack("=III", self._now(), BUTTONS[button], int(down))), (4, b""))
        if not down:
            self.held.discard(button)

    def scroll(self, direction: str, notches: int) -> None:
        axis, sign = WHEEL[direction]
        for _ in range(notches):
            self._do((5, struct.pack("=I", 0)),  # source: a wheel
                     (7, struct.pack("=IIii", self._now(), axis, sign * NOTCH * 256, sign)), (4, b""))

    def release(self) -> None:
        """Release what is held and close. For shutdown, also from a signal handler that interrupted an
        action (then the lock never comes free: send without waiting for the answer). Never raises."""
        got = self._lock.acquire(timeout=0.3)
        try:
            if not self.closed:
                self._send_release()
                if got:
                    self._c.roundtrip()  # a closed connection drops what the compositor has not read yet
                else:
                    time.sleep(0.05)
        except (Refused, OSError):
            pass
        finally:
            self.held.clear()
            self.closed = True
            self._c.sock.close()
            if got:
                self._lock.release()
