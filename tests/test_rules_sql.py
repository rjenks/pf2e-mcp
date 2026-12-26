"""The read-only SQL escape hatch.

The guards matter more than the happy path here: this tool exists so that an
agent hitting an unforeseen gap stays inside the MCP instead of opening the
database directly, which only works if it is safe to hand a model.
"""

from __future__ import annotations

import asyncio
import hashlib
import json

import pytest

from pf2e_mcp import paths
from pf2e_mcp.server import rules_tools
from pf2e_mcp.server.app import mcp


@pytest.fixture(autouse=True)
def _needs_db() -> None:
    if not paths.db_path().exists():
        pytest.skip("No rules database; run the ingestion first.")


def test_schema_lists_tables_without_a_query() -> None:
    """`schema=True` is the discovery step, so it must not need valid SQL."""
    result = rules_tools.rules_sql(schema=True)
    tables = {entry["table"] for entry in result["schema"]}
    assert {"entries", "class_progression", "prerequisites"} <= tables
    entries = next(e for e in result["schema"] if e["table"] == "entries")
    assert {"name", "type", "raw_json"} <= {c["name"] for c in entries["columns"]}
    assert entries["rows"] > 0


def test_select_returns_rows_and_columns() -> None:
    result = rules_tools.rules_sql(
        "select name, level from entries where type = ? and name = ?",
        params=["feat", "Dazing Blow"],
    )
    assert result["columns"] == ["name", "level"]
    assert result["rows"] == [{"name": "Dazing Blow", "level": 6}]
    assert result["truncated"] is False


@pytest.mark.parametrize(
    "sql",
    [
        "delete from entries",
        "drop table entries",
        "  /* sneaky */ update entries set name = 'x'",
        "-- select 1\ndelete from entries",
        "insert into entries (id) values ('x')",
    ],
)
def test_writes_are_refused(sql: str) -> None:
    """Comments must not disguise the leading verb."""
    assert "Only SELECT/WITH" in rules_tools.rules_sql(sql)["error"]


def test_second_statement_is_refused() -> None:
    """Silently running only the first half would be worse than an error."""
    result = rules_tools.rules_sql("select 1; drop table entries")
    assert "single statement" in result["error"]


def test_trailing_semicolon_is_fine() -> None:
    assert rules_tools.rules_sql("select 1 as n;")["rows"] == [{"n": 1}]


def test_with_clause_is_allowed() -> None:
    result = rules_tools.rules_sql(
        "with f as (select name from entries where type = 'feat' limit 3) select * from f"
    )
    assert result["row_count"] == 3


def test_limit_flags_that_more_matched() -> None:
    result = rules_tools.rules_sql("select name from entries where type = 'feat'", limit=5)
    assert result["row_count"] == 5
    assert result["truncated"] is True


def test_oversized_cells_are_clipped_and_named() -> None:
    """`raw_json` is whole Foundry documents; unclipped it would swamp a caller."""
    result = rules_tools.rules_sql(
        "select raw_json from entries where type = 'feat' limit 1", max_cell=100
    )
    assert result["truncated_cells"] == ["raw_json"]
    assert len(result["rows"][0]["raw_json"]) <= 100 + len("... [truncated]")


def test_empty_query_points_at_schema() -> None:
    assert "schema=True" in rules_tools.rules_sql("")["error"]


def test_sql_error_is_reported_not_raised() -> None:
    result = rules_tools.rules_sql("select nope from entries")
    assert "SQL error" in result["error"]


def test_runaway_query_is_aborted_at_the_documented_step_budget(monkeypatch) -> None:
    """The progress handler fires once every `_SQL_PROGRESS_INTERVAL` real VM
    instructions, not once per instruction -- counting invocations as if each
    were a single step (the original bug) made the effective budget 10,000x
    looser than `_SQL_VM_STEPS` documents.

    Chosen to actually discriminate the two: a ~5,000-row recursive CTE runs
    ~85,000 real VM instructions (measured directly against sqlite3, ~17 per
    row for this shape of query) -- past the fixed budget (5,000 steps, i.e.
    ~5,100 real instructions at this interval) but nowhere near the old
    buggy one (5,000 *invocations* at a 100-instruction interval, i.e.
    500,000 real instructions). Confirmed against the pre-fix accounting
    that this exact query completes instead of aborting there, so this test
    would have failed before the fix, not just after it."""
    monkeypatch.setattr(rules_tools, "_SQL_VM_STEPS", 5_000)
    monkeypatch.setattr(rules_tools, "_SQL_PROGRESS_INTERVAL", 100)
    result = rules_tools.rules_sql(
        "with recursive counter(n) as "
        "(select 1 union all select n + 1 from counter where n < 5000) "
        "select count(*) from counter"
    )
    assert "too much work" in result["error"]


def _call(**arguments) -> dict:
    """Through the MCP app, so an exception or a result that can't be
    serialized fails the test as it would fail a client."""
    return asyncio.run(mcp.call_tool("rules_sql", arguments)).structured_content


@pytest.mark.parametrize(
    "sql",
    [
        "with a as (select 1) delete from entries",
        "with a as (select 1) delete from entries returning id",
        "with a as (select 'x' as i) insert into meta select i, i from a",
        "with a as (select 1) update entries set name = 'x'",
        "with a as (select 1) insert into entries_fts(entries_fts) values ('rebuild')",
    ],
)
def test_a_write_behind_a_cte_is_refused_and_changes_nothing(sql: str) -> None:
    """The leading keyword is WITH, so only the connection stands in the way."""
    before = hashlib.sha256(paths.db_path().read_bytes()).digest()
    assert "can only read" in _call(sql=sql)["error"]
    assert hashlib.sha256(paths.db_path().read_bytes()).digest() == before


