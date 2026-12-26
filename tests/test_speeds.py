"""Every Speed a character has, and what changes it (#94).

The rules data says what each entry gives, so the audits at the end go through
all of it: a Speed rule in a shape `speeds` doesn't read has to fail here rather
than be left out of a total without a word.
"""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import (
    build_tools, character_import, character_replay, passive_traits, sheet, speeds, statistic_bonuses,
)

PLATE = {"name": "Full Plate", "worn": True, "prof": "heavy", "pot": 0, "res": "", "runes": []}


def _character(*feats: str | list, strength: int = 10, **more) -> dict:
    return {
        "name": "Runner", "class": "Fighter", "ancestry": "Orc", "level": 20,
        "abilities": {"str": strength, "dex": 10, "con": 10, "int": 10, "wis": 10, "cha": 10},
        "proficiencies": {"athletics": 8},
        "feats": [f if isinstance(f, list) else [f, None, "Class Feat", 1] for f in feats],
        "armor": [], "weapons": [], "equipment": [], **more,
    }


def _stats(*feats, **more) -> dict:
    return build_tools.calculate_derived_stats(_character(*feats, **more))


def _speeds(*feats, **more) -> dict[str, int]:
    return {kind: speed["total"] for kind, speed in _stats(*feats, **more)["speeds"].items()}


def _land(*feats, **more) -> int:
    return _speeds(*feats, **more)["land"]


def _notes(*feats, **more) -> list[str]:
    return [n for n in _stats(*feats, **more)["statistic_bonuses"]["not_counted"] if "Speed" in n]


def _invested(*items: str) -> list:
    return [[item, 1, "Invested"] for item in items]


def _document(level: int = 7, cls: str = "fighter", heritage=None, ancestry="orc", feats=(), carried=()) -> dict:
    choices = [f if isinstance(f, dict) else {"slot": "classFeat", "pick": f} for f in feats]
    return {
        "schemaVersion": 1,
        "identity": {"name": "Runner", "currentLevel": level},
        "build": {"ancestry": ancestry, "background": "acolyte", "class": cls, "heritage": heritage},
        "plan": [{"level": 1, "choices": choices}, *({"level": n} for n in range(2, level + 1))],
        "gear": {"carried": list(carried)},
    }


# ----------------------------------------------------------- bonuses to a Speed

@pytest.mark.parametrize("feat, change", [
    ("Fleet", 5), ("Monk Moves", 10), ("Scout's Speed", 10), ("Reinforced Skeleton", 5),
    ("Zombie Dedication", -5), ("Swashbuckler's Speed", 5), ("Timewracked Dedication", 5),
])
def test_a_feats_change_is_in_the_speed(conn, feat, change):
    assert _land(feat) == 25 + change
    assert _stats(feat)["statistic_bonuses"]["counted"]["speed"][0]["source"] == feat


def test_untyped_bonuses_stack_and_typed_ones_do_not(conn):
    assert _land("Fleet", "Scout's Speed") == 40
    assert _land("Scout's Speed", "Reinforced Skeleton") == 35  # both status
    # An item bonus and a status bonus are two types.
    boots = {"equipment": _invested("Boots of Bounding")}
    assert _land("Fleet", "Scout's Speed", **boots) == 45
    assert _land(equipment=_invested("Boots of Bounding", "Boots of Bounding (Greater)")) == 35


def test_an_ancestry_feat_that_is_not_cumulative(conn):
    """Nimble Hooves: "isn't cumulative with any Speed increase from other
    ancestry feats". Fleet is a general feat."""
    assert _land("Nimble Elf", "Nimble Hooves") == 30
    assert _land("Nimble Elf", "Nimble Hooves", "Fleet") == 35


def test_monk_moves_needs_no_armor(conn):
    """Its text says so and its rule element doesn't."""
    assert _land("Monk Moves", armor=[{**PLATE, "name": "Leather Armor"}]) == 25
    assert _land("Monk Moves", armor=[{**PLATE, "name": "Explorer's Clothing"}]) == 35
    # Pathbuilder keeps shields in the same list.
    assert _land("Monk Moves", armor=[{**PLATE, "name": "Steel Shield", "prof": "shield"}]) == 35


@pytest.mark.parametrize("name, more, expected", [
    ("Expeditious Advance", {}, 35),
    ("Expeditious Advance", {"armor": [{**PLATE, "name": "Leather Armor"}]}, 35),
    ("Expeditious Advance", {"armor": [PLATE]}, 15),
])
def test_a_condition_on_the_armor_is_settled(conn, name, more, expected):
    assert _land(name, **more) == expected


