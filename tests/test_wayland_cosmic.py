"""Unit tests for Pop!_OS COSMIC Wayland support: wl_wire, wl_capture, wl_cosmic, wl_idle, uinput,
and WaylandBackend(compositor='cosmic'). No real display or /dev/uinput access."""
from __future__ import annotations

import struct

import pytest
from PIL import Image
from test_wayland import _fail_run, _stub_doctor_env, make, no_real_processes  # noqa: F401

from desktop_control import app_rules, apps, desktop_entry, uinput, wl_capture, wl_clip_owner, wl_cosmic, wl_idle, wl_wire
from desktop_control.backends import wayland as wl
from desktop_control.backends.base import BackendError

COSMIC_RANDR_KDL_SAMPLE = """
output "eDP-1" enabled=#true {
  description model="Panel\\"A"
  position 0 0
  scale 1.00
  transform "normal"
  modes {
    mode 2560 1600 165000 preferred=#true
    mode 1920 1200 165000 current=#true
  }
}
output "HDMI-A-1" enabled=#true {
  position -1440 0
  scale 1.50
  transform "flipped-90"
  modes {
    mode 3840 2160 60000 current=#true
  }
}
output "DP-1" enabled=#false {
  position 1920 0
  scale 1.00
  modes {
    mode 1920 1080 60000 current=#true
  }
}
"""

COSMIC_RANDR_SAMPLE = """
eDP-1 (enabled)
  Model:
  Physical Size: 300 x 190 mm
  Position: 0,0
  Scale: 100%
  Transform: normal
  Adaptive Sync Support: true

  Modes:
    2560x1600 @ 165.000 Hz (preferred)
    1920x1200 @ 165.000 Hz (current)

HDMI-A-1 (enabled)
  Position: 1920,0
  Scale: 150%
  Transform: 90

  Modes:
    3840x2160 @ 60.000 Hz (current)

DP-1 (disabled)
  Position: 0,0
  Scale: 100%
  Modes:
    1920x1080 @ 60.000 Hz (current)
"""


# ---------------- wl_wire ----------------

def test_wl_wire_string_pack_unpack():
    for s in ("", "a", "abcd", "wl_output", "привет"):
        packed = wl_wire.Connection.string(s)
        assert len(packed) % 4 == 0
        got, off = wl_wire.Connection.unpack_string(packed, 0)
        assert got == s and off == len(packed)


def test_wl_wire_global_list_and_bind_version():
    c = wl_wire.Connection.__new__(wl_wire.Connection)
    c.next_id = 2
    c.registry = 2
    c.globals = {}
    c.global_list = []
    c.callbacks = set()
    c.synced = 0
    c.fds = []
    sent = []
    c.send = lambda obj, op, args=b"", fds=(): sent.append((obj, op, args, fds))

    for gname, iface, ver in ((10, "wl_output", 4), (11, "wl_output", 4), (20, "ext_idle_notifier_v1", 2)):
        payload = struct.pack("=I", gname) + wl_wire.Connection.string(iface) + struct.pack("=I", ver)
        c._dispatch(c.registry, 0, payload)

    assert c.globals["wl_output"] == 10
    assert len(c.global_list) == 3
    oid1, bv1 = c.bind_version("wl_output", 4, name=11)
    assert bv1 == 4
    assert struct.unpack_from("=I", sent[-1][2], 0)[0] == 11
    oid2, bv2 = c.bind_version("ext_idle_notifier_v1", 5)
    assert bv2 == 2 and oid2 != oid1
    with pytest.raises(KeyError):
        c.bind_version("does_not_exist", 1)


@pytest.mark.skipif(not hasattr(wl_wire.socket, "SCM_RIGHTS"), reason="SCM_RIGHTS requires POSIX")
def test_wl_wire_send_with_fds_uses_sendmsg():
    class FakeSock:
        def __init__(self):
            self.calls = []

        def sendmsg(self, buffers, ancdata):
            self.calls.append((buffers, ancdata))
            return len(buffers[0])

    c = wl_wire.Connection.__new__(wl_wire.Connection)
    c.sock = FakeSock()
    c.send(3, 1, struct.pack("=II", 4, 4096), fds=[7])
    assert len(c.sock.calls) == 1
    bufs, anc = c.sock.calls[0]
    assert len(bufs[0]) == 16
    assert anc[0][0] == wl_wire.socket.SOL_SOCKET and anc[0][1] == wl_wire.socket.SCM_RIGHTS


