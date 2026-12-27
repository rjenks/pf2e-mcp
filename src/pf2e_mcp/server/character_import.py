"""Converting between the native format and Pathbuilder's export.

Import exists to get twenty-two existing characters into the new format without
retyping them, and to keep Pathbuilder usable as an entry point -- it is where
most builds actually get made. Export exists because Pathbuilder is also where
they get *checked*, and because a portable file that another player's tools can
read is worth keeping.

What survives the trip, and what does not
-----------------------------------------
Pathbuilder's `feats` tuples carry the level and slot of every chosen feat,
which is more than it looks: it means a plan can be reconstructed rather than
guessed, level by level, up to wherever the character has reached. Levels beyond
that are left empty for the player to fill, because a Pathbuilder file has
nothing to say about them -- which is the whole reason this format exists.

Three things import cannot recover, and does not pretend to:

- **Why.** No export records a reason. Where an agent-authored build smuggled
  prose into the tuple's "choice" slot -- which several did, for want of
  anywhere better -- that prose is rescued into the choice's `note`. What
  Pathbuilder itself writes there, the skill of an Assurance, becomes the
  choice's `parameter`.
- **Automatic features.** Pathbuilder writes these as "Awarded Feat" entries
  mixed in with chosen ones. They are recorded as `automatic` rather than as
  choices, so they do not consume a feat budget that they never spent. A feat
  among them that replay doesn't give by itself, such as the dedication an
  eldritch trickster chose, is an `other` choice, which spends nothing either.
- **Anything above the current level.** There is nothing there to import.

Export is held to what a real Pathbuilder export contains, since other tools
read the file by position and spelling: Pathmuncher takes `feats[i][1]` for the
feat's choice and `increasedDice` for a Large weapon. So the reasons, the levels
of skill increases and this project's own keys stay behind, and importing the
file again reconstructs a legal skill history rather than the original one.

Proficiencies are the interesting case. Import replays the plan it has just
reconstructed and compares the result against what the export claims; anything
the export has that derivation cannot reach becomes a `proficiencyOverride`
naming `pathbuilder-import` as its source. That turns an opaque number into a
visible, attributable claim, and the count of them is a direct measure of how
much of a build this project can actually derive -- 0 would mean derivation is
complete.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from . import apex, background_skills, casting, class_skills
from . import character as ch
from . import character_replay as replay
from . import class_dcs
from . import entry_choices
from . import feat_skill_grants
from . import hit_points
from . import item_choices
from . import lookup
from . import pf2e_math as m
from . import skill_grants
from . import skill_reconstruction
from . import speeds
from . import passive_traits
from . import rank_rules
from . import spell_capacity
from . import statistic_bonuses
from . import strikes
from . import unarmed_attacks
from . import variants
from . import weapon_ranks
from .build_tools import _feat_slot_bucket, _free_archetype_slot

#: The four feat buckets `build_tools._feat_slot_bucket` reports, mapped onto
#: plan slots.
_BUCKET_SLOTS = {
    "class": "classFeat",
    "ancestry": "ancestryFeat",
    "general": "generalFeat",
    "skill": "skillFeat",
}

#: Which pack a slot's pick should be resolved in, for the name -> slug lookup.
_SLOT_PACKS = {
    "classFeat": ("feats", "class-features"),
    "ancestryFeat": ("feats",),
    "generalFeat": ("feats",),
    "skillFeat": ("feats",),
    "archetypeFeat": ("feats",),
}

#: What Pathbuilder writes into a field the player left empty. Treated as
#: absence rather than as a name that failed to resolve.
_PLACEHOLDERS = {"none", "not set", "n/a", "-", ""}

#: Names Pathbuilder writes that aren't the entry's name in the rules data,
#: `{pack: {lowercased name: slug}}`: its own labels ("Battle Ready", "Chosen
#: One") and legacy names. What is in it, and why, is in the file's `_comment`.
_ALIASES: dict[str, dict[str, str]] = {
    pack: {name.lower(): slug for name, slug in names.items()}
    for pack, names in json.loads((Path(__file__).parent / "pathbuilder_names.json").read_text()).items()
    if pack != "_comment"
}

#: A feat name carrying its parameter, as Pathbuilder writes it:
#: "Assurance (Medicine)", "Specialty Crafting (Stonemasonry)".
_PARAMETERISED = re.compile(r"^(?P<name>.+?)\s*\((?P<parameter>[^)]+)\)\s*$")


def _slug_for(
    conn: sqlite3.Connection,
    name: str | None,
    packs: tuple[str, ...] | None = None,
    slot: str | None = None,
    renamed: dict[str, str] | None = None,
) -> str | None:
    """Resolve a display name to a slug, preferring the named packs.

    This is the only place in the new format where a name is matched, and it
    runs once, at import. Everything downstream works from the slug it
    produces, which is the point.

    Falls back to `_ALIASES` when none of the packs has the name, and records
    that in `renamed`. `slot` is the plan slot a feat is for: only an ancestry
    feat slot can hold an alias of an ancestry feat, and no other alias.
    """
    if not name:
        return None
    name = str(name).strip()
    if packs:
        marks = ",".join("?" * len(packs))
        row = conn.execute(
            f"SELECT slug FROM entries WHERE name = ? COLLATE NOCASE "
            f"AND +pack IN ({marks}) ORDER BY {lookup.ORDER} LIMIT 1",
            (name, *packs),
        ).fetchone()
        if row:
            return row["slug"]
        # Deliberately no cross-pack fallback when packs were named. "Chosen
        # One" is also a background, and one recorded as a class feat has a
        # real mistake in it; falling back would convert that mistake into a
        # confident, wrong slug -- exactly the silent mismatching this format
        # exists to stop. An alias is scoped the same way, for the same reason.
        for pack in packs:
            row = conn.execute(
                "SELECT slug, category FROM entries WHERE slug = ? AND pack = ?",
                (_ALIASES.get(pack, {}).get(name.lower()), pack),
            ).fetchone()
            if row and (pack != "feats" or (row["category"] == "ancestry") == (slot == "ancestryFeat")):
                if renamed is not None:
                    renamed[name] = row["slug"]
                return row["slug"]
        return None
    row = lookup.first(conn, "name", name, columns="slug")
    return row["slug"] if row else None


def _describe_unresolved(conn: sqlite3.Connection, name: str) -> str:
    """A name that did not resolve, plus where it *was* found, if anywhere."""
    row = lookup.first(conn, "name", name, columns="pack")
    return f"{name!r} (exists as {row['pack']})" if row else repr(name)


def _rune_slugs(
    conn: sqlite3.Connection, runes: list[Any], unresolved: list[str], where: str, renamed: dict[str, str]
) -> list[str]:
    """Rune display names into slugs.

    Exports write these several ways -- "Striking", "major striking",
    "Weapon Potency (+1)" -- and a rune that does not resolve is dropped rather
    than written through as a name, since a name in a slug field fails
    validation and would block the whole import.
    """
    out: list[str] = []
    for rune in runes or []:
        if not isinstance(rune, str) or not rune.strip():
            continue
        slug = _slug_for(conn, rune, ("equipment",), renamed=renamed)
        if not slug:
            # Exports write a graded rune as "major striking"; the rules data
            # names it "Striking (Major)".
            row = conn.execute(
                "SELECT slug FROM entries WHERE slug = ? AND pack = 'equipment' LIMIT 1", (m.rune_slug(rune),)
            ).fetchone()
            slug = row["slug"] if row else None
        if slug:
            out.append(slug)
        else:
            unresolved.append(f"{where} rune: {_describe_unresolved(conn, rune)}")
    return out


def _split_parameter(
    conn: sqlite3.Connection, name: str, packs: tuple[str, ...] | None, slot: str | None = None
) -> tuple[str, str | None]:
    """Split "Assurance (Medicine)" into a name and its parameter -- carefully.

    A parenthetical is only sometimes a parameter. "Shattering Strike (Monk)"
    is the entry's actual printed name, disambiguating it from the Weapon
    Improviser feat of the same name, and stripping it loses the feat. So the
    whole string is tried first, and only a name that resolves to nothing gets
    taken apart.
    """
    if not name:
        return name, None
    if _slug_for(conn, name, packs, slot):
        return name, None
    match = _PARAMETERISED.match(name)
    if not match:
        return name, None
    return match.group("name"), match.group("parameter")


def _boosts_from_breakdown(breakdown: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """Pathbuilder's `abilities.breakdown` into per-level boost entries.

    Exports use two spellings for the same thing -- `backgroundBoosts` and
    `mapLevelledBoosts` in newer files, `backgroundAbilities` and `lvl1`..`lvl20`
    in older ones -- and both are accepted here so that an old file imports.
    """
    lower = lambda values: [str(v).lower() for v in values or []]  # noqa: E731

    level_one: dict[str, Any] = {}
    ancestry = {
        "boosts": lower(breakdown.get("ancestryBoosts")),
        "free": lower(breakdown.get("ancestryFree")),
        "flaw": lower(breakdown.get("ancestryFlaws")),
    }
    if any(ancestry.values()):
        level_one["ancestry"] = {k: v for k, v in ancestry.items() if v}
    background = lower(
        breakdown.get("backgroundBoosts") or breakdown.get("backgroundAbilities")
    )
    if background:
        level_one["background"] = background
    class_boosts = lower(breakdown.get("classBoosts"))
    if class_boosts:
        level_one["class"] = class_boosts

    per_level: dict[int, dict[str, Any]] = {}
    levelled = breakdown.get("mapLevelledBoosts") or {}
    if not levelled:
        levelled = {
            key[3:]: value for key, value in breakdown.items()
            if key.startswith("lvl") and key[3:].isdigit()
        }
    for key, values in levelled.items():
        try:
            level = int(key)
        except (TypeError, ValueError):
            continue
        free = lower(values)
        if free:
            per_level.setdefault(level, {})["free"] = free

    if level_one:
        per_level.setdefault(1, {}).update(level_one)
    return per_level


def _fundamental_runes(
    potency: Any, potency_prefix: str, striking: Any = None,
    resilient: Any = None, already_striking: bool = False,
) -> list[str]:
    """Pathbuilder's `pot`, `res` and `str` fields as rune slugs.

    Pathbuilder keeps fundamental runes out of the `runes` list and in fields
    of their own -- `pot` as an integer, `res` as either a name or a tier
    number. The native format has one list, so they are folded in here. Missing
    this is why an imported character's Armor Class came out up to three points
    low.

    Striking is the exception that needs `already_striking`: a *graded*
    striking rune can also travel by name in the `runes` list, so a weapon
    carrying "greater striking" would otherwise import as both
    `striking-greater` and a redundant `striking`.
    """
    out: list[str] = []
    try:
        tier = int(potency or 0)
    except (TypeError, ValueError):
        tier = 0
    if tier > 0:
        out.append(m.fundamental_rune(potency_prefix, tier))

    if striking and not already_striking:
        out.append(m.fundamental_rune("striking", m.rune_tier("striking", [striking]) or 1))

    if rune := m.fundamental_rune("resilient", m.resilient_tier(resilient)):
        out.append(rune)
    return out


def _own_words(item: dict[str, Any], runes: list[str]) -> str | None:
    """What was typed over an item's label, if anything. Pathbuilder's own only
    puts its name, runes and material together: "+1 Striking Rapier"."""
    text = str(item.get("display") or "").strip()
    known = " ".join(str(item.get(key) or "") for key in ("name", "mat", "grade", "str", "res"))
    known = " ".join([known, m.rune_name(known), *runes, *map(str, item.get("runes") or [])])
    words = set(re.findall(r"[a-z]+", text.lower()))
    return text if words - set(re.findall(r"[a-z]+", known.lower())) - {"grade"} else None


def _gear_from_export(
    conn: sqlite3.Connection, build: dict[str, Any], unresolved: list[str], renamed: dict[str, str]
) -> dict[str, Any]:
    """Pathbuilder's three item lists back into one `carried` list."""
    carried: list[dict[str, Any]] = []

    def slug_of(name: Any) -> str | None:
        slug = _slug_for(conn, name, ("equipment",), renamed=renamed)
        if name and not slug:
            unresolved.append(f"gear: {_describe_unresolved(conn, str(name))}")
        return slug

    # Unarmed attacks with the runes of the handwraps, which have only the
    # fundamental ones in their name: "Handwraps of Mighty Blows (+2 Striking)".
    etched_attacks: list[dict[str, Any]] = []

    def item_entry(slug: str) -> dict[str, Any] | None:
        return entry_choices.entry(conn, "equipment", slug)

    weapon_names = {str(weapon.get("name")) for weapon in build.get("weapons") or []}
    for weapon in build.get("weapons") or []:
        name = str(weapon.get("name") or "")
        if name.endswith(weapon_ranks.MELEE_USAGE) and not _slug_for(conn, name, ("equipment",)):
            # A combination weapon has a row for each way to use it.
            name = name.removesuffix(weapon_ranks.MELEE_USAGE)
            if name in weapon_names:
                continue
        # Unarmed attacks are listed too, and aren't gear.
        slug = _slug_for(conn, name, ("equipment",)) if weapon.get("prof") == "unarmed" else slug_of(name)
        if not slug:
            if weapon.get("prof") == "unarmed" and m.recorded_rune(weapon, "weapon-potency"):
                etched_attacks.append(weapon)
            continue
        item: dict[str, Any] = {"item": slug}
        if (weapon.get("qty") or 1) != 1:
            item["quantity"] = weapon["qty"]
        runes = _rune_slugs(conn, weapon.get("runes"), unresolved, str(weapon.get("name")), renamed)
        runes += _fundamental_runes(
            weapon.get("pot"), "weapon-potency",
            striking=m.stated_striking(weapon),
            already_striking=m.rune_tier("striking", runes) > 0,
        )
        if runes:
            item["runes"] = runes
        if unarmed_attacks.is_handwraps(item_entry(slug)):
            # Pathbuilder can't say it of a weapon, and lists nothing else that isn't in use.
            item["invested"] = True
        if note := _own_words(weapon, runes):
            item["note"] = note
        carried.append(item)

    for armor in build.get("armor") or []:
        slug = slug_of(armor.get("name"))
        if not slug:
            continue
        item = {"item": slug}
        if armor.get("worn"):
            item["worn"] = True
        runes = _rune_slugs(conn, armor.get("runes"), unresolved, str(armor.get("name")), renamed)
        runes += _fundamental_runes(
            armor.get("pot"), "armor-potency", resilient=armor.get("res"),
        )
        if runes:
            item["runes"] = runes
        if note := _own_words(armor, runes):
            item["note"] = note
        carried.append(item)

    containers = {
        key: _slug_for(conn, (box or {}).get("containerName"), ("equipment",))
        for key, box in (build.get("equipmentContainers") or {}).items()
    }
    for row in build.get("equipment") or []:
        if isinstance(row, dict):
            name, quantity, flags = row.get("name"), row.get("qty", 1), []
        elif isinstance(row, (list, tuple)) and row:
            name = row[0]
            quantity = row[1] if len(row) > 1 and isinstance(row[1], int) else 1
            flags = [str(v) for v in row[2:]]
        else:
            continue
        etched = unarmed_attacks.named_runes(str(name))
        wraps = etched and _slug_for(conn, m.strip_trailing_parenthetical(str(name)), ("equipment",))
        if not wraps or not unarmed_attacks.is_handwraps(item_entry(wraps)):
            etched, wraps = {}, None
        slug = wraps or slug_of(name)
        if not slug:
            continue
        item = {"item": slug}
        if etched:
            attack, etched_attacks = next(iter(etched_attacks), {}), []
            item["runes"] = _rune_slugs(conn, attack.get("runes"), unresolved, str(name), renamed)
            item["runes"] += _fundamental_runes(etched["pot"], "weapon-potency", striking=etched["str"])
        if quantity != 1:
            item["quantity"] = quantity
        if any(f.lower() == "invested" for f in flags):
            item["invested"] = True
        if container := next((containers[f] for f in flags if containers.get(f)), None):
            item["container"] = container
        carried.append(item)

    if etched_attacks and not any(unarmed_attacks.is_handwraps(item_entry(i["item"])) for i in carried):
        names = ", ".join(str(weapon["name"]) for weapon in etched_attacks)
        unresolved.append(f"gear: the runes of {names}, as no handwraps of mighty blows that would have them are listed")

    money = build.get("money") or {}
    currency = {c: money[c] for c in ("pp", "gp", "sp", "cp") if money.get(c)}

    gear: dict[str, Any] = {}
    if currency:
        gear["currency"] = currency
    if carried:
        gear["carried"] = carried
    return gear


