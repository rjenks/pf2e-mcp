"""Proficiency with some weapons only (#134): which entries give it, and what
replay, the sheet, derived statistics and an export make of it."""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import build_tools, character_import, character_replay, sheet, weapon_ranks


def _document(cls: str, level: int, weapons: tuple = (), picks: tuple = (), **build) -> dict:
    """`picks` are (level, slot, slug) and perhaps the choice made in it."""
    plan = {n: {"level": n, "choices": []} for n in range(1, level + 1)}
    for at, slot, pick, *parameter in picks:
        plan[at]["choices"].append({"slot": slot, "pick": pick, **({"parameter": parameter[0]} if parameter else {})})
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": level},
        "build": {
            "ancestry": "human", "heritage": "versatile-human", "background": "acolyte", "class": cls, **build
        },
        "plan": list(plan.values()),
        "gear": {"carried": [{"item": weapon} for weapon in weapons]},
    }


def _specific(state: dict) -> dict[str, list[str]]:
    return {rank: names for rank, names in state["specificProficiencies"].items() if names}


# --------------------------------------------------------- the whole database

#: The atoms of a definition that `_weapon_atoms` gives a weapon.
_KNOWN = re.compile(
    r"item:(type:(?:weapon|shield)|melee|deity-favored|(slug|base|category|group|trait|usage:hands|ranged-usage:(?:group|trait)):[\w-]+|[\w-]+)"
    r"|item:(base|group):\{item\|flags\.system\.rulesSelections\.\w+\}"
)


#: "One weapon of your choice" that another feat of the archetype named.
_LEFT_OUT = {("gird-champion", "item:base:{actor|flags.system.godlingWeapon}")}


def _atoms(definition) -> list[str]:
    if isinstance(definition, str):
        return [definition]
    if isinstance(definition, dict):
        return [atom for value in definition.values() for atom in _atoms(value)]
    return [atom for part in definition for atom in _atoms(part)]


def _rules(conn, key: str):
    for row in conn.execute(
        "SELECT slug, raw_json FROM entries WHERE pack IN ('ancestry-features', 'backgrounds', 'class-features', "
        "'classes', 'feats', 'heritages') AND raw_json LIKE ?", (f"%{key}%",)
    ):
        for rule in json.loads(row["raw_json"])["system"].get("rules") or []:
            if rule.get("key") == key:
                yield row["slug"], rule


def test_every_definition_can_be_evaluated(conn):
    odd = {
        (slug, atom)
        for slug, rule in _rules(conn, "MartialProficiency") if rule.get("kind") != "defense"
        for atom in _atoms(rule["definition"])
        if not _KNOWN.fullmatch(atom) and not atom.startswith(weapon_ranks.UNSETTLED)
    }
    assert odd <= _LEFT_OUT


def test_every_rank_can_be_evaluated(conn):
    odd = set()
    for slug, rule in _rules(conn, "MartialProficiency"):
        if not rule.get("sameAs") and rule.get("kind") != "defense":
            value = rule.get("value", 1)
            if weapon_ranks._Ranks._value(value)[0] == 0:
                odd.add((slug, str(value)))
    for slug, rule in _rules(conn, "ActiveEffectLike"):
        path = str(rule.get("path"))
        match = weapon_ranks._PATH.fullmatch(path)
        if path == weapon_ranks._FAVORED or match and match[1] not in weapon_ranks.CATEGORIES:
            if rule.get("mode") != "upgrade" or weapon_ranks._Ranks._value(rule["value"])[0] == 0:
                odd.add((slug, str(rule.get("value"))))
    assert odd == set()


def test_every_weapon_chosen_in_words_is_listed(conn):
    """Entries that make a chosen weapon easier with no rule element for it."""
    found = {
        row["slug"] for row in conn.execute(
            "SELECT slug, description FROM entries WHERE pack IN ('backgrounds', 'class-features', 'feats')"
        )
        if re.search(r"[Cc]hoose an? [\w ]*weapon", row["description"] or "")
        and re.search(r"\byou treat it as a simple weapon", row["description"])
    }
    assert found == weapon_ranks.CHOSEN_WEAPON


# ------------------------------------------------------------- one character