# ---------------- wl_capture ----------------

@pytest.mark.parametrize("fmt,pixel,expected", [
    (wl_capture.WL_SHM_XRGB8888, bytes((10, 20, 30, 0)), (30, 20, 10)),
    (wl_capture.WL_SHM_ARGB8888, bytes((10, 20, 30, 255)), (30, 20, 10)),
    (wl_capture.DRM_XBGR8888, bytes((30, 20, 10, 0)), (30, 20, 10)),
    (wl_capture.DRM_ABGR8888, bytes((30, 20, 10, 255)), (30, 20, 10)),
])
def test_shm_to_image_formats(fmt, pixel, expected):
    buf = pixel * 6
    img = wl_capture.shm_to_image(buf, 3, 2, fmt)
    assert img.size == (3, 2) and img.getpixel((1, 1)) == expected


def test_shm_to_image_transforms():
    # 2x2 image with 4 distinct colors: [[A, B], [C, D]]
    A, B, C, D = (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)
    src = Image.new("RGB", (2, 2))
    src.putdata([A, B, C, D])

    def forward(img, t):
        if t == 0:
            return img
        if t == 1:
            return img.transpose(Image.ROTATE_90)
        if t == 2:
            return img.transpose(Image.ROTATE_180)
        if t == 3:
            return img.transpose(Image.ROTATE_270)
        if t == 4:
            return img.transpose(Image.FLIP_LEFT_RIGHT)
        if t == 5:
            return img.transpose(Image.FLIP_LEFT_RIGHT).transpose(Image.ROTATE_90)
        if t == 6:
            return img.transpose(Image.FLIP_LEFT_RIGHT).transpose(Image.ROTATE_180)
        return img.transpose(Image.FLIP_LEFT_RIGHT).transpose(Image.ROTATE_270)

    for t in range(8):
        fwd = forward(src, t)
        assert wl_capture.apply_transform(fwd, t).tobytes() == src.tobytes(), f"transform {t} inverse failed"
        # Also verify untransform_point matches exact pixel positions for every (x, y)
        for y in range(2):
            for x in range(2):
                ux, uy, uw, uh = wl_capture.untransform_point(x, y, fwd.width, fwd.height, t)
                assert (uw, uh) == (2, 2)
                assert src.getpixel((ux, uy)) == fwd.getpixel((x, y)), f"point ({x},{y}) transform {t}"

    with pytest.raises(wl_capture.CaptureError):
        wl_capture.shm_to_image(bytes(16), 2, 2, 0xDEADBEEF)


def test_wl_output_geometry_unpacks_transform_after_strings():
    c = wl_wire.Connection.__new__(wl_wire.Connection)
    c.global_list = [("wl_output", 1, 4)]
    c.globals = {"wl_output": 1}
    c.next_id = 2
    c.registry = 2
    c.callbacks = set()
    c.synced = 0
    c.fds = []
    c.events = []

    def fake_bind(iface, ver=1, name=None):
        nid = c.new_id()
        return nid, ver

    c.bind_version = fake_bind
    c.send = lambda *a, **k: None

    # make="Dell" (len 5, even-ish trap if read at offset 20!), model="U2723QE", transform=1 (90 CCW)
    geom = (
        struct.pack("=iiiii", 10, 20, 600, 340, 0)
        + wl_wire.Connection.string("Dell")
        + wl_wire.Connection.string("U2723QE")
        + struct.pack("=i", 1)
    )
    def fake_rt():
        # oid is 2
        c.events = [(2, 0, geom), (2, 1, struct.pack("=Iii", 1, 3840, 2160))]
    c.roundtrip = fake_rt
    outs = wl_capture._query_outputs(c)
    assert outs[0]["transform"] == 1
    assert outs[0]["width"] == 2160 and outs[0]["height"] == 3840


