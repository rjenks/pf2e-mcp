"""Recorded spells against what the character can prepare or know (#16)."""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.ingestion import build
from pf2e_mcp.server import build_tools, spell_capacity


def _caster(name: str, kind: str, counts: dict[int, int | list[str]], **extra) -> dict:
    spells = [
        {"spellLevel": rank, "list": n if isinstance(n, list) else [f"Spell {i}" for i in range(n)]}
        for rank, n in counts.items()
    ]
    return {"name": name, "spellcastingType": kind, "spells": spells, **extra}


def _excess(conn, class_slug, level, *casters, feats=(), native=True, **extra) -> list[str]:
    character = {
        "class": class_slug, "level": level, "spellCasters": list(casters),
        "feats": [[f, None, "Class Feat", 2] for f in feats], **extra,
    }
    return spell_capacity.excess_spells(conn, character, class_slug, native)


@pytest.mark.parametrize(
    "class_slug, level, kind, fits",
    [
        ("druid", 5, "prepared", {0: 5, 1: 3, 2: 3, 3: 2}),
        ("magus", 5, "prepared", {0: 5, 1: 2, 2: 2, 3: 1}),
        # A curriculum cantrip and one curriculum spell of each rank.
        ("wizard", 1, "prepared", {0: 6, 1: 3}),
        ("sorcerer", 3, "spontaneous", {0: 5, 1: 4, 2: 3}),
        ("summoner", 3, "spontaneous", {0: 5, 1: 2, 2: 1}),
        # The muse's spell; the mystery's; the conscious mind's.
        ("bard", 1, "spontaneous", {0: 5, 1: 3}),
        ("oracle", 1, "spontaneous", {0: 6, 1: 4}),
        ("psychic", 1, "spontaneous", {0: 6, 1: 2}),
        ("psychic", 10, "spontaneous", {0: 8, 5: 3}),
        # Two spells known for the single 10th-rank slot.
        ("bard", 19, "spontaneous", {10: 2}),
        ("druid", 19, "prepared", {10: 1}),
    ],
)
def test_one_spell_more_than_fits_is_reported(conn, class_slug, level, kind, fits):
    assert _excess(conn, class_slug, level, _caster("Own", kind, fits)) == []
    for rank in fits:
        warnings = _excess(conn, class_slug, level, _caster("Own", kind, {**fits, rank: fits[rank] + 1}))
        assert len(warnings) == 1, (rank, warnings)
        assert f"records {fits[rank] + 1} " in warnings[0]


def test_a_rank_without_slots_holds_nothing(conn):
    (warning,) = _excess(conn, "druid", 4, _caster("Druid", "prepared", {3: 1}))
    assert "1 3rd-rank spells" in warning and "room for 0" in warning


def test_unified_magical_theory_has_no_curriculum(conn):
    wizard = _caster("Wizard", "prepared", {1: 3})
    assert _excess(conn, "wizard", 1, wizard, specials=["School of Unified Magical Theory"])


def test_font_slots_hold_only_the_font_spell_at_the_highest_rank(conn):
    prepared = {1: ["Bless", "Bane", *["Heal"] * 4]}
    assert _excess(conn, "cleric", 1, _caster("Cleric", "prepared", prepared)) == []
    assert _excess(conn, "cleric", 1, _caster("Cleric", "prepared", {1: 6}))
    assert _excess(conn, "cleric", 3, _caster("Cleric", "prepared", prepared))
    font = _caster("Divine Font", "prepared", {1: ["Heal"] * 4})
    assert _excess(conn, "cleric", 1, font, _caster("Cleric", "prepared", {1: 2})) == []


def test_options_that_add_spells(conn):
    druid = _caster("Druid", "prepared", {0: 7})
    assert _excess(conn, "druid", 2, druid, feats=["Cantrip Expansion"]) == []
    assert _excess(conn, "druid", 20, _caster("Druid", "prepared", {10: 2}), feats=["Hierophant's Power"]) == []
    # One whose effect isn't worked out is named instead.
    wizard = _caster("Wizard", "prepared", {3: 4})
    (warning,) = _excess(conn, "wizard", 5, wizard, specials=["Spell Blending", "Arcane School"])
    assert warning.endswith("Could be accounted for by: Spell Blending.")


def test_what_is_not_checked(conn):
    many = _caster("Own", "prepared", {1: 9})
    assert _excess(conn, "druid", 1, _caster("Innate", "innate", {1: 9}, innate=True)) == []
    # An apparition repertoire is whatever the attuned apparitions grant.
    assert _excess(conn, "animist", 1, _caster("Apparition", "spontaneous", {1: 9})) == []
    # Pathbuilder keeps what is prepared apart from what could be.
    assert _excess(conn, "wizard", 1, many, native=False) == []
    assert _excess(conn, "wizard", 1, {**many, "prepared": many["spells"]}, native=False)


