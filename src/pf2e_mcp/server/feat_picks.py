"""Feats that a background, heritage, class feature or other feat leaves to the
player: which are due, which of them are recorded, and whether those are ones
that can be chosen.

A versatile human's general feat, the 1st-level barbarian feat of a fury
instinct, the monk feat of Basic Kata. `entry_choices.feats_offered` says what an
entry gives, from its rule elements or its text; `find` holds that against the
record. In a character document such a feat is

- an `other` choice that picks the feat, with the giver as its `grantedBy`, or
- for a feat that gives another, the `parameter` of the choice that picks it:
  `natural-ambition` with `sudden-charge`.

One without a `grantedBy` counts too, if it is recorded at the level it was
gained and nothing else explains it. A pick is never dropped: one that the rules
don't allow is a finding, as is a feat that nothing is recorded for.

A finding is `{code, path, message}`, like those of `recorded_subclasses`: a note
of replay, and a warning of both validators.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping, NamedTuple, Sequence

from ..ingestion import choice_sets
from . import entry_choices, feat_skill_grants, passive_traits
from .entry_choices import Offered

Finding = dict[str, str]

#: More options than this are described, not listed.
_FEW = 6
#: An element's gate, of which a kineticist has one or two at 1st level and can
#: gain another at each threshold.
_GATE_TAG = "kineticist-kinetic-gate"
_THRESHOLDS = {
    "gates-threshold": 5, "second-gates-threshold": 9, "third-gates-threshold": 13, "fourth-gates-threshold": 17,
}
_ELEMENTS = ("air", "earth", "fire", "metal", "water", "wood")
_ORDINARY = {
    "classFeat": "class", "ancestryFeat": "ancestry", "generalFeat": "general", "skillFeat": "skill",
}
#: "...even if you do not meet its prerequisites" (Pirate Combat Training). Not
#: "even though you don't meet its level prerequisite" (Ancient Elf): the rest
#: still has to be met.
_WAIVES = re.compile(r"\beven (?:if|though) you (?:don't|do not) meet (?:its|the|their) prerequisites?")
#: What an `item:` condition says about the feat, for the description of an offer.
_NOT_NAMED = {"feat", "class"}


class Recorded(NamedTuple):
    """A feat on record that something may have given."""

    entry: dict[str, Any]
    level: int
    #: The `grantedBy` of the choice.
    giver: str | None = None
    path: str = "/plan"
    #: The slot it is recorded in, if it isn't one for feats that come unasked.
    slot: str | None = None


class Offer(NamedTuple):
    """One feat of the player's choice."""

    giver: dict[str, Any]
    level: int
    offered: Offered
    #: The slugs that `grantedBy` can name it by, the one to use first.
    slugs: tuple[str, ...]
    #: What the choice that took the giver has as its own choice.
    texts: tuple[str, ...] = ()
    path: str = "/plan"


class Open(NamedTuple):
    """An offer that nothing is recorded for."""

    offer: Offer
    kind: str
    options: list[dict[str, Any]] | None
    #: How many like it are open.
    count: int = 1

    def report(self) -> dict[str, Any]:
        return {
            "source": self.offer.giver["name"], "granted_by": self.offer.slugs[0], "level": self.offer.level,
            "count": self.count, "kind": self.kind, "options": [o["slug"] for o in self.options] if self.options else None,
            "reason": self.reason(),
        }

    def reason(self) -> str:
        offer = self.offer
        what = _either([o["name"] for o in self.options]) if self.options else self.kind
        how = (
            f"Record it at level {offer.level} as a choice with the slot 'other', the feat as its `pick` and "
            f"`grantedBy` {offer.slugs[0]!r}"
        )
        if offer.giver["pack"] == "feats":
            how += f", or as the `parameter` of the choice that picks {offer.giver['slug']!r}"
        more = (
            " If you forked the path there, record the new element's gate as a `subclass` choice of that level too."
            if offer.giver["slug"] in _THRESHOLDS else ""
        )
        what = what if self.options else f"{_a(what)} of your choice"
        if self.count > 1:
            return (
                f"{offer.giver['name']} gives {self.count} feats that aren't recorded, each {what}. "
                f"{how.replace('Record it', 'Record each')}.{more}"
            )
        # The other choices of a feat with several are in its `parameter` too.
        asked = [r for r in offer.giver["system"].get("rules") or [] if r.get("key") == "ChoiceSet"]
        if offer.texts and len(asked) < 2:
            named = " and ".join(map(repr, offer.texts))
            return (
                f"{offer.giver['name']} gives {what}, but {named}, which is recorded as its choice, is no feat in the "
                f"rules data. {how}.{more}"
            )
        return f"{offer.giver['name']} gives {what}, but which one isn't recorded. {how}.{more}"


