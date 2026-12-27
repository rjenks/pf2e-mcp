"""How many spells a character can have prepared, or know, and whether the
spells recorded on them fit (#16).

Prepared casters fill each slot with one spell. For the rest, "each time you
get a spell slot, you add a spell to your spell repertoire of the same rank"
(the Spell Repertoire feature of every spontaneous class: bard, oracle,
psychic, sorcerer and summoner, AoN Classes.aspx?ID=32, 61, 68, 62 and 77), so
one table of slots answers both questions.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable, Iterator

from . import class_archetypes
from . import hit_points
from . import pf2e_math as m

#: Rank of slot -> the character level it arrives at, once the feat is taken
#: (Player Core pg. 215, "Spellcasting Archetypes", AoN Rules.aspx?ID=2132).
#: The first of each comes with the feat, whatever its level.
_ARCHETYPE_BENEFITS = {
    "basic": {1: 1, 2: 6, 3: 8},
    "expert": {4: 1, 5: 14, 6: 16},
    "master": {7: 1, 8: 20},
}
_BENEFIT_RE = re.compile(r"gain the (basic|expert|master) spellcasting\b", re.IGNORECASE)
_SECOND_10TH_RE = re.compile(r"gain an additional 10th-rank spell slot", re.IGNORECASE)
_BREADTH_RE = re.compile(r"for each spell rank other than your two highest", re.IGNORECASE)

#: What a class feature adds to the class's own table, as (cantrips, spells of
#: each rank): a wizard's curriculum (Wizard Spellcasting), an oracle's granted
#: spells (Mystery) and a psychic's (Conscious Mind). No mystery grants a spell
#: of every rank, so an oracle's is an upper limit. None of them reach 10th
#: rank. A sorcerer's bloodline spells are already among those the table counts
#: (Spell Repertoire: "your first new spell is always the sorcerous gift").
_CLASS_EXTRAS = {"wizard": (1, 1), "oracle": (1, 1), "psychic": (3, 1)}

#: Text of an option that changes how many spells fit, to name as a possible
#: explanation. Not evidence that it does: the wording varies too much.
_MORE_SPELLS_RE = re.compile(
    r"\b(?:additional|extra|bonus|trade)\b[^.]{0,60}\b(?:spell slots?|cantrips?)\b"
    r"|\bspell slots?\b[^.]{0,40}\badditional\b"
    r"|(?<!when you )\badd\b[^.]{0,80}\bto your (?:spell )?repertoire\b",
    re.IGNORECASE,
)


#: The ways an item's text gives slots for as long as it is used (#145): a Ring
#: of Wizardry ("have two additional 2nd-rank and one additional 1st-rank arcane
#: spell slot each day"), an Endless Grimoire ("allowing you to prepare an
#: additional 1st-rank spell") and a Branch Attendant's Mask ("add the associated
#: cantrip to your prepared cantrips"). tests/test_spell_capacity.py holds what
#: they find against every item, and names the items they leave out.
_ITEM_SLOTS_RE = re.compile(
    r"\bhave ((?:(?:one|two) additional \d+\w\w-rank(?: and )?)+) (arcane|divine|occult|primal) spell slots? each day"
)
_ITEM_SPELL_RE = re.compile(r"\ballowing you to prepare an additional (\d+)\w\w-rank spell\b")
_ITEM_CANTRIP_RE = re.compile(
    r"\badd the associated cantrip to your prepared cantrips\b.*?\bfrom the (\w+) or (\w+) lists", re.DOTALL
)
_ONE_PER_DAY_RE = re.compile(r"\bspell slots from more than one ([\w ]+?) per day\b")
_TRADITIONS = frozenset({"arcane", "divine", "occult", "primal"})


@dataclass(frozen=True)
class ItemSlots:
    """The slots one item gives, by rank, 0 for a cantrip."""

    name: str
    ranks: dict[int, int]
    traditions: frozenset[str]
    #: Whether they go to someone who prepares spells only.
    prepared: bool
    #: Of the items that share this, a character uses one a day.
    group: str
    in_use: bool = True


def slots_from_item(name: str, system: dict[str, Any], in_use: bool = True) -> ItemSlots | None:
    """What an item's text gives, or None for one without slots."""
    text = _text((system.get("description") or {}).get("value"))
    if found := _ITEM_SLOTS_RE.search(text):
        given = {
            int(rank): 1 if count == "one" else 2
            for count, rank in re.findall(r"(one|two) additional (\d+)", found[1])
        }
        group = _ONE_PER_DAY_RE.search(text)
        return ItemSlots(name, given, frozenset({found[2]}), False, group[1] if group else name, in_use)
    if found := _ITEM_SPELL_RE.search(text):
        # "No one can use more than one grimoire per day" (AoN Rules.aspx?ID=1494).
        # It is read during the daily preparations, so it can be in a backpack.
        return ItemSlots(name, {int(found[1]): 1}, _TRADITIONS, True, "grimoire")
    if found := _ITEM_CANTRIP_RE.search(text):
        return ItemSlots(name, {0: 1}, frozenset(found.groups()), True, name, in_use)
    return None


