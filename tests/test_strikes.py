"""The attack modifier and damage of Strikes (#159): what a character always
adds to them, what it adds at times, and what an export has in them already."""

from __future__ import annotations

import html
import json
import re

import pytest

from pf2e_mcp.server import build_tools, character_replay, passive_traits, sheet, strikes

LONGSWORD = {"name": "Longsword", "prof": "martial", "die": "d8", "damageType": "S"}
SHORTSWORD = {"name": "Shortsword", "prof": "martial", "die": "d6", "damageType": "P"}
DAGGER = {"name": "Dagger", "prof": "simple", "die": "d4", "damageType": "P"}
FIST = {"name": "Fist", "prof": "unarmed", "die": "d4", "damageType": "B"}
ARQUEBUS = {"name": "Arquebus", "prof": "martial", "die": "d8", "damageType": "P"}
CROSSBOW = {"name": "Crossbow", "prof": "simple", "die": "d8", "damageType": "P"}


def _document(class_slug: str, level: int, *carried: str, **subclasses: str) -> dict:
    return {
        "schemaVersion": 1, "identity": {"name": "Test", "currentLevel": level},
        "build": {"ancestry": "human", "background": "warrior", "class": class_slug,
                  "subclasses": {k.replace("_", "-"): v for k, v in subclasses.items()}},
        "plan": [{"level": 1}], "gear": {"carried": [{"item": item} for item in carried]},
    }


def _replayed(conn, document: dict, **modifiers: int) -> dict:
    record = character_replay.at_level(document, None, conn)
    record["abilities"].update({a: 10 + 2 * modifier for a, modifier in modifiers.items()})
    return record


def _record(*weapons: dict, level: int = 20, rank: int = 6, specials=(), modifiers=None, **more) -> dict:
    """An export-shaped record with the features in `specials`."""
    abilities = dict.fromkeys(("str", "dex", "con", "int", "wis", "cha"), 10)
    abilities.update({a: 10 + 2 * n for a, n in (modifiers or {"str": 3, "dex": 4}).items()})
    return {
        "name": "Test", "class": "", "ancestry": "Human", "level": level, "abilities": abilities,
        "proficiencies": dict.fromkeys(("unarmed", "simple", "martial", "advanced"), rank),
        "attributes": {"ancestryhp": 8, "classhp": 10}, "feats": [], "specials": list(specials), "armor": [],
        "equipment": [], "weapons": [{"pot": 0, "str": "", "runes": [], **weapon} for weapon in weapons], **more,
    }


def _strikes(record: dict) -> dict:
    """Without the fist that everyone has, unless the record has one."""
    found = build_tools.calculate_derived_stats(record)["strikes"]
    recorded = any(weapon["name"] == "Fist" for weapon in record["weapons"])
    return {**found, "attacks": [a for a in found["attacks"] if recorded or a["name"] != "Fist"]}


def _damage(record: dict) -> dict[str, str]:
    return {a["name"]: a["damage"] for a in _strikes(record)["attacks"]}


# ------------------------------------------------------- weapon specialization

@pytest.mark.parametrize("level, damage, source", [
    (6, "1d8+4", "Strength +4"),
    (7, "1d8+6", "Strength +4, Weapon Specialization +2"),
    (13, "1d8+7", "Strength +4, Weapon Specialization +3"),
    (15, "1d8+10", "Strength +4, Greater Weapon Specialization +6"),
])
def test_a_fighters_weapon_specialization_goes_by_rank(conn, level, damage, source):
    """"You deal 2 additional damage with weapons and unarmed attacks in which
    you are an expert. This damage increases to 3 if you're a master, and to 4 if
    you're legendary" -- 4, 6 and 8 with the greater one."""
    [row] = _strikes(_replayed(conn, _document("fighter", level, "longsword"), str=4))["attacks"]
    assert (row["damage"], row["damage_from"]) == (damage, source)


@pytest.mark.parametrize("feature, by_rank", [
    ("Weapon Specialization", {2: 0, 4: 2, 6: 3, 8: 4}),
    ("Psychic Weapon Specialization", {2: 0, 4: 2, 6: 3, 8: 4}),
])
def test_it_is_for_the_rank_with_the_very_weapon(feature, by_rank):
    for rank, more in by_rank.items():
        record = _record(LONGSWORD, DAGGER, FIST, rank=rank, specials=[feature], modifiers={"str": 1})
        assert set(_damage(record).values()) == {f"1d8{1 + more:+d}", f"1d4{1 + more:+d}"}
    mixed = _record(LONGSWORD, DAGGER, FIST, specials=[feature], modifiers={"str": 1})
    mixed["proficiencies"].update(simple=4, unarmed=8)
    assert _damage(mixed) == {
        "Longsword": "1d8+4", "Dagger": "1d4+3", "Dagger (thrown 10 ft.)": "1d4+3", "Fist": "1d4+5",
    }


