"""Skill training handed out by a feat's own text (archetype dedications).

The rules data carries "you become trained in Stealth or Thievery plus one
skill of your choice" as prose, so these are read from the description. The
parser tests use literal text and need no database; the replay and import
tests do.
"""

from __future__ import annotations

import re

import pytest

from pf2e_mcp.server import character_import, character_replay, feat_skill_grants as fsg


def grants(text: str) -> list[tuple]:
    return [(g["kind"], g["options"], g["if_trained"]) for g in fsg.parse(f"<p>{text}</p>")["grants"]]


def test_choice_plus_free_with_fallback():
    # Rogue Dedication
    text = (
        "You become trained in Stealth or Thievery plus one skill of your choice; "
        "if you are already trained in both Stealth and Thievery, you become "
        "trained in an additional skill of your choice."
    )
    assert grants(text) == [
        ("choice", ["stealth", "thievery"], "free"),
        ("free", None, None),
    ]


def test_choice_between_two_skills():
    text = (
        "You become trained in your choice of Acrobatics or Athletics; if you are "
        "already trained in both of these skills, you instead become trained in a "
        "skill of your choice."
    )
    assert grants(text) == [("choice", ["acrobatics", "athletics"], "free")]


def test_fixed_skill_with_expert_fallback():
    # Dandy Dedication
    text = (
        "You become trained in Deception and Society; if you were already trained "
        "in either, you become an expert in it instead."
    )
    assert grants(text) == [
        ("fixed", ["deception"], "expert"),
        ("fixed", ["society"], "expert"),
    ]


def test_fixed_skill_with_free_fallback():
    # Wizard Dedication
    text = (
        "You become trained in Arcana; if you were already trained in Arcana, you "
        "instead become trained in a skill of your choice."
    )
    assert grants(text) == [("fixed", ["arcana"], "free")]


def test_comma_separated_fallback_is_not_a_second_grant():
    # Battle Harbinger Dedication
    text = (
        "You become trained in your choice of Athletics or Acrobatics, if you are "
        "already trained in both skills, you instead become trained in another "
        "skill of your choice."
    )
    assert grants(text) == [("choice", ["athletics", "acrobatics"], "free")]


def test_lore_grants_are_not_skills():
    text = (
        "You gain the Additional Lore general feat for Warfare Lore. If you were "
        "already trained in Warfare Lore, you also become trained in a Lore skill "
        "of your choice."
    )
    assert grants(text) == []


def test_subclass_dependent_skill_is_unresolved():
    text = "You become trained in your deity's associated skill."
    parsed = fsg.parse(f"<p>{text}</p>")
    assert parsed["grants"] == []
    assert parsed["unresolved"] == 1


def test_markup_is_stripped():
    text = "You become trained in @UUID[Compendium.pf2e.skills.Item.x]{Arcana}."
    assert grants(text) == [("fixed", ["arcana"], None)]


def _document(plan: list[dict], cls: str = "ranger") -> dict:
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test", "currentLevel": 8},
        "build": {"ancestry": "human", "heritage": "skilled-human",
                  "background": "warrior", "class": cls},
        "plan": plan,
    }


@pytest.fixture
def ranks(conn):
    def run(plan):
        return character_replay.at_level(_document(plan), 8, conn)["proficiencies"]
    return run


def test_fixed_dedication_grant_applies_without_a_recorded_pick(ranks):
    before = ranks([{"level": 2, "choices": []}])
    after = ranks([{"level": 2, "choices": [{"slot": "classFeat", "pick": "wizard-dedication"}]}])
    assert before["arcana"] == 0
    assert after["arcana"] == 2


def test_fixed_grant_makes_a_known_skill_expert_when_the_feat_says_so(ranks):
    # Warrior trains Intimidation; Hellknight Dedication raises it instead.
    plan = [{"level": 2, "choices": [{"slot": "classFeat", "pick": "hellknight-dedication"}]}]
    assert ranks(plan)["intimidation"] == 4


def test_choice_grant_waits_for_the_plan(ranks):
    plan = [{"level": 8, "choices": [{"slot": "classFeat", "pick": "rogue-dedication"}]}]
    assert ranks(plan)["stealth"] == 0
    plan[0]["choices"].append(
        {"slot": "skillTraining", "pick": ["stealth", "thievery"], "grantedBy": "rogue-dedication"}
    )
    out = ranks(plan)
    assert out["stealth"] == out["thievery"] == 2


