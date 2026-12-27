"""Which spells and items a character has access to because something they have
grants them.

An uncommon option needs access, and choosing one option can give access to
another (https://2e.aonprd.com/PFS.aspx). Focus spells are the common case:
nearly all are uncommon, and they are learned "only through special class
features or feats, rather than choosing them from a spell list" (AoN
Rules.aspx?ID=276), so for whoever has the feature the rarity restricts nothing.

The grants are read from the text of the character's recorded class features,
feats and so on, which link each spell they give. Foundry has GrantItem rules
for some items, but none for a spell. Where the text offers a choice instead of
naming a spell (a deity's domains, a tier of warden spells), `FocusGiver` works
out what the choice is among.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Iterable, Iterator

from . import casting, domains, elemental_list, hit_points, passive_traits
from .pf2e_math import strip_trailing_parenthetical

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
    r"\b(?:you|your|you're|when|whenever|if|only|is|are|has|this|can|casts?|effects?|benefits?|affected|trigger|requirements?)\b", re.IGNORECASE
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

_DEITY_SPELLS = re.compile(
    r"\bdeity also adds spells to your spell list\b|\bprepare your deity's spells\b", re.IGNORECASE
)
_DEITY_WEAPON = re.compile(r"\bweapon is uncommon, you (?:also )?(?:get|gain) access to\b", re.IGNORECASE)
_ITEM_ACCESS = re.compile(r"\byou (?:also )?gain access to\b.*", re.IGNORECASE)
_WEAPONS_OF_TRAIT = re.compile(r"\buncommon (?:weapons with the ([\w-]+) trait|([\w-]+) weapons)", re.IGNORECASE)


#: Features and feats that let a caster prepare or know spells of another list
#: without naming them all, by the text of each: "You can have one spell in your
#: spell repertoire not on the divine spell list", "Choose one cantrip from a
#: magical tradition other than your own". With one of these, a spell off the list
#: can't be called wrong. What Elemental Magic opens is in `elemental_list`.
OPENS_OTHER_LISTS = frozenset({
    "absorb-spell", "adapted-cantrip", "adaptive-adept", "ancestral-mage", "basic-red-mantis-magic",
    "blessed-blood-sorcerer", "cascade-bearers-spellcasting", "divine-access",
    "dragon-arcana", "fey-eidolon", "greater-crossblooded-evolution",
    "halcyon-speaker-dedication", "impossible-polymath", "magaambyan-attendant-dedication",
    "midnight-illusionist-dedication", "mysterious-repertoire", "school-of-thassilonian-rune-magic", "spelldrinker",
    "stolen-spell", "wonder-worker",
})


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
        self.weapon_slugs: set[str] = set()
        self.weapon_traits: set[str] = set()
        self._item_text: list[str] = []
        for entry in entries:
            html = entry["description"]
            learned, cast_only = spells_given(html)
            self.ids |= learned
            self.cast_only |= cast_only
            text = " ".join(_sentences(html))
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
        repertoire, which being able to cast it innately gives no access to. A
        focus spell can be given in more ways, which `FocusGiver` knows."""
        if row["id"] in self.ids:
            return True
        traits = set(json.loads(row["traits"] or "[]"))
        if row["pack"] == "spells":
            return not slotted and row["id"] in self.cast_only
        if row["pack"] != "equipment":
            return False
        if row["type"] == "weapon" and (row["slug"] in self.weapon_slugs or traits & self.weapon_traits):
            return True
        name = re.compile(rf"\b{re.escape(row['name'].lower())}s?\b")
        return any(name.search(text) for text in self._item_text)


