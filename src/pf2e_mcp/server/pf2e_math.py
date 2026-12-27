"""Core PF2e arithmetic and prerequisite evaluation, shared by the
character-building tools. Kept separate from build_tools.py so the
tool-facing functions stay focused on request/response shaping.

Phase 2 adds: skill-rank-vs-level legality (a fixed core rule, not
class-specific) and equipment-aware AC. Still out of scope: validating
proficiency-rank increases to saves/Perception/class DC/spellcasting, which
come from class features (e.g. "Weapon Expertise") rather than the uniform
Skill Increase mechanic -- those would need parsing granted-feature names
heuristically, which risks silently asserting wrong rules, so
validate_build does not attempt it.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable

from . import variants

ABILITY_KEYS = {
    "strength": "str", "dexterity": "dex", "constitution": "con",
    "intelligence": "int", "wisdom": "wis", "charisma": "cha",
}

RANK_BONUS = {"untrained": 0, "trained": 2, "expert": 4, "master": 6, "legendary": 8}
# Pathbuilder stores proficiencies as this same 0/2/4/6/8 rank-bonus value directly.
RANK_BY_VALUE = {v: k for k, v in RANK_BONUS.items()}

#: The fundamental runes of each kind, from the lowest tier up. A tier is also
#: what the rune gives: the item bonus of a potency rune to attack rolls or AC
#: and of a resilient one to saves, and the weapon damage dice that a striking
#: rune adds. The last of the first four kinds is mythic: "Attack rolls with this
#: weapon gain a +4 item bonus", "five weapon damage dice", "Increase the armor's
#: item bonus to AC by 4", "a +4 item bonus to saving throws" (AoN
#: Rules.aspx?ID=3339). There is no mythic reinforcing rune.
#: tests/test_mythic_runes.py fails on a fundamental rune that isn't here.
FUNDAMENTAL_RUNES = {
    "weapon-potency": ("weapon-potency-1", "weapon-potency-2", "weapon-potency-3", "mythic-weapon-potency"),
    "striking": ("striking", "striking-greater", "striking-major", "mythic-striking"),
    "armor-potency": ("armor-potency-1", "armor-potency-2", "armor-potency-3", "mythic-armor-potency"),
    "resilient": ("resilient", "resilient-greater", "resilient-major", "mythic-resilient"),
    "reinforcing": tuple(
        f"reinforcing-rune-{tier}" for tier in ("minor", "lesser", "moderate", "greater", "major", "supreme")
    ),
}
_RUNE_TIERS = {slug: (kind, tier) for kind, slugs in FUNDAMENTAL_RUNES.items() for tier, slug in enumerate(slugs, 1)}


def fundamental_rune(kind: str, tier: int) -> str:
    """The slug of a kind's rune of a tier, or "" for none."""
    slugs = FUNDAMENTAL_RUNES[kind]
    return slugs[min(tier, len(slugs)) - 1] if tier > 0 else ""


def rune_kind(rune: Any) -> str | None:
    """Which kind of fundamental rune this is, or None for a property rune."""
    return _RUNE_TIERS.get(rune_slug(rune), (None, 0))[0]


def rune_tier(kind: str, runes: Iterable[Any]) -> int:
    """The tier of the highest rune of one kind among some, or 0."""
    found = (_RUNE_TIERS.get(rune_slug(rune), (None, 0)) for rune in runes)
    return max((tier for of, tier in found if of == kind), default=0)


def rune_label(kind: str, tier: int) -> str:
    """A striking or resilient rune's name as part of an item's: "greater
    striking", which is how Pathbuilder has it too."""
    words = fundamental_rune(kind, tier).split("-")
    return " ".join([*words[1:], words[0]] if words[0] == kind else words)


def rune_name(text: Any) -> str:
    """A striking or resilient rune's name as "greater striking", from that or
    from "greaterStriking", which is how Pathbuilder writes a weapon's `str`
    and an armor's `res`."""
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(text or "").strip()).lower()


_RUNE_GRADE_FIRST = re.compile(r"(minor|lesser|moderate|greater|major|supreme|true)-(.+)")

# Runes whose name before the Remaster the rules data still has as the key of a
# specific item's own rune; the names are Foundry's own for those keys.
_RENAMED_RUNES = {
    "dancing": "animated", "disrupting": "vitalizing", "speed": "quickstrike", "spell-storing": "spell-reservoir",
}


def rune_slug(name: Any) -> str:
    """The slug of a rune recorded as "shadow-greater", "Shadow (Greater)",
    "Greater Shadow" or "greaterShadow". The rules data writes the last for a
    specific item's own runes, and Pathbuilder for a graded striking rune."""
    words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(name or "")).replace("'", "").replace("\u2019", "")
    slug = re.sub(r"[^a-z0-9]+", "-", words.lower()).strip("-")
    if grade := _RUNE_GRADE_FIRST.fullmatch(slug):
        slug = f"{grade[2]}-{grade[1]}"
    for old, new in _RENAMED_RUNES.items():
        if slug == old or slug.startswith(f"{old}-"):
            return new + slug.removeprefix(old)
    return slug


