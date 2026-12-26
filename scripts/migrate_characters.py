"""One-off migration of a pre-native characters/ folder into the native format.

Reads each character's Pathbuilder JSON, its markdown design document and its
chronicle sidecar, and writes the one file that replaces them, where
`character.storage_path` says it belongs. Deletes nothing and, without
`--overwrite`, replaces nothing: run it, read the report, check the new files,
and remove the old ones yourself.

The structured half converts cleanly -- identity, the plan reconstructed from
the feat tuples, gear, and the chronicle log embedded verbatim. The narrative
half cannot. The markdown files come in two shapes (the builder skill's
`## Level N` / `### Automatic` / `### Choices` layout, and a freer one), and
per-level rationale is written as prose bullets that no parser should pretend
to understand. So sections are carried across whole:

- Headings that clearly hold narrative -- Background, Backstory, Concept,
  Introduction, Roleplaying -- go into the matching `story` field.
- `## Level N` sections are not kept as sections, because the plan already
  carries that information structurally and keeping both would guarantee they
  diverge. A bullet explaining a pick becomes that choice's `note`; every other
  line is printed in the report, for a person to place or let go.
- Sections about the tooling -- "Tool caveats", "Rules-legality notes",
  "Known tool limitations" -- are printed in the report instead. Per AGENTS.md
  those belong in the issue tracker, where they can be closed.
- Everything else becomes a `notes[]` entry, heading and body intact.

A `- Level N.json` snapshot is not migrated, since the plan replays to any
level; picks it holds that the plan does not are reported. So is every old file
with no Pathbuilder JSON to go with, which this script cannot convert.

Usage, from the folder that holds characters/:
    python scripts/migrate_characters.py [--out DIR] [--only NAME] [--overwrite]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from pf2e_mcp.server import character, character_import, character_replay, chronicle  # noqa: E402
from pf2e_mcp.server.db import get_connection  # noqa: E402

CHARACTERS = Path("characters")

#: Markdown headings whose content is narrative, and the `story` field each
#: maps onto. Matched on a lowercased, stripped heading.
_STORY_HEADINGS = {
    "background": "backstory",
    "backstory": "backstory",
    "concept": "concept",
    "introduction": "introduction",
    "roleplaying": "roleplaying",
    "appearance": "appearance",
}

#: Headings whose content is about this project's tools rather than the
#: character. Reported for triage into the issue tracker, not migrated.
_TOOLING_PATTERNS = (
    "tool caveat", "known tool", "tool/data", "rules-legality",
    "known limits", "caveats and open items", "tool caveats",
)

#: `## Level 7` and friends -- superseded by the structured plan.
_LEVEL_HEADING = re.compile(r"^level\s+\d+", re.IGNORECASE)

#: A heading naming a level, at any depth. The builder skill writes `## Level
#: 7`; a couple of files nest them under `### Level 7` instead.
_LEVEL_ANY = re.compile(r"^#{1,3}\s+Level\s+(?P<level>\d+)(?P<rest>.*)", re.IGNORECASE)

#: A choice bullet inside a level section:
#:     - **Skill feat: Titan Wrestler.** Attempt Disarm, Grapple...
#:     - **Class feat: Dirge of Doom** -- ***the keystone.*** Composition...
#: The slot label before the colon is discarded -- the plan already knows which
#: slot a pick filled -- and the name is used only to find the choice this
#: rationale belongs to.
_CHOICE_BULLET = re.compile(
    r"^-\s+\*\*(?P<slot>[A-Za-z][A-Za-z' ]*?)"
    r"(?:\s*\([^)]*\))?\s*:\s*(?P<name>[^*]+?)\*\*[.,]?\s*(?P<rest>.*)$"
)

#: A third format, used by a couple of files: no list bullet, and the pick's
#: name in a bold run of its own.
#:     **Class feat:** **Cantrip Expansion** -- one additional cantrip slot.
_CHOICE_BOLD = re.compile(
    r"^\*\*(?P<slot>[A-Za-z][A-Za-z' ]*?)"
    r"(?:\s*\([^)]*\))?:\*\*\s*\*\*(?P<name>[^*]+?)\*\*[.,]?\s*(?P<rest>.*)$"
)

#: A point-in-time export kept beside the character's own.
_SNAPSHOT = re.compile(r"^(?P<name>.+?)\s+-\s+Level\s+\d+$", re.IGNORECASE)

#: Bullets whose "slot" is really a heading for a list of skills, languages or
#: boosts. All of that is structured in the plan already.
_NOT_A_CHOICE = ("skill", "language", "ability", "attribute", "boost", "automatic")


def _sections(markdown: str) -> tuple[str, list[tuple[str, str]]]:
    """Split a markdown document into its title and (heading, body) sections.

    Only `##`, and any `#` after the title, starts a section -- `###`
    subsections stay inside their parent's body, which keeps a section that
    reads as one piece in one piece.
    """
    title = ""
    out: list[tuple[str, str]] = []
    # Text before the first `##` is the file's opening thesis -- often the only
    # statement of what the character is for. Kept under a synthetic heading so
    # it lands in `story.concept` rather than being dropped.
    heading, body = "Concept", []
    fenced = False
    for line in markdown.splitlines():
        fenced ^= line.lstrip().startswith("```")
        if fenced or not re.match(r"##?\s", line):
            body.append(line)
        elif line.startswith("# ") and not title:
            title = line[2:].strip()
        else:
            out.append((heading, "\n".join(body).strip()))
            heading, body = line.lstrip("#").strip(), []
    out.append((heading, "\n".join(body).strip()))
    return title, out


def _level_rationale(markdown: str) -> tuple[dict[int, dict[str, str]], list[str]]:
    """Per-pick rationale out of the level sections, keyed by level, and every
    line of a `## Level N` section that isn't any.

    The reason to parse rather than drop these: they are the only record of
    *why* a build looks the way it does, and the schema has had a `note` on
    every choice since it was written.

    Bullets under `### Automatic` are not rationale -- those describe features
    the class grants, which replay derives -- and nor are bullets whose label is
    really a heading for a list of skills, languages or attribute boosts, all of
    which the plan already carries structurally. A `### Level N` nested in
    another section leaves no lines over, because that section is kept whole.
    """
    out: dict[int, dict[str, str]] = {}
    left: list[str] = []
    level: int | None = None
    depth = 0
    automatic = blank = False
    current: str | None = None

    for line in markdown.splitlines():
        if line.startswith("#"):
            current = None
            heading = _LEVEL_ANY.match(line)
            if heading:
                level, automatic = int(heading.group("level")), False
                depth = len(line) - len(line.lstrip("#"))
                if depth <= 2 and heading.group("rest").strip(" :"):
                    left.append(line.lstrip("# "))
            elif len(line) - len(line.lstrip("#")) <= depth:
                level = None
            else:
                automatic = "automatic" in line.lower()
                if depth <= 2 and level and line.lstrip("# ").strip().lower() not in ("automatic", "choices"):
                    left.append(f"level {level}: {line}")
            continue
        if level is None:
            continue
        if not line.strip():
            blank = True
            continue

        match = None if automatic else _CHOICE_BULLET.match(line) or _CHOICE_BOLD.match(line)
        if match:
            slot = match.group("slot").strip().lower()
            if any(word in slot for word in _NOT_A_CHOICE) and "feat" not in slot:
                match = None
        picks = out.setdefault(level, {})
        if match:
            current = match.group("name").strip().rstrip(".").lower()
            rest = re.sub(r"^(?:--|[\u2013\u2014])\s*", "", match.group("rest").strip())
            picks[current] = "\n\n".join(filter(None, (picks.get(current), rest)))
        elif current and (line[0].isspace() or not (blank or line.startswith(("|", "**", "-")))):
            # A bullet wrapped over several lines; keep all of it.
            text = line.strip()
            joint = "\n\n" if blank else "\n" if text.startswith(("- ", "* ")) else " "
            picks[current] = f"{picks[current]}{joint}{text}".strip()
        else:
            current = None
            if depth <= 2:
                left.append(f"level {level}: {line.strip()}")
        blank = False
    return out, left


def _attach_rationale(document: dict, rationale: dict[int, dict[str, str]], conn) -> int:
    """Move parsed rationale onto the choices it explains.

    Matched by name at the same level, since that is what the markdown records.
    A bullet that matches nothing stays in `rationale` rather than being
    guessed at -- those are the ones worth a human's eye.
    """
    from pf2e_mcp.server.character_replay import _name_of

    attached = 0
    for entry in document.get("plan") or []:
        by_name = rationale.get(entry.get("level")) or {}
        for choice in entry.get("choices") or []:
            picks = choice.get("pick")
            for pick in picks if isinstance(picks, list) else [picks]:
                if not isinstance(pick, str):
                    continue
                name = _name_of(conn, pick, "feats").lower()
                for candidate in (f"{name} ({choice.get('parameter')})".lower(), name, pick.replace("-", " ")):
                    if not by_name.get(candidate):
                        continue
                    text = by_name.pop(candidate)
                    # The export can have carried a reason of its own.
                    if text not in (choice.get("note") or ""):
                        choice["note"] = "\n\n".join(filter(None, (choice.get("note"), text)))
                    attached += 1
                    break
    return attached


def _open_items(body: str) -> list[str]:
    """One item per bullet, with its wrapped lines, or per paragraph."""
    items: list[str] = []
    fresh = True
    for line in body.splitlines():
        bullet = re.match(r"\s*[-*]\s+", line)
        if not line.strip():
            fresh = True
        elif bullet or fresh:
            items.append(line[bullet.end():].strip() if bullet else line.strip())
            fresh = False
        else:
            items[-1] += " " + line.strip()
    return items


def _apply_markdown(document: dict, markdown: str) -> dict[str, list[str]]:
    """Fold a markdown design document into story, notes and openItems.

    Returns what it left out: sections about the tooling, and the title when it
    says more than the character's name."""
    left: dict[str, list[str]] = {"tooling": [], "lost": []}
    story: dict[str, str] = {}
    notes: list[dict[str, str]] = []
    open_items: list[str] = []

    title, sections = _sections(markdown)
    if title and title != document["identity"]["name"]:
        left["lost"].append(f"title: {title}")
    for heading, body in sections:
        if not body:
            continue
        key = heading.lower().strip().rstrip(":")
        base = re.split(r"\s*[-(]", key, maxsplit=1)[0].strip()

        if any(pattern in key for pattern in _TOOLING_PATTERNS):
            left["tooling"].append(f"{heading}\n{body}")
        elif _LEVEL_HEADING.match(key):
            # Handled separately by _level_rationale; the structured plan
            # already carries everything else these sections say.
            continue
        elif base in _STORY_HEADINGS:
            field = _STORY_HEADINGS[base]
            story[field] = f"{story[field]}\n\n{body}" if field in story else body
        elif base.startswith("open item"):
            open_items += _open_items(body)
        else:
            notes.append({"heading": heading, "body": body})

    if story:
        document["story"] = story
    if notes:
        # The import has already put the export's own notes here.
        document["notes"] = [*(document.get("notes") or []), *notes]
    if open_items:
        document["openItems"] = open_items
    return left


