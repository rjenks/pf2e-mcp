"""Proficiency without Level and Stamina change calculated statistics (#17).

Proficiency without Level (GM Core pg. 85): the proficiency bonus is +2, +4,
+6 or +8 by rank, and -2 untrained. Stamina (Gamemastery Guide pg. 200): class
Hit Points are split in half, Constitution goes to Stamina Points, and Resolve
Points equal the key attribute modifier. Both are off unless asked for.
"""

from __future__ import annotations

import copy
import re

import pytest

from pf2e_mcp.server import build_tools, character as ch, pf2e_math as m, sheet

BOTH = ["proficiency-without-level", "stamina"]


def _magus() -> dict:
    """Level 5; Str +4, Dex +2, Con +1, Int +3, Wis +0, Cha -1."""
    return {
        "name": "Test", "class": "Magus", "ancestry": "Human", "level": 5, "keyability": "str",
        "abilities": {"str": 18, "dex": 14, "con": 12, "int": 16, "wis": 10, "cha": 8},
        "attributes": {"ancestryhp": 8, "classhp": 8, "bonushp": 3, "bonushpPerLevel": 1},
        "feats": [["Assurance (Athletics)", None, "Skill Feat", 2]],
        "proficiencies": {
            "classDC": 2, "fighter": 2, "unarmored": 2, "simple": 4, "medium": 2, "castingArcane": 2,
            "fortitude": 4, "reflex": 2, "will": 4, "perception": 2, "athletics": 4,
        },
        "lores": [["Undead", 2]],
        "weapons": [
            {"name": "Dagger", "prof": "simple", "die": "d4", "pot": 1, "damageType": "P"},
            {"name": "Sickle", "prof": "advanced", "die": "d4", "damageType": "S"},  # untrained
        ],
        "armor": [{"name": "Breastplate", "worn": True, "prof": "medium", "pot": 1, "res": "resilient"}],
        "spellCasters": [{
            "name": "Magus", "magicTradition": "arcane", "spellcastingType": "prepared", "ability": "int",
            "proficiency": 2, "innate": False, "spells": [{"spellLevel": 0, "list": ["Shield"]}],
        }],
    }


@pytest.fixture
def fighter() -> dict:
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": 3},
        "build": {
            "ancestry": "dwarf", "heritage": "death-warden-dwarf", "background": "field-medic",
            "class": "fighter", "keyAttribute": "str",
        },
        "plan": [{"level": 1, "attributeBoosts": {"class": ["str"], "free": ["str", "con", "dex", "wis"]}}],
    }


def _sheet(character, tmp_path, **kwargs) -> str:
    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(character, str(out), **kwargs)
    return out.read_text(encoding="utf-8")


def _core(html: str) -> str:
    return html.split('data-sec="core">')[1].split('<section class="page"')[0]


@pytest.mark.parametrize("rank, with_level, without", [(0, 0, -2), (2, 9, 2), (4, 11, 4), (6, 13, 6), (8, 15, 8)])
def test_proficiency_bonus_by_rank(rank, with_level, without):
    assert m.proficiency_bonus(rank, 7) == with_level
    assert m.proficiency_bonus(rank, None) == without


def test_level_leaves_every_proficiency_statistic(conn):
    normal = build_tools.calculate_derived_stats(_magus())
    flat = build_tools.calculate_derived_stats(_magus(), ["proficiency-without-level"])

    assert flat["ac"] == normal["ac"] - 5
    assert flat["saves"] == {k: v - 5 for k, v in normal["saves"].items()}
    assert flat["perception"] == normal["perception"] - 5
    assert flat["class_dc"] == normal["class_dc"] - 5 == 16
    assert flat["spellcasting"] == {"arcane": {"ability": "int", "dc": 15, "attack": 5}}
    assert flat["skills"]["athletics"] == normal["skills"]["athletics"] - 5 == 8
    assert flat["skills"]["stealth"] == normal["skills"]["stealth"] - 2 == 0, "untrained is -2"
    assert flat["hp"] == normal["hp"], "Hit Points go by level, not proficiency"
    assert flat["variant_rules"] == {"applied": ["proficiency-without-level"], "not_applied": []}


def test_stamina_splits_class_hit_points(conn):
    normal = build_tools.calculate_derived_stats(_magus())
    split = build_tools.calculate_derived_stats(_magus(), ["stamina"])
    # Ancestry 8, class 4 a level, and the recorded bonus HP: 3, plus 1 a level.
    assert split["hp"] == 8 + 5 * 4 + 3 + 5
    assert split["stamina"] == {"stamina_points": 5 * (4 + 1), "resolve_points": 4}
    assert split["hp"] + split["stamina"]["stamina_points"] == normal["hp"]
    changed = {"hp", "stamina", "variant_rules"}
    assert {k: v for k, v in split.items() if k not in changed} == {
        k: v for k, v in normal.items() if k != "hp"
    }


