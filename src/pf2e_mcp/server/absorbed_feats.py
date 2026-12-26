"""Legacy feats that add nothing to a feat they require.

A Remaster reprint sometimes writes a follow-up feat's benefit into the feat it
builds on. The follow-up was never reprinted itself, so it is still in the data,
its prerequisite is still met, and taking it spends a feat slot on nothing
(issue #68).

Nothing in the data marks these. Archives of Nethys links a legacy entry to its
replacement, but of the three below only Internal Cohesion has such a link. So
the list is curated: a feat belongs here only when both texts have been read and
everything it does is in its prerequisite. Each entry holds the sentences that
show it, checked against the Archives of Nethys pages named beside it.

Read and left out, because something is left over or depends on a reading:

- Ancestral Weaponry (needs Monastic Weaponry). The reprint covers weapons the
  monk has "familiarity" with; some legacy ancestry feats that qualify for
  Ancestral Weaponry give access without using that word.
- Unconventional Expertise (needs Unconventional Weaponry). It passes on the
  proficiency a class gives in "certain weapons", such as a fighter's one
  weapon group, which treating the weapon as simple or martial does not.
"""

from __future__ import annotations

import sqlite3
from typing import NamedTuple

from .feat_skill_grants import clean


class Absorbed(NamedTuple):
    prerequisite: str
    feat_text: str
    prerequisite_text: str
    why: str


ABSORBED: dict[str, Absorbed] = {
    # Advanced Player's Guide p. 133 (AoN Feats 1778); Player Core p. 163 (Feats
    # 4907). In the Core Rulebook (Feats 540) every Strike took the maximum.
    "Accurate Flurry": Absorbed(
        prerequisite="Impossible Flurry",
        feat_text="your first attack with each weapon instead takes the multiple attack penalty as though "
        "you had already made one attack this turn. All subsequent attacks take the maximum multiple attack "
        "penalty",
        prerequisite_text="Your first attack with each weapon takes the multiple attack penalty as though "
        "you had already made one attack this turn. All of the remaining Strikes take the maximum multiple "
        "attack penalty.",
        why="already gives the first attack with each weapon the reduced multiple attack penalty",
    ),
    # Secrets of Magic p. 49 (Feats 2882); Impossible Magic p. 24 (Feats 9080).
    # In Secrets of Magic (Feats 2875) Conflux Focus recovered 2 points.
    "Conflux Wellspring": Absorbed(
        prerequisite="Conflux Focus",
        feat_text="You can recover 3 Focus Points when you Refocus instead of 1 if you have spent at least "
        "3 Focus Points since the last time you Refocused.",
        prerequisite_text="Whenever you Refocus, you completely refill your focus pool.",
        why="already refills the whole focus pool on every Refocus",
    ),
    # Lost Omens Ancestry Guide p. 76 (Feats 2477, linked to 7195 as its newer
    # version); War of Immortals p. 52 (Feats 7195).
    "Internal Cohesion": Absorbed(
        prerequisite="Aeonbound",
        feat_text="Once per day, when someone rolls a failure or a critical failure on a check to Treat your "
        "Wounds, you can focus on your internal cohesion to increase the degree of success by one step.",
        prerequisite_text="Once per day, when someone rolls a failure or a critical failure on a check to "
        "Treat your Wounds, you can focus on your internal cohesion to increase the degree of success by one "
        "step.",
        why="is the same feat reprinted under a new name",
    ),
}

_BY_NAME = {name.lower(): (name, absorbed) for name, absorbed in ABSORBED.items()}


def _says(conn: sqlite3.Connection, name: str, is_remaster: int, text: str) -> bool:
    rows = conn.execute(
        "SELECT description FROM entries WHERE pack = 'feats' AND name = ? AND is_remaster = ?",
        (name, is_remaster),
    )
    return any(text in clean(row["description"]) for row in rows)


def note(conn: sqlite3.Connection, feat_name: str) -> str | None:
    """Why taking this feat gains nothing, or None. Silent when this database
    has other wording for either feat: Conflux Wellspring does add something to
    the Conflux Focus of a database built before Impossible Magic."""
    name, absorbed = _BY_NAME.get(feat_name.strip().lower(), (None, None))
    if absorbed is None:
        return None
    if not _says(conn, name, 0, absorbed.feat_text):
        return None
    if not _says(conn, absorbed.prerequisite, 1, absorbed.prerequisite_text):
        return None
    return (
        f"'{name}' adds nothing in a Remaster game: its prerequisite {absorbed.prerequisite}, "
        f"as reprinted, {absorbed.why}"
    )
