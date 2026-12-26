"""Gradual Attribute Boosts, end to end (#100).

Gamemastery Guide pg. 182 (AoN Rules.aspx?ID=1300): one boost at each of levels
2 to 5, 7 to 10, 12 to 15 and 17 to 20. Each of those is "a single set of
attribute boosts, so a character can't boost the same attribute score more than
once per set".
"""

from __future__ import annotations

import re

import pytest

from pf2e_mcp.server import (
    build_tools, character as documents, character_import, character_replay, pf2e_math as m, retraining, sheet,
    variants,
)

EVERY = ["str", "dex", "con", "int", "wis", "cha"]
#: One legal plan: level -> attribute.
PLAN = {
    2: "int", 3: "con", 4: "dex", 5: "wis", 7: "con", 8: "int", 9: "dex", 10: "wis",
    12: "int", 13: "con", 14: "dex", 15: "wis", 17: "con", 18: "int", 19: "str", 20: "wis",
}


def _document(level: int = 20, rules=("gradualAbilityBoosts",), **changed) -> dict:
    """A wizard who starts with Dex +1, Con +1, Int +3, Wis +1. `changed` replaces
    a level's boosts: `L5=["str"]`."""
    boosts = {at: [attribute] for at, attribute in PLAN.items()} | {int(k[1:]): v for k, v in changed.items()}
    plan = [{"level": n, "choices": []} for n in range(1, 21)]
    plan[0]["attributeBoosts"] = {
        "ancestry": {"free": ["int", "cha"]}, "background": ["wis", "str"], "class": ["int"],
        "free": ["int", "con", "dex", "cha"],
    }
    for at, chosen in boosts.items():
        if chosen:
            plan[at - 1]["attributeBoosts"] = {"free": chosen}
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": level},
        "build": {
            "ancestry": "human", "heritage": "versatile-human", "background": "acolyte", "class": "wizard",
            "variantRules": list(rules),
        },
        "plan": plan,
    }


def _modifiers(build: dict) -> dict[str, int]:
    return {a: m.ability_mod(build["abilities"][a]) for a in EVERY}


def _export(conn, document: dict) -> dict:
    return character_import.to_pathbuilder(document, None, conn)


def _boost_warnings(character, **kwargs) -> list[str]:
    report = build_tools.validate_build(character, **kwargs)
    return [
        w for w in report["errors"] + report["warnings"]
        if re.search(r"[Bb]oost", w) and "half-steps" not in w
    ]


def test_every_level_replays_its_own_boost(conn):
    document = _document()
    expected = {"str": 1, "dex": 1, "con": 1, "int": 3, "wis": 1, "cha": 2}
    half = set()
    for level in range(1, 21):
        if boosted := PLAN.get(level):
            # A boost at +4 or higher is half a step (Player Core pg. 17).
            if expected[boosted] < 4 or boosted in half:
                expected[boosted] += 1
                half.discard(boosted)
            else:
                half.add(boosted)
        assert _modifiers(character_replay.at_level(document, level, conn)) == expected, level


@pytest.mark.parametrize("changed, code, warning", [
    ({}, None, None),
    ({"L5": []}, None, None),  # not chosen yet
    ({"L7": ["wis"], "L10": ["con"]}, None, None),  # Wisdom in two sets running
    ({"L5": ["int"]}, "gradual_boost_repeat", "repeat int within the level-2-5 boost set"),
    ({"L20": ["con"]}, "gradual_boost_repeat", "repeat con within the level-17-20 boost set"),
    ({"L3": ["con", "str"]}, "gradual_boost_count", "Level-3 grants 1 attribute boost"),
    ({"L6": ["str"]}, "boosts_off_milestone", "recorded at level 6, but they come only at"),
])
def test_both_validators_hold_a_plan_to_the_sets(conn, changed, code, warning):
    document = _document(**changed)
    codes = {i["code"] for i in documents.validate_document(document, conn)["issues"] if "boost" in i["code"]}
    assert codes == ({code} if code else set())
    # And again from an export, which can't name the variant.
    for character in (document, _export(conn, document)):
        found = _boost_warnings(character)
        assert len(found) == bool(warning) and all(warning in w for w in found), found


def test_boosts_between_the_usual_levels_need_the_variant(conn):
    plain = _document(4, rules=())
    assert any("levels 2, 3, 4" in w and "gradual-ability-boosts" in w for w in _boost_warnings(plain))
    assert _boost_warnings(plain, variant_rules=["gradual-attribute-boosts"]) == []
    # The caller's list also decides for an export.
    assert any("levels 2, 3, 4" in w for w in _boost_warnings(_export(conn, plain), variant_rules=[]))


def test_the_usual_four_boosts_are_not_taken_for_the_variant(conn):
    four = {f"L{n}": [] for n in PLAN} | {"L5": ["int", "con", "dex", "wis"]}
    export = _export(conn, _document(5, rules=(), **four))
    assert variants.active(variants.activate(export["build"], None)) == frozenset()
    assert _boost_warnings(export) == []


