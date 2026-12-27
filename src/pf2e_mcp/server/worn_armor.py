"""The armor a character wears, which can be their own body.

A few heritages and ancestry feats turn hide, scales or plating into a suit of
armor: "Your scales are medium armor in the plate armor group [...]. You can
never wear other armor or remove your scales. You can etch armor runes onto your
scales" (Titan Nagaji). In the rules data each gives an armor item with those
statistics. `find` returns that item for a character who has it, whether the
record lists it or not, and otherwise the armor the record marks as worn.

The record lists it only to hold its runes. Other armor marked worn doesn't
count then, and `Worn.conflicts` says so.

Scales that give an item bonus while the character is *un*armored (Scaly Hide)
are bonuses, not armor, and are in `statistic_bonuses`. tests/test_natural_armor.py
goes through the text of every entry for either kind.
"""

from __future__ import annotations

import functools
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import passive_traits
from . import pf2e_math as m

#: Heritages whose text gives armor that the rules data doesn't grant, and the
#: item for it, which ingestion adds from entries_supplement.json.
WITHOUT_GRANT = {"coral-athamaru": "coral-athamaru-plates"}

_SUPPLEMENT = Path(__file__).parents[1] / "ingestion" / "entries_supplement.json"


@dataclass
class Worn:
    """One suit of armor in use. `slug` is empty for one that isn't in the rules
    data, of which only the category is known."""

    name: str
    slug: str
    system: dict[str, Any]
    #: How the record lists it; empty if it doesn't.
    row: dict[str, Any] = field(default_factory=dict)
    #: The heritage or feat it is part of the character's body by.
    granted_by: str = ""
    #: Other armor the record marks as worn, which can't be, by its name there.
    set_aside: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)

    @property
    def category(self) -> str:
        return self.system.get("category") or "unarmored"

    @property
    def armored(self) -> bool:
        """Not in explorer's clothing: "it's not armor and uses your unarmored
        defense proficiency" (its own entry)."""
        return self.category != "unarmored"

    @property
    def potency(self) -> int:
        return max(m.recorded_rune(self.row, "armor-potency"), m.built_in_rune(self.system, "potency"))

    @property
    def resilient(self) -> int:
        return max(m.recorded_rune(self.row, "resilient"), m.built_in_rune(self.system, "resilient"))

    @property
    def runes(self) -> set[str]:
        """The slugs of its property runes, its own included."""
        return {m.rune_slug(r) for r in self.row.get("runes") or [] if r} | set(m.built_in_property_runes(self.system))

    @property
    def where_runes_go(self) -> str | None:
        """What to do about runes on armor that the record doesn't list."""
        if not self.granted_by or self.row:
            return None
        return (
            f"{self.name} counts as worn without being recorded, because {self.granted_by} gives it. To etch runes "
            f"on it, add the item {self.slug} to the gear as worn, with the runes."
        )


@functools.cache
def _supplement() -> dict[str, dict[str, Any]]:
    """For a database built before those items were added to it."""
    items = json.loads(_SUPPLEMENT.read_text(encoding="utf-8")).get("equipment") or []
    return {item["system"]["slug"]: item for item in items}


def _natural(conn: sqlite3.Connection, held: passive_traits._Entries) -> list[Worn]:
    """The armor that the character's heritage and feats make of their body."""
    ids = sorted(held.granted_ids)
    found = [
        (held.held[held.granted_by[row["id"]]], row["name"], row["slug"], json.loads(row["raw_json"])["system"])
        for row in conn.execute(
            f"SELECT id, name, slug, raw_json FROM entries WHERE id IN ({','.join('?' for _ in ids)}) "
            "AND +pack = 'equipment' AND type = 'armor' ORDER BY name", ids,
        )
    ]
    for entry in held.held.values():
        if slug := WITHOUT_GRANT.get(entry["slug"]):
            row = conn.execute(
                "SELECT name, raw_json FROM entries WHERE slug = ? AND pack = 'equipment'", (slug,)
            ).fetchone()
            item = {**json.loads(row["raw_json"]), "name": row["name"]} if row else _supplement()[slug]
            found.append((entry, item["name"], slug, item["system"]))
    return [
        Worn(name, slug, {**system, "acBonus": system["acBonus"] + _growth(held, giver)}, granted_by=giver["name"])
        for giver, name, slug, system in found
    ]


