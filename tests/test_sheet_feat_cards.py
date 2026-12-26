"""A feat recorded with a parenthetical choice has to print that choice.

Two failures were possible and both happened. `_card` headed every card with
the *resolved* entry's name, so "Advanced Maneuver (Combat Grab)" printed as
"Advanced Maneuver" -- and since Advanced Maneuver is repeatable, a character
who took it three times got three identical cards. Worse, the rules text under
each was Advanced Maneuver's own ("You gain a fighter feat"), so the sheet
never said what Combat Grab, Double Slice or Dueling Parry actually do.
"""

from __future__ import annotations

import re

import pytest

from pf2e_mcp.server import sheet


def _headings(html: str) -> list[tuple[str, str]]:
    return [
        (
            re.sub(r"<[^>]+>", "", re.sub(r'<span class="action-glyph">.*?</span>', "", m.group(1))).strip(),
            m.group(2),
        )
        for m in re.finditer(
            r'<div class="card-hd"><h3>(.*?)</h3>\s*<span class="rank">([^<]*)</span>',
            html,
        )
    ]


@pytest.fixture
def rendered(conn, tmp_path) -> str:
    character = {
        "name": "Parenthetical Tester",
        "class": "Ranger",
        "ancestry": "Orc",
        "level": 10,
        "abilities": {"str": 18, "dex": 14, "con": 12, "int": 10, "wis": 14, "cha": 10},
        "proficiencies": {},
        "feats": [
            ["Fighter Dedication", None, "Class Feat", 2, "Archetype Feat"],
            ["Basic Maneuver (Double Slice)", None, "Class Feat", 4, "Archetype Feat"],
            ["Advanced Maneuver (Combat Grab)", None, "Class Feat", 6, "Archetype Feat"],
            ["Advanced Maneuver (Dueling Parry)", None, "Class Feat", 10, "Archetype Feat"],
            ["Assurance (Athletics)", None, "Skill Feat", 2, "Skill Feat 2"],
        ],
    }
    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(character, str(out), level=10)
    return out.read_text(encoding="utf-8")


def test_parenthetical_choice_survives_into_the_heading(rendered):
    """Otherwise a repeatable wrapper prints identical cards."""
    headings = [h for h, _ in _headings(rendered)]
    assert "Advanced Maneuver (Combat Grab)" in headings
    assert "Advanced Maneuver (Dueling Parry)" in headings
    assert "Basic Maneuver (Double Slice)" in headings


def test_repeated_wrapper_does_not_print_indistinguishable_cards(rendered):
    """Three Advanced Maneuvers, three different headings."""
    wrappers = [h for h, _ in _headings(rendered) if h.startswith("Advanced Maneuver")]
    assert len(wrappers) == len(set(wrappers)), wrappers


def test_the_granted_feat_prints_its_own_rules_text(rendered):
    """ "You gain a fighter feat" is not something anyone can play from."""
    granted = {h for h, kicker in _headings(rendered) if kicker.startswith("Granted by")}
    assert {"Double Slice", "Combat Grab", "Dueling Parry"} <= granted
    # The text itself, not just the name, has to be on the page.
    assert "keeping one hand free" in rendered  # Combat Grab
    assert "one-handed melee weapon" in rendered  # Dueling Parry


def test_a_parenthetical_that_is_not_a_feat_grants_nothing(rendered):
    """Assurance's parenthetical names a skill. Nothing to print, and no
    spurious `unresolved` report either -- the lookup is made quietly."""
    granted = {h for h, kicker in _headings(rendered) if kicker.startswith("Granted by")}
    assert "Athletics" not in granted
    assert "Assurance (Athletics)" in [h for h, _ in _headings(rendered)]


def test_a_feat_taken_directly_is_not_also_printed_as_granted(conn, tmp_path):
    """Double Slice held in its own right and handed over by Basic Maneuver is
    still one feat, and should appear once."""
    character = {
        "name": "Duplicate Tester",
        "class": "Fighter",
        "ancestry": "Orc",
        "level": 4,
        "abilities": {"str": 18, "dex": 14, "con": 12, "int": 10, "wis": 14, "cha": 10},
        "proficiencies": {},
        "feats": [
            ["Double Slice", None, "Class Feat", 1, "Class Feat 1"],
            ["Basic Maneuver (Double Slice)", None, "Class Feat", 4, "Archetype Feat"],
        ],
    }
    out = tmp_path / "dupe.html"
    sheet.render_character_sheet(character, str(out), level=4)
    headings = [h for h, _ in _headings(out.read_text(encoding="utf-8"))]
    assert headings.count("Double Slice") == 1


