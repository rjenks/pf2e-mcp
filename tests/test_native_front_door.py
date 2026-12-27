"""Every character-taking tool accepts the native format.

The point of the front door is that nothing downstream had to be rewritten:
`sheet.py`, the derived-stat math and every validator still see the
Pathbuilder-shaped dict they always did. These tests assert that a native
document reaches all of them and comes out the same as the equivalent legacy
build would.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from pf2e_mcp.server import build_tools, character, character_import, sheet
from pf2e_mcp.server.app import mcp


@pytest.fixture
def native(conn) -> dict:
    return character_import.from_pathbuilder({
        "build": {
            "name": "Front Door",
            "class": "Fighter",
            "level": 3,
            "ancestry": "Dwarf",
            "heritage": "Death Warden Dwarf",
            "background": "Field Medic",
            "abilities": {
                "str": 18, "dex": 12, "con": 16, "int": 10, "wis": 12, "cha": 8,
                "breakdown": {
                    "ancestryBoosts": ["Con", "Wis"],
                    "ancestryFree": ["Str"],
                    "ancestryFlaws": ["Cha"],
                    "backgroundBoosts": ["Con", "Str"],
                    "classBoosts": ["Str"],
                    "mapLevelledBoosts": {"1": ["Str", "Dex", "Con", "Wis"]},
                },
            },
            "feats": [
                ["Death Warden Dwarf", None, "Heritage", 1],
                ["Stonemason's Eye", None, "Ancestry Feat", 1],
                ["Power Attack", None, "Class Feat", 2],
                ["Battle Medicine", None, "Skill Feat", 2],
                ["Toughness", None, "General Feat", 3],
            ],
            "weapons": [{"name": "Longsword", "qty": 1}],
            "armor": [{"name": "Chain Mail", "qty": 1, "worn": True}],
            "money": {"gp": 10},
        },
    }, conn)


def test_is_native_discriminates_on_schema_version(native):
    assert character.is_native(native)
    assert not character.is_native({"build": {"name": "X"}})
    assert not character.is_native({"name": "X", "level": 1})


def test_as_legacy_passes_a_legacy_build_through_unchanged():
    build = {"name": "X", "level": 1}
    assert character.as_legacy(build) is build


def test_as_legacy_unwraps_a_pathbuilder_envelope():
    build = {"name": "X", "level": 1}
    assert character.as_legacy({"success": True, "build": build}) is build


def test_derived_stats_accepts_a_native_document(native, conn):
    derived = build_tools.calculate_derived_stats(native)
    # 10 ancestry + 3 x (10 class + 3 Con) + 3 x 1 Toughness = 52
    assert derived["hp"] == 52


def test_available_feats_replays_to_the_level_asked_about(native):
    """The one tool taking an explicit level replays to it, not to the current one."""
    at_two = build_tools.list_available_feats(native, "class", level=2)
    at_six = build_tools.list_available_feats(native, "class", level=6)
    assert at_six and at_two
    assert len(at_six) >= len(at_two)


def test_pathbuilder_export_strips_provenance(native):
    exported = build_tools.to_pathbuilder_export(native)
    assert exported["success"] is True
    assert not [key for key in exported["build"] if key.startswith("_")]


def test_one_file_renders_a_sheet_at_any_level(native, tmp_path, conn):
    """What replaces keeping a separate export per level.

    The level-1 sheet must not contain the 3rd-level general feat, and the
    3rd-level one must -- proving the level parameter reaches the renderer
    rather than being quietly ignored.
    """
    results = {}
    for level in (1, 3):
        out = tmp_path / f"sheet-{level}.html"
        results[level] = sheet.render_character_sheet(
            native, str(out), level=level
        )
        assert out.exists() and out.stat().st_size > 10_000

    assert results[1]["rendered"]["feats"] < results[3]["rendered"]["feats"]
    assert "Toughness" not in (tmp_path / "sheet-1.html").read_text()
    assert "Toughness" in (tmp_path / "sheet-3.html").read_text()


def test_rendered_sheet_resolves_every_name(native, tmp_path):
    """Slugs in, canonical names out: nothing should be left unresolved.

    `unresolved` exists because Pathbuilder records names the rules data may
    not match. A native document carries slugs that were checked at import, so
    a sheet rendered from one should have nothing in that list.
    """
    result = sheet.render_character_sheet(
        native, str(tmp_path / "sheet.html")
    )
    assert result["unresolved"] == []


# --------------------------------------------------- a file path works too


@pytest.fixture
def native_path(native, tmp_path) -> str:
    """`native`, written to disk -- what every tool below accepts as-is."""
    path = tmp_path / "front-door.pf2e.yaml"
    character.save(path, native)
    return str(path)


def test_resolve_input_loads_a_path(native_path, native):
    assert character.resolve_input(native_path) == native
    # A dict passed straight through is untouched, not round-tripped.
    assert character.resolve_input(native) is native


def test_resolve_input_rejects_no_file_at_that_path(tmp_path):
    with pytest.raises(FileNotFoundError):
        character.resolve_input(str(tmp_path / "nope.pf2e.yaml"))


def test_as_legacy_accepts_a_path(native_path, native):
    assert character.as_legacy(native_path) == character.as_legacy(native)


# --------------------------------------- every registered tool, every form


#: How to call each tool that takes a character: its other arguments. A level
#: here is not the character's current one. A new tool has to be added.
CALLS = {
    "build_list_available_feats": {"feat_category": "general", "level": 2},
    "build_list_ability_boost_options": {"source": "free"},
    "build_list_skill_increase_options": {},
    "build_check_prerequisite": {"feat_id": "toughness"},
    "build_validate_build": {"pfs_legal_only": True},
    "build_calculate_derived_stats": {},
    "build_list_available_spells": {"tradition": "arcane", "max_rank": 1, "traits": ["fire"]},
    "build_get_level_up_choices": {"target_level": 4},
    "build_to_pathbuilder_export": {},
    "build_render_character_sheet": {"output_path": "sheet.html", "level": 2},
    "build_validate_character": {},
    "build_character_at_level": {"level": 2},
    "build_export_pathbuilder": {"level": 2},
    "build_retrain_choice": {
        "level": 2, "slot": "skillFeat", "old_pick": "titan-wrestler", "new_pick": "quick-jump",
    },
    "build_save_character": {"output_path": "saved.pf2e.yaml", "overwrite": True},
    "build_edit_character": {"edits": [{"op": "set", "path": "/identity/currentLevel", "value": 2}]},
}

#: The tools that read the plan, which a Pathbuilder build doesn't have.
NATIVE_ONLY = {
    "build_validate_character", "build_character_at_level", "build_export_pathbuilder", "build_retrain_choice",
    "build_save_character", "build_edit_character",
}

#: The tools that make a file of the document, and so refuse one that doesn't match the schema.
STRICT = {"build_retrain_choice", "build_save_character", "build_edit_character"}

#: Parameters that take an object which is not the character the tool works on.
OTHER_OBJECTS = {
    ("build_import_pathbuilder", "export"),
    ("pfs_validate_chronicle", "chronicle_log"),
    ("pfs_render_chronicle_sheet", "chronicle_log"),
    # Optional there, and only compared: tests/test_pathbuilder_fetch.py.
    ("build_fetch_pathbuilder", "character"),
}


@pytest.fixture
def document() -> dict:
    """A valid 3rd-level character with what the two formats write differently:
    a skill increase, a feat with a choice in it and an item's skill bonus."""
    return {
        "schemaVersion": 1,
        "identity": {"name": "Front Door", "currentLevel": 3},
        "build": {
            "ancestry": "dwarf", "heritage": "death-warden-dwarf", "background": "field-medic", "class": "fighter",
            "keyAttribute": "str",
        },
        "plan": [
            {"level": 1, "attributeBoosts": {"class": ["str"], "free": ["str", "dex", "con", "wis"]},
             "choices": [{"slot": "skillTraining", "pick": "athletics"}]},
            {"level": 2, "choices": [{"slot": "skillFeat", "pick": "titan-wrestler"}]},
            {"level": 3, "choices": [
                {"slot": "skillIncrease", "pick": "athletics"},
                {"slot": "generalFeat", "pick": "assurance", "parameter": "medicine"},
            ]},
        ],
        "gear": {"carried": [{"item": "armbands-of-athleticism", "invested": True}]},
    }


