"""An uncommon spell or item the character's own options grant needs no boon (#47).

"Standard" options follow the usual rules, so an uncommon one needs access, and
another choice can give it (https://2e.aonprd.com/PFS.aspx). AoN rates every
spell and item named here Standard.
"""

from __future__ import annotations

import json

import pytest

from pf2e_mcp.server import access, build_tools, pfs, rules_tools


def _build(cls: str, *, level: int = 1, feats=(), specials=(), focus=(), slots=(), innate=(), **extra) -> dict:
    casters = [
        {
            "name": kind, "magicTradition": "occult", "spellcastingType": kind, "innate": kind == "innate",
            "ability": "cha", "proficiency": 2, "spells": [{"spellLevel": 1, "list": list(spells)}],
        }
        for kind, spells in (("spontaneous", slots), ("innate", innate)) if spells
    ]
    return {
        "name": "Test", "class": cls, "ancestry": "Human", "background": "Acolyte", "level": level,
        "abilities": dict.fromkeys(("str", "dex", "con", "int", "wis", "cha"), 10),
        "feats": [[f, None, "Class Feat", level] for f in feats], "specials": list(specials),
        "spellCasters": casters, "proficiencies": {},
        "focus": {"occult": {"cha": {"focusCantrips": [], "focusSpells": list(focus)}}},
        **extra,
    }


def _report(character: dict) -> dict:
    return build_tools.validate_build(character, pfs_legal_only=True)["pfs"]


def _names(report: dict, key: str) -> set[str]:
    return {entry["name"] for entry in report[key]}


BARD_SPELLS = ["Courageous Anthem", "Counter Performance", "Lingering Composition", "Uplifting Overture",
               "Fortissimo Composition"]
BARD_FEATS = ["Lingering Composition", "Uplifting Overture", "Fortissimo Composition"]


def test_composition_spells_are_accessible(conn):
    report = _report(_build("Bard", level=8, feats=BARD_FEATS, focus=BARD_SPELLS))
    assert report["legal"] and not report["unchecked"], report


def test_composition_spells_are_accessible_in_a_native_document(conn, minimal):
    minimal["identity"]["currentLevel"] = 8
    minimal["build"] = {
        "ancestry": "human", "heritage": "versatile-human", "background": "acolyte", "class": "bard",
    }
    minimal["plan"] = [
        {"level": 1},
        *({"level": lvl, "choices": [{"slot": "classFeat", "pick": slug}]} for lvl, slug in (
            (2, "lingering-composition"), (4, "uplifting-overture"), (8, "fortissimo-composition"),
        )),
    ]
    minimal["spellcasting"] = {
        "focusPoints": 3, "focusSpells": [s.lower().replace(" ", "-") for s in BARD_SPELLS],
    }
    report = _report(minimal)
    assert report["legal"] and not report["unchecked"], report
    # Without the feats nothing gives their spells; the class still gives its own.
    minimal["plan"] = [{"level": 1}]
    assert _names(_report(minimal), "needs_access") == set(BARD_FEATS)


@pytest.mark.parametrize("cls, options, spells", [
    ("Animist", {"specials": ["Steward of Stone and Fire"]}, ["Earth's Bile"]),
    ("Champion", {"specials": ["Devotion Spells"]}, ["Lay on Hands"]),
    ("Cleric", {"feats": ["Domain Initiate"]}, ["Fire Ray"]),
    ("Druid", {"specials": ["Storm Order"]}, ["Tempest Surge"]),
    ("Magus", {"specials": ["Laughing Shadow"]}, ["Dimensional Assault"]),
    ("Monk", {"feats": ["Qi Spells"]}, ["Inner Upheaval", "Qi Rush"]),
    ("Oracle", {"specials": ["Flames"]}, ["Incendiary Aura"]),
    ("Psychic", {"specials": ["The Tangible Dream"]}, ["Imaginary Weapon"]),
    ("Ranger", {"feats": ["Initiate Warden"]}, ["Gravity Weapon"]),
    ("Sorcerer", {"specials": ["Bloodline: Aberrant"]}, ["Tentacular Limbs"]),
    ("Summoner", {}, ["Evolution Surge", "Boost Eidolon"]),
    ("Witch", {"specials": ["Faith's Flamekeeper"]}, ["Patron's Puppet", "Stoke the Heart"]),
    ("Wizard", {"specials": ["School of Ars Grammatica"]}, ["Protective Wards"]),
    ("Fighter", {"feats": ["Blessed One Dedication"]}, ["Lay on Hands"]),
])
def test_every_focus_casting_class_has_access_to_its_spells(conn, cls, options, spells):
    report = _report(_build(cls, focus=spells, **options))
    assert not (_names(report, "needs_access") | _names(report, "unchecked")) & set(spells), report
    assert set(spells) <= _names(_report(_build("Rogue", focus=spells)), "needs_access")


