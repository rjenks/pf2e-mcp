"""Prerequisites that are wrong upstream for one feat (#152), and those that any skill can meet."""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.ingestion import prerequisites
from pf2e_mcp.server import build_tools, rules_tools

CORRECTIONS = prerequisites.load_corrections()


def _character(cls: str = "Fighter", level: int = 2, **ranks: int) -> dict:
    return {
        "name": "Test Subject", "class": cls, "level": level, "ancestry": "Human", "background": "Warrior",
        "feats": [], "specials": [], "proficiencies": ranks, "lores": [],
    }


def _checks(character: dict, feat: str) -> dict[str, bool | None]:
    return {c["raw_text"]: c["satisfied"] for c in build_tools.check_prerequisite(character, feat)["checks"]}


@pytest.fixture
def corrected(conn):
    if not conn.execute("SELECT 1 FROM prerequisites WHERE structured LIKE '%\"kind\": \"class\"%'").fetchone():
        pytest.skip("this database was built before prerequisites were corrected by feat")


def _upstream(conn) -> dict[str, list[str]]:
    return {
        row["slug"]: [p["value"] for p in json.loads(row["raw_json"])["system"]["prerequisites"]["value"]]
        for row in conn.execute("SELECT slug, raw_json FROM entries WHERE pack = 'feats'")
        if row["slug"] in CORRECTIONS
    }


def test_every_correction_is_still_needed(conn):
    """Fails once upstream is put right: take the correction out then."""
    assert CORRECTIONS and all("https://2e.aonprd.com/" in c["source"] for c in CORRECTIONS.values())
    assert prerequisites.outdated_corrections(CORRECTIONS, _upstream(conn)) == []


def test_a_correction_no_longer_needed_is_named():
    fixed = {slug: ["trained in Crafting", "master in Crafting"] for slug in CORRECTIONS}
    (finding,) = prerequisites.outdated_corrections(CORRECTIONS, fixed)
    assert finding.startswith("snarecrafter-dedication has no prerequisite 'Snare Crafting'")


def test_no_other_feat_requires_a_feat_that_it_gives(conn, corrected):
    found = conn.execute(
        "SELECT e.slug FROM entries e JOIN prerequisites p ON p.entry_id = e.id JOIN item_grants g ON "
        "g.granter_id = e.id JOIN entries given ON given.id = g.granted_id "
        "WHERE p.raw_text = given.name COLLATE NOCASE AND g.predicate IS NULL"
    ).fetchall()
    assert [row["slug"] for row in found] == []


def test_snarecrafter_dedication_needs_only_crafting(conn, corrected):
    result = build_tools.check_prerequisite(_character(crafting=4), "snarecrafter-dedication")
    assert result["status"] == "eligible"
    assert result["checks"] == [{"raw_text": "trained in Crafting", "satisfied": True}]
    available = build_tools.list_available_feats(_character(crafting=2), "archetype", archetype="Snarecrafter")
    assert [f["slug"] for f in available["available"]] == ["snarecrafter-dedication"]
    # Others that have the prerequisite keep it.
    assert _checks(_character(level=5, crafting=4), "snare-genius")["Snare Crafting"] is False


@pytest.mark.parametrize("cls, ranks, met", [
    ("Ranger", {"survival": 2}, True), ("Ranger", {"crafting": 2}, True), ("Ranger", {}, False),
    ("Fighter", {"survival": 2}, False),
])
def test_a_ranger_can_use_survival(conn, corrected, cls, ranks, met):
    assert _checks(_character(cls, **ranks), "snarecrafter-dedication") == {"trained in Crafting": met}


def test_a_dual_class_ranger_can_too(conn, corrected):
    character = {**_character(survival=2), "dualClass": "Ranger"}
    assert _checks(character, "snarecrafter-dedication") == {"trained in Crafting": True}


def test_survival_counts_for_every_feat_of_the_archetype(conn, corrected):
    """"...for all prerequisites and functions of feats from this archetype"."""
    rows = conn.execute(
        "SELECT e.slug, p.raw_text FROM archetype_feats a JOIN entries e ON e.id = a.feat_id "
        "JOIN prerequisites p ON p.entry_id = e.id WHERE a.archetype = 'Snarecrafter' AND p.raw_text LIKE '% in Crafting'"
    ).fetchall()
    assert {(r["slug"], r["raw_text"]) for r in rows} == {
        (slug, text) for slug, c in CORRECTIONS.items() for text in c["replace"]
    }
    ranger = _character("Ranger", 12, survival=6)
    assert _checks(ranger, "lightning-snares")["master in Crafting"] is True
    assert _checks({**ranger, "proficiencies": {"survival": 4}}, "lightning-snares")["master in Crafting"] is False


# ---------------------------------------------------------- any one skill


@pytest.mark.parametrize("feat, text, enough, short", [
    ("assurance", "trained in at least one skill", {"stealth": 2}, None),
    ("dubious-knowledge", "trained in a skill with the Recall Knowledge action", {"medicine": 2}, {"stealth": 2}),
    ("automatic-knowledge", "expert in a skill with the recall knowledge action", {"society": 4}, {"stealth": 4}),
    ("recognize-threat", "master in a Recall Knowledge skill", {"crafting": 6}, {"nature": 4}),
    ("loremaster-dedication", "trained in at least one skill to Decipher Writing", {"arcana": 2}, {"nature": 2}),
    ("unravel-mysteries", "master in a Decipher Writing skill", {"occultism": 6}, {"medicine": 6}),
    ("perfections-path", "expert in at least one saving throw", {"fortitude": 2, "reflex": 4, "will": 2},
     {"fortitude": 2, "reflex": 2, "will": 2}),
])
def test_a_prerequisite_that_any_of_several_meets(conn, feat, text, enough, short):
    assert _checks(_character(level=20, **enough), feat)[text] is True
    if short:
        assert _checks(_character(level=20, **short), feat)[text] is False
    # A record without skills or saves leaves them out.
    assert _checks(_character(level=20), feat)[text] is None


def test_a_lore_is_a_skill_too(conn):
    sailor = {**_character(level=2), "lores": [["Sailing", 2]]}
    assert _checks(sailor, "assurance") == {"trained in at least one skill": True}
    assert set(_checks(sailor, "dubious-knowledge").values()) == {True}


def test_no_such_prerequisite_is_left_unread(conn):
    """Each one in the data that names no particular skill."""
    generic = re.compile(r"\bin (?:an?|any|at least one) .*?(?:skill|recall knowledge|saving throw)", re.IGNORECASE)
    rows = [
        r for r in conn.execute(
            "SELECT DISTINCT e.id, p.raw_text FROM prerequisites p JOIN entries e ON e.id = p.entry_id "
            "WHERE p.raw_text LIKE '% in a%'"
        ) if generic.search(r["raw_text"])
    ]
    assert len(rows) > 10
    character = _character(level=20, arcana=8, stealth=8, fortitude=8, reflex=8, will=8)
    assert [r["raw_text"] for r in rows if _checks(character, r["id"])[r["raw_text"]] is None] == []


def test_related_shows_the_corrected_prerequisites(conn, corrected):
    entry = rules_tools.rules_get_entry(slug="snarecrafter-dedication")
    assert [r["raw_text"] for r in rules_tools.rules_related(entry["id"])["requires"]] == ["trained in Crafting"]
