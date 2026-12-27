"""What a character passively has -- class features, senses, Speeds, size,
creature traits, unarmed attacks, a familiar or an animal companion -- as far
as the rules data can tell from the choices on record.

Feat prerequisites ask for these ("low-light vision", "you have a swim Speed",
"an animal companion") without naming the ancestry, heritage or feat that
grants them, so they are read from what the character's recorded entries grant.

A fact is only reported as held when a recorded entry grants it outright. A
grant that depends on a rage, a form or an unrecorded choice counts as neither
held nor missing.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Iterable

from ..subclass_choices import category_phrases, choice_group, option_key
from . import class_archetypes
from . import entry_choices
from .pf2e_math import VISION_RANK, strip_trailing_parenthetical

# entries.pack -> the prefix Foundry's predicates use for an entry of it.
_ATOM_PREFIX = {
    "ancestries": "ancestry", "heritages": "heritage", "backgrounds": "background",
    "classes": "class", "feats": "feat", "class-features": "feature", "ancestry-features": "feature",
}
_PACKS = tuple(_ATOM_PREFIX)
_SIZES = {"sm": "small", "med": "medium", "lg": "large"}

# "You gain a familiar", "You gain a tiny crocodile as a familiar", "You gain
# the service of a young animal companion". Read from the text because the
# structured rules leave most of these grants out: Foundry has no element for
# an animal companion, and only some familiar feats grant its Pet item. "If you
# gain a wolf as an animal companion" and "an ability that grants you an
# animal companion" grant nothing.
_WORDS = r"(?:(?!your\b|and\b)[\w',-]+ ){0,12}?"
_COMPANION_TEXT = {
    kind: re.compile(
        rf"(?<!if )(?<!that )\b(?:you gain|grants you) (?:the services? of )?an? {_WORDS}{kind}\b", re.IGNORECASE
    )
    for kind in ("familiar", "animal companion")
}
# Grants worded some other way, each checked against its entry's own text.
# None: an undead companion "functions as an animal companion" apart from the
# listed differences (Book of the Dead pg. 37, AoN Rules.aspx?ID=1690), which
# leaves open whether it satisfies a prerequisite for one.
_COMPANION_OTHER_WORDING: dict[str, tuple[str, bool | None]] = {
    "familiar (witch)": ("familiar", True),
    "mask familiar": ("familiar", True),
    "spirit familiar (animist)": ("familiar", True),
    "apocalypse rider dedication": ("animal companion", True),
    "unicorn rider dedication": ("animal companion", True),
    "undead master dedication": ("animal companion", None),
}

# "You gain the Reactive Strike reaction.", "You learn the Courageous Anthem
# composition cantrip". Only as a sentence of its own: "if you have two
# companions, you gain the Call Companion action" grants nothing yet.
_GRANT_TEXT = re.compile(
    r"(?:^|[.!] )You (?:gain|learn) the ([^.,;()]{3,40}?) (?:(?:free )?action|reaction|activity|class feature|"
    r"(?:general |skill )?feat|(?:devotion |composition )(?:spell|cantrip))\b"
)
# "Your cause [...] grants you a special reaction called your champion's
# reaction" (the Cause class feature): each cause's own reaction has its own name.
_GRANT_OTHER_WORDING = {"cause": "champion's reaction"}

# Subclass choices stated only in the text, once per option they give: "You
# gain an eidolon", "You gain one ikon", "You gain the blessing of the devoted
# class feature, choosing from the listed blessings", "choose two apparitions
# [...] to attune to", "you choose three apparitions" where it was two before.
_CHOICE_OTHER_WORDING = {
    "summoner dedication": ("summoner-eidolon",),
    "animist dedication": ("animist-apparition",),
    "exemplar dedication": ("exemplar-ikon",),
    "devout blessing": ("blessing-of-the-devoted",),
    "apparition attunement": ("animist-apparition", "animist-apparition"),
    "third apparition": ("animist-apparition",),
    "fourth apparition": ("animist-apparition",),
}
# A GrantItem of whatever was picked in one of the entry's own ChoiceSets.
_CHOSEN_GRANT = re.compile(r"\{item\|flags\.system\.rulesSelections\.(\w+)\}")
_FEAT_UUID = "Compendium.pf2e.feats-srd."
# The ancestry a heritage of the player's choice has to belong to.
_HERITAGE_OF = re.compile(r"\bitem:ancestry:([\w-]+)")
#: The heritage tied to an ancestry of the player's choice (Player Core pg. 82).
MIXED_HERITAGE = "custom-mixed-heritage"
# Where a heritage puts the ancestries it lets the character take feats of.
_COUNTS_AS = "system.details.ancestry.countsAs"
# Gives only the blood magic effect of the second bloodline it has you choose.
_NOT_A_SUBCLASS = {"crossblooded evolution"}
# How a record tells several picks of one choice apart, best first: "Primary
# Apparition: ...", "Second Implement: ...". An unmarked pick counts as 1.
_PICK_ROLES = {"primary": 0, "first": 0, "attuned": 2, "second": 2, "third": 3, "fourth": 4, "bench": 5}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.replace("'", "").lower()).strip("-")


def name_variants(name: str) -> list[tuple[str, bool]]:
    """Candidate spellings to try for one recorded name, most-faithful first.

    Each candidate is paired with whether it's the *player-appended-qualifier*
    strip specifically -- e.g. "Assurance (Medicine)" -> "Assurance", where the
    parenthetical is this project's own annotation of which skill/tradition/
    etc. a repeatable feat was taken for, not a second spelling of the feat
    itself. A match on that candidate isn't a data disagreement worth flagging
    to the caller; every other candidate here is.

    Character exports and the rules data disagree in a handful of systematic
    ways, and every one of these was observed in real files in this repo:
    a qualifier the player appended ("Wooden Shield (emblazoned)"), Pathbuilder's
    inverted catalogue ordering ("Clothing (Explorer's)" for "Explorer's
    Clothing"), Tools where the rules say Toolkit ("Thieves' Tools"), and a
    pluralised class feature ("Debilitating Strikes" for "Debilitating
    Strike"). Anything still unmatched after this is reported to the caller
    rather than guessed at.
    """
    name = name.strip()
    out: list[tuple[str, bool]] = [(name, False)]
    seen = {name}

    def push(candidate: str, is_qualifier_strip: bool = False) -> None:
        candidate = re.sub(r"\s+", " ", candidate).strip()
        if candidate and candidate not in seen:
            seen.add(candidate)
            out.append((candidate, is_qualifier_strip))

    bare = re.sub(r"\s*\([^)]*\)\s*$", "", name).strip()
    push(bare, is_qualifier_strip=True)

    inverted = re.match(r"^(.*?)\s*\(([^)]*)\)\s*$", name)
    if inverted:
        push(f"{inverted.group(2)} {inverted.group(1)}")

    for base, _ in list(out):
        if re.search(r"\bTools\b", base):
            push(re.sub(r"\bTools\b", "Toolkit", base))
        elif re.search(r"\bKit\b", base):
            push(re.sub(r"\bKit\b", "Toolkit", base))
        elif re.search(r"\bToolkit\b", base):
            push(re.sub(r"\bToolkit\b", "Tools", base))
            push(re.sub(r"\bToolkit\b", "Kit", base))

    for base, _ in list(out):
        if base.endswith("s") and not base.endswith("ss"):
            push(base[:-1])

    return out


def _plain_text(html: str | None) -> str:
    text = re.sub(r"@UUID\[[^\]]*\]\{([^}]*)\}", r"\1", html or "")
    return " ".join(re.sub(r"<[^>]+>", " ", text).split())


def _names_a_skill(row: Any) -> bool:
    """Whether a row of `feats` is a trained or increased skill. "Undead Lore"
    is then the Lore, not the necromancer's feature of that name."""
    return len(row) > 2 and str(row[2] or "").strip().lower() in ("skill increase", "skill training")


def _role(text: str) -> int | None:
    return _PICK_ROLES.get(text.split()[0].lower()) if ":" in text else None


def _position(option: dict[str, Any], tag: str, text: str, *, prose: bool) -> int | None:
    """Where recorded `text` names the option: 0 when it is its name, with or
    without a label, and otherwise only looked for in `prose`."""
    name = option["name"]
    if name.lower() == text.rpartition(": ")[2].lower() or option_key(name, tag) == option_key(text, tag):
        return 0
    match = re.search(rf"\b{re.escape(name)}\b", text) if prose else None
    return match.start() if match else None


def _recorded_choices(character: dict[str, Any]) -> list[tuple[str, str | None, int]]:
    """(text, the feat whose choice it is, the level of that feat) for
    everything in the record that could name a choice's option."""
    recorded: list[tuple[str, str | None, int]] = [
        (str(s).strip(), None, 1) for s in character.get("specials") or [] if s
    ]
    for name, *more in (f for f in character.get("feats") or [] if f and f[0]):
        base = strip_trailing_parenthetical(name) or name
        level = int(more[2]) if len(more) > 2 and str(more[2]).isdigit() else 1
        for text in (name[len(base):].strip(" ()"), str(more[0] or "") if more else ""):
            recorded.append((text, base.strip().lower(), level))
    return recorded


def heritages_offered(entry: dict[str, Any]) -> set[str]:
    """The ancestries that a feat has the player choose another heritage of:
    "Choose one goblin heritage that you do not already have; you gain that
    heritage and its benefits" (Chosen of Lamashtu)."""
    return {
        ancestry for conditions in _chosen_grants(entry, "heritage")
        for ancestry in _HERITAGE_OF.findall(json.dumps(conditions))
    }


def heritage_choices(conn: sqlite3.Connection, feat_slug: str) -> set[str]:
    """The slugs of the heritages that a feat gives a choice of, if any."""
    row = conn.execute("SELECT raw_json FROM entries WHERE slug = ? AND pack = 'feats'", (feat_slug,)).fetchone()
    ancestries = heritages_offered(json.loads(row["raw_json"])) if row else set()
    return {
        r["slug"] for r in conn.execute("SELECT slug, raw_json FROM entries WHERE pack = 'heritages'")
        if _ancestry_slug(json.loads(r["raw_json"])) in ancestries
    } if ancestries else set()


def _chosen_grants(entry: dict[str, Any], item_type: str) -> list[list[Any]]:
    """The ChoiceSet filter of each item of the player's choice an entry gives."""
    rules = entry["system"].get("rules") or []
    flags = {
        match[1] for r in rules
        if r.get("key") == "GrantItem" and (match := _CHOSEN_GRANT.fullmatch(str(r.get("uuid"))))
    }
    return [
        r["choices"].get("filter") or [] for r in rules
        if r.get("key") == "ChoiceSet" and r.get("flag") in flags and isinstance(r.get("choices"), dict)
        and r["choices"].get("itemType", "feat") == item_type
    ]


def _ancestry_slug(heritage: dict[str, Any]) -> str | None:
    return (heritage["system"].get("ancestry") or {}).get("slug")


class _Entries:
    """The rules entries a character's record names, plus everything those
    grant automatically."""

    def __init__(self, conn: sqlite3.Connection, character: dict[str, Any], leave_out: frozenset[str] = frozenset()):
        self.conn = conn
        #: Ids of entries that don't count, whatever names or grants them.
        self.leave_out = leave_out
        self.level = character.get("level") or 1
        #: The options taken in a background's or heritage's own choices, by its
        #: slug. Only a character document has them (`entry_choices`).
        self.made: dict[str, list[str]] = (
            character.get("choices_made") or (character.get("_derivation") or {}).get("choices_made") or {}
        )
        #: Ids of the subclass options that only a feat had the character
        #: choose. None of them gives its feat: "you don't gain the starting
        #: feat" (Bard Dedication), and with Order Explorer or Multifarious Muse
        #: "you gain a 1st-level feat" of the player's choice.
        self.options_from_feats: frozenset[str] = frozenset()
        #: The class archetype on record, by its feature or its dedication.
        self.archetype = class_archetypes.recorded(conn, character)
        self._read(character)
        # Which those are takes the whole record to tell.
        if found := self._chosen_in_feats(character):
            self.options_from_feats = found
            self._read(character)

    def _read(self, character: dict[str, Any]) -> None:
        self.held: dict[str, dict[str, Any]] = {}
        self.atoms: set[str] = set()
        self.granted_ids: set[str] = set()
        # The held entry that grants each of those, where one does.
        self.granted_by: dict[str, str] = {}
        # What the class archetype takes away from the class, and moves.
        self.suppressed, self.moved = (
            class_archetypes.replaced(self.conn, self.archetype) if self.archetype else (set(), {})
        )
        # (entry id, rank) of each rank that an entry doesn't give because of it.
        self.denied: set[tuple[str, str]] = set()
        # Prefixes of the predicates that ask what was chosen in a held entry.
        self.choice_options: set[str] = set()
        # Those of them that ask about a choice whose option is known.
        self.settled_options: set[str] = set()
        # (entry, level, ChoiceSet filter) of each feat of the player's choice
        # that a held entry gives and the record doesn't name.
        self.unnamed_feats: list[tuple[dict[str, Any], int, list[Any]]] = []
        # (entry, ancestries) of each heritage of the player's choice likewise.
        self.unnamed_heritages: list[tuple[dict[str, Any], set[str]]] = []
        self._found_choices: tuple[int, dict[str, Any]] | None = None
        self._classes = {str(character.get(k) or "").lower() for k in ("class", "dualClass")} - {""}
        names = [
            *((character.get(key), (pack,)) for key, pack in (
                ("ancestry", "ancestries"), ("heritage", "heritages"), ("background", "backgrounds"),
                ("class", "classes"), ("dualClass", "classes"),
            )),
            *((f[0], _PACKS[4:]) for f in character.get("feats") or [] if f and not _names_a_skill(f)),
            *((s, _PACKS[4:]) for s in character.get("specials") or []),
        ]
        names = [(str(name).strip(), packs) for name, packs in names if name]
        spellings = {
            n for name, _ in names
            for n in (name, strip_trailing_parenthetical(name), name.rpartition(": ")[2]) if n
        }
        by_name: dict[str, list[dict[str, Any]]] = {}
        if spellings:
            marks = ",".join("?" for _ in spellings)
            for e in self._load(f"name COLLATE NOCASE IN ({marks})", spellings, indexed=True):
                by_name.setdefault(e["name"].lower(), []).append(e)
        found = [(name, self._named(name, packs, by_name)) for name, packs in names]
        tied = self._tie_heritage(character, [e for _, entries in found for e in entries], by_name)
        # A list of features may still name what the class archetype takes away.
        # It doesn't then mean the feat of that name, such as Shield Block.
        features = sum(bool(s) for s in character.get("specials") or [])
        named = [
            e for i, (_, entries) in enumerate(found) for e in entries
            if e["id"] not in self.suppressed
            and (i < len(found) - features or self.suppressed.isdisjoint(e["id"] for e in entries))
        ]
        if self.archetype:
            named += [
                e for e in self._load("slug = ?", (self.archetype.slug,), indexed=True) if e["pack"] == "class-features"
            ]
        self.expand(named)
        # Recorded names that stand for no entry: prose, or an option's short form.
        self.unread = {name for name, entries in found if not entries and name != tied}
        self._settle_choices(character)
        self._settle_chosen_feats(character)

    def _load(self, where: str, params: Iterable[Any], *, indexed: bool = False) -> list[dict[str, Any]]:
        """The entries that fit a condition. `indexed` says that it asks for
        ids, slugs or names, which have an index each. SQLite would otherwise
        take the one on packs, and read all 8,000 entries of these; the +
        keeps it from that. They then come in the order of the packs' index, too."""
        order = " ORDER BY pack, category, level, rowid" if indexed else ""
        rows = self.conn.execute(
            "SELECT id, pack, name, slug, description, other_tags, raw_json FROM entries "
            f"WHERE {'+' if indexed else ''}pack IN ({','.join('?' for _ in _PACKS)}) AND {where}{order}",
            (*_PACKS, *params),
        )
        return [
            {**dict(r), "system": json.loads(r["raw_json"]).get("system") or {}} for r in rows
        ]

    def _named(
        self, name: str, packs: tuple[str, ...], by_name: dict[str, list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        """The entries one recorded name stands for."""
        def exact(text: str | None) -> list[dict[str, Any]]:
            return [e for e in by_name.get((text or "").lower(), []) if e["pack"] in packs]

        # Replay labels several picks of one kind: "Primary Order: Leaf Order".
        if found := exact(name) or exact(name.rpartition(": ")[2]):
            return found
        base = strip_trailing_parenthetical(name)
        if found := exact(base):
            # "Iruxi Armaments (Fangs)": the parenthetical is the choice made.
            choice = _slug(name[len(base or ""):])
            self.atoms |= {f"{e['slug'] or _slug(e['name'])}:{choice}" for e in found}
            return found
        # Pathbuilder can drop the qualifier: "Spirit Familiar" is stored here
        # as "Spirit Familiar (Animist)" and "(Witch)". The class decides
        # between them where it can.
        qualified = self._load(  # that start with "<name> (": a ")" is the character after "("
            "name COLLATE NOCASE >= ? || ' (' AND name COLLATE NOCASE < ? || ' )'", (name, name), indexed=True
        )
        found = [e for e in qualified if e["pack"] in packs]
        of_class = [e for e in found if any(e["name"].lower().endswith(f"({c})") for c in self._classes)]
        return of_class or found

    def _tie_heritage(
        self, character: dict[str, Any], entries: list[dict[str, Any]], by_name: dict[str, list[dict[str, Any]]]
    ) -> str | None:
        """Gives a custom mixed heritage what its ancestry makes of it, as rule
        elements like the aiuvarin's, and returns that ancestry's name as
        recorded. Pathbuilder lists it in `specials`, and so does replay."""
        heritage = next((e for e in entries if e["slug"] == MIXED_HERITAGE), None)
        own = str(character.get("ancestry") or "").strip().lower()
        ancestries = {
            e["id"]: (str(name).strip(), e) for name in character.get("specials") or []
            for e in by_name.get(str(name).strip().lower(), [])
            if e["pack"] == "ancestries" and e["name"].lower() != own
        }
        if heritage is None:
            return None
        heritage["system"]["rules"] = []
        if len(ancestries) != 1:
            return None
        [(name, ancestry)] = ancestries.values()
        system = ancestry["system"]
        heritage["system"]["rules"] = [
            {"key": "ActorTraits", "add": (system.get("traits") or {}).get("value") or []},
            {"key": "ActiveEffectLike", "mode": "add", "path": _COUNTS_AS, "value": ancestry["slug"]},
            # "You also gain low-light vision if the ancestry tied to the
            # heritage has low-light vision or darkvision."
            *([{"key": "Sense", "selector": "low-light-vision"}] if VISION_RANK.get(system.get("vision")) else []),
        ]
        return name

    def feat_ancestries(self) -> set[str]:
        """The traits of the ancestry feats the character can take: those of
        the ancestry, the heritage and any ancestry the heritage counts as.
        "When you gain an ancestry feat, you can choose from aiuvarin and elf
        feats in addition to those from your ancestry" (Aiuvarin)."""
        return {
            e["slug"] for e in self.held.values() if e["pack"] in ("ancestries", "heritages") and e["slug"]
        } | {str(r.get("value")) for r in self.rules("ActiveEffectLike") if r.get("path") == _COUNTS_AS}

    def expand(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Adds `rows` and all they grant; returns the entries that were new."""
        added = []
        while rows:
            new = [
                e for e in {e["id"]: e for e in rows}.values()
                if e["id"] not in self.held and e["id"] not in self.leave_out
            ]
            for e in new:
                if self.archetype:
                    self.denied |= {(e["id"], key) for key in class_archetypes.amend(self.archetype, e)}
                if e["pack"] in ("backgrounds", "heritages"):
                    resolved = entry_choices.resolve(e, self.made.get(e["slug"], ()))
                    e["system"] = {**e["system"], "rules": resolved.rules}
                    if e["slug"] in entry_choices.FROM_TEXT:
                        e["system"]["items"] = {}  # only one of these, of the player's choice
                    self.atoms |= resolved.atoms
                    self.settled_options |= resolved.prefixes
                self.held[e["id"]] = e
                self.choice_options |= {
                    f"{r['rollOption']}:" for r in e["system"].get("rules") or []
                    if r.get("key") == "ChoiceSet" and r.get("rollOption")
                }
                self.atoms.add(f"{_ATOM_PREFIX[e['pack']]}:{e['slug'] or _slug(e['name'])}")
            added += new
            granted = {
                uuid.rpartition(".")[2]: e["id"]
                for e in new for uuid in self._granted(e) if uuid.startswith("Compendium.")
            }
            ids = sorted(granted.keys() - self.leave_out)
            for id_ in ids:
                self.granted_by.setdefault(id_, granted[id_])
            self.granted_ids.update(ids)
            rows = self._load(f"id IN ({','.join('?' for _ in ids)})", ids, indexed=True) if ids else []
        return added

    def _granted(self, entry: dict[str, Any]) -> Iterable[str]:
        """Compendium ids of what an entry grants: a class's, ancestry's or
        background's own feature list, and its unconditional GrantItem rules."""
        for item in (entry["system"].get("items") or {}).values():
            # A background gives all it has at 1st level, whatever level the
            # data puts on it.
            uuid = str(item.get("uuid") or "")
            id_ = uuid.rpartition(".")[2]
            if id_ in self.suppressed:
                continue  # "You don't gain Shield Block as a class feature" (Warrior of Legend)
            if entry["pack"] == "backgrounds" or self.moved.get(id_, item.get("level") or 0) <= self.level:
                yield uuid
        for rule in self.rules("GrantItem", entry):
            uuid = str(rule.get("uuid") or "")
            if entry["id"] not in self.options_from_feats or not uuid.startswith(_FEAT_UUID):
                yield uuid

    def rules(self, key: str, *entries: dict[str, Any]) -> Iterable[dict[str, Any]]:
        """Rule elements of one kind, from all held entries unless given some,
        whose conditions the record is known to meet."""
        for entry in entries or self.held.values():
            for rule in entry["system"].get("rules") or []:
                if rule.get("key") == key and self.holds(rule.get("predicate")) is True:
                    yield rule

    def holds(self, predicate: Any) -> bool | None:
        """Three-valued evaluation of a rule element's predicate. Rolls,
        toggles, effects and unrecorded choices are all None."""
        if predicate is None:
            return True
        if isinstance(predicate, list):
            results = [self.holds(p) for p in predicate]
            return False if False in results else None if None in results else True
        if isinstance(predicate, dict) and len(predicate) == 1:
            op, value = next(iter(predicate.items()))
            if op == "and":
                return self.holds(value)
            if op == "or":
                results = [self.holds(p) for p in value]
                return True if True in results else None if None in results else False
            if op == "not":
                inner = self.holds(value)
                return None if inner is None else not inner
            if op in ("gte", "lte") and value[0] == "self:level" and isinstance(value[1], int):
                return self.level >= value[1] if op == "gte" else self.level <= value[1]
            return None
        if not isinstance(predicate, str):
            return None
        atom = predicate.removeprefix("self:")
        if atom in self.atoms:
            return True
        prefix, _, rest = atom.partition(":")
        if rest == "from-ancestry":
            return False  # `_vision` records which one the ancestry has
        if atom.startswith(tuple(self.settled_options)):
            return False
        if atom.startswith(tuple(self.choice_options)):
            return None
        # "feat:sea-gremlin:2" asks how a feat was taken, not only whether.
        known = prefix in _ATOM_PREFIX.values() and (
            ":" not in rest or f"{prefix}:{rest.partition(':')[0]}" not in self.atoms
        )
        return False if known else None

    def _choices(self) -> dict[str, tuple[list[str], list[dict[str, Any]]]]:
        """Each subclass-style choice (druidic order, arcane thesis, ...) held
        class features and feats have the player make, by choice-group tag:
        what asks for it, once per time asked, and every option of it."""
        if self._found_choices and self._found_choices[0] == len(self.held):
            return self._found_choices[1]
        asked_by: dict[str, list[str]] = {}
        excluded: dict[str, list[set[str]]] = {}
        for entry in self.held.values():
            name = entry["name"].lower()
            if entry["pack"] not in ("class-features", "feats") or name in _NOT_A_SUBCLASS:
                continue
            offers = [
                rule["choices"].get("filter") or [] for rule in entry["system"].get("rules") or []
                if rule.get("key") == "ChoiceSet" and isinstance(rule.get("choices"), dict)
                and self.holds(rule.get("predicate")) is not False
            ]
            offers += [[f"item:tag:{tag}"] for tag in (*_CHOICE_OTHER_WORDING.get(name, ()), *self._listed_groups(entry))]
            for conditions in offers:
                barred = {
                    str(c["not"]).removeprefix("item:tag:")
                    for c in conditions if isinstance(c, dict) and "not" in c
                }
                for c in conditions:
                    if isinstance(c, str) and c.startswith("item:tag:"):
                        tag = c.removeprefix("item:tag:")
                        asked_by.setdefault(tag, []).append(name)
                        excluded.setdefault(tag, []).append(barred)
        choices = {
            tag: (names, [
                e for e in self._load("other_tags LIKE ?", (f'%"{tag}"%',))
                if any(barred.isdisjoint(_tags(e)) for barred in excluded[tag])
            ])
            for tag, names in asked_by.items()
        }
        self._found_choices = (len(self.held), choices)
        return choices

    def _listed_groups(self, entry: dict[str, Any]) -> set[str]:
        """The choice-group tags of its own that an entry asks an option of by
        listing the options one by one: a weapon innovation's modification.
        The armor innovation asks for its own by tag."""
        found: set[str] = set()
        for rule in entry["system"].get("rules") or []:
            if rule.get("key") != "ChoiceSet" or not isinstance(rule.get("choices"), list):
                continue
            listed = [str(c.get("value")) for c in rule["choices"] if isinstance(c, dict)]
            if listed and ".classfeatures." in listed[0] and self.holds(rule.get("predicate")) is not False:
                first = self._load("id = ?", (listed[0].rpartition(".")[2],), indexed=True)
                found |= {tag for e in first for tag in _tags(e) if tag.startswith(f"{entry['slug']}-")}
        return found

    def offered_options(self) -> list[tuple[str, dict[str, Any]]]:
        """(choice-group tag, option) for every option of those choices."""
        return [(tag, option) for tag, (_, options) in self._choices().items() for option in options]

    def _settle_choices(self, character: dict[str, Any]) -> None:
        """Holds the options recorded under another form of their name, such as
        "Thief Racket" or "Fey", or as the choice made in a feat ("Order
        Explorer (Storm Order)"). One that fits options of two choices ("Animal"
        for a barbarian with a druidic order) settles neither."""
        recorded = _recorded_choices(character)
        settled = {e["name"] for e in self.held.values()}
        chosen: dict[str, dict[str, dict[str, Any]]] = {}
        for tag, (asked_by, options) in self._choices().items():
            by_key = {option_key(e["name"], tag): e for e in options}
            for text, feat, _ in recorded:
                option = by_key.get(option_key(text, tag))
                if option and text not in settled and (feat is None or feat in asked_by):
                    chosen.setdefault(text, {})[option["id"]] = option
        chosen = {text: found for text, found in chosen.items() if len(found) == 1}
        self.expand([e for found in chosen.values() for e in found.values()])
        self.unread -= chosen.keys()

    def _settle_chosen_feats(self, character: dict[str, Any]) -> None:
        """Holds the feat or heritage picked in a feat that gives one of the
        player's choice, where it is recorded as that feat's choice: "General
        Training (Toughness)", "Chosen of Lamashtu (tailed-goblin)". The rest
        are left in `unnamed_feats` and `unnamed_heritages`, except a feat that
        Pathbuilder lists as a row of its own, marked as its child."""
        rows = [[*f, *[None] * (7 - len(f))] for f in character.get("feats") or [] if f and f[0]]
        children: dict[Any, list[str]] = {}
        for row in rows:
            if row[5] == "childChoice":
                children.setdefault(row[6], []).append(str(row[0]))
        taken: dict[str, list[list[Any]]] = {}
        for row in rows:
            row[0] = str(row[0]).strip()
            taken.setdefault((strip_trailing_parenthetical(row[0]) or row[0]).lower(), []).append(row)
        entries = list(self.held.values())
        for entry in entries:
            filters, ancestries = _chosen_grants(entry, "feat"), heritages_offered(entry)
            if not filters and not ancestries and not entry_choices.feats_offered(entry):
                continue
            name = entry["name"].lower()
            for row in taken.get(name) or [[name, None, None, 1, None, None, None]]:
                below = children.get(row[4], []) if row[5] == "parentChoice" else []
                texts = [t for text in (row[0][len(name):], str(row[1] or "")) for t in text.split(",")]
                pack, texts = ("heritages", texts + below) if ancestries else ("feats", texts)
                picks = {_slug(text) for text in texts} - {""}
                marks = ",".join("?" for _ in picks)
                chosen = self._load(
                    f"+pack = '{pack}' AND slug IN ({marks})", sorted(picks), indexed=True
                ) if picks else []
                if ancestries:
                    # "That you do not already have."
                    chosen = [e for e in chosen if _ancestry_slug(e) in ancestries and e["id"] not in self.held]
                if chosen:
                    self.granted_ids.update(e["id"] for e in chosen)
                    if ancestries:
                        self.granted_by.update({e["id"]: entry["id"] for e in chosen})
                    entries += self.expand(chosen)
                elif ancestries:
                    self.unnamed_heritages.append((entry, ancestries))
                elif not below:
                    level = row[3] if isinstance(row[3], int) else 1
                    self.unnamed_feats += [(entry, level, conditions) for conditions in filters]

    def class_options(self, class_name: str, character: dict[str, Any]) -> list[tuple[dict[str, Any], int]]:
        """(option, level it was chosen at) for each option on record of the
        class's own subclass-style choices, the original 1st-level one first.

        Of several picks of one choice, the one marked primary or first leads,
        and one that a feat or a later class feature added follows those that
        came with the class; otherwise they keep the order of the record. Of
        different choices made at one level (arcane school and arcane thesis),
        the one whose class feature sorts first by name leads."""
        return [(e, level) for level, _, _, _, e in self._class_picks(class_name, character)]

    def recorded_options(self, character: dict[str, Any]) -> tuple[dict[str, list[str]], list[str]]:
        """What a character document's `build.subclasses` should say: the slugs
        on record for each choice-group tag, an archetype's included and the
        leading one first, and the tags of the choices that the record names
        no option of."""
        asked = self._choices()
        own = {f"{_slug(name)}-" for name in self._classes}
        owners = {f"{tag.partition('-')[0]}-" for tag in asked} | own
        found: dict[str, list[str]] = {}
        for prefix in sorted(owners, key=lambda p: (p not in own, p)):
            for _, _, tag, _, option in self._class_picks(prefix, character):
                if option["slug"] not in found.setdefault(tag, []):
                    found[tag].append(option["slug"])
        if self.archetype and self.archetype.slug not in found.setdefault(self.archetype.tag, []):
            found[self.archetype.tag].append(self.archetype.slug)
        return found, sorted(asked.keys() - found.keys())

    def _class_picks(
        self, class_name: str, character: dict[str, Any]
    ) -> list[tuple[int, str, str, int, dict[str, Any]]]:
        """`class_options`, as sorted (level, what asks for the choice, its
        tag, place among that choice's picks, option)."""
        prefix = f"{_slug(class_name)}-"
        recorded = _recorded_choices(character)
        level_of = {
            e["name"].lower(): (e["system"].get("level") or {}).get("value") or 1
            for e in self.held.values() if e["pack"] in ("class-features", "feats")
        }
        # A feat is listed twice in `recorded`, once per place its choice can be.
        taken = {(i // 2, feat, max(level, level_of.get(feat, 1)))
                 for i, (_, feat, level) in enumerate(r for r in recorded if r[1])}
        # What asks for each choice and when: [(level, class feature or feat), ...].
        asked = {
            tag: sorted(
                [(level_of[n], n) for n in names if n not in {feat for _, feat, _ in taken}]
                + [(level, feat) for _, feat, level in taken if feat in names]
            )
            for tag, (names, _) in self._choices().items() if tag.startswith(prefix)
        }

        def by_choice(entries: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
            found: dict[str, list[dict[str, Any]]] = {}
            for e in entries:
                tags = [t for t in _tags(e) if t.startswith(prefix)]
                if tags and e["pack"] == "class-features":
                    found.setdefault(choice_group(tags, asked=asked), []).append(e)
            return found

        # Specials the record doesn't resolve, searched as a last resort only:
        # prose can name an option in passing.
        prose = {text for text, feat, _ in recorded if feat is None and text in self.unread}
        picks = by_choice(self.held.values())
        for tag, options in by_choice(self._load("other_tags LIKE ?", (f'%"{prefix}%',))).items():
            have = {e["id"] for e in picks.get(tag, [])}
            for e in options:
                named = [t for t in prose if _position(e, tag, t, prose=True) is not None]
                if e["id"] not in have and (
                    not have and named or any(_role(t) is not None for t in named)
                ):
                    picks.setdefault(tag, []).append(e)

        found = []
        for tag, options in picks.items():
            asks = asked.get(tag, [])
            asking_feats = _NOT_A_SUBCLASS | {name for _, name in asks}
            ranked = []
            for e in options:
                role, added_at, place = 1, 0, (len(recorded), 0)
                for i, (text, feat, level) in enumerate(recorded):
                    at = _position(e, tag, text, prose=text in prose)
                    if at is None or feat and feat not in asking_feats:
                        continue
                    if feat:
                        level = max(level, level_of.get(feat, 1))
                    else:
                        # "Second Implement: Bell" names the feature it came with.
                        level = next((lv for lv, n in asks if n == text.rpartition(": ")[0].lower()), 1)
                        role = role if _role(text) is None else _role(text)
                    added_at = max(added_at, level if level > 1 else 0)
                    place = min(place, (i, at))
                ranked.append((role, added_at, place, e["name"], e))
            ranked.sort(key=lambda r: r[:4])
            for i, (_, added_at, _, _, e) in enumerate(ranked):
                # More picks than the record accounts for: as late as the last one it does.
                level = added_at or (asks[min(i, len(asks) - 1)][0] if asks else 1)
                found.append((level, asks[0][1] if asks else "", tag, i, e))
        return sorted(found, key=lambda f: f[:4])

    def _chosen_in_feats(self, character: dict[str, Any]) -> frozenset[str]:
        """The options chosen at a level where no class feature asks for one,
        of the choices that a feat asks for."""
        askers = {
            e["name"].lower(): (e["pack"], (e["system"].get("level") or {}).get("value") or 1)
            for e in self.held.values() if e["pack"] in ("class-features", "feats")
        }
        asked_at = {
            tag: {askers[name][1] for name in names if askers[name][0] == "class-features"}
            for tag, (names, _) in self._choices().items() if any(askers[name][0] == "feats" for name in names)
        }
        return frozenset(
            option["id"] for owner in {tag.partition("-")[0] for tag in asked_at}
            for level, _, tag, _, option in self._class_picks(owner, character)
            if level not in asked_at.get(tag, {level})
        )

    def subclass_options(self) -> dict[str, dict[str, bool | None]]:
        """{choice-group tag: {lowercased option: True, or None where the
        record leaves the choice open}}. With no class on record every option
        is open."""
        found: dict[str, dict[str, bool | None]] = {}
        made: dict[str, int] = {}
        for entry in self.held.values():
            for tag in _tags(entry):
                found.setdefault(tag, {})[entry["name"].lower()] = True
                made[tag] = made.get(tag, 0) + 1
        for tag, (asked_by, options) in self._choices().items():
            if len(asked_by) > made.get(tag, 0):
                found[tag] = {e["name"].lower(): None for e in options} | found.get(tag, {})
        if not any(e["pack"] == "classes" for e in self.held.values()):
            for entry in self._load("other_tags LIKE ?", ('["%',)):
                for tag in _tags(entry):
                    found.setdefault(tag, {}).setdefault(entry["name"].lower(), None)
        return found

    def choices_without_option(self) -> dict[str, list[str]]:
        """What asks for each choice that no option at all is held of, by its
        choice-group tag."""
        made = {t for e in self.held.values() for t in _tags(e)}
        return {tag: asked_by for tag, (asked_by, _) in self._choices().items() if tag not in made}

    def open_choices(self) -> list[dict[str, Any]]:
        """The options of every subclass choice the record doesn't settle."""
        made = [t for e in self.held.values() for t in _tags(e)]
        return [
            e for tag, (asked_by, options) in self._choices().items()
            if len(asked_by) > made.count(tag) for e in options
        ]


def _tags(entry: dict[str, Any]) -> list[str]:
    return json.loads(entry["other_tags"] or "[]")


def _named_grants(held: _Entries, entry: dict[str, Any], feats_only: bool = False) -> list[str]:
    """What the entry's text says the character gains, as `_GRANT_TEXT` reads it."""
    return [
        match[1] for match in _GRANT_TEXT.finditer(_plain_text(entry["description"]))
        if (entry["id"] not in held.options_from_feats if match[0].endswith("feat") else not feats_only)
    ]


def _granted_names(held: _Entries) -> set[str]:
    """Lowercased names of every feature, feat, action and spell the recorded
    choices come with: a class's automatic features at this level, and what
    those, the feats taken and the rest grant in turn."""
    ids = sorted(held.granted_ids)
    names = {e["name"] for e in held.held.values() if e["pack"] in _PACKS[4:] or e["id"] in held.granted_ids}
    # Actions aren't among the packs `_Entries` loads.
    names |= {r["name"] for r in held.conn.execute(
        f"SELECT name FROM entries WHERE pack = 'actions' AND id IN ({','.join('?' for _ in ids)})", ids
    )}
    for entry in held.held.values():
        names.update(_named_grants(held, entry))
        if other := _GRANT_OTHER_WORDING.get(entry["name"].lower()):
            names.add(other)
    # "Choose a Mystery": a dedication's choice, named by "any oracle mystery".
    names |= {phrase for tag in held._choices() for phrase in category_phrases(tag)[:1]}
    # "Greater Weapon Specialization (Barbarian)" is named bare by prerequisites.
    names |= {n for name in names if (n := strip_trailing_parenthetical(name))}
    return {n.lower() for n in names}


def _granted_feats(held: _Entries) -> set[str]:
    """Lowercased names of the feats among `_granted_names`. Apart, because a
    feat can share its name with a feature that isn't it: a rogue's Surprise
    Attack is not the assassin feat."""
    names = {e["name"] for id_, e in held.held.items() if e["pack"] == "feats" and id_ in held.granted_ids}
    for entry in held.held.values():
        # A warpriest's Shield Block is granted in the text only.
        names.update(_named_grants(held, entry, feats_only=True))
    return {n.lower() for n in names}


def _unsettled_features(held: _Entries) -> set[str]:
    """What the character may have, unknown rather than no: the heritages a feat
    gives a choice of, where the record doesn't name one, and any class's
    automatic features, where it names no class."""
    open_ = {
        e["name"].lower() for _, ancestries in held.unnamed_heritages
        for e in held._load("pack = 'heritages'", ()) if _ancestry_slug(e) in ancestries
    }
    if any(e["pack"] == "classes" for e in held.held.values()):
        return open_
    return open_ | {
        str(item.get("name")).lower() for e in held._load("pack = 'classes'", ())
        for item in (e["system"].get("items") or {}).values()
    }


def _companions(entries: Iterable[dict[str, Any]]) -> dict[str, bool | None]:
    """'familiar' / 'animal companion' / 'pet' granted by these entries, plus
    'animal companion feat' where that is the feat of that name. A familiar is
    a pet too -- "You gain the Pet general feat, except that your pet has
    special abilities" -- but "is different from a basic pet", so not the other
    way round (Player Core pg. 212, AoN Rules.aspx?ID=2121)."""
    found: dict[str, bool | None] = {}
    for entry in entries:
        name = entry["name"].lower()
        text = _plain_text(entry["description"])
        grants = {kind: True for kind, wording in _COMPANION_TEXT.items() if wording.search(text)}
        if name in _COMPANION_OTHER_WORDING:
            kind, certain = _COMPANION_OTHER_WORDING[name]
            grants[kind] = certain
        if name == "pet" or grants.get("familiar"):
            grants["pet"] = True
        if re.fullmatch(r"animal companion(?: \(.*\))?", name):
            grants["animal companion feat"] = True
        for kind, certain in grants.items():
            found[kind] = found.get(kind) or certain
    return found


def _character_companions(held: _Entries, character: dict[str, Any]) -> dict[str, bool | None]:
    """Whether the character has each kind of companion. False only when the
    record lists feats and leaves no subclass open that could grant one."""
    kinds = ("familiar", "animal companion", "animal companion feat", "pet")
    found = _companions(held.held.values())
    if character.get("familiars"):
        found["familiar"] = found["pet"] = True
    unsettled: dict[str, bool | None] = {}
    if any(k not in found for k in kinds):
        unsettled = _companions(held.expand(held.open_choices()))
    silent = "feats" not in character or bool(character.get("pets"))
    return {
        k: found[k] if k in found else None if silent or k in unsettled else False for k in kinds
    }


def _vision(held: _Entries, ancestry: dict[str, Any] | None) -> tuple[str | None, set[str]]:
    """(vision level, every sense held). The level is None for an ancestry
    that isn't recognized."""
    base = ((ancestry or {}).get("system") or {}).get("vision") or "normal"
    held.atoms.add(f"{base}:from-ancestry")
    senses = {str(r.get("selector")) for r in held.rules("Sense")}
    for entry in held.held.values():
        # The same grants in the form feats use: `special` limits one to a
        # character who already had low-light vision, or who took the feat twice.
        for sense, detail in ((entry["system"].get("subfeatures") or {}).get("senses") or {}).items():
            special = (detail or {}).get("special") or {}
            has_base = base == "low-light-vision" and (special.get("ancestry") or special.get("llv"))
            if has_base or not any(special.values()):
                senses.add(sense)
    if "greater-darkvision" in senses:
        senses.add("darkvision")
    if ancestry is None:
        return None, senses
    return max({base, "normal"} | (senses & set(VISION_RANK)), key=lambda v: VISION_RANK.get(v, 0)), senses


def _possible_vision(held: _Entries) -> str | None:
    """The best vision a held entry could grant under some condition."""
    possible = {
        "darkvision" if s == "greater-darkvision" else s
        for e in held.held.values()
        for s in [
            *(str(r.get("selector")) for r in e["system"].get("rules") or []
              if r.get("key") == "Sense" and held.holds(r.get("predicate")) is not False),
            *((e["system"].get("subfeatures") or {}).get("senses") or {}),
        ]
    } & set(VISION_RANK)
    return max(possible, key=VISION_RANK.__getitem__, default=None)


def _size(held: _Entries, ancestry: dict[str, Any] | None) -> str | None:
    """None when unknown, including a size the player picks (automaton) that
    the ancestry's own `size` only gives a default for."""
    if ancestry is None:
        return None
    sizes = {str(r.get("value")) for r in held.rules("CreatureSize")} or {ancestry["system"].get("size")}
    size = str(sizes.pop())
    size = _SIZES.get(size, size)
    return size if not sizes and size in ("tiny", "small", "medium", "large", "huge") else None


def _speeds(held: _Entries, character: dict[str, Any]) -> dict[str, int]:
    """Speeds other than land, in feet, without what items give; 0 where the
    amount isn't computable."""
    from . import speeds  # which itself uses this module

    without_gear = {**character, "armor": [], "weapons": [], "equipment": []}
    found = speeds.derive(held.conn, without_gear, held)
    return {
        kind: speed.total if found.land_known or not speed.from_land else 0
        for kind, speed in found.found.items() if kind != "land"
    }


def _unarmed_attacks(held: _Entries) -> set[str]:
    """Unarmed attacks by singular name: 'claw', 'jaw', 'fang', 'tail'."""
    return {
        str(name).rpartition(".")[2].lower().rstrip("s")
        for rule in held.rules("Strike") if rule.get("category", "unarmed") == "unarmed"
        for name in (rule.get("slug"), rule.get("baseType"), rule.get("label")) if name
    }


def _creature_traits(held: _Entries) -> set[str]:
    traits = {
        t for e in held.held.values() if e["pack"] in ("ancestries", "heritages")
        for t in (e["system"].get("traits") or {}).get("value") or []
    }
    return traits | {str(t) for rule in held.rules("ActorTraits") for t in rule.get("add") or []}


def recorded_entries(conn: sqlite3.Connection, character: dict[str, Any]) -> _Entries:
    """The entries behind the character's record, for `access` to read."""
    return _Entries(conn, character)


def derive(
    conn: sqlite3.Connection, character: dict[str, Any], leave_out: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """The `derived` facts `pf2e_math.check_single_prerequisite` reads for
    class features and whatever else is granted by name, senses, Speeds, size,
    creature traits, unarmed attacks and companions. `leave_out` has the ids of
    entries whose effects don't count (see `taken_feats`)."""
    held = _Entries(conn, character, leave_out)
    subclass_options = held.subclass_options()
    ancestry = next((e for e in held.held.values() if e["pack"] == "ancestries"), None)
    vision, senses = _vision(held, ancestry)
    return {
        "granted": _granted_names(held),
        "granted_feats": _granted_feats(held),
        # An export may still list what a class archetype takes away.
        "replaced_features": {
            e["name"].lower() for e in held._load(f"id IN ({','.join('?' for _ in held.suppressed)})", held.suppressed)
        } if held.suppressed else set(),
        "feat_ancestries": held.feat_ancestries(),
        "untied_heritage": any(
            e["slug"] == MIXED_HERITAGE and not e["system"].get("rules") for e in held.held.values()
        ),
        "unnamed_heritages": [(entry["name"], sorted(ancestries)) for entry, ancestries in held.unnamed_heritages],
        "unsettled_features": _unsettled_features(held) | {
            name for options in subclass_options.values() for name, has in options.items() if has is None
        },
        "subclass_options": subclass_options,
        "vision": vision,
        "possible_vision": _possible_vision(held),
        "senses": senses,
        "size": _size(held, ancestry),
        "speeds": _speeds(held, character),
        "unarmed_attacks": _unarmed_attacks(held),
        "creature_traits": _creature_traits(held),
        # Last: it follows the options of choices the character hasn't made.
        "companions": _character_companions(held, character),
    }