def _archetype(conn, level, *feats) -> dict:
    return spell_capacity.archetype_slots(conn, {"level": level, "feats": [[f] for f in feats]})


def test_archetype_slots_follow_the_published_schedule(conn):
    """Player Core pg. 215."""
    basic, expert, master = (f"{t} Wizard Spellcasting" for t in ("Basic", "Expert", "Master"))
    assert _archetype(conn, 2, "Wizard Dedication") == {}
    assert _archetype(conn, 4, basic) == {"Wizard Dedication": {"1": 1}}
    assert _archetype(conn, 8, basic) == {"Wizard Dedication": {"1": 1, "2": 1, "3": 1}}
    assert _archetype(conn, 8, basic, "Arcane Breadth") == {"Wizard Dedication": {"1": 2, "2": 1, "3": 1}}
    full = _archetype(conn, 20, "Arcane Breadth", basic, expert, master)["Wizard Dedication"]
    assert full == {**{str(r): 2 for r in range(1, 7)}, "7": 1, "8": 1}
    two = _archetype(conn, 6, basic, "Basic Bard Spellcasting")
    assert two == {"Wizard Dedication": {"1": 1, "2": 1}, "Bard Dedication": {"1": 1, "2": 1}}
    # The gelid shard's feats have no prerequisites to trace.
    assert _archetype(conn, 12, "Snowcaster", "Expert Snowcasting") == {
        "Snowcaster": {"1": 1, "2": 1, "3": 1, "4": 1}
    }


def test_an_archetype_entry_is_checked_against_its_own_slots(conn):
    feats = ["Wizard Dedication", "Basic Wizard Spellcasting"]
    fits = _caster("Wizard Archetype", "prepared", {0: 4, 1: 1})
    assert _excess(conn, "fighter", 4, fits, feats=feats) == []
    over = _caster("Wizard Archetype", "prepared", {1: 2})
    assert _excess(conn, "fighter", 4, over, feats=feats)
    # Beside a prepared class's own list, whichever comes first.
    assert len(_excess(conn, "druid", 4, over, _caster("Druid", "prepared", {1: 3}), feats=feats)) == 1


def test_list_available_spells_knows_archetype_slots(conn):
    fighter = {"class": "Fighter", "level": 6, "feats": [["Wizard Dedication"], ["Basic Wizard Spellcasting"]]}
    result = build_tools.list_available_spells(fighter, "arcane")
    assert result["spell_slots"] is None
    assert result["archetype_spell_slots"] == {"Wizard Dedication": {"1": 1, "2": 1}}
    assert result["max_rank"] == 2
    wizard = build_tools.list_available_spells({"class": "Wizard", "level": 5}, "arcane")
    assert wizard["archetype_spell_slots"] == {}


def test_validate_build_reports_a_native_document(conn, minimal):
    minimal["build"]["class"] = "druid"
    entry = {"name": "Druid", "tradition": "primal", "type": "prepared", "spells": {"1": ["heal"] * 3}}
    minimal["spellcasting"] = {"entries": [entry]}
    expected = "'Druid' records 3 1st-rank spells, but a level 1 druid has room for 2."
    assert expected in build_tools.validate_build(minimal)["warnings"]
    entry["spells"]["1"].pop()
    assert not [w for w in build_tools.validate_build(minimal)["warnings"] if "records" in w]


# ------------------------------------------------------------------ ingestion


def test_slot_table_cells():
    html = (
        "<table><thead><tr><th>Your Level</th><th>Cantrips</th>"
        + "".join(f"<th>{n}</th>" for n in range(1, 11))
        + "</tr></thead><tbody><tr><td>19</td><td>2+4</td><td>2+2</td>"
        + "<td>3*</td>" + "<td>-</td>" * 7 + "<td>0+1*</td></tr>"
        + "<tr><td>20</td><td>5</td>" + "<td>—</td>" * 9 + "<td>2*†</td></tr></tbody></table>"
    )
    assert build._parse_spell_slot_table(html) == {
        19: {"cantrips": 2, "1": 2, "2": 3, "apparition": {"cantrips": 4, "1": 2, "10": 1}},
        20: {"cantrips": 5, "10": 1},
    }


def test_animist_and_every_10th_rank_slot_are_ingested(conn):
    animist = spell_capacity.class_slots(conn, "animist", 2)
    if animist is None:
        pytest.skip("database built before the animist's slots were read")
    assert animist == {"cantrips": 2, "1": 2, "apparition": {"cantrips": 2, "1": 1}}
    for class_slug in ("cleric", "psychic", "necromancer", "wizard"):
        assert spell_capacity.class_slots(conn, class_slug, 20)["10"] == 1
    result = build_tools.list_available_spells({"class": "Animist", "level": 19}, "divine")
    assert result["max_rank"] == 10 and "10" not in result["spell_slots"]
    assert result["apparition_slots"]["10"] == 1
    assert build_tools._character_slot_rank({"class": "Animist", "level": 5}) == 3


