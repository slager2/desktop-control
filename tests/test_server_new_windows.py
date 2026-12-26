"""Actions say which windows opened, closed or became active because of them."""
from __future__ import annotations

import json

import pytest

import desktop_control.server as server
from desktop_control.backends import BackendError
from desktop_control.backends.wayland import WaylandBackend

DIALOG = {"id": "0x9", "title": "Save changes?", "app": "kate", "pid": 11, "x": 100, "y": 100, "w": 400, "h": 200,
          "active": True, "hidden": False, "desk": 0}


def on_click(fake, do):
    real = fake.click

    def click(*a, **k):
        real(*a, **k)
        do()
    fake.click = click


def open_dialog(fake, **kw):
    for w in fake.wins:
        w["active"] = False
    fake.wins.append({**DIALOG, **kw})


def close_dialog(fake):
    fake.wins[:] = [w for w in fake.wins if w["id"] != "0x9"]
    fake.wins[0]["active"] = True


def test_new_active_window(fake):
    on_click(fake, lambda: open_dialog(fake))
    out = server.click(10, 10)
    assert out.endswith('; new window: "Save changes?" (active)') and "active window is now" not in out


def test_new_window_in_the_background(fake):
    on_click(fake, lambda: fake.wins.append({**DIALOG, "active": False}))
    out = server.click(10, 10)
    assert 'new window: "Save changes?"' in out and "(active)" not in out


def test_closed_and_active_again(fake):
    open_dialog(fake)
    on_click(fake, lambda: close_dialog(fake))
    out = server.click(10, 10)
    assert 'window closed: "Save changes?"' in out and 'active window is now "Mozilla Firefox"' in out


def test_nothing_new_nothing_said(fake):
    assert "window" not in server.click(10, 10) and "window" not in server.key("Down")


def test_a_window_that_opens_later_is_told_by_the_next_action_once(fake):
    server.click(10, 10)
    open_dialog(fake)
    out = server.key("Down")
    assert 'since the previous action: new window: "Save changes?" (active)' in out
    assert "new window" not in server.key("Down")


def test_a_screenshot_tells_it_too(fake):
    server.click(10, 10)
    open_dialog(fake)
    assert 'since the previous action: new window: "Save changes?" (active)' in server.screenshot()[0]
    assert "new window" not in server.key("Down")


def test_a_late_window_is_not_lost_when_the_action_fails(fake):
    server.click(10, 10)
    open_dialog(fake)
    with pytest.raises(BackendError):
        server.ui_click(99)
    assert 'new window: "Save changes?"' in server.key("Down")


def test_the_window_we_bring_forward_is_no_news(fake):
    assert "active window is now" not in server.focus_window("Терминал")
    assert "active window is now" not in server.type_text("x", window="firefox")


def test_launch_then_the_next_action_reports(fake):
    server.launch("kate")
    open_dialog(fake, title="Kate")
    assert 'new window: "Kate"' in server.key("Down")


def test_a_new_task_starts_afresh(fake, monkeypatch):
    server.click(10, 10)
    open_dialog(fake)  # the human did this between two requests
    server._state["t_call"] -= server.WATCH_SECONDS + 1
    assert "new window" not in server.key("Down")


def test_batch_names_the_step(fake):
    server.click(10, 10)
    fake.wins.append({**DIALOG, "id": "0x8", "title": "Before", "active": False})
    on_click(fake, lambda: open_dialog(fake))
    lines = server.batch([{"tool": "key", "combo": "Down"}, {"tool": "click", "x": 1, "y": 1}], look=False).split("\n")
    assert 'since the previous action: new window: "Before"' in lines[0]
    assert 'new window: "Save changes?"' in lines[1] and "since" not in lines[1]


def test_batch_reports_a_window_that_opens_during_its_last_wait(fake, monkeypatch):
    monkeypatch.setattr(server, "nap", lambda s: open_dialog(fake))
    out = server.batch([{"tool": "key", "combo": "Down"}, {"tool": "wait", "seconds": 1}], look=False)
    assert out.split("\n")[-1] == 'new window: "Save changes?" (active)'


def test_a_failing_check_never_breaks_the_action(fake):
    def boom(active_only=False):
        raise OSError("broken")
    fake.window_ids = boom
    assert "clicked" in server.click(10, 10)
    assert len(server.screenshot()) == 2


