"""DESKTOP_ALLOW_APPS / DESKTOP_DENY_APPS (app_rules.py), on mocks: no display needed."""
from __future__ import annotations

import io
import json

import pytest
from conftest import FakeBackend
from PIL import Image

import desktop_control.app_rules as R
import desktop_control.server as server
from desktop_control.backends.base import BackendError

SECRET = "Family passwords.kdbx"
WHITE, BLACK = (255, 255, 255), (0, 0, 0)


def win(wid, app, x, y, w, h, title="", active=False, hidden=False):
    return {"id": wid, "title": title or app, "app": app, "pid": 1, "x": x, "y": y, "w": w, "h": h,
            "active": active, "hidden": hidden, "desk": 0}


class Desk(FakeBackend):
    """kate over a part of keepassxc, a free desktop to the right. Real pixels = 2 x screenshot pixels."""
    order = True

    def __init__(self):
        super().__init__()
        self.wins = [win("0x1", "keepassxc.KeePassXC", 0, 0, 1000, 1000, SECRET),
                     win("0x2", "org.kde.kate", 600, 0, 1000, 1000, "notes", active=True)]
        self.pic = Image.new("RGB", (2732, 1536), WHITE)
        self.on_key = {}

    def grab(self, left, top, width, height):
        return self.pic.crop((left, top, left + width, top + height))

    def on_screen(self, rows):
        return super().on_screen(rows)[0], self.order

    def covering(self, window):
        at = next(n for n, w in enumerate(self.wins) if w["id"] == window["id"])
        return [w["title"] for w in self.wins[at + 1:]] if self.order else None

    def a11y_tree(self, window, query="", role=""):
        r = super().a11y_tree(window, query, role)
        return {**r, "total": len(r["items"])}

    def keys(self, combos):
        super().keys(combos)
        for c in combos:
            if c in self.on_key:
                self.activate(self.on_key[c])

    def activate(self, wid):
        for w in self.wins:
            w["active"] = w["id"] == wid

    def a11y_text(self, window):
        self.calls.append(("a11y_text", window["id"]))
        return "text of the window"

    def did(self, *names):
        return [c for c in self.calls if c[0] in names]


INPUT = ("move", "click", "button", "scroll", "keys", "type_text", "a11y_act", "a11y_set_text", "focus", "launch")


@pytest.fixture
def desk(fake, monkeypatch):
    def start(deny="", allow="", order=True):
        monkeypatch.setattr(server, "RULES", R.AppRules({"DESKTOP_DENY_APPS": deny, "DESKTOP_ALLOW_APPS": allow}))
        b = Desk()
        b.order, b.clock = order, fake.clock
        server.set_backend(b)
        return b
    return start


def picture(out):
    return Image.open(io.BytesIO(out[1].data)).convert("RGB")


def dark(img, x, y):
    return sum(img.getpixel((x, y))) < 60


# ---- matching ----

@pytest.mark.parametrize("app,names,hit", [
    ("org.kde.kate", "kate", True), ("org.kde.kate", "KATE", True), ("Kate", "kate", True),
    ("org.kde.kate", "org.kde.kate", True), ("org.kde.kate", "kat", False), ("skate", "kate", False),
    ("keepassxc.KeePassXC", "keepassxc", True), ("KeePassXC.exe", "keepassxc", True), ("", "kate", False),
    ("kate-notes", "kate", False), ("1Password", "1password", True), ("Google Chrome", "google chrome", True)])
def test_matching_whole_name_or_part_between_dots(app, names, hit):
    assert R.AppRules({"DESKTOP_DENY_APPS": names}).allowed(app) is not hit
    assert R.AppRules({"DESKTOP_ALLOW_APPS": names}).allowed(app) is hit


def test_deny_is_stronger_and_empty_is_off():
    r = R.AppRules({"DESKTOP_ALLOW_APPS": "kate, zen", "DESKTOP_DENY_APPS": " kate ,"})
    assert not r.allowed("org.kde.kate") and r.allowed("zen") and not r.allowed("firefox")
    for env in ({}, {"DESKTOP_ALLOW_APPS": "", "DESKTOP_DENY_APPS": " , "}):
        assert not R.AppRules(env).on


def test_off_leaves_the_backend_untouched(desk):
    b = desk()
    assert not [k for k in b.__dict__ if callable(b.__dict__[k]) and k in R.WRAPPED]
    assert SECRET in server.list_windows()
    server.key("super")
    assert b.did("keys")


