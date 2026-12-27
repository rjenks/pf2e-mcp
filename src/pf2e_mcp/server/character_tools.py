"""Tool surface over the native character format.

The model half of this project's contract: `build_character_schema` teaches a
caller what a character file looks like, and `build_validate_character` tells
them whether the one they wrote is right. The format itself, and both layers of
checking, are in server/character.py.
"""

from __future__ import annotations

import sqlite3
from typing import Annotated, Any

import httpx
from pydantic import Field

from . import character as ch
from . import character_import as imports
from . import character_replay as replay
from .db import get_connection


def character_schema() -> dict[str, Any]:
    """Return the JSON Schema for a character file.

    A character file is one YAML document holding everything about one
    character: the level-by-level build plan from 1st to 20th, the level they
    have actually reached, the gear they carry, their Organized Play record,
    and their backstory and party introduction. It replaces the Pathbuilder
    JSON export, the companion markdown design document, the per-level snapshot
    exports and the chronicle sidecar that were previously maintained as
    separate, unlinked files.

    Two things about the shape are worth understanding before writing one.

    **The plan is the source of truth, and state is derived from it.** Nothing
    in the file records what the character's proficiencies, attributes or Hit
    Points are. `plan` holds the choices made at each level and
    `identity.currentLevel` says how far along the character is; everything
    else is replayed from those on demand, so there is no second copy to
    contradict the first. This is why a 3rd-level character can carry a plan
    through 20th in the same file, and why asking for a sheet at any level is
    the same operation.

    **Rules content is referenced by slug, not by name.** A slug is the `slug`
    column of the rules database -- the entry name lowercased and hyphenated,
    as in 'soul-warden-dedication'. Every tool here resolves them exactly, and
    a slug that does not exist is reported rather than fuzzily matched onto
    something else.

    Prose has typed homes: `story.backstory` and `story.introduction` for
    narrative, a `note` on each individual choice for why that pick was made,
    and `notes[]` for longer analysis that belongs with the character but not
    with one choice. Notes about the *tools* belong in the issue tracker
    instead.

    Call this before authoring or editing a character file by hand.
    """
    return {
        "schema": ch.load_schema(),
        "schema_version": ch.SCHEMA_VERSION,
        "storage": "characters/AshKordun-Orc-Cleric/AshKordun.pf2e.yaml",
        "notes": [
            "One folder per character, holding the .pf2e.yaml alongside "
            "everything else about them -- rendered sheets, chronicle scans, a "
            "portrait. Two builds of the same character collide on that path, "
            "so a variant needs its own `identity.name`.",
            "YAML, not JSON: these files carry multi-paragraph prose, and are "
            "edited by hand as well as written by this server. Comments and "
            "key order are preserved across a tool write.",
            "Only `schemaVersion`, `identity` and `build` and `plan` are "
            "required. A character part-way through being built is a valid "
            "file with a short plan.",
            "A level above `identity.currentLevel` is intent, not a claim. "
            "Recording levels the character has not reached is the point of "
            "the format.",
            "`automatic` on a plan level is informational. Features a class "
            "grants automatically are derived from the class progression "
            "whether or not they are listed.",
            "`proficiencyOverrides` is an escape hatch for training that "
            "cannot be derived -- a dedication granting 'a skill of your "
            "choice', say. Each one must name its source, and validation "
            "reports any that derivation has caught up with.",
        ],
    }


def validate_character(character: ch.NativeCharacterInput) -> dict[str, Any]:
    """Check that a character file is well formed and internally consistent.

    Runs two layers. The **structural** layer checks the document against the
    schema: required fields, value types, unrecognised keys, enum membership.
    The **semantic** layer checks what a schema cannot express -- plan levels
    in ascending order and not repeated, the current level actually covered by
    the plan, attribute boosts from a single source not doubling up on one
    attribute, every slug resolving to a real rules entry, every subclass
    choice made, by its own tag and with an option of the class, an Organized
    Play record that agrees with the build it now sits beside and passes
    everything `pfs_validate_chronicle` checks, and a gold journal (`ledger`)
    that sums to the currency actually on hand.

    Structural failure stops the run. Telling someone a feat does not exist is
    noise when the real problem is that `plan` is a string.

    Every finding names the field it is about as a JSON Pointer, so a caller
    fixing the file knows where to look:

        {"level": "error", "code": "unknown_slug",
         "path": "/plan/3/choices/0/pick",
         "message": "No rules entry with slug 'combat-grabb'."}

    Args:
        character: A character document matching the schema returned by
            `build_character_schema`, or a path to a `.pf2e.yaml` file
            holding one.

    This checks the *file*, not the *build*. Whether the character's feats meet
    their prerequisites, whether they have spent more feats than their level
    grants, and whether every option is legal for Organized Play are
    `build_validate_build`'s questions, asked against the state this document
    replays to.
    """
    character = ch.native_input(character)
    conn = get_connection()
    try:
        return ch.validate_document(character, conn)
    finally:
        conn.close()


