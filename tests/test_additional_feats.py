"""An archetype's "Additional Feats" (Player Core pg. 215) in every tool that
asks which feats belong to an archetype."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from pf2e_mcp.ingestion.build import _parse_additional_feats
from pf2e_mcp.server import additional_feats, build_tools, rules_tools


def _link(ref: str, label: str, pack: str = "feats-srd") -> str:
    return f"@UUID[Compendium.pf2e.{pack}.Item.{ref}]{{{label}}}"


def _levels(content: str) -> list[tuple]:
    return [(f["level"], f["name"], f["note"]) for f in _parse_additional_feats(content)]


def test_parses_every_way_the_journal_writes_a_level() -> None:
    a, b, c, d = (_link(x, x.upper()) for x in "abcd")
    assert _levels(
        f"<p><strong>Additional Feats: 4th</strong> {a}; <strong>8th:</strong> {b}; "
        f"12th {c}; <strong>14th </strong>{d}</p>"
    ) == [(4, "A", None), (8, "B", None), (12, "C", None), (14, "D", None)]


def test_parses_unlinked_feats_and_house_lists() -> None:
    assert _levels(
        f"<p><strong>Additional Feats (Elliendo): 4th</strong> {_link('a', 'A')}, Safe House</p>"
        f"<p><strong>Additional Feats (Thrune): 6th</strong> {_link('b', 'B')}</p>"
    ) == [(4, "A", "Elliendo"), (4, "Safe House", "Elliendo"), (6, "B", "Thrune")]


def test_parenthetical_is_a_note_and_not_more_feats() -> None:
    spells = f"{_link('s', 'Heal Companion', 'spells-srd')} and {_link('t', 'Magic Hide', 'spells-srd')}"
    assert _levels(
        f"<p><strong>Additional Feats:</strong> <strong>4th</strong> {_link('a', 'Animal Empathy (Ranger)')}, "
        f"{_link('b', 'Initiate Warden')}({spells} only). Warden spells are focus spells.</p>"
    ) == [
        (4, "Animal Empathy (Ranger)", None),
        (4, "Initiate Warden", "Heal Companion and Magic Hide only"),
    ]


def test_prose_is_not_a_list() -> None:
    assert _levels("<p><strong>Additional Feats</strong> Your GM might allow a pact feat.</p>") == []


@pytest.fixture
def listed(conn):
    if not additional_feats.listings(conn):
        pytest.skip("Database predates archetype_additional_feats.dedication_id")
    return {(r["archetype"], r["feat_name"]): r for r in additional_feats.listings(conn)}


def test_ingested_lists_match_archives_of_nethys(listed) -> None:
    """Levels from the archetypes' pages on AoN (Hellknight 372, Spellshot,
    Undead Master 176, Pistol Phenom 120)."""
    for archetype, feat, level in (
        ("Hellknight", "Fearsome Brute", 12),
        ("Spellshot (Class Archetype)", "Arcane Breadth", 8),
        ("Undead Master", "Incredible Beastmaster Companion", 8),
        ("Pistol Phenom", "Trick Shot", 12),
        ("Soul Warden", "Familiar", 4),
    ):
        assert listed[archetype, feat]["level"] == level
    assert ("Beastmaster", "Heal Companion") not in listed
    assert listed["Seneschal (Class Archetype)", "Martyr"]["dedication"] == "Seneschal Witch Dedication"


def _character(level: int, *feats: tuple[str, int], cls: str = "Cleric", **extra) -> dict:
    return {
        "name": "Test",
        "class": cls,
        "level": level,
        "abilities": {"str": 18, "dex": 14, "con": 14, "int": 10, "wis": 16, "cha": 10},
        "proficiencies": {"athletics": 4},
        "feats": [[name, None, "Class Feat", at] for name, at in feats],
        **extra,
    }


def _find(result: dict, name: str) -> tuple[str, dict] | None:
    for bucket in ("available", "unconfirmed"):
        for entry in result[bucket]:
            if entry["name"] == name:
                return bucket, entry
    return None


def test_available_feats_offers_them_at_the_archetypes_level(listed) -> None:
    def browse(level: int, *feats: tuple[str, int]):
        character = _character(level, *feats)
        return _find(build_tools.list_available_feats(character, "archetype"), "Combat Grab")

    bucket, entry = browse(4, ("Wrestler Dedication", 2))
    assert bucket == "available"
    assert entry["level"] == 4  # a 2nd-level fighter feat
    assert entry["additional_feat_of"] == [{"archetype": "Wrestler", "level": 4}]
    assert browse(3, ("Wrestler Dedication", 2)) is None
    assert browse(4) is None


def test_a_waived_prerequisite_is_met_and_a_foreign_dedication_is_unconfirmed(listed) -> None:
    loremaster = _character(4, ("Loremaster Dedication", 2))
    bucket, _ = _find(build_tools.list_available_feats(loremaster, "archetype"), "Loremaster's Etude")
    assert bucket == "available"

    striker = listed["Blackjacket", "Reactive Striker"]["feat_id"]
    blackjacket = _character(6, ("Blackjacket Dedication", 2))
    checked = build_tools.check_prerequisite(blackjacket, striker)
    assert checked["status"] == "unconfirmed"
    assert checked["additional_feat_of"] == [{"archetype": "Blackjacket", "level": 6}]
    assert build_tools.check_prerequisite(_character(6), striker)["status"] == "ineligible"


def _exclusivity_errors(character: dict) -> list[str]:
    errors = build_tools.validate_build(character)["errors"]
    return [e for e in errors if "new archetype dedication" in e]


def test_additional_feats_count_toward_the_dedication(listed) -> None:
    picks = (("Wrestler Dedication", 2), ("Combat Grab", 4), ("Crushing Grab", 6))
    assert not _exclusivity_errors(_character(8, *picks, ("Medic Dedication", 8)))

    medic = rules_tools.rules_search("Medic Dedication", limit=1)[0]["id"]
    character = _character(
        8, ("Battle Medicine", 1), *picks, proficiencies={"athletics": 4, "medicine": 4}
    )
    assert build_tools.check_prerequisite(character, medic)["status"] == "eligible"


def test_a_feat_taken_below_the_archetypes_level_does_not_count(listed) -> None:
    """Snagging Strike at 1st level can only be the fighter's own feat."""
    character = _character(
        6,
        ("Snagging Strike", 1),
        ("Wrestler Dedication", 2),
        ("Combat Grab", 4),
        ("Medic Dedication", 6),
        cls="Fighter",
    )
    assert _exclusivity_errors(character)


def test_free_archetype_count_includes_additional_feats(listed) -> None:
    character = _character(4, ("Wrestler Dedication", 2), ("Combat Grab", 4))
    warnings = build_tools.validate_build(character, variant_rules=["free-archetype"])["warnings"]
    assert not [w for w in warnings if "Free Archetype variant active" in w]


def test_related_links_dedication_and_feat_both_ways(listed) -> None:
    row = listed["Wrestler", "Combat Grab"]
    dedication = rules_tools.rules_related(row["dedication_id"])
    assert {"id": row["feat_id"], "name": "Combat Grab", "level": 4, "note": None} in dedication[
        "additional_feats"
    ]
    feat = rules_tools.rules_related(row["feat_id"])
    assert ("Wrestler", 4) in {(r["archetype"], r["level"]) for r in feat["additional_feat_of"]}


def test_a_database_without_archetype_feats_has_none_related() -> None:
    """One built by 0.4.1, which an upgrade leaves in place until ingestion is run."""
    with closing(sqlite3.connect(":memory:")) as conn:
        assert additional_feats.own_feats(conn) == []
        assert additional_feats.same_archetype(conn, "any") == set()
