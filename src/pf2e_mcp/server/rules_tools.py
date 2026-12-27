"""Rules-lookup tools: structured SQL/FTS queries over the ingested PF2e
database, returning small precise records instead of dumping whole tables
or requiring the model to hold rules text in context."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from typing import Any

import httpx

from . import absorbed_feats, additional_feats, licensing, lookup, mechanics, pfs, trait_filter
from .db import get_connection
from .pf2e_math import referenced_names

_GLOSSARY_PACKS = ("conditions", "bestiary-ability-glossary-srd", "actions", "boons-and-curses")

_AON_ENDPOINT = "https://elasticsearch.aonprd.com/aon/_search"
_AON_SITE = "https://2e.aonprd.com"


def _fts_query(text: str) -> str:
    """Treat caller input as a literal phrase rather than FTS5 query syntax
    -- callers (an LLM, ultimately) shouldn't need to know that raw hyphens,
    colons, or asterisks are FTS5 operators. Quoting sidesteps syntax
    errors entirely; unicode61 tokenization still splits on hyphens inside
    the phrase, so "flat-footed" still matches adjacent "flat" "footed"
    tokens."""
    return '"' + text.replace('"', '""') + '"'


def _fts_any_order(text: str) -> str | None:
    """The query for all words of `text` in any order, what a search falls
    back to when nothing has the phrase. None if that is no different."""
    words = lookup.words(text)
    return " AND ".join(_fts_query(word) for word in words) if len(words) > 1 else None


#: With an any-order query: entries that have all of the words in their name
#: come first, the shortest name before the others.
_ANY_ORDER = "e.id NOT IN (SELECT entry_id FROM entries_fts WHERE entries_fts MATCH ?), length(e.name), f.rank"


def _row_summary(row, overrides: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    overrides = overrides if overrides is not None else pfs.load_overrides()
    return {
        "id": row["id"],
        "name": row["name"],
        "slug": row["slug"],
        "pack": row["pack"],
        "type": row["type"],
        "level": row["level"],
        "category": row["category"],
        "rarity": row["rarity"],
        "traits": json.loads(row["traits"]) if row["traits"] else [],
        # Best-effort, not authoritative -- see pfs.py module docstring.
        "pfs": pfs.pfs_status(row["name"], row["rarity"], overrides, row["access_text"]),
        # Best-effort, not authoritative -- see licensing.py module
        # docstring and NOTICE.md for what this is and isn't.
        "license": licensing.classify(row["pack"], row["raw_json"], row["is_remaster"]),
    }


# Some choices are a whole weapon or deity list. `rules_get_entry` returns
# those in full on request.
_MAX_CHOICE_OPTIONS = 100

_UNLISTED_CHOICE_REASONS = {
    "owned_items": "Chosen from items the character carries; `query` gives the item types and any condition.",
    "attacks": "Chosen from the character's own Strikes; `query` gives any condition.",
    "character_data": "Chosen from options the character already has; `query` names Foundry's list of them.",
    "character_query": "Which options qualify depends on the character; `query` is Foundry's filter for them.",
    "unresolved": "This server has no list of these options; `query` names Foundry's.",
}


def _choice_sets(conn: sqlite3.Connection, entry_id: str, all_options: bool) -> list[dict[str, Any]]:
    results = []
    # SELECT *, since `predicate` and `query` are absent from a database
    # ingested before they existed.
    for row in conn.execute("SELECT * FROM item_choice_sets WHERE entry_id = ?", (entry_id,)):
        cs = dict(row)
        options = json.loads(cs["choices"])
        result: dict[str, Any] = {"flag": cs["flag"], "options": options}
        if cs.get("predicate"):
            result["predicate"] = json.loads(cs["predicate"])
        if not options and cs.get("query"):
            result["not_listed"] = _UNLISTED_CHOICE_REASONS.get(cs["source"], "The options could not be listed.")
            result["query"] = json.loads(cs["query"])
        if len(options) > _MAX_CHOICE_OPTIONS and not all_options:
            result["options"] = options[:_MAX_CHOICE_OPTIONS]
            result["truncated"] = (
                f"First {_MAX_CHOICE_OPTIONS} of {len(options)} options; "
                "rules_get_entry with all_options=True returns every one."
            )
        results.append(result)
    return results


def _row_full(
    row, overrides: dict[str, dict[str, str]] | None = None, conn=None, all_options: bool = False
) -> dict[str, Any]:
    result = {
        **_row_summary(row, overrides),
        "description": row["description"],
        "source_book": row["source_book"],
        "is_remaster": bool(row["is_remaster"]) if row["is_remaster"] is not None else None,
        "other_tags": json.loads(row["other_tags"]) if row["other_tags"] else [],
        # Narrative gate (org membership, a specific background, a region),
        # distinct from mechanical `prerequisites` -- raw text, never
        # evaluated, since it's GM-adjudicated by nature. None if this
        # entry has no Access line.
        "access": row["access_text"],
    }
    if conn is not None:
        choices = _choice_sets(conn, row["id"], all_options)
        if choices:
            result["choices"] = choices
        if details := mechanics.describe(conn, row):
            result["mechanics"] = details
        if row["pack"] == "feats" and (absorbed := absorbed_feats.note(conn, row["name"])):
            result["adds_nothing"] = absorbed
    return result


def rules_data_version() -> dict[str, str]:
    """Report which foundryvtt/pf2e release the current rules database was built from."""
    conn = get_connection()
    try:
        rows = dict(conn.execute("SELECT key, value FROM meta"))
        return rows
    finally:
        conn.close()


def rules_search(
    query: str = "",
    pack: str | None = None,
    type: str | None = None,
    limit: int = 10,
    include_legacy: bool = False,
    category: str | None = None,
    traits: list[str] | None = None,
    min_level: int | None = None,
    max_level: int | None = None,
) -> list[dict[str, Any]]:
    """Search PF2e rules content by its text, its traits or both. Returns
    compact summaries (id/name/slug/pack/type/level/category/rarity/traits) -- call
    rules_get_entry with an id for the full description and raw data of a
    specific result.

    `query` is matched against names and descriptions, not traits. To find
    entries by trait, use `traits` and leave `query` out:

    - class feats with the stance trait: `type="feat", category="class",
      traits=["stance"]`
    - actions with the flourish trait: `type="action", traits=["flourish"]`
    - archetype feats of 16th level and up: `type="feat",
      traits=["archetype"], min_level=16`
    - martial weapons with grapple and finesse: `type="weapon",
      category="martial", traits=["grapple", "finesse"]`
      (`build_list_equipment` does the same with a price limit)

    An entry must have every trait given. Whole traits only, spelled as printed
    or as stored ("Two-Hand d12", "two-hand-d12"); one that has a value also
    matches without it ("deadly" finds "deadly-d8", "thrown" finds
    "thrown-10"). A rarity counts as a trait.

    Without `query` the results are in order of level, then name. With `traits`
    or without `query`, the list ends with a `{"note": ...}` item when `limit`
    left entries out, saying how many, or when nothing has a requested trait: a
    likely typo, not a sign that no such entry exists.

    `category` is, for a feat, ancestry/class/classfeature/general/skill
    (archetype feats are in class or skill, with the "archetype" trait), and
    for a weapon, simple/martial/advanced/unarmed.

    `query` is one phrase. Only if nothing has it as written are entries found
    that have all of its words in any order ("Minor Healing Potion" is "Healing
    Potion (Minor)" here), and the list then ends with a `{"note": ...}` item
    that says so. An entry named with just those words ("Greater Striking" is
    "Striking (Greater)") comes first either way. A `pack` that doesn't exist gives a note with those that do.

    `min_level` and `max_level` keep entries of at least and at most that
    level, a spell's being its rank. Either leaves out entries that have no
    level, such as conditions and actions.

    `include_legacy` (default False): excludes pre-Remaster
    content unless set -- but `is_remaster: false` does NOT mean "retired,"
    just "not (yet) reprinted for the Remaster" (about half of backgrounds
    and a good share of ancestries are not, yet are fully playable), so set this
    True whenever the user wants the full catalog. If that left out an entry
    named `query` (with or without a grade: "Dread" is also "Dread (Lesser)"),
    or everything `query` matches, the list ends with a `{"note": ...}` item
    naming what was left out. See `licensing.legacy_filter_sql`.

    Animal companion types (Wolf, Bear, ...) and creature stat blocks are not
    in this database: use `rules_search_aon`, with `type="Animal Companion"`
    for the former."""
    conn = get_connection()
    try:
        trait_sql, trait_params, note = trait_filter.build(conn, traits, pack)
        if note:
            return [{"note": note}]
        searching = bool(query.strip())
        source, params = "entries e WHERE 1", []
        if searching:
            source = "entries_fts f JOIN entries e ON e.id = f.entry_id WHERE entries_fts MATCH ?"
            params.append(_fts_query(query))
        for column, wanted in (("pack", pack), ("type", type), ("category", category)):
            if wanted:
                source += f" AND e.{column} = ?"
                params.append(wanted)
        for comparison, bound in ((">=", min_level), ("<=", max_level)):
            if bound is not None:
                source += f" AND e.level {comparison} ?"
                params.append(bound)
        source += trait_sql
        params += trait_params
        every_edition = source
        source += licensing.legacy_filter_sql(include_legacy, "e.is_remaster")
        # Exact (case-insensitive) name matches first -- bm25's length
        # normalization can otherwise rank a longer, tangentially-related
        # description above a short, literal name match, which is the
        # opposite of what a game-data lookup tool should do.
        order = "(LOWER(e.name) != LOWER(?)), f.rank" if searching else "e.level, e.name"
        order_params = [query] if searching else []

        def matches() -> list[sqlite3.Row]:
            return conn.execute(
                f"SELECT e.* FROM {source} ORDER BY {order} LIMIT ?", [*params, *order_params, limit]
            ).fetchall()

        rows = matches()
        any_order = None
        if not rows:
            if problem := lookup.unknown_pack(conn, pack):
                return [{"note": problem}]
            if searching and limit and (any_order := _fts_any_order(query)):
                if conn.execute(f"SELECT 1 FROM {every_edition} LIMIT 1", params).fetchone():
                    any_order = None  # something has the phrase, but is left out as legacy
                else:
                    params[0] = any_order
                    order, order_params = _ANY_ORDER, [f"name : ({any_order})"]
                    rows = matches()
        if searching and limit and not any_order and (not rows or rows[0]["name"].lower() != query.strip().lower()) and (
            words := _fts_any_order(query)
        ):
            # Texts say "greater striking" where the entry is "Striking
            # (Greater)": what has just these words for its name comes first.
            meant = conn.execute(
                f"SELECT e.* FROM {source} AND LENGTH(REPLACE(REPLACE(e.name, '(', ''), ')', '')) = LENGTH(?) "
                "ORDER BY f.rank LIMIT ?",
                [f"name : ({words})", *params[1:], query.strip(), limit],
            ).fetchall()
            ids = {row["id"] for row in meant}
            rows = [*meant, *(row for row in rows if row["id"] not in ids)][:limit]
        overrides = pfs.load_overrides()
        results = [_row_summary(r, overrides) for r in rows]
        if any_order and rows:
            results.append({"note": lookup.any_order_note(query)})
        if traits or not searching:
            total = conn.execute(f"SELECT COUNT(*) FROM {source}", params).fetchone()[0]
            if total > len(rows):
                results.append({"note": f"{len(rows)} of {total} matches shown; raise `limit` for the rest."})
        if searching and not include_legacy:
            legacy = [
                r["name"]
                for r in conn.execute(
                    f"SELECT e.name FROM {every_edition} AND e.is_remaster = 0 ORDER BY {order}",
                    [*params, *order_params],
                )
            ]
            asked = query.strip().lower()
            named = [
                n for n in legacy
                if asked in (n.lower(), n.lower().partition(" (")[0])
                or any_order and sorted(lookup.words(asked)) == sorted(lookup.words(n.lower()))
            ]
            if left_out := named or (legacy if not rows else []):
                results.append({"note": licensing.left_out_note(left_out)})
        return results
    finally:
        conn.close()


def rules_get_entry(
    id: str | None = None,
    name: str | None = None,
    slug: str | None = None,
    all_options: bool = False,
    pack: str | None = None,
) -> dict[str, Any] | None:
    """Fetch a single PF2e entry's full detail (description, traits, source,
    choices, mechanics) by id, exact name, or slug. Provide exactly one of the
    three.

    A name or slug can belong to several entries: "Shield Block" is a feat, a
    class feature and a creature ability. This returns what a player chooses
    (class, ancestry, heritage, background, feat, spell, class feature, item)
    before an action or condition, those before creature and familiar abilities,
    and a Remaster printing before a legacy one. `other_matches` always lists
    the id, name, pack and type of the others, best first, and is empty if there
    are none: check it before relying on a result. `pack` takes only an entry of
    that pack, with the same values as in `rules_search`:
    `name="Shield Block", pack="bestiary-ability-glossary-srd"` is the creature
    ability. A pack that doesn't exist returns `error`.

    `mechanics` is there for a class, ancestry, background, heritage, deity or
    hazard, whose description leaves most of it out. For a class:

    - `proficiencies`: the rank of every statistic by the level it is reached
      at, by name, e.g. Ranger `attacks.martial` `{"1": "trained", "5":
      "expert", "13": "master"}`. To compare the attack progression of two
      classes, compare these and `other_proficiencies`.
    - `other_proficiencies`: ranks with only some weapons, or in something the
      player chooses (a fighter's weapon group, a gunslinger's firearms, a
      monk's saves). They come on top, and `build_calculate_derived_stats`
      doesn't know them.
    - `subclass_proficiencies`: each subclass option that changes ranks, with
      the statistics it changes in full. `proficiencies` is what every member
      of the class has, so a cleric's leaves out what every doctrine gives.
    - `class_features` by level, the levels that give feats and skill
      increases, `hp` per level, `key_ability` options (none for a psychic,
      whose subconscious mind sets it; a rogue's racket can add one), and
      `trained_skills` as in `build_list_classes`.
    - `spellcasting`: `spell_slots` by spell rank, then by character level.
      Slots a subclass or feature adds (a wizard's curriculum, a divine font)
      aren't counted. `tradition` or `ability` is null where a subclass sets it.

    An ancestry has its Hit Points, size, Speed, vision, boosts, languages
    (`additional_languages.count` is before the Intelligence modifier) and
    features, a background its boosts, trained skills and feats. A boost is
    an attribute, "free" for any, or a list to choose from. A heritage has its
    ancestry, or `versatile` true for one open to any.

    A deity (or pantheon) has its `category`, `divine_attribute`, `divine_font`,
    `divine_skill`, `favored_weapon`, `sanctification` (`required` is false where
    the deity only allows it, and it is null where none is given), the
    `cleric_spells` it adds, by rank, and `domains` and `alternate_domains`, each with its
    `initial_spell` and `advanced_spell`, and under `apocryphal` one that the GM
    may allow in place of either. A domain's spell has its `domain`. To find who
    grants a domain, query `deity_domains` with `rules_sql`.

    A hazard has its `stealth` modifier and the DC to notice it, how to
    `disable` it, its `actions` and `strikes`, and the `routine` of a `complex`
    one. `ac`, `saves`, `hardness` and `hp` are there only for a hazard that has
    Hit Points, and of the saves only those it has.

    `choices`, when present, lists every choice the entry asks for, one item
    each with its `options`. A `predicate`, on a choice or on one option,
    is a condition on the character that is **not** evaluated here: check it
    yourself before offering the option. It is in Foundry's notation, e.g.
    `skill:arcana:rank:0` for "untrained in Arcana" (ranks run 0-4) or
    `{"gte": ["self:level", 4]}` for "4th level or higher". When the options
    can't be listed without the character, `options` is empty and
    `not_listed` says why. Lists over 100 are cut short, with a `truncated`
    note, unless `all_options` is set.

    `adds_nothing`, on a few legacy feats, says that the whole benefit is
    now part of the feat's own prerequisite, so taking it gains nothing.

    `is_remaster` is a publication-line flag: false does not mean retired,
    true does not mean ORC-licensed (`license.regime` says which applies),
    and neither value predicts whether Pathbuilder offers the option
    (nothing in this data does -- check Pathbuilder itself)."""
    if not any([id, name, slug]):
        raise ValueError("Provide one of: id, name, slug")
    conn = get_connection()
    try:
        if problem := lookup.unknown_pack(conn, pack):
            return {"error": problem}
        column, value = ("id", id) if id else ("slug", slug) if slug else ("name", name)
        row = lookup.first(conn, column, value, pack)
        if not row:
            return None
        return {**_row_full(row, conn=conn, all_options=all_options), **lookup.others(conn, row)}
    finally:
        conn.close()


def list_variant_rules(category: str | None = None) -> list[dict[str, Any]]:
    """Browse the optional/variant character-building and subsystem rules
    ingested from GM Core's "Subsystems and Variant Rules" section (what
    Pathbuilder and most tables call "optional rules") -- Free Archetype,
    Ancestry Paragon, Proficiency without Level, Gradual Attribute Boosts,
    Automatic Bonus Progression, Stamina, Mythic Characters, and several
    GM-facing downtime/encounter subsystems (Chases, Influence, etc.).
    Returns compact summaries; call rules_get_entry with an id/name for the
    full official rule text and book/page citation.

    `category` filters to 'character-building' (affects what a character
    gets at creation/level-up -- ask about these when starting a new
    character) or 'subsystem' (GM-facing, doesn't change character
    creation) -- omit to see both. Five have mechanical support elsewhere in
    this server, through the build tools' `variant_rules` parameter or a
    native document's `build.variantRules`: Free Archetype, Ancestry Paragon
    and Gradual Attribute Boosts (build_get_level_up_choices,
    build_validate_build), and Proficiency without Level and Stamina
    (build_calculate_derived_stats, build_render_character_sheet). The rest
    are reference text only."""
    conn = get_connection()
    try:
        sql = "SELECT * FROM entries WHERE pack = 'variant-rules'"
        params: tuple = ()
        if category:
            sql += " AND category = ?"
            params = (category,)
        sql += " ORDER BY category, name"
        rows = conn.execute(sql, params).fetchall()
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "slug": r["slug"],
                "category": r["category"],
                "source_book": r["source_book"],
            }
            for r in rows
        ]
    finally:
        conn.close()


def rules_related(entry_id: str) -> dict[str, Any]:
    """Cross-reference traversal for a feat: what it requires (its own
    parsed prerequisites) and what requires it (other feats naming it as a
    prerequisite, directly or as one option in an OR-list). Also includes:
    `grants`/`granted_by` (structured GrantItem relationships -- e.g.
    Animist's Shaman practice `grants` Spirit Familiar, so Spirit
    Familiar's own `granted_by` would list Shaman); `stat_modifiers`
    (structured ActiveEffectLike changes the item makes, e.g. Druid's Leaf
    Order upgrading Diplomacy to trained); `additional_feats` (on a
    dedication: the feats from elsewhere its archetype's "Additional Feats"
    list lets you take as archetype feats, at the level it gives them) and
    its inverse `additional_feat_of` (on any feat: the archetypes that list
    it). Grants and modifiers are exact data sourced from the item's own rule
    elements, not a guess from description prose; the additional feats come
    from each archetype's overview page."""
    conn = get_connection()
    try:
        entry = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
        if not entry:
            return {"error": f"No entry with id {entry_id}"}

        requires = conn.execute(
            "SELECT raw_text, kind, structured FROM prerequisites WHERE entry_id = ?",
            (entry_id,),
        ).fetchall()

        grants = _resolved_grants(conn, entry_id)
        granted_by_rows = conn.execute(
            "SELECT g.granter_id, g.predicate, e.name AS granter_name "
            "FROM item_grants g JOIN entries e ON e.id = g.granter_id "
            "WHERE g.granted_id = ?",
            (entry_id,),
        ).fetchall()
        granted_by = [
            {
                "id": r["granter_id"],
                "name": r["granter_name"],
                "predicate": json.loads(r["predicate"]) if r["predicate"] else None,
            }
            for r in granted_by_rows
        ]
        stat_modifiers = _resolved_stat_modifiers(conn, entry_id)

        name_lower = entry["name"].lower()
        tags = json.loads(entry["other_tags"] or "[]")
        # skill_rank_any/override/etc. don't reference a named entry, so
        # they're correctly excluded here, not by oversight.
        candidates = conn.execute(
            "SELECT p.entry_id, p.kind, p.structured, e.name, e.id "
            "FROM prerequisites p JOIN entries e ON e.id = p.entry_id "
            "WHERE p.kind IN ('named_reference', 'compound_named', 'all_of', 'any_of')"
        ).fetchall()
        required_by = []
        for c in candidates:
            structured = json.loads(c["structured"]) if c["structured"] else None
            if any(n.lower() == name_lower for n in referenced_names(c["kind"], structured, tags)):
                required_by.append({"id": c["id"], "name": c["name"]})

        return {
            "entry": {"id": entry["id"], "name": entry["name"]},
            "requires": [
                {"raw_text": r["raw_text"], "kind": r["kind"],
                 "structured": json.loads(r["structured"]) if r["structured"] else None}
                for r in requires
            ],
            "required_by": required_by,
            "grants": grants,
            "granted_by": granted_by,
            "stat_modifiers": stat_modifiers,
            "additional_feats": [
                {"id": r["feat_id"], "name": r["feat_name"], "level": r["level"], "note": r["note"]}
                for r in additional_feats.listings(conn, dedication_id=entry_id)
            ],
            "additional_feat_of": [
                {
                    "archetype": r["archetype"],
                    "dedication": {"id": r["dedication_id"], "name": r["dedication"]},
                    "level": r["level"],
                    "note": r["note"],
                }
                for r in additional_feats.listings(conn, feat_id=entry_id)
            ],
        }
    finally:
        conn.close()


def list_subclass_option_groups() -> list[dict[str, Any]]:
    """List every subclass-style choice-group tag found in the ingested
    data -- e.g. 'animist-apparition', 'sorcerer-bloodline', 'druid-order',
    'witch-patron', 'cleric-doctrine', 'barbarian-instinct' -- one tag
    family per class that has this kind of choice (order/practice/
    doctrine/patron/instinct/mystery/muse/racket/style/...). Each of these
    is a real level-1-or-later pick with mechanical consequences (e.g. a
    Druid Order or Animist Practice can outright grant a bonus feat), but
    nothing else in this server can enumerate them -- `build_list_classes`
    only returns a class's flat level-1 baseline, with no concept of
    sub-choices. Call `rules_list_subclass_options` with one of the tags
    returned here to get its actual member options, their full mechanical
    description text, and a structured `grants` field for anything each
    option automatically grants (e.g. Shaman practice granting Spirit
    Familiar) -- sourced from exact GrantItem data, not parsed from
    prose."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT other_tags FROM entries WHERE other_tags IS NOT NULL AND other_tags != '[]'"
        ).fetchall()
        counts: dict[str, int] = {}
        for row in rows:
            for tag in json.loads(row["other_tags"]):
                counts[tag] = counts.get(tag, 0) + 1
        return [
            {"tag": tag, "option_count": count}
            for tag, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
    finally:
        conn.close()


def _resolved_grants(conn, entry_id: str) -> list[dict[str, Any]]:
    """Structured 'what does taking this item automatically grant' --
    sourced from GrantItem rule elements (see item_grants table), which is
    exact, not a guess from description prose. `predicate` is carried
    through unevaluated (e.g. a grant conditional on a specific ChoiceSet
    selection on the same item) -- a non-null predicate means "granted
    only when this condition holds," not "always granted.\""""
    rows = conn.execute(
        "SELECT g.granted_uuid, g.granted_id, g.predicate, e.name AS granted_name "
        "FROM item_grants g LEFT JOIN entries e ON e.id = g.granted_id "
        "WHERE g.granter_id = ?",
        (entry_id,),
    ).fetchall()
    return [
        {
            "name": r["granted_name"],  # None if granted_id didn't resolve (e.g. excluded pack)
            "id": r["granted_id"],
            "uuid": r["granted_uuid"],
            "predicate": json.loads(r["predicate"]) if r["predicate"] else None,
        }
        for r in rows
    ]


def _resolved_stat_modifiers(conn, entry_id: str) -> list[dict[str, Any]]:
    """Structured 'what numeric/proficiency change does taking this item
    make' -- sourced from ActiveEffectLike rule elements (see
    item_stat_modifiers table), e.g. Druid's Leaf Order upgrading Diplomacy
    to trained. `path` is Foundry's own dotted actor-property convention
    (e.g. 'system.skills.diplomacy.rank'), not reinterpreted here -- a
    'rank' path with mode 'upgrade'/'override' is a proficiency grant, but
    this covers far more than skills (HP, defenses, spellcasting
    proficiency, bonus languages, ...), so callers should filter `path`
    for what they actually care about rather than assume every row is a
    skill."""
    rows = conn.execute(
        "SELECT path, mode, value, predicate FROM item_stat_modifiers WHERE entry_id = ?",
        (entry_id,),
    ).fetchall()
    return [
        {
            "path": r["path"],
            "mode": r["mode"],
            "value": json.loads(r["value"]) if r["value"] else None,
            "predicate": json.loads(r["predicate"]) if r["predicate"] else None,
        }
        for r in rows
    ]


def list_subclass_options(tag: str) -> list[dict[str, Any]]:
    """List every option in a subclass-style choice group by its exact tag
    (see `rules_list_subclass_option_groups` for valid values -- tag
    matching is exact, not fuzzy, since e.g. Inventor's two groups
    ('weapon-innovation-modification'/'armor-innovation-modification')
    don't share a class-name prefix the way most others do, so guessing a
    class-name-based filter would silently miss real groups). Returns full
    entries (with description, plus `grants` -- anything the option
    automatically grants, e.g. Shaman practice granting Spirit Familiar --
    and `stat_modifiers` -- numeric/proficiency changes, e.g. an order's
    skill training -- both sourced from structured GrantItem/
    ActiveEffectLike data, not parsed from prose) rather than summaries,
    since the point of this tool is seeing what each option actually does
    in one call."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM entries WHERE other_tags LIKE ? ORDER BY level, name",
            (f'%"{tag}"%',),
        ).fetchall()
        overrides = pfs.load_overrides()
        results = []
        for r in rows:
            entry = _row_full(r, overrides, conn=conn)
            entry["grants"] = _resolved_grants(conn, r["id"])
            entry["stat_modifiers"] = _resolved_stat_modifiers(conn, r["id"])
            results.append(entry)
        return results
    finally:
        conn.close()


def rules_explain(topic: str, limit: int = 5) -> list[dict[str, Any]]:
    """Explain a rules topic (e.g. a condition or general rule) by full-text
    searching content most likely to hold rules text (conditions, actions,
    glossary entries) and returning descriptions inline, since the point is
    a direct answer rather than a lookup requiring a follow-up call. As in
    `rules_search`, a topic that nothing has as written is looked up by its
    words in any order, with a last `{"note": ...}` item that says so."""
    conn = get_connection()
    try:
        placeholders = ",".join("?" for _ in _GLOSSARY_PACKS)

        def matches(fts_topic: str, order: str, named: str) -> list[sqlite3.Row]:
            for where, packs in ((f" AND e.pack IN ({placeholders})", _GLOSSARY_PACKS), ("", ())):
                rows = conn.execute(
                    "SELECT e.* FROM entries_fts f JOIN entries e ON e.id = f.entry_id "
                    f"WHERE entries_fts MATCH ?{where} ORDER BY {order} LIMIT ?",
                    [fts_topic, *packs, named, limit],
                ).fetchall()
                if rows:
                    return rows
            return []

        rows, note = matches(_fts_query(topic), "(LOWER(e.name) != LOWER(?)), f.rank", topic), []
        if not rows and (any_order := _fts_any_order(topic)):
            rows = matches(any_order, _ANY_ORDER, f"name : ({any_order})")
            note = [{"note": lookup.any_order_note(topic)}] if rows else []
        overrides = pfs.load_overrides()
        return [_row_full(r, overrides, conn=conn) for r in rows] + note
    finally:
        conn.close()


def rules_search_aon(
    query: str = "", limit: int = 5, max_chars: int = 4000, type: str | None = None
) -> list[dict[str, Any]]:
    """Live search of Archives of Nethys (aonprd.com) -- content this
    project does NOT ingest, not a fallback for content that's
    merely hard to find in `rules_search`. Three concrete gaps this covers:

    1. **Bestiary/Monster Core/NPC Core content, excluded from ingestion
       entirely** (see this project's GitHub issues, "Licensing" topic) --
       monster stat blocks, and GM-facing guideline tables like GM Core's
       "Building Creatures" chapter. Confirmed live: Table 2-5 (Armor Class
       by Level) and Table 2-6 (Saving Throws by Level) -- e.g. a level-4
       moderate-threat AC is 20 -- exist only nested several pages deep
       under "Building Creatures" -> "Defenses" -> "Armor Class"/"Saving
       Throws", not on the parent page.
    2. **This project's own rules-data gaps** documented in this project's
       GitHub issues (unresolved prerequisites, silently-dropped feats,
       etc.) -- when one of those is suspected, checking AoN directly is
       how to tell a real gap from a one-off ingestion miss.
    3. **Animal companion types** (Wolf, Bear, ...), which foundryvtt/pf2e has
       no entries for. `type="Animal Companion"` returns a companion's size,
       attacks, attribute modifiers, Hit Points, skill, senses, Speed, support
       benefit and advanced maneuver. The maneuver is only named there; its
       rules are an entry of its own (`"Takedown"`, `type="Action"`). What a
       companion gains later is under `type="Animal Companion Advanced
       Option"` (nimble, savage, ...) and `"Animal Companion Specialization"`,
       and the general rules under `"Rules"` ("Animal Companions", "Mature
       Animal Companions").

    `type` keeps only results whose `type` is exactly that, ignoring case.
    Without it a name shared with a creature or feat can crowd out the entry
    wanted. With `type` and no `query`, every entry of the type is listed by
    name; `limit` still applies, so to see all the companion types pass
    `limit=200, max_chars=0`.

    Always try `rules_search`/`rules_get_entry` first -- they're instant,
    ingested from the same authoritative source (foundryvtt/pf2e) for
    everything this project actually covers, and don't depend on network
    access or a third-party site being up. Reach for this tool only once
    those come up empty, or the user explicitly asks to check AoN.

    Content-tree pages (rules topics like "Building Creatures," not a
    feat/spell/item) are often just a short intro paragraph with the real
    content nested in nine or ten levels of child pages -- if a result
    reads as a stub, search more specifically for the sub-topic (e.g.
    "Armor Class by Level" rather than "Building Creatures") rather than
    assuming the content doesn't exist.

    `content` is AoN's own markdown, not plain text -- deliberately, since
    the plain-text extraction silently drops embedded tables entirely
    (confirmed live: the Armor Class and Saving Throws tables above exist
    in `markdown` but are absent from `text` on the same entries). Expect
    inline `[label](/Path.aspx?ID=N)` links and raw `<table>`/`<tr>`/`<td>`
    tags rather than clean prose. Results are NOT run through this
    project's own PFS-legality heuristic or license classifier
    (`pfs.py`/`licensing.py` only apply to the ingested database) --
    whatever AoN's own `pfs`/`rarity` fields say is passed through as-is.

    That makes this the tool for settling a real Pathfinder Society question
    about one option, where every other tool only guesses from rarity. AoN's
    `pfs` is Paizo's availability ruling (https://2e.aonprd.com/PFS.aspx):

    - "Standard": usable as printed. An uncommon or rarer option still needs
      access, which a class, feat, origin, membership or boon can give.
    - "Limited": needs a boon that names it, even if it is common.
    - "Restricted": the same, and such boons are very rarely given out.
    - None: AoN records no ruling, which is not evidence either way.

    Rulings are per printing (Defy the Darkness is Limited in the Advanced
    Player's Guide, Standard in Player Core), so match `source_book` and
    `type` as well as the name, and look for a "PFS Note" in `content`.
    `replaced_by` holds the ids of the Remaster printing of a legacy entry, and
    is empty when AoN records none; prefer the replacement in a Remaster game.

    `content` is truncated to `max_chars`; narrow the query rather than
    raising the limit if a result gets cut off.
    """
    search: dict[str, Any] = {"multi_match": {"query": query, "fields": ["name^3", "text"]}}
    body: dict[str, Any] = {"query": search, "size": limit}
    if type:
        listing = not query.strip()
        body["query"] = {
            "bool": {
                "must": [{"match_all": {}} if listing else search],
                "filter": [{"term": {"type": type}}],
            }
        }
        if listing:
            body["sort"] = [{"name.keyword": "asc"}]
    resp = httpx.post(_AON_ENDPOINT, json=body, timeout=15)
    resp.raise_for_status()
    hits = resp.json()["hits"]["hits"]
    results = []
    for hit in hits:
        source = hit["_source"]
        content = source.get("markdown") or source.get("text") or ""
        truncated = len(content) > max_chars
        results.append({
            "id": hit["_id"],
            "name": source.get("name"),
            "type": source.get("type"),
            "level": source.get("level"),
            "rarity": source.get("rarity"),
            "pfs": source.get("pfs"),
            "source_book": source.get("primary_source_raw") or source.get("primary_source"),
            "replaced_by": source.get("remaster_id") or [],
            "url": (_AON_SITE + source["url"]) if source.get("url") else None,
            "content": content[:max_chars] + ("... [truncated]" if truncated else ""),
        })
    return results


# ---------------------------------------------------------------------------
# Escape hatch
#
# Every other tool in this module answers one shaped question. This one
# answers whatever is left, because the alternative -- observed repeatedly --
# is a caller with shell access opening .data/pf2e.sqlite directly, which
# answers the question for that caller and for nobody else: the gap never gets
# recorded, and an MCP client with no shell still cannot ask it. See AGENTS.md,
# "Never query the SQLite database directly".
# ---------------------------------------------------------------------------

_SQL_LEADING = ("select", "with")

# Aborts a runaway query (an accidental cartesian join over `entries`) instead
# of hanging the server. Tuned high enough that a legitimate multi-table join
# over the whole catalogue completes comfortably.
_SQL_VM_STEPS = 50_000_000

# `sqlite3.Connection.set_progress_handler(handler, n)` calls `handler` once
# every `n` real VM instructions, not once per instruction -- calling into
# Python that often would swamp the query in callback overhead. The guard
# below counts real instructions by adding this interval per invocation
# rather than counting invocations as if each were one instruction, which
# previously made the effective budget 10,000x looser than `_SQL_VM_STEPS`
# documents (a query could run ~5*10^11 real steps, not 50,000,000, before
# aborting).
_SQL_PROGRESS_INTERVAL = 10_000

# One instruction can be slow (a LIKE over a whole document), so the step count
# alone doesn't bound the time: a cross join of json_extract() calls takes
# seconds to reach it. This does.
_SQL_SECONDS = 10

# Longest value SQLite may build. Its default is a billion bytes, so one
# printf() or a doubling recursive CTE could take gigabytes before `max_cell`
# ever saw the result. The longest value stored is under 40,000.
_SQL_MAX_VALUE = 1_000_000

# Longest statement, since column names and errors repeat parts of it.
_SQL_MAX_STATEMENT = 50_000

# Most JSON returned, whatever `limit` and `max_cell` were asked for.
_SQL_MAX_RESULT = 1_000_000

# What a statement may do; SQLite refuses the rest while compiling it. The
# pragmas are the table-valued ones that describe tables, plus the one FTS5
# itself runs: `pragma_database_list` would give away where the file is.
_SQL_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
}
_SQL_PRAGMAS = {
    "table_info", "table_xinfo", "table_list", "index_list", "index_info", "data_version",
}

