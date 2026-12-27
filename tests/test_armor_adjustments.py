"""What changes the statistics of worn armor, and the rune that raises the
proficiency rank with one weapon (#142)."""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import build_tools, sheet, worn_armor
from pf2e_mcp.server import pf2e_math as m


def _character(armor: str | None = None, *equipment: list, strength: int = 18, **more) -> dict:
    return {
        "name": "Test", "class": "Rogue", "ancestry": "Human", "level": 10,
        "abilities": {"str": strength, "dex": 18, "con": 10, "int": 10, "wis": 10, "cha": 10},
        "proficiencies": {
            "unarmored": 2, "light": 2, "medium": 4, "heavy": 6, "simple": 4, "martial": 4, "advanced": 2,
        },
        "attributes": {"ancestryhp": 8, "classhp": 10}, "feats": [], "weapons": [],
        "armor": [{"name": armor, "worn": True, "pot": 0, "res": "", "runes": []}] if armor else [],
        "equipment": list(equipment), **more,
    }


def _armor(record: dict, conn) -> dict:
    printed, _ = sheet._armor_stats(record, sheet._Library(conn), record["abilities"])
    return {k: printed[k] for k in ("category", "ac_bonus", "dex_cap", "check_penalty", "speed_penalty")}


SKIRT, DUSTER = ["Armored Skirt", 1], ["Plated Duster", 1]


@pytest.mark.parametrize("armor, over, category, ac_bonus, dex_cap, strength, group", [
    ("Breastplate", SKIRT, "heavy", 5, 0, 4, "plate"),
    ("Chain Shirt", SKIRT, "medium", 3, 2, 2, "chain"),
    ("Full Plate", SKIRT, "heavy", 5, 1, 3, "plate"),
    ("Leather Armor", DUSTER, "medium", 2, 3, 1, "composite"),
    ("Chain Shirt", DUSTER, "medium", 3, 2, 2, "composite"),
])
def test_what_is_worn_over_armor_changes_it(conn, armor, over, category, ac_bonus, dex_cap, strength, group):
    worn = worn_armor.find(conn, _character(armor, over))
    assert worn.adjusted_by == [over[0]]
    assert (worn.category, worn.system["acBonus"], worn.system["dexCap"], worn.system["strength"],
            worn.system["group"]) == (category, ac_bonus, dex_cap, strength, group)
    assert "noisy" in worn.system["traits"]["value"]


def test_the_total_and_the_sheet_go_by_the_changed_armor(conn):
    plain, skirted = _character("Breastplate"), _character("Breastplate", SKIRT)
    before, after = map(build_tools.calculate_derived_stats, (plain, skirted))
    # +1 item, -1 Dexterity, and master in heavy armor for expert in medium.
    assert (after["armor_rank"], after["ac"] - before["ac"]) == (6, 2)
    assert after["armor"]["adjusted_by"] == ["Armored Skirt"]
    weak = _character("Breastplate", SKIRT, strength=16)
    assert _armor(weak, conn) == {
        "category": "heavy", "ac_bonus": 5, "dex_cap": 0, "check_penalty": -3, "speed_penalty": -5,
    }


@pytest.mark.parametrize("armor, over", [
    ("Leather Armor", SKIRT), ("Breastplate", DUSTER), ("Hide Armor", DUSTER),
    ("Breastplate", ["Armored Skirt", 1, "pack"]), ("Explorer's Clothing", DUSTER),
])
def test_it_does_nothing_for_other_armor_or_in_a_pack(conn, armor, over):
    worn = worn_armor.find(conn, _character(armor, over))
    assert not worn.adjusted_by
    assert worn.system == worn_armor.find(conn, _character(armor)).system


def test_only_one_of_them_counts(conn):
    worn = worn_armor.find(conn, _character("Chain Shirt", DUSTER, SKIRT))
    assert worn.adjusted_by == ["Armored Skirt"] and worn.system["acBonus"] == 3
    [conflict] = worn.conflicts
    assert "Plated Duster can't be used alongside Armored Skirt" in conflict


