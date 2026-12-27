"""The subclass options that a character document records, by choice group.

`build.subclasses` files each option under the tag of the choice it was made
in: `cleric-doctrine: warpriest`. The option's own tags say which choice that
is, so one under another key ("doctrine") is moved to the right one
(`subclass_choices.choice_group`) and the key is reported. Everything that
reads a document's subclasses gets them from here, by way of
`character_replay._replay_subclasses`.

A finding is `{code, path, message}`: a note of replay, and a warning of both
validators.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Collection, Iterator, Mapping, NamedTuple

from ..subclass_choices import choice_group
from . import class_archetypes, passive_traits

Finding = dict[str, str]


class Recorded(NamedTuple):
    #: The options of each choice, by its tag and in the order recorded.
    chosen: dict[str, list[str]]
    #: The level that a `subclass` choice in the plan states for an option.
    stated: dict[str, int]
    #: Where each option is recorded, as a path into the document.
    paths: dict[str, str]
    findings: list[Finding]


def read(
    conn: sqlite3.Connection, build: Mapping[str, Any], plan: list[dict[str, Any]], record: dict[str, Any]
) -> Recorded:
    """The options in `build.subclasses` and in the `subclass` choices of
    `plan`. `record` has the character's class, level and feats, which decide
    between the groups of an option that is in several.

    What is under a tag of its own stays there, and so does what has no tag or
    isn't in the rules data at all."""
    recorded = {key: _listed(value) for key, value in (build.get("subclasses") or {}).items()}
    in_plan = list(_in_plan(plan))
    options = [*(pick for picks in recorded.values() for pick in picks), *(pick for pick, _ in in_plan)]
    tags = {option: _tags(conn, option) for option in options}
    asked: set[str] = set()
    if any(len(tags[pick]) > 1 and key not in tags[pick] for key, picks in recorded.items() for pick in picks) or any(
        len(tags[pick]) > 1 for pick, _ in in_plan
    ):
        names = [_entry(conn, option)["name"] for option in options if tags[option]]
        held = passive_traits.recorded_entries(conn, {**record, "specials": names})
        # An innovation lists its own modifications, instead of asking for any
        # with the tag.
        asked = {tag for tag, _ in held.offered_options()} | {
            tag for found in tags.values() for tag in found if any(tag.startswith(f"{option}-") for option in options)
        }

    def group(option: str, key: str | None) -> str | None:
        if key in tags[option]:
            return key
        return choice_group(_own_groups(conn, tags[option]), key, asked)

    findings: list[Finding] = []
    paths: dict[str, str] = {}
    by_key: dict[str, dict[str, list[str]]] = {}
    for key, picks in recorded.items():
        for pick in picks:
            by_key.setdefault(group(pick, key) or key, {}).setdefault(key, []).append(pick)
            paths.setdefault(pick, f"/build/subclasses/{key}")
    chosen: dict[str, list[str]] = {}
    for tag, found in by_key.items():
        # What is under the right key leads: only the first doctrine counts,
        # and the first apparition is the primary one.
        keys = sorted(found, key=lambda key: key != tag)
        chosen[tag] = list(found[keys[0]])
        for key in keys[1:]:
            chosen[tag] += [pick for pick in dict.fromkeys(found[key]) if pick not in chosen[tag]]
        for key in keys:
            if key != tag:
                findings.append(_finding(
                    "subclass_key", f"/build/subclasses/{key}",
                    f"build.subclasses has {_quoted(found[key])} under {key!r}, but the choice is {tag!r}. It is "
                    f"counted there: change the key to {tag!r}.",
                ))
        if len(keys) > 1:
            findings.append(_finding(
                "subclass_repeated", f"/build/subclasses/{keys[-1]}",
                f"The keys {_quoted(keys)} of build.subclasses are the same choice, {tag!r}. They are read as one "
                f"list, {_quoted(chosen[tag])}: record that, or what is right of it, under {tag!r} alone.",
            ))

    stated: dict[str, int] = {}
    for pick, level in in_plan:
        stated.setdefault(pick, level)
        if not any(pick in picks for picks in chosen.values()):
            tag = group(pick, next((t for t in tags[pick] if t in chosen), None)) or "subclass"
            chosen.setdefault(tag, []).append(pick)
            paths[pick] = "/plan"
    return Recorded(chosen, stated, paths, findings)


