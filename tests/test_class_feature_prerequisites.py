"""Prerequisites naming something a class grants automatically (#3).

Class features are not feats, so matching a prerequisite against the recorded
feats failed for every one of them and silently dropped the feats asking. The
characters here record no `specials`, because a build in progress often has
none.
"""

from __future__ import annotations

import json

import pytest

from pf2e_mcp.server import build_tools
from pf2e_mcp.server import pf2e_math as m


def named(character: dict, name: str) -> bool | None:
    derived = build_tools._build_derived(character)
    return m.check_single_prerequisite(character, "named_reference", {"name": name}, derived)


def status(conn, character: dict, feat: str) -> str:
    row = conn.execute("SELECT id FROM entries WHERE pack = 'feats' AND name = ?", (feat,)).fetchone()
    return build_tools.check_prerequisite(character, row["id"])["status"]


def test_every_class_meets_prerequisites_for_its_own_automatic_features(conn):
    wanted = {
        n.lower()
        for r in conn.execute("SELECT kind, structured FROM prerequisites WHERE structured IS NOT NULL")
        for n in m.referenced_names(r["kind"], json.loads(r["structured"]))
    }
    checked = set()
    for row in conn.execute("SELECT name, raw_json FROM entries WHERE pack = 'classes'").fetchall():
        for item in json.loads(row["raw_json"])["system"]["items"].values():
            # "Familiar (Witch)" and the like have a check of their own.
            if item["name"].lower() not in wanted:
                continue
            character = {"class": row["name"], "level": item["level"], "feats": []}
            assert named(character, item["name"]) is True, (row["name"], item["name"])
            if item["level"] > 1:
                character["level"] -= 1
                assert named(character, item["name"]) is False, (row["name"], item["name"])
            checked.add(row["name"])
    assert len(checked) > 20


def test_another_class_does_not_have_the_feature(conn):
    fighter = {"class": "Fighter", "level": 20, "feats": []}
    assert named(fighter, "Sneak Attack") is False
    assert named(fighter, "Flurry of Blows") is False


def test_an_archetype_feat_that_grants_the_feature_counts(conn):
    fighter = {"class": "Fighter", "level": 12, "feats": [["Sneak Attacker"], ["Spellstriker"]]}
    assert named(fighter, "sneak attack") is True
    assert named(fighter, "Spellstrike") is True
    # Stated only in the feat's text: "You gain the Reactive Strike reaction."
    assert named({"class": "Rogue", "level": 14, "feats": [["Avenger of Wrath"]]}, "Reactive Strike") is True


def test_what_a_feature_gives_under_another_name_counts(conn):
    assert named({"class": "Guardian", "level": 1}, "Intercept Attack") is True
    assert named({"class": "Champion", "level": 1}, "champion's reaction") is True
    assert named({"class": "Barbarian", "level": 15}, "greater weapon specialization") is True


def test_a_class_archetype_gives_up_the_features_it_replaces(conn):
    assert named({"class": "Fighter", "level": 1}, "Shield Block") is True
    assert named({"class": "Fighter", "level": 1, "specials": ["Warrior of Legend"]}, "Shield Block") is False


def test_a_record_without_a_class_leaves_a_class_feature_unconfirmed(conn):
    assert named({"class": None, "level": 5}, "Flurry of Blows") is None
    assert named({"class": None, "level": 5}, "Toughness") is False


def test_available_feats_include_those_asking_for_a_class_feature(conn):
    def available(class_name: str, level: int) -> set[str]:
        character = {"class": class_name, "level": level, "feats": []}
        return {f["name"] for f in build_tools.list_available_feats(character, "class")["available"]}

    assert "Call Wizardly Tools" in available("Wizard", 4)
    assert "Magus's Analysis" in available("Magus", 1)
    assert "Stunning Blows" in available("Monk", 2)


def test_a_prerequisite_naming_a_spell_is_met_by_knowing_it(conn):
    monk = {
        "class": "Monk", "level": 4, "feats": [["Qi Spells"]],
        "focus": {"occult": {"wis": {"focusSpells": ["Inner Upheaval"]}}},
    }
    assert status(conn, monk, "Elemental Fist") == "eligible"
    # Every bard learns it from the Composition Spells feature.
    assert status(conn, {"class": "Bard", "level": 20}, "Discordant Voice") == "eligible"


def test_a_missing_spell_is_unconfirmed(conn):
    kind = conn.execute("SELECT kind FROM prerequisites WHERE raw_text = 'courageous anthem'").fetchone()[0]
    if kind != "knows_spell":
        pytest.skip("Database predates bare spell names as knows_spell; re-run the ingestion.")
    assert status(conn, {"class": "Monk", "level": 4, "feats": []}, "Elemental Fist") == "unconfirmed"


def test_a_spellcasting_class_feature_means_spell_slots(conn):
    """"Though you can cast your focus spells, you don't qualify for feats and
    other rules that require you to be a spellcaster or have a spellcasting
    class feature" (Player Core pg. 298, AoN Rules.aspx?ID=2230)."""
    feat = "War Mage Dedication"
    trained = {"proficiencies": {"castingDivine": 2}, "level": 4, "feats": []}
    assert status(conn, {**trained, "class": "Champion"}, feat) == "ineligible"
    assert status(conn, {**trained, "class": "Monk", "feats": [["Qi Spells"]]}, feat) == "ineligible"
    assert status(conn, {**trained, "class": "Cleric"}, feat) == "eligible"
    assert status(conn, {**trained, "class": "Monk", "dualClass": "Cleric"}, feat) == "eligible"
    # Slots from an archetype may not be on record yet.
    derived = build_tools._build_derived({**trained, "class": "Monk", "feats": [["Basic Wizard Spellcasting"]]})
    assert derived["has_spellcasting_feat"] is True


def test_a_focus_caster_may_still_cast_a_spell_of_the_tradition():
    champion = {"level": 4, "feats": [], "proficiencies": {"castingDivine": 2}}
    spec = {"tradition": ["divine"]}
    no_slots = {"class_slot_rank": 0}
    assert m.check_single_prerequisite(champion, "casts_spells", spec, no_slots) is False
    any_source = {**spec, "any_source": True}
    assert m.check_single_prerequisite(champion, "casts_spells", any_source, no_slots) is None
