"""The unarmed attacks a character has, for `strikes` to work out.

"You can Strike with your fist or another body part, calculating your attack and
damage rolls in the same way you would with a weapon" (Player Core pg. 275, AoN
Rules.aspx?ID=2191), so there is always a fist. The others are the `Strike` rule elements of what the
character has: its ancestry, feats, class features, worn items, and the effects
of its stances, which a feat names in `selfEffect`.

An attack that takes a rage, a stance or another shape has that as its `when`.
One that depends on a choice, as the animal instinct's on its animal, is only
given if that choice is on record, and there is a note if it isn't.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from . import entry_choices
from . import passive_traits
from . import pf2e_math as m
from . import strikes
from . import weapon_ranks

#: The Unarmed Attacks table (Player Core pg. 277, AoN Weapons.aspx?ID=356). The
#: rules data has no entry for it.
FIST: dict[str, Any] = {
    "category": "unarmed", "group": "brawling", "baseItem": "fist", "range": None,
    "damage": {"dice": 1, "die": "d4", "damageType": "bludgeoning"},
    "traits": {"value": ["agile", "finesse", "nonlethal", "unarmed"]},
}
#: States that a character isn't in all the time.
_STATES = ("self:effect:", "self:condition:", "change-shape:")
_NOT_NOW = "not at rest"
_SHAPE = "change-shape:"
#: How an attack's name puts them. The rest is as in the notes on Strikes.
_WHEN = {
    "self:effect:rage": "while raging", "self:condition:persistent-damage:fire": "while taking persistent fire damage",
}
# "PF2E.SpecificRule.Stance.Attack.TigerClaw", "PF2E.Strike.Fist.Label",
# "PF2E.SpecificRule.Equipment.PhantomShroud.StrikeLabel".
_LABEL_ENDS = {"", "Label", "StrikeLabel", "MinorBoon"}
#: "You don't take the normal -2 circumstance penalty when making a lethal attack
#: with your fist or any other unarmed attacks" (Powerful Fist).
LETHAL = re.compile(
    r"You don.t take (?:the|a) (?:normal )?(?:.2 circumstance )?penalty (?:when|for) making a lethal attack with "
    r"your ([^.]+)\."
)


@dataclass
class Attack:
    #: As it is written in a rules entry of a weapon.
    entry: dict[str, Any]
    #: What gives it, if anything does.
    giver: dict[str, Any] | None = None
    #: When the character has it, in words, and as conditions put it.
    when: str = ""
    assumed: frozenset[str] = frozenset()
    stance: bool = False
    #: The effect whose other rules are about it.
    effect: dict[str, Any] | None = None

    @property
    def name(self) -> str:
        return self.entry["name"]

    def goes_by(self, name: str) -> bool:
        """Whether a recorded name is this attack's. A tengu's beak is there by
        the name of what gives it, "Sharp Beak"."""
        return key(name) in (key(self.name), key(self.giver["name"]) if self.giver else None)

    def titled(self, name: str) -> str:
        return f"{name} ({self.when})" if self.when else name

    def weapon(self) -> dict[str, Any]:
        """It as a row of a record's `weapons`."""
        damage = self.entry["system"]["damage"]
        type_ = str(damage["damageType"])
        letter = next((k for k, v in strikes.TYPE_BY_LETTER.items() if v == type_), type_)
        return {"name": self.name, "prof": "unarmed", "die": damage["die"], "damageType": letter}


@dataclass
class Found:
    attacks: list[Attack] = field(default_factory=list)
    #: One for each entry whose attack hangs on a choice that isn't recorded, by
    #: the names that a recorded attack from it can have.
    notes: list[tuple[set[str], str]] = field(default_factory=list)

    def notes_beside(self, recorded: Iterable[str]) -> list[str]:
        """The notes, but for those on an attack that is recorded itself."""
        had = {key(name) for name in recorded}
        return [note for names, note in self.notes if had.isdisjoint(names)]


def fist() -> Attack:
    return Attack({"id": "", "name": "Fist", "slug": "fist", "system": FIST})


def key(name: str) -> str:
    """What one attack is recorded under, in whatever form: "Claws", or as
    Pathbuilder has a stance's, "Special Unarmed Tiger Claw"."""
    name = re.sub(r"^Special Unarmed (?=\w)", "", name)
    return passive_traits._slug(passive_traits.strip_trailing_parenthetical(name) or name).rstrip("s")


