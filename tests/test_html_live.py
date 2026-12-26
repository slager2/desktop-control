"""Live: HTML pasted into a real Chrome page (DESKTOP_LIVE=1, an X display nobody is using). Chrome runs
with a throwaway profile; the page reports its own state through its title, so the checks do not rely
on the server's own reading."""
from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time

import pytest

import desktop_control.server as server
from desktop_control.backends.base import BackendError
from desktop_control.backends.x11 import A11Y_ENV

CHROME = shutil.which("google-chrome") or shutil.which("google-chrome-stable") or shutil.which("chromium")
pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("xclip"), reason="X11 only"),
              pytest.mark.skipif(not CHROME, reason="Chrome is not installed")]

PAGE = """<!doctype html><meta charset=utf-8><title>dc-html-test</title>
<style>.e{border:1px solid;height:110px;overflow:auto}</style>
<div class=e id=ed contenteditable role=textbox aria-multiline=true aria-label=Editor></div>
<textarea id=ta aria-label=Area rows=4 cols=60></textarea><br>
<input id=nb aria-label=Neighbour value=keep><input id=thief aria-label=Thief>
<input id=tok aria-label="API token"><input id=off disabled aria-label=Off value=x>
<div class=e id=raw contenteditable aria-label=Raw>start </div>
<script>
const $ = i => document.getElementById(i)
let keys = 0, done = 0
addEventListener('keydown', e => { if (!['Control', 'Shift'].includes(e.key)) keys++ }, true)
$('thief').onfocus = () => $('nb').focus()
function state() {
  return {ed: $('ed').innerHTML, ta: $('ta').value, nb: $('nb').value, raw: $('raw').innerHTML, keys, done, focus: document.activeElement.id,
    rows: [...$('ed').querySelectorAll('tr')].map(r => [...r.cells].map(c => c.innerText.trim())),
    spans: [...$('ed').querySelectorAll('td,th')].map(c => [c.colSpan, c.rowSpan])}
}
setInterval(() => fetch('/state', {method: 'POST', body: JSON.stringify(state())}), 100)
setInterval(async () => { const c = await (await fetch('/cmd')).json(); if (c.n > done) { eval(c.js); done = c.n } }, 80)
</script>"""
TABLE = "<table><tr><td>Имя</td><td>Год</td></tr><tr><td>Анна</td><td>1990</td></tr></table>"
OTHER = "<table><tr><th>Город</th><th>Код</th></tr><tr><td>Уфа</td><td>347</td></tr></table>"


class Page:
    def __init__(self, html=PAGE):
        page = self
        self.last, self.cmd = {}, {"n": 0, "js": ""}

        class Handler(http.server.BaseHTTPRequestHandler):
            def _send(self, body, kind):
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.end_headers()
                self.wfile.write(body.encode())

            def do_GET(self):
                if self.path == "/cmd":
                    self._send(json.dumps(page.cmd), "application/json")
                else:
                    self._send(html, "text/html; charset=utf-8")

            def do_POST(self):
                page.last = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self._send("", "text/plain")

            def log_message(self, *a):
                pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}/"

    def state(self) -> dict:
        """The page as it is now: a report sent after the page answered this very call, however slow it is."""
        self.js("")
        return {k: v for k, v in self.last.items() if k != "done"}

    def js(self, code: str) -> None:
        self.cmd = {"n": self.cmd["n"] + 1, "js": code}
        end = time.monotonic() + 10
        while self.last.get("done", 0) < self.cmd["n"]:
            assert time.monotonic() < end, "the page does not answer"
            time.sleep(0.02)
        if code:
            time.sleep(0.3)  # the accessibility tree follows the page a moment later


SEEN = """
import pyatspi
for a in pyatspi.Registry.getDesktop(0):
    if a is not None:
        print(a.name, a.get_process_id(), a.get_toolkit_name(), [w.name for w in a if w is not None], sep="|")
"""


