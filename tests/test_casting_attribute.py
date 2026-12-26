"""Spell attack and DC use the attribute of the source a spell comes from (#10).

"You need to use the attribute modifier determined by the source of the focus
spell" (Player Core pg. 298, AoN Rules.aspx?ID=2231), and innate spells use
Charisma unless noted otherwise (Rules.aspx?ID=2232). Neither, nor a magus's
Intelligence, is the class's key attribute.
"""

from __future__ import annotations

import re

import pytest

from pf2e_mcp.server import build_tools, casting, character_import, character_replay, sheet

# Str +4, Dex +2, Con +1, Int +3, Wis +0, Cha +1
ABILITIES = {"str": 18, "dex": 14, "con": 12, "int": 16, "wis": 10, "cha": 12}


def _caster(name, tradition, ability, kind="prepared", rank=2, spells=("Shield",)) -> dict:
    return {
        "name": name, "magicTradition": tradition, "spellcastingType": kind, "ability": ability,
        "proficiency": rank, "innate": kind == "innate", "spells": [{"spellLevel": 0, "list": list(spells)}],
    }


def _magus(**extra) -> dict:
    return {
        "name": "Test", "class": "Magus", "ancestry": "Human", "level": 5, "keyability": "str",
        "abilities": dict(ABILITIES), "feats": [],
        "proficiencies": {"classDC": 2, "castingArcane": 2},
        "spellCasters": [_caster("Magus", "arcane", "int")],
        **extra,
    }


def _dcs(character) -> dict[tuple, int | None]:
    sources = build_tools.calculate_derived_stats(character)["spellcasting_sources"]
    return {(s["name"], s["tradition"], s["ability"]): s["dc"] for s in sources}


def _bands(character, tmp_path) -> list[tuple[str, str]]:
    """(spell attack, spell DC) of each statistics band on the printed sheet."""
    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(character, str(out))
    html = out.read_text(encoding="utf-8")
    stat = r'<span class="k">{}</span>\s*<span class="v">([^<]*)</span>'
    return list(zip(re.findall(stat.format("Spell attack"), html), re.findall(stat.format("Spell DC"), html)))


# ---------------------------------------------------------- Pathbuilder shape


def test_a_magus_casts_with_intelligence_whatever_their_key_attribute(conn, tmp_path):
    magus = _magus()
    derived = build_tools.calculate_derived_stats(magus)
    # Int +3, level 5, trained +2
    assert derived["spellcasting"] == {"arcane": {"ability": "int", "dc": 20, "attack": 10}}
    assert derived["class_dc"] == 21, "still the key attribute, Str +4"
    assert _bands(magus, tmp_path) == [("+10", "20")]

    magus["abilities"]["str"] = 10
    assert build_tools.calculate_derived_stats(magus)["spellcasting"] == derived["spellcasting"]


def test_entries_of_different_traditions_keep_their_own_attribute(conn, tmp_path):
    magus = _magus()
    magus["spellCasters"].append(_caster("Cleric", "divine", "wis", spells=["Guidance"]))
    derived = build_tools.calculate_derived_stats(magus)["spellcasting"]
    assert (derived["arcane"]["dc"], derived["divine"]["dc"]) == (20, 17)
    assert _bands(magus, tmp_path) == [("+10", "20"), ("+7", "17")]


def test_two_entries_of_one_tradition_are_both_reported(conn, tmp_path):
    magus = _magus()
    magus["spellCasters"].insert(0, _caster("Elf", "arcane", "cha", kind="innate", spells=["Detect Magic"]))
    magus["spellCasters"].append(_caster("Sorcerer", "arcane", "cha", kind="spontaneous", spells=["Light"]))
    assert _dcs(magus) == {
        ("Elf", "arcane", "cha"): 18, ("Magus", "arcane", "int"): 20, ("Sorcerer", "arcane", "cha"): 18,
    }
    derived = build_tools.calculate_derived_stats(magus)["spellcasting"]
    assert derived["arcane"]["ability"] == "int", "the first with spell slots speaks for the tradition"
    assert sorted(_bands(magus, tmp_path)) == [("+10", "20"), ("+8", "18")]


