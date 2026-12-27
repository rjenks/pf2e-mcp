"""Subclass options that a document records under the wrong key, of another
class or not at all (#158)."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from pf2e_mcp.server import build_tools, character, character_replay, passive_traits
from pf2e_mcp.subclass_choices import choice_group


@pytest.fixture
def document(minimal):
    def make(cls: str, subclasses: dict[str, Any], *choices: tuple[int, str, str], level: int = 5) -> dict:
        found = copy.deepcopy(minimal)
        found["identity"]["currentLevel"] = level
        found["build"].update({"class": cls, "subclasses": subclasses})
        found["plan"] = [
            {"level": n, "choices": [{"slot": s, "pick": p} for at, s, p in choices if at == n]}
            for n in range(1, level + 1)
        ]
        return found

    return make


@pytest.fixture
def findings(document, conn):
    """[(code, path)] of what is found, once it is known to be a note of
    replay and a warning of both validators."""

    def find(*args: Any, **kwargs: Any) -> list[tuple[str, str]]:
        made = document(*args, **kwargs)
        derivation = character_replay.at_level(made, None, conn)["_derivation"]
        found = derivation["subclass_findings"]
        messages = [f["message"] for f in found]
        assert [n for n in derivation["notes"] if n in messages] == messages
        assert [w for w in build_tools.validate_build(made)["warnings"] if w in messages] == messages
        issues = character.validate_document(made, conn)["issues"]
        assert [i["message"] for i in issues if i["code"].startswith("subclass_")] == messages
        return [(f["code"], f["path"]) for f in found]

    return find


def _groups(conn, made: dict) -> dict[str, list[str]]:
    """The options at 20th level, by the group replay puts them in."""
    build = made["build"]
    feats = character_replay._replay_feats(conn, made, made["plan"], 20)
    return character_replay._replay_subclasses(conn, build, made["plan"], 20, feats)[0]


# ------------------------------------------------------------------ the key


@pytest.mark.parametrize("cls, tag, key, option", [
    ("cleric", "cleric-doctrine", "doctrine", "warpriest"),
    ("alchemist", "alchemist-research-field", "field", "bomber"),
    ("rogue", "rogue-racket", "rogues-racket", "ruffian"),
    # The tag of another choice, and one that isn't a word of the option's.
    ("bard", "bard-muse", "druid-order", "maestro"),
])
def test_an_option_counts_the_same_under_any_key(document, findings, conn, cls, tag, key, option):
    right, wrong = (
        character_replay.at_level(document(cls, {k: option}), None, conn) for k in (tag, key)
    )
    assert findings(cls, {tag: option}) == []
    assert findings(cls, {key: option}) == [("subclass_key", f"/build/subclasses/{key}")]
    message = wrong["_derivation"]["subclass_findings"][0]["message"]
    assert repr(tag) in message and repr(option) in message
    assert right.pop("_derivation")["proficiency_grants"] == wrong.pop("_derivation")["proficiency_grants"]
    assert right == wrong


def test_the_warpriest_has_what_the_doctrine_gives(document, conn):
    state = character_replay.at_level(document("cleric", {"doctrine": "warpriest"}), None, conn)
    ranks = state["proficiencies"]
    assert (ranks["fortitude"], ranks["light"], ranks["medium"], ranks["martial"]) == (4, 2, 2, 2)
    assert "Shield Block" in [feat[0] for feat in state["feats"]]


def test_the_order_of_a_list_survives(document, conn):
    """The first apparition is the primary one, and the third is gained at 7th
    level."""
    picks = ["witness-to-ancient-battles", "crafter-in-the-vault", "steward-of-stone-and-fire"]
    made = document("animist", {"apparition": picks, "animistic-practice": "medium"}, level=7)
    names = ["Witness to Ancient Battles", "Crafter in the Vault", "Steward of Stone and Fire"]
    for level, count in ((1, 2), (7, 3)):
        specials = character_replay.at_level(made, level, conn)["specials"]
        assert [s for s in specials if "Apparition: " in s] == [
            f"{'Attuned' if i else 'Primary'} Apparition: {name}" for i, name in enumerate(names[:count])
        ]


@pytest.mark.parametrize("cls, subclasses, choices, expected", [
    # Both keys are tags of the option, so either is right.
    ("cleric", {"class-archetype": "battle-creed"}, (), {"class-archetype": ["battle-creed"]}),
    ("cleric", {"cleric-doctrine": "battle-creed"}, (), {"cleric-doctrine": ["battle-creed"]}),
    ("cleric", {"doctrine": "battle-creed"}, (), {"cleric-doctrine": ["battle-creed"]}),
    ("cleric", {"cleric-doctrine": "flexible-spell-preparation"}, (),
     {"class-archetype": ["flexible-spell-preparation"]}),
    # Has no tag in the rules data.
    ("wizard", {"archetype": "war-magic"}, (), {"class-archetype": ["war-magic"]}),
    # In two schools' lists: an elementalist chooses from the second.
    ("wizard", {"school": "school-of-unified-magical-theory"}, (),
     {"wizard-arcane-school": ["school-of-unified-magical-theory"]}),
    ("wizard", {"school": "school-of-unified-magical-theory"}, ((2, "classFeat", "elementalist-dedication"),),
     {"wizard-elemental-school": ["school-of-unified-magical-theory"], "class-archetype": ["elemental-magic"]}),
    ("wizard", {"wizard-elemental-school": "school-of-unified-magical-theory"}, (),
     {"wizard-elemental-school": ["school-of-unified-magical-theory"]}),
    # Tags that only say what kind of option it is.
    ("exemplar", {"body-ikon": "eye-catching-spot"}, (), {"exemplar-ikon": ["eye-catching-spot"]}),
    ("champion", {"code": "redemption"}, (), {"champion-cause": ["redemption"]}),
    ("witch", {"patron": "mosquito-witch"}, (), {"witch-patron": ["mosquito-witch"]}),
    ("inventor", {"innovation": "weapon-innovation", "modification": ["rune-capacity", "razor-prongs"]}, (),
     {"inventor-innovation": ["weapon-innovation"],
      "weapon-innovation-modification": ["rune-capacity", "razor-prongs"]}),
    ("inventor", {"innovation": "armor-innovation", "modification": "rune-capacity"}, (),
     {"inventor-innovation": ["armor-innovation"], "armor-innovation-modification": ["rune-capacity"]}),
    ("kineticist", {"gate": ["air-gate", "fire-gate"]}, (), {"kineticist-kinetic-gate": ["air-gate", "fire-gate"]}),
    # A choice in the plan has no key at all.
    ("cleric", {}, ((1, "subclass", "battle-creed"),), {"cleric-doctrine": ["battle-creed"]}),
    ("druid", {"order": "storm-order"}, ((2, "classFeat", "order-explorer"), (2, "subclass", "leaf-order")),
     {"druid-order": ["storm-order", "leaf-order"]}),
    # Nothing says what these are, so they stay.
    ("cleric", {"doctrine": "divine-font"}, (), {"doctrine": ["divine-font"]}),
    ("cleric", {"doctrine": "no-such-thing"}, (), {"doctrine": ["no-such-thing"]}),
])
def test_the_group_of_an_option(document, conn, cls, subclasses, choices, expected):
    assert _groups(conn, document(cls, subclasses, *choices)) == expected


def test_every_option_finds_its_group_by_itself(document, conn):
    """Under a key that says nothing, each option of each class goes where the
    class's own feature asks for it."""
    for (cls,) in conn.execute("SELECT class_slug FROM class_progression ORDER BY 1").fetchall():
        held = character_replay.class_state(conn, cls, 20)[2]
        expected: dict[str, list[str]] = {}
        for tag, option in held.offered_options():
            expected.setdefault(tag, []).append(option["slug"])
        everything = [slug for slugs in expected.values() for slug in slugs]
        assert _groups(conn, document(cls, {"some-key": everything} if everything else {})) == expected, cls


