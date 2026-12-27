"""The attribute bonus of an invested apex item (#63).

Replay counted boosts only, so a character wearing one came out a modifier
short of their own Pathbuilder export. Attributes in the test names and notes
are modifiers; the numbers in `abilities` are scores, as that format has them.
"""

from __future__ import annotations

import copy
import json
import re

import pytest

from pf2e_mcp.server import apex, build_tools, character, character_import, character_replay, sheet
from pf2e_mcp.server import pf2e_math as m
from pf2e_mcp.server.passive_traits import _plain_text

ANKLETS = {"item": "anklets-of-alacrity", "invested": True}
CROWN = {"item": "crown-of-intellect", "invested": True}


def _document(*carried, level=20, class_slug="magus", key="dex", **more) -> dict:
    """Dexterity +6, Constitution and Intelligence +5, Wisdom +4 and a half-step."""
    plan = [{"level": n} for n in range(1, 21)]
    for n in (1, 5, 10, 15, 20):
        plan[n - 1]["attributeBoosts"] = {"free": ["dex", "int", "con", "wis"]}
    plan[0]["attributeBoosts"] |= {
        "ancestry": {"free": ["dex", "con"]}, "background": ["int", "dex"], "class": [key],
    }
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test", "currentLevel": level},
        "build": {"ancestry": "human", "heritage": "versatile-human", "background": "acolyte",
                  "class": class_slug, "keyAttribute": key},
        "plan": plan,
        "gear": {"carried": [dict(item) for item in carried]},
        **more,
    }


def _modifiers(document, conn, level=None) -> dict[str, int]:
    abilities = character_replay.at_level(document, level, conn)["abilities"]
    return {a: m.ability_mod(abilities[a]) for a in character.ATTRIBUTES}


def _apex(document, conn) -> tuple[dict | None, list[str]]:
    derivation = character_replay.at_level(document, None, conn)["_derivation"]
    return derivation["apex"], derivation["apex_notes"]


# ---------------------------------------------------------------- the bonus


@pytest.mark.parametrize("item, attribute, before, after", [
    (ANKLETS, "dex", 6, 7),
    ({"item": "belt-of-giant-strength", "invested": True}, "str", 0, 4),
    ({"item": "headwrap-of-wisdom", "invested": True}, "wis", 4, 5),
    ({"item": "viper-rapier", "invested": True}, "dex", 6, 7),
    # Armor is invested by being worn, as for its other bonuses.
    ({"item": "breastplate-of-the-mountain", "worn": True}, "con", 5, 6),
])
def test_an_invested_apex_item_raises_its_attribute(conn, item, attribute, before, after):
    plain = _modifiers(_document(), conn)
    assert plain[attribute] == before
    assert _modifiers(_document(item), conn) == {**plain, attribute: after}


@pytest.mark.parametrize("item", [
    {"item": "anklets-of-alacrity"}, {"item": "viper-rapier"}, {"item": "breastplate-of-the-mountain"},
])
def test_one_that_is_only_carried_does_nothing(conn, item):
    assert _modifiers(_document(item), conn) == _modifiers(_document(), conn)
    assert _apex(_document(item), conn) == (None, [])


def test_a_half_step_stays_half_a_step(conn):
    """Wisdom +4 with a boost pending becomes +5 with one pending."""
    document = _document({"item": "headwrap-of-wisdom", "invested": True})
    assert character_replay.at_level(_document(), None, conn)["abilities"]["wis"] == 19
    assert character_replay.at_level(document, None, conn)["abilities"]["wis"] == 21


def test_a_boost_builds_on_the_attribute_without_the_item(conn):
    """From +3 and from +4 the item gives +4 and +5, so a boost is never lost."""
    document = _document({"item": "headwrap-of-wisdom", "invested": True})
    assert [_modifiers(_document(), conn, n)["wis"] for n in (1, 5, 10, 15, 20)] == [1, 2, 3, 4, 4]
    assert [_modifiers(document, conn, n)["wis"] for n in (1, 5, 10, 15, 20)] == [4, 4, 4, 5, 5]


def test_gear_applies_at_every_level_like_other_item_bonuses(conn):
    build = character_replay.at_level(_document(ANKLETS), 5, conn)
    assert build["_derivation"]["apex"]["item"] == "Anklets of Alacrity"
    assert build["skillItemBonuses"] == {"acrobatics": 3}