@pytest.mark.parametrize("cls, level, land, note", [
    ("barbarian", 5, 30, "Furious Footfalls: raises its own bonus to Speed to +10, only when self:effect:rage"),
    ("swashbuckler", 1, 25, "Stylish Combatant: +5 status bonus to all Speeds, only when self:effect:panache"),
    ("swashbuckler", 19, 40,
     "Vivacious Speed: raises Stylish Combatant's bonus to all Speeds to +30, only when self:effect:panache"),
    ("monk", 19, 55, None),
])
def test_a_class_features_bonus(conn, cls, level, land, note):
    stats = build_tools.calculate_derived_stats(character_replay.at_level(_document(level, cls), level, conn))
    assert stats["speeds"]["land"]["total"] == land
    assert [n for n in stats["statistic_bonuses"]["not_counted"] if "Speed" in n] == ([note] if note else [])


def test_what_depends_on_something_is_reported_and_not_counted(conn):
    for feat, note in (
        ("Swashbuckler's Speed", "Swashbuckler's Speed: +10 status bonus to all Speeds, only when self:effect:panache"),
        ("Raging Athlete", "Raging Athlete: climb Speed of 25 feet, only when self:effect:rage"),
        ("War Conditioning", "War Conditioning: climb or swim Speed of 20 feet, by a choice that isn't recorded"),
        ("Werecreature Dedication",
         "Werecreature Dedication: land, swim, fly Speeds that depend on a form or a choice"),
    ):
        assert note in _notes(feat)
    assert _notes(equipment=[["Tower Shield", 1]]) == ["Tower Shield: -5 penalty to all Speeds, only while held"]
    assert _speeds("Raging Athlete") == {"land": 25}


def test_an_animals_horseshoes_do_not_shoe_the_character(conn):
    assert _land(equipment=_invested("Alacritous Horseshoes")) == 25


# ---------------------------------------------------------- what armor takes off

@pytest.mark.parametrize("strength, expected", [(10, 15), (18, 20)])
def test_worn_armors_penalty(conn, strength, expected):
    """Player Core pg. 271: 5 feet less for a Strength that meets the armor's."""
    assert _land(strength=strength, armor=[PLATE]) == expected
    assert _land(strength=strength, armor=[{**PLATE, "worn": False}]) == 25


def test_armor_slows_every_kind_of_movement_to_no_less_than_5_feet(conn):
    assert _speeds("Climbing Claws", "Azure Fins", armor=[PLATE]) == {"land": 15, "climb": 5, "swim": 15}


def test_feats_against_the_penalty(conn):
    assert _land("Unburdened Iron", armor=[PLATE]) == 25
    assert _land("Hellknight Mobility", strength=18, armor=[PLATE]) == 25
    assert _land("Hellknight Mobility", armor=[PLATE]) == 15


def test_the_swarmsuits_penalty_counts_once(conn):
    """"a Speed penalty of -5 feet regardless of your Strength"."""
    assert _land(strength=18, armor=[{**PLATE, "name": "Swarmsuit"}]) == 20


# ---------------------------------------------------------- kinds of movement

@pytest.mark.parametrize("more, expected", [
    ({"heritage": "Fodder Skeleton", "ancestry": "Skeleton"}, {"land": 30}),
    ({"heritage": "Seaweed Leshy", "ancestry": "Leshy"}, {"land": 20, "swim": 20}),
    ({"heritage": "Mistbreath Azarketi", "ancestry": "Azarketi"}, {"land": 25, "swim": 15}),
    ({"heritage": "Climbing Animal", "ancestry": "Awakened Animal"}, {"land": 20, "climb": 20}),
    ({"equipment": _invested("Starfaring Cloak")}, {"land": 35, "fly": 35}),
    ({"equipment": _invested("Ring of Climbing")}, {"land": 25, "climb": 12}),
])
def test_a_heritage_or_an_item_gives_a_speed(conn, more, expected):
    assert _speeds(**more) == expected


