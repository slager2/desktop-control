"""Direct Linux /dev/uinput pointer and keyboard (pure Python stdlib, no dotool/ydotoold needed).

Creates two lazy virtual input devices only when first needed:
  - absolute pointer (ABS_X/ABS_Y 0..65535, BTN_LEFT/RIGHT/MIDDLE, REL_WHEEL/REL_HWHEEL)
  - keyboard (EV_KEY codes 1..248)
"""
from __future__ import annotations

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
import os
import select
import struct
import threading
import time

# Linux ioctl encoding (asm-generic/ioctl.h)
_IOC_WRITE = 1
_UINPUT_BASE = ord("U")


def _ioc(direction: int, ioc_type: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ioc_type << 8) | nr


UI_DEV_CREATE = _ioc(0, _UINPUT_BASE, 1, 0)
UI_DEV_DESTROY = _ioc(0, _UINPUT_BASE, 2, 0)
UI_DEV_SETUP = _ioc(_IOC_WRITE, _UINPUT_BASE, 3, 92)       # struct uinput_setup (8 + 80 + 4)
UI_ABS_SETUP = _ioc(_IOC_WRITE, _UINPUT_BASE, 4, 28)       # struct uinput_abs_setup (2 + 2 + 24)
UI_SET_EVBIT = _ioc(_IOC_WRITE, _UINPUT_BASE, 100, 4)
UI_SET_KEYBIT = _ioc(_IOC_WRITE, _UINPUT_BASE, 101, 4)
UI_SET_RELBIT = _ioc(_IOC_WRITE, _UINPUT_BASE, 102, 4)
UI_SET_ABSBIT = _ioc(_IOC_WRITE, _UINPUT_BASE, 103, 4)

# linux/input-event-codes.h
EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03
SYN_REPORT = 0x00

ABS_X = 0x00
ABS_Y = 0x01
ABS_MAX = 65535

REL_HWHEEL = 0x06
REL_WHEEL = 0x08

BUTTONS = {"left": 0x110, "right": 0x111, "middle": 0x112}  # BTN_LEFT, BTN_RIGHT, BTN_MIDDLE
BUS_VIRTUAL = 0x06

UINPUT_PATH = "/dev/uinput"
CLICK_HOLD = 0.04  # s a click holds the button: libinput debounces changes less than 25 ms apart
INIT_DELAY = float(os.environ.get("DESKTOP_UINPUT_DELAY", os.environ.get("DESKTOP_DOTOOL_DELAY", "0.5")))


class UInputError(RuntimeError):
    """Could not open, configure, or write to /dev/uinput."""


def abs_coords(x: int, y: int, root: dict) -> tuple[int, int]:
    """Map virtual desktop pixel (x, y) into clamped ABS_X/ABS_Y [0, 65535]."""
    w = max(1, int(root["width"]))
    h = max(1, int(root["height"]))
    fx = min(1.0, max(0.0, (x - int(root["left"])) / max(1, w - 1)))
    fy = min(1.0, max(0.0, (y - int(root["top"])) / max(1, h - 1)))
    return round(fx * ABS_MAX), round(fy * ABS_MAX)


def pack_event(ev_type: int, code: int, value: int) -> bytes:
    """Pack a Linux 64-bit struct input_event (struct timeval = 16 bytes + u16 + u16 + s32 = 24 bytes)."""
    return struct.pack("=qqHHi", 0, 0, ev_type, code, value)


def _setup_packet(name: bytes, product: int) -> bytes:
    return struct.pack("=HHHH80sI", BUS_VIRTUAL, 0x1234, product, 1, name[:79], 0)


def _abs_setup_packet(code: int, maximum: int) -> bytes:
    return struct.pack("=HHiiiiii", code, 0, 0, 0, maximum, 0, 0, 0)


