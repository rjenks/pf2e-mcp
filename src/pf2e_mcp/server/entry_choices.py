"""Choices made inside a background or heritage that decide what else it gives.

"You're trained in your choice of the Society or Thievery skill. You gain a
skill feat: Eye for Numbers if you chose Society or Subtle Theft if you chose
Thievery" (Money Counter). In the rules data that is a `ChoiceSet`, and other
rule elements that name its option in their `predicate` or, as
`{item|flags.system.rulesSelections.skill}`, in what they give. `resolve` puts
the options taken in their place, so that everything that reads rule elements
finds what the character has: `passive_traits` does so for each entry whose
choice is on record.

`background_skill` finds the skill taken in a background. It can be recorded as
a `skillTraining` choice, or follow from the feat that goes with it. Any other
choice is an `other` choice in the plan that picks the background or heritage
itself, with the option as its `parameter`: "foundling" families (Willowshore
Urchin), the Beginner Box's Warden Human.

`feat_picks` has the feats of the player's choice.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Collection, Iterable, Mapping, NamedTuple

from . import background_skills, feat_skill_grants, pf2e_math as m

#: What stands for the option taken in one of an entry's own ChoiceSets. The
#: Hunted has it in lower case.
CHOSEN = re.compile(r"\{item\|flags\.system\.rules[sS]elections\.(\w+)(?:\.(\w+))?\}")
_FEAT_UUID = "Compendium.pf2e.feats-srd."
_SKILL_PATH = re.compile(r"system\.skills\.([a-z]+)\.rank")

#: What a feat that these give was chosen for, where only their text says so.
#: None stands for the skill or Lore chosen in the background itself.
PARAMETERS: dict[str, dict[str, str | None]] = {
    # "You gain the Assurance skill feat with Piloting Lore."
    "aeronaut": {"assurance": "Piloting Lore"},
    # "...either the Driving Lore or Piloting Lore skill. You gain the Assurance
    # skill feat with the chosen lore."
    "driver": {"assurance": None},
    # "...the deity's listed Divine Skill and gain the Assurance feat with that skill"
    "raised-by-belief": {"assurance": None},
    # "...the Assurance skill feat for Society"
    "hermean-heritor": {"assurance": "Society"},
    # "...the Terrain Expertise skill feat with underground terrain"
    "miner": {"terrain-expertise": "underground"},
    "sandswept-survivor": {"terrain-expertise": "underground"},
    "mount-spire-guide": {"terrain-expertise": "mountain"},
    # "...the Terrain Stalker (underbrush) skill feat"
    "nirmathi-guerrilla": {"terrain-stalker": "underbrush"},
    "whisperwood-warden": {"terrain-stalker": "underbrush"},
    # "...the Additional Lore feat for Boneyard Lore"
    "returned": {"additional-lore": "Boneyard Lore"},
    # "...Terrain Stalker skill feat, except you must choose rubble"
    "stalker-minotaur": {"terrain-stalker": "rubble"},
}


#: Backgrounds that train the deity's own skill: "You're trained in the deity's
#: listed Divine Skill".
BY_DEITY = frozenset({"raised-by-belief"})


def slug(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text).replace("'", "").lower()).strip("-")


def flag(entry: Mapping[str, Any], rule: Mapping[str, Any]) -> str:
    """The name under which an entry's rule elements refer to a ChoiceSet."""
    first, *rest = entry["slug"].split("-")
    return rule.get("flag") or first + "".join(word.capitalize() for word in rest)


def options(rule: Mapping[str, Any]) -> list[Any]:
    """The values that a ChoiceSet lists by itself, instead of asking for them."""
    offered = rule.get("choices")
    if rule.get("key") != "ChoiceSet":
        return []
    if isinstance(offered, dict) and offered.get("config") == "skills":
        return list(feat_skill_grants.SKILL_NAMES)
    return [o["value"] for o in offered if isinstance(o, dict) and "value" in o] if isinstance(offered, list) else []


