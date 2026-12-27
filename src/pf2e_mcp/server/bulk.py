"""How much Bulk a character carries, against what they can (#29).

Item Bulk comes from the rules data, where 0.1 is a light item. The rules are
Player Core pg. 269-271, on Archives of Nethys: Bulk Limits (Rules.aspx?ID=2154),
Bulk Values (2155), Bulk of Coins (2157), Items of Different Sizes (2165) and
an armor's Bulk entry (2176).

Size makes no difference here: "Because the way that a creature treats Bulk and
the Bulk of gear sized for it scale the same way, Tiny or Large (or larger)
creatures can usually wear and carry about the same amount of gear as a Medium
creature" (2165).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterator

from . import passive_traits
from . import pf2e_math as m

if TYPE_CHECKING:
    from . import worn_armor
    from .sheet import _Library

# Light items to 1 Bulk. Everything below is counted in these.
_LIGHT = 10

# The kits' own "Bulk 1", missing from the rules data (Equipment.aspx?ID=2700, 847).
_KIT_BULK = {"adventurers-pack": 1, "cartographers-kit": 1}

# How much of a container's contents to leave out, where its text differs from
# the rules data: "The first 2 Bulk of items stowed in your chair don't count
# against your Bulk limit" (Equipment.aspx?ID=1360), while saddlebags leave
# theirs out of the mount's limit, not the character's (ID=2750).
_IGNORED = {"chair-storage": 2, "saddlebags": 0}

# Raised (encumbered, maximum) limits that the rules data gives only as text.
# Assisting (ID=1829) and the Lifting Belt (ID=3091) both say "6 + your Strength
# modifier", so having the two is no better than having one.
_LIMITS_FROM_TEXT = {"assisting": (1, 1), "the-forge": (2, 2)}
_SAME_LIMIT = {"assisting": "lifting-belt"}

_LIMIT_PATHS = {
    "inventory.bulk.encumberedAfterAddend": "encumbered",
    "inventory.bulk.maxAddend": "maximum",
}


def _rows(character: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Weapons, armor and equipment in one shape. Pathbuilder's equipment rows
    are `[name, quantity, container id, "Invested"]`, the last two optional."""
    for kind in ("weapons", "armor", "equipment"):
        for row in character.get(kind) or []:
            if isinstance(row, (list, tuple)) and row:
                flags = [str(x) for x in row[2:]]
                row = {
                    "name": str(row[0]),
                    "qty": row[1] if len(row) > 1 else 1,
                    "container": next((f for f in flags if f != "Invested"), None),
                    "invested": "Invested" in flags,
                }
            if isinstance(row, dict) and row.get("name"):
                yield row


