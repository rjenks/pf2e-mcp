"""Class archetypes: what each takes from its class, and gives instead (#140)."""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.ingestion import build
from pf2e_mcp.server import (
    build_tools, character_import, character_replay, class_archetypes, class_skills, passive_traits, sheet,
    spell_capacity, weapon_ranks,
)

TABLE = class_archetypes.TABLE
CLASSES = {
    "elemental-magic": "wizard", "flexible-spell-preparation": "wizard", "wellspring-magic": "sorcerer",
    **{slug: a.classes[0] for slug, a in TABLE.items() if not isinstance(a.classes, str)},
}
CASTERS = {
    "cleric": ("divine", "prepared", "wis"), "wizard": ("arcane", "prepared", "int"),
    "sorcerer": ("arcane", "spontaneous", "cha"),
}


def _dedication(conn, slug: str) -> str:
    return conn.execute(
        "SELECT slug FROM entries WHERE name = ? AND pack = 'feats'", (TABLE[slug].dedication,)
    ).fetchone()["slug"]


def _document(conn, slug: str | None, level: int, how: str = "subclass", cls: str = "", spells: dict | None = None):
    """`how` says where the archetype is recorded: its class feature as a
    `subclass`, in the `plan` or as an `other` choice, or only its dedication."""
    cls = cls or CLASSES[slug]
    plan = {n: {"level": n, "choices": []} for n in range(1, level + 1)}
    document = {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": level},
        "build": {
            "ancestry": "human", "heritage": "versatile-human", "background": "acolyte", "class": cls,
            "deity": "iomedae",
        },
        "plan": list(plan.values()),
    }
    if how == "subclass" and slug:
        document["build"]["subclasses"] = {TABLE[slug].tag: slug}
    elif how in ("plan", "other"):
        plan[1]["choices"].append({"slot": "subclass" if how == "plan" else "other", "pick": slug})
    if slug and level >= 2:
        plan[2]["choices"].append({"slot": "classFeat", "pick": _dedication(conn, slug)})
    if cls in CASTERS:
        tradition, kind, ability = CASTERS[cls]
        document["spellcasting"] = {"entries": [{
            "name": cls.title(), "tradition": tradition, "type": kind, "ability": ability,
            "spells": spells or {"0": ["light"]},
        }]}
    return document


def _state(conn, *args, **kwargs) -> dict:
    document = _document(conn, *args, **kwargs)
    return character_replay.at_level(document, document["identity"]["currentLevel"], conn)


def _export(conn, document: dict) -> dict:
    return character_import.to_pathbuilder(document, document["identity"]["currentLevel"], conn)


# ------------------------------------------------------------------ the table


def test_the_table_has_every_class_archetype(conn):
    """Those tagged as one, and those whose text says that a dedication must be
    the 2nd-level class feat, which War Magic needs for want of the tag."""
    found = {
        row["slug"] for row in conn.execute(
            "SELECT slug, other_tags, description FROM entries WHERE pack = 'class-features' "
            "AND (other_tags LIKE '%\"class-archetype\"%' OR description LIKE '%2nd-level class feat%')"
        )
        if "class-archetype" in (row["other_tags"] or "")
        or re.search(r"must (?:select|choose|take).{0,120}Dedication", row["description"])
    }
    assert found == TABLE.keys()
    suppressing = {
        row["slug"] for row in conn.execute(
            "SELECT slug, raw_json FROM entries WHERE raw_json LIKE '%suppressedFeatures%'"
        ) if class_archetypes._suppressed(json.loads(row["raw_json"])["system"])
    }
    assert suppressing <= TABLE.keys()
    assert class_skills.CLASS_ARCHETYPES.keys() <= TABLE.keys()
    assert weapon_ranks._FIXED_GROUPS.keys() <= TABLE.keys()


@pytest.mark.parametrize("slug", TABLE)
def test_a_row_names_what_the_data_has(conn, slug):
    archetype = TABLE[slug]
    row = conn.execute(
        "SELECT name, other_tags, raw_json FROM entries WHERE slug = ? AND pack = 'class-features'", (slug,)
    ).fetchone()
    assert row["name"] == archetype.name
    tags = set(json.loads(row["other_tags"] or "[]")) - {class_archetypes.GROUP}
    assert tags == ({archetype.tag} - {class_archetypes.GROUP})
    assert _dedication(conn, slug)
    for feature in {*archetype.moved, *archetype.denied, *archetype.added}:
        assert conn.execute(
            "SELECT 1 FROM entries WHERE slug = ? AND pack IN ('class-features', 'classes')", (feature,)
        ).fetchone(), feature
    for feat in archetype.barred:
        assert conn.execute("SELECT 1 FROM entries WHERE name = ? AND pack = 'feats'", (feat,)).fetchone(), feat