def test_a_bonus_in_the_land_speed_is_not_added_again(conn):
    """The Soaring rune: "if your fly Speed is based on your land Speed and you
    already have an item bonus to your land Speed, these bonuses aren't
    cumulative"."""
    assert _speeds("Azure Fins", "Reinforced Skeleton") == {"land": 30, "swim": 30}
    soaring = {**PLATE, "name": "Leather Armor", "runes": ["soaring"]}
    assert _speeds("Celestial Form", armor=[soaring])["fly"] == 35
    assert _speeds("Celestial Form", armor=[soaring], equipment=_invested("Boots of Bounding")) == {
        "land": 30, "fly": 35,
    }
    assert _speeds("Full Flight", "Reinforced Skeleton")["fly"] == 30


def test_a_bonus_for_a_swim_speed_the_character_already_has(conn):
    assert _speeds("Like a Fish in Water")["swim"] == 15
    assert _speeds("Like a Fish in Water", heritage="Aquatic Elf")["swim"] == 35
    assert "swim" not in _speeds("Fast Swimmer")


def test_a_recorded_choice_decides(conn):
    for row in (["War Conditioning", "Climb", "Ancestry Feat", 1], ["War Conditioning (climb)", None, "Ancestry Feat", 1]):
        assert _speeds(row) == {"land": 25, "climb": 20}
    assert _speeds(["Bloodline Mutation", "Fly", "Class Feat", 18])["fly"] == 25


def test_taking_a_feat_twice(conn):
    twice = [["Fully Flighted", None, "Ancestry Feat", level] for level in (9, 13)]
    assert (_speeds(twice[0])["fly"], _speeds(*twice)["fly"]) == (25, 35)


def test_a_prerequisite_counts_the_same_speeds(conn):
    def held(**more):
        return passive_traits.derive(conn, _character("Azure Fins", **more))["speeds"]

    assert held() == {"swim": 25}
    # From a land Speed that nothing gives.
    assert held(ancestry=None) == {"swim": 0}


# ------------------------------------------------- stated in a Pathbuilder export

@pytest.mark.parametrize("attributes, feats, more, total", [
    ({"speed": 25, "speedBonus": 5}, ["Fleet"], {}, 30),
    # Fleet and full plate: a real export has 0 for the two of them.
    ({"speed": 25, "speedBonus": 0}, ["Fleet"], {"armor": [PLATE], "strength": 18}, 25),
    # Written before the armor's penalty and `speedBonus` were.
    ({"speed": 30, "speedBonus": 0}, ["Fleet"], {}, 30),
    ({"speed": 30, "speedBonus": 0}, ["Fleet"], {"armor": [PLATE], "strength": 18}, 25),
    ({"speed": 25, "speedBonus": 0}, ["Zombie Dedication"], {}, 20),
    # More than anything in the record gives.
    ({"speed": 25, "speedBonus": 15}, ["Fleet"], {}, 40),
    ({"speed": 35}, [], {"ancestry": "Homebrew"}, 35),
    ({}, [], {"ancestry": "Homebrew"}, 25),
])
def test_a_stated_bonus_is_not_added_to_its_own_source(conn, attributes, feats, more, total):
    assert _land(*feats, attributes=attributes, **more) == total


def test_a_stated_speed_that_disagrees_is_explained(conn):
    stats = _stats("Fleet", attributes={"speed": 25, "speedBonus": 15})
    assert stats["statistic_bonuses"]["counted"]["speed"][-1] == {
        "source": "stated in the record, from no source found in it", "type": "untyped", "value": 10,
    }
    assert _notes("Fleet", "Scout's Speed", attributes={"speed": 25, "speedBonus": 5}) == [
        "The record states a Speed of 30 feet; its own ancestry, feats, items and armor give 40"
    ]


def test_a_document_its_export_and_its_sheet_agree(conn, tmp_path):
    document = _document(
        feats=[{"slot": "generalFeat", "pick": "fleet"}, "monk-moves", "azure-fins"],
        carried=[{"item": "full-plate", "worn": True}, {"item": "boots-of-bounding", "invested": True}],
    )
    state = character_replay.at_level(document, 7, conn)
    assert state["attributes"]["speed"] == 25  # 25, Fleet and the boots, less 10 for the armor
    speeds_of = build_tools.calculate_derived_stats(state)["speeds"]
    assert {k: v["total"] for k, v in speeds_of.items()} == {"land": 25, "swim": 25}
    assert state["_derivation"]["speeds"] == speeds_of

    export = character_import.to_pathbuilder(document, 7, conn)
    assert (export["build"]["attributes"]["speed"], export["build"]["attributes"]["speedBonus"]) == (25, 0)
    assert build_tools.calculate_derived_stats(export["build"])["speeds"] == speeds_of
    assert "speed_mismatch" not in character_import.from_pathbuilder(export, conn)["_import"]

    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(document, str(out))
    page = " ".join(out.read_text(encoding="utf-8").split())
    assert "Medium &middot; 25 ft.<br>swim 25 ft.</div>" in page
    assert "Speed -10 untyped (Full Plate), +5 untyped (Fleet), +5 item (Boots of Bounding)" in page


