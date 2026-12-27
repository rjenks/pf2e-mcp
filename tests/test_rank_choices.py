"""Ranks that a class feature or feat has the player choose (#139): the saves of
a monk's three Paths to Perfection, Canny Acumen and Perfection's Path."""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import build_tools, character_import, character_replay, passive_traits, rank_rules

SAVES = ("fortitude", "reflex", "will")
FIRST, SECOND, THIRD = "path-to-perfection", "second-path-to-perfection", "third-path-to-perfection"
LEVELS = {FIRST: 7, SECOND: 11, THIRD: 15}


def _document(level: int, *picks: tuple, cls: str = "monk", overrides: dict | None = None) -> dict:
    """`picks` are (level, slot, slug, the choice made in it)."""
    plan = {n: {"level": n, "choices": []} for n in range(1, level + 1)}
    for at, slot, pick, *parameter in picks:
        plan[at]["choices"].append({"slot": slot, "pick": pick, **({"parameter": parameter[0]} if parameter else {})})
    stated = {
        key: {"rank": rank, "source": "test"} for key, rank in (overrides or {}).items()
    }
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": level},
        "build": {"ancestry": "human", "heritage": "versatile-human", "background": "acolyte", "class": cls},
        "plan": list(plan.values()),
        **({"proficiencyOverrides": stated} if stated else {}),
    }


def _paths(*saves: str | None) -> list[tuple]:
    return [(LEVELS[path], "other", path, save) for path, save in zip(LEVELS, saves) if save]


def _saves(state: dict) -> tuple[int, ...]:
    return tuple(state["proficiencies"][save] for save in SAVES)


def _open(state: dict) -> list[str]:
    return [pick["pick"] for pick in state["_derivation"]["open_rank_picks"]]


def _warnings(character: dict) -> list[str]:
    return [w for w in build_tools.validate_build(character)["warnings"] if "Perfection" in w or "Canny" in w]


def test_every_choice_of_a_rank_is_known(conn):
    """Those `rank_rules` has the player make. Fails on a new entry whose choice
    raises a save, Perception or a whole category of weapons or armor."""
    by_player, unread = set(), set()
    for row in conn.execute("SELECT slug, pack, raw_json FROM entries WHERE raw_json LIKE '%ChoiceSet%'"):
        if row["pack"] not in ("ancestry-features", "backgrounds", "class-features", "feats", "heritages"):
            continue
        entry = {"slug": row["slug"], "system": json.loads(row["raw_json"])["system"]}
        if rank_rules.choice_by_player(entry):
            by_player.add(entry["slug"])
            continue
        if rank_rules.choice_by_rank(entry):
            continue
        rules = entry["system"].get("rules") or []
        told_by = [f"{r['rollOption']}:" for r in rules if r.get("key") == "ChoiceSet" and r.get("rollOption")]
        for rule in rules:
            path = str(rule.get("path"))
            if rule.get("key") == "ActiveEffectLike" and re.match(
                r"system\.(saves|perception|proficiencies\.(attacks|defenses)\.(?!weapon-))", path
            ) and ("rulesSelections" in path or any(o in json.dumps(rule.get("predicate")) for o in told_by)):
                unread.add(entry["slug"])
    assert by_player == {FIRST, SECOND, THIRD, "canny-acumen", "perfections-path"}
    # The Beginner Box's heritage, one of whose options is Hit Points: `entry_choices`.
    assert unread <= {"warden-human-bb"}


def test_the_saves_a_monk_chooses(conn):
    """"Choose your Fortitude, Reflex, or Will saving throw. Your proficiency
    rank for the chosen saving throw increases to master", then "a different
    saving throw", then to legendary "one of the saving throws you selected"
    (Player Core 2, Classes.aspx?ID=60)."""
    document = _document(15, *_paths("Fortitude", "WILL", "fortitude"))
    for level, expected in {6: (4, 4, 4), 7: (6, 4, 4), 11: (6, 4, 6), 15: (8, 4, 6)}.items():
        state = character_replay.at_level(document, level, conn)
        assert _saves(state) == expected, level
        assert not _open(state) and not state["_derivation"]["rank_pick_notes"]
    assert not [f for f in state["feats"] if "Perfection" in f[0]]
    assert not _warnings(document)


