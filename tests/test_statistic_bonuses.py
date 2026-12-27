"""Bonuses a character always has to AC, saves, Perception, initiative and
skills, and the runes a specific magic item comes with (#87).

The rules data says what each entry gives, so the audits at the end go through
all of it: an entry in a shape this doesn't read has to fail here rather than be
left out of a total without a word.
"""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import build_tools, character_import, character_replay, sheet, statistic_bonuses, worn_armor
from pf2e_mcp.server import pf2e_math as m

ABILITIES = {"str": 18, "dex": 18, "con": 14, "int": 10, "wis": 14, "cha": 10}


def _character(**more) -> dict:
    return {
        "name": "Equipped", "class": "Rogue", "ancestry": "Orc", "level": 10, "abilities": ABILITIES,
        "proficiencies": {
            "fortitude": 4, "reflex": 4, "will": 4, "perception": 4, "unarmored": 2, "light": 4, "medium": 4,
            "heavy": 4, "martial": 6, "athletics": 4,
        },
        "attributes": {"ancestryhp": 10, "classhp": 10},
        "feats": [], "armor": [], "weapons": [], "equipment": [], **more,
    }


def _stats(**more) -> dict:
    return build_tools.calculate_derived_stats(_character(**more))


def _gained(**more) -> dict[str, int]:
    """How far each statistic is above the same character's without `more`."""
    plain, changed = _stats(), _stats(**more)
    flat = [{**{k: s[k] for k in ("ac", "perception", "initiative")}, **s["saves"], **s["skills"]}
            for s in (plain, changed)]
    return {k: flat[1][k] - flat[0][k] for k in flat[0] if flat[1][k] != flat[0][k]}


def _worn(name: str, **more) -> dict:
    return {"name": name, "worn": True, "pot": 0, "res": "", "runes": [], **more}


def _feat(name: str) -> list:
    return [name, None, "Class Feat", 1]


def _document(*carried: dict, level: int = 10) -> dict:
    return {
        "schemaVersion": 1,
        "identity": {"name": "Equipped", "currentLevel": level},
        "build": {"ancestry": "orc", "background": "acolyte", "class": "fighter", "heritage": None},
        "plan": [{"level": 1}],
        "gear": {"carried": list(carried)},
    }


# ------------------------------------------------------------------ what counts

SAVES = dict.fromkeys(("fortitude", "reflex", "will"), 1)


@pytest.mark.parametrize("item, gained", [
    ("Mask of the Mantis", {"perception": 1, "initiative": 1}),
    ("Bands of Force", {"ac": 1, **SAVES}),
    ("Bracers of Pain", {"will": 2}),
    ("Sash of Prowess", {"athletics": 2, "acrobatics": 2}),
    ("Boots of Dazzling Danger", {"intimidation": 2}),
])
def test_an_invested_items_bonus_is_in_the_total(conn, item, gained):
    assert _gained(equipment=[[item, 1, "Invested"]]) == gained
    assert _gained(equipment=[[item, 1]]) == {}
    assert _gained(equipment=[[item, 1, "a-backpack", "Invested"]]) == {}


@pytest.mark.parametrize("feat, gained", [
    ("Superior Sight", {"perception": 2, "initiative": 2}),
    ("Peerless Form", {"fortitude": 2, "will": 2}),
    ("Incredible Initiative", {"initiative": 2}),
])
def test_a_feats_bonus_is_in_the_total(conn, feat, gained):
    assert _gained(feats=[_feat(feat)]) == gained


def test_a_heritage_and_an_ancestry_feature_count_too(conn):
    assert _gained(heritage="Ponygait Centaur") == {"reflex": 1}
    # Emotionally Unaware: "-1 circumstance penalty to Diplomacy and Performance checks".
    assert _gained(ancestry="Android") == {"diplomacy": -1, "performance": -1}


def test_bonuses_of_one_type_do_not_stack(conn):
    # +2 circumstance to Perception and +2 circumstance to initiative.
    assert _gained(feats=[_feat("Superior Sight"), _feat("Incredible Initiative")]) == {
        "perception": 2, "initiative": 2,
    }
    masks = [["Mask of the Mantis", 1, "Invested"], ["Robe of Eyes", 1, "Invested"]]
    assert _gained(equipment=masks) == {"perception": 3, "initiative": 3}
    # Of two types, both count.
    assert _gained(equipment=masks, feats=[_feat("Superior Sight")]) == {"perception": 5, "initiative": 5}