def resilient_tier(res: Any) -> int:
    """Normalizes an armor's `res` field to a 0-4 tier number (the rune's
    item bonus to saves). Confirmed against real Pathbuilder exports that
    this is stored as the rune's name ("resilient", "Greater Resilient",
    any case, or "greaterResilient") -- not the numeric 0-4 convention a
    hand-authored file might use instead (mirroring a weapon's numeric `pot` field). Handles both,
    plus a missing/empty/malformed value as 0 rather than raising, since
    this reads third-party export data of inconsistent shape."""
    if isinstance(res, str):
        if tier := rune_tier("resilient", [res]):
            return tier
        res = res.strip()
    try:
        return int(res or 0)
    except (TypeError, ValueError):
        return 0

# Fixed core rule (PF2e Player Core, Skill Increase choices): a skill
# cannot be raised to a given rank before the character reaches this level,
# regardless of class. Expert has no level of its own: a rogue's or
# investigator's first increase, at 2nd, can "become an expert in one skill in
# which you're already trained" (AoN Classes.aspx?ID=37 and 59), and so can a
# dedication; every other class has its first increase at 3rd.
SKILL_RANK_MIN_LEVEL = {"trained": 1, "expert": 2, "master": 7, "legendary": 15}

KNOWN_SKILLS = {
    "acrobatics", "arcana", "athletics", "crafting", "deception", "diplomacy",
    "intimidation", "medicine", "nature", "occultism", "performance", "religion",
    "society", "stealth", "survival", "thievery",
}


def ability_mod(score: int) -> int:
    return (score - 10) // 2


def proficiency_level(character: dict) -> int | None:
    """What to pass as `level` to the functions below: the character's level,
    or None when they use the Proficiency without Level variant. It is for
    proficiency only -- Hit Points and spell ranks still go by level."""
    if variants.PROFICIENCY_WITHOUT_LEVEL in variants.active(character):
        return None
    return character.get("level", 1)


def proficiency_bonus(proficiency_value: int, level: int | None, untrained: int = 0) -> int:
    """PF2e RAW: untrained is +0 (no level added); trained+ adds level plus
    the rank bonus. `untrained` is what a feat makes of that +0 (Untrained
    Improvisation); see `statistic_bonuses.Bonuses.untrained`.

    A `level` of None is Proficiency without Level (GM Core pg. 85): "the
    proficiency bonus just becomes +2 for trained, +4 for expert, +6 for
    master, and +8 for legendary. It's best to give an untrained character a -2
    proficiency modifier instead of a +0 proficiency bonus.\""""
    if level is None:
        return proficiency_value if proficiency_value > 0 else -2
    return level + proficiency_value if proficiency_value > 0 else untrained


def total_bonus(ability_score: int, proficiency_value: int, level: int | None, untrained: int = 0) -> int:
    """Attribute modifier plus proficiency bonus; see `proficiency_bonus`."""
    return ability_mod(ability_score) + proficiency_bonus(proficiency_value, level, untrained)


def default_character_abilities(character: dict) -> dict:
    return character.get("abilities", {"str": 10, "dex": 10, "con": 10, "int": 10, "wis": 10, "cha": 10})


def stated_item_bonuses(character: dict) -> dict[str, int]:
    """{statistic: item bonus} that the record states: a Pathbuilder export's
    `"mods": {"Arcana": {"Item Bonus": 1}}`, and `skillItemBonuses`, which a
    replayed document has. An item that gives one is usually listed as well, so
    this never adds to what the item itself gives."""
    stated = {
        name.lower(): mods["Item Bonus"]
        for name, mods in (character.get("mods") or {}).items()
        if isinstance(mods, dict) and isinstance(mods.get("Item Bonus"), int)
    }
    return {**stated, **(character.get("skillItemBonuses") or {})}


def stated_striking(item: dict[str, Any]) -> str:
    """The name of a weapon's striking rune, in either field that can have it.
    Pathbuilder keeps it in `str`, and `increasedDice` beside that is a larger
    damage die, from a feature or a Large weapon (#145). A record without a
    `str` is one written by hand or before that was known, and had only
    `increasedDice` for the rune."""
    if "str" in item:
        return str(item["str"] or "")
    return "striking" if item.get("increasedDice") else ""


def recorded_rune(item: dict[str, Any], kind: str) -> int:
    """The tier of a fundamental rune recorded on a weapon or suit of armor in
    Pathbuilder's shape: in the field for it, or by name among its `runes`."""
    if kind == "resilient":
        stated = resilient_tier(item.get("res"))
    elif kind == "striking":
        stated = rune_tier(kind, [stated_striking(item)])
    else:
        stated = item.get("pot") or 0
    return max(stated, rune_tier(kind, item.get("runes") or []))


def armor_speed_penalty(system: dict, strength: int) -> int:
    """A suit of armor's Speed penalty for a character's Strength modifier. If
    it meets the armor's, "you decrease the Speed penalty by 5 feet" (Player
    Core pg. 271)."""
    penalty = system.get("speedPenalty") or 0
    needed = system.get("strength")
    return min(penalty + 5, 0) if needed is not None and strength >= needed else penalty


