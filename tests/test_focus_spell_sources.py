"""Where a focus spell comes from (#146): the domains of a deity and their
spells, what else gives one, the tradition it has, and spells off the list of
the entry that has them."""

from __future__ import annotations

import copy
import json

import pytest

from pf2e_mcp.server import access, build_tools, character, character_import, character_replay, domains, rules_tools

ABILITIES = dict.fromkeys(("str", "dex", "con", "int", "wis", "cha"), 10)


@pytest.fixture
def domain_data(conn):
    if not domains.spells(conn):
        pytest.skip("This database was ingested before domains were linked to their spells; re-run the ingestion.")


def _build(cls: str, focus, *, feats=(), specials=(), level: int = 1, deity: str | None = None, **extra) -> dict:
    return {
        "name": "Test", "class": cls, "ancestry": "Human", "background": "Acolyte", "level": level,
        "abilities": dict(ABILITIES), "deity": deity, "feats": [[f, None, "Class Feat", level] for f in feats],
        "specials": list(specials), "spellCasters": [], "proficiencies": {},
        "focus": {"divine": {"wis": {"focusCantrips": [], "focusSpells": list(focus)}}}, **extra,
    }


def _native(cls: str, *, level: int = 1, feats=(), subclasses=None, deity=None, **spellcasting) -> dict:
    return {
        "schemaVersion": 1,
        "identity": {"name": "Test", "currentLevel": level},
        "build": {
            "ancestry": "human", "heritage": "versatile-human", "background": "acolyte", "class": cls,
            "subclasses": subclasses or {}, **({"deity": deity} if deity else {}),
        },
        "plan": [
            {"level": n, "choices": [{"slot": "classFeat", "pick": f} for at, f in feats if at == n]}
            for n in range(1, level + 1)
        ],
        "spellcasting": spellcasting,
    }


def _warnings(record: dict) -> dict[str, str]:
    """Each focus spell warned of, with the rest of the warning."""
    found = [w for w in build_tools.validate_build(record)["warnings"] if w.startswith("Nothing recorded gives the focus")]
    return {w.partition("focus spell '")[2].partition("'. ")[0]: w.partition("'. ")[2] for w in found}


# ----------------------------------------------------------------- domains


def test_every_domain_has_an_initial_and_an_advanced_spell(conn, domain_data):
    rows = conn.execute(
        "SELECT domain, kind, variant, level FROM domain_spells JOIN entries ON entries.id = spell_id"
    ).fetchall()
    own = sorted((r["domain"], r["kind"]) for r in rows if not r["variant"])
    named = {r["domain"] for r in rows}
    assert len(named) >= 61 and own == sorted((d, k) for d in named for k in ("initial", "advanced"))
    assert {(r["kind"], r["level"]) for r in rows} == {("initial", 1), ("advanced", 4)}
    assert {r["variant"] for r in rows} == {None, "apocryphal", "legacy"}


def test_every_domain_of_a_deity_is_one_of_them(conn, domain_data):
    """Three have the key of an old name: delirium, void and wyrmkin."""
    known = {r[0] for r in conn.execute("SELECT domain FROM domain_spells")}
    granted = {r[0] for r in conn.execute("SELECT domain FROM deity_domains")}
    assert granted <= known and {"disorientation", "nothingness", "dragon"} <= granted


def test_every_domain_spell_belongs_to_a_domain(conn, domain_data):
    rows = conn.execute(
        "SELECT id, name FROM entries WHERE pack = 'spells' AND traits LIKE '%\"cleric\"%' AND traits LIKE '%\"focus\"%'"
    )
    of_domain = domains.spells(conn)
    assert [r["name"] for r in rows if r["id"] not in of_domain] == []


