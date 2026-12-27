"""Feats that come with a class feature, a subclass option or a background
(#97): which entries give one, at which level, and what replay, the sheet and
an export each make of it."""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import awarded_feats, build_tools, character_import, character_replay, passive_traits, sheet
from pf2e_mcp.server.passive_traits import strip_trailing_parenthetical


def _document(cls: str, level: int, subclasses: dict | None = None, picks: tuple = (), **build) -> dict:
    """`picks` are (level, slot, slug)."""
    plan = {n: {"level": n, "choices": []} for n in range(1, level + 1)}
    for at, slot, pick in picks:
        plan[at]["choices"].append({"slot": slot, "pick": pick})
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": level},
        "build": {
            "ancestry": "human", "background": "acolyte", "class": cls, "subclasses": subclasses or {}, **build
        },
        "plan": list(plan.values()),
    }


def _awarded(state: dict) -> dict[str, int]:
    return {feat[0]: feat[3] for feat in state["feats"] if feat[4] == "Granted Feat"}


@pytest.fixture
def replay(conn):
    return lambda document, level=None: character_replay.at_level(document, level, conn)


# --------------------------------------------------------- the whole database

#: Feats an option's rules name that the character doesn't simply have.
NOT_AWARDED = {
    # "your eidolon gains the Magical Understudy summoner feat" and the next.
    "fey-eidolon": {"Magical Understudy", "Magical Adept"},
    # Named as feats that the dedication changes.
    "vindicator": {"Domain Initiate", "Advanced Domain"},
    # One of several junctions the player chooses between.
    "air-gate": {"Experienced Smuggler"},
    "earth-gate": {"Hefty Hauler"},
    "fire-gate": {"Intimidating Glare"},
    "metal-gate": {"Quick Repair"},
    "water-gate": {"Underwater Marauder"},
    "wood-gate": {"Terrain Expertise"},
}


def _named_feats(option, feats: dict[str, str]) -> set[str]:
    """The feats an option's rule elements grant or its text says it gives."""
    rules = json.loads(option["raw_json"])["system"]["rules"]
    ids = {str(r.get("uuid")).rpartition(".")[2] for r in rules if r["key"] == "GrantItem"}
    for sentence in re.split(r"(?<=[.;])\s+|</p>|<br", option["description"]):
        if re.search(r"\bgains?\b|\bget\b|\breceive|\bgrants?\b", sentence):
            ids |= set(re.findall(r"feats-srd\.Item\.(\w+)\]", sentence))
    return {feats[id_] for id_ in ids if id_ in feats}


def test_every_feat_a_subclass_option_gives_is_listed(conn, replay):
    feats = {
        row["id"]: strip_trailing_parenthetical(row["name"]) for row in conn.execute(
            "SELECT id, name, raw_json FROM entries WHERE pack = 'feats'"
        ) if "dedication" not in json.loads(row["raw_json"])["system"]["traits"]["value"]
    }
    classes = [row["class_slug"] for row in conn.execute("SELECT DISTINCT class_slug FROM class_progression")]
    seen = 0
    for option in conn.execute(
        "SELECT slug, other_tags, description, raw_json FROM entries WHERE pack = 'class-features' "
        "AND other_tags LIKE '[\"%'"
    ).fetchall():
        named = _named_feats(option, feats)
        if not named:
            continue
        tags = json.loads(option["other_tags"])
        tag = next((t for t in tags if t != "class-archetype"), "class-archetype")
        other = "animist" if tag == "animistic-practice" else "fighter"
        cls = next((c for c in classes if tag.startswith(f"{c}-")), other)
        # Pharasma's favored weapon, the dagger, is simple and deals d4.
        state = replay(_document(cls, 20, {tag: option["slug"]}, deity="pharasma"))
        listed = {strip_trailing_parenthetical(n) for n in (*_awarded(state), *state["specials"])}
        assert not named - listed - NOT_AWARDED.get(option["slug"], set()), option["slug"]
        assert not listed & NOT_AWARDED.get(option["slug"], set()), option["slug"]
        seen += 1
    assert seen > 45


