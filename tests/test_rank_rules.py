"""Weapon and armor ranks that hang on the ranks a character has (#137): Armor
Proficiency, Sentinel Dedication and its like, Weapon Proficiency taken by one
who has martial weapons, and feats that follow the best rank with any weapon."""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import (
    build_tools, character_import, character_replay, passive_traits, rank_rules, sheet, weapon_ranks
)

GENERAL, CLASS, ANCESTRY = "generalFeat", "classFeat", "ancestryFeat"
ARMOR = ("light", "medium", "heavy")
_PACKS = "('ancestries', 'ancestry-features', 'backgrounds', 'class-features', 'classes', 'feats', 'heritages')"


def _document(cls: str, level: int, *picks: tuple, armor: str = "", weapons: tuple = (), gear=(), **build) -> dict:
    """`picks` are (level, slot, slug) and perhaps the choice made in it."""
    plan = {n: {"level": n, "choices": []} for n in range(1, level + 1)}
    for at, slot, pick, *parameter in picks:
        plan[at]["choices"].append({"slot": slot, "pick": pick, **({"parameter": parameter[0]} if parameter else {})})
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": level},
        "build": {
            "ancestry": "human", "heritage": "versatile-human", "background": "acolyte", "class": cls, **build
        },
        "plan": list(plan.values()),
        "gear": {"carried": [
            *({"item": weapon} for weapon in weapons), *([{"item": armor, "worn": True}] if armor else []), *gear
        ]},
    }


def _ranks(conn, document: dict, level: int, keys: tuple[str, ...] = ARMOR) -> tuple[int, ...]:
    ranks = character_replay.at_level(document, level, conn)["proficiencies"]
    return tuple(ranks[key] for key in keys)


# --------------------------------------------------------- the whole database

def _entries(conn, like: str):
    for row in conn.execute(
        f"SELECT id, slug, pack, description, raw_json FROM entries WHERE pack IN {_PACKS} AND raw_json LIKE ?", (like,)
    ):
        yield {**dict(row), "system": json.loads(row["raw_json"])["system"]}


def test_every_rank_that_is_a_formula_can_be_worked_out(conn):
    ranks = dict.fromkeys(
        ("unarmored", *ARMOR, "unarmed", "simple", "martial", "advanced", "fortitude", "reflex", "will"), 2
    )
    formulas = set()
    for entry in _entries(conn, "%system.proficiencies.%"):
        choice = rank_rules.choice_by_rank(entry)
        options = [str(o["value"]) for o in choice["choices"]] if choice else [""]
        found = [rule for o in options for rule in rank_rules.rank_rules(rank_rules._Source(entry, choice, o))]
        for key, _, value in found:
            assert key in ranks and rank_rules.value(value, ranks, 13), (entry["slug"], key, value)
            if not isinstance(value, int):
                formulas.add(entry["slug"])
        # None is left out for its path either, but those of single weapons
        # (`weapon_ranks`).
        for rule in entry["system"].get("rules") or []:
            if re.match(r"system\.proficiencies\.(attacks|defenses)", str(rule.get("path"))):
                key = rule["path"].split(".")[3]
                assert key in ranks or choice or weapon_ranks._PATH.fullmatch(rule["path"]), (entry["slug"], rule)
            if rule.get("key") == "MartialProficiency" and rule.get("kind") == "defense" and "value" in rule:
                assert rank_rules.value(rule["value"], ranks, 13), (entry["slug"], rule)
        # A choice by rank is known for one.
        offered = json.dumps([rule.get("choices") for rule in entry["system"].get("rules") or []])
        if re.search(r'"defense:\w+:rank:\d', offered):
            assert choice, entry["slug"]
    assert formulas >= {
        "armor-proficiency", "sentinel-dedication", "champion-dedication", "guardian-dedication", "armigers-protection",
        "harbingers-protection", "invulnerable-rager",
    }


_ARMOR = re.compile(r"\b(?:light|medium|heavy)\b[\w, ]* armor|unarmored defense")
_A_RANK = re.compile(r"\b(?:trained|training|expert|master|legendary|proficiency)\b")


