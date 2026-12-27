"""Weapon, armor and save ranks that hang on the character's other ranks.

Most of what raises a rank says which one it raises and to what. Some feats
don't: Armor Proficiency trains the first kind of armor the character isn't
trained in, "each time" the next, and Sentinel Dedication trains light and
medium armor or, for a character who has both, heavy armor. In the rules data
those are a choice whose options ask for ranks, and rule elements whose value is
a formula of ranks and level. `RankRules` settles the choices in the order the
character gained things, and works out the formulas from the ranks as they are.

Others leave to the player which rank to raise: a monk's three Paths to
Perfection, Canny Acumen, Perfection's Path. What was chosen is read from the
record. A choice that isn't in it, or that the rules don't allow, raises nothing
and is listed in `open`.

At one level, what the class and everything else gives comes before a feat that
asks for ranks, and several such feats keep the order of the record.

`proficiencyOverrides` don't count here. A file from before these feats were
worked out states in one of those the very rank the feat gives, and reading that
as a rank the character already had would raise the next one as well.

tests/test_rank_rules.py goes through every entry in the database, and fails on
a rank this can't work out. `weapon_ranks` has the ranks with some weapons only.
"""

from __future__ import annotations

import itertools
import json
import re
from typing import Any, Iterable, Iterator, Mapping, NamedTuple, Sequence

from . import entry_choices
from . import passive_traits
from . import statistic_bonuses

WEAPON_PROFICIENCY = "weapon-proficiency"
#: "If you are at least 11th level, you also become an expert in these weapons."
WEAPON_EXPERT_LEVEL = 11

SAVES = ("fortitude", "reflex", "will")
#: What a player can choose to raise.
_CHOSEN = (*SAVES, "perception")

_PATH = re.compile(r"system\.(?:proficiencies\.(?:attacks|defenses)\.|saves\.|(?=perception\.))([a-z]+)\.rank")
_RANK = re.compile(r"@actor\.system\.(?:proficiencies|saves)\.(?:(?:attacks|defenses)\.)?([a-z]+)\.rank")
_HAS_RANK = re.compile(r"(?:defense|save):([a-z]+):rank:(\d)")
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
    """An entry, and the option taken in the choice it asks for."""

    entry: dict[str, Any]
    choice: dict[str, Any] | None = None
    option: str = ""


class Taking(NamedTuple):
    """One time a feat was gained, and what the record says was chosen in it."""

    level: int
    texts: list[str]


class Pick(NamedTuple):
    """A choice of the player's that says which rank an entry raises, and that
    the record doesn't settle."""

    entry: dict[str, Any]
    level: int
    #: The ranks it could still raise.
    options: list[str]
    #: What is recorded for it, if that isn't one of those.
    recorded: list[str]

    def report(self) -> dict[str, Any]:
        return {
            "source": self.entry["name"], "pick": self.entry["slug"], "level": self.level,
            "options": self.options, "reason": self.reason(),
        }

    def reason(self) -> str:
        name, options = self.entry["name"], _either(self.options) or "nothing this character has"
        if self.recorded:
            return (
                f"{name} raises nothing: {' and '.join(map(repr, self.recorded))} is recorded as the choice made in "
                f"it, which can only be {options}. {self.how()}"
            )
        return (
            f"{name} raises a rank of your choice ({options}), but which one isn't recorded, so it raises nothing. "
            f"{self.how()}"
        )

    def how(self) -> str:
        """How to record it in a character document."""
        slug = self.entry["slug"]
        if self.entry["pack"] == "class-features":
            return (
                f"Record it at level {self.level} as a choice with the slot 'other', the pick {slug!r} and what was "
                f"chosen, such as {(self.options or SAVES)[0]!r}, as its `parameter`."
            )
        return (
            f"Put it in the `parameter` of the choice that picks {slug!r}, which has the slot 'other' if something "
            f"else gave the feat."
        )


def _either(options: Sequence[str]) -> str:
    names = [option.capitalize() for option in options]
    return " or ".join(filter(None, [", ".join(names[:-1]), *names[-1:]]))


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


def _flag(entry: dict[str, Any], choice: dict[str, Any]) -> str:
    """What stands for the option taken in the entry's other rule elements."""
    words = entry["slug"].split("-")
    flag = choice.get("flag") or words[0] + "".join(word.capitalize() for word in words[1:])
    return f"{{item|flags.system.rulesSelections.{flag}}}"


