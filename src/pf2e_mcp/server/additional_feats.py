"""An archetype's "Additional Feats": feats from elsewhere it lets you take.

Player Core pg. 215: "You can take the feat as an archetype feat of that level,
meaning it counts toward the number of feats required by the archetype's
dedication feat." The feat itself carries no sign of this -- not the archetype
trait, nor the dedication as a prerequisite -- so every tool that asks what
belongs to an archetype has to consult `archetype_additional_feats` as well."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import pf2e_math as m


def listings(
    conn: sqlite3.Connection, *, dedication_id: str | None = None, feat_id: str | None = None
) -> list[dict[str, Any]]:
    """Rows of `archetype_additional_feats` with the dedication's name, for one
    dedication, one feat, or all of them. Empty on a database built before the
    table recorded its dedications."""
    columns = {r[1] for r in conn.execute("PRAGMA table_info(archetype_additional_feats)")}
    if "dedication_id" not in columns:
        return []
    rows = conn.execute(
        "SELECT a.archetype, a.dedication_id, d.name AS dedication, a.feat_id, a.feat_name, "
        "a.level, a.note, a.waived_prerequisite "
        "FROM archetype_additional_feats a JOIN entries d ON d.id = a.dedication_id "
        "WHERE (? IS NULL OR a.dedication_id = ?) AND (? IS NULL OR a.feat_id = ?) "
        "ORDER BY a.level, a.feat_name, a.archetype",
        (dedication_id, dedication_id, feat_id, feat_id),
    ).fetchall()
    return [dict(r) for r in rows]


def _has_own_feats(conn: sqlite3.Connection) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'archetype_feats'").fetchone())


def own_feats(conn: sqlite3.Connection, feat_id: str | None = None) -> list[dict[str, Any]]:
    """Rows of `archetype_feats` with the dedication's name (None for an
    artifact's archetype), for one feat or all. Empty on a database built
    before that table existed."""
    if not _has_own_feats(conn):
        return []
    rows = conn.execute(
        "SELECT a.archetype, a.feat_id, d.name AS dedication "
        "FROM archetype_feats a LEFT JOIN entries d ON d.id = a.dedication_id WHERE ? IS NULL OR a.feat_id = ?",
        (feat_id, feat_id),
    ).fetchall()
    return [dict(r) for r in rows]


def same_archetype(conn: sqlite3.Connection, feat_id: str) -> set[str]:
    """Ids of the feats and dedications of every archetype that the feat or
    dedication belongs to. Empty on a database built before `archetype_feats`
    existed."""
    if not _has_own_feats(conn):
        return set()
    archetypes = "SELECT archetype FROM archetype_feats WHERE feat_id = ? OR dedication_id = ?"
    return {
        row[0] for row in conn.execute(
            f"SELECT feat_id FROM archetype_feats WHERE archetype IN ({archetypes}) UNION "
            f"SELECT dedication_id FROM archetype_feats WHERE archetype IN ({archetypes})", (feat_id,) * 4,
        )
    }


def held(conn: sqlite3.Connection, character: dict[str, Any]) -> list[dict[str, Any]]:
    """The listings of every archetype whose dedication the character has."""
    if not character.get("feats"):
        return []
    rows = listings(conn)
    taken = {d for d in {r["dedication"] for r in rows} if m.has_feat(character, d)}
    return [r for r in rows if r["dedication"] in taken]


def for_feat(
    held_listings: list[dict[str, Any]], feat_id: str, level: int | None = None
) -> list[dict[str, Any]]:
    """Those of `held_listings` that offer the feat at or below `level` (any
    level if None)."""
    return [r for r in held_listings if r["feat_id"] == feat_id and (level is None or r["level"] <= level)]


def for_recorded(
    held_listings: list[dict[str, Any]], name: str, level: int | None = None
) -> list[dict[str, Any]]:
    """`for_feat` by the name a character records, which may carry the choice
    made inside the feat. Whole name first, for the reason `m.has_feat` gives."""
    for candidate in (name.strip(), m.strip_trailing_parenthetical(name.strip())):
        matches = [r for r in held_listings if candidate and r["feat_name"].lower() == candidate.lower()]
        if matches:
            return [r for r in matches if level is None or r["level"] <= level]
    return []


def summary(offers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What a caller needs to know about each listing."""
    return [
        {"archetype": r["archetype"], "level": r["level"], **({"note": r["note"]} if r["note"] else {})}
        for r in offers
    ]


def reconsider(
    prereq_rows: list[Any], checks: list[dict[str, Any]], offers: list[dict[str, Any]]
) -> tuple[str, list[dict[str, Any]]]:
    """Re-read a feat's prerequisite checks given that `offers` list it as an
    additional feat. Two prerequisites change meaning; all others still apply.

    * One the archetype waives in so many words (Loremaster: "even if you don't
      meet the Enigma Muse prerequisite") is met.
    * Another archetype's dedication (Blackjacket lists Reactive Striker, which
      requires Fighter Dedication) is unconfirmed rather than failed: the feat
      is on the list for characters who don't have that dedication, but the
      rules never say the prerequisite is lifted."""
    waived = {r["waived_prerequisite"].lower() for r in offers if r["waived_prerequisite"]}
    result = []
    for row, check in zip(prereq_rows, checks, strict=True):
        if offers and check["satisfied"] is not True:
            structured = json.loads(row["structured"]) if row["structured"] else None
            names = [] if row["kind"] == "all_of" else m.referenced_names(row["kind"], structured)
            archetypes = " and ".join(sorted({r["archetype"] for r in offers}))
            if row["raw_text"].strip().lower() in waived:
                check = {**check, "satisfied": True, "note": f"waived by {archetypes}"}
            elif names and all(n.lower().endswith(" dedication") for n in names):
                check = {
                    **check,
                    "satisfied": None,
                    "note": f"{archetypes} lists this as an additional feat; the rules don't say "
                    "whether that lifts this prerequisite",
                }
        result.append(check)
    satisfied = {c["satisfied"] for c in result}
    status = "ineligible" if False in satisfied else "unconfirmed" if None in satisfied else "eligible"
    return status, result
