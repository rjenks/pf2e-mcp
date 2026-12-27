"""What a class, ancestry, background, heritage or deity gives, and the
statistics of a hazard, for `rules_get_entry` (#65, #163).

A class's or ancestry's description is only flavor text. What it gives is in
structured fields and, for a class, spread over its features. A class's ranks
are worked out level by level with `character_replay.class_state`, so they are
the ranks replay gives a character of that class.

Ranks are given by name, each under the level it is reached at: `{"1":
"trained", "5": "expert"}`. `build_list_classes` has the 0/2/4/6/8 of a
character's `proficiencies` instead, to be copied into one.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Iterator

from . import background_skills, casting, character, character_replay, class_skills, domains, spell_capacity

_LEVELS = range(1, 21)
_ATTRIBUTES = 6
_ATTACKS = ("unarmed", "simple", "martial", "advanced")
_DEFENSES = ("unarmored", "light", "medium", "heavy")

_FAVORED_WEAPON = "deity's favored weapon"
_FOCUS_CASTING = "spellcasting, with focus spells from a feat"

#: {statistic: rank or other value}, as it stands at one level.
_Snapshot = dict[str, Any]


def describe(conn: sqlite3.Connection, entry: Any) -> dict[str, Any] | None:
    """The mechanics of an `entries` row, or None for a kind of entry whose
    description has them, and for one this database has no fields of."""
    reader = {
        "classes": _class, "ancestries": _ancestry, "backgrounds": _background, "heritages": _heritage,
        "deities": _deity, "spells": domains.describe_spell, "hazards": _hazard,
    }.get(entry["pack"])
    return reader(conn, entry) if reader else None


# ----------------------------------------------------------------- classes


def _class(conn: sqlite3.Connection, entry: Any) -> dict[str, Any] | None:
    slug = entry["slug"]
    row = conn.execute("SELECT * FROM class_progression WHERE class_slug = ?", (slug,)).fetchone()
    if not row:
        return None
    stated, ability = casting.class_statement(conn, slug)
    # A class whose subclass sets the tradition needs some tradition to hold its rank.
    tradition = stated or casting.TRADITIONS[0]
    states = {level: character_replay.class_state(conn, slug, level, tradition=tradition) for level in _LEVELS}
    ranks = {level: _ranks(state[1], tradition) for level, state in states.items()}
    other = {level: _other_ranks(state[2], row) for level, state in states.items()}

    features: dict[str, list[str]] = {}
    for feature in states[20][0]:
        features.setdefault(str(feature["level"]), []).append(feature["name"])
    result = {
        "hp": row["hp"],
        "key_ability": json.loads(row["key_ability"] or "[]"),
        "trained_skills": class_skills.apply(slug, json.loads(row["trained_skills"] or "{}")),
        **{
            key: json.loads(row[key] or "[]")
            for key in ("class_feat_levels", "ancestry_feat_levels", "general_feat_levels", "skill_feat_levels",
                        "skill_increase_levels")
        },
        "proficiencies": _nested(_changes(ranks)),
    }
    if any(other.values()):
        result["other_proficiencies"] = _changes(other)
    if by_subclass := _subclass_ranks(conn, slug, row, tradition, ranks, other, states[20][2]):
        result["subclass_proficiencies"] = by_subclass
    if ranks[1].get("spellcasting"):
        result["spellcasting"] = _spellcasting(conn, slug, stated, ability, states[20][0])
    result["class_features"] = features
    return result


def _ranks(proficiencies: dict[str, int], tradition: str) -> _Snapshot:
    """The ranks of one level by statistic. A spellcasting rank only where
    there is one, since "untrained" would read as a statistic of the class."""
    named = {
        key: _rank(proficiencies.get(key, 0))
        for key in ("perception", "fortitude", "reflex", "will", *_ATTACKS, *_DEFENSES)
    }
    named["class_dc"] = _rank(proficiencies["classDC"])
    if spellcasting := casting.tradition_rank({"proficiencies": proficiencies}, tradition):
        named["spellcasting"] = _rank(spellcasting)
    return named


def _rank(value: int) -> str:
    return character.RANK_NAMES[value // 2]


def _changes(snapshots: dict[int, _Snapshot]) -> dict[str, dict[str, Any]]:
    """{statistic: {level: value}} with only the levels where it changes."""
    changes: dict[str, dict[str, Any]] = {}
    for level, snapshot in snapshots.items():
        for key, value in snapshot.items():
            steps = changes.setdefault(key, {})
            if not steps or steps[next(reversed(steps))] != value:
                steps[str(level)] = value
    return changes


def _nested(changes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Weapons and armor in groups of their own, as `build_list_classes` has them."""
    nested = {key: steps for key, steps in changes.items() if key not in (*_ATTACKS, *_DEFENSES)}
    for group, keys in (("attacks", _ATTACKS), ("defenses", _DEFENSES)):
        if found := {key: changes[key] for key in keys if key in changes}:
            nested[group] = found
    return nested


