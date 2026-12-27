"""Gear, coins and spells at a level other than the current one (#164).

The `gear` and `spellcasting` of a character document are what the character
has now, at `identity.currentLevel`. An entry of the plan can have the same two
fields, for what the character had or is going to have from that level on.

Each part of them (`PARTS`) goes by itself. At a given level it is what the
latest record at or below that level has, where the document's own fields are
the record of the current level. A part that no such record has is still the
current one, and `at` says so.
"""

from __future__ import annotations

import copy
from typing import Any, Iterator, NamedTuple

PARTS = {
    "gear": ("carried", "currency"),
    "spellcasting": ("entries", "focusSpells", "focusPoints"),
}


class State(NamedTuple):
    #: The document with the gear and spells of the level as its own.
    document: dict[str, Any]
    #: The parts that are those of the current level for want of others.
    current: frozenset[str]


def _current_level(document: dict[str, Any]) -> int:
    return (document.get("identity") or {}).get("currentLevel") or 1


def at(document: dict[str, Any], level: int) -> State:
    """The document as of `level`, which is unchanged for the current level."""
    now = _current_level(document)
    if level == now:
        return State(document, frozenset())
    # A plan entry after the current level is what the character is going to
    # have. One before it matters only for a level in the past.
    entries = sorted(
        (e for e in document.get("plan") or [] if isinstance(e.get("level"), int)
         and e["level"] <= level and (level < now or e["level"] > now)),
        key=lambda e: e["level"],
    )
    changed, current = {}, set()
    for block, parts in PARTS.items():
        state = dict(document.get(block) or {})
        for part in parts:
            records = [e[block][part] for e in entries if part in (e.get(block) or {})]
            if records:
                state[part] = records[-1]
            else:
                current.add(part)
        if state:
            changed[block] = state
    return State({**document, **changed}, frozenset(current))


def recorded(document: dict[str, Any]) -> Iterator[tuple[int, dict[str, Any]]]:
    """(index in the plan, entry) of each entry with a state of its own."""
    for index, entry in enumerate(document.get("plan") or []):
        if any(entry.get(block) for block in PARTS):
            yield index, entry


def as_of(document: dict[str, Any], level: int) -> dict[str, Any]:
    """The document as it would be if the character were at `level` now, with no
    other state on record, to check that state as the current one is checked."""
    found = at(document, level).document
    return {
        **found,
        "identity": {**(document.get("identity") or {}), "currentLevel": level},
        "plan": [{k: v for k, v in entry.items() if k not in PARTS} for entry in document.get("plan") or []],
    }


def keep(document: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Records what the character has now in the plan entry of the current level.
    Returns the index of that entry, and what is recorded in it."""
    now, plan = _current_level(document), document["plan"]
    index = next((n for n, entry in enumerate(plan) if entry["level"] >= now), len(plan))
    if index == len(plan) or plan[index]["level"] != now:
        plan.insert(index, {"level": now})
    kept = {
        block: {part: copy.deepcopy(document[block][part]) for part in parts if part in document[block]}
        for block, parts in PARTS.items() if document.get(block)
    }
    kept = {block: state for block, state in kept.items() if state}
    plan[index].update(kept)
    return index, kept
