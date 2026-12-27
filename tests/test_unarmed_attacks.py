"""Strikes that no weapon is recorded for (#160): the fist, what an ancestry, a
feat, a stance or an instinct gives, and the melee usage of a combination weapon."""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import build_tools, character_import, character_replay, sheet, strikes, unarmed_attacks
from pf2e_mcp.server import passive_traits

WRAPS = {"item": "handwraps-of-mighty-blows", "runes": ["weapon-potency-1", "striking"], "invested": True}


def _document(class_slug: str, level: int, *carried, choices=(), subclasses=None, **build) -> dict:
    """`choices` are (level, slot, pick) or (level, slot, pick, parameter)."""
    plan = [{"level": n, "choices": []} for n in range(1, level + 1)]
    for at, slot, pick, *parameter in choices:
        plan[at - 1]["choices"].append({"slot": slot, "pick": pick, **({"parameter": parameter[0]} if parameter else {})})
    return {
        "schemaVersion": 1, "identity": {"name": "Test", "currentLevel": level},
        "build": {"ancestry": "human", "background": "warrior", "class": class_slug, "subclasses": subclasses or {}, **build},
        "plan": plan, "gear": {"carried": [{"item": i} if isinstance(i, str) else i for i in carried]},
    }


def _strikes(conn, document: dict, **modifiers: int) -> dict:
    record = character_replay.at_level(document, None, conn)
    record["abilities"].update({a: 10 + 2 * modifier for a, modifier in modifiers.items()})
    return build_tools.calculate_derived_stats(record)["strikes"]


def _rows(found: dict) -> list[tuple[str, int, str]]:
    return [(a["name"], a["attack"], a["damage"]) for a in found["attacks"]]


def _exported(*weapons: dict, **more) -> dict:
    return {
        "name": "Test", "class": "Fighter", "ancestry": "Human", "level": 4,
        "abilities": {"str": 18, "dex": 14, "con": 10, "int": 10, "wis": 10, "cha": 10},
        "proficiencies": dict.fromkeys(("unarmed", "simple", "martial"), 2), "feats": [], "specials": [], "armor": [],
        "equipment": [], "weapons": [{"pot": 0, "str": "", "runes": [], **weapon} for weapon in weapons], **more,
    }


# ------------------------------------------------------------------------ the fist

def test_everyone_has_a_fist_after_their_weapons(conn):
    """"1d4 B", agile, finesse, nonlethal, unarmed (Player Core pg. 277)."""
    assert _rows(_strikes(conn, _document("wizard", 1), str=0, dex=2)) == [("Fist", 5, "1d4")]
    rows = _rows(_strikes(conn, _document("fighter", 1, "longsword"), str=4))
    assert rows == [("Longsword", 9, "1d8+4"), ("Fist", 9, "1d4+4")]


@pytest.mark.parametrize("level, choices, carried, rows", [
    (1, [], [], [("Fist", 7, "1d6+2")]),
    (4, [(1, "classFeat", "tiger-stance"), (4, "classFeat", "crane-stance")], [WRAPS], [
        ("Fist", 11, "2d6+2"), ("Tiger Claw (in Tiger Stance)", 11, "2d8+2"), ("Crane Wing (in Crane Stance)", 11, "2d6+2"),
    ]),
    # Expert Strikes at 5th and Weapon Specialization at 7th.
    (10, [(1, "classFeat", "crane-stance")], [WRAPS, "bo-staff"], [
        ("Fist", 19, "2d6+4"), ("Crane Wing (in Crane Stance)", 19, "2d6+4"), ("Bo Staff", 2, "1d8+2"),
    ]),
])
def test_a_monks_unarmed_attacks_come_first(conn, level, choices, carried, rows):
    found = _strikes(conn, _document("monk", level, *carried, choices=choices), str=2, dex=4)
    assert _rows(found) == rows
    assert {a.get("note") for a in found["attacks"] if a["name"] != "Bo Staff"} == {
        "no penalty for a lethal attack (Powerful Fist)"
    }


def test_the_entries_that_allow_a_lethal_attack_are_known(conn):
    """Their text is all that says so, so a new wording has to be noticed."""
    found = {
        row["slug"] for row in conn.execute(
            "SELECT slug, description FROM entries WHERE pack IN ('feats', 'class-features', 'heritages')"
        ) if unarmed_attacks.LETHAL.search(passive_traits._plain_text(row["description"]))
    }
    assert found == {
        "arcane-fists", "martial-artist-dedication", "powerful-fist", "spirit-warrior-dedication", "warrior-automaton",
        "warrior-jotunborn", "wrestler-dedication",
    }


# ------------------------------------------------------- what is recorded as a weapon

