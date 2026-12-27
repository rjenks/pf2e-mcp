"""Proficiency with some weapons only: a cleric's deity's favored weapon, a
gunslinger's firearms, an alchemist's bombs, the weapon group a fighter
masters, the weapons an ancestry's familiarity feat makes easier to use.

A character's `proficiencies` has one rank per category (simple, martial,
advanced, unarmed), which says nothing about these. Pathbuilder names the
weapons in `specificProficiencies` instead, by rank.

Read from the rule elements of whatever the character holds, under the same
conditions as everything else that grants (`passive_traits`):

- `MartialProficiency`: a definition of the weapons it is about, with a rank, or
  the category they count as ("for the purpose of proficiency, you treat any of
  these that are martial weapons as simple weapons").
- `ActiveEffectLike` on the rank of one base weapon ("weapon-base-dagger"), or on
  that of a `MartialProficiency` by its slug.
- `ActiveEffectLike` on `flags.system.favoredWeaponRank`: the favored weapons of
  the deity.

`CHOSEN_WEAPON` and `FOLLOWS_HIGHEST` have the entries where only the text says
so, and Weapon Proficiency gives an advanced weapon to a character who has all
martial ones (`rank_rules` tells when). Which weapon or group a feat's choice
named is read from the record; a choice that isn't recorded raises nothing, and
`notes` says so if it could matter to a weapon the character carries.
tests/test_weapon_ranks.py reads every entry and fails on a definition this
module can't evaluate.

An ancestral echoing rune raises the rank with the weapon it is on, in `carried`
only: the others of its kind are no easier to use.

A combination weapon has a rank for each of its usages. "If you are using a
combination weapon whose ranged form is a firearm or crossbow, you use your
proficiency with firearms and crossbows for attacks made with the melee portion
of that weapon" (Slinger's Precision, AoN Classes.aspx?ID=20).

Left out, because it takes a guess: a weapon picked anew each day (Tengu Weapon
Familiarity's sword), and one an inventor builds.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Iterable, Mapping, NamedTuple

from . import passive_traits
from . import pf2e_math as m
from . import rank_rules

#: What Pathbuilder adds to a combination weapon's name for its melee usage.
MELEE_USAGE = " - Melee"
CATEGORIES = ("unarmed", "simple", "martial", "advanced")
RANKS = {"trained": 2, "expert": 4, "master": 6, "legendary": 8}

#: "Choose [a] weapon [...] for the purpose of proficiency, you treat it as a
#: simple weapon", or an advanced one as martial. The background has rule
#: elements too, but they cover every martial weapon and not the chosen one.
CHOSEN_WEAPON = frozenset({"unconventional-weaponry", "student-of-archery"})
_EASIER = {"martial": "simple", "advanced": "martial"}

_THE_CHOSEN = "{item|flags.system.rulesSelections.weapon}"
#: "Whenever your proficiency in any weapon increases to expert or beyond, you
#: also gain that new proficiency with sawtooth sabers": the weapons of each feat
#: that says so, or "whenever you gain a class feature that grants you expert or
#: greater proficiency in certain weapons". The highest rank with any weapon
#: counts, whenever it was gained. That is how the rules data reads the same
#: words where it has a rule element for them (Genie Weapon Expertise, a feat of
#: 13th level, when most classes have the rank it gives already). A tuple names
#: weapons, and a list is a definition like those of the rule elements.
FOLLOWS_HIGHEST: dict[str, tuple[str, ...] | list[Any]] = {
    "red-mantis-assassin-dedication": ("sawtooth-saber",),
    "butterfly-blade-dedication": ("butterfly-sword",),
    "lions-might": ("lion-scythe", "sun-sling"),
    "martial-exercise": [
        {"or": ["item:category:simple", "item:category:martial"]},
        "item:group:{item|flags.system.rulesSelections.group}",
    ],
    "unconventional-expertise": [f"item:base:{_THE_CHOSEN}"],
}
#: Whose choice it is, where a feat goes by that of another.
_CHOSEN_IN = {"unconventional-expertise": "unconventional-weaponry"}
_HIGHEST = "highest"

#: "Your fighter weapon mastery and weapon legend class features grant you
#: increased proficiency in both spears and polearms, but you can't choose any
#: other weapon group" (Warrior of Legend).
_FIXED_GROUPS = {
    "warrior-of-legend": {slug: frozenset({"spear", "polearm"}) for slug in ("fighter-weapon-mastery", "weapon-legend")}
}

_FAVORED = "flags.system.favoredWeaponRank"
_PATH = re.compile(r"system\.proficiencies\.attacks\.(.+)\.rank")
_COPIED = re.compile(r"@actor\.system\.proficiencies\.attacks\.([\w-]+)\.rank")
_CHOICE = re.compile(r"\{item\|flags\.system\.rulesSelections\.\w+\}")
#: What a definition can ask that no weapon in the record settles.
UNSETTLED = ("item:id:",)
_BASE = "weapon-base-"
#: "Your proficiency rank with this weapon is one step higher than normal, to a
#: maximum of the highest proficiency rank you have in any weapon."
_ECHOING = "ancestral-echoing"


class WeaponRanks(NamedTuple):
    #: The rank with each weapon carried, by the name on record.
    carried: dict[str, int]
    #: Pathbuilder's `specificProficiencies`: the weapons whose rank is above
    #: their category's, of those carried and those the rules name one by one.
    specific: dict[str, list[str]]
    notes: list[str]
    #: The class features whose weapon group isn't recorded, as in `rank_rules.Pick.report`.
    open: list[dict[str, Any]]


class _Group(NamedTuple):
    definition: Any
    key: str
    giver: dict[str, Any]
    #: What the choice is recorded under, if not the giver's slug.
    choice: str = ""


def melee_usage(system: dict[str, Any]) -> dict[str, Any] | None:
    """The rules data of a combination weapon in its melee usage, if it is one.
    `rangedUsage` in it has what conditions ask of the other."""
    melee = system.get("meleeUsage")
    if not melee:
        return None
    return {
        **system, "range": None, "group": melee.get("group"),
        "damage": {**melee["damage"], "damageType": melee["damage"].get("type"), "dice": 1},
        "traits": {"value": ["combination", *(melee.get("traits") or [])]},
        "rangedUsage": {
            "group": system.get("group"), "traits": ["combination", *((system.get("traits") or {}).get("value") or [])],
        },
    }


def _weapon_atoms(slug: str, system: dict[str, Any], favored: Iterable[str]) -> set[str]:
    base = system.get("baseItem") or slug
    ranged = system.get("rangedUsage") or {}
    hands = {"held-in-one-hand": "1", "held-in-two-hands": "2"}.get((system.get("usage") or {}).get("value"))
    return {
        "item:type:weapon", f"item:slug:{slug}", f"item:base:{base}", f"item:{base}",
        f"item:category:{system.get('category')}", f"item:group:{system.get('group')}",
        *(f"item:trait:{t}" for t in (system.get("traits") or {}).get("value") or []),
        *([] if system.get("range") else ["item:melee"]),
        *([f"item:usage:hands:{hands}"] if hands else []),
        *(["item:deity-favored"] if base in favored else []),
        *([f"item:ranged-usage:group:{ranged['group']}"] if ranged else []),
        *(f"item:ranged-usage:trait:{t}" for t in ranged.get("traits") or []),
    }


def matches(definition: Any, atoms: set[str], chosen: frozenset[str]) -> bool | None:
    """Whether a weapon is one that a definition is about. None if that hangs
    on something the record doesn't say."""
    if isinstance(definition, list):
        results = [matches(part, atoms, chosen) for part in definition]
        return False if False in results else None if None in results else True
    if isinstance(definition, dict):
        [(op, value)] = definition.items()
        if op == "and":
            return matches(value, atoms, chosen)
        if op == "or":
            results = [matches(part, atoms, chosen) for part in value]
            return True if True in results else None if None in results else False
        if op == "not":
            inner = matches(value, atoms, chosen)
            return None if inner is None else not inner
        return None
    if _CHOICE.search(definition):
        return any(_CHOICE.sub(pick, definition) in atoms for pick in chosen) if chosen else None
    if "{" in definition or definition.startswith(UNSETTLED):
        return None
    return definition in atoms


