"""Pure helpers of the Windows backend: run on any OS (the module loads Windows APIs lazily)."""
import subprocess
import sys

import pytest

from desktop_control.backends import windows as w
from desktop_control.backends.base import BackendError
from desktop_control.keys import PUNCT_CHAR, PUNCT_NAMES

UNI_UP = [("unicode", ord("a"), False), ("unicode", ord("a"), True)]


# ---------- type_text grouping ----------

def test_plain_char_is_one_down_up_group():
    assert w.char_groups("a") == [tuple(UNI_UP)]


def test_newline_is_shift_enter_group():
    assert w.char_groups("\n") == [w.NEWLINE_GROUP]
    kinds = [(c, up) for _, c, up in w.NEWLINE_GROUP]
    assert kinds == [(0x10, False), (0x0D, False), (0x0D, True), (0x10, True)]


@pytest.mark.parametrize("text", ["\r\n", "\r", "\n"])
def test_line_endings_collapse_to_one_newline(text):
    assert w.char_groups(text) == [w.NEWLINE_GROUP]


def test_tab_group():
    assert w.char_groups("\t") == [w.TAB_GROUP]
    assert len(w.TAB_GROUP) == 2


def test_surrogate_pair_is_one_group_of_four():
    (g,) = w.char_groups("😀")
    assert len(g) == 4
    units = [c for _, c, _ in g]
    assert units == [0xD83D, 0xD83D, 0xDE00, 0xDE00]
    assert [up for *_, up in g] == [False, True, False, True]


def test_cyrillic_is_one_unit():
    (g,) = w.char_groups("ж")
    assert g == (("unicode", ord("ж"), False), ("unicode", ord("ж"), True))


def test_batches_never_split_a_group():
    text = ("a" * 31 + "\n") * 5 + "😀" * 40 + "x\tб" * 20
    groups = w.char_groups(text)
    batches = w.batch_groups(groups)
    assert all(len(b) <= w.BATCH for b in batches)
    assert [e for b in batches for e in b] == [e for g in groups for e in g]
    # every batch is a concatenation of whole groups
    gi = 0
    for b in batches:
        pos = 0
        while pos < len(b):
            g = groups[gi]
            assert tuple(b[pos:pos + len(g)]) == g
            pos += len(g)
            gi += 1
    assert gi == len(groups)


def test_batch_boundary_at_63_events():
    # 31 chars = 62 events, then shift+Enter (4) does not fit: starts a new batch
    batches = w.batch_groups(w.char_groups("a" * 31 + "\n"))
    assert [len(b) for b in batches] == [62, 4]
    assert batches[1] == list(w.NEWLINE_GROUP)


def test_batch_exact_fit_and_oversized_group():
    assert [len(b) for b in w.batch_groups(w.char_groups("a" * 32))] == [64]
    assert w.batch_groups([(1, 2, 3)], limit=2) == [[1, 2, 3]]
    assert w.batch_groups([]) == []


def test_stuck_modifiers_after_short_send():
    specs = list(w.NEWLINE_GROUP)
    assert w.stuck_modifiers(specs, 0) == []
    assert w.stuck_modifiers(specs, 1) == [0x10]
    assert w.stuck_modifiers(specs, 3) == [0x10]
    assert w.stuck_modifiers(specs, 4) == []
    assert w.stuck_modifiers(UNI_UP, 1) == []


# ---------- key name -> (vk, shift) ----------

US = {  # VkKeyScan results on a US layout: low byte VK, 0x100 = shift
    "+": 0x1BB, "=": 0xBB, "-": 0xBD, "_": 0x1BD, ",": 0xBC, "<": 0x1BC, ".": 0xBE, ">": 0x1BE,
    "/": 0xBF, "?": 0x1BF, ";": 0xBA, ":": 0x1BA, "'": 0xDE, '"': 0x1DE, "`": 0xC0, "~": 0x1C0,
    "[": 0xDB, "{": 0x1DB, "]": 0xDD, "}": 0x1DD, "\\": 0xDC, "|": 0x1DC, "!": 0x131, "@": 0x132,
    "#": 0x133, "$": 0x134, "%": 0x135, "^": 0x136, "&": 0x137, "*": 0x138, "(": 0x139, ")": 0x130,
}


def us_scan(ch):
    return US.get(ch, -1)