def test_a_recorded_attack_keeps_its_runes_and_is_not_listed_twice(conn):
    fist = {"name": "Fist", "prof": "unarmed", "die": "d4", "damageType": "B", "pot": 1, "str": "striking"}
    claw = {"name": "Special Unarmed Tiger Claw", "prof": "unarmed", "die": "d8", "damageType": "S", "pot": 1}
    found = build_tools.calculate_derived_stats(
        _exported(fist, claw, feats=[["Tiger Stance", None, "Class Feat", 1]])
    )["strikes"]
    assert sorted(_rows(found)) == [("Fist", 11, "2d4+4"), ("Special Unarmed Tiger Claw (in Tiger Stance)", 11, "1d8+4")]


def test_a_beak_is_recorded_by_the_name_of_what_gives_it(conn):
    beak = {"name": "Sharp Beak", "prof": "unarmed", "die": "d6", "damageType": "P"}
    found = build_tools.calculate_derived_stats(_exported(beak, ancestry="Tengu", specials=["Sharp Beak"]))["strikes"]
    assert sorted(name for name, *_ in _rows(found)) == ["Fist", "Sharp Beak"]


# ---------------------------------------------------------------------- handwraps

def test_handwraps_are_for_unarmed_attacks_and_no_weapon(conn):
    found = _strikes(conn, _document("fighter", 4, "longsword", WRAPS), str=4)
    assert _rows(found) == [("Fist", 13, "2d4+4"), ("Longsword", 12, "1d8+4")]


def test_handwraps_have_to_be_invested(conn):
    found = _strikes(conn, _document("fighter", 4, "longsword", {**WRAPS, "invested": False}), str=4)
    assert _rows(found) == [("Longsword", 12, "1d8+4"), ("Fist", 12, "1d4+4")]
    assert any("Handwraps of Mighty Blows" in note and "`invested`" in note for note in found["not_counted"])


@pytest.mark.parametrize("record", [
    {"weapons": [{"name": "Handwraps of Mighty Blows", "prof": "unarmed", "die": "d4", "pot": 1, "str": "striking"}]},
    {"equipment": [["Handwraps of Mighty Blows (+1 Striking)", 1, "Invested"]]},
])
def test_an_export_has_handwraps_in_two_places(conn, record):
    build = _exported(**{"weapons": [], **record}) if "equipment" in record else _exported(*record["weapons"])
    assert _rows(build_tools.calculate_derived_stats(build)["strikes"]) == [("Fist", 11, "2d4+4")]


def test_handwraps_survive_an_import(conn):
    """Pathbuilder lists the property runes only with the attack itself."""
    claw = {"name": "Special Unarmed Tiger Claw", "prof": "unarmed", "die": "d8", "pot": 1, "str": "striking",
            "runes": ["Flaming"]}
    build = _exported(claw, equipment=[["Handwraps of Mighty Blows (+1 Striking)", 1, "Invested"]])
    document = character_import.from_pathbuilder({"build": build}, conn)
    wraps = {"item": "handwraps-of-mighty-blows", "runes": ["flaming", "weapon-potency-1", "striking"], "invested": True}
    assert document["gear"]["carried"] == [wraps]
    again = character_import.from_pathbuilder(character_import.to_pathbuilder(document, None, conn), conn)
    assert again["gear"]["carried"] == [wraps]


def test_an_attacks_runes_without_handwraps_are_reported(conn):
    fist = {"name": "Fist", "prof": "unarmed", "die": "d4", "pot": 2, "str": "striking"}
    document = character_import.from_pathbuilder({"build": _exported(fist)}, conn)
    assert any("runes of Fist" in line for line in document["_import"]["unresolved"])


# ------------------------------------------------------- ancestries and instincts

@pytest.mark.parametrize("build, choices, attack", [
    ({"ancestry": "catfolk", "heritage": "clawed-catfolk"}, [], ("Claw", 9, "1d6+4")),
    ({"ancestry": "lizardfolk"}, [], ("Claw", 9, "1d4+4")),
    ({"ancestry": "lizardfolk"}, [(1, "ancestryFeat", "iruxi-armaments", "claw")], ("Claw", 9, "1d6+4")),
    ({"ancestry": "lizardfolk"}, [(1, "ancestryFeat", "iruxi-armaments", "tail")], ("Tail", 9, "1d6+4")),
    ({"ancestry": "tengu"}, [], ("Beak", 9, "1d6+4")),
])
def test_an_ancestrys_attacks(conn, build, choices, attack):
    rows = _rows(_strikes(conn, _document("fighter", 1, "longsword", choices=choices, **build), str=4))
    assert attack in rows
    assert (rows[0][0], rows[-1][0]) == ("Longsword", "Fist")


def test_an_animal_instincts_attacks_are_there_while_raging(conn):
    """A bear's jaws and claws, with Rage and the specialization ability."""
    document = _document(
        "barbarian", 7, "greataxe", choices=[(1, "other", "animal-instinct", "bear")],
        subclasses={"barbarian-instinct": "animal-instinct"},
    )
    rows = _rows(_strikes(conn, document, str=4))
    assert rows[:2] == [("Jaws (while raging)", 15, "1d12+11"), ("Claw (while raging)", 15, "1d8+8")]
    assert ("Greataxe", 15, "1d12+6") in rows