@pytest.mark.parametrize("slug, classes", [
    ("flexible-spell-preparation", {"cleric", "druid", "witch", "wizard"}),
    ("wellspring-magic", {"bard", "oracle", "psychic", "sorcerer", "summoner"}),
    ("elemental-magic", {"druid", "magus", "sorcerer", "summoner", "witch", "wizard"}),
    ("war-magic", {"wizard"}),
])
def test_which_classes_can_take_it(conn, slug, classes):
    every = [r["class_slug"] for r in conn.execute("SELECT class_slug FROM class_progression")]
    assert {c for c in every if class_archetypes.open_to(conn, TABLE[slug], c)} == classes


# ---------------------------------------------------------------- spell slots


def test_the_battle_harbingers_slots_are_those_of_its_table(conn):
    text = conn.execute("SELECT raw_json FROM entries WHERE slug = 'battle-creed'").fetchone()["raw_json"]
    tables = re.findall(r"<table.*?</table>", json.loads(text)["system"]["description"]["value"], re.DOTALL)
    printed = next(filter(None, map(build._parse_spell_slot_table, tables)))
    assert len(printed) == 20
    for level, row in printed.items():
        cleric = {"class": "Cleric", "level": level, "specials": ["Battle Creed"]}
        slots = spell_capacity.character_slots(conn, cleric, "cleric")
        assert slots == {"cantrips": 5, **row}


@pytest.mark.parametrize("slug, level, slots, cantrips, highest", [
    ("battle-creed", 1, {"1": 1}, 5, 1),
    ("battle-creed", 5, {"2": 2, "3": 2}, 5, 3),
    ("battle-creed", 19, {"8": 2, "9": 2}, 5, 9),
    ("flexible-spell-preparation", 1, {"1": 2}, 3, 1),
    ("flexible-spell-preparation", 2, {"1": 2}, 4, 1),
    ("flexible-spell-preparation", 5, {"1": 2, "2": 2, "3": 2}, 5, 3),
    ("flexible-spell-preparation", 19, {**{str(r): 2 for r in range(1, 10)}, "10": 1}, 5, 10),
    ("wellspring-magic", 1, {"1": 2}, 4, 1),
    ("wellspring-magic", 5, {"1": 3, "2": 3, "3": 2}, 4, 3),
    ("runelord", 5, {"1": 3, "2": 3, "3": 2}, 5, 3),
])
def test_slots_are_the_same_everywhere(conn, slug, level, slots, cantrips, highest):
    document = _document(conn, slug, level)
    offered = build_tools.list_available_spells(document, CASTERS[CLASSES[slug]][0])
    assert (offered["spell_slots"], offered["cantrips_known"], offered["max_rank"]) == (slots, cantrips, highest)
    assert max(s["rank"] for s in offered["spells"]) == highest

    unlocks = build_tools.get_level_up_choices(document, level)["unlocks"]["spell_slots"]
    assert unlocks["total"] == {**slots, "cantrips": cantrips}

    (caster,) = _export(conn, document)["build"]["spellCasters"]
    curriculum = slug == "runelord"
    assert caster["perDay"] == [
        cantrips + curriculum, *(slots.get(str(r), 0) + (curriculum and str(r) in slots) for r in range(1, 11))
    ]


def test_what_a_level_adds(conn):
    def changes(slug, level):
        return build_tools.get_level_up_choices(_document(conn, slug, 1), level)["unlocks"]["spell_slots"]

    creed = changes("battle-creed", 7)
    assert (creed["gained"], creed["lost"]) == ({"4": 2}, {"2": 2})
    assert changes("flexible-spell-preparation", 4)["gained"] == {"cantrips": 1}
    fighter = _document(conn, None, 3, cls="fighter")
    assert build_tools.get_level_up_choices(fighter, 3)["unlocks"]["spell_slots"] is None
    if spell_capacity.class_slots(conn, "animist", 3):
        animist = changes_of(conn, "animist", 3)
        assert animist["gained"] == {"2": 1} and animist["apparition"]["gained"] == {"2": 1}