def test_cursor_to_logical_scaling():
    out = {"left": 1920, "top": 100, "width": 1280, "height": 720}
    assert wl_capture.cursor_to_logical(640, 360, out, (2560, 1440)) == (2240, 280)
    assert wl_capture.cursor_to_logical(100, 50, out, None) == (2020, 150)
    # Transform=1 (90 CCW) on 720x1280 buffer -> upright 1280x720
    assert wl_capture.cursor_to_logical(0, 0, {"left": 0, "top": 0, "width": 1280, "height": 720}, (720, 1280), transform=1) == (1279, 0)


# ---------------- wl_cosmic ----------------

def test_parse_cosmic_randr():
    mons = wl_cosmic.parse_cosmic_randr(COSMIC_RANDR_SAMPLE)
    assert mons == [
        {"left": 0, "top": 0, "width": 1920, "height": 1200},
        {"left": 1920, "top": 0, "width": 1440, "height": 2560},
    ]


# ---------------- wl_idle ----------------

def test_idle_tracker_state_machine():
    now = [10.0]
    st = wl_idle.IdleTrackerState(200, clock=lambda: now[0])
    assert st.idle_ms() is None  # unknown before first idled/resumed event
    now[0] = 10.7
    st.on_idled()  # late: there was input after the request
    assert st.idle_ms() == 200
    now[0] = 12.0
    assert st.idle_ms() == 1500
    st.on_resumed()
    assert st.idle_ms() == 0
    now[0] = 12.1
    assert st.idle_ms() == 0


# ---------------- uinput ----------------

def test_uinput_abs_coords_clamping():
    root = {"left": 0, "top": 0, "width": 1920, "height": 1200}
    assert uinput.abs_coords(0, 0, root) == (0, 0)
    assert uinput.abs_coords(1919, 1199, root) == (uinput.ABS_MAX, uinput.ABS_MAX)
    assert uinput.abs_coords(-50, 9999, root) == (0, uinput.ABS_MAX)
    mid_x, mid_y = uinput.abs_coords(960, 600, root)
    assert 32700 <= mid_x <= 32900 and 32700 <= mid_y <= 32900


def test_uinput_pack_event_size():
    ev = uinput.pack_event(uinput.EV_KEY, uinput.BUTTONS["left"], 1)
    assert len(ev) == 24


def test_uinput_release_all(monkeypatch):
    writes = []
    dev = uinput.UInputDevice(init_delay=0)
    dev._ptr_fd = 10
    dev._kbd_fd = 11
    monkeypatch.setattr(uinput.os, "write", lambda fd, data: writes.append((fd, data)) or len(data))
    dev.button("left", True)
    dev.keys_down([29, 42])
    assert dev._held_buttons == {"left"} and dev._held_keys == {29, 42}
    dev.release_all()
    assert not dev._held_buttons and not dev._held_keys
    assert any(fd == 10 for fd, _ in writes) and any(fd == 11 for fd, _ in writes)


# ---------------- WaylandBackend (cosmic) ----------------

def _cosmic(monkeypatch, *, uinput_rw=True, capture_ok=True, windows_ok=True, idle_val=500):
    b = make(monkeypatch, "cosmic")
    monkeypatch.setattr(wl.wl_capture, "supported", lambda *a, **k: capture_ok)
    monkeypatch.setattr(wl.wl_capture, "outputs",
                        lambda *a, **k: [{"left": 0, "top": 0, "width": 1920, "height": 1200, "name": "eDP-1", "global_name": 1}])
    monkeypatch.setattr(wl.wl_capture, "capture_screen", lambda *a, **k: Image.new("RGB", (1920, 1200), (1, 2, 3)))
    monkeypatch.setattr(wl.wl_capture, "capture_region",
                        lambda l, t, w, h, *a, **k: Image.new("RGB", (w, h), (1, 2, 3)))
    monkeypatch.setattr(wl.wl_capture, "cursor_position", lambda *a, **k: (400, 300))
    monkeypatch.setattr(wl.wl_cosmic, "supported", lambda *a, **k: windows_ok)
    monkeypatch.setattr(wl, "data_control_supported", lambda *a, **k: True)
    win_row = {"id": "w1", "title": "Term", "app": "com.system76.CosmicTerm", "pid": 0,
               "x": 10, "y": 20, "w": 800, "h": 600, "active": True, "hidden": False, "maximized": False, "desk": 0}
    action_calls = []

    class FakeTracker:
        def windows(self):
            return [dict(win_row)]

        def action(self, wid, act):
            action_calls.append((wid, act))

    b._cosmic_tracker = FakeTracker()
    b._test_action_calls = action_calls
    monkeypatch.setattr(wl.os, "access", lambda path, mode: uinput_rw if path == "/dev/uinput" else True)

    class FakeIdle:
        closed = False
        version = 2

        def idle_ms(self):
            return idle_val

    monkeypatch.setattr(wl, "WaylandIdle", lambda *a, **k: FakeIdle() if idle_val is not None
                        else (_ for _ in ()).throw(wl.IdleUnsupported("none")))
    return b


