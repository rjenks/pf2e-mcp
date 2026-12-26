"""Prerequisites naming an option of a subclass-style choice (#4): 'starlit span
hybrid study', 'thief racket', 'cosmos or flames mystery'.

The option's own name leaves out the kind of choice, or puts it elsewhere, and
a build in progress may not record the choice at all. Either way the feat used
to be dropped as if the character had chosen something else.
"""

from __future__ import annotations

import json

import pytest

from pf2e_mcp.ingestion.prerequisites import PrerequisiteParser
from pf2e_mcp.server import build_tools, character_replay
from pf2e_mcp.server import pf2e_math as m
from pf2e_mcp.subclass_choices import option_key

OPTIONS = {
    "magus-hybrid-study": {"Starlit Span": None, "Twofold Tine": None},
    "rogue-racket": {"Thief": None, "Ruffian": None},
    "druid-order": {"Flame Order": None, "Storm Order": None, "Wave Order": None},
    "bard-muse": {"Warrior": None, "Maestro": None},
    "oracle-mystery": {"Bones": None, "Lore": None},
    "champion-cause": {"Justice": None, "Iniquity": None, "Obedience": None},
    "summoner-eidolon": {"Anger Phantom Eidolon": None, "Beast Eidolon": None},
    "witch-patron": {"Silence in Snow": "primal", "Baba Yaga": "occult"},
    "witch-elementalist-patron": {"Silence in Snow": "primal"},
    "sorcerer-bloodline": {
        "Bloodline: Fey": "primal", "Bloodline: Hag": "occult", "Bloodline: Draconic": "variable",
    },
}


@pytest.fixture(scope="module")
def parse():
    classes = {t.partition("-")[0] for t in OPTIONS}
    parser = PrerequisiteParser({"warrior", "champion's reaction"}, {}, {"classes": classes}, OPTIONS)
    return lambda text: (lambda r: (r["kind"], r["structured"]))(parser.parse(text))


@pytest.mark.parametrize("text, name, tag", [
    ("starlit span hybrid study", "Starlit Span", "magus-hybrid-study"),
    ("Twofold Tine Hybrid Study", "Twofold Tine", "magus-hybrid-study"),
    ("thief racket", "Thief", "rogue-racket"),
    ("Ruffian Rogue", "Ruffian", "rogue-racket"),
    ("warrior muse", "Warrior", "bard-muse"),
    ("storm order", "Storm Order", "druid-order"),
    ("fey bloodline", "Bloodline: Fey", "sorcerer-bloodline"),
    ("occult patron", "Baba Yaga", "witch-patron"),
])
def test_one_option(parse, text, name, tag):
    assert parse(text) == ("named_reference", {"name": name, "choice": tag})


@pytest.mark.parametrize("text, names, tag", [
    ("bones or lore mystery", ["Bones", "Lore"], "oracle-mystery"),
    ("flame storm or wave order", ["Flame Order", "Storm Order", "Wave Order"], "druid-order"),
    ("arcane or primal patron", ["Silence in Snow"], "witch-patron"),
])
def test_a_list_of_options(parse, text, names, tag):
    kind, structured = parse(text)
    assert structured["choice"] == tag
    assert (structured.get("any_of") or [structured["name"]]) == names


def test_options_by_what_they_grant(parse):
    kind, structured = parse("bloodline that grants primal spells")
    fey, draconic = structured["parts"]
    assert kind == "any_of" and fey["structured"]["name"] == "Bloodline: Fey"
    # Its tradition is a further choice, so a draconic bloodline is unconfirmed.
    assert draconic["kind"] == "all_of"
    assert [p["kind"] for p in draconic["structured"]["parts"]] == ["named_reference", "unresolved"]
    assert parse("your eidolon is a phantom")[1]["name"] == "Anger Phantom Eidolon"
    reaction, causes = parse(
        "champion's reaction that grants extra damage with your Strikes (including the iniquity, and obedience causes)"
    )[1]["parts"]
    assert reaction["structured"]["name"] == "champion's reaction"
    assert causes["structured"]["any_of"] == ["Iniquity", "Obedience"]