@pytest.mark.parametrize("verb", ["pragma query_only = off", "attach 'x' as y", "vacuum into 'x'"])
def test_other_statements_are_refused(verb: str) -> None:
    assert "Only SELECT/WITH" in _call(sql=verb)["error"]


@pytest.mark.parametrize("name", ["load_extension('x')", "readfile('x')", "writefile('x', 'y')"])
def test_functions_that_reach_files_are_unavailable(name: str) -> None:
    assert "SQL error" in _call(sql=f"select {name}")["error"]


def test_the_database_path_is_not_given_away() -> None:
    result = _call(sql="select * from pragma_database_list")
    assert "can only read" in result["error"]
    assert str(paths.db_path()) not in json.dumps(result)


def test_table_describing_pragmas_and_full_text_search_still_work() -> None:
    columns = _call(sql="select name from pragma_table_info('entries')")["rows"]
    assert {"name": "raw_json"} in columns
    found = _call(sql="select name from entries_fts where entries_fts match 'grapple'", limit=1)
    assert found["row_count"] == 1


@pytest.mark.parametrize(
    ("sql", "value"),
    [
        ("select ';' as v", ";"),
        ("select 'a--b' as v", "a--b"),
        ("select 'it''s; /* here' as v", "it's; /* here"),
        ("/* one; two */ select 1 as v; -- done;", 1),
    ],
)
def test_semicolons_and_comment_marks_inside_quotes_are_text(sql: str, value: object) -> None:
    assert _call(sql=sql)["rows"] == [{"v": value}]


@pytest.mark.parametrize("sql", ["select '--'; drop table entries", "select '/*'; select 2; --*/"])
def test_quotes_do_not_hide_a_second_statement(sql: str) -> None:
    assert "single statement" in _call(sql=sql)["error"]


@pytest.mark.parametrize(
    "sql",
    [
        "select randomblob(300000000)",
        "select length(randomblob(300000000))",
        "select group_concat(raw_json) from entries",
        "with recursive c(s) as (select 'x' union all select s || s from c) select s from c",
    ],
)
def test_a_huge_value_is_refused_before_it_is_built(sql: str) -> None:
    """`max_cell` clips what is returned; by then SQLite has allocated it."""
    assert "longer than" in _call(sql=sql)["error"]


def test_a_huge_limit_stops_at_the_result_cap_and_says_so() -> None:
    result = _call(sql="select * from entries", limit=10**30, max_cell=10**30)
    assert result["truncated"] is True
    assert "too large" in result["note"]
    assert 0 < result["row_count"] == len(result["rows"])
    assert len(json.dumps(result["rows"])) < 1.1 * rules_tools._SQL_MAX_RESULT


@pytest.mark.parametrize("argument", ["limit", "max_cell"])
def test_negative_caps_are_refused(argument: str) -> None:
    """A negative slice would drop rows or characters from the end, silently."""
    assert "negative" in _call(sql="select name from entries", **{argument: -5})["error"]


@pytest.mark.parametrize("params", [[], [1, 2], [[1]], [{"a": 1}], [10**30]])
def test_unusable_params_are_reported_not_raised(params: list) -> None:
    assert "SQL error" in _call(sql="select ?", params=params)["error"]


def test_blobs_come_back_as_hexadecimal_and_are_clipped() -> None:
    assert _call(sql="select x'00ff' as b")["rows"] == [{"b": "00ff"}]
    assert _call(sql="select randomblob(5000) as b")["truncated_cells"] == ["b"]


def test_repeated_column_names_keep_every_column() -> None:
    result = _call(sql="select 1 as name, 2 as name, 3 as name")
    assert result["columns"] == ["name", "name_2", "name_3"]
    assert result["rows"] == [{"name": 1, "name_2": 2, "name_3": 3}]


def test_errors_do_not_echo_a_whole_statement() -> None:
    assert len(_call(sql="select " + "z" * 40_000)["error"]) < 400
    assert "too large" in _call(sql="select " + "z" * 60_000)["error"]


def test_slow_instructions_are_stopped_by_time(monkeypatch) -> None:
    """Each LIKE here is one instruction, so the step budget would allow hours."""
    monkeypatch.setattr(rules_tools, "_SQL_SECONDS", 0.2)
    monkeypatch.setattr(rules_tools, "_SQL_VM_STEPS", 10**12)
    result = _call(
        sql="select count(*) from entries a, entries b where a.raw_json like '%' || b.name || '%zz%'"
    )
    assert "too much work" in result["error"]


def test_archetype_additional_feats_wrestler() -> None:
    """The Archetypes journal's "Additional Feats" paragraph is ingested."""
    result = rules_tools.rules_sql(
        "select feat_name, level from archetype_additional_feats where archetype = ? order by level, feat_name",
        params=["Wrestler"],
    )
    assert [(r["feat_name"], r["level"]) for r in result["rows"]] == [
        ("Combat Grab", 4),
        ("Crushing Grab", 4),
        ("Snagging Strike", 4),
        ("Whirling Throw", 8),
        ("Godbreaker", 20),
    ]


def test_archetype_additional_feats_all_resolve_to_entries() -> None:
    result = rules_tools.rules_sql(
        "select count(*) as n, "
        "sum(feat_id not in (select id from entries)) as dangling "
        "from archetype_additional_feats"
    )
    row = result["rows"][0]
    assert row["n"] > 50
    assert row["dangling"] == 0
