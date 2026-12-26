"""Every class DC a character has: their class's, and one for each other class
an archetype makes them trained in ("You become trained in fighter class DC",
Fighter Dedication).

"This DC equals 10 plus their proficiency bonus for their class DC [...] plus
the modifier for the class's key attribute modifier" (Player Core pg. 27, AoN
Rules.aspx?ID=2051): the key attribute of the class the DC belongs to, not the
character's own.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import pf2e_math as m

_ATTRIBUTE_NAMES = {short: name.capitalize() for name, short in m.ABILITY_KEYS.items()}


def derive(conn: sqlite3.Connection, character: dict[str, Any], held: Any) -> list[dict[str, Any]]:
    """`class`, `ability`, `rank` and `dc` of each class DC, the class's own
    first. `held` is the character's `passive_traits.recorded_entries`.

    A rank in another class's DC is under that class's slug in the
    `proficiencies` of a replayed character. Pathbuilder's own exports have no
    such key, so the recorded feats are read too."""
    abilities = m.default_character_abilities(character)
    proficiencies = character.get("proficiencies") or {}
    level = m.proficiency_level(character)

    def dc(ability: str, rank: int) -> int:
        return 10 + m.total_bonus(abilities.get(ability, 10), rank, level)

    key, rank = character.get("keyability") or "str", proficiencies.get("classDC") or 0
    found = [{"class": character.get("class") or "", "ability": key, "rank": rank, "dc": dc(key, rank)}]

    granted: dict[str, int] = {}
    feats = [id_ for id_, entry in held.held.items() if entry["pack"] == "feats"]
    for row in conn.execute(
        f"SELECT key, rank FROM item_proficiency_grants WHERE entry_id IN ({','.join('?' for _ in feats)})", feats
    ):
        granted[row["key"]] = max(granted.get(row["key"], 0), row["rank"] * 2)
    own = str(character.get("class") or "").lower()
    for row in conn.execute(
        "SELECT e.slug, e.name, c.key_ability FROM entries e JOIN class_progression c ON c.class_slug = e.slug "
        "WHERE e.pack = 'classes' ORDER BY e.name"
    ):
        rank = max(proficiencies.get(row["slug"]) or 0, granted.get(row["slug"], 0))
        if not rank or own in (row["slug"], row["name"].lower()):
            continue
        options = json.loads(row["key_ability"] or "[]") or [key]
        # "Fighter Dedication (Strength)", where the record says which.
        prefix = f"{row['slug']}-dedication:"
        picks = {word for atom in held.atoms if atom.startswith(prefix) for word in atom[len(prefix):].split("-")}
        chosen = [a for a in options if picks & {a, _ATTRIBUTE_NAMES[a].lower()}]
        modifiers = {a: m.ability_mod(abilities.get(a, 10)) for a in chosen or options}
        ability = max(modifiers, key=lambda a: (modifiers[a], a == key))
        entry = {"class": row["name"], "ability": ability, "rank": rank, "dc": dc(ability, rank)}
        if len(set(modifiers.values())) > 1:
            names = " or ".join(_ATTRIBUTE_NAMES[a] for a in options)
            entry["note"] = (
                f"The key attribute of a {row['name'].lower()} is {names}, and the rules don't say which one an "
                f"archetype's class DC uses. This is the higher, {_ATTRIBUTE_NAMES[ability]}."
            )
        found.append(entry)
    return found
