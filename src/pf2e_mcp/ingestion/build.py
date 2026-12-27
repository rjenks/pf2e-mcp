"""Build (or rebuild) the SQLite rules/character-building database.

Idempotent by design: every run does a full rebuild into a temp file, then
atomically replaces the live DB with os.replace. This sidesteps incremental
upsert/diff logic entirely -- renamed, removed, or errata'd entries are
simply not present in the freshly built DB, so there's no stale-row cleanup
to write. The only piece of state that survives across runs deliberately
is `prerequisite_overrides.json` and `prerequisite_corrections.json`, which are
hand-maintained and versioned in the repo rather than regenerated here.
"""

from __future__ import annotations

import base64
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from ..paths import cache_dir as default_cache_dir
from ..paths import db_path as default_db_path
from . import choice_sets
from .pfs_adventures import fetch_adventures
from .prerequisites import (
    _KNOWN_SKILLS,
    PrerequisiteParser,
    build_name_index,
    build_subclass_options,
    build_vocabulary,
    load_corrections,
    outdated_corrections,
)
from .source import (
    download_and_extract,
    fetch_source_bytes,
    fetch_source_file,
    get_latest_release,
    prune_cache,
)

SCHEMA_PATH = Path(__file__).parent / "schema.sql"
ADDITIONAL_FEATS_SUPPLEMENT_PATH = Path(__file__).parent / "additional_feats_supplement.json"
ENTRIES_SUPPLEMENT_PATH = Path(__file__).parent / "entries_supplement.json"
DOMAIN_SPELLS_SUPPLEMENT_PATH = Path(__file__).parent / "domain_spells_supplement.json"
SKILL_ACTIONS_AUDIT_PATH = Path(__file__).parent / "skill_actions_audit.json"

# Packs excluded from the general rules-lookup `entries` table as out of
# scope: journals, macros and tables aren't game rules content, and the rest
# are premade actors (iconics, pregens, sample NPCs, vehicles).
_EXCLUDED_PACK_SUFFIXES = ("_folders",)
_EXCLUDED_PACKS = {
    "journals",
    "macros",
    "rollable-tables",
    "action-macros",
    "criticaldeck",
    "iconics",
    "paizo-pregens",
    "npc-gallery",
    "vehicles",
}

# Bestiary/monster/NPC/full-adventure packs: excluded on licensing grounds,
# not scope. This is a decision, not a gap (issue #20).
# This content is almost entirely proper nouns, unique named
# creatures, and adventure-specific narrative -- exactly what OGL calls
# "Product Identity" and the ORC License calls "Reserved Material" (see
# NOTICE.md), as opposed to the generic game mechanics those licenses
# freely permit reproducing. None of it is used by this project's
# character-building tools either, so excluding it is a pure reduction in
# license-compliance surface area with no functional cost. Matched by
# suffix rather than an exhaustive per-adventure-path list, since Paizo
# publishes a new one roughly every two months and a static list would
# immediately start missing new ones (same reasoning as NOTICE.md's
# decision not to freeze-copy the upstream attribution lists).
#
# For anyone weighing an exception:
# - The match is on pack name, so related packs are still ingested: shared
#   ability text (`bestiary-ability-glossary-srd`, `bestiary-effects`,
#   `bestiary-family-ability-glossary`), `hazards`,
#   `adventure-specific-actions` and `kingmaker-features`.
# - `pathfinder-dark-archive` is listed below because its name doesn't say what
#   it is: the 11 creatures and 20 hazards of the short adventures printed in
#   Dark Archive and its web supplement (issue #147). No ingested entry refers
#   to any of them, so taking the name off the list is all it takes to have
#   them back.
# - The reason is what the content is, so the test for an exception is
#   whether the entries are generic mechanics a tool needs or named creatures
#   and story. Creature stat blocks in general (say, for encounter building)
#   need the licensing position in NOTICE.md reconsidered first.
# - Lifting this would not supply the animal companion types: pf2e-8.7.0 has
#   no entries for them in any pack, only the already-built companions of
#   particular iconics, pregens and NPCs. `rules_search_aon` looks them up
#   live, with type="Animal Companion".
_PRODUCT_IDENTITY_PACK_SUFFIX = "-bestiary"
_PRODUCT_IDENTITY_PACKS = {
    "pathfinder-bestiary-2",
    "pathfinder-bestiary-3",
    "pathfinder-monster-core",
    "pathfinder-monster-core-2",
    "pathfinder-npc-core",
    "fall-of-plaguestone",
    "standalone-adventures",
    "pathfinder-dark-archive",
}


def _load_packs(data_dir: Path) -> dict[str, list[dict]]:
    packs: dict[str, list[dict]] = {}
    for path in sorted((data_dir / "packs").glob("*.json")):
        name = path.stem
        if name.endswith(_EXCLUDED_PACK_SUFFIXES) or name in _EXCLUDED_PACKS:
            continue
        if name.endswith(_PRODUCT_IDENTITY_PACK_SUFFIX) or name in _PRODUCT_IDENTITY_PACKS:
            continue
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError:
            continue
        if isinstance(data, list):
            packs[name] = data
    return packs


def _add_supplement(packs: dict[str, list[dict]]) -> None:
    """Adds the entries the source has no item for (`entries_supplement.json`)."""
    for pack, items in json.loads(ENTRIES_SUPPLEMENT_PATH.read_text()).items():
        if pack == "_comment":
            continue
        entries = packs.setdefault(pack, [])
        slugs = {(e.get("system") or {}).get("slug") for e in entries}
        entries += [item for item in items if item["system"]["slug"] not in slugs]


def _entry_description(item: dict) -> str:
    system = item.get("system", {})
    # A hazard's is plain text beside its level: see _system_field.
    return system.get("description", {}).get("value", "") or _details(system).get("description") or ""


def _details(system: dict) -> dict:
    details = system.get("details")
    return details if isinstance(details, dict) else {}


def _system_field(system: dict, name: str) -> dict:
    """An entry's `level` or `publication` block. Items have it in `system`,
    actors (hazards, and creatures if any are ever ingested) in
    `system.details`."""
    for holder in (system, _details(system)):
        if isinstance(block := holder.get(name), dict) and block:
            return block
    return {}


_ACCESS_LINE_RE = re.compile(r"<p><strong>Access</strong>\s*(.*?)</p>", re.DOTALL)


def _entry_access_text(description: str) -> str | None:
    """A feat's "Access" line (narrative gate, distinct from its mechanical
    `prerequisites`), extracted from the leading
    `<p><strong>Access</strong> ...</p>` paragraph in the description HTML
    -- there's no separate structured field for this anywhere in the
    source (confirmed directly against raw item data), unlike everything
    else this ingestion reads. Raw matched text, HTML markup (including
    any @UUID references) left intact rather than stripped, matching how
    `description` itself is stored -- not evaluated, just surfaced."""
    match = _ACCESS_LINE_RE.search(description)
    return match.group(1).strip() if match else None


def _insert_entries(conn: sqlite3.Connection, packs: dict[str, list[dict]]) -> None:
    for pack_name, items in packs.items():
        for item in items:
            item_id = item.get("_id")
            name = item.get("name")
            if not item_id or not name:
                continue
            system = item.get("system", {})
            level_value = _system_field(system, "level").get("value")
            traits_block = system.get("traits", {})
            traits = traits_block.get("value", [])
            other_tags = traits_block.get("otherTags", [])
            publication = _system_field(system, "publication")
            description = _entry_description(item)
            slug = system.get("slug")
            if not slug and item.get("type") == "hazard":
                # An actor has none upstream, where an item's is made of its name.
                slug = re.sub(r"[^a-z0-9]+", "-", name.lower().replace("'", "")).strip("-")
            conn.execute(
                "INSERT OR REPLACE INTO entries "
                "(id, pack, type, name, slug, level, category, traits, description, raw_json, "
                " rarity, source_book, is_remaster, other_tags, access_text) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item_id,
                    pack_name,
                    item.get("type", "unknown"),
                    name,
                    slug,
                    level_value,
                    system.get("category"),
                    json.dumps(traits),
                    description,
                    json.dumps(item),
                    traits_block.get("rarity"),
                    publication.get("title"),
                    int(publication["remaster"]) if "remaster" in publication else None,
                    json.dumps(other_tags),
                    _entry_access_text(description),
                ),
            )
            conn.execute(
                "INSERT INTO entries_fts (entry_id, name, description) VALUES (?, ?, ?)",
                (item_id, name, _entry_description(item)),
            )


