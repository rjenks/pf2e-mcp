"""Whether an export's skill ranks can all have been paid for.

A Pathbuilder-shaped build has final ranks and no history, so increases can't
be held against the levels that gave them; `character_replay` does that for a
character document. What can be compared is the total: every rank above
untrained, a Lore's too, was one training or one increase, and there are only
so many of those. `check` counts the most that the recorded choices can have
given. Where the record leaves one of them open, or names something the rules
data doesn't have, that number isn't known, and the check says so instead.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..subclass_choices import choice_group
from . import background_skills, class_skills, feat_skill_grants, hit_points, passive_traits
from . import pf2e_math as m
from . import skill_grants, variants
from .pf2e_math import strip_trailing_parenthetical

#: `feats` rows that are no feat: replay's and hand-written files' own notes.
_NO_FEAT = ("skill increase", "skill training", "heritage")


def check(
    conn: sqlite3.Connection, character: dict[str, Any], class_slug: str, background_slug: str
) -> tuple[str | None, str | None]:
    """(a warning if there are more ranks than the choices give, or else why
    that couldn't be told). Both None for a build that adds up."""
    level = character.get("level") or 1
    unknown = _unknown(character)
    progression = conn.execute(
        "SELECT trained_skills, skill_increase_levels FROM class_progression WHERE class_slug = ?", (class_slug,)
    ).fetchone()
    background = conn.execute(
        "SELECT trained_skills FROM background_boosts WHERE background_slug = ?", (background_slug,)
    ).fetchone()
    if not progression:
        unknown.append("no known class is recorded")
    if not background:
        unknown.append("no known background is recorded")
    if unknown:
        return None, _reason(unknown)

    held = passive_traits.recorded_entries(conn, character)
    grants = skill_grants.derive(held, character)
    from_feats, missing = _feats(conn, character, held, level)
    unknown += missing
    unknown += sorted({
        f"the feat that {entry['name']} gave is not recorded"
        for entry, _ in hit_points.unnamed_feats(
            held, character, "(description LIKE '%trained%' OR description LIKE '%expert%' OR description LIKE '%Lore%')",
            lambda e: skill_grants.of_feat(e["slug"], e["name"], e["description"] or "", 1),
        )
    })
    asked = {tag for tag, _ in held.offered_options()}
    unknown += sorted({
        f"the option chosen for {tag.replace('-', ' ')} is not recorded"
        for option in held.open_choices() if skill_grants.read(option)
        for tag in [choice_group(json.loads(option["other_tags"] or "[]"), asked=asked)]
    })
    if unknown:
        return None, _reason(unknown)

    trained = class_skills.apply(
        class_slug, json.loads(progression["trained_skills"] or "{}"), skill_grants.archetypes(held)
    )
    given = (trained.get("additional") or 0) + sum(
        len(trained.get(key) or []) for key in ("fixed", "lore", "choice")
    )
    text = background_skills.description(conn, background_slug)
    from_background = background_skills.apply(background_slug, json.loads(background["trained_skills"] or "{}"), text)
    given += len(from_background["fixed"]) + len(from_background["lore"])
    given += background_skills.picks(conn, background_slug, from_background)
    given += len(from_background["lore"]) * _reached(background_skills.RISING.get(background_slug, ()), level)
    given += sum(grant.rank_at(level) for grant in grants) + from_feats + _intelligence(character)
    given += _reached(json.loads(progression["skill_increase_levels"] or "[]"), level)
    given += _reached([at for at, _ in skill_grants.extra_increases(held, grants)], level)
    given += _not_derived(held, class_slug, level)

    spent = sum((character.get("proficiencies") or {}).get(skill, 0) // 2 for skill in m.KNOWN_SKILLS)
    spent += sum(
        (row[1] if len(row) > 1 and isinstance(row[1], int) else 2) // 2
        for row in character.get("lores") or [] if row and row[0]
    )
    if spent <= given:
        return None, None
    return (
        f"The skills and Lores add up to {spent} ranks above untrained (trained counts 1, legendary 4), but the "
        f"recorded class, background, heritage, feats, Intelligence and skill increases give at most {given} by "
        f"level {level}. Either a rank is too high or something that gave one is not recorded."
    ), None


def _reason(unknown: list[str]) -> str:
    return (
        "The number of skill increases and trained skills was not checked against what the character gets: "
        + "; ".join(dict.fromkeys(unknown)) + "."
    )


def _reached(levels: Any, level: int) -> int:
    return sum(at <= level for at in levels)


def _unknown(character: dict[str, Any]) -> list[str]:
    unknown = []
    if character.get("dualClass") or "dual-class" in variants.active(character):
        unknown.append("the character has two classes")
    if not character.get("heritage"):
        unknown.append("no heritage is recorded")
    if not isinstance((character.get("abilities") or {}).get("int"), int):
        unknown.append("no Intelligence is recorded")
    return unknown


def _intelligence(character: dict[str, Any]) -> int:
    """At most how many skills Intelligence has trained: one for each +1, in
    any order. One that began below +0 gained one more on the way up."""
    breakdown = character["abilities"].get("breakdown")
    flaws = breakdown.get("ancestryFlaws") if isinstance(breakdown, dict) else None
    from_zero = isinstance(flaws, list) and not any(str(f).lower() == "int" for f in flaws)
    return max(m.ability_mod(character["abilities"]["int"]), 0) + (not from_zero)


def _feats(
    conn: sqlite3.Connection, character: dict[str, Any], held: passive_traits._Entries, level: int
) -> tuple[int, list[str]]:
    """The most ranks the feats give, and those the rules data doesn't have."""
    by_name = {e["name"].lower(): e for e in held.held.values() if e["pack"] == "feats"}
    total, missing, counted = 0, [], set()

    def ranks(entry: dict[str, Any]) -> int:
        counted.add(entry["id"])
        grants = skill_grants.of_feat(entry["slug"], entry["name"], entry["description"] or "", 1)
        return (
            sum(grant.rank_at(level) for grant in grants)
            + feat_skill_grants.CHOSEN_RAISES.get(entry["slug"], 0)
            + 2 * (entry["slug"] in feat_skill_grants.TEMPORARY)
        )

    for row in character.get("feats") or []:
        if not row or not row[0] or str(row[2] if len(row) > 2 else "").strip().lower() in _NO_FEAT:
            continue
        name = str(row[0]).strip()
        entry = by_name.get(name.lower()) or by_name.get((strip_trailing_parenthetical(name) or name).lower())
        if entry:
            total += ranks(entry)
        elif name in held.unread:
            missing.append(f"{name} is not in the rules data")
    return total + sum(ranks(e) for e in by_name.values() if e["id"] not in counted), missing


def _not_derived(held: passive_traits._Entries, class_slug: str, level: int) -> int:
    """Ranks from the few features `skill_grants.NOT_READ` leaves out: a
    kineticist's skill junctions, at 1st level and at each gate's threshold
    from 5th on, and the two skills of a thaumaturge's tome."""
    junctions = 1 + max(level - 1, 0) // 4 if class_slug == "kineticist" else 0
    tome = any(e["slug"] == "initiate-benefit-tome" for e in held.held.values())
    return junctions + 4 * tome
