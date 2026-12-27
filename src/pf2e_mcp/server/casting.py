"""Which attribute and proficiency rank each of a character's spells uses.

A spell attack and spell DC belong to the *source* of a spell, not to the
character: a magus keys Strength or Dexterity and casts with Intelligence, and
their ancestry's innate cantrips use Charisma. "You need to use the attribute
modifier determined by the source of the focus spell" says the same of focus
spells (Player Core pg. 298, AoN Rules.aspx?ID=2231). So nothing here reads
`keyability` while a source says otherwise (#10).

The first half reads a character in Pathbuilder's shape, for the calculator
and the sheet. The second half works out what a native document left unsaid
from the text of the class features and feats, for replay.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Iterable

from . import pf2e_math as m
from .passive_traits import _plain_text

TRADITIONS = ("arcane", "divine", "occult", "primal")

#: No class or archetype casts with a physical attribute, so a Strength,
#: Dexterity or Constitution `keyability` is never a guess at one.
_MENTAL = ("int", "wis", "cha")


def tradition_rank(character: dict[str, Any], tradition: str) -> int:
    """Pathbuilder stores casting proficiency under the bare tradition for some
    classes ("divine") and as "castingDivine" for others, so read both."""
    prof = character.get("proficiencies") or {}
    return max(prof.get(f"casting{tradition.capitalize()}") or 0, prof.get(tradition) or 0)


def mental_key(character: dict[str, Any]) -> str | None:
    key = str(character.get("keyability") or "").lower()
    return key if key in _MENTAL else None


def is_innate(caster: dict[str, Any]) -> bool:
    return bool(caster.get("innate")) or str(caster.get("spellcastingType") or "").lower() == "innate"


def caster_statistic(character: dict[str, Any], caster: dict[str, Any]) -> tuple[str, str | None, int]:
    """(tradition, attribute, proficiency) for one `spellCasters` entry. The
    attribute is None when neither the entry nor a rule says what it is.

    Innate spells use Charisma unless noted otherwise, and are trained, or
    expert from 12th level (Player Core pg. 298, AoN Rules.aspx?ID=2232)."""
    tradition = str(caster.get("magicTradition") or "").lower()
    ability = str(caster.get("ability") or "").lower()
    rank = caster.get("proficiency") or tradition_rank(character, tradition)
    if is_innate(caster):
        rank = max(rank, 4 if (character.get("level") or 1) >= 12 else 2)
        return tradition, ability or "cha", rank
    return tradition, ability or mental_key(character), rank


def focus_groups(character: dict[str, Any]) -> list[dict[str, Any]]:
    """The character's focus spells, one group per tradition and attribute.

    Pathbuilder nests them by tradition and then attribute
    (`focus.divine.cha.focusSpells`), confirmed against a real export. A
    hand-written file may leave the attribute level out; its spells then use
    the statistic of a slot-casting entry of the same tradition."""
    groups: list[dict[str, Any]] = []
    focus = character.get("focus")
    for tradition, by_ability in (focus.items() if isinstance(focus, dict) else ()):
        if not isinstance(by_ability, dict):
            continue
        tradition = str(tradition).lower()
        shallow = "focusSpells" in by_ability or "focusCantrips" in by_ability
        for ability, entry in [(None, by_ability)] if shallow else by_ability.items():
            if not isinstance(entry, dict):
                continue
            cantrips = [str(n) for n in entry.get("focusCantrips") or []]
            spells = [str(n) for n in entry.get("focusSpells") or []]
            if not cantrips and not spells:
                continue
            rank = entry.get("proficiency")
            recorded = bool(ability)
            if not ability:
                same = [
                    caster_statistic(character, c)
                    for c in character.get("spellCasters") or []
                    if isinstance(c, dict)
                    and not is_innate(c)
                    and str(c.get("magicTradition") or "").lower() == tradition
                ]
                ability = same[0][1] if same else mental_key(character)
                if rank is None and same:
                    rank = same[0][2]
            if rank is None:
                # Whatever gives a focus spell also gives at least trained
                # proficiency with it (Player Core pg. 298, Rules.aspx?ID=2230).
                rank = max(tradition_rank(character, tradition), 2)
            groups.append(
                {
                    "tradition": tradition,
                    "ability": str(ability).lower() if ability else None,
                    "ability_recorded": recorded,
                    "proficiency": rank,
                    "cantrips": cantrips,
                    "spells": spells,
                }
            )
    return groups


def statistics(character: dict[str, Any]) -> list[dict[str, Any]]:
    """Spell attack and DC of every casting source, in the character's own
    order with focus spells last. An untrained source is left out."""
    sources = []
    for caster in character.get("spellCasters") or []:
        if isinstance(caster, dict):
            kind = "innate" if is_innate(caster) else str(caster.get("spellcastingType") or "").lower()
            sources.append((caster.get("name") or "Spellcasting", kind, *caster_statistic(character, caster)))
    for group in focus_groups(character):
        sources.append(("Focus Spells", "focus", group["tradition"], group["ability"], group["proficiency"]))
    return [
        {
            "name": name,
            "type": kind,
            "tradition": tradition,
            **_attack_and_dc(character, ability, rank),
        }
        for name, kind, tradition, ability, rank in sources
        if rank > 0
    ]


def _attack_and_dc(character: dict[str, Any], ability: str | None, rank: int) -> dict[str, Any]:
    if ability is None:
        return {"ability": None, "dc": None, "attack": None}
    score = m.default_character_abilities(character).get(ability, 10)
    attack = m.total_bonus(score, rank, m.proficiency_level(character))
    return {"ability": ability, "dc": 10 + attack, "attack": attack}


def by_tradition(character: dict[str, Any], sources: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """One attack and DC per tradition the character is trained in: that of
    the first source with spell slots, else focus spells, else innate ones."""
    order = {"focus": 1, "innate": 2}
    best: dict[str, dict[str, Any]] = {}
    for source in sorted(sources, key=lambda s: order.get(s["type"], 0)):
        if source["tradition"] in TRADITIONS:
            best.setdefault(source["tradition"], {k: source[k] for k in ("ability", "dc", "attack")})
    for tradition in TRADITIONS:
        rank = tradition_rank(character, tradition)
        if rank > 0 and tradition not in best:
            best[tradition] = _attack_and_dc(character, mental_key(character), rank)
    return {t: best[t] for t in TRADITIONS if t in best}


# ------------------------------------------- what the rules text says

#: Class features stating a class's casting attribute, where the slug isn't
#: "<class>-spellcasting". The three without spell slots state it for their
#: focus spells.
_CASTING_FEATURES = {
    "animist": "animist-apparition-spellcasting",
    "champion": "devotion-spells",
    "monk": "ki-spells",
    "ranger": "warden-spells",
}

_ATTRIBUTE = r"(strength|dexterity|constitution|intelligence|wisdom|charisma)"
_STATED_RE = re.compile(
    rf"spellcasting (?:attribute|ability)(?: score)?(?: for [^.]*?)? is {_ATTRIBUTE}"
    rf"|us(?:e|ing) (?:your )?{_ATTRIBUTE} (?:modifier|as (?:your|the) (?:key )?spellcasting)"
    rf"|{_ATTRIBUTE} is (?:your|the) (?:key )?spellcasting",
    re.IGNORECASE,
)
_TRADITION_RE = re.compile(rf"\b({'|'.join(TRADITIONS)})\b", re.IGNORECASE)

#: (tradition, attribute), either None if the text leaves it open.
Statement = tuple[str | None, str | None]


def _description(raw_json: str) -> str:
    return ((json.loads(raw_json).get("system") or {}).get("description") or {}).get("value") or ""


def _stated(html: str) -> Statement:
    text = re.sub(r"<[^>]+>", " ", html)
    abilities = {next(g for g in found if g).lower() for found in _STATED_RE.findall(text)}
    traditions = {t.lower() for t in _TRADITION_RE.findall(text)}
    return (
        traditions.pop() if len(traditions) == 1 else None,
        m.ABILITY_KEYS[abilities.pop()] if len(abilities) == 1 else None,
    )


def class_statement(conn: sqlite3.Connection, class_slug: str | None, key: str | None = None) -> Statement:
    """What a class's own feature says it casts with; (None, None) for a class
    with no magic. Psychic's names no attribute, only "your key attribute",
    which the subconscious mind decides, so that one is the character's `key`."""
    slug = _CASTING_FEATURES.get(class_slug or "", f"{class_slug}-spellcasting")
    row = conn.execute(
        "SELECT raw_json FROM entries WHERE slug = ? AND pack = 'class-features'", (slug,)
    ).fetchone()
    if not row:
        return None, None
    html = _description(row["raw_json"])
    tradition, ability = _stated(html)
    if not ability and "key attribute" in html and key in _MENTAL:
        ability = key
    return tradition, ability


