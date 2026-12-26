"""`build_retrain_choice`: one earlier pick swapped for another.

Rules from Player Core pg. 440 (Retraining) and pg. 215 (dedication feats).
"""

from __future__ import annotations

import copy

import pytest

from pf2e_mcp.server import character
from pf2e_mcp.server.retraining import _text_limits, retrain_choice

pytestmark = pytest.mark.usefixtures("conn")


@pytest.fixture
def fighter() -> dict:
    """A 4th-level fighter planned to 7th: Athletics is raised at 3rd and 7th,
    and a 4th-level skill feat needs the first of those."""
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": 4},
        "build": {
            "ancestry": "orc",
            "heritage": "hold-scarred-orc",
            "background": "field-medic",
            "class": "fighter",
            "keyAttribute": "str",
        },
        "plan": [
            {
                "level": 1,
                "choices": [
                    {"slot": "ancestryFeat", "pick": "tusks-orc"},
                    {"slot": "classFeat", "pick": "vicious-swing"},
                    {"slot": "skillTraining", "pick": ["athletics", "acrobatics", "intimidation"]},
                ],
            },
            {
                "level": 2,
                "choices": [
                    {"slot": "classFeat", "pick": "medic-dedication"},
                    {"slot": "skillFeat", "pick": "titan-wrestler", "note": "For the giants."},
                ],
            },
            {
                "level": 3,
                "choices": [
                    {"slot": "generalFeat", "pick": "toughness"},
                    {"slot": "skillIncrease", "pick": "athletics"},
                ],
            },
            {
                "level": 4,
                "choices": [
                    {"slot": "classFeat", "pick": "doctors-visitation"},
                    {"slot": "skillFeat", "pick": "powerful-leap", "dependsOn": ["titan-wrestler"]},
                ],
            },
            {"level": 5, "choices": [{"slot": "skillIncrease", "pick": "medicine"}]},
            {"level": 6},
            {
                "level": 7,
                "choices": [
                    {"slot": "skillIncrease", "pick": "athletics"},
                    {"slot": "generalFeat", "pick": "wall-jump"},
                ],
            },
        ],
    }


def _choices(document: dict, level: int, slot: str) -> list[dict]:
    entry = next(e for e in document["plan"] if e["level"] == level)
    return [c for c in entry["choices"] if c["slot"] == slot]


def test_a_legal_feat_swap_keeps_the_history(fighter):
    untouched = copy.deepcopy(fighter)
    result = retrain_choice(fighter, 2, "skillFeat", "titan-wrestler", "cat-fall", note="Fell off one.")
    assert result["legal"], result["problems"]
    assert result["breaks"] == []
    assert result["downtime"]["days"] == 7
    assert fighter == untouched, "the caller's document must not be modified"
    assert _choices(result["character"], 2, "skillFeat") == [
        {
            "slot": "skillFeat",
            "pick": "cat-fall",
            "note": "Fell off one.",
            "alternatives": [{"pick": "titan-wrestler", "note": "For the giants."}],
            "status": "retrained",
        }
    ]
    # The 4th-level feat was recorded as depending on the one given up.
    assert any("titan-wrestler" in w["message"] for w in result["warnings"])


def test_a_feat_above_the_original_level_is_refused(fighter):
    result = retrain_choice(fighter, 2, "skillFeat", "titan-wrestler", "wall-jump")
    assert not result["legal"]
    assert any("level 7 feat" in p for p in result["problems"])
    assert "character" not in result


def test_prerequisites_are_judged_at_the_original_level(fighter):
    """Expert in Athletics comes at 3rd: too late for a 2nd-level pick, though
    the character has it now."""
    refused = retrain_choice(fighter, 2, "skillFeat", "titan-wrestler", "powerful-leap")
    assert any("expert in Athletics" in p for p in refused["problems"])
    # Nor may the feat being given up serve as the new one's prerequisite.
    fighter["plan"][1]["choices"][0]["pick"] = "sudden-charge"
    refused = retrain_choice(fighter, 4, "classFeat", "doctors-visitation", "doctors-visitation", parameter="x")
    assert any("Medic Dedication" in p for p in refused["problems"])


@pytest.mark.parametrize(
    ("level", "slot", "old", "new"),
    [
        (2, "skillFeat", "titan-wrestler", "sudden-charge"),
        (3, "generalFeat", "toughness", "sudden-charge"),
        (1, "classFeat", "vicious-swing", "cat-fall"),
        (4, "classFeat", "doctors-visitation", "brutal-beating"),
    ],
)
def test_a_feat_is_replaced_by_one_of_the_same_type(fighter, level, slot, old, new):
    result = retrain_choice(fighter, level, slot, old, new)
    assert any("same type" in p for p in result["problems"])


def test_a_feat_already_held_is_refused(fighter):
    result = retrain_choice(fighter, 2, "skillFeat", "titan-wrestler", "battle-medicine")
    assert any("already has Battle Medicine" in p for p in result["problems"]), "granted by the background"


def test_a_dedication_stays_while_its_archetype_feats_do(fighter):
    refused = retrain_choice(fighter, 2, "classFeat", "medic-dedication", "sudden-charge")
    assert any("Doctor's Visitation" in p for p in refused["problems"])

    first = retrain_choice(fighter, 4, "classFeat", "doctors-visitation", "reactive-shield")
    assert first["legal"], first["problems"]
    second = retrain_choice(first["character"], 2, "classFeat", "medic-dedication", "sudden-charge")
    assert second["legal"], second["problems"]


