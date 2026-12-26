"""The one-off migration of an old characters/ folder, on made-up files.

The old files are the only copy of a character until the new one exists, so
what matters is that nothing is replaced or removed, and that whatever the new
file doesn't hold is said.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from pf2e_mcp.server import character, character_tools

_SPEC = importlib.util.spec_from_file_location(
    "migrate_characters", Path(__file__).parent.parent / "scripts" / "migrate_characters.py"
)
migrate = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(migrate)

NEW = Path("characters/TestSubject-Dwarf-Fighter/TestSubject.pf2e.yaml")

LEVELS = """# Test Subject, the quarry guard

Holds a door.

## Level 1

Settled before the campaign began.

### Automatic
- **Class feature: Shield Block.** Comes with the class.

### Choices
- **Ancestry feat: Stonemason's Eye.** Fits the quarry
  and wraps.
- **Skills:** Athletics, for the climbing.

## Level 2
### Choices
- **Class feat: Vicious Swing** -- one big hit.
- **Skill feat: Titan Wrestlers.** Misspelled, so it matches nothing.

## Level 3
### Choices
- **General feat: Toughness.**
  Reason on the next line.

  And a second paragraph.

## Backstory
Cut stone for years.

## How a turn works
Swing, then raise a shield.

## Open items
Settle with the GM:
- Which door
  to hold

## Tool caveats
- The calculator was off by one.
"""

FREER = """# Test Subject

A freer document.

## Build

### Level 2

**Class feat:** **Vicious Swing** -- one big hit.

### Level 3

**General feat (3rd):** **Toughness** -- staying up.

