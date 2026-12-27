"""The journal of actions: what is in a record, what must never be, the file, and the report."""
from __future__ import annotations

import contextlib
import inspect
import json
import os
import re
import stat
import sys
import typing

import pytest

import desktop_control.server as server
from desktop_control import journal as J
from desktop_control.backends.base import BackendError

SECRET = "hunter2-Пароль-7731"
posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")


@pytest.fixture
def log(tmp_path, monkeypatch, fake):
    """use(**env) -> the server with a journal; use.rows() -> its records."""
    path = tmp_path / "log.jsonl"

    def use(**env):
        monkeypatch.setattr(server, "JOURNAL", J.Journal({"DESKTOP_AUDIT_LOG": str(path), **env}))
        return server.JOURNAL
    use.path = path
    use.rows = lambda: [json.loads(x) for x in path.read_text().splitlines()]
    use()
    return use


def test_off_by_default(fake, tmp_path, monkeypatch):
    j = J.Journal({})
    assert not j.on and not j.doctor()
    monkeypatch.setattr(server, "JOURNAL", j)
    monkeypatch.chdir(tmp_path)
    server.click(10, 10)
    assert not list(tmp_path.iterdir()) and j.n == 0


def test_a_record_has_every_field(log, fake):
    server.click(100, 100, modifiers="ctrl")
    r, = log.rows()
    assert list(r) == ["time", "session", "n", "tool", "app", "role", "ok", "error", "ms", "changed", "area", "batch_id", "args"]
    assert (r["tool"], r["app"], r["ok"], r["error"], r["n"], r["batch_id"]) == ("click", "firefox", True, None, 1, None)
    assert r["args"] == {"x": 100, "y": 100, "button": "left", "clicks": 1, "modifiers": "ctrl"} or \
        r["args"] == {"x": 100, "y": 100, "modifiers": "ctrl"}
    assert r["time"].endswith("+00:00") and r["session"] == server.JOURNAL.session and r["ms"] >= 0
    assert r["changed"] is False and r["area"] is None


def test_the_changed_area_is_in_screenshot_coordinates(log, fake, monkeypatch):
    from PIL import Image
    frames = [Image.new("RGB", (2732, 1536), (40, 40, 40)) for _ in range(2)]
    after = frames[0].copy()
    after.paste((250, 250, 250), (400, 200, 800, 600))
    n = []

    def grab(*a):
        n.append(1)
        return frames[0] if len(n) <= 2 else after
    monkeypatch.setattr(fake, "grab", grab)
    out = server.click(100, 100)
    r, = log.rows()
    assert r["changed"] is True and "changed area ({},{})-({},{})".format(*r["area"]) in out


def test_the_app_is_the_one_acted_on(log, fake):
    server.click(1000, 100)                       # over the second, inactive window
    server.key("Return")                          # the active one
    server.type_text("x", window="Терминал")      # named
    server.key("Return")                          # active now
    server.read_text("firefox")
    assert [r["app"] for r in log.rows()] == ["gnome-terminal", "firefox", "gnome-terminal", "gnome-terminal", "firefox"]


def test_no_guess_when_windows_overlap(log, fake):
    fake.wins[1].update(x=0, active=False)
    fake.wins[0]["active"] = False
    server.click(100, 100)
    assert log.rows()[0]["app"] is None


def test_the_role_and_no_name(log, fake):
    server.ui_find()
    server.ui_click(1)
    server.ui_find()
    server.ui_set_text(2, "abc")
    find, click, _, text = log.rows()
    assert (click["role"], text["role"]) == ("push button", "entry")
    assert click["args"]["index"] == 1 and text["args"]["text_len"] == 3
    assert "Сохранить" not in log.path.read_text() and "Mozilla" not in log.path.read_text()


def test_titles_only_on_request(log, fake):
    log(DESKTOP_AUDIT_TITLES="1")
    server.ui_find()
    server.ui_click(1)
    r = log.rows()[1]
    assert r["title"] == "Mozilla Firefox" and r["name"] == "Сохранить"


def test_batch_steps_point_to_their_batch(log, fake):
    server.batch([{"tool": "click", "x": 5, "y": 5}, {"tool": "wait", "seconds": 0.1},
                  {"tool": "wait_for", "role": "push button"}, {"tool": "ui_click", "index": 99}, {"tool": "click", "x": 1, "y": 1}],
                 look=False)
    rows = log.rows()
    assert [r["tool"] for r in rows] == ["click", "wait", "wait_for", "ui_click", "batch"]
    b = rows[-1]
    assert b["args"]["steps"] == 5 and {r["batch_id"] for r in rows[:-1]} == {f"{b['session']}-{b['n']}"}
    assert b["batch_id"] is None


