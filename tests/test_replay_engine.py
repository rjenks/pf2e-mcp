"""What the replay works out beyond the plan's own words (#56): when each
subclass option was gained, ranks a feature gives only some classes, overrides
the plan has caught up with, and documents that don't match the schema."""

from __future__ import annotations

import pytest

from pf2e_mcp.server import character, character_replay, character_tools, sheet

APPARITIONS = [
    "witness-to-ancient-battles", "steward-of-stone-and-fire",
    "echo-of-lost-moments", "custodian-of-groves-and-gardens",
]


@pytest.fixture
def replay(conn, minimal):
    """Replay a minimal document of one class with some choices added."""

    def run(cls: str, level: int, choices=(), subclasses=None, current: int = 20, **document) -> dict:
        minimal["build"].update({"class": cls, "subclasses": subclasses or {}})
        minimal["identity"]["currentLevel"] = current
        minimal["plan"] = [
            {"level": n, "choices": [{"slot": s, "pick": p} for at, s, p in choices if at == n]}
            for n in range(1, 21)
        ]
        minimal.update(document)
        return character_replay.at_level(minimal, level, conn)

    return run


def _options(build: dict, *names: str) -> list[str]:
    return [s for s in build["specials"] if s.rpartition(": ")[2] in names]


# -------------------------------------------------------------- every class


def test_every_class_replays_at_every_tier(replay, conn):
    """No exception, no feature named after nothing, no rank that drops."""
    known = {row["name"] for row in conn.execute("SELECT name FROM entries")}
    for (cls,) in conn.execute("SELECT class_slug FROM class_progression ORDER BY 1").fetchall():
        before: dict[str, int] = {}
        for level in (1, 10, 20):
            build = replay(cls, level)
            assert set(build["specials"]) <= known, cls
            # Nothing but choices left open, which this empty plan never makes.
            derivation = build["_derivation"]
            assert derivation["notes"] == (
                [finding["message"] for finding in derivation["subclass_findings"]] + derivation["skill_notes"] + derivation["skill_increase_notes"]
                + derivation["choice_notes"] + derivation["rank_pick_notes"]
            ), cls
            assert len(derivation["skill_notes"]) == len(derivation["open_skill_picks"]), cls
            ranks = build["proficiencies"]
            assert all(ranks[key] >= rank for key, rank in before.items()), cls
            before = ranks


# ----------------------------------------------------- when options are gained


def test_apparitions_arrive_with_the_features_that_grant_them(replay):
    """Two at 1st level, then Third Apparition at 7th and Fourth at 15th."""
    for level, count in ((1, 2), (6, 2), (7, 3), (14, 3), (15, 4)):
        build = replay("animist", level, subclasses={"animist-apparition": APPARITIONS})
        labels = [s for s in build["specials"] if " Apparition: " in s]
        assert [s.partition(" ")[0] for s in labels] == ["Primary", *["Attuned"] * (count - 1)]


def test_an_order_arrives_with_order_explorer(replay):
    def orders(level):
        build = replay(
            "druid", level, [(4, "classFeat", "order-explorer")], {"druid-order": ["leaf-order", "storm-order"]}
        )
        return _options(build, "Leaf Order", "Storm Order")

    assert orders(3) == ["Leaf Order"]
    assert orders(4) == ["Primary Order: Leaf Order", "Attuned Order: Storm Order"]


def test_implements_and_epithets_arrive_with_their_features(replay):
    implements = {"thaumaturge-implement": ["wand", "bell", "amulet"]}
    for level, count in ((4, 1), (5, 2), (14, 2), (15, 3)):
        assert len(_options(replay("thaumaturge", level, subclasses=implements), "Wand", "Bell", "Amulet")) == count
    epithet = {"exemplar-root-epithet": "the-brave"}
    assert _options(replay("exemplar", 2, subclasses=epithet), "The Brave") == []
    assert _options(replay("exemplar", 3, subclasses=epithet), "The Brave") == ["The Brave"]