def built_in_rune(system: dict, rune: str) -> int:
    """The tier of a fundamental rune ("potency", "striking", "resilient",
    "reinforcing") that a specific item comes with, such as Dragonplate's +2
    and greater resilient. The record needn't state it: the item's name does."""
    tier = (system.get("runes") or {}).get(rune)
    return tier if isinstance(tier, int) else 0


def built_in_property_runes(system: dict) -> list[str]:
    """The property runes that a specific item comes with, as slugs."""
    runes = (system.get("runes") or {}).get("property")
    return [rune_slug(rune) for rune in runes if rune] if isinstance(runes, list) else []


_TRAILING_PARENTHETICAL = re.compile(r"^(?P<base>.+?)\s*\([^)]*\)\s*$")


def strip_trailing_parenthetical(text: str) -> str | None:
    """`text` with a trailing `(...)` removed, or None when there is none to
    strip -- e.g. "Advanced Maneuver (Combat Grab)" -> "Advanced Maneuver".

    Shared so a caller matching a recorded feat/choice name against its bare
    form (`has_feat` below, and `build_tools.validate_build`'s prerequisite
    check) does not maintain its own copy of the same pattern -- see
    `has_feat`'s docstring for why the parenthetical is only sometimes a
    parameter, and the order a caller must therefore try the two forms in.
    """
    match = _TRAILING_PARENTHETICAL.match(str(text or "").strip())
    return match.group("base").strip() if match else None


def has_feat(character: dict, name: str) -> bool:
    """True if the character holds the named feat.

    A recorded feat may carry the choice made inside it -- "Advanced Maneuver
    (Combat Grab)", "Orc Warmask (The Unknown)", "Assurance (Athletics)" -- and
    a prerequisite naming that feat names it bare. So an exact match is tried
    first, and only then the recorded name with a trailing parenthetical
    stripped.

    The order matters: a parenthetical is only *sometimes* a parameter.
    "Tusks (Orc)", "Irrepressible (Nephilim)" and "Animal Companion (Ranger)"
    are printed names, and stripping them first would let a prerequisite for
    "Tusks" be satisfied by any feat whose name happens to start that way.
    Matching the whole string first keeps those exact.
    """
    target = name.strip().lower()
    recorded = [f[0].strip().lower() for f in character.get("feats", []) if f and f[0]]
    if any(r == target for r in recorded):
        return True
    return any(strip_trailing_parenthetical(r) == target for r in recorded)


def has_feature(character: dict, name: str) -> bool:
    """True if the character has the named class feature (or other special).

    Class features such as Unimpeded Journey are not feats and never appear in
    the feat list, but a feat can name one as a prerequisite; replay records
    them under `specials`.
    """
    target = name.strip().lower()
    return any(str(s).strip().lower() == target for s in character.get("specials") or [])


# Lore names the upstream data misspells -> the printed spelling. Ingestion
# mirrors upstream verbatim, so the misspelling stays in the database and is
# corrected where a name is read (#15). Upstream has "Gladatorial Lore" in the
# `trainedSkills` of two backgrounds, Gladiator and Ruby Phoenix Enthusiast,
# whose own descriptions say "Gladiatorial Lore", as every other entry and
# Archives of Nethys (Backgrounds.aspx?ID=426, Player Core p. 86) do.
# tests/test_lore_names.py checks every background's Lore against its
# description, so a new misspelling fails there.
LORE_MISSPELLINGS = {"gladatorial": "gladiatorial"}
_LORE_MISSPELLING_RE = re.compile(r"\b(" + "|".join(LORE_MISSPELLINGS) + r")(?=\b|lore)", re.IGNORECASE)


def correct_lore_spelling(name: str) -> str:
    """`name` with any known upstream misspelling put right, its case kept."""

    def right(match: re.Match) -> str:
        word = LORE_MISSPELLINGS[match.group(1).lower()]
        return word.capitalize() if match.group(1)[0].isupper() else word

    return _LORE_MISSPELLING_RE.sub(right, name)


def lore_topic(name: Any) -> str:
    """The bare, lowercased topic of a Lore ("undead"), for comparing names
    that may be recorded any of these ways:

    * ``"Undead"`` -- Pathbuilder's own JSON export, which strips the suffix.
    * ``"Undead Lore"`` -- the skill's real name, used by the ingested data
      and by hand-authored character files.
    * ``"UndeadLore "`` -- run together, as older upstream releases had it.
    * ``"Lore: Undead"`` -- how Pathbuilder *displays* the skill, so what
      someone copying from the app writes.
    * ``"plane-of-fire"`` -- the slug a character document's choice records.
    * a misspelling in `LORE_MISSPELLINGS`.
    """
    text = strip_lore_prefix(correct_lore_spelling(str(name or ""))).lower().replace("-", " ")
    return re.sub(r"\s*lore$", "", text).strip()


def strip_lore_prefix(name: str) -> str:
    """`name` without the leading "Lore:" of Pathbuilder's display form."""
    return re.sub(r"^lore\s*:\s*", "", name.strip(), flags=re.IGNORECASE)


def lore_label(name: Any) -> str:
    """A Lore's printable name ("Undead Lore"), from any form `lore_topic` reads
    except a slug, whose capitals and spaces are gone."""
    text = strip_lore_prefix(correct_lore_spelling(str(name or "")))
    label = text if text.lower().endswith("lore") else f"{text} Lore"
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", label)


