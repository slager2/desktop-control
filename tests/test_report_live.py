"""Replies in words, lists, elements out of sight and recipes in real programs (X11, hidden display)."""
import os
import shutil
import subprocess
import sys
import time

import pytest

from desktop_control import server
from desktop_control.backends.base import BackendError
from desktop_control.backends.x11 import A11Y_ENV

pytestmark = [pytest.mark.live, pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("xclip"), reason="X11 only")]
CHROME = shutil.which("google-chrome") or shutil.which("chromium")
GTK = '''
import gi; gi.require_version("Gtk", "3.0")
from gi.repository import Gtk
w = Gtk.Window(title="dc-report"); b = Gtk.Box(orientation=1); w.add(b)
c = Gtk.ComboBoxText(); [c.append_text(x) for x in ("Красный", "Синий", "Зелёный")]; c.set_active(0); c.get_accessible().set_name("Цвет")
l = Gtk.Label(label="пусто"); c.connect("changed", lambda c: l.set_text("цвет " + c.get_active_text()))
def ask(_):
    d = Gtk.MessageDialog(transient_for=w, text="Удалить файл?"); d.set_title("dc-question"); d.add_button("Отмена", 1); d.add_button("Удалить", 2)
    d.connect("response", lambda d, r: (l.set_text(f"ответ {r}"), d.destroy())); d.show_all()
k = Gtk.Button(label="Спросить"); k.connect("clicked", ask); [b.add(x) for x in (c, k, l)]
w.show_all(); w.connect("destroy", Gtk.main_quit); Gtk.main()
'''
PAGE = '''<meta charset=utf-8><title>dc-page</title><label>Класс <select id=s onchange="document.title='dc-page '+this.value"><option>8<option>9<option>9 А
<option>10</select></label><label>Имя <input id=n></label><div style="height:2500px"></div>
<button onclick="o.textContent='Сохранено '+s.value+' '+n.value">Сохранить</button><p id=o></p>'''


def opened(title, seconds=25):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if any(title in w["title"] for w in server.backend().windows()):
            time.sleep(1)
            return
        time.sleep(0.2)
    pytest.fail(f"no window {title}")


@pytest.fixture
def gtk():
    server.set_backend(None)
    p = subprocess.Popen(["/usr/bin/python3", "-c", GTK], stderr=subprocess.DEVNULL)
    opened("dc-report")
    server.focus_window("dc-report")
    yield
    p.kill()
    p.wait()
    server.set_backend(None)


@pytest.fixture
def page(tmp_path):
    if not CHROME:
        pytest.skip("Chrome is not installed")
    server.set_backend(None)
    (tmp_path / "p.html").write_text(PAGE, encoding="utf-8")
    p = subprocess.Popen([CHROME, "--no-first-run", "--no-default-browser-check", "--force-renderer-accessibility", "--password-store=basic",
                          # no "Chrome is outdated" bubble: it takes the keyboard focus a second after the start
                          "--simulate-outdated-no-au=Tue, 31 Dec 2099 23:59:59 GMT",
                          f"--user-data-dir={tmp_path}/profile", (tmp_path / "p.html").as_uri()], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         env={**os.environ, **A11Y_ENV})  # what launch() sets: without it Chrome stays out of the tree on a CI runner
    opened("dc-page")
    server.focus_window("dc-page")
    end = time.monotonic() + 25
    while True:
        try:
            if server.load_tree("dc-page", "Имя")["items"]:
                break
        except BackendError:
            pass
        assert time.monotonic() < end, "Chrome did not show the page in the accessibility tree in 25 s"
        time.sleep(0.3)
    yield
    p.terminate()
    p.wait(10)
    server.set_backend(None)


def test_a_dialog_comes_with_its_question_and_buttons(gtk):
    out = server.ui_click(query="Спросить")
    assert 'new window: "dc-question" (active)' in out
    assert "Удалить файл?" in out and 'button "Отмена"' in out and 'button "Удалить"' in out
    out = server.ui_click(query="Отмена")
    assert "ответ 1" in out  # what the window behind it shows now


def test_a_gtk_list(gtk):
    out = server.ui_set_text(query="Цвет", role="combo box", text="зелёный")
    assert 'chose "Зелёный", confirmed' in out and "цвет Зелёный" in out


FORM = [{"tool": "ui_set_text", "query": "Имя", "text": "Анна"}, {"tool": "ui_set_text", "query": "Класс", "text": "9"},
        {"tool": "ui_click", "query": "Сохранить", "role": "push button"}]


def test_a_form_with_a_list_and_a_button_out_of_sight_in_one_call(page):
    out = server.batch(FORM)
    assert isinstance(out, str), "a picture was not needed"
    assert 'chose "9", confirmed' in out and "Сохранено 9 Анна" in out
    assert any(w["title"].startswith("dc-page 9") for w in server.backend().windows())  # the page was told of the change


def test_an_option_that_is_not_there(page):
    with pytest.raises(server.BackendError, match='Options: "8", "9", "9 А", "10"'):
        server.ui_set_text(query="Класс", text="12")


def test_a_recipe(page, tmp_path, monkeypatch):
    monkeypatch.setenv("DESKTOP_RECIPES", str(tmp_path / "recipes"))
    server.batch(FORM)
    server.recipe("save", "форма", values={"имя": "Анна", "класс": "9"}, last=3)
    out = server.recipe("run", "форма", values={"имя": "Пётр", "класс": "10"})
    assert "all 3 steps done" in str(out) and "Сохранено 10 Пётр" in str(out)