def test_an_archetypes_option_arrives_with_the_dedication(replay):
    choices, order = [(2, "classFeat", "druid-dedication")], {"druid-order": "leaf-order"}
    assert _options(replay("fighter", 1, choices, order), "Leaf Order") == []
    assert _options(replay("fighter", 2, choices, order), "Leaf Order") == ["Leaf Order"]


def test_a_subclass_choice_in_the_plan_is_replayed_at_its_own_level(replay):
    """Alone, and over the level worked out for one that `build` lists too."""
    choices = [(4, "classFeat", "order-explorer"), (6, "subclass", "storm-order")]
    for listed in ("leaf-order", ["leaf-order", "storm-order"]):
        for level, count in ((5, 1), (6, 2)):
            build = replay("druid", level, choices, {"druid-order": listed})
            assert len(_options(build, "Leaf Order", "Storm Order")) == count


def test_an_option_nothing_accounts_for_is_kept(replay):
    build = replay("druid", 1, subclasses={"druid-order": ["leaf-order", "storm-order"]})
    assert len(_options(build, "Leaf Order", "Storm Order")) == 2


@pytest.mark.parametrize("recorded", [APPARITIONS[0], APPARITIONS[:1]])
def test_a_single_apparition_is_the_primary_and_gets_its_block(replay, tmp_path, recorded):
    spellcasting = {"entries": [
        {"name": "Animist", "type": "prepared", "tradition": "divine", "ability": "wis", "spells": {"1": ["heal"]}}
    ]}
    build = replay("animist", 1, subclasses={"animist-apparition": recorded}, spellcasting=spellcasting)
    assert "Primary Apparition: Witness to Ancient Battles" in build["specials"]
    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(build, str(out))
    assert '<div class="sub">Apparitions</div>' in out.read_text(encoding="utf-8")


def test_a_doctrine_recorded_as_a_list_still_resolves(replay):
    build = replay("cleric", 3, subclasses={"cleric-doctrine": ["warpriest"]})
    assert build["proficiencies"]["martial"] == 2


# ------------------------------------------------------------------- ranks


@pytest.mark.parametrize("cls, level, key, rank", [
    # "Champion, Exemplar, Investigator, Magus, Runesmith [...] simple weapons,
    # martial weapons, and unarmed attacks"; a druid gets no martial weapons.
    ("champion", 5, "martial", 4),
    ("magus", 5, "martial", 4),
    ("druid", 11, "martial", 0),
    # "Your proficiency ranks for light, medium, and heavy armor, as well as
    # for unarmored defense, increase to master."
    ("champion", 13, "heavy", 6),
    ("fighter", 17, "heavy", 6),
    ("barbarian", 19, "heavy", 0),
])
def test_a_shared_feature_gives_each_class_its_own_ranks(replay, cls, level, key, rank):
    assert replay(cls, level)["proficiencies"][key] == rank


def test_a_subclass_option_gives_its_ranks(replay):
    """A ruffian is trained in medium armor and rises with light; an avenger's
    medium armor is whatever their light armor is."""
    for racket in ("ruffian", "avenger"):
        for level, rank in ((1, 2), (13, 4), (19, 6)):
            assert replay("rogue", level, subclasses={"rogue-racket": racket})["proficiencies"]["medium"] == rank
    assert replay("rogue", 19, subclasses={"rogue-racket": "thief"})["proficiencies"]["medium"] == 0


def test_a_rank_stops_at_legendary(replay):
    increases = [(n, "skillIncrease", pick) for n in range(2, 12) for pick in ("stealth", "warfare")]
    build = replay("rogue", 20, increases)
    assert build["proficiencies"]["stealth"] == 8
    assert ["Warfare", 8] in build["lores"]


# --------------------------------------------------------------- overrides


def _override(name: str, rank: str, **more) -> dict:
    return {"proficiencyOverrides": {name: {"rank": rank, "source": "some-feat", **more}}}


