"""Replaying a build plan into a character's state at a given level.

This is what makes the plan authoritative rather than decorative. A character
file records the *choices* made at each level and nothing about their
consequences; `at_level` walks levels 1 through N applying them, and produces
the Pathbuilder-shaped dict that every existing consumer in this server --
`calculate_derived_stats`, `validate_build`, the sheet renderer -- already
understands. Asking for a character at 3rd level and at 20th is the same
operation, which is why the per-level snapshot export files are no longer
needed.

Where each number comes from
----------------------------
Very little of a character's state is recorded anywhere; almost all of it is
looked up and accumulated:

- **Attributes** replay the boost entries in source order. A boost adds 1 to a
  modifier, except that it adds 2 to a score below 18, so the running total
  decides what a later boost in the same batch is worth -- which is why order
  is recorded rather than a set. An invested apex item's bonus comes on top of
  the result (`apex`).
- **Proficiency ranks** start from the class's level-1 baseline
  (`class_progression`'s `*_rank`, `attacks`, `defenses`, and -- for a caster --
  the class item's own `system.spellcasting` starting rank, via
  `_class_baseline`) and are raised by class features granted along the way,
  automatic or chosen alike. Those bumps come from `item_proficiency_grants`,
  which carries a row per rank a feature confers -- a class's "Fortitude
  Expertise" at 3rd, "Expert Spellcaster" at 7th, and so on. 287 of the 556
  granted class features carry such rows; the rest grant no proficiency and
  correctly contribute nothing -- except a handful whose real content Foundry
  resolves at runtime rather than storing as data at all: Cleric's Doctrine
  chain and Alchemist's Research Field chain each grant a *placeholder*
  feature with empty rules, the actual grant living on a concrete,
  subclass-specific variant selected by an actor flag. `_resolve_dynamic_feature`
  follows that indirection using the chosen subclass's own recorded override,
  so a Warpriest's martial-weapon training at 3rd (say) is derived rather than
  silently absent. A **chosen** feat's grants apply the same way an automatic
  feature's do (`_chosen_feat_features`) -- this is the only path a multiclass
  archetype's spellcasting proficiency schedule has: a dedication feat grants
  trained, and separately-chosen "Expert/Master X Spellcasting" feats raise it
  further at their own levels. What a feature gives only some classes, and what
  a subclass option or heritage gives, are rule elements (`_apply_rank_rules`).
- **Skills** come from the class's fixed trained list, the background's, what
  the heritage, class features and subclass options train (`skill_grants`), the
  free picks recorded as `skillTraining`, and one step per `skillIncrease`.
  `_SkillReplay` applies them level by level, so an increase always builds on
  the rank the character has by then.
- **Hit Points** come from the ancestry and class tables, and from the rule
  elements of whatever else the character has (`hit_points`): Toughness, a
  heritage that replaces the ancestry's own, a worn belt.

What cannot be derived, and is stated instead
---------------------------------------------
One gap is handled by declaring the answer rather than pretending to compute
it:

**Feat-granted proficiency.** A dedication that trains "a skill of your choice"
has no structured representation in the rules data, so a character who spent
that grant on Religion has no way to show it. `proficiencyOverrides` in the
character file states such a rank outright, and each entry names the feat that
granted it. `at_level` applies them last -- except a skill's that records its
level, which later skill increases build on -- and reports any that derivation
has since caught up with or contradicts, so the overrides shrink as the data
improves.

A skill that a heritage, background or subclass option leaves to the player is
not guessed either: `_derivation.open_skill_picks` lists each one the plan has
no `skillTraining` choice for.

Everything replayed carries its provenance in the `_derivation` key, which is
stripped from any Pathbuilder export (`to_pathbuilder_export` already discards
underscore-prefixed keys) but is what makes a surprising number explicable.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from typing import Any, Iterable

from . import apex as apex_items
from . import background_skills
from . import casting
from . import class_skills
from . import feat_skill_grants
from . import hit_points
from . import passive_traits
from . import skill_grants
from . import variants
from . import character as ch
from . import pf2e_math as m

#: The sixteen skills, which is a fixed list in the Remaster.
SKILLS = (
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
)

#: Fundamental runes, as slug -> the Pathbuilder field and value they set.
#: Property runes are not here: they stay in the `runes` list, which is where
#: the sheet reads them from.
_POTENCY = {
    "weapon-potency-1": 1,
    "weapon-potency-2": 2,
    "weapon-potency-3": 3,
    "armor-potency-1": 1,
    "armor-potency-2": 2,
    "armor-potency-3": 3,
}
_STRIKING = {"striking": 1, "striking-greater": 2, "striking-major": 3}

#: A graded striking rune's tier has nowhere to live in Pathbuilder's shape:
#: `increasedDice` is a boolean, so collapsing every tier into it made greater
#: and major striking come back out as plain striking -- a die or two of damage
#: lost on the way to the sheet. Pathbuilder itself carries a graded rune by
#: name in the `runes` list alongside the boolean, and so does this.
_STRIKING_NAMES = {"striking-greater": "greater striking", "striking-major": "major striking"}


def _graded_striking(runes: list[str]) -> list[str]:
    """The name of the highest striking rune above plain striking, if any."""
    graded = [r for r in runes if r in _STRIKING_NAMES]
    if not graded:
        return []
    return [_STRIKING_NAMES[max(graded, key=lambda r: _STRIKING[r])]]


_RESILIENT = {
    "resilient": "resilient",
    "resilient-greater": "greater resilient",
    "resilient-major": "major resilient",
}

#: The 16 core skills, as Foundry's own rule-element `selector` spells them --
#: lowercase, no spaces. Used only to recognise a worn item's `FlatModifier`
#: rule as a skill bonus rather than one of the many other things a selector
#: can name (a save, a weapon category, a resistance).
_SKILL_SELECTORS = frozenset(
    {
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
    }
)


def _active_item_flat_modifiers(system: dict[str, Any], active: bool) -> list[dict[str, Any]]:
    """This item's own always-on `FlatModifier`/`item` rule elements, while
    the item is active.

    "Always-on" excludes anything carrying a `predicate` -- Boots of
    Bounding's entry, for instance, carries an *unconditional* +5 to
    `land-speed` alongside a *second*, separate +2 to `athletics` gated
    `predicate: [{"or": ["action:high-jump", "action:long-jump"]}]`. Folding
    that second one into a flat, always-printed total would overstate what
    the character actually rolls on an ordinary Trip or Escape -- it only
    ever applies to two specific actions, and belongs in the item's own note
    for the player to remember, not in a number the sheet asserts is always
    true. A conditional rule with no way to evaluate its predicate outside a
    live encounter has no honest way to reach a static character sheet at
    all, so it is left out entirely rather than guessed at.

    A modifier's `type` is usually `"item"`, but Belt of Good Health's own
    `hp` rule carries no `type` at all -- Hit Points aren't typically typed
    the way an Athletics or attack bonus is, so an absent type is accepted
    alongside an explicit `"item"` rather than treated as some other,
    unrecognised bonus kind.

    `active` gates whether the item is presently doing anything: worn armor
    always is, and everything else in the catch-all equipment bucket only is
    while `invested`. An item lacking either flag still prices and displays
    normally; it just contributes no bonus.
    """
    if not active:
        return []
    return [
        rule
        for rule in (system.get("rules") or [])
        if rule.get("key") == "FlatModifier"
        and rule.get("type") in (None, "", "item")
        and not rule.get("predicate")
    ]


def _item_skill_bonuses(system: dict[str, Any], active: bool) -> dict[str, int]:
    """Flat item bonuses to skills a piece of gear's own rule elements grant.

    Armbands of Athleticism's entry carries
    `{"key": "FlatModifier", "selector": "athletics", "type": "item", "value": 2}`
    in `system.rules` -- the same rule-element shape Foundry uses for every
    item that grants this kind of bonus, not something special-cased per
    item. `calculate_derived_stats` and the sheet's skill table previously
    read only ability, proficiency and level, so a worn item's skill bonus
    never appeared in the printed total at all -- a real player had to
    remember to add it by hand every time, which is exactly the number a
    printed sheet exists to not require.
    """
    out: dict[str, int] = {}
    for rule in _active_item_flat_modifiers(system, active):
        selector = str(rule.get("selector") or "").lower()
        if selector not in _SKILL_SELECTORS:
            continue
        try:
            value = int(rule.get("value") or 0)
        except (TypeError, ValueError):
            continue
        # Item bonuses don't stack; two such items on one skill keep the
        # higher, not the sum.
        out[selector] = max(out.get(selector, 0), value)
    return out


def _item_flat_bonus(system: dict[str, Any], selector: str, active: bool) -> int:
    """The highest always-on item bonus this item's own rules grant to a
    single, character-wide selector: `land-speed` (Boots of Bounding's
    unconditional +5, as distinct from its predicated Athletics bonus -- see
    `_active_item_flat_modifiers`). Hit Points are `hit_points`' to read.
    """
    best = 0
    for rule in _active_item_flat_modifiers(system, active):
        if str(rule.get("selector") or "").lower() != selector:
            continue
        try:
            best = max(best, int(rule.get("value") or 0))
        except (TypeError, ValueError):
            continue
    return best


def _feat_flat_bonus(conn: sqlite3.Connection, feat_slugs: set, selector: str) -> int:
    """The sum of every taken feat's own untyped `FlatModifier` to `selector`.

    Fleet's own entry carries `{"key": "FlatModifier", "selector": "land-
    speed", "value": 5}` -- a plain integer, structurally identical to a worn
    item's bonus (see `_item_flat_bonus`) and just as derivable. A rule whose
    value is not a plain number is skipped.

    Unlike an item bonus (same type does not stack; `_item_flat_bonus` takes
    the higher), an untyped bonus stacks with everything, including another
    untyped bonus -- so this sums across every matching feat rather than
    taking the higher.
    """
    total = 0
    for slug in feat_slugs:
        entry = _one(
            conn,
            "SELECT raw_json FROM entries WHERE slug = ? AND pack = 'feats'",
            (slug,),
        )
        if not entry:
            continue
        system = json.loads(entry["raw_json"]).get("system", {})
        for rule in system.get("rules") or []:
            if (
                rule.get("key") != "FlatModifier"
                or str(rule.get("selector") or "").lower() != selector
                or rule.get("predicate")
                or rule.get("type") not in (None, "")
            ):
                continue
            try:
                total += int(rule.get("value") or 0)
            except (TypeError, ValueError):
                continue
    return total


#: Speed bonuses that Foundry spells as an `AdjustModifier` upgrade keyed to panache rather than as a plain
#: `FlatModifier`, so `_rule_speed_bonus` cannot read them. Swashbuckler's Vivacious Speed raises the
#: status bonus from stylish combatant; out of panache it is 5 * floor((level + 5) / 8).
_CURATED_SPEED_FEATURES = {"vivacious-speed": lambda level: 5 * ((level + 5) // 8)}

_LEVEL_FORMULA_RE = re.compile(r"^\s*(\d+)\s*\*\s*\(?\s*floor\(\s*\(\s*@actor\.level\s*\+\s*(\d+)\s*\)\s*/\s*(\d+)\s*\)\s*\)?\s*$")

#: The only predicates under which a speed rule is applied. An empty predicate always applies; "not armored"
#: (the monk's Incredible Movement) applies only when the replayed gear has no armor worn -- see `_is_armored`.
_NOT_ARMORED_PREDICATE = [{"not": "self:armored"}]


def _is_armored(armor: list[dict[str, Any]]) -> bool:
    """Whether Foundry's `self:armored` holds: some worn armor that is not in the `unarmored` category.

    Explorer's clothing and similar items are armor items of category `unarmored`, and wearing them does not
    count as wearing armor.
    """
    return any(a.get("worn") and a.get("prof") != "unarmored" for a in armor)


def _rule_speed_bonus(rules: list[dict[str, Any]], level: int, armored: bool = False) -> int:
    """Sum the always-on `land-speed` FlatModifiers of one rules list, evaluating the level formula some use.

    Conditional rules (raging, panache, a worn item) are skipped rather than guessed: their predicate is
    not something a static replay can know. Typed bonuses of the same type do not stack, so this keeps
    only the best status bonus and sums untyped ones, which is how the rules treat them.
    """
    best_by_type: dict[str, int] = {}
    untyped = 0
    for rule in rules or []:
        if rule.get("key") != "FlatModifier" or str(rule.get("selector") or "").lower() != "land-speed":
            continue
        predicate = rule.get("predicate") or []
        if predicate and not (predicate == _NOT_ARMORED_PREDICATE and not armored):
            continue
        value = rule.get("value")
        if isinstance(value, str):
            m = _LEVEL_FORMULA_RE.match(value)
            if not m:
                continue
            value = int(m.group(1)) * ((level + int(m.group(2))) // int(m.group(3)))
        if not isinstance(value, int):
            continue
        kind = rule.get("type")
        if kind in (None, "", "untyped"):
            untyped += value
        else:
            best_by_type[kind] = max(best_by_type.get(kind, 0), value)
    return untyped + sum(best_by_type.values())


def _feature_speed_bonus(
    conn: sqlite3.Connection,
    features: list[dict[str, Any]],
    heritage_slug: str | None,
    level: int,
    armored: bool = False,
) -> int:
    """Speed from automatic class features and the heritage, which `_feat_flat_bonus` (taken feats only) misses.

    Examples it now derives: monk Incredible Movement (only while not `armored`), barbarian Furious
    Footfalls, and flat heritage bonuses. Status bonuses from different sources do not stack, so the
    class-feature total is the best single status bonus.
    """
    status: list[int] = []
    total = 0
    sources = [(f.get("entry_id"), None) for f in features] + [(None, heritage_slug)]
    for entry_id, slug in sources:
        if entry_id:
            row = _one(conn, "SELECT slug, raw_json FROM entries WHERE id = ?", (entry_id,))
        elif slug:
            row = _one(conn, "SELECT slug, raw_json FROM entries WHERE slug = ? AND pack = 'heritages'", (slug,))
        else:
            row = None
        if not row:
            continue
        curated = _CURATED_SPEED_FEATURES.get(row["slug"])
        if curated:
            status.append(curated(level))
            continue
        rules = json.loads(row["raw_json"]).get("system", {}).get("rules") or []
        value = _rule_speed_bonus(rules, level, armored)
        if value and any(r.get("type") == "status" for r in rules if r.get("selector") == "land-speed"):
            status.append(value)
        else:
            total += value
    return total + (max(status) if status else 0)


#: Foundry's size codes into Pathbuilder's numeric size and its display name.
_SIZES = {
    "tiny": (1, "Tiny"),
    "sm": (1, "Small"),
    "med": (2, "Medium"),
    "lg": (3, "Large"),
}

#: The four spellcasting proficiency keys in a Pathbuilder `proficiencies`
#: dict, by tradition.
_CASTING_KEYS = {
    "arcane": "castingArcane",
    "divine": "castingDivine",
    "occult": "castingOccult",
    "primal": "castingPrimal",
}

#: A `GrantItem` rule element whose `uuid` is this template, rather than a
#: literal UUID, is Foundry resolving the grant at runtime against a flag the
#: character's own subclass choice sets on itself -- confirmed on Cleric's
#: Doctrine chain (`flags.system.cleric`) and Alchemist's Research Field
#: chain (`flags.system.alchemist`); no other class uses the pattern as of
#: this writing. See `_resolve_dynamic_feature`.
_DYNAMIC_GRANT_RE = re.compile(r"^\{actor\|flags\.system\.([a-zA-Z]+)\.([a-zA-Z]+)\}$")

#: Which subclass-choice-group tag (see `rules_list_subclass_option_groups`)
#: governs a class's dynamic-flag chain, keyed by the flag namespace embedded
#: in the placeholder feature's own `GrantItem` template.
_DYNAMIC_SUBCLASS_TAGS = {
    "cleric": "cleric-doctrine",
    "alchemist": "alchemist-research-field",
}

#: Which `slot` values spend a feat budget, and the `category` string the
#: legacy feat tuple carries for each. `sheet.py` and
#: `build_tools._feat_slot_bucket` both read index 2 of the tuple.
_FEAT_CATEGORIES = {
    "classFeat": "Class Feat",
    "ancestryFeat": "Ancestry Feat",
    "generalFeat": "General Feat",
    "skillFeat": "Skill Feat",
    "archetypeFeat": "Class Feat",
}

# Not feats, but carried in the same list because that is where the sheet's
# Advancement page reads a level's mechanical gains from. A Pathbuilder import
# produces exactly these two categories for the same reason, and the renderer
# already knows to route them to the skill lines rather than making feat cards
# of them; the native replay simply was not emitting them, so a plan that
# records precisely which skill was trained or increased still rendered as a
# bare "Skill increase" with no skill named.
_SKILL_CATEGORIES = {
    "skillIncrease": "Skill Increase",
    "skillTraining": "Skill Training",
}

#: The slot name of the rows replay adds for a skill something else grants.
GRANTED_SKILL = "Granted Skill"


def _rank_to_project(rank: int | None) -> int:
    """Foundry's 0-4 into this project's 0/2/4/6/8 convention."""
    return 0 if rank is None else rank * 2


def _apply_boost(score: int) -> int:
    """One boost. Below 18 it is worth 2 points of score; at or above, 1.

    Both statements describe the same rule -- a boost adds 1 to the *modifier*
    -- and this is the only place the score-side special case appears.
    """
    return score + (2 if score < 18 else 1)


# ------------------------------------------------------------- lookups


def _one(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> dict | None:
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def _entry(conn: sqlite3.Connection, slug: str, pack: str | None = None) -> dict | None:
    if not slug:
        return None
    if pack:
        return _one(
            conn,
            "SELECT id, name, slug, pack, level, traits FROM entries WHERE slug = ? AND pack = ?",
            (slug, pack),
        )
    return _one(conn, "SELECT id, name, slug, pack, level FROM entries WHERE slug = ?", (slug,))


def _name_of(conn: sqlite3.Connection, slug: str, *packs: str) -> str:
    """A slug's printed name, falling back to a readable form of the slug.

    A slug that does not resolve is reported by `validate_document`; this stays
    tolerant so that replaying a slightly wrong file still produces a sheet
    with a legible placeholder rather than an exception.
    """
    for pack in packs or (None,):
        if entry := _entry(conn, slug, pack):
            return entry["name"]
    return (slug or "").replace("-", " ").title()


# ------------------------------------------------------------ attributes


def _replay_attributes(plan: list[dict], level: int) -> tuple[dict[str, int], dict[str, Any], list[str]]:
    """Attribute scores at `level`, plus the `breakdown` the sheet expects.

    The breakdown is emitted in the shape `_boost_abilities` and
    `_validate_attribute_boosts` already read (`ancestryBoosts`, `ancestryFree`,
    `ancestryFlaws`, `backgroundBoosts`, `classBoosts`, `mapLevelledBoosts`), so
    the advancement page keeps working unchanged.
    """
    scores = {a: 10 for a in ch.ATTRIBUTES}
    breakdown: dict[str, Any] = {
        "ancestryBoosts": [],
        "ancestryFree": [],
        "ancestryFlaws": [],
        "backgroundBoosts": [],
        "classBoosts": [],
        "mapLevelledBoosts": {},
    }
    notes: list[str] = []

    for entry in plan:
        entry_level = entry.get("level")
        if not isinstance(entry_level, int) or entry_level > level:
            continue
        boosts = entry.get("attributeBoosts") or {}
        if not boosts:
            continue

        ancestry = boosts.get("ancestry") or {}
        # Flaws first: a flaw is -2 to the score, and applying it before the
        # boosts is what lets a flawed attribute be boosted back up by 2 rather
        # than by 1.
        for attribute in ancestry.get("flaw") or []:
            scores[attribute] -= 2
            breakdown["ancestryFlaws"].append(attribute.capitalize())
        for attribute in ancestry.get("boosts") or []:
            scores[attribute] = _apply_boost(scores[attribute])
            breakdown["ancestryBoosts"].append(attribute.capitalize())
        for attribute in ancestry.get("free") or []:
            scores[attribute] = _apply_boost(scores[attribute])
            breakdown["ancestryFree"].append(attribute.capitalize())
        for attribute in boosts.get("background") or []:
            scores[attribute] = _apply_boost(scores[attribute])
            breakdown["backgroundBoosts"].append(attribute.capitalize())
        for attribute in boosts.get("class") or []:
            scores[attribute] = _apply_boost(scores[attribute])
            breakdown["classBoosts"].append(attribute.capitalize())

        free = list(boosts.get("free") or [])
        if free:
            for attribute in free:
                scores[attribute] = _apply_boost(scores[attribute])
            breakdown["mapLevelledBoosts"][str(entry_level)] = [a.capitalize() for a in free]
            # A boost that raised a score to an odd number bought no modifier.
            # Harmless before 20th -- the next milestone finishes it, a level
            # earlier than an even score would have -- but worth surfacing.
            wasted = [a for a in free if scores[a] % 2 == 1 and scores[a] > 10]
            if wasted and entry_level == 20:
                notes.append(
                    f"Level 20 boosts leave {', '.join(sorted(wasted))} on an odd "
                    f"score. At 20th there is no later milestone to finish the "
                    f"half-step, so those points buy nothing."
                )

    return scores, breakdown, notes


# ---------------------------------------------------------- proficiencies


def _class_baseline(
    conn: sqlite3.Connection, progression: dict, class_slug: str, tradition: str | None
) -> dict[str, int]:
    """The class's proficiency ranks at 1st level.

    `tradition` seeds the caster's own starting spellcasting proficiency, from
    the class item's own `system.spellcasting` -- "just a starting-proficiency
    rank integer" (see `_insert_class_spell_progression`'s docstring), 1 for
    every caster class and 0 for a non-caster, in Foundry's own 0-4 rank
    encoding. `class_progression` never carried this column at all -- nothing
    upstream of this function read it -- so a primary caster's own spell DC/
    attack had no baseline to build on beyond untrained until a later feature
    or a `proficiencyOverride` raised it by hand. Read directly from the
    class's raw JSON rather than added to `class_progression` at ingestion
    time, since it is one integer and not worth a schema migration.
    """
    proficiencies: dict[str, int] = {
        "perception": _rank_to_project(progression.get("perception_rank")),
        "fortitude": _rank_to_project(progression.get("fortitude_rank")),
        "reflex": _rank_to_project(progression.get("reflex_rank")),
        "will": _rank_to_project(progression.get("will_rank")),
        # Every class starts trained in its class DC (Player Core, each class's "Initial Proficiencies:
        # CLASS DC Trained in <class> class DC"). The ingested Foundry class items carry no such rank,
        # so `class_progression.class_dc_rank` is NULL for all classes; fall back to trained (1) rather
        # than untrained, which understated every class DC by level + 2.
        "classDC": _rank_to_project(
            progression.get("class_dc_rank") if progression.get("class_dc_rank") is not None else 1
        ),
    }
    for group in ("attacks", "defenses"):
        values = json.loads(progression.get(group) or "{}")
        for key, rank in values.items():
            if key == "other":
                continue
            proficiencies[key] = _rank_to_project(rank)
    for skill in SKILLS:
        proficiencies.setdefault(skill, 0)
    if tradition:
        class_row = _one(
            conn, "SELECT raw_json FROM entries WHERE slug = ? AND pack = 'classes'", (class_slug,)
        )
        if class_row:
            starting_rank = json.loads(class_row["raw_json"]).get("system", {}).get("spellcasting")
            casting_key = _CASTING_KEYS.get(tradition)
            if casting_key and isinstance(starting_rank, int) and starting_rank > 0:
                proficiencies[casting_key] = _rank_to_project(starting_rank)
    return proficiencies


def _resolve_dynamic_feature(conn: sqlite3.Connection, entry_id: str, build: dict) -> str:
    """A class feature's real entry_id, resolving Foundry's actor-flag
    indirection against the character's own subclass choice.

    Five of Cleric's own automatic class features -- Second Doctrine through
    Final Doctrine -- carry no content as data at all: Foundry stores each as
    `GrantItem: {actor|flags.system.cleric.secondDoctrine}`, a template
    resolved at runtime against a flag the character's chosen doctrine
    (Warpriest, Cloistered Cleric) sets on itself via its own
    `item_stat_modifiers` override -- confirmed against Warpriest's
    `flags.system.cleric`, which maps `secondDoctrine` to the concrete
    "Second Doctrine (Warpriest)" entry, the one that actually carries
    Warpriest's proficiency bumps. Alchemist's Research Field chain (Field
    Discovery, Perpetual Infusions, ...) uses the identical pattern under
    `flags.system.alchemist`. No other class does, as of this writing.

    Falls back to the placeholder's own entry_id -- empty grants, same as
    before this existed -- whenever there's no subclass recorded yet, the
    subclass entry carries no matching override, or the placeholder isn't one
    of these two known dynamic chains.
    """
    row = _one(conn, "SELECT raw_json FROM entries WHERE id = ?", (entry_id,))
    if not row:
        return entry_id
    rules = json.loads(row["raw_json"]).get("system", {}).get("rules") or []
    for rule in rules:
        if rule.get("key") != "GrantItem":
            continue
        match = _DYNAMIC_GRANT_RE.match(str(rule.get("uuid") or ""))
        if not match:
            continue
        namespace, flag_key = match.groups()
        tag = _DYNAMIC_SUBCLASS_TAGS.get(namespace)
        subclass_slug = (build.get("subclasses") or {}).get(tag) if tag else None
        if isinstance(subclass_slug, list):
            subclass_slug = subclass_slug[0] if subclass_slug else None
        if not subclass_slug:
            continue
        subclass = _one(
            conn, "SELECT id FROM entries WHERE pack = 'class-features' AND slug = ?", (subclass_slug,)
        )
        if not subclass:
            continue
        modifier = _one(
            conn,
            "SELECT value FROM item_stat_modifiers WHERE entry_id = ? AND path = ?",
            (subclass["id"], f"flags.system.{namespace}"),
        )
        if not modifier:
            continue
        target_uuid = json.loads(modifier["value"] or "{}").get(flag_key)
        if target_uuid:
            return str(target_uuid).split(".")[-1]
    return entry_id


def _granted_features(
    conn: sqlite3.Connection, progression: dict, level: int, build: dict | None = None
) -> list[dict[str, Any]]:
    """Class features granted automatically at or below `level`, in level order.

    `build` resolves a dynamic doctrine/research-field placeholder to its
    concrete subclass-specific entry -- see `_resolve_dynamic_feature`. Optional
    so callers with no subclass context (nothing currently needs one) still
    work; such a placeholder simply keeps contributing no grants, as before.
    """
    features = []
    for item in json.loads(progression.get("granted_items") or "[]"):
        item_level = item.get("level") or 1
        if item_level > level:
            continue
        entry_id = (item.get("uuid") or "").split(".")[-1]
        if build is not None:
            entry_id = _resolve_dynamic_feature(conn, entry_id, build)
        # The class lists some features under a label no entry has: "Vigilant
        # Senses" for Perception Mastery, "Hexes" for Hex Spells.
        entry = _one(conn, "SELECT name FROM entries WHERE id = ?", (entry_id,))
        features.append(
            {
                "level": item_level,
                "name": (entry or item).get("name"),
                "entry_id": entry_id,
            }
        )
    return sorted(features, key=lambda f: (f["level"], f["name"] or ""))


def _apply_feature_proficiencies(
    conn: sqlite3.Connection,
    proficiencies: dict[str, int],
    features: list[dict[str, Any]],
    class_slug: str,
    tradition: str | None,
) -> list[str]:
    """Raise ranks according to what each granted feature confers.

    Two of the grant keys are indirections. A key equal to the class's own slug
    is that class's Class DC -- Foundry stores it under the class name. The key
    `spellcasting` is the class's casting proficiency, which lands on whichever
    tradition the class actually casts in.
    """
    trace: list[str] = []
    for feature in features:
        rows = conn.execute(
            "SELECT key, rank FROM item_proficiency_grants WHERE entry_id = ?",
            (feature["entry_id"],),
        ).fetchall()
        for row in rows:
            key, rank = row["key"], _rank_to_project(row["rank"])
            if key == class_slug:
                key = "classDC"
            elif key == "spellcasting":
                if not tradition:
                    continue
                key = _CASTING_KEYS[tradition]
            if rank > proficiencies.get(key, 0):
                proficiencies[key] = rank
                gained = f"L{feature['level']} " if feature.get("level") else ""
                trace.append(f"{gained}{feature['name']}: {key}")
    return trace


_RANK_PATH_RE = re.compile(r"^system\.(?:proficiencies\.(?:attacks|defenses)|saves)\.([a-z]+)\.rank$")
_RANK_VALUE_RE = re.compile(r"^@actor\.system\.proficiencies\.(?:attacks|defenses)\.([a-z]+)\.rank$")


def _apply_rank_rules(held: Any, proficiencies: dict[str, int]) -> list[str]:
    """Raise weapon, armor and save ranks by the rule elements of everything held.

    `item_proficiency_grants` has only what a feature gives every class that
    gets it. What it gives some of them is a rule element with a condition:
    Weapon Expertise makes a champion expert in martial weapons but not a
    druid, and a Ruffian's medium armor rises with their light armor. A rule
    whose condition the record doesn't settle is not applied, nor is one whose
    rank is a formula, other than another category's rank as it stands.
    """
    trace: list[str] = []
    rules = [
        (entry["name"], key[1], rule.get("value"))
        for entry in held.held.values()
        for rule in held.rules("ActiveEffectLike", entry)
        if rule.get("mode") == "upgrade" and (key := _RANK_PATH_RE.match(str(rule.get("path"))))
    ]
    # Copied ranks last, when what they copy is final.
    for name, key, value in sorted(rules, key=lambda r: not isinstance(r[2], int)):
        copied = _RANK_VALUE_RE.match(str(value))
        rank = _rank_to_project(value) if isinstance(value, int) else proficiencies.get(copied[1], 0) if copied else 0
        # Only the categories every character has: "weapon-base-club" isn't one.
        if key in proficiencies and rank > proficiencies[key]:
            proficiencies[key] = rank
            trace.append(f"{name}: {key}")
    return trace


def _feature_ranks(
    conn: sqlite3.Connection,
    progression: dict,
    class_slug: str,
    tradition: str | None,
    features: list[dict[str, Any]],
    held: Any,
) -> tuple[dict[str, int], list[str]]:
    """The class's 1st-level ranks raised by `features` and everything else
    held, and a trace of what raised them."""
    proficiencies = _class_baseline(conn, progression, class_slug, tradition)
    # What a subclass option, or a feat given by another, grants besides.
    counted = {f["entry_id"] for f in features}
    also_held = [{"name": e["name"], "entry_id": i} for i, e in held.held.items() if i not in counted]
    trace = _apply_feature_proficiencies(conn, proficiencies, features + also_held, class_slug, tradition)
    return proficiencies, trace + _apply_rank_rules(held, proficiencies)


def class_state(
    conn: sqlite3.Connection,
    class_slug: str,
    level: int,
    subclasses: dict[str, list[str]] | None = None,
    tradition: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int], Any]:
    """What a class gives every member at `level`, or every member with the
    given subclass options: the class features, the proficiency ranks and the
    entries held (`passive_traits.recorded_entries`). `_replay` for a character
    who has chosen nothing else, by the same steps. `tradition` is where the
    class's spellcasting rank goes."""
    progression = _one(conn, "SELECT * FROM class_progression WHERE class_slug = ?", (class_slug,)) or {}
    subclasses = subclasses or {}
    features = _granted_features(conn, progression, level, {"subclasses": subclasses})
    held = passive_traits.recorded_entries(conn, {
        "class": _name_of(conn, class_slug, "classes"),
        "level": level,
        "specials": [*(f["name"] for f in features), *_subclass_labels(conn, class_slug, subclasses)],
    })
    ranks, _ = _feature_ranks(conn, progression, class_slug, tradition, features, held)
    return features, ranks, held


