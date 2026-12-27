"""`build_save_character` and `build_edit_character`: a character kept as a
file, with nothing in it changed but what was asked for."""

from __future__ import annotations

import asyncio
import copy
import os

import pytest

from pf2e_mcp.server import character, character_import, character_text
from pf2e_mcp.server.app import mcp
from pf2e_mcp.server.character_edits import edit_character, save_character
from pf2e_mcp.server.retraining import retrain_choice
from test_character_import import LIBRARY

pytestmark = pytest.mark.usefixtures("conn")

FILES = sorted(LIBRARY.glob(f"*/*{character.SUFFIX}"))

SOURCE = """\
# kept by hand
schemaVersion: 1

identity:
  currentLevel: 2   # soon 3
  name: "Test Subject"
# class before ancestry, on purpose
build:
  class: fighter
  ancestry: dwarf
  background: field-medic
plan:
  - level: 1
    attributeBoosts:
      free: [str, dex, con, wis]
    choices:
      # the opener
      - slot: classFeat
        pick: vicious-swing
        note: >-
          Folded by
          hand.
      - slot: skillTraining
        pick: [athletics, stealth]  # two of them
  # a level of planning
  - level: 4
    choices:
      - slot: skillFeat
        pick: titan-wrestler   # for the giants
gear:
  carried:
    # from the smith
    - item: longsword
      runes: [weapon-potency-1]
    # from a dragon
    - item: rope   # 50 ft

    - item: torch
      quantity: 5

# the rest is prose
story:
  backstory: |
    First paragraph.

    Second paragraph. # not a comment
"""


@pytest.fixture
def path(tmp_path):
    file = tmp_path / f"TestSubject{character.SUFFIX}"
    file.write_text(SOURCE, encoding="utf-8")
    return file


@pytest.fixture
def document() -> dict:
    return character.to_plain(character.loads(SOURCE))


def _changed(*swaps: tuple[str, str]) -> str:
    """The source with each of these texts, which it has once, replaced."""
    text = SOURCE
    for old, new in swaps:
        assert text.count(old) == 1
        text = text.replace(old, new)
    return text


# ------------------------------------------------------------------ saving


@pytest.mark.parametrize("file", FILES, ids=lambda file: file.parent.name)
def test_every_library_character_comes_back_as_it_was(file, tmp_path):
    text = file.read_text(encoding="utf-8")
    plain = character.resolve_input(str(file))
    for given in (plain, str(file)):
        target = tmp_path / type(given).__name__ / file.name
        result = save_character(given, str(target))
        assert result["saved_to"] == str(target) and result["valid"] and result["warnings"] == []
        assert target.read_text(encoding="utf-8") == text
    save_character(plain, str(target), overwrite=True)
    assert target.read_text(encoding="utf-8") == text


def test_a_file_is_replaced_only_when_told_to(path, document, tmp_path):
    document["identity"]["currentLevel"] = 3
    with pytest.raises(ValueError, match="overwrite=true"):
        save_character(document, str(path))
    assert path.read_text(encoding="utf-8") == SOURCE
    assert save_character(document, str(path), overwrite=True)["warnings"] == []
    assert path.read_text(encoding="utf-8") == _changed(("currentLevel: 2 ", "currentLevel: 3 "))

    document["identity"]["name"] = "Someone Else"
    assert "'Test Subject'" in save_character(document, str(path), overwrite=True)["warnings"][0]
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("held", ["# my shopping\n- rope\n", "name: x\nlevel: 3\nclass: Fighter\n", "a: [1\n", ""])
def test_a_file_that_is_no_character_is_never_replaced(document, tmp_path, held):
    other = tmp_path / "other.yaml"
    other.write_text(held)
    with pytest.raises(ValueError, match="doesn't hold a character document"):
        save_character(document, str(other), overwrite=True)
    assert other.read_text() == held


