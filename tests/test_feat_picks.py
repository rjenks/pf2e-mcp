"""Feats and skills that a background, heritage, class feature or feat leaves to
the player (#141, #144): asked for, checked, and never dropped."""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import (
    build_tools, character, character_import, character_replay, entry_choices, feat_skill_grants, feat_picks,
)


def _document(cls: str = "fighter", level: int = 1, *picks: tuple, automatic: dict | None = None, **build) -> dict:
    """`picks` are (level, choice)."""
    plan = {n: {"level": n, "choices": []} for n in range(1, level + 1)}
    for at, choice in picks:
        plan[at]["choices"].append(choice)
    for at, slugs in (automatic or {}).items():
        plan[at]["automatic"] = slugs
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": level},
        "build": {
            "ancestry": "human", "heritage": "skilled-human", "background": "acolyte", "class": cls, **build
        },
        "plan": list(plan.values()),
    }


def _other(pick: str, giver: str | None = None, parameter: str | None = None) -> dict:
    return {
        "slot": "other", "pick": pick, **({"grantedBy": giver} if giver else {}),
        **({"parameter": parameter} if parameter else {}),
    }


def _skill(pick, giver: str | None = None) -> dict:
    return {"slot": "skillTraining", "pick": pick, **({"grantedBy": giver} if giver else {})}


@pytest.fixture
def replay(conn):
    return lambda document, level=None: character_replay.at_level(document, level, conn)


def _awarded(state: dict) -> list[str]:
    return [f[0] for f in state["feats"] if f[2] == "Awarded Feat"]


def _notes(state: dict, about: str) -> list[str]:
    return [note for note in state["_derivation"]["notes"] if about in note]


def _open(state: dict) -> list[tuple[str, int, int]]:
    return [(p["granted_by"], p["level"], p["count"]) for p in state["_derivation"]["open_feat_picks"]]


# ---------------------------------------------------------------- the audit

#: "You gain a skill feat of your choice", "select two 1st-level impulse feats".
_GIVES = re.compile(
    r"\b(?:gain|select|choose|get|receive|learn|grant)s?(?: you)? (?:also )?"
    r"(?:(?:your choice of|any one|any|one|two|three|a|an|another|bonus|different|single|additional|extra|of|the) )*?"
    r"(?:your choice of|any one|any|one|two|three|a|an|another|single|additional)\b(?: [\w'’/-]+){0,7}? feats?\b"
    r"(?! or other)", re.IGNORECASE,
)
#: Sentences that give no feat, or one that is known: Additional Lore, whose Lore
#: is a skill pick; the skill feat that goes with a background's skill; what a
#: heritage lets its ancestry feats be; the limits on a dedication; a rule on
#: feats taken otherwise.
_NO_CHOICE = re.compile(
    r"Additional Lore|: [A-Z][\w' ]+ if you chose|whenever you gain an ancestry feat|[Ww]hen you gain an ancestry feat"
    r"|(?:can't|cannot) select another dedication|to replace the (?:skill|bonus) feat|^Each time"
    r"|can (?:also )?(?:gain|learn) additional \w+(?: \w+)? through|from a gnome ancestry feat|benefit for a deviant feat",
)
#: Entries whose text matches and that give no feat for good which is missing.
_KNOWN = {
    # For a day, a turn or a casting.
    "combat-flexibility", "improved-flexibility", "ultimate-flexibility", "arodens-innovation",
    "flexible-transmogrification", "cascade-bearers-flexibility", "cutting-without-blade", "enhance-spell",
    "haunting-memories", "inscribed-with-elders-deeds",
    # Slots that the class's own schedule has.
    "skillful-lessons", "stylish-tricks",
    # Decided by the subclass option.
    "druidic-order", "muses", "oracular-curse",
    # `feat_picks._gate_offers`.
    "kinetic-gate", "impulses",
    # The eidolon's, not the character's.
    "skilled-partner",
    # Not about gaining a feat.
    "arcane-shroud", "beast-lord-dedication", "draconic-paragon", "dragon-disciple-dedication", "fadrim", "hag-claws",
    "magaambyan-attendant-dedication", "malleable-mental-forge", "pet", "reset-the-past", "spell-trickster-dedication",
    "tattooed-historian-dedication", "versatile-mutation",
    # Adopted Ancestry, by a rule element.
    "remnants-of-the-past",
}


