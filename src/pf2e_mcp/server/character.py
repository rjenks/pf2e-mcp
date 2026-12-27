"""The native character format: one YAML file holding a whole character.

A Pathbuilder export records what a character *is* right now. Almost everything
this project actually does with a character is about what they *will be*, or
about *why* a pick was made -- and neither has anywhere to live in that format.
So a character used to be three or four files: the Pathbuilder JSON, a markdown
design document carrying the 1-20 plan and the reasoning, a chronicle sidecar
paired only by filename, and a scatter of per-level snapshot exports. Nothing
linked them and nothing validated any of them.

This module defines the replacement:
`characters/AshKordun-Orc-Cleric/AshKordun.pf2e.yaml` -- one file per
character, schema checked, in a folder holding everything else about them.

The plan is the source of truth
-------------------------------
`plan` is a list of levels, each holding the choices made at that level and the
reasons for them. `identity.currentLevel` says how far along the character
actually is. **Nothing stores the character's state**: their proficiencies,
attributes, Hit Points and feat list at any level are replayed from the plan on
demand (see `at_level`, phase 2). There is deliberately no second copy to
disagree with the first, and asking for the character at 3rd level is the same
operation as asking for them at 20th.

Slugs, not names
----------------
Every reference to rules content is a slug from the `entries` table. Pathbuilder
records names, which is why resolving a build means fuzzy-matching English
strings and why two different things sharing a name is an unfixable ambiguity
there. A slug is exact.

Why YAML, and why ruamel
------------------------
These files carry prose -- backstory, a party introduction, a paragraph on why
one feat beat another -- and JSON's single-line escaped strings make that
unreadable and undiffable. They are also edited by hand *and* written by the
server, so a load/dump cycle that discarded comments and reordered keys would
quietly destroy a player's own annotations the first time a tool touched the
file. `ruamel.yaml` in round-trip mode preserves both.

Validation is two layers
------------------------
`validate_document` runs a structural pass (JSON Schema, in
`character_schema.json`) and then semantic checks that a schema cannot express
-- levels in order and not duplicated, `currentLevel` covered by the plan,
slugs that actually resolve against the rules database. Structural failures are
reported and stop there: there is no point telling someone their feat does not
exist when the real problem is that `plan` is a string.

The same two-layer split is applied to chronicle logs, whose schema was written
first and served to callers but never actually enforced (see
`chronicle.validate_chronicle_log`).
"""

from __future__ import annotations

import copy
import datetime
import functools
import json
import re
import sqlite3
from io import StringIO
from pathlib import Path
from typing import Annotated, Any, Callable

from jsonschema import Draft202012Validator
from pydantic import Field
from referencing import Registry, Resource
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from . import chronicle
from . import level_state
from . import variants

SCHEMA_PATH = Path(__file__).parent / "character_schema.json"

#: Current `schemaVersion` of a character file.
SCHEMA_VERSION = 1

#: The six attributes, in the order sheets print them.
ATTRIBUTES = ("str", "dex", "con", "int", "wis", "cha")

#: Proficiency rank names, in ascending order, indexed by the project's
#: 0/2/4/6/8 convention divided by two.
RANK_NAMES = ("untrained", "trained", "expert", "master", "legendary")

#: Rank name -> the project's numeric convention (Foundry's 0-4 doubled, which
#: is how `proficiencies` values are stored everywhere else in this server).
RANK_VALUES = {name: i * 2 for i, name in enumerate(RANK_NAMES)}

#: Which rules-database pack a choice's `pick` should be found in, by slot.
#: `skillIncrease` and `skillTraining` name skills rather than entries and so
#: are absent; `other` is deliberately unchecked.
_SLOT_PACKS: dict[str, tuple[str, ...]] = {
    "classFeat": ("feats", "class-features"),
    "ancestryFeat": ("feats",),
    "generalFeat": ("feats",),
    "skillFeat": ("feats",),
    "archetypeFeat": ("feats",),
    "subclass": ("class-features",),
    "spell": ("spells",),
}


# --------------------------------------------------------------- YAML I/O


def _yaml() -> YAML:
    """A round-trip YAML handler configured the way these files are written.

    Block style throughout (`default_flow_style=False`) so a diff of a changed
    feat is one line, and a generous line width because wrapping prose at 80
    columns mid-sentence makes the *next* edit's diff touch every line of the
    paragraph.
    """
    yaml = YAML(typ="rt")
    yaml.default_flow_style = False
    yaml.width = 4096
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    return yaml


def load(path: str | Path) -> Any:
    """Read a character file, preserving comments and key order.

    The returned object is a `ruamel` round-trip mapping. It behaves as a dict
    -- and is one, for every purpose in this server -- but carries the
    formatting of the file it came from, so passing it back to `save` writes
    something a person would recognise as their own file.
    """
    path = Path(path).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"No character file at {path}")
    with path.open(encoding="utf-8") as handle:
        return _yaml().load(handle)


def save(path: str | Path, document: Any) -> Path:
    """Write a character file, creating parent directories as needed."""
    return write_text(path, dumps(document))


def write_text(path: str | Path, text: str) -> Path:
    """Write the text of a character file, creating parent directories as needed.

    Writes through a temporary file in the same directory and replaces the
    original only once the write has succeeded. A character file is the single
    copy of everything about that character -- these files are not in version
    control -- so a half-written one is not an acceptable failure mode. A link
    is followed, not replaced by a second copy.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    target = path.resolve()
    tmp = target.with_name(target.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
        tmp.replace(target)
    finally:
        if tmp.exists():
            tmp.unlink()
    return path


def dumps(document: Any) -> str:
    """Serialize a character document to a YAML string."""
    buffer = StringIO()
    _yaml().dump(document, buffer)
    return buffer.getvalue()


def loads(text: str) -> Any:
    """Parse a character document from a YAML string."""
    return _yaml().load(text)


def to_plain(value: Any) -> Any:
    """Strip ruamel's round-trip wrappers, leaving plain dicts, lists and scalars.

    Tool results cross a JSON boundary, and ruamel's comment-carrying subclasses
    do not survive it. Everything returned to a caller goes through here.

    A date becomes its ISO string. YAML reads an unquoted `date: 2026-01-10`
    as a date rather than as text, which JSON cannot carry and the schema,
    which asks for a string, would reject.
    """
    if isinstance(value, dict):
        return {str(k): to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_plain(v) for v in value]
    if isinstance(value, datetime.date):
        return value.isoformat()
    return value


# ---------------------------------------------------------------- schema


@functools.lru_cache(maxsize=1)
def _cached_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text())


def load_schema() -> dict[str, Any]:
    """The JSON Schema describing a character file.

    Reads and parses the file once per process (`_cached_schema`), not on
    every call -- see `chronicle.load_schema`'s docstring for why, and for
    why this returns a copy rather than the cached dict itself.
    """
    return copy.deepcopy(_cached_schema())


@functools.lru_cache(maxsize=1)
def _registry() -> Registry:
    """Both schemas, so the character schema's cross-file `$ref`s resolve.

    `organizedPlay` embeds chronicle entries by referencing
    `chronicle_schema.json`'s `$defs` rather than restating them, which keeps
    one definition of a chronicle sheet for both the embedded and the
    standalone form. Cached alongside the two validators below: building a
    `Registry` re-parses both schema files' `$id`s into `Resource` objects,
    work that does not change between calls any more than the schemas
    themselves do.
    """
    resources = [
        (schema["$id"], Resource.from_contents(schema)) for schema in (load_schema(), chronicle.load_schema())
    ]
    return Registry().with_resources(resources)


def _validator(schema: dict[str, Any]) -> Draft202012Validator:
    """A validator that also enforces `format`, which JSON Schema treats as a
    comment unless a checker is passed: without one, a chronicle's `date`
    accepts any string at all."""
    return Draft202012Validator(
        schema, registry=_registry(), format_checker=Draft202012Validator.FORMAT_CHECKER
    )


@functools.lru_cache(maxsize=1)
def _character_validator() -> Draft202012Validator:
    return _validator(load_schema())


@functools.lru_cache(maxsize=1)
def _chronicle_validator() -> Draft202012Validator:
    return _validator(chronicle.load_schema())


def _pointer(error: Any) -> str:
    """A JSON Pointer naming the field an error is about, for the report."""
    return "/" + "/".join(str(part) for part in error.absolute_path)


def _schema_errors(validator: Draft202012Validator, instance: Any) -> list[dict[str, Any]]:
    """Run `validator` over `instance` and shape every error the way a caller
    fixing a file needs: level, code, message, plus a `path` naming the
    offending field -- the same shape `chronicle._issue` uses, and shared by
    `check_structure` and `check_chronicle_structure` since validating a
    document against a schema and reporting what came back is one operation,
    not two independently-written copies of it."""
    return [
        {
            "level": "error",
            "code": "schema",
            "path": _pointer(error) or "/",
            "message": error.message,
        }
        for error in sorted(validator.iter_errors(instance), key=lambda e: list(e.absolute_path))
    ]


def check_structure(document: Any) -> list[dict[str, Any]]:
    """Validate a document against the schema. Returns findings, never raises."""
    return _schema_errors(_character_validator(), to_plain(document))


def check_chronicle_structure(log: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate a standalone chronicle log against its own schema.

    `validate_chronicle_log` runs this before its own checks, which read the
    log with `.get(...) or {}` and so would absorb a shape error: a malformed
    file is reported as malformed rather than as a ledger that does not add up.
    """
    return _schema_errors(_chronicle_validator(), log)


