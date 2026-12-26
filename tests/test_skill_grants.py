"""Skills and Lores that come with a heritage, class feature or subclass option
(#62, #81): which entries train one, and what replay, validation, import,
level-up and the sheet each make of it."""

from __future__ import annotations

import json
import re

import pytest

from pf2e_mcp.server import build_tools, character, character_import, character_replay, sheet, skill_grants
from pf2e_mcp.server import feat_skill_grants, passive_traits
from pf2e_mcp.server import pf2e_math as m

APPARITIONS = {
    "animist-apparition": ["witness-to-ancient-battles", "steward-of-stone-and-fire", "echo-of-lost-moments"]
}
FOUR = ["athletics", "medicine", "society", "stealth"]


def _document(cls: str, level: int, *choices: tuple, **build) -> dict:
    """`choices` are (level, slot, pick) or (level, slot, pick, grantedBy)."""
    plan = {n: {"level": n, "choices": []} for n in range(1, level + 1)}
    for at, slot, pick, *source in choices:
        plan[at]["choices"].append({"slot": slot, "pick": pick, **({"grantedBy": source[0]} if source else {})})
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": level},
        "build": {"ancestry": "human", "background": "acolyte", "class": cls, **build},
        "plan": list(plan.values()),
    }


def _orc(level: int, *choices: tuple, **build) -> dict:
    return _document("fighter", level, *choices, **{"ancestry": "orc", "heritage": "battle-ready-orc", **build})


def _lores(state: dict) -> dict[str, int]:
    return {name: rank for name, rank in state["lores"]}


def _open(state: dict) -> list[tuple]:
    return [(o["level"], o["granted_by"][0], o["kind"]) for o in state["_derivation"]["open_skill_picks"]]


def _notes(state: dict) -> str:
    return "\n".join(state["_derivation"]["skill_notes"])


@pytest.fixture
def replay(conn):
    return lambda document, level=None: character_replay.at_level(document, level, conn)


# --------------------------------------------------------- the whole database

_GRANTS = re.compile(
    r"\b(?:[Yy]ou(?:'re| are| become)(?: an?)? (?:trained|expert|master|legendary) in"
    r"|(?:gain|increases to) (?:expert|master|legendary) proficiency in)\b"
)
_RANK_RISES = re.compile(r"proficiency rank in [^.]* increases to")
_CHOOSES = re.compile(r"\bof your choice\b|\bLore skill\b|\bthis skill\b|\bchosen skill\b")
_INSTEAD = re.compile(r"\balready trained\b|\binstead\b|\b(?:different|another) skill\b|^When you attempt\b")
_IF = re.compile(r"\b[Ii]f (?:you|your)\b[^,]*,")

#: Entries whose text trains a skill that something other than `read` gives.
_ELSEWHERE = {
    # A class archetype's changed list: class_skills.CLASS_ARCHETYPES.
    "avenger", "bloodrager", "vindicator", "warrior-of-legend",
    # The commander's class entry has the rule for all three.
    "warfare-expertise", "expert-tactician", "master-tactician",
    *skill_grants.HEAVY_ARMOR_CLASS, *skill_grants.NOT_READ,
}


def _entries(conn):
    marks = ",".join("?" * len(skill_grants._LORE_KINDS))
    for row in conn.execute(f"SELECT * FROM entries WHERE pack IN ({marks})", skill_grants._LORE_KINDS):
        yield {**dict(row), "system": json.loads(row["raw_json"])["system"]}


def test_every_entry_that_trains_a_skill_is_read(conn):
    """A new heritage or subclass option that trains one some other way fails
    here, instead of quietly costing its characters a skill."""
    unread = []
    count = 0
    for entry in _entries(conn):
        reads = skill_grants.read(entry)
        count += bool(reads)
        known = {r.name if r.kind == "skill" else f"{passive_traits._slug(r.name)}-lore" for r in reads if r.name}
        known |= {option for r in reads for option in r.options or ()}
        chosen = any(r.name is None for r in reads)
        if entry["slug"] in _ELSEWHERE:
            continue
        for rule in entry["system"].get("rules") or []:
            path = str(rule.get("path"))
            if rule.get("key") != "ActiveEffectLike" or "system.skills." not in path:
                continue
            named = skill_grants._FIXED_PATH.fullmatch(path)
            if named[1] not in known if named else not reads:
                unread.append((entry["slug"], path))
        for sentence in re.split(r"(?<=[.;])\s", feat_skill_grants.clean(entry["description"] or "")):
            if _CHOOSES.search(sentence) and _GRANTS.search(sentence) and not _INSTEAD.search(sentence) and not chosen:
                unread.append((entry["slug"], "a choice", sentence))
            sentence = _IF.sub("", sentence)
            if not _GRANTS.search(sentence) and not _RANK_RISES.search(sentence):
                continue
            skills = set(feat_skill_grants._skills_in(sentence))
            lores = {f"{passive_traits._slug(n)}-lore" for n in skill_grants._LORE_NAME.findall(sentence)}
            unread += [(entry["slug"], name, sentence) for name in (skills | lores) - known]
    assert unread == []
    assert count > 150


