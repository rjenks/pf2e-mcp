"""Which attribute boosts are legal together (#12).

Player Core p. 17: "When you gain multiple attribute boosts at the same time,
you must apply each one to a different modifier." That binds the boosts of one
source. Boosts from different sources may share an attribute, which is the only
way a 1st-level character reaches +4.
"""

from __future__ import annotations

import pytest

from pf2e_mcp.server import build_tools, character as documents

EVERY = {"str", "dex", "con", "int", "wis", "cha"}
DWARF = {"ancestryBoosts": ["Con", "Wis"], "ancestryFree": ["Str"], "ancestryFlaws": ["Cha"]}


def _character(ancestry="Dwarf", level=1, scores=None, **breakdown) -> dict:
    return {
        "name": "Test", "class": "Kineticist", "ancestry": ancestry, "background": "Field Medic",
        "level": level, "abilities": {**(scores or {}), "breakdown": breakdown},
    }


def _options(source, *args, variant_rules=None, **kwargs) -> dict:
    return build_tools.list_ability_boost_options(_character(*args, **kwargs), source, variant_rules)


def _tiers(source, *args, **kwargs) -> list[set[str]]:
    return [set(t["options"]) for t in _options(source, *args, **kwargs)["tiers"]]


def _warnings(*args, **kwargs) -> list[str]:
    return build_tools._validate_attribute_boosts(_character(*args, **kwargs))


# ------------------------------------------------------------- the options


def test_free_ancestry_boost_skips_the_fixed_ones_but_not_the_flaw(conn):
    """p. 17: a dwarf's free boost goes to "any other attribute" than
    Constitution and Wisdom, so Charisma, the flaw, is allowed."""
    assert _tiers("ancestry") == [{"con"}, {"wis"}, EVERY - {"con", "wis"}]


def test_recorded_boosts_are_spent_whatever_their_case(conn):
    assert _tiers("ancestry", ancestryBoosts=["Con", "Wis"]) == [EVERY - {"con", "wis"}]
    assert _tiers("ancestry", **DWARF) == []


@pytest.mark.parametrize("ancestry, tiers", [("Human", [EVERY, EVERY]), ("Tengu", [{"dex"}, EVERY - {"dex"}])])
def test_an_ancestry_with_two_boosts_is_not_offered_a_third(conn, ancestry, tiers):
    assert _tiers("ancestry", ancestry) == tiers


def test_two_free_boosts_are_offered_instead_of_the_listed_ones(conn):
    alternate = _options("ancestry")["alternate"]
    assert (set(alternate["options"]), alternate["remaining"]) == (EVERY, 2)
    alternate = _options("ancestry", ancestryFree=["Cha"])["alternate"]
    assert (set(alternate["options"]), alternate["remaining"]) == (EVERY - {"cha"}, 1)
    # Str and Dex can't both come from a dwarf's listed boosts.
    spent = _options("ancestry", ancestryFree=["Str", "Dex"])
    assert spent["tiers"] == [] and "alternate" not in spent


@pytest.mark.parametrize("field", ["backgroundBoosts", "backgroundAbilities"])
def test_background_boosts_go_to_different_attributes(conn, field):
    # Field Medic: Constitution or Wisdom, and one free.
    assert _tiers("background") == [{"con", "wis"}, EVERY]
    assert _tiers("background", **{field: ["Con"]}) == [EVERY - {"con"}]
    assert _tiers("background", **{field: ["Str"]}) == [{"con", "wis"}]


def test_other_sources_do_not_limit_a_boost(conn):
    options = _options("free", **DWARF, backgroundBoosts=["Con", "Str"], classBoosts=["Con"])
    assert set(options["options"]) == EVERY


def test_free_boosts_are_limited_by_their_own_set_only(conn):
    first = ["Str", "Dex", "Con", "Wis"]
    options = _options("free", mapLevelledBoosts={"1": first[:3]})
    assert (options["level"], options["remaining"], set(options["options"])) == (1, 1, {"int", "wis", "cha"})
    options = _options("free", level=5, mapLevelledBoosts={"1": first})
    assert (options["level"], options["remaining"], set(options["options"])) == (5, 4, EVERY)
    options = _options("free", level=7, lvl1=first, lvl5=first)
    assert (options["level"], options["remaining"], options["options"]) == (5, 0, [])


