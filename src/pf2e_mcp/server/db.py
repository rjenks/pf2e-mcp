"""Shared read-only SQLite access for MCP tools.

The DB is built by `pf2e_mcp.ingestion.build` and treated as a static
artifact by the server -- tools only ever read from it."""

from __future__ import annotations

import sqlite3

from ..paths import db_path

__all__ = ["db_path", "get_connection"]

#: How much of the file SQLite may map into memory instead of copying it page
#: by page: more than all of it (about 110 MB). An entry's JSON fills many
#: pages, and a character tool reads thousands of entries, so this makes it
#: two to four times as fast.
#:
#: The file is never written under a mapping. Ingestion builds a new one and
#: moves it over the old, whose content stays readable to whoever has it open.
#: Windows refuses that move while any connection is open, mapped or not, and
#: closing the connection, as each tool does after its call, ends both.
_MMAP_BYTES = 256 * 1024 * 1024


def get_connection() -> sqlite3.Connection:
    path = db_path()
    if not path.exists():
        raise RuntimeError(
            f"No database found at {path}. Run `python -m pf2e_mcp.ingestion.build` first."
        )
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA mmap_size = {_MMAP_BYTES}")
    return conn