# The "Subsystems and Variant Rules" section of the foundryvtt/pf2e "GM
# Screen" journal (Pathfinder GM Core / Gamemastery Guide content), split
# into which pages actually affect character creation/leveling versus
# GM-facing downtime/encounter subsystems. Hand-curated because the source
# journal has no machine-readable tag for this distinction -- unlisted page
# names default to "subsystem" (see _insert_variant_rules).
_VARIANT_RULE_CATEGORY = {
    "Automatic Bonus Progression": "character-building",
    "Free Archetype": "character-building",
    "Level 0 Characters": "character-building",
    "Gradual Attribute Boosts": "character-building",
    "Proficiency without Level": "character-building",
    "Ancestry Paragon": "character-building",
    "Stamina": "character-building",
    "Mythic Characters": "character-building",
    "Victory Points": "subsystem",
    "Influence": "subsystem",
    "Research": "subsystem",
    "Chases": "subsystem",
    "Infiltration": "subsystem",
    "Reputation": "subsystem",
    "Duels": "subsystem",
    "Hexploration": "subsystem",
    "Leadership": "subsystem",
}


def _slugify(name: str) -> str:
    return "-".join(name.lower().replace("'", "").split())


def _insert_variant_rules(conn: sqlite3.Connection, data_dir: Path) -> None:
    """Journals are excluded from the general entries ingestion (see
    _EXCLUDED_PACKS) since most are adventure/reference content, not rules.
    The "GM Screen" journal's "Subsystems and Variant Rules" section is the
    one exception worth pulling in on its own: it's the only place
    foundryvtt/pf2e carries the actual text of optional character-building
    rules like Free Archetype and Ancestry Paragon, which this project's
    character-building tools need to reason about (see build_tools.py's
    variant_rules parameter). Read directly from journals.json rather than
    via _load_packs, since that function's exclusion list intentionally
    skips this file for every other purpose."""
    journals_path = data_dir / "packs" / "journals.json"
    try:
        journals = json.loads(journals_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return
    gm_screen = next((j for j in journals if j.get("name") == "GM Screen"), None)
    if not gm_screen:
        return

    pages = sorted(gm_screen.get("pages", []), key=lambda p: p.get("sort", 0))
    in_variant_section = False
    for page in pages:
        title_level = page.get("title", {}).get("level")
        name = page.get("name", "")
        if title_level == 1:
            # Top-level headers delimit sections (e.g. "Playing the Game",
            # "Subsystems and Variant Rules") -- only pages between this
            # header and the next one belong to it.
            in_variant_section = name == "Subsystems and Variant Rules"
            continue
        if not in_variant_section:
            continue
        page_id = page.get("_id")
        if not page_id or not name:
            continue
        content = page.get("text", {}).get("content", "")
        category = _VARIANT_RULE_CATEGORY.get(name, "subsystem")
        conn.execute(
            "INSERT OR REPLACE INTO entries "
            "(id, pack, type, name, slug, level, category, traits, description, raw_json, "
            " rarity, source_book, is_remaster, other_tags, access_text) "
            "VALUES (?, 'variant-rules', 'variant-rule', ?, ?, NULL, ?, '[]', ?, ?, NULL, NULL, NULL, '[]', NULL)",
            (page_id, name, _slugify(name), category, content, json.dumps(page)),
        )
        conn.execute(
            "INSERT INTO entries_fts (entry_id, name, description) VALUES (?, ?, ?)",
            (page_id, name, content),
        )


def _resolve_uuid_to_id(uuid: str) -> str | None:
    """Foundry item UUIDs are 'Compendium.<system>.<pack>.Item.<id>' (or, for a
    world item, just the bare id) -- the trailing segment after the last '.'
    is the item's own _id, which is exactly what this project uses as
    `entries.id`. Doesn't guarantee the id is actually in this database
    (could point at a licensing-excluded pack, e.g. bestiary) -- callers
    resolve that with a lookup against `entries`, this just extracts the
    candidate id from the UUID string."""
    if not uuid:
        return None
    return uuid.rsplit(".", 1)[-1]


# Which `foundryvtt/pf2e` TypeScript source file each resolvable
# CONFIG.PF2E lookup dictionary lives in, as of when this was written --
# fetched fresh at ingestion time (see `fetch_source_file`), pinned to the
# same release tag as the data being ingested, specifically so this
# doesn't silently drift from a hand-copied snapshot if the source moves
# these around or the dictionary's contents change (new weapon group added
# in a future book, etc.). Deliberately narrow: only the standalone
# top-level `const <name> = {...}` dictionaries relevant to character
# building are covered, not every CONFIG.PF2E key -- see this project's
# GitHub issues for what's out of scope and why (`baseWeaponTypes`
# needs a second, localization-JSON source file; `saves`, like `ranks`,
# `levels` and `actionsNumber`, is nested inside a much larger object rather
# than its own const, and is hardcoded below instead since it's a fixed
# 3-value set that hasn't changed across this system's history).
_CONFIG_TS_LOOKUPS = {
    "skills": ("src/scripts/config/index.ts", "skills"),
    "weaponGroups": ("src/scripts/config/index.ts", "weaponGroups"),
    "abilities": ("src/scripts/config/index.ts", "abilities"),
    "magicTraditions": ("src/scripts/config/traits.ts", "magicTraditions"),
    "elementTraits": ("src/scripts/config/traits.ts", "elementTraits"),
    "energyDamageTypes": ("src/scripts/config/traits.ts", "energyDamageTypes"),
    "creatureTraits": ("src/scripts/config/traits.ts", "creatureTraits"),
    "damageTypes": ("src/scripts/config/damage.ts", "damageTypes"),
}

_CONFIG_HARDCODED_LOOKUPS: dict[str, dict[str, str]] = {
    "saves": {
        "fortitude": "PF2E.SavesFortitude",
        "reflex": "PF2E.SavesReflex",
        "will": "PF2E.SavesWill",
    },
}


def _extract_ts_object_body(source: str, const_name: str) -> str | None:
    """Find a top-level `const <const_name> = {...}` (or `: Type = {...}`)
    declaration and return its object-literal body via brace-balance
    matching. Returns None if no such declaration is found -- callers
    treat that as "can't resolve," not an error, since source layout is
    outside this project's control and can change."""
    match = re.search(rf"\bconst\s+{re.escape(const_name)}\b[^={{]*=\s*\{{", source)
    if not match:
        return None
    start = match.end() - 1
    depth = 0
    for i in range(start, len(source)):
        if source[i] == "{":
            depth += 1
        elif source[i] == "}":
            depth -= 1
            if depth == 0:
                return source[start + 1 : i]
    return None


# The source is shared with the Starfinder system, whose extra entries (the
# Computers and Piloting skills) are spread in behind this test.
_STARFINDER_ONLY_RE = re.compile(r'\.\.\.\(SYSTEM_ID === "sf2e"\s*\?\s*\{.*?\}\s*:\s*\{\}\),', re.DOTALL)


def _parse_simple_ts_dict(body: str, sources: Iterable[str] = ()) -> dict[str, str]:
    """Extract `key: "value"` and `key: { label: "value", ... }` pairs from
    a TS object-literal body -- the only two shapes this project's target
    CONFIG.PF2E dictionaries use (a flat string-value dict like
    `weaponGroups`, or a dict of small option-objects like `skills`) --
    plus `...otherConst` spreads of another such dictionary, looked up in
    `sources` (`creatureTraits` is five of them and a list of its own).
    Deliberately not a general TS parser: doesn't handle computed keys or
    nesting beyond one level, both of which are absent from the specific
    consts this is used against."""
    result: dict[str, str] = {}
    body = _STARFINDER_ONLY_RE.sub("", body)
    for m in re.finditer(r"^\s*\.\.\.(\w+),", body, re.MULTILINE):
        spread = next(filter(None, (_extract_ts_object_body(s, m.group(1)) for s in sources)), None)
        if spread is None:
            return {}  # a list missing a fifth of its entries would look complete
        result.update(_parse_simple_ts_dict(spread, sources))
    for m in re.finditer(r'^\s*"?([a-zA-Z0-9_-]+)"?:\s*"([^"]*)"', body, re.MULTILINE):
        result[m.group(1)] = m.group(2)
    for m in re.finditer(r'^\s*"?([a-zA-Z0-9_-]+)"?:\s*\{\s*label:\s*"([^"]*)"', body, re.MULTILINE):
        result[m.group(1)] = m.group(2)
    return result


_LOCALIZATION_FILE = "static/lang/en.json"
_LOCALIZATION_REMASTER_FILE = "static/lang/re-en.json"
# Merged under the two above: action modifiers, and the Kingmaker kingdom rules.
_LOCALIZATION_EXTRA_FILES = ("static/lang/action-en.json", "static/lang/kingmaker-en.json")


def _load_localization_dict(tag: str, cache_dir: Path) -> dict[str, str]:
    """Fetch and flatten `foundryvtt/pf2e`'s own English localization files
    (single static JSON files, not TypeScript -- no regex parser needed,
    just `json.loads` and a flatten pass) into `{"PF2E.Skill.Acrobatics":
    "Acrobatics", ...}`. This is the actual source every raw i18n key
    surfaced elsewhere in this project's output (`"PF2E.Skill.Acrobatics"`
    instead of `"Acrobatics"`) refers to -- previously never fetched, so
    those keys were left unresolved. Foundry's own client merges multiple
    lang files at runtime (declared in the system manifest); `re-en.json`
    is the Remaster-era overlay (renamed/added keys like `PF2E.Dragon.
    Black`, `PF2E.BattleForm.Attack.Antler` that don't exist in the base
    `en.json` at all) and takes priority on any key collision. Returns an
    empty dict (not raises) if both fetches fail, so localization degrades
    to "keys stay raw" rather than failing the whole build."""
    flat: dict[str, str] = {}

    def _flatten(prefix: str, node: object) -> None:
        if isinstance(node, str):
            flat[prefix] = node
        elif isinstance(node, dict):
            for key, value in node.items():
                _flatten(f"{prefix}.{key}" if prefix else key, value)

    for repo_path in (*_LOCALIZATION_EXTRA_FILES, _LOCALIZATION_FILE, _LOCALIZATION_REMASTER_FILE):
        source = fetch_source_file(tag, repo_path, cache_dir)
        if source is None:
            continue
        try:
            raw = json.loads(source)
        except json.JSONDecodeError:
            continue
        _flatten("", raw)

    return flat


def _load_config_pf2e_lookups(tag: str, cache_dir: Path) -> dict[str, dict[str, str]]:
    """Resolve every entry in `_CONFIG_TS_LOOKUPS` by fetching each needed
    source file once (deduped) and parsing out the named const, plus the
    hardcoded entries in `_CONFIG_HARDCODED_LOOKUPS`, plus `baseWeaponTypes`
    (built directly from the localization file's `PF2E.Weapon.Base`, which
    is already `{slug: localized name}` with no i18n-key indirection needed
    -- this is exactly what `foundryvtt/pf2e`'s own source does too:
    `R.mapValues(EN_JSON.PF2E.Weapon.Base, (_v, slug) => ...)`). Every
    resolved value across all three sources is then localized through the
    same file -- previously every `config_lookup` value was left as a raw
    `"PF2E.Skill.Acrobatics"`-style key. A dictionary this project expects
    to find but can't (network failure, source moved the const, changed
    its shape) is silently omitted rather than failing the whole build --
    any `ChoiceSet` referencing it just stays unresolved, same
    honest-degradation behavior as everything else in this file."""
    localization = _load_localization_dict(tag, cache_dir)

    lookups: dict[str, dict[str, str]] = dict(_CONFIG_HARDCODED_LOOKUPS)
    file_cache = {
        repo_path: fetch_source_file(tag, repo_path, cache_dir)
        for repo_path in dict.fromkeys(path for path, _ in _CONFIG_TS_LOOKUPS.values())
    }
    sources = [source for source in file_cache.values() if source is not None]
    for config_key, (repo_path, const_name) in _CONFIG_TS_LOOKUPS.items():
        source = file_cache[repo_path]
        if source is None:
            continue
        body = _extract_ts_object_body(source, const_name)
        if body is None:
            continue
        parsed = _parse_simple_ts_dict(body, sources)
        if parsed:
            lookups[config_key] = parsed

    weapon_base_dict = _flat_prefix_lookup(localization, "PF2E.Weapon.Base.")
    if weapon_base_dict:
        lookups["baseWeaponTypes"] = weapon_base_dict

    for config_key, entries in lookups.items():
        lookups[config_key] = {slug: localization.get(label, label) for slug, label in entries.items()}
    return lookups


def _flat_prefix_lookup(flat: dict[str, str], prefix: str) -> dict[str, str]:
    """Pull `{slug: value}` out of a flattened localization dict for all
    keys under `prefix` (e.g. 'PF2E.Weapon.Base.' -> {'adze': 'Adze', ...}),
    slug being the key's final dotted segment."""
    return {key[len(prefix) :]: value for key, value in flat.items() if key.startswith(prefix)}


def _insert_item_grants_and_choices(
    conn: sqlite3.Connection,
    packs: dict[str, list[dict]],
    config_lookups: dict[str, dict[str, str]],
    localization: dict[str, str],
) -> None:
    """Read each item's `system.rules` array (previously never read by this
    ingestion at all) for GrantItem, ChoiceSet, and ActiveEffectLike rule
    elements -- see schema.sql's comments on `item_grants`/
    `item_choice_sets`/`item_stat_modifiers` for what each covers and what's
    deliberately left out. `config_lookups` (from `_load_config_pf2e_lookups`,
    already localized) resolves the subset of `ChoiceSet`s that reference a
    CONFIG.PF2E dictionary by name instead of a literal array;
    `localization` (from `_load_localization_dict`) additionally localizes
    the plain-array `ChoiceSet` shape's own hardcoded labels (e.g. Fighter's
    skill choice ships `"PF2E.Skill.Acrobatics"` as a raw i18n key even in
    the source). Compendium queries are answered from `packs` itself; see
    choice_sets.py. Must run after `_insert_entries` so `granted_uuid` ->
    `granted_id` resolution can query already-populated `entries`."""
    names = dict(conn.execute("SELECT id, name FROM entries"))
    existing_ids = set(names)
    items_by_type: dict[str, list[tuple[dict, choice_sets.ItemFacts]]] = {}
    for items in packs.values():
        for item in items:
            if item.get("_id") in existing_ids:
                items_by_type.setdefault(item.get("type", ""), []).append(
                    (item, choice_sets.item_facts(item))
                )
    # Foundry's dictionary also holds Starfinder's groups (laser, plasma...),
    # unmarked; the ones Pathfinder has are the ones its weapons belong to.
    if "weaponGroups" in config_lookups:
        used = {item["system"].get("group") for item, _ in items_by_type.get("weapon", [])}
        groups = {slug: label for slug, label in config_lookups["weaponGroups"].items() if slug in used}
        config_lookups = {**config_lookups, "weaponGroups": groups}
    for items in packs.values():
        for item in items:
            item_id = item.get("_id")
            if not item_id:
                continue
            for rule in item.get("system", {}).get("rules", []):
                key = rule.get("key")
                if key == "GrantItem":
                    uuid = rule.get("uuid")
                    if not uuid:
                        continue
                    candidate_id = _resolve_uuid_to_id(uuid)
                    granted_id = candidate_id if candidate_id in existing_ids else None
                    conn.execute(
                        "INSERT INTO item_grants (granter_id, granted_uuid, granted_id, predicate) "
                        "VALUES (?, ?, ?, ?)",
                        (
                            item_id,
                            uuid,
                            granted_id,
                            json.dumps(rule["predicate"]) if rule.get("predicate") else None,
                        ),
                    )
                elif key == "ChoiceSet":
                    choices = rule.get("choices")
                    resolved = choice_sets.resolve(
                        choices, items_by_type, config_lookups, localization, names
                    )
                    if resolved is None:
                        continue
                    source, options = resolved
                    conn.execute(
                        "INSERT INTO item_choice_sets (entry_id, flag, choices, source, predicate, query) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            item_id,
                            rule.get("flag"),
                            json.dumps(options),
                            source,
                            json.dumps(rule["predicate"]) if rule.get("predicate") else None,
                            None if options else json.dumps(choices),
                        ),
                    )
                elif key == "ActiveEffectLike":
                    path = rule.get("path")
                    if not path:
                        continue
                    conn.execute(
                        "INSERT INTO item_stat_modifiers (entry_id, path, mode, value, predicate) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            item_id,
                            path,
                            rule.get("mode", ""),
                            json.dumps(rule["value"]) if "value" in rule else None,
                            json.dumps(rule["predicate"]) if rule.get("predicate") else None,
                        ),
                    )
                elif key == "Sense":
                    selector = rule.get("selector")
                    if not selector:
                        continue
                    conn.execute(
                        "INSERT INTO item_senses (entry_id, selector, acuity, predicate) VALUES (?, ?, ?, ?)",
                        (
                            item_id,
                            selector,
                            rule.get("acuity"),
                            json.dumps(rule["predicate"]) if rule.get("predicate") else None,
                        ),
                    )