def test_a_deity_shows_its_domains(conn, domain_data):
    shown = rules_tools.rules_get_entry(name="Sarenrae", pack="deities")["mechanics"]
    assert [d["domain"] for d in shown["domains"]] == ["fire", "healing", "sun", "truth"]
    assert shown["domains"][0] == {
        "domain": "fire", "initial_spell": "Fire Ray", "advanced_spell": "Flame Barrier",
        "apocryphal": {"initial_spell": "Cinder Gaze"},
    }
    assert [d["domain"] for d in shown["alternate_domains"]] == ["repose"]
    spell = rules_tools.rules_get_entry(name="Fire Ray", pack="spells")
    assert spell["mechanics"] == {"domain": "fire", "domain_spell": "initial"}


def test_every_mystery_names_domains_that_exist(conn, domain_data):
    known = {d.domain for d in domains.spells(conn).values()}
    mysteries = conn.execute("SELECT name, description FROM entries WHERE other_tags LIKE '%\"oracle-mystery\"%'").fetchall()
    assert mysteries
    for row in mysteries:
        assert len(domains.of_mystery(" ".join(access._sentences(row["description"])), known) or ()) == 4, row["name"]


# ----------------------------------------------------- what gives a domain spell


def test_a_cleric_has_the_spells_of_their_deitys_domains(conn, domain_data):
    spells = ["Fire Ray", "Cinder Gaze", "Cry of Destruction", "Share Burden", "Flame Barrier"]
    found = _warnings(_build("Cleric", spells, feats=["Domain Initiate"], deity="Sarenrae"))
    assert set(found) == {"Cry of Destruction", "Share Burden", "Flame Barrier"}
    assert "destruction domain" in found["Cry of Destruction"] and "fire, healing, sun, truth" in found["Cry of Destruction"]
    assert "Expanded Domain Initiate" in found["Share Burden"]
    assert "advanced spell of the fire domain" in found["Flame Barrier"]
    more = ["Domain Initiate", "Expanded Domain Initiate", "Advanced Domain"]
    assert set(_warnings(_build("Cleric", spells, feats=more, deity="Sarenrae"))) == {"Cry of Destruction"}


def test_nothing_is_said_where_the_domains_are_not_known(conn):
    for deity in (None, "Somebody of the table's own", "Atheists and Free Agents"):
        assert not _warnings(_build("Cleric", ["Cry of Destruction"], feats=["Domain Initiate"], deity=deity)), deity


def test_a_domain_spell_takes_a_feat(conn):
    assert "Domain Initiate" in _warnings(_build("Fighter", ["Fire Ray"]))["Fire Ray"]


def test_splinter_faith_adds_one_domain_from_elsewhere(conn, domain_data):
    feats = ["Domain Initiate", "Splinter Faith"]
    assert not _warnings(_build("Cleric", ["Fire Ray", "Share Burden", "Cry of Destruction"], feats=feats, deity="Sarenrae"))
    two = _build("Cleric", ["Fire Ray", "Cry of Destruction", "Unimpeded Stride"], feats=feats, deity="Sarenrae")
    assert set(_warnings(two)) == {"Cry of Destruction", "Unimpeded Stride"}


def test_a_pantheon_grants_its_own_domains(conn, domain_data):
    row = conn.execute(
        "SELECT e.name, d.domain, s.name AS spell FROM entries e JOIN deity_domains d ON d.deity_id = e.id "
        "AND d.list = 'primary' JOIN domain_spells x ON x.domain = d.domain AND x.kind = 'initial' AND x.variant IS NULL "
        "JOIN entries s ON s.id = x.spell_id WHERE json_extract(e.raw_json, '$.system.category') = 'pantheon' ORDER BY 1, 2"
    ).fetchone()
    assert not _warnings(_build("Cleric", [row["spell"]], feats=["Domain Initiate"], deity=row["name"]))


