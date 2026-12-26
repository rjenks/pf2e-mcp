"""Swapping one earlier choice for another, by the retraining rules.

The rules are Player Core pg. 440, "Retraining" (2e.aonprd.com/Rules.aspx?ID=2447,
and the ingested `actions` entry of that name), plus one sentence on dedication
feats from pg. 215 (Rules.aspx?ID=2128). What they need from a character file is
exactly what a plan has and a snapshot does not: the character as they stood at
the level the original choice was made.
"""

from __future__ import annotations

import copy
import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Literal

from . import additional_feats, build_tools
from . import character as ch
from . import character_replay as replay
from . import pf2e_math as m
from .db import get_connection

_FEAT_SLOTS = {
    "classFeat": "class feat",
    "ancestryFeat": "ancestry feat",
    "generalFeat": "general feat",
    "skillFeat": "skill feat",
    "archetypeFeat": "archetype feat",
}

#: What a choice says about its own pick, and so must not outlive it.
_ABOUT_THE_PICK = ("label", "parameter", "note", "dependsOn", "role")

_TAGS = re.compile(r"@\w+\[[^\]]*\]\{([^}]*)\}|<[^>]+>")
_SENTENCES = re.compile(r"(?<=[.!?])\s+")
#: "can't retrain into or out of this feat", "can't retrain out of it". Not
#: "these feats", which is a dedication describing other feats.
_BARRED = re.compile(r"can't retrain ((?:out of|into)\b(?!(?: \w+)* these)[^.]*)", re.IGNORECASE)
_ONLY_BY = re.compile(r"can retrain out of this feat only\b", re.IGNORECASE)
_FIRST_LEVEL_ONLY = re.compile(r"feat only at 1st level", re.IGNORECASE)


def _sentences(description: str | None) -> list[str]:
    text = _TAGS.sub(lambda tag: tag.group(1) or " ", description or "").replace("’", "'")
    return [" ".join(s.split()).removeprefix("Special ") for s in _SENTENCES.split(text) if s.strip()]


def _retraining_text(description: str | None) -> list[str]:
    return [s for s in _sentences(description) if "retrain" in s.lower()]


def _text_limits(description: str | None, direction: str) -> tuple[list[str], list[str]]:
    """A feat's own sentences against retraining "into" or "out of" it: those
    that forbid it, and those that allow it on a condition only a GM can judge."""
    barred, conditional = [], []
    for sentence in _retraining_text(description):
        match = _BARRED.search(sentence)
        if match and direction in match.group(1):
            excepted = re.search(r"\b(?:unless|without)\b", match.group(1))
            (conditional if excepted else barred).append(sentence)
        elif direction == "out of" and _ONLY_BY.search(sentence):
            conditional.append(sentence)
    return barred, conditional


def _feat(conn: sqlite3.Connection, slug: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, name, level, category, traits, description FROM entries WHERE slug = ? AND pack = 'feats'",
        (slug,),
    ).fetchone()
    return {**dict(row), "traits": json.loads(row["traits"] or "[]")} if row else None


def _find(document: Any, level: int, slot: str, pick: str) -> Any:
    """The plan choice in `slot` at `level` that holds `pick`."""
    held: list[str] = []
    for entry in document.get("plan") or []:
        if entry.get("level") != level:
            continue
        for choice in entry.get("choices") or []:
            if choice.get("slot") != slot:
                continue
            picks = choice.get("pick")
            picks = picks if isinstance(picks, list) else [picks]
            if pick in picks:
                return choice
            held += picks
    found = f"It has {', '.join(map(repr, held))}." if held else "It has no such choice."
    raise ValueError(f"The plan has no {slot} {pick!r} at level {level}. {found}")


def _without(document: dict[str, Any], level: int, slot: str, pick: str) -> dict[str, Any]:
    """The document with that one pick taken out: the character choosing again."""
    document = copy.deepcopy(document)
    choice = _find(document, level, slot, pick)
    if isinstance(choice["pick"], list) and len(choice["pick"]) > 1:
        choice["pick"].remove(pick)
    else:
        for entry in document["plan"]:
            if entry.get("level") == level:
                entry["choices"] = [c for c in entry["choices"] if c is not choice]
    return document


