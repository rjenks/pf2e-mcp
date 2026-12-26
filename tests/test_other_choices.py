"""Plan choices that used to be dropped (#134): feats recorded as `other`, with
all they grant, and `spell` picks."""

from __future__ import annotations

import pytest

from pf2e_mcp.server import build_tools, character, character_import, character_replay


def _document(cls: str, level: int = 1, choices: tuple = (), spellcasting: dict | None = None, **build) -> dict:
    """`choices` are (level, slot, slug) and perhaps the choice made in it."""
    plan = {n: {"level": n, "choices": []} for n in range(1, level + 1)}
    for at, slot, pick, *parameter in choices:
        plan[at]["choices"].append({"slot": slot, "pick": pick, **({"parameter": parameter[0]} if parameter else {})})
    plan[1]["attributeBoosts"] = {"background": ["int", "cha"], "free": ["int", "dex", "con", "cha"]}
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": level},
        "build": {
            "ancestry": "human", "heritage": "versatile-human", "background": "acolyte", "class": cls, **build
        },
        "plan": list(plan.values()),
        **({"spellcasting": spellcasting} if spellcasting else {}),
    }


def _rows(state: dict, name: str) -> list[tuple]:
    return [(f[2], f[3], f[4]) for f in state["feats"] if f[0].partition(" (")[0] == name]


_WITCH = {"entries": [{
    "name": "Witch Dedication", "tradition": "occult", "type": "prepared", "spells": {"0": ["figment"]}
}]}


@pytest.fixture
def replay(conn):
    return lambda document, level=None: character_replay.at_level(document, level, conn)


# ------------------------------------------------------------------ feats

@pytest.mark.parametrize("spellcasting", [None, _WITCH])
def test_a_dedication_that_spends_no_slot(replay, conn, spellcasting):
    """The one an Eldritch Trickster gains at 1st level, as reported."""
    document = _document(
        "rogue", 1, ((1, "other", "witch-dedication"), (1, "skillTraining", "occultism")), spellcasting,
        keyAttribute="int", subclasses={"rogue-racket": "eldritch-trickster"},
    )
    document["plan"][0]["choices"][1]["grantedBy"] = "witch-dedication"
    state = replay(document)
    assert _rows(state, "Witch Dedication") == [("Awarded Feat", 1, "Other")]
    assert _rows(state, "Familiar") == [("Awarded Feat", 1, "Granted Feat")]
    assert state["proficiencies"]["occultism"] == 2
    if spellcasting:
        # Int +2: trained 3, and 10 more for the DC.
        assert [c["proficiency"] for c in state["spellCasters"]] == [2]
        derived = build_tools.calculate_derived_stats(document)
        assert derived["spellcasting"] == {"occult": {"ability": "int", "attack": 5, "dc": 15}}
    issues = character.validate_document(document, conn)["issues"]
    assert not [i for i in issues if i["code"] in ("stale_skill_grant", "skill_grant_before_source")]
    # And back from an export, which lists it as an awarded feat.
    again = character_import.from_pathbuilder(character_import.to_pathbuilder(document, 1, conn), conn)
    assert [c["pick"] for c in again["plan"][0]["choices"] if c["slot"] == "other"] == ["witch-dedication"]
    assert [f[0] for f in replay(again)["feats"]] == [f[0] for f in state["feats"]]


def test_a_dedication_from_a_slot_casts_too(replay):
    state = replay(_document("fighter", 2, ((2, "classFeat", "witch-dedication"),), _WITCH))
    assert [c["proficiency"] for c in state["spellCasters"]] == [2]


def test_the_feat_comes_at_its_own_level_and_with_its_proficiency(replay):
    document = _document("wizard", 3, ((3, "other", "rogue-dedication"),))
    assert replay(document, 2)["proficiencies"]["light"] == 0
    state = replay(document, 3)
    assert state["proficiencies"]["light"] == 2
    assert _rows(state, "Rogue Dedication") == [("Awarded Feat", 3, "Other")]


