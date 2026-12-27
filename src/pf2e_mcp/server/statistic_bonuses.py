"""Bonuses and penalties that a character always has to AC, saves, Perception,
initiative and skills: from worn items, and from feats, heritages, backgrounds
and class features. `speeds` does the same for Speed, with what is here.

These are read on every call from the `FlatModifier` rule elements of the
entries a character holds. "If you have multiple bonuses of the same type, only
the highest bonus applies", and the same goes for the worst penalty (Player Core
pg. 10), so a total is made with `Bonuses.settle`, never by adding up.

One that depends on something the record doesn't show -- a kind of attack, an
item being in hand, a choice it doesn't name -- isn't counted, and is reported
instead. tests/test_statistic_bonuses.py holds what is read here against every
entry in the database.
"""

from __future__ import annotations

import ast
import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator

from . import background_skills
from . import hit_points
from . import item_choices
from . import passive_traits
from . import pf2e_math as m
from . import worn_armor

SAVES = ("fortitude", "reflex", "will")
SKILLS = tuple(sorted(m.KNOWN_SKILLS))
#: The statistic for each kind of movement.
SPEEDS = {
    "land": "speed", "climb": "climb-speed", "swim": "swim-speed", "fly": "fly-speed", "burrow": "burrow-speed",
}
#: Every Lore a character has. One Lore is a statistic too, "sailing-lore",
#: which what applies to every Lore applies to as well.
LORE = "lore"
STATISTICS = ("ac", *SAVES, "perception", "initiative", *SKILLS, LORE, *SPEEDS.values())

# Selectors that aren't themselves the name of a statistic.
_STANDS_FOR = {
    "saving-throw": SAVES, "skill-check": (*SKILLS, LORE), "lore-skill-check": (LORE,), "lore-check": (LORE,),
    **{f"{skill}-check": (skill,) for skill in SKILLS},
    "land-speed": ("speed",), "speed": tuple(SPEEDS.values()), "all-speeds": tuple(SPEEDS.values()),
}
LABELS = {
    "ac": "AC", **dict.fromkeys(("lore", "lore-skill-check", "lore-check"), "every Lore"),
    "saving-throw": "saving throws", "skill-check": "all skills", "initiative": "initiative",
    "land-speed": "Speed", "speed": "all Speeds", "all-speeds": "all Speeds",
    **{statistic: f"{kind} Speed" for kind, statistic in SPEEDS.items() if kind != "land"},
}

#: Items and armor runes whose bonus is in their text only, with no rule element
#: behind it. Upstream has the shadow runes in its code. Boots of Dazzling
#: Danger have had a rule element since 8.7.2; the entry is for older data. The
#: Sun Herald's Stylus gives its bonus "while you hold it".
FROM_TEXT: dict[str, tuple[tuple[str, ...], int]] = {
    "shadow": (("stealth",), 1),
    "shadow-greater": (("stealth",), 2),
    "shadow-major": (("stealth",), 3),
    "sinister-knight": (("deception",), 1),
    "boots-of-dazzling-danger": (("intimidation",), 2),
    "thoughtwhip-claw": (("thievery",), 2),
    "runic-skullcap": (("arcana", "religion"), 2),
    "sun-heralds-stylus": (("medicine", "calligraphy-lore"), 2),
}