def character_at_level(
    character: ch.NativeCharacterInput, level: int | None = None
) -> dict[str, Any]:
    """Work out what a character looks like at a given level.

    A character file records the choices made at each level and nothing about
    their consequences. This replays the plan from 1st level up to `level` and
    returns the resulting state -- attributes, proficiency ranks, feats,
    automatic class features, skills and Lores, gear and spellcasting -- in the
    Pathbuilder shape that `build_calculate_derived_stats`,
    `build_validate_build` and `build_render_character_sheet` all accept. Pass
    the result straight to any of them.

    Because nothing is stored, any level is as cheap as any other: this is how
    to see a 10th-level plan's numbers on a 3rd-level character, or to render
    the sheet the character had five levels ago. It replaces keeping separate
    per-level export files.

    The result carries a `_derivation` key explaining itself -- which class
    features granted which proficiency bumps and at what level, where each
    trained skill came from, what contributed Hit Points or may do so
    (`hit_points`, with `counted` and `not_counted`), every kind of Speed
    (`speeds`; `attributes.speed` is the land Speed with everything in it), the
    invested apex item whose bonus is in the attributes (`apex`), and any
    `proficiencyOverrides` that derivation has caught up with and that can now
    be deleted, that it contradicts, or that name no proficiency.
    Underscore-prefixed keys are stripped from a Pathbuilder export, so this
    never leaks into a file meant for Pathbuilder.

    Gear, coins and spells are recorded as they are at the character's current
    level, and an entry of the plan can record those of its own level. At any
    other level the result has the latest that is recorded at or below it. What
    has no such record is still that of the current level, and so are
    the numbers worked out from it. `_derivation.as_recorded` then has the
    `level` they are from, `what` is from it ("gear", "coins", "spells") and a
    `note` to pass on, which names items above the level asked for. Otherwise it
    is None.

    A document that doesn't quite match the schema is still replayed, with each
    problem in `_derivation.schema_errors`: check it, because whatever is
    recorded under a misspelled key is missing from the result.

    Args:
        character: A character document matching `build_character_schema`,
            or a path to a `.pf2e.yaml` file holding one.
        level: Which level to replay to, 1-20. Defaults to the character's
            `identity.currentLevel`. A level beyond the plan's coverage is
            allowed and returns what the plan does cover, saying so in
            `_derivation.notes`.
    """
    character = ch.native_input(character)
    conn = get_connection()
    try:
        return replay.at_level(character, level, conn)
    finally:
        conn.close()


