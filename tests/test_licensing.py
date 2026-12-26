"""Which licence an entry is reported under comes from the entry, not from
whether it belongs to the Remaster (issue #21).

Rage of Elements is the case that separates the two: Remaster rules, published
under the OGL. Its copyright notice on Archives of Nethys
(https://2e.aonprd.com/Licenses.aspx) carries the OGL chain back to the Core
Rulebook.
"""

from __future__ import annotations

import json

import pytest

from pf2e_mcp.server import licensing, rules_tools, sheet

ROE = "Pathfinder Rage of Elements"


def _raw(license: str | None, *, details: bool = False) -> dict:
    publication = {"title": "A Book", "license": license}
    return {"system": {"details": {"publication": publication}} if details else {"publication": publication}}


@pytest.mark.parametrize("license, remaster, regime", [
    ("OGL", 1, "OGL 1.0a"),
    ("ORC", 0, "ORC License"),
    ("OGL", None, "OGL 1.0a"),
    # No licence named: the publication line is the only evidence left.
    (None, 1, "ORC License"),
    (None, 0, "OGL 1.0a"),
    (None, None, "unknown"),
])
def test_the_entrys_own_licence_outranks_is_remaster(license, remaster, regime):
    assert licensing.content_regime(_raw(license), remaster) == regime
    assert licensing.content_regime(json.dumps(_raw(license)), remaster) == regime


def test_a_hazards_licence_is_read_from_its_details():
    assert licensing.content_regime(_raw("OGL", details=True)) == "OGL 1.0a"


@pytest.mark.parametrize("raw", [None, {}, {"system": None}, {"text": {"content": "a journal page"}}])
def test_an_entry_without_publication_data_is_unknown(raw):
    assert licensing.content_regime(raw) == "unknown"


def test_every_ingested_licence_is_reported_as_tagged(conn):
    wrong = [
        row["name"]
        for row in conn.execute(
            "SELECT name, raw_json, is_remaster, COALESCE("
            " json_extract(raw_json, '$.system.publication.license'),"
            " json_extract(raw_json, '$.system.details.publication.license')) AS license FROM entries"
        )
        if row["license"]
        and licensing.content_regime(row["raw_json"], row["is_remaster"])
        != {"OGL": "OGL 1.0a", "ORC": "ORC License"}.get(row["license"])
    ]
    assert wrong == []


def test_rules_tools_report_a_remaster_book_published_under_the_ogl(conn):
    entry_id = conn.execute("SELECT id FROM entries WHERE pack = 'classes' AND name = 'Kineticist'").fetchone()["id"]
    entry = rules_tools.rules_get_entry(id=entry_id)
    assert entry["source_book"] == ROE
    assert entry["is_remaster"] is True
    assert entry["license"]["regime"] == "OGL 1.0a"


def _render(tmp_path, **character) -> tuple[dict, str]:
    out = tmp_path / "sheet.html"
    summary = sheet.render_character_sheet({
        "name": "Licence Tester", "class": "Kineticist", "ancestry": "Human", "level": 1,
        "abilities": {"str": 10, "dex": 14, "con": 18, "int": 10, "wis": 12, "cha": 10},
        "proficiencies": {}, "feats": [], **character,
    }, str(out), level=1)
    return summary["licensing"], out.read_text(encoding="utf-8")


def test_the_sheet_credits_an_ogl_book_under_the_ogl(conn, tmp_path):
    credited, html = _render(tmp_path)
    assert ROE in credited["ogl_sources"]
    assert ROE not in credited["orc_sources"]
    # Quoting OGL text obliges the sheet to carry the licence itself.
    assert "Open Game License Version 1.0a</h4>" in html


@pytest.mark.parametrize("license, licence, term", [
    ("OGL", "Open Game License", "Product Identity"),
    ("ORC", "ORC License", "Reserved Material"),
])
def test_the_deity_note_names_the_deitys_own_licence(conn, tmp_path, license, licence, term):
    deity = conn.execute(
        "SELECT name FROM entries WHERE pack = 'deities' GROUP BY name HAVING COUNT(*) = 1 "
        "AND MAX(json_extract(raw_json, '$.system.publication.license')) = ? ORDER BY name LIMIT 1",
        (license,),
    ).fetchone()["name"]
    _, html = _render(tmp_path, deity=deity)
    assert f"<strong>{term}.</strong>" in html
    assert f"not as an exercise of the {licence}." in html