def changes_of(conn, cls: str, level: int) -> dict:
    return build_tools.get_level_up_choices(_document(conn, None, level, cls=cls), level)["unlocks"]["spell_slots"]


def _too_many(conn, slug: str, level: int, spells: dict[int, list[str] | int]) -> list[str]:
    listed = {
        str(rank): n if isinstance(n, list) else ["fear" if rank else "light"] * n for rank, n in spells.items()
    }
    warnings = build_tools.validate_build(_document(conn, slug, level, spells=listed))["warnings"]
    return [w for w in warnings if " records " in w]


@pytest.mark.parametrize("slug, level, fits, over", [
    # Two spells and five auras, which only go into the font at the highest rank.
    ("battle-creed", 5, {0: 5, 2: 2, 3: ["fear"] * 2 + ["bless"] * 3 + ["bane"] * 2}, {1: 1}),
    ("battle-creed", 5, {3: 2}, {3: 3}),
    ("battle-creed", 5, {3: 2}, {3: ["fear"] * 2 + ["heal"]}),
    # As many as slots, with one of each rank from the curriculum, of any ranks.
    ("flexible-spell-preparation", 5, {0: 6, 1: 7, 2: 1, 3: 1}, {1: 8, 2: 1, 3: 1}),
    ("flexible-spell-preparation", 5, {0: 6}, {0: 7}),
    ("flexible-spell-preparation", 5, {3: 9}, {4: 1}),
    # Fewer slots, but "you learn spells as normal for your class".
    ("wellspring-magic", 5, {0: 4, 1: 4, 2: 4, 3: 3}, {0: 5}),
    ("wellspring-magic", 5, {1: 4}, {1: 5}),
])
def test_too_many_spells(conn, slug, level, fits, over):
    assert _too_many(conn, slug, level, fits) == []
    (warning,) = _too_many(conn, slug, level, over)
    assert TABLE[slug].name in warning and "accounted for" not in warning


def test_an_export_is_held_against_the_slots_it_states(conn):
    export = {
        "class": "Cleric", "level": 5, "specials": ["Battle Creed"], "feats": [],
        "spellCasters": [{
            "name": "Cleric", "spellcastingType": "prepared", "spells": [],
            "prepared": [{"spellLevel": 1, "list": ["Fear"]}], "perDay": [5, 1, 2, 2, 0, 0, 0, 0, 0, 0, 0],
        }],
    }
    assert spell_capacity.excess_spells(conn, export, "cleric", False) == []
    export["spellCasters"][0]["perDay"][1] = 0
    assert spell_capacity.excess_spells(conn, export, "cleric", False)


@pytest.mark.parametrize("slug", ["battle-creed", "flexible-spell-preparation", "wellspring-magic", "war-magic"])
def test_a_trip_through_pathbuilder_keeps_the_slots(conn, slug):
    export = _export(conn, _document(conn, slug, 5, spells={"0": ["light"], "3": ["fear"]}))
    # Pathbuilder may list only the dedication.
    export["build"]["specials"] = [s for s in export["build"]["specials"] if s != TABLE[slug].name]
    result = character_import.from_pathbuilder(export, conn)
    document = result.get("character") or result
    assert slug in document["build"]["subclasses"][TABLE[slug].tag]
    again = _export(conn, document)["build"]
    assert [c["perDay"] for c in again["spellCasters"]] == [c["perDay"] for c in export["build"]["spellCasters"]]


# --------------------------------------------------------- features and ranks


@pytest.mark.parametrize("slug", TABLE)
def test_it_applies_once_however_it_is_recorded(conn, slug):
    def facts(how):
        state = _state(conn, slug, 11, how)
        derivation = state["_derivation"]
        return (
            state["proficiencies"], sorted(state["specials"]), sorted(f[0] for f in state["feats"]),
            derivation["automatic_features"], derivation["class_archetype"], derivation["notes"],
        )

    expected = facts("subclass")
    assert expected[1].count(TABLE[slug].name) == 1 and expected[4] == TABLE[slug].name
    for how in ("plan", "other", "dedication"):
        assert facts(how) == expected, how
    # The plan's dedication, at 2nd level, makes it count at 1st.
    first = character_replay.at_level(_document(conn, slug, 11, "dedication"), 1, conn)
    assert TABLE[slug].name in first["specials"]