@pytest.mark.parametrize("text", [
    "trained by a Hellknight Order", "tempest surge order spell", "wit racket", "thief or wizard racket",
    "a bloodline based on a specific type of creature",
])
def test_anything_else_stays_unresolved(parse, text):
    assert parse(text)[0] == "unresolved"


def test_option_key_ignores_the_category_wherever_it_stands():
    assert option_key("Bloodline: Fey", "sorcerer-bloodline") == option_key("Fey Bloodline", "sorcerer-bloodline")
    assert option_key("Way of the Sniper", "gunslinger-way") == "sniper"
    assert option_key("Hunter's Edge: Flurry", "ranger-hunters-edge") == "flurry"


# --- against the rules data ------------------------------------------------


def status(conn, character: dict, feat: str) -> str:
    row = conn.execute("SELECT id FROM entries WHERE pack = 'feats' AND name = ?", (feat,)).fetchone()
    return build_tools.check_prerequisite(character, row["id"])["status"]


def met(conn, character: dict, raw_text: str) -> bool | None:
    row = conn.execute(
        "SELECT kind, structured FROM prerequisites WHERE raw_text = ? COLLATE NOCASE", (raw_text,)
    ).fetchone()
    structured = json.loads(row["structured"]) if row["structured"] else None
    return m.check_single_prerequisite(
        character, row["kind"], structured, build_tools._build_derived(character)
    )


@pytest.fixture
def reingested(conn):
    if not conn.execute("SELECT 1 FROM prerequisites WHERE structured LIKE '%\"choice\"%'").fetchone():
        pytest.skip("Database predates subclass choices in prerequisites; re-run the ingestion.")


def test_every_option_named_by_a_prerequisite(conn, reingested):
    """Recorded, unrecorded and chosen otherwise, for each class in turn."""
    rows = conn.execute(
        "SELECT DISTINCT structured FROM prerequisites WHERE kind = 'named_reference' AND structured LIKE '%\"choice\"%'"
    ).fetchall()
    classes = {r["slug"]: r["name"] for r in conn.execute("SELECT slug, name FROM entries WHERE pack = 'classes'")}
    checked = set()
    for row in rows:
        spec = json.loads(row["structured"])
        slug = spec["choice"].partition("-")[0]
        if slug not in classes:
            continue
        character = {"class": classes[slug], "level": 20, "feats": []}
        others = [
            r["name"] for r in conn.execute(
                "SELECT name FROM entries WHERE other_tags LIKE ? AND name != ? AND other_tags NOT LIKE '%archetype%'",
                (f'%"{spec["choice"]}"%', spec["name"]),
            )
        ]

        def check(*specials: str) -> bool | None:
            build = {**character, "specials": list(specials)}
            return m.check_single_prerequisite(build, "named_reference", spec, build_tools._build_derived(build))

        assert check() is None, spec
        assert check(spec["name"]) is True, spec
        assert check(others[0]) is False, spec
        checked.add(slug)
    assert {"magus", "rogue", "champion", "psychic", "alchemist", "bard", "cleric", "necromancer"} <= checked


def test_a_choice_not_on_record_is_unconfirmed_for_full_names_too(conn):
    """'leaf order' and 'fury instinct' name their entry outright."""
    assert met(conn, {"class": "Druid", "level": 4, "feats": []}, "leaf order") is None
    assert met(conn, {"class": "Druid", "level": 4, "feats": [], "specials": ["Leaf Order"]}, "leaf order") is True
    assert met(conn, {"class": "Druid", "level": 4, "feats": [], "specials": ["Storm Order"]}, "leaf order") is False
    assert met(conn, {"class": "Fighter", "level": 4, "feats": []}, "leaf order") is False
    assert met(conn, {"class": None, "level": 4, "feats": []}, "leaf order") is None
    assert met(conn, {"class": "Magus", "level": 4, "feats": []}, "starlit span hybrid study") is None


@pytest.mark.parametrize("special", ["Storm", "Storm Order", "Druidic Order: Storm Order", "Primary Order: Storm Order"])
def test_other_spellings_of_a_recorded_option(conn, special):
    druid = {"class": "Druid", "level": 4, "feats": [], "specials": [special]}
    assert met(conn, druid, "storm order") is True
    assert met(conn, druid, "leaf order") is False


