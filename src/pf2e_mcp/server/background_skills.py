"""Corrections to a background's trained Lore skills.

`background_boosts.trained_skills` comes from the upstream Foundry background
item's `system.trainedSkills`. The database mirrors it verbatim, so a Lore the
item leaves out of that field, though its own description grants it, is put
right here, where the field is read. tests/test_background_lores.py checks every
background's Lores against its description, so a new omission fails there.

A background whose Lore is the player's to choose normally has an empty `lore`
upstream; that is not corrected here.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import pf2e_math as m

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


def apply(background_slug: str, trained: dict[str, Any] | None) -> dict[str, Any]:
    """One background's `trained_skills` with its `lore` corrected: no blank
    entries, printed spellings, and any Lore in `MISSING_LORES` restored.
    Returns a new dict; the input is left alone."""
    result = {"fixed": [], **(trained or {})}
    lores = [m.correct_lore_spelling(lore) for lore in result.get("lore") or [] if lore and lore.strip()]
    result["lore"] = lores or list(MISSING_LORES.get((background_slug or "").strip().lower(), []))
    return result


def picks(conn: sqlite3.Connection, background_slug: str, trained: dict[str, Any]) -> int:
    """How many trained skills a background leaves to the player, beyond the
    `fixed` and `lore` ones in `trained`: one per ChoiceSet offering skills.

    A background's other ChoiceSets pick a feat (The Hunted), a weapon
    (Student of Archery) or a story detail, and train nothing. Where the
    background lists no trained skill at all, though, its choice is what
    decides them (Brevic Noble's lineage), and counts as one."""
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
    if rows and not found and not trained.get("fixed") and not trained.get("lore"):
        return 1
    return found