class _FocusRules:
    """What decides which focus spells a choice is among: the domains and, for
    a character, their deity's and mystery's. `recorded` are the names of
    the focus spells the character has, in lower case."""

    def __init__(
        self, conn: sqlite3.Connection, held: Iterable[dict[str, Any]] = (), deity_id: str | None = None,
        recorded: Iterable[str] = (),
    ):
        self.domain_spells = domains.spells(conn)
        self.known = {d.domain for d in self.domain_spells.values()}
        rows = conn.execute(
            "SELECT id, name, level, traits FROM entries WHERE pack = 'spells' AND (traits LIKE '%\"focus\"%' "
            "OR json_extract(raw_json, '$.system.traits.traditions') = '[]' "
            "AND json_extract(raw_json, '$.system.ritual') IS NULL)"
        )
        #: The focus spells, and the cantrips that go with them (compositions,
        #: hexes, psi cantrips), which are on no tradition's list either.
        self.spells = {row["id"]: {**dict(row), "traits": set(json.loads(row["traits"]))} for row in rows}
        lists = domains.of_deity(conn, deity_id) if deity_id else None
        primary, alternate = (frozenset(lists[k]) for k in ("primary", "alternate")) if lists else (None, None)
        mystery = None
        #: Splinter Faith: four domains "from among your deity's domains, your
        #: deity's alternate domains, and up to one domain that isn't on either
        #: list", which take the place of the deity's; those not chosen are
        #: alternate ones. So every domain is on one of the lists, except that
        #: only one can be from elsewhere.
        self.one_more = False
        for entry in held:
            if "oracle-mystery" in (entry["other_tags"] or ""):
                mystery = domains.of_mystery(" ".join(_sentences(entry["description"])), self.known)
            if entry["slug"] == "splinter-faith" and lists:
                primary = alternate = primary | alternate
                self.one_more = True
        self.context = domains.Context(primary, alternate, mystery)
        self._recorded = {
            d.domain for i, d in self.domain_spells.items() if self.spells[i]["name"].lower() in set(recorded)
        } - ((primary or frozenset()) | (alternate or frozenset()))
        #: The domains an initial spell can be of, once `settle` was told all
        #: that is held. None for any, or where that can't be told.
        self.initial: frozenset[str] | None = None

    def settle(self, givers: list["FocusGiver"]) -> None:
        offers = [g.offer for g in givers if g.offer and domains.INITIAL in g.offer.kinds]
        elsewhere = frozenset().union(*(o.domains or () for o in offers))
        if self.one_more and len(self._recorded - elsewhere) > 1:
            self.one_more = False
        open_ended = any(o.domains is None or (o.of_deity and self.one_more) for o in offers)
        self.initial = None if open_ended or not offers else elsewhere

    def allows(self, offer: domains.Offer, spell: domains.DomainSpell) -> bool:
        if spell.kind not in offer.kinds:
            return False
        among = self.initial if offer.of_those_chosen else offer.domains
        return among is None or spell.domain in among or (offer.of_deity and self.one_more)


class FocusGiver:
    """The focus spells one rules entry gives, or lets a character choose."""

    def __init__(self, entry: dict[str, Any], rules: _FocusRules):
        self.name = entry["name"]
        self._rules = rules
        sentences = list(_sentences(entry["description"]))
        text = " ".join(sentences)
        self.ids = {i for ids in spells_given(entry["description"]) for i in ids if i in rules.spells}
        self._names = {name.lower() for name in _UNLINKED.findall(text)}
        self._kinds = {_KIND_TRAIT[kind.lower()] for kind in _ANY_OF_KIND.findall(text)}
        self.offer = domains.offer(sentences, rules.known, rules.context) if rules.known else None
        if not rules.known and _DOMAIN_SPELL.search(text):
            self._kinds.add("cleric")  # a database that doesn't say which domain each is of
        #: (trait, rank) of the tiers it lets one choose from: "Inner Upheaval,
        #: Qi Rush, or another 1st-rank monk qi spell you have access to", and
        #: likewise Initiate Warden. The later warden feats list their tier, to
        #: which Howl of the Wild added spells that no feat's text mentions;
        #: each rank is one feat's.
        self._tiers = {
            (trait, rank) for trait in ("monk", "ranger")
            for listed in [[rules.spells[i]["level"] for i in self.ids if trait in rules.spells[i]["traits"]]]
            for rank in set(listed) if len(listed) > 1
        }

    def covers(self, spell_id: str) -> bool:
        spell = self._rules.spells.get(spell_id)
        if spell is None:
            return False
        if spell_id in self.ids or spell["name"].lower() in self._names or spell["traits"] & self._kinds:
            return True
        if self.offer and (domain := self._rules.domain_spells.get(spell_id)):
            return self._rules.allows(self.offer, domain)
        return self.in_tier(spell_id)

    def in_tier(self, spell_id: str) -> bool:
        spell = self._rules.spells[spell_id]
        return any((trait, spell["level"]) in self._tiers for trait in spell["traits"])