def test_import_infers_dedication_picks_from_final_ranks(conn):
    export = {"success": True, "build": {
        "name": "Test", "class": "Ranger", "level": 8, "ancestry": "Human",
        "heritage": "Skilled Human", "background": "Warrior",
        "abilities": {"str": 18, "dex": 14, "con": 14, "int": 10, "wis": 14, "cha": 10,
                      "breakdown": {}},
        "proficiencies": {"stealth": 2, "thievery": 2, "acrobatics": 0, "athletics": 0},
        "feats": [["Rogue Dedication", None, "Archetype Feat", 8, "Free Archetype 8", "parentChoice", None]],
    }}
    doc = character_import.from_pathbuilder(export, conn)
    grants_ = [
        c for e in doc["plan"] for c in e.get("choices", [])
        if c["slot"] == "skillTraining" and c.get("grantedBy") == "rogue-dedication"
    ]
    assert len(grants_) == 1
    assert sorted(grants_[0]["pick"]) == ["stealth", "thievery"]
    assert "stealth" not in doc.get("proficiencyOverrides", {})
    assert "thievery" not in doc.get("proficiencyOverrides", {})


def test_canny_acumen_reaches_master_at_17_even_for_a_class_already_expert(conn):
    plan = [{"level": 13, "choices": [{"slot": "generalFeat", "pick": "canny-acumen", "note": "Will"}]}]
    doc = _document(plan)
    assert character_replay.at_level(doc, 16, conn)["proficiencies"]["will"] >= 4
    assert character_replay.at_level(doc, 17, conn)["proficiencies"]["will"] == 6


from pf2e_mcp.server import skill_reconstruction as sr


def test_feat_increase_steps_read_skill_mastery_once():
    text = (
        "Rogue: Increase your proficiency rank in one of your skills from expert to "
        "master and in another of your skills from trained to expert. Investigator: "
        "Increase your proficiency rank in one of your skills from expert to master "
        "and in another of your skills from trained to expert."
    )
    assert sr.feat_increase_steps(text) == [3, 2]


def test_solver_respects_rank_gates_and_chains():
    # Legendary needs 15th level, and every step needs the one before it.
    final = {"athletics": 4}
    inc = [sr.Slot(lv) for lv in (3, 5, 7, 9, 11, 13, 15, 17, 19)]
    training, increases, short = sr.solve(final, {"athletics": 1}, {"athletics": 1}, [], inc)
    assert not short
    levels = sorted(a.slot.level for a in increases)
    assert len(levels) == 3 and levels[0] >= 3 and levels[1] >= 7 and levels[2] >= 15


def test_solver_leaves_unpayable_ranks_as_shortfall():
    # Nothing to buy legendary with before 15th level.
    _, _, short = sr.solve({"athletics": 4}, {"athletics": 1}, {"athletics": 1}, [], [sr.Slot(3), sr.Slot(5), sr.Slot(7)])
    assert short == {"athletics": 1}


def test_solver_picks_the_heritage_skill_that_lets_everything_fit():
    # Two skills each need expert at 14 (pinned) and master later; the heritage's
    # chosen skill is expert at 5, so it must be the one that needs two steps.
    heritage = sr.Slot(1, "skilled-human")
    linked = sr.Slot(5, "skilled-human", pin_target=2, link=heritage)
    inc = [linked, sr.Slot(14, "skill-mastery", pin_target=2), sr.Slot(15), sr.Slot(17)]
    final = {"acrobatics": 3, "diplomacy": 2}
    training, increases, short = sr.solve(final, {}, {}, [heritage, sr.Slot(1)], inc)
    assert not short


# ------------------------------------------------------ Lores and raises


def lores(text: str) -> list[tuple]:
    return [(x["kind"], x["options"], x["steps"]) for x in fsg.parse(f"<p>{text}</p>")["lores"]]


def test_lores_are_read_with_the_steps_they_rise_by():
    text = "You become trained in Arcana and Astronomy Lore."
    assert lores(text) == [("fixed", ["Astronomy"], fsg.TRAINED)]
    assert grants(text) == [("fixed", ["arcana"], None)]
    text = "You gain the Additional Lore general feat for Warfare Lore."
    assert lores(text) == [("fixed", ["Warfare"], fsg.ADDITIONAL_LORE)]
    assert lores("You become trained in a Lore skill of your choice.") == [("free", None, fsg.TRAINED)]


def test_raises_are_read_with_their_levels():
    text = "You become an expert in Acrobatics. At 7th level, you become a master in Acrobatics."
    (found,) = fsg.parse(text)["raises"]
    assert (found["name"], found["steps"]) == ("acrobatics", ((1, 2), (7, 3)))
    assert fsg.parse("If you become an expert in Survival, you can pray.")["raises"] == []


