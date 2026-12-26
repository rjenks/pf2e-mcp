"""The rules every part of both hand-written schemas has to follow.

`character_schema.json` and `chronicle_schema.json` are what a model reads to
learn the format (through `build_character_schema` and `pfs_chronicle_schema`)
and what every file is checked against. A field added without a description is
one nobody will fill in correctly; an object added without
`additionalProperties: false` is one where a misspelled key is silently
ignored. These walk the whole of both files, so an addition anywhere in them is
held to the same rules.
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Iterator
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from pf2e_mcp.server import app, character, chronicle, chronicle_sheet, sheet

DIALECT = "https://json-schema.org/draft/2020-12/schema"

SCHEMAS = {"character": character.load_schema(), "chronicle": chronicle.load_schema()}

#: Keywords whose value is data, so that nothing below them is a schema.
_DATA_KEYWORDS = {"default", "enum", "const", "examples", "required"}


def _nodes(schema: Any, path: str = "#") -> Iterator[tuple[str, dict[str, Any]]]:
    """Every subschema with its path, whichever keyword it sits under."""
    if isinstance(schema, list):
        for index, item in enumerate(schema):
            yield from _nodes(item, f"{path}/{index}")
    if not isinstance(schema, dict):
        return
    yield path, schema
    for keyword, value in schema.items():
        if keyword in _DATA_KEYWORDS:
            continue
        if keyword in ("properties", "$defs"):
            for name, child in value.items():
                yield from _nodes(child, f"{path}/{keyword}/{name}")
        else:
            yield from _nodes(value, f"{path}/{keyword}")


def _is_object(node: dict[str, Any]) -> bool:
    kind = node.get("type")
    return kind == "object" or (isinstance(kind, list) and "object" in kind) or "properties" in node


def _problems(schema: dict[str, Any]) -> list[str]:
    """Everything in `schema` that breaks a rule."""
    found = []
    for path, node in _nodes(schema):
        for name, field in (node.get("properties") or {}).items():
            if not field.get("description"):
                found.append(f"{path}/properties/{name}: no description")
        if _is_object(node) and node.get("additionalProperties") is not False:
            # The one other shape allowed is a map, whose keys are data rather
            # than field names: `spells` by rank, `subclasses` by group. Both
            # its keys and its values have to be constrained instead.
            if (
                "properties" in node
                or not node.get("propertyNames")
                or not isinstance(node.get("additionalProperties"), dict)
            ):
                found.append(f"{path}: open to unknown keys")
        if node.get("type") == "array" and not node.get("items"):
            found.append(f"{path}: items not described")
    return found


@pytest.mark.parametrize("name", SCHEMAS)
def test_schema_follows_the_rules(name):
    schema = SCHEMAS[name]
    assert schema["$schema"] == DIALECT
    Draft202012Validator.check_schema(schema)
    assert not _problems(schema)


@pytest.mark.parametrize(
    "field, expected",
    [
        ({"type": "string"}, "no description"),
        ({"$ref": "#/$defs/slug"}, "no description"),
        ({"description": "x", "type": "object", "properties": {}}, "open to unknown keys"),
        ({"description": "x", "type": ["object", "null"]}, "open to unknown keys"),
        ({"description": "x", "type": "object", "additionalProperties": {}}, "open to unknown keys"),
        ({"description": "x", "oneOf": [{"type": "object"}, {"type": "null"}]}, "open to unknown keys"),
        ({"description": "x", "type": "array"}, "items not described"),
    ],
)
def test_a_careless_addition_is_caught(field, expected):
    """At any depth: here, on an item of carried gear."""
    schema = copy.deepcopy(SCHEMAS["character"])
    schema["$defs"]["gearItem"]["properties"]["added"] = field
    assert [p for p in _problems(schema) if "/gearItem/properties/added" in p and expected in p]


@pytest.mark.parametrize("name", SCHEMAS)
def test_every_ref_resolves_and_every_def_is_used(name):
    resolver = character._registry().resolver(base_uri=SCHEMAS[name]["$id"])
    refs = {node["$ref"] for _, node in _nodes(SCHEMAS[name]) if "$ref" in node}
    for ref in refs:
        assert resolver.lookup(ref).contents
    unused = {f"#/$defs/{d}" for d in SCHEMAS[name]["$defs"]} - refs
    assert not unused


# ------------------------------------------ the chronicle log, embedded


def test_the_character_schema_does_not_copy_a_chronicle_definition():
    """A chronicle's own shapes are referenced, so there is one of each."""
    own = SCHEMAS["chronicle"]["$defs"]
    assert not set(own) & set(SCHEMAS["character"]["$defs"])
    shapes = {frozenset(d["properties"]): name for name, d in own.items()}
    copied = {
        path: shapes[frozenset(node["properties"])]
        for path, node in _nodes(SCHEMAS["character"])
        if frozenset(node.get("properties") or ()) in shapes
    }
    assert not copied


def test_organized_play_agrees_with_the_standalone_log():
    """The log's top-level fields are not `$defs`, so `organizedPlay` states
    them again. They must accept the same values, and neither may gain a field
    the other lacks: a sheet hands the block to the standalone validator."""

    def constraints(field: dict[str, Any]) -> str:
        kept = {k: v for k, v in field.items() if k not in ("description", "default")}
        return json.dumps(kept, sort_keys=True).replace(SCHEMAS["chronicle"]["$id"], "")

    embedded = SCHEMAS["character"]["properties"]["organizedPlay"]["properties"]
    standalone = SCHEMAS["chronicle"]["properties"]
    assert set(standalone) - set(embedded) == {"schemaVersion", "character"}
    assert set(embedded) - set(standalone) == {"boonWishlist"}
    for name in set(embedded) & set(standalone):
        assert constraints(embedded[name]) == constraints(standalone[name]), name