def choice_by_player(entry: dict[str, Any]) -> tuple[dict[str, Any], dict[str, tuple[str, Any]]] | None:
    """The choice an entry asks for of which rank to raise, where it is the
    player's, and {rank: (the option for it, its predicate)}."""
    if choice_by_rank(entry):
        return None
    for rule in entry["system"].get("rules") or []:
        if rule.get("key") != "ChoiceSet":
            continue
        offered = rule.get("choices")
        if isinstance(offered, dict) and offered.get("config") == "saves":
            asked = json.dumps(offered.get("predicate"))
            offered = [
                {"value": save, "predicate": json.loads(asked.replace("{choice|value}", save))} for save in SAVES
            ]
        if not isinstance(offered, list):
            continue
        always = {key for key, *_ in rank_rules(_Source(entry, rule))}
        options = {
            key: (str(option.get("value")), option.get("predicate")) for option in offered
            for key, *_ in rank_rules(_Source(entry, rule, str(option.get("value")))) if key not in always
        }
        if options:
            return rule, options
    return None


def rank_rules(source: _Source) -> Iterator[tuple[str, Any, Any]]:
    """(rank raised, predicate, value) of an entry's rule elements for them."""
    entry, choice, option = source
    chosen = _flag(entry, choice) if choice else ""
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


def _settle(
    predicate: Any, source: _Source, ranks: Mapping[str, int], level: int, made: Mapping[str, set[str | None]] = {}
) -> Any:
    """A predicate with what it asks of ranks, level, the source's own choice
    and those `made` in others replaced by None, which always holds, or its
    opposite. `made` has the options taken by the roll option that tells of
    them, and None among them for a choice that is still open."""
    def said(answer: bool) -> Any:
        return None if answer else {"not": None}

    if isinstance(predicate, list):
        return [_settle(part, source, ranks, level, made) for part in predicate]
    if isinstance(predicate, dict) and len(predicate) == 1:
        [(op, operand)] = predicate.items()
        if op == "nor":
            return {"not": {"or": _settle(operand, source, ranks, level, made)}}
        if op == "gte" and isinstance(operand[1], int):
            if operand[0] == "self:level":
                return said(level >= operand[1])
            if match := _COMPARES_RANK.fullmatch(str(operand[0])):
                return said(ranks.get(match[1], 0) >= operand[1] * 2)
            return predicate
        return {op: _settle(operand, source, ranks, level, made)}
    if not isinstance(predicate, str):
        return predicate
    if match := _HAS_RANK.fullmatch(predicate):
        return said(ranks.get(match[1], 0) == int(match[2]) * 2)
    asks = f"{source.choice['rollOption']}:" if source.choice and source.choice.get("rollOption") else None
    if asks and predicate.startswith(asks):
        return said(predicate == asks + source.option)
    for option, taken in made.items():
        if predicate.startswith(option) and (predicate[len(option):] in taken or None not in taken):
            return said(predicate[len(option):] in taken)
    return predicate


