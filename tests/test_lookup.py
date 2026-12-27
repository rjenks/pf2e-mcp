"""A name or slug means the same entry to every tool, and names are found by their words (#143)."""

from __future__ import annotations

import pytest

from pf2e_mcp.server import build_tools, character_import, character_replay, lookup, pfs_tools, rules_tools

GLOSSARY = "bestiary-ability-glossary-srd"
FIGHTER = {"name": "Test Subject", "class": "Fighter", "level": 4, "ancestry": "Human", "feats": [], "proficiencies": {}}


@pytest.mark.parametrize("name, slug, pack, also", [
    ("Shield Block", "shield-block", "feats", {"class-features", GLOSSARY}),
    ("sneak attack", "sneak-attack", "class-features", {GLOSSARY}),
    ("Reactive Strike", "reactive-strike", "feats", {"class-features", "actions", GLOSSARY}),
    ("Augury", "augury", "spells", {"familiar-abilities"}),
    ("Scout", "scout", "backgrounds", {"actions"}),
])
def test_a_name_means_what_a_player_chooses(conn, name, slug, pack, also):
    for asked in ({"name": name}, {"slug": slug}):
        entry = rules_tools.rules_get_entry(**asked)
        assert entry["pack"] == pack
        assert {o["pack"] for o in entry["other_matches"]} == also
        assert all(set(o) == {"id", "name", "pack", "type"} for o in entry["other_matches"])
    for other in entry["other_matches"]:
        for asked in ({"name": name, "pack": other["pack"]}, {"id": other["id"]}):
            found = rules_tools.rules_get_entry(**asked)
            assert found["id"] == other["id"]
            assert entry["id"] in {o["id"] for o in found["other_matches"]}


def test_no_name_leads_to_a_creature_or_familiar_ability_that_a_player_option_shares(conn):
    chosen = lookup.PACK_ORDER[:lookup.PACK_ORDER.index("deities")]
    marks = ",".join("?" for _ in chosen)
    shared = conn.execute(
        f"SELECT name FROM entries GROUP BY name COLLATE NOCASE HAVING COUNT(*) > 1 AND SUM(pack IN ({marks}))", chosen
    ).fetchall()
    assert len(shared) > 200
    assert {lookup.first(conn, "name", row["name"])["pack"] for row in shared} <= set(chosen)


def test_the_remaster_printing_comes_first(conn):
    entry = rules_tools.rules_get_entry(name="keep up the good fight")
    (other,) = entry["other_matches"]
    assert entry["is_remaster"] and other["pack"] == entry["pack"] == "feats"
    assert rules_tools.rules_get_entry(id=other["id"])["is_remaster"] is False


def test_other_matches_is_there_without_any(conn, monkeypatch):
    assert rules_tools.rules_get_entry(name="Fireball")["other_matches"] == []
    monkeypatch.setattr(lookup, "_MAX_OTHERS", 1)
    entry = rules_tools.rules_get_entry(name="Reactive Strike")
    assert len(entry["other_matches"]) == 1 and entry["other_matches_total"] == 3


def test_an_unknown_pack_is_an_error(conn):
    assert "Did you mean feats?" in rules_tools.rules_get_entry(name="Shield Block", pack="feat")["error"]
    (only,) = rules_tools.rules_search("Shield Block", pack="feat")
    assert "Did you mean feats?" in only["note"]
    assert rules_tools.rules_get_entry(name="Shield Block", pack="spells") is None


def test_the_other_lookups_agree(conn):
    assert character_replay._entry(conn, "scout")["pack"] == "backgrounds"
    assert character_import._describe_unresolved(conn, "Augury") == "'Augury' (exists as spells)"


def test_a_feat_named_like_an_action_still_gives_its_feats(conn):
    """The slug alone also finds a background or an action."""
    for row in conn.execute(
        "SELECT f.slug, g.name FROM entries f JOIN item_grants ig ON ig.granter_id = f.id "
        "JOIN entries g ON g.id = ig.granted_id WHERE f.pack = 'feats' AND g.type = 'feat' AND ig.predicate IS NULL "
        "AND EXISTS (SELECT 1 FROM entries o WHERE o.slug = f.slug AND o.pack != 'feats')"
    ):
        assert row["name"] in [feat[0] for feat in character_replay._feat_grants(conn, row["slug"], 1)]


# --------------------------------------------------------------- words


def _names(results: list[dict]) -> list[str]:
    return [r["name"] for r in results if "name" in r]


