"""Pure helpers shared by accessibility backends (stdlib only: atspi.py imports this
under the system python)."""


def matcher(query, role):
    """Rank function for elements: 0 exact name, 1 prefix, 2 substring, 3 match in value; None = no match.
    role filters by substring of the element role. Empty query and role match everything (rank 0)."""
    q, r = query.casefold(), role.casefold()

    def rank(item):
        if r and r not in item["role"]:
            return None
        if not q:
            return 0
        name, value = item["name"].casefold(), item.get("value", "").casefold()
        for score, ok in enumerate((name == q, name.startswith(q), q in name, q in value)):
            if ok:
                return score
        return None
    return rank