@pytest.mark.parametrize("picks, saves, still_open", [
    ((None, None, None), (4, 4, 4), [FIRST, SECOND, THIRD]),
    # The second has to differ, and what was meant by it is anyone's guess.
    (("will", "will", "reflex"), (4, 8, 6), [SECOND]),
    (("will", "reflex", "fortitude"), (4, 6, 6), [THIRD]),
    (("dexterity", "reflex", "reflex"), (4, 8, 4), [FIRST]),
    # One of the first two must have been this one, so the rank is right.
    ((None, None, "fortitude"), (8, 4, 4), [FIRST, SECOND]),
])
def test_a_choice_that_is_missing_or_not_allowed_is_reported(conn, picks, saves, still_open):
    document = _document(15, *_paths(*picks))
    state = character_replay.at_level(document, 15, conn)
    assert _saves(state) == saves
    assert _open(state) == still_open
    warnings = _warnings(document)
    assert len(warnings) == len(still_open)
    for path, warning in zip(still_open, warnings):
        assert repr(path) in warning and "`parameter`" in warning and warning in state["_derivation"]["notes"]


def test_what_a_level_leaves_open(conn):
    def at(level: int, character: dict) -> list[tuple]:
        found = build_tools.get_level_up_choices(character, level)["unlocks"]["open_rank_picks"]
        return [(pick["pick"], pick["options"]) for pick in found]

    document = _document(15, *_paths("fortitude", "will"))
    assert at(7, document) == at(8, document) == []
    assert at(15, document) == [(THIRD, ["fortitude", "will"])]
    assert at(11, _document(10, *_paths("fortitude"))) == [(SECOND, ["reflex", "will"])]
    assert at(7, {"class": "Monk", "level": 6}) == [(FIRST, list(SAVES))]
    # The weapon group of a fighter is recorded the same way.
    assert at(5, _document(5, cls="fighter")) == [("fighter-weapon-mastery", None)]
    assert at(5, _document(5, (5, "other", "fighter-weapon-mastery", "sword"), cls="fighter")) == []


def test_overrides_from_before_stay_right(conn):
    stated = {"fortitude": "legendary", "will": "master"}
    old = _document(15, overrides=stated)
    state = character_replay.at_level(old, 15, conn)
    assert _saves(state) == (8, 4, 6)
    assert not _open(state) and not _warnings(old)
    assert any("proficiencyOverrides has the ranks" in note for note in state["_derivation"]["notes"])
    both = character_replay.at_level(_document(15, *_paths("will", "fortitude", "fortitude"), overrides=stated), 15, conn)
    assert _saves(both) == (8, 4, 6)
    assert both["_derivation"]["redundant_overrides"] == ["fortitude", "will"]
    # Someone who casts spells has a rank for that besides.
    dedicated = _document(15, (2, "classFeat", "wizard-dedication"), overrides=stated)
    assert not _open(character_replay.at_level(dedicated, 15, conn))
    # One that raises something else, or too little, covers nothing.
    for other in ({"perception": "master"}, {"fortitude": "legendary"}):
        assert len(_open(character_replay.at_level(_document(15, overrides=other), 15, conn))) == 3


@pytest.mark.parametrize("level, recorded, still_open", [
    (7, {FIRST: "fortitude"}, 0),
    (11, {}, 2),  # which of the two came first
    (15, {THIRD: "fortitude"}, 2),
])
def test_an_export_settles_what_its_ranks_allow(conn, level, recorded, still_open):
    document = _document(level, *[p for p in _paths("fortitude", "will", "fortitude") if p[0] <= level])
    export = character_import.to_pathbuilder(document, level, conn)
    assert not _warnings(export["build"])
    back = character_import.from_pathbuilder(export, conn)
    assert {
        c["pick"]: c["parameter"] for e in back["plan"] for c in e.get("choices", []) if c["slot"] == "other"
    } == recorded
    assert len(back["_import"].get("open_rank_picks", [])) == still_open
    assert _saves(character_replay.at_level(back, level, conn)) == _saves(export["build"])
    assert not _warnings(back)
    # One whose saves were never raised is told so.
    export["build"]["proficiencies"] |= dict.fromkeys(SAVES, 4)
    assert len(_warnings(export["build"])) == 1


def test_the_feats_with_such_a_choice(conn):
    """Perfection's Path asks for a save "in which you are an expert"."""
    canny = (3, "generalFeat", "canny-acumen")
    state = character_replay.at_level(_document(3, canny), 3, conn)
    assert _open(state) == ["canny-acumen"] and _warnings(_document(3, canny))
    document = _document(17, (*canny, "Will"), (12, "classFeat", "perfections-path", "will"), cls="wizard")
    assert [character_replay.at_level(document, n, conn)["proficiencies"]["will"] for n in (11, 12)] == [4, 6]
    reflex = _document(12, (12, "classFeat", "perfections-path", "fortitude"), cls="barbarian")
    state = character_replay.at_level(reflex, 12, conn)
    assert _open(state) == ["perfections-path"]  # a barbarian is a master of it already
