"""Resolving `ChoiceSet` rule elements into option lists.

A `ChoiceSet`'s options come from one of several places, and Foundry works
them out against a live actor. Most of that needs no actor: "a fighter class
feat of 2nd level or lower" (Basic Maneuver) is a question about feats, not
about who is choosing. So a predicate is evaluated as far as the item's own
facts go, and only what is left over -- a skill rank, a sanctification, the
character's level -- is kept, as that option's own `predicate`. That is the
same shape a hardcoded choice array already uses for its conditional options.

The semantics follow foundryvtt/pf2e's own code: `ChoiceSetRuleElement`
(src/module/rules/rule-element/choice-set/rule-element.ts), `Predicate`
(src/module/system/predication.ts) and each item class's `getRollOptions`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any


class Unsupported(Exception):
    """A statement about the item that isn't modelled here. The whole query is
    then recorded unresolved, never answered with a partial or wrong list."""


@dataclass
class ItemFacts:
    """What an item's own data says, in Foundry's roll-option notation."""

    options: set[str] = field(default_factory=set)
    numbers: dict[str, int] = field(default_factory=dict)
    # Which `item:<namespace>:...` families `options` lists completely, so an
    # absent one is a real "no" rather than something never looked at.
    namespaces: set[str] = field(default_factory=set)
    flags: set[str] = field(default_factory=set)


# FEATURE_CATEGORIES in src/module/item/feat/values.ts: a "feat" document of
# one of these categories identifies itself as `item:type:feature`.
_FEATURE_CATEGORIES = {"ancestryfeature", "calling", "classfeature", "curse", "deityboon", "pfsboon"}
_MAGICAL_TRAITS = {"magical", "arcane", "divine", "occult", "primal"}
# WeaponPF2e#hands; anything else counts as one hand there too.
_USAGE_HANDS = {"worngloves": "0", "held-in-one-plus-hands": "1+", "held-in-two-hands": "2"}
# `item:<word>` is normally the item's slug, except for these states.
_ITEM_FLAGS = {
    "magical", "melee", "ranged", "thrown", "thrown-melee", "oversized", "deity-favored",
    "equipped", "uninvested", "signature", "spell-slot", "area", "versatile",
}  # fmt: skip


def item_facts(item: dict[str, Any]) -> ItemFacts:
    system = item.get("system") or {}
    traits_block = system.get("traits") or {}
    traits = traits_block.get("value") or []
    item_type = item.get("type")
    category = system.get("category")
    is_feature = item_type == "feat" and category in _FEATURE_CATEGORIES
    slug = system.get("slug") or re.sub(r"[^a-z0-9]+", "-", item.get("name", "").lower()).strip("-")

    facts = ItemFacts(namespaces={"slug", "type", "tag", "trait", "rarity", "level"}, flags={"magical"})
    add = facts.options.add
    add(f"item:{slug}")
    add(f"item:slug:{slug}")
    add(f"item:type:{'feature' if is_feature else item_type}")
    facts.options.update(f"item:tag:{t}" for t in traits_block.get("otherTags") or [])
    facts.options.update(f"item:trait:{t}" for t in traits)
    if traits_block.get("rarity") and not is_feature:
        add(f"item:rarity:{traits_block['rarity']}")
    if item_type == "spell" or _MAGICAL_TRAITS & set(traits):
        add("item:magical")

    level = system.get("level")
    level = level.get("value") if isinstance(level, dict) else None
    if isinstance(level, int) and not (item_type == "feat" and level == 0):
        add(f"item:level:{level}")
        facts.numbers["item:level"] = level

    if item_type in ("feat", "deity", "weapon"):
        facts.namespaces.add("category")
        add(f"item:category:{category}")
    if item_type == "heritage":
        facts.namespaces.add("ancestry")
        facts.flags.add("versatile")
        ancestry = system.get("ancestry")
        add(f"item:ancestry:{ancestry['slug']}" if ancestry else "item:versatile")
    if item_type == "spell":
        facts.namespaces.add("rank")
        if isinstance(level, int):
            add(f"item:rank:{level}")
            facts.numbers["item:rank"] = level
    if item_type in ("weapon", "shield"):
        facts.namespaces.add("base")
        add(f"item:base:{system.get('baseItem')}")
    if item_type == "weapon":
        facts.namespaces |= {"group", "usage", "range-increment", "damage"}
        facts.flags |= {"melee", "ranged"}
        add(f"item:group:{system.get('group') or 'none'}")
        hands = _USAGE_HANDS.get((system.get("usage") or {}).get("value"), "1")
        if hands != "0":
            add(f"item:usage:hands:{hands}")
        add(f"item:damage:type:{(system.get('damage') or {}).get('damageType')}")
        weapon_range = system.get("range")
        add("item:ranged" if weapon_range else "item:melee")
        if weapon_range:
            add(f"item:range-increment:{weapon_range}")
            facts.numbers["item:range-increment"] = weapon_range
    return facts


def _test_atom(atom: str, facts: ItemFacts) -> bool | str:
    if not atom.startswith("item:"):
        return atom  # about the character, or the feat asking the question
    if "{" in atom:
        # e.g. item:trait:{actor|system.details.class.trait}: which items
        # match, not whether one does, turns on the character.
        raise Unsupported(atom)
    parts = atom.split(":")
    if len(parts) == 2:
        known = parts[1] not in _ITEM_FLAGS or parts[1] in facts.flags
    else:
        known = parts[1] in facts.namespaces
        # Sub-families of these two that `item_facts` doesn't list, and a tag
        # Foundry works out for ancestry feats rather than storing.
        known = known and (parts[1] not in ("damage", "usage") or parts[2] in ("type", "hands"))
        known = known and atom != "item:tag:universal"
    if not known:
        raise Unsupported(atom)
    return atom in facts.options


_COMPARE = {
    "lt": lambda a, b: a < b,
    "lte": lambda a, b: a <= b,
    "gt": lambda a, b: a > b,
    "gte": lambda a, b: a >= b,
}
# Puts the character first: "level at least 4", not "4 is at most the level".
_FLIPPED = {"lt": "gt", "lte": "gte", "gt": "lt", "gte": "lte"}


def _test_comparison(op: str, left: Any, right: Any, facts: ItemFacts) -> bool | dict[str, Any]:
    if op == "eq":
        if isinstance(right, str) and "{" not in f"{left}{right}":
            return left == right
        if str(left).startswith("item:"):
            return _test_atom(f"{left}:{right}", facts) is True
        return {op: [left, right]}
    values = []
    for operand in (left, right):
        if isinstance(operand, str) and operand.startswith("item:"):
            if operand.split(":")[1] not in facts.namespaces:
                raise Unsupported(operand)
            if operand not in facts.numbers:
                return False  # Foundry compares against NaN
            operand = facts.numbers[operand]
        elif isinstance(operand, str) and operand.isdigit():
            operand = int(operand)
        values.append(operand)
    left, right = values
    if isinstance(left, int) and not isinstance(right, int):
        op, left, right = _FLIPPED[op], right, left
    if (op, left, right) in (("gte", "self:level", 1), ("gt", "self:level", 0)):
        return True
    if isinstance(left, int) and isinstance(right, int):
        return _COMPARE[op](left, right)
    return {op: [left, right]}


def reduce_predicate(statement: Any, facts: ItemFacts) -> Any:
    """Evaluate a predicate against an item: True, False, or whatever part of
    it still depends on the character."""
    if isinstance(statement, str):
        return _test_atom(statement, facts)
    if isinstance(statement, list):
        statement = {"and": statement}
    if not isinstance(statement, dict) or len(statement) != 1:
        raise Unsupported(json.dumps(statement))
    [(op, body)] = statement.items()
    if op in _COMPARE or op == "eq":
        return _test_comparison(op, body[0], body[1], facts)
    if op == "not":
        inner = reduce_predicate(body, facts)
        return (not inner) if isinstance(inner, bool) else {"not": inner}
    if op not in ("and", "or", "nor"):
        raise Unsupported(op)

    parts = [reduce_predicate(s, facts) for s in body]
    decisive = op != "and"  # one True settles an or/nor, one False an and
    if decisive in [p for p in parts if isinstance(p, bool)]:
        return op == "or"
    rest = [p for p in parts if not isinstance(p, bool)]
    if not rest:
        return op != "or"
    if len(rest) == 1:
        return {"not": rest[0]} if op == "nor" else rest[0]
    return {op: rest}


def _option(label: str, value: str, predicate: list[Any], facts: ItemFacts) -> dict[str, Any] | None:
    rest = reduce_predicate(predicate, facts)
    if rest is False:
        return None
    option: dict[str, Any] = {"label": label, "value": value}
    if rest is not True:
        option["predicate"] = rest["and"] if isinstance(rest, dict) and "and" in rest else [rest]
    return option


def _query_options(
    query: dict[str, Any], items_by_type: dict[str, list[tuple[dict, ItemFacts]]]
) -> list[dict[str, Any]]:
    # Foundry falls back to feats when `itemType` is missing.
    candidates = items_by_type.get(query.get("itemType") or "feat", [])
    options = (_option(item["name"], item["_id"], query["filter"], facts) for item, facts in candidates)
    return sorted((o for o in options if o), key=lambda o: o["label"])


def _config_options(entries: dict[str, str], predicate: list[Any]) -> list[dict[str, Any]]:
    options = []
    for slug, label in entries.items():
        own = json.loads(json.dumps(predicate).replace("{choice|value}", slug))
        options.append(_option(label, slug, own, ItemFacts()))
    return [o for o in options if o]


def resolve(
    choices: Any,
    items_by_type: dict[str, list[tuple[dict, ItemFacts]]],
    config_lookups: dict[str, dict[str, str]],
    localization: dict[str, str],
    names: dict[str, str],
) -> tuple[str, list[Any]] | None:
    """(source, options) for a ChoiceSet's `choices`; see `item_choice_sets` in
    schema.sql for the sources. Empty options mean they can't be listed without
    the character. None when there is nothing to choose from at all."""
    if not choices:
        return None
    if isinstance(choices, list):
        return "array", [_labelled(c, localization, names) for c in choices]
    if isinstance(choices, str):
        choices = {"config": choices}
    if choices.get("ownedItems"):
        return "owned_items", []
    if choices.get("attacks") or choices.get("unarmedAttacks"):
        return "attacks", []
    if "config" in choices:
        path = choices["config"]
        if path in config_lookups:
            return "config_lookup", _config_options(config_lookups[path], choices.get("predicate") or [])
        return ("character_data" if path.startswith(("flags.", "system.")) else "unresolved"), []
    if isinstance(choices.get("filter"), list):
        try:
            return "tag_query", _query_options(choices, items_by_type)
        except Unsupported:
            return "character_query", []
    return "unresolved", []


def _labelled(choice: Any, localization: dict[str, str], names: dict[str, str]) -> Any:
    """Localize a hardcoded option's label. One that is only an item's UUID
    takes the item's name, as Foundry does."""
    if not isinstance(choice, dict):
        return choice
    label, value = choice.get("label"), choice.get("value")
    if isinstance(label, str):
        return {**choice, "label": localization.get(label, label)}
    if label is None and isinstance(value, str) and value.startswith("Compendium."):
        name = names.get(value.rsplit(".", 1)[-1])
        if name:
            return {"label": name, **choice}
    return choice