def _insert_item_proficiency_grants(conn: sqlite3.Connection, packs: dict[str, list[dict]]) -> None:
    """Read `system.subfeatures.proficiencies` -- a structured field
    distinct from `system.rules` (confirmed live: Juggernaut, Evasion,
    Weapon Legend, Perception Mastery etc. all carry an *empty* rules
    array; Foundry's own actor-preparation code reads this field directly
    instead of an ActiveEffectLike rule element for these specific grants).
    Present on feats and class-features across both packs. Faithful
    passthrough of Foundry's own rank scale (0-4) and key names -- no
    interpretation of which character-facing proficiency slot a given key
    maps to happens here (that's the tool layer's job, since e.g. a
    class-slug key like 'rogue' only applies to a character whose own
    class matches, and 'spellcasting' needs the character's tradition to
    resolve to a real proficiency-dict key)."""
    for items in packs.values():
        for item in items:
            item_id = item.get("_id")
            if not item_id:
                continue
            proficiencies = item.get("system", {}).get("subfeatures", {}).get("proficiencies")
            if not isinstance(proficiencies, dict):
                continue
            for prof_key, detail in proficiencies.items():
                if not isinstance(detail, dict) or "rank" not in detail:
                    continue
                conn.execute(
                    "INSERT INTO item_proficiency_grants (entry_id, key, rank) VALUES (?, ?, ?)",
                    (item_id, prof_key, detail["rank"]),
                )


