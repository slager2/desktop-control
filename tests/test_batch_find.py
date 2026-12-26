"""1.7: ui_click / ui_set_text by query instead of a number, wait_for as a batch step."""
import pytest
from conftest import FakeBackend

import desktop_control.server as server
from desktop_control.a11y import matcher
from desktop_control.backends.base import BackendError


def item(n, role, name="", **kw):
    states = ["editable"] if role in ("entry", "section") else []
    return {"path": f"0/{n}", "role": role, "name": name, "states": states, "x": 10, "y": 40 * n, "w": 100, "h": 30,
            "ref": f"/r/{n}", **kw}


class Tree(FakeBackend):
    """Filters and counts like the real tree; script: {number of the read: change to make before it}."""

    def __init__(self, items):
        super().__init__()
        self.items, self.reads, self.script, self.cap = items, 0, {}, 80

    def a11y_tree(self, window, query="", role=""):
        self.reads += 1
        self.script.get(self.reads, lambda: None)()
        rank = matcher(query, role)
        got = sorted((r, i["path"], i) for i in self.items if (r := rank(i)) is not None)
        self.calls.append(("a11y_tree", window["id"], query, role))
        return {"window": window["title"], "items": [dict(i) for *_, i in got][:self.cap], "total": len(got)}

    def did(self):
        return [c for c in self.calls if c[0] in ("a11y_act", "a11y_set_text", "click", "keys", "type_text")]


@pytest.fixture
def tb(fake, monkeypatch):
    b = Tree([item(1, "push button", "Сохранить"), item(2, "push button", "Сохранить как"), item(3, "entry", "Тема"),
              item(4, "section", label="Ход урока", kind="editor"), item(5, "push button", "Тема")])
    b.clock = fake.clock
    monkeypatch.setattr(server.OCR, "available", lambda: False)
    monkeypatch.setattr(server.time, "sleep", b.clock.sleep)
    server.set_backend(b)
    return b


def run(*steps):
    return server.batch(list(steps), look=False)


def test_eight_fields_in_one_call(tb):
    tb.items = [item(n, "entry", f"Поле {n}") for n in range(1, 9)]
    out = run(*({"tool": "ui_set_text", "query": f"Поле {n}", "text": f"v{n}"} for n in range(1, 9)))
    assert "ERROR" not in out
    assert tb.did() == [("a11y_set_text", "0x1", f"0/{n}", f"v{n}") for n in range(1, 9)]


def test_exact_name_wins_over_a_part_and_a_part_works_alone(tb):
    server.ui_click(query="сохранить")
    server.ui_click(query="ить как")
    assert tb.did() == [("a11y_act", "0x1", "0/1"), ("a11y_act", "0x1", "0/2")]


def test_a_field_is_found_among_fields_only_and_by_its_label(tb):
    server.ui_set_text(query="Тема", text="a")  # a button has the same name
    server.ui_set_text(query="Ход урока", text="b", role="editor")
    assert [c[2] for c in tb.did()] == ["0/3", "0/4"]


def test_several_matches_stop_the_batch_and_are_listed(tb):
    tb.items += [item(n, "entry", "Цель") for n in range(6, 20)]
    out = run({"tool": "ui_set_text", "query": "Тема", "text": "a"}, {"tool": "ui_set_text", "query": "Цель", "text": "b"},
              {"tool": "key", "combo": "Return"})
    assert "2. ERROR" in out and "14 matches" in out and out.count('entry "Цель"') == 10 and "remaining steps were skipped" in out
    assert [c[3] for c in tb.did()] == ["a"]


def test_a_cut_list_is_never_taken_for_one_match(tb):
    tb.items, tb.cap = [item(1, "entry", "Код")] + [item(n, "push button", "Код") for n in range(2, 9)], 3
    with pytest.raises(BackendError, match="8 matches"):
        server.ui_set_text(query="Код", text="x")
    assert tb.did() == []


def test_a_value_is_not_a_name(tb):
    tb.items = [item(1, "entry", "Имя", value="Пароль забыт")]
    with pytest.raises(BackendError, match="no field"):
        server.ui_set_text(query="забыт", text="x")


def test_field_gone_between_steps(tb):
    tb.items = [item(1, "entry", "А"), item(2, "entry", "Б")]
    tb.script = {2: lambda: tb.items.pop()}
    out = run({"tool": "ui_set_text", "query": "А", "text": "1"}, {"tool": "ui_set_text", "query": "Б", "text": "2"})
    assert '2. ERROR in ui_set_text: no field "Б"' in out and 'entry "А"' in out and len(tb.did()) == 1


def test_unnamed_field_gives_a_clear_error(tb):
    tb.items = [item(1, "entry"), item(2, "entry")]
    with pytest.raises(BackendError, match=r'no field "Цели".*2 fields without a name.*ui_find'):
        server.ui_set_text(query="Цели", text="x")


def test_password_is_found_and_refused(tb):
    tb.items = [item(1, "password text", "Пароль")]
    with pytest.raises(BackendError, match="the human must fill it"):
        server.ui_set_text(query="Пароль", text="x")