def test_only_the_first_of_two_counts_and_the_other_is_named(conn):
    document = _document(ANKLETS, {"item": "belt-of-long-life", "invested": True})
    assert _modifiers(document, conn) == {**_modifiers(_document(), conn), "dex": 7}
    (note,) = _apex(document, conn)[1]
    assert "Anklets of Alacrity is counted" in note and "Belt of Long Life is not" in note
    assert note in build_tools.validate_build(document)["warnings"]
    assert note in [i["message"] for i in character.validate_document(document, conn)["issues"]]


# --------------------------------------------------- the player's own choice


def test_a_choice_that_is_not_recorded_is_reported_not_guessed(conn):
    document = _document({"item": "viridian-crown", "invested": True})
    applied, (note,) = _apex(document, conn)
    assert applied is None
    assert "apexAttribute to one of: wis, cha" in note
    assert note in build_tools.validate_build(document)["warnings"]


@pytest.mark.parametrize("item, attribute, after", [
    ("viridian-crown", "cha", 4),
    ("viridian-crown", "wis", 5),
    # A heroic artifact: any attribute, by 2 or to +5.
    ("fiendbreaker-heroic", "dex", 8),
    ("fiendbreaker-heroic", "cha", 5),
    # Given the apex trait for the day.
    ("boots-of-bounding", "wis", 5),
])
def test_a_recorded_choice_is_used(conn, item, attribute, after):
    document = _document({"item": item, "invested": True, "apexAttribute": attribute})
    assert character.check_structure(document) == []
    assert _modifiers(document, conn) == {**_modifiers(_document(), conn), attribute: after}


def test_a_choice_the_item_does_not_offer_is_not_used(conn):
    crown = {"item": "viridian-crown", "invested": True, "apexAttribute": "str"}
    assert _apex(_document(crown), conn)[0] is None
    applied, notes = _apex(_document({**ANKLETS, "apexAttribute": "str"}), conn)
    assert applied["attribute"] == "dex"
    assert len(notes) == 1


# ------------------------------------------------------ what is computed


def test_everything_computed_from_the_attribute_follows(conn):
    def changes(item, *more, **kwargs):
        before, after = (
            build_tools.calculate_derived_stats(_document(*gear, *more, **kwargs)) for gear in ((), (item,))
        )
        return before, after

    before, after = changes(ANKLETS)
    assert after["ac"] - before["ac"] == 1
    assert after["saves"]["reflex"] - before["saves"]["reflex"] == 1
    assert after["skills"]["stealth"] - before["skills"]["stealth"] == 1
    assert after["skills"]["acrobatics"] - before["skills"]["acrobatics"] == 1 + 3
    assert after["class_dc"] - before["class_dc"] == 1

    # Studded leather's Dexterity cap is +3.
    before, after = changes(ANKLETS, {"item": "studded-leather-armor", "worn": True})
    assert after["ac"] == before["ac"]

    before, after = changes({"item": "belt-of-long-life", "invested": True})
    assert after["hp"] - before["hp"] == 20
    assert after["saves"]["fortitude"] - before["saves"]["fortitude"] == 1

    before, after = changes({"item": "belt-of-giant-strength", "invested": True})
    assert after["bulk"]["maximum"] - before["bulk"]["maximum"] == 4

    spells = {"entries": [{"name": "Wizard", "tradition": "arcane", "type": "prepared", "ability": "int"}]}
    document = _document(CROWN, class_slug="wizard", key="int")
    plain = _document(class_slug="wizard", key="int")
    for each in (document, plain):
        each["spellcasting"] = spells
    dcs = [
        [s["dc"] for s in build_tools.calculate_derived_stats(each)["spellcasting_sources"]]
        for each in (plain, document)
    ]
    assert dcs[0] and dcs[1] == [dc + 1 for dc in dcs[0]]