def lore_rank_value(character: dict, name: str) -> int:
    """The proficiency value of the named Lore, or of the character's best one
    when `name` is just "Lore" (as in "expert in any Lore skill"). Lores are
    recorded as `[topic, value]`, with the word "Lore" left off the topic."""
    topic = lore_topic(name)
    best = 0
    for row in character.get("lores") or []:
        if row and row[0] and (topic in ("", "any") or lore_topic(row[0]) == topic):
            value = row[1] if len(row) > 1 else None
            best = max(best, value if isinstance(value, int) else RANK_BONUS["trained"])
    return best


def next_rank(value: int) -> str | None:
    """The rank one step above the given proficiency value, or None if
    already legendary."""
    order = ["untrained", "trained", "expert", "master", "legendary"]
    current = RANK_BY_VALUE.get(value, "untrained")
    idx = order.index(current)
    return order[idx + 1] if idx + 1 < len(order) else None


def skill_rank_legal_at_level(rank: str, level: int) -> bool:
    """Fixed core rule: can a skill be raised to `rank` at character
    `level`, independent of class."""
    return level >= SKILL_RANK_MIN_LEVEL.get(rank, 1)


def armor_ac(
    dex_score: int,
    prof_value: int,
    level: int | None,
    ac_bonus: int,
    dex_cap: int | None,
    potency: int = 0,
) -> int:
    """PF2e AC with worn armor: 10 + (dex mod, capped by the armor's dex cap
    if any) + `proficiency_bonus` + the armor's item bonus +
    any potency rune. A potency rune is etched into the armor itself, so its
    bonus simply adds to the armor's own item bonus rather than needing
    separate bonus-type stacking rules. A raised shield is not included:
    whether it is raised is a turn-to-turn state no character file records, so
    `build_tools.calculate_derived_stats` reports that AC as a second number."""
    dex_mod = ability_mod(dex_score)
    effective_dex = min(dex_mod, dex_cap) if dex_cap is not None else dex_mod
    return 10 + effective_dex + proficiency_bonus(prof_value, level) + ac_bonus + potency


# Prerequisite wording -> the key a character's `proficiencies` uses for it.
_PROFICIENCY_KEYS = {
    "light armor": "light", "medium armor": "medium", "heavy armor": "heavy",
    "unarmored defense": "unarmored", "unarmed attacks": "unarmed",
    "simple weapons": "simple", "martial weapons": "martial",
    "fortitude saves": "fortitude", "reflex saves": "reflex", "will saves": "will",
}


def skill_rank_value(character: dict, skill: str) -> int | None:
    """Returns the character's current proficiency rank value (0/2/4/6/8)
    for a named skill, or None if the skill name can't be resolved at all
    (not one of the 16 core skills, not a Lore reference, and not present
    in the character's own proficiencies dict). A recognized skill simply
    absent from `proficiencies` defaults to untrained (0) -- every
    character is untrained-by-default in everything, that's not the same
    as "can't verify"."""
    proficiencies = character.get("proficiencies", {})
    key = skill.strip().lower()
    key = _PROFICIENCY_KEYS.get(key, key).replace(" ", "")
    if key in proficiencies:
        return proficiencies[key]
    if re.fullmatch(r"(?:.+ )?lore(?: skill)?", skill.strip().lower()):
        return lore_rank_value(character, re.sub(r" skill$", "", skill.strip().lower()))
    if key in KNOWN_SKILLS:
        return 0
    return None


_CASTING_TRADITIONS = ("arcane", "divine", "occult", "primal")


def _spellcasting_trained(character: dict, structured: dict) -> bool:
    """True if the character has a casting proficiency at trained+ in any (or
    a specified) tradition. Focus spells give one too, so by itself this isn't
    being a spellcaster -- see `_casts_spells`. Pathbuilder character JSON has been
    observed storing this two different ways depending on class/version --
    e.g. a Cleric stores divine proficiency under the bare tradition key
    "divine", while a Thaumaturge stores (always-present, often 0)
    "castingDivine" -- so both forms are checked."""
    prof = character.get("proficiencies", {})
    traditions = structured.get("tradition") or list(_CASTING_TRADITIONS)
    if isinstance(traditions, str):
        traditions = [traditions]
    return any(
        prof.get(t.lower(), 0) > 0 or prof.get(f"casting{t.capitalize()}", 0) > 0
        for t in traditions
    )


def _is_slotless(caster: dict) -> bool:
    return bool(caster.get("innate")) or caster.get("spellcastingType") in ("innate", "focus")


def _slot_spell_ranks(caster: dict) -> list[int]:
    """Ranks (1+) one spellcasting entry has slots for. Pathbuilder's `perDay`
    counts slots by rank with cantrips at index 0; a file without it is read
    by the ranks of the spells it lists."""
    if _is_slotless(caster):
        return []
    per_day = caster.get("perDay")
    if isinstance(per_day, list) and any(per_day):
        return [rank for rank, slots in enumerate(per_day) if rank and slots]
    return [
        s["spellLevel"] for s in caster.get("spells") or []
        if s.get("list") and isinstance(s.get("spellLevel"), int) and s["spellLevel"] > 0
    ]