def _light_units(entry: dict[str, Any], quantity: int, worn: bool, stowed: bool) -> int | None:
    """The Bulk of a stack of one item, in light items; None if the rules data
    doesn't say."""
    system = entry["system"]
    bulk = system.get("bulk") or {}
    value = _KIT_BULK.get(entry["slug"], bulk.get("value"))
    if value is None:
        return None
    if stowed or entry["slug"] == "saddlebags":
        # A backpack is light "if you're carrying or stowing the pack rather
        # than wearing it on your back" (Equipment.aspx?ID=2704).
        value = bulk.get("heldOrStowed", value)
    each = round(value * _LIGHT)
    if entry["type"] == "armor" and each:
        # "A suit of armor that's carried usually has 1 more Bulk than what's
        # listed here (or 1 Bulk total for armor of light Bulk)."
        carried = _LIGHT if each < _LIGHT else each + _LIGHT
        return each + carried * (quantity - 1) if worn and not stowed else carried * quantity
    # Ammunition is priced and weighed by the bundle. Magic ammunition, priced
    # singly, has the Bulk of the kind it is made as (GM Core pg. 255).
    bundle = (system.get("price") or {}).get("per") or 1
    if entry["type"] == "ammo" and bundle == 1 and not system.get("baseItem"):
        bundle = 10
    return each * (quantity // bundle)


def _limit_rules(rules: Any) -> dict[str, int]:
    """What some rule elements add to each limit."""
    added: dict[str, int] = {}
    for rule in rules:
        limit, value = _LIMIT_PATHS.get(rule.get("path")), rule.get("value")
        if limit and rule.get("mode") == "add" and isinstance(value, int):
            added[limit] = added.get(limit, 0) + value
    return added


def _limit_bonuses(
    character: dict[str, Any], lib: _Library, items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Every feat, heritage and active item that raises the limits for good.
    What lasts only as long as a rage, a spell or a mutagen is left out."""
    held = passive_traits._Entries(lib._conn, character)
    found = [
        (e["slug"], e["name"], _limit_rules(held.rules("ActiveEffectLike", e))) for e in held.held.values()
    ]
    for item in items:
        entry, system = item["entry"], item["entry"]["system"]
        if entry["type"] == "armor":
            active = bool(item.get("worn"))
        else:
            active = bool(item.get("invested")) or "invested" not in (system.get("traits") or {}).get("value", [])
        if not active or item["container"]:
            continue
        rules = [r for r in entry["rules"] or [] if not r.get("predicate")]
        found.append((entry["slug"], entry["name"], _limit_rules(rules)))
        worn_runes = item.get("runes") or [] if entry["type"] == "armor" else []
        for slug in (entry["slug"], *(m.rune_slug(r) for r in worn_runes)):
            if slug in _LIMITS_FROM_TEXT:
                text = lib.by_slug(slug, "equipment")
                limits = dict(zip(("encumbered", "maximum"), _LIMITS_FROM_TEXT[slug]))
                found.append((slug, text["name"] if text else slug, limits))
    sources = {slug: {"source": name, "encumbered": 0, "maximum": 0, **added} for slug, name, added in found if added}
    return [s for slug, s in sources.items() if _SAME_LIMIT.get(slug) not in sources]


def _split(units: int) -> dict[str, int]:
    return {"bulk": units // _LIGHT, "light": units % _LIGHT}


def carried(character: dict[str, Any], lib: _Library, worn: worn_armor.Worn | None = None) -> dict[str, Any]:
    """`calculate_derived_stats`'s `bulk`; see there for the fields. `worn` is
    the armor in use, whose Bulk can have been changed."""
    names = {
        str(key): (box or {}).get("containerName") for key, box in (character.get("equipmentContainers") or {}).items()
    }
    boxes = {key: entry for key, name in names.items() if (entry := lib.get(name, "item"))}
    quantities: dict[str, int] = {}
    items, not_counted = [], []
    for row in _rows(character):
        entry = lib.get(row["name"], "item")
        if entry is None:
            # Pathbuilder lists unarmed attacks among the weapons.
            if row.get("prof") != "unarmed":
                not_counted.append(row["name"])
            continue
        if worn and row is worn.row:
            entry = {**entry, "system": worn.system}
        inside = row.get("container")
        row = {
            **row, "entry": entry, "qty": int(row.get("qty") or 1),
            "container": inside if inside in boxes else None,
        }
        items.append(row)
        quantities[entry["slug"]] = quantities.get(entry["slug"], 0) + row["qty"]

    # What each container is in, so that one recorded as inside itself, however
    # indirectly, is counted as loose instead of never.
    parent = {
        key: item["container"] for item in items for key, box in boxes.items()
        if item["container"] and box["slug"] == item["entry"]["slug"]
    }
    for key in list(parent):
        seen, at = {key}, parent.get(key)
        while at and at not in seen:
            seen.add(at)
            at = parent.get(at)
        if at == key:
            del parent[key]

    loose = 0
    contents = dict.fromkeys(boxes, 0)
    for item in items:
        keys = [key for key, box in boxes.items() if box["slug"] == item["entry"]["slug"]]
        inside = parent.get(keys[0]) if keys else item["container"]
        units = _light_units(item["entry"], item["qty"], bool(item.get("worn")), bool(inside))
        if units is None:
            not_counted.append(item["entry"]["name"])
        elif inside:
            contents[inside] += units
        else:
            loose += units

    containers, shared = [], []

    def depth(key: str) -> int:
        return 1 + depth(parent[key]) if key in parent else 0

    for key in sorted(boxes, key=depth, reverse=True):
        entry, held = boxes[key], contents[key]
        bulk = entry["system"].get("bulk") or {}
        count = quantities.get(entry["slug"], 1)
        capacity = (bulk.get("capacity") or 0) * count
        ignored = min(held, _IGNORED.get(entry["slug"], bulk.get("ignored") or 0) * count * _LIGHT)
        if held:
            containers.append({
                "name": entry["name"], **_split(held), "capacity": capacity or None,
                "over_capacity": bool(capacity) and held // _LIGHT > capacity,
            })
        if "extradimensional" in (entry["system"].get("traits") or {}).get("value", []):
            held -= ignored
        elif key not in parent:
            shared.append(ignored)
        if key in parent:
            contents[parent[key]] += held
        else:
            loose += held
    # Backpacks leave out 2 Bulk between them: "only 2 Bulk total isn't counted
    # against your limit, much like if you used multiple backpacks or similar
    # items at the same time" (Chair Storage, Equipment.aspx?ID=1360).
    total = loose - min(sum(shared), 2 * _LIGHT)

    # "A thousand coins of any denomination [...] count as 1 Bulk", rounded down.
    purse = character.get("money") or {}
    coins = sum(int(purse.get(coin) or 0) for coin in ("pp", "gp", "sp", "cp")) // 1000
    total += coins * _LIGHT

    bonuses = _limit_bonuses(character, lib, items)
    strength = m.ability_mod(m.default_character_abilities(character)["str"])
    encumbered_above = 5 + strength + sum(b["encumbered"] for b in bonuses)
    maximum = 10 + strength + sum(b["maximum"] for b in bonuses)
    # "Ten light items count as 1 Bulk, and you round down fractions."
    whole = total // _LIGHT
    return {
        **_split(total),
        "encumbered_above": encumbered_above,
        "maximum": maximum,
        "encumbered": whole > encumbered_above,
        "over_maximum": whole > maximum,
        "coins": coins,
        "containers": containers,
        "limit_bonuses": bonuses,
        "not_counted": not_counted,
    }
