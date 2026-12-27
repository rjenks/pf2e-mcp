"""Item bonuses to Lores and to a skill chosen for the item, and another
attribute to use for a skill (#142)."""

from __future__ import annotations

import json

import pytest

from pf2e_mcp.server import (
    build_tools, character, character_import, character_replay, item_choices, sheet, statistic_bonuses,
)

ABILITIES = {"str": 10, "dex": 10, "con": 10, "int": 16, "wis": 12, "cha": 10}


def _character(*equipment, **more) -> dict:
    return {
        "name": "Test", "class": "Fighter", "ancestry": "Orc", "level": 10, "abilities": ABILITIES,
        "proficiencies": {"medicine": 2}, "attributes": {"ancestryhp": 10, "classhp": 10}, "feats": [],
        "armor": [], "weapons": [], "equipment": list(equipment), "lores": [["Sailing", 4], ["Warfare Lore", 2]],
        **more,
    }


def _item(name: str, parameter=None) -> dict:
    return {"name": name, "qty": 1, "invested": True, "container": None, "parameter": parameter}


def _notes(derived: dict, name: str) -> list[str]:
    return [note for note in derived["statistic_bonuses"]["not_counted"] if note.startswith(name)]


def _document(*carried: dict, **build) -> dict:
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test", "currentLevel": 10},
        "build": {"ancestry": "orc", "background": "acolyte", "class": "fighter", "heritage": None, **build},
        "plan": [{"level": 1}],
        "gear": {"carried": list(carried)},
    }


# ---------------------------------------------------------------------- Lores

def test_an_item_bonus_to_a_lore_is_in_its_total(conn):
    # Intelligence +3, level 10, expert +4 and trained +2.
    assert build_tools.calculate_derived_stats(_character())["lores"] == {"Sailing Lore": 17, "Warfare Lore": 15}
    helm = build_tools.calculate_derived_stats(_character(["Tactician's Helm", 1, "Invested"]))
    assert helm["lores"] == {"Sailing Lore": 17, "Warfare Lore": 16}
    assert helm["statistic_bonuses"]["counted"]["warfare-lore"] == [
        {"source": "Tactician's Helm", "type": "item", "value": 1}
    ]


def test_the_sheet_prints_it(conn):
    record = _character(["Tactician's Helm", 1, "Invested"])
    rows = sheet._skill_rows(record, 10, build_tools.calculate_derived_stats(record))
    assert {r["name"]: r["total"] for r in rows if r["name"].endswith("Lore")} == {
        "Sailing Lore": 17, "Warfare Lore": 16,
    }


def test_a_bonus_to_every_lore_and_to_one_do_not_stack(conn):
    every = {"key": "FlatModifier", "selector": "lore-skill-check", "type": "item", "value": 1}
    one = {"key": "FlatModifier", "selector": "lore-sailing", "type": "item", "value": 2}
    found, _ = statistic_bonuses.modifiers("An item", [every, one])
    assert [b.statistics for b in found] == [("lore",), ("sailing-lore",)]
    assert statistic_bonuses.Bonuses(found=found).settle("sailing-lore", "lore")[0] == 2


def test_a_lore_the_character_does_not_have_is_mentioned(conn):
    derived = build_tools.calculate_derived_stats(_character(["Tactician's Helm", 1, "Invested"], lores=[]))
    assert derived["lores"] == {}
    assert _notes(derived, "Tactician") == [
        "Tactician's Helm: +1 item bonus to Warfare Lore, in which the character is untrained"
    ]


def test_a_bonus_only_the_text_gives_while_held_is_not_counted(conn):
    derived = build_tools.calculate_derived_stats(_character(["Sun Herald's Stylus", 1]))
    assert _notes(derived, "Sun Herald") == [
        "Sun Herald's Stylus: +2 item bonus to Medicine and Calligraphy Lore, only while held"
    ]


# -------------------------------------------------- the skill chosen for an item

def test_the_skill_chosen_is_raised(conn):
    plain = build_tools.calculate_derived_stats(_character())["skills"]
    derived = build_tools.calculate_derived_stats(_character(_item("Entertainer's Cincture", "deception")))
    assert derived["skills"]["deception"] == plain["deception"] + 2
    assert not _notes(derived, "Entertainer")