def test_feat_cards_are_alphabetical(rendered):
    """These pages are looked things up in, not read through. The level a feat
    was taken at is still on its kicker, and the advancement table already
    tells the story in level order."""
    headings = [h for h, _ in _headings(rendered)]
    # Restrict to the Feats subsection: everything from the first feat card on.
    start = headings.index("Assurance (Athletics)")
    feats = headings[start:]
    assert feats == sorted(feats, key=str.casefold), feats


def test_a_granted_feat_files_under_its_own_name(rendered):
    """Combat Grab belongs under C, not trailing the Advanced Maneuver that
    handed it over -- otherwise alphabetical order is a lie for exactly the
    cards whose names the reader had to be told."""
    headings = [h for h, _ in _headings(rendered)]
    assert headings.index("Combat Grab") < headings.index("Dueling Parry")


# ---------------------------------------------------------------- advancement


@pytest.fixture
def advancement(conn, tmp_path) -> str:
    """A native-format character whose plan names every skill choice."""
    from pf2e_mcp.server import character_replay

    document = {
        "schemaVersion": 1,
        "identity": {"name": "Skill Namer", "currentLevel": 7},
        "build": {"ancestry": "orc", "background": "acolyte", "class": "ranger", "heritage": None},
        "plan": [
            {
                "level": 1,
                "choices": [
                    {"slot": "skillTraining", "pick": ["athletics", "medicine", "intimidation", "stealth"]},
                ],
            },
            {"level": 3, "choices": [{"slot": "skillIncrease", "pick": "athletics"}]},
            {"level": 5, "choices": [{"slot": "skillIncrease", "pick": "intimidation"}]},
            {"level": 7, "choices": [{"slot": "skillIncrease", "pick": "athletics"}]},
        ],
    }
    state = character_replay.at_level(document, 7, conn)
    out = tmp_path / "adv.html"
    sheet.render_character_sheet(state, str(out), level=7)
    return out.read_text(encoding="utf-8")


def _advancement_lines(html: str) -> list[str]:
    body = re.search(r'data-sec="advancement"(.*?)</section>', html, re.S)
    return re.findall(r'<div class="adv-boost">([^<]*)</div>', body.group(1))


def test_level_one_names_the_free_picks_instead_of_counting_them(advancement):
    """The native format records exactly which skills were chosen; only a
    Pathbuilder export, which stores ranks rather than choices, has to say
    "+4 free"."""
    line = next(l for l in _advancement_lines(advancement) if l.startswith("Skill training"))
    for skill in ("Athletics", "Medicine", "Intimidation", "Stealth"):
        assert skill in line, line
    assert "free" not in line, line


def test_each_skill_increase_names_its_skill(advancement):
    lines = _advancement_lines(advancement)
    assert "Skill increase: Athletics" in lines
    assert "Skill increase: Intimidation" in lines
    # Bare, skill-less rows are the bug this replaced.
    assert "Skill increase" not in lines


# Rogue Dedication: "you become trained in Stealth or Thievery plus one skill
# of your choice" (#41). Which skills those were only the character can say.

_PICKS = ["athletics", "intimidation", "crafting", "medicine"]


def _native_rogue_dedication(conn, level: int) -> dict:
    from pf2e_mcp.server import character_replay

    document = {
        "schemaVersion": 1,
        "identity": {"name": "Skill Namer", "currentLevel": level},
        "build": {"ancestry": "orc", "background": "acolyte", "class": "ranger", "heritage": None},
        "plan": [
            {"level": 1, "choices": [{"slot": "skillTraining", "pick": _PICKS}]},
            {
                "level": 2,
                "choices": [
                    {"slot": "classFeat", "pick": "rogue-dedication"},
                    {"slot": "skillTraining", "pick": ["stealth", "thievery"], "grantedBy": "rogue-dedication"},
                ],
            },
            {"level": 3, "choices": [{"slot": "skillIncrease", "pick": "athletics"}]},
        ],
    }
    return character_replay.at_level(document, level, conn)