def test_the_exceptions_are_still_entries(conn):
    slugs = {entry["slug"] for entry in _entries(conn)}
    curated = {*skill_grants.CHOSEN, *skill_grants.DEITY_SKILL, *skill_grants.HEAVY_ARMOR_CLASS, *_ELSEWHERE}
    assert curated <= slugs


@pytest.mark.parametrize(("value", "steps"), [
    (1, ((1, 1),)),
    ("ternary(gte(@actor.level,5),2,1)", ((1, 1), (5, 2))),
    ("@item.level", None),
])
def test_a_rank_formula_is_read_as_steps(value, steps):
    assert skill_grants.rank_steps(value) == steps


# ------------------------------------------------------------------- replay


def test_an_apparition_trains_its_lores(replay):
    """Witness to Ancient Battles names them in prose only (#62). The ranks are
    the apparition rules' (War of Immortals)."""
    document = _document("animist", 20, subclasses=APPARITIONS)
    for level, rank in ((1, 2), (7, 2), (8, 4), (15, 4), (16, 6)):
        lores = _lores(replay(document, level))
        assert (lores["Battlegrounds"], lores["Heraldry"]) == (rank, rank), level
    # The third apparition comes with Third Apparition, at 7th.
    assert "Genealogy" not in _lores(replay(document, 6))
    assert _lores(replay(document, 7))["Genealogy"] == 2


BATTLE_CRY = (
    (1, "skillTraining", FOUR), (3, "skillIncrease", "athletics"), (5, "skillIncrease", "intimidation"),
    (7, "skillIncrease", "athletics"), (8, "skillFeat", "battle-cry"), (9, "skillIncrease", "intimidation"),
)


def test_a_heritage_skill_counts_before_the_increases(replay):
    """Battle-Ready Orc: two increases bring Intimidation to master at 9th,
    which Battle Cry needs (#81)."""
    state = replay(_orc(9, *BATTLE_CRY))
    assert state["proficiencies"]["intimidation"] == 6
    assert [f[0] for f in state["feats"]].count("Intimidating Glare") == 1
    result = build_tools.validate_build(_orc(9, *BATTLE_CRY))
    assert result["errors"] == []
    assert not [w for w in result["warnings"] if "Battle Cry" in w or "trained" in w]


@pytest.mark.parametrize("source", [(), ("battle-ready-orc",)])
def test_a_workaround_pick_is_not_a_second_grant(replay, source):
    """Files recorded the heritage's skill as a 1st-level pick."""
    document = _orc(9, *BATTLE_CRY, (1, "skillTraining", "intimidation", *source))
    state = replay(document)
    assert state["proficiencies"]["intimidation"] == 6
    assert _open(state) == []
    assert "It can be deleted" in _notes(state)
    result = build_tools.validate_build(document)
    assert result["errors"] == []
    assert any("Intimidation repeats what Battle-Ready Orc" in w for w in result["warnings"])


def test_a_pick_wasted_on_a_granted_skill_is_reported(replay):
    """Three other picks where the class gives four."""
    state = replay(_orc(1, (1, "skillTraining", ["athletics", "medicine", "society", "intimidation"])))
    assert "leaves 1 of the picks of that level unspent" in _notes(state)


def test_a_skill_already_trained_leaves_a_pick_open(replay):
    """Player Core pg. 225: any other skill instead. A warrior already has
    Intimidation from the background."""
    warrior = (1, "skillTraining", FOUR)
    state = replay(_orc(1, warrior, background="warrior"))
    assert _open(state) == [(1, "battle-ready-orc", "skill")]
    assert "Another skill of your choice" in _notes(state)
    for extra in ((1, "skillTraining", "arcana", "battle-ready-orc"), (1, "skillTraining", "arcana")):
        settled = replay(_orc(1, warrior, extra, background="warrior"))
        assert (_open(settled), _notes(settled)) == ([], "")
        assert settled["proficiencies"]["arcana"] == 2