_THE_SKILL = "{item|flags.system.rulesSelections.skill}"
#: Other entries whose text gives a bonus, or another attribute to use, with no
#: rule element for it, as the rule elements it would have.
RULES_FROM_TEXT: dict[str, list[dict[str, Any]]] = {
    # "When you're unarmored, your flesh gives you a +2 item bonus to AC with a
    # Dexterity cap of +3. You can apply [...] armor potency runes and property
    # runes directly to your flesh." There is no item to hold those, so they are
    # recorded on explorer's clothing, whose rune then adds to the +2.
    "wormskin": [
        {"key": "DexterityModifierCap", "predicate": [{"not": "self:armored"}], "value": 3},
        {"key": "FlatModifier", "predicate": [{"not": "self:armored"}], "selector": "ac", "type": "item", "value": 2},
        {"key": "AdjustModifier", "mode": "add", "selector": "ac", "slug": "explorers-clothing", "value": 2},
    ],
    # "and a +1 item bonus to the divine skill of the deity to whom the cassock is dedicated"
    "cassock-of-devotion": [{"key": "FlatModifier", "selector": _THE_SKILL, "type": "item", "value": 1}],
    # "a specific Lore skill associated with your outfit, such as Carpentry Lore when wearing a carpenter's outfit"
    **{
        f"wardrobe-stone-{grade}": [{
            "key": "FlatModifier", "selector": LORE, "type": "item", "value": value,
            "predicate": ["it is the one Lore that goes with your outfit"],
        }] for grade, value in (("moderate", 2), ("greater", 3))
    },
    # "Games Lore checks or other relevant checks to gamble with the cards"
    "marked-playing-cards": [{
        "key": "FlatModifier", "selector": "games-lore", "type": "item", "value": 1,
        "predicate": ["gambling with the cards"],
    }],
    # "its item bonus from weapon potency runes (if any) as an item bonus on
    # Piloting Lore and Sailing Lore checks made to pilot a rowed vehicle"
    "fighting-oar": [{
        "key": "FlatModifier", "selector": ["piloting-lore", "sailing-lore"], "type": "item",
        "value": "that of its potency rune", "predicate": ["piloting a rowed vehicle"],
    }],
    # "You gain a +1 circumstance bonus to the Lore skill you obtained through this heritage" in "Humanoid Form"
    "born-of-item": [{
        "key": "FlatModifier", "selector": LORE, "type": "circumstance", "value": 1,
        "predicate": ["it is the Lore of this heritage, in humanoid form"],
    }],
    # "You can use Dexterity in place of Intelligence when attempting piloting checks with Driving Lore."
    "trick-driver-dedication": [{
        "key": "FlatModifier", "selector": "driving-lore", "type": "ability", "ability": "dex",
        "predicate": ["piloting"],
    }],
}
# What an item bonus from the character's own scales can add to, by the slugs
# that rule elements know them by: "cumulative with armor potency runes on your
# explorer's clothing, the mystic armor spell, or bands of force" (Scaly Hide).
_CLOTHING = "explorers-clothing"
_BANDS = "bands-of-force"
_OWN_FLAG = "flags.system."

# Not bonuses that add to a proficiency bonus or attribute modifier, but others
# to use in place of it. `in_place_of_untrained` and `attributes` read those.
_REPLACES = ("proficiency", "ability")
# Conditions that hold for initiative, which here is always a Perception check:
# "+2 circumstance bonus to Perception checks for initiative" (Battlefield
# Surveyor) is a rule on either statistic.
_FOR_INITIATIVE = {"perception", "check:statistic:base:perception", "initiative", "check:type:initiative"}
# The rule elements for a proficiency bonus in every untrained skill: "Your
# proficiency bonus to untrained skill checks is equal to ..." (Untrained
# Improvisation, Eclectic Skill). A "skill-check" is a Lore's too: it is a skill, and
# "even if you're untrained in Lore, you can use it to Recall Knowledge" (Player
# Core pg. 240).
_UNTRAINED = {"skill-check": "skill", "lore-skill-check": "Lore"}
# The rule element for one in every attack with a weapon the character isn't
# proficient with: "treat your level as your proficiency bonus" (Martial
# Experience), "you add your level to your attack rolls with all weapons with
# which you are untrained" (Warrior's Training Ring).
_UNTRAINED_ATTACK = "strike-attack-roll"
_COMPARED = {"gte": "at least", "lte": "at most"}
# How an item is used when carrying it, or even investing it, isn't enough.
_PART_OF_ANOTHER = ("etched", "affixed", "applied", "attached")
# Worn by a horse or an animal companion, not by the character.
_FOR_AN_ANIMAL = ("wornhorseshoes",)


@dataclass(frozen=True)
class Bonus:
    source: str
    statistics: tuple[str, ...]
    type: str
    value: int
    from_gear: bool = False
    #: What a rule that adjusts this one knows it by.
    slug: str = ""


def stack(bonuses: Iterable[Bonus]) -> list[Bonus]:
    """Those that apply together: every untyped one, and of each type the
    highest bonus and the worst penalty."""
    kept: list[Bonus] = []
    best: dict[tuple[str, bool], Bonus] = {}
    for bonus in bonuses:
        key = (bonus.type, bonus.value < 0)
        if bonus.type == "untyped":
            kept.append(bonus)
        elif key not in best or abs(bonus.value) > abs(best[key].value):
            best[key] = bonus
    return kept + list(best.values())


