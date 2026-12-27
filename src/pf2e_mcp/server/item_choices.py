"""What is chosen in an item: the skill an Essence Charm raises, picked when it
was made, or the one an Entertainer's Cincture raises, picked when it is
invested. A gear entry of a character document has it in `parameter`, like the
option chosen in a feat.

The options are read from the item's rule elements, where a choice is either a
`ChoiceSet` or a `RollOption` with suboptions, and whatever depends on it names
it as `{item|flags.system.rulesSelections.<flag>}`. `statistic_bonuses` applies
those that are a bonus to a skill. A deity's divine skill and a witch's patron
skill follow from the character and needn't be recorded.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable

from . import apex
from . import pf2e_math as m

SKILLS = tuple(sorted(m.KNOWN_SKILLS))
CHOSEN = re.compile(r"\{item\|flags\.system\.rulesSelections\.(\w+)\}")
PATRON_SKILL = "{actor|flags.system.witch.patronSkill}"
PATRON_SKILL_PATH = "flags.system.witch.patronSkill"

#: "You gain a +2 item bonus to that deity's Divine Skill", of "a deity chosen
#: when the helmet was crafted", by a champion of that deity (Helm of Zeal); "the
#: divine skill of the deity to whom the cassock is dedicated", made by "a cleric
#: who worships the deity" (Cassock of Devotion). It is taken to be the wearer's
#: own deity unless `parameter` says otherwise.
DIVINE_SKILL = frozenset({"helm-of-zeal", "helm-of-zeal-greater", "cassock-of-devotion"})

#: What else a bonus to the chosen skill takes, which no field records.
PROVIDED = {
    # "You can spend 1 hour performing a ceremony that costs 50 gp [...] If you
    # do, you gain a +1 item bonus to the associated skill."
    "orc-warmask": "if the ceremony that costs 50 gp was performed",
}


def recorded(item: dict[str, Any]) -> list[str]:
    """The options recorded in a row of gear."""
    value = item.get("parameter")
    return [str(v) for v in (value if isinstance(value, list) else [value]) if v]


def _camel(option: str) -> str:
    first, *rest = option.split("-")
    return first + "".join(word.capitalize() for word in rest)


def options(slug: str, system: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    """What can be chosen in an item, by the flag its rules know the choice by."""
    rules = system.get("rules") or []
    used = set(CHOSEN.findall(json.dumps(rules)))
    found: dict[str, tuple[str, ...]] = {}
    for rule in rules:
        if rule.get("key") == "ChoiceSet" and rule.get("flag"):
            choices = rule.get("choices")
            if isinstance(choices, list):
                found[rule["flag"]] = tuple(str(c["value"]) for c in choices if isinstance(c, dict) and "value" in c)
            elif choices == {"config": "skills"}:
                found[rule["flag"]] = SKILLS
        elif rule.get("key") == "RollOption" and rule.get("suboptions"):
            # A choice of its own only where another rule asks for it: "druid-crown-type"
            # is asked for as "druidCrownType".
            name = str(rule.get("option"))
            if flag := next((f for f in used if f == _camel(name)), None):
                found[flag] = tuple(str(o["value"]) for o in rule["suboptions"])
    if slug in DIVINE_SKILL:
        found.setdefault("skill", SKILLS)
    return found


def pick(allowed: Iterable[str], said: Iterable[str]) -> str | None:
    """The one of the options that a record names. Either may leave out the word
    "Lore"."""
    topics = {m.lore_topic(text) for text in said}
    return next((option for option in allowed if m.lore_topic(option) in topics), None)


def works_unheld(system: dict[str, Any]) -> bool:
    """Whether an item with a usage in hand gives its lasting benefits as long as
    it is invested. A bargained contract "has no physical substance" (AoN
    Rules.aspx?ID=1460), and a heroic artifact's are there "while the item is
    invested and carried or stowed" (Rules.aspx?ID=3419)."""
    return "contract" in ((system.get("traits") or {}).get("value") or []) or apex.is_heroic(system)


def how(allowed: tuple[str, ...]) -> str:
    """How to record what was chosen."""
    if allowed == SKILLS:
        return f"put it in the item's `parameter`, such as {allowed[0]!r}"
    return f"put it in the item's `parameter`: {', '.join(map(repr, allowed))}"