@pytest.fixture(scope="module")
def givers(conn) -> list[dict]:
    return [
        {**dict(row), "system": json.loads(row["raw_json"])["system"]} for row in conn.execute(
            "SELECT id, slug, name, pack, level, description, raw_json FROM entries WHERE pack IN "
            "('heritages', 'class-features', 'ancestry-features', 'backgrounds', 'feats')"
        )
    ]


def test_every_feat_of_the_players_choice_is_known(givers):
    """Fails on a text that gives one which neither the rules data nor
    `entry_choices.FROM_TEXT` has."""
    offering, unknown = set(), {}
    for entry in givers:
        if entry_choices.feats_offered(entry):
            offering.add(entry["slug"])
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", feat_skill_grants.clean(entry["description"] or "")):
            if _GIVES.search(sentence) and not _NO_CHOICE.search(sentence) and entry["slug"] not in _KNOWN:
                unknown[entry["slug"]] = sentence
    assert unknown == {}
    assert len(offering) > 90
    assert {
        "ancient-elf", "versatile-human", "fury-instinct", "experimental-spellshaping",
        "school-of-unified-magical-theory", "natural-ambition", "general-training", "corpse-stitcher",
    } <= offering
    # None that upstream has removed.
    slugs = {entry["slug"] for entry in givers}
    assert entry_choices.FROM_TEXT.keys() <= slugs
    assert entry_choices.PARAMETERS.keys() | entry_choices.BY_DEITY <= slugs


def test_every_offer_can_be_met(conn, givers):
    """The feats named exist, and each offer has words for what it is."""
    known = {value for row in conn.execute("SELECT id, slug FROM entries WHERE pack = 'feats'") for value in row}
    for entry in givers:
        for offered in entry_choices.feats_offered(entry):
            assert set(offered.listed) <= known, entry["slug"]
            assert offered.instead_of is None or offered.instead_of in known, entry["slug"]
            assert offered.listed or feat_picks._kind(offered, 10) != "feat", entry["slug"]


def test_every_background_gives_its_feat_or_says_what_is_missing(conn, replay):
    """No background whose text gives a feat may have neither the feat nor a
    note, whatever its rule elements look like. tests/test_awarded_feats.py has
    those that always give the same one."""
    always = {row["slug"] for row in conn.execute(
        "SELECT b.slug FROM item_grants g JOIN entries b ON b.id = g.granter_id AND b.pack = 'backgrounds' "
        "JOIN entries f ON f.id = g.granted_id AND f.pack = 'feats' WHERE coalesce(g.predicate, '') = ''"
    )} | {row["slug"] for row in conn.execute(
        "SELECT slug FROM entries WHERE pack = 'backgrounds' AND json_extract(raw_json, '$.system.items') LIKE '%feats-srd%'"
    )}
    silent, seen = [], 0
    for row in conn.execute("SELECT slug, name, description FROM entries WHERE pack = 'backgrounds'").fetchall():
        text = feat_skill_grants.clean(row["description"] or "")
        if row["slug"] in always or not re.search(r"\bfeats?\b", text):
            continue
        seen += 1
        state = replay(_document(background=row["slug"]))
        if not _awarded(state) and not _notes(state, row["name"]):
            silent.append(row["slug"])
    assert silent == []
    assert seen >= 30


# --------------------------------------------------------------- backgrounds