@dataclass(frozen=True)
class OpenChoice:
    """An item in use that raises a skill of someone's choice, not recorded."""

    slug: str
    options: tuple[str, ...]
    value: int


@dataclass
class Bonuses:
    found: list[Bonus] = field(default_factory=list)
    not_counted: list[str] = field(default_factory=list)
    #: The lowest limit on the Dexterity modifier to AC from anything but armor.
    dex_cap: int | None = None
    #: The proficiency bonus in every untrained skill and Lore, if it isn't +0.
    #: The skills stay untrained: it meets no prerequisite.
    untrained: Bonus | None = None
    #: Likewise in attacks with every untrained weapon, but not unarmed attacks.
    untrained_weapons: Bonus | None = None
    #: The item bonus to AC of the character's own scales while unarmored,
    #: without what it adds to.
    scales: Bonus | None = None
    #: Attributes that can be used for a skill in place of its own, and what
    #: allows it.
    attributes: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    #: The items giving a bonus to a skill chosen for them that isn't recorded.
    open_choices: list[OpenChoice] = field(default_factory=list)

    def settle(self, *statistics: str, item: int = 0, stated: int = 0) -> tuple[int, list[Bonus]]:
        """(the total for a check that all of `statistics` apply to, the bonuses
        it is from). `item` is the item bonus it has already, from armor or a
        rune, and `stated` one that the record gives without its source."""
        own = Bonus("", statistics, "item", item)
        mine = [b for b in self.found if not set(statistics).isdisjoint(b.statistics)]
        kept = stack([own, *mine, Bonus("stated in the record", statistics, "item", stated)])
        return sum(b.value for b in kept), [b for b in kept if b is not own and b.value]

    def from_items(self, statistic: str) -> int:
        """The item bonus that gear gives to one statistic."""
        return max((b.value for b in self.found if b.from_gear and b.type == "item" and statistic in b.statistics),
                   default=0)


_CALLS: dict[str, Callable[..., Any]] = {
    "ternary": lambda test, yes, no: yes if test else no,
    "gte": lambda a, b: a >= b, "gt": lambda a, b: a > b, "lte": lambda a, b: a <= b, "lt": lambda a, b: a < b,
    "eq": lambda a, b: a == b, "min": min, "max": max,
    "clamp": lambda low, value, high: max(low, min(value, high)),
    "floor": lambda a: int(a // 1), "ceil": lambda a: -int(-a // 1),
    "btwn": lambda a, low, high: low <= a <= high,
    # The value of the first that holds: match(when(lte(@actor.level,11),2),when(gte(@actor.level,12),3)).
    "when": lambda test, value: value if test else None,
    "match": lambda *cases: next(value for value in cases if value is not None),
}
_OPERATORS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b, ast.Div: lambda a, b: a / b,
}


