"""Import from and export to the file Pathbuilder itself writes (#57).

The builds here are made up, in the shape of real exports: Pathbuilder's own
spelling of runes, a feat's choice at index 1, slots in `perDay`, a wizard's
spellbook in `spells` and the day's preparation in `prepared`.
"""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import build_tools, character, character_import, character_replay, sheet

ABILITIES = {
    "str": 10, "dex": 14, "con": 14, "int": 12, "wis": 18, "cha": 10,
    "breakdown": {
        "ancestryFree": ["Wis", "Con"], "ancestryBoosts": [], "ancestryFlaws": [],
        "backgroundBoosts": ["Wis", "Dex"], "classBoosts": ["Wis"],
        "mapLevelledBoosts": {"1": ["Wis", "Con", "Dex", "Int"]},
    },
}


def _build(class_name: str, level: int = 1, **fields) -> dict:
    return {
        "name": "Test Subject", "class": class_name, "level": level, "ancestry": "Human",
        "heritage": "Versatile Human", "background": "Field Medic", "abilities": ABILITIES,
        "proficiencies": {}, "feats": [], "specials": [], **fields,
    }


def _import(conn, build: dict) -> dict:
    return character_import.from_pathbuilder({"success": True, "build": build}, conn)


def _document(class_slug: str, level: int, plan=(), **fields) -> dict:
    build = {"class": class_slug, "ancestry": "human", "heritage": "versatile-human",
             "background": "field-medic", **fields.pop("build", {})}
    return {"schemaVersion": 1, "identity": {"name": "Test Subject", "currentLevel": level},
            "build": build, "plan": list(plan), **fields}


def _export(conn, document: dict) -> dict:
    return character_import.to_pathbuilder(document, None, conn)["build"]


def _choices(document: dict, slot: str) -> list[dict]:
    return [c for e in document["plan"] for c in e.get("choices") or [] if c["slot"] == slot]


def _wizard(**caster) -> dict:
    return {"name": "Wizard", "magicTradition": "arcane", "spellcastingType": "prepared",
            "ability": "int", "proficiency": 2, "innate": False, **caster}


BOOK = [
    {"spellLevel": 0, "list": ["Detect Magic", "Light", "Shield", "Ignition", "Message", "Sigil", "Daze"]},
    {"spellLevel": 1, "list": ["Force Barrage", "Runic Weapon", "Sleep", "Fear", "Grease"]},
]
PER_DAY = [5, 2, 0, 0, 0, 0, 0, 0, 0, 0, 0]


# ------------------------------------------------------------------ import


def test_a_wizard_gets_what_is_prepared_and_keeps_the_book(conn):
    document = _import(conn, _build("Wizard", spellCasters=[_wizard(
        perDay=PER_DAY, spells=BOOK,
        prepared=[{"spellLevel": 0, "list": ["Light", "Shield"]},
                  {"spellLevel": 1, "list": ["Force Barrage", "Force Barrage"]}],
    )]))
    [entry] = document["spellcasting"]["entries"]
    assert entry["spells"] == {"0": ["light", "shield"], "1": ["force-barrage", "force-barrage"]}
    assert entry["spellbook"]["1"] == ["force-barrage", "runic-weapon", "sleep", "fear", "grease"]
    assert "note" not in entry
    [caster] = _export(conn, document)["spellCasters"]
    assert caster["spells"] == BOOK
    assert caster["prepared"][1] == {"spellLevel": 1, "list": ["Force Barrage", "Force Barrage"]}
    assert "spellbook" not in caster
    warnings = build_tools.validate_build(document)["warnings"]
    assert not [w for w in warnings if "records" in w]


def test_a_book_with_nothing_prepared_is_not_taken_for_a_preparation(conn):
    """A rank that fits its slots is a preparation; a longer one is a book."""
    book = [BOOK[0], {"spellLevel": 1, "list": ["Sleep", "Fear"]}]
    document = _import(conn, _build("Wizard", spellCasters=[_wizard(perDay=PER_DAY, spells=book, prepared=[])]))
    [entry] = document["spellcasting"]["entries"]
    assert entry["spells"] == {"1": ["sleep", "fear"]}
    assert "sigil" in entry["spellbook"]["0"]