def _skill(value: Any) -> str | None:
    """The skill that an option is: "society", or one with the feat it brings,
    `{"skill": "thievery", "feat": ...}`."""
    name = (value.get("skill") or value.get("slug")) if isinstance(value, dict) else value
    return name if name in m.KNOWN_SKILLS else None


def _name(value: Any) -> str:
    return slug(_skill(value) or (value if isinstance(value, str) else ""))


def _filled(value: Any, taken: Mapping[str, Any]) -> Any:
    if isinstance(value, dict):
        return {key: _filled(part, taken) for key, part in value.items()}
    if isinstance(value, list):
        return [_filled(part, taken) for part in value]
    if not isinstance(value, str):
        return value

    def fill(match: re.Match[str]) -> str:
        chosen = taken.get(match[1])
        if isinstance(chosen, dict):
            chosen = chosen.get(match[2]) if match[2] else _skill(chosen)
        return match[0] if chosen is None else str(chosen)

    return CHOSEN.sub(fill, value)


class Resolved(NamedTuple):
    rules: list[dict[str, Any]]
    #: The roll options that say what was taken, and the prefixes of those that
    #: would have said it of another option.
    atoms: set[str]
    prefixes: set[str]


def resolve(entry: Mapping[str, Any], chosen: Iterable[str]) -> Resolved:
    """An entry's rule elements with the options in `chosen`, by slug, taken in
    its ChoiceSets. "No adjustment" is taken where nothing else is."""
    rules = entry["system"].get("rules") or []
    wanted = {slug(text) for text in chosen}
    asked = [(rule, values) for rule in rules if (values := options(rule))]
    taken: dict[str, Any] = {}
    atoms: set[str] = set()
    prefixes: set[str] = set()

    def leads_to(roll: str) -> bool:
        """Whether an option is asked for one of those that were taken."""
        return any(
            rule.get("predicate") == [roll] and any(_name(value) in wanted for value in values)
            for rule, values in asked
        )

    for rule, values in asked:
        if not all(isinstance(p, str) and p in atoms for p in rule.get("predicate") or []):
            continue
        roll = rule.get("rollOption")
        found = [v for v in values if _name(v) in wanted or roll and leads_to(f"{roll}:{_name(v)}")]
        found = found or [v for v in values if v == "none"]
        if found:
            taken[flag(entry, rule)] = found[0]
            if roll:
                atoms.add(f"{roll}:{_name(found[0])}")
                prefixes.add(f"{roll}:")
    return Resolved([_filled(rule, taken) for rule in rules], atoms, prefixes)


def named_in(entry: Mapping[str, Any]) -> list[str]:
    """Every option that an entry's own ChoiceSets list, by slug, but for the
    skills, feats and items among them, which are recorded as what they are."""
    return list(dict.fromkeys(
        name for rule in entry["system"].get("rules") or [] for value in options(rule)
        if isinstance(value, str) and not _skill(value) and not value.startswith("Compendium.")
        and (name := slug(value))
    ))


#: What a choice in a heritage or background has to change to be asked for.
_COUNTED = ("GrantItem", "FlatModifier", "ActiveEffectLike", "BaseSpeed")


