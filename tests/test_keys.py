import pytest

from desktop_control.keys import canon_key, parse, split


@pytest.mark.parametrize("raw, want", [
    ("enter", "Return"), ("Enter", "Return"), ("ESC", "Escape"), ("backspace", "BackSpace"),
    ("pgup", "Prior"), ("PageDown", "Next"), ("del", "Delete"), ("space", "space"),
    ("f5", "F5"), ("F12", "F12"), ("f24", "F24"),
    ("control", "ctrl"), ("Ctrl", "ctrl"), ("cmd", "super"), ("win", "super"), ("option", "alt"),
    ("a", "a"), ("T", "T"), ("1", "1"), ("ф", "ф"),
])
def test_canon_key(raw, want):
    assert canon_key(raw) == want


def test_canon_key_passes_unknown_names_through():
    # The backend, not keys.py, decides whether it can map a name; it must raise if not.
    assert canon_key("f25") == "f25"
    assert canon_key("XF86AudioMute") == "XF86AudioMute"


@pytest.mark.parametrize("combo, want", [
    ("ctrl+l", ["ctrl+l"]),
    ("ctrl+shift+T  Down enter", ["ctrl+shift+T", "Down", "Return"]),
    ("Cmd+Option+esc", ["super+alt+Escape"]),
    ("alt+Tab", ["alt+Tab"]),
    ("Down Down Return", ["Down", "Down", "Return"]),
    ("super", ["super"]),
    ("ctrl++", ["ctrl"]),  # empty parts are dropped
    ("", []),
    ("   ", []),
])
def test_parse(combo, want):
    assert parse(combo) == want


@pytest.mark.parametrize("bad", ["a+b", "ctrl+x+y", "Return+a", "foo+l"])
def test_parse_rejects_non_modifier_prefix(bad):
    with pytest.raises(ValueError, match="модификатор"):
        parse(bad)


def test_parse_error_names_the_offending_part():
    with pytest.raises(ValueError) as e:
        parse("ctrl+l foo+bar+z")
    assert "foo+bar+z" in str(e.value)


def test_split():
    assert split("ctrl+shift+t") == (["ctrl", "shift"], "t")
    assert split("Return") == ([], "Return")