def test_plus_is_shift_equal():
    assert w.resolve_vk("plus", us_scan) == (0xBB, True)
    assert w.resolve_vk("minus", us_scan) == (0xBD, False)
    assert w.resolve_vk("equal", us_scan) == (0xBB, False)


@pytest.mark.parametrize("name", sorted(PUNCT_NAMES))
def test_every_punct_name_maps(name):
    vk, shift = w.resolve_vk(name, us_scan)
    assert vk == US[PUNCT_CHAR[name]] & 0xFF
    assert shift == bool(US[PUNCT_CHAR[name]] & 0x100)


def test_letters_and_digits_use_fixed_vk_without_shift():
    calls = []

    def scan(ch):
        calls.append(ch)
        return -1
    assert w.resolve_vk("l", scan) == (ord("L"), False)
    assert w.resolve_vk("L", scan) == (ord("L"), False)  # no implicit shift
    assert w.resolve_vk("7", scan) == (ord("7"), False)
    assert calls == []  # layout independent


@pytest.mark.parametrize("name, vk", [("Return", 0x0D), ("F5", 0x74), ("F24", 0x87), ("super", 0x5B),
                                      ("Prior", 0x21), ("space", 0x20)])
def test_named_keys(name, vk):
    assert w.resolve_vk(name, us_scan) == (vk, False)


def test_unknown_or_missing_keys_raise():
    with pytest.raises(BackendError):
        w.resolve_vk("XF86AudioMute", us_scan)
    with pytest.raises(BackendError):
        w.resolve_vk("ж", us_scan)  # not on the US layout
    with pytest.raises(BackendError):
        w.resolve_vk("plus", lambda ch: None)


def test_char_missing_from_layout_names_it():
    with pytest.raises(BackendError, match="layout"):
        w.resolve_vk("bracketleft", lambda ch: -1)  # "[" on a Russian layout


def test_non_ascii_char_uses_layout():
    assert w.resolve_vk("ж", lambda ch: 0xBA) == (0xBA, False)


# ---------- app detection ----------

