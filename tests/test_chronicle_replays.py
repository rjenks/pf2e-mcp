"""One Chronicle per adventure for each character.

Guide to Organized Play 8.01, "Replaying Adventures": all adventures can be
replayed as often as the player likes, but "each character can only earn one
copy of a Chronicle for any single adventure".
"""

from __future__ import annotations

import pytest

from pf2e_mcp.server import chronicle


def _found(conn, *entries: dict) -> list[tuple[str, int]]:
    """The findings on a log of these chronicles, each for 4 XP and 10 gp
    unless it says otherwise."""
    log = {"schemaVersion": chronicle.SCHEMA_VERSION, "character": "Test Subject", "chronicles": []}
    xp, gold = 0, 15
    for entry in entries:
        given = {"earned": True, **entry}
        gained = (4, 10) if given.pop("earned") else (0, 0)
        log["chronicles"].append({
            "characterLevel": 1,
            "xp": {"start": xp, "gained": gained[0], "end": xp + gained[0]},
            "currency": {"start": gold, "gained": gained[1], "end": gold + gained[1]},
            **given,
        })
        xp, gold = xp + gained[0], gold + gained[1]
    issues = chronicle.validate_chronicle_log(log, conn)["issues"]
    return [(i["level"], i["chronicle"]) for i in issues if i["code"] == "duplicate_adventure"]


# 1-01 is Repeatable, 1-02 is not.
@pytest.mark.parametrize("adventure", ["1-01", "1-02", "Q2-26", "B1"])
@pytest.mark.parametrize("more", [
    {}, {"replay": True}, {"playedAs": "gm"}, {"date": "2024-05-01"}, {"date": "2026-08-15", "replay": True},
])
def test_a_second_chronicle_for_an_adventure_is_an_error(conn, adventure, more):
    assert _found(conn, {"adventure": adventure}, {"adventure": adventure, **more}) == [("error", 1)]


def test_a_replay_of_another_characters_adventure_is_fine(conn):
    assert _found(conn, {"adventure": "1-01", "replay": True}, {"adventure": "1-02", "replay": True}) == []


def test_playing_again_for_no_credit_is_no_second_chronicle(conn):
    assert _found(conn, {"adventure": "1-02"}, {"adventure": "1-02", "earned": False}) == []


def test_a_long_adventure_may_be_applied_in_parts(conn):
    """12 XP is applied 4 XP at a time; the index has no such adventure."""
    part = {"adventure": "Some Adventure Path volume"}
    assert _found(conn, part, part, part) == [("warning", 1), ("warning", 2)]
