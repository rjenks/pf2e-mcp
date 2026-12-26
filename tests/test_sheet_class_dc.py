"""Page 1's Class DC block names the actual class, and a multiclass archetype
dedication that grants its own class DC (Fighter Dedication's "you become
trained in fighter class DC", and the general pattern) shows up as a second
row rather than being invisible. Page 1 no longer duplicates the dedicated
Spellcasting page's own Spell DC tile."""

from __future__ import annotations

import re

import pytest

from pf2e_mcp.server import build_tools, character_import, sheet


def _core_section(html: str) -> str:
    match = re.search(r'<section class="page" data-sec="core">(.*?)</section>', html, re.DOTALL)
    assert match, "no core page section found"
    return match.group(1)


@pytest.fixture
def cleric_char() -> dict:
    return {
        "name": "Test Cleric",
        "class": "Cleric",
        "keyability": "wis",
        "ancestry": "Human",
        "level": 3,
        "abilities": {"str": 10, "dex": 12, "con": 14, "int": 10, "wis": 18, "cha": 10},
        "proficiencies": {"classDC": 2},
        "feats": [],
    }


def test_class_dc_row_names_the_class(cleric_char, conn, tmp_path):
    out = tmp_path / "cleric.html"
    sheet.render_character_sheet(cleric_char, str(out), level=3)
    core = _core_section(out.read_text(encoding="utf-8"))
    assert '<span class="nm">Cleric DC</span>' in core
    assert '<span class="nm">Class DC</span>' not in core


def test_multiclass_dedication_adds_a_second_class_dc_row(conn, tmp_path):
    """A Fighter (primary class, `classDC` bucket) who took Ranger Dedication
    -- which grants a literal `ranger`-keyed class DC, distinct from the
    primary bucket -- must show both rows."""
    fighter_with_ranger_dedication = {
        "name": "Test Multiclass",
        "class": "Fighter",
        "keyability": "str",
        "ancestry": "Human",
        "level": 6,
        "abilities": {"str": 18, "dex": 14, "con": 14, "int": 10, "wis": 12, "cha": 10},
        "proficiencies": {"classDC": 4, "ranger": 2},
        "feats": [],
    }
    out = tmp_path / "multiclass.html"
    sheet.render_character_sheet(fighter_with_ranger_dedication, str(out), level=6)
    core = _core_section(out.read_text(encoding="utf-8"))
    assert '<span class="nm">Fighter DC</span>' in core
    assert '<span class="nm">Ranger DC</span>' in core


def test_no_secondary_class_dc_when_untrained(cleric_char, conn, tmp_path):
    """A class-slug key present but at rank 0 (untrained) -- the common case
    for every class the character never touched -- must not produce a row."""
    out = tmp_path / "cleric_untrained.html"
    sheet.render_character_sheet(cleric_char, str(out), level=3)
    core = _core_section(out.read_text(encoding="utf-8"))
    assert core.count('<span class="tot">') >= 1
    assert '<span class="nm">Fighter DC</span>' not in core


def test_page1_has_no_spellcasting_block(conn, tmp_path):
    caster = {
        "name": "Test Caster",
        "class": "Cleric",
        "keyability": "wis",
        "ancestry": "Human",
        "level": 3,
        "abilities": {"str": 10, "dex": 12, "con": 14, "int": 10, "wis": 18, "cha": 10},
        "proficiencies": {"classDC": 2, "divine": 2},
        "feats": [],
        "spellCasters": [
            {
                "name": "Cleric",
                "magicTradition": "divine",
                "spellcastingType": "prepared",
                "ability": "wis",
                "proficiency": 2,
                "spells": [{"spellLevel": 0, "list": []}],
            }
        ],
    }
    out = tmp_path / "caster.html"
    sheet.render_character_sheet(caster, str(out), level=3)
    html = out.read_text(encoding="utf-8")
    core = _core_section(html)

    assert "Spell DC" not in core
    assert "Spell attack" not in core
    # The dedicated Spellcasting page still carries it.
    assert 'data-sec="spellcasting"' in html


# ------------------------------------------ which attribute a second one uses


#: Str +4, Dex +2, Con +3, Int +1, Wis +0, Cha -1
ABILITIES = {"str": 18, "dex": 14, "con": 16, "int": 12, "wis": 10, "cha": 8}


def _build(class_name: str, key: str, *feats: str, level: int = 2, **abilities) -> dict:
    return {
        "name": "Test", "class": class_name, "keyability": key, "ancestry": "Human", "level": level,
        "abilities": {**ABILITIES, **abilities}, "proficiencies": {"classDC": 2},
        "feats": [[name, None, "Class Feat", level] for name in feats],
    }


def _dcs(character) -> dict[str, tuple[str, int]]:
    dcs = build_tools.calculate_derived_stats(character)["class_dcs"]
    return {d["class"]: (d["ability"], d["dc"]) for d in dcs}


def _printed(character, tmp_path) -> tuple[dict[str, int], str]:
    """The class DCs on page 1 of the sheet, and the whole of it."""
    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(character, str(out))
    html = out.read_text(encoding="utf-8")
    rows = re.findall(r'<span class="nm">([^<]+) DC</span>.*?<span class="tot">(\d+)</span>', _core_section(html))
    return {name: int(dc) for name, dc in rows}, html