def test_focus_spells_use_the_attribute_they_are_filed_under(conn, tmp_path):
    magus = _magus(focusPoints=2, focus={
        "arcane": {"int": {"proficiency": 2, "focusCantrips": [], "focusSpells": ["Force Fang"]}},
        "divine": {"cha": {"proficiency": 2, "focusCantrips": [], "focusSpells": ["Lay on Hands"]}},
    })
    assert _dcs(magus) == {
        ("Magus", "arcane", "int"): 20, ("Focus Spells", "arcane", "int"): 20,
        ("Focus Spells", "divine", "cha"): 18,
    }
    assert build_tools.calculate_derived_stats(magus)["spellcasting"]["divine"]["dc"] == 18
    assert _bands(magus, tmp_path) == [("+10", "20"), ("+8", "18")]
    html = (tmp_path / "sheet.html").read_text(encoding="utf-8")
    assert html.count("same pool") == 1, "one focus pool, so its points print once"


def test_innate_spells_are_trained_then_expert_and_default_to_charisma(conn):
    innate = _caster("Elf", "primal", None, kind="innate", rank=0)
    assert _dcs(_magus(spellCasters=[innate])) == {("Elf", "primal", "cha"): 18}
    assert _dcs(_magus(spellCasters=[innate], level=12)) == {("Elf", "primal", "cha"): 27}


def test_a_physical_key_attribute_is_never_assumed_to_be_the_casting_one(conn, tmp_path):
    unknown = {"ability": None, "dc": None, "attack": None}
    assert build_tools.calculate_derived_stats(_magus(spellCasters=[]))["spellcasting"] == {"arcane": unknown}
    unrecorded = _magus(spellCasters=[_caster("Magus", "arcane", None)])
    assert build_tools.calculate_derived_stats(unrecorded)["spellcasting"] == {"arcane": unknown}
    assert _bands(unrecorded, tmp_path) == [("&mdash;", "&mdash;")]
    wizard = _magus(keyability="int", spellCasters=[])
    assert build_tools.calculate_derived_stats(wizard)["spellcasting"]["arcane"]["dc"] == 20


# ------------------------------------------------------------ native documents


def _document(class_slug: str, key: str, spellcasting: dict, level: int = 1, feats=(), **build) -> dict:
    """Str +4, Int +1, Cha +2 and Wis +1 whatever the class."""
    plan = [{"level": n} for n in range(1, level + 1)]
    plan[0]["attributeBoosts"] = {
        "ancestry": {"free": ["str", "cha"]}, "background": ["str", "cha"],
        "class": ["str"], "free": ["str", "int", "wis", "dex"],
    }
    for feat_level, pick in feats:
        plan[feat_level - 1].setdefault("choices", []).append({"slot": "classFeat", "pick": pick})
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test", "currentLevel": level},
        "build": {"ancestry": "human", "background": "acolyte", "class": class_slug, "keyAttribute": key, **build},
        "plan": plan,
        "spellcasting": spellcasting,
    }


def _sources(document: dict) -> dict[tuple, int | None]:
    sources = build_tools.calculate_derived_stats(document)["spellcasting_sources"]
    return {(s["type"], s["tradition"], s["ability"]): s["dc"] for s in sources}


@pytest.mark.parametrize("recorded", [{"ability": "int"}, {}])
def test_a_native_magus_casts_with_intelligence(conn, tmp_path, recorded):
    """With `ability` left out, Magus Spellcasting's own text supplies it."""
    entry = {"name": "Magus", "tradition": "arcane", "type": "prepared", "spells": {"0": ["shield"]}, **recorded}
    document = _document("magus", "str", {"entries": [entry]})
    assert _sources(document) == {("prepared", "arcane", "int"): 14}
    assert _bands(document, tmp_path) == [("+4", "14")]


def test_a_native_innate_entry_is_trained_and_uses_charisma(conn):
    entries = [
        {"name": "Magus", "tradition": "arcane", "type": "prepared", "spells": {"0": ["shield"]}},
        {"name": "Elf", "tradition": "primal", "type": "innate", "spells": {"0": ["guidance"]}},
    ]
    assert _sources(_document("magus", "str", {"entries": entries})) == {
        ("prepared", "arcane", "int"): 14, ("innate", "primal", "cha"): 15,
    }