def test_a_bonus_to_perception_for_initiative_counts_for_initiative(conn):
    """Battlefield Surveyor, which a fighter has from 7th level: "a +2
    circumstance bonus to Perception checks for initiative". The rules data has
    some of these on initiative and some on Perception."""
    fighter, rogue = _stats(**{"class": "Fighter"}), _stats()
    assert fighter["perception"] == rogue["perception"]
    assert fighter["initiative"] == rogue["initiative"] + 2
    assert _gained(feats=[_feat("Medium's Awareness")]) == {"initiative": 2}
    assert _stats(**{"class": "Fighter"}, feats=[_feat("Incredible Initiative")])["initiative"] == fighter["initiative"]
    # Harmlessly Cute is for Deception.
    assert _gained(feats=[_feat("Harmlessly Cute")]) == {}


def test_bands_of_force_do_not_add_to_armor_or_its_runes(conn):
    bands = [["Bands of Force (Greater)", 1, "Invested"]]
    plain = _stats(armor=[_worn("Leather Armor", pot=2, res="resilient")])
    banded = _stats(armor=[_worn("Leather Armor", pot=2, res="resilient")], equipment=bands)
    assert banded["ac"] == plain["ac"]  # +1 leather and +2 potency are more than +2
    assert banded["saves"] == {save: n + 1 for save, n in plain["saves"].items()}
    assert [s["source"] for s in banded["statistic_bonuses"]["counted"]["will"]] == ["Bands of Force (Greater)"]
    assert "ac" not in banded["statistic_bonuses"]["counted"]


def test_bands_of_force_limit_dexterity(conn):
    """"a maximum Dexterity modifier of +5 as armor"."""
    nimble = {"abilities": {**ABILITIES, "dex": 24}}
    assert _stats(**nimble, equipment=[["Bands of Force", 1, "Invested"]])["ac"] == _stats(**nimble)["ac"] - 2 + 1
    assert _stats(**nimble, equipment=[["Bands of Force", 1]])["ac"] == _stats(**nimble)["ac"]


def test_an_untyped_bonus_adds_to_a_resilient_rune(conn):
    """Armor of the Holy Warrior: "your item bonus from the greater resilient
    rune increases from +2 to +3"."""
    assert _gained(armor=[_worn("Armor of the Holy Warrior")])["will"] == 3


def test_a_shadow_rune_counts_on_worn_armor_only(conn):
    for name in ("Shadow (Greater)", "shadow-greater", "Greater Shadow"):
        assert _gained(armor=[_worn("Leather Armor", runes=[name])])["stealth"] == 2
    assert "stealth" not in _gained(armor=[_worn("Leather Armor", runes=["Shadow"], worn=False)])
    assert _gained(equipment=[["Shadow", 1]]) == {}


# ------------------------------------------------------- what is only reported

def test_a_condition_is_reported_and_not_counted(conn):
    for more, note in (
        ({"equipment": [["Boots of Bounding", 1, "Invested"]]},
         "Boots of Bounding: +2 item bonus to Athletics, only when (action:high-jump or action:long-jump)"),
        ({"equipment": [["Spectral Opera Glasses", 1]]},
         "Spectral Opera Glasses: +2 item bonus to Perception, only while held"),
        ({"weapons": [{"name": "Chronomancer Staff"}]},
         "Chronomancer Staff: +1 circumstance bonus to initiative, only while held"),
        ({"feats": [_feat("Twitchy")]},
         "Twitchy: +1 circumstance bonus to AC and saving throws, only when origin:type:hazard"),
    ):
        bonuses = _stats(**more)["statistic_bonuses"]
        assert note in bonuses["not_counted"]
    assert _gained(equipment=[["Boots of Bounding", 1, "Invested"], ["Spectral Opera Glasses", 1]]) == {}


def test_a_choice_the_record_does_not_name_is_reported(conn):
    notes = _stats(equipment=[["Helm of Zeal", 1, "Invested"]])["statistic_bonuses"]["not_counted"]
    assert (
        "Helm Of Zeal: +2 item bonus to the skill chosen for it, which isn't recorded: put it in the item's "
        "`parameter`, such as 'acrobatics'"
    ) in notes


@pytest.mark.parametrize("level, value", [(16, 2), (17, 3)])
def test_a_formula_of_the_level_is_worked_out(level, value):
    assert statistic_bonuses.amount("ternary(gte(@actor.level,17),3,2)", level) == value


