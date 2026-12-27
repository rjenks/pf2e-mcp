"""Bulk carried against the encumbered and maximum limits (#29).

Rules: Player Core pg. 269-271, AoN Rules.aspx?ID=2154, 2155, 2157 and 2176.
Containers are quoted from their own entries.
"""

from __future__ import annotations

import html
import re

import pytest

from pf2e_mcp.server import build_tools, character_import, character_replay, sheet
from pf2e_mcp.server import character as ch


def _bulk(strength: int = 10, **gear) -> dict:
    return build_tools.calculate_derived_stats({
        "name": "Test", "class": "Fighter", "ancestry": "Human", "level": 5,
        "abilities": {"str": strength, "dex": 10, "con": 10, "int": 10, "wis": 10, "cha": 10},
        **gear,
    })["bulk"]


def _carried(**gear) -> tuple[int, int]:
    found = _bulk(**gear)
    return found["bulk"], found["light"]


def _native(minimal: dict, *carried: dict) -> dict:
    return {**minimal, "gear": {"carried": list(carried)}}


def _in(box: str, *rows: list, **more) -> dict:
    """`rows` inside one container, in Pathbuilder's shape."""
    return {
        "equipmentContainers": {"id-1": {"containerName": box, "bagOfHolding": False, "backpack": False}},
        "equipment": [[box, 1], *([*row, "id-1"] for row in rows)],
        **more,
    }


def test_limits_come_from_strength(conn):
    found = _bulk(strength=18)
    assert (found["bulk"], found["light"]) == (0, 0)
    assert (found["encumbered_above"], found["maximum"]) == (9, 14)
    assert not found["encumbered"] and not found["over_maximum"]


@pytest.mark.parametrize("torches, expected", [(9, (0, 9)), (11, (1, 1))])
def test_ten_light_items_are_one_bulk(conn, torches, expected):
    """The rule's own examples: 9 light items count as 0 Bulk, 11 as 1."""
    assert _carried(equipment=[["Torch", torches]]) == expected


def test_encumbered_only_above_the_limit_and_fractions_round_down(conn):
    at_limit = _bulk(weapons=[{"name": "Longsword", "qty": 5}], equipment=[["Torch", 9]])
    assert (at_limit["bulk"], at_limit["light"], at_limit["encumbered"]) == (5, 9, False)
    assert _bulk(weapons=[{"name": "Longsword", "qty": 6}])["encumbered"]
    heaviest = _bulk(weapons=[{"name": "Longsword", "qty": 10}])
    assert heaviest["encumbered"] and not heaviest["over_maximum"]
    assert _bulk(weapons=[{"name": "Longsword", "qty": 11}])["over_maximum"]


def test_armor_not_worn_is_a_bulk_more(conn):
    assert _carried(armor=[{"name": "Full Plate", "worn": True}]) == (4, 0)
    assert _carried(armor=[{"name": "Full Plate", "worn": False}]) == (5, 0)
    # "or 1 Bulk total for armor of light Bulk"
    assert _carried(armor=[{"name": "Explorer's Clothing", "worn": False}]) == (1, 0)
    # A shield is not armor, though Pathbuilder lists it there.
    assert _carried(armor=[{"name": "Steel Shield", "worn": False}]) == (1, 0)


def test_ammunition_weighs_by_the_bundle(conn):
    assert _carried(equipment=[["Arrows", 20]]) == (0, 2)


@pytest.mark.parametrize("coins, expected", [(999, 0), (1999, 1), (2000, 2)])
def test_a_thousand_coins_are_one_bulk(conn, coins, expected):
    found = _bulk(money={"gp": coins - 1, "cp": 1})
    assert (found["bulk"], found["light"], found["coins"]) == (expected, 0, expected)


def test_a_backpack_leaves_out_the_first_two_bulk(conn):
    """"A backpack holds up to 4 Bulk of items, and the first 2 Bulk of these
    items don't count against your Bulk limits." (Equipment.aspx?ID=2704)"""
    assert _carried(**_in("Backpack", ["Torch", 15])) == (0, 0)
    assert _carried(**_in("Backpack", ["Torch", 25])) == (0, 5)
    full = _bulk(**_in("Backpack", ["Torch", 50]))
    assert (full["bulk"], full["containers"]) == (
        3, [{"name": "Backpack", "bulk": 5, "light": 0, "capacity": 4, "over_capacity": True}]
    )


