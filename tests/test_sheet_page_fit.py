"""Page 1 is one sheet of paper, and nothing on it is cut off without a word.

It has a fixed height, and with four or five weapons that have runes its
bottom was missing from the paper, which neither the sheet nor the tool's
result said (#161). `page_fit` estimates the height without a browser. The
heights here are what Chrome made of the same sheets, in print layout.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest

from pf2e_mcp.server import character as ch
from pf2e_mcp.server import page_fit, sheet

LIBRARY = Path(__file__).parent / "library"
WEAPONS = ["longsword", "dagger", "composite-longbow", "dwarven-war-axe", "throwing-knife", "light-hammer",
           "spiked-gauntlet", "meteor-hammer"]
RUNES = ["weapon-potency-2", "striking-greater", "flaming", "ghost-touch", "returning"]


def _armed(name: str, count: int) -> dict:
    """A character of the library with `count` weapons that have runes."""
    document = copy.deepcopy(ch.load(next(LIBRARY.glob(f"{name}-*/*.yaml"))))
    others = [i for i in document["gear"]["carried"] if i["item"] not in ("maul", "greataxe")]
    document["gear"]["carried"] = others + [
        {"item": weapon, "runes": RUNES[:2 + i % 4]} for i, weapon in enumerate(WEAPONS[:count])
    ]
    return document


@pytest.fixture
def render(conn, tmp_path, monkeypatch):
    """Renders a sheet: the result, its pages by section, and the height that
    page 1's left column was estimated to have in print."""
    rooms = []
    room_left = page_fit.room_left

    def spy(*arguments):
        rooms.append(room_left(*arguments))
        return rooms[-1]

    monkeypatch.setattr(page_fit, "room_left", spy)

    def run(given: dict, **arguments) -> tuple[dict, dict[str, str], float]:
        out = tmp_path / "sheet.html"
        result = sheet.render_character_sheet(given, str(out), **arguments)
        pages = out.read_text(encoding="utf-8").split('<section class="page')[1:]
        height = page_fit.PRINTED_HEIGHT[arguments.get("paper", "letter")] * 96 - page_fit.SLACK - rooms[-1]
        return result, {page.split('data-sec="')[1].split('"')[0]: page for page in pages}, height

    return run


@pytest.fixture
def build() -> dict:
    return {
        "name": "Test Subject", "class": "Fighter", "ancestry": "Human", "level": 5,
        "abilities": {"str": 18, "dex": 14, "con": 14, "int": 10, "wis": 12, "cha": 10}, "proficiencies": {}, "feats": [],
        "weapons": [{"name": "Longsword", "die": "d8", "damageType": "S", "display": "Longsword"}],
    }


def _names(page: str) -> list[str]:
    return re.findall(r'<div class="wn">(.*?)</div>', page)


@pytest.mark.parametrize(("name", "count", "paper", "on_page_1", "measured"), [
    ("SampleBulwark", 1, "letter", 2, 892.7), ("SampleBulwark", 1, "a4", 2, 902.1),
    ("SampleBulwark", 3, "letter", 3, 940.6), ("SampleBulwark", 3, "a4", 5, 1012.0),
    ("SampleBulwark", 8, "letter", 3, 940.6), ("SampleBulwark", 5, "a4", 4, 994.1),
    # Casters, and one with a line on what isn't included.
    ("SampleScholar", 1, "letter", 3, 883.5), ("SampleScholar", 8, "letter", 4, 953.6),
    ("SampleWarcry", 5, "letter", 3, 941.2), ("SampleWarcry", 8, "a4", 4, 1009.0),
])
def test_page_1_has_the_strikes_it_has_room_for(render, name, count, paper, on_page_1, measured):
    result, pages, estimated = render(_armed(name, count), paper=paper)
    assert measured - 1 <= estimated <= measured + 13
    assert measured <= page_fit.PRINTED_HEIGHT[paper] * 96

    shown, rest = _names(pages["core"]), _names(pages.get("strikes", ""))
    assert len(shown) == on_page_1
    assert result["rendered"]["strikes"] == len(shown) + len(rest)
    assert result["rendered"]["strikes_continued"] == len(rest)
    assert not set(shown) & set(rest)
    # Moved is not lost: there is nothing to warn about.
    assert not result["warnings"]
    if rest:
        assert result["sections"][:2] == list(pages)[:2] == ["core", "strikes"]
        assert f"<b>{len(rest)} more Strike{'s' if len(rest) > 1 else ''} on the next page</b>" in pages["core"]
        # There, there is room for what the damage is made of.
        assert "Damage: " not in pages["core"]
        assert "Damage: " in pages["strikes"] or name == "SampleScholar"  # who adds nothing to it
    else:
        assert "strikes" not in result["sections"] and "on the next page" not in pages["core"]


def test_every_library_character_keeps_its_strikes_and_their_details_on_page_1(render):
    for path in sorted(LIBRARY.glob("*/*.yaml")):
        for paper in ("letter", "a4"):
            result, pages, _ = render(ch.load(path), paper=paper)
            assert result["rendered"]["strikes_continued"] == 0 and "strikes" not in pages
            assert 'class="page" data-sec="core"' in '<section class="page' + pages["core"]