def _apply_chronicles(document: dict, log: dict) -> None:
    """Embed a chronicle sidecar as the organizedPlay block.

    `schemaVersion` and `character` are dropped: both existed only to pair a
    standalone file with a character, and the file is now inside that
    character.
    """
    document["organizedPlay"] = {
        key: value for key, value in log.items()
        if key not in ("schemaVersion", "character") and value not in (None, [], {})
    }


def _picks(document: dict) -> set[tuple]:
    """The feats and other named picks in a plan. Not skills: an export says
    only what ranks they reached, so which level each was taken at is a guess."""
    return {
        (entry["level"], choice["slot"], choice["pick"], choice.get("parameter"))
        for entry in document.get("plan") or []
        for choice in entry.get("choices") or []
        if not choice["slot"].startswith("skill") or choice["slot"] == "skillFeat"
    }


def _read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _left_in_export(build: dict, document: dict, state: dict) -> list[str]:
    """What an export says that neither the document nor what it replays to does.
    The import reports the lists it has no place for; this covers the rest."""
    held = json.dumps(document, ensure_ascii=False).lower()
    left = [
        f"{key}: {json.dumps(value, ensure_ascii=False)}"
        for key, value in build.items()
        if value and key != "notes" and not (isinstance(value, str) and value.lower() in ("none", "not set"))
        and (key not in state or isinstance(value, (str, int)) and str(value).lower() != str(state[key]).lower())
    ]
    for name, text, *row in (feat for feat in build.get("feats") or [] if isinstance(feat, list) and len(feat) > 1):
        if isinstance(text, str) and json.dumps(text.strip(), ensure_ascii=False)[1:-1].lower() not in held:
            left.append(f"{' '.join(str(part) for part in row[:2])} {name}: {text}")
    return left