def test_the_feats_known_only_from_text_are_real_and_have_no_rule_element(conn):
    for slug, awards in awarded_feats.TEXT_ONLY.items():
        option = conn.execute(
            "SELECT raw_json FROM entries WHERE pack IN ('backgrounds', 'class-features') AND slug = ?", (slug,)
        ).fetchone()
        for feat, _ in awards:
            row = conn.execute("SELECT id, name FROM entries WHERE pack = 'feats' AND slug = ?", (feat,)).fetchone()
            assert row["name"] in option["raw_json"], (slug, feat)
            rules = json.loads(option["raw_json"])["system"]["rules"]
            assert not [r for r in rules if r["key"] == "GrantItem" and str(r["uuid"]).endswith(row["id"])], slug


def test_every_feat_a_background_always_gives_is_listed(conn, replay):
    """Some have theirs in a rule element, not in the background's item list."""
    seen = 0
    for row in conn.execute(
        "SELECT b.slug, f.name FROM item_grants g JOIN entries b ON b.id = g.granter_id AND b.pack = 'backgrounds' "
        "JOIN entries f ON f.id = g.granted_id AND f.pack = 'feats' WHERE coalesce(g.predicate, '') = ''"
    ).fetchall():
        # Some with what it was chosen for: "Terrain Expertise (Forest)".
        listed = [f[0].partition(" (")[0] for f in replay(_document("fighter", 1, background=row["slug"]))["feats"]]
        assert listed.count(row["name"]) == 1, row["slug"]
        seen += 1
    assert seen > 15


def test_a_background_gives_its_feat_at_1st_level(conn, replay):
    """Whatever level the data puts on the grant: Archival Assistant's has a 2,
    but "You gain the Assured Identification skill feat"."""
    later = re.compile(r"(?:at|reach|once you're) (?:\d+)(?:st|nd|rd|th)[^.]*\bfeat\b", re.IGNORECASE)
    levelled = []
    for row in conn.execute("SELECT slug, description, raw_json FROM entries WHERE pack = 'backgrounds'"):
        assert not later.search(passive_traits._plain_text(row["description"])), row["slug"]
        items = json.loads(row["raw_json"])["system"].get("items") or {}
        levelled += [(row["slug"], i["name"]) for i in items.values() if (i.get("level") or 1) > 1]
    assert ("archival-assistant", "Assured Identification") in levelled
    for slug, feat in levelled:
        document = _document("fighter", 1, background=slug)
        assert [f[3] for f in replay(document)["feats"] if f[0] == feat] == [1], slug
        held = passive_traits.recorded_entries(conn, {"level": 1, "background": conn.execute(
            "SELECT name FROM entries WHERE pack = 'backgrounds' AND slug = ?", (slug,)).fetchone()["name"]})
        assert feat in {e["name"] for e in held.held.values()}


# ------------------------------------------------- which, and at which level

@pytest.mark.parametrize("cls, subclasses, expected", [
    ("swashbuckler", {"swashbuckler-style": "battledancer"}, {"Fascinating Performance": 1}),
    ("cleric", {"cleric-doctrine": "cloistered-cleric"}, {"Domain Initiate": 1}),
    ("oracle", {"oracle-mystery": "time"}, {"Trance of Celerity": 1}),
    ("guardian", {}, {"Diehard": 3}),
    ("wizard", {"wizard-arcane-school": "runelord"}, {"Advanced School Spell": 8}),
    ("animist", {"animistic-practice": "shaman"}, {
        "Spirit Familiar (Animist)": 1, "Pet": 1, "Enhanced Familiar": 2, "Incredible Familiar (Animist)": 9,
    }),
    # A second epithet, at 7th, is what gives this.
    ("exemplar", {"exemplar-dominion-epithet": "whose-cry-is-thunder"}, {"Energized Spark": 7}),
])
def test_a_feat_comes_at_the_level_its_source_gives_it(replay, cls, subclasses, expected):
    document = _document(cls, 20, subclasses)
    assert _awarded(replay(document)) == expected
    for level in {at for at in expected.values() if at > 1}:
        before = {name: at for name, at in expected.items() if at < level}
        assert _awarded(replay(document, level - 1)) == before


def test_a_feat_that_is_also_a_class_feature_is_not_listed_twice(replay):
    state = replay(_document("fighter", 1))
    assert "Shield Block" in state["specials"] and not _awarded(state)


def test_a_dedication_that_takes_the_2nd_level_class_feat_is_not_awarded(replay):
    document = _document("rogue", 2, {"rogue-racket": "avenger"}, deity="pharasma")
    assert not [name for name in _awarded(replay(document)) if "Dedication" in name]


