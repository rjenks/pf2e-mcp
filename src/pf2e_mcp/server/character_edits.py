"""Saving a character file, and small changes to one.

`build_save_character` writes what the other tools return as a document, and
`build_edit_character` changes a few things in one without its being repeated.
Neither judges a change by the rules: that is `build_validate_build`'s and, for
a choice already made, `build_retrain_choice`'s job.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError

from . import character as ch
from . import character_text, level_state, retraining
from .db import get_connection

_STRICT = ConfigDict(extra="forbid")


class SetField(TypedDict):
    """Set one field, whatever it is. A mapping on the way to it that isn't there is added."""

    __pydantic_config__ = _STRICT  # type: ignore[misc]
    op: Literal["set"]
    path: Annotated[str, Field(description=(
        "The field as a JSON Pointer, such as `/identity/currentLevel`. A number in it is a position in a "
        "list, counted from 0 (`/plan/3` is the fourth entry, not level 3), and `-` as the last part adds "
        "to the end of the list."
    ))]
    value: Annotated[Any, Field(description="What to put there, in the form the schema gives the field.")]


class RemoveField(TypedDict):
    """Take out one field or list entry."""

    __pydantic_config__ = _STRICT  # type: ignore[misc]
    op: Literal["remove"]
    path: Annotated[str, Field(description="The field or entry as a JSON Pointer, as for `set`.")]


class SetChoice(TypedDict):
    """Add a choice at a level, change one, or put another in its place."""

    __pydantic_config__ = _STRICT  # type: ignore[misc]
    op: Literal["set_choice"]
    level: Annotated[int, Field(ge=1, le=20, description="The level of the plan. It is added if the plan hasn't got it.")]
    choice: Annotated[dict[str, Any], Field(description=(
        "The choice as the plan records it: `slot`, `pick` and any of the other fields. If the level has a "
        "choice with this slot and pick, these fields are changed in it and the rest stay."
    ))]
    replaces: NotRequired[Annotated[str, Field(description=(
        "The pick in the same slot that this one takes the place of. What the old choice said about its own "
        "pick (parameter, note, dependsOn, role, status) goes; `grantedBy` and `alternatives` stay."
    ))]]


class RemoveChoice(TypedDict):
    """Take one pick out of a level."""

    __pydantic_config__ = _STRICT  # type: ignore[misc]
    op: Literal["remove_choice"]
    level: Annotated[int, Field(ge=1, le=20)]
    slot: str
    pick: str


class SetItem(TypedDict):
    """Add a carried item, or change the one there is."""

    __pydantic_config__ = _STRICT  # type: ignore[misc]
    op: Literal["set_item"]
    item: Annotated[dict[str, Any], Field(description=(
        "The entry as `gear.carried` records it: `item` (the slug) and any of `quantity`, `worn`, `runes` "
        "and so on. If the character carries this item, these fields are changed in it and the rest stay. "
        "For another entry of the same item, use `set` with the path `/gear/carried/-`."
    ))]


class RemoveItem(TypedDict):
    """Take a carried item out, however many there are of it."""

    __pydantic_config__ = _STRICT  # type: ignore[misc]
    op: Literal["remove_item"]
    item: Annotated[str, Field(description="The item's slug.")]


class KeepState(TypedDict):
    """Record the gear, coins and spells of now in the plan entry of the current
    level, for a later sheet of that level. Do it before raising the level."""

    __pydantic_config__ = _STRICT  # type: ignore[misc]
    op: Literal["keep_state"]


CharacterEdit = Annotated[
    SetField | RemoveField | SetChoice | RemoveChoice | SetItem | RemoveItem | KeepState, Field(discriminator="op")
]
_EDITS: TypeAdapter[list[Any]] = TypeAdapter(list[CharacterEdit])


# ---------------------------------------------------------------- the edits


def _pointer(*parts: Any) -> str:
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in parts)