#: Entries that give a character something, apart from what they carry.
_GIVING_PACKS = ("class-features", "feats", "heritages", "ancestry-features", "backgrounds")


_T = f"({'|'.join(casting.TRADITIONS)})"
#: "Your devotion spells from the blessed one archetype are divine spells",
#: "You cast that domain's domain spell as a divine focus spell", "special
#: arcane crystal ward spells", "Your key spellcasting attribute for beastmaster
#: archetype spells is Charisma, and they are primal spells".
_FOCUS_TRADITION = re.compile(
    rf"\b(?:focus|domain|devotion|warden|qi|ki) spells?\b[^.;]*?\b(?:are|as an?) {_T}\b"
    rf"|\bspecial {_T} [\w ]*spells\b|\bare {_T} spells, as are any [\w ]*focus spells\b"
    rf"|\barchetype spells is \w+, and they are {_T}\b",
    re.IGNORECASE,
)
#: "Focus spells granted by the reanimator archetype are from the same tradition
#: as those used to meet the archetype's prerequisite."
_SAME_TRADITION = re.compile(
    r"\b(?:focus|domain) spells\b[^.]*\bsame tradition\b|\bshare the tradition\b[^.]*\bfocus spells\b", re.IGNORECASE
)
#: Vindicator: "You learn warden spells as divine spells instead of primal spells".
_INSTEAD = re.compile(rf"\byou learn \w+ spells as {_T} spells instead of {_T} spells", re.IGNORECASE)

#: `FocusTraditions.of` for a spell of the tradition of the character's slots.
SAME = "same"


class FocusTraditions:
    """The tradition of a character's focus spells as far as the text of what
    gives them states it. Focus spells are otherwise "the same tradition of
    spell as the class that gave you the focus spell" (the class feature Focus
    Spells), which is for `casting.focus_statement` to tell."""

    def __init__(self, conn: sqlite3.Connection, held: Iterable[dict[str, Any]], deity_id: str | None = None):
        self._conn, self._held = conn, list(held)
        rules = _FocusRules(conn, self._held, deity_id)
        self._givers = [(e, FocusGiver(e, rules)) for e in self._held]
        rules.settle([giver for _, giver in self._givers])
        #: {"primal": "divine"} for a vindicator.
        self.instead = {
            old.lower(): new.lower()
            for e in self._held for new, old in _INSTEAD.findall(" ".join(_sentences(e["description"])))
        }

    def _entries_giving(self, spell_id: str) -> list[dict[str, Any]]:
        return [entry for entry, giver in self._givers if giver.covers(spell_id)]

    def classes(self, spell_id: str) -> list[str]:
        """The class traits of what gives the spell, "champion" for Deity's Domain."""
        return [
            trait for e in self._entries_giving(spell_id)
            for trait in (e["system"].get("traits") or {}).get("value") or []
        ]

    def of(self, spell_id: str) -> str | None:
        for entry in self._entries_giving(spell_id):
            if stated := self._stated(entry):
                return stated
            archetypes = "SELECT archetype FROM archetype_feats WHERE feat_id = ? OR dedication_id = ?"
            related = {
                row[0] for row in self._conn.execute(
                    f"SELECT feat_id FROM archetype_feats WHERE archetype IN ({archetypes}) UNION "
                    f"SELECT dedication_id FROM archetype_feats WHERE archetype IN ({archetypes})", (entry["id"],) * 4,
                )
            }
            for other in self._held:
                if other["id"] in related and (stated := self._stated(other)):
                    return stated
        return None

    @staticmethod
    def _stated(entry: dict[str, Any]) -> str | None:
        for sentence in _sentences(entry["description"]):
            sentence = _MARK.sub("it", sentence)
            if "decide whether" in sentence:
                continue  # Ki Spells leaves it to the player
            if found := _FOCUS_TRADITION.search(sentence):
                return next(t for t in found.groups() if t).lower()
            if _SAME_TRADITION.search(sentence):
                return SAME
        return None