def test_a_formula_of_anything_else_is_not():
    assert statistic_bonuses.amount("@item.system.runes.potency", 10) is None
    assert statistic_bonuses.amount("__import__('os')", 10) is None


# ------------------------------------------------------------ stated by the record

def test_a_stated_bonus_is_not_added_to_the_items_own(conn):
    mask = [["Mask of the Mantis (Greater)", 1, "Invested"]]
    assert _gained(equipment=mask, mods={"Perception": {"Item Bonus": 2}}) == {"perception": 2, "initiative": 2}
    assert _gained(mods={"Perception": {"Item Bonus": 2}}) == {"perception": 2, "initiative": 2}
    armbands = [["Armbands of Athleticism", 1, "Invested"]]
    for stated in ({}, {"mods": {"Athletics": {"Item Bonus": 2}}}, {"skillItemBonuses": {"athletics": 2}}):
        assert _gained(equipment=armbands, **stated) == {"athletics": 2}


def test_a_document_its_export_and_its_sheet_agree(conn, tmp_path):
    document = _document(
        {"item": "armbands-of-athleticism", "invested": True}, {"item": "belt-of-good-health"},
        {"item": "boots-of-bounding", "invested": True}, {"item": "mask-of-the-mantis", "invested": True},
        {"item": "bands-of-force", "invested": True},
        level=13,
    )
    bare = build_tools.calculate_derived_stats(character_replay.at_level(_document(level=13), 13, conn))
    state = character_replay.at_level(document, 13, conn)
    stats = build_tools.calculate_derived_stats(state)
    assert stats["skills"] == {**bare["skills"], "athletics": bare["skills"]["athletics"] + 2}
    assert stats["hp"] == bare["hp"] + 4
    assert (stats["perception"], stats["ac"]) == (bare["perception"] + 1, bare["ac"] + 1)
    assert state["attributes"]["speed"] == 30

    export = character_import.to_pathbuilder(document, 13, conn)["build"]
    assert export["mods"] == {"Athletics": {"Item Bonus": 2}}
    exported = build_tools.calculate_derived_stats(export)
    for key in ("ac", "saves", "perception", "initiative", "skills", "hp"):
        assert exported[key] == stats[key], key

    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(document, str(out))
    page = out.read_text(encoding="utf-8")
    athletics = re.search(r'>Athletics<.*?class="t[^"]*">([+-]\d+)</td>', page, re.S)
    assert int(athletics[1]) == stats["skills"]["athletics"]
    assert "Perception +1 item (Mask of the Mantis)" in page
    assert "only when (action:high-jump or action:long-jump)" in page


def test_the_sheet_prints_initiative_where_it_differs(conn, tmp_path):
    out = tmp_path / "sheet.html"
    for feats, printed in (([], False), ([_feat("Incredible Initiative")], True)):
        character = _character(feats=feats, quickReference=None)
        sheet.render_character_sheet(character, str(out))
        assert ('<span class="nm">Initiative</span>' in out.read_text(encoding="utf-8")) is printed


# ------------------------------------------------------- a specific item's own runes

def test_a_specific_armors_own_runes_count(conn):
    """Dragonplate: "This suit of +2 greater resilient dragonhide full plate"."""
    plate = _stats(armor=[_worn("Full Plate", pot=2, res="greater resilient")])
    for recorded in ({}, {"pot": 2, "res": "greaterResilient"}, {"pot": 1, "res": "resilient"}):
        dragonplate = _stats(armor=[_worn("Dragonplate", **recorded)])
        assert (dragonplate["ac"], dragonplate["saves"]) == (plate["ac"], plate["saves"])
    better = _stats(armor=[_worn("Dragonplate", pot=3, res="major resilient")])
    assert (better["ac"], better["saves"]["will"]) == (plate["ac"] + 1, plate["saves"]["will"] + 1)


def test_the_sheet_names_a_specific_armors_runes(conn):
    lib = sheet._Library(conn)
    armor, _ = sheet._armor_stats(_character(armor=[_worn("Dragonplate")]), lib, ABILITIES)
    assert armor["potency"] == 2
    assert armor["rune_labels"] == ["+2 potency", "greater resilient"]


def _strike(conn, **weapon) -> dict:
    character = _character(weapons=[{"prof": "martial", "die": "d8", "pot": 0, "str": "", "runes": [], **weapon}])
    rows, _ = sheet._strikes(character, ABILITIES, 10, character["proficiencies"], sheet._Library(conn))
    return rows[0]