def test_a_failed_step_fails_the_batch(log, fake, monkeypatch):
    def broken(*a, **k):
        raise BackendError(f"xclip: {SECRET}")
    monkeypatch.setattr(fake, "type_text", broken)
    server.batch([{"tool": "type_text", "text": "a"}], look=False)
    step, b = log.rows()
    assert (step["ok"], step["error"], b["ok"], b["error"]) == (False, "error", False, "error")
    assert SECRET not in log.path.read_text()


@pytest.mark.parametrize("text,code", [
    ("Paused: the human took over. Ask them, then call resume.", "paused"),
    ("stale: the UI changed, call ui_find again", "stale"),
    ("password field: the human must fill it", "secret"),
    ('window "Мой банк" not found, call list_windows', "not_found"),
    ("coordinates 5000,1 are outside the screenshot (1366x768): x from 0", "outside"),
    ('blocked by DESKTOP_DENY_BUTTONS: "Применить"', "blocked"),
    ("Stopped by the human. Only they can run: desktop-control unlock", "stopped"),
    ('"Saving" is still there after 5 s\n...', "still_there"),
    ("fake: window actions are not supported", "unsupported"),
    ("the field contains my diary", "error")])
def test_errors_become_codes(text, code):
    assert J.error_code(BackendError(text)) == code


def test_other_exceptions_give_their_type_only():
    assert J.error_code(ValueError(SECRET)) == "internal:ValueError"
    assert J.error_code(server.Cancelled("cancelled by the client")) == "cancelled"


def test_unfulfilled_waits_are_failures(log, fake):
    server.wait_for(role="nosuch", timeout=0)
    server.wait_for(role="push button", timeout=0, gone=True)
    assert [(r["ok"], r["error"]) for r in log.rows()] == [(False, "not_found"), (False, "still_there")]


def test_keys_that_could_spell_a_text_are_hidden():
    assert J.safe_combo("ctrl+shift+t Down Return F5 alt+Tab super") == "ctrl+shift+t Down Return F5 alt+Tab super"
    assert J.safe_combo("h u n t e r 2 shift+H hunter2") == "? ? ? ? ? ? ? ? ?"


def everything(secret, fake):
    """Every tool with the secret in every text argument, alone and in a batch, results ignored."""
    values = {"actions": [], "button": "left", "direction": "down", "action": "read"}
    plain = {"int": 1, "bool": False, "float": 0.0}
    steps = []
    tools = [t.name for t in server.mcp._tool_manager.list_tools()]
    for name in tools:
        fn = getattr(server, name)
        hints = typing.get_type_hints(fn)
        texts = [k for k in inspect.signature(fn).parameters if hints[k] in (str, str | None)]
        need = {k: values.get(k, plain.get(getattr(hints[k], "__name__", ""), secret))
                for k, p in inspect.signature(fn).parameters.items() if p.default is inspect.Parameter.empty}
        for args in [{**need}] + [{**need, k: secret} for k in texts] + [{**need, "index": 2, k: secret} for k in ("text",) if name == "ui_set_text"]:
            with contextlib.suppress(Exception):
                server.ui_find()
            steps.append({"tool": name, **args})
            with contextlib.suppress(Exception):
                fn(**args)
    for s in steps:
        for kw in ({}, {"enter": True} if s["tool"] in ("type_text", "ui_set_text") else {}):
            for f in (server.ui_find, lambda: server.batch([{**s, **kw}], look=False)):  # noqa: B023
                with contextlib.suppress(Exception):
                    f()
    return tools


def test_a_secret_never_reaches_the_journal(log, fake, monkeypatch):
    """Also when the backend quotes it in errors, the tree in values and names, and OCR on the screen."""
    from desktop_control import ocr
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "read", lambda img: [{"text": SECRET, "score": 1.0, "x": 5, "y": 5, "w": 50, "h": 10}])
    fake.items[1].update(value=SECRET, name=SECRET)
    fake.wins[0]["title"] = SECRET
    log(DESKTOP_AUDIT_SHOTS="1")
    tools = everything(SECRET, fake)
    server.find_text(SECRET)
    server.ui_click(1)

    def broken(*a, **k):
        raise BackendError(f"failed on {SECRET}")
    for m in ("type_text", "a11y_set_text", "a11y_act", "launch", "keys", "focus", "a11y_tree"):
        monkeypatch.setattr(fake, m, broken)
    everything(SECRET, fake)
    seen = {r["tool"] for r in log.rows()}
    assert seen == set(tools)
    raw = re.sub(r"\b\d{13}-", "", log.path.read_text())  # the time in names of pictures may well contain 7731
    for form in (SECRET, "hunter2", "7731", "Пароль", json.dumps(SECRET)[1:-1]):
        assert form not in raw, next(x for x in raw.splitlines() if form in x)


