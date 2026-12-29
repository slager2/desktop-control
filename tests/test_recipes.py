"""Recipes: save steps that worked, run them again with other texts."""
import json
import os

import pytest

from desktop_control import recipes, server
from desktop_control.backends.base import BackendError


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("DESKTOP_RECIPES", str(tmp_path / "r"))
    return tmp_path / "r"


@pytest.fixture(autouse=True)
def whole_tree(fake, monkeypatch):
    """The fake reports more elements than it lists: here it lists all of them."""
    def a11y_tree(w, query="", role=""):
        items = [i for i in fake.items if query.casefold() in i["name"].casefold() and role in ("", i["role"])]
        return {"window": w["title"], "items": items, "total": len(items)}
    monkeypatch.setattr(fake, "a11y_tree", a11y_tree)


def calls(fake, name):
    return [c for c in fake.calls if c[0] == name]


def test_steps_that_worked_are_kept_and_repeated_with_other_values(fake, home):
    server.focus_window("Терминал")
    server.type_text("Алгебра", window="Терминал")
    out = server.recipe("save", "урок", values={"title": "Алгебра"}, last=2)
    assert "{title}" in out and "Алгебра" not in (home / "урок.json").read_text()
    if os.name != "nt":
        assert (home / "урок.json").stat().st_mode & 0o777 == 0o600
    fake.calls.clear()
    out = server.recipe("run", "урок", values={"title": "Физика"}, look=False)
    assert "all 2 steps done" in out
    assert any("Физика" in str(c) for c in calls(fake, "type_text"))
    assert '"урок": 2 steps, values: title' == server.recipe("list")


def test_a_number_becomes_a_name(fake):
    server.ui_find("Сохранить")
    server.ui_click(1)
    assert server._state["steps"][-1] == {"tool": "ui_click", "query": "Сохранить", "role": "push button"}


def test_batch_steps_are_remembered_too_and_a_run_is_not(fake):
    server.batch([{"tool": "key", "combo": "F5"}, {"tool": "ui_click", "query": "Сохранить"}], look=False)
    assert [s["tool"] for s in server._state["steps"]] == ["key", "ui_click"]
    server.recipe("save", "a", last=2)
    server.recipe("run", "a", look=False)
    assert len(server._state["steps"]) == 2


def test_pixels_and_launch_are_refused(fake, home):
    server.click(10, 10)
    with pytest.raises(BackendError, match="cannot be repeated"):
        server.recipe("save", "a", last=1)
    with pytest.raises(BackendError, match="not allowed in batch: launch"):
        server.recipe("save", "a", steps=[{"tool": "launch", "app": "rm"}])
    assert not home.exists()


def test_a_run_stops_at_the_first_failure(fake):
    server.recipe("save", "a", steps=[{"tool": "ui_click", "query": "Нет такой"}, {"tool": "key", "combo": "Return"}])
    out = server.recipe("run", "a", look=False)
    assert "STOPPED" in out and "ERROR in ui_click" in out and not calls(fake, "keys")


def test_a_run_stops_at_a_step_that_is_not_confirmed(fake, monkeypatch):
    fake.items.append({**fake.items[0], "role": "entry", "name": "Тема", "path": "0/7", "states": ["editable"]})
    monkeypatch.setattr(fake, "a11y_set_text", lambda w, it, t: {"ok": True, "value": "другое", "match": False})
    server.recipe("save", "a", steps=[{"tool": "ui_set_text", "query": "Тема", "text": "x"}, {"tool": "key", "combo": "Return"}])
    out = server.recipe("run", "a", look=False)
    assert "STOPPED" in out and "not confirmed" in out and not calls(fake, "keys")


def test_values_must_fit(fake):
    steps = [{"tool": "type_text", "text": "Алгебра {x}"}]
    with pytest.raises(BackendError, match="no step contains"):
        server.recipe("save", "a", values={"t": "Химия"}, steps=steps)
    server.recipe("save", "a", values={"t": "Алгебра"}, steps=steps)
    for bad in ({}, {"t": "a", "z": "b"}):
        with pytest.raises(BackendError, match="nothing was done"):
            server.recipe("run", "a", values=bad)
    assert recipes.filled(recipes.load("a"), {"t": "{x} {t}"}) == [{"tool": "type_text", "text": "{x} {t} {x}"}]


@pytest.mark.parametrize("name", ["", "../a", "a/b", ".x", "a" * 80])
def test_a_name_is_not_a_path(name):
    with pytest.raises(BackendError, match="name:"):
        server.recipe("run", name)


def test_a_damaged_file_is_an_error(home):
    home.mkdir()
    (home / "a.json").write_text(json.dumps({"version": 1, "names": [], "steps": ["rm"]}))
    with pytest.raises(BackendError, match="cannot be read"):
        server.recipe("run", "a")


def test_delete(fake, home):
    server.recipe("save", "a", steps=[{"tool": "key", "combo": "F5"}])
    server.recipe("delete", "a")
    assert not list(home.iterdir()) and server.recipe("list") == "no recipes yet"
