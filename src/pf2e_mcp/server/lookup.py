"""Finding entries by name or slug, and names by the words in them.

A name can belong to several entries: "Shield Block" is a feat, a class feature
and a creature ability. Every lookup that takes one of them takes the first in
`ORDER`, so that all tools mean the same entry by a name (#143).
"""

from __future__ import annotations

import difflib
import re
import sqlite3
from typing import Any

#: The packs in the order a name is looked up in: what a player chooses, then
#: actions and conditions. The rest (creature and familiar abilities, effects,
#: boons, hazards) come after these. A spell is before the class feature of its
#: name, which mostly just gives it (Hero's Defiance).
PACK_ORDER = (
    "classes", "ancestries", "heritages", "backgrounds", "feats", "spells", "class-features", "ancestry-features",
    "equipment", "deities", "actions", "conditions", "variant-rules", "familiar-abilities",
)

#: ORDER BY terms for `entries`. Within a pack the Remaster printing is first.
ORDER = (
    "CASE pack " + " ".join(f"WHEN '{pack}' THEN {i}" for i, pack in enumerate(PACK_ORDER))
    + f" ELSE {len(PACK_ORDER)} END, is_remaster IS 0, pack, rowid"
)

_MAX_OTHERS = 20

_WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")


def first(
    conn: sqlite3.Connection, column: str, value: str | None, pack: str | None = None, columns: str = "*"
) -> sqlite3.Row | None:
    """The entry with this `name` (in any case) or `slug`, in `pack` if given."""
    collate = " COLLATE NOCASE" if column == "name" else ""
    return conn.execute(
        # The + keeps SQLite from reading the whole pack by its index.
        f"SELECT {columns} FROM entries WHERE {column} = ?{collate}{' AND +pack = ?' if pack else ''} "
        f"ORDER BY {ORDER} LIMIT 1",
        (value, pack) if pack else (value,),
    ).fetchone()


def others(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    """`other_matches`: every other entry with the name or slug of `row`."""
    found = [
        dict(r) for r in conn.execute(
            f"SELECT id, name, pack, type FROM entries WHERE (name = ? COLLATE NOCASE OR slug = ?) AND id != ? "
            f"ORDER BY {ORDER}", (row["name"], row["slug"], row["id"]),
        )
    ]
    result: dict[str, Any] = {"other_matches": found[:_MAX_OTHERS]}
    if len(found) > _MAX_OTHERS:
        result["other_matches_total"] = len(found)
    return result


def unknown_pack(conn: sqlite3.Connection, pack: str | None) -> str | None:
    """What to tell a caller who asks for a pack that doesn't exist."""
    if pack is None:
        return None
    packs = [r[0] for r in conn.execute("SELECT DISTINCT pack FROM entries ORDER BY pack")]
    if pack in packs:
        return None
    near = difflib.get_close_matches(pack.lower(), packs, n=3)
    hint = f" Did you mean {', '.join(near)}?" if near else ""
    return f"There is no pack '{pack}'.{hint} The packs are: {', '.join(packs)}."


# ------------------------------------------------------------- words of a name


def words(text: str) -> list[str]:
    return _WORD.findall(text)


def any_order_note(text: str) -> str:
    return f"Nothing has '{text.strip()}' as written, so these have all of its words, in any order."


def text_filter(
    conn: sqlite3.Connection, text: str | None, scope: str, params: tuple = (), columns: tuple[str, ...] = ("name",)
) -> tuple[str, list[str], str]:
    """`(sql, params, note)` for a list tool's text filter: a fragment to
    append to a WHERE clause. It keeps what has `text` in one of `columns`. If
    nothing in `scope` (a table and condition) has, it keeps what has all of its
    words, as "Minor Healing Potion" is stored as "Healing Potion (Minor)", and
    `note` says so."""
    if not text:
        return "", [], ""

    def having(parts: list[str]) -> tuple[str, list[str]]:
        one = "(" + " OR ".join(f"{column} LIKE ?" for column in columns) + ")"
        return "".join(f" AND {one}" for _ in parts), [f"%{part}%" for part in parts for _ in columns]

    def found(condition: tuple[str, list[str]]) -> bool:
        sql, values = condition
        return conn.execute(f"SELECT 1 FROM {scope}{sql} LIMIT 1", (*params, *values)).fetchone() is not None

    phrase = having([text])
    if len(parts := words(text)) > 1 and not found(phrase) and found(any_order := having(parts)):
        return *any_order, any_order_note(text)
    return *phrase, ""
