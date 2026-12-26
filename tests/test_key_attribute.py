"""Key attributes that a subclass option decides (#134): a rogue's racket, a
psychic's subconscious mind."""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import build_tools, character, character_import, character_replay

_NAMES = {"Strength": "str", "Dexterity": "dex", "Constitution": "con", "Intelligence": "int", "Wisdom": "wis",
          "Charisma": "cha"}


def _document(cls: str, subclass: dict | None = None, key: str | None = None, choices: tuple = (), boost="dex") -> dict:
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": 1},
        "build": {
            "ancestry": "halfling", "heritage": "gutsy-halfling", "background": "criminal", "class": cls,
            "subclasses": subclass or {}, **({"keyAttribute": key} if key else {}),
        },
        "plan": [{
            "level": 1, "choices": list(choices),
            "attributeBoosts": {"class": [boost], "free": ["int", "str", "con", "cha"]},
        }],
    }


def _key_issues(document: dict, conn) -> list[str]:
    return [i["message"] for i in character.validate_document(document, conn)["issues"] if i["code"] == "key_attribute"]


def test_every_option_that_sets_the_key_attribute_is_read(conn):
    """The data's `keyOptions` against the text of every class feature."""
    data, text = {}, {}
    for row in conn.execute("SELECT slug, description, raw_json FROM entries WHERE pack = 'class-features'"):
        if options := (json.loads(row["raw_json"])["system"].get("subfeatures") or {}).get("keyOptions"):
            data[row["slug"]] = options
        said = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", row["description"] or ""))
        if found := re.search(
            r"You can choose (\w+) as your key attribute|Key Attribute Your key attribute (?:score )?is (\w+)", said
        ):
            text[row["slug"]] = [_NAMES[found[1] or found[2]]]
    # Its text names no attribute: it is the spellcasting one of an archetype.
    assert sorted(data.pop("eldritch-trickster")) == ["cha", "int", "wis"]
    assert data == text
    assert data == {
        "avenger": ["str"], "mastermind": ["int"], "ruffian": ["str"], "scoundrel": ["cha"],
        "gathered-lore": ["int"], "precise-discipline": ["int"],
        "emotional-acceptance": ["cha"], "wandering-reverie": ["cha"],
    }


@pytest.mark.parametrize("racket, key", [
    ("ruffian", "str"), ("avenger", "str"), ("mastermind", "int"), ("scoundrel", "cha"), ("eldritch-trickster", "wis"),
])
def test_a_racket_allows_its_own_key_attribute(conn, racket, key):
    document = _document("rogue", {"rogue-racket": racket}, key, boost=key)
    state = character_replay.at_level(document, 1, conn)
    assert state["keyability"] == key
    # 10 + trained 3 + the modifier, which is not that of Dexterity.
    modifier = (state["abilities"][key] - 10) // 2
    assert modifier != (state["abilities"]["dex"] - 10) // 2
    assert build_tools.calculate_derived_stats(document)["class_dc"] == 13 + modifier
    assert _key_issues(document, conn) == []
    assert character_import.to_pathbuilder(document, 1, conn)["build"]["keyability"] == key


def test_dexterity_stays_the_default_and_an_option(conn):
    for key in ("dex", None):
        document = _document("rogue", {"rogue-racket": "ruffian"}, key)
        assert character_replay.at_level(document, 1, conn)["keyability"] == "dex"


@pytest.mark.parametrize("cls, subclass, boost, key", [
    ("fighter", None, "str", "str"), ("fighter", None, "dex", "dex"), ("champion", None, "str", "str"),
    ("rogue", {"rogue-racket": "ruffian"}, "str", "str"), ("psychic", None, "cha", "cha"),
    # Not one the class allows, so it says nothing.
    ("fighter", None, "int", "dex"), ("rogue", {"rogue-racket": "thief"}, "str", "dex"),
])
def test_the_class_boost_says_which_attribute_is_key(conn, cls, subclass, boost, key):
    """"Your class's attribute boost goes to your key attribute"."""
    document = _document(cls, subclass, boost=boost)
    state = character_replay.at_level(document, 1, conn)
    assert state["keyability"] == key
    assert build_tools.calculate_derived_stats(document)["class_dc"] == 13 + (state["abilities"][key] - 10) // 2
    assert character_import.to_pathbuilder(document, 1, conn)["build"]["keyability"] == key
    warnings = [w for w in build_tools.validate_build(document)["warnings"] if "must go to the key" in w]
    assert bool(warnings) == (boost != key)
    # Without a boost to go by, it is the first of the class's own.
    del document["plan"][0]["attributeBoosts"]["class"]
    assert character_replay.at_level(document, 1, conn)["keyability"] == ("int" if cls == "psychic" else "dex")


