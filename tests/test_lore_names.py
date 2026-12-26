"""A Lore matches however it is spelled, including upstream's misspelling (#15).

The database mirrors upstream verbatim, "Gladatorial Lore" and all, so the
names are corrected where they are read. A character may record either form.
"""

from __future__ import annotations

import html
import json
import re

import pytest

from pf2e_mcp.server import build_tools, character_import, character_replay, sheet
from pf2e_mcp.server import pf2e_math as m

SPELLINGS = [
    "Gladiatorial", "Gladatorial", "Gladiatorial Lore", "Gladatorial Lore",
    "GladatorialLore ", "Lore: Gladiatorial",
]
BACKGROUNDS = ["Gladiator", "Ruby Phoenix Enthusiast"]


@pytest.mark.parametrize("name", SPELLINGS)
def test_every_spelling_is_one_topic(name):
    assert m.lore_topic(name) == "gladiatorial"


@pytest.mark.parametrize("name", ["Warfare", "Hero-God Lore", "Gladiatorial Lore", ""])
def test_other_names_are_left_alone(name):
    assert m.correct_lore_spelling(name) == name


@pytest.mark.parametrize("name", SPELLINGS)
def test_a_prerequisite_finds_either_spelling(name):
    character = {"lores": [[name, 4]]}
    assert m.skill_rank_value(character, "Gladiatorial Lore") == 4
    assert m.skill_rank_value(character, "gladatorial lore") == 4


@pytest.mark.parametrize("background", BACKGROUNDS)
@pytest.mark.parametrize("name", SPELLINGS)
def test_validation_accepts_either_spelling(conn, background, name):
    character = {
        "class": "Fighter", "background": background, "level": 1,
        "proficiencies": {"performance": 2, "athletics": 2}, "lores": [[name, 2]],
    }
    warnings = build_tools._validate_fixed_trained_skills(character)
    assert not [w for w in warnings if "Lore" in w]


def test_a_missing_lore_is_still_reported_with_the_printed_spelling(conn):
    character = {
        "class": "Fighter", "background": "Gladiator", "level": 1,
        "proficiencies": {"performance": 2}, "lores": [["Warfare", 2]],
    }
    warnings = build_tools._validate_fixed_trained_skills(character)
    assert any("'Gladiatorial Lore'" in w for w in warnings)


def test_list_backgrounds_gives_the_printed_spelling(conn):
    row = next(r for r in build_tools.list_backgrounds("Gladiator") if r["name"] == "Gladiator")
    assert row["trained_skills"]["lore"] == ["Gladiatorial Lore"]


def _document(choices: list[dict]) -> dict:
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": 3},
        "build": {"ancestry": "human", "background": "gladiator", "class": "fighter"},
        "plan": [{"level": 1}, {"level": 3, "choices": choices}],
    }


@pytest.mark.parametrize("pick", ["gladiatorial", "gladatorial"])
def test_replay_raises_the_granted_lore_under_either_spelling(conn, pick):
    document = _document([{"slot": "skillIncrease", "pick": pick}])
    assert character_replay.at_level(document, 3, conn)["lores"] == [["Gladiatorial", 4]]


@pytest.mark.parametrize("name", SPELLINGS)
def test_import_does_not_grant_the_background_lore_again(conn, name):
    document = _document([])
    character_import._recover_lores(document, {"lores": [[name, 2]]}, conn)
    assert document == _document([])


@pytest.mark.parametrize("name", SPELLINGS)
def test_the_sheet_prints_the_right_spelling(conn, name):
    character = {
        "class": "Fighter", "background": "Gladiator", "level": 10, "lores": [[name, 2]],
        "feats": [["Assurance", name.strip(), "Skill Feat", 2]],
    }
    rows = sheet._skill_rows(character, {k: 10 for k in m.ABILITY_KEYS.values()}, 10, {"skills": dict.fromkeys(m.KNOWN_SKILLS, 0)})
    row = next(r for r in rows if r["name"] == "Gladiatorial Lore")
    assert row["assurance"] == 22
    assert "gladiatorial lore" in sheet._permanent_lores(character, conn)
    named, _ = sheet._level1_skill_training(character, safe=False)
    assert "Gladiatorial Lore" in named
    for token in ("{lore:gladiatorial}", "{lore:gladatorial}"):
        assert sheet._interpolate_quickref(token, {"skills": rows}) == f"+{row['total']}"


def test_every_background_lore_is_spelled_as_its_description_spells_it(conn):
    """Audits `LORE_MISSPELLINGS`: a new upstream misspelling fails here."""
    rows = conn.execute(
        "SELECT b.background_slug AS slug, b.trained_skills, e.description FROM background_boosts b "
        "JOIN entries e ON e.slug = b.background_slug AND e.pack = 'backgrounds'"
    ).fetchall()
    unmatched = []
    for row in rows:
        prose = html.unescape(re.sub(r"<[^>]+>", "", row["description"] or "")).lower()
        for lore in json.loads(row["trained_skills"] or "{}").get("lore") or []:
            if m.correct_lore_spelling(lore).lower() not in prose:
                unmatched.append((row["slug"], lore))
    assert not unmatched