# ------------------------------------------------------------- semantics


def _issue(level: str, code: str, path: str, message: str) -> dict[str, Any]:
    return {"level": level, "code": code, "path": path, "message": message}


def _plan_levels(document: dict[str, Any]) -> list[int]:
    return [entry.get("level") for entry in document.get("plan") or []]


def _check_plan_shape(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Levels ascending, not repeated, and covering where the character is."""
    issues: list[dict[str, Any]] = []
    levels = _plan_levels(document)

    seen: set[int] = set()
    for index, level in enumerate(levels):
        if level in seen:
            issues.append(
                _issue(
                    "error",
                    "duplicate_level",
                    f"/plan/{index}",
                    f"Level {level} appears more than once in the plan.",
                )
            )
        seen.add(level)

    if levels != sorted(levels):
        issues.append(
            _issue(
                "error",
                "plan_order",
                "/plan",
                "Plan levels are not in ascending order.",
            )
        )

    current = (document.get("identity") or {}).get("currentLevel")
    if isinstance(current, int):
        missing = [n for n in range(1, current + 1) if n not in seen]
        if missing:
            issues.append(
                _issue(
                    "warning",
                    "plan_gap",
                    "/plan",
                    f"The character is level {current} but the plan has no entry for "
                    f"level{'s' if len(missing) > 1 else ''} "
                    f"{', '.join(str(n) for n in missing)}. Their state at the "
                    f"current level cannot be fully derived.",
                )
            )
    return issues


def _check_boost_sources(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Two boosts from one source may never go to the same attribute.

    This is the rule most often got wrong, in both directions: an ancestry's
    fixed pair and its free boost are one source, and so are a background's
    named-or-free pair. Boosts from different sources may share an attribute.
    Also flags a level's four free boosts overlapping, more than one class
    boost, two flaws in one attribute, and boosts recorded at a level that has
    none.
    """
    issues: list[dict[str, Any]] = []
    gradual = variants.GRADUAL_BOOSTS in variants.rule_set((document.get("build") or {}).get("variantRules"))
    set_boosts: dict[tuple[int, ...], list[str]] = {group: [] for group in variants.GRADUAL_BOOST_SETS}
    for index, entry in enumerate(document.get("plan") or []):
        boosts = entry.get("attributeBoosts")
        if not boosts:
            continue
        level = entry.get("level")
        path = f"/plan/{index}/attributeBoosts"

        ancestry = boosts.get("ancestry") or {}
        combined = list(ancestry.get("boosts") or []) + list(ancestry.get("free") or [])
        for group, values in (
            ("ancestry", combined),
            ("background", list(boosts.get("background") or [])),
            ("free", list(boosts.get("free") or [])),
        ):
            duplicates = {v for v in values if values.count(v) > 1}
            if duplicates:
                issues.append(
                    _issue(
                        "error",
                        "same_source_boost",
                        f"{path}/{group}",
                        f"{', '.join(sorted(duplicates))} boosted twice by the same "
                        f"source ({group}). A single source's boosts must go to "
                        f"different attributes.",
                    )
                )

        if len(boosts.get("class") or []) > 1:
            issues.append(
                _issue(
                    "error",
                    "class_boost_count",
                    f"{path}/class",
                    "A class grants one attribute boost, to its key attribute.",
                )
            )
        flaws = list(ancestry.get("flaw") or [])
        repeated = sorted({flaw for flaw in flaws if flaws.count(flaw) > 1})
        if repeated:
            issues.append(
                _issue(
                    "error",
                    "repeated_flaw",
                    f"{path}/ancestry/flaw",
                    f"More than one flaw applied to {', '.join(repeated)}; an attribute "
                    f"can take only one, voluntary flaws included.",
                )
            )

        allowed_levels = variants.GRADUAL_BOOST_LEVELS if gradual else variants.BOOST_LEVELS
        if level not in allowed_levels and boosts.get("free"):
            issues.append(
                _issue(
                    "error",
                    "boosts_off_milestone",
                    f"{path}/free",
                    f"Free attribute boosts recorded at level {level}; they are "
                    + (
                        "granted at 1st level and once at each level in the gradual "
                        "boost sets (2-5, 7-10, 12-15 and 17-20)."
                        if gradual
                        else "granted only at 1st, 5th, 10th, 15th and 20th."
                    ),
                )
            )
        if gradual and level != 1 and level in allowed_levels:
            chosen = list(boosts.get("free") or [])
            if len(chosen) > 1:
                issues.append(
                    _issue(
                        "error",
                        "gradual_boost_count",
                        f"{path}/free",
                        f"Gradual Attribute Boosts grant only one free attribute " f"boost at level {level}.",
                    )
                )
            group = next(group for group in set_boosts if level in group)
            set_boosts[group].extend(chosen)
        if level != 1 and (ancestry or boosts.get("background") or boosts.get("class")):
            issues.append(
                _issue(
                    "error",
                    "creation_boosts_off_level_one",
                    path,
                    f"Ancestry, background or class boosts recorded at level "
                    f"{level}; those are applied once, at character creation.",
                )
            )
    if gradual:
        for group, chosen in set_boosts.items():
            duplicates = sorted({attribute for attribute in chosen if chosen.count(attribute) > 1})
            if duplicates:
                issues.append(
                    _issue(
                        "error",
                        "gradual_boost_repeat",
                        "/plan",
                        f"Gradual Attribute Boosts repeat {', '.join(duplicates)} "
                        f"within the level-{group[0]}-{group[-1]} boost set.",
                    )
                )
    return issues


def _check_languages(document: dict[str, Any], conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every Intelligence increase owes a language, and they are easy to miss.

    Player Core p. 29 grants "an additional skill and language" whenever a
    boost raises the Intelligence modifier. The skill half is visible -- it is
    a `skillTraining` in the plan -- while the language half has historically
    been invisible, which is exactly why a character ends up short. Counted,
    not judged: which language is a player's choice, and an ancestry's own
    grants are checked only for how many, since heritages and feats can add to
    them.
    """
    from . import character_replay
    from . import pf2e_math as m

    plan = document.get("plan") or []
    current = (document.get("identity") or {}).get("currentLevel") or 1
    issues: list[dict[str, Any]] = []

    gains = character_replay.int_gain_levels(plan, current)
    for level in gains:
        index = next((i for i, e in enumerate(plan) if e.get("level") == level), None)
        if index is None:
            continue
        taken = character_replay._language_taken_at(plan, level)
        if not taken:
            issues.append(
                _issue(
                    "warning",
                    "unspent_language",
                    f"/plan/{index}/choices",
                    f"The Intelligence modifier rises at level {level}, which grants "
                    f"a skill and a language. No 'language' choice is recorded here.",
                )
            )

    ancestry = (document.get("build") or {}).get("ancestry")
    if not ancestry:
        return issues
    row = conn.execute(
        "SELECT raw_json FROM entries WHERE slug = ? AND pack = 'ancestries'",
        (ancestry,),
    ).fetchone()
    if not row:
        return issues
    system = json.loads(row["raw_json"]).get("system") or {}
    expected = len((system.get("languages") or {}).get("value") or [])
    expected += int((system.get("additionalLanguages") or {}).get("count") or 0)
    # A positive Intelligence modifier at 1st level buys languages too, and
    # those belong in `build.languages` with the ancestry's own.
    scores = character_replay._replay_attributes(plan, 1)[0]
    expected += max(0, m.ability_mod(scores.get("int", 10)))

    recorded = len((document.get("build") or {}).get("languages") or [])
    if recorded < expected:
        issues.append(
            _issue(
                "warning",
                "missing_starting_languages",
                "/build/languages",
                f"{recorded} language(s) recorded, but the ancestry and a starting "
                f"Intelligence modifier grant {expected} at 1st level.",
            )
        )
    return issues


def _check_apex(document: dict[str, Any], conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """An apex item whose bonus can't be counted, or whose Intelligence bonus
    leaves a skill or language to record."""
    from . import apex, character_replay

    level = (document.get("identity") or {}).get("currentLevel") or 1
    scores = character_replay._replay_attributes(document.get("plan") or [], level)[0]
    return [
        _issue("warning", "apex_item", "/gear/carried", note) for note in apex.apply(conn, document, scores)[2]
    ]


def _check_item_choices(document: dict[str, Any], conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """A gear item's `parameter` that isn't one of the options the item has."""
    from . import item_choices

    issues = []
    for index, item in enumerate((document.get("gear") or {}).get("carried") or []):
        if not (said := item_choices.recorded(item)):
            continue
        row = conn.execute(
            "SELECT name, raw_json FROM entries WHERE pack = 'equipment' AND slug = ?", (item.get("item"),)
        ).fetchone()
        choices = item_choices.options(item["item"], json.loads(row["raw_json"])["system"]) if row else {}
        allowed = tuple(dict.fromkeys(option for options in choices.values() for option in options))
        if allowed and (wrong := [text for text in said if not item_choices.pick(allowed, [text])]):
            issues.append(_issue(
                "warning", "item_choice", f"/gear/carried/{index}/parameter",
                f"{', '.join(map(repr, wrong))} can't be chosen in {row['name']}: {', '.join(map(repr, allowed))}.",
            ))
    return issues


def _resolve_slugs(document: dict[str, Any], conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every slug in the file resolves to a real rules entry.

    A slug that does not resolve is the failure mode this format exists to make
    visible: under the old name-matching approach it degraded into a silent
    fuzzy match onto something else. Reported as an error for build content and
    as a warning for gear, where free text is legitimate on the wishlist.

    Every slug the whole document references is collected first and resolved
    with one `IN (...)` query, rather than one `SELECT` per slug encountered
    while walking the document -- confirmed live, a realistic level 13-20
    character triggers 90-130+ individual round trips per validation this
    way, including a repeat round trip for the same slug referenced more than
    once (a rune reused across several items, say).
    """
    checks: list[tuple[Any, str, tuple[str, ...] | None, str]] = []

    def check(slug: Any, path: str, packs: tuple[str, ...] | None, level: str = "error") -> None:
        checks.append((slug, path, packs, level))

    build = document.get("build") or {}
    for field, packs in (
        ("ancestry", ("ancestries",)),
        ("heritage", ("heritages",)),
        ("mixedAncestry", ("ancestries",)),
        ("background", ("backgrounds",)),
        ("class", ("classes",)),
        ("deity", ("deities",)),
    ):
        check(build.get(field), f"/build/{field}", packs)

    for tag, value in (build.get("subclasses") or {}).items():
        picks = value if isinstance(value, list) else [value]
        for i, pick in enumerate(picks):
            suffix = f"/{i}" if isinstance(value, list) else ""
            check(pick, f"/build/subclasses/{tag}{suffix}", ("class-features",))

    for index, entry in enumerate(document.get("plan") or []):
        for c_index, choice in enumerate(entry.get("choices") or []):
            slot = choice.get("slot")
            packs = _SLOT_PACKS.get(slot)
            if packs is None:
                continue
            picks = choice.get("pick")
            picks = picks if isinstance(picks, list) else [picks]
            for p_index, pick in enumerate(picks):
                suffix = f"/{p_index}" if isinstance(choice.get("pick"), list) else ""
                check(pick, f"/plan/{index}/choices/{c_index}/pick{suffix}", packs)
        for a_index, slug in enumerate(entry.get("automatic") or []):
            check(slug, f"/plan/{index}/automatic/{a_index}", None, level="warning")

    for index, item in enumerate((document.get("gear") or {}).get("carried") or []):
        check(item.get("item"), f"/gear/carried/{index}/item", ("equipment",), level="warning")
        for r_index, rune in enumerate(item.get("runes") or []):
            check(rune, f"/gear/carried/{index}/runes/{r_index}", ("equipment",), level="warning")
        if item.get("runesFrom"):
            check(item["runesFrom"], f"/gear/carried/{index}/runesFrom", ("equipment",), level="warning")
        for o_index, rune in enumerate(item.get("ownRunes") or []):
            check(rune, f"/gear/carried/{index}/ownRunes/{o_index}", ("equipment",), level="warning")

    for l_index, entry in enumerate(document.get("ledger") or []):
        item = entry.get("item")
        if item:
            check(item, f"/ledger/{l_index}/item", ("equipment",), level="warning")

    spellcasting = document.get("spellcasting") or {}
    for e_index, entry in enumerate(spellcasting.get("entries") or []):
        for key in ("spells", "spellbook"):
            for rank, spells in (entry.get(key) or {}).items():
                for s_index, slug in enumerate(spells or []):
                    check(slug, f"/spellcasting/entries/{e_index}/{key}/{rank}/{s_index}", ("spells",))
    for f_index, slug in enumerate(spellcasting.get("focusSpells") or []):
        check(slug, f"/spellcasting/focusSpells/{f_index}", ("spells",))

    slugs = {slug for slug, _, _, _ in checks if isinstance(slug, str)}
    packs_by_slug: dict[str, set[str]] = {}
    if slugs:
        placeholders = ",".join("?" * len(slugs))
        rows = conn.execute(
            f"SELECT slug, pack FROM entries WHERE slug IN ({placeholders})",
            tuple(slugs),
        ).fetchall()
        for row in rows:
            packs_by_slug.setdefault(row["slug"], set()).add(row["pack"])

    issues: list[dict[str, Any]] = []
    for slug, path, packs, level in checks:
        if not isinstance(slug, str):
            continue
        existing = packs_by_slug.get(slug)
        if existing and (packs is None or existing & set(packs)):
            continue
        hint = ""
        if packs and existing:
            hint = (
                " It exists, but not as "
                + ("a " + packs[0].rstrip("s") if len(packs) == 1 else "one of " + ", ".join(packs))
                + "."
            )
        issues.append(
            _issue(
                level,
                "unknown_slug",
                path,
                f"No rules entry with slug {slug!r}.{hint}",
            )
        )
    return issues


def _check_level_states(document: dict[str, Any], conn: sqlite3.Connection | None) -> list[dict[str, Any]]:
    """The gear and spells that a level of the plan records, checked as if the
    character were at that level."""
    issues = []
    current = (document.get("identity") or {}).get("currentLevel") or 1
    for index, entry in level_state.recorded(document):
        if entry["level"] == current:
            issues += [
                _issue(
                    "warning", "level_state_unused", f"/plan/{index}/{block}/{part}",
                    f"The character is at level {current} now, so the document's own `{block}` counts and not this. "
                    f"Move it there if it is right, or delete it.",
                )
                for block in level_state.PARTS for part, value in (entry.get(block) or {}).items()
                if value != (document.get(block) or {}).get(part)
            ]
            continue
        then = level_state.as_of(document, entry["level"])
        found = _check_containers(then)
        if conn is not None:
            found += _resolve_slugs(then, conn) + _check_item_choices(then, conn)
            if not any(i["level"] == "error" for i in found):
                found += _check_spell_lists(then, conn)
        issues += [
            {**issue, "path": f"/plan/{index}{issue['path']}"} for issue in found
            if (at := issue["path"].split("/")[1:3])[0] in level_state.PARTS and at[-1] in (entry.get(at[0]) or {})
        ]
    return issues


def _check_containers(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Every item's `container` is something the character carries. One that
    isn't is counted as loose, so its Bulk would be too high without a word."""
    items = (document.get("gear") or {}).get("carried") or []
    owned = {item.get("item") for item in items}
    return [
        _issue(
            "warning",
            "container_not_carried",
            f"/gear/carried/{index}/container",
            f"{item['container']!r} is not the `item` of anything carried, so this counts as loose.",
        )
        for index, item in enumerate(items)
        if item.get("container") and item["container"] not in owned
    ]


def _check_mixed_heritage(document: dict[str, Any]) -> list[dict[str, Any]]:
    """`mixedAncestry` belongs to a custom mixed heritage, which is "for an
    ancestry other than elf or orc" (Player Core pg. 82, AoN Rules.aspx?ID=2093)."""
    build = document.get("build") or {}
    ancestry = build.get("mixedAncestry")
    if not ancestry:
        return []
    own = {"elf": "aiuvarin", "orc": "dromaar"}.get(ancestry)
    if build.get("heritage") != "custom-mixed-heritage":
        message = "Only the heritage 'custom-mixed-heritage' is tied to an ancestry, so this does nothing."
    elif own:
        message = f"A custom mixed heritage can't be tied to {ancestry!r}: that is the heritage {own!r}."
    elif ancestry == build.get("ancestry"):
        message = "This is the character's own ancestry; a mixed heritage is tied to another one."
    else:
        return []
    return [_issue("warning", "mixed_ancestry", "/build/mixedAncestry", message)]


def _check_dependencies(document: dict[str, Any]) -> list[dict[str, Any]]:
    """A choice's `dependsOn` must name picks the plan actually contains.

    Two ways this goes wrong, both of which quietly invalidate the reason a
    pick is in the build. The named pick may not be in the plan at all --
    usually because it was retrained away and the choice that existed to serve
    it was left behind. Or it may be taken *later* than the choice depending on
    it, which is the ordering error a prose note can state without anyone
    noticing it is impossible.
    """
    issues: list[dict[str, Any]] = []
    at_level: dict[str, int] = {}
    for entry in document.get("plan") or []:
        level = entry.get("level")
        for choice in entry.get("choices") or []:
            picks = choice.get("pick")
            for pick in (picks if isinstance(picks, list) else [picks]):
                if isinstance(pick, str) and isinstance(level, int):
                    at_level.setdefault(pick, level)

    for index, entry in enumerate(document.get("plan") or []):
        level = entry.get("level")
        for c_index, choice in enumerate(entry.get("choices") or []):
            for d_index, needed in enumerate(choice.get("dependsOn") or []):
                path = f"/plan/{index}/choices/{c_index}/dependsOn/{d_index}"
                if needed not in at_level:
                    issues.append(
                        _issue(
                            "warning",
                            "dangling_dependency",
                            path,
                            f"This choice depends on {needed!r}, which the plan does "
                            f"not contain. If it was retrained away, this choice may "
                            f"no longer have a reason to be here.",
                        )
                    )
                elif isinstance(level, int) and at_level[needed] > level:
                    issues.append(
                        _issue(
                            "error",
                            "dependency_ordering",
                            path,
                            f"This choice at level {level} depends on {needed!r}, "
                            f"which is not taken until level {at_level[needed]}.",
                        )
                    )
    return issues


def _check_skill_grants(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Check provenance recorded for non-increase skill training choices."""
    issues: list[dict[str, Any]] = []
    feat_levels: dict[str, int] = {}
    # What `build` records is not a plan choice, so each is a valid source in its
    # own right: "skilled-human" trains a chosen skill, and a background or
    # subclass option gives another for one already trained. When a subclass
    # option was gained is replay's to say. So is an apex item that raises
    # Intelligence, and nothing records when gear was bought.
    build = document.get("build") or {}
    for source in [build.get(k) for k in ("heritage", "class", "background")] + [
        pick
        for picks in (build.get("subclasses") or {}).values()
        for pick in (picks if isinstance(picks, list) else [picks])
    ] + [item.get("item") for item in (document.get("gear") or {}).get("carried") or []]:
        if isinstance(source, str):
            feat_levels[source] = 1
    for _, entry in level_state.recorded(document):
        for item in (entry.get("gear") or {}).get("carried") or []:
            feat_levels.setdefault(item["item"], entry["level"])
    for entry in document.get("plan") or []:
        level = entry.get("level")
        if not isinstance(level, int):
            continue
        for choice in entry.get("choices") or []:
            if choice.get("slot") not in {
                "classFeat",
                "ancestryFeat",
                "generalFeat",
                "skillFeat",
                "archetypeFeat",
                "other",
            }:
                continue
            picks = choice.get("pick")
            for pick in picks if isinstance(picks, list) else [picks]:
                if isinstance(pick, str):
                    feat_levels.setdefault(pick, level)

    for index, entry in enumerate(document.get("plan") or []):
        level = entry.get("level")
        if not isinstance(level, int):
            continue
        boosts = entry.get("attributeBoosts") or {}
        has_int_boost = any(
            "int" in (values or [])
            for values in (
                boosts.get("background"),
                boosts.get("class"),
                boosts.get("free"),
            )
        )
        for c_index, choice in enumerate(entry.get("choices") or []):
            if choice.get("slot") != "skillTraining":
                continue
            source = choice.get("grantedBy")
            if not source:
                continue
            path = f"/plan/{index}/choices/{c_index}/grantedBy"
            if source == "intelligence":
                if not has_int_boost:
                    issues.append(
                        _issue(
                            "warning",
                            "stale_skill_grant",
                            path,
                            f"This skill training at level {level} is attributed to "
                            "Intelligence, but that level has no Intelligence boost.",
                        )
                    )
            elif source not in feat_levels:
                issues.append(
                    _issue(
                        "warning",
                        "stale_skill_grant",
                        path,
                        f"This skill training is attributed to {source!r}, but the "
                        "character has nothing by that name.",
                    )
                )
            elif feat_levels[source] > level:
                issues.append(
                    _issue(
                        "error",
                        "skill_grant_before_source",
                        path,
                        f"This skill training at level {level} is attributed to "
                        f"{source!r}, which is not taken until level {feat_levels[source]}.",
                    )
                )
    return issues


def _check_overrides(document: dict[str, Any]) -> list[dict[str, Any]]:
    """A proficiency override must name a plausible proficiency."""
    issues: list[dict[str, Any]] = []
    known = set(RANK_NAMES)
    for name, override in (document.get("proficiencyOverrides") or {}).items():
        rank = (override or {}).get("rank")
        if rank not in known:
            issues.append(
                _issue(
                    "error",
                    "bad_rank",
                    f"/proficiencyOverrides/{name}/rank",
                    f"{rank!r} is not a proficiency rank.",
                )
            )
    return issues


def _check_spell_picks(document: dict[str, Any]) -> list[dict[str, Any]]:
    """`spell` choices that reach no spellcasting entry, and so no sheet."""
    from . import character_replay

    missing, entry = character_replay.spells_not_in_an_entry(document)
    return [] if entry is not None else [
        _issue(
            "warning", "spell_not_in_entry", f"/plan/{i}/choices/{j}/pick",
            f"No spellcasting entry has {slug!r}, so the character doesn't have it. "
            f"{character_replay.SPELL_PICK_ADVICE}",
        )
        for i, j, _, slug in missing
    ]


def _spell_rows(conn: sqlite3.Connection, slugs: set[str]) -> dict[str, sqlite3.Row]:
    return {
        row["slug"]: row for row in conn.execute(
            f"SELECT id, slug, name, pack, type, traits, level, raw_json FROM entries "
            f"WHERE pack = 'spells' AND slug IN ({','.join('?' * len(slugs))})", tuple(slugs),
        )
    }


def _check_spell_lists(document: dict[str, Any], conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Each spell prepared, in a repertoire or in a `spellbook` is on its
    tradition's list (an elementalist's on the elemental one), those of a book
    are at a rank they can have, and what is prepared is in the book. A spell that an option of the character's gives
    them, such as a patron's, can be on another list and needs no book."""
    from . import access, character_replay, elemental_list

    issues = []
    grants = None
    # Finding out what is granted takes a replay, which most documents don't need.
    recorded = json.dumps([document["build"], document.get("plan")])
    elementalist = elemental_list.FEATURE in recorded or "elementalist-dedication" in recorded

    def read_grants() -> access.CharacterGrants:
        nonlocal grants
        if grants is None:
            grants = access.CharacterGrants(conn, character_replay.at_level(document, None, conn))
        return grants

    def given(row: sqlite3.Row) -> bool:
        return read_grants().covers(dict(row), slotted=True)

    def elemental(tradition: str) -> elemental_list.ElementalList | None:
        found = read_grants().elemental_list() if elementalist else None
        return found if found and found.replaces(tradition) else None

    def off_list(row: sqlite3.Row, tradition: str) -> bool:
        # One of no tradition is a focus spell or a psi cantrip.
        traditions = json.loads(row["raw_json"])["system"]["traits"].get("traditions")
        if not traditions:
            return False
        own = elemental(tradition)
        listed = own.with_it(row) or own.in_curriculum(row) if own else tradition in traditions
        return not (listed or given(row) or read_grants().opens_other_lists())

    def list_name(tradition: str) -> str:
        return "elemental" if elemental(tradition) else tradition

    for index, entry in enumerate((document.get("spellcasting") or {}).get("entries") or []):
        if entry["type"] in ("innate", "focus"):
            continue
        slugs = {slug for listed in (entry.get("spells") or {}).values() for slug in listed or []}
        # What is in the book too is reported there.
        slugs -= {slug for listed in (entry.get("spellbook") or {}).values() for slug in listed or []}
        rows = _spell_rows(conn, slugs)
        issues += [
            _issue(
                "warning", "spell_tradition", f"/spellcasting/entries/{index}/spells/{rank}/{i}",
                f"{rows[slug]['name']} isn't on the {list_name(entry['tradition'])} spell list, and nothing on record "
                f"gives it, so {entry['name']!r} can't have it.",
            )
            for rank, listed in sorted((entry.get("spells") or {}).items(), key=lambda kv: int(kv[0]))
            for i, slug in enumerate(listed or [])
            if slug in rows and off_list(rows[slug], entry["tradition"])
            and not read_grants().possible_source(dict(rows[slug]), slotted=True)
        ]

    for index, entry in enumerate((document.get("spellcasting") or {}).get("entries") or []):
        book = {int(rank): slugs or [] for rank, slugs in (entry.get("spellbook") or {}).items()}
        if not any(book.values()):
            continue
        path, name = f"/spellcasting/entries/{index}", entry["name"]
        if entry["type"] in ("innate", "focus"):
            issues.append(_issue(
                "warning", "spellbook_unused", f"{path}/spellbook",
                f"{name!r} is of type {entry['type']}, which prepares nothing from a book.",
            ))
            continue
        prepared = {int(rank): slugs or [] for rank, slugs in (entry.get("spells") or {}).items()}
        slugs = {slug for ranks in (book, prepared) for listed in ranks.values() for slug in listed}
        rows = _spell_rows(conn, slugs)
        lowest: dict[str, int] = {}
        for rank, listed in sorted(book.items()):
            for i, slug in enumerate(listed):
                if not (row := rows.get(slug)):
                    continue
                at = f"{path}/spellbook/{rank}/{i}"
                own = 0 if "cantrip" in json.loads(row["traits"] or "[]") else row["level"] or 1
                if rank < own or own == 0 < rank:
                    issues.append(_issue(
                        "warning", "spellbook_rank", at,
                        f"{row['name']} is {'a cantrip' if own == 0 else f'a rank {own} spell'}, so it can't be in "
                        f"the spellbook of {name!r} at rank {rank}.",
                    ))
                if slug in lowest:
                    issues.append(_issue(
                        "warning", "spellbook_duplicate", at, f"The spellbook of {name!r} has {row['name']} twice.",
                    ))
                lowest.setdefault(slug, rank)
                if off_list(row, entry["tradition"]):
                    issues.append(_issue(
                        "warning", "spellbook_tradition", at,
                        f"{row['name']} isn't on the {list_name(entry['tradition'])} spell list, and nothing on "
                        f"record gives it, so it can't be in the spellbook of {name!r}.",
                    ))
        if entry["type"] != "prepared":
            continue  # a book that supplements a repertoire
        for rank, listed in sorted(prepared.items()):
            for i, slug in enumerate(listed):
                if (row := rows.get(slug)) and lowest.get(slug, 11) > rank and not given(row):
                    issues.append(_issue(
                        "warning", "prepared_not_in_spellbook", f"{path}/spells/{rank}/{i}",
                        f"{name!r} has {row['name']} prepared, but its spellbook doesn't have it.",
                    ))
    return issues


def _check_subclass(document: dict[str, Any], conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Subclass options are under their own choice-group tag, belong to the
    class and are all there, so is what a background, heritage, feature or feat
    leaves to the player, and `build.keyAttribute` is one that the class
    and subclass offer."""
    from . import character_replay

    derivation = character_replay.at_level(document, None, conn)["_derivation"]
    issues = [
        _issue("warning", f["code"], f["path"], f["message"])
        for f in [*derivation["subclass_findings"], *derivation["choice_findings"]]
    ]
    note = derivation["key_attribute_note"] if document["build"].get("keyAttribute") else None
    return issues + ([_issue("warning", "key_attribute", "/build/keyAttribute", note)] if note else [])


def _check_override_derivation(document: dict[str, Any], conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Overrides the plan has caught up with, disagrees with or never reads."""
    from . import character_replay

    if not document.get("proficiencyOverrides"):
        return []
    derivation = character_replay.at_level(document, 20, conn)["_derivation"]
    return [
        _issue("warning", f"{kind}_override", f"/proficiencyOverrides/{name}", message)
        for kind, message in (
            ("redundant", "The plan already gives this rank without the override, which can be deleted."),
            ("contradicting", "The plan already gives a higher rank than this, and the higher one is used."),
            ("unknown", "This is not the name of a proficiency, so nothing uses it."),
        )
        for name in derivation[f"{kind}_overrides"]
    ]


def _check_organized_play(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Cross-check the Organized Play block against the build it now lives with.

    Worth doing precisely because it was impossible before: the chronicle log
    used to be a separate file that no code path ever read alongside the
    character, so a ledger implying 5th level while the build said 3rd went
    unnoticed indefinitely.
    """
    issues: list[dict[str, Any]] = []
    op = document.get("organizedPlay")
    if not op:
        return issues

    identity = document.get("identity") or {}
    current = identity.get("currentLevel")
    starting = op.get("startingLevel", 1)
    if isinstance(current, int) and isinstance(starting, int) and current < starting:
        issues.append(
            _issue(
                "error",
                "level_below_start",
                "/identity/currentLevel",
                f"The character is recorded at level {current} but was created at "
                f"level {starting}. A character cannot be below their starting level.",
            )
        )

    entries = op.get("chronicles") or []
    if entries:
        highest = max((e.get("characterLevel") or 0) for e in entries)
        if isinstance(current, int) and highest > current:
            issues.append(
                _issue(
                    "warning",
                    "chronicle_above_level",
                    "/organizedPlay/chronicles",
                    f"A chronicle records play at level {highest}, above the "
                    f"character's recorded level of {current}.",
                )
            )

        # "Characters advance 1 level for every 12 XP they earn. Characters who
        # are eligible to level up must do so immediately" (Guide to Organized
        # Play 8.01, Leveling Up). XP counts from 0 at whatever level the
        # character began. Slow advancement, chosen for each adventure, halves
        # what a chronicle awards and so is already in the total; the Guide has
        # no faster one.
        xp = (entries[-1].get("xp") or {}).get("end")
        if isinstance(current, int) and isinstance(starting, int) and current >= starting and xp is not None:
            earned = chronicle.level_for_xp(xp, starting)
            if earned != current:
                issues.append(
                    _issue(
                        "warning",
                        "level_disagrees_with_xp",
                        "/identity/currentLevel",
                        f"The character is recorded at level {current}, but the chronicles come to "
                        f"{xp:g} XP, which for a character created at level {starting} is level {earned} "
                        f"({chronicle.XP_PER_LEVEL} XP a level). Correct the level, or add the chronicles "
                        f"that are missing.",
                    )
                )

        # The ledger is the authority on money: every chronicle's award and
        # every purchase runs through it, and the running balance is derived
        # from it rather than from the coins written on a sheet. `gear.currency`
        # is a convenience copy of that balance and has no independent source,
        # so the two silently drifting apart is the only way it can be wrong.
        ledger = (entries[-1].get("currency") or {}).get("end")
        coins = (document.get("gear") or {}).get("currency")
        if ledger is not None and coins is not None:
            purse_cp = (
                chronicle.to_cp(coins.get("pp", 0) * 10)
                + chronicle.to_cp(coins.get("gp", 0))
                + round(coins.get("sp", 0) * 10)
                + coins.get("cp", 0)
            )
            ledger_cp = chronicle.to_cp(ledger)
            if purse_cp != ledger_cp:
                issues.append(
                    _issue(
                        "warning",
                        "currency_disagrees_with_ledger",
                        "/gear/currency",
                        f"Coins on hand come to {chronicle.format_currency(purse_cp)}, "
                        f"but the chronicle ledger ends at "
                        f"{chronicle.format_currency(ledger_cp)}. The ledger is the "
                        f"authority; update the purse to match it.",
                    )
                )
    return issues


def _check_chronicles(document: dict[str, Any], conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """What `pfs_validate_chronicle` finds in the chronicles of the document: a
    ledger or a chain of them that does not add up, an unknown adventure,
    awards that differ from the Guide's."""
    op = document.get("organizedPlay")
    if not op:
        return []
    log = embedded_log(op, (document.get("identity") or {}).get("name"))
    return [
        _issue(
            issue["level"],
            issue["code"],
            "/organizedPlay" + ("" if issue["chronicle"] is None else f"/chronicles/{issue['chronicle']}"),
            issue["message"],
        )
        for issue in chronicle.validate_chronicle_log(log, conn)["issues"]
    ]


def _check_ledger(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Cross-check the gold journal against the purse it is supposed to explain.

    The same shape as `_check_organized_play`'s currency check, generalised for
    a character with no PFS chronicle chain: `ledger` is the authority on
    money, and `gear.currency` is a convenience copy of what it sums to. The
    two silently drifting apart -- a hand-edited purse that no longer matches
    its own history -- is the one way this can be wrong, and precisely the
    failure mode keeping a ledger at all exists to catch.
    """
    issues: list[dict[str, Any]] = []
    ledger = document.get("ledger") or []
    if not ledger:
        return issues

    levels = [e.get("level") for e in ledger if isinstance(e.get("level"), int)]
    if levels != sorted(levels):
        issues.append(
            _issue(
                "warning",
                "ledger_order",
                "/ledger",
                "Ledger entries are not in non-decreasing level order.",
            )
        )

    kinds = [e.get("kind") for e in ledger]
    if kinds.count("starting") > 1:
        issues.append(
            _issue(
                "warning",
                "duplicate_starting_entry",
                "/ledger",
                "More than one ledger entry is kind 'starting' -- a character has "
                "exactly one starting purse.",
            )
        )
    if kinds and kinds[0] != "starting":
        issues.append(
            _issue(
                "warning",
                "ledger_missing_start",
                "/ledger/0",
                "The ledger's first entry is not kind 'starting'. Without it the "
                "running balance has no anchor to count up from.",
            )
        )

    ledger_cp = sum(chronicle.to_cp(e.get("gp")) for e in ledger)
    coins = (document.get("gear") or {}).get("currency")
    if coins is not None:
        purse_cp = (
            chronicle.to_cp(coins.get("pp", 0) * 10)
            + chronicle.to_cp(coins.get("gp", 0))
            + round(coins.get("sp", 0) * 10)
            + coins.get("cp", 0)
        )
        if purse_cp != ledger_cp:
            issues.append(
                _issue(
                    "warning",
                    "currency_disagrees_with_ledger",
                    "/gear/currency",
                    f"Coins on hand come to {chronicle.format_currency(purse_cp)}, "
                    f"but the ledger sums to {chronicle.format_currency(ledger_cp)}. "
                    f"The ledger is the authority; update the purse to match it, or "
                    f"add the missing entry that explains the difference.",
                )
            )
    return issues


_QUICKREF_CORE_SKILLS = frozenset(
    {
        "athletics",
        "acrobatics",
        "arcana",
        "crafting",
        "deception",
        "diplomacy",
        "intimidation",
        "medicine",
        "nature",
        "occultism",
        "performance",
        "religion",
        "society",
        "stealth",
        "survival",
        "thievery",
    }
)
_QUICKREF_ATTRIBUTES = frozenset({"str", "dex", "con", "int", "wis", "cha"})
_QUICKREF_SAVES = frozenset({"fortitude", "reflex", "will", "fort", "ref"})
_QUICKREF_STATS = frozenset(
    {"ac", "hp", "speed", "level", "perception", "init", "initiative", "class_dc", "spell_dc"}
)


def is_valid_quickref_token(token: str) -> bool:
    """Whether a token name inside `{...}` in quickReference is valid for interpolation."""
    t = token.strip().lower()
    if not t:
        return False
    if (
        t in _QUICKREF_CORE_SKILLS
        or t in _QUICKREF_ATTRIBUTES
        or t in _QUICKREF_SAVES
        or t in _QUICKREF_STATS
    ):
        return True
    if t.startswith("modifier:") or t.startswith("mod:"):
        attr = t.split(":", 1)[1]
        return attr in _QUICKREF_ATTRIBUTES
    if t.startswith("save:"):
        save = t.split(":", 1)[1]
        return save in _QUICKREF_SAVES
    if t.startswith("dc:"):
        rest = t[3:]
        if rest in ("class", "spell", "perception", "fortitude", "reflex", "will", "fort", "ref"):
            return True
        if rest in _QUICKREF_CORE_SKILLS:
            return True
        if rest.startswith("spell:") and rest[6:] in ("arcane", "divine", "occult", "primal"):
            return True
        if rest.startswith("lore:") and len(rest) > 5 and re.match(r"^[a-z0-9-]+$", rest[5:]):
            return True
        return False
    if t.startswith("lore:") and len(t) > 5 and re.match(r"^[a-z0-9-]+$", t[5:]):
        return True
    if t in ("spell:attack", "attack:spell"):
        return True
    return False


def _check_quick_reference(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate all interpolation tokens in the quickReference block."""
    issues: list[dict[str, Any]] = []
    qr = document.get("quickReference")
    if not qr or not isinstance(qr, dict):
        return issues

    token_re = re.compile(r"\{([^{}]+)\}")

    def check_node(node: Any, path: str):
        if isinstance(node, str):
            for match in token_re.finditer(node):
                token = match.group(1).strip()
                if not is_valid_quickref_token(token):
                    issues.append(
                        _issue(
                            "error",
                            "invalid_quickref_token",
                            path,
                            f"Unrecognized interpolation token '{{{token}}}'. Valid tokens include "
                            f"skills ({{athletics}}), DCs ({{dc:class}}, {{dc:athletics}}), saves "
                            f"({{save:fortitude}}), attributes ({{modifier:str}} or {{str}}), and "
                            f"core stats ({{ac}}, {{hp}}, {{speed}}).",
                        )
                    )
        elif isinstance(node, dict):
            for k, v in node.items():
                check_node(v, f"{path}/{k}")
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                check_node(item, f"{path}/{idx}")

    check_node(qr, "/quickReference")
    return issues


def validate_document(document: Any, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Check a character file, structurally and then semantically.

    Returns `{valid, errors, warnings, issues}`, where `issues` carries the
    detail and each one names the field it is about. Structural failure stops
    the run: semantic checks assume a well-formed document, and reporting that
    a feat does not exist is noise when the real problem is that `plan` is a
    string.

    This checks the *file*. It does not check that the build is legal --
    prerequisites, feat budgets, skill caps and Organized Play legality are
    `build_validate_build`'s job, and run against the state this document
    replays to.
    """
    plain = to_plain(document)
    issues = check_structure(plain)

    if not issues:
        issues += _check_plan_shape(plain)
        issues += _check_boost_sources(plain)
        issues += _check_overrides(plain)
        issues += _check_containers(plain)
        issues += _check_mixed_heritage(plain)
        issues += _check_dependencies(plain)
        issues += _check_skill_grants(plain)
        issues += _check_spell_picks(plain)
        issues += _check_organized_play(plain)
        issues += _check_ledger(plain)
        issues += _check_quick_reference(plain)
        if conn is not None:
            issues += _resolve_slugs(plain, conn)
            issues += _check_languages(plain, conn)
            issues += _check_apex(plain, conn)
            issues += _check_item_choices(plain, conn)
            if not any(i["level"] == "error" for i in issues):
                issues += _check_override_derivation(plain, conn)
                issues += _check_subclass(plain, conn)
                issues += _check_spell_lists(plain, conn)
            issues += _check_chronicles(plain, conn)
        issues += _check_level_states(plain, conn)

    errors = [i for i in issues if i["level"] == "error"]
    warnings = [i for i in issues if i["level"] == "warning"]
    return {
        "valid": not errors,
        "errors": len(errors),
        "warnings": len(warnings),
        "issues": issues,
    }


# --------------------------------------------------------------- front door


CharacterInput = Annotated[
    dict[str, Any] | str,
    Field(
        description=(
            "A character: a character document (see `build_character_schema`), a "
            "Pathbuilder export or its `build`, or a path to a file on disk holding "
            "one (e.g. `characters/AshKordun-Orc-Cleric/AshKordun.pf2e.yaml`). "
            "A string is always read as a path, never as inline JSON or YAML. If a "
            "document has parts that don't match the schema, `warnings` in the "
            "result says which."
        )
    ),
]
"""The type of a tool's `character` parameter. Annotated so that the
"or a path" half of the contract appears in each tool's generated schema,
where a caller sees it, rather than only in prose a caller may skim.
A tool that takes one is decorated with `warns_of_schema_errors`."""

NativeCharacterInput = Annotated[
    dict[str, Any] | str,
    Field(
        description=(
            "A character document (see `build_character_schema`), or a path to a "
            "`.pf2e.yaml` file on disk holding one (e.g. "
            "`characters/AshKordun-Orc-Cleric/AshKordun.pf2e.yaml`). "
            "A string is always read as a path, never as inline JSON or YAML. "
            "Convert a Pathbuilder export with `build_import_pathbuilder` first."
        )
    ),
]
"""`CharacterInput` for the tools that read the plan itself, which a
Pathbuilder export doesn't have. They get theirs from `native_input`."""

#: What marks a dict as a Pathbuilder build. `name` is left out: nearly
#: anything has one.
_BUILD_KEYS = frozenset({
    "level", "class", "ancestry", "heritage", "background", "abilities", "attributes", "proficiencies",
    "feats", "specials", "lores", "weapons", "armor", "equipment", "money", "spellCasters", "focus",
})


def _why_not_a_character(value: Any) -> str | None:
    """What is wrong with `value` as a character of either format, if it can't
    be one. Without this the tools would fill in a default for everything
    missing and answer for a character nobody described."""
    if not isinstance(value, dict):
        kind = "list" if isinstance(value, list) else type(value).__name__
        return f"it holds {'nothing' if value is None else 'only a ' + kind}"
    if not value:
        return "it is empty"
    log = value.get("log") if isinstance(value.get("log"), dict) else value
    if "chronicles" in log and not value.keys() & {"identity", "build", "plan"}:
        return (
            "it is a Pathfinder Society chronicle log; pfs_validate_chronicle and "
            "pfs_render_chronicle_sheet take those"
        )
    if is_native(value):
        return None
    build = value.get("build", value)
    if not isinstance(build, dict) or not _BUILD_KEYS & build.keys():
        return "it has none of the fields of a character document or of a Pathbuilder build"
    return None


def _load_given(path: str | Path, parameter: str = "character") -> Any:
    """`load`, for a path a caller passed: what goes wrong is said in their terms."""
    source = str(path)
    if "\n" in source or len(source) > 1000:
        raise ValueError(
            f"{parameter} is a string, which is read as a file path; pass a document as an object instead"
        )
    if not source.strip():
        raise ValueError(f"{parameter} is an empty string; pass a file path or a document")
    try:
        return load(path)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(f"Can't read a character from {source}: {exc.strerror}") from exc
    except (YAMLError, UnicodeDecodeError) as exc:
        mark = getattr(exc, "problem_mark", None)
        reason = getattr(exc, "problem", None) or "it is not a text file"
        where = f" (line {mark.line + 1})" if mark else ""
        raise ValueError(f"Can't read a character from {source}: not valid YAML or JSON: {reason}{where}") from exc
    except RecursionError:
        raise ValueError(f"Can't read a character from {source}: it is nested too deeply") from None
    except (RuntimeError, ValueError) as exc:
        # `~name` for a user there isn't, or a value YAML reads as a date or a
        # number that can't be one ("2026-13-45").
        raise ValueError(f"Can't read a character from {source}: {str(exc).rstrip('.')}") from exc


def read_input(character: Any) -> Any:
    """`resolve_input`, but with a file's comments and key order kept, for a
    tool that writes the document back."""
    source = "What was passed as character"
    if isinstance(character, (str, Path)):
        source = str(character)
        character = _load_given(character)
    if problem := _why_not_a_character(character):
        raise ValueError(f"{source} is not a character: {problem}")
    return character


def resolve_input(character: Any) -> Any:
    """Whatever a caller passed as `character`, as an in-memory document.

    Every public tool that takes a `character` parameter accepts either the
    document itself (a dict -- the shape a prior tool call returned, or one
    built up in conversation) or a string naming a `.pf2e.yaml` file on disk,
    such as `characters/AshKordun-Orc-Cleric/AshKordun.pf2e.yaml`. A string is
    always treated as a path, never as a JSON- or YAML-encoded character --
    loading it any other way would make a plain filename ambiguous with a
    character named after one. This is the single place that distinction is
    resolved, so no caller needs to read a character file and paste its
    contents into a tool call just to point at a file that already exists.
    What can't be a character at all is refused here, saying why.

    The loaded document goes through `to_plain` immediately: `load` returns a
    ruamel round-trip mapping, which behaves as a dict but does not survive a
    JSON boundary, and every tool downstream of this expects a plain one.
    """
    document = read_input(character)
    return to_plain(document) if isinstance(character, (str, Path)) else document


def require_native(document: Any) -> Any:
    """`document`, if it is in the native format."""
    if not is_native(document):
        raise ValueError(
            "character is a Pathbuilder build, not a character document (it has no schemaVersion, "
            "identity or plan); convert it with build_import_pathbuilder first"
        )
    return document


def native_input(character: Any) -> dict[str, Any]:
    """`resolve_input` for a tool that reads the plan itself."""
    return require_native(resolve_input(character))


ChronicleInput = Annotated[
    dict[str, Any] | str,
    Field(
        description=(
            "A character document whose `organizedPlay` block holds the chronicles, a standalone "
            "chronicle log (see `pfs_chronicle_schema`), or a path to a file on disk holding either "
            "(e.g. `characters/AshKordun-Orc-Cleric/AshKordun.pf2e.yaml`). A string is always read as a path."
        )
    ),
]
"""The type of a tool's `chronicle_log` parameter, read by `chronicle_log`."""


def embedded_log(organized_play: dict[str, Any], name: Any) -> dict[str, Any]:
    """An `organizedPlay` block as the standalone chronicle log it stands in for."""
    log = {"schemaVersion": chronicle.SCHEMA_VERSION, "character": name, "chronicles": [], **organized_play}
    # The one field the character format adds to the chronicle log's own.
    log.pop("boonWishlist", None)
    return log


def chronicle_log(given: Any) -> dict[str, Any]:
    """The chronicle log in whatever a caller passed as `chronicle_log`: the
    log itself, or the character document that holds the chronicles."""
    if isinstance(given, (str, Path)):
        given = to_plain(_load_given(given, "chronicle_log"))
    if not isinstance(given, dict) or not given:
        raise ValueError("chronicle_log must be a non-empty chronicle log or character document")
    if given.keys() & {"identity", "build", "plan", "organizedPlay"}:
        organized_play = given.get("organizedPlay")
        if not isinstance(organized_play, dict) or not organized_play:
            raise ValueError("This character has no organizedPlay block, so there are no chronicles to read")
        return embedded_log(organized_play, (given.get("identity") or {}).get("name"))
    return given.get("log", given)


def is_native(character: Any) -> bool:
    """Whether a dict is a character document rather than a Pathbuilder build.

    `schemaVersion` is the discriminator: it is required in the native format
    and appears in no Pathbuilder export. A document that lacks or misspells it
    is still known by an `identity` or `plan` beside its `build`; taken for an
    export, it would pass as a 1st-level character with no feats.
    """
    return isinstance(character, dict) and (
        "schemaVersion" in character or ("build" in character and bool(character.keys() & {"identity", "plan"}))
    )


# A schema message quotes the offending value, which can be a whole plan.
_MESSAGE_LENGTH = 160


def summarize_problems(problems: list[dict[str, Any]], limit: int) -> str:
    """The first `limit` schema errors on one line, long ones cut in the middle."""
    shown = []
    for problem in problems[:limit]:
        message = problem["message"]
        if len(message) > _MESSAGE_LENGTH:
            half = _MESSAGE_LENGTH // 2
            message = f"{message[:half]}...{message[-half:]}"
        shown.append(f"{problem['path']}: {message}")
    if len(problems) > limit:
        shown.append(f"and {len(problems) - limit} more")
    return "; ".join(shown)


def replay_problems(document: Any) -> list[dict[str, Any]]:
    """The schema errors that can change what replaying `document` gives.
    That leaves out `_import`, the report `build_import_pathbuilder` adds for a
    person to read and delete."""
    plain = to_plain(document)
    if isinstance(plain, dict):
        plain.pop("_import", None)
    return check_structure(plain)


def schema_warning(problems: list[dict[str, Any]]) -> str:
    """What a result made from a document with `problems` has to say about it."""
    return (
        "The document doesn't match the character schema, and what is recorded there may be missing "
        f"from this result (build_validate_character lists every problem): {summarize_problems(problems, 3)}"
    )


def warns_of_schema_errors(tool: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Has a tool that takes a `CharacterInput` say when it wasn't all understood.

    A document with a misspelled key still replays, without whatever is under
    that key, so the answer is wrong with nothing to show for it. This puts one
    line first in the result's `warnings`, a list it adds if the tool has none.
    A result for a well-formed document is untouched. The state that
    `build_character_at_level` returns is covered too, by the errors it carries.
    """

    @functools.wraps(tool)
    def wrapper(character: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        character = resolve_input(character)
        result = tool(character, *args, **kwargs)
        if is_native(character):
            problems = replay_problems(character)
        else:
            problems = (character.get("build", character).get("_derivation") or {}).get("schema_errors")
        if not problems:
            return result
        return {**result, "warnings": [schema_warning(problems), *(result.get("warnings") or [])]}

    return wrapper


def as_legacy(
    character: Any, level: int | None = None, conn: sqlite3.Connection | None = None
) -> dict[str, Any]:
    """Whatever a caller passed, as the Pathbuilder-shaped dict tools expect.

    Accepts a file path too -- see `resolve_input`.

    A native character document is replayed to `level`; a Pathbuilder envelope
    is unwrapped; a bare build is returned as it came. This is the single
    adaptation point that lets every existing tool accept the new format
    without any of them being rewritten to read it.

    Opens its own database connection when replaying and none is supplied,
    matching how the rest of `build_tools` handles a lookup.
    """
    character = resolve_input(character)
    if is_native(character):
        from . import character_replay

        if conn is not None:
            return character_replay.at_level(character, level, conn)
        from .db import get_connection

        owned = get_connection()
        try:
            return character_replay.at_level(character, level, owned)
        finally:
            owned.close()
    if isinstance(character, dict):
        return character.get("build", character)
    return character


# ------------------------------------------------------------- storage


#: The extension every character file carries. Doubled up (`.pf2e.yaml` rather
#: than `.yaml`) so that a glob can find character files specifically, and so
#: an editor still recognises the YAML.
SUFFIX = ".pf2e.yaml"

#: Where character files live, relative to the project root.
LIBRARY = "characters"


def _pascal(text: str) -> str:
    """One path section: PascalCase, with spaces and punctuation removed.

    `Agrippa "Grip" Thorne` becomes `AgrippaGripThorne`. Quotes and punctuation
    are dropped entirely rather than becoming separators, because in a path
    built by this module a hyphen means one thing -- the boundary between name,
    ancestry and class -- and a two-word name must not look like a section
    break. Interior capitals are left alone, so `McCoy` survives rather than
    flattening to `Mccoy`.
    """
    cleaned = re.sub(r"[^\w\s-]", "", str(text or ""), flags=re.UNICODE)
    words = [word for word in re.split(r"[\s_-]+", cleaned) if word]
    return "".join(word[0].upper() + word[1:] for word in words)


def directory_name(document: Any) -> str:
    """The folder one character's files live in: name, ancestry and class.

    `AshKordun-Orc-Cleric` -- each section PascalCase, the sections joined with
    hyphens.

    Ancestry and class are in the folder name because a library of twenty
    characters is browsed by what they *are* far more often than by what they
    are called -- "the dwarf animist" is how a character gets referred to when
    the name has slipped. They are display-only: the document remains the
    authority, and renaming a folder changes nothing.
    """
    document = to_plain(document)
    identity = document.get("identity") or {}
    build = document.get("build") or {}
    parts = [
        _pascal(identity.get("name") or "unnamed"),
        _pascal(build.get("ancestry") or ""),
        _pascal(build.get("class") or ""),
    ]
    return "-".join(part for part in parts if part)


def storage_path(document: Any, root: str | Path = LIBRARY) -> Path:
    """Where a character document belongs on disk.

    `characters/AshKordun-Orc-Cleric/AshKordun.pf2e.yaml`, with everything else
    about that character -- rendered sheets, chronicle scans, a portrait --
    kept in the same folder. One directory per character rather than one flat
    pile keeps a character's artefacts together as they accumulate, which a
    library of twenty with four files each had stopped doing.
    """
    document = to_plain(document)
    name = _pascal((document.get("identity") or {}).get("name") or "unnamed")
    return Path(root) / directory_name(document) / f"{name}{SUFFIX}"


def output_target(output_path: str | Path, document: Any) -> Path:
    """Where a tool is asked to save `document`, if that can be a character file."""
    target = Path(output_path).expanduser()
    if target.suffix.lower() not in (".yaml", ".yml"):
        raise ValueError(
            f"output_path must end in .yaml or .yml, got {target.name!r}; a character file is usually "
            f"named like {storage_path(document)}"
        )
    if target.is_dir():
        raise ValueError(f"{target} is a folder, not a file")
    return target


def refuse_other_file(target: Path, source: Path | None) -> None:
    """For a tool that changes a file: it may be saved over, no other."""
    if target.exists() and not (source and target.samefile(source)):
        raise ValueError(f"{target} exists and is not the file being changed; not overwriting it")


def find_all(root: str | Path = LIBRARY) -> list[Path]:
    """Every character file in a library, in a stable order."""
    return sorted(Path(root).glob(f"*/*{SUFFIX}"))


def check_collisions(documents: dict[str, Any]) -> list[dict[str, Any]]:
    """Which of these documents would be written to the same place.

    `storage_path` is derived entirely from name, ancestry and class, so two
    builds of the same character -- a base build and an archetype variant, say
    -- resolve to one path and the second silently destroys the first. That is
    not hypothetical: it happened to two pairs during the move to this layout,
    and the fix is that a variant needs its own `identity.name`.

    Takes a mapping of some caller-meaningful key to document, and returns one
    finding per collision. Any bulk write must call this first.
    """
    seen: dict[str, list[str]] = {}
    for key, document in documents.items():
        seen.setdefault(str(storage_path(document)), []).append(key)
    return [
        {
            "level": "error",
            "code": "storage_collision",
            "path": path,
            "message": (
                f"{len(keys)} characters resolve to the same file: "
                f"{', '.join(sorted(keys))}. Name, ancestry and class are all "
                f"they are distinguished by, so give one of them a distinct "
                f"`identity.name` -- a variant build is not the same character "
                f"as the build it varies from."
            ),
        }
        for path, keys in sorted(seen.items())
        if len(keys) > 1
    ]