def item_slots(conn: sqlite3.Connection, character: dict[str, Any]) -> list[ItemSlots]:
    """The items on record that give spell slots, those not in use included.
    One with the invested trait has to be invested. Where a character can only
    use one, that is the one with the highest slots."""
    found = [
        item for entry, in_use in hit_points.worn(conn, character)
        if (item := slots_from_item(entry["name"], entry["system"], in_use))
    ]
    best: dict[str, ItemSlots] = {}
    for item in sorted(found, key=lambda item: (item.in_use, max(item.ranks))):
        best[item.group] = item
    return list(best.values())


def _text(html: str | None) -> str:
    text = re.sub(r"@\w+\[[^\]]*\](?:\{([^}]*)\})?", r"\1", re.sub(r"<[^>]+>", " ", html or ""))
    return re.sub(r"\s+", " ", text)


def class_slots(conn: sqlite3.Connection, class_slug: str, level: int) -> dict[str, Any] | None:
    """The class's row of `class_spell_slots`: `{"cantrips": n, "1": n, ...}`,
    plus `"apparition"`, a dict of the same shape, for an animist's second set.
    None for a class without spell slots, or an animist in a database built
    before their table was read."""
    row = conn.execute(
        "SELECT slots FROM class_spell_slots WHERE class_slug = ? AND level = ?", (class_slug, level)
    ).fetchone()
    return (json.loads(row["slots"]) or None) if row else None


def _archetype(
    conn: sqlite3.Connection, character: dict[str, Any], class_slug: str
) -> class_archetypes.Archetype | None:
    """The character's class archetype, if it is one of this class."""
    archetype = class_archetypes.recorded(conn, character)
    return archetype if archetype and class_archetypes.open_to(conn, archetype, class_slug) else None


def character_slots(
    conn: sqlite3.Connection, character: dict[str, Any], class_slug: str, level: int | None = None
) -> dict[str, Any] | None:
    """`class_slots` for one character, with what their class archetype makes of
    it. A rank can then have no slots and still be in it: a wellspring mage
    knows spells of it."""
    level = level or character.get("level") or 1
    slots = class_slots(conn, class_slug, level)
    archetype = _archetype(conn, character, class_slug) if slots else None
    return archetype.slots(slots, level) if archetype and archetype.slots else slots


def ranks(slots: dict[str, Any] | None) -> list[int]:
    """Spell ranks (1+) a row of `class_slots` has slots of, from either set."""
    slots = slots or {}
    return sorted({int(k) for part in (slots, slots.get("apparition") or {}) for k in part if k.isdigit()})


def _recorded_feats(character: dict[str, Any]) -> list[str]:
    return [str(f[0]).strip() for f in character.get("feats") or [] if f and f[0]]


