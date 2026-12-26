"""Prerequisite texts beyond one skill, one attribute or one named entry (#1).

The parser tests run against a small hand-made index, so they need no
database. The rules behind the spellcasting cases are Player Core pg. 298
(AoN Rules.aspx?ID=2230 and ID=2232): feats that require a spellcaster
"require you to have spell slots", which focus and innate spells are not.
"""

from __future__ import annotations

import pytest

from pf2e_mcp.ingestion.prerequisites import PrerequisiteParser
from pf2e_mcp.server import build_tools
from pf2e_mcp.server import pf2e_math as m

PARSER = PrerequisiteParser(
    {
        "celebrity dedication", "dandy dedication", "quick repair", "cat fall", "leaf leshy",
        "incredible companion (druid)", "incredible companion (ranger)", "opening stance",
        "iruxi armaments", "abyssal merfolk", "carcharodon merfolk",
    },
    vocabulary={
        "spells": {"fireball", "heal", "harm", "shield"},
        "deities": {"torag", "angradd", "achaekek"},
        "heritages": {"abyssal merfolk", "carcharodon merfolk", "mitflit gremlin"},
        "classes": {"fighter"},
        "spell_traits": {"darkness"},
        "feat_traits": {"stance"},
    },
)


def check(text: str, character: dict, derived: dict | None = None, traits=()) -> bool | None:
    parsed = PARSER.parse(text, traits)
    assert parsed["kind"] != "unresolved", text
    return m.check_single_prerequisite(character, parsed["kind"], parsed["structured"], derived)


def skills(**ranks) -> dict:
    return {"proficiencies": ranks}


@pytest.mark.parametrize(
    "text, met, unmet",
    [
        ("trained in Society, and Thievery", skills(society=2, thievery=2), skills(society=2)),
        ("trained in Diplomacy and Society", skills(diplomacy=2, society=2), skills(diplomacy=2)),
        ("expert in one of Nature, Stealth, or Survival", skills(stealth=4), skills(stealth=2)),
        ("trained in Arcana, Nature, Occultism, or\nReligion", skills(religion=2), skills()),
        ("trained in Occultism or\xa0Religion", skills(religion=2), skills()),
        (
            "trained in Diplomacy as well as either Arcana, Nature Occultism, or Religion",
            skills(diplomacy=2, nature=2),
            skills(arcana=2, nature=2),
        ),
        (
            "master in either Arcana or Nature and expert in the other",
            skills(arcana=4, nature=6),
            skills(arcana=6, nature=2),
        ),
        (
            "legendary in Thievery or master in Arcana, Nature, Occultism, or Religion",
            skills(thievery=2, nature=6),
            skills(thievery=6, nature=4),
        ),
        (
            "trained in light, medium, or heavy armor",
            skills(light=0, medium=2, heavy=0),
            skills(light=0, medium=0, heavy=0),
        ),
        (
            "trained in martial weapons and either Diplomacy or Intimidation",
            skills(martial=2, intimidation=2),
            skills(martial=2),
        ),
        (
            "Intelligence, Wisdom or Charisma +2",
            {"abilities": {"int": 10, "wis": 14, "cha": 10}},
            {"abilities": {"int": 12, "wis": 12, "cha": 12}},
        ),
        (
            "trained in Nature, Charisma +1",
            {**skills(nature=2), "abilities": {"cha": 12}},
            {**skills(nature=2), "abilities": {"cha": 10}},
        ),
    ],
)
def test_combined_ranks_and_attributes(text, met, unmet):
    assert check(text, met) is True
    assert check(text, unmet) is False


def test_a_trailing_comma_clause_applies_to_the_whole_or_list():
    text = "Celebrity Dedication or Dandy Dedication, trained in Deception"
    celebrity = {"feats": [["Celebrity Dedication"]]}
    assert check(text, celebrity) is False
    assert check(text, {**celebrity, **skills(deception=2)}) is True


def test_a_rank_depending_on_an_earlier_choice_is_certain_only_when_unanimous():
    text = "master in Arcana or Religion, depending on your chosen tradition"
    assert check(text, skills(arcana=6, religion=6)) is True
    assert check(text, skills(arcana=6, religion=2)) is None
    assert check(text, skills(arcana=4, religion=4)) is False


@pytest.mark.parametrize(
    "text",
    [
        "member of the Ulfen Guard, trained in Athletics",
        "ability to cast mage hand",  # not a current spell name
        "worshipper of a thing that is no deity",
        "you worship a good-aligned deity",
        "You've been brought to 0 Hit Points by an enemy that has the fire trait",
    ],
)
def test_text_that_only_partly_parses_stays_unresolved(text):
    assert PARSER.parse(text) == {"kind": "unresolved", "structured": None}