def test_a_lore_already_trained_leaves_a_lore_open(replay):
    """"if the skill is a Lore skill, the new skill must also be a Lore skill"."""
    state = replay(_document("commander", 1, background="field-medic"))
    assert _open(state) == [(1, "field-medic", "lore")]
    skill = replay(_document("commander", 1, (1, "skillTraining", "arcana", "field-medic"), background="field-medic"))
    assert _open(skill) == [(1, "field-medic", "lore")]
    lore = replay(_document("commander", 1, (1, "skillTraining", "farming", "field-medic"), background="field-medic"))
    assert _open(lore) == []


@pytest.mark.parametrize(("cls", "lore"), [("commander", "Warfare"), ("thaumaturge", "Esoteric")])
def test_a_class_raises_its_own_lore(replay, cls, lore):
    recorded = [(n, "skillIncrease", lore.lower()) for n in (3, 7, 15)]
    for choices in ((), recorded):
        document = _document(cls, 20, *choices)
        for level, rank in ((1, 2), (2, 2), (3, 4), (7, 6), (15, 8), (20, 8)):
            assert _lores(replay(document, level))[lore] == rank, (choices, level)
    notes = _notes(replay(_document(cls, 3, recorded[0])))
    assert f"3rd-level increase of {lore} Lore does nothing" in notes
    assert "Spend that skill increase on something else" in notes


def test_an_inventor_masters_crafting_unaided(replay):
    document = _document("inventor", 15)
    assert [replay(document, n)["proficiencies"]["crafting"] for n in (1, 3, 7, 15)] == [2, 4, 6, 8]


def test_a_chosen_skill_follows_the_heritage(replay):
    """Skilled Human: the skill of your choice is expert at 5th level."""
    pick = (1, "skillTraining", "stealth", "skilled-human")
    assert _open(replay(_document("fighter", 5, heritage="skilled-human")))[0] == (1, "skilled-human", "skill")
    old = (5, "skillIncrease", "stealth", "skilled-human")
    for choices in ((pick,), (pick, old)):
        state = replay(_document("fighter", 5, *choices, heritage="skilled-human"))
        assert state["proficiencies"]["stealth"] == 4
        assert ("skilled-human" in str(_open(state))) is False


def test_a_heritage_feat_is_held_once(replay):
    """Battle-Ready Orc gives Intimidating Glare, which the plan may repeat."""
    def glares(*choices):
        state = replay(_orc(2, *choices))
        return [f[0] for f in state["feats"]].count("Intimidating Glare"), _notes(state)

    recorded = "The plan records Intimidating Glare at level"
    assert glares() == (1, "")
    count, notes = glares((1, "skillFeat", "intimidating-glare"))
    assert count == 1 and f"{recorded} 1" in notes
    assert f"{recorded} 2" in glares((2, "skillFeat", "intimidating-glare"))[1]


@pytest.mark.parametrize(("cls", "feat", "athletics"), [("fighter", "Armor Assist", 2), ("wizard", "Armor Proficiency", 0)])
def test_a_cataphract_in_a_class_with_heavy_armor(replay, cls, feat, athletics):
    state = replay(_document(cls, 1, ancestry="fleshwarp", heritage="cataphract-fleshwarp"))
    held = {f[0] for f in state["feats"]} & {"Armor Assist", "Armor Proficiency"}
    assert (held, state["proficiencies"].get("athletics", 0)) == ({feat}, athletics)


def test_a_deity_decides_a_clerics_skill(replay):
    assert replay(_document("cleric", 1, deity="sarenrae"))["proficiencies"]["medicine"] == 2
    unknown = replay(_document("cleric", 1))
    assert "Set build.deity" in _notes(unknown)


def test_a_class_archetype_changes_what_the_class_trains(replay):
    state = replay(_document("ranger", 1, subclasses={"ranger-hunters-edge": "vindicator"}, deity="sarenrae"))
    assert state["proficiencies"]["religion"] == 2
    assert not state["proficiencies"].get("nature")


def test_an_order_joined_later_trains_nothing(replay):
    """Order Explorer: "You don't gain any of the other benefits of the order"."""
    orders = {"druid-order": ["storm-order", "animal-order"]}
    state = replay(_document("druid", 4, (4, "classFeat", "order-explorer"), subclasses=orders))
    assert state["proficiencies"]["acrobatics"] == 2
    assert not state["proficiencies"].get("athletics")


# -------------------------------------------------------- the tools around it