def test_a_recorded_key_attribute_outranks_the_boost(conn):
    document = _document("fighter", None, "dex", boost="str")
    assert character_replay.at_level(document, 1, conn)["keyability"] == "dex"
    assert any("went to STR, but it must go to the key attribute, which is DEX" in w
               for w in build_tools.validate_build(document)["warnings"])
    # An export that disagrees with itself keeps doing so.
    ruffian = _document("rogue", {"rogue-racket": "ruffian"}, "dex", boost="str")
    imported = character_import.from_pathbuilder(character_import.to_pathbuilder(ruffian, 1, conn), conn)
    assert imported["build"]["keyAttribute"] == "dex"


@pytest.mark.parametrize("racket", ["thief", "ruffian", None])
def test_an_attribute_the_racket_does_not_allow_is_reported(conn, racket):
    document = _document("rogue", {"rogue-racket": racket} if racket else None, "int")
    assert character_replay.at_level(document, 1, conn)["keyability"] == "dex"
    (message,) = _key_issues(document, conn)
    assert "'int'" in message and "Dexterity" in message


@pytest.mark.parametrize("dedication, key, allowed", [
    ("witch-dedication", "int", True), ("witch-dedication", "cha", False), ("druid-dedication", "wis", True),
    # Its text says only "you cast spells like a summoner".
    ("summoner-dedication", "cha", True), ("summoner-dedication", "int", False),
])
def test_an_eldritch_tricksters_key_attribute_is_that_of_the_dedication(conn, dedication, key, allowed):
    pick = {"slot": "other", "pick": dedication}
    document = _document("rogue", {"rogue-racket": "eldritch-trickster"}, key, (pick,))
    state = character_replay.at_level(document, 1, conn)
    assert state["keyability"] == (key if allowed else "dex")
    assert bool(state["_derivation"]["key_attribute_note"]) != allowed


def test_a_subconscious_mind_sets_the_key_attribute(conn):
    for mind, key in (("gathered-lore", "int"), ("wandering-reverie", "cha")):
        document = _document("psychic", {"psychic-subconscious-mind": mind}, boost=key)
        assert character_replay.at_level(document, 1, conn)["keyability"] == key


def test_the_boost_options_follow_the_subclass(conn):
    def options(document: dict) -> dict:
        return build_tools.list_ability_boost_options(document, "class")

    assert options(_document("rogue", {"rogue-racket": "mastermind"})) == {
        "source": "class", "options": ["dex", "int"]
    }
    undecided = options(_document("rogue"))
    assert undecided["options"] == ["dex"]
    assert undecided["added_by_subclass"]["Ruffian"] == ["str"]
    assert "Thief" not in undecided["added_by_subclass"]
    assert options(_document("psychic", {"psychic-subconscious-mind": "gathered-lore"}))["options"] == ["int"]
    assert set(options(_document("psychic"))["added_by_subclass"]) == {
        "Emotional Acceptance", "Gathered Lore", "Precise Discipline", "Wandering Reverie"
    }
    assert options(_document("ranger")) == {"source": "class", "options": ["dex", "str"]}


def test_the_class_boost_must_be_the_key_attribute(conn):
    warned = "The class's attribute boost went to DEX, but it must go to the key attribute, which is INT."
    document = _document("rogue", {"rogue-racket": "mastermind"}, "int")
    assert warned in build_tools.validate_build(document)["warnings"]
    document["plan"][0]["attributeBoosts"]["class"] = ["int"]
    assert warned not in build_tools.validate_build(document)["warnings"]


@pytest.mark.parametrize("cls, subclass, key", [
    ("rogue", {"rogue-racket": "scoundrel"}, "cha"),
    ("psychic", {"psychic-subconscious-mind": "wandering-reverie"}, "cha"),
    ("ranger", None, "str"),
])
def test_the_key_attribute_survives_an_import(conn, cls, subclass, key):
    export = character_import.to_pathbuilder(_document(cls, subclass, key, boost=key), 1, conn)
    document = character_import.from_pathbuilder(export, conn)
    assert document["build"]["keyAttribute"] == key
    assert character_replay.at_level(document, 1, conn)["keyability"] == key
