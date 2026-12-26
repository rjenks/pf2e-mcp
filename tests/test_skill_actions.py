"""`skill_actions`: which skill an action belongs to, and what ingestion says
when the upstream table it is parsed from is incomplete or wrong."""

from __future__ import annotations

import sqlite3

import pytest

from pf2e_mcp.ingestion import build


@pytest.fixture
def skill_actions(conn):
    """A writable copy of the ingested actions and their skills."""
    copy = sqlite3.connect(":memory:")
    copy.executescript(build.SCHEMA_PATH.read_text())
    for table, where in (("entries", "WHERE pack = 'actions'"), ("skill_actions", "")):
        rows = [tuple(r) for r in conn.execute(f"SELECT * FROM {table} {where}")]
        copy.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(rows[0]))})", rows)
    if not _skills(copy, "Tap Ley Line"):
        pytest.skip("Database predates skill_actions_audit.json")
    yield copy
    copy.close()


def _skills(conn, action: str) -> set[tuple[str, str]]:
    return set(
        conn.execute(
            "SELECT skill, min_proficiency FROM skill_actions "
            "WHERE action_id IN (SELECT id FROM entries WHERE name = ?)",
            (action,),
        )
    )


def test_table_matches_archives_of_nethys(skill_actions) -> None:
    assert build._audit_skill_actions(skill_actions) == []


def test_tap_ley_line_is_a_trained_general_skill_action(skill_actions) -> None:
    """Secrets of Magic pg. 215."""
    assert _skills(skill_actions, "Tap Ley Line") == {
        (skill, "trained") for skill in ("arcana", "nature", "occultism", "religion")
    }


@pytest.mark.parametrize(
    ("change", "finding"),
    [
        (
            "INSERT INTO skill_actions SELECT id, 'occultism', 'trained' FROM entries "
            "WHERE name = 'Borrow an Arcane Spell'",
            "Borrow an Arcane Spell (occultism, trained) is new and unaudited",
        ),
        (
            "UPDATE skill_actions SET min_proficiency = 'untrained' "
            "WHERE action_id = (SELECT id FROM entries WHERE name = 'Disarm')",
            "Disarm (athletics) is untrained, audited as trained",
        ),
        (
            "DELETE FROM skill_actions WHERE skill = 'society' "
            "AND action_id = (SELECT id FROM entries WHERE name = 'Subsist')",
            "Subsist (society, untrained) is missing",
        ),
        (
            "INSERT INTO entries (id, pack, type, name, raw_json) SELECT 'new', pack, type, "
            "'Later Action', raw_json FROM entries WHERE name = 'Climb'",
            "Later Action is filed with the skill actions but not linked to a skill",
        ),
    ],
)
def test_audit_reports_an_upstream_error_or_omission(skill_actions, change, finding) -> None:
    skill_actions.execute(change)
    assert build._audit_skill_actions(skill_actions) == [finding]


def test_a_missing_journal_page_is_reported(skill_actions, tmp_path, capsys) -> None:
    skill_actions.execute("DELETE FROM skill_actions")
    build._insert_skill_actions(skill_actions, tmp_path)
    assert "check skill actions: Climb (athletics, untrained) is missing" in capsys.readouterr().out
