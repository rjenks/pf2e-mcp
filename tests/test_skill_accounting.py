"""Trained skills and skill increases held against what the build gives (#13,
#14). A false alarm is worse here than a missed error, so the first tests are
of legal characters of every class, which must pass without a word."""

from __future__ import annotations

import copy
import json

import pytest

from pf2e_mcp.server import background_skills, build_tools, character_replay, class_skills, skill_grants
from pf2e_mcp.server import pf2e_math as m
from pf2e_mcp.server.db import get_connection

LEVELS = (1, 5, 11, 20)
WORDS = (
    "skill increase", "-level increase", "increase of", "ranks above", "trained-or-better", "trains", "Lore",
    "spellcasting proficiency", "proficiency should", "not recorded",
)


def _about_skills(warnings: list[str]) -> list[str]:
    return [w for w in warnings if any(word in w for word in WORDS)]


def _classes() -> list[str]:
    conn = get_connection()
    try:
        return [slug for (slug,) in conn.execute("SELECT class_slug FROM class_progression ORDER BY 1")]
    finally:
        conn.close()


def _subclasses(conn, cls: str) -> dict[str, list[str]]:
    """The first option of every choice the class makes, by tag."""
    found: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT slug, other_tags FROM entries WHERE pack = 'class-features' AND other_tags LIKE ? ORDER BY slug",
        (f'%"{cls}-%',),
    ):
        tags = json.loads(row["other_tags"])
        if "class-archetype" in tags:
            continue
        for tag in tags:
            if tag.startswith(f"{cls}-"):
                found.setdefault(tag, []).append(row["slug"])
    return {tag: slugs[: 4 if tag == "animist-apparition" else 1] for tag, slugs in found.items()}


def _document(cls: str, choices: dict[int, list[dict]] | None = None, **build) -> dict:
    boosts = {n: {"attributeBoosts": {"free": ["int", "dex", "con", "wis"]}} for n in (5, 10, 15, 20)}
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": 20},
        "build": {
            "ancestry": "human", "heritage": "skilled-human", "background": "warrior", "class": cls,
            "deity": "sarenrae", "subclasses": {}, **build,
        },
        "plan": [
            {"level": n, **boosts.get(n, {}), "choices": list((choices or {}).get(n, []))} for n in range(1, 21)
        ],
    }


def _spend_everything(document: dict, conn) -> dict:
    """Train and raise something legal with every pick and increase."""
    plan = document["plan"]
    state = character_replay.at_level(document, 20, conn)
    grants, archetypes = build_tools.character_skill_grants(state)
    progression = conn.execute(
        "SELECT trained_skills, skill_increase_levels FROM class_progression WHERE class_slug = ?",
        (document["build"]["class"],),
    ).fetchone()
    trained = class_skills.apply(document["build"]["class"], json.loads(progression[0]), archetypes)
    known = {s for s, rank in state["proficiencies"].items() if rank and s in m.KNOWN_SKILLS}

    # Lores for the free picks, so that skills are left for those that need one.
    lores = iter(f"topic-{chr(97 + n // 26)}{chr(97 + n % 26)}" for n in range(200))
    slug = document["build"]["background"]
    row = conn.execute("SELECT trained_skills FROM background_boosts WHERE background_slug = ?", (slug,)).fetchone()
    of_background = background_skills.picks(conn, slug, background_skills.apply(slug, json.loads(row[0])))
    chosen = [next(lores) for _ in range(trained["additional"] + of_background)]
    for choice in trained.get("choice") or []:
        chosen.append(next(o["value"] for o in choice["options"] if o["value"] not in known))
        known.add(chosen[-1])
    plan[0]["choices"].append({"slot": "skillTraining", "pick": chosen})
    for pick in character_replay.at_level(document, 20, conn)["_derivation"]["open_skill_picks"]:
        left = [o for o in pick["options"] or () if o.lower().replace(" ", "-") not in known]
        if pick["kind"] == "lore" or not left:
            name = left[0].lower().replace(" ", "-") if left else next(lores)
        else:
            name = left[0].lower()
        known.add(name)
        plan[pick["level"] - 1]["choices"].append(
            {"slot": "skillTraining", "pick": name, "grantedBy": pick["granted_by"][0]}
        )

    state = character_replay.at_level(document, 20, conn)
    assert state["_derivation"]["open_skill_picks"] == []
    extras = skill_grants.extra_increases(build_tools.passive_traits.recorded_entries(conn, state), grants)
    rising = {g.name for g in grants if g.rises}
    # A skill known at the end may be trained late, so only those of 1st level.
    ranks = {
        s: rank // 2 for s, rank in character_replay.at_level(document, 1, conn)["proficiencies"].items()
        if rank and s in m.KNOWN_SKILLS and s not in rising
    }
    untrained = [s for s in sorted(m.KNOWN_SKILLS) if not state["proficiencies"].get(s)]
    for level in range(1, 21):
        wanted = [options for at, options in extras if at == level]
        for options in wanted + [None] * json.loads(progression[1]).count(level):
            raisable = [
                s for s in sorted(ranks) if (not options or s in options) and ranks[s] < 4
                and m.skill_rank_legal_at_level(m.RANK_BY_VALUE[ranks[s] * 2 + 2], level)
            ]
            new = [s for s in untrained if s not in ranks and (not options or s in options)]
            skill = max(raisable, key=ranks.get) if raisable else new[0]
            ranks[skill] = ranks.get(skill, 0) + 1
            plan[level - 1]["choices"].append({"slot": "skillIncrease", "pick": skill})
    return document