@pytest.mark.parametrize("cls, picks, subclasses, absent", [
    # "You gain a 1st-level feat that lists that order as a prerequisite", which
    # the player picks.
    ("druid", ((2, "classFeat", "order-explorer"),), {"druid-order": ["storm-order", "leaf-order"]}, "Leshy Familiar"),
    ("fighter", ((2, "classFeat", "bard-dedication"),), {"bard-muse": "enigma"}, "Bardic Lore"),
])
def test_an_option_gained_through_a_feat_gives_no_feat(replay, cls, picks, subclasses, absent):
    awarded = _awarded(replay(_document(cls, 2, subclasses, picks)))
    assert absent not in awarded
    assert ("Storm Born" in awarded) == (cls == "druid")


@pytest.mark.parametrize("deity, warpriest, vindicator", [
    ("pharasma", True, True),  # dagger: simple, d4
    ("irori", True, True),  # fist
    ("iomedae", False, False),  # longsword: martial
])
def test_deadly_simplicity_goes_by_the_favored_weapon(replay, deity, warpriest, vindicator):
    for cls, tag, option, expected in (
        ("cleric", "cleric-doctrine", "warpriest", warpriest),
        ("ranger", "ranger-hunters-edge", "vindicator", vindicator),
    ):
        state = replay(_document(cls, 1, {tag: option}, deity=deity))
        assert ("Deadly Simplicity" in _awarded(state)) == expected, cls


def test_an_unknown_deity_leaves_deadly_simplicity_open(replay):
    state = replay(_document("cleric", 1, {"cleric-doctrine": "warpriest"}))
    assert _awarded(state) == {"Shield Block": 1}
    assert "gives Deadly Simplicity if the deity's favored weapon" in "\n".join(state["_derivation"]["notes"])


# ----------------------------------------------------------- what comes of it

def test_a_skill_the_feat_trains_is_trained(replay):
    """Bardic Lore, from the enigma muse."""
    assert ["Bardic", 2] in replay(_document("bard", 1, {"bard-muse": "enigma"}))["lores"]


@pytest.mark.parametrize("at, rows, note", [
    (1, [["Diehard", 1]], "gives at level 3"),
    (3, [["Diehard", 3]], "already gives"),
    (4, [["Diehard", 4], ["Diehard", 3]], "already gives"),
])
def test_a_feat_the_plan_records_as_well_is_noted(replay, at, rows, note):
    state = replay(_document("guardian", 5, picks=((at, "generalFeat", "diehard"),)))
    assert [[f[0], f[3]] for f in state["feats"] if f[0] == "Diehard"] == rows
    assert re.search(f"records Diehard at level {at}, which .* {note}", "\n".join(state["_derivation"]["notes"]))


def test_a_heritage_does_not_list_its_hide_as_a_feat(replay):
    state = replay(_document("fighter", 1, ancestry="nagaji", heritage="titan-nagaji"))
    assert "Titan Nagaji Scales" not in [f[0] for f in state["feats"]]


def test_an_export_has_the_feat_and_reads_back(conn):
    document = _document("swashbuckler", 1, {"swashbuckler-style": "battledancer"})
    exported = character_import.to_pathbuilder(document, None, conn)
    row = next(f for f in exported["build"]["feats"] if f[0] == "Fascinating Performance")
    assert row[2:4] == ["Awarded Feat", 1]
    back = character_import.from_pathbuilder(exported, conn)
    assert not back["_import"]["unresolved"]
    names = [f[0] for f in character_replay.at_level(
        {k: v for k, v in back.items() if not k.startswith("_")}, None, conn
    )["feats"]]
    assert names.count("Fascinating Performance") == 1


def test_an_export_lists_a_heritages_action_as_a_special(conn):
    """As Pathbuilder does: Energy Emanation is no feat there."""
    document = _document("fighter", 1, ancestry="dwarf", heritage="elemental-heart-dwarf")
    build = character_import.to_pathbuilder(document, None, conn)["build"]
    assert "Energy Emanation" in build["specials"]
    assert "Energy Emanation" not in [f[0] for f in build["feats"]]


def test_the_sheet_has_a_card_for_it(conn, tmp_path):
    path = tmp_path / "sheet.html"
    document = _document("swashbuckler", 1, {"swashbuckler-style": "battledancer"})
    result = sheet.render_character_sheet(document, str(path))
    assert not result["unresolved"]
    assert "compare your result to the Will DC of one observer" in re.sub(r"<[^>]+>|\s+", " ", path.read_text())


# ------------------------------------------- options chosen in a feat instead