# Quoted text (a doubled quote reads as two strings side by side) or a comment.
_SQL_QUOTED_OR_COMMENT = re.compile(
    r"""'[^']*'|"[^"]*"|`[^`]*`|\[[^\]]*\]|(?P<comment>--[^\n]*|/\*.*?(?:\*/|\Z))""", re.DOTALL
)


def _sql_reject(sql: str) -> str | None:
    """Return why `sql` is not an acceptable read-only statement, or None.

    The connection is already opened read-only and `query_only` is set below,
    so this is not the security boundary -- it is the layer that produces a
    useful message instead of a bare `sqlite3.OperationalError`, and that stops
    a caller from silently getting only the first of several statements.
    """
    stripped = _strip_sql_noise(sql)
    if not stripped:
        return "Empty query. Pass schema=True to see the available tables."
    lowered = stripped.lower()
    if not lowered.startswith(_SQL_LEADING):
        verb = lowered.split(None, 1)[0][:24]
        return f"Only SELECT/WITH queries are allowed; got {verb!r}."
    # A trailing semicolon is fine; one in the middle means a second statement.
    if ";" in stripped.rstrip().rstrip(";"):
        return "Pass a single statement; ';' separates statements."
    return None


def _strip_sql_noise(sql: str) -> str:
    """Drop comments and the contents of quotes, leaving the keywords and
    semicolons that are really part of the statement.

    Without this, `-- harmless\\nDELETE ...` reads as starting with a comment
    rather than with DELETE, and `select ';'` as two statements.
    """
    return _SQL_QUOTED_OR_COMMENT.sub(lambda m: " " if m["comment"] else "''", sql).strip()


