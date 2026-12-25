"""Pure helpers of the macOS backend: run on any OS (pyobjc is imported lazily)."""
import pytest

from desktop_control.backends import macos as m
from desktop_control.backends.base import BackendError
from desktop_control.keys import PUNCT_CHAR, PUNCT_NAMES

SHIFT = m.MOD_FLAG["shift"]
kVK_ANSI_Equal, kVK_ANSI_Minus, kVK_ANSI_L, kVK_ANSI_1 = 0x18, 0x1B, 0x25, 0x12

CANONICAL = (["Return", "Escape", "Tab", "BackSpace", "Delete", "space", "Up", "Down", "Left", "Right",
              "Home", "End", "Prior", "Next", "Insert", "Menu", "Caps_Lock", "ctrl", "alt", "shift", "super"]
             + [f"F{i}" for i in range(1, 21)]
             + list("abcdefghijklmnopqrstuvwxyz0123456789"))


@pytest.mark.parametrize("name", CANONICAL + sorted(PUNCT_NAMES))
def test_every_canonical_name_maps(name):
    code, flags = m.keycode_for(name)
    assert 0 <= code <= 0x7F
    allowed = SHIFT | m.FN | m.PAD | m.MOD_FLAG.get(name, 0)
    assert flags & ~allowed == 0


def test_plus_minus():
    assert m.keycode_for("plus") == (kVK_ANSI_Equal, SHIFT)
    assert m.keycode_for("equal") == (kVK_ANSI_Equal, 0)
    assert m.keycode_for("minus") == (kVK_ANSI_Minus, 0)
    assert m.keycode_for("underscore") == (kVK_ANSI_Minus, SHIFT)


@pytest.mark.parametrize("name", sorted(PUNCT_NAMES))
def test_punct_name_matches_its_char(name):
    assert m.keycode_for(name) == m.keycode_for(PUNCT_CHAR[name])


def test_shift_only_for_shifted_punct():
    shifted = set("<>?!@#$%^&*()_:\"|{}~+")
    for name in PUNCT_NAMES:
        assert bool(m.keycode_for(name)[1] & SHIFT) == (PUNCT_CHAR[name] in shifted), name


def test_letters_never_add_shift():
    assert m.keycode_for("l") == (kVK_ANSI_L, 0)
    assert m.keycode_for("L") == (kVK_ANSI_L, 0)
    assert m.keycode_for("1") == (kVK_ANSI_1, 0)


def test_unknown_raises():
    for bad in ("F21", "XF86AudioMute", "ж", "Print-ish"):
        with pytest.raises(BackendError):
            m.keycode_for(bad)


# ---------- type_text plan ----------

def test_plan_plain_text():
    assert m.text_plan("hello") == [("text", "hello")]
    assert m.text_plan("") == []


def test_plan_newline_and_tab():
    assert m.text_plan("a\nb\tc") == [("text", "a"), ("newline", ""), ("text", "b"), ("tab", ""), ("text", "c")]
    assert m.text_plan("\r\n\r") == [("newline", ""), ("newline", "")]


def test_plan_chunks_at_20_units():
    plan = m.text_plan("я" * 45)
    assert [len(c) for _, c in plan] == [20, 20, 5]


def test_plan_never_splits_surrogate_pairs():
    plan = m.text_plan("a" * 19 + "😀" + "b")
    assert plan == [("text", "a" * 19), ("text", "😀b")]
    for _, chunk in m.text_plan("😀" * 25):
        assert len(chunk.encode("utf-16-le")) // 2 <= m.UNICODE_CHUNK
    assert "".join(c for _, c in m.text_plan("😀" * 25)) == "😀" * 25


def test_plan_tiny_limit_has_no_empty_chunks():
    assert m.text_plan("😀", limit=1) == [("text", "😀")]


def test_matcher_is_shared():
    from desktop_control import a11y
    assert m.matcher is a11y.matcher


def test_scroll_clamps_amount(monkeypatch):
    class Q:
        kCGScrollEventUnitLine = 0

        @staticmethod
        def CGEventCreateScrollWheelEvent2(*a):
            return a

    b = object.__new__(m.MacBackend)
    b.Q = Q
    posted = []
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    b.move = lambda x, y: None
    b._post = lambda ev, flags=None: posted.append(ev)
    b.scroll(0, 0, "down", 1000)
    assert len(posted) == 30 and posted[0][3] == -3
    posted.clear()
    b.scroll(0, 0, "up", 0)
    assert len(posted) == 1


