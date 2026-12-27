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
  a subclass option or heritage gives, are rule elements, and so is a rank that
  depends on the character's others or that the player chooses (`rank_rules`).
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
no `skillTraining` choice for. `_derivation.open_rank_picks` does the same for a
save or the like that a class feature or feat has the player choose, and for a
benefit that a heritage or background does (`entry_choices`), and
`_derivation.open_feat_picks` for a feat of the player's choice (`feat_picks`).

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

from . import access
from . import apex as apex_items
from . import awarded_feats
from . import background_skills
from . import casting
from . import class_archetypes
from . import class_dcs
from . import class_skills
from . import chronicle
from . import elemental_list
from . import entry_choices
from . import feat_picks
from . import feat_skill_grants
from . import hit_points
from . import level_state
from . import lookup
from . import passive_traits
from . import rank_rules
from . import recorded_subclasses
from . import skill_grants
from . import speeds
from . import statistic_bonuses
from . import variants
from . import weapon_ranks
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

#: The kinds of fundamental rune, which Pathbuilder has fields for. Property
#: runes stay in the `runes` list, which is where the sheet reads them from.
_WEAPON_RUNES = ("weapon-potency", "striking")
_ARMOR_RUNES = ("armor-potency", "resilient")


def _graded_striking(tier: int) -> list[str]:
    """The name of a striking rune above plain striking, if it is one.

    `increasedDice` is a boolean, so collapsing every tier into it made greater
    and major striking come back out as plain striking -- a die or two of damage
    lost on the way to the sheet. Pathbuilder itself carries a graded rune by
    name in the `runes` list alongside the boolean, and so does this."""
    return [m.rune_label("striking", tier)] if tier > 1 else []


#: Foundry's size codes into Pathbuilder's numeric size and its display name.
_SIZES = {
    "tiny": (0, "Tiny"),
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
    # A feat that something gives without a slot, such as the dedication of an
    # eldritch trickster. `other` picks that aren't feats never get this far:
    # see `_only_feats_as_other`.
    "other": "Awarded Feat",
}

#: The slot name of a feat recorded as an `other` choice.
_OTHER = "Other"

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
    row = lookup.first(conn, "slug", slug, pack, "id, name, slug, pack, level, traits")
    return dict(row) if row else None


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
            # Gradual Attribute Boosts spreads the last set over 17th to 20th
            # level, and nothing in a set can finish what another part of it began.
            wasted = [a for a in free if scores[a] % 2 == 1 and scores[a] > 10]
            if wasted and entry_level >= variants.GRADUAL_BOOST_SETS[-1][0]:
                notes.append(
                    f"Level {entry_level} boosts leave {', '.join(sorted(wasted))} on an odd "
                    f"score. No later set of boosts can finish the half-step, so "
                    f"those points buy nothing."
                )

    return scores, breakdown, notes


# ---------------------------------------------------------- proficiencies


#: The key a spellcasting rank has until `_replay` files it under traditions.
#: A character has one rank, whatever they cast: a dedication makes you "trained
#: in the spell attack modifier and spell DC statistics", and Expert
#: Spellcasting "an expert in spell attack modifiers and spell DCs" (Player Core
#: pg. 215, AoN Rules.aspx?ID=2132). Before the Remaster that was "of the
#: appropriate magical tradition" (Rules.aspx?ID=170), and the rank could "vary
#: from one spell to another", which Player Core pg. 403 leaves out.
_SPELL_RANK = "spellcasting"


def _starting_spell_rank(conn: sqlite3.Connection, class_slug: str) -> int:
    """The class item's own `system.spellcasting`: 1 for every class trained in
    spell attacks and DCs from the start, and 0 for the rest (see
    `_insert_class_spell_progression`). `class_progression` has no column for it."""
    row = _one(conn, "SELECT raw_json FROM entries WHERE slug = ? AND pack = 'classes'", (class_slug,))
    rank = json.loads(row["raw_json"]).get("system", {}).get("spellcasting") if row else None
    return _rank_to_project(rank) if isinstance(rank, int) else 0