def diagnosis(p) -> str:
    """What the accessibility bus shows when Chrome's window is not there."""
    def out(*cmd):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            return " / ".join((r.stdout.strip() or r.stderr.strip()[-300:]).splitlines())
        except (OSError, subprocess.TimeoutExpired) as e:
            return str(e)
    status = out("gdbus", "call", "--session", "--dest", "org.a11y.Bus", "--object-path", "/org/a11y/bus", "--method",
                 "org.freedesktop.DBus.Properties.GetAll", "org.a11y.Status")
    return f"{out(CHROME, '--version')}, pid {p.pid}, status {status}, apps: {out('/usr/bin/python3', '-c', SEEN)}"


def open_page(profile, html, title, field):
    """Chrome showing `html` until the generator is closed; ready when `field` is in the tree."""
    if subprocess.run(["/usr/bin/python3", "-c", "import gi, pyatspi; gi.require_version('Gtk', '3.0')"],
                      capture_output=True, timeout=20).returncode:
        pytest.skip("no GTK 3 or pyatspi for the system python")
    page = Page(html)
    p = subprocess.Popen([CHROME, f"--user-data-dir={profile}", "--no-first-run",
                          "--no-default-browser-check", "--password-store=basic", "--force-renderer-accessibility",
                          # no "Chrome is outdated" bubble: it takes the keyboard focus a second after the start
                          "--simulate-outdated-no-au=Tue, 31 Dec 2099 23:59:59 GMT",
                          "--window-size=1000,800", f"--app={page.url}"],
                         # what launch(accessibility=True) sets: without it, and with accessibility off in the
                         # session (a CI runner), Chrome never joins the accessibility bus
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={**os.environ, **A11Y_ENV})
    try:
        server.set_backend(None)
        end, why = time.monotonic() + 25, ""
        while True:
            try:
                if page.last and server.load_tree(title, field)["items"]:
                    break
                why = f"no {field} field in the accessibility tree"
            except BackendError as e:
                why = str(e)
            if time.monotonic() > end:
                pytest.skip(f"Chrome did not show the page in 25 s: exit code {p.poll()}, page script "
                            f"{'ran' if page.last else 'did not run'}, {why}; {diagnosis(p)}")
            time.sleep(0.3)
        yield page
    finally:
        p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
        page.srv.shutdown()
        server.set_backend(None)


@pytest.fixture(scope="module")
def chrome(tmp_path_factory):
    yield from open_page(tmp_path_factory.mktemp("chrome"), PAGE, "dc-html-test", "Editor")


@pytest.fixture(autouse=True)
def fresh(chrome, monkeypatch):
    server.set_backend(None)
    # a nested X server (Xephyr) resets its idle clock now and then with no input at all: a false takeover
    monkeypatch.setattr(server.backend(), "idle_ms", lambda: None)
    server.focus_window("dc-html-test")
    chrome.js("$('ed').innerHTML='';$('ta').value='';$('nb').value='keep';$('raw').textContent='start ';keys=0;window.steal=0;"
              "document.activeElement.blur()")
    clip_set("old clipboard")


def clip_set(text):
    subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode(), stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=5)


def clip() -> str:
    return subprocess.run(["xclip", "-selection", "clipboard", "-o"], capture_output=True, timeout=5).stdout.decode()


def fill(name, html, text="", **kw):
    t = server.load_tree("dc-html-test", name)
    n = next(i for i, it in enumerate(t["items"], 1) if it["name"] == name)
    return server.ui_set_text(n, text, html=html, **kw)


def test_table_into_editor_and_again_over_it(chrome):
    out = fill("Editor", TABLE)
    assert "text verified, table rows and cells verified" in out
    assert chrome.state()["rows"] == [["Имя", "Год"], ["Анна", "1990"]]
    assert clip() == "old clipboard"
    out = fill("Editor", OTHER)
    s = chrome.state()
    assert s["rows"] == [["Город", "Код"], ["Уфа", "347"]], (out, s["ed"])
    assert "text verified, table rows and cells verified" in out
    assert "Анна" not in s["ed"] and s["nb"] == "keep"