@pytest.mark.parametrize("background, picks, feats", [
    ("money-counter", [_skill("society", "money-counter")], ["Eye for Numbers"]),
    ("money-counter", [_skill("thievery", "money-counter")], ["Subtle Theft"]),
    # Among the free picks, with no other of the background's options there.
    ("money-counter", [_skill(["thievery", "athletics", "arcana", "nature"])], ["Subtle Theft"]),
    ("streetfood-vendor", [_skill("society", "streetfood-vendor")], ["Seasoned"]),
    ("scholar", [_skill("religion", "scholar")], ["Assurance (Religion)"]),
    ("driver", [_skill("piloting-lore", "driver")], ["Assurance (Piloting Lore)"]),
    ("aeronaut", [], ["Assurance (Piloting Lore)"]),
    ("corpse-stitcher", [_other("stitch-flesh", "corpse-stitcher")], ["Stitch Flesh"]),
    ("hermean-heritor", [_other("multilingual", "hermean-heritor")], ["Multilingual"]),
    # Bitter's family has another feat, outgoing's the background's own.
    ("willowshore-urchin", [], ["Charming Liar"]),
    ("willowshore-urchin", [_other("willowshore-urchin", None, "bitter")], ["Intimidating Glare"]),
])
def test_what_a_background_gives(conn, replay, background, picks, feats):
    document = _document(background=background)
    document["plan"][0]["choices"] = picks
    state = replay(document)
    assert _awarded(state) == feats
    name = conn.execute("SELECT name FROM entries WHERE slug = ? AND pack = 'backgrounds'", (background,)).fetchone()[0]
    assert _notes(state, name) == []


@pytest.mark.parametrize("background, words", [
    ("streetfood-vendor", ("Crafting", "Society", "skillTraining")),
    ("money-counter", ("Society", "Thievery")),
    ("corpse-stitcher", ("Risky Surgery", "Stitch Flesh", "'other'")),
    ("hermean-heritor", ("Assurance", "Multilingual")),
])
def test_a_backgrounds_open_choice_is_one_note(conn, replay, background, words):
    state = replay(_document(background=background))
    name = conn.execute("SELECT name FROM entries WHERE slug = ? AND pack = 'backgrounds'", (background,)).fetchone()[0]
    [note] = _notes(state, name)
    assert all(word in note for word in words)


def test_a_skill_that_could_be_either_is_asked_for(replay):
    state = replay(_document("fighter", 1, (1, _skill(["thievery", "society", "arcana", "nature"])),
                             background="money-counter"))
    assert _awarded(state) == []
    assert _notes(state, "Money Counter")


def test_the_deitys_skill_decides_raised_by_belief(replay):
    """Pharasma's divine skill is Medicine."""
    assert _awarded(replay(_document(background="raised-by-belief", deity="pharasma"))) == ["Assurance (Medicine)"]


# ----------------------------------------------- feats of the player's choice

@pytest.mark.parametrize("cls, build, giver", [
    ("fighter", {"ancestry": "elf", "heritage": "ancient-elf"}, "ancient-elf"),
    ("fighter", {"heritage": "versatile-human"}, "versatile-human"),
    ("barbarian", {"subclasses": {"barbarian-instinct": "fury-instinct"}}, "fury-instinct"),
    ("wizard", {"subclasses": {"wizard-arcane-thesis": "experimental-spellshaping"}}, "experimental-spellshaping"),
    ("wizard", {"subclasses": {"wizard-arcane-school": "school-of-unified-magical-theory"}},
     "school-of-unified-magical-theory"),
])
def test_an_unrecorded_feat_is_asked_for(replay, cls, build, giver):
    document = _document(cls, 1, **build)
    assert (giver, 1, 1) in _open(replay(document))
    [pick] = [p for p in build_tools.get_level_up_choices(document, 1)["unlocks"]["open_feat_picks"]
              if p["granted_by"] == giver]
    assert pick["kind"].startswith("1st-level") or "dedication" in pick["kind"]
    assert giver in pick["reason"]
    assert pick["reason"] in build_tools.validate_build(document)["warnings"]
    assert not [
        p for p in build_tools.get_level_up_choices(document, 2)["unlocks"]["open_feat_picks"] if p["level"] == 1
    ]