def test_cosmic_screen_cursor_windows_idle(monkeypatch):
    b = _cosmic(monkeypatch)
    assert b._shot_methods()[0] == "ext-copy-capture"
    assert b.cheap_frames is True
    assert b.monitors()[0] == {"left": 0, "top": 0, "width": 1920, "height": 1200}
    assert b.grab(10, 20, 200, 100).size == (200, 100)
    assert b.cursor_is_real is True and b.cursor() == (400, 300)
    assert b.active_is_known is True
    assert b.windows()[0]["app"] == "com.system76.CosmicTerm"
    assert b.window_ids() == {"active": "w1", "ids": {"w1": "Term"}}
    assert b.terminal_paste_combo() == "ctrl+shift+v"
    assert b.window_maximized(b.windows()[0]) is False
    assert b.idle_ms() == 500


def test_cosmic_window_actions(monkeypatch):
    b = _cosmic(monkeypatch)
    win = b.windows()[0]
    b.focus(win)
    b.window_do(win, "minimize")
    b.window_do(win, "maximize")
    b.window_do(win, "restore")
    b.window_do({**win, "hidden": True}, "restore")
    b.window_do(win, "close")
    assert b._test_action_calls == [
        ("w1", "activate"), ("w1", "minimize"), ("w1", "maximize"),
        ("w1", "unmaximize"), ("w1", "unminimize"), ("w1", "close"),
    ]
    with pytest.raises(BackendError, match="move"):
        b.window_do(win, "move", (10, 10))


def test_cosmic_uinput_actions(monkeypatch):
    b = _cosmic(monkeypatch)
    calls = []

    class FakeUInput:
        def move(self, x, y, root): calls.append(("move", x, y))
        def click(self, btn, n, check_stop=None): calls.append(("click", btn, n))
        def button(self, btn, down): calls.append(("button", btn, down))
        def scroll(self, d, n, check_stop=None): calls.append(("scroll", d, n))
        def key_combo(self, codes): calls.append(("key", codes))
        def keys_down(self, codes): calls.append(("down", codes))
        def keys_up(self, codes): calls.append(("up", codes))
        def release_all(self): calls.append(("release_all",))

    b._uinput = FakeUInput()
    monkeypatch.setattr(wl.wl_capture, "cursor_position", lambda *a, **k: (100, 200))
    monkeypatch.setattr(wl.time, "sleep", lambda s: None)
    b.click(100, 200, clicks=2)
    b.scroll(100, 200, "down", 3)
    b.keys(["ctrl+l"])
    b.hold("shift", 50, lambda: calls.append(("wait",)))
    assert ("move", 100, 200) in calls
    assert ("click", "left", 2) in calls
    assert ("scroll", "down", 3) in calls
    assert ("key", [29, 38]) in calls
    assert calls[-3:] == [("down", [42]), ("wait",), ("up", [42])]


def test_cosmic_doctor_unprobed_and_probed(monkeypatch):
    monkeypatch.delenv("DESKTOP_DOCTOR_PROBE", raising=False)
    b = _cosmic(monkeypatch)
    _stub_doctor_env(monkeypatch, b, {"wl-copy", "wl-paste", "gtk-launch", "xdg-open"}, _fail_run)
    rows = {n: (ok, d) for n, ok, d in b.doctor()}
    assert rows["monitors"][0] is True
    assert rows["screenshot"][0] is True and "ext-image-copy-capture-v1" in rows["screenshot"][1]
    assert rows["mouse"][0] is None and "direct /dev/uinput" in rows["mouse"][1]
    assert rows["keyboard"][0] is True and "direct /dev/uinput" in rows["keyboard"][1]
    assert rows["text input"][0] is True
    assert rows["cursor position"][0] is True
    assert rows["windows"][0] is True and "zcosmic-toplevel-info" in rows["windows"][1]
    assert rows["human detector"][0] is True and "ext-idle-notifier-v1" in rows["human detector"][1]

    monkeypatch.setenv("DESKTOP_DOCTOR_PROBE", "1")
    pos = {"p": (400, 300)}
    class FakeUInput:
        def move(self, x, y, root): pos["p"] = (x, y)
    b._uinput = FakeUInput()
    monkeypatch.setattr(wl.wl_capture, "cursor_position", lambda *a, **k: pos["p"])
    monkeypatch.setattr(wl.time, "sleep", lambda s: None)
    rows2 = {n: (ok, d) for n, ok, d in b.doctor()}
    assert rows2["mouse probe"][0] is True and rows2["mouse"][0] is True


