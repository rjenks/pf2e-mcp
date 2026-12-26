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
  anywhere better -- that prose is rescued into the choice's `note`.
- **Automatic features.** Pathbuilder writes these as "Awarded Feat" entries
  mixed in with chosen ones. They are recorded as `automatic` rather than as
  choices, so they do not consume a feat budget that they never spent.
- **Anything above the current level.** There is nothing there to import.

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
from typing import Any

from . import casting, class_skills
from . import character as ch
from . import character_replay as replay
from . import feat_skill_grants
from . import pf2e_math as m
from . import skill_reconstruction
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

#: Known cases where Pathbuilder's own display name for an entry disagrees
#: with the rules database's name outright -- not a reformatting `_slug_for`
#: could derive (case, punctuation, word order), but a genuinely different
#: string. "Battle Ready" is Pathbuilder's label for the Orc heritage the
#: rules data names "Battle-Ready Orc"; every *other* Orc heritage (Badlands,
#: Deep, Grave, Hold-Scarred, Rainfall, Winter) matches Pathbuilder's label
#: verbatim, so this is a one-off data quirk, not a pattern worth a general
#: rule (#99).
#:
#: Keyed by (lowercased Pathbuilder name, packs) so an alias only applies in
#: the pack it was actually observed for. Deliberately small and grown one
#: entry at a time as a real mismatch is confirmed, rather than attempting to
#: enumerate every possible Pathbuilder/rules-data disagreement up front --
#: of 328 ingested heritages, this is the only one found to disagree at all.
_NAME_ALIASES: dict[tuple[str, tuple[str, ...] | None], str] = {
    ("battle ready", ("heritages",)): "battle-ready-orc",
}

#: A feat name carrying its parameter, as Pathbuilder writes it:
#: "Assurance (Medicine)", "Specialty Crafting (Stonemasonry)".
_PARAMETERISED = re.compile(r"^(?P<name>.+?)\s*\((?P<parameter>[^)]+)\)\s*$")


def _slug_for(
    conn: sqlite3.Connection, name: str | None, packs: tuple[str, ...] | None = None
) -> str | None:
    """Resolve a display name to a slug, preferring the named packs.

    This is the only place in the new format where a name is matched, and it
    runs once, at import. Everything downstream works from the slug it
    produces, which is the point.

    Falls back to `_NAME_ALIASES` when the exact name has no match -- a
    handful of confirmed cases where Pathbuilder's own display name for an
    entry is not a reformatting of the rules data's name (case, punctuation,
    word order all already match via `COLLATE NOCASE`), but a genuinely
    different string.
    """
    if not name:
        return None
    name = str(name).strip()
    if packs:
        marks = ",".join("?" * len(packs))
        row = conn.execute(
            f"SELECT slug FROM entries WHERE name = ? COLLATE NOCASE "
            f"AND pack IN ({marks}) LIMIT 1",
            (name, *packs),
        ).fetchone()
        if row:
            return row["slug"]
        # Deliberately no cross-pack fallback when packs were named. "Chosen
        # One" is a background and not any kind of feat, so a file recording it
        # as an ancestry feat has a real mistake in it; falling back would
        # convert that mistake into a confident, wrong slug -- exactly the
        # silent mismatching this format exists to stop. An alias is scoped
        # the same way, for the same reason.
        return _NAME_ALIASES.get((name.lower(), packs))
    row = conn.execute(
        "SELECT slug FROM entries WHERE name = ? COLLATE NOCASE LIMIT 1", (name,)
    ).fetchone()
    if row:
        return row["slug"]
    return _NAME_ALIASES.get((name.lower(), None))


def _describe_unresolved(conn: sqlite3.Connection, name: str) -> str:
    """A name that did not resolve, plus where it *was* found, if anywhere."""
    row = conn.execute(
        "SELECT pack FROM entries WHERE name = ? COLLATE NOCASE LIMIT 1", (name,)
    ).fetchone()
    return f"{name!r} (exists as {row['pack']})" if row else repr(name)


