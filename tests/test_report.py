"""What changed, in words: report.py, and how the server uses it."""
import pytest

from desktop_control import report as R
from desktop_control import server
from desktop_control.backends.base import BackendError


def e(r, k, n="", v="", *s):
    return {"r": r, "k": k, "n": n, "v": v, "s": list(s)}


@pytest.fixture(autouse=True)
def whole_tree(fake, monkeypatch):
    """The fake reports more elements than it lists: here it lists all of them."""
    def a11y_tree(w, query="", role=""):
        items = [i for i in fake.items if query.casefold() in i["name"].casefold() and role in ("", i["role"])]
        return {"window": w["title"], "items": items, "total": len(items)}
    monkeypatch.setattr(fake, "a11y_tree", a11y_tree)


FORM = [e("1", "entry", "Имя"), e("2", "check box", "Подписка"), e("3", "push button", "Сохранить")]


def test_what_appeared_changed_and_went():
    now = [e("1", "entry", "Имя", "Анна"), e("2", "check box", "Подписка", "", "checked"), e("4", "static", "Сохранено")]
    out = R.difference(FORM, now)
    assert 'appeared: text "Сохранено"' in out
    assert 'entry "Имя" "" → "Анна"' in out and 'check box "Подписка" now checked' in out
    assert 'gone: button "Сохранить"' in out


def test_nothing_new_is_nothing_said():
    assert R.difference(FORM, FORM) == ""
    assert R.difference(FORM, [{**x, "r": "9" + x["r"]} for x in FORM]) == ""  # drawn anew


def test_a_long_text_shows_only_what_came_in():
    a = "строка\n" * 200
    out = R.difference([e("1", "terminal", "", a)], [e("1", "terminal", "", a + "$ ls\nотчёт.txt")])
    assert "отчёт.txt" in out and len(out) < 120


def test_another_page_is_described_not_compared():
    out = R.difference(FORM, [e(f"n{i}", "link", f"Ссылка {i}") for i in range(60)])
    assert out.startswith("much is new here") and "and 42 more" in out


def test_the_text_of_a_heading_is_said_once():
    out = R.describe([e("1", "heading", "Урок"), e("2", "static", "Урок"), e("3", "push button", "Назад")])
    assert out == 'text "Урок"; button "Назад"'


@pytest.fixture
def seen(fake, monkeypatch):
    """The fake window with a tree that tells: seen.now is what it shows."""
    fake.now, fake.focus_now = list(FORM), None
    monkeypatch.setattr(fake, "a11y_glance", lambda w: {"items": list(fake.now), "focus": fake.focus_now})
    act = fake.a11y_act

    def press(w, it):
        fake.now = [*FORM, e("9", "static", "Сохранено")]
        return act(w, it)
    monkeypatch.setattr(fake, "a11y_act", press)
    return fake


def test_an_action_says_what_it_did(seen):
    out = server.ui_click(query="Сохранить")
    assert 'appeared: text "Сохранено"' in out


def test_auto_gives_a_picture_only_when_words_fail(seen):
    assert isinstance(server.ui_click(query="Сохранить", look="auto"), str)
    out = server.key("F5", look="auto")
    assert isinstance(out, list) and len(out) == 2


def test_a_batch_answers_in_words(seen):
    out = server.batch([{"tool": "ui_click", "query": "Сохранить"}])
    assert isinstance(out, str) and 'appeared: text "Сохранено"' in out


def test_a_failed_batch_brings_a_picture(seen):
    out = server.batch([{"tool": "ui_click", "query": "Сохранить"}, {"tool": "ui_click", "query": "Нет такой"}])
    assert isinstance(out, list) and "ERROR in ui_click" in out[0]


def test_asked_for_a_picture_is_a_picture(seen):
    out = server.ui_click(query="Сохранить", look=True)
    assert isinstance(out, list) and "appeared" in out[0]  # the words come with it: small text need not be zoomed


def test_without_a_tree_a_batch_still_shows(fake):
    assert isinstance(server.batch([{"tool": "key", "combo": "Return"}]), list)