def test_table_into_textarea_is_plain_text(chrome):
    out = fill("Area", TABLE)
    assert "text verified, table structure not verified" in out
    assert chrome.state()["ta"].strip() == "Имя\tГод\nАнна\t1990"


def test_merged_cells(chrome):
    out = fill("Editor", "<table><tr><td colspan=2>Итог</td></tr><tr><td rowspan=2>А</td><td>1</td></tr><tr><td>2</td></tr></table>")
    s = chrome.state()
    assert s["rows"] == [["Итог"], ["А", "1"], ["2"]] and s["spans"] == [[2, 1], [1, 2], [1, 1], [1, 1]]
    assert "merged cells not checked" in out


def test_200_rows(chrome):
    rows = [[f"Строка {i}", f"{i * 7}", f"город-{i}"] for i in range(200)]
    t0 = time.monotonic()
    out = fill("Editor", "<table>" + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows) + "</table>")
    print(f"200 rows: {time.monotonic() - t0:.1f} s: {out}")
    assert chrome.state()["rows"] == rows
    assert "text verified, table rows and cells verified" in out


def test_stolen_focus_presses_nothing(chrome):
    with pytest.raises(BackendError, match="did not confirm keyboard focus"):
        fill("Thief", TABLE)
    s = chrome.state()
    assert s["nb"] == "keep" and s["keys"] == 0 and s["focus"] == "nb"
    assert clip() == "old clipboard"


def test_focus_stolen_between_select_all_and_paste(chrome):
    chrome.js("$('ed').addEventListener('keydown', e => { if (window.steal && e.code === 'KeyA') setTimeout(() => $('nb').focus(), 30) });steal=1")
    with pytest.raises(BackendError, match="nothing pasted"):
        fill("Editor", TABLE)
    s = chrome.state()
    assert s["nb"] == "keep" and s["ed"] == "" and clip() == "old clipboard"


@pytest.mark.parametrize("name,why", [("API token", "secret field"), ("Off", "not editable")])
def test_secret_and_disabled_fields_refused(chrome, name, why):
    with pytest.raises(BackendError, match=why):
        fill(name, TABLE)
    assert chrome.state()["keys"] == 0


def test_type_text_inserts_at_the_caret(chrome):
    chrome.js("$('raw').focus();getSelection().selectAllChildren($('raw'));getSelection().collapseToEnd()")
    out = server.type_text("", html="и <b>жирный</b>")
    assert "text verified" in out
    raw = chrome.state()["raw"]
    assert raw.startswith("start") and "жирный</b>" in raw
    out = server.type_text("", html=TABLE)
    assert "table rows and cells verified" in out and "<table" in chrome.state()["raw"]


def test_type_text_without_a_focused_field_is_not_verified(chrome):
    out = server.type_text("", html=TABLE, enter=True)
    assert "result NOT verified" in out and "Enter was NOT pressed" in out
    assert clip() == "old clipboard"


def test_what_the_user_copied_meanwhile_stays(chrome, monkeypatch):
    be = server.backend()
    wait = be.wait_after_paste
    monkeypatch.setattr(be, "wait_after_paste", lambda cap=0.6: (wait(cap), clip_set("user copied this")))
    assert "text verified" in fill("Editor", TABLE)
    assert clip() == "user copied this"


def test_click_when_the_field_does_not_take_focus_through_the_tree(chrome, monkeypatch):
    be = server.backend()
    monkeypatch.setattr(be, "a11y_focus", lambda w, it: {"ok": False, "error": "no"})
    out = fill("Editor", TABLE, enter=True)
    assert "table rows and cells verified + Enter" in out
    assert chrome.state()["rows"][0] == ["Имя", "Год"]