def test_a_recorded_feat_settles_it(replay):
    for giver in ("versatile-human", None):
        state = replay(_document("fighter", 1, (1, _other("toughness", giver)), heritage="versatile-human"))
        assert _open(state) == [] and _notes(state, "Versatile") == []
        assert _awarded(state).count("Toughness") == 1


@pytest.mark.parametrize("pick, problem", [("sentinel-dedication", "1st-level general feat"), ("incredible-initiative", None)])
def test_a_feat_that_the_giver_does_not_allow_is_kept_and_reported(conn, replay, pick, problem):
    document = _document("fighter", 1, (1, _other(pick, "versatile-human")), heritage="versatile-human")
    state = replay(document)
    assert len([n for n in _awarded(state) if n.lower().replace(" ", "-") == pick]) == 1
    assert _open(state) == []
    found = _notes(state, "Versatile Human")
    assert len(found) == bool(problem)
    if problem:
        assert problem in found[0]
        assert found[0] in build_tools.validate_build(document)["warnings"]
        issues = character.validate_document(document, conn)["issues"]
        assert ("feat_pick", "/plan/0/choices/0") in [(i["code"], i["path"]) for i in issues]


def test_the_prerequisites_of_a_chosen_feat_are_checked():
    """Ancient Elf waives the level of the dedication, not Intelligence +2."""
    document = _document("fighter", 1, (1, _other("wizard-dedication", "ancient-elf")),
                         ancestry="elf", heritage="ancient-elf")
    [warning] = [w for w in build_tools.validate_build(document)["warnings"] if "Ancient Elf" in w]
    assert "Intelligence +2" in warning
    document["plan"][0]["attributeBoosts"] = {"background": ["int", "dex"], "free": ["int", "dex", "con", "str"]}
    assert not [w for w in build_tools.validate_build(document)["warnings"] if "Ancient Elf" in w]


def test_a_feat_that_gives_a_feat(replay):
    pick = {"slot": "ancestryFeat", "pick": "natural-ambition"}
    assert ("natural-ambition", 1, 1) in _open(replay(_document("fighter", 1, (1, pick))))
    for choices in ([{**pick, "parameter": "sudden-charge"}], [pick, _other("sudden-charge", "natural-ambition")]):
        state = replay(_document("fighter", 1, *((1, c) for c in choices)))
        assert _open(state) == [] and _notes(state, "Natural Ambition") == []


def test_the_thresholds_of_a_kineticist(replay):
    gate = {"subclasses": {"kineticist-kinetic-gate": "fire-gate"}}
    state = replay(_document("kineticist", 17, **gate))
    assert [(giver, at) for giver, at, _ in _open(state) if "threshold" in giver] == [
        ("gates-threshold", 5), ("second-gates-threshold", 9), ("third-gates-threshold", 13),
        ("fourth-gates-threshold", 17),
    ]
    assert [count for giver, at, count in _open(state) if at == 1 and giver == "fire-gate"] == [2]
    state = replay(_document("kineticist", 5, (5, _other("burning-jet", "gates-threshold")), **gate))
    assert "gates-threshold" not in [giver for giver, _, _ in _open(state)]
    assert _notes(state, "Threshold") == []
    # After forking the path, it is one of the new element's.
    fork = {"slot": "subclass", "pick": "air-gate"}
    state = replay(_document("kineticist", 5, (5, fork), (5, _other("burning-jet", "gates-threshold")), **gate))
    [note] = _notes(state, "Threshold")
    assert "an air impulse feat of 5th level or lower" in note


def test_a_feat_only_listed_as_automatic(replay):
    listed = {1: ["toughness", "shield-block"]}
    state = replay(_document(heritage="versatile-human", automatic=listed))
    # Shield Block is the fighter's own.
    [note] = _notes(state, "automatic")
    assert "Toughness" in note
    state = replay(_document("fighter", 1, (1, _other("toughness", "versatile-human")),
                             heritage="versatile-human", automatic=listed))
    assert _notes(state, "automatic") == []


# ------------------------------------------- the Beginner Box's Warden Human