def test_two_backpacks_leave_out_two_bulk_between_them(conn):
    """"only 2 Bulk total isn't counted against your limit, much like if you
    used multiple backpacks" (Chair Storage, Equipment.aspx?ID=1360)"""
    boxes = {k: {"containerName": n} for k, n in (("a", "Backpack"), ("b", "Sturdy Satchel"))}
    rows = [["Backpack", 1], ["Sturdy Satchel", 1], ["Torch", 20, "a"], ["Torch", 20, "b"]]
    assert _carried(equipmentContainers=boxes, equipment=rows) == (2, 0)


def test_a_spacious_pouch_keeps_its_own_bulk(conn):
    assert _carried(**_in("Spacious Pouch (Type I)", ["Torch", 200])) == (1, 0)


def test_containers_inside_containers(conn, minimal):
    pouch, pack = {"item": "spacious-pouch-type-i"}, {"item": "backpack"}
    plate = {"item": "full-plate", "container": "backpack"}
    slugs = {r["slug"] for r in conn.execute("SELECT slug FROM entries WHERE name = 'Spacious Pouch (Type I)'")}
    pouch["item"] = slugs.pop()

    def total(*carried: dict) -> tuple[int, int]:
        found = build_tools.calculate_derived_stats(_native(minimal, *carried))["bulk"]
        return found["bulk"], found["light"]

    assert total(pack, plate) == (3, 0)
    assert total(pouch, {**pack, "container": pouch["item"]}, plate) == (1, 0)
    # Each inside the other can't be, and must not make either vanish.
    assert total({**pouch, "container": "backpack"}, {**pack, "container": pouch["item"]}, plate)[0] >= 1


def test_feats_and_items_raise_the_limits(conn):
    def limits(**build) -> tuple[int, int]:
        found = _bulk(**build)
        return found["encumbered_above"], found["maximum"]

    assert limits(feats=[["Hefty Hauler", None, "Skill Feat", 1]]) == (7, 12)
    # "for a total of 2 to your encumbered limit and 5 to your maximum limit"
    assert limits(feats=[["Embodied Dreadnought Subjectivity", None, "Ancestry Feat", 5]]) == (7, 15)
    # Only while raging, so not counted.
    assert limits(feats=[["Adrenaline Rush", None, "Class Feat", 1]]) == (5, 10)

    belt, armor = [["Lifting Belt", 1, "Invested"]], [{"name": "Leather Armor", "worn": True, "runes": ["Assisting"]}]
    assert limits(equipment=belt) == limits(armor=armor) == (6, 11)
    assert limits(equipment=belt, armor=armor) == (6, 11)
    assert limits(equipment=[["Lifting Belt", 1]]) == (5, 10)


def test_kits_and_unknown_items(conn):
    found = _bulk(equipment=[["Adventurer's Pack", 1], ["Grandmother's Teapot", 1]])
    assert (found["bulk"], found["light"], found["not_counted"]) == (1, 0, ["Grandmother's Teapot"])


# ------------------------------------------------- the `container` field


def test_container_reaches_the_replay_and_comes_back(conn, minimal):
    document = _native(minimal, {"item": "backpack"}, {"item": "torch", "quantity": 5, "container": "backpack"})
    build = character_replay.at_level(document, 1, conn)
    assert build["equipmentContainers"] == {
        "backpack": {"containerName": "Backpack", "bagOfHolding": False, "backpack": True}
    }
    assert build["equipment"] == [["Backpack", 1], ["Torch", 5, "backpack"]]
    assert character_import._gear_from_export(conn, build, [], {}) == document["gear"]


def test_a_container_nobody_carries_is_reported_and_ignored(conn, minimal):
    document = _native(minimal, {"item": "torch", "container": "backpack"})
    assert [i["path"] for i in ch.validate_document(document)["issues"] if i["code"] == "container_not_carried"] == [
        "/gear/carried/0/container"
    ]
    assert build_tools.calculate_derived_stats(document)["bulk"]["light"] == 1


def test_the_sheet_prints_the_total_and_where_things_are(conn, tmp_path):
    character = {
        "name": "Porter", "class": "Fighter", "ancestry": "Human", "level": 1,
        "abilities": {"str": 10, "dex": 10, "con": 10, "int": 10, "wis": 10, "cha": 10}, "feats": [],
        **_in("Backpack", ["Torch", 25], armor=[{"name": "Full Plate", "worn": True}],
              weapons=[{"name": "Greatsword", "qty": 1}]),
    }
    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(character, str(out))
    page = re.search(r'data-sec="inventory"(.*?)</section>', out.read_text(encoding="utf-8"), re.S).group(1)
    text = " ".join(html.unescape(re.sub("<[^>]+>", " ", page)).split())
    assert "In Backpack" in text and "id-1" not in text
    assert "Bulk carried 6 and 5 light · Encumbered above 5 · Maximum 10 · You are encumbered:" in text