@pytest.mark.parametrize(
    "slug, how", [*((slug, "dedication") for slug in TABLE), ("flexible-spell-preparation", "other")]
)
def test_the_dedications_prerequisite_is_met(conn, slug, how):
    result = build_tools.validate_build(_document(conn, slug, 2, how))
    assert not [m for m in result["errors"] + result["warnings"] if "prerequisites" in m]


def test_a_dedication_beside_another_option_changes_nothing(conn):
    document = _document(conn, "battle-creed", 5, "dedication")
    document["build"]["subclasses"] = {"cleric-doctrine": "warpriest"}
    result = build_tools.validate_build(document)
    assert "'Battle Harbinger Dedication' prerequisites no longer met: battle creed" in result["errors"]
    assert any("nothing of Battle Creed is applied" in w for w in result["warnings"])
    assert build_tools.list_available_spells(document, "divine")["spell_slots"] == {"1": 3, "2": 3, "3": 2}
    # Nor does one of another class.
    document = _document(conn, "battle-creed", 5, "dedication", cls="druid")
    assert build_tools.validate_build(document)["errors"]
    assert character_replay.at_level(document, 5, conn)["_derivation"]["class_archetype"] is None


def test_there_is_only_one(conn):
    document = _document(conn, "battle-creed", 5)
    document["plan"][3]["choices"].append({"slot": "classFeat", "pick": "flexible-spellcaster-dedication"})
    state = character_replay.at_level(document, 5, conn)
    assert state["_derivation"]["class_archetype"] == "Battle Creed"
    assert any("can have only one" in note for note in state["_derivation"]["notes"])


@pytest.mark.parametrize("slug, gone", [
    ("avenger", ["Surprise Attack"]),
    ("battle-creed", ["Resolute Faith", "Miraculous Spell", "First Doctrine", "Final Doctrine"]),
    ("elemental-magic", ["Arcane School"]),
    ("runelord", ["Arcane Thesis"]),
    ("war-magic", ["Arcane School", "Arcane Bond", "Arcane Thesis", "Defensive Robes"]),
    ("warrior-of-legend", ["Shield Block"]),
])
def test_what_it_takes_away_is_gone(conn, slug, gone):
    state = _state(conn, slug, 19, "dedication")
    assert not {*gone} & {*state["specials"]}
    library = sheet._Library(conn)
    printed = {f["name"] for f in sheet._build_context(state, library, conn)["class_features"]}
    assert not {*gone} & printed
    # An export may list it all the same.
    listed = {**state, "specials": [*state["specials"], *gone]}
    listed.pop("_derivation")
    facts = passive_traits.derive(conn, listed)
    assert {name.lower() for name in gone} <= facts["replaced_features"]
    assert not {name.lower() for name in gone} & facts["granted"]


def test_a_warrior_of_legend_can_still_take_shield_block(conn):
    document = _document(conn, "warrior-of-legend", 3)
    document["plan"][2]["choices"].append({"slot": "generalFeat", "pick": "shield-block"})
    held = passive_traits.recorded_entries(conn, character_replay.at_level(document, 3, conn))
    assert [e["pack"] for e in held.held.values() if e["name"] == "Shield Block"] == ["feats"]


def test_the_creeds_take_the_place_of_the_doctrines(conn):
    features = _state(conn, "battle-creed", 19)["_derivation"]["automatic_features"]
    creeds = [f for f in features if "Creed" in f]
    assert creeds == [
        "L1 Initial Creed", "L5 Lesser Creed", "L9 Moderate Creed", "L11 Greater Creed", "L13 Major Creed",
        "L15 True Creed", "L19 Final Creed",
    ]
    given = build_tools.get_level_up_choices(_document(conn, "battle-creed", 8), 9)["auto_granted_features"]
    assert [g["name"] for g in given] == ["Moderate Creed"]