@pytest.mark.parametrize("cls, feats, specials, right, wrong", [
    ("Champion", ["Deity's Domain"], ["Devotion Spells"], "Fire Ray", "Cry of Destruction"),
    # "Select one domain from your mystery's related domains": Flames has dust, fire, star, sun.
    ("Oracle", ["Domain Acumen"], ["Flames"], "Dazzling Flash", "Cry of Destruction"),
    # "You must select fire, trickery, or tyranny as your domain", whoever the deity is.
    ("Fighter", ["Unholy Pact"], [], "Sudden Shift", "Healer's Blessing"),
    ("Fighter", ["Domain Embodiment"], [], "Share Burden", "Cry of Destruction"),
])
def test_other_entries_offer_other_domains(conn, domain_data, cls, feats, specials, right, wrong):
    found = _warnings(_build(cls, [right, wrong], feats=feats, specials=specials, deity="Sarenrae"))
    assert set(found) == {wrong}


# ------------------------------------------------------- every other source

NATURAL = [
    ("Animist", ["Steward of Stone and Fire"], [], ["Earth's Bile"]),
    ("Bard", [], ["Lingering Composition"], ["Courageous Anthem", "Counter Performance", "Lingering Composition"]),
    ("Champion", [], [], ["Lay on Hands"]),
    ("Cleric", [], ["Domain Initiate"], ["Fire Ray"]),
    ("Druid", ["Storm Order"], [], ["Tempest Surge"]),
    ("Magus", ["Laughing Shadow"], [], ["Dimensional Assault"]),
    ("Monk", [], ["Qi Spells"], ["Inner Upheaval"]),
    ("Oracle", ["Flames"], [], ["Incendiary Aura"]),
    ("Psychic", ["The Tangible Dream"], [], ["Imaginary Weapon"]),
    ("Ranger", [], ["Initiate Warden"], ["Gravity Weapon", "Slime Spit"]),
    ("Sorcerer", ["Bloodline: Aberrant"], [], ["Tentacular Limbs"]),
    ("Summoner", [], [], ["Evolution Surge", "Boost Eidolon"]),
    ("Witch", ["Faith's Flamekeeper"], [], ["Patron's Puppet", "Stoke the Heart"]),
    ("Wizard", ["School of Ars Grammatica"], [], ["Protective Wards"]),
]


@pytest.mark.parametrize("level", [1, 20])
def test_no_class_is_warned_about_its_own_spells(conn, level):
    for cls, specials, feats, spells in NATURAL:
        record = _build(cls, spells, feats=feats, specials=specials, level=level, deity="Sarenrae")
        assert not _warnings(record), cls
        if level == 1:
            assert set(_warnings(_build("Rogue", spells))) == set(spells), cls


def test_no_subclass_is_warned_about_the_spells_it_gives(conn):
    """Focus spells, and the slotted ones that may be on another list."""
    classes = [r[0] for r in conn.execute("SELECT class_slug FROM class_progression")]
    spells = {r["id"]: dict(r) for r in conn.execute("SELECT id, name, slug, pack, type, traits FROM entries WHERE pack = 'spells'")}
    checked = 0
    for row in conn.execute(
        "SELECT name, slug, description, other_tags, traits FROM entries WHERE pack = 'class-features' "
        "AND description LIKE '%spells-srd%' AND other_tags LIKE '[\"%' AND other_tags NOT LIKE '%class-archetype%'"
    ).fetchall():
        tag = json.loads(row["other_tags"])[0]
        cls = next((c for c in classes if tag.startswith(f"{c}-")), None)
        given = [spells[i] for i in access.spells_given(row["description"])[0] if i in spells]
        if not cls or not given:
            continue
        grants = access.CharacterGrants(conn, _build(cls.capitalize(), [], specials=[row["name"]], level=20))
        assert [s["name"] for s in given if not grants.covers(s, slotted=True)] == [], row["name"]
        checked += 1
    assert checked > 60


def test_a_spell_from_elsewhere_says_what_gives_it(conn):
    found = _warnings(_build("Cleric", ["Tempest Surge", "Lay on Hands"], deity="Sarenrae"))
    assert found["Tempest Surge"] == "It comes from Storm Order."
    assert "Devotion Spells" in found["Lay on Hands"] and "Blessed One Dedication" in found["Lay on Hands"]