class RankRules:
    """What the entries in `held` (`passive_traits.recorded_entries`) make of a
    character's ranks. `rows` is the record's list of feats, which says when
    each was taken and how often, and `chosen` what was picked in an entry whose
    choice that list has no place for, by slug."""

    def __init__(
        self, held: Any, rows: Iterable[Sequence[Any]], chosen: Mapping[str, Iterable[str]] | None = None
    ):
        self.held = held
        self.chosen = dict(chosen or {})
        self.rows = [[*row, *[None] * (7 - len(row))] for row in rows if row and row[0]]
        self._by_name = {e["name"].lower(): e for e in held.held.values() if e["pack"] in ("feats", "class-features")}
        #: What was recorded for each advanced weapon that Weapon Proficiency gave.
        self.advanced: list[list[str]] = []
        self.sources: list[_Source] = []
        #: The player's choices that the record doesn't settle.
        self.open: list[Pick] = []
        self._made: dict[str, set[str | None]] = {}
        #: The ranks `apply` was given.
        self._before: dict[str, int] = {}
        self._in_order()

    def _in_order(self) -> None:
        """Fills in `sources`, settling each choice by the ranks at that point."""
        asking: list[tuple[Taking, dict[str, Any], dict[str, Any] | None]] = []
        plain: list[tuple[int, _Source]] = []
        for entry in self.held.held.values():
            choice = choice_by_rank(entry)
            if choice or entry["slug"] == WEAPON_PROFICIENCY or choice_by_player(entry):
                asking += [(taking, entry, choice) for taking in self.takings(entry)]
            else:
                plain.append((self._level_of(entry), _Source(entry)))
        gained: list[_Source] = []
        for taking, entry, choice in sorted(asking, key=lambda a: (a[0].level, a[1]["pack"] == "feats")):
            ranks = self._ranks_at(taking.level, [s for level, s in plain if level <= taking.level] + gained)
            if entry["slug"] != WEAPON_PROFICIENCY and not choice:
                gained.append(self._pick(taking, entry, ranks))
            elif choice:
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

    def _pick(self, taking: Taking, entry: dict[str, Any], ranks: dict[str, int]) -> _Source:
        """The entry with the option the player took in it, or without if the
        record has none that it can be."""
        choice, options = choice_by_player(entry) or ({}, {})
        named = [text for text in map(passive_traits._slug, taking.texts) if text in options][:1]
        named = named or sorted(set(map(passive_traits._slug, self.chosen.get(entry["slug"], ()))))
        possible = [
            key for key, (option, predicate) in options.items()
            if self.held.holds(_settle(predicate, _Source(entry), ranks, taking.level, self._made)) is not False
        ]
        settled = len(named) == 1 and named[0] in possible
        option = options[named[0]][0] if settled else None
        # "Choose a different saving throw than the one you chose for your path
        # to perfection": what later choices ask of this one.
        flag = _flag(entry, choice)
        for rule in entry["system"].get("rules") or []:
            if rule.get("key") == "RollOption" and str(rule.get("option")).endswith(flag):
                self._made.setdefault(rule["option"].removesuffix(flag), set()).add(option)
        if option is None:
            self.open.append(Pick(entry, taking.level, possible, named))
            return _Source(entry)
        return _Source(entry, choice, option)

    def _ways(self) -> Iterator[tuple[dict[str, str], RankRules]]:
        """Each way to make the open choices that the rules allow."""
        entries = {pick.entry["slug"]: pick.entry for pick in self.open}
        offered = [(choice_by_player(entry) or ({}, {}))[1] for entry in entries.values()]
        for made in itertools.product(*offered):
            way = dict(zip(entries, made, strict=True))
            rules = RankRules(self.held, self.rows, self.chosen | {slug: [key] for slug, key in way.items()})
            if not rules.open:
                yield way, rules

    def stated_otherwise(self, ranks: Mapping[str, int]) -> bool:
        """Whether a character with these ranks, which something besides what
        the record holds raised, has what the open choices give: one from before
        those could be recorded, or an export, which doesn't say what was chosen."""
        def fits(rules: RankRules) -> bool:
            reached = dict(self._before)
            raised = {line.rpartition(": ")[0] for line in rules.apply(reached)}
            return raised >= {pick.entry["name"] for pick in self.open} and all(
                ranks.get(key, 0) >= reached.get(key, 0) for key in _CHOSEN
            )

        reached = dict(self._before)
        self._apply(self.sources, reached, self.held.level)
        return bool(self.open) and any(ranks.get(key, 0) > reached.get(key, 0) for key in _CHOSEN) and any(
            fits(rules) for _, rules in self._ways()
        )

    def readings(self, ranks: Mapping[str, int], final: Mapping[str, int]) -> list[dict[str, str]]:
        """The ways to make the open choices, {slug: rank raised}, that take a
        character from `ranks` to exactly the saves and Perception in `final`."""
        found = []
        for way, rules in self._ways() if self.open else ():
            reached = dict(ranks)
            rules.apply(reached)
            if all(reached.get(key) == final.get(key) for key in _CHOSEN):
                found.append(way)
        return found

    def _ranks_at(self, level: int, sources: list[_Source]) -> dict[str, int]:
        ranks: dict[str, int] = {}
        for entry, *_ in sources:
            system = entry["system"]
            given = {key: (detail or {}).get("rank") for key, detail in (
                (system.get("subfeatures") or {}).get("proficiencies") or {}
            ).items()}
            if entry["pack"] == "classes":
                given |= {
                    **(system.get("attacks") or {}), **(system.get("defenses") or {}),
                    **(system.get("savingThrows") or {}), "perception": system.get("perception"),
                }
            for key, rank in given.items():
                if isinstance(rank, int):
                    ranks[key] = max(ranks.get(key, 0), rank * 2)
        for key in (
            "unarmored", "light", "medium", "heavy", "unarmed", "simple", "martial", "advanced", *_CHOSEN
        ):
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
                entry["slug"] in map(passive_traits._slug, texts) and entry_choices.feats_offered(named)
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
        self._before = dict(ranks)
        return self._apply(self.sources, ranks, self.held.level)

    def with_armor(self, slug: str, system: Mapping[str, Any], ranks: Mapping[str, int]) -> int:
        """The rank with one armor, which a feat can train by itself: "training
        in Hellknight Half Plate and Hellknight Plate" (Armiger's Protection)."""
        from . import weapon_ranks, worn_armor  # which themselves use this module

        rank = ranks.get(system.get("category") or "unarmored") or 0
        # `item:slug:` for what is made from one, too.
        atoms = {"item:type:armor", f"item:slug:{slug}", f"item:slug:{system.get('baseItem') or slug}"}
        for source in self.sources:
            for rule in source.entry["system"].get("rules") or []:
                if rule.get("key") != "MartialProficiency" or rule.get("kind") != "defense":
                    continue
                # "Your proficiency in your innovation armor (but no other heavy
                # armor)" (Heavy Construction).
                own = rule["definition"] == [f"item:id:{worn_armor.INNOVATION_ID}"] and not atoms.isdisjoint(
                    f"item:slug:{innovation}" for innovation in worn_armor.INNOVATIONS
                )
                if (own or weapon_ranks.matches(rule["definition"], atoms, frozenset())) and self.held.holds(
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