def test_a_specific_weapons_own_runes_count(conn):
    row = conn.execute(
        "SELECT name, raw_json FROM entries WHERE pack = 'equipment' AND slug = 'gloaming-arc'"
    ).fetchone()
    assert json.loads(row["raw_json"])["system"]["runes"]["potency"] == 2
    # "This black +2 striking scimitar"
    own, scimitar = _strike(conn, name=row["name"], die="d6"), _strike(conn, name="Scimitar", die="d6")
    assert own["attack"] == scimitar["attack"] + 2
    assert own["damage"].startswith("2d6") and scimitar["damage"].startswith("1d6")
    assert own["rune_labels"] == ["+2 potency", "striking"]
    better = _strike(conn, name=row["name"], die="d6", pot=3, str="greater striking")
    assert (better["attack"], better["damage"][:3]) == (own["attack"] + 1, "3d6")


def test_a_specific_shields_own_rune_counts(conn):
    """Its text has the values with the rune, the rules data those without."""
    lib, seen = sheet._Library(conn), 0
    for row in conn.execute("SELECT name, raw_json FROM entries WHERE pack = 'equipment' AND type = 'shield'"):
        system = json.loads(row["raw_json"])["system"]
        text = re.search(r"\(Hardness (\d+), HP (\d+), BT (\d+)\)", system["description"]["value"])
        # The energized shields share one text; the Vambrace of Gorum's data has a steel shield's values.
        skip = row["name"].startswith("Energized Shield") or row["name"] == "Vambrace of Gorum"
        if text and m.built_in_rune(system, "reinforcing") and not skip:
            stats = sheet._shield_stats({"equipment": [[row["name"], 1]]}, lib)
            assert (stats["hardness"], stats["hp"], stats["broken_threshold"]) == tuple(map(int, text.groups())), (
                row["name"])
            seen += 1
    assert seen >= 6


def test_a_reinforcing_rune_never_lowers_a_shield(conn):
    lib = sheet._Library(conn)
    plain = sheet._shield_stats({"equipment": [["Sturdy Shield (Supreme)", 1]]}, lib)
    etched = sheet._shield_stats({"armor": [{"name": "Sturdy Shield (Supreme)", "runes": ["reinforcing-rune-minor"]}]}, lib)
    assert (etched["hardness"], etched["hp"]) == (plain["hardness"], plain["hp"])


# ------------------------------------------------------- runes on a carried shield

def test_a_documents_shield_keeps_its_rune(conn, tmp_path):
    lib = sheet._Library(conn)
    document = _document({"item": "steel-shield", "runes": ["reinforcing-rune-minor"]})
    state = character_replay.at_level(document, 10, conn)
    shield = sheet._shield_stats(state, lib)
    assert (shield["hardness"], shield["hp"], shield["broken_threshold"]) == (8, 64, 32)
    assert build_tools.calculate_derived_stats(state)["shield"]["ac_bonus"] == 2
    rows, _ = sheet._inventory(state, lib)
    assert "Reinforcing Rune (Minor)" in rows

    export = character_import.to_pathbuilder(document, 10, conn)
    assert export["build"]["equipment"] == []
    assert sheet._shield_stats(export["build"], lib)["hardness"] == 8
    back = character_import.from_pathbuilder(export, conn)
    back = back.get("document", back)
    assert back["gear"]["carried"] == [{"item": "steel-shield", "runes": ["reinforcing-rune-minor"]}]


def test_a_shield_without_a_rune_stays_a_plain_row(conn):
    state = character_replay.at_level(_document({"item": "steel-shield"}), 10, conn)
    assert state["equipment"] == [["Steel Shield", 1]]


# ------------------------------------------------------------------- the audits

_SPEEDS = set(statistic_bonuses.SPEEDS.values())  # tests/test_speeds.py has these
_HELD_PACKS = ("feats", "class-features", "heritages", "ancestry-features", "backgrounds", "ancestries", "classes")

#: Selectors of rules without a condition that are read elsewhere or have no
#: number here: damage, Hit Points, travel speed and DCs. A bare "sailing" is
#: another name for the Lore beside it.
_NOT_READ = re.compile(
    r".*damage|hp|travel-speed|.*-dc|dying-recovery-check|healing|"
    r"sailing|midwifery|mercantile|gunslinger|crimson-fulcrum-lens|emerald-fulcrum-lens|"
    r"ochre-fulcrum-lens|\{item\|flags\.system\.rulesSelections\.\w+\}"
)