def _parts(path: str) -> list[str]:
    if not path.startswith("/") or path == "/":
        raise ValueError(f"{path!r} is not the path of a field: it has to be like '/identity/currentLevel'")
    return [part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")]


def _index(within: list[Any], part: str, path: str) -> int:
    if not (part.isascii() and part.isdigit() and int(part) < len(within)):
        raise ValueError(f"{path}: the list has {len(within)} entries, counted from 0, and no {part!r}")
    return int(part)


def _step(within: Any, part: str, path: str) -> Any:
    if isinstance(within, list):
        return within[_index(within, part, path)]
    if isinstance(within, dict) and part in within:
        return within[part]
    raise ValueError(f"{path}: there is no {part!r} in the document")


def _set(document: dict[str, Any], edit: SetField) -> dict[str, Any]:
    path, value = edit["path"], copy.deepcopy(edit["value"])
    *way, last = _parts(path)
    within: Any = document
    for part, following in zip(way, [*way[1:], last]):
        if isinstance(within, dict) and part not in within:
            within[part] = [] if following == "-" else {}
        within = _step(within, part, path)
    if isinstance(within, list):
        if last == "-":
            within.append(value)
            return {"path": _pointer(*way, len(within) - 1), "to": value}
        at: Any = _index(within, last, path)
    elif isinstance(within, dict):
        at = last
    else:
        raise ValueError(f"{path}: what holds {last!r} is a single value")
    had = {"from": within[at]} if isinstance(within, list) or at in within else {}
    within[at] = value
    return {"path": path, **had, "to": value}


def _remove(document: dict[str, Any], edit: RemoveField) -> dict[str, Any]:
    path = edit["path"]
    *way, last = _parts(path)
    within: Any = document
    for part in way:
        within = _step(within, part, path)
    gone = _step(within, last, path)
    del within[int(last) if isinstance(within, list) else last]
    return {"path": path, "from": gone}


def _set_choice(document: dict[str, Any], edit: SetChoice) -> dict[str, Any]:
    level, choice, replaces = edit["level"], copy.deepcopy(edit["choice"]), edit.get("replaces")
    if not isinstance(choice.get("slot"), str) or not choice.get("pick"):
        raise ValueError("set_choice needs the choice's `slot` and `pick`")
    slot, plan = choice["slot"], document["plan"]
    if replaces is not None:
        held = retraining._find(document, level, slot, replaces)
        before = copy.deepcopy(held)
        if isinstance(held["pick"], list) and len(held["pick"]) > 1:
            if choice.keys() != {"slot", "pick"} or not isinstance(choice["pick"], str):
                raise ValueError(
                    f"{replaces!r} is one of several picks in its choice, so only one `pick` can take its place, "
                    "with no other fields"
                )
            held["pick"][held["pick"].index(replaces)] = choice["pick"]
        else:
            for key in (*retraining._ABOUT_THE_PICK, "status"):
                held.pop(key, None)
            held.update(choice)
    else:
        at = next((n for n, entry in enumerate(plan) if entry["level"] >= level), len(plan))
        if at == len(plan) or plan[at]["level"] != level:
            plan.insert(at, {"level": level})
        choices = plan[at].setdefault("choices", [])
        held = next((c for c in choices if c["slot"] == slot and c["pick"] == choice["pick"]), None)
        before = copy.deepcopy(held)
        if held is None:
            choices.append(held := choice)
        else:
            held.update(choice)
    where = next(
        _pointer("plan", n, "choices", m)
        for n, entry in enumerate(plan) for m, c in enumerate(entry.get("choices") or []) if c is held
    )
    return {"path": where, **({"from": before} if before else {}), "to": held}


def _remove_choice(document: dict[str, Any], edit: RemoveChoice) -> dict[str, Any]:
    level, slot, pick = edit["level"], edit["slot"], edit["pick"]
    held = retraining._find(document, level, slot, pick)
    where = next(
        _pointer("plan", n, "choices", m)
        for n, entry in enumerate(document["plan"]) for m, c in enumerate(entry.get("choices") or []) if c is held
    )
    document["plan"] = retraining._without(document, level, slot, pick)["plan"]
    if isinstance(held["pick"], list) and len(held["pick"]) > 1:
        return {"path": where + "/pick", "from": held["pick"], "to": [p for p in held["pick"] if p != pick]}
    return {"path": where, "from": held}


def _carried(document: dict[str, Any], slug: Any) -> int | None:
    """Where the one entry of an item is in `gear.carried`."""
    carried = (document.get("gear") or {}).get("carried") or []
    found = [n for n, entry in enumerate(carried) if entry["item"] == slug]
    if len(found) > 1:
        raise ValueError(
            f"{slug!r} is carried more than once: {', '.join(_pointer('gear', 'carried', n) for n in found)}. "
            "Use `set` or `remove` with the path of the one that is meant"
        )
    return found[0] if found else None


def _set_item(document: dict[str, Any], edit: SetItem) -> dict[str, Any]:
    item = edit["item"]
    if not item.get("item"):
        raise ValueError("set_item needs the slug of the item in `item`")
    at = _carried(document, item["item"])
    if at is None:
        return _set(document, {"op": "set", "path": "/gear/carried/-", "value": item})
    held = document["gear"]["carried"][at]
    before = copy.deepcopy(held)
    held.update(copy.deepcopy(item))
    return {"path": _pointer("gear", "carried", at), "from": before, "to": held}


def _remove_item(document: dict[str, Any], edit: RemoveItem) -> dict[str, Any]:
    at = _carried(document, edit["item"])
    if at is None:
        raise ValueError(f"The character doesn't carry {edit['item']!r}")
    return _remove(document, {"op": "remove", "path": _pointer("gear", "carried", at)})


def _keep_state(document: dict[str, Any], edit: KeepState) -> dict[str, Any]:
    before = next((
        {block: entry[block] for block in level_state.PARTS if block in entry}
        for entry in document["plan"] if entry["level"] == document["identity"].get("currentLevel", 1)
    ), None)
    index, kept = level_state.keep(document)
    if not kept:
        raise ValueError("the document records no gear, coins or spells to keep")
    return {"path": _pointer("plan", index), **({"from": before} if before else {}), "to": kept}


_APPLY: dict[str, Any] = {
    "set": _set,
    "remove": _remove,
    "set_choice": _set_choice,
    "remove_choice": _remove_choice,
    "set_item": _set_item,
    "remove_item": _remove_item,
    "keep_state": _keep_state,
}


# ---------------------------------------------------------------- the tools


def _given(character: Any) -> tuple[dict[str, Any], Path | None, list[str]]:
    """The document in `character`, without an import's report on itself; the
    file it came from, if it did; and what to say of it."""
    document = ch.to_plain(ch.require_native(ch.read_input(character)))
    source = Path(character).expanduser() if isinstance(character, str) else None
    if document.pop("_import", None) is None:
        return document, source, []
    return document, source, [
        "`_import`, the report on the import, is not part of the character and was left out. Settle what it "
        "asks with the user."
    ]


def _refuse_malformed(document: dict[str, Any], what: str) -> None:
    problems = ch.check_structure(document)
    if problems:
        raise ValueError(f"{what}: {ch.summarize_problems(problems, 10)}")


def _checked(document: dict[str, Any]) -> dict[str, Any]:
    conn = get_connection()
    try:
        report = ch.validate_document(document, conn)
    finally:
        conn.close()
    return {"valid": report["valid"], "issues": report["issues"]}


def _write(target: Path, document: dict[str, Any], basis: Path | None) -> tuple[str, list[str]]:
    """Save `document`, in the text of the file `basis` where that says the same."""
    text, kept = character_text.updated(basis.read_text(encoding="utf-8") if basis else None, document)
    ch.write_text(target, text)
    lost = f"The comments in {basis} could not be kept: it uses YAML that can't be changed in parts."
    return str(target.absolute()), [] if kept else [lost]


def save_character(character: ch.NativeCharacterInput, output_path: str, overwrite: bool = False) -> dict[str, Any]:
    """Save a character as a file: one just built, imported or changed.

    The file is the only copy of a character: this server keeps nothing between
    calls. Every tool with a `character` parameter takes its path from then on,
    which saves repeating the document. For a small change to a saved
    character use `build_edit_character`, and `build_retrain_choice` for one
    that has to follow the retraining rules.

    A document that doesn't match the schema is refused, with what is wrong,
    since the other tools could not read all of it. Anything else that
    `build_validate_character` finds is in `issues` and doesn't stop the
    save, so a character can be saved half built. The `_import` block of an
    imported character is left out.

    Args:
        character: A character document, or a path to a file holding one, to
            copy it. A Pathbuilder export has to go through
            `build_import_pathbuilder` first.
        output_path: Where to save it, ending in `.yaml` or `.yml`. The
            convention is a folder for each character, named for name, ancestry
            and class: `characters/AshKordun-Orc-Cleric/AshKordun.pf2e.yaml`.
            Folders that don't exist are made.
        overwrite: Replace the file if there is one. Without it, that is
            refused. A file that doesn't hold a character document is never
            replaced. Where the new document says the same as the file, the
            file's comments, order and layout are kept; what the document
            leaves out is gone. When `character` is a path, that file's
            comments are the ones kept.

    Returns:
        `saved_to`, the full path; `valid` and `issues`, as
        `build_validate_character` has them; and `warnings` about the saving.
    """
    document, source, warnings = _given(character)
    target = ch.output_target(output_path, document)
    _refuse_malformed(document, "Not saved, because the document doesn't match the character schema")
    basis = source
    if target.exists():
        if not overwrite:
            raise ValueError(f"{target} exists; pass overwrite=true to replace it, or choose another path")
        try:
            held = ch.native_input(str(target))
        except ValueError as exc:
            raise ValueError(f"{target} doesn't hold a character document, so it was not replaced: {exc}") from exc
        basis = source or target
        was, name = (held.get("identity") or {}).get("name"), document["identity"]["name"]
        if was != name:
            warnings.append(f"The file held {was!r}, which {name!r} has now replaced.")
    if not target.name.endswith(ch.SUFFIX):
        warnings.append(f"Character files are named like {ch.storage_path(document).name}, to be found as such.")
    saved_to, lost = _write(target, document, basis)
    return {"saved_to": saved_to, **_checked(document), "warnings": [*warnings, *lost]}


def edit_character(
    character: ch.NativeCharacterInput, edits: list[CharacterEdit], output_path: str | None = None
) -> dict[str, Any]:
    """Make small changes to a character: a choice at a level, a carried item,
    the current level, or any other field.

    `edits` are made in order, and either all of them or none. For example,
    to level a character up to 4th with a new feat and a rope:

        [{"op": "set", "path": "/identity/currentLevel", "value": 4},
         {"op": "set_choice", "level": 4,
          "choice": {"slot": "skillFeat", "pick": "titan-wrestler", "note": "Why."}},
         {"op": "set_item", "item": {"item": "rope", "quantity": 1}}]

    `set` and `remove` reach every field by its path; the others find a choice
    by its level, slot and pick, and an item by its slug. Before a level up,
    `{"op": "keep_state"}` as the first edit records what the character carries and
    casts at the level they leave, so that a sheet for it stays right. Ask the
    player whether they want that.

    **Only the file is checked, not the rules.** Run `build_validate_build` on
    the result for prerequisites, feat slots and skill caps. To swap a choice the
    character has already made, use `build_retrain_choice`, which applies the
    retraining rules and keeps the old pick on record; `replaces` here is for a
    plan or a mistake. Buying an item doesn't take its price: set
    `/gear/currency` as well, or the chronicle or ledger it was bought in.

    Args:
        character: A character document, or a path to a `.pf2e.yaml` file.
        edits: The changes, in order. Each has an `op`: `set`, `remove`,
            `set_choice`, `remove_choice`, `set_item`, `remove_item` or
            `keep_state`.
        output_path: Where to save the result; nothing is written without it.
            May be the file passed as `character`, in which only the lines
            that change are written anew; any other existing file is refused.

    Returns:
        `changes`: for each edit the `path` it changed, and what was there
        (`from`) and is now (`to`). `valid` and `issues` as
        `build_validate_character` has them for the result. `character` is the
        whole changed document, unless it was saved: then `saved_to` is the
        full path. A result that doesn't match the schema is refused.
    """
    try:
        edits = _EDITS.validate_python(edits)
    except ValidationError as exc:
        found = "; ".join(f"edits/{'/'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5])
        raise ValueError(f"The edits are not well formed: {found}") from None
    if not edits:
        raise ValueError("edits is empty, so there is nothing to change")
    document, source, warnings = _given(character)
    target = ch.output_target(output_path, document) if output_path else None
    if target:
        ch.refuse_other_file(target, source)
    changes = []
    for n, edit in enumerate(edits):
        try:
            changes.append(copy.deepcopy({"op": edit["op"], **_APPLY[edit["op"]](document, edit)}))
        except ValueError as exc:
            raise ValueError(f"edits/{n} ({edit['op']}): {exc}. Nothing was changed.") from exc
        except (AttributeError, KeyError, TypeError) as exc:
            # A misspelled key can be put right with `set` and `remove`; the rest
            # look for things where the schema has them.
            raise ValueError(
                f"edits/{n} ({edit['op']}): the document doesn't match the character schema where this looks. "
                f"Nothing was changed. {ch.summarize_problems(ch.check_structure(document), 3)}"
            ) from exc
    _refuse_malformed(document, "Nothing was changed, because the result doesn't match the character schema")

    result: dict[str, Any] = {"changes": changes, **_checked(document)}
    if target:
        result["saved_to"], lost = _write(target, document, source)
        warnings += lost
    else:
        result["character"] = document
    return {**result, "warnings": warnings}
