"""The attribute bonus of an invested apex item (#63).

"When you Invest an Item that has the apex trait, it improves one of your
attributes, either increasing the attribute's modifier by 1 or to a total of
+4, whichever would give you a higher value", and "you can benefit from only
one apex item at a time" (GM Core pg. 270, AoN Rules.aspx?ID=3208). Of several,
the first one invested counts, so here it is the first one listed.

Upstream states the attribute in `system.apex.attribute` for every apex item.
Two kinds leave it to the player, and there that field is only a default: the
heroic artifacts, known by a rule element that adds to it, and `CHOICES`. For
those the character file says which, in the item's `apexAttribute`.

The bonus also needs the item not to have been invested in the last 24 hours,
which no character file records.

Replay adds the bonus after all the boosts, since it lasts only as long as the
investiture: a boost still builds on the attribute without it. A Pathbuilder
export's scores include it already, so nothing here is added to those.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable

from . import character as ch
from . import pf2e_math as m

#: "Choose either Charisma or Wisdom" is in the text alone.
CHOICES = {"viridian-crown": ("wis", "cha")}

#: How a heroic artifact adds the rest of "increase that attribute modifier by
#: 2 or increase it to +5" (AoN Rules.aspx?ID=3419) to an apex item's own bonus.
_HEROIC_PATH = "system.abilities.{item|system.apex.attribute}.mod"

NAMES = {short: name.capitalize() for name, short in m.ABILITY_KEYS.items()}


@dataclass(frozen=True)
class Apex:
    """An apex item: the attributes it can raise, and by how much."""

    slug: str
    name: str
    options: tuple[str, ...]
    increase: int = 1

    def raised(self, score: int) -> int:
        """The score with the bonus. +1 to a modifier is 2 points at any score,
        so half a step towards the next modifier stays half a step."""
        return max(score + 2 * self.increase, 16 + 2 * self.increase)


def _added(system: dict[str, Any]) -> int:
    """What a heroic artifact adds to an apex item's own bonus; 0 for any other item."""
    return sum(
        rule["value"] for rule in system.get("rules") or []
        if rule.get("key") == "ActiveEffectLike" and rule.get("path") == _HEROIC_PATH
        and rule.get("mode") == "add" and isinstance(rule.get("value"), int)
    )


def is_heroic(system: dict[str, Any]) -> bool:
    return _added(system) > 0


def read(slug: str, name: str, system: dict[str, Any]) -> Apex | None:
    """An equipment entry as an apex item, or None if it isn't one."""
    if "apex" not in ((system.get("traits") or {}).get("value") or []):
        return None
    if heroic := _added(system):
        # "When your character creates the artifact, choose one attribute modifier."
        return Apex(slug, name, tuple(ch.ATTRIBUTES), 1 + heroic)
    attribute = (system.get("apex") or {}).get("attribute")
    return Apex(slug, name, CHOICES.get(slug) or ((attribute,) if attribute in ch.ATTRIBUTES else ()))


def _entries(conn: sqlite3.Connection, field: str, values: Iterable[Any]) -> dict[str, tuple[str, str, Apex | None]]:
    """Equipment by lowercased slug or name: its name, type, and what it is as an apex item."""
    wanted = sorted({v for v in values if isinstance(v, str)})
    if not wanted:
        return {}
    rows = conn.execute(
        f"SELECT slug, name, type, raw_json FROM entries WHERE pack = 'equipment' "
        f"AND {field} COLLATE NOCASE IN ({','.join('?' * len(wanted))})",
        wanted,
    )
    return {
        row[field].lower(): (
            row["name"], row["type"], read(row["slug"], row["name"], json.loads(row["raw_json"])["system"])
        )
        for row in rows
    }


def carried(conn: sqlite3.Connection, items: list[dict[str, Any]]) -> list[tuple[dict[str, Any], Apex, bool]]:
    """The apex items among a character file's `gear.carried`, and whether each
    is invested. Armor is when worn, as for its other bonuses. An item with an
    `apexAttribute` and no apex trait was given it for the day (Divine Apex)."""
    found = []
    known = _entries(conn, "slug", (item.get("item") for item in items))
    for item in items:
        name, kind, apex = known.get(item.get("item") or "", (None, None, None))
        if name and not apex and item.get("apexAttribute"):
            apex = Apex(item["item"], name, tuple(ch.ATTRIBUTES))
        if apex:
            found.append((item, apex, bool(item.get("invested") or kind == "armor" and item.get("worn"))))
    return found


