"""A class's 1st-level trained skills, corrected against the printed entry.

The upstream Foundry `system.trainedSkills` is not the class entry. It omits
the Ranger's Nature outright, and it cannot express a skill the class defers to
a subclass or deity -- a Cleric's from their deity, a Sorcerer's two from their
bloodline. Both cost a character skills, silently, because every reader in the
codebase agrees on the same wrong baseline.
"""

from __future__ import annotations

import pytest

from pf2e_mcp.server import class_skills


def test_ranger_gets_nature_back():
    """Player Core: "Trained in Nature / Trained in Survival / ... 4 plus your
    Intelligence modifier". The upstream data carries only Survival."""
    out = class_skills.apply("ranger", {"additional": 4, "fixed": ["survival"]})
    assert sorted(out["fixed"]) == ["nature", "survival"]
    assert out["additional"] == 4


def test_a_correction_never_duplicates_a_skill_already_present():
    """If the upstream data is ever fixed, the correction must go quiet rather
    than train Nature twice."""
    out = class_skills.apply("ranger", {"fixed": ["nature", "survival"]})
    assert sorted(out["fixed"]) == ["nature", "survival"]


def test_case_and_whitespace_do_not_defeat_the_duplicate_guard():
    out = class_skills.apply("Ranger", {"fixed": [" Nature ", "survival"]})
    assert len(out["fixed"]) == 2


def test_subclass_granted_skills_are_surfaced_not_invented():
    """These cannot go in `fixed` -- they are not knowable from the class -- but
    saying nothing leaves a caller counting one skill short."""
    for slug, expected in (("cleric", "deity"), ("druid", "order"),
                           ("sorcerer", "bloodline"), ("rogue", "racket")):
        out = class_skills.apply(slug, {"fixed": ["religion"]})
        assert expected in out["conditional"], (slug, out["conditional"])


def test_a_class_with_nothing_to_correct_is_left_alone():
    out = class_skills.apply("bard", {"additional": 4,
                                      "fixed": ["occultism", "performance"]})
    assert sorted(out["fixed"]) == ["occultism", "performance"]
    assert "conditional" not in out


def test_unaudited_classes_say_so_rather_than_implying_correctness():
    """An absent correction means "not checked", and callers must be able to
    tell that apart from "verified as having none"."""
    assert class_skills.apply("ranger", {"fixed": []})["audited"] is True
    assert class_skills.apply("a-class-published-later", {"fixed": []})["audited"] is False


def test_the_input_is_not_mutated():
    original = {"additional": 4, "fixed": ["survival"]}
    class_skills.apply("ranger", original)
    assert original == {"additional": 4, "fixed": ["survival"]}


def test_an_unknown_class_passes_through_unharmed():
    out = class_skills.apply("", {"fixed": ["athletics"]})
    assert out["fixed"] == ["athletics"]
    assert out["audited"] is False


# ------------------------------------- every class's printed skills (#35, #66)

# The "Skills" entry under Initial Proficiencies on each class's Archives of
# Nethys page (2e.aonprd.com/Classes.aspx): the skills it names, the number of
# additional ones, and any "your choice of X or Y" or subclass-dependent line.
PRINTED = {
    "alchemist": (["crafting"], 3),
    "animist": (["religion"], 2, ["nature", "occultism"]),
    "barbarian": (["athletics"], 3),
    "bard": (["occultism", "performance"], 4),
    "champion": (["religion"], 2, "deity"),
    "cleric": (["religion"], 2, "deity"),
    "commander": (["society", "Warfare Lore"], 2),
    "druid": (["nature"], 2, "druidic order"),
    "exemplar": (["religion"], 3),
    "fighter": ([], 3, ["acrobatics", "athletics"]),
    "guardian": (["athletics"], 3),
    "gunslinger": ([], 3, "gunslinger's way"),
    "inventor": (["crafting"], 3),
    "investigator": (["society"], 4, "methodology"),
    "kineticist": (["nature"], 3),
    "magus": (["arcana"], 2),
    "monk": ([], 4),
    "necromancer": (["occultism"], 2),
    "oracle": (["religion"], 3, "mystery"),
    "psychic": (["occultism"], 3),
    "ranger": (["nature", "survival"], 4),
    "rogue": (["stealth"], 7, "racket"),
    "runesmith": (["crafting"], 2, ["arcana", "nature", "occultism", "religion"]),
    "sorcerer": ([], 2, "bloodline"),
    "summoner": ([], 3, "eidolon"),
    "swashbuckler": (["acrobatics"], 4, "swashbuckler's style"),
    "thaumaturge": (["arcana", "nature", "occultism", "religion"], 3),
    "witch": ([], 3, "patron"),
    "wizard": (["arcana"], 2),
}


