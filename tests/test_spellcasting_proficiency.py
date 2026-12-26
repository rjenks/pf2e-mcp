"""The spellcasting proficiency rank a character document replays to (#107).

The expected ranks are those of each class's page on Archives of Nethys, and
for the focus spells of a monk or ranger those of Monk Expertise and Graceful
Legend (Classes.aspx?ID=60), Ranger Expertise and Masterful Hunter (ID=36).
"""

from __future__ import annotations

import re

import pytest

from pf2e_mcp.server import build_tools, casting, character, character_import, character_replay, sheet

FULL = {1: 2, 7: 4, 15: 6, 19: 8}
HALF = {1: 2, 9: 4, 17: 6}
CLASSES = [
    *((name, FULL, None) for name in (
        "animist", "bard", "druid", "necromancer", "oracle", "psychic", "sorcerer", "witch", "wizard",
    )),
    *((name, HALF, None) for name in ("champion", "magus", "summoner")),
    ("cleric", FULL, {"cleric-doctrine": "cloistered-cleric"}),
    ("cleric", {1: 2, 11: 4, 19: 6}, {"cleric-doctrine": "warpriest"}),
]


def _entry(name: str, tradition: str, ability: str | None = None, kind: str = "prepared") -> dict:
    entry = {"name": name, "tradition": tradition, "type": kind, "spells": {"0": ["shield"]}}
    return {**entry, "ability": ability} if ability else entry


def _document(class_slug: str, level: int, *, entries=(), focus=(), feats=(), **build) -> dict:
    plan = [{"level": n} for n in range(1, level + 1)]
    for at, pick in feats:
        if at <= level:
            plan[at - 1].setdefault("choices", []).append({"slot": "classFeat", "pick": pick})
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test", "currentLevel": level},
        "build": {"ancestry": "human", "background": "acolyte", "class": class_slug, **build},
        "plan": plan,
        "spellcasting": {"entries": list(entries), "focusPoints": 1 if focus else 0, "focusSpells": list(focus)},
    }


def _at(table: dict[int, int], level: int) -> int:
    return max(rank for gained, rank in table.items() if gained <= level)


def _ranks(document: dict) -> dict[tuple[str, str], int]:
    """{(type, tradition): rank} of each source, worked back from its DC. No
    attribute boost is planned, so every attribute modifier is +0."""
    level = document["identity"]["currentLevel"]
    sources = build_tools.calculate_derived_stats(document)["spellcasting_sources"]
    return {(s["type"], s["tradition"]): s["dc"] - 10 - level for s in sources}


def _printed_dcs(document: dict, tmp_path) -> list[int]:
    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(document, str(out))
    found = re.findall(r'<span class="k">Spell DC</span>\s*<span class="v">(\d+)</span>', out.read_text("utf-8"))
    return [int(dc) for dc in found]


@pytest.mark.parametrize("class_slug, table, subclasses", CLASSES)
def test_every_caster_has_its_class_tables_rank(conn, class_slug, table, subclasses):
    tradition = casting.class_statement(conn, class_slug)[0] or "arcane"
    extra = {"subclasses": subclasses} if subclasses else {}
    if class_slug == "psychic":
        extra["keyAttribute"] = "cha"
    spells = (
        {"focus": ["lay-on-hands"]} if class_slug == "champion"
        else {"entries": [_entry(class_slug.title(), tradition)]}
    )
    kind = "focus" if class_slug == "champion" else "prepared"
    for level in sorted({20, *table, *(gained - 1 for gained in table if gained > 1)}):
        document = _document(class_slug, level, **spells, **extra)
        built = character_replay.at_level(document, level, conn)
        assert built["proficiencies"][f"casting{tradition.capitalize()}"] == _at(table, level), level
        assert _ranks(document) == {(kind, tradition): _at(table, level)}, level


def test_the_table_has_every_class_that_starts_trained(conn):
    slugs = [row["class_slug"] for row in conn.execute("SELECT class_slug FROM class_progression")]
    assert {s for s in slugs if character_replay._starting_spell_rank(conn, s)} <= {name for name, *_ in CLASSES}


@pytest.mark.parametrize("class_slug, feat, spell", [
    ("monk", "qi-spells", "qi-rush"),
    ("ranger", "initiate-warden", "gravity-weapon"),
    ("ranger", "heal-companion", "heal-companion"),  # a warden spell without Initiate Warden
])
def test_focus_spells_rise_with_a_class_that_has_no_slots(conn, tmp_path, class_slug, feat, spell):
    for level in (1, 8, 9, 16, 17, 20):
        document = _document(class_slug, level, focus=[spell], feats=[(1, feat)])
        (rank,) = _ranks(document).values()
        assert rank == _at(HALF, level), level
        assert _printed_dcs(document, tmp_path) == [10 + level + rank]


def test_a_vindicators_mark_is_a_warden_spell(conn):
    for level in (8, 9, 17):
        document = _document(
            "ranger", level, entries=[{**_entry("Warden", "divine", "wis", "focus"), "spells": {"1": ["vindicators-mark"]}}],
            subclasses={"ranger-hunters-edge": "vindication"}, feats=[(1, "vindicator")],
        )
        assert _ranks(document) == {("focus", "divine"): _at(HALF, level)}, level