def _chosen(item: dict[str, Any], apex: Apex) -> str | None:
    if len(apex.options) == 1:
        return apex.options[0]
    return item.get("apexAttribute") if item.get("apexAttribute") in apex.options else None


def apply(
    conn: sqlite3.Connection, document: dict[str, Any], scores: dict[str, int]
) -> tuple[dict[str, int], dict[str, Any] | None, list[str]]:
    """`scores`, which the boosts alone give, with the invested apex item's
    bonus; what was applied, if anything; and notes for the player.

    Gear is recorded only as it is now, so like every other item bonus this
    applies whatever level is replayed."""
    invested = [
        (item, apex) for item, apex, active in carried(conn, (document.get("gear") or {}).get("carried") or [])
        if active
    ]
    if not invested:
        return scores, None, []
    item, apex = invested[0]
    notes = []
    if others := [other.name for _, other in invested[1:]]:
        notes.append(
            f"More than one apex item is invested, and only one raises an attribute (GM Core pg. 270). "
            f"{apex.name} is counted, as the first one listed; {', '.join(others)} "
            f"{'is' if len(others) == 1 else 'are'} not."
        )
    attribute = _chosen(item, apex)
    if attribute is None:
        options = ", ".join(apex.options)
        notes.append(
            f"{apex.name} raises an attribute of the player's choice, which isn't recorded, so no bonus is "
            f"counted. Set the item's apexAttribute to one of: {options}." if options else
            f"The rules data doesn't say which attribute {apex.name} raises, so no bonus is counted."
        )
        return scores, None, notes
    if item.get("apexAttribute") not in (None, attribute):
        notes.append(f"{apex.name} raises {NAMES[attribute]}; its apexAttribute says otherwise and is not used.")

    before, after = scores[attribute], apex.raised(scores[attribute])
    applied = {
        "item": apex.name,
        "slug": apex.slug,
        "attribute": attribute,
        "modifier_from_boosts": m.ability_mod(before),
        "modifier": m.ability_mod(after),
        "score_from_boosts": before,
    }
    if attribute == "int":
        notes += _intelligence_note(document.get("plan") or [], applied)
    return {**scores, attribute: after}, applied, notes


def _intelligence_note(plan: list[dict[str, Any]], applied: dict[str, Any]) -> list[str]:
    """"Increasing your Intelligence lets you become trained in an additional
    skill and learn a new language" (GM Core pg. 270). Both are the player's to
    choose, "the first time you invest" the item (Crown of Intellect), so they
    are recorded in the plan like any other choice and never filled in here."""
    due = applied["modifier"] - applied["modifier_from_boosts"]
    left = []
    for slot, what in (("skillTraining", "skill"), ("language", "language")):
        recorded = sum(
            len(choice["pick"]) if isinstance(choice.get("pick"), list) else 1
            for entry in plan for choice in entry.get("choices") or []
            if choice.get("slot") == slot and choice.get("grantedBy") == applied["slug"]
        )
        if recorded < due:
            left.append(f"{due - recorded} {what}{'s' if due - recorded > 1 else ''} ({slot})")
    if not left:
        return []
    return [
        f"{applied['item']} raises Intelligence from {applied['modifier_from_boosts']:+d} to "
        f"{applied['modifier']:+d}, which also gives a trained skill and a language of the player's choice for "
        f"each +1, the same ones every time it is invested (GM Core pg. 270). Not recorded: {' and '.join(left)}. "
        f"Add them as choices at the level it was first invested, with grantedBy {applied['slug']!r}."
    ]


def explains(conn: sqlite3.Connection, build: dict[str, Any], attribute: str, boosts: int, stated: int) -> bool:
    """Whether an apex item in a Pathbuilder-shaped build accounts for a score
    above what its boosts give. Such a build has no place to say that a weapon
    is invested."""
    names = [row[0] for row in build.get("equipment") or [] if isinstance(row, (list, tuple)) and "Invested" in row]
    names += [row["name"] for row in build.get("equipment") or [] if isinstance(row, dict) and row.get("invested")]
    names += [item.get("name") for item in build.get("armor") or [] if item.get("worn")]
    names += [item.get("name") for item in build.get("weapons") or []]
    return any(
        apex and attribute in apex.options and apex.raised(boosts) == stated
        for _, _, apex in _entries(conn, "name", names).values()
    )
