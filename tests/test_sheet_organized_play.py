"""The Pathfinder Society pages in the character sheet.

They are the chronicle sheet's own pages, so that a character's one sheet can't
lose them, and at an earlier level they show what had been played by then.
"""

from __future__ import annotations

import copy
import re

import pytest

from pf2e_mcp.server import character, character_replay, chronicle_sheet, sheet


def _chronicle(adventure: str, level: int, xp: float, start: float, gained: float, spent: float = 0) -> dict:
    return {
        "adventure": adventure, "characterLevel": level,
        "xp": {"start": xp, "gained": 4, "end": xp + 4},
        "currency": {"start": start, "gained": gained, "spent": spent, "end": round(start + gained - spent, 2)},
        "reputation": [{"faction": "Grand Archive", "amount": 4}],
    }


_DOCUMENT = {
    "schemaVersion": 1,
    "identity": {"name": "Test Subject", "currentLevel": 2},
    "build": {"ancestry": "human", "background": "farmhand", "class": "ranger"},
    "plan": [{"level": 1}, {"level": 2}],
    "gear": {"currency": {"gp": 48, "sp": 2}},
    "organizedPlay": {
        "startingPurchases": [{"item": "Longsword", "price": 10}],
        "chronicles": [
            _chronicle("1-01", 1, 0, 5, 11.2, 4),
            _chronicle("1-02", 1, 4, 12.2, 11.2),
            _chronicle("1-03", 1, 8, 23.4, 11.2, 4),
            _chronicle("1-04", 2, 12, 30.6, 17.6),
        ],
    },
}


@pytest.fixture
def agent() -> dict:
    return copy.deepcopy(_DOCUMENT)


def _pages(path) -> list[tuple[str, str]]:
    return re.findall(r'<section class="page" data-sec="([\w-]+)">(.*?)</section>', path.read_text(), re.DOTALL)


def _society(path) -> list[str]:
    logo = re.compile(r'<img class="logo".*?>', re.DOTALL)
    return [logo.sub("", body) for key, body in _pages(path) if key == "pfs"]


@pytest.mark.parametrize("break_it", [False, True])
def test_the_sheet_has_the_chronicle_sheets_own_pages(agent, conn, tmp_path, break_it):
    if break_it:
        agent["organizedPlay"]["chronicles"][1]["currency"]["start"] = 99
    result = sheet.render_character_sheet(agent, str(tmp_path / "sheet.html"))
    chronicle_sheet.render_chronicle_sheet(agent, str(tmp_path / "chronicles.html"))
    alone = [body for key, body in _pages(tmp_path / "chronicles.html") if key != "attribution"]
    # Summary, gold journal, validation if there is anything to say, chronicles.
    assert len(alone) == 2 + break_it + 4
    assert _society(tmp_path / "sheet.html") == alone
    assert result["sections"].count("pfs") == 1
    assert (tmp_path / "sheet.html").read_text().count('checked value="pfs"') == 1


def test_the_chronicle_styles_stay_on_their_own_pages(agent, conn, tmp_path):
    """Both sheets have a `.nameplate`, a `.big` and a `.box`, and page 1 has a
    fixed height that the other look would use up."""
    styles = []
    for name in ("with", "without"):
        sheet.render_character_sheet(agent, str(tmp_path / f"{name}.html"))
        styles.append(re.search(r"<style>(.*?)</style>", (tmp_path / f"{name}.html").read_text(), re.DOTALL)[1])
        agent.pop("organizedPlay", None)
    added = styles[0].removeprefix(styles[1])
    assert len(added) < len(styles[0])
    selectors = [s for rule in re.findall(r"([^{}]+)\{", added) for s in rule.split(",")]
    assert len(selectors) > 50
    assert all(s.strip().startswith(':where([data-sec="pfs"]) ') for s in selectors)


# ------------------------------------------------------- at an earlier level


def test_an_earlier_level_shows_what_had_been_played(agent, conn, tmp_path):
    sheet.render_character_sheet(agent, str(tmp_path / "sheet.html"), level=1)
    summary, _, *chronicles = _society(tmp_path / "sheet.html")
    assert len(chronicles) == 3
    assert "Bandits of Immenwood" not in "".join((summary, *chronicles))
    assert "30 gp, 6 sp" in summary and "up to the last one at level 1" in summary
    money = character_replay.at_level(agent, 1, conn)["money"]
    assert money == {"cp": 0, "sp": 6, "gp": 30, "pp": 0}


def test_the_current_level_shows_everything_in_the_file(agent, conn, tmp_path):
    """Even a chronicle above it: the level may be what is out of date."""
    agent["identity"]["currentLevel"] = 1
    for level in (None, 1, 2):
        sheet.render_character_sheet(agent, str(tmp_path / "sheet.html"), level=level)
        assert len(_society(tmp_path / "sheet.html")) == 6
        assert character_replay.at_level(agent, level, conn)["money"]["gp"] == 48


def test_a_file_without_coins_has_what_the_chronicles_left(agent, conn):
    del agent["gear"]
    agent["identity"]["currentLevel"] = 3
    for level, gold in ((1, 30), (2, 48), (3, 48)):
        assert character_replay.at_level(agent, level, conn)["money"]["gp"] == gold


def test_chronicles_out_of_level_order_are_all_printed(agent, conn, tmp_path):
    agent["organizedPlay"]["chronicles"][0]["characterLevel"] = 2
    result = sheet.render_character_sheet(agent, str(tmp_path / "sheet.html"), level=1)
    assert any("not in order of character level" in w for w in result["warnings"])
    # The validation page too: the first chronicle says a level its XP doesn't.
    assert len(_society(tmp_path / "sheet.html")) == 7
    assert character_replay.at_level(agent, 1, conn)["money"]["gp"] == 48


# ------------------------------------------------- the level the XP comes to


@pytest.mark.parametrize("starting, current, xp, expected", [
    (1, 2, 16, None),
    (1, 3, 16, 2),
    (1, 1, 16, 2),
    # XP starts at 0 whatever the starting level.
    (3, 4, 16, None),
    (3, 3, 16, 4),
    # Slow advancement leaves halves.
    (1, 1, 11.5, None),
    (1, 2, 11.5, 1),
    (7, 20, 200, None),
])
def test_the_level_is_what_the_chronicles_come_to(agent, starting, current, xp, expected):
    agent["identity"]["currentLevel"] = current
    agent["organizedPlay"]["startingLevel"] = starting
    agent["organizedPlay"]["chronicles"][-1]["xp"]["end"] = xp
    found = [
        i for i in character.validate_document(agent, None)["issues"] if i["code"] == "level_disagrees_with_xp"
    ]
    assert [(i["level"], f"is level {expected} " in i["message"]) for i in found] == (
        [("warning", True)] if expected else []
    )


# ------------------------------------------------------ one file for another


def test_replacing_the_other_sheet_is_said(agent, conn, tmp_path):
    out = tmp_path / "Test Subject.html"

    def character_warnings():
        return [w for w in sheet.render_character_sheet(agent, str(out))["warnings"] if "replaced" in w]

    def chronicle_warnings():
        return chronicle_sheet.render_chronicle_sheet(agent, str(out))["warnings"]

    assert character_warnings() == character_warnings() == []
    assert chronicle_warnings() == ["Test Subject.html held a character sheet, which a chronicle sheet has now replaced."]
    assert chronicle_warnings() == []
    assert character_warnings() == ["Test Subject.html held a chronicle sheet, which a character sheet has now replaced."]
    out.write_text("my own notes")
    assert len(character_warnings()) == 1
