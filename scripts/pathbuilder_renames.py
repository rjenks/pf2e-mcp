"""Rebuild the `spells` and `equipment` tables of `pathbuilder_names.json`.

Those two hold the names that spells and items had before the Remaster, which an
export of an older build uses. Archives of Nethys links the two printings of an
entry (`remaster_id` on the older one), and that link is the only source here:
nothing is matched by how much two names look alike.

    uv run python scripts/pathbuilder_renames.py           # say what would change
    uv run python scripts/pathbuilder_renames.py --write

Two read-only queries go to the public search index that `rules_search_aon`
uses, and the names are held against the ingested rules database
(`PF2E_MCP_DB`, or the usual place). A name goes in if

- the rules data has nothing of that name in the pack, since import only looks
  here for one it doesn't know;
- the entry has one replacement, not two or more to choose from; and
- the rules data has that replacement.

An item of several grades is linked as a whole ("Bag of Holding" to "Spacious
Pouch"), so each grade goes to the one that says the same ("(Type II)",
"(Greater)"), or else to the only one of its level.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

import httpx

from pf2e_mcp import paths

ENDPOINT = "https://elasticsearch.aonprd.com/aon/_search"
TABLE = Path(__file__).parent.parent / "src/pf2e_mcp/server/pathbuilder_names.json"
#: Pack -> the categories of the index that hold its entries.
CATEGORIES = {"spells": ("spell",), "equipment": ("equipment", "weapon", "armor", "shield")}
_GRADE = re.compile(r"\(([^)]*)\)$")


def fetch(categories: tuple[str, ...], link: str) -> list[dict[str, Any]]:
    """Every entry of these categories that has `link`."""
    query = {"bool": {"filter": [{"exists": {"field": link}}, {"terms": {"category": categories}}]}}
    body = {"query": query, "size": 10_000, "_source": ["id", "name", "level", link]}
    response = httpx.post(ENDPOINT, json=body, timeout=60)
    response.raise_for_status()
    return [hit["_source"] for hit in response.json()["hits"]["hits"]]


def _grade(name: str) -> str:
    match = _GRADE.search(name)
    return match[1].lower() if match else ""


def replacement(old: dict[str, Any], new: list[dict[str, Any]], is_group: bool) -> str | None:
    """The name of what replaced `old`, among all entries that replaced one.
    `is_group` says that it has grades of its own."""
    if len(set(old["remaster_id"])) != 1:
        return None
    [family] = set(old["remaster_id"])
    grades = [entry for entry in new if entry["id"].startswith(f"{family}-")]
    found = grades or [entry for entry in new if entry["id"] == family]
    same_grade = [entry for entry in found if _grade(entry["name"]) == _grade(old["name"])]
    same_level = [entry for entry in found if entry.get("level") == old.get("level")]
    for fits in (
        [entry for entry in same_grade if entry in same_level],
        same_grade if _grade(old["name"]) else [],
        # The name of a whole group, "Feather Token", is none of its items.
        [] if is_group and grades else same_level,
        [] if _grade(old["name"]) or is_group and grades else found,
    ):
        if len(names := {entry["name"] for entry in fits}) == 1:
            return names.pop()
    return None


def table(conn: sqlite3.Connection, pack: str) -> tuple[dict[str, str], list[str]]:
    """(old name -> slug, the old names that have no single replacement here)."""
    known: dict[str, str] = {}
    for name, slug in conn.execute("SELECT name, slug FROM entries WHERE pack = ? ORDER BY is_remaster", (pack,)):
        known[name.lower().replace("’", "'")] = slug
    new = fetch(CATEGORIES[pack], "legacy_id")
    names: dict[str, set[str | None]] = {}
    legacy = fetch(CATEGORIES[pack], "remaster_id")
    groups = {old["id"].rpartition("-")[0] for old in legacy}
    for old in legacy:
        name = old["name"].replace("’", "'")
        if name.lower() not in known:
            target = replacement(old, new, old["id"] in groups)
            names.setdefault(name, set()).add(known.get((target or "").lower().replace("’", "'")))
    settled = {name: slugs.copy().pop() for name, slugs in names.items() if len(slugs) == 1}
    found = {name: slug for name, slug in sorted(settled.items()) if slug}
    return found, sorted(names.keys() - found.keys())


def main() -> None:
    conn = sqlite3.connect(f"file:{paths.db_path()}?mode=ro", uri=True)
    recorded = json.loads(TABLE.read_text())
    for pack in CATEGORIES:
        found, left_out = table(conn, pack)
        before = recorded.get(pack, {})
        print(f"{pack}: {len(found)} names, {len(left_out)} left out: {', '.join(left_out)}")
        for name in sorted(before.keys() | found.keys()):
            if before.get(name) != found.get(name):
                print(f"  {name}: {before.get(name)} -> {found.get(name)}")
        recorded[pack] = found
    if "--write" in sys.argv[1:]:
        TABLE.write_text(json.dumps(recorded, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