class Found(NamedTuple):
    open: list[Open]
    findings: list[Finding]
    #: The feats recorded for the offers whose prerequisites have to be met, and
    #: the name of what gave each.
    picks: list[tuple[dict[str, Any], str]]
    #: What gave each of the recorded choices that count for an offer, by path.
    givers: dict[str, str]


def _either(names: Sequence[str]) -> str:
    return " or ".join(filter(None, [", ".join(names[:-1]), *names[-1:]]))


def _a(kind: str) -> str:
    return f"{'an' if re.match(r'[aeiouAEIOU]|(?:8|11|18)th', kind) else 'a'} {kind}"


def schedule(progression: Mapping[str, Any], variant_rules: Iterable[str]) -> dict[str, list[int]]:
    """The levels of a class's feat slots, by the kind of feat, from its row of
    `class_progression`. The ancestry ones move under Ancestry Paragon."""
    return {
        kind: json.loads(progression[f"{kind}_feat_levels"] or "[]") for kind in ("class", "ancestry", "general", "skill")
        if kind != "ancestry" or "ancestry-paragon" not in variant_rules
    }


def of_rows(held: passive_traits._Entries, rules: Any, character: Mapping[str, Any], level: int) -> list[Open]:
    """The feats of the player's choice that a Pathbuilder-shaped character has
    no row for, as far as that can be told: it doesn't say what gave one."""
    by_name = {e["name"].lower(): e for e in held.held.values() if e["pack"] == "feats"}
    recorded = []
    for name, *rest in (row for row in character.get("feats") or [] if row and row[0]):
        category, at = [*rest, None, None, None][1:3]
        entry = by_name.get(str(name).lower()) or by_name.get(
            (passive_traits.strip_trailing_parenthetical(str(name)) or "").lower()
        )
        if entry and not passive_traits._names_a_skill([name, *rest]):
            slot = None if "award" in str(category).lower() or "childChoice" in rest else str(category)
            recorded.append(Recorded(entry, at if isinstance(at, int) else 1, slot=slot))
    classes = [str(character.get(key) or "") for key in ("class", "dualClass") if character.get(key)]
    option_levels = {option["slug"]: at for name in classes for option, at in held.class_options(name, dict(character))}
    given = {held.held[id_]["slug"]: 1 for id_ in held.granted_by if id_ in held.held}
    return find(held, rules, recorded, level, option_levels, {}, given).open


def _finding(code: str, path: str, message: str) -> Finding:
    return {"code": code, "path": path, "message": message}


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