def of_another_class(
    conn: sqlite3.Connection, class_slug: str, paths: Mapping[str, str], asked: Collection[str]
) -> list[Finding]:
    """The options that only another class has, unless the character makes that
    choice too (it is in `asked`), as with that class's dedication."""
    classes = {row["slug"] for row in conn.execute("SELECT slug FROM entries WHERE pack = 'classes'")}
    findings = []
    for option, path in paths.items():
        entry = _entry(conn, option)
        if entry is None:
            continue
        if archetype := class_archetypes.TABLE.get(option):
            if not class_archetypes.open_to(conn, archetype, class_slug):
                findings.append(_finding(
                    "subclass_of_another_class", path,
                    f"{entry['name']} is a class archetype that the {class_slug} class can't take.",
                ))
            continue
        tags = _tags(conn, option)
        traits = (json.loads(entry["raw_json"])["system"].get("traits") or {}).get("value") or []
        owners = {c for c in classes if c in traits or any(tag.startswith(f"{c}-") for tag in tags)}
        # Whoever has an innovation can modify it.
        given = not {*tags, *(f"{c}-innovation" for c in owners)}.isdisjoint(asked)
        if tags and owners and class_slug not in owners and not given:
            findings.append(_finding(
                "subclass_of_another_class", path,
                f"{entry['name']} is an option of the {' and '.join(sorted(owners))} class, and nothing on record "
                f"gives a character of the {class_slug} class that choice. Remove it, or record the feat that does.",
            ))
    return findings


def missing(class_slug: str, held: Any, features: list[dict[str, Any]]) -> list[Finding]:
    """The choices that the class features gained so far have every member of
    the class make, and those inside the option taken of one, such as the
    modification of an innovation, of which no option is on record."""
    options = {
        e["name"].lower(): {"name": e["name"], "level": 1} for e in held.held.values()
        if e["pack"] == "class-features" and any(t.startswith(f"{class_slug}-") for t in passive_traits._tags(e))
    }
    gained = options | {str(f["name"]).lower(): f for f in reversed(features)}
    # An eldritch trickster chooses a feat, which isn't recorded as a subclass.
    of_features = {tag for tag, option in held.offered_options() if option["pack"] == "class-features"}
    findings = []
    for tag, asked_by in sorted(held.choices_without_option().items()):
        if tag not in of_features and not any(name in gained and name not in options for name in asked_by):
            continue
        if asking := [gained[name] for name in asked_by if name in gained]:
            first = min(asking, key=lambda f: f["level"])
            findings.append(_finding(
                "subclass_missing", "/build/subclasses",
                f"No option of {tag!r} is recorded, which the {class_slug} class chooses at level {first['level']} "
                f"({first['name']}). What it gives is missing here: record it under {tag!r} in build.subclasses.",
            ))
    return findings


def _finding(code: str, path: str, message: str) -> Finding:
    return {"code": code, "path": path, "message": message}


def _quoted(slugs: Collection[str]) -> str:
    return ", ".join(repr(slug) for slug in slugs)


def _listed(value: Any) -> list[str]:
    return list(value) if isinstance(value, list) else [value]


def _in_plan(plan: list[dict[str, Any]]) -> Iterator[tuple[str, int]]:
    for entry in plan:
        for choice in entry.get("choices") or []:
            if choice.get("slot") == "subclass" and isinstance(entry.get("level"), int):
                for pick in _listed(choice.get("pick")):
                    yield pick, entry["level"]


def _entry(conn: sqlite3.Connection, option: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT name, other_tags, raw_json FROM entries WHERE slug = ? AND pack = 'class-features'", (option,)
    ).fetchone()


def _tags(conn: sqlite3.Connection, option: str) -> list[str]:
    entry = _entry(conn, option)
    tags = json.loads(entry["other_tags"] or "[]") if entry else []
    if entry and not tags and option in class_archetypes.TABLE:
        return [class_archetypes.TABLE[option].tag]
    return tags


def _own_groups(conn: sqlite3.Connection, tags: list[str]) -> list[str]:
    """`tags` without those that only come with another, which say what kind of
    option it is: a cause's "holy", a weapon modification's "melee"."""
    if len(tags) < 2:
        return tags
    alone = {
        found[0] for row in conn.execute("SELECT DISTINCT other_tags FROM entries WHERE pack = 'class-features'")
        if len(found := json.loads(row["other_tags"] or "[]")) == 1
    }
    return [tag for tag in tags if tag in alone] or tags