def test_an_open_choice_or_a_carried_item_may_give_it(conn):
    assert not _warnings(_build("Sorcerer", ["Tentacular Limbs"]))
    assert not _warnings(_build("Fighter", ["Tempest Surge"], feats=["Druid Dedication", "Order Spell"], level=4))
    piano = {"equipment": [["Phantom Piano", 1]]}
    assert _warnings(_build("Fighter", ["Hymn of Healing"])) and not _warnings(_build("Fighter", ["Hymn of Healing"], **piano))


def test_a_spell_no_text_gives_is_left_alone(conn):
    assert not _warnings(_build("Wizard", ["Physical Boost"]))  # of a school that the Remaster dropped


def test_warden_spells_are_open_to_who_has_the_feat(conn):
    """"Gravity Weapon, Heal Companion, or another warden spell you have access
    to" (Initiate Warden); Howl of the Wild adds spells without a feat."""
    found = _warnings(_build("Ranger", ["Slime Spit", "Canopy Crawler"], feats=["Initiate Warden"], level=6))
    assert found == {"Canopy Crawler": "It comes from Advanced Warden."}
    listed = build_tools.list_available_spells(_build("Ranger", [], feats=["Initiate Warden"]), "primal")["focus_spells"]
    assert {s["name"] for s in listed} >= {"Gravity Weapon", "Heal Companion", "Slime Spit"}
    assert "Snare Hopping" not in {s["name"] for s in listed}, "it has a feat of its own"
    assert all(s["rank"] == 1 and s["given_by"] == ["Initiate Warden"] for s in listed)
    report = build_tools.validate_build(_build("Ranger", ["Slime Spit"], feats=["Initiate Warden"]), pfs_legal_only=True)["pfs"]
    assert report["needs_access"] == []


def test_what_needs_access_says_what_gives_it(conn):
    report = build_tools.validate_build(_build("Rogue", ["Slime Spit", "Tempest Surge"]), pfs_legal_only=True)["pfs"]
    assert {e["name"]: e["access"] for e in report["needs_access"]} == {
        "Slime Spit": "It comes from Initiate Warden.", "Tempest Surge": "It comes from Storm Order.",
    }


# ----------------------------------------------------------------- tradition

QI = [(1, "qi-spells")]


def _focus(conn, document: dict) -> tuple[dict[str, str], list[str]]:
    built = character_replay.at_level(document, None, conn)
    spells = {
        name: tradition for tradition, by_ability in built["focus"].items() for block in by_ability.values()
        for name in block["focusSpells"] + block["focusCantrips"]
    }
    return spells, [n for n in built["_derivation"]["notes"] if "as the player decides" in n]


def test_qi_spells_are_divine_or_occult_never_the_slots_tradition(conn):
    wizard = {"name": "Wizard", "tradition": "arcane", "type": "prepared", "ability": "int"}
    document = _native("monk", level=2, feats=[*QI, (2, "wizard-dedication")], focusSpells=["qi-rush"], entries=[wizard])
    spells, notes = _focus(conn, document)
    assert spells == {"Qi Rush": "divine"} and len(notes) == 1 and "divine or occult" in notes[0]
    chosen = {"name": "Qi", "tradition": "occult", "type": "focus", "spells": {"1": ["qi-rush"]}}
    document["spellcasting"] = {"entries": [wizard, chosen]}
    assert _focus(conn, document) == ({"Qi Rush": "occult"}, [])
    exported = character_import.to_pathbuilder(document, 2, conn)["build"]["focus"]
    assert exported["occult"]["wis"]["focusSpells"] == ["Qi Rush"]


def test_a_vindicators_warden_and_domain_spells_are_divine(conn):
    """"You learn warden spells as divine spells instead of primal spells.\""""
    spells = {"focusSpells": ["gravity-weapon", "fire-ray"], "focusPoints": 2}
    feats = [(1, "initiate-warden"), (2, "vindicator-dedication"), (4, "domain-initiate")]
    ranger = _native("ranger", level=4, feats=feats[:1], focusSpells=["gravity-weapon"])
    vindicator = _native(
        "ranger", level=4, feats=feats, subclasses={"ranger-hunters-edge": ["vindicator"]}, deity="sarenrae", **spells
    )
    assert _focus(conn, ranger)[0] == {"Gravity Weapon": "primal"}
    assert _focus(conn, vindicator)[0] == {"Gravity Weapon": "divine", "Fire Ray": "divine"}
    exported = character_import.to_pathbuilder(vindicator, 4, conn)["build"]["focus"]
    assert set(exported) == {"divine"}


