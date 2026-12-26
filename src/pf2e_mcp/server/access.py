"""Which spells and items a character has access to because something they have
grants them.

An uncommon option needs access, and choosing one option can give access to
another (https://2e.aonprd.com/PFS.aspx). Focus spells are the common case:
nearly all are uncommon, and they are learned "only through special class
features or feats, rather than choosing them from a spell list" (AoN
Rules.aspx?ID=276), so for whoever has the feature the rarity restricts nothing.

The grants are read from the text of the character's recorded class features,
feats and so on, which link each spell they give. Foundry has GrantItem rules
for some items, but none for a spell.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Iterable, Iterator

from . import passive_traits

_SPELL_LINK = re.compile(r"@UUID\[Compendium\.pf2e\.spells-srd\.Item\.(\w+)\](?:\{[^}]*\})?")
_OTHER_LINK = re.compile(r"@UUID\[[^\]]*\]\{([^}]*)\}")
_MARK = re.compile(r"⟦(\w+)⟧")

# "You learn the X composition cantrip", "your familiar learns X", "Choose
# either X or Y".
_LEARNS = re.compile(
    r"(?<!if )\b(?:you(?: also| then| immediately)? (?:learn|gain)|(?:familiar|eidolon) (?:learns|gains)"
    r"|choose (?:either|one|two)|you choose one)\b",
    re.IGNORECASE,
)
_CASTS = re.compile(r"\byou can (?:now |also |instead )?cast\b", re.IGNORECASE)
_ADDS = re.compile(r"\badd\b", re.IGNORECASE)
_ADDED_TO = re.compile(r"\bto your (?:\w+ )?(?:spell list|repertoire|spellbook|dirge)\b", re.IGNORECASE)
# Between the verb and the spell, these make it a mention: "you gain the
# effects of X", "you lose the trait until you complete an X ritual".
_NOT_GIVEN = re.compile(
    r"\b(?:effects?|bonus|until|when|whenever|against|while|lose|as|cast|shapes?)\b", re.IGNORECASE
)
# "Order Spell X", "initial: X; advanced: Y", "4th: X, Y": a list has no clause.
_CLAUSE = re.compile(
    r"\b(?:you|your|you're|when|whenever|if|only|is|are|has|this|can|casts?|effects?|affected|trigger|requirements?)\b", re.IGNORECASE
)

# A few feats name their spell without linking it.
_UNLINKED = re.compile(r"\byou (?:gain|learn) the ([^.,;⟦]{3,40}?) (?:focus|order) spell\b", re.IGNORECASE)

# A choice among all spells of a kind is only described, never listed. The
# kind is told by the class trait its spells have.
_DOMAIN_SPELL = re.compile(r"\b(?:initial|advanced|its|domain's) domain spell\b", re.IGNORECASE)
_ANY_OF_KIND = re.compile(
    r"\b(?:gain|learn|select|choose)\b[^.]*?\b(conflux|devotion|order|revelation) spell\b"
    r"[^.]*?\b(?:of your choice|from that order|other than your own)",
    re.IGNORECASE,
)
_KIND_TRAIT = {"conflux": "magus", "devotion": "champion", "order": "druid", "revelation": "oracle"}

_DEITY_SPELLS = re.compile(r"\bdeity also adds spells to your spell list\b", re.IGNORECASE)
_DEITY_WEAPON = re.compile(r"\bweapon is uncommon, you (?:also )?(?:get|gain) access to\b", re.IGNORECASE)
_ITEM_ACCESS = re.compile(r"\byou (?:also )?gain access to\b.*", re.IGNORECASE)
_WEAPONS_OF_TRAIT = re.compile(r"\buncommon (?:weapons with the ([\w-]+) trait|([\w-]+) weapons)", re.IGNORECASE)


def _sentences(html: str | None) -> Iterator[str]:
    """The sentences and list lines of a description, spell links as ⟦id⟧."""
    text = _OTHER_LINK.sub(r"\1", _SPELL_LINK.sub(r"⟦\1⟧", html or ""))
    for block in re.split(r"</(?:p|li|td|h\d)>|<(?:br|hr)\s*/?>", text):
        block = " ".join(re.sub(r"<[^>]+>", " ", block).split())
        yield from re.split(r"(?<=[.!?])\s+", block)


def spells_given(html: str | None) -> tuple[set[str], set[str]]:
    """Ids of the spells a description gives its owner: (to learn, only to
    cast as an innate or once-a-day spell). One merely mentioned ("when you
    cast X", "the effects of X") is in neither."""
    learned: set[str] = set()
    cast_only: set[str] = set()
    for sentence in _sentences(html):
        links = list(_MARK.finditer(sentence))
        if not links:
            continue
        if not _CLAUSE.search(_MARK.sub("", sentence)):
            learned.update(link[1] for link in links)
            continue
        for link in links:
            before = sentence[: link.start()]
            found = [
                (verb.end(), target)
                for pattern, target in ((_LEARNS, learned), (_CASTS, cast_only), (_ADDS, learned))
                for verb in pattern.finditer(before)
                if pattern is not _ADDS or _ADDED_TO.search(sentence, link.end())
            ]
            if not found:
                continue
            end, target = max(found, key=lambda f: f[0])
            if not _NOT_GIVEN.search(before[end:]):
                (cast_only if "innate" in sentence.lower() else target).add(link[1])
    return learned, cast_only


class Grants:
    """What the given rules entries grant."""

    def __init__(self, entries: Iterable[dict[str, Any]], deity: dict[str, Any] | None = None):
        self.ids: set[str] = set()
        self.cast_only: set[str] = set()
        self.spell_names: set[str] = set()
        self.kinds: set[str] = set()
        self.weapon_slugs: set[str] = set()
        self.weapon_traits: set[str] = set()
        self._item_text: list[str] = []
        for entry in entries:
            html = entry["description"]
            learned, cast_only = spells_given(html)
            self.ids |= learned
            self.cast_only |= cast_only
            text = " ".join(_sentences(html))
            self.spell_names |= {name.lower() for name in _UNLINKED.findall(text)}
            if _DOMAIN_SPELL.search(text):
                self.kinds.add("cleric")
            self.kinds |= {_KIND_TRAIT[kind.lower()] for kind in _ANY_OF_KIND.findall(text)}
            if deity and _DEITY_SPELLS.search(text):
                self.ids |= {str(uuid).rpartition(".")[2] for uuid in (deity.get("spells") or {}).values()}
            if deity and _DEITY_WEAPON.search(text):
                self.weapon_slugs |= set(deity.get("weapons") or [])
            for sentence in _sentences(html):
                if access := _ITEM_ACCESS.search(sentence):
                    self._item_text.append(access[0].lower())
                    self.weapon_traits |= {
                        (a or b).lower() for a, b in _WEAPONS_OF_TRAIT.findall(access[0])
                    }

    def covers(self, row: dict[str, Any], *, slotted: bool = False) -> bool:
        """Whether `row` (an entry's id, name, slug, pack, type and traits) is
        among them. `slotted` is for a spell recorded as prepared or in a
        repertoire, which being able to cast it innately gives no access to."""
        if row["id"] in self.ids:
            return True
        traits = set(json.loads(row["traits"] or "[]"))
        if row["pack"] == "spells":
            if "focus" in traits:
                return bool(
                    row["id"] in self.cast_only
                    or row["name"].lower() in self.spell_names
                    or traits & self.kinds
                )
            return not slotted and row["id"] in self.cast_only
        if row["pack"] != "equipment":
            return False
        if row["type"] == "weapon" and (row["slug"] in self.weapon_slugs or traits & self.weapon_traits):
            return True
        name = re.compile(rf"\b{re.escape(row['name'].lower())}s?\b")
        return any(name.search(text) for text in self._item_text)


class CharacterGrants:
    """What a character's recorded options grant. Uses `conn` until discarded."""

    def __init__(self, conn: sqlite3.Connection, character: dict[str, Any]):
        self._held = passive_traits.recorded_entries(conn, character)
        deity = conn.execute(
            "SELECT raw_json FROM entries WHERE pack = 'deities' AND name = ? COLLATE NOCASE",
            (character.get("deity") or "",),
        ).fetchone()
        self._grants = Grants(
            self._held.held.values(), json.loads(deity["raw_json"]).get("system") if deity else None
        )
        self._grants.ids |= self._held.granted_ids
        self._open: list[tuple[str, Grants]] | None = None

    def covers(self, row: dict[str, Any], *, slotted: bool = False) -> bool:
        return self._grants.covers(row, slotted=slotted)

    def possible_source(self, row: dict[str, Any], *, slotted: bool = False) -> str | None:
        """An option that would grant `row`, of a subclass choice (a bloodline,
        a lesson) the record doesn't settle."""
        if self._open is None:
            self._open = [(e["name"], Grants([e])) for e in self._held.open_choices()]
        return next((name for name, grants in self._open if grants.covers(row, slotted=slotted)), None)
