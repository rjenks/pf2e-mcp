"""Prerequisites of a feat the character already has.

Prerequisites are what "you must have before you can access this rule element"
(Core Rulebook pg. 18, AoN Rules.aspx?ID=65), and what counts for a feat is
whether you met them "at the time you took" it (Player Core pg. 440,
Rules.aspx?ID=2447). So what the feat itself gives doesn't count, for or
against. Sea Legs gives the swim Speed its taker must not have, Enlarged
Chassis makes a Medium character Large, and a dedication that makes you an
expert in Society is no way to be trained in it. What it gives still counts
for every other feat.

`status` therefore judges such a feat against the character without it. Most
feats give nothing that a prerequisite of theirs asks for, and that costs too
much to work out for each, so `_affects_itself` picks out those that might.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable

from . import class_archetypes, feat_skill_grants, passive_traits
from . import pf2e_math as m

#: Kinds of prerequisite that no feat's own effect can decide.
_UNAFFECTED = {
    "ability_score", "character_level", "deity", "divine_font", "alignment", "sanctification", "heritage_except",
    "class_hp_threshold", "casts_ritual", "unresolved",
}
_PROFICIENCY = {"skill_rank", "skill_rank_any"}
_NAMES = {"named_reference", "compound_named"}
#: Named like a feat or feature, but met by whatever gives one.
_NAMED_TRAITS = {*m.VISION_NAME_ALIASES, "familiar", "animal companion", "pet"}


def status(
    conn: sqlite3.Connection,
    character: dict[str, Any],
    entry_id: str,
    prereq_rows: list[Any],
    derived: dict[str, Any],
    document: Any = None,
) -> tuple[str, list[dict[str, Any]]]:
    """`m.evaluate_prerequisites` for a feat that `character` may have,
    leaving out what it gives. `derived` is `build_tools._build_derived` of
    the character. `document` is the character document it was replayed from,
    if any: without it a proficiency rank doesn't say where it came from, and
    counts even if the feat gave it."""
    from . import build_tools, character_replay  # which use this module

    found = m.evaluate_prerequisites(character, prereq_rows, derived)
    if not prereq_rows:
        return found
    row = conn.execute("SELECT name, slug, description, raw_json FROM entries WHERE id = ?", (entry_id,)).fetchone()
    if not m.has_feat(character, row["name"]) and row["name"].lower() not in derived["granted_feats"]:
        return found
    archetype = class_archetypes.recorded(conn, character)
    if archetype and archetype.dedication == row["name"]:
        # Its prerequisite is the archetype's class feature, if it has any, which
        # `recorded` knows of. A seneschal's is called "seneschal witch".
        return "eligible", [{**check, "satisfied": True} for check in found[1]]
    without, given = _without(conn, character, row)
    leaves = {leaf for r in prereq_rows if r["structured"] for leaf in _leaves(r["kind"], json.loads(r["structured"]))}
    proficiency = any(kind in _PROFICIENCY for kind, _ in leaves) and _gives_proficiency(conn, entry_id, row)
    if document is not None and proficiency:
        replayed = character_replay.at_level(_document_without(document, row["slug"]), character["level"], conn)
        without |= {key: replayed[key] for key in ("proficiencies", "lores")}
    elif not _affects_itself(row, leaves, without):
        return found
    derived = build_tools._build_derived(without, frozenset({entry_id}))
    # A feat that gives another can't need it first. The data has one that
    # says so, Snarecrafter Dedication, from before the Remaster: now its only
    # prerequisite is "trained in Crafting" (Player Core 2 pg. 216, AoN
    # Feats.aspx?ID=6414).
    derived["granted"] |= given
    return m.evaluate_prerequisites(without, prereq_rows, derived)


def _leaves(kind: str, structured: dict[str, Any]) -> Iterable[tuple[str, str]]:
    """(kind, name if it asks for one) of each single condition."""
    if kind == "override":
        kind = structured.get("kind") or kind
    if parts := structured.get("parts"):
        for part in parts:
            yield from _leaves(part["kind"], part["structured"] or {})
    elif kind in _NAMES:
        for name in structured.get("any_of") or [structured.get("name")]:
            yield kind, str(name)
    else:
        yield kind, ""


def _affects_itself(row: Any, leaves: set[tuple[str, str]], without: dict[str, Any]) -> bool:
    """Whether what the feat gives could decide one of its prerequisites other
    than a proficiency. A name that the rest of the record has settles that one."""
    named = {name for kind, name in leaves if kind in _NAMES}
    if any(kind not in _NAMES | _PROFICIENCY | _UNAFFECTED for kind, _ in leaves):
        return True
    if any(name.lower() in _NAMED_TRAITS for name in named):
        return True
    open_ = {n for n in named if not m.has_feat(without, n) and not m.has_feature(without, n)}
    # "Counterspell" stands for any feat of that name, Clever Counterspell too.
    return row["name"] in open_ or bool(open_) and _gives_something_named(row)


def _gives_something_named(row: Any) -> bool:
    rules = (json.loads(row["raw_json"]).get("system") or {}).get("rules") or []
    return any(r.get("key") in ("GrantItem", "ChoiceSet") for r in rules) or bool(
        passive_traits._GRANT_TEXT.search(passive_traits._plain_text(row["description"]))
    )


def _gives_proficiency(conn: sqlite3.Connection, entry_id: str, row: Any) -> bool:
    if conn.execute("SELECT 1 FROM item_proficiency_grants WHERE entry_id = ? LIMIT 1", (entry_id,)).fetchone():
        return True
    return any(feat_skill_grants.parse(row["description"] or "", row["slug"] or "").values())


def _without(conn: sqlite3.Connection, character: dict[str, Any], row: Any) -> tuple[dict[str, Any], set[str]]:
    """The character without the feat's rows and those of the feats it gives,
    which replay marks as awarded and Pathbuilder as its children; and the
    lowercased names of what it gives."""
    def named(feat: Any) -> bool:
        name = str(feat[0]).strip()
        return row["name"].lower() in (name.lower(), (m.strip_trailing_parenthetical(name) or "").lower())

    feats = [f for f in character.get("feats") or [] if f and f[0]]
    slots = {f[4] for f in feats if named(f) and len(f) > 5 and f[5] == "parentChoice"}
    rules = (json.loads(row["raw_json"]).get("system") or {}).get("rules") or []
    ids = [str(r.get("uuid")).rpartition(".")[2] for r in rules if r.get("key") == "GrantItem"]
    given = {
        r["name"] for r in conn.execute(f"SELECT name FROM entries WHERE id IN ({','.join('?' for _ in ids)})", ids)
    }

    def goes(feat: Any) -> bool:
        child = len(feat) > 6 and feat[5] == "childChoice" and feat[6] in slots
        return named(feat) or child or len(feat) > 2 and feat[2] == "Awarded Feat" and feat[0] in given

    return {**character, "feats": [f for f in feats if not goes(f)]}, {name.lower() for name in given}


def _document_without(document: Any, slug: str) -> dict[str, Any]:
    """The document without the choice of the feat and the picks it gave."""
    from . import character as ch

    def kept(choice: dict[str, Any]) -> Iterable[dict[str, Any]]:
        pick = choice.get("pick")
        if choice.get("grantedBy") == slug or pick == slug:
            return
        yield {**choice, "pick": [p for p in pick if p != slug]} if isinstance(pick, list) else choice

    document = ch.to_plain(document)
    return {**document, "plan": [
        {**entry, "choices": [c for choice in entry.get("choices") or [] for c in kept(choice)]}
        for entry in document.get("plan") or []
    ]}
