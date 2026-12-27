"""Every class DC a character has: their class's, and one for each other class
an archetype makes them trained in ("You become trained in fighter class DC",
Fighter Dedication).

"This DC equals 10 plus their proficiency bonus for their class DC [...] plus
the modifier for the class's key attribute modifier" (Player Core pg. 27, AoN
Rules.aspx?ID=2051): the key attribute of the class the DC belongs to, not the
character's own.

The first half is about which attribute that can be. Most class items list the
options, but a rogue's racket adds one ("You can choose Strength as your key
attribute", Ruffian) and a psychic's subconscious mind sets it. Both are in the
option's `subfeatures.keyOptions`. tests/test_key_attribute.py compares those
with the text of every subclass option.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable

from . import casting
from . import pf2e_math as m

_ATTRIBUTE_NAMES = {short: name.capitalize() for name, short in m.ABILITY_KEYS.items()}

#: The one option whose own list is too wide: "You can choose the spellcasting
#: ability score for the multiclass archetype you chose as your key ability score."
_ARCHETYPES_ATTRIBUTE = "eldritch-trickster"
_CASTER_DEDICATION = "spellcasting-multiclass-archetype"


def _key_options_of(entry: dict[str, Any]) -> list[str]:
    return (entry["system"].get("subfeatures") or {}).get("keyOptions") or []


def _class_options(conn: sqlite3.Connection, class_slug: str) -> list[str]:
    row = conn.execute("SELECT key_ability FROM class_progression WHERE class_slug = ?", (class_slug,)).fetchone()
    return json.loads(row["key_ability"] or "[]") if row else []


def _is_option_of(entry: dict[str, Any], class_slug: str) -> bool:
    return any(tag.startswith(f"{class_slug}-") for tag in json.loads(entry["other_tags"] or "[]"))


def key_options(
    conn: sqlite3.Connection, class_slug: str, held: Any, feats: Iterable[Any] = ()
) -> list[str]:
    """The attributes a character of the class can have as their key attribute,
    the class's own first. `held` is their `passive_traits.recorded_entries`
    and `feats` their feat rows. Empty for a psychic with no subconscious mind."""
    found = list(_class_options(conn, class_slug))
    for entry in held.held.values():
        if entry["pack"] == "class-features" and (options := _key_options_of(entry)):
            if _is_option_of(entry, class_slug):
                if entry["slug"] == _ARCHETYPES_ATTRIBUTE:
                    options = _archetype_attribute(conn, held, feats) or options
                found += [a for a in options if a not in found]
    return found


def _archetype_attribute(conn: sqlite3.Connection, held: Any, feats: Iterable[Any]) -> list[str]:
    """The spellcasting attribute of the archetype the racket gave, which is
    that of the first such dedication taken. Empty if none is recorded, or if
    the archetype leaves it open too."""
    dedications = {
        e["name"]: e for e in held.held.values() if _CASTER_DEDICATION in json.loads(e["other_tags"] or "[]")
    }
    taken = sorted((f for f in feats if f and f[0] in dedications), key=lambda f: f[3] if len(f) > 3 else 1)
    if not taken:
        return []
    entry = dedications[taken[0][0]]
    stated = [ability for _, (_, ability) in casting.feat_statements(conn, [entry["id"]])]
    if not stated:
        # "You cast spells like a summoner": the class says it.
        stated = [casting.class_statement(conn, entry["slug"].removesuffix("-dedication"))[1]]
    return [stated[0]] if stated[0] else []


def key_options_by_subclass(conn: sqlite3.Connection, class_slug: str, held: Any) -> dict[str, list[str]]:
    """{subclass option: the key attributes it adds} for a class where that
    depends on a choice the character hasn't made yet."""
    made = {tag for e in held.held.values() for tag in json.loads(e["other_tags"] or "[]")}
    found = {}
    for row in conn.execute(
        "SELECT name, other_tags, raw_json FROM entries WHERE pack = 'class-features' AND other_tags LIKE ? "
        "ORDER BY name", (f'%"{class_slug}-%',),
    ):
        tags = {t for t in json.loads(row["other_tags"]) if t.startswith(f"{class_slug}-")}
        options = _key_options_of({"system": json.loads(row["raw_json"]).get("system") or {}})
        if options and not tags & made:
            found[row["name"]] = options
    return found