def _swap(choice: Any, old: str, new: str, parameter: str | None, note: str | None, taken: bool) -> None:
    """Replace the pick, moving the old one and its note into `alternatives`,
    which is where the format keeps the history of a retrained slot."""
    history: dict[str, Any] = {"pick": old}
    if isinstance(choice["pick"], list):
        # The rest of the choice is about all of its picks, so it stays.
        choice["pick"][choice["pick"].index(old)] = new
    else:
        choice["pick"] = new
        why = choice.get("note")
        if choice.get("parameter"):
            detail = choice["parameter"]
            detail = ", ".join(detail) if isinstance(detail, list) else detail
            why = f"Taken with {detail}. {why or ''}".strip()
        if why:
            history["note"] = why
        for key in _ABOUT_THE_PICK:
            choice.pop(key, None)
        if parameter:
            choice["parameter"] = parameter
        if note:
            choice["note"] = note
    kept = [a for a in choice.get("alternatives") or [] if a.get("pick") not in (old, new)]
    choice["alternatives"] = [*kept, history]
    if taken:
        choice["status"] = "retrained"


def _fits_slot(
    feat: dict[str, Any], slot: str, state: dict[str, Any], build: dict[str, Any], offered: bool
) -> bool | None:
    """Whether a feat is of the type a slot takes; None when the character may
    have access some other way (Adopted Ancestry, say)."""
    category, traits = feat["category"], set(feat["traits"])
    if slot == "skillFeat":
        return category == "skill"
    if slot == "generalFeat":
        return category in ("general", "skill")
    if slot == "archetypeFeat":
        return "archetype" in traits or offered
    if slot == "classFeat":
        return "archetype" in traits or offered or (category == "class" and build.get("class") in traits)
    if category != "ancestry":
        return False
    return True if traits & {build.get("ancestry"), build.get("heritage")} else None


def _check_leaving(
    conn: sqlite3.Connection, old: dict[str, Any], state: dict[str, Any], problems: list, confirm: list
) -> None:
    """Whether the rules let a character who has `old` give it up."""
    barred, conditional = _text_limits(old["description"], "out of")
    problems += [f"{old['name']}: {s}" for s in barred]
    confirm += [f"{old['name']}: {s}" for s in conditional]
    if "dedication" not in old["traits"]:
        return
    target = old["name"].lower()
    additional = additional_feats.held(conn, state)
    members, possible = [], []
    for row in state["feats"]:
        if build_tools._is_skill_row(row) or row[0].lower() == target:
            continue
        if target in {n.lower() for n in build_tools._feat_prerequisite_names(row[0])}:
            members.append(row[0])
        elif target in build_tools._archetypes_joined(row[0], row[3], additional):
            possible.append(row[0])
    rule = "a dedication can't be retrained while you have any other feats from its archetype (Player Core pg. 215)"
    if members:
        problems.append(f"{old['name']}: {rule}, and the character has {', '.join(members)}.")
    elif possible:
        confirm.append(
            f"{old['name']}: {rule}. {', '.join(possible)} may have been taken as one of its additional feats."
        )


