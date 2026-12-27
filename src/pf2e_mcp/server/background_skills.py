"""Corrections to a background's trained Lore skills.

`background_boosts.trained_skills` comes from the upstream Foundry background
item's `system.trainedSkills`. The database mirrors it verbatim, so a Lore the
item leaves out of that field, though its own description grants it, is put
right here, where the field is read. tests/test_background_lores.py checks every
background's Lores against its description, so a new omission fails there.

A background whose Lore is the player's to choose has an empty `lore` upstream.
`lore_choices` reads that choice from the description, the way a feat's is
read, and `apply` adds it as a description where it is given the background's.
Ten others name a Lore and let the player take another: `replaceable`.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from . import feat_skill_grants, pf2e_math as m

# Backgrounds whose `lore` upstream is empty or blank -> what the description
# grants. Each was checked against its Archives of Nethys page
# (Backgrounds.aspx?ID=...). Used only while upstream names nothing itself.
MISSING_LORES: dict[str, list[str]] = {
    # ID=364: "are trained in the Academia Lore skill"
    "bookish-providence": ["Academia Lore"],
    # ID=339: "You're trained in the Politics Lore skill."
    "brevic-outcast": ["Politics Lore"],
    # ID=697. The player names the settlement, so this is a description, not a
    # skill name: every reader tells the two apart by a name ending in "Lore".
    "overburn-emissary": ["Lore skill related to a specific settlement in the Darklands"],
}

#: How many of the listed Lores a background trains, if not one.
_SEVERAL = {"concordance-researcher": 4}  # "You're trained in four of the following"

#: Whose choice of one Lore is worded like no other's: "the Performance skill, a
#: Lore skill of your choice, and [...]", "You gain a Lore skill related to your deity".
_ONE_LORE = frozenset({"post-guard-of-all-trades", "raised-by-belief"})

#: "At 3rd level, 7th level, and 15th level, you receive skill increases, which
#: you can apply only to these Lore skills." One each, for two Lores.
RISING = {"reborn-soul": (3, 7, 15)}

_CHOICE = "Lore skill of your choice"


@dataclass(frozen=True)
class LoreChoice:
    """One Lore a background leaves to the player: any, or one of `options`."""

    options: tuple[str, ...] | None = None

    def describe(self) -> str:
        """As an entry of `trained_skills["lore"]`. Every reader tells a choice
        from a grant by a name ending in "Lore"."""
        return f"{_CHOICE} ({', '.join(self.options)})" if self.options else _CHOICE


def lore_choices(background_slug: str, description: str | None) -> list[LoreChoice]:
    """The Lores a background's description leaves to the player."""
    if description and background_slug in _ONE_LORE:
        return [LoreChoice()]
    read = [
        lore for lore in feat_skill_grants.parse(description or "")["lores"]
        if lore["steps"] == feat_skill_grants.TRAINED
    ]
    named = [lore["options"][0] for lore in read if lore["kind"] == "fixed"]
    if len(named) > 1:
        # One per lineage, which the player chooses (Brevic Noble).
        return [LoreChoice(tuple(named))]
    return [
        LoreChoice(tuple(lore["options"]) if lore["options"] else None)
        for lore in read if lore["kind"] != "fixed" for _ in range(_SEVERAL.get(background_slug, 1))
    ]


def replaceable(lore: str, description: str | None) -> bool:
    """Whether the player may take another Lore than the one a background
    names: "the Academia Lore skill or a Lore skill associated with your school"."""
    text = feat_skill_grants.clean(description or "")
    return bool(re.search(rf"\b{re.escape(lore)}(?: skill)?,? \(?or an?(?:other)?\b[^.]*\bLore\b", text))


def apply(background_slug: str, trained: dict[str, Any] | None, description: str | None = None) -> dict[str, Any]:
    """One background's `trained_skills` with its `lore` corrected: no blank
    entries, printed spellings, and any Lore in `MISSING_LORES` restored. With
    the background's `description`, also a Lore that it leaves to the player.
    Returns a new dict; the input is left alone."""
    result = {"fixed": [], **(trained or {})}
    lores = [m.correct_lore_spelling(lore) for lore in result.get("lore") or [] if lore and lore.strip()]
    slug = (background_slug or "").strip().lower()
    result["lore"] = lores or list(MISSING_LORES.get(slug, [])) or [
        choice.describe() for choice in lore_choices(slug, description)
    ]
    return result


def picks(conn: sqlite3.Connection, background_slug: str, trained: dict[str, Any]) -> int:
    """How many trained skills a background leaves to the player, beyond the
    `fixed` and `lore` ones in `trained`: one per ChoiceSet offering skills, or
    as many as the text does where that has more (Streetfood Vendor).

    A background's other ChoiceSets pick a feat (The Hunted), a weapon
    (Student of Archery) or a story detail, and train nothing."""
    rows = conn.execute(
        "SELECT cs.choices FROM item_choice_sets cs JOIN entries e ON e.id = cs.entry_id "
        "WHERE e.pack = 'backgrounds' AND e.slug = ?",
        (background_slug,),
    ).fetchall()
    found = 0
    for row in rows:
        values = [o.get("value") for o in json.loads(row["choices"])]
        # Some pair the skill with the feat it brings: {"skill": ..., "feat": ...}
        skills = [v.get("skill") or v.get("slug") if isinstance(v, dict) else v for v in values]
        found += bool(skills) and all(s in m.KNOWN_SKILLS for s in skills)
    parsed = feat_skill_grants.parse(description(conn, background_slug))
    named = [g for g in parsed["grants"] if g["kind"] == "fixed"]
    if len(named) > 1 and not trained.get("fixed"):
        return 1  # one per lineage, which the player chooses (Brevic Noble)
    return max(found, len(parsed["grants"]) - len(named) + parsed["unresolved"])


def description(conn: sqlite3.Connection, background_slug: str) -> str:
    row = conn.execute(
        "SELECT description FROM entries WHERE pack = 'backgrounds' AND slug = ?", (background_slug,)
    ).fetchone()
    return (row and row["description"]) or ""


def deity_skills(conn: sqlite3.Connection, deity: str) -> list[str]:
    """A deity's divine skill, or the several it has to choose from."""
    row = conn.execute("SELECT raw_json FROM entries WHERE pack = 'deities' AND slug = ?", (deity,)).fetchone()
    return list(json.loads(row["raw_json"])["system"].get("skill") or []) if row else []
