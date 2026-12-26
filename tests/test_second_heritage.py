"""A mixed heritage tied to an ancestry, and a heritage that a feat gives (#120)."""

from __future__ import annotations

import json

import pytest

from pf2e_mcp.ingestion import build as ingestion
from pf2e_mcp.server import (
    build_tools,
    character,
    character_import,
    character_replay,
    passive_traits,
    retraining,
)


@pytest.fixture
def mixed(conn):
    if not conn.execute("SELECT 1 FROM entries WHERE slug = ?", (passive_traits.MIXED_HERITAGE,)).fetchone():
        pytest.skip("Database predates entries_supplement.json; re-run the ingestion.")


def feat(conn, slug):
    return conn.execute("SELECT id FROM entries WHERE slug = ? AND pack = 'feats'", (slug,)).fetchone()["id"]


def goblin(level=5, pick=None, **build):
    choice = {"slot": "ancestryFeat", "pick": "chosen-of-lamashtu"}
    if pick:
        choice["parameter"] = pick
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": level},
        "build": {
            "ancestry": "goblin", "heritage": "charhide-goblin", "background": "farmhand",
            "class": "fighter", "deity": "lamashtu", **build,
        },
        "plan": [{"level": n, **({"choices": [choice]} if n == 5 else {})} for n in range(1, level + 1)],
    }


def human(heritage=passive_traits.MIXED_HERITAGE, **build):
    return goblin(1, ancestry="human", heritage=heritage, **build)


def export(**build):
    """An invented export, laid out as Pathbuilder does."""
    return {"success": True, "build": {
        "name": "Test Subject", "class": "Fighter", "level": 9, "ancestry": "Human",
        "heritage": "Custom Mixed Heritage", "background": "Farmhand", "deity": "Lamashtu", "keyability": "str",
        "languages": ["Common"],
        "abilities": {"str": 18, "dex": 14, "con": 14, "int": 10, "wis": 12, "cha": 10, "breakdown": {
            "ancestryFree": ["Str", "Dex"], "backgroundBoosts": ["Con", "Wis"], "classBoosts": ["Str"],
            "mapLevelledBoosts": {"1": ["Str", "Dex", "Con", "Str"]},
        }},
        "proficiencies": {},
        "feats": [
            ["Custom Mixed Heritage", None, "Heritage", 1, "Heritage Feat", "standardChoice", None],
            ["Chosen One", None, "Ancestry Feat", 5, "Ancestry Feat 5", "parentChoice", None],
            ["Tailed Goblin", None, "Heritage", 5, "Chosen OneAncestry Feat 5", "childChoice", "Ancestry Feat 5"],
            ["Tail Spin", None, "Ancestry Feat", 9, "Ancestry Feat 9", "standardChoice", None],
        ],
        "specials": ["Reactive Strike", "Goblin", "Custom Mixed Heritage", "Tailed Goblin"],
        "lores": [], "equipment": [], "weapons": [], "armor": [], "money": {}, "spellCasters": [], **build,
    }}


def prerequisite_met(conn, document, slug, naming):
    checks = build_tools.check_prerequisite(document, feat(conn, slug))["checks"]
    [check] = [c for c in checks if naming in c["raw_text"].lower()]
    return check["satisfied"]


def picks(document):
    return {c["pick"]: c.get("parameter") for e in document["plan"] for c in e.get("choices") or []
            if isinstance(c["pick"], str)}


@pytest.mark.parametrize("pick, met", [("tailed-goblin", True), ("snow-goblin", False), (None, None)])
def test_a_heritage_from_a_feat_counts_for_prerequisites(conn, pick, met):
    """Chosen of Lamashtu gives another goblin heritage; which one is only
    known where it is recorded."""
    for slug in ("hard-tail", "tail-spin"):
        assert prerequisite_met(conn, goblin(pick=pick), slug, "tailed goblin") is met, slug


def test_an_unrecorded_heritage_is_asked_for(conn):
    def asked(document):
        return [w for w in build_tools.validate_build(document)["warnings"] if "second goblin heritage" in w]

    assert len(asked(goblin())) == 1
    assert not asked(goblin(pick="tailed-goblin"))
    # "That you do not already have", and it has to be a goblin's.
    assert len(asked(goblin(pick="charhide-goblin"))) == 1
    assert len(asked(goblin(pick="winter-orc"))) == 1


def test_a_heritage_from_a_feat_brings_what_it_gives(conn):
    def feats(document, level):
        return {f[0]: f[3] for f in character_replay.at_level(document, level, conn)["feats"]}

    assert feats(goblin(pick="tailed-goblin"), 5).get("Combat Climber") == 5
    assert "Combat Climber" not in feats(goblin(pick="tailed-goblin"), 4)
    assert "Combat Climber" not in feats(goblin(pick="snow-goblin"), 5)


@pytest.mark.parametrize("deity, met", [("lamashtu", True), ("sarenrae", False), (None, None)])
def test_a_deity_prerequisite_is_compared_with_the_recorded_deity(conn, deity, met):
    if not conn.execute("SELECT 1 FROM prerequisites WHERE kind = 'deity'").fetchone():
        pytest.skip("Database predates deity prerequisites; re-run the ingestion.")
    assert prerequisite_met(conn, goblin(4, deity=deity), "chosen-of-lamashtu", "lamashtu") is met


