"""Live: the AT-SPI worker against a real GTK 3 window (own window only, AT-SPI actions, no input
events). Needs DESKTOP_LIVE=1, an X display with an AT-SPI bus, and the system python with Gtk 3.
The latency test prints one-shot vs worker medians (run with -s to see them)."""
from __future__ import annotations

import os
import shutil
import signal
import statistics
import subprocess
import textwrap
import time

import pytest

from desktop_control import atspi_client as client

pytestmark = [pytest.mark.live, pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="needs an X display")]

WINDOW = textwrap.dedent('''
    import sys, gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk
    w = Gtk.Window(title=sys.argv[1]); w.set_default_size(420, 420)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    entry = Gtk.Entry(); entry.set_text("start"); box.pack_start(entry, False, False, 0)
    label = Gtk.Label(label="Clicked 0"); box.pack_start(label, False, False, 0)
    count = Gtk.Button(label="Count")
    count.connect("clicked", lambda b: label.set_text("Clicked %d" % (int(label.get_text().split()[1]) + 1)))
    box.pack_start(count, False, False, 0)
    def row(i):
        r = Gtk.Box(); r.pack_start(Gtk.Label(label="Row %d" % i), False, False, 0)
        b = Gtk.Button(label="Delete"); b.connect("clicked", lambda *_: r.destroy()); r.pack_start(b, False, False, 0)
        return r
    for i in range(5):
        box.pack_start(row(i), False, False, 0)
    w.add(box); w.connect("destroy", Gtk.main_quit); w.show_all(); Gtk.main()
''')


def _has_gtk3(py):
    return subprocess.run([py, "-c", "import gi; gi.require_version('Gtk', '3.0'); import pyatspi"],
                          capture_output=True, timeout=20).returncode == 0


@pytest.fixture
def gtk_window(tmp_path, monkeypatch):
    py = client.sys_py()
    if not shutil.which(py) or not _has_gtk3(py):
        pytest.skip(f"{py} lacks Gtk 3 or pyatspi")
    monkeypatch.delenv("DESKTOP_ATSPI_WORKER", raising=False)
    title = f"dc-atspi-worker-{os.getpid()}-{time.monotonic_ns() % 10**6}"
    script = tmp_path / "win.py"
    script.write_text(WINDOW)
    p = subprocess.Popen([py, str(script), title], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    client.shutdown()
    try:
        end = time.monotonic() + 15
        while True:
            r = client.oneshot(["tree", str(p.pid), title, "Delete", "push button"], {}, {}, 10)
            if len(r.get("items", [])) == 5:
                break
            if time.monotonic() > end:
                pytest.skip(f"window not in AT-SPI: {r}")
            time.sleep(0.3)
        yield str(p.pid), title
    finally:
        client.shutdown()
        p.kill()
        p.wait(timeout=5)


def both(argv, stdin=None):
    return client.oneshot(argv, stdin or {}, {}, 30), client.call(argv, stdin or {}, {}, 30)


def test_worker_matches_oneshot(gtk_window):
    pid, title = gtk_window
    for argv in (["tree", pid, title], ["tree", pid, title, "Delete", "push button"], ["text", pid, title]):
        one, work = both(argv)
        assert one == work and "error" not in work, argv
    entry = next(i for i in client.call(["tree", pid, title], {}, {}, 30)["items"] if i["role"] == "text")
    item = [entry["path"], entry["role"], entry["name"], entry.get("ref", "")]
    one, work = both(["set", pid, title, *item], {"text": "секрет 1"})
    assert one == work == {"ok": True, "value": "секрет 1", "match": True}
    one, work = both(["focus", pid, title, *item])
    assert one == work == {"ok": True}
    one, work = both(["text", pid, title, entry["path"]])
    assert one == work and "секрет 1" in work["text"]
    count = client.call(["tree", pid, title, "Count", "push button"], {}, {}, 30)["items"][0]
    citem = [count["path"], count["role"], count["name"], count["ref"]]
    one, work = both(["act", pid, title, *citem])
    assert one == work == {"ok": True, "action": "click"}
    time.sleep(0.2)
    assert "Clicked 2" in client.call(["text", pid, title], {}, {}, 30)["text"]  # a changed name is seen


def test_stale_ref_survives_the_cache(gtk_window):
    pid, title = gtk_window
    rows = client.call(["tree", pid, title, "Delete", "push button"], {}, {}, 30)["items"]
    assert len(rows) == 5

    def args(it):
        return [it["path"], it["role"], it["name"], it["ref"]]
    assert client.call(["act", pid, title, *args(rows[1])], {}, {}, 30) == {"ok": True, "action": "click"}
    time.sleep(0.3)
    # row 2's old path now leads to row 3's button: same role and name, other ref
    assert client.call(["act", pid, title, *args(rows[2])], {}, {}, 30) == {"error": "stale"}
    assert client.call(["act", pid, title, *args(rows[1])], {}, {}, 30) == {"error": "stale"}
    fresh = client.call(["tree", pid, title, "Delete", "push button"], {}, {}, 30)["items"]
    assert len(fresh) == 4 and fresh[1]["ref"] == rows[2]["ref"] and fresh[1]["path"] == rows[1]["path"]
    assert client.call(["act", pid, title, *args(fresh[1])], {}, {}, 30)["ok"] is True
    time.sleep(0.3)
    text = client.call(["text", pid, title], {}, {}, 30)["text"]
    assert "Row 1" not in text and "Row 2" not in text and "Row 3" in text


def test_worker_killed_mid_session_recovers(gtk_window):
    pid, title = gtk_window
    first = client.call(["tree", pid, title, "Delete", "push button"], {}, {}, 30)
    old = client._worker.proc.pid
    os.kill(old, signal.SIGKILL)
    time.sleep(0.2)
    again = client.call(["tree", pid, title, "Delete", "push button"], {}, {}, 30)
    assert again == first and client._worker.proc.pid != old


def test_latency_tree_oneshot_vs_worker(gtk_window):
    pid, title = gtk_window
    argv = ["tree", pid, title, "Delete", "push button"]  # what ui_find(query, role) sends
    client.call(argv, {}, {}, 30)  # worker started and window cached: steady state

    def median(fn, n=15):
        ts = []
        for _ in range(n):
            t = time.perf_counter()
            assert len(fn()["items"]) == 5
            ts.append((time.perf_counter() - t) * 1000)
        return statistics.median(ts)
    one = median(lambda: client.oneshot(argv, {}, {}, 30))
    work = median(lambda: client.call(argv, {}, {}, 30))
    print(f"\nATSPI tree median: one-shot {one:.1f} ms, worker {work:.1f} ms ({one / work:.1f}x)")
    assert work < one