def test_doctor_covers_screenshot():
    assert m.MacBackend.doctor_covers_screenshot is True


# ---------- focus must be confirmed ----------

class FakeRunningApp:
    def __init__(self):
        self.activated = 0

    def isHidden(self):
        return False

    def unhide(self):
        pass

    def activateWithOptions_(self, opts):
        self.activated += 1
        return True


def _focus_backend(monkeypatch, front_pid, trusted=False, main=True):
    from types import SimpleNamespace
    b = object.__new__(m.MacBackend)
    app = FakeRunningApp()
    b.AppKit = SimpleNamespace(NSRunningApplication=SimpleNamespace(
        runningApplicationWithProcessIdentifier_=lambda pid: app))
    b.AS = SimpleNamespace(AXIsProcessTrusted=lambda: trusted, AXUIElementPerformAction=lambda el, a: 0)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    b._front_pid = lambda: front_pid
    b._ax_window = lambda win: ("app", "win")
    b._set = lambda el, attr, v: 0
    b._get = lambda el, attr: main if attr in ("AXMain", "AXFocused") else None
    return b, app


WIN = {"id": "7", "pid": 42, "title": "doc", "x": 0, "y": 0, "w": 100, "h": 100}


def test_focus_refused_by_system_raises(monkeypatch):
    b, app = _focus_backend(monkeypatch, front_pid=1)  # another app stays frontmost
    with pytest.raises(BackendError):
        b.focus(WIN)
    assert app.activated == 1


def test_focus_confirmed_returns(monkeypatch):
    b, _ = _focus_backend(monkeypatch, front_pid=42)
    b.focus(WIN)


def test_focus_other_window_of_same_app_raises(monkeypatch):
    b, _ = _focus_backend(monkeypatch, front_pid=42, trusted=True, main=False)
    with pytest.raises(BackendError):
        b.focus(WIN)


def test_focus_trusted_and_main_returns(monkeypatch):
    b, _ = _focus_backend(monkeypatch, front_pid=42, trusted=True, main=True)
    b.focus(WIN)


# ---------- a11y_act: no blind mouse fallback after an AX error ----------

def _act_backend(names, results):
    """results: action -> AX error code (or an Exception to raise)."""
    from types import SimpleNamespace
    b = object.__new__(m.MacBackend)
    performed = []

    def perform(node, action):
        performed.append(action)
        r = results.get(action, 0)
        if isinstance(r, Exception):
            raise r
        return r
    b.AS = SimpleNamespace(AXUIElementCopyActionNames=lambda node, _: (0, names),
                           AXUIElementPerformAction=perform)
    b._resolve_safe = lambda window, item: "node"
    b._secure = lambda node: False
    b._bounds = lambda node: {"x": 1, "y": 2, "w": 30, "h": 10}
    return b, performed


ITEM = {"role": "push button", "name": "OK", "path": "0"}


def test_press_ok():
    b, _ = _act_backend(["AXPress"], {})
    assert b.a11y_act({}, ITEM) == {"ok": True, "action": "AXPress"}


@pytest.mark.parametrize("result", [m.AX_ERR_CANNOT_COMPLETE, TimeoutError("AX timeout")])
def test_press_result_unknown_has_no_mouse_fallback(result):
    b, performed = _act_backend(["AXPress", "AXConfirm"], {"AXPress": result})
    r = b.a11y_act({}, ITEM)
    assert r == {"error": "result unknown: the press may have worked, check a screenshot"}
    assert performed == ["AXPress"]  # no second action either: it could press twice


def test_press_other_error_has_no_mouse_fallback():
    b, _ = _act_backend(["AXPress"], {"AXPress": -25200})
    r = b.a11y_act({}, ITEM)
    assert "error" in r and "ok" not in r and "x" not in r


def test_no_press_action_gives_bounds_for_mouse():
    b, performed = _act_backend(["AXShowMenu"], {})
    assert b.a11y_act({}, ITEM) == {"ok": False, "x": 1, "y": 2, "w": 30, "h": 10}
    assert performed == []