def test_search_falls_back_to_the_words(conn):
    first, *_, last = rules_tools.rules_search("Minor Healing Potion")
    assert first["name"] == "Healing Potion (Minor)"
    assert "'Minor Healing Potion' as written" in last["note"]
    # The legacy entry meant is named, as it is when the phrase finds it.
    assert "Dread (Lesser)" in rules_tools.rules_search("Lesser Dread")[-1]["note"]
    assert _names(rules_tools.rules_search("Lesser Dread", include_legacy=True))[0] == "Dread (Lesser)"


@pytest.mark.parametrize("query, name", [
    ("Greater Striking", "Striking (Greater)"), ("Moderate Healing Potion", "Healing Potion (Moderate)"),
])
def test_an_item_named_with_the_words_leads_what_mentions_the_phrase(conn, query, name):
    """The phrase is in the text of other entries, so there is no fallback."""
    found = rules_tools.rules_search(query, limit=3)
    assert _names(found)[0] == name and len(_names(found)) == len(set(_names(found))) == 3
    assert not any("as written" in r.get("note", "") for r in found)


def test_an_item_named_with_the_words_is_found_though_only_legacy_text_has_the_phrase(conn):
    assert _names(rules_tools.rules_search("Greater Healing Potion"))[0] == "Healing Potion (Greater)"


def test_the_phrase_is_enough_when_something_has_it(conn):
    found = rules_tools.rules_search("Healing Potion")
    assert found and not any("note" in r for r in found)
    assert rules_tools.rules_explain("off-guard")[0]["name"] == "Off-Guard"


def test_a_topic_falls_back_to_the_words(conn):
    *_, last = rules_tools.rules_explain("guard off")
    assert "as written" in last["note"]


@pytest.mark.parametrize("words", ["Minor Healing Potion", "potion, healing (minor)"])
def test_the_equipment_list_falls_back_to_the_words(conn, words):
    result = build_tools.list_equipment(words)
    assert _names(result["items"]) == ["Healing Potion (Minor)"]
    assert "as written" in result["note"]


def test_the_phrase_alone_decides_whether_words_are_tried(conn):
    """An item that another filter leaves out is no reason to look for others."""
    assert build_tools.list_equipment("Healing Potion (Minor)", item_type="weapon") == {
        "starting_wealth_gp": 15, "items": [],
    }
    assert "note" not in build_tools.list_equipment("healing potion")
    assert "note" not in build_tools.list_equipment("no such words anywhere")


def test_every_other_text_filter_falls_back_too(conn):
    background, note = build_tools.list_backgrounds("medic field")
    assert background["name"] == "Field Medic" and "as written" in note["note"]
    assert _names(build_tools.list_ancestries("dwarf")) == ["Dwarf"]
    if not conn.execute("SELECT 1 FROM pfs_adventures WHERE name = 'The Fey Reclamation'").fetchone():
        pytest.skip("this database has no adventure index")
    found = pfs_tools.find_adventures(query="Reclamation Fey")
    assert _names(found["adventures"]) == ["The Fey Reclamation"] and "as written" in found["note"]
    assert "note" not in pfs_tools.find_adventures(query="Fey Reclamation")


# --------------------------------------------------------------- one feat


def test_a_feat_is_checked_by_id_slug_or_name(conn):
    by_slug = build_tools.check_prerequisite(FIGHTER, "sudden-charge")
    assert by_slug["name"] == "Sudden Charge" and by_slug["status"] == "eligible"
    assert build_tools.check_prerequisite(FIGHTER, by_slug["id"]) == by_slug
    assert build_tools.check_prerequisite(FIGHTER, "sudden charge") == by_slug
    # As a replayed character records it.
    assert build_tools.check_prerequisite(FIGHTER, "Assurance (Medicine)")["name"] == "Assurance"


def test_an_ambiguous_name_says_so(conn):
    both = build_tools.check_prerequisite(FIGHTER, "Spirit Familiar")
    assert "Several feats" in both["error"]
    assert {q["slug"] for q in both["matches"]} == {"spirit-familiar-animist", "spirit-familiar-witch"}
    assert "error" not in build_tools.check_prerequisite(FIGHTER, both["matches"][0]["slug"])

    one = build_tools.check_prerequisite(FIGHTER, "Animal Companion")
    assert one["name"] == "Animal Companion"
    assert "Animal Companion (Ranger)" in _names(one["other_matches"])


def test_a_name_that_is_no_feat_says_what_it_is(conn):
    spell = build_tools.check_prerequisite(FIGHTER, "Fireball")
    assert "not a feat" in spell["error"] and spell["matches"][0]["pack"] == "spells"
    assert "No feat has" in build_tools.check_prerequisite(FIGHTER, "no such feat")["error"]