def is_handwraps(entry: Mapping[str, Any] | None) -> bool:
    """Handwraps of mighty blows and the specific ones, whose runes are for
    unarmed attacks. They are weapons in the rules data, though nothing is
    attacked with them."""
    system = (entry or {}).get("system") or {}
    return system.get("category") == "unarmed" and (system.get("usage") or {}).get("value") == "worngloves"


# ----------------------------------------------------------- choices made in entries

@dataclass
class Chosen:
    """What the record has of the choices made in all entries."""

    #: The conditions that are so by them, and the prefixes of all that ask.
    atoms: set[str] = field(default_factory=set)
    settled: set[str] = field(default_factory=set)
    #: The conditions that ask about a choice that isn't recorded.
    open: set[str] = field(default_factory=set)
    #: Rule elements with the options in the place of what stands for them, by entry.
    rules: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


def _names(option: Any) -> list[str]:
    """The names of an option: "bear", or all those in `{"creature": "dryad", ...}`."""
    values = option.values() if isinstance(option, dict) else [option]
    return [value for value in values if isinstance(value, str)]


def _plain(name: str) -> str:
    return entry_choices.slug(name.rpartition(":")[2]).rstrip("s")


def choices(
    held: passive_traits._Entries, character: dict[str, Any], entries: Iterable[dict[str, Any]]
) -> Chosen:
    """Reads the ChoiceSets of `entries`. What was picked is in the feat's own
    row, in `choices_made` for what has none, or beside the entry's name. A list
    of features can have just the option: "Bear"."""
    recorded = weapon_ranks._choices(held, character, held.made)
    loose = {passive_traits._slug(name.rpartition(": ")[2]) for name in held.unread}
    found = Chosen()
    for entry in entries:
        rules = entry["system"].get("rules") or []
        asked = [rule for rule in rules if rule.get("key") == "ChoiceSet"]
        if not asked:
            continue
        picks = {*recorded.get(entry["slug"], ()), *(p for row in entry.get("chosen") or [] for p in row)}
        picks |= {atom.partition(":")[2] for atom in held.atoms if atom.startswith(f"{entry['slug']}:")}
        taken: dict[str, Any] = {}
        for rule in asked:
            roll, options = rule.get("rollOption"), entry_choices.options(rule)
            names = {name: f"{roll}:{name}" if roll else name for option in options for name in _names(option)}
            wanted = {_plain(pick) for pick in picks} or {_plain(name) for name in loose}
            made = [option for option in options if not wanted.isdisjoint(map(_plain, _names(option)))]
            made = made or [option for option in options if option == "none"]
            if made:
                taken[entry_choices.flag(entry, rule)] = made[0]
                found.atoms |= {names[name] for option in made for name in _names(option)}
                found.settled |= set(names.values())
            elif options:
                found.open |= set(names.values())
            elif roll:  # any item that fits a filter
                found.atoms |= {f"{roll}:{pick}" for pick in picks}
                (found.settled if picks else found.open).add(f"{roll}:")
        if taken:
            found.rules[entry["slug"]] = [entry_choices._filled(rule, taken) for rule in rules]
    found.open -= found.atoms
    return found


# ---------------------------------------------------------------------- attacks

def _name_of(rule: Mapping[str, Any], entry: Mapping[str, Any]) -> str:
    """"PF2E.SpecificRule.Stance.Attack.TigerClaw" is "Tiger Claw". The texts of
    these labels aren't in the rules data."""
    label = str(rule.get("label") or "")
    if label and not label.startswith("PF2E."):
        return label
    parts = [part for part in label.split(".") if part not in _LABEL_ENDS]
    last = re.sub(r"(?:Strike)?Label$", "", parts[-1]) if parts else ""
    if last and "{" not in label and len(parts) > 2:
        return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", last[:1].upper() + last[1:])
    return passive_traits.strip_trailing_parenthetical(entry["name"]) or entry["name"]


def _asks(predicate: Any) -> list[str]:
    """Every condition named in a predicate."""
    if isinstance(predicate, str):
        return [predicate]
    if isinstance(predicate, dict):
        predicate = list(predicate.values())
    return [name for part in predicate for name in _asks(part)] if isinstance(predicate, list) else []


def _at_rest(predicate: Any) -> Any:
    """A predicate for a character who isn't raging, in a stance or another shape."""
    if isinstance(predicate, str):
        return _NOT_NOW if predicate.startswith(_STATES) else predicate
    if isinstance(predicate, dict):
        return {op: _at_rest(value) for op, value in predicate.items()}
    return [_at_rest(part) for part in predicate] if isinstance(predicate, list) else predicate


