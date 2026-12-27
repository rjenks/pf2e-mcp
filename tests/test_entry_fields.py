"""Every entry's level, publication and description, wherever upstream keeps
them (issue #147): in `system` for an item, in `system.details` for a hazard."""

from __future__ import annotations

import sqlite3

import pytest

from pf2e_mcp.ingestion import build
from pf2e_mcp.server import licensing, rules_tools


@pytest.fixture(scope="module")
def hazards(conn):
    if conn.execute("SELECT 1 FROM entries WHERE type = 'hazard' AND level IS NULL").fetchone():
        pytest.skip("the rules database was ingested before hazards had a level")
    return conn


def _ingest(*items: dict) -> list[sqlite3.Row]:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(build.SCHEMA_PATH.read_text())
    build._insert_entries(conn, {"test": list(items)})
    return conn.execute("SELECT * FROM entries ORDER BY id").fetchall()


def test_a_level_and_publication_are_read_from_either_place():
    publication = {"license": "OGL", "remaster": False, "title": "A Book"}
    item = {"level": {"value": 4}, "publication": publication, "description": {"value": "<p>Text</p>"}}
    # As hazards are: `system.description` is absent and `details.description` is a string.
    actor = {"details": {"level": {"value": 0}, "publication": publication, "description": "<p>Text</p>"}}
    rows = _ingest(
        {"_id": "a", "name": "Item", "type": "feat", "system": item},
        {"_id": "b", "name": "Actor", "type": "hazard", "system": actor},
        {"_id": "c", "name": "Neither", "type": "action", "system": {}},
    )
    got = [(r["level"], r["source_book"], r["is_remaster"], r["description"]) for r in rows]
    assert got == [(4, "A Book", 0, "<p>Text</p>"), (0, "A Book", 0, "<p>Text</p>"), (None, None, None, "")]


def test_no_entry_of_a_type_with_levels_is_without_one(hazards):
    without = hazards.execute(
        "SELECT type, name, raw_json FROM entries WHERE level IS NULL AND type IN "
        "(SELECT type FROM entries WHERE level IS NOT NULL)"
    ).fetchall()
    # Some Kingmaker campaign features have no level upstream.
    assert {r["type"] for r in without} <= {"campaignFeature"}
    assert not [r["name"] for r in without if '"level": {"value": ' in r["raw_json"]]


def test_every_entry_from_a_compendium_has_an_edition_and_a_license(hazards):
    unknown = hazards.execute("SELECT DISTINCT pack FROM entries WHERE is_remaster IS NULL OR source_book IS NULL")
    assert [r["pack"] for r in unknown] == ["variant-rules"]  # journal pages
    for row in hazards.execute("SELECT * FROM entries WHERE type = 'hazard'"):
        assert row["source_book"] and row["description"], row["name"]
        assert licensing.content_regime(row["raw_json"]) in ("OGL 1.0a", "ORC License"), row["name"]


def test_adventure_stat_blocks_are_left_out(hazards):
    assert not hazards.execute("SELECT 1 FROM entries WHERE type = 'npc' OR pack = 'pathfinder-dark-archive'").fetchall()
    assert not hazards.execute("SELECT 1 FROM entries WHERE raw_json LIKE '%pf2e.pathfinder-dark-archive%'").fetchall()


def test_hazards_are_found_by_level_and_edition(hazards):
    def search(**filters):
        return rules_tools.rules_search(type="hazard", limit=100, **filters)

    current, every = search(), search(include_legacy=True)
    assert 0 < len(current) < len(every)
    assert not [h["name"] for h in current if h["license"]["regime"] == "OGL 1.0a"]
    assert [h["level"] for h in rules_tools.rules_search("Armageddon Orb", type="hazard")] == [23]
    leveled = search(include_legacy=True, min_level=1)
    assert {h["name"] for h in every} - {h["name"] for h in leveled} == {h["name"] for h in every if h["level"] < 1}


def test_a_legacy_hazard_asked_for_by_name_is_named_as_left_out(hazards):
    legacy = hazards.execute(
        "SELECT name FROM entries WHERE type = 'hazard' AND is_remaster = 0 AND name NOT IN "
        "(SELECT name FROM entries WHERE is_remaster = 1) ORDER BY name LIMIT 1"
    ).fetchone()["name"]
    found = rules_tools.rules_search(legacy, type="hazard")
    assert legacy in found[-1]["note"] and "include_legacy=True" in found[-1]["note"]
    assert rules_tools.rules_search(legacy, type="hazard", include_legacy=True)[0]["name"] == legacy


def test_a_hazard_is_found_by_its_text(hazards):
    row = hazards.execute("SELECT * FROM entries WHERE name = 'Hidden Pit'").fetchone()
    assert "trapdoor" in row["description"]
    assert "Hidden Pit" in [h.get("name") for h in rules_tools.rules_search("wooden trapdoor", type="hazard")]