@pytest.mark.parametrize("class_name, tag, special, slug", [
    ("Druid", "druid-order", "Storm Order", "storm-order"),
    ("Cleric", "cleric-doctrine", "Warpriest", "warpriest"),
])
def test_a_subclass_survives_export_and_import(conn, class_name, tag, special, slug):
    document = _import(conn, _build(class_name, specials=[special]))
    assert document["build"]["subclasses"] == {tag: slug}
    again = _import(conn, _export(conn, document))
    assert again["build"]["subclasses"] == {tag: slug}


def test_a_rank_listed_twice_keeps_both_lists(conn):
    caster = {
        "name": "Wizard", "magicTradition": "arcane", "spellcastingType": "prepared", "ability": "int",
        "spells": [{"spellLevel": 1, "list": ["Fear", "Sleep"]}, {"spellLevel": 1, "list": ["Grease"]}],
        "prepared": [{"spellLevel": 1, "list": ["Fear"]}, {"spellLevel": 1, "list": ["Grease"]}],
    }
    entry = character_import._spellcasting_from_export(conn, {"spellCasters": [caster]}, [], {})["entries"][0]
    assert entry["spells"] == {"1": ["fear", "grease"]}
    assert entry["spellbook"] == {"1": ["fear", "sleep", "grease"]}


def test_the_primary_apparition_survives_and_leads(conn):
    chosen = {"animist-apparition": ["witness-to-ancient-battles", "crafter-in-the-vault"],
              "animistic-practice": "medium"}
    document = _document("animist", 1, build={"subclasses": chosen})
    assert _import(conn, _export(conn, document))["build"]["subclasses"] == chosen


def test_a_subclass_the_export_does_not_name_is_reported(conn):
    report = _import(conn, _build("Druid"))["_import"]
    assert report["unrecorded_subclass_choices"] == ["druid-order"]


def _musket(name: str) -> dict:
    return {"name": name, "qty": 1, "prof": "martial", "pot": 1, "str": "striking", "runes": [],
            "increasedDice": False}


@pytest.mark.parametrize("rows", [
    ["Axe Musket", "Axe Musket - Melee"], ["Axe Musket - Melee"],
])
def test_a_combination_weapon_is_one_weapon(conn, rows):
    document = _import(conn, _build("Gunslinger", weapons=[_musket(name) for name in rows]))
    assert document["gear"]["carried"] == [
        {"item": "axe-musket", "runes": ["weapon-potency-1", "striking"]}]
    assert document["_import"]["unresolved"] == []


@pytest.mark.parametrize("display, note", [
    ("+1 Striking Longsword", None),
    ("", None),
    ("Mother's blade, for ghosts", "Mother's blade, for ghosts"),
])
def test_words_typed_over_an_items_label_become_its_note(conn, display, note):
    sword = {"name": "Longsword", "qty": 1, "display": display, "pot": 1, "str": "striking", "runes": []}
    [item] = _import(conn, _build("Fighter", weapons=[sword]))["gear"]["carried"]
    assert item.get("note") == note


def test_gear_and_spells_that_match_nothing_are_reported(conn):
    document = _import(conn, _build(
        "Wizard", equipment=[["Unheard-of Trinket", 1]],
        spellCasters=[_wizard(spells=[{"spellLevel": 1, "list": ["Unheard-of Hex", "Fear"]}])],
    ))
    assert [u.split(":")[0] for u in document["_import"]["unresolved"]] == ["gear", "spell"]


def test_a_skill_from_class_and_background_gives_another_pick(conn):
    """A cleric and an acolyte are both trained in Religion, so the player
    trained some other skill, which is no unexplained proficiency."""
    trained = ["religion", "medicine", "diplomacy", "society", "nature"]
    document = _import(conn, _build(
        "Cleric", background="Acolyte", specials=["Cloistered Cleric"],
        proficiencies={skill: 2 for skill in trained},
    ))
    assert "proficiencyOverrides" not in document
    [choice] = _choices(document, "skillTraining")
    assert sorted(choice["pick"]) == sorted(trained[1:])


