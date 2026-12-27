"""The spell list of an elementalist (#162)."""

from __future__ import annotations

import json

import pytest

from pf2e_mcp.server import build_tools, character, character_replay, elemental_list, passive_traits

CYCLE, INNER_SEA = "elemental-cycle", "inner-sea-elementalism"


def _elementalist(philosophy: str | None, cls: str = "wizard", tradition: str = "arcane", spells=None, more=()):
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": 8},
        "build": {
            "ancestry": "human", "heritage": "versatile-human", "background": "acolyte", "class": cls,
            "subclasses": {"class-archetype": "elemental-magic"},
        },
        "plan": [
            {"level": 1, "choices": [
                {"slot": "other", "pick": "elemental-magic", "parameter": philosophy}] if philosophy else []},
            {"level": 2, "choices": [{"slot": "classFeat", "pick": "elementalist-dedication"}]},
            *({"level": 6, "choices": [{"slot": "classFeat", "pick": pick}]} for pick in more),
        ],
        "spellcasting": {"entries": [
            {"name": "Class", "tradition": tradition, "type": "prepared", "spells": spells or {"0": ["light"]}},
        ]},
    }


def _listed(document, tradition="arcane", **kwargs):
    found = build_tools.list_available_spells(document, tradition, **kwargs)
    return found, {s["slug"]: s for s in found["spells"]}


def test_the_table_names_spells(conn):
    """All that Archives of Nethys has as universal, none of which the traits
    would settle, and each on some tradition's list."""
    rows = conn.execute(
        "SELECT slug, traits, raw_json FROM entries WHERE pack = 'spells' AND slug IN "
        f"({','.join('?' for _ in elemental_list.UNIVERSAL)})", tuple(elemental_list.UNIVERSAL),
    ).fetchall()
    assert {r["slug"] for r in rows} == elemental_list.UNIVERSAL
    for row in rows:
        assert not elemental_list.ELEMENTS & set(json.loads(row["traits"])), row["slug"]
        assert json.loads(row["raw_json"])["system"]["traits"]["traditions"], row["slug"]


def test_the_philosophies_are_those_of_the_text(conn):
    """"Elemental Cycle: Earth, fire, metal, water, wood" and "Inner Sea
    Elementalism: Air, earth, fire, water"."""
    row = conn.execute("SELECT description, raw_json FROM entries WHERE slug = 'elemental-magic'").fetchone()
    choice = next(r for r in json.loads(row["raw_json"])["system"]["rules"] if r.get("rollOption") == "elementalist")
    assert [c["value"] for c in choice["choices"]] == list(elemental_list.PHILOSOPHIES)
    for name, elements in (("Elemental Cycle", CYCLE), ("Inner Sea Elementalism", INNER_SEA)):
        text = row["description"].partition(f"{name}:")[2].partition("</li>")[0].partition("\n")[0].lower()
        assert {e for e in elemental_list.ELEMENTS if e in text} >= elemental_list.PHILOSOPHIES[elements]


@pytest.mark.parametrize("philosophy, on, off", [
    (CYCLE, {"breathe-fire", "light", "fly", "detect-metal", "bramble-bush"}, {"gust-of-wind", "cataclysm", "slow"}),
    (INNER_SEA, {"breathe-fire", "light", "fly", "gust-of-wind", "cataclysm"}, {"detect-metal", "bramble-bush", "slow"}),
])
def test_the_list_goes_by_the_philosophy(philosophy, on, off):
    found, spells = _listed(_elementalist(philosophy), max_rank=10)
    assert found["spell_list"] == "elemental"
    traits = {slug: elemental_list.ELEMENTS & set(s["traits"]) for slug, s in spells.items()}
    own = elemental_list.PHILOSOPHIES[philosophy]
    assert all(t <= own for slug, t in traits.items() if slug != "elemental-confluence")
    assert {slug for slug, t in traits.items() if not t} <= elemental_list.UNIVERSAL
    assert not any("philosophies" in s for s in spells.values())
    assert on <= spells.keys() and not off & spells.keys()


def test_without_a_philosophy_both_are_told_apart():
    found, spells = _listed(_elementalist(None))
    assert "philosophies" not in spells["breathe-fire"] and "philosophies" not in spells["light"]
    assert spells["gust-of-wind"]["philosophies"] == [INNER_SEA]
    warnings = build_tools.validate_build(_elementalist(None))["warnings"]
    assert any("elemental philosophy" in w for w in warnings)
    assert not any("elemental philosophy" in w for w in build_tools.validate_build(_elementalist(CYCLE))["warnings"])
    [open_pick] = [p for p in build_tools.get_level_up_choices(_elementalist(None), 1)["unlocks"]["open_rank_picks"]
                   if p["pick"] == "elemental-magic"]
    assert open_pick["options"] == [CYCLE, INNER_SEA]


def test_expanded_elemental_magic_adds_the_other_elements():
    _, spells = _listed(_elementalist(CYCLE, more=["expanded-elemental-magic"]))
    assert {"gust-of-wind", "detect-metal"} <= spells.keys() and "slow" not in spells


def test_only_the_class_tradition_is_replaced():
    document = _elementalist(CYCLE)
    found, spells = _listed(document, "occult")
    assert found["spell_list"] == "occult" and "slow" in spells
    primal = _elementalist(CYCLE, cls="sorcerer", tradition="primal")
    assert _listed(primal, "primal")[0]["spell_list"] == "elemental"
    assert _listed(primal, "arcane")[0]["spell_list"] == "arcane"


def _off_list(conn, document):
    return {
        i["message"].partition(" isn't on the elemental spell list")[0]
        for i in character.validate_document(document, conn)["issues"]
        if i["code"] in ("spell_tradition", "spellbook_tradition")
    }


def test_the_spells_on_record_are_checked_against_it(conn):
    spells = {"0": ["light"], "1": ["breathe-fire", "force-barrage"], "3": ["wall-of-wind", "slow"]}
    assert _off_list(conn, _elementalist(INNER_SEA, spells=spells)) == {"Force Barrage", "Slow"}
    assert _off_list(conn, _elementalist(CYCLE, spells=spells)) == {"Force Barrage", "Slow", "Wall of Wind"}
    # One that only the philosophy decides isn't called wrong while that is open.
    assert _off_list(conn, _elementalist(None, spells=spells)) == {"Force Barrage", "Slow"}


def test_an_export_can_name_the_philosophy(conn):
    export = {
        "class": "Wizard", "level": 4, "feats": [["Elementalist Dedication", None, "Class Feat", 2]],
        "specials": ["Elemental Magic", "Elemental Cycle"],
    }
    held = passive_traits.recorded_entries(conn, export)
    assert elemental_list.of(conn, export, held).philosophies == (CYCLE,)
    export["specials"] = ["Elemental Magic (Inner Sea Elementalism)"]
    held = passive_traits.recorded_entries(conn, export)
    assert elemental_list.of(conn, export, held).philosophies == (INNER_SEA,)
    assert elemental_list.of(conn, {"class": "Wizard"}, passive_traits.recorded_entries(conn, {"class": "Wizard"})) is None


def test_a_plain_wizard_keeps_the_arcane_list(conn):
    document = _elementalist(None)
    document["build"]["subclasses"], document["plan"] = {}, [{"level": 1, "choices": []}]
    found, spells = _listed(document)
    assert found["spell_list"] == "arcane" and "slow" in spells
    assert character_replay.at_level(document, 8, conn)["_derivation"]["class_archetype"] is None
