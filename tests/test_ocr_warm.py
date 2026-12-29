"""With DESKTOP_DENY_BUTTONS the OCR model is loaded in the background at the start, not in the first click."""
from __future__ import annotations

import threading

import pytest

import desktop_control.server as server
from desktop_control import deny_buttons as D
from desktop_control import ocr as OCR


@pytest.fixture
def warmed(monkeypatch):
    got = threading.Event()
    monkeypatch.setattr(OCR, "warm", got.set)
    monkeypatch.setattr(OCR, "available", lambda: True)
    monkeypatch.setattr(server, "ocr_rows", lambda: [("OCR package", True, ""), ("OCR model", True, "")])
    monkeypatch.setattr(server, "DENY", D.DenyButtons({"DESKTOP_DENY_BUTTONS": "Delete"}))
    return got


def run():
    t = server.warm_ocr()
    if t:
        t.join(5)
    return t


def test_warm_in_the_background_when_the_list_is_set(warmed):
    assert run().daemon and warmed.is_set()


def test_not_without_the_list_and_not_when_nothing_can_click(warmed, monkeypatch):
    monkeypatch.setattr(server, "READ_ONLY", True)
    assert run() is None
    monkeypatch.setattr(server, "READ_ONLY", False)
    monkeypatch.setattr(server, "DENY", D.DenyButtons({}))
    assert run() is None and not warmed.is_set()


def test_never_downloads_a_model(warmed, monkeypatch):
    monkeypatch.setattr(server, "ocr_rows", lambda: [("OCR package", True, ""), ("OCR model", None, "not downloaded")])
    run()
    assert not warmed.is_set()


def test_a_failure_stays_quiet(warmed, monkeypatch):
    def broken():
        raise RuntimeError("no model")
    monkeypatch.setattr(OCR, "warm", broken)
    monkeypatch.setattr(threading, "excepthook", lambda a: pytest.fail(f"not caught: {a.exc_value}"))
    run()


@pytest.mark.ocr
def test_warm_loads_the_engine():
    OCR.warm()
    assert OCR._engine is not None