def _exported_rogue_dedication(level: int, recorded: bool = True) -> dict:
    feats = [["Rogue Dedication", None, "Class Feat", 2, "Archetype Feat"]]
    if recorded:
        feats += [
            ["Skill Training: Stealth", None, "Skill Training", 2],
            ["Skill Training: Thievery", None, "Skill Training", 2],
        ]
    feats.append(["Skill Increase: Athletics", None, "Skill Increase", 3])
    trained = [*_PICKS, "nature", "survival", "religion", "stealth", "thievery"]
    return {
        "name": "Skill Namer", "class": "Ranger", "ancestry": "Orc", "background": "Acolyte", "level": level,
        "abilities": {"str": 18, "dex": 14, "con": 12, "int": 10, "wis": 14, "cha": 10},
        "proficiencies": {skill: 2 for skill in trained}, "lores": [["Scribing", 2]], "feats": feats,
    }


def _rendered_lines(character: dict, tmp_path) -> list[str]:
    out = tmp_path / "training.html"
    sheet.render_character_sheet(character, str(out), level=character["level"])
    return _advancement_lines(out.read_text(encoding="utf-8"))


@pytest.mark.parametrize("shape", ["native", "export"])
def test_named_and_unnamed_skill_gains_print_alike(conn, tmp_path, shape):
    character = _native_rogue_dedication(conn, 5) if shape == "native" else _exported_rogue_dedication(5)
    lines = [line for line in _rendered_lines(character, tmp_path) if line.startswith("Skill")]
    assert lines[1:] == [
        "Skill training: Stealth", "Skill training: Thievery",
        "Skill increase: Athletics", "Skill increase",
    ]


def test_level_one_names_each_skill_once(conn, tmp_path):
    """Below the first skill increase the line is read from the current
    proficiencies, which already include the recorded picks."""
    (line,) = [x for x in _rendered_lines(_native_rogue_dedication(conn, 1), tmp_path) if x.startswith("Skill")]
    names = line.removeprefix("Skill training (").removesuffix(")").split(", ")
    assert sorted(names) == sorted(
        ["Athletics", "Intimidation", "Crafting", "Medicine", "Nature", "Survival", "Religion", "Scribing Lore"]
    )


@pytest.mark.parametrize("shape", ["native", "export", "export, unrecorded"])
def test_a_later_feats_training_is_not_claimed_for_level_one(conn, tmp_path, shape):
    character = (
        _native_rogue_dedication(conn, 2) if shape == "native"
        else _exported_rogue_dedication(2, recorded=shape == "export")
    )
    first = next(line for line in _rendered_lines(character, tmp_path) if line.startswith("Skill training ("))
    assert "Stealth" not in first and "Thievery" not in first, first
    assert ("Athletics" if shape == "native" else "+4 free") in first, first


def test_repeated_increases_on_one_skill_are_not_duplicate_feats(conn):
    """Athletics goes trained -> expert -> master through separate increases
    naming the same skill. That is the norm, not a duplicate feat."""
    from pf2e_mcp.server import build_tools

    character = {
        "name": "Repeater",
        "class": "Ranger",
        "ancestry": "Orc",
        "level": 7,
        "abilities": {"str": 18, "dex": 14, "con": 14, "int": 10, "wis": 14, "cha": 10},
        "proficiencies": {},
        "feats": [
            ["Athletics", None, "Skill Increase", 3, "Skill Increase"],
            ["Athletics", None, "Skill Increase", 7, "Skill Increase"],
        ],
    }
    result = build_tools.validate_build(character)
    assert not [e for e in result["errors"] if "Duplicate" in e], result["errors"]
    assert not [w for w in result["warnings"] if "not found in rules database" in w], result["warnings"]


# ------------------------------------------- parameterised feat names (#74)


def test_feat_note_markdown_formatting():
    """Feat notes recorded with markdown syntax (e.g. **bold**, -- em-dash,
    [1] action glyph) should render HTML formatting in the 'As chosen' block."""
    raw_note = "One action, **two Strikes**, against two enemies -- and [1] action cost"
    formatted = sheet._note_html(raw_note)
    assert "<strong>two Strikes</strong>" in formatted
    assert "&mdash;" in formatted
    assert '<span class="action-glyph">1</span>' in formatted
    assert "<script>" not in formatted