def _sql_authorize(action: int, arg: str | None, *_: str | None) -> int:
    allowed = action in _SQL_ACTIONS or (action == sqlite3.SQLITE_PRAGMA and arg in _SQL_PRAGMAS)
    return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY


def _sql_error(exc: Exception) -> str:
    code = getattr(exc, "sqlite_errorcode", None)
    if code == sqlite3.SQLITE_INTERRUPT:
        return "Query aborted: too much work. Add a WHERE clause or a join condition."
    if code == sqlite3.SQLITE_AUTH:
        return "Not allowed: a query can only read the tables. It can't write, or read database settings."
    if code == sqlite3.SQLITE_TOOBIG:
        return f"Query aborted: it builds a value longer than {_SQL_MAX_VALUE:,} bytes."
    return f"SQL error: {str(exc)[:300]}"


def _sql_column_names(cursor: sqlite3.Cursor) -> list[str]:
    """Column names, numbered where they repeat: rows are returned as objects,
    so `select a.name, b.name` would otherwise lose one of the two."""
    names: dict[str, None] = {}
    for (name, *_) in cursor.description:
        unique, n = name, 2
        while unique in names:
            unique, n = f"{name}_{n}", n + 1
        names[unique] = None
    return list(names)


def _sql_schema(conn) -> list[dict[str, Any]]:
    tables = [
        row["name"]
        for row in conn.execute(
            "select name from sqlite_master where type in ('table','view') "
            "and name not like 'sqlite_%' order by name"
        )
    ]
    schema = []
    for table in tables:
        columns = [
            {"name": row["name"], "type": row["type"]}
            for row in conn.execute(f'pragma table_info("{table}")')
        ]
        count = conn.execute(f'select count(*) as n from "{table}"').fetchone()["n"]
        schema.append({"table": table, "rows": count, "columns": columns})
    return schema


