"""Skills and Lores that a heritage, class feature, subclass option or feat trains.

Three places say so, read in this order:

- A rule element, for most: an `ActiveEffectLike` on `system.skills.<skill>.rank`,
  or on `system.skills.<topic>-lore` for a Lore a class gives by itself (a
  thaumaturge's Esoteric Lore). Its value is a rank or a formula of the level.
  Where the player chooses the skill, the path refers to a `ChoiceSet`.
- The text, where no rule element names the skill: "You become trained in
  Society", "Apparition Skills Battlegrounds Lore, Heraldry Lore".
- `CHOSEN`, `DEITY_SKILL` and `HEAVY_ARMOR_CLASS` here, for the rest: Lores of
  the player's choice, and skills that depend on something else.

tests/test_skill_grants.py reads every entry of these kinds and fails when one
grants a skill that none of the three covers. `NOT_READ` says why a few are
left out. What a class itself trains at 1st level is in `class_skills`, what a
background trains in `background_skills`. A feat's text is read by
`feat_skill_grants`, and `of_feat` turns that into the same kind of grant.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from . import class_skills, passive_traits
from . import feat_skill_grants
from .feat_skill_grants import ADDITIONAL_LORE, SKILL_NAMES, TRAINED, Steps, _skills_in, clean

EXPERT_AT_5: Steps = ((1, 1), (5, 2))
#: "At 8th level and beyond [...] expert proficiency in their apparition skills;
#: at 16th level and beyond [...] master proficiency" (War of Immortals, AoN
#: Apparitions.aspx). The Animist Dedication feat says the same.
APPARITION: Steps = ((1, 1), (8, 2), (16, 3))

INT_OR_WIS = ("arcana", "crafting", "medicine", "nature", "occultism", "religion", "society", "survival")

#: What the player chooses, where only the text says so, by entry slug:
#: ("lore" or "skill", the skills to choose from or None for any, steps).
CHOSEN: dict[str, tuple[tuple[str, tuple[str, ...] | None, Steps], ...]] = {
    # "Choose one Lore skill related to what kind of tool you were [...] trained in this skill"
    "born-of-item": (("lore", None, TRAINED),),
    "tsukumogami-poppet": (("lore", None, TRAINED),),
    # "You become trained in two Lore skills of your choice"
    "half-moon-sarangay": (("lore", None, TRAINED), ("lore", None, TRAINED)),
    # "one Lore skill and one other Intelligence- or Wisdom-based skill of your
    # choice. At 5th level, you become expert in the chosen skills."
    "lorekeeper-shisk": (("lore", None, EXPERT_AT_5), ("skill", INT_OR_WIS, EXPERT_AT_5)),
    # "You gain the Additional Lore [...] feat" for a Lore of your choice
    "newly-minted-automaton": (("lore", None, ADDITIONAL_LORE),),
    "sage-jotunborn": (("lore", None, ADDITIONAL_LORE),),
    # The oracle mystery: "Mystery Skill Occultism and one Lore skill of your choice"
    "lore": (("lore", None, TRAINED),),
}

#: Entries that train the skill listed for the character's deity.
DEITY_SKILL = frozenset({"deity-champion", "deity-cleric", "avenger"})

#: "If your class makes you trained in all types of armor, you instead become
#: trained in Athletics [...] and gain the Armor Assist skill feat."
HEAVY_ARMOR_CLASS = {"cataphract-fleshwarp": ("athletics", "Armor Assist")}

#: Skills named by an entry of these kinds that no character gets from it here.
NOT_READ: dict[str, str] = {
    **{
        f"{element}-gate": "only with the gate's skill junction, one of several junctions the player picks from"
        for element in ("air", "earth", "fire", "metal", "water", "wood")
    },
    "initiate-benefit-tome": "chosen anew each day, and never a prerequisite for anything permanent",
}

#: Class features that give skill increases beyond the class's own, for a few
#: skills only: (levels, those skills). For a swashbuckler, "you gain an
#: additional skill increase you can apply only to Acrobatics or the skill from
#: your swashbuckler's style"; None stands for the latter.
EXTRA_INCREASES: dict[str, tuple[tuple[int, ...], tuple[str | None, ...]]] = {
    "stylish-tricks": ((3, 7, 15), ("acrobatics", None)),
    "thaumaturgic-expertise": ((9,), ("arcana", "nature", "occultism", "religion")),
    "thaumaturgic-mastery": ((17,), ("arcana", "nature", "occultism", "religion")),
}

_FIXED_PATH = re.compile(r"system\.skills\.([a-z-]+?)(?:\.rank)?")
_CHOSEN_PATH = re.compile(r"(?:system\.skills\.)?\{item\|flags\.system\.rulesSelections\.(\w+)(?:\.skill)?\}(?:\.rank)?")
_LEVEL_STEP = re.compile(r"gte\(@actor\.level,\s*(\d+)\),\s*(\d)\)?,\s*")
_FORMULA = re.compile(r"(?:ternary|match)\((?:(?:when\()?gte\(@actor\.level,\s*\d+\),\s*\d\)?,\s*)+(\d)\)")
# An option of a feat that gives nothing but membership ("You don't gain any of
# the other benefits of the order you chose", Order Explorer).
_GIVEN_BY_FEAT = re.compile(r"parent:granter:slug:.+|feat:[\w-]+:[\w-]+")

_OTHERWISE = re.compile(r"\s*\((?:or (?:another|a) )[^)]*\)")
_TRAINED_IN = re.compile(r"(?:^|[.;,] )[Yy]ou(?:'re| are| become) trained in ((?:(?!,? and (?:you )?gain\b)[^.;])*)")
_NOT_FIXED = re.compile(r"\bchoice\b|\bor\b|\bone\b", re.IGNORECASE)
_LORE_NAME = re.compile(r"\b([A-Z][\w'’-]*(?: [A-Z][\w'’-]*)*) Lore\b")
_SKILL_LINE = re.compile(r"<strong>\s*((?:\w+ )?Skills?)\s*</strong>\s*:?\s*([^<]*)")

_LORE_KINDS = ("heritages", "ancestries", "ancestry-features", "class-features", "classes")


@dataclass(frozen=True)
class Read:
    """One skill or Lore an entry trains. `name` is a skill slug or a Lore's
    name without the word; None is a pick of the player's, from `options` or,
    with none, from anything of that kind."""

    kind: str  # "skill" or "lore"
    name: str | None
    options: tuple[str, ...] | None
    steps: Steps


@dataclass(frozen=True)
class Grant(Read):
    level: int
    source: str
    #: The slugs a `skillTraining` choice may give as its `grantedBy`, the best
    #: one first.
    granted_by: tuple[str, ...]
    #: What a feat says happens if the skill was trained already: "expert",
    #: "free" (any skill), "chosen" (a raise of the player's choice), or None
    #: for the general rule, another skill or Lore (Player Core pg. 225).
    if_trained: str | None = None
    #: For a pick of a feat's: the text ties the skill to a choice that it
    #: doesn't name, such as a deity or bloodline.
    unnamed: bool = False
    #: Whether a feat gives it.
    feat: bool = False

    def rank_at(self, level: int) -> int:
        """The rank it gives at a character level, 0 before it is gained."""
        return max((rank for at, rank in self.steps if at <= level), default=0) if level >= self.level else 0

    @property
    def rises(self) -> bool:
        return self.steps[-1][1] > 1

    def label(self) -> str:
        return f"{self.name} Lore" if self.kind == "lore" else str(self.name).capitalize()


def rank_steps(value: Any) -> Steps | None:
    """A rule element's rank as steps: `1`, `ternary(gte(@actor.level,5),2,1)`
    or a `match` of several such levels. None for any other formula."""
    if isinstance(value, int):
        return ((1, value),)
    if not (formula := _FORMULA.fullmatch(str(value).strip())):
        return None
    steps = [(int(level), int(rank)) for level, rank in _LEVEL_STEP.findall(formula[0])]
    return tuple(sorted([(1, int(formula[1])), *steps]))


def _options(choice_set: dict[str, Any] | None, tradition: str | None) -> tuple[bool, tuple[str, ...] | None]:
    """(whether a ChoiceSet picks a skill, the skills it offers or None for
    any). An option that goes with a magical tradition is settled by the one
    the character casts in."""
    choices = (choice_set or {}).get("choices")
    if isinstance(choices, dict):
        return choices.get("config") == "skills", None
    found: list[str] = []
    for choice in choices or []:
        value = choice.get("value")
        if isinstance(value, dict):
            if tradition and value.get("tradition") not in (None, tradition):
                continue
            value = value.get("skill")
        skill = _FIXED_PATH.fullmatch(str(value))
        skill = skill[1] if skill else value
        if skill in SKILL_NAMES and skill not in found:
            found.append(skill)
    return bool(found), tuple(found)


def read(
    entry: dict[str, Any], holds: Callable[[Any], bool | None] = lambda _: True, tradition: str | None = None
) -> list[Read]:
    """Every skill and Lore one entry trains. `holds` settles a rule element's
    predicate; one it can't settle grants nothing."""
    found: list[Read] = []
    rules = entry["system"].get("rules") or []
    choice_sets = {r.get("flag"): r for r in rules if r.get("key") == "ChoiceSet"}
    by_rule: set[str] = set()
    for rule in rules:
        if rule.get("key") != "ActiveEffectLike":
            continue
        path, value = str(rule.get("path")), rule.get("value")
        steps = rank_steps(value.get("rank") if isinstance(value, dict) else value)
        if fixed := _FIXED_PATH.fullmatch(path):
            by_rule.add(fixed[1])
            if steps and holds(rule.get("predicate")) is True:
                topic = fixed[1].removesuffix("-lore")
                lore = topic != fixed[1]
                name = topic.replace("-", " ").title() if lore else topic
                found.append(Read("lore" if lore else "skill", name, None, steps))
        elif chosen := _CHOSEN_PATH.fullmatch(path):
            is_skill, options = _options(choice_sets.get(chosen[1]), tradition)
            if is_skill and steps and holds(rule.get("predicate")) is True:
                name = options[0] if options and len(options) == 1 else None
                found.append(Read("skill", name, None if name else options, steps))
    # A class archetype's adjustments restate what the class trains: they are
    # in `class_skills.CLASS_ARCHETYPES`.
    if entry["pack"] in ("heritages", "class-features") and "class-archetype" not in passive_traits._tags(entry):
        found += _read_text(entry["description"] or "", by_rule)
    found += [Read(kind, None, options, steps) for kind, options, steps in CHOSEN.get(entry["slug"], ())]
    return found