# ------------------------------------------- ranks that aren't the class's


_RANK_PATH = re.compile(r"^system\.(proficiencies\.attacks|saves|proficiencies)\.(.+)\.rank$")
_CHOSEN = "{item|"


def _other_ranks(held: Any, progression: Any) -> _Snapshot:
    """Ranks for part of a weapon category, or for something the player chooses,
    at one level, in words. For a character they are worked out weapon by weapon
    (weapon_ranks.py)."""
    found: dict[str, str] = {}
    labels: dict[str, str] = {}
    best: dict[str, int] = {}

    def give(label: str, rank: Any) -> None:
        if isinstance(rank, int) and rank > best.get(label, 0):
            best[label] = rank

    for entry in held.held.values():
        for rule in held.rules("MartialProficiency", entry):
            label = _weapons(rule.get("definition"))
            labels[str(rule.get("slug"))] = label
            give(label, rule.get("value"))
            if rule.get("sameAs"):
                found[label] = f"as {rule['sameAs']} weapons"
    # The class item names a gunslinger's firearms and an alchemist's bombs here
    # too, but those have rule elements.
    named = json.loads(progression["attacks"] or "{}").get("other") or {}
    if str(named.get("name")).lower() == _FAVORED_WEAPON:
        give(_FAVORED_WEAPON, named.get("rank"))
    for entry in held.held.values():
        for rule in entry["system"].get("rules") or []:
            if rule.get("key") != "ActiveEffectLike" or rule.get("mode") != "upgrade":
                continue
            applies, value = held.holds(rule.get("predicate")), rule.get("value")
            if rule.get("path") == "flags.system.favoredWeaponRank" and applies:
                give(_FAVORED_WEAPON, value)
                continue
            if not (path := _RANK_PATH.match(str(rule.get("path")))):
                continue
            group, key = path.groups()
            if group == "saves" and key.startswith(_CHOSEN) and applies:
                give(f"a saving throw you choose ({entry['name']})", value)
            elif key == "spellcasting" and '"feat:' in json.dumps(rule.get("predicate")):
                give(_FOCUS_CASTING, value)
            elif group == "proficiencies.attacks" and key not in _ATTACKS and applies:
                give(labels.get(key) or f"{re.sub('^weapon-(base|group)-', '', key).replace('-', ' ')}s", value)
    return {**found, **{label: character.RANK_NAMES[rank] for label, rank in best.items()}}


def _atoms(definition: Any) -> Iterator[str]:
    if isinstance(definition, str):
        yield definition
    for part in definition if isinstance(definition, list) else (
        definition.values() if isinstance(definition, dict) else ()
    ):
        yield from _atoms(part)


def _weapons(definition: Any) -> str:
    """The weapons a MartialProficiency rule element is about, in words."""
    atoms = [atom.removeprefix("item:") for atom in _atoms(definition)]
    categories = [atom.removeprefix("category:") for atom in atoms if atom.startswith("category:")]
    groups = [atom.removeprefix("group:") for atom in atoms if atom.startswith("group:")]
    words = [", ".join(categories), "weapons"]
    if groups:
        chosen = groups[0].startswith(_CHOSEN)
        words.append("in a group you choose" if chosen else f"in the {' or '.join(groups)} group")
    if "deity-favored" in atoms:
        words.append("your deity favors")
    if any(atom.startswith("id:") for atom in atoms):
        words = ["the weapon this option gives"]
    return " ".join(word for word in words if word)


def _affects_ranks(conn: sqlite3.Connection, entries: list[dict[str, Any]]) -> bool:
    marks = ",".join("?" for _ in entries)
    return any(
        rule.get("key") == "MartialProficiency"
        or _RANK_PATH.match(str(rule.get("path")))
        or rule.get("path") == "flags.system.favoredWeaponRank"
        for entry in entries for rule in entry["system"].get("rules") or []
    ) or bool(conn.execute(
        f"SELECT 1 FROM item_proficiency_grants WHERE entry_id IN ({marks})", [e["id"] for e in entries]
    ).fetchone())