def test_a_background_with_a_chosen_skill_resolves(conn):
    document = _import(conn, _build("Cleric", background="Scholar (Arcana)", proficiencies={"arcana": 2}))
    assert document["build"]["background"] == "scholar"
    assert document["_import"]["unresolved"] == []


@pytest.mark.parametrize("wrong", [{"level": 25}, {"class": "Unheard-of Class"}])
def test_a_document_that_cannot_be_replayed_says_so(conn, wrong):
    """Not an empty replay, which made an override of every proficiency."""
    document = _import(conn, _build("Cleric", **{"proficiencies": {"perception": 2, "medicine": 4}, **wrong}))
    assert "can't be replayed" in document["_import"]["replay_error"]
    assert "proficiencyOverrides" not in document
    assert "derivable" not in document["_import"]["note"]


def test_the_key_attribute_is_the_one_exported(conn):
    assert _import(conn, _build("Fighter", keyability="dex"))["build"]["keyAttribute"] == "dex"
    assert "keyAttribute" not in _import(conn, _build("Wizard", keyability="int"))["build"]


def test_innate_and_old_style_focus_casters(conn):
    """Pathbuilder types an innate caster "prepared" and flags it; its older
    exports list focus spells as a caster of tradition "focus"."""
    document = _import(conn, _build("Cleric", spellCasters=[
        _wizard(name="Otherworldly Magic", innate=True, perDay=[1] + [0] * 10,
                spells=[{"spellLevel": 0, "list": ["Light"]}], prepared=[]),
        {"name": "Focus Spells", "magicTradition": "focus", "focusPoints": 1,
         "spells": [{"spellLevel": 1, "list": ["Healer's Blessing"]}]},
    ]))
    [entry] = document["spellcasting"]["entries"]
    assert entry["type"] == "innate"
    assert document["spellcasting"]["focusSpells"] == ["healers-blessing"]
    assert document["spellcasting"]["focusPoints"] == 1
    assert _export(conn, document)["spellCasters"][0]["innate"] is True


def test_boosts_off_the_milestones_are_the_gradual_variant(conn):
    breakdown = {**ABILITIES["breakdown"], "mapLevelledBoosts": {"1": ["Wis", "Con", "Dex", "Int"], "2": ["Wis"]}}
    document = _import(conn, _build("Cleric", 2, abilities={**ABILITIES, "breakdown": breakdown}))
    assert document["build"]["variantRules"] == ["gradualAbilityBoosts"]


def test_a_feats_choice_is_its_parameter(conn):
    document = _import(conn, _build("Cleric", 2, feats=[["Assurance", "Medicine", "Skill Feat", 2]]))
    [feat] = _choices(document, "skillFeat")
    assert (feat["pick"], feat["parameter"], feat.get("note")) == ("assurance", "Medicine", None)


def test_lore_ranks_survive(conn):
    lores = [["Warfare", 4], ["Farming", 0]]
    document = _import(conn, _build("Cleric", 3, lores=lores))
    held = dict(map(tuple, character_replay.at_level(document, None, conn)["lores"]))
    assert held["Warfare"] == 4
    assert "Farming" not in held


