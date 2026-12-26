"""rules_search_aon passes through the Pathfinder Society rating that Archives
of Nethys records, which the rarity heuristic in server/pfs.py cannot know."""

from __future__ import annotations

import httpx
import pytest

from pf2e_mcp.server import pfs, rules_tools

# As the AoN index returned them: the same feat, rated per printing, and a
# search result with no rating.
_HITS = [
    {
        "_id": "feat-1399",
        "_source": {
            "name": "Defy the Darkness",
            "type": "Feat",
            "rarity": "common",
            "pfs": "Limited",
            "primary_source": "Advanced Player's Guide",
            "url": "/Feats.aspx?ID=1399",
        },
    },
    {
        "_id": "feat-4395",
        "_source": {
            "name": "Defy the Darkness",
            "type": "Feat",
            "rarity": "common",
            "pfs": "Standard",
            "primary_source": "Player Core",
            "url": "/Feats.aspx?ID=4395",
        },
    },
    {"_id": "trait-811", "_source": {"name": "Champion", "type": "Trait", "rarity": "common"}},
]


@pytest.fixture
def aon(monkeypatch):
    def post(url, **kwargs):
        return httpx.Response(200, json={"hits": {"hits": _HITS}}, request=httpx.Request("POST", url))

    monkeypatch.setattr(rules_tools.httpx, "post", post)


def test_each_printing_keeps_its_own_rating(aon):
    results = rules_tools.rules_search_aon("Defy the Darkness")
    ratings = {r["source_book"]: r["pfs"] for r in results if r["name"] == "Defy the Darkness"}
    assert ratings == {"Advanced Player's Guide": "Limited", "Player Core": "Standard"}


def test_an_entry_without_a_rating_says_so(aon):
    assert rules_tools.rules_search_aon("Champion")[-1]["pfs"] is None


@pytest.mark.parametrize("rarity", ["uncommon", "rare", "unique"])
def test_a_rarity_guess_points_at_the_actual_rating(rarity):
    assert "rules_search_aon" in pfs.pfs_status("Anything", rarity, {})["note"]