def test_page_1_runs_on_when_the_skills_alone_are_too_many(render, build):
    build["lores"] = [[f"Topic {n}", 2] for n in range(44)]
    result, pages, _ = render(build)
    assert pages["core"].startswith(' long"')
    assert [w for w in result["warnings"] if w.startswith("Page 1 doesn't fit")]
    # Not even one Strike is left on it.
    assert "All Strikes on the next page" in pages["core"] and not _names(pages["core"])
    assert _names(pages["strikes"]) == ["Longsword", "Fist"]
    # Rendered again to the same file, which is known to be a sheet.
    result, *_ = render(build)
    assert not [w for w in result["warnings"] if "replaced" in w]


def test_the_details_go_before_a_strike_does(render, build):
    # Weapon Specialization is one more thing that the damage is made of.
    build.update(level=7, specials=["Weapon Specialization"], proficiencies={"martial": 6})
    # Two of them, as the details of one take less room than one more skill.
    build["weapons"].append({**build["weapons"][0], "name": "Greatsword", "display": "Greatsword", "die": "d12"})
    counts = {}
    for lores in range(0, 40):
        build["lores"] = [[f"Topic {n}", 2] for n in range(lores)]
        result, pages, _ = render(build)
        counts.setdefault((result["rendered"]["strikes_continued"], "Damage: " in pages["core"]), lores)
    # The fist goes with the first of them.
    assert list(counts)[:3] == [(0, True), (0, False), (2, False)]


def test_a_portrait_makes_room_for_the_conditions(render, build):
    build["portrait"] = (
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
    )
    _, pages, _ = render(build)
    assert '<img class="portrait" src=' in pages["core"]
    # With Stamina's boxes between them, the conditions were cut off on screen.
    _, pages, _ = render(build, variant_rules=["stamina"])
    height = int(re.search(r'class="portrait" style="max-height:(\d+)px"', pages["core"])[1])
    assert 500 < height < 639


def test_the_tent_card_says_when_its_text_is_cut_off(render, build):
    result, *_ = render(build)
    assert not result["warnings"]
    build["explorationActivity"] = "Scout ahead of the others, and stop at every door to listen. " * 4
    result, *_ = render(build)
    assert [w for w in result["warnings"] if "tent card" in w and "cut off" in w]


@pytest.mark.parametrize(("text", "words"), [
    ("two words", 2), ("Ironbreaker-Stormcaller", 2), ("-5 or 1-2", 3), ("", 0),
])
def test_a_line_breaks_at_spaces_and_behind_hyphens(text, words):
    font = page_fit.Font(10)
    assert len(page_fit._words([(text, font)])) == words
    assert page_fit.lines([(text, font)], 1) == max(words, 1)
    assert page_fit.lines([(text, font)], page_fit.width([(text, font)])) == 1


def test_words_in_two_fonts_without_a_space_stay_together():
    font, bold = page_fit.Font(10), page_fit.Font(10, 700)
    assert len(page_fit._words([("20", bold), (", raised", font)])) == 2


@pytest.mark.parametrize("rule", [
    'padding:0.3in 0.35in;}', "gap:14px;align-items:start;}", ".block{margin-bottom:7px;}",
    ".nameplate h1{font-size:23pt;line-height:.98;", ".identity .v{font-size:8.6pt;font-weight:620;line-height:1.25;",
    ".itemcap{font-size:7.5pt;font-weight:640;line-height:1.3;", "table.sk td{padding:.8px 0;",
    "table.sk .n{font-size:7.6pt;", "table.sk .t{text-align:right;font-size:8.4pt;",
    ".note{font-size:6.5pt;color:var(--muted);line-height:1.38;margin-top:3px;}",
    "table.str td{padding:3px 3px 3px 0;", "table.str .tr{font-size:6.2pt;color:var(--muted);line-height:1.35;}",
    ".statrow{display:flex;align-items:center;gap:6px;padding:3.4px 0;", ".statrow .tot{font-size:11pt;",
    "aspect-ratio:9 / 16;\n  max-height:6.8in;", ".page.tent{height:10in;padding:0.2in 0.3in;",
    ".tent-name h2{font-size:26pt;line-height:1;", "margin:0.42in 0.45in 0.4in;}",
])
def test_the_estimate_and_the_stylesheet_agree(rule):
    """`page_fit` has these numbers too. After a change to one, measure page 1
    in a browser again and correct it there."""
    assert rule in sheet._stylesheet("letter")


@pytest.mark.parametrize("display, printed", [("Longsword", False), ("longsword", False), ("From my father", True)])
def test_a_weapons_label_is_printed_only_when_it_says_more_than_its_name(display, printed):
    strike = {"traits": ["versatile-p"], "display": display, "name": "Longsword", "damage_from": "", "stepped_by": ""}
    assert ((display, False) in sheet._strike_under(strike, False)) is printed