def key_attribute(options: list[str], recorded: Any, class_boosts: Iterable[str] = ()) -> tuple[str, str | None]:
    """(the key attribute, what is wrong with the record) given what the class
    and subclass allow. With none recorded it is the one that got the class's
    attribute boost, which always goes to the key attribute (Player Core pg.
    91, AoN Rules.aspx?ID=2101), and without that boost the first allowed."""
    boosted = [str(a).lower() for a in class_boosts]
    recorded = str(recorded or "").lower()
    if not recorded and len(boosted) == 1 and (not options or boosted[0] in options):
        recorded = boosted[0]
    if not options:
        # A psychic whose subconscious mind isn't recorded.
        return recorded if recorded in _ATTRIBUTE_NAMES else "int", None
    if recorded in options:
        return recorded, None
    key = options[0]
    if not recorded:
        return key, None
    names = " or ".join(_ATTRIBUTE_NAMES[a] for a in options)
    return key, (
        f"build.keyAttribute is {recorded!r}, but the class and subclass on record allow only {names}, so "
        f"{_ATTRIBUTE_NAMES[key]} is used. If a subclass option allows it, record that in build.subclasses."
    )


def derive(conn: sqlite3.Connection, character: dict[str, Any], held: Any) -> list[dict[str, Any]]:
    """`class`, `ability`, `rank` and `dc` of each class DC, the class's own
    first. `held` is the character's `passive_traits.recorded_entries`.

    A rank in another class's DC is under that class's slug in the
    `proficiencies` of a replayed character. Pathbuilder's own exports have no
    such key, so the recorded feats are read too."""
    abilities = m.default_character_abilities(character)
    proficiencies = character.get("proficiencies") or {}
    level = m.proficiency_level(character)

    def dc(ability: str, rank: int) -> int:
        return 10 + m.total_bonus(abilities.get(ability, 10), rank, level)

    key, rank = character.get("keyability") or "str", proficiencies.get("classDC") or 0
    own = str(character.get("class") or "").lower()
    # "You use Intelligence for your class DC" (Way of the Spellshot).
    for rule in held.rules("FlatModifier"):
        if rule.get("type") == "ability" and rule.get("selector") == own.replace(" ", "-"):
            key = rule["ability"]
    found = [{"class": character.get("class") or "", "ability": key, "rank": rank, "dc": dc(key, rank)}]

    granted: dict[str, int] = {}
    feats = [id_ for id_, entry in held.held.items() if entry["pack"] == "feats"]
    for row in conn.execute(
        f"SELECT key, rank FROM item_proficiency_grants WHERE entry_id IN ({','.join('?' for _ in feats)})", feats
    ):
        granted[row["key"]] = max(granted.get(row["key"], 0), row["rank"] * 2)
    for row in conn.execute(
        "SELECT e.slug, e.name, c.key_ability FROM entries e JOIN class_progression c ON c.class_slug = e.slug "
        "WHERE e.pack = 'classes' ORDER BY e.name"
    ):
        rank = max(proficiencies.get(row["slug"]) or 0, granted.get(row["slug"], 0))
        if not rank or own in (row["slug"], row["name"].lower()):
            continue
        options = json.loads(row["key_ability"] or "[]") or [key]
        # "Fighter Dedication (Strength)", where the record says which.
        prefix = f"{row['slug']}-dedication:"
        picks = {word for atom in held.atoms if atom.startswith(prefix) for word in atom[len(prefix):].split("-")}
        chosen = [a for a in options if picks & {a, _ATTRIBUTE_NAMES[a].lower()}]
        modifiers = {a: m.ability_mod(abilities.get(a, 10)) for a in chosen or options}
        ability = max(modifiers, key=lambda a: (modifiers[a], a == key))
        entry = {"class": row["name"], "ability": ability, "rank": rank, "dc": dc(ability, rank)}
        if len(set(modifiers.values())) > 1:
            names = " or ".join(_ATTRIBUTE_NAMES[a] for a in options)
            entry["note"] = (
                f"The key attribute of a {row['name'].lower()} is {names}, and the rules don't say which one an "
                f"archetype's class DC uses. This is the higher, {_ATTRIBUTE_NAMES[ability]}."
            )
        found.append(entry)
    return found
