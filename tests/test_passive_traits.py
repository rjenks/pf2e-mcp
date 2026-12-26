"""Prerequisites for what a character passively has rather than chose by name:
senses, Speeds, size, languages, unarmed attacks, creature traits, a familiar
or an animal companion (#2).
"""

from __future__ import annotations

import pytest

from pf2e_mcp.ingestion.prerequisites import PrerequisiteParser
from pf2e_mcp.server import build_tools, passive_traits
from pf2e_mcp.server import pf2e_math as m

PARSER = PrerequisiteParser(
    {"darkvision", "low-light vision", "familiar", "pet", "bonded animal", "acute scent", "animal companion"},
    vocabulary={"creature_traits": {"ardande", "plant", "wood", "fey"}},
)


def check(text: str, character: dict, derived: dict | None = None) -> bool | None:
    parsed = PARSER.parse(text)
    assert parsed["kind"] != "unresolved", text
    return m.check_single_prerequisite(character, parsed["kind"], parsed["structured"], derived)


def derived(conn, **character) -> dict:
    """The facts for a character written with keywords (`cls` for class)."""
    character = {{"cls": "class"}.get(k, k): v for k, v in character.items()}
    character["feats"] = [[name] for name in character.get("feats", [])]
    return passive_traits.derive(conn, character)


@pytest.mark.parametrize(
    "text, facts, expected",
    [
        ("you have a swim Speed", {"speeds": {"swim": 15}}, True),
        ("you have a swim Speed", {"speeds": {}}, None),
        ("You don't have a swim Speed.", {"speeds": {"swim": 15}}, False),
        ("You don't have a swim Speed.", {"speeds": {}}, None),
        ("fly Speed of at least 20 feet", {"speeds": {"fly": 20}}, True),
        ("fly Speed of at least 20 feet", {"speeds": {"fly": 15}}, None),
        ("Tiny size", {"size": "tiny"}, True),
        ("Medium or Small size", {"size": "small"}, True),
        ("Medium or Small size", {"size": "large"}, False),
        ("Medium Size", {"size": None}, None),
        ("Acute Scent or scent", {"senses": {"scent"}}, True),
        ("low-light vision or scent", {"vision": "normal", "senses": {"scent"}}, True),
        ("low-light vision or scent", {"vision": "normal", "senses": set()}, None),
        ("jaws unarmed attack", {"unarmed_attacks": {"jaw"}}, True),
        ("jaws unarmed attack", {"unarmed_attacks": {"claw"}}, None),
        ("unarmed attack with your tail", {"unarmed_attacks": {"tail"}}, True),
        (
            "permanent unarmed claw or talon attack (such as one granted by your ancestry or a graft)",
            {"unarmed_attacks": {"talon"}},
            True,
        ),
        ("ardande trait, plant trait, or wood trait", {"creature_traits": {"leshy", "plant"}}, True),
        ("ardande trait, plant trait, or wood trait", {"creature_traits": {"human"}}, None),
        ("You're not a fey.", {"creature_traits": {"fey"}}, False),
    ],
)
def test_passive_trait_prerequisites(text, facts, expected):
    assert check(text, {}, facts) is expected


def test_languages_are_read_from_the_character():
    speaks = {"languages": ["Common", "Muan"]}
    assert check("You speak Muan", speaks) is True
    assert check("Erutaki or Jotun language", speaks) is False
    assert check("Erutaki or Jotun language", {"languages": ["Common", "Jotun"]}) is True
    assert check("Ancient Osiriani and Sphinx languages", {"languages": ["Sphinx"]}) is False
    assert check("You speak at least three languages.", speaks) is False
    assert check("You speak at least three languages.", {"languages": ["A", "B", "C"]}) is True
    for silent in ({}, {"languages": []}, {"languages": ["None selected"]}):
        assert check("You speak Muan", silent) is None


def test_an_unknown_creature_trait_is_left_unresolved():
    assert PARSER.parse("bogus trait")["kind"] == "unresolved"


def test_an_unconfirmed_option_is_not_a_failure():
    """A list of alternatives used to read "can't tell" as "no"."""
    facts = {"companions": {"familiar": None, "animal companion": False}}
    assert check("animal companion or familiar", {}, facts) is None


def test_a_companion_from_another_source_counts():
    """A beastmaster has an animal companion without the feat of that name."""
    held = {"companions": {"animal companion": True, "animal companion feat": False}}
    assert check("animal companion", {}, held) is True
    assert check("an animal companion", {}, held) is True
    # Capitalized, the prerequisite is the feat itself.
    assert check("Animal Companion", {}, held) is None
    assert check("Animal Companion", {"feats": [["Animal Companion (Ranger)"]]}, held) is True
    none = {"companions": {"animal companion": False, "animal companion feat": False}}
    assert check("an animal companion", {}, none) is False
    assert check("Animal Companion", {}, none) is False
    assert check("an animal companion", {}, {}) is None