@pytest.mark.parametrize("class_slug, spell, tradition, ability, dc", [
    ("champion", "lay-on-hands", "divine", "cha", 15),
    ("champion", "fire-ray", "divine", "cha", 15),  # a domain spell, so it has the cleric trait
    ("ranger", "gravity-weapon", "primal", "wis", 14),
    ("monk", "qi-rush", "divine", "wis", 14),
])
def test_focus_spells_of_a_class_without_slots(conn, tmp_path, class_slug, spell, tradition, ability, dc):
    document = _document(class_slug, "str", {"focusPoints": 1, "focusSpells": [spell]})
    assert _sources(document) == {("focus", tradition, ability): dc}
    assert _bands(document, tmp_path) == [(f"+{dc - 10}", str(dc))]


def test_a_champions_devotion_spell_proficiency_rises_with_the_class(conn):
    spellcasting = {"focusPoints": 1, "focusSpells": ["lay-on-hands"]}
    # Cha +2, level 9, expert +4 from Champion Expertise
    assert _sources(_document("champion", "str", spellcasting, level=9)) == {("focus", "divine", "cha"): 25}


@pytest.mark.parametrize("dedication", ["blessed-one-dedication", "champion-dedication"])
def test_an_archetypes_focus_spell_does_not_use_the_class_attribute(conn, dedication):
    """Blessed One Dedication grants lay on hands and names Charisma. Champion
    Dedication names nothing itself; the spell's champion trait leads to it."""
    spellcasting = {
        "entries": [{"name": "Magus", "tradition": "arcane", "type": "prepared", "ability": "int"}],
        "focusPoints": 2,
        "focusSpells": ["force-fang", "lay-on-hands"],
    }
    document = _document("magus", "str", spellcasting, level=2, feats=[(2, dedication)])
    assert _sources(document) == {
        ("prepared", "arcane", "int"): 15, ("focus", "arcane", "int"): 15, ("focus", "divine", "cha"): 16,
    }


def test_a_focus_entry_states_its_own_tradition_and_attribute(conn):
    entry = {"name": "Qi", "tradition": "occult", "type": "focus", "ability": "wis", "spells": {"1": ["qi-rush"]}}
    document = _document("monk", "str", {"entries": [entry], "focusPoints": 1, "focusSpells": ["qi-rush"]})
    built = character_replay.at_level(document, 1, conn)
    assert built["spellCasters"] == []
    assert built["focus"]["occult"]["wis"]["focusSpells"] == ["Qi Rush"]
    assert _sources(document) == {("focus", "occult", "wis"): 14}


def test_an_entry_nothing_explains_is_noted_not_guessed(conn):
    entry = {"name": "Mystery", "tradition": "occult", "type": "spontaneous"}
    built = character_replay.at_level(_document("fighter", "str", {"entries": [entry]}), 1, conn)
    assert built["spellCasters"][0]["ability"] is None
    assert any("'Mystery'" in note and "no spell attack" in note for note in built["_derivation"]["notes"])


def test_importing_an_export_keeps_its_focus_spells_and_their_attribute(conn):
    export = {
        "name": "Test", "class": "Champion", "ancestry": "Human", "background": "Acolyte", "level": 1,
        "keyability": "str", "abilities": dict(ABILITIES), "proficiencies": {"castingDivine": 2},
        "feats": [], "spellCasters": [], "focusPoints": 1,
        "focus": {"divine": {"cha": {"proficiency": 2, "focusCantrips": [], "focusSpells": ["Lay on Hands"]}}},
    }
    document = character_import.from_pathbuilder({"success": True, "build": export}, conn)
    assert document["spellcasting"]["entries"] == [{
        "name": "Focus Spells", "tradition": "divine", "type": "focus", "ability": "cha",
        "spells": {"1": ["lay-on-hands"]},
    }]
    built = character_import.to_pathbuilder(document, 1, conn)["build"]
    assert built["focus"]["divine"]["cha"]["focusSpells"] == ["Lay on Hands"]


def test_every_casting_class_states_its_attribute(conn):
    """Audits `casting._CASTING_FEATURES` and the text pattern against the
    rules data, so a class added or reworded upstream shows up here."""
    slugs = [r["class_slug"] for r in conn.execute("SELECT class_slug FROM class_progression")]
    stated = {slug: casting.class_statement(conn, slug, "cha")[1] for slug in slugs}
    assert {slug: ability for slug, ability in stated.items() if ability} == {
        "animist": "wis", "bard": "cha", "champion": "cha", "cleric": "wis", "druid": "wis", "magus": "int",
        "monk": "wis", "necromancer": "int", "oracle": "cha", "psychic": "cha", "ranger": "wis",
        "sorcerer": "cha", "summoner": "cha", "witch": "int", "wizard": "int",
    }
