"""Ranking of accessibility search results.

Expected interface (the same function every backend uses, so UIA/AX results rank like AT-SPI):

    matcher(query: str, role: str) -> Callable[[dict], int | None]

The returned function takes an a11y item ({"role", "name", "value"?...}) and returns
0 exact name, 1 name prefix, 2 name substring, 3 value substring, None no match (case-insensitive,
casefold). A non-empty role must be a substring of the item's role, otherwise None. An empty query
matches everything with rank 0.

It is looked up in `desktop_control.a11y` first (a pure module, preferred), then in
`desktop_control.atspi` (pyatspi is stubbed if missing, since this test needs no D-Bus).
"""
import importlib
import sys
import types

import pytest


class _StubModule(types.ModuleType):
    """Stands in for pyatspi: any attribute (STATE_FOCUSED, Registry...) is a harmless object."""

    def __getattr__(self, name):
        return object()


def _load_matcher():
    try:
        return importlib.import_module("desktop_control.a11y").matcher
    except ModuleNotFoundError as e:
        if e.name != "desktop_control.a11y":
            raise
    stubbed = False
    try:
        import pyatspi  # noqa: F401
    except ImportError:
        sys.modules["pyatspi"] = _StubModule("pyatspi")
        stubbed = True
    try:
        return importlib.import_module("desktop_control.atspi").matcher
    except ModuleNotFoundError as e:
        if e.name != "desktop_control.atspi":
            raise
        pytest.skip(f"no matcher module yet: {e}", allow_module_level=True)
    finally:
        if stubbed:
            sys.modules.pop("pyatspi", None)


matcher = _load_matcher()


def item(name, role="push button", value=None):
    d = {"role": role, "name": name, "states": [], "path": name}
    if value is not None:
        d["value"] = value
    return d


def ranked(items, query, role=""):
    rank = matcher(query, role)
    scored = [(rank(it), n, it) for n, it in enumerate(items)]
    return [it["name"] for r, n, it in sorted(s for s in scored if s[0] is not None)]


def test_rank_levels():
    rank = matcher("сохранить", "")
    assert rank(item("Сохранить")) == 0
    assert rank(item("Сохранить как…")) == 1
    assert rank(item("Не сохранять / сохранить позже")) == 2
    assert rank(item("Поле", role="entry", value="надо сохранить")) == 3
    assert rank(item("Открыть")) is None


def test_ranking_order_is_best_first_and_stable():
    items = [
        item("Файл: сохранить всё"),
        item("Поиск", role="entry", value="сохранить"),
        item("Сохранить как…"),
        item("Сохранить"),
        item("Закрыть"),
        item("Сохранить копию"),
    ]
    assert ranked(items, "Сохранить") == [
        "Сохранить", "Сохранить как…", "Сохранить копию", "Файл: сохранить всё", "Поиск",
    ]


def test_case_insensitive_unicode():
    assert matcher("ПРИВЕТ", "")(item("привет")) == 0
    assert matcher("straße", "")(item("STRASSE")) == 0  # casefold, not lower


def test_role_filter():
    rank = matcher("", "button")
    assert rank(item("OK", role="push button")) == 0
    assert rank(item("OK", role="toggle button")) == 0
    assert rank(item("OK", role="link")) is None
    assert matcher("ok", "link")(item("OK", role="push button")) is None
    assert matcher("ok", "LINK")(item("ok", role="link")) == 0


def test_empty_query_matches_everything():
    rank = matcher("", "")
    assert rank(item("что угодно")) == 0
    assert rank(item("", role="entry")) == 0


def test_missing_value_is_fine():
    assert matcher("abc", "")(item("xyz")) is None
