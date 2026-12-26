"""What the Remaster-only default leaves out is named, not silently missing (#112).

The Dread armor rune (Grand Bazaar pg. 14, https://2e.aonprd.com/Equipment.aspx?ID=1252)
was reported as absent from the data. It is there, but has no Remaster printing.
"""

from __future__ import annotations

import json

import pytest

from pf2e_mcp.server import build_tools, character_import, character_replay, licensing, rules_tools, sheet

GRADES = {"Dread (Lesser)": (6, 225), "Dread (Moderate)": (12, 1800), "Dread (Greater)": (18, 21000)}


def test_the_equipment_list_names_the_legacy_items_it_left_out(conn):
    result = build_tools.list_equipment("dread (")
    assert result["items"] == []
    assert "include_legacy=True" in result["note"] and all(name in result["note"] for name in GRADES)

    result = build_tools.list_equipment("dread (", include_legacy=True)
    assert {i["name"]: (i["level"], i["price_gp"]) for i in result["items"]} == GRADES
    assert "note" not in result


def test_only_items_the_other_filters_allow_are_named(conn):
    assert "Dread (Greater)" not in build_tools.list_equipment("dread (", max_price_gp=2000)["note"]
    assert "note" not in build_tools.list_equipment("dread (", item_type="weapon")
    assert "note" not in build_tools.list_equipment(item_type="armor")


def test_search_names_a_legacy_entry_it_left_out(conn):
    *found, last = rules_tools.rules_search("Dread")
    assert found and all("note" not in e for e in found)
    assert all(name in last["note"] for name in GRADES)
    assert "Dreadsmoke" not in last["note"]
    assert not any("note" in e for e in rules_tools.rules_search("Dread", include_legacy=True))


def test_search_says_so_when_only_legacy_text_matches(conn):
    (only,) = rules_tools.rules_search("Dread rune")
    assert "Dread (Lesser)" in only["note"]


def test_search_keeps_quiet_about_legacy_text_when_it_found_something(conn):
    for broad in ("your armor", "fire"):
        found = rules_tools.rules_search(broad, limit=1)
        assert len(found) == 1 and "note" not in found[0]
    assert rules_tools.rules_search("no such words anywhere") == []


@pytest.mark.parametrize("listing, pack", [
    (build_tools.list_ancestries, "ancestries"), (build_tools.list_backgrounds, "backgrounds"),
])
def test_a_legacy_ancestry_or_background_is_named(conn, listing, pack):
    name = conn.execute(
        "SELECT name FROM entries WHERE pack = ? AND is_remaster = 0 ORDER BY name", (pack,)
    ).fetchone()["name"]
    assert name in listing(name)[-1]["note"]
    assert name in [r["name"] for r in listing(name, include_legacy=True)]
    assert all("note" not in r for r in listing())


def test_a_long_list_is_cut_short():
    note = licensing.left_out_note([f"Item {n}" for n in range(1, 13)])
    assert "Item 10 and 2 more." in note and "Item 11" not in note


def test_dread_works_on_a_characters_armor(conn, tmp_path):
    document = {
        "schemaVersion": 1,
        "identity": {"name": "Gear Tester", "currentLevel": 8},
        "build": {"ancestry": "orc", "background": "acolyte", "class": "fighter", "heritage": None},
        "plan": [{"level": 1}],
        "gear": {"carried": [
            {"item": "chain-mail", "worn": True, "runes": ["armor-potency-1", "resilient", "dread-lesser"]},
        ]},
    }
    page = tmp_path / "sheet.html"
    sheet.render_character_sheet(character_replay.at_level(document, 8, conn), str(page), level=8)
    # Chain mail 6 gp, +1 armor potency 160 gp, resilient 340 gp, lesser dread 225 gp.
    assert "731 gp" in page.read_text() and "Dread (Lesser)" in page.read_text()

    exported = character_import.to_pathbuilder(document, 8, conn)
    back = character_import.from_pathbuilder(json.loads(json.dumps(exported)), conn)
    (armor,) = back["gear"]["carried"]
    assert "dread-lesser" in armor["runes"]
    assert back["_import"]["unresolved"] == []
