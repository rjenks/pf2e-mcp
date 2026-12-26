"""Legacy feats whose whole benefit the Remaster moved into their prerequisite (#68)."""

from __future__ import annotations

import sqlite3

import pytest

from pf2e_mcp.server import absorbed_feats, build_tools, rules_tools
from pf2e_mcp.server.absorbed_feats import ABSORBED
from pf2e_mcp.server.feat_skill_grants import clean


def _ranger(*feats: tuple[str, int]) -> dict:
    return {
        "name": "Test",
        "class": "Ranger",
        "level": 20,
        "abilities": {"str": 18, "dex": 16, "con": 14, "int": 10, "wis": 14, "cha": 10},
        "proficiencies": {},
        "feats": [[name, None, "Class Feat", at] for name, at in feats],
    }


@pytest.mark.parametrize("name", ABSORBED)
def test_both_texts_still_say_what_the_entry_quotes(conn, name):
    """When this fails the data has changed. Read both feats again, then correct
    the quotes, or remove the entry if the feat now does something of its own
    or has a Remaster printing."""
    entry = ABSORBED[name]
    legacy = conn.execute("SELECT * FROM entries WHERE pack = 'feats' AND name = ?", (name,)).fetchall()
    assert [row["is_remaster"] for row in legacy] == [0]
    assert entry.feat_text in clean(legacy[0]["description"])
    reprint = conn.execute(
        "SELECT * FROM entries WHERE pack = 'feats' AND name = ?", (entry.prerequisite,)
    ).fetchall()
    assert [row["is_remaster"] for row in reprint] == [1]
    assert entry.prerequisite_text in clean(reprint[0]["description"])
    needs = conn.execute("SELECT raw_text FROM prerequisites WHERE entry_id = ?", (legacy[0]["id"],))
    assert [row["raw_text"] for row in needs] == [entry.prerequisite]


def test_validate_build_warns_once_about_the_feat_and_not_its_prerequisite(conn):
    with_both = build_tools.validate_build(_ranger(("Impossible Flurry", 18), ("Accurate Flurry", 20)))
    notes = [w for w in with_both["warnings"] if "adds nothing" in w]
    assert len(notes) == 1
    assert "'Accurate Flurry'" in notes[0] and "Impossible Flurry" in notes[0]
    assert not any("Accurate Flurry" in e for e in with_both["errors"])
    without = build_tools.validate_build(_ranger(("Impossible Flurry", 18)))
    assert not any("adds nothing" in w for w in without["warnings"])


def test_the_browse_marks_only_that_feat(conn):
    found = build_tools.list_available_feats(
        _ranger(("Impossible Flurry", 18)), "class", include_legacy=True
    )
    marked = [e["name"] for e in found["available"] + found["unconfirmed"] if "adds_nothing" in e]
    assert marked == ["Accurate Flurry"]


def test_entry_and_prerequisite_check_carry_the_note(conn):
    entry = rules_tools.rules_get_entry(name="Accurate Flurry")
    assert "Impossible Flurry" in entry["adds_nothing"]
    checked = build_tools.check_prerequisite(_ranger(("Impossible Flurry", 18)), entry["id"])
    assert checked["adds_nothing"] == entry["adds_nothing"]
    assert "adds_nothing" not in rules_tools.rules_get_entry(name="Impossible Flurry")


def _database(conflux_focus: tuple[str, int]) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE entries (pack, name, description, is_remaster)")
    db.executemany(
        "INSERT INTO entries VALUES ('feats', ?, ?, ?)",
        [
            ("Conflux Wellspring", ABSORBED["Conflux Wellspring"].feat_text, 0),
            ("Conflux Focus", *conflux_focus),
        ],
    )
    return db


def test_no_note_where_the_prerequisite_has_its_old_wording():
    """The legacy Conflux Focus (Secrets of Magic p. 48) recovers 2 points."""
    old = "you recover 2 Focus Points when you Refocus instead of 1."
    assert absorbed_feats.note(_database((old, 0)), "Conflux Wellspring") is None
    new = ABSORBED["Conflux Wellspring"].prerequisite_text
    assert absorbed_feats.note(_database((new, 1)), "conflux wellspring")