@pytest.mark.parametrize("strength, speed", [(18, 25), (14, 15)])
def test_heavy_construction_makes_the_power_suit_heavy(conn, strength, speed):
    suit = {"strength": strength, "class": "Inventor", "attributes": {"ancestryhp": 8, "classhp": 8, "speed": 25}}
    before = build_tools.calculate_derived_stats(_character("Power Suit", **suit))
    record = _character("Power Suit", specials=["Heavy Construction"], **suit)
    record["proficiencies"]["heavy"] = 0
    after = build_tools.calculate_derived_stats(record)
    assert _armor(record, conn)["category"] == "heavy"
    # As good as medium armor, with which the character is an expert.
    assert after["armor_rank"] == before["armor_rank"] == 4
    assert after["ac"] == before["ac"]
    assert after["speeds"]["land"]["total"] == speed
    assert after["bulk"]["bulk"] == before["bulk"]["bulk"] + 1


def test_heavy_construction_leaves_other_armor_alone(conn):
    record = _character("Full Plate", specials=["Heavy Construction"])
    record["proficiencies"]["heavy"] = 0
    assert build_tools.calculate_derived_stats(record)["armor_rank"] == 0
    subtle = worn_armor.find(conn, _character("Subterfuge Suit", specials=["Heavy Construction"]))
    assert not subtle.adjusted_by and subtle.category == "medium"


def test_everything_that_changes_armor_is_known(conn):
    """By rule element, or by text that says so about armor worn with it."""
    changes, said = set(), set()
    text = re.compile(r"(?:increases|reduces?|worsens) the armor's (?:item bonus|check penalty|Dex cap)")
    for row in conn.execute(
        "SELECT slug, raw_json FROM entries WHERE pack IN ('equipment', 'feats', 'class-features', 'heritages', "
        "'ancestry-features', 'backgrounds')"
    ):
        system = json.loads(row["raw_json"])["system"]
        for rule in system.get("rules") or []:
            if rule.get("key") == "ItemAlteration" and (
                rule.get("itemType") == "armor" or rule.get("itemId") == worn_armor.INNOVATION_ID
            ):
                assert rule["property"] in worn_armor._FIELDS, row["slug"]
                changes.add(row["slug"])
        if text.search((system.get("description") or {}).get("value") or ""):
            said.add(row["slug"])
    assert changes == {"armored-skirt", "heavy-construction"}
    assert said == set(worn_armor.ADJUSTERS)


# ------------------------------------------------------------ ancestral echoing

def _weapon(name: str, category: str, *runes: str) -> dict:
    return {"name": name, "qty": 1, "prof": category, "die": "d8", "pot": 1, "str": "", "runes": list(runes)}


@pytest.mark.parametrize("ranks, expected", [
    ({"martial": 4, "advanced": 2}, 4), ({"martial": 6, "advanced": 2}, 4), ({"martial": 4, "advanced": 4}, 4),
])
@pytest.mark.parametrize("rune", ["ancestral-echoing", "Ancestral Echoing"])
def test_ancestral_echoing_is_a_rank_up_to_the_best(conn, ranks, expected, rune):
    record = _character(weapons=[_weapon("Dwarven War Axe", "advanced", rune), _weapon("Gnome Flickmace", "advanced")])
    record["proficiencies"] |= ranks
    found = build_tools.calculate_derived_stats(record)["weapon_ranks"]
    assert found == {"Dwarven War Axe": expected, "Gnome Flickmace": ranks["advanced"]}


def test_the_strike_uses_it_and_the_kind_of_weapon_does_not(conn):
    from pf2e_mcp.server import passive_traits, weapon_ranks

    record = _character(weapons=[_weapon("Dwarven War Axe", "advanced", "ancestral-echoing")])
    held = passive_traits.recorded_entries(conn, record)
    ranks = weapon_ranks.derive(conn, record, held)
    assert not any(ranks.specific.values())
    assert any("expert in one Lore" in note for note in ranks.notes)
    strike, _fist = sheet._strikes(
        record, record["abilities"], 10, record["proficiencies"], sheet._Library(conn), ranks=ranks.carried
    )[0]
    # Strength +4, expert at 10th level, +1 potency.
    assert strike["attack"] == m.ability_mod(18) + 14 + 1