def test_the_benefit_of_a_warden_human(replay):
    def state(option: str | None) -> dict:
        picks = [(1, _other("warden-human-bb", None, option))] if option else []
        return replay(_document("wizard", 1, *picks, heritage="warden-human-bb"))

    plain = state(None)
    [note] = _notes(plain, "Warden Human")
    assert "hp, fortitude, armor" in note
    assert ("warden-human-bb", 1) in [
        (p["pick"], p["level"]) for p in plain["_derivation"]["open_rank_picks"]
    ]
    for option, change in (("hp", {}), ("fortitude", {"fortitude": 4}), ("armor", {"medium": 2})):
        with_it = state(option)
        assert _notes(with_it, "Warden Human") == []
        raised = {k: v for k, v in with_it["proficiencies"].items() if v != plain["proficiencies"][k]}
        assert raised == change, option
        assert (with_it["attributes"]["bonushp"] > plain["attributes"]["bonushp"]) == (option == "hp")
    assert _notes(state("speed"), "Warden Human")


# ------------------------------------------------------------- Pathbuilder

_FREE = _skill(["athletics", "nature", "arcana"])


@pytest.mark.parametrize("build, pick", [
    ({"background": "money-counter"}, _skill("society", "money-counter")),
    ({"background": "scholar"}, _skill("religion", "scholar")),
    ({"background": "willowshore-urchin"}, _other("willowshore-urchin", None, "bitter")),
    ({"background": "corpse-stitcher"}, _other("stitch-flesh", "corpse-stitcher")),
    ({"heritage": "versatile-human"}, _other("toughness", "versatile-human")),
    *(({"class": "wizard", "heritage": "warden-human-bb"}, _other("warden-human-bb", None, option))
      for option in ("hp", "fortitude", "armor")),
])
def test_a_pathbuilder_trip_keeps_the_choice(conn, replay, build, pick):
    build = dict(build)
    document = _document(build.pop("class", "fighter"), 1, (1, pick), (1, _FREE), **build)
    back = character_import.from_pathbuilder(character_import.to_pathbuilder(document, None, conn), conn)
    recorded = [{k: v for k, v in c.items() if k not in ("status", "note")} for c in back["plan"][0]["choices"]]
    assert pick in recorded
    assert "open_feat_picks" not in back["_import"]
    assert "proficiencyOverrides" not in back
    before, after = replay(document), replay(back)
    assert after["proficiencies"] == before["proficiencies"]
    assert after["attributes"] == before["attributes"]
    assert sorted(_awarded(after)) == sorted(_awarded(before))


def test_an_import_says_what_the_export_does_not_show(conn):
    export = character_import.to_pathbuilder(
        _document("fighter", 1, (1, _FREE), background="money-counter", heritage="versatile-human"), None, conn
    )
    found = character_import.from_pathbuilder(export, conn)["_import"]["open_feat_picks"]
    assert len(found) == 2
    assert "Money Counter" in " ".join(found) and "Versatile Human" in " ".join(found)
    # The export itself, too.
    listed = build_tools.get_level_up_choices(export["build"], 1)["unlocks"]["open_feat_picks"]
    assert [pick["granted_by"] for pick in listed] == ["versatile-human"]


# ----------------------------------------------- feats a class archetype bars

def test_a_flexible_spellcaster_is_not_offered_the_barred_feats():
    """Reprepare Spell is among those that Flexible Spell Preparation rules out."""
    dedication = {"slot": "classFeat", "pick": "flexible-spellcaster-dedication"}

    def listed(*picks: tuple) -> tuple[set[str], str]:
        found = build_tools.list_available_feats(_document("wizard", 18, *picks), "class", 18)
        return {f["name"] for f in found["available"] + found["unconfirmed"]}, found.get("note") or ""

    names, note = listed()
    assert "Reprepare Spell" in names and "Reprepare Spell" not in note
    names, note = listed((2, dedication))
    assert "Reprepare Spell" not in names and "Reprepare Spell" in note