class _Filter:
    """Whether a feat can be what an offer gives, as far as the record tells."""

    def __init__(self, held: passive_traits._Entries, prerequisites: Mapping[str, str]):
        self.held = held
        self.prerequisites = prerequisites

    def fits(self, offer: Offer, feat: dict[str, Any], level: int) -> bool | None:
        offered = offer.offered
        if feat["id"] in offered.listed or feat["slug"] in offered.listed:
            return True
        if not offered.conditions:
            return False
        facts = choice_sets.item_facts({"type": "feat", "name": feat["name"], "system": feat["system"]})
        return self._all(offered.conditions, feat, facts, level)

    def _all(self, parts: Iterable[Any], *args: Any) -> bool | None:
        results = [self.holds(part, *args) for part in parts]
        return False if False in results else None if None in results else True

    def _any(self, parts: Iterable[Any], *args: Any) -> bool | None:
        results = [self.holds(part, *args) for part in parts]
        return True if True in results else None if None in results else False

    def holds(self, condition: Any, *args: Any) -> bool | None:
        feat, facts, level = args
        if isinstance(condition, dict):
            [(op, operand)] = condition.items()
            if op == "and":
                return self._all(operand, *args)
            if op == "or":
                return self._any(operand, *args)
            if op in ("not", "nor"):
                inner = self._any(operand, *args) if op == "nor" else self.holds(operand, *args)
                return None if inner is None else not inner
            if op in choice_sets._COMPARE:
                known = {
                    "self:level": level, "self:half-level": level // 2, "parent:granter:level": level,
                    "item:level": facts.numbers.get("item:level", 1),
                }
                left, right = (known.get(o, o) if isinstance(o, str) else o for o in operand)
                return choice_sets._COMPARE[op](left, right) if isinstance(left, int) and isinstance(right, int) else None
            return None
        if not isinstance(condition, str):
            return None
        if not condition.startswith("item:"):
            return self.held.holds(condition)
        if condition.startswith("item:prerequisite:"):
            word = condition.rpartition(":")[2]
            return bool(re.search(rf"\b{word}\b", self.prerequisites.get(feat["id"], ""), re.IGNORECASE))
        if "{" in condition:
            return self._of_character(condition, facts)
        if condition.count(":") == 1:
            # A feat by its slug. Upstream leaves out those that a subclass option
            # gives (Natural Ambition), which is for their prerequisites to say.
            return None if condition in facts.options else False
        try:
            return bool(choice_sets._test_atom(condition, facts))
        except choice_sets.Unsupported:
            return None

    def _of_character(self, condition: str, facts: choice_sets.ItemFacts) -> bool | None:
        """`item:trait:{actor|system.details.class.trait}` and the like."""
        def has(traits: Iterable[str]) -> bool:
            return any(f"item:trait:{trait}" in facts.options for trait in traits)

        if "details.class.trait" in condition:
            return has(e["slug"] for e in self.held.held.values() if e["pack"] == "classes")
        if "ancestry.adopted" in condition:
            chosen = [a.partition(":")[2] for a in self.held.atoms if a.startswith("adopted-ancestry:")]
            return has(chosen) if chosen else None
        if "details.ancestry" in condition or "details.heritage" in condition:
            return has(self.held.feat_ancestries())
        return None