# ------------------------------------------------- every feat in the data

_NAMED = "|".join((*fsg.SKILL_NAMES, "Lore", "skills?"))
_TRAINS = re.compile(
    r"\b[Yy]ou(?:'re| are|r? (?:also )?(?:become|gain))\b[^.;,]*\btrained (?:proficiency (?:rank )?)?in\b[^.;]*"
    rf"\b(?:{_NAMED})\b", re.IGNORECASE
)
_RAISES = re.compile(
    r"\b[Yy]ou (?:also |instead )?(?:become|gain|increase)\b[^.;]*\b(?:expert|master|legendary)\b "
    rf"(?:proficiency )?(?:rank )?(?:in|of)\b[^.;]*\b(?:{_NAMED})\b", re.IGNORECASE
)
#: Feats that mention a trained skill as a condition, for one check, or for as
#: long as an apparition is attuned (Animist Dedication), and train none.
TRAINS_NOTHING = {
    "acrobatic-performer", "ambush-tactics", "animist-dedication", "backup-runic-enhancement",
    "efficient-explorer", "haunt-ingenuity", "impossible-polymath", "inherit-the-dreaming-heirloom",
    "officers-expertise", "officers-mastery", "recognize-spell", "rune-ward", "slippery-prey", "slither",
}
#: The same for a higher rank.
RAISES_NOTHING = {"acclimated-mount", "contortionist", "punishing-shove", "vasodilation"}


def _feats(conn):
    return conn.execute("SELECT slug, description FROM entries WHERE pack = 'feats' ORDER BY slug").fetchall()


def test_every_feat_that_trains_or_raises_a_skill_is_read(conn):
    tables = {*fsg.WORDED_OTHERWISE, *fsg.TEMPORARY}
    trains, raises = [], []
    for slug, description in _feats(conn):
        text, parsed = fsg.clean(description), fsg.parse(description, slug)
        trained = parsed["grants"] + parsed["lores"]
        if _TRAINS.search(text) and not trained and not parsed["unresolved"] and slug not in tables | TRAINS_NOTHING:
            trains.append(slug)
        if (
            _RAISES.search(text) and not parsed["raises"] and not any(g["if_trained"] for g in trained)
            and slug not in tables | RAISES_NOTHING | set(fsg.CHOSEN_RAISES)
        ):
            raises.append(slug)
    assert (trains, raises) == ([], [])


def test_the_tables_name_feats_that_exist(conn):
    known = {slug for slug, _ in _feats(conn)}
    named = {*fsg.WORDED_OTHERWISE, *fsg.CHOSEN_RAISES, *fsg.RAISED_AT, *fsg.TEMPORARY}
    assert named | TRAINS_NOTHING | RAISES_NOTHING <= known


def test_no_feats_additional_lore_is_missed(conn):
    """Being in `TEMPORARY` for something else in its text excuses no feat."""
    gives = re.compile(r"\b(?:gain|and) (?:the )?Additional Lore\b")
    assert not [
        slug for slug, description in _feats(conn)
        if gives.search(fsg.clean(description)) and not fsg.parse(description, slug)["lores"]
    ]


#: Dedications that name a skill or Lore beside a rank without giving it.
NAMES_WITHOUT_GIVING = {
    "chelaxian-scion-dedication", "pirate-dedication",  # examples; any fitting Lore will do
    "draconic-acolyte-dedication",  # the skill that qualified for the feat
    "herbalist-dedication", "prophet-of-kalistrade-dedication", "verduran-shadow-dedication",  # used in its place
    "snarecrafter-dedication", "warshard-warrior-dedication",  # what a rank in it is worth
    "swashbuckler-dedication",  # one of two, the other depends on the style: any skill
    "oatia-skysage-dedication",  # "or an expert in Occultism": an increase, recorded as one
}


def test_every_skill_a_dedication_names_is_read(conn):
    """The audit above asks that something was read, this one that all was."""
    rank = re.compile(r"\b(?:trained|expert|master|legendary|Additional Lore)\b")
    condition = re.compile(r"^(?!You (?:also )?(?:become|gain)).*\b(?:already|instead|[Ii]f you)\b")
    skill = re.compile(rf"\b({'|'.join(fsg.SKILL_NAMES)})\b(?! Lore)", re.IGNORECASE)
    lore = re.compile(r"\b([A-Z][\w'-]*(?: (?:of )?[A-Z][\w'-]*)*) Lore\b")
    missed = {}
    for slug, description in _feats(conn):
        # A choice of skills to raise is only counted.
        if not slug.endswith("-dedication") or slug in fsg.CHOSEN_RAISES or slug in NAMES_WITHOUT_GIVING:
            continue
        parsed = fsg.parse(description, slug)
        read = {o.lower() for g in parsed["grants"] + parsed["lores"] for o in g["options"] or ()}
        read |= {r["name"].lower() for r in parsed["raises"]}
        for sentence in re.split(r"(?<=[.;])\s", fsg.clean(description)):
            if rank.search(sentence) and not condition.search(sentence):
                named = {n.lower() for n in skill.findall(sentence) + lore.findall(sentence)} - {"additional"}
                if named - read:
                    missed[slug] = named - read
    assert missed == {}