def test_cosmic_monitor_fallback_to_cosmic_randr(monkeypatch):
    b = _cosmic(monkeypatch, capture_ok=False)
    monkeypatch.setattr(b, "_has", lambda tool: tool == "cosmic-randr")
    monkeypatch.setattr(b, "_run", lambda *cmd, **k: (COSMIC_RANDR_KDL_SAMPLE if "--kdl" in cmd else COSMIC_RANDR_SAMPLE).encode())
    mons = b._probe_monitors()
    assert len(mons) == 2 and mons[1] == {"left": -1440, "top": 0, "width": 1440, "height": 2560}


def test_parse_cosmic_randr_kdl():
    mons = wl_cosmic.parse_cosmic_randr_kdl(COSMIC_RANDR_KDL_SAMPLE)
    assert mons == [
        {"left": 0, "top": 0, "width": 1920, "height": 1200},
        {"left": -1440, "top": 0, "width": 1440, "height": 2560},
    ]


@pytest.mark.parametrize("xdg,expected", [
    ("COSMIC", "cosmic"),
    ("cosmic-base:COSMIC", "cosmic"),
    ("Pop:COSMIC", "cosmic"),
    ("pop:GNOME", "gnome"),
])
def test_cosmic_compositor_detection(monkeypatch, xdg, expected):
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", xdg)
    assert wl.WaylandBackend().compositor == expected


def test_shared_terminal_detection():
    for app in ("com.system76.CosmicTerm", "cosmic-term", "ptyxis", "kitty"):
        assert apps.paste_combo_for(app) == "ctrl+shift+v"
    assert apps.paste_combo_for("xterm") == "shift+Insert"
    assert apps.paste_combo_for("firefox") is None


def test_app_rules_cosmic_normalization_and_exec_block(monkeypatch, tmp_path):
    monkeypatch.setattr(app_rules.sys, "platform", "linux")  # .desktop files are only looked at there
    monkeypatch.setattr(desktop_entry, "APP_DIRS", [str(tmp_path)])
    (tmp_path / "com.system76.CosmicFiles.desktop").write_text(
        "[Desktop Entry]\nName=COSMIC Files\nExec=cosmic-files %U\n"
    )
    (tmp_path / "my-py-app.desktop").write_text(
        "[Desktop Entry]\nName=My Py App\nExec=python3 /opt/app/main.py\n"
    )
    assert "com.system76.CosmicFiles" in desktop_entry.find_ids_by_exec("cosmic-files")
    rules = app_rules.AppRules({"DESKTOP_DENY_APPS": "com.system76.CosmicFiles"})
    assert not rules.allowed("com.system76.CosmicFiles")
    assert rules.allowed("kate")
    assert not app_rules.AppRules({"DESKTOP_DENY_APPS": "kate"}).allowed("org.kde.kate")
    assert app_rules.AppRules({"DESKTOP_DENY_APPS": "kate"}).allowed("skate")
    # Generic last segment of reverse-DNS must NOT collide across unrelated vendors
    assert app_rules.AppRules({"DESKTOP_DENY_APPS": "com.acme.client"}).allowed("com.spotify.Client")
    # Exec-based match blocks launch("cosmic-files") under DENY
    with pytest.raises(BackendError):
        rules.check_launch("cosmic-files")
    # Exec-based match must NEVER expand ALLOW to an interpreter like python3
    allow_rules = app_rules.AppRules({"DESKTOP_ALLOW_APPS": "my-py-app"})
    with pytest.raises(BackendError):
        allow_rules.check_launch("python3")