# ---- mouse ----

def test_mouse_goes_by_the_top_window(desk):
    b = desk(deny="keepassxc")
    server.click(400, 100)  # kate lies over keepassxc here (real 800,200)
    assert b.did("click")
    for act in (lambda: server.click(100, 100), lambda: server.move_mouse(100, 100), lambda: server.scroll(100, 100)):
        b.calls.clear()
        with pytest.raises(BackendError, match="DESKTOP_DENY_APPS") as e:
            act()
        assert SECRET not in str(e.value) and not b.did(*INPUT)
    server.click(1200, 100)  # the empty desktop: a deny list does not mind


def test_mouse_with_unknown_order_needs_every_window_there_allowed(desk):
    b = desk(deny="keepassxc", order=False)
    with pytest.raises(BackendError):
        server.click(400, 100)
    assert not b.did("click")
    server.click(600, 100)


def test_allow_list_refuses_a_point_without_a_window(desk):
    b = desk(allow="kate")
    server.click(400, 100)
    b.calls.clear()
    for x in (100, 1200):
        with pytest.raises(BackendError, match="DESKTOP_ALLOW_APPS"):
            server.click(x, 100)
    assert not b.did(*INPUT)


def test_unknown_windows_refuse(desk):
    for rules in ({"deny": "keepassxc"}, {"allow": "kate"}):
        b = desk(**rules)
        b.windows = lambda: (_ for _ in ()).throw(BackendError("no list"))
        server.RULES.attached = None
        server.RULES.attach(b)
        with pytest.raises(BackendError):
            server.click(400, 100)
        with pytest.raises(BackendError):
            server.screenshot()
        with pytest.raises(BackendError):
            server.type_text("a")
        assert not b.did(*INPUT)


def test_drag_checks_both_ends_and_the_way(desk):
    b = desk(deny="keepassxc")
    b.wins = [win("0x1", "keepassxc", 1000, 0, 10, 1000, SECRET), win("0x2", "kate", 0, 0, 1000, 1000, active=True)]
    server.drag(10, 10, 400, 10)
    for a, z in ((10, 502), (502, 10), (10, 900)):  # the end, the start, a strip 10 px wide on the way
        b.calls.clear()
        with pytest.raises(BackendError):
            server.drag(a, 10, z, 10)
        assert not b.did(*INPUT)


def test_super_click_refused_with_an_allow_list(desk):
    b = desk(allow="kate")
    with pytest.raises(BackendError, match="super"):
        server.click(400, 100, modifiers="super")
    assert not b.did("click")


# ---- keyboard ----

def test_keyboard_goes_by_the_active_window(desk):
    b = desk(deny="keepassxc")
    server.type_text("a")
    b.activate("0x1")
    b.calls.clear()
    for act in (lambda: server.type_text("a"), lambda: server.key("Return"), lambda: server.type_text("", html="<b>a</b>")):
        with pytest.raises(BackendError) as e:
            act()
        assert SECRET not in str(e.value)
    assert not b.did(*INPUT)


def test_no_active_window(desk):
    b = desk(allow="kate")
    b.activate("")
    with pytest.raises(BackendError):
        server.key("a")
    b = desk(deny="keepassxc")
    b.activate("")
    with pytest.raises(BackendError):  # keepassxc is on the screen and may have the focus
        server.key("a")
    b.wins[0]["hidden"] = True
    server.key("a")


def test_active_not_known_reliably(desk):
    b = desk(allow="kate")
    b.active_is_known = False
    with pytest.raises(BackendError):
        server.key("a")
    assert not b.did("keys")


@pytest.mark.parametrize("combo", ["super", "super+l", "shift+super+Left", "alt+Tab", "alt+shift+Tab", "shift+alt+Tab", "alt+F2",
                                   "alt+space", "alt+F3", "ctrl+Escape", "ctrl+shift+Escape", "ctrl+alt+t",
                                   "alt+ctrl+Delete", "win+r", "a alt+Tab"])
def test_ways_out_are_refused_with_an_allow_list(desk, combo):
    b = desk(allow="kate")
    with pytest.raises(BackendError, match="DESKTOP_ALLOW_APPS"):
        server.key(combo)
    assert not b.did("keys")
    b = desk(deny="keepassxc")
    server.key(combo)  # a deny list alone does not forbid them
    assert b.did("keys")


