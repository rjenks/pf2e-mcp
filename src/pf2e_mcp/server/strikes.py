"""The attack modifier and damage of a character's Strikes, with what its class
features, feats, heritage, worn items and the weapon itself always add to them.

Read on every call, as `statistic_bonuses` does it for AC and skills, from the
rule elements of the entries a character holds: `FlatModifier` and `DamageDice`
for what is added, `AdjustModifier` and `DamageAlteration` for what changes
that ("This damage increases to 3 if you're a master"), `ItemAlteration` for a
larger damage die. Their conditions are settled for one Strike at a time, by
its weapon and by the character's rank with that weapon.

What only applies at times -- while raging, against an off-guard target, on a
critical hit -- isn't added. `Strikes.not_counted` has a line on each. What an
action does to the Strike that is part of it isn't there: that is what the
action is. Nor is what a stance or a spell gives, whose rules are in an effect
of its own, except to the attack that only the stance has.

Unarmed attacks are Strikes too (`unarmed_attacks`), and so is each usage of a
combination weapon, whether the record has a row for it or not.

Three things are in a Pathbuilder export already, and must not count twice:

- `die` has the die size after a feature such as Deific Weapon. So a die is
  only stepped up here if it is still the weapon's own.
- `damageBonus` is all that is added to the dice, attribute and weapon
  specialization included, as `attack` is the whole attack modifier. A fighter
  of 20th level with Strength +7, legendary, has 15; a thief with Dexterity +4
  has 4 with a rapier. The higher of that and what is worked out here is used,
  never both (`_use_stated`). A replayed document has 0 there.
- `extraDamage` has the dice of property runes, and conditional damage such as
  that of implement's empowerment. It is reported and not added.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Iterable, Iterator, Mapping

from . import passive_traits
from . import pf2e_math as m
from . import statistic_bonuses as bonuses
from . import weapon_ranks
from . import worn_armor

if TYPE_CHECKING:
    from . import unarmed_attacks

# PF2e's damage die ladder, for effects that step a die up.
DIE_LADDER = ("d4", "d6", "d8", "d10", "d12")
MELEE_USAGE = weapon_ranks.MELEE_USAGE
TYPE_BY_LETTER = {"B": "bludgeoning", "P": "piercing", "S": "slashing"}
_RANK_NAMES = {0: "untrained", 2: "trained", 4: "expert", 6: "master", 8: "legendary"}
_ATTRIBUTES = {short: name.capitalize() for name, short in m.ABILITY_KEYS.items()}

#: Entries whose rule elements don't say what their text does, with those that would.
CORRECTED: dict[str, list[dict[str, Any]]] = {
    # "You deal 2 additional damage with weapons bearing a striking rune. This
    # damage increases to 3 if the weapon bears a greater striking rune and 4 if
    # it bears a major striking rune." The rule gives 1 without any.
    "runic-optimization": [{
        "key": "FlatModifier", "selector": "weapon-damage", "slug": "runic-optimization",
        "value": "ternary(gte(@weapon.system.runes.striking,1),min(1+@weapon.system.runes.striking,4),0)",
    }],
    # "a +2 item bonus if you're at least 14th level, and a +3 item bonus if
    # you're at least 18th level". The rule has the last at 17th.
    "the-avalanche": [{
        "key": "FlatModifier", "selector": "damage", "slug": "the-avalanche", "type": "item",
        "predicate": ["item:damage:type:bludgeoning"],
        "value": "ternary(gte(@actor.level,18),3,ternary(gte(@actor.level,14),2,1))",
    }],
    # "Your [...] alchemical items that deal fire damage": the rule has it for every alchemical item.
    "burn-it": [{
        "key": "FlatModifier", "selector": "strike-damage", "slug": "burn-it-strike", "type": "status",
        "damageType": "fire", "predicate": ["item:trait:alchemical", "item:damage:type:fire"],
        "value": "max(floor(@weapon.level/4), 1)",
    }, {
        # "a +1 status bonus to any persistent fire damage you deal"
        "key": "FlatModifier", "selector": "strike-damage", "slug": "burn-it-persistent", "type": "status",
        "damageCategory": "persistent", "damageType": "fire", "predicate": ["item:damage:persistent:fire"], "value": 1,
    }],
}
#: Weapon traits that always change a Strike's numbers and aren't in the
#: weapon's rule elements. "A kickback weapon deals 1 additional damage with all
#: attacks. Firing a kickback weapon gives a -2 circumstance penalty to the
#: attack roll, but characters with a +2 or more Strength modifier ignore the
#: penalty" (Guns & Gears pg. 234).
_TRAIT_RULES: dict[str, list[dict[str, Any]]] = {
    "kickback": [
        {"key": "FlatModifier", "selector": "ranged-strike-damage", "slug": "kickback", "value": 1},
        {"key": "FlatModifier", "selector": "ranged-strike-attack-roll", "slug": "kickback", "type": "circumstance",
         "value": -2, "predicate": [{"lt": ["attribute:str:mod", 2]}]},
    ],
}

# The order in which adjustments of each mode apply, unless a rule has its own.
_PRIORITY = {"multiply": 10, "add": 20, "subtract": 30, "downgrade": 30, "upgrade": 40, "override": 50}
# What a weapon's own record settles: a name of these kinds that isn't among its
# atoms is false, where any other that isn't known is undecided.
_SETTLED = re.compile(
    r"item:(?:id|trait|group|category|base|slug|type|damage:type|damage:category|damage:persistent|proficiency:rank):.+"
    r"|item:(?:melee|ranged|thrown|thrown-melee|magical|alchemical)|unarmed|action:.+"
)
# Never at rest: they are about someone else, or about a state the record doesn't have.
_CHANGES = ("target:", "self:condition:", "self:effect:")
_FLAG = "flags.system."
_NAMED = re.compile(r"\{actor\|([\w.]+)\}")
_VALUE = re.compile(r"@[a-z][\w.]*\w")
_FIST = "xxxxxxFISTxxxxxx"
_ITSELF = re.compile(r"\{item\|_?id\}")


@dataclass(frozen=True)
class _Part:
    """Something in the attack modifier, or in the damage."""

    source: str
    value: int
    type: str = "untyped"
    slug: str = ""
    #: "spirit", "precision", "persistent acid"; empty for the weapon's own damage.
    kind: str = ""
    #: For dice, whose number is the `value`.
    die: str = ""
    #: What lets the character use an attribute.
    by: str = ""

    def __str__(self) -> str:
        size = f"{self.value}{self.die}" if self.die else f"{self.value:+d}"
        return " ".join(filter(None, (self.source, size, self.kind, f"({self.by})" if self.by else "")))


@dataclass
class Strike:
    #: The row of the record's `weapons`, and that whose runes this Strike has.
    weapon: dict[str, Any]
    runed: dict[str, Any]
    name: str
    #: The weapon's rules data; empty for one that isn't in it.
    system: dict[str, Any]
    level: int
    traits: list[str]
    category: str
    rank: int
    ranged: bool
    #: Whether it is the throw of a melee weapon.
    thrown: bool
    potency: int
    striking: int
    dice: int
    die: str
    damage_type: str
    stepped_by: str = ""
    attack_parts: list[_Part] = field(default_factory=list)
    damage_parts: list[_Part] = field(default_factory=list)
    #: What is so of this Strike, as conditions name it, and what isn't.
    atoms: set[str] = field(default_factory=set)
    not_so: set[str] = field(default_factory=set)
    #: False for an unarmed attack or a usage that the record has no row for.
    recorded: bool = True
    #: The fist with its usual statistics, but for runes, and without those too.
    plain_fist: bool = False
    ordinary: bool = False
    #: What else there is to say about it.
    note: str = ""

    @property
    def brief(self) -> str:
        """Its name in a note: without when the character has the attack."""
        return self.weapon["name"] if self.category == "unarmed" else self.name

    @property
    def attack(self) -> int:
        return sum(part.value for part in self.attack_parts)

    @property
    def damage(self) -> str:
        """"2d8+7 + 1d4 precision"."""
        flat = sum(p.value for p in self.damage_parts if not p.kind and not p.die)
        if self.die:
            text = f"{self.dice}{self.die}" + (f"{flat:+d}" if flat else "")
        else:
            text = str(self.dice + flat)
        extra: dict[tuple[str, str], int] = {}
        for part in self.damage_parts:
            if part.kind or part.die:
                extra[part.kind, part.die] = extra.get((part.kind, part.die), 0) + part.value
        return " + ".join([text, *(f"{n}{die} {kind}".strip() for (kind, die), n in extra.items() if n)])

    def report(self) -> dict[str, Any]:
        return {
            "name": self.name, "attack": self.attack, "damage": self.damage, "type": self.damage_type,
            "rank": self.rank,
            "attack_from": ", ".join(map(str, self.attack_parts)),
            "damage_from": ", ".join(map(str, self.damage_parts)),
            **({"die_from": self.stepped_by} if self.stepped_by else {}),
            **({"note": self.note} if self.note else {}),
        }


@dataclass
class Strikes:
    rows: list[Strike]
    not_counted: list[str]

    def report(self) -> dict[str, Any]:
        return {"attacks": [row.report() for row in self.rows], "not_counted": self.not_counted}


def step_die(die: str) -> str:
    try:
        return DIE_LADDER[min(DIE_LADDER.index(die) + 1, len(DIE_LADDER) - 1)]
    except ValueError:
        return die


def own_runes_only(weapon: dict[str, Any]) -> dict[str, Any]:
    """A weapon that doubling rings copy runes onto, with only the runes etched
    on it: those `ownRunes` and `ownPotency` record."""
    own = [m.rune_slug(rune) for rune in weapon.get("ownRunes") or []]
    return {"pot": weapon.get("ownPotency") or m.rune_tier("weapon-potency", own), "runes": own}


def find(conn: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    """The rules entry of a weapon by its recorded name, in any of the spellings
    a record may have. The melee usage of a combination weapon is a weapon with
    the statistics of that usage."""
    base = name.removesuffix(MELEE_USAGE)
    for spelling in passive_traits.name_variants(base):
        row = conn.execute(
            "SELECT id, name, slug, raw_json FROM entries WHERE name = ? COLLATE NOCASE AND pack = 'equipment' "
            "ORDER BY type != 'weapon' LIMIT 1", (spelling[0],),
        ).fetchone()
        if row:
            break
    else:
        return None
    system = json.loads(row["raw_json"]).get("system") or {}
    if base != name:
        system = weapon_ranks.melee_usage(system) or system
    return {"id": row["id"], "name": row["name"], "slug": row["slug"], "system": system}


# ------------------------------------------------------------------ conditions

class _Conditions:
    """What the record settles of a rule's conditions, for one Strike."""

    def __init__(
        self, held: passive_traits._Entries, entries: list[dict[str, Any]], abilities: Mapping[str, int],
        proficiencies: Mapping[str, Any],
    ):
        self.held = held
        self.abilities = abilities
        self.proficiencies = proficiencies
        self.options: set[str] = set()
        #: What asks about a choice on record: false unless it is among `options`.
        self.settled: tuple[str, ...] = ()
        #: What the player switches on, by the prefixes of the options.
        self.toggles: set[str] = set()
        self.flags: dict[str, int] = {}
        for entry in entries:
            for rule in entry["system"].get("rules") or []:
                if rule.get("key") == "RollOption" and rule.get("option"):
                    if rule.get("toggleable"):
                        self.toggles.add(str(rule["option"]))
                    elif not rule.get("suboptions") and held.holds(rule.get("predicate")):
                        self.options.add(str(rule["option"]))
                path = str(rule.get("path"))
                if rule.get("key") == "ActiveEffectLike" and path.startswith(_FLAG) and held.holds(rule.get("predicate")):
                    value = bonuses.amount(rule.get("value"), held.level)
                    if value is not None:
                        self.flags[f"@actor.{path}"] = max(value, self.flags.get(f"@actor.{path}", value))

    def _number(self, name: Any, strike: Strike) -> int | None:
        if isinstance(name, int):
            return name
        parts = str(name).split(":")
        match parts:
            case ["self", "level"]:
                return self.held.level
            case ["item", "level"]:
                return strike.level
            case ["item", "proficiency", "rank"]:
                return strike.rank // 2
            case ["item", "damage", "die", "faces"]:
                return int(strike.die[1:]) if strike.die else None
            case ["attribute", ability, "mod"]:
                return m.ability_mod(self.abilities.get(ability, 10))
            case ["skill", skill, "rank"]:
                return (self.proficiencies.get(skill) or 0) // 2
        return None

    def holds(self, predicate: Any, strike: Strike, assumed: frozenset[str] = frozenset(), rest: bool = True) -> bool | None:
        """Whether it holds, None if that depends on something else. `rest` has
        everything a player switches on switched off, and `assumed` is taken
        to hold."""
        def each(parts: Iterable[Any]) -> list[bool | None]:
            return [self.holds(part, strike, assumed, rest) for part in parts]

        def invert(value: bool | None) -> bool | None:
            return None if value is None else not value

        if predicate is None:
            return True
        if isinstance(predicate, list) or isinstance(predicate, dict) and "and" in predicate:
            found = each(predicate if isinstance(predicate, list) else predicate["and"])
            return False if False in found else None if None in found else True
        if isinstance(predicate, dict) and len(predicate) == 1:
            [(op, value)] = predicate.items()
            if op in ("or", "nor"):
                found = each(value)
                either = True if True in found else None if None in found else False
                return either if op == "or" else invert(either)
            if op in ("not", "nand"):
                return invert(self.holds(value, strike, assumed, rest))
            if op in ("gte", "gt", "lte", "lt", "eq"):
                left, right = (self._number(side, strike) for side in value)
                return None if left is None or right is None else bool(bonuses.amount(f"{op}({left},{right})", 1))
            return None
        if not isinstance(predicate, str):
            return None
        if predicate in strike.atoms or predicate in self.options or predicate in assumed:
            return True
        if predicate in strike.not_so or self.settled and predicate.startswith(self.settled) or _SETTLED.fullmatch(predicate) and "{" not in predicate:
            return False
        if any(predicate == toggle or predicate.startswith(f"{toggle}:") for toggle in self.toggles):
            return False if rest else None
        if predicate.startswith(_CHANGES):
            return None
        return self.held.holds(predicate)

    def undecided(self, predicate: Any, strike: Strike) -> list[Any]:
        """The parts of a condition that the record leaves open, in the order they are in."""
        if self.holds(predicate, strike, rest=False) is not None:
            return []
        if isinstance(predicate, list) or isinstance(predicate, dict) and "and" in predicate:
            parts = predicate if isinstance(predicate, list) else predicate["and"]
            return [open_ for part in parts for open_ in self.undecided(part, strike)]
        if isinstance(predicate, dict) and "or" in predicate:
            either = [self.undecided(part, strike) for part in predicate["or"]]
            return [{"or": [part[0] if len(part) == 1 else {"and": part} for part in either if part]}]
        return [predicate]

    def amount(self, value: Any, strike: Strike) -> int | None:
        """A rule's value, with what it asks of the character and the weapon."""
        known = {
            "@weapon.system.damage.dice": strike.dice, "@weapon.system.runes.striking": strike.striking,
            "@weapon.system.runes.potency": strike.potency, "@weapon.flags.system.attackItemBonus": strike.potency,
            "@weapon.level": strike.level, "@item.level": strike.level, **self.flags,
            **{f"@actor.abilities.{short}.mod": m.ability_mod(self.abilities.get(short, 10)) for short in _ATTRIBUTES},
        }

        def number(match: re.Match[str]) -> str:
            if skill := re.fullmatch(r"@actor\.(?:system\.)?skills\.(\w+)\.rank", match[0]):
                return str((self.proficiencies.get(skill[1]) or 0) // 2)
            return str(known.get(match[0], match[0]))

        return bonuses.amount(value if isinstance(value, int) else _VALUE.sub(number, str(value)), self.held.level)

    def text(self, value: Any) -> str:
        """A rule's text, with the numbers it names: "d{actor|flags.system.sneakAttackDamage.faces}"."""
        return _NAMED.sub(lambda match: str(self.flags.get(f"@actor.{match[1]}", match[0])), str(value or ""))


_OWN_CONDITION = "when it applies"
_COMPARED = {"gte": "at least", "gt": "above", "lte": "at most", "lt": "below"}
#: What a name in a condition is about, by how it begins.
_WORDS = (
    ("self:effect:", "during {}"), ("self:condition:", "while {}"), ("target:condition:", "against a target that is {}"),
    ("target:mark:", "against the target of {}"), ("target:trait:", "against a target with the {} trait"),
    ("target:mode:", "against a target that is {}"),
    ("check:substitution:", "with {}"), ("check:outcome:", "on a {}"), ("terrain:", "in terrain: {}"),
    ("item:", "with the weapon it is for"), ("divine-spark:", "while it has your divine spark"),
)
#: Conditions whose names don't say enough.
_SAID = {
    "draconic-rage": "in a draconic rage", "spirit-rage": "in a spirit rage", "rotting-rage": "in a rotting rage",
    "wooden-rage": "in a wooden rage",
    # "when you use Quick-Tempered, the first Strike you make during your first
    # turn deals additional damage equal to your Rage damage" (Mighty Rage)
    "mighty-rage-attack": "for the first Strike after Quick-Tempered",
    "guards-fury-adjacent": "next to your designated ally",
    "barrows-edge:target-below-half": "against a creature below half its Hit Points",
    "oath-of-the-slayer-double": "once the target has triggered your champion's reaction",
    # "against creatures you have witnessed Casting a Spell within the last hour" (Superstition Instinct)
    "target:caster": "against a creature seen Casting a Spell",
    "item:oversized": "with an oversized weapon",
}
_TIMES = {2: "doubled", 3: "tripled"}


def _words(predicate: Any, slug: str) -> str:
    """What is left open of a condition of the entry `slug`, in words."""
    if isinstance(predicate, dict) and len(predicate) == 1:
        [(op, value)] = predicate.items()
        if op in ("or", "and"):
            return f" {op} ".join(dict.fromkeys(_words(part, slug) for part in value))
        if op in ("not", "nor", "nand"):
            said = _words(value if op == "not" else {"or" if op == "nor" else "and": value}, slug)
            denied = re.sub(r"^against a target that is\b", "against a target that isn't", said)
            return denied if denied != said else f"when not {said}"
        name = str(value[0]).rsplit(":", 1)[-1].replace("-", " ")
        return f"when {name} is {_COMPARED.get(op, op)} {value[1]}"
    if isinstance(predicate, list):
        return _words({"and": predicate}, slug)
    name = re.sub(r"\{.+?\}", "chosen", str(predicate))
    if name in _SAID:
        return _SAID[name]
    if name == slug or name.startswith((f"{slug}:", f"{slug}-")):
        return _OWN_CONDITION
    said = name.rsplit(":", 1)[-1]
    if "condition:" not in name:  # off-guard
        said = said.replace("-", " ")
    for prefix, words in _WORDS:
        if name.startswith(prefix):
            return words.format(said)
    return f"with {name.replace(':', ' ').replace('-', ' ')}"


# --------------------------------------------------------- what applies to one Strike

def _selectors(strike: Strike, slug: str, giver: str) -> tuple[set[str], set[str]]:
    """The names that a rule can have for this Strike's (damage, attack roll).
    `giver` is the slug of the entry that it comes from: the weapon's own, or
    what gives an unarmed attack."""
    way = "ranged" if strike.ranged else "melee"
    kind = "unarmed" if strike.category == "unarmed" else "weapon"
    base = strike.system.get("baseItem") or slug
    names = {slug, base, _itself(giver), *([group] if (group := strike.system.get("group")) else [])}
    damage = {
        "damage", "strike-damage", "attack-damage", f"{way}-damage", f"{way}-strike-damage", f"{kind}-damage",
        *(f"{name}{part}-damage" for name in (slug, base, _itself(giver)) for part in ("", "-base")),
        f"{group}-weapon-group-damage", f"{group}-group-damage",
    }
    attack = {
        "attack", "attack-roll", "strike-attack-roll", f"{way}-attack-roll", f"{way}-strike-attack-roll",
        f"{kind}-attack-roll", *(f"{name}-attack{end}" for name in names for end in ("", "-roll")),
        f"{group}-group-attack-roll", f"{group}-weapon-group-attack-roll",
    }
    return damage, attack


def _atoms(strike: Strike, slug: str, favored: Iterable[str]) -> set[str]:
    atoms = weapon_ranks._weapon_atoms(slug, {**strike.system, "category": strike.category}, favored)
    atoms.discard("item:melee")
    lasting = (strike.system.get("damage") or {}).get("persistent")
    hands = next((atom[-1] for atom in atoms if atom.startswith("item:usage:hands:")), None)
    thrown = strike.thrown or strike.ranged and any(t.startswith("thrown") for t in strike.traits)
    return atoms | {
        "item:equipped", "action:strike", f"item:proficiency:rank:{strike.rank // 2}",
        "item:ranged" if strike.ranged else "item:melee", *(f"item:trait:{t}" for t in strike.traits),
        *(["item:thrown"] if thrown else []), *(["item:thrown-melee"] if strike.thrown else []),
        *([f"item:hands-held:{hands}"] if hands else []), *(["unarmed"] if strike.category == "unarmed" else []),
        *([f"item:damage:die:faces:{strike.die[1:]}"] if strike.die else []),
        *(["item:magical"] if strike.potency or "magical" in strike.traits else []),
        *([f"item:damage:type:{strike.damage_type}"] if strike.damage_type else []),
        *([f"item:damage:persistent:{lasting.get('type')}"] if lasting else []),
        *(["item:damage:category:physical"] if strike.damage_type in TYPE_BY_LETTER.values() else []),
    }


def _itself(slug: str) -> str:
    """What stands for the entry `slug`, not to be taken for an attack of that name."""
    return f"entry-{slug}"


@dataclass
class _Rule:
    entry: dict[str, Any]
    rule: dict[str, Any]
    #: What else has to be so for all that the entry gives.
    only: str = ""

    def __post_init__(self) -> None:
        # `{item|_id}` is the entry itself, or what it gives an attack with.
        if "{item|" in (text := json.dumps(self.rule)):
            self.rule = json.loads(_ITSELF.sub(_itself(self.entry["slug"]), text))

    @property
    def source(self) -> str:
        name = re.sub(r"^(?:Stance|Effect): ", "", self.entry["name"])
        return m.strip_trailing_parenthetical(name) or name

    def selects(self, names: set[str]) -> bool | None:
        """None if it is for a weapon chosen in the entry, which isn't known here."""
        listed = [*bonuses.listed(self.rule.get("selector") or []), *bonuses.listed(self.rule.get("selectors") or [])]
        if not names.isdisjoint(listed):
            return True
        return None if any(re.fullmatch(r"\{actor\|.+\}-damage", str(name)) for name in listed) else False


def _kind(rule: Mapping[str, Any], strike: Strike) -> str:
    """The kind of damage a rule adds, if not just more of the weapon's own."""
    category = str(rule.get("damageCategory") or rule.get("category") or "")
    type_ = str(rule.get("damageType") or "")
    named = "" if type_ == strike.damage_type else "chosen" if "{" in type_ else type_
    return " ".join(filter(None, (category, named)))


def _alter(value: float, mode: str, by: int) -> float:
    return {
        "multiply": value * by, "add": value + by, "subtract": value - by, "override": by,
        "upgrade": max(value, by), "downgrade": min(value, by),
    }.get(mode, value)


#: (source, condition, whether it is of the attack) -> {(what is given, what
#: else it can be): names of the Strikes}.
_Notes = dict[tuple[str, str, bool], dict[tuple[str, str], list[str]]]


class _Reader:
    """Reads the rules on one Strike, keeping what isn't added to it."""

    def __init__(self, conditions: _Conditions, rules: list[_Rule], notes: _Notes):
        self.conditions = conditions
        self.rules = rules
        self.notes = notes

    def of(self, *keys: str) -> Iterator[_Rule]:
        return (rule for rule in self.rules if rule.rule.get("key") in keys)

    def tag(self, strike: Strike) -> None:
        """The tags that features put on weapons: "sneak-attack" on one that can deal it."""
        found: dict[str, list[bool | None]] = {}
        for rule in self.of("ItemAlteration"):
            change = rule.rule
            if (change.get("itemType"), change.get("property"), change.get("mode")) == ("weapon", "other-tags", "add"):
                verdict = self.conditions.holds(change.get("predicate"), strike)
                found.setdefault(f"item:tag:{change.get('value')}", []).append(verdict)
        strike.atoms |= {tag for tag, verdicts in found.items() if True in verdicts}
        strike.not_so |= {tag for tag, verdicts in found.items() if set(verdicts) == {False}}

    def _adjust(
        self, part: _Part, names: set[str], strike: Strike, assumed: frozenset[str] = frozenset(),
        also: Iterable[_Rule] = (),
    ) -> _Part | None:
        """`part` with what changes it; None if it is suppressed. The rules in
        `also` are taken to apply."""
        value: float = part.value
        found = []
        for rule in self.of("AdjustModifier"):
            change = rule.rule
            if change.get("slug") != part.slug or not part.slug or not rule.selects(names) or rule.only:
                continue
            if any(rule is each for each in also) or self.conditions.holds(change.get("predicate"), strike, assumed):
                found.append((change.get("priority", _PRIORITY.get(change.get("mode"), 0)), rule))
        for _, rule in sorted(found, key=lambda pair: pair[0]):
            if rule.rule.get("suppress"):
                return None
            by = rule.rule.get("value")
            by = by if isinstance(by, float) else self.conditions.amount(by, strike)
            if by is None:
                continue
            changed = _alter(value, str(rule.rule.get("mode")), by)
            # "Your damage from weapon specialization increases to 4": it is by that feature then.
            if changed != value and "relabel" in rule.rule:
                part = replace(part, source=rule.source)
            value = changed
        return replace(part, value=int(value // 1))

    def _at_times(
        self, part: _Part, names: set[str], strike: Strike, assumed: frozenset[str]
    ) -> tuple[_Part | None, str]:
        """`part` as it normally is, and what else it can be, by condition:
        Rage's +2, and "+16 in a draconic rage"."""
        normal: list[_Rule] = []
        others: dict[str, tuple[list[Any], list[_Rule]]] = {}
        for rule in self.of("AdjustModifier"):
            predicate = rule.rule.get("predicate")
            if not part.slug or rule.rule.get("slug") != part.slug or not rule.selects(names) or rule.only:
                continue
            if self.conditions.holds(predicate, strike, assumed, rest=False) is not None:
                continue
            open_ = [each for each in self.conditions.undecided(predicate, strike) if str(each) not in assumed]
            if all(isinstance(each, dict) and "not" in each for each in open_):
                normal.append(rule)  # "against a target that isn't a spellcaster"
            else:
                others.setdefault(json.dumps(open_), (open_, []))[1].append(rule)
        usual = self._adjust(part, names, strike, assumed, normal)
        if not usual:
            return None, ""
        said, most = [], 0
        for open_, rules in others.values():
            changed = self._adjust(part, names, strike, assumed, [*normal, *rules])
            if not changed or changed.value == usual.value:
                continue
            if any(isinstance(each, dict) for each in open_):
                most = max(most, changed.value)  # too much for few words: Lifeblood's Call
                continue
            times = _TIMES.get(rules[0].rule.get("value")) if rules[0].rule.get("mode") == "multiply" else None
            when = " and ".join(dict.fromkeys(_words(each, "") for each in open_))
            said.append((bool(times), changed.value, f"{times or f'{changed.value:+d}'} {when}"))
        more = [f"up to {most:+d}, see its text"] if most > usual.value else []
        return usual, ", ".join([*(text for *_, text in sorted(said)), *more])

    def _alter_dice(
        self, part: _Part, names: set[str], strike: Strike, assumed: frozenset[str] = frozenset()
    ) -> _Part:
        """`part` with a number or size of dice that something changes."""
        for rule in self.of("DamageAlteration"):
            change = rule.rule
            about = frozenset({*assumed, f"dice:slug:{part.slug}"})
            asked = json.dumps(change.get("predicate"))
            if not part.slug or change.get("slug") != part.slug and f'"dice:slug:{part.slug}"' not in asked:
                continue
            if not rule.selects(names) or not self.conditions.holds(change.get("predicate"), strike, about):
                continue
            by = self.conditions.amount(change.get("value"), strike)
            if change.get("property") == "dice-faces":
                part = replace(part, die=f"d{by}" if by else step_die(part.die))
            elif change.get("property") == "dice-number" and by is not None:
                part = replace(part, value=int(_alter(part.value, str(change.get("mode")), by)))
        return part

    def _note(
        self, rule: _Rule, given: str, when: list[Any], attack: bool, strike: Strike, others: str = ""
    ) -> None:
        conditions = [*([rule.only] if rule.only else []), *(_words(part, str(rule.entry["slug"])) for part in when)]
        if rule.rule.get("critical") is True:
            conditions.append("on a critical hit")
        if len(set(conditions)) > 1:
            conditions = [c for c in conditions if c != _OWN_CONDITION]
        key = (rule.source, " and ".join(dict.fromkeys(conditions)), attack)
        names = self.notes.setdefault(key, {}).setdefault((given, others), [])
        if strike.brief not in names:
            names.append(strike.brief)

    def _of_its_own_use(self, rule: _Rule, when: list[Any]) -> bool:
        """Whether it is about the Strike that is part of what the entry has the
        character do: Vicious Swing's extra die is in no other."""
        system = rule.entry["system"]
        if (system.get("actionType") or {}).get("value") in (None, "passive"):
            return False
        switches = [r for r in system.get("rules") or [] if r.get("key") == "RollOption" and r.get("toggleable")]
        own = {str(rule.entry["slug"]), *(str(switch.get("option")) for switch in switches)}
        return any(isinstance(part, str) and part.startswith(tuple(own)) for part in when)

    def parts(self, strike: Strike, names: set[str], attack: bool, attribute: _Part) -> list[_Part]:
        """What the rules always add to the attack roll or damage of a Strike,
        and any other attribute it can use than the `attribute` it has."""
        found: list[_Part] = []
        for rule in self.of("FlatModifier", *([] if attack else ["DamageDice"])):
            given, selected = rule.rule, rule.selects(names)
            dice = given["key"] == "DamageDice"
            predicate = given.get("predicate")
            # A proficiency bonus is `untrained_weapons`' to read, and a die's size `resize`'s.
            if selected is False or given.get("type") == "proficiency" or dice and given.get("override"):
                continue
            if self.conditions.holds(predicate, strike, rest=False) is False:
                continue
            ability = given.get("ability") if given.get("type") == "ability" else None
            number = given.get("diceNumber", 1) if dice else given.get("value")
            if ability:
                number = f"@actor.abilities.{ability}.mod"
            die = (self.conditions.text(given.get("dieSize")) or strike.die) if dice else ""
            value = self.conditions.amount(number, strike)
            if dice and die not in (*DIE_LADDER, ""):
                value = None
            part = _Part(
                _ATTRIBUTES[ability] if ability else rule.source, value or 0, str(given.get("type") or "untyped"),
                str(given.get("slug") or ""), "" if attack else _kind(given, strike), die, rule.source if ability else "",
            )
            change = self._alter_dice if dice else self._adjust
            always = self.conditions.holds(predicate, strike) and selected and not rule.only and not given.get("critical")
            if always and value is not None:
                adjusted = change(part, names, strike)
                if adjusted and adjusted.value:
                    found.append(adjusted)
                continue
            when = self.conditions.undecided(predicate, strike)
            if self._of_its_own_use(rule, when):
                continue
            assumed, others = frozenset(part for part in when if isinstance(part, str)), ""
            if ability:
                if value is None or value <= attribute.value:
                    continue
                size = f"{_ATTRIBUTES[ability]} {value:+d} instead of {attribute.source} {attribute.value:+d}"
            elif value is not None:
                if dice:
                    changed = self._alter_dice(part, names, strike, assumed)
                else:
                    changed, others = self._at_times(part, names, strike, assumed)
                if not changed or not changed.value:
                    continue
                size = str(replace(changed, source="", kind="", by="")).strip()
                if dice and not given.get("dieSize"):
                    size = f"{changed.value} more weapon {'die' if changed.value == 1 else 'dice'} of"
            else:
                size = "more"
            if selected is None:
                when = ["item:", *when]
            what = f"{'in' if ability else 'to'} attack rolls" if attack else f"{part.kind} damage".strip()
            self._note(rule, f"{size} {what}", when, attack, strike, others)
        return found

    def _altered(self, strike: Strike, giver: str, *properties: str) -> Iterator[_Rule]:
        """The rules that change one of the `properties` of an unarmed attack."""
        found = []
        for rule in self.of("ItemAlteration", "AdjustStrike"):
            change = rule.rule
            if change.get("property") not in properties or change.get("itemType", "weapon") != "weapon" or rule.only:
                continue
            item = change.get("itemId")
            if item and item != _itself(giver) and not (item == _FIST and strike.system.get("baseItem") == "fist"):
                continue
            if all(self.conditions.holds(change.get(key), strike) for key in ("predicate", "definition")):
                found.append((change.get("priority", _PRIORITY.get(change.get("mode"), 0)), rule))
        return (rule for _, rule in sorted(found, key=lambda pair: pair[0]))

    def improve(self, strike: Strike, giver: str) -> None:
        """The runes and traits that something else gives to an unarmed attack."""
        for rule in self._altered(strike, giver, "runes-potency", "runes-striking"):
            tier = self.conditions.amount(rule.rule.get("value"), strike) or 0
            if rule.rule["property"] == "runes-potency":
                strike.potency = max(strike.potency, tier)
            else:
                strike.striking = max(strike.striking, tier)
                strike.dice = max(strike.dice, 1 + strike.striking)
        traits = [*strike.traits]
        for rule in self._altered(strike, giver, "traits", "weapon-traits"):
            trait = str(rule.rule.get("value"))
            if rule.rule.get("mode") == "remove":
                traits = [t for t in traits if t != trait]
            elif "{" not in trait and trait not in traits:
                traits.append(trait)
        strike.traits = sorted(traits)

    def resize(self, strike: Strike, names: set[str], slug: str, giver: str) -> None:
        """Steps the damage die up for whatever makes it larger. "You can't
        increase your weapon damage die size more than once" (Player Core pg. 406)."""
        for rule in self.of("ItemAlteration", "DamageDice"):
            change, override = rule.rule, rule.rule.get("override") or {}
            if change["key"] == "ItemAlteration":
                item = change.get("itemId")
                if change.get("property") != "damage-dice-faces" or change.get("mode") == "downgrade":
                    continue
                if item == _FIST and slug != "fist" or item == _itself(rule.entry["slug"]) != _itself(giver):
                    continue
                size, chosen = change.get("value"), bool(item) and item not in (_FIST, _itself(giver))
            elif override.get("upgrade") or override.get("dieSize"):
                if not rule.selects(names):
                    continue
                size, chosen = str(override.get("dieSize") or "").removeprefix("d"), False
            else:
                continue
            settled = self.conditions.holds(change.get("predicate"), strike)
            if settled and not chosen and not rule.only:
                larger = f"d{size}" if size else step_die(strike.die)
                if larger != strike.die:
                    strike.die, strike.stepped_by = larger, rule.source
                    return
            elif chosen and strike.category != "unarmed":
                self._note(rule, "a larger damage die", ["item:"], False, strike)


def _lines(notes: _Notes, every: set[str]) -> list[str]:
    """The notes, one for each thing that gives something at times. `every` has
    the names of all Strikes, which one that it always applies to doesn't list."""
    by_source: dict[str, list[str]] = {}
    for (source, when, _), given in notes.items():
        said = []
        for (what, others), names in given.items():
            about = "" if len(given) == 1 and set(names) == every else ", ".join(names)
            aside = "; ".join(filter(None, (about, others)))
            said.append(f"{what} ({aside})" if aside else what)
        text = ", ".join(said) + (f" {when}" if when else "")
        if text not in by_source.setdefault(source, []):
            by_source[source].append(text)
    return [f"{source}: {'; '.join(texts)}" for source, texts in by_source.items()]


# ---------------------------------------------------------------------- the rows

def _rows(
    weapon: dict[str, Any], entry: dict[str, Any] | None, proficiencies: Mapping[str, Any],
    ranks: Mapping[str, int],
) -> list[Strike]:
    """The Strikes with one weapon, without their modifiers. A melee weapon with
    a `thrown-N` trait gives two: thrown, it is a ranged attack, so on
    Dexterity. One with a range of its own (Javelin) is a ranged weapon."""
    system = (entry or {}).get("system") or {}
    data = system.get("damage") or {}
    traits = sorted(str(t) for t in (system.get("traits") or {}).get("value") or [])
    category = weapon.get("prof") or "simple"
    ranged = bool(system.get("range"))
    letter = str(weapon.get("damageType") or "").upper()[:1]
    type_ = str(data.get("damageType") or "")
    if letter and type_[:1].upper() != letter:
        type_ = TYPE_BY_LETTER.get(letter, letter)
    bomb = system.get("group") == "bomb"
    # A weapon of flat damage, such as a blowgun, has a d4 in a replayed document.
    no_die = bool(data) and not data.get("die") and weapon.get("die") in (None, "", "d4")

    def strike(name: str, runed: dict[str, Any], own: bool, ranged: bool, thrown: bool) -> Strike:
        potency, striking = m.recorded_rune(runed, "weapon-potency"), m.recorded_rune(runed, "striking")
        if own:
            potency = max(potency, m.built_in_rune(system, "potency"))
            striking = max(striking, m.built_in_rune(system, "striking"))
        # Ghosthand's Comet deals 5d8, one die more than its major striking rune gives.
        dice = max(1 + striking, data.get("dice") or 0 if own else 0)
        if bomb:
            # Its item bonus and dice are the bomb's own: "The bomb deals 3d8 fire damage".
            potency = max(potency, (system.get("bonus") or {}).get("value") or 0)
            dice = data.get("dice") or 0
        return Strike(
            weapon, runed, name, system, (system.get("level") or {}).get("value") or 0,
            traits, category, max(proficiencies.get(category) or 0, ranks.get(weapon["name"], 0)), ranged, thrown,
            potency, striking, dice, "" if no_die else weapon.get("die") or "d4", type_,
        )

    borrowed = bool(weapon.get("runesFrom"))
    # Doubling rings suppress the weapon's own fundamental runes, even a
    # specific weapon's (AoN Equipment.aspx?ID=3079).
    rows = [strike(weapon["name"], weapon, not borrowed, ranged, False)]
    if any(t.startswith("thrown") for t in traits) and not ranged:
        distance = next((t[7:] for t in traits if t.startswith("thrown-") and t[7:].isdigit()), None)
        # "The benefit doesn't apply to thrown attacks" (Doubling Rings), which leaves its own runes.
        runed = own_runes_only(weapon) if borrowed else weapon
        name = f"{weapon['name']} (thrown {distance} ft.)" if distance else f"{weapon['name']} (thrown)"
        rows.append(strike(name, runed, True, True, True))
    return rows


def _base_parts(strike: Strike, abilities: Mapping[str, int], proficiency: int) -> tuple[list[_Part], list[_Part]]:
    """The attribute, proficiency and runes in (the attack modifier, the damage).

    The two use an attribute each. An attack roll has Dexterity if it is ranged,
    a throw included, the better of the two with a finesse weapon, and Strength
    otherwise. Damage has Strength for melee and thrown weapons, half of it for a
    propulsive one (all of it if negative), and nothing for other ranged ones."""
    str_mod, dex_mod = m.ability_mod(abilities["str"]), m.ability_mod(abilities["dex"])
    dexterity = strike.ranged or "finesse" in strike.traits and dex_mod > str_mod
    attack = [
        _Part(_ATTRIBUTES["dex" if dexterity else "str"], dex_mod if dexterity else str_mod, "ability"),
        _Part(_RANK_NAMES.get(strike.rank, "proficiency"), proficiency, "proficiency"),
        _Part("item bonus" if strike.system.get("group") == "bomb" else "potency rune", strike.potency, "item"),
    ]
    damage = []
    if not strike.ranged or any(t.startswith("thrown") for t in strike.traits):
        damage.append(_Part(_ATTRIBUTES["str"], str_mod, "ability"))
    elif "propulsive" in strike.traits:
        damage.append(_Part("half Strength" if str_mod > 0 else _ATTRIBUTES["str"], str_mod // 2 if str_mod > 0 else str_mod,
                            "ability"))
    return attack, damage


def _settled(parts: Iterable[_Part]) -> list[_Part]:
    """Those that apply together. Of the attributes the best is used: "you can
    add your Dexterity modifier to the damage roll instead of your Strength
    modifier" (Thief). Of other types, the highest bonus and worst penalty.
    One feature gained twice, by its slug, counts once."""
    kept: dict[Any, _Part] = {}
    for index, part in enumerate(parts):
        if part.die:
            key: Any = ("dice", part.slug or index, part.kind)
        elif part.type == "untyped":
            key = ("untyped", part.slug or index, part.kind)
        else:
            key = (part.type, part.type != "ability" and part.value < 0)
        size = (lambda n: n) if part.type == "ability" else abs
        if key not in kept or size(part.value) > size(kept[key].value):
            kept[key] = part
    return [part for part in kept.values() if part.value]


def _use_stated(strike: Strike) -> None:
    """Adds what a Pathbuilder export has over the parts found here: `attack` is
    the whole attack modifier, and `damageBonus` all that is added to the dice.
    Only exports have an `attack`; elsewhere the other is a placeholder.

    Of a weapon that isn't in the rules data, such as a stance's unarmed attack,
    the traits aren't known here, so the export's numbers are used as they are."""
    attack, damage = strike.weapon.get("attack"), strike.weapon.get("damageBonus")
    if strike.thrown or not isinstance(attack, int) or not isinstance(damage, int):
        return
    more = damage - sum(p.value for p in strike.damage_parts if not p.die and not p.kind)
    if more > 0 or more and not strike.system:
        strike.damage_parts.append(_Part("stated in the export", more))
    if not strike.system and attack != strike.attack:
        strike.attack_parts.append(_Part("stated in the export", attack - strike.attack))


def _actions(conn: sqlite3.Connection, held: passive_traits._Entries) -> list[dict[str, Any]]:
    """The actions that what the character has gives. Rage's is where its damage is."""
    uuids = {str(rule.get("uuid")) for rule in held.rules("GrantItem")}
    ids = sorted(uuid.rpartition(".")[2] for uuid in uuids if ".actionspf2e." in uuid)
    return [
        {**dict(row), "system": json.loads(row["raw_json"]).get("system") or {}}
        for row in conn.execute(
            f"SELECT id, name, slug, type, raw_json FROM entries WHERE id IN ({','.join('?' for _ in ids)})", ids
        )
    ] if ids else []


def placeholder(system: dict[str, Any]) -> Strike:
    """A Strike to settle conditions with that are about the character only."""
    return Strike({}, {}, "", system, 0, [], "unarmed", 0, False, False, 0, 0, 1, "d4", "")


@dataclass
class _Row:
    """What there is to attack with: a row of the record, or one to go with it."""

    weapon: dict[str, Any]
    entry: dict[str, Any] | None
    attack: unarmed_attacks.Attack | None = None
    recorded: bool = True


def _with_usages(weapons: list[dict[str, Any]], entries: dict[str, dict[str, Any] | None]) -> Iterator[_Row]:
    """Each weapon, and a combination weapon once for each usage. Pathbuilder
    has a row for each, which can be both on record, or only one of them."""
    def usage(weapon: dict[str, Any]) -> tuple[str, bool]:
        name = weapon["name"]
        return name.removesuffix(MELEE_USAGE).lower(), name.endswith(MELEE_USAGE)

    def in_twos(weapon: dict[str, Any]) -> bool:
        return "meleeUsage" in ((entries[weapon["name"]] or {}).get("system") or {})

    count: dict[tuple[str, bool], int] = {}
    for weapon in filter(in_twos, weapons):
        count[usage(weapon)] = count.get(usage(weapon), 0) + 1
    met: dict[tuple[str, bool], int] = {}
    for weapon in weapons:
        entry = entries[weapon["name"]]
        row = _Row(weapon, entry)
        base, melee = usage(weapon)
        met[base, melee] = met.get((base, melee), 0) + 1
        if not in_twos(weapon) or met[base, melee] <= count.get((base, not melee), 0):
            yield row
            continue
        name = weapon["name"].removesuffix(MELEE_USAGE) if melee else weapon["name"] + MELEE_USAGE
        other = entries[name]
        damage = other["system"]["damage"]
        # What an export has of the other usage's numbers doesn't apply.
        kept = {k: v for k, v in weapon.items() if k not in ("attack", "damageBonus", "extraDamage", "display")}
        letter = str(damage.get("damageType") or "").upper()[:1]
        added = _Row({**kept, "name": name, "die": damage.get("die"), "damageType": letter}, other, recorded=False)
        yield from (added, row) if melee else (row, added)


def _with_unarmed(rows: Iterable[_Row], attacks: list[unarmed_attacks.Attack]) -> list[_Row]:
    """The rows with those of the unarmed attacks that the record doesn't have.
    One that it does have, by the same name, keeps its own numbers and runes."""
    found = []
    for row in rows:
        if row.weapon.get("prof") == "unarmed":
            same = [a for a in attacks if a.goes_by(row.weapon["name"])]
            same = [a for a in same if not a.when] or same[:1]
            if same:
                die = row.weapon.get("die")
                attack = next((a for a in same if a.entry["system"]["damage"]["die"] == die), same[0])
                attacks = [a for a in attacks if all(a is not each for each in same)]
                own = attack.weapon()
                weapon = {**row.weapon, **{k: own[k] for k in ("die", "damageType") if not row.weapon.get(k)}}
                row = _Row(weapon, attack.entry, attack)
        found.append(row)
    return found + [_Row(attack.weapon(), attack.entry, attack, False) for attack in attacks]


def derive(
    conn: sqlite3.Connection, character: dict[str, Any], held: passive_traits._Entries | None = None, *,
    abilities: Mapping[str, int], prof_level: int | None, proficiencies: Mapping[str, Any],
    ranks: Mapping[str, int] | None = None, untrained: int = 0, favored: Iterable[str] | None = None,
) -> Strikes:
    """The Strikes with each weapon and unarmed attack of a Pathbuilder-shaped
    character. `ranks` are the proficiency ranks with the weapons on record
    (`weapon_ranks`), used where one is above its category's, and `untrained` is
    the proficiency bonus with a weapon of none
    (`statistic_bonuses.Bonuses.untrained_weapons`). `prof_level` is
    `m.proficiency_level`.

    Weapons come first, then unarmed attacks, and an ordinary fist is last. The
    unarmed attacks of a character that fights with them come before the weapons."""
    from . import unarmed_attacks  # which itself uses this module

    weapons = [w for w in character.get("weapons") or [] if isinstance(w, dict) and w.get("name")]
    held = held or passive_traits.recorded_entries(conn, character)
    favored = weapon_ranks._favored_weapons(conn, character) if favored is None else list(favored)
    entries = {name: find(conn, name) for name in dict.fromkeys(w["name"] for w in weapons)}
    for name, entry in list(entries.items()):
        if entry and entry["system"].get("meleeUsage"):
            base = name.removesuffix(MELEE_USAGE)
            entries |= {each: find(conn, each) for each in (base, base + MELEE_USAGE) if each not in entries}
    weapons = [w for w in weapons if not unarmed_attacks.is_handwraps(entries[w["name"]])]
    in_use = [
        (entry, only) for entry, only, _ in bonuses.sources(conn, character, held, worn_armor.find(conn, character, held))
        # Another weapon's rules are for Strikes with that one.
        if entry.get("type") != "weapon"
    ]
    runes, wrapped, wrap_notes = unarmed_attacks.handwraps(conn, character)
    in_use += [(entry, "") for entry in wrapped]
    in_use += [(action, "") for action in _actions(conn, held)]
    chosen = unarmed_attacks.choices(held, character, [entry for entry, _ in in_use])

    def settle(*also: dict[str, Any]) -> _Conditions:
        conditions = _Conditions(held, [*(e for e, _ in in_use), *also], abilities, proficiencies)
        conditions.options |= chosen.atoms
        conditions.settled = tuple(chosen.settled)
        return conditions

    in_general = settle()
    unarmed = unarmed_attacks.find(conn, character, in_use, in_general, chosen)
    lethal = unarmed_attacks.lethal(held)
    of_all = weapon_ranks.all_ranks(
        conn, {**character, "proficiencies": proficiencies}, held, weapon_ranks._choices(held, character, held.made),
        favored,
    )
    general = [
        _Rule(entry, rule, only) for entry, only in in_use
        for rule in CORRECTED.get(entry["slug"]) or entry["system"].get("rules") or []
    ]

    def work_out(row: _Row, notes: _Notes) -> list[Strike]:
        weapon, entry, attack = row.weapon, row.entry, row.attack
        slug = (entry or {}).get("slug") or passive_traits._slug(weapon["name"])
        system = (entry or {}).get("system") or {}
        own_die = (system.get("damage") or {}).get("die")
        giver = ((attack.giver or {}).get("slug") if attack else None) or slug
        around = (attack.effect if attack else entry) or {"system": {}}
        rules = [
            *general, *(_Rule(around, rule) for rule in around["system"].get("rules") or []),
            *(_Rule({"name": trait.capitalize(), "slug": trait, "system": {}}, rule)
              for trait, added in _TRAIT_RULES.items() for rule in added
              if trait in ((system.get("traits") or {}).get("value") or [])),
        ]
        reader = _Reader(in_general if attack else settle(*([entry] if entry else [])), rules, notes)
        ranks_ = dict(ranks or {})
        if attack or not row.recorded:
            atoms = weapon_ranks._weapon_atoms(slug, system, favored)
            ranks_[weapon["name"]] = max(of_all.of(system, atoms)[0], ranks_.get(weapon["name"], 0))
        if weapon.get("prof") == "unarmed":
            weapon = unarmed_attacks.with_runes(weapon, runes)

        def atoms_of(strike: Strike) -> set[str]:
            state = attack.assumed if attack else ()
            return _atoms(strike, slug, favored) | {f"item:id:{_itself(giver)}", *state}

        found = _rows(weapon, entry, proficiencies, ranks_)
        for strike in found:
            strike.recorded = row.recorded
            if attack:
                strike.name = attack.titled(strike.name)
            damage, to_attack = _selectors(strike, slug, giver)
            strike.atoms = atoms_of(strike)
            reader.tag(strike)
            if own_die and strike.die == own_die:
                reader.resize(strike, damage, slug, giver)
            if strike.category == "unarmed":
                strike.atoms |= atoms_of(strike)
                reader.improve(strike, giver)
            strike.atoms, strike.not_so = atoms_of(strike), set()
            reader.tag(strike)
            # Not m.total_bonus(), which folds in an attribute of its own.
            proficiency = m.proficiency_bonus(strike.rank, prof_level, 0 if strike.category == "unarmed" else untrained)
            to_hit, to_damage = _base_parts(strike, abilities, proficiency)
            strike.attack_parts = _settled([*to_hit, *reader.parts(strike, to_attack, True, to_hit[0])])
            strike.damage_parts = _settled([
                *to_damage, *_of_weapon(strike, reader, damage),
                *reader.parts(strike, damage, False, to_damage[0] if to_damage else _Part("no attribute", 0)),
            ])
            _use_stated(strike)
            if strike.category == "unarmed" or "combination" in strike.traits:
                strike.runed = {**strike.runed, "runes": unarmed_attacks.fitting(conn, strike.runed.get("runes") or [], strike)}
            if "nonlethal" in strike.traits and strike.category == "unarmed":
                strike.note = next((
                    f"no penalty for a lethal attack ({source})" for source, fist_only in lethal
                    if not fist_only or slug == "fist"
                ), "")
            strike.plain_fist = bool(
                attack and not attack.giver and strike.die == own_die and not strike.stepped_by
                and strike.traits == sorted(unarmed_attacks.FIST["traits"]["value"])
            )
            strike.ordinary = strike.plain_fist and not strike.potency and not strike.striking
        return found

    rows = _with_unarmed(_with_usages(weapons, entries), [unarmed_attacks.fist(), *unarmed.attacks])
    notes: _Notes = {}
    strikes: list[Strike] = []
    fists: list[Strike] = []
    for row in rows:
        aside: _Notes = {}
        worked_out = work_out(row, aside)
        if any(strike.ordinary for strike in worked_out) and len(rows) > 1:
            fists += worked_out  # without what applies to it at times
            continue
        strikes += worked_out
        _merge(notes, aside)
    first = [s for s in strikes if s.category == "unarmed"]
    if any(s.category != "unarmed" for s in strikes) and not (
        runes or any(a.stance or (a.giver or {}).get("pack") == "class-features" for a in unarmed.attacks)
        or any(rule.get("fist") for e in held.held.values() if e["pack"] == "class-features" for rule in held.rules("Strike", e))
    ):
        first = []
    others = [s for s in strikes if all(s is not each for each in first)]
    strikes = [*first, *others] if first else sorted(others, key=lambda s: not s.recorded and s.category == "unarmed")
    # A fist with nothing but the runes of the handwraps gives way to better attacks.
    if sum(s.category == "unarmed" for s in strikes) > 1:
        strikes.sort(key=lambda s: s.plain_fist)
    open_choices = unarmed.notes_beside(w["name"] for w in weapons if w.get("prof") == "unarmed")
    lines = _lines(notes, {row.brief for row in strikes})
    if stated := [f"{w['name']} {', '.join(map(str, w['extraDamage']))}" for w in weapons if w.get("extraDamage")]:
        lines.append(f"The export lists extra damage of runes and the like: {'; '.join(dict.fromkeys(stated))}")
    return Strikes([*strikes, *fists], [*lines, *open_choices, *wrap_notes])


def _merge(notes: _Notes, more: _Notes) -> None:
    for key, given in more.items():
        for what, names in given.items():
            known = notes.setdefault(key, {}).setdefault(what, [])
            known += [name for name in names if name not in known]


def _of_weapon(strike: Strike, reader: _Reader, names: set[str]) -> list[_Part]:
    """The persistent and splash damage that a weapon's own statistics have."""
    lasting = (strike.system.get("damage") or {}).get("persistent") or {}
    splash = (strike.system.get("splashDamage") or {}).get("value") or 0
    found = []
    if lasting.get("number"):
        type_ = "" if lasting.get("type") == strike.damage_type else str(lasting.get("type") or "")
        die = f"d{lasting['faces']}" if lasting.get("faces") else ""
        found.append(_Part("", lasting["number"], kind=f"persistent {type_}".strip(), die=die))
    if splash and (part := reader._adjust(_Part("", splash, slug="splash", kind="splash"), names, strike)):
        found.append(part)
    return found