def _kind(offered: Offered, level: int) -> str:
    """What an offer gives, in words: "1st-level general feat"."""
    if offered.kind:
        return offered.kind
    exactly, at_most = None, None
    words: list[str] = []
    skills: list[str] = []
    for condition in offered.conditions:
        if isinstance(condition, dict):
            for op, operand in condition.items():
                if op == "or" and all(str(o).startswith("item:prerequisite:") for o in operand):
                    skills = [str(o).rpartition(":")[2].capitalize() for o in operand]
                if op in ("lte", "lt", "gte") and "item:level" in operand:
                    limit = next(o for o in operand if o != "item:level")
                    limit = {"self:level": level, "self:half-level": level // 2}.get(limit, limit)
                    at_most = limit - (op == "lt") if isinstance(limit, int) else level
            continue
        _, family, value = [*str(condition).split(":", 2), "", ""][:3]
        if family == "level" and value.isdigit():
            exactly = int(value)
        elif "class.trait" in value or family == "category" and value == "class":
            words.append("class")
        elif "ancestry.adopted" in value:
            words += ["ancestry"]
        elif family in ("trait", "category") and "{" not in value:
            words.append("impulse" if value == "impulse" else value)
        elif family == "tag":
            words.append("multiclass dedication")
    words = list(dict.fromkeys(words))
    # "class" says nothing beside the class's own name.
    if len(words) > 1:
        words = [w for w in words if w not in _NOT_NAMED]
    words = [w for w in ("composite", *_ELEMENTS, "multiclass") if w in words] + [
        w for w in words if w not in ("composite", *_ELEMENTS, "multiclass")
    ]
    if "ancestry" in words and len(words) > 1:
        words = [w.capitalize() for w in words if w != "ancestry"] + ["ancestry"]
    if skills:
        words = [f"{_either(skills)} skill"]
    found = " ".join([*words, "feat"])
    if exactly == 1 or at_most == 1:
        return f"1st-level {found}"
    if exactly:
        return f"{_ordinal(exactly)}-level {found}"
    return f"{found} of {_ordinal(at_most)} level or lower" if at_most and at_most > 1 else found


def _gate_offers(
    held: passive_traits._Entries, level: int, option_levels: Mapping[str, int]
) -> list[Offer]:
    """A kineticist's impulse feats. "Choose one element to be your kinetic
    element, and select two 1st-level impulse feats that have that element's
    trait" or, with a dual gate, one of each; at each threshold one "of your
    level or lower", of the new element for a forked path (Rage of Elements)."""
    if not any(e["pack"] == "classes" and e["slug"] == "kineticist" for e in held.held.values()):
        return []
    gates = {
        e["slug"]: e for e in held.held.values()
        if e["pack"] == "class-features" and _GATE_TAG in passive_traits._tags(e)
    }
    by_level = {
        at: [g for g in gates if option_levels.get(g, 1) == at] for at in {option_levels.get(g, 1) for g in gates}
    }
    first = by_level.get(1, [])
    found = []

    def element(slug: str) -> str:
        return f"item:trait:{slug.removesuffix('-gate')}"

    for slug in first * 2 if len(first) == 1 else first[:2]:
        found.append(Offer(
            gates[slug], 1, Offered(("item:level:1", element(slug), "item:trait:impulse")), (slug, "kinetic-gate"),
        ))
    for entry in held.held.values():
        at = _THRESHOLDS.get(entry["slug"])
        if at is None or at > level:
            continue
        cap = {"lte": ["item:level", at]}
        if forked := by_level.get(at, []):
            conditions: tuple[Any, ...] = ("item:trait:impulse", element(forked[0]), {"not": "item:trait:composite"}, cap)
        else:
            mine = [element(g) for g in gates if option_levels.get(g, 1) < at]
            # "If none [...] you can instead select any kineticist class feat".
            conditions = ("item:trait:kineticist", cap, {"or": [{"not": "item:trait:impulse"}, *mine]})
            if not mine:
                conditions = conditions[:2]
        kind = f"{f'{element(forked[0])[11:]} ' if forked else ''}impulse feat of {_ordinal(at)} level or lower"
        found.append(Offer(entry, at, Offered(conditions, kind=kind), (entry["slug"], *forked)))
    return found


def _offers(
    held: passive_traits._Entries, rules: Any, level: int, option_levels: Mapping[str, int],
) -> list[Offer]:
    """Every feat of the player's choice due by `level`, in the order gained.
    `rules` (`rank_rules.RankRules`) knows when each feat was gained."""
    found = _gate_offers(held, level, option_levels)
    for entry in held.held.values():
        if entry["slug"] in _THRESHOLDS or _GATE_TAG in passive_traits._tags(entry):
            continue
        # An option that only a feat had the character choose gives no feat.
        if entry["id"] in held.options_from_feats or not (offered := entry_choices.feats_offered(entry)):
            continue
        if entry["pack"] == "class-features":
            takings = [(option_levels.get(entry["slug"], rules._level_of(entry)), ())]
        else:
            takings = [(t.level, tuple(t.texts)) for t in rules.takings(entry)]
        for at, texts in takings:
            for one in offered:
                due = max(at, one.level)
                if due <= level and _due(held, entry, one):
                    found.append(Offer(entry, due, one, (entry["slug"],), texts))
    return sorted(found, key=lambda o: o.level)


def _due(held: passive_traits._Entries, entry: dict[str, Any], offered: Offered) -> bool:
    """Whether the rule element that gives a feat applies. What the entry gives
    itself doesn't count: "If you already have the Qi Spells feat"."""
    if offered.predicate is None:
        return True
    own = {
        f"feat:{e['slug']}" for e in held.held.values()
        if e["pack"] == "feats" and held.granted_by.get(e["id"]) == entry["id"]
    }
    if own & {p for p in offered.predicate if isinstance(p, str)}:
        return False
    return held.holds(offered.predicate) is True


def find(
    held: passive_traits._Entries,
    rules: Any,
    recorded: Sequence[Recorded],
    level: int,
    option_levels: Mapping[str, int],
    schedule: Mapping[str, Sequence[int]],
    given: Mapping[str, int],
    paths: Mapping[str, str] = {},
) -> Found:
    """What the record says about each feat of the player's choice. `schedule`
    has the levels of the class's own feat slots, by the kind of feat, `given`
    how often something gives a feat by itself, by its slug, and `paths` where in
    the document an entry is recorded."""
    conn = held.conn
    offers = [
        o._replace(path=paths.get(o.giver["slug"], "/plan")) for o in _offers(held, rules, level, option_levels)
    ]
    texts = {passive_traits._slug(t) for offer in offers for t in offer.texts} - {""}
    by_text = {
        e["slug"]: e for e in held._load(
            f"+pack = 'feats' AND slug IN ({','.join('?' for _ in texts)})", sorted(texts), indexed=True
        )
    } if texts else {}
    checked = [*(r.entry["id"] for r in recorded), *(e["id"] for e in by_text.values())]
    prerequisites: dict[str, str] = {}
    for row in conn.execute(
        f"SELECT entry_id, raw_text FROM prerequisites WHERE entry_id IN ({','.join('?' for _ in checked)})", checked
    ):
        prerequisites[row["entry_id"]] = f"{prerequisites.get(row['entry_id'], '')} {row['raw_text']}"
    test = _Filter(held, prerequisites)
    found = Found([], [], [], {})

    unasked = [r for r in recorded if r.slot is None]
    # A slot more than the class has at a level was spent on a feat like these.
    extra: list[Recorded] = []
    for slot, kind in _ORDINARY.items():
        for at in {r.level for r in recorded if r.slot == slot}:
            taken = [r for r in recorded if r.slot == slot and r.level == at]
            if len(taken) > list(schedule.get(kind) or ()).count(at) and kind in schedule:
                extra += taken

    used: set[int] = set()

    def use(pick: Recorded, offer: Offer) -> None:
        used.add(id(pick))
        found.givers[pick.path] = pick.giver or offer.slugs[0]

    def check(offer: Offer, feat: dict[str, Any], at: int, path: str) -> None:
        if not _WAIVES.search(feat_skill_grants.clean(offer.giver.get("description") or "")):
            found.picks.append((feat, offer.giver["name"]))
        if test.fits(offer, feat, max(at, offer.level)) is False:
            kind = _kind(offer.offered, offer.level)
            if options := _options(held, offer):
                kind = _either([o["name"] for o in options])
            found.findings.append(_finding(
                "feat_pick", path,
                f"{feat['name']} is recorded as the feat that {offer.giver['name']} gives at level {offer.level}, but "
                f"that has to be {kind if options else _a(kind)}. It is kept as recorded.",
            ))

    waiting: list[Offer] = []
    said: dict[tuple[str, int], list[str]] = {}
    for offer in offers:
        key = (offer.giver["id"], offer.level)
        slugs = said.setdefault(key, [s for t in offer.texts if (s := passive_traits._slug(t)) in by_text])
        # Only one that can be meant: Order Explorer has the order there.
        named = next((s for s in slugs if test.fits(offer, by_text[s], offer.level)), None) or next(
            (s for s in slugs if offer.giver["pack"] == "feats"), None
        )
        if named:
            slugs.remove(named)
            check(offer, by_text[named], offer.level, offer.path)
            continue
        waiting.append(offer)

    # First what names its giver, the picks that fit before those that don't.
    for fitting in (True, False):
        for offer in list(waiting):
            pick = next((
                r for r in unasked if id(r) not in used and r.giver in offer.slugs and r.level >= offer.level
                and (not fitting or test.fits(offer, r.entry, r.level) is not False)
            ), None)
            if pick:
                use(pick, offer)
                waiting.remove(offer)
                check(offer, pick.entry, pick.level, pick.path)

    # Then what nothing else explains.
    spare = dict(given)
    for offer in list(waiting):
        for pick in [*(r for r in unasked if r.giver is None), *extra]:
            if id(pick) in used or pick.level != offer.level or pick.entry["id"] == offer.giver["id"]:
                continue
            if pick.slot is None and spare.get(pick.entry["slug"], 0) > 0:
                continue
            if test.fits(offer, pick.entry, pick.level):
                use(pick, offer)
                waiting.remove(offer)
                check(offer, pick.entry, pick.level, pick.path)
                break

    others = {r.entry["slug"] for r in recorded} | set(given)
    for offer in waiting:
        if offer.offered.instead_of and offer.offered.instead_of not in others:
            continue
        options = _options(held, offer)
        opened = Open(offer, _kind(offer.offered, offer.level), options)
        same = next((i for i, o in enumerate(found.open) if o.offer == offer), None)
        if same is None:
            found.open.append(opened)
        else:
            found.open[same] = opened._replace(count=found.open[same].count + 1)
    found.findings.extend(_finding("feat_pick_missing", o.offer.path, o.reason()) for o in found.open)

    givers = {slug: offer for offer in offers for slug in offer.slugs}
    for pick in unasked:
        if id(pick) in used or not pick.giver:
            continue
        if offer := givers.get(pick.giver):
            count = sum(pick.giver in o.slugs for o in offers)
            if given.get(pick.entry["slug"]):
                continue
            found.findings.append(_finding(
                "feat_pick", pick.path,
                f"{pick.entry['name']} at level {pick.level} has {pick.giver!r} as its `grantedBy`, but "
                + (
                    f"{offer.giver['name']} gives {'only one feat' if count == 1 else f'only {count} feats'} of your "
                    f"choice, and {'that is' if count == 1 else 'those are'} recorded already."
                    if pick.level >= offer.level else f"{offer.giver['name']} isn't gained before level {offer.level}."
                ) + " It is kept as recorded.",
            ))
        elif not any(e["slug"] == pick.giver for e in held.held.values()) and conn.execute(
            "SELECT 1 FROM entries WHERE slug = ? AND pack IN ('feats', 'heritages', 'backgrounds', 'class-features')",
            (pick.giver,),
        ).fetchone():
            found.findings.append(_finding(
                "feat_pick", pick.path,
                f"{pick.entry['name']} at level {pick.level} has {pick.giver!r} as its `grantedBy`, which this "
                f"character doesn't have. It is kept as recorded.",
            ))
    return found


def _options(held: passive_traits._Entries, offer: Offer) -> list[dict[str, Any]] | None:
    """The feats an offer gives a choice of, if they are few enough to list."""
    listed = offer.offered.listed
    if not listed and offer.giver["pack"] == "class-features":
        listed = _few_by_filter(held, offer)
    if not listed or len(listed) > _FEW:
        return None
    marks = ",".join("?" for _ in listed)
    rows = held._load(f"pack = 'feats' AND (id IN ({marks}) OR slug IN ({marks}))", [*listed, *listed])
    return sorted(rows, key=lambda e: e["name"]) or None


def _few_by_filter(held: passive_traits._Entries, offer: Offer) -> tuple[str, ...]:
    """The ids that `item_choice_sets` has for a filter, if few and all open to
    the character."""
    rows = held.conn.execute(
        "SELECT choices FROM item_choice_sets WHERE entry_id = ? AND source = 'tag_query'", (offer.giver["id"],)
    ).fetchall()
    found = [json.loads(row["choices"]) for row in rows]
    ids = [str(o.get("value")) for options in found for o in options if "predicate" not in o]
    return tuple(ids) if len(found) == 1 and len(ids) == len(found[0]) <= _FEW else ()