@pytest.mark.parametrize("said, why", [
    (None, "which isn't recorded"), ("arcana", "for which 'arcana' is recorded"),
])
def test_a_choice_that_is_missing_or_impossible_is_asked_for(conn, said, why):
    derived = build_tools.calculate_derived_stats(_character(_item("Entertainer's Cincture", said)))
    assert _notes(derived, "Entertainer") == [
        f"Entertainer's Cincture: +2 item bonus to the skill chosen for it, {why}: put it in the item's `parameter`: "
        "'deception', 'diplomacy', 'intimidation', 'performance'"
    ]


def test_an_item_that_is_not_worn_asks_for_nothing(conn):
    derived = build_tools.calculate_derived_stats(_character(["Entertainer's Cincture", 1]))
    assert not _notes(derived, "Entertainer")


def test_two_of_an_item_can_have_different_skills(conn):
    plain = build_tools.calculate_derived_stats(_character())["skills"]
    pair = [_item("Essence Charm", "arcana"), _item("Essence Charm", "stealth")]
    skills = build_tools.calculate_derived_stats(_character(*pair))["skills"]
    assert {s: skills[s] - plain[s] for s in skills if skills[s] != plain[s]} == {"arcana": 1, "stealth": 1}


def test_a_heroic_artifact_works_while_invested_and_not_held(conn):
    weapon = {"name": "Fiendbreaker (Heroic)", "qty": 1, "invested": True, "parameter": "demon-lore"}
    derived = build_tools.calculate_derived_stats(_character(weapons=[weapon], lores=[["Demon", 2]]))
    assert derived["lores"] == {"Demon Lore": 19}


def test_a_helm_of_zeal_follows_the_deity(conn):
    # Sarenrae's divine skill is Medicine.
    raised = build_tools.calculate_derived_stats(_character(["Helm of Zeal", 1, "Invested"], deity="Sarenrae"))
    assert raised["statistic_bonuses"]["counted"]["medicine"] == [
        {"source": "Helm Of Zeal", "type": "item", "value": 2}
    ]


def test_a_crown_of_witchcraft_follows_the_patron(conn):
    crown = ["Crown of Witchcraft", 1, "Invested"]
    row = next(
        (r["name"], rule["value"])
        for r in conn.execute("SELECT name, raw_json FROM entries WHERE pack = 'class-features' ORDER BY slug")
        for rule in json.loads(r["raw_json"])["system"].get("rules") or []
        if rule.get("path") == item_choices.PATRON_SKILL_PATH
    )
    derived = build_tools.calculate_derived_stats(_character(crown, **{"class": "Witch", "specials": [row[0]]}))
    assert "Crown of Witchcraft" in {s["source"] for s in derived["statistic_bonuses"]["counted"][row[1]]}
    unknown = build_tools.calculate_derived_stats(_character(crown, **{"class": "Witch"}))
    assert any("your patron's skill, but which patron isn't recorded" in n for n in _notes(unknown, "Crown"))


def test_every_choice_of_a_skill_in_the_rules_data_can_be_recorded(conn):
    """Each item with a bonus to a chosen skill offers skills or Lores to choose
    from, and gives the bonus once one is recorded."""
    checked = 0
    for row in conn.execute("SELECT name, slug, type, raw_json FROM entries WHERE pack = 'equipment'"):
        system = json.loads(row["raw_json"])["system"]
        flags = [
            flag for rule in system.get("rules") or [] if rule.get("key") == "FlatModifier"
            for s in statistic_bonuses.listed(rule.get("selector")) for flag in item_choices.CHOSEN.findall(str(s))
        ]
        if not flags:
            continue
        options = item_choices.options(row["slug"], system)[flags[0]]
        assert options and all(statistic_bonuses.statistics_of([o]) for o in options), row["slug"]
        item = {**_item(row["name"], options[-1]), "worn": True}
        kind = row["type"] + "s" if row["type"] == "weapon" else row["type"]
        found = statistic_bonuses.derive(conn, _character(**{"equipment": [], kind: [item]})).found
        assert any(set(statistic_bonuses.statistics_of([options[-1]])) <= set(b.statistics) for b in found), row["slug"]
        checked += 1
    assert checked >= 15