@pytest.fixture
def call(conn, tmp_path):
    """Calls a tool as a client does, through the server."""
    feat_id = conn.execute("SELECT id FROM entries WHERE pack = 'feats' AND slug = 'toughness'").fetchone()["id"]

    def run(tool: str, given) -> dict:
        arguments = {"character": given, **CALLS[tool]}
        if "feat_id" in arguments:
            arguments["feat_id"] = feat_id
        if "output_path" in arguments:
            arguments["output_path"] = str(tmp_path / arguments["output_path"])
        return asyncio.run(mcp.call_tool(tool, arguments)).structured_content

    return run


def _takes_an_object(schema: dict) -> bool:
    kinds = {option.get("type") for option in schema.get("anyOf", [schema])}
    return not kinds <= {"string", "integer", "number", "boolean", "null", "array"}


def test_the_table_has_every_tool_that_takes_a_character():
    found = {
        (tool.name, parameter)
        for tool in asyncio.run(mcp.list_tools())
        for parameter, schema in tool.input_schema.get("properties", {}).items()
        if parameter == "character" or _takes_an_object(schema)
    }
    assert found - OTHER_OBJECTS == {(tool, "character") for tool in CALLS}


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_a_tool_answers_the_same_for_every_form(tool, document, call, conn, tmp_path):
    path = tmp_path / "character.pf2e.yaml"
    character.save(path, document)
    expected = call(tool, document)
    assert call(tool, str(path)) == expected
    assert "schema" not in json.dumps(expected.get("warnings", []))

    # An export describes one level, so it is made at the level asked about.
    level = CALLS[tool].get("level", document["identity"]["currentLevel"])
    envelope = character_import.to_pathbuilder(document, level, conn)
    for form in (envelope, envelope["build"], character.as_legacy(document, level, conn)):
        name = "Assurance (medicine)" if "_derivation" in form else "Assurance"
        if tool in NATIVE_ONLY:
            with pytest.raises(ToolError, match="build_import_pathbuilder"):
                call(tool, form)
            continue
        answer = call(tool, form)
        if tool == "build_render_character_sheet":
            # An export has no row for a skill increase or training to print.
            answer["bytes"] = expected["bytes"]
            if "_derivation" not in form:
                # Nor a place for the level its gear is from, which the call that made it reported.
                answer["warnings"] = [*envelope["warnings"], *answer["warnings"]]
        # Pathbuilder names a feat without the choice made in it.
        assert json.dumps(answer) == json.dumps(expected).replace("Assurance (medicine)", name)


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_a_misspelled_key_is_reported_by_every_tool(tool, document, call, conn):
    document["plan"][2]["choice"] = document["plan"][2].pop("choices")
    problem = "'choice' was unexpected"
    if tool in STRICT:
        with pytest.raises(ToolError, match=problem):
            call(tool, document)
        return
    answer = call(tool, document)
    if tool in ("build_validate_character", "build_character_at_level"):
        found = answer.get("issues") or answer["_derivation"]["schema_errors"]
        assert [problem in issue["message"] for issue in found] == [True]
        return
    assert problem in answer["warnings"][0] and "/plan/2" in answer["warnings"][0]
    assert json.dumps(answer).count(problem) == 1

    if tool not in NATIVE_ONLY:
        # What build_character_at_level returned is no better than its source.
        state = character.as_legacy(document, CALLS[tool].get("level"), conn)
        assert call(tool, state)["warnings"][0] == answer["warnings"][0]


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_what_is_not_a_character_is_refused_by_every_tool(tool, call, tmp_path):
    log = {"schemaVersion": 1, "character": {"name": "X"}, "chronicles": []}
    files = {
        "notes.md": ("# Notes\n\nJust prose.\n", "only a str"),
        "empty.yaml": ("", "holds nothing"),
        "broken.yaml": ("a: [1\nb: 2\n", "not valid YAML"),
        "log.json": (json.dumps(log), "chronicle log"),
        "package.json": ('{"name": "x", "version": "1"}', "none of the fields"),
        "list.yaml": ("- dwarf\n- fighter\n", "only a list"),
        "date.yaml": ("schemaVersion: 1\nwhen: 2026-13-45\n", "date.yaml: month must be in"),
        "deep.json": ("[" * 20000, "nested too deeply"),
    }
    cases = [
        ({}, "is empty"),
        (log, "chronicle log"),
        ({"log": log}, "chronicle log"),
        ({"success": False}, "none of the fields"),
        ({"success": True, "build": None}, "none of the fields"),
        (str(tmp_path / "missing.pf2e.yaml"), "No character file at"),
        (str(tmp_path), "Can't read a character from"),
        ("", "empty string"),
        ("~no-such-user/x.pf2e.yaml", "~no-such-user/x.pf2e.yaml: Could not determine home directory"),
        ("schemaVersion: 1\nidentity: {}\n", "read as a file path"),
    ]
    for name, (text, message) in files.items():
        (tmp_path / name).write_text(text)
        cases.append((str(tmp_path / name), message))
    (tmp_path / "scan.pdf").write_bytes(b"%PDF-1.7\n\xff\xfe\x00")
    cases.append((str(tmp_path / "scan.pdf"), "Can't read a character from"))

    for given, message in cases:
        with pytest.raises(ToolError, match=message) as caught:
            call(tool, given)
        assert len(str(caught.value)) < 500


