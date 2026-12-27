"""Class archetypes: archetypes that change what the character's class gives.

"You choose a class archetype at level 1 and must choose its dedication feat as
your 2nd level class feat. You can never have more than one class archetype"
(the Archetypes journal's "Class Archetypes" page). Each is a class feature,
such as Battle Creed, and comes with a dedication, here Battle Harbinger
Dedication.

`TABLE` has all of them, and `recorded` finds the one a character has. Either
of the two on record is enough, wherever the feature is recorded, and it then
applies from 1st level.

Most of what an archetype changes is in the feature's rules data and is read
from there: the class features it takes away (`suppressedFeatures`), and the
ranks, features and feats it gives. The table only has what its text alone
says. Three more tables have parts of that: `class_skills.CLASS_ARCHETYPES`
(trained skills), `awarded_feats.TEXT_ONLY` (feats) and
`weapon_ranks._FIXED_GROUPS` (weapon groups). `not_applied` names what no tool
works out, for a note on the character.

tests/test_class_archetypes.py fails on a class archetype in the data that the
table doesn't have.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Callable, Iterable, Mapping, NamedTuple

from ..subclass_choices import CLASS_ARCHETYPE as GROUP, option_key
from .pf2e_math import strip_trailing_parenthetical

Slots = dict[str, Any]


def _battle_harbinger(slots: Slots, level: int) -> Slots:
    """The table "Battle Harbinger Spells per Day": "no more than two spell
    slots of your highest rank and, if you can cast 2nd-rank spells or higher,
    two spell slots of 1 rank lower"."""
    if level < 5:
        ranked = {1: {"1": 1}, 2: {"1": 2}, 3: {"1": 2, "2": 1}, 4: {"1": 2, "2": 2}}[level]
    else:
        top = min((level + 1) // 2, 9)
        ranked = {str(top - 1): 2, str(top): 2}
    return {"cantrips": slots["cantrips"], **ranked}


def _flexible(slots: Slots, level: int) -> Slots:
    """"Your number of spell slots per day don't advance from 2 to 3 spells at
    even levels. Reduce the number of cantrips you gain from your class by 2."
    The dedication then gives "four cantrips per day instead of three. At 4th
    level, you have five"."""
    ranked = {rank: min(n, 2) for rank, n in slots.items() if rank.isdigit()}
    return {**slots, **ranked, "cantrips": slots["cantrips"] - 2 + (level >= 2) + (level >= 4)}


def _wellspring(slots: Slots, level: int) -> Slots:
    """"Reduce your number of spell slots of each spell rank by 1. Reduce the
    number of cantrips you gain from your class by 1." A rank left with none
    stays in the table, for its spells are still learned."""
    return {key: n - 1 if key.isdigit() or key == "cantrips" else n for key, n in slots.items()}


class Archetype(NamedTuple):
    #: Slug and name of the class feature, and the name of the dedication.
    slug: str
    name: str
    dedication: str
    #: The classes that can take it, or what kind of spellcasting class can:
    #: "prepared", "spontaneous" or "elemental" (see `open_to`).
    classes: tuple[str, ...] | str
    #: The choice of the class's that the feature is an option of, if any.
    tag: str = GROUP
    #: The class's row of `spell_capacity.class_slots` and level -> the character's.
    slots: Callable[[Slots, int], Slots] | None = None
    #: Class features gained at another level.
    moved: Mapping[str, int] = {}
    #: Ranks that the class or one of its features doesn't give, by its slug.
    denied: Mapping[str, tuple[str, ...]] = {}
    #: Rule elements to add to one of the features, by its slug.
    added: Mapping[str, tuple[dict[str, Any], ...]] = {}
    #: Feats that a character with it can't take.
    barred: tuple[str, ...] = ()
    #: What else it changes, as a sentence that starts with its name.
    not_applied: str = ""


#: By the slug of the class feature. The text is that of the feature, and of
#: the archetype's page in the journal, unless another is named; the numbers
#: are Archives of Nethys Archetypes.aspx?ID=.
TABLE: dict[str, Archetype] = {a.slug: a for a in (
    # 282. Its skills are in `class_skills`, the rest in its rule elements.
    Archetype("avenger", "Avenger", "Avenger Dedication", ("rogue",), "rogue-racket"),
    # 304, and Doctrines.aspx?ID=6. The rule elements of Final Creed leave out
    # that ranks "for light and medium armor, as well as for unarmed defense,
    # increase to master".
    Archetype(
        "battle-creed", "Battle Creed", "Battle Harbinger Dedication", ("cleric",), "cleric-doctrine",
        slots=_battle_harbinger,
        added={"final-creed": (
            {"key": "ActiveEffectLike", "mode": "upgrade", "path": "system.proficiencies.defenses.unarmored.rank",
             "value": 3},
        )},
        not_applied="also has bane and bless use the class DC instead of the spell DC, which is not applied",
    ),
    # 283. Its skills are in `class_skills`, its spellcasting in the dedication.
    Archetype("bloodrager", "Bloodrager", "Bloodrager Dedication", ("barbarian",), "barbarian-instinct"),
    # 207: "a spellcasting class feature that chooses spells from the arcane or
    # primal spell list". The list that takes its place is in `elemental_list`.
    Archetype(
        "elemental-magic", "Elemental Magic", "Elementalist Dedication", "elemental",
        not_applied="also lets some druids and sorcerers swap focus spells, which is not applied",
    ),
    # 99: "a class, such as clerics, druids, witches, and wizards, that prepares
    # spells in spell slots using the same number of prepared spells per day".
    Archetype(
        "flexible-spell-preparation", "Flexible Spell Preparation", "Flexible Spellcaster Dedication", "prepared",
        slots=_flexible,
        # "The following feats [...] aren't available for a flexible spellcaster"
        barred=(
            "Call of the Wild", "Clever Counterspell", "Infinite Possibilities", "Reprepare Spell",
            "Spell Combination", "Elemental Summons", "Miraculous Possibility", "Rites of Convocation",
            "Rites of Transfiguration",
        ),
    ),
    # 329: "You gain this class feature at 7th level instead of 9th" and "at
    # 15th level instead of 17th". The rules data suppresses both features and
    # has a rule element for the class DC in their place.
    Archetype(
        "light-mortar-innovation", "Light Mortar Innovation", "Munitions Master Dedication", ("inventor",),
        "inventor-innovation",
        moved={"inventive-expertise": 7, "inventive-mastery": 15},
        not_applied="also gives a light mortar with statistics of its own, which are not calculated",
    ),
    # 306. All of it is in the rules data, but for two cantrips to choose.
    Archetype(
        "palatine-detective", "Palatine Detective", "Palatine Detective Dedication", ("investigator",),
        "investigator-methodology",
        not_applied="also gives two innate cantrips of your choice, one divine and one occult, cast with Intelligence. "
                    "Only those recorded count",
    ),
    # 303.
    Archetype(
        "runelord", "Runelord", "Runelord Dedication", ("wizard",), "wizard-arcane-school",
        not_applied="also teaches Thassilonian and gives the arcane bond a personal rune, which is not applied",
    ),
    # 284.
    Archetype(
        "seneschal", "Seneschal", "Seneschal Witch Dedication", ("witch",),
        not_applied="also replaces the patron's lesson with the hex cantrip Manifest Will and a common 1st-rank spell of "
                    "your choice for the familiar, which is not applied",
    ),
    # 285. Its skills are in `class_skills`.
    Archetype(
        "vindicator", "Vindicator", "Vindicator Dedication", ("ranger",), "ranger-hunters-edge",
        not_applied="also makes warden spells divine instead of primal, which is not applied",
    ),
    # 331, "War Mage". The only one without the tag "class-archetype".
    Archetype("war-magic", "War Magic", "War Mage Dedication", ("wizard",)),
    # 286: "You aren't trained in heavy armor. The armor expertise and armor
    # mastery class features only improve your proficiency rank for light armor,
    # medium armor, and unarmored defense."
    Archetype(
        "warrior-of-legend", "Warrior of Legend", "Warrior of Legend Dedication", ("fighter",),
        denied={slug: ("heavy",) for slug in ("fighter", "armor-expertise", "armor-mastery")},
        not_applied="also gives a weakness of half your level (minimum 1) to a physical damage type of your choice, "
                    "which is not applied",
    ),
    # 122. "You use Intelligence for your class DC" is a rule element, which
    # `class_dcs` reads.
    Archetype(
        "way-of-the-spellshot", "Way of the Spellshot", "Spellshot Dedication", ("gunslinger",), "gunslinger-way",
    ),
    # 104: "a class that casts spells with a spell repertoire".
    Archetype("wellspring-magic", "Wellspring Magic", "Wellspring Mage Dedication", "spontaneous", slots=_wellspring),
)}


def open_to(conn: sqlite3.Connection, archetype: Archetype, class_slug: str) -> bool:
    """Whether a member of the class can take the archetype."""
    from . import casting, spell_capacity  # which itself uses this module

    if not isinstance(archetype.classes, str):
        return class_slug in archetype.classes
    table = spell_capacity.class_slots(conn, class_slug, 2)
    if not table:
        return False
    if archetype.classes == "elemental":
        # None is a tradition that the bloodline, patron or eidolon decides.
        return casting.class_statement(conn, class_slug)[0] in ("arcane", "primal", None)
    spontaneous = "spell repertoire" in spell_capacity._class_features(conn, class_slug)
    if archetype.classes == "spontaneous":
        return spontaneous
    # The classes named have three 1st-rank slots at 2nd level, where a magus,
    # necromancer or animist has two.
    return not spontaneous and table.get("1") == 3


def recorded(conn: sqlite3.Connection, character: Mapping[str, Any]) -> Archetype | None:
    """The class archetype that a character has, going by the class feature or
    the dedication. A dedication alone doesn't count beside another option of
    the choice that the feature would have been: a cleric can't be a warpriest
    and a battle harbinger."""
    return _read(conn, character)[0]


def problems(conn: sqlite3.Connection, character: Mapping[str, Any]) -> list[str]:
    """Why a class archetype on record isn't applied."""
    return _read(conn, character)[1]


def notes(conn: sqlite3.Connection, character: Mapping[str, Any]) -> list[str]:
    """What the character's class archetype changes that no tool applies, and
    `problems`."""
    archetype, found = _read(conn, character)
    if archetype and archetype.not_applied:
        found.append(f"{archetype.name} {archetype.not_applied}.")
    if archetype:
        taken = _feats(character) & {feat.lower() for feat in archetype.barred}
        found += [f"{archetype.name} doesn't allow {feat}." for feat in archetype.barred if feat.lower() in taken]
    return found


def missing_dedication(conn: sqlite3.Connection, character: Mapping[str, Any]) -> str | None:
    """That a character with a class archetype doesn't have its dedication from
    2nd level: "You choose a class archetype at level 1 and must choose its
    dedication feat as your 2nd level class feat"."""
    archetype = recorded(conn, character)
    if archetype is None or int(character.get("level") or 1) < 2:
        return None
    name = archetype.dedication.lower()
    levels = [
        f[3] if len(f) > 3 and isinstance(f[3], int) else None for f in character.get("feats") or []
        if f and f[0] and str(f[0]).strip().lower() == name
    ]
    if None in levels or 2 in levels:
        return None
    where = f"recorded at level {min(levels)}" if levels else "not recorded"
    return (
        f"{archetype.name} is a class archetype, so {archetype.dedication} has to be the class feat of 2nd level. "
        f"It is {where}."
    )


def _feats(character: Mapping[str, Any]) -> set[str]:
    from .passive_traits import _names_a_skill  # which itself uses this module

    names = {str(f[0]).strip() for f in character.get("feats") or [] if f and f[0] and not _names_a_skill(f)}
    return {n.lower() for name in names for n in (name, strip_trailing_parenthetical(name)) if n}


def _read(conn: sqlite3.Connection, character: Mapping[str, Any]) -> tuple[Archetype | None, list[str]]:
    feats = _feats(character)
    # Replay labels some options: "Primary Edge: Precision".
    options = {str(s).strip().rpartition(": ")[2] for s in character.get("specials") or [] if s}
    options |= {str(s).strip() for s in character.get("specials") or [] if s}
    classes = [
        str(character[key]).strip().lower().replace(" ", "-") for key in ("class", "dualClass") if character.get(key)
    ]
    by_feature, by_dedication = [], []
    for archetype in TABLE.values():
        name = option_key(archetype.name, archetype.tag)
        if any(option_key(text, archetype.tag) == name for text in options | feats):
            by_feature.append(archetype)
        elif archetype.dedication.lower() in feats:
            by_dedication.append(archetype)
    if not by_feature and not by_dedication:
        return None, []
    by_feature, by_dedication = (
        [a for a in found if any(open_to(conn, a, slug) for slug in classes)] for found in (by_feature, by_dedication)
    )
    found: list[str] = []
    for archetype in list(by_dedication):
        if other := _other_option(conn, archetype, options):
            by_dedication.remove(archetype)
            found.append(
                f"{archetype.dedication} belongs to the class archetype {archetype.name}, which takes the place of "
                f"{other}. As {other} is recorded, nothing of {archetype.name} is applied."
            )
    archetype, *others = [*by_feature, *by_dedication] or [None]
    if others:
        found.append(
            f"{' and '.join(a.name for a in (archetype, *others))} are class archetypes, and a character can have only "
            f"one. Only {archetype.name} is applied."
        )
    return archetype, found


def _other_option(conn: sqlite3.Connection, archetype: Archetype, options: Iterable[str]) -> str | None:
    """An option on record of the choice that the archetype's feature settles."""
    if archetype.tag == GROUP:
        return None
    for row in conn.execute(
        "SELECT name FROM entries WHERE +pack = 'class-features' AND other_tags LIKE ? AND name <> ? ORDER BY name",
        (f'%"{archetype.tag}"%', archetype.name),
    ):
        name, key = row["name"], option_key(row["name"], archetype.tag)
        named = re.compile(rf"\b{re.escape(name)}\b")
        if any(option_key(text, archetype.tag) == key or named.search(text) for text in options):
            return name
    return None


def of_options(conn: sqlite3.Connection, class_slug: str, subclasses: Mapping[str, Any]) -> Archetype | None:
    """`recorded` for a character document's `build.subclasses`."""
    picks = {slug for value in subclasses.values() for slug in ([value] if isinstance(value, str) else value or [])}
    return next((a for a in TABLE.values() if a.slug in picks and open_to(conn, a, class_slug)), None)


def replaced(conn: sqlite3.Connection, archetype: Archetype) -> tuple[set[str], dict[str, int]]:
    """The ids of the class features that the archetype takes away, and the
    level of each that it moves to another."""
    row = conn.execute(
        "SELECT raw_json FROM entries WHERE slug = ? AND pack = 'class-features'", (archetype.slug,)
    ).fetchone()
    lost = _suppressed(json.loads(row["raw_json"]).get("system") or {}) if row else set()
    moved = {
        r["id"]: archetype.moved[r["slug"]] for slug in archetype.moved
        for r in conn.execute("SELECT id, slug FROM entries WHERE slug = ? AND pack = 'class-features'", (slug,))
    }
    return lost - moved.keys(), moved


def _suppressed(system: Mapping[str, Any]) -> set[str]:
    listed = (system.get("subfeatures") or {}).get("suppressedFeatures") or []
    return {str(uuid).rpartition(".")[2] for uuid in listed}


def features(
    conn: sqlite3.Connection, archetype: Archetype | None, granted: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """A class's `class_progression.granted_items` as the archetype leaves them,
    with the features that it gives in their place, such as the creeds."""
    if archetype is None:
        return granted
    lost, moved = replaced(conn, archetype)
    found = []
    for item in granted:
        id_ = str(item.get("uuid") or "").rpartition(".")[2]
        if id_ not in lost:
            found.append({**item, "level": moved[id_]} if id_ in moved else item)
    return found + _own_features(conn, archetype)


def _own_features(conn: sqlite3.Connection, archetype: Archetype) -> list[dict[str, Any]]:
    """The class features that an archetype's own feature gives, but for those
    that are an option of some choice."""
    from .awarded_feats import _from_level

    found = []
    for row in conn.execute(
        "SELECT raw_json FROM entries WHERE slug = ? AND pack = 'class-features'", (archetype.slug,)
    ):
        for rule in json.loads(row["raw_json"])["system"].get("rules") or []:
            uuid = str(rule.get("uuid") or "")
            if rule.get("key") != "GrantItem":
                continue
            given = conn.execute(
                "SELECT name, other_tags FROM entries WHERE id = ? AND pack = 'class-features'",
                (uuid.rpartition(".")[2],),
            ).fetchone()
            if given and not json.loads(given["other_tags"] or "[]"):
                found.append({"level": _from_level(rule), "name": given["name"], "uuid": uuid})
    return found


def amend(archetype: Archetype, entry: dict[str, Any]) -> set[str]:
    """Changes an entry of `passive_traits` to what the archetype makes of it,
    and returns the ranks that it no longer gives."""
    if entry["pack"] not in ("classes", "class-features"):
        return set()
    slug, system = entry["slug"], entry["system"]
    if slug in archetype.moved:
        system["level"] = {"value": archetype.moved[slug]}
    if slug in archetype.added:
        system["rules"] = [*(system.get("rules") or []), *archetype.added[slug]]
    denied = set(archetype.denied.get(slug, ()))
    given = (system.get("subfeatures") or {}).get("proficiencies") or {}
    for key in denied:
        given.pop(key, None)
        if entry["pack"] == "classes":
            system["defenses"] = {**(system.get("defenses") or {}), key: 0}
        path = f"system.proficiencies.defenses.{key}.rank"
        system["rules"] = [rule for rule in system.get("rules") or [] if rule.get("path") != path]
    return denied