def test_other_keys_stay(desk):
    b = desk(allow="kate")
    server.key("alt+F4 ctrl+s Tab Escape shift+Tab ctrl+shift+t alt+Left")
    assert len(b.did("keys")) == 7


def test_macos_keys(desk):
    b = desk(allow="kate")
    b.name = "macos"
    server.key("cmd+c")
    for combo in ("cmd+Tab", "cmd+shift+Tab", "cmd+space"):
        with pytest.raises(BackendError):
            server.key(combo)


def test_a_key_that_brings_a_foreign_window_up(desk):
    b = desk(deny="keepassxc")
    b.on_key = {"F9": "0x1"}
    out = server.key("F9")
    assert "pressed F9" in out and "keepassxc" in out.casefold() and SECRET not in out
    with pytest.raises(BackendError):
        server.key("a")
    assert b.did("keys") == [("keys", ["F9"])]


def test_the_check_comes_between_the_keys_of_one_call(desk):
    b = desk(deny="keepassxc")
    b.on_key = {"F9": "0x1"}
    with pytest.raises(BackendError, match="1 of 3"):
        server.key("F9 a Return")
    assert b.did("keys") == [("keys", ["F9"])]


def test_batch_stops_after_the_key(desk):
    b = desk(deny="keepassxc")
    b.on_key = {"F9": "0x1"}
    out = server.batch([{"tool": "key", "combo": "F9"}, {"tool": "click", "x": 700, "y": 100}], look=False)
    assert "ERROR in key" in out and "skipped" in out and SECRET not in out
    assert not b.did("click")


# ---- elements, windows, launch ----

def test_elements_focus_and_reading_of_a_denied_window(desk):
    b = desk(deny="keepassxc")
    acts = [lambda: server.ui_find(window="keepassxc"), lambda: server.read_text(window="0x1"),
            lambda: server.wait_for("x", window="keepassxc", timeout=0), lambda: server.focus_window("keepassxc"),
            lambda: server.wait_for("x", window="keepassxc", timeout=0, gone=True),
            lambda: server.ui_click(query="Сохранить", window="keepassxc"),
            lambda: server.ui_set_text(query="Поиск", text="a", window="keepassxc"),
            lambda: server.key("a", window="keepassxc"), lambda: server.screenshot(window="keepassxc")]
    for act in acts:
        b.calls.clear()
        with pytest.raises(BackendError, match="DESKTOP_DENY_APPS") as e:
            act()
        assert SECRET not in str(e.value)
        assert not b.did(*INPUT, "a11y_tree", "a11y_text", "a11y_focus")
    server.ui_click(query="Сохранить")
    assert b.did("a11y_act")


def test_the_denied_active_window_is_not_read_either(desk):
    b = desk(deny="keepassxc")
    b.activate("0x1")
    for act in (server.ui_find, server.read_text, lambda: server.wait_for("x", timeout=0)):
        with pytest.raises(BackendError):
            act()
    assert not b.did("a11y_tree", "a11y_text")


def test_old_element_numbers_do_not_help(desk):
    b = desk(deny="keepassxc")
    server._state["tree"] = {"win": b.windows()[0], "items": b.items, "total": 2, "window": "x"}
    with pytest.raises(BackendError):
        server.ui_click(1)
    assert not b.did(*INPUT)


def test_launch(desk, monkeypatch):
    monkeypatch.setattr(R.sys, "platform", "linux")
    monkeypatch.setattr(R.desktop_entry, "find_ids", lambda q: {"passwords": ["org.keepassxc.KeePassXC"],
                                                                "editor": ["org.kde.kate"], "x": ["wrapped"]}.get(q, []))
    monkeypatch.setattr(R.desktop_entry, "exec_for", lambda i: {"wrapped": ["env", "A=1", "/usr/bin/keepassxc"]}.get(i))
    monkeypatch.setattr(R, "opener", lambda target: {"https://a.b": "org.mozilla.firefox", "/x/a.kdbx": "org.keepassxc.KeePassXC"}.get(target))
    b = desk(deny="keepassxc")
    for app in ("keepassxc", "passwords", "x", "/x/a.kdbx", "/x/unknown", "KeePassXC"):
        with pytest.raises(BackendError):
            server.launch(app)
    assert not b.did("launch")
    server.launch("editor")
    server.launch("https://a.b")
    b = desk(allow="kate")
    server.launch("editor")
    server.launch("kate")
    for app in ("firefox", "https://a.b", "mailto:x@y"):
        with pytest.raises(BackendError):
            server.launch(app)
    assert len(b.did("launch")) == 2