def _when(open_: list[Any], slug: str) -> str:
    """What is left open of an attack's predicate, in words."""
    said = []
    for part in open_:
        names = _asks(part)
        if isinstance(part, dict) and "or" not in part:
            continue  # "not in a stance"
        if names and all(name.startswith(_SHAPE) for name in names):
            said.append(f"in {' or '.join(name.removeprefix(_SHAPE).replace('-', ' ') for name in names)} shape")
        else:
            said.append(_WHEN.get(str(part)) or strikes._words(part, slug))
    return " and ".join(dict.fromkeys(said))


def _as_weapon(rule: Mapping[str, Any], entry: Mapping[str, Any], dice: int) -> dict[str, Any]:
    name = _name_of(rule, entry)
    base = rule["damage"]["base"]
    reach = rule.get("range") or {}
    reach = {"increment": reach} if isinstance(reach, int) else reach
    away = f"range-increment-{reach['increment']}" if reach.get("increment") else (
        f"range-{reach['max']}" if reach.get("max") else ""
    )
    return {
        "id": "", "name": name, "slug": rule.get("slug") or passive_traits._slug(name),
        "system": {
            "category": "unarmed", "group": rule.get("group"), "baseItem": rule.get("baseType"),
            "range": reach.get("increment") or reach.get("max"), "level": {},
            "damage": {"dice": dice, "die": base.get("die"), "damageType": base.get("damageType")},
            "traits": {"value": [*dict.fromkeys(rule.get("traits") or []), *([away] if away else [])]},
        },
    }