def _class_baseline(conn: sqlite3.Connection, progression: dict, class_slug: str) -> dict[str, int]:
    """The class's proficiency ranks at 1st level, spellcasting under `_SPELL_RANK`."""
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
    proficiencies[_SPELL_RANK] = _starting_spell_rank(conn, class_slug)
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
    concrete subclass-specific entry -- see `_resolve_dynamic_feature`. Its
    `subclasses` are by choice group, as `_replay_subclasses` has them. Optional
    so callers with no subclass context (nothing currently needs one) still
    work; such a placeholder simply keeps contributing no grants, as before.
    """
    granted = json.loads(progression.get("granted_items") or "[]")
    archetype = class_archetypes.of_options(
        conn, progression.get("class_slug") or "", (build or {}).get("subclasses") or {}
    )
    features = []
    for item in class_archetypes.features(conn, archetype, granted):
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
    denied: set[tuple[str, str]] = frozenset(),
) -> list[str]:
    """Raise ranks according to what each granted feature confers, but for the
    (entry id, key) pairs in `denied`.

    A key equal to the class's own slug is that class's Class DC -- Foundry
    stores it under the class name.
    """
    trace: list[str] = []
    for feature in features:
        rows = conn.execute(
            "SELECT key, rank FROM item_proficiency_grants WHERE entry_id = ?",
            (feature["entry_id"],),
        ).fetchall()
        for row in rows:
            key, rank = row["key"], _rank_to_project(row["rank"])
            if (feature["entry_id"], key) in denied:
                continue
            if key == class_slug:
                key = "classDC"
            if rank > proficiencies.get(key, 0):
                proficiencies[key] = rank
                gained = f"L{feature['level']} " if feature.get("level") else ""
                trace.append(f"{gained}{feature['name']}: {key}")
    return trace


def _feature_ranks(
    conn: sqlite3.Connection,
    progression: dict,
    class_slug: str,
    features: list[dict[str, Any]],
    held: Any,
    rules: rank_rules.RankRules,
) -> tuple[dict[str, int], list[str]]:
    """The class's 1st-level ranks raised by `features` and everything else
    held, and a trace of what raised them.

    `item_proficiency_grants` has only what a feature gives every class that
    gets it. What it gives some of them is a rule element with a condition:
    Weapon Expertise makes a champion expert in martial weapons but not a
    druid, and a Ruffian's medium armor rises with their light armor. `rules`
    has those of everything held, but for spellcasting.
    """
    proficiencies = _class_baseline(conn, progression, class_slug)
    for id_, key in held.denied:
        if held.held[id_]["pack"] == "classes":
            proficiencies[key] = 0
    # What a subclass option, or a feat given by another, grants besides.
    counted = {f["entry_id"] for f in features}
    also_held = [{"name": e["name"], "entry_id": i} for i, e in held.held.items() if i not in counted]
    trace = _apply_feature_proficiencies(conn, proficiencies, features + also_held, class_slug, held.denied)
    for entry, rank in casting.conditional_ranks(held):
        if (rank := _rank_to_project(rank)) > proficiencies[_SPELL_RANK]:
            proficiencies[_SPELL_RANK] = rank
            trace.append(f"{entry['name']}: {_SPELL_RANK}")
    return proficiencies, trace + rules.apply(proficiencies)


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
    ranks, _ = _feature_ranks(conn, progression, class_slug, features, held, rank_rules.RankRules(held, []))
    spell_rank = ranks.pop(_SPELL_RANK)
    if tradition and spell_rank:
        ranks[_CASTING_KEYS[tradition]] = spell_rank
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
                    # The feat that General Training gave. An import has its name.
                    add("slug", re.sub(r"[^a-z0-9]+", "-", parameter.lower().replace("'", "")).strip("-"), entry["level"])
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
        background: entry_choices.SkillChoice | None = None,
    ):
        self.conn, self.plan, self.level, self.stated = conn, plan, level, stated
        self.build = document.get("build") or {}
        self.progression = progression
        self.grants = grants
        self.background = background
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
        hidden = ("grant", "settled", "attributed", "if_trained", "note")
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
        origin = ("background", _name_of(self.conn, slug, "backgrounds"), 1)
        chosen = self._background_choice(slug, origin[1])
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
        fixed = [*(granted.get("fixed") or []), *([chosen] if chosen else [])]
        for kind, name in [("skill", s) for s in fixed] + [("lore", n) for n in lores if n]:
            key = self.skills.key(kind, name)
            if self.skills.rank(key):
                self._already_trained(1, kind, key, origin[1], (slug,))
            key = self.skills.raise_to(kind, name, 2, origin)
            self.trace.append(f"background grants {self.skills.label(key) if kind == 'lore' else name}")

    def _background_choice(self, slug: str, name: str) -> str | None:
        """The skill taken in the background, for it to train, if the plan says
        which that is. One that is only a pick among the others of its level
        stays that; one that isn't recorded at all is left open."""
        choice = self.background
        if choice is None:
            return None
        if choice.told_by == "level" or choice.unclear:
            self.allowed[1] += 1
            return None
        if choice.skill is None:
            deity = slug in entry_choices.BY_DEITY and not choice.options
            self._open_choice(skill_grants.Grant(
                "skill", None, tuple(choice.options) if choice.options else None, skill_grants.TRAINED, 1, name,
                (slug, "deity") if deity else (slug,),
            ))
        return choice.skill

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
        if {"deity", *skill_grants.DEITY_SKILL}.intersection(grant.granted_by) and not grant.options:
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
            pick["note"] = (
                f"{pick['reason']}. {choose}: add a skillTraining choice at level {pick['level']} with "
                f"grantedBy {pick['granted_by'][0]!r}"
                + (", or a skillIncrease choice if it was trained already." if pick["if_trained"] == "expert" else ".")
            )
            self.notes.append(pick["note"])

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

    A grant's own `level` is not when it is gained: no background's text gives
    a feat later, and the one that has a level there other than 1 (Archival
    Assistant, 2) says only "You gain the Assured Identification skill feat".
    """
    row = _one(
        conn,
        "SELECT granted_items FROM background_boosts WHERE background_slug = ?",
        (background_slug,),
    )
    if not row:
        return []
    if background_slug in entry_choices.FROM_TEXT:
        return []  # the player's choice of these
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
        out.append([name, None, "Awarded Feat", 1, "Background Feat"])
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
    choice yet -- skipped rather than guessed at. An action it grants (Jinxed
    Halfling's Jinx) is listed too, for its card on the sheet, but not a suit
    of armor that stands for its hide.
    """
    heritage = _entry(conn, heritage_slug, "heritages")
    if not heritage:
        return []
    rows = conn.execute(
        "SELECT e.name FROM item_grants ig JOIN entries e ON e.id = ig.granted_id "
        "WHERE ig.granter_id = ? AND e.type IN ('feat', 'action') "
        "AND (ig.predicate IS NULL OR ig.predicate = '')",
        (heritage["id"],),
    ).fetchall()
    names = [row["name"] for row in rows]
    if heritage_slug in skill_grants.HEAVY_ARMOR_CLASS:
        row = _one(conn, "SELECT raw_json FROM entries WHERE slug = ? AND pack = 'classes'", (class_slug,))
        if row and (json.loads(row["raw_json"])["system"].get("defenses") or {}).get("heavy"):
            names = [skill_grants.HEAVY_ARMOR_CLASS[heritage_slug][1]]
    return [[name, None, "Awarded Feat", 1, "Heritage Feat"] for name in names]


def _repeated_feats(
    conn: sqlite3.Connection, build: dict, plan: list[dict], level: int, awards: list[awarded_feats.Award]
) -> list[str]:
    """Notes on feats the plan records though the heritage, a class feature or
    a subclass option gives them as well."""
    from . import build_tools  # which itself uses this module

    given = {award.name: (award.source, award.level) for award in awards if not award.repeatable}
    for feat in _heritage_feats(conn, build.get("heritage") or "", build.get("class") or ""):
        if not build_tools._is_repeatable_feat(conn, feat[0]):
            given[feat[0]] = (_name_of(conn, build["heritage"], "heritages"), 1)
    return [
        f"The plan records {name} at level {at}, which {given[name][0]} "
        + ("already gives." if given[name][1] <= at else f"gives at level {given[name][1]}.")
        + " Delete it if it was recorded for that; otherwise that slot is free for another feat."
        for name, at in _picked_feats(conn, plan, level) if name in given
    ]


def _picked_feats(conn: sqlite3.Connection, plan: list[dict], level: int) -> list[tuple[str, int]]:
    """(name, level) of every feat the plan spends a slot on by `level`."""
    return [
        (_name_of(conn, pick, "feats"), entry["level"])
        for entry in plan if isinstance(entry.get("level"), int) and entry["level"] <= level
        for choice in entry.get("choices") or []
        if choice.get("slot") in _FEAT_CATEGORIES and choice["slot"] != "other"
        for pick in (choice["pick"] if isinstance(choice.get("pick"), list) else [choice.get("pick")])
        if isinstance(pick, str)
    ]