def _all_givers(conn: sqlite3.Connection, row: dict[str, Any], rules: _FocusRules) -> list[str]:
    """Names of the entries whose text gives a focus spell to whoever has them."""
    marks = ",".join("?" for _ in _GIVING_PACKS)
    mentions = conn.execute(
        f"SELECT name, slug, description, other_tags FROM entries WHERE pack IN ({marks}, 'equipment') "
        "AND (instr(description, ?) OR (instr(description, 'spell') AND instr(lower(description), ?)) "
        "OR instr(description, 'spell of your choice')) "
        "ORDER BY is_remaster IS 0, pack = 'equipment', pack, level, name",
        (*_GIVING_PACKS, f".Item.{row['id']}]", row["name"].lower()),
    )
    givers = [FocusGiver(dict(e), rules) for e in mentions]
    named = [g.name for g in givers if g.covers(row["id"]) and not g.in_tier(row["id"])]
    if named or not {"monk", "ranger"} & rules.spells[row["id"]]["traits"]:
        return list(dict.fromkeys(named))
    tiers = conn.execute(
        "SELECT name, slug, description, other_tags FROM entries WHERE pack = 'feats' "
        "AND (traits LIKE '%\"ranger\"%' OR traits LIKE '%\"monk\"%') ORDER BY is_remaster IS 0, level, name"
    )
    return [g.name for g in (FocusGiver(dict(e), rules) for e in tiers) if g.covers(row["id"])]


