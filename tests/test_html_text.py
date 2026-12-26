"""Plain text and rows out of pasted HTML, and the check of what the field shows. Pure."""
from __future__ import annotations

import pytest

from desktop_control.html_text import Parsed, compare

T = "<table><tr><td>Имя</td><td>Год</td></tr><tr><td>Анна</td><td>1990</td></tr></table>"
ROWS = [["Имя", "Год"], ["Анна", "1990"]]


@pytest.mark.parametrize("html,plain", [
    (T, "Имя\tГод\nАнна\t1990"),
    ("<table><tr><th>a<th>b<tr><td>1<td>2</table>", "a\tb\n1\t2"),  # closing tags are optional
    ("<p>one</p><p>two<br>three &amp; <b>four</b></p>", "one\ntwo\nthree & four"),
    ("<style>p{}</style><script>x()</script><title>t</title><p>only</p>", "only"),
    ("<table><tr><td><p>a</p>\n<p>b</p></td><td></td><td>c</td></tr></table>", "a b\t\tc"),
    ("<table><tr><td colspan=2>wide</td><td>x</td></tr><tr><td rowspan=2>tall</td><td>1</td><td>2</td></tr>"
     "<tr><td>3</td><td>4</td></tr></table>", "wide\t\tx\ntall\t1\t2\n\t3\t4"),
    ("<p>before</p><table><tr><td>a</td></tr></table>after", "before\na\nafter"),
    ("just text", "just text"),
    ("<img src=x>", ""),
])
def test_plain(html, plain):
    assert Parsed(html).plain == plain


def test_rows_spans_nested():
    p = Parsed(T)
    assert p.rows == ROWS and p.has_table and not p.spans and not p.nested
    p = Parsed("<table><tr><td colspan=2>w</td></tr><tr><td>a<table><tr><td>in</td></tr></table></td><td>b</td></tr></table>")
    assert p.rows == [["w"], ["a in", "b"]] and p.spans and p.nested


def test_replace_must_be_exact():
    assert compare(T, "", "Имя Год\nАнна 1990", ROWS) == (True, "text verified, table rows and cells verified")
    assert compare(T, "", "Имя\tГод\nАнна\t1990", []) == (True, "text verified, table structure not verified")
    assert compare(T, "", "Имя Год Анна 1990", [["Имя", "Год", "Анна", "1990"]])[1].endswith("structure not verified")
    ok, note = compare(T, "", "old Имя Год Анна 1990", ROWS)
    assert not ok and "other text besides" in note
    ok, note = compare(T, "", "Имя Год Анна", [])
    assert not ok and "1 table cells" in note
    assert not compare(T, "", "", [])[0]


def test_own_plain_text_counts_for_a_plain_field():
    assert compare(T, "Имя: Анна", "Имя: Анна", []) == (True, "text verified, table structure not verified")


def test_markup_in_the_field_is_not_success():
    ok, note = compare("<b>hi</b>", "", "<b>hi</b>", [], was="")
    assert not ok and "markup" in note


def test_insert_must_add_the_text_once_more():
    shown = "x Имя Год Анна 1990"
    assert compare(T, "", shown + " Имя Год Анна 1990", ROWS + ROWS, was=shown)[0]
    ok, note = compare(T, "", shown, ROWS, was=shown)  # the same table was already there: nothing happened
    assert not ok and "no effect" in note


def test_merged_and_nested_and_empty_are_honest():
    m = "<table><tr><td colspan=2>w</td></tr><tr><td>a</td><td>b</td></tr></table>"
    assert compare(m, "", "w a b", [["w"], ["a", "b"]])[1].endswith("(merged cells not checked)")
    assert compare("<img src=x>", "", "", []) == (False, "the HTML has no text to check: result NOT verified")


def test_replaced_selection_is_success():
    """ctrl+a, then a paste: the old content held the same table and more, now the field is exactly the paste."""
    old = "Имя Год Анна 1990 хвост"
    assert compare(T, "", "Имя Год Анна 1990", ROWS, was=old) == (
        True, "text verified, table rows and cells verified, replaced the previous content")
    assert compare("<b>new</b>", "", "new", [], was="старое") == (True, "text verified, replaced the previous content")
    assert compare("<b>new</b>", "", "new", [], was="") == (True, "text verified")
    ok, note = compare(T, "", "Имя Год Анна 1990 ещё", ROWS, was=old)  # not exactly the paste
    assert not ok and "other text besides" in note
