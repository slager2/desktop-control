import pytest

from desktop_control.keys import CHAR_PUNCT, PUNCT_CHAR, PUNCT_NAMES, canon_key, parse, split


@pytest.mark.parametrize("raw, want", [
    ("enter", "Return"), ("Enter", "Return"), ("ESC", "Escape"), ("backspace", "BackSpace"),
    ("pgup", "Prior"), ("PageDown", "Next"), ("del", "Delete"), ("space", "space"),
    ("f5", "F5"), ("F12", "F12"), ("f24", "F24"),
    ("control", "ctrl"), ("Ctrl", "ctrl"), ("cmd", "super"), ("win", "super"), ("option", "alt"),
    ("a", "a"), ("T", "t"), ("L", "l"), ("1", "1"), ("ф", "ф"), ("Ф", "Ф"),
])
def test_canon_key(raw, want):
    assert canon_key(raw) == want


def test_canon_key_passes_unknown_names_through():
    # The backend, not keys.py, decides whether it can map a name; it must raise if not.
    assert canon_key("f25") == "f25"
    assert canon_key("XF86AudioMute") == "XF86AudioMute"


@pytest.mark.parametrize("char, name", [
    ("+", "plus"), ("-", "minus"), ("=", "equal"), (",", "comma"), (".", "period"), ("/", "slash"),
    ("\\", "backslash"), (";", "semicolon"), ("'", "apostrophe"), ("`", "grave"), ("[", "bracketleft"),
    ("]", "bracketright"), ("<", "less"), (">", "greater"), ("?", "question"), ("!", "exclam"),
    ("@", "at"), ("#", "numbersign"), ("$", "dollar"), ("%", "percent"), ("^", "asciicircum"),
    ("&", "ampersand"), ("*", "asterisk"), ("(", "parenleft"), (")", "parenright"), ("_", "underscore"),
    (":", "colon"), ('"', "quotedbl"), ("|", "bar"), ("{", "braceleft"), ("}", "braceright"),
    ("~", "asciitilde"),
])
def test_canon_key_punctuation(char, name):
    assert canon_key(char) == name
    assert canon_key(name) == name
    assert canon_key(name.upper()) == name
    assert canon_key(name.capitalize()) == name
    assert PUNCT_CHAR[name] == char


def test_punct_tables_are_consistent():
    assert isinstance(PUNCT_NAMES, frozenset)
    assert PUNCT_NAMES == set(PUNCT_CHAR)
    assert len(set(PUNCT_CHAR.values())) == len(PUNCT_CHAR)
    assert all(CHAR_PUNCT[c] == n for n, c in PUNCT_CHAR.items())
    assert all(len(c) == 1 for c in PUNCT_CHAR.values())


@pytest.mark.parametrize("combo, want", [
    ("ctrl+l", ["ctrl+l"]),
    ("ctrl+L", ["ctrl+l"]),
    ("L", ["l"]),
    ("shift+l", ["shift+l"]),
    ("ctrl+shift+T  Down enter", ["ctrl+shift+t", "Down", "Return"]),
    ("Cmd+Option+esc", ["super+alt+Escape"]),
    ("alt+Tab", ["alt+Tab"]),
    ("Down Down Return", ["Down", "Down", "Return"]),
    ("super", ["super"]),
    ("ctrl++", ["ctrl+plus"]),
    ("ctrl+-", ["ctrl+minus"]),
    ("ctrl+=", ["ctrl+equal"]),
    ("ctrl+shift++", ["ctrl+shift+plus"]),
    ("ctrl+plus", ["ctrl+plus"]),
    ("ctrl+Plus", ["ctrl+plus"]),
    ("ctrl+", ["ctrl+plus"]),
    ("+", ["plus"]),
    ("++", ["plus"]),
    ("-", ["minus"]),
    ("ctrl++ ctrl+-", ["ctrl+plus", "ctrl+minus"]),
    ("ctrl+/ alt+. ctrl+,", ["ctrl+slash", "alt+period", "ctrl+comma"]),
    ("ctrl+shift+[", ["ctrl+shift+bracketleft"]),
    ("ctrl+0 F5", ["ctrl+0", "F5"]),
    ("", []),
    ("   ", []),
])
def test_parse(combo, want):
    assert parse(combo) == want


@pytest.mark.parametrize("bad", ["a+b", "ctrl+x+y", "Return+a", "foo+l", "a++", "plus+a"])
def test_parse_rejects_non_modifier_prefix(bad):
    with pytest.raises(ValueError, match="модификатор"):
        parse(bad)


@pytest.mark.parametrize("bad", ["ctrl++a", "+a", "ctrl+++a"])
def test_parse_rejects_empty_key(bad):
    with pytest.raises(ValueError):
        parse(bad)


def test_parse_error_names_the_offending_part():
    with pytest.raises(ValueError) as e:
        parse("ctrl+l foo+bar+z")
    assert "foo+bar+z" in str(e.value)


def test_parse_output_never_contains_a_raw_plus_key():
    for combo in ("ctrl++", "+", "ctrl+shift++", "alt++"):
        for c in parse(combo):
            mods, key = split(c)
            assert key == "plus" and all(mods)


def test_split():
    assert split("ctrl+shift+t") == (["ctrl", "shift"], "t")
    assert split("Return") == ([], "Return")
    assert split("ctrl+plus") == (["ctrl"], "plus")