def test_choice_group_without_a_character():
    assert choice_group([]) is None
    assert choice_group(["witch-elementalist-patron", "witch-patron"], "patron") == "witch-patron"
    assert choice_group(["class-archetype", "rogue-racket"]) == "rogue-racket"
    assert choice_group(["class-archetype", "rogue-racket"], "class-archetype") == "class-archetype"


def test_two_keys_of_one_choice(document, findings, conn):
    both = {"doctrine": "cloistered-cleric", "cleric-doctrine": "warpriest"}
    path = "/build/subclasses/doctrine"
    assert findings("cleric", both) == [("subclass_key", path), ("subclass_repeated", path)]
    # What is under the right key is the one that counts.
    made = document("cleric", both)
    assert _groups(conn, made) == {"cleric-doctrine": ["warpriest", "cloistered-cleric"]}
    assert character_replay.at_level(made, None, conn)["proficiencies"]["medium"] == 2
    same = {"doctrine": "warpriest", "cleric-doctrine": "warpriest"}
    assert _groups(conn, document("cleric", same)) == {"cleric-doctrine": ["warpriest"]}


# --------------------------------------------------- the class and the level


@pytest.mark.parametrize("cls, subclasses, choices, codes", [
    ("fighter", {"cleric-doctrine": "warpriest"}, (), ["subclass_of_another_class"]),
    ("fighter", {"doctrine": "warpriest"}, (), ["subclass_key", "subclass_of_another_class"]),
    ("fighter", {"animistic-practice": "medium"}, (), ["subclass_of_another_class"]),
    ("fighter", {"cleric-doctrine": "battle-creed"}, (), ["subclass_of_another_class"]),
    ("fighter", {}, ((1, "subclass", "storm-order"),), ["subclass_of_another_class"]),
    # A dedication gives the choice, whether by a rule element or in its text.
    ("fighter", {"druid-order": "storm-order"}, ((2, "classFeat", "druid-dedication"),), []),
    ("fighter", {"exemplar-ikon": "mirrored-aegis"}, ((2, "classFeat", "exemplar-dedication"),), []),
    ("fighter", {"inventor-innovation": "weapon-innovation", "weapon-innovation-modification": "razor-prongs"},
     ((2, "classFeat", "inventor-dedication"),), []),
    # But the cleric's doesn't give a doctrine.
    ("fighter", {"cleric-doctrine": "warpriest"}, ((2, "classFeat", "cleric-dedication"),),
     ["subclass_of_another_class"]),
    ("fighter", {"class-archetype": "warrior-of-legend"}, ((2, "classFeat", "warrior-of-legend-dedication"),), []),
])
def test_an_option_of_another_class(findings, cls, subclasses, choices, codes):
    assert [code for code, _ in findings(cls, subclasses, *choices)] == codes