def test_a_prerequisite_counts_it(conn):
    row = conn.execute(
        "SELECT e.id FROM prerequisites p JOIN entries e ON e.id = p.entry_id "
        "WHERE p.kind = 'ability_score' AND p.raw_text = 'Strength +2' AND e.pack = 'feats' ORDER BY e.slug"
    ).fetchone()

    def met(document):
        checks = build_tools.check_prerequisite(document, row["id"])["checks"]
        return next(c["satisfied"] for c in checks if "Strength +2" in c.values())

    assert met(_document()) is False
    assert met(_document({"item": "belt-of-giant-strength", "invested": True})) is True


def test_strikes_and_the_sheet_notes_use_it(conn, tmp_path):
    path = tmp_path / "sheet.html"
    sheet.render_character_sheet(_document({"item": "viper-rapier", "invested": True}), str(path))
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", path.read_text()))
    assert "Dexterity +7 &mdash; +6 from boosts, raised by Viper Rapier while it is invested." in text


def test_validate_build_compares_boosts_without_the_bonus(conn):
    plain = build_tools.validate_build(_document())["warnings"]
    assert build_tools.validate_build(_document(ANKLETS))["warnings"] == plain
    # Not "above +4 at 1st level" either.
    first = _document({"item": "belt-of-long-life", "invested": True}, level=1)
    first["plan"][0]["attributeBoosts"]["class"] = ["con"]
    assert not [w for w in build_tools.validate_build(first)["warnings"] if "+4" in w or "boosts" in w]


# -------------------------------------------------- Intelligence's extras


def test_intelligence_leaves_a_skill_and_a_language_to_record(conn):
    document = _document(CROWN)
    plain = character_replay.at_level(_document(), None, conn)
    build = character_replay.at_level(document, None, conn)
    assert build["proficiencies"] == plain["proficiencies"]
    assert build["languages"] == plain["languages"]
    (note,) = build["_derivation"]["apex_notes"]
    assert "from +5 to +6" in note
    assert "1 skill (skillTraining) and 1 language (language)" in note

    document["plan"][16]["choices"] = [
        {"slot": "skillTraining", "pick": "thievery", "grantedBy": "crown-of-intellect"},
        {"slot": "language", "pick": "elven", "grantedBy": "crown-of-intellect"},
    ]
    build = character_replay.at_level(document, None, conn)
    assert build["proficiencies"]["thievery"] == 2
    assert "Elven" in build["languages"]
    assert build["_derivation"]["apex_notes"] == []
    codes = {i["code"] for i in character.validate_document(document, conn)["issues"]}
    assert not codes & {"apex_item", "stale_skill_grant"}


def test_the_items_language_is_not_the_one_a_boost_gives():
    plan = [{"level": 20, "choices": [{"slot": "language", "pick": "elven", "grantedBy": "crown-of-intellect"}]}]
    assert not character_replay._language_taken_at(plan, 20)
    del plan[0]["choices"][0]["grantedBy"]
    assert character_replay._language_taken_at(plan, 20)


# ---------------------------------------------------------- Pathbuilder


@pytest.mark.parametrize("item, inferred", [
    (ANKLETS, None),
    ({"item": "belt-of-giant-strength", "invested": True}, None),
    ({"item": "headwrap-of-wisdom", "invested": True}, None),
    ({"item": "breastplate-of-the-mountain", "worn": True}, None),
    # An export can't say these.
    ({"item": "viper-rapier", "invested": True}, "is invested"),
    ({"item": "viridian-crown", "invested": True, "apexAttribute": "cha"}, "raises Charisma"),
    ({"item": "fiendbreaker-heroic", "invested": True, "apexAttribute": "wis"}, "is invested and raises Wisdom"),
])
def test_an_export_includes_the_bonus_and_importing_it_counts_it_once(conn, item, inferred):
    document = _document(item)
    export = character_import.to_pathbuilder(document, None, conn)
    replayed = character_replay.at_level(document, None, conn)
    assert export["build"]["abilities"] == replayed["abilities"]
    assert not set(export["build"]) & {"apex", "apexAttribute"}

    stats, exported = build_tools.calculate_derived_stats(document), build_tools.calculate_derived_stats(export)
    for each in (stats, exported):
        # It can't say that a weapon is invested, on which some other bonuses depend.
        del each["statistic_bonuses"]["not_counted"]
    assert exported == stats
    assert not [w for w in build_tools.validate_build(export)["warnings"] if "recorded boosts" in w]

    imported = character_import.from_pathbuilder(copy.deepcopy(export), conn)
    assert imported["_import"]["attribute_mismatch"] == {}
    said = imported["_import"].get("inferred_apex")
    assert inferred in said if inferred else said is None
    assert imported["gear"]["carried"] == [item]
    assert character_replay.at_level(imported, None, conn)["abilities"] == replayed["abilities"]