def _asks_for_choice(definition: Any) -> bool:
    return bool(_CHOICE.search(json.dumps(definition)))


def _choices(held: Any, record: Mapping[str, Any], chosen: Mapping[str, Iterable[str]]) -> dict[str, frozenset[str]]:
    """{entry slug: what the record says was chosen in it}."""
    found = {slug: {passive_traits._slug(pick) for pick in picks} for slug, picks in chosen.items()}
    slugs = {e["name"].lower(): e["slug"] for e in held.held.values()}
    for name, *more in (f for f in record.get("feats") or [] if f and f[0]):
        name = str(name).strip()
        base = passive_traits.strip_trailing_parenthetical(name) or name
        if not (slug := slugs.get(base.lower())):
            continue
        texts = name[len(base):].strip(" ()").split(",")
        # Where Pathbuilder has the choice, and a hand-written file its prose.
        if more and more[0] and len(str(more[0]).split()) <= 5:
            texts.append(str(more[0]))
        found.setdefault(slug, set()).update({passive_traits._slug(text) for text in texts} - {""})
    for entry in held.held.values():
        found |= _FIXED_GROUPS.get(entry["slug"], {})
    return {slug: frozenset(picks) for slug, picks in found.items()}


def _favored_weapons(conn: sqlite3.Connection, record: Mapping[str, Any]) -> list[str]:
    row = conn.execute(
        "SELECT raw_json FROM entries WHERE pack = 'deities' AND name = ? COLLATE NOCASE",
        (str(record.get("deity") or "").strip(),),
    ).fetchone()
    return json.loads(row["raw_json"])["system"].get("weapons") or [] if row else []