def test_what_is_refused_leaves_no_file(document, conn, tmp_path):
    target = tmp_path / "new" / f"x{character.SUFFIX}"
    export = character_import.to_pathbuilder(document, 2, conn)
    for given in (export, export["build"]):
        with pytest.raises(ValueError, match="build_import_pathbuilder"):
            save_character(given, str(target))
    with pytest.raises(ValueError, match=r"TestSubject-Dwarf-Fighter/TestSubject\.pf2e\.yaml"):
        save_character(document, str(tmp_path / "x.json"))
    document["plan"][0]["choice"] = []
    document["build"].pop("class")
    with pytest.raises(ValueError, match="'class' is a required property.*'choice' was unexpected"):
        save_character(document, str(target))
    assert list(tmp_path.iterdir()) == []


def test_a_finding_is_told_and_does_not_stop_the_save(document, tmp_path):
    document["plan"][0]["choices"][0]["pick"] = "no-such-feat"
    target = tmp_path / "folder" / "subject.yaml"
    result = save_character(document, str(target))
    assert not result["valid"] and [i["code"] for i in result["issues"] if i["level"] == "error"] == ["unknown_slug"]
    assert "TestSubject.pf2e.yaml" in result["warnings"][0]
    assert character.resolve_input(str(target)) == document


def test_an_import_is_saved_without_its_report(document, conn, tmp_path):
    imported = character_import.from_pathbuilder(character_import.to_pathbuilder(document, 2, conn), conn)
    assert "_import" in imported
    result = save_character(imported, str(tmp_path / f"x{character.SUFFIX}"))
    assert "`_import`" in result["warnings"][0]
    assert "_import" in imported
    saved = character.resolve_input(result["saved_to"])
    assert saved == {key: value for key, value in imported.items() if key != "_import"}


def test_prose_is_written_as_paragraphs(document, tmp_path):
    prose = "# Heading\n\nOne: *two*.\n\n  - three\n"
    document["notes"] = [{"heading": "h", "body": body} for body in (prose, " led in\nby a space", "tab\t\x07\nbell", "a\n\n")]
    result = save_character(document, str(tmp_path / f"x{character.SUFFIX}"))
    text = (tmp_path / f"x{character.SUFFIX}").read_text(encoding="utf-8")
    assert "    body: |\n      # Heading\n\n      One: *two*.\n" in text
    assert character.resolve_input(result["saved_to"]) == document


def test_yaml_that_cannot_be_changed_in_parts(document, path):
    """An alias stands in two places, so a change in one means writing it anew."""
    path.write_text(_changed(("- item: longsword", "- &a\n      item: longsword"), ("- item: torch\n      quantity: 5", "- *a")))
    given = character.resolve_input(str(path))
    given["gear"]["carried"][0]["worn"] = True
    assert "comments" in save_character(given, str(path), overwrite=True)["warnings"][0]
    assert character.resolve_input(str(path)) == given


# ----------------------------------------------------------------- editing