def convert(path: Path, conn) -> tuple[dict, dict]:
    """One character's old files as a document, and a report on what the
    document does not hold. Writes nothing."""
    name = path.stem
    export = _read(path)
    document = character_import.from_pathbuilder(export, conn)
    report = {"import": document.pop("_import"), "lost": [], "tooling": []}
    lost = report["lost"]

    markdown = path.with_name(f"{name}.md")
    if markdown.exists():
        text = markdown.read_text(encoding="utf-8")
        left = _apply_markdown(document, text)
        report["tooling"] = left["tooling"]
        rationale, lines = _level_rationale(text)
        found = sum(bool(text) for picks in rationale.values() for text in picks.values())
        report["rationale"] = {"found": found, "attached": _attach_rationale(document, rationale, conn)}
        lost += left["lost"] + lines
        lost += [
            f"level {level}: {pick}: {text} (no such pick in the plan at this level)"
            for level, picks in rationale.items() for pick, text in picks.items() if text
        ]

    chronicles = path.with_name(f"{name}.chronicles.json")
    if chronicles.exists():
        log = _read(chronicles)
        _apply_chronicles(document, log)
        if log.get("character") != document["identity"]["name"]:
            lost.append(f"the chronicle log's character name: {log.get('character')}")

    for snapshot in sorted(path.parent.glob("*.json")):
        match = _SNAPSHOT.match(snapshot.stem)
        if match and match.group("name") == name:
            extra = _picks(character_import.from_pathbuilder(_read(snapshot), conn)) - _picks(document)
            lost += [
                f"{snapshot.name}: level {level} {slot} {pick}{f' ({parameter})' if parameter else ''}"
                for level, slot, pick, parameter in sorted(extra, key=str)
            ]
            lost.append(f"{snapshot.name}: gear, spells and notes as they were then (not compared)")

    # What a reader of the file will get, not what is in memory.
    written = character.to_plain(character.loads(character.dumps(document)))
    issues = character.validate_document(written, conn)["issues"]
    if written.get("organizedPlay"):
        ledger = chronicle.validate_chronicle_log(character.chronicle_log(written), conn)
        issues += [{"path": "/organizedPlay", **issue} for issue in ledger["issues"]]
    report["errors"] = [i for i in issues if i["level"] == "error"]
    report["warnings"] = [i for i in issues if i["level"] == "warning"]
    try:
        state = character_replay.at_level(written, None, conn)
        lost += _left_in_export(export.get("build", export), written, state)
    except Exception as exc:  # noqa: BLE001
        report["errors"].append({"path": "/plan", "message": f"does not replay: {exc}"})
    return document, report


