"""Fleet's own +5 Speed is read from its rule element.

tests/test_speeds.py has every other Speed (#94).

Before that, a character with Fleet printed base ancestry Speed only --
25 ft for an Orc, not the 30 ft Fleet's own text promises -- with nothing on
the sheet to say the number was short.
"""

from __future__ import annotations

from pf2e_mcp.server import character_replay


# ------------------------------------------------------------------ replay

def _document(feat_slug: str | None) -> dict:
    choices = [{"slot": "generalFeat", "pick": feat_slug}] if feat_slug else []
    return {
        "schemaVersion": 1,
        "identity": {"name": "Runner", "currentLevel": 7},
        "build": {"ancestry": "orc", "background": "acolyte", "class": "fighter",
                  "heritage": None},
        "plan": [{"level": 1}, {"level": 7, "choices": choices}],
    }


def test_fleet_raises_the_replayed_speed(conn):
    with_fleet = character_replay.at_level(_document("fleet"), 7, conn)
    without_fleet = character_replay.at_level(_document(None), 7, conn)
    assert with_fleet["attributes"]["speed"] == without_fleet["attributes"]["speed"] + 5


def test_fleet_and_a_worn_item_both_apply(conn):
    """Fleet (feat, untyped) and Boots of Bounding (item, item-type) are
    different bonus types -- both should land on the same total."""
    document = {
        "schemaVersion": 1,
        "identity": {"name": "Runner", "currentLevel": 7},
        "build": {"ancestry": "orc", "background": "acolyte", "class": "fighter",
                  "heritage": None},
        "plan": [{"level": 1}, {"level": 7,
                  "choices": [{"slot": "generalFeat", "pick": "fleet"}]}],
        "gear": {"carried": [{"item": "boots-of-bounding", "invested": True}]},
    }
    state = character_replay.at_level(document, 7, conn)
    base = character_replay.at_level(
        {**document, "gear": {"carried": []},
         "plan": [{"level": 1}, {"level": 7}]},
        7, conn,
    )
    assert state["attributes"]["speed"] == base["attributes"]["speed"] + 10
