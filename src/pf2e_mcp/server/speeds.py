"""A character's Speeds: land, climb, swim, fly and burrow.

Read on every call from the rule elements of the entries a character holds,
like the rest of `statistic_bonuses`, whose stacking and formulas are used here.
Upstream spells a Speed in three ways: a `BaseSpeed` gives one, the fastest
counting; a `FlatModifier` is a bonus, penalty or plain increase; and an
`AdjustModifier` changes one of those by its slug (Vivacious Speed raises
Stylish Combatant's). Worn armor's penalty is in the armor's own data.

Speed is what it is at rest: not raging, no panache, in no stance or other
shape. Whatever depends on more than the record shows is reported and not
counted. tests/test_speeds.py holds this against every entry in the database.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field, replace
from typing import Any

from . import passive_traits
from . import pf2e_math as m
from . import statistic_bonuses as sb

_ALL = tuple(sb.SPEEDS.values())
_ARMOR_PENALTY = "armor-speed-penalty"
_STATED = "stated in the record, from no source found in it"
#: What most ancestries have, for a record that names none.
_USUAL = 25

#: Conditions that an entry's text states and its rule elements leave out, for
#: its rules of one kind.
CONDITIONS: dict[str, tuple[str, Any]] = {
    # "a +10-foot status bonus to your Speed when you're not wearing armor"
    "monk-moves": ("FlatModifier", {"not": "self:armored"}),
    # Only as the enhancement: "or you can increase your land Speed by 5 feet"
    "arcane-locomotion": ("FlatModifier", "enhancement:arcane-locomotion:increase"),
    # "whenever you are flying via magic"
    "shory-aerialist": ("FlatModifier", "flying by magic"),
    # "If you already have a swim Speed, it increases by 5 feet."
    "like-a-fish-in-water": ("FlatModifier", "existing-swim-speed"),
    "sink-and-swim": ("FlatModifier", "existing-swim-speed"),
    # An activation, and what a chair gives to someone in it.
    "soaring-wings-major": ("BaseSpeed", "activated"),
    "spider-chair": ("BaseSpeed", "in the chair"),
    "amphibious-chair": ("BaseSpeed", "in the chair"),
}

#: Rule elements for what is in an entry's text only.
FROM_TEXT: dict[str, list[dict[str, Any]]] = {
    "timewracked-dedication": [{"key": "FlatModifier", "selector": "all-speeds", "value": 5}],
    "tree-climber-goblin": [{"key": "BaseSpeed", "selector": "climb", "value": 10}],
    "soaring": [{"key": "FlatModifier", "selector": "fly-speed", "type": "item", "value": 10}],
    # Nothing says whether these are on: they aren't invested.
    "swim-fins": [{"key": "FlatModifier", "selector": "land-speed", "type": "item", "value": -10, "predicate": "worn"}],
    "monster-suit": [
        {"key": "FlatModifier", "selector": "all-speeds", "type": "item", "value": -10, "predicate": "worn"}
    ],
    "snowshoes": [
        {"key": "FlatModifier", "selector": "land-speed", "type": "item", "value": -10, "predicate": "worn off snow"}
    ],
    "snowshoes-of-the-long-trek": [
        {"key": "FlatModifier", "selector": "land-speed", "type": "status", "value": 5, "predicate": "on snow or ice"}
    ],
    "arboreal-boots-greater": [
        {"key": "BaseSpeed", "selector": "climb", "value": 10, "predicate": "climbing plants or fungi"}
    ],
}

#: "The Speed increase from this feat isn't cumulative with any Speed increase
#: from other ancestry feats."
NOT_CUMULATIVE = frozenset({"call-of-elysium", "nimble-hooves", "swift"})

# "+10-foot item bonus to your Speed and a fly Speed equal to your Speed" is a
# rule on every Speed. "Whenever a rule mentions your Speed without specifying a
# type, it's referring to your land Speed" (AoN Rules.aspx?ID=397).
_LAND_ONLY = frozenset({"starfaring-cloak"})

# The swarmsuits' own rule for the penalty their armor data has as well.
_PENALTY_AGAIN = [{"not": "armor:ignore-speed-penalty"}]
# Devil's Wings has "...land.value0", for "a fly Speed equal to your Speed".
_OF_A_SPEED = re.compile(r"@actor\.system\.movement\.speeds\.(\w+)\.value0?")
_PASSING = ("self:effect:", "self:condition:")
_HAS_SPEED = re.compile(r"(?:.*:)?(existing|no)-(\w+)-speed")
_TIMES_TAKEN = re.compile(r"(?:feat:)?([\w-]+):(\d)")
_SKILL_RANK = re.compile(r"skill:([\w-]+):rank:(\d)")


@dataclass(frozen=True)
class Speed:
    total: int
    base: int
    #: What gives `base`.
    source: str
    counted: list[sb.Bonus] = field(default_factory=list)
    #: Whether `base` is worked out from the land Speed.
    from_land: bool = False


@dataclass
class Speeds:
    #: By kind of movement, "land" always and first.
    found: dict[str, Speed]
    not_counted: list[str]
    #: False if the ancestry isn't recognized and the record gives no Speed.
    land_known: bool = True

    def report(self) -> dict[str, dict[str, Any]]:
        return {k: {"total": s.total, "base": s.base, "from": s.source} for k, s in self.found.items()}

    def counted(self) -> dict[str, list[dict[str, Any]]]:
        """The bonuses and penalties in each Speed, as `statistic_bonuses`
        reports those to anything else."""
        return {
            sb.SPEEDS[k]: [{"source": b.source, "type": b.type, "value": b.value} for b in s.counted]
            for k, s in self.found.items() if s.counted
        }


def speed_rules(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """An entry's rule elements on Speeds, corrected by its text."""
    found = []
    for rule in [*(entry["system"].get("rules") or []), *FROM_TEXT.get(entry["slug"], [])]:
        key = rule.get("key")
        if key != "BaseSpeed" and not (
            key in ("FlatModifier", "AdjustModifier") and set(sb.statistics_of(_selectors(rule))) & set(_ALL)
        ):
            continue
        if rule.get("predicate") == _PENALTY_AGAIN:
            continue
        only_for, condition = CONDITIONS.get(entry["slug"], ("", None))
        if key == only_for and not rule.get("predicate"):
            rule = {**rule, "predicate": condition}
        if key == "FlatModifier" and entry["slug"] in _LAND_ONLY:
            rule = {**rule, "selector": "land-speed"}
        found.append(rule)
    return found