def test_an_export_splits_the_speed_as_pathbuilder_does(conn):
    document = _document(feats=[{"slot": "generalFeat", "pick": "fleet"}], ancestry="elf")
    export = character_import.to_pathbuilder(document, 7, conn)
    assert (export["build"]["attributes"]["speed"], export["build"]["attributes"]["speedBonus"]) == (30, 5)
    export["build"]["attributes"]["speedBonus"] = 20
    assert character_import.from_pathbuilder(export, conn)["_import"]["speed_mismatch"].startswith(
        "The export has a Speed of 50 feet where the plan gives 35."
    )


# ------------------------------------------------------------------- the audits

_PACKS = ("ancestries", "ancestry-features", "backgrounds", "class-features", "classes", "equipment", "feats", "heritages")
_NAMES_A_SPEED = re.compile(r"\b(?:speeds?|climb|swim|fly|burrow)\b")

#: Rules that name a Speed and are deliberately not read, by what they are on.
_NOT_READ = {
    # Overland travel only.
    ("FlatModifier", "travel-speed"), ("AdjustModifier", "travel-speed"),
    # Heavy Construction's power suit, for a Strength under +3.
    ("ItemAlteration", "speed-penalty"),
}
#: Entries that change nothing for the human in full health made below, and why.
_NO_CHANGE = {
    "alacritous-horseshoes", "alacritous-horseshoes-greater",  # an animal's
    "fast-swimmer", "home-in-the-deep", "soaring",  # to a Speed that something else has to give
    "geckos-grip", "swift-waters", "waterweave-tripkee",  # with a certain heritage
    "hellknight-mobility", "unburdened-iron",  # in armor
    "land-legs", "strong-tail", "flying-animal",  # slower than a human's 25 feet
}


def _entries(conn):
    marks = ",".join("?" for _ in _PACKS)
    for row in conn.execute(
        f"SELECT id, pack, type, name, slug, raw_json FROM entries WHERE pack IN ({marks}) ORDER BY pack, slug", _PACKS
    ):
        yield {**dict(row), "system": json.loads(row["raw_json"]).get("system") or {}}


def _with(entry: dict) -> dict:
    """A human who has one entry and nothing else."""
    name, more = entry["name"], {"ancestry": "Human", "class": None}
    if entry["type"] == "armor":
        more["armor"] = [{"name": name, "worn": True}]
    elif entry["pack"] == "equipment":
        more["equipment"] = _invested(name)
    elif entry["pack"] in ("ancestries", "heritages"):
        more[{"ancestries": "ancestry", "heritages": "heritage"}[entry["pack"]]] = name
    elif entry["pack"] != "feats":
        more["specials"] = [name]
    return _character(*([name] if entry["pack"] == "feats" else []), **more)


def test_every_rule_on_a_speed_is_of_a_shape_that_is_read(conn):
    unknown, read = set(), 0
    totals = dict.fromkeys(statistic_bonuses.SPEEDS, 25)
    for entry in _entries(conn):
        handled = speeds.speed_rules(entry)
        for rule in entry["system"].get("rules") or []:
            on = statistic_bonuses.listed(rule.get("selector") or rule.get("selectors") or rule.get("property"))
            on += [rule["path"]] if isinstance(rule.get("path"), str) and "deviant" not in rule["path"] else []
            if rule["key"] != "BaseSpeed" and not any(_NAMES_A_SPEED.search(str(s)) for s in on):
                continue
            if any((rule["key"], s) in _NOT_READ for s in on) or rule.get("predicate") == speeds._PENALTY_AGAIN:
                continue
            read += 1
            where = (entry["slug"], rule["key"], str(on))
            if rule["key"] not in ("BaseSpeed", "FlatModifier", "AdjustModifier"):
                unknown.add(where)
            elif rule["key"] == "BaseSpeed":
                kinds, _ = speeds._kinds(entry, rule, set())
                if not kinds or speeds._feet(rule.get("value"), 10, totals) is None:
                    unknown.add(where)
            else:
                # All on Speeds, or it would be left out of the other statistics.
                known = [statistic_bonuses.statistics_of([s]) for s in on]
                if not all(k and set(k) <= set(statistic_bonuses.SPEEDS.values()) for k in known):
                    unknown.add(where)
                if not rule.get("suppress") and statistic_bonuses.amount(rule.get("value"), 10) is None:
                    unknown.add(where)
            if rule["key"] == "AdjustModifier" and rule.get("mode") not in ("upgrade", "add") and not rule.get("suppress"):
                unknown.add(where)
            # One without the slug of a bonus is about no bonus in particular.
            if rule["key"] == "AdjustModifier" and not rule.get("slug") and entry["slug"] != "unburdened-iron":
                unknown.add(where)
        assert not handled or all("key" in rule for rule in handled)
    assert unknown == set()
    assert read > 200