def _entries(conn, *packs: str):
    marks = ",".join("?" for _ in packs)
    for row in conn.execute(f"SELECT name, slug, type, pack, raw_json FROM entries WHERE pack IN ({marks})", packs):
        yield row, json.loads(row["raw_json"]).get("system") or {}


def test_every_unconditional_modifier_is_read_or_known(conn):
    unknown = set()
    for row, system in _entries(conn, "equipment", *_HELD_PACKS):
        for rule in system.get("rules") or []:
            if rule.get("key") != "FlatModifier" or rule.get("predicate") or rule.get("type") in ("proficiency", "ability"):
                continue
            selectors = statistic_bonuses.listed(rule.get("selector"))
            unknown |= {
                (row["slug"], s) for s in selectors
                if not statistic_bonuses.statistics_of([s]) and not _NOT_READ.fullmatch(str(s))
            }
            if statistic_bonuses.statistics_of(selectors) and statistic_bonuses.amount(rule["value"], 10) is None:
                unknown.add((row["slug"], rule["value"]))
    # Its amount goes by the weapon's rune, and it has to be held.
    assert unknown == {("gloaming-arc", "min(max(1,-1+@item.system.potencyRune.value),2)")}


def test_no_unconditional_bonus_to_ac_is_a_circumstance_bonus(conn):
    """A raised shield's is one, and `shield.ac_raised` simply adds it."""
    for row, system in _entries(conn, "equipment", *_HELD_PACKS):
        found, _ = statistic_bonuses.modifiers(row["name"], system.get("rules") or [])
        assert not [b for b in found if "ac" in b.statistics and b.type == "circumstance"], row["name"]


def test_every_item_with_such_a_bonus_gives_it(conn):
    """Each entry whose rules always give something, through the whole tool."""
    checked = 0
    for row, system in _entries(conn, "equipment", "feats"):
        found, _ = statistic_bonuses.modifiers(row["name"], system.get("rules") or [], 10)
        wanted = {s for b in found for s in b.statistics if b.value and s not in _SPEEDS}
        usage = str((system.get("usage") or {}).get("value") or "")
        if not wanted or row["type"] in ("weapon", "shield") or usage.startswith("held"):
            continue
        if row["type"] == "armor":
            more = {"armor": [_worn(row["name"])]}
        elif usage.startswith("etched"):
            more = {"armor": [_worn("Leather Armor", runes=[row["slug"]])]}
        elif row["pack"] == "feats":
            more = {"feats": [_feat(row["name"])]}
        else:
            more = {"equipment": [[row["name"], 1, "Invested"]]}
        derived = statistic_bonuses.derive(conn, _character(**more))
        assert wanted <= {s for b in derived.found for s in b.statistics if b.source == row["name"]}, row["name"]
        checked += 1
    assert checked > 100


def test_bonuses_in_the_text_only_are_listed(conn):
    """Items whose text gives a bonus with no condition and that have no rule
    element for it, against FROM_TEXT."""
    names = "|".join((*(s.capitalize() for s in statistic_bonuses.SKILLS), "Perception", "AC", "saving throws",
                      "initiative rolls", "Fortitude", "Reflex", "Will"))
    one = rf"(?:{names}|(?:[A-Z][\w']+ )+Lore)(?: checks| saves| saving throws)?"
    given = re.compile(
        r"(?:^|\. )(?:While you (?:hold|wear|carry) [^.,]*, )?"
        rf"[^.,]*?\+(\d) (?:item|status|circumstance)? ?bonus to ({one}(?:(?:,| and) {one})*)"
        rf"(?: while wearing[^.]*)?\."
    )
    #: The armor's `res`, a light others stand in, and one creature it was used on.
    elsewhere = {"resilient", "resilient-greater", "resilient-major", "the-hollow-star", "destiny-blade"}
    found = {}
    for row, system in _entries(conn, "equipment"):
        if row["type"] not in ("equipment", "armor", "weapon", "shield", "backpack"):
            continue
        if any(r.get("key") == "FlatModifier" for r in system.get("rules") or []):
            continue
        text = " ".join(re.sub(r"<[^>]+>", " ", (system.get("description") or {}).get("value") or "").split())
        if match := given.search(text.split("Activate")[0]):
            skills = tuple(
                s for s in statistic_bonuses.STATISTICS if s != "lore" and s.capitalize() in match[2]
            ) + tuple(
                statistic_bonuses.lore(name) for name in re.findall(r"((?:[A-Z][\w']+ )+Lore)", match[2])
            )
            found[row["slug"]] = (skills, int(match[1]))
    # Upstream gave the boots a rule element in 8.7.2.
    since = {"boots-of-dazzling-danger"} - found.keys()
    assert {k: v for k, v in found.items() if k not in elsewhere} == {
        k: v for k, v in statistic_bonuses.FROM_TEXT.items() if k not in since
    }


