"""wait_for(gone=True): until an element is really gone, not merely unreadable."""
from __future__ import annotations

import pytest

import desktop_control.server as server
from desktop_control import ocr as OCR
from desktop_control.backends import BackendError

SAVE = {"text": "Сохранить", "score": 0.9, "x": 5, "y": 5, "w": 50, "h": 20}


@pytest.fixture(autouse=True)
def no_ocr(monkeypatch):
    monkeypatch.setattr(OCR, "available", lambda: False)


def script(fake, *looks):
    """What each tree read shows in turn (the last one repeats): True = the button, False = nothing,
    an exception = a failed read."""
    btn = fake.items[0]
    n = {"n": 0}

    def tree(window, query="", role=""):
        look = looks[min(n["n"], len(looks) - 1)]
        n["n"] += 1
        if isinstance(look, Exception):
            raise look
        items = [dict(btn)] if look else []
        return {"window": window["title"], "items": items, "total": len(items)}
    fake.a11y_tree = tree
    return n


def test_gone_after_two_looks_in_a_row(fake):
    n = script(fake, True, True, False, False)
    out = server.wait_for("Сохранить", gone=True)
    assert out.startswith('"Сохранить" is gone after ') and n["n"] == 4


def test_one_missing_look_is_not_gone(fake):
    n = script(fake, True, False, True, False, False)
    assert "is gone" in server.wait_for("Сохранить", gone=True) and n["n"] == 5


def test_a_failed_read_is_not_gone(fake):
    err = BackendError("no answer")
    n = script(fake, True, False, err, False, False)
    assert "is gone" in server.wait_for("Сохранить", gone=True) and n["n"] == 5
    script(fake, True, err)
    out = server.wait_for("Сохранить", gone=True, timeout=1)
    assert "NOT confirmed" in out and "no answer" in out and "is gone" not in out


def test_still_there_is_said_and_numbered(fake):
    script(fake, True)
    out = server.wait_for("Сохранить", gone=True, timeout=1)
    assert "still there after 1 s" in out and '1. push button "Сохранить"' in out
    server.ui_click(1)


def test_never_there(fake):
    out = server.wait_for("Сохранитьь", gone=True)
    assert "was not present" in out and "is gone" not in out
    script(fake, False)
    assert "was not present" in server.wait_for("Сохранить", gone=True, timeout=0)


def test_closed_window_counts_when_it_was_there(fake):
    script(fake, True)
    fake.wins[0]["active"], fake.wins[1]["active"] = False, True
    n = {"n": 0}

    def windows():
        n["n"] += 1
        return [dict(w) for w in (fake.wins if n["n"] <= 3 else fake.wins[:1])]
    fake.windows = windows
    assert 'window "Терминал" was closed' in server.wait_for("Сохранить", gone=True)


def test_the_window_is_kept_when_its_title_or_the_active_window_changes(fake):
    seen = []
    btn = fake.items[0]

    def tree(window, query="", role=""):
        seen.append((window["id"], window["title"]))
        fake.wins[0].update(title="Other", active=False)
        fake.wins[1]["active"] = True
        items = [dict(btn)] if len(seen) < 3 else []
        return {"window": window["title"], "items": items, "total": len(items)}
    fake.a11y_tree = tree
    assert "is gone" in server.wait_for("Сохранить", window="Firefox", gone=True)
    assert seen[0] == ("0x1", "Mozilla Firefox") and set(seen[1:]) == {("0x1", "Other")}


def test_a_window_that_is_not_there_is_an_error(fake):
    with pytest.raises(BackendError, match="not found"):
        server.wait_for("Сохранить", window="нет такого", gone=True)


def test_found_by_ocr_is_followed_by_ocr(fake, monkeypatch):
    monkeypatch.setattr(OCR, "available", lambda: True)
    reads = []

    def read(img):
        reads.append(1)
        return [dict(SAVE)] if len(reads) < 3 else []
    monkeypatch.setattr(OCR, "read", read)
    n = script(fake, False)
    out = server.wait_for("Сохранить", gone=True)
    assert "is gone" in out and "OCR" in out and len(reads) == 4 and n["n"] == 1


def test_found_in_the_tree_never_falls_back_to_ocr(fake, monkeypatch):
    monkeypatch.setattr(OCR, "available", lambda: True)
    monkeypatch.setattr(OCR, "read", lambda img: pytest.fail("OCR used"))
    script(fake, True, False)
    assert "is gone" in server.wait_for("Сохранить", gone=True)


def test_only_the_region_counts(fake):
    assert "was not present" in server.wait_for("Сохранить", gone=True, x0=0, y0=400, x1=100, y1=500)


def test_unreadable_tree_and_nothing_on_screen_names_the_error(fake, monkeypatch):
    monkeypatch.setattr(OCR, "available", lambda: True)
    monkeypatch.setattr(OCR, "read", lambda img: [])
    script(fake, BackendError("no tree here"))
    out = server.wait_for("Сохранить", gone=True)
    assert "was not present" in out and "no tree here" in out