def test_the_trained_skill_count_includes_the_heritage():
    warnings = build_tools.validate_build(_orc(1, (1, "skillTraining", FOUR[:3])))["warnings"]
    assert any("1 from the heritage, class features or subclass" in w for w in warnings)
    assert not [w for w in build_tools.validate_build(_orc(1, (1, "skillTraining", FOUR)))["warnings"] if "minimum" in w]


def test_a_pathbuilder_build_without_the_skill_is_warned_about(conn):
    build = character_import.to_pathbuilder(_orc(1, (1, "skillTraining", FOUR)), None, conn)["build"]
    build["proficiencies"]["intimidation"] = 0
    warnings = build_tools.validate_build(build)["warnings"]
    assert "Battle-Ready Orc makes the character trained in Intimidation, which is recorded as untrained" in warnings


@pytest.mark.parametrize("document", [
    _document("animist", 8, (1, "skillTraining", ["nature", "athletics", "society", "stealth"]), subclasses=APPARITIONS),
    _orc(9, *BATTLE_CRY),
    _orc(1, (1, "skillTraining", [*FOUR, "arcana"]), background="warrior"),
    _document("commander", 7, (1, "skillTraining", ["athletics", "medicine"]), (3, "skillIncrease", "athletics")),
    _document("fighter", 5, (1, "skillTraining", FOUR), (1, "skillTraining", "arcana", "skilled-human"),
              (3, "skillIncrease", "athletics"), heritage="skilled-human"),
    _document("fighter", 7, (1, "skillTraining", FOUR), (1, "skillTraining", "farming", "newly-minted-automaton"),
              ancestry="automaton", heritage="newly-minted-automaton"),
], ids=["apparitions", "heritage", "collision", "class-lore", "chosen-skill", "chosen-lore"])
def test_an_export_imports_without_overrides(conn, replay, document):
    before = replay(document)
    imported = character_import.from_pathbuilder(character_import.to_pathbuilder(document, None, conn), conn)
    assert "proficiencyOverrides" not in imported
    after = replay(imported)
    assert after["lores"] == before["lores"]
    ranks = [{s: r for s, r in b["proficiencies"].items() if s in m.KNOWN_SKILLS and r} for b in (before, after)]
    assert ranks[0] == ranks[1]
    assert after["_derivation"]["skill_notes"] == []
    picked = [str(c["pick"]) for e in imported["plan"] for c in e.get("choices") or [] if c["slot"] == "skillTraining"]
    assert not re.search("battlegrounds|intimidation|warfare", " ".join(picked))


def test_a_level_up_names_what_comes_by_itself():
    document = _document("animist", 7, subclasses=APPARITIONS)
    unlocks = build_tools.get_level_up_choices(document, 8)["unlocks"]
    assert {"skill": "Battlegrounds Lore", "rank": "expert", "source": "Witness to Ancient Battles"} in unlocks["skill_grants"]
    assert build_tools.get_level_up_choices(document, 9)["unlocks"]["skill_grants"] == []
    warrior = build_tools.get_level_up_choices(_orc(1, background="warrior"), 1)["unlocks"]
    assert [p["granted_by"] for p in warrior["open_skill_picks"]] == ["battle-ready-orc"]


def _advancement(document, tmp_path) -> list[str]:
    out = tmp_path / "sheet.html"
    sheet.render_character_sheet(document, str(out))
    page = re.search(r'data-sec="advancement"(.*?)</section>', out.read_text(encoding="utf-8"), re.S)[1]
    return re.findall(r'<div class="adv-boost">([^<]*)</div>', page)


def test_the_advancement_page_tells_grants_from_picks(conn, tmp_path):
    lines = _advancement(_document("commander", 3, (1, "skillTraining", ["athletics", "medicine"])), tmp_path)
    assert "Automatic increase: Warfare Lore (Commander)" in lines
    assert "Skill increase" in lines  # the player's own is still to be spent
    training = next(l for l in _advancement(_orc(9, *BATTLE_CRY), tmp_path) if l.startswith("Skill training"))
    assert "Intimidation" in training
    assert "free" not in training


def test_a_subclass_option_is_a_valid_source():
    pick = (1, "skillTraining", "arcana", "storm-order")
    document = _document("druid", 1, pick, subclasses={"druid-order": "storm-order"})
    assert character._check_skill_grants(document) == []
    del document["build"]["subclasses"]
    assert [i["code"] for i in character._check_skill_grants(document)] == ["stale_skill_grant"]