@pytest.mark.parametrize("path, web", [
    (r"C:\Program Files\Google\Chrome\Application\chrome.exe", True),
    (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", True),
    (r"C:\Users\u\AppData\Local\Yandex\YandexBrowser\Application\browser.exe", True),
    (r"C:\Windows\notepad.exe", False),
    (r"C:\Program Files\CodeBlocks\codeblocks.exe", False),
])
def test_is_web_app(path, web, monkeypatch):
    monkeypatch.setattr(w.os, "path", __import__("ntpath"))
    assert w.is_web_app(path) is web


def test_is_web_app_detects_electron_asar(tmp_path):
    exe = tmp_path / "Whatever.exe"
    exe.write_text("")
    assert not w.is_web_app(str(exe))
    (tmp_path / "resources").mkdir()
    (tmp_path / "resources" / "app.asar").write_text("")
    assert w.is_web_app(str(exe))


def test_matcher_is_shared():
    from desktop_control import a11y
    assert w.matcher is a11y.matcher


# ---------- backend-level guards ----------

def test_scroll_clamps_amount(monkeypatch):
    b = object.__new__(w.WindowsBackend)
    sent = []
    monkeypatch.setattr(w.time, "sleep", lambda s: None)
    b.move = lambda x, y: None
    b._send = lambda events: sent.append(events)
    b.scroll(0, 0, "down", 1000)
    assert len(sent) == 30
    sent.clear()
    b.scroll(0, 0, "up", -5)
    assert len(sent) == 1


def test_doctor_covers_screenshot():
    assert w.WindowsBackend.doctor_covers_screenshot is True


# ---------- window filter ----------

class FakeWinApi:
    """Just enough of _Api for _is_app_window: one window with configurable traits."""

    def __init__(self, owner=0, exstyle=0, cloaked=0, cls="#32770", title_len=7):
        self.owner, self.exstyle, self.cloaked_v, self.cls, self.title_len = owner, exstyle, cloaked, cls, title_len

    def IsWindowVisible(self, h):
        return 1

    def GetWindow(self, h, cmd):
        return self.owner if cmd == 4 else 0

    def GetWindowTextLengthW(self, h):
        return self.title_len

    def GetWindowLongW(self, h, idx):
        return self.exstyle

    def DwmGetWindowAttribute(self, h, attr, ptr, size):
        if attr == 14:
            w.ctypes.cast(ptr, w.ctypes.POINTER(w.DWORD))[0] = self.cloaked_v
            return 0
        return 1

    def GetClassNameW(self, h, buf, n):
        buf.value = self.cls
        return len(self.cls)


def _backend_with(api):
    b = object.__new__(w.WindowsBackend)
    b.api = api
    return b


def test_owned_dialog_is_listed():
    # "Save As" is owned by the editor window: it must be visible to list_windows/focus_window
    assert _backend_with(FakeWinApi(owner=0x1234))._is_app_window(0x5678) is True


def test_owned_tool_palette_and_cloaked_are_dropped():
    assert _backend_with(FakeWinApi(owner=0x1234, exstyle=0x80))._is_app_window(1) is False  # WS_EX_TOOLWINDOW
    assert _backend_with(FakeWinApi(cloaked=1))._is_app_window(1) is False
    assert _backend_with(FakeWinApi(title_len=0))._is_app_window(1) is False
    assert _backend_with(FakeWinApi(cls="Progman"))._is_app_window(1) is False


# ---------- launch: .cmd/.bat go through cmd.exe ----------

def _launch_env(monkeypatch, path):
    b = object.__new__(w.WindowsBackend)
    started = []
    monkeypatch.setattr(w.WindowsBackend, "_find_app", staticmethod(lambda n: (path, "PATH") if n == "code" else None))
    monkeypatch.setattr(w.subprocess, "Popen", lambda args, **kw: started.append(args))
    return b, started


@pytest.mark.parametrize("arg", ["a&calc", "x|y", "<in", ">out", "a^b", "%PATH%"])
def test_cmd_target_refuses_shell_metachars(monkeypatch, arg):
    b, started = _launch_env(monkeypatch, r"C:\VS Code\bin\code.cmd")
    with pytest.raises(BackendError, match="cmd"):
        b.launch(f"code {arg}")
    assert started == []


def test_bat_target_with_plain_args_starts(monkeypatch):
    b, started = _launch_env(monkeypatch, r"C:\tools\code.BAT")
    b.launch("code --new-window C:\\work", accessibility=False)
    assert started and started[0][1:] == ["--new-window", "C:\\work"]


def test_exe_target_keeps_ampersand(monkeypatch):
    # CreateProcess on an .exe does not parse "&": no need to refuse it
    b, started = _launch_env(monkeypatch, r"C:\Program Files\App\code.exe")
    b.launch("code a&b", accessibility=False)
    assert started and started[0][1:] == ["a&b"]


# ---------- punctuation in shortcuts is layout independent ----------

RU = {".": 0xBF, ",": 0x1BF, "/": 0x1DC, ";": 0x134, "-": 0xBD, "=": 0xBB}  # ЙЦУКЕН: "." sits on the US "/" key


def ru_scan(ch):
    return RU.get(ch, -1)


@pytest.mark.parametrize("name", sorted(PUNCT_NAMES))
def test_shortcut_punct_uses_us_keys_on_any_layout(name):
    # with ctrl/alt every punctuation key is the US physical key, whatever the layout says
    assert w.resolve_vk(name, ru_scan, shortcut=True) == w.resolve_vk(name, us_scan)


def test_shortcut_punct_ignores_layout():
    calls = []

    def scan(ch):
        calls.append(ch)
        return -1
    assert w.resolve_vk("slash", scan, shortcut=True) == (0xBF, False)
    assert w.resolve_vk("bracketleft", scan, shortcut=True) == (0xDB, False)  # missing on Russian, still works
    assert calls == []


def test_plain_punct_still_follows_layout():
    assert w.resolve_vk("period", ru_scan) == (0xBF, False)


def _keys_backend(scan_table):
    b = object.__new__(w.WindowsBackend)
    sent = []

    class Api:
        def GetForegroundWindow(self):
            return 1

        def GetWindowThreadProcessId(self, h, p):
            return 2

        def GetKeyboardLayout(self, tid):
            return 0x0419

        def VkKeyScanExW(self, ch, hkl):
            return scan_table.get(ch, -1)
    b.api = Api()
    b._key = lambda vk, up: (vk, up)
    b._send = lambda events: sent.append(list(events))
    return b, sent


def test_ctrl_slash_on_russian_layout_presses_us_slash_key(monkeypatch):
    monkeypatch.setattr(w.time, "sleep", lambda s: None)
    b, sent = _keys_backend(RU)
    b.keys(["ctrl+slash"])
    assert sent == [[(0x11, False), (0xBF, False)], [(0xBF, True), (0x11, True)]]


def test_alt_period_on_russian_layout_presses_us_period_key(monkeypatch):
    monkeypatch.setattr(w.time, "sleep", lambda s: None)
    b, sent = _keys_backend(RU)
    b.keys(["alt+period"])
    assert sent[0] == [(0x12, False), (0xBE, False)]


# ---------- terminals: a newline would run the command ----------

@pytest.mark.parametrize("exe, term", [
    (r"C:\Program Files\WindowsApps\Microsoft.WindowsTerminal_1.0\WindowsTerminal.exe", True),
    (r"C:\Windows\System32\conhost.exe", True), (r"C:\Windows\System32\cmd.exe", True),
    (r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe", True), (r"C:\Program Files\PowerShell\7\pwsh.exe", True),
    (r"C:\x\wt.exe", True), (r"C:\Git\usr\bin\mintty.exe", True), (r"C:\x\Alacritty.exe", True),
    (r"C:\x\wezterm-gui.exe", True), (r"C:\Windows\notepad.exe", False), ("", False),
])
def test_is_terminal_exe(exe, term):
    assert w.is_terminal_exe(exe) is term


def _typing_backend(exe):
    b = object.__new__(w.WindowsBackend)
    sent = []
    b._foreground_exe = lambda: exe
    b._send_specs = lambda specs: sent.extend(specs)
    return b, sent


def test_multiline_text_in_terminal_is_refused(monkeypatch):
    monkeypatch.setattr(w.time, "sleep", lambda s: None)
    b, sent = _typing_backend(r"C:\Windows\System32\cmd.exe")
    with pytest.raises(BackendError, match="in a terminal"):
        b.type_text("echo 1\nrm -rf x")
    assert sent == []


def test_one_trailing_newline_in_terminal_is_plain_return(monkeypatch):
    monkeypatch.setattr(w.time, "sleep", lambda s: None)
    b, sent = _typing_backend(r"C:\Program Files\PowerShell\7\pwsh.exe")
    b.type_text("dir\n")
    assert ("vk", w.VK_SHIFT, False) not in sent  # Return, not Shift+Enter
    assert sent[-2:] == [("vk", w.VK_RETURN, False), ("vk", w.VK_RETURN, True)]
    assert [c for k, c, up in sent if k == "unicode" and not up] == [ord(c) for c in "dir"]


def test_newline_outside_terminal_is_still_shift_enter(monkeypatch):
    monkeypatch.setattr(w.time, "sleep", lambda s: None)
    b, sent = _typing_backend(r"C:\Windows\notepad.exe")
    b.type_text("a\nb")
    assert list(w.NEWLINE_GROUP) == sent[2:6]


# ---------- release_all ----------

def test_release_all_releases_buttons_and_modifiers_and_never_raises():
    b = object.__new__(w.WindowsBackend)
    calls = []

    def send(events):
        calls.append(events[0])
        if len(calls) == 1:
            raise BackendError("UAC")  # the first failure must not stop the rest
        return 1
    b._send = send
    b._key = lambda vk, up: ("key", vk, up)
    b._mouse = lambda flags, *a, **k: ("mouse", flags)
    b.release_all()
    keys = {c[1] for c in calls if c[0] == "key"}
    assert {0x10, 0x11, 0x12, 0x5B} <= keys and all(c[2] for c in calls if c[0] == "key")
    assert {("mouse", w.BUTTON_FLAGS[x][1]) for x in ("left", "right", "middle")} <= set(calls)


def test_release_all_survives_any_exception():
    b = object.__new__(w.WindowsBackend)
    b._send = lambda events: (_ for _ in ()).throw(OSError("boom"))
    b._key = lambda vk, up: vk
    b._mouse = lambda flags, *a, **k: flags
    b.release_all()


# ---------- a11y_focus ----------

class FakeEl:
    def __init__(self, takes_focus=True, raises=False):
        self.takes_focus, self.raises, self.focus_calls = takes_focus, raises, 0
        self.CurrentHasKeyboardFocus = False

    def SetFocus(self):
        self.focus_calls += 1
        if self.raises:
            raise OSError("E_FAIL")
        if self.takes_focus:
            self.CurrentHasKeyboardFocus = True


def _focus_backend(monkeypatch, el):
    b = object.__new__(w.WindowsBackend)
    monkeypatch.setattr(w.time, "sleep", lambda s: None)
    b._run_uia = lambda fn, timeout=30: fn()
    b._uia = lambda: (None, None, None)
    b._resolve = lambda window, item: (el, {"role": "entry", "name": "q"}) if el else (None, None)
    return b


def test_a11y_focus_ok_only_when_confirmed(monkeypatch):
    el = FakeEl()
    assert _focus_backend(monkeypatch, el).a11y_focus({}, {"path": "1"}) == {"ok": True}
    assert el.focus_calls == 1


def test_a11y_focus_not_confirmed_is_failure(monkeypatch):
    r = _focus_backend(monkeypatch, FakeEl(takes_focus=False)).a11y_focus({}, {"path": "1"})
    assert r["ok"] is False and r["error"]


def test_a11y_focus_setfocus_error_is_failure(monkeypatch):
    r = _focus_backend(monkeypatch, FakeEl(raises=True)).a11y_focus({}, {"path": "1"})
    assert r["ok"] is False and "E_FAIL" in r["error"]


def test_a11y_focus_stale(monkeypatch):
    assert _focus_backend(monkeypatch, None).a11y_focus({}, {"path": "1"}) == {"error": "stale"}


# ---------- flags and doctor ----------

def test_capability_flags():
    assert w.WindowsBackend.doctor_covers_takeover is True  # doctor has a "human detector" row
    assert w.WindowsBackend.cursor_is_real is True  # GetCursorPos
    assert w.WindowsBackend.active_is_known is True  # GetForegroundWindow


def _doctor_rows(monkeypatch, idle=1000, layout_fails=False):
    from types import SimpleNamespace

    from PIL import Image
    b = object.__new__(w.WindowsBackend)
    b.dpi_note = "per-monitor v2"

    class Api:
        user32 = SimpleNamespace()  # no DPI functions: the DPI check cannot run

        def GetForegroundWindow(self):
            return 1

        def GetWindowThreadProcessId(self, h, p):
            return 2

        def GetKeyboardLayout(self, tid):
            if layout_fails:
                raise OSError("no layout")
            return 0x0409
    b.api = Api()
    monkeypatch.setattr(w.sys, "getwindowsversion", lambda: SimpleNamespace(major=10, build=22631), raising=False)
    b.monitors = lambda: [{"left": 0, "top": 0, "width": 100, "height": 100}] * 2
    b.grab = lambda *a: Image.new("RGB", (32, 32))
    b._run_uia = lambda fn, timeout=30: True
    b._uia = lambda: True
    b.idle_ms = lambda: idle
    return {name: (ok, detail) for name, ok, detail in b.doctor()}


def test_doctor_unverified_rows_are_none(monkeypatch):
    rows = _doctor_rows(monkeypatch, layout_fails=True)
    assert rows["DPI awareness"][0] is None  # could not check, not a failure
    assert rows["keyboard layout"][0] is None
    assert all(ok in (True, False, None) for ok, _ in rows.values())


def test_doctor_takeover_row(monkeypatch):
    assert _doctor_rows(monkeypatch)["human detector"][0] is True
    assert _doctor_rows(monkeypatch, idle=None)["human detector"][0] is False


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


def fake_mss(monkeypatch, monitors):
    import sys
    import types

    class Ctx:
        def __init__(self, *a, **k):
            self.monitors = monitors

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    mod = types.ModuleType("mss")
    mod.MSS = Ctx
    monkeypatch.setitem(sys.modules, "mss", mod)


MON = dict(left=-1920, top=0, width=3840, height=1080)


@pytest.mark.parametrize("kind", [dict, _GetItemOnly, _AttrOnly])
def test_windows_monitors_accepts_any_mss_monitor_type(monkeypatch, kind):
    fake_mss(monkeypatch, [kind(**MON), kind(**{**MON, "left": 0, "width": 1920})])
    b = object.__new__(w.WindowsBackend)
    mons = b.monitors()
    assert mons[0] == MON and mons[1]["width"] == 1920
    assert all(set(m) == {"left", "top", "width", "height"} for m in mons)


def test_mss_major_version_is_pinned():
    import pathlib
    import re
    text = (pathlib.Path(__file__).parent.parent / "pyproject.toml").read_text()
    assert re.search(r'"mss>=9,\s*<11"', text)


def test_install_ps1_prints_bypass_hint_first():
    import pathlib
    lines = (pathlib.Path(__file__).parent.parent / "install.ps1").read_text(encoding="utf-8").splitlines()
    first_cmd = next(i for i, ln in enumerate(lines) if ln.strip() and not ln.lstrip().startswith("#"))
    assert lines[first_cmd].startswith("Write-Host")
    assert "powershell -ExecutionPolicy Bypass -File install.ps1" in lines[first_cmd]


# ---------- persistent mss ----------

class _Shot:
    size = (2, 1)
    bgra = bytes([1, 2, 3, 0, 4, 5, 6, 0])


def counting_mss(monkeypatch, fail=0):
    """A fake mss module whose instances count creations, closes and grabs."""
    import sys
    import types
    log = {"made": 0, "closed": 0, "grabs": 0, "fail": fail}

    class Inst:
        def __init__(self, *a, **k):
            log["made"] += 1
            self.monitors = [dict(MON), dict(MON)]

        def grab(self, region):
            log["grabs"] += 1
            if log["fail"]:
                log["fail"] -= 1
                raise RuntimeError("gdi gone")
            return _Shot()

        def close(self):
            log["closed"] += 1
    mod = types.ModuleType("mss")
    mod.MSS = Inst
    monkeypatch.setitem(sys.modules, "mss", mod)
    return log


def _win_backend(sig=None):
    from types import SimpleNamespace
    b = object.__new__(w.WindowsBackend)
    box = {"sig": sig or [0, 0, 100, 100, 1]}
    b.api = SimpleNamespace(GetSystemMetrics=lambda i: box["sig"][i - 76])
    return b, box


def test_grab_reuses_one_mss_per_thread(monkeypatch):
    log = counting_mss(monkeypatch)
    b, _ = _win_backend()
    for _ in range(5):
        img = b.grab(0, 0, 2, 1)
    b.monitors()
    assert img.getpixel((0, 0)) == (3, 2, 1)
    assert log["made"] == 1 and log["grabs"] == 5 and log["closed"] == 0


def test_each_thread_gets_its_own_mss(monkeypatch):
    import threading
    log = counting_mss(monkeypatch)
    b, _ = _win_backend()
    b.grab(0, 0, 2, 1)
    t = threading.Thread(target=lambda: b.grab(0, 0, 2, 1))
    t.start()
    t.join()
    b.grab(0, 0, 2, 1)
    assert log["made"] == 2


def test_mss_is_recreated_after_a_failed_grab(monkeypatch):
    log = counting_mss(monkeypatch, fail=1)
    b, _ = _win_backend()
    assert b.grab(0, 0, 2, 1).size == (2, 1)  # one retry on a fresh instance
    assert log["made"] == 2 and log["closed"] == 1


def test_mss_error_is_raised_when_the_retry_fails_too(monkeypatch):
    log = counting_mss(monkeypatch, fail=2)
    b, _ = _win_backend()
    with pytest.raises(RuntimeError):
        b.grab(0, 0, 2, 1)
    assert log["closed"] == 2
    b.grab(0, 0, 2, 1)  # the next call starts clean
    assert log["made"] == 3


def test_mss_is_recreated_when_monitors_change(monkeypatch):
    log = counting_mss(monkeypatch)
    b, box = _win_backend()
    b.grab(0, 0, 2, 1)
    box["sig"] = [-1920, 0, 3840, 1080, 2]  # a second monitor was plugged in
    b.monitors()
    assert log["made"] == 2 and log["closed"] == 1


# ---------------- COM lifetime ----------------

LATE_RELEASE = """
import gc
from desktop_control.backends.windows import WindowsBackend
b = WindowsBackend()
class Loop: pass
def grab():
    loop = Loop()
    loop.me, loop.els = loop, [b._uia()[1].GetRootElement() for _ in range(50)]
gc.disable()
b._run_uia(grab)
b._pool.shutdown(wait=True)
gc.collect()
print("alive")
"""


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_elements_freed_after_the_uia_thread_ended_do_not_crash():
    p = subprocess.run([sys.executable, "-X", "faulthandler", "-c", LATE_RELEASE], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0 and p.stdout.strip() == "alive" and "fatal exception" not in p.stderr, p.stderr[-2000:]