class UInputDevice:
    def __init__(self, path: str = UINPUT_PATH, init_delay: float = INIT_DELAY):
        self._path = path
        self._init_delay = init_delay
        self._ptr_fd: int | None = None
        self._kbd_fd: int | None = None
        self._held_buttons: set[str] = set()
        self._held_keys: set[int] = set()
        self._abs: tuple[int, int] | None = None  # the last ABS_X/ABS_Y the kernel has; None: not known
        self._lock = threading.Lock()

    def _open_fd(self) -> int:
        if fcntl is None or not hasattr(os, "O_NONBLOCK"):
            raise UInputError("/dev/uinput requires Linux")
        try:
            return os.open(self._path, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as e:
            raise UInputError(f"cannot open {self._path}: {e}")

    def _ensure_pointer(self) -> int:
        if self._ptr_fd is not None:
            return self._ptr_fd
        fd = self._open_fd()
        try:
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_SYN)
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
            for code in BUTTONS.values():
                fcntl.ioctl(fd, UI_SET_KEYBIT, code)
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_ABS)
            fcntl.ioctl(fd, UI_SET_ABSBIT, ABS_X)
            fcntl.ioctl(fd, UI_SET_ABSBIT, ABS_Y)
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_REL)
            fcntl.ioctl(fd, UI_SET_RELBIT, REL_WHEEL)
            fcntl.ioctl(fd, UI_SET_RELBIT, REL_HWHEEL)
            fcntl.ioctl(fd, UI_ABS_SETUP, _abs_setup_packet(ABS_X, ABS_MAX))
            fcntl.ioctl(fd, UI_ABS_SETUP, _abs_setup_packet(ABS_Y, ABS_MAX))
            fcntl.ioctl(fd, UI_DEV_SETUP, _setup_packet(b"desktop-control pointer", 0x5678))
            fcntl.ioctl(fd, UI_DEV_CREATE)
        except OSError as e:
            os.close(fd)
            raise UInputError(f"failed to create virtual pointer: {e}")
        self._ptr_fd = fd
        self._abs = (0, 0)  # what a new device starts with
        if self._init_delay > 0:
            time.sleep(self._init_delay)
        return fd

    def _ensure_keyboard(self) -> int:
        if self._kbd_fd is not None:
            return self._kbd_fd
        fd = self._open_fd()
        try:
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_SYN)
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
            for code in range(1, 249):
                fcntl.ioctl(fd, UI_SET_KEYBIT, code)
            fcntl.ioctl(fd, UI_DEV_SETUP, _setup_packet(b"desktop-control keyboard", 0x5679))
            fcntl.ioctl(fd, UI_DEV_CREATE)
        except OSError as e:
            os.close(fd)
            raise UInputError(f"failed to create virtual keyboard: {e}")
        self._kbd_fd = fd
        if self._init_delay > 0:
            time.sleep(self._init_delay)
        return fd

    @staticmethod
    def _emit(fd: int, *events: tuple[int, int, int]) -> None:
        buf = b"".join(pack_event(t, c, v) for t, c, v in events) + pack_event(EV_SYN, SYN_REPORT, 0)
        view = memoryview(buf)
        deadline = time.monotonic() + 1.0
        while view:
            try:
                wrote = os.write(fd, view)
            except BlockingIOError:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise UInputError("uinput write timed out (EAGAIN)")
                select.select([], [fd], [], rem)
                continue
            except OSError as e:
                raise UInputError(f"uinput write failed: {e}")
            if wrote <= 0:
                raise UInputError("uinput write returned 0 bytes")
            view = view[wrote:]

    def _drop(self, attr: str) -> None:
        """Destroy one device ("_ptr_fd" or "_kbd_fd"); the next use makes a new one. The kernel lets go of
        every key and button of a device that goes away."""
        fd = getattr(self, attr)
        setattr(self, attr, None)
        (self._held_buttons if attr == "_ptr_fd" else self._held_keys).clear()
        if fd is None:
            return
        try:
            fcntl.ioctl(fd, UI_DEV_DESTROY)
        except (OSError, AttributeError):
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def _send(self, attr: str, *events: tuple[int, int, int]) -> None:
        """_emit to an open device. A device that does not take events any more is dropped."""
        fd = getattr(self, attr)
        if fd is None:
            raise UInputError("the virtual device was closed")
        try:
            self._emit(fd, *events)
        except UInputError as e:
            if isinstance(e.__context__, OSError) and not isinstance(e.__context__, BlockingIOError):
                self._drop(attr)
            raise

    def _button_up(self, name: str) -> None:
        if name not in self._held_buttons and self._ptr_fd is None:
            return  # went away with its device
        try:
            self._send("_ptr_fd", (EV_KEY, BUTTONS[name], 0))
        except UInputError:
            self._drop("_ptr_fd")  # the only way left to let the button go
            raise
        self._held_buttons.discard(name)

    def _keys_up(self, codes: list[int]) -> None:
        """Release codes, the last one first."""
        for c in reversed(codes):
            if self._kbd_fd is None:
                return  # went away with their device
            try:
                self._send("_kbd_fd", (EV_KEY, c, 0))
            except UInputError:
                self._drop("_kbd_fd")
                raise
            self._held_keys.discard(c)

    def _keys_down(self, codes: list[int]) -> None:
        for i, c in enumerate(codes):
            self._held_keys.add(c)
            try:
                self._send("_kbd_fd", (EV_KEY, c, 1))
            except BaseException:
                self._keys_up(codes[:i + 1])
                raise

    def move(self, x: int, y: int, root: dict) -> None:
        ax, ay = abs_coords(x, y, root)
        with self._lock:
            self._ensure_pointer()
            if self._abs is None or self._abs == (ax, ay):
                # The kernel drops a value that did not change, and the human may have moved the mouse
                # since: go to a neighbouring value (far less than a pixel away) first.
                self._abs = None
                self._send("_ptr_fd", (EV_ABS, ABS_X, ax + 1 if ax < ABS_MAX else ax - 1),
                           (EV_ABS, ABS_Y, ay + 1 if ay < ABS_MAX else ay - 1))
            self._abs = None
            self._send("_ptr_fd", (EV_ABS, ABS_X, ax), (EV_ABS, ABS_Y, ay))
            self._abs = (ax, ay)

    def button(self, name: str, down: bool) -> None:
        code = BUTTONS.get(name)
        if code is None:
            raise UInputError(f"unknown button {name!r}")
        with self._lock:
            if not down:
                self._button_up(name)
                return
            self._ensure_pointer()
            self._held_buttons.add(name)
            try:
                self._send("_ptr_fd", (EV_KEY, code, 1))
            except BaseException:
                self._button_up(name)
                raise

    def click(self, name: str, count: int = 1, check_stop=None) -> None:
        code = BUTTONS.get(name)
        if code is None:
            raise UInputError(f"unknown button {name!r}")
        with self._lock:
            self._ensure_pointer()
            for i in range(max(1, min(count, 3))):
                if i:
                    time.sleep(0.05)
                if check_stop is not None:
                    check_stop()
                self._held_buttons.add(name)  # before pressing: a half-done press is released too
                try:
                    self._send("_ptr_fd", (EV_KEY, code, 1))
                    time.sleep(CLICK_HOLD)
                finally:
                    self._button_up(name)

    def scroll(self, direction: str, notches: int, check_stop=None) -> None:
        spec = {"up": (REL_WHEEL, 1), "down": (REL_WHEEL, -1),
                "left": (REL_HWHEEL, -1), "right": (REL_HWHEEL, 1)}.get(direction)
        if spec is None:
            raise UInputError(f"unknown scroll direction {direction!r}")
        code, value = spec
        with self._lock:
            self._ensure_pointer()
            for _ in range(max(1, min(notches, 30))):
                if check_stop is not None:
                    check_stop()
                self._send("_ptr_fd", (EV_REL, code, value))
                time.sleep(0.02)

    def key_combo(self, codes: list[int]) -> None:
        with self._lock:
            self._ensure_keyboard()
            self._keys_down(codes)
            try:
                time.sleep(0.01)
            finally:
                self._keys_up(codes)

    def keys_down(self, codes: list[int]) -> None:
        with self._lock:
            self._ensure_keyboard()
            self._keys_down(codes)

    def keys_up(self, codes: list[int]) -> None:
        with self._lock:
            self._keys_up(codes)

    def release_all(self) -> None:
        """Let go of everything held. Never raises: a device that cannot release is destroyed instead."""
        got = self._lock.acquire(timeout=0.3)
        try:
            for name in sorted(self._held_buttons):
                try:
                    self._button_up(name)
                except UInputError:
                    break
            try:
                self._keys_up(sorted(self._held_keys))
            except UInputError:
                pass
        finally:
            if got:
                self._lock.release()

    def close(self) -> None:
        self.release_all()
        with self._lock:
            for attr in ("_ptr_fd", "_kbd_fd"):
                self._drop(attr)