def test_legacy_spells_and_items_become_their_replacements(conn):
    """Names from before the Remaster (#145), with a report of each."""
    cantrips = {"Mage Hand": "telekinetic-hand", "Produce Flame": "ignition", "Dancing Lights": "light",
                "Tanglefoot": "tangle-vine", "Chill Touch": "void-warp"}
    ranked = {"Magic Missile": "force-barrage", "Burning Hands": "breathe-fire", "Magic Weapon": "runic-weapon"}
    document = _import(conn, _build(
        "Wizard",
        spellCasters=[_wizard(spells=[
            {"spellLevel": 0, "list": [*cantrips, "Shield"]}, {"spellLevel": 1, "list": [*ranked]},
        ])],
        equipment=[["Bag of Holding (Type I)", 1], ["Goggles of Night (Greater)", 1, "Invested"]],
        weapons=[{"name": "Dagger", "prof": "simple", "pot": 1, "str": "", "runes": ["Disrupting"]}],
    ))
    [entry] = document["spellcasting"]["entries"]
    assert entry["spells"] == {"0": [*cantrips.values(), "shield"], "1": [*ranked.values()]}
    assert [(i["item"], i.get("runes")) for i in document["gear"]["carried"]] == [
        ("dagger", ["vitalizing", "weapon-potency-1"]), ("spacious-pouch-type-i", None),
        ("obsidian-goggles-greater", None),
    ]
    report = document["_import"]
    assert report["unresolved"] == []
    assert report["renamed"] == {
        **cantrips, **ranked, "Disrupting": "vitalizing", "Bag of Holding (Type I)": "spacious-pouch-type-i",
        "Goggles of Night (Greater)": "obsidian-goggles-greater",
    }


def test_what_has_no_field_is_kept_as_a_note(conn):
    document = _import(conn, _build(
        "Witch", notes="Hates boats.", dualClass="Fighter", rituals=["Elemental Sentinel", "Heartbond"],
        familiars=[{"type": "Familiar", "name": "Moss", "specific": None, "abilities": ["Speech", "Flier"]}],
        pets=[{"type": "Animal Companion", "name": "Bramble", "animal": "Badger", "mature": True, "incredible": False,
               "incredibleType": "", "equipment": []}, {"type": "Pet", "name": "Toad"}],
        formula=[{"type": "other", "known": ["Antidote (Lesser)", "Smoke Ball (Lesser)"]}],
    ))
    assert {note["heading"]: note["body"] for note in document["notes"]} == {
        "Imported notes": "Hates boats.",
        "Second class": "Fighter",
        "Familiar: Moss": "- Abilities: Speech, Flier",
        "Formulas": "- Type: other\n- Known: Antidote (Lesser), Smoke Ball (Lesser)",
        "Companion: Bramble": "- Type: Animal Companion\n- Animal: Badger\n- Mature: yes",
        "Companion: Toad": "- Type: Pet",
        "Rituals": "Elemental Sentinel, Heartbond",
    }
    assert document["_import"]["not_imported"] == [
        "dualClass: kept as a note, Second class", "familiars: kept as a note, Familiar: Moss",
        "formula: kept as a note, Formulas", "pets: kept as a note, Companion: Bramble, Companion: Toad",
        "rituals: kept as a note, Rituals",
    ]
    document.pop("_import")
    assert not [i for i in character.validate_document(document, conn)["issues"] if i["level"] == "error"]


def test_a_rank_the_plan_does_not_reach_is_of_the_exports_level(conn):
    """It applied from 1st level when an earlier one was replayed."""
    document = _import(conn, _build("Fighter", 9, proficiencies={"will": 6}))
    assert document["proficiencyOverrides"]["will"]["level"] == 9
    ranks = {level: character_replay.at_level(document, level, conn)["proficiencies"]["will"] for level in (1, 8, 9, 12)}
    assert ranks[9] == ranks[12] == 6 and ranks[1] < 6 and ranks[8] < 6


# --------------------------------------------------------------- spellbook


def _with_book(class_slug: str = "wizard", subclasses=None, **entry) -> dict:
    return _document(class_slug, 3, build={"subclasses": subclasses or {}}, spellcasting={"entries": [{
        "name": "Casting", "tradition": "arcane", "type": "prepared", "ability": "int",
        "spells": {"0": ["shield"], "1": ["force-barrage"], "2": ["force-barrage"]},
        "spellbook": {"0": ["shield", "daze"], "1": ["force-barrage", "sleep"], "2": ["mist"]}, **entry,
    }]})