def test_an_animal_that_isnt_recorded_is_one_note(conn):
    document = _document("barbarian", 1, "greataxe", subclasses={"barbarian-instinct": "animal-instinct"})
    found = _strikes(conn, document, str=4)
    assert [name for name, *_ in _rows(found)] == ["Greataxe", "Fist"]
    [note] = [note for note in found["not_counted"] if "isn't recorded" in note]
    assert "'animal-instinct'" in note and "`parameter`" in note


def test_every_unarmed_attack_has_a_name_and_a_die(conn):
    """Each `Strike` rule of what a character can have, read alone."""
    for row in conn.execute(
        "SELECT name, slug, pack, raw_json FROM entries WHERE pack IN "
        "('feats', 'class-features', 'heritages', 'ancestry-features', 'feat-effects') AND raw_json LIKE '%\"Strike\"%'"
    ).fetchall():
        entry = {**dict(row), "system": json.loads(row["raw_json"])["system"]}
        for rule in entry["system"].get("rules") or []:
            if rule.get("key") != "Strike" or not ((rule.get("damage") or {}).get("base") or {}).get("die"):
                continue
            weapon = unarmed_attacks._as_weapon(rule, entry, 1)
            assert re.fullmatch(r"[A-Z][^{}.]+", weapon["name"]), (row["slug"], weapon["name"])
            assert re.fullmatch(r"d\d+|\{.+\}", str(weapon["system"]["damage"]["die"])), row["slug"]


# --------------------------------------------------------------- combination weapons

MUSKET = {"item": "axe-musket", "runes": ["weapon-potency-1", "striking", "vorpal"]}


def test_a_combination_weapon_has_a_strike_for_each_usage(conn):
    """A gunslinger is a master with both: "proficiency with firearms and
    crossbows" is for the melee usage too (Slinger's Precision)."""
    found = _strikes(conn, _document("gunslinger", 5, MUSKET), str=2, dex=4)
    assert _rows(found)[:2] == [("Axe Musket", 16, "2d6 + 1d4 precision"), ("Axe Musket - Melee", 14, "2d8+2")]
    assert [(a["type"], a["rank"]) for a in found["attacks"][:2]] == [("piercing", 6), ("slashing", 6)]


@pytest.mark.parametrize("names", [
    ["Axe Musket"], ["Axe Musket - Melee"], ["Axe Musket", "Axe Musket - Melee"], ["Axe Musket - Melee", "Axe Musket"],
])
def test_an_export_that_splits_the_weapon_has_no_more_rows(conn, names):
    build = _exported(*({"name": name, "prof": "martial"} for name in names))
    rows = _rows(build_tools.calculate_derived_stats(build)["strikes"])
    assert sorted(name for name, *_ in rows) == ["Axe Musket", "Axe Musket - Melee", "Fist"]


def test_an_exports_weapon_stays_one_weapon(conn):
    export = character_import.to_pathbuilder(_document("gunslinger", 5, MUSKET), None, conn)
    assert [weapon["name"] for weapon in export["build"]["weapons"]] == ["Axe Musket"]


def test_a_property_rune_is_for_the_usage_it_fits(conn):
    """"A vorpal axe musket" has the rune's effects only with the slashing axe
    (Combination, Treasure Vault (Remastered) pg. 217)."""
    record = character_replay.at_level(_document("gunslinger", 5, MUSKET), None, conn)
    found = strikes.derive(
        conn, record, abilities=record["abilities"], prof_level=5, proficiencies=record["proficiencies"], favored=[],
    )
    runes = {row.name: [str(rune).lower() for rune in row.runed.get("runes") or []] for row in found.rows}
    assert "vorpal" not in runes["Axe Musket"] and "vorpal" in runes["Axe Musket - Melee"]


# ------------------------------------------------------------------------ the sheet

def test_the_fist_takes_no_room_from_a_weapon(conn, tmp_path):
    """It is a line under the table when there is no room in it, and a page is
    only added for weapons."""
    weapons = ["longsword", "composite-longbow", "mace", "warhammer", "greataxe", "flail", "scimitar", "falchion", "glaive"]
    shown = {}
    for count in range(5, len(weapons) + 1):
        out = tmp_path / "sheet.html"
        continued = sheet.render_character_sheet(_document("rogue", 5, *weapons[:count]), str(out))["rendered"][
            "strikes_continued"]
        page = out.read_text(encoding="utf-8").split('<section class="page')[1]
        names = re.findall(r'<div class="wn">(.*?)</div>', page)
        shown[count] = "table" if names[-1] == "Fist" else "line" if "<b>Fist +" in page else "next page"
        assert (shown[count] == "next page") == bool(continued)
        assert continued or len(names) - (names[-1] == "Fist") == count
    assert list(dict.fromkeys(shown.values())) == ["table", "line", "next page"], shown
