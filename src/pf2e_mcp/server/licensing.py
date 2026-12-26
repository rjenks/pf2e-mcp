"""Best-effort classification of ingested content by which license regime
applies (OGL 1.0a vs. the ORC License, per the licence the entry's own
publication data names), and whether it's likely to be Paizo's excluded
"Product Identity" (OGL) / "Reserved Material" (ORC) -- proper nouns,
deity lore, narrative content -- rather than the generic game mechanics
those licenses freely permit reproducing. See NOTICE.md for the underlying
license terms this is trying to help a caller respect.

Not authoritative. The regime is per entry, but only as good as upstream's
tagging. The Product Identity flag is a pack-level heuristic, not a per-entry
legal determination -- e.g. a `deities` entry's mechanical grants (a domain's
initial spell, a favored weapon) are genuine game mechanics even though
the same entry's flavor text (a title, dogma, edicts) is squarely Product
Identity. Flag conservatively (whole pack, not per-field), and always say
so rather than imply a clean split exists.
"""

from __future__ import annotations

import json
from typing import Any

# Bestiary/monster/NPC/adventure packs carrying this same content are
# excluded from ingestion entirely (see ingestion/build.py) rather than
# flagged here, since none of it is needed by this project's tools. What's
# listed below is content that *is* ingested (some of it load-bearing for
# character building, e.g. deities for Champion domain selection) but is
# still predominantly proper nouns/narrative rather than generic mechanics.
_PRODUCT_IDENTITY_LIKELY_PACKS = {
    "deities", "boons-and-curses", "pathfinder-society-boons",
}


_REGIMES = {"OGL": "OGL 1.0a", "ORC": "ORC License"}


def content_regime(raw: str | dict[str, Any] | None, is_remaster: bool | int | None = None) -> str:
    """Which license governs an entry's mechanical content, from the entry's
    own upstream JSON (`raw_json`, as text or already parsed):
    `system.publication.license`, or `system.details.publication.license`
    where hazards and creatures keep it.

    Remaster rules and the ORC License are separate facts. Rage of Elements
    uses the Remaster rules but was published under the OGL (see its
    copyright notice at https://2e.aonprd.com/Licenses.aspx), so
    `is_remaster` is only the fallback for an entry that names no license.
    With neither (e.g. the `variant-rules` pack, sourced from a journal page
    with no publication block), degrade to 'unknown' rather than guess."""
    item = json.loads(raw) if isinstance(raw, str) else raw
    system = (item or {}).get("system") or {}
    for holder in (system, system.get("details") or {}):
        regime = _REGIMES.get((holder.get("publication") or {}).get("license"))
        if regime:
            return regime
    if is_remaster is None:
        return "unknown"
    return "ORC License" if is_remaster else "OGL 1.0a"


def classify(
    pack: str, raw: str | dict[str, Any] | None, is_remaster: bool | int | None = None
) -> dict[str, Any]:
    return {
        "regime": content_regime(raw, is_remaster),
        "product_identity_likely": pack in _PRODUCT_IDENTITY_LIKELY_PACKS,
    }


def legacy_filter_sql(include_legacy: bool, column: str = "is_remaster") -> str:
    """SQL fragment excluding legacy (pre-Remaster) content unless
    `include_legacy` is True. `is_remaster` does NOT mean "retired" or
    "invalid" when false -- just "not (yet) reprinted for the Remaster":
    about half of all backgrounds and a good share of ancestries are
    legacy-flagged and still fully playable (see
    github.com/rjenks/pf2e-mcp issue #5 for the full story on what this
    flag does and doesn't mean). NULL (no publication data at
    all, e.g. the `variant-rules` pack) always passes through regardless of
    `include_legacy` -- degrade to "show it" rather than guess, same
    principle as `content_regime` above."""
    if include_legacy:
        return ""
    return f" AND ({column} = 1 OR {column} IS NULL)"


# How many entries `left_out_note` names.
_MAX_NAMED = 10


def left_out_note(names: list[str]) -> str:
    """Tells a caller which entries matching what they asked for by name
    `legacy_filter_sql` left out. Without it an option that was never reprinted
    (the Dread armor rune, issue #112) looks missing from the data."""
    more = f" and {len(names) - _MAX_NAMED} more" if len(names) > _MAX_NAMED else ""
    return (
        f"Left out as pre-Remaster content: {', '.join(names[:_MAX_NAMED])}{more}. "
        "That doesn't mean replaced or retired; pass include_legacy=True to include such entries."
    )