def test_every_feat_that_says_it_gives_armor_is_read(conn):
    """By a rank of its own, a rule element or `FROM_TEXT`."""
    unread, read = set(), set()
    for entry in _entries(conn, "%armor%"):
        text = passive_traits._plain_text(entry["description"])
        if entry["pack"] != "feats" or not any(_ARMOR.search(t) and _A_RANK.search(t) for t in text.split(".")):
            continue
        given = set((entry["system"].get("subfeatures") or {}).get("proficiencies") or {})
        (read if given & {*ARMOR, "unarmored"} or entry["slug"] in rank_rules.FROM_TEXT or any(
            "proficiencies.defenses" in str(rule.get("path")) for rule in entry["system"].get("rules") or []
        ) else unread).add(entry["slug"])
    assert read >= {"armor-proficiency", "sentinel-dedication", "rogue-dedication", "mountain-skin", "armored-exercise"}
    assert unread <= {
        "summoner-dedication", "expert-combat-eidolon",  # the eidolon's own
        "unshaken-in-iron", "endure-deaths-touch",  # what a rank the character has does
        "armor-in-earth", "hardwood-armor", "metal-carapace", "disperse-into-petals",  # while the impulse lasts
    }


def test_every_feat_that_follows_other_weapon_ranks_is_listed(conn):
    found = {
        entry["slug"] for entry in _entries(conn, "%henever you%proficiency%")
        if entry["pack"] == "feats"
        and re.search(r"[Ww]henever you[^.]*\b(?:any weapon|weapons?)\b[^.]*you also gain that",
                      passive_traits._plain_text(entry["description"]))
        and not entry["system"].get("subfeatures", {}).get("proficiencies")
        and not any("proficiencies" in str(rule.get("path")) for rule in entry["system"].get("rules") or [])
    }
    assert found == set(weapon_ranks.FOLLOWS_HIGHEST)
    named = {w for weapons in weapon_ranks.FOLLOWS_HIGHEST.values() if isinstance(weapons, tuple) for w in weapons}
    marks = ",".join("?" for _ in named)
    assert named == {row["slug"] for row in conn.execute(
        f"SELECT slug FROM entries WHERE type = 'weapon' AND slug IN ({marks})", sorted(named)
    )}


# --------------------------------------------------------------------- armor

@pytest.mark.parametrize("level, pick, rank, ac", [
    (5, None, 0, 11),
    (5, (3, GENERAL, "armor-proficiency"), 2, 18),
    (13, (3, GENERAL, "armor-proficiency"), 4, 28),
    (5, (2, CLASS, "sentinel-dedication"), 2, 18),
    (5, (4, CLASS, "armigers-protection"), 2, 18),
    (13, (2, CLASS, "champion-dedication"), 4, 28),
    (13, (2, CLASS, "guardian-dedication"), 4, 28),
])
def test_a_wizard_in_leather_armor(conn, level, pick, rank, ac):
    """The table of the issue."""
    document = _document("wizard", level, *([pick] if pick else []), armor="leather-armor")
    assert _ranks(conn, document, level, ("light",)) == (rank,)
    derived = build_tools.calculate_derived_stats(document)
    assert (derived["armor_rank"], derived["ac"]) == (rank, ac)


