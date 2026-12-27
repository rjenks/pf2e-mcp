"""The runes on a character's gear, everywhere the sheet names or prices them.

A rune reaches the sheet as a slug from a character file ("crushing-greater"),
as a name from a Pathbuilder export ("Crushing (Greater)", "greaterStriking"),
or as the rules data's own key for a specific item's rune ("greaterFlaming").
Only the first was read everywhere, so the same weapon cost 650 gp less after
an export, and "greaterStriking" printed as it stands and rolled one die.
"""

from __future__ import annotations

import html
import json
import re

import pytest

from pf2e_mcp.server import character_import, character_replay, sheet
from pf2e_mcp.server import pf2e_math as m

RINGS = {"item": "doubling-rings", "invested": True}
COPIED = ["weapon-potency-2", "striking-greater"]


def _text(markup: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", markup))).strip()


class _Sheet:
    def __init__(self, character: dict, path) -> None:
        sheet.render_character_sheet(character, str(path), level=13)
        self.page = path.read_text(encoding="utf-8")
        self.core = re.search(r'data-sec="core"(.*?)</section>', self.page, re.S)[1]
        self.captions = [_text(c) for c in re.findall(r'<div class="itemcap">(.*?)</div>', self.core, re.S)]
        self.strikes = {
            _text(name): (_text(runes or ""), _text(attack), _text(damage))
            for name, runes, attack, damage in re.findall(
                r'<tr><td><div class="wn">(.*?)</div><div class="tr">.*?</div>'
                r'(?:<div class="tr rune">(.*?)</div>)?.*?<td class="r bn">(.*?)</td><td class="r"[^>]*>(.*?)<div',
                self.core, re.S,
            )
        }
        inventory = re.search(r'data-sec="inventory"(.*?)</section>', self.page, re.S)[1]
        rows = [re.findall(r"<td[^>]*>(.*?)</td>", row, re.S) for row in re.findall(r"<tr>(.*?)</tr>", inventory, re.S)]
        self.inventory = {_text(r[0]): (_text(r[3]), _text(r[4])) for r in rows if len(r) == 5}


def _replay(conn, *carried: dict) -> dict:
    return character_replay.at_level(
        {
            "schemaVersion": 1,
            "identity": {"name": "Gear Tester", "currentLevel": 13},
            "build": {"ancestry": "orc", "background": "acolyte", "class": "fighter", "heritage": None},
            "plan": [{"level": 1}],
            "gear": {"carried": list(carried)},
        },
        13, conn,
    )


@pytest.fixture
def render(conn, tmp_path):
    def run(*carried: dict, **changes) -> _Sheet:
        return _Sheet({**_replay(conn, *carried), **changes}, tmp_path / "sheet.html")

    return run


# ---------------------------------------------------------- doubling rings

def test_a_thrown_attack_uses_the_weapons_own_runes(render):
    """"The benefit doesn't apply to thrown attacks" (Equipment.aspx?ID=3079)."""
    page = render(RINGS, {
        "item": "dagger", "runes": [*COPIED, "fearsome"], "runesFrom": "doubling-rings",
        "ownRunes": ["weapon-potency-1", "striking", "fearsome"],
    })
    assert page.strikes["Dagger"] == ("+2 potency, greater striking, Fearsome", "+21", "3d4+3")
    assert page.strikes["Dagger (thrown 10 ft.)"] == ("+1 potency, striking, Fearsome", "+20", "2d4+3")


def test_a_thrown_attack_with_nothing_but_borrowed_runes_has_none(render):
    page = render(RINGS, {"item": "dagger", "runes": COPIED, "runesFrom": "doubling-rings"})
    assert page.strikes["Dagger (thrown 10 ft.)"] == ("", "+19", "1d4+3")


def test_an_own_striking_rune_under_the_copied_one_is_listed_and_priced(render):
    page = render(RINGS, {
        "item": "gauntlet", "runes": COPIED, "runesFrom": "doubling-rings",
        "ownRunes": ["weapon-potency-1", "striking"],
    })
    assert page.inventory["Gauntlet"] == ("100 gp 2 sp", "Weapon Potency (+1), Striking")


def test_own_potency_alone_is_enough(render):
    page = render(RINGS, {
        "item": "gauntlet", "runes": COPIED, "runesFrom": "doubling-rings", "ownPotency": 1,
    })
    assert page.inventory["Gauntlet"] == (
        "35 gp 2 sp", "Weapon Potency (+1), Striking (Greater) (from Doubling Rings)"
    )


def test_a_property_rune_that_greater_rings_suppress_is_still_owned(render):
    """"All its own runes are suppressed": it isn't on the Strike, but it was bought."""
    page = render({
        "item": "gauntlet", "runes": [*COPIED, "shock"], "runesFrom": "doubling-rings-greater",
        "ownRunes": ["crushing-greater"],
    })
    assert page.strikes["Gauntlet"][0] == "+2 potency, greater striking, Shock"
    price, note = page.inventory["Gauntlet"]
    assert price == "650 gp 2 sp"
    assert note.endswith("Shock (from Doubling Rings (Greater)), Crushing (Greater)")


def test_the_rings_suppress_a_specific_weapons_own_fundamental_runes(render):
    page = render({"item": "sawtooth-reaper", "runes": ["weapon-potency-1", "striking"], "runesFrom": "doubling-rings"})
    runes, _, damage = page.strikes["Sawtooth Reaper"]
    assert runes.startswith("+1 potency, striking, ")
    assert damage.startswith("2d8")


# ------------------------------------------------------ specific magic items

def test_a_specific_weapons_property_runes_are_named(render):
    page = render({"item": "temperbrand"}, {"item": "sawtooth-reaper"})
    assert page.strikes["Temperbrand"][0] == "+3 potency, major striking, Flaming (Greater), Grievous, Shifting"
    assert page.strikes["Sawtooth Reaper"][0] == "+2 potency, greater striking, Keen, Wounding"


def test_a_specific_armors_property_runes_are_named(render):
    page = render({"item": "smoldering-armor", "worn": True})
    assert "+1 potency, resilient, Fire Resistant" in page.captions[0]


def test_every_specific_items_property_rune_has_a_name(conn):
    """Those the rules data has no entry for have been folded into another rune
    (energy-resistant) or replaced (glamered), so only their key names them."""
    known = {r["slug"] for r in conn.execute("SELECT slug FROM entries WHERE pack = 'equipment'")}
    unknown, total = set(), 0
    for row in conn.execute("SELECT raw_json FROM entries WHERE pack = 'equipment'"):
        for rune in m.built_in_property_runes(json.loads(row["raw_json"]).get("system") or {}):
            total += 1
            if rune not in known:
                unknown.add(rune)
    assert total > 200
    assert {rune for rune in unknown if not re.match(r"(acid|cold|electricity|fire)-resistant", rune)} <= {"glamered"}


def test_a_specific_items_price_already_has_its_runes(render):
    recorded = render({"item": "temperbrand", "runes": ["weapon-potency-3", "striking-major"]})
    assert recorded.inventory["Temperbrand"][0] == "70000 gp"


def test_upgrading_a_specific_items_rune_costs_the_difference(render):
    """Dragonplate is 10,000 gp and +2; +3 is 20,560 gp and +2 is 1,060 gp."""
    page = render({"item": "dragonplate", "worn": True, "runes": ["armor-potency-3", "resilient-greater"]})
    assert page.inventory["Dragonplate"][0] == "29500 gp"


# --------------------------------------------------------------- worn armor

def test_the_armor_block_shows_the_armor_that_is_worn(render):
    page = render({"item": "chain-mail"}, {"item": "studded-leather-armor", "worn": True, "runes": ["armor-potency-1"]})
    assert page.captions[0].startswith("Studded Leather Armor")
    assert "+1 potency" in page.captions[0]


def test_armor_that_is_only_carried_leaves_the_block_unarmored(render):
    assert render({"item": "chain-mail"}).captions[0].startswith("Unarmored")


def test_the_shield_in_use_comes_before_one_in_the_pack(render):
    """An export keeps shields in `armor`, and marks the one in use."""
    shields = [
        {"name": name, "qty": 1, "prof": "shield", "worn": worn, "runes": []}
        for name, worn in (("Wooden Shield", False), ("Steel Shield", True))
    ]
    assert render(armor=shields).captions[-1] == "Steel Shield"


# ------------------------------------------------------------- rune spelling

def test_every_rune_is_recognised_however_it_is_spelled(conn):
    rows = conn.execute(
        "SELECT slug, name FROM entries WHERE pack = 'equipment' "
        "AND json_extract(raw_json, '$.system.usage.value') LIKE 'etched-%'"
    ).fetchall()
    assert len(rows) > 150
    for row in rows:
        spellings = {row["slug"], row["name"]}
        if graded := re.fullmatch(r"(.+) \((Lesser|Moderate|Greater|Major|True)\)", row["name"]):
            words = re.sub(r"[^A-Za-z ]", "", graded[1].replace("-", " ")).title().replace(" ", "")
            spellings |= {f"{graded[2]} {graded[1]}", f"{graded[2].lower()}{words}"}
        assert {m.rune_slug(s) for s in spellings} == {row["slug"]}, spellings


def test_an_export_costs_and_reads_the_same(conn, render, tmp_path):
    gear = (
        {"item": "gauntlet", "runes": [*COPIED, "crushing-greater", "giant-killing-greater"]},
        {"item": "studded-leather-armor", "worn": True,
         "runes": ["armor-potency-2", "resilient-greater", "energy-resistant-greater"]},
        {"item": "steel-shield", "runes": ["reinforcing-rune-minor"]},
    )
    native = render(*gear)
    export = character_import.envelope(_replay(conn, *gear), conn)["build"]
    exported = _Sheet(export, tmp_path / "export.html")
    assert exported.inventory.keys() == native.inventory.keys()
    for item, (price, note) in native.inventory.items():
        assert exported.inventory[item][0] == price, item
        assert note.removeprefix("Worn; ") in exported.inventory[item][1]
    assert exported.strikes == native.strikes
    assert exported.captions == native.captions


@pytest.mark.parametrize("spelling", ["greaterStriking", "Greater Striking", "Striking (Greater)", "striking-greater"])
@pytest.mark.parametrize("field", ["str", "runes"])
def test_a_striking_rune_counts_in_either_field(render, spelling, field):
    weapon = {"name": "Mace", "qty": 1, "prof": "simple", "die": "d6", "pot": 1, "damageType": "B",
              "str": "", "runes": [], field: spelling if field == "str" else [spelling]}
    page = render(weapons=[weapon])
    assert page.strikes["Mace"][0] == "+1 potency, greater striking"
    assert page.strikes["Mace"][2].startswith("3d6")
    assert page.inventory["Mace"] == ("1101 gp", "Weapon Potency (+1), Striking (Greater)")


def test_a_rune_the_rules_data_lacks_still_reads_as_a_name(render):
    weapon = {"name": "Mace", "qty": 1, "prof": "simple", "die": "d6", "pot": 1, "damageType": "B",
              "runes": ["home-brew-greater", "Old Smoky"]}
    page = render(weapons=[weapon])
    assert page.strikes["Mace"][0] == "+1 potency, Home Brew (Greater), Old Smoky"
    assert page.inventory["Mace"][1] == "Weapon Potency (+1), Home Brew (Greater), Old Smoky"
    assert "Old Smoky &mdash; no" not in page.page


def test_a_rune_with_a_longer_name_imports(conn):
    unresolved: list[str] = []
    names = ["greaterFlaming", "Greater Giant-Killing", "Lesser Dread", "major striking", "Disrupting"]
    assert character_import._rune_slugs(conn, names, unresolved, "Mace", {}) == [
        "flaming-greater", "giant-killing-greater", "dread-lesser", "striking-major", "vitalizing"
    ]
    assert unresolved == []


# ------------------------------------------------------------ price override

def test_an_override_replaces_the_items_price_and_not_its_runes(render):
    page = render(
        {"item": "orc-warmask", "invested": True, "priceOverride": 50},
        {"item": "steel-shield", "runes": ["reinforcing-rune-minor"], "priceOverride": 12.5},
        {"item": "dagger", "priceOverride": 0},
    )
    assert page.inventory["Orc Warmask"] == ("50 gp", "Invested")
    assert page.inventory["Steel Shield"][0] == "87 gp 5 sp"
    assert page.inventory["Dagger"][0] == "—"
