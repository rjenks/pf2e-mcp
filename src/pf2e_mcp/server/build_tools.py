"""Character-building tools, covering level-1 creation through full 1-20
leveling across all ancestries/backgrounds/classes, per the
character-building layer plan.

All tools are pure functions over a `character` dict shaped like
Pathbuilder 2e's `build` export object (confirmed against the pathmuncher
and foundry-pathbuilder2e-import importer source, not a bespoke schema --
see the plan for why). The server holds no character state between calls;
the caller (the agent) passes the character document each time, either
in-memory or as a path to a `.pf2e.yaml` file -- see
`character.resolve_input`.

Still deferred: non-standard spellcasting progressions (Magus/Summoner) -- see
list_available_spells' docstring. Swapping one earlier choice for another is
retraining.py.
"""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
from typing import Any, Callable, Iterable, Literal

from . import absorbed_feats
from . import access
from . import additional_feats
from . import apex
from . import background_skills
from . import bulk
from . import casting
from . import class_archetypes
from . import class_dcs
from . import class_skills
from . import domains
from . import elemental_list
from . import entry_choices
from . import feat_picks
from . import hit_points
from . import licensing
from . import lookup
from . import passive_traits
from . import rank_rules
from . import pf2e_math as m
from . import pfs
from . import skill_budget
from . import skill_grants
from . import spell_capacity
from . import speeds
from . import statistic_bonuses
from . import strikes
from . import taken_feats
from . import trait_filter
from . import variants
from . import weapon_ranks
from . import worn_armor
from . import character as _native
from .db import get_connection


def _real_slug(pack: str, name: str) -> str:
    """Look up an entry's actual `slug` column by exact (case-insensitive)
    name within the given pack, rather than naively deriving one from
    display name. The naive `.lower().replace(" ", "-")` pattern this
    replaces silently fails to match anything for a name with an apostrophe
    or other punctuation Foundry's real slugs strip -- e.g. the background
    "Battle's Spark" naively derives to "battle's-spark" but its real slug
    is "battles-spark". Falls back to the naive derivation if no exact name
    match is found, so an unrecognized name still produces *a* slug (which
    then simply won't match anything downstream, same behavior as before)
    rather than raising."""
    if not name:
        return ""
    conn = get_connection()
    try:
        row = lookup.first(conn, "name", name, pack, "slug")
    finally:
        conn.close()
    if row and row["slug"]:
        return row["slug"]
    return name.lower().replace(" ", "-")


def _background_slug(character: dict[str, Any]) -> str:
    """The slug of the character's background. Pathbuilder adds the skill or
    Lore chosen in one to its name: "Scholar (Arcana)", "Noble (Genealogy)"."""
    name = character.get("background") or ""
    base = m.strip_trailing_parenthetical(name) or name
    known = _fetchall(
        "SELECT slug FROM entries WHERE pack = 'backgrounds' AND name IN (?, ?) COLLATE NOCASE "
        "ORDER BY length(name) DESC", (name, base),
    )
    return known[0]["slug"] if known else _real_slug("backgrounds", name)


