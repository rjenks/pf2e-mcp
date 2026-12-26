"""Corrections to a class's 1st-level trained skills.

`class_progression.trained_skills` comes from the upstream Foundry class item's
`system.trainedSkills`, and that field does not say everything the printed class
entry says. Three different things go missing, and each costs a character real
skills:

**A flat skill simply absent.** The Ranger is trained in *Nature and Survival*
(Player Core; confirmed against Archives of Nethys and against GM Core's
dual-class worked example, which says "the trained proficiency rank in Nature
and Survival from ranger"). The upstream field carries only
`{"additional": 4, "value": ["survival"]}`; Nature sits in a rule element
ingestion doesn't read, so every Ranger built against this data silently lost a
trained skill, and typically spent one of their free picks buying back something
they already had. The Commander's Warfare Lore goes missing the same way.

**A choice between named skills.** A Fighter is trained in "your choice of
Acrobatics or Athletics", on top of the free picks. `additional` doesn't count
it, so a reader that stops there is one skill short.

**A skill the class defers to a subclass or deity.** A Cleric is trained in "one
skill determined by your deity", a Druid in "one skill determined by your
druidic order", a Sorcerer in "two skills determined by your bloodline". These
genuinely cannot live in `fixed`, since they are not knowable from the class
alone -- but saying nothing about them leaves a caller counting too few skills
and never knowing to ask. They are surfaced as `conditional` so the count can be
right even when the specific skill cannot be.

All 29 classes are audited against the "Skills" entry under Initial
Proficiencies on their Archives of Nethys pages (tests/test_class_skills.py
holds what each one says). A class outside `AUDITED` is one published since, so
its absence from the tables means "unchecked", not "correct".
"""

from __future__ import annotations

from typing import Any, Iterable

# Unconditional skills the upstream data omits outright. Keep this to skills
# the class entry grants flatly, with no choice and no subclass dependency --
# anything conditional belongs in CONDITIONAL_SKILLS instead.
MISSING_FIXED_SKILLS: dict[str, list[str]] = {
    "ranger": ["nature"],
}

# The same for a Lore. Commander, Battlecry! p. 21: "Trained in Society and
# Warfare Lore".
MISSING_FIXED_LORES: dict[str, list[str]] = {
    "commander": ["Warfare Lore"],
}

# "Trained in your choice of X or Y": one skill each, besides `additional`. The
# Fighter's and Runesmith's are also ChoiceSets on the class item; the Animist's
# (War of Immortals p. 10, "Religion and either Nature or Occultism") is not.
CHOICE_SKILLS: dict[str, list[str]] = {
    "animist": ["nature", "occultism"],
    "fighter": ["acrobatics", "athletics"],
    "runesmith": ["arcana", "nature", "occultism", "religion"],
}

# Skills a class grants but defers to a subclass, deity or other later choice.
# The value is the wording from the class entry, so a caller can quote it when
# asking the player which skill they actually got.
CONDITIONAL_SKILLS: dict[str, str] = {
    "champion": "one skill determined by your choice of deity",
    "cleric": "one skill determined by your choice of deity",
    "druid": "one skill determined by your druidic order",
    "gunslinger": "one or more skills determined by your gunslinger's way",
    "investigator": "one or more skills determined by your methodology",
    "oracle": "one or more skills determined by your mystery",
    "rogue": "one or more skills determined by your racket",
    "sorcerer": "two skills determined by your bloodline",
    "summoner": "one or more skills determined by your eidolon",
    "swashbuckler": "one skill determined by your swashbuckler's style",
    "witch": "one skill determined by your patron",
}

# What a class archetype puts in place of its class's own skills, from the
# archetype's "Adjustments" (the class feature of the same slug). `additional`
# replaces the class's number, `fixed` is added to what it trains and `without`
# taken from it, and `no_choice` drops its choice between named skills. A skill
# that the feature has a rule element for (an avenger's Intimidation and
# Religion) is not repeated here: `skill_grants` reads it.
CLASS_ARCHETYPES: dict[str, dict[str, Any]] = {
    # "Intimidation, Religion, Stealth, the divine skill granted by your racket,
    # and a number of additional skills equal to 3 plus your Intelligence modifier"
    "avenger": {"additional": 3},
    # "Athletics, Medicine, and a number of additional skills equal to 2 plus
    # your Intelligence modifier"
    "bloodrager": {"additional": 2, "fixed": ["medicine"]},
    # "You are trained in Religion instead of Nature."
    "vindicator": {"without": ["nature"]},
    # "You are trained in both Acrobatics and Athletics, rather than one or the other."
    "warrior-of-legend": {"fixed": ["acrobatics", "athletics"], "no_choice": True},
}

# Classes checked against Archives of Nethys. Anything not here is unverified,
# and its absence from the tables above says nothing about its correctness.
AUDITED: frozenset[str] = frozenset({
    "alchemist", "animist", "barbarian", "bard", "champion", "cleric",
    "commander", "druid", "exemplar", "fighter", "guardian", "gunslinger",
    "inventor", "investigator", "kineticist", "magus", "monk", "necromancer",
    "oracle", "psychic", "ranger", "rogue", "runesmith", "sorcerer", "summoner",
    "swashbuckler", "thaumaturge", "witch", "wizard",
})


def apply(
    class_slug: str, trained: dict[str, Any] | None, archetypes: Iterable[str] = ()
) -> dict[str, Any]:
    """Merge the corrections into one class's `trained_skills` dict, and the
    changes of any of the character's `archetypes` in `CLASS_ARCHETYPES`.

    Returns a new dict; the input is left alone. `fixed` gains any flatly
    missing skill, without duplicating one already present, `lore` holds a Lore
    the class grants flatly, `choice` a pick between named skills, and
    `conditional` is added where the class defers a skill to a later choice.
    `additional_formula` states the free picks as the class entry does, since
    `additional` alone reads as the total and is not: every class adds the
    character's Intelligence modifier (#11).
    """
    result = dict(trained or {})
    slug = (class_slug or "").strip().lower()

    fixed = list(result.get("fixed") or [])
    have = {s.strip().lower() for s in fixed if s}
    for skill in MISSING_FIXED_SKILLS.get(slug, []):
        if skill.lower() not in have:
            fixed.append(skill)
            have.add(skill.lower())
    changes = [CLASS_ARCHETYPES[a] for a in archetypes if a in CLASS_ARCHETYPES]
    for change in changes:
        fixed = [s for s in fixed if s not in change.get("without", [])]
        fixed += [s for s in change.get("fixed", []) if s not in fixed]
        if "additional" in change:
            result["additional"] = change["additional"]
    result["fixed"] = fixed
    if "additional" in result:
        result["additional_formula"] = f"{result['additional']} + Intelligence modifier"

    if slug in MISSING_FIXED_LORES:
        result["lore"] = list(MISSING_FIXED_LORES[slug])
    if slug in CHOICE_SKILLS and not any(change.get("no_choice") for change in changes):
        result["choice"] = [{
            "flag": f"{slug}Skill",
            "options": [{"label": s.capitalize(), "value": s} for s in CHOICE_SKILLS[slug]],
        }]

    conditional = CONDITIONAL_SKILLS.get(slug)
    if conditional:
        result["conditional"] = conditional
    result["audited"] = slug in AUDITED
    return result