def _insert_prerequisites(conn: sqlite3.Connection, packs: dict[str, list[dict]]) -> None:
    name_index = build_name_index(packs)
    parser = PrerequisiteParser.load(name_index, build_vocabulary(packs), build_subclass_options(packs))
    corrections = load_corrections()
    upstream: dict[str, list[str]] = {}
    for item in packs.get("feats", []):
        item_id = item.get("_id")
        slug = item.get("system", {}).get("slug")
        correction = corrections.get(slug, {})
        prereqs = item.get("system", {}).get("prerequisites", {}).get("value", [])
        traits = item.get("system", {}).get("traits", {}).get("value", [])
        for p in prereqs:
            raw_text = p.get("value", "").strip()
            if not raw_text:
                continue
            if correction:
                upstream.setdefault(slug, []).append(raw_text)
                if raw_text in correction.get("remove", ()):
                    continue
            result = correction.get("replace", {}).get(raw_text) or parser.parse(raw_text, traits)
            conn.execute(
                "INSERT INTO prerequisites (entry_id, raw_text, kind, structured) VALUES (?, ?, ?, ?)",
                (
                    item_id,
                    raw_text,
                    result["kind"],
                    json.dumps(result["structured"]) if result["structured"] is not None else None,
                ),
            )
    for finding in outdated_corrections(corrections, upstream):
        print(f"  check prerequisite corrections: {finding}")


def _insert_class_progression(conn: sqlite3.Connection, packs: dict[str, list[dict]]) -> None:
    for cls in packs.get("classes", []):
        system = cls.get("system", {})
        slug = system.get("slug") or cls.get("name", "").lower().replace(" ", "-")
        granted = [
            {"level": v.get("level"), "name": v.get("name"), "uuid": v.get("uuid")}
            for v in system.get("items", {}).values()
        ]

        def levels(key: str) -> list[int]:
            return system.get(key, {}).get("value", [])

        saving_throws = system.get("savingThrows", {}) or {}
        trained_skills_raw = system.get("trainedSkills", {}) or {}
        attacks = system.get("attacks", {}) or {}
        defenses = system.get("defenses", {}) or {}

        trained_skills = {
            "additional": trained_skills_raw.get("additional", 0),
            "fixed": trained_skills_raw.get("value", []),
            "custom_lore": trained_skills_raw.get("custom"),
        }

        conn.execute(
            "INSERT OR REPLACE INTO class_progression "
            "(class_slug, class_feat_levels, ancestry_feat_levels, general_feat_levels, "
            " skill_feat_levels, skill_increase_levels, granted_items, key_ability, "
            " hp, perception_rank, fortitude_rank, reflex_rank, will_rank, class_dc_rank, "
            " trained_skills, attacks, defenses) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                slug,
                json.dumps(levels("classFeatLevels")),
                json.dumps(levels("ancestryFeatLevels")),
                json.dumps(levels("generalFeatLevels")),
                json.dumps(levels("skillFeatLevels")),
                json.dumps(levels("skillIncreaseLevels")),
                json.dumps(granted),
                json.dumps(system.get("keyAbility", {}).get("value", [])),
                system.get("hp"),
                system.get("perception"),
                saving_throws.get("fortitude"),
                saving_throws.get("reflex"),
                saving_throws.get("will"),
                system.get("classDC"),
                json.dumps(trained_skills),
                json.dumps(attacks),
                json.dumps(defenses),
            ),
        )


