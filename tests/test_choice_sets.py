"""ChoiceSet options: what is settled at ingestion, and what is left to the caller."""

from __future__ import annotations

import pytest

from pf2e_mcp.ingestion import build, choice_sets
from pf2e_mcp.server import build_tools, rules_tools


def _feat(id_, level, traits=(), category="class", tags=()):
    return {
        "_id": id_,
        "name": id_.title(),
        "type": "feat",
        "system": {
            "slug": id_,
            "category": category,
            "level": {"value": level},
            "traits": {"value": list(traits), "otherTags": list(tags), "rarity": "common"},
        },
    }


def _resolve(choices, items=(), config=None):
    by_type: dict = {}
    for item in items:
        by_type.setdefault(item["type"], []).append((item, choice_sets.item_facts(item)))
    return choice_sets.resolve(choices, by_type, config or {}, {}, {"abc123": "Titan Wrestler"})


def test_conditions_on_the_item_are_settled():
    feats = [_feat("one", 1, ["fighter"]), _feat("four", 4, ["fighter"]), _feat("monk", 1, ["monk"])]
    query = {"filter": ["item:category:class", "item:trait:fighter", {"lte": ["item:level", 2]}]}
    assert _resolve(query, feats) == ("tag_query", [{"label": "One", "value": "one"}])


def test_conditions_on_the_character_stay_with_the_option():
    feats = [_feat("one", 1, ["skill"]), _feat("four", 4, ["skill"])]
    _, options = _resolve({"filter": ["item:trait:skill", {"lte": ["item:level", "self:level"]}]}, feats)
    assert options == [
        {"label": "Four", "value": "four", "predicate": [{"gte": ["self:level", 4]}]},
        {"label": "One", "value": "one"},
    ]


def test_only_the_branch_that_applies_to_an_option_is_kept():
    causes = [_feat("grandeur", 0, tags=["holy"]), _feat("justice", 0)]
    query = {
        "filter": [
            {
                "or": [
                    {"and": ["item:tag:holy", "sanctification:holy"]},
                    {"and": ["item:tag:unholy", "sanctification:unholy"]},
                    {"nor": ["item:tag:holy", "item:tag:unholy"]},
                ]
            }
        ]
    }
    assert _resolve(query, causes)[1] == [
        {"label": "Grandeur", "value": "grandeur", "predicate": ["sanctification:holy"]},
        {"label": "Justice", "value": "justice"},
    ]


@pytest.mark.parametrize(
    "statement",
    ["item:trait:{actor|system.details.class.trait}", "item:equipped", "item:bulk:light", "item:tag:universal"],
)
def test_a_query_that_cannot_be_answered_lists_nothing(statement):
    # Including under a "not", where a mistaken False would match everything.
    for query in ([statement], [{"not": statement}]):
        assert _resolve({"filter": query}, [_feat("one", 1)]) == ("character_query", [])


def test_dictionary_options_carry_their_own_condition():
    source, options = _resolve(
        {"config": "skills", "predicate": ["skill:{choice|value}:rank:0"]}, config={"skills": {"arcana": "Arcana"}}
    )
    assert source == "config_lookup"
    assert options == [{"label": "Arcana", "value": "arcana", "predicate": ["skill:arcana:rank:0"]}]


@pytest.mark.parametrize(
    ("choices", "source"),
    [
        ({"ownedItems": True, "types": ["weapon"]}, "owned_items"),
        ({"attacks": True}, "attacks"),
        ("flags.system.exemplar.ikons", "character_data"),
        ({"config": "ranks"}, "unresolved"),
    ],
)
def test_choices_with_no_fixed_list_say_which_kind_they_are(choices, source):
    assert _resolve(choices) == (source, [])


def test_an_option_that_is_only_an_item_takes_its_name():
    value = "Compendium.pf2e.feats-srd.Item.abc123"
    assert _resolve([{"value": value}]) == ("array", [{"label": "Titan Wrestler", "value": value}])


def test_dictionaries_follow_spreads_but_not_starfinder_only_ones():
    source = """
const elements = {
    fire: "Fire",
};
const traits = {
    ...elements,
    "awakened-animal": "Awakened Animal",
    ...(SYSTEM_ID === "sf2e"
        ? {
              computers: { label: "Computers", attribute: "int" },
          }
        : {}),
};
"""
    body = build._extract_ts_object_body(source, "traits")
    assert build._parse_simple_ts_dict(body, [source]) == {"fire": "Fire", "awakened-animal": "Awakened Animal"}
    # A spread that can't be found leaves no list, rather than a short one.
    assert build._parse_simple_ts_dict(body, []) == {}


@pytest.fixture
def new_choices(conn):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(item_choice_sets)")}
    if "query" not in columns:
        pytest.skip("This database predates unresolved ChoiceSets being recorded; re-ingest.")


def _choices(name, **kwargs):
    entry = rules_tools.rules_get_entry(name=name, **kwargs)
    return {c["flag"]: c for c in entry["choices"]}


def test_every_choice_of_an_entry_is_returned(conn):
    assert len(rules_tools.rules_get_entry(name="Magical Experiment")["choices"]) == 4


def test_basic_maneuver_lists_low_level_fighter_feats(new_choices):
    labels = {o["label"] for o in _choices("Basic Maneuver")["basicManeuver"]["options"]}
    assert "Sudden Charge" in labels
    rows = build_tools._fetchall("SELECT name, level, traits FROM entries WHERE type = 'feat'", ())
    by_name = {r["name"]: r for r in rows if "fighter" in r["traits"]}
    assert all(by_name[label]["level"] in (1, 2) for label in labels)


def test_skill_training_offers_the_sixteen_skills_if_untrained(new_choices):
    options = _choices("Skill Training")["skill"]["options"]
    assert len(options) == 16
    assert all(o["predicate"] == [f"skill:{o['value']}:rank:0"] for o in options)


def test_unlisted_choices_explain_themselves(new_choices):
    choice = _choices("Signature Weapon")["weapon"]
    assert choice["options"] == []
    assert "carries" in choice["not_listed"]
    assert choice["query"] == {"ownedItems": True, "types": ["weapon"]}


def test_a_long_list_is_cut_unless_asked_for(new_choices):
    short = _choices("Deity (Cleric)")["deity"]
    full = _choices("Deity (Cleric)", all_options=True)["deity"]
    assert len(short["options"]) == 100 < len(full["options"])
    assert str(len(full["options"])) in short["truncated"]
    assert "truncated" not in full


def test_weapon_groups_are_pathfinders_own(new_choices):
    values = {o["value"] for o in _choices("Fighter Weapon Mastery")["fighterWeaponMastery"]["options"]}
    assert {"sword", "bow", "firearm"} <= values
    assert not {"laser", "plasma"} & values


@pytest.mark.parametrize(
    ("slug", "picks"),
    [
        ("able-carter", 1),
        ("the-hunted", 0),  # picks a feat
        ("magical-experiment", 0),  # picks an ability, then its details
        ("sponsored-by-a-stranger", 1),  # one skill, one feat
        ("anti-thrune-saboteur", 1),  # each skill paired with a feat
        ("brevic-noble", 1),  # the lineage brings the skill
    ],
)
def test_only_skill_choices_count_as_a_backgrounds_skill_picks(conn, slug, picks):
    rows = build_tools._fetchall("SELECT trained_skills FROM background_boosts WHERE background_slug = ?", (slug,))
    trained = build_tools.json.loads(rows[0]["trained_skills"])
    assert build_tools.background_skill_picks(slug, trained) == picks