def test_a_warning_stays_short_however_much_is_wrong(document):
    document["plan"] += [{"level": n, "choices": {"note": "long " * 500}} for n in range(4, 21)]
    warning = character.schema_warning(character.replay_problems(document))
    assert "/plan/3/choices" in warning and "and 14 more" in warning
    assert len(warning) < 1000


def test_the_import_report_is_not_a_schema_error(native):
    """Deleting `_import` is left to a person, and nothing replays from it."""
    assert "_import" in native
    assert "warnings" not in build_tools.calculate_derived_stats(native)
    assert character.check_structure(native)


def test_a_document_without_its_schema_version_is_still_a_document(document):
    """Not a Pathbuilder envelope, for having a `build` too."""
    expected = build_tools.calculate_derived_stats(document)
    del document["schemaVersion"]
    answer = build_tools.calculate_derived_stats(document)
    assert "'schemaVersion' is a required property" in answer.pop("warnings")[0]
    assert answer == expected


def test_a_home_directory_path_is_expanded(document, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    character.save(tmp_path / "hero.pf2e.yaml", document)
    assert character.resolve_input("~/hero.pf2e.yaml") == document


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_a_file_is_read_whatever_it_is_called_and_never_written(tool, document, call, conn, tmp_path, monkeypatch):
    """A relative path, and either format saved as JSON. Only the output path
    is written to, whichever file the character came from."""
    folder = tmp_path / "files"
    folder.mkdir()
    monkeypatch.chdir(folder)
    envelope = character_import.to_pathbuilder(document, 3, conn)
    (folder / "native.json").write_text(json.dumps(document))
    (folder / "export.json").write_text(json.dumps(envelope))
    before = {path.name: path.read_bytes() for path in folder.iterdir()}
    assert call(tool, "native.json") == call(tool, "../files/native.json") == call(tool, document)
    if tool in NATIVE_ONLY:
        with pytest.raises(ToolError, match="build_import_pathbuilder"):
            call(tool, "export.json")
    else:
        assert call(tool, "export.json") == call(tool, envelope)
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == before


# ------------------------------------------------- chronicles, in either home


@pytest.fixture
def log() -> dict:
    return {
        "schemaVersion": 2, "character": "Front Door", "startingLevel": 3, "startingCurrency": 15,
        "chronicles": [{
            "adventure": "8-02", "characterLevel": 3, "xp": {"start": 0, "gained": 4, "end": 4},
            "currency": {"start": 15, "gained": 10, "end": 25},
        }],
    }


def test_the_chronicle_tools_read_a_character_file(document, log, tmp_path, conn):
    """Which is where the chronicles are: there is no separate log to pass."""

    def run(tool, given, **more):
        return asyncio.run(mcp.call_tool(tool, {"chronicle_log": given, **more})).structured_content

    document["organizedPlay"] = {
        **{key: value for key, value in log.items() if key not in ("schemaVersion", "character")},
        "boonWishlist": [{"name": "A boon"}],
    }
    character.save(tmp_path / "front-door.pf2e.yaml", document)
    (tmp_path / "log.json").write_text(json.dumps(log))
    expected = run("pfs_validate_chronicle", log)
    assert expected["valid"] and expected["derived"]
    out = str(tmp_path / "chronicles.html")
    printed = run("pfs_render_chronicle_sheet", log, output_path=out)
    for given in (document, str(tmp_path / "front-door.pf2e.yaml"), str(tmp_path / "log.json")):
        assert run("pfs_validate_chronicle", given) == expected
        assert run("pfs_render_chronicle_sheet", given, output_path=out) == printed


def test_a_character_with_no_chronicles_is_not_an_empty_log(document):
    with pytest.raises(ValueError, match="no organizedPlay block"):
        character.chronicle_log(document)