_MINOR_WORDS = {"a", "an", "and", "for", "in", "of", "or", "the", "to"}


def _lore_key(conn: sqlite3.Connection, slug: str) -> str:
    """A Lore's display name from the slug recorded in a choice.

    A slug's hyphen may stand for a space ("plane-of-fire") or be the name's
    own ("fortune-telling"). The rules data settles it: a Lore some background
    grants, or a deity's name ("zon-kuthon"), is printed as it is there, and
    any other hyphen is read as a space.
    """
    topic = m.lore_topic(slug)
    if " " in topic:
        # `_` matches the space or the hyphen.
        for row in conn.execute(
            "SELECT trained_skills FROM background_boosts WHERE trained_skills LIKE ?",
            (f"%{topic.replace(' ', '_')}%",),
        ):
            for lore in json.loads(row["trained_skills"]).get("lore") or []:
                name = _background_lore_name(lore)
                if name and m.lore_topic(name) == topic:
                    return name
        deity = _entry(conn, topic.replace(" ", "-"), "deities")
        if deity:
            return deity["name"]
    words = topic.split()
    return " ".join(w if i and w in _MINOR_WORDS else w.capitalize() for i, w in enumerate(words))


def _background_lore_name(raw: Any) -> str | None:
    """One background's granted Lore, cleaned up, or None if it is prose.

    `background_boosts.trained_skills.lore` is not reliably a single Lore name
    (#39). Entries that read as prose are legitimately a free choice -- "Lore
    skill pertaining to your place of origin" -- and grant nothing specific, so
    they are skipped. Older upstream releases also had two damaged
    names: "UndeadLore " with the space missing, and one carrying a stray
    markdown prefix. Both are repaired here for a database built from one.
    """
    text = m.correct_lore_spelling(str(raw or "")).strip().lstrip("*").strip()
    if not text:
        return None
    text = re.sub(r"\s*\(.*$", "", text).strip()
    # A free-text choice, not a grant: a grant is one name ending in "Lore".
    if " or " in text.lower() or not text.lower().endswith("lore"):
        return None
    # "UndeadLore" -> "Undead Lore"
    text = re.sub(r"(?<=[a-z])Lore$", " Lore", text)
    return text.removesuffix(" Lore").strip() or None