@pytest.mark.parametrize("cls, weapons, build, by_level", [
    # The favored weapon, by doctrine. A warpriest is an expert in all martial weapons at 7th.
    ("cleric", ("starknife", "mace"), {"deity": "desna", "subclasses": {"cleric-doctrine": "cloistered-cleric"}},
     {1: {"trained": ["Starknife"]}, 11: {"expert": ["Starknife"]}}),
    ("cleric", ("starknife", "mace"), {"deity": "desna", "subclasses": {"cleric-doctrine": "warpriest"}},
     {1: {"trained": ["Starknife"]}, 7: {}, 19: {"master": ["Starknife"]}}),
    ("cleric", ("starknife",), {}, {1: {}}),
    ("champion", ("starknife",), {"deity": "desna"}, {1: {}, 5: {}}),
    ("gunslinger", ("crossbow", "dagger", "dwarven-scattergun"), {},
     {1: {"expert": ["Crossbow"], "trained": ["Dwarven Scattergun"]},
      5: {"master": ["Crossbow"], "expert": ["Dwarven Scattergun"]},
      13: {"legendary": ["Crossbow"], "master": ["Dwarven Scattergun"]}}),
    ("alchemist", ("alchemists-fire-lesser", "longsword"), {},
     {1: {"trained": ["Alchemist's Fire (Lesser)"]}, 7: {"expert": ["Alchemist's Fire (Lesser)"]}}),
    ("fighter", ("aldori-dueling-sword",), {"background": "sword-scion"}, {1: {"expert": ["Aldori Dueling Sword"]}}),
])
def test_what_a_class_gives(conn, cls, weapons, build, by_level):
    document = _document(cls, max(by_level), weapons, **build)
    for level, expected in by_level.items():
        assert _specific(character_replay.at_level(document, level, conn)) == expected, level


def test_the_ranks_of_a_familiarity_feat_follow_its_category(conn):
    """"For the purpose of proficiency, you treat any of these that are martial
    weapons as simple weapons" (Elven Weapon Familiarity), so they rise with it."""
    document = _document(
        "wizard", 11, ("elven-curve-blade", "greatsword"), ((1, "ancestryFeat", "elven-weapon-familiarity"),),
        ancestry="elf", heritage="cavern-elf",
    )
    for level, rank in ((1, "trained"), (11, "expert")):
        state = character_replay.at_level(document, level, conn)
        assert "Elven Curve Blade" in _specific(state)[rank]
        assert "Greatsword" not in _specific(state)[rank]
        assert state["proficiencies"]["simple"] == weapon_ranks.RANKS[rank]


def test_the_weapon_chosen_in_a_feat(conn):
    def state(*parameter):
        pick = (1, "ancestryFeat", "unconventional-weaponry", *parameter)
        return character_replay.at_level(_document("wizard", 1, ("katana", "longsword"), (pick,)), 1, conn)

    assert _specific(state("katana")) == {"trained": ["Katana"]}
    unsaid = state()
    assert _specific(unsaid) == {}
    (note,) = [n for n in unsaid["_derivation"]["notes"] if "Unconventional Weaponry" in n]
    assert "Katana, Longsword" in note and "`parameter`" in note


def test_the_weapon_group_a_fighter_masters(conn):
    chosen = ((5, "other", "fighter-weapon-mastery", "sword"),)
    state = character_replay.at_level(_document("fighter", 5, ("longsword", "mace"), chosen), 5, conn)
    assert _specific(state) == {"master": ["Longsword"]}
    # A class feature is not a feat, so it is not listed among them again.
    assert not [f for f in state["feats"] if f[4] == "Other"]
    unsaid = character_replay.at_level(_document("fighter", 5, ("longsword", "mace")), 5, conn)
    assert _specific(unsaid) == {}
    assert any("'fighter-weapon-mastery'" in n for n in unsaid["_derivation"]["notes"])


def test_the_sheet_and_statistics_use_the_rank(conn, tmp_path):
    """The case reported: a starknife was attacked with as if untrained."""
    document = _document(
        "cleric", 1, ("starknife", "longsword"), deity="desna", subclasses={"cleric-doctrine": "cloistered-cleric"}
    )
    document["plan"][0]["attributeBoosts"] = {"class": ["wis"], "free": ["dex", "wis", "con", "cha"]}
    derived = build_tools.calculate_derived_stats(document)
    assert derived["weapon_ranks"] == {"Starknife": 2, "Longsword": 0}
    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(document, str(out))
    bonuses = re.findall(r'<td class="r bn">([+-]\d+)</td>', out.read_text(encoding="utf-8"))
    # Dex +1, trained 3, in melee and thrown; untrained with the longsword. The last is the fist.
    assert bonuses == ["+4", "+4", "+0", "+4"]


def test_an_export_names_the_weapons(conn):
    document = _document("gunslinger", 1, ("crossbow", "dagger"))
    build = character_import.to_pathbuilder(document, 1, conn)["build"]
    assert build["specificProficiencies"]["expert"] == ["Crossbow"]
    assert build_tools.calculate_derived_stats(build)["weapon_ranks"] == {"Crossbow": 4, "Dagger": 2}
    assert "weapon_rank_shortfall" not in character_import.from_pathbuilder({"build": build}, conn)["_import"]
    # One that nothing in the plan gives still counts in the export, and importing it says so.
    build["specificProficiencies"]["master"] = ["Dagger"]
    assert build_tools.calculate_derived_stats(build)["weapon_ranks"]["Dagger"] == 6
    assert "dagger" in character_import.from_pathbuilder({"build": build}, conn)["_import"]["weapon_rank_shortfall"]