def test_another_sources_focus_spell_does_not_count_as_the_classs_own(conn):
    """"If you have qi spells": lay on hands from Blessed One is not one."""
    document = _document("monk", 17, focus=["lay-on-hands"], feats=[(2, "blessed-one-dedication")])
    assert _ranks(document) == {("focus", "divine"): 2}
    without = character_replay.at_level(_document("monk", 17), 17, conn)
    assert not any(key.startswith("casting") for key in without["proficiencies"])


def test_an_archetypes_own_feats_raise_its_focus_spells(conn):
    feats = [(8, "shadowdancer-dedication"), (10, "shadow-magic"), (12, "shadow-illusion")]
    ranks = {n: _ranks(_document("fighter", n, focus=["shadow-jump"], feats=feats)) for n in (11, 12)}
    assert ranks == {11: {("focus", "occult"): 2}, 12: {("focus", "occult"): 4}}


WIZARD_FEATS = [
    (2, "wizard-dedication"), (4, "basic-wizard-spellcasting"), (12, "expert-wizard-spellcasting"),
    (18, "master-wizard-spellcasting"),
]


@pytest.mark.parametrize("class_slug, entries, focus, table", [
    ("fighter", [], [], {2: 2, 12: 4, 18: 6}),
    ("cleric", [_entry("Cleric", "divine")], [], {2: 2, 7: 4, 15: 6, 19: 8}),
    ("champion", [], ["lay-on-hands"], {2: 2, 9: 4, 17: 6}),
])
def test_a_character_has_one_rank_for_all_their_spells(conn, tmp_path, class_slug, entries, focus, table):
    """Player Core has no rank "of the appropriate magical tradition" any more."""
    subclasses = {"cleric-doctrine": "cloistered-cleric"} if class_slug == "cleric" else {}
    for level in (2, 4, 9, 11, 12, 17, 18, 20):
        document = _document(
            class_slug, level, entries=[*entries, _entry("Wizard", "arcane", "int")], focus=focus,
            feats=WIZARD_FEATS, subclasses=subclasses,
        )
        ranks = _ranks(document)
        assert len(ranks) == 1 + len(entries) + len(focus)
        assert set(ranks.values()) == {_at(table, level)}, level
        built = character_replay.at_level(document, level, conn)
        assert {built["proficiencies"][f"casting{t.capitalize()}"] for _, t in ranks} == {_at(table, level)}
        assert set(_printed_dcs(document, tmp_path)) == {10 + level + _at(table, level)}


@pytest.mark.parametrize("key", ["divine", "Divine", "castingDivine"])
def test_an_override_of_the_class_rank_is_redundant_however_it_is_spelled(conn, key):
    document = _document("cleric", 7, entries=[_entry("Cleric", "divine")],
                         subclasses={"cleric-doctrine": "cloistered-cleric"})
    document["proficiencyOverrides"] = {key: {"rank": "expert", "source": "by hand"}}
    built = character_replay.at_level(document, 7, conn)
    assert built["_derivation"]["redundant_overrides"] == [key]
    issues = character.validate_document(document, conn)["issues"]
    assert [i["path"] for i in issues if "can be deleted" in i["message"]] == [f"/proficiencyOverrides/{key}"]

    document["proficiencyOverrides"][key]["rank"] = "master"
    built = character_replay.at_level(document, 7, conn)
    assert built["_derivation"]["redundant_overrides"] == []
    assert _ranks(document) == {("prepared", "divine"): 6}


def test_validate_build_holds_a_monk_to_the_rank_of_their_qi_spells(conn):
    document = _document("monk", 9, focus=["qi-rush"], feats=[(1, "qi-spells")])
    export = character_import.to_pathbuilder(document, 9, conn)["build"]

    def warned() -> list[str]:
        return [w for w in build_tools.validate_build(export)["warnings"] if "spellcasting proficiency" in w]

    assert warned() == []
    export["focus"]["divine"]["wis"]["proficiency"] = export["proficiencies"]["castingDivine"] = 2
    assert ["at least expert" in w for w in warned()] == [True]


def test_importing_pathbuilders_rank_per_tradition_leaves_nothing_to_explain(conn):
    """Pathbuilder rates a magus's psychic archetype by its own feats alone."""
    feats = [["Psychic Dedication", None, "Class Feat", 2]]
    export = {
        "name": "Test", "class": "Magus", "ancestry": "Human", "background": "Acolyte", "level": 9,
        "keyability": "str", "abilities": {k: 10 for k in ("str", "dex", "con", "int", "wis", "cha")},
        "proficiencies": {"castingArcane": 4, "castingOccult": 2}, "feats": feats,
        "spellCasters": [
            {"name": n, "magicTradition": t, "spellcastingType": k, "ability": "int", "proficiency": p, "spells": []}
            for n, t, k, p in (("Magus", "arcane", "prepared", 4), ("Archetype Psychic", "occult", "spontaneous", 2))
        ],
    }
    document = character_import.from_pathbuilder({"success": True, "build": export}, conn)
    assert not [k for k in document.get("proficiencyOverrides") or {} if k.startswith("casting")]
    assert "derived 4, export 2" not in str(document["_import"])
    assert _ranks(document) == {("prepared", "arcane"): 4, ("spontaneous", "occult"): 4}