def _subclass_ranks(
    conn: sqlite3.Connection, slug: str, progression: Any, tradition: str,
    ranks: dict[int, _Snapshot], other: dict[int, _Snapshot], held: Any,
) -> list[dict[str, Any]]:
    """Each option of the class's subclass choices that gives ranks of its own,
    with every statistic that isn't as `ranks` has it for the class."""

    def gives_ranks(tag: str, options: list[str]) -> bool:
        having = character_replay.class_state(conn, slug, 20, {tag: options}, tradition)[2]
        return _affects_ranks(conn, [e for i, e in having.held.items() if i not in held.held])

    usual, usual_other = _changes(ranks), _changes(other)
    choices: dict[str, dict[str, str]] = {}
    for tag, option in sorted(held.offered_options(), key=lambda o: (o[0], o[1]["name"])):
        choices.setdefault(tag, {})[option["slug"]] = option["name"]
    found = []
    for tag, options in choices.items():
        # All at once first: most choices have no such option.
        if not gives_ranks(tag, list(options)):
            continue
        for option, name in options.items():
            if not gives_ranks(tag, [option]):
                continue
            gained = character_replay.option_level(conn, slug, tag, option)
            own_ranks, own_other = {}, {}
            for level in _LEVELS:
                picks = {tag: [option]} if level >= gained else {}
                _, proficiencies, now = character_replay.class_state(conn, slug, level, picks, tradition)
                own_ranks[level] = _ranks(proficiencies, tradition)
                own_other[level] = _other_ranks(now, progression)
            differs = {k: v for k, v in _changes(own_ranks).items() if v != usual.get(k)}
            differs_other = {k: v for k, v in _changes(own_other).items() if v != usual_other.get(k)}
            if differs or differs_other:
                found.append({
                    "choice": tag, "option": name, **_nested(differs),
                    **({"other_proficiencies": differs_other} if differs_other else {}),
                })
    return found


# ------------------------------------------------------------ spellcasting


def _spellcasting(
    conn: sqlite3.Connection, slug: str, tradition: str | None, ability: str | None, features: list[dict[str, Any]]
) -> dict[str, Any]:
    result: dict[str, Any] = {"tradition": tradition, "ability": ability}
    names = {feature["name"] for feature in features}
    if not any(name.endswith("Spellcasting") for name in names):
        return {**result, "type": "focus"}
    rows = {level: spell_capacity.class_slots(conn, slug, level) or {} for level in _LEVELS}
    result["type"] = "spontaneous" if "Spell Repertoire" in names else "prepared"
    # None: a database built before this class's table was read.
    result["spell_slots"] = _slots(rows) or None
    if apparition := _slots({level: row.get("apparition") or {} for level, row in rows.items()}):
        result["apparition_spell_slots"] = apparition
    return result


def _slots(rows: dict[int, dict[str, Any]]) -> dict[str, dict[str, int]]:
    """{spell rank: {level: slots}}."""
    met: dict[str, int] = {}
    snapshots = {}
    for level, row in rows.items():
        now = {rank: count for rank, count in row.items() if isinstance(count, int)}
        met.update(dict.fromkeys(now, 0))
        snapshots[level] = {**met, **now}
    return _changes(snapshots)


# ------------------------------- ancestries, backgrounds, heritages, deities


def _system(entry: Any) -> dict[str, Any]:
    return json.loads(entry["raw_json"]).get("system") or {}


def _boosts(raw: dict[str, Any] | None) -> list[Any]:
    """Each boost or flaw: an attribute, a list to choose from, or "free"."""
    offered = [slot.get("value") or [] for slot in (raw or {}).values()]
    return [
        "free" if len(options) == _ATTRIBUTES else options[0] if len(options) == 1 else options
        for options in offered if options
    ]


def _granted_names(system: dict[str, Any]) -> list[str]:
    return [item["name"] for item in (system.get("items") or {}).values()]


def _ancestry(conn: sqlite3.Connection, entry: Any) -> dict[str, Any]:
    system = _system(entry)
    more = system.get("additionalLanguages") or {}
    return {
        "hp": system.get("hp"),
        "size": system.get("size"),
        "speed": system.get("speed"),
        "vision": system.get("vision"),
        "boosts": _boosts(system.get("boosts")),
        "flaws": _boosts(system.get("flaws")),
        "languages": (system.get("languages") or {}).get("value") or [],
        "additional_languages": {"count": more.get("count") or 0, "options": more.get("value") or []},
        "features": _granted_names(system),
    }