def _feat(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    for candidate in (name, m.strip_trailing_parenthetical(name)):
        if candidate and (
            row := conn.execute(
                "SELECT id, name, description FROM entries WHERE pack = 'feats' AND name = ? COLLATE NOCASE",
                (candidate,),
            ).fetchone()
        ):
            return row
    return None


def _root_feat(conn: sqlite3.Connection, feat: sqlite3.Row) -> str | None:
    """The feat a spellcasting feat's prerequisites lead back to: Expert Wizard
    Spellcasting -> Basic Wizard Spellcasting -> Wizard Dedication. None if it
    has no feat as a prerequisite."""
    root = None
    seen = {feat["id"]}
    while feat:
        named = [
            _feat(conn, name)
            for row in conn.execute(
                "SELECT kind, structured FROM prerequisites WHERE entry_id = ?", (feat["id"],)
            ).fetchall()
            for name in m.referenced_names(row["kind"], json.loads(row["structured"] or "null"))
        ]
        # Vernai Training also names a feat outside the spellcasting chain.
        named = [f for f in named if f and f["id"] not in seen]
        named.sort(key=lambda f: not (_BENEFIT_RE.search(_text(f["description"])) or "Dedication" in f["name"]))
        feat = named[0] if named else None
        if feat:
            seen.add(feat["id"])
            root = feat["name"]
    return root


def archetype_slots(conn: sqlite3.Connection, character: dict[str, Any]) -> dict[str, dict[str, int]]:
    """Spell slots from spellcasting archetypes, `{dedication: {"1": n, ...}}`,
    going by the basic, expert, master and breadth feats taken."""
    level = character.get("level") or 1
    slots: dict[str, dict[str, int]] = {}
    broadened: list[str] = []
    unrooted: str | None = None
    for name in dict.fromkeys(_recorded_feats(character)):
        feat = _feat(conn, name)
        text = _text(feat["description"]) if feat else ""
        benefits = _BENEFIT_RE.findall(text)
        breadth = bool(_BREADTH_RE.search(text)) and "spell slot" in text
        if not benefits and not breadth:
            continue
        source = _root_feat(conn, feat)
        if source is None:
            # Only the gelid shard's feats lack prerequisites, so they belong together.
            source = unrooted = unrooted or feat["name"]
        for tier in benefits:
            for rank, at in _ARCHETYPE_BENEFITS[tier.lower()].items():
                if level >= at:
                    slots.setdefault(source, {})[str(rank)] = 1
        if breadth:
            broadened.append(source)
    for source in broadened:
        for rank in sorted(slots.get(source, {}), key=int)[:-2]:
            slots[source][rank] += 1
    return slots


def _class_capacity(
    slots: dict[str, Any],
    class_slug: str,
    level: int,
    spontaneous: bool,
    names: set[str],
    second_10th: bool,
) -> dict[int, int]:
    """Spells of each rank, 0 for cantrips, the class lets a character have."""
    capacity = {0: slots.get("cantrips") or 0, **{int(k): v for k, v in slots.items() if k.isdigit()}}
    cantrips, each_rank = _CLASS_EXTRAS.get(class_slug, (0, 0))
    if class_slug == "wizard" and "school of unified magical theory" in names:
        cantrips = each_rank = 0  # "You don't have a set curriculum"
    if class_slug == "psychic":
        cantrips += (level >= 6) + (level >= 10)  # the deeper and deepest psi cantrips
    capacity[0] += cantrips
    for rank in capacity:
        if 1 <= rank <= 9:
            capacity[rank] += each_rank
    if class_slug == "bard":
        capacity[1] += 1  # the muse's spell, 1st rank for every muse
    if "cantrip expansion" in names:
        capacity[0] += 2
    if 10 in capacity:
        # The 19th-level feature gives one slot, but has a spontaneous caster
        # "add two common 10th-rank spells to your repertoire". A 20th-level
        # feat gives a second slot, and no more known spells.
        capacity[10] = 2 if spontaneous else capacity[10] + second_10th
    return capacity


def _more_spells(
    conn: sqlite3.Connection, character: dict[str, Any], ignore: set[str], idle: Iterable[str] = ()
) -> list[str]:
    """Recorded options whose text speaks of more slots, cantrips or known
    spells. `idle` has the items that would give slots if they were invested."""
    names = _recorded_feats(character) + [str(s) for s in character.get("specials") or []]
    names += [str(e[0]) for e in character.get("equipment") or [] if isinstance(e, (list, tuple)) and e]
    names = [name for name in names if name not in idle]
    found = [f"{name}, if it were invested and worn" for name in idle]
    for name in dict.fromkeys(names):
        if name.lower() in ignore:
            continue
        rows = conn.execute(
            "SELECT description FROM entries WHERE name = ? COLLATE NOCASE "
            "AND pack IN ('feats', 'class-features', 'equipment')",
            (name,),
        ).fetchall()
        if any(_MORE_SPELLS_RE.search(_text(r["description"])) for r in rows):
            found.append(name)
    return found


def _ordinal(rank: int) -> str:
    return f"{rank}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(rank, 'th') }"


def _recorded_names(character: dict[str, Any]) -> set[str]:
    names = {n.lower() for n in _recorded_feats(character)}
    return names | {str(s).strip().lower() for s in character.get("specials") or []}


def _class_features(conn: sqlite3.Connection, class_slug: str) -> set[str]:
    row = conn.execute(
        "SELECT granted_items FROM class_progression WHERE class_slug = ?", (class_slug,)
    ).fetchone()
    return {g["name"].lower() for g in json.loads(row["granted_items"] or "[]")} if row else set()


def _has_second_10th(conn: sqlite3.Connection, character: dict[str, Any]) -> bool:
    return (character.get("level") or 1) >= 20 and any(
        _SECOND_10TH_RE.search(_text(feat["description"]))
        for name in _recorded_feats(character)
        if (feat := _feat(conn, name))
    )


def _font_slots(level: int) -> int:
    return 4 + (level >= 5) + (level >= 15)


def _font_spells(archetype: class_archetypes.Archetype | None, names: set[str]) -> set[str]:
    """What the slots of a divine font can hold. For a battle harbinger, "you
    can prepare only bane or bless in these slots" (Battle Creed), and Aura
    Enhancement adds two more."""
    if archetype is None or archetype.slug != "battle-creed":
        return {"heal", "harm"}
    return {"bane", "bless"} | ({"benediction", "malediction"} if "aura enhancement" in names else set())


def _sources(
    character: dict[str, Any],
    class_slug: str,
    slots: dict[str, Any] | None,
    spontaneous: bool,
    archetypes: dict[str, dict[str, int]],
    native: bool,
    archetype: class_archetypes.Archetype | None = None,
) -> Iterator[tuple[dict[str, Any], str | None, dict[int, list[str]]]]:
    """(entry, where its slots come from, {rank: lowercased spells}) for each
    `spellCasters` entry. The source is a key of `archetypes`, "class" for the
    class's own entry (the first of its type, or the first of those named after
    the class), "font" for a divine font listed
    apart, "apparition" for an animist's second set, or None."""
    own_pending = bool(slots)
    # A flexible spellcaster prepares spells, and casts them as if spontaneous.
    either = archetype is not None and archetype.slug == "flexible-spell-preparation"
    font = _font_spells(archetype, _recorded_names(character))
    apparitions = bool((slots or {}).get("apparition")) and own_pending
    casters = [c for c in character.get("spellCasters") or [] if isinstance(c, dict)]

    def of_class(caster: dict[str, Any]) -> bool:
        return class_slug in str(caster.get("name") or "").lower() and not caster.get("innate")

    for caster in casters:
        kind = str(caster.get("spellcastingType") or "").lower()
        blocks = caster.get("spells" if native or kind == "spontaneous" else "prepared") or []
        recorded = {int(b.get("spellLevel") or 0): [str(n).lower() for n in b.get("list") or []] for b in blocks}
        source = None
        if kind in ("prepared", "spontaneous") and not caster.get("innate"):
            label = str(caster.get("name") or "").lower()
            source = next((a for a in archetypes if a.lower().removesuffix(" dedication") in label), None)
            listed = {n for spells in recorded.values() for n in spells}
            if source is None and own_pending and (either or spontaneous == (kind == "spontaneous")):
                # Bane and bless are spells a cleric may well prepare besides.
                if class_slug == "cleric" and listed and listed <= font and ("heal" in font or len(casters) > 1):
                    source = "font"
                elif of_class(caster) or not any(map(of_class, casters)):
                    source, own_pending = "class", False
            elif source is None and apparitions and kind == "spontaneous":
                source, apparitions = "apparition", False
        yield caster, source, recorded


def per_day(conn: sqlite3.Connection, character: dict[str, Any], class_slug: str) -> list[list[int]]:
    """Slots of each rank, 0 for cantrips through 10, of every `spellCasters`
    entry of a character replayed from this project's own format, as
    Pathbuilder's `perDay` has them, those from an item such as a Ring of
    Wizardry included. What the slots aren't known for, such as innate spells or
    an archetype's cantrips, gets one for each spell listed, which is what
    Pathbuilder gives an innate spell."""
    slots = character_slots(conn, character, class_slug)
    archetypes = archetype_slots(conn, character)
    entries = list(_sources(
        character, class_slug, slots, "spell repertoire" in _class_features(conn, class_slug), archetypes, True,
        _archetype(conn, character, class_slug),
    ))
    own = _own_slots(conn, character, class_slug, slots, archetypes, entries)
    given = _allot(item_slots(conn, character), entries, own)
    return [
        [found.get(rank, 0) + len(extra.get(rank, [])) for rank in range(11)]
        for found, extra in zip(own, given, strict=True)
    ]


_Entry = tuple[dict[str, Any], str | None, dict[int, list[str]]]


def _own_slots(
    conn: sqlite3.Connection, character: dict[str, Any], class_slug: str, slots: dict[str, Any] | None,
    archetypes: dict[str, dict[str, int]], entries: list[_Entry],
) -> list[dict[int, int]]:
    """The slots by rank of each entry of `_sources`, without those from items."""
    level = character.get("level") or 1
    names = _recorded_names(character)
    archetype = _archetype(conn, character, class_slug)
    rows = []
    for _, source, recorded in entries:
        listed = {rank: len(spells) for rank, spells in recorded.items()}
        if source in archetypes:
            found = {0: listed.get(0, 0), **{int(k): v for k, v in archetypes[source].items()}}
        elif source == "font":
            found = {max(ranks(slots)): _font_slots(level)}
        elif source in ("class", "apparition"):
            table = slots if source == "class" else slots["apparition"]
            found = {0: table.get("cantrips") or 0, **{int(k): v for k, v in table.items() if k.isdigit()}}
            if source == "class":
                if class_slug == "wizard" and _has_curriculum(conn, names, archetype):
                    found = {rank: n + (rank <= 9) for rank, n in found.items()}
                found[0] += 2 * ("cantrip expansion" in names)
                if 10 in found:
                    found[10] += _has_second_10th(conn, character)
        else:
            found = listed
        rows.append(found)
    return rows


def _allot(
    items: list[ItemSlots], entries: list[_Entry], own: list[dict[int, int]]
) -> list[dict[int, list[str]]]:
    """Which entry has the slots of each item in use, as `{rank: [the item of
    each slot]}` for each. "You can divide the spell slots as you wish among your
    various sources of arcane spells" (Ring of Wizardry): one goes to an entry
    with more spells prepared than fit without it, or else to the first. An
    entry whose own slots aren't known gets none, since one slot is assumed for
    each spell in it."""
    given: list[dict[int, list[str]]] = [{} for _ in entries]
    left = [
        {rank: len(spells) - own[i].get(rank, 0) for rank, spells in recorded.items()}
        for i, (_, _, recorded) in enumerate(entries)
    ]
    for item in items:
        if not item.in_use:
            continue
        for rank, count in item.ranks.items():
            fitting = [
                i for i, (caster, source, _) in enumerate(entries)
                if source not in (None, "font") and (rank or source == "class")
                and str(caster.get("magicTradition") or "").lower() in item.traditions
                # "and are capable of preparing spells of the appropriate rank"
                and (not item.prepared or _prepares(caster) and own[i].get(rank))
            ]
            for _ in range(count if fitting else 0):
                to = next((i for i in fitting if _prepares(entries[i][0]) and left[i].get(rank, 0) > 0), fitting[0])
                left[to][rank] = left[to].get(rank, 0) - 1
                given[to].setdefault(rank, []).append(item.name)
    return given


def _prepares(caster: dict[str, Any]) -> bool:
    return str(caster.get("spellcastingType") or "").lower() == "prepared"


def _has_curriculum(
    conn: sqlite3.Connection, names: set[str], archetype: class_archetypes.Archetype | None
) -> bool:
    """Whether a wizard's recorded school gives "one extra curriculum cantrip
    and one extra curriculum spell of each rank" (Wizard Spellcasting)."""
    if archetype and archetype.slug == "war-magic":
        return True  # "You must choose the School of Battle Magic"
    schools = conn.execute(
        """SELECT name FROM entries WHERE pack = 'class-features' AND (other_tags LIKE '%"wizard-arcane-school"%'
           OR other_tags LIKE '%"wizard-elemental-school"%')"""
    )
    return any(
        r["name"].lower() in names for r in schools if r["name"].lower() != "school of unified magical theory"
    )


def _collection(
    recorded: dict[int, list[str]], capacity: dict[int, int], font: int, font_spells: set[str]
) -> tuple[int, int]:
    """How many spells a flexible spellcaster recorded for their collection,
    and how many it holds: "the total number of spell slots you get each day
    from your class spells", of any ranks. Those for the slots of a font are not
    in it, and neither is the 10th-rank one, which works as it always does."""
    ranked = {rank: spells for rank, spells in recorded.items() if 1 <= rank <= 9 and capacity.get(rank)}
    in_font = min(font, sum(n in font_spells for n in ranked.get(max(capacity.keys() - {10}), [])))
    return sum(map(len, ranked.values())) - in_font, sum(n for rank, n in capacity.items() if 1 <= rank <= 9)


def excess_spells(
    conn: sqlite3.Connection, character: dict[str, Any], class_slug: str, native: bool
) -> list[str]:
    """A warning for each rank at which more spells are recorded than fit.

    Only an excess is reported. Leaving a slot empty is allowed, and an
    unfinished list looks the same. Checked are the class's own entry (the
    first of its type, prepared or spontaneous) and entries named after a
    spellcasting archetype the character has. An animist's apparition spells
    are not: the repertoire is whatever the attuned apparitions grant.

    `native` says the character came from this project's own format, whose
    `spells` are what is prepared. A Pathbuilder build has a `prepared` list for
    that, and its `spells` may be everything a prepared caster could choose. One
    with a class archetype is held against the slots it states itself, too: they
    are what Pathbuilder makes of the archetype."""
    if character.get("dualClass"):
        return []
    level = character.get("level") or 1
    names = _recorded_names(character)
    slots = character_slots(conn, character, class_slug)
    archetype = _archetype(conn, character, class_slug)
    features = _class_features(conn, class_slug)
    spontaneous = "spell repertoire" in features
    archetypes = archetype_slots(conn, character)
    second_10th = _has_second_10th(conn, character)
    font_spells = _font_spells(archetype, names)

    entries = list(_sources(character, class_slug, slots, spontaneous, archetypes, native, archetype))
    items = item_slots(conn, character)
    from_items = _allot(items, entries, _own_slots(conn, character, class_slug, slots, archetypes, entries))

    warnings = []
    explanations: list[str] | None = None
    accounted = features | {"cantrip expansion"} | {item.name.lower() for item in items if item.in_use}
    if archetype and archetype.slots:
        accounted |= {archetype.name.lower(), archetype.dedication.lower()}
    for (caster, source, recorded), given in zip(entries, from_items, strict=True):
        label = caster.get("name") or "Spellcasting"
        font = 0
        # "If a feat or other ability adds a spell to your spell repertoire, it
        # wouldn't give you another spell slot, and vice versa" (Spell Repertoire,
        # AoN Classes.aspx?ID=32).
        extra = {rank: len(names) for rank, names in given.items()} if _prepares(caster) else {}
        if source in archetypes:
            # The number of cantrips differs with every dedication.
            recorded.pop(0, None)
            capacity = {int(k): v for k, v in archetypes[source].items()}
            room = f"{source} and its spellcasting feats give"
        elif source == "class":
            if class_slug == "cleric":
                font = _font_slots(level)
            table = slots
            if spontaneous and archetype and archetype.slots:
                # "You learn spells as normal for your class" (Wellspring Magic).
                table = {**(class_slots(conn, class_slug, level) or {}), "cantrips": slots["cantrips"]}
            capacity = _class_capacity(table, class_slug, level, spontaneous, names, second_10th)
            if archetype and not native:
                stated = _class_capacity(
                    {
                        "cantrips" if i == 0 else str(i): n - extra.get(i, 0)
                        for i, n in enumerate(caster.get("perDay") or []) if n
                    },
                    class_slug, level, spontaneous, names, second_10th,
                )
                capacity = {rank: max(capacity.get(rank, 0), stated.get(rank, 0)) for rank in {*capacity, *stated}}
            who = f"level {level} {class_slug}" + (f" with {archetype.name}" if archetype and archetype.slots else "")
            room = f"a {who} has room for"
            if archetype and archetype.slug == "flexible-spell-preparation":
                listed, limit = _collection(recorded, capacity, font, font_spells)
                if listed > limit:
                    warnings.append(
                        f"'{label}' records {listed} spells for the spell collection, but {room} {limit}, one for "
                        f"each spell slot."
                    )
                recorded = {rank: s for rank, s in recorded.items() if not (1 <= rank <= 9 and capacity.get(rank))}
        else:
            continue
        top = max((r for r in capacity if r <= 9), default=0)
        for rank, spells in sorted(recorded.items()):
            limit = capacity.get(rank, 0) + extra.get(rank, 0)
            if rank == 10 and rank not in capacity and level >= 19 and class_slug not in ("magus", "summoner"):
                continue  # a database built before every 10th-rank slot was read
            excess = len(spells) - limit
            if rank >= top:
                # Font slots are "at your highest rank of cleric spell slots"
                # and hold only heal or harm, or a battle harbinger's auras.
                excess -= min(font, sum(n in font_spells for n in spells))
            if excess <= 0:
                continue
            if explanations is None:
                idle = [item.name for item in items if not item.in_use]
                explanations = _more_spells(conn, character, accounted, idle)
            what = "cantrips" if rank == 0 else f"{_ordinal(rank)}-rank spells"
            warnings.append(
                f"'{label}' records {len(spells)} {what}, but {room} {limit}"
                + (f", {', '.join(dict.fromkeys(given[rank]))} included" if extra.get(rank) else "")
                + (f" plus {font} from divine font" if font and rank >= top else "")
                + "."
                + (f" Could be accounted for by: {', '.join(explanations)}." if explanations else "")
            )
    return warnings