def test_app_rules_liang_barsky_adjacent_tiles():
    rules = app_rules.AppRules({"DESKTOP_ALLOW_APPS": "term,edit"})

    class FakeBe:
        def windows(self):
            return [
                {"id": "1", "app": "term", "x": 0, "y": 0, "w": 960, "h": 1200, "hidden": False},
                {"id": "2", "app": "edit", "x": 960, "y": 0, "w": 960, "h": 1200, "hidden": False},
            ]

        def on_screen(self, rows):
            return ([("1", (0, 0, 960, 1200)), ("2", (960, 0, 1920, 1200))], True)

    rules.be = FakeBe()
    # Must NOT fail with a phantom 1px gap between [0, 960) and [960, 1920)
    rules.check_path((100, 500), (1500, 500))


def test_app_rules_liang_barsky_check_path():
    rules = app_rules.AppRules({"DESKTOP_DENY_APPS": "keepassxc"})
    class FakeBe:
        def windows(self):
            return [{"id": "1", "app": "keepassxc", "x": 100, "y": 100, "w": 100, "h": 100, "hidden": False}]
        def on_screen(self, rows):
            return ([("1", (100, 100, 200, 200))], True)
    rules.be = FakeBe()
    rules.check_path((0, 0), (50, 50))
    rules.check_path((250, 0), (250, 300))
    with pytest.raises(BackendError, match="keepassxc"):
        rules.check_path((0, 150), (300, 150))
    with pytest.raises(BackendError, match="keepassxc"):
        rules.check_path((0, 0), (300, 300))
    # Narrow 1px window hit
    rules.be.on_screen = lambda rows: ([("1", (150, 0, 151, 300))], True)
    with pytest.raises(BackendError, match="keepassxc"):
        rules.check_path((0, 10), (300, 10))


def test_wl_wire_global_remove_and_short_error():
    c = wl_wire.Connection.__new__(wl_wire.Connection)
    c.next_id = 2
    c.registry = 2
    c.globals = {}
    c.global_list = []
    c.callbacks = set()
    c.synced = 0
    c.fds = []
    removed = []
    c.on_global_remove = removed.append
    payload = struct.pack("=I", 42) + wl_wire.Connection.string("wl_output") + struct.pack("=I", 4)
    c._dispatch(c.registry, 0, payload)
    assert c.globals["wl_output"] == 42
    c._dispatch(c.registry, 1, struct.pack("=I", 42))
    assert "wl_output" not in c.globals and removed == [42]
    with pytest.raises(wl_wire.Refused):
        c._dispatch(1, 0, b"\x01\x02")


def test_wl_clip_owner_empty_fds_guard():
    c = wl_clip_owner.Client.__new__(wl_clip_owner.Client)
    c.source = 5
    c.device = 6
    c.fds = []
    c.lost = False
    c.event(5, 0, wl_wire.Connection.string("text/plain"))  # must not raise IndexError


def test_cosmic_doctor_grim_version_and_stale_fifo(monkeypatch, tmp_path):
    b = _cosmic(monkeypatch)
    _stub_doctor_env(monkeypatch, b, {"grim", "wl-copy", "wl-paste"}, _fail_run)
    monkeypatch.setattr(b, "_run", lambda *cmd, **k: b"grim 1.4.0\n" if cmd[0] == "grim" else b"wl-clipboard 2.2.1\n")
    assert "grim" not in b._shot_methods()
    rows = {n: (ok, d) for n, ok, d in b.doctor()}
    assert rows["grim"][0] is None and "1.4.0" in rows["grim"][1]
    assert rows["wl-clipboard"][0] is None and "2.2.1" in rows["wl-clipboard"][1]

    # Stale FIFO with no reader must return None immediately (no 5s hang).
    import os
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "dotool-pipe"
        os.mkfifo(fifo)
        monkeypatch.setenv("DOTOOL_PIPE", str(fifo))
        monkeypatch.setattr(b, "_has", lambda tool: tool == "dotoolc")
        assert b._dotoold_pipe() is None


def test_cosmic_window_ids_unknown_compositor_returns_none(monkeypatch):
    b = make(monkeypatch, "river")
    assert b.window_ids() is None


