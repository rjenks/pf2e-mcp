"""Mythic runes, and that every fundamental rune in the rules data is known
(#142). One that isn't would count as no rune at all, with nothing to say so."""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import build_tools, character_import, character_replay, sheet, strikes
from pf2e_mcp.server import pf2e_math as m

MAJOR = (["weapon-potency-3", "striking-major"], ["armor-potency-3", "resilient-major"])
MYTHIC = (["mythic-weapon-potency", "mythic-striking"], ["mythic-armor-potency", "mythic-resilient"])


def _document(weapon: list[str], armor: list[str], **more) -> dict:
    return {
        "schemaVersion": 1,
        "identity": {"name": "Etched", "currentLevel": 20},
        "build": {"ancestry": "human", "background": "warrior", "class": "fighter", "heritage": None},
        "plan": [{"level": 1}],
        "gear": {"carried": [
            {"item": "longsword", "runes": weapon, **more}, {"item": "full-plate", "worn": True, "runes": armor},
        ]},
    }


def _numbers(character: dict, conn) -> dict:
    stats = build_tools.calculate_derived_stats(character)
    build = character.get("build", character)
    rows, _ = sheet._strikes(
        build, build["abilities"], 20, build["proficiencies"], sheet._Library(conn), ranks=stats["weapon_ranks"]
    )
    return {"ac": stats["ac"], **stats["saves"], "attack": rows[0]["attack"], "damage": rows[0]["damage"][:3]}


def test_a_mythic_rune_is_one_better_than_the_best_other(conn):
    major, mythic = (_numbers(character_replay.at_level(_document(*runes), 20, conn), conn)
                     for runes in (MAJOR, MYTHIC))
    assert (major.pop("damage"), mythic.pop("damage")) == ("4d8", "5d8")
    assert mythic == {name: n + 1 for name, n in major.items()}


def test_the_sheet_names_and_prices_them_as_fundamental_runes(conn):
    state = character_replay.at_level(_document(*MYTHIC), 20, conn)
    lib = sheet._Library(conn)
    rows, _ = sheet._strikes(state, state["abilities"], 20, state["proficiencies"], lib)
    assert rows[0]["rune_labels"] == ["+4 potency", "mythic striking"]
    armor, _ = sheet._armor_stats(state, lib, state["abilities"])
    assert armor["rune_labels"] == ["+4 potency", "mythic resilient"]
    inventory, _ = sheet._inventory(state, lib)
    assert "Mythic Weapon Potency, Mythic Striking" in inventory
    assert "140001 gp" in inventory  # a longsword and two runes of 70,000 gp


def test_etching_one_on_a_specific_item_costs_the_difference(conn):
    lib = sheet._Library(conn)
    rune = lib.by_slug("mythic-weapon-potency", "equipment")
    assert sheet._rune_price_cp(lib, rune, ["weapon-potency-3"]) == (70_000 - 8_935) * 100
    assert sheet._rune_price_cp(lib, rune, ["striking-major"]) == 70_000 * 100


def test_an_export_keeps_them_and_says_what_may_not_read_them(conn):
    document = _document(*MYTHIC)
    export = character_import.to_pathbuilder(document, 20, conn)
    [weapon], [armor] = export["build"]["weapons"], export["build"]["armor"]
    assert (weapon["pot"], weapon["str"], weapon["runes"]) == (4, "mythicStriking", [])
    assert (armor["pot"], armor["res"], armor["runes"]) == (4, "mythicResilient", [])
    assert "Mythic runes are written as `pot` 4" in export["warnings"][0]
    assert _numbers(export, conn) == _numbers(character_replay.at_level(document, 20, conn), conn)

    back = character_import.from_pathbuilder(export, conn)
    back = back.get("document", back)
    assert [sorted(item["runes"]) for item in back["gear"]["carried"]] == [sorted(runes) for runes in MYTHIC]
    assert "warnings" not in character_import.to_pathbuilder(_document(*MAJOR), 20, conn)


@pytest.mark.parametrize("weapon, armor", [
    ({"pot": 0, "str": "", "runes": ["Mythic Weapon Potency", "Mythic Striking"]},
     {"pot": 0, "res": "", "runes": ["Mythic Armor Potency", "Mythic Resilient"]}),
    ({"pot": 4, "str": "mythicStriking", "runes": []}, {"pot": 4, "res": 4, "runes": []}),
])
def test_a_record_may_have_them_by_name_or_tier(conn, weapon, armor):
    state = character_replay.at_level(_document([], []), 20, conn)
    plain = _numbers(state, conn)
    state["weapons"][0] |= weapon
    state["armor"][0] |= armor
    etched = _numbers(state, conn)
    assert (etched["ac"], etched["will"], etched["attack"]) == (plain["ac"] + 4, plain["will"] + 4, plain["attack"] + 4)
    assert etched["damage"] == "5d8"


def test_doubling_rings_can_copy_one(conn):
    """The rune the rings suppress is the weapon's own, and may be mythic too."""
    own = {"runesFrom": "doubling-rings", "ownPotency": 4}
    weapon = character_replay.at_level(_document(MYTHIC[0], [], **own), 20, conn)["weapons"][0]
    assert strikes.own_runes_only(weapon)["pot"] == 4
    assert strikes.own_runes_only({"ownRunes": ["mythic-weapon-potency"]})["pot"] == 4


#: What only a fundamental rune is called, or does.
_NAMED = re.compile(r"\b(?:potency|striking|resilient|reinforcing)\b", re.I)
_DOES = re.compile(
    r"can be etched with \w+ property runes?|weapon deals \w+ weapon damage dice|"
    r"item bonus to saving throws(?: to the wearer)?\.", re.I
)


def test_every_fundamental_rune_in_the_rules_data_is_known(conn):
    found = {}
    for row in conn.execute("SELECT name, slug, raw_json FROM entries WHERE pack = 'equipment' AND type = 'equipment'"):
        system = json.loads(row["raw_json"])["system"]
        if not str((system.get("usage") or {}).get("value")).startswith("etched"):
            continue
        text = re.sub(r"<[^>]+>", " ", system["description"]["value"]).split("Activate")[0]
        if _NAMED.search(row["name"]) or _DOES.search(text):
            found[row["slug"]] = text
    known = {slug for slugs in m.FUNDAMENTAL_RUNES.values() for slug in slugs}
    assert set(found) == known
    for kind, gives in {
        "weapon-potency": r"\+{} item bonus|item bonus .*\+{}", "armor-potency": r"by {}\b",
        "resilient": r"\+{} item bonus",
    }.items():
        for tier, slug in enumerate(m.FUNDAMENTAL_RUNES[kind], 1):
            assert re.search(gives.replace("{}", str(tier)), found[slug]), slug
    # The data has the text of plain striking for greater and major striking too.
    assert "deals five weapon damage dice" in " ".join(found["mythic-striking"].split())