def test_every_class_matches_its_printed_skills(conn):
    from pf2e_mcp.server import build_tools
    classes = {c["slug"]: c["trained_skills"] for c in build_tools.list_classes()}
    assert classes.keys() == PRINTED.keys() == class_skills.AUDITED
    for slug, trained in classes.items():
        named, additional, *rest = PRINTED[slug]
        rest = rest[0] if rest else None
        assert sorted(trained["fixed"] + trained.get("lore", [])) == sorted(named), slug
        assert trained["additional"] == additional, slug
        choices = [[o["value"] for o in c["options"]] for c in trained.get("choice", [])]
        assert choices == ([rest] if isinstance(rest, list) else []), slug
        if isinstance(rest, str):
            assert trained["conditional"].endswith(rest), slug
        else:
            assert "conditional" not in trained, slug


def test_the_choice_table_agrees_with_the_class_items(conn):
    """The Fighter's and Runesmith's choices are in the rules data as well."""
    import json
    rows = conn.execute(
        "SELECT e.slug, cs.flag, cs.choices FROM item_choice_sets cs "
        "JOIN entries e ON e.id = cs.entry_id WHERE e.pack = 'classes'").fetchall()
    assert {row["slug"] for row in rows} == {"fighter", "runesmith"}
    for row in rows:
        assert class_skills.apply(row["slug"], {})["choice"] == [
            {"flag": row["flag"], "options": json.loads(row["choices"])}]


# Each class with the skill its choice went to, then its free picks.
CHOSEN = [("fighter", "athletics", ["deception", "diplomacy", "medicine"]),
          ("runesmith", "arcana", ["deception", "diplomacy"]),
          ("animist", "nature", ["deception", "diplomacy"])]


@pytest.mark.parametrize("cls, chosen, free", CHOSEN)
def test_a_class_skill_choice_is_not_one_of_the_free_picks(conn, cls, chosen, free):
    from pf2e_mcp.server import build_tools, character_import, character_replay

    def chosen_by(picks):
        document = _skilled(cls, picks, intelligence=False)
        # Acolyte's Religion would overlap; Warrior trains Intimidation.
        document["build"]["background"] = "warrior"
        return document

    def warnings(picks):
        found = build_tools.validate_build(chosen_by(picks))["warnings"]
        return [w for w in found if "rain" in w]

    assert warnings([chosen, *free]) == []
    assert any("level-1 minimum" in w for w in warnings([chosen, *free[1:]]))
    assert any("grants training in a choice of" in w for w in warnings([*free, "stealth"]))

    document = chosen_by([chosen, *free])
    budget = build_tools.get_level_up_choices(document, 1)["unlocks"]["additional_trained_skills"]
    assert budget["total"] == len(free)
    assert [chosen in options for options in budget["class_choice"]] == [True]

    # An import has a pick for every trained skill, so nothing is an override.
    export = character_replay.at_level(document, 1, conn)
    imported = character_import.from_pathbuilder({"success": True, "build": export}, conn)
    skills = {chosen, *free}
    assert not skills & set(imported.get("proficiencyOverrides") or {})
    back = character_replay.at_level(imported, 1, conn)["proficiencies"]
    assert all(back[skill] == 2 for skill in skills)


def test_a_ranger_trains_nature_without_an_override(conn):
    from pf2e_mcp.server import build_tools, character_import, character_replay
    picks = ["athletics", "stealth", "medicine", "society"]
    export = character_replay.at_level(_skilled("ranger", picks, intelligence=False), 1, conn)
    assert export["proficiencies"]["nature"] == 2
    imported = character_import.from_pathbuilder({"success": True, "build": export}, conn)
    assert not {"nature", *picks} & set(imported.get("proficiencyOverrides") or {})
    export["proficiencies"]["nature"] = 0
    assert any("'nature'" in w for w in build_tools.validate_build(export)["warnings"])


def test_a_commander_is_trained_in_warfare_lore(conn):
    from pf2e_mcp.server import build_tools, character_replay
    document = _skilled("commander", ["medicine", "stealth"], intelligence=False)
    character = character_replay.at_level(document, 1, conn)
    assert ["Warfare", 2] in character["lores"]
    assert not [w for w in build_tools.validate_build(document)["warnings"] if "rain" in w]
    character["lores"] = [lore for lore in character["lores"] if lore[0] != "Warfare"]
    assert any("'Warfare Lore'" in w for w in build_tools.validate_build(character)["warnings"])


