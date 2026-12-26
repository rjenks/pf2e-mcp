"""What skill training a feat hands out, read from the feat's own text.

Nearly every archetype dedication trains a skill, and few of them say so in a
rule element: Foundry carries "You become trained in Stealth or Thievery plus
one skill of your choice" as prose (Rogue Dedication has a ChoiceSet for the
Stealth/Thievery half and nothing for the rest; Dandy Dedication has nothing at
all). The ingestion therefore has no skill rows for feats.

The phrasing is formulaic, so `parse` reads it. A grant is one of:

- `fixed`   -- "trained in Arcana". Always applies; `if_trained` says what
  happens when the character already was: `"expert"` ("you become an expert in
  it instead"), `"free"` ("you instead become trained in a skill of your
  choice"), or `None`, where the general rule gives another one of the same
  kind (Player Core pg. 225).
- `choice`  -- "your choice of Acrobatics or Athletics". Needs a pick from
  `options`; `if_trained` as above for when every option is already known.
- `free`    -- "a skill of your choice". Needs a pick from anything.

Lores are kept apart, in `lores`, with the `steps` by which they rise: the
Additional Lore feat's, where a feat gives that. Skills that hang off a
subclass the text does not name ("your deity's associated skill") are counted
in `unresolved` and otherwise left alone. `raises` has the skills and Lores a
feat names and makes expert or better ("You become an expert in Acrobatics. At
7th level, you become a master in Acrobatics").

A few feats are worded like no other; `WORDED_OTHERWISE` has those, and
`CHOSEN_RAISES` those that raise a skill of the player's choice.
tests/test_feat_skill_grants.py goes through every feat.
"""

from __future__ import annotations

import re
from typing import Any

SKILL_NAMES = (
    "acrobatics", "arcana", "athletics", "crafting", "deception", "diplomacy",
    "intimidation", "medicine", "nature", "occultism", "performance", "religion",
    "society", "stealth", "survival", "thievery",
)
_SKILL_RE = re.compile(r"\b(" + "|".join(SKILL_NAMES) + r")\b(?!\s+Lore)", re.IGNORECASE)

#: (character level, rank) pairs, ranks counted 1 trained to 4 legendary.
Steps = tuple[tuple[int, int], ...]

TRAINED: Steps = ((1, 1),)
#: "At 3rd, 7th, and 15th levels, you gain an additional skill increase you can
#: apply only to the chosen Lore subcategory" (Additional Lore).
ADDITIONAL_LORE: Steps = ((1, 1), (3, 2), (7, 3), (15, 4))


def _lore(options: list[str] | None = None, kind: str = "free", steps: Steps = TRAINED) -> dict[str, Any]:
    return {"kind": kind, "options": options, "if_trained": None, "steps": steps}


def _skill(options: list[str] | None = None, kind: str = "free", if_trained: str | None = None) -> dict[str, Any]:
    return {"kind": kind, "options": options, "if_trained": if_trained}


def _raise(name: str, steps: Steps, kind: str = "skill") -> dict[str, Any]:
    return {"kind": kind, "name": name, "steps": steps}


_GUNS = ["Engineering", "Explosive", "Firearm"]
_GUNS_STEPS: Steps = ((1, 1), (2, 2), (7, 3), (15, 4))

