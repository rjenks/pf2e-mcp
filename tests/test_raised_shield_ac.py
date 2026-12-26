"""AC with a shield raised, reported beside AC (#8).

Whether a shield is raised changes turn to turn, so no character file records
it. Both numbers are reported instead, for any character carrying a shield.
"""

from __future__ import annotations

import pytest

from pf2e_mcp.server import build_tools, sheet


def _character(**gear) -> dict:
    return {
        "name": "Test", "class": "Champion", "ancestry": "Human", "level": 5,
        "abilities": {"str": 18, "dex": 12, "con": 12, "int": 10, "wis": 10, "cha": 10},
        "proficiencies": {"heavy": 4, "unarmored": 2},
        **gear,
    }


def _derived(**gear) -> dict:
    return build_tools.calculate_derived_stats(_character(**gear))


def _worn(name: str) -> dict:
    return {"name": name, "worn": True}


# AC bonuses as listed on AoN's Shields page (Player Core pg. 274).
@pytest.mark.parametrize("name, bonus", [("Buckler", 1), ("Wooden Shield", 2), ("Steel Shield", 2)])
def test_ac_is_reported_with_and_without_the_shield_raised(conn, name, bonus):
    bare = _derived()
    derived = _derived(equipment=[[name, 1]])
    assert derived["ac"] == bare["ac"]
    assert derived["shield"] == {"name": name, "ac_bonus": bonus, "ac_raised": bare["ac"] + bonus}


def test_no_shield_reports_none(conn):
    assert _derived(armor=[_worn("Full Plate")])["shield"] is None


@pytest.mark.parametrize("name, bonus", [("Tower Shield", 2), ("Fortress Shield", 3), ("Rampart Shield", 2)])
def test_a_tower_shield_also_reports_take_cover(conn, name, bonus):
    """Rampart Shield is a tower shield whose own text doesn't mention it."""
    derived = _derived(equipment=[[name, 1]])
    assert derived["shield"]["ac_raised"] == derived["ac"] + bonus
    assert derived["shield"]["ac_raised_taking_cover"] == derived["ac"] + 4


def test_other_shields_get_nothing_from_take_cover(conn):
    """Sapling Shield (Minor) is a buckler whose text mentions Take Cover."""
    assert "ac_raised_taking_cover" not in _derived(equipment=[["Sapling Shield (Minor)", 1]])["shield"]


def test_a_shield_listed_before_the_armor_does_not_hide_it(conn):
    """Pathbuilder lists shields under `armor`, marked worn like the armor."""
    plate, steel = _worn("Full Plate"), _worn("Steel Shield")
    # 10 + 0 Dex (capped) + 5 level + 4 expert + 6 full plate
    assert _derived(armor=[plate])["ac"] == 25
    for armor in ([plate, steel], [steel, plate]):
        derived = _derived(armor=armor)
        assert (derived["ac"], derived["shield"]["ac_raised"]) == (25, 27)


def test_the_sheet_prints_the_same_numbers(conn, tmp_path):
    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(_character(armor=[_worn("Full Plate"), _worn("Tower Shield")]), str(out))
    page = out.read_text(encoding="utf-8")
    assert "<b>27</b> raised, <b>29</b> with Take Cover" in page