# ---- titles ----

def test_titles_are_hidden_everywhere(desk):
    b = desk(deny="keepassxc")
    out = server.list_windows()
    assert SECRET not in out and '"[hidden]"' in out and "notes" in out
    with pytest.raises(BackendError, match="not found"):  # nor does a search tell that the title is there
        server.focus_window("Family")
    assert SECRET not in server.screenshot(window="kate")[0]
    b.wins.append(b.wins.pop(0))  # keepassxc on top of kate now
    info = server.screenshot(window="kate")[0]
    assert "covered" in info and "[hidden]" in info and SECRET not in info
    b.activate("0x1")
    assert SECRET not in server.screenshot()[0]


def test_news_of_a_denied_window(desk):
    b = desk(deny="keepassxc")
    secret = b.wins.pop(0)
    server.click(600, 100)
    b.wins.append({**secret, "x": 2000})
    out = server.click(600, 100)
    assert "new window" in out and "[hidden]" in out and SECRET not in out
    b.activate("0x1")
    assert SECRET not in server.click(600, 100)
    b.wins.pop()
    out = server.click(600, 100)
    assert "window closed" in out and SECRET not in out


def test_cheap_window_ids_with_titles_do_not_leak(desk):
    """Backends that answer window_ids themselves (KDE, GNOME) have their own titles."""
    class Kde(Desk):
        def window_ids(self, active_only=False):
            return {"active": "0x1", "ids": None if active_only else {w["id"]: None for w in self.wins}}

        def window_title(self, wid):
            return next(w["title"] for w in self.wins if w["id"] == wid)
    desk(deny="keepassxc")
    b = Kde()
    server.set_backend(b)
    assert b.window_title("0x1") == "[hidden]" and b.window_title("0x2") == "notes"
    b.window_ids = None
    raw = Kde()
    raw.window_ids = lambda active_only=False: {"active": "0x1", "ids": {"0x1": SECRET, "0x2": "notes"}}
    server.set_backend(raw)
    assert raw.window_ids()["ids"] == {"0x1": "[hidden]", "0x2": "notes"}


def test_doctor_names_the_rules_without_titles(desk):
    desk(deny="keepassxc", allow="kate")
    out = server.doctor()
    assert "keepassxc" in out and "kate" in out and SECRET not in out
    desk()
    assert "app rules" not in server.doctor()


# ---- pictures ----

def test_blacked_out_except_where_an_allowed_window_covers_it(desk):
    desk(deny="keepassxc")
    img = picture(server.screenshot())
    assert dark(img, 20, 300) and dark(img, 290, 490)
    assert not dark(img, 310, 300) and not dark(img, 900, 300)
    desk(deny="keepassxc", order=False)
    img = picture(server.screenshot())
    assert dark(img, 20, 300) and dark(img, 490, 300) and not dark(img, 510, 300)


def test_an_allow_list_blacks_out_everything_else(desk):
    b = desk(allow="kate")
    b.wins[0]["app"] = "firefox"
    img = picture(server.screenshot())
    assert dark(img, 20, 300) and not dark(img, 310, 300)


def test_minimized_windows_are_not_blacked_out_unknown_ones_are(desk):
    b = desk(deny="keepassxc")
    b.wins[0]["hidden"] = True
    assert not dark(picture(server.screenshot()), 20, 300)
    b.wins[0]["hidden"] = None
    assert dark(picture(server.screenshot()), 20, 300)


def test_zoom_and_ocr_see_black(desk, monkeypatch):
    desk(deny="keepassxc")
    assert dark(picture(server.zoom(0, 0, 100, 100)), 50, 50)
    seen = []
    monkeypatch.setattr(server.OCR, "available", lambda: True)
    monkeypatch.setattr(server.OCR, "read", lambda img: seen.append(img) or [])
    server.find_text("a", 0, 0, 100, 100)
    server.find_text()
    assert seen[0].getcolors() == [(200 * 200, BLACK)]
    assert seen[1].getpixel((10, 10)) == BLACK and seen[1].getpixel((800, 10)) == WHITE