def _check_feat(
    conn: sqlite3.Connection,
    new: dict[str, Any],
    slot: str,
    level: int,
    then: dict[str, Any],
    now: dict[str, Any],
    build: dict[str, Any],
    problems: list,
    confirm: list,
) -> None:
    """Whether `new` could have been taken in this slot at this level. `then` is
    the character at that level, `now` as they are, both without the old pick."""
    name = new["name"]
    offers = additional_feats.for_feat(additional_feats.held(conn, then), new["id"], level)
    fits = _fits_slot(new, slot, then, build, bool(offers))
    if fits is False:
        problems.append(
            f"{name} can't fill {_FEAT_SLOTS[slot]} slot: a feat is replaced with "
            f"another of the same type (its category is {new['category']}, its traits {', '.join(new['traits'])})."
        )
    elif fits is None:
        confirm.append(f"{name} is not on the feat list of the character's own ancestry or heritage.")
    needed = min([new["level"] or 1, *(o["level"] for o in offers)])
    if needed > level:
        problems.append(f"{name} is a level {needed} feat; the choice being replaced was made at level {level}.")
    if level != 1 and any(_FIRST_LEVEL_ONLY.search(s) for s in _sentences(new["description"])):
        problems.append(f"{name} can be taken only at 1st level.")
    if m.has_feat(now, name) and not build_tools._is_repeatable_feat(conn, name):
        problems.append(f"The character already has {name}.")

    result = build_tools.check_prerequisite(then, new["id"])
    unmet = [c["raw_text"] for c in result["checks"] if c["satisfied"] is False]
    unclear = [c["raw_text"] for c in result["checks"] if c["satisfied"] is None]
    if unmet:
        problems.append(f"{name}: prerequisites not met at level {level}: {', '.join(unmet)}.")
    if unclear:
        confirm.append(f"{name}: could not verify the prerequisites at level {level}: {', '.join(unclear)}.")
    if result.get("access"):
        confirm.append(f"{name} has an access requirement: {result['access']}")


def _skill_rank(state: dict[str, Any], skill: str) -> int:
    if skill in m.KNOWN_SKILLS:
        return state["proficiencies"].get(skill, 0)
    return m.lore_rank_value(state, skill)


def _findings(document: dict[str, Any], state: dict[str, Any]) -> dict[str, list[str]]:
    report = build_tools.validate_build(state)
    return {"errors": report["errors"], "warnings": report["warnings"]}


def _new_findings(
    before: dict[int, dict[str, list[str]]], after: dict[int, dict[str, list[str]]], kind: str
) -> list[dict[str, Any]]:
    """Findings the change introduced, each with the levels it holds at. Compared
    with the numbers left out, since many quote the level they were run at."""

    def key(message: str) -> str:
        return re.sub(r"\d+", "#", message)

    found: dict[str, dict[str, Any]] = {}
    for level, report in after.items():
        known = {key(message) for message in before[level][kind]}
        for message in report[kind]:
            if key(message) in known:
                continue
            item = found.setdefault(key(message), {"from_level": level, "message": message})
            item["through_level"] = level
    return list(found.values())


