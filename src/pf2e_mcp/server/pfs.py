"""Pathfinder Society (Organized Play) legality helpers.

There's no structured PFS-legality feed in the foundryvtt/pf2e data this
project ingests -- Organized Play legality is Paizo's own "Character
Options" page (https://paizo.com/pathfindersociety/characteroptions), updated
on its own cadence independent of errata, and it doesn't map cleanly onto
rarity. It rates each option Standard, Limited or Restricted: a common option
can be Limited or Restricted, and an uncommon one is usually Standard, which
means access to it is enough and no boon is needed
(https://2e.aonprd.com/PFS.aspx). Rather than hand-write specific "X is
banned" rulings from training data that could easily be stale, this uses
rarity as an honest-but-approximate default (common = legal,
uncommon/rare/unique = flagged as restricted) and layers a hand-maintained
override file on top for known exceptions -- same pattern as
ingestion/prerequisite_overrides.json, but loaded fresh on every call (not
baked into the database at ingestion time) so edits take effect
immediately without a re-ingestion run.

Not authoritative. Always say so in tool output rather than implying a
"pfs: legal" result is a guarantee. Archives of Nethys records Paizo's rating
on each entry; `rules_search_aon` returns it as `pfs`, one option at a time.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_OVERRIDES_PATH = Path(__file__).parent / "pfs_overrides.json"


def load_overrides() -> dict[str, dict[str, str]]:
    """Keys starting with '_' are treated as comments and skipped, matching
    the convention already used by prerequisite_overrides.json."""
    if not _OVERRIDES_PATH.exists():
        return {}
    raw = json.loads(_OVERRIDES_PATH.read_text())
    return {k.lower(): v for k, v in raw.items() if not k.startswith("_")}


def pfs_status(
    name: str, rarity: str | None, overrides: dict[str, dict[str, str]]
) -> dict[str, Any]:
    """Best-effort PFS legality for one named entry. An explicit override
    always wins; otherwise falls back to the rarity heuristic described in
    the module docstring."""
    override = overrides.get(name.lower())
    if override:
        return {
            "status": override.get("status", "restricted"),
            "note": override.get("note"),
            "source": "override",
        }
    if rarity in (None, "common"):
        return {"status": "legal", "note": None, "source": "rarity"}
    if rarity == "uncommon":
        return {
            "status": "restricted",
            "note": "Uncommon -- needs access (from a class, feat, origin, membership or boon), and a boon if Paizo rates it Limited or Restricted. Guessed from rarity; rules_search_aon returns the actual rating.",
            "source": "rarity",
        }
    return {
        "status": "restricted",
        "note": f"{rarity.capitalize() if rarity else 'Unknown rarity'} -- typically unavailable in PFS without a specific unlock. Guessed from rarity; rules_search_aon returns the actual rating.",
        "source": "rarity",
    }