class _Ranks:
    """The rank under each key that a rule element can set: a category, a base
    weapon, or a group of weapons that one defines."""

    def __init__(
        self, held: Any, proficiencies: Mapping[str, Any], choices: dict[str, frozenset[str]], favored: list[str],
        advanced: Iterable[str | None] = (),
    ):
        """`advanced` has the weapon chosen each time Weapon Proficiency gave
        an advanced one, None where the record doesn't say which."""
        self.choices = choices
        self.groups: list[_Group] = []
        self.by_key = {category: proficiencies.get(category) or 0 for category in CATEGORIES}
        # (key, its rank or the key it is copied from, the highest it copies).
        steps: list[tuple[str, int | str, int]] = []
        upgrades: list[tuple[dict[str, Any], str, Any]] = []
        by_slug = {entry["slug"]: entry for entry in held.held.values()}
        for index, weapon in enumerate(advanced):
            rank = RANKS["expert" if held.level >= rank_rules.WEAPON_EXPERT_LEVEL else "trained"]
            if weapon:
                steps.append((_BASE + weapon, rank, 8))
                continue
            giver = by_slug[rank_rules.WEAPON_PROFICIENCY]
            key = f"{giver['slug']}#{index}"
            # Its own choice: under the feat's slug is the weapon of another time.
            self.groups.append(_Group(["item:category:advanced", f"item:base:{_THE_CHOSEN}"], key, giver, key))
            steps.append((key, rank, 8))
        for giver in held.held.values():
            follows = FOLLOWS_HIGHEST.get(giver["slug"], ())
            if isinstance(follows, list):
                chosen_in = by_slug.get(_CHOSEN_IN.get(giver["slug"], giver["slug"]), giver)
                self.groups.append(_Group(follows, giver["slug"], chosen_in))
                steps.append((giver["slug"], _HIGHEST, 8))
            else:
                steps += [(_BASE + weapon, _HIGHEST, 8) for weapon in follows]
            if giver["slug"] in CHOSEN_WEAPON:
                self._add_chosen_weapon(giver, steps)
                continue
            for rule in held.rules("MartialProficiency", giver):
                if rule.get("kind") == "defense":
                    continue
                key = str(rule.get("slug") or f"{giver['slug']}#{len(self.groups)}")
                self.groups.append(_Group(rule["definition"], key, giver))
                if rule.get("sameAs"):
                    steps.append((key, rule["sameAs"], RANKS.get(rule.get("maxRank"), 8)))
                else:
                    steps.append((key, *self._value(rule.get("value", 1))))
            for rule in held.rules("ActiveEffectLike", giver):
                if rule.get("mode") == "upgrade":
                    upgrades.append((giver, str(rule.get("path")), rule.get("value")))
        keys = {group.key for group in self.groups}
        for giver, path, value in upgrades:
            if path == _FAVORED:
                steps += [(_BASE + weapon, *self._value(value)) for weapon in favored]
            elif (match := _PATH.fullmatch(path)) and match[1] not in CATEGORIES:
                picks = choices.get(giver["slug"], ()) if _CHOICE.search(match[1]) else ("",)
                for key in (_CHOICE.sub(pick, match[1]) for pick in picks):
                    # "weapon-base-martial-vanara-weapons" is a group, not a weapon.
                    group = key.removeprefix(_BASE)
                    steps.append((group if group in keys else key, *self._value(value)))
        # A rank can be copied from one that is itself copied.
        while any([self._raise(*step) for step in steps]):
            pass

    @staticmethod
    def _value(value: Any) -> tuple[int | str, int]:
        if isinstance(value, int):
            return value * 2, 8
        copied = _COPIED.fullmatch(str(value))
        return (copied[1], 8) if copied else (0, 8)

    def _raise(self, key: str, value: int | str, most: int) -> bool:
        if value == _HIGHEST:
            value = self.highest()
            if value < RANKS["expert"]:
                return False
        rank = min(self.by_key.get(value, 0) if isinstance(value, str) else value, most)
        if rank <= self.by_key.get(key, 0):
            return False
        self.by_key[key] = rank
        return True

    def _add_chosen_weapon(self, giver: dict[str, Any], steps: list[tuple[str, int | str, int]]) -> None:
        for category, counts_as in _EASIER.items():
            key = f"{giver['slug']}#{category}"
            definition = [f"item:category:{category}", f"item:base:{_THE_CHOSEN}"]
            self.groups.append(_Group(definition, key, giver))
            steps.append((key, counts_as, 8))

    def of(self, system: dict[str, Any], atoms: set[str]) -> tuple[int, list[dict[str, Any]]]:
        """The rank with a weapon, and the entries that would make it higher if
        the choice made in them is this one."""
        base = next(atom for atom in atoms if atom.startswith("item:base:")).removeprefix("item:base:")
        rank = max(self.by_key.get(str(system.get("category")), 0), self.by_key.get(_BASE + base, 0))
        unsettled: list[tuple[int, dict[str, Any]]] = []
        for group in self.groups:
            chosen = self.choices.get(group.choice or group.giver["slug"], frozenset())
            verdict = matches(group.definition, atoms, chosen)
            if verdict:
                rank = max(rank, self.by_key.get(group.key, 0))
            elif verdict is None and _asks_for_choice(group.definition):
                unsettled.append((self.by_key.get(group.key, 0), group.giver))
        return rank, [giver for higher, giver in unsettled if higher > rank]

    def highest(self) -> int:
        """The best rank with any weapon."""
        return max(rank for key, rank in self.by_key.items() if key != "unarmed")

    def named_weapons(self) -> list[str]:
        return [key.removeprefix(_BASE) for key in self.by_key if key.startswith(_BASE)]