@pytest.fixture(scope="module")
def legal():
    made: dict[str, dict] = {}

    def make(cls: str) -> dict:
        if cls not in made:
            conn = get_connection()
            try:
                made[cls] = _spend_everything(_document(cls, subclasses=_subclasses(conn, cls)), conn)
            finally:
                conn.close()
        return copy.deepcopy(made[cls])

    return make


@pytest.mark.parametrize("cls", _classes())
def test_a_legal_character_of_any_class_passes(legal, conn, cls):
    document = legal(cls)
    for level in LEVELS:
        document["identity"]["currentLevel"] = level
        assert _about_skills(build_tools.validate_build(document)["warnings"]) == [], (cls, level)
        # The same character as an export, which has no history to check.
        result = build_tools.validate_build(_export(document, level, conn))
        assert _about_skills(result["warnings"]) == [], (cls, level)


def _export(document: dict, level: int, conn) -> dict:
    """The document as Pathbuilder would have it: only what it adds up to."""
    export = character_replay.at_level(document, level, conn)
    del export["_derivation"]
    return export


def _warnings(document: dict, level: int = 20) -> list[str]:
    document["identity"]["currentLevel"] = level
    return _about_skills(build_tools.validate_build(document)["warnings"])


def _increases(document: dict, level: int) -> list[dict]:
    return [c for c in document["plan"][level - 1]["choices"] if c["slot"] == "skillIncrease"]


# ------------------------------------------------- increases, level by level


def test_an_increase_at_a_level_that_gives_none(legal):
    document = legal("fighter")
    document["plan"][3]["choices"].append({"slot": "skillIncrease", "pick": "stealth"})
    (warning,) = _warnings(document, 5)
    assert "1 skill increase at 4th level, on Stealth, but the class gives none" in warning
    # One that a feat gave is not the class's.
    document["plan"][3]["choices"][-1]["grantedBy"] = "some-feat"
    assert _warnings(document, 5) == []


def test_more_increases_than_a_level_gives(legal):
    document = legal("fighter")
    document["plan"][4]["choices"].append({"slot": "skillIncrease", "pick": "stealth"})
    (warning,) = _warnings(document, 5)
    assert "2 skill increases at 5th level" in warning and "gives 1 there" in warning


def test_a_rank_before_its_level():
    picks = [{"slot": "skillTraining", "pick": ["athletics", "stealth", "arcana", "nature"]}]
    raise_it = [{"slot": "skillIncrease", "pick": "stealth"}]
    document = _document("fighter", {1: picks, 3: raise_it, 5: raise_it})
    assert any("5th-level increase makes Stealth master" in w for w in _warnings(document, 5))
    document = _document("fighter", {1: picks, 3: raise_it, 7: raise_it})
    assert not any("makes Stealth" in w for w in _warnings(document, 7))


def test_unspent_levels_are_named_once_and_only_when_reached(legal):
    document = legal("fighter")
    for level in (3, 5, 11):
        document["plan"][level - 1]["choices"].remove(_increases(document, level)[0])
    (warning,) = [w for w in _warnings(document, 9) if "unspent" in w]
    assert "levels 3 and 5:" in warning


def test_a_rogue_can_be_expert_at_second_level(conn):
    """"Become an expert in one skill in which you're already trained" (Rogue)."""
    document = _document("rogue", {
        1: [{"slot": "skillTraining", "pick": "athletics"}], 2: [{"slot": "skillIncrease", "pick": "athletics"}],
    })
    document["identity"]["currentLevel"] = 2
    assert not any("requires character level" in e for e in build_tools.validate_build(document)["errors"])
    assert not any("increase" in w for w in _warnings(document, 2))