## Appearance
Dusty.
"""


def _export(level: int = 3, **changes) -> dict:
    feats = [
        ["Death Warden Dwarf", None, "Heritage", 1],
        ["Stonemason's Eye", None, "Ancestry Feat", 1],
        ["Vicious Swing", "Hits hardest", "Class Feat", 2],
        ["Titan Wrestler", None, "Skill Feat", 2],
        ["Toughness", None, "General Feat", 3],
    ]
    return {"success": True, "build": {
        "name": "Test Subject", "class": "Fighter", "level": level, "ancestry": "Dwarf",
        "heritage": "Death Warden Dwarf", "background": "Field Medic", "keyability": "str",
        "languages": ["Common", "Dwarven"], "gender": "Not set", "notes": "Typed into Pathbuilder.",
        "abilities": {"str": 18, "dex": 12, "con": 16, "int": 10, "wis": 14, "cha": 8, "breakdown": {
            "ancestryBoosts": ["Con", "Wis"], "ancestryFree": ["Str"], "ancestryFlaws": ["Cha"],
            "backgroundBoosts": ["Con", "Str"], "classBoosts": ["Str"],
            "mapLevelledBoosts": {"1": ["Str", "Dex", "Con", "Wis"]},
        }},
        "feats": [feat for feat in feats if feat[3] <= level],
        "money": {"gp": 25},
        **changes,
    }}


LOG = {
    "schemaVersion": 2, "character": "Test Subject", "organizedPlayId": "123456", "characterNumber": 2001,
    "startingLevel": 3, "startingCurrency": 15,
    "chronicles": [{
        "adventure": "8-02", "characterLevel": 3, "xp": {"start": 0, "gained": 4, "end": 4},
        "currency": {"start": 15, "gained": 10, "end": 25},
    }],
}


@pytest.fixture
def library(conn, tmp_path, monkeypatch):
    """Writes old files to a characters/ folder of its own, by name."""
    monkeypatch.chdir(tmp_path)
    Path("characters").mkdir()

    def add(**files):
        for suffix, content in files.items():
            name = {"json": ".json", "md": ".md", "log": ".chronicles.json", "level_1": " - Level 1.json"}[suffix]
            text = content if isinstance(content, str) else json.dumps(content)
            Path(f"characters/Test Subject{name}").write_text(text, encoding="utf-8")

    return add


def _old_files() -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in Path("characters").glob("*.*")}


def test_a_whole_old_set_becomes_one_valid_file(library, capsys):
    library(json=_export(), md=LEVELS, log=LOG, level_1=_export(1))
    before = _old_files()
    assert migrate.main([]) == 0
    assert _old_files() == before
    assert character.find_all() == [NEW]

    result = character_tools.validate_character(str(NEW))
    assert result["valid"], result["issues"]
    document = character.to_plain(character.load(NEW))
    notes = {c["pick"]: c.get("note") for entry in document["plan"] for c in entry.get("choices", [])}
    assert notes["stonemasons-eye"] == "Fits the quarry and wraps."
    assert notes["vicious-swing"] == "Hits hardest\n\none big hit."
    assert notes["toughness"] == "Reason on the next line.\n\nAnd a second paragraph."
    assert document["story"] == {"concept": "Holds a door.", "backstory": "Cut stone for years."}
    assert document["notes"] == [
        {"heading": "Imported notes", "body": "Typed into Pathbuilder."},
        {"heading": "How a turn works", "body": "Swing, then raise a shield."},
    ]
    assert document["openItems"] == ["Settle with the GM:", "Which door to hold"]
    assert document["organizedPlay"]["chronicles"] == LOG["chronicles"]

    # Everything else is in the report.
    report = capsys.readouterr().out
    for line in (
        "the quarry guard", "Settled before the campaign began.", "Comes with the class.", "for the climbing",
        "Misspelled, so it matches nothing.", "The calculator was off by one.", "Test Subject - Level 1.json",
    ):
        assert line in report


def test_the_freer_layout(library):
    library(json=_export(), md=FREER)
    assert migrate.main([]) == 0
    document = character.to_plain(character.load(NEW))
    assert [c.get("note") for c in document["plan"][1]["choices"]] == ["Hits hardest\n\none big hit.", None]
    assert document["plan"][2]["choices"][0]["note"] == "staying up."
    assert document["story"] == {"concept": "A freer document.", "appearance": "Dusty."}
    # Its levels are inside a section that is kept whole.
    assert "### Level 3" in document["notes"][1]["body"]


def test_a_level_ends_at_the_next_section():
    rationale, left = migrate._level_rationale(
        "## Level 2\n- **Class feat: One.** Yes.\n\n## Gear\n- **Weapon: Two.** No.\n"
    )
    assert rationale == {2: {"one": "Yes."}} and not left


def test_what_a_level_heading_says_is_left_over_too():
    _, left = migrate._level_rationale("## Level 5 -- it comes online\n### Tactics\nFlank.\n# Level 6\nLater.\n")
    assert left == ["Level 5 -- it comes online", "level 5: ### Tactics", "level 5: Flank.", "level 6: Later."]


def test_what_an_export_says_and_the_document_cannot_is_reported(library, capsys):
    export = _export(gender="Undisclosed", xp=40, homebrewKey="kept by hand", formula=[{"known": ["Acid Flask"]}])
    export["build"]["feats"] += [
        ["Battle Medicine", "learned at the quarry", "Awarded Feat", 1],
        ["No Such Gift", None, "Awarded Feat", 1],
    ]
    snapshot = _export(1)
    snapshot["build"]["feats"][1][0] = "Rock Runner"
    library(json=export, level_1=snapshot)
    migrate.main([])
    report = capsys.readouterr().out
    for line in (
        "Undisclosed", "xp: 40", "kept by hand", "formula", "learned at the quarry", "No Such Gift", "rock-runner",
    ):
        assert line in report


def test_an_existing_file_is_replaced_only_when_asked(library, capsys):
    library(json=_export())
    NEW.parent.mkdir()
    NEW.write_text("finished: by hand\n")
    assert migrate.main([]) == 1
    assert NEW.read_text() == "finished: by hand\n"
    assert "already exists" in capsys.readouterr().out
    assert migrate.main(["--overwrite"]) == 0
    assert character.is_native(character.load(NEW))


def test_a_document_with_errors_never_replaces_a_file(library, capsys):
    chronicle = {**LOG["chronicles"][0], "currency": {"start": 15, "gained": 10, "end": 99}}
    library(json=_export(), log={**LOG, "chronicles": [chronicle]})
    NEW.parent.mkdir()
    NEW.write_text("finished: by hand\n")
    assert migrate.main(["--overwrite"]) == 1
    assert NEW.read_text() == "finished: by hand\n"
    assert "INVALID" in capsys.readouterr().out


def test_two_builds_of_one_character_are_both_held_back(library, capsys):
    library(json=_export())
    Path("characters/Another Build.json").write_text(json.dumps(_export(1)))
    assert migrate.main([]) == 1
    assert not character.find_all()
    assert "resolve to the same file" in capsys.readouterr().out


def test_one_unreadable_file_does_not_stop_the_rest(library, capsys):
    library(json=_export())
    Path("characters/Broken.json").write_text("{")
    assert migrate.main([]) == 1
    assert character.find_all() == [NEW]
    assert "Broken: JSONDecodeError" in capsys.readouterr().out


def test_a_file_with_no_export_beside_it_is_named(library, capsys):
    library(md=FREER, log=LOG, level_1=_export(1))
    assert migrate.main([]) == 1
    report = capsys.readouterr().out
    assert all(name in report for name in _old_files())


def test_a_file_that_does_not_read_back_is_reported(monkeypatch, tmp_path, minimal):
    monkeypatch.setattr(migrate.character, "load", lambda path: {})
    assert "does not read back" in migrate.write(tmp_path / "x.pf2e.yaml", minimal, True, False)