def _only_feats_as_other(conn: sqlite3.Connection, plan: list[dict]) -> list[dict]:
    """The plan, with only the feats left in its `other` choices. The schema
    has that slot for anything it doesn't name, and replay reads nothing else
    from it but a list of skills in `parameter` and what was chosen in a class
    feature (`_chosen_in`)."""

    def kept(choice: dict) -> dict:
        if choice.get("slot") != "other":
            return choice
        picks = choice["pick"] if isinstance(choice.get("pick"), list) else [choice.get("pick")]
        feats = [p for p in picks if isinstance(p, str) and _entry(conn, p, "feats")]
        return {**choice, "pick": feats} if feats else {**choice, "slot": None}

    return [{**entry, "choices": [kept(c) for c in entry.get("choices") or []]} for entry in plan]


def _chosen_in(plan: list[dict], level: int) -> dict[str, set[str]]:
    """{slug: the `parameter` recorded for it} over every pick by `level`."""
    found: dict[str, set[str]] = {}
    for entry in plan:
        for choice in entry.get("choices") or [] if (entry.get("level") or 21) <= level else []:
            picks, parameter = choice.get("pick"), choice.get("parameter")
            for pick in (picks if isinstance(picks, list) else [picks]) if parameter else []:
                found.setdefault(str(pick), set()).update([parameter] if isinstance(parameter, str) else parameter)
    return found


def _merge_other(
    conn: sqlite3.Connection, feats: list[list[Any]], plan: list[dict], again: set[tuple[int, str]] = frozenset()
) -> tuple[list[list[Any]], list[dict]]:
    """The feat rows and the plan without the `other` choices that only record
    what the character is given or has picked anyway. The row that stays keeps
    its own level, which is when the feat is gained, and takes over the choice
    and the note. One recorded for an earlier level than the grant stays, and
    the later grant goes. `again` has the (level, name) of those that are a
    second one, chosen where something gives a feat of the player's choice."""
    from . import build_tools  # which itself uses this module

    def base(row: list[Any]) -> str:
        return row[0] if _entry_named(conn, row[0]) else m.strip_trailing_parenthetical(row[0]) or row[0]

    feats = list(feats)
    repeats: set[tuple[int, str]] = set()
    for row in [f for f in feats if f[4] == _OTHER]:
        name = base(row)
        once = not build_tools._is_repeatable_feat(conn, name)
        if not once and (row[3], name) in again:
            continue
        same = next(
            (
                f for f in feats if f is not row and f[4] != _OTHER and f[2] not in _SKILL_CATEGORIES.values()
                and base(f) == name and (once or f[2] == "Awarded Feat" and f[3] == row[3])
            ), None,
        )
        if same is None:
            continue
        gone = same if same[3] > row[3] else row
        if gone is same and same[2] != "Awarded Feat":
            continue  # a slot spent on it later, which `validate_build` can judge
        if gone is row:
            repeats.add((row[3], name))
            if same[2] == "Awarded Feat":
                same[:2] = [row[0], same[1] or row[1]]
        feats = [f for f in feats if f is not gone]
    if not repeats:
        return feats, plan

    def kept(level: Any, choice: dict) -> dict:
        if choice.get("slot") != "other":
            return choice
        picks = choice["pick"] if isinstance(choice["pick"], list) else [choice["pick"]]
        return {**choice, "pick": [p for p in picks if (level, _name_of(conn, p, "feats")) not in repeats]}

    return feats, [{**e, "choices": [kept(e.get("level"), c) for c in e.get("choices") or []]} for e in plan]


def _entry_named(conn: sqlite3.Connection, name: str) -> dict | None:
    return _one(conn, "SELECT id FROM entries WHERE name = ? AND pack = 'feats'", (name,))


def _feat_named(conn: sqlite3.Connection, name: str) -> dict | None:
    """The feat that a row is of, with or without the choice made in it."""
    return next((
        row for text in (name, m.strip_trailing_parenthetical(name)) if text
        if (row := _one(conn, "SELECT id, slug, name FROM entries WHERE name = ? AND pack = 'feats'", (text,)))
    ), None)


# --------------------------------------------------- what an entry leaves open


def _background_choice(
    conn: sqlite3.Connection, build: dict, plan: list[dict], progression: dict, subclasses: dict[str, list[str]]
) -> entry_choices.SkillChoice | None:
    """The skill that the background leaves to the player, and what was taken."""
    row = _one(
        conn, "SELECT trained_skills FROM background_boosts WHERE background_slug = ?", (build.get("background"),)
    )
    if not row:
        return None
    trained = background_skills.apply(
        build["background"], json.loads(row["trained_skills"] or "{}"),
        background_skills.description(conn, build["background"]),
    )
    archetypes = {o for options in subclasses.values() for o in options} & class_skills.CLASS_ARCHETYPES.keys()
    own = class_skills.apply(build.get("class") or "", json.loads(progression["trained_skills"] or "{}"), archetypes)
    intelligence = max(m.ability_mod(_replay_attributes(plan, 1)[0]["int"]), 0)
    return entry_choices.background_skill(
        conn, build, plan, trained, own.get("fixed") or [],
        (own.get("additional") or 0) + len(own.get("choice") or []) + intelligence,
    )


def _options_taken(
    build: dict, background: entry_choices.SkillChoice | None, made: dict[str, set[str]]
) -> dict[str, list[str]]:
    """What was chosen in the background and the heritage themselves, by slug."""
    found = {
        slug: sorted(made[slug]) for slug in (build.get("background"), build.get("heritage")) if made.get(slug)
    }
    if background and background.skill and background.options:
        found.setdefault(build["background"], []).append(background.options[background.skill])
    return found


def _background_findings(
    build: dict, choice: entry_choices.SkillChoice | None, skills: _SkillReplay
) -> list[dict[str, str]]:
    """What is missing where a feat goes with the skill taken in the background."""
    if choice is None or not any(choice.feats.values()):
        return []
    slug, name = build["background"], _name_of(skills.conn, build["background"], "backgrounds")
    if choice.unclear:
        return [{
            "code": "background_skill", "path": "/build/background",
            "message": (
                f"{name} gives a feat that goes with the skill chosen in it, but the plan trains "
                f"{_listed([s.capitalize() for s in choice.unclear])}, and either can be that one. Give the "
                f"skillTraining choice made for it grantedBy {slug!r}."
            ),
        }]
    return [
        {"code": "background_skill", "path": "/build/background", "message": pick["note"]}
        for pick in skills.open if choice.skill is None and pick.get("note") and slug in pick["granted_by"]
        and pick["kind"] == "skill"
    ]


def _given_again(
    conn: sqlite3.Connection, held: passive_traits._Entries, plan: list[dict]
) -> set[tuple[int, str]]:
    """(level, name) of the feats recorded for something that gives one of the
    player's choice."""
    givers = {e["slug"] for e in held.held.values() if entry_choices.feats_offered(e)}
    return {
        (entry["level"], _name_of(conn, pick, "feats")) for entry in plan for choice in entry.get("choices") or []
        if choice.get("slot") == "other" and choice.get("grantedBy") in givers
        for pick in (choice["pick"] if isinstance(choice["pick"], list) else [choice["pick"]])
    }