def test_rendered_feat_card_formats_sub_selection_note(conn, tmp_path):
    character = {
        "name": "Sub-selection Tester",
        "class": "Ranger",
        "ancestry": "Orc",
        "level": 8,
        "abilities": {"str": 18, "dex": 14, "con": 12, "int": 10, "wis": 14, "cha": 10},
        "proficiencies": {},
        "feats": [
            [
                "Advanced Maneuver (Quick Reversal)",
                "One action, **two Strikes**, against two different enemies -- flanked",
                "Class Feat",
                8,
            ],
        ],
    }
    out = tmp_path / "sub_selection.html"
    sheet.render_character_sheet(character, str(out), level=8)
    html_content = out.read_text(encoding="utf-8")
    assert "<strong>two Strikes</strong>" in html_content
    assert "&mdash;" in html_content
    assert '<div class="chosen"><b>As chosen</b>' in html_content


def test_subclass_and_archetype_label_formatting():
    """Verify subclass and archetype dedications combine cleanly into the subtitle label."""
    # Subclass + Archetype Dedication
    label = sheet._subclass_label(
        [{"name": "Flurry"}], {"feats": [["Fighter Dedication", None, "Class Feat", 2]]}
    )
    assert label == "Flurry · Fighter Archetype"

    # Multiple Archetype Dedications
    label_multi = sheet._subclass_label(
        [{"name": "Flurry"}],
        {
            "feats": [
                ["Fighter Dedication", None, "Class Feat", 2],
                ["Rogue Dedication", None, "Class Feat", 9],
            ]
        },
    )
    assert label_multi == "Flurry · Fighter & Rogue Archetypes"

    # Fallback to key attribute
    label_fallback = sheet._subclass_label([], {"keyability": "str"})
    assert label_fallback == "Key attribute STR"


def test_a_prerequisite_matches_a_feat_recorded_with_its_choice(conn):
    """Mask of Pain requires "Orc Warmask". The character records the choice
    made inside that feat -- "Orc Warmask (The Unknown)" -- and the two must
    still match, or the prerequisite fails on a legal build."""
    from pf2e_mcp.server import pf2e_math as m

    character = {"feats": [["Orc Warmask (The Unknown)", None, "Ancestry Feat", 1]]}
    assert m.has_feat(character, "Orc Warmask") is True


def test_a_printed_parenthetical_is_not_stripped_into_a_false_match(conn):
    """ "Tusks (Orc)" is the entry's printed name, not a recorded choice.
    A prerequisite for a bare "Tusks" must not be satisfied by it via the
    stripping fallback... but the exact name must still match itself."""
    from pf2e_mcp.server import pf2e_math as m

    character = {"feats": [["Tusks (Orc)", None, "Ancestry Feat", 1]]}
    assert m.has_feat(character, "Tusks (Orc)") is True


def test_parameterised_feats_resolve_for_prerequisite_checking(conn):
    """They used to be reported as absent from the rules database, leaving
    their own prerequisites unverified and miscounting the archetype budget."""
    from pf2e_mcp.server import build_tools

    character = {
        "name": "Param",
        "class": "Ranger",
        "ancestry": "Orc",
        "level": 11,
        "abilities": {"str": 20, "dex": 16, "con": 16, "int": 12, "wis": 18, "cha": 10},
        "proficiencies": {},
        "feats": [
            ["Fighter Dedication", None, "Class Feat", 2],
            ["Basic Maneuver (Double Slice)", None, "Class Feat", 4],
            ["Advanced Maneuver (Combat Grab)", None, "Class Feat", 6],
        ],
    }
    result = build_tools.validate_build(character)
    missing = [w for w in result["warnings"] if "not found in rules database" in w]
    assert not missing, missing


def test_a_heritage_in_the_feat_list_is_not_looked_up_as_a_feat(conn):
    from pf2e_mcp.server import build_tools

    character = {
        "name": "Her",
        "class": "Ranger",
        "ancestry": "Orc",
        "level": 1,
        "abilities": {"str": 18, "dex": 14, "con": 14, "int": 10, "wis": 14, "cha": 10},
        "proficiencies": {},
        "feats": [["Battle-Ready Orc", None, "Heritage", 1, "Heritage Feat"]],
    }
    result = build_tools.validate_build(character)
    assert not [w for w in result["warnings"] if "not found in rules database" in w]