def test_an_extra_increase_only_goes_to_its_own_skills(legal):
    """A swashbuckler's second one at 3rd level is for Acrobatics or the style's skill."""
    document = legal("swashbuckler")
    assert len(_increases(document, 3)) == 2
    for choice in _increases(document, 3):
        document["plan"][2]["choices"].remove(choice)
    document["plan"][2]["choices"] += [{"slot": "skillIncrease", "pick": p} for p in ("stealth", "survival")]
    assert any("can only go to one of Acrobatics" in w for w in _warnings(document, 3))


def test_an_increase_hidden_by_an_override():
    increase = [{"slot": "skillIncrease", "pick": "arcana"}]
    document = _document("fighter", {3: increase})
    document["proficiencyOverrides"] = {"arcana": {"rank": "expert", "source": "a feat"}}
    assert any("increase of Arcana at 3rd level adds nothing" in w for w in _warnings(document, 3))
    document["proficiencyOverrides"]["arcana"] = {"rank": "trained", "source": "a feat", "level": 2}
    assert not any("adds nothing" in w for w in _warnings(document, 3))


# ------------------------------------------------------ an export's total


def test_an_export_with_more_ranks_than_its_choices_give(legal, conn):
    export = _export(legal("fighter"), 5, conn)
    export["lores"].append(["Forgery", 2])
    assert any("ranks above untrained" in w for w in build_tools.validate_build(export)["warnings"])


def test_an_unknown_source_is_said_not_guessed(legal, conn):
    export = _export(legal("fighter"), 5, conn)
    export["lores"].append(["Forgery", 2])
    for change, reason in (
        ({"feats": [*export["feats"], ["No Such Feat", None, "General Feat", 3]]}, "No Such Feat is not in"),
        ({"dualClass": "Wizard"}, "two classes"),
        ({"background": "Somebody's Own"}, "no known background"),
        ({"class": "Rogue", "specials": []}, "racket is not recorded"),
    ):
        result = build_tools.validate_build({**export, **change})
        assert not any("ranks above" in w for w in result["warnings"])
        assert reason in result["not_checked"][0]


def test_an_export_may_have_another_lore_than_the_default(conn):
    chosen = {1: [{"slot": "skillTraining", "pick": "forgery", "grantedBy": "academic-scion"}]}
    export = _export(_document("fighter", chosen, background="academic-scion"), 1, conn)
    export["background"] = "Academic Scion"
    assert not any("Academia" in w for w in build_tools.validate_build(export)["warnings"])
    export["lores"] = []
    assert any("1 Lore skill(s) of the player's own choosing" in w for w in build_tools.validate_build(export)["warnings"])


# ----------------------------------------------------------- Intelligence


def test_a_later_intelligence_boost_gives_a_skill_and_a_language(legal, conn):
    document = legal("fighter")
    taken = next(c for c in document["plan"][4]["choices"] if c.get("grantedBy") == "intelligence")
    document["plan"][4]["choices"].remove(taken)
    unlocks = build_tools.get_level_up_choices(document, 5)["unlocks"]
    assert unlocks["intelligence_gain"] == {"rises": True, "trained_skills": 1, "languages": 1}
    assert [o["granted_by"] for o in unlocks["open_skill_picks"]] == ["intelligence"]
    assert any("Intelligence rises at 5th level" in w for w in _warnings(document, 5))

    export = _export(document, 5, conn)
    assert build_tools.get_level_up_choices(export, 5)["unlocks"]["intelligence_gain"]["rises"] is True
    # Not boosted yet: +2 would become +3.
    ahead = build_tools.get_level_up_choices(_export(document, 9, conn), 10)["unlocks"]["intelligence_gain"]
    assert ahead == {"rises": None, "if_boosted": True, "trained_skills": 1, "languages": 1}
    assert "intelligence_gain" not in build_tools.get_level_up_choices(document, 6)["unlocks"]


def test_the_count_includes_later_intelligence(conn):
    document = _document("fighter", {1: [{"slot": "skillTraining", "pick": ["athletics", "x", "y", "z"]}]})
    document["identity"]["currentLevel"] = 5
    export = _export(document, 5, conn)
    assert any("plus 1 for its later increases" in w for w in build_tools.validate_build(export)["warnings"])


# ------------------------------------------------------ what feats train