# ------------------------------------------------------- slots from items


#: Every item whose text gives slots for as long as it is worn or read from.
SLOT_ITEMS = {
    "ring-of-wizardry-type-i": {1: 2}, "ring-of-wizardry-type-ii": {2: 2, 1: 1},
    "ring-of-wizardry-type-iii": {3: 2, 2: 1}, "ring-of-wizardry-type-iv": {4: 2, 3: 1},
    "endless-grimoire": {1: 1}, "endless-grimoire-greater": {3: 1},
    "endless-grimoire-major": {5: 1}, "endless-grimoire-true": {7: 1},
    "branch-attendants-mask": {0: 1},
}
#: Those that speak of additional slots or spells and don't: a consumable that
#: gives them for one day.
NOT_LASTING = {"candle-of-invocation"}


def test_every_item_that_gives_slots_is_read(conn):
    read, speaks = {}, set()
    speaks_of_it = re.compile(
        r"\badditional (?:[\w-]+ ){0,3}spell slots?\b|\bprepare (?:an|one|two) (?:additional|extra)\b"
        r"|\bto your prepared cantrips\b", re.IGNORECASE,
    )
    for row in conn.execute("SELECT name, slug, description, raw_json FROM entries WHERE pack = 'equipment'"):
        if item := spell_capacity.slots_from_item(row["name"], json.loads(row["raw_json"])["system"]):
            read[row["slug"]] = item.ranks
        if speaks_of_it.search(spell_capacity._text(row["description"])):
            speaks.add(row["slug"])
    assert read == SLOT_ITEMS
    assert speaks == read.keys() | NOT_LASTING


def _wizard(counts: dict[int, int], **extra) -> dict:
    return _caster("Wizard", "prepared", counts, magicTradition="arcane", **extra)


RING = ["Ring of Wizardry (Type I)", 1, "Invested"]


def test_the_slots_of_an_invested_ring_of_wizardry_count(conn):
    full = {1: 6}  # three of the class, one of the school and the ring's two
    assert _excess(conn, "wizard", 5, _wizard(full), equipment=[RING]) == []
    (warning,) = _excess(conn, "wizard", 5, _wizard({1: 7}), equipment=[RING])
    assert "room for 6, Ring of Wizardry (Type I) included." in warning
    (warning,) = _excess(conn, "wizard", 5, _wizard(full), equipment=[RING[:2]])
    assert warning.endswith(
        "room for 4. Could be accounted for by: Ring of Wizardry (Type I), if it were invested and worn."
    )


@pytest.mark.parametrize("equipment, counts", [
    # "You can't gain spell slots from more than one ring of wizardry per day."
    ([RING, ["Ring of Wizardry (Type II)", 1, "Invested"]], {1: 5, 2: 6}),
    ([RING, ["Endless Grimoire", 1]], {1: 7}),
    ([["Endless Grimoire (Major)", 1]], {1: 4}),  # no slots of 5th rank to prepare it in
    ([["Branch Attendant's Mask", 1, "Invested"]], {0: 7}),
])
def test_which_items_count(conn, equipment, counts):
    assert _excess(conn, "wizard", 5, _wizard(counts), equipment=equipment) == []
    for rank in counts:
        assert _excess(conn, "wizard", 5, _wizard({**counts, rank: counts[rank] + 1}), equipment=equipment)


def test_a_ring_of_wizardry_adds_slots_to_arcane_casters_only(conn):
    def per_day(class_slug, *casters, feats=()):
        character = {
            "class": class_slug, "level": 5, "spellCasters": list(casters), "equipment": [RING],
            "feats": [[f, None, "Class Feat", 2] for f in feats],
        }
        return [row[1] for row in spell_capacity.per_day(conn, character, class_slug)]

    sorcerer = _caster("Sorcerer", "spontaneous", {1: 4}, magicTradition="arcane")
    assert per_day("sorcerer", sorcerer) == [6]
    # The repertoire doesn't grow with the slots.
    assert _excess(conn, "sorcerer", 5, {**sorcerer, "spells": _wizard({1: 5})["spells"]}, equipment=[RING])
    assert per_day("sorcerer", {**sorcerer, "magicTradition": "occult"}) == [4]
    # "You can divide the spell slots as you wish among your various sources."
    archetype = _caster("Wizard Dedication", "prepared", {1: 2}, magicTradition="arcane")
    feats = ("Wizard Dedication", "Basic Wizard Spellcasting")
    assert per_day("sorcerer", sorcerer, archetype, feats=feats) == [5, 2]


def test_list_available_spells_names_the_slots_from_items(conn):
    character = {"class": "Wizard", "level": 5, "feats": [], "equipment": [RING]}
    assert build_tools.list_available_spells(character, "arcane", slot_rank=3)["item_spell_slots"] == {
        "Ring of Wizardry (Type I)": {"1": 2}
    }
