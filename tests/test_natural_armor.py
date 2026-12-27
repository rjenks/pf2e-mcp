"""Armor and AC bonuses that a character's own body gives (#138).

The audits read the text of every heritage, feat and feature: one that makes
armor of the body, or gives an item bonus to AC, has to be counted or be listed
here with the reason it isn't.
"""

from __future__ import annotations

import html
import json
import re

import pytest

from pf2e_mcp.server import build_tools, character, character_import, character_replay, sheet, worn_armor

#: heritage or feat -> its armor item
NATURAL = {
    "titan-nagaji": "titan-nagaji-scales",
    "hardshell-surki": "hardshell-surki-carapace",
    "bakuwa-lizardfolk": "bakuwa-lizardfolk-bony-plates",
    "rite-of-reinforcement": "rite-of-reinforcement-exoskeleton",
    "coral-athamaru": "coral-athamaru-plates",
    "tough-skin": "tough-skin",
    "reinforced-chassis": "reinforced-chassis",
}
#: Feats with an item bonus while unarmored.
SCALES = {"scaly-hide", "scales-of-steel", "scales-of-the-dragon", "wormskin"}
NOT_ALWAYS = {
    "hardwood-armor": "an impulse", "metal-carapace": "an impulse", "armor-in-earth": "an impulse",
    "mountain-stance": "a stance", "animal-skin": "while raging, and reported as that",
    "shield-the-faithful": "for a minute", "battleforger": "a rune put on armor for a day",
    "eidolon": "the eidolon's own AC", "guardian-mastery": "about Reflex saves",
    "disperse-into-petals": "takes the bonus away",
    "heavy-construction": "changes armor that is worn", "breakthrough-innovation": "changes armor that is worn",
}
ANCESTRY = {
    "titan-nagaji": "nagaji", "hardshell-surki": "surki", "bakuwa-lizardfolk": "lizardfolk",
    "rite-of-reinforcement": "conrasu", "coral-athamaru": "athamaru",
}


def _document(source: str | None = None, *carried: dict, level: int = 1, cls: str = "fighter", **boosts) -> dict:
    heritage = source if source in ANCESTRY else None
    choices = [{"slot": "ancestryFeat", "pick": source}] if source and not heritage else []
    return {
        "schemaVersion": 1,
        "identity": {"name": "Thick Skinned", "currentLevel": level},
        "build": {
            "ancestry": ANCESTRY.get(source or "", "human"), "background": "acolyte", "class": cls,
            "heritage": heritage,
        },
        "plan": [{"level": 1, "choices": choices, **boosts}],
        "gear": {"carried": list(carried)},
    }


def _stats(*args, **more) -> dict:
    return build_tools.calculate_derived_stats(_document(*args, **more))


def _strong(count: int) -> dict:
    """Strength +`count`, as an export has it."""
    return {"str": 10 + 2 * count, "dex": 18, "con": 10, "int": 10, "wis": 10, "cha": 10}


# ------------------------------------------------------------------ armor

@pytest.mark.parametrize("source", NATURAL)
def test_a_body_that_is_armor_is_in_the_ac(conn, source):
    stats = _stats(source)
    assert stats["ac"] == _stats()["ac"] + (3 if source == "reinforced-chassis" else 4)
    assert stats["armor"]["granted_by"].lower().replace(" ", "-") == source
    assert stats["armor"]["dex_cap"] == 1
    assert NATURAL[source] in stats["armor"]["runes_note"]
    assert stats["armor"]["conflicts"] == []


def test_a_reinforced_chassis_grows(conn):
    """"If you are at least 5th level, the item bonus increases to +4 and at 10th level it increases to +5"."""
    for level, bonus in ((4, 3), (5, 4), (9, 4), (10, 5)):
        assert _stats("reinforced-chassis", level=level)["armor"]["item_bonus"] == bonus
        assert _stats("reinforced-chassis", level=level)["ac"] == _stats(level=level)["ac"] + bonus