def _selectors(rule: dict[str, Any]) -> list[Any]:
    return sb.listed(rule.get("selector") or rule.get("selectors"))


def _worn_armor(conn: sqlite3.Connection, character: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """(name, system data) of the armor worn, ("", {}) for none. A shield is
    in the same list."""
    for armor in character.get("armor") or []:
        if isinstance(armor, dict) and armor.get("worn"):
            row = conn.execute(
                "SELECT name, raw_json FROM entries WHERE pack = 'equipment' AND type = 'armor' "
                "AND name = ? COLLATE NOCASE",
                (armor.get("name"),),
            ).fetchone()
            if row:
                return row["name"], json.loads(row["raw_json"]).get("system") or {}
            if armor.get("prof") in ("light", "medium", "heavy"):
                return str(armor.get("name")), {"category": armor["prof"]}
    return "", {}


class _Facts:
    """Settles the predicates of Speed rules, as far as the record goes."""

    def __init__(self, held: passive_traits._Entries, character: dict[str, Any], armor: dict[str, Any]):
        self.held = held
        self.armor = armor
        self.strength = m.ability_mod(m.default_character_abilities(character).get("str", 10))
        self.ranks = character.get("proficiencies") or {}
        self.choices: dict[str, set[str]] = {}
        self.taken: dict[str, int] = {}
        for text, feat, _ in passive_traits._recorded_choices(character):
            if feat:
                self.choices.setdefault(feat, set()).update(passive_traits._slug(t) for t in text.split(","))
        for row in character.get("feats") or []:
            if row and row[0]:
                slug = passive_traits._slug(m.strip_trailing_parenthetical(row[0]) or row[0])
                self.taken[slug] = self.taken.get(slug, 0) + 1
        #: The entries that give each kind of Speed.
        self.given: dict[str, set[str]] = {}

    def chosen(self, entry: dict[str, Any]) -> set[str]:
        """What the record says was chosen in an entry."""
        prefix = f"{entry['slug']}:"
        return self.choices.get(entry["name"].lower(), set()) | {
            atom.removeprefix(prefix) for atom in self.held.atoms if atom.startswith(prefix)
        }

    def _one(self, entry: dict[str, Any], name: Any) -> bool | None:
        """Whether one condition holds, None if the record doesn't say."""
        if name == {"gte": ["attribute:str:mod", "armor:strength"]}:
            return self.armor.get("strength") is not None and self.strength >= self.armor["strength"]
        if not isinstance(name, str):
            return self.held.holds(name)
        category = self.armor.get("category") or "unarmored"
        if name == "self:armored":
            return category != "unarmored"
        if name.startswith("armor:category:"):
            return name == f"armor:category:{category}"
        if match := _SKILL_RANK.fullmatch(name):
            return self.ranks[match[1]] // 2 == int(match[2]) if match[1] in self.ranks else None
        if match := _HAS_SPEED.fullmatch(name):
            return bool(self.given.get(match[2], set()) - {entry["name"]}) == (match[1] == "existing")
        if (match := _TIMES_TAKEN.fullmatch(name)) and match[1] in self.taken:
            return self.taken[match[1]] >= int(match[2])
        prefix, _, option = name.rpartition(":")
        for rule in entry["system"].get("rules") or []:
            if rule.get("key") == "ChoiceSet" and rule.get("rollOption") == prefix and self.chosen(entry):
                if option in self.chosen(entry):
                    return True
                return None if self.chosen(entry).isdisjoint(_options(rule)) else False
        return self.held.holds(name)

    def settle(self, entry: dict[str, Any], predicate: Any) -> Any:
        """True, False, or as much of the predicate as the record leaves open.
        An effect or condition is taken to be absent where that is asked for."""
        if not predicate:
            return True
        if isinstance(predicate, dict) and len(predicate) == 1:
            op, value = next(iter(predicate.items()))
            if op == "not":
                if isinstance(value, str) and value.startswith(_PASSING):
                    return True
                inner = self.settle(entry, value)
                return not inner if isinstance(inner, bool) else {"not": inner}
            if op == "or":
                parts = [p for p in (self.settle(entry, v) for v in value) if p is not False]
                return True if True in parts else False if not parts else parts[0] if len(parts) == 1 else {"or": parts}
            if op == "and":
                predicate = value
        if isinstance(predicate, list):
            parts = [p for p in (self.settle(entry, v) for v in predicate) if p is not True]
            return False if False in parts else True if not parts else parts[0] if len(parts) == 1 else {"and": parts}
        holds = self._one(entry, predicate)
        return predicate if holds is None else holds


def _options(choice_set: dict[str, Any]) -> set[str]:
    choices = choice_set.get("choices")
    return {str(c.get("value")) for c in choices if isinstance(c, dict)} if isinstance(choices, list) else set()


def _kinds(entry: dict[str, Any], rule: dict[str, Any], chosen: set[str]) -> tuple[list[str], bool]:
    """(the kinds of movement a `BaseSpeed` is for, whether that is settled)."""
    selector = str(rule.get("selector")).strip().removesuffix("-speed")
    if selector in sb.SPEEDS:
        return [selector], True
    offered = {
        option for r in entry["system"].get("rules") or [] if r.get("key") == "ChoiceSet" for option in _options(r)
    }
    kinds = [kind for kind in sb.SPEEDS if kind in offered and kind != "land"]
    picked = [kind for kind in kinds if kind in chosen]
    return picked or kinds, bool(picked)


def _feet(value: Any, level: int, totals: dict[str, int]) -> int | None:
    return sb.amount(_OF_A_SPEED.sub(r"\1", str(value)), level, **totals)


def _adjust(
    found: list[sb.Bonus], entry: dict[str, Any], rule: dict[str, Any], level: int, conditions: list[str]
) -> tuple[list[sb.Bonus], list[str]]:
    """The bonuses after an `AdjustModifier`, and a note on one that depends on
    something."""
    slug, mode = rule.get("slug"), rule.get("mode")
    value = sb.amount(rule.get("value"), level)
    statistics = set(sb.statistics_of(_selectors(rule)))
    if not slug:
        # Unburdened Iron also takes 5 feet off some passing penalty.
        return found, []
    if conditions:
        raised = next((b.source for b in found if b.slug == slug), entry["name"])
        whose = "its own" if raised == entry["name"] else f"{raised}'s"
        to = " and ".join(sb.LABELS[str(s)] for s in _selectors(rule))
        note = f"{entry['name']}: raises {whose} bonus to {to} to {value:+d}, {', '.join(conditions)}"
        return found, [note] if value else []
    changed = []
    for bonus in found:
        if bonus.slug == slug and not statistics.isdisjoint(bonus.statistics):
            if rule.get("suppress"):
                bonus = replace(bonus, statistics=tuple(s for s in bonus.statistics if s not in statistics))
            elif mode == "upgrade" and value is not None:
                bonus = replace(bonus, value=max(bonus.value, value))
            elif mode == "add" and value is not None:
                bonus = replace(bonus, value=min(bonus.value + value, 0) if bonus.value < 0 else bonus.value + value)
        changed.append(bonus)
    return changed, []


def _with_penalties(base: int, change: int) -> int:
    """"Penalties can't reduce your Speeds below 5 feet" (Player Core pg. 420)."""
    return max(base + change, min(base, 5))


def _pending(notes: dict[str, list[tuple[list[str], int | None, list[str]]]], found: dict[str, Speed]) -> list[str]:
    """What is said of the Speeds that depend on something, by their source."""
    said = []
    for source, speeds in notes.items():
        # One no faster than what the character has anyway changes nothing.
        speeds = [s for s in speeds if s[1] is None or any(k not in found or s[1] > found[k].total for k in s[0])]
        if len(speeds) > 3:
            kinds = [k for k in sb.SPEEDS if any(k in s[0] for s in speeds)]
            said.append(f"{source}: {', '.join(kinds)} Speeds that depend on a form or a choice")
            continue
        for kinds, feet, conditions in speeds:
            size = f" of {feet} feet" if feet is not None else ""
            said.append(f"{source}: {' or '.join(kinds)} Speed{size}, {', '.join(conditions)}")
    return said


def _ancestry_speed(held: passive_traits._Entries, character: dict[str, Any]) -> tuple[int | None, str]:
    ancestry = next((e for e in held.held.values() if e["pack"] == "ancestries"), None)
    if ancestry and isinstance(ancestry["system"].get("speed"), int):
        return ancestry["system"]["speed"], ancestry["name"]
    replayed = ((character.get("_derivation") or {}).get("speeds") or {}).get("land") or {}
    stated = replayed.get("base") or (character.get("attributes") or {}).get("speed")
    return stated or None, "stated in the record"


def derive(
    conn: sqlite3.Connection, character: dict[str, Any], held: passive_traits._Entries | None = None
) -> Speeds:
    """The Speeds of a Pathbuilder-shaped character.

    An export has the ancestry's Speed in `attributes.speed` and what changes
    it, armor included, in `speedBonus`; a replayed document has the total in
    the first. Their sum is compared with what the record's own entries give,
    and used only if it is more than all the bonuses found account for."""
    held = held or passive_traits.recorded_entries(conn, character)
    level = character.get("level") or 1
    armor_name, armor = _worn_armor(conn, character)
    facts = _Facts(held, character, armor)
    rules = [
        (entry, rule, only, from_gear)
        for entry, only, from_gear in sb.sources(conn, character, held)
        for rule in [
            *speed_rules(entry),
            # "Shields have statistics that follow the same rules as armor:
            # Price, Speed Penalty, and Bulk" (Player Core pg. 274).
            *([{"key": "FlatModifier", "selector": "all-speeds", "value": entry["system"]["speedPenalty"]}]
              if entry.get("type") == "shield" and entry["system"].get("speedPenalty") else []),
        ]
    ]
    for entry, rule, only, _ in rules:
        if rule["key"] == "BaseSpeed" and not only and facts.settle(entry, rule.get("predicate")) is True:
            for kind in _kinds(entry, rule, facts.chosen(entry))[0]:
                facts.given.setdefault(kind, set()).add(entry["name"])

    found: list[sb.Bonus] = []
    not_counted: list[str] = []
    given: list[tuple[str, Any, str]] = []
    pending: list[tuple[str, list[str], Any, list[str]]] = []
    adjustments = []
    from_ancestry_feats: list[tuple[str, sb.Bonus]] = []
    if penalty := m.armor_speed_penalty(armor, facts.strength):
        found.append(sb.Bonus(armor_name, _ALL, "untyped", penalty, True, _ARMOR_PENALTY))
    for entry, rule, only, from_gear in rules:
        settled = facts.settle(entry, rule.get("predicate"))
        if settled is False:
            continue
        if isinstance(settled, dict) and "and" in settled:
            settled = settled["and"]
        conditions = [*([only] if only else []),
                      *([f"only when {sb.condition(settled)}"] if settled is not True else [])]
        if rule["key"] == "BaseSpeed":
            kinds, known = _kinds(entry, rule, facts.chosen(entry))
            if not known:
                conditions.append("by a choice that isn't recorded")
            if conditions:
                pending.append((entry["name"], kinds, rule.get("value"), conditions))
            else:
                given.append((kinds[0], rule.get("value"), entry["name"]))
        elif rule["key"] == "AdjustModifier":
            adjustments.append((entry, rule, conditions))
        else:
            plain = {**rule, "predicate": None if settled is True else settled}
            bonuses, notes = sb.modifiers(entry["name"], [plain], level, only=only, from_gear=from_gear)
            if entry.get("pack") == "feats" and entry["system"].get("category") == "ancestry":
                from_ancestry_feats += [
                    (entry["slug"], b) for b in bonuses if b.type == "untyped" and b.value > 0 and "speed" in b.statistics
                ]
            found += bonuses
            not_counted += notes
    if not NOT_CUMULATIVE.isdisjoint(slug for slug, _ in from_ancestry_feats):
        best = max((b for _, b in from_ancestry_feats), key=lambda b: b.value)
        found = [b for b in found if b is best or all(b is not other for _, other in from_ancestry_feats)]
    for entry, rule, conditions in adjustments:
        found, notes = _adjust(found, entry, rule, level, conditions)
        not_counted += notes

    bonuses = sb.Bonuses(found)
    base, source = _ancestry_speed(held, character)
    known = base is not None
    if not known:
        base, source = _USUAL, "assumed: the record gives neither an ancestry nor a Speed"
    for kind, value, name in given:
        feet = _feet(value, level, {})
        if kind == "land" and feet is not None and feet > base:
            base, source = feet, name
    change, counted = bonuses.settle("speed")
    attributes = character.get("attributes") or {}
    if isinstance(attributes.get("speed"), int):
        stated = attributes["speed"] + (attributes.get("speedBonus") or 0) - base
        if stated > sum(b.value for b in counted if b.value > 0):
            unexplained = sb.Bonus(_STATED, ("speed",), "untyped", stated - change)
            change, counted = stated, [*counted, unexplained]
        elif stated and stated != change:
            not_counted.append(
                f"The record states a Speed of {base + stated} feet; its own ancestry, feats, items and armor give "
                f"{_with_penalties(base, change)}"
            )
    result = {"land": Speed(_with_penalties(base, change), base, source, counted)}
    totals = {"land": result["land"].total}
    for kind, value, name in given:
        feet = _feet(value, level, totals)
        if kind == "land" or feet is None:
            continue
        from_land = bool(_OF_A_SPEED.search(str(value)))
        change, counted = bonuses.settle(sb.SPEEDS[kind])
        if from_land:
            # What the land Speed includes isn't added again: "if your fly Speed
            # is based on your land Speed and you already have an item bonus to
            # your land Speed, these bonuses aren't cumulative" (Soaring rune).
            in_land, already = bonuses.settle("speed")
            change, counted = bonuses.settle("speed", sb.SPEEDS[kind])
            change, counted = change - in_land, [b for b in counted if b not in already]
        speed = Speed(_with_penalties(feet, change), feet, name, counted, from_land)
        if kind not in result or speed.total > result[kind].total:
            result[kind] = speed
    by_source: dict[str, list[tuple[list[str], int | None, list[str]]]] = {}
    for name, kinds, value, conditions in pending:
        feet = _feet(value, level, {kind: speed.total for kind, speed in result.items()})
        by_source.setdefault(name, []).append((kinds, feet, conditions))
    return Speeds(
        {kind: result[kind] for kind in sb.SPEEDS if kind in result},
        [*_pending(by_source, result), *not_counted],
        known,
    )