def feat_statements(conn: sqlite3.Connection, entry_ids: Iterable[str]) -> list[tuple[str, Statement]]:
    """(description, statement) for each entry whose text names an attribute."""
    found = []
    for entry_id in entry_ids:
        row = conn.execute("SELECT raw_json FROM entries WHERE id = ?", (entry_id,)).fetchone()
        html = _description(row["raw_json"]) if row else ""
        if (statement := _stated(html))[1]:
            found.append((html, statement))
    return found


_RANK_PATH = "system.proficiencies.spellcasting.rank"
_IF_YOU_HAVE_SPELLS = re.compile(r"\bIf you have (\w+) spells\b")


def conditional_ranks(held: Any) -> list[tuple[dict[str, Any], int]]:
    """(entry, Foundry rank) for each held entry with a rule element that raises
    the spellcasting rank and applies to this character.

    Monk Expertise and Graceful Legend apply "if you have qi spells", Ranger
    Expertise and Masterful Hunter "if you have warden spells" (AoN
    Classes.aspx?ID=60 and 36). Their predicates ask for one feat that gives
    such a spell, and miss Heal Companion and most of what a vindicator has, so
    the text of what is held is searched for the others.
    """
    found = []
    for entry in held.held.values():
        for rule in entry["system"].get("rules") or []:
            if rule.get("path") != _RANK_PATH or rule.get("mode") != "upgrade":
                continue
            if isinstance(rule.get("value"), int) and (
                held.holds(rule.get("predicate")) is True or _has_the_spells_asked_for(held, entry)
            ):
                found.append((entry, rule["value"]))
    return found


