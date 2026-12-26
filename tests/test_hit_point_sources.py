"""Hit Points from feats, heritages, granted feats and items (#61).

Toughness and Mountain's Stoutness used to come from a curated dict, and every
other source was missing from the total. All of them are now read from their
own rule elements, and the audits at the end hold that against every entry in
the database, so a source in a new release can't go unnoticed.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from pf2e_mcp.server import build_tools, character_import, character_replay, hit_points, sheet
from pf2e_mcp.server.passive_traits import _plain_text

RESILIENCIES = ("Barbarian", "Champion", "Exemplar", "Fighter", "Guardian", "Monk", "Ranger")


def _character(*feats, level=10, **more) -> dict:
    rows = [f if isinstance(f, list) else [f, None, "Class Feat", 1] for f in feats]
    return {"level": level, "class": "Wizard", "feats": rows, **more}


def _hp(character: dict) -> tuple[int, dict]:
    """(bonus Hit Points, `hp_bonuses`) from calculate_derived_stats."""
    character = {"attributes": {"ancestryhp": 8, "classhp": 6}, **character}
    stats = build_tools.calculate_derived_stats(character)
    return stats["hp"] - 8 - 6 * character["level"], stats["hp_bonuses"]


def _document(level: int, choices: dict[int, list[dict]], gear=(), **build) -> dict:
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test", "currentLevel": level},
        "build": {"ancestry": "human", "heritage": None, "background": "acolyte", "class": "ranger", **build},
        "plan": [{"level": n, "choices": choices.get(n, [])} for n in range(1, 21)],
        "gear": {"carried": list(gear)},
    }


# ---------------------------------------------------------------- the shapes


@pytest.mark.parametrize("feat, per_level", [
    ("Toughness", 1), ("Mountain's Stoutness", 1), ("Fey Skin", 1), ("Gremlin Hide", 1), ("Thick Skin", 1),
    ("Jotun's Heart", 1), ("Scion Transformation", 1), ("Stonebound Dedication", 1),
    ("Golem Grafter Dedication", 1), ("Strength of Eight Legions", 1), ("Ghostly Resistance", -1),
])
def test_a_per_level_feat_follows_the_level(conn, feat, per_level):
    for level in (17, 20):
        assert _hp(_character(feat, level=level)) == (
            per_level * level, {"counted": [{"source": feat, "hit_points": per_level * level}], "not_counted": []}
        )


def test_a_flat_feat_and_untyped_bonuses_add_up(conn):
    assert _hp(_character("Thick Hide Mask", level=20))[0] == 20
    assert _hp(_character("Thick Hide Mask", "Toughness", level=20))[0] == 40


def test_resiliency_counts_each_archetype_class_feat(conn):
    """A ranger with the fighter archetype: six such feats by 11th level."""
    def feat(pick, parameter=None):
        return {"slot": "archetypeFeat", "pick": pick, **({"parameter": parameter} if parameter else {})}

    document = _document(11, {
        2: [feat("fighter-dedication")],
        4: [feat("basic-maneuver", "sudden-charge")],
        6: [feat("fighter-resiliency")],
        8: [feat("advanced-maneuver", "intimidating-strike")],
        9: [feat("reactive-striker")],
        10: [feat("advanced-maneuver", "lunge")],
        12: [feat("advanced-maneuver", "furious-focus")],
    }, variantRules=["freeArchetype"])
    expected = {4: 0, 6: 9, 8: 12, 11: 18, 12: 21}
    for level, hp in expected.items():
        assert character_replay.at_level(document, level, conn)["attributes"]["bonushp"] == hp, level


@pytest.mark.parametrize("name", RESILIENCIES)
def test_every_resiliency_feat(conn, name):
    hp, sources = _hp(_character(f"{name} Dedication", f"{name} Resiliency"))
    assert (hp, sources["not_counted"]) == (6, [])


def test_resiliency_without_its_dedication_is_reported(conn):
    hp, sources = _hp(_character("Fighter Resiliency"))
    assert hp == 0 and "can't be worked out" in sources["not_counted"][0]


def test_a_worn_item(conn):
    belt = ["Belt of Good Health", 1]
    assert _hp(_character(equipment=[belt]))[0] == 4
    assert _hp(_character(equipment=[belt, belt]))[0] == 4, "the same item twice is one bonus"
    assert _hp(_character(equipment=[[*belt, "backpack"]]))[0] == 0, "stowed, not worn"


def test_an_item_with_no_rule_is_reported(conn):
    hp, sources = _hp(_character(equipment=[["The Tangled Briar", 1, "Invested"]]))
    assert hp == 0 and sources["not_counted"][0].startswith("The Tangled Briar: ")


def test_only_the_best_of_one_type_counts(conn):
    def entry(slug, value, kind=None):
        rule = {"key": "FlatModifier", "selector": ["hp"], "value": value, "type": kind}
        return {"id": slug, "name": slug, "slug": slug, "pack": "feats", "system": {"rules": [rule]}}

    entries = [
        entry("status-a", "@actor.level", "status"), entry("status-b", 3, "status"), entry("status-c", -2, "status"),
        entry("status-d", -4, "status"), entry("item", 2, "item"), entry("plain", 1), entry("other", 1),
    ]
    held = SimpleNamespace(held={e["id"]: e for e in entries}, holds=lambda p: True, unnamed_feats=[])
    found = hit_points.derive(conn, {"level": 5}, held)
    assert (found["per_level"], found["flat"]) == (1, 0)  # 5, then -4 + 2 + 1 + 1
    assert {s["source"] for s in found["counted"]} == {"status-a", "status-d", "item", "plain", "other"}


# --------------------------------------------- a feat that another one gives


@pytest.mark.parametrize("character", [
    {"background": "Shielded Fortune"},
    {"ancestry": "Automaton", "heritage": "Defensive Automaton"},
    {"feats": [["Mummy Dedication", None, "Class Feat", 2]]},
])
def test_toughness_that_comes_with_something_counts_once(conn, character):
    assert _hp({**_character(), **character})[0] == 10
    also = [*character.get("feats", []), ["Toughness", None, "Awarded Feat", 1]]
    assert _hp({**_character(), **character, "feats": also})[0] == 10


@pytest.mark.parametrize("row", [
    ["General Training (Toughness)", None, "Ancestry Feat", 1],
    ["General Training (toughness)", "for the Hit Points", "Ancestry Feat", 1],
    ["General Training", "Toughness", "Ancestry Feat", 1, "Human Feat 1", "standardChoice", None],
])
def test_a_feat_chosen_in_another_counts(conn, row):
    assert _hp(_character(row)) == (10, {"counted": [{"source": "Toughness", "hit_points": 10}], "not_counted": []})


def test_an_unnamed_choice_is_reported_only_while_it_is_open(conn):
    asks = ["General Training", None, "Ancestry Feat", 1]
    hp, sources = _hp(_character(asks))
    assert hp == 0
    assert sources["not_counted"] == [
        "General Training: the feat it gives isn't recorded; if it is Toughness, record that"
    ]
    # Named, as its choice or in a row of its own, or without a bearing on it.
    for rows in (
        [["General Training", "Fleet", "Ancestry Feat", 1]],
        [asks, ["Fleet", None, "General Feat", 1]],
        [asks, ["Toughness", None, "General Feat", 3]],
        [[*asks, "Human Feat 1", "parentChoice", None],
         ["Fleet", None, "General Feat", 1, "Human Feat 1", "childChoice", "Human Feat 1"]],
    ):
        assert _hp(_character(*rows))[1]["not_counted"] == [], rows
    # One such row answers for one choice, and a slot of its own for none.
    fleet = ["Fleet", None, "General Feat", 1]
    assert len(_hp(_character(asks, fleet, ancestry="Human", heritage="Versatile Human"))[1]["not_counted"]) == 1
    assert len(_hp(_character(asks, ["Fleet", None, "General Feat", 3]))[1]["not_counted"]) == 1


# ------------------------------------------------ what the record can't settle


def test_a_conditional_bonus_is_reported_not_applied(conn):
    hp, sources = _hp(_character("Svetocher", "Sanguine Tenacity", level=12))
    assert hp == 0 and sources["counted"] == []
    assert [n.partition(":")[0] for n in sources["not_counted"]] == ["Svetocher", "Sanguine Tenacity"]
    assert all("+12, only when" in n and "self:condition:drained" in n for n in sources["not_counted"])


def test_an_unrecorded_choice_of_hit_points_is_reported(conn):
    hp, sources = _hp(_character(ancestry="Human", heritage="Warden Human (BB)"))
    assert hp == 0 and "Warden Human (BB): +4, only when" in sources["not_counted"][0]


# ------------------------------------------------------- the ancestry's own


@pytest.mark.parametrize("ancestry, heritage, feat, hp", [
    ("orc", "hold-scarred-orc", None, 12),
    ("tripkee", "thickskin-tripkee", None, 8),
    ("centaur", "stoutheart-centaur", None, 10),
    ("goblin", "unbreakable-goblin", None, 10),
    ("goblin", "unbreakable-goblin", "unbreakable-er-goblin", 20),
    ("goblin", None, None, 6),
])
def test_what_replaces_the_ancestry_hit_points(conn, ancestry, heritage, feat, hp):
    choices = {13: [{"slot": "ancestryFeat", "pick": feat}]} if feat else {}
    build = character_replay.at_level(_document(13, choices, ancestry=ancestry, heritage=heritage), 13, conn)
    assert build["attributes"]["ancestryhp"] == hp
    # The same for a build that doesn't state it.
    stated = build_tools.calculate_derived_stats(build)["hp"]
    del build["attributes"]["ancestryhp"]
    assert build_tools.calculate_derived_stats(build)["hp"] == stated


def test_an_ancestry_amount_set_by_an_unrecorded_choice_is_reported(conn):
    build = character_replay.at_level(_document(1, {}, ancestry="awakened-animal"), 1, conn)
    assert build["attributes"]["ancestryhp"] == 6
    assert build["_derivation"]["hit_points"]["not_counted"][0].startswith("Awakened Animal: ")


# --------------------------------------------------- one total, everywhere


def _of_every_kind() -> dict:
    return _document(12, {
        1: [{"slot": "ancestryFeat", "pick": "general-training", "parameter": "toughness"}],
        2: [{"slot": "classFeat", "pick": "fighter-dedication"}],
        4: [{"slot": "classFeat", "pick": "fighter-resiliency"}],
    }, gear=[{"item": "belt-of-good-health"}])


def test_every_tool_gives_the_same_total(conn, tmp_path):
    document = _of_every_kind()
    build = character_replay.at_level(document, 12, conn)
    assert (build["attributes"]["bonushpPerLevel"], build["attributes"]["bonushp"]) == (1, 6 + 4)

    stats = build_tools.calculate_derived_stats(document)
    assert stats["hp"] == 8 + 12 * 10 + 12 + 6 + 4
    assert sum(s["hit_points"] for s in stats["hp_bonuses"]["counted"]) == 22

    export = character_import.to_pathbuilder(document, 12, conn)
    from_export = build_tools.calculate_derived_stats(export)
    assert (from_export["hp"], from_export["hp_bonuses"]) == (stats["hp"], stats["hp_bonuses"])

    imported = character_import.from_pathbuilder(export, conn)
    assert "hit_point_mismatch" not in imported["_import"]
    assert build_tools.calculate_derived_stats(imported)["hp"] == stats["hp"]

    for name, character in (("native", document), ("export", export)):
        path = tmp_path / f"{name}.html"
        sheet.render_character_sheet(character, str(path))
        html = path.read_text()
        assert re.search(rf'<div class="hpbox"><div class="v">{stats["hp"]}</div>', html)
        assert "Fighter Resiliency +6" in html


@pytest.mark.parametrize("feats, stated, expected, says", [
    (["Toughness"], {"bonushp": 0, "bonushpPerLevel": 1}, 10, None),
    (["Toughness"], {"bonushp": 10, "bonushpPerLevel": 0}, 10, None),
    (["Toughness"], {}, 10, None),
    # The export leaves out a feat it lists, or states one it doesn't name.
    (["Toughness"], {"bonushp": 0, "bonushpPerLevel": 0}, 10, "The record states +0"),
    (["General Training"], {"bonushp": 0, "bonushpPerLevel": 1}, 10, "stated in the record"),
    (["Toughness"], {"bonushp": 5, "bonushpPerLevel": 1}, 15, "stated in the record"),
])
def test_a_stated_bonus_is_never_added_to_a_derived_one(conn, feats, stated, expected, says):
    attributes = {"ancestryhp": 8, "classhp": 6, **stated}
    hp, sources = _hp(_character(*feats, attributes=attributes))
    assert hp == expected
    assert sum(s["hit_points"] for s in sources["counted"]) == expected
    if says:
        assert says in json.dumps(sources)


def _export(conn, *feats, **attributes) -> dict:
    export = character_import.to_pathbuilder(_document(5, {}), 5, conn)
    export["build"]["feats"] += feats
    export["build"]["attributes"] |= attributes
    return export


def test_import_names_the_feat_its_hit_points_give_away(conn):
    export = _export(conn, ["General Training", None, "Ancestry Feat", 1], bonushpPerLevel=1)
    document = character_import.from_pathbuilder(export, conn)
    choice = next(c for c in document["plan"][0]["choices"] if c["pick"] == "general-training")
    assert choice["parameter"] == "toughness"
    assert "general-training" in document["_import"]["inferred_feat"]
    assert "hit_point_mismatch" not in document["_import"]
    assert (
        build_tools.calculate_derived_stats(document)["hp"] == build_tools.calculate_derived_stats(export)["hp"]
    )


@pytest.mark.parametrize("feats, attributes, says", [
    ([], {"bonushpPerLevel": 1}, "5 bonus Hit Points where the plan gives 0 (no source)"),
    ([["General Training", None, "Ancestry Feat", 1]], {"bonushpPerLevel": 2}, "10 bonus Hit Points"),
    ([["Toughness", None, "General Feat", 3]], {"bonushpPerLevel": 0}, "0 bonus Hit Points where the plan gives 5"),
    ([], {"ancestryhp": 10}, "10 from the ancestry where the plan gives 8"),
])
def test_import_reports_hit_points_it_can_not_explain(conn, feats, attributes, says):
    document = character_import.from_pathbuilder(_export(conn, *feats, **attributes), conn)
    assert says in document["_import"]["hit_point_mismatch"]
    assert "inferred_feat" not in document["_import"]


def test_import_counts_the_hit_points_of_an_awarded_feat(conn):
    """One a GM awards spends no slot, so the plan has it as an `other` choice."""
    export = _export(conn, ["Toughness", None, "Awarded Feat", 3], bonushpPerLevel=1)
    document = character_import.from_pathbuilder(export, conn)
    assert "hit_point_mismatch" not in document["_import"]
    assert build_tools.calculate_derived_stats(document)["hp"] == build_tools.calculate_derived_stats(export)["hp"]


# ------------------------------------------------------------------ audits

#: Packs a character's own choices and gear come from. The rest hold effects,
#: conditions, creatures and spells, which come and go.
_PACKS = ("ancestries", "ancestry-features", "backgrounds", "boons-and-curses", "class-features", "classes",
          "equipment", "feats", "heritages", "pathfinder-society-boons")


def _entries(conn):
    marks = ",".join("?" for _ in _PACKS)
    for row in conn.execute(
        f"SELECT pack, name, slug, description, raw_json FROM entries WHERE pack IN ({marks})", _PACKS
    ):
        yield {**dict(row), "system": json.loads(row["raw_json"]).get("system") or {}}


def test_every_rule_on_hit_points_is_of_a_known_shape(conn):
    """The survey behind #61: a new entry, or a value of a new form, fails."""
    shapes: dict[str, set[str]] = {}
    ancestry: set[str] = set()
    for entry in _entries(conn):
        for rule in hit_points.hp_rules(entry):
            per_level_and_flat = hit_points.amount(rule["value"], 1)
            assert per_level_and_flat, f"{entry['name']}: {rule['value']}"
            if rule.get("predicate") and entry["slug"] not in hit_points.ALWAYS_ON:
                shape = "conditional"
            elif "Count" in str(rule["value"]):
                shape = "counted"
            else:
                shape = "per level" if per_level_and_flat[0] else "flat"
            shapes.setdefault(shape, set()).add(entry["name"])
        for rule in entry["system"].get("rules") or []:
            if rule.get("path") == "system.attributes.ancestryhp":
                assert rule["mode"] in ("override", "upgrade"), entry["name"]
                ancestry.add(entry["name"])
            # Nothing else in these packs may change the maximum.
            assert rule.get("path") not in ("system.attributes.hp.max", "system.attributes.classhp"), entry["name"]
    assert shapes["counted"] == {f"{name} Resiliency" for name in RESILIENCIES}
    assert shapes["flat"] == {"Thick Hide Mask", "Belt of Good Health"}
    assert shapes["conditional"] == {"Svetocher", "Sanguine Tenacity", "Warden Human (BB)"}
    assert len(shapes["per level"]) == 11
    assert len(ancestry) == 14