def test_only_the_lines_that_change_are_written(path):
    result = edit_character(str(path), [
        {"op": "set", "path": "/identity/currentLevel", "value": 3},
        {"op": "set_choice", "level": 1, "replaces": "vicious-swing", "choice": {"slot": "classFeat", "pick": "sudden-charge"}},
        {"op": "set_choice", "level": 2, "choice": {"slot": "skillFeat", "pick": "cat-fall"}},
        {"op": "remove_choice", "level": 1, "slot": "skillTraining", "pick": "stealth"},
        {"op": "remove_item", "item": "longsword"},
        {"op": "set_item", "item": {"item": "torch", "quantity": 4}},
        {"op": "set_item", "item": {"item": "backpack", "worn": True}},
        {"op": "set", "path": "/gear/currency/gp", "value": 7},
    ], output_path=str(path))
    assert result["saved_to"] == str(path) and "character" not in result and result["valid"]
    assert path.read_text(encoding="utf-8") == _changed(
        ("currentLevel: 2 ", "currentLevel: 3 "),
        ("pick: vicious-swing\n        note: >-\n          Folded by\n          hand.\n", "pick: sudden-charge\n"),
        ("pick: [athletics, stealth]  # two of them\n",
         "pick:\n          - athletics\n  - level: 2\n    choices:\n      - slot: skillFeat\n        pick: cat-fall\n"),
        ("    # from the smith\n    - item: longsword\n      runes: [weapon-potency-1]\n", ""),
        ("quantity: 5\n", "quantity: 4\n    - item: backpack\n      worn: true\n  currency:\n    gp: 7\n"),
    )
    assert [(c["op"], c["path"], c.get("from"), c.get("to")) for c in result["changes"]][:3] == [
        ("set", "/identity/currentLevel", 2, 3),
        ("set_choice", "/plan/0/choices/0",
         {"slot": "classFeat", "pick": "vicious-swing", "note": "Folded by hand."},
         {"slot": "classFeat", "pick": "sudden-charge"}),
        ("set_choice", "/plan/1/choices/0", None, {"slot": "skillFeat", "pick": "cat-fall"}),
    ]


def test_without_a_path_the_document_is_returned(document, path):
    before = copy.deepcopy(document)
    edits = [
        {"op": "set_choice", "level": 4, "choice": {"slot": "skillFeat", "pick": "titan-wrestler", "note": "Why."}},
        {"op": "set", "path": "/notes/-", "value": {"heading": "h", "body": "b"}},
        {"op": "remove", "path": "/plan/0/choices/1/pick/0"},
    ]
    result = edit_character(document, edits)
    assert document == before and "saved_to" not in result
    assert result["character"]["plan"][1]["choices"] == [{"slot": "skillFeat", "pick": "titan-wrestler", "note": "Why."}]
    assert result["character"]["notes"] == [{"heading": "h", "body": "b"}]
    assert result["character"]["plan"][0]["choices"][1]["pick"] == ["stealth"]
    assert edit_character(str(path), edits) == result
    assert path.read_text(encoding="utf-8") == SOURCE


def test_one_of_several_picks_is_replaced_in_its_place(document):
    swap = {"op": "set_choice", "level": 1, "replaces": "athletics", "choice": {"slot": "skillTraining", "pick": "arcana"}}
    changed = edit_character(document, [swap])["character"]
    assert changed["plan"][0]["choices"][1]["pick"] == ["arcana", "stealth"]


@pytest.mark.parametrize("edit, message", [
    ({"op": "set", "path": "identity/name", "value": "x"}, "not the path of a field"),
    ({"op": "set", "path": "/plan/9/note", "value": "x"}, "the list has 2 entries"),
    ({"op": "set", "path": "/identity/name/first", "value": "x"}, "is a single value"),
    ({"op": "set", "path": "/identity/level", "value": 3}, "'level' was unexpected"),
    ({"op": "remove", "path": "/build/deity"}, "there is no 'deity'"),
    ({"op": "remove", "path": "/build/class"}, "'class' is a required property"),
    ({"op": "remove_choice", "level": 1, "slot": "classFeat", "pick": "cat-fall"}, "It has 'vicious-swing'"),
    ({"op": "set_choice", "level": 1, "choice": {"slot": "classFeat"}}, "needs the choice's `slot` and `pick`"),
    ({"op": "set_choice", "level": 21, "choice": {"slot": "classFeat", "pick": "x"}}, "less than or equal to 20"),
    ({"op": "remove_item", "item": "lantern"}, "doesn't carry 'lantern'"),
    ({"op": "remove_item", "slug": "rope"}, "edits/1/remove_item/item: Field required"),
    ({"op": "rename"}, "does not match any of the expected tags"),
])
def test_all_edits_are_made_or_none(path, edit, message):
    with pytest.raises(ValueError, match=message):
        edit_character(str(path), [{"op": "set", "path": "/identity/currentLevel", "value": 1}, edit], str(path))
    assert path.read_text(encoding="utf-8") == SOURCE