def _growth(held: passive_traits._Entries, giver: dict[str, Any]) -> int:
    """What the giver adds to the item's bonus by level: "If you are at least 5th
    level, the item bonus increases to +4 and at 10th level it increases to +5"
    (Reinforced Chassis, whose item has the +3 of 1st level)."""
    from . import statistic_bonuses  # which itself uses this module

    return sum(
        statistic_bonuses.amount(rule.get("value"), held.level) or 0
        for rule in held.rules("ItemAlteration", giver)
        if rule.get("property") == "ac-bonus" and rule.get("mode") == "add"
        and ".itemGrants." in str(rule.get("itemId"))
    )


def _recorded(conn: sqlite3.Connection, character: dict[str, Any]) -> list[Worn]:
    """Every suit of armor in the record. Pathbuilder has shields in the same
    list, which are passed over."""
    found = []
    for row in character.get("armor") or []:
        if not isinstance(row, dict) or not row.get("name"):
            continue
        entry = conn.execute(
            "SELECT name, slug, raw_json FROM entries WHERE pack = 'equipment' AND type = 'armor' "
            "AND name = ? COLLATE NOCASE", (row["name"],),
        ).fetchone()
        if entry:
            found.append(Worn(entry["name"], entry["slug"], json.loads(entry["raw_json"]).get("system") or {}, row))
        elif row.get("prof") in ("unarmored", "light", "medium", "heavy"):
            found.append(Worn(str(row["name"]), "", {"category": row["prof"]}, row))
    return found


def find(
    conn: sqlite3.Connection, character: dict[str, Any], held: passive_traits._Entries | None = None
) -> Worn | None:
    """The armor or clothing that a Pathbuilder-shaped character's AC is made
    with, or None."""
    held = held or passive_traits.recorded_entries(conn, character)
    recorded = _recorded(conn, character)
    marked = [armor for armor in recorded if armor.row.get("worn")]
    natural = _natural(conn, held)
    if not natural:
        return next((a for a in marked if a.slug), marked[0] if marked else None)
    for armor in natural:
        # It can't be taken off, so it counts whether it is marked worn or not.
        armor.row = next((a.row for a in recorded if a.slug == armor.slug), {})
    worn, *spare = sorted(natural, key=lambda a: -(a.system["acBonus"] + a.potency))
    if spare:
        worn.conflicts.append(
            f"{worn.granted_by} and {' and '.join(a.granted_by for a in spare)} each give armor that can't be removed "
            f"or worn with other armor. AC uses {worn.name}."
        )
    for armor in marked:
        if armor.slug in {a.slug for a in natural}:
            continue
        worn.set_aside.append(armor.row["name"])
        runes = bool(armor.potency or armor.resilient or armor.runes)
        if armor.armored:
            worn.conflicts.append(
                f"{armor.name} is marked worn, but {worn.granted_by} doesn't allow other armor: \"You can never wear "
                f"other armor\". AC uses {worn.name} and nothing of {armor.name}."
                + (f" Its runes count only if they are recorded on {worn.slug} instead." if runes else "")
            )
        elif runes:
            worn.conflicts.append(
                f"{armor.name} is marked worn, but {worn.granted_by} makes {worn.name} the character's armor. Only "
                f"runes recorded on {worn.slug} count, not those of {armor.name}."
            )
    return worn


def settled(character: dict[str, Any], worn: Worn | None) -> dict[str, Any]:
    """The character with their own natural armor marked worn, where the record
    lists it, and no other."""
    if not worn or not worn.granted_by:
        return character
    return {**character, "armor": [
        {**row, "worn": True} if row is worn.row
        else {**row, "worn": False} if isinstance(row, dict) and row.get("name") in worn.set_aside
        else row
        for row in character.get("armor") or []
    ]}
