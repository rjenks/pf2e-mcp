"""A caller-supplied page merges into the same file as the rest of the sheet.

Before this, a hand-authored quick-reference page (a printable cheat sheet
for conditional bonuses, say) had to live in a separate document -- there was
no hook to fold it into the one file a player actually prints. `extra_pages`
is that hook: raw HTML the renderer inserts verbatim, ahead of the licence
page (which has to stay last) and behind everything this project generates
from the character's own data.
"""

from __future__ import annotations

import re

import pytest

from pf2e_mcp.server import sheet


@pytest.fixture
def character() -> dict:
    return {
        "name": "Reference Tester", "class": "Fighter", "ancestry": "Human",
        "level": 5,
        "abilities": {"str": 18, "dex": 14, "con": 14, "int": 10, "wis": 12,
                      "cha": 10},
        "proficiencies": {}, "feats": [],
    }


def test_no_extra_pages_by_default(character, conn, tmp_path):
    out = tmp_path / "plain.html"
    summary = sheet.render_character_sheet(character, str(out), level=5)
    assert "quick-reference" not in summary["sections"]
    assert 'data-sec="quick-reference"' not in out.read_text(encoding="utf-8")


def test_an_extra_page_is_inserted_verbatim(character, conn, tmp_path):
    out = tmp_path / "with_extra.html"
    marker = '<section class="page" data-sec="quick-reference"><p id="canary">hello</p></section>'
    summary = sheet.render_character_sheet(
        character, str(out), level=5, extra_pages=[marker],
    )
    html = out.read_text(encoding="utf-8")
    assert marker in html
    assert "quick-reference" in summary["sections"]


def test_an_extra_page_lands_before_the_licence_page(character, conn, tmp_path):
    out = tmp_path / "order.html"
    marker = '<section class="page" data-sec="quick-reference"><p id="canary"></p></section>'
    sheet.render_character_sheet(character, str(out), level=5, extra_pages=[marker])
    html = out.read_text(encoding="utf-8")
    assert html.index('id="canary"') < html.index('data-sec="attribution"')


def test_an_extra_page_sits_with_the_other_quick_reference_cards(character, conn, tmp_path):
    """Reading order, not just "before the licence page": a caller's card is
    grouped with this project's own quick-reference pages, not stranded after
    every later section (features, item rules, the tent card, sheet notes)."""
    out = tmp_path / "adjacent.html"
    character = {
        **character,
        "quickReference": {
            "pages": [{"title": "Built-in Card", "groups": [
                {"title": "A", "moves": [{"name": "Built-in move", "text": "x"}]}
            ]}]
        },
    }
    marker = '<section class="page" data-sec="quick-reference"><p id="canary"></p></section>'
    sheet.render_character_sheet(character, str(out), level=5, extra_pages=[marker])
    html = out.read_text(encoding="utf-8")
    assert html.index("Built-in Card") < html.index('id="canary"') < html.index(
        'data-sec="features"'
    )


def test_multiple_extra_pages_are_all_inserted(character, conn, tmp_path):
    out = tmp_path / "multi.html"
    pages = [
        '<section class="page" data-sec="quick-reference"><p id="one"></p></section>',
        '<section class="page" data-sec="quick-reference"><p id="two"></p></section>',
    ]
    sheet.render_character_sheet(character, str(out), level=5, extra_pages=pages)
    html = out.read_text(encoding="utf-8")
    assert 'id="one"' in html and 'id="two"' in html


def test_the_toolbar_carries_a_toggle_for_it(character, conn, tmp_path):
    out = tmp_path / "toggle.html"
    marker = '<section class="page" data-sec="quick-reference"><p></p></section>'
    sheet.render_character_sheet(character, str(out), level=5, extra_pages=[marker])
    toolbar = re.search(r'<div class="toolbar">(.*?)</div>\s*</div>',
                         out.read_text(encoding="utf-8"), re.S)
    assert 'value="quick-reference"' in out.read_text(encoding="utf-8")


PAGE = '<section class="page" data-sec="quick-reference"><p>hello</p></section>'


def _warnings(character, tmp_path, *pages: str) -> list[str]:
    out = tmp_path / "shape.html"
    result = sheet.render_character_sheet(character, str(out), extra_pages=list(pages))
    html = out.read_text(encoding="utf-8")
    assert all(page in html for page in pages)
    # For whoever calls the tool, not for the player's Sheet notes page.
    assert "extra_pages" not in html
    return [w for w in result["warnings"] if "extra_pages" in w]


@pytest.mark.parametrize("page", [
    PAGE, PAGE + PAGE, f"<style>.mine{{color:red}}</style>\n<!-- mine -->{PAGE}", "",
    '<section class="page mine" data-sec="quick-reference"><ul><li>one<li>two</ul><p>x<br></section>',
])
def test_a_complete_page_is_not_warned_about(character, conn, tmp_path, page):
    assert _warnings(character, tmp_path, page) == []


@pytest.mark.parametrize("page, says", [
    ("<p>a bare fragment</p>", "content outside"),
    ("just text", "content outside"),
    ('<section class="page" data-sec="my-card"></section>', "content outside"),
    ('<div data-sec="quick-reference"></div>', "content outside"),
    ('<section class="page" data-sec="quick-reference"><p>x', "isn't closed"),
    (PAGE + "</div>", "isn't closed"),
])
def test_what_is_not_a_complete_page_is_inserted_with_a_warning(character, conn, tmp_path, page, says):
    (warning,) = _warnings(character, tmp_path, PAGE, page)
    assert warning.startswith("extra_pages[1]") and says in warning


def test_a_style_element_between_pages_keeps_the_page_break(character, conn, tmp_path):
    """`.page + .page` needs the two side by side, and a caller's page brings
    its own <style>, which printed it at the foot of the page before."""
    out = tmp_path / "style.html"
    sheet.render_character_sheet(character, str(out), extra_pages=["<style>.mine{}</style>" + PAGE])
    assert ".page ~ .page{break-before:page;}" in out.read_text(encoding="utf-8")


def test_an_empty_extra_page_adds_no_toggle(character, conn, tmp_path):
    out = tmp_path / "empty.html"
    result = sheet.render_character_sheet(character, str(out), extra_pages=[""])
    assert "quick-reference" not in result["sections"]
    assert 'value="quick-reference"' not in out.read_text(encoding="utf-8")


def test_the_tool_says_the_html_is_inserted_as_given():
    assert "inserted exactly as" in sheet.render_character_sheet.__doc__
