"""Feats a character has without having picked them, from a class feature, a
subclass option, a background or another granted feat: a battledancer's
Fascinating Performance, a cloistered cleric's Domain Initiate, a guardian's
Diehard, a farmhand's Assurance.

Read from the `GrantItem` rule elements of the entries the character holds,
under the same conditions as everything else they grant (`passive_traits`).
Replay itself lists what a heritage gives, and the feats a background's own
item list names; most backgrounds have theirs only there.

Not every such rule element is a feat the character simply has:

- A class archetype's dedication: "You must select Avenger Dedication as your
  2nd-level class feat". That is a pick, and spends the slot.
- An option gained through a feat. "You gain a 1st-level feat that lists that
  order as a prerequisite" (Order Explorer; Multifarious Muse alike) leaves the
  feat to the player, and "you don't gain the starting feat" (Bard Dedication)
  gives none.
- Deadly Simplicity, which depends on the deity's favored weapon.
- A feat of the player's choice. No entry says which it is.

tests/test_awarded_feats.py compares the result for every subclass option with
the feats its text says it gives.
"""

from __future__ import annotations

import json
from typing import Any, NamedTuple

from . import passive_traits

DEADLY_SIMPLICITY = "deadly-simplicity"

#: Feats that only the text of an entry gives, by entry slug: (feat slug, level).
TEXT_ONLY: dict[str, tuple[tuple[str, int], ...]] = {
    # "If your deity's favored weapon is a simple weapon or an unarmed attack,
    # you gain the Deadly Simplicity cleric feat."
    "battle-creed": ((DEADLY_SIMPLICITY, 1),),
    # "You gain Advanced School Spell as a bonus feat at 8th level"
    "runelord": (("advanced-school-spell", 8),),
}
#: "...a simple weapon or unarmed attack with a damage die smaller than d6"
_SMALL_DIE_ONLY = frozenset({"vindicator"})


class Award(NamedTuple):
    name: str
    level: int
    source: str
    repeatable: bool


def _simple_favored_weapon(held: passive_traits._Entries, deity: Any, small_die: bool) -> bool | None:
    """Whether the deity's favored weapon is a simple weapon or an unarmed
    attack, with a die under d6 if `small_die`. None if the record or the
    rules data doesn't say."""
    from .build_tools import _UNARMED_FAVORED_WEAPONS  # which itself uses this module

    row = held.conn.execute(
        "SELECT raw_json FROM entries WHERE pack = 'deities' AND name = ? COLLATE NOCASE", (str(deity or ""),)
    ).fetchone()
    if row is None:
        return None
    found: list[bool | None] = []
    for slug in json.loads(row["raw_json"])["system"].get("weapons") or []:
        weapon = held.conn.execute(
            "SELECT raw_json FROM entries WHERE pack = 'equipment' AND type = 'weapon' AND slug = ?", (slug,)
        ).fetchone()
        if weapon:
            system = json.loads(weapon["raw_json"])["system"]
            small = (system.get("damage") or {}).get("die") == "d4"
            found.append(system.get("category") in ("simple", "unarmed") and (small or not small_die))
        elif slug in _UNARMED_FAVORED_WEAPONS:
            # Only a fist's die is certain (d4); a claw's or jaws' varies.
            found.append(True if slug == "fist" or not small_die else None)
        else:
            found.append(None)
    return True if True in found else None if None in found else False


def _from_feats(
    held: passive_traits._Entries, features: list[dict[str, Any]], option_levels: dict[str, int]
) -> set[str]:
    """The ids of the options held that no class feature had the character
    choose, only a feat."""
    found = set()
    for asked_by, options in held._choices().values():
        asked_at = {f["level"] for f in features if str(f["name"]).lower() in asked_by}
        found |= {
            o["id"] for o in options if o["id"] in held.held and option_levels.get(o["slug"], 1) not in asked_at
        }
    return found