_CHANGES_HP = re.compile(
    r"(?:increases?|reduc(?:e|es|ing)) (?:your|each PC's|the character's) (?:current and )?maximum (?:number of )?"
    r"(?:Hit Points|HP) by|your maximum (?:Hit Points|HP) (?:increases?|is reduced) by"
    r"|add \d+ to your maximum Hit Points"
    r"|\d+ additional Hit Points for each|Hit Points from your ancestry|replace your ancestry Hit Points"
    r"|reduce your current and maximum",
    re.IGNORECASE,
)


def test_no_rules_text_changes_hit_points_unaccounted_for(conn):
    """The curated half: text that changes the maximum has a rule behind it, or
    is listed in TEXT_ONLY_ITEMS, and everything listed there still says so."""
    without_rule = {
        entry["slug"] for entry in _entries(conn)
        if _CHANGES_HP.search(_plain_text(entry["description"]))
        and not hit_points.hp_rules(entry)
        and not any(
            r.get("path") == "system.attributes.ancestryhp" for r in entry["system"].get("rules") or []
        )
    }
    assert without_rule == set(hit_points.TEXT_ONLY_ITEMS)


def test_the_always_on_feats_say_so(conn):
    for slug in hit_points.ALWAYS_ON:
        entry = next(e for e in _entries(conn) if e["slug"] == slug and e["pack"] == "feats")
        assert "You permanently gain" in _plain_text(entry["description"])
        toggles = [r["option"] for r in entry["system"]["rules"] if r["key"] == "RollOption" and r.get("toggleable")]
        assert [r["predicate"] for r in hit_points.hp_rules(entry)] == [toggles]


@pytest.mark.parametrize("name", RESILIENCIES)
def test_resiliency_counts_the_feats_upstream_counts(conn, name):
    """Upstream adds one to the flag in the feat's value for each class feat of
    the archetype. Counting them here gives the same with all of them taken."""
    feats = [e for e in _entries(conn) if e["pack"] == "feats"]
    resiliency = next(e for e in feats if e["name"] == f"{name} Resiliency")
    path = re.search(r"@actor\.(\S+)", hit_points.hp_rules(resiliency)[0]["value"])[1]
    counted = [e["name"] for e in feats if any(r.get("path") == path for r in e["system"].get("rules") or [])]
    dedication = f"{name} Dedication"
    counted.sort(key=lambda n: n != dedication)
    hp, _ = _hp(_character(*([n, None, "Class Feat", 2 + i] for i, n in enumerate(counted)), level=20))
    assert hp == 3 * len(counted)
