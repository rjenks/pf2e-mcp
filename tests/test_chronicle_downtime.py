"""Pathfinder Society downtime: a history, never a balance, and what it pays.

The Guide to Organized Play: "Downtime is spent after each Chronicle is applied,
or it is lost. Downtime cannot be saved up (accrued)." Expected values here are
from Guide version 8.01 (21 August 2026), "After the Adventure > Downtime".
"""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import chronicle, chronicle_sheet, pfs_tools


def _log(*downtime: float | None) -> dict:
    """A well-formed log with one chronicle per given `downtimeDays`."""
    return {
        "schemaVersion": chronicle.SCHEMA_VERSION,
        "character": "Test Subject",
        "chronicles": [
            {
                "adventure": f"1-0{i + 1}",
                "characterLevel": 1,
                "xp": {"start": 4 * i, "gained": 4, "end": 4 * i + 4},
                "currency": {"start": 15, "gained": 0, "spent": 0, "end": 15},
                "downtimeDays": days,
            }
            for i, days in enumerate(downtime)
        ],
    }


# ------------------------------------------------------- not a balance


def test_downtime_is_reported_as_history_and_last_unit(conn):
    derived = chronicle.validate_chronicle_log(_log(8, 4), conn)["derived"]
    assert "downtime_days" not in derived
    assert derived["downtime_days_granted"] == 12
    assert derived["downtime_days_last_unit"] == 4
    assert "cannot be accrued" in derived["downtime_note"]


@pytest.mark.parametrize(
    "days, unit", [(8, 8), (24, 8), (20, 4), (0, 0), (None, None)]
)
def test_the_last_unit_is_never_more_than_eight_days(conn, days, unit):
    derived = chronicle.validate_chronicle_log(_log(days), conn)["derived"]
    assert derived["downtime_days_last_unit"] == unit


def test_no_chronicles_means_no_last_unit(conn):
    derived = chronicle.validate_chronicle_log(_log(), conn)["derived"]
    assert derived["downtime_days_last_unit"] is None


def test_the_printed_record_does_not_show_a_total(conn, tmp_path):
    out = tmp_path / "record.html"
    chronicle_sheet.render_chronicle_sheet(_log(8, 4), str(out))
    html = re.sub(r"\s+", " ", out.read_text(encoding="utf-8"))
    assert "last unit 4 downtime days &middot; not accruable" in html
    assert "12 downtime days" not in html
    assert "downtime days earned" not in html


def test_nothing_a_client_reads_calls_downtime_a_balance():
    texts = [
        json.dumps(pfs_tools.chronicle_schema()),
        pfs_tools.validate_chronicle.__doc__,
        chronicle_sheet.render_chronicle_sheet.__doc__,
    ]
    for text in texts:
        assert "downtime banked" not in re.sub(r"\s+", " ", text)
        assert "running total is derivable" not in text


# --------------------------------------------------------- Earn Income


def _cp(cell: str) -> int:
    return sum(
        int(n) * {"cp": 1, "sp": 10, "gp": 100}[unit]
        for n, unit in re.findall(r"(\d+) (cp|sp|gp)", cell)
    )


@pytest.fixture(scope="module")
def income_earned(conn) -> dict[int, list[int]]:
    """Player Core's per-day Income Earned table: task level -> copper values."""
    (text,) = conn.execute(
        "SELECT description FROM entries WHERE name = 'Earn Income' "
        "AND description LIKE '%Income Earned%'"
    ).fetchone()
    rows = re.findall(r"<tr><td>(\d+)</td>(.*?)</tr>", text)
    return {
        int(level): [_cp(c) for c in re.findall(r"<td>(.*?)</td>", cells)]
        for level, cells in rows
    }


@pytest.mark.parametrize("adventure_type, days", [("scenario", 8), ("quest2", 4), ("quest", 2)])
@pytest.mark.parametrize("level", range(1, 17))
def test_the_payout_is_player_cores_at_task_level_minus_two(
    income_earned, level, adventure_type, days
):
    """The Guide's table is Player Core's daily income times the days in the
    unit, at task level = character level - 2, so the two check each other."""
    task = income_earned[max(0, level - 2)]
    crit = income_earned[max(3, level + 1) - 2]
    for column, rank in enumerate(chronicle.EARN_INCOME_RANKS, start=1):
        result = pfs_tools.earn_income(level, rank, adventure_type)
        assert result["checks"] == 1
        assert result["unit_days"] == days
        assert result["failure_cp"] == task[0] * days
        assert result["success_cp"] == task[column] * days
        assert result["critical_success_cp"] == crit[column] * days
        assert result["critical_failure_cp"] == 0


def test_the_dcs_are_the_guides():
    dcs = [pfs_tools.earn_income(level)["dc"] for level in range(1, 17)]
    assert dcs == [14, 14, 15, 16, 18, 19, 20, 22, 23, 24, 26, 27, 28, 30, 31, 32]


def test_the_skills_are_named():
    assert pfs_tools.earn_income(1)["skills"] == "Crafting, Performance, or a Lore skill"


def test_a_bounty_gets_no_check():
    result = pfs_tools.earn_income(1, adventure_type="bounty")
    assert result["checks"] == 0
    assert result["downtime_days"] == 0


@pytest.mark.parametrize(
    "days, units", [(1, [1]), (4, [4]), (8, [8]), (20, [8, 8, 4]), (24, [8, 8, 8])]
)
def test_one_check_per_unit_of_up_to_eight_days(days, units):
    result = pfs_tools.earn_income(5, downtime_days=days)
    assert result["units"] == units
    assert result["checks"] == len(units)


@pytest.mark.parametrize("level", [-1, 0, 17, 18, 20])
def test_levels_the_guide_does_not_cover_raise(level):
    """The 17th row has no DC or failure value: it is only a critical success."""
    with pytest.raises(ValueError, match="1-16"):
        pfs_tools.earn_income(level)


@pytest.mark.parametrize("rank", ["untrained", "Expert", ""])
def test_an_unknown_rank_raises_instead_of_paying_the_expert_amount(rank):
    with pytest.raises(ValueError, match="proficiency"):
        pfs_tools.earn_income(5, rank)