def _has_the_spells_asked_for(held: Any, entry: dict[str, Any]) -> bool:
    kind = _IF_YOU_HAVE_SPELLS.search(entry["description"] or "")
    return bool(kind) and any(
        re.search(rf"\bYou gain [^.]*\b{kind[1]} spell\b", _plain_text(e["description"]))
        for e in held.held.values() if f"{kind[1]} spell" in (e["description"] or "")
    )


def focus_statement(
    conn: sqlite3.Connection,
    spell: dict[str, Any],
    class_slug: str | None,
    key: str | None,
    feat_slugs: set[str],
    statements: list[tuple[str, Statement]],
    giver_classes: Iterable[str] = (),
) -> Statement:
    """What a focus spell the document only lists by slug is cast with.

    A feat that both grants it and names an attribute settles it (Blessed One
    Dedication: lay on hands, Charisma). Otherwise it is the class whose trait
    the spell has, if the character took that class's dedication, and
    otherwise the character's own class: a champion's domain spells have the
    cleric trait but are devotion spells. `giver_classes` are the class traits
    of what gives it, which say more than the spell's: a wizard with Champion
    Dedication and Deity's Domain has a devotion spell too."""
    for html, statement in statements:
        if f".Item.{spell['id']}]" in html:
            return statement
    source = focus_source_class(spell, class_slug, feat_slugs, giver_classes)
    if source != class_slug and (statement := class_statement(conn, source))[1]:
        return statement
    return class_statement(conn, class_slug, key)


def focus_source_class(
    spell: dict[str, Any], class_slug: str | None, feat_slugs: set[str], giver_classes: Iterable[str] = ()
) -> str | None:
    """The class a focus spell is from: one whose dedication the character
    took, if the spell or what gives it has its trait, else their own."""
    traits = [*giver_classes, *json.loads(spell["traits"] or "[]")]
    if class_slug in giver_classes:
        return class_slug
    return next((t for t in traits if t != class_slug and f"{t}-dedication" in feat_slugs), class_slug)


_ONE = f"({'|'.join(TRADITIONS)})"
_DECIDE = re.compile(rf"\bdecide whether\b[^.]*?\b{_ONE} spells or {_ONE} spells\b", re.IGNORECASE)


def tradition_choice(conn: sqlite3.Connection, class_slug: str | None) -> tuple[str, ...]:
    """The traditions a class lets the player choose from for its focus spells.
    Monk: "decide whether your ki spells are divine spells or occult spells"."""
    row = conn.execute(
        "SELECT raw_json FROM entries WHERE slug = ? AND pack = 'class-features'", (_CASTING_FEATURES.get(class_slug or ""),)
    ).fetchone()
    found = _DECIDE.search(re.sub(r"<[^>]+>", " ", _description(row["raw_json"]))) if row else None
    return tuple(t.lower() for t in found.groups()) if found else ()