#: Feats whose text `parse` can't follow, by slug.
WORDED_OTHERWISE: dict[str, dict[str, Any]] = {
    # The feat itself: "Choose a Lore skill subcategory. You become trained in it."
    "additional-lore": {"lores": [_lore(steps=ADDITIONAL_LORE)]},
    # "Pick two of the following Lore skills", with steps of its own.
    "dongun-education": {"lores": [_lore(_GUNS, "choice", _GUNS_STEPS), _lore(_GUNS, "choice", _GUNS_STEPS)]},
    # "the two skills of your clan [...] the listed Lore for your clan", in a table
    "clan-lore": {"grants": [_skill(), _skill()], "lores": [_lore()]},
    # "the listed skill", also in a table
    "hold-mark": {"grants": [_skill(["diplomacy", "survival", "religion", "intimidation"], "choice")]},
    # "in the skill listed for your quah (or another skill of your choice [...])"
    "quah-bond": {"grants": [_skill(
        ["religion", "athletics", "nature", "diplomacy", "intimidation", "medicine", "acrobatics"], "choice", "free"
    )]},
    # "Choose a common background [...]; you're trained in the skills [...] associated with that background"
    "free-heart": {"grants": [_skill()], "lores": [_lore()]},
    # "You either become trained in Deception and gain [...], or you become
    # trained in Diplomacy and gain [...]"
    "molten-wit": {"grants": [_skill(["deception", "diplomacy"], "choice")]},
    # "You become trained in two skills you are not already trained in"
    "officers-education": {"grants": [_skill(), _skill()]},
    # "Choose two skills [...] you become trained in the other skill."
    "dual-studies": {"grants": [_skill()]},
    # "trained in one skill of your choice, or expert in a skill of your choice in which you were trained"
    "pathfinder-agent-dedication": {
        "grants": [_skill(if_trained="expert")],
        "lores": [{**_lore(["Pathfinder Society"], "fixed"), "if_trained": "expert"}],
    },
    # "You either become trained in Astronomy Lore or an expert in Occultism."
    "oatia-skysage-dedication": {"lores": [{**_lore(["Astronomy"], "choice"), "if_trained": "expert"}]},
    # "If you're already trained in Deception, you become an expert in your choice of Deception or Stealth."
    "rose-warden-dedication": {"grants": [_skill(["deception"], "fixed", "chosen")]},
    # Only with the unicorn's form: "You become trained in Medicine, or an expert if [...] already trained."
    "fey-ascension": {},
    # "You increase your proficiency rank in Acrobatics and Athletics from expert to master."
    "physical-training": {"raises": [_raise("acrobatics", ((1, 3),)), _raise("athletics", ((1, 3),))]},
    # The Lore for Espionage is permanent. The other, chosen "during your daily
    # preparations", is not: see `TEMPORARY`.
    "twilight-talon-dedication": {"lores": [_lore(["Espionage"], "fixed", ADDITIONAL_LORE)]},
    # "You increase your proficiency from trained to expert in Diplomacy and in one of the following"
    "pactbinder-dedication": {"raises": [_raise("diplomacy", ((1, 2),))]},
    # "You become master in Performance, and at 15th level your skill in Performance increases to Legendary."
    "operatic-adventurer": {
        "raises": [_raise("performance", ((1, 3), (15, 4))), _raise("Theater", ((1, 2),), "lore")],
    },
    # "At 14th level, you gain expert proficiency in Arcana. At 16th level, if you gain master [...]"
    "avenging-runelord-dedication": {
        "grants": [_skill(["arcana"], "fixed", "free")], "raises": [_raise("arcana", ((14, 2), (16, 3)))],
    },
}

#: How many rank increases above trained a feat leaves to the player, or gives
#: only under a condition, by slug. They are recorded in the plan as
#: `skillIncrease` choices with `grantedBy` the feat; nothing is applied
#: without that, but no count of increases may call them one too many.
CHOSEN_RAISES: dict[str, int] = {
    # "your choice of either Arcana or Crafting to expert", or to master
    "automaton-lore": 1,
    # "If you have legendary proficiency in Occultism, you gain expert proficiency in Bardic Lore"
    "bardic-lore": 1,
    "folktales-lore": 1,
    "gossip-lore": 1,
    "loremaster-dedication": 1,
    "wild-mimic-dedication": 1,
    # "If you already have Hunt Prey, you become an expert in Survival."
    "bounty-hunter-dedication": 1,
    "game-hunter-dedication": 1,
    # "At 7th level, you each become an expert in the chosen skills."
    "dual-studies": 1,
    "eldritch-researcher-dedication": 1,
    "fey-ascension": 1,
    "golden-league-xun-dedication": 2,
    # "Intimidation (or in another skill [...] if you were already an expert in Intimidation)"
    "hellknight-preferment": 1,
    "hellknight-signifer-preferment": 2,
    "magical-knowledge": 2,
    "mortal-possibility": 1,
    "officers-education": 1,
    # "If you're already an expert in Warfare Lore, you instead become an expert in another Lore skill"
    "officers-expertise": 1,
    "officers-mastery": 1,
    # "expert in Theater Lore or become master in Theater Lore if you were already expert"
    "operatic-adventurer": 1,
    "pactbinder-dedication": 1,
    "provocator-dedication": 2,
    "rose-warden-dedication": 1,
    "sixth-pillar-dedication": 1,
    "skill-mastery": 2,
}