@pytest.mark.parametrize("cls, picks, build, by_level", [
    # "Each time, you become trained in the next type of armor."
    ("wizard", [(level, GENERAL, "armor-proficiency") for level in (3, 7, 11)],
     {}, {1: (0, 0, 0), 3: (2, 0, 0), 7: (2, 2, 0), 12: (2, 2, 2), 13: (4, 4, 4)}),
    # Taken from 13th level on it makes an expert at once.
    ("wizard", [(15, GENERAL, "armor-proficiency")], {}, {13: (0, 0, 0), 15: (4, 0, 0)}),
    # The class's own rank overtakes the feat's, for light armor only.
    ("rogue", [(3, GENERAL, "armor-proficiency")], {}, {2: (2, 0, 0), 3: (2, 2, 0), 13: (4, 4, 0), 19: (6, 4, 0)}),
    # A dedication's follows "any type of armor" instead.
    ("rogue", [(2, CLASS, "sentinel-dedication")], {}, {2: (2, 2, 0), 13: (4, 4, 0), 19: (6, 6, 0)}),
    ("druid", [(2, CLASS, "sentinel-dedication")], {}, {1: (2, 2, 0), 2: (2, 2, 2), 13: (4, 4, 4)}),
    ("druid", [(14, CLASS, "sentinel-dedication")], {}, {13: (4, 4, 0), 14: (4, 4, 4)}),
    # Expert from the unarmored rank only at 13th level, though a monk has it at 1st, and no more than expert.
    ("monk", [(2, CLASS, "guardian-dedication")], {}, {12: (2, 2, 0), 13: (4, 4, 0), 17: (4, 4, 0)}),
    # The order they are taken in decides what each gives.
    ("wizard", [(2, CLASS, "sentinel-dedication"), (3, GENERAL, "armor-proficiency")], {},
     {2: (2, 2, 0), 3: (2, 2, 2)}),
    ("wizard", [(1, GENERAL, "armor-proficiency"), (2, CLASS, "sentinel-dedication")], {},
     {1: (2, 0, 0), 2: (2, 2, 0)}),
    # What the subclass gives comes first.
    ("cleric", [(1, GENERAL, "armor-proficiency")], {"subclasses": {"cleric-doctrine": "warpriest"}}, {1: (2, 2, 2)}),
    # From a feat that gives another, and from a heritage.
    ("wizard", [(1, ANCESTRY, "general-training", "armor-proficiency"), (3, GENERAL, "armor-proficiency")], {},
     {1: (2, 0, 0), 3: (2, 2, 0)}),
    ("wizard", [(3, GENERAL, "armor-proficiency")], {"heritage": "cataphract-fleshwarp"}, {1: (2, 0, 0), 3: (2, 2, 0)}),
    # Formulas, conditions and text of other feats.
    ("barbarian", [(8, CLASS, "invulnerable-rager")], {}, {7: (2, 2, 0), 8: (2, 2, 2), 13: (4, 4, 4), 19: (6, 6, 6)}),
    ("wizard", [(12, CLASS, "signifer-armor-expertise")], {}, {12: (0, 0, 0), 13: (0, 4, 4)}),
    ("rogue", [(12, CLASS, "armored-exercise")], {}, {11: (2, 0, 0), 12: (4, 0, 0)}),
])
def test_armor_ranks_by_level(conn, cls, picks, build, by_level):
    document = _document(cls, max(by_level), *picks, **build)
    assert {level: _ranks(conn, document, level) for level in by_level} == by_level


def test_armor_trained_by_name(conn, tmp_path):
    """"If you were already trained in light armor and medium armor, you gain
    training in Hellknight Half Plate and Hellknight Plate" (Armiger's Protection)."""
    def stats(cls: str, armor: str) -> tuple[int, dict]:
        document = _document(cls, 5, (4, CLASS, "armigers-protection"), armor=armor)
        return build_tools.calculate_derived_stats(document)["armor_rank"], document

    rank, document = stats("druid", "hellknight-plate")
    assert rank == 2 and _ranks(conn, document, 5) == (2, 2, 0)
    assert stats("druid", "full-plate")[0] == 0
    assert stats("wizard", "hellknight-breastplate")[0] == 2
    assert stats("wizard", "breastplate")[0] == stats("wizard", "hellknight-plate")[0] == 0
    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(document, str(out))
    assert re.search(r"<b>Hellknight Plate</b><span[^>]*> &middot; Trained \(\+7\)", out.read_text(encoding="utf-8"))


def test_an_override_for_the_same_rank_raises_nothing_more(conn):
    """What a file had to record before the feat was worked out."""
    document = _document("wizard", 5, (3, GENERAL, "armor-proficiency"))
    document["proficiencyOverrides"] = {"light": {"rank": "trained", "source": "armor-proficiency", "level": 3}}
    state = character_replay.at_level(document, 5, conn)
    assert [state["proficiencies"][key] for key in ARMOR] == [2, 0, 0]
    assert state["_derivation"]["redundant_overrides"] == ["light"]