def test_a_window_that_appears_while_the_picture_is_taken(desk):
    b = desk(deny="keepassxc")
    late = b.wins.pop(0)
    raw = Desk.grab

    def grab(*a):
        b.wins.insert(0, late)
        return raw(b, *a)
    b.grab = grab
    server.RULES.attached = None
    server.RULES.attach(b)
    assert dark(picture(server.screenshot()), 20, 300)


def test_changes_under_the_black_do_not_count(desk):
    b = desk(deny="keepassxc")
    server.screenshot()
    b.pic.paste((255, 0, 0), (100, 100, 500, 500))
    assert isinstance(server.screenshot(skip_if_unchanged=True), str)
    b.click = lambda *a, **k: b.pic.paste((0, 0, 255), (100, 100, 500, 500))
    server.RULES.attached = None
    server.RULES.attach(b)
    out = server.click(600, 100)
    assert "no visible change" in out and "changed area" not in out


def test_the_shared_frame_of_a_backend_is_not_painted_on(desk):
    b = desk(deny="keepassxc")
    b.grab = lambda *a: b.pic
    server.RULES.attached = None
    server.RULES.attach(b)
    server.screenshot()
    assert b.pic.getpixel((10, 10)) == WHITE


# ---- window order and boxes of the backends ----

def test_x11_boxes_take_in_the_title_bar_and_leave_out_the_shadow():
    from desktop_control.backends.x11 import X11Backend

    props = {(0, "_NET_CLIENT_LIST_STACKING"): [2, 1, 3], (0, "_NET_CURRENT_DESKTOP"): [0],
             (1, "_NET_FRAME_EXTENTS"): [1, 2, 30, 3], (2, "_GTK_FRAME_EXTENTS"): [10, 10, 5, 15],
             (3, "_NET_WM_DESKTOP"): [1]}

    class Xl:
        root, alive = 0, True

        def prop_ints(self, w, name):
            return props.get((w, name))
    b = X11Backend.__new__(X11Backend)
    b._xl = Xl()
    rows = [win("0x00000001", "a", 100, 100, 50, 50), win("0x00000002", "b", 0, 0, 100, 100),
            win("0x00000003", "c", 0, 0, 9, 9), win("0x00000004", "d", 0, 0, 9, 9, hidden=True)]
    boxes, known = b.on_screen(rows)
    assert known and boxes == [("0x00000002", (10, 5, 90, 85)), ("0x00000001", (99, 70, 152, 153))]
    del props[(0, "_NET_CLIENT_LIST_STACKING")]
    boxes, known = b.on_screen(rows)
    assert not known and dict(boxes)["0x00000001"] == (99, 70, 152, 153)


def test_sway_title_bars_and_tabs_belong_to_the_window():
    from desktop_control.backends.wayland import WaylandBackend, parse_sway_tree

    def leaf(i, app, visible):
        return {"id": i, "type": "con", "pid": i, "app_id": app, "name": SECRET, "visible": visible, "nodes": [],
                "rect": {"x": 0, "y": 25, "width": 500, "height": 400}, "deco_rect": {"x": 250 * (i - 5), "y": 0, "width": 250, "height": 25}}
    tree = {"type": "root", "nodes": [{"type": "workspace", "num": 1, "name": "1", "nodes": [
        {"type": "con", "layout": "tabbed", "nodes": [leaf(5, "foot", True), leaf(6, "keepassxc", False)]}]}]}
    b = WaylandBackend.__new__(WaylandBackend)
    b.compositor = "sway"
    boxes, known = b.on_screen(parse_sway_tree(tree))
    assert not known and boxes == [("5", (0, 0, 500, 425)), ("6", (0, 0, 500, 25))]


def test_kwin_order_and_a_missing_api(monkeypatch):
    from desktop_control.backends.wayland import WaylandBackend

    rows = [win("{a}", "a", 0, 0, 10, 10), win("{b}", "b", 0, 0, 10, 10, hidden=None), win("{c}", "c", 0, 0, 10, 10)]
    b = WaylandBackend.__new__(WaylandBackend)
    b.compositor = "kde"
    asked = []
    b._syspy = lambda *a, **k: asked.append(1) or [["{panel}", True], ["{b}", True], ["{c}", False], ["{a}", True]]
    assert b.on_screen(rows) == ([("{b}", (0, 0, 10, 10)), ("{a}", (0, 0, 10, 10))], True)
    b._syspy = lambda *a, **k: asked.append(1)  # null: no workspace.stackingOrder in this KWin
    assert b.on_screen(rows)[1] is False and len(b.on_screen(rows)[0]) == 3
    assert len(asked) == 2  # not asked again