def test_dexterity_is_capped_and_the_rank_is_for_medium_armor(conn):
    wizard = _stats("titan-nagaji", cls="wizard")
    assert (wizard["armor_rank"], wizard["ac"]) == (0, 14)
    export = character_replay.at_level(_document("titan-nagaji", level=5), 5, conn)
    assert build_tools.calculate_derived_stats({**export, "abilities": _strong(0)})["ac"] == 10 + 1 + 7 + 4


def test_it_slows_the_character_less_with_the_strength_for_it(conn):
    export = character_replay.at_level(_document("titan-nagaji"), 1, conn)
    export["attributes"].pop("speed")
    for strength, speed in ((2, 20), (3, 25)):
        stats = build_tools.calculate_derived_stats({**export, "abilities": _strong(strength)})
        assert stats["speeds"]["land"]["total"] == speed
    assert _stats("reinforced-chassis")["speeds"]["land"]["total"] == 25


@pytest.mark.parametrize("worn", [True, False])
def test_recording_it_counts_it_once_with_its_runes(conn, worn):
    item = {"item": "titan-nagaji-scales", "worn": worn}
    plain, listed = _stats("titan-nagaji"), _stats("titan-nagaji", item)
    assert (listed["ac"], listed["speeds"]) == (plain["ac"], plain["speeds"])
    assert "runes_note" not in listed["armor"]
    assert listed["bulk"] == plain["bulk"]
    etched = _stats("titan-nagaji", {**item, "runes": ["armor-potency-1", "resilient", "shadow"]})
    assert etched["ac"] == plain["ac"] + 1
    assert etched["saves"] == {save: n + 1 for save, n in plain["saves"].items()}
    assert etched["skills"]["stealth"] == plain["skills"]["stealth"] + 1


def test_other_armor_is_left_out_and_reported(conn):
    plate = {"item": "full-plate", "worn": True, "runes": ["armor-potency-1", "resilient"]}
    document = _document("titan-nagaji", plate)
    stats, alone = build_tools.calculate_derived_stats(document), _stats("titan-nagaji")
    for key in ("ac", "saves", "speeds", "armor_rank"):
        assert stats[key] == alone[key], key
    [conflict] = stats["armor"]["conflicts"]
    assert "Full Plate" in conflict and "titan-nagaji-scales" in conflict
    assert conflict in build_tools.validate_build(document)["warnings"]
    # Carrying it is allowed.
    assert _stats("titan-nagaji", {**plate, "worn": False})["armor"]["conflicts"] == []


def test_clothing_over_it_is_reported_only_for_its_runes(conn):
    clothing = {"item": "explorers-clothing", "worn": True}
    assert _stats("titan-nagaji", clothing)["armor"]["conflicts"] == []
    etched = _stats("titan-nagaji", {**clothing, "runes": ["armor-potency-1", "resilient"]})
    assert (etched["ac"], etched["saves"]) == (_stats("titan-nagaji")["ac"], _stats("titan-nagaji")["saves"])
    assert "Explorer's Clothing" in etched["armor"]["conflicts"][0]


def test_only_the_etched_item_is_in_an_export(conn):
    """Pathbuilder has the heritage, so a row for its armor is only for runes."""
    assert character_import.to_pathbuilder(_document("titan-nagaji"), 1, conn)["build"]["armor"] == []
    item = {"item": "titan-nagaji-scales", "worn": True, "runes": ["armor-potency-1"]}
    for carried in ([], [item]):
        document = _document("titan-nagaji", *carried)
        export = character_import.to_pathbuilder(document, 1, conn)
        assert build_tools.calculate_derived_stats(export["build"])["ac"] == _stats("titan-nagaji", *carried)["ac"]
        assert export["build"]["attributes"]["speedBonus"] == -5
        back = character_import.from_pathbuilder(export, conn)
        back = back.get("document", back)
        assert (back.get("gear") or {}).get("carried", []) == carried