#: Prerequisites that any of several skills or saves meets. The skills of an
#: action are those the Skill Actions table lists it under.
_ANY_SKILL = "at least one skill"
_ANY_SAVE = "at least one saving throw"
_SKILL_FOR_ACTION = re.compile(
    r"(?:an?|at least one|any) (?:skill (?:with the|used to|to) )?(recall knowledge|decipher writing)(?: action| skill)?"
)


def _any_rank_value(character: dict, text: str, derived: dict) -> tuple[bool, int | None]:
    """Whether `text` ("a skill with the recall knowledge action") leaves open
    which skill or save it means, and then the best value the character has in
    one of them. That is None if it isn't known: every character is trained in
    some skill, so a record without any leaves them out."""
    if text == _ANY_SAVE:
        proficiencies = character.get("proficiencies") or {}
        values = [proficiencies.get(save) for save in ("fortitude", "reflex", "will")]
        return True, None if None in values else max(values)
    if text == _ANY_SKILL:
        skills = [*KNOWN_SKILLS, "lore"]
    elif action := _SKILL_FOR_ACTION.fullmatch(text):
        skills = (derived.get("action_skills") or {}).get(action.group(1)) or []
    else:
        return False, None
    if not any(skill_rank_value(character, s) for s in (*KNOWN_SKILLS, "lore")):
        return True, None
    return True, max((skill_rank_value(character, s) or 0 for s in skills), default=None)