def import_pathbuilder(export: dict[str, Any]) -> dict[str, Any]:
    """Convert a Pathbuilder export into a character document.

    Takes either the `{"success": true, "build": {...}}` envelope Pathbuilder
    produces or a bare build object, and returns a document in the native
    format -- ready to check with `build_validate_character` and to save with
    `build_save_character` as `characters/AshKordun-Orc-Cleric/AshKordun.pf2e.yaml`.

    A Pathbuilder file records more than it looks: each feat tuple carries the
    level and the slot it was taken in, so the plan is *reconstructed* level by
    level rather than guessed. Levels above the character's current one come
    back empty, because the export has nothing to say about them -- filling
    those in is the reason to move to this format.

    Three things import cannot recover, and reports rather than invents:

    - **Reasons.** No export records why a pick was made. Where prose had been
      smuggled into a feat tuple's "choice" slot, it is rescued into that
      choice's `note`.
    - **Proficiency the rules data cannot derive.** Anything the export rates
      higher than replaying the plan reaches becomes a `proficiencyOverride`
      sourced to `pathbuilder-import`. Each is a claim worth reviewing: either
      a genuine feat grant nothing models yet, or a gap in derivation. Its
      `level` is the export's, so a replay of an earlier level goes without it:
      correct it where the player knows when they gained the rank.
    - **Attributes that disagree with their own boosts.** An export's scores
      and its boost list are two statements of the same thing, and when they
      differ one is wrong. Reported in `_import.attribute_mismatch` rather than
      resolved. An apex item's bonus, which an export includes in its scores, is
      not a difference as long as the item is in the export's gear. Which apex
      item counts, or which attribute was chosen for it, is taken from the
      scores where the export doesn't say: see `_import.inferred_apex`.
      Hit Points that the plan doesn't account for, or has more of than the
      export states, are in `_import.hit_point_mismatch`. The one case resolved
      is a feat such as General Training that gave an unnamed feat which can
      only be Toughness: `_import.inferred_feat` says so. A Speed that differs
      from the plan's is in `_import.speed_mismatch`.
    - The export doesn't say which save a monk's Path to Perfection raised. It is
      recorded where the final ranks allow one answer (`_import.inferred_rank_picks`);
      ask the user for the rest (`_import.open_rank_picks`).
    - What a background, heritage, class feature or feat leaves to the player is
      recorded where the export shows it: the skill beside the background's name
      or told by the feat that goes with it, the feats, with what gave each as
      `grantedBy`. `_import.open_feat_picks` says what it doesn't show.

    The `_import` block carries all of that, plus any name that resolved to no
    rules entry, subclass choices the export does not name an option of
    (`unrecorded_subclass_choices`), and parts of the export this format has no
    field for, each kept as an entry of `notes` (`not_imported`): familiars,
    companions, rituals, formulas and a second class. A caster whose export lists more spells than it
    has prepared has the others in `spellbook`. With a
    `replay_error`, the export's ranks were not compared or recorded at all.
    `renamed` lists the names that were read as another entry: Pathbuilder's own
    label for one ("Chosen One" for Chosen of Lamashtu) or a legacy name (Mage
    Hand, now Telekinetic Hand). Show the user those of spells and items: the
    Remaster version can do something else than the one they had.
    Skill ranks that the character's training and increases don't add up to are
    in `skill_shortfall`, as the number missing; the increases that can be
    placed are in the plan all the same.
    Review it: it is a report on the conversion, not part of the character, and
    `build_save_character` leaves it out.

    The id a build was fetched by isn't recorded: it belongs to the player's
    Pathbuilder account, not to this character (see `build_fetch_pathbuilder`).

    Args:
        export: A Pathbuilder export object or bare build.
    """
    if not isinstance(export, dict) or not export:
        raise ValueError("export must be a non-empty Pathbuilder export object")
    conn = get_connection()
    try:
        return imports.from_pathbuilder(export, conn)
    finally:
        conn.close()


@ch.warns_of_schema_errors
def export_pathbuilder(
    character: ch.NativeCharacterInput, level: int | None = None
) -> dict[str, Any]:
    """Render a character at a given level as a Pathbuilder export.

    Replays the plan to `level` and wraps the result in Pathbuilder's
    `{"success": true, "build": {...}}` envelope, in the shape and spelling of
    Pathbuilder's own exports, which tools such as Pathmuncher read. What that
    file has no place for is left out: reasons, the ledger, and the level each
    skill was increased at. `warnings`, beside `build`, names anything written in
    a way that another program may not read, such as mythic runes, and what is
    left out that changes a number, such as runes that doubling rings copy. It
    also says so when gear, coins and spells are those of the current level and
    the export is for another. Tell the user.

    Because any level replays as cheaply as any other, this is also how to get
    the character as they were five levels ago, or as they will be at 20th,
    without keeping separate files for each.

    Args:
        character: A character document matching `build_character_schema`,
            or a path to a `.pf2e.yaml` file holding one.
        level: Which level to export, 1-20. Defaults to the character's
            `identity.currentLevel`.
    """
    character = ch.native_input(character)
    conn = get_connection()
    try:
        return imports.to_pathbuilder(character, level, conn)
    finally:
        conn.close()


# Pathbuilder's JSON endpoint sits behind Cloudflare bot management, which
# scores the shape of the request rather than checking for a human. Foundry's
# Pathbuilder importer is an ordinary browser `fetch()` and is served normally;
# a default httpx or curl User-Agent draws the managed challenge instead. These
# headers ask for the same treatment Foundry already gets from a documented,
# machine-readable endpoint.
_PATHBUILDER_URL = "https://pathbuilder2e.com/json.php"
_PATHBUILDER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