def _feat_choices(
    conn: sqlite3.Connection, document: dict, progression: dict, held: passive_traits._Entries,
    rules: rank_rules.RankRules, level: int, option_levels: dict[str, int], given: Counter,
) -> feat_picks.Found:
    """`feat_picks.find` for a document's plan."""
    build = document.get("build") or {}
    recorded: list[feat_picks.Recorded] = []
    paths = {build.get(key): f"/build/{key}" for key in ("background", "heritage")}
    for i, entry in enumerate(document.get("plan") or []):
        at = entry.get("level")
        for j, choice in enumerate(entry.get("choices") or []) if isinstance(at, int) and at <= level else ():
            if choice.get("slot") not in _FEAT_CATEGORIES:
                continue
            picks = choice["pick"] if isinstance(choice.get("pick"), list) else [choice.get("pick")]
            path = f"/plan/{i}/choices/{j}"
            for pick in picks:
                if isinstance(pick, str) and (feat := next(iter(held._load(
                    "+pack = 'feats' AND slug = ?", (pick,), indexed=True
                )), None)):
                    paths.setdefault(pick, path)
                    recorded.append(feat_picks.Recorded(
                        feat, at, choice.get("grantedBy"), path, None if choice["slot"] == "other" else choice["slot"]
                    ))
    return feat_picks.find(
        held, rules, recorded, level, option_levels,
        feat_picks.schedule(progression, variants.rule_set(build.get("variantRules"))), given, paths,
    )


def _not_given(
    conn: sqlite3.Connection, document: dict, held: passive_traits._Entries, feats: list[list[Any]], level: int
) -> list[dict[str, str]]:
    """Findings on each feat that the plan lists as `automatic`, though nothing
    on record gives it."""
    have = {e["slug"] for e in held.held.values()}
    listed = [
        (f"/plan/{i}/automatic/{j}", entry["level"], slug) for i, entry in enumerate(document.get("plan") or [])
        if isinstance(entry.get("level"), int) and entry["level"] <= level
        for j, slug in enumerate(entry.get("automatic") or []) if isinstance(slug, str) and slug not in have
    ]
    if listed:
        have |= {feat["slug"] for row in feats if (feat := _feat_named(conn, row[0]))}
    return [
        {
            "code": "automatic_feat", "path": path,
            "message": (
                f"The plan lists {feat['name']} as automatic at level {at}, but nothing on record gives it, so the "
                f"character doesn't have it. If it was chosen, record it as a choice with the slot 'other', the pick "
                f"{slug!r} and what gave it as its `grantedBy`."
            ),
        }
        for path, at, slug in listed if slug not in have and (feat := _entry(conn, slug, "feats"))
    ]


def _name_parameters(
    held: passive_traits._Entries, feats: list[list[Any]], background: entry_choices.SkillChoice | None,
    lores: list[list[Any]],
) -> None:
    """Puts what a feat of the background or heritage was chosen for in its name:
    "Assurance (Athletics)"."""
    for entry in held.held.values():
        if entry["pack"] not in ("backgrounds", "heritages"):
            continue
        chosen = background.skill if background and entry["pack"] == "backgrounds" else None
        if entry["pack"] == "backgrounds" and not chosen:
            options = [
                f"{option} Lore" for choice in background_skills.lore_choices(entry["slug"], entry["description"])
                for option in choice.options or ()
            ]
            known = [o for o in options if m.lore_topic(o) in {m.lore_topic(lore[0]) for lore in lores}]
            chosen = known[0] if len(known) == 1 else None
        for row in feats:
            if row[2] != "Awarded Feat" or row[4] == _OTHER or not (feat := _feat_named(held.conn, row[0])):
                continue
            # A name with a choice in it already is read as the feat, but isn't its name.
            text = entry_choices.parameter(entry, feat["id"], feat["slug"], chosen)
            if text and row[0] == feat["name"]:
                row[0] = f"{feat['name']} ({text})"


def _feat_grants(conn: sqlite3.Connection, feat_slug: str, level: int) -> list[list[Any]]:
    """Unconditional feats granted by a chosen feat."""
    feat = _entry(conn, feat_slug, "feats") or _entry(conn, feat_slug)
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
) -> tuple[dict[str, list[str]], dict[str, int], list[str], list[recorded_subclasses.Finding]]:
    """The subclass-style options the character has at `level`, by choice-group
    tag, the level each was gained at, why a class archetype on record isn't
    among them, and what is wrong with how they are recorded.

    `build.subclasses` lists options without saying when each was gained. That
    is worked out from what asks for them over the whole plan (`all_feats`): a
    druid's second order comes with Order Explorer, an animist's third
    apparition with the 7th-level feature. A `subclass` choice in the plan
    states its own level, and need not be repeated in `build.subclasses`.

    A class archetype is one of them from 1st level on, wherever the plan has
    its class feature or its dedication.
    """
    class_slug = build.get("class") or ""
    record = {"class": _name_of(conn, class_slug, "classes"), "level": 20, "feats": all_feats}
    chosen, stated, paths, findings = recorded_subclasses.read(conn, build, plan, record)
    in_other = {
        pick for entry in plan for choice in entry.get("choices") or [] if choice.get("slot") == "other"
        for pick in (choice["pick"] if isinstance(choice.get("pick"), list) else [choice.get("pick")])
        if isinstance(pick, str)
    }
    record["specials"] = [
        *_subclass_labels(conn, class_slug, chosen),
        *(a.name for slug, a in class_archetypes.TABLE.items() if slug in in_other),
    ]
    problems = class_archetypes.problems(conn, record)
    archetype = class_archetypes.recorded(conn, record)
    if archetype:
        stated[archetype.slug] = 1
        if not any(archetype.slug in options for options in chosen.values()):
            chosen.setdefault(archetype.tag, []).append(archetype.slug)
            record["specials"] = _subclass_labels(conn, class_slug, chosen)
    if not chosen:
        return {}, {}, problems, findings

    levels: dict[str, int] = {}
    held = passive_traits.recorded_entries(conn, record)
    # Every tag starts with the class it belongs to, which for an archetype's
    # choice is not the character's own.
    for owner in {tag.split("-")[0] for tag in chosen}:
        for option, gained in held.class_options(owner, record):
            levels[option["slug"]] = gained
    levels |= stated
    findings += recorded_subclasses.of_another_class(
        conn, class_slug, paths, {tag for tag, _ in held.offered_options()}
    )
    found = {tag: [p for p in picks if levels.get(p, 1) <= level] for tag, picks in chosen.items()}
    return {tag: picks for tag, picks in found.items() if picks}, levels, problems, findings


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
            name for name, _ in _picked_feats(conn, plan, 1)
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
                    given = [
                        (_entry(conn, p, "feats") or {"name": p})["name"]
                        for p in (parameter if isinstance(parameter, list) else [parameter])
                    ]
                    name = f"{name} ({', '.join(given)})"
                slot_name = f"{category} {entry_level}"
                if choice.get("slot") == "archetypeFeat":
                    # Pathbuilder's name for the slot, which `validate_build`
                    # counts. A list is what one slot gave, so only its first
                    # pick is certain to have spent it.
                    slot_name = f"Free Archetype {entry_level}" if index == 0 else "Archetype Feat"
                elif choice["slot"] == "other":
                    slot_name = _OTHER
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
                if isinstance(parameter, str) and parameter != heritage and (
                    parameter in passive_traits.heritage_choices(conn, pick)
                ):
                    # The feat gives a second heritage, with the feats of that one.
                    had = {feat[0] for feat in feats}
                    feats.extend(
                        [given, choice_, category_, entry_level, slot]
                        for given, choice_, category_, _, slot in _heritage_feats(
                            conn, parameter, build.get("class") or ""
                        ) if given not in had
                    )

    return feats