def test_a_gradual_set_spans_its_levels(conn):
    options = _options(
        "free", level=4, variant_rules=["gradualAbilityBoosts"],
        mapLevelledBoosts={"1": ["Str", "Dex", "Con", "Wis"], "2": ["Con"], "3": ["Str"]},
    )
    assert (options["level"], options["remaining"], set(options["options"])) == (2, 1, EVERY - {"con", "str"})


def test_options_read_a_native_document(conn, minimal):
    minimal["plan"] = [{"level": 1, "attributeBoosts": {"ancestry": {"boosts": ["con", "wis"]}}}]
    tiers = build_tools.list_ability_boost_options(minimal, "ancestry")["tiers"]
    assert [set(t["options"]) for t in tiers] == [EVERY - {"con", "wis"}]


# ----------------------------------------------------------- the validation


def test_every_source_on_one_attribute_is_legal(conn):
    scores = {"str": 14, "dex": 12, "con": 18, "int": 10, "wis": 14, "cha": 10}
    legal = {
        **DWARF, "backgroundBoosts": ["Con", "Str"], "classBoosts": ["Con"],
        "mapLevelledBoosts": {"1": ["Con", "Dex", "Wis", "Cha"]},
    }
    assert _warnings(scores=scores, **legal) == []


@pytest.mark.parametrize(
    "ancestry, breakdown, expected",
    [
        ("Dwarf", {**DWARF, "ancestryFree": ["con"]}, "Ancestry boosts repeat con"),
        ("Dwarf", {"backgroundBoosts": ["Con", "con"]}, "Background boosts repeat con"),
        ("Dwarf", {"classBoosts": ["Con", "Str"]}, "A class grants one attribute boost"),
        ("Dwarf", {**DWARF, "ancestryFlaws": ["Cha", "Cha"]}, "More than one flaw applied to cha"),
        ("Dwarf", {**DWARF, "ancestryFlaws": []}, "come with a flaw in cha"),
        ("Dwarf", {"ancestryFree": ["Str", "Dex", "Int"]}, "neither the ones Dwarf lists"),
        ("Human", {"ancestryFree": ["Str", "Dex", "Int"]}, "neither the ones Human lists"),
    ],
)
def test_illegal_creation_boosts_are_reported(conn, ancestry, breakdown, expected):
    found = _warnings(ancestry, scores={"str": 10}, **breakdown)
    assert any(expected in w for w in found), found


@pytest.mark.parametrize(
    "breakdown",
    [
        {"ancestryFree": ["Str", "Dex"]},  # the alternative: no listed boosts, no flaw
        {**DWARF, "ancestryFree": ["Cha"]},  # boosting the flawed attribute back up
        {**DWARF, "ancestryFlaws": ["Cha", "Int"]},  # a voluntary flaw as well
    ],
)
def test_legal_ancestry_choices_are_not_reported(conn, breakdown):
    recorded = build_tools._recorded_boosts(_character(**breakdown))
    assert build_tools._validate_creation_boosts(_character(**breakdown), recorded) == []


def test_plus_four_is_the_first_level_ceiling(conn):
    assert any("CON above +4" in w for w in _warnings(scores={"con": 20}))
    assert not any("above +4" in w for w in _warnings(level=10, scores={"con": 20}))


@pytest.mark.parametrize(
    "boosts, code",
    [
        ({"class": ["wis", "wis"]}, "class_boost_count"),
        ({"ancestry": {"boosts": ["con", "wis"], "flaw": ["cha", "cha"]}}, "repeated_flaw"),
    ],
)
def test_native_document_limits(minimal, boosts, code):
    minimal["plan"] = [{"level": 1, "attributeBoosts": boosts}]
    assert code in {i["code"] for i in documents.validate_document(minimal)["issues"]}