@pytest.mark.parametrize("name, rank, more, kind", [
    ("fortitude", "expert", {}, "redundant"),
    ("fortitude", "trained", {}, "contradicting"),
    ("fortitude", "master", {}, None),
    ("relgion", "trained", {}, "unknown"),
    # A fighter is a master at 9th level, which an override for 3rd predates.
    ("fortitude", "master", {"level": 3}, None),
    ("fortitude", "master", {"level": 9}, "redundant"),
])
def test_overrides_are_checked_against_the_plan(replay, conn, minimal, name, rank, more, kind):
    level = 9 if more else 1
    build = replay("fighter", level, current=level, **_override(name, rank, **more))
    derivation = build["_derivation"]
    found = {k: derivation[f"{k}_overrides"] for k in ("redundant", "contradicting", "unknown")}
    assert found == {k: [name] if k == kind else [] for k in found}
    assert any(name in note for note in derivation["notes"]) is (kind is not None)
    codes = [i["code"] for i in character.validate_document(minimal, conn)["issues"] if "override" in i["code"]]
    assert codes == ([f"{kind}_override"] if kind else [])


def test_a_contradicting_override_does_not_lower_a_rank(replay):
    assert replay("fighter", 1, **_override("fortitude", "trained"))["proficiencies"]["fortitude"] == 4


def test_a_tradition_override_is_that_traditions_spellcasting(replay):
    casting = {"entries": [{"name": "Cleric", "type": "prepared", "tradition": "divine", "ability": "wis", "spells": {}}]}
    build = replay("cleric", 1, spellcasting=casting, **_override("divine", "trained"))
    assert build["_derivation"]["redundant_overrides"] == ["divine"]
    build = replay("cleric", 1, spellcasting=casting, **_override("divine", "expert"))
    assert build["proficiencies"]["castingDivine"] == build["spellCasters"][0]["proficiency"] == 4


def test_a_skill_increase_builds_on_an_override_that_came_first(replay):
    increase = [(5, "skillIncrease", "society")]
    override = _override("society", "trained", level=2)
    assert [replay("fighter", n, increase, **override)["proficiencies"]["society"] for n in (1, 2, 5)] == [0, 2, 4]


# ------------------------------------------------------- malformed documents


def test_a_misspelled_key_is_reported_with_the_result(minimal, conn):
    minimal["plan"] = [{"level": 1, "choice": [{"slot": "classFeat", "pick": "apparition-sense"}]}]
    derivation = character_tools.character_at_level(minimal)["_derivation"]
    assert [e["path"] for e in derivation["schema_errors"]] == ["/plan/0"]
    assert any("'choice' was unexpected" in note for note in derivation["notes"])


def test_a_well_formed_document_reports_nothing(minimal, conn):
    minimal["build"]["subclasses"] = {
        "animistic-practice": "medium", "animist-apparition": ["crafter-in-the-vault", "witness-to-ancient-battles"]
    }
    derivation = character_tools.character_at_level(minimal)["_derivation"]
    assert derivation["schema_errors"] == derivation["notes"] == []


@pytest.mark.parametrize("broken, path", [
    ({"plan": "x"}, "/plan"),
    ({"build": "x"}, "/build"),
    ({"plan": [{"level": 1, "attributeBoosts": {"free": ["strength"]}}]}, "/plan/0/attributeBoosts/free/0"),
])
def test_an_unusable_document_says_what_is_wrong(minimal, conn, broken, path):
    """From `at_level`, and so from every tool that reads a native document."""
    minimal.update(broken)
    for read in (character_tools.character_at_level, character.as_legacy):
        with pytest.raises(ValueError, match=f"doesn't match the character schema: {path}: "):
            read(minimal)


def test_levels_out_of_order_replay_in_order(minimal, conn):
    minimal["plan"] = [
        {"level": 3, "choices": [{"slot": "skillIncrease", "pick": "society"}]},
        {"level": 1, "choices": [{"slot": "skillTraining", "pick": "society"}]},
    ]
    assert character_replay.at_level(minimal, 3, conn)["proficiencies"]["society"] == 4