def _book_issues(conn, document: dict) -> dict[str, str]:
    issues = character.validate_document(document, conn)["issues"]
    return {i["path"].removeprefix("/spellcasting/entries/0/"): i["code"] for i in issues
            if i["path"].startswith("/spellcasting")}


@pytest.mark.parametrize("entry, issues", [
    ({}, {}),  # heightening a spell in the book is fine
    ({"spells": {"1": ["fear"]}}, {"spells/1/0": "prepared_not_in_spellbook"}),
    ({"spells": {}, "spellbook": {"0": ["sleep"], "1": ["shield", "mist"]}},
     {"spellbook/0/0": "spellbook_rank", "spellbook/1/0": "spellbook_rank", "spellbook/1/1": "spellbook_rank"}),
    ({"spells": {}, "spellbook": {"1": ["sleep"], "2": ["sleep"]}}, {"spellbook/2/0": "spellbook_duplicate"}),
    ({"spells": {}, "spellbook": {"1": ["heal"]}}, {"spellbook/1/0": "spellbook_tradition"}),
    ({"spells": {}, "spellbook": {"1": ["unheard-of"]}}, {"spellbook/1/0": "unknown_slug"}),
    ({"type": "innate"}, {"spellbook": "spellbook_unused"}),
    # Esoteric Polymath: a repertoire isn't limited to the book.
    ({"type": "spontaneous", "spells": {"1": ["fear"]}}, {}),
])
def test_a_spellbook_is_checked(conn, entry, issues):
    assert _book_issues(conn, _with_book(**entry)) == issues


def test_a_familiar_can_know_a_spell_of_another_list_that_the_patron_gives(conn):
    """Whisper of Wings teaches it Gentle Landing, which isn't a divine spell."""
    entry = {"tradition": "divine", "spells": {}, "spellbook": {"1": ["gentle-landing"]}}
    assert _book_issues(conn, _with_book("witch", **entry)) == {"spellbook/1/0": "spellbook_tradition"}
    patron = {"witch-patron": "whisper-of-wings"}
    assert _book_issues(conn, _with_book("witch", patron, **entry)) == {}


def test_a_spellbook_survives_export_and_import(conn):
    document = _with_book()
    exported = character_import.to_pathbuilder(document, None, conn)
    [caster] = exported["build"]["spellCasters"]
    assert [block["list"] for block in caster["spells"]] == [["Shield", "Daze"], ["Force Barrage", "Sleep"], ["Mist"]]
    assert "warnings" not in exported
    [before], [after] = (d["spellcasting"]["entries"] for d in (document, _import(conn, exported["build"])))
    assert (after["spells"], after["spellbook"]) == (before["spells"], before["spellbook"])
    bards = character_import.to_pathbuilder(_with_book(type="spontaneous"), None, conn)
    assert "Casting is left out" in bards["warnings"][0]


def test_a_spell_learned_in_the_plan_can_be_in_the_book(conn):
    document = _with_book()
    document["plan"] = [{"level": 1, "choices": [{"slot": "spell", "pick": ["sleep", "fear"]}]}]
    issues = [i for i in character.validate_document(document, conn)["issues"] if i["code"] == "spell_not_in_entry"]
    assert len(issues) == 1 and "'fear'" in issues[0]["message"]


@pytest.mark.parametrize("class_slug, label", [("wizard", "Spellbook"), ("witch", "Known to the familiar")])
def test_the_sheet_prints_the_book(conn, tmp_path, class_slug, label):
    page = tmp_path / "sheet.html"
    sheet.render_character_sheet(_with_book(class_slug), str(page))
    [book] = re.findall(r'<div class="spellbook">(.*?)</div></div>', page.read_text(), re.DOTALL)
    text = re.sub(r"<[^>]+>", "|", book)
    assert label in text
    assert "|Cantrips| Daze, Shield|" in text and "|Rank 1| Force Barrage, Sleep|" in text


# ------------------------------------------------------------------ export