def derive(
    held: passive_traits._Entries,
    record: dict[str, Any],
    features: list[dict[str, Any]],
    option_levels: dict[str, int],
) -> tuple[list[Award], list[str]]:
    """The feats awarded by `record["level"]`, in the order gained, and notes
    on what the record leaves open. `features` are the class's automatic ones,
    as `{level, name, entry_id}`, and `option_levels` says when each subclass
    option was gained, by slug."""
    from .build_tools import _max_takes  # which itself uses this module

    gained = {f["entry_id"]: f["level"] for f in features}
    by_name = {e["name"]: e["id"] for e in held.held.values() if e["pack"] == "feats"}
    for name, _, _, level, *_ in record["feats"]:
        if id_ := by_name.get(name) or by_name.get(passive_traits.strip_trailing_parenthetical(name)):
            gained.setdefault(id_, level)
    listed = {str(f["name"]).lower() for f in features}
    from_feats = _from_feats(held, features, option_levels)
    found: dict[str, Award] = {}
    notes: list[str] = []

    def awarded(feat: dict[str, Any], giver: dict[str, Any], level: int) -> bool:
        """Whether the character has the feat for it, which is then `found`."""
        # The class feature Shield Block gives the feat of that name.
        if level > record["level"] or feat["name"].lower() in listed or "dedication" in _traits(feat):
            return False
        if feat["slug"] == DEADLY_SIMPLICITY:
            fits = _simple_favored_weapon(held, record.get("deity"), giver["slug"] in _SMALL_DIE_ONLY)
            if fits is None:
                notes.append(
                    f"{giver['name']} gives {feat['name']} if the deity's favored weapon is simple or unarmed, "
                    f"which can't be told from the record."
                )
            if not fits:
                return False
        found[feat["id"]] = Award(feat["name"], level, giver["name"], _max_takes(held.conn, feat["id"]) != 1)
        return True

    # From what the record names, follow what each entry grants.
    reached = {
        id_: gained.get(id_, option_levels.get(entry["slug"], 1)) for id_, entry in held.held.items()
        if id_ not in from_feats and (id_ in gained or id_ not in held.granted_ids)
    }
    queue = list(reached)
    while queue:
        giver = held.held[queue.pop(0)]
        # Replay lists what a heritage gives, a cataphract's by class.
        if giver["pack"] == "heritages":
            continue
        for entry, at in _grants(held, giver):
            id_, level = entry["id"], max(at, reached[giver["id"]])
            if id_ in from_feats:
                continue
            if entry["pack"] == "feats":
                # Also one that the plan picks, for a note on that pick.
                if id_ in found and found[id_].level <= level or not awarded(entry, giver, level):
                    continue
            if reached.get(id_, level + 1) <= level:
                continue
            reached[id_] = level
            if id_ in held.held:
                queue.append(id_)
    return sorted(found.values(), key=lambda a: (a.level, a.name)), notes


def _grants(held: passive_traits._Entries, giver: dict[str, Any]) -> list[tuple[dict[str, Any], int]]:
    """(entry, level) of each feature and feat an entry gives."""
    found = [
        (held.held.get(str(rule.get("uuid")).rpartition(".")[2]), _from_level(rule))
        for rule in held.rules("GrantItem", giver)
    ]
    found += [
        (held.held.get(str(item.get("uuid")).rpartition(".")[2]), item.get("level") or 1)
        for item in (giver["system"].get("items") or {}).values()
    ]
    if giver["pack"] == "class-features":
        found += [
            (feat, at) for slug, at in TEXT_ONLY.get(giver["slug"], ())
            for feat in held._load("pack = 'feats' AND slug = ?", (slug,))
        ]
    return [(entry, at) for entry, at in found if entry]


def _traits(entry: dict[str, Any]) -> list[str]:
    return (entry["system"].get("traits") or {}).get("value") or []


def _from_level(rule: dict[str, Any]) -> int:
    """The level a rule element's predicate asks for: `{"gte": ["self:level", 2]}`."""
    return max(
        (
            p["gte"][1] for p in rule.get("predicate") or []
            if isinstance(p, dict) and "gte" in p and p["gte"][0] == "self:level" and isinstance(p["gte"][1], int)
        ),
        default=1,
    )
