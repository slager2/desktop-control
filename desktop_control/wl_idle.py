"""Wayland user idle tracking via ext-idle-notify-v1 version 2, which ignores idle inhibitors.
Version 1 is refused: a playing video inhibits idling, and that looks like a human at work.

Runs a tiny daemon thread listening on a dedicated Wayland socket for `idled` / `resumed` events
from ext_idle_notifier_v1 so WaylandBackend.idle_ms() can detect human keyboard AND mouse activity."""
from __future__ import annotations

import os
import select
import struct
import threading
import time

from .wl_wire import Connection, Refused

IDLE_NOTIFIER = "ext_idle_notifier_v1"


class IdleUnsupported(Exception):
    """The compositor does not advertise a usable ext_idle_notifier_v1."""


class IdleTrackerState:
    """Pure state machine for ext_idle_notification_v1 events (unit-testable with a fake clock)."""

    def __init__(self, timeout_ms: int, clock=time.monotonic):
        self.timeout_ms = timeout_ms
        self._clock = clock
        now = clock()
        self.started = now  # when the compositor got the request
        self.seen_event = False
        self.is_idle = False
        self.seen_input = False  # since the request: only then is the time of the last input known
        self.idle_since = now

    def on_idled(self) -> None:
        now = self._clock()
        if (now - self.started) * 1000 >= 3 * self.timeout_ms:
            self.seen_input = True  # it came late: somebody was at work meanwhile
        self.seen_event = True
        self.is_idle = True
        self.idle_since = now - self.timeout_ms / 1000.0

    def on_resumed(self) -> None:
        self.seen_event = self.seen_input = True
        self.is_idle = False

    def idle_ms(self) -> int | None:
        now = self._clock()
        if not self.seen_event:
            # `idled` comes timeout_ms after the last input, or after the request: well past that, somebody is
            # at work. Before it nothing is known (0 would be a false "human active" at the start).
            return 0 if (now - self.started) * 1000 >= 3 * self.timeout_ms else None
        if self.is_idle:
            if not self.seen_input:
                return None  # idle ever since the request; how long before it is not known
            return max(self.timeout_ms, round((now - self.idle_since) * 1000))
        return 0


class WaylandIdle(Connection):
    def __init__(self, timeout_ms: int = 200, conn_timeout: float = 2.0):
        self.state = IdleTrackerState(timeout_ms)
        self.notif_id = 0
        self.closed = False
        self.version = 0
        self._lock = threading.Lock()
        self._fd_lock = threading.Lock()
        self._fds_open = True
        self._wake_r, self._wake_w = os.pipe()
        try:
            super().__init__(conn_timeout)
            if IDLE_NOTIFIER not in self.globals or "wl_seat" not in self.globals:
                raise IdleUnsupported(f"missing {IDLE_NOTIFIER} or wl_seat")
            if max(v for i, _, v in self.global_list if i == IDLE_NOTIFIER) < 2:
                raise IdleUnsupported(f"{IDLE_NOTIFIER} is only v1, which takes a playing video for a human")
            mgr, self.version = self.bind_version(IDLE_NOTIFIER, 2)
            seat, _ = self.bind_version("wl_seat", 5)
            self.notif_id = self.new_id()
            # op 2 = get_input_idle_notification, which ignores idle inhibitors
            self.send(mgr, 2, struct.pack("=III", self.notif_id, timeout_ms, seat))
            self.roundtrip()
            self.state.started = time.monotonic()
        except BaseException:
            self._close_fds()
            raise
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def event(self, obj: int, opcode: int, args: bytes) -> None:
        if obj != self.notif_id:
            return
        with self._lock:
            if opcode == 0:
                self.state.on_idled()
            elif opcode == 1:
                self.state.on_resumed()

    def _loop(self) -> None:
        try:
            while not self.closed:
                r, _, _ = select.select([self.sock, self._wake_r], [], [])
                if self._wake_r in r:
                    break
                if self.sock in r:
                    self.pump()
        except (Refused, OSError, ValueError):
            pass
        finally:
            self._close_fds()

    def idle_ms(self) -> int | None:
        if self.closed:
            return None
        with self._lock:
            return self.state.idle_ms()

    def _close_fds(self) -> None:
        """Once, by whoever is last to use them: the thread, or __init__ when there is no thread."""
        self.closed = True
        with self._fd_lock:
            if not self._fds_open:
                return
            self._fds_open = False
            os.close(self._wake_w)
            os.close(self._wake_r)
        if hasattr(self, "sock"):  # not when there was nowhere to connect to
            self.close()

    def stop(self) -> None:
        self.closed = True
        with self._fd_lock:
            if self._fds_open:
                os.write(self._wake_w, b"x")
        self._thread.join(timeout=0.5)
