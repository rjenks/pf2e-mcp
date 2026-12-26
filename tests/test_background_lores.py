"""Every background grants the Lore its description says it does (#39).

Upstream leaves two backgrounds' Lore out of `trainedSkills` and records a
blank name for a third; server/background_skills.py puts them right.
"""

from __future__ import annotations

import html
import json
import re

import pytest

from pf2e_mcp.server import background_skills, build_tools, character_import, character_replay, sheet

NAMED = {"bookish-providence": "Academia", "brevic-outcast": "Politics"}


def _document(background: str, choices: list[dict] | None = None) -> dict:
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test Subject", "currentLevel": 3},
        "build": {"ancestry": "human", "background": background, "class": "fighter"},
        "plan": [{"level": 1}, {"level": 3, "choices": choices or []}],
    }


def _lores(conn, background: str, *choices: dict) -> list:
    return character_replay.at_level(_document(background, list(choices)), 3, conn)["lores"]


def _rows(conn) -> list[tuple[str, str, list[str]]]:
    """(slug, description as text, corrected Lores) of every background."""
    out = []
    for row in conn.execute(
        "SELECT b.background_slug AS slug, b.trained_skills, e.description FROM background_boosts b "
        "JOIN entries e ON e.slug = b.background_slug AND e.pack = 'backgrounds'"
    ):
        prose = re.sub(r"@UUID\[[^\]]*\]\{([^}]*)\}", r"\1", row["description"] or "")
        prose = html.unescape(re.sub(r"<[^>]+>", " ", prose))
        lores = background_skills.apply(row["slug"], json.loads(row["trained_skills"] or "{}"))["lore"]
        out.append((row["slug"], prose, lores))
    return out


def test_no_background_lore_is_blank_or_malformed(conn):
    for slug, _, lores in _rows(conn):
        for lore in lores:
            assert re.fullmatch(r"[A-Z][\w'’ -]* Lore|Lore (skill )?[a-z][\w ]+", lore.strip()), (slug, lore)


def test_a_lore_the_description_grants_outright_is_recorded(conn):
    """Audits `MISSING_LORES`: a new upstream omission fails here."""
    missing = []
    for slug, prose, lores in _rows(conn):
        for sentence in re.findall(r"[^.]*\btrained in[^.]*\bLore\b[^.]*", prose):
            # A choice, or a grant that depends on something else.
            if re.search(r"\b(or|either|choice|choose|one of|such as|following|If you|For the)\b", sentence):
                continue
            named = re.findall(r"\b([A-Z][\w'-]*(?: (?:of )?[A-Z][\w'-]*)*) Lore\b", sentence)
            missing += [(slug, n) for n in named if f"{n} Lore" not in lores]
    # Said as "This Fiend Lore skill", and Brevic Noble's depend on the lineage.
    assert [row for row in missing if row[0] not in ("once-possessed", "brevic-noble")] == []


@pytest.mark.parametrize(("background", "lore"), NAMED.items())
def test_an_omitted_lore_reaches_every_reader(conn, background, lore):
    name = background.replace("-", " ").title()
    listed = next(r for r in build_tools.list_backgrounds(name, include_legacy=True) if r["slug"] == background)
    assert listed["trained_skills"]["lore"] == [f"{lore} Lore"]
    assert _lores(conn, background) == [[lore, 2]]
    character = {"class": "Fighter", "background": name, "level": 10, "lores": []}
    assert any(f"'{lore} Lore'" in w for w in build_tools._validate_fixed_trained_skills(character))
    assert f"{lore} Lore" in sheet._level1_skill_training(character, safe=False)[0]


def test_a_blank_lore_is_a_choice_the_player_makes(conn):
    row = next(r for r in build_tools.list_backgrounds("Overburn Emissary") if r["slug"] == "overburn-emissary")
    assert row["trained_skills"]["lore"] == ["Lore skill related to a specific settlement in the Darklands"]
    assert _lores(conn, "overburn-emissary") == []
    character = {"class": "Fighter", "background": "Overburn Emissary", "level": 1, "lores": []}
    assert any("own choosing" in w for w in build_tools._validate_fixed_trained_skills(character))
    character["lores"] = [["Lattiskar", 2]]
    assert not any("own choosing" in w for w in build_tools._validate_fixed_trained_skills(character))


def test_upstream_wins_once_it_names_the_lore():
    trained = {"fixed": [], "lore": ["Scribing Lore"]}
    assert background_skills.apply("bookish-providence", trained) == trained
    assert background_skills.apply("acolyte", {"fixed": ["religion"], "lore": [""]})["lore"] == []


def test_a_pick_raises_a_multi_word_lore_the_background_granted(conn):
    background = next(slug for slug, _, lores in _rows(conn) if lores == ["Plane of Fire Lore"])
    pick = {"slot": "skillIncrease", "pick": "plane-of-fire"}
    assert _lores(conn, background, pick) == [["Plane of Fire", 4]]
    assert _lores(conn, background, {**pick, "slot": "skillTraining"}) == [["Plane of Fire", 2]]


@pytest.mark.parametrize("name", ["Plane of Fire", "Plane of Fire Lore", "Lore: Plane of Fire", "plane-of-fire-lore"])
def test_import_records_one_slug_for_any_form(name):
    assert character_import._lore_slug(name) == "plane-of-fire"


def test_a_pick_prints_any_background_lore_as_the_background_does(conn):
    """A slug's hyphens are spaces in some names and part of others."""
    names = {lore.removesuffix(" Lore") for _, _, lores in _rows(conn) for lore in lores if lore.endswith(" Lore")}
    assert {"Fortune-Telling", "Hero-God", "Plane of Fire", "Ley Line"} <= names
    slugs = {character_import._lore_slug(name): name for name in names}
    assert {slug: character_replay._lore_key(conn, slug) for slug in slugs} == slugs


@pytest.mark.parametrize(
    ("pick", "name"),
    [("plane-of-dreams", "Plane of Dreams"), ("zon-kuthon", "Zon-Kuthon"), ("warfare", "Warfare")],
)
def test_a_lore_known_only_from_a_pick_is_named_readably(conn, pick, name):
    state = character_replay.at_level(_document("acolyte", [{"slot": "skillTraining", "pick": pick}]), 3, conn)
    assert [name, 2] in state["lores"]
    assert [f"{name} Lore", None, "Skill Training", 3, "Skill Training"] in state["feats"]


def _described(conn) -> list[tuple[str, dict, str]]:
    return [
        (row["slug"], json.loads(row["trained_skills"] or "{}"), row["description"] or "")
        for row in conn.execute(
            "SELECT b.background_slug AS slug, b.trained_skills, e.description FROM background_boosts b "
            "JOIN entries e ON e.slug = b.background_slug AND e.pack = 'backgrounds' ORDER BY 1"
        )
    ]


def test_every_lore_left_to_the_player_is_read(conn):
    """A background with no Lore recorded either has a choice in its text or
    doesn't mention a Lore at all."""
    unread = [
        slug for slug, trained, text in _described(conn)
        if not background_skills.apply(slug, trained, text)["lore"] and re.search(r"\bLore\b", text)
    ]
    assert unread == []


def test_the_defaults_that_another_lore_can_replace(conn):
    assert {
        slug for slug, trained, text in _described(conn)
        if any(lore and background_skills.replaceable(lore, text) for lore in trained.get("lore") or [])
    } == {
        "academic-scion", "convocation-scout", "ghostwriter", "library-dweller", "party-scholar",
        "respected-mentor", "school-medic", "star-athlete", "waste-walker", "working-student",
    }