#: Every striking tier's slug, for noticing that one already resolved out of a
#: weapon's named rune list.
_STRIKING_SLUGS = frozenset({"striking", "striking-greater", "striking-major"})


def _rune_slugs(
    conn: sqlite3.Connection, runes: list[Any], unresolved: list[str], where: str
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
        slug = _slug_for(conn, rune, ("equipment",))
        if not slug:
            slug = _slug_for(conn, rune.title(), ("equipment",))
        if not slug:
            # Exports write a graded rune as "major striking"; the rules data
            # names it "Striking (Major)".
            words = rune.title().split()
            if len(words) == 2 and words[0] in ("Greater", "Major", "Lesser", "Moderate"):
                slug = _slug_for(conn, f"{words[1]} ({words[0]})", ("equipment",))
        if slug:
            out.append(slug)
        else:
            unresolved.append(f"{where} rune: {_describe_unresolved(conn, rune)}")
    return out


def _split_parameter(
    conn: sqlite3.Connection, name: str, packs: tuple[str, ...] | None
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
    if _slug_for(conn, name, packs):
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
    """Pathbuilder's `pot`, `res` and `increasedDice` fields as rune slugs.

    Pathbuilder keeps fundamental runes out of the `runes` list and in fields
    of their own -- `pot` as an integer, `res` as either a name or a tier
    number. The native format has one list, so they are folded in here. Missing
    this is why an imported character's Armor Class came out up to three points
    low.

    Striking is the exception that needs `already_striking`: a *graded*
    striking rune travels by name in the `runes` list and sets the boolean
    too, so a weapon carrying "greater striking" would otherwise import as
    both `striking-greater` and a redundant `striking`.
    """
    out: list[str] = []
    try:
        tier = int(potency or 0)
    except (TypeError, ValueError):
        tier = 0
    if 1 <= tier <= 3:
        out.append(f"{potency_prefix}-{tier}")

    if striking and not already_striking:
        # Pathbuilder writes the tier's name into `str`; the boolean
        # `increasedDice` says only that *some* striking rune is present.
        text = str(striking).strip().lower() if isinstance(striking, str) else ""
        out.append({"greater striking": "striking-greater",
                    "major striking": "striking-major"}.get(text, "striking"))

    if resilient:
        text = str(resilient).strip().lower()
        if text.isdigit():
            text = {"1": "resilient", "2": "greater resilient",
                    "3": "major resilient"}.get(text, "")
        for slug, name in (
            ("resilient-major", "major resilient"),
            ("resilient-greater", "greater resilient"),
            ("resilient", "resilient"),
        ):
            if text == name:
                out.append(slug)
                break
    return out


def _gear_from_export(
    conn: sqlite3.Connection, build: dict[str, Any], unresolved: list[str]
) -> dict[str, Any]:
    """Pathbuilder's three item lists back into one `carried` list."""
    carried: list[dict[str, Any]] = []

    for weapon in build.get("weapons") or []:
        slug = _slug_for(conn, weapon.get("name"), ("equipment",))
        if not slug:
            continue
        item: dict[str, Any] = {"item": slug}
        if (weapon.get("qty") or 1) != 1:
            item["quantity"] = weapon["qty"]
        runes = _rune_slugs(conn, weapon.get("runes"), unresolved, str(weapon.get("name")))
        runes += _fundamental_runes(
            weapon.get("pot"), "weapon-potency",
            striking=weapon.get("str") or weapon.get("increasedDice"),
            already_striking=any(r in _STRIKING_SLUGS for r in runes),
        )
        if runes:
            item["runes"] = runes
        carried.append(item)

    for armor in build.get("armor") or []:
        slug = _slug_for(conn, armor.get("name"), ("equipment",))
        if not slug:
            continue
        item = {"item": slug}
        if armor.get("worn"):
            item["worn"] = True
        runes = _rune_slugs(conn, armor.get("runes"), unresolved, str(armor.get("name")))
        runes += _fundamental_runes(
            armor.get("pot"), "armor-potency", resilient=armor.get("res"),
        )
        if runes:
            item["runes"] = runes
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
        slug = _slug_for(conn, name, ("equipment",))
        if not slug:
            continue
        item = {"item": slug}
        if quantity != 1:
            item["quantity"] = quantity
        if any(f.lower() == "invested" for f in flags):
            item["invested"] = True
        if container := next((containers[f] for f in flags if containers.get(f)), None):
            item["container"] = container
        carried.append(item)

    money = build.get("money") or {}
    currency = {c: money[c] for c in ("pp", "gp", "sp", "cp") if money.get(c)}

    gear: dict[str, Any] = {}
    if currency:
        gear["currency"] = currency
    if carried:
        gear["carried"] = carried
    return gear


def _spellcasting_from_export(
    conn: sqlite3.Connection, build: dict[str, Any]
) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    for caster in build.get("spellCasters") or []:
        spells: dict[str, list[str]] = {}
        for block in caster.get("spells") or []:
            slugs = [
                slug for slug in (
                    _slug_for(conn, name, ("spells",))
                    for name in block.get("list") or []
                ) if slug
            ]
            if slugs:
                spells[str(block.get("spellLevel", 0))] = slugs
        entry: dict[str, Any] = {
            "name": caster.get("name") or "Spellcasting",
            "tradition": caster.get("magicTradition") or "arcane",
            "type": caster.get("spellcastingType") or "prepared",
        }
        if caster.get("ability"):
            entry["ability"] = caster["ability"]
        if spells:
            entry["spells"] = spells
        entries.append(entry)

    # Each group becomes an entry of its own, since only an entry can record
    # the attribute its spells use. One without an attribute has nothing to
    # record, and replay works it out from the bare list.
    focus_spells: list[str] = []
    for group in casting.focus_groups(build):
        by_rank: dict[str, list[str]] = {}
        for name in group["cantrips"] + group["spells"]:
            slug = _slug_for(conn, name, ("spells",))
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
    if build.get("focusPoints"):
        spellcasting["focusPoints"] = build["focusPoints"]
    if focus_spells:
        spellcasting["focusSpells"] = focus_spells
    return spellcasting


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

    def slug(name: str | None, packs: tuple[str, ...] | None, where: str) -> str | None:
        # Pathbuilder writes a placeholder rather than omitting an empty field.
        if not name or str(name).strip().lower() in _PLACEHOLDERS:
            return None
        value = _slug_for(conn, name, packs)
        if not value:
            unresolved.append(f"{where}: {_describe_unresolved(conn, str(name))}")
        return value

    level = int(build.get("level") or 1)

    document: dict[str, Any] = {
        "schemaVersion": ch.SCHEMA_VERSION,
        "identity": {
            "name": build.get("name") or "Unnamed",
            "currentLevel": level,
        },
    }
    # `build_fetch_pathbuilder` stamps the export id onto the envelope, since
    # Pathbuilder's own payload doesn't carry it. Kept so the build can be
    # pulled again without hunting for the URL -- see the schema field for why
    # it is a pointer and not an identity.
    pathbuilder_id = export.get("_pathbuilderId") if isinstance(export, dict) else None
    if isinstance(pathbuilder_id, int):
        document["identity"]["pathbuilderId"] = pathbuilder_id
    document |= {
        "build": {
            "ancestry": slug(build.get("ancestry"), ("ancestries",), "ancestry"),
            "heritage": slug(build.get("heritage"), ("heritages",), "heritage"),
            "background": slug(build.get("background"), ("backgrounds",), "background"),
            "class": slug(build.get("class"), ("classes",), "class"),
        },
    }
    deity = slug(build.get("deity"), ("deities",), "deity")
    if deity:
        document["build"]["deity"] = deity
    languages = [str(lang).lower() for lang in build.get("languages") or []]
    if languages:
        document["build"]["languages"] = languages

    # --- the plan, reconstructed from the feat tuples' level and category
    boosts = _boosts_from_breakdown((build.get("abilities") or {}).get("breakdown") or {})
    levels: dict[int, dict[str, Any]] = {}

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
        target_slot = _BUCKET_SLOTS.get(_feat_slot_bucket(category, False) or "")
        if target_slot and _free_archetype_slot(feat) is not None:
            # Only a character using the variant has this slot.
            target_slot = "archetypeFeat"
            document["build"]["variantRules"] = ["freeArchetype"]
        base_name, parameter = _split_parameter(
            conn, str(name), _SLOT_PACKS.get(target_slot or "", ("feats",))
        )

        if target_slot is None:
            # A skill increase is a plan choice, just not a feat one.
            if "increase" in key:
                # Some files name the row "Skill Increase: Acrobatics" and
                # others just "Acrobatics"; both mean the skill.
                skill = base_name.split(":")[-1].strip().lower()
                at(feat_level).setdefault("choices", []).append(
                    {"slot": "skillIncrease", "pick": skill}
                )
                continue
            # Heritage is recorded once in `build`. Everything else that fills
            # no slot -- awarded feats, automatic class features -- is a grant.
            if "heritage" in key:
                continue
            pick = _slug_for(conn, base_name, ("feats", "class-features"))
            if pick:
                at(feat_level).setdefault("automatic", []).append(pick)
            continue

        pick = _slug_for(conn, base_name, _SLOT_PACKS.get(target_slot, None))

        if not pick:
            unresolved.append(
                f"level {feat_level} {category}: "
                f"{_describe_unresolved(conn, base_name)}"
            )
            continue

        choice: dict[str, Any] = {"slot": target_slot, "pick": pick}
        if parameter:
            choice["parameter"] = parameter
        # Agent-authored builds put explanatory prose in the "choice" slot for
        # want of anywhere better. That is exactly what `note` is for.
        if isinstance(note, str) and note.strip():
            choice["note"] = note.strip()
        if feat_level <= level:
            choice["status"] = "locked"
        at(feat_level).setdefault("choices", []).append(choice)

    for boost_level, entry in boosts.items():
        at(boost_level)["attributeBoosts"] = entry

    document["plan"] = [levels[n] for n in sorted(levels)]

    # --- gear, spells, and anything the plan cannot account for
    gear = _gear_from_export(conn, build, unresolved)
    if gear:
        document["gear"] = gear
    spellcasting = _spellcasting_from_export(conn, build)
    if spellcasting:
        document["spellcasting"] = spellcasting

    notes = build.get("notes")
    if isinstance(notes, str) and notes.strip():
        document["notes"] = [{
            "heading": "Imported notes",
            "body": notes.strip(),
        }]

    skill_shortfall = _recover_skills(document, build, conn)
    _recover_lores(document, build, conn)

    # `_overrides_for` and `_attribute_mismatch` both diff the export against
    # a fresh replay of this same, now-final document -- computed once and
    # shared, rather than each running its own full plan replay. Must happen
    # after `_recover_lores`, which can still mutate `document["plan"]`
    # above (adding a Lore's `skillTraining` choice); replaying before that
    # would diff against a plan neither function is actually looking at.
    try:
        replayed = replay.at_level(document, document["identity"]["currentLevel"], conn)
    except ValueError:
        replayed = {}

    overrides, unexplained = _overrides_for(build, replayed.get("proficiencies") or {})
    if overrides:
        document["proficiencyOverrides"] = overrides

    document["_import"] = {
        "source": "pathbuilder",
        "unresolved": unresolved,
        "attribute_mismatch": _attribute_mismatch(build, replayed.get("abilities") or {}),
        "stated_proficiencies": sorted(overrides),
        "note": (
            "Proficiencies the export claims that replaying the plan cannot "
            "reach are recorded as overrides sourced to the import. Each one is "
            "either a genuine feat grant the rules data cannot model, or a gap "
            "in derivation worth closing."
        ) if overrides else "Every proficiency in the export was derivable.",
    }
    if unexplained:
        document["_import"]["derived_higher_than_export"] = unexplained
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
                "note": (
                    "Carried over from the Pathbuilder export; replaying the "
                    "plan reaches only "
                    f"{ch.RANK_NAMES[min(have // 2, 4)]}."
                ),
            }
        elif have > value:
            unexplained.append(f"{key}: derived {have}, export {value}")
    return overrides, unexplained


def to_pathbuilder(
    document: Any, level: int | None, conn: sqlite3.Connection
) -> dict[str, Any]:
    """Render a character at a level as a Pathbuilder export.

    Wraps the replay result in Pathbuilder's envelope and drops the
    underscore-prefixed keys the format uses for provenance, so the result is a
    plain Pathbuilder file that its importer will accept.
    """
    build = replay.at_level(document, level, conn)
    clean = {key: value for key, value in build.items() if not key.startswith("_")}
    return {"success": True, "build": clean}


def _attribute_mismatch(
    build: dict[str, Any], derived: dict[str, Any]
) -> dict[str, Any]:
    """Where replaying the recorded boosts disagrees with the recorded scores.

    Worth reporting rather than resolving. The boosts and the scores in an
    export are two statements of the same thing, and when they differ one of
    them is wrong -- usually the scores, because they accumulate an apex item
    or a hand edit that the boost list never recorded. Silently preferring
    either would hide a real mistake in the source file.

    The apex-item case is common enough to name: an apex item raises one
    modifier by 1 and Pathbuilder folds that into the scores, while replay
    derives from boosts alone and so comes out one modifier short (#63).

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

    Strips a trailing "Lore" that some files include and others do not -- the
    corpus has one "Theatre Lore" among eighteen bare names -- so both spellings
    converge on the same value.
    """
    text = m.correct_lore_spelling(str(name)).strip()
    if text.lower().endswith(" lore"):
        text = text[:-5].strip()
    return text.lower().replace(" ", "-")


def _recover_dedication_skills(
    document: dict[str, Any],
    build: dict[str, Any],
    conn: sqlite3.Connection,
    have: dict[str, int],
) -> None:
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
    pick and is left for the generic skill recovery (#113).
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
        return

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


def _recover_skills(
    document: dict[str, Any], build: dict[str, Any], conn: sqlite3.Connection
) -> dict[str, int]:
    """Reconstruct how the export's skill ranks were bought, from the plan up.

    One replay serves both steps -- the dedication picks and the general
    training/increase reconstruction -- since the second builds on the first.
    """
    try:
        have = dict(
            replay.at_level(document, document["identity"]["currentLevel"], conn)["proficiencies"]
        )
    except ValueError:
        return {}
    _recover_dedication_skills(document, build, conn, have)
    return _recover_skill_progression(document, build, conn, have)


def _plan_entry(document: dict[str, Any], level: int) -> dict[str, Any]:
    for entry in document["plan"]:
        if entry.get("level") == level:
            return entry
    entry = {"level": level}
    document["plan"].append(entry)
    document["plan"].sort(key=lambda e: e.get("level") or 0)
    return entry


def _recover_skill_progression(
    document: dict[str, Any],
    build: dict[str, Any],
    conn: sqlite3.Connection,
    have: dict[str, int],
) -> dict[str, int]:
    """Spread the export's skill ranks over the grants that could have paid for them.

    The export has final ranks only (#113). The plan needs a `skillTraining`
    or `skillIncrease` per spend, so this works out a legal history: free
    training at 1st level and at each Intelligence increase, class skill
    increases, a heritage that trains a chosen skill, and feats that raise
    ranks outright. See `skill_reconstruction` for the assignment itself.
    Whatever the grants cannot pay for is left to become an override.
    """
    stated = build.get("proficiencies") or {}
    current = document["identity"]["currentLevel"]
    final = {s: int(stated.get(s) or 0) // 2 for s in replay.SKILLS}
    derived = {s: int(have.get(s) or 0) // 2 for s in replay.SKILLS}
    if not any(final[s] > derived[s] for s in final):
        return {}

    progression = conn.execute(
        "SELECT trained_skills, skill_increase_levels FROM class_progression WHERE class_slug = ?",
        (document["build"].get("class"),),
    ).fetchone()
    if progression is None:
        return {}
    trained = class_skills.apply(
        document["build"]["class"], json.loads(progression["trained_skills"] or "{}")
    )
    # A choice between named skills (Fighter's) is one more pick at 1st level.
    additional = int(trained.get("additional") or 0) + len(trained.get("choice", []))
    int_score = replay._replay_attributes(document["plan"], 1)[0].get("int", 10)
    level_one_picks = sum(
        len(c["pick"]) if isinstance(c.get("pick"), list) else 1
        for entry in document["plan"] if entry.get("level") == 1
        for c in entry.get("choices") or []
        if c.get("slot") == "skillTraining" and not c.get("grantedBy")
    )

    training: list[skill_reconstruction.Slot] = []
    increases: list[skill_reconstruction.Slot] = []
    count = max(additional + max((int_score - 10) // 2, 0) - level_one_picks, 0)
    training += [skill_reconstruction.Slot(1) for _ in range(count)]
    training += [
        skill_reconstruction.Slot(lv, "intelligence")
        for lv in replay.int_gain_levels(document["plan"], current)
    ]
    for lv in json.loads(progression["skill_increase_levels"] or "[]"):
        if lv <= current:
            increases.append(skill_reconstruction.Slot(lv))

    heritage = document["build"].get("heritage")
    row = conn.execute(
        "SELECT description FROM entries WHERE slug = ? AND pack = 'heritages'", (heritage,)
    ).fetchone() if heritage else None
    if row:
        grants_training, expert_at = skill_reconstruction.heritage_training(
            feat_skill_grants.clean(row["description"])
        )
        if grants_training:
            slot = skill_reconstruction.Slot(1, heritage)
            training.append(slot)
            if expert_at and expert_at <= current:
                increases.append(
                    skill_reconstruction.Slot(expert_at, heritage, pin_target=2, link=slot)
                )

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

    assigned_training, assigned_increases, shortfall = skill_reconstruction.solve(
        final, derived, trained_at, training, increases
    )

    def record(level: int, slot_name: str, pick: str, source: str | None, note: str) -> None:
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
        record(assignment.slot.level, "skillIncrease", assignment.skill, assignment.slot.source, note)
    return shortfall


def _recover_lores(
    document: dict[str, Any], build: dict[str, Any], conn: sqlite3.Connection
) -> None:
    """Record Lores the plan does not account for as explicit grants.

    Pathbuilder keeps Lores in their own `lores` array, separate from the feat
    tuples, so nothing in a reconstructed plan explains them. Some are
    derivable -- a background's granted Lore comes back on its own -- but the
    rest arrive from sources the rules data does not model, most often a
    subclass option that names its skills in prose only (#62).

    Anything replay cannot reach is added as a `skillTraining` choice at 1st
    level. That is what the slot is for, and without it a character silently
    loses most of their Lores: one real 10th-level build kept one of seven.
    """
    stated = {
        str(row[0]).strip(): row[1]
        for row in build.get("lores") or []
        if isinstance(row, (list, tuple)) and row
    }
    if not stated:
        return
    try:
        derived = {
            m.lore_topic(name) for name, _ in replay.at_level(
                document, document["identity"]["currentLevel"], conn
            )["lores"]
        }
    except ValueError:
        derived = set()

    missing = sorted(name for name in stated if m.lore_topic(name) not in derived)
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
            "does not account for them, so their real source -- a subclass "
            "option, a feat, or a free pick -- is worth recording here."
        ),
    })