def test_the_advancement_page_counts_a_class_choice_and_lore(conn):
    from pf2e_mcp.server import character_replay, sheet

    def level_one(cls):
        document = _skilled(cls, [], intelligence=False)
        return sheet._level1_skill_training(character_replay.at_level(document, 1, conn), False)

    assert level_one("fighter")[1] == 4
    assert "Warfare Lore" in level_one("commander")[0]


# ------------------------------------- the Intelligence term (#11)

def test_every_class_says_its_free_picks_add_intelligence(conn):
    """`additional` alone reads as the total, and a build came out two trained
    skills short because of it. Archives of Nethys, Champion (Player Core 2
    p. 86): "a number of additional skills equal to 2 plus your Intelligence
    modifier"."""
    from pf2e_mcp.server import build_tools
    classes = {c["slug"]: c["trained_skills"] for c in build_tools.list_classes()}
    assert classes["champion"]["additional"] == 2
    assert classes["champion"]["additional_formula"] == "2 + Intelligence modifier"
    for slug, trained in classes.items():
        assert trained["additional_formula"] == f"{trained['additional']} + Intelligence modifier", slug


def _skilled(cls, picks, level=1, intelligence=True):
    first, second = ("int", "int") if intelligence else ("str", "cha")
    return {
        "schemaVersion": 1,
        "identity": {"name": "Skilled", "currentLevel": level},
        "build": {"ancestry": "human", "background": "acolyte", "class": cls,
                  "heritage": "versatile-human"},
        "plan": [
            {"level": 1,
             "attributeBoosts": {"ancestry": {"free": [first, "dex"]},
                                 "background": [second, "wis"], "class": ["str"],
                                 "free": ["str", "dex", "con", "wis"]},
             "choices": [{"slot": "skillTraining", "pick": picks}]},
            {"level": 5, "attributeBoosts": {"free": ["int", "str", "dex", "con"]}},
        ],
    }


def test_level_one_choices_give_the_finished_count(conn):
    from pf2e_mcp.server import build_tools

    def count(document, level=1):
        return build_tools.get_level_up_choices(document, level)["unlocks"].get("additional_trained_skills")

    assert count(_skilled("magus", [])) == {"from_class": 2, "from_intelligence": 2, "total": 4}
    assert count(_skilled("magus", [], intelligence=False))["total"] == 2
    # The 5th-level boost is not part of the 1st-level count.
    assert count(_skilled("magus", [], level=5))["total"] == 4
    assert count(_skilled("magus", []), 2) is None
    # Above 1st level with no boost history, the modifier can't be known.
    assert count({"class": "Magus", "level": 5, "abilities": {"int": 16}}) == {
        "from_class": 2, "from_intelligence": None, "total": None}


def test_the_skill_count_floor_includes_the_rangers_nature(conn):
    """Ranger: Nature, Survival and 4 + Int; Acolyte: Religion and a Lore."""
    from pf2e_mcp.server import build_tools

    def short(picks):
        warnings = build_tools.validate_build(_skilled("ranger", picks))["warnings"]
        return [w for w in warnings if "level-1 minimum is 10" in w]

    picks = ["athletics", "stealth", "acrobatics", "medicine", "society"]
    assert short(picks)
    assert not short([*picks, "arcana"])


# ------------------------------------------ background-granted feats (#86)

def test_a_backgrounds_granted_feat_is_replayed(conn):
    """Nearly every background hands over a 1st-level skill feat, ingestion
    captures it in `background_boosts.granted_items`, and nothing read that
    column -- so a replayed character was a real feat short of the same
    character exported from Pathbuilder."""
    from pf2e_mcp.server import character_replay
    document = {
        "schemaVersion": 1,
        "identity": {"name": "Granted", "currentLevel": 1},
        "build": {"ancestry": "orc", "background": "acolyte", "class": "ranger",
                  "heritage": None},
        "plan": [{"level": 1}],
    }
    feats = character_replay.at_level(document, 1, conn)["feats"]
    assert ["Student of the Canon", None, "Awarded Feat", 1,
            "Background Feat"] in feats, feats