def rules_sql(
    sql: str = "",
    params: list[Any] | None = None,
    limit: int = 100,
    max_cell: int = 2000,
    schema: bool = False,
) -> dict[str, Any]:
    """Read-only SQL against the rules database -- the fallback for questions
    no other tool can express.

    **Try the purpose-built tools first.** `rules_search` and
    `rules_get_entry` cover lookup (`rules_search` also lists everything with
    given traits, e.g. every stance feat), `rules_related` and `rules_explain` cover
    cross-references, and `build_list_available_feats` answers "what may this
    character take" far better than a hand-written join will. Reach for this
    when the question is structural rather than textual -- a count of entries per
    trait, an audit of how many entries a transform dropped. A class's
    proficiency progression is in `rules_get_entry`.

    **A query worth running twice is a tool worth adding.** If you find
    yourself rebuilding the same shape, promote it into a real tool and file
    the gap as an issue rather than pasting SQL again.

    Start with `schema=True` (no `sql` needed) to see tables, row counts and
    columns. Note that `entries.raw_json` holds the whole upstream Foundry
    document: it is the reason `max_cell` exists, and selecting it across many
    rows will hit that cap rather than return useful text.

    Args:
        sql: A single SELECT (or WITH ... SELECT) statement. Anything else is
            refused; the connection is read-only regardless. One that runs
            too long, or builds a value over a million bytes, is aborted.
        params: Values for `?` placeholders. Use these rather than formatting
            values into the string -- a name containing an apostrophe is the
            common case, not an attack.
        limit: Maximum rows returned. `truncated` reports whether more matched.
            A very large result is cut short before `limit`, with a `note`.
        max_cell: Longest string returned per cell before truncation. Columns
            where that happened are listed in `truncated_cells`. A blob is
            returned as hexadecimal text.
        schema: Return the database shape instead of running a query.

    Returns:
        `{"schema": [...]}` when `schema` is set, otherwise
        `{"columns": [...], "rows": [...], "row_count": n, "truncated": bool,
        "truncated_cells": [...]}`, or `{"error": "..."}`. A repeated column
        name is numbered: `name`, `name_2`.
    """
    if limit < 0 or max_cell < 0:
        return {"error": "`limit` and `max_cell` can't be negative."}
    conn = get_connection()
    try:
        if schema:
            return {"schema": _sql_schema(conn)}

        problem = _sql_reject(sql)
        if problem:
            return {"error": problem}

        conn.execute("pragma query_only = on")
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _SQL_MAX_VALUE)
        conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, _SQL_MAX_STATEMENT)
        conn.set_authorizer(_sql_authorize)
        steps = {"n": 0}

        def _guard() -> int:
            steps["n"] += _SQL_PROGRESS_INTERVAL
            return 1 if steps["n"] > _SQL_VM_STEPS else 0

        conn.set_progress_handler(_guard, _SQL_PROGRESS_INTERVAL)
        timer = threading.Timer(_SQL_SECONDS, conn.interrupt)
        timer.daemon = True
        timer.start()

        rows: list[dict[str, Any]] = []
        clipped: set[str] = set()
        truncated = False
        note = None
        size = 0
        try:
            cursor = conn.execute(sql, tuple(params or ()))
            columns = _sql_column_names(cursor)
            # Row by row, so that nothing past a cap is ever held in memory.
            for row in cursor:
                if len(rows) >= limit:
                    truncated = True
                    break
                record: dict[str, Any] = {}
                for column, value in zip(columns, row):
                    if isinstance(value, bytes):
                        value = value.hex()
                    if isinstance(value, str) and len(value) > max_cell:
                        value = value[:max_cell] + "... [truncated]"
                        clipped.add(column)
                    record[column] = value
                size += len(json.dumps(record))
                if size > _SQL_MAX_RESULT:
                    truncated = True
                    note = (
                        f"Stopped after {len(rows)} rows: the result is too large. "
                        "Select fewer columns or lower `max_cell`."
                    )
                    break
                rows.append(record)
        except (sqlite3.Error, OverflowError, UnicodeError) as exc:
            return {"error": _sql_error(exc)}
        finally:
            # Joined so that it can't fire on a connection already closed.
            timer.cancel()
            timer.join()

        return {
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
            "truncated_cells": sorted(clipped),
            **({"note": note} if note else {}),
        }
    finally:
        conn.close()
