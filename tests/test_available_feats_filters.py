"""Browsing one archetype's feats (#27), and which feats the browse leaves out
because the character has them already."""

from __future__ import annotations

import pytest

from pf2e_mcp.ingestion import build
from pf2e_mcp.server import additional_feats, build_tools


def _character(cls: str, level: int, *feats: tuple[str, int], **extra) -> dict:
    return {
        "name": "Test",
        "class": cls,
        "level": level,
        "abilities": {"str": 18, "dex": 16, "con": 14, "int": 14, "wis": 14, "cha": 14},
        "proficiencies": {"athletics": 4, "medicine": 4},
        "feats": [[name, None, "Class Feat", at] for name, at in feats],
        **extra,
    }


def _browse(character: dict, category: str = "archetype", **filters) -> dict[str, tuple[str, dict]]:
    """{feat: (bucket, entry)}."""
    result = build_tools.list_available_feats(character, category, **filters)
    assert "error" not in result
    return {e["name"]: (bucket, e) for bucket in ("available", "unconfirmed") for e in result[bucket]}


@pytest.fixture
def own_feats(conn):
    if not additional_feats.own_feats(conn):
        pytest.skip("Database predates archetype_feats")


@pytest.mark.parametrize("name", ["Wrestler", "wrestler dedication", "wrestler-dedication"])
def test_one_archetype_is_its_own_feats_and_its_additional_feats(conn, name):
    if not additional_feats.listings(conn):
        pytest.skip("Database predates archetype_additional_feats.dedication_id")
    character = _character("Cleric", 6, ("Wrestler Dedication", 2), ("Medic Dedication", 4))
    found = _browse(character, archetype=name)
    assert set(found) == {
        "Clinch Strike", "Combat Grab", "Crushing Grab", "Disengaging Twist", "Elbow Breaker",
        "Snagging Strike", "Suplex",
    }
    assert found["Combat Grab"][1]["additional_feat_of"] == [{"archetype": "Wrestler", "level": 4}]
    assert "Doctor's Visitation" in _browse(character)


def test_a_feat_behind_another_archetype_feat_is_in_the_archetype(conn):
    character = _character("Ranger", 8, ("Fighter Dedication", 2), ("Basic Maneuver", 4))
    found = _browse(character, archetype="Fighter")
    assert "Advanced Maneuver" in found  # names only Basic Maneuver
    assert "Rogue Dedication" not in found


def test_an_archetype_not_yet_joined_offers_its_dedication(conn):
    assert set(_browse(_character("Cleric", 4), archetype="Wrestler")) == {"Wrestler Dedication"}


def test_a_feat_that_states_no_dedication_is_placed_by_its_page(own_feats):
    legionnaire = _character(
        "Fighter", 10, ("Golden Legionnaire Dedication", 2),
        proficiencies={"martial": 4}, specials=["Reactive Strike"],
    )
    assert "Crack Retort" in _browse(legionnaire, archetype="Golden Legionnaire")
    # An artifact's archetype has no dedication.
    assert set(_browse(_character("Cleric", 4), archetype="Gelid Shard")) == {"First Frost", "Snowcaster"}


def test_every_archetype_feat_belongs_to_a_named_archetype(conn, own_feats):
    """One legacy feat names a dedication that no longer exists."""
    own = {r["feat_id"] for r in additional_feats.own_feats(conn)}
    rows = conn.execute(
        "SELECT id, name, traits FROM entries WHERE pack = 'feats' AND traits LIKE '%\"archetype\"%' "
        "AND traits NOT LIKE '%\"dedication\"%'"
    ).fetchall()
    unplaced = [
        r["name"] for r in rows if r["id"] not in own and not build_tools._dedications_behind(conn, dict(r))
    ]
    assert unplaced == ["Signifer Armor Expertise"]


def test_an_unknown_archetype_is_an_error_with_near_matches(conn):
    result = build_tools.list_available_feats(_character("Cleric", 4), "archetype", archetype="Wrestlr")
    assert result == {"error": "No archetype named 'Wrestlr'. Did you mean Wrestler?"}
    assert "error" in build_tools.list_available_feats(_character("Cleric", 4), "archetype", archetype="")
    assert "error" in build_tools.list_available_feats(_character("Cleric", 4), "class", archetype="Wrestler")