def test_prerequisites_and_validation_see_the_rank(conn):
    sentinel = _document("druid", 13, (2, CLASS, "sentinel-dedication"))
    feat = conn.execute("SELECT id FROM entries WHERE slug = 'golden-legionnaire-dedication'").fetchone()["id"]
    for document, met in ((_document("druid", 13), False), (sentinel, True)):
        checks = {c["raw_text"]: c["satisfied"] for c in build_tools.check_prerequisite(document, feat)["checks"]}
        assert checks["trained in heavy armor"] is met

    build = character_import.to_pathbuilder(sentinel, 13, conn)["build"]
    lower = "'heavy' proficiency should be at least expert"
    assert not [w for w in build_tools.validate_build(build)["warnings"] if "proficiency should be" in w]
    build["proficiencies"]["heavy"] = 2
    assert [w for w in build_tools.validate_build(build)["warnings"] if w.startswith(lower)]


# ------------------------------------------------------------------- weapons

WAR_AXE = "Dwarven War Axe"


@pytest.mark.parametrize("cls, picks, by_level", [
    # "If you were already trained in all martial weapons, you become trained in
    # one advanced weapon of your choice. If you are at least 11th level, you
    # also become an expert in these weapons."
    ("rogue", [(3, GENERAL, "weapon-proficiency", "dwarven-war-axe")], {2: (2, 0), 3: (2, 2), 10: (4, 2), 11: (4, 4)}),
    ("wizard", [(3, GENERAL, "weapon-proficiency"), (7, GENERAL, "weapon-proficiency", "dwarven-war-axe")],
     {2: (0, 0), 3: (2, 0), 7: (2, 2), 11: (4, 4)}),
    # The martial weapons are Fighter Dedication's, so the feat makes no expert in them.
    ("wizard", [(2, CLASS, "fighter-dedication"), (3, GENERAL, "weapon-proficiency", "dwarven-war-axe")],
     {3: (2, 2), 11: (2, 4)}),
])
def test_weapon_proficiency(conn, cls, picks, by_level):
    document = _document(cls, max(by_level), *picks, weapons=("dwarven-war-axe", "butterfly-sword"))
    for level, (martial, axe) in by_level.items():
        state = character_replay.at_level(document, level, conn)
        with_weapons = build_tools.calculate_derived_stats(state)["weapon_ranks"]
        assert (state["proficiencies"]["martial"], with_weapons[WAR_AXE]) == (martial, axe), level
        assert with_weapons["Butterfly Sword"] == 0


def test_sixth_pillar_dedication(conn):
    """"If your proficiency rank in spell attacks is at least expert, your
    proficiency rank in unarmed attacks improves to expert", and the reverse,
    which has no place of its own."""
    def state(cls: str, *picks) -> tuple[int, bool]:
        found = character_replay.at_level(_document(cls, 10, *picks), 10, conn)
        notes = found["_derivation"]["notes"]
        return found["proficiencies"]["unarmed"], any(n.startswith("Sixth Pillar Dedication") for n in notes)

    pick = (10, CLASS, "sixth-pillar-dedication")
    assert (state("wizard"), state("wizard", pick)) == ((2, False), (4, False))
    assert state("monk", pick) == (4, True)


def test_an_advanced_weapon_not_recorded_is_asked_for(conn):
    def notes(*picks) -> list[str]:
        state = character_replay.at_level(_document("wizard", 7, *picks, weapons=("dwarven-war-axe",)), 7, conn)
        return [n for n in state["_derivation"]["notes"] if n.startswith("Weapon Proficiency")]

    once, again = (3, GENERAL, "weapon-proficiency"), (7, GENERAL, "weapon-proficiency")
    assert notes(once) == []  # it gave the martial weapons
    (note,) = notes(once, again)
    assert WAR_AXE in note and "`parameter`" in note
    assert notes(once, (*again, "dwarven-war-axe")) == []


