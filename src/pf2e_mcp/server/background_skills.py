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