def test_an_unrecorded_choice_leaves_its_spells_open(conn):
    report = _report(_build("Sorcerer", focus=["Tentacular Limbs", "Tempest Surge"]))
    assert "Bloodline: Aberrant" in next(
        e["reason"] for e in report["unchecked"] if e["name"] == "Tentacular Limbs"
    )
    assert _names(report, "needs_access") == {"Tempest Surge"}


def test_only_focus_spells_no_text_lists_are_unaccounted_for(conn):
    """Whatever isn't recognized would be reported on a legal build."""
    entries = conn.execute(
        "SELECT description FROM entries WHERE pack IN ('feats', 'class-features') AND description IS NOT NULL"
    ).fetchall()
    grants = access.Grants([dict(e) for e in entries])
    left = [
        r for r in conn.execute(
            "SELECT id, name, slug, pack, type, traits, is_remaster FROM entries WHERE pack = 'spells' "
            "AND rarity = 'uncommon' AND traits LIKE '%\"focus\"%'"
        ).fetchall() if not grants.covers(dict(r))
    ]
    # Remaster ones left: Howl of the Wild's warden spells, "another you have
    # access to" in Initiate Warden's words, which no entry says how to get.
    assert {t for r in left if r["is_remaster"] for t in json.loads(r["traits"])} >= {"ranger"}
    assert all("ranger" in r["traits"] for r in left if r["is_remaster"]), [r["name"] for r in left]


# ------------------------------------------------------ what stays reported


def test_a_freely_picked_uncommon_spell_needs_access(conn):
    character = _build("Bard", level=12, slots=["Teleport", "Soothe"], focus=["Courageous Anthem"])
    result = build_tools.validate_build(character, pfs_legal_only=True)
    report = result["pfs"]
    assert _names(report, "needs_access") == {"Teleport"}
    assert not report["requires_boon"] and not report["legal"]
    assert any("'Teleport' needs access" in w for w in result["warnings"])


def test_casting_a_spell_innately_does_not_teach_it(conn):
    # "You can cast teleport as an innate occult spell."
    feats = ["Bend Space"]
    innate = _report(_build("Bard", level=17, feats=feats, innate=["Teleport"]))
    assert _names(innate, "needs_access") == {"Bend Space"}, "the feat is itself uncommon"
    assert "Teleport" in _names(_report(_build("Bard", level=17, feats=feats, slots=["Teleport"])), "needs_access")


@pytest.mark.parametrize("status", ["restricted", "limited"])
def test_a_rating_wins_over_a_grant(conn, monkeypatch, status):
    monkeypatch.setattr(pfs, "load_overrides", lambda: {
        "courageous anthem": {"status": status}, "wayfinder": {"status": status},
    })
    report = _report(_build("Bard", focus=["Courageous Anthem"], equipment=[["Wayfinder", 1]]))
    assert _names(report, "requires_boon") == {"Courageous Anthem", "Wayfinder"}


@pytest.mark.parametrize("html, learned, cast_only", [
    ("<p>You learn the {} composition cantrip.</p>", True, False),
    ("<p><strong>Bloodline Spells</strong> initial: {}; advanced: other</p>", True, False),
    ("<p>Add {} to your spell list.</p>", True, False),
    ("<p>You can cast {} as an innate occult spell once per day.</p>", False, True),
    ("<p>When you cast {}, your allies gain temporary Hit Points.</p>", False, False),
    ("<p>If you gain the {} cantrip, you can apply this benefit to it.</p>", False, False),
    ("<p>You gain the effects of {}.</p>", False, False),
    ("<p>If you gain the opposing trait, you lose it until you complete an {} ritual.</p>", False, False),
])
def test_a_mention_is_not_a_grant(html, learned, cast_only):
    link = "@UUID[Compendium.pf2e.spells-srd.Item.abc123]{Some Spell}"
    assert access.spells_given(html.format(link)) == ({"abc123"} if learned else set(), {"abc123"} if cast_only else set())


# ------------------------------------------------------------------- items


def test_every_pathfinder_has_access_to_a_wayfinder(conn):
    report = _report(_build("Fighter", equipment=[["Wayfinder", 1]]))
    assert report["legal"], report
    entry = next(e for e in rules_tools.rules_search("Wayfinder", pack="equipment") if e["name"] == "Wayfinder")
    assert entry["pfs"]["status"] == "legal" and entry["pfs"]["source"] == "access"


def test_another_access_line_is_not_society_membership():
    for text in ("Member of the Bellflower Network", "member of the Pathfinder Society or the Aspis Consortium", None):
        assert pfs.pfs_status("X", "uncommon", {}, text)["status"] == "needs_access"


def test_a_weapon_familiarity_feat_gives_access(conn):
    # The example on AoN's PFS page: Gnome Weapon Familiarity and gnome weapons.
    weapons = [{"name": "Gnome Hooked Hammer"}]
    assert "Gnome Hooked Hammer" in _names(_report(_build("Fighter", weapons=weapons)), "needs_access")
    familiar = _build("Fighter", feats=["Gnome Weapon Familiarity"], weapons=weapons)
    assert "Gnome Hooked Hammer" not in _names(_report(familiar), "needs_access")