def test_an_item_carried_twice_is_told_apart_by_its_path(document):
    document["gear"]["carried"].append({"item": "rope"})
    with pytest.raises(ValueError, match="/gear/carried/1, /gear/carried/3"):
        edit_character(document, [{"op": "remove_item", "item": "rope"}])


def test_a_misspelled_key_can_be_put_right(path):
    broken = _changed(("    # from the smith\n", "    # from the smith\n    - itme: shield\n"))
    path.write_text(broken, encoding="utf-8")
    with pytest.raises(ValueError, match="'itme' was unexpected"):
        edit_character(str(path), [{"op": "remove_item", "item": "rope"}], str(path))
    edit_character(str(path), [{"op": "remove", "path": "/gear/carried/0"}], str(path))
    assert path.read_text(encoding="utf-8") == _changed(("    # from the smith\n", ""))


def test_no_other_file_is_edited_over(document, path, tmp_path):
    level = [{"op": "set", "path": "/identity/currentLevel", "value": 3}]
    with pytest.raises(ValueError, match="not overwriting"):
        edit_character(document, level, str(path))
    copied = tmp_path / "copy.pf2e.yaml"
    edit_character(str(path), level, str(copied))
    assert path.read_text(encoding="utf-8") == SOURCE
    assert copied.read_text(encoding="utf-8") == _changed(("currentLevel: 2 ", "currentLevel: 3 "))
    if hasattr(os, "symlink"):
        link = tmp_path / "link.yaml"
        link.symlink_to(path)
        edit_character(str(link), level, str(link))
        assert link.is_symlink() and path.read_text(encoding="utf-8") == copied.read_text(encoding="utf-8")


def test_retraining_keeps_the_comments_below_a_choice(path):
    result = retrain_choice(str(path), 4, "skillFeat", "titan-wrestler", "quick-jump", output_path=str(path))
    assert result["legal"]
    assert path.read_text(encoding="utf-8") == _changed((
        "pick: titan-wrestler   # for the giants\n",
        "pick: quick-jump   # for the giants\n        alternatives:\n          - pick: titan-wrestler\n",
    ))


def test_both_work_through_the_server(document, tmp_path):
    def call(tool, **arguments):
        return asyncio.run(mcp.call_tool(tool, arguments)).structured_content

    saved = call("build_save_character", character=document, output_path=str(tmp_path / "x.pf2e.yaml"))["saved_to"]
    edits = [{"op": "set_item", "item": {"item": "rope", "quantity": 2}}, {"op": "remove", "path": "/story"}]
    call("build_edit_character", character=saved, edits=edits, output_path=saved)
    document["gear"]["carried"][1]["quantity"] = 2
    del document["story"]
    assert character.resolve_input(saved) == document


# ------------------------------------------------------------- the text of it


@pytest.mark.parametrize("change", [
    lambda d: d["gear"]["carried"].reverse(),
    lambda d: d["gear"].update(carried=[{"item": "lamp"}]),
    lambda d: d["gear"]["carried"].insert(0, {"item": "lamp", "note": "a: b # c"}),
    lambda d: d["plan"].insert(1, {"level": 3, "note": "One.\n\nTwo."}),
    lambda d: d["plan"][0]["choices"][0].pop("slot"),
    lambda d: d["identity"].update(name=None, currentLevel="yes"),
    lambda d: d.update(story={}, build={"class": ["a", {"b": [1]}]}),
    lambda d: d["plan"][0]["attributeBoosts"]["free"].pop(),
    lambda d: (d.pop("schemaVersion"), d.pop("story")),
])
def test_any_change_reads_back_and_keeps_the_rest(document, change):
    change(document)
    text, kept = character_text.updated(SOURCE, document)
    assert kept and character.to_plain(character.loads(text)) == document
    assert text.startswith("# kept by hand\n")