def test_a_feat_given_as_well_is_held_once(replay):
    """A cloistered cleric's Domain Initiate, a background's skill feat and one
    picked in a slot, each recorded as `other` too."""
    cleric = {"deity": "desna", "subclasses": {"cleric-doctrine": "cloistered-cleric"}}
    # A guardian has Diehard at 3rd level.
    for recorded, gained in ((4, 3), (3, 3), (2, 2)):
        state = replay(_document("guardian", 4, ((recorded, "other", "diehard"),)))
        assert [level for _, level, _ in _rows(state, "Diehard")] == [gained]
    state = replay(_document("cleric", 1, ((1, "other", "domain-initiate", "luck"),), **cleric))
    assert [f[0] for f in state["feats"] if f[0].startswith("Domain Initiate")] == ["Domain Initiate (luck)"]
    state = replay(_document("cleric", 1, ((1, "other", "student-of-the-canon"),), **cleric))
    assert len(_rows(state, "Student of the Canon")) == 1
    state = replay(_document("fighter", 1, ((1, "generalFeat", "toughness"), (1, "other", "toughness"))))
    assert _rows(state, "Toughness") == [("General Feat", 1, "General Feat 1")]


def test_anything_else_recorded_as_other_changes_nothing(replay):
    plain, noted = replay(_document("fighter")), replay(_document("fighter", 1, ((1, "other", "a-house-rule"),)))
    assert noted["feats"] == plain["feats"]
    assert noted["proficiencies"] == plain["proficiencies"]


def test_a_feat_a_gm_awards_is_imported_as_other(replay, conn):
    export = character_import.to_pathbuilder(_document("fighter", 3), 3, conn)
    export["build"]["feats"].append(["Assurance", "Athletics", "Awarded Feat", 3])
    document = character_import.from_pathbuilder(export, conn)
    (choice,) = [c for e in document["plan"] for c in e.get("choices") or [] if c["slot"] == "other"]
    assert (choice["pick"], choice["parameter"]) == ("assurance", "Athletics")
    assert _rows(replay(document), "Assurance") == [("Awarded Feat", 3, "Other")]


# ------------------------------------------------------------------ spells

def _unplaced(document: dict, conn) -> list[str]:
    issues = character.validate_document(document, conn)["issues"]
    return [i["path"] for i in issues if i["code"] == "spell_not_in_entry"]


def test_a_spell_pick_that_no_entry_has_is_reported(replay, conn):
    document = _document("cleric", 1, ((1, "spell", ["divine-lance", "shield"]),))
    assert _unplaced(document, conn) == ["/plan/0/choices/0/pick"] * 2
    assert any("Divine Lance, Shield" in note for note in replay(document)["_derivation"]["notes"])
    document["spellcasting"] = {"entries": [{
        "name": "Cleric", "tradition": "divine", "type": "prepared", "spells": {"0": ["divine-lance", "shield"]}
    }]}
    assert _unplaced(document, conn) == []
    # A wizard doesn't prepare all of a spellbook.
    document["plan"][0]["choices"][0]["pick"].append("light")
    assert _unplaced(document, conn) == []
    assert not any("Divine Lance" in note for note in replay(document)["_derivation"]["notes"])


def test_an_empty_repertoire_is_filled_from_the_spell_picks(replay, conn):
    entry = {"name": "Bard", "tradition": "occult", "type": "spontaneous"}
    picks = ((1, "spell", ["figment", "soothe"]), (3, "spell", "invisibility"))
    document = _document("bard", 3, picks, {"entries": [entry]})
    assert _unplaced(document, conn) == []

    def known(level: int) -> dict:
        (caster,) = replay(document, level)["spellCasters"]
        return {row["spellLevel"]: row["list"] for row in caster["spells"]}

    assert known(1) == {0: ["Figment"], 1: ["Soothe"]}
    assert known(3) == {0: ["Figment"], 1: ["Soothe"], 2: ["Invisibility"]}
    # One that lists spells is what the character knows now.
    document["spellcasting"]["entries"] = [{**entry, "spells": {"0": ["figment"], "1": ["soothe"]}}]
    assert _unplaced(document, conn) == ["/plan/2/choices/0/pick"]
    assert 2 not in known(3)
