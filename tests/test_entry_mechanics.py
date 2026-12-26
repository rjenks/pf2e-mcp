"""rules_get_entry says what a class, ancestry, background or heritage gives (#65)."""

from __future__ import annotations

import functools
import json
from typing import Any

import pytest

from pf2e_mcp.server import character, character_replay, class_skills, passive_traits
from pf2e_mcp.server.rules_tools import rules_explain, rules_get_entry

CLASSES = sorted(class_skills.AUDITED)
#: What a character's `proficiencies` calls a statistic, where it differs.
REPLAY_KEYS = {"class_dc": "classDC", "spellcasting": "castingDivine"}


@pytest.fixture(scope="module", autouse=True)
def _mapped(conn):
    """Memory-mapped, the database takes the hundreds of replays here a third of the time."""
    conn.execute("PRAGMA mmap_size = 268435456")


@functools.cache
def _class(slug: str) -> dict[str, Any]:
    return rules_get_entry(slug=slug)["mechanics"]


def _at(steps: dict[str, Any], level: int) -> Any:
    return next((value for at, value in reversed(steps.items()) if int(at) <= level), None)


def _flat(ranks: dict[str, Any]) -> dict[str, dict[str, str]]:
    rest = {k: v for k, v in ranks.items() if k not in ("attacks", "defenses", "choice", "option", "other_proficiencies")}
    return {**rest, **ranks.get("attacks", {}), **ranks.get("defenses", {})}


def _replayed(conn, cls: str, level: int, subclasses: dict[str, Any]) -> dict[str, Any]:
    return character_replay.at_level({
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": level},
        "build": {
            "ancestry": "dwarf", "heritage": "death-warden-dwarf", "background": "field-medic",
            "class": cls, "subclasses": subclasses,
        },
        "plan": [{"level": n} for n in range(1, level + 1)],
        "spellcasting": {"entries": [{"name": "Spells", "type": "prepared", "tradition": "divine", "ability": "wis"}]},
    }, level, conn)


