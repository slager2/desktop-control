"""X11 screen capture keeps one mss instance per thread: recreated after an error or when the
screen layout changes; monitor entries read by key or by attribute (mss 11 objects)."""
import threading
import types

import pytest

from desktop_control.backends.x11 import X11Backend, mon_dict


class FakeShot:
    size = (2, 1)
    bgra = b"\x00\x00\xff\x00" * 2


class FakeMSS:
    made, closed = [], []
    fail_next = 0
    mons = [{"left": 0, "top": 0, "width": 100, "height": 50, "name": "x"}]

    def __init__(self):
        FakeMSS.made.append(self)

    @property
    def monitors(self):
        return FakeMSS.mons

    def grab(self, box):
        if FakeMSS.fail_next:
            FakeMSS.fail_next -= 1
            raise RuntimeError("XGetImage failed")
        return FakeShot()

    def close(self):
        FakeMSS.closed.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeXL:
    alive = True
    size = (100, 50)

    def root_size(self):
        return self.size


@pytest.fixture
def b():
    FakeMSS.made, FakeMSS.closed, FakeMSS.fail_next = [], [], 0
    be = X11Backend.__new__(X11Backend)
    be._mss_cls = FakeMSS
    be._xl = FakeXL()
    return be


def test_grab_reuses_one_instance(b):
    for _ in range(3):
        img = b.grab(0, 0, 2, 1)
    assert img.size == (2, 1) and img.getpixel((0, 0)) == (255, 0, 0)
    assert len(FakeMSS.made) == 1 and FakeMSS.closed == []


def test_grab_recreates_after_error_and_retries_once(b):
    b.grab(0, 0, 2, 1)
    FakeMSS.fail_next = 1
    assert b.grab(0, 0, 2, 1).size == (2, 1)
    assert len(FakeMSS.made) == 2 and FakeMSS.closed == [FakeMSS.made[0]]
    FakeMSS.fail_next = 2
    with pytest.raises(RuntimeError):
        b.grab(0, 0, 2, 1)


def test_layout_change_recreates(b):
    assert b.monitors() == [{"left": 0, "top": 0, "width": 100, "height": 50}]
    b.grab(0, 0, 2, 1)
    assert len(FakeMSS.made) == 1
    b._xl.size = (200, 50)
    FakeMSS.mons = [{"left": 0, "top": 0, "width": 200, "height": 50}]
    try:
        assert b.monitors()[0]["width"] == 200
        b.grab(0, 0, 2, 1)
        assert len(FakeMSS.made) == 2
    finally:
        FakeMSS.mons = [{"left": 0, "top": 0, "width": 100, "height": 50, "name": "x"}]


def test_without_xlib_monitors_are_read_fresh(b):
    b._xl = None
    b.monitors()
    b.monitors()
    assert len(FakeMSS.made) == 2 and len(FakeMSS.closed) == 2
    b.grab(0, 0, 2, 1)
    b.grab(0, 0, 2, 1)
    assert len(FakeMSS.made) == 3  # grabs still share one


def test_one_instance_per_thread(b):
    b.grab(0, 0, 2, 1)
    t = threading.Thread(target=lambda: b.grab(0, 0, 2, 1))
    t.start()
    t.join()
    b.grab(0, 0, 2, 1)
    assert len(FakeMSS.made) == 2


def test_mon_dict_by_key_or_attribute():
    want = {"left": 1, "top": 2, "width": 3, "height": 4}
    assert mon_dict({**want, "is_primary": True}) == want
    assert mon_dict(types.SimpleNamespace(**want, name="HDMI-1")) == want