def undecided(held: Any, made: Mapping[str, Collection[str]]) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """Each choice inside a held heritage or background that isn't recorded, or
    as an option that it doesn't have: as findings, and as reports in the form
    of `rank_rules.Pick`, which is recorded the same way. `made` is what was
    chosen, by slug. A skill is `background_skill`'s to find."""
    found, reports = [], []
    for entry in held.held.values():
        named = named_in(entry) if entry["pack"] in ("backgrounds", "heritages") else []
        if not named:
            continue
        rules = entry["system"].get("rules") or []
        asked = [
            rule for rule in rules if rule.get("rollOption") and not rule.get("predicate") and options(rule)
            and not any(atom.startswith(f"{rule['rollOption']}:") for atom in held.atoms)
            and all(isinstance(v, str) and not v.startswith("Compendium.") and not _skill(v) for v in options(rule))
            and any(
                other.get("key") in _COUNTED and f'"{rule["rollOption"]}:' in json.dumps(other.get("predicate"))
                for other in rules
            )
            and not any(  # Brevic Noble's lineages, each with a skill of its own
                _SKILL_PATH.fullmatch(str(other.get("path"))) for other in rules
            )
        ]
        wrong = [text for text in made.get(entry["slug"], ()) if slug(text) not in named]
        path = f"/build/{entry['pack'].removesuffix('s')}"
        wants = f"with the slot 'other', the pick {entry['slug']!r} and one of {', '.join(named)} as its `parameter`"
        if wrong and not any(_skill(slug(text)) for text in wrong):
            reason = (
                f"{entry['name']} has no option {' or '.join(map(repr, wrong))}, so nothing is counted for it. Record "
                f"a choice {wants}."
            )
        elif asked:
            reason = (
                f"{entry['name']} has you choose one of its benefits, but which one isn't recorded, so none is "
                f"counted. Record it at level 1 as a choice {wants}."
            )
        else:
            continue
        found.append({"code": "entry_choice", "path": path, "message": reason})
        reports.append({"source": entry["name"], "pick": entry["slug"], "level": 1, "options": named, "reason": reason})
    return found, reports


def _given(resolved: Resolved) -> set[str]:
    """Ids of what the rule elements give once a choice is settled."""
    return {
        rule["uuid"].rpartition(".")[2] for rule in resolved.rules
        if rule.get("key") == "GrantItem" and str(rule.get("uuid")).startswith("Compendium.")
        and all(isinstance(p, str) and p in resolved.atoms for p in rule.get("predicate") or [])
    }


# -------------------------------------------------- feats of the player's choice


class Offered(NamedTuple):
    """What a feat of the player's choice can be."""

    #: The filter of the ChoiceSet, in Foundry's notation. Two operands are this
    #: project's own: `item:prerequisite:athletics`, for a feat that asks for that
    #: skill, and `self:half-level`.
    conditions: tuple[Any, ...] = ()
    #: Ids or slugs of the feats, where they are listed one by one. With
    #: `conditions` as well, one that meets those will do too.
    listed: tuple[str, ...] = ()
    #: The level at which an entry gives it, if later than the entry itself.
    level: int = 1
    #: The feat it takes the place of, for a character who has that anyway.
    instead_of: str | None = None
    #: The predicate of the rule element that gives it.
    predicate: Any = None
    #: What it is, in words, where the conditions are wider than that.
    kind: str | None = None


_SKILL_FEAT = "item:trait:skill"
_HALF_LEVEL = {"lte": ["item:level", "self:half-level"]}


def _for_skill(*skills: str) -> dict[str, Any]:
    return {"or": [f"item:prerequisite:{skill}" for skill in skills]}