def _effects(
    conn: sqlite3.Connection, character: dict[str, Any], entries: Iterable[dict[str, Any]]
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """(entry, the effect it puts on the character) for each that has one. The
    stances that are focus spells don't name theirs, which has their name."""
    entries = list(entries)
    by_id = {
        uuid.rpartition(".")[2]: entry for entry in entries
        if ".feat-effects." in (uuid := str((entry["system"].get("selfEffect") or {}).get("uuid")))
    }
    focus = [
        name for blocks in (character.get("focus") or {}).values() if isinstance(blocks, dict)
        for block in blocks.values() if isinstance(block, dict) for name in block.get("focusSpells") or []
    ]
    by_slug = {
        f"stance-{passive_traits._slug(name)}": {"name": name, "slug": passive_traits._slug(name), "system": {}}
        for name in focus if isinstance(name, str) and name.lower().endswith(" stance")
    }
    found = []
    for column, givers in (("id", by_id), ("slug", by_slug)):
        rows = conn.execute(
            f"SELECT id, name, slug, type, raw_json FROM entries WHERE {column} IN ({','.join('?' for _ in givers)}) "
            "AND pack = 'feat-effects'", list(givers),
        ) if givers else ()
        by_key = {row[column]: {**dict(row), "system": json.loads(row["raw_json"]).get("system") or {}} for row in rows}
        found += [(giver, by_key[key_]) for key_, giver in givers.items() if key_ in by_key]
    return found


def find(
    conn: sqlite3.Connection, character: dict[str, Any], in_use: Iterable[tuple[dict[str, Any], str]],
    conditions: strikes._Conditions, chosen: Chosen,
) -> Found:
    """The unarmed attacks of the entries `in_use`, each with what else has to be
    so for all it gives. The fist is not among them."""
    in_use = list(in_use)
    sources: list[tuple[dict[str, Any], str, dict[str, Any] | None]] = [(entry, only, None) for entry, only in in_use]
    sources += [(entry, "", effect) for entry, effect in _effects(conn, character, (e for e, _ in in_use))]
    nobody = strikes.placeholder(FIST)
    nobody.not_so.add(_NOT_NOW)
    found = Found()
    seen: set[tuple[Any, ...]] = set()

    for entry, only, effect in sources:
        giver = effect or entry
        missing: set[str] = set()
        for rule in chosen.rules.get(giver["slug"]) or giver["system"].get("rules") or []:
            damage = (rule.get("damage") or {}).get("base") or {}
            if (
                rule.get("key") != "Strike" or rule.get("category", "unarmed") != "unarmed"
                # The fist's have none of their own, nor has a web. One with a
                # modifier of its own is another creature's.
                or not damage.get("die") or "attackModifier" in rule
            ):
                continue
            predicate = rule.get("predicate") or []
            could = conditions.holds(predicate, nobody, rest=False)
            if could is False:
                continue
            asks = [name for name in _asks(predicate) if name.startswith(tuple(chosen.open))] if chosen.open else []
            if asks or "{" in str(damage.get("damageType")):
                missing |= {name.rpartition(":")[2] for name in asks}
                missing.add("")
                continue
            dice = conditions.amount(damage.get("dice", 1), nobody)
            open_: list[Any] = []
            if not conditions.holds(_at_rest(predicate), nobody):
                open_ = conditions.undecided(predicate, nobody)
            stance = bool(effect) and effect["slug"].startswith("stance-")
            if effect:
                name = effect["name"].partition(": ")[2] or effect["name"]
                when = f"in {name}" if stance else f"with {entry['name']}"
            else:
                when = _when(open_, entry["slug"])
            assumed = {part for part in open_ if isinstance(part, str)}
            if effect:
                assumed.add(f"self:effect:{re.sub(r'^(?:effect|stance)-', '', effect['slug'])}")
            weapon = _as_weapon(rule, entry, dice or 1)
            system = weapon["system"]
            same = (
                key(weapon["name"]), system["damage"]["die"], system["damage"]["damageType"], dice,
                *sorted(system["traits"]["value"]),
            )
            if same in seen:
                continue
            seen.add(same)
            found.attacks.append(Attack(
                weapon, giver, ", ".join(filter(None, (when, only))), frozenset(assumed), stance, effect,
            ))
        if missing:
            names = {key(entry["name"]), *map(key, missing - {""})}
            found.notes.append((names, _unrecorded(entry, sorted(missing - {""}))))
    _tell_apart(found.attacks)
    return found


def _unrecorded(entry: Mapping[str, Any], options: list[str]) -> str:
    slot = "the slot 'other', " if entry.get("pack") in ("class-features", "heritages", "ancestry-features") else ""
    some = f", such as {options[0]!r}," if options else ""
    return (
        f"{entry['name']}: which unarmed attack it gives depends on a choice that isn't recorded. Put it{some} in the "
        f"`parameter` of a choice with {slot}the pick {entry['slug']!r}"
    )


def _tell_apart(attacks: list[Attack]) -> None:
    """Puts what gives it in the name of an attack that shares it with another."""
    by_name: dict[str, list[Attack]] = {}
    for attack in attacks:
        by_name.setdefault(attack.titled(attack.name), []).append(attack)
    for same in by_name.values():
        for attack in same[1:]:
            source = attack.giver["name"] if attack.giver else ""
            attack.when = ", ".join(filter(None, (attack.when, f"from {source}")))


def lethal(held: passive_traits._Entries) -> list[tuple[str, bool]]:
    """(entry, whether that is so of the fist only) for all that lets the
    character make a lethal attack with a nonlethal unarmed attack without the
    penalty for it."""
    return [
        (entry["name"], "unarmed" not in match[1]) for entry in held.held.values()
        if (match := LETHAL.search(passive_traits._plain_text(entry["description"])))
    ]


# -------------------------------------------------------------------- handwraps

_POTENCY = re.compile(r"\+(\d)")


def named_runes(name: str) -> dict[str, Any]:
    """The runes in the name of "Handwraps of Mighty Blows (+2 Striking)", in the
    fields of a row of `weapons`."""
    qualifier = name[len(passive_traits.strip_trailing_parenthetical(name) or name):].strip(" ()")
    potency = _POTENCY.match(qualifier)
    return {"pot": int(potency[1]), "str": _POTENCY.sub("", qualifier).strip()} if potency else {}


def _carried(character: dict[str, Any]) -> Iterable[dict[str, Any]]:
    """What may be handwraps, as rows of `weapons`. A Pathbuilder export has
    them with the equipment, as ["Handwraps of Mighty Blows (+2 Striking)", 1,
    "Invested"]."""
    yield from (w for w in character.get("weapons") or [] if isinstance(w, dict) and w.get("name"))
    for item in character.get("equipment") or []:
        row = {**item} if isinstance(item, dict) else {
            "name": item[0], "invested": "Invested" in item[2:],
            "container": next((flag for flag in item[2:] if flag and flag != "Invested"), None),
        } if item else {}
        if row.get("name"):
            yield {**named_runes(str(row["name"])), **row, "container": row.get("container")}


def handwraps(conn: sqlite3.Connection, character: dict[str, Any]) -> tuple[
    dict[str, Any] | None, list[dict[str, Any]], list[str]
]:
    """The runes for all unarmed attacks, in the fields a weapon has them in, the
    entries of the handwraps in use, and notes.

    They have to be invested. A row of `weapons` in an export has no place to say
    so, and there it is taken for granted; a replayed one has a `container`."""
    rows = list(_carried(character))
    names = {str(row["name"]): passive_traits.strip_trailing_parenthetical(str(row["name"])) or row["name"] for row in rows}
    bases = sorted(set(names.values()))
    found = {
        row["name"].lower(): {**dict(row), "system": json.loads(row["raw_json"])["system"]} for row in conn.execute(
            "SELECT name, slug, type, raw_json FROM entries WHERE pack = 'equipment' AND type = 'weapon' "
            f"AND name COLLATE NOCASE IN ({','.join('?' for _ in bases)})", bases,
        )
    } if bases else {}
    best: tuple[int, int, dict[str, Any]] | None = None
    used, notes = [], []
    for row in rows:
        entry = found.get(names[str(row["name"])].lower())
        if not entry or not is_handwraps(entry):
            continue
        system = entry["system"]
        if row.get("container") or "container" in row and not row.get("invested"):
            notes.append(f"{entry['name']}: its runes are for unarmed attacks once it is worn and `invested`")
            continue
        used.append(entry)
        potency = max(m.recorded_rune(row, "weapon-potency"), m.built_in_rune(system, "potency"))
        striking = max(m.recorded_rune(row, "striking"), m.built_in_rune(system, "striking"))
        named = [str(rune) for rune in row.get("runes") or [] if rune and not m.rune_kind(rune)]
        runes = list(dict.fromkeys([*named, *m.built_in_property_runes(system)]))
        if best is None or (potency, striking) > best[:2]:
            best = potency, striking, {
                "pot": potency, "str": m.rune_label("striking", striking) if striking else "", "runes": runes,
            }
    return (best[2] if best else None), used, notes


def with_runes(weapon: dict[str, Any], runes: dict[str, Any] | None) -> dict[str, Any]:
    """A row of an unarmed attack with the handwraps' runes, where they are
    better than those it has of its own."""
    if not runes:
        return weapon
    own = [rune for rune in weapon.get("runes") or [] if rune and not m.rune_kind(rune)]
    striking = max(m.recorded_rune(weapon, "striking"), m.recorded_rune(runes, "striking"))
    return {
        **weapon, "pot": max(m.recorded_rune(weapon, "weapon-potency"), runes["pot"]),
        "str": m.rune_label("striking", striking) if striking else "",
        "runes": own or runes["runes"],
    }


_ETCHED = re.compile(r"etched-onto-(.+)")


def fitting(conn: sqlite3.Connection, runes: Iterable[Any], strike: strikes.Strike) -> list[Any]:
    """The property runes that work for an attack. "Property runes apply only
    when they would be applicable to the unarmed attack you're using" (Handwraps
    of Mighty Blows), and "if only one of the usages meets the property rune's
    requirements, the effects of the property rune only apply for that usage"
    (Combination, AoN Traits.aspx?ID=417). A rune's usage has those."""
    letters = {t[9:].upper() for t in strike.traits if t.startswith("versatile-")} | {strike.damage_type[:1].upper()}
    if strike.damage_type not in strikes.TYPE_BY_LETTER.values():
        letters.discard(strike.damage_type[:1].upper())

    def fits(rune: Any) -> bool:
        row = conn.execute(
            "SELECT raw_json FROM entries WHERE slug = ? AND pack = 'equipment'", (m.rune_slug(rune),)
        ).fetchone()
        usage = ((json.loads(row["raw_json"])["system"].get("usage") or {}).get("value") or "") if row else ""
        if not (match := _ETCHED.match(usage)):
            return True
        words = match[1].split("-")
        types = {word[0].upper() for word in words if word in strikes.TYPE_BY_LETTER.values()}
        return not (
            "melee" in words and strike.ranged or types and types.isdisjoint(letters)
            or "thrown" in words and not any(t.startswith("thrown") for t in strike.traits)
            or "clan" in words and strike.system.get("baseItem") != "clan-dagger"
            # For a Flurry of Blows, which unarmed attacks are for anyway.
            or "monk" in words and strike.category != "unarmed" and "monk" not in strike.traits
        )

    return [rune for rune in runes if fits(rune)]
