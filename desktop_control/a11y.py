"""Pure helpers shared by accessibility backends (stdlib only: atspi.py imports this
under the system python)."""


def matcher(query, role):
    """Rank function for elements: 0 exact name, 1 prefix, 2 substring, 3 match in value; None = no match.
    An element without a name is matched by its label (text found near it). role filters by substring of
    the element role or kind. Empty query and role match everything (rank 0)."""
    q, r = query.casefold(), role.casefold()

    def rank(item):
        if r and r not in item["role"] and r not in item.get("kind", ""):
            return None
        if not q:
            return 0
        name, value = (item["name"] or item.get("label", "")).casefold(), item.get("value", "").casefold()
        for score, ok in enumerate((name == q, name.startswith(q), q in name, q in value)):
            if ok:
                return score
        return None
    return rank


_UNSAFE = {"Cc", "Zl", "Zp"}  # control chars (\n, \r, \t, ESC, \x85...), U+2028, U+2029


def sanitize(text, cap=200):
    """Untrusted UI text (window titles, element names) -> one line: control chars and line or
    paragraph separators become spaces, length capped. A title cannot fake extra rows then."""
    import unicodedata
    return "".join(" " if unicodedata.category(c) in _UNSAFE else c for c in (text or "")[:cap])