def test_lore_rank_is_read_from_the_recorded_topic():
    """Lores are recorded without the word "Lore", and with a rank."""
    character = {"lores": [["Warfare", 4]]}
    assert m.skill_rank_value(character, "Warfare Lore") == 4
    assert m.skill_rank_value(character, "Lore") == 4
    assert m.skill_rank_value(character, "any Lore skill") == 4
    assert m.skill_rank_value(character, "War Lore") == 0


def test_spell_slots_are_what_count_as_casting_spells():
    text = "ability to cast spells from spell slots"
    slots = {"magicTradition": "arcane", "spells": [{"spellLevel": 1, "list": ["Fear"]}]}
    innate = {**slots, "innate": True}
    no_slots = {"class_slot_rank": 0}
    assert check(text, {"spellCasters": [slots]}, no_slots) is True
    assert check(text, {"spellCasters": [innate]}, no_slots) is False
    assert check(text, {}, {"class_slot_rank": 1}) is True
    # Trained for focus spells, or by a dedication whose slots aren't recorded.
    assert check(text, {"proficiencies": {"castingDivine": 2}}, no_slots) is None
    assert check(text, {}, {**no_slots, "has_spellcasting_feat": True}) is None


def test_pathbuilder_per_day_decides_whether_a_caster_has_slots():
    text = "ability to cast 6th-rank or higher spells from spell slots"
    caster = {"magicTradition": "arcane", "perDay": [5, 3, 3, 3, 3, 3, 1, 0, 0, 0, 0]}
    assert check(text, {"level": 11, "spellCasters": [caster]}, {"class_slot_rank": 0}) is True
    assert check(text, {"level": 10, "spellCasters": [caster]}, {"class_slot_rank": 0}) is False


def test_casting_a_tradition():
    arcane = {"magicTradition": "arcane", "spells": [{"spellLevel": 1, "list": ["Fear"]}]}
    character = {"spellCasters": [arcane], "proficiencies": {"castingArcane": 2}}
    derived = {"class_slot_rank": 1}
    assert check("ability to cast divine spells", character, derived) is False
    character["proficiencies"]["castingDivine"] = 2
    assert check("ability to cast divine spells", character, derived) is True


def test_a_named_spell_is_confirmed_from_any_source_but_never_ruled_out():
    innate = {"innate": True, "spells": [{"spellLevel": 0, "list": ["Shield"]}]}
    focus = {"divine": {"wis": {"focusSpells": ["Heal"]}}}
    character = {"spellCasters": [innate], "focus": focus}
    assert check("you can cast the shield cantrip", character) is True
    assert check("ability to cast fireball", character) is None
    assert check("ability to cast heal and harm", character) is None
    assert check("focus pool", character) is True
    assert check("focus pool", {}) is None
    assert check("ability to cast a ritual", {"rituals": ["Atone"]}) is True
    text = "ability to cast at least one spell with the darkness trait"
    assert check(text, character, {"known_spell_traits": {"darkness"}}) is True


def test_divine_font_follows_class_and_deity():
    cleric = {"class": "Cleric"}
    heal, both = {"deity": {"font": ["heal"]}}, {"deity": {"font": ["harm", "heal"]}}
    assert check("healing font", cleric, heal) is True
    assert check("harmful font", cleric, heal) is False
    assert check("harmful font", cleric, both) is None
    assert check("harmful font", {**cleric, "feats": [["Versatile Font"]]}, both) is True
    assert check("harmful font", {**cleric, "specials": ["Harmful Font"]}, both) is True
    assert check("harmful font or healing font", cleric, {}) is True
    assert check("healing font", {"class": "Fighter"}, heal) is False


def deity(name="Torag", category="deity") -> dict:
    return {"deity": {
        "name": name, "category": category, "font": ["heal"], "sanctification": ["holy"],
        "weapon_categories": {"martial"},
    }}


def test_deity_prerequisites():
    assert check("worshipper of Torag or Angradd", {}, deity()) is True
    assert check("deity is Achaekek", {}, deity()) is False
    assert check("deity is Achaekek", {}, deity("Some Pantheon", "pantheon")) is None
    assert check("not a worshipper of Achaekek", {}, deity()) is True
    assert check("you follow a deity", {}, deity()) is True
    assert check("you follow a deity", {}, {"deity": None}) is None
    assert check("deity that allows clerics to have both fonts", {}, deity()) is False
    assert check("deity with a simple or unarmed attack favored weapon", {}, deity()) is False