def test_a_database_without_the_added_item_has_the_armor_too(conn, monkeypatch):
    monkeypatch.setattr(worn_armor, "WITHOUT_GRANT", {"coral-athamaru": "not-there"})
    item = worn_armor._supplement()["coral-athamaru-plates"]
    monkeypatch.setattr(worn_armor, "_supplement", lambda: {"not-there": item})
    assert _stats("coral-athamaru")["ac"] == _stats()["ac"] + 4


def test_the_added_item_can_be_recorded(conn):
    if not conn.execute("SELECT 1 FROM entries WHERE slug = 'coral-athamaru-plates'").fetchone():
        pytest.skip("built before the item was added")
    item = {"item": "coral-athamaru-plates", "worn": True, "runes": ["armor-potency-1"]}
    assert _stats("coral-athamaru", item)["ac"] == _stats("coral-athamaru")["ac"] + 1
    assert "coral-athamaru-plates" not in json.dumps(character.validate_document(_document("coral-athamaru", item), conn))


# ----------------------------------------------------------------- scales

@pytest.mark.parametrize("feat, first, fifth", [
    ("scaly-hide", 1, 2), ("scales-of-steel", 1, 2), ("scales-of-the-dragon", 2, 2), ("wormskin", 2, 2),
])
def test_scales_count_while_unarmored(conn, feat, first, fifth):
    if not conn.execute("SELECT 1 FROM entries WHERE pack = 'feats' AND slug = ?", (feat,)).fetchone():
        pytest.skip(f"no {feat} in this release")
    clothing = {"item": "explorers-clothing", "worn": True}
    for level, bonus in ((1, first), (5, fifth)):
        plain = _stats(level=level)["ac"]
        assert _stats(feat, level=level)["ac"] == plain + bonus
        assert _stats(feat, clothing, level=level)["ac"] == plain + bonus
        # "cumulative with armor potency runes on your explorer's clothing"
        assert _stats(feat, {**clothing, "runes": ["armor-potency-1"]}, level=level)["ac"] == plain + bonus + 1
    leather = {"item": "leather-armor", "worn": True}
    armored = _stats(feat, leather)
    assert armored["ac"] == _stats(None, leather)["ac"]
    assert armored["armor"]["dex_cap"] == 4
    assert not [n for n in armored["statistic_bonuses"]["not_counted"] if "AC" in n]


def test_scales_add_to_bands_of_force_where_the_text_says_so(conn):
    bands = {"item": "bands-of-force", "invested": True}
    assert _stats("scaly-hide", bands)["ac"] == _stats()["ac"] + 2
    assert _stats("wormskin", bands)["ac"] == _stats()["ac"] + 2  # the higher of +2 and +1


def test_two_kinds_of_scales_do_not_add_up(conn):
    state = character_replay.at_level(_document("scaly-hide"), 1, conn)
    state["feats"].append(["Scales of the Dragon", None, "Class Feat", 1])
    assert build_tools.calculate_derived_stats(state)["ac"] == _stats()["ac"] + 2


def test_scales_cap_dexterity(conn):
    state = character_replay.at_level(_document("scaly-hide"), 1, conn)
    assert build_tools.calculate_derived_stats({**state, "abilities": _strong(0)})["ac"] == 10 + 3 + 3 + 1


# ------------------------------------------------------------------ sheet

def _sheet(tmp_path, document: dict) -> str:
    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(document, str(out))
    page = out.read_text(encoding="utf-8").split("</style>")[-1].split("<script")[0]
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))


def test_the_sheet_prints_it_as_the_armor_worn(conn, tmp_path):
    etched = {"item": "titan-nagaji-scales", "runes": ["armor-potency-1"]}
    page = _sheet(tmp_path, _document("titan-nagaji", etched))
    assert re.search(r"Titan Nagaji Scales · Trained \( ?\+3 ?\) · \+1 potency", page)
    assert re.search(r"Item \+4 Dex cap \+1 Check -2 Speed -5", page)
    assert "Titan Nagaji Scales, which Titan Nagaji gives" in page
    assert re.search(r"18 AC \+\d Perception 20 ft Speed", page)  # the tent card
    page = _sheet(tmp_path, _document("titan-nagaji", {"item": "full-plate", "worn": True}))
    assert "Full Plate is marked worn, but Titan Nagaji" in page


