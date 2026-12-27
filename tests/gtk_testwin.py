"""Small GTK test windows for live AT-SPI tests (run with the system python, never on real data).

    python3 tests/gtk_testwin.py GTK MODE TITLE
GTK: 3 or 4. MODE:
  focus     an entry and a "Удалить всё" button that has the initial focus
  rows      3 rows "строка N" + an identical "Удалить" button that deletes its row, and
            "Вставить" that inserts a new row at the top
  password  hidden fields: after a "Пароль:" label, named "API token", named "Ключ доступа";
            a GtkPasswordEntry (GTK 4); a plain "Город" entry; a multi-line text view
Env DC_CSD=1: client-side decorations (a header bar; with a compositor also a shadow).
Prints "ready" on stdout once the window is shown. Every action is logged on stdout
("deleted строка 2", "inserted строка 0") so a test can check what really happened.
"""
import os
import sys

import gi

GTK = sys.argv[1]
gi.require_version("Gtk", "4.0" if GTK == "4" else "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

MODE, TITLE = sys.argv[2], sys.argv[3]


def log(msg):
    print(msg, flush=True)


def add(box, w):
    if GTK == "4":
        box.append(w)
    else:
        box.pack_start(w, False, False, 0)


def remove(box, w):
    if GTK == "4":
        box.remove(w)
    else:
        w.destroy()


def entry(text="", hidden=False, name=None):
    e = Gtk.Entry()
    e.set_text(text)
    if hidden:
        e.set_visibility(False)
    if name:  # an accessible name, as a labelled field would get
        if GTK == "4":
            e.update_property([Gtk.AccessibleProperty.LABEL], [name])
        else:
            e.get_accessible().set_name(name)
    return e


def build(win):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    if MODE == "focus":
        e = entry("", name="Поле")
        b = Gtk.Button(label="Удалить всё")
        b.connect("clicked", lambda *_: log("clicked Удалить всё"))
        add(box, e)
        add(box, b)
        GLib.idle_add(lambda: b.grab_focus() and False)
    elif MODE == "rows":
        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        counter = [0]

        def row(label):
            r = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            add(r, Gtk.Label(label=label))
            btn = Gtk.Button(label="Удалить")

            def gone(*_):
                log(f"deleted {label}")
                remove(rows, r)
            btn.connect("clicked", gone)
            add(r, btn)
            if GTK != "4":
                r.show_all()
            return r
        for i in (1, 2, 3):
            add(rows, row(f"строка {i}"))
        ins = Gtk.Button(label="Вставить")

        def insert(*_):
            r = row(f"строка 0.{counter[0]}")
            counter[0] += 1
            if GTK == "4":
                rows.prepend(r)
            else:
                rows.pack_start(r, False, False, 0)
                rows.reorder_child(r, 0)
            log("inserted")
        ins.connect("clicked", insert)
        add(box, ins)
        add(box, rows)
    elif MODE == "password":
        add(box, Gtk.Label(label="Пароль:"))
        add(box, entry("", hidden=True))  # nameless hidden field right after a "Пароль" label
        add(box, entry("", hidden=True, name="API token"))
        add(box, entry("", hidden=True, name="Ключ доступа"))  # hidden, but no telltale word
        if GTK == "4":
            add(box, Gtk.PasswordEntry())
        add(box, Gtk.Label(label="Город:"))
        add(box, entry("", name="Город"))
        view = Gtk.TextView()
        view.get_buffer().set_text("многострочный текст")
        view.set_size_request(-1, 40)  # else GTK 4 now and then leaves it 0 px high, and what is not there is not listed
        add(box, view)
    if GTK == "4":
        win.set_child(box)
    else:
        win.add(box)


def main():
    if GTK == "4":
        app = Gtk.Application(application_id=None)

        def activate(a):
            w = Gtk.ApplicationWindow(application=a, title=TITLE)
            w.set_default_size(420, 260)
            if os.environ.get("DC_CSD") == "1":  # client-side decorations: header bar, maybe a shadow
                w.set_titlebar(Gtk.HeaderBar())
            build(w)
            w.present()
            GLib.timeout_add(300, lambda: log("ready") and False)
        app.connect("activate", activate)
        app.run([])
    else:
        w = Gtk.Window(title=TITLE)
        w.set_default_size(420, 260)
        if os.environ.get("DC_CSD") == "1":
            hb = Gtk.HeaderBar(title=TITLE, show_close_button=True)
            w.set_titlebar(hb)
        w.connect("destroy", Gtk.main_quit)
        build(w)
        w.show_all()
        GLib.timeout_add(300, lambda: log("ready") and False)
        Gtk.main()


main()