def test_sanctification_and_alignment():
    assert check("holy", {}, {"sanctification": "holy"}) is True
    assert check("You aren't holy", {}, {"sanctification": "holy"}) is False
    assert check("You do not have the holy trait.", {}, {"sanctification": "unholy"}) is True
    assert check("holy or unholy trait", {}, {"sanctification": None}) is None
    assert check("evil alignment", {"alignment": "NE"}) is True
    assert check("any non-evil alignment", {"alignment": "LG"}) is True
    # What replay writes for everyone; it isn't evidence of being neutral.
    assert check("evil alignment", {"alignment": "N"}) is None


def test_names_written_with_more_or_less_qualification():
    druid = {"feats": [["Incredible Companion (Druid)"]]}
    assert check("Incredible Companion", druid, traits=["druid"]) is True
    # An inventor's feat naming it means neither the druid's nor the ranger's.
    assert PARSER.parse("Incredible Companion", ["inventor"])["kind"] == "unresolved"
    assert check("Opening Stance (Fighter)", {"feats": [["Opening Stance"]]}) is True
    assert check("leaf leshy heritage or Cat Fall skill feat", {"feats": [["Cat Fall"]]}) is True
    claws = "Iruxi Armaments (Claws)"
    assert check(claws, {"feats": [[claws]]}) is True
    assert check(claws, {"feats": [["Iruxi Armaments (Tail)"]]}) is False
    assert check(claws, {"feats": [["Iruxi Armaments"]]}) is None


def test_heritage_phrasings():
    merfolk = "abyssal or carcharodon merfolk heritage"
    assert check(merfolk, {"heritage": "Abyssal Merfolk"}) is True
    assert check(merfolk, {"heritage": "Other"}) is False
    assert check("any heritage except mitflit", {"heritage": "Mitflit Gremlin"}) is False
    assert check("any heritage except mitflit", {"heritage": "Other"}) is True
    assert check("You have a versatile heritage", {}, {"versatile_heritage": True}) is True


def test_feats_counted_by_trait():
    assert check("at least one stance feat", {}, {"feat_traits": [["monk", "stance"]]}) is True
    assert check("at least one stance feat", {}, {"feat_traits": [["monk"]]}) is False


def test_names_inside_a_combined_prerequisite_are_still_references():
    parsed = PARSER.parse("Celebrity Dedication or Dandy Dedication, trained in Deception")
    assert m.referenced_names(**parsed) == ["Celebrity Dedication", "Dandy Dedication"]


def test_derived_facts_come_from_the_rules_data(conn):
    champion = {
        "class": "Champion", "level": 5, "ancestry": "Human", "heritage": "Nephilim",
        "deity": "Lamashtu", "specials": ["Desecration"], "feats": [["Wizard Dedication"]],
    }
    derived = build_tools._build_derived(champion)
    assert derived["deity"]["name"] == "Lamashtu"
    assert derived["class_slot_rank"] == 0
    assert derived["has_spellcasting_feat"] is True
    assert derived["versatile_heritage"] is True
    assert build_tools._build_derived({"class": "Wizard", "level": 5})["class_slot_rank"] == 3
    assert build_tools._build_derived({"class": "Cleric"})["deity"] is None


def test_a_must_deity_or_a_sanctified_cause_settles_sanctification(conn):
    must = conn.execute(
        "SELECT name, json_extract(raw_json, '$.system.sanctification.what[0]') AS trait "
        "FROM entries WHERE pack = 'deities' "
        "AND json_extract(raw_json, '$.system.sanctification.modal') = 'must' LIMIT 1"
    ).fetchone()
    cleric = {"class": "Cleric", "deity": must["name"]}
    assert build_tools._build_derived(cleric)["sanctification"] == must["trait"]
    assert build_tools._build_derived({**cleric, "class": "Fighter"})["sanctification"] is None
    cause = conn.execute(
        "SELECT name FROM entries WHERE other_tags LIKE '%champion-cause%' "
        "AND other_tags LIKE '%\"unholy\"%'"
    ).fetchone()
    champion = {"class": "Champion", "specials": [cause["name"]]}
    assert build_tools._build_derived(champion)["sanctification"] == "unholy"


def test_ingested_prerequisites_use_the_structured_kinds(conn):
    kinds = dict(conn.execute("SELECT kind, COUNT(*) FROM prerequisites GROUP BY kind").fetchall())
    if "all_of" not in kinds:
        pytest.skip("Database predates the combined prerequisite kinds; re-run the ingestion.")
    assert kinds["unresolved"] / sum(kinds.values()) < 0.09
    row = conn.execute(
        "SELECT kind, structured FROM prerequisites WHERE raw_text = 'worships Pharasma or a psychopomp usher'"
    ).fetchone()
    assert row["kind"] == "override"
    status, _ = m.evaluate_prerequisites(
        {}, [{"raw_text": "", **dict(row)}], build_tools._build_derived({"deity": "Pharasma"})
    )
    assert status == "eligible"