def test_a_rank_with_one_weapon_counts(conn):
    """A gunslinger of 7th level is a master with firearms, and an expert with other weapons."""
    rows = _strikes(_replayed(conn, _document("gunslinger", 7, "arquebus", "longsword"), str=2, dex=4))["attacks"]
    assert [(r["rank"], r["damage"]) for r in rows] == [(6, "1d8+4 + 1d4 precision"), (4, "1d8+4")]


@pytest.mark.parametrize("greater", ["Greater Weapon Specialization", "Greater Weapon Specialization (Barbarian)"])
def test_the_greater_one_doubles_it_once(greater):
    record = _record(LONGSWORD, specials=["Weapon Specialization", greater])
    assert _damage(record) == {"Longsword": "1d8+9"}


def test_an_eidolons_is_not_the_summoners():
    assert _damage(_record(LONGSWORD, specials=["Eidolon Weapon Specialization"])) == {"Longsword": "1d8+3"}


# ----------------------------------------------------------- a thief's Dexterity

def test_a_thief_adds_dexterity_in_melee_with_finesse(conn):
    document = _document("rogue", 1, "shortsword", "dagger", "mace", "shortbow", rogue_racket="thief")
    assert _damage(_replayed(conn, document, str=0, dex=4)) == {
        "Shortsword": "1d6+4", "Dagger": "1d4+4", "Dagger (thrown 10 ft.)": "1d4", "Mace": "1d6", "Shortbow": "1d6",
    }
    notes = build_tools.calculate_derived_stats(_replayed(conn, document))["statistic_bonuses"]["not_counted"]
    assert not any("damage" in note for note in notes)


def test_an_attribute_for_some_attack_rolls_only_is_a_note():
    """Takedown Expert's, with a club against the target of Devise a Stratagem."""
    club = {"name": "Club", "prof": "simple", "die": "d6", "damageType": "B"}
    record = _record(club, feats=[["Takedown Expert", None, "Class Feat", 1]], modifiers={"str": 1, "int": 4})
    record["class"] = "Investigator"
    notes = _strikes(record)["not_counted"]
    assert any("Takedown Expert: Intelligence +4 instead of Strength +1 in attack rolls" in note for note in notes)


def test_a_thief_can_and_need_not():
    """"You can add your Dexterity modifier to the damage roll instead"."""
    [row] = _strikes(_record(SHORTSWORD, specials=["Thief"], modifiers={"str": 4, "dex": 2}))["attacks"]
    assert (row["damage"], row["damage_from"]) == ("1d6+4", "Strength +4")


# ---------------------------------------------------------- other lasting bonuses

def test_slingers_precision_is_with_firearms_and_crossbows(conn):
    rows = _damage(_record(CROSSBOW, ARQUEBUS, LONGSWORD, specials=["Slinger's Precision"]))
    assert rows == {"Crossbow": "1d8 + 2 precision", "Arquebus": "1d8+1 + 1d4 precision", "Longsword": "1d8+3"}


def test_precise_strike_is_for_agile_and_finesse_melee(conn):
    found = _strikes(_replayed(conn, _document("swashbuckler", 5, "shortsword", "longsword"), str=0, dex=4))
    assert [a["damage"] for a in found["attacks"]] == ["1d6 + 3 precision", "1d8"]
    assert found["not_counted"] == ["Precise Strike: 3d6 precision damage (Shortsword) with finisher"]


def test_runic_optimization_needs_a_striking_rune():
    """"You deal 2 additional damage with weapons bearing a striking rune.\""""
    etched = {**LONGSWORD, "str": "striking", "runes": ["striking"]}
    record = _record(etched, {**SHORTSWORD}, specials=["Runic Optimization"])
    assert _damage(record) == {"Longsword": "2d8+5", "Shortsword": "1d6+3"}