def test_a_window_missing_in_the_order_makes_it_unknown():
    from desktop_control.backends.wayland import WaylandBackend

    b = WaylandBackend.__new__(WaylandBackend)
    b.compositor = "kde"
    b._syspy = lambda *a, **k: [["{a}", True]]
    boxes, known = b.on_screen([win("{a}", "a", 0, 0, 10, 10), win("{new}", "b", 0, 0, 10, 10)])
    assert not known and {i for i, _ in boxes} == {"{a}", "{new}"}


def test_the_kwin_script_runs_in_javascript(tmp_path):
    """The script itself, against a stand-in for KWin's workspace object (needs node)."""
    import shutil
    import subprocess

    from desktop_control.backends.wayland import KWIN_STACK_JS
    if not shutil.which("node"):
        pytest.skip("no node")

    def run(workspace):
        code = (f"var workspace = {workspace}; var got; function callDBus(...a) {{ got = a[4]; }}\n"
                + KWIN_STACK_JS.replace("@BUS@", ":1.5") + "\nconsole.log(got);")
        return json.loads(subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=20).stdout)
    d1, d2 = '{id: "1"}', '{id: "2"}'
    assert run(f"""{{currentDesktop: {d1}, stackingOrder: [{{internalId: "{{a}}", minimized: false, desktops: [{d1}]}},
        {{internalId: "{{b}}", minimized: true, desktops: []}}, {{internalId: "{{c}}", minimized: false, desktops: [{d2}]}},
        {{internalId: "{{d}}", minimized: false, desktops: []}}]}}""") == [["{a}", True], ["{b}", False], ["{c}", False], ["{d}", True]]
    assert run("{}") is None


FAKE_KWIN = r'''
import re, subprocess, sys
from gi.repository import Gio, GLib
bus, loop = Gio.bus_get_sync(Gio.BusType.SESSION), GLib.MainLoop()
S = '<node><interface name="org.kde.kwin.Scripting"><method name="loadScript"><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="i" direction="out"/></method><method name="unloadScript"><arg type="s" direction="in"/><arg type="b" direction="out"/></method></interface></node>'
R = '<node><interface name="org.kde.kwin.Script"><method name="run"/></interface></node>'
code = []
def scripting(conn, sender, path, iface, method, args, inv):
    if method == "loadScript":
        code.append(open(args.unpack()[0]).read())
        inv.return_value(GLib.Variant("(i)", (0,)))
    else:
        inv.return_value(GLib.Variant("(b)", (True,)))
def script(conn, sender, path, iface, method, args, inv):
    to = re.search(r'callDBus\("(:[^"]+)", "([^"]+)", "([^"]+)", "([^"]+)"', code[-1]).groups()
    bus.call(*to[:4], GLib.Variant("(s)", ('[["{a}", true]]',)), None, 0, 1000, None, None)
    inv.return_value(None)
bus.register_object("/Scripting", Gio.DBusNodeInfo.new_for_xml(S).interfaces[0], scripting, None, None)
bus.register_object("/Scripting/Script0", Gio.DBusNodeInfo.new_for_xml(R).interfaces[0], script, None, None)
Gio.bus_own_name_on_connection(bus, "org.kde.KWin", 0, None, None)
GLib.timeout_add(300, lambda: subprocess.Popen(sys.argv[1:]) and False)
GLib.timeout_add_seconds(4, loop.quit)
loop.run()
'''


def test_the_kwin_question_over_dbus():
    """The helper against a stand-in for KWin's scripting service on a private bus."""
    import shutil
    import subprocess

    from desktop_control.backends.wayland import KWIN_STACK, KWIN_STACK_JS
    py = "/usr/bin/python3"
    if not shutil.which("dbus-run-session") or subprocess.run([py, "-c", "from gi.repository import Gio"], capture_output=True).returncode:
        pytest.skip("needs dbus-run-session and gi")
    p = subprocess.run(["dbus-run-session", "--", py, "-I", "-c", FAKE_KWIN, py, "-I", "-c", KWIN_STACK, KWIN_STACK_JS],
                       capture_output=True, text=True, timeout=30)
    assert json.loads(p.stdout) == [["{a}", True]], p.stderr