@pytest.mark.parametrize("target, options", [
    (2, EVERY),
    (3, ["str", "dex", "con", "wis", "cha"]),
    (4, ["str", "dex", "wis", "cha"]),
    (5, ["str", "wis", "cha"]),
    (7, EVERY),  # a new set
])
def test_a_level_offers_one_boost_outside_its_sets_earlier_ones(conn, target, options):
    # Also for a character who hasn't reached the levels between.
    for level in {1, target - 1}:
        result = build_tools.get_level_up_choices(_document(level), target)
        unlocks = result["unlocks"]
        assert (unlocks["ability_boosts"], unlocks["ability_boost_count"]) == (True, 1)
        assert unlocks["ability_boost_options"] == options
        assert any("Gradual Attribute Boosts variant active" in n for n in result["variant_rule_notes"])
    # The other tool, for a character at the level with its boost still open.
    offered = build_tools.list_ability_boost_options(_document(target, **{f"L{target}": []}), "free")
    assert (offered["remaining"], offered["options"]) == (1, options)


def test_the_level_after_a_set_and_the_usual_levels(conn):
    assert build_tools.get_level_up_choices(_document(5), 6)["unlocks"]["ability_boosts"] is False
    plain = _document(4, rules=())
    assert build_tools.get_level_up_choices(plain, 4)["unlocks"]["ability_boosts"] is False
    unlocks = build_tools.get_level_up_choices(plain, 5)["unlocks"]
    assert (unlocks["ability_boost_count"], unlocks["ability_boost_options"]) == (4, EVERY)


def test_intelligence_counts_from_the_level_of_its_boost(conn):
    """+3 becomes +4 at 2nd level, +5 with the second half-step at 12th."""
    document = _document()
    assert character_replay.int_gain_levels(document["plan"]) == [2, 12]
    assert build_tools._int_gain_levels(_export(conn, document)["build"], 20) == [2, 12]
    for level, rises in ((2, True), (8, False), (12, True)):
        gain = build_tools.get_level_up_choices(document, level)["unlocks"]["intelligence_gain"]
        assert (gain["rises"], gain["trained_skills"], gain["languages"]) == (rises, int(rises), int(rises))
    # The skill is asked for at 2nd level, and filled by a choice there.
    asked = [w for w in build_tools.validate_build(_document(2))["warnings"] if "Intelligence rises at 2nd" in w]
    assert asked
    document = _document(2)
    document["plan"][1]["choices"] = [
        {"slot": "skillTraining", "pick": "stealth", "grantedBy": "intelligence"}, {"slot": "language", "pick": "elven"},
    ]
    assert not any("Intelligence rises" in w for w in build_tools.validate_build(document)["warnings"])
    codes = [i["code"] for i in documents.validate_document(document, conn)["issues"]]
    assert "unspent_language" not in codes


@pytest.mark.parametrize("level", [2, 4, 5, 9, 20])
def test_an_export_keeps_every_boost_and_comes_back(conn, level):
    document = _document(level)
    export = _export(conn, document)
    assert export["build"]["abilities"]["breakdown"]["mapLevelledBoosts"] == {
        "1": ["Int", "Con", "Dex", "Cha"], **{str(n): [a.capitalize()] for n, a in PLAN.items() if n <= level}
    }
    back = character_import.from_pathbuilder(export, conn)
    assert back["build"]["variantRules"] == ["gradualAbilityBoosts"]
    boosts = {
        e["level"]: e["attributeBoosts"]["free"] for e in back["plan"] if e["level"] > 1 and "attributeBoosts" in e
    }
    assert boosts == {n: [a] for n, a in PLAN.items() if n <= level}
    assert _modifiers(character_replay.at_level(back, level, conn)) == _modifiers(export["build"])


@pytest.mark.parametrize("exported", [False, True])
def test_the_sheet_shows_every_boost_and_the_variant(conn, tmp_path, exported):
    document = _document()
    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(_export(conn, document) if exported else document, str(out))
    html = out.read_text()
    page = html.split('data-sec="advancement"')[1].split("</section>")[0]
    rows = {int(n): row for n, row in re.findall(r'<td class="lvl">(\d+)</td>(.*?)</tr>', page, re.DOTALL)}
    for level in range(2, 21):
        found = re.findall(r"Attribute boosts?(?: \(([A-Z, ]+)\))?", rows[level])
        assert found == ([PLAN[level].upper()] if level in PLAN else []), level
    assert "Gradual Attribute Boosts active" in rows[1]
    assert "<strong>Gradual Attribute Boosts</strong>" in html.split('data-sec="notes"')[1]


def test_the_last_set_is_where_a_half_step_is_lost(conn):
    # Constitution goes to +4 and a half at 17th, and nothing can follow.
    lost = _document(17)
    notes = character_replay.at_level(lost, 17, conn)["_derivation"]["notes"]
    assert any(n.startswith("Level 17 boosts leave con") for n in notes)
    assert not any("boosts leave" in n for n in character_replay.at_level(lost, 13, conn)["_derivation"]["notes"])
    [warning] = [w for w in build_tools.validate_build(_document())["warnings"] if "half-steps" in w]
    assert "a boost from levels 17 to 20" in warning


def test_retraining_leaves_the_boosts_alone(conn):
    """Attribute modifiers can't be retrained (Player Core pg. 440); another
    choice of the same character can."""
    document = _document(4)
    document["plan"] = document["plan"][:4]
    document["plan"][2]["choices"] = [{"slot": "skillIncrease", "pick": "arcana"}]
    result = retraining.retrain_choice(document, 3, "skillIncrease", "arcana", "religion")
    assert result["legal"] and result["breaks"] == []
    before = [e.get("attributeBoosts") for e in document["plan"]]
    assert [e.get("attributeBoosts") for e in result["character"]["plan"]] == before