def test_the_granted_feat_does_not_spend_a_skill_feat_slot(conn):
    """It is a gift, not a slot. Categorising it as a plain Skill Feat would
    let a character look like they had filled a scheduled slot they hadn't."""
    from pf2e_mcp.server import build_tools
    assert build_tools._feat_slot_bucket("Awarded Feat", False) is None


def test_a_background_that_grants_nothing_adds_nothing(conn):
    from pf2e_mcp.server import character_replay
    document = {
        "schemaVersion": 1,
        "identity": {"name": "Bare", "currentLevel": 1},
        "build": {"ancestry": "orc", "background": "abadars-avenger",
                  "class": "ranger", "heritage": None},
        "plan": [{"level": 1}],
    }
    feats = character_replay.at_level(document, 1, conn)["feats"]
    assert not [f for f in feats if f[4] == "Background Feat"], feats


# --------------------------------------------- heritage-granted feats (#97)

def test_a_heritages_granted_feat_is_replayed(conn):
    """A heritage can grant a feat directly (Battle-Ready Orc -> Intimidating
    Glare), sourced from the generic `item_grants` table rather than
    `background_boosts.granted_items` -- nothing read it for heritages, so a
    replayed character was a real feat short of the same character exported
    from Pathbuilder."""
    from pf2e_mcp.server import character_replay
    document = {
        "schemaVersion": 1,
        "identity": {"name": "Granted", "currentLevel": 1},
        "build": {"ancestry": "orc", "background": "acolyte", "class": "ranger",
                  "heritage": "battle-ready-orc"},
        "plan": [{"level": 1}],
    }
    feats = character_replay.at_level(document, 1, conn)["feats"]
    assert ["Intimidating Glare", None, "Awarded Feat", 1,
            "Heritage Feat"] in feats, feats


def test_the_heritages_granted_feat_does_not_spend_a_slot(conn):
    from pf2e_mcp.server import build_tools
    assert build_tools._feat_slot_bucket("Heritage Feat", False) is None


def test_a_heritage_that_grants_nothing_adds_nothing(conn):
    from pf2e_mcp.server import character_replay
    document = {
        "schemaVersion": 1,
        "identity": {"name": "Bare", "currentLevel": 1},
        "build": {"ancestry": "human", "background": "acolyte",
                  "class": "ranger", "heritage": "versatile-human"},
        "plan": [{"level": 1}],
    }
    feats = character_replay.at_level(document, 1, conn)["feats"]
    assert not [f for f in feats if f[2] == "Awarded Feat" and f[4] == "Heritage Feat"], feats


# ------------------------------------------- key attribute choice (#67)

def _ranger(key_attribute=None):
    build = {"ancestry": "orc", "background": "acolyte", "class": "ranger",
             "heritage": None}
    if key_attribute:
        build["keyAttribute"] = key_attribute
    return {
        "schemaVersion": 1,
        "identity": {"name": "Keyed", "currentLevel": 1},
        "build": build,
        "plan": [{"level": 1, "attributeBoosts": {
            "ancestry": {"free": ["str", "dex"]},
            "background": ["wis", "str"],
            "class": ["str"],
            "free": ["wis", "con", "dex", "str"],
        }}],
    }


def test_a_strength_ranger_is_not_replayed_as_a_dexterity_one(conn):
    """Ranger's key_ability is ["dex", "str"]; taking the first listed made
    every Strength Ranger Dexterity-keyed, costing two points of class DC and
    with them the save DC of every critical specialization effect landed."""
    from pf2e_mcp.server import character_replay
    assert character_replay.at_level(_ranger("str"), 1, conn)["keyability"] == "str"


def test_omitting_the_choice_goes_by_the_class_boost_then_the_first_option(conn):
    from pf2e_mcp.server import character_replay
    document = _ranger()
    assert character_replay.at_level(document, 1, conn)["keyability"] == "str"
    del document["plan"][0]["attributeBoosts"]["class"]
    assert character_replay.at_level(document, 1, conn)["keyability"] == "dex"


def test_an_attribute_the_class_does_not_offer_is_ignored(conn):
    """A Ranger cannot key Charisma. Honouring it would invent a class."""
    from pf2e_mcp.server import character_replay
    assert character_replay.at_level(_ranger("cha"), 1, conn)["keyability"] == "dex"


def test_a_single_option_class_ignores_the_field(conn):
    from pf2e_mcp.server import character_replay
    document = _ranger("str")
    document["build"]["class"] = "cleric"
    assert character_replay.at_level(document, 1, conn)["keyability"] == "wis"