def _background(conn: sqlite3.Connection, entry: Any) -> dict[str, Any]:
    system = _system(entry)
    row = conn.execute(
        "SELECT trained_skills FROM background_boosts WHERE background_slug = ?", (entry["slug"],)
    ).fetchone()
    return {
        "boosts": _boosts(system.get("boosts")),
        "trained_skills": background_skills.apply(
            entry["slug"], json.loads((row and row[0]) or "{}"), entry["description"]
        ),
        "feats": _granted_names(system),
    }


def _heritage(conn: sqlite3.Connection, entry: Any) -> dict[str, Any]:
    """Its effects are in the description, but not whose heritage it is."""
    ancestry = _system(entry).get("ancestry")
    return {"ancestry": ancestry["name"] if ancestry else None, "versatile": not ancestry}


def _deity(conn: sqlite3.Connection, entry: Any) -> dict[str, Any]:
    """What a deity gives a cleric or champion. Its edicts and anathema are in
    the description."""
    system = _system(entry)

    def names(pack: str, column: str, keys: list[str]) -> dict[str, str]:
        marks = ",".join("?" for _ in keys)
        return {row[0]: row[1] for row in conn.execute(
            f"SELECT {column}, name FROM entries WHERE pack = ? AND {column} IN ({marks})", (pack, *keys)
        )}

    weapons = system.get("weapons") or []
    weapon_names = names("equipment", "slug", weapons)
    spells = {rank: str(uuid).rpartition(".")[2] for rank, uuid in (system.get("spells") or {}).items()}
    spell_names = names("spells", "id", list(spells.values()))
    sanctification = system.get("sanctification")
    return {
        "category": system.get("category"),
        "divine_attribute": system.get("attribute") or [],
        "divine_font": system.get("font") or [],
        "divine_skill": system.get("skill") or [],
        "favored_weapon": [weapon_names.get(slug, slug.replace("-", " ").capitalize()) for slug in weapons],
        "sanctification": {
            "required": sanctification["modal"] == "must", "options": sanctification["what"],
        } if sanctification else None,
        # A legacy spell that this database leaves out has no name to give.
        "cleric_spells": {rank: spell_names.get(spells[rank], spells[rank]) for rank in sorted(spells, key=int)},
        **(domains.describe_deity(conn, entry) or {}),
    }


# ----------------------------------------------------------------- hazards


def _hazard(conn: sqlite3.Connection, entry: Any) -> dict[str, Any]:
    """A hazard's statistics. Where a hazard has no such statistic the upstream
    data has a 0, or an AC of 10 beside no Hit Points, so only the others are
    given."""
    raw = json.loads(entry["raw_json"])
    system = raw.get("system") or {}
    details, attributes = system.get("details") or {}, system.get("attributes") or {}
    hp, stealth = attributes.get("hp") or {}, attributes.get("stealth") or {}
    result: dict[str, Any] = {"complex": bool(details.get("isComplex"))}
    if stealth.get("value"):
        result["stealth"] = {"modifier": stealth["value"], "dc": 10 + stealth["value"]}
    if stealth.get("details"):
        result.setdefault("stealth", {})["details"] = stealth["details"]
    result["disable"] = details.get("disable") or None
    if hp.get("max"):
        if ac := (attributes.get("ac") or {}).get("value"):
            result["ac"] = ac
        result |= {
            "saves": {
                name: save["value"] for name, save in (system.get("saves") or {}).items() if save.get("value")
            },
            "hardness": attributes.get("hardness") or 0,
            "hp": hp["max"],
            **({"hp_details": hp["details"]} if hp.get("details") else {}),
        }
    for key in ("immunities", "weaknesses", "resistances"):
        if listed := attributes.get(key):
            result[key] = [
                {"type": item["type"], "value": item["value"]} if "value" in item else item["type"] for item in listed
            ]
    items = [(item, item.get("system") or {}) for item in raw.get("items") or []]
    result["actions"] = [
        {
            "name": item["name"],
            "action_type": (own.get("actionType") or {}).get("value"),
            "traits": (own.get("traits") or {}).get("value") or [],
            "description": (own.get("description") or {}).get("value") or "",
        }
        for item, own in items if item.get("type") == "action"
    ]
    if attacks := [
        {
            "name": item["name"],
            "attack": (own.get("bonus") or {}).get("value"),
            "damage": [f"{roll['damage']} {roll['damageType']}" for roll in (own.get("damageRolls") or {}).values()],
            "traits": (own.get("traits") or {}).get("value") or [],
            "effects": (own.get("attackEffects") or {}).get("value") or [],
            "description": (own.get("description") or {}).get("value") or "",
        }
        for item, own in items if item.get("type") == "melee"
    ]:
        result["strikes"] = attacks
    for key in ("routine", "reset"):
        if details.get(key):
            result[key] = details[key]
    return result
