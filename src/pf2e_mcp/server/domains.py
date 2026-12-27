"""Cleric domains: which a deity grants, the two focus spells of each, and of
which domains a feat or feature lets a character take one (#146).

A feat that gives a domain spell names the domains to choose from: those of
the character's deity ("Select one domain [...] from your deity's list"), of
their mystery, or a list of its own ("must select fire, trickery, or tyranny
as your domain"). That is read from its text, since no rule element has it.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable

INITIAL, ADVANCED = "initial", "advanced"


@dataclass(frozen=True)
class DomainSpell:
    domain: str
    kind: str
    #: "apocryphal", "legacy", or None for the domain's own spell.
    variant: str | None


def spells(conn: sqlite3.Connection) -> dict[str, DomainSpell]:
    """Every domain spell by its id. Empty for a database that was ingested
    before they were linked to their domains."""
    try:
        rows = conn.execute("SELECT spell_id, domain, kind, variant FROM domain_spells").fetchall()
    except sqlite3.OperationalError:
        return {}
    return {row[0]: DomainSpell(*row[1:]) for row in rows}


def of_deity(conn: sqlite3.Connection, deity_id: str) -> dict[str, list[str]] | None:
    """`{"primary": [...], "alternate": [...]}`, in alphabetical order. None for
    a philosophy, which grants no domains, or a database without the lists."""
    try:
        rows = conn.execute(
            "SELECT list, domain FROM deity_domains WHERE deity_id = ? ORDER BY domain", (deity_id,)
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    return {key: [d for list_, d in rows if list_ == key] for key in ("primary", "alternate")} if rows else None


def describe_deity(conn: sqlite3.Connection, entry: Any) -> dict[str, Any] | None:
    """A deity's domains with their spells, for `rules_get_entry`."""
    lists = of_deity(conn, entry["id"])
    if lists is None:
        return None
    named: dict[str, dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT d.domain, d.kind, d.variant, e.name FROM domain_spells d JOIN entries e ON e.id = d.spell_id "
        "WHERE d.variant IS NOT 'legacy' ORDER BY d.kind DESC, d.variant"
    ):
        domain = named.setdefault(row[0], {"domain": row[0]})
        if row[2]:
            domain[row[2]] = {f"{row[1]}_spell": row[3]}
        else:
            domain[f"{row[1]}_spell"] = row[3]
    return {
        "domains": [named.get(d, {"domain": d}) for d in lists["primary"]],
        "alternate_domains": [named.get(d, {"domain": d}) for d in lists["alternate"]],
    }


def describe_spell(conn: sqlite3.Connection, entry: Any) -> dict[str, Any] | None:
    """Which domain a domain spell is from, for `rules_get_entry`."""
    found = spells(conn).get(entry["id"])
    if not found:
        return None
    return {"domain": found.domain, "domain_spell": found.kind, **({"variant": found.variant} if found.variant else {})}


# ------------------------------------------------- what a feat lets one choose


@dataclass(frozen=True)
class Offer:
    """That an entry gives domain spells: of which kinds, and from which
    domains. `domains` is None where any will do or the data doesn't say."""

    kinds: frozenset[str]
    domains: frozenset[str] | None
    #: Whether they are the deity's, which Splinter Faith changes.
    of_deity: bool = False
    #: For an advanced spell: only "one of your domains for which you have an
    #: initial domain spell".
    of_those_chosen: bool = False


@dataclass(frozen=True)
class Context:
    """What of the character decides which domains an offer is of. None where
    the record or the database doesn't say."""

    primary: frozenset[str] | None = None
    alternate: frozenset[str] | None = None
    mystery: frozenset[str] | None = None


_KIND_TEXT = {
    # "an initial domain spell", "gaining its domain spell", "you cast that
    # domain's domain spell", "one basic or advanced domain spell".
    INITIAL: re.compile(r"\b(?:initial|basic|its|domain's) (?:or advanced )?domain spells?\b", re.IGNORECASE),
    ADVANCED: re.compile(r"\badvanced domain spells?\b", re.IGNORECASE),
}
_BY_NAME = re.compile(
    # "You gain the Domain Initiate feat for the domain of fire", "gaining the
    # benefits of the Expanded Domain Initiate feat", "You also lay claim to one
    # of the following domains", "Add the water domain to those you can select".
    r"\bgain(?:ing)? (?:the benefits of )?the (?:cleric's )?(?:Expanded )?Domain Initiate feat\b"
    r"|\blay claim to\b|\badd the \w+ domain to those\b",
    re.IGNORECASE,
)
#: Sentences that say what can be chosen, as opposed to those on what a domain
#: spell does once it is had.
_CHOOSING = re.compile(
    r"\b(?:select|choose|claim|add the \w+ domain|for the domain of|spell of the \w+ domain)\b", re.IGNORECASE
)
# A list has them in lower case, which "Blessing of the Sun Gods" isn't. "Each
# time" and "a second time" aren't the time domain.
_WORD = re.compile(r"\b[a-z]+\b")
_OTHER_TIME = re.compile(r"\b(?:each|first|second)\s+time\b(?! domain)", re.IGNORECASE)


def _named(text: str, known: Iterable[str]) -> set[str]:
    return set(_WORD.findall(_OTHER_TIME.sub(" ", text))) & set(known)


def of_mystery(text: str, known: Iterable[str]) -> frozenset[str] | None:
    """The "Related Domains" of an oracle's mystery."""
    listed = re.search(r"\bRelated Domains\b(.*?)(?:\bMystery Skill\b|$)", text)
    return frozenset(_named(listed[1], known)) or None if listed else None


def offer(sentences: list[str], known: Iterable[str], context: Context) -> Offer | None:
    """What an entry with this text offers, or None if it gives no domain spell
    of the player's choice. One that it names outright, as in "You gain the
    Zenith Star domain spell", is not one."""
    about = [s for s in sentences if re.search(r"\bdomains?\b", s, re.IGNORECASE)]
    text = " ".join(about)
    kinds = {kind for kind, pattern in _KIND_TEXT.items() if pattern.search(text)}
    if _BY_NAME.search(text):
        kinds.add(INITIAL)
    if not kinds:
        return None
    if ADVANCED in kinds and re.search(r"\bfor which you (?:don't already )?have an initial domain spell\b", text):
        # Greater Sun Blessing, Domain Fluency: the initial one is had already.
        kinds.discard(INITIAL)
    choosing = [s for s in about if _CHOOSING.search(s)]
    named = {d for s in choosing for d in _named(s, known)}
    lowered = text.lower()
    if re.search(r"\bany domain\b|\bthat deity's domains\b|\bgm can choose to add domains\b", lowered):
        return Offer(frozenset(kinds), None)
    if named:
        return Offer(frozenset(kinds), frozenset(named))
    if kinds == {ADVANCED}:
        return Offer(frozenset(kinds), None, of_those_chosen=True)
    if "your mystery" in lowered:
        return Offer(frozenset(kinds), context.mystery)
    if re.search(r"\bdeity's\b", lowered):
        lists = []
        if re.search(r"\bdeity's (?:domains|list)\b|\bdeity's domain\b", lowered):
            lists.append(context.primary)
        if "alternate domains" in lowered:
            lists.append(context.alternate)
        if lists:
            return Offer(
                frozenset(kinds), None if None in lists else frozenset().union(*lists), of_deity=True
            )
    return Offer(frozenset(kinds), None)
