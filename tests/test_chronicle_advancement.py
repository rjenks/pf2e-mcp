"""Standard or slow advancement, chosen for each adventure.

Guide to Organized Play, "Advancement Speed": "Players can choose before each
adventure to play the scenario on slow advancement speed."
"""

from __future__ import annotations

import pytest

from pf2e_mcp.server import chronicle, chronicle_sheet

# XP, Reputation, downtime and gold of a scenario with 8 bundles at 1st level.
STANDARD = (4, 4, 8, 11.2)
SLOW = (2, 2, 4, 5.6)


def _log(*played, advancement=None):
    """A log of scenarios, each given as (what it awarded, its own `advancement`)."""
    log = {"schemaVersion": chronicle.SCHEMA_VERSION, "character": "Test Subject", "chronicles": []}
    if advancement:
        log["advancement"] = advancement
    total, gold = 0, 15
    for code, ((xp, reputation, downtime, bundles), own) in zip(("1-01", "1-02", "1-03"), played):
        log["chronicles"].append({
            "adventure": code,
            "characterLevel": 1,
            "xp": {"start": total, "gained": xp, "end": total + xp},
            "currency": {
                "start": gold, "treasureBundles": 8, "treasureBundleValue": bundles,
                "gained": bundles, "end": round(gold + bundles, 2),
            },
            "reputation": [{"faction": "Horizon Hunters", "amount": reputation}],
            "downtimeDays": downtime,
            **({"advancement": own} if own else {}),
        })
        total, gold = total + xp, round(gold + bundles, 2)
    return log


ALL = ["nonstandard_xp", "low_reputation", "nonstandard_downtime", "treasure_bundle_mismatch"]


@pytest.mark.parametrize("log, slow", [
    (_log((STANDARD, None), (SLOW, "slow"), (STANDARD, None)), 1),
    (_log((SLOW, None), (STANDARD, "standard"), advancement="slow"), 1),
    (_log((SLOW, None), (SLOW, None), advancement="slow"), 2),
    (_log((STANDARD, None), (STANDARD, "standard"), advancement="standard"), 0),
])
def test_each_chronicle_is_checked_at_its_own_speed(conn, log, slow):
    result = chronicle.validate_chronicle_log(log, conn)
    assert result["issues"] == []
    assert result["derived"]["slow_chronicles"] == slow
    assert result["derived"]["advancement"] == log.get("advancement", "standard")


def test_a_warning_names_the_field_that_would_explain_it(conn):
    result = chronicle.validate_chronicle_log(_log((STANDARD, None), (SLOW, None)), conn)
    assert [(i["code"], i["chronicle"]) for i in result["issues"]] == [(code, 1) for code in ALL]
    assert all("`advancement: slow` on this chronicle" in i["message"] for i in result["issues"])

    # Reputation of 4 is no less than the 2 expected, so it isn't a finding.
    result = chronicle.validate_chronicle_log(_log((STANDARD, None), advancement="slow"), conn)
    assert [i["code"] for i in result["issues"]] == [code for code in ALL if code != "low_reputation"]
    assert all("`advancement: standard` on this chronicle" in i["message"] for i in result["issues"])


@pytest.mark.parametrize("awarded", [(3, 4, 8, 11.2), (4, 2, 4, 5.6)])
def test_another_slip_is_not_explained_by_the_speed(conn, awarded):
    """3 XP fits neither speed; full XP with half of the rest isn't slow advancement."""
    issues = chronicle.validate_chronicle_log(_log((awarded, None)), conn)["issues"]
    assert issues and not any("`advancement" in i["message"] for i in issues)


def test_the_sheet_marks_a_chronicle_unlike_the_rest(tmp_path):
    def printed(log):
        chronicle_sheet.render_chronicle_sheet(log, str(tmp_path / "log.html"))
        return (tmp_path / "log.html").read_text(encoding="utf-8")

    html = printed(_log((STANDARD, None), (SLOW, "slow")))
    assert (html.count(">SLOW<"), html.count("Slow advancement")) == (1, 1)
    html = printed(_log((SLOW, None), (STANDARD, "standard"), advancement="slow"))
    # In the nameplate and on the first chronicle's page.
    assert (html.count(">STANDARD<"), html.count("Standard advancement")) == (1, 1)
    assert (html.count(">SLOW<"), html.count("Slow advancement")) == (0, 2)