@pytest.mark.parametrize("cls, feats, spell, tradition", [
    # "Shadowdancer focus spells are occult spells."
    ("rogue", [(2, "shadowdancer-dedication"), (10, "shadow-magic")], "shadow-jump", "occult"),
    # "Your ki spells from Student of Perfection are occult spells", of a later feat's spell.
    ("monk", [(2, "student-of-perfection-dedication"), (6, "perfect-ki-adept")], "unblinking-flame-revelation", "occult"),
    # "You gain the domain's initial domain spell as a devotion spell."
    ("wizard", [(2, "champion-dedication"), (4, "deitys-domain")], "fire-ray", "divine"),
    # "of the same tradition as the spells you used to meet [...] prerequisites"
    ("wizard", [(2, "shadowcaster-dedication")], "cloak-of-shadow", "arcane"),
])
def test_what_gives_a_focus_spell_states_its_tradition(conn, cls, feats, spell, tradition):
    slots = [{"name": "W", "tradition": "arcane", "type": "prepared", "ability": "int"}] if cls == "wizard" else []
    document = _native(cls, level=10, feats=feats, deity="sarenrae", focusSpells=[spell], entries=slots)
    assert set(_focus(conn, document)[0].values()) == {tradition}


# ------------------------------------------------- spells off the entry's list


def _off_list(conn, document: dict) -> set[str]:
    issues = character.validate_document(document, conn=conn)["issues"]
    return {i["message"].partition(" isn't on the")[0] for i in issues if i["code"] == "spell_tradition"}


@pytest.mark.parametrize("cls, tradition, kind, spells, options, off", [
    ("wizard", "arcane", "prepared", ["heal", "force-barrage"], {}, {"Heal"}),
    ("cleric", "divine", "prepared", ["breathe-fire", "heal"], {"deity": "sarenrae"}, set()),
    ("cleric", "divine", "prepared", ["breathe-fire", "heal"], {"deity": "iomedae"}, {"Breathe Fire"}),
    ("sorcerer", "divine", "spontaneous", ["charm"], {}, set()),  # some bloodline's gift, perhaps
    ("sorcerer", "occult", "spontaneous", ["heal"], {"subclasses": {"sorcerer-bloodline": ["bloodline-aberrant"]}}, {"Heal"}),
    ("wizard", "arcane", "prepared", ["heal"], {"feats": [(1, "adapted-cantrip")]}, set()),
    ("bard", "occult", "innate", ["breathe-fire"], {}, set()),
])
def test_spells_off_the_list_need_something_that_gives_them(conn, cls, tradition, kind, spells, options, off):
    entry = {"name": "Own", "tradition": tradition, "type": kind, "spells": {"1": spells}}
    assert _off_list(conn, _native(cls, entries=[entry], **options)) == off


def test_the_exceptions_are_real_entries(conn):
    slugs = {r[0] for r in conn.execute("SELECT slug FROM entries WHERE pack IN ('feats', 'class-features')")}
    assert access.OPENS_OTHER_LISTS <= slugs


def test_the_sample_characters_have_no_such_warning(conn):
    from pathlib import Path

    from pf2e_mcp.server.character import load
    for path in sorted((Path(__file__).parent / "library").glob("*/*.yaml")):
        document = copy.deepcopy(load(path))
        assert not _warnings(document) and not _off_list(conn, document), path.name


# ------------------------------------------------- how many domain spells


def _excess(record: dict) -> list[str]:
    return [w for w in build_tools.validate_build(record)["warnings"] if "domain spells, but" in w]


