"""The elemental spell list, which an elementalist chooses spells from instead
of the arcane or primal one (#162).

"Replace your spell list with the elemental spell list. Your actual magical
tradition is unchanged" (Elemental Magic, Rage of Elements pg. 58, AoN
Archetypes.aspx?ID=207). Which spells are on it depends on the elementalist's
philosophy: "Your personal list also contains any spell that shares one or more
traits with those in your elemental philosophy, and doesn't have any traits that
aren't in your elemental philosophy". Those come from the spells' traits, and
`UNIVERSAL` has the rest.

A character document records the philosophy as an `other` choice at 1st level
that picks `elemental-magic`, with `elemental-cycle` or `inner-sea-elementalism`
as its `parameter`. While it isn't recorded, a spell that only one of them has is
neither on the list nor off it.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping, NamedTuple

from . import casting

FEATURE = "elemental-magic"
ELEMENTS = frozenset({"air", "earth", "fire", "metal", "water", "wood"})
PHILOSOPHIES = {
    "elemental-cycle": frozenset({"earth", "fire", "metal", "water", "wood"}),
    "inner-sea-elementalism": frozenset({"air", "earth", "fire", "water"}),
}

#: "Every elementalist has the spells from the universal elemental spells list",
#: which no text in the rules data has: the spells that Archives of Nethys has
#: under "Universal" on SpellLists.aspx?Tradition=5. That has those of Rage of
#: Elements and earlier books, some under the name from before the Remaster
#: (Dimensional Lock is Planar Seal). A later printing of the same spell stays.
UNIVERSAL = frozenset("""
    banishment breadcrumbs darkvision detect-magic dispel-magic element-embodied elemental-absorption
    elemental-breath elemental-counter elemental-form elemental-gift elemental-sense elemental-zone
    energy-aegis environmental-endurance faerie-fire fly gate indestructibility interplanar-teleport levitate
    light mending message mystic-armor nullify peaceful-rest pet-cache planar-seal prestidigitation read-aura
    remake resist-energy revealing-light runic-weapon safe-passage shield sigil summon-elemental
    summon-elemental-herald summon-giant telekinetic-hand teleport temporary-glyph truesight unfettered-pack
    ventriloquism
""".split())

#: Printed with the four elements of the Inner Sea, and so on that list. The
#: Remaster (Impossible Magic) added metal and wood, which by the rule on traits
#: would leave it on none at all.
_ON_LIST_OF = {"elemental-confluence": "inner-sea-elementalism"}


class ElementalList(NamedTuple):
    #: The tradition whose list it takes the place of. None for a class that
    #: leaves it open, of a character with no spells on record.
    tradition: str | None
    #: The philosophies that the character may have, by slug: one if recorded.
    philosophies: tuple[str, ...]
    #: With Expanded Elemental Magic: "Add to your elemental philosophy any of
    #: the following elements it doesn't already include".
    expanded: bool = False
    #: Has a school of one element, whose "curriculum spells can be any spells
    #: that you have access to and that have your chosen element's trait".
    school: bool = False

    def replaces(self, tradition: str) -> bool:
        return tradition == self.tradition or self.tradition is None and tradition in ("arcane", "primal")

    def with_it(self, spell: Mapping[str, Any]) -> tuple[str, ...]:
        """Those of `philosophies` that have a spell (an `entries` row) on the
        list. Focus spells and rituals are on nobody's."""
        if not (json.loads(spell["raw_json"])["system"].get("traits") or {}).get("traditions"):
            return ()
        if spell["slug"] in UNIVERSAL:
            return self.philosophies
        own = ELEMENTS & set(json.loads(spell["traits"] or "[]"))
        return tuple(
            p for p in self.philosophies
            if own and own <= (ELEMENTS if self.expanded else PHILOSOPHIES[p]) or _ON_LIST_OF.get(spell["slug"]) == p
        )

    def in_curriculum(self, spell: Mapping[str, Any]) -> bool:
        """Whether it can be a curriculum spell though the list doesn't have it."""
        return self.school and not ELEMENTS.isdisjoint(json.loads(spell["traits"] or "[]"))


def of(conn: sqlite3.Connection, character: Mapping[str, Any], held: Any) -> ElementalList | None:
    """The list of an elementalist, or None for any other character. `held` are
    their `passive_traits.recorded_entries`."""
    if not held.archetype or held.archetype.slug != FEATURE:
        return None
    tradition = casting.class_statement(conn, str(character.get("class") or "").lower())[0]
    if not tradition:
        # The class's own spells come first, and an archetype's after them.
        tradition = next(
            (str(c.get("magicTradition") or "").lower() or None for c in character.get("spellCasters") or []
             if isinstance(c, dict) and not casting.is_innate(c)), None,
        )
    slugs = {entry["slug"] for entry in held.held.values()}
    return ElementalList(
        tradition, _philosophies(character, held), "expanded-elemental-magic" in slugs, "elemental-school" in slugs
    )


def _philosophies(character: Mapping[str, Any], held: Any) -> tuple[str, ...]:
    """The one on record: in a document's choice, or by name among the feats
    and features of an export, as in "Elemental Magic (Elemental Cycle)"."""
    named = {str(text) for text in held.made.get(FEATURE, ())}
    named |= {str(text) for text in character.get("specials") or []}
    named |= {atom.removeprefix(f"{FEATURE}:") for atom in held.atoms if atom.startswith(f"{FEATURE}:")}
    slugs = {text.strip().lower().replace(" ", "-") for text in named}
    return tuple(p for p in PHILOSOPHIES if p in slugs) or tuple(PHILOSOPHIES)


def undecided(character: Mapping[str, Any], held: Any) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """That the philosophy isn't recorded, in the two forms of
    `entry_choices.undecided`."""
    if not held.archetype or held.archetype.slug != FEATURE or len(_philosophies(character, held)) == 1:
        return [], []
    options = list(PHILOSOPHIES)
    reason = (
        f"{held.archetype.name} has you choose an elemental philosophy, which decides the spells on your list, but "
        f"which one isn't recorded. Record it at level 1 as a choice with the slot 'other', the pick {FEATURE!r} and "
        f"one of {', '.join(options)} as its `parameter`."
    )
    return (
        [{"code": "entry_choice", "path": "/plan", "message": reason}],
        [{"source": held.archetype.name, "pick": FEATURE, "level": 1, "options": options, "reason": reason}],
    )
