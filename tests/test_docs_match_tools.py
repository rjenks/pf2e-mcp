"""The skill and the README describe the tools and the character format as they are.

A model follows the character-builder skill literally, so a tool renamed or a
field moved without it sends every build down a path that no longer exists.
These check the names in it, not the prose around them.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from pf2e_mcp.server import character
from pf2e_mcp.server.app import mcp

ROOT = Path(__file__).parent.parent
SKILL = (ROOT / ".claude/skills/pf2e-character-builder/SKILL.md").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")

TOOLS = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}

#: Named like a tool, but a parameter.
NOT_TOOLS = {"pfs_legal_only"}


def _call(tool: str, **arguments: Any) -> Any:
    return asyncio.run(mcp.call_tool(tool, arguments)).structured_content


def _schema_names(node: Any) -> Iterator[str]:
    """Every field name and enum value in a schema."""
    if isinstance(node, dict):
        yield from node.get("properties") or {}
        yield from (value for value in node.get("enum") or [] if isinstance(value, str))
        for child in node.values():
            yield from _schema_names(child)
    elif isinstance(node, list):
        for child in node:
            yield from _schema_names(child)


def test_every_tool_the_skill_names_is_registered():
    named = set(re.findall(r"\b(?:rules|build|pfs)_[a-z_]*[a-z]\b", SKILL)) - NOT_TOOLS
    assert len(named) > 20
    assert named <= set(TOOLS)


def test_every_argument_the_skill_passes_exists():
    calls = re.findall(r"\b((?:rules|build|pfs)_[a-z_]*[a-z])\(([^)]*)\)", SKILL)
    passed = {(tool, name) for tool, given in calls for name in re.findall(r"(\w+)=", given)}
    assert len(passed) > 5
    assert {(t, n) for t, n in passed if n not in TOOLS[t].input_schema["properties"]} == set()


def test_every_field_the_skill_names_is_in_the_schema():
    known = set(_schema_names(character.load_schema()))
    # `dependsOn`, `identity.currentLevel`, `notes[]`: camelCase, dotted or a list.
    paths = re.findall(r"`([a-z]+(?:[A-Z][A-Za-z]*)?(?:\.[a-z][A-Za-z]*)*(?:\[\])?)`", SKILL)
    fields = {p for p in paths if re.search(r"[A-Z.]|\[\]", p) and p != "shield.ac_raised"}
    assert {"dependsOn", "identity.currentLevel", "notes[]"} <= fields
    assert {f for f in fields if not set(f.removesuffix("[]").split(".")) <= known} == set()


def test_every_quick_reference_token_the_skill_names_is_valid():
    tokens = re.findall(r"`\{([a-z:]+)\}`", SKILL)
    assert len(tokens) > 5
    assert [t for t in tokens if not character.is_valid_quickref_token(t)] == []


def test_the_readme_table_lists_exactly_the_registered_tools():
    rows = re.findall(r"^\| (`(?:rules|build|pfs)_[^|]*)\|", README, re.MULTILINE)
    assert {name for row in rows for name in re.findall(r"`(\w+)`", row)} == set(TOOLS)


@pytest.mark.parametrize(
    ("tool", "arguments", "key"),
    [
        ("rules_search", {"query": "grapple"}, "result"),
        ("build_list_ancestries", {}, "result"),
        ("build_list_backgrounds", {}, "result"),
        ("build_list_classes", {}, "result"),
        ("build_list_equipment", {"filter": "longsword"}, "items"),
        ("build_list_available_feats", {"feat_category": "general"}, "available"),
        ("build_list_available_spells", {"tradition": "divine"}, "spells"),
        ("rules_list_subclass_options", {"tag": "cleric-doctrine"}, "result"),
    ],
)
def test_what_a_tool_lists_comes_with_the_slug_a_character_file_records(conn, tool, arguments, key):
    if "character" in TOOLS[tool].input_schema["properties"]:
        arguments = {**arguments, "character": {"name": "X", "class": "Cleric", "ancestry": "Dwarf", "level": 3}}
    listed = _call(tool, **arguments)[key]
    assert listed
    for entry in listed:
        row = conn.execute("SELECT slug FROM entries WHERE id = ?", (entry["id"],)).fetchone()
        assert entry["slug"] == row["slug"]