def write(target: Path, document: dict, sound: bool, overwrite: bool) -> str | None:
    """Save a document and read it back. Returns why not, if it wasn't saved."""
    if target.exists():
        if not overwrite:
            return f"{target} already exists; pass --overwrite to replace it"
        if not sound:
            return f"{target} already exists and is not replaced by a document with errors"
    character.save(target, document)
    if character.to_plain(character.load(target)) != character.to_plain(document):
        return f"{target} does not read back as what was written; do not rely on it"
    return None


def _print_report(report: dict) -> None:
    imported = report["import"]
    for issue in report["errors"]:
        print(f"    ! {issue['path']}: {issue['message']}")
    for issue in report["warnings"]:
        print(f"    ~ {issue['path']}: {issue['message']}")
    for line in imported["unresolved"]:
        print(f"    ? {line}")
    for key, value in imported.items():
        if key in ("source", "note", "unresolved", "schema_errors") or not value:
            continue
        if isinstance(value, dict) and "note" in value:
            value = value["note"]
        print(f"    ~ {key}: {value if isinstance(value, str) else json.dumps(value)}")
    if report["lost"]:
        print("    Not carried over:")
        for line in report["lost"]:
            print(f"      - {line}")
    for section in report["tooling"]:
        print("    Tooling section not carried over -- triage into GitHub issues:")
        for line in section.splitlines():
            print(f"      | {line}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default=CHARACTERS, type=Path, help="library to write to (default: characters)")
    parser.add_argument("--only", default=None, help="only files whose name contains this")
    parser.add_argument("--overwrite", action="store_true", help="replace character files that already exist")
    args = parser.parse_args(argv)

    old = [
        p for p in sorted(CHARACTERS.glob("*"))
        if p.suffix in (".json", ".md") and (args.only is None or args.only.lower() in p.name.lower())
    ]
    paths = [
        p for p in old
        if p.suffix == ".json" and not p.name.endswith(".chronicles.json") and not _SNAPSHOT.match(p.stem)
    ]
    # Their contents go into the character of the same name, if there is one.
    orphans = []
    for path in old:
        snapshot = _SNAPSHOT.match(path.stem)
        owner = snapshot.group("name") if snapshot else path.name.removesuffix(".chronicles.json").removesuffix(".md")
        if path not in paths and not (CHARACTERS / f"{owner}.json").exists():
            orphans.append(path)
    if not old:
        print("Nothing to migrate.")
        return 1

    conn = get_connection()
    converted: dict[str, tuple[dict, dict]] = {}
    unwritten: dict[str, str] = {}
    try:
        for path in paths:
            try:
                converted[path.stem] = convert(path, conn)
            except Exception as exc:  # noqa: BLE001 -- one bad file must not hide the rest
                unwritten[path.stem] = f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()

    documents = {name: document for name, (document, _) in converted.items()}
    for collision in character.check_collisions(documents):
        for name, document in documents.items():
            if str(character.storage_path(document)) == collision["path"]:
                unwritten[name] = collision["message"]

    unsound = 0
    for name, (document, report) in converted.items():
        sound = not report["errors"]
        unsound += not sound
        target = character.storage_path(document, args.out)
        if name not in unwritten:
            problem = write(target, document, sound, args.overwrite)
            if problem:
                unwritten[name] = problem
        notes = report.get("rationale")
        print(
            f"{name}: {'NOT WRITTEN' if name in unwritten else target}"
            f"{'' if sound else f'; INVALID ({len(report["errors"])} errors)'}"
            f"{f'; {notes["attached"]} of {notes["found"]} reasons attached' if notes else ''}"
        )
        _print_report(report)

    if unwritten:
        print("\nNot written:")
        for name, reason in unwritten.items():
            print(f"  {name}: {reason}")
    if orphans:
        print("\nNot migrated, with no Pathbuilder JSON of the same name:")
        for path in orphans:
            print(f"  {path}")

    print(f"\n{len(converted) - len(set(unwritten) & set(converted))} written, {len(unwritten)} not, {unsound} invalid.")
    print("Nothing was deleted. Review the new files before removing the old ones.")
    return 1 if unwritten or unsound or orphans else 0


if __name__ == "__main__":
    raise SystemExit(main())
