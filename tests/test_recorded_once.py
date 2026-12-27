"""Gear, coins and spells that are recorded only as they are at the current level.

A document replays at any level, so without a word the sheet a 10th-level
fighter had at 1st level printed a +2 greater striking longsword (#148).
"""

from __future__ import annotations

import pytest

from pf2e_mcp.server import character_import, character_replay, sheet


@pytest.fixture
def fighter() -> dict:
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": 10},
        "build": {"ancestry": "human", "background": "farmhand", "class": "fighter"},
        "plan": [{"level": 1}],
        "gear": {
            "currency": {"gp": 12},
            "carried": [
                {"item": "longsword", "runes": ["weapon-potency-2", "striking"]},
                {"item": "full-plate", "worn": True, "runes": ["armor-potency-1", "resilient"]},
                {"item": "rope"},
            ],
        },
    }


def _recorded(document: dict, level: int | None, conn) -> dict | None:
    derivation = character_replay.at_level(document, level, conn)["_derivation"]
    found = derivation["as_recorded"]
    assert not found or found["note"] in derivation["notes"]
    return found


def test_the_current_level_needs_no_note(fighter, conn):
    assert _recorded(fighter, None, conn) is None
    assert _recorded(fighter, 10, conn) is None


@pytest.mark.parametrize("level", [1, 15])
def test_another_level_says_where_gear_and_coins_are_from(fighter, conn, level):
    found = _recorded(fighter, level, conn)
    assert (found["level"], found["what"]) == (10, ["gear", "coins"])
    assert f"level {level}" in found["note"]


def test_items_above_the_level_are_named_with_the_level_of_their_runes(fighter, conn):
    assert "Items above level 1: Longsword (level 10), Full Plate (level 8)." in _recorded(fighter, 1, conn)["note"]
    assert "Items above" not in _recorded(fighter, 15, conn)["note"]
    # A copied rune is not the item's own.
    fighter["gear"]["carried"][0] |= {"runesFrom": "doubling-rings", "ownRunes": ["weapon-potency-1"]}
    assert "Longsword (level 2)" in _recorded(fighter, 1, conn)["note"]


def test_many_items_are_counted_and_not_all_named(fighter, conn):
    fighter["gear"]["carried"] = [
        {"item": item, "runes": ["striking"]} for item in ("longsword", "mace", "spear", "dagger", "maul", "club", "sickle")
    ]
    note = _recorded(fighter, 1, conn)["note"]
    assert note.count("(level 4)") == 5 and note.endswith(" and 2 more.")


def test_nothing_recorded_is_nothing_to_say(fighter, conn):
    del fighter["gear"]
    assert _recorded(fighter, 1, conn) is None
    fighter["gear"] = {"currency": {"gp": 0}, "wishlist": [{"item": "longsword"}]}
    fighter["spellcasting"] = {"entries": [{"name": "Arcane", "tradition": "arcane", "type": "prepared", "spells": {}}]}
    assert _recorded(fighter, 1, conn) is None


def test_coins_that_the_gold_journal_dates_are_not_todays(fighter, conn):
    fighter["ledger"] = [{"level": 1, "kind": "starting", "gp": 15}, {"level": 9, "kind": "treasure", "gp": 500}]
    assert _recorded(fighter, 1, conn)["what"] == ["gear"]


def test_spells_count_and_those_dated_by_the_plan_do_not(fighter, conn):
    del fighter["gear"]
    fighter["build"]["class"] = "bard"
    entry = {"name": "Occult", "tradition": "occult", "type": "spontaneous", "ability": "cha"}
    fighter["spellcasting"] = {"entries": [entry]}
    fighter["plan"][0]["choices"] = [{"slot": "spell", "pick": "soothe"}]
    assert _recorded(fighter, 1, conn) is None
    entry["spells"] = {"1": ["soothe"]}
    assert _recorded(fighter, 1, conn)["what"] == ["spells"]
    fighter["spellcasting"] = {"focusSpells": ["counter-performance"]}
    assert _recorded(fighter, 1, conn)["what"] == ["spells"]


def test_the_sheet_says_so_where_the_gear_and_spells_are(fighter, conn, tmp_path):
    fighter["spellcasting"] = {"entries": [
        {"name": "Arcane", "tradition": "arcane", "type": "prepared", "ability": "int", "spells": {"1": ["fear"]}},
    ]}
    out = tmp_path / "sheet.html"
    result = sheet.render_character_sheet(fighter, str(out), level=1)
    assert "as of level 10" in result["warnings"][0]
    pages = out.read_text(encoding="utf-8").split('<section class="page')
    line = "<b>Gear, coins and spells as recorded at level 10</b>, not for level 1."
    assert [p.split('data-sec="')[1].split('"')[0] for p in pages if line in p] == ["core", "spellcasting", "inventory"]

    result = sheet.render_character_sheet(fighter, str(out))
    assert not result["warnings"] and "as recorded at level" not in out.read_text(encoding="utf-8")


def test_an_export_for_another_level_says_so(fighter, conn):
    assert "as of level 10" in character_import.to_pathbuilder(fighter, 1, conn)["warnings"][0]
    assert "warnings" not in character_import.to_pathbuilder(fighter, None, conn)