def _casts_spells(character: dict, structured: dict, derived: dict) -> bool | None:
    """Can the character cast spells (of a tradition / of at least a rank)?

    Slots are what counts: "Though you can cast your focus spells, you don't
    qualify for feats and other rules that require you to be a spellcaster or
    have a spellcasting class feature -- those require you to have spell
    slots", and innate spells are the same (Player Core pg. 298, AoN
    Rules.aspx?ID=2230 and ID=2232). A trained casting proficiency is therefore
    not enough by itself: a champion has one for devotion spells. It leaves the
    answer open only while something unrecorded could be giving slots."""
    level = character.get("level", 1)
    min_rank = structured.get("min_rank") or 1
    if min_rank > min((level + 1) // 2, 10):
        return False  # no class has slots of a rank above half its level, rounded up
    traditions = structured.get("tradition")
    casters = character.get("spellCasters") or []
    matching = [
        c for c in casters
        if not traditions or str(c.get("magicTradition") or "").lower() in traditions
    ]
    if any(max(_slot_spell_ranks(c), default=0) >= min_rank for c in matching):
        return True
    class_rank = derived.get("class_slot_rank")
    trained = _spellcasting_trained(character, {"tradition": traditions})
    if class_rank and class_rank >= min_rank and (not traditions or trained):
        return True
    if class_rank is None or derived.get("has_spellcasting_feat"):
        return None
    if trained and (class_rank or "feats" not in character):
        return None
    if structured.get("any_source") and (matching or trained):
        return None
    if any(not _is_slotless(c) for c in matching):
        return None  # cantrips only, or a rank of slots that isn't recorded
    # What is left is a caster of nothing, of other traditions, or a class
    # with slots whose tradition isn't on record.
    return None if class_rank and not casters else False


def _knows_spell(character: dict, structured: dict, derived: dict) -> bool | None:
    """True if a recorded spell matches. Never False: a prepared caster's list
    is one day's preparation, and innate spells often go unrecorded."""
    if traits := structured.get("traits"):
        known = derived.get("known_spell_traits") or ()
        return True if any(t in known for t in traits) else None
    name = structured["name"].lower()
    return True if name in known_spell_names(character) or name in (derived.get("granted") or ()) else None


def known_spell_names(character: dict) -> set[str]:
    """Lowercased names of every spell recorded on the character, from slots,
    innate casting or a focus pool."""
    names = [
        n for c in character.get("spellCasters") or []
        for group in c.get("spells") or [] for n in group.get("list") or []
    ]
    for by_tradition in (character.get("focus") or {}).values():
        # Pathbuilder nests focus by tradition then attribute; replay by tradition.
        for block in (by_tradition, *(by_tradition or {}).values()):
            if isinstance(block, dict):
                for key in ("focusCantrips", "focusSpells"):
                    names += block.get(key) or []
    return {str(n).strip().lower() for n in names if n}


def _is_class(character: dict, *names: str) -> bool:
    held = {(character.get(k) or "").lower() for k in ("class", "dualClass")}
    return not held.isdisjoint(names)


def _divine_font(character: dict, fonts: list[str], derived: dict) -> bool | None:
    """Healing ("heal") or harmful ("harm") font, a cleric class feature. The
    deity settles which unless it offers both, in which case the character's
    choice has to be on record."""
    labels = {"heal": "Healing Font", "harm": "Harmful Font"}
    if any(has_feature(character, labels[f]) or has_feat(character, labels[f]) for f in fonts):
        return True
    if not _is_class(character, "cleric"):
        return False
    if set(fonts) == set(labels):
        return True
    offered = (derived.get("deity") or {}).get("font")
    if not offered:
        return None
    if offered == fonts:
        return True
    if fonts[0] not in offered:
        return False
    # Versatile Font: "You can prepare either harm or heal" in the font's slots.
    return True if has_feat(character, "Versatile Font") else None


def _deity_matches(structured: dict, derived: dict) -> bool | None:
    """Unconfirmed when no deity is recorded -- most classes needn't have one,
    so its absence may only mean nobody wrote it down."""
    deity = derived.get("deity")
    if not deity:
        return None
    negate = bool(structured.get("negate"))
    if structured.get("any"):
        if deity["category"] == "philosophy" and not structured.get("or_philosophy"):
            return None
        return not negate
    if names := structured.get("names"):
        if deity["name"].lower() in {n.lower() for n in names}:
            return not negate
        # A pantheon or covenant is several deities under one name.
        return negate if deity["category"] in ("deity", "philosophy") else None
    if fonts := structured.get("font"):
        return set(fonts) <= set(deity["font"])
    if sanctification := structured.get("sanctification"):
        return not set(sanctification).isdisjoint(deity["sanctification"])
    if categories := structured.get("weapon_category"):
        found = deity["weapon_categories"]
        if not found.isdisjoint(categories):
            return True
        return None if not found or None in found else False
    return None


def _alignment(character: dict, structured: dict) -> bool | None:
    """Alignment is legacy-only. "N" is what replay writes for every
    character, so it says nothing; any other recorded value is a real one."""
    alignment = str(character.get("alignment") or "").strip().upper()
    if alignment not in {"LG", "NG", "CG", "LN", "CN", "LE", "NE", "CE"}:
        return None
    return (structured["component"][0].upper() in alignment) != bool(structured.get("negate"))


def _combine_checks(kind: str, results: list[bool | None]) -> bool | None:
    """Three-valued AND (`all_of`) / OR (`any_of`)."""
    decisive = kind == "any_of"
    if decisive in results:
        return decisive
    return None if None in results else not decisive


def referenced_names(kind: str, structured: dict | None, tags: list[str] | None = None) -> list[str]:
    """Every feat, feature, heritage, etc. a parsed prerequisite names,
    including inside an `all_of`/`any_of`. With `tags`, those of the entry a
    caller is matching by name, an option of a subclass-style choice is left
    out unless the entry belongs to that choice."""
    if not structured:
        return []
    if kind in ("all_of", "any_of"):
        return [n for p in structured["parts"] for n in referenced_names(p["kind"], p["structured"], tags)]
    if kind not in ("named_reference", "compound_named"):
        return []
    if tags is not None and structured.get("choice") and structured["choice"] not in tags:
        return []
    return [n for n in (structured.get("any_of") or [structured.get("name")]) if n]


VISION_RANK = {"normal": 0, "low-light-vision": 1, "darkvision": 2}
# Names as they actually appear in PF2e prerequisite/access text, mapped to
# the `ancestry_boosts.vision` / `item_senses.selector` vocabulary.
VISION_NAME_ALIASES = {
    "darkvision": "darkvision",
    "low-light vision": "low-light-vision",
    "low-light-vision": "low-light-vision",
}


def _companion(character: dict, name: str, derived: dict) -> bool | None:
    """A prerequisite for a familiar, an animal companion or a pet: something
    the character has, whichever feat or feature granted it.

    "Animal Companion", capitalized, is the feat of that name (AoN links it as
    one, where "animal companion" is the capability). A companion from another
    source, such as a beastmaster's, leaves that one unconfirmed: the feats
    asking for it work on any animal companion, but the letter of the
    prerequisite isn't met."""
    held = derived.get("companions") or {}
    if name != "Animal Companion":
        return True if has_feat(character, name) else held.get(name.lower())
    if has_feat(character, name) or held.get("animal companion feat"):
        return True
    return False if held.get("animal companion") is False else None


def _passive_trait(character: dict, structured: dict, derived: dict) -> bool | None:
    """Languages, size, Speeds, senses, unarmed attacks and creature traits.

    A language list or a size on record is complete, so it can rule a feat
    out. The rest are gathered from what recorded choices grant (see
    `passive_traits`), which misses items, grafts and anything only the text
    says, so finding none is unconfirmed."""
    kind, wanted = structured["type"], structured.get("any_of") or []
    if kind == "language":
        known = {str(n).strip().lower() for n in character.get("languages") or [] if n}
        known.discard("none selected")
        if not known:
            return None
        if at_least := structured.get("at_least"):
            return len(known) >= at_least
        return not known.isdisjoint(wanted)
    if kind == "size":
        size = derived.get("size")
        return None if size is None else size in wanted
    if kind == "speed":
        speeds = derived.get("speeds") or {}
        found = any(speeds[w] >= structured.get("at_least", 0) for w in wanted if w in speeds)
    else:
        found = not set(wanted).isdisjoint(derived.get(kind) or ())
    return (not structured.get("negate")) if found else None


def check_single_prerequisite(
    character: dict, kind: str, structured: dict | None, derived: dict | None = None
) -> bool | None:
    """Returns True (satisfied), False (definitely not satisfied), or None
    (can't be automatically verified -- surfaced as 'unconfirmed', never
    silently treated as satisfied).

    `derived` carries facts this module can't compute itself since it's
    deliberately DB-free (pure functions over the character dict):
    `{"granted": <names of the features, feats and actions the class and other
    choices come with>, "subclass_options": <{choice-group tag: {option:
    True | None}}>, "vision": <effective vision level>, ...and the other passive facts
    `passive_traits.derive` lists..., "class_hp": <int | None>, "class_slot_rank": <int | None>,
    "has_spellcasting_feat": <bool>, "action_skills": <{action: [skill]}>,
    "known_spell_traits": <set>, "deity": <dict | None>,
    "sanctification": <"holy" | "unholy" | None>,
    "versatile_heritage": <bool | None>, "feat_traits": <list>}`, resolved by the caller
    (`build_tools._build_derived`, which does need DB access) from the
    character's ancestry/heritage/taken feats/class. Absent/None `derived`
    just means those specific checks fall back to `None` (unconfirmed)
    instead of silently guessing."""
    if structured is None:
        return None

    if kind == "skill_rank":
        # Two shapes the ingestion's parser leaves in the `skill` field verbatim
        # rather than splitting: "acrobatics or athletics" (any of several) and
        # Skill Mastery's "at least one skill and expert in at least one skill"
        # (two ranks over any skills).
        text = str(structured["skill"]).strip().lower()
        both = re.fullmatch(
            r"at least one skill and (trained|expert|master|legendary) in at least one skill", text
        )
        if both:
            ranks = sorted(
                (skill_rank_value(character, s) or 0 for s in (*KNOWN_SKILLS, "lore")), reverse=True
            )
            first = RANK_BONUS.get(structured["rank"], 999)
            second = RANK_BONUS.get(both.group(1), 999)
            return len(ranks) >= 2 and ranks[0] >= max(first, second) and ranks[1] >= min(first, second)
        any_of, best = _any_rank_value(character, text, derived or {})
        if any_of:
            return None if best is None else best >= RANK_BONUS.get(structured["rank"], 999)
        if " or " in text:
            names = [n.strip() for n in re.split(r",|\bor\b", text) if n.strip()]
            values = [skill_rank_value(character, n) for n in names]
            threshold = RANK_BONUS.get(structured["rank"], 999)
            if any(v is not None and v >= threshold for v in values):
                return True
            return False if all(v is not None for v in values) else None
        current = skill_rank_value(character, structured["skill"])
        if current is None:
            return None
        return current >= RANK_BONUS.get(structured["rank"], 999)

    if kind == "ability_score":
        ability = ABILITY_KEYS.get(structured["ability"], structured["ability"][:3])
        score = default_character_abilities(character).get(ability, 10)
        threshold = structured["threshold"]
        if threshold.startswith("+"):
            return ability_mod(score) >= int(threshold[1:])
        digits = "".join(c for c in threshold if c.isdigit())
        return score >= int(digits) if digits else None

    if kind == "character_level":
        return character.get("level", 1) >= structured["level"]

    if kind == "named_reference":
        name = structured["name"]
        name_lower = name.lower()
        if tag := structured.get("choice"):
            # An option of a subclass-style choice, which only that choice can
            # give: the Warrior background is not a bard's warrior muse.
            options = (derived or {}).get("subclass_options")
            return None if options is None else options.get(tag, {}).get(name_lower, False)
        vision_target = VISION_NAME_ALIASES.get(name_lower)
        if vision_target:
            # A vision-level requirement (e.g. "darkvision") isn't a named
            # feat/ancestry/heritage/background/class -- matching it against
            # those (as this branch used to, unconditionally) always came
            # back False, even for a character whose ancestry/heritage
            # genuinely grants it. `derived["vision"]` is the caller-supplied
            # effective vision level (see this function's docstring); if the
            # caller didn't supply one, this specific check is honestly
            # unconfirmed rather than asserted false.
            current_vision = (derived or {}).get("vision")
            if current_vision is None:
                return None
            needed = VISION_RANK.get(vision_target, 0)
            if VISION_RANK.get(current_vision, 0) >= needed:
                return True
            # A feat that grants it under some condition or choice.
            possible = (derived or {}).get("possible_vision")
            return None if VISION_RANK.get(possible, 0) >= needed else False
        if name_lower in ("familiar", "animal companion", "pet"):
            return _companion(character, name, derived or {})
        base = strip_trailing_parenthetical(name)
        if base and not has_feat(character, name) and has_feat(character, base):
            # "Iruxi Armaments (Claws)" against a feat recorded without its
            # choice, or with a different one.
            recorded_bare = any(f and f[0] and f[0].strip().lower() == base.lower()
                                for f in character.get("feats", []))
            return None if recorded_bare else False
        facts = derived or {}
        held = (
            has_feat(character, name)
            or has_feature(character, name) and name_lower not in (facts.get("replaced_features") or ())
            or name_lower in (facts.get("granted") or ())
            # A database from before `knows_spell` covered bare spell names.
            or name_lower in known_spell_names(character)
            or (character.get("ancestry") or "").lower() == name_lower
            or (character.get("heritage") or "").lower() == name_lower
            or (character.get("background") or "").lower() == name_lower
            or (character.get("class") or "").lower() == name_lower
        )
        return True if held else None if name_lower in (facts.get("unsettled_features") or ()) else False

    if kind == "compound_named":
        return _combine_checks("any_of", [
            check_single_prerequisite(character, "named_reference", {**structured, "name": n}, derived)
            for n in structured["any_of"]
        ])

    if kind == "skill_rank_any":
        threshold = RANK_BONUS.get(structured["rank"], 999)
        values = [skill_rank_value(character, s) for s in structured["skills"]]
        if structured.get("depends_on_choice"):
            # "...depending on your chosen tradition": one of these is the
            # skill that counts, so only a unanimous answer is certain.
            met = {None if v is None else v >= threshold for v in values}
            return met.pop() if len(met) == 1 else None
        if any(v is not None and v >= threshold for v in values):
            return True
        if all(v is not None for v in values):
            return False
        return None

    if kind in ("all_of", "any_of"):
        return _combine_checks(kind, [
            check_single_prerequisite(character, p["kind"], p["structured"], derived)
            for p in structured["parts"]
        ])

    facts = derived or {}
    if kind == "casts_spells":
        return _casts_spells(character, structured, facts)
    if kind == "knows_spell":
        return _knows_spell(character, structured, facts)
    if kind == "casts_ritual":
        return True if character.get("rituals") else None
    if kind == "focus_pool":
        # A pool the record doesn't mention may just be unrecorded.
        return True if character.get("focusPoints") or character.get("focus") else None
    if kind == "divine_font":
        return _divine_font(character, structured["any_of"], facts)
    if kind == "deity":
        return _deity_matches(structured, facts)
    if kind == "class":
        return _is_class(character, *structured["any_of"])
    if kind == "sanctification":
        held = facts.get("sanctification")
        return None if held is None else (held in structured["any_of"]) != structured["negate"]
    if kind == "alignment":
        return _alignment(character, structured)
    if kind == "passive_trait":
        return _passive_trait(character, structured, facts)
    if kind == "versatile_heritage":
        return facts.get("versatile_heritage")
    if kind == "heritage_except":
        heritage = character.get("heritage")
        return heritage.strip().lower() != structured["heritage"] if heritage else None
    if kind == "feat_with_traits":
        owned = facts.get("feat_traits")
        if owned is None:
            return None
        return any(set(structured["traits"]) <= set(traits) for traits in owned)

    if kind == "override":
        # Overrides carry their own inner "kind" for dispatch. Any kind
        # with an existing evaluator can be reused directly (e.g. a
        # disambiguating any_of expressed as "compound_named"); a bespoke
        # kind like "spellcasting_trained" gets its own branch here.
        inner_kind = structured.get("kind")
        if inner_kind == "spellcasting_trained":
            # "You have a spellcasting class feature": the same rule, and the
            # same slots, as "ability to cast spells" (Player Core pg. 298).
            return _casts_spells(character, structured, facts)
        if inner_kind == "class_hp_threshold":
            class_hp = (derived or {}).get("class_hp")
            if class_hp is None:
                return None
            # "No more Hit Points per level than 8 + your Constitution
            # modifier" compares against what the class *grants* per level,
            # which is itself "N + your Constitution modifier" -- so the
            # Constitution term appears on both sides and cancels, leaving a
            # comparison of the two constants. `class_hp` is that constant, and
            # `max_hp` is the threshold's.
            #
            # This is deliberately not "8 + the character's Con modifier".
            # Reading it that way would let a d10 class in from Con +2 onward,
            # which inverts the feat: these are multiclass concessions for d6
            # and d8 classes. The sibling feats confirm it -- Barbarian and
            # Guardian Resiliency use a threshold of 10, which is exactly what
            # admits the d10 classes and still excludes the d12 barbarian. If
            # the modifier really were added, that variant would admit d12 at
            # Con +2 and the two thresholds would collapse into each other.
            return class_hp <= structured["max_hp"]
        if inner_kind == "class_feature_reference":
            # Only in databases built before `derived["granted"]` replaced
            # it: a magus feature, named by an override of its own.
            return (character.get("class") or "").lower() == structured["class"].lower()
        if inner_kind and inner_kind != "override":
            return check_single_prerequisite(character, inner_kind, structured, derived)
        return None

    return None


def evaluate_prerequisites(
    character: dict, prereq_rows: list, derived: dict | None = None
) -> tuple[str, list[dict]]:
    """Given a character and the `prerequisites` table rows for one entry,
    returns (status, checks) where status is 'eligible' if every row is
    satisfied or absent, 'ineligible' if any row is definitely False, else
    'unconfirmed'. `derived` is passed straight through to
    `check_single_prerequisite` -- see its docstring."""
    if not prereq_rows:
        return "eligible", []

    checks = []
    any_false = False
    any_none = False
    for row in prereq_rows:
        structured = json.loads(row["structured"]) if row["structured"] else None
        satisfied = check_single_prerequisite(character, row["kind"], structured, derived)
        checks.append({"raw_text": row["raw_text"], "satisfied": satisfied})
        if satisfied is False:
            any_false = True
        elif satisfied is None:
            any_none = True

    if any_false:
        return "ineligible", checks
    if any_none:
        return "unconfirmed", checks
    return "eligible", checks