def stated(record: Mapping[str, Any]) -> dict[str, int]:
    """The ranks a record's own `specificProficiencies` states, by lowercased name."""
    found: dict[str, int] = {}
    for rank_name, names in (record.get("specificProficiencies") or {}).items():
        for name in names or []:
            found[str(name).lower()] = max(found.get(str(name).lower(), 0), RANKS.get(rank_name, 0))
    return found


def open_groups(held: Any, choices: Mapping[str, Iterable[str]]) -> list[dict[str, Any]]:
    """The class features that have the player choose a weapon group, which
    `choices` doesn't have."""
    return [
        {
            "source": entry["name"], "pick": entry["slug"], "level": entry["system"]["level"]["value"], "options": None,
            "reason": f"{entry['name']} raises your proficiency rank with one weapon group of your choice. Record it "
                      f"as a choice with the slot 'other', the pick {entry['slug']!r} and the group as its "
                      f"`parameter`, such as 'sword'.",
        }
        for entry in held.held.values()
        if entry["pack"] == "class-features" and not choices.get(entry["slug"])
        and any(_asks_for_choice(rule.get("definition")) for rule in held.rules("MartialProficiency", entry))
    ]


def _look_up(conn: sqlite3.Connection, column: str, value: str) -> Any:
    return conn.execute(
        f"SELECT name, slug, raw_json FROM entries WHERE {column} = ? COLLATE NOCASE "
        "AND pack = 'equipment' AND type = 'weapon'", (value,),
    ).fetchone()