def _differences(build: dict[str, Any], document: dict[str, Any], conn: sqlite3.Connection) -> list[str]:
    """How a fetched build and a character file disagree on who the character is."""
    identity, chosen = document.get("identity") or {}, document.get("build") or {}
    found = []
    if str(build.get("name") or "").strip().casefold() != str(identity.get("name") or "").strip().casefold():
        found.append(f"name: {build.get('name')!r} in the export, {identity.get('name')!r} in the file")
    for field, pack in (("class", "classes"), ("ancestry", "ancestries")):
        name = build.get(field)
        if (imports._slug_for(conn, name, (pack,)) or name) != chosen.get(field):
            found.append(f"{field}: {name!r} in the export, {chosen.get(field)!r} in the file")
    if build.get("level") != identity.get("currentLevel"):
        found.append(f"level: {build.get('level')} in the export, {identity.get('currentLevel')} in the file")
    return found


def fetch_pathbuilder(
    character_id: int | str,
    character: Annotated[
        dict[str, Any] | str | None,
        Field(description=(
            "The character this should be, to have the two compared: a character document, or the path "
            "to its `.pf2e.yaml` file."
        )),
    ] = None,
) -> dict[str, Any]:
    """Fetch the build last exported from a Pathbuilder account, by the id in
    its Export -> JSON link.

    Returns Pathbuilder's `{"success": true, "build": {...}}` envelope, which
    goes straight into `build_import_pathbuilder`, with `_fetched` added: the
    name, class, ancestry and level of what came back.

    **The id belongs to a Pathbuilder account, not to a character.** Every
    export from an account has the same id and replaces the one before, so what
    comes back is whichever character the player exported last, as it stood
    then. A fetch for one character can return another, complete and with
    `success: true`. Always check `_fetched` against the character you want.
    With `character`, that is done here: any difference is listed in `_differences`,
    and `_warning` says what it means.

    Editing in Pathbuilder doesn't update the export either. To get a character
    as they are now, ask the player to open it and use Export -> JSON first.

    **Pathbuilder is not upstream of a character file.** This project's format
    records levels above the one reached, the reasoning behind each pick, and
    what depends on what; none of that survives a Pathbuilder round trip. Use
    this to pull a build in for the first time, or to diff an existing file
    against what the player has been editing -- not to overwrite a maintained
    file.

    Args:
        character_id: The number after `?id=` in the export URL.
        character: The character this should be, if there is a file for it.

    Returns:
        The export envelope, or `{"error": ...}` naming which of the three
        lookalike failures occurred: a bot challenge, an id with no export, or
        a transport error.
    """
    try:
        ident = int(str(character_id).strip())
    except (TypeError, ValueError):
        return {"error": f"character_id must be a number; got {character_id!r}."}
    document = None if character is None else ch.native_input(character)

    try:
        response = httpx.get(
            _PATHBUILDER_URL,
            params={"id": ident},
            headers=_PATHBUILDER_HEADERS,
            timeout=20,
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        return {"error": f"Could not reach Pathbuilder: {exc}"}

    if response.status_code != 200:
        return {
            "error": (
                f"Pathbuilder returned HTTP {response.status_code} for id {ident}. "
                "A 403 is usually Cloudflare rather than a bad id."
            )
        }

    try:
        payload = response.json()
    except ValueError:
        # HTML where JSON belongs is the managed challenge, not a bad id --
        # worth saying so, since the two are indistinguishable to a caller.
        snippet = response.text.lstrip()[:80]
        hint = (
            "Cloudflare served a bot challenge instead of the export."
            if "<" in snippet
            else "Pathbuilder returned something that isn't JSON."
        )
        return {"error": f"{hint} First bytes: {snippet!r}"}

    if not isinstance(payload, dict):
        return {"error": f"Expected a JSON object from Pathbuilder, got {type(payload).__name__}."}

    if payload.get("success") is False or not isinstance(payload.get("build"), dict):
        return {
            "error": (
                f"Pathbuilder has no export for id {ident}. Check the number, or ask the player "
                "to use Export -> JSON again and give you the new link."
            )
        }

    # Underscore-prefixed keys are this format's convention for provenance and
    # are stripped on export.
    build = payload["build"]
    result = {"_fetched": {key: build.get(key) for key in ("name", "class", "ancestry", "level")}}
    if document is not None:
        conn = get_connection()
        try:
            differences = _differences(build, document, conn)
        finally:
            conn.close()
        result["_differences"] = differences
        if differences and all(d.startswith("level:") for d in differences):
            result["_warning"] = (
                "Same name, class and ancestry as the file, but another level: the export was made before "
                "or after the file was last changed."
            )
        elif differences:
            result["_warning"] = (
                "This may be a different character from the file's. The id is per account, and returns whichever "
                "character was exported last. Don't use this build until the player has confirmed it, or has "
                "exported the right character."
            )
    return {**result, **payload}