def test_a_feats_own_text_can_forbid_or_condition_retraining(fighter):
    into = retrain_choice(fighter, 1, "ancestryFeat", "tusks-orc", "orc-sight")
    assert any("can't retrain" in p and p.startswith("Orc Sight") for p in into["problems"])
    out_of = retrain_choice(fighter, 1, "ancestryFeat", "tusks-orc", "orc-ferocity")
    assert out_of["legal"], out_of["problems"]
    assert any("drastic measures" in c for c in out_of["confirm"])


def test_text_limits_wordings():
    barred = [
        "<p><strong>Special</strong> You can take this feat only at 1st level, and you can't retrain into or out of this feat.</p>",
        "You can take this feat only at 1st level, and you can’t retrain out of or into this feat.",
        "You can't retrain out of this feat or into this feat.",
    ]
    for text in barred:
        assert _text_limits(text, "into")[0] and _text_limits(text, "out of")[0]
    only_out = "You can select this feat anytime, but you can't retrain out of it."
    assert _text_limits(only_out, "out of")[0] and not _text_limits(only_out, "into")[0]
    bound = "You can't retrain out of this feat unless you are able to terminate the agreement."
    assert _text_limits(bound, "out of") == ([], [bound])
    assert _text_limits("You typically can't retrain out of these feats.", "out of") == ([], [])


def test_moving_an_increase_reports_the_later_feats_it_breaks(fighter):
    """Athletics reaches expert only at 7th, so the 4th-level feat is unusable
    until then and the 7th-level one from then on."""
    result = retrain_choice(fighter, 3, "skillIncrease", "athletics", "acrobatics")
    assert result["legal"], result["problems"]
    found = {b["message"].split("'")[1]: (b["from_level"], b["through_level"]) for b in result["breaks"]}
    assert found == {"Powerful Leap": (4, 6), "Wall Jump": (7, 7)}


def test_an_increase_cannot_buy_a_higher_rank_than_it_gives_up(fighter):
    """Expert Athletics can't be traded for master Medicine, even at a level
    where master is allowed."""
    fighter["identity"]["currentLevel"] = 7
    fighter["plan"][6]["choices"][0]["pick"] = "medicine"
    result = retrain_choice(fighter, 3, "skillIncrease", "athletics", "medicine")
    assert any("rank given up" in p for p in result["problems"])


def test_an_increase_past_the_level_cap_is_refused_or_reported(fighter):
    """Acrobatics at 3rd and at 5th is master at 5th: refused once 5th has been
    reached, and a broken plan before that."""
    _choices(fighter, 5, "skillIncrease")[0]["pick"] = "acrobatics"
    planned = retrain_choice(fighter, 3, "skillIncrease", "athletics", "acrobatics")
    assert planned["legal"], planned["problems"]
    assert any("master at level 5" in b["message"] for b in planned["breaks"])

    fighter["identity"]["currentLevel"] = 5
    reached = retrain_choice(fighter, 3, "skillIncrease", "athletics", "acrobatics")
    assert any("master at level 5" in p for p in reached["problems"])


def test_one_of_several_trained_skills(fighter):
    result = retrain_choice(fighter, 1, "skillTraining", "acrobatics", "stealth")
    assert result["legal"], result["problems"]
    (choice,) = _choices(result["character"], 1, "skillTraining")
    assert choice["pick"] == ["athletics", "stealth", "intimidation"]
    # Field Medic already trains Medicine.
    refused = retrain_choice(fighter, 1, "skillTraining", "acrobatics", "medicine")
    assert any("already trained" in p for p in refused["problems"])


def test_a_planned_level_is_a_change_of_plan_not_retraining(fighter):
    result = retrain_choice(fighter, 7, "generalFeat", "wall-jump", "fleet")
    assert result["legal"], result["problems"]
    assert result["downtime"] is None
    (choice,) = _choices(result["character"], 7, "generalFeat")
    assert "status" not in choice


def test_a_pick_the_plan_does_not_have(fighter):
    with pytest.raises(ValueError, match="titan-wrestler"):
        retrain_choice(fighter, 2, "skillFeat", "cat-fall", "quick-jump")
    with pytest.raises(ValueError, match="No feat with slug"):
        retrain_choice(fighter, 2, "skillFeat", "titan-wrestler", "no-such-feat")


def test_saving_through_a_link_changes_the_file_it_leads_to(fighter, tmp_path):
    path = character.save(tmp_path / f"subject{character.SUFFIX}", fighter)
    link = tmp_path / f"link{character.SUFFIX}"
    link.symlink_to(path)
    result = retrain_choice(str(link), 2, "skillFeat", "titan-wrestler", "cat-fall", output_path=str(link))
    assert result["saved_to"] == str(link) and link.is_symlink()
    assert _choices(character.to_plain(character.load(path)), 2, "skillFeat")[0]["pick"] == "cat-fall"


def test_writes_only_where_asked(fighter, tmp_path):
    path = tmp_path / f"subject{character.SUFFIX}"
    path.write_text("# my own comment\n" + character.dumps(fighter), encoding="utf-8")
    original = path.read_text(encoding="utf-8")
    swap = (2, "skillFeat", "titan-wrestler", "cat-fall")

    retrain_choice(str(path), *swap)
    refused = retrain_choice(str(path), 2, "skillFeat", "titan-wrestler", "wall-jump", output_path=str(path))
    assert not refused["legal"]
    assert path.read_text(encoding="utf-8") == original

    with pytest.raises(ValueError, match="not overwriting"):
        retrain_choice(fighter, *swap, output_path=str(path))

    result = retrain_choice(str(path), *swap, output_path=str(path))
    assert result["saved_to"] == str(path) and "character" not in result
    assert path.read_text(encoding="utf-8").startswith("# my own comment\n")
    saved = character.to_plain(character.load(path))
    assert _choices(saved, 2, "skillFeat")[0]["pick"] == "cat-fall"
    assert character.validate_document(saved)["valid"]
