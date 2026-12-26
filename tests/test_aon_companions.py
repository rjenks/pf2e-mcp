"""Animal companion types come from rules_search_aon's `type` filter: the
foundryvtt/pf2e packs have no entries for them."""

from __future__ import annotations

import httpx
import pytest

from pf2e_mcp.server import rules_tools

# As the AoN index returned them for "Wolf": both printings of the companion.
_HITS = [
    {
        "_id": "animal-companion-83",
        "_source": {
            "name": "Wolf",
            "type": "Animal Companion",
            "primary_source_raw": "Player Core pg. 210",
            "legacy_id": ["animal-companion-8"],
        },
    },
    {
        "_id": "animal-companion-8",
        "_source": {
            "name": "Wolf",
            "type": "Animal Companion",
            "primary_source_raw": "Core Rulebook pg. 216",
            "remaster_id": ["animal-companion-83"],
        },
    },
]


@pytest.fixture
def sent(monkeypatch):
    """The request bodies sent to AoN."""
    bodies = []

    def post(url, **kwargs):
        bodies.append(kwargs["json"])
        return httpx.Response(200, json={"hits": {"hits": _HITS}}, request=httpx.Request("POST", url))

    monkeypatch.setattr(rules_tools.httpx, "post", post)
    return bodies


def test_a_type_narrows_the_search(sent):
    rules_tools.rules_search_aon("Wolf", type="Animal Companion")
    query = sent[0]["query"]["bool"]
    assert query["filter"] == [{"term": {"type": "Animal Companion"}}]
    assert query["must"][0]["multi_match"]["query"] == "Wolf"
    assert "sort" not in sent[0]  # best match first


def test_a_type_alone_lists_its_entries_by_name(sent):
    rules_tools.rules_search_aon(type="Animal Companion", limit=200, max_chars=0)
    assert sent[0]["query"]["bool"]["must"] == [{"match_all": {}}]
    assert sent[0]["sort"] == [{"name.keyword": "asc"}]
    assert sent[0]["size"] == 200


def test_a_search_without_a_type_is_unfiltered(sent):
    rules_tools.rules_search_aon("Wolf")
    assert list(sent[0]["query"]) == ["multi_match"]


def test_a_legacy_printing_names_its_replacement(sent):
    results = rules_tools.rules_search_aon("Wolf", type="Animal Companion")
    assert {r["source_book"]: r["replaced_by"] for r in results} == {
        "Player Core pg. 210": [],
        "Core Rulebook pg. 216": ["animal-companion-83"],
    }