def test_an_archetype_or_feat_may_give_a_second_choice(conn):
    """Order Explorer: "you are now a member of that order for the purpose of
    meeting feat prerequisites"."""
    fighter = {"class": "Fighter", "level": 4}
    assert met(conn, {**fighter, "feats": [["Druid Dedication"]]}, "leaf order") is None
    assert met(conn, {**fighter, "feats": [["Druid Dedication", "Leaf Order"]]}, "leaf order") is True
    druid = {"class": "Druid", "level": 4, "specials": ["Storm Order"]}
    assert met(conn, {**druid, "feats": [["Order Explorer"]]}, "leaf order") is None
    assert met(conn, {**druid, "feats": [["Order Explorer (Leaf Order)"]]}, "leaf order") is True
    assert met(conn, {**druid, "feats": [["Order Explorer (Wave Order)"]]}, "leaf order") is False


def test_a_background_is_not_a_muse(conn, reingested):
    bard = {"class": "Bard", "level": 4, "feats": [], "background": "Warrior", "specials": ["Maestro"]}
    assert met(conn, bard, "warrior muse") is False
    assert met(conn, bard, "maestro muse") is True


def test_bloodlines_by_tradition(conn, reingested):
    def sorcerer(*specials: str, feats: tuple = ()) -> dict:
        return {"class": "Sorcerer", "level": 12, "feats": list(feats), "specials": list(specials)}

    primal = "bloodline that grants primal spells"
    assert met(conn, sorcerer("Bloodline: Fey"), primal) is True
    assert met(conn, sorcerer("Bloodline: Hag"), primal) is False
    assert met(conn, sorcerer("Bloodline: Draconic"), primal) is None
    assert met(conn, sorcerer(), primal) is None
    # Crossblooded Evolution gives only the other bloodline's blood magic effect.
    crossed = sorcerer("Bloodline: Hag", feats=(["Crossblooded Evolution (Fey)"],))
    assert met(conn, crossed, primal) is False


def test_renamed_causes_and_class_wide_wordings(conn, reingested):
    champion = {"class": "Champion", "level": 14, "feats": [], "specials": ["Justice"]}
    assert status(conn, champion, "Vengeful Oath") == "eligible"
    assert status(conn, champion, "Lasting Doubt") == "ineligible"
    assert status(conn, champion, "Blessed Counterstrike") == "eligible"
    assert status(conn, champion, "Gruesome Strike") == "ineligible"
    assert status(conn, {"class": "Oracle", "level": 16, "feats": []}, "Conduit of Void and Vitality") == "eligible"
    alchemist = {"class": "Alchemist", "level": 5, "feats": [], "specials": ["Bomber"]}
    raw = "Bomber's field discovery, Directional Bombs, or Expanded Splash"
    assert met(conn, alchemist, raw) is True
    assert met(conn, {**alchemist, "level": 4}, raw) is False


@pytest.mark.parametrize("class_slug, tag, pick, feat, other_feat", [
    ("magus", "magus-hybrid-study", "starlit-span", "Starlit Eyes", "Dazzling Block"),
    ("magus", "magus-hybrid-study", "twofold-tine", "Recharging Flurry", "Dazzling Block"),
    ("rogue", "rogue-racket", "thief", "Unbalancing Blow", "Brutal Beating"),
    ("druid", "druid-order", "leaf-order", "Leshy Familiar", "Storm Retribution"),
])
def test_a_native_document_records_the_choice(conn, minimal, reingested, class_slug, tag, pick, feat, other_feat):
    minimal["build"].update({"class": class_slug, "subclasses": {tag: pick}})
    character = character_replay.at_level(minimal, 1, conn)
    assert pick.replace("-", " ") in [s.lower() for s in character["specials"]]
    assert status(conn, character, feat) == "eligible"
    assert status(conn, character, other_feat) == "ineligible"


def test_a_related_lookup_keeps_the_background_and_the_muse_apart(conn, reingested):
    from pf2e_mcp.server import rules_tools

    def required_by(pack: str) -> set[str]:
        row = conn.execute("SELECT id FROM entries WHERE pack = ? AND name = 'Warrior'", (pack,)).fetchone()
        return {r["name"] for r in rules_tools.rules_related(row["id"])["required_by"]}

    assert "Martial Performance" in required_by("class-features")
    assert "Martial Performance" not in required_by("backgrounds")
