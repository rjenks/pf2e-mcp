"""The `traits` filter shared by the search and list tools.

`entries.traits` holds Foundry's slugs, with a trait's value as part of the
slug: "deadly-d8", "thrown-10", "additive1", "versatile-p". A request matches a
whole slug, or a slug's trait without its value, so "deadly" finds every deadly
die while "fatal" doesn't find "fatal-aim-d10", a different trait."""

from __future__ import annotations

import difflib
import re
import sqlite3

_NUMBER = re.compile(r"(.+?)-?(?:\d*d)?\d+")

# Traits whose value is a word, which nothing in the slug sets apart from a
# two-word trait such as "ranged-trip". tests/test_trait_filter.py fails on a
# hyphenated slug in the data that is in neither group.
WORD_VALUED = frozenset(
    {"attached", "deflecting", "entrench", "integrated", "launching", "persona", "versatile"}
)

# Printed as a trait, but a column of its own here.
_RARITIES = frozenset({"common", "uncommon", "rare", "unique"})


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return re.sub(r"(?<=\d)-?(ft|feet|foot)$", "", slug)


def base(slug: str) -> str:
    """The trait a stored slug is an instance of: "two-hand-d12" -> "two-hand"."""
    first = slug.split("-")[0]
    if first in WORD_VALUED:
        return first
    numbered = _NUMBER.fullmatch(slug)
    return numbered[1] if numbered else slug


def _key(slug: str) -> str:
    return slug.replace("-", "")


def build(conn: sqlite3.Connection, traits: list[str] | None, pack: str | None = None) -> tuple[str, list[str], str]:
    """`(sql, params, note)` for entries with every one of `traits`: a fragment
    to append to a WHERE clause over `entries`, and its parameters. `note` is
    empty unless a trait is on nothing in `pack` (the whole database if None),
    in which case the filter can match nothing and `note` says so."""
    if not traits:
        return "", [], ""
    packs: dict[str, set[str]] = {}
    for value, found_in in conn.execute("SELECT DISTINCT t.value, e.pack FROM entries e, json_each(e.traits) t"):
        packs.setdefault(value, set()).add(found_in)

    sql, params, notes = "", [], []
    for trait in traits:
        wanted = _slug(trait)
        if wanted in _RARITIES:
            sql += " AND rarity = ?"
            params.append(wanted)
            continue
        slugs = sorted(s for s in packs if wanted and _key(wanted) in (_key(s), _key(base(s))))
        here = [s for s in slugs if pack is None or pack in packs[s]]
        if not here:
            elsewhere = sorted(set().union(*(packs[s] for s in slugs)))
            notes.append(_unmatched(trait, wanted, pack, elsewhere, packs))
        sql += f" AND EXISTS (SELECT 1 FROM json_each(traits) WHERE value IN ({','.join('?' * len(here))}))"
        params += here
    return sql, params, " ".join(notes)


def _unmatched(trait: str, wanted: str, pack: str | None, elsewhere: list[str], known: dict[str, set[str]]) -> str:
    if elsewhere:
        return f"Nothing in the '{pack}' pack has the trait '{trait}', only entries in: {', '.join(elsewhere)}."
    names = sorted({base(s) for s, found_in in known.items() if pack is None or pack in found_in})
    near = difflib.get_close_matches(wanted, names, n=3)
    hint = f" Did you mean {', '.join(near)}?" if near else ""
    return f"No entry in the database has the trait '{trait}', so nothing can match.{hint}"