#: Feats of the player's choice that only the text of an entry gives, by its slug.
#: tests/test_feat_picks.py reads every such text in the database, and fails on
#: one that is neither here nor in the rules data nor known to give none.
FROM_TEXT: dict[str, tuple[Offered, ...]] = {
    # "You gain the Multilingual skill feat or the Assurance skill feat for
    # Society": the item's own list has both.
    "hermean-heritor": (Offered(listed=("multilingual", "assurance")),),
    # "one Athletics skill feat of your choice"
    "kaiju-stalker": (Offered((_SKILL_FEAT, "item:level:1", _for_skill("athletics"))),),
    # "You gain a 1st-level feat that lists that order as a prerequisite"
    "order-explorer": (Offered(("item:level:1", "item:trait:druid", "item:prerequisite:order")),),
    # "gain one 1st-level Performance skill feat"
    "natural-performer": (Offered((_SKILL_FEAT, "item:level:1", _for_skill("performance"))),),
    # "two Performance skill feats of 7th level or lower"
    "adept-storyteller": (
        Offered((_SKILL_FEAT, {"lte": ["item:level", 7]}, _for_skill("performance"))),
    ) * 2,
    # "You gain a skill feat associated with each of the skills you chose."
    "magical-knowledge": (
        Offered((_SKILL_FEAT, {"lte": ["item:level", "self:level"]},
                 _for_skill("arcana", "nature", "occultism", "religion"))),
    ) * 2,
    # "you gain a skill feat of your choice for that skill"
    "mortal-possibility": (Offered((_SKILL_FEAT,)),),
    # "you're trained in the skills and gain the skill feat associated with that background"
    "free-heart": (Offered((_SKILL_FEAT, {"lte": ["item:level", "self:level"]})),),
    # "You gain an impulse feat for that element. For the purpose of meeting its
    # prerequisites, your kineticist level is equal to half your level."
    "add-element": (Offered(("item:trait:impulse", _HALF_LEVEL)),),
    # "any one common 1st-level skill feat with a prerequisite of trained in Athletics"
    "pitborn": (Offered((_SKILL_FEAT, "item:level:1", _for_skill("athletics"))),),
    # "...either the Group Impression or the Group Coercion skill feat. If you
    # already have both of these skill feats, you gain another 1st-level skill feat"
    "captain-dedication": (Offered(
        (_SKILL_FEAT, "item:level:1", "feat:group-impression", "feat:group-coercion"),
        listed=("group-impression", "group-coercion"),
    ),),
    # "Gain a composite impulse feat [...] The feat's level must be lower than
    # the level at which you selected Elemental Overlap."
    "elemental-overlap": (
        Offered(("item:trait:impulse", "item:trait:composite", {"lt": ["item:level", "self:level"]})),
    ),
    # "You gain one evolution feat from the following list"
    "signature-synergy": (
        Offered(listed=("airborne-form", "burrowing-form", "ever-vigilant-senses", "hulking-size")),
    ),
    # "Choose one additional evolution feat of 6th level or lower. Your eidolon
    # gains that feat", at 7th level, and "of 16th level or lower" at 17th.
    "construct-eidolon": (
        Offered(("item:trait:evolution", {"lte": ["item:level", 6]}), level=7),
        Offered(("item:trait:evolution", {"lte": ["item:level", 16]}), level=17),
    ),
    # "If you would automatically gain that feat [...], you instead gain a
    # different 1st-level Crafting skill feat."
    "alchemical-scholar": (
        Offered((_SKILL_FEAT, "item:level:1", _for_skill("crafting")), instead_of="alchemical-crafting"),
    ),
    # "If you already have this feat, you gain another general feat of your choice."
    "battle-harbinger-dedication": (
        Offered(("item:trait:general", {"lte": ["item:level", "self:level"]}), instead_of="toughness"),
    ),
    # "If you already have that feat, you gain a different 1st-level skill feat"
    "engine-bay": (Offered((_SKILL_FEAT, "item:level:1"), instead_of="quick-repair"),),
    # "For each of these feats you already have, you can instead gain a different
    # feat from the following list: Canny Acumen, Fleet, and Toughness."
    "three-clear-breaths": tuple(
        Offered(listed=("canny-acumen", "fleet", "toughness"), instead_of=had)
        for had in ("breath-control", "diehard", "fast-recovery")
    ),
}

#: "You gain one ranger feat. For the purpose of meeting its prerequisites, your
#: ranger level is equal to half your character level" (Advanced Hunter's Trick).
_ADVANCED = re.compile(
    r"^\W*You gain (?:one|an?) ([a-z]+) feat\. For (?:the purposes? of )?(?:meeting its )?prerequisites, "
    r"your \1 level is (?:equal to )?half your (?:character )?level", re.IGNORECASE
)
#: The ChoiceSets with an `item:tag:` are of class features, but for this one.
_FEAT_TAGS = {"item:tag:spellcasting-multiclass-archetype"}