# ------------------------------------------------------- the schema tools


@pytest.mark.parametrize(
    "tool, name", [("build_character_schema", "character"), ("pfs_chronicle_schema", "chronicle")]
)
def test_the_schema_tool_serves_the_schema(tool, name):
    result = asyncio.run(app.mcp.call_tool(tool, {}))
    served = json.loads(result.content[0].text)
    assert served["schema"] == SCHEMAS[name]
    assert served["schema_version"] == SCHEMAS[name]["properties"]["schemaVersion"]["const"]


# ------------------------------------------------- the pass, end to end


@pytest.fixture
def log() -> dict[str, Any]:
    return {
        "schemaVersion": 2,
        "character": "Test Subject",
        "startingLevel": 1,
        "startingCurrency": 15,
        "chronicles": [
            {
                "adventure": "8-02",
                "characterLevel": 1,
                "date": "2026-01-10",
                "xp": {"start": 0, "gained": 4, "end": 4},
                "currency": {"start": 15, "gained": 10, "spent": 0, "end": 25},
            }
        ],
    }


def _set(target: Any, path: tuple, value: Any) -> None:
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = value


#: One wrong type or unknown key at each depth, with the path reported for it.
#: Every one of these reads as "nothing recorded" through `.get(...) or {}`.
_MALFORMED = [
    (("typo",), 1, "/"),
    (("faction",), [], "/faction"),
    (("startingPurchases",), "rope", "/startingPurchases"),
    (("startingPurchases",), [{"item": "rope", "cost": 3}], "/startingPurchases/0"),
    (("chronicles",), {}, "/chronicles"),
    (("chronicles", 0), "8-02", "/chronicles/0"),
    (("chronicles", 0, "typo"), 1, "/chronicles/0"),
    (("chronicles", 0, "xp"), [], "/chronicles/0/xp"),
    (("chronicles", 0, "currency", "spend"), 3, "/chronicles/0/currency"),
    (("chronicles", 0, "currency", "gained"), "10", "/chronicles/0/currency/gained"),
    (("chronicles", 0, "reputation"), {}, "/chronicles/0/reputation"),
    (("chronicles", 0, "date"), "Jan 10", "/chronicles/0/date"),
]


@pytest.mark.parametrize("path, value, where", _MALFORMED)
def test_a_malformed_log_is_reported_and_goes_no_further(log, conn, path, value, where):
    _set(log, path, value)
    result = chronicle.validate_chronicle_log(log, conn)
    assert not result["valid"]
    assert {i["code"] for i in result["issues"]} == {"schema"}
    assert any(i["message"].startswith(f"{where}: ") for i in result["issues"])


@pytest.mark.parametrize("path, value, where", _MALFORMED)
def test_the_same_mistake_in_a_character_file_is_reported(minimal, log, path, value, where):
    del log["schemaVersion"], log["character"]
    minimal["organizedPlay"] = log
    assert not character.check_structure(minimal)
    _set(log, path, value)
    paths = [i["path"] for i in character.check_structure(minimal)]
    assert ("/organizedPlay" + where).rstrip("/") in paths


def test_an_unquoted_yaml_date_is_a_date_string(minimal, log):
    """YAML turns `date: 2026-01-10` into a date object by itself."""
    del log["schemaVersion"], log["character"]
    minimal["organizedPlay"] = log
    text = character.dumps(minimal).replace("'2026-01-10'", "2026-01-10")
    assert "date: 2026-01-10\n" in text
    document = character.loads(text)
    assert not character.check_structure(document)
    json.dumps(character.to_plain(document))
    assert character.dumps(document) == text


# --------------------------------------- what the sheets do with the result


def test_a_malformed_log_is_not_rendered(log, conn, tmp_path):
    log["typo"] = 1
    out = tmp_path / "log.html"
    with pytest.raises(ValueError, match="'typo' was unexpected"):
        chronicle_sheet.render_chronicle_sheet(log, str(out))
    assert not out.exists()


def test_a_malformed_record_does_not_stop_the_character_sheet(minimal, conn, tmp_path):
    minimal["organizedPlay"] = {"chronicles": ["8-02"]}
    out = tmp_path / "sheet.html"
    result = sheet.render_character_sheet(minimal, str(out))
    assert any("/chronicles/0" in w for w in result["warnings"])
    assert "/chronicles/0" in out.read_text(encoding="utf-8")


@pytest.mark.parametrize("keep", ["chronicles", None])
def test_a_valid_record_with_a_boon_wishlist_renders(minimal, log, conn, tmp_path, keep):
    """`boonWishlist` exists only in the character format, and `chronicles` is
    required only in the standalone one. Neither is a mistake here."""
    minimal["organizedPlay"] = {"boonWishlist": [{"name": "A boon"}]}
    if keep:
        minimal["organizedPlay"][keep] = log[keep]
    assert not character.check_structure(minimal)
    out = tmp_path / "sheet.html"
    result = sheet.render_character_sheet(minimal, str(out))
    assert not [w for w in result["warnings"] if "organizedPlay" in w]
    assert "adventures played" in out.read_text(encoding="utf-8").lower()