def _export(cls: str, level: int, feats: list, specials: tuple = ()) -> dict:
    return {
        "name": "Test", "class": cls, "level": level, "ancestry": "Human", "background": "Acolyte",
        "abilities": {"str": 14, "dex": 14, "con": 14, "int": 14, "wis": 18, "cha": 18},
        "proficiencies": {}, "feats": feats, "specials": list(specials),
    }


#: (character, the feat its option doesn't give it)
OPTION_FEATS = {
    # "You don't gain the starting feat"
    "dedication, native": (
        _document("fighter", 4, {"bard-muse": "enigma"}, ((2, "classFeat", "bard-dedication"),)), "Bardic Lore"),
    "dedication, export": (_export("Fighter", 4, [["Bard Dedication", "Enigma", "Archetype Feat", 2]]), "Bardic Lore"),
    # "You gain a 1st-level feat that requires that muse"
    "multifarious muse, native": (
        _document("bard", 4, {"bard-muse": ["maestro", "enigma"]}, ((2, "classFeat", "multifarious-muse"),)),
        "Bardic Lore"),
    "multifarious muse, export": (
        _export("Bard", 4, [["Multifarious Muse", "Enigma", "Class Feat", 2]], ("Maestro",)), "Bardic Lore"),
    "order explorer, native": (
        _document("druid", 4, {"druid-order": ["leaf-order", "untamed-order"]}, ((2, "classFeat", "order-explorer"),)),
        "Untamed Form"),
    "order explorer, export": (
        _export("Druid", 4, [["Order Explorer (Untamed Order)", None, "Class Feat", 2]], ("Leaf Order",)),
        "Untamed Form"),
}


def _check(conn, character: dict, feat: str) -> tuple[str, bool]:
    """The feat's one prerequisite, and whether the character meets it."""
    [id_] = conn.execute("SELECT id FROM entries WHERE pack = 'feats' AND name = ?", (feat,)).fetchone()
    [check] = build_tools.check_prerequisite(character, id_)["checks"]
    return check["raw_text"], check["satisfied"]


def _held_feats(conn, character) -> set[str]:
    state = character_replay.at_level(character, None, conn) if "plan" in character else character
    return passive_traits.derive(conn, state)["granted_feats"]


@pytest.mark.parametrize("character, feat", OPTION_FEATS.values(), ids=OPTION_FEATS)
def test_an_option_chosen_in_a_feat_does_not_give_its_own_feat(conn, character, feat):
    assert feat.lower() not in _held_feats(conn, character)
    if "fighter" not in str(character).lower():
        # It is still one of their class's to pick.
        listed = build_tools.list_available_feats(character, "class")
        assert feat in {f["name"] for f in (*listed["available"], *listed["unconfirmed"])}
    if feat == "Untamed Form":
        assert _check(conn, character, "Anthropomorphic Shape") == ("Untamed Form", False)


@pytest.mark.parametrize("character, kept", [
    (OPTION_FEATS["multifarious muse, native"][0], "lingering composition"),
    (OPTION_FEATS["multifarious muse, export"][0], "lingering composition"),
    (OPTION_FEATS["order explorer, native"][0], "leshy familiar"),
    (OPTION_FEATS["order explorer, export"][0], "leshy familiar"),
    (_export("Bard", 4, [], ("Enigma",)), "bardic lore"),
])
def test_the_classs_own_option_still_gives_its_feat(conn, character, kept):
    assert kept in _held_feats(conn, character)


def test_a_dedications_muse_still_meets_a_prerequisite(conn):
    """"You can take that muse's feats", with Basic Muse's Whispers."""
    for case in ("dedication, native", "dedication, export"):
        assert _check(conn, OPTION_FEATS[case][0], "Bardic Lore") == ("enigma muse", True)


def test_a_later_feat_does_not_take_the_place_of_the_doctrines(conn, minimal):
    """A cloistered cleric has Domain Initiate from 1st level, and Liberty's
    Promise gives it again for another domain."""
    minimal["identity"]["currentLevel"] = 6
    minimal["build"].update({"class": "cleric", "subclasses": {"cleric-doctrine": "cloistered-cleric"}})
    minimal["plan"] = [{"level": n} for n in range(1, 6)] + [
        {"level": 6, "choices": [{"slot": "classFeat", "pick": "libertys-promise"}]}
    ]
    feats = character_replay.at_level(minimal, 6, conn)["feats"]
    assert sorted(f[3] for f in feats if f[0] == "Domain Initiate") == [1, 6]