def test_an_empty_list_is_not_every_window_closed(fake):
    on_click(fake, lambda: fake.wins.clear())
    assert "closed" not in server.click(10, 10)


def test_titles_are_sanitized_and_many_are_capped(fake):
    on_click(fake, lambda: fake.wins.extend({**DIALOG, "id": f"0x{i}", "title": "a\nb" + "x" * 300, "active": False}
                                            for i in range(20, 40)))
    out = server.click(10, 10)
    assert "\n" not in out and "and 15 more" in out and len(out) < 900


def test_a_slow_list_falls_back_to_the_active_window(fake, monkeypatch):
    t = {"t": 0.0}
    monkeypatch.setattr(server, "_windows_clock", lambda: t["t"])
    asked = []

    def ids(active_only=False):
        asked.append(active_only)
        t["t"] += 0.005 if active_only else 0.2
        active = next(w["id"] for w in fake.wins if w["active"])
        return {"active": active, "ids": None if active_only else {w["id"]: None for w in fake.wins}}
    fake.window_ids = ids
    server.click(10, 10)
    assert asked == [False, False]
    on_click(fake, lambda: open_dialog(fake))
    assert 'active window is now "Save changes?"' in server.click(10, 10)
    assert asked == [False, False, True, True]


# ---------------- KDE: no process per window ----------------

def kde(monkeypatch, answers):
    b = WaylandBackend.__new__(WaylandBackend)
    b.compositor = "kde"
    asked = []

    def run(*cmd, **kw):
        asked.append(cmd[1:])
        r = answers[cmd[1]]
        if isinstance(r, Exception):
            raise r
        return (r[cmd[2]] if isinstance(r, dict) else r).encode()
    monkeypatch.setattr(b, "_has", lambda t: t == "kdotool")
    monkeypatch.setattr(b, "_run", run)
    return b, asked


def test_kde_asks_for_ids_and_the_active_window_only(monkeypatch):
    b, asked = kde(monkeypatch, {"getactivewindow": "{b}\n", "search": "{a}\n{b}\n"})
    assert b.window_ids() == {"active": "{b}", "ids": {"{a}": None, "{b}": None}}
    assert [a[0] for a in asked] == ["getactivewindow", "search"]
    asked.clear()
    assert b.window_ids(active_only=True) == {"active": "{b}", "ids": None} and len(asked) == 1


def test_kde_failed_list_is_an_error_not_an_empty_desktop(monkeypatch):
    b, _ = kde(monkeypatch, {"getactivewindow": "{b}", "search": BackendError("kdotool failed")})
    with pytest.raises(BackendError):
        b.window_ids()


def test_kde_title_of_a_new_window_and_no_panels(monkeypatch):
    b, _ = kde(monkeypatch, {"getwindowname": {"{a}": "Сохранить?\n", "{p}": "\n", "{n}": "\n"},
                             "getwindowclassname": {"{p}": "org.kde.plasmashell", "{n}": "mpv"}})
    assert b.window_title("{a}") == "Сохранить?" and b.window_title("{p}") is None and b.window_title("{n}") == ""


def test_panels_are_never_reported(fake):
    fake.window_ids = lambda active_only=False: {"active": "0x1", "ids": {w["id"]: None for w in fake.wins}}
    fake.window_title = lambda wid: None if wid == "0x9" else "t"
    on_click(fake, lambda: open_dialog(fake))
    assert "window" not in server.click(10, 10)
    on_click(fake, lambda: close_dialog(fake))
    assert "closed" not in server.click(10, 10)


def test_gnome_reads_the_list_once_and_at_spi_is_skipped(monkeypatch):
    b = WaylandBackend.__new__(WaylandBackend)
    b.compositor = "gnome"
    rows = [{"id": 5, "title": "A", "focus": True}, {"id": 6, "focus": False}, {"id": 7, "window_type": 2}]
    calls = []
    monkeypatch.setattr(b, "_gnome_ext", lambda m, *a: calls.append(m) or json.dumps(rows))
    assert b.window_ids() == {"active": "5", "ids": {"5": "A", "6": None}} and calls == ["List"]
    monkeypatch.setattr(b, "_gnome_ext", lambda m, *a: None)
    assert b.window_ids() is None