def _read_text(html: str, by_rule: set[str]) -> list[Read]:
    found = []
    for label, listed in _SKILL_LINE.findall(html):
        steps = APPARITION if label.startswith("Apparition") else TRAINED
        found += [Read("lore", name, None, steps) for name in _LORE_NAME.findall(listed)]
    for clause in _TRAINED_IN.findall(_OTHERWISE.sub("", clean(html))):
        names = _LORE_NAME.findall(clause)
        # "trained in Crafting and Cooking Lore": the topic is only "Cooking".
        found += [Read("lore", n, None, TRAINED) for n in names if f"{passive_traits._slug(n)}-lore" not in by_rule]
        if not _NOT_FIXED.search(clause):
            found += [Read("skill", s, None, TRAINED) for s in _skills_in(clause) if s not in by_rule]
    return found


def _without_feat_options(predicate: Any, from_feat: bool) -> Any:
    """`predicate` without its conditions on the feat an option came from
    ("not: feat:order-explorer:storm-order"), or False if one of them fails."""
    if not isinstance(predicate, list):
        return predicate
    rest = [
        p for p in predicate
        if not (isinstance(p, dict) and isinstance(p.get("not"), str) and _GIVEN_BY_FEAT.fullmatch(p["not"]))
    ]
    return False if from_feat and len(rest) < len(predicate) else rest