BAD = [
    ({"tool": "ui_click"}, "index or query"),
    ({"tool": "ui_click", "index": None}, "index or query"),
    ({"tool": "ui_click", "index": 1, "query": "a"}, "not both"),
    ({"tool": "ui_click", "index": 1, "window": "a"}, "not both"),
    ({"tool": "ui_click", "window": "a"}, "index or query"),
    ({"tool": "ui_click", "role": "link", "ocr": True}, "ocr"),
    ({"tool": "ui_click", "index": 1, "ocr": True}, "not both"),
    ({"tool": "ui_set_text", "text": "x"}, "index or query"),
    ({"tool": "ui_set_text", "query": "a"}, "text"),
    ({"tool": "wait_for"}, "text or role"),
    ({"tool": "wait_for", "text": "a", "timeout": 31}, "timeout"),
    ({"tool": "ui_find", "query": "a"}, "not allowed"),
    ({"tool": "find_text", "query": "a"}, "not allowed"),
]


@pytest.mark.parametrize("step,why", BAD)
def test_bad_steps_are_refused_before_the_first_one_runs(tb, step, why):
    with pytest.raises(BackendError, match=f"step 2.*{why}.*nothing was done"):
        run({"tool": "key", "combo": "Return"}, step)
    assert tb.calls == []


@pytest.mark.parametrize("step,why", [b for b in BAD if b[0]["tool"].startswith("ui_") and b[0]["tool"] != "ui_find"])
def test_the_same_rules_without_a_batch(tb, step, why):
    step = dict(step)
    with pytest.raises(BackendError, match=why):
        getattr(server, step.pop("tool"))(**step)
    assert tb.calls == []


def test_null_index_means_none_and_numbers_still_work(tb):
    server.ui_find("Сохранить как")
    out = run({"tool": "wait_for", "text": "Тема"}, {"tool": "ui_click", "index": None, "query": "Сохранить"},
              {"tool": "ui_click", "index": 1})
    assert "ERROR" not in out
    assert [c[2] for c in tb.did()] == ["0/1", "0/2"]  # wait_for left the old numbers alone


def test_wait_for_lets_the_batch_go_on_when_the_element_comes(tb):
    late = item(6, "entry", "Цели обучения")
    tb.script = {3: lambda: tb.items.append(late)}
    out = run({"tool": "wait_for", "text": "Цели обучения", "timeout": 10},
              {"tool": "ui_set_text", "query": "Цели обучения", "text": "Знать формулы"})
    assert "1. wait_for: found after" in out and "ERROR" not in out and tb.did()[0][2] == "0/6"
    assert "1. entry" not in out  # numbers from inside a batch would expire with it


@pytest.mark.parametrize("step,why", [({"text": "Нет"}, "not found within"), ({"text": "Тема", "gone": True}, "still there"),
                                      ({"text": "Нет", "gone": True}, "was not present")])
def test_wait_for_that_fails_stops_the_batch(tb, step, why):
    out = run({"tool": "wait_for", "timeout": 1, **step}, {"tool": "ui_click", "query": "Сохранить"})
    assert "1. ERROR in wait_for" in out and why in out and tb.did() == []


def test_numbers_expire_after_a_batch_with_wait_for(tb):
    run({"tool": "wait_for", "text": "Сохранить как"})
    with pytest.raises(BackendError, match="stale"):
        server.ui_click(1)


def test_all_waits_of_a_batch_take_60_s_at_most(tb):
    t0 = tb.clock.t
    out = run(*[{"tool": "wait", "seconds": 10}] * 4, {"tool": "wait_for", "text": "Нет", "timeout": 30},
              {"tool": "key", "combo": "Return"})
    assert "5. ERROR" in out and "60 s" in out and 55 <= tb.clock.t - t0 <= 62 and tb.did() == []
    with pytest.raises(BackendError, match="60 s.*nothing was done"):
        run(*[{"tool": "wait", "seconds": 10}] * 7)


def test_cancel_and_takeover_during_the_search_press_nothing(tb):
    tb.script = {1: server._cancel.set}
    try:
        with pytest.raises(BaseException, match="cancelled"):
            server.ui_click(query="Сохранить")
    finally:
        server._cancel.clear()
    tb.script = {2: lambda: server._state.update(paused=True)}
    with pytest.raises(BackendError, match="Paused"):
        server.ui_click(query="Сохранить")
    assert tb.did() == []


def box(text, y):
    return {"text": text, "score": 0.9, "x": 5, "y": y, "w": 50, "h": 20}


def test_ocr_only_when_allowed_and_only_a_single_match(tb, monkeypatch):
    seen = [box("Применить", 10), box("Применить фильтр", 60)]
    monkeypatch.setattr(server.OCR, "read", lambda img: seen)
    with pytest.raises(BackendError, match="no element"):
        server.ui_click(query="Применить")
    monkeypatch.setattr(server.OCR, "available", lambda: True)
    with pytest.raises(BackendError, match="no element"):
        server.ui_click(query="Применить")
    assert "clicked" in server.ui_click(query="Применить", ocr=True)
    assert tb.did() == [("click", 30, 20, "left", 1, [])]
    seen.append(box("Применить", 200))
    with pytest.raises(BackendError, match="2 matches"):
        server.ui_click(query="Применить", ocr=True)


def test_ocr_reads_only_an_active_window(tb, monkeypatch):
    monkeypatch.setattr(server.OCR, "available", lambda: True)
    monkeypatch.setattr(server.OCR, "read", lambda img: [box("Готово", 10)])
    tb.focus_sticks = False
    with pytest.raises(BackendError, match="active"):
        server.ui_click(query="Готово", window="Терминал", ocr=True)
    assert tb.did() == []
