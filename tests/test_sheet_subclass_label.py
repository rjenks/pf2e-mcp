"""Which option the sheet names as the character's subclass (#53).

Several classes hold more than one option of a choice: an animist attunes to up
to four apparitions, Order Explorer adds a druidic order, a thaumaturge
collects implements. The nameplate names the primary or original one, however
the record or the rules database happens to order them.
"""

from __future__ import annotations

import itertools

import pytest

from pf2e_mcp.server import character_replay, sheet

APPARITIONS = ("Witness to Ancient Battles", "Steward of Stone and Fire", "Echo of Lost Moments")


def _character(cls: str, level: int, specials=(), feats=()) -> dict:
    return {
        "name": "Test Subject", "class": cls, "ancestry": "Dwarf", "level": level,
        "abilities": dict.fromkeys(("str", "dex", "con", "int", "wis", "cha"), 10),
        "proficiencies": {}, "specials": list(specials), "feats": [list(f) for f in feats],
    }


def _choices(conn, character: dict) -> tuple[str, dict[str, int]]:
    """(the nameplate label, {option: the level the advancement page has it at})."""
    ctx = sheet._build_context(character, sheet._Library(conn), conn)
    chosen = {
        item["label"]: row["level"]
        for row in sheet._advancement(ctx) for item in row["class"] if item["note"] == "Chosen"
    }
    return ctx["subclass_label"], chosen


@pytest.mark.parametrize("primary", APPARITIONS)
def test_the_primary_apparition_is_the_label_in_any_order(conn, primary):
    lines = [f"{'Primary' if a == primary else 'Attuned'} Apparition: {a}" for a in APPARITIONS]
    for order in itertools.permutations(lines):
        label, chosen = _choices(conn, _character("Animist", 9, order))
        assert label == primary
        assert next(iter(chosen)) == primary
        assert set(chosen) == set(APPARITIONS)


@pytest.mark.parametrize("level", [1, 7, 15])
@pytest.mark.parametrize("first", range(3))
def test_a_native_document_lists_the_primary_apparition_first(conn, minimal, tmp_path, first, level):
    names = [*APPARITIONS[first:], *APPARITIONS[:first]]
    minimal["build"]["subclasses"] = {"animist-apparition": [n.lower().replace(" ", "-") for n in names]}
    character = character_replay.at_level(minimal, level, conn)
    out = tmp_path / "sheet.html"
    result = sheet.render_character_sheet(character, str(out), level=level)
    assert result["subclass"] == names[0]
    assert f"<small>{names[0]}</small>" in out.read_text(encoding="utf-8")


@pytest.mark.parametrize("cls, original, added, feat", [
    ("Druid", "Storm Order", "Leaf Order", "Order Explorer"),
    ("Druid", "Leaf Order", "Storm Order", "Order Explorer"),
    ("Bard", "Maestro", "Enigma", "Multifarious Muse"),
    ("Bard", "Enigma", "Maestro", "Multifarious Muse"),
    ("Witch", "The Resentment", "Lesson of Dreams", "Basic Lesson"),
    ("Exemplar", "Titan's Breaker", "Mirrored Aegis", "Additional Ikon"),
    ("Sorcerer", "Bloodline: Hag", "Bloodline: Fey", "Crossblooded Evolution"),
])
def test_an_option_added_by_a_feat_does_not_replace_the_original(conn, cls, original, added, feat):
    for specials in ([original, added], [added, original]):
        for recorded in ([feat, added, "Class Feat", 8], [f"{feat} ({added})", None, "Class Feat", 8]):
            label, chosen = _choices(conn, _character(cls, 9, specials, [recorded]))
            assert label == original
            assert (chosen[original], chosen[added]) == (1, 8)


def test_an_added_option_alone_is_not_the_subclass(conn):
    character = _character("Druid", 4, feats=[["Order Explorer", "Leaf Order", "Class Feat", 2]])
    assert _choices(conn, character) == ("", {"Leaf Order": 2})


def test_implements_are_listed_at_the_levels_they_are_collected(conn, minimal):
    expected = ("Wand", {"Wand": 1, "Bell": 5, "Amulet": 15})
    labelled = ["Third Implement: Amulet", "Second Implement: Bell", "First Implement: Wand"]
    assert _choices(conn, _character("Thaumaturge", 15, labelled)) == expected
    # The name of an implement inside another feat's or feature's is not one.
    shield = [["Shield Block", None, "General Feat", 3]]
    assert _choices(conn, _character("Thaumaturge", 15, ["Wand", "Bell", "Amulet"], shield)) == expected
    minimal["build"].update({"class": "thaumaturge", "subclasses": {"thaumaturge-implement": ["wand", "bell", "amulet"]}})
    assert _choices(conn, character_replay.at_level(minimal, 15, conn)) == expected


@pytest.mark.parametrize("cls, specials, label", [
    ("Wizard", ["Spell Blending", "School of Battle Magic"], "School of Battle Magic"),
    ("Psychic", ["Gathered Lore", "The Silent Whisper"], "The Silent Whisper"),
    ("Exemplar", ["The Brave", "Titan's Breaker"], "Titan's Breaker"),  # epithets come at 3rd level
])
def test_different_choices_have_a_fixed_order(conn, cls, specials, label):
    for order in (specials, specials[::-1]):
        assert _choices(conn, _character(cls, 9, order))[0] == label


def test_a_choice_recorded_in_other_words_is_still_found(conn):
    assert _choices(conn, _character("Rogue", 1, ["Thief Racket"]))[0] == "Thief"
    assert _choices(conn, _character("Cleric", 1, ["Cleric Doctrine (Warpriest): armor training"]))[0] == "Warpriest"
    vindicator = _character("Ranger", 2, feats=[["Vindicator Dedication", None, "Class Feat", 2]])
    assert _choices(conn, vindicator)[1] == {"Vindicator": 1}
    noted = ["Attuned Apparition: Echo of Lost Moments", "Primary Apparition: Witness to Ancient Battles (for now)"]
    assert _choices(conn, _character("Animist", 1, noted))[0] == "Witness to Ancient Battles"