def test_cosmic_tracker_push_state_and_capabilities():
    tr = wl_cosmic.CosmicTracker()
    class FakeC:
        def __init__(self):
            self.events = []
            self.sent = []
            self._nid = 100
            self.global_list = []
            self.callbacks, self.synced = set(), 0
        def new_id(self):
            self._nid += 1
            return self._nid
        def send(self, obj, op, args=b""):
            self.sent.append((obj, op, args))
            if (obj, op) == (1, 0):  # wl_display.sync: answered at once, nothing else was on the way
                tr._handled = struct.unpack("=I", args)[0]
        unpack_string = staticmethod(wl_wire.Connection.unpack_string)
    c = FakeC()
    tr._flist, tr._cinfo, tr._mgr, tr._seat = 10, 11, 12, 13
    tr._origins = {20: (100, 50)}
    tr._c = c
    # Manager advertises close(1), activate(2) only (no maximize=3)
    c.events = [
        (12, 0, struct.pack("=III", 8, 1, 2)),
        (10, 0, struct.pack("=I", 30)),
        (30, 2, wl_wire.Connection.string("MyWin")),
        (30, 3, wl_wire.Connection.string("com.system76.CosmicEdit")),
        (30, 4, wl_wire.Connection.string("id-abc")),
    ]
    tr._handle_events(c)
    cid = tr._ext[30]["cosmic_id"]
    c.events = [
        (cid, 8, struct.pack("=II", 4, wl_cosmic.STATE_ACTIVATED)),
        (cid, 9, struct.pack("=Iiiii", 20, 10, 20, 800, 600)),
        (30, 1, b""),
    ]
    tr._handle_events(c)
    ws = tr.windows()
    assert len(ws) == 1 and ws[0]["id"] == "id-abc"
    assert (ws[0]["x"], ws[0]["y"], ws[0]["w"], ws[0]["h"]) == (110, 70, 800, 600)
    assert ws[0]["active"] is True
    tr.action("id-abc", "activate")
    with pytest.raises(wl_cosmic.CosmicError, match="capability"):
        tr.action("id-abc", "maximize")
    tr.stop()


def test_server_before_no_double_portal(monkeypatch):
    from desktop_control import server
    calls = []
    cheap = [True]
    monkeypatch.setattr(server, "guard", lambda: None)
    monkeypatch.setattr(server, "late_window_news", lambda: None)
    monkeypatch.setattr(server, "input_target", lambda w: None)
    monkeypatch.setattr(server, "cheap_frames", lambda: cheap[0])
    def fake_grab():
        calls.append(1)
        cheap[0] = False  # fell back to portal during first capture
        return Image.new("RGB", (10, 10))
    monkeypatch.setattr(server, "grab_view", fake_grab)
    monkeypatch.setattr(server, "_settle_sleep", lambda s: None)
    monkeypatch.setitem(server._state, "batch", False)
    server.before("click")
    assert len(calls) == 1


def test_atspi_cyrillic_pin_secret():
    import pathlib
    import re
    src = pathlib.Path(__file__).resolve().parents[1] / "desktop_control" / "atspi.py"
    text = src.read_text(encoding="utf-8")
    ns: dict = {"re": re}
    # Extract and execute the real SECRET and _norm_app_parts definitions without requiring pyatspi
    m_sec = re.search(r"^SECRET = .*?IGNORECASE\)$", text, re.M | re.S)
    assert m_sec
    exec(m_sec.group(0), ns)
    pat = ns["SECRET"]
    for hit in ("ПИН-код", "пин-кода", "пин-кодом", "пин код", "пин", "PIN"):
        assert pat.search(hit), hit
    for miss in ("спина", "пинцет", "шпинат", "spinning"):
        assert not pat.search(miss), miss
    # Verify real _norm_app_parts drops generic reverse-DNS segments (org, com, gnome, system76)
    m_gen = re.search(r"^_GENERIC_APP_TOKENS = .*?\n\}\)\n\n\ndef _norm_app_parts.*?(?=\n\n\ndef )", text, re.S | re.M)
    assert m_gen
    exec(m_gen.group(0), ns)
    norm = ns["_norm_app_parts"]
    assert not (norm("org.gnome.TextEditor") & norm("org.keepassxc.KeePassXC"))
    assert not (norm("com.system76.CosmicTerm") & norm("com.system76.CosmicFiles"))
    assert norm("com.system76.CosmicTerm") & norm("cosmic-term")


