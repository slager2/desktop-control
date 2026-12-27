"""Live AT-SPI checks on our own GTK test windows (tests/gtk_testwin.py). DESKTOP_LIVE=1 only.

They use AT-SPI actions (doAction, setTextContents, grabFocus), no mouse or keyboard input, so
they are safe on a nested X server (Xephyr) or Xvfb with a window manager. Every window is killed.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "desktop_control" / "atspi.py"
TESTWIN = ROOT / "tests" / "gtk_testwin.py"
SYS_PY = os.environ.get("DESKTOP_SYSTEM_PYTHON", "/usr/bin/python3")

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not os.environ.get("DISPLAY") or not shutil.which(SYS_PY),
                                 reason="needs an X display and the system python with pyatspi")]


def _gtk_ok(ver: str) -> bool:
    code = f"import gi; gi.require_version('Gtk', '{ver}.0'); import pyatspi; from gi.repository import Gtk"
    return subprocess.run([SYS_PY, "-c", code], capture_output=True, timeout=20).returncode == 0


class Win:
    def __init__(self, gtk: str, mode: str, title: str):
        if not _gtk_ok(gtk):
            pytest.skip(f"no GTK {gtk} / pyatspi")
        self.title = title
        self.p = subprocess.Popen([SYS_PY, str(TESTWIN), gtk, mode, title], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True)
        assert self.p.stdout.readline().strip() == "ready"
        time.sleep(0.5)
        self.log: list[str] = []

    def helper(self, *args: str, req: dict | None = None, env: dict | None = None) -> dict:
        p = subprocess.run([SYS_PY, "-I", str(HELPER), args[0], str(self.p.pid), self.title, *args[1:]],
                           input=json.dumps(req or {}), capture_output=True, text=True, timeout=30,
                           env={**os.environ, **(env or {})})
        return json.loads(p.stdout)

    def tree(self, query: str = "", role: str = "") -> list[dict]:
        return self.helper("tree", query, role)["items"]

    def close(self) -> list[str]:
        time.sleep(0.5)  # let pending actions run before reading the log
        self.p.terminate()
        out, _ = self.p.communicate(timeout=5)
        return [line for line in out.splitlines() if line]


@pytest.fixture
def win(request):
    made = []

    def make(gtk, mode, title):
        w = Win(gtk, mode, title)
        made.append(w)
        return w
    yield make
    for w in made:
        if w.p.poll() is None:
            w.p.kill()
            w.p.wait()


def req(item: dict, **extra) -> dict:
    return {**{k: item.get(k, "") for k in ("path", "role", "name", "ref")}, **extra}


# ---------------- 1.2 stable ref ----------------

@pytest.mark.parametrize("gtk", ["3", "4"])
def test_deleted_row_makes_old_item_stale(win, gtk):
    w = win(gtk, "rows", f"dc-rows-{gtk}")
    buttons = w.tree("Удалить", "push button")
    assert len(buttons) == 3 and all(b.get("ref") for b in buttons)
    assert w.helper("act", req=req(buttons[0]))["ok"] is True
    time.sleep(0.3)
    assert w.helper("act", req=req(buttons[1])) == {"error": "stale"}
    time.sleep(0.3)
    assert len(w.tree("Удалить", "push button")) == 2
    assert w.close() == ["deleted строка 1"]


@pytest.mark.parametrize("gtk", ["3", "4"])
def test_inserted_row_makes_old_item_stale(win, gtk):
    w = win(gtk, "rows", f"dc-rows-ins-{gtk}")
    buttons = w.tree("Удалить", "push button")
    ins = w.tree("Вставить", "push button")[0]
    assert w.helper("act", req=req(ins))["ok"] is True
    time.sleep(0.3)
    r = w.helper("act", req=req(buttons[0]))
    # The old row 1 button still exists (only its path may have shifted): either it is pressed
    # (same element) or reported stale. Never a different row.
    log = w.close()
    assert log[0] == "inserted"
    if r.get("ok"):
        assert log[1:] == ["deleted строка 1"]
    else:
        assert r == {"error": "stale"} and log[1:] == []


# ---------------- 1.1 focus ----------------

def test_focus_moves_from_button_to_entry(win):
    w = win("3", "focus", "dc-focus-3")
    items = w.tree()
    button = next(i for i in items if i["name"] == "Удалить всё")
    entry = next(i for i in items if i["role"] in ("entry", "text"))
    assert "focused" in button["states"] and "focused" not in entry["states"]
    assert w.helper("focus", req=req(entry)) == {"ok": True}
    items = w.tree()
    assert "focused" in next(i for i in items if i["role"] in ("entry", "text"))["states"]
    assert "focused" not in next(i for i in items if i["name"] == "Удалить всё")["states"]
    assert w.close() == []  # focusing pressed nothing


def test_focus_gtk4_reports_failure_not_success(win):
    """GTK 4.14 implements no Component.GrabFocus: the helper must say so, not claim focus."""
    w = win("4", "focus", "dc-focus-4")
    entry = next(i for i in w.tree() if i["role"] in ("entry", "text"))
    r = w.helper("focus", req=req(entry))
    if r.get("ok"):  # a newer GTK 4 may implement it: then the entry must really be focused
        assert "focused" in next(i for i in w.tree() if i["role"] in ("entry", "text"))["states"]
    else:
        assert r["ok"] is False and r["error"]
        assert "focused" not in next(i for i in w.tree() if i["role"] in ("entry", "text"))["states"]
    assert w.close() == []


# ---------------- 1.6 passwords never leak ----------------

TYPE_SECRETS = r'''
import sys, pyatspi
pid, prefix = int(sys.argv[1]), sys.argv[2]
n = 0
def walk(node):
    global n
    for i in range(node.childCount):
        c = node.getChildAtIndex(i)
        if c is None:
            continue
        st = c.getState()
        if c.getRoleName() in ("text", "entry", "password text") and st.contains(pyatspi.STATE_EDITABLE) \
                and not st.contains(pyatspi.STATE_MULTI_LINE):
            n += 1
            c.queryEditableText().setTextContents(f"{prefix}{n}")
        walk(c)
for app in pyatspi.Registry.getDesktop(0):
    if app is not None and app.get_process_id() == pid:
        walk(app)
print(n)
'''


RAW_TREE = """
import sys, pyatspi
def show(n, depth):
    st = n.getState()
    e = n.queryComponent().getExtents(pyatspi.WINDOW_COORDS)
    print("  " * depth, n.getRoleName(), repr(n.name), (e.x, e.y, e.width, e.height),
          [str(s.value_nick) for s in st.getStates()])
    for c in n:
        show(c, depth + 1) if c is not None else print("  " * depth, "  (no child)")