PRIVATE = {"ledger", "skillItemBonuses", "variantRules", "explorationActivity", "quickReference", "portrait"}
PRIVATE_ITEM = {"runesFrom", "ownRunes", "ownPotency", "container", "priceOverride"}


@pytest.fixture
def armed() -> dict:
    return _document(
        "fighter", 14,
        [{"level": 1, "choices": [
            {"slot": "skillTraining", "pick": ["athletics", "medicine", "stealth"]},
            {"slot": "generalFeat", "pick": "toughness", "note": "Survive the first round."}]},
         {"level": 2, "choices": [{"slot": "skillFeat", "pick": "assurance", "parameter": "medicine",
                                   "note": "Treat Wounds without rolling."}]},
         {"level": 3, "choices": [{"slot": "skillIncrease", "pick": "athletics"}]}],
        gear={"carried": [
            {"item": "longsword", "runes": ["weapon-potency-2", "striking-greater", "flaming"], "held": True},
            {"item": "full-plate", "runes": ["armor-potency-2", "resilient-greater"], "worn": True}]},
    )


def test_an_export_has_no_keys_of_this_project(conn, armed):
    for build in (_export(conn, armed), build_tools.to_pathbuilder_export(armed)["build"]):
        assert not PRIVATE & build.keys()
        assert not [key for key in build if key.startswith("_")]
        for item in build["weapons"] + build["armor"]:
            assert not PRIVATE_ITEM & item.keys()
        json.dumps(build)


def test_runes_are_spelled_as_pathbuilder_does(conn, armed):
    build = _export(conn, armed)
    [weapon], [armor] = build["weapons"], build["armor"]
    assert (weapon["pot"], weapon["str"], weapon["increasedDice"]) == (2, "greaterStriking", False)
    assert weapon["runes"] == ["Flaming"]
    assert (armor["pot"], armor["res"]) == (2, "greaterResilient")


def test_exported_runes_read_the_same_everywhere(conn, armed):
    build = _export(conn, armed)
    again = _import(conn, build)
    carried = [{i["item"]: sorted(i["runes"]) for i in d["gear"]["carried"]} for d in (armed, again)]
    assert carried[0] == carried[1]
    derived, native = (build_tools.calculate_derived_stats(c) for c in (build, armed))
    assert derived["saves"] == native["saves"] and derived["ac"] == native["ac"]


@pytest.mark.parametrize("weapon, runes", [
    # A larger die, from a feature or a Large weapon, and no rune (#145).
    ({"str": "", "increasedDice": True, "die": "d8"}, None),
    ({"str": "striking", "increasedDice": True}, ["striking"]),
    # A record from before `str` was known has only this for the rune.
    ({"increasedDice": True}, ["striking"]),
])
def test_a_larger_die_is_not_a_striking_rune(conn, weapon, runes):
    build = _build("Fighter", weapons=[
        {"name": "Longsword", "qty": 1, "prof": "martial", "die": "d8", "pot": 0, "runes": [], **weapon}
    ])
    [item] = _import(conn, build)["gear"]["carried"]
    assert item.get("runes") == runes
    attack, _fist = build_tools.calculate_derived_stats(build)["strikes"]["attacks"]
    assert attack["damage"].startswith("2d8" if runes else "1d8"), attack


def test_a_tiny_character_has_the_size_pathbuilder_gives_one(conn):
    sizes = {
        ancestry: (build["size"], build["sizeName"]) for ancestry in ("sprite", "goblin", "human", "minotaur")
        for build in [_export(conn, _document("fighter", 1, build={"ancestry": ancestry, "heritage": None}))]
    }
    assert sizes == {
        "sprite": (0, "Tiny"), "goblin": (1, "Small"), "human": (2, "Medium"), "minotaur": (3, "Large"),
    }