def test_a_legacy_archetype_says_why_it_is_empty(conn):
    character = _character("Cleric", 4)
    result = build_tools.list_available_feats(character, "archetype", archetype="Loremaster")
    assert "include_legacy=True" in result["note"]
    result = build_tools.list_available_feats(
        character, "archetype", archetype="Loremaster", include_legacy=True
    )
    assert "note" not in result


@pytest.mark.parametrize(
    "character, category, feat",
    [
        (_character("Fighter", 1), "general", "Shield Block"),
        (_character("Fighter", 1, specials=["Shield Block"]), "general", "Shield Block"),
        (_character("Cleric", 1, specials=["Warpriest"]), "general", "Shield Block"),  # in the text only
        (_character("Wizard", 2, background="Field Medic"), "skill", "Battle Medicine"),
    ],
)
def test_a_granted_feat_is_not_offered(conn, character, category, feat):
    assert feat not in _browse(character, category)
    assert feat in _browse(_character("Wizard", 2), category)


def test_a_feature_given_up_does_not_hide_its_feat(conn):
    """ "You don't gain Shield Block as a class feature" (Warrior of Legend)."""
    assert "Shield Block" in _browse(_character("Fighter", 2, specials=["Warrior of Legend"]), "general")


def test_a_feature_does_not_hide_the_different_feat_of_its_name(conn):
    """Rogues gain Surprise Attack, which is also an assassin feat (#115)."""
    assert "Surprise Attack" in _browse(_character("Rogue", 4, ("Assassin Dedication", 2)))


@pytest.mark.parametrize(
    "character",
    [
        _character("Wizard", 4, ("Assurance (Athletics)", 2)),
        _character("Wizard", 4, background="Aeronaut"),  # "You gain the Assurance feat with Piloting Lore"
    ],
)
def test_a_repeatable_feat_stays_with_its_own_terms(conn, character):
    bucket, entry = _browse(character, "skill")["Assurance"]
    assert bucket == "unconfirmed"
    assert "choose a different skill" in entry["checks"][-1]["raw_text"]


def test_a_feat_taken_as_often_as_it_allows_is_left_out(conn):
    once = _character("Commander", 10, ("Officer's Education", 1))
    twice = _character("Commander", 10, ("Officer's Education", 1), ("Officer's Education", 2))
    assert "Officer's Education" in _browse(once, "class")
    assert "Officer's Education" not in _browse(twice, "class")
    assert not [e for e in build_tools.validate_build(twice)["errors"] if "Duplicate feat" in e]


def test_both_ways_a_page_shows_its_own_feats_are_read():
    item = "Compendium.pf2e.feats-srd.Item."
    page = (
        f"<p><strong>Additional Feats:</strong> <strong>4th</strong> @UUID[{item}listed]{{Listed}}</p>"
        f'<h2>@UUID[{item}heading]{{Heading}} <span>Feat 2</span></h2><p>@Embed[{item}heading inline]</p>'
        f"<p>@Embed[{item}embed inline header=true traits=true publication=true]</p>"
        f"<p>@Embed[{item}first inline header=true journalLink=false]</p>"
        f"<p>@Embed[{item}text inline hr=false]</p>"
        "<p>@Embed[Compendium.pf2e.classfeatures.Item.feature inline header=true]</p>"
    )
    assert build._FEAT_HEADING_RE.findall(page) == ["heading", "embed", "first"]


@pytest.mark.parametrize("archetype", ["Archer", "Beastmaster", "Vampire", "Gelid Shard", "Cathartic Mage"])
def test_an_archetype_has_its_feats_whichever_way_its_page_shows_them(conn, own_feats, archetype):
    count = conn.execute("SELECT COUNT(*) FROM archetype_feats WHERE archetype = ?", (archetype,)).fetchone()[0]
    assert count >= 4
