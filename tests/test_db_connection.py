"""The read-only connection every tool opens (#56)."""

from __future__ import annotations

import os
import sqlite3
import sys

import pytest

from pf2e_mcp.server import db, passive_traits


def _database(path, value: str) -> None:
    built = sqlite3.connect(path)
    built.execute("CREATE TABLE entries (name TEXT)")
    built.executemany("INSERT INTO entries VALUES (?)", [(value * 500,)] * 2000)
    built.commit()
    built.close()


def test_the_whole_database_is_memory_mapped(conn):
    mapped = db.get_connection()
    try:
        assert mapped.execute("PRAGMA mmap_size").fetchone()[0] in (0, db._MMAP_BYTES)  # 0: SQLite built without it
        assert mapped.execute("PRAGMA page_count").fetchone()[0] * 4096 < db._MMAP_BYTES
        with pytest.raises(sqlite3.OperationalError):
            mapped.execute("DELETE FROM entries")
    finally:
        mapped.close()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows can't replace a database that is open, mapped or not")
def test_a_rebuild_while_it_is_open_harms_neither(tmp_path, monkeypatch):
    """Ingestion moves a new file over the old one."""
    path, new = tmp_path / "pf2e.sqlite", tmp_path / "pf2e.tmp.sqlite"
    _database(path, "old")
    monkeypatch.setenv("PF2E_MCP_DB", str(path))
    reading = db.get_connection()
    rows = reading.execute("SELECT DISTINCT name FROM entries WHERE name LIKE 'old%'")
    _database(new, "new")
    os.replace(new, path)
    assert [r["name"] for r in rows] == ["old" * 500]
    assert reading.execute("SELECT count(*) FROM entries WHERE name LIKE 'old%'").fetchone()[0] == 2000
    reading.close()
    after = db.get_connection()
    assert after.execute("SELECT count(*) FROM entries WHERE name LIKE 'new%'").fetchone()[0] == 2000
    after.close()


def test_a_character_is_looked_up_by_index(conn):
    """Not by reading every entry of the packs, once for each name."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'idx_entries_name_nocase'").fetchone():
        pytest.skip("Database predates the index on names; re-run the ingestion.")
    queries: list[str] = []
    traced = db.get_connection()
    traced.set_trace_callback(queries.append)
    record = {
        "class": "Animist", "level": 4, "ancestry": "Human", "background": "Acolyte",
        "feats": [["Spirit Familiar", None, "Class Feat", 1], ["General Training (Toughness)", None, "Ancestry Feat", 1]],
        "specials": ["Custodian of Groves and Gardens", "Not An Entry"],
    }
    held = passive_traits.recorded_entries(traced, record)
    traced.close()
    assert {"Spirit Familiar (Animist)", "Toughness"} <= {e["name"] for e in held.held.values()}
    looked_up = [q for q in queries if "raw_json" in q and "other_tags LIKE" not in q]
    assert len(looked_up) > 4
    for query in looked_up:
        plan = " ".join(row["detail"] for row in conn.execute(f"EXPLAIN QUERY PLAN {query}"))
        assert "idx_entries_pack" not in plan and "SCAN" not in plan, query
