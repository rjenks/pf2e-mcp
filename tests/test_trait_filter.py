"""Finding equipment, feats, spells and actions by trait (#42)."""

from __future__ import annotations

import pytest

from pf2e_mcp.server import build_tools, rules_tools, trait_filter

# Hyphenated traits that are one trait, not a trait and its value.
TWO_WORD_TRAITS = {
    "awakened-animal", "bottled-breath", "double-barrel", "free-hand", "harrow-court",
    "pervasive-magic", "ranged-trip", "true-name",
}

MONK = {
    "name": "Test",
    "class": "Monk",
    "level": 4,
    "abilities": {"str": 14, "dex": 18, "con": 14, "int": 10, "wis": 14, "cha": 10},
    "feats": [],
}


def _items(**filters) -> dict[str, dict]:
    return {i["name"]: i for i in build_tools.list_equipment(**filters)["items"]}


def test_weapons_with_the_grapple_trait(conn):
    found = _items(item_type="weapon", traits=["grapple"])
    assert "Fangwire" in found
    assert found["Fangwire"]["traits"] == ["agile", "backstabber", "deadly-d8", "finesse", "grapple", "kobold"]
    assert found["Fangwire"]["level"] == 0 and found["Fangwire"]["rarity"] == "uncommon"
    assert all(i["type"] == "weapon" and "grapple" in i["traits"] for i in found.values())


def test_every_trait_has_to_match_along_with_the_other_filters(conn):
    grapple = _items(item_type="weapon", traits=["grapple"])
    both = _items(item_type="weapon", traits=["grapple", "disarm"])
    assert both and set(both) == {n for n, i in grapple.items() if "disarm" in i["traits"]}
    cheap = _items(item_type="weapon", traits=["grapple"], max_price_gp=5)
    assert set(cheap) == {n for n, i in grapple.items() if i["price_gp"] <= 5}
    assert set(cheap) < set(grapple)
    assert set(_items(filter="fang", traits=["Grapple", "uncommon"])) == {"Fangwire"}


@pytest.mark.parametrize(
    "asked, stored",
    [
        ("deadly", "deadly-d8"),
        ("Deadly d8", "deadly-d8"),
        ("thrown", "thrown-10"),
        ("Thrown 10 ft.", "thrown-10"),
        ("Two-Hand d12", "two-hand-d12"),
        ("two-hand", "two-hand-d12"),
        ("Versatile P", "versatile-p"),
        ("versatile", "versatile-p"),
        ("additive", "additive1"),
        ("Additive 1", "additive1"),
        ("attached", "attached-to-shield"),
        ("Free-Hand", "free-hand"),
    ],
)
def test_a_trait_with_a_value_matches_as_printed_or_without_it(conn, asked, stored):
    _, slugs, note = trait_filter.build(conn, [asked])
    assert stored in slugs and not note


@pytest.mark.parametrize(
    "asked, stored",
    [("fatal", "fatal-aim-d10"), ("trip", "ranged-trip"), ("deadly-d8", "deadly-d10"), ("thrown-10", "thrown")],
)
def test_a_different_trait_or_value_does_not_match(conn, asked, stored):
    assert stored not in trait_filter.build(conn, [asked])[1]


def test_part_of_a_word_is_not_a_trait(conn):
    _, slugs, note = trait_filter.build(conn, ["grap"])
    assert not slugs and note


def test_every_hyphenated_trait_is_known_to_have_a_value_or_not(conn):
    slugs = {r[0] for r in conn.execute("SELECT DISTINCT t.value FROM entries e, json_each(e.traits) t")}
    assert {s for s in slugs if "-" in s and trait_filter.base(s) == s} <= TWO_WORD_TRAITS


def test_a_trait_nothing_has_is_reported(conn):
    result = build_tools.list_equipment(traits=["grappel", "agile"])
    assert result["items"] == []
    assert "'grappel'" in result["note"] and "grapple" in result["note"]
    assert "feats" in build_tools.list_equipment(traits=["stance"])["note"]
    assert "note" not in build_tools.list_equipment(traits=["grapple"])
    assert "note" not in build_tools.list_equipment(filter="Fangwire")

    feats = build_tools.list_available_feats(MONK, "class", traits=["stence"])
    assert feats["available"] == feats["unconfirmed"] == [] and "stance" in feats["note"]
    spells = build_tools.list_available_spells(MONK, "arcane", traits=["fyre"])
    assert spells["spells"] == [] and "fire" in spells["note"]
    (only,) = rules_tools.rules_search(traits=["stence"])
    assert "stance" in only["note"]


@pytest.mark.parametrize("category", ["class", "archetype"])
def test_available_feats_by_trait(conn, category):
    def browse(**filters):
        result = build_tools.list_available_feats(MONK, category, **filters)
        return {f["name"]: f["traits"] for b in ("available", "unconfirmed") for f in result[b]}

    trait = "stance" if category == "class" else "dedication"
    found = browse(traits=[trait])
    assert found and found == {n: t for n, t in browse().items() if trait in t}


def test_available_spells_by_trait(conn):
    wizard = {"class": "Wizard", "level": 5}
    every = build_tools.list_available_spells(wizard, "arcane")["spells"]
    found = build_tools.list_available_spells(wizard, "arcane", traits=["fire", "cantrip"])["spells"]
    assert found and found == [s for s in every if {"fire", "cantrip"} <= set(s["traits"])]


def test_search_by_trait_without_a_query(conn):
    found = rules_tools.rules_search(type="feat", category="class", traits=["stance"], limit=500)
    assert "Crane Stance" in {f["name"] for f in found}
    assert all(f["type"] == "feat" and f["category"] == "class" and "stance" in f["traits"] for f in found)
    assert [f["level"] for f in found] == sorted(f["level"] for f in found)

    actions = rules_tools.rules_search(type="action", traits=["flourish"], limit=100)
    assert actions and all("flourish" in a["traits"] for a in actions)


def test_search_says_when_the_limit_cut_a_trait_list_short(conn):
    whole = rules_tools.rules_search(type="feat", category="class", traits=["stance"], limit=500)
    *shown, last = rules_tools.rules_search(type="feat", category="class", traits=["stance"], limit=3)
    assert shown == whole[:3]
    assert last["note"].startswith(f"3 of {len(whole)} matches")


def test_text_and_traits_combine(conn):
    both = rules_tools.rules_search("grapple", type="weapon", traits=["grapple"], limit=50)
    text = rules_tools.rules_search("grapple", type="weapon", limit=500)
    assert both == [e for e in text if "grapple" in e["traits"]]
    assert all("note" not in e for e in rules_tools.rules_search("grapple", limit=1))


def test_search_within_levels(conn):
    def feats(**limits):
        return rules_tools.rules_search(type="feat", traits=["archetype"], limit=5000, **limits)

    every = feats()
    assert "note" not in every[-1]
    assert feats(min_level=16) == [f for f in every if f["level"] >= 16]
    assert feats(max_level=2) == [f for f in every if f["level"] <= 2]
    assert feats(min_level=4, max_level=4) == [f for f in every if f["level"] == 4] != []


def test_levels_combine_with_text_and_leave_out_entries_without_one(conn):
    everything = rules_tools.rules_search("fire", limit=5000)
    assert any(e["level"] is None for e in everything)
    for limits, keep in (({"min_level": 0}, lambda n: n >= 0), ({"max_level": 3}, lambda n: n <= 3)):
        found = rules_tools.rules_search("fire", limit=5000, **limits)
        assert found and found == [e for e in everything if e["level"] is not None and keep(e["level"])]
