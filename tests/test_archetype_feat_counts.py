"""How many feats a character has from each archetype (#26), and the rule that
reads it most often: no second dedication before "two other feats from this
archetype" (#122)."""

from __future__ import annotations

import pytest

from pf2e_mcp.server import additional_feats, build_tools
from pf2e_mcp.server.retraining import retrain_choice


def _character(level: int, *feats: tuple, category: str = "Class Feat") -> dict:
    return {
        "name": "Test",
        "class": "Ranger",
        "level": level,
        "abilities": {"str": 18, "dex": 16, "con": 14, "int": 10, "wis": 12, "cha": 10},
        "proficiencies": {},
        "feats": [[name, None, category, at, f"{category} {at}"] for name, at in feats],
    }


def _counts(character: dict) -> dict[str, tuple[int, int]]:
    """{dedication: (other feats, class feats)}."""
    found = build_tools.calculate_derived_stats(character)["archetype_feats"]
    return {a["dedication"]: (a["other_feats"], a["class_feats"]) for a in found}


def _exclusivity_errors(character: dict) -> list[str]:
    errors = build_tools.validate_build(character)["errors"]
    return [e for e in errors if "new archetype dedication" in e]


FIGHTER = (("Fighter Dedication", 2), ("Basic Maneuver", 4), ("Advanced Maneuver", 6))


@pytest.mark.parametrize(
    "picks",
    [
        FIGHTER,
        # The fighter feats gained, folded into the parent or beside it.
        (FIGHTER[0], ("Basic Maneuver (Combat Grab)", 4), ("Advanced Maneuver (Reactive Shield)", 6)),
        (*FIGHTER, ("Combat Grab", 4), ("Reactive Shield", 6)),
    ],
)
def test_a_feat_behind_another_archetype_feat_counts(conn, picks):
    assert _counts(_character(6, *picks)) == {"Fighter Dedication": (2, 3)}
    assert not _exclusivity_errors(_character(8, *picks, ("Rogue Dedication", 8)))
    rogue = conn.execute("SELECT id FROM entries WHERE pack = 'feats' AND name = 'Rogue Dedication'").fetchone()
    assert build_tools.check_prerequisite(_character(8, *picks), rogue["id"])["status"] == "eligible"


def test_a_second_dedication_is_still_refused_when_it_comes_early(conn):
    (error,) = _exclusivity_errors(_character(6, *FIGHTER[:2], ("Rogue Dedication", 6)))
    assert "Fighter Dedication still needed two" in error
    # A dedication recorded with the choice made inside it is one all the same.
    early = _character(4, ("Barbarian Dedication (Dragon Instinct)", 2), ("Rogue Dedication", 4))
    assert _exclusivity_errors(early)


def test_class_feats_count_the_dedication_and_repeats(conn):
    """What "each fighter archetype class feat you have" (Fighter Resiliency)
    comes to for six of them, one taken twice."""
    picks = (
        *FIGHTER,
        ("Reactive Striker", 6),
        ("Fighter Resiliency", 8),
        ("Advanced Maneuver", 10),
    )
    assert _counts(_character(11, *picks)) == {"Fighter Dedication": (5, 6)}


def test_a_skill_feat_is_of_the_archetype_but_not_a_class_feat(conn):
    character = _character(4, ("Medic Dedication", 2), ("Doctor's Visitation", 4))
    character["feats"].append(["Treat Condition", None, "Skill Feat", 4, "Skill Feat 4"])
    assert _counts(character) == {"Medic Dedication": (2, 2)}


def test_each_archetype_is_counted_apart(conn):
    picks = (*FIGHTER, ("Rogue Dedication", 8), ("Basic Trickery", 10), ("Skill Mastery", 12))
    assert _counts(_character(12, *picks)) == {"Fighter Dedication": (2, 3), "Rogue Dedication": (2, 3)}
    assert _counts(_character(2, ("Hunted Shot", 1))) == {}


def test_additional_feats_count_once_the_archetype_is_joined(conn):
    if not additional_feats.listings(conn):
        pytest.skip("Database predates archetype_additional_feats.dedication_id")
    after = _character(6, ("Wrestler Dedication", 2), ("Combat Grab", 4), ("Crushing Grab", 6))
    assert _counts(after) == {"Wrestler Dedication": (2, 3)}
    before = _character(6, ("Combat Grab", 4), ("Wrestler Dedication", 6))
    assert _counts(before) == {"Wrestler Dedication": (0, 1)}


def test_a_granted_class_feature_is_not_the_feat_of_its_name(conn):
    """Rogues gain Surprise Attack, which is also an assassin feat (#115)."""
    character = _character(6, ("Assassin Dedication", 2))
    character["feats"].append(["Surprise Attack", None, "Awarded Feat", 6, "Granted Feat"])
    assert _counts(character) == {"Assassin Dedication": (0, 1)}


def test_a_dedication_stays_while_a_feat_leads_back_to_it(conn):
    picks = {2: "fighter-dedication", 4: "basic-maneuver", 6: "advanced-maneuver"}
    document = {
        "schemaVersion": 1,
        "identity": {"name": "Test", "currentLevel": 6},
        "build": {"ancestry": "human", "background": "field-medic", "class": "ranger", "keyAttribute": "str"},
        "plan": [
            {"level": at, "choices": [{"slot": "classFeat", "pick": pick}]} for at, pick in picks.items()
        ],
    }
    refused = retrain_choice(document, 2, "classFeat", "fighter-dedication", "quick-draw")
    assert any("the character has Basic Maneuver, Advanced Maneuver" in p for p in refused["problems"])