@pytest.mark.parametrize("class_name, key, dedication, ability, modifier", [
    ("Fighter", "str", "Alchemist", "int", 1),
    ("Fighter", "str", "Barbarian", "str", 4),
    ("Fighter", "str", "Commander", "int", 1),
    ("Fighter", "str", "Guardian", "str", 4),
    ("Fighter", "str", "Gunslinger", "dex", 2),
    ("Fighter", "str", "Inventor", "int", 1),
    ("Fighter", "str", "Investigator", "int", 1),
    ("Fighter", "str", "Kineticist", "con", 3),
    ("Fighter", "str", "Rogue", "dex", 2),
    ("Fighter", "str", "Runesmith", "int", 1),
    ("Fighter", "str", "Swashbuckler", "dex", 2),
    ("Fighter", "str", "Thaumaturge", "cha", -1),
    # These have a choice of Strength or Dexterity.
    ("Wizard", "int", "Champion", "str", 4),
    ("Wizard", "int", "Exemplar", "str", 4),
    ("Wizard", "int", "Fighter", "str", 4),
    ("Wizard", "int", "Monk", "str", 4),
    ("Wizard", "int", "Ranger", "str", 4),
])
def test_a_second_class_dc_uses_that_classs_key_attribute(
    conn, tmp_path, class_name, key, dedication, ability, modifier
):
    """"Plus the modifier for the class's key attribute modifier" (Player Core
    pg. 27, AoN Rules.aspx?ID=2051)."""
    build = _build(class_name, key, f"{dedication} Dedication")
    dc = 10 + 2 + 2 + modifier  # level 2, trained
    found = _dcs(build)
    assert found[dedication] == (ability, dc)
    assert set(found) == {class_name, dedication}
    printed, _ = _printed(build, tmp_path)
    assert printed == {name: dc for name, (_, dc) in found.items()}


def test_the_dedications_covered_are_all_that_give_a_class_dc(conn):
    slugs = {row["slug"] for row in conn.execute(
        "SELECT e.slug FROM item_proficiency_grants g JOIN entries e ON e.id = g.entry_id "
        "WHERE e.pack = 'feats' AND g.rank = 1 AND g.key IN (SELECT class_slug FROM class_progression)"
    )}
    (marks,) = [mark for mark in test_a_second_class_dc_uses_that_classs_key_attribute.pytestmark]
    assert slugs == {f"{case[2].lower()}-dedication" for case in marks.args[1]}


def test_a_choice_of_attributes_takes_the_higher_and_says_so(conn, tmp_path):
    build = _build("Wizard", "int", "Fighter Dedication", dex=20)
    assert _dcs(build)["Fighter"] == ("dex", 19)
    (second,) = build_tools.calculate_derived_stats(build)["class_dcs"][1:]
    assert "Dexterity or Strength" in second["note"] and second["note"].endswith("the higher, Dexterity.")
    assert "This is the higher, Dexterity." in _printed(build, tmp_path)[1]

    level = _build("Wizard", "int", "Fighter Dedication", dex=18)
    assert "note" not in build_tools.calculate_derived_stats(level)["class_dcs"][1], "either way it is the same"
    for recorded in ("Fighter Dedication (Strength)", "Fighter Dedication (str)", "Fighter Dedication (Athletics, Str)"):
        build["feats"] = [[recorded, None, "Class Feat", 2]]
        (second,) = build_tools.calculate_derived_stats(build)["class_dcs"][1:]
        assert (second["ability"], second["dc"]) == ("str", 18) and "note" not in second


def test_a_feat_that_raises_the_second_class_dc_counts(conn):
    build = _build("Fighter", "str", "Alchemist Dedication", "Alchemical Power", level=12)
    (_, second) = build_tools.calculate_derived_stats(build)["class_dcs"]
    assert (second["rank"], second["dc"]) == (4, 10 + 12 + 4 + 1)


def test_a_document_and_its_export_have_the_same_class_dcs(conn, tmp_path):
    """Pathbuilder's own exports have no key for the second class's rank, only
    the feat."""
    document = {
        "schemaVersion": 1,
        "identity": {"name": "Test", "currentLevel": 2},
        "build": {"ancestry": "human", "background": "acolyte", "class": "ranger", "keyAttribute": "dex"},
        "plan": [
            {"level": 1, "attributeBoosts": {"class": ["dex"], "free": ["str", "dex", "con", "wis"]}},
            {"level": 2, "choices": [{"slot": "classFeat", "pick": "rogue-dedication"}]},
        ],
    }
    derived = build_tools.calculate_derived_stats(document)["class_dcs"]
    assert [(d["class"], d["ability"], d["dc"]) for d in derived] == [("Ranger", "dex", 16), ("Rogue", "dex", 16)]
    export = character_import.to_pathbuilder(document, 2, conn)
    del export["build"]["proficiencies"]["rogue"]
    assert build_tools.calculate_derived_stats(export)["class_dcs"] == derived
    assert _printed(document, tmp_path)[0] == _printed(export, tmp_path)[0] == {"Ranger": 16, "Rogue": 16}