def test_everything_whose_text_raises_a_lore_is_known(conn):
    """Any wording, conditions included, that no rule element has."""
    raises = re.compile(r"bonus(?:es)? (?:to|on) [^.]*\bLore\b")
    #: What an activation gives, to its user or to allies, or an ability to one
    #: check it has the character make.
    for_a_time = {
        "ancestral-geometry", "storied-skin", "paradigm-cube", "explosive-entry", "harrow-casting", "peer-beyond",
        "relinquish-control", "reborn-soul",
    }
    found = set()
    for row, system in _entries(conn, "equipment", *_HELD_PACKS):
        text = " ".join(re.sub(r"<[^>]+>", " ", (system.get("description") or {}).get("value") or "").split())
        if row["type"] == "consumable" or not raises.search(text) or row["slug"] in statistic_bonuses.FROM_TEXT:
            continue
        rules = [*(system.get("rules") or []), *statistic_bonuses.RULES_FROM_TEXT.get(row["slug"], [])]
        selectors = [s for r in rules for s in statistic_bonuses.listed(r.get("selector"))]
        if not any(s == "lore" or s.endswith("-lore") for s in statistic_bonuses.statistics_of(selectors)):
            found.add(row["slug"])
    # Upstream gave the staff a rule element in 8.7.2.
    assert found - {"quotidian-staff", "quotidian-staff-greater"} == for_a_time


def test_a_bonus_in_both_the_text_and_a_rule_is_listed_once(conn):
    """Boots of Dazzling Danger: in the text only until 8.7.2."""
    derived = statistic_bonuses.derive(conn, _character(equipment=[["Boots of Dazzling Danger", 1, "Invested"]]))
    assert [(b.statistics, b.type, b.value) for b in derived.found] == [(("intimidation",), "item", 2)]


def test_every_built_in_rune_is_a_tier_the_sheet_can_name(conn):
    highest = {"potency": 4, **{k: len(m.FUNDAMENTAL_RUNES[k]) for k in ("striking", "resilient", "reinforcing")}}
    counts = dict.fromkeys(highest, 0)
    for row, system in _entries(conn, "equipment"):
        if row["type"] in ("weapon", "armor", "shield"):
            for rune, top in highest.items():
                tier = m.built_in_rune(system, rune)
                assert 0 <= tier <= top, (row["name"], rune)
                counts[rune] += bool(tier)
    assert all(counts.values())


def test_every_specific_armor_and_weapon_uses_its_own_runes(conn):
    """Through the tools: each is as good as the same item recorded with its
    runes, and better than one whose record is taken at its word."""
    lib, checked = sheet._Library(conn), {"armor": 0, "weapon": 0}
    proficiencies = {**_character()["proficiencies"], "unarmed": 6}
    for row, system in _entries(conn, "equipment"):
        potency = m.built_in_rune(system, "potency")
        tier = m.built_in_rune(system, "resilient" if row["type"] == "armor" else "striking")
        if row["type"] not in checked or not (potency or tier):
            continue
        if row["type"] == "armor":
            worn = worn_armor.find(conn, {"armor": [_worn(row["name"])]})
            assert (worn.potency, worn.resilient) == (potency, tier), row["name"]
        else:
            weapon = {"name": row["name"], "prof": "martial", "die": "d8"}
            rows, _ = sheet._strikes({"weapons": [weapon]}, ABILITIES, 10, proficiencies, lib)
            assert rows[0]["attack"] == 4 + 16 + potency, row["name"]
            # "Ghosthand's Comet is a +4 major striking [...] firearm. It deals 5d8 force damage".
            dice = max(1 + tier, system["damage"]["dice"])
            # The runes of handwraps are the fist's.
            die = "d4" if rows[0]["name"] == "Fist" else "d8"
            assert rows[0]["damage"].startswith(f"{dice}{die}"), row["name"]
        checked[row["type"]] += 1
    assert checked["armor"] > 100 and checked["weapon"] > 300
