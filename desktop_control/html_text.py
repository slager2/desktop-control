"""HTML -> the plain text and table rows a paste should produce, and the comparison with what a field
shows afterwards. Pure, standard library only."""
from __future__ import annotations

import re
from html.parser import HTMLParser

SKIP = {"script", "style", "title", "template"}
CELLS = {"td", "th"}
BLOCKS = {"address", "article", "aside", "blockquote", "br", "caption", "dd", "div", "dl", "dt", "figure", "footer",
          "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
          "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul"}
MAX_SPAN = 100
# Not content: invisible characters, the embedded-object mark of AT-SPI, list bullets the browser draws.
_IGNORED = re.compile("[\\s\u200b-\u200d\u2060\ufeff\ufffc\u2022\u25e6\u25aa]+")


def norm(s: str) -> str:
    """Text for comparison: no whitespace at all (the tree and the editor lay it out differently)."""
    return _IGNORED.sub("", s or "")


class Parsed(HTMLParser):
    """plain: cells separated by tabs, rows and blocks by newlines. rows: the cell texts of every
    table row (outermost tables; a nested table is flattened into its cell). spans, nested: whether
    there are merged cells or nested tables."""

    def __init__(self, html: str):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.rows: list[list[str]] = []
        self.has_table = self.spans = self.nested = False
        self._skip = self._depth = 0
        self._row: list[tuple[str, int, int]] | None = None
        self._cell: list[str] | None = None
        self._span = (1, 1)
        self._down: dict[int, int] = {}  # column -> rows it is still covered from above
        self.feed(html)
        self.close()
        self._end_row()
        lines = (ln.strip(" ") for ln in "".join(self.out).split("\n"))
        self.plain = "\n".join(ln for ln in lines if ln)

    def handle_starttag(self, tag, attrs):
        if tag in SKIP:
            self._skip += 1
        if self._skip:
            return
        if tag == "table":
            self._depth += 1
            if self._depth == 1:
                self.has_table = True
                self.out.append("\n")
                self._down = {}
            else:
                self.nested = True
        if self._depth == 1 and tag in ("tr", "thead", "tbody", "tfoot"):
            self._end_row()
            if tag == "tr":
                self._row = []
        elif self._depth == 1 and tag in CELLS:
            self._end_cell()
            if self._row is None:
                self._row = []
            self._cell = []
            a = dict(attrs)
            self._span = (self._number(a.get("colspan")), self._number(a.get("rowspan")))
            self.spans |= self._span != (1, 1)
        elif tag in BLOCKS:
            self._break()

    @staticmethod
    def _number(v) -> int:
        v = (v or "").strip()
        return min(max(int(v), 1), MAX_SPAN) if v.isascii() and v.isdigit() else 1

    def handle_endtag(self, tag):
        if tag in SKIP:
            self._skip = max(0, self._skip - 1)
        elif self._skip:
            pass
        elif tag == "table" and self._depth:
            if self._depth == 1:
                self._end_row()
                self.out.append("\n")
            self._depth -= 1
            self._break()
        elif self._depth == 1 and tag in CELLS:
            self._end_cell()
        elif self._depth == 1 and tag == "tr":
            self._end_row()
        elif tag in BLOCKS:
            self._break()

    def _break(self):
        if self._cell is not None:
            self._cell.append(" ")  # a line break inside a cell would break the row
        elif not self._depth:
            self.out.append("\n")

    def handle_data(self, data):
        if self._skip:
            return
        data = re.sub(r"\s+", " ", data)
        if self._cell is not None:
            self._cell.append(data)
        elif data.strip() or not self._depth:
            self.out.append(data)

    def _end_cell(self):
        if self._cell is not None and self._row is not None:
            self._row.append((" ".join("".join(self._cell).split()), *self._span))
        self._cell = None

    def _end_row(self):
        self._end_cell()
        row, self._row = self._row, None
        if row is None:
            return
        line: list[str] = []

        def covered():  # columns a merged cell of an earlier row still takes
            while self._down.get(len(line), 0) > 0:
                self._down[len(line)] -= 1
                line.append("")
        for text, cols, rows in row:
            covered()
            for i in range(cols):
                self._down[len(line)] = rows - 1
                line.append(text if i == 0 else "")
        covered()
        if row:
            self.rows.append([c[0] for c in row])
            self.out.append("\n" + "\t".join(line) + "\n")


def compare(html: str, text: str, value: str, rows: list[list[str]], was: str | None = None) -> tuple[bool, str]:
    """(verified, note) for a field that shows `value` and table `rows` after pasting html with the
    plain text `text`. was=None: the paste replaced everything, so the field must hold exactly this
    content. was=old value: the paste went into existing content, so the text must be there once more
    than before, or, when a selection was replaced, be all there is. The note never claims more than what was compared."""
    p = Parsed(html)
    got, markup = norm(value), norm(html)
    old = norm(was) if was is not None else ""
    wanted = [w for w in dict.fromkeys((norm(p.plain), norm(text))) if w]
    if not wanted:
        return False, "the HTML has no text to check: result NOT verified"

    replaced = bool(old) and got != old and got in wanted
    tail = ", replaced the previous content" if replaced else ""

    def found(w: str) -> bool:
        if replaced:
            return got == w
        return got == w if was is None else got.count(w) > old.count(w)
    if "<" in markup and markup not in wanted and got.count(markup) > old.count(markup):
        return False, "WARNING: the field took the HTML markup as plain text"
    if not any(found(w) for w in wanted):
        if was is not None and got == old:
            return False, "WARNING: the field did not change, the paste had no effect"
        missing = sum(norm(c) not in got for r in p.rows for c in r)
        if missing:
            return False, f"WARNING: the text of {missing} table cells is not in the field"
        if any(w in got for w in wanted):
            return False, "WARNING: the field holds other text besides the pasted one"
        return False, "WARNING: the field does not hold the pasted text"
    if not p.has_table:
        return True, "text verified" + tail
    want = [[norm(c) for c in r] for r in p.rows]
    have = [[norm(c) for c in r] for r in rows]
    n = len(want)
    same = have == want if was is None or replaced else any(have[i:i + n] == want for i in range(len(have) - n + 1))
    if not want or not same or p.nested:
        return True, "text verified, table structure not verified" + tail
    return True, "text verified, table rows and cells verified" + (" (merged cells not checked)" if p.spans else "") + tail