_CANNY_ACUMEN_TARGETS = {"fortitude", "reflex", "will", "perception"}


def _apply_canny_acumen(plan: list[dict], level: int, proficiencies: dict[str, int]) -> list[str]:
    """Canny Acumen: expert in a chosen save or Perception, master at 17th level.

    The choice has no structured home in the rules data (it is a ChoiceSet
    whose answer lives on the character), so it is read from the plan choice's
    `note` or `parameter`. The feat sets a rank rather than adding a step, so a
    class that is already expert there still reaches master at 17th.
    """
    trace: list[str] = []
    for entry in plan:
        entry_level = entry.get("level")
        if not isinstance(entry_level, int) or entry_level > level:
            continue
        for choice in entry.get("choices") or []:
            if choice.get("pick") != "canny-acumen":
                continue
            raw = choice.get("parameter") or choice.get("note")
            if isinstance(raw, list):
                raw = raw[0] if raw else None
            target = str(raw or "").strip().lower()
            if target not in _CANNY_ACUMEN_TARGETS:
                continue
            rank = 6 if level >= 17 else 4
            if proficiencies.get(target, 0) < rank:
                proficiencies[target] = rank
                trace.append(f"L{entry_level} Canny Acumen: {target}")
    return trace


class _Skills:
    """The ranks of a character's skills and Lores while they are replayed.
    Skills are kept in the replay's own `proficiencies`, Lores here."""

    def __init__(self, conn: sqlite3.Connection, proficiencies: dict[str, int]):
        self.conn = conn
        self.proficiencies = proficiencies
        # Keyed by topic, so that a pick ("plane-of-fire") raises the Lore a
        # background already granted ("Plane of Fire") instead of adding a second.
        self.lores: dict[str, list[Any]] = {}
        #: What first trained each one: (kind of source, its name, the level).
        self.origin: dict[str, tuple[str, str, int]] = {}

    def key(self, kind: str, name: str) -> str:
        return name if kind == "skill" else f"lore:{m.lore_topic(name)}"

    def rank(self, key: str) -> int:
        if key.startswith("lore:"):
            return self.lores.get(key.removeprefix("lore:"), ["", 0])[1]
        return self.proficiencies.get(key, 0)

    def name(self, key: str) -> str:
        return self.lores[key.removeprefix("lore:")][0] if key.startswith("lore:") else key

    def label(self, key: str) -> str:
        return f"{self.lores[key.removeprefix('lore:')][0]} Lore" if key.startswith("lore:") else key.capitalize()

    def raise_to(self, kind: str, name: str, rank: int, origin: tuple[str, str, int]) -> str:
        """Bring one to at least `rank`, returning its key."""
        key = self.key(kind, name)
        if kind == "lore":
            row = self.lores.setdefault(m.lore_topic(name), [name, 0])
            row[1] = max(row[1], rank)
        else:
            self.proficiencies[name] = max(self.proficiencies.get(name, 0), rank)
        self.origin.setdefault(key, origin)
        return key


def _feat_skills(
    conn: sqlite3.Connection, plan: list[dict], feats: list[list[Any]], level: int, background: str
) -> list[skill_grants.Grant]:
    """What the feats held at `level` train and raise: the plan's own, and
    those that come with the background, the heritage or another feat."""
    found: list[skill_grants.Grant] = []

    def add(column: str, value: str, at: int) -> bool:
        row = _one(
            conn, f"SELECT slug, name, description FROM entries WHERE {column} = ? AND pack = 'feats'", (value,)
        )
        if row:
            found.extend(skill_grants.of_feat(row["slug"], row["name"], row["description"] or "", at))
        return bool(row)

    for entry in plan:
        if not isinstance(entry.get("level"), int) or entry["level"] > level:
            continue
        for choice in entry.get("choices") or []:
            if choice.get("slot") not in _FEAT_CATEGORIES:
                continue
            picks, parameter = choice.get("pick"), choice.get("parameter")
            for pick in picks if isinstance(picks, list) else [picks]:
                if isinstance(pick, str) and add("slug", pick, entry["level"]) and isinstance(parameter, str):
                    add("slug", parameter, entry["level"])  # the feat that General Training gave
    for name, _, _, at, source in (f for f in feats if len(f) > 4):
        if name != "Additional Lore":
            if source in ("Background Feat", "Heritage Feat", "Granted Feat"):
                add("name", name, at)
        elif source == "Background Feat":
            # For any Lore, or for the one the background trains as well.
            for lore in feat_skill_grants.parse(background_skills.description(conn, background))["lores"]:
                if lore["steps"] != feat_skill_grants.ADDITIONAL_LORE:
                    continue
                named = lore["options"][0] if lore["kind"] == "fixed" else None
                steps = tuple(s for s in lore["steps"] if not named or s[1] > 1)
                found.append(skill_grants.Grant("lore", named, None, steps, at, name, ("additional-lore", background)))
        # A heritage's or feat's own grants already include it.
    return found