def test_runes_that_doubling_rings_copy_are_paid_for_once(conn, tmp_path):
    """An export has no place for the relation, so it has the item's own runes."""
    copied = ["weapon-potency-1", "striking"]
    document = _document("fighter", 5, gear={"carried": [
        {"item": "dagger", "runes": copied},
        {"item": "hatchet", "runes": [*copied, "fearsome"], "runesFrom": "dagger", "ownRunes": ["fearsome"]},
    ]})

    def price(character: dict, name: str) -> str:
        page = tmp_path / "sheet.html"
        sheet.render_character_sheet(character, str(page))
        text = re.sub(r"<[^>]+>", "|", page.read_text().split('data-sec="inventory"')[1])
        return re.search(rf"\|{name}\|.*?\|([\d,]+ [gs]p[^|]*)\|", text, re.DOTALL)[1]

    exported = character_import.to_pathbuilder(document, None, conn)
    dagger, hatchet = exported["build"]["weapons"]
    assert (dagger["pot"], dagger["str"], hatchet["pot"], hatchet["str"], hatchet["runes"]) == (
        1, "striking", 0, "", ["Fearsome"]
    )
    for name in ("Dagger", "Hatchet"):
        assert price(document, name) == price(exported["build"], name)
    assert build_tools.to_pathbuilder_export(document) == exported
    [warning] = exported["warnings"]
    assert "Hatchet (Weapon Potency (+1), Striking, from Dagger)" in warning


def test_a_feat_row_has_the_choice_and_never_the_note(conn, armed):
    feats = {row[0]: row for row in _export(conn, armed)["feats"]}
    assert feats["Toughness"][1] is None
    assert feats["Assurance"][1] == "Medicine"
    assert not [row for row in feats.values() if row[2] in ("Skill Increase", "Skill Training")]


def _caster(name: str, kind: str, **fields) -> dict:
    return {"name": name, "tradition": "arcane", "type": kind, "ability": "int", **fields}


def test_a_wizards_slots_include_the_curriculum(conn):
    """"One extra curriculum cantrip and one extra curriculum spell of each
    rank" (Wizard Spellcasting), which unified magical theory does without."""
    spells = {"0": ["light"], "1": ["fear", "sleep"]}

    def slots(school: str) -> list[int]:
        [caster] = _export(conn, _document(
            "wizard", 3, build={"subclasses": {"wizard-arcane-school": school}},
            spellcasting={"entries": [_caster("Wizard", "prepared", spells=spells)]},
        ))["spellCasters"]
        assert caster["prepared"] == [
            {"spellLevel": 0, "list": ["Light"]}, {"spellLevel": 1, "list": ["Fear", "Sleep"]}]
        return caster["perDay"]

    assert slots("school-of-unified-magical-theory") == [5, 3, 2] + [0] * 8
    assert slots("school-of-battle-magic") == [6, 4, 3] + [0] * 8


def test_the_class_slots_go_to_the_entry_named_after_the_class(conn):
    """A feat's cantrip can be listed first, as a prepared caster of its own."""
    casters = _export(conn, _document("wizard", 3, spellcasting={"entries": [
        _caster("Arcane Sense", "prepared", spells={"0": ["light"]}), _caster("Wizard", "prepared"),
    ]}))["spellCasters"]
    assert [c["perDay"][:3] for c in casters] == [[1, 0, 0], [5, 3, 2]]


def test_innate_spells_have_a_slot_each(conn):
    [caster] = _export(conn, _document("fighter", 1, spellcasting={"entries": [
        _caster("Otherworldly Magic", "innate", spells={"0": ["light"]})]}))["spellCasters"]
    assert caster["perDay"] == [1] + [0] * 10


def test_a_pathbuilder_build_passes_through_the_older_tool(conn):
    build = _build("Fighter", weapons=[_musket("Axe Musket")], feats=[["Fleet", None, "General Feat", 3]])
    assert build_tools.to_pathbuilder_export({**build, "ledger": [], "_import": {}})["build"] == build


def test_an_export_imports_to_the_document_it_came_from(conn, armed):
    first = _import(conn, _export(conn, armed))
    second = _import(conn, _export(conn, first))
    first.pop("_import"), second.pop("_import")
    assert second == first
    assert not [i for i in character.validate_document(first, conn)["issues"] if i["level"] == "error"]
