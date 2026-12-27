"""Weapon, armor and save ranks that hang on the character's other ranks.

Most of what raises a rank says which one it raises and to what. Some feats
don't: Armor Proficiency trains the first kind of armor the character isn't
trained in, "each time" the next, and Sentinel Dedication trains light and
medium armor or, for a character who has both, heavy armor. In the rules data
those are a choice whose options ask for ranks, and rule elements whose value is
a formula of ranks and level. `RankRules` settles the choices in the order the
character gained things, and works out the formulas from the ranks as they are.

At one level, what the class and everything else gives comes before a feat that
asks for ranks, and several such feats keep the order of the record.

`proficiencyOverrides` don't count here. A file from before these feats were
worked out states in one of those the very rank the feat gives, and reading that
as a rank the character already had would raise the next one as well.

tests/test_rank_rules.py goes through every entry in the database, and fails on
a rank this can't work out. `weapon_ranks` has the ranks with some weapons only.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Iterator, Mapping, NamedTuple, Sequence

from . import passive_traits
from . import statistic_bonuses

WEAPON_PROFICIENCY = "weapon-proficiency"
#: "If you are at least 11th level, you also become an expert in these weapons."
WEAPON_EXPERT_LEVEL = 11

_PATH = re.compile(r"system\.(?:proficiencies\.(?:attacks|defenses)|saves)\.([a-z]+)\.rank")
_RANK = re.compile(r"@actor\.system\.(?:proficiencies|saves)\.(?:(?:attacks|defenses)\.)?([a-z]+)\.rank")
_HAS_RANK = re.compile(r"defense:([a-z]+):rank:(\d)")
_COMPARES_RANK = re.compile(r"defense:([a-z]+):rank")


def _expert_if(raised: str, asked: str, rank: int) -> dict[str, Any]:
    """The rule element for "expert in `raised` with that `rank` in `asked`"."""
    return {
        "key": "ActiveEffectLike", "mode": "upgrade", "path": f"system.proficiencies.{raised}.rank",
        "value": f"ternary(gte(@actor.system.proficiencies.{asked}.rank,{rank}),2,0)",
    }


#: Feats with no rule element, whose text says this.
FROM_TEXT: dict[str, list[dict[str, Any]]] = {
    # "Your proficiency rank for light, medium, and heavy armor increases to
    # expert for whichever of those you already had the trained proficiency rank in."
    "armored-exercise": [
        _expert_if(f"defenses.{kind}", f"defenses.{kind}", 1) for kind in ("light", "medium", "heavy")
    ],
    # "If your proficiency rank in spell attacks is at least expert, your
    # proficiency rank in unarmed attacks improves to expert."
    "sixth-pillar-dedication": [_expert_if("attacks.unarmed", "spellcasting", 2)],
}


class _Source(NamedTuple):
    """An entry, and the option its ranks settle in the choice it asks for."""

    entry: dict[str, Any]
    choice: dict[str, Any] | None = None
    option: str = ""


class Taking(NamedTuple):
    """One time a feat was gained, and what the record says was chosen in it."""

    level: int
    texts: list[str]


def _atoms(predicate: Any) -> Iterator[str]:
    if isinstance(predicate, str):
        yield predicate
    for part in predicate.values() if isinstance(predicate, dict) else predicate if isinstance(predicate, list) else ():
        yield from _atoms(part)


def choice_by_rank(entry: dict[str, Any]) -> dict[str, Any] | None:
    """The choice an entry asks for that isn't the player's: every option of it
    is there for characters with certain ranks only."""
    for rule in entry["system"].get("rules") or []:
        options = rule.get("choices")
        if rule.get("key") == "ChoiceSet" and isinstance(options, list) and options and all(
            option.get("predicate") and all(map(_HAS_RANK.fullmatch, _atoms(option["predicate"]))) for option in options
        ):
            return rule
    return None


def rank_rules(source: _Source) -> Iterator[tuple[str, Any, Any]]:
    """(rank raised, predicate, value) of an entry's rule elements for them."""
    entry, choice, option = source
    chosen = ""
    if choice:
        words = entry["slug"].split("-")
        flag = choice.get("flag") or words[0] + "".join(word.capitalize() for word in words[1:])
        chosen = f"{{item|flags.system.rulesSelections.{flag}}}"
    for rule in [*(entry["system"].get("rules") or []), *FROM_TEXT.get(entry["slug"], [])]:
        if rule.get("key") != "ActiveEffectLike" or rule.get("mode") != "upgrade":
            continue
        path = str(rule.get("path"))
        # Only the categories every character has: "weapon-base-club" isn't one.
        if match := _PATH.fullmatch(path.replace(chosen, option) if chosen else path):
            yield match[1], rule.get("predicate"), rule.get("value")