def _listed(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 < n < 14 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


class _IncreaseAccount:
    """The plan's skill increases held against those each level gives: the
    class's, and the few of a class feature that go to certain skills only.

    An increase that names another source as its `grantedBy` is not the
    class's, and is taken at its word. So is one more than the class gives at a
    level where a feat was taken that raises a skill of the player's choice.
    Levels after the character's current one are only a plan, so nothing is
    said to be unspent there.
    """

    def __init__(
        self, document: dict, progression: dict, plan: list[dict],
        extras: Iterable[tuple[int, frozenset[str] | None]], through: int, skills: _Skills,
    ):
        build = document.get("build") or {}
        self.skills, self.through, self.extras = skills, through, extras
        self.given = Counter(json.loads(progression.get("skill_increase_levels") or "[]"))
        self.own_sources = {None, build.get("class"), *skill_grants.EXTRA_INCREASES}
        self.variants = variants.rule_set(build.get("variantRules"))
        self.overrides = document.get("proficiencyOverrides") or {}
        #: Increases that a feat taken at each level leaves to the player.
        self.from_feats: Counter[int] = Counter()
        for entry in plan:
            for choice in entry.get("choices") or []:
                picks = choice.get("pick")
                for pick in picks if isinstance(picks, list) else [picks]:
                    if choice.get("slot") in _FEAT_CATEGORIES and pick in feat_skill_grants.CHOSEN_RAISES:
                        at = max(entry.get("level") or 1, feat_skill_grants.RAISED_AT.get(pick, 1))
                        self.from_feats[at] += feat_skill_grants.CHOSEN_RAISES[pick]
        #: The class's increases, by level, as the skills they went to.
        self.spent: dict[int, list[str]] = {}
        #: How many went to a skill that a grant raises anyway; those are
        #: reported where that is found.
        self.idle: Counter[int] = Counter()
        #: (level, skill, rank before, rank after) of every increase applied.
        self.applied: list[tuple[int, str, int, int]] = []
        self.notes: list[str] = []
        #: Overrides whose skill the plan's own increases raise no further.
        self.swallowing: set[str] = set()

    def record(self, at: int, key: str, before: int, after: int, source: str | None) -> None:
        self.applied.append((at, key, before, after))
        if source not in self.own_sources:
            return
        self.spent.setdefault(at, []).append(key)
        label = self.skills.label(key) if before else ""
        if after == before:
            self.notes.append(f"The {_ordinal(at)}-level increase of {label} does nothing: it is legendary already.")
        elif not m.skill_rank_legal_at_level(m.RANK_BY_VALUE[after], at):
            rank = m.RANK_BY_VALUE[after]
            self.notes.append(
                f"The {_ordinal(at)}-level increase makes {label} {rank}, which a skill increase can't do "
                f"before {_ordinal(m.SKILL_RANK_MIN_LEVEL[rank])} level."
            )

    def report(self, open_picks: list[dict[str, Any]]) -> None:
        """Add what the whole plan shows, once it has been replayed."""
        if "dual-class" in self.variants:
            self.notes.clear()  # the second class isn't recorded
            return
        for at, keys in sorted(self.spent.items()):
            self._report_excess(at, keys, open_picks)
        unspent = [
            at for at in range(1, self.through + 1)
            if len(self.spent.get(at, [])) + self.idle[at] < self.given[at] + sum(lv == at for lv, _ in self.extras)
        ]
        if unspent:
            self.notes.append(
                f"A skill increase is still unspent at level{'s' if len(unspent) > 1 else ''} "
                f"{_listed([str(at) for at in unspent])}: add a skillIncrease choice there."
            )
        self._report_overrides()

    def _report_excess(self, at: int, keys: list[str], open_picks: list[dict[str, Any]]) -> None:
        left = list(keys)
        idle_extras: list[frozenset[str]] = []
        for options in (options for lv, options in self.extras if lv == at):
            fit = next((key for key in left if options is None or key in options), None)
            if fit:
                left.remove(fit)
            else:
                idle_extras.append(options)
        # A feat that makes the skill picked for it expert if it was trained,
        # and a Lore that rises by itself but whose pick doesn't say so.
        others = self.from_feats[at] + sum(
            pick["level"] == at and pick["if_trained"] == "expert" and not pick["settled"]
            or not pick["attributed"] and any(step[0] == at for step in pick["raises"])
            for pick in open_picks
        )
        excess = len(left) - self.given[at] - others
        if excess <= 0:
            return
        spent_on = _listed([self.skills.label(key) for key in keys])
        if len(idle_extras) >= excess:
            allowed = _listed(sorted(o.capitalize() for o in idle_extras[0]))
            self.notes.append(
                f"One of the skill increases of {_ordinal(at)} level can only go to one of {allowed}, but the plan "
                f"spends them on {spent_on}."
            )
            return
        total = self.given[at] + sum(lv == at for lv, _ in self.extras)
        self.notes.append(
            f"The plan spends {len(keys)} skill increase{'s' if len(keys) > 1 else ''} at {_ordinal(at)} level, on "
            f"{spent_on}, but the class gives {total or 'none'} there. If a feat or the like gave one, name it as "
            f"that choice's grantedBy."
        )

    def _report_overrides(self) -> None:
        """An override without a level counts at the end, over what the plan
        reaches. One that was gained earlier hides the increases that came
        after it, since those then build on a lower rank."""
        for name, override in self.overrides.items():
            key, override = name.lower(), override or {}
            if key not in SKILLS or override.get("level") or "import" in str(override.get("source") or ""):
                continue
            raised = [step for step in self.applied if step[1] == key]
            stated, reached = ch.RANK_VALUES.get(override.get("rank"), 0), self.skills.rank(key)
            if raised and (stated == reached or stated > reached and raised[0][2] == 0):
                self.swallowing.add(name)
                levels = _listed([_ordinal(step[0]) for step in raised])
                self.notes.append(
                    f"The increase{'s' if len(raised) > 1 else ''} of {key.capitalize()} at {levels} level "
                    f"add{'' if len(raised) > 1 else 's'} nothing to the {ch.RANK_NAMES[stated // 2]} rank that "
                    f"proficiencyOverrides states without a `level`. If that rank came first, record the level it "
                    f"was gained at, and the increases build on it; if it only repeats them, delete the override."
                )


class _SkillReplay:
    """Trained skills and Lores at `level`, from the class, the background,
    what the heritage, class features and subclass options train, and the plan.

    Each level applies what it grants before the picks and increases recorded
    for it, so that an increase builds on the rank the character has.

    A grant of a skill the character already has gives them another of their
    choice, and some grants are a choice to begin with. Those are `open_picks`
    until a `skillTraining` choice accounts for them: one that names the source
    as its `grantedBy`, or one more at that level than the class and the rest
    allow. The other way round, a pick or increase that repeats what a grant
    already gives changes nothing. It is what a file had to record before
    replay knew the grant, or it wastes a pick; the count of picks tells which.
    `notes` says so either way.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        document: dict,
        progression: dict,
        plan: list[dict],
        level: int,
        proficiencies: dict[str, int],
        stated: dict[str, tuple[int, int]],
        grants: list[skill_grants.Grant],
        archetypes: set[str],
        extras: Iterable[tuple[int, frozenset[str] | None]] = (),
        current: int = 20,
    ):
        self.conn, self.plan, self.level, self.stated = conn, plan, level, stated
        self.build = document.get("build") or {}
        self.progression = progression
        self.grants = grants
        self._feats_and_intelligence = {"Intelligence", *(g.source for g in grants if g.feat)}
        self.skills = _Skills(conn, proficiencies)
        self.trace: list[str] = []
        self.notes: list[str] = []
        #: What each grant raised: level, kind, name, label, rank and source.
        self.granted: list[dict[str, Any]] = []
        #: (category, level, name) of recorded picks that changed nothing.
        self.idle: list[tuple[str, int, str]] = []
        self.open: list[dict[str, Any]] = []
        #: Grants of a skill the player chose, with the skill recorded for it.
        self.settled: list[tuple[skill_grants.Grant, str, str]] = []
        #: Unattributed picks beyond those a level gives, by level.
        self.surplus: dict[int, int] = {}
        self.increases = _IncreaseAccount(document, progression, plan, extras, min(level, current), self.skills)
        self._first_level(archetypes)
        for at in range(1, level + 1):
            self._replay_level(at, [e for e in plan if e.get("level") == at])
        self.apply_stated(level)
        self._report_open()
        self.increases.report(self.open)

    @property
    def lores(self) -> list[list[Any]]:
        return sorted(self.skills.lores.values())

    @property
    def open_picks(self) -> list[dict[str, Any]]:
        hidden = ("grant", "settled", "attributed", "if_trained")
        return [{k: v for k, v in o.items() if k not in hidden} for o in self.open if not o["settled"]]

    def rows(self) -> list[list[Any]]:
        """The grants as rows for the `feats` list, beside the plan's own."""
        return [
            [g["label"], g["source"], _SKILL_CATEGORIES["skillTraining" if g["new"] else "skillIncrease"],
             g["level"], GRANTED_SKILL]
            for g in self.granted
        ]

    # ------------------------------------------------ what comes unasked

    def _first_level(self, archetypes: set[str]) -> None:
        class_slug = self.build.get("class") or ""
        class_name = _name_of(self.conn, class_slug, "classes")
        trained = class_skills.apply(
            class_slug, json.loads(self.progression.get("trained_skills") or "{}"), archetypes
        )
        for skill in trained.get("fixed") or []:
            self.skills.raise_to("skill", skill, 2, ("class", class_name, 1))
            self.trace.append(f"class grants {skill}")
        for lore in trained.get("lore") or []:
            name = _background_lore_name(lore)
            self.skills.raise_to("lore", name, 2, ("class", class_name, 1))
            self.trace.append(f"class grants {name} Lore")
        #: How many picks of the player's each level has, besides `open`.
        scores = _replay_attributes(self.plan, 1)[0]
        self.allowed = {1: (
            (trained.get("additional") or 0) + len(trained.get("choice") or []) + max(m.ability_mod(scores["int"]), 0)
        )}
        for at in int_gain_levels(self.plan, self.level):
            self._open(
                at, "Intelligence", ("intelligence",), "skill",
                f"Intelligence rises at {_ordinal(at)} level, which trains a skill of your choice "
                f"(Player Core pg. 29)",
            )

        slug = self.build.get("background") or ""
        row = _one(self.conn, "SELECT trained_skills FROM background_boosts WHERE background_slug = ?", (slug,))
        if not row:
            return
        text = background_skills.description(self.conn, slug)
        stated = json.loads(row.get("trained_skills") or "{}")
        granted = background_skills.apply(slug, stated, text)
        self.allowed[1] += background_skills.picks(self.conn, slug, granted)
        origin = ("background", _name_of(self.conn, slug, "backgrounds"), 1)
        lores = [
            name for lore in granted["lore"] if (name := _background_lore_name(lore))
            and not (background_skills.replaceable(lore, text) and self._takes_another_lore(slug, name))
        ]
        choices = background_skills.lore_choices(slug, text)
        for n in range(len(granted["lore"]) - len(lores)):
            options = choices[n].options if n < len(choices) else None
            rises = tuple((at, rank) for rank, at in enumerate(background_skills.RISING.get(slug, ()), 2))
            self._open_choice(skill_grants.Grant(
                "lore", None, options, (*skill_grants.TRAINED, *rises), 1, origin[1], (slug,)
            ))
        for kind, name in [("skill", s) for s in granted.get("fixed") or []] + [("lore", n) for n in lores if n]:
            key = self.skills.key(kind, name)
            if self.skills.rank(key):
                self._already_trained(1, kind, key, origin[1], (slug,))
            key = self.skills.raise_to(kind, name, 2, origin)
            self.trace.append(f"background grants {self.skills.label(key) if kind == 'lore' else name}")

    def _takes_another_lore(self, background: str, default: str) -> bool:
        """Whether the plan records a Lore for the background's own, which it
        only offers as one of several."""
        return any(
            kind == "lore" and m.lore_topic(name) != m.lore_topic(default)
            for entry in self.plan if entry.get("level") == 1
            for choice in entry.get("choices") or []
            if choice.get("slot") == "skillTraining" and choice.get("grantedBy") == background
            for kind, name in self._picks(choice)
        )

    def apply_stated(self, through: int) -> None:
        for skill, (granted_at, rank) in self.stated.items():
            if granted_at <= through:
                self.skills.raise_to("skill", skill, rank, ("override", "an override", granted_at))
        self.stated = {skill: s for skill, s in self.stated.items() if s[0] > through}

    def _apply_grants(self, at: int) -> None:
        for grant in self.grants:
            if grant.level > at:
                continue
            if grant.name is None:
                if grant.level == at:
                    self._open_choice(grant)
                continue
            self._raise(grant, grant.kind, grant.name, at)
        for grant, kind, name in self.settled:
            self._raise(grant, kind, name, at)

    def _raise(self, grant: skill_grants.Grant, kind: str, name: str, at: int) -> None:
        rank = grant.rank_at(at)
        if rank <= (grant.rank_at(at - 1) if at > 1 else 0):
            return
        key = self.skills.key(kind, name)
        have = self.skills.rank(key)
        if have and at == grant.level and grant.steps[0][1] == 1:
            if grant.if_trained == "expert":
                rank = max(rank, 2)
            elif grant.if_trained != "chosen":
                instead = "skill" if grant.if_trained == "free" else kind
                self._already_trained(at, instead, key, grant.source, grant.granted_by)
        if have < rank * 2:
            self.skills.raise_to(kind, name, rank * 2, ("grant", grant.source, at))
            rank_name = ch.RANK_NAMES[rank]
            self.trace.append(f"L{at} {grant.source}: {rank_name} in {self.skills.label(key)}")
            self.granted.append({
                "level": at, "kind": kind, "name": name, "label": self.skills.label(key),
                "rank": rank_name, "source": grant.source, "new": not have,
            })

    # ------------------------------------------------------- open picks

    def _already_trained(self, at: int, kind: str, key: str, source: str, granted_by: tuple[str, ...]) -> None:
        how, prior, since = self.skills.origin.get(key, ("", "an earlier choice", at))
        label = self.skills.label(key)
        if how == "pick" and self.surplus.get(since, 0) > 0:
            # One pick more than that level gives: it stands for this grant.
            self.surplus[since] -= 1
            self.notes.append(
                f"The {_ordinal(since)}-level pick of {label} repeats what {source} grants at "
                f"{_ordinal(at)} level. It can be deleted."
            )
            return
        self._open(at, source, granted_by, kind, f"{source} trains {label}, which {prior} already does")

    def _open(
        self, at: int, source: str, granted_by: tuple[str, ...], kind: str, reason: str,
        grant: skill_grants.Grant | None = None,
    ) -> None:
        self.open.append({
            "level": at, "source": source, "granted_by": list(granted_by), "kind": kind,
            "options": list(grant.options) if grant and grant.options else None, "reason": reason,
            "raises": [list(step) for step in grant.steps if step[1] > 1] if grant else [],
            "grant": grant, "settled": False, "attributed": False,
            "if_trained": grant and grant.if_trained,
        })

    def _open_choice(self, grant: skill_grants.Grant) -> None:
        if skill_grants.DEITY_SKILL.intersection(grant.granted_by) and not grant.options:
            reason = f"{grant.source} trains the deity's skill, and the file doesn't record a deity"
        elif grant.unnamed:
            reason = f"{grant.source} trains a skill that depends on another choice, as its text says"
        else:
            of = f" ({', '.join(o if grant.kind == 'lore' else o.capitalize() for o in grant.options)})" if (
                grant.options
            ) else ""
            reason = f"{grant.source} trains a {'Lore' if grant.kind == 'lore' else 'skill'} of your choice{of}"
        self._open(grant.level, grant.source, grant.granted_by, grant.kind, reason, grant)

    def _fits(self, pick: dict[str, Any], kind: str, name: str) -> bool:
        """Whether a trained skill can be what an open pick was spent on. A
        Lore is a skill, but a Lore's replacement has to be another Lore."""
        options = [self.skills.key(pick["kind"], o) for o in pick["options"] or ()]
        if self.skills.key(kind, name) in options:
            return True
        # With every option trained already, it is any skill.
        if options and not all(self.skills.rank(o) for o in options):
            return False
        return pick["kind"] != "lore" or kind == "lore" or bool(options and pick["if_trained"] == "free")

    def _settle(self, pick: dict[str, Any], kind: str, name: str, at: int, attributed: bool) -> None:
        pick["settled"], pick["attributed"] = True, attributed
        grant = pick["grant"]
        if grant and grant.rises and attributed:
            self.settled.append((grant, kind, name))
            self.skills.raise_to(kind, name, grant.rank_at(at) * 2, ("pick", grant.source, at))
        elif grant and grant.rises and grant.level <= self.level:
            later = next(lv for lv, rank in grant.steps if rank > 1)
            if later <= self.level and len(self._increases_at(later)) < 2:
                self.notes.append(
                    f"{grant.source} also raises the skill it trains, from {_ordinal(later)} level. Give the "
                    f"skillTraining choice made for it grantedBy {pick['granted_by'][0]!r}, and replay does too."
                )

    def _increases_at(self, at: int) -> list[Any]:
        return [
            c for e in self.plan if e.get("level") == at
            for c in e.get("choices") or [] if c.get("slot") == "skillIncrease"
        ]

    def _report_open(self) -> None:
        # A pick too many at another level can be the one that an Intelligence
        # boost or a feat gave: a file need not say.
        spare = sum(self.surplus.values())
        for pick in self.open:
            if spare and not pick["settled"] and pick["source"] in self._feats_and_intelligence:
                pick["settled"] = True
                spare -= 1
        for pick in self.open:
            if pick["settled"]:
                continue
            what = "Lore" if pick["kind"] == "lore" else "skill"
            if "deity" in pick["reason"]:
                self.notes.append(f"{pick['reason']}. Set build.deity.")
                continue
            choose = "That is not recorded" if pick["grant"] or pick["source"] == "Intelligence" else (
                f"Another {what} of your choice is trained instead (Player Core pg. 225)"
            )
            self.notes.append(
                f"{pick['reason']}. {choose}: add a skillTraining choice at level {pick['level']} with "
                f"grantedBy {pick['granted_by'][0]!r}"
                + (", or a skillIncrease choice if it was trained already." if pick["if_trained"] == "expert" else ".")
            )

    # ---------------------------------------------------------- the plan

    def _replay_level(self, at: int, entries: list[dict]) -> None:
        self.apply_stated(at - 1)
        self._apply_grants(at)
        spent: list[tuple[str, str]] = []
        repeated: list[tuple[str, str]] = []
        idle_increases: list[tuple[str, str]] = []
        increases = 0
        self.apply_stated(at)
        for entry in entries:
            for choice in entry.get("choices") or []:
                slot, source = choice.get("slot"), choice.get("grantedBy")
                if slot not in ("skillTraining", "skillIncrease"):
                    # A feat's `parameter` list is the skills chosen in it.
                    source = source or str(choice.get("pick"))
                for kind, name in self._picks(choice, at):
                    if slot != "skillIncrease":
                        self._train(at, kind, name, source, spent, repeated)
                    elif self._increase(at, kind, name, source, idle_increases) and not source:
                        increases += 1
        self._account(at, spent, repeated)
        if idle_increases:
            self._report_increases(at, idle_increases, increases)

    def _picks(self, choice: dict, at: int = 1) -> list[tuple[str, str]]:
        picks, parameter = choice.get("pick"), choice.get("parameter")
        if choice.get("slot") not in _SKILL_CATEGORIES:
            picks = []
        picks = list(picks) if isinstance(picks, list) else [picks] if picks else []
        if isinstance(parameter, list):
            picks += parameter
        elif isinstance(parameter, str) and choice.get("slot") in _FEAT_CATEGORIES:
            # One skill: "medicine" for Skill Training, "Dragon Lore" for Additional Lore.
            kinds = {
                o["kind"] for o in self.open
                if not o["settled"] and o["level"] == at and choice.get("pick") in o["granted_by"]
            }
            skill = parameter.strip().lower()
            is_lore = choice.get("pick") == "additional-lore" or skill.endswith("lore")
            if "skill" in kinds and skill in SKILLS or "lore" in kinds and is_lore:
                picks.append(skill if skill in SKILLS and "skill" in kinds else parameter)
                if "skill" not in kinds:
                    return [("lore", _lore_key(self.conn, parameter))]
        return [
            ("skill", pick) if pick in SKILLS else ("lore", _lore_key(self.conn, pick))
            for pick in picks if isinstance(pick, str)
        ]

    def _train(
        self, at: int, kind: str, name: str, source: str | None,
        spent: list[tuple[str, str]], repeated: list[tuple[str, str]],
    ) -> None:
        key = self.skills.key(kind, name)
        if self.skills.rank(key):
            if self._settle_expert(at, key, source):
                return
            how, prior, _ = self.skills.origin.get(key, ("", "", 0))
            grant = next((g for g in self.grants if g.name and self.skills.key(g.kind, g.name) == key), None)
            if source and grant and source in grant.granted_by:
                self.notes.append(
                    f"The {_ordinal(at)}-level pick of {self.skills.label(key)} repeats what {grant.source} "
                    f"grants. It can be deleted."
                )
                self._idle("skillTraining", at, key)
            elif not source and how in ("class", "background", "grant"):
                repeated.append((key, prior))
                self._idle("skillTraining", at, key)
            self.trace.append(f"L{at} skillTraining: {name if kind == 'skill' else self.skills.label(key)}")
            return
        pick = next(
            (o for o in self.open if not o["settled"] and source in o["granted_by"] and self._fits(o, kind, name)),
            None,
        ) if source else None
        self.skills.raise_to(kind, name, 2, ("pick", f"the {_ordinal(at)}-level pick", at))
        self.trace.append(f"L{at} skillTraining: {name if kind == 'skill' else self.skills.label(key)}")
        if pick:
            self._settle(pick, kind, name, at, attributed=True)
        elif not source:
            spent.append((kind, name))

    def _settle_expert(self, at: int, key: str, source: str | None) -> bool:
        """Spend a feat's pick on a skill that was trained already, where the
        feat makes that an expert one."""
        pick = next((
            o for o in self.open if source in o["granted_by"] and o["if_trained"] == "expert" and not o["settled"]
            and (not o["options"] or key in [self.skills.key(o["kind"], n) for n in o["options"]])
        ), None) if source else None
        if not pick or self.skills.rank(key) != 2:
            return False
        pick["settled"] = True
        self.skills.raise_to(
            "lore" if key.startswith("lore:") else "skill", self.skills.name(key), 4, ("pick", pick["source"], at)
        )
        self.trace.append(f"L{at} {pick['source']}: expert in {self.skills.label(key)}")
        return True

    def _increase(
        self, at: int, kind: str, name: str, source: str | None, idle: list[tuple[str, str]]
    ) -> bool:
        """Apply one skill increase, unless a grant already gives the rank."""
        key = self.skills.key(kind, name)
        if self.skills.rank(key) and self._settle_expert(at, key, source):
            return True
        rank = min(self.skills.rank(key) + 2, 8)
        rising = [
            g for g, k, n in (*((g, g.kind, g.name) for g in self.grants if g.name), *self.settled)
            if g.level <= at and g.rises and self.skills.key(k, n) == key
        ]
        if rising:
            by_grant = source and any(source in g.granted_by for g in rising)
            if by_grant or rank == self.skills.rank(key) or not m.skill_rank_legal_at_level(m.RANK_BY_VALUE[rank], at):
                if not by_grant:
                    idle.append((key, rising[0].source))
                    self.increases.idle[at] += 1
                self._idle("skillIncrease", at, key)
                return False
        self.increases.record(at, key, self.skills.rank(key), rank, source)
        self.skills.raise_to(kind, name, rank, ("increase", f"a {_ordinal(at)}-level increase", at))
        self.trace.append(f"L{at} skillIncrease: {name if kind == 'skill' else self.skills.label(key)}")
        return True

    def _idle(self, slot: str, at: int, key: str) -> None:
        self.idle.append((_SKILL_CATEGORIES[slot], at, self.skills.label(key)))

    def _account(self, at: int, spent: list[tuple[str, str]], repeated: list[tuple[str, str]]) -> None:
        """Hold a level's unattributed picks against the number it gives."""
        unspent = max(self.allowed.get(at, 0) - len(spent), 0)
        self.surplus[at] = max(len(spent) - self.allowed.get(at, 0), 0)
        for pick in self.open:
            if self.surplus[at] and not pick["settled"] and pick["level"] == at:
                if fitting := next((s for s in spent if self._fits(pick, *s)), None):
                    spent.remove(fitting)
                    self.surplus[at] -= 1
                    self._settle(pick, *fitting, at, attributed=False)
        if not repeated:
            return
        labels = [self.skills.label(key) for key, _ in repeated]
        sources = list(dict.fromkeys(source for _, source in repeated))
        wasted = min(unspent, len(repeated))
        rest = "They" if len(repeated) > 1 else "It"
        if wasted == len(repeated):
            advice = (
                f"That leaves {wasted} of the picks of that level unspent: train something else with "
                f"{'them' if wasted > 1 else 'it'}."
            )
        elif wasted:
            advice = (
                f"{wasted} of them {'is' if wasted == 1 else 'are'} left to spend on something else, and the "
                f"others can be deleted."
            )
        else:
            advice = f"{rest} can be deleted."
        self.notes.append(
            f"The {_ordinal(at)}-level pick{'s' if len(repeated) > 1 else ''} of {_listed(labels)} "
            f"repeat{'' if len(repeated) > 1 else 's'} what {_listed(sources)} already "
            f"grant{'' if len(sources) > 1 else 's'}. {advice}"
        )

    def _report_increases(self, at: int, idle: list[tuple[str, str]], used: int) -> None:
        given = json.loads(self.progression.get("skill_increase_levels") or "[]").count(at)
        for key, source in idle:
            advice = (
                "Spend that skill increase on something else." if used < given else "It can be deleted."
            )
            used += 1
            self.notes.append(
                f"The {_ordinal(at)}-level increase of {self.skills.label(key)} does nothing: {source} "
                f"raises it, to {m.RANK_BY_VALUE[self.skills.rank(key)]} by then. {advice}"
            )


# -------------------------------------------------------------- languages


def int_gain_levels(plan: list[dict], through: int = 20) -> list[int]:
    """Levels at or below `through` where the Intelligence *modifier* rose.

    Player Core p. 29: an attribute boost that increases the Intelligence
    modifier grants "an additional skill and language". The modifier is what
    counts, not the score, so a boost from 18 to 19 grants nothing and the one
    from 19 to 20 grants both -- which is why this replays the score rather
    than counting boosts spent on Intelligence.
    """
    score = 10
    levels: list[int] = []
    for entry in sorted(plan, key=lambda e: e.get("level") or 0):
        entry_level = entry.get("level")
        if not isinstance(entry_level, int) or entry_level > through:
            continue
        boosts = entry.get("attributeBoosts") or {}
        if not boosts:
            continue
        ancestry = boosts.get("ancestry") or {}
        groups = (
            ("flaw", ancestry.get("flaw")),
            ("boost", ancestry.get("boosts")),
            ("boost", ancestry.get("free")),
            ("boost", boosts.get("background")),
            ("boost", boosts.get("class")),
            ("boost", boosts.get("free")),
        )
        for kind, values in groups:
            for attribute in values or []:
                if attribute != "int":
                    continue
                before = m.ability_mod(score)
                score = score - 2 if kind == "flaw" else _apply_boost(score)
                # Creation-time boosts all land at 1st level and buy the
                # starting modifier rather than a mid-career grant; only a
                # levelled increase earns the extra skill and language.
                if entry_level > 1 and m.ability_mod(score) > before:
                    levels.append(entry_level)
    return levels


def _replay_languages(document: dict, plan: list[dict], level: int) -> tuple[list[str], list[str]]:
    """Languages known at `level`, in the order they were learned.

    `build.languages` is the 1st-level set; everything after it is a
    `language` choice in the plan at the level it was learned. Replaying to an
    earlier level therefore stops handing the character languages they have
    not earned yet, which a flat list could never do.
    """
    known: list[str] = []
    trace: list[str] = []
    for language in (document.get("build") or {}).get("languages") or []:
        if isinstance(language, str) and language.lower() not in known:
            known.append(language.lower())
    if known:
        trace.append(f"1st level: {', '.join(known)}")

    for entry in sorted(plan, key=lambda e: e.get("level") or 0):
        entry_level = entry.get("level")
        if not isinstance(entry_level, int) or entry_level > level:
            continue
        for choice in entry.get("choices") or []:
            if choice.get("slot") != "language":
                continue
            picks = choice.get("pick")
            for pick in picks if isinstance(picks, list) else [picks]:
                if isinstance(pick, str) and pick.lower() not in known:
                    known.append(pick.lower())
                    trace.append(f"L{entry_level} language: {pick.lower()}")

    owed = len(int_gain_levels(plan, level))
    unspent = [lv for lv in int_gain_levels(plan, level) if not _language_taken_at(plan, lv)]
    if unspent:
        trace.append(
            f"Intelligence rose at {', '.join(str(lv) for lv in unspent)} without a "
            f"language recorded there; {owed} increase(s) through level {level} each "
            f"grant one."
        )
    return known, trace


def _language_taken_at(plan: list[dict], level: int) -> bool:
    """Whether the language an Intelligence boost gives is recorded. One that
    names another source, such as an apex item, is not that language."""
    for entry in plan:
        if entry.get("level") != level:
            continue
        for choice in entry.get("choices") or []:
            if choice.get("slot") == "language" and choice.get("pick") and (
                choice.get("grantedBy") in (None, "intelligence")
            ):
                return True
    return False


# ------------------------------------------------------------------ feats


def _background_feats(conn: sqlite3.Connection, background_slug: str) -> list[list[Any]]:
    """The feat a background hands over at 1st level, as a legacy tuple.

    Nearly every background grants one -- Student of the Canon, Alchemical
    Crafting, Battle Medicine -- and it is a real feat with real prerequisites
    downstream, not flavour. `background_boosts.granted_items` has carried it
    since ingestion and nothing read it, so a replayed character was quietly a
    feat short of the same character exported from Pathbuilder.

    Resolved by the uuid's Foundry id rather than by the recorded name, for the
    same reason class features are: a grant's name can be the bare form of an
    entry the compendium qualifies.
    """
    row = _one(
        conn,
        "SELECT granted_items FROM background_boosts WHERE background_slug = ?",
        (background_slug,),
    )
    if not row:
        return []
    out: list[list[Any]] = []
    for grant in json.loads(row.get("granted_items") or "[]"):
        entry = None
        uuid = str(grant.get("uuid") or "")
        if uuid:
            entry = _one(
                conn,
                "SELECT name FROM entries WHERE id = ?",
                (uuid.rsplit(".", 1)[-1],),
            )
        name = (entry or {}).get("name") or grant.get("name")
        if not name:
            continue
        # "Awarded Feat" is both what Pathbuilder writes for these and what
        # `build_tools._feat_slot_bucket` already knows to exclude from the
        # feat-slot schedule -- a background's feat is a gift, not a slot the
        # character spent.
        out.append([name, None, "Awarded Feat", grant.get("level") or 1, "Background Feat"])
    return out


def _heritage_feats(conn: sqlite3.Connection, heritage_slug: str, class_slug: str = "") -> list[list[Any]]:
    """A feat granted directly by a heritage (e.g. Battle-Ready Orc -> Intimidating
    Glare), as a legacy tuple in the same shape `_background_feats` produces.

    Sourced from `item_grants`, a generic granter/grant table distinct from
    `background_boosts.granted_items` (backgrounds only) -- discovered while
    reconciling a replayed build against its Pathbuilder export, where the
    heritage's own grant showed up on the Pathbuilder side but not here.

    Limited to unconditional grants (empty `predicate`): a few heritages grant
    a *choice* of item instead of a fixed one (a non-empty predicate selecting
    among options), and this project has no ingested representation of that
    choice yet -- skipped rather than guessed at.
    """
    heritage = _entry(conn, heritage_slug, "heritages")
    if not heritage:
        return []
    rows = conn.execute(
        "SELECT e.name FROM item_grants ig JOIN entries e ON e.id = ig.granted_id "
        "WHERE ig.granter_id = ? AND (ig.predicate IS NULL OR ig.predicate = '')",
        (heritage["id"],),
    ).fetchall()
    names = [row["name"] for row in rows]
    if heritage_slug in skill_grants.HEAVY_ARMOR_CLASS:
        row = _one(conn, "SELECT raw_json FROM entries WHERE slug = ? AND pack = 'classes'", (class_slug,))
        if row and (json.loads(row["raw_json"])["system"].get("defenses") or {}).get("heavy"):
            names = [skill_grants.HEAVY_ARMOR_CLASS[heritage_slug][1]]
    return [[name, None, "Awarded Feat", 1, "Heritage Feat"] for name in names]


def _repeated_heritage_feats(conn: sqlite3.Connection, build: dict, plan: list[dict], level: int) -> list[str]:
    """Notes on feats the plan records though the heritage already gives them."""
    from . import build_tools  # which itself uses this module

    given = {
        feat[0] for feat in _heritage_feats(conn, build.get("heritage") or "", build.get("class") or "")
        if not build_tools._is_repeatable_feat(conn, feat[0])
    }
    return [
        f"The plan records {name} at level {entry['level']}, which "
        f"{_name_of(conn, build['heritage'], 'heritages')} already gives. Delete it if it was recorded for "
        f"the heritage; otherwise that slot is free for another feat."
        for entry in plan if given and isinstance(entry.get("level"), int) and entry["level"] <= level
        for choice in entry.get("choices") or [] if choice.get("slot") in _FEAT_CATEGORIES
        for pick in (choice["pick"] if isinstance(choice.get("pick"), list) else [choice.get("pick")])
        if isinstance(pick, str) and (name := _name_of(conn, pick, "feats")) in given
    ]


def _feat_grants(conn: sqlite3.Connection, feat_slug: str, level: int) -> list[list[Any]]:
    """Unconditional feats granted by a chosen feat."""
    feat = _entry(conn, feat_slug)
    if not feat:
        return []
    rows = conn.execute(
        "SELECT e.name FROM item_grants ig JOIN entries e ON e.id = ig.granted_id "
        "WHERE ig.granter_id = ? AND e.type = 'feat' "
        "AND (ig.predicate IS NULL OR ig.predicate = '')",
        (feat["id"],),
    ).fetchall()
    return [[row["name"], None, "Awarded Feat", level, "Granted Feat"] for row in rows]


def _chosen_feat_features(conn: sqlite3.Connection, plan: list[dict], level: int) -> list[dict[str, Any]]:
    """Chosen feats at or below `level`, in the `{level, name, entry_id}` shape
    `_granted_features` produces -- so a picked feat's own
    `item_proficiency_grants` raise a rank exactly the way an automatic class
    feature's do.

    This is the only path a multiclass archetype's spellcasting proficiency
    schedule has: a dedication feat grants trained, and separately-chosen
    "Expert X Spellcasting" / "Master X Spellcasting" feats raise it further
    at their own levels -- confirmed real, static `item_proficiency_grants`
    rows on all three ("Wizard Dedication" trained at 2nd, "Expert Wizard
    Spellcasting" at 12th, "Master Wizard Spellcasting" at 18th). Before this
    existed, nothing applied a chosen feat's proficiency grant at all --
    `_apply_feature_proficiencies` only ever saw a class's own automatic
    progression, so an archetype caster's proficiency never rose past
    whatever the class baseline or a `proficiencyOverride` separately stated.
    """
    features = []
    for entry in plan:
        entry_level = entry.get("level")
        if not isinstance(entry_level, int) or entry_level > level:
            continue
        for choice in entry.get("choices") or []:
            if choice.get("slot") not in _FEAT_CATEGORIES:
                continue
            picks = choice.get("pick")
            picks = picks if isinstance(picks, list) else [picks]
            for pick in picks:
                feat = _entry(conn, pick, "feats") or _entry(conn, pick, "class-features")
                if feat:
                    features.append({"level": entry_level, "name": feat["name"], "entry_id": feat["id"]})
    return features


#: An animist's primary apparition is a rules term, not just the first of
#: several, and the sheet's apparition block is built from the labels. The
#: animist archetype attunes to one apparition and has no primary.
_ALWAYS_RANKED = {("animist", "animist-apparition")}


def _subclass_labels(conn: sqlite3.Connection, class_slug: str, subclasses: dict[str, list[str]]) -> list[str]:
    """Subclass choices as `specials` lines, saying which of several leads."""
    labels = []
    for tag, picks in subclasses.items():
        ranked = len(picks) > 1 or (class_slug, tag) in _ALWAYS_RANKED
        for index, pick in enumerate(picks):
            role = f"{'Attuned' if index else 'Primary'} {tag.split('-')[-1].capitalize()}: " if ranked else ""
            labels.append(role + _name_of(conn, pick, "class-features"))
    return labels


def _replay_subclasses(
    conn: sqlite3.Connection, build: dict, plan: list[dict], level: int, all_feats: list[list[Any]]
) -> tuple[dict[str, list[str]], dict[str, int]]:
    """The subclass-style options the character has at `level`, by choice-group
    tag, and the level each was gained at.

    `build.subclasses` lists options without saying when each was gained. That
    is worked out from what asks for them over the whole plan (`all_feats`): a
    druid's second order comes with Order Explorer, an animist's third
    apparition with the 7th-level feature. A `subclass` choice in the plan
    states its own level, and need not be repeated in `build.subclasses`.
    """
    class_slug = build.get("class") or ""
    chosen: dict[str, list[str]] = {
        tag: list(value) if isinstance(value, list) else [value]
        for tag, value in (build.get("subclasses") or {}).items()
    }
    stated: dict[str, int] = {}
    for entry in plan:
        for choice in entry.get("choices") or []:
            if choice.get("slot") != "subclass" or not isinstance(entry.get("level"), int):
                continue
            picks = choice.get("pick")
            for pick in picks if isinstance(picks, list) else [picks]:
                stated.setdefault(pick, entry["level"])
                if any(pick in options for options in chosen.values()):
                    continue
                row = _one(
                    conn, "SELECT other_tags FROM entries WHERE slug = ? AND pack = 'class-features'", (pick,)
                )
                tags = json.loads((row or {}).get("other_tags") or "[]") or ["subclass"]
                chosen.setdefault(next((t for t in tags if t in chosen), tags[0]), []).append(pick)
    if not chosen:
        return {}, {}

    levels: dict[str, int] = {}
    record = {
        "class": _name_of(conn, class_slug, "classes"),
        "level": 20,
        "feats": all_feats,
        "specials": _subclass_labels(conn, class_slug, chosen),
    }
    held = passive_traits.recorded_entries(conn, record)
    # Every tag starts with the class it belongs to, which for an archetype's
    # choice is not the character's own.
    for owner in {tag.split("-")[0] for tag in chosen}:
        for option, gained in held.class_options(owner, record):
            levels[option["slug"]] = gained
    levels |= stated
    found = {tag: [p for p in picks if levels.get(p, 1) <= level] for tag, picks in chosen.items()}
    return {tag: picks for tag, picks in found.items() if picks}, levels


def option_level(conn: sqlite3.Connection, class_slug: str, tag: str, option: str) -> int:
    """The level at which a member of the class gains a subclass option, if
    nothing but the class gives it."""
    chosen = {"class": class_slug, "subclasses": {tag: option}}
    return _replay_subclasses(conn, chosen, [], 20, [])[1].get(option, 1)


def _replay_feats(conn: sqlite3.Connection, document: dict, plan: list[dict], level: int) -> list[list[Any]]:
    """Chosen feats as legacy tuples.

    The tuple is `[name, choice, category, level, slotName]`, which is what
    Pathbuilder writes and what `sheet.py` and `_validate_dedication_exclusivity`
    read positionally. A choice's `note` goes into index 1 -- the slot
    Pathbuilder calls "choice" and which agent-authored builds had already
    started using for prose, for want of anywhere better.
    """
    feats: list[list[Any]] = []

    build = document.get("build") or {}
    heritage = build.get("heritage")
    from_background = _background_feats(conn, build.get("background") or "")
    if heritage:
        feats.append([_name_of(conn, heritage, "heritages"), None, "Heritage", 1, "Heritage Feat"])
        # Once only, if the background gives it too or the plan records it.
        held = {feat[0] for feat in from_background} | {
            _name_of(conn, pick, "feats")
            for entry in plan if entry.get("level") == 1
            for choice in entry.get("choices") or [] if choice.get("slot") in _FEAT_CATEGORIES
            for pick in (choice["pick"] if isinstance(choice.get("pick"), list) else [choice.get("pick")])
            if isinstance(pick, str)
        }
        feats.extend(f for f in _heritage_feats(conn, heritage, build.get("class") or "") if f[0] not in held)

    feats.extend(from_background)

    for entry in plan:
        entry_level = entry.get("level")
        if not isinstance(entry_level, int) or entry_level > level:
            continue
        for choice in entry.get("choices") or []:
            skill_category = _SKILL_CATEGORIES.get(choice.get("slot"))
            if skill_category:
                picks = choice.get("pick")
                picks = picks if isinstance(picks, list) else [picks]
                for pick in picks:
                    feats.append(
                        [
                            pick.capitalize() if pick in SKILLS else f"{_lore_key(conn, str(pick))} Lore",
                            choice.get("note"),
                            skill_category,
                            entry_level,
                            skill_category,
                        ]
                    )
                continue
            category = _FEAT_CATEGORIES.get(choice.get("slot"))
            if not category:
                continue
            picks = choice.get("pick")
            picks = picks if isinstance(picks, list) else [picks]
            for index, pick in enumerate(picks):
                name = choice.get("label") or _name_of(conn, pick, "feats", "class-features")
                if parameter := choice.get("parameter"):
                    name = f"{name} ({', '.join(parameter) if isinstance(parameter, list) else parameter})"
                slot_name = f"{category} {entry_level}"
                if choice.get("slot") == "archetypeFeat":
                    # Pathbuilder's name for the slot, which `validate_build`
                    # counts. A list is what one slot gave, so only its first
                    # pick is certain to have spent it.
                    slot_name = f"Free Archetype {entry_level}" if index == 0 else "Archetype Feat"
                feats.append(
                    [
                        name,
                        choice.get("note"),
                        category,
                        entry_level,
                        slot_name,
                    ]
                )
                feats.extend(_feat_grants(conn, pick, entry_level))

    return feats


# ------------------------------------------------------------------ gear


def _replay_gear(conn: sqlite3.Connection, document: dict) -> dict[str, Any]:
    """Split the single `carried` list into Pathbuilder's three.

    Whether an item is a weapon, armour or kit is a fact about the item in the
    rules database, so the character file records one list and this decides.
    """
    gear = document.get("gear") or {}
    weapons: list[dict[str, Any]] = []
    armor: list[dict[str, Any]] = []
    equipment: list[list[Any]] = []
    skill_item_bonuses: dict[str, int] = {}
    speed_item_bonus = 0
    owned = {item.get("item") for item in gear.get("carried") or []}
    containers: dict[str, dict[str, Any]] = {}

    for item in gear.get("carried") or []:
        slug = item.get("item")
        inside = item.get("container")
        if inside in owned:
            box = _entry(conn, inside, "equipment")
            containers[inside] = {
                "containerName": _name_of(conn, inside, "equipment"),
                "bagOfHolding": "extradimensional" in json.loads((box or {}).get("traits") or "[]"),
                "backpack": inside == "backpack",
            }
        else:
            inside = None
        entry = _one(
            conn,
            "SELECT name, category, raw_json FROM entries WHERE slug = ? AND pack = 'equipment'",
            (slug or "",),
        )
        name = entry["name"] if entry else _name_of(conn, slug)
        quantity = item.get("quantity", 1)
        runes = list(item.get("runes") or [])
        system = json.loads(entry["raw_json"])["system"] if entry else {}
        kind = _one(
            conn,
            "SELECT type FROM entries WHERE slug = ? AND pack = 'equipment'",
            (slug or "",),
        )
        item_type = (kind or {}).get("type")

        if item_type == "weapon":
            weapons.append(
                {
                    "name": name,
                    "qty": quantity,
                    "prof": (system.get("category") or "simple"),
                    "die": (system.get("damage") or {}).get("die") or "d4",
                    "pot": max((_POTENCY[r] for r in runes if r in _POTENCY), default=0),
                    # Pathbuilder's own home for the striking tier: the rune's
                    # name, not the `increasedDice` boolean beside it.
                    "str": next(
                        (
                            _STRIKING_NAMES.get(r, "striking")
                            for r in sorted(runes, key=lambda x: -_STRIKING.get(x, 0))
                            if r in _STRIKING
                        ),
                        "",
                    ),
                    "mat": None,
                    "display": name,
                    "runes": [r for r in runes if r not in _POTENCY and r not in _STRIKING]
                    + _graded_striking(runes),
                    "increasedDice": any(r in _STRIKING for r in runes),
                    "damageType": ((system.get("damage") or {}).get("damageType") or "B")[:1].upper(),
                    "damageBonus": 0,
                    "extraDamage": [],
                    "isInventor": False,
                    "grade": item.get("grade") or "",
                    # Not a Pathbuilder field. Doubling rings copy runes onto the
                    # off-hand weapon, and the sheet has to know the difference
                    # between a rune this weapon carries and one it borrows -- the
                    # first was paid for and the second was not. Pathbuilder
                    # ignores keys it does not know.
                    "runesFrom": item.get("runesFrom") or None,
                    # Also not a Pathbuilder field -- see the schema's own
                    # `ownRunes` description. Plain doubling rings copy fundamental
                    # runes only; a property rune etched directly on this weapon
                    # is genuinely bought even while `runesFrom` is set, and this
                    # says which ones so the inventory doesn't price them at zero
                    # along with the borrowed fundamentals.
                    "ownRunes": item.get("ownRunes") or None,
                    # Also not a Pathbuilder field. `pot` above is the *effective*
                    # potency -- correct for the Strikes table, which is what a
                    # doubling ring actually hits with -- but the Inventory table
                    # needs the weapon's own, genuinely-etched tier when the two
                    # differ, or it prints a rune that was never bought.
                    "ownPotency": item.get("ownPotency"),
                    # Nor is this: Pathbuilder records a container only for the
                    # rows of `equipment`.
                    "container": inside,
                    "priceOverride": item.get("priceOverride"),
                }
            )
        elif item_type == "armor":
            worn = bool(item.get("worn"))
            for selector, value in _item_skill_bonuses(system, active=worn).items():
                skill_item_bonuses[selector] = max(skill_item_bonuses.get(selector, 0), value)
            speed_item_bonus = max(speed_item_bonus, _item_flat_bonus(system, "land-speed", worn))
            armor.append(
                {
                    "name": name,
                    "qty": quantity,
                    "prof": system.get("category") or "light",
                    "pot": max((_POTENCY[r] for r in runes if r in _POTENCY), default=0),
                    "res": next((_RESILIENT[r] for r in runes if r in _RESILIENT), ""),
                    "mat": None,
                    "display": name,
                    "worn": worn,
                    "runes": [r for r in runes if r not in _POTENCY and r not in _RESILIENT],
                    "grade": item.get("grade") or "",
                    "runesFrom": item.get("runesFrom") or None,
                    "ownRunes": item.get("ownRunes") or None,
                    "priceOverride": item.get("priceOverride"),
                    "container": inside,
                }
            )
        else:
            invested = bool(item.get("invested"))
            # Not every worn magic item needs a daily investiture slot to
            # work -- Belt of Good Health's own entry carries no `invested`
            # trait at all, unlike Boots of Bounding, which does.
            needs_investiture = "invested" in ((system.get("traits") or {}).get("value") or [])
            active = invested if needs_investiture else True
            for selector, value in _item_skill_bonuses(system, active=active).items():
                skill_item_bonuses[selector] = max(skill_item_bonuses.get(selector, 0), value)
            speed_item_bonus = max(speed_item_bonus, _item_flat_bonus(system, "land-speed", active))
            price_override = item.get("priceOverride")
            if price_override is not None:
                # A dict row, not the bare Pathbuilder-shaped list -- the only
                # way to carry a manual price alongside the invested flag.
                # `_inventory` already accepts either shape for `equipment`.
                equipment.append(
                    {
                        "name": name, "qty": quantity, "invested": invested,
                        "priceOverride": price_override, "container": inside,
                    }
                )
                continue
            row: list[Any] = [name, quantity]
            if inside:
                row.append(inside)
            if invested:
                row.append("Invested")
            equipment.append(row)

    currency = gear.get("currency") or {}
    return {
        "weapons": weapons,
        "armor": armor,
        "equipment": equipment,
        "equipmentContainers": containers,
        "money": {coin: currency.get(coin, 0) for coin in ("cp", "sp", "gp", "pp")},
        # Not a Pathbuilder field -- see `_item_skill_bonuses`. Pathbuilder
        # itself folds a worn item's skill bonus into the total it prints and
        # exports no separate line for it, so there is nowhere else for this
        # to come from; `calculate_derived_stats` and the sheet's skill table
        # both add it in rather than repeat the lookup.
        "skillItemBonuses": skill_item_bonuses,
        # Also not a Pathbuilder field -- see `_item_flat_bonus`.
        "speedItemBonus": speed_item_bonus,
    }


def _casting_tradition(conn: sqlite3.Connection, document: dict, class_slug: str) -> str | None:
    """The tradition the class's own casting proficiency applies to: its first
    slot-casting entry's, or for a class with only focus spells (Champion),
    theirs."""
    spellcasting = document.get("spellcasting") or {}
    entries = spellcasting.get("entries") or []
    for kinds in (("prepared", "spontaneous"), ("focus",)):
        for entry in entries:
            if entry.get("type") in kinds:
                return entry.get("tradition")
    return casting.class_statement(conn, class_slug)[0] if spellcasting.get("focusSpells") else None


def _replay_spellcasting(
    conn: sqlite3.Connection,
    document: dict,
    proficiencies: dict[str, int],
    *,
    level: int,
    class_slug: str,
    key_ability: str,
    chosen_features: list[dict[str, Any]],
    feat_slugs: set,
) -> tuple[list[dict[str, Any]], dict[str, Any], int, list[str]]:
    """Spellcasting entries in Pathbuilder's `spellCasters` shape, its `focus`
    block, the focus pool and any notes.

    An entry that doesn't record its casting attribute gets the one the rules
    text states for its source (#10). Failing that, `_derivation.notes` says
    what was assumed: a mental key attribute, or nothing at all, since no class
    casts with a physical one."""
    spellcasting = document.get("spellcasting") or {}
    entries = spellcasting.get("entries") or []
    statements = casting.feat_statements(conn, [f["entry_id"] for f in chosen_features])
    slot_entries = [e for e in entries if e.get("type") in ("prepared", "spontaneous")]
    notes: list[str] = []
    fallback = casting.mental_key({"keyability": key_ability})
    consequence = (
        f"the class's key attribute, {fallback}, is assumed"
        if fallback
        else "there is no spell attack or DC for it"
    )

    def slot_ability(entry: dict[str, Any]) -> str | None:
        if entry.get("ability"):
            return entry["ability"]
        # The class's own casting is listed first; a later entry of another
        # tradition is an archetype's.
        if entry.get("tradition") == slot_entries[0].get("tradition"):
            if own := casting.class_statement(conn, class_slug, key_ability)[1]:
                return own
        stated = {ability for _, (_, ability) in statements}
        return stated.pop() if len(stated) == 1 else None

    casters: list[dict[str, Any]] = []
    for entry in entries:
        tradition = entry.get("tradition")
        if entry.get("type") == "focus":
            continue
        ability = entry.get("ability") or ("cha" if entry.get("type") == "innate" else slot_ability(entry))
        if not ability:
            ability = fallback
            notes.append(
                f"The spellcasting entry {entry.get('name')!r} doesn't record its casting "
                f"attribute, so {consequence}. Set `ability` on it."
            )
        # Class-progression-derived proficiency lands under the
        # `_CASTING_KEYS` form ("castingDivine"), but a `proficiencyOverride`
        # -- the only way a Cleric's spellcasting proficiency reaches trained
        # today, since derivation itself doesn't yet grant it -- is written
        # under the bare tradition name ("divine"), matching the schema's own
        # "keys are the proficiency's name" convention and the two forms
        # `build_tools.calculate_derived_stats` already checks. Missing this
        # fallback here left every override-sourced casting proficiency
        # invisible to the sheet's Spell DC/attack, which reads this field
        # rather than recomputing it.
        casting_proficiency = max(
            proficiencies.get(_CASTING_KEYS.get(tradition, ""), 0),
            proficiencies.get(tradition or "", 0),
        )
        spells = []
        for rank, slugs in sorted((entry.get("spells") or {}).items(), key=lambda kv: int(kv[0])):
            spells.append(
                {
                    "spellLevel": int(rank),
                    "list": [_name_of(conn, s, "spells") for s in slugs or []],
                }
            )
        caster = {
            "name": entry.get("name"),
            "magicTradition": tradition,
            "spellcastingType": entry.get("type"),
            "ability": ability,
            "proficiency": casting_proficiency,
            "focusPoints": 0,
            "innate": entry.get("type") == "innate",
            "spells": spells,
            "prepared": [],
            "blendedSpells": [],
        }
        caster["proficiency"] = casting.caster_statistic({"level": level}, caster)[2]
        casters.append(caster)

    # (slug, tradition, ability) of every focus spell, however it was recorded.
    recorded = [
        (slug, entry.get("tradition"), entry.get("ability"))
        for entry in entries
        if entry.get("type") == "focus"
        for _, slugs in sorted((entry.get("spells") or {}).items(), key=lambda kv: int(kv[0]))
        for slug in slugs or []
    ]
    in_entries = {slug for slug, _, _ in recorded}
    recorded += [(s, None, None) for s in spellcasting.get("focusSpells") or [] if s not in in_entries]

    focus: dict[str, Any] = {}
    unknown: list[str] = []
    for slug, tradition, ability in recorded:
        spell = _one(
            conn, "SELECT id, name, traits FROM entries WHERE slug = ? AND pack = 'spells'", (slug,)
        ) or {"id": "", "name": slug, "traits": "[]"}
        if not (tradition and ability):
            stated = casting.focus_statement(conn, spell, class_slug, key_ability, feat_slugs, statements)
            if not stated[1] and slot_entries:
                stated = (slot_entries[0].get("tradition"), slot_ability(slot_entries[0]))
            ability = ability or stated[1]
            # A class whose text leaves the tradition to a choice (Monk's qi
            # spells are divine or occult) gets the one it is trained in.
            trained = [t for t in casting.TRADITIONS if casting.tradition_rank({"proficiencies": proficiencies}, t)]
            tradition = (
                tradition
                or stated[0]
                or (slot_entries[0].get("tradition") if slot_entries else None)
                or (trained[0] if len(trained) == 1 else None)
                or (casters[0]["magicTradition"] if casters else "divine")
            )
        if not ability:
            ability = fallback
            unknown.append(spell["name"])
        # Pathbuilder nests the focus block by tradition, then attribute.
        rank = max(casting.tradition_rank({"proficiencies": proficiencies}, tradition), 2)
        block = focus.setdefault(tradition, {}).setdefault(
            ability or "", {"proficiency": rank, "focusCantrips": [], "focusSpells": []}
        )
        cantrip = "cantrip" in json.loads(spell["traits"] or "[]")
        block["focusCantrips" if cantrip else "focusSpells"].append(spell["name"])
    if unknown:
        notes.append(
            f"Nothing recorded says which attribute the focus spells {', '.join(unknown)} use, "
            f"so {consequence}. List them in a spellcasting entry of type 'focus' with its "
            f"`ability`."
        )
    return casters, focus, spellcasting.get("focusPoints", 0), notes


# -------------------------------------------------------------- overrides


#: What an override's key can name, by its lowercased spelling. A tradition is
#: that tradition's spellcasting proficiency.
_OVERRIDE_KEYS = {
    key.lower(): key
    for key in (
        *SKILLS, "perception", "fortitude", "reflex", "will", "classDC",
        "simple", "martial", "advanced", "unarmed", "unarmored", "light", "medium", "heavy",
        *_CASTING_KEYS.values(),
    )
} | _CASTING_KEYS


def _stated_ranks(document: dict, level: int) -> dict[str, tuple[int | None, int]]:
    """{proficiency: (level it was granted at, rank)} for each override in
    effect at `level`. An override with no recorded level applies from 1st
    onward, since most of those (e.g. a Pathbuilder import that cannot say
    which level granted the rank) don't know any better."""
    stated = {}
    for name, override in (document.get("proficiencyOverrides") or {}).items():
        override = override or {}
        granted_at = override.get("level")
        if granted_at is None or granted_at <= level:
            stated[name] = (granted_at, ch.RANK_VALUES.get(override.get("rank"), 0))
    return stated


def _check_overrides(
    document: dict, level: int, conn: sqlite3.Connection, stated: dict[str, tuple[int | None, int]],
    reported: Iterable[str] = (),
) -> tuple[dict[str, list[str]], list[str]]:
    """Which overrides derivation has caught up with, and notes saying so.

    Each is held against the plan replayed without any, at the level the
    override speaks for: the one it records, or else where the character
    stands. A rank the class passes later on doesn't make an override that was
    needed until then superfluous.
    """
    found: dict[str, list[str]] = {"redundant": [], "contradicting": [], "unknown": []}
    current = (document.get("identity") or {}).get("currentLevel") or 1
    bare = {key: value for key, value in document.items() if key != "proficiencyOverrides"}
    derived: dict[int, dict[str, int]] = {}
    notes: list[str] = []
    for name, (granted_at, rank) in sorted(stated.items()):
        key = _OVERRIDE_KEYS.get(name.lower())
        if key is None:
            found["unknown"].append(name)
            continue
        at = granted_at or min(level, current)
        if at not in derived:
            derived[at] = _replay(bare, at, conn)["proficiencies"]
        have = derived[at].get(key, 0)
        if have == rank:
            found["redundant"].append(name)
        elif have > rank:
            found["contradicting"].append(name)
            notes.append(
                f"proficiencyOverrides says {name} is {ch.RANK_NAMES[rank // 2]} at level {at}, but the "
                f"plan already makes it {ch.RANK_NAMES[have // 2]}, which is what this result uses. "
                f"One of the two is wrong."
            )
    # `reported`: those that another note already covers.
    if superfluous := [name for name in found["redundant"] if name not in reported]:
        notes.append(
            f"proficiencyOverrides for {', '.join(superfluous)} no longer "
            f"raise anything -- derivation already reaches that rank. They can "
            f"be deleted."
        )
    if found["unknown"]:
        notes.append(
            f"proficiencyOverrides for {', '.join(found['unknown'])} name no proficiency, so nothing "
            f"uses them. A Lore is trained by a skillTraining choice in the plan."
        )
    return found, notes


# ------------------------------------------------------------------ main


def at_level(document: Any, level: int | None, conn: sqlite3.Connection) -> dict[str, Any]:
    """Replay a character file into their state at `level`.

    Returns a Pathbuilder-shaped build dict -- the same shape
    `build_calculate_derived_stats`, `build_validate_build` and
    `build_render_character_sheet` already take -- with an extra `_derivation`
    key recording what was computed and what could not be. Underscore-prefixed
    keys are stripped by `to_pathbuilder_export`, so they never reach a
    Pathbuilder file.

    `level` defaults to `identity.currentLevel`. Asking for a level above the
    plan's coverage is allowed and produces the character as far as the plan
    goes, with a note saying so; that is how a partially-planned build is
    inspected.

    A document that doesn't match the schema is still replayed where it can be,
    with what is wrong with it in `_derivation.schema_errors`: a misspelled key
    would otherwise drop a choice without a word. Where it can't, the
    ValueError says what is wrong instead.
    """
    document = ch.to_plain(document)
    problems = ch.replay_problems(document)
    try:
        build = _replay(document, level, conn)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        if not problems:
            raise
        reason = f"{str(exc).rstrip('.')}. " if isinstance(exc, ValueError) else ""
        raise ValueError(
            f"This character document can't be replayed. {reason}It doesn't match the character schema: "
            f"{ch.summarize_problems(problems, 10)}"
        ) from exc
    derivation = build["_derivation"]
    derivation["schema_errors"] = problems
    if problems:
        derivation["notes"].append(ch.schema_warning(problems))
    return build


def _replay(document: dict[str, Any], level: int | None, conn: sqlite3.Connection) -> dict[str, Any]:
    """`at_level` for a plain document, taking its shape for granted."""
    identity = document.get("identity") or {}
    build = document.get("build") or {}
    plan = sorted(
        document.get("plan") or [], key=lambda e: e["level"] if isinstance(e.get("level"), int) else 0
    )

    if level is None:
        level = identity.get("currentLevel") or 1
    if not isinstance(level, int) or not 1 <= level <= 20:
        raise ValueError(f"level must be between 1 and 20, got {level!r}")

    class_slug = build.get("class") or ""
    progression = _one(conn, "SELECT * FROM class_progression WHERE class_slug = ?", (class_slug,))
    if progression is None:
        raise ValueError(
            f"No class progression for {class_slug!r}. " f"The build's `class` must be a class slug."
        )

    ancestry_row = (
        _one(
            conn,
            "SELECT hp, size, vision FROM ancestry_boosts WHERE ancestry_slug = ?",
            (build.get("ancestry") or "",),
        )
        or {}
    )
    # Speed is not in ancestry_boosts; it lives in the ancestry entry itself.
    # It matters more than it looks: a dwarf's 20 feet changes what a turn can
    # reach, and defaulting every ancestry to 25 would be silently wrong for
    # exactly the ancestries that care.
    ancestry_entry = _one(
        conn,
        "SELECT raw_json FROM entries WHERE slug = ? AND pack = 'ancestries'",
        (build.get("ancestry") or "",),
    )
    ancestry_system = json.loads(ancestry_entry["raw_json"])["system"] if ancestry_entry else {}

    notes: list[str] = []
    planned = {e.get("level") for e in plan if isinstance(e.get("level"), int)}
    missing = [n for n in range(1, level + 1) if n not in planned]
    if missing:
        notes.append(
            f"The plan has no entry for level{'s' if len(missing) > 1 else ''} "
            f"{', '.join(str(n) for n in missing)}; choices from those levels are "
            f"absent from this result."
        )

    abilities, breakdown, boost_notes = _replay_attributes(plan, level)
    abilities, apex, apex_notes = apex_items.apply(conn, document, abilities)
    notes += boost_notes + apex_notes

    tradition = _casting_tradition(conn, document, class_slug)
    all_feats = _replay_feats(conn, document, plan, 20)
    feats = [feat for feat in all_feats if feat[3] <= level]
    subclasses, option_levels = _replay_subclasses(conn, build, plan, level, all_feats)
    features = _granted_features(conn, progression, level, {"subclasses": subclasses})
    specials = [
        *(f["name"] for f in features),
        *([_name_of(conn, build["heritage"], "heritages")] if build.get("heritage") else []),
        *_subclass_labels(conn, class_slug, subclasses),
    ]
    chosen_features = _chosen_feat_features(conn, plan, level)
    record = {
        "class": _name_of(conn, class_slug, "classes"),
        "level": level,
        "ancestry": _name_of(conn, build.get("ancestry"), "ancestries"),
        "heritage": _name_of(conn, build["heritage"], "heritages") if build.get("heritage") else None,
        "background": _name_of(conn, build.get("background"), "backgrounds"),
        "deity": _name_of(conn, build["deity"], "deities") if build.get("deity") else None,
        "feats": feats,
        "specials": specials,
    }
    held = passive_traits.recorded_entries(conn, record)
    proficiencies, prof_trace = _feature_ranks(
        conn, progression, class_slug, tradition, features + chosen_features, held
    )
    prof_trace += _apply_canny_acumen(plan, level, proficiencies)
    languages, language_trace = _replay_languages(document, plan, level)
    stated = _stated_ranks(document, level)
    granted = skill_grants.derive(held, record, tradition=tradition, levels=option_levels)
    skills = _SkillReplay(
        conn, document, progression, plan, level, proficiencies,
        {name.lower(): s for name, s in stated.items() if name.lower() in SKILLS and s[0] is not None},
        sorted(
            granted + _feat_skills(conn, plan, feats, level, build.get("background") or ""), key=lambda g: g.level
        ),
        skill_grants.archetypes(held),
        skill_grants.extra_increases(held, granted),
        identity.get("currentLevel") or 1,
    )
    skill_notes = skills.notes + _repeated_heritage_feats(conn, build, plan, level)
    notes += skill_notes + skills.increases.notes
    # The Advancement page prints what a level gave, so a recorded pick that
    # gave nothing makes way for the grant that did.
    for idle in skills.idle:
        at = next(
            (i for i in range(len(feats) - 1, -1, -1) if (feats[i][2], feats[i][3], feats[i][0]) == idle), None
        )
        if at is not None:
            del feats[at]
    feats += skills.rows()

    # A skill granted at a known level is already in; the rest are stated as
    # they finally are.
    for name, (_, rank) in stated.items():
        key = _OVERRIDE_KEYS.get(name.lower(), name)
        proficiencies[key] = max(proficiencies.get(key, 0), rank)
    override_findings, override_notes = _check_overrides(document, level, conn, stated, skills.increases.swallowing)
    notes += override_notes

    feat_slugs = {
        pick
        for entry in plan
        if (entry.get("level") or 21) <= level
        for choice in entry.get("choices") or []
        for pick in (choice.get("pick") if isinstance(choice.get("pick"), list) else [choice.get("pick")])
    }
    gear = _replay_gear(conn, document)
    ancestry_hp, ancestry_hp_notes = hit_points.ancestry(held, ancestry_row.get("hp") or 8)
    hp = hit_points.derive(
        conn, {**record, **{key: gear[key] for key in ("weapons", "armor", "equipment")}}, held
    )
    speed_feat_bonus = _feat_flat_bonus(conn, feat_slugs, "land-speed") + _feature_speed_bonus(
        conn, features, (document.get("build") or {}).get("heritage"), level, _is_armored(gear["armor"])
    )

    # A class offering a choice -- Ranger, Fighter, Monk and Champion all key
    # Strength *or* Dexterity -- has no single right answer in the rules data,
    # and taking the first listed silently made every Strength Ranger a
    # Dexterity one: two points of class DC, and with it the save DC of every
    # critical specialization effect the character lands.
    options = json.loads(progression.get("key_ability") or "[]")
    chosen = str(((document.get("build") or {}).get("keyAttribute") or "")).lower()
    if options:
        key_ability = chosen if chosen in options else options[0]
    else:
        # Psychic's key attribute is set by its subconscious mind, so the class item lists no options at
        # all. Falling back to "str" ignored the plan's own choice and understated class DC by up to 4.
        key_ability = chosen if chosen in ("str", "dex", "con", "int", "wis", "cha") else "int"

    casters, focus, focus_points, casting_notes = _replay_spellcasting(
        conn,
        document,
        proficiencies,
        level=level,
        class_slug=class_slug,
        key_ability=key_ability,
        chosen_features=chosen_features,
        feat_slugs=feat_slugs,
    )
    notes += casting_notes

    return {
        "name": identity.get("name"),
        "portrait": identity.get("portrait"),
        "explorationActivity": (document.get("story") or {}).get("explorationActivity"),
        "class": _name_of(conn, class_slug, "classes"),
        "dualClass": None,
        "level": level,
        "xp": 0,
        "ancestry": _name_of(conn, build.get("ancestry"), "ancestries"),
        "heritage": _name_of(conn, build.get("heritage"), "heritages") if build.get("heritage") else None,
        "background": _name_of(conn, build.get("background"), "backgrounds"),
        "alignment": "N",
        "gender": "Not set",
        "age": "Not set",
        "deity": _name_of(conn, build.get("deity"), "deities") if build.get("deity") else None,
        "size": _SIZES.get(ancestry_row.get("size") or "med", (2, "Medium"))[0],
        "sizeName": _SIZES.get(ancestry_row.get("size") or "med", (2, "Medium"))[1],
        "keyability": key_ability,
        "languages": [lang.capitalize() for lang in languages],
        "rituals": [],
        "resistances": [],
        "inventorMods": [],
        "abilities": {**abilities, "breakdown": breakdown},
        "attributes": {
            "ancestryhp": ancestry_hp,
            "classhp": progression.get("hp") or 8,
            "bonushp": hp["flat"],
            "bonushpPerLevel": hp["per_level"],
            # Folded directly into `speed` rather than the sibling
            # `speedBonus` field below: nothing in this project reads
            # `speedBonus` at all (Pathbuilder computes it Pathbuilder-side,
            # this project does not), so neither a worn item's flat Speed
            # bonus (Boots of Bounding) nor a feat's (Fleet, via
            # `_feat_flat_bonus`) would otherwise reach the printed total.
            "speed": (ancestry_system.get("speed") or 25) + gear["speedItemBonus"] + speed_feat_bonus,
            "speedBonus": 0,
        },
        "proficiencies": proficiencies,
        "mods": {},
        "feats": feats,
        "specials": specials,
        "lores": skills.lores,
        "equipmentContainers": gear["equipmentContainers"],
        "equipment": gear["equipment"],
        "specificProficiencies": {
            "trained": [],
            "expert": [],
            "master": [],
            "legendary": [],
        },
        "weapons": gear["weapons"],
        "money": gear["money"],
        "armor": gear["armor"],
        "skillItemBonuses": gear["skillItemBonuses"],
        # Not a Pathbuilder field either, and present only when a variant is
        # in use; `variants.active` reads it.
        **({"variantRules": list(build["variantRules"])} if build.get("variantRules") else {}),
        # Also not a Pathbuilder field. Filtered to what had already happened
        # by `level` -- the same "a sheet for an earlier level shows less"
        # rule `plan` itself follows -- rather than always showing the whole
        # history regardless of which level is being viewed.
        "ledger": [e for e in (document.get("ledger") or []) if (e.get("level") or 1) <= level],
        # Tactical quick reference is authored for the character at their
        # current active level, and omitted when previewing other levels.
        "quickReference": (
            document.get("quickReference") if level == (identity.get("currentLevel") or 1) else None
        ),
        "spellCasters": casters,
        "focusPoints": focus_points,
        "focus": focus,
        "formula": [],
        "pets": [],
        "familiars": [],
        "_derivation": {
            "level": level,
            "source": "plan",
            "proficiency_grants": prof_trace,
            "skill_grants": skills.trace,
            "granted_skills": skills.granted,
            "open_skill_picks": skills.open_picks,
            "skill_notes": skill_notes,
            "skill_increase_notes": skills.increases.notes,
            "language_grants": language_trace,
            "automatic_features": [f"L{f['level']} {f['name']}" for f in features],
            "apex": apex,
            "apex_notes": apex_notes,
            "hit_points": {
                "counted": hp["counted"],
                "not_counted": ancestry_hp_notes + hp["not_counted"],
                "unnamed": hp["unnamed"],
            },
            "redundant_overrides": override_findings["redundant"],
            "contradicting_overrides": override_findings["contradicting"],
            "unknown_overrides": override_findings["unknown"],
            "notes": notes,
        },
    }