def _state(conn, choices: dict[int, list[dict]], level: int = 20, **build) -> dict:
    return character_replay.at_level(_document("fighter", choices, **build), level, conn)


def _lores(state: dict) -> dict[str, int]:
    return {name: rank for name, rank in state["lores"]}


def test_a_feats_lore_rises_by_itself(conn):
    lore = {1: [{"slot": "ancestryFeat", "pick": "orc-lore"}]}
    assert [_lores(_state(conn, lore, level))["Orc"] for level in (1, 3, 7, 15)] == [2, 4, 6, 8]


def test_additional_lore_can_be_taken_twice(conn):
    lore = {
        3: [{"slot": "generalFeat", "pick": "additional-lore", "parameter": "Sailing Lore"}],
        7: [{"slot": "generalFeat", "pick": "additional-lore"},
            {"slot": "skillTraining", "pick": "forgery", "grantedBy": "additional-lore"}],
    }
    state = _state(conn, lore, 7)
    assert _lores(state)["Sailing"] == _lores(state)["Forgery"] == 6
    assert not [o for o in state["_derivation"]["open_skill_picks"] if "additional-lore" in o["granted_by"]]


def test_a_feats_skill_that_is_known_leaves_a_pick_open(conn):
    known = [{"slot": "skillTraining", "pick": ["arcana", "athletics", "deception"]}]
    state = _state(conn, {1: known, 2: [{"slot": "classFeat", "pick": "wizard-dedication"}]}, 2)
    assert ["wizard-dedication"] in [o["granted_by"] for o in state["_derivation"]["open_skill_picks"]]
    # This one says "you become an expert in it instead".
    state = _state(conn, {1: known, 2: [{"slot": "classFeat", "pick": "dandy-dedication"}]}, 2)
    assert (state["proficiencies"]["deception"], state["proficiencies"]["society"]) == (4, 2)
    assert "dandy-dedication" not in str(state["_derivation"]["open_skill_picks"])


def test_a_feat_that_names_the_skill_it_raises(conn):
    feat = {2: [{"slot": "classFeat", "pick": "acrobat-dedication"}]}
    assert [_state(conn, feat, at)["proficiencies"]["acrobatics"] for at in (2, 7, 15)] == [4, 6, 8]


def test_a_feat_that_lists_its_skill_in_a_table_leaves_it_open(conn):
    state = _state(conn, {1: [{"slot": "ancestryFeat", "pick": "quah-bond"}]}, 1)
    (pick,) = [o for o in state["_derivation"]["open_skill_picks"] if o["granted_by"] == ["quah-bond"]]
    assert "nature" in pick["options"]


# ------------------------------------------------- a background's own Lore


def test_a_background_lore_of_the_players_choice_is_open(conn):
    state = _state(conn, {}, 1, background="bandit")
    (pick,) = [o for o in state["_derivation"]["open_skill_picks"] if o["granted_by"] == ["bandit"]]
    assert pick["kind"] == "lore"
    chosen = {1: [{"slot": "skillTraining", "pick": "desert", "grantedBy": "bandit"}]}
    state = _state(conn, chosen, 1, background="bandit")
    assert _lores(state) == {"Desert": 2}
    assert "bandit" not in str(state["_derivation"]["open_skill_picks"])


def test_another_lore_can_replace_a_backgrounds_default(conn):
    """"The Academia Lore skill or a Lore skill associated with your school"."""
    assert _lores(_state(conn, {}, 1, background="academic-scion")) == {"Academia": 2}
    chosen = {1: [{"slot": "skillTraining", "pick": "forgery", "grantedBy": "academic-scion"}]}
    document = _document("fighter", chosen, background="academic-scion")
    assert _lores(character_replay.at_level(document, 1, conn)) == {"Forgery": 2}
    assert not any("Academia" in w for w in _warnings(document, 1))


# ----------------------------------------------------------- spellcasting


def test_a_casters_proficiency_is_checked_in_its_own_tradition(legal, conn):
    document = legal("wizard")
    document["spellcasting"] = {"entries": [
        {"name": "Wizard", "tradition": "arcane", "type": "prepared", "ability": "int"},
    ]}
    export = _export(document, 7, conn)
    assert export["proficiencies"]["castingArcane"] == 4
    assert not any("spellcasting" in w for w in build_tools.validate_build(export)["warnings"])
    export["proficiencies"]["castingArcane"] = 2
    for caster in export["spellCasters"]:
        caster["proficiency"] = 2
    assert any("arcane spellcasting proficiency should be at least expert" in w
               for w in build_tools.validate_build(export)["warnings"])