class CharacterGrants:
    """What a character's recorded options grant. Uses `conn` until discarded."""

    def __init__(self, conn: sqlite3.Connection, character: dict[str, Any]):
        self._conn, self._character = conn, character
        self._held = passive_traits.recorded_entries(conn, character)
        self._deity = conn.execute(
            "SELECT id, name, raw_json FROM entries WHERE pack = 'deities' AND name = ? COLLATE NOCASE",
            (character.get("deity") or "",),
        ).fetchone()
        self._grants = Grants(
            self._held.held.values(), json.loads(self._deity["raw_json"]).get("system") if self._deity else None
        )
        self._grants.ids |= self._held.granted_ids
        self._open: list[tuple[dict[str, Any], Grants]] | None = None
        self._rules: _FocusRules | None = None

    def is_focus(self, row: Any) -> bool:
        """Whether an entry is a focus spell, or a cantrip of the same kind."""
        if row["pack"] != "spells":
            return False
        self._read_focus()
        return row["id"] in self._rules.spells

    def covers(self, row: dict[str, Any], *, slotted: bool = False) -> bool:
        if self.is_focus(row):
            return bool(self.given_by(row))
        return self._grants.covers(row, slotted=slotted)

    def opens_other_lists(self) -> bool:
        """Whether something recorded is in `OPENS_OTHER_LISTS`."""
        return any(e["slug"] in OPENS_OTHER_LISTS for e in self._held.held.values())

    def elemental_list(self) -> elemental_list.ElementalList | None:
        """The list that an elementalist has instead of the tradition's."""
        return elemental_list.of(self._conn, self._character, self._held)

    def _open_choices(self) -> list[tuple[dict[str, Any], Grants]]:
        if self._open is None:
            self._open = [(e, Grants([e])) for e in self._held.open_choices()]
        return self._open

    def possible_source(self, row: dict[str, Any], *, slotted: bool = False) -> str | None:
        """An option that would grant `row`, of a subclass choice (a bloodline,
        a lesson) the record doesn't settle."""
        if self.is_focus(row):
            return next(
                (e["name"] for e, _ in self._open_choices() if FocusGiver(e, self._rules).covers(row["id"])), None
            )
        return next((e["name"] for e, grants in self._open_choices() if grants.covers(row, slotted=slotted)), None)

    # ------------------------------------------------------- focus spells

    def _read_focus(self) -> None:
        if self._rules is not None:
            return
        recorded = {
            name.strip().lower() for group in casting.focus_groups(self._character)
            for name in group["cantrips"] + group["spells"]
        }
        held = [e for e in self._held.held.values() if not self._only_through_another(e)]
        if self._doctrine_gives_domain() and not any(e["slug"] == "domain-initiate" for e in held):
            held += self._held._load("+pack = 'feats' AND slug = ?", ("domain-initiate",), indexed=True)
        self._rules = _FocusRules(self._conn, held, self._deity["id"] if self._deity else None, recorded)
        self._givers = [FocusGiver(e, self._rules) for e in held]
        self._rules.settle(self._givers)
        carried = {
            str(name).lower()
            for key in ("equipment", "weapons", "armor") for item in self._character.get(key) or [] if item
            if (name := item.get("name") if isinstance(item, dict) else item[0])
        }
        self._givers += [
            giver for e in self._conn.execute(
                "SELECT name, slug, description, other_tags FROM entries WHERE pack = 'equipment' "
                f"AND name COLLATE NOCASE IN ({','.join('?' for _ in carried)}) "
                "AND instr(description, 'spells-srd')", tuple(carried),
            ) if (giver := FocusGiver(dict(e), self._rules)).ids
        ]

    def _doctrine_gives_domain(self) -> bool:
        """Whether the cloistered cleric's doctrine is on record. Its feature
        "First Doctrine (Cloistered Cleric)" has a rule element for Domain
        Initiate, but an export may name just the doctrine, which has it in its
        text only."""
        return any(e["slug"] == "cloistered-cleric" for e in self._held.held.values())

    def _only_through_another(self, entry: dict[str, Any]) -> bool:
        """Whether a feat is held only because another gives it and says for
        which domains: "You gain the Domain Initiate feat [...]. You must select
        fire, trickery, or tyranny" (Unholy Pact)."""
        giver = self._held.held.get(self._held.granted_by.get(entry["id"]) or "")
        if entry["slug"] != "domain-initiate" or not giver or not re.search(
            r"\bdomains? of\b|\bdomain\b[^.]*\b(?:select|choose|following)\b|\b(?:select|choose)\b[^.]*\bdomain\b",
            " ".join(_sentences(giver["description"])),
        ):
            return False
        return not any(
            f and str(f[0]).lower() == entry["name"].lower()
            and not (len(f) > 2 and str(f[2] or "").lower() == "awarded feat")
            for f in self._character.get("feats") or []
        )

    def given_by(self, row: dict[str, Any]) -> list[str]:
        """Names of the recorded options that give a focus spell, or let the
        character choose it."""
        self._read_focus()
        found = [giver.name for giver in self._givers if giver.covers(row["id"])]
        if not found and row["id"] in self._grants.ids:
            found = ["a granted entry"]
        return found

    def focus_spells(self) -> list[tuple[str, list[str]]]:
        """(id, names of what gives it) of every focus spell the character has
        or could have chosen with what is recorded."""
        self._read_focus()
        found = []
        for spell_id in self._rules.spells:
            givers = [g for g in self._givers if g.covers(spell_id)]
            if givers and all(g.in_tier(spell_id) and spell_id not in g.ids for g in givers):
                # Another of the tier, unless a feat of its own gives it.
                row = {"id": spell_id, **self._rules.spells[spell_id]}
                if not {g.name for g in givers} & set(_all_givers(self._conn, row, self._rules)):
                    continue
            if givers:
                found.append((spell_id, [g.name for g in givers]))
        return found

    def excess_domain_spells(self, rows: Iterable[dict[str, Any]]) -> list[str]:
        """A sentence for each kind of domain spell, initial and advanced, of
        which the character has more than what is recorded lets them choose:
        "You gain an initial domain spell for that domain" is one spell each time
        the feat is taken. Nothing where the record leaves open what else gives
        one."""
        self._read_focus()
        spells = {row["id"]: row["name"] for row in rows if row["id"] in self._rules.domain_spells}
        if len(spells) < 2:
            return []
        if hit_points.unnamed_feats(
            self._held, self._character, "description LIKE '%domain%'", lambda e: FocusGiver(e, self._rules).offer
        ) or any(
            FocusGiver(e, self._rules).offer or "Domain Initiate" in e["description"]
            for e, _ in self._open_choices()
        ):
            return []
        found = []
        for kind in (domains.INITIAL, domains.ADVANCED):
            givers = [g for g in self._givers if g.offer and kind in g.offer.kinds]
            if any(len(g.offer.kinds) > 1 for g in givers):
                continue  # Domain Embodiment: two "initial or advanced", chosen anew each day
            picks = [g for g in givers for _ in range(self._times_held(g.name))]
            chosen = [
                i for i in spells if self._rules.domain_spells[i].kind == kind and self.given_by({"id": i})
                # One that something gives outright takes no choice.
                and not any(g.covers(i) and (i in g.ids or not g.offer) for g in self._givers)
                and i not in self._grants.ids
            ]
            taken: dict[int, str] = {}

            def place(spell: str, tried: set[int]) -> bool:
                for n, giver in enumerate(picks):
                    if n not in tried and giver.covers(spell):
                        tried.add(n)
                        if n not in taken or place(taken[n], tried):
                            taken[n] = spell
                            return True
                return False

            over: set[int] = set()
            left = []
            for spell in chosen:
                if not place(spell, tried := set()):
                    left.append(spell)
                    over |= tried
            if left:
                among = [spells[i] for i in chosen if i in left or i in {taken[n] for n in over}]
                sources = ", ".join(dict.fromkeys(picks[n].name for n in sorted(over)))
                found.append(
                    f"{' and '.join(among)} are {len(among)} {kind} domain spells, but what is recorded lets the "
                    f"character choose only {len(over)} of them ({sources}). Each takes a feat of its own, or the same "
                    f"one again where it can be taken more than once."
                )
        return found

    def _times_held(self, name: str) -> int:
        """How often a feat is taken or given by something that leaves the choice
        of domain to it. One that is given may have a row, an "Awarded Feat"."""
        rows = [
            f for f in self._character.get("feats") or []
            if f and name.lower() in (str(f[0]).lower(), (strip_trailing_parenthetical(str(f[0])) or "").lower())
        ]
        awarded = sum(len(f) > 2 and str(f[2] or "").lower() == "awarded feat" for f in rows)
        ids = {i for i, e in self._held.held.items() if e["name"] == name}
        giving = [
            bool(FocusGiver(e, self._rules).offer) for e in self._held.held.values()
            if any(str(uuid).rpartition(".")[2] in ids for uuid in self._held._granted(e))
        ]
        # Liberty's Promise gives Domain Initiate for domains of its own, and
        # counts by itself.
        given = max(giving.count(False), awarded - giving.count(True))
        if name == "Domain Initiate" and self._doctrine_gives_domain():
            given = max(given, 1)
        return max(len(rows) - awarded + given, 1)

    def missing_focus_source(self, row: dict[str, Any]) -> str | None:
        """What gives a focus spell that nothing recorded does, as a sentence.
        None if something does or may, or no text says where it comes from."""
        if self.covers(row) or self.possible_source(row):
            return None
        rules = self._rules
        if domain := rules.domain_spells.get(row["id"]):
            article = {None: "the", "apocryphal": "an apocryphal", "legacy": "a legacy"}[domain.variant]
            what = f"It is {article} {domain.kind} spell of the {domain.domain} domain"
            offers = [g for g in self._givers if g.offer]
            if not offers:
                feat = "Domain Initiate" if domain.kind == domains.INITIAL else "Advanced Domain"
                return f"{what}, which takes a feat such as {feat}."
            if not any(domain.kind in g.offer.kinds for g in offers):
                return f"{what}, and {offers[0].name} gives only an {'initial' if domain.kind == 'advanced' else 'advanced'} one."
            return f"{what}, which {self._why_not(domain.domain, [g for g in offers if domain.kind in g.offer.kinds])}"
        if not rules.known and "cleric" in rules.spells[row["id"]]["traits"]:
            return "It is a domain's spell, which takes a feat such as Domain Initiate or Deity's Domain."
        givers = _all_givers(self._conn, row, rules)
        if not givers:
            return None
        more = f", or {len(givers) - 3} others" if len(givers) > 3 else ""
        return f"It comes from {', '.join(givers[:3])}{more}."

    def _why_not(self, domain: str, givers: list[FocusGiver]) -> str:
        names = ", ".join(dict.fromkeys(g.name for g in givers))
        lists = domains.of_deity(self._conn, self._deity["id"]) if self._deity else None
        if lists and any(g.offer.of_deity or g.offer.of_those_chosen for g in givers):
            own = self._deity["name"]
            if domain in lists["alternate"]:
                return (
                    f"is an alternate domain of {own}, and {names} doesn't offer those. Expanded Domain Initiate does."
                )
            splinter = any(e["slug"] == "splinter-faith" for e in self._held.held.values())
            return (
                f"{names} doesn't offer: {own} grants {', '.join(lists['primary'])}"
                + (f" (alternate: {', '.join(lists['alternate'])})" if lists["alternate"] else "")
                + (", and Splinter Faith adds only one domain from elsewhere" if splinter else "") + "."
            )
        among = sorted(frozenset().union(*(g.offer.domains or () for g in givers)))
        return f"{names} doesn't offer" + (f", only {', '.join(among)}." if among else ".")