def test_bonuses_of_one_type_do_not_stack(conn):
    """Two features that each give a +2 status bonus to melee damage."""
    names = [
        name for slug in ("enlarged-chassis", "scion-transformation")
        for name, in conn.execute("SELECT name FROM entries WHERE slug = ? AND pack = 'feats'", (slug,))
    ]
    feats = [[name, None, "Class Feat", 1] for name in names]
    assert len(feats) == 2
    assert _damage(_record(LONGSWORD, feats=feats)) == {"Longsword": "1d8+5"}


def test_kickback_and_the_strength_it_needs():
    """"Characters with a +2 or more Strength modifier ignore the penalty\"."""
    weak, strong = (_strikes(_record(ARQUEBUS, modifiers={"str": s, "dex": 4}))["attacks"][0] for s in (1, 2))
    assert (weak["damage"], strong["damage"]) == ("1d8+1", "1d8+1")
    assert strong["attack"] - weak["attack"] == 2
    assert "Kickback -2" in weak["attack_from"]


def test_a_bomb_has_its_own_dice_and_item_bonus(conn):
    bomb = {"name": "Alchemist's Fire (Moderate)", "prof": "martial", "die": "d8", "damageType": "F"}
    [row] = _strikes(_record(bomb, modifiers={"dex": 4}))["attacks"]
    system = json.loads(conn.execute(
        "SELECT raw_json FROM entries WHERE name = ?", (bomb["name"],)
    ).fetchone()[0])["system"]
    assert (system["damage"]["dice"], system["bonus"]["value"]) == (2, 1)
    assert row["damage"] == "2d8 + 2 persistent + 2 splash"
    assert "item bonus +1" in row["attack_from"]


def test_a_combination_weapons_melee_usage_has_its_own_statistics():
    """Pathbuilder has the melee usage as a weapon of its own."""
    musket = {"name": "Axe Musket - Melee", "prof": "martial", "die": "d8", "damageType": "S"}
    _, row = _strikes(_record(musket, modifiers={"str": 3, "dex": 4}))["attacks"]
    assert (row["damage"], row["attack_from"].split(",")[0]) == ("1d8+3", "Strength +3")


# ---------------------------------------------------------------------- the die

def test_a_permanent_die_increase_happens_once():
    staff = {"name": "Staff", "prof": "simple", "die": "d4", "damageType": "B"}
    both = _strikes(_record(staff, specials=["Twisting Tree", "Humble Strikes"]))["attacks"][0]
    assert (both["damage"], bool(both["die_from"])) == ("1d6+3", True)
    # An export has the larger die in `die` already.
    exported = _strikes(_record({**staff, "die": "d6"}, specials=["Twisting Tree"]))["attacks"][0]
    assert (exported["damage"], "die_from" in exported) == ("1d6+3", False)


# ---------------------------------------------------------- what applies at times

def test_rage_is_listed_and_not_added(conn):
    found = _strikes(_replayed(conn, _document("barbarian", 7, "longsword", "dagger",
                                               barbarian_instinct="fury-instinct"), str=4))
    assert [a["damage"] for a in found["attacks"]] == ["1d8+6", "1d4+6", "1d4+6"]
    assert found["not_counted"] == ["Rage: +7 damage (Longsword), +3 damage (Dagger) during rage"]


@pytest.mark.parametrize("instinct, level, said", [
    ("dragon", 1, "+2 damage (+4 in a draconic rage)"),
    ("dragon", 7, "+2 damage (+8 in a draconic rage)"),
    ("dragon", 15, "+2 damage (+16 in a draconic rage, doubled for the first Strike after Quick-Tempered)"),
    ("spirit", 7, "+2 damage (+7 in a spirit rage)"),
    ("giant", 7, "+2 damage (+10 with an oversized weapon)"),
    ("superstition", 7, "+7 damage (+8 against a creature seen Casting a Spell)"),
    ("fury", 15, "+13 damage (doubled for the first Strike after Quick-Tempered)"),
    # 13 is against any other creature, which is the normal case.
    ("superstition", 15, "+13 damage (+16 against a creature seen Casting a Spell, "
                         "doubled for the first Strike after Quick-Tempered)"),
])
def test_each_value_of_rage_is_named_with_its_condition(conn, instinct, level, said):
    """"When you use draconic rage, you increase the additional damage from Rage
    from 4 to 8. If you have greater weapon specialization, [...] from 8 to 16"
    -- and not "+2 to +32" for all that can come together."""
    document = _document("barbarian", level, "longsword", barbarian_instinct=f"{instinct}-instinct")
    assert _strikes(_replayed(conn, document, str=4))["not_counted"] == [f"Rage: {said} during rage"]


