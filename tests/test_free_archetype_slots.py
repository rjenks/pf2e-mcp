"""An over-spent Free Archetype slot is an error only where the record names the slot (#18).

The variant gives "an extra class feat at 2nd level and every even level
thereafter that they can use only for archetype feats" (GM Core pg. 84).
Archetype feats also fit ordinary class and skill slots, so a count of them
never proves an overspend.
"""

from __future__ import annotations

import pytest

from pf2e_mcp.server import additional_feats, build_tools, character_import, character_replay

VARIANT = ["free-archetype"]


def _fighter(level: int, *feats: list) -> dict:
    return {"name": "Test", "class": "Fighter", "level": level, "feats": list(feats)}


def _document(level: int, *picks: tuple, variant: bool = True) -> dict:
    """`picks` are (level, slot, pick)."""
    plan: dict[int, dict] = {}
    for at, slot, pick in picks:
        plan.setdefault(at, {"level": at, "choices": []})["choices"].append({"slot": slot, "pick": pick})
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test", "currentLevel": level},
        "build": {
            "ancestry": "dwarf", "heritage": "death-warden-dwarf", "background": "field-medic",
            "class": "fighter", "keyAttribute": "str",
            "variantRules": ["freeArchetype"] if variant else [],
        },
        "plan": [plan[at] for at in sorted(plan)],
    }


def _slot_errors(character: dict, variant_rules=None) -> list[str]:
    errors = build_tools.validate_build(character, variant_rules=variant_rules)["errors"]
    return [e for e in errors if "Free Archetype slot" in e]


def test_two_feats_in_one_pathbuilder_slot_is_an_error(conn):
    character = _fighter(
        2,
        ["Medic Dedication", None, "Archetype Feat", 2, "Free Archetype 2", "standardChoice", None],
        ["Wrestler Dedication", None, "Archetype Feat", 2, "Free Archetype 2", "standardChoice", None],
    )
    (error,) = _slot_errors(character, VARIANT)
    assert "Medic Dedication, Wrestler Dedication" in error


@pytest.mark.parametrize("slot", [1, 3, 6])
def test_a_slot_the_character_does_not_have_is_an_error(conn, slot):
    character = _fighter(5, ["Medic Dedication", None, "Archetype Feat", slot, f"Free Archetype {slot}"])
    assert len(_slot_errors(character, VARIANT)) == 1


def test_two_native_choices_in_one_slot_is_an_error(conn):
    document = _document(
        2, (2, "archetypeFeat", "medic-dedication"), (2, "archetypeFeat", "wrestler-dedication")
    )
    assert len(_slot_errors(document)) == 1


def test_archetype_feats_in_ordinary_slots_are_never_an_error(conn):
    document = _document(
        4,
        (2, "archetypeFeat", "medic-dedication"),
        (2, "classFeat", "wrestler-dedication"),
        (4, "archetypeFeat", "treat-condition"),
        (4, "classFeat", "combat-grab"),
        (4, "skillFeat", "holistic-care"),
        (6, "archetypeFeat", "doctors-visitation"),  # planned, not reached
    )
    assert _slot_errors(document) == []
    rows = character_replay.at_level(document, 4, conn)["feats"]
    assert [r[4] for r in rows if r[0] == "Medic Dedication"] == ["Free Archetype 2"]


def test_rows_that_do_not_name_the_slot_are_never_an_error(conn):
    rows = [
        ["Medic Dedication", None, "Archetype Feat", 2, "Archetype Feat"],
        ["Wrestler Dedication", None, "Archetype Feat", 2, "Archetype Feat"],
        ["Archer Dedication", None, "Archetype Feat", 2],
    ]
    assert _slot_errors(_fighter(2, *rows), VARIANT) == []


def test_what_a_feat_in_the_slot_gave_spends_nothing(conn):
    parent = ["Medic Dedication", None, "Archetype Feat", 2, "Free Archetype 2", "parentChoice", None]
    child = ["Battle Medicine", None, "Skill Feat", 2, "Free Archetype 2", "childChoice", "Free Archetype 2"]
    awarded = ["Battle Medicine", None, "Awarded Feat", 2, "Free Archetype 2"]
    assert _slot_errors(_fighter(2, parent, child), VARIANT) == []
    assert _slot_errors(_fighter(2, parent, awarded), VARIANT) == []
    # One native choice listing several picks is one slot spent.
    listed = _document(2, (2, "archetypeFeat", ["medic-dedication", "battle-medicine"]))
    assert _slot_errors(listed) == []


def test_the_slot_without_the_variant_is_a_warning(conn):
    document = _document(2, (2, "archetypeFeat", "medic-dedication"), variant=False)
    result = build_tools.validate_build(document)
    assert not [e for e in result["errors"] if "Free Archetype" in e]
    assert any("the variant is not on" in w for w in result["warnings"])


def test_a_free_archetype_feat_leaves_the_class_slot_owed(conn):
    document = _document(2, (1, "classFeat", "sudden-charge"), (2, "archetypeFeat", "medic-dedication"))
    warnings = build_tools.validate_build(document)["warnings"]
    assert any(w.startswith("No class feat recorded for level 2 ") for w in warnings)


def test_import_keeps_the_slot_and_the_variant(conn):
    export = {"build": {
        "name": "Test", "class": "Fighter", "level": 2, "ancestry": "Dwarf",
        "feats": [
            ["Medic Dedication", None, "Archetype Feat", 2, "Free Archetype 2", "standardChoice", None],
            ["Wrestler Dedication", None, "Archetype Feat", 2, "Fighter Feat 2", "standardChoice", None],
        ],
    }}
    document = character_import.from_pathbuilder(export, conn)
    assert document["build"]["variantRules"] == ["freeArchetype"]
    slots = {c["pick"]: c["slot"] for e in document["plan"] for c in e.get("choices", [])}
    assert slots["medic-dedication"] == "archetypeFeat"
    assert slots["wrestler-dedication"] == "classFeat"
    assert _slot_errors(document) == []


@pytest.mark.parametrize(("slot", "owed"), [("Fighter Feat 2", False), ("Archetype Feat 2", True)])
def test_an_archetype_feat_fills_the_class_slot_it_names(conn, slot, owed):
    character = _fighter(
        2,
        ["Sudden Charge", None, "Class Feat", 1, "Fighter Feat 1"],
        ["Medic Dedication", None, "Archetype Feat", 2, slot],
    )
    warnings = build_tools.validate_build(character, variant_rules=VARIANT)["warnings"]
    assert any(w.startswith("No class feat recorded for level 2 ") for w in warnings) is owed


def test_a_feat_of_no_archetype_in_the_slot_is_a_warning(conn):
    if not additional_feats.listings(conn):
        pytest.skip("Database predates archetype_additional_feats.dedication_id")
    document = _document(
        6,
        (2, "archetypeFeat", "wrestler-dedication"),
        (4, "archetypeFeat", "combat-grab"),  # a fighter feat the wrestler archetype lists
        (6, "archetypeFeat", "reactive-shield"),
    )
    found = [w for w in build_tools.validate_build(document)["warnings"] if "takes only archetype" in w]
    assert len(found) == 1 and "'Reactive Shield' is recorded in the level 6" in found[0]
