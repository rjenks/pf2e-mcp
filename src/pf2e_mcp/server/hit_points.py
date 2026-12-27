"""Maximum Hit Points from sources other than the class and Constitution: feats
such as Toughness, worn items, and what replaces the ancestry's own.

These are read from the rule elements of the entries a character holds, on
every call. Upstream spells an increase as a `FlatModifier` on `hp`, in three
shapes: per level (`@actor.level`, Toughness), flat (`20`, Thick Hide Mask), or
per class feat of an archetype (`3 * @actor.flags.system.fighterDedicationCount`,
Fighter Resiliency). A different ancestry amount is an `ActiveEffectLike` on
`system.attributes.ancestryhp`.

What the record can't settle -- a condition, a choice it doesn't name -- isn't
counted, and is reported instead. So are the few items whose rules text changes
Hit Points with no rule element behind it. tests/test_hit_point_sources.py holds
both lists here against every entry in the database.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Callable, Iterable

from ..ingestion import choice_sets
from . import item_choices
from . import passive_traits

#: Upstream gates this one behind a toggle, to switch at the table, but it is
#: always on: "You permanently gain the effects of Enlarge, and your maximum
#: Hit Points increase by your level" (Tian Xia Character Guide).
ALWAYS_ON = frozenset({"strength-of-eight-legions"})

#: Items that change maximum Hit Points in their text only, and only in a state
#: a character's record doesn't show.
TEXT_ONLY_ITEMS = {
    "the-tangled-briar": "while invested it gives Toughness, or twice your level in Hit Points if you have that",
    "soulheart": "+1 inside Bastardhall, once it has been used up on a phantom",
    "soulheart-greater": "+2 inside Bastardhall, once it has been used up on a phantom",
    "soulheart-major": "+3 inside Bastardhall, once it has been used up on a phantom",
    "meloths-lifedrinker": "-6 or -12 while the sword is fused to you",
    "meloths-lifedrinker-level-7": "-6 or -12 while the sword is fused to you",
    "phoenix-cinder": "-2 or -4 per level, by stage, once used",
    "heartblood-ring": "-2 or -4 per level, by stage, once used",
    "rebirth-potion": "once drunk, the new ancestry's Hit Points replace your own",
}

_TERM = re.compile(r"(?:(-?\d+)\s*\*\s*)?@actor\.(level|flags\.system\.[\w.]+)")
_FEAT_COUNT = re.compile(r"(?:dedication|feat)count$", re.IGNORECASE)
_ANCESTRY_HP = "system.attributes.ancestryhp"
# Foundry's order for `ActiveEffectLike` modes where a rule sets no `priority`.
_PRIORITY = {"add": 20, "downgrade": 30, "upgrade": 40, "override": 50}


def hp_rules(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """An entry's rule elements that modify maximum Hit Points."""
    return [
        rule for rule in entry["system"].get("rules") or []
        if rule.get("key") == "FlatModifier" and "hp" in _listed(rule.get("selector"))
    ]