def test_native_paste_plan_restores_clipboard_before_release(monkeypatch):
    b = _cosmic(monkeypatch)
    events = []

    class FakeOwner:
        def __init__(self, offers):
            events.append(("own", set(offers)))

        def owns(self):
            events.append(("owns",))
            return True

        def release(self):
            events.append(("release",))

    monkeypatch.setattr(wl, "WlClipOwner", FakeOwner)
    monkeypatch.setattr(b, "_clip_get", lambda sel: (wl.SECRET_HINT, b""))
    monkeypatch.setattr(b, "keys", lambda combos: events.append(("keys", combos)))
    monkeypatch.setattr(b, "wait_after_paste", lambda cap: events.append(("wait",)))
    monkeypatch.setattr(wl, "data_control_clear", lambda *a, **k: events.append(("clear",)))

    b._paste_plan([("text", "Привет")], "ctrl+v")
    assert events[0][0] == "own" and wl.SECRET_HINT in events[0][1]
    assert ("keys", ["ctrl+v"]) in events
    assert events.index(("clear",)) < events.index(("release",))
    assert b.clip_note == wl.SECRET_CLEARED


def test_window_maximized_reads_live_tracker(monkeypatch):
    b = _cosmic(monkeypatch)
    stale = {"id": "w1", "maximized": False}
    b._cosmic_tracker = type("T", (), {"windows": lambda self: [{"id": "w1", "maximized": True}]})()
    assert b.window_maximized(stale) is True


def test_cosmic_keys_modes_and_dotool_coexistence(monkeypatch):
    b = _cosmic(monkeypatch)
    monkeypatch.setattr(b, "_has", lambda tool: tool == "dotool")
    # auto + installed dotool must still allow uinput for keys
    monkeypatch.delenv("DESKTOP_COSMIC_KEYS", raising=False)
    assert b._use_uinput() is False
    assert b._use_uinput_keys() is True
    # explicit dotool mode uses dotool for keys/hold
    sent = []
    monkeypatch.setenv("DESKTOP_COSMIC_KEYS", "dotool")
    monkeypatch.setattr(b, "_dotool", lambda *lines: sent.extend(lines))
    b.keys(["ctrl+l"])
    assert sent == ["key k:29 k:38"]


def test_cosmic_tracker_closed_sends_destroy_and_prunes():
    tr = wl_cosmic.CosmicTracker()

    class FakeC:
        def __init__(self):
            self.events = []
            self.sent = []
            self._nid = 100
            self.global_list = []
            self.callbacks, self.synced = set(), 0

        def new_id(self):
            self._nid += 1
            return self._nid

        def send(self, obj, op, args=b""):
            self.sent.append((obj, op, args))

        unpack_string = staticmethod(wl_wire.Connection.unpack_string)

    c = FakeC()
    tr._flist, tr._cinfo, tr._mgr, tr._seat = 10, 11, 12, 13
    tr._origins = {20: (0, 0)}
    tr._c = c
    c.events = [
        (10, 0, struct.pack("=I", 30)),
        (30, 4, wl_wire.Connection.string("id-1")),
    ]
    tr._handle_events(c)
    cid = tr._ext[30]["cosmic_id"]
    c.events = [(30, 0, b"")]  # closed
    tr._handle_events(c)
    assert (cid, 0, b"") in c.sent and (30, 0, b"") in c.sent
    assert 30 not in tr._ext and cid not in tr._cosmic_to_ext and "id-1" not in tr._cid_map
    tr.stop()


def test_uinput_release_all_no_deadlock_and_scroll_check_stop(monkeypatch):
    dev = uinput.UInputDevice(init_delay=0)
    dev._lock.acquire()
    try:
        dev.release_all()  # must return promptly instead of deadlocking
    finally:
        dev._lock.release()

    stopped = []

    def boom():
        stopped.append(1)
        raise RuntimeError("stopped")

    dev._ptr_fd = 10
    monkeypatch.setattr(uinput.os, "write", lambda fd, data: len(data))
    with pytest.raises(RuntimeError, match="stopped"):
        dev.scroll("down", 3, check_stop=boom)
    assert stopped == [1]