def test_each_weapon_has_its_own_values(conn):
    document = _document("barbarian", 7, "longsword", "dagger", barbarian_instinct="dragon-instinct")
    assert _strikes(_replayed(conn, document, str=4))["not_counted"] == [
        "Rage: +2 damage (Longsword; +8 in a draconic rage), +1 damage (Dagger; +4 in a draconic rage) during rage"
    ]


@pytest.mark.parametrize("feat, note", [
    ("Undead Slayer", "+1 damage (+2 against a target with the vampire trait) against a target that is undead"),
    # By how doomed and wounded the character is, in every combination.
    ("Lifeblood's Call", "+2 damage (up to +8, see its text) while doomed or while wounded"),
])
def test_other_bonuses_that_go_up_at_times(feat, note):
    assert _strikes(_record(LONGSWORD, feats=[[feat, None, "Class Feat", 1]]))["not_counted"] == [f"{feat}: {note}"]


def test_sneak_attack_is_listed_with_its_dice(conn):
    record = _replayed(conn, _document("rogue", 11, "shortsword", "longsword", rogue_racket="thief"), dex=4)
    assert _strikes(record)["not_counted"] == [
        "Sneak Attack: 3d6 precision damage (Shortsword) against a target that is off-guard"
    ]


def test_a_critical_hit_is_not_every_hit():
    record = _record(LONGSWORD, feats=[["Sacred Weapon", None, "Class Feat", 1]])
    found = _strikes(record)
    assert found["attacks"][0]["damage"] == "1d8+3"
    assert all("critical hit" in note for note in found["not_counted"])


def test_what_an_action_adds_to_its_own_strike_is_not_listed():
    record = _record(LONGSWORD, feats=[["Vicious Swing", None, "Class Feat", 1]])
    assert _strikes(record) == _strikes(_record(LONGSWORD))


# --------------------------------------------------------------------- an export

def test_an_exports_damage_bonus_is_the_total(conn):
    """Of a fighter of 20th level with Strength +7, legendary, it is 15."""
    fighter = {"specials": ["Weapon Specialization", "Greater Weapon Specialization"], "rank": 8,
               "modifiers": {"str": 7}}
    assert _damage(_record({**LONGSWORD, "attack": 35, "damageBonus": 15}, **fighter)) == {"Longsword": "1d8+15"}
    # What it has over that, by whatever this project doesn't know of, is kept.
    [row] = _strikes(_record({**LONGSWORD, "attack": 35, "damageBonus": 17}, **fighter))["attacks"]
    assert (row["damage"], row["damage_from"].rpartition(", ")[2]) == ("1d8+17", "stated in the export +2")
    # A replayed document has a 0 that says nothing, as has an export's lower number.
    assert _damage(_record({**LONGSWORD, "damageBonus": 0}, **fighter)) == {"Longsword": "1d8+15"}


def test_an_exports_extra_damage_is_reported_and_not_added():
    found = _strikes(_record({**LONGSWORD, "attack": 29, "damageBonus": 3, "extraDamage": ["1d6 Fire"]}))
    assert found["attacks"][0]["damage"] == "1d8+3"
    assert found["not_counted"] == ["The export lists extra damage of runes and the like: Longsword 1d6 Fire"]


def test_an_attack_the_rules_data_lacks_keeps_the_exports_numbers():
    claw = {"name": "Special Unarmed Tiger Claw", "prof": "unarmed", "die": "d8", "attack": 31, "damageBonus": 4}
    [row] = _strikes(_record(claw))["attacks"]
    assert (row["attack"], row["damage"]) == (31, "1d8+4")


# --------------------------------------------------------------------- the sheet