def _own_grant(rule: Mapping[str, Any]) -> re.Match[str] | None:
    return CHOSEN.fullmatch(str(rule.get("uuid"))) if rule.get("key") == "GrantItem" else None


def feats_offered(entry: Mapping[str, Any]) -> tuple[Offered, ...]:
    """Every feat of the player's choice that an entry gives: from its rule
    elements, or else from its text."""
    if entry["slug"] in FROM_TEXT:
        return FROM_TEXT[entry["slug"]]
    rules = entry["system"].get("rules") or []
    choice_sets = {flag(entry, rule): rule for rule in rules if rule.get("key") == "ChoiceSet"}
    found = []
    for rule in rules:
        chosen = _own_grant(rule)
        choices = (choice_sets.get(chosen[1]) or {}).get("choices") if chosen else None
        # What goes with a skill follows from that skill.
        if chosen and chosen[2]:
            continue
        predicate = [*(rule.get("predicate") or []), *(choice_sets[chosen[1]].get("predicate") or [])] if choices else None
        if isinstance(choices, dict) and choices.get("itemType", "feat") == "feat" and "filter" in choices:
            asked = choices["filter"]
            if all(c in _FEAT_TAGS for c in asked if isinstance(c, str) and c.startswith("item:tag:")):
                found.append(Offered(tuple(asked), predicate=predicate or None))
        elif isinstance(choices, list):
            ids = [str(o.get("value")) for o in choices if str(o.get("value")).startswith(_FEAT_UUID)]
            if ids:
                found.append(Offered(listed=tuple(i.rpartition(".")[2] for i in ids), predicate=predicate or None))
    if not found and entry.get("pack") == "feats" and (
        match := _ADVANCED.match(feat_skill_grants.clean(entry.get("description") or ""))
    ):
        found.append(Offered(("item:category:class", f"item:trait:{match[1].lower()}", _HALF_LEVEL)))
    return tuple(found)


# -------------------------------------------------------------- backgrounds


class SkillChoice(NamedTuple):
    """The skill a background leaves to the player."""

    #: The skills to choose from, by the option that stands for each (None for
    #: any), and the ids of the feats that come with only that one.
    options: dict[str, str] | None
    feats: dict[str, set[str]]
    #: The one that was taken, and what says so: a pick made for the background
    #: ("pick"), a feat that comes with it ("feat"), the only pick there is
    #: among the options ("level"), or a skill that the class trains, replaced
    #: by another ("class").
    skill: str | None = None
    told_by: str | None = None
    #: Those among which the record doesn't tell, though it has them all.
    unclear: tuple[str, ...] = ()


def entry(conn: sqlite3.Connection, pack: str, slug: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, pack, slug, name, description, raw_json FROM entries WHERE pack = ? AND slug = ?", (pack, slug)
    ).fetchone()
    return {**dict(row), "system": json.loads(row["raw_json"])["system"]} if row else None


def feats_with(entry: Mapping[str, Any], option: str) -> set[str]:
    """Ids of the feats that a background or heritage gives only with an option."""
    return _given(resolve(entry, [option])) - _given(resolve(entry, ()))


def gives_with_skill(conn: sqlite3.Connection, background: str, feat: str) -> bool:
    """Whether a background gives a feat for the skill chosen in it: Scholar's Assurance."""
    found = entry(conn, "backgrounds", background)
    return found is not None and any(
        CHOSEN.search(str(value)) for rule in found["system"].get("rules") or [] if rule.get("key") == "GrantItem"
        for key, value in (rule.get("preselectChoices") or {}).items() if key == feat
    )