def test_unsupported_action_falls_through_to_bounds():
    b, _ = _act_backend([], {"AXPress": m.AX_ERR_ACTION_UNSUPPORTED, "AXConfirm": m.AX_ERR_ACTION_UNSUPPORTED,
                             "AXPick": m.AX_ERR_ACTION_UNSUPPORTED})
    assert b.a11y_act({}, ITEM)["ok"] is False


def test_invalid_element_is_stale():
    b, _ = _act_backend(["AXPress"], {"AXPress": m.AX_ERR_INVALID_ELEMENT})
    assert b.a11y_act({}, ITEM) == {"error": "stale"}


# ---------- a11y_focus ----------

def _mac_focus(monkeypatch, node="node", set_err=0, reads=(True,)):
    b = object.__new__(m.MacBackend)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    sets, it = [], iter(list(reads) + [reads[-1]] * 20)
    b._resolve_safe = lambda window, item: node
    b._set = lambda el, attr, v: sets.append((attr, v)) or set_err
    b._get = lambda el, attr: next(it) if attr == "AXFocused" else None
    return b, sets


def test_mac_a11y_focus_confirmed(monkeypatch):
    b, sets = _mac_focus(monkeypatch)
    assert b.a11y_focus({}, {"path": "0"}) == {"ok": True}
    assert sets == [("AXFocused", True)]


def test_mac_a11y_focus_read_back_false(monkeypatch):
    b, _ = _mac_focus(monkeypatch, reads=(False,))
    r = b.a11y_focus({}, {"path": "0"})
    assert r["ok"] is False and r["error"]


def test_mac_a11y_focus_set_refused(monkeypatch):
    b, _ = _mac_focus(monkeypatch, set_err=-25205, reads=(False,))
    r = b.a11y_focus({}, {"path": "0"})
    assert r["ok"] is False and "-25205" in r["error"]


def test_mac_a11y_focus_stale(monkeypatch):
    b, _ = _mac_focus(monkeypatch, node=None)
    assert b.a11y_focus({}, {"path": "0"}) == {"error": "stale"}


# ---------- release_all ----------

def test_mac_release_all(monkeypatch):
    from types import SimpleNamespace
    b = object.__new__(m.MacBackend)
    b._held = "left"
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    Q = SimpleNamespace(kCGEventLeftMouseUp=2, kCGEventRightMouseUp=4, kCGEventOtherMouseUp=26,
                        kCGMouseButtonLeft=0, kCGMouseButtonRight=1, kCGMouseButtonCenter=2,
                        CGEventCreate=lambda src: "ev", CGEventGetLocation=lambda ev: SimpleNamespace(x=5, y=6),
                        CGEventCreateMouseEvent=lambda src, t, p, btn: ("mouse", t, btn),
                        CGEventCreateKeyboardEvent=lambda src, code, down: ("key", code, down))
    b.Q = Q
    posted = []

    def post(ev, flags=None):
        posted.append(ev)
        if len(posted) == 1:
            raise BackendError("no permission")  # one failure does not stop the rest
    b._post = post
    b.release_all()
    assert b._held is None
    assert {("mouse", 2, 0), ("mouse", 4, 1), ("mouse", 26, 2)} <= set(posted)
    assert {("key", c, False) for c in m.MOD_KEY.values()} <= set(posted)


def test_mac_release_all_never_raises():
    b = object.__new__(m.MacBackend)
    b._held = None
    b.release_all()  # no Quartz at all: still silent


# ---------- flags and doctor ----------

def _mac_flags_backend(trusted):
    from types import SimpleNamespace
    b = object.__new__(m.MacBackend)
    b.AS = SimpleNamespace(AXIsProcessTrusted=trusted)
    return b


def test_mac_capability_flags():
    assert m.MacBackend.doctor_covers_takeover is True
    assert m.MacBackend.cursor_is_real is True  # CGEventGetLocation
    # without Accessibility the active window is a guess (frontmost app's first on-screen window)
    assert _mac_flags_backend(lambda: True).active_is_known is True
    assert _mac_flags_backend(lambda: False).active_is_known is False
    assert _mac_flags_backend(lambda: 1 / 0).active_is_known is False


