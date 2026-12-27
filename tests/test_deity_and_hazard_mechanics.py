"""What `rules_get_entry` says of a deity and a hazard besides their text (#163)."""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import mechanics, rules_tools


def _mechanics(**which):
    return rules_tools.rules_get_entry(**which)["mechanics"]


def test_a_deity_shows_what_a_cleric_gets():
    """AoN Deities.aspx?ID=292, Sarenrae in Divine Mysteries."""
    shown = _mechanics(name="Sarenrae", pack="deities")
    assert {k: v for k, v in shown.items() if "domains" not in k} == {
        "category": "deity",
        "divine_attribute": ["con", "wis"],
        "divine_font": ["heal"],
        "divine_skill": ["medicine"],
        "favored_weapon": ["Scimitar"],
        "sanctification": {"required": False, "options": ["holy"]},
        "cleric_spells": {"1": "Breathe Fire", "3": "Fireball", "4": "Wall of Fire"},
    }


def test_every_deity_can_be_read(conn):
    rows = conn.execute("SELECT * FROM entries WHERE pack = 'deities'").fetchall()
    assert len(rows) > 400
    required = set()
    for row in rows:
        shown = mechanics.describe(conn, row)
        if shown["category"] != "philosophy":
            assert shown["divine_font"] and shown["divine_skill"] and shown["favored_weapon"], row["name"]
        for name in (*shown["favored_weapon"], *shown["cleric_spells"].values()):
            assert re.match(r"[A-Z]", name) and not re.fullmatch(r"\w{16}", name), (row["name"], name)
        required.add((shown["sanctification"] or {}).get("required"))
    assert required == {None, True, False}


def test_a_hazard_shows_its_statistics():
    """AoN Hazards.aspx?ID=494, Spinning Blade Pillar in GM Core."""
    shown = _mechanics(name="Spinning Blade Pillar", pack="hazards")
    assert shown["complex"] and (shown["ac"], shown["hardness"], shown["hp"]) == (21, 12, 48)
    assert shown["saves"] == {"fortitude": 10, "reflex": 12}  # no Will save
    assert (shown["stealth"]["modifier"], shown["stealth"]["dc"]) == (11, 21)
    assert "dc:21" in shown["disable"] and shown["immunities"] == ["critical-hits", "precision"]
    assert [a["name"] for a in shown["actions"]] == ["Rising Pillar", "Speed"]
    [strike] = shown["strikes"]
    assert (strike["name"], strike["attack"], strike["damage"]) == ("Spinning Blade", 12, ["2d10+5 slashing"])
    assert "3 actions" in shown["routine"] and "1 minute" in shown["reset"]


def test_a_hazard_without_hit_points_has_no_defenses():
    shown = _mechanics(name="Armageddon Orb", pack="hazards")
    assert not {"ac", "saves", "hardness", "hp"} & shown.keys()
    assert "dc:48" in shown["disable"] and shown["actions"][0]["action_type"] == "reaction"


def test_every_hazard_can_be_read(conn):
    for row in conn.execute("SELECT * FROM entries WHERE pack = 'hazards'"):
        shown = mechanics.describe(conn, row)
        assert shown["actions"] or shown.get("routine"), row["name"]
        assert "stealth" in shown or "disable" in shown, row["name"]
        assert ("hp" in shown) == bool(json.loads(row["raw_json"])["system"]["attributes"]["hp"]["max"])
        assert shown.get("ac") != 0 and 0 not in shown.get("saves", {}).values(), row["name"]


def test_a_hazard_is_found_by_its_slug(conn):
    rows = conn.execute("SELECT name, slug FROM entries WHERE pack = 'hazards'").fetchall()
    if not any(row["slug"] for row in rows):
        pytest.skip("the rules database was ingested before hazards had a slug")
    assert all(row["slug"] for row in rows) and len({row["slug"] for row in rows}) == len(rows)
    assert dict(map(tuple, rows))["Pharaoh's Ward"] == "pharaohs-ward"
    assert rules_tools.rules_get_entry(slug="hidden-pit")["name"] == "Hidden Pit"