# ------------------------------------------------------------------ gear


def _society_cp(document: dict, level: int, conn: sqlite3.Connection) -> int | None:
    """What the chronicles had come to at the replayed level, in copper. None
    where that is `gear.currency`, or where the chronicles don't say
    (`chronicle.up_to_level`)."""
    op = document.get("organizedPlay")
    if not isinstance(op, dict) or not op.get("chronicles"):
        return None
    identity = document.get("identity") or {}
    recorded = (document.get("gear") or {}).get("currency") is not None
    earlier = level < (identity.get("currentLevel") or 1)
    if recorded and not earlier:
        return None
    log = ch.embedded_log(op, identity.get("name"))
    if ch.check_chronicle_structure(log):
        return None
    shown = chronicle.up_to_level(log, level) if earlier else log
    if shown is None or recorded and len(shown["chronicles"]) == len(log["chronicles"]):
        return None
    return chronicle.to_cp(chronicle.validate_chronicle_log(shown, conn)["derived"]["currency_gp"])


def _coins(
    gear: dict, ledger: list[dict], so_far: list[dict], society_cp: int | None
) -> tuple[dict[str, int], bool]:
    """The purse at the replayed level, and whether it is `gear.currency`. That
    is what the character has now, so at a level before some of the gold
    journal, and in a file that records no currency, it is what the journal had
    come to (`so_far`), or for a Pathfinder Society character the chronicles
    (`society_cp`)."""
    currency = gear.get("currency")
    total = society_cp
    if total is None and ledger and (currency is None or len(so_far) < len(ledger)):
        total = sum(chronicle.to_cp(e.get("gp")) for e in so_far)
    if total is not None:
        gold, copper = divmod(max(total, 0), 100)
        currency = {"gp": gold, "sp": copper // 10, "cp": copper % 10}
    return {coin: (currency or {}).get(coin, 0) for coin in ("cp", "sp", "gp", "pp")}, total is None


#: How many items `_as_recorded` names.
_ITEMS_NAMED = 5


def _as_recorded(
    conn: sqlite3.Connection, document: dict, level: int, coins: dict[str, int], coins_recorded: bool,
    of_now: frozenset[str],
) -> dict[str, Any] | None:
    """What in this result is from the character's current level and not from
    `level`, with a note saying so, or None (#148). `of_now` has the parts of
    the gear and spells that the plan has no other state of."""
    current = (document.get("identity") or {}).get("currentLevel") or 1
    carried = (document.get("gear") or {}).get("carried") or [] if "carried" in of_now else []
    spellcasting = {k: v for k, v in (document.get("spellcasting") or {}).items() if k in of_now}
    # Not the spells that `_with_spell_picks` adds: the plan has their level.
    listed = any(
        any((entry.get(key) or {}).values())
        for entry in spellcasting.get("entries") or [] for key in ("spells", "spellbook")
    )
    what = [
        name for name, found in (
            ("gear", carried),
            ("coins", "currency" in of_now and coins_recorded and any(coins.values())),
            ("spells", listed or spellcasting.get("focusSpells")),
        ) if found
    ]
    if not what:
        return None

    def item_level(item: dict) -> int:
        """An item is of the level of its highest rune, if that is higher."""
        runes = item.get("ownRunes") if item.get("runesFrom") else item.get("runes")
        entries = (_entry(conn, slug or "", "equipment") for slug in [item.get("item"), *map(m.rune_slug, runes or [])])
        return max((entry["level"] or 0 for entry in entries if entry), default=0)

    levels = {item.get("item"): item_level(item) for item in carried}
    above = [
        f"{_name_of(conn, slug, 'equipment')} (level {at})"
        for slug, at in sorted(levels.items(), key=lambda found: -found[1]) if at > level
    ]
    named = _listed(what)
    note = (
        f"{named.capitalize()} {'are' if what != ['gear'] else 'is'} recorded only as of level {current}, so this "
        f"result for level {level} has what the character has at level {current}"
        + (", in the numbers too" if "gear" in what else "") + "."
    )
    if above:
        more = len(above) - _ITEMS_NAMED
        note += f" Items above level {level}: {', '.join(above[:_ITEMS_NAMED])}" + (f" and {more} more." if more > 0 else ".")
    return {"level": current, "what": what, "note": note}


def _replay_gear(conn: sqlite3.Connection, document: dict) -> dict[str, Any]:
    """Split the single `carried` list into Pathbuilder's three.

    Whether an item is a weapon, armour or kit is a fact about the item in the
    rules database, so the character file records one list and this decides.
    """
    gear = document.get("gear") or {}
    weapons: list[dict[str, Any]] = []
    armor: list[dict[str, Any]] = []
    equipment: list[Any] = []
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
        chosen = {"parameter": item["parameter"]} if item.get("parameter") else {}
        system = json.loads(entry["raw_json"])["system"] if entry else {}
        kind = _one(
            conn,
            "SELECT type FROM entries WHERE slug = ? AND pack = 'equipment'",
            (slug or "",),
        )
        item_type = (kind or {}).get("type")

        if item_type == "weapon":
            striking = m.rune_tier("striking", runes)
            weapons.append(
                {
                    "name": name,
                    "qty": quantity,
                    "prof": (system.get("category") or "simple"),
                    "die": (system.get("damage") or {}).get("die") or "d4",
                    "pot": m.rune_tier("weapon-potency", runes),
                    # Pathbuilder's own home for the striking tier: the rune's
                    # name, not the `increasedDice` boolean beside it, which an
                    # export writes for a larger die only.
                    "str": m.rune_label("striking", striking),
                    "mat": None,
                    "display": name,
                    "runes": [r for r in runes if m.rune_kind(r) not in _WEAPON_RUNES] + _graded_striking(striking),
                    "increasedDice": striking > 0,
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
                    **({"invested": True} if item.get("invested") else {}),
                    **chosen,
                }
            )
        elif item_type == "armor":
            worn = bool(item.get("worn"))
            armor.append(
                {
                    "name": name,
                    "qty": quantity,
                    "prof": system.get("category") or "light",
                    "pot": m.rune_tier("armor-potency", runes),
                    "res": m.rune_label("resilient", m.rune_tier("resilient", runes)),
                    "mat": None,
                    "display": name,
                    "worn": worn,
                    "runes": [r for r in runes if m.rune_kind(r) not in _ARMOR_RUNES],
                    "grade": item.get("grade") or "",
                    "runesFrom": item.get("runesFrom") or None,
                    "ownRunes": item.get("ownRunes") or None,
                    "priceOverride": item.get("priceOverride"),
                    "container": inside,
                    **chosen,
                }
            )
        else:
            invested = bool(item.get("invested"))
            price_override = item.get("priceOverride")
            if price_override is not None or runes or chosen:
                # A dict row, not the bare Pathbuilder-shaped list -- the only
                # way to carry a manual price, what was chosen in the item, or a
                # shield's reinforcing rune, alongside the invested flag.
                # Whatever reads `equipment` already accepts either shape.
                equipment.append(
                    {
                        "name": name, "qty": quantity, "invested": invested, "runes": runes,
                        "priceOverride": price_override, "container": inside, **chosen,
                        **({"shield": True, "worn": bool(item.get("worn"))} if item_type == "shield" else {}),
                    }
                )
                continue
            row: list[Any] = [name, quantity]
            if inside:
                row.append(inside)
            if invested:
                row.append("Invested")
            equipment.append(row)

    return {
        "weapons": weapons,
        "armor": armor,
        "equipment": equipment,
        "equipmentContainers": containers,
    }


def _casting_tradition(conn: sqlite3.Connection, document: dict, class_slug: str) -> str | None:
    """The tradition the character casts in first of all: that of the first
    slot-casting entry, else of the first with focus spells, else the one the
    class's text names for spells the character has or is trained in."""
    spellcasting = document.get("spellcasting") or {}
    entries = spellcasting.get("entries") or []
    for kinds in (("prepared", "spontaneous"), ("focus",)):
        for entry in entries:
            if entry.get("type") in kinds:
                return entry.get("tradition")
    if spellcasting.get("focusSpells") or _starting_spell_rank(conn, class_slug):
        return casting.class_statement(conn, class_slug)[0]
    return None


def spells_not_in_an_entry(document: dict, level: int = 20) -> tuple[list[tuple[int, int, int, str]], int | None]:
    """The plan's `spell` picks by `level` that no spellcasting entry lists, as
    (index in the plan, index of the choice, level, slug), and the index of the
    entry they belong in, if that is clear.

    A `spell` choice says when a spell was added to a repertoire;
    `spellcasting` says what the character casts now, and in an entry that lists
    spells the difference may be one swapped out since. So only a spontaneous
    entry that lists none, and is the only spontaneous one, gets them. None are
    missing beside a prepared entry that lists spells and no `spellbook`: it has
    one day's preparation, and they may be in the book.
    """
    spellcasting = document.get("spellcasting") or {}
    entries = spellcasting.get("entries") or []
    if any(
        e.get("type") == "prepared" and any((e.get("spells") or {}).values())
        and not any((e.get("spellbook") or {}).values()) for e in entries
    ):
        return [], None
    known = {
        s for e in entries for key in ("spells", "spellbook") for slugs in (e.get(key) or {}).values()
        for s in slugs or []
    }
    known.update(spellcasting.get("focusSpells") or [])
    missing = [
        (i, j, entry["level"], pick)
        for i, entry in enumerate(document.get("plan") or [])
        if isinstance(entry.get("level"), int) and entry["level"] <= level
        for j, choice in enumerate(entry.get("choices") or []) if choice.get("slot") == "spell"
        for pick in (choice["pick"] if isinstance(choice.get("pick"), list) else [choice.get("pick")])
        if isinstance(pick, str) and pick not in known
    ]
    repertoires = [i for i, e in enumerate(entries) if e.get("type") == "spontaneous"]
    if len(repertoires) == 1 and not any((entries[repertoires[0]].get("spells") or {}).values()):
        return missing, repertoires[0]
    return missing, None


#: What to do with a `spell` pick that no entry has.
SPELL_PICK_ADVICE = (
    "A `spell` choice only records when a spell was learned. Add it to an entry in `spellcasting.entries`: to its "
    "`spells`, which is what the character casts from, or to its `spellbook`. Or delete the choice if it was swapped out."
)


def _with_spell_picks(conn: sqlite3.Connection, document: dict, level: int) -> tuple[dict, str | None]:
    """The document with the plan's `spell` picks in the entry that is waiting
    for them, or a note on those that have none."""
    missing, target = spells_not_in_an_entry(document, level)
    if not missing:
        return document, None
    if target is None:
        names = dict.fromkeys(_name_of(conn, slug, "spells") for *_, slug in missing)
        return document, f"No spellcasting entry has {', '.join(names)}, picked in the plan. {SPELL_PICK_ADVICE}"
    spells: dict[str, list[str]] = {}
    for *_, slug in missing:
        row = _entry(conn, slug, "spells") or {}
        rank = "0" if "cantrip" in json.loads(row.get("traits") or "[]") else str(row.get("level") or 1)
        if slug not in spells.setdefault(rank, []):
            spells[rank].append(slug)
    entries = list(document["spellcasting"]["entries"])
    entries[target] = {**entries[target], "spells": spells}
    return {**document, "spellcasting": {**document["spellcasting"], "entries": entries}}, None


def _replay_spellcasting(
    conn: sqlite3.Connection,
    document: dict,
    spell_rank: int,
    *,
    stated_traditions: list[str],
    level: int,
    class_slug: str,
    key_ability: str,
    chosen_features: list[dict[str, Any]],
    feat_slugs: set,
    held: passive_traits._Entries,
) -> tuple[list[dict[str, Any]], dict[str, Any], int, list[str]]:
    """Spellcasting entries in Pathbuilder's `spellCasters` shape, its `focus`
    block, the focus pool and any notes.

    An entry that doesn't record its casting attribute gets the one the rules
    text states for its source (#10). Failing that, `_derivation.notes` says
    what was assumed: a mental key attribute, or nothing at all, since no class
    casts with a physical one.

    A focus spell's tradition is the one its entry records, or that the text of
    what gives it states, or the class's. Where the class leaves it to the
    player and nothing records it, a note says which is assumed."""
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
        spells, book = (
            [
                {"spellLevel": int(rank), "list": [_name_of(conn, s, "spells") for s in slugs or []]}
                for rank, slugs in sorted((entry.get(key) or {}).items(), key=lambda kv: int(kv[0]))
            ]
            for key in ("spells", "spellbook")
        )
        caster = {
            "name": entry.get("name"),
            "magicTradition": tradition,
            "spellcastingType": entry.get("type"),
            "ability": ability,
            "proficiency": spell_rank,
            "focusPoints": 0,
            "innate": entry.get("type") == "innate",
            "spells": spells,
            "prepared": [],
            "blendedSpells": [],
        }
        if book:
            caster["spellbook"] = book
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
    undecided: dict[tuple[str, tuple[str, ...]], list[str]] = {}
    texts = None
    if any(not (tradition and ability) for _, tradition, ability in recorded):
        deity = _entry(conn, (document.get("build") or {}).get("deity") or "", "deities")
        texts = access.FocusTraditions(conn, held.held.values(), deity["id"] if deity else None)
    for slug, tradition, ability in recorded:
        spell = _one(
            conn, "SELECT id, name, traits FROM entries WHERE slug = ? AND pack = 'spells'", (slug,)
        ) or {"id": "", "name": slug, "traits": "[]"}
        if not (tradition and ability):
            giver_classes = texts.classes(spell["id"])
            stated = casting.focus_statement(
                conn, spell, class_slug, key_ability, feat_slugs, statements, giver_classes
            )
            by_text = texts.of(spell["id"])
            if by_text == access.SAME:
                by_text = slot_entries[0].get("tradition") if slot_entries else None
            by_text = by_text or texts.instead.get(stated[0])
            options = () if by_text or stated[0] else casting.tradition_choice(
                conn, casting.focus_source_class(spell, class_slug, feat_slugs, giver_classes)
            )
            if options and not tradition:
                overridden = [t for t in stated_traditions if t in options]
                if len(overridden) == 1:
                    by_text = overridden[0]
                else:
                    slotted = [e.get("tradition") for e in slot_entries if e.get("tradition") in options]
                    by_text = (slotted or options)[0]
                    undecided.setdefault((by_text, options), []).append(spell["name"])
            if not stated[1] and slot_entries:
                stated = (slot_entries[0].get("tradition"), slot_ability(slot_entries[0]))
            ability = ability or stated[1]
            tradition = (
                tradition
                or by_text
                or stated[0]
                or (slot_entries[0].get("tradition") if slot_entries else None)
                or (stated_traditions[0] if len(stated_traditions) == 1 else None)
                or (casters[0]["magicTradition"] if casters else "divine")
            )
        if not ability:
            ability = fallback
            unknown.append(spell["name"])
        # Pathbuilder nests the focus block by tradition, then attribute.
        # Whatever gives a focus spell also gives at least trained proficiency
        # with it (Player Core pg. 298, Rules.aspx?ID=2230).
        rank = max(spell_rank, 2)
        block = focus.setdefault(tradition, {}).setdefault(
            ability or "", {"proficiency": rank, "focusCantrips": [], "focusSpells": []}
        )
        cantrip = "cantrip" in json.loads(spell["traits"] or "[]")
        block["focusCantrips" if cantrip else "focusSpells"].append(spell["name"])
    for (assumed, options), names in undecided.items():
        notes.append(
            f"The focus spells ({', '.join(names)}) are {' or '.join(options)}, as the player decides, and the file "
            f"doesn't record which. {assumed.capitalize()} is assumed; their attack and DC are the same either way. "
            f"List them in a spellcasting entry of type 'focus' with its `tradition`."
        )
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

    document, of_now = level_state.at(document, level)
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

    recorded_plan, plan = plan, _only_feats_as_other(conn, plan)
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
    subclasses, option_levels, archetype_problems, subclass_findings = _replay_subclasses(
        conn, build, recorded_plan, level, all_feats
    )
    features = _granted_features(conn, progression, level, {"subclasses": subclasses})
    specials = [
        *(f["name"] for f in features),
        *([_name_of(conn, build["heritage"], "heritages")] if build.get("heritage") else []),
        *([_name_of(conn, build["mixedAncestry"], "ancestries")] if build.get("mixedAncestry") else []),
        *_subclass_labels(conn, class_slug, subclasses),
    ]
    made = _chosen_in(recorded_plan, level)
    background = _background_choice(conn, build, plan, progression, subclasses)
    record = {
        "class": _name_of(conn, class_slug, "classes"),
        "level": level,
        "ancestry": _name_of(conn, build.get("ancestry"), "ancestries"),
        "heritage": _name_of(conn, build["heritage"], "heritages") if build.get("heritage") else None,
        "background": _name_of(conn, build.get("background"), "backgrounds"),
        "deity": _name_of(conn, build["deity"], "deities") if build.get("deity") else None,
        "feats": feats,
        "specials": specials,
        "choices_made": _options_taken(build, background, made),
    }
    held = passive_traits.recorded_entries(conn, record)
    # A class feature has no row that could have the choice made in it.
    record["choices_made"] |= {
        e["slug"]: sorted(made[e["slug"]]) for e in held.held.values()
        if e["pack"] in ("class-features", "ancestry-features") and e["slug"] in made
    }
    held.made = record["choices_made"]
    subclass_findings += recorded_subclasses.missing(class_slug, held, features)
    if without := class_archetypes.missing_dedication(conn, record):
        subclass_findings.append({"code": "subclass_without_dedication", "path": "/plan", "message": without})
    notes += [finding["message"] for finding in subclass_findings]
    archetype_notes = list(dict.fromkeys(archetype_problems + class_archetypes.notes(conn, record)))
    notes += archetype_notes
    awards, award_notes = awarded_feats.derive(held, record, features, option_levels)
    notes += award_notes
    # Once only: not if it is on the list already, nor if the plan picks it at
    # the level it is given, or has done so before.
    listed = [(feat[0], feat[3]) for feat in feats if feat[2] == "Awarded Feat" and feat[4] != _OTHER]
    picked = _picked_feats(conn, plan, level)
    feats += [
        [award.name, None, "Awarded Feat", award.level, "Granted Feat"] for award in awards
        # A cloistered cleric's Domain Initiate isn't the one of a later feat.
        if not any(
            name == award.name and (at <= award.level or not award.repeatable) for name, at in listed
        ) and not any(
            name == award.name and (at == award.level or at < award.level and not award.repeatable)
            for name, at in picked
        )
    ]
    given = Counter(
        entry["slug"] for feat in feats if feat[2] == "Awarded Feat" and feat[4] != _OTHER
        if (entry := _feat_named(conn, feat[0]))
    )
    feats, plan = _merge_other(conn, feats, plan, _given_again(conn, held, plan))
    chosen_features = _chosen_feat_features(conn, plan, level)
    rules = rank_rules.RankRules(held, feats, made)
    proficiencies, prof_trace = _feature_ranks(
        conn, progression, class_slug, features + chosen_features, held, rules
    )
    spell_rank = proficiencies.pop(_SPELL_RANK)
    notes += rules.notes(proficiencies, spell_rank)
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
        background,
    )
    feat_choices = _feat_choices(conn, document, progression, held, rules, level, option_levels, given)
    undecided, open_benefits = entry_choices.undecided(held, made)
    for found, more in zip((undecided, open_benefits), elemental_list.undecided(record, held)):
        found += more
    choice_findings = [
        *_background_findings(build, background, skills), *undecided,
        *feat_choices.findings, *_not_given(conn, document, held, feats, level),
    ]
    skill_notes = skills.notes + _repeated_feats(conn, build, plan, level, awards)
    notes += skill_notes + skills.increases.notes
    choice_notes = [f["message"] for f in choice_findings if f["message"] not in skill_notes]
    notes += choice_notes
    _name_parameters(held, feats, background, skills.lores)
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
    spell_rank = max(spell_rank, *(proficiencies.get(key, 0) for key in _CASTING_KEYS.values()))
    open_ranks = [pick.report() for pick in rules.open]
    rank_notes = [pick["reason"] for pick in open_ranks]
    if stated and rules.stated_otherwise(proficiencies):
        notes.append(
            f"proficiencyOverrides has the ranks that {', '.join(pick['source'] for pick in open_ranks)} let you "
            f"choose. That is right at this level. To have every level right, record each choice instead, as the "
            f"`parameter` of one that picks {' or '.join(repr(pick['pick']) for pick in open_ranks)} (in the slot "
            f"'other' for a class feature), and delete the overrides."
        )
        open_ranks, rank_notes = [], []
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
    # Filtered to what had already happened by `level` -- the same "a sheet for
    # an earlier level shows less" rule `plan` itself follows.
    ledger = [e for e in document.get("ledger") or [] if (e.get("level") or 1) <= level]
    money, money_recorded = _coins(
        document.get("gear") or {}, document.get("ledger") or [], ledger, _society_cp(document, level, conn)
    )
    as_recorded = _as_recorded(conn, document, level, money, money_recorded, of_now)
    if as_recorded:
        notes.append(as_recorded["note"])
    ancestry_hp, ancestry_hp_notes = hit_points.ancestry(held, ancestry_row.get("hp") or 8)
    hp = hit_points.derive(
        conn, {**record, **{key: gear[key] for key in ("weapons", "armor", "equipment")}}, held
    )
    # Skills aren't added in here: `calculate_derived_stats` and the sheet read
    # them from the gear again, as they do for an export. They are stated for
    # that export's `mods`, which is where Pathbuilder has them.
    equipped = {**record, **{key: gear[key] for key in ("weapons", "armor", "equipment")}}
    gear_bonuses = statistic_bonuses.derive(conn, equipped, held)
    skill_item_bonuses = {s: n for s in SKILLS if (n := gear_bonuses.from_items(s))}
    movement = speeds.derive(conn, {**equipped, "abilities": abilities, "proficiencies": proficiencies}, held)

    # A class offering a choice -- Ranger, Fighter, Monk and Champion all key
    # Strength *or* Dexterity, and a rogue's racket adds to Dexterity -- has no
    # single right answer in the rules data, and taking the first listed
    # silently made every Strength Ranger a Dexterity one: two points of class
    # DC, and with it the save DC of every critical specialization effect the
    # character lands. The class's own boost says which where `keyAttribute`
    # doesn't.
    key_ability, key_note = class_dcs.key_attribute(
        class_dcs.key_options(conn, class_slug, held, feats), build.get("keyAttribute"), breakdown["classBoosts"]
    )
    if key_note:
        notes.append(key_note)

    with_weapons = weapon_ranks.derive(
        conn, {**equipped, "feats": feats, "proficiencies": proficiencies}, held, made
    )
    open_ranks += with_weapons.open + open_benefits
    rank_notes += with_weapons.notes
    notes += rank_notes

    document, spell_note = _with_spell_picks(conn, document, level)
    if spell_note:
        notes.append(spell_note)
    casters, focus, focus_points, casting_notes = _replay_spellcasting(
        conn,
        document,
        spell_rank,
        stated_traditions=[t for t, key in _CASTING_KEYS.items() if proficiencies.get(key)],
        level=level,
        class_slug=class_slug,
        key_ability=key_ability,
        chosen_features=chosen_features,
        feat_slugs=feat_slugs,
        held=held,
    )
    notes += casting_notes
    slotted = {caster["magicTradition"] for caster in casters if not caster["innate"]}
    for name, key in _CASTING_KEYS.items():
        rank = max([
            spell_rank if name == tradition or name in slotted else 0,
            *(block["proficiency"] for block in (focus.get(name) or {}).values()),
        ])
        if rank:
            proficiencies[key] = rank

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
            # The land Speed with everything in it. An export splits it into
            # the ancestry's own and `speedBonus`, as Pathbuilder does.
            "speed": movement.found["land"].total,
            "speedBonus": 0,
        },
        "proficiencies": proficiencies,
        "mods": {},
        "feats": feats,
        "specials": specials,
        "lores": skills.lores,
        "equipmentContainers": gear["equipmentContainers"],
        "equipment": gear["equipment"],
        "specificProficiencies": with_weapons.specific,
        "weapons": gear["weapons"],
        "money": money,
        "armor": gear["armor"],
        "skillItemBonuses": skill_item_bonuses,
        # Not a Pathbuilder field either, and present only when a variant is
        # in use; `variants.active` reads it.
        **({"variantRules": list(build["variantRules"])} if build.get("variantRules") else {}),
        # Also not a Pathbuilder field.
        "ledger": ledger,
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
            "open_rank_picks": open_ranks,
            "rank_pick_notes": rank_notes,
            "open_feat_picks": [pick.report() for pick in feat_choices.open],
            "feat_givers": feat_choices.givers,
            "choice_findings": choice_findings,
            "choice_notes": choice_notes,
            "choices_made": record["choices_made"],
            "feats_chosen": [{"name": feat["name"], "source": giver} for feat, giver in feat_choices.picks],
            "subclass_findings": subclass_findings,
            "class_archetype": held.archetype.name if held.archetype else None,
            "class_archetype_notes": archetype_notes,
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
            "speeds": movement.report(),
            "key_attribute_note": key_note,
            "redundant_overrides": override_findings["redundant"],
            "contradicting_overrides": override_findings["contradicting"],
            "unknown_overrides": override_findings["unknown"],
            "as_recorded": as_recorded,
            "notes": notes,
        },
    }
