"""What the player wrote is on the sheet: story, notes and open items.

The sheet left all of it out without a word (#151), except the exploration
activity on the tent card.
"""

from __future__ import annotations

import pytest

from pf2e_mcp.server import character, sheet

STORY = {
    "concept": "MARK-concept", "backstory": "MARK-backstory", "introduction": "MARK-introduction",
    "roleplaying": "MARK-roleplaying", "appearance": "MARK-appearance", "hooks": ["MARK-hook-1", "MARK-hook-2"],
    "explorationActivity": "MARK-exploration",
}


@pytest.fixture
def document() -> dict:
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": 1},
        "build": {"ancestry": "human", "background": "farmhand", "class": "fighter"},
        "plan": [{"level": 1}],
        "story": dict(STORY),
        "notes": [{"heading": "MARK-heading", "body": "MARK-body"}],
        "openItems": ["MARK-open"],
    }


@pytest.fixture
def render(conn, tmp_path):
    def run(given: dict, **arguments) -> tuple[dict, dict[str, str]]:
        out = tmp_path / "sheet.html"
        result = sheet.render_character_sheet(given, str(out), **arguments)
        pages = out.read_text(encoding="utf-8").split('<section class="page')[1:]
        return result, {page.split('data-sec="')[1].split('"')[0]: page.partition("</section>")[0] for page in pages}

    return run


def test_every_field_is_printed_once_and_named_in_the_result(document, render):
    result, pages = render(document)
    for mark in [*(m for k, m in STORY.items() if k not in ("hooks", "explorationActivity")),
                 *STORY["hooks"], "MARK-heading", "MARK-body", "MARK-open"]:
        assert pages["story"].count(mark) == 1
        assert not any(mark in page for name, page in pages.items() if name != "story")
    assert "MARK-exploration" in pages["tent-card"] and "MARK-exploration" not in pages["story"]
    assert result["story_pages"] == {
        "story": ["Concept", "Appearance", "Roleplaying", "Introduction", "Backstory", "Hooks for the GM"],
        "notes": ["MARK-heading"], "open_items": ["Still to decide"],
    }
    # Behind the pages of the sheet itself, and ahead of the licences.
    assert result["sections"][-3:] == list(pages)[-3:] == ["notes", "story", "attribution"]


def test_every_story_field_in_the_schema_has_a_label():
    fields = character.load_schema()["properties"]["story"]["properties"]
    assert set(fields) == {*sheet._STORY_LABELS, "explorationActivity"}


@pytest.mark.parametrize("empty", [
    {}, {"story": {"explorationActivity": "Search"}}, {"story": {"backstory": " \n", "concept": None, "hooks": [""]}},
    {"notes": [], "openItems": []},
])
def test_no_page_without_anything_to_print(document, render, empty):
    for field in ("story", "notes", "openItems"):
        document.pop(field)
    result, pages = render(document | empty)
    assert "story" not in pages and "story" not in result["sections"] and result["story_pages"] is None


def test_the_pages_can_be_left_out(document, render):
    result, pages = render(document, story_pages=False)
    assert "story" not in result["sections"] and result["story_pages"] is None
    text = "".join(pages.values())
    assert "MARK-exploration" in text
    assert not any(mark in text for mark in ("MARK-backstory", "MARK-hook", "MARK-heading", "MARK-body", "MARK-open"))


def test_the_society_records_own_notes_are_printed_and_a_chronicles_stay_on_its_page(document, render):
    document["organizedPlay"] = {
        "startingLevel": 1, "notes": "MARK-boon",
        "chronicles": [{
            "adventure": "1-01", "characterLevel": 1, "notes": "MARK-chronicle",
            "xp": {"start": 0, "gained": 4, "end": 4}, "currency": {"start": 15, "gained": 10, "spent": 0, "end": 25},
        }],
    }
    result, pages = render(document)
    assert "MARK-boon" in pages["story"] and "Pathfinder Society" in result["story_pages"]["notes"]
    assert "MARK-chronicle" not in pages["story"] and "MARK-chronicle" in "".join(pages.values())


def test_the_notes_of_a_pathbuilder_build_are_printed(render):
    build = {"name": "Test Subject", "class": "Fighter", "ancestry": "Human", "level": 1, "notes": "MARK-export"}
    result, pages = render({"success": True, "build": build})
    assert "MARK-export" in pages["story"] and result["story_pages"] == {"notes": ["Notes"]}


@pytest.mark.parametrize(("text", "expected"), [
    ("one\ntwo\n\nthree", "<p>one<br>two</p><p>three</p>"),
    # As import writes what an export has no field for.
    ("- Type: Cat\n- Speed: 25", "<ul><li>Type: Cat</li><li>Speed: 25</li></ul>"),
    ("Gear:\n* rope\n  and hook\n\n  - silk\nafter", "<p>Gear:</p><ul><li>rope<br>and hook</li>"
     '<li class="in">silk<br>after</li></ul>'),
    ("1. first\n2. second\n\nend", '<ol start="1"><li>first</li><li>second</li></ol><p>end</p>'),
    ("## Turn *one*\nGo", "<h4>Turn <em>one</em></h4><p>Go</p>"),
    ("-5 to hit\n1.5 miles", "<p>-5 to hit<br>1.5 miles</p>"),
    ("<script>x</script> & **b**", "<p>&lt;script&gt;x&lt;/script&gt; &amp; <strong>b</strong></p>"),
    ("", ""),
])
def test_line_breaks_and_lists_are_kept_and_html_is_not(text, expected):
    assert sheet._prose_html(text) == expected


def test_headings_and_lists_are_escaped_too(document, render):
    document["notes"] = [{"heading": "<b>H", "body": "- <i>x"}]
    document["story"]["hooks"] = ["<img src=x>"]
    _, pages = render(document)
    assert "<h3>&lt;b&gt;H</h3><ul><li>&lt;i&gt;x</li></ul>" in pages["story"]
    assert "&lt;img src=x&gt;" in pages["story"] and "<img" not in pages["story"]