def skill_choice(
    conn: sqlite3.Connection, background: str, trained: dict[str, Any], deity: str | None = None
) -> SkillChoice | None:
    """What a background's choice of a skill offers, or None if it has none.
    `trained` is its corrected `trained_skills`."""
    source = entry(conn, "backgrounds", background)
    if source is None or not background_skills.picks(conn, background, trained):
        return None
    rules = source["system"].get("rules") or []
    found: dict[str, str] = {}
    for rule in rules:
        values = options(rule)
        if values and all(_skill(value) for value in values):
            found |= {str(_skill(value)): str(_skill(value)) for value in values}
            break
        # An option that trains a skill of its own (Brevic Noble's lineages).
        roll = rule.get("rollOption")
        by_option = {
            path[1]: str(value) for value in values if roll for other in rules
            if other.get("key") == "ActiveEffectLike" and other.get("predicate") == [f"{roll}:{value}"]
            and (path := _SKILL_PATH.fullmatch(str(other.get("path"))))
        }
        if values and len(by_option) == len(values):
            found |= by_option
            break
    if not found:
        parsed = feat_skill_grants.parse(source["description"] or "")
        offered = next((g["options"] for g in parsed["grants"] if g["kind"] == "choice"), None)
        if background in BY_DEITY and deity:
            offered = background_skills.deity_skills(conn, deity)
        found = {skill: skill for skill in offered or ()}
    if not found:
        return SkillChoice(None, {})
    return SkillChoice(found, {skill: feats_with(source, option) for skill, option in found.items()})


def background_skill(
    conn: sqlite3.Connection, build: Mapping[str, Any], plan: list[dict[str, Any]], trained: dict[str, Any],
    by_class: Collection[str], picks: int,
) -> SkillChoice | None:
    """`skill_choice` for a character document, with the skill that was taken.
    `by_class` has the skills that the class trains, and `picks` how many more
    of the player's choice it does."""
    background = build.get("background") or ""
    choice = skill_choice(conn, background, trained, build.get("deity"))
    if choice is None or choice.options is None:
        return choice
    offered = choice.options
    choices = [c for entry in plan if entry.get("level") == 1 for c in entry.get("choices") or []]

    def picked(slot: str, *sources: str | None) -> list[str]:
        return [
            pick for c in choices if c.get("slot") == slot and c.get("grantedBy") in sources
            for pick in (c["pick"] if isinstance(c.get("pick"), list) else [c.get("pick")]) if isinstance(pick, str)
        ]

    named = picked("skillTraining", background)
    if found := [skill for skill in named if skill in offered]:
        return choice._replace(skill=found[0], told_by="pick")
    ids = {
        row["id"] for feat in picked("other", background, None)
        for row in conn.execute("SELECT id FROM entries WHERE pack = 'feats' AND slug = ?", (feat,))
    }
    if len(found := [skill for skill in offered if ids & choice.feats.get(skill, set())]) == 1:
        return choice._replace(skill=found[0], told_by="feat")
    free = picked("skillTraining", None)
    if found := [skill for skill in dict.fromkeys(free) if skill in offered]:
        if len(found) == 1:
            return choice._replace(skill=found[0], told_by="level")
        return choice._replace(unclear=tuple(found))
    if (named or len(free) > picks) and len(found := [skill for skill in offered if skill in by_class]) == 1:
        return choice._replace(skill=found[0], told_by="class")
    if len(offered) == 1:
        return choice._replace(skill=next(iter(offered)), told_by="only")
    return choice


def parameter(
    entry: Mapping[str, Any], feat_id: str, feat_slug: str, chosen: str | None = None
) -> str | None:
    """What a feat that a background or heritage gives was chosen for: the skill
    of a farmhand's Assurance. `chosen` is the skill or Lore taken in the entry,
    whose rule elements are resolved."""
    stated = PARAMETERS.get(entry["slug"], {})
    if feat_slug in stated:
        found = stated[feat_slug] or chosen
    else:
        # Only a lone one: "both swamp terrain and subterranean bodies of water".
        values = [
            value for rule in entry["system"].get("rules") or []
            if rule.get("key") == "GrantItem" and str(rule.get("uuid")).endswith(f".{feat_id}")
            for value in (rule.get("preselectChoices") or {}).values() if value and not CHOSEN.search(str(value))
        ]
        found = str(values[0]) if values else None
    return found.replace("-", " ").title() if found and found == found.lower() else found