@pytest.mark.parametrize("cls, picks, weapon, by_level", [
    # "Whenever your proficiency in any weapon increases to expert or beyond, you
    # also gain that new proficiency with sawtooth sabers": a fighter's one group.
    ("fighter", [(2, CLASS, "red-mantis-assassin-dedication")], "sawtooth-saber", {1: 2, 2: 4, 5: 6, 13: 8}),
    ("rogue", [(4, CLASS, "butterfly-blade-dedication")], "butterfly-sword", {3: 0, 4: 0, 5: 4, 13: 6}),
    ("druid", [(4, CLASS, "lions-might")], "sun-sling", {4: 0, 11: 4}),
    ("druid", [(10, CLASS, "martial-exercise", "sword")], "longsword", {10: 0, 11: 4}),
    ("druid", [(10, CLASS, "martial-exercise", "axe")], "longsword", {11: 0}),
    ("fighter", [(1, ANCESTRY, "unconventional-weaponry", "katana"), (13, ANCESTRY, "unconventional-expertise")],
     "katana", {5: 4, 12: 4, 13: 8}),
])
def test_feats_that_follow_the_highest_rank(conn, cls, picks, weapon, by_level):
    document = _document(cls, max(by_level), *picks, weapons=(weapon,))
    for level, rank in by_level.items():
        state = character_replay.at_level(document, level, conn)
        assert list(build_tools.calculate_derived_stats(state)["weapon_ranks"].values()) == [rank], level


@pytest.mark.parametrize("source, picks, gear", [
    ("Martial Experience", [(5, GENERAL, "martial-experience")], []),
    ("Warrior's Training Ring", [], [{"item": "warriors-training-ring", "invested": True}]),
])
def test_level_as_the_bonus_with_untrained_weapons(conn, tmp_path, source, picks, gear):
    def attacks(document: dict) -> list[str]:
        out = tmp_path / "sheet.html"
        sheet.render_character_sheet(document, str(out))
        return re.findall(r'<td class="r bn">([+-]\d+)</td>', out.read_text(encoding="utf-8"))

    weapons = ("longsword", "mace")
    document = _document("wizard", 7, *picks, weapons=weapons, gear=gear)
    derived = build_tools.calculate_derived_stats(document)
    assert derived["untrained_weapon_proficiency"] == {"source": source, "value": 7}
    assert derived["weapon_ranks"]["Longsword"] == 0
    # The last is the fist, which isn't a weapon.
    assert attacks(document) == ["+7", "+9", "+9"]
    plain = _document("wizard", 7, weapons=weapons, gear=[{**item, "invested": False} for item in gear])
    assert "untrained_weapon_proficiency" not in build_tools.calculate_derived_stats(plain)
    assert attacks(plain) == ["+0", "+9", "+9"]
    without_level = build_tools.calculate_derived_stats(document, ["proficiency-without-level"])
    assert "untrained_weapon_proficiency" not in without_level
    assert [n for n in without_level["statistic_bonuses"]["not_counted"] if n.startswith(source) and "-2" in n]


def test_martial_experience_trains_in_all_weapons_at_11th_level(conn):
    document = _document("wizard", 11, (5, GENERAL, "martial-experience"), weapons=("longsword", "dwarven-war-axe"))
    derived = build_tools.calculate_derived_stats(document)
    assert derived["weapon_ranks"] == {"Longsword": 2, WAR_AXE: 2}
    assert "untrained_weapon_proficiency" not in derived


# ------------------------------------------------------------------- exports

@pytest.mark.parametrize("document", [
    _document("wizard", 13, (1, ANCESTRY, "general-training", "armor-proficiency"), (2, CLASS, "sentinel-dedication"),
              (3, GENERAL, "armor-proficiency"), armor="full-plate"),
    _document("druid", 13, (4, CLASS, "armigers-protection"), armor="hellknight-plate"),
    _document("wizard", 11, (3, GENERAL, "weapon-proficiency"), (7, GENERAL, "weapon-proficiency", "dwarven-war-axe"),
              weapons=("dwarven-war-axe",)),
    _document("fighter", 5, (2, CLASS, "red-mantis-assassin-dedication"), weapons=("sawtooth-saber",)),
], ids=["armor", "armor by name", "advanced weapon", "highest rank"])
def test_a_pathbuilder_trip_keeps_the_ranks(conn, document):
    level = document["identity"]["currentLevel"]
    export = character_import.to_pathbuilder(document, level, conn)
    back = character_import.from_pathbuilder(export, conn)
    assert "proficiencyOverrides" not in back
    assert "weapon_rank_shortfall" not in back["_import"]
    ours, exported, theirs = (
        build_tools.calculate_derived_stats(c)
        for c in (document, export["build"], character_replay.at_level(back, level, conn))
    )
    for key in ("ac", "armor_rank", "weapon_ranks"):
        assert ours[key] == exported[key] == theirs[key]