def test_mac_doctor_unverifiable_rows_are_none(monkeypatch):
    from types import SimpleNamespace

    from PIL import Image

    def boom(*a):
        raise AttributeError("missing on this macOS")
    b = object.__new__(m.MacBackend)
    b.AS = SimpleNamespace(AXIsProcessTrusted=boom)
    b.Q = SimpleNamespace(CGPreflightScreenCaptureAccess=boom, kCGWindowListOptionOnScreenOnly=1)
    b._cg_windows = boom
    b.monitors = lambda: [{"left": 0, "top": 0, "width": 10, "height": 10}] * 2
    b.grab = lambda *a: Image.new("RGB", (32, 32))
    b._scale = lambda: 1.0
    b.idle_ms = lambda: 5
    rows = {n: ok for n, ok, _ in b.doctor()}
    assert rows["Accessibility"] is None
    assert rows["Screen Recording"] is None
    assert rows["window titles"] is None
    assert rows["screenshot"] is True and rows["human detector"] is True


# ---------- mss compatibility ----------

class _GetItemOnly:
    """A monitor that supports m["left"] but not dict(m) (no keys()), like a future mss type."""

    def __init__(self, **kw):
        self._kw = kw

    def __getitem__(self, k):
        return self._kw[k]


class _AttrOnly:
    def __init__(self, **kw):
        self.__dict__.update(kw)


MON = dict(left=-1920, top=0, width=3840, height=1080)


def test_mac_monitors_accepts_any_mss_monitor_type():
    for kind in (dict, _GetItemOnly, _AttrOnly):
        b = object.__new__(m.MacBackend)
        mons_in = [kind(**MON)]

        class Ctx:
            monitors = mons_in

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        b._mss = Ctx
        b._scale = lambda: 2.0
        assert b.monitors() == [{"left": -3840, "top": 0, "width": 7680, "height": 2160}]


# ---------- persistent mss ----------

def _mac_shot_backend(fail=0, scale=1.0):
    from types import SimpleNamespace
    log = {"made": 0, "closed": 0, "grabs": 0, "fail": fail}

    class Shot:
        size = (2, 1)
        bgra = bytes([1, 2, 3, 0, 4, 5, 6, 0])

    class Inst:
        def __init__(self):
            log["made"] += 1
            self.monitors = [dict(MON)]

        def grab(self, region):
            log["grabs"] += 1
            if log["fail"]:
                log["fail"] -= 1
                raise RuntimeError("display asleep")
            return Shot()

        def close(self):
            log["closed"] += 1
    b = object.__new__(m.MacBackend)
    b._mss = Inst
    b._scale = lambda: scale
    box = {"ids": (1,), "bounds": {1: ((0, 0), (2, 1))}}
    b.Q = SimpleNamespace(CGGetActiveDisplayList=lambda n, a, c: (0, box["ids"], len(box["ids"])),
                          CGDisplayBounds=lambda d: box["bounds"][d])
    return b, log, box


def test_mac_grab_reuses_one_mss():
    b, log, _ = _mac_shot_backend()
    for _ in range(4):
        img = b.grab(0, 0, 2, 1)
    b.monitors()
    assert img.getpixel((0, 0)) == (3, 2, 1)
    assert log["made"] == 1 and log["grabs"] == 4


def test_mac_mss_recreated_after_error_and_on_display_change():
    b, log, box = _mac_shot_backend(fail=1)
    b.grab(0, 0, 2, 1)
    assert log["made"] == 2 and log["closed"] == 1
    box["ids"] = (1, 2)
    box["bounds"][2] = ((2, 0), (2, 1))
    b.grab(0, 0, 2, 1)
    assert log["made"] == 3 and log["closed"] == 2


def test_mac_native_capture_flag_survives_persistent_mss(monkeypatch):
    """IMAGE_OPTIONS is a module global mss reads at grab time, so the patch applies to a kept instance."""
    import sys
    import types
    darwin = types.ModuleType("mss.darwin")
    darwin.IMAGE_OPTIONS = 1 | 2 | 16
    mod = types.ModuleType("mss")
    mod.MSS = object
    mod.darwin = darwin
    monkeypatch.setitem(sys.modules, "mss", mod)
    monkeypatch.setitem(sys.modules, "mss.darwin", darwin)
    assert m.patch_native_capture() is True
    assert darwin.IMAGE_OPTIONS == 1 | 2
    del darwin.IMAGE_OPTIONS
    assert m.patch_native_capture() is False