def _merged(blocks: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """An export's lists of spells, one for each rank, though it has two."""
    ranks: dict[int, list[str]] = {}
    for block in blocks or []:
        if block.get("list"):
            ranks.setdefault(int(block.get("spellLevel") or 0), []).extend(block["list"])
    return [{"spellLevel": rank, "list": names} for rank, names in ranks.items()]


def _preparation(caster: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(the blocks of a caster's spells to record, those of a spellbook).

    A document's `spells` are what a prepared caster has prepared, which
    Pathbuilder keeps in `prepared`; its own `spells` can be a whole spellbook.
    With nothing in `prepared`, a rank that fits the day's slots is taken as
    prepared, as a cleric's are only ever listed, and a longer one as a book.
    An export with neither, as this project's own used to be, says nothing
    against its `spells`."""
    spells = _merged(caster.get("spells"))
    if caster.get("innate") or str(caster.get("spellcastingType") or "").lower() != "prepared":
        return spells, []
    prepared = _merged(caster.get("prepared"))
    if not prepared:
        slots = caster.get("perDay")
        if not slots:
            return spells, []
        prepared = [
            block for block in spells
            if (rank := int(block.get("spellLevel") or 0)) < len(slots) and len(block["list"]) <= slots[rank]
        ]
    listed = {(int(block.get("spellLevel") or 0), name) for block in prepared for name in block["list"]}
    more = any((int(block.get("spellLevel") or 0), name) not in listed for block in spells for name in block["list"])
    return prepared, spells if more else []


def _spellcasting_from_export(
    conn: sqlite3.Connection, build: dict[str, Any], unresolved: list[str], renamed: dict[str, str]
) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    # Older exports list focus spells as one more caster, of tradition "focus".
    focus_spells: list[str] = []
    focus_points = build.get("focusPoints") or 0

    def slug_of(name: str) -> str | None:
        # "Shield (Archetype)" is the spell Shield.
        slug = _slug_for(conn, _split_parameter(conn, name, ("spells",))[0], ("spells",), renamed=renamed)
        if not slug:
            unresolved.append(f"spell: {_describe_unresolved(conn, name)}")
        return slug

    for caster in build.get("spellCasters") or []:
        prepared, book = _preparation(caster)
        spells: dict[str, list[str]] = {}
        for block in prepared:
            slugs = [slug for name in block["list"] if (slug := slug_of(name))]
            if slugs:
                spells[str(block.get("spellLevel", 0))] = slugs
        if str(caster.get("magicTradition") or "").lower() == "focus":
            focus_spells += [slug for slugs in spells.values() for slug in slugs]
            focus_points = focus_points or caster.get("focusPoints") or 0
            continue
        entry: dict[str, Any] = {
            "name": caster.get("name") or "Spellcasting",
            "tradition": caster.get("magicTradition") or "arcane",
            "type": "innate" if caster.get("innate") else caster.get("spellcastingType") or "prepared",
        }
        if caster.get("ability"):
            entry["ability"] = caster["ability"]
        if spells:
            entry["spells"] = spells
        in_book: dict[str, list[str]] = {}
        for block in sorted(book, key=lambda block: int(block.get("spellLevel") or 0)):
            slugs = dict.fromkeys(slug for name in block["list"] if (slug := slug_of(name)))
            if slugs:
                in_book[str(int(block.get("spellLevel") or 0))] = list(slugs)
        if in_book:
            entry["spellbook"] = in_book
        entries.append(entry)

    # Each group becomes an entry of its own, since only an entry can record
    # the attribute its spells use. One without an attribute has nothing to
    # record, and replay works it out from the bare list.
    for group in casting.focus_groups(build):
        by_rank: dict[str, list[str]] = {}
        for name in group["cantrips"] + group["spells"]:
            slug = slug_of(name)
            if slug:
                row = conn.execute(
                    "SELECT level FROM entries WHERE slug = ? AND pack = 'spells'", (slug,)
                ).fetchone()
                rank = 0 if name in group["cantrips"] else row["level"] or 1
                by_rank.setdefault(str(rank), []).append(slug)
        if not group["ability_recorded"] or group["tradition"] not in casting.TRADITIONS:
            focus_spells += [slug for slugs in by_rank.values() for slug in slugs]
        elif by_rank:
            entries.append({
                "name": "Focus Spells",
                "tradition": group["tradition"],
                "type": "focus",
                "ability": group["ability"],
                "spells": by_rank,
            })

    spellcasting: dict[str, Any] = {}
    if entries:
        spellcasting["entries"] = entries
    if focus_points:
        spellcasting["focusPoints"] = focus_points
    if focus_spells:
        spellcasting["focusSpells"] = focus_spells
    return spellcasting


#: The categories of replay's rows for a trained or increased skill, which it
#: lists among the feats and Pathbuilder doesn't.
_SKILL_ROWS = {category.lower() for category in replay._SKILL_CATEGORIES.values()}

#: What an export can hold that a character document has no field for, with the
#: heading of the note that keeps it.
_KEPT_AS_NOTE = {
    "dualClass": "Second class", "familiars": "Familiar", "formula": "Formulas", "pets": "Companion",
    "rituals": "Rituals",
}


def _notes_from_export(build: dict[str, Any]) -> tuple[list[dict[str, str]], list[str]]:
    """The notes that keep what has no field, and a line on each for the
    report. A familiar or a companion gets a note of its own."""
    notes, report = [], []
    for field, heading in _KEPT_AS_NOTE.items():
        if not (value := build.get(field)):
            continue
        whole = [value]
        if field in ("familiars", "pets") and isinstance(value, list):
            whole = [one for one in value if one]
        headings = []
        for one in whole:
            name = one.get("name") if isinstance(one, dict) else None
            named = f"{heading}: {name}" if name and name != heading else heading
            if isinstance(one, dict):
                one = {key: v for key, v in one.items() if key != "name" and (key, v) != ("type", heading)}
            notes.append({"heading": named, "body": _in_words(one)})
            headings.append(named)
        if headings:
            report.append(f"{field}: kept as a note, {', '.join(headings)}")
    return notes, report


def _in_words(value: Any) -> str:
    """Part of an export as text: a list with commas, and an object as a line
    for each field that says something."""
    if isinstance(value, dict):
        return "\n".join(
            f"- {re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', str(key)).capitalize()}: "
            + ("; ".join(_in_words(v).splitlines()) if isinstance(v, dict) else _in_words(v))
            for key, v in value.items() if v not in (None, "", False, [], {})
        )
    if isinstance(value, list):
        if any(isinstance(v, dict) for v in value):
            return "\n".join(_in_words(v) for v in value if v)
        return ", ".join(_in_words(v) for v in value)
    return "yes" if value is True else str(value)


def _key_attribute(
    conn: sqlite3.Connection, class_slug: str | None, build: dict[str, Any], held: Any, class_boosts: list[str]
) -> str | None:
    """The export's key attribute, unless it is the only one the class itself
    allows and what replay makes of a document without one. A rogue's racket
    and a psychic's subconscious mind allow others, and `validate_document`
    says so if nothing on record does."""
    row = conn.execute(
        "SELECT key_ability FROM class_progression WHERE class_slug = ?", (class_slug,)
    ).fetchone()
    options = json.loads(row["key_ability"] or "[]") if row else []
    key = str(build.get("keyability") or "").lower()
    implied = options == [key] and key == class_dcs.key_attribute(
        class_dcs.key_options(conn, class_slug, held, build.get("feats") or []), None, class_boosts
    )[0]
    return key if row and not implied and key in ch.ATTRIBUTES else None


def _choose_awarded_feats(
    document: dict[str, Any], conn: sqlite3.Connection, made: dict[tuple[int, str], str]
) -> None:
    """Make an `other` choice of each awarded feat that replay doesn't give the
    character by itself. `made` is what was chosen in one."""
    def is_feat(slug: str) -> bool:
        return conn.execute("SELECT 1 FROM entries WHERE slug = ? AND pack = 'feats'", (slug,)).fetchone() is not None

    awarded = [(entry, slug) for entry in document["plan"] for slug in entry.get("automatic") or [] if is_feat(slug)]
    if not awarded or not (replayed := _replayed(document, conn)[0]):
        return

    def slugs(rows: list[Any]) -> set[str | None]:
        return {_slug_for(conn, _split_parameter(conn, row[0], ("feats",))[0], ("feats",)) for row in rows}

    given = slugs(replayed["feats"])
    # What one of those that are missing gives in turn: a witch's Familiar.
    given |= {
        granted for entry, slug in awarded if slug not in given
        for granted in slugs(replay._feat_grants(conn, slug, entry["level"])) if granted != slug
    }
    for entry, slug in awarded:
        if slug in given:
            continue
        entry["automatic"].remove(slug)
        if not entry["automatic"]:
            del entry["automatic"]
        choice = {"slot": "other", "pick": slug}
        if parameter := made.get((entry["level"], slug)):
            choice["parameter"] = parameter
        if entry["level"] <= document["identity"]["currentLevel"]:
            choice["status"] = "locked"
        entry.setdefault("choices", []).append(choice)


def _record_entry_choices(
    document: dict[str, Any], conn: sqlite3.Connection, build: dict[str, Any], in_background: str | None,
    made: dict[tuple[int, str], str],
) -> None:
    """Record what was chosen in the background and the heritage themselves, where
    the export shows it: beside the background's name, "Scholar (Arcana)", by the
    feat it lists that goes with one of the options, or by the Hit Points and
    ranks that only one of them gives. `made` is what was chosen in a feat."""
    level = document["identity"]["currentLevel"]
    listed = {slug for entry in document["plan"] for slug in entry.get("automatic") or []}
    ids = {
        row["id"] for slug in listed
        for row in conn.execute("SELECT id FROM entries WHERE slug = ? AND pack = 'feats'", (slug,))
    }

    def record(choice: dict[str, Any]) -> None:
        _plan_entry(document, 1).setdefault("choices", []).append({**choice, "status": "locked"})

    background = document["build"].get("background") or ""
    row = conn.execute(
        "SELECT trained_skills FROM background_boosts WHERE background_slug = ?", (background,)
    ).fetchone()
    trained = json.loads((row and row["trained_skills"]) or "{}")
    choice = entry_choices.skill_choice(conn, background, trained, document["build"].get("deity"))
    by_skill = bool(choice and choice.options)
    if choice and choice.options:
        fitting = [s for s in choice.options if s == str(in_background or "").strip().lower()]
        fitting = fitting or [s for s, feats in choice.feats.items() if feats & ids]
        if not fitting and entry_choices.gives_with_skill(conn, background, "assurance"):
            fitting = [s for s in choice.options if s == made.get((1, "assurance"), "").lower()]
        if len(fitting) == 1:
            record({"slot": "skillTraining", "pick": fitting[0], "grantedBy": background})

    for key, pack in (("background", "backgrounds"), ("heritage", "heritages")):
        entry = entry_choices.entry(conn, pack, document["build"].get(key) or "")
        options = entry_choices.named_in(entry) if entry else []
        if entry is None or not options or key == "background" and by_skill:
            continue
        fitting = [o for o in options if entry_choices.feats_with(entry, o) & ids]
        if not fitting and pack == "heritages":
            fitting = _fits_export(document, conn, build, entry["slug"], options, level)
        if len(fitting) == 1:
            record({"slot": "other", "pick": entry["slug"], "parameter": fitting[0]})


def _fits_export(
    document: dict[str, Any], conn: sqlite3.Connection, build: dict[str, Any], heritage: str, options: list[str],
    level: int,
) -> list[str]:
    """The options of a heritage that explain Hit Points or a rank which the
    plan doesn't give without them."""
    def explained(option: str | None) -> int:
        plan = [*document["plan"], *(
            [{"level": 1, "choices": [{"slot": "other", "pick": heritage, "parameter": option}]}] if option else []
        )]
        state = _replayed({**document, "plan": plan}, conn)[0]
        if state is None:
            return 0
        stated = build.get("proficiencies") or {}
        ranks = sum(
            min(state["proficiencies"].get(key, 0), stated.get(key) or 0) for key in ("fortitude", "light", "medium")
        )
        bonus = (build.get("attributes") or {}).get("bonushp") or 0
        return ranks - abs(bonus - state["attributes"]["bonushp"])

    base = explained(None)
    return [o for o in options if explained(o) > base]


def _attributed(document: dict[str, Any], source: str | None) -> bool:
    """Whether a skill is recorded as trained by one source."""
    return any(
        c.get("slot") == "skillTraining" and c.get("grantedBy") == source and isinstance(c.get("pick"), str)
        and c["pick"] in replay.SKILLS
        for entry in document["plan"] for c in entry.get("choices") or []
    )


def _is_choice(conn: sqlite3.Connection, feat: Any, slug: str) -> bool:
    """Whether what a feat row has at index 1 is the choice made in the feat,
    as Pathbuilder writes it, and not a hand-written note.

    Pathbuilder's current rows have seven fields and never a note. In a shorter
    one it is a choice if the feat has one to make and it reads as a name."""
    if len(feat) >= 7:
        return True
    text = str(feat[1]).strip()
    if len(text.split()) > 5 or re.search(r"[.,;:!?]", text):
        return False
    row = conn.execute(
        "SELECT raw_json FROM entries WHERE slug = ? AND pack IN ('feats', 'class-features')", (slug,)
    ).fetchone()
    rules = (json.loads(row["raw_json"]).get("system") or {}).get("rules") or [] if row else []
    return any(rule.get("key") == "ChoiceSet" for rule in rules)


def _tied_ancestry(conn: sqlite3.Connection, build: dict[str, Any]) -> str | None:
    """The ancestry of a Custom Mixed Heritage: Pathbuilder lists it among the
    `specials`, as `passive_traits` reads it."""
    own = _slug_for(conn, build.get("ancestry"), ("ancestries",))
    found = {_slug_for(conn, name, ("ancestries",)) for name in build.get("specials") or []} - {None, own}
    return found.pop() if len(found) == 1 else None


def _chosen_heritage(
    conn: sqlite3.Connection, build: dict[str, Any], feat: Any, parameter: str | None, heritages: set[str]
) -> tuple[str | None, Any]:
    """(the heritage picked in a feat that gives one, what is left of the row's
    index 1). It can be the row's own choice, a row that Pathbuilder lists as
    the child of this one, or only one of the `specials`."""
    row = [*feat, *[None] * (7 - len(feat))]
    children = [
        other[0] for other in build["feats"]
        if len(other) > 6 and other[5] == "childChoice" and other[6] == row[4]
    ]
    own = _slug_for(conn, build.get("heritage"), ("heritages",))
    for name in (parameter, row[1], *children, *(build.get("specials") or [])):
        slug = _slug_for(conn, name, ("heritages",))
        if slug in heritages and slug != own:
            return slug, None if name == row[1] else row[1]
    return None, row[1]


def _replayed(
    document: dict[str, Any], conn: sqlite3.Connection
) -> tuple[dict[str, Any] | None, str | None]:
    """The document replayed at its own level, or None and what prevents it.

    Not the same as a character with no proficiencies: comparing an export
    with nothing would turn all it states into overrides."""
    try:
        return replay.at_level(document, document["identity"]["currentLevel"], conn), None
    except ValueError as exc:
        return None, str(exc)


def from_pathbuilder(
    export: dict[str, Any], conn: sqlite3.Connection
) -> dict[str, Any]:
    """Convert a Pathbuilder export into a character document.

    Accepts either the `{"success": true, "build": {...}}` envelope or a bare
    build. Returns a document that `validate_document` should pass and
    `at_level` can replay, plus an `_import` block reporting what could not be
    resolved -- which is information, not failure: a name that resolves to no
    slug is a name Pathbuilder and this project disagree about, and that is
    worth seeing rather than silently dropping.
    """
    build = export.get("build", export)
    unresolved: list[str] = []
    renamed: dict[str, str] = {}

    def slug(name: str | None, packs: tuple[str, ...] | None, where: str) -> str | None:
        # Pathbuilder writes a placeholder rather than omitting an empty field.
        if not name or str(name).strip().lower() in _PLACEHOLDERS:
            return None
        value = _slug_for(conn, name, packs, renamed=renamed)
        if not value:
            unresolved.append(f"{where}: {_describe_unresolved(conn, str(name))}")
        return value

    level = int(build.get("level") or 1)
    # "Scholar (Arcana)" is the background Scholar and what was chosen in it.
    background, in_background = _split_parameter(conn, str(build.get("background") or ""), ("backgrounds",))

    document: dict[str, Any] = {
        "schemaVersion": ch.SCHEMA_VERSION,
        "identity": {
            "name": build.get("name") or "Unnamed",
            "currentLevel": level,
        },
        "build": {
            "ancestry": slug(build.get("ancestry"), ("ancestries",), "ancestry"),
            "heritage": slug(build.get("heritage"), ("heritages",), "heritage"),
            "background": slug(background, ("backgrounds",), "background"),
            "class": slug(build.get("class"), ("classes",), "class"),
        },
    }
    deity = slug(build.get("deity"), ("deities",), "deity")
    if deity:
        document["build"]["deity"] = deity
    boosts = _boosts_from_breakdown((build.get("abilities") or {}).get("breakdown") or {})
    held = passive_traits.recorded_entries(conn, build)
    key_attribute = _key_attribute(
        conn, document["build"]["class"], build, held, boosts.get(1, {}).get("class") or []
    )
    if key_attribute:
        document["build"]["keyAttribute"] = key_attribute
    if document["build"]["heritage"] == passive_traits.MIXED_HERITAGE:
        if tied := _tied_ancestry(conn, build):
            document["build"]["mixedAncestry"] = tied
        else:
            unresolved.append(f"heritage: the export doesn't say which ancestry {build['heritage']!r} is tied to")
    subclasses, unrecorded = held.recorded_options(build)
    if subclasses:
        document["build"]["subclasses"] = {
            tag: options if len(options) > 1 else options[0] for tag, options in subclasses.items()
        }
    languages = [str(lang).lower() for lang in build.get("languages") or []]
    if languages:
        document["build"]["languages"] = languages

    # --- the plan, reconstructed from the feat tuples' level and category
    levels: dict[int, dict[str, Any]] = {}
    # What was chosen in an awarded feat, by its level and slug.
    awarded_choices: dict[tuple[int, str], str] = {}
    variant_rules: list[str] = []
    if variants.shows_gradual_boosts(boosts):
        variant_rules.append("gradualAbilityBoosts")

    def at(n: int) -> dict[str, Any]:
        return levels.setdefault(n, {"level": n})

    for feat in build.get("feats") or []:
        if not isinstance(feat, (list, tuple)) or not feat:
            continue
        name = feat[0]
        note = feat[1] if len(feat) > 1 else None
        category = str(feat[2] if len(feat) > 2 else "").strip()
        feat_level = feat[3] if len(feat) > 3 and isinstance(feat[3], int) else 1

        # Files disagree wildly on this label: Pathbuilder writes bare slugs
        # ('class', 'skill', 'classfeature'), the hand-written ones write prose
        # ('Class Feat', 'Awarded Feat'), and some name a class feat after its
        # class ('Fighter Feat'). `_feat_slot_bucket` already knows all of that,
        # including that 'Skill Increase' contains "skill" but is not a feat.
        key = category.lower()
        if len(feat) > 4 and feat[4] == replay.GRANTED_SKILL:
            continue  # replay adds these itself
        if key in _SKILL_ROWS and "increase" not in key:
            # "Skill Training", which would otherwise pass for a skill feat.
            pick = str(name).strip().lower()
            at(feat_level).setdefault("choices", []).append(
                {"slot": "skillTraining", "pick": pick if pick in replay.SKILLS else _lore_slug(pick)}
            )
            continue
        target_slot = _BUCKET_SLOTS.get(_feat_slot_bucket(category, False) or "")
        if target_slot and _free_archetype_slot(feat) is not None:
            # Only a character using the variant has this slot.
            target_slot = "archetypeFeat"
            if "freeArchetype" not in variant_rules:
                variant_rules.append("freeArchetype")
        if len(feat) > 5 and feat[5] == "childChoice" and _slug_for(conn, name, ("heritages",)):
            continue  # recorded with the feat that gave the heritage
        base_name, parameter = _split_parameter(
            conn, str(name), _SLOT_PACKS.get(target_slot or "", ("feats",)), target_slot
        )

        if target_slot is None:
            # A skill increase is a plan choice, just not a feat one.
            if "increase" in key:
                # Some files name the row "Skill Increase: Acrobatics" and
                # others just "Acrobatics"; both mean the skill.
                skill = base_name.split(":")[-1].strip().lower()
                if skill not in replay.SKILLS:
                    skill = _lore_slug(skill)
                at(feat_level).setdefault("choices", []).append(
                    {"slot": "skillIncrease", "pick": skill}
                )
                continue
            # Heritage is recorded once in `build`. Everything else that fills
            # no slot -- awarded feats, automatic class features -- is a grant.
            if "heritage" in key:
                continue
            pick = _slug_for(conn, base_name, ("feats", "class-features", "ancestry-features"))
            if pick:
                at(feat_level).setdefault("automatic", []).append(pick)
                made = parameter or (note.strip() if isinstance(note, str) and _is_choice(conn, feat, pick) else None)
                if made:
                    awarded_choices[feat_level, pick] = made
            else:
                unresolved.append(f"level {feat_level} {category}: {_describe_unresolved(conn, base_name)}")
            continue

        pick = _slug_for(conn, base_name, _SLOT_PACKS.get(target_slot, None), target_slot, renamed)

        if not pick:
            unresolved.append(
                f"level {feat_level} {category}: "
                f"{_describe_unresolved(conn, base_name)}"
            )
            continue

        choice: dict[str, Any] = {"slot": target_slot, "pick": pick}
        if heritages := passive_traits.heritage_choices(conn, pick):
            chosen, note = _chosen_heritage(conn, build, feat, parameter, heritages)
            parameter = chosen or parameter
            if not chosen:
                unresolved.append(f"level {feat_level} {category}: which heritage {base_name!r} gave")
        if isinstance(note, str) and note.strip():
            # Agent-authored builds put explanatory prose in the "choice" slot
            # for want of anywhere better. That is exactly what `note` is for.
            if parameter or not _is_choice(conn, feat, pick):
                choice["note"] = note.strip()
            else:
                parameter = note.strip()
        if parameter:
            choice["parameter"] = parameter
        if feat_level <= level:
            choice["status"] = "locked"
        at(feat_level).setdefault("choices", []).append(choice)

    for boost_level, entry in boosts.items():
        at(boost_level)["attributeBoosts"] = entry
    if variant_rules:
        document["build"]["variantRules"] = variant_rules

    document["plan"] = [levels[n] for n in sorted(levels)]

    # --- gear, spells, and anything the plan cannot account for
    gear = _gear_from_export(conn, build, unresolved, renamed)
    if gear:
        document["gear"] = gear
    spellcasting = _spellcasting_from_export(conn, build, unresolved, renamed)
    if spellcasting:
        document["spellcasting"] = spellcasting

    notes = build.get("notes")
    if isinstance(notes, str) and notes.strip():
        document["notes"] = [{
            "heading": "Imported notes",
            "body": notes.strip(),
        }]
    kept, not_imported = _notes_from_export(build)
    if kept:
        document.setdefault("notes", []).extend(kept)

    # Before the skills, which these can train.
    _record_entry_choices(document, conn, build, in_background, awarded_choices)
    _choose_awarded_feats(document, conn, awarded_choices)

    # Before the skills: more Intelligence means more of them.
    settled_apex = _settle_apex(document, build, conn)
    settled_items = _settle_item_choices(document, build, conn)

    # Lores first: a skill increase can have gone into one.
    _recover_lores(document, build, conn)
    skill_shortfall = _recover_skills(document, build, conn)

    # `_overrides_for` and `_attribute_mismatch` both diff the export against
    # a fresh replay of this same, now-final document -- computed once and
    # shared, rather than each running its own full plan replay. Must happen
    # after `_recover_skills`, which can still mutate `document["plan"]`;
    # replaying before that would diff against a plan neither function is
    # actually looking at.
    replayed, replay_error = _replayed(document, conn)
    named_feat = replayed and _name_feat_from_hit_points(document, build, replayed)
    if named_feat:
        replayed, replay_error = _replayed(document, conn)

    settled_ranks, open_ranks = _settle_rank_picks(document, build, replayed, conn) if replayed else ([], [])
    if settled_ranks:
        replayed, replay_error = _replayed(document, conn)

    overrides, unexplained = _overrides_for(build, replayed["proficiencies"]) if replayed else ({}, [])
    if overrides:
        document["proficiencyOverrides"] = overrides

    if replay_error:
        note = (
            "The document could not be replayed, so the export's proficiencies, skills, Lores and "
            "attributes have not been compared with it or recorded. Fix what replay_error says, "
            "then import again."
        )
    elif overrides:
        note = (
            "Proficiencies the export claims that replaying the plan cannot "
            "reach are recorded as overrides sourced to the import. Each one is "
            "either a genuine feat grant the rules data cannot model, or a gap "
            "in derivation worth closing. Each has the export's level, since that "
            "is all the export says of when: put the level that really gave the "
            "rank there if it was an earlier one."
        )
    else:
        note = "Every proficiency in the export was derivable."
    document["_import"] = {
        "source": "pathbuilder",
        "unresolved": unresolved,
        "attribute_mismatch": _attribute_mismatch(build, (replayed or {}).get("abilities") or {}),
        "stated_proficiencies": sorted(overrides),
        "note": note,
    }
    if renamed:
        document["_import"]["renamed"] = renamed
    if replay_error:
        document["_import"]["replay_error"] = replay_error
    elif schema_errors := replayed["_derivation"]["schema_errors"]:
        document["_import"]["schema_errors"] = schema_errors
    if unrecorded:
        document["_import"]["unrecorded_subclass_choices"] = unrecorded
    if not_imported:
        document["_import"]["not_imported"] = not_imported
    if unexplained:
        document["_import"]["derived_higher_than_export"] = unexplained
    if named_feat:
        document["_import"]["inferred_feat"] = named_feat
    if settled_apex:
        document["_import"]["inferred_apex"] = settled_apex
    if settled_items:
        document["_import"]["inferred_item_choices"] = settled_items
    if settled_ranks:
        document["_import"]["inferred_rank_picks"] = settled_ranks
    if open_ranks:
        document["_import"]["open_rank_picks"] = open_ranks
    if open_feats := _settle_feat_picks(document, replayed) if replayed else []:
        document["_import"]["open_feat_picks"] = open_feats
    if replayed and (mismatch := _hit_point_mismatch(conn, build, replayed)):
        document["_import"]["hit_point_mismatch"] = mismatch
    if replayed and (mismatch := _speed_mismatch(conn, build, replayed)):
        document["_import"]["speed_mismatch"] = mismatch
    if replayed and (names := _weapon_rank_shortfall(build, replayed)):
        document["_import"]["weapon_rank_shortfall"] = (
            f"The export has a higher proficiency rank with {', '.join(names)} than the plan gives. If a feat or class "
            f"feature let the player pick a weapon or weapon group, record it in the `parameter` of that choice."
        )
    if skill_shortfall:
        document["_import"]["skill_shortfall"] = skill_shortfall

    # An export lists languages as a flat set with no levels, exactly as this
    # format used to. Which one arrived with which Intelligence increase is not
    # recoverable, so say how many look like later gains and let a human place
    # them, rather than inventing a level and writing it into the plan as
    # though it were known.
    gains = replay.int_gain_levels(document.get("plan") or [], level)
    if gains and languages:
        levels = ", ".join(str(g) for g in gains)
        document["_import"]["languages_needing_levels"] = {
            "intelligence_increases_at": gains,
            "languages_in_export": len(languages),
            "note": (
                f"The Intelligence modifier rises at level {levels}, and each "
                f"increase grants a language. The export lists {len(languages)} "
                f"language(s) as a flat set and does not say which came from "
                f"where. Leave the 1st-level ones in build.languages and record "
                f"the rest as 'language' choices at those levels -- and note that "
                f"an export short of the full count means the player never chose "
                f"them, not that the import lost them."
            ),
        }
    return document


def _overrides_for(
    build: dict[str, Any], derived: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Whatever the export knows that replay cannot work out.

    Diffs the export's own proficiencies against `derived` -- the freshly
    reconstructed plan's own replayed proficiencies, already computed by the
    caller (see `from_pathbuilder`, which shares one replay of the same
    document between this and `_attribute_mismatch` rather than each running
    its own). Anything the export rates higher becomes an override; anything
    replay rates *higher* than the export is reported separately, since that
    direction means derivation is overreaching rather than falling short and
    is a bug to chase rather than a fact to record.

    Each says it is of the export's level, which is all that is known: without
    one it would apply from 1st level when an earlier one is replayed.
    """
    stated = build.get("proficiencies") or {}
    if not stated:
        return {}, []

    overrides: dict[str, Any] = {}
    unexplained: list[str] = []
    for key, value in stated.items():
        if not isinstance(value, int) or key in ("piloting", "computers"):
            continue
        # A caster rank means nothing to a character with no spells and no
        # focus pool: Pathbuilder rates a spell-less Ranger's primal casting
        # at its class DC regardless (#116). Nothing observable depends on it.
        if key.startswith("casting") and not build.get("spellCasters") and not build.get("focusPoints"):
            continue
        have = derived.get(key, 0)
        if value > have:
            overrides[key] = {
                "rank": ch.RANK_NAMES[min(value // 2, 4)],
                "source": "pathbuilder-import",
                "level": build.get("level") or 1,
                "note": (
                    "Carried over from the Pathbuilder export; replaying the "
                    "plan reaches only "
                    f"{ch.RANK_NAMES[min(have // 2, 4)]}."
                ),
            }
        elif key.startswith("casting") and have <= max(casting.tradition_rank(build, t) for t in casting.TRADITIONS):
            # Pathbuilder keeps a rank per tradition, where the Remaster has one
            # for all of them (see `character_replay._SPELL_RANK`).
            continue
        elif have > value:
            unexplained.append(f"{key}: derived {have}, export {value}")
    return overrides, unexplained


def _name_feat_from_hit_points(
    document: dict[str, Any], build: dict[str, Any], replayed: dict[str, Any]
) -> str | None:
    """Record which feat General Training or the like gave, where the export
    leaves it out but its Hit Points show it. One more Hit Point per level than
    the plan accounts for can only be Toughness, if that is the one feat on
    offer that gives it. Returns what was recorded, for the import report."""
    attributes = build.get("attributes") or {}
    if (attributes.get("bonushpPerLevel") or 0) - replayed["attributes"]["bonushpPerLevel"] != 1:
        return None
    unnamed = replayed["_derivation"]["hit_points"]["unnamed"]
    if {slug for could_be in unnamed.values() for slug in could_be} != {"toughness"}:
        return None
    for entry in document["plan"]:
        for choice in entry.get("choices") or []:
            if choice.get("pick") in unnamed and not choice.get("parameter"):
                choice["parameter"] = "toughness"
                return (
                    f"The export doesn't name the feat that {choice['pick']} at level {entry['level']} gave. "
                    f"Its extra Hit Point per level says Toughness, which is recorded as that choice's parameter."
                )
    return None


def _settle_rank_picks(
    document: dict[str, Any], build: dict[str, Any], replayed: dict[str, Any], conn: sqlite3.Connection
) -> tuple[list[str], list[str]]:
    """Record which save a monk's Path to Perfection raised, and the like, where
    the export's ranks leave one answer: it doesn't say itself. Returns what was
    recorded and what is still open, for the import report."""
    level = document["identity"]["currentLevel"]
    made = replay._chosen_in(document["plan"], level)
    rules = rank_rules.RankRules(passive_traits.recorded_entries(conn, replayed), replayed["feats"], made)
    ways = rules.readings(replayed["proficiencies"], build.get("proficiencies") or {})
    recorded, still_open = [], []
    for pick in rules.open:
        name, slug = pick.entry["name"], pick.entry["slug"]
        found = {way[slug]: None for way in ways}
        if len(found) != 1:
            fits = f"The ranks fit {' or '.join(found)}" if found else "The ranks don't settle it"
            still_open.append(
                f"{name} (level {pick.level}): the export doesn't say which rank it raised. {fits}. {pick.how()} Until "
                f"then, proficiencyOverrides has any rank that is missing without it."
            )
            continue
        [raised] = found
        entry = _plan_entry(document, pick.level)
        choices = entry.setdefault("choices", [])
        choice = next((c for c in choices if c.get("pick") == slug), None)
        if choice is None:
            choices.append(choice := {"slot": "other", "pick": slug, "status": "locked"})
        choice["parameter"] = raised
        recorded.append(f"{name} (level {pick.level}): {raised}, the only choice that gives the export's ranks.")
    return recorded, still_open


def _settle_feat_picks(document: dict[str, Any], replayed: dict[str, Any]) -> list[str]:
    """Say of each feat that something left to the player what gave it, where the
    export has the feat. Returns those it doesn't have, for the import report."""
    givers = replayed["_derivation"]["feat_givers"]
    for i, entry in enumerate(document["plan"]):
        for j, choice in enumerate(entry.get("choices") or []):
            if choice.get("slot") == "other" and (giver := givers.get(f"/plan/{i}/choices/{j}")):
                choice.setdefault("grantedBy", giver)
    codes = ("feat_pick_missing", "background_skill", "entry_choice")
    return [f["message"] for f in replayed["_derivation"]["choice_findings"] if f["code"] in codes]


def _hit_point_mismatch(
    conn: sqlite3.Connection, build: dict[str, Any], replayed: dict[str, Any]
) -> str | None:
    """How an export's Hit Points besides its class's differ from what replaying
    the plan gives, or None if they agree."""
    stated, derived = build.get("attributes") or {}, replayed["attributes"]
    level = replayed["level"]
    parts = []
    if "ancestryhp" in stated and stated["ancestryhp"] != derived["ancestryhp"]:
        parts.append(f"{stated['ancestryhp']} from the ancestry where the plan gives {derived['ancestryhp']}")
    theirs, ours = ((a.get("bonushp") or 0) + level * (a.get("bonushpPerLevel") or 0) for a in (stated, derived))
    if theirs == ours or not ("bonushp" in stated or "bonushpPerLevel" in stated):
        # A feat it lists without its Hit Points may have no place in the plan.
        theirs = hit_points.bonus(conn, build)[0]
    if theirs != ours:
        sources = replayed["_derivation"]["hit_points"]["counted"]
        names = ", ".join(s["source"] for s in sources) or "no source"
        parts.append(f"{theirs} bonus Hit Points where the plan gives {ours} ({names})")
    if not parts:
        return None
    return (
        f"The export has {' and '.join(parts)}. The document uses what the plan gives: it has no "
        f"field for Hit Points. If the export is right, a feat or its choice is missing from the plan."
    )


def _weapon_rank_shortfall(build: dict[str, Any], replayed: dict[str, Any]) -> list[str]:
    """The weapons whose rank in the export's `specificProficiencies` is above
    what replaying the plan gives. There is no override for one weapon."""
    ours = weapon_ranks.stated(replayed)
    categories = {str(w["name"]).lower(): w["prof"] for w in replayed["weapons"]}
    return sorted(
        name for name, rank in weapon_ranks.stated(build).items()
        if rank > max(ours.get(name, 0), replayed["proficiencies"].get(categories.get(name, "")) or 0)
    )


def _speed_mismatch(conn: sqlite3.Connection, build: dict[str, Any], replayed: dict[str, Any]) -> str | None:
    """How an export's Speed differs from what replaying the plan gives, or
    None if they agree."""
    theirs, ours = speeds.derive(conn, build).found["land"].total, replayed["attributes"]["speed"]
    if theirs == ours:
        return None
    return (
        f"The export has a Speed of {theirs} feet where the plan gives {ours}. The document uses what the plan "
        f"gives: it has no field for Speed. If the export is right, a feat, an item or a choice is missing from it."
    )


def to_pathbuilder(
    document: Any, level: int | None, conn: sqlite3.Connection
) -> dict[str, Any]:
    """Render a character at a level as a Pathbuilder export: the replayed
    build, in the shape and spelling of the exports Pathbuilder itself writes,
    with `warnings` if other tools may read something in it differently."""
    build = replay.at_level(document, level, conn)
    as_recorded = build["_derivation"]["as_recorded"]
    warnings = [as_recorded["note"]] if as_recorded else []
    warnings += [*_mythic_rune_warnings(build), *_copied_rune_warnings(conn, build), *_item_choice_warnings(build)]
    if books := [c["name"] for c in build["spellCasters"] if c.get("spellbook") and c["spellcastingType"] != "prepared"]:
        warnings.append(
            f"A Pathbuilder export has a place for the spellbook of a prepared caster only, so that of "
            f"{', '.join(books)} is left out."
        )
    return {**envelope(build, conn), **({"warnings": warnings} if warnings else {})}


def _item_choice_warnings(build: dict[str, Any]) -> list[str]:
    """An export has no place for what was chosen in an item. A skill's bonus is
    in its `mods` all the same, which is all import needs to tell the choice."""
    lost = {
        f"{item['name']} ({', '.join(said)})": None
        for rows in ("weapons", "armor", "equipment") for item in build[rows]
        if isinstance(item, dict) and (said := [
            text for text in item_choices.recorded(item) if not item_choices.pick(item_choices.SKILLS, [text])
        ])
    }
    return [
        f"A Pathbuilder export has no place for what was chosen in an item, so it is left out: {', '.join(lost)}."
    ] if lost else []


def _mythic_rune_warnings(build: dict[str, Any]) -> list[str]:
    """No export seen from Pathbuilder has a mythic rune, and Pathmuncher's
    names for the runes in one end at "majorStriking" and "majorResilient". They
    are written as the next step up, so that nothing passes for a lesser rune."""
    written = {"weapon-potency": "`pot` 4", "striking": "`str` 'mythicStriking'",
               "armor-potency": "`pot` 4", "resilient": "`res` 'mythicResilient'"}
    found = {
        written[kind]: None
        for rows, kinds in (("weapons", ("weapon-potency", "striking")), ("armor", ("armor-potency", "resilient")))
        for item in build[rows] for kind in kinds
        if m.fundamental_rune(kind, m.recorded_rune(item, kind)).startswith("mythic-")
    }
    return [
        f"Mythic runes are written as {', '.join(found)}, which continues Pathbuilder's own way of writing runes but "
        "isn't known from any export of its own. build_import_pathbuilder reads it; another program may ignore it, "
        "so check those runes there."
    ] if found else []


def _copied_rune_warnings(conn: sqlite3.Connection, build: dict[str, Any]) -> list[str]:
    """An export can't say that a rune is only a copy, so one that had them
    would have paid for the runes of doubling rings twice (#145)."""
    found = []
    for row in build["weapons"] + build["armor"]:
        if not row["runesFrom"]:
            continue
        own = _without_copies(row)
        copied = [
            m.fundamental_rune(kind, tier) for kind in _rune_kinds(row)
            if (tier := m.recorded_rune(row, kind)) > m.recorded_rune(own, kind)
        ]
        copied += [rune for rune in map(m.rune_slug, row["runes"]) if not m.rune_kind(rune) and rune not in own["runes"]]
        if copied:
            names = ", ".join(replay._name_of(conn, rune, "equipment") for rune in copied)
            source = replay._name_of(conn, row["runesFrom"], "equipment")
            found.append(f"{row['name']} ({names}, from {source})")
    return [
        f"A Pathbuilder export has no place to say that a rune is copied from another item, and would have it paid for "
        f"twice. So each item has its own runes only, and these are left out: {'; '.join(found)}. Its Strikes "
        f"come out lower in another program than they are with the copied runes."
    ] if found else []


def _rune_kinds(item: dict[str, Any]) -> tuple[str, str]:
    return replay._WEAPON_RUNES if "str" in item else replay._ARMOR_RUNES


def _without_copies(item: dict[str, Any]) -> dict[str, Any]:
    """A weapon or armor with only the runes that were etched on it, where
    doubling rings copy others onto it."""
    if not item["runesFrom"]:
        return item
    own = strikes.own_runes_only(item)
    potency, tier = _rune_kinds(item)
    return {
        **item, "pot": max(own["pot"], m.rune_tier(potency, own["runes"])),
        "str" if "str" in item else "res": m.rune_label(tier, m.rune_tier(tier, own["runes"])),
        "runes": [rune for rune in own["runes"] if not m.rune_kind(rune)],
    }


#: Keys replay adds to a build for this project's own tools. A Pathbuilder
#: export has none of them.
_INTERNAL_KEYS = frozenset({
    "explorationActivity", "ledger", "portrait", "quickReference", "skillItemBonuses", "variantRules",
})
_INTERNAL_ITEM_KEYS = frozenset({
    "container", "invested", "ownPotency", "ownRunes", "parameter", "priceOverride", "runesFrom",
})


def envelope(build: dict[str, Any], conn: sqlite3.Connection) -> dict[str, Any]:
    """A build in Pathbuilder's `{"success": true, "build": {...}}`, without
    this project's own keys. One that replay made also has its rows put the way
    Pathbuilder writes them; any other is taken to be written that way."""
    plain = {
        key: value for key, value in build.items() if not key.startswith("_") and key not in _INTERNAL_KEYS
    }
    if "_derivation" in build:
        class_slug = _slug_for(conn, build["class"], ("classes",)) or ""
        attributes, land = build["attributes"], build["_derivation"]["speeds"]["land"]
        # An action a heritage gives, such as Energy Emanation, is not a feat to
        # Pathbuilder.
        actions = [
            feat[0] for feat in build["feats"]
            if feat[2] == "Awarded Feat" and feat[4] == "Heritage Feat"
            and not _slug_for(conn, feat[0], ("feats", "ancestry-features")) and _slug_for(conn, feat[0], ("actions",))
        ]
        plain |= {
            "attributes": {
                **attributes, "speed": land["base"],
                "speedBonus": attributes["speed"] + attributes["speedBonus"] - land["base"],
            },
            "mods": {skill.capitalize(): {"Item Bonus": n} for skill, n in build["skillItemBonuses"].items()},
            "feats": [
                _plain_feat(conn, feat) for feat in build["feats"]
                if feat[2].lower() not in _SKILL_ROWS and feat[0] not in actions
            ],
            "specials": [*build["specials"], *actions],
            "weapons": [
                {**_plain_item(conn, _without_copies(w), "str"), "increasedDice": False} for w in build["weapons"]
            ],
            "armor": [
                *(_plain_item(conn, _without_copies(armor), "res") for armor in build["armor"]),
                *(_plain_shield(conn, row) for row in build["equipment"] if _is_etched_shield(row)),
            ],
            "equipment": [_plain_equipment(row) for row in build["equipment"] if not _is_etched_shield(row)],
            "spellCasters": [
                _plain_caster(caster, slots)
                for caster, slots in zip(
                    build["spellCasters"], spell_capacity.per_day(conn, build, class_slug), strict=True
                )
            ],
        }
    return {"success": True, "build": plain}


def _plain_feat(conn: sqlite3.Connection, feat: list[Any]) -> list[Any]:
    """A feat row with the feat's choice at index 1 instead of in its name, as
    in `["Assurance", "Medicine", "Skill Feat", 2]`, and without the note."""
    name, choice = _split_parameter(conn, feat[0], ("feats", "class-features", "heritages"))
    if choice is None and feat[1]:
        # Replay takes a Canny Acumen's choice from its note as well.
        slug = _slug_for(conn, name, ("feats", "class-features"))
        choice = feat[1].strip() if slug and _is_choice(conn, feat, slug) else None
    if choice and choice == choice.lower():
        choice = choice.replace("-", " ").title()
    return [name, choice, *feat[2:]]


def _plain_item(conn: sqlite3.Connection, item: dict[str, Any], tier: str) -> dict[str, Any]:
    """A weapon or armor with its striking or resilient rune in `tier` alone,
    spelled "greaterStriking", and its other runes by name. Pathbuilder uses
    `increasedDice` for a larger weapon, not for a striking one."""
    first, *rest = (item[tier] or "").split() or [""]
    return {
        **{key: value for key, value in item.items() if key not in _INTERNAL_ITEM_KEYS},
        tier: first + "".join(word.capitalize() for word in rest),
        "runes": [replay._name_of(conn, rune, "equipment") for rune in item["runes"] if rune != item[tier]],
    }


def _is_etched_shield(row: Any) -> bool:
    """Whether a row of `equipment` is a shield with a rune. That goes in
    `armor`, where Pathbuilder has shields: an `equipment` row holds no runes."""
    return isinstance(row, dict) and bool(row.get("shield") and row.get("runes"))


def _plain_shield(conn: sqlite3.Connection, row: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": row["name"], "qty": row["qty"], "prof": "shield", "pot": 0, "res": "", "mat": None,
        "display": row["name"], "worn": row["worn"],
        "runes": [replay._name_of(conn, rune, "equipment") for rune in row["runes"]], "grade": "",
    }


def _plain_equipment(row: Any) -> list[Any]:
    if isinstance(row, dict):
        flags = [row["container"]] if row["container"] else []
        return [row["name"], row["qty"], *flags, *(["Invested"] if row["invested"] else [])]
    return row


def _plain_caster(caster: dict[str, Any], slots: list[int]) -> dict[str, Any]:
    """A caster with its slots, what it has prepared where Pathbuilder keeps
    that, and an innate one typed as Pathbuilder types it."""
    plain = {**caster, "perDay": slots}
    if caster["innate"]:
        plain["spellcastingType"] = "prepared"
    elif caster["spellcastingType"] == "prepared":
        plain["prepared"] = [dict(block) for block in caster["spells"]]
        if book := plain.pop("spellbook", None):
            plain["spells"] = _with_prepared(book, caster["spells"])
    plain.pop("spellbook", None)
    return plain


def _with_prepared(book: list[dict[str, Any]], prepared: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The book, which Pathbuilder keeps in `spells`, with what is prepared
    from elsewhere. A spell prepared at a higher rank is in it already."""
    ranks = {block["spellLevel"]: list(block["list"]) for block in book}
    known: set[str] = set()
    for rank in range(11):
        known.update(ranks.get(rank, []))
        for name in next((block["list"] for block in prepared if block["spellLevel"] == rank), []):
            if name not in known:
                ranks.setdefault(rank, []).append(name)
                known.add(name)
    return [{"spellLevel": rank, "list": names} for rank, names in sorted(ranks.items())]


def _settle_apex(
    document: dict[str, Any], build: dict[str, Any], conn: sqlite3.Connection
) -> str | None:
    """Record what an export leaves unsaid about the apex item its scores include.

    It has no place to mark a weapon invested, to name the attribute chosen for
    an item that offers several, or to say which of two apex items counts. Where
    one item accounts for a score above what the boosts give, that is the
    answer. Returns what was recorded, for the import report."""
    items = (document.get("gear") or {}).get("carried") or []
    found = apex.carried(conn, items)
    if not found or not any(entry.get("attributeBoosts") for entry in document["plan"]):
        return None
    try:
        boosts = replay._replay_attributes(document["plan"], document["identity"]["currentLevel"])[0]
    except KeyError:
        return None  # not an attribute, which the replay reports
    stated = build.get("abilities") or {}

    def raises(option: apex.Apex, attribute: str) -> bool:
        score = stated.get(attribute)
        return isinstance(score, int) and m.ability_mod(option.raised(boosts[attribute])) == m.ability_mod(score)

    match = next(
        (
            (item, option, attribute, active)
            for item, option, active in sorted(found, key=lambda row: not row[2])
            for attribute in option.options if raises(option, attribute)
        ),
        None,
    )
    if match is None:
        return None
    item, option, attribute, active = match
    said = []
    if not active:
        item["invested"] = True
        said.append("is invested")
    if len(option.options) > 1:
        item["apexAttribute"] = attribute
        said.append(f"raises {apex.NAMES[attribute]}")
    first = next((other for other, _, invested in found if invested or other is item), item)
    if first is not item:
        # The first one listed is the one that counts.
        del items[next(i for i, other in enumerate(items) if other is item)]
        items.insert(next(i for i, other in enumerate(items) if other is first), item)
        said.append("is the apex item that counts, so it is listed before the others")
    if not said:
        return None
    return f"The export's attributes show that {option.name} {' and '.join(said)}, which it doesn't say."


def _settle_item_choices(document: dict[str, Any], build: dict[str, Any], conn: sqlite3.Connection) -> list[str]:
    """Record the skill chosen for an item, which an export doesn't name, where
    only one of its options has a bonus in `mods` of just the item's size that
    nothing else gives. Returns what was recorded, for the import report."""
    stated = m.stated_item_bonuses(build)
    bonuses = statistic_bonuses.derive(conn, build)
    said = []
    for choice in bonuses.open_choices:
        fits = [
            skill for skill in choice.options
            if stated.get(skill) == choice.value and bonuses.from_items(skill) < choice.value
        ]
        rivals = [other for other in bonuses.open_choices if other is not choice and other.value == choice.value]
        item = next((i for i in (document.get("gear") or {}).get("carried") or [] if i["item"] == choice.slug), None)
        if len(fits) != 1 or any(fits[0] in other.options for other in rivals) or item is None:
            continue
        item["parameter"] = fits[0]
        name = replay._name_of(conn, choice.slug, "equipment")
        said.append(f"The export's {choice.value:+d} item bonus to {fits[0].capitalize()} shows what {name} raises.")
    return said


def _attribute_mismatch(
    build: dict[str, Any], derived: dict[str, Any]
) -> dict[str, Any]:
    """Where replaying the recorded boosts disagrees with the recorded scores.

    Worth reporting rather than resolving. The boosts and the scores in an
    export are two statements of the same thing, and when they differ one of
    them is wrong -- usually the scores, because they accumulate a hand edit
    that the boost list never recorded. Silently preferring either would hide a
    real mistake in the source file.

    An apex item's bonus is not such a difference: Pathbuilder folds it into the
    scores, and replay adds it to the boosts (`apex`, #63). It shows up here
    only if the item isn't among the export's gear.

    `derived` is the freshly reconstructed plan's own replayed abilities,
    already computed by the caller -- see `_overrides_for`'s docstring for
    why this and that function share one replay rather than each running its
    own of the same document.
    """
    stated = {
        key: value for key, value in (build.get("abilities") or {}).items()
        if key in ch.ATTRIBUTES and isinstance(value, int)
    }
    if not stated or not derived:
        return {}
    return {
        key: {
            "export": value,
            "derived": derived[key],
            "modifier_difference": (value - derived[key]) // 2,
        }
        for key, value in stated.items() if derived.get(key) != value
    }


def _lore_slug(name: str) -> str:
    """A Lore's display name into the form a choice records.

    Files differ on whether and where they write "Lore" -- the corpus has one
    "Theatre Lore" among eighteen bare names -- and every spelling converges on
    the same value.
    """
    return m.lore_topic(name).replace(" ", "-")


def _recover_dedication_skills(
    document: dict[str, Any],
    build: dict[str, Any],
    conn: sqlite3.Connection,
    have: dict[str, int],
) -> bool:
    """Record which skill each dedication's training was spent on.

    A dedication that trains "Stealth or Thievery plus one skill of your
    choice" leaves no trace in a Pathbuilder export beyond the skills' final
    ranks, so replay has nothing to apply and the ranks would otherwise come
    back as overrides. The export is the rules authority here -- Pathbuilder
    only lets a skill be trained if some grant paid for it -- so any skill it
    rates trained that replay still leaves untrained, and that this feat could
    have granted, is that feat's pick.

    Fixed grants ("you become trained in Arcana") need nothing recorded; replay
    applies them from the feat's text. Only `choice` grants, and the `free`
    grant that rides alongside one ("... plus one skill of your choice", which
    is routinely spent on the other half of the same pair), are inferred. A
    free pick with no such hint is indistinguishable from a class's own free
    pick and is left for the generic skill recovery (#113). Returns
    whether anything was recorded.
    """
    stated = build.get("proficiencies") or {}
    current = document["identity"]["currentLevel"]

    # Each dedication that leaves a decision to the player, with what it grants.
    pending: list[tuple[dict, dict, Any, list[dict]]] = []
    for entry in document["plan"]:
        for choice in entry.get("choices") or []:
            slug_ = choice.get("pick")
            if choice.get("slot") not in replay._FEAT_CATEGORIES or not isinstance(slug_, str):
                continue
            row = conn.execute(
                "SELECT name, traits, description FROM entries WHERE slug = ? AND pack = 'feats'",
                (slug_,),
            ).fetchone()
            if not row or "dedication" not in (row["traits"] or ""):
                continue
            parsed = feat_skill_grants.parse(row["description"])["grants"]
            if any(g["kind"] != "fixed" for g in parsed):
                pending.append((entry, choice, row, parsed))
    if not pending:
        return False
    found = False

    def unexplained(skill: str) -> bool:
        return int(stated.get(skill) or 0) > 0 and int(have.get(skill) or 0) == 0

    for entry, choice, row, parsed in pending:
        level = entry.get("level")
        slug_ = choice["pick"]
        options: list[str] = []
        picks: list[str] = []
        for grant in parsed:
            if grant["kind"] == "choice":
                options += grant["options"]
                candidates = [o for o in grant["options"] if unexplained(o)]
            elif grant["kind"] == "free":
                candidates = [o for o in options if unexplained(o)]
            else:
                continue
            if not candidates:
                continue
            have[candidates[0]] = 2
            picks.append(candidates[0])
        if not picks:
            continue
        new_choice: dict[str, Any] = {
            "slot": "skillTraining",
            "pick": picks if len(picks) > 1 else picks[0],
            "grantedBy": slug_,
            "note": (
                f"Inferred from the Pathbuilder export: {row['name']} trains these, "
                f"and nothing else in the plan accounts for them."
            ),
        }
        if level <= current:
            new_choice["status"] = "locked"
        entry.setdefault("choices", []).append(new_choice)
        found = True
    return found


def _recover_skills(
    document: dict[str, Any], build: dict[str, Any], conn: sqlite3.Connection
) -> dict[str, int]:
    """Reconstruct how the export's skill ranks were bought, from the plan up.

    The dedication picks come first, since the general training/increase
    reconstruction builds on them.
    """
    replayed, _ = _replayed(document, conn)
    if replayed is None:
        return {}
    if _recover_dedication_skills(document, build, conn, dict(replayed["proficiencies"])):
        replayed, _ = _replayed(document, conn)  # with those picks in the plan
        if replayed is None:
            return {}
    have = dict(replayed["proficiencies"])
    lores = {m.lore_topic(name): rank for name, rank in replayed["lores"]}
    return _recover_skill_progression(document, build, conn, have, lores, replayed)


def _plan_entry(document: dict[str, Any], level: int) -> dict[str, Any]:
    for entry in document["plan"]:
        if entry.get("level") == level:
            return entry
    entry = {"level": level}
    document["plan"].append(entry)
    document["plan"].sort(key=lambda e: e.get("level") or 0)
    return entry


def _fixed_by_background(conn: sqlite3.Connection, background: str | None) -> list[str]:
    row = conn.execute(
        "SELECT trained_skills FROM background_boosts WHERE background_slug = ?", (background,)
    ).fetchone()
    return json.loads((row and row["trained_skills"]) or "{}").get("fixed") or []


def _recover_skill_progression(
    document: dict[str, Any],
    build: dict[str, Any],
    conn: sqlite3.Connection,
    have: dict[str, int],
    have_lores: dict[str, int],
    replayed: dict[str, Any],
) -> dict[str, int]:
    """Spread the export's skill ranks over the grants that could have paid for them.

    The export has final ranks only (#113). The plan needs a `skillTraining`
    or `skillIncrease` per spend, so this works out a legal history: free
    training at 1st level and at each Intelligence increase, class skill
    increases, a heritage or subclass option that trains a chosen skill, and
    feats that raise ranks outright. See `skill_reconstruction` for the assignment itself.
    Whatever the grants cannot pay for is left to become an override, except a
    Lore's rank, which only a plan choice can state.
    """
    stated = build.get("proficiencies") or {}
    current = document["identity"]["currentLevel"]
    final = {s: int(stated.get(s) or 0) // 2 for s in replay.SKILLS}
    derived = {s: int(have.get(s) or 0) // 2 for s in replay.SKILLS}
    # Under "lore:<topic>", since a Lore can share a skill's name.
    lore_final: dict[str, int] = {}
    lore_derived: dict[str, int] = {}
    for name, rank in _stated_lores(build).items():
        if (topic := m.lore_topic(name)) in have_lores:
            lore_final[f"lore:{topic}"] = rank // 2
            lore_derived[f"lore:{topic}"] = have_lores[topic] // 2
    if not any(final[s] > derived[s] for s in final) and not any(
        lore_final[s] > lore_derived[s] for s in lore_final
    ):
        return {}

    progression = conn.execute(
        "SELECT trained_skills, skill_increase_levels FROM class_progression WHERE class_slug = ?",
        (document["build"].get("class"),),
    ).fetchone()
    if progression is None:
        return {}
    trained = class_skills.apply(
        document["build"]["class"], json.loads(progression["trained_skills"] or "{}"),
        skill_grants.for_character(conn, replayed)[1],
    )
    # A choice between named skills (Fighter's) is one more pick at 1st level.
    additional = int(trained.get("additional") or 0) + len(trained.get("choice", []))
    int_score = replay._replay_attributes(document["plan"], 1)[0].get("int", 10)

    def recorded(slot_name: str) -> list[int]:
        """The level of every skill the export itself has a row for."""
        return [
            entry["level"]
            for entry in document["plan"]
            for c in entry.get("choices") or []
            if c.get("slot") == slot_name and not c.get("grantedBy")
            for pick in (c["pick"] if isinstance(c.get("pick"), list) else [c.get("pick")])
            if slot_name == "skillIncrease" or pick in replay.SKILLS
        ]

    trained_levels, increased_levels = recorded("skillTraining"), recorded("skillIncrease")
    background = document["build"].get("background")
    # One that is recorded, or that is among the open picks below, isn't one more.
    settled = replayed["_derivation"]["choices_made"].get(background or "")
    is_open = any(
        pick["granted_by"][0] == background and pick["kind"] == "skill" and pick["options"]
        for pick in replayed["_derivation"]["open_skill_picks"]
    )
    if not is_open and not (settled and _attributed(document, background)):
        additional += background_skills.picks(
            conn, background or "", {"fixed": _fixed_by_background(conn, background)}
        )

    training: list[skill_reconstruction.Slot] = []
    increases: list[skill_reconstruction.Slot] = []
    count = max(additional + max((int_score - 10) // 2, 0) - trained_levels.count(1), 0)
    training += [skill_reconstruction.Slot(1) for _ in range(count)]
    applied = replayed["_derivation"]["apex"]
    # Without the boosts, how much of the modifier is the item's isn't known.
    agrees = replayed["abilities"]["int"] == (build.get("abilities") or {}).get("int")
    if applied and applied["attribute"] == "int" and agrees:
        training += [
            skill_reconstruction.Slot(current, applied["slug"])
            for _ in range(applied["modifier"] - applied["modifier_from_boosts"])
        ]
    for lv in json.loads(progression["skill_increase_levels"] or "[]"):
        if lv <= current and lv not in increased_levels:
            increases.append(skill_reconstruction.Slot(lv))

    # What a heritage, subclass option, feat or Intelligence boost leaves to the
    # player, and the skill due for one that two sources train.
    for pick in replayed["_derivation"]["open_skill_picks"]:
        if pick["kind"] == "lore":
            continue
        # One the class and background share is just another 1st-level pick.
        source = pick["granted_by"][0] if pick["granted_by"][0] != background else None
        options = pick["options"] or ()
        slot = skill_reconstruction.Slot(
            pick["level"], source, options=tuple(options) if any(not derived[s] for s in options) else None
        )
        training.append(slot)
        increases += [
            skill_reconstruction.Slot(at, source, pin_target=rank, link=slot)
            for at, rank in pick["raises"] if at <= current
        ]

    # Skills trained by something other than the class and background arrive
    # at a level of their own, and nothing can be raised before then.
    trained_at = {s: 1 for s in replay.SKILLS if derived[s] > 0}
    for entry in document["plan"]:
        entry_level = entry.get("level")
        if not isinstance(entry_level, int):
            continue
        for choice in entry.get("choices") or []:
            picks = choice.get("pick")
            if choice.get("slot") == "skillTraining" and entry_level > 1:
                for pick in picks if isinstance(picks, list) else [picks]:
                    if pick in trained_at:
                        trained_at[pick] = max(trained_at[pick], entry_level)
            elif choice.get("slot") in replay._FEAT_CATEGORIES and isinstance(picks, str):
                feat = conn.execute(
                    "SELECT description FROM entries WHERE slug = ? AND pack = 'feats'", (picks,)
                ).fetchone()
                if not feat:
                    continue
                for target in skill_reconstruction.feat_increase_steps(
                    feat_skill_grants.clean(feat["description"])
                ):
                    if entry_level <= current:
                        increases.append(
                            skill_reconstruction.Slot(entry_level, picks, pin_target=target)
                        )

    trained_at |= {lore: 1 for lore in lore_final}
    for grant in replayed["_derivation"]["granted_skills"]:
        key = grant["name"] if grant["kind"] == "skill" else f"lore:{m.lore_topic(grant['name'])}"
        if grant["new"] and key in trained_at:
            trained_at[key] = grant["level"]
    missing = sum(max(rank - lore_derived[lore], 0) for lore, rank in lore_final.items())
    assigned_training, assigned_increases, shortfall = skill_reconstruction.solve(
        final | lore_final, derived | lore_derived, trained_at, training, increases
    ) if missing <= len(increases) else ([], [], {"lore": missing})
    if shortfall and missing:
        # Not every rank can be paid for, and a Lore can also rise by itself
        # (Additional Lore), so skills come first.
        assigned_training, assigned_increases, shortfall = skill_reconstruction.solve(
            final, derived, trained_at, training, increases
        )
        used = [id(a.slot) for a in assigned_increases]
        _, for_lores, lore_shortfall = skill_reconstruction.solve(
            lore_final, lore_derived, trained_at, [], [s for s in increases if id(s) not in used]
        )
        assigned_increases += for_lores
        _state_lore_ranks(document, lore_final, lore_shortfall, current)

    def record(level: int, slot_name: str, pick: str, source: str | None, note: str) -> None:
        if pick.startswith("lore:"):
            pick = _lore_slug(pick.removeprefix("lore:"))
        choice: dict[str, Any] = {"slot": slot_name, "pick": pick}
        if source:
            choice["grantedBy"] = source
        choice["note"] = note
        if level <= current:
            choice["status"] = "locked"
        _plan_entry(document, level).setdefault("choices", []).append(choice)

    note = (
        "Reconstructed from the Pathbuilder export's final ranks, which do not say "
        "when each was gained. A legal history, not necessarily the one played."
    )
    level_one = [a.skill for a in assigned_training if a.slot.level == 1 and not a.slot.source]
    if level_one:
        _plan_entry(document, 1).setdefault("choices", []).append(
            {"slot": "skillTraining", "pick": level_one, "status": "locked", "note": note}
        )
    for assignment in assigned_training:
        if assignment.slot.level == 1 and not assignment.slot.source:
            continue
        record(assignment.slot.level, "skillTraining", assignment.skill, assignment.slot.source, note)
    for assignment in sorted(assigned_increases, key=lambda a: a.slot.level):
        if assignment.slot.link:
            continue  # comes with the skill it trained, which replay knows
        record(assignment.slot.level, "skillIncrease", assignment.skill, assignment.slot.source, note)
    return shortfall


def _state_lore_ranks(
    document: dict[str, Any], final: dict[str, int], shortfall: dict[str, int], current: int
) -> None:
    """Record the Lore ranks no skill increase accounts for, each at the first
    level that allows it. As with the Lores themselves (`_recover_lores`), the
    rank is what the export states and only its source is unknown."""
    raised: dict[int, list[str]] = {}
    for lore, steps in shortfall.items():
        for rank in range(final[lore], final[lore] - steps, -1):
            at = min(max(skill_reconstruction.MIN_LEVEL[rank], 3), current)
            raised.setdefault(at, []).append(_lore_slug(lore.removeprefix("lore:")))
    for level, picks in sorted(raised.items()):
        _plan_entry(document, level).setdefault("choices", []).append({
            "slot": "skillIncrease",
            "pick": sorted(picks),
            # Not one of the class's own increases.
            "grantedBy": "pathbuilder-import",
            "status": "locked",
            "note": (
                "Lore ranks carried over from the Pathbuilder export. The class's skill "
                "increases do not account for them, so their real source -- a feat such as "
                "Additional Lore -- is worth recording here."
            ),
        })


def _stated_lores(build: dict[str, Any]) -> dict[str, int]:
    """The export's Lores that are at least trained. One at rank 0 is only
    listed, and one with no rank is trained."""
    ranks = {
        str(row[0]).strip(): row[1] if len(row) > 1 and isinstance(row[1], int) else 2
        for row in build.get("lores") or []
        if isinstance(row, (list, tuple)) and row
    }
    return {name: rank for name, rank in ranks.items() if rank}


def _replaced_default(
    document: dict[str, Any], conn: sqlite3.Connection, stated: dict[str, int]
) -> dict[str, Any] | None:
    """An open pick for the Lore a background only offers as one of several
    ("or a Lore skill associated with your school"), if the export lacks it."""
    slug = document["build"].get("background") or ""
    row = conn.execute(
        "SELECT trained_skills FROM background_boosts WHERE background_slug = ?", (slug,)
    ).fetchone()
    text = background_skills.description(conn, slug)
    recorded = {m.lore_topic(name) for name in stated}
    for lore in background_skills.apply(slug, json.loads((row and row[0]) or "{}"))["lore"]:
        if background_skills.replaceable(lore, text) and m.lore_topic(lore) not in recorded:
            return {
                "level": 1, "options": None, "granted_by": [slug], "raises": [],
                "source": slug.replace("-", " ").title(),
            }
    return None


def _recover_lores(
    document: dict[str, Any], build: dict[str, Any], conn: sqlite3.Connection
) -> None:
    """Record Lores the plan does not account for as explicit grants.

    Pathbuilder keeps Lores in their own `lores` array, separate from the feat
    tuples, so nothing in a reconstructed plan explains them. Some are
    derivable: a background's, a class's and a subclass option's Lores come
    back on their own. The rest are the player's picks, or a feat's.

    Those go first to the Lores that a background, heritage, subclass option or
    feat leaves to the player, the highest rank to one that rises by itself. Anything left is
    added as a `skillTraining` choice at 1st level. That is what the slot is
    for, and without it a character silently loses most of their Lores.
    """
    stated = _stated_lores(build)
    if not stated:
        return
    replayed, _ = _replayed(document, conn)
    if replayed is None:
        return
    derived = {m.lore_topic(name) for name, _ in replayed["lores"]}

    missing = sorted(name for name in stated if m.lore_topic(name) not in derived)
    current = document["identity"]["currentLevel"]
    open_picks = [p for p in replayed["_derivation"]["open_skill_picks"] if p["kind"] == "lore"]
    if default := _replaced_default(document, conn, stated):
        # Recording a Lore for the background's own takes that one's place.
        open_picks.append(default)
    for pick in sorted(open_picks, key=lambda p: -len(p["raises"])):
        if not missing:
            break
        options = {m.lore_topic(o) for o in pick["options"] or ()}
        fitting = [n for n in missing if not options or m.lore_topic(n) in options]
        if not fitting:
            continue
        name = max(fitting, key=lambda n: stated[n])
        missing.remove(name)
        _plan_entry(document, pick["level"]).setdefault("choices", []).append({
            "slot": "skillTraining",
            "pick": _lore_slug(name),
            "grantedBy": pick["granted_by"][0],
            "note": (
                f"Inferred from the Pathbuilder export: {pick['source']} leaves a Lore to the player, "
                f"and nothing else in the plan accounts for this one."
            ),
            **({"status": "locked"} if pick["level"] <= current else {}),
        })
    if not missing:
        return

    level_one = next(
        (entry for entry in document["plan"] if entry.get("level") == 1), None
    )
    if level_one is None:
        level_one = {"level": 1}
        document["plan"].insert(0, level_one)
    level_one.setdefault("choices", []).append({
        "slot": "skillTraining",
        "pick": [_lore_slug(name) for name in missing],
        "note": (
            "Lores carried over from the Pathbuilder export. Replaying the plan "
            "does not account for them, so their real source -- a feat or a "
            "free pick -- is worth recording here."
        ),
    })