def test_every_class_has_hit_points_the_stamina_table_covers(conn):
    rows = conn.execute("SELECT class_slug, hp FROM class_progression").fetchall()
    assert [r["class_slug"] for r in rows if r["hp"] not in (6, 8, 10, 12)] == []


def test_no_variant_means_no_change(conn, tmp_path, fighter):
    for character in (_magus(), fighter):
        derived = build_tools.calculate_derived_stats(character)
        assert not {"stamina", "variant_rules"} & derived.keys()
        assert build_tools.calculate_derived_stats(character, []) == derived
        assert "variantRules" not in ch.as_legacy(character)
        assert "variant rules" not in _sheet(character, tmp_path).lower()


def test_a_document_and_the_parameter_give_the_same_numbers(conn, fighter):
    passed = build_tools.calculate_derived_stats(fighter, BOTH)
    recorded = copy.deepcopy(fighter)
    recorded["build"]["variantRules"] = ["proficiencyWithoutLevel", "stamina"]
    assert not ch.check_structure(recorded)
    assert build_tools.calculate_derived_stats(recorded) == passed
    assert passed["variant_rules"]["applied"] == BOTH
    # The replayed form, which build_character_at_level hands back, keeps them.
    assert build_tools.calculate_derived_stats(ch.as_legacy(recorded)) == passed


def test_the_sheet_prints_the_same_numbers_and_names_the_variants(conn, tmp_path):
    derived = build_tools.calculate_derived_stats(_magus(), BOTH)
    html = _sheet(_magus(), tmp_path, variant_rules=BOTH)
    core = _core(html)

    assert "Proficiency without Level, Stamina" in core
    assert f'<div class="n">{derived["ac"]}</div><div class="k">AC</div>' in core
    assert "Trained (+2)" in core, "the armor caption's proficiency bonus"
    boxes = dict((k, v) for v, k in re.findall(r'<div class="v">(\d+)</div>\s*<div class="k">(\w+)</div>', core))
    assert boxes == {"Full": str(derived["hp"]), "Stamina": "25"}
    dcs = re.findall(r'<span class="nm">(\w+ DC)</span>.*?<span class="tot">(\d+)</span>', core)
    assert dcs == [("Magus DC", "16"), ("Fighter DC", "16")]
    totals = re.findall(r'<td class="t[^"]*">([+-]?\d+)</td>', core)
    skills = [derived["skills"][s] for s in sorted(derived["skills"])]
    assert totals == [
        *(f"{v:+d}" for v in skills[:3]), "14",  # Assurance (Athletics): 10 + 4
        *(f"{v:+d}" for v in skills[3:]), "+5",  # Undead Lore: Int +3, trained +2
    ]
    # Dagger: Str +4, expert +4, potency +1; thrown on Dex +2. Sickle and fist: Str +4, untrained -2.
    assert re.findall(r'<td class="r bn">([+-]\d+)</td>', core) == ["+9", "+7", "+2", "+2"]

    band = html.split('class="castband"')[1]
    assert re.findall(r'<span class="v">([+\d]+)</span>', band)[:2] == ["+5", "15"]
    assert "INT +3 &middot; trained +2" in band


def test_an_unsupported_variant_is_reported_not_applied(conn, tmp_path, fighter):
    plain = build_tools.calculate_derived_stats(fighter)
    fighter["build"]["variantRules"] = ["automaticBonusProgression"]
    derived = build_tools.calculate_derived_stats(fighter)
    assert derived.pop("variant_rules") == {"applied": [], "not_applied": ["automatic-bonus-progression"]}
    assert derived == plain
    assert re.search(r"Automatic Bonus Progression</strong>[^<]*<strong>not applied", _sheet(fighter, tmp_path))
    notes = build_tools.get_level_up_choices(fighter, 2)["variant_rule_notes"]
    assert any("Automatic Bonus Progression is not applied" in n for n in notes)


def test_the_build_tools_read_the_variants_a_document_records(conn, fighter):
    assert not build_tools.get_level_up_choices(fighter, 2)["unlocks"]["archetype_feat"]
    fighter["build"]["variantRules"] = ["freeArchetype", "gradualAbilityBoosts"]
    unlocks = build_tools.get_level_up_choices(fighter, 2)["unlocks"]
    assert unlocks["archetype_feat"] and unlocks["ability_boosts"]
    assert any("Free Archetype variant active" in w for w in build_tools.validate_build(fighter)["warnings"])
    assert build_tools.list_ability_boost_options(fighter, "free")["level"] == 2