@pytest.mark.parametrize("carried", [["shortsword"], ["shortsword", "dagger", "mace"]])
def test_the_sheet_prints_the_same(conn, tmp_path, carried):
    record = _replayed(conn, _document("rogue", 15, *carried, rogue_racket="thief"), str=1, dex=5)
    found = build_tools.calculate_derived_stats(record)["strikes"]
    path = tmp_path / "sheet.html"
    sheet.render_character_sheet(record, str(path))
    page = html.unescape(path.read_text(encoding="utf-8"))
    core, notes = (re.search(rf'data-sec="{name}"(.*?)</section>', page, re.S)[1] for name in ("core", "notes"))
    for attack in found["attacks"]:
        assert f'<td class="r bn">+{attack["attack"]}</td>' in core
        assert f'title="{attack["damage_from"]}">{attack["damage"]}<div' in core
        # With few Strikes there is room beside them.
        assert (f"Damage: {attack['damage_from']}" in core) is (len(carried) == 1)
        assert attack["damage_from"] in notes
    [sneak_attack] = found["not_counted"]
    assert sneak_attack in notes
    assert (sneak_attack in core) is (len(carried) == 1)
    assert "Sneak Attack" in core


# ----------------------------------------------------------- the rules it reads

#: What some weapon always gets from a feature, feat, heritage or item that is
#: held alone, as read against its text. A new one belongs here once it has been.
ALWAYS = {
    "burn-it", "enlarged-chassis", "frostbite-runes", "humble-strikes", "psychic-weapon-specialization",
    "scion-transformation", "shield-warfare", "slingers-precision", "spirit-striking", "the-avalanche", "thief",
    "twisting-tree", "weapon-specialization",
}


#: What makes the damage die of a fist larger: each says that it is a d6.
FISTS = {
    "arcane-fists", "ferrousoul", "hand-of-the-lich", "martial-artist-dedication", "mummy-dedication", "powerful-fist",
    "spirit-warrior-dedication", "warrior-automaton", "warrior-jotunborn",
}


def test_every_source_of_a_lasting_bonus_has_been_read(conn):
    """Each entry whose rules can change a Strike, alone, on a few kinds of weapon."""
    weapons = [
        LONGSWORD, SHORTSWORD, DAGGER, CROSSBOW, ARQUEBUS, FIST, {**FIST, "name": "Horns"},
        {"name": "Staff", "prof": "simple", "die": "d4", "damageType": "B"},
        {"name": "Shield Boss", "prof": "martial", "die": "d6", "damageType": "B"},
        {"name": "Alchemist's Fire (Greater)", "prof": "martial", "die": "d8", "damageType": "F"},
    ]
    record = _record(*weapons, modifiers={"str": 3, "dex": 4, "int": 3})
    prof, abilities = record["proficiencies"], record["abilities"]

    def numbers(more: dict) -> dict:
        rows = strikes.derive(conn, {**record, **more}, abilities=abilities, prof_level=20, proficiencies=prof,
                              favored=[]).rows
        return {row.name: (row.attack, row.damage) for row in rows if row.recorded}

    plain, found = numbers({}), set()
    keys = {"FlatModifier", "DamageDice", "ItemAlteration"}
    for row in conn.execute(
        "SELECT name, slug, pack, type, raw_json FROM entries WHERE pack IN ('feats', 'class-features', 'heritages', "
        "'ancestry-features', 'equipment') AND type NOT IN ('weapon', 'consumable') "
        "AND raw_json LIKE '%\"rules\"%' AND (raw_json LIKE '%damage%' OR raw_json LIKE '%attack%')"
    ).fetchall():
        if not any(rule.get("key") in keys for rule in json.loads(row["raw_json"])["system"].get("rules") or []):
            continue
        held = {
            "equipment": {"equipment": [[row["name"], 1, "Invested"]]}, "heritages": {"heritage": row["name"]},
        }.get(row["pack"], {"specials": [row["name"]]})
        if numbers(held) != plain:
            found.add(row["slug"])
    # That one gives the horns, and with the finesse trait.
    assert found - {"puncturing-horn"} == ALWAYS | FISTS


def test_the_corrected_rules_are_still_wrong(conn):
    """Each entry in `CORRECTED` still has the rule it replaces."""
    for slug, rules in strikes.CORRECTED.items():
        [raw] = [r[0] for r in conn.execute(
            "SELECT raw_json FROM entries WHERE slug = ? AND pack IN ('feats', 'class-features', 'equipment')", (slug,)
        )]
        given = json.loads(raw)["system"]["rules"]
        values = {rule.get("value") for rule in given if rule["key"] == "FlatModifier"}
        # Burn It!'s value is right, and its condition isn't.
        assert slug == "burn-it" or values and values.isdisjoint(rule["value"] for rule in rules)
        assert all(rule not in given for rule in rules)


def test_name_variants_is_shared():
    assert ("Assurance", True) in passive_traits.name_variants("Assurance (Medicine)")