def value(formula: Any, ranks: Mapping[str, int], level: int) -> int | None:
    """A rule element's rank, on this project's scale: a number, another rank or
    a formula of ranks and level. None if it needs anything else."""
    known = {f"rank_{key}": rank // 2 for key, rank in ranks.items()}
    found = statistic_bonuses.amount(
        formula if isinstance(formula, int) else _RANK.sub(r"rank_\1", str(formula)), level, **known
    )
    return None if found is None else found * 2


def _settle(predicate: Any, source: _Source, ranks: Mapping[str, int], level: int) -> Any:
    """A predicate with what it asks of ranks, level and the source's own choice
    replaced by None, which always holds, or its opposite."""
    def said(answer: bool) -> Any:
        return None if answer else {"not": None}

    if isinstance(predicate, list):
        return [_settle(part, source, ranks, level) for part in predicate]
    if isinstance(predicate, dict) and len(predicate) == 1:
        [(op, operand)] = predicate.items()
        if op == "nor":
            return {"not": {"or": _settle(operand, source, ranks, level)}}
        if op == "gte" and isinstance(operand[1], int):
            if operand[0] == "self:level":
                return said(level >= operand[1])
            if match := _COMPARES_RANK.fullmatch(str(operand[0])):
                return said(ranks.get(match[1], 0) >= operand[1] * 2)
            return predicate
        return {op: _settle(operand, source, ranks, level)}
    if not isinstance(predicate, str):
        return predicate
    if match := _HAS_RANK.fullmatch(predicate):
        return said(ranks.get(match[1], 0) == int(match[2]) * 2)
    asks = f"{source.choice['rollOption']}:" if source.choice and source.choice.get("rollOption") else None
    if asks and predicate.startswith(asks):
        return said(predicate == asks + source.option)
    return predicate


class RankRules:
    """What the entries in `held` (`passive_traits.recorded_entries`) make of a
    character's ranks. `rows` is the record's list of feats, which says when
    each was taken and how often."""

    def __init__(self, held: Any, rows: Iterable[Sequence[Any]]):
        self.held = held
        self.rows = [[*row, *[None] * (7 - len(row))] for row in rows if row and row[0]]
        self._by_name = {e["name"].lower(): e for e in held.held.values() if e["pack"] in ("feats", "class-features")}
        #: What was recorded for each advanced weapon that Weapon Proficiency gave.
        self.advanced: list[list[str]] = []
        self.sources: list[_Source] = []
        self._in_order()

    def _in_order(self) -> None:
        """Fills in `sources`, settling each choice by the ranks at that point."""
        asking: list[tuple[Taking, dict[str, Any], dict[str, Any] | None]] = []
        plain: list[tuple[int, _Source]] = []
        for entry in self.held.held.values():
            choice = choice_by_rank(entry)
            if choice or entry["slug"] == WEAPON_PROFICIENCY:
                asking += [(taking, entry, choice) for taking in self.takings(entry)]
            else:
                plain.append((self._level_of(entry), _Source(entry)))
        gained: list[_Source] = []
        for taking, entry, choice in sorted(asking, key=lambda a: a[0].level):
            ranks = self._ranks_at(taking.level, [s for level, s in plain if level <= taking.level] + gained)
            if choice:
                gained += [
                    source for option in choice["choices"]
                    if self.held.holds(_settle(
                        option["predicate"], source := _Source(entry, choice, str(option["value"])), ranks, taking.level
                    ))
                ]
            elif ranks.get("martial"):
                # "If you were already trained in all martial weapons, you become
                # trained in one advanced weapon of your choice."
                self.advanced.append(taking.texts)
            else:
                gained.append(_Source(entry))
        self.sources = [source for _, source in plain] + gained

    def _ranks_at(self, level: int, sources: list[_Source]) -> dict[str, int]:
        ranks: dict[str, int] = {}
        for entry, *_ in sources:
            system = entry["system"]
            given = {key: (detail or {}).get("rank") for key, detail in (
                (system.get("subfeatures") or {}).get("proficiencies") or {}
            ).items()}
            if entry["pack"] == "classes":
                given |= {**(system.get("attacks") or {}), **(system.get("defenses") or {})}
            for key, rank in given.items():
                if isinstance(rank, int):
                    ranks[key] = max(ranks.get(key, 0), rank * 2)
        for key in ("unarmored", "light", "medium", "heavy", "unarmed", "simple", "martial", "advanced"):
            ranks.setdefault(key, 0)
        self._apply(sources, ranks, level)
        return ranks

    def takings(self, entry: dict[str, Any]) -> list[Taking]:
        """Each time the record says that a feat was gained: a row of its own, or
        the choice made in a feat that gives another."""
        found = []
        name = entry["name"].lower()
        parents = {row[6] for row in self.rows if row[5] == "childChoice"}
        for row in self.rows:
            text = str(row[0]).strip()
            base = text if text.lower() in self._by_name else passive_traits.strip_trailing_parenthetical(text) or text
            if passive_traits._names_a_skill(row) or not (named := self._by_name.get(base.lower())):
                continue
            texts = [t.strip() for t in f"{text[len(base):].strip(' ()')},{row[1] or ''}".split(",") if t.strip()]
            level = row[3] if isinstance(row[3], int) else 1
            if base.lower() == name:
                found.append(Taking(level, texts))
            elif (
                entry["slug"] in map(passive_traits._slug, texts) and passive_traits._chosen_grants(named, "feat")
                and not (row[5] == "parentChoice" and row[4] in parents)  # the feat given has its own row
            ):
                found.append(Taking(level, []))
        return found or [Taking(self._level_of(entry), [])]

    def _level_of(self, entry: dict[str, Any], seen: frozenset[str] = frozenset()) -> int:
        """The level at which an entry was gained, as far as the record says."""
        named = [row[3] for row in self.rows if isinstance(row[3], int) and entry["name"].lower() in (
            str(row[0]).strip().lower(), (passive_traits.strip_trailing_parenthetical(str(row[0])) or "").lower()
        )]
        if named and entry["pack"] == "feats":
            return min(named)
        own = (entry["system"].get("level") or {}).get("value") or 1 if entry["pack"] == "class-features" else 1
        giver = self.held.held.get(self.held.granted_by.get(entry["id"]))
        if giver is None or giver["id"] in seen:
            return own
        return max(own, self._level_of(giver, seen | {entry["id"]}))

    def _apply(self, sources: list[_Source], ranks: dict[str, int], level: int) -> list[str]:
        trace: list[str] = []
        rules = [(source, *rule) for source in sources for rule in rank_rules(source)]
        rules.sort(key=lambda rule: not isinstance(rule[3], int))
        raised = True
        while raised:  # a rank can follow from one that itself follows from another
            raised = False
            for source, key, predicate, formula in rules:
                rank = value(formula, ranks, level)
                if key not in ranks or rank is None or rank <= ranks[key]:
                    continue
                if self.held.holds(_settle(predicate, source, ranks, level)):
                    ranks[key], raised = rank, True
                    trace.append(f"{source.entry['name']}: {key}")
        return list(dict.fromkeys(trace))

    def apply(self, ranks: dict[str, int]) -> list[str]:
        """Raises `ranks`, of the categories in it, and returns what raised which.
        A rule whose condition the record doesn't settle is not applied."""
        return self._apply(self.sources, ranks, self.held.level)

    def with_armor(self, slug: str, system: Mapping[str, Any], ranks: Mapping[str, int]) -> int:
        """The rank with one armor, which a feat can train by itself: "training
        in Hellknight Half Plate and Hellknight Plate" (Armiger's Protection)."""
        from . import weapon_ranks  # which itself uses this module

        rank = ranks.get(system.get("category") or "unarmored") or 0
        # `item:slug:` for what is made from one, too.
        atoms = {"item:type:armor", f"item:slug:{slug}", f"item:slug:{system.get('baseItem') or slug}"}
        for source in self.sources:
            for rule in source.entry["system"].get("rules") or []:
                if rule.get("key") != "MartialProficiency" or rule.get("kind") != "defense":
                    continue
                if weapon_ranks.matches(rule["definition"], atoms, frozenset()) and self.held.holds(
                    _settle(rule.get("predicate"), source, ranks, self.held.level)
                ):
                    given = ranks.get(rule["sameAs"]) if rule.get("sameAs") else (
                        value(rule.get("value", 1), ranks, self.held.level)
                    )
                    rank = max(rank, given or 0)
        return rank

    def notes(self, ranks: Mapping[str, int], spell_rank: int) -> list[str]:
        """What a feat gives that has no place among the ranks."""
        sixth_pillar = any(source.entry["slug"] == "sixth-pillar-dedication" for source in self.sources)
        if sixth_pillar and ranks["unarmed"] >= 4 > spell_rank:
            return ["Sixth Pillar Dedication makes you an expert in spell attacks, but not in spell DCs. The two share "
                    "one rank here, so the spell attack modifiers are 2 lower than they should be."]
        return []
