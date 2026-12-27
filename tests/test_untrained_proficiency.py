"""Feats that give a proficiency bonus in untrained skills (#136): Untrained
Improvisation, whether taken or given by Clever Improviser, and Eclectic Skill.

"Your proficiency bonus to untrained skill checks is equal to your level -2.
This improves to your level -1 at 5th level and your full level at 7th level.
This doesn't allow you to use the skill's trained actions." (Player Core pg. 264)
"""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import build_tools, sheet, statistic_bonuses

IMPROVISATION = "Untrained Improvisation"


def _character(*feats: str, level: int = 7, **more) -> dict:
    return {
        "name": "Untrained", "class": "Fighter", "ancestry": "Human", "level": level,
        "abilities": {"str": 18, "dex": 14, "con": 12, "int": 10, "wis": 10, "cha": 8},
        "proficiencies": {"athletics": 2}, "attributes": {"ancestryhp": 8, "classhp": 10},
        "feats": [[feat, None, "General Feat", 1] for feat in feats],
        "lores": [["Sailing", 0], ["Warfare", 2]], "armor": [], "weapons": [], "equipment": [], **more,
    }


def _stats(*feats: str, **more) -> dict:
    return build_tools.calculate_derived_stats(_character(*feats, **more))


@pytest.mark.parametrize("level, bonus", [(3, 1), (4, 2), (5, 4), (6, 5), (7, 7), (20, 20)])
def test_untrained_improvisation_by_level(conn, level, bonus):
    plain, improvised = _stats(level=level), _stats(IMPROVISATION, level=level)
    assert improvised["skills"] == {
        skill: total + (0 if skill == "athletics" else bonus) for skill, total in plain["skills"].items()
    }
    assert improvised["skills"]["arcana"] == bonus
    assert improvised["untrained_proficiency"] == {"source": IMPROVISATION, "value": bonus}
    assert "untrained_proficiency" not in plain


@pytest.mark.parametrize("feat, source", [
    ("Clever Improviser", IMPROVISATION),
    ("Ceremony of Knowledge", IMPROVISATION),
    ("Eclectic Skill", "Eclectic Skill"),
    ("Pathfinder Agent Dedication", "Pathfinder Agent Dedication"),
])
def test_other_ways_to_have_it(conn, feat, source):
    stats = _stats(feat)
    assert stats["untrained_proficiency"] == {"source": source, "value": 7}
    assert stats["skills"]["arcana"] == 7


def test_only_the_highest_counts(conn):
    stats = _stats(IMPROVISATION, "Eclectic Skill", level=5)
    assert stats["untrained_proficiency"] == {"source": "Eclectic Skill", "value": 5}
    assert stats["skills"]["arcana"] == 5


def test_an_item_bonus_adds_to_it(conn):
    # Intimidation: Charisma -1, 7 for the feat, +2 item.
    boots = [["Boots of Dazzling Danger", 1, "Invested"]]
    assert _stats(IMPROVISATION, equipment=boots)["skills"]["intimidation"] == 8


def test_a_bonus_to_recall_knowledge_alone_is_reported(conn):
    """Keen Recollection: "untrained skill checks to Recall Knowledge"."""
    note = "Keen Recollection: a +7 proficiency bonus in any untrained skill, only when action:recall-knowledge"
    stats = _stats("Keen Recollection")
    assert stats["skills"]["arcana"] == 0
    assert note in stats["statistic_bonuses"]["not_counted"]
    # It adds nothing to one as high.
    assert note not in _stats("Keen Recollection", IMPROVISATION)["statistic_bonuses"]["not_counted"]


@pytest.mark.parametrize("feat", [IMPROVISATION, "Keen Recollection"])
def test_proficiency_without_level_reports_it(conn, feat):
    """GM Core pg. 85 gives an untrained character -2 and says nothing of these."""
    stats = build_tools.calculate_derived_stats(_character(feat), ["proficiency-without-level"])
    assert stats["skills"]["arcana"] == -2
    assert "untrained_proficiency" not in stats
    assert [n for n in stats["statistic_bonuses"]["not_counted"] if n.startswith(f"{feat}: ") and "-2" in n]


def test_the_skill_is_still_untrained(conn):
    """Battle Medicine needs training in Medicine."""
    character = _character("Eclectic Skill")
    feat = conn.execute("SELECT id FROM entries WHERE slug = 'battle-medicine' AND pack = 'feats'").fetchone()["id"]
    assert build_tools.check_prerequisite(character, feat)["status"] == "ineligible"
    skills = {s["skill"]: s for s in build_tools.list_skill_increase_options(character)["options"]}
    assert skills["arcana"]["current_rank"] == "untrained"


def test_the_sheet_agrees(conn, tmp_path):
    character = _character(IMPROVISATION)
    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(character, str(out))
    html = out.read_text(encoding="utf-8")

    pages = {name: html.split(f'data-sec="{name}">')[1].split('<section class="page')[0]
             for name in ("core", "tent-card", "notes")}
    row = r'<td class="n[^"]*">([^<]+)<span class="ka">.*?<td class="t[^"]*">([^<]+)</td>'
    totals = dict(re.findall(row, pages["core"]))
    for skill, total in _stats(IMPROVISATION)["skills"].items():
        assert int(totals[skill.title()].replace("\u2212", "-")) == total, skill
    # A Lore recorded as untrained has it too; a trained one keeps level + 2.
    assert (totals["Sailing Lore"], totals["Warfare Lore"]) == ("+7", "+9")
    assert '<span class="n">+7</span><span class="k">Arcana</span>' in pages["tent-card"]
    assert "add +7 to the ability modifier: the proficiency bonus that Untrained Improvisation" in pages["notes"]


def test_every_such_entry_is_known(conn):
    """All that a character can hold and that replaces the proficiency bonus of
    untrained skills, by rule element."""
    always, sometimes, attacks = set(), set(), set()
    for row in conn.execute(
        "SELECT slug, raw_json FROM entries WHERE raw_json LIKE '%proficiency%' AND pack IN "
        "('feats', 'class-features', 'heritages', 'ancestry-features', 'backgrounds', 'ancestries', 'classes', "
        "'equipment')"
    ):
        for rule in (json.loads(row["raw_json"]).get("system") or {}).get("rules") or []:
            if rule.get("key") != "FlatModifier" or rule.get("type") != "proficiency":
                continue
            found, notes = statistic_bonuses.in_place_of_untrained(
                row["slug"], [rule], 10, lambda predicate: None if predicate else True
            )
            if rule["selector"] == "strike-attack-roll":  # weapons, not skills: tests/test_rank_rules.py
                attacks.add(row["slug"])
                continue
            assert found or notes, (row["slug"], rule)
            (always if found else sometimes).add(row["slug"])
    assert always == {"untrained-improvisation", "eclectic-skill", "pathfinder-agent-dedication"}
    assert sometimes == {"keen-recollection", "tales-of-the-road"}
    assert attacks == {"martial-experience", "warriors-training-ring"}