@pytest.mark.parametrize("slug, level, ranks", [
    ("battle-creed", 18, {"unarmored": 4, "light": 4, "medium": 4}),
    ("battle-creed", 19, {"unarmored": 6, "light": 6, "medium": 6, "classDC": 8}),
    # No Resolute Faith at 9th; True Creed makes them a master at 15th.
    ("battle-creed", 13, {"will": 4}),
    ("battle-creed", 15, {"will": 6}),
    ("light-mortar-innovation", 6, {"classDC": 2}),
    ("light-mortar-innovation", 7, {"classDC": 4}),
    ("light-mortar-innovation", 14, {"classDC": 4}),
    ("light-mortar-innovation", 15, {"classDC": 6}),
    ("war-magic", 10, {"unarmored": 2, "light": 2, "medium": 2}),
    ("war-magic", 13, {"unarmored": 4, "light": 4, "medium": 4}),
    ("warrior-of-legend", 1, {"heavy": 0, "medium": 2}),
    ("warrior-of-legend", 11, {"heavy": 0, "medium": 4}),
    ("warrior-of-legend", 17, {"heavy": 0, "medium": 6, "unarmored": 6}),
])
def test_ranks(conn, slug, level, ranks):
    document = _document(conn, slug, level)
    state = character_replay.at_level(document, level, conn)
    assert {key: state["proficiencies"].get(key, 0) for key in ranks} == ranks
    # Validation asks for no more, and the character as an export for no less.
    export = _export(conn, document)["build"]
    assert not [w for w in build_tools.validate_build(export)["warnings"] if "should be at least" in w]


def test_heavy_armor_can_come_from_elsewhere(conn):
    """Sentinel Dedication trains a character in heavy armor who is trained in
    light and medium armor, as this one is."""
    document = _document(conn, "warrior-of-legend", 6)
    document["plan"][5]["choices"].append({"slot": "classFeat", "pick": "sentinel-dedication"})
    assert character_replay.at_level(document, 6, conn)["proficiencies"]["heavy"] == 2


def test_a_spellshots_class_dc_goes_by_intelligence(conn):
    document = _document(conn, "way-of-the-spellshot", 5, "dedication")
    document["plan"][0]["choices"].append({"slot": "abilityBoosts", "source": "free", "pick": ["int"]})
    assert build_tools.calculate_derived_stats(document)["class_dcs"][0]["ability"] == "int"
    other = _document(conn, None, 5, cls="gunslinger")
    assert build_tools.calculate_derived_stats(other)["class_dcs"][0]["ability"] == "dex"


def test_a_vindicator_needs_only_the_dedication(conn):
    ranks = _state(conn, "vindicator", 2, "dedication")["proficiencies"]
    assert (ranks["nature"], ranks["religion"]) == (0, 2)


@pytest.mark.parametrize("slug", [slug for slug, a in TABLE.items() if a.not_applied])
def test_what_is_not_applied_is_said(conn, slug):
    expected = f"{TABLE[slug].name} {TABLE[slug].not_applied}."
    document = _document(conn, slug, 2)
    assert expected in character_replay.at_level(document, 2, conn)["_derivation"]["class_archetype_notes"]
    for character in (document, _export(conn, document)["build"]):
        assert build_tools.validate_build(character)["warnings"].count(expected) == 1


def test_feats_a_flexible_spellcaster_cannot_take(conn):
    document = _document(conn, "flexible-spell-preparation", 14)
    document["plan"][13]["choices"].append({"slot": "classFeat", "pick": "reprepare-spell"})
    expected = "Flexible Spell Preparation doesn't allow Reprepare Spell."
    assert expected in build_tools.validate_build(document)["warnings"]


# ------------------------------------------------------------------ the sheet


def _slots_printed(conn, document: dict) -> list[dict[int, int]]:
    state = character_replay.at_level(document, document["identity"]["currentLevel"], conn)
    context = sheet._build_context(state, sheet._Library(conn), conn)
    return [{r["rank"]: r["slots"] for r in block["ranks"]} for block in context["spellcasting"]]


def test_the_sheet_prints_the_same_slots(conn, tmp_path):
    spells = {"0": ["light"], "1": ["fear"], "3": ["fear"]}
    wellspring = _document(conn, "wellspring-magic", 5, spells=spells)
    assert _slots_printed(conn, wellspring) == [{0: 4, 1: 3, 3: 2}]
    creed = _document(conn, "battle-creed", 5, spells={"2": ["fear"], "3": ["fear"] * 2 + ["bless"] * 5})
    assert _slots_printed(conn, creed) == [{2: 2, 3: 7}]
    # A rank of the collection's slots counts even with no spell of that rank.
    flexible = _document(conn, "flexible-spell-preparation", 5, spells=spells)
    assert _slots_printed(conn, flexible) == [{0: 5, 1: 2, 2: 2, 3: 2}]
    out = tmp_path / "sheet.html"
    state = character_replay.at_level(flexible, 5, conn)
    sheet.render_character_sheet(state, str(out), level=5)
    html = out.read_text(encoding="utf-8")
    assert html.count("Any spell of the collection, of this rank or lower") == 3
    assert "Flexible Spell Preparation" in html