def test_a_mixed_heritage_gives_traits_vision_and_feats(conn, mixed):
    document = human(mixedAncestry="goblin")
    assert "/build/mixedAncestry" not in {i["path"] for i in character.validate_document(document, conn)["issues"]}
    legacy = character_replay.at_level(document, None, conn)
    held = passive_traits.recorded_entries(conn, legacy)
    assert {"human", "goblin"} <= held.feat_ancestries()
    assert build_tools._build_derived(legacy)["vision"] == "low-light-vision"
    found = build_tools.list_available_feats(document, "ancestry")
    names = {f["name"] for f in found["available"]}
    assert "Burn It!" in names and "Natural Ambition" in names and "Dwarven Lore" not in names


def test_an_ancestry_without_special_vision_gives_none(conn, mixed):
    legacy = character_replay.at_level(human(mixedAncestry="halfling"), None, conn)
    assert build_tools._build_derived(legacy)["vision"] == "normal"


def test_an_untied_mixed_heritage_is_asked_about(conn, mixed):
    def asked(document):
        return [w for w in build_tools.validate_build(document)["warnings"] if "mixedAncestry" in w]

    assert asked(human())
    assert not asked(human(mixedAncestry="goblin"))


def test_an_aiuvarin_can_take_elf_feats(conn):
    names = {f["name"] for f in build_tools.list_available_feats(human("aiuvarin"), "ancestry")["available"]}
    assert "Elven Lore" in names and "Orc Superstition" not in names


@pytest.mark.parametrize("heritage, ancestry, said", [
    ("custom-mixed-heritage", "goblin", None),
    ("custom-mixed-heritage", "elf", "aiuvarin"),
    ("custom-mixed-heritage", "orc", "dromaar"),
    ("custom-mixed-heritage", "human", "own ancestry"),
    ("versatile-human", "goblin", "Only the heritage"),
])
def test_the_tied_ancestry_is_checked(heritage, ancestry, said):
    issues = character.validate_document(human(heritage, mixedAncestry=ancestry))["issues"]
    assert [i["path"] for i in issues] == (["/build/mixedAncestry"] if said else [])
    assert not said or said in issues[0]["message"]


def test_the_import_records_both_heritages(conn, mixed):
    document = character_import.from_pathbuilder(export(), conn)
    report = document["_import"]
    assert report["unresolved"] == []
    assert report["renamed"] == {"Chosen One": "chosen-of-lamashtu"}
    assert document["build"]["heritage"] == "custom-mixed-heritage"
    assert document["build"]["mixedAncestry"] == "goblin"
    assert picks(document)["chosen-of-lamashtu"] == "tailed-goblin"
    assert "tail-spin" in picks(document)

    document.pop("_import")
    again = character_import.from_pathbuilder(character_import.to_pathbuilder(document, 9, conn), conn)
    assert again["build"] == document["build"]
    assert picks(again)["chosen-of-lamashtu"] == "tailed-goblin"


@pytest.mark.parametrize("row, specials", [
    (["Chosen of Lamashtu", "Tailed Goblin", "Ancestry Feat", 5, "Ancestry Feat 5"], []),
    (["Chosen of Lamashtu", None, "Ancestry Feat", 5, "Ancestry Feat 5"], ["Snow Goblin", "Tailed Goblin"]),
])
def test_the_picked_heritage_is_read_wherever_the_export_has_it(conn, row, specials):
    document = character_import.from_pathbuilder(
        export(ancestry="Goblin", heritage="Snow Goblin", feats=[row], specials=specials), conn
    )
    assert picks(document) == {"chosen-of-lamashtu": "tailed-goblin"}
    assert document["_import"]["unresolved"] == []


def test_an_export_that_says_too_little_is_reported(conn, mixed):
    built = export(specials=[])
    built["build"]["feats"] = [["Chosen One", None, "Ancestry Feat", 5, "Ancestry Feat 5"]]
    unresolved = character_import.from_pathbuilder(built, conn)["_import"]["unresolved"]
    assert any("tied to" in u for u in unresolved) and any("which heritage" in u for u in unresolved)


def test_the_supplement_gives_way_to_the_source():
    items = json.loads(ingestion.ENTRIES_SUPPLEMENT_PATH.read_text())["heritages"]
    slug = items[0]["system"]["slug"]
    packs = {"heritages": []}
    ingestion._add_supplement(packs)
    assert packs["heritages"] == items
    packs = {"heritages": [{"_id": "theirs", "system": {"slug": slug}}]}
    ingestion._add_supplement(packs)
    assert [e["_id"] for e in packs["heritages"]] == ["theirs"]


def test_an_aiuvarin_can_retrain_into_an_elf_feat(conn):
    document = human("aiuvarin")
    document["plan"][0]["choices"] = [{"slot": "ancestryFeat", "pick": "natural-ambition"}]

    def doubts(new):
        result = retraining.retrain_choice(document, 1, "ancestryFeat", "natural-ambition", new)
        return json.dumps(result.get("confirm") or [])

    assert "ancestry" not in doubts("elven-lore") and "ancestry" in doubts("burn-it")