def amount(value: Any, level: int, **known: int) -> int | None:
    """A rule's value at a level: a number, or a formula of the level such as
    "ternary(gte(@actor.level,17),3,2)", and of what else is `known` by name.
    None if it needs anything else."""
    names = {**known, "level": level}

    def work_out(node: ast.AST) -> Any:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.Name) and node.id in names:
            return names[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -work_out(node.operand)
        if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
            return _OPERATORS[type(node.op)](work_out(node.left), work_out(node.right))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _CALLS:
            return _CALLS[node.func.id](*map(work_out, node.args))
        raise ValueError(node)

    if isinstance(value, int):
        return value
    try:
        return int(work_out(ast.parse(str(value).strip().replace("@actor.level", "level"), mode="eval").body))
    except (SyntaxError, TypeError, ValueError, ZeroDivisionError, StopIteration):
        return None


def listed(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def statistics_of(selectors: Iterable[Any]) -> tuple[str, ...]:
    """The statistics here that a rule's selectors name, if any."""
    names = [name for s in selectors for name in _STANDS_FOR.get(str(s), (one_lore(s) or str(s),))]
    return tuple(dict.fromkeys(n for n in names if n in STATISTICS or n.endswith("-lore")))


def lore(name: Any) -> str:
    """The statistic of one Lore, by any form of its name: "sailing-lore"."""
    return f"{m.lore_topic(name).replace(' ', '-')}-lore"


def one_lore(selector: Any) -> str | None:
    """The Lore that a selector names, which upstream spells "sailing-lore" and
    "lore-sailing". Rules that also have a bare "sailing" have one of those."""
    if str(selector) in _STANDS_FOR:
        return None
    match = re.fullmatch(r"lore-([\w-]+)|([\w-]+)-lore", str(selector))
    return lore(match[1] or match[2]) if match else None


def label(selector: Any) -> str:
    """A selector or statistic, as it is called in a note."""
    if named := one_lore(selector):
        return m.lore_label(named.removesuffix("-lore").replace("-", " ").title())
    return LABELS.get(str(selector), str(selector).capitalize())


def _given(predicate: Any, true: Iterable[str], false: Iterable[str] = ()) -> Any:
    """A predicate with None, which always holds, for the names in `true`, and
    its opposite for those in `false`."""
    if isinstance(predicate, list):
        return [_given(p, true, false) for p in predicate]
    if isinstance(predicate, dict):
        return {op: _given(value, true, false) for op, value in predicate.items()}
    return None if predicate in true else {"not": None} if predicate in false else predicate


def condition(predicate: Any) -> str:
    """A predicate in words, as far as the names in it are."""
    if isinstance(predicate, list):
        return " and ".join(map(condition, predicate))
    if isinstance(predicate, dict) and len(predicate) == 1:
        op, value = next(iter(predicate.items()))
        if op in ("or", "and"):
            return "(" + f" {op} ".join(map(condition, value)) + ")"
        if op == "not":
            return f"not {condition(value)}"
        if op in _COMPARED:
            return f"{value[0]} is {_COMPARED[op]} {value[1]}"
    if predicate == "armor:id:{actor|flags.system.innovationId}":
        return "wearing the armor innovation"
    return predicate if isinstance(predicate, str) else json.dumps(predicate)


def modifiers(
    source: str,
    rules: Iterable[dict[str, Any]],
    level: int = 1,
    holds: Callable[[Any], bool | None] = lambda predicate: None if predicate else True,
    only: str = "",
    from_gear: bool = False,
) -> tuple[list[Bonus], list[str]]:
    """What the `FlatModifier`s among some rule elements always give, and a note
    on each that may apply. `holds` settles a predicate, None being unknown, and
    `only` is a condition on all of them ("while held")."""
    found: list[Bonus] = []
    notes: list[str] = []
    for rule in rules:
        kind = rule.get("type") or "untyped"
        if rule.get("key") != "FlatModifier" or kind in _REPLACES:
            continue
        selectors = listed(rule.get("selector"))
        statistics = statistics_of(selectors)
        chosen = any(item_choices.CHOSEN.fullmatch(str(s)) for s in selectors)
        settled = holds(rule.get("predicate"))
        if not statistics and not chosen or settled is False:
            continue
        value = amount(rule.get("value"), level)
        if value is not None and statistics and settled and not only:
            found.append(Bonus(source, statistics, kind, value, from_gear, str(rule.get("slug") or "")))
            continue
        if value is not None and not only and not {"initiative", "perception"}.isdisjoint(statistics):
            if settled is None and holds(_given(rule["predicate"], _FOR_INITIATIVE)):
                found.append(Bonus(source, ("initiative",), kind, value, from_gear))
                if statistics == ("initiative",):
                    continue
        to = " and ".join(dict.fromkeys(label(s) for s in selectors if statistics_of([s])))
        word = "penalty" if value is not None and value < 0 else "bonus"
        typed = f"{kind} {word}" if kind != "untyped" else word
        size = f"{value:+d}" if value is not None else "an" if typed.startswith("item") else "a"
        reasons = [
            *([only] if only else []),
            *([f"only when {condition(rule['predicate'])}"] if settled is None else []),
            *([f"by an amount the record doesn't settle ({rule.get('value')})"] if value is None else []),
            *(["which is chosen for the item and not recorded"] if not statistics else []),
        ]
        notes.append(f"{source}: {size} {typed} to {to or 'a skill'}, {', '.join(reasons)}")
    return found, notes


def in_place_of_untrained(
    source: str, rules: Iterable[dict[str, Any]], level: int, holds: Callable[[Any], bool | None]
) -> tuple[list[Bonus], list[tuple[Bonus, str]]]:
    """The proficiency bonuses among some rule elements that replace the +0 of
    every untrained skill or weapon, and with a note, each that only may."""
    found: list[Bonus] = []
    notes: list[tuple[Bonus, str]] = []
    for rule in rules:
        selector = str(rule.get("selector"))
        attack = selector == _UNTRAINED_ATTACK
        if rule.get("key") != "FlatModifier" or rule.get("type") != "proficiency" or not (
            attack or selector in _UNTRAINED
        ):
            continue
        value = amount(rule.get("value"), level)
        left = [
            p for p in _given(listed(rule.get("predicate") or []), {"proficiency:untrained"})
            if p is not None and not (attack and p == {"not": "unarmed"})
        ]
        settled = holds(left)
        if value is None or value <= 0 or settled is False:
            continue
        bonus = Bonus(source, SKILLS if selector == "skill-check" else (selector,), "proficiency", value)
        if settled and selector in ("skill-check", _UNTRAINED_ATTACK):
            found.append(bonus)
            continue
        only = f", only when {condition(left)}" if left else ""
        what = "weapon" if attack else _UNTRAINED[selector]
        notes.append((bonus, f"{source}: a {value:+d} proficiency bonus in any untrained {what}{only}"))
    return found, notes


def attributes(
    source: str, rules: Iterable[dict[str, Any]], holds: Callable[[Any], bool | None], only: str = ""
) -> tuple[list[tuple[str, str]], list[str]]:
    """(statistic, attribute) for each attribute that some rule elements let a
    character use for a skill in place of its own, and a note on each that
    depends on something: "can use your Intelligence modifier in place of your
    Wisdom modifier for Medicine checks" (Officer's Medical Training)."""
    found: list[tuple[str, str]] = []
    notes: list[str] = []
    for rule in rules:
        selectors = listed(rule.get("selector"))
        # `strikes` reads those of an attack or its damage.
        if any(str(selector).endswith(("-damage", "-attack-roll")) for selector in selectors):
            continue
        settled = holds(rule.get("predicate"))
        # `class_dcs` reads the one on a class's own name.
        if rule.get("key") != "FlatModifier" or rule.get("type") != "ability" or settled is False or (
            settled and not statistics_of(selectors)
        ):
            continue
        if settled and not only:
            found += [(statistic, rule["ability"]) for statistic in statistics_of(selectors)]
            continue
        name = {short: name for name, short in m.ABILITY_KEYS.items()}[rule["ability"]].capitalize()
        conditions = [*([only] if only else []),
                      *([f"only when {condition(rule['predicate'])}"] if settled is None else [])]
        to = " and ".join(label(s) if statistics_of([s]) else str(s).replace("-", " ") for s in selectors)
        notes.append(f"{source}: can use {name} for {to}, {', '.join(conditions)}")
    return found, notes


def _patron_skill(held: passive_traits._Entries) -> str | None:
    """The skill of a witch's patron, which the patron's entry gives."""
    skills = {
        rule["value"] for rule in held.rules("ActiveEffectLike")
        if rule.get("path") == item_choices.PATRON_SKILL_PATH and rule.get("value") in SKILLS
    }
    return skills.pop() if len(skills) == 1 else None


def _with_choices(
    conn: sqlite3.Connection, character: dict[str, Any], held: passive_traits._Entries,
    entry: dict[str, Any], rules: list[dict[str, Any]], only: str,
) -> tuple[list[dict[str, Any]], list[str], list[OpenChoice]]:
    """An item's rule elements with the skills chosen for it in place, a note on
    each bonus whose skill isn't known, and those choices."""
    settled: list[dict[str, Any]] = []
    notes: list[str] = []
    open_: list[OpenChoice] = []
    allowed = item_choices.options(entry["slug"], entry["system"])
    for rule in rules:
        selector = str(rule.get("selector"))
        flag = item_choices.CHOSEN.fullmatch(selector)
        if rule.get("key") != "FlatModifier" or not (flag or selector == item_choices.PATRON_SKILL):
            settled.append(rule)
            continue
        value = amount(rule.get("value"), character.get("level") or 1)
        size = f"{value:+d}" if value is not None else "an"
        bonus = f"{entry['name']}: {size} {rule.get('type')} bonus to"
        after = f", {only}" if only else ""
        if not flag:
            if skill := _patron_skill(held):
                settled.append({**rule, "selector": skill})
            elif held.holds(rule.get("predicate")) is not False:
                notes.append(f"{bonus} your patron's skill, but which patron isn't recorded{after}")
            continue
        choices = allowed.get(flag[1], ())
        for said in entry.get("chosen") or [[]]:
            skill = item_choices.pick(choices, said)
            if not said and entry["slug"] in item_choices.DIVINE_SKILL:
                given = background_skills.deity_skills(conn, passive_traits._slug(character.get("deity") or ""))
                skill = given[0] if len(given) == 1 else None
            provided = item_choices.PROVIDED.get(entry["slug"])
            if skill:
                settled.append({**rule, "selector": skill})
                continue
            why = f"for which {', '.join(map(repr, said))} is recorded" if said else "which isn't recorded"
            notes.append(
                f"{bonus} the skill chosen for it, {why}{f' ({provided})' if provided else ''}: "
                f"{item_choices.how(choices)}{after}"
            )
            if not said and not only and value is not None:
                open_.append(OpenChoice(entry["slug"], choices, value))
    return settled, notes, open_


def _own_flags(
    rules: Iterable[dict[str, Any]], level: int, holds: Callable[[Any], bool | None]
) -> dict[str, int]:
    """The numbers an entry works out for its own other rule elements, which ask
    for them by name: "@actor.flags.system.scalyHideBonus"."""
    flags: dict[str, int] = {}
    for rule in rules:
        path, value = str(rule.get("path")), amount(rule.get("value"), level)
        if (
            rule.get("key") == "ActiveEffectLike" and rule.get("mode") == "upgrade" and path.startswith(_OWN_FLAG)
            and value is not None and holds(rule.get("predicate"))
        ):
            flags[f"@actor.{path}"] = max(value, flags.get(f"@actor.{path}", value))
    return flags


def _adds_to(rules: Iterable[dict[str, Any]]) -> set[str]:
    """What an entry's item bonus to AC is cumulative with."""
    found: set[str] = set()
    for rule in rules:
        if rule.get("key") == "AdjustModifier" and rule.get("mode") == "add" and "ac" in listed(rule.get("selector")):
            asked = json.dumps(rule.get("predicate"))
            found |= {slug for slug in (_CLOTHING, _BANDS) if rule.get("slug") == slug or f'"bonus:slug:{slug}"' in asked}
    return found


def _scales(
    bonuses: list[tuple[Bonus, set[str]]], found: list[Bonus], worn: worn_armor.Worn | None
) -> tuple[Bonus | None, list[Bonus]]:
    """(the best of the item bonuses to AC of an unarmored character's own body,
    that together with each thing it is cumulative with)."""
    together = []
    for own, adds_to in bonuses:
        if _BANDS in adds_to:
            together += [
                Bonus(f"{own.source} with {b.source}", ("ac",), "item", own.value + b.value)
                for b in found if b.slug == _BANDS and b.type == "item" and "ac" in b.statistics
            ]
        if _CLOTHING in adds_to and worn and worn.potency:
            together.append(Bonus(
                f"{own.source} with a +{worn.potency} armor potency rune", ("ac",), "item", own.value + worn.potency
            ))
    return max((own for own, _ in bonuses), key=lambda b: b.value, default=None), together


def _armor_runes(
    conn: sqlite3.Connection, character: dict[str, Any], worn: worn_armor.Worn | None
) -> list[dict[str, Any]]:
    """The entries of the property runes on worn armor, its own included."""
    slugs = worn.runes if worn else set()
    rows = conn.execute(
        f"SELECT name, slug, raw_json FROM entries WHERE pack = 'equipment' AND type = 'equipment' "
        f"AND slug IN ({','.join('?' for _ in slugs)})",
        sorted(slugs),
    )
    return [{**dict(r), "system": json.loads(r["raw_json"]).get("system") or {}} for r in rows]


def sources(
    conn: sqlite3.Connection, character: dict[str, Any], held: passive_traits._Entries,
    worn: worn_armor.Worn | None,
) -> Iterator[tuple[dict[str, Any], str, bool]]:
    """(entry, the condition on all it gives, whether it is gear) for all that
    can give a character bonuses: feats, features, and gear in use."""
    for entry in held.held.values():
        yield entry, "", False
    for entry, in_use in hit_points.worn(conn, worn_armor.settled(character, worn)):
        usage = str((entry["system"].get("usage") or {}).get("value") or "")
        if in_use and not usage.startswith((*_PART_OF_ANOTHER, *_FOR_AN_ANIMAL)):
            in_hand = (entry["type"] in ("weapon", "shield") or usage.startswith("held")) and not (
                item_choices.works_unheld(entry["system"])
            )
            yield entry, "only while held" if in_hand else "", True
    for entry in _armor_runes(conn, character, worn):
        yield entry, "", True


def _untrained_lores(character: dict[str, Any], found: list[Bonus]) -> list[str]:
    """What is said of a bonus to a Lore the character doesn't have: anyone can
    attempt an untrained check with one."""
    trained = {lore(row[0]) for row in character.get("lores") or [] if row and row[0]}
    return [
        f"{bonus.source}: {bonus.value:+d} {bonus.type} bonus to {label(statistic)}, in which the character is untrained"
        for bonus in found for statistic in bonus.statistics if statistic.endswith("-lore") and statistic not in trained
    ]


def derive(
    conn: sqlite3.Connection, character: dict[str, Any], held: passive_traits._Entries | None = None
) -> Bonuses:
    """What a Pathbuilder-shaped character's feats, features and gear give to
    everything but Speed."""
    held = held or passive_traits.recorded_entries(conn, character)
    level = character.get("level") or 1
    result = Bonuses()
    untrained: list[Bonus] = []
    maybe_untrained: list[tuple[Bonus, str]] = []
    scales: list[tuple[Bonus, set[str]]] = []
    worn = worn_armor.find(conn, character, held)
    armored = {"self:armored"} if worn and worn.armored else set()

    def holds(predicate: Any) -> bool | None:
        return held.holds(_given(predicate, armored, {"self:armored"} - armored))

    for entry, only, from_gear in sources(conn, character, held, worn):
        rules = [
            rule for rule in [*(entry["system"].get("rules") or []), *RULES_FROM_TEXT.get(entry["slug"], [])]
            if set(SPEEDS.values()).isdisjoint(statistics_of(listed(rule.get("selector"))))
        ]
        if from_gear:
            if entry["slug"] in FROM_TEXT:
                statistics, value = FROM_TEXT[entry["slug"]]
                if not any(set(statistics) <= set(statistics_of(listed(rule.get("selector")))) for rule in rules):
                    rules.append({"key": "FlatModifier", "selector": list(statistics), "type": "item", "value": value})
            rules, open_notes, open_choices = _with_choices(conn, character, held, entry, rules, only)
            result.not_counted += open_notes
            result.open_choices += open_choices
        if flags := _own_flags(rules, level, holds):
            rules = [{**rule, "value": flags.get(str(rule.get("value")), rule.get("value"))} for rule in rules]
        found, notes = modifiers(entry["name"], rules, level, holds, only, from_gear)
        if adds_to := _adds_to(rules):
            scales += [(b, adds_to) for b in found if b.type == "item" and "ac" in b.statistics]
        others, other_notes = attributes(entry["name"], rules, holds, only)
        for statistic, attribute in others:
            result.attributes.setdefault(statistic, []).append((attribute, entry["name"]))
        result.found += found
        result.not_counted += [*notes, *other_notes, *_untrained_lores(character, found)]
        # Of gear, only the Warrior's Training Ring has one.
        if not only:
            instead, may = in_place_of_untrained(entry["name"], rules, level, held.holds)
            untrained += instead
            maybe_untrained += may
        caps = [
            rule["value"] for rule in rules
            if rule.get("key") == "DexterityModifierCap" and isinstance(rule.get("value"), int)
            and not only and holds(rule.get("predicate"))
        ]
        result.dex_cap = min([*caps, *([] if result.dex_cap is None else [result.dex_cap])], default=None)
    result.scales, together = _scales(scales, result.found, worn)
    result.found += together
    for attack in (False, True):
        sure = [b for b in untrained if (_UNTRAINED_ATTACK in b.statistics) == attack]
        maybe = [(b, note) for b, note in maybe_untrained if (_UNTRAINED_ATTACK in b.statistics) == attack]
        if m.proficiency_level(character) is not None:
            best = max(sure, key=lambda b: b.value, default=None)
            if attack:
                result.untrained_weapons = best
            else:
                result.untrained = best
            result.not_counted += [note for bonus, note in maybe if not best or bonus.value > best.value]
            continue
        # The variant (GM Core pg. 85) takes level out of every proficiency
        # bonus and doesn't say what one that is only level is then worth.
        what = "with untrained weapons" if attack else "in untrained skills"
        result.not_counted += [
            f"{bonus.source}: a proficiency bonus {what} that goes by level, which Proficiency without "
            "Level gives no value for; they keep the variant's -2"
            for bonus in (*sure, *(bonus for bonus, _ in maybe))
        ]
    return result