def test_with_titles_recognized_text_still_stays_out(log, fake, monkeypatch):
    from desktop_control import ocr
    log(DESKTOP_AUDIT_TITLES="1")
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "read", lambda img: [{"text": SECRET, "score": 1.0, "x": 5, "y": 5, "w": 50, "h": 10}])
    server.find_text(SECRET)
    server.ui_click(1)
    assert log.rows()[1]["role"] == "text (OCR)" and SECRET not in log.path.read_text()


# ---------------- the file ----------------

@posix
def test_the_file_is_private_also_when_it_was_not(log, fake):
    log.path.write_text("")
    log.path.chmod(0o644)
    server.click(1, 1)
    assert stat.S_IMODE(log.path.stat().st_mode) == 0o600


def test_rotation_keeps_a_few_files_and_whole_lines(log, fake):
    log(DESKTOP_AUDIT_MAX_MB="0.001")
    for _ in range(40):
        server.click(1, 1)
    files = sorted(p.name for p in log.path.parent.iterdir())
    assert files == ["log.jsonl", "log.jsonl.1", "log.jsonl.2", "log.jsonl.3"]
    nums = []
    for name in reversed(files):
        p = log.path.parent / name
        assert p.stat().st_size <= 1100
        nums += [json.loads(x)["n"] for x in p.read_text().splitlines()]
    assert nums == list(range(nums[0], 41))


@pytest.mark.parametrize("where", ["missing/log.jsonl", "."])
def test_a_broken_journal_never_breaks_the_action(log, fake, tmp_path, monkeypatch, where):
    j = J.Journal({"DESKTOP_AUDIT_LOG": str(tmp_path / where)})
    monkeypatch.setattr(server, "JOURNAL", j)
    assert server.click(10, 10).startswith("clicked")
    line = next(x for x in server.doctor().splitlines() if "action journal" in x)
    assert line.startswith("✗") and "1 records lost" in line


@posix
def test_a_pipe_does_not_hang_the_server(tmp_path):
    os.mkfifo(tmp_path / "log")
    j = J.Journal({"DESKTOP_AUDIT_LOG": str(tmp_path / "log")})
    with j.call("click", {}):
        pass
    assert j.lost == 1


def test_a_cut_line_does_not_spoil_the_next(log, fake, monkeypatch):
    real = os.write
    monkeypatch.setattr(J.os, "write", lambda fd, data: real(fd, data[:20]))
    server.click(1, 1)
    monkeypatch.setattr(J.os, "write", real)
    server.click(2, 2)
    rows, bad = J.read_log([str(log.path)])
    assert len(rows) == 1 and bad == 1
    assert "1 records were lost" in server.doctor()


def test_doctor_names_the_journal_and_a_wrong_size(log):
    log(DESKTOP_AUDIT_MAX_MB="big")
    out = server.doctor()
    assert "✓ action journal: " in out and "✗ action journal setting: DESKTOP_AUDIT_MAX_MB" in out


def test_pictures_only_on_request(log, fake):
    server.click(1, 1)
    assert not (log.path.parent / "log.jsonl.shots").exists()
    log(DESKTOP_AUDIT_SHOTS="1")
    server.click(1, 1)
    r = log.rows()[-1]
    d = log.path.parent / "log.jsonl.shots"
    assert sorted(p.name for p in d.iterdir()) == sorted(r["shots"]) and [s.rsplit("-", 1)[1] for s in r["shots"]] == ["before.jpg", "after.jpg"]
    if sys.platform != "win32":
        assert stat.S_IMODE(d.stat().st_mode) == 0o700 and all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in d.iterdir())


def test_old_pictures_go_and_foreign_files_stay(log, fake, monkeypatch):
    monkeypatch.setattr(J, "KEEP_SHOTS", 4)
    log(DESKTOP_AUDIT_SHOTS="1")
    d = log.path.parent / "log.jsonl.shots"
    d.mkdir()
    (d / "0-mine.jpg").write_text("x")
    for _ in range(5):
        server.click(1, 1)
    assert len(list(d.iterdir())) == 5 and (d / "0-mine.jpg").exists()


# ---------------- report ----------------

def test_report(log, fake, capsys):
    for _ in range(3):
        server.click(1, 1)
    with pytest.raises(BackendError):
        server.click(9000, 1)
    server.batch([{"tool": "wait", "seconds": 0}], look=False)
    with log.path.open("a") as f:
        f.write("garbage\n")
    assert J.report([str(log.path)]) == 0
    out = capsys.readouterr().out
    assert "6 records, 1 sessions" in out and "failed: 1 (17%)" in out and "unreadable lines: 1" in out
    row = next(x.split() for x in out.splitlines() if x.startswith("click"))
    assert row[1:3] == ["4", "1"] and "1  click: outside" in out


def test_report_command_does_not_start_the_server(log, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["desktop-control", "report", str(log.path.parent / "none")])
    with pytest.raises(SystemExit) as e:
        server.main()
    assert e.value.code == 1 and "none" in capsys.readouterr().err
    assert J.report([]) == 2