def _tradition(character: dict[str, Any]) -> str | None:
    """The tradition of the character's own slots, the first one recorded."""
    for caster in character.get("spellCasters") or []:
        if isinstance(caster, dict) and caster.get("spellcastingType") in ("prepared", "spontaneous"):
            return caster.get("magicTradition")
    return None


def archetypes(held: passive_traits._Entries) -> set[str]:
    """The class archetypes held, which change what the class itself trains."""
    return {e["slug"] for e in held.held.values() if e["slug"] in class_skills.CLASS_ARCHETYPES}


def trained_in_heavy_armor(held: passive_traits._Entries) -> bool:
    return any(
        ((e["system"].get("defenses") or {}).get("heavy") or 0) > 0
        for e in held.held.values() if e["pack"] == "classes"
    )


def derive(
    held: passive_traits._Entries,
    character: dict[str, Any],
    *,
    tradition: str | None = None,
    levels: dict[str, int] | None = None,
) -> list[Grant]:
    """What the entries behind a Pathbuilder-shaped character's record train,
    in the order gained. `levels` gives the level of an option where that is
    recorded, by slug. What the class trains at 1st level isn't repeated."""
    tradition = tradition or _tradition(character)
    entries = held.held
    gained: dict[str, int] = {}
    slugs: dict[str, tuple[str, ...]] = {}
    own = {passive_traits._slug(str(character.get(k) or "")) for k in ("class", "dualClass")} - {""}

    for entry in entries.values():
        if entry["pack"] == "classes":
            for item in (entry["system"].get("items") or {}).values():
                gained[str(item.get("uuid") or "").rpartition(".")[2]] = item.get("level") or 1
    for name, *rest in (f for f in character.get("feats") or [] if f and f[0]):
        taken_at = rest[2] if len(rest) > 2 and isinstance(rest[2], int) else 1
        for entry in entries.values():
            if entry["pack"] == "feats" and str(name).lower().startswith(entry["name"].lower()):
                gained.setdefault(entry["id"], taken_at)

    # Subclass options: when each was chosen, and whether it is one of a second
    # kind that a feat gave. More than the character gets of one kind are only
    # there to swap in (an animist's apparitions).
    asked = held._choices()
    options: dict[str, dict[str, Any]] = {}
    later: set[str] = set()
    spare: set[str] = set()
    for owner in sorted(own | {tag.partition("-")[0] for tag in asked}):
        for level, asker, tag, place, option in held._class_picks(owner, character):
            id_ = option["id"]
            options[id_] = option
            gained[id_] = (levels or {}).get(option["slug"], level)
            slugs[id_] = (passive_traits._slug(asker), *([owner] if owner in own else []))
            if place:
                later.add(id_)
            if tag in asked and place >= len(asked[tag][0]):
                spare.add(id_)
            # "You become trained in Acrobatics or the skill associated with
            # your style": a choice made in the dedication, not the style's.
            if tag == "swashbuckler-style" and owner not in own:
                spare.add(id_)

    def granters(id_: str) -> list[str]:
        chain = []
        while (id_ := held.granted_by.get(id_, "")) and id_ not in chain:
            chain.append(id_)
        return chain

    found: list[Grant] = []
    for id_, entry in {**entries, **options}.items():
        if entry["pack"] not in _LORE_KINDS or id_ in spare:
            continue
        chain = granters(id_)
        level = next((gained[i] for i in (id_, *chain) if i in gained), 1)
        names = [entry["slug"], *slugs.get(id_, ()), *(entries[i]["slug"] for i in chain if i in entries)]
        if chain and id_ not in options:
            # A feature that came by itself: a file records the class or feat.
            names.reverse()
        granted_by = tuple(dict.fromkeys(names))
        from_feat = id_ in later

        def holds(predicate: Any) -> bool | None:
            rest = _without_feat_options(predicate, from_feat)
            return False if rest is False else held.holds(rest)

        reads = read(entry, holds, tradition)
        source = entry["name"]
        if entry["pack"] == "classes":
            # Trained at 1st level, and choosing between two skills, are `class_skills`'.
            reads = [
                Read(r.kind, r.name, None, steps) for r in reads
                if r.name and (steps := tuple(s for s in r.steps if s[1] > 1))
            ]
            level = min((s[0] for r in reads for s in r.steps), default=1)
        if entry["slug"] in HEAVY_ARMOR_CLASS:
            skill = HEAVY_ARMOR_CLASS[entry["slug"]][0]
            reads = [Read("skill", skill, None, TRAINED)] if trained_in_heavy_armor(held) else []
        found += [Grant(r.kind, r.name, r.options, r.steps, level, source, granted_by) for r in reads]
        if entry["slug"] in DEITY_SKILL:
            found += _deity_skill(held, character, entry, level, granted_by)
    order = {"heritages": 0}
    packs = {e["name"]: order.get(e["pack"], 1) for e in entries.values()}
    return sorted(found, key=lambda g: (g.level, packs.get(g.source, 1)))