@pytest.mark.parametrize("cls, feats, specials, spells, allowed", [
    # "Select one domain [...]. You can select this feat multiple times."
    ("Cleric", ["Domain Initiate"], ["Warpriest"], ["Fire Ray", "Healer's Blessing"], 1),
    ("Cleric", ["Domain Initiate"] * 2, ["Warpriest"], ["Fire Ray", "Healer's Blessing"], None),
    ("Cleric", ["Domain Initiate"], ["Warpriest"], ["Fire Ray"], None),
    # Cloistered clerics have the feat from their doctrine as well.
    ("Cleric", [], ["Cloistered Cleric"], ["Fire Ray", "Healer's Blessing"], 1),
    ("Cleric", ["Domain Initiate"], ["Cloistered Cleric"], ["Fire Ray", "Healer's Blessing"], None),
    # Nor may a cleric without a doctrine on record be said not to have it.
    ("Cleric", ["Domain Initiate"], [], ["Fire Ray", "Healer's Blessing"], None),
    # An advanced spell is counted apart from the initial ones.
    ("Cleric", ["Domain Initiate", "Advanced Domain"], ["Warpriest"], ["Fire Ray", "Flame Barrier"], None),
    ("Cleric", ["Domain Initiate"] * 2 + ["Advanced Domain"], ["Warpriest"],
     ["Fire Ray", "Healer's Blessing", "Flame Barrier", "Rebuke Death"], 1),
    # "Two initial or advanced domain spells", chosen every day.
    ("Cleric", ["Domain Initiate", "Domain Embodiment"], ["Warpriest"], ["Fire Ray", "Healer's Blessing"], None),
    ("Champion", ["Deity's Domain"], [], ["Fire Ray", "Healer's Blessing"], 1),
])
def test_each_domain_spell_takes_a_choice_of_its_own(conn, domain_data, cls, feats, specials, spells, allowed):
    found = _excess(_build(cls, spells, feats=feats, specials=specials, level=14, deity="Sarenrae"))
    assert len(found) == (allowed is not None), found
    if allowed:
        assert f"choose only {allowed} of them" in found[0]


def test_a_feat_for_other_domains_makes_no_room(conn, domain_data):
    """Liberty's Promise is for freedom, truth or zeal, not for fire."""
    spells = ["Fire Ray", "Healer's Blessing", "Word of Truth"]
    feats = ["Domain Initiate", "Liberty's Promise"]
    [found] = _excess(_build("Cleric", spells, feats=feats, specials=["Warpriest"], level=14, deity="Sarenrae"))
    assert found.startswith("Fire Ray and Healer's Blessing are 2 initial domain spells")
    assert "choose only 1 of them (Domain Initiate)" in found
    feats = [(6, "libertys-promise")]
    chosen = {"focusSpells": ["fire-ray", "healers-blessing"], "focusPoints": 2}
    doctrine = {"cleric-doctrine": "cloistered-cleric"}
    document = _native("cleric", level=6, feats=feats, subclasses=doctrine, deity="sarenrae", **chosen)
    [found] = _excess(document)
    assert "choose only 1 of them (Domain Initiate)" in found
    document["spellcasting"]["focusSpells"][1] = "word-of-truth"
    assert not _excess(document)


def test_the_doctrine_alone_gives_a_domain_spell(conn, domain_data):
    assert not _warnings(_build("Cleric", ["Fire Ray"], specials=["Cloistered Cleric"], deity="Sarenrae"))


def test_domain_spells_of_a_document_are_counted_too(conn, domain_data):
    spells = {"focusSpells": ["fire-ray", "healers-blessing"], "focusPoints": 2}
    doctrine = {"cleric-doctrine": "cloistered-cleric"}
    one = _native("cleric", subclasses=doctrine, deity="sarenrae", **spells)
    two = _native("cleric", feats=[(1, "domain-initiate")], subclasses=doctrine, deity="sarenrae", **spells)
    assert len(_excess(one)) == 1 and not _excess(two)