# ------------------------------------------------------------- the character file

def test_the_character_file_records_it(conn):
    document = _document({"item": "essence-charm", "invested": True, "parameter": "arcana"})
    assert not [i for i in character.validate_document(document, conn)["issues"] if "/gear" in i["path"]]
    build = character_replay.at_level(document, None, conn)
    assert build["skillItemBonuses"] == {"arcana": 1}
    assert "Invested; Arcana" in sheet._inventory(build, sheet._Library(conn))[0]


def test_validation_names_the_options(conn):
    document = _document({"item": "orc-warmask", "invested": True, "parameter": "stealth"})
    [issue] = [i for i in character.validate_document(document, conn)["issues"] if i["code"] == "item_choice"]
    assert issue["path"] == "/gear/carried/0/parameter"
    assert "'stealth' can't be chosen in Orc Warmask: 'religion', 'nature', 'arcana', 'occultism'" in issue["message"]


def test_a_pathbuilder_trip_keeps_the_skill(conn):
    document = _document({"item": "essence-charm", "invested": True, "parameter": "arcana"})
    exported = character_import.to_pathbuilder(document, None, conn)
    assert "warnings" not in exported and "parameter" not in json.dumps(exported)
    back = character_import.from_pathbuilder(exported, conn)
    [item] = back["gear"]["carried"]
    assert item["parameter"] == "arcana"
    assert back["_import"]["inferred_item_choices"] == [
        "The export's +1 item bonus to Arcana shows what Essence Charm raises."
    ]


def test_an_export_says_which_choice_it_leaves_out(conn):
    document = _document({"item": "guiding-star-orb-heroic", "invested": True, "parameter": "architecture-lore"})
    [warning] = character_import.to_pathbuilder(document, None, conn)["warnings"]
    assert warning.endswith("Guiding Star Orb (Heroic) (architecture-lore).")


# ----------------------------------------------------------- another attribute

def test_a_better_attribute_is_used_for_a_skill(conn):
    feat = {"feats": [["Officer's Medical Training", None, "Class Feat", 1]]}
    plain = build_tools.calculate_derived_stats(_character())
    derived = build_tools.calculate_derived_stats(_character(**feat))
    # Intelligence +3 for Wisdom +1.
    assert derived["skills"]["medicine"] == plain["skills"]["medicine"] + 2
    assert derived["skill_attributes"] == {"medicine": {"attribute": "int", "source": "Officer's Medical Training"}}
    row = next(r for r in sheet._skill_rows(_character(**feat), 10, derived) if r["name"] == "Medicine")
    assert row["key"] == "INT"
    wise = _character(abilities={**ABILITIES, "wis": 18}, **feat)
    assert "skill_attributes" not in build_tools.calculate_derived_stats(wise)


def test_an_attribute_for_some_checks_only_is_a_note(conn):
    record = _character(feats=[["Trick Driver Dedication", None, "Class Feat", 2]])
    assert _notes(build_tools.calculate_derived_stats(record), "Trick Driver") == [
        "Trick Driver Dedication: can use Dexterity for Driving Lore, only when piloting"
    ]


def test_every_other_attribute_for_a_check_is_read(conn):
    """The `ability` rules in all packs a character holds are for a skill, for a
    class's own DC (`class_dcs`), or for attacks and damage."""
    strange = set()
    for row in conn.execute(
        "SELECT slug, raw_json FROM entries WHERE pack IN ('feats', 'class-features', 'heritages', "
        "'ancestry-features', 'backgrounds', 'equipment')"
    ):
        for rule in json.loads(row["raw_json"])["system"].get("rules") or []:
            if rule.get("key") == "FlatModifier" and rule.get("type") == "ability":
                strange |= {
                    (row["slug"], s) for s in statistic_bonuses.listed(rule.get("selector"))
                    if not statistic_bonuses.statistics_of([s]) and "attack" not in s and "damage" not in s
                }
    assert strange <= {("way-of-the-spellshot", "gunslinger")}