def _listed(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def amount(value: Any, archetype_feats: int | None) -> tuple[int, int] | None:
    """A rule's value as (Hit Points per level, flat Hit Points), or None for
    one that can't be worked out. `archetype_feats` is what a feat count in it
    stands for, None if unknown."""
    if isinstance(value, int):
        return 0, value
    term = _TERM.fullmatch(str(value).strip())
    if not term:
        return None
    times = int(term[1] or 1)
    if term[2] == "level":
        return times, 0
    if not _FEAT_COUNT.search(term[2]) or archetype_feats is None:
        return None
    return 0, times * archetype_feats


def _class_feats_beside(character: dict[str, Any], feat: str) -> int | None:
    """How many class feats the character has of the archetype `feat` is in:
    "3 additional Hit Points for each fighter archetype class feat you have"."""
    from . import build_tools  # which itself uses this module

    return next(
        (a["class_feats"] for a in build_tools._archetype_feats(character) if feat in a["feats"]), None
    )


def worn(conn: sqlite3.Connection, character: dict[str, Any]) -> Iterable[tuple[dict[str, Any], bool]]:
    """(entry, whether it is in use) for each different item carried. One with
    the invested trait has to be invested, as worn armor is taken to be, and one
    in a container isn't worn. `chosen` in the entry has what the record says was
    chosen in each of that item in use (see `item_choices`)."""
    states: dict[str, tuple[bool, bool]] = {}  # name -> (at hand, invested)
    rows: dict[str, list[tuple[bool, bool, list[str]]]] = {}

    def add(name: Any, at_hand: bool, invested: bool, item: Any = None) -> None:
        if name:
            key = str(name).lower()
            states[key] = max(states.get(key, (False, False)), (at_hand, invested))
            chosen = item_choices.recorded(item) if isinstance(item, dict) else []
            rows.setdefault(key, []).append((at_hand, invested, chosen))

    for item in character.get("equipment") or []:
        row = item
        if isinstance(row, dict):
            row = [row.get("name"), 1, row.get("container"), "Invested" if row.get("invested") else None]
        if row:
            flags = [f for f in row[2:] if f]
            add(row[0], all(f == "Invested" for f in flags), "Invested" in flags, item)
    for item in character.get("weapons") or []:
        if isinstance(item, dict):
            add(item.get("name"), not item.get("container"), bool(item.get("invested")), item)
    for item in character.get("armor") or []:
        if isinstance(item, dict):
            on = bool(item.get("worn")) and not item.get("container")
            add(item.get("name"), on, on, item)
    if not states:
        return
    marks = ",".join("?" for _ in states)
    for row in conn.execute(
        f"SELECT name, slug, type, raw_json FROM entries "
        f"WHERE pack = 'equipment' AND name COLLATE NOCASE IN ({marks})",
        list(states),
    ):
        entry = {**dict(row), "system": json.loads(row["raw_json"]).get("system") or {}}
        at_hand, invested = states.get(row["name"].lower(), (False, False))
        needs_investing = "invested" in ((entry["system"].get("traits") or {}).get("value") or [])
        entry["chosen"] = [
            chosen for at_hand_, invested_, chosen in rows.get(row["name"].lower(), [])
            if at_hand_ and (invested_ or not needs_investing)
        ]
        yield entry, at_hand and (invested or not needs_investing)


def unnamed_feats(
    held: passive_traits._Entries, character: dict[str, Any], where: str, matters: Callable[[dict[str, Any]], Any]
) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """(what gives a feat of the player's choice that the record doesn't name,
    the feats it could be that `matters` is true of). `where` narrows the feats
    to look at."""
    if not held.unnamed_feats:
        return []

    def facts(entry: dict[str, Any]) -> choice_sets.ItemFacts:
        return choice_sets.item_facts({"type": "feat", "name": entry["name"], "system": entry["system"]})

    def eligible(entry: dict[str, Any], conditions: list[Any]) -> bool:
        for condition in conditions:
            try:
                if choice_sets.reduce_predicate(condition, facts(entry)) is False:
                    return False
            except choice_sets.Unsupported:
                pass
        return True

    raising = [
        e for e in held._load(f"pack = 'feats' AND {where}", ()) if e["id"] not in held.held and matters(e)
    ]
    by_name = {e["name"].lower(): e for e in held.held.values() if e["pack"] == "feats"}
    # The feat may have been recorded as one of its own, at the same level.
    spare = []
    for row in character.get("feats") or []:
        category = str(row[2] or "").lower() if row and len(row) > 3 else ""
        # One in no slot was recorded as a choice, not given by itself.
        unasked = "awarded" in category and not (len(row) > 4 and row[4] == "Other")
        if category and "skill" not in category and not unasked:
            name = passive_traits.strip_trailing_parenthetical(row[0]) or row[0]
            if entry := by_name.get(row[0].lower()) or by_name.get(name.lower()):
                spare.append((entry, row[3]))
    found = []
    for entry, level, conditions in held.unnamed_feats:
        named = next(
            (s for s in spare if s[1] == level and s[0]["id"] != entry["id"] and eligible(s[0], conditions)), None
        )
        if named:
            spare.remove(named)
        elif could_be := [e for e in raising if eligible(e, conditions)]:
            found.append((entry, could_be))
    return found


def derive(
    conn: sqlite3.Connection, character: dict[str, Any], held: passive_traits._Entries | None = None
) -> dict[str, Any]:
    """Bonus Hit Points for a Pathbuilder-shaped character: `per_level` and
    `flat`, the `counted` sources they add up from, and `not_counted`, what may
    change the total but isn't settled by the record. `unnamed` maps each
    feat giving an unnamed one to the slugs of those that would count."""
    held = held or passive_traits.recorded_entries(conn, character)
    level = character.get("level") or 1
    not_counted: list[str] = []
    found: list[tuple[str, str, tuple[int, int]]] = []

    def total(hp: tuple[int, int]) -> int:
        return hp[0] * level + hp[1]

    def read(entry: dict[str, Any], active: bool = True) -> None:
        for rule in hp_rules(entry) if active else ():
            settled = entry["slug"] in ALWAYS_ON or held.holds(rule.get("predicate"))
            if settled is False:
                continue
            value = rule.get("value")
            feats = _class_feats_beside(character, entry["name"]) if "count" in str(value).lower() else None
            hp = amount(value, feats)
            if hp is None:
                not_counted.append(f"{entry['name']}: its amount can't be worked out from the record ({value})")
            elif settled is None:
                condition = ", ".join(p if isinstance(p, str) else json.dumps(p) for p in _listed(rule["predicate"]))
                not_counted.append(f"{entry['name']}: {total(hp):+d}, only when {condition} holds")
            else:
                kind = rule.get("type")
                found.append((entry["name"], "" if kind in (None, "", "untyped") else kind, hp))

    for entry in held.held.values():
        read(entry)
    for entry, in_use in worn(conn, character):
        read(entry, in_use)
        if note := TEXT_ONLY_ITEMS.get(entry["slug"]):
            not_counted.append(f"{entry['name']}: {note}")

    # Of one type of bonus only the highest counts, and of penalties the worst.
    best: dict[tuple[str, bool], tuple[str, str, tuple[int, int]]] = {}
    counted = [f for f in found if not f[1]]
    for source in (f for f in found if f[1]):
        key = (source[1], total(source[2]) < 0)
        if key not in best or abs(total(source[2])) > abs(total(best[key][2])):
            best[key] = source
    counted += best.values()

    unnamed: dict[str, list[str]] = {}
    unnamed_ones = unnamed_feats(
        held, character, "raw_json LIKE '%\"selector\": \"hp\"%'",
        lambda e: any(not r.get("predicate") for r in hp_rules(e)),
    )
    for entry, could_be in unnamed_ones:
        names = " or ".join(e["name"] for e in could_be)
        not_counted.append(f"{entry['name']}: the feat it gives isn't recorded; if it is {names}, record that")
        unnamed[entry["slug"]] = [e["slug"] for e in could_be]
    return {
        "per_level": sum(hp[0] for _, _, hp in counted),
        "flat": sum(hp[1] for _, _, hp in counted),
        "counted": [{"source": name, "hit_points": total(hp)} for name, _, hp in counted],
        "not_counted": not_counted,
        "unnamed": unnamed,
    }


def ancestry(held: passive_traits._Entries, base: int) -> tuple[int, list[str]]:
    """The ancestry's Hit Points after what replaces them ("You gain 10 Hit
    Points from your ancestry instead of 6"), and notes on what isn't settled."""
    notes: list[str] = []
    hp = base
    rules = [
        (entry, rule) for entry in held.held.values() for rule in held.rules("ActiveEffectLike", entry)
        if rule.get("path") == _ANCESTRY_HP
    ]
    for entry, rule in sorted(rules, key=lambda r: r[1].get("priority") or _PRIORITY.get(r[1].get("mode"), 0)):
        value, mode = rule.get("value"), rule.get("mode")
        if not isinstance(value, int):
            # Awakened Animal: 6 to 10 by a size that nothing records.
            notes.append(f"{entry['name']}: its Hit Points depend on a choice made in it; {hp} are counted")
        elif mode == "override":
            hp = value
        elif mode == "upgrade":
            hp = max(hp, value)
    return hp, notes


def bonus(conn: sqlite3.Connection, character: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """The bonus Hit Points to use for a character, and the sources behind them.

    A Pathbuilder export states a bonus without saying what it is from. It can
    include a feat the export doesn't name, and it can leave out one that is
    listed, so whichever of it and the derived bonus is the larger counts:
    never both."""
    attributes = character.get("attributes") or {}
    level = character.get("level") or 1
    stated = (attributes.get("bonushp") or 0) + level * (attributes.get("bonushpPerLevel") or 0)
    if replayed := (character.get("_derivation") or {}).get("hit_points"):
        return stated, replayed
    found = derive(conn, character)
    derived = found["per_level"] * level + found["flat"]
    report = {"counted": found["counted"], "not_counted": found["not_counted"]}
    if stated == derived or not stated and "bonushp" not in attributes and "bonushpPerLevel" not in attributes:
        return derived, report
    if abs(stated) > abs(derived):
        rest = {"source": "stated in the record, from no source found in it", "hit_points": stated - derived}
        return stated, {**report, "counted": [*report["counted"], rest]}
    note = f"The record states {stated:+d} bonus Hit Points, less than its own feats and items give ({derived:+d})"
    return derived, {**report, "not_counted": [*report["not_counted"], note]}
