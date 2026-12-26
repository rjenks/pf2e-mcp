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
rarity as an honest-but-approximate default (common = legal, uncommon = needs
access, rare/unique = flagged as restricted) and layers a hand-maintained
override file on top for known exceptions -- same pattern as
ingestion/prerequisite_overrides.json, but loaded fresh on every call (not
baked into the database at ingestion time) so edits take effect
immediately without a re-ingestion run.

What gives access is read from the data: an Access line naming the Pathfinder
Society here, and what a given character's class features and feats grant in
access.py. Neither says anything about the rating, so an override still wins.

Not authoritative. Always say so in tool output rather than implying a
"pfs: legal" result is a guarantee. Archives of Nethys records Paizo's rating
on each entry; `rules_search_aon` returns it as `pfs`, one option at a time.
"""

from __future__ import annotations

import json
import re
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


# "Access member of the Pathfinder Society" (Wayfinder, GM Core pg. 297). Every
# Society character is one: AoN's PFS Note on it is "All Pathfinders have
# access" (Equipment.aspx?ID=470).
_SOCIETY_ACCESS = re.compile(r"\s*(?:you're a )?member of the Pathfinder Society\W*", re.IGNORECASE)


def pfs_status(
    name: str,
    rarity: str | None,
    overrides: dict[str, dict[str, str]],
    access_text: str | None = None,
) -> dict[str, Any]:
    """Best-effort PFS legality for one named entry: 'legal', 'needs_access'
    or 'restricted' (or whatever an override says). An explicit override
    always wins; otherwise falls back to the rarity heuristic described in
    the module docstring, and `access_text`, the entry's Access line."""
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
        if access_text and _SOCIETY_ACCESS.fullmatch(access_text):
            return {"status": "legal", "note": f"Access: {access_text}", "source": "access"}
        return {
            "status": "needs_access",
            "note": "Uncommon -- needs access (from a class, feat, origin, membership or boon), and a boon if Paizo rates it Limited or Restricted. Guessed from rarity; rules_search_aon returns the actual rating.",
            "source": "rarity",
        }
    return {
        "status": "restricted",
        "note": f"{rarity.capitalize() if rarity else 'Unknown rarity'} -- typically unavailable in PFS without a specific unlock. Guessed from rarity; rules_search_aon returns the actual rating.",
        "source": "rarity",
    }
