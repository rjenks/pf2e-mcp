"""Gear, coins and spells that the plan records for another level (#164)."""

from __future__ import annotations

import copy

import pytest

from pf2e_mcp.server import character, character_edits, character_import, character_replay, level_state, sheet


def _document() -> dict:
    """A 10th-level fighter who had a plain sword at 1st level, a striking one
    from 4th, and is going to have a greater striking one at 12th."""
    def sword(*runes: str) -> dict:
        return {"carried": [{"item": "longsword", **({"runes": list(runes)} if runes else {})}]}

    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": 10},
        "build": {"ancestry": "human", "background": "farmhand", "class": "fighter"},
        "plan": [
            {"level": 1, "gear": sword()},
            {"level": 4, "gear": {**sword("weapon-potency-1", "striking"), "currency": {"gp": 3}}},
            {"level": 12, "gear": sword("weapon-potency-2", "striking-greater")},
        ],
        "gear": {"currency": {"gp": 12}, **sword("weapon-potency-2", "striking")},
    }


@pytest.mark.parametrize("level, potency, striking, coins", [
    (1, 0, "", 12), (3, 0, "", 12), (4, 1, "striking", 3), (9, 1, "striking", 3), (10, 2, "striking", 12),
    (11, 2, "striking", 12), (12, 2, "greater striking", 12), (20, 2, "greater striking", 12),
])
def test_a_level_has_the_latest_state_at_or_below_it(conn, level, potency, striking, coins):
    state = character_replay.at_level(_document(), level, conn)
    [weapon] = state["weapons"]
    assert (weapon["pot"], weapon["str"], state["money"]["gp"]) == (potency, striking, coins)


def test_only_what_no_level_records_is_said_to_be_of_now(conn):
    def recorded(level):
        return character_replay.at_level(_document(), level, conn)["_derivation"]["as_recorded"]

    assert recorded(1)["what"] == ["coins"] and recorded(4) is None and recorded(10) is None
    assert recorded(11)["what"] == ["gear", "coins"] and recorded(12)["what"] == ["coins"]


def test_the_gold_journal_counts_before_a_recorded_purse(conn):
    document = _document()
    document["ledger"] = [{"level": 1, "kind": "starting", "gp": 15}, {"level": 9, "kind": "treasure", "gp": 500}]
    assert character_replay.at_level(document, 4, conn)["money"]["gp"] == 15


def test_the_sheet_and_the_export_use_it(conn, tmp_path):
    out = tmp_path / "sheet.html"
    assert not sheet.render_character_sheet(_document(), str(out), level=4)["warnings"]
    assert "as recorded at level" not in out.read_text(encoding="utf-8")
    exported = character_import.to_pathbuilder(_document(), 4, conn)
    assert exported["build"]["weapons"][0]["pot"] == 1 and "warnings" not in exported


def test_each_part_of_the_spells_goes_by_itself():
    now = {"entries": [{"name": "Now"}], "focusSpells": ["fire-ray"], "focusPoints": 2}
    then = {"entries": [{"name": "Then"}], "focusSpells": []}
    document = {"identity": {"currentLevel": 5}, "plan": [{"level": 2, "spellcasting": then}], "spellcasting": now}
    state = level_state.at(document, 3)
    assert state.document["spellcasting"] == {**then, "focusPoints": 2}
    assert state.current == {"carried", "currency", "focusPoints"}
    assert level_state.at(document, 5).document is document
    assert level_state.at(document, 1).document["spellcasting"] == now
    assert level_state.at(document, 6).document["spellcasting"] == now  # what was had before 5th is past


def _issues(conn, document):
    return {(i["code"], i["path"]) for i in character.validate_document(document, conn)["issues"]}


def test_a_state_is_checked_like_the_current_one(conn):
    document = _document()
    before = _issues(conn, document)
    assert not any("/gear" in path for _, path in before)
    document["plan"][0]["gear"]["carried"].append({"item": "rope", "container": "backpack"})
    document["plan"][2]["gear"]["carried"].append({"item": "no-such-thing"})
    document["build"]["class"] = "wizard"
    document["plan"][1]["spellcasting"] = {"entries": [
        {"name": "Arcane", "tradition": "arcane", "type": "prepared", "spells": {"1": ["heal", "force-barrage"]}},
    ]}
    assert _issues(conn, document) >= {
        ("container_not_carried", "/plan/0/gear/carried/1/container"),
        ("unknown_slug", "/plan/2/gear/carried/1/item"),
        ("spell_tradition", "/plan/1/spellcasting/entries/0/spells/1/0"),
    }


def test_a_state_of_the_current_level_is_not_used(conn):
    document = _document()
    document["plan"].insert(2, {"level": 10, "gear": copy.deepcopy(document["gear"])})
    assert not any(code == "level_state_unused" for code, _ in _issues(conn, document))
    document["plan"][2]["gear"]["currency"] = {"gp": 1}
    assert ("level_state_unused", "/plan/2/gear/currency") in _issues(conn, document)
    assert character_replay.at_level(document, 10, conn)["money"]["gp"] == 12


def test_a_wishlist_belongs_to_now():
    document = _document()
    document["plan"][0]["gear"]["wishlist"] = []
    assert character.check_structure(document)


def test_keeping_the_state_before_a_level_up(conn):
    document = _document()
    document["gear"]["wishlist"] = [{"item": "rope"}]
    result = character_edits.edit_character(document, [
        {"op": "keep_state"}, {"op": "set", "path": "/identity/currentLevel", "value": 11},
        {"op": "set", "path": "/gear/currency", "value": {"gp": 99}},
    ])
    changed = result["character"]
    assert result["changes"][0]["path"] == "/plan/2" and changed["plan"][2]["level"] == 10
    assert changed["plan"][2]["gear"] == {k: document["gear"][k] for k in ("carried", "currency")}
    assert character_replay.at_level(changed, 10, conn)["money"]["gp"] == 12
    assert character_replay.at_level(changed, 11, conn)["money"]["gp"] == 99
    del document["gear"]
    with pytest.raises(ValueError, match="nothing|no gear"):
        character_edits.edit_character(document, [{"op": "keep_state"}])