for app in pyatspi.Registry.getDesktop(0):
    if app is not None and app.get_process_id() == int(sys.argv[1]):
        for w in app:
            show(w, 0)
"""


def _raw_tree(pid: int) -> str:
    """Everything AT-SPI says about the windows of pid, also what the helper leaves out."""
    p = subprocess.run([SYS_PY, "-c", RAW_TREE, str(pid)], capture_output=True, text=True, timeout=30)
    return p.stdout + p.stderr


def _type_secrets(pid: int, prefix: str) -> int:
    """Put a secret into every single-line field via AT-SPI (no keyboard)."""
    p = subprocess.run([SYS_PY, "-c", TYPE_SECRETS, str(pid), prefix], capture_output=True, text=True, timeout=30)
    return int(p.stdout.strip() or 0)


def _no_leak(w, prefix: str) -> None:
    dump = json.dumps(w.helper("tree"), ensure_ascii=False) + json.dumps(w.helper("text"), ensure_ascii=False)
    dump += json.dumps(w.helper("tree", prefix), ensure_ascii=False)  # a search by value finds nothing
    assert prefix not in dump


class Zenity(Win):
    def __init__(self, args: list[str], title: str):
        if not shutil.which("zenity"):
            pytest.skip("no zenity")
        self.title, self.log = title, []
        self.p = subprocess.Popen(["zenity", *args, "--title", title], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True)
        time.sleep(2)


@pytest.mark.parametrize("args", [["--password"], ["--entry", "--hide-text", "--text", "Введите токен"]])
def test_zenity_secret_never_in_output(args):
    w = Zenity(args, "dc-zenity-" + args[0].strip("-"))
    try:
        assert _type_secrets(w.p.pid, "Zs3cr3t") >= 1
        _no_leak(w, "Zs3cr3t")
        pw = [i for i in w.tree() if i["role"] == "password text"]
        assert pw and w.helper("set", req=req(pw[0], text="x")) == {"error": "password"}
    finally:
        w.p.kill()
        w.p.wait()


@pytest.mark.parametrize("gtk", ["3", "4"])
def test_testwin_hidden_fields_never_in_output(win, gtk):
    w = win(gtk, "password", f"dc-pw-{gtk}")
    assert _type_secrets(w.p.pid, "S3cr3tQ") >= 4
    if gtk == "3":  # GTK 3 marks every hidden entry: the 3 hidden ones never leak, "Город" (4th) shows
        for k in range(1, 4):
            _no_leak(w, f"S3cr3tQ{k}")
        assert "S3cr3tQ4" in json.dumps(w.helper("tree"), ensure_ascii=False)
    else:  # GTK 4: no single-line field returns its text
        _no_leak(w, "S3cr3tQ")
    items = w.tree()
    by_name = {i["name"]: i for i in items}
    assert by_name["API token"]["role"] == "password text"
    city = by_name["Город"]
    assert city["role"] in ("text", "entry")
    r = w.helper("set", req=req(city, text="Алматы"))
    assert r["ok"] is True and r["match"] is True
    nameless = [i for i in items if i["name"] == "" and i["role"] == "password text"]
    assert nameless and all(w.helper(m, req=req(nameless[0], text="x")) == {"error": "password"}
                            for m in ("set", "act", "focus", "text"))
    # multi-line text still readable
    assert any("многострочный" in i.get("value", "") for i in items), _raw_tree(w.p.pid)


# ---------------- through X11Backend (argv item + stdin text) ----------------

def test_backend_set_act_focus_with_ref(win):
    from desktop_control.backends.x11 import X11Backend
    w = win("3", "rows", "dc-backend-rows")
    b = X11Backend()
    bw = next(x for x in b.windows() if x["title"] == "dc-backend-rows")
    buttons = b.a11y_tree(bw, "Удалить", "push button")["items"]
    assert b.a11y_act(bw, buttons[0])["ok"] is True
    time.sleep(0.3)
    assert b.a11y_act(bw, buttons[1]) == {"error": "stale"}
    assert w.close() == ["deleted строка 1"]
    f = win("3", "focus", "dc-backend-focus")
    fw = next(x for x in b.windows() if x["title"] == "dc-backend-focus")
    entry = next(i for i in b.a11y_tree(fw)["items"] if i["role"] in ("entry", "text"))
    r = b.a11y_set_text(fw, entry, "привет мир")
    assert r["ok"] is True and r["match"] is True
    assert b.a11y_focus(fw, entry) == {"ok": True}
    assert f.close() == []