class _TableExtractor(HTMLParser):
    """Collects every `<table>...</table>` block in a chunk of HTML into
    `{"header": [str, ...], "rows": [[str, ...], ...]}`, using the stdlib
    parser rather than regex since journal page HTML is real (if simple)
    markup, not a shape worth hand-rolling a brittle pattern for. Only
    `<thead>` cells become the header; a footnote row using a single wide
    `<td colspan=...>` cell (seen on e.g. the Wizard page, for the
    Archwizard's Spellcraft note) naturally produces a short row rather
    than one cell per column, which the caller filters on."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[dict[str, list]] = []
        self._in_thead = False
        self._in_cell = False
        self._cell_text: list[str] = []
        self._current_row: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "table":
            self.tables.append({"header": [], "rows": []})
        elif tag == "thead" and self.tables:
            self._in_thead = True
        elif tag == "tbody" and self.tables:
            self._in_thead = False
        elif tag == "tr" and self.tables:
            self._current_row = []
        elif tag in ("td", "th") and self.tables:
            self._in_cell = True
            self._cell_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "thead":
            self._in_thead = False
        elif tag == "tr" and self.tables:
            if self._in_thead:
                self.tables[-1]["header"] = self._current_row
            else:
                self.tables[-1]["rows"].append(self._current_row)
            self._current_row = []
        elif tag in ("td", "th") and self._in_cell:
            self._current_row.append("".join(self._cell_text).strip())
            self._in_cell = False

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cell_text.append(data)


_SPELL_RANK_COLUMNS = [str(n) for n in range(1, 11)]


def _parse_spell_slot_table(html: str) -> dict[int, dict[str, Any]] | None:
    """Finds the "Spells per Day" table in a class journal page's HTML --
    the one whose header row includes "Cantrips" (every class page also has
    an unrelated "Class Features" table, which this skips) -- and parses it
    into `{level: {"cantrips": count, "1": slots, ..., "10": slots}}`.
    Returns None if the page has no such table (a non-caster class)."""
    parser = _TableExtractor()
    parser.feed(html)
    for table in parser.tables:
        header = table["header"]
        if "Cantrips" not in header:
            continue
        # header is ["Your Level", "Cantrips", "1st", "2nd", ...] -- the
        # first two columns are fixed, the rest map 1:1 onto rank numbers
        # in order (however many ranks this class's table goes up to).
        col_keys = ["cantrips"] + _SPELL_RANK_COLUMNS[: len(header) - 2]
        progression: dict[int, dict[str, Any]] = {}
        for row in table["rows"]:
            if not row or not row[0].isdigit():
                # Not a level row -- either empty or a footnote (single wide
                # colspan cell whose text doesn't start with a bare level
                # number).
                continue
            level = int(row[0])
            slots: dict[str, Any] = {}
            for key, cell in zip(col_keys, row[1:]):
                # "3", "1*", "1*†", or an animist's "2+1": slots of their own,
                # then those of their apparitions.
                match = re.match(r"(\d+)(?:\+(\d+))?", cell)
                if not match:
                    continue
                own, apparition = (int(n or 0) for n in match.groups())
                if key == "10":
                    # Every 19th-level feature that gives this slot gives "a
                    # single 10th-rank spell slot"; the journal's psychic has 2
                    # at 20th, where the published table has 1 (AoN
                    # Classes.aspx?ID=68).
                    own = min(own, 1)
                if own:
                    slots[key] = own
                if apparition:
                    slots.setdefault("apparition", {})[key] = apparition
            progression[level] = slots
        return progression
    return None


def _insert_class_spell_progression(conn: sqlite3.Connection, data_dir: Path) -> None:
    """Reads the "Spells per Day" table off each caster class's own page in
    the "Classes" journal (see `class_spell_slots`' schema comment for why
    -- no compendium item anywhere carries this as structured data; the
    class item's own `system.spellcasting` is just a starting-proficiency
    rank integer). Auto-detects which class pages have the table rather
    than hardcoding a class list, so a newly-added caster class in a future
    release picks this up without a code change. Must run after
    `_insert_entries` so each page's real slug can be resolved from
    `entries` rather than naively derived."""
    journals_path = data_dir / "packs" / "journals.json"
    try:
        journals = json.loads(journals_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return
    classes_journal = next((j for j in journals if j.get("name") == "Classes"), None)
    if not classes_journal:
        return

    for page in classes_journal.get("pages", []):
        name = page.get("name", "")
        if not name:
            continue
        content = page.get("text", {}).get("content", "")
        progression = _parse_spell_slot_table(content)
        if not progression:
            continue
        row = conn.execute(
            "SELECT slug FROM entries WHERE pack = 'classes' AND name = ? COLLATE NOCASE", (name,)
        ).fetchone()
        if not row:
            continue
        slug = row[0]
        if slug in _CUMULATIVE_SLOT_CLASSES:
            progression = _remaster_slot_table()
            print(
                f"  {slug}: upstream 'Spells per Day' table is pre-Remaster; "
                f"using the published Remaster table instead"
            )
        for level, slots in progression.items():
            conn.execute(
                "INSERT OR REPLACE INTO class_spell_slots (class_slug, level, slots) VALUES (?, ?, ?)",
                (slug, level, json.dumps(slots)),
            )
    _check_slot_monotonicity(conn)


# The `foundryvtt/pf2e` "Classes" journal still carries the pre-Remaster
# Secrets of Magic tables for these two, in which a rank's slots *drop away*
# as you level (the magus's level-5 row reads "- | 2 | 2"). The remastered
# versions -- Impossible Magic pg. 9 (Magus) and pg. 63 (Summoner) -- are
# cumulative. Both classes share one table, so one reconstruction serves both.
_CUMULATIVE_SLOT_CLASSES = {"magus", "summoner"}


def _remaster_slot_table() -> dict[int, dict[str, int]]:
    """The Magus/Summoner "Spells per Day" table as published in the Remaster:
    5 cantrips at every level, a new spell rank every odd level to a maximum
    of 9th, 2 slots of every rank you have -- except a newly gained rank,
    which starts at 1 and reaches 2 the following level.

    Reconstructed rather than transcribed because the two are identical and
    the rule generating them is short; the checkpoints in `_SLOT_CHECKPOINTS`
    are taken verbatim from the published table and assert that it matches.
    """
    table: dict[int, dict[str, int]] = {}
    for level in range(1, 21):
        highest = min((level + 1) // 2, 9)
        slots = {"cantrips": 5}
        for rank in range(1, highest + 1):
            # A rank is gained at level (2 * rank - 1) and holds 1 slot for
            # that level only.
            slots[str(rank)] = 1 if level == 2 * rank - 1 else 2
        table[level] = slots
    for level, expected in _SLOT_CHECKPOINTS.items():
        got = {k: v for k, v in table[level].items() if k != "cantrips"}
        if got != expected:
            raise AssertionError(f"Remaster slot table wrong at level {level}: {got} != {expected}")
    return table


# Rows copied off the published table, used to prove the reconstruction above.
_SLOT_CHECKPOINTS = {
    1: {"1": 1},
    5: {"1": 2, "2": 2, "3": 1},
    6: {"1": 2, "2": 2, "3": 2},
    17: {str(r): 2 for r in range(1, 9)} | {"9": 1},
    20: {str(r): 2 for r in range(1, 10)},
}


def _flat_slots(slots: dict[str, Any]) -> dict[str, int]:
    """A slot row with an animist's apparition slots beside their own."""
    apparition = {f"{k} (apparition)": v for k, v in slots.get("apparition", {}).items()}
    return {k: v for k, v in slots.items() if k != "apparition"} | apparition


def _check_slot_monotonicity(conn: sqlite3.Connection) -> None:
    """No PF2e class loses spell slots as it levels, so a rank whose count
    goes *down* between consecutive levels means the parsed table is wrong or
    stale -- which is exactly how the pre-Remaster Magus/Summoner tables got
    ingested and then rationalised in a docstring as those classes having a
    "non-monotonic progression". Nothing about the anomaly needed an external
    source to spot; it contradicts itself. Loud, not fatal: a future class
    could in principle break the assumption, and an ingestion that refuses to
    finish would be worse than one that says what it doubts."""
    rows: dict[str, dict[int, dict]] = {}
    for slug, level, slots in conn.execute("SELECT class_slug, level, slots FROM class_spell_slots"):
        rows.setdefault(slug, {})[level] = json.loads(slots)
    for slug, levels in sorted(rows.items()):
        for level in sorted(levels)[1:]:
            previous, current = _flat_slots(levels.get(level - 1, {})), _flat_slots(levels[level])
            dropped = [
                f"rank {k} {v}->{current.get(k, 0)}"
                for k, v in previous.items()
                if not k.startswith("cantrips") and current.get(k, 0) < v
            ]
            if dropped:
                print(
                    f"  WARNING: {slug}'s spell slots decrease at level "
                    f"{level} ({'; '.join(dropped)}) -- no class loses "
                    f"slots on level-up, so this table is probably stale"
                )


_UUID_LINK_RE = re.compile(r"@UUID\[([^\]]+)\]\{([^}]*)\}")

# The 16 core skills, plus the table's generic "Lore" row -- which is a row for
# the Lore skill in general, not for any one of the unbounded set of named Lore
# subskills a character can be trained in.
_SKILL_ACTION_SKILLS = _KNOWN_SKILLS | {"lore"}

# Corrections applied to the "Skill Actions" table as parsed, keyed by
# (action name, skill). Both entries below are the same upstream copy-paste:
# Borrow an Arcane Spell is repeated verbatim into the Occultism and Religion
# rows, but the action is arcane-only by its own text ("If you're an arcane
# spellcaster who prepares from a spellbook..."), and Player Core lists it
# under Arcana alone. Kept as a named exclusion rather than fixed in the
# journal-parsing code so that it stays visible and reversible: if a future
# foundryvtt/pf2e release fixes the table, dropping this set is the whole
# change. Nothing else in the table needed correcting -- notably Crafting's
# Identify Alchemy, which looks pre-Remaster but is genuinely still a Player
# Core Crafting action.
_SKILL_ACTION_EXCLUSIONS = {
    ("Borrow an Arcane Spell", "occultism"),
    ("Borrow an Arcane Spell", "religion"),
}