def _fetchall(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _trait_filter(traits: list[str] | None, pack: str) -> tuple[str, list[str], str]:
    """`trait_filter.build` on a connection of its own."""
    conn = get_connection()
    try:
        return trait_filter.build(conn, traits, pack)
    finally:
        conn.close()


def _name_filter(filter: str | None, pack: str) -> tuple[str, list[str], str]:
    """`lookup.text_filter` on the names in `pack`."""
    conn = get_connection()
    try:
        return lookup.text_filter(conn, filter, "entries WHERE pack = ?", (pack,))
    finally:
        conn.close()


def _with_notes(rows: list[dict[str, Any]], pack: str, filter: str | None, include_legacy: bool) -> list:
    """`rows`, and `{"note": ...}` items at the end: one if they have the words
    of `filter` in another order, and one if the default left out legacy
    entries of `pack` that `filter` matches."""
    if not filter:
        return rows
    named, params, note = _name_filter(filter, pack)
    notes = [note] if note and rows else []
    if not include_legacy:
        left_out = _fetchall(
            f"SELECT name FROM entries WHERE pack = ? AND is_remaster = 0{named} ORDER BY name", (pack, *params)
        )
        notes += [licensing.left_out_note([r["name"] for r in left_out])] if left_out else []
    return rows + [{"note": n} for n in notes]


def list_ancestries(filter: str | None = None, include_legacy: bool = False) -> list[dict[str, Any]]:
    """List playable ancestries, optionally filtered by name substring (or by
    its words in any order, if no name has it as written; a note says so).

    `include_legacy` (default False): excludes pre-Remaster ancestries
    unless set -- but a good share of ancestries are legacy-flagged and
    still fully playable (not reprinted for the Remaster yet isn't the same
    as retired), so set this True whenever the user wants the full catalog,
    not just what's been individually remastered. If that left out one whose
    name matches `filter`, the list ends with a `{"note": ...}` item naming it.
    See `licensing.legacy_filter_sql`."""
    sql = (
        "SELECT e.id, e.name, e.slug, a.hp, a.size, a.boosts, a.flaws "
        "FROM entries e JOIN ancestry_boosts a ON a.ancestry_slug = e.slug "
        "WHERE e.pack = 'ancestries'" + licensing.legacy_filter_sql(include_legacy, "e.is_remaster")
    )
    named, params, note = _name_filter(filter, "ancestries")
    rows = _fetchall(sql + named, tuple(params))
    for r in rows:
        r["boosts"] = json.loads(r["boosts"])
        r["flaws"] = json.loads(r["flaws"])
    return _with_notes(rows, "ancestries", filter, include_legacy)


def list_backgrounds(filter: str | None = None, include_legacy: bool = False) -> list[dict[str, Any]]:
    """List backgrounds, optionally filtered by name substring (or by its
    words in any order, if no name has it as written; a note says so).

    `trained_skills` (`{"fixed": [skill slugs], "lore": [Lore skill names]}`)
    and `granted_items` (`[{level, name, uuid}]`, `level` always null for a
    background -- granted at character creation) come straight from the
    background item's own structured `system.trainedSkills`/`system.items`
    fields, the same mechanism `build_list_classes` already exposes for
    classes -- e.g. Field Medic: trained_skills `{"fixed": ["medicine"],
    "lore": ["Warfare Lore"]}`, granted_items `[{"name": "Battle
    Medicine", ...}]`. A Lore the player chooses is described rather than
    named ("Lore skill of your choice (Cheliax, Legal)", "Lore skill related
    to ..."); the description says what it has to do with.

    `include_legacy` (default False): excludes pre-Remaster backgrounds
    unless set -- about half of all backgrounds are legacy-flagged and
    still fully playable, the single largest exclusion of any pack this
    filter touches. If that left out one whose name matches `filter`, the list
    ends with a `{"note": ...}` item naming it. See
    `licensing.legacy_filter_sql`."""
    sql = (
        "SELECT e.id, e.name, e.slug, e.description, b.boosts, b.trained_skills, b.granted_items "
        "FROM entries e JOIN background_boosts b ON b.background_slug = e.slug "
        "WHERE e.pack = 'backgrounds'" + licensing.legacy_filter_sql(include_legacy, "e.is_remaster")
    )
    named, params, note = _name_filter(filter, "backgrounds")
    rows = _fetchall(sql + named, tuple(params))
    for r in rows:
        r["boosts"] = json.loads(r["boosts"])
        r["trained_skills"] = background_skills.apply(
            r["slug"], json.loads(r["trained_skills"] or "{}"), r["description"]
        )
        r["granted_items"] = json.loads(r["granted_items"]) if r["granted_items"] else []
    return _with_notes(rows, "backgrounds", filter, include_legacy)


def _foundry_rank_to_project(rank: int | None) -> int | None:
    """Foundry stores proficiency ranks as 0-4 (untrained/trained/expert/
    master/legendary). This project's own convention, used throughout every
    character's `proficiencies` dict, is 0/2/4/6/8 (matching Pathbuilder's
    export format). Convert at the read boundary so a caller can copy a
    tool result straight into a draft character without doing this math
    themselves."""
    return None if rank is None else rank * 2


# Classes whose entry prints "Class DC: Trained in <class> class DC" under
# Initial Proficiencies, each read on Archives of Nethys 2026-12-26; the value
# is the page, 2e.aonprd.com/Classes.aspx?ID=<n>. Listed one by one because the
# class items in foundryvtt/pf2e carry no such rank (`class_dc_rank` is NULL
# for all of them) and there is no default to fall back on: a statistic the
# class entry doesn't list is untrained (Player Core pg. 92, "Initial
# Proficiencies"). The "Classes" journal in the same release can't supply it
# either: its Cleric, Druid, Magus, Psychic and Summoner pages leave it out.
# A class missing here is unchecked, not untrained.
_TRAINED_CLASS_DC: dict[str, int] = {
    "alchemist": 56, "animist": 64, "barbarian": 57, "bard": 32, "champion": 58,
    "cleric": 33, "commander": 66, "druid": 34, "exemplar": 65, "fighter": 35,
    "guardian": 67, "gunslinger": 20, "inventor": 19, "investigator": 59,
    "kineticist": 23, "magus": 74, "monk": 60, "necromancer": 75, "oracle": 61,
    "psychic": 68, "ranger": 36, "rogue": 37, "runesmith": 76, "sorcerer": 62,
    "summoner": 77, "swashbuckler": 63, "thaumaturge": 69, "witch": 38, "wizard": 39,
}


def list_classes(filter: str | None = None, include_legacy: bool = False) -> list[dict[str, Any]]:
    """List classes, optionally filtered by name substring. Includes each
    class's level-1 initial proficiency baseline (HP, Perception, saves,
    trained skills formula, weapon/armor proficiencies) -- sourced directly
    from the class item's own data rather than requiring the caller to
    recall or look this up externally. Proficiency ranks in the returned
    `perception`/`fortitude`/`reflex`/`will`/`class_dc`/`attacks`/`defenses`
    fields use this project's 0/2/4/6/8 convention (untrained/trained/
    expert/master/legendary), the same as a character's `proficiencies`
    dict elsewhere -- ready to drop into a draft character directly.
    `class_dc` is null only for a class whose printed entry hasn't been
    checked for it; look the class up rather than reading null as untrained.
    A spellcasting class's spell DC is a separate proficiency, not returned
    here.

    Note this is the class's own *baseline* only -- doctrine/subclass
    choices (e.g. Cleric's Warpriest doctrine granting expert Fortitude and
    martial weapons) and later automatic class features (e.g. Champion's
    Weapon Expertise at level 5) can raise these further; this call doesn't
    know about either, only what every member of the class starts with at
    level 1. `rules_get_entry` of the class has both, level by level.

    **`trained_skills.additional` is only the class's number; every class
    adds the character's Intelligence modifier to it.** The class entry reads
    "a number of additional skills equal to 2 plus your Intelligence
    modifier" (e.g. Champion, Player Core 2 p. 86), and this call has no
    character to take the modifier from. `trained_skills.additional_formula`
    spells the sum out ("2 + Intelligence modifier"): quote that, never the
    bare number, as the free-pick count. With a character in hand,
    `get_level_up_choices` at level 1 returns the finished total and
    `validate_build` warns when too few skills are trained. A later boost
    that raises the Intelligence modifier trains one more skill (Player
    Core p. 29).

    `trained_skills.choice`, when present, is a class's "trained in X **or**
    Y" pattern (e.g. Fighter's Acrobatics-or-Athletics) that `fixed` alone
    can't represent: one skill per entry, on top of the free picks.
    `trained_skills.lore`, when present, is a Lore every member of the class
    is trained in (Commander's Warfare Lore). `trained_skills.conditional`
    quotes a skill the class leaves to a subclass or deity.

    `include_legacy` (default False): excludes pre-Remaster
    classes unless set -- currently a no-op (every class chassis is
    published for the Remaster, so all 29 are is_remaster:1), kept for API
    consistency with the other `list_*` tools and in case a future release
    adds a class before its own remaster reprint. See `_legacy_filter_sql`."""
    sql = (
        "SELECT e.id, e.name, e.slug, c.key_ability, c.class_feat_levels, "
        "c.ancestry_feat_levels, c.general_feat_levels, c.skill_feat_levels, "
        "c.skill_increase_levels, c.hp, c.perception_rank, c.fortitude_rank, "
        "c.reflex_rank, c.will_rank, c.class_dc_rank, c.trained_skills, "
        "c.attacks, c.defenses "
        "FROM entries e JOIN class_progression c ON c.class_slug = e.slug "
        "WHERE e.pack = 'classes'" + licensing.legacy_filter_sql(include_legacy, "e.is_remaster")
    )
    named, params, note = _name_filter(filter, "classes")
    rows = _fetchall(sql + named, tuple(params))
    for r in rows:
        for key in (
            "key_ability",
            "class_feat_levels",
            "ancestry_feat_levels",
            "general_feat_levels",
            "skill_feat_levels",
            "skill_increase_levels",
        ):
            r[key] = json.loads(r[key])

        r["perception"] = _foundry_rank_to_project(r.pop("perception_rank"))
        r["fortitude"] = _foundry_rank_to_project(r.pop("fortitude_rank"))
        r["reflex"] = _foundry_rank_to_project(r.pop("reflex_rank"))
        r["will"] = _foundry_rank_to_project(r.pop("will_rank"))
        class_dc_rank = r.pop("class_dc_rank")
        if class_dc_rank is None and r["slug"] in _TRAINED_CLASS_DC:
            class_dc_rank = 1
        r["class_dc"] = _foundry_rank_to_project(class_dc_rank)

        attacks = json.loads(r["attacks"])
        for key in ("simple", "martial", "unarmed", "advanced"):
            if key in attacks:
                attacks[key] = _foundry_rank_to_project(attacks[key])
        if attacks.get("other", {}).get("rank") is not None:
            attacks["other"]["rank"] = _foundry_rank_to_project(attacks["other"]["rank"])
        r["attacks"] = attacks

        defenses = json.loads(r["defenses"])
        r["defenses"] = {k: _foundry_rank_to_project(v) for k, v in defenses.items()}

        r["trained_skills"] = class_skills.apply(r["slug"], json.loads(r["trained_skills"]))

        choice_rows = _fetchall("SELECT flag, choices FROM item_choice_sets WHERE entry_id = ?", (r["id"],))
        if choice_rows and "choice" not in r["trained_skills"]:
            # A class newer than `class_skills.CHOICE_SKILLS`. An item can carry
            # more than one ChoiceSet (rare) -- surface all of them rather than
            # guessing which one is "the" skill choice.
            r["trained_skills"]["choice"] = [
                {"flag": cr["flag"], "options": json.loads(cr["choices"])} for cr in choice_rows
            ]
    return _with_notes(rows, "classes", filter, include_legacy)


# Fixed core rule (PF2e Player Core): starting wealth for a level-1
# character using the "starting money" method rather than a fixed
# equipment package.
STARTING_WEALTH_GP = 15


def list_equipment(
    filter: str | None = None,
    item_type: (
        Literal["weapon", "armor", "shield", "equipment", "consumable", "ammo", "treasure"] | None
    ) = None,
    max_price_gp: float | None = None,
    include_legacy: bool = False,
    traits: list[str] | None = None,
) -> dict[str, Any]:
    """Browse the equipment pack (weapons, armor, shields, gear) by name
    substring, item type, maximum price and/or traits. When no item's name has
    `filter` as written, it finds those with all of its words in any order
    ("Minor Healing Potion" is "Healing Potion (Minor)" here), and `note` says
    so. Each item comes with
    its level, rarity and traits. A fresh level-1 character
    has STARTING_WEALTH_GP (15) gold pieces to spend using the standard
    "starting money" method -- returned alongside results as a reminder,
    not a per-call lookup, since it's a fixed constant.

    `traits` keeps only items with every trait given: `item_type="weapon",
    traits=["grapple"]` is the weapons with the grapple trait. Whole traits
    only, spelled as printed or as stored ("Two-Hand d12", "two-hand-d12"); one
    that has a value also matches without it ("deadly" finds "deadly-d8",
    "thrown" finds "thrown-10"). A rarity counts as a trait. If a trait is on no
    equipment at all, `note` says so: check it for a typo before concluding
    that no such item exists.

    `include_legacy` (default False): excludes pre-Remaster
    equipment unless set, though legacy does not mean replaced. `note` names
    items left out for that although they match `filter` and the rest. See
    `licensing.legacy_filter_sql`."""
    trait_sql, trait_params, note = _trait_filter(traits, "equipment")
    sql = (
        "SELECT id, name, slug, type, level, rarity, traits, is_remaster, raw_json "
        "FROM entries WHERE pack = 'equipment'"
        # With `filter`, legacy matches are read too, to say they were left out.
        + licensing.legacy_filter_sql(include_legacy or bool(filter))
        + trait_sql
    )
    params: list[Any] = [*trait_params]
    named, named_params, any_order = _name_filter(filter, "equipment")
    sql += named
    params += named_params
    if item_type:
        sql += " AND type = ?"
        params.append(item_type)
    rows = _fetchall(sql, tuple(params))

    items, left_out = [], []
    for r in rows:
        system = json.loads(r["raw_json"])["system"]
        price = system.get("price", {}).get("value", {})
        price_gp = (
            price.get("pp", 0) * 10 + price.get("gp", 0) + price.get("sp", 0) / 10 + price.get("cp", 0) / 100
        )
        if max_price_gp is not None and price_gp > max_price_gp:
            continue
        if r["is_remaster"] == 0 and not include_legacy:
            left_out.append(r["name"])
            continue
        items.append({
            "id": r["id"],
            "name": r["name"],
            "slug": r["slug"],
            "type": r["type"],
            "level": r["level"],
            "price_gp": round(price_gp, 2),
            "rarity": r["rarity"],
            "traits": json.loads(r["traits"] or "[]"),
        })

    result: dict[str, Any] = {"starting_wealth_gp": STARTING_WEALTH_GP, "items": items}
    notes = [note, any_order if items else "", licensing.left_out_note(left_out) if left_out else ""]
    if any(notes):
        result["note"] = " ".join(n for n in notes if n)
    return result


@_native.warns_of_schema_errors
def list_available_feats(
    character: _native.CharacterInput,
    feat_category: Literal["ancestry", "class", "general", "skill", "archetype"],
    level: int | None = None,
    include_legacy: bool = False,
    archetype: str | None = None,
    traits: list[str] | None = None,
) -> dict[str, Any]:
    """The main token-saving discovery tool: returns only feats of the
    requested category at or below the target level (character's current
    level if unspecified) whose prerequisites the character already meets,
    instead of the caller reasoning over the full feat list or raw rules
    text. Split into two buckets:

    - "available": prerequisites confirmed satisfied (or none required).
    - "unconfirmed": at least one prerequisite couldn't be automatically
      verified (freeform text the parser can't structure -- roughly 6% of
      all prerequisites). Never silently included in
      "available" -- surface these to the user for manual confirmation.

    Feats that definitely fail a prerequisite, or that the character
    already has -- taken, or granted by their class, background or another
    feat -- are omitted entirely. One whose text lets it be taken again is
    "unconfirmed" instead, with that text among its `checks`, since it often
    sets a level or a different choice for the next time.

    "class" and "ancestry" feats are further restricted to the character's
    own class/ancestry (matched via the feat's trait list, e.g. a Fighter
    class feat carries the "fighter" trait) -- category alone only narrows
    to "any class feat from any class".

    "archetype" is a special case: the source data has no "archetype"
    category value at all (confirmed against the real data -- every
    archetype/dedication feat is stored as category "class" or "skill",
    with "archetype" appearing only as a trait). This matches actual PF2e
    rules: archetype feats are taken using ordinary class or skill feat
    slots, not a separate slot type. This function queries for the
    "archetype" trait within those two categories instead. Feats of an
    archetype the character isn't in drop out through their own prerequisite
    (e.g. "Alchemist Dedication"), checked the same way as any other
    prerequisite. The exception is an archetype's
    "Additional Feats" (Player Core pg. 215), ordinary class feats with no
    trace of the archetype on them: those of each archetype whose dedication
    the character has are included, at the level the archetype gives them,
    with `additional_feat_of` naming it.

    `archetype` (only with feat_category="archetype") limits that to one
    archetype by name, "Wrestler" or "Wrestler Dedication": its dedication,
    its own feats and its Additional Feats. The character still has to
    qualify, so before the dedication is taken that is usually the dedication
    alone. A name that is no archetype's returns `error`, with near matches.

    `traits` keeps only feats with every trait given, matched as in
    `build_list_equipment`: `feat_category="class", traits=["stance"]` is the
    stance feats of the character's class. `note` says when a trait is on no
    feat at all, and names any feats left out because the character's class
    archetype doesn't allow them. For feats regardless of who can take them, use
    `rules_search` with the same `traits`.

    Every returned entry also carries its `traits`, `rarity` and a best-effort `pfs`
    legality status (not authoritative -- see pfs.py module docstring),
    so a PFS-bound build can be steered away from restricted picks without
    a separate lookup per feat.

    `include_legacy` (default False): excludes pre-Remaster
    feats unless set. See `_legacy_filter_sql`. A legacy feat with
    `adds_nothing` is one whose whole benefit is now part of its own
    prerequisite; the text says how. Don't recommend it.
    """
    character = _native.as_legacy(character, level)
    target_level = level if level is not None else character.get("level", 1)
    legacy_sql = licensing.legacy_filter_sql(include_legacy)
    additional = _held_additional_feats(character) if feat_category == "archetype" else []
    chosen: dict[str, Any] | None = None
    if archetype is not None:
        if feat_category != "archetype":
            return {"error": "`archetype` only applies with feat_category='archetype'"}
        chosen = _find_archetype(archetype)
        if "error" in chosen:
            return chosen
        additional = [a for a in additional if a["dedication"] == chosen["dedication"]]
    trait_sql, trait_params, note = _trait_filter(traits, "feats")
    if note:
        return {"available": [], "unconfirmed": [], "note": note}
    if feat_category == "archetype":
        candidate_rows = _fetchall(
            "SELECT id, name, slug, level, traits, rarity, access_text FROM entries "
            "WHERE pack = 'feats' AND category IN ('class', 'skill') AND level <= ?" + legacy_sql + trait_sql,
            (target_level, *trait_params),
        )
        # Sanguimancer Dedication lacks the archetype trait a dedication implies.
        rows = [
            r for r in candidate_rows if {"archetype", "dedication"} & set(json.loads(r["traits"] or "[]"))
        ]
        additional_ids = {a["feat_id"] for a in additional if a["level"] <= target_level}
        additional_ids -= {r["id"] for r in rows}
        rows += _fetchall(
            "SELECT id, name, slug, level, traits, rarity, access_text FROM entries "
            f"WHERE id IN ({','.join('?' for _ in additional_ids)})" + legacy_sql + trait_sql,
            (*additional_ids, *trait_params),
        )
    else:
        rows = _fetchall(
            "SELECT id, name, slug, level, traits, rarity, access_text FROM entries "
            "WHERE pack = 'feats' AND category = ? AND level <= ?" + legacy_sql + trait_sql,
            (feat_category, target_level, *trait_params),
        )

    derived = _build_derived(character)
    required_traits: set[str] = set()
    if feat_category == "class":
        class_name = (character.get("class") or "").strip().lower()
        if class_name:
            required_traits.add(class_name)
    elif feat_category == "ancestry":
        # An aiuvarin's elf feats, and those of a custom mixed heritage's ancestry.
        required_traits |= derived["feat_ancestries"]
        ancestry = (character.get("ancestry") or "").strip().lower()
        if ancestry:
            required_traits.add(ancestry)
        # A heritage's own feat list is gated on a trait matching the
        # *heritage's* slug, not the base ancestry's -- e.g. Duskwalker
        # feats carry the "duskwalker" trait, absent from every Dwarf feat.
        # Matching only `ancestry` silently hid an entire heritage's feats
        # for any versatile heritage (confirmed live: a Dwarf/Duskwalker
        # character got 27 Dwarf feats and 0 Duskwalker ones from this
        # browse, despite each Duskwalker feat individually checking out as
        # eligible via `build_check_prerequisite`). Harmless no-op for a
        # native (non-versatile) heritage like Death Warden Dwarf, which
        # doesn't have its own separate feat list to miss.
        heritage = character.get("heritage")
        if heritage:
            heritage_slug = _real_slug("heritages", heritage)
            if heritage_slug:
                required_traits.add(heritage_slug)

    overrides = pfs.load_overrides()
    committed_below_threshold = _committed_dedications_below_threshold(character)
    conn = get_connection()
    try:
        available, unconfirmed = [], []
        class_archetype = class_archetypes.recorded(conn, character)
        barred = {name.lower() for name in class_archetype.barred} if class_archetype else set()
        left_out: list[str] = []
        for feat in rows:
            times_had = _times_had(character, feat["name"], derived["granted_feats"])
            limit = _max_takes(conn, feat["id"]) if times_had else None
            if times_had and limit is not None and times_had >= limit:
                continue
            feat_traits = json.loads(feat["traits"] or "[]")
            if required_traits and required_traits.isdisjoint(feat_traits):
                continue
            offers = additional_feats.for_feat(additional, feat["id"], target_level)
            own = chosen is None or _is_feat_of(conn, feat, chosen)
            if not own and not offers:
                continue
            if feat["name"].lower() in barred:
                left_out.append(feat["name"])
                continue
            prereq_rows = conn.execute(
                "SELECT raw_text, kind, structured FROM prerequisites WHERE entry_id = ?",
                (feat["id"],),
            ).fetchall()
            status, checks = m.evaluate_prerequisites(character, prereq_rows, derived)
            feat_level = feat["level"]
            if offers and (status != "eligible" or "archetype" not in feat_traits or not own):
                # Only open to the character through the archetype's list, so
                # at the list's level rather than the feat's own.
                status, checks = additional_feats.reconsider(prereq_rows, checks, offers)
                feat_level = min(o["level"] for o in offers)
            if "dedication" in feat_traits and committed_below_threshold:
                # A second (different) dedication feat, but at least one
                # already-taken archetype hasn't met its own "two other
                # feats" threshold yet -- see _committed_dedications_
                # below_threshold's docstring for why this is checked here
                # at all (Foundry's own reference implementation doesn't).
                status = "ineligible"
                checks = checks + [
                    {
                        "raw_text": f"can't select another dedication feat until "
                        f"{' and '.join(committed_below_threshold)} "
                        "gain(s) two other feats from their archetype",
                        "satisfied": False,
                    }
                ]
            if times_had:
                checks = checks + [{"raw_text": _repeat_text(conn, feat["id"]), "satisfied": None}]
                status = "unconfirmed" if status == "eligible" else status
            entry = {
                "id": feat["id"],
                "name": feat["name"],
                "slug": feat["slug"],
                "level": feat_level,
                "checks": checks,
                "traits": feat_traits,
                "rarity": feat["rarity"],
                # Best-effort, not authoritative -- see pfs.py module docstring.
                "pfs": pfs.pfs_status(feat["name"], feat["rarity"], overrides, feat["access_text"]),
            }
            if feat["access_text"]:
                # Narrative gate (org membership, background, region) --
                # never affects `status`/`checks` above, since it's
                # GM-adjudicated, not a mechanical prerequisite this
                # project can evaluate true/false. Surfaced so it isn't
                # silently invisible the way it used to be (a feat with an
                # Access line the character plainly doesn't meet used to
                # show as fully eligible with zero checks).
                entry["access"] = feat["access_text"]
            if offers:
                entry["additional_feat_of"] = additional_feats.summary(offers)
            if absorbed := absorbed_feats.note(conn, feat["name"]):
                entry["adds_nothing"] = absorbed
            if status == "eligible":
                available.append(entry)
            elif status == "unconfirmed":
                unconfirmed.append(entry)
        result: dict[str, Any] = {"available": available, "unconfirmed": unconfirmed}
        if left_out:
            result["note"] = f"{class_archetype.name} doesn't allow {', '.join(sorted(left_out))}, so not listed here."
        if chosen and chosen["is_legacy"] and not include_legacy:
            result["note"] = (f"{result['note']} " if left_out else "") + (
                f"{chosen['dedication']} is pre-Remaster content, so it is left out along with the "
                "archetype's other legacy feats; pass include_legacy=True to include them"
            )
        return result
    finally:
        conn.close()


def _feat_called(conn: sqlite3.Connection, text: str) -> dict[str, Any]:
    """The feat with this id, slug or name, or an `error`. (An id may be of
    any entry, such as a class feature that a class feat slot can hold.) What
    else a name may stand for is in `other_matches`."""
    columns = "id, name, slug, pack, type, traits, access_text"
    text = text.strip()

    def matches(where: str, params: tuple) -> list[dict[str, Any]]:
        rows = conn.execute(f"SELECT {columns} FROM entries WHERE {where} ORDER BY {lookup.ORDER}", params)
        return [{key: r[key] for key in ("id", "name", "slug", "pack", "type")} for r in rows]

    if row := lookup.first(conn, "id", text, columns=columns) or lookup.first(conn, "slug", text, "feats", columns):
        return dict(row)
    # "Spirit Familiar" is "Spirit Familiar (Animist)" and "(Witch)" here.
    qualified = matches(
        "+pack = 'feats' AND name COLLATE NOCASE >= ? || ' (' AND name COLLATE NOCASE < ? || ' )'", (text, text)
    )
    if row := lookup.first(conn, "name", text, "feats", columns):
        same = matches("+pack = 'feats' AND name = ? COLLATE NOCASE AND id != ?", (text, row["id"]))
        return {**dict(row), "other_matches": same + qualified}
    # A record names a feat with the choice made in it: "Assurance (Medicine)".
    if (base := m.strip_trailing_parenthetical(text)) and (row := lookup.first(conn, "name", base, "feats", columns)):
        return dict(row)
    if len(qualified) == 1:
        return _feat_called(conn, qualified[0]["id"])
    if qualified:
        return {
            "error": f"Several feats are called '{text}': {', '.join(q['name'] for q in qualified)}. "
            "Pass the id, slug or full name of one.",
            "matches": qualified,
        }
    if elsewhere := matches("name = ? COLLATE NOCASE OR slug = ?", (text, text.lower())):
        kinds = ", ".join(sorted({f"{e['type']} in {e['pack']}" for e in elsewhere}))
        return {"error": f"'{text}' is not a feat, but something else ({kinds}).", "matches": elsewhere}
    return {"error": f"No feat has the id, slug or name '{text}'"}


@_native.warns_of_schema_errors
def check_prerequisite(character: _native.CharacterInput, feat_id: str) -> dict[str, Any]:
    """Narrow single-feat eligibility check -- use when sanity-checking one
    user-proposed choice rather than re-running full discovery. `feat_id` is the
    feat's id, slug ("sudden-charge") or name ("Sudden Charge"). A name that
    stands for several feats ("Spirit Familiar", an animist's and a witch's)
    returns `error` with those feats in `matches`; so does one that only
    something else has. If one feat has exactly that name and others add to it
    ("Animal Companion" and "Animal Companion (Ranger)"), it is the one checked,
    and `other_matches` lists the others. When an
    archetype the character is in lists the feat among its "Additional Feats",
    `additional_feat_of` says which and at what level: it can be taken as an
    archetype feat even though it belongs to another class. `adds_nothing` is
    as in `build_list_available_feats`. For a feat the character already has,
    what the feat itself gives is left out."""
    document = character if _native.is_native(character) else None
    character = _native.as_legacy(character)
    conn = get_connection()
    try:
        entry = _feat_called(conn, feat_id)
        if "error" in entry:
            return entry
        feat_id = entry["id"]
        prereq_rows = conn.execute(
            "SELECT raw_text, kind, structured FROM prerequisites WHERE entry_id = ?",
            (feat_id,),
        ).fetchall()
        derived = _build_derived(character)
        status, checks = taken_feats.status(conn, character, feat_id, prereq_rows, derived, document)
        listed = additional_feats.for_feat(additional_feats.held(conn, character), feat_id)
        offers = [o for o in listed if o["level"] <= character.get("level", 1)]
        if status != "eligible":
            status, checks = additional_feats.reconsider(prereq_rows, checks, offers)
        if "dedication" in json.loads(entry["traits"] or "[]"):
            committed_below_threshold = _committed_dedications_below_threshold(character)
            if committed_below_threshold:
                status = "ineligible"
                checks = checks + [
                    {
                        "raw_text": f"can't select another dedication feat until "
                        f"{' and '.join(committed_below_threshold)} "
                        "gain(s) two other feats from their archetype",
                        "satisfied": False,
                    }
                ]
        result = {"id": feat_id, "name": entry["name"], "status": status, "checks": checks}
        if entry.get("other_matches"):
            result["other_matches"] = entry["other_matches"]
        if listed:
            result["additional_feat_of"] = additional_feats.summary(listed)
        if absorbed := absorbed_feats.note(conn, entry["name"]):
            result["adds_nothing"] = absorbed
        if entry["access_text"]:
            # Narrative gate, not a mechanical check -- see list_available_feats'
            # matching comment for why this doesn't affect `status` above.
            result["access"] = entry["access_text"]
        return result
    finally:
        conn.close()


def _recorded_boosts(character: dict[str, Any]) -> dict[str, Any]:
    """The boosts and flaws in `abilities.breakdown`, lowercased, by source:
    `flaws`, `ancestry`, `background`, `class`, and `milestones` (the free
    boosts, keyed by level). Exports disagree on capitalisation even within one
    file, and spell two of the fields two ways."""
    breakdown = (character.get("abilities") or {}).get("breakdown")
    if not isinstance(breakdown, dict):
        breakdown = {}

    def lower(*fields: str) -> list[str]:
        return [str(a).lower() for field in fields for a in breakdown.get(field) or []]

    milestones = {
        int(level): [str(a).lower() for a in attrs or []]
        for level, attrs in (breakdown.get("mapLevelledBoosts") or {}).items()
    }
    for level in range(1, 21):
        if breakdown.get(f"lvl{level}") is not None:
            milestones.setdefault(level, lower(f"lvl{level}"))
    return {
        "flaws": lower("ancestryFlaws"),
        "ancestry": lower("ancestryBoosts", "ancestryFree"),
        "background": lower("backgroundBoosts") or lower("backgroundAbilities"),
        "class": lower("classBoosts"),
        "milestones": milestones,
    }


def _open_boosts(tiers: dict[str, Any], chosen: list[str]) -> list[dict[str, Any]] | None:
    """Which of one source's boosts are still unspent, and where each may go.
    None if `chosen` can't have come from these boosts. A tier with no values
    is not a boost: it is how the data pads an ancestry that has only two."""
    unspent = {k: tier["value"] for k, tier in sorted(tiers.items()) if tier.get("value")}
    for attr in chosen:
        fits = [k for k, values in unspent.items() if attr in values]
        if not fits:
            return None
        del unspent[min(fits, key=lambda k: len(unspent[k]))]
    # A dwarf's free boost can't go to Constitution or Wisdom even before
    # those two are recorded.
    fixed = {values[0] for values in unspent.values() if len(values) == 1}
    return [
        {
            "tier": k,
            "options": [a for a in values if a not in chosen and (len(values) == 1 or a not in fixed)],
        }
        for k, values in unspent.items()
    ]


@_native.warns_of_schema_errors
def list_ability_boost_options(
    character: _native.CharacterInput,
    source: Literal["ancestry", "background", "class", "free"],
    variant_rules: list[str] | None = None,
) -> dict[str, Any]:
    """Where the attribute boosts of one source may still go, given the boosts
    already recorded in character.abilities.breakdown.

    The only limit on repeats is within one source: "When you gain multiple
    attribute boosts at the same time, you must apply each one to a different
    modifier" (Player Core p. 17). Ancestry, background, class and free boosts
    are separate steps, so all four may go to the same attribute -- that is how
    a 1st-level character reaches +4, the most allowed at that level. An
    attribute with a flaw can be boosted too.

    - `ancestry` and `background` return `tiers`, one per unspent boost.
      `ancestry` also returns `alternate` while it is still possible: any
      ancestry may take two free boosts in place of all its listed boosts and
      flaws (Player Core p. 23).
    - `class` returns the key attribute options of the class and the subclass
      options on record: a rogue's racket adds one, and a psychic's subconscious
      mind sets it. While that choice isn't made, `added_by_subclass` says what
      each option would add.
    - `free` returns the options for the latest set of free boosts the
      character's level grants: `level` is when the set starts and `remaining`
      how many are unspent. Pass variant_rules=['gradual-ability-boosts'] if the
      table uses that variant, where a set is spread over four levels, and
      neither a native document's `build.variantRules` nor the levels of an
      export's boosts already say so.
    """
    character = variants.activate(_native.as_legacy(character), variant_rules)
    recorded = _recorded_boosts(character)

    if source == "ancestry":
        row = _fetchall(
            "SELECT boosts FROM ancestry_boosts WHERE ancestry_slug = ?",
            (_real_slug("ancestries", character.get("ancestry", "")),),
        )
        if not row:
            return {"error": "Character has no recognized ancestry set yet"}
        chosen = recorded["ancestry"]
        result = {"source": "ancestry", "tiers": _open_boosts(json.loads(row[0]["boosts"]), chosen) or []}
        if len(chosen) < 2:
            result["alternate"] = {
                "options": [a for a in _ABILITIES if a not in chosen],
                "remaining": 2 - len(chosen),
                "note": "Replaces all of the ancestry's listed boosts and flaws.",
            }
        return result

    if source == "background":
        row = _fetchall(
            "SELECT boosts FROM background_boosts WHERE background_slug = ?",
            (_background_slug(character),),
        )
        if not row:
            return {"error": "Character has no recognized background set yet"}
        return {
            "source": "background",
            "tiers": _open_boosts(json.loads(row[0]["boosts"]), recorded["background"]) or [],
        }

    if source == "class":
        row = _fetchall(
            "SELECT 1 FROM class_progression WHERE class_slug = ?",
            (_real_slug("classes", character.get("class", "")),),
        )
        if not row:
            return {"error": "Character has no recognized class set yet"}
        slug = _real_slug("classes", character.get("class", ""))
        conn = get_connection()
        try:
            held = passive_traits.recorded_entries(conn, character)
            result = {
                "source": "class",
                "options": class_dcs.key_options(conn, slug, held, character.get("feats") or []),
            }
            if by_subclass := class_dcs.key_options_by_subclass(conn, slug, held):
                result["added_by_subclass"] = by_subclass
        finally:
            conn.close()
        return result

    level = character.get("level") or 1
    if variants.GRADUAL_BOOSTS in variants.active(character):
        sets = [(1,), *variants.GRADUAL_BOOST_SETS]
    else:
        sets = [(milestone,) for milestone in variants.BOOST_LEVELS]
    current = [s for s in sets if s[0] <= level][-1]
    chosen = [a for milestone in current for a in recorded["milestones"].get(milestone, [])]
    granted = 4 if len(current) == 1 else sum(milestone <= level for milestone in current)
    remaining = max(granted - len(chosen), 0)
    return {
        "source": "free",
        "level": current[0],
        "remaining": remaining,
        "options": [a for a in _ABILITIES if a not in chosen] if remaining else [],
    }


@_native.warns_of_schema_errors
def list_skill_increase_options(character: _native.CharacterInput) -> dict[str, Any]:
    """Which of the 16 core skills are legal to raise one rank right now,
    given the character's current level and current rank in each (the
    level-7/15 caps on master/legendary are a fixed core rule, independent of
    class; expert is legal from a class's first increase, 2nd level at the
    earliest). Does not consult skillIncreaseLevels itself --
    call build_get_level_up_choices to confirm a skill-increase choice is
    actually available at the target level before offering these."""
    character = _native.as_legacy(character)
    level = character.get("level", 1)
    prof = character.get("proficiencies", {})
    options = []
    for skill in sorted(m.KNOWN_SKILLS):
        current = prof.get(skill, 0)
        target_rank = m.next_rank(current)
        if target_rank is None:
            continue
        if m.skill_rank_legal_at_level(target_rank, level):
            options.append(
                {"skill": skill, "current_rank": m.RANK_BY_VALUE[current], "next_rank": target_rank}
            )
    return {"options": options}


# Categories that ride in a character's feat list without being feats. Skill
# Increases and feat-granted Skill Trainings are mechanical gains recorded
# there so the sheet can place them on the right level; a Heritage is recorded
# there because that is where Pathbuilder puts it. None has a row in the feats
# pack, none has prerequisites, and a Skill Increase may legitimately repeat.
_NON_FEAT_ROW_CATEGORIES = frozenset({"skill increase", "skill training", "heritage"})

# A granted row is a class feature or feat handed out by something else (a
# dedication's Surprise Attack, a feat's Sneak Attack), not a choice. Its name
# can coincide with an unrelated feat -- Surprise Attack is also an Assassin
# archetype feat -- so looking it up in the feats pack and checking
# prerequisites reports errors about a feat the character never took (#115).
_GRANTED_ROW_CATEGORIES = frozenset({"awarded feat"})


def _is_granted_row(feat: Any) -> bool:
    if not (isinstance(feat, (list, tuple)) and len(feat) > 2):
        return False
    return str(feat[2] or "").strip().lower() in _GRANTED_ROW_CATEGORIES


_REPEATABLE = re.compile(
    r"(?:can|may) (?:select|take|choose) this feat (?:more than once|multiple times|up to)"
    r"|(?:can|may) (?:select|take) (?:this feat )?(?:up to )?\w+ times",
    re.IGNORECASE,
)


def _is_repeatable_feat(conn: sqlite3.Connection, name: str) -> bool:
    """True if the feat can be taken more than once (#70)."""
    feat = _feat_entry(conn, name)
    return bool(feat and _max_takes(conn, feat["id"]) != 1)


def _max_takes(conn: sqlite3.Connection, feat_id: str) -> int | None:
    """How many times a feat can be taken; None for no limit. The data's
    `maxTakable` says, or, for the few feats that lack it, their text."""
    row = conn.execute("SELECT description, raw_json FROM entries WHERE id = ?", (feat_id,)).fetchone()
    system = json.loads(row["raw_json"]).get("system") or {}
    if "maxTakable" in system:
        return system["maxTakable"]
    return None if _REPEATABLE.search(re.sub(r"<[^>]+>", " ", row["description"] or "")) else 1


def _repeat_text(conn: sqlite3.Connection, feat_id: str) -> str:
    """What a repeatable feat's Special line says about taking it again."""
    row = conn.execute("SELECT description FROM entries WHERE id = ?", (feat_id,)).fetchone()
    special = re.search(r"<strong>Special</strong>(.*?)</p>", row["description"] or "", re.DOTALL)
    text = passive_traits._plain_text(special[1]) if special else "This feat can be taken more than once."
    return f"already has this feat: {text}"


def _times_had(character: dict[str, Any], name: str, granted_feats: set[str]) -> int:
    """How many times the character has a feat. A grant may or may not be in
    the feat list as well, so it only counts where nothing is recorded."""
    target = name.lower()
    recorded = [f[0].strip().lower() for f in character.get("feats") or [] if f and f[0]]
    times = sum(target in (r, m.strip_trailing_parenthetical(r)) for r in recorded)
    return times or int(target in granted_feats)


def _is_skill_row(feat: Any) -> bool:
    """True for a row in the feat list that is not a feat -- see
    `_NON_FEAT_ROW_CATEGORIES`."""
    if not (isinstance(feat, (list, tuple)) and len(feat) > 2):
        return False
    return str(feat[2] or "").strip().lower() in _NON_FEAT_ROW_CATEGORIES


@_native.warns_of_schema_errors
def validate_build(
    character: _native.CharacterInput,
    variant_rules: list[str] | None = None,
    pfs_legal_only: bool = False,
) -> dict[str, Any]:
    """Structured validation, not prose -- returns errors (definite rule
    violations) and warnings (things that couldn't be auto-verified and
    need human confirmation). Covers: duplicate feats, prerequisites of
    every taken feat still being satisfied without what that feat itself
    gives (important after e.g. a hypothetical ancestry swap mid-build), skill
    ranks not exceeding the rank their level allows (expert 2nd, for a Rogue's or Investigator's first
    increase, master 7th, legendary 15th), whether the number of
    ancestry-category feats taken fits the character's actual budget for
    their level, and (new) the archetype "one dedication feat at a time"
    rule -- a level-ordered check that no dedication feat was taken while
    an earlier, different dedication still needed two other archetype
    feats first (see `_validate_dedication_exclusivity`; this is validation
    this project does that Foundry's own reference implementation doesn't
    attempt either -- confirmed nothing in its source enforces it), and
    (new) a warning for any *fixed* (non-player-choice) trained skill or
    Lore the character's background/class grants but that isn't actually
    trained on the character (see `_validate_fixed_trained_skills` --
    deliberately scoped to just the fixed/unconditional grants, not the
    player's free "additional" choices, since those can't be cleanly told
    apart from later Skill Increases without risking a false positive at
    higher levels), (new) a warning if the character's *total* count of
    trained-or-better skills/lores is below the level-1 minimum implied by
    class fixed+additional skills, background fixed/lore/choice skills, and
    the character's Intelligence modifier if positive -- a floor check, not
    an identity check, so it stays valid at any level, and (new) two checks
    on the attribute array (see `_validate_attribute_boosts`): a **half-step**
    warning naming any attribute left on an odd score at a boost milestone,
    where the last point spent buys no modifier at all, and a **derivability**
    warning when the recorded scores don't match the character's own recorded
    boosts. The second reads both breakdown schemas found in real files
    (`backgroundBoosts`/`mapLevelledBoosts` and `backgroundAbilities`/`lvl1`
    ...`lvl20`) and folds case, since exports disagree on both. An invested
    apex item's bonus is not a mismatch; one that can't be counted, or that
    leaves a skill and language to choose, is a warning of its own (see
    `_validate_trained_skill_count`; this exists specifically because the
    Intelligence-modifier bonus to a class's additional trained-skill count
    is a universal core rule not baked into `list_classes`' `additional`
    field, and is easy to silently drop), and (new) a warning for any
    save/Perception/weapon/
    armor/class-DC proficiency rank that's *lower* than what the
    character's class baseline plus its granted class features/taken feats
    up to their level should produce (see `_validate_proficiency_ranks`).
    Spellcasting proficiency is held to the character's own tradition (see
    `_validate_spellcasting_ranks`). A focus spell that nothing recorded gives
    is a warning, and so are more domain spells than the recorded feats let
    the character choose. Does NOT yet check ability-boost-tier
    double-ups across sources.

    `variant_rules` (see rules_list_variant_rules / get_level_up_choices)
    defaults to what a native document records in `build.variantRules`; a list
    passed here is used instead of that one. It changes the
    ancestry-feat budget when `'ancestry-paragon'` is included
    (2 feats at level 1, one more at every odd level, instead of the
    class's normal 1/5/9/13/17 schedule), and adds a soft, non-blocking
    note about the archetype feat count (archetype-trait feats plus the
    "Additional Feats" of the character's archetypes) when `'free-archetype'` is
    included. An archetype feat may fill an ordinary class or skill slot, so
    that count alone never proves an overspend. A feat recorded in a Free
    Archetype slot does (a native `archetypeFeat` choice, or a Pathbuilder row
    whose slot is `'Free Archetype <level>'`): two feats in one such slot, or
    one at a level that has no such slot, is an error. The
    **Ancestral Paragon** general feat (a real, always-available
    pick independent of any variant rule) adds +1 to the ancestry budget on
    its own if taken.

    `pfs_legal_only=True` adds a `pfs` key to the result: a structured report
    (see `_validate_pfs`) of exactly which options would need a boon, rather
    than a verdict. A yes/no isn't actionable -- a build is usually one choice
    away from legal, and the player needs to know *which* choice -- so it
    carries `requires_boon` (name, kind, status, rarity, source, note per
    entry), `needs_access` (the same, for uncommon options nothing recorded
    grants: a boon is only one way to get access), `unchecked` (options this
    project couldn't resolve, which are not evidence of legality), and
    `legal`, true only when the first two are empty. The same findings are
    mirrored into `warnings` so callers that read only that keep working.

    Coverage is class, ancestry, heritage, background, every feat, spell and
    ritual, and every piece of equipment. Until this took its own function it
    checked *feats alone*, so a character could come back clean while their
    class or their gear was restricted. Still a rarity-plus-overrides heuristic and still
    not authoritative -- see pfs.py.

    Also warns about **unfilled feat slots** (`_validate_feat_slots`): a
    scheduled class/skill/general/ancestry feat at or below the character's
    level with nothing recorded in it. The class's own level arrays are
    ingested, so this was always answerable and simply wasn't asked -- it
    found a level-10 animist missing both 10th-level feats and a rogue
    missing their 5th-level ancestry feat, both of which had been validating
    clean for months.

    About **skills and Lores the heritage, a class feature or a subclass option
    trains** (`_validate_granted_skills`): one missing or at too low a rank, a
    plan's pick that repeats one, and the free pick due when a grant is of a
    skill the character already had. For a character document this includes what
    feats, the background and later Intelligence boosts leave to the player.

    And about **skill increases**. A character document is checked level by
    level: more increases than the class gives there, a rank before the level
    that allows it, one still unspent up to the current level, and one lost
    behind a `proficiencyOverrides` entry. An increase from a feat has the
    feat as its `grantedBy` and isn't counted. A Pathbuilder build doesn't say
    when anything was raised, so only the total is held against the most its
    choices can give (`skill_budget`). Where one of those is not known,
    `not_checked` in the result says that this was left out, and why.

    And about **more spells recorded than fit** (`spell_capacity`): prepared
    beyond the slots of a rank, or known beyond the size of a repertoire.

    And about a **focus spell that nothing recorded gives**, with what would: the
    feature or feat, or for a domain spell its domain and those that the
    character's deity grants. Nothing is said of one that a choice not yet
    recorded may give. With `pfs_legal_only`, `access` in `needs_access` says it too.

    And, for a character document, about a **subclass** recorded under a key
    that isn't its choice-group tag, one that only another class has, and a
    choice the class has made by now of which nothing is recorded.

    And, for a character document, about a **choice inside a background, heritage,
    class feature or feat** that isn't recorded, or not as one of what it offers:
    a feat of the player's choice (a warning too if its prerequisites aren't
    met), the skill a background's feat depends on, or a benefit of the
    heritage. Such a pick is kept. A feat that the plan lists as `automatic`
    though nothing gives it is reported with them.

    And about what a **class archetype** changes that no tool applies, or why
    one on record isn't applied at all (`class_archetypes`).

    And about a legacy feat that **adds nothing to its own prerequisite** since
    the Remaster reprinted that one (`absorbed_feats`, a short list)."""
    document = character if _native.is_native(character) else None
    character = variants.activate(_native.as_legacy(character), variant_rules)
    native = "_derivation" in character
    variant_rules = variants.active(character)
    errors: list[str] = []
    warnings: list[str] = []
    derived = _build_derived(character)

    level = character.get("level", 1)
    prof = character.get("proficiencies", {})
    for skill in m.KNOWN_SKILLS:
        value = prof.get(skill, 0)
        rank = m.RANK_BY_VALUE.get(value)
        if rank and not m.skill_rank_legal_at_level(rank, level):
            errors.append(
                f"'{skill}' is {rank} but that requires character level "
                f"{m.SKILL_RANK_MIN_LEVEL[rank]} (currently level {level})"
            )

    feats = character.get("feats", [])
    seen = set()
    _repeat_conn = get_connection()
    _repeat_cache: dict[str, bool] = {}

    def _repeatable_names(feat_name: str) -> bool:
        if feat_name not in _repeat_cache:
            _repeat_cache[feat_name] = _is_repeatable_feat(_repeat_conn, feat_name)
        return _repeat_cache[feat_name]

    for f in feats:
        name = f[0] if f else None
        if not name:
            continue
        # Skill Increases and feat-granted Skill Trainings ride in the feat
        # list because that is where the sheet's Advancement page reads a
        # level's gains from, but they are not feats and repeating one is not
        # only legal, it is the norm: Athletics goes trained -> expert ->
        # master -> legendary through four separate increases naming the same
        # skill. Counting those as duplicate feats reported hard errors on a
        # correct build.
        if _is_skill_row(f) or _is_granted_row(f):
            continue
        key = name.strip().lower()
        if key in seen and not _repeatable_names(name):
            errors.append(f"Duplicate feat: {name}")
        seen.add(key)
    _repeat_conn.close()

    overrides = pfs.load_overrides()
    ancestry_taken = 0
    archetype_trait_taken = 0
    additional = _held_additional_feats(character)
    has_ancestral_paragon = False
    conn = get_connection()
    try:
        for f in feats:
            name = f[0] if f else None
            if not name:
                continue
            if _is_granted_row(f):
                continue
            if _is_skill_row(f):
                # A skill name, not a feat name. Looking it up would report
                # every skill increase on the sheet as an unverifiable feat.
                continue
            entry = conn.execute(
                "SELECT id, name, category, rarity, traits FROM entries "
                "WHERE pack = 'feats' AND name = ? COLLATE NOCASE",
                (name,),
            ).fetchone()
            if not entry:
                # The name may carry the choice made inside the feat --
                # "Advanced Maneuver (Combat Grab)". Retry on the base name, but
                # only after the whole string has failed, since a parenthetical
                # is sometimes the printed name ("Tusks (Orc)").
                base = m.strip_trailing_parenthetical(name)
                if base:
                    entry = conn.execute(
                        "SELECT id, name, category, rarity, traits FROM entries "
                        "WHERE pack = 'feats' AND name = ? COLLATE NOCASE",
                        (base,),
                    ).fetchone()
            if not entry:
                warnings.append(f"Feat '{name}' not found in rules database -- cannot verify prerequisites")
                continue
            if absorbed := absorbed_feats.note(conn, entry["name"]):
                warnings.append(absorbed)
            if entry["category"] == "ancestry":
                ancestry_taken += 1
            taken_at = f[3] if len(f) > 3 and isinstance(f[3], int) else level
            offers = additional_feats.for_feat(additional, entry["id"], taken_at)
            if offers or "archetype" in json.loads(entry["traits"] or "[]"):
                archetype_trait_taken += 1
            if name.strip().lower() == "ancestral paragon":
                has_ancestral_paragon = True
            prereq_rows = conn.execute(
                "SELECT raw_text, kind, structured FROM prerequisites WHERE entry_id = ?",
                (entry["id"],),
            ).fetchall()
            status, checks = taken_feats.status(conn, character, entry["id"], prereq_rows, derived, document)
            if status != "eligible":
                status, checks = additional_feats.reconsider(prereq_rows, checks, offers)
            if status == "ineligible":
                unmet = [c["raw_text"] for c in checks if c["satisfied"] is False]
                errors.append(f"'{name}' prerequisites no longer met: {', '.join(unmet)}")
            elif status == "unconfirmed":
                unclear = [c["raw_text"] for c in checks if c["satisfied"] is None]
                warnings.append(f"'{name}' prerequisites could not be auto-verified: {', '.join(unclear)}")

        class_row = conn.execute(
            "SELECT ancestry_feat_levels FROM class_progression WHERE class_slug = ?",
            (_real_slug("classes", character.get("class", "")),),
        ).fetchone()
    finally:
        conn.close()

    if class_row:
        base_levels = json.loads(class_row["ancestry_feat_levels"])
        if "ancestry-paragon" in variant_rules:
            ancestry_budget = (2 if level >= 1 else 0) + len([lvl for lvl in range(3, level + 1, 2)])
        else:
            ancestry_budget = len([lvl for lvl in base_levels if lvl <= level])
        if has_ancestral_paragon:
            ancestry_budget += 1
        if ancestry_taken > ancestry_budget:
            variant_hint = (
                ""
                if "ancestry-paragon" in variant_rules
                else " -- pass variant_rules=['ancestry-paragon'] if this table uses that "
                "variant rule (Gamemastery Guide p.194 grants 2 ancestry feats at level 1 and one "
                "more at every odd level)"
            )
            errors.append(
                f"{ancestry_taken} ancestry-category feats taken but only {ancestry_budget} "
                f"slot(s) available at level {level}{variant_hint}"
            )

    if "free-archetype" in variant_rules:
        expected_min = len([lvl for lvl in range(2, level + 1, 2)])
        if archetype_trait_taken < expected_min:
            warnings.append(
                f"Free Archetype variant active: {archetype_trait_taken} archetype "
                f"feat(s) taken, expected roughly {expected_min} (one per even level up to "
                f"level {level}) -- worth double-checking whether any were skipped "
                "intentionally."
            )
    slot_errors, slot_warnings = _validate_free_archetype_slots(character, "free-archetype" in variant_rules)
    errors.extend(slot_errors)
    warnings.extend(slot_warnings)

    errors.extend(_validate_dedication_exclusivity(character))
    for feat, ancestries in derived["unnamed_heritages"]:
        warnings.append(
            f"'{feat}' gives a second {' or '.join(ancestries)} heritage, but no such heritage is recorded as its "
            f"choice (`parameter` in a character document), so nothing it gives is counted."
        )
    if derived["untied_heritage"]:
        warnings.append(
            "Custom Mixed Heritage is tied to an ancestry, which isn't recorded (`build.mixedAncestry` in a character "
            "document), so its traits, vision and ancestry feats aren't counted."
        )
    grants, archetypes = character_skill_grants(character)
    warnings.extend(_validate_fixed_trained_skills(character, archetypes))
    warnings.extend(_validate_granted_skills(character, grants))
    warnings.extend(_validate_trained_skill_count(character, grants, archetypes))
    warnings.extend(_validate_proficiency_ranks(character))
    warnings.extend(_validate_worn_armor(character))
    warnings.extend(
        _validate_attribute_boosts(
            character,
            gradual_boosts=variants.GRADUAL_BOOSTS in variant_rules,
        )
    )
    derivation = character.get("_derivation") or {}
    for key in ("subclass_findings", "choice_findings"):
        # One on a skill is among the warnings on skills already.
        warnings.extend(f["message"] for f in derivation.get(key) or [] if f["message"] not in warnings)
    warnings.extend(_validate_chosen_feats(character, derivation.get("feats_chosen") or [], derived, document))
    warnings.extend(derivation.get("skill_increase_notes") or [])
    warnings.extend(derivation.get("apex_notes") or [])
    warnings.extend(_validate_feat_slots(character, variant_rules))
    conn = get_connection()
    try:
        slug = _real_slug("classes", character.get("class") or "")
        warnings.extend(spell_capacity.excess_spells(conn, character, slug, native))
        warnings.extend(_validate_focus_spells(conn, character))
        warnings.extend(derivation.get("class_archetype_notes") or class_archetypes.notes(conn, character))
        if not derivation:
            if without := class_archetypes.missing_dedication(conn, character):
                warnings.append(without)
            held = passive_traits.recorded_entries(conn, character)
            warnings.extend(f["message"] for f in elemental_list.undecided(character, held)[0])
        too_many, not_checked = (None, None) if native else skill_budget.check(
            conn, character, slug, _background_slug(character)
        )
    finally:
        conn.close()
    if too_many:
        warnings.append(too_many)

    result: dict[str, Any] = {"errors": errors, "warnings": warnings}
    if not_checked:
        result["not_checked"] = [not_checked]
    if pfs_legal_only:
        report = _validate_pfs(character)
        result["pfs"] = report
        # Keep the flat warnings usable on their own -- a caller reading only
        # `warnings` (as every caller did before `pfs` existed) still sees
        # what needs a boon or access.
        for entry in report["requires_boon"]:
            warnings.append(
                f"PFS: {entry['kind']} '{entry['name']}' is {entry['status']} "
                f"({entry['rarity']}, {entry['source']})"
            )
        for entry in report["needs_access"]:
            warnings.append(
                f"PFS: {entry['kind']} '{entry['name']}' needs access "
                f"({entry['rarity']}, {entry['source']}), and nothing recorded gives it"
            )
        for entry in report["unchecked"]:
            warnings.append(
                f"PFS: {entry['kind']} '{entry['name']}' could not be checked " f"-- {entry['reason']}"
            )
    return result


def _validate_chosen_feats(
    character: dict[str, Any], chosen: list[dict[str, str]], derived: dict[str, Any], document: Any
) -> list[str]:
    """The prerequisites of the feats chosen where something gives one: `chosen`
    has the name and what gave it. "For which you meet the prerequisites"
    (Versatile Human). Those in a slot are checked with the other feats."""
    in_slot = {
        name.strip().lower() for f in character.get("feats") or [] if f and f[0] and not _is_granted_row(f)
        and not _is_skill_row(f) for name in (f[0], m.strip_trailing_parenthetical(f[0])) if name
    }
    warnings = []
    conn = get_connection()
    try:
        for feat in chosen:
            if feat["name"].lower() in in_slot:
                continue
            entry = _feat_entry(conn, feat["name"])
            rows = conn.execute(
                "SELECT raw_text, kind, structured FROM prerequisites WHERE entry_id = ?", (entry["id"],)
            ).fetchall()
            status, checks = taken_feats.status(conn, character, entry["id"], rows, derived, document)
            if status == "ineligible":
                unmet = ", ".join(c["raw_text"] for c in checks if c["satisfied"] is False)
                warnings.append(
                    f"{feat['name']} is recorded as the feat that {feat['source']} gives, but the character doesn't "
                    f"meet its prerequisites: {unmet}"
                )
    finally:
        conn.close()
    return warnings


_ABILITIES = ("str", "dex", "con", "int", "wis", "cha")


def _feat_slot_bucket(category: str, free_archetype: bool) -> str | None:
    """Which feat-slot schedule a recorded feat's category counts against, or
    None when it fills no scheduled slot.

    Character files disagree wildly on this label -- Pathbuilder writes bare
    slugs ('class', 'skill', 'classfeature'), the hand-written files write
    prose ('Class Feat', 'Awarded Feat'), and some exports name a class feat
    after its class instead of the generic label ('Fighter Feat', 'Champion
    Feat') -- so match on substrings, with traps to avoid:

    * `classfeature` contains "class" but is an automatic class feature, not a
      feat filling a class slot.
    * `Skill Increase` contains "skill" but is a proficiency-rank bump, not a
      feat -- counting it as one would mask a genuinely missing Skill Feat.
      Confirmed live: real exports use both categories, and PF2e's own
      skill-feat and skill-increase level lists overlap almost entirely, so
      this collision fires often, not just in theory.
    * An archetype feat normally *does* consume a class feat slot, so it
      counts as one -- unless Free Archetype is running, where it has a slot
      of its own and the class slot is still owed.
    * A `'<ClassName> Feat'` label (confirmed live) matches none of the four
      generic bucket words, so it needs its own fallback rather than being
      silently dropped as "fills no slot" -- which would report an owed
      class feat as still missing even though one was taken.
    """
    text = (category or "").strip().lower()
    if not text or "classfeature" in text.replace(" ", ""):
        return None
    # Bonus feats from a background, boon or GM award sit outside the
    # schedule entirely; counting them would mask a genuinely empty slot.
    if any(word in text for word in ("awarded", "bonus", "heritage", "granted", "increase")):
        return None
    if "archetype" in text or "dedication" in text:
        return None if free_archetype else "class"
    for bucket in ("class", "skill", "general", "ancestry"):
        if bucket in text:
            return bucket
    if text.rsplit(" ", 1)[-1] == "feat":
        return "class"
    return None


_NAMED_FEAT_SLOT = re.compile(r"(.+ feat) \d+", re.IGNORECASE)


def _credited_slot(feat: Any, free_archetype: bool) -> str | None:
    """`_feat_slot_bucket` for a recorded feat. A category of 'Archetype Feat'
    says what the feat is, not what it was bought with, so there a slot name
    such as 'Fighter Feat 2' (index 4) decides."""
    category = str(feat[2] or "") if len(feat) > 2 else ""
    if "archetype" in category.lower() and len(feat) > 4:
        named = _NAMED_FEAT_SLOT.fullmatch(str(feat[4] or "").strip())
        category = named[1] if named else category
    return _feat_slot_bucket(category, free_archetype)


_FREE_ARCHETYPE_SLOT = re.compile(r"free archetype (\d+)", re.IGNORECASE)


def _free_archetype_slot(feat: Any) -> int | None:
    """The level of the Free Archetype slot a recorded feat fills, or None when
    the row does not say it fills one.

    Only the slot name (index 4) settles it. An archetype feat may be taken
    with an ordinary class or skill slot, so its category ('Archetype Feat')
    proves nothing, and neither does a hand-written 'Archetype Feat' slot name.
    A row Pathbuilder marks as a `childChoice` belongs to the feat above it and
    spends no slot of its own.
    """
    if not isinstance(feat, (list, tuple)) or len(feat) < 5 or _is_granted_row(feat):
        return None
    if len(feat) > 5 and feat[5] == "childChoice":
        return None
    match = _FREE_ARCHETYPE_SLOT.fullmatch(str(feat[4] or "").strip())
    return int(match[1]) if match else None


def _validate_free_archetype_slots(character: dict[str, Any], active: bool) -> tuple[list[str], list[str]]:
    """(errors, warnings) for feats recorded in Free Archetype slots.

    The variant gives one "extra class feat at 2nd level and every even level
    thereafter" (GM Core pg. 84), so a second feat in a slot, or a slot at any
    other level, is certainly over budget. A slot used without the variant is
    only a warning: the likelier mistake is not having recorded the variant.
    So is a feat there that belongs to no archetype, though the slot is "only
    for archetype feats": the data doesn't tie every such feat to its archetype.
    """
    level = int(character.get("level") or 1)
    filled: dict[int, list[str]] = {}
    for feat in character.get("feats") or []:
        slot = _free_archetype_slot(feat)
        if slot is not None:
            filled.setdefault(slot, []).append(str(feat[0]))

    errors = []
    for slot, names in sorted(filled.items()):
        if slot < 2 or slot % 2 or slot > level:
            errors.append(
                f"{', '.join(names)} recorded in a level {slot} Free Archetype slot, which a level "
                f"{level} character does not have -- the variant gives one at each even level"
            )
        elif len(names) > 1:
            errors.append(
                f"{len(names)} feats recorded in the level {slot} Free Archetype slot, "
                f"which holds one: {', '.join(names)}"
            )
    warnings = []
    if filled and not active:
        warnings.append(
            "Feats are recorded in Free Archetype slots but the variant is not on -- pass "
            "variant_rules=['free-archetype'], or record it in build.variantRules, if this table uses it."
        )
    if filled:
        conn = get_connection()
        try:
            known = additional_feats.listings(conn)  # Without them, an additional feat looks like any other.
            of_an_archetype = {r["name"] for r in _archetype_rows(character)}
            others = [
                (name, slot)
                for slot, names in sorted(filled.items())
                for name in names
                if known and name.strip() not in of_an_archetype and _feat_entry(conn, name)
            ]
        finally:
            conn.close()
        for name, slot in others:
            warnings.append(
                f"'{name}' is recorded in the level {slot} Free Archetype slot, which takes only archetype "
                "feats (GM Core pg. 84), but it is not known to be a feat of any archetype the character has"
            )
    return errors, warnings


def _validate_feat_slots(character: dict[str, Any], variant_rules: frozenset[str]) -> list[str]:
    """Scheduled feat slots at or below the character's level with no feat
    recorded in them.

    Every class's own level arrays are ingested (`class_progression`), so
    "you are owed a 10th-level class feat" is a fact this project holds and
    was simply never checking -- confirmed live on a real level-10 build
    with both its 10th-level class and skill feats unfilled and validating
    clean.

    A warning rather than an error: a character can be mid-level-up, and the
    category labels are free text that no schema enforces, so a
    false positive here should never block a build.

    Ancestry is skipped under Ancestry Paragon, whose schedule this doesn't
    model -- the existing budget check above covers over-spending there.

    `variant_rules` must already be normalized (see `variants.rule_set`) --
    this is only ever called from `validate_build`, which normalizes once at
    entry rather than every callee normalizing the same list again.
    """
    level = int(character.get("level") or 1)
    slug = _real_slug("classes", character.get("class", ""))
    rows = _fetchall(
        "SELECT class_feat_levels, skill_feat_levels, general_feat_levels, "
        "ancestry_feat_levels FROM class_progression WHERE class_slug = ?",
        (slug,),
    )
    if not rows:
        return []
    schedule = rows[0]
    free_archetype = "free-archetype" in variant_rules

    taken: dict[str, set[int]] = {}
    for feat in character.get("feats") or []:
        if not (isinstance(feat, (list, tuple)) and feat):
            continue
        if _free_archetype_slot(feat) is not None:
            continue  # On top of the class's own slots, whatever its category says.
        bucket = _credited_slot(feat, free_archetype)
        if not bucket:
            continue
        try:
            taken.setdefault(bucket, set()).add(int(feat[3]) if len(feat) > 3 and feat[3] else 1)
        except (TypeError, ValueError):
            continue

    warnings = []
    for bucket, column in (
        ("class", "class_feat_levels"),
        ("skill", "skill_feat_levels"),
        ("general", "general_feat_levels"),
        ("ancestry", "ancestry_feat_levels"),
    ):
        if bucket == "ancestry" and "ancestry-paragon" in variant_rules:
            continue
        due = [lvl for lvl in json.loads(schedule[column] or "[]") if lvl <= level]
        missing = [lvl for lvl in due if lvl not in taken.get(bucket, set())]
        if missing:
            levels = ", ".join(str(lvl) for lvl in missing)
            warnings.append(
                f"No {bucket} feat recorded for level {levels} -- the class "
                f"grants one at each of those levels and the character is "
                f"level {level}."
            )
    return warnings


# Where to look each part of a character up, in the order a player would read
# them off a sheet. `pack` is checked first so a name that exists in several
# packs resolves to the right one -- "Death Warden Dwarf" is both a heritage
# and a heritage feat, and "Battle Medicine" is a feat and (as a grant) a
# background line.
_PFS_SUBJECTS = (
    ("class", "classes"),
    ("ancestry", "ancestries"),
    ("heritage", "heritages"),
    ("background", "backgrounds"),
)


def _check_every_option(character: dict[str, Any], check: Callable[..., None]) -> None:
    """Calls `check(kind, name, pack)` for each option `_validate_pfs` covers."""
    for kind, pack in _PFS_SUBJECTS:
        check(kind, character.get(kind), pack)
    for feat in character.get("feats") or []:
        if isinstance(feat, (list, tuple)) and feat and not _is_skill_row(feat):
            check("feat", feat[0], "feats")
    for weapon in character.get("weapons") or []:
        if isinstance(weapon, dict):
            check("weapon", weapon.get("name"), "equipment")
    for armor in character.get("armor") or []:
        if isinstance(armor, dict):
            check("armor", armor.get("name"), "equipment")
    for item in character.get("equipment") or []:
        if isinstance(item, (list, tuple)) and item:
            check("item", item[0], "equipment")
        elif isinstance(item, dict):
            check("item", item.get("name"), "equipment")
    for caster in character.get("spellCasters") or []:
        if not isinstance(caster, dict):
            continue
        kind = str(caster.get("spellcastingType") or "").lower()
        slotted = kind in ("prepared", "spontaneous") and not casting.is_innate(caster)
        for key in ("spells", "prepared", "blendedSpells", "spellbook"):
            for rank in caster.get(key) or []:
                for name in (rank.get("list") if isinstance(rank, dict) else None) or []:
                    check("spell", name, "spells", slotted)
    for group in casting.focus_groups(character):
        for name in group["cantrips"] + group["spells"]:
            check("focus spell", name, "spells")
    for name in character.get("rituals") or []:
        check("ritual", name, "spells")


def _validate_focus_spells(conn: sqlite3.Connection, character: dict[str, Any]) -> list[str]:
    """A warning for each focus spell that nothing recorded gives, with what
    would (see access.py), and for more domain spells than there are feats to
    choose them with. Focus spells are learned "only through special class
    features or feats" (AoN Rules.aspx?ID=276). One that an open choice may
    give, or that no text says how to get, is left alone."""
    names = dict.fromkeys(
        name for group in casting.focus_groups(character) for name in group["cantrips"] + group["spells"]
    )
    grants = access.CharacterGrants(conn, character) if names else None
    warnings = []
    found = []
    for name in names:
        row = next((
            row for spelling in (name, m.strip_trailing_parenthetical(name)) if spelling
            if (row := lookup.first(conn, "name", spelling, "spells"))
        ), None)
        if row:
            found.append(dict(row))
        if row and grants.is_focus(row) and (source := grants.missing_focus_source(dict(row))):
            warnings.append(f"Nothing recorded gives the focus spell '{row['name']}'. {source}")
    return warnings + (grants.excess_domain_spells(found) if grants else [])


def _validate_pfs(character: dict[str, Any]) -> dict[str, Any]:
    """Every option on the character checked against the PFS heuristic, as a
    structured report rather than a yes/no.

    A verdict alone is not actionable: a player told "not legal" still has to
    work out *which* choice needs the boon, and a build is usually one option
    away from legal. So this returns the offending options with their rarity
    and source, plus the ones that couldn't be checked at all, which matter
    just as much -- a name this project can't resolve is not evidence of
    legality.

    Coverage is class, ancestry, heritage, background, every feat, spell and
    ritual, and every piece of equipment. An earlier version checked feats
    alone, which meant a character could be reported clean while their *class*
    was restricted.

    An uncommon option goes under `needs_access`, not `requires_boon`: rated
    Standard, it is legal for anyone with access, and a class feature or feat
    that grants it is access (https://2e.aonprd.com/PFS.aspx). So one the
    character's own record grants (see access.py) is not reported at all,
    unless an override restricts it, which no grant lifts. A grant counts for
    a rare option too, but never for a unique one.

    The heuristic itself remains rarity plus a curated override list, and is
    not authoritative -- see pfs.py. Notably it cannot see that the same feat
    can be Standard in one printing and Limited in another (Defy the Darkness
    is Limited in the Advanced Player's Guide and Standard in its Player Core
    reprint), because rarity is identical in both.
    """
    overrides = pfs.load_overrides()
    requires_boon: list[dict[str, Any]] = []
    needs_access: list[dict[str, Any]] = []
    unchecked: list[dict[str, Any]] = []

    conn = get_connection()
    grants = access.CharacterGrants(conn, character)
    seen_spells: set[tuple[str, bool]] = set()

    def check(kind: str, name: str, pack: str | None, slotted: bool = False) -> None:
        name = str(name or "").strip()
        if not name or name.lower() in ("not set", "none", "-"):
            return
        base = (
            "SELECT id, name, slug, pack, type, traits, rarity, source_book, access_text FROM entries WHERE "
        )
        first = f"ORDER BY {lookup.ORDER} LIMIT 1"
        if pack == "spells":
            # The same spell can be known, prepared twice and a focus spell. No
            # other pack will do for one: a feat often shares its spell's name.
            if (name.lower(), slotted) in seen_spells:
                return
            seen_spells.add((name.lower(), slotted))
            for spelling in (name, m.strip_trailing_parenthetical(name)):  # "Shield (Archetype)"
                rows = _fetchall(base + "name = ? COLLATE NOCASE AND pack = 'spells' LIMIT 1", (spelling,))
                if rows:
                    rate(kind, rows[0], slotted)
                    return
            unchecked.append(
                {"name": name, "kind": kind, "reason": "no spell of that name in the rules data"}
            )
            return
        rows: list[dict[str, Any]] = []
        if pack:
            rows = _fetchall(base + f"name = ? COLLATE NOCASE AND pack = ? {first}", (name, pack))
        if not rows:
            # The character's own label for a thing often disagrees with the
            # pack it lives in -- a heritage recorded as a feat, say -- so a
            # miss in the expected pack is not a miss.
            rows = _fetchall(base + f"name = ? COLLATE NOCASE {first}", (name,))
        if not rows and pack:
            # A replayed feat carries the choice made in it: "Assurance (Medicine)".
            bare = m.strip_trailing_parenthetical(name)
            rows = _fetchall(base + f"name = ? COLLATE NOCASE AND pack = ? {first}", (bare, pack))
        if not rows:
            # Several entries are stored under a qualified name the character
            # records bare: "Spirit Familiar" is "Spirit Familiar (Animist)".
            escaped = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            rows = _fetchall(base + "name LIKE ? ESCAPE '\\' COLLATE NOCASE", (f"{escaped} (%",))
            if len({r["rarity"] for r in rows}) > 1:
                unchecked.append(
                    {
                        "name": name,
                        "kind": kind,
                        "reason": "several entries share this name and disagree on " "rarity; check by hand",
                    }
                )
                return
        if not rows:
            unchecked.append(
                {"name": name, "kind": kind, "reason": "no entry of that name in the rules data"}
            )
            return
        rate(kind, rows[0])

    def rate(kind: str, row: dict[str, Any], slotted: bool = False) -> None:
        status = pfs.pfs_status(row["name"], row["rarity"], overrides, row["access_text"])
        if status["status"] == "legal":
            return
        if status["source"] != "override" and row["rarity"] != "unique":
            if grants.covers(row, slotted=slotted):
                return
            if source := grants.possible_source(row, slotted=slotted):
                unchecked.append(
                    {
                        "name": row["name"],
                        "kind": kind,
                        "reason": f"{row['rarity']}; '{source}' would grant it, but the choice "
                        "that option belongs to isn't recorded",
                    }
                )
                return
        way = row["access_text"] or (grants.missing_focus_source(row) if grants.is_focus(row) else None)
        (needs_access if status["status"] == "needs_access" else requires_boon).append(
            {
                "name": row["name"],
                "kind": kind,
                "status": status["status"],
                "rarity": row["rarity"],
                "source": row["source_book"],
                "note": status["note"],
                **({"access": way} if way else {}),
            }
        )

    try:
        _check_every_option(character, check)
    finally:
        conn.close()

    return {
        "legal": not requires_boon and not needs_access,
        "requires_boon": requires_boon,
        "needs_access": needs_access,
        "unchecked": unchecked,
        "authoritative": False,
        "note": (
            "Rarity-based heuristic plus a curated override list, not a "
            "read of Paizo's Character Options page. 'legal': true means "
            "nothing was flagged, not that the build is sanctioned -- "
            "check anything that matters with rules_search_aon, whose 'pfs' "
            "value is the actual rating."
        ),
    }


def _validate_creation_boosts(character: dict[str, Any], recorded: dict[str, Any]) -> list[str]:
    """The ancestry, background and class boosts, each against its own limits.
    Fewer than a source grants is not reported: the build may be unfinished."""
    warnings: list[str] = []
    for source in ("ancestry", "background"):
        chosen = recorded[source]
        repeated = sorted({a for a in chosen if chosen.count(a) > 1})
        if repeated:
            warnings.append(
                f"{source.capitalize()} boosts repeat {', '.join(repeated)}; boosts from "
                f"one source must each go to a different attribute."
            )
    if len(recorded["class"]) > 1:
        warnings.append(f"A class grants one attribute boost, but {len(recorded['class'])} are recorded.")
    key = str(character.get("keyability") or "").lower()
    if len(recorded["class"]) == 1 and key in _ABILITIES and recorded["class"] != [key]:
        warnings.append(
            f"The class's attribute boost went to {recorded['class'][0].upper()}, but it must go to the key "
            f"attribute, which is {key.upper()}."
        )
    flaws = recorded["flaws"]
    repeated = sorted({a for a in flaws if flaws.count(a) > 1})
    if repeated:
        # Player Core p. 23, "Optional: Voluntary Flaws".
        warnings.append(f"More than one flaw applied to {', '.join(repeated)}; the limit is one each.")

    # Two boosts are always legal: any ancestry may take two free ones in place
    # of what it lists. More than two must be the listed set, flaw included.
    chosen = recorded["ancestry"]
    row = _fetchall(
        "SELECT boosts, flaws FROM ancestry_boosts WHERE ancestry_slug = ?",
        (_real_slug("ancestries", character.get("ancestry") or ""),),
    )
    if row and len(chosen) > 2 and len(set(chosen)) == len(chosen):
        listed_flaws = {a for tier in json.loads(row[0]["flaws"]).values() for a in tier.get("value") or []}
        if _open_boosts(json.loads(row[0]["boosts"]), chosen) is None:
            warnings.append(
                f"Ancestry boosts ({', '.join(chosen)}) are neither the ones "
                f"{character['ancestry']} lists nor the alternative of two free boosts."
            )
        elif missing := sorted(listed_flaws - set(flaws)):
            warnings.append(
                f"{character['ancestry']}'s listed boosts come with a flaw in {', '.join(missing)}, "
                f"which isn't recorded; only taking two free boosts instead avoids it."
            )
    return warnings


def _validate_attribute_boosts(character: dict[str, Any], gradual_boosts: bool = False) -> list[str]:
    """Three checks on a character's attribute array.

    **Limits.** No attribute above +4 at 1st level, and within each source the
    boosts go to different attributes and number no more than it grants
    (Player Core p. 17). Boosts from *different* sources may share an attribute,
    so that is never reported.

    **Half-steps, at 20th only.** An attribute modifier is
    `(score - 10) // 2`, so an odd score holds a point that isn't buying a
    modifier -- but below 20th that is usually the *opposite* of waste. An odd
    score is half-way to its next modifier and completes at the following
    milestone, arriving one milestone sooner than an even score would reach
    it: a level-10 character with Con 19 has +5 from 15th, where Con 18
    would wait until 20th. Only at 20th is there nothing left to complete the
    step, so only 20th is reported. An earlier version warned at every
    milestone and was simply wrong about a level-10 character.

    Not an error even then: a player may want a specific score for an item
    requirement, a story reason, or a planned apex.

    **Derivability.** When the character carries Pathbuilder's `breakdown`
    (which boosts were applied where), the recorded boosts are replayed --
    ancestry boosts and flaw, background, class key attribute, then four
    distinct boosts at each milestone -- and the result compared with the
    recorded scores. An invested apex item raises one attribute *after* the
    boosts, and both replay and a Pathbuilder export have that in the score. So
    replay's own bonus is taken off before any of these checks, and a build that
    lists an apex item accounting for the difference isn't reported. Otherwise
    a mismatch is a warning rather than an error, and a single attribute one
    modifier high is still called out as what an apex item looks like.
    """
    warnings: list[str] = []
    abilities = character.get("abilities") or {}
    scores = {k: v for k, v in abilities.items() if k in _ABILITIES and isinstance(v, int)}
    if not scores:
        return warnings
    if applied := (character.get("_derivation") or {}).get("apex"):
        scores[applied["attribute"]] = applied["score_from_boosts"]
    level = int(character.get("level") or 1)

    if level >= 20:
        odd = sorted(k.upper() for k, v in scores.items() if v % 2)
        if odd:
            last = "a boost from levels 17 to 20" if gradual_boosts else "the 20th-level boost"
            warnings.append(
                f"Attribute half-steps at level {level}: {', '.join(odd)} "
                f"{'is' if len(odd) == 1 else 'are'} odd, and no further "
                f"boosts are coming, so that point buys no modifier "
                f"((score - 10) // 2). Redirect it to an attribute that lands "
                f"even -- and redirect {last} specifically, "
                f"since nothing after it can complete the step; an earlier boost "
                f"that leaves a score odd is only half a step, and finishes in a "
                f"later set."
            )

    if level == 1:
        over = sorted(k.upper() for k, v in scores.items() if v > 18)
        if over:
            warnings.append(f"{', '.join(over)} above +4; no attribute can be higher than that at 1st level.")

    if not isinstance(abilities.get("breakdown"), dict):
        return warnings

    recorded = _recorded_boosts(character)
    warnings.extend(_validate_creation_boosts(character, recorded))
    replay = {k: 10 for k in _ABILITIES}
    for attr in recorded["flaws"]:
        if attr in replay:
            replay[attr] -= 2

    def apply(attrs: list[str]) -> None:
        for attr in attrs:
            if attr in replay:
                replay[attr] += 2 if replay[attr] < 18 else 1

    apply(recorded["ancestry"])
    apply(recorded["background"])
    apply(recorded["class"])
    milestones = recorded["milestones"]
    boost_levels = variants.boost_levels([variants.GRADUAL_BOOSTS] if gradual_boosts else [])
    off_level: list[int] = []
    for milestone, chosen in sorted(milestones.items()):
        if milestone > level:
            continue
        if len(set(chosen)) != len(chosen):
            warnings.append(
                f"Level-{milestone} attribute boosts repeat an attribute "
                f"({', '.join(chosen)}); boosts gained at the same time must "
                f"each go to a different attribute."
            )
        max_boosts = 1 if gradual_boosts and milestone != 1 else 4
        if chosen and milestone not in boost_levels:
            off_level.append(milestone)
        elif len(chosen) > max_boosts:
            warnings.append(
                f"Level-{milestone} grants {max_boosts} attribute boost(s), but "
                f"{len(chosen)} are recorded."
            )
        apply(chosen)

    if off_level:
        warnings.append(
            f"Free attribute boosts are recorded at level{'s' * (len(off_level) > 1)} "
            f"{', '.join(map(str, off_level))}, but they come only at levels {', '.join(map(str, boost_levels))}."
            + ("" if gradual_boosts else " If this table uses Gradual Attribute Boosts (Gamemastery Guide p.182), pass "
               "variant_rules=['gradual-ability-boosts'] or record gradualAbilityBoosts in build.variantRules.")
        )
    if gradual_boosts:
        for group in variants.GRADUAL_BOOST_SETS:
            chosen = [attribute for milestone in group for attribute in milestones.get(milestone, [])]
            duplicates = sorted({attribute for attribute in chosen if chosen.count(attribute) > 1})
            if duplicates:
                warnings.append(
                    f"Gradual Attribute Boosts repeat {', '.join(duplicates)} "
                    f"within the level-{group[0]}-{group[-1]} boost set."
                )

    off = {k: scores[k] - replay[k] for k in scores if k in replay and scores[k] != replay[k]}
    if off:
        conn = get_connection()
        try:
            raised = next((k for k in off if apex.explains(conn, character, k, replay[k], scores[k])), None)
        finally:
            conn.close()
        off.pop(raised, None)
    if off:
        detail = ", ".join(f"{k.upper()} {scores[k]} vs {replay[k]}" for k in sorted(off))
        note = (
            " A single attribute one modifier above its boosts is what an invested apex item looks like, "
            "but the gear lists none that raises it."
            if list(off.values()) == [2]
            else ""
        )
        warnings.append(f"Recorded attributes don't match the recorded boosts: {detail}." f"{note}")
    return warnings


def _validate_worn_armor(character: dict[str, Any]) -> list[str]:
    """Other armor marked worn by a character whose own body is armor."""
    conn = get_connection()
    try:
        worn = worn_armor.find(conn, character)
    finally:
        conn.close()
    return worn.conflicts if worn else []


def _feat_entry(conn: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    """The feat a recorded name refers to. The name may carry the choice made
    inside the feat, "Basic Maneuver (Combat Grab)"; whole name first, for the
    reason `m.has_feat` gives."""
    for candidate in (name.strip(), m.strip_trailing_parenthetical(name)):
        row = candidate and conn.execute(
            "SELECT id, name, category, traits FROM entries WHERE pack = 'feats' AND name = ? COLLATE NOCASE "
            "ORDER BY COALESCE(is_remaster, 0) DESC, id LIMIT 1",
            (candidate,),
        ).fetchone()
        if row:
            return {**dict(row), "traits": json.loads(row["traits"] or "[]")}
    return None


def _dedications_behind(
    conn: sqlite3.Connection, feat: dict[str, Any], seen: frozenset[str] = frozenset()
) -> set[str]:
    """Names of the dedications a feat's prerequisites lead back to. Nothing on
    a feat states its archetype, and most name the dedication outright, but
    Advanced Maneuver names only Basic Maneuver, which names Fighter Dedication
    (#122). Only archetype feats are followed: a class feat that needs another
    class feat isn't in an archetype because that one can be. A feat whose
    prerequisites lead nowhere belongs to the archetypes whose pages show it."""
    seen = seen | {feat["id"]}
    found: set[str] = set()
    for row in conn.execute("SELECT kind, structured FROM prerequisites WHERE entry_id = ?", (feat["id"],)):
        structured = json.loads(row["structured"]) if row["structured"] else None
        for name in m.referenced_names(row["kind"], structured):
            needed = _feat_entry(conn, name)
            if not needed or needed["id"] in seen:
                continue
            if "dedication" in needed["traits"]:
                found.add(needed["name"])
            elif "archetype" in needed["traits"]:
                found |= _dedications_behind(conn, needed, seen)
    return found or {r["dedication"] for r in additional_feats.own_feats(conn, feat["id"]) if r["dedication"]}


def _find_archetype(name: str) -> dict[str, Any]:
    """The archetype a caller names, as "Wrestler", "Wrestler Dedication" or a
    slug: its `name`, its `dedication` (None for an artifact's archetype, such
    as Gelid Shard) and whether that `is_legacy`. `error` if there is none."""

    def key(text: str) -> str:
        text = re.sub(r"[^a-z0-9]+", " ", text.lower().replace("'", "").replace("\u2019", "")).strip()
        return re.sub(r" (class archetype|archetype|dedication)$", "", text)

    conn = get_connection()
    try:
        known: dict[str, dict[str, Any]] = {}
        legacy = {}
        for row in conn.execute("SELECT name, traits, is_remaster FROM entries WHERE pack = 'feats' ORDER BY name"):
            if "dedication" in json.loads(row["traits"] or "[]"):
                legacy[row["name"]] = row["is_remaster"] == 0
                known[key(row["name"])] = {
                    "name": row["name"].removesuffix(" Dedication"), "dedication": row["name"]
                }
        # Seneschal's dedication is Seneschal Witch Dedication, so page names count too.
        for row in [*additional_feats.own_feats(conn), *additional_feats.listings(conn)]:
            label = row["archetype"].removesuffix(" (Class Archetype)")
            known.setdefault(key(label), {"name": label, "dedication": row["dedication"]})
    finally:
        conn.close()
    wanted = key(name)
    if found := known.get(wanted):
        return {**found, "is_legacy": legacy.get(found["dedication"], False)}
    near = [k for k in known if wanted and wanted in k]
    near += [k for k in difflib.get_close_matches(wanted, known, n=5) if k not in near]
    hint = f". Did you mean {', '.join(known[k]['name'] for k in near[:5])}?" if near else ""
    return {"error": f"No archetype named '{name}'{hint}"}


def _is_feat_of(conn: sqlite3.Connection, feat: dict[str, Any], archetype: dict[str, Any]) -> bool:
    """Whether a feat is the dedication or one of the own feats of an
    archetype from `_find_archetype`; its additional feats are not."""
    if archetype["dedication"] is None:
        return any(r["archetype"] == archetype["name"] for r in additional_feats.own_feats(conn, feat["id"]))
    if "dedication" in json.loads(feat["traits"] or "[]"):
        return feat["name"] == archetype["dedication"]
    return archetype["dedication"] in _dedications_behind(conn, feat)


def _held_additional_feats(character: dict[str, Any]) -> list[dict[str, Any]]:
    """`additional_feats.held` on a connection of its own."""
    conn = get_connection()
    try:
        return additional_feats.held(conn, character)
    finally:
        conn.close()


def _archetype_rows(character: dict[str, Any]) -> list[dict[str, Any]]:
    """Every recorded feat that is a dedication, carries the archetype trait or
    belongs to an archetype, in recorded order: its `name` as recorded, the
    `feat` it is, its `level` (None if not recorded) and `dedications`, the
    names of those whose archetype it is a feat of (empty for a dedication).

    `listed_only` holds those of `dedications` that merely list it as an
    additional feat. It counts whenever its level allows, though the character
    may have taken it from their own class: nothing records which."""
    rows = []
    conn = get_connection()
    try:
        additional = additional_feats.held(conn, character)
        for row in character.get("feats") or []:
            if not (row and row[0]) or _is_skill_row(row):
                continue
            name = row[0].strip()
            if _is_granted_row(row) and conn.execute(
                "SELECT 1 FROM entries WHERE pack = 'class-features' AND name = ? COLLATE NOCASE", (name,)
            ).fetchone():
                continue  # Rogue's Surprise Attack, not the assassin's (#115).
            feat = _feat_entry(conn, name)
            if not feat:
                continue
            level = row[3] if len(row) > 3 and isinstance(row[3], int) else None
            behind = set() if "dedication" in feat["traits"] else _dedications_behind(conn, feat)
            listed = {o["dedication"] for o in additional_feats.for_recorded(additional, name, level)}
            if behind or listed or "archetype" in feat["traits"]:
                rows.append(
                    {
                        "name": name,
                        "feat": feat,
                        "level": level,
                        "dedications": behind | listed,
                        "listed_only": listed - behind,
                    }
                )
    finally:
        conn.close()
    return rows


def _archetype_feats(character: dict[str, Any]) -> list[dict[str, Any]]:
    """The character's feats per archetype, one item for each dedication taken.
    Derived from the feat list every time, so there is no count to keep in step.

    The rules count two different things. "Two other feats from this
    archetype", in nearly every dedication, is `other_feats`: any feat but the
    dedication. "Each fighter archetype class feat you have" (Fighter
    Resiliency; likewise the resistances of Hellknight Dedication and
    Fortified Flesh) is `class_feats`: the dedication is one, and a skill feat
    is not."""
    rows = _archetype_rows(character)
    result = []
    for row in rows:
        dedication = row["feat"]
        if "dedication" not in dedication["traits"] or dedication["name"] in {r["dedication"] for r in result}:
            continue
        since = row["level"]
        others = [
            r
            for r in rows
            if dedication["name"] in r["dedications"]
            and (since is None or r["level"] is None or r["level"] >= since)
        ]
        result.append(
            {
                "dedication": dedication["name"],
                "level": since,
                "feats": [r["name"] for r in others],
                "other_feats": len(others),
                "class_feats": sum(r["feat"]["category"] == "class" for r in [row, *others]),
            }
        )
    return result


def _committed_dedications_below_threshold(character: dict[str, Any]) -> list[str]:
    """Names of dedication feats the character has already taken that
    haven't yet met the two-other-archetype-feats threshold -- i.e.
    archetypes a new, different dedication currently can't be added on top
    of. That is the freeform Special text of nearly every dedication feat
    ("You can't select another dedication feat until you have gained two other
    feats from the ... archetype"), which lives nowhere as a structured field.
    Foundry's own reference implementation doesn't enforce it either
    (`src/module/item/feat/document.ts` only normalizes the `dedication`
    trait to imply `archetype`), so this is additive validation."""
    return [a["dedication"] for a in _archetype_feats(character) if a["other_feats"] < 2]


_LORE_SUFFIX_RE = re.compile(r"\s*lore$")


def _unwrap_lore_grant(name: str) -> str:
    """Strips editorial decoration off an ingested lore grant, leaving the
    skill name, correctly spelled. The decoration part exists for one row:
    Returned's ``'**Boneyard Lore (with Additional Lore perks)'``, where upstream
    markdown and a parenthetical aside leaked into the data around an
    otherwise ordinary ``"Boneyard Lore"``. Leading non-word characters and
    anything from a ``" ("`` onward come off; every other grant passes
    through untouched.
    """
    text = re.sub(r"^\W+", "", name.strip())
    return m.correct_lore_spelling(text.split(" (", 1)[0].strip())


def _is_choice_lore(name: str) -> bool:
    """True if a lore grant describes a Lore the *player* names rather than
    a fixed one, e.g. Foreign Aid's ``'Lore skill pertaining to your place
    of origin'`` or Energy Scarred's ``'Lore associated with the chosen
    energy'``. Pathbuilder models exactly these with a free-text box for
    the player to fill in, and the filled-in value lands in the character's
    ordinary ``lores`` list -- so the grant is real and worth validating,
    it just can't be validated *by name*. See
    :func:`_validate_fixed_trained_skills`, which checks presence instead
    of identity for these.

    Detection is by shape, not by pattern-matching the prose: a real grant
    is a skill name ending in "Lore" (428 of 430 rows once
    :func:`_unwrap_lore_grant` has run, which recovers Returned's
    markdown-wrapped ``"Boneyard Lore"``); the two choice grants are
    sentences that merely *begin* with the word, ending in "origin" and
    "energy". Requiring the suffix separates them without encoding either
    sentence.
    """
    return not _LORE_SUFFIX_RE.search(name.strip().lower())


def character_skill_grants(character: dict[str, Any]) -> tuple[list[skill_grants.Grant], set[str]]:
    """What the character's heritage, class features and subclass options train,
    and the class archetypes that change what the class does."""
    conn = get_connection()
    try:
        return skill_grants.for_character(conn, character)
    finally:
        conn.close()


def _validate_granted_skills(character: dict[str, Any], grants: list[skill_grants.Grant]) -> list[str]:
    """Checks that a skill or Lore the heritage, a class feature or a subclass
    option trains has at least the rank that gives. Replay applies these to a
    character document, whose own notes are repeated here: picks a grant makes
    redundant, and those it leaves open."""
    lores = {m.lore_topic(l[0]): l[1] for l in character.get("lores") or [] if len(l) > 1 and l[0]}
    prof = character.get("proficiencies") or {}
    warnings = []
    for grant in grants:
        rank = grant.rank_at(character.get("level", 1))
        if not grant.name or not rank:
            continue
        have = lores.get(m.lore_topic(grant.name), 0) if grant.kind == "lore" else prof.get(grant.name, 0)
        if have < rank * 2:
            warnings.append(
                f"{grant.source} makes the character {_PROFICIENCY_RANK_NAMES[rank]} in {grant.label()}, "
                f"which is recorded as {m.RANK_BY_VALUE.get(have, 'untrained')}"
            )
    return warnings + list((character.get("_derivation") or {}).get("skill_notes") or [])


def _validate_fixed_trained_skills(character: dict[str, Any], archetypes: Iterable[str] = ()) -> list[str]:
    """Checks the character has at least trained rank in every skill their
    background and class *unconditionally* grant (their `trained_skills.
    fixed`/`.lore` -- the deterministic subset, not the player's free
    "additional" choices, which can't be cleanly distinguished from later
    Skill Increases without risking a false positive: by level 10 a
    character has picked up several increases beyond their initial free
    choices, and this project doesn't track which specific skill each
    individual increase went into, only the total count unlocked per
    level). Warnings, not errors -- this is a narrower, more conservative
    check than a full count/identity validation would be, kept to the
    part that's unambiguous at any level."""
    warnings: list[str] = []
    prof = character.get("proficiencies", {})
    # Character-side and grant-side lore names use different conventions
    # (and more than one convention each) -- see `m.lore_topic` for the
    # spellings and where each comes from. Fold both sides through it
    # rather than comparing raw strings.
    lore_names = {m.lore_topic(l[0]) for l in character.get("lores", []) if l and l[0]}

    background_slug = _background_slug(character)
    bg_rows = _fetchall(
        "SELECT trained_skills FROM background_boosts WHERE background_slug = ?", (background_slug,)
    )
    bg_text = background_description(background_slug)
    class_rows = _fetchall(
        "SELECT trained_skills FROM class_progression WHERE class_slug = ?",
        (_real_slug("classes", character.get("class", "")),),
    )
    named_grants: list[tuple[str, str]] = []
    choice_grants: list[str] = []
    for label, rows in (("background", bg_rows), ("class", class_rows)):
        if not rows or not rows[0]["trained_skills"]:
            continue
        trained = json.loads(rows[0]["trained_skills"])
        if label == "class":
            trained = class_skills.apply(_real_slug("classes", character.get("class", "")), trained, archetypes)
        else:
            trained = background_skills.apply(background_slug, trained, bg_text)
        for skill in trained.get("fixed", []):
            if prof.get(skill, 0) <= 0:
                warnings.append(
                    f"{label.capitalize()} grants training in '{skill}' but it's not "
                    "trained (or higher) in this character's proficiencies"
                )
        # One of the options is trained whatever the player did: if another
        # source already trains the one they pick, it is trained all the same.
        for choice in trained.get("choice", []):
            options = [o["value"] for o in choice["options"]]
            if not any(prof.get(skill, 0) > 0 for skill in options):
                warnings.append(
                    f"{label.capitalize()} grants training in a choice of "
                    f"{', '.join(options)}, but none of them is trained (or higher) "
                    "in this character's proficiencies"
                )
        for lore in trained.get("lore", []):
            grant = _unwrap_lore_grant(lore)
            if _is_choice_lore(grant):
                choice_grants.append(label)
            elif label == "background" and background_skills.replaceable(grant, bg_text) and (
                m.lore_topic(grant) not in lore_names
            ):
                # "the Academia Lore skill or a Lore skill associated with your school"
                choice_grants.append(label)
            else:
                named_grants.append((label, grant))

    matched: set[str] = set()
    for label, grant in named_grants:
        key = m.lore_topic(grant)
        if key in lore_names:
            matched.add(key)
        else:
            warnings.append(
                f"{label.capitalize()} grants training in the '{grant}' Lore "
                "skill but it's not present in this character's lores"
            )

    # A player-choice grant has no name to match against, so check presence
    # rather than identity: each one needs a recorded Lore left spare once
    # the named grants have claimed theirs. Catches the case that actually
    # goes wrong -- a character with such a background and no Lore recorded
    # at all -- without inventing an identity check that can't exist.
    if choice_grants:
        spare = len(lore_names - matched)
        if spare < len(choice_grants):
            source = choice_grants[0].capitalize() if len(set(choice_grants)) == 1 else "Background/class"
            warnings.append(
                f"{source} grants {len(choice_grants)} Lore skill(s) of the "
                f"player's own choosing, but the character records {spare} "
                "Lore not already accounted for by a named grant"
            )
    return warnings


def _level1_ability_score(character: dict[str, Any], ability: str) -> int | None:
    """Reconstructs an ability's score as it stood at the end of 1st-level
    character creation, from Pathbuilder's own `abilities.breakdown` boost
    history -- NOT the character's current/final score. This matters
    because ability boosts gained at later milestone levels (5, 10, 15, 20)
    don't retroactively change anything decided during character creation
    (e.g. how many bonus trained skills Intelligence granted); only the
    boosts actually applied *during* 1st-level creation do. Applies flaws
    first, then ancestry free/fixed, background, class, and the level-1
    entry of `mapLevelledBoosts` in that order (the real chargen sequence),
    using the core +2-if-below-18-else-+1 rule per boost. Returns None if
    `breakdown` is missing or malformed, since guessing would risk a wrong
    floor in either direction -- callers should treat None as "can't
    determine, don't check" rather than falling back to the current score,
    which is only coincidentally correct for a level-1 character."""
    breakdown = character.get("abilities", {}).get("breakdown")
    if not isinstance(breakdown, dict):
        return None
    score = 10
    # Real Pathbuilder exports capitalize ability names in `breakdown`
    # ("Str", "Con") where this project's hand-authored character files use
    # lowercase -- confirmed against a live export. Both sides get folded,
    # here and in the boost loop below; comparing raw would silently drop a
    # capitalized flaw and overstate the score by 2.
    flaws = breakdown.get("ancestryFlaws", [])
    if not isinstance(flaws, list):
        return None
    if any(isinstance(f, str) and f.lower() == ability for f in flaws):
        score -= 2
    boost_sources = [
        breakdown.get("ancestryFree", []),
        breakdown.get("ancestryBoosts", []),
        breakdown.get("backgroundBoosts", []),
        breakdown.get("classBoosts", []),
        breakdown.get("mapLevelledBoosts", {}).get("1", []),
    ]
    for source in boost_sources:
        if not isinstance(source, list):
            return None
        for boosted in source:
            if isinstance(boosted, str) and boosted.lower() == ability:
                score += 1 if score >= 18 else 2
    return score


def _level1_int_skill_bonus(character: dict[str, Any]) -> int | None:
    """Free trained skills the character's Intelligence adds at 1st level, on
    top of the class's own `additional` number. None when the level-1 score
    can't be reconstructed for a character above 1st level."""
    score = _level1_ability_score(character, "int")
    if score is None:
        if character.get("level", 1) != 1:
            return None
        score = m.default_character_abilities(character).get("int", 10)
    return max(0, m.ability_mod(score))


def background_skill_picks(background_slug: str, trained: dict[str, Any]) -> int:
    """`background_skills.picks` for callers without a connection."""
    conn = get_connection()
    try:
        return background_skills.picks(conn, background_slug, trained)
    finally:
        conn.close()


def background_description(background_slug: str) -> str:
    """`background_skills.description` for callers without a connection."""
    conn = get_connection()
    try:
        return background_skills.description(conn, background_slug)
    finally:
        conn.close()


def _int_gain_levels(character: dict[str, Any], through: int) -> list[int] | None:
    """The levels from 2nd to `through` at which a boost raised the Intelligence
    modifier, each of which trains a skill and teaches a language (Player Core
    pg. 29, AoN Rules.aspx?ID=2065). None where the boosts aren't recorded."""
    score = _level1_ability_score(character, "int")
    by_level = ((character.get("abilities") or {}).get("breakdown") or {}).get("mapLevelledBoosts")
    if score is None or not isinstance(by_level, dict):
        return None
    found = []
    for at in range(2, through + 1):
        for boosted in by_level.get(str(at)) or []:
            if isinstance(boosted, str) and boosted.lower() == "int":
                before, score = m.ability_mod(score), score + (1 if score >= 18 else 2)
                found += [at] * (m.ability_mod(score) > before)
    return found


def _validate_trained_skill_count(
    character: dict[str, Any], grants: Iterable[skill_grants.Grant] = (), archetypes: Iterable[str] = ()
) -> list[str]:
    """Checks the character has at least as many trained-or-better skills
    (skills at rank >= trained, plus Lores) as the level-1 minimum: class
    `fixed`/`lore`/`choice` skills + class `additional` free picks + the character's
    *level-1* Intelligence modifier (if positive) + background `fixed`/
    `lore` skills + one pick for a background `ChoiceSet` skill, if it has
    one + every skill or Lore the heritage, class features and subclass options
    train at 1st level + one skill for each later boost that raised the
    Intelligence modifier (Player Core pg. 29). Two sources of one skill still
    count as two, since the second gives another of the player's choice
    (Player Core pg. 225).

    The Intelligence-modifier term is the point of this check: it's a core
    rule applying to *every* class's additional-trained-skills count
    ("...becomes trained in a number of skills equal to [class value] plus
    your Intelligence modifier" -- Player Core, Skills step of character
    creation), but `list_classes`' `trained_skills.additional` field is
    deliberately just the class's own flat baseline (see its docstring) --
    a caller who treats that number as the *total* free skill picks, without
    separately adding Intelligence modifier, undercounts. Confirmed as a
    real, previously-hit mistake building a level-10 Magus with Int 14 (+2)
    at 1st level: 2 additional trained skills were picked instead of 4.

    Uses `_level1_ability_score` for Intelligence specifically -- not the
    character's current score -- since a later ability boost (at level 5,
    10, ...) doesn't change the starting number. It trains one skill at its
    own level, counted from the boosts of that level. If `abilities.breakdown` isn't present/well-formed, this check is
    skipped entirely for a character above level 1 (an unreconstructable
    level-1 Intelligence score means no safe floor can be computed), and
    for a level-1 character it falls back to the current score, which is
    exactly the level-1 score by definition.

    This is otherwise a floor check, safe at any character level: a Skill
    Increase can train a brand-new skill instead of raising an
    already-trained one, so the actual count only ever grows from the
    level-1 baseline -- never a false positive for a higher-level character
    who has spent increases on new skills rather than upgrades."""
    warnings: list[str] = []
    prof = character.get("proficiencies", {})
    actual = sum(1 for skill in m.KNOWN_SKILLS if prof.get(skill, 0) >= 2)
    actual += len(character.get("lores", []))

    class_rows = _fetchall(
        "SELECT trained_skills FROM class_progression WHERE class_slug = ?",
        (_real_slug("classes", character.get("class", "")),),
    )
    if not class_rows or not class_rows[0]["trained_skills"]:
        return warnings
    # Through the corrections, or a Ranger's floor is one short (no Nature).
    class_trained = class_skills.apply(
        _real_slug("classes", character.get("class", "")), json.loads(class_rows[0]["trained_skills"]), archetypes
    )
    expected = class_trained.get("additional", 0) + sum(
        len(class_trained.get(key, [])) for key in ("fixed", "lore", "choice")
    )

    background_slug = _background_slug(character)
    bg_rows = _fetchall(
        "SELECT trained_skills FROM background_boosts WHERE background_slug = ?",
        (background_slug,),
    )
    if bg_rows and bg_rows[0]["trained_skills"]:
        bg_trained = background_skills.apply(
            background_slug, json.loads(bg_rows[0]["trained_skills"]), background_description(background_slug)
        )
        expected += len(bg_trained.get("fixed", [])) + len(bg_trained.get("lore", []))
        expected += background_skill_picks(background_slug, bg_trained)

    granted = sum(1 for g in grants if g.level == 1 and g.rank_at(1))
    expected += granted

    int_bonus = _level1_int_skill_bonus(character)
    if int_bonus is None:
        return warnings  # can't reconstruct level-1 Int; don't guess a floor
    expected += int_bonus
    later = len(_int_gain_levels(character, character.get("level") or 1) or [])
    expected += later

    if actual < expected:
        warnings.append(
            f"Character has {actual} trained-or-better skill(s)/lore(s), but the "
            f"{'' if later else 'level-1 '}minimum is {expected} (class fixed/choice + additional skill picks, "
            "background fixed/lore/choice skills, "
            f"{f'{granted} from the heritage, class features or subclass, ' if granted else ''}"
            "and the character's level-1 "
            f"Intelligence modifier if positive{f', plus {later} for its later increases' if later else ''} -- the Int-mod bonus applies to every "
            "class's trained-skill count; double-check it wasn't left out)."
        )
    return warnings


_PROFICIENCY_RANK_NAMES = ["untrained", "trained", "expert", "master", "legendary"]

# Direct-mapped subfeature keys -> the same-named key this project's
# `proficiencies` dict already uses. Everything else in
# `item_proficiency_grants.key` is either 'spellcasting' (see
# `_validate_spellcasting_ranks`) or a class slug (classDC, handled
# separately since it depends on the character's own class).
_PROFICIENCY_GRANT_KEYS = {
    "perception",
    "fortitude",
    "reflex",
    "will",
    "simple",
    "martial",
    "advanced",
    "unarmed",
    "unarmored",
    "light",
    "medium",
    "heavy",
}


def _validate_proficiency_ranks(character: dict[str, Any]) -> list[str]:
    """Checks the character's save/Perception/weapon/armor/class-DC
    proficiency ranks are at least as high as what their class's level-1
    baseline plus every class feature/feat granting a rank increase up to
    their level should produce.

    This closes a gap once tracked as genuinely blocked on unstructured
    data: class features like Juggernaut (Fortitude to master), Weapon
    Legend, and Perception Mastery don't carry a rule element for their
    rank bump at all (confirmed live -- their own `system.rules` is empty)
    -- Foundry's actor-preparation code reads a separate structured field
    instead, `system.subfeatures.proficiencies` (see
    `item_proficiency_grants`), which this project's ingestion previously
    never read either. It's real structured data, not flavor text, so it's
    safe to validate against.

    Deliberately a floor check, not an exact-match one: warns only when the
    character's actual rank is *lower* than the computed minimum, never
    when it's higher (magic items, ABP, and any other rank source this
    project doesn't track could legitimately push it higher without this
    being a real problem). The 'spellcasting' key doesn't map onto one key of
    `proficiencies`, which has one per tradition, so
    `_validate_spellcasting_ranks` checks that."""
    warnings: list[str] = []
    class_slug = _real_slug("classes", character.get("class", ""))
    class_rows = _fetchall(
        "SELECT perception_rank, fortitude_rank, reflex_rank, will_rank, class_dc_rank, "
        "attacks, defenses, granted_items FROM class_progression WHERE class_slug = ?",
        (class_slug,),
    )
    if not class_rows:
        return warnings
    c = class_rows[0]
    level = character.get("level") or 1

    expected: dict[str, int] = {}

    def _bump(key: str, rank: int | None) -> None:
        if rank is None:
            return
        expected[key] = max(expected.get(key, 0), rank)

    _bump("perception", c["perception_rank"])
    _bump("fortitude", c["fortitude_rank"])
    _bump("reflex", c["reflex_rank"])
    _bump("will", c["will_rank"])
    _bump("classDC", c["class_dc_rank"] if c["class_dc_rank"] is not None else 1)  # trained: see character_replay
    attacks = json.loads(c["attacks"]) if c["attacks"] else {}
    for atk_key in ("simple", "martial", "advanced", "unarmed"):
        _bump(atk_key, attacks.get(atk_key))
    defenses = json.loads(c["defenses"]) if c["defenses"] else {}
    for def_key in ("unarmored", "light", "medium", "heavy"):
        _bump(def_key, defenses.get(def_key))

    conn = get_connection()
    try:
        held = passive_traits.recorded_entries(conn, character)
        granted_names = [
            g["name"]
            for g in class_archetypes.features(conn, held.archetype, json.loads(c["granted_items"]))
            if g.get("level") is not None and g["level"] <= level
        ]
    finally:
        conn.close()
    for id_, key in held.denied:
        if held.held[id_]["pack"] == "classes":
            expected[key] = 0
    taken_names = [f[0].strip() for f in character.get("feats", []) if f and f[0]]
    all_names = granted_names + taken_names
    if all_names:
        placeholders = ",".join("?" for _ in all_names)
        rows = _fetchall(
            "SELECT ipg.entry_id, ipg.key AS grant_key, ipg.rank AS grant_rank FROM item_proficiency_grants ipg "
            f"JOIN entries e ON e.id = ipg.entry_id WHERE e.name IN ({placeholders}) COLLATE NOCASE",
            tuple(all_names),
        )
        for row in rows:
            grant_key = row["grant_key"]
            if grant_key == "spellcasting" or (row["entry_id"], grant_key) in held.denied:
                continue
            if grant_key == class_slug:
                grant_key = "classDC"
            elif grant_key not in _PROFICIENCY_GRANT_KEYS:
                continue  # a different class's classDC key -- doesn't apply here
            _bump(grant_key, row["grant_rank"])

    # Ranks that depend on others, such as those of Armor Proficiency and
    # Sentinel Dedication, and those with a condition.
    rules = rank_rules.RankRules(held, character.get("feats") or [])
    ranks = {key: rank * 2 for key, rank in expected.items()}
    rules.apply(ranks)
    prof = character.get("proficiencies", {})
    if "_derivation" in character:
        warnings.extend(character["_derivation"].get("rank_pick_notes") or [])
    elif rules.open and not rules.stated_otherwise(prof):
        # An export doesn't say what was chosen, but its ranks show it.
        warnings.append(
            f"No save or Perception rank is as high as {', '.join(pick.entry['name'] for pick in rules.open)} should "
            f"have made it by level {level}: each raises one of the player's choice, and either that choice is missing "
            f"or it doesn't follow the rules."
        )
    expected = {key: rank // 2 for key, rank in ranks.items()}

    for key, rank in expected.items():
        expected_scale = rank * 2
        if prof.get(key, 0) < expected_scale:
            warnings.append(
                f"'{key}' proficiency should be at least "
                f"{_PROFICIENCY_RANK_NAMES[rank]} (character's class and feats "
                f"grant this by level {level}), but it's lower on this character"
            )
    return warnings + _validate_spellcasting_ranks(character, class_slug)


#: Feats that give another class's or an archetype's spellcasting; the others
#: that train it do so for a single innate or focus spell.
_CASTING_FEAT = re.compile(r"(?:(?:basic|expert|master)-)?([a-z-]+?)-(?:dedication|spellcasting)")


def _validate_spellcasting_ranks(character: dict[str, Any], class_slug: str) -> list[str]:
    """Checks the spellcasting proficiency that the class, and the dedication
    and "Expert Wizard Spellcasting" kind of feat, give by the character's level.

    Which tradition a rank belongs to is what a class's spellcasting feature
    says (`casting.class_statement`). Where that leaves it open (a sorcerer's
    bloodline), it is the tradition recorded for the class's slots, or for a
    feat the character's best one. A tradition the record has no spells or rank
    in is not checked: it may only be that no spells were entered yet. Like the
    other ranks, this is a floor."""
    casters = [c for c in character.get("spellCasters") or [] if isinstance(c, dict) and not casting.is_innate(c)]
    slotted = [str(c.get("magicTradition") or "").lower() for c in casters]
    own = [t for t, c in zip(slotted, casters) if str(c.get("name") or "").lower() == class_slug] or slotted
    by_focus = {g["tradition"]: g["proficiency"] for g in casting.focus_groups(character)}
    recorded = {*slotted, *by_focus}
    recorded |= {t for t in casting.TRADITIONS if casting.tradition_rank(character, t)}
    needed: dict[str, tuple[int, str]] = {}

    def need(tradition: str | None, rank: int, source: str) -> None:
        if tradition in casting.TRADITIONS and tradition in recorded and rank > needed.get(tradition, (0, ""))[0]:
            needed[tradition] = (rank, source)

    conn = get_connection()
    try:
        held = passive_traits.recorded_entries(conn, character)
        ranks = {
            row["entry_id"]: row["rank"]
            for row in conn.execute("SELECT entry_id, rank FROM item_proficiency_grants WHERE key = 'spellcasting'")
        }
        starting = max([
            e["system"].get("spellcasting") or 0 for e in held.held.values()
            if e["pack"] == "classes" and e["slug"] == class_slug
        ], default=0)
        from_class = max([
            starting,
            *(ranks[i] for i, e in held.held.items() if i in ranks and e["pack"] == "class-features"),
            *(r for e, r in casting.conditional_ranks(held) if e["pack"] == "class-features"),
        ])
        tradition = casting.class_statement(conn, class_slug)[0]
        if not tradition and starting:
            tradition = own[0] if own else None
        elif not tradition and len(by_focus) == 1:
            (tradition,) = by_focus  # a monk's qi spells
        need(tradition, from_class, character.get("class") or "")
        for id_, entry in held.held.items():
            if id_ not in ranks or entry["pack"] != "feats" or not (match := _CASTING_FEAT.fullmatch(entry["slug"])):
                continue
            tradition = casting.class_statement(conn, match[1])[0]
            best = max(casting.TRADITIONS, key=lambda t: casting.tradition_rank(character, t))
            need(tradition or best, ranks[id_], entry["name"])
    finally:
        conn.close()
    found = []
    for tradition, (rank, source) in needed.items():
        have = max([
            casting.tradition_rank(character, tradition),
            by_focus.get(tradition, 0),
            *(c.get("proficiency") or 0 for t, c in zip(slotted, casters) if t == tradition),
        ])
        if have < rank * 2:
            found.append(
                f"{tradition} spellcasting proficiency should be at least {_PROFICIENCY_RANK_NAMES[rank]} by level "
                f"{character.get('level') or 1} ({source}), but it's {m.RANK_BY_VALUE.get(have, 'untrained')} on "
                f"this character"
            )
    return found


def _validate_dedication_exclusivity(character: dict[str, Any]) -> list[str]:
    """Level-ordered simulation of the archetype "one dedication feat at a
    time" rule (see `_committed_dedications_below_threshold`, which is the
    point-in-time check for `list_available_feats`/`check_prerequisite`). A
    finished build needs to know the rule was *never* violated at any point
    along the way -- e.g. two archetype feats both taken at the same level
    a dedication was gained can't retroactively justify that dedication.
    Feats without a recognized integer level (position 3 of the Pathbuilder
    tuple) are skipped rather than guessed into an order."""
    leveled = sorted(
        (r for r in _archetype_rows(character) if r["level"] is not None), key=lambda r: r["level"]
    )
    errors: list[str] = []
    member_counts: dict[str, int] = {}  # by dedication, in the order taken
    for row in leveled:
        name = row["feat"]["name"]
        for joined in row["dedications"]:
            if joined in member_counts:
                member_counts[joined] += 1
        if "dedication" in row["feat"]["traits"] and name not in member_counts:
            unfulfilled = [d for d, count in member_counts.items() if count < 2]
            if unfulfilled:
                errors.append(
                    f"'{name}' (level {row['level']}) taken as a new archetype dedication while "
                    f"{' and '.join(unfulfilled)} still needed two "
                    "other feats from their own archetype first"
                )
            member_counts[name] = 0
    return errors


def _character_class_hp(character: dict[str, Any]) -> int | None:
    """The character's class's base HP-per-level (before Constitution),
    straight from `class_progression.hp` -- what a handful of feat
    prerequisites gate on directly (e.g. "class granting no more Hit
    Points per level than 8 + your Constitution modifier", a real
    prerequisite on several low-HP-class-exclusive feats). None if the
    character's class isn't recognized."""
    rows = _fetchall(
        "SELECT hp FROM class_progression WHERE class_slug = ?",
        (_real_slug("classes", character.get("class", "")),),
    )
    return rows[0]["hp"] if rows else None


def _character_slot_rank(character: dict[str, Any]) -> int | None:
    """Highest spell rank the character's class (or either of two, for a dual
    class) has slots for at their level, 0 for a class without spell slots,
    None for an unrecognized class."""
    best = 0
    for name in [character.get("class") or ""] + [n for n in [character.get("dualClass")] if n]:
        slug = _real_slug("classes", name)
        if not _fetchall("SELECT 1 FROM class_progression WHERE class_slug = ?", (slug,)):
            return None
        best = max([best, *spell_capacity.ranks(_class_spell_slots({**character, "class": name}))])
    return best


def _has_spellcasting_feat(feat_names: list[str]) -> bool:
    """Whether a taken feat trains spellcasting, as a multiclass caster's
    dedication does, or gives slots ("the basic spellcasting benefits"). The
    build may not have its spellcasting entry yet."""
    if not feat_names:
        return False
    return bool(_fetchall(
        "SELECT 1 FROM entries e WHERE +e.pack = 'feats' AND e.name COLLATE NOCASE IN "
        f"({','.join('?' for _ in feat_names)}) AND (e.name LIKE '%spellcasting%' "
        "OR e.description LIKE '%spellcasting benefits%' OR EXISTS (SELECT 1 FROM "
        "item_proficiency_grants g WHERE g.entry_id = e.id AND g.key = 'spellcasting')) LIMIT 1",
        tuple(feat_names),
    ))


def _traits_of(pack: str, names: Iterable[str]) -> list[list[str]]:
    """Trait lists of the named entries, by exact (case-insensitive) name."""
    names = sorted(set(names))
    if not names:
        return []
    rows = _fetchall(
        f"SELECT traits FROM entries WHERE +pack = ? AND name COLLATE NOCASE IN "
        f"({','.join('?' for _ in names)})",
        (pack, *names),
    )
    return [json.loads(r["traits"] or "[]") for r in rows]


# Every unarmed attack the deities pack lists as a favored weapon.
_UNARMED_FAVORED_WEAPONS = {"fist", "claw", "jaws", "fangs", "nails"}


def _character_deity(character: dict[str, Any]) -> dict[str, Any] | None:
    """What the rules data says about the character's recorded deity, or None
    when none is recorded or it isn't a deity this database has."""
    rows = _fetchall(
        "SELECT name, raw_json FROM entries WHERE pack = 'deities' AND name = ? COLLATE NOCASE",
        (character.get("deity") or "",),
    )
    if not rows:
        return None
    system = json.loads(rows[0]["raw_json"]).get("system") or {}
    sanctification = system.get("sanctification") or {}
    weapon_categories = set()
    for weapon in system.get("weapons") or []:
        found = _fetchall(
            "SELECT json_extract(raw_json, '$.system.category') AS category FROM entries "
            "WHERE pack = 'equipment' AND slug = ?",
            (weapon,),
        )
        # An unarmed attack isn't an item, so it has no entry to look up. None
        # is left in for a favored weapon that can't be placed either way.
        unarmed = "unarmed" if weapon in _UNARMED_FAVORED_WEAPONS else None
        weapon_categories.add(found[0]["category"] if found else unarmed)
    return {
        "name": rows[0]["name"],
        "category": system.get("category") or "deity",
        "font": system.get("font") or [],
        "sanctification": sanctification.get("what") or [],
        "must_sanctify": sanctification.get("modal") == "must",
        "weapon_categories": weapon_categories,
    }


def _character_sanctification(character: dict[str, Any], deity: dict[str, Any] | None) -> str | None:
    """'holy'/'unholy' where the build settles it, else None (which includes
    "neither": nothing in a character file records declining a choice).

    Two things settle it: a champion cause that itself carries the trait, and
    a cleric's or champion's deity whose sanctification is a "must" -- "if you
    'must be' holy or unholy, you gain the trait automatically" (the Deity
    class feature). A "can" is the player's choice."""
    names = [str(s) for s in character.get("specials") or []]
    names += [f[0] for f in character.get("feats") or [] if f and f[0]]
    if names:
        rows = _fetchall(
            "SELECT other_tags FROM entries WHERE pack = 'class-features' "
            "AND other_tags LIKE '%champion-cause%' AND name COLLATE NOCASE IN "
            f"({','.join('?' for _ in names)})",
            tuple(names),
        )
        for row in rows:
            for trait in ("holy", "unholy"):
                if trait in json.loads(row["other_tags"]):
                    return trait
    classes = {(character.get(k) or "").lower() for k in ("class", "dualClass")}
    if deity and deity["must_sanctify"] and classes & {"cleric", "champion"}:
        return deity["sanctification"][0]
    return None


def _has_versatile_heritage(character: dict[str, Any]) -> bool | None:
    """A versatile heritage is one belonging to no particular ancestry."""
    rows = _fetchall(
        "SELECT json_extract(raw_json, '$.system.ancestry') AS ancestry FROM entries "
        "WHERE pack = 'heritages' AND name = ? COLLATE NOCASE",
        (character.get("heritage") or "",),
    )
    return rows[0]["ancestry"] is None if rows else None


def _build_derived(character: dict[str, Any], leave_out: frozenset[str] = frozenset()) -> dict[str, Any]:
    """Facts about the character that `pf2e_math.check_single_prerequisite`
    needs but can't compute itself (it's deliberately DB-free) -- resolved
    here once and threaded through every prerequisite-checking call site
    instead of each one re-deriving the same facts inline. `leave_out` is as
    in `passive_traits.derive`."""
    deity = _character_deity(character)
    feat_names = [f[0].strip() for f in character.get("feats") or [] if f and f[0]]
    feat_names += [n for f in feat_names if (n := m.strip_trailing_parenthetical(f))]
    conn = get_connection()
    try:
        passive = passive_traits.derive(conn, character, leave_out)
        action_skills: dict[str, list[str]] = {}
        for row in conn.execute(
            "SELECT e.name, s.skill FROM skill_actions s JOIN entries e ON e.id = s.action_id "
            "WHERE e.slug IN ('recall-knowledge', 'decipher-writing')"
        ):
            action_skills.setdefault(row["name"].lower(), []).append(row["skill"])
    finally:
        conn.close()
    return {
        **passive,
        "action_skills": action_skills,
        "class_hp": _character_class_hp(character),
        "class_slot_rank": _character_slot_rank(character),
        "has_spellcasting_feat": _has_spellcasting_feat(feat_names),
        "known_spell_traits": {
            t for traits in _traits_of("spells", m.known_spell_names(character)) for t in traits
        },
        "deity": deity,
        "sanctification": _character_sanctification(character, deity),
        "versatile_heritage": _has_versatile_heritage(character),
        "feat_traits": _traits_of("feats", feat_names),
    }


def _fallback_ancestry_hp(character: dict[str, Any]) -> int:
    slug = _real_slug("ancestries", character.get("ancestry", ""))
    rows = _fetchall("SELECT hp FROM ancestry_boosts WHERE ancestry_slug = ?", (slug,))
    if not rows or rows[0]["hp"] is None:
        return 0
    conn = get_connection()
    try:
        return hit_points.ancestry(passive_traits.recorded_entries(conn, character), rows[0]["hp"])[0]
    finally:
        conn.close()


def _fallback_class_baseline(class_name: str) -> tuple[int, int | None]:
    """Returns (classhp, unarmored_rank) -- unarmored_rank already converted
    to this project's 0/2/4/6/8 convention, None if the class has no
    unarmored-defense entry at all (shouldn't happen for a real class, but
    matches this project's general "don't invent a default" stance)."""
    slug = _real_slug("classes", class_name)
    rows = _fetchall("SELECT hp, defenses FROM class_progression WHERE class_slug = ?", (slug,))
    if not rows:
        return 0, None
    classhp = rows[0]["hp"] or 0
    defenses = json.loads(rows[0]["defenses"] or "{}")
    unarmored = defenses.get("unarmored")
    return classhp, _foundry_rank_to_project(unarmored) if unarmored is not None else None


def _shield_ac(character: dict[str, Any], ac: int) -> dict[str, Any] | None:
    """What raising the character's shield makes of `ac`, or None without one.

    "When you have Raised a Shield, you gain its listed circumstance bonus to
    AC" (Raise a Shield, Player Core pg. 419, AoN Actions.aspx?ID=2316). Nothing
    in `ac` is a circumstance bonus, so the two simply add. The sheet's own
    shield lookup is used so the two can't name different shields."""
    from . import sheet  # sheet imports this module

    conn = get_connection()
    try:
        shield = sheet._shield_stats(character, sheet._Library(conn))
    finally:
        conn.close()
    if not shield:
        return None
    cover = shield["cover_ac_bonus"]
    return {
        "name": shield["display_name"],
        "ac_bonus": shield["ac_bonus"],
        "ac_raised": ac + shield["ac_bonus"],
        **({"ac_raised_taking_cover": ac + cover} if cover else {}),
    }


def _bulk(character: dict[str, Any], worn: worn_armor.Worn | None = None) -> dict[str, Any]:
    """Bulk carried and the character's limits; see `bulk.carried`."""
    from . import sheet  # sheet imports this module

    conn = get_connection()
    try:
        return bulk.carried(character, sheet._Library(conn), worn)
    finally:
        conn.close()


@_native.warns_of_schema_errors
def calculate_derived_stats(
    character: _native.CharacterInput,
    variant_rules: list[str] | None = None,
) -> dict[str, Any]:
    """Deterministic PF2e math: AC, saves, Perception, skill totals, HP,
    class DC, and spell DC/attack per casting tradition the character has
    trained. Never left to model arithmetic -- proficiency stacking
    (untrained = ability mod only, no level) is easy to get wrong.

    `skills` has the 16 core skills and `lores` each Lore the character has, by
    its name ("Sailing Lore"). `skill_attributes` is there when something lets a
    skill use a better attribute than its own (Officer's Medical Training): the
    `attribute` its total is made with and the `source`.

    `untrained_proficiency` is there when a feat gives a proficiency bonus in
    untrained skills (Untrained Improvisation, also by way of Clever Improviser;
    Eclectic Skill): its `source` and `value`. `skills` includes it already. It
    applies to any untrained Lore too, which `lores` doesn't list: add the
    Intelligence modifier. The skills are still untrained, for prerequisites and
    for actions that need training, unless the feat's own text allows those.
    With Proficiency without Level such a feat is in `not_counted` instead.

    Spell DC and attack use the attribute of the source the spells come from,
    not the class's key attribute, which for a magus or champion is a
    different one. `spellcasting_sources` lists every trained source -- each
    spellcasting entry, then focus spells -- with its own `ability`, `dc` and
    `attack`; use it when two sources share a tradition. `spellcasting` gives
    one per tradition: the first source with spell slots, else focus spells,
    else innate spells. All three values are None when the character is trained
    in a tradition but nothing recorded says which attribute it uses; record
    `ability` on the spellcasting entry to fix that.

    `class_dc` is the DC of the character's own class. `class_dcs` lists that
    one and those of the classes an archetype trains them in, each with its
    `class`, `ability`, `rank` (2 trained to 8 legendary) and `dc`. A class DC
    uses the key attribute of the class it belongs to; where that is a choice
    of two and the record doesn't say which, the higher is used and a `note`
    says so.

    `weapon_ranks` is the proficiency rank with each weapon carried (0 untrained,
    2 trained to 8 legendary), for its attack rolls. It can be higher than the
    `proficiencies` of its category: a cleric's deity's favored weapon, a
    gunslinger's firearms, an alchemist's bombs, the weapons of an ancestry's
    familiarity feat, the weapon with an ancestral echoing rune.
    `untrained_weapon_proficiency` is there when a feat or item gives a
    proficiency bonus with weapons the character is untrained with (Martial
    Experience, a Warrior's Training Ring): its `source` and the `value` to use
    in place of +0. The rank stays untrained.

    `strikes` has the Strikes with each weapon recorded and each unarmed attack
    the character has, as the sheet prints them. Each of `attacks` is a `name` (a
    weapon that can be thrown has a second one for that, and a combination weapon
    one for its melee usage: "Axe Musket - Melee"), the `attack` modifier before any multiple attack penalty, the
    `damage` ("2d12+7", "1d8 + 2 precision") and its `type`, the `rank` with that
    weapon, and in `attack_from` and `damage_from` what the two are made of.
    What features, feats, a heritage, worn items and the weapon itself always add
    is included: weapon specialization by the rank with that very weapon, a
    thief's Dexterity, a slinger's precision. `die_from` names what made the
    damage die larger. `not_counted` has what applies only at times (Rage, Sneak
    Attack, a critical hit): add it when it does, and tell the user about it. What
    an action adds to its own Strike, a stance and a spell aren't in either. A
    Pathbuilder export's `damageBonus` is all that is added to the dice, so the
    higher of that and what is worked out here is used, never both. An attack may
    have a `note`, such as that Powerful Fist takes away the penalty for a lethal
    one.

    Unarmed attacks come from the ancestry, heritage, feats, class features and
    worn items, and there is always the fist. One that takes a stance, a rage or
    another shape says so in its name: "Tiger Claw (in Tiger Stance)", "Jaws
    (while raging)". They have the runes of handwraps of mighty blows that are
    `invested`. One recorded as a weapon is used as it is recorded, and not
    listed twice. Where an attack depends on a choice that isn't recorded (an
    animal instinct's animal), `not_counted` says where to put it.

    `armor_rank` is the proficiency rank `ac` is made with: with the worn armor,
    or in unarmored defense. It is above the `proficiencies` of the armor's
    category for armor that a feat trains by name (Armiger's Protection).

    `armor` is what else `ac` is made with: the armor's or clothing's `name`
    (None without either), its `item_bonus` before runes, and the lowest
    `dex_cap`. A heritage or feat that makes armor of the character's body
    (Titan Nagaji, Hardshell Surki, Reinforced Chassis) is counted without being
    recorded, and `granted_by` names it. Item bonuses that apply while unarmored
    (Scaly Hide) are in `item_bonus` too, and `unarmored_bonus_from` names the
    feat; they add to a potency rune on explorer's clothing or to Bands of
    Force. `adjusted_by` names what changed the armor's statistics: an Armored
    Skirt or Plated Duster over it, an inventor's Heavy Construction. The armor's
    category, and so `armor_rank`, can be another then. `runes_note` says where
    to record runes etched on armor that isn't recorded, and `conflicts` what
    other armor marked worn was left out because the character can't wear any, or
    which of two things that change armor: tell the user about either.

    AC uses the character's worn armor (Pathbuilder's `armor` list) if
    present, else the unarmored baseline, and includes the armor's potency
    rune if any. `ac` never includes a shield: whether one is raised changes
    turn to turn. `shield` reports it separately for the first shield in the
    character's gear -- its name, `ac_bonus` and `ac_raised`, the AC while it
    is raised, plus `ac_raised_taking_cover` for a tower or fortress shield --
    and is None if no shield is recorded. All three saves include the armor's
    resilient rune's item bonus, if any. A specific magic armor's own runes
    (Dragonplate's +2 greater resilient) count without being recorded, and a
    higher rune recorded on it counts instead.

    `initiative` is for rolling Perception, as is usual; it differs from
    `perception` by what applies to initiative alone (Incredible Initiative).

    AC, saves, Perception, initiative and skills also include every bonus and
    penalty the character always has from worn items (Bands of Force, Armbands
    of Athleticism, a Mask of the Mantis), feats, heritages, backgrounds and
    features (Peerless Form, Superior Sight). An item with the invested trait
    has to be marked invested, and armor worn. Bonuses of one type don't stack:
    only the highest counts. `statistic_bonuses` explains them: `counted` lists,
    per statistic, the `source`, `type` and `value` of each that is in the total
    besides the armor and its runes, and `not_counted` what applies only on
    some condition, such as Boots of Bounding's bonus to High Jump, or while an
    item is held. Tell the user about those that matter to what they ask. It
    also has items that raise a skill of someone's choice (Essence Charm) which
    isn't recorded: ask, and put the skill in the gear item's `parameter`. A
    Helm of Zeal's follows from the deity, and a Crown of Witchcraft's from the
    patron. An
    item bonus that the record states itself, in a Pathbuilder export's `mods`
    or in `skillItemBonuses` as a `{skill: value}` map, is used if it is higher
    than what the listed items give, and never added to it.

    `speeds` has the character's land Speed and any climb, swim, fly or burrow
    Speed, in feet: the `total`, the `base` it starts from, and what that is
    `from`. The bonuses and penalties in each are in `statistic_bonuses` too,
    under `speed` for land and `swim-speed` and so on, worn armor's Speed
    penalty among them, less 5 feet if Strength meets the armor's. They are the
    Speeds of a character at rest: what a rage, panache, a stance, an activation
    or another shape gives is in `not_counted`, and so is a held shield's
    penalty. Where a Pathbuilder export states a higher Speed than its own
    feats, items and armor give, the stated one is used, never both.

    `bulk` is everything in the character's gear, coins included: `bulk` whole
    Bulk and `light` light items left over, against `encumbered_above` (5 +
    Strength) and `maximum` (10 + Strength), both already raised by
    `limit_bonuses` (Hefty Hauler, a Lifting Belt). The clumsy 1 and 10-foot
    Speed penalty of being `encumbered` are not applied to the numbers here.
    Armor not marked worn counts 1 Bulk more, a container is taken to be worn
    unless it is inside another, and an item counts as being in one only if its
    `container` says so. `containers` lists what each holds, and `not_counted`
    the items whose Bulk isn't known. Temporary changes to the limits (rage,
    Ant Haul, a mutagen) are left out.

    `archetype_feats` counts the character's feats per archetype, one item per
    dedication taken: `dedication`, the `level` it was taken at, the `feats`
    that belong to its archetype (by the archetype's additional feats list, or
    by prerequisites leading back to the dedication), and two totals.
    `other_feats` leaves the dedication out, as "two other feats from this
    archetype" does. `class_feats` includes it and leaves skill feats out, as
    "3 additional Hit Points for each fighter archetype class feat you have"
    (Fighter Resiliency) does. `hp` includes those Hit Points.

    `hp_bonuses` explains what `hp` holds besides the ancestry, class and
    Constitution. `counted` lists each source with its `hit_points`: feats
    however they were gained (Toughness, Fighter Resiliency, a feat that a
    background gives), and worn items (Belt of Good Health). `not_counted`
    says what may change the total but isn't in it, because the record doesn't
    settle it: a bonus that needs a condition, or a feat such as General
    Training whose chosen feat isn't recorded. Tell the user about those. For
    a Pathbuilder export, which states a bonus of its own, the larger of the
    stated and the derived bonus is used, never both.

    HP's `attributes.ancestryhp`/`attributes.classhp` and AC's
    `proficiencies.unarmored` fall back to a lookup against this project's
    own ingested `ancestry_boosts`/`class_progression` data (via the
    character's `ancestry`/`class` fields) when the caller doesn't supply
    them explicitly -- previously a caller-side omission here silently
    produced a plausible-looking-but-wrong result (confirmed live: HP
    understated by ~90 points, AC by 12, for a real level-10 character
    built without these three fields) rather than an error, since Python's
    dict.get default masked the difference between "explicitly 0" and
    "never set." The explicit-value case is preserved -- these fallbacks
    only apply when the key is genuinely absent, not when it's present and
    zero (e.g. a real Wizard's `classhp` isn't 0, but nothing in this
    system produces a *correct* 0 for these three fields either, so
    treating "key absent" as the signal to fall back is safe in practice).

    `variant_rules` says which variants are on, instead of those a native
    document records in `build.variantRules`, which are used when it is left
    out; with neither, nothing here changes. Two affect these numbers:

    - `'proficiency-without-level'` (GM Core p.85): every proficiency bonus is
      +2/+4/+6/+8 by rank with no level added, and -2 untrained. A DC printed
      in an item's or creature's own text is not adjusted; the rule is to
      subtract that item's or creature's level.
    - `'stamina'` (Gamemastery Guide p.200): `hp` holds only half the class's
      Hit Points per level and no Constitution, and `stamina` is added, with
      `stamina_points` (the other half plus Constitution, per level) and
      `resolve_points` (the key attribute modifier).

    When a variant is on, `variant_rules` in the result lists those `applied`
    to these numbers and those `not_applied` because this server has no
    support for them (Automatic Bonus Progression, say), whose effects have to
    be worked out by hand.
    """
    character = variants.activate(_native.as_legacy(character), variant_rules)
    active = variants.active(character)
    level = character.get("level", 1)
    prof_level = m.proficiency_level(character)
    abilities = m.default_character_abilities(character)
    prof = character.get("proficiencies", {})
    attrs = character.get("attributes", {})

    if "ancestryhp" not in attrs or "classhp" not in attrs or "unarmored" not in prof:
        fallback_classhp, fallback_unarmored = _fallback_class_baseline(character.get("class", ""))
        if "ancestryhp" not in attrs or "classhp" not in attrs:
            attrs = {
                **attrs,
                "ancestryhp": attrs.get("ancestryhp", _fallback_ancestry_hp(character)),
                "classhp": attrs.get("classhp", fallback_classhp),
            }
        if "unarmored" not in prof and fallback_unarmored is not None:
            prof = {**prof, "unarmored": fallback_unarmored}

    conn = get_connection()
    try:
        held = passive_traits.recorded_entries(conn, character)
        worn = worn_armor.find(conn, character, held)
        bonuses = statistic_bonuses.derive(conn, character, held)
        movement = speeds.derive(conn, character, held)
        dcs = class_dcs.derive(conn, character, held)
        with_weapons = weapon_ranks.derive(conn, character, held).carried
        attacks = strikes.derive(
            conn, character, held, abilities=abilities, prof_level=prof_level, proficiencies=prof, ranks=with_weapons,
            untrained=bonuses.untrained_weapons.value if bonuses.untrained_weapons else 0,
        )
        rules = rank_rules.RankRules(held, character.get("feats") or [])
    finally:
        conn.close()
    stated = {
        name if name in statistic_bonuses.STATISTICS else statistic_bonuses.lore(name): value
        for name, value in m.stated_item_bonuses(character).items()
    }
    counted: dict[str, list[dict[str, Any]]] = {}

    def bonus_to(statistic: str, item: int = 0) -> int:
        """Everything but proficiency and the attribute; `item` is the armor's
        or rune's own item bonus, which another item's doesn't add to."""
        applies = (statistic,)
        if statistic == "initiative":
            # It is a Perception check, so what applies to one applies to it.
            applies = (statistic, "perception")
        elif statistic.endswith("-lore"):
            applies = (statistic, statistic_bonuses.LORE)
        total, sources = bonuses.settle(*applies, item=item, stated=max(stated.get(s, 0) for s in applies))
        if sources:
            counted[statistic] = [{"source": b.source, "type": b.type, "value": b.value} for b in sources]
        return total

    # Of armor that isn't in the rules data there is nothing to count.
    armor = worn if worn and worn.slug else None
    resilient = armor.resilient if armor else 0

    saves = {
        save: m.total_bonus(abilities[key], prof.get(save, 0), prof_level) + bonus_to(save, resilient)
        for save, key in (("fortitude", "con"), ("reflex", "dex"), ("will", "wis"))
    }
    base_perception = m.total_bonus(abilities["wis"], prof.get("perception", 0), prof_level)
    perception = base_perception + bonus_to("perception")
    initiative = base_perception + bonus_to("initiative")

    armor_bonus = armor.system.get("acBonus") or 0 if armor else 0
    dex_caps = [cap for cap in (armor and armor.system.get("dexCap"), bonuses.dex_cap) if cap is not None]
    armor_rank = rules.with_armor(armor.slug, armor.system, prof) if armor else prof.get("unarmored", 0)
    ac = m.armor_ac(
        abilities["dex"],
        armor_rank,
        prof_level,
        bonus_to("ac", armor_bonus + armor.potency if armor else 0),
        min(dex_caps, default=None),
    )

    skill_keys = [
        "acrobatics",
        "arcana",
        "athletics",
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
    ]
    key_ability_by_skill = {
        "acrobatics": "dex",
        "arcana": "int",
        "athletics": "str",
        "crafting": "int",
        "deception": "cha",
        "diplomacy": "cha",
        "intimidation": "cha",
        "medicine": "wis",
        "nature": "wis",
        "occultism": "int",
        "performance": "cha",
        "religion": "wis",
        "society": "int",
        "stealth": "dex",
        "survival": "wis",
        "thievery": "dex",
    }
    skill_attributes: dict[str, dict[str, str]] = {}

    def skill_total(statistic: str, name: str, own: str, rank: int) -> int:
        """A skill's or Lore's total, with its `own` attribute or a better one
        that something lets the character use instead."""
        used, source = own, ""
        for other, giver in bonuses.attributes.get(statistic, []):
            if m.ability_mod(abilities[other]) > m.ability_mod(abilities[used]):
                used, source = other, giver
        if source:
            skill_attributes[name] = {"attribute": used, "source": source}
        untrained = bonuses.untrained.value if bonuses.untrained else 0
        return m.total_bonus(abilities[used], rank, prof_level, untrained) + bonus_to(statistic)

    skills = {s: skill_total(s, s, key_ability_by_skill[s], prof.get(s, 0)) for s in skill_keys}
    lores: dict[str, int] = {}
    for row in character.get("lores") or []:
        if isinstance(row, (list, tuple)) and row and row[0]:
            name = m.lore_label(row[0])
            total = skill_total(statistic_bonuses.lore(name), name, "int", int(row[1] or 0) if len(row) > 1 else 0)
            lores[name] = max(total, lores.get(name, total))

    key_ability = character.get("keyability", "str")

    hp_per_level = attrs.get("classhp", 0) + m.ability_mod(abilities["con"])
    stamina = None
    if variants.STAMINA in active:
        hp_per_level, stamina_per_level = variants.split_class_hp(attrs.get("classhp", 0))
        stamina = {
            "stamina_points": level * (stamina_per_level + m.ability_mod(abilities["con"])),
            "resolve_points": max(m.ability_mod(abilities.get(key_ability, 10)), 0),
        }
    # Bonus Hit Points stay Hit Points under Stamina: Toughness and the like
    # say "maximum Hit Points", and only the class's are replaced.
    conn = get_connection()
    try:
        bonus_hp, bonus_sources = hit_points.bonus(conn, character)
    finally:
        conn.close()
    hp = attrs.get("ancestryhp", 0) + level * hp_per_level + bonus_hp

    sources = casting.statistics(character)
    statistic_variants = {
        "applied": [v for v in variants.STATISTIC_VARIANTS if v in active],
        "not_applied": sorted(active.difference(variants.STATISTIC_VARIANTS, variants.BUILD_VARIANTS)),
    }

    return {
        "ac": ac,
        "shield": _shield_ac(character, ac),
        "bulk": _bulk(worn_armor.settled(character, worn), worn),
        "saves": saves,
        "perception": perception,
        "initiative": initiative,
        "skills": skills,
        "lores": lores,
        **({"skill_attributes": skill_attributes} if skill_attributes else {}),
        **(
            {"untrained_proficiency": {"source": bonuses.untrained.source, "value": bonuses.untrained.value}}
            if bonuses.untrained else {}
        ),
        "class_dc": dcs[0]["dc"],
        "class_dcs": dcs,
        "weapon_ranks": with_weapons,
        **(
            {"untrained_weapon_proficiency": {"source": instead.source, "value": instead.value}}
            if (instead := bonuses.untrained_weapons) else {}
        ),
        "strikes": attacks.report(),
        "armor_rank": armor_rank,
        "armor": {
            "name": armor.name if armor else None,
            "granted_by": armor.granted_by or None if armor else None,
            **({"adjusted_by": armor.adjusted_by} if armor and armor.adjusted_by else {}),
            "item_bonus": max(armor_bonus, bonuses.scales.value if bonuses.scales else 0),
            "dex_cap": min(dex_caps, default=None),
            **({"unarmored_bonus_from": bonuses.scales.source} if bonuses.scales else {}),
            "conflicts": armor.conflicts if armor else [],
            **({"runes_note": note} if armor and (note := armor.where_runes_go) else {}),
        },
        "hp": hp,
        "hp_bonuses": {key: bonus_sources[key] for key in ("counted", "not_counted")},
        "speeds": movement.report(),
        "statistic_bonuses": {
            "counted": {**counted, **movement.counted()},
            "not_counted": [*bonuses.not_counted, *movement.not_counted],
        },
        "spellcasting": casting.by_tradition(character, sources),
        "spellcasting_sources": sources,
        "archetype_feats": _archetype_feats(character),
        **({"stamina": stamina} if stamina else {}),
        **({"variant_rules": statistic_variants} if any(statistic_variants.values()) else {}),
    }


# Standard full-caster spell rank progression (Player Core): the highest
# spell rank a prepared/spontaneous full caster (Wizard, Cleric, Druid,
# Bard, Sorcerer, Oracle, Witch, etc.) can access at a given level.
# Deliberately not used for classes with a delayed/hybrid progression
# (Magus, Summoner) -- see list_available_spells' docstring.
def _max_spell_rank(level: int) -> int:
    return min((level + 1) // 2, 10)


def _class_spell_slots(character: dict[str, Any], level: int | None = None) -> dict[str, Any] | None:
    """The character class's real per-level spell slot table row (see
    `class_spell_slots`, sourced from the "Spells per Day" table on each
    caster class's own page in foundryvtt/pf2e's "Classes" journal --
    genuine per-class data, not the `ceil(level/2)` full-caster heuristic
    `_max_spell_rank` falls back to). `{"cantrips": count, "1": slots, ...}`
    -- a numbered rank key is present only if the class actually has slots
    of that rank at this level. None if the character's class isn't in the
    table at all (not a caster class, or a caster archetype/dedication where
    `character.class` itself isn't the caster identity -- e.g. a Fighter with
    Wizard Dedication, whose slots `spell_capacity.archetype_slots` gives).
    A class archetype such as Battle Creed changes the row. `level` is the
    character's own unless given."""
    conn = get_connection()
    try:
        return spell_capacity.character_slots(
            conn, character, _real_slug("classes", character.get("class") or ""), level
        )
    finally:
        conn.close()


def _item_spell_slots(character: dict[str, Any]) -> dict[str, dict[str, int]]:
    """`{item: {"1": n, ...}}` of the items in use that give spell slots."""
    conn = get_connection()
    try:
        items = spell_capacity.item_slots(conn, character)
    finally:
        conn.close()
    return {
        item.name: {"cantrips" if rank == 0 else str(rank): n for rank, n in item.ranks.items()}
        for item in items if item.in_use
    }


def _archetype_spell_slots(character: dict[str, Any]) -> dict[str, dict[str, int]]:
    """`spell_capacity.archetype_slots` on a connection of its own."""
    conn = get_connection()
    try:
        return spell_capacity.archetype_slots(conn, character)
    finally:
        conn.close()


_HEIGHTEN_INTERVAL_RE = re.compile(r"Heightened \(\+(\d+)\)")
_HEIGHTEN_FIXED_RE = re.compile(r"Heightened \((\d+)(?:st|nd|rd|th)\)")


def _heightening(system: dict[str, Any], description: str, base_rank: int) -> dict[str, Any] | None:
    """How a spell heightens, as `{"type": "interval", "interval": n}` or
    `{"type": "fixed", "ranks": [...]}`, or None if it gains nothing from
    being cast in a higher slot.

    Read from `system.heightening` where it exists and from the description's
    "Heightened (+2)" / "Heightened (5th)" lines otherwise, because the
    structured field is only present where Foundry needs it to automate
    damage: **528 spells state their heightening in prose alone**, against
    597 carrying the structured field. Using one source would miss almost
    half of them, and the half it missed would be exactly the spells whose
    heightening changes duration, targets or conditions rather than dice --
    which is most of what makes heightening a low-rank spell worthwhile.
    """
    structured = system.get("heightening") or {}
    kind = structured.get("type")
    if kind == "interval" and structured.get("interval"):
        return {"type": "interval", "interval": int(structured["interval"])}
    if kind == "fixed" and structured.get("levels"):
        ranks = sorted(int(r) for r in structured["levels"])
        if ranks:
            return {"type": "fixed", "ranks": ranks}

    interval = _HEIGHTEN_INTERVAL_RE.search(description or "")
    if interval:
        return {"type": "interval", "interval": int(interval.group(1))}
    fixed = sorted({int(m) for m in _HEIGHTEN_FIXED_RE.findall(description or "") if int(m) > base_rank})
    if fixed:
        return {"type": "fixed", "ranks": fixed}
    return None


def _useful_ranks(base_rank: int, heightening: dict[str, Any] | None, cap: int) -> list[int]:
    """Every rank up to `cap` at which casting this spell gains something over
    casting it at the rank below.

    A spell can always be cast from a higher slot -- and doing so does raise
    its rank for counteracting and for effects that care about spell rank --
    but its *effects* only improve at its own heightening steps. Putting a
    "Heightened (+2)" spell in a slot one rank up buys nothing but a
    counteract level, which is why this returns the steps rather than the
    whole range: it answers "which slots is this spell worth preparing in".
    """
    if base_rank > cap:
        return []
    if not heightening:
        return [base_rank]
    if heightening["type"] == "interval":
        step = max(1, heightening["interval"])
        return list(range(base_rank, cap + 1, step))
    return [base_rank] + [r for r in heightening["ranks"] if base_rank < r <= cap]


@_native.warns_of_schema_errors
def list_available_spells(
    character: _native.CharacterInput,
    tradition: Literal["arcane", "divine", "occult", "primal"],
    max_rank: int | None = None,
    include_legacy: bool = False,
    slot_rank: int | None = None,
    traits: list[str] | None = None,
) -> dict[str, Any]:
    """Spells of the given tradition at or below the highest rank the
    character can currently access, plus (new) the character's actual spell
    slot counts by rank for their level, when their class has one.

    Rank cap resolution, in order: an explicitly-passed `max_rank` always
    wins; otherwise the character class's own real slot table (see
    `_class_spell_slots`) if it has one -- this replaces the standard
    full-caster `ceil(level/2)` heuristic with the class's actual
    progression; otherwise the slots its archetype feats give. If none of
    those applies (a class that isn't a caster, with no more than a
    dedication), falls back to the `ceil(level/2)` heuristic, since a caller
    may still be probing a combination this project can't resolve on its own.
    A caster class with a second tradition from an archetype gets the class's
    cap: pass the archetype's highest rank as `max_rank` for its spells.

    `spell_slots` in the result is the real per-rank slot table when the
    class has one, as the character's class archetype leaves it (a flexible
    spellcaster has two of each rank), else `None`. Slots a character has
    besides those of the table (a wizard's curriculum, a cleric's divine font)
    aren't in it.
    `apparition_slots` is an animist's second set, for apparition spells.
    `archetype_spell_slots` holds the slots from each spellcasting archetype,
    by dedication, going by the basic, expert, master and breadth feats taken;
    a dedication alone gives only cantrips and isn't listed. `item_spell_slots`
    has those of the items the character uses, by item: an invested Ring of
    Wizardry (for arcane spells only) or an Endless Grimoire. All of these are
    capacity: `validate_build` compares the spells recorded with it.

    The list is the tradition's, but for an elementalist, whose class spells are
    from the elemental list instead: `spell_list` then says "elemental". Pass
    their own tradition, which stays what it was. The list depends on the
    elemental philosophy. While that isn't recorded, a spell that only some have
    comes with `philosophies`, those that have it. A wizard or magus prepares only what is in
    their spellbook, and a witch what their familiar knows: see `spellbook` in a
    character document's spellcasting entries.

    Cantrips are stored in the source data with `level: 1` (they
    auto-heighten to half the caster's level) rather than rank 0, so they'd
    otherwise be indistinguishable from true 1st-rank slotted spells --
    each result is tagged `is_cantrip` to keep that mechanical distinction
    visible (cantrips are at-will, leveled spells consume slots).

    **Heightening.** A high-rank slot is often best filled with a heightened
    lower-rank spell, so every result carries:

    * `heightening` -- `{"type": "interval", "interval": n}` for a
      "Heightened (+n)" spell, `{"type": "fixed", "ranks": [...]}` for one
      with named steps, or `null` if the spell gains nothing from a bigger
      slot.
    * `useful_ranks` -- the ranks up to the cap at which casting it actually
      improves. A spell can always be *cast* from a higher slot, and that
      does raise its rank for counteracting, but its effects only change at
      its own steps: a "Heightened (+2)" 3rd-rank spell is worth preparing at
      3rd, 5th, 7th, 9th and nowhere between. Empty for cantrips, which
      auto-heighten and never take a slot.

    Pass `slot_rank` to ask the question a caster actually asks -- *what is
    worth putting in this slot?* -- and the result is filtered to spells whose
    `useful_ranks` include that rank, each carrying `heightened_from` (its
    base rank, or null when it natively belongs there). That puts a 1st-rank
    Force Barrage heightened to 9th beside the natively-9th spells, which is
    the comparison the choice really is.

    Both fields read `system.heightening` where it exists and the
    description's "Heightened (...)" lines otherwise -- 528 spells state
    their heightening only in prose, against 597 with the structured field,
    and the prose-only ones are disproportionately the spells whose
    heightening changes duration, targets or conditions rather than damage
    dice. What neither source captures is whether a given step is *worth* a
    higher slot to this character; that is a judgement, and this tool
    deliberately reports the steps rather than ranking them.

    `focus_spells` has the focus spells, which no tradition lists: those that
    the character's recorded options give or let them choose, each with the
    names of those options in `given_by`. With Initiate Warden these are the
    warden spells of 1st rank, with Domain Initiate the initial spells of the
    deity's domains, with the `domain` of each and `variant` for one that the
    GM has to allow ("apocryphal") or that the Remaster replaced ("legacy"). Of
    several that one feat offers, the character has one.
    Left out when `slot_rank` is given, since they take no slot.

    `traits` keeps only spells with every trait given, matched as in
    `build_list_equipment`; `note` says when a trait is on no spell at all.
    Each spell comes with its `traits` and `rarity`.

    `include_legacy` (default False): excludes pre-Remaster
    spells unless set. See `_legacy_filter_sql`."""
    character = _native.as_legacy(character)
    class_slots = _class_spell_slots(character)
    archetype_slots = _archetype_spell_slots(character)
    if max_rank is not None:
        cap = max_rank
    elif class_slots is not None:
        cap = max(spell_capacity.ranks(class_slots), default=0)
    elif archetype_slots:
        cap = max(int(rank) for slots in archetype_slots.values() for rank in slots)
    else:
        cap = _max_spell_rank(character.get("level", 1))

    trait_sql, trait_params, note = _trait_filter(traits, "spells")
    rows = _fetchall(
        "SELECT id, name, slug, level, traits, rarity, description, raw_json FROM entries "
        "WHERE pack = 'spells' AND level <= ?" + licensing.legacy_filter_sql(include_legacy) + trait_sql,
        (cap, *trait_params),
    )
    elemental = _elemental_list(character, tradition)
    matches = []
    for r in rows:
        system = json.loads(r["raw_json"]).get("system", {})
        philosophies = elemental.with_it(r) if elemental else ()
        if not (philosophies if elemental else tradition in system.get("traits", {}).get("traditions", [])):
            continue
        spell_traits = json.loads(r["traits"] or "[]")
        is_cantrip = "cantrip" in spell_traits
        heightening = _heightening(system, r["description"] or "", r["level"])
        spell = {
            "id": r["id"],
            "name": r["name"],
            "slug": r["slug"],
            "rank": r["level"],
            "is_cantrip": is_cantrip,
            "heightening": heightening,
            # A cantrip auto-heightens to half the caster's level and never
            # occupies a slot, so "which slots is it worth preparing in" is
            # not a question that applies to it.
            "useful_ranks": ([] if is_cantrip else _useful_ranks(r["level"], heightening, cap)),
            "traits": spell_traits,
            "rarity": r["rarity"],
        }
        if elemental and philosophies != elemental.philosophies:
            spell["philosophies"] = list(philosophies)
        if slot_rank is not None:
            if is_cantrip or slot_rank not in spell["useful_ranks"]:
                continue
            spell["heightened_from"] = r["level"] if r["level"] < slot_rank else None
        matches.append(spell)
    matches.sort(key=lambda s: (s["rank"], not s["is_cantrip"], s["name"]))
    result: dict[str, Any] = {
        "max_rank": cap,
        "slot_rank": slot_rank,
        "spell_list": "elemental" if elemental else tradition,
        "spell_slots": {k: v for k, v in class_slots.items() if k.isdigit()} if class_slots else None,
        "apparition_slots": class_slots.get("apparition") if class_slots else None,
        "archetype_spell_slots": archetype_slots,
        "item_spell_slots": _item_spell_slots(character),
        "cantrips_known": class_slots.get("cantrips") if class_slots else None,
        "spells": matches,
    }
    if slot_rank is None:
        result["focus_spells"] = _focus_spells_open_to(
            character, licensing.legacy_filter_sql(include_legacy) + trait_sql, trait_params
        )
    if note:
        result["note"] = note
    return result


def _elemental_list(character: dict[str, Any], tradition: str) -> elemental_list.ElementalList | None:
    """The elemental list, if the character has it in place of the tradition's."""
    conn = get_connection()
    try:
        found = elemental_list.of(conn, character, passive_traits.recorded_entries(conn, character))
    finally:
        conn.close()
    return found if found and found.replaces(tradition) else None


def _focus_spells_open_to(character: dict[str, Any], where: str, params: Iterable[Any]) -> list[dict[str, Any]]:
    """The focus spells that recorded options give or offer, for
    `list_available_spells`."""
    conn = get_connection()
    try:
        givers = dict(access.CharacterGrants(conn, character).focus_spells())
        rows = conn.execute(
            f"SELECT id, name, slug, level, traits, rarity FROM entries WHERE pack = 'spells' "
            f"AND id IN ({','.join('?' for _ in givers)}){where}", (*givers, *params),
        ).fetchall()
        of_domain = {r["id"]: domains.describe_spell(conn, r) or {} for r in rows}
    finally:
        conn.close()
    found = [
        {
            "id": r["id"], "name": r["name"], "slug": r["slug"], "rank": r["level"],
            "is_cantrip": "cantrip" in (traits := json.loads(r["traits"] or "[]")),
            "traits": traits, "rarity": r["rarity"], "given_by": givers[r["id"]],
            **of_domain[r["id"]],
        }
        for r in rows
    ]
    return sorted(found, key=lambda s: (s["rank"], not s["is_cantrip"], s["name"]))


def _skills_granted_at(
    document: Any, character: dict[str, Any], level: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[str]]:
    """The skills granted at one level, the picks left open there, and the
    character's class archetypes. A character document is replayed to that
    level; any other record is read as it stands."""
    if _native.is_native(document) and 1 <= level <= 20:
        state = _native.as_legacy(document, level)
        derivation = state["_derivation"]
        return (
            [{"skill": g["label"], "rank": g["rank"], "source": g["source"]}
             for g in derivation["granted_skills"] if g["level"] == level],
            [{"source": o["source"], "granted_by": o["granted_by"][0], "kind": o["kind"],
              "options": o["options"], "reason": o["reason"]}
             for o in derivation["open_skill_picks"] if o["level"] == level],
            character_skill_grants(state)[1],
        )
    grants, archetypes = character_skill_grants({**character, "level": level})
    gained, open_picks = [], []
    for grant in grants:
        rank = grant.rank_at(level)
        if rank <= (grant.rank_at(level - 1) if level > 1 else 0):
            continue
        if grant.name:
            gained.append({
                "skill": grant.label(), "rank": _PROFICIENCY_RANK_NAMES[rank], "source": grant.source,
            })
        elif grant.level == level:
            open_picks.append({
                "source": grant.source, "granted_by": grant.granted_by[0], "kind": grant.kind,
                "options": list(grant.options) if grant.options else None,
                "reason": f"{grant.source} trains a {'Lore' if grant.kind == 'lore' else 'skill'} of your choice",
            })
    return gained, open_picks, archetypes


def _open_ranks_at(document: Any, character: dict[str, Any], level: int) -> list[dict[str, Any]]:
    """What the features and feats of one level leave to the player to raise and
    the record doesn't say. A character document is replayed to that level."""
    if _native.is_native(document) and 1 <= level <= 20:
        found = _native.as_legacy(document, level)["_derivation"]["open_rank_picks"]
    else:
        conn = get_connection()
        try:
            held = passive_traits.recorded_entries(conn, {**character, "level": level})
        finally:
            conn.close()
        rules = rank_rules.RankRules(held, character.get("feats") or [])
        found = [pick.report() for pick in rules.open] + weapon_ranks.open_groups(held, {})
        found += entry_choices.undecided(held, {})[1] + elemental_list.undecided(character, held)[1]
    return [pick for pick in found if pick["level"] == level]


def _open_feats_at(document: Any, character: dict[str, Any], level: int) -> list[dict[str, Any]]:
    """The feats of the player's choice that something gives at one level and
    the record doesn't have. A character document is replayed to that level."""
    if _native.is_native(document) and 1 <= level <= 20:
        found = _native.as_legacy(document, level)["_derivation"]["open_feat_picks"]
    else:
        conn = get_connection()
        try:
            held = passive_traits.recorded_entries(conn, {**character, "level": level})
            rules = rank_rules.RankRules(held, character.get("feats") or [])
            found = [pick.report() for pick in feat_picks.of_rows(held, rules, character, level)]
        finally:
            conn.close()
    return [pick for pick in found if pick["level"] == level]


def _intelligence_gain(document: Any, character: dict[str, Any], level: int) -> dict[str, Any]:
    """What the boosts of `level` do for Intelligence; see `get_level_up_choices`."""
    if _native.is_native(document) and 1 <= level <= 20:
        character = _native.as_legacy(document, level)
    by_level = ((character.get("abilities") or {}).get("breakdown") or {}).get("mapLevelledBoosts") or {}
    gains = _int_gain_levels(character, level)
    if gains is not None and by_level.get(str(level)):
        rises = level in gains
        return {"rises": rises, "trained_skills": int(rises), "languages": int(rises)}
    if gains is None:
        return {"rises": None, "if_boosted": None, "trained_skills": None, "languages": None}
    score = _level1_ability_score(character, "int")
    boosts = sum(
        isinstance(b, str) and b.lower() == "int"
        for at, listed in by_level.items() if 1 < int(at) < level for b in listed or []
    )
    for _ in range(boosts):
        score += 1 if score >= 18 else 2
    would = m.ability_mod(score + (1 if score >= 18 else 2)) > m.ability_mod(score)
    return {"rises": None, "if_boosted": would, "trained_skills": int(would), "languages": int(would)}


def _spell_slot_changes(character: dict[str, Any], level: int) -> dict[str, Any] | None:
    """What `level` does to the spell slots and cantrips of the character's
    class; see `get_level_up_choices`."""
    now = _class_spell_slots(character, level) if 1 <= level <= 20 else None
    if now is None:
        return None
    before = (_class_spell_slots(character, level - 1) if level > 1 else None) or {}

    def changed(now: dict[str, Any], before: dict[str, Any]) -> dict[str, dict[str, int]]:
        keys = sorted({k for k in {*now, *before} if k != "apparition"}, key=lambda k: (k == "cantrips", k.zfill(2)))
        change = {k: now.get(k, 0) - before.get(k, 0) for k in keys}
        return {
            "total": {k: now[k] for k in keys if k in now},
            "gained": {k: n for k, n in change.items() if n > 0},
            "lost": {k: -n for k, n in change.items() if n < 0},
        }

    found = changed(now, before)
    if now.get("apparition"):
        found["apparition"] = changed(now["apparition"], before.get("apparition") or {})
    return found


def _free_boosts_at(
    document: Any, character: dict[str, Any], level: int
) -> tuple[int, list[str], tuple[int, ...]]:
    """How many free boosts `level` gives, the attributes open to them, and the
    levels of the set they belong to."""
    if variants.GRADUAL_BOOSTS not in variants.active(character):
        return 4, list(_ABILITIES), (level,)
    if _native.is_native(document):
        character = _native.as_legacy(document, level)
    group = next(group for group in variants.GRADUAL_BOOST_SETS if level in group)
    recorded = _recorded_boosts(character)["milestones"]
    taken = {a for at in group if at < level for a in recorded.get(at, [])}
    return 1, [a for a in _ABILITIES if a not in taken], group


@_native.warns_of_schema_errors
def get_level_up_choices(
    character: _native.CharacterInput,
    target_level: int,
    variant_rules: list[str] | None = None,
) -> dict[str, Any]:
    """What unlocks at target_level for the character's class: which feat
    categories/skill increases become available (from the class's
    structured level-gate arrays) plus any automatically-granted class
    features (no choice required). Ability boosts are at 5/10/15/20 per core
    PF2e rules, not class-specific data, unless a variant moves them.

    `variant_rules` is a list of slugs for optional/variant rules this
    build is using -- see rules_list_variant_rules for the full catalog and
    rules_get_entry for each one's official text. Accepts either the rules
    database's own kebab-case slugs ('free-archetype', 'ancestry-paragon')
    or the native character schema's camelCase `build.variantRules` spelling
    ('freeArchetype', 'ancestryParagon') -- the character-builder skill
    instructs passing that field straight through, so both have to work; see
    `variants.normalize`. Variants a native document records there are used
    when this is left out, and a list passed here replaces them. Three change what this function reports:

    - `'ancestry-paragon'` (Gamemastery Guide p.194): 2 ancestry feats at level 1
      instead of 1, then one more at every odd level (3, 5, 7, 9, ...)
      instead of the class's normal 1/5/9/13/17 schedule. Reflected in
      `unlocks.ancestry_feat_count`.
    - `'free-archetype'` (GM Core p.84): one bonus archetype-only feat at
      every even level. Reflected in `unlocks.archetype_feat` -- when true,
      call build_list_available_feats(feat_category='archetype') for that
      slot specifically, in addition to whatever the normal class-feat slot
      allows this level.
    - `'gradual-ability-boosts'` (Gamemastery Guide p.182): one boost at each
      of levels 2-5, 7-10, 12-15 and 17-20 instead of four at 5, 10, 15 and
      20. Reflected in `unlocks.ability_boosts` and the two keys below. A
      Pathbuilder export with boosts at such levels uses it unless told
      otherwise.

    `'proficiency-without-level'` and `'stamina'` change
    build_calculate_derived_stats instead. `variant_rule_notes` says so, and
    names any variant with no support here.

    At `target_level` 1, `unlocks.additional_trained_skills` is how many
    skills of the player's choice the class trains: `total` is the class's
    number (`from_class`) plus the 1st-level Intelligence modifier
    (`from_intelligence`), as recorded on the character so far, so ask again
    if the 1st-level boosts change. The last two are null when a character
    above 1st level doesn't record its boosts. Skills from the background,
    and those the class names itself, are extra; so is `class_choice`, there
    when the class also trains one of a few named skills (a Fighter's
    Acrobatics or Athletics), which lists them.

    At a later level with boosts, `unlocks.ability_boost_count` is how many
    there are and `unlocks.ability_boost_options` the attributes they may go
    to, each to a different one: all six, less those already boosted in the
    same set under Gradual Attribute Boosts.

    `unlocks.intelligence_gain` is what those boosts do for Intelligence: a boost that raises its modifier also trains one more
    skill and teaches a language (Player Core p. 29). `rises` is true or
    false for boosts already recorded at `target_level`, and null while
    they aren't: `if_boosted` then says whether boosting Intelligence would
    raise the modifier. `trained_skills` and `languages` count what is due.

    `unlocks.skill_grants` lists the skills and Lores the heritage, class
    features and subclass options train or raise by themselves at this level
    (`skill`, `rank`, `source`): don't spend a pick or an increase on those.
    For a character document this includes the feats and Intelligence boosts
    its plan records there. `unlocks.open_skill_picks` lists the skills such a
    source leaves to the player, because it says so or because the character
    already has the one it trains. Record each as a `skillTraining` choice with the `granted_by` slug
    as its `grantedBy`. For a character document, picks its plan already
    records at `target_level` are left out.

    `unlocks.open_rank_picks` lists the class features and feats of this level
    that raise a rank the player chooses, such as the save of a monk's Path to
    Perfection or the weapon group of Fighter Weapon Mastery: `options` has what
    it can be (null for any weapon group) and `reason` how to record it, as an
    `other` choice with `pick` and a `parameter`. The benefit that a heritage or
    background has the player choose, such as a Warden Human's, is in this list
    at level 1. Recorded ones are left out here
    too; a Pathbuilder export has no record of them.

    `unlocks.open_feat_picks` lists the feats that a background, heritage,
    class feature or other feat gives at this level and leaves to the player,
    such as a versatile human's general feat or the impulse feat of a
    kineticist's Gate's Threshold: `count` of them, each of the `kind` said or
    one of `options` (slugs, null if there are too many to list), with `reason`
    for how to record it: an `other` choice with the feat as its `pick` and the
    `granted_by` slug as its `grantedBy`. These take no slot. Recorded ones are
    left out. A feat that goes with a skill chosen in the background is not
    here; it comes with that skill, which is under `open_skill_picks`.

    `unlocks.spell_slots` is null for a class without spell slots. Otherwise
    `total` has the class's slots of each rank and its `cantrips` at this level,
    `gained` how many of them are new, and `lost` those it no longer has, as a
    battle harbinger's lower ranks. An animist's second set is under
    `apparition`. Slots from a curriculum, a divine font or an archetype's feats
    are not in it.

    A class archetype such as Battle Creed counts here and in
    `auto_granted_features`, whether its class feature is recorded or only its
    dedication.
    """
    document = _native.resolve_input(character)
    character = variants.activate(_native.as_legacy(document), variant_rules)
    raw_variant_rules = character.get("variantRules") or []
    variant_rules = variants.active(character)
    row = _fetchall(
        "SELECT class_feat_levels, ancestry_feat_levels, general_feat_levels, "
        "skill_feat_levels, skill_increase_levels, granted_items, trained_skills "
        "FROM class_progression WHERE class_slug = ?",
        (_real_slug("classes", character.get("class", "")),),
    )
    if not row:
        return {"error": "Character has no recognized class set yet"}
    c = row[0]
    conn = get_connection()
    try:
        granted = class_archetypes.features(
            conn, class_archetypes.recorded(conn, character), json.loads(c["granted_items"])
        )
    finally:
        conn.close()

    notes = []
    known = {*variants.BUILD_VARIANTS, *variants.STATISTIC_VARIANTS, *variants.UNSUPPORTED}
    unrecognized = [v for v in raw_variant_rules if variants.normalize(v) not in known]
    if unrecognized:
        notes.append(
            f"Unrecognized variant_rules slug(s) {unrecognized!r} -- no effect on this "
            "result. Call rules_list_variant_rules for valid slugs (only "
            f"{variants.BUILD_VARIANTS} currently change computed unlocks)."
        )
    for rule in sorted(variant_rules & set(variants.STATISTIC_VARIANTS)):
        notes.append(
            f"{variants.label(rule)} variant active: it changes calculated statistics "
            "(build_calculate_derived_stats), not what a level unlocks."
        )
    for rule in sorted(variant_rules & set(variants.UNSUPPORTED)):
        notes.append(
            f"{variants.label(rule)} is not applied by any tool -- work out what it "
            "adds at this level by hand (rules_get_entry has the rule text)."
        )

    if "ancestry-paragon" in variant_rules:
        if target_level == 1:
            ancestry_feat_count = 2
        elif target_level >= 3 and target_level % 2 == 1:
            ancestry_feat_count = 1
        else:
            ancestry_feat_count = 0
        notes.append(
            "Ancestry Paragon variant active: 2 ancestry feats at level 1, then one "
            "more at every odd level, replacing the class's normal ancestry-feat "
            "schedule (Gamemastery Guide p.194)."
        )
    else:
        ancestry_feat_count = 1 if target_level in json.loads(c["ancestry_feat_levels"]) else 0

    archetype_feat = "free-archetype" in variant_rules and target_level >= 2 and target_level % 2 == 0
    if archetype_feat:
        notes.append(
            "Free Archetype variant active: bonus archetype-only feat this level, on "
            "top of any normal class-feat slot (GM Core p.84)."
        )

    gradual_boosts = variants.GRADUAL_BOOSTS in variant_rules
    result = {
        "level": target_level,
        "unlocks": {
            "class_feat": target_level in json.loads(c["class_feat_levels"]),
            "ancestry_feat": ancestry_feat_count > 0,
            "ancestry_feat_count": ancestry_feat_count,
            "archetype_feat": archetype_feat,
            "general_feat": target_level in json.loads(c["general_feat_levels"]),
            "skill_feat": target_level in json.loads(c["skill_feat_levels"]),
            "skill_increase": target_level in json.loads(c["skill_increase_levels"]),
            "ability_boosts": target_level > 1 and target_level in variants.boost_levels(variant_rules),
        },
        "auto_granted_features": [g for g in granted if g["level"] == target_level],
        "variant_rule_notes": notes,
    }
    gained, open_picks, archetypes = _skills_granted_at(document, character, target_level)
    result["unlocks"]["skill_grants"] = gained
    result["unlocks"]["open_skill_picks"] = open_picks
    result["unlocks"]["open_rank_picks"] = _open_ranks_at(document, character, target_level)
    result["unlocks"]["open_feat_picks"] = _open_feats_at(document, character, target_level)
    result["unlocks"]["spell_slots"] = _spell_slot_changes(character, target_level)
    if result["unlocks"]["ability_boosts"]:
        count, open_to, group = _free_boosts_at(document, character, target_level)
        result["unlocks"]["ability_boost_count"] = count
        result["unlocks"]["ability_boost_options"] = open_to
        if gradual_boosts:
            notes.append(
                "Gradual Attribute Boosts variant active: one boost at this level, to an attribute not boosted "
                f"at another level of its set, levels {group[0]} to {group[-1]} (Gamemastery Guide p.182)."
            )
        result["unlocks"]["intelligence_gain"] = _intelligence_gain(document, character, target_level)
    if target_level == 1:
        trained = class_skills.apply(
            _real_slug("classes", character.get("class", "")), json.loads(c["trained_skills"] or "{}"), archetypes
        )
        from_class = trained.get("additional") or 0
        from_intelligence = _level1_int_skill_bonus(character)
        result["unlocks"]["additional_trained_skills"] = {
            "from_class": from_class,
            "from_intelligence": from_intelligence,
            "total": None if from_intelligence is None else from_class + from_intelligence,
        }
        if trained.get("choice"):
            result["unlocks"]["additional_trained_skills"]["class_choice"] = [
                [o["value"] for o in choice["options"]] for choice in trained["choice"]
            ]
    return result


@_native.warns_of_schema_errors
def to_pathbuilder_export(character: _native.CharacterInput) -> dict[str, Any]:
    """Wrap the working character representation as a Pathbuilder-compatible
    export, in the {success, build} envelope real exports use.

    A character document is exported at its current level, exactly as
    `build_export_pathbuilder` does, `warnings` included; that tool also takes
    any other level. A
    Pathbuilder-shaped build only loses what isn't Pathbuilder's: underscore-
    prefixed keys and those this project adds, such as `ledger`."""
    from . import character_import  # which itself uses this module

    conn = get_connection()
    try:
        if _native.is_native(document := _native.read_input(character)):
            return character_import.to_pathbuilder(document, None, conn)
        return character_import.envelope(_native.as_legacy(document), conn)
    finally:
        conn.close()