def test_import_lets_the_scores_say_which_of_two_counts(conn):
    export = character_import.to_pathbuilder(_document(ANKLETS), None, conn)
    export["build"]["equipment"].insert(0, ["Belt of Long Life", 1, "Invested"])
    imported = character_import.from_pathbuilder(export, conn)
    assert imported["_import"]["attribute_mismatch"] == {}
    assert [i["item"] for i in imported["gear"]["carried"]] == ["anklets-of-alacrity", "belt-of-long-life"]


def test_import_pays_for_the_items_skill_with_the_item(conn):
    """With every skill trained, one more than the other picks can pay for."""
    def shortfall(*carried):
        export = character_import.to_pathbuilder(_document(*carried), None, conn)
        for skill in character_replay.SKILLS:
            export["build"]["proficiencies"][skill] = max(export["build"]["proficiencies"].get(skill, 0), 2)
        for increase in range(9):
            export["build"]["proficiencies"][character_replay.SKILLS[increase]] = 4
        imported = character_import.from_pathbuilder(export, conn)
        picks = [
            c for e in imported["plan"] for c in e.get("choices") or [] if c.get("grantedBy") == "crown-of-intellect"
        ]
        return sum((imported["_import"].get("skill_shortfall") or {}).values()), len(picks)

    without, with_crown = shortfall(), shortfall(CROWN)
    assert without[0] > 0 and without[1] == 0
    assert with_crown == (without[0] - 1, 1)


def test_a_score_no_item_explains_is_still_reported(conn):
    export = character_import.to_pathbuilder(_document(ANKLETS), None, conn)
    export["build"]["abilities"]["cha"] += 2
    imported = character_import.from_pathbuilder(export, conn)
    assert set(imported["_import"]["attribute_mismatch"]) == {"cha"}
    assert any("CHA 12 vs 10." in w for w in build_tools.validate_build(export)["warnings"])


# ------------------------------------------------------------------ audit

#: Apex items whose text leaves the attribute to the item they are a version of.
_SAYS_ELSEWHERE = {"genius-diadem": "crown-of-intellect", "purloining-cloak": "mercurial-mantle"}

_RAISES = re.compile(r"increase your (\w+) modifier by 1,? or increase it to \+4", re.IGNORECASE)


def test_every_apex_item_raises_what_its_text_says(conn):
    """The attribute is read from upstream's own field. This holds it against
    the item's text, so a wrong field, or a new item that leaves the attribute
    to the player, can't go unnoticed."""
    found, problems = {}, []
    for row in conn.execute("SELECT slug, name, raw_json FROM entries WHERE pack = 'equipment'"):
        system = json.loads(row["raw_json"])["system"]
        text = re.sub(r"\s+", " ", _plain_text((system.get("description") or {}).get("value") or ""))
        said = {m.ABILITY_KEYS[name.lower()] for name in _RAISES.findall(text)}
        item = apex.read(row["slug"], row["name"], system)
        if not item:
            if said or (system.get("apex") or {}).get("attribute"):
                problems.append(f"{row['name']} is not read as an apex item")
            continue
        found[row["slug"]] = item
        if item.slug in apex.CHOICES:
            names = {n for n in m.ABILITY_KEYS if n.capitalize() in text}
            if {m.ABILITY_KEYS[n] for n in names} != set(item.options) or "chosen modifier" not in text:
                problems.append(f"{item.name} doesn't offer {item.options}")
        elif item.increase > 1:
            if not item.name.endswith("(Heroic)") or item.increase != 2:
                problems.append(f"{item.name} raises by {item.increase}")
        elif item.slug not in _SAYS_ELSEWHERE and said != set(item.options):
            problems.append(f"{item.name}: field {item.options}, text {said}")
    assert problems == []
    assert len(found) >= 57
    assert set(apex.CHOICES) <= set(found)
    for slug, base in _SAYS_ELSEWHERE.items():
        assert found[slug].options == found[base].options