def _read_skill_actions_page(data_dir: Path) -> list[tuple[str, str, str]]:
    """The (action id, skill, 'untrained' | 'trained') links in the "GM Screen"
    journal's "Skill Actions" page. The page is one table, one row per skill,
    whose "Untrained Actions" and "Trained Actions" cells hold @UUID links to
    items in the `actions` pack.

    Only the skill and the trained/untrained gate are taken from the page. Its
    superscript markers for exploration/downtime are deliberately ignored: the
    same fact is already on each action item as an `exploration` or `downtime`
    trait, which is structured data rather than a footnote letter, and reading
    it from there avoids having to tell a footnote 'D' apart from an action
    glyph in the same cell."""
    try:
        journals = json.loads((data_dir / "packs" / "journals.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    gm_screen = next((j for j in journals if j.get("name") == "GM Screen"), {})
    page = next((p for p in gm_screen.get("pages", []) if p.get("name") == "Skill Actions"), {})

    parser = _TableExtractor()
    parser.feed(page.get("text", {}).get("content", ""))
    table = next((t for t in parser.tables if "Trained Actions" in t["header"]), None)
    if table is None:
        return []
    columns = {name: i for i, name in enumerate(table["header"])}
    skill_col = columns.get("Skill")
    gated = [(columns.get("Untrained Actions"), "untrained"), (columns.get("Trained Actions"), "trained")]

    links = []
    for row in table["rows"]:
        if skill_col is None or len(row) <= skill_col:
            continue
        skill = row[skill_col].strip().lower()
        # The legend under the table is a single wide colspan cell, so it
        # arrives as a short row whose "skill" is the footnote prose.
        if not skill or skill not in _SKILL_ACTION_SKILLS:
            continue
        for col, proficiency in gated:
            if col is None or len(row) <= col:
                continue
            for uuid, name in _UUID_LINK_RE.findall(row[col]):
                action_id = _resolve_uuid_to_id(uuid)
                if action_id and (name.strip(), skill) not in _SKILL_ACTION_EXCLUSIONS:
                    links.append((action_id, skill, proficiency))
    return links


def _insert_skill_actions(conn: sqlite3.Connection, data_dir: Path) -> None:
    """Fills `skill_actions` from the "Skill Actions" journal page (see that
    table's schema comment for why it is the source), then adds the skill
    actions in `skill_actions_audit.json` that the page lacks, and reports
    whatever `_audit_skill_actions` finds.

    Must run after `_insert_entries` -- every referenced action is resolved
    against `entries` and skipped if absent, so a link into a pack this project
    excludes on licensing grounds can't produce a dangling row."""
    for action_id, skill, proficiency in _read_skill_actions_page(data_dir):
        conn.execute(
            "INSERT OR REPLACE INTO skill_actions (action_id, skill, min_proficiency) "
            "SELECT id, ?, ? FROM entries WHERE id = ? AND type = 'action'",
            (skill, proficiency, action_id),
        )
    supplement = json.loads(SKILL_ACTIONS_AUDIT_PATH.read_text())["supplement"]
    for name, action in supplement.items():
        for skill in action["skills"]:
            # OR IGNORE: once the page has the action, the page's row stands.
            conn.execute(
                "INSERT OR IGNORE INTO skill_actions (action_id, skill, min_proficiency) "
                "SELECT id, ?, ? FROM entries WHERE name = ? AND pack = 'actions'",
                (skill, action["min_proficiency"], name),
            )
    count = conn.execute("SELECT COUNT(*) FROM skill_actions").fetchone()[0]
    print(f"Linked {count} skill/action pairs from the Skill Actions table")
    for finding in _audit_skill_actions(conn):
        print(f"  check skill actions: {finding}")


def _audit_skill_actions(conn: sqlite3.Connection) -> list[str]:
    """What in `skill_actions` differs from the pairs checked against Archives
    of Nethys (`skill_actions_audit.json`), and which actions look like skill
    actions but aren't linked. Empty when there is nothing to look at.

    The second part relies on foundryvtt/pf2e filing its skill actions in one
    folder of the `actions` pack, so it can't see one filed elsewhere (Tap Ley
    Line is under the ley line subsystem). The folder is taken to be the one
    most linked actions are in, since `entries` has folder ids and not names."""
    audit = json.loads(SKILL_ACTIONS_AUDIT_PATH.read_text())
    expected = {
        (name, skill): gate
        for skill, page in audit["audited"].items()
        for gate in ("untrained", "trained")
        for name in page[gate]
    }
    for name, action in audit["supplement"].items():
        expected |= {(name, skill): action["min_proficiency"] for skill in action["skills"]}
    linked = {
        (name, skill): gate
        for name, skill, gate in conn.execute(
            "SELECT e.name, sa.skill, sa.min_proficiency FROM skill_actions sa "
            "JOIN entries e ON e.id = sa.action_id"
        )
    }

    findings = []
    for name, skill in sorted(expected.keys() | linked.keys()):
        want, got = expected.get((name, skill)), linked.get((name, skill))
        if got is None:
            findings.append(f"{name} ({skill}, {want}) is missing")
        elif want is None:
            findings.append(f"{name} ({skill}, {got}) is new and unaudited")
        elif got != want:
            findings.append(f"{name} ({skill}) is {got}, audited as {want}")

    folder_mates = conn.execute(
        "SELECT name FROM entries WHERE pack = 'actions' "
        "AND id NOT IN (SELECT action_id FROM skill_actions) "
        "AND json_extract(raw_json, '$.folder') = ("
        "  SELECT json_extract(e.raw_json, '$.folder') FROM skill_actions sa "
        "  JOIN entries e ON e.id = sa.action_id GROUP BY 1 ORDER BY COUNT(*) DESC LIMIT 1"
        ") ORDER BY name"
    )
    findings += [
        f"{name} is filed with the skill actions but not linked to a skill"
        for (name,) in folder_mates
        if name not in audit["not_skill_actions"]
    ]
    return findings


# "Additional Feats:", "Additional Feats: 4th" (the first level inside the same
# <strong>) and "Additional Feats (Thrune): 4th" (one list per house) all occur.
_ADDITIONAL_FEATS_PARA_RE = re.compile(
    r"<p>\s*<strong>\s*Additional Feats\s*(?:\(([^)]*)\))?(.*?)</p>", re.S
)
_ADDITIONAL_FEATS_TOKEN_RE = re.compile(
    r"@UUID\[Compendium\.pf2e\.(?P<pack>[\w-]+)\.Item\.(?P<ref>[^\]]+)\](?:\{(?P<label>[^}]*)\})?"
    r"|\b(?P<level>\d+)(?:st|nd|rd|th)\b"
    r"|\((?P<note>(?:@UUID\[[^\]]*\](?:\{[^}]*\})?|[^()])*)\)"
    r"|(?P<end>\.)"
    r"|(?P<name>[A-Z][^,;.@(<]*)"
)
_UUID_LABEL_RE = re.compile(r"@UUID\[[^\]]*\]\{([^}]*)\}")
# "You can take feats in the loremaster's additional feats entry even if you
# don't meet the Enigma Muse prerequisite" (Loremaster Dedication).
_ADDITIONAL_FEATS_WAIVER_RE = re.compile(
    r"additional feats entry even if you don't meet the (?:@UUID\[[^\]]*\]\{)?([^}.]+?)\}? prerequisite"
)


def _parse_additional_feats(content: str) -> list[dict]:
    """The feats listed in an archetype page's "Additional Feats" paragraphs,
    as {level, id, name, note}. `id` is None for a feat the page names without
    linking, `level` is None where the page prints none, and `note` is the
    page's own limit on the pick: a parenthetical after the feat ("Heal
    Companion and Magic Hide only") or the house a list belongs to."""
    found: list[dict] = []
    for group, body in _ADDITIONAL_FEATS_PARA_RE.findall(content):
        level: int | None = None
        for token in _ADDITIONAL_FEATS_TOKEN_RE.finditer(re.sub(r"<[^>]+>", " ", body)):
            if token["level"]:
                level = int(token["level"])
            elif token["pack"] == "feats-srd":
                found.append(
                    {
                        "level": level,
                        "id": token["ref"],
                        "name": (token["label"] or token["ref"]).strip(),
                        "note": group or None,
                    }
                )
            elif token["note"] and found:
                note = _UUID_LABEL_RE.sub(r"\1", token["note"]).strip()
                found[-1]["note"] = f"{group}: {note}" if group else note
            elif token["name"]:
                if level is None:
                    break  # prose rather than a list (Living Vessel)
                found.append(
                    {"level": level, "id": None, "name": token["name"].strip(), "note": group or None}
                )
            elif token["end"]:
                break  # a sentence about the list follows it (Beastmaster)
    return found


# A feat an archetype page shows as its own: a heading that links it or, on the
# pages upstream has converted (41 by 8.7.0, some 35 more in 8.7.2), an embed
# that draws its own heading.
# An embed without `header=true` is the text under a heading of the first form.
_FEAT_HEADING_RE = re.compile(
    r"(?:<h\d[^>]*>\s*@UUID\[|@Embed\[(?=[^\]]*\bheader=true\b))"
    r"Compendium\.pf2e\.feats-srd\.Item\.([^\]]+?)(?: inline\b[^\]]*)?\]"
)


def _insert_archetype_feats(conn: sqlite3.Connection, archetype: str, dedication_id: str | None, content: str) -> int:
    """Records the archetype feats an archetype's page has a heading for into
    `archetype_feats`; returns how many. The headings without the archetype
    trait are other things: Hellknight order benefits, the new fighter feats
    printed with Warrior of Legend, mythic destinies."""
    count = 0
    for ref in _FEAT_HEADING_RE.findall(content):
        # As in the additional feats, some links hold a name in place of an id.
        row = conn.execute(
            "SELECT id, traits FROM entries WHERE pack = 'feats' AND (id = ? OR name = ?)", (ref, ref)
        ).fetchone()
        if row and "archetype" in json.loads(row[1] or "[]"):
            conn.execute(
                "INSERT OR REPLACE INTO archetype_feats (archetype, dedication_id, feat_id) VALUES (?, ?, ?)",
                (archetype, dedication_id, row[0]),
            )
            count += 1
    return count


def _insert_archetype_additional_feats(conn: sqlite3.Connection, data_dir: Path) -> None:
    """Reads each page of the "Archetypes" journal for its "Additional Feats"
    list into `archetype_additional_feats` (see that table's schema comment),
    then adds the lists in `additional_feats_supplement.json`, which the
    journal lacks. The feats each page shows as its own go into
    `archetype_feats` in the same pass.

    A feat is resolved by its id first, falling back to its name (some data
    names the feat where the id belongs, and some feats aren't linked at all)
    -- preferring the Remaster entry when legacy and Remaster feats share a
    name. One that resolves to neither is logged and skipped rather than
    failing ingestion.

    Must run after `_insert_entries`."""
    journals_path = data_dir / "packs" / "journals.json"
    try:
        journals = json.loads(journals_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return
    archetypes = next((j for j in journals if j.get("name") == "Archetypes"), None)
    if not archetypes:
        return
    supplement = json.loads(ADDITIONAL_FEATS_SUPPLEMENT_PATH.read_text())["archetypes"]

    inserted = own = 0
    unresolved: list[str] = []
    without_feats: list[str] = []
    for page in archetypes.get("pages", []):
        archetype = page.get("name", "")
        content = page.get("text", {}).get("content", "")
        listed = _parse_additional_feats(content)
        for level, names in supplement.get(archetype, {}).get("feats", {}).items():
            listed += [{"level": int(level), "id": None, "name": n, "note": None} for n in names]
        if not archetype:
            continue
        dedication_id = _archetype_dedication_id(conn, archetype, content)
        count = _insert_archetype_feats(conn, archetype, dedication_id, content)
        if dedication_id and not count:
            without_feats.append(archetype)
        own += count
        waiver = _ADDITIONAL_FEATS_WAIVER_RE.search(content)
        for feat in listed:
            row = conn.execute(
                "SELECT id, name, level FROM entries WHERE id = ? AND pack = 'feats'", (feat["id"],)
            ).fetchone() or conn.execute(
                "SELECT id, name, level FROM entries WHERE pack = 'feats' AND name = ? "
                "ORDER BY COALESCE(is_remaster, 0) DESC, id LIMIT 1",
                (feat["name"],),
            ).fetchone()
            if row is None:
                unresolved.append(f"{archetype}: {feat['name']}")
                continue
            conn.execute(
                "INSERT OR REPLACE INTO archetype_additional_feats "
                "(archetype, dedication_id, feat_id, feat_name, level, note, waived_prerequisite) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    archetype,
                    dedication_id,
                    row[0],
                    row[1],
                    # Runelord's list prints no level, so the feat keeps its own.
                    feat["level"] if feat["level"] is not None else row[2],
                    feat["note"],
                    waiver.group(1) if waiver else None,
                ),
            )
            inserted += 1
    print(f"Linked {own} archetype feats and {inserted} additional-feat rows")
    for item in unresolved:
        print(f"  unresolved additional feat: {item}")
    for item in without_feats:
        print(f"  no feats read from the page of archetype: {item}")


def _archetype_dedication_id(conn: sqlite3.Connection, archetype: str, content: str) -> str | None:
    """The dedication feat that opens an archetype: "<archetype> Dedication",
    or the first dedication its page shows when it is named otherwise
    (Seneschal's is Seneschal Witch Dedication)."""
    name = archetype.removesuffix(" (Class Archetype)") + " Dedication"
    row = conn.execute("SELECT id FROM entries WHERE pack = 'feats' AND name = ?", (name,)).fetchone()
    if row:
        return row[0]
    for feat_id in re.findall(r"Compendium\.pf2e\.feats-srd\.Item\.(\w+)", content):
        row = conn.execute("SELECT traits FROM entries WHERE id = ?", (feat_id,)).fetchone()
        if row and "dedication" in json.loads(row[0] or "[]"):
            return feat_id
    return None


_DOMAIN_SPELL_RE = re.compile(
    r"<strong>\s*(Advanced )?Domain Spell\s*:?\s*</strong>\s*:?\s*@UUID\[Compendium\.pf2e\.spells-srd\.Item\.([^\]]+)\]"
)
_DOMAIN_LABEL = "PF2E.Item.Deity.Domain."


def _insert_domains(conn: sqlite3.Connection, data_dir: Path, localization: dict[str, str]) -> None:
    """Fills `domain_spells` from the "Domains" journal, which has a page per
    domain that links its two spells, plus `domain_spells_supplement.json`, and
    `deity_domains` from each deity's own lists.

    A deity's lists have keys rather than names, and three of them kept the key
    of the name before the Remaster: `delirium` is the disorientation domain,
    `void` is nothingness, `wyrmkin` is dragon. Upstream's own labels for the
    keys say so. Must run after `_insert_entries`."""
    try:
        journals = json.loads((data_dir / "packs" / "journals.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return
    journal = next((j for j in journals if j.get("name") == "Domains"), {})
    spells = [
        (page["name"].removesuffix(" Domain"), "advanced" if advanced else "initial", ref, None)
        for page in journal.get("pages", [])
        for advanced, ref in _DOMAIN_SPELL_RE.findall(page.get("text", {}).get("content", ""))
    ]
    supplement = json.loads(DOMAIN_SPELLS_SUPPLEMENT_PATH.read_text())
    spells += [
        (domain, kind, name, variant)
        for variant in ("apocryphal", "legacy")
        for domain, by_kind in supplement[variant].items()
        for kind, name in by_kind.items()
    ]
    for domain, kind, ref, variant in spells:
        row = conn.execute("SELECT id FROM entries WHERE pack = 'spells' AND (id = ? OR name = ?)", (ref, ref)).fetchone()
        if row is None:
            print(f"  unresolved {kind} spell of the {domain} domain: {ref}")
            continue
        conn.execute(
            "INSERT OR IGNORE INTO domain_spells (domain, kind, spell_id, variant) VALUES (?, ?, ?, ?)",
            (_slugify(domain), kind, row[0], variant),
        )
    known = {domain for (domain,) in conn.execute("SELECT domain FROM domain_spells")}

    labels = {
        key.removeprefix(_DOMAIN_LABEL).removesuffix(".Label").lower(): _slugify(label)
        for key, label in localization.items() if key.startswith(_DOMAIN_LABEL) and key.endswith(".Label")
    }
    unknown = set()
    for deity_id, raw in conn.execute("SELECT id, raw_json FROM entries WHERE pack = 'deities'").fetchall():
        for list_, domains in (json.loads(raw)["system"].get("domains") or {}).items():
            for key in domains:
                domain = labels.get(key, key)
                if domain not in known:
                    unknown.add(key)
                conn.execute("INSERT OR IGNORE INTO deity_domains VALUES (?, ?, ?)", (deity_id, domain, list_))
    print(f"Linked {len(known)} domains with their spells")
    for key in sorted(unknown):
        print(f"  a deity has a domain without spells: {key}")


def _insert_ancestry_boosts(conn: sqlite3.Connection, packs: dict[str, list[dict]]) -> None:
    for anc in packs.get("ancestries", []):
        system = anc.get("system", {})
        slug = system.get("slug") or anc.get("name", "").lower().replace(" ", "-")
        conn.execute(
            "INSERT OR REPLACE INTO ancestry_boosts (ancestry_slug, hp, size, boosts, flaws, vision) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                slug,
                system.get("hp"),
                system.get("size"),
                json.dumps(system.get("boosts", {})),
                json.dumps(system.get("flaws", {})),
                system.get("vision"),
            ),
        )


def _insert_background_boosts(conn: sqlite3.Connection, packs: dict[str, list[dict]]) -> None:
    for bg in packs.get("backgrounds", []):
        system = bg.get("system", {})
        slug = system.get("slug") or bg.get("name", "").lower().replace(" ", "-")
        trained_skills_raw = system.get("trainedSkills", {}) or {}
        trained_skills = {
            "fixed": trained_skills_raw.get("value", []),
            "lore": trained_skills_raw.get("lore", []),
        }
        granted = [
            {"level": v.get("level"), "name": v.get("name"), "uuid": v.get("uuid")}
            for v in system.get("items", {}).values()
        ]
        conn.execute(
            "INSERT OR REPLACE INTO background_boosts "
            "(background_slug, boosts, trained_skills, granted_items) VALUES (?, ?, ?, ?)",
            (
                slug,
                json.dumps(system.get("boosts", {})),
                json.dumps(trained_skills),
                json.dumps(granted),
            ),
        )


def _insert_pfs_adventures(conn: sqlite3.Connection) -> None:
    """Populate the Organized Play adventure index from PathfinderWiki.

    This is the one ingestion step that reads from somewhere other than the
    foundryvtt/pf2e release, so it is also the one step that can fail while the
    rest of the data is perfectly good. A wiki outage should not cost the user a
    full re-ingestion of 21,000 rules entries, so a failure here is reported and
    skipped: the chronicle tools degrade to "unknown adventure code" rather than
    the build aborting.
    """
    try:
        adventures = fetch_adventures()
    except Exception as exc:  # noqa: BLE001 -- an index outage must not fail the build
        print(f"  WARNING: PFS adventure index unavailable, skipping: {exc}")
        return

    conn.executemany(
        """INSERT OR REPLACE INTO pfs_adventures
           (code, name, kind, full_title, season, number, tier_low, tier_high,
            series, tags, factions, metaplot, location, author, sanctioned,
            pubcode, release_date, wiki_page)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (
                a.code,
                a.name,
                a.kind,
                a.full_title,
                a.season,
                a.number,
                a.tier_low,
                a.tier_high,
                a.series,
                json.dumps(a.tags),
                json.dumps(a.factions),
                json.dumps(a.metaplot),
                a.location,
                a.author,
                a.sanctioned,
                a.pubcode,
                a.release_date,
                a.wiki_page,
            )
            for a in adventures
        ],
    )
    kinds = Counter(a.kind for a in adventures)
    summary = ", ".join(f"{n} {k}s" for k, n in sorted(kinds.items()))
    print(f"  PFS adventure index: {len(adventures)} adventures ({summary})")


def _report_changes(old_db: Path, new_conn: sqlite3.Connection) -> None:
    """Lightweight changelog: entry-count deltas per pack, for user visibility
    into what a refresh actually changed. Not a full diff -- just enough to
    say "this refresh touched N feats" rather than staying silent."""
    if not old_db.exists():
        print("No previous database found -- this is the first ingestion run.")
        return
    old_conn = sqlite3.connect(old_db)
    old_counts = dict(old_conn.execute("SELECT pack, COUNT(*) FROM entries GROUP BY pack"))
    new_counts = dict(new_conn.execute("SELECT pack, COUNT(*) FROM entries GROUP BY pack"))
    old_conn.close()

    changed = False
    for pack in sorted(set(old_counts) | set(new_counts)):
        old_n, new_n = old_counts.get(pack, 0), new_counts.get(pack, 0)
        if old_n != new_n:
            changed = True
            print(f"  {pack}: {old_n} -> {new_n} ({new_n - old_n:+d})")
    if not changed:
        print(
            "  No entry-count changes since last ingestion (content may still have been "
            "edited/errata'd in place -- this is a count-level check only)."
        )


def build_database(output_path: Path, cache_dir: Path) -> None:
    release = get_latest_release()
    print(f"Latest foundryvtt/pf2e release: {release.tag}")
    data_dir = download_and_extract(release, cache_dir)
    packs = _load_packs(data_dir)
    _add_supplement(packs)
    print(f"Loaded {len(packs)} packs, {sum(len(v) for v in packs.values())} total entries")

    config_lookups = _load_config_pf2e_lookups(release.tag, cache_dir)
    print(f"Resolved {len(config_lookups)} CONFIG.PF2E lookups from source: {sorted(config_lookups)}")
    localization = _load_localization_dict(release.tag, cache_dir)
    print(f"Resolved {len(localization)} localization keys from source")

    tmp_path = output_path.with_suffix(".tmp.sqlite")
    tmp_path.unlink(missing_ok=True)
    conn = sqlite3.connect(tmp_path)
    conn.executescript(SCHEMA_PATH.read_text())

    _insert_entries(conn, packs)
    _insert_variant_rules(conn, data_dir)
    _insert_item_grants_and_choices(conn, packs, config_lookups, localization)
    _insert_item_proficiency_grants(conn, packs)
    _insert_prerequisites(conn, packs)
    _insert_class_progression(conn, packs)
    _insert_class_spell_progression(conn, data_dir)
    _insert_skill_actions(conn, data_dir)
    _insert_archetype_additional_feats(conn, data_dir)
    _insert_domains(conn, data_dir, localization)
    _insert_ancestry_boosts(conn, packs)
    _insert_background_boosts(conn, packs)
    _insert_pfs_adventures(conn)

    action_font_bytes = fetch_source_bytes(release.tag, "static/fonts/pathfinder-2e-actions.woff2", cache_dir)
    if action_font_bytes:
        font_b64 = base64.b64encode(action_font_bytes).decode("ascii")
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('actions_font_woff2_b64', ?)", (font_b64,))
        print("Fetched action font (pathfinder-2e-actions.woff2) from source")

    conn.execute("INSERT OR REPLACE INTO meta VALUES ('data_version', ?)", (release.tag,))
    conn.execute(
        "INSERT OR REPLACE INTO meta VALUES ('ingested_at', ?)",
        (datetime.now(timezone.utc).isoformat(),),
    )
    conn.commit()

    print("Changes since last ingestion:")
    _report_changes(output_path, conn)
    conn.close()

    tmp_path.replace(output_path)
    print(f"Database ready at {output_path} (data_version={release.tag})")

    pruned = prune_cache(cache_dir, release.tag)
    if pruned:
        print(f"Pruned {len(pruned)} superseded release(s) from {cache_dir}: {', '.join(sorted(pruned))}")


if __name__ == "__main__":
    output = default_db_path()
    output.parent.mkdir(parents=True, exist_ok=True)
    cache = default_cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    build_database(output, cache)