def all_ranks(
    conn: sqlite3.Connection, record: Mapping[str, Any], held: Any, choices: dict[str, frozenset[str]],
    favored: list[str],
) -> _Ranks:
    """The ranks that `derive` reads those with each weapon from, for a caller
    with an attack that isn't in the record's `weapons`."""
    def advanced_weapon(texts: list[str]) -> str | None:
        rows = [row for text in texts if (row := _look_up(conn, "slug", passive_traits._slug(text)))]
        systems = [(row["slug"], json.loads(row["raw_json"])["system"]) for row in rows]
        return next((s.get("baseItem") or slug for slug, s in systems if s.get("category") == "advanced"), None)

    return _Ranks(
        held, record.get("proficiencies") or {}, choices, favored,
        [advanced_weapon(texts) for texts in rank_rules.RankRules(held, record.get("feats") or []).advanced],
    )


def derive(
    conn: sqlite3.Connection, record: Mapping[str, Any], held: Any, chosen: Mapping[str, Iterable[str]] | None = None
) -> WeaponRanks:
    """The ranks of a Pathbuilder-shaped character with particular weapons.
    `held` is its `passive_traits.recorded_entries`, and `chosen` what was
    picked in an entry whose choice the record has no place for, by slug. A
    rank that the record states itself counts if it is higher."""
    favored = _favored_weapons(conn, record)
    proficiencies = record.get("proficiencies") or {}
    recorded = stated(record)
    choices = _choices(held, record, chosen or {})
    ranks = all_ranks(conn, record, held, choices, favored)
    carried: dict[str, int] = {}
    specific: dict[str, list[str]] = {name: [] for name in RANKS}
    unsettled: dict[str, tuple[str, list[str]]] = {}
    echoing: dict[str, list[bool]] = {}

    def add(name: str, rank: int, category: Any) -> None:
        if rank > (proficiencies.get(str(category)) or 0):
            names = specific[next(n for n, value in RANKS.items() if value == rank)]
            if name not in names:
                names.append(name)

    for slug in ranks.named_weapons():
        # Not a bomb, which has no entry for its kind, nor a claw.
        if row := _look_up(conn, "slug", slug):
            system = json.loads(row["raw_json"])["system"]
            rank = ranks.of(system, _weapon_atoms(row["slug"], system, favored))[0]
            add(row["name"], max(rank, recorded.get(row["name"].lower(), 0)), system.get("category"))
    for weapon in record.get("weapons") or []:
        if not isinstance(weapon, dict) or not weapon.get("name"):
            continue
        name = str(weapon["name"])
        category, rank = weapon.get("prof") or "simple", recorded.get(name.lower(), 0)
        runes = {m.rune_slug(rune) for rune in weapon.get("runes") or [] if rune}
        base = name.removesuffix(MELEE_USAGE)
        if row := _look_up(conn, "name", base):
            system = json.loads(row["raw_json"])["system"]
            if base != name:
                system = melee_usage(system) or system
            runes.update(m.built_in_property_runes(system))
            system["category"] = weapon.get("prof") or system.get("category")
            derived, open_ = ranks.of(system, _weapon_atoms(row["slug"], system, favored))
            rank = max(rank, derived)
            for giver in open_:
                names = unsettled.setdefault(giver["slug"], (giver["name"], []))[1]
                if name not in names:
                    names.append(name)
        rank = max(rank, proficiencies.get(category) or 0)
        add(name, rank, category)
        echoing.setdefault(name, []).append(_ECHOING in runes)
        if _ECHOING in runes:
            rank = max(rank, min(rank + 2, max(ranks.highest(), *recorded.values(), 0)))
        carried[name] = max(rank, carried.get(name, 0))
    return WeaponRanks(carried, {rank: sorted(names) for rank, names in specific.items()}, [
        f"{name} may raise the proficiency rank with {', '.join(weapons)}, but which weapon or weapon group was chosen "
        f"for it isn't recorded. Put it (e.g. 'longsword' or 'sword') in the `parameter` of the choice that picks "
        f"{slug!r}. If it is not a feat you picked, add one with the slot 'other' at the level it was gained."
        for slug, (name, weapons) in unsettled.items()
    ] + [
        f"{name} has an ancestral echoing rune, which also makes you an expert in one Lore of its past owners while "
        f"you wield it. The GM says which (typically Dwarven Lore), so it is not counted."
        + ("" if all(runed) else f" Another {name} without the rune is given the same proficiency rank, which is too "
                                 "high if this one's is raised.")
        for name, runed in echoing.items() if any(runed)
    ], open_groups(held, choices))
