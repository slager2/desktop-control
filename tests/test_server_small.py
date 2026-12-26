"""Small things: arguments checked before anything is touched, hints, honest notes, the doctor's first line."""
from __future__ import annotations

import asyncio
import subprocess

import pytest

import desktop_control.server as server
from desktop_control import __version__
from desktop_control.backends import BackendError


@pytest.mark.parametrize("call,why", [
    (lambda: server.click(1, 1, modifiers="ctlr"), "modifiers"),
    (lambda: server.click(1, 1, button="middel"), "button: left, right or middle"),
    (lambda: server.scroll(1, 1, direction="dwon"), "direction"),
    (lambda: server.key("nope+l"), "nope"),
])
def test_bad_arguments_are_refused_before_anything_is_touched(fake, call, why):
    server.view()
    fake.calls.clear()
    with pytest.raises(BackendError, match=why):
        call()
    assert fake.calls == []  # not even a before-frame


def test_a_bad_argument_does_not_hide_behind_the_pause(fake):
    server._state["paused"] = True
    with pytest.raises(BackendError, match="modifiers"):
        server.click(1, 1, modifiers="ctlr")


def test_a_shortened_list_says_how_to_narrow_it(fake):
    fake.a11y_tree = lambda w, query="", role="": {"window": w["title"], "items": [dict(i) for i in fake.items], "total": 300}
    head = server.ui_find().split("\n")[0]
    assert "found 300, shown 2" in head and "narrow with query or role" in head
    fake.a11y_tree = lambda w, query="", role="": {"window": w["title"], "items": [dict(i) for i in fake.items], "total": 2}
    assert "narrow" not in server.ui_find()


def test_focus_on_another_monitor_does_not_judge_the_old_one(fake):
    fake.mons = [{"left": 0, "top": 0, "width": 2732, "height": 768}, {"left": 0, "top": 0, "width": 1366, "height": 768},
                 {"left": 1366, "top": 0, "width": 1366, "height": 768}]
    server.screenshot(monitor=1)
    for kw in ({"look": True}, {"look": True, "marks": True}, {}):
        server.focus_window("firefox")
        server.screenshot(monitor=1)
        out = server.focus_window("Терминал", **kw)
        text = out if isinstance(out, str) else out[0]
        assert "monitor 2" in text and "screen did not change" not in text, kw
        server.screenshot(monitor=1)
    assert "screen did not change" in server.focus_window("firefox")  # the same monitor: judged as before


def test_doctor_starts_with_version_commit_and_tool_count(fake):
    first = server.doctor().split("\n")[0]
    tools = len(asyncio.run(server.mcp.list_tools()))
    assert first.startswith(f"desktop-control {__version__}, commit ") and first.endswith(f"{tools} tools")


def test_doctor_says_when_the_files_are_newer_than_the_running_server(fake, monkeypatch):
    monkeypatch.setattr(server, "COMMIT", "aaaaaaa")
    monkeypatch.setattr(server, "read_commit", lambda: "bbbbbbb")
    first = server.doctor().split("\n")[0]
    assert "commit aaaaaaa" in first and "bbbbbbb" in first and "reconnect" in first


def test_read_commit(tmp_path):
    def git(*a, cwd=tmp_path):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a], cwd=cwd, check=True,
                              capture_output=True, text=True).stdout.strip()
    assert server.read_commit(tmp_path) == "unknown"
    try:
        git("init", "-q")
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("no git")
    assert server.read_commit(tmp_path) == "unknown"  # no commit yet
    git("commit", "-q", "--allow-empty", "-m", "x")
    head = git("rev-parse", "HEAD")[:7]
    assert server.read_commit(tmp_path) == head
    git("worktree", "add", "-q", "-b", "side", str(tmp_path / "wt"))
    assert server.read_commit(tmp_path / "wt") == head
    git("pack-refs", "--all")
    assert server.read_commit(tmp_path) == head
    git("checkout", "-q", "--detach")
    assert server.read_commit(tmp_path) == head