@pytest.mark.parametrize("cls, level, subclasses, tags", [
    ("cleric", 1, {}, ["cleric-doctrine"]),
    ("wizard", 1, {"wizard-arcane-school": "school-of-battle-magic"}, ["wizard-arcane-thesis"]),
    ("fighter", 20, {}, []),
    # Only a choice with nothing at all is reported, not one with too few.
    ("kineticist", 5, {"kineticist-kinetic-gate": "air-gate"}, []),
    # Only once the class has got there.
    ("champion", 2, {"champion-cause": "redemption"}, []),
    ("champion", 3, {"champion-cause": "redemption"}, ["blessing-of-the-devoted"]),
    # A class archetype may settle the choice, or take it away.
    ("cleric", 1, {"cleric-doctrine": "battle-creed"}, []),
    ("wizard", 1, {"class-archetype": "war-magic"}, []),
])
def test_a_choice_with_nothing_recorded(document, findings, conn, cls, level, subclasses, tags):
    found = findings(cls, subclasses, level=level)
    assert found == [("subclass_missing", "/build/subclasses")] * len(tags)
    made = document(cls, subclasses, level=level)
    notes = character_replay.at_level(made, None, conn)["_derivation"]["subclass_findings"]
    assert all(repr(tag) in note["message"] for tag, note in zip(tags, notes, strict=True))


# -------------------------------------- the modification of an innovation


@pytest.mark.parametrize("innovation", ["weapon", "armor"])
def test_an_innovation_needs_its_initial_modification(findings, innovation):
    group, own = f"{innovation}-innovation-modification", {"inventor-innovation": f"{innovation}-innovation"}
    option = {"weapon": "razor-prongs", "armor": "speed-boosters"}[innovation]
    assert findings("inventor", own) == [("subclass_missing", "/build/subclasses")]
    assert findings("inventor", own | {group: option}) == []


def test_a_construct_innovation_has_none(findings):
    assert findings("inventor", {"inventor-innovation": "construct-innovation"}) == []


def test_an_import_asks_for_the_modification(conn):
    held = passive_traits.recorded_entries(
        conn, {"class": "Inventor", "level": 1, "feats": [], "specials": ["Weapon Innovation"]}
    )
    assert list(held.choices_without_option()) == ["weapon-innovation-modification"]


# ------------------------------------- the dedication of a class archetype


@pytest.mark.parametrize("level, choice, expected", [
    (1, None, []),
    (2, None, ["not recorded"]),
    (5, None, ["not recorded"]),
    (5, (2, "classFeat", "battle-harbinger-dedication"), []),
    (5, (2, "archetypeFeat", "battle-harbinger-dedication"), []),
    (5, (4, "classFeat", "battle-harbinger-dedication"), ["recorded at level 4"]),
])
def test_a_class_archetype_needs_its_dedication_at_2nd_level(document, conn, level, choice, expected):
    made = document("cleric", {"cleric-doctrine": "battle-creed"}, *([choice] if choice else []), level=level)
    derived = character_replay.at_level(made, None, conn)["_derivation"]["subclass_findings"]
    assert [f["message"].partition("It is ")[2].rstrip(".") for f in derived] == expected
    assert all(f["code"] == "subclass_without_dedication" for f in derived)
    in_document = [i["path"] for i in character.validate_document(made, conn)["issues"] if i["code"] == derived[0]["code"]] if derived else []
    assert in_document == ["/plan"] * len(expected)
    exported = {
        "name": "T", "class": "Cleric", "level": level, "specials": ["Battle Creed"], "abilities": {},
        "feats": [["Battle Harbinger Dedication", None, "Class Feat", choice[0]]] if choice else [],
    }
    for record in (made, exported):
        found = [w for w in build_tools.validate_build(record)["warnings"] if "has to be the class feat" in w]
        assert len(found) == len(expected)