def test_a_focus_alone_does_not_replace_the_picture(seen):
    seen.focus_now = e("3", "push button", "Сохранить")
    real = seen.keys

    def keys(combos):
        real(combos)
        seen.focus_now = e("1", "entry", "Имя")
    seen.keys = keys
    assert 'focus: entry "Имя"' in server.key("Tab")
    seen.focus_now = e("3", "push button", "Сохранить")
    assert isinstance(server.key("Tab", look="auto"), list)


def test_an_app_closed_to_the_agent_is_not_read(seen, monkeypatch):
    from desktop_control import app_rules
    rules = app_rules.AppRules({"DESKTOP_DENY_APPS": "firefox"})
    rules.attach(seen)
    assert server.glance() is None


# ---------------- a list, and what is out of sight ----------------

def combo(fake):
    fake.items[:] = [{"path": "0/5", "role": "combo box", "name": "Класс", "ref": "/c", "states": [], "x": 10, "y": 10, "w": 50, "h": 20}]


def test_an_option_is_chosen_by_its_text(fake, monkeypatch):
    combo(fake)
    got = []
    monkeypatch.setattr(fake, "a11y_choose", lambda w, it, o: got.append(o) or {"ok": True, "value": "9"})
    assert 'chose "9", confirmed' in server.ui_set_text(query="Класс", text="9") and got == ["9"]


def test_a_wrong_option_lists_the_right_ones(fake, monkeypatch):
    combo(fake)
    monkeypatch.setattr(fake, "a11y_choose", lambda w, it, o: {"error": "no options fit", "code": "option", "options": ["8", "9"], "total": 2})
    with pytest.raises(BackendError, match='Options: "8", "9"'):
        server.ui_set_text(query="Класс", text="12")
    assert not [c for c in fake.calls if c[0] in ("a11y_set_text", "type_text", "keys")]


def test_an_element_out_of_sight_is_scrolled_to(fake, monkeypatch):
    button = dict(fake.items[0], name="Отправить", path="0/8")
    monkeypatch.setattr(fake, "a11y_reveal", lambda w, q, r: fake.items.append(button) or {"found": 1, "shown": True})
    server.ui_click(query="Отправить")
    assert ("a11y_act", "0x1", "0/8") in fake.calls


def test_one_that_cannot_be_scrolled_to_is_named(fake, monkeypatch):
    monkeypatch.setattr(fake, "a11y_reveal", lambda w, q, r: {"found": 1, "shown": False})
    with pytest.raises(BackendError, match="out of sight"):
        server.ui_click(query="Отправить")


# ---------------- launch ----------------

def test_launch_waits_for_the_window_and_says_what_it_shows(fake, monkeypatch):
    monkeypatch.setattr(fake, "a11y_glance", lambda w: {"items": FORM, "focus": None})
    real = fake.launch

    def launch(app, accessibility=True):
        out = real(app, accessibility)
        for w in fake.wins:
            w["active"] = False
        fake.wins.append({**fake.wins[0], "id": "0x77", "title": "Редактор", "active": True})
        return out
    monkeypatch.setattr(fake, "launch", launch)
    out = server.launch("gedit")
    assert 'new window: "Редактор" (active)' in out and 'button "Сохранить"' in out


def test_launch_without_a_window_says_so(fake):
    assert "no new window within 0.2 s" in server.launch("gedit", timeout=0.2) or "wait 2-3 s" in server.launch("gedit", timeout=0.2)


def test_what_is_out_of_sight_is_said_so_and_scrolling_is_no_news():
    low = {**e("5", "static", "Готово"), "h": 1}
    assert R.difference([low], [e("5", "static", "Готово")]) == ""
    assert R.difference(FORM, [*FORM, low]) == 'appeared: text "Готово" (out of sight)'
    assert "Готово" not in R.describe([*FORM, low])


def test_a_big_page_is_compared_by_what_it_shows(fake, monkeypatch):
    low = {**e("5", "static", "Готово"), "h": 1}
    now = {"items": [*FORM, low], "focus": None, "whole": True}
    monkeypatch.setattr(fake, "a11y_glance", lambda w: dict(now))
    was = server.glance()
    now.update(items=FORM, whole=False)
    assert server.told(was, True, False, False) == ""