def of_feat(slug: str, name: str, description: str, level: int) -> list[Grant]:
    """What a feat taken at `level` trains and raises."""
    parsed = feat_skill_grants.parse(description, slug)
    found = []
    for kind, reads in (("skill", parsed["grants"]), ("lore", parsed["lores"])):
        for g in reads:
            fixed = g["options"][0] if g["kind"] == "fixed" else None
            options = tuple(g["options"]) if g["options"] and not fixed else None
            found.append(
                Grant(kind, fixed, options, g.get("steps", TRAINED), level, name, (slug,), g["if_trained"], feat=True)
            )
    found += [Grant("skill", None, None, TRAINED, level, name, (slug,), unnamed=True, feat=True)] * parsed["unresolved"]
    return found + [Grant(r["kind"], r["name"], None, r["steps"], level, name, (slug,), feat=True) for r in parsed["raises"]]


def extra_increases(
    held: passive_traits._Entries, grants: Iterable[Grant]
) -> list[tuple[int, frozenset[str] | None]]:
    """(level, the skills it can go to) for each `EXTRA_INCREASES` of the
    features held. None instead of the skills where the style isn't known."""
    style = {g.name for g in grants if "swashbucklers-style" in g.granted_by and g.kind == "skill" and g.name}
    found = []
    for entry in held.held.values():
        if entry["pack"] == "class-features" and entry["slug"] in EXTRA_INCREASES:
            levels, skills = EXTRA_INCREASES[entry["slug"]]
            unknown = None in skills and not style
            options = None if unknown else frozenset({s for s in skills if s} | (style if None in skills else set()))
            found += [(level, options) for level in levels]
    return found


def _deity_skill(
    held: passive_traits._Entries, character: dict[str, Any], entry: dict[str, Any], level: int,
    granted_by: tuple[str, ...],
) -> Iterable[Grant]:
    name = str(character.get("deity") or "").strip()
    row = held.conn.execute(
        "SELECT name, raw_json FROM entries WHERE pack = 'deities' AND name = ? COLLATE NOCASE", (name,)
    ).fetchone() if name else None
    if row is None:
        # The record doesn't say which deity, so not which skill either.
        return [Grant("skill", None, None, TRAINED, level, entry["name"], granted_by)]
    skills = tuple(json.loads(row["raw_json"])["system"].get("skill") or ())
    if not skills:
        return []
    one = skills[0] if len(skills) == 1 else None
    source = f"{entry['name']}: {row['name']}"
    return [Grant("skill", one, None if one else skills, TRAINED, level, source, granted_by)]


def for_character(conn: Any, character: dict[str, Any]) -> tuple[list[Grant], set[str]]:
    """`derive` and `archetypes` for a character that isn't being replayed."""
    held = passive_traits.recorded_entries(conn, character)
    return derive(held, character), archetypes(held)
