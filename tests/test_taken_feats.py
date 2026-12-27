"""A feat's own effect doesn't count towards its own prerequisites (#2), and
does towards every other feat's."""

from __future__ import annotations

import json

import pytest

from pf2e_mcp.server import build_tools, taken_feats
from pf2e_mcp.server import pf2e_math as m


def _export(*feats, ancestry="Human", heritage=None, level=20, **fields) -> dict:
    return {
        "name": "Test Subject", "class": "Fighter", "level": level, "ancestry": ancestry, "heritage": heritage,
        "background": "Warrior", "feats": [f if isinstance(f, list) else [f, None, "Class Feat", 1] for f in feats],
        "specials": [], "proficiencies": {}, **fields,
    }


def _document(cls: str, *picks: tuple[int, str, str], ancestry="human", level=8, **build) -> dict:
    """`picks` are (level, slot, slug)."""
    plan = {n: {"level": n, "choices": []} for n in range(1, level + 1)}
    for at, slot, pick in picks:
        plan[at]["choices"].append({"slot": slot, "pick": pick})
    return {
        "schemaVersion": 1, "identity": {"name": "Test Subject", "currentLevel": level},
        "build": {"ancestry": ancestry, "background": "warrior", "class": cls, **build}, "plan": list(plan.values()),
    }


def _unmet(character: dict, name: str) -> list[str]:
    return [e for e in build_tools.validate_build(character)["errors"] if e.startswith(f"'{name}'")]


@pytest.fixture
def trait_prerequisites(conn):
    if not conn.execute("SELECT 1 FROM prerequisites WHERE kind = 'passive_trait'").fetchone():
        pytest.skip("this database was built before trait prerequisites were structured")


def _checks(conn, character: dict, name: str) -> dict[str, bool | None]:
    id_ = conn.execute("SELECT id FROM entries WHERE pack = 'feats' AND name = ?", (name,)).fetchone()["id"]
    return {c["raw_text"]: c["satisfied"] for c in build_tools.check_prerequisite(character, id_)["checks"]}


def test_taking_a_feat_never_changes_whether_its_prerequisites_are_met(conn, trait_prerequisites):
    """Every feat with a prerequisite that a trait or a grant can decide."""
    wanted: dict[str, tuple[str, list]] = {}
    for row in conn.execute(
        "SELECT e.id, e.name, p.raw_text, p.kind, p.structured FROM prerequisites p JOIN entries e "
        "ON e.id = p.entry_id WHERE e.pack = 'feats' ORDER BY e.id"
    ):
        wanted.setdefault(row["id"], (row["name"], []))[1].append(row)
    asks = ("passive_trait", "casts_spells", "spellcasting_trained", "feat_with_traits", "versatile_heritage")
    base = _export()
    derived = build_tools._build_derived(base)
    seen, changed = set(), {}
    for id_, (name, rows) in wanted.items():
        leaves = {
            leaf for r in rows if r["structured"] for leaf in taken_feats._leaves(r["kind"], json.loads(r["structured"]))
        }
        if not any(kind in asks or asked.lower() in taken_feats._NAMED_TRAITS for kind, asked in leaves):
            continue
        seen.add(name)
        taken = _export(name)
        before = m.evaluate_prerequisites(base, rows, derived)
        after = taken_feats.status(conn, taken, id_, rows, build_tools._build_derived(taken))
        if before != after:
            changed[name] = (before, after)
    assert {"Sea Legs", "Enlarged Chassis"} <= seen and len(seen) > 60
    assert changed == {}


def test_a_legal_feat_that_changes_what_it_asks_for_is_no_error(conn, trait_prerequisites):
    sea_legs = _export("Sea Legs", ancestry="Halfling")
    assert _unmet(sea_legs, "Sea Legs") == []
    assert _checks(conn, sea_legs, "Sea Legs") == {"You don't have a swim Speed.": None}
    # Someone whose size is known, as an automaton's (Small or Medium) isn't.
    chassis = _export("Enlarged Chassis", heritage="Custom Mixed Heritage", specials=["Automaton"])
    assert _unmet(chassis, "Enlarged Chassis") == []
    assert _checks(conn, chassis, "Enlarged Chassis") == {"Medium or Small size": True}


def test_the_effect_counts_for_other_feats(conn, trait_prerequisites):
    # A swim Speed from another source rules Sea Legs out, and Sea Legs gives
    # the one that Fast Swimmer asks for.
    assert _unmet(_export("Sea Legs", ancestry="Azarketi"), "Sea Legs")
    assert _checks(conn, _export("Sea Legs"), "Fast Swimmer")["you have a swim Speed"] is True
    assert _checks(conn, _export(), "Fast Swimmer")["you have a swim Speed"] is None


@pytest.mark.parametrize("ancestry, met", [("Human", False), ("Elf", True)])
def test_a_feat_does_not_give_itself_the_sense_it_needs(conn, ancestry, met):
    """Arcane Eye asks for low-light vision and gives darkvision."""
    assert bool(_unmet(_export("Arcane Eye", ancestry=ancestry), "Arcane Eye")) != met


@pytest.mark.parametrize("picks, met", [
    ((), False), (((1, "skillTraining", "society"),), True), (((3, "skillIncrease", "society"),), True),
])
def test_a_dedication_does_not_train_the_skill_it_needs(conn, picks, met):
    """Twilight Speaker asks for trained in Society, and makes that expert."""
    document = _document("fighter", (4, "classFeat", "twilight-speaker-dedication"), *picks)
    assert bool(_unmet(document, "Twilight Speaker Dedication")) != met
    assert _checks(conn, document, "Twilight Speaker Dedication")["trained in Society"] is met


def test_a_feat_can_not_need_the_one_it_gives(conn):
    """Snarecrafter Dedication gives Snare Crafting, which a database ingested
    before prerequisite_corrections.json lists as its prerequisite."""
    dedication = (2, "classFeat", "snarecrafter-dedication")
    assert _unmet(_document("fighter", (1, "skillTraining", "crafting"), dedication), "Snarecrafter Dedication") == []
    (error,) = _unmet(_document("fighter", dedication), "Snarecrafter Dedication")
    assert error.endswith("no longer met: trained in Crafting")


def test_what_pathbuilder_lists_below_a_feat_goes_with_it(conn):
    row = {"name": "General Training", "description": "", "raw_json": "{}"}
    parent = ["General Training", None, "Ancestry Feat", 1, "Ancestry Feat 1", "parentChoice", None]
    child = ["Toughness", None, "General Feat", 1, "General Training", "childChoice", "Ancestry Feat 1"]
    other = ["Fleet", None, "General Feat", 3, "General Feat 3", "standardChoice", None]
    assert taken_feats._without(conn, _export(parent, child, other), row)[0]["feats"] == [other]