def test_a_dedication_with_a_lasting_and_a_daily_lore(conn):
    """Twilight Talon Dedication: Additional Lore for Espionage Lore, and
    another Lore from each daily preparations to the next."""
    document = _document([{"level": 2, "choices": [{"slot": "classFeat", "pick": "twilight-talon-dedication"}]}])
    for level, rank in ((2, 2), (3, 4), (7, 6)):
        replayed = character_replay.at_level(document, level, conn)
        assert ["Espionage", rank] in replayed["lores"]
        assert not [p for p in replayed["_derivation"]["open_skill_picks"] if "Talon" in p["source"]]


# ------------------------------------------------ two dedications, imported


@pytest.mark.parametrize("ranks, picks", [
    # One skill of Fighter's pair, both of Rogue's.
    (("acrobatics", "stealth", "thievery"), {"fighter-dedication": {"acrobatics"}, "rogue-dedication": {"stealth", "thievery"}}),
    # Rogue's free pick went to something else, and any of the free ones can be it.
    (("athletics", "stealth", "arcana"), {"fighter-dedication": {"athletics"}, "rogue-dedication": {"stealth", None}}),
])
def test_a_ranger_with_fighter_and_rogue_dedications_needs_no_skill_override(conn, ranks, picks):
    free = ("medicine", "crafting", "society", "religion")
    trained = {*ranks, *free, "nature", "survival", "intimidation"}
    export = {"success": True, "build": {
        "name": "Test", "class": "Ranger", "level": 4, "ancestry": "Human",
        "heritage": "Versatile Human", "background": "Warrior",
        "abilities": {"str": 14, "dex": 18, "con": 14, "int": 10, "wis": 14, "cha": 10, "breakdown": {}},
        # With the 3rd-level skill increase.
        "proficiencies": {s: (2 if s in trained else 0) + 2 * (s == "religion") for s in fsg.SKILL_NAMES},
        "lores": [["Warfare", 2]],
        "feats": [
            ["Fighter Dedication", None, "Archetype Feat", 2, "Free Archetype 2", "parentChoice", None],
            ["Rogue Dedication", None, "Archetype Feat", 4, "Free Archetype 4", "parentChoice", None],
        ],
    }}
    document = character_import.from_pathbuilder(export, conn)
    assert not set(document.get("proficiencyOverrides") or {}) & set(fsg.SKILL_NAMES)
    found: dict[str, set] = {}
    for entry in document["plan"]:
        for choice in entry.get("choices") or []:
            if choice["slot"] == "skillTraining" and choice.get("grantedBy"):
                pick = choice["pick"]
                found.setdefault(choice["grantedBy"], set()).update(pick if isinstance(pick, list) else [pick])
    assert found.keys() == picks.keys()
    for source, expected in picks.items():
        assert len(found[source]) == len(expected) and expected - {None} <= found[source]
    replayed = character_replay.at_level(document, 4, conn)
    assert {s: replayed["proficiencies"][s] for s in fsg.SKILL_NAMES} == export["build"]["proficiencies"]
    assert replayed["_derivation"]["open_skill_picks"] == []


@pytest.mark.parametrize("recorded", ["bardic-lore", "Bardic Lore"])
def test_a_feat_given_by_a_feat_counts_by_slug_or_name(conn, recorded):
    """An import records the feat that Natural Ambition gave by its name."""
    replayed = character_replay.at_level(
        {
            "schemaVersion": 1,
            "identity": {"name": "Test", "currentLevel": 1},
            "build": {"ancestry": "human", "background": "acolyte", "class": "bard"},
            "plan": [{"level": 1, "choices": [
                {"slot": "ancestryFeat", "pick": "natural-ambition", "parameter": recorded}
            ]}],
        },
        1, conn,
    )
    assert ["Bardic", 2] in replayed["lores"]
    assert "Natural Ambition (Bardic Lore)" in [feat[0] for feat in replayed["feats"]]