@pytest.mark.parametrize(
    "feat, kind",
    [
        ("Familiar Master Dedication", "familiar"),
        ("Witch Dedication", "familiar"),
        ("Alchemical Familiar", "familiar"),
        ("Mask Familiar", "familiar"),
        ("Animal Accomplice", "familiar"),
        ("Beastmaster Dedication", "animal companion"),
        ("Cavalier Dedication", "animal companion"),
        ("Mammoth Lord Dedication", "animal companion"),
        ("Unicorn Rider Dedication", "animal companion"),
        ("Animal Companion (Ranger)", "animal companion"),
    ],
)
def test_feats_that_grant_a_companion(conn, feat, kind):
    companions = derived(conn, cls="Fighter", level=6, feats=[feat])["companions"]
    other = ({"familiar", "animal companion"} - {kind}).pop()
    assert companions[kind] is True
    assert companions[other] is False
    assert companions["pet"] is (kind == "familiar")


def test_feats_that_only_mention_a_companion(conn):
    names = ["Rough Rider", "Swarmkeeper Dedication", "Captain Dedication", "Bonded Animal", "Minion Guise"]
    companions = derived(conn, cls="Fighter", level=6, feats=names)["companions"]
    assert not any(companions.values()) and None not in companions.values()


def test_a_basic_pet_is_not_a_familiar(conn):
    """"A familiar is different from a basic pet" (Player Core pg. 212)."""
    companions = derived(conn, cls="Fighter", level=1, feats=["Elver Pet"])["companions"]
    assert companions["pet"] is True
    assert companions["familiar"] is False


def test_companions_from_class_features(conn):
    witch = derived(conn, cls="Witch", level=1, feats=[])["companions"]
    assert witch["familiar"] is True
    shaman = derived(conn, cls="Animist", level=1, specials=["Shaman"])["companions"]
    assert shaman["familiar"] is True
    druid = derived(conn, cls="Druid", level=1, specials=["Animal Order"])["companions"]
    assert druid["animal companion feat"] is True
    assert druid["familiar"] is False


def test_an_unrecorded_subclass_leaves_companions_open(conn):
    druid = derived(conn, cls="Druid", level=1)["companions"]
    assert druid["animal companion"] is None and druid["familiar"] is None
    wizard = derived(conn, cls="Wizard", level=1)["companions"]
    assert wizard["familiar"] is None and wizard["animal companion"] is False
    assert passive_traits.derive(conn, {"class": "Fighter"})["companions"]["familiar"] is None


def test_senses_come_from_feats_as_well_as_heritage(conn):
    assert derived(conn, ancestry="Human", heritage="Nephilim")["vision"] == "low-light-vision"
    assert derived(conn, ancestry="Elf", heritage="Nephilim")["vision"] == "darkvision"
    assert derived(conn, ancestry="Orc", feats=["Orc Sight"])["vision"] == "darkvision"
    assert "scent" in derived(conn, ancestry="Catfolk", heritage="Hunting Catfolk")["senses"]
    raging = derived(conn, ancestry="Human", cls="Barbarian", feats=["Acute Vision", "Acute Scent"])
    assert raging["vision"] == "normal" and "scent" not in raging["senses"]
    assert check("darkvision", {}, raging) is None
    assert check("darkvision", {}, derived(conn, ancestry="Human")) is False


def test_body_facts_come_from_the_rules_data(conn):
    lizardfolk = derived(
        conn, ancestry="Lizardfolk", heritage="Wetlander Lizardfolk", feats=["Iruxi Armaments (Fangs)"]
    )
    assert lizardfolk["speeds"] == {"swim": 15}
    assert {"claw", "fang"} <= lizardfolk["unarmed_attacks"]
    assert "tail" not in lizardfolk["unarmed_attacks"]
    assert lizardfolk["size"] == "medium"
    assert derived(conn, ancestry="Leshy")["size"] == "small"
    assert derived(conn, ancestry="Poppet", heritage="Toy Poppet")["size"] == "tiny"
    assert derived(conn, ancestry="Automaton")["size"] is None
    assert {"plant", "wood"} <= derived(conn, ancestry="Human", heritage="Dryad Nymph")["creature_traits"]
    # Flight that has to be switched on isn't a Speed the character has.
    assert "fly" not in derived(conn, ancestry="Sprite", feats=["Evanescent Wings"])["speeds"]


def test_beastmaster_and_familiar_master_open_the_feats_that_need_them(conn):
    def status(feat: str, **character) -> str:
        row = conn.execute("SELECT id FROM entries WHERE pack = 'feats' AND name = ?", (feat,)).fetchone()
        base = {"class": "Fighter", "level": 12, "ancestry": "Goblin", "feats": []}
        return build_tools.check_prerequisite({**base, **character}, row["id"])["status"]

    beastmaster = {"feats": [["Beastmaster Dedication"]]}
    assert status("Fell Rider", **beastmaster) == "eligible"
    assert status("Fell Rider") == "ineligible"
    assert status("Stealthy Companion", **beastmaster) == "ineligible"  # Camouflage
    assert status("Mature Animal Companion (Ranger)", **beastmaster) == "unconfirmed"
    elementalist = ["Elementalist Dedication"]
    assert status("Elemental Familiar", feats=[elementalist, ["Familiar Master Dedication"]]) == "eligible"
    assert status("Elemental Familiar", feats=[elementalist]) == "ineligible"


def test_ingested_passive_trait_rows(conn):
    rows = conn.execute("SELECT raw_text FROM prerequisites WHERE kind = 'passive_trait'").fetchall()
    if not rows:
        pytest.skip("Database predates the passive-trait prerequisites; re-run the ingestion.")
    texts = {r["raw_text"] for r in rows}
    assert {"you have a swim Speed", "Tiny size", "You speak Muan", "jaws unarmed attack"} <= texts