def test_the_sheet_prints_scales_without_armor(conn, tmp_path):
    page = _sheet(tmp_path, _document("scaly-hide"))
    assert re.search(r"Item \+1 Dex cap \+3 Check 0 Speed 0", page)
    assert re.search(r"Unarmored · Scaly Hide · Trained", page)


# ----------------------------------------------------------------- audits

_PACKS = ("heritages", "feats", "class-features", "ancestry-features", "ancestries", "backgrounds", "classes")
_OWN_ARMOR = re.compile(
    r"never wear other armor|\b(?:light|medium|heavy) armor in the|\bis (?:light|medium|heavy) armor\b|"
    r"item bonus to (?:your )?AC|AC Bonus \+\d", re.I,
)


def _texts(conn):
    for row in conn.execute(
        f"SELECT slug, name, pack, raw_json FROM entries WHERE pack IN ({','.join('?' for _ in _PACKS)})", _PACKS
    ):
        markup = ((json.loads(row["raw_json"])["system"].get("description") or {}).get("value")) or ""
        text = re.sub(r"<[^>]+>", " ", re.sub(r"@UUID\[[^\]]*\]\{([^}]*)\}", r"\1", markup))
        yield row, " ".join(text.replace("–", "-").split())


def test_every_entry_that_gives_armor_or_an_item_bonus_to_ac_is_known(conn):
    found = {row["slug"] for row, text in _texts(conn) if _OWN_ARMOR.search(text)}
    assert found - NATURAL.keys() - SCALES - NOT_ALWAYS.keys() == set()
    assert NATURAL.keys() <= found


def test_every_armor_that_an_entry_grants_is_known(conn):
    marks = ",".join("?" for _ in _PACKS)
    granted = {
        (row["giver"], row["slug"]) for row in conn.execute(
            "SELECT g.slug AS giver, e.slug FROM item_grants ig JOIN entries e ON e.id = ig.granted_id "
            f"JOIN entries g ON g.id = ig.granter_id WHERE e.type = 'armor' AND g.pack IN ({marks})", _PACKS,
        )
    }
    assert granted == {pair for pair in NATURAL.items() if pair[0] not in worn_armor.WITHOUT_GRANT}


def test_each_one_has_the_statistics_in_its_text(conn):
    """Of the giver, at 1st level: the item's own text isn't what counts."""
    def number(pattern: str, text: str) -> int:
        match = re.search(pattern, text)
        return int(match[1]) if match else 0

    seen = set()
    for row, text in _texts(conn):
        if row["slug"] not in NATURAL:
            continue
        named = {"heritage": row["name"]} if row["pack"] == "heritages" else {"feats": [[row["name"], None, "", 1]]}
        worn = worn_armor.find(conn, {"level": 1, **named})
        system = worn.system
        assert worn.slug == NATURAL[row["slug"]]
        assert "never wear other armor or remove" in text and re.search(r"can etch armor runes onto", text), row["slug"]
        assert re.search(rf"{system['category']} armor in the {system['group']}", text), row["slug"]
        assert system["acBonus"] == number(r"(\+\d) item bonus to AC", text), row["slug"]
        assert system["dexCap"] == number(r"(?:Dex|Dexterity) cap of (\+\d)", text), row["slug"]
        assert (system.get("checkPenalty") or 0) == number(r"check penalty of (-\d)", text), row["slug"]
        assert (system.get("speedPenalty") or 0) == number(r"[Ss]peed penalty of (-\d)", text), row["slug"]
        assert (system.get("strength") or 0) == number(r"Strength value of (\+\d)", text), row["slug"]
        assert ("aquadynamic" in system["traits"]["value"]) == ("aquadynamic" in text), row["slug"]
        assert not (system.get("bulk") or {}).get("value") and not (system.get("price") or {}).get("value")
        seen.add(row["slug"])
    assert seen == NATURAL.keys()