#: The level from which one of those raises comes, if not when the feat is taken.
RAISED_AT = {"dual-studies": 7}

#: Feats that train or raise a skill until the next daily preparations or less.
#: "Since this proficiency is temporary, you can't use it as a prerequisite for
#: a skill increase or a permanent character option" (Ancestral Longevity).
#: That is not derived, though an export may include the skill.
TEMPORARY = frozenset({
    "ageless-spirit", "ancestral-longevity", "ancient-memories", "borrowed-ability", "consult-the-stars",
    "eclectic-obsession", "endless-memories", "expert-longevity", "flexible-studies", "haunting-memories",
    "memory-of-skill", "pact-of-eldritch-eyes", "quick-study", "twilight-talon-dedication",
})


def clean(description: str) -> str:
    """Feat description HTML as plain sentences."""
    text = re.sub(r"<[^>]+>", " ", description or "")
    # @UUID[...]{Label} / [[/act ...]]{Label} -> Label; bare ones vanish.
    text = re.sub(r"@\w+\[[^\]]*\]\{([^}]*)\}", r"\1", text)
    text = re.sub(r"\[\[[^\]]*\]\]\{([^}]*)\}", r"\1", text)
    text = re.sub(r"@\w+\[[^\]]*\]|\[\[[^\]]*\]\]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _skills_in(text: str) -> list[str]:
    seen: list[str] = []
    for match in _SKILL_RE.finditer(text):
        name = match.group(1).lower()
        if name not in seen:
            seen.append(name)
    return seen


# ------------------------------------------------------------- the grammar

_GRANT = re.compile(
    r"\b(?:become|are)(?: also)? trained in\b|\b[Yy]ou're(?: also)? trained in\b"
    r"|\bgain the trained proficiency(?: rank)? in\b|(?<=and )trained in\b"
)
_RAISE = re.compile(
    r"\b[Yy]ou (?:also )?(?:become|gain)(?: an?)? (expert|master|legendary)(?: proficiency)?(?: rank)? (?:in|of)\b"
)
_RANKS = {"expert": 2, "master": 3, "legendary": 4}
_AT_LEVEL = re.compile(r"\b[Aa]t (\d+)(?:st|nd|rd|th) level\b")
_ADDITIONAL = re.compile(r"\b(?:gain|and) (?:the )?Additional Lore\b(.*)")
#: Before the verb: a condition, a restatement of the grant as its own
#: fallback, or something that lasts a day.
_NOT_A_GRANT = re.compile(
    r"\b(?:already|instead|automatically|[Ii]f you|[Ii]f your|[Ii]f they|they|Requirements|[Aa]s long as|[Ww]hile"
    r"|[Ww]henever|[Ww]hen you make|daily preparations|temporarily|[Ee]very morning|terrain in which|don't need)\b|\b(?:[Ii]f|[Ww]hen|once|until|unless) $"
)
_TEMPORARY = re.compile(r"(?:proficiency|proficiencies|training) (?:is|are) temporary")
#: "(or another skill of your choice, if you were already trained in Society)"
_OR_ANOTHER = re.compile(r"\((?:or )?(?:in )?another skill\b[^)]*\)")
_PARENTHESES = re.compile(r"\([^()]*\)")
#: Where what is trained ends and something else about the feat begins.
_REST = re.compile(
    r",? and (?:you |also |your |then )*(?:gain|learn|can|choose|become|either cast|Impersonate|add|speak|use)\b.*"
    r"|, and (?:you|your)\b.*|,? and the Additional Lore\b.*|,? (?:or|and) (?:you )?(?:become )?(?:an )?expert\b.*|, if (?:you|they)\b.*"
    r"|,? such as\b.*|, usually\b.*|, a special\b.*|, each about\b.*|, which\b.*"
)
_AND = re.compile(r",? and (?:in )?|,? plus (?:in )?|,? as well as (?:in )?")
_FALLBACK = re.compile(r"\s*(?:[Ii]f you|[Ii]f they|for each of|for either of)\b")
#: What decides a skill that the text doesn't name.
_SUBCLASS_WORDS = re.compile(
    r"associated|bloodline|deity|order|patron|mystery|eidolon|apparition|\bway\b|\bstyle\b", re.IGNORECASE
)
_THAT = re.compile(r"\b(?:that|this|the chosen)(?: Lore)? skills?\b")
_CHOOSE = re.compile(r"\b(?:[Cc]hoose|[Pp]ick)\b([^.;]*)")
_LORE_NAME = re.compile(r"\b([A-Z][\w'’-]*(?: (?:of )?[A-Z][\w'’-]*)*) Lore\b")
_COUNT = {"two": 2, "three": 3, "four": 4}


def _count(text: str) -> int:
    return next((n for word, n in _COUNT.items() if re.search(rf"\b{word}\b", text)), 1)


def _if_trained(window: str) -> str | None:
    """What the text says happens when the granted skill was already known."""
    if re.search(r"\bor (?:you )?(?:become )?(?:an )?expert\b[^.;]*\balready trained\b", window):
        return "expert"
    match = re.search(
        r"already (?:trained|an expert)|(?:were|are) already|automatically|another source|trained in both", window
    )
    if not match:
        return None
    after = window[match.end():]
    # Whichever comes first: "If you are already an expert in both" can follow.
    answer = re.search(
        r"(skills? of your choice|another skill|different skill|additional skill)|\bexpert\b", after, re.IGNORECASE
    )
    return ("free" if answer[1] else "expert") if answer else None


def _read(part: str, before: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """The skills, Lores and unnamed skills in one part of a list."""
    if (that := _THAT.search(part)) and (chosen := _CHOOSE.findall(before)):
        # "Choose Deception or Diplomacy. You become trained in that skill"
        part = f"{chosen[-1]} Lore" if "Lore" in that[0] and "Lore" not in chosen[-1] else chosen[-1]
    skills = _skills_in(part)
    lores = list(dict.fromkeys(_LORE_NAME.findall(part)))
    if re.search(r"\bor\b", part):
        if len(skills) + len(lores) == 1 or skills and lores:
            # "Acrobatics or the skill associated with your style"
            return ([], [_lore()], 0) if lores and not skills else ([_skill()], [], 0)
        if skills:
            return [_skill(skills, "choice")], [], 0
        if lores:
            # "or for a specific coastal city", "or a Lore associated with your house"
            unnamed = re.search(r"\bor (?:for )?an? ", part)
            return [], [_lore() if unnamed else _lore(lores, "choice")], 0
    if skills or lores:
        return [_skill([s], "fixed") for s in skills], [_lore([n], "fixed") for n in lores], 0
    if re.search(r"\b[Ll]ore\b", part):
        return [], [_lore() for _ in range(_count(part))], 0
    if _SUBCLASS_WORDS.search(part):
        return [], [], 2 if re.search(r"\bskills\b", part) else 1
    if re.search(r"\bskills? of your choice\b", part):
        return [_skill() for _ in range(_count(part))], [], 0
    return [], [], 0


def parse(description: str, slug: str = "") -> dict[str, Any]:
    """Skill grants in a feat's description.

    Returns `{"grants": [...], "lores": [...], "raises": [...], "unresolved": n}`.
    All are empty for a feat that trains nothing.
    """
    result: dict[str, Any] = {"grants": [], "lores": [], "raises": [], "unresolved": 0}
    if slug in WORDED_OTHERWISE:
        return {**result, **WORDED_OTHERWISE[slug]}
    text = clean(description)
    if _TEMPORARY.search(text):
        return result
    # Only the fallback in a parenthesis matters. It moves to the end of the
    # sentence, where the others are.
    text = re.sub(rf"\s*{_OR_ANOTHER.pattern}([^.]*)", r"\1; if already trained, another skill", text)
    text = _PARENTHESES.sub("", text)
    clauses = [c for c in re.split(r"(?<=[.;])", text)]

    for i, clause in enumerate(clauses):
        before = "".join(clauses[max(i - 3, 0):i])
        found = []
        grants = list(_GRANT.finditer(clause))
        for n, match in enumerate(grants):
            if not _NOT_A_GRANT.search(clause[: match.start()]):
                end = grants[n + 1].start() if n + 1 < len(grants) else len(clause)
                found.append((clause[match.end():end], TRAINED))
        if (match := _ADDITIONAL.search(clause)) and not _NOT_A_GRANT.search(clause[: match.start()]):
            found.append((f"{match[1].replace('for both ', '')} Lore of yours", ADDITIONAL_LORE))
        # The fallback follows as a clause or sentence of its own, or two.
        window = clause
        for following in clauses[i + 1: i + 3]:
            if not _FALLBACK.match(following) and not following.strip().startswith("if"):
                break
            window += following
        fallback = _if_trained(window)
        for listed, steps in found:
            listed = _REST.sub("", listed.rstrip(".; "))
            if steps is ADDITIONAL_LORE:
                names = list(dict.fromkeys(_LORE_NAME.findall(listed)))
                unnamed = not names or re.search(r"\bor (?:for )?an? ", listed)
                kind = "free" if unnamed else "choice" if re.search(r"\bor\b", listed) else "fixed"
                lores = [_lore([name], "fixed") for name in names] if kind == "fixed" else [
                    _lore(None if unnamed else names, kind)
                ]
                skills, unresolved = [], 0
            else:
                skills, lores, unresolved = [], [], 0
                for part in _AND.split(listed):
                    more = _read(part, before)
                    skills += more[0]
                    lores += more[1]
                    unresolved += more[2]
            for grant in skills:
                grant["if_trained"] = None if grant["kind"] == "free" else fallback
            for lore in lores:
                lore["steps"] = steps
                if fallback == "expert":
                    lore["if_trained"] = "expert"
                elif fallback == "free" and not re.search(r"\bLore skill of your choice|another Lore", window):
                    lore["if_trained"] = "free"
            result["grants"] += skills
            result["lores"] += lores
            result["unresolved"] += unresolved
        _add_raises(result["raises"], clause)
    return result


def _add_raises(found: list[dict[str, Any]], clause: str) -> None:
    """Add what one clause makes expert or better by name. A choice of skills,
    or one with a condition, is `CHOSEN_RAISES`'."""
    matches = list(_RAISE.finditer(clause))
    for n, match in enumerate(matches):
        if _NOT_A_GRANT.search(clause[: match.start()]):
            continue
        listed = clause[match.end(): matches[n + 1].start() if n + 1 < len(matches) else len(clause)]
        listed = re.split(r",? and trained in\b|\s*; if already trained", _AT_LEVEL.split(listed)[0])[0]
        levels = _AT_LEVEL.findall(clause[: match.start()])
        step = (int(levels[-1]) if levels else 1, _RANKS[match[1]])
        for part in _AND.split(_REST.sub("", listed.rstrip(".; "))):
            if re.search(r"\b(?:or|choice)\b", part):
                continue
            for kind, name in (
                *(("skill", s) for s in _skills_in(part)), *(("lore", name) for name in _LORE_NAME.findall(part)),
            ):
                known = next((r for r in found if (r["kind"], r["name"]) == (kind, name)), None)
                if known:
                    known["steps"] = tuple(sorted({*known["steps"], step}))
                else:
                    found.append(_raise(name, (step,), kind))