def _assert_agrees(ranks: dict[str, dict[str, str]], build: dict[str, Any], where: tuple) -> None:
    for name, steps in ranks.items():
        have = character.RANK_NAMES[build["proficiencies"].get(REPLAY_KEYS.get(name, name), 0) // 2]
        assert (_at(steps, build["level"]) or "untrained") == have, (*where, build["level"], name)
    if "spellcasting" not in ranks:
        assert "castingDivine" not in build["proficiencies"], where


# ----------------------------------------------------- agreement with replay


@pytest.mark.parametrize("cls", CLASSES)
def test_a_class_has_the_ranks_and_features_replay_gives_it(conn, cls):
    mechanics = _class(cls)
    ranks = _flat(mechanics["proficiencies"])
    assert len(ranks) == 13 + ("spellcasting" in ranks)
    for level in range(1, 21):
        build = _replayed(conn, cls, level, {})
        _assert_agrees(ranks, build, (cls,))
        assert build["_derivation"]["automatic_features"] == [
            f"L{at} {name}" for at, names in mechanics["class_features"].items() if int(at) <= level for name in names
        ]


def test_a_subclass_option_has_the_ranks_replay_gives_it(conn):
    """At every level for an option listed as changing ranks. The others must
    leave them as they are."""
    listed = 0
    for cls in CLASSES:
        mechanics = _class(cls)
        base = _flat(mechanics["proficiencies"])
        rows = {(r["choice"], r["option"]): r for r in mechanics.get("subclass_proficiencies", [])}
        held = passive_traits.recorded_entries(conn, {"class": rules_get_entry(slug=cls)["name"], "level": 20})
        unlisted: dict[str, list[str]] = {}
        for tag, option in held.offered_options():
            row = rows.pop((tag, option["name"]), None)
            if not row:
                unlisted.setdefault(tag, []).append(option["slug"])
                continue
            listed += 1
            for level in range(1, 21):
                build = _replayed(conn, cls, level, {tag: option["slug"]})
                _assert_agrees({**base, **_flat(row)}, build, (cls, option["name"]))
        assert not rows, cls
        for tag, options in unlisted.items():
            _assert_agrees(base, _replayed(conn, cls, 20, {tag: options}), (cls, tag))
    assert listed >= 8


# -------------------------------------------------------------- what it says


def _better(one: dict[str, str], other: dict[str, str]) -> list[int]:
    ranks = character.RANK_NAMES
    return [n for n in range(1, 21) if ranks.index(_at(one, n)) > ranks.index(_at(other, n))]


def test_two_classes_attack_progressions_can_be_compared():
    """The issue's question. A druid never gets martial weapons, though both
    have a class feature named Weapon Expertise."""
    martial = {cls: _class(cls)["proficiencies"]["attacks"]["martial"] for cls in ("fighter", "ranger", "champion", "druid")}
    assert martial["ranger"] == martial["champion"] == {"1": "trained", "5": "expert", "13": "master"}
    assert martial["druid"] == {"1": "untrained"}
    assert _better(martial["fighter"], martial["ranger"]) == [1, 2, 3, 4, 19, 20]
    assert _better(martial["ranger"], martial["fighter"]) == []


@pytest.mark.parametrize("cls, label, steps", [
    # Fighter Weapon Mastery: "increases to master with the simple weapons,
    # martial weapons, and unarmed attacks in that group"; Weapon Legend.
    ("fighter", "unarmed, simple, martial weapons in a group you choose", {"5": "master", "13": "legendary"}),
    ("gunslinger", "martial weapons in the firearm or crossbow group",
     {"1": "expert", "5": "master", "13": "legendary"}),
    ("alchemist", "alchemical bombs", {"1": "trained", "7": "expert", "15": "master"}),
    ("champion", "advanced weapons your deity favors", {"1": "as martial weapons"}),
    ("cleric", "deity's favored weapon", {"1": "trained"}),
    ("monk", "a saving throw you choose (Third Path to Perfection)", {"15": "legendary"}),
    ("ranger", "spellcasting, with focus spells from a feat", {"9": "expert", "17": "master"}),
])
def test_ranks_replay_leaves_out_are_stated(cls, label, steps):
    assert _class(cls)["other_proficiencies"][label] == steps


def test_a_doctrine_names_the_ranks_it_gives():
    rows = {r["option"]: r for r in _class("cleric")["subclass_proficiencies"]}
    assert set(rows) == {"Battle Creed", "Cloistered Cleric", "Warpriest"}
    warpriest = rows["Warpriest"]
    assert warpriest["choice"] == "cleric-doctrine"
    assert warpriest["attacks"]["martial"] == {"1": "untrained", "3": "trained", "7": "expert"}
    assert warpriest["other_proficiencies"] == {
        "deity's favored weapon": {"1": "trained", "7": "expert", "19": "master"}
    }
    assert rows["Cloistered Cleric"]["spellcasting"] == {
        "1": "trained", "7": "expert", "15": "master", "19": "legendary"
    }
    assert "perception" not in warpriest  # as for every cleric


def test_the_rest_of_a_class():
    ranger = _class("ranger")
    assert ranger["hp"] == 10
    assert ranger["key_ability"] == ["dex", "str"]
    # Nature is missing upstream; `class_skills.apply` adds it.
    assert set(ranger["trained_skills"]["fixed"]) == {"nature", "survival"}
    assert ranger["class_feat_levels"][:3] == [1, 2, 4]
    assert ranger["skill_increase_levels"][0] == 3
    assert "Hunt Prey" in ranger["class_features"]["1"]
    assert "spellcasting" not in ranger


def test_spell_slots_by_rank_and_level():
    wizard = _class("wizard")["spellcasting"]
    assert (wizard["tradition"], wizard["ability"], wizard["type"]) == ("arcane", "int", "prepared")
    assert wizard["spell_slots"]["3"] == {"5": 2, "6": 3}
    sorcerer = _class("sorcerer")["spellcasting"]
    assert (sorcerer["tradition"], sorcerer["type"]) == (None, "spontaneous")
    assert _class("champion")["spellcasting"] == {"tradition": "divine", "ability": "cha", "type": "focus"}


def test_an_animists_two_sets_of_slots(conn):
    row = conn.execute("SELECT slots FROM class_spell_slots WHERE class_slug = 'animist' AND level = 1").fetchone()
    spellcasting = _class("animist")["spellcasting"]
    assert spellcasting["type"] == "prepared"
    if not row or not json.loads(row["slots"] or "null"):
        assert spellcasting["spell_slots"] is None
        pytest.skip("This database was built before the animist's table was read.")
    assert spellcasting["spell_slots"]["1"] == {"1": 1, "2": 2}
    assert spellcasting["apparition_spell_slots"]["1"] == {"1": 1, "10": 2}


@pytest.mark.parametrize("cls", ["cleric", "psychic", "wizard"])
def test_a_class_stays_small(cls):
    """Not a dump of `raw_json`."""
    assert len(json.dumps(_class(cls))) < 4000


# ---------------------------------------- ancestries, backgrounds, heritages


def test_an_ancestry_a_background_and_a_heritage():
    assert rules_get_entry(slug="dwarf")["mechanics"] == {
        "hp": 10, "size": "med", "speed": 20, "vision": "darkvision",
        "boosts": ["con", "wis", "free"], "flaws": ["cha"], "languages": ["common", "dwarven"],
        "additional_languages": {
            "count": 0, "options": ["gnomish", "goblin", "jotun", "orcish", "petran", "sakvroth"],
        },
        "features": ["Clan Dagger"],
    }
    assert rules_get_entry(slug="acolyte")["mechanics"] == {
        "boosts": [["int", "wis"], "free"],
        "trained_skills": {"fixed": ["religion"], "lore": ["Scribing Lore"]},
        "feats": ["Student of the Canon"],
    }
    assert rules_get_entry(slug="ancient-blooded-dwarf")["mechanics"] == {"ancestry": "Dwarf", "versatile": False}
    assert rules_get_entry(slug="nephilim")["mechanics"] == {"ancestry": None, "versatile": True}


def test_every_such_entry_has_mechanics_and_no_other(conn):
    for pack in ("ancestries", "backgrounds", "heritages"):
        for (id_,) in conn.execute("SELECT id FROM entries WHERE pack = ?", (pack,)).fetchall():
            assert rules_get_entry(id=id_)["mechanics"], id_
    assert "mechanics" not in rules_get_entry(slug="toughness")
    assert all("mechanics" not in e for e in rules_explain("frightened"))