def test_every_entry_with_a_speed_rule_is_counted_or_reported(conn):
    silent, checked = set(), 0
    for entry in _entries(conn):
        if not speeds.speed_rules(entry):
            continue
        checked += 1
        found = speeds.derive(conn, _with(entry))
        said = {s.source for s in found.found.values()} | {b.source for s in found.found.values() for b in s.counted}
        if entry["name"] not in said | {note.partition(": ")[0] for note in found.not_counted}:
            silent.add(entry["slug"])
    assert silent <= _NO_CHANGE
    assert checked > 150


def test_a_bonus_the_text_makes_conditional_is_conditional(conn):
    """Rule elements without a condition whose text has one, against
    CONDITIONS and NOT_CUMULATIVE."""
    limited = re.compile(r"when you're not wearing armor|whenever you are flying via magic|If you already ha(?:ve|d) a swim"
                         r"[^.]* increase|While using the chair")
    conditional, separate = set(), set()
    for entry in _entries(conn):
        if not any(r["key"] in ("BaseSpeed", "FlatModifier") for r in speeds.speed_rules(entry)):
            continue
        plain = {**entry, "slug": "", "id": ""}
        if all(r.get("predicate") for r in speeds.speed_rules(plain)):
            continue
        text = " ".join(re.sub(r"<[^>]+>", " ", (entry["system"].get("description") or {}).get("value") or "").split())
        if re.search(limited, text.replace("’", "'")):
            conditional.add(entry["slug"])
        if re.search(r"isn't cumulative with any Speed increase", text.replace("’", "'")):
            separate.add(entry["slug"])
    # The rest are worded in ways of their own.
    others = {"arcane-locomotion", "soaring-wings-major", "amphibious-chair", "sink-and-swim"}
    assert conditional - others == set(speeds.CONDITIONS) - others
    assert separate == speeds.NOT_CUMULATIVE


def test_plain_speeds_in_the_text_only_are_listed(conn):
    """Passive feats, heritages and features whose text just gives a Speed and
    that have no rule element for it, against FROM_TEXT."""
    gives = re.compile(r"(?:^|\. )(?:You gain a (?:climb|swim|fly|burrow) Speed of \d+ feet|Your Speed increases by \d+ feet)")
    found = set()
    for entry in _entries(conn):
        if entry["pack"] == "equipment" or (entry["system"].get("actionType") or {}).get("value") not in (None, "passive"):
            continue
        text = " ".join(re.sub(r"<[^>]+>", " ", (entry["system"].get("description") or {}).get("value") or "").split())
        if gives.search(text) and not speeds.speed_rules({**entry, "slug": ""}):
            found.add(entry["slug"])
    # Powerful Tail's is its enhancement, chosen in another feat; Disperse into
    # Petals is another shape.
    assert found - {"powerful-tail", "disperse-into-petals"} == {"tree-climber-goblin", "timewracked-dedication"}


def test_every_name_in_the_tables_is_an_entry(conn):
    slugs = {row[0] for row in conn.execute("SELECT slug FROM entries")}
    assert {*speeds.CONDITIONS, *speeds.FROM_TEXT, *speeds.NOT_CUMULATIVE, *speeds._LAND_ONLY} <= slugs


def test_no_formula_is_run_as_code():
    assert speeds._feet("__import__('os')", 10, {"land": 25}) is None
    assert speeds._feet("max(20,@actor.system.movement.speeds.land.value)", 10, {"land": 15}) == 20
