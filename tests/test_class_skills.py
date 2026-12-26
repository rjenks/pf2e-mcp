"""A class's 1st-level trained skills, corrected against the printed entry.

The upstream Foundry `system.trainedSkills` is not the class entry. It omits
the Ranger's Nature outright, and it cannot express a skill the class defers to
a subclass or deity -- a Cleric's from their deity, a Sorcerer's two from their
bloodline. Both cost a character skills, silently, because every reader in the
codebase agrees on the same wrong baseline.
"""

from __future__ import annotations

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
    assert class_skills.apply("thaumaturge", {"fixed": []})["audited"] is False


def test_the_input_is_not_mutated():
    original = {"additional": 4, "fixed": ["survival"]}
    class_skills.apply("ranger", original)
    assert original == {"additional": 4, "fixed": ["survival"]}


def test_an_unknown_class_passes_through_unharmed():
    out = class_skills.apply("", {"fixed": ["athletics"]})
    assert out["fixed"] == ["athletics"]
    assert out["audited"] is False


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


def test_omitting_the_choice_still_falls_back_to_the_first_option(conn):
    from pf2e_mcp.server import character_replay
    assert character_replay.at_level(_ranger(), 1, conn)["keyability"] == "dex"


def test_an_attribute_the_class_does_not_offer_is_ignored(conn):
    """A Ranger cannot key Charisma. Honouring it would invent a class."""
    from pf2e_mcp.server import character_replay
    assert character_replay.at_level(_ranger("cha"), 1, conn)["keyability"] == "dex"


def test_a_single_option_class_ignores_the_field(conn):
    from pf2e_mcp.server import character_replay
    document = _ranger("str")
    document["build"]["class"] = "cleric"
    assert character_replay.at_level(document, 1, conn)["keyability"] == "wis"