def retrain_choice(
    character: ch.CharacterInput,
    level: int,
    slot: Literal[
        "classFeat", "ancestryFeat", "generalFeat", "skillFeat", "archetypeFeat", "skillIncrease", "skillTraining"
    ],
    old_pick: str,
    new_pick: str,
    parameter: str | None = None,
    note: str | None = None,
    output_path: str | None = None,
) -> dict[str, Any]:
    """Replace one feat, skill increase or skill training chosen at an earlier
    level, if the retraining rules allow it, and report what that breaks.

    Changes one choice. To reach a build that needs several, call it once for
    each, in an order where every step is legal, as the rules themselves have
    it ("you might need to retrain several abilities in sequence").

    The rules checked are those of Player Core pg. 440: the replacement must be
    one the character could have made *when the original was made*, so its level
    and prerequisites are judged against the character replayed to `level`
    without the old pick; a feat is replaced by one of the same type; a skill
    can't come out at a higher rank than the one given up. Also a feat's own
    "you can't retrain out of this feat", and that a dedication can't go while
    other feats of its archetype remain (pg. 215).

    Not covered, because this tool can't judge them: class features such as an
    order or bloodline, which take at least a month and are up to the GM, and a
    spell in a repertoire, which takes a week. Ancestry, heritage, background,
    class and attribute modifiers can't be retrained at all.

    Nothing is written unless `output_path` is given. The old pick and its note
    move into the choice's `alternatives`, and `status` becomes 'retrained' when
    the level has been reached. The new pick's effect on `gear`, `spellcasting`
    and `quickReference` is not worked out; update those by hand.

    Args:
        character: A native character document, or a path to a `.pf2e.yaml` file.
        level: The level the old choice was made at.
        slot: The slot it fills, as the plan records it.
        old_pick: The slug (or lowercase skill or Lore name) to give up.
        new_pick: The slug (or skill or Lore name) to take instead.
        parameter: The option chosen inside the new feat, if it has one.
        note: Why the new pick was made, kept on the choice.
        output_path: Where to save the changed character. May be the file
            passed as `character`, whose comments and key order are kept; any
            other existing file is refused rather than overwritten.

    Returns:
        `legal`, with the reasons against in `problems` (nothing is changed or
        written if there are any) and what a person must decide in `confirm`.
        If legal: `breaks` lists later choices the character can no longer use,
        with the levels that is true at, and `warnings` lesser findings that are
        new. `plan_level` is the changed level; `character` is the whole changed
        document, unless it was saved, when `saved_to` says where. `downtime` is
        null for a level not reached yet, which is only a change of plan.
        `rules_text` quotes what the character's feats say about retraining,
        such as one that makes it faster.
    """
    source = Path(character).expanduser() if isinstance(character, str) else None
    original = ch.load(source) if source else character
    if not ch.is_native(original):
        raise ValueError("character must be a native character document; use build_import_pathbuilder first")
    before = ch.to_plain(original)
    issues = ch.check_structure(before)
    if issues:
        raise ValueError(f"The character file is not well formed: {issues[0]['path']}: {issues[0]['message']}")
    if old_pick == new_pick and not parameter:
        raise ValueError("new_pick is the same as old_pick")
    choice = _find(before, level, slot, old_pick)
    if parameter and (slot not in _FEAT_SLOTS or isinstance(choice["pick"], list)):
        raise ValueError("parameter applies only to a choice holding a single feat")
    target = Path(output_path).expanduser() if output_path else None
    if target:
        if not target.name.endswith(ch.SUFFIX):
            raise ValueError(f"output_path must end in {ch.SUFFIX}, got {target.name!r}")
        if target.exists() and not (source and target.samefile(source)):
            raise ValueError(f"{target} exists and is not the file being changed; not overwriting it")

    current = before["identity"].get("currentLevel") or 1
    taken = level <= current
    now_level = max(level, current)
    top = max(now_level, *(e["level"] for e in before["plan"]))
    problems: list[str] = []
    confirm: list[str] = []
    breaks: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    changed = copy.deepcopy(original)
    _swap(_find(changed, level, slot, old_pick), old_pick, new_pick, parameter, note, taken)
    after = ch.to_plain(changed)
    issues = ch.check_structure(after)
    if issues:
        raise ValueError(f"That change would make the file invalid: {issues[0]['path']}: {issues[0]['message']}")

    conn = get_connection()
    try:
        held = replay.at_level(before, now_level, conn)
        stripped = _without(before, level, slot, old_pick)
        then = replay.at_level(stripped, level, conn)
        states = {n: replay.at_level(after, n, conn) for n in range(level, top + 1)}
        rules_text: list[str] = []
        names = {old_pick, new_pick}
        subject = new_pick

        if slot in _FEAT_SLOTS:
            old, new = _feat(conn, old_pick), _feat(conn, new_pick)
            if new is None:
                raise ValueError(f"No feat with slug {new_pick!r}")
            subject = new["name"]
            if old:
                names.add(old["name"])
            if taken:
                if old:
                    _check_leaving(conn, old, held, problems, confirm)
                barred, conditional = _text_limits(new["description"], "into")
                problems += [f"{new['name']}: {s}" for s in barred]
                confirm += [f"{new['name']}: {s}" for s in conditional]
            _check_feat(
                conn,
                new,
                slot,
                level,
                then,
                replay.at_level(stripped, now_level, conn),
                before["build"],
                problems,
                confirm,
            )
            rules_text += [f"{new['name']}: {s}" for s in _retraining_text(new["description"])]
        else:
            if slot == "skillTraining" and _skill_rank(then, new_pick):
                problems.append(f"The character is already trained in {new_pick} at level {level}.")
            if slot == "skillTraining" and taken and (level > 1 or choice.get("grantedBy")):
                confirm.append(
                    "Player Core pg. 440 covers retraining an initial trained skill selected during "
                    "character creation; it doesn't mention training gained in another way."
                )
            given_up, gained = _skill_rank(held, old_pick), _skill_rank(states[now_level], new_pick)
            if slot == "skillIncrease" and taken and gained > given_up:
                problems.append(
                    f"{new_pick} would become {m.RANK_BY_VALUE.get(gained, 'more than legendary')}, above the "
                    f"rank given up ({old_pick}, {m.RANK_BY_VALUE.get(given_up)}); it has to be equal or lower."
                )
            for n, state in states.items():
                rank = m.RANK_BY_VALUE.get(_skill_rank(state, new_pick))
                if rank and m.skill_rank_legal_at_level(rank, n):
                    continue
                message = (
                    f"{new_pick} would be {rank or 'raised past legendary'} at level {n}"
                    + (f", which requires level {m.SKILL_RANK_MIN_LEVEL[rank]}." if rank else ".")
                    + (" A later increase in it now goes one rank higher." if n > level else "")
                )
                if n <= now_level:
                    problems.append(message)
                else:
                    breaks.append({"from_level": n, "through_level": n, "message": message})
                break
            for entry in after["plan"]:
                for later in entry.get("choices") or []:
                    picks = later["pick"] if isinstance(later["pick"], list) else [later["pick"]]
                    if entry["level"] > level and later["slot"] == "skillTraining" and new_pick in picks:
                        message = f"The training in {new_pick} at level {entry['level']} no longer does anything."
                        warnings.append({"from_level": entry["level"], "through_level": top, "message": message})

        for row in held["feats"]:
            entry = None if build_tools._is_skill_row(row) else conn.execute(
                "SELECT description FROM entries WHERE pack = 'feats' AND name IN (?, ?) COLLATE NOCASE",
                (row[0], m.strip_trailing_parenthetical(row[0]) or row[0]),
            ).fetchone()
            rules_text += [f"{row[0]}: {s}" for s in _retraining_text(entry["description"] if entry else None)]

        result: dict[str, Any] = {
            "legal": not problems,
            "change": {"level": level, "slot": slot, "from": old_pick, "to": new_pick},
            "problems": problems,
            "confirm": confirm,
            "rules_text": list(dict.fromkeys(rules_text)),
        }
        if problems:
            return result

        file_before = ch.validate_document(before, conn)["issues"]
        file_after = ch.validate_document(after, conn)["issues"]
        old_reports = {n: _findings(before, replay.at_level(before, n, conn)) for n in states}
        new_reports = {n: _findings(after, state) for n, state in states.items()}
    finally:
        conn.close()

    # The rank cap on the new skill and the new feat's own prerequisites are
    # reported above, with the reason.
    own = (f"'{subject}' is ", f"'{subject}' prerequisites could not")
    breaks += [b for b in _new_findings(old_reports, new_reports, "errors") if not b["message"].startswith(own)]
    warnings += [w for w in _new_findings(old_reports, new_reports, "warnings") if not w["message"].startswith(own)]
    for issue in file_after:
        if issue not in file_before:
            item = {"path": issue["path"], "message": issue["message"]}
            (breaks if issue["level"] == "error" else warnings).append(item)
    for proficiency, override in (after.get("proficiencyOverrides") or {}).items():
        if old_pick != new_pick and override.get("source") in names - {new_pick}:
            warnings.append(
                {
                    "path": f"/proficiencyOverrides/{proficiency}",
                    "message": f"This rank is attributed to {old_pick!r}, which the plan no longer contains there.",
                }
            )

    result["breaks"] = breaks
    result["warnings"] = warnings
    result["downtime"] = (
        {"days": 7, "note": "Player Core pg. 440. The GM decides whether a teacher or a fee is needed."}
        if taken
        else None
    )
    result["plan_level"] = next(e for e in after["plan"] if e["level"] == level)
    if target:
        result["saved_to"] = str(ch.save(target, changed))
    else:
        result["character"] = after
    return result
