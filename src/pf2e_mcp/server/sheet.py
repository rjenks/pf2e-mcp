"""Print-ready HTML character sheet rendering.

Takes a Pathbuilder-shaped character dict (the same shape the rest of this
tool surface consumes) and writes a single self-contained HTML file: fonts
inlined as base64 WOFF2 from `sheet_assets`, every ornament drawn as inline
SVG, no stylesheet, script, image or font fetched at view time. The file can
be mailed to a player and printed as-is.

Everything on the sheet is derived from the character dict plus this
project's own ingested rules data. Nothing is authored here, which is why
there is no tactical commentary or roleplay section -- if it isn't in the
character data or the rulebook, it isn't on the sheet.

Two derivations deliberately trust the caller's data over the database:

* A weapon's damage die comes from the character's `weapons[].die`, not the
  base item, because a Pathbuilder export has effects such as Deific Weapon in
  it already. Only a die that is still the item's own is made larger here (see
  `strikes`). Where `weapons[].display` disagrees with
  `die`, the display string is printed beneath the strike verbatim and a
  warning is returned.
* Proficiency ranks come from `proficiencies`, never re-derived from class
  and level, so a sheet always matches the build it was rendered from.

A shield's Hardness, HP and Broken Threshold are the item's own values plus
permanent equipment upgrades only. A stronger base shield resolves as its own
entry, and a reinforcing rune recorded on the shield is applied -- its
increments and caps are parsed from the rune's own text, which is the only
place they exist (the rune items carry no `hardness` field and no rule
elements). Bonuses from spells, feats and other effects are excluded on
purpose: a status bonus such as Emblazon Armament's +1 Hardness may not be
active when the sheet is in use, so printing it would overstate what the
shield reliably blocks.

Unresolvable names (an item the export calls "Repair Kit" where the rules
data has "Repair Toolkit") are reported in the return value's `unresolved`
list rather than silently dropped or guessed at.
"""

from __future__ import annotations

import base64
import html
import json
import math
import re
import zlib
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from . import background_skills, casting, character_replay, class_archetypes, class_skills, licensing, lookup
from . import build_tools, character as _native, feat_skill_grants, item_choices, passive_traits, pf2e_math as m
from . import page_fit, spell_capacity, statistic_bonuses, strikes, variants, worn_armor
from .db import get_connection
from .sheet_assets import FACES

# --------------------------------------------------------------------------
# Rules-data lookup
# --------------------------------------------------------------------------

# Which packs to search for each kind of name, in preference order. Several
# names collide across packs -- "Shield Block" exists as a class feature stub,
# a general feat carrying the real text, and a monster ability; "Bane" is both
# a spell and a property rune -- so the order here is load-bearing.
_PACKS_BY_KIND: dict[str, tuple[str, ...]] = {
    "ancestry": ("ancestries",),
    "heritage": ("heritages",),
    "background": ("backgrounds",),
    # Exports put more than feats in the `feats` array -- a heritage, sometimes
    # the background, and class features granted by a choice all land there --
    # so the fallback packs matter for anything past a plain Pathbuilder export.
    "feat": ("feats", "class-features", "heritages", "backgrounds", "ancestries", "actions"),
    "classfeature": ("class-features", "feats", "actions"),
    "spell": ("spells",),
    "item": ("equipment",),
    "action": ("actions", "feats"),
    # Covers deities proper plus the pantheons, covenants and philosophies that
    # can be followed instead of one.
    "deity": ("deities",),
}

# Values a character export uses to mean "no deity". Pathbuilder writes "Not
# set"; hand-edited files use an empty string or a dash. Treated as absence,
# not as a name that failed to resolve.
_NO_DEITY = {
    "",
    "-",
    "--",
    "—",
    "n/a",
    "na",
    "none",
    "no deity",
    "not set",
    "notset",
    "nothing",
    "unaffiliated",
    "atheist",
    "atheism",
    "tbd",
    "?",
}

_ABILITY_KEYS = ("str", "dex", "con", "int", "wis", "cha")
_ABILITY_NAMES = {
    "str": ("Strength", "STR"),
    "dex": ("Dexterity", "DEX"),
    "con": ("Constitution", "CON"),
    "int": ("Intelligence", "INT"),
    "wis": ("Wisdom", "WIS"),
    "cha": ("Charisma", "CHA"),
}

_CORE_SKILLS = {
    "acrobatics": "dex",
    "arcana": "int",
    "athletics": "str",
    "crafting": "int",
    "deception": "cha",
    "diplomacy": "cha",
    "intimidation": "cha",
    "medicine": "wis",
    "nature": "wis",
    "occultism": "int",
    "performance": "cha",
    "religion": "wis",
    "society": "int",
    "stealth": "dex",
    "survival": "wis",
    "thievery": "dex",
}

_RANK_ABBR = {0: "U", 2: "T", 4: "E", 6: "M", 8: "L"}
# Spelled out where there is room for it -- the armour footer reads better as
# "Trained (+4)" than "T (+4)".
_RANK_NAME = {0: "Untrained", 2: "Trained", 4: "Expert", 6: "Master", 8: "Legendary"}

# A striking rune reaches this renderer under three spellings, and a weapon
# can carry any of them:
#
#   * `str`, holding the rune's name -- what a live Pathbuilder export
#     actually writes, confirmed against one ("str": "striking" alongside
#     "increasedDice": false). A graded one is "greaterStriking" there;
#   * a name in the freeform `runes` list, which is how a graded rune travels;
#   * `increasedDice`, a boolean, in a record that has no `str` at all. Beside
#     one, it means a larger die (`m.stated_striking`).
#
# Reading fewer than all three drops a whole damage die -- and 65 gp or more of
# fundamental rune off the equipment list -- so the tier is the highest any of
# them claims (`m.recorded_rune`).


def _striking_dice(weapon: dict[str, Any]) -> int:
    """Damage dice a weapon rolls: 1, plus one per step of striking."""
    return 1 + m.recorded_rune(weapon, "striking")


# A fixed rune -- potency (weapon or armor), striking or resilient -- is
# printed from its tier, which `m.recorded_rune` reads. A hand-authored file has
# been seen recording one twice ("pot": 1 alongside a redundant "Weapon Potency
# (+1)" string in `runes`), so entries matching this pattern are dropped from
# the list of property runes rather than printed again.
_FIXED_RUNE_RE = re.compile(r"(mythic-)?((weapon|armor)-potency|resilient|striking)\b")

# What a rune's slug has after its name: "striking-greater", "weapon-potency-2".
_RUNE_TIER_RE = re.compile(r"-(\d|minor|lesser|moderate|greater|major|supreme|true)$")


def _property_runes(item: dict[str, Any]) -> list[str]:
    """The runes recorded on a weapon or armor other than its fundamental ones."""
    return [str(r).strip() for r in item.get("runes") or [] if r and not _FIXED_RUNE_RE.match(m.rune_slug(r))]


def _resolve_rune_entry(
    lib: "_Library", text: str, pack: str = "equipment", quiet: bool = False
) -> dict[str, Any] | None:
    """A property rune as recorded on a character -- a slug ('crushing-greater'),
    a display name ('Returning', 'Reinforcing Rune (Major)') or another of the
    spellings `m.rune_slug` reads -- resolved to its full rules-database entry.

    Tries the slug form first: about half of runes' slugs do not resemble
    their display name at all (`striking-greater` is "Striking (Greater)"),
    so a name-based lookup alone never finds them. Falls back to `lib.get`'s
    name-based matching for a rune already recorded as a display name rather
    than a slug -- `quiet` controls whether a genuine miss on *that* fallback
    reaches `lib.unresolved` (the slug attempt never reports either way, per
    `by_slug`'s own contract: a slug either names an entry or it does not).

    The one resolver every rune-bearing part of the sheet shares -- the
    Strikes table, the page-1 armor block, the Inventory table and a shield's
    reinforcing rune all need "find this rune" and previously each grew its
    own version. The shield block's own copy tried name-matching only, which
    cannot resolve a slug at all -- a shield's reinforcing rune recorded as a
    slug silently lost its bonus rather than mis-displaying it.
    """
    if not text:
        return None
    return lib.by_slug(m.rune_slug(text), pack) or lib.get(text, "item", quiet=quiet)


def _resolve_rune_name(lib: "_Library", text: str) -> str:
    """`_resolve_rune_entry`'s name, or `text` when nothing resolves, with a
    slug put as a name: a homebrew rune, or Smoldering Armor's own fire-resistant,
    must stay readable rather than disappear, and silently, as this is not a data
    problem worth reporting the way an unresolved feat or item would be."""
    entry = _resolve_rune_entry(lib, text, quiet=True)
    if entry:
        return entry["name"]
    if text != m.rune_slug(text):
        return text
    kind = _RUNE_TIER_RE.sub("", text)
    tier = text.removeprefix(kind).strip("-")
    return kind.replace("-", " ").title() + (f" ({tier.title()})" if tier else "")


def _rune_labels(lib: "_Library", fixed: list[str], runes: list[str], system: dict[str, Any]) -> list[str]:
    """Human-readable rune labels for a weapon or suit of armor: `fixed` (the
    fundamental runes, already formatted by the caller) plus the names of the
    property runes, those of a specific item (`system`) included."""
    names = [_resolve_rune_name(lib, rune) for rune in [*runes, *m.built_in_property_runes(system)]]
    return list(dict.fromkeys([*fixed, *names]))


# Traits that quote a die of their own in a weapon's note -- "deadly d8" is a
# bonus die on a critical hit, not the weapon's damage die.
_TRAIT_DIE_WORDS = ("deadly", "fatal", "fatal aim", "versatile", "jousting", "two-hand", "climbing", "brutal")


def _display_die_conflict(display: str, printed: str, weapon_name: str = "") -> str | None:
    """A damage die named in a weapon's free-text note that disagrees with the
    one being printed, or None.

    Most dice in these notes are not the weapon's own damage die. They belong to
    a trait ("finesse, deadly d8" -- a bonus die on a critical hit) or to a
    different weapon the player weighed up and rejected ("Chosen over Longbow
    (d8)", "shares Longbow's d8"). Both forms appear verbatim in this repo's
    characters, and flagging them teaches a reader to ignore the warnings list.

    So a die counts only when nothing nearby attributes it elsewhere: no trait
    word immediately before it, and no capitalised name in the run-up other than
    this weapon's own.
    """
    own = {w.lower().strip(",.;:'s") for w in weapon_name.split() if len(w) > 2}
    for match in re.finditer(r"\bd(\d+)\b", display):
        die = f"d{match.group(1)}"
        if die == printed:
            continue
        before = display[: match.start()].rstrip()
        if any(before.lower().endswith(word) for word in _TRAIT_DIE_WORDS):
            continue
        others = [
            token
            for token in re.findall(r"[A-Za-z][\w']*", before[-32:])
            if token[:1].isupper() and len(token) > 2 and token.lower().strip("'s") not in own
        ]
        if others:
            continue
        return die
    return None


# Conditions worth tracking in pencil, with what each actually does.
_CONDITIONS = [
    ("Off-guard", "−2 AC"),
    ("Frightened", "−N all checks/DCs"),
    ("Sickened", "−N all checks/DCs"),
    ("Clumsy", "−N Dex-based"),
    ("Enfeebled", "−N Str-based"),
    ("Stupefied", "−N Int/Wis/Cha"),
    ("Drained", "−N Con, lose HP"),
    ("Slowed", "−N actions"),
    ("Prone", "off-guard, must Crawl"),
    ("Grabbed", "off-guard, immobilized"),
    ("Deafened", "−2 auditory Perc."),
    ("Fleeing", "must flee source"),
]

_PAPER = {"letter": "letter portrait", "a4": "A4 portrait"}

# Image types a browser can render from a data: URI. EPS and AI are in Paizo's
# Community Use Package alongside the PNGs but are print-workflow formats no
# browser will display, so they are rejected with an explanation rather than
# silently embedded as a broken image.
_LOGO_MIME = {
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
# Beyond this a logo dominates the file size for no visible gain at 30px tall.
_LOGO_SOFT_LIMIT = 400 * 1024
# Target height of the logo's visible ink, chosen to sit alongside the 23pt
# character name without out-shouting it or deepening the header.
_LOGO_INK_HEIGHT = 27.0


_DEFAULT_LOGO_PATH = Path(".data/logos/PF2Logo.png")
_DEFAULT_SYMBOL_DIR = Path(".data/logos/religious")
_DEFAULT_MELEE_PORTRAIT_PATH = Path("characters/generic-melee.jpeg")
_DEFAULT_SPELLCASTER_PORTRAIT_PATH = Path("characters/generic-spellcaster.jpeg")

_SPELLCASTER_CLASSES = frozenset(
    {
        "animist",
        "bard",
        "cleric",
        "druid",
        "magus",
        "oracle",
        "psychic",
        "sorcerer",
        "summoner",
        "witch",
        "wizard",
    }
)


def _logo_data_uri(path: str) -> tuple[str, list[str]]:
    """Read an image and return it as a data: URI, plus any warnings.

    The bytes are embedded verbatim -- not resized, recompressed, recoloured or
    cropped -- because Paizo's Community Use Policy forbids altering the colour,
    typography, design or proportions of a logo from its package. The sheet
    scales it by height in CSS with `width: auto`, which is proportional
    resizing and is explicitly allowed.
    """
    src = Path(path).expanduser()
    if not src.is_file():
        raise ValueError(f"logo file not found: {src}")
    mime = _LOGO_MIME.get(src.suffix.lower())
    if mime is None:
        raise ValueError(
            f"logo format {src.suffix!r} can't be embedded in HTML. Use PNG or "
            f"SVG (the Community Use Package ships transparent PNGs); EPS and AI "
            f"are print formats browsers can't display."
        )
    data = src.read_bytes()
    warnings: list[str] = []
    if len(data) > _LOGO_SOFT_LIMIT:
        warnings.append(
            f"Logo is {len(data) // 1024} KB, which will dominate the sheet's "
            f"file size; a transparent PNG a few hundred pixels tall is plenty "
            f"at the size it prints."
        )
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}", warnings


def _resolve_portrait_data_uri(
    portrait_val: Any,
    output_path: str | Path | None = None,
    class_name: str | None = None,
) -> str | None:
    """Resolve a character portrait specification into a base64 data URI.

    Accepts:
    - A base64 data URI (starts with `data:image/` or `data:`)
    - A raw base64 string
    - A filename relative to the character directory or output file path
    - A file path on disk

    If `portrait_val` is None or omitted, attempts auto-discovery in the output directory.
    If no specific portrait is found, falls back to generic spellcaster portrait for
    spellcasting classes (Wizard, Cleric, Druid, Sorcerer, Bard, etc.) or generic melee
    portrait for martial/unknown classes.
    """
    if portrait_val:
        s = str(portrait_val).strip()
        if s.startswith("data:image/") or s.startswith("data:"):
            return s
        if not re.search(r"\.(jpe?g|png|webp|gif|svg)$", s, re.IGNORECASE):
            clean_b64 = re.sub(r"\s+", "", s)
            if len(clean_b64) > 100 and re.match(r"^[A-Za-z0-9+/=\s]+$", s):
                mime = "image/png" if clean_b64.startswith("iVBORw0KGgo") else "image/jpeg"
                return f"data:{mime};base64,{clean_b64}"

        candidate_paths = []
        if output_path:
            out_dir = Path(output_path).expanduser().parent
            candidate_paths.append(out_dir / s)
        candidate_paths.append(Path(s).expanduser())

        for p in candidate_paths:
            if p.exists() and p.is_file():
                ext = p.suffix.lower()
                mime = _LOGO_MIME.get(ext, "image/jpeg")
                b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                return f"data:{mime};base64,{b64}"

    if output_path:
        out_dir = Path(output_path).expanduser().parent
        for ext in (".jpeg", ".jpg", ".png", ".webp"):
            for img_file in out_dir.glob(f"*{ext}"):
                if img_file.is_file() and not img_file.name.startswith("."):
                    if img_file.name.lower() in (
                        "generic-melee.jpeg",
                        "generic-spellcaster.jpeg",
                        "generic-melee.jpg",
                        "generic-spellcaster.jpg",
                    ):
                        continue
                    mime = _LOGO_MIME.get(ext, "image/jpeg")
                    b64 = base64.b64encode(img_file.read_bytes()).decode("ascii")
                    return f"data:{mime};base64,{b64}"

    cls_slug = str(class_name or "").strip().lower().replace(" ", "-")
    default_rel = (
        _DEFAULT_SPELLCASTER_PORTRAIT_PATH
        if cls_slug in _SPELLCASTER_CLASSES
        else _DEFAULT_MELEE_PORTRAIT_PATH
    )

    candidate_defaults = [
        default_rel,
        Path(__file__).resolve().parent.parent.parent.parent / default_rel,
        _DEFAULT_MELEE_PORTRAIT_PATH,
        Path(__file__).resolve().parent.parent.parent.parent / _DEFAULT_MELEE_PORTRAIT_PATH,
    ]
    for p in candidate_defaults:
        if p.exists() and p.is_file():
            ext = p.suffix.lower()
            mime = _LOGO_MIME.get(ext, "image/jpeg")
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            return f"data:{mime};base64,{b64}"

    return None


def _png_alpha_bounds(data: bytes) -> tuple[float, float] | None:
    """Fraction of a PNG's height that is fully transparent at the top and at
    the bottom, or None if the file isn't a shape this can read.

    Logo art is usually delivered on a generous transparent canvas -- the
    Pathfinder wordmark's own artwork is only 54% of its file's height, evenly
    padded -- and a browser aligns the *box*, not the ink. Left uncorrected the
    logo floats above the text it should sit beside and inflates the header by
    the padding. Measuring the ink lets the caller cancel it out with negative
    margins, which moves the image without rescaling or cropping it.

    Handles 8-bit non-interlaced RGBA/greyscale-alpha, which is what the
    Community Use PNGs are; anything else returns None and is placed as-is.
    """
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, idat, ihdr = 8, [], None
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos : pos + 4], "big")
        tag = data[pos + 4 : pos + 8]
        if tag == b"IHDR":
            ihdr = data[pos + 8 : pos + 8 + length]
        elif tag == b"IDAT":
            idat.append(data[pos + 8 : pos + 8 + length])
        elif tag == b"IEND":
            break
        pos += 12 + length
    if ihdr is None or len(ihdr) < 13 or not idat:
        return None
    width = int.from_bytes(ihdr[0:4], "big")
    height = int.from_bytes(ihdr[4:8], "big")
    depth, colour, _, _, interlace = ihdr[8], ihdr[9], ihdr[10], ihdr[11], ihdr[12]
    channels = {4: 2, 6: 4}.get(colour)  # grey+alpha, RGBA
    if depth != 8 or interlace != 0 or channels is None or not width or not height:
        return None
    try:
        raw = zlib.decompress(b"".join(idat))
    except zlib.error:
        return None
    stride = width * channels
    if len(raw) < (stride + 1) * height:
        return None

    prev = bytearray(stride)
    first_ink = last_ink = None
    at = 0
    for y in range(height):
        filt = raw[at]
        at += 1
        line = bytearray(raw[at : at + stride])
        at += stride
        if filt == 1:
            for x in range(channels, stride):
                line[x] = (line[x] + line[x - channels]) & 0xFF
        elif filt == 2:
            for x in range(stride):
                line[x] = (line[x] + prev[x]) & 0xFF
        elif filt == 3:
            for x in range(stride):
                left = line[x - channels] if x >= channels else 0
                line[x] = (line[x] + ((left + prev[x]) >> 1)) & 0xFF
        elif filt == 4:
            for x in range(stride):
                a = line[x - channels] if x >= channels else 0
                b = prev[x]
                c = prev[x - channels] if x >= channels else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[x] = (line[x] + (a if (pa <= pb and pa <= pc) else b if pb <= pc else c)) & 0xFF
        if any(v > 8 for v in line[channels - 1 :: channels]):
            if first_ink is None:
                first_ink = y
            last_ink = y
        prev = line

    if first_ink is None:
        return None
    return first_ink / height, (height - last_ink - 1) / height


def _find_symbol(symbol_dir: str, deity_name: str) -> Path | None:
    """Locate a deity's symbol image in a directory of them.

    Matches on the deity's name against the file stem, tolerating the
    underscores Paizo's Community Use "Pathfinder Religious Symbols" pack uses
    in place of spaces ("Sun_Wukong.png").
    """
    root = Path(symbol_dir).expanduser()
    if not root.is_dir():
        raise ValueError(f"symbol_dir is not a directory: {root}")
    wanted = {
        deity_name.strip().lower(),
        deity_name.strip().lower().replace(" ", "_"),
        deity_name.strip().lower().replace(" ", "-"),
    }
    for path in sorted(root.iterdir()):
        if path.is_file() and path.suffix.lower() in _LOGO_MIME and path.stem.lower() in wanted:
            return path
    return None


class _Library:
    """Batched, cached name -> rules-entry resolution for one render."""

    def __init__(self, conn, class_name: str = "") -> None:
        self._conn = conn
        # Used to disambiguate a qualified name that exists for several
        # classes -- "Spirit Familiar" is both (Animist) and (Witch).
        self.class_name = (class_name or "").strip()
        self._cache: dict[tuple[str, str], dict[str, Any] | None] = {}
        self.unresolved: list[dict[str, str]] = []
        self.aliased: list[dict[str, str]] = []
        # Every entry actually hydrated during a render, whatever route it came
        # in by. The attribution page credits exactly these sourcebooks.
        self.used: list[dict[str, Any]] = []

    def get(self, name: str, kind: str, quiet: bool = False) -> dict[str, Any] | None:
        """Resolve one recorded name. `quiet` suppresses the `unresolved`
        report -- used for a deity, where not finding a match usually means a
        home-game pantheon rather than a mistake in the character data."""
        if not name:
            return None
        key = (name.lower(), kind)
        if key in self._cache:
            return self._cache[key]
        entry = None
        for i, (variant, is_qualifier_strip) in enumerate(passive_traits.name_variants(name)):
            entry = self._query(variant, kind)
            if entry is not None:
                if i and not is_qualifier_strip:
                    # Matched on something other than the recorded name, and
                    # not just by stripping a qualifier we appended ourselves
                    # (e.g. "Assurance (Medicine)" -> "Assurance") -- that
                    # case is expected by design, not a data disagreement
                    # worth flagging. Anything else is a real near-miss; say
                    # so rather than letting it pass for an exact hit.
                    self.aliased.append({"recorded": name, "matched": entry["name"], "kind": kind})
                break
        if entry is None:
            # Last resort, the inverse of stripping a qualifier: the rules data
            # may qualify a name the character records bare -- "Spirit Familiar"
            # is stored as "Spirit Familiar (Animist)", "Spellbook" as
            # "Spellbook (Blank)", "Oil" as "Oil (1 pint)".
            entry = self._query_qualified(name, kind)
            if entry is not None:
                self.aliased.append({"recorded": name, "matched": entry["name"], "kind": kind})
        if entry is None and not quiet:
            self.unresolved.append({"name": name, "kind": kind})
        self._cache[key] = entry
        return entry

    def _query_qualified(self, name: str, kind: str) -> dict[str, Any] | None:
        """Find entries named "<name> (<qualifier>)".

        Accepts a single candidate outright. Where several exist the qualifier
        must match the character's class, otherwise this gives up rather than
        guess -- attaching a Witch's feat to an Animist because both have a
        "Spirit Familiar" would be worse than reporting it unresolved.
        """
        packs = _PACKS_BY_KIND.get(kind)
        if not packs or not name:
            return None
        # `_` and `%` are LIKE wildcards; a name containing either would
        # otherwise match far too much.
        escaped = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        placeholders = ",".join("?" for _ in packs)
        order = " ".join(f"WHEN ? THEN {i}" for i, _ in enumerate(packs))
        rows = self._conn.execute(
            f"SELECT * FROM entries WHERE name LIKE ? ESCAPE '\\' "
            f"AND pack IN ({placeholders}) "
            f"ORDER BY CASE pack {order} ELSE 99 END, level, name",
            (f"{escaped} (%)", *packs, *packs),
        ).fetchall()
        if not rows:
            return None
        if len(rows) == 1:
            return self._hydrate(rows[0])
        if self.class_name:
            wanted = f"{name} ({self.class_name})".lower()
            for row in rows:
                if row["name"].lower() == wanted:
                    return self._hydrate(row)
        return None

    def by_slug(self, slug: str, pack: str) -> dict[str, Any] | None:
        """Resolve by slug rather than name, quietly.

        Runes are the case this exists for. A native character file records
        them as slugs, and half of them do not resemble the name they resolve
        to -- `striking-greater` is "Striking (Greater)", `weapon-potency-2` is
        "Weapon Potency (+2)" -- so a name lookup finds nothing and, worse,
        files each miss as unresolved. Nothing is aliased or reported here:
        a slug either names an entry or it does not.
        """
        if not slug:
            return None
        key = (f"slug:{slug.lower()}", pack)
        if key in self._cache:
            return self._cache[key]
        entry = self._hydrate(lookup.first(self._conn, "slug", slug.lower(), pack))
        self._cache[key] = entry
        return entry

    def by_id(self, entry_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
        return self._hydrate(row)

    def _query(self, name: str, kind: str) -> dict[str, Any] | None:
        packs = _PACKS_BY_KIND.get(kind)
        if not packs or not name:
            return None
        placeholders = ",".join("?" for _ in packs)
        # ORDER BY over a CASE expression preserves the pack preference order
        # declared above; without it SQLite is free to hand back the
        # monster-ability "Shield Block" instead of the feat with the real text.
        order = " ".join(f"WHEN ? THEN {i}" for i, _ in enumerate(packs))
        row = self._conn.execute(
            f"SELECT * FROM entries WHERE name = ? COLLATE NOCASE "
            f"AND pack IN ({placeholders}) "
            f"ORDER BY CASE pack {order} ELSE 99 END, {lookup.ORDER} LIMIT 1",
            (name, *packs, *packs),
        ).fetchone()
        return self._hydrate(row)

    def _hydrate(self, row) -> dict[str, Any] | None:
        if row is None:
            return None
        raw_full = json.loads(row["raw_json"])
        raw = raw_full.get("system", {})
        rules = raw.get("rules", [])
        entry = {
            "name": row["name"],
            "slug": row["slug"],
            "pack": row["pack"],
            "type": row["type"],
            "level": row["level"],
            "traits": json.loads(row["traits"] or "[]"),
            "rarity": row["rarity"],
            "source_book": row["source_book"],
            "regime": licensing.content_regime(raw_full, row["is_remaster"]),
            "desc_html": raw.get("description", {}).get("value", ""),
            "system": {k: v for k, v in raw.items() if k not in ("description", "rules", "publication")},
            "rules": rules,
        }
        # A class feature that is a passive container granting an action with the
        # same name/slug (Hunt Prey, Rage, Reactive Strike, Overdrive, etc.) inherits
        # the action's cost, full rules description, and traits so the rendered card
        # carries the action icon and playable text rather than a one-sentence stub.
        if row["pack"] == "class-features":
            act_id = None
            for r in rules:
                if isinstance(r, dict) and r.get("key") == "GrantItem":
                    uuid = str(r.get("uuid") or "")
                    if "actionspf2e" in uuid or "actions.Item." in uuid:
                        act_id = uuid.rsplit(".", 1)[-1]
                        break
            action_row = None
            if act_id:
                action_row = self._conn.execute(
                    "SELECT * FROM entries WHERE id = ? AND pack = 'actions'", (act_id,)
                ).fetchone()
            if action_row is None:
                action_row = self._conn.execute(
                    "SELECT * FROM entries WHERE (name = ? COLLATE NOCASE OR slug = ?) AND pack = 'actions' LIMIT 1",
                    (row["name"], row["slug"]),
                ).fetchone()
            if action_row and (
                action_row["name"].casefold() == row["name"].casefold() or action_row["slug"] == row["slug"]
            ):
                act_full = json.loads(action_row["raw_json"])
                act_raw = act_full.get("system", {})
                entry["desc_html"] = act_raw.get("description", {}).get("value", "") or entry["desc_html"]
                entry["system"] = {
                    k: v for k, v in act_raw.items() if k not in ("description", "rules", "publication")
                }
                act_traits = json.loads(action_row["traits"] or "[]")
                entry["traits"] = sorted(set(entry["traits"] + act_traits))
                # The text now comes from the action, so its book and that
                # book's licence are what the attribution page must credit.
                if action_row["source_book"]:
                    entry["source_book"] = action_row["source_book"]
                    entry["regime"] = licensing.content_regime(act_full, action_row["is_remaster"])
        self.used.append(entry)
        return entry

    def class_features(
        self, class_name: str, level: int, character: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Auto-granted class features at or below `level`, read from the
        ingested `class_progression.granted_items`. A character export does
        not list these -- it only records choices -- so without this the
        sheet would silently omit the features doing the most work (a
        cleric's Divine Font, a magus's Spellstrike).

        A class archetype of the `character` takes some away and gives others.
        Its own feature is among them unless it is an option of one of the
        class's choices, which `subclass_selections` has."""
        row = self._conn.execute(
            "SELECT granted_items FROM class_progression WHERE class_slug = ?",
            (class_name.lower().replace(" ", "-"),),
        ).fetchone()
        if row is None:
            return []
        out = []
        archetype = class_archetypes.recorded(self._conn, character or {})
        granted = class_archetypes.features(self._conn, archetype, json.loads(row["granted_items"] or "[]"))
        if archetype and archetype.tag == class_archetypes.GROUP:
            granted = [{"level": 1, "name": archetype.name}, *granted]
        for grant in sorted(
            granted, key=lambda g: (g.get("level") or 0, g.get("name") or "")
        ):
            if (grant.get("level") or 0) > level:
                continue
            # Resolve by the Foundry id in the grant's uuid, not by its name.
            # Several grants are recorded under a bare name the compendium
            # qualifies -- "Deity" is stored as "Deity (Cleric)", "First
            # Doctrine" as "First Doctrine (Warpriest)" -- so a name lookup
            # silently drops exactly the features that matter most.
            entry = None
            uuid = str(grant.get("uuid") or "")
            if uuid:
                entry = self.by_id(uuid.rsplit(".", 1)[-1])
            if entry is None:
                entry = self.get(grant.get("name", ""), "classfeature")
            if entry:
                out.append({**entry, "granted_level": grant.get("level")})
                # If this feature grants distinct action items (e.g. On the Case
                # granting Pursue a Lead and Clue In), include them too.
                for r in entry.get("rules", []):
                    if isinstance(r, dict) and r.get("key") == "GrantItem":
                        r_uuid = str(r.get("uuid") or "")
                        if "actionspf2e" in r_uuid or "actions.Item." in r_uuid:
                            sub_act_id = r_uuid.rsplit(".", 1)[-1]
                            sub_act = self.by_id(sub_act_id)
                            if sub_act and sub_act["name"].casefold() != entry["name"].casefold():
                                out.append({**sub_act, "granted_level": grant.get("level")})
        seen = set()
        deduped = []
        for feat in out:
            k = feat["name"].casefold()
            if k not in seen:
                seen.add(k)
                deduped.append(feat)
        return deduped

    def subclass_selections(self, class_name: str, character: dict[str, Any]) -> list[dict[str, Any]]:
        """The subclass choices on record (cleric doctrine, druid order, an
        animist's apparitions) with the level each was made at, the original
        1st-level choice -- the primary one, where there are several -- first.
        See `passive_traits._Entries.class_options` for how they are read and
        ordered. Each is followed by the actions it grants."""
        held = passive_traits.recorded_entries(self._conn, character)
        found = []
        seen = set()
        for option, level in held.class_options(class_name, character):
            entry = self.by_id(option["id"])
            granted = (
                self.by_id(str(r.get("uuid")).rsplit(".", 1)[-1])
                for r in entry["rules"]
                if isinstance(r, dict)
                and r.get("key") == "GrantItem"
                and re.search(r"actionspf2e|actions\.Item\.", str(r.get("uuid")))
            )
            for feature in (entry, *granted):
                if feature and feature["name"].casefold() not in seen:
                    seen.add(feature["name"].casefold())
                    found.append({**feature, "granted_level": level})
        return found


# --------------------------------------------------------------------------
# Foundry markup -> printable HTML
# --------------------------------------------------------------------------


def _template_text(match: re.Match) -> str:
    body = match.group(1)
    shape = body.split("|")[0]
    dist = re.search(r"distance:(\d+)", body)
    return f"{dist.group(1)}-foot {shape}" if dist else shape


# Foundry's double-bracket enrichers, the newer sibling of its @Word[...]
# syntax: [[/act tumble-through]]{Acrobatics}, [[/r 2d8[healing] #Treat
# Wounds]], [[/gmr 1d4 #rounds]]{1d4 rounds}. `.*?` stops at the first `]]`
# not followed by a third bracket, which is what keeps a formula's own nested
# tag intact -- "[[/r (2[splash])[bludgeoning]]]{...}" ends in three brackets,
# and closing on the first pair would leave a stray one in the text.
_ENRICHER_RE = re.compile(r"\[\[/(\w+)(.*?)\]\](?!\])(?:\{([^}]*)\})?", re.S)

# Words a title-cased slug should leave lowercase: "make-an-impression" is
# Make an Impression, not Make An Impression.
_TITLE_MINOR_RE = re.compile(r"(?<!^)\b(A|An|The|Of|In|For|To|And|Or)\b")


def _enricher_text(match: re.Match) -> str:
    """One `[[...]]` enricher as printable text.

    A trailing `{label}` is what Foundry itself displays, so it wins wherever
    there is one. Failing that, an `/act` link carries the action's slug and a
    roll verb (`/r`, and the GM/blind variants `/gmr` and `/br`) carries a
    formula: its `#flavor` suffix is a roll-window heading, not prose, and its
    `[healing]`/`[damage]` tag repeats a word the surrounding sentence already
    supplies ("the target regains 4d8 Hit Points"), so both are dropped.
    """
    verb, body, label = match.group(1), match.group(2) or "", match.group(3)
    if verb == "act":
        text = label
        if not text:
            slug = body.strip().split()[0] if body.strip() else ""
            text = _TITLE_MINOR_RE.sub(lambda mo: mo.group(1).lower(), slug.replace("-", " ").title())
        return f'<span class="xref">{text}</span>' if text else ""
    if label:
        # A roll's label is a quantity ("2 bludgeoning splash"), not a
        # cross-reference -- it takes no xref styling.
        return label
    formula = re.sub(r"\[\w+\]", "", body.split("#")[0]).strip()
    return re.sub(r"\s+", " ", formula)


_DICE_TERM_RE = re.compile(r"([+-]?)\s*(\d+)(?:d(\d+))?")


def _parse_formula(formula: str) -> dict[int | None, int]:
    """A dice/flat formula string ("2d6+3") to {die size, or None for a flat
    modifier: signed count}, so a heightening delta can be added onto a base
    formula without re-parsing strings at every step."""
    terms: dict[int | None, int] = {}
    for sign, num, die in _DICE_TERM_RE.findall(formula or ""):
        if not num:
            continue
        n = int(num) * (-1 if sign == "-" else 1)
        key = int(die) if die else None
        terms[key] = terms.get(key, 0) + n
    return terms


def _format_formula(terms: dict[int | None, int]) -> str:
    parts: list[str] = []
    for die in sorted((k for k in terms if k is not None), reverse=True):
        n = terms[die]
        if n:
            parts.append(f"{n}d{die}" if not parts else f"{n:+d}d{die}")
    flat = terms.get(None, 0)
    if flat:
        parts.append(f"{flat}" if not parts else f"{flat:+d}")
    return "".join(parts) or "0"


def _scale_add(base: str, delta: str, steps: int) -> str:
    """`base` plus `steps` copies of `delta`, e.g. ("1d8", "1d8", 1) ->
    "2d8" -- the arithmetic behind a spell's "Heightened (+n)" damage line."""
    terms = _parse_formula(base)
    for die, n in _parse_formula(delta).items():
        terms[die] = terms.get(die, 0) + n * steps
    return _format_formula(terms)


def _heightened_damage(entry: dict[str, Any]) -> dict[str, Any] | None:
    """This spell's damage/healing formulas, recomputed for the rank it's
    actually prepared/cast at (`entry['effective_rank']`, set by
    `_spellcasting`), when the ingested data states its heightening as a
    structured formula rather than prose alone (see the docstring on
    `build_tools._heightening` -- 528 spells only ever say "the damage
    increases by X" in text, which this can't compute; the ~600 that carry
    `system.heightening` can).

    Returns `{"rank": effective_rank, "variants": [{"label": str, "damage":
    {key: (formula, damage_type)}}, ...]}`, or None if nothing changed or
    nothing could be computed. Multiple variants show up only for spells like
    Heal that define per-action-cost "override" overlays whose own damage
    heightens differently from the base entry (Heal's 2-action version gains
    an extra +8 per step that the 1- and 3-action versions don't) -- a
    variant identical to the base formula is dropped rather than repeated."""
    system = entry.get("system", {})
    base_rank = entry.get("level")
    rank = entry.get("effective_rank")
    heightening = system.get("heightening") or {}
    kind = heightening.get("type")
    if rank is None or base_rank is None or rank <= base_rank:
        return None

    def resolve(damage_map, delta_map, steps) -> dict[str, tuple[str, str]]:
        out = {}
        for key, dmg in (damage_map or {}).items():
            formula = dmg.get("formula")
            if not formula:
                continue
            delta = (delta_map or {}).get(key)
            out[key] = (_scale_add(formula, delta, steps) if delta else formula, dmg.get("type") or "")
        return out

    variants: list[dict[str, Any]] = []
    if kind == "interval" and heightening.get("interval"):
        steps = (rank - base_rank) // int(heightening["interval"])
        if steps <= 0:
            return None
        base_damage = system.get("damage") or {}
        overlays = sorted((system.get("overlays") or {}).values(), key=lambda o: o.get("sort", 0))
        # An overlay whose damage override touches only "type" -- not
        # "formula" -- is Foundry's shape for a spell's "choose a damage
        # type" options (Telekinetic Projectile: bludgeoning/piercing/
        # slashing). The base entry's own "untyped" formula isn't a fourth,
        # separately castable option there, just the template the choices
        # are built from, so it's dropped rather than printed as if it were.
        retyped_only = {
            key
            for ov in overlays
            for key, override in (ov.get("system", {}).get("damage") or {}).items()
            if override.keys() and override.keys() <= {"type", "category"}
        }
        base_result = resolve(base_damage, heightening.get("damage"), steps)
        if base_result and not (set(base_result) and set(base_result) <= retyped_only):
            variants.append({"label": "", "damage": base_result})
        name = entry.get("name") or ""
        for ov in overlays:
            ov_sys = ov.get("system") or {}
            ov_damage_src = ov_sys.get("damage")
            if ov_damage_src is None:
                continue
            merged = {}
            for key in set(base_damage) | set(ov_damage_src):
                m = {**base_damage.get(key, {}), **ov_damage_src.get(key, {})}
                if m.get("formula"):
                    merged[key] = m
            if not merged:
                continue
            ov_delta = (ov_sys.get("heightening") or {}).get("damage")
            result = resolve(merged, ov_delta or heightening.get("damage"), steps)
            if not result or result == base_result:
                continue
            bits = []
            action = (ov_sys.get("time") or {}).get("value")
            if action:
                bits.append(f"{action} action{'s' if action != '1' else ''}")
            label = ov.get("name") or ""
            if label.startswith(name):
                label = label[len(name) :].strip()
            if label:
                bits.append(label)
            variants.append({"label": " ".join(bits), "damage": result})
    elif kind == "fixed" and heightening.get("levels"):
        levels = heightening["levels"]
        applicable = sorted((r for r in levels if int(r) <= rank), key=int)
        if not applicable:
            return None
        merged = {k: dict(v) for k, v in (system.get("damage") or {}).items()}
        for r in applicable:
            for key, val in ((levels[r] or {}).get("damage") or {}).items():
                merged[key] = {**merged.get(key, {}), **val}
        result = {k: (v.get("formula"), v.get("type") or "") for k, v in merged.items() if v.get("formula")}
        if result:
            variants.append({"label": "", "damage": result})
    else:
        return None

    return {"rank": rank, "variants": variants} if variants else None


def _heightened_note(entry: dict[str, Any]) -> str:
    """A `.chosen`-styled callout with this spell's damage recomputed for
    the rank it's actually prepared at, or "" if nothing could be computed
    (see `_heightened_damage`). Left as a standalone note rather than
    rewritten into the rules prose above, since a base formula like "1d8"
    appears there as ordinary sentence text with no markup to key a
    substitution on, and getting that wrong would silently misstate a
    printed spell's damage."""
    result = _heightened_damage(entry)
    if not result:
        return ""
    lines = []
    for v in result["variants"]:
        dmg = " + ".join(
            f"<strong>{_esc(formula)}</strong> {_esc(typ)}".strip() for formula, typ in v["damage"].values()
        )
        label = _esc(v["label"])
        lines.append(f"{label}: {dmg}" if label else dmg)
    return f'<div class="chosen"><b>Heightened to rank ' f'{result["rank"]}</b> {"; ".join(lines)}</div>'


# A spell's own "Heightened (+1) ..." / "Heightened (5th) ..." paragraph --
# the general scaling rule, not the number to actually use this cast. Dimmed
# rather than removed, since it's still the only source for spells whose
# heightening isn't structured data (see `_heightened_damage`), but it reads
# as reference text you can skip past for a card that also states its
# already-computed total, not something to re-derive at the table under
# pressure -- misreading which of several paragraphs applied to the current
# slot is exactly what caused a wrong heighten call last session.
_HEIGHTEN_PARA_RE = re.compile(r"<p>(\s*<strong>Heightened\b.*?</strong>.*?)</p>", re.S)


def _rules_html(raw: str, spell_rank: int | None = None) -> str:
    """Reduce Foundry's enricher syntax to readable prose, keeping the
    structural HTML (paragraphs, lists, <hr> rule breaks, <strong> labels)
    that the rules text uses to separate degrees of success."""
    s = raw or ""
    s = _HEIGHTEN_PARA_RE.sub(r'<p class="dim">\1</p>', s)
    # A paragraph that is nothing but "Effect: X" / "Spell Effect: X" links a
    # Foundry automation item and means nothing on paper.
    s = re.sub(r"<p>\s*@UUID\[[^\]]+\]\{(?:Spell\s+)?Effect:[^}]*\}\s*</p>", "", s)
    s = re.sub(r"@UUID\[[^\]]+\]\{([^}]*)\}", r'<span class="xref">\1</span>', s)
    s = re.sub(r"@Template\[([^\]]+)\]", _template_text, s)
    # Persistent-damage formulas keyed to spell rank, e.g. Needle Darts'
    # "@Damage[(@item.level)[bleed]]". Resolve when we know the rank.
    if spell_rank is not None:
        s = re.sub(
            r"@Damage\[\(@item\.level\)\[(\w+)\]\]", lambda mo: f"{spell_rank} persistent {mo.group(1)}", s
        )
    s = re.sub(r"@\w+\[[^\]]*\]\{([^}]*)\}", r"\1", s)
    s = re.sub(r"@\w+\[[^\]]*\]", "", s)
    s = _ENRICHER_RE.sub(_enricher_text, s)
    s = re.sub(r'<span class="action-glyph">\s*([123RrFf]+)\s*</span>', lambda mo: _glyph(mo.group(1)), s)
    return s.strip()


# --------------------------------------------------------------------------
# Original inline-SVG ornament. Plain geometric constructions -- nothing here
# is traced from or derived from any publisher's artwork.
# --------------------------------------------------------------------------


def _glyph(spec: str) -> str:
    """Action-cost glyph using Pathfinder2eActions font."""
    spec = str(spec).strip().lower()
    if spec in ("r", "reaction"):
        return '<span class="action-glyph">R</span>'
    if spec in ("f", "free", "0"):
        return '<span class="action-glyph">F</span>'
    if spec.isdigit():
        return f'<span class="action-glyph">{spec}</span>'
    return ""


def _note_html(text: Any) -> str:
    """Format markdown in user-written character notes into HTML.

    Converts bold (**text**), italic (*text*), code (`text`), em-dashes (--),
    action glyph brackets ([1], [1 action], [reaction]), and line breaks,
    while safely escaping raw HTML tags.
    """
    if not text:
        return ""
    s = html.escape(str(text).strip())
    # Inline code: `code`
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    # Bold: **text**
    s = re.sub(r"\*\*(.*?)\*\*", r"<strong>\1</strong>", s)
    # Italic: *text* (avoiding matching inside words or double asterisks)
    s = re.sub(r"(?<!\*)\*(?!\*)(.*?)(?<!\*)\*(?!\*)", r"<em>\1</em>", s)
    # Em-dashes: -- surrounded by spaces or words
    s = re.sub(r"\b--\b| -- ", r" &mdash; ", s)
    # Action glyphs: [1], [2], [3], [1 action], [2 actions], [reaction], [free]
    s = re.sub(
        r"\[([123RrFf])(?:\s+actions?)?\]",
        lambda mo: _glyph(mo.group(1)),
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"\[(reaction|free)\]",
        lambda mo: _glyph(mo.group(1)),
        s,
        flags=re.IGNORECASE,
    )
    # Newlines to line breaks
    s = s.replace("\n\n", "<br><br>").replace("\n", "<br>")
    return s.strip()


_LIST_ITEM_RE = re.compile(r"(\s*)(?:[-*+\u2022]|(\d{1,3})[.)])\s+(?=\S)")


def _prose_html(text: Any) -> str:
    """Longer text of the player's own as paragraphs, headings and lists, with
    its line breaks. What is within a line is `_note_html`'s, which also
    escapes it."""
    parts: list[str] = []
    lines: list[str] = []
    listed = ""  # the kind of list that is open

    def close() -> None:
        nonlocal listed
        if lines:
            body = _note_html("\n".join(lines))
            parts.append(f"<li{indent}>{body}</li>" if listed else f"<p>{body}</p>")
            lines.clear()

    def end_list() -> None:
        nonlocal listed
        close()
        if listed:
            parts.append(f"</{listed}>")
            listed = ""

    indent = ""
    for line in str(text or "").strip().splitlines():
        if item := _LIST_ITEM_RE.match(line):
            kind = "ol" if item[2] else "ul"
            if listed != kind:
                end_list()
                parts.append(f'<ol start="{item[2]}">' if item[2] else "<ul>")
                listed = kind
            close()
            indent = ' class="in"' if len(item[1].expandtabs(4)) > 1 else ""
            lines.append(line[item.end():])
        elif not line.strip():
            close()
        elif heading := re.match(r"#{1,6}\s+(.*?)[\s#]*$", line):
            end_list()
            parts.append(f"<h4>{_note_html(heading[1])}</h4>")
        else:
            # A line under a list's item is part of it, unless a blank one came between.
            if listed and not lines:
                end_list()
            lines.append(line.strip())
    end_list()
    return "".join(parts)


def _cost(spec: Any) -> str:
    """Glyph plus words for an action cost."""
    if spec in (None, "", {}):
        return ""
    s = str(spec).strip()
    if s == "1 to 3":
        return (
            f'{_glyph("1")}<span class="cost-txt" style="margin:0 3px">to</span>'
            f'{_glyph("3")}<span class="cost-txt">1 to 3 actions</span>'
        )
    if s == "1 or 2":
        return (
            f'{_glyph("1")}<span class="cost-txt" style="margin:0 3px">or</span>'
            f'{_glyph("2")}<span class="cost-txt">1 or 2 actions</span>'
        )
    if s.isdigit():
        word = "action" if s == "1" else "actions"
        return f'{_glyph(s)}<span class="cost-txt">{s} {word}</span>'
    if s.lower() in ("reaction", "r"):
        return f'{_glyph("r")}<span class="cost-txt">reaction</span>'
    if s.lower() in ("free", "f", "0"):
        return f'{_glyph("f")}<span class="cost-txt">free action</span>'
    return f'<span class="cost-txt">{html.escape(s)}</span>'


def _cost_glyphs(spec: Any, default: str = "") -> str:
    """An action cost as glyphs alone.

    `_cost` spells the cost out in words as well, which is right for a stat
    block's heading but not for a column standing beside Range and Duration --
    "2 actions" is three times the width of the glyph that says the same
    thing, and the column has a header telling the reader what it is. Costs
    that have no glyph (Vital Beacon's "1 minute") still fall back to text,
    since there is nothing else to draw.
    """
    if spec in (None, "", {}):
        return default
    s = str(spec).strip()
    if s == "1 to 3":
        return f'{_glyph("1")}<span class="cost-txt" style="margin:0 2px">to</span>{_glyph("3")}'
    if s == "1 or 2":
        return f'{_glyph("1")}<span class="cost-txt" style="margin:0 2px">or</span>{_glyph("2")}'
    if s.isdigit():
        return _glyph(s)
    if s.lower() in ("reaction", "r"):
        return _glyph("r")
    if s.lower() in ("free", "f", "0"):
        return _glyph("f")
    return f'<span class="cost-txt">{html.escape(s)}</span>'


# Distances and durations are written out in full in the rules data ("500
# feet", "until the start of your next turn"), which is right in a paragraph
# and far too wide for a column. These abbreviate to what a player reads at a
# glance, and only where the short form is unambiguous -- anything unmatched
# is printed verbatim rather than truncated, since a duration the reader has
# to guess at is worse than a wide one.
_DURATION_SHORT = (
    (re.compile(r"^until the start of your next turn$", re.I), "to your next turn"),
    (re.compile(r"^until the end of your next turn$", re.I), "to end of next turn"),
    (re.compile(r"^until the end of your turn$", re.I), "to end of turn"),
    (re.compile(r"^until your next daily preparations$", re.I), "to daily prep."),
    (re.compile(r"^until the end of the (encounter|combat)$", re.I), "to end of encounter"),
)
_UNIT_SHORT = (
    (re.compile(r"\bminutes?\b", re.I), "min"),
    (re.compile(r"\bhours?\b", re.I), "hr"),
    (re.compile(r"\brounds?\b", re.I), "rnd"),
    (re.compile(r"\bfeet\b|\bfoot\b", re.I), "ft."),
)


def _abbrev(text: str) -> str:
    for pattern, short in _UNIT_SHORT:
        text = pattern.sub(short, text)
    return text


def _spell_range(spell: dict[str, Any]) -> str:
    """The Range column. A spell with no range but an area is centred on the
    caster, so the area is what tells the player how far it reaches; a spell
    with neither reaches only itself and prints an em dash rather than a
    guess at "self"."""
    system = spell.get("system", {}) or {}
    value = str((system.get("range") or {}).get("value") or "").strip()
    if value:
        # The data writes bare words lowercase ("touch", "varies") and
        # distances numerically; a column reads as a list, so give every entry
        # the same initial capital.
        value = _abbrev(value)
        return _esc(value[0].upper() + value[1:])
    area = system.get("area") or {}
    if area.get("value") and area.get("type"):
        return _esc(f'{area["value"]}-ft {area["type"]}')
    return "&mdash;"


def _spell_duration(spell: dict[str, Any]) -> str:
    """The Duration column. An empty duration means instantaneous, which is
    an em dash; a sustained spell is marked as such, because the difference
    between "1 minute" and "sustained up to 1 minute" is an action every
    round."""
    duration = (spell.get("system", {}) or {}).get("duration") or {}
    value = str(duration.get("value") or "").strip()
    for pattern, short in _DURATION_SHORT:
        if pattern.match(value):
            value = short
            break
    else:
        value = _abbrev(value)
    if duration.get("sustained"):
        return f'<span class="sust">sust.</span> {_esc(value)}' if value else "sustained"
    return _esc(value) if value else "&mdash;"


def _spiral(size: int = 22) -> str:
    """A logarithmic spiral from its parametric equation, used as this
    sheet's own section mark."""
    pts = []
    for i in range(141):
        t = i / 140 * (4.2 * math.pi)
        r = 0.55 * math.exp(0.245 * t)
        pts.append(f"{16 + r * math.cos(t):.2f},{16 + r * math.sin(t):.2f}")
    return (
        f'<svg class="spiral" viewBox="0 0 32 32" width="{size}" '
        f'height="{size}" aria-hidden="true"><polyline points="{" ".join(pts)}" '
        f'fill="none" stroke="currentColor" stroke-width="1.05" '
        f'stroke-linecap="round"/></svg>'
    )


def _pips(rank: int) -> str:
    return (
        '<span class="pips">'
        + "".join(f'<span class="pip{" filled" if rank >= i else ""}"></span>' for i in (2, 4, 6, 8))
        + "</span>"
    )


def _circles(n: int, cls: str = "") -> str:
    n = max(0, min(int(n), 24))
    return f'<span class="circles {cls}">' + '<span class="circ"></span>' * n + "</span>"


def _mod(n: int) -> str:
    return f"+{n}" if n >= 0 else str(n)


def _traits(traits, rarity=None) -> str:
    out = []
    if rarity and rarity != "common":
        r_str = html.escape(str(rarity))
        out.append(f'<span class="trait rarity {r_str.lower()}">{r_str}</span>')
    out += [f'<span class="trait">{html.escape(str(t).replace("-", " "))}</span>' for t in traits or []]
    return f'<span class="traits">{"".join(out)}</span>' if out else ""


def _esc(v: Any) -> str:
    return html.escape("" if v is None else str(v))


# --------------------------------------------------------------------------
# Mechanical derivation
# --------------------------------------------------------------------------

# An all-caps opening clause is a marker the character data is tagging the
# entry with -- "CONDITIONAL -- Shield raised (1 action...): AC 19 -> 21" --
# not the feature's name. Matched on shape rather than a list of known words,
# since the marker vocabulary belongs to whoever wrote the character file.
_MARKER_RE = re.compile(r"^[A-Z][A-Z0-9 /&'\-]*$")


def _clip(text: str, limit: int) -> str:
    """Lead clause of a free-text note, trimmed to `limit` characters on a
    word boundary. Character exports write these as full sentences with the
    mechanics after a dash, and only the identifying clause is wanted where
    this is used -- the advancement table's category tags.

    A leading all-caps marker is skipped in favour of the clause after it, so
    four entries tagged CONDITIONAL read as the four features they are rather
    than as the word CONDITIONAL four times. Only then is a trailing ":
    explanation" cut as well: a marker's clause is written "Name: what it
    does", where an untagged entry's own name can itself contain the colon
    ("Divine Font: Heal only"), which is worth keeping whole.
    """
    clauses = [c.strip() for c in re.split(r" -- | — ", text) if c.strip()]
    lead = clauses[0] if clauses else ""
    if len(clauses) > 1 and _MARKER_RE.match(lead) and len(lead) > 2:
        lead = clauses[1].split(":")[0]
    lead = lead.split(" (")[0].strip().rstrip(".")
    if len(lead) <= limit:
        return lead
    cut = lead[:limit].rsplit(" ", 1)[0]
    return f"{cut}…"


def _strip_to_qualifier(recorded: str, resolved: str) -> str:
    """What the character's own spelling of an item adds over the real item
    name -- "Wooden Shield (emblazoned)" against "Wooden Shield" gives
    "emblazoned". Empty when the difference isn't a trailing parenthetical
    (a Tools/Toolkit style rename, say), since there is nothing useful to
    surface in that case."""
    trailing = re.search(r"\(([^)]*)\)\s*$", recorded.strip())
    if not trailing:
        return ""
    base = recorded.strip()[: trailing.start()].strip()
    if base.lower() != resolved.strip().lower():
        return ""
    return trailing.group(1).strip()


def _ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def _sanctification(value: Any) -> str:
    """Foundry stores this as {modal: can|must, what: [holy|unholy]}, or null
    for a deity that grants no sanctification. Wording follows the game's own
    labels ("can choose holy", "must choose unholy")."""
    if not isinstance(value, dict):
        return "none"
    what = [str(w) for w in (value.get("what") or [])]
    if not what:
        return "none"
    modal = "must" if value.get("modal") == "must" else "can"
    return f"{modal} choose {' or '.join(what)}"


def _titles(values: Any, joiner: str = " or ") -> str:
    return joiner.join(str(v).replace("-", " ").title() for v in (values or []))


def _deity_info(character: dict[str, Any], lib: _Library) -> dict[str, Any]:
    """Resolve the character's deity and flatten its mechanics into printable
    label/value pairs.

    Three outcomes, deliberately distinguished: `none` when the character
    follows no deity (the export's own placeholder counts), `resolved` when the
    name matches the rules data, and `unrecognized` when a name is recorded but
    isn't in the database -- a home-game or non-standard pantheon, which is not
    an error in the character data and so is never reported as `unresolved`.
    """
    recorded = str(character.get("deity") or "").strip()
    if recorded.lower() in _NO_DEITY:
        return {"recorded": recorded, "status": "none", "entry": None, "facts": []}

    entry = lib.get(recorded, "deity", quiet=True)
    if entry is None:
        return {"recorded": recorded, "status": "unrecognized", "entry": None, "facts": []}

    s = entry["system"]
    facts: list[tuple[str, str]] = []

    category = str(s.get("category") or "deity")
    if category != "deity":
        # A pantheon, covenant or philosophy can be followed in place of a
        # single deity, and often leaves the deity-only fields empty.
        facts.append(("Followed as", category.title()))

    font = [str(f).title() for f in (s.get("font") or [])]
    if font:
        facts.append(("Divine Font", " or ".join(sorted(font, reverse=True))))
    facts.append(("Divine Sanctification", _sanctification(s.get("sanctification"))))
    if s.get("skill"):
        facts.append(("Divine Skill", _titles(s["skill"])))
    if s.get("weapons"):
        facts.append(("Favored Weapon", _titles(s["weapons"])))

    domains = s.get("domains") or {}
    if domains.get("primary"):
        facts.append(("Domains", _titles(domains["primary"], ", ")))
    if domains.get("alternate"):
        facts.append(("Alternate Domains", _titles(domains["alternate"], ", ")))
    if s.get("attribute"):
        # Only reachable through the Raised by Belief background, per the
        # game's own hint text for this field -- labelled so it isn't mistaken
        # for a cleric's key attribute.
        facts.append(("Divine Attribute", " or ".join(str(a).upper() for a in s["attribute"])))

    spells = s.get("spells") or {}
    if isinstance(spells, dict) and spells:
        parts = []
        for rank, uuid in sorted(spells.items(), key=lambda kv: int(kv[0])):
            spell = lib.by_id(str(uuid).rsplit(".", 1)[-1])
            parts.append(f"{_ordinal(int(rank))} {spell['name'] if spell else '?'}")
        # Plain separator, not an HTML entity: `facts` is returned to the
        # caller as data as well as being rendered into the page.
        facts.append(("Cleric Spells", ", ".join(parts)))

    return {
        "recorded": recorded,
        "status": "resolved",
        "entry": entry,
        "facts": facts,
        "category": category,
        # Slugs, for matching a carried weapon against the favored one --
        # Deadly Simplicity turns on exactly that comparison.
        "favored_weapons": [str(w).lower() for w in (s.get("weapons") or [])],
    }


# A reinforcing rune states its own increments and caps in its description
# ("Hardness increases by 3, it gains an additional 44 Hit Points, and its BT
# increases by 22 (maximum 8 Hardness, 64 HP, and 32 BT)"). Parsing that beats
# hardcoding a table: the numbers stay correct through errata, and they are not
# available in structured form -- the rune items carry no `hardness` field and
# no rule elements at all.
_REINFORCING_RE = re.compile(
    r"Hardness increases by (\d+).*?additional (\d+) Hit Points.*?"
    r"BT increases by (\d+).*?maximum (\d+) Hardness, (\d+) HP, and (\d+) BT",
    re.IGNORECASE | re.DOTALL,
)


def _reinforcing_bonus(entry: dict[str, Any]) -> dict[str, int] | None:
    text = re.sub(r"<[^>]+>", " ", entry.get("desc_html") or "")
    match = _REINFORCING_RE.search(re.sub(r"\s+", " ", text))
    if not match:
        return None
    hard, hp, bt, max_hard, max_hp, max_bt = (int(g) for g in match.groups())
    return {
        "hardness": hard,
        "hp": hp,
        "bt": bt,
        "max_hardness": max_hard,
        "max_hp": max_hp,
        "max_bt": max_bt,
    }


# Base shields whose circumstance bonus Take Cover increases while they are
# raised, and to what: "When you have a tower shield raised, you can use the
# Take Cover action to increase the circumstance bonus to AC to +4" (Player Core
# pg. 274, AoN Rules.aspx?ID=2180). A table because the data has no field for it
# and Fortress Shield's text gives no number. These are the only two base shields
# AoN lists with a second AC bonus (Shields.aspx, "2 (+4)" and "3 (+4)"); a
# specific magic shield is covered through its `baseItem`.
_TAKE_COVER_AC = {"tower-shield": 4, "fortress-shield": 4}


def _shield_stats(character: dict[str, Any], lib: _Library) -> dict[str, Any] | None:
    """The shield marked `worn`, or else the first item in the character's gear
    that resolves to a shield, with any etched runes applied.

    Shields live in different lists depending on which exporter produced the
    file -- Pathbuilder's own `armor` list, or the loose `equipment` list -- so
    both are searched.

    Hardness, HP and Broken Threshold are the item's own values plus permanent
    equipment upgrades: a stronger base shield resolves as its own entry
    (Sturdy Shield, Broadleaf Shield (Greater)), and a reinforcing rune is
    applied here, whether recorded on the shield or its own: the rules data has
    a "minor reinforcing wooden shield" with a plain wooden shield's values. Bonuses from spells, feats and
    other effects are deliberately *not* included -- a status bonus such as
    Emblazon Armament's +1 Hardness may not be active when the sheet is used,
    so printing it would overstate what the shield reliably blocks. Note that
    a shield recorded as a bare ``[name, quantity]`` pair has nowhere to carry
    runes; only a dict-shaped record can.
    """
    candidates: list[tuple[str, list[str], bool]] = []

    def runes_of(item: dict[str, Any]) -> list[str]:
        return [str(r) for r in (item.get("runes") or []) if r]

    for item in character.get("armor", []) or []:
        if isinstance(item, dict) and item.get("name"):
            candidates.append((item["name"], runes_of(item), bool(item.get("worn"))))
    for item in character.get("equipment", []) or []:
        if isinstance(item, (list, tuple)) and item:
            candidates.append((str(item[0]), [], False))
        elif isinstance(item, dict) and item.get("name"):
            candidates.append((item["name"], runes_of(item), bool(item.get("worn"))))

    for name, rune_names, _ in sorted(candidates, key=lambda row: not row[2]):
        entry = lib.get(name, "item")
        if not entry or entry["type"] != "shield":
            continue
        sysd = entry["system"]
        hardness = sysd.get("hardness") or 0
        hp = (sysd.get("hp") or {}).get("max") or 0
        bt = hp // 2
        applied: list[str] = []

        # A shield takes one reinforcing rune; if several are recorded, or a
        # recorded one replaces its own, the strongest wins rather than stacking.
        own = m.built_in_rune(sysd, "reinforcing")
        if own:
            rune_names = [*rune_names, m.fundamental_rune("reinforcing", own)]
        best, best_rune = None, None
        for rune_name in rune_names:
            rune = _resolve_rune_entry(lib, rune_name)
            bonus = _reinforcing_bonus(rune) if rune else None
            if bonus and (best is None or bonus["max_hardness"] > best["max_hardness"]):
                best, best_rune = bonus, rune["name"]
        if best:
            # The maximum limits what the rune adds; a shield already past it
            # keeps what it has.
            hardness = max(hardness, min(hardness + best["hardness"], best["max_hardness"]))
            hp = max(hp, min(hp + best["hp"], best["max_hp"]))
            bt = max(bt, min(bt + best["bt"], best["max_bt"]))
            applied.append(best_rune)

        return {
            # The resolved item's name, not the one recorded on the character.
            # A player's annotation ("Wooden Shield (emblazoned)") would imply a
            # conditional effect is active in a block that deliberately reports
            # only the shield's permanent values. A qualifier that is genuinely
            # part of an item's name survives, because such an item resolves to
            # it exactly -- "Sturdy Shield (Minor)" stays as it is.
            "display_name": entry["name"],
            "ac_bonus": sysd.get("acBonus") or 0,
            "cover_ac_bonus": _TAKE_COVER_AC.get(sysd.get("baseItem") or ""),
            "hardness": hardness,
            "hp": hp,
            "broken_threshold": bt,
            "runes": applied,
        }
    return None


def _strikes(
    character: dict[str, Any],
    abilities: dict[str, int],
    prof_level: int | None,
    prof: dict[str, Any],
    lib: _Library,
    deity: dict[str, Any] | None = None,
    ranks: dict[str, int] | None = None,
    untrained: int = 0,
) -> tuple[list[dict], list[str]]:
    """The rows of the Strikes table, one for each of `strikes.derive`, which
    has the numbers and says what the arguments are, and warnings about them."""
    found = strikes.derive(
        lib._conn, character, abilities=abilities, prof_level=prof_level, proficiencies=prof, ranks=ranks,
        untrained=untrained, favored=(deity or {}).get("favored_weapons"),
    )
    rows: list[dict] = []
    warnings: list[str] = []
    for strike in found.rows:
        weapon = strike.weapon
        # For the credits, and for the report of names that match nothing.
        if strike.recorded:
            lib.get(weapon["name"].removesuffix(strikes.MELEE_USAGE), "item")
        display = "" if strike.thrown else str(weapon.get("display") or "")
        # A display string that names a different die than the one printed,
        # after whatever steps it up, means the two have drifted apart.
        conflict = _display_die_conflict(display, strike.die, weapon["name"]) if strike.die else None
        if conflict:
            base = (strike.system.get("damage") or {}).get("die")
            warnings.append(
                f"{weapon['name']}: printing {strike.die} damage"
                + (f" ({strike.stepped_by} applied to the base {base})" if strike.stepped_by else " from the character data")
                + f", but its note names {conflict}. Check this one."
            )
        fixed = [f"+{strike.potency} potency"] if strike.potency else []
        if strike.striking:
            fixed.append(m.rune_label("striking", strike.striking))
        rows.append({
            "name": strike.name,
            "qty": weapon.get("qty") or 1,
            "attack": strike.attack,
            "damage": strike.damage,
            "attack_from": strike.report()["attack_from"],
            "damage_from": strike.report()["damage_from"],
            # "P", but "fire" for an unarmed attack that burns.
            "type": letter if (letter := (weapon.get("damageType") or "").upper()[:1]) in strikes.TYPE_BY_LETTER
            or strike.recorded else strike.damage_type,
            # Finesse governs a melee attack; it has no bearing on a throw.
            "traits": [t for t in strike.traits if not (strike.thrown and t == "finesse")],
            "agile": any(t.startswith("agile") for t in strike.traits),
            "display": display,
            "category": strike.category,
            "rank": strike.rank,
            "stepped_by": strike.stepped_by,
            "note": strike.note,
            "ordinary": strike.ordinary,
            "rune_labels": _rune_labels(lib, fixed, _property_runes(strike.runed), strike.system),
        })
    return rows, warnings


def _lore_entries(character: dict[str, Any]) -> list[tuple[str, int]]:
    """A character's Lore skills as (printable label, rank)."""
    out = []
    for lore in character.get("lores", []) or []:
        if not (isinstance(lore, (list, tuple)) and lore):
            continue
        rank = int(lore[1]) if len(lore) > 1 and lore[1] else 0
        out.append((m.lore_label(lore[0]), rank))
    return out


def _assurance_skills(character: dict[str, Any]) -> set[str]:
    """Lowercased skill/Lore names this character has taken Assurance for,
    parsed from the feats array. Handles both this project's own
    "Assurance (Skill)" naming convention and Pathbuilder's raw export
    convention -- name literally "Assurance", the chosen skill in the
    separate note/choice field -- since a repeatable feat like this shows
    up both ways in a Pathbuilder build (see `passive_traits.name_variants`, which
    handles the same split for database lookups)."""

    def printed(skill: str) -> str:
        """As the skills table names it, if it says it is a Lore."""
        return (m.lore_label(skill) if "lore" in skill.lower() else m.correct_lore_spelling(skill)).strip().lower()

    out: set[str] = set()
    for feat in character.get("feats", []) or []:
        if not (isinstance(feat, (list, tuple)) and feat):
            continue
        name = str(feat[0]).strip()
        if not name.lower().startswith("assurance"):
            continue
        paren = re.match(r"assurance\s*\(([^)]+)\)\s*$", name, re.IGNORECASE)
        if paren:
            out.add(printed(paren.group(1)))
            continue
        note = str(feat[1]).strip() if len(feat) > 1 and feat[1] else ""
        if note:
            out.add(printed(note))
    return out


def _skill_rows(
    character: dict[str, Any],
    prof_level: int | None,
    derived: dict[str, Any],
    hidden_lores: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """The page-1 skills table: every skill the character has permanently,
    with its rank and total. `derived` is what `calculate_derived_stats` gives.

    `hidden_lores` names Lores the character only holds while something
    temporary is in force -- an animist's apparition Lores, which arrive with
    the morning's attunement and leave with it. Those are dropped here and
    printed in the apparition block on the spellcasting page instead, beside
    the attunement that grants them, so that this table means one thing:
    training the character always has.
    """
    prof = character.get("proficiencies", {}) or {}
    assurance = _assurance_skills(character)
    untrained = derived.get("untrained_proficiency", {}).get("value", 0)
    used = derived.get("skill_attributes", {})

    def _assurance_value(name: str, rank: int) -> int | None:
        # A repeatable feat like Assurance can be recorded either against
        # the bare skill name ("Medicine") or, for a Lore, with or without
        # the "Lore" suffix ("Underworld" vs "Underworld Lore") -- check
        # both forms rather than silently missing the trained-skill match.
        low = name.lower()
        if low in assurance or low.removesuffix(" lore") in assurance:
            return 10 + m.proficiency_bonus(rank, prof_level, untrained)
        return None

    rows = []
    for skill, key in sorted(_CORE_SKILLS.items()):
        rank = prof.get(skill, 0) or 0
        row = {
            "name": skill.title(),
            "key": _ABILITY_NAMES[used.get(skill, {}).get("attribute", key)][1],
            "rank": rank,
            "total": derived["skills"][skill],
        }
        assurance_val = _assurance_value(row["name"], rank)
        if assurance_val is not None:
            row["assurance"] = assurance_val
        rows.append(row)
    for label, rank in _lore_entries(character):
        if label.lower() in hidden_lores:
            continue
        row = {
            "name": label,
            "key": _ABILITY_NAMES[used.get(label, {}).get("attribute", "int")][1],
            "rank": rank,
            "total": derived["lores"][label],
        }
        assurance_val = _assurance_value(label, rank)
        if assurance_val is not None:
            row["assurance"] = assurance_val
        rows.append(row)
    return rows


def _permanent_lores(character: dict[str, Any], conn) -> set[str]:
    """Lores the character is trained in for keeps, as lowercased labels.

    Only consulted to settle a collision: a Lore that an apparition grants is
    dropped from the skills table, and this is what stops that dropping a Lore
    the character would still have with every apparition dismissed. Confirmed
    live -- a Field Medic background trains Warfare Lore, and an apparition
    granting Warfare Lore must not take the background's training off the
    sheet with it.

    Sources read: the background's own text ("You're trained in the Medicine
    skill and the Warfare Lore skill"), and the topic recorded against any
    feat whose text mentions a Lore (Additional Lore stores its choice as a
    bare topic, "Warfare", the same way Specialty Crafting stores
    "Stonemasonry"). Anything a homebrew route grants is not visible here, so
    this errs towards keeping rather than hiding.
    """
    found: set[str] = set()

    def plain(html_text: str) -> str:
        text = re.sub(r"@UUID\[[^\]]*\]\{([^}]*)\}", r"\1", re.sub(r"<[^>]+>", " ", html_text or ""))
        return re.sub(r"\s+", " ", text)

    background = str(character.get("background") or "").strip()
    if background:
        row = conn.execute(
            "SELECT description FROM entries WHERE name = ? COLLATE NOCASE " "AND pack = 'backgrounds'",
            (background,),
        ).fetchone()
        if row is not None:
            found.update(f"{lore} lore".lower() for lore in _LORE_RE.findall(plain(row["description"])))

    for feat in character.get("feats", []) or []:
        if not (isinstance(feat, (list, tuple)) and len(feat) > 1 and feat[1]):
            continue
        row = conn.execute(
            "SELECT description FROM entries WHERE name = ? COLLATE NOCASE " "AND pack = 'feats'",
            (str(feat[0]),),
        ).fetchone()
        if row is None or "lore" not in plain(row["description"]).lower():
            continue
        found.add(m.lore_label(feat[1]).lower())
    return found


def _skill_actions(character: dict[str, Any], lib: _Library, conn) -> list[dict[str, Any]]:
    """The skill actions this character's training unlocks, from the ingested
    `skill_actions` table.

    Trained-gated actions only. Anyone can attempt Balance, Climb or
    Demoralize without a day's training in the skill, so printing those would
    be reprinting the basic rules rather than telling the player anything
    about *this* character; what's worth having at the table is the set that
    was closed to them until they trained the skill. Skills at expert and
    above unlock nothing further -- the source table has two columns, not a
    rank ladder -- so trained is the only threshold there is to apply.

    Downtime actions are left out on top of that, on the same
    what-is-this-page-for reasoning rather than as a rules judgement: Craft,
    Earn Income, Create Forgery and Treat Disease happen between sessions
    with the rules to hand, and their text is long out of proportion to that
    (Earn Income alone carries the whole Income Earned table, a printed page
    on its own). They stay one `rules_get_entry` away.

    An action reachable through more than one of the character's skills
    (Learn a Spell, via both Arcana and Religion) appears once, credited to
    every skill of theirs that grants it.
    """
    prof = character.get("proficiencies", {}) or {}
    # skill key in the rules data -> how to name it on this character's sheet
    granting: dict[str, list[str]] = {}
    for skill in sorted(_CORE_SKILLS):
        if (prof.get(skill) or 0) >= 2:
            granting[skill] = [skill.title()]
    # Every Lore is a separate skill with its own rank, but the rules data has
    # a single generic "Lore" row standing for all of them -- so any one
    # trained Lore unlocks that row, credited to the Lores actually trained.
    trained_lores = [label for label, rank in _lore_entries(character) if rank >= 2]
    if trained_lores:
        granting["lore"] = trained_lores
    if not granting:
        return []

    # The downtime exclusion is applied here rather than after hydrating each
    # entry, so a dropped action never reaches `lib.used` -- that list is what
    # the attribution page credits, and it has to name only sourcebooks the
    # sheet actually quotes.
    placeholders = ",".join("?" for _ in granting)
    rows = conn.execute(
        f"SELECT sa.action_id, sa.skill FROM skill_actions sa "
        f"JOIN entries e ON e.id = sa.action_id "
        f"WHERE sa.min_proficiency = 'trained' AND sa.skill IN ({placeholders}) "
        f"AND e.traits NOT LIKE '%\"downtime\"%'",
        tuple(granting),
    ).fetchall()

    by_action: dict[str, list[str]] = {}
    for row in rows:
        by_action.setdefault(row["action_id"], []).extend(granting[row["skill"]])
    actions = []
    for action_id, skills in by_action.items():
        entry = lib.by_id(action_id)
        if entry is None:
            continue
        actions.append({**entry, "skills": sorted(set(skills))})
    actions.sort(key=lambda a: a["name"])
    return actions


def _spellcasting(character: dict[str, Any], level: int, lib: _Library) -> list[dict[str, Any]]:
    """One block per spellcasting entry on the character, with each spell's
    full rules text resolved. Reads Pathbuilder's `spellCasters` shape, plus
    a synthesized block per statistic in its `focus` shape (see
    `casting.focus_groups`), all drawing on the one focus pool."""
    blocks = []
    max_rank = min((level + 1) // 2, 10)
    casters = [c for c in character.get("spellCasters", []) or [] if isinstance(c, dict)]
    slots = [caster.get("perDay") or [] for caster in casters]
    replayed = "_derivation" in character
    archetype = class_archetypes.recorded(lib._conn, character)
    flexible = archetype is not None and archetype.slug == "flexible-spell-preparation"
    slug = str(character.get("class") or "").lower().replace(" ", "-")
    slotted = [c for c in casters if not c.get("innate")]
    own = next((c for c in slotted if slug in str(c.get("name")).lower()), slotted[0] if slotted else None)
    if replayed:
        # Replay leaves the slots out. An innate spell has none.
        slots = [
            [] if caster.get("innate") else found
            for caster, found in zip(casters, spell_capacity.per_day(lib._conn, character, slug), strict=True)
        ]
    for caster, per_day in zip(casters, slots, strict=True):
        ranks = []
        kind = (caster.get("spellcastingType") or "").title()
        recorded: dict[int, list[Any]] = {}
        for entry in caster.get("spells", []) or []:
            recorded.setdefault(int(entry.get("spellLevel", 0) or 0), []).extend(entry.get("list") or [])
        # "You can cast any of the spells in your collection by using a spell
        # slot of an appropriate level", so also of a rank without spells.
        collection = flexible and caster is own
        if collection:
            recorded = {**{rank: [] for rank, n in enumerate(per_day) if n and rank}, **recorded}
        for rank, listed in recorded.items():
            names = [str(n) for n in listed]
            count = per_day[rank] if rank < len(per_day) else None
            if replayed and count and kind == "Prepared" and not collection:
                count = max(count, len(names))  # a font's slots may be recorded among the class's
            resolved = []
            for name in names:
                found = lib.get(name, "spell")
                if found:
                    # A cantrip is always heightened to the caster's own
                    # highest rank, which is what rank-scaled formulas in its
                    # text should resolve against.
                    found = {**found, "effective_rank": max_rank if rank == 0 else rank}
                    resolved.append(found)
            ranks.append(
                {
                    "rank": rank,
                    "slots": count,
                    "spells": resolved,
                }
            )
        tradition, ability, proficiency = casting.caster_statistic({**character, "level": level}, caster)
        blocks.append(
            {
                "name": caster.get("name") or "Spellcasting",
                "tradition": tradition.title(),
                "kind": kind,
                "collection": collection,
                "ability": ability or "",
                "proficiency": proficiency,
                "ranks": sorted(ranks, key=lambda r: r["rank"]),
                "book": [(b["spellLevel"], b["list"]) for b in caster.get("spellbook") or [] if b["list"]],
                "book_label": "Known to the familiar" if slug == "witch" and caster is own else "Spellbook",
                "focus_points": None,
            }
        )

    shared = False
    for group in casting.focus_groups({**character, "level": level}):
        # (name, at_will). Composition cantrips and other focus *cantrips*
        # cost no Focus Point -- "Composition cantrips are special composition
        # spells that don't cost Focus Points, so you can use them as often as
        # you like" -- so they must not be shown drawing on the pool.
        names = [(n, True) for n in group["cantrips"]] + [(n, False) for n in group["spells"]]
        resolved = []
        for name, at_will in names:
            found = lib.get(name, "spell")
            if found:
                resolved.append({**found, "effective_rank": max_rank, "at_will": at_will})
        if resolved:
            blocks.append(
                {
                    "name": "Focus Spells",
                    "tradition": group["tradition"].title(),
                    "kind": "Focus",
                    "ability": group["ability"] or "",
                    "proficiency": group["proficiency"],
                    "ranks": [{"rank": max_rank, "slots": None, "spells": resolved}],
                    "focus_points": character.get("focusPoints") or 0,
                    "pool_shown": shared,
                }
            )
            shared = shared or any(not s["at_will"] for s in resolved)
    return blocks


# --------------------------------------------------------------------------
# Stylesheet
# --------------------------------------------------------------------------


def _get_actions_font(conn) -> str | None:
    """Load the base64 WOFF2 action font from the meta table if available."""
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'actions_font_woff2_b64'").fetchone()
        return str(row[0]) if row and row[0] else None
    except Exception:
        return None


def _stylesheet(paper: str, actions_font_b64: str | None = None) -> str:
    faces = "".join(
        "@font-face{font-family:'%s';font-style:%s;font-weight:100 900;"
        "font-display:swap;src:url(data:font/woff2;base64,%s) format('woff2');}" % (family, style, b64)
        for family, style, b64 in FACES.values()
    )
    if actions_font_b64:
        faces += (
            "@font-face{font-family:'Pathfinder2eActions';font-style:normal;font-weight:normal;"
            f"font-display:swap;src:url(data:font/woff2;base64,{actions_font_b64}) format('woff2');}}"
        )
    return faces + r"""
:root{
  --ink:#201d24; --ink-soft:#4a4550; --muted:#736c78; --faint:#9a939f;
  --paper:#fffefb; --rule:#c9c2b8; --hair:#e2ddd4;
  --accent:#4d3f6d; --accent-soft:#efecf5; --accent-line:#b3a9c9;
  --warm:#f7f4ee; --hp:#8c3a3a; --hp-soft:#f6ecec;
}
*{box-sizing:border-box;}
html{-webkit-text-size-adjust:100%;}
body{margin:0;background:#e8e6e1;color:var(--ink);
  font-family:'SheetSerif',Georgia,serif;font-size:10pt;line-height:1.42;
  font-variant-numeric:tabular-nums;}
.sheet{max-width:8.5in;margin:0 auto;padding:16px 8px 48px;}
.page{background:var(--paper);padding:0.34in 0.4in 0.4in;
  box-shadow:0 2px 14px rgba(0,0,0,.16);margin:0 auto 22px;min-height:10.2in;}
.page ~ .page{break-before:page;}  /* ~ because a caller's own style element can sit between two */
.lbl{font-family:'SheetSans',Helvetica,Arial,sans-serif;font-weight:650;
  font-size:5.9pt;letter-spacing:.085em;text-transform:uppercase;
  color:var(--muted);line-height:1.2;}
h1,h2,h3,h4{margin:0;font-weight:640;}
.xref{font-style:italic;}
.sec{display:flex;align-items:center;gap:9px;margin:0 0 9px;
  border-bottom:1.4px solid var(--accent);padding-bottom:4px;
  break-after:avoid;break-inside:avoid;}
.sec .spiral{color:var(--accent-line);flex:none;}
.sec h2{font-size:12.5pt;letter-spacing:.045em;text-transform:uppercase;
  color:var(--accent);font-weight:700;}
.sec .sec-note{margin-left:auto;font-family:'SheetSans',sans-serif;
  font-size:6.6pt;letter-spacing:.05em;text-transform:uppercase;
  color:var(--muted);text-align:right;line-height:1.3;}
/* Deliberately `div.sub`, not `.sub`. The slot table's spell rows are
   `<tr class="sub">` -- meaning "subordinate to the group header above",
   nothing to do with a section sub-heading -- and a bare `.sub` selector
   caught them too, setting every prepared spell name in uppercase accent
   caps. That erased the one distinction the table is built on: the group
   header says "here is a resource", the rows beneath say "here is a spell".
   It also uppercased the Range and Duration columns. */
div.sub{font-family:'SheetSans',sans-serif;font-weight:650;font-size:7.2pt;
  letter-spacing:.1em;text-transform:uppercase;color:var(--accent);
  margin:13px 0 6px;break-after:avoid;column-break-after:avoid;column-span:all;}
div.sub:first-child{margin-top:0;}
.action-glyph{font-family:'Pathfinder2eActions',sans-serif;font-weight:normal;font-style:normal;
  font-size:1.15em;line-height:1;vertical-align:0;display:inline-block;margin-right:2px;
  color:var(--accent);}
.glyph{width:.72em;height:.72em;vertical-align:-.02em;margin-right:1.5px;
  color:var(--accent);}
.cost-txt{font-family:'SheetSans',sans-serif;font-size:6.6pt;font-weight:650;
  letter-spacing:.06em;text-transform:uppercase;color:var(--muted);margin-left:3px;}
.pips{display:inline-flex;gap:1.6px;vertical-align:middle;}
.pip{width:5.4px;height:5.4px;border:.8px solid var(--accent-line);
  display:inline-block;}
.pip.filled{background:var(--accent);border-color:var(--accent);}
.circles{display:inline-flex;gap:3px;flex-wrap:wrap;vertical-align:middle;}
.circ{width:8.5px;height:8.5px;border:1px solid var(--rule);border-radius:50%;
  display:inline-block;}
.circles.hp .circ{border-color:#c9a3a3;}
.traits{display:inline-flex;flex-wrap:wrap;gap:3px;vertical-align:middle;}
.trait{font-family:'SheetSans',sans-serif;font-size:5.9pt;font-weight:650;
  letter-spacing:.06em;text-transform:uppercase;border:.7px solid var(--accent-line);
  color:var(--accent);padding:1.2px 4px;
  border-radius:1px;white-space:nowrap;}
.trait.rarity{border-color:#c3ab84;color:#7a5c26;}

/* ---- page 1 ---- */
.nameplate{display:flex;align-items:flex-end;gap:12px;
  border-bottom:2.2px solid var(--ink);padding-bottom:5px;}
.nameplate .spiral{color:var(--accent);flex:none;margin-bottom:1px;}
/* Height-only sizing with automatic width: proportional scaling, which the
   Community Use Policy permits. No filter, opacity or blend mode is applied --
   altering a logo's colour or proportions is not allowed. */
/* Height is normally set inline, computed from the file's own ink bounds; this
   is the fallback for formats whose transparency can't be measured (SVG, JPEG).
   Height-only sizing keeps the artwork's proportions, which the Community Use
   Policy requires. */
.nameplate .logo{height:34px;width:auto;flex:none;max-width:34%;
  object-fit:contain;}
.nameplate h1{font-size:23pt;line-height:.98;font-weight:700;}
.nameplate .cls{margin-left:auto;text-align:right;font-size:11pt;
  font-weight:640;color:var(--accent);line-height:1.15;}
.nameplate .cls small{display:block;font-family:'SheetSans',sans-serif;
  font-size:6.4pt;font-weight:650;letter-spacing:.09em;text-transform:uppercase;
  color:var(--muted);margin-top:2px;}
.identity{display:grid;grid-template-columns:repeat(6,1fr);
  margin-bottom:8px;}
/* One more column, PFS characters only -- see .identity's Faction field. */
.identity.pfs{grid-template-columns:repeat(7,1fr);}
.identity .f{padding:4px 8px 5px 0;}
.identity .v{font-size:8.6pt;font-weight:620;line-height:1.25;margin-top:1px;}
.identity .v.sm{font-size:7.4pt;font-weight:600;}

/* Two-column layout for Page 1 */
.page[data-sec="core"]{max-height:__SCREEN__in;overflow:hidden;padding:0.3in 0.35in;}
/* More than a sheet of paper holds, so it takes two: see `_fit_pages`. Its
   three classes outrank the height for print below. */
.page.long[data-sec="core"]{max-height:none;overflow:visible;}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:14px;align-items:start;}
.col{padding:0;}

.portrait-box{
  border:0;
  background:transparent;
  padding:0;
  margin-bottom:7px;
  text-align:center;
  display:flex;
  justify-content:center;
  align-items:flex-start;
}
.portrait{
  width:100%;
  aspect-ratio:9 / 16;
  max-height:6.8in;
  object-fit:contain;
  object-position:top center;
  display:block;
  border:0;
}
.block{margin-bottom:7px;}
.block-hd{font-family:'SheetSans',sans-serif;font-weight:700;font-size:6.4pt;
  letter-spacing:.11em;text-transform:uppercase;color:var(--ink);
  border-bottom:1.2px solid var(--ink);padding-bottom:2px;margin-bottom:4px;
  display:flex;align-items:baseline;gap:6px;}
.block-hd .hint{margin-left:auto;font-weight:650;font-size:5.5pt;
  letter-spacing:.055em;color:var(--faint);text-transform:uppercase;}
.abils{display:grid;grid-template-columns:repeat(6,1fr);gap:3px;}
.abil{border:1px solid var(--rule);padding:2px 3px 3px;background:var(--warm);text-align:center;}
.abil .k{font-family:'SheetSans',sans-serif;font-weight:700;font-size:6.2pt;
  letter-spacing:.06em;color:var(--muted);text-transform:uppercase;}
.abil .m{font-size:12pt;font-weight:700;line-height:1;color:var(--ink);
  text-align:center;margin-top:1px;}
.sk-grid{display:grid;grid-template-columns:1fr 1fr;column-gap:8px;}
table.sk{width:100%;border-collapse:collapse;}
/* The skills table is the tallest fixed block on page 1 and grows with every
   Lore the character has, so its row padding is the lever that keeps a
   many-Lore build on one sheet. */
table.sk td{padding:.8px 0;border-bottom:.6px dotted var(--hair);
  vertical-align:middle;}
table.sk tr:last-child td{border-bottom:0;}
table.sk .n{font-size:7.6pt;font-weight:600;}
table.sk .n.untr{color:var(--muted);font-weight:400;}
table.sk .ka{font-family:'SheetSans',sans-serif;font-size:5.4pt;font-weight:650;
  color:var(--faint);letter-spacing:.05em;padding-left:3px;}
table.sk .p{text-align:right;padding-right:3px;white-space:nowrap;}
table.sk .t{text-align:right;font-size:8.4pt;font-weight:700;width:22px;}
table.sk .t.untr{font-weight:500;color:var(--muted);}
table.sk td.noline{border-bottom:0;padding-bottom:0;}
table.sk tr.sk-assure td{padding-top:0;padding-bottom:.8px;}
table.sk tr.sk-assure .n{font-size:5.8pt;font-weight:500;font-style:italic;
  color:var(--muted);padding-left:5px;}
table.sk tr.sk-assure .ka{font-size:4.8pt;}
table.sk tr.sk-assure .t{font-size:7pt;font-weight:600;color:var(--muted);}
.sk-foot{font-size:6.4pt;color:var(--muted);margin-top:4px;line-height:1.35;}
.tile{border:1.4px solid var(--ink);display:flex;align-items:stretch;
  background:var(--warm);margin-bottom:6px;}
.tile .big{min-width:52px;padding:5px 4px 4px;text-align:center;
  border-right:1.4px solid var(--ink);display:flex;flex-direction:column;
  justify-content:center;}
.tile .big .n{font-size:21pt;font-weight:700;line-height:.95;}
.tile .big .k{font-family:'SheetSans',sans-serif;font-weight:700;font-size:5.9pt;
  letter-spacing:.1em;text-transform:uppercase;color:var(--muted);margin-top:1px;}
.tile .body{padding:4px 7px;flex:1;font-size:7.2pt;line-height:1.4;
  color:var(--ink-soft);}
.tile .body b{font-weight:650;color:var(--ink);}
/* The item is named above its own stat block, so a reader meets the thing
   before its numbers. */
.itemcap{font-size:7.5pt;font-weight:640;line-height:1.3;margin-bottom:2px;
  color:var(--ink);}
.itemcap .capmeta{font-weight:400;font-size:7pt;color:var(--muted);}
/* Deliberately its own class, not `.meta`: that name is the spell card's
   metadata strip, which carries a tinted background, padding and borders --
   inherited here it boxed the armour details and shrank their numbers to
   uppercase labels. */
.itemcap .capmeta b{font-family:'SheetSerif',Georgia,serif;font-size:7pt;
  font-weight:700;letter-spacing:0;text-transform:none;color:var(--ink-soft);}
.tile + .itemcap,.writerow + .itemcap{margin-top:6px;}

/* Labelled two-column stat grid inside a tile: the defence values that always
   exist, each pinned to its own label, instead of a sentence that wraps
   unpredictably in a narrow column. */
.tile .grid2{display:grid;grid-template-columns:1fr 1fr;column-gap:9px;
  padding:3.5px 7px;flex:1;align-content:center;}
.mstat{display:flex;align-items:baseline;gap:4px;padding:1.2px 0;
  border-bottom:.6px dotted var(--hair);}
.mstat .k{font-family:'SheetSans',sans-serif;font-size:5.3pt;font-weight:700;
  letter-spacing:.06em;text-transform:uppercase;color:var(--muted);
  white-space:nowrap;}
.mstat .v{font-size:8.2pt;font-weight:700;margin-left:auto;}

/* A labelled box to write a changing value into (shield HP mid-combat). */
.writerow{display:flex;align-items:stretch;border:1.4px solid var(--rule);
  margin-top:5px;}
.writerow .k{font-family:'SheetSans',sans-serif;font-size:5.5pt;font-weight:700;
  letter-spacing:.085em;text-transform:uppercase;color:var(--muted);
  padding:4px 7px;background:var(--warm);display:flex;align-items:center;
  border-right:1.4px solid var(--rule);white-space:nowrap;}
.writerow .box{flex:1;min-height:24px;background:var(--paper);}

/* Hit points as three equal boxes: the derived maximum printed, and two left
   open. The earlier ruled blanks were a few millimetres wide -- not enough to
   write a three-digit number into mid-session, which is the one number on the
   sheet that changes constantly. Labels sit under each box so the writing area
   stays clear. */
.hpboxes{display:grid;grid-template-columns:1fr 1fr 1fr;gap:5px;}
.hpbox{border:1.4px solid var(--hp);background:var(--hp-soft);
  display:flex;flex-direction:column;align-items:center;
  padding:3px 3px 2.5px;min-height:44px;}
.hpbox .v{flex:1;display:flex;align-items:center;justify-content:center;
  font-size:17pt;font-weight:700;line-height:1;color:var(--hp);
  min-height:26px;}
.hpbox .k{font-family:'SheetSans',sans-serif;font-size:5.5pt;font-weight:700;
  letter-spacing:.085em;text-transform:uppercase;color:var(--muted);
  margin-top:1px;}
/* Left blank for pen: plain paper reads better under ink than a tint. */
.hpbox.write{background:var(--paper);}

/* Coin purse, built on the same labelled-box idiom as shield HP: a caption
   bar over an open area. Every box is open, including the denominations the
   character file has a figure for -- money is spent and earned constantly, so
   a printed number would be wrong by the end of the first session. What was
   recorded rides along in the caption, where it reads as the starting figure
   it is rather than as the current one. */
.wealth{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;
  margin-top:2px;}
.coin{border:1.4px solid var(--rule);background:var(--paper);
  display:flex;flex-direction:column;min-height:56px;}
.coin .k{display:flex;align-items:baseline;justify-content:space-between;
  gap:6px;padding:2.5px 6px;background:var(--warm);
  border-bottom:1px solid var(--rule);font-family:'SheetSans',sans-serif;
  font-size:6.6pt;font-weight:700;letter-spacing:.1em;text-transform:uppercase;
  color:var(--accent);}
.coin .rec{font-size:5.2pt;font-weight:600;letter-spacing:.05em;
  color:var(--faint);}
.coin .v{flex:1;min-height:36px;}

/* Casting statistics band at the head of the spellcasting section: tradition,
   the attack and DC with their arithmetic spelled out, and the cantrip line.
   Everything here is derived rather than blank, so it's a reference band, not
   a fill-in one -- the marked options say which of the four traditions and
   which casting style this character actually has. */
/* Advancement table: one row per level, the level number in a tinted gutter
   the way the official sheet runs a numbered spine down the page. Cells are
   top-aligned because a level with one entry on the left and four on the
   right should still read as one row. */
table.adv td{vertical-align:top;padding:5px 8px 5px 0;
  border-bottom:.6px solid var(--hair);}
table.adv td.lvl,table.adv th.lvl{width:38px;text-align:center;
  padding:5px 6px;font-family:'SheetSans',sans-serif;font-weight:700;
  font-size:8pt;color:var(--accent);background:var(--warm);}
table.adv td.col,table.adv th.col{border-left:.6px solid var(--hair);
  padding-left:10px;}
table.adv .adv-item{font-size:8.2pt;line-height:1.35;margin-bottom:2px;}
table.adv .adv-item:last-child{margin-bottom:0;}
table.adv .cat{font-family:'SheetSans',sans-serif;font-size:5.6pt;
  font-weight:650;letter-spacing:.07em;text-transform:uppercase;
  color:var(--faint);margin-left:6px;}
table.adv .adv-boost{font-family:'SheetSans',sans-serif;font-size:5.8pt;
  font-weight:700;letter-spacing:.08em;text-transform:uppercase;
  color:var(--accent);margin-top:3px;}
table.adv .adv-none{color:var(--faint);}

/* Apparition blocks. Tick boxes rather than printed state: an animist picks
   which apparitions are attuned each morning and can move the primary on
   every Refocus, so the sheet prints the menu and the player marks the day. */
.appar{border:1px solid var(--rule);border-left:2.6px solid var(--accent-line);
  padding:4px 8px 5px;margin-bottom:6px;break-inside:avoid;}
.appar .ahd{display:flex;align-items:baseline;gap:5px;flex-wrap:wrap;
  font-family:'SheetSans',sans-serif;font-size:5.8pt;font-weight:700;
  letter-spacing:.07em;text-transform:uppercase;color:var(--faint);}
.appar .tick{width:7.5px;height:7.5px;border:.9px solid var(--accent-line);
  display:inline-block;flex:none;margin-right:1px;}
.appar .tick.on{background:var(--accent);border-color:var(--accent);}
.appar .anm{font-family:'SheetSerif',Georgia,serif;font-size:9.6pt;
  font-weight:700;letter-spacing:0;text-transform:none;color:var(--ink);
  margin-left:6px;}
.appar .aves{margin-left:auto;color:var(--accent);}
.appar .alore{font-size:6.9pt;color:var(--muted);margin-top:1px;
  text-transform:none;letter-spacing:0;}
.appar .alore b{font-family:'SheetSans',sans-serif;font-weight:700;
  color:var(--accent);}
/* Same table shape as the slot table above, so an apparition's spells read
   the way the character's own do -- rank, name, and the three columns that
   decide whether it is the right spell for the moment. */
/* Fixed layout so the three apparition tables on a page line up with each
   other: with auto layout each sizes to its own longest spell name, and three
   blocks whose columns start in three different places read as three
   unrelated tables rather than one menu. */
.appar .apptable{margin-top:4px;table-layout:fixed;}
.appar .apptable td{padding-top:2.4px;padding-bottom:2.4px;font-size:7.8pt;}
.appar .apptable td.rk,.appar .apptable th.rk{width:38px;
  font-family:'SheetSans',sans-serif;font-size:5.9pt;font-weight:700;
  letter-spacing:.06em;text-transform:uppercase;color:var(--accent);}
.appar .apptable tr.ves td{background:var(--zebra,rgba(0,0,0,.035));}
.appar .apptable tr.ves td.nm{font-weight:700;}
/* Wandering feat options: one bubble each, the day's pick filled. Greyed
   rows are legal feats whose apparition gate today's attunement doesn't
   meet -- shown rather than hidden, because tomorrow's attunement may. */
.appar .wlist{margin-top:3px;}
.wrow{display:flex;align-items:baseline;gap:6px;font-size:7.8pt;
  padding:1.2px 0;}
.wrow.off{color:var(--faint);}
.wrow .bub{width:7px;height:7px;border:1px solid var(--rule);border-radius:50%;
  display:inline-block;flex:none;}
.wrow .bub.on{background:var(--accent);border-color:var(--accent);}
.wrow .wnm{font-weight:640;min-width:150px;}
.wrow .wlv{font-family:'SheetSans',sans-serif;font-size:5.6pt;font-weight:700;
  color:var(--faint);min-width:14px;}
.wrow .wrq{font-size:6.8pt;color:var(--muted);}
.wrow.off .wrq{color:var(--faint);}

/* A band and the table it governs travel together; the gap between groups is
   what says "these numbers stop applying here". */
.castgroup{margin-bottom:17px;}
.castgroup:last-child{margin-bottom:0;}
.castband{border:1px solid var(--rule);margin-bottom:7px;}
.castband .crow{display:flex;flex-wrap:wrap;align-items:center;gap:5px 22px;
  padding:5px 9px;border-bottom:.6px dotted var(--hair);}
.castband .crow:last-child{border-bottom:0;}
.castband .clbl{font-family:'SheetSans',sans-serif;font-size:5.7pt;
  font-weight:700;letter-spacing:.1em;text-transform:uppercase;
  color:var(--accent);min-width:74px;}
.castband .names{font-size:8pt;font-weight:640;color:var(--ink);
  margin-left:auto;}
/* Each statistic is a stacked cell -- label, figure, then the arithmetic --
   so the eye runs down one column instead of picking a 12pt number out of a
   6pt sentence. Baselines line up across the cells because they are all the
   same three-line shape. */
.castband .cstat{display:flex;flex-direction:column;line-height:1.25;}
.castband .cstat .k{font-family:'SheetSans',sans-serif;font-size:5.7pt;
  font-weight:700;letter-spacing:.09em;text-transform:uppercase;
  color:var(--muted);}
/* One fixed figure-line height across the cells, so the pips cell's short
   content doesn't ride up out of line with the two numbers beside it. */
.castband .cstat .v{font-size:14pt;font-weight:700;min-height:16pt;
  display:flex;align-items:center;}
.castband .cstat .d{font-size:6.6pt;color:var(--muted);}
.castband .drv{font-size:7.4pt;color:var(--muted);}
.castband .style{font-size:8.4pt;font-weight:650;color:var(--accent);}

/* Ruled empty rows to write valuables into: taller than a printed row, since
   a line of handwriting is, and columned so a price doesn't wander into the
   description. */
table.valuables{margin-top:7px;}
table.valuables th + th,table.valuables tr.blank td + td{
  border-left:.6px solid var(--hair);}
table.valuables th.r,table.valuables td.r{width:76px;padding-left:8px;}
table.valuables tr.blank td{height:21px;}
.statrow{display:flex;align-items:center;gap:6px;padding:3.4px 0;
  border-bottom:.6px dotted var(--hair);}
.statrow:last-of-type{border-bottom:0;}
.statrow .nm{font-size:8.2pt;font-weight:620;min-width:60px;}
.statrow .tot{font-size:11pt;font-weight:700;min-width:30px;text-align:right;
  margin-left:auto;}
.statrow .rk{font-family:'SheetSans',sans-serif;font-size:5.8pt;font-weight:700;
  color:var(--muted);letter-spacing:.06em;min-width:14px;text-align:center;}
.note{font-size:6.5pt;color:var(--muted);line-height:1.38;margin-top:3px;}
.note b{color:var(--ink-soft);font-weight:650;}
table.str{width:100%;border-collapse:collapse;}
table.str th{font-family:'SheetSans',sans-serif;font-size:5.7pt;font-weight:700;
  letter-spacing:.075em;text-transform:uppercase;color:var(--muted);
  text-align:left;padding:0 3px 2.5px 0;border-bottom:.9px solid var(--rule);}
table.str th.r,table.str td.r{text-align:right;padding-right:3px;}
table.str td{padding:3px 3px 3px 0;border-bottom:.6px dotted var(--hair);
  font-size:7.8pt;}
table.str .wn{font-weight:640;}
table.str .bn{font-weight:700;font-size:9pt;}
table.str .tr{font-size:6.2pt;color:var(--muted);line-height:1.35;}
table.str .tr.rune{color:var(--accent);font-weight:600;text-transform:capitalize;}
.track{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:2px;}
.track .grp{display:flex;align-items:center;gap:4px;}
.track .grp .lbl{font-size:5.8pt;}
.conds{display:grid;grid-template-columns:1fr 1fr;column-gap:8px;}
.cond{display:flex;align-items:baseline;gap:5px;padding:2.1px 0;
  border-bottom:.6px dotted var(--hair);}
.cond:last-child{border-bottom:0;}
.cond .box{width:7.5px;height:7.5px;border:.9px solid var(--rule);flex:none;
  display:inline-block;position:relative;top:-1px;}
.cond .cn{font-size:7.2pt;font-weight:640;white-space:nowrap;}
.cond .ce{font-size:6.1pt;color:var(--muted);line-height:1.3;margin-left:auto;
  text-align:right;padding-left:6px;}

/* Full-width region below the three columns. Feats and class features are the
   one part of page 1 that grows without limit as a character levels -- a
   20th-level build carries dozens -- so they get the entire page width and
   whatever vertical space the columns leave over, flowed into three text
   columns rather than trapped in one narrow column where they were truncating. */
.growth{border-top:1.6px solid var(--ink);margin-top:8px;padding-top:6px;}
.growth .flow{column-count:3;column-gap:16px;
  column-rule:.7px solid var(--hair);}
.growth .fcat{break-inside:avoid;font-size:7.3pt;line-height:1.45;
  margin-bottom:3.5px;}
.growth .fcat b{font-family:'SheetSans',sans-serif;font-size:6pt;
  font-weight:700;letter-spacing:.07em;text-transform:uppercase;
  color:var(--accent);display:block;}
.growth .sp{break-inside:avoid;font-size:7.2pt;line-height:1.4;
  margin-bottom:2.6px;padding-left:8px;position:relative;color:var(--ink-soft);}
.growth .sp:before{content:"";position:absolute;left:0;top:.42em;width:3px;
  height:3px;background:var(--accent-line);}
.growth .more{font-size:6.6pt;color:var(--faint);margin-top:2px;}
.growth .subhd{font-family:'SheetSans',sans-serif;font-size:6pt;font-weight:700;
  letter-spacing:.09em;text-transform:uppercase;color:var(--muted);
  margin:5px 0 3px;border-top:.7px dotted var(--rule);padding-top:4px;}
/* Deliberately NOT inside a `column-count` container. Chrome's print engine
   treats a multi-column box as unfragmentable, so a two-line run would jump
   whole to the next sheet rather than filling the space left at the foot of
   page 1 -- which is exactly how this block came to be "cut off". A plain
   full-width paragraph breaks normally and uses whatever room is there. */
.growth .sprun{font-size:7.2pt;line-height:1.5;color:var(--ink-soft);
  text-align:left;}
.growth .sprun .more{color:var(--faint);}

/* ---- 2-column reference card flow ---- */
.cards-flow{column-count:2;column-gap:14px;column-rule:.7px solid var(--hair);}

/* ---- rules cards ---- */
.card{break-inside:avoid;page-break-inside:avoid;column-break-inside:avoid;
  border:1px solid var(--rule);border-left:2.8px solid var(--accent);
  background:var(--paper);padding:5px 8px 6px;margin-bottom:6px;}
.card.plain{border-left-color:var(--rule);}
.card.tight{padding:4px 7px 5px;}
.card-hd{display:flex;align-items:baseline;justify-content:space-between;gap:5px;
  flex-wrap:wrap;margin-bottom:2px;padding-bottom:2px;border-bottom:.8px solid var(--hair);}
.card-hd h3{font-family:'SheetSerif',Georgia,serif;font-size:9.5pt;font-weight:700;
  color:var(--ink);line-height:1.15;margin:0;}
.card-hd .rank{font-family:'SheetSans',sans-serif;font-size:5.6pt;
  font-weight:700;letter-spacing:.07em;text-transform:uppercase;
  color:var(--muted);border:.7px solid var(--rule);background:var(--warm);
  padding:1px 4px;border-radius:1px;}
.card-hd .cost{margin-left:auto;white-space:nowrap;display:flex;
  align-items:center;}
.card-traits{margin:2.5px 0 3.5px;}
.card-traits:empty{display:none;}
.traits{display:inline-flex;flex-wrap:wrap;gap:2.5px;vertical-align:middle;}
.trait{font-family:'SheetSans',sans-serif;font-size:5.5pt;font-weight:700;
  letter-spacing:.06em;text-transform:uppercase;background:#5e1420;color:#ffffff;
  padding:1.2px 4.5px;border-radius:1px;white-space:nowrap;line-height:1.25;}
.trait.rarity,.trait.uncommon{background:#8a6a1c;color:#ffffff;}
.trait.rare{background:#8c3a3a;color:#ffffff;}
.trait.unique{background:#4d3f6d;color:#ffffff;}

.meta{font-size:6.9pt;color:var(--ink-soft);line-height:1.38;margin:3px 0 4px;
  padding:2.5px 5px;background:var(--warm);border-top:.7px solid var(--hair);
  border-bottom:.7px solid var(--hair);}
.meta b{font-family:'SheetSans',sans-serif;font-size:5.8pt;font-weight:700;
  letter-spacing:.06em;text-transform:uppercase;color:var(--muted);}
.meta .sep{color:var(--faint);margin:0 4px;}
.rules{font-size:7.6pt;line-height:1.38;}
.rules p{margin:0 0 3px;}
.rules p:last-child{margin-bottom:0;}
.rules p.dim{color:var(--faint);}
.rules ul,.rules ol{margin:2px 0 4px;padding-left:14px;}
.rules li{margin-bottom:1.5px;}
.rules hr{border:0;border-top:.8px solid var(--hair);margin:4px 0;}
.rules strong{font-weight:700;}
.rules h1,.rules h2,.rules h3,.rules h4,.rules h5{
  font-family:'SheetSans',sans-serif;font-size:6.4pt;font-weight:700;
  letter-spacing:.08em;text-transform:uppercase;color:var(--accent);
  margin:5px 0 2px;break-after:avoid;column-break-after:avoid;}
.rules table{border-collapse:collapse;margin:3px 0 2px;width:100%;}
.rules table th{font-family:'SheetSans',sans-serif;font-size:5.6pt;
  font-weight:700;letter-spacing:.08em;text-transform:uppercase;
  color:var(--muted);text-align:left;padding:0 8px 2px 0;
  border-bottom:.9px solid var(--rule);}
.rules table td{padding:2px 8px 2px 0;font-size:7.4pt;}
/* Deity block: the one card with its own stat table, since a deity's mechanics
   are label/value pairs rather than prose. */
.card.deity{border-left-width:3.4px;column-span:all;}
/* Symbol beside the stat table. Height-only sizing keeps the artwork's own
   proportions, which the Community Use Policy requires. */
.deitybody{display:flex;align-items:flex-start;gap:12px;}
.deitybody .symbol{height:104px;width:auto;flex:none;margin:4px 0 4px 2px;
  object-fit:contain;}
.deitybody table.deityfacts{flex:1;min-width:0;}
table.deityfacts{width:100%;border-collapse:collapse;margin:4px 0 6px;}
table.deityfacts td{padding:2.6px 0;border-bottom:.6px dotted var(--hair);
  vertical-align:baseline;font-size:8.2pt;}
table.deityfacts tr:last-child td{border-bottom:0;}
table.deityfacts td.dl{font-family:'SheetSans',sans-serif;font-size:6.2pt;
  font-weight:700;letter-spacing:.07em;text-transform:uppercase;
  color:var(--muted);white-space:nowrap;width:122px;padding-right:10px;}
table.deityfacts td.dv{font-weight:600;line-height:1.4;}
table.deityfacts .fill{display:block;border-bottom:.7px solid var(--rule);
  height:.95em;}
.chosen{margin-top:5px;padding:4px 7px;
  border-left:2px solid var(--accent-line);font-size:7.5pt;line-height:1.45;
  color:var(--ink-soft);}
.chosen b{font-family:'SheetSans',sans-serif;font-size:6.1pt;font-weight:700;
  letter-spacing:.08em;text-transform:uppercase;color:var(--accent);}
.chosen strong{color:var(--ink);}
.src{font-family:'SheetSans',sans-serif;font-size:5.7pt;letter-spacing:.05em;
  color:var(--faint);text-transform:uppercase;margin-top:4px;}
table.grid{width:100%;border-collapse:collapse;}
table.grid th{font-family:'SheetSans',sans-serif;font-size:5.9pt;font-weight:700;
  letter-spacing:.08em;text-transform:uppercase;color:var(--muted);
  text-align:left;padding:0 6px 3px 0;border-bottom:1px solid var(--rule);}
table.grid td{padding:3.6px 6px 3.6px 0;border-bottom:.6px dotted var(--hair);
  font-size:8pt;vertical-align:top;}
table.grid td.r,table.grid th.r{text-align:right;padding-right:11px;}
table.grid td.last,table.grid th.last{padding-right:0;}
table.grid .nm{font-weight:640;}
table.grid .dsc{font-size:7.2pt;color:var(--muted);line-height:1.4;}
.preptable{margin-bottom:12px;}
.spellbook{margin-bottom:12px;font-size:7.6pt;line-height:1.45;}
.spellbook h4{margin:0 0 2px;font-size:7.6pt;}
.spellbook div{padding-left:50px;text-indent:-50px;}
.spellbook b{display:inline-block;min-width:50px;text-indent:0;}
.preptable td.r,.preptable th.r{vertical-align:middle;}
/* Spontaneous ranks and focus pools: bubbles live once on a group header
   row, and the spells they can be spent on are listed beneath it. */
.preptable tr.grp td{background:var(--zebra,rgba(0,0,0,.035));
  border-top:.7px solid var(--hair);}
.preptable tr.grp td.nm{font-weight:700;font-size:7.6pt;
  letter-spacing:.04em;text-transform:uppercase;color:var(--ink-soft);}
.preptable tr.sub td{border-top:none;}
.preptable tr.sub td.nm{padding-left:15px;position:relative;}
.preptable tr.sub td.nm::before{content:"·";position:absolute;left:6px;
  color:var(--faint);}
/* Action, Range and Duration: how a spell is cast, kept narrow and quiet so
   the spell name stays the thing the eye lands on. Glyphs never wrap -- a
   three-action cost broken across two lines reads as two costs. */
/* Glyphs are emitted with no whitespace between them, so a multi-action cost
   cannot break across lines on its own; the column is left wrapping so that
   the costs with no glyph at all -- Illusory Scene's "10 minutes" -- fold
   inside the column instead of running over the Range beside it. */
table.grid td.ac,table.grid th.ac{width:52px;}
table.grid td.ac .cost-txt{margin-left:0;}
table.grid td.rg,table.grid th.rg{width:60px;}
table.grid td.du,table.grid th.du{width:96px;}
table.grid td.rg,table.grid td.du{font-size:7.1pt;color:var(--muted);
  line-height:1.35;}
table.grid td.du .sust{font-family:'SheetSans',sans-serif;font-size:5.6pt;
  font-weight:700;letter-spacing:.05em;text-transform:uppercase;
  color:var(--accent);}
.plainlist{font-size:8.4pt;line-height:1.5;margin:0;padding-left:16px;}
.plainlist li{margin-bottom:3px;}
/* The player's own text, which can be pages long, so nothing in it is kept
   together except a heading with what follows. */
.prose{font-size:9pt;line-height:1.45;overflow-wrap:anywhere;}
.prose h3{font-size:11pt;font-weight:700;color:var(--accent);line-height:1.25;
  margin:12px 0 4px;break-after:avoid;}
.prose h3:first-child{margin-top:0;}
.prose h4{font-size:9.4pt;margin:7px 0 2px;break-after:avoid;}
.prose p{margin:0 0 6px;}
.prose ul,.prose ol{margin:0 0 6px;padding-left:18px;}
.prose li{margin-bottom:2px;}
.prose li.in{margin-left:16px;}
.pagefoot{margin-top:8px;display:flex;justify-content:space-between;
  align-items:baseline;font-family:'SheetSans',sans-serif;font-size:5.7pt;
  letter-spacing:.07em;text-transform:uppercase;color:var(--faint);
  border-top:.7px solid var(--hair);padding-top:3px;break-inside:avoid;}
.legal{margin-top:0;font-size:7.2pt;line-height:1.5;color:var(--muted);}
.legal h4{font-family:'SheetSans',sans-serif;font-size:6.8pt;font-weight:700;
  letter-spacing:.09em;text-transform:uppercase;color:var(--ink-soft);
  margin:9px 0 4px;}
.legal p{margin:0 0 5px;}
.legal .ogl{font-size:5.2pt;line-height:1.42;column-count:2;column-gap:14px;
  margin-top:5px;text-align:justify;}
.legal .ogl p{margin:0 0 3px;}
.warn{border-left:2.6px solid var(--hp);border-top:.7px solid var(--hair);
  border-bottom:.7px solid var(--hair);
  padding:5px 9px;margin-bottom:7px;font-size:8pt;line-height:1.45;}
.toolbar{max-width:8.5in;margin:0 auto;padding:10px 8px 0;display:flex;gap:8px;
  align-items:center;font-family:'SheetSans',sans-serif;font-size:8pt;
  color:#4a4550;flex-wrap:wrap;}
.toolbar button{font:inherit;font-weight:650;padding:5px 11px;
  border:1px solid #b9b3ab;background:#fffefb;color:#201d24;cursor:pointer;
  border-radius:2px;}
.toolbar button:hover{background:#f2efe9;}
.toolbar .tip{color:#6c6660;}
/* Section switches. Unchecking hides the section on screen as well as on
   paper: the point is to see what will come out of the printer, and a page
   that is still on screen but silently absent from the print is worse than
   no switch at all. */
.toolbar .picks{display:flex;flex-wrap:wrap;align-items:center;gap:3px 13px;
  width:100%;padding-top:2px;}
.toolbar .picks b{font-weight:650;color:#4a4550;}
.toolbar .picks label{display:inline-flex;align-items:center;gap:4px;
  cursor:pointer;}
.page.off{display:none;}
/* Quick reference tactical pages */
.quickref{
  --qr-ink:#201d24; --qr-soft:#4a4550; --qr-rule:#c9c2b8;
  --qr-surface:#fffefb; --qr-surface2:#f7f4ee;
  --qr-ruby:#8c3a3a; --qr-ruby-ink:#5e1420; --qr-ruby-wash:#f6ecec;
  --qr-jade:#3f6b5e; --qr-jade-wash:#e1e7e2;
  --qr-gold:#8a6a1c; --qr-gold-wash:#f0e6c8;
  --qr-accent:#4d3f6d; --qr-accent-wash:#efecf5;
  --qr-chip-ink:#fffefb;
  font-family:'SheetSerif',Georgia,serif;color:var(--qr-ink);
  font-variant-numeric:tabular-nums;
}
.quickref *{box-sizing:border-box;}
.quickref h1,.quickref h2,.quickref b{font-weight:700;}
.qr-head{
  display:flex;justify-content:space-between;align-items:flex-end;
  gap:12px;padding-bottom:5px;border-bottom:2px solid var(--accent);
  margin-bottom:7px;flex-wrap:wrap;
}
.qr-eyebrow{
  font-family:'SheetSans',Helvetica,Arial,sans-serif;font-size:6.4pt;font-weight:700;
  letter-spacing:.12em;text-transform:uppercase;color:var(--muted);
  margin:0 0 1px;
}
.qr-head h1{font-size:18pt;letter-spacing:.01em;line-height:1;margin:0;color:var(--accent);}
.qr-who{
  text-align:right;font-family:'SheetSans',monospace,sans-serif;font-size:7.5pt;
  color:var(--ink-soft);line-height:1.4;
}
.qr-who b{color:var(--ink);}
.qr-lede{font-size:7.6pt;color:var(--ink-soft);margin:0 0 8px;line-height:1.3;}
.qr-legend{
  display:flex;gap:14px;flex-wrap:wrap;margin:0 0 8px;padding:5px 8px;
  background:var(--warm);border:.8px solid var(--rule);
  font-size:6.6pt;color:var(--ink-soft);line-height:1.3;
}
.qr-legend b{color:var(--ink);}
.qr-cols{display:grid;grid-template-columns:1fr 1fr;gap:0 14px;align-items:start;}
.qr-col{display:flex;flex-direction:column;gap:8px;}
.qr-card{
  break-inside:avoid;margin:0 0 8px;border:.8px solid var(--rule);
  background:var(--paper);overflow:hidden;
}
.qr-col .qr-card{margin:0;}
.qr-card-hd{padding:3px 8px;background:var(--warm);border-bottom:.8px solid var(--rule);}
.qr-card-hd .qr-top{display:flex;justify-content:space-between;align-items:baseline;gap:6px;}
.qr-tag{
  font-family:'SheetSans',Helvetica,Arial,sans-serif;font-weight:700;font-size:5.6pt;
  letter-spacing:.07em;color:var(--qr-chip-ink);text-transform:uppercase;
  padding:1.5px 6px;white-space:nowrap;flex:none;background:var(--muted);
}
.qr-when{font-size:6.2pt;color:var(--muted);font-style:italic;text-align:right;flex:1;min-width:0;}
.qr-card-hd h2{
  font-family:'SheetSans',Helvetica,Arial,sans-serif;font-weight:700;font-size:8pt;
  letter-spacing:.01em;text-transform:uppercase;margin:1px 0 0;width:100%;color:var(--ink);
}
.qr-card[data-k="open"] .qr-tag, .qr-card[data-k="gold"] .qr-tag, .qr-card[data-k="bell"] .qr-tag, .qr-card[data-k="bottle"] .qr-tag{background:var(--qr-gold);}
.qr-card[data-k="flourish"] .qr-tag, .qr-card[data-k="ruby"] .qr-tag, .qr-card[data-k="follow"] .qr-tag, .qr-card[data-k="ko"] .qr-tag{background:var(--qr-ruby);}
.qr-card[data-k="press"] .qr-tag, .qr-card[data-k="jade"] .qr-tag, .qr-card[data-k="guard"] .qr-tag{background:var(--qr-jade);}
.qr-card[data-k="reaction"] .qr-tag, .qr-card[data-k="ink"] .qr-tag{background:var(--ink);}
.qr-card[data-k="accent"] .qr-tag{background:var(--accent);}
.qr-card[data-k="other"] .qr-tag, .qr-card[data-k="soft"] .qr-tag, .qr-card[data-k="clinch"] .qr-tag{background:var(--muted);}
.qr-moves{padding:0 8px 3px;}
.qr-move{display:flex;justify-content:space-between;gap:8px;padding:3.5px 0;border-top:.7px solid var(--hair);}
.qr-move:first-child{border-top:none;}
.qr-move .qr-txt{min-width:0;}
.qr-move .qr-txt b{font-size:7.4pt;color:var(--ink);}
.qr-move .qr-txt p{margin:0;font-size:7pt;line-height:1.22;color:var(--ink-soft);}
.qr-chip{
  flex:none;align-self:flex-start;font-family:'SheetSans',monospace,sans-serif;
  font-weight:700;font-size:6.5pt;padding:2px 5px;white-space:nowrap;
}
.qr-chip.ruby{background:var(--qr-ruby-wash);color:var(--qr-ruby-ink);}
.qr-chip.jade{background:var(--qr-jade-wash);color:var(--qr-jade);}
.qr-chip.gold{background:var(--qr-gold-wash);color:var(--qr-gold);}
.qr-chip.accent{background:var(--qr-accent-wash);color:var(--accent);}
.qr-chip.soft{background:var(--warm);color:var(--ink-soft);}
.qr-chip.ink{background:var(--ink);color:var(--paper);}
.qr-trait{
  display:inline-block;font-family:'SheetSans',Helvetica,Arial,sans-serif;font-weight:700;
  font-size:5.1pt;letter-spacing:.05em;text-transform:uppercase;
  padding:1px 4px;margin-left:5px;vertical-align:1px;white-space:nowrap;
}
.qr-trait.flourish{background:var(--qr-ruby-wash);color:var(--qr-ruby-ink);}
.qr-trait.press{background:var(--qr-jade-wash);color:var(--qr-jade);}
.qr-ko{margin-bottom:8px;}
.qr-ko-table{width:100%;border-collapse:collapse;}
.qr-ko-table th{font-family:'SheetSans',sans-serif;font-weight:700;font-size:6.2pt;letter-spacing:.05em;text-transform:uppercase;color:var(--muted);text-align:left;padding:3px 4px;border-bottom:.8px solid var(--rule);}
.qr-ko-table td{padding:3px 4px;border-top:.7px solid var(--hair);font-size:7.2pt;vertical-align:top;}
.qr-ko-table tr:first-child td{border-top:none;}
.qr-ko-table td.qr-wpn{
  font-family:'SheetSans',Helvetica,Arial,sans-serif;font-weight:700;text-transform:uppercase;
  font-size:6.6pt;letter-spacing:.02em;width:6.2em;color:var(--ink);padding-top:4px;
}
.qr-ko-table td.qr-wpn .qr-sub{display:block;color:var(--muted);font-weight:400;text-transform:none;font-size:6pt;}
.qr-ko-table .qr-eff p{margin:1px 0 0;color:var(--ink-soft);font-size:6.8pt;line-height:1.25;}
.qr-ko-table .qr-eff p:first-child{margin-top:0;}
.qr-ko-table .qr-eff b{color:var(--ink);}
.qr-foot{
  margin-top:8px;padding-top:5px;border-top:.7px solid var(--rule);
  font-size:6.2pt;color:var(--muted);line-height:1.35;
}

/* ---- tent card ----
   Fixed height rather than the usual auto-growing page: the two panels are
   flex children sized to exactly half, so a fold at the midpoint always lands
   at the panel boundary regardless of how much either panel's content needs.
   `.page.tent`'s own height/padding beat the generic `.page` rule in both
   screen and print (equal-or-higher specificity, and set unconditionally
   here rather than only inside @media print), which is what keeps the fold
   centred once printed. No printed fold line or instructions -- a page that
   is visibly two identical, oppositely-oriented halves says "fold here" on
   its own. */
.page.tent{height:10in;padding:0.2in 0.3in;display:flex;flex-direction:column;
  overflow:hidden;}
.tent-panel{flex:1 1 0;min-height:0;overflow:hidden;display:flex;}
.tent-panel.tent-flip{transform:rotate(180deg);}
/* Portrait right, full panel height -- everyone else at the table reads the
   face first and the numbers second, so it gets the one dimension (height)
   this half-page layout has plenty of. Every stat to its left is set as
   large as the remaining width allows, since this card is read from across a
   table rather than held in hand like page 1. */
.tent-content{width:100%;height:100%;display:flex;align-items:stretch;gap:12px;}
/* The body rule's line-height:1.42 is meant for paragraph text; left alone
   here it made every label roughly 40% taller than its font-size, and at
   these much larger tent-card sizes that slack added up to more than half an
   inch -- enough to push the block past the panel's fixed height and get
   clipped by `.tent-panel`'s overflow:hidden (the name at one edge, the
   exploration row at the other). Tightened uniformly rather than chasing it
   selector by selector; the two spans that already set line-height:1 for
   their big numbers stay put, since a class selector beats a universal one. */
.tent-data,.tent-data *{line-height:1.15;}
.tent-data{flex:1 1 auto;min-width:0;height:100%;
  display:flex;flex-direction:column;justify-content:center;gap:6px;}
.tent-portrait-wrap{flex:none;height:100%;width:2.3in;display:flex;align-items:center;}
.tent-portrait{height:100%;width:100%;object-fit:cover;}
.tent-portrait-blank{height:100%;width:2.3in;border:1.6px dashed var(--rule);
  background:var(--warm);}
.tent-name{border-bottom:2px solid var(--ink);padding-bottom:4px;}
.tent-name h2{font-size:26pt;line-height:1;font-weight:700;}
.tent-cls{margin-top:3px;font-size:13pt;font-weight:640;color:var(--accent);}
.tent-cls small{display:block;font-family:'SheetSans',sans-serif;font-size:7.6pt;
  font-weight:650;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);
  margin-top:2px;}
.tent-bigrow{display:flex;gap:8px;}
.tent-bigrow .tent-tile .n{font-size:27pt;}
.tent-group-hd{font-family:'SheetSans',sans-serif;font-weight:700;font-size:8pt;
  letter-spacing:.09em;text-transform:uppercase;color:var(--ink);
  border-bottom:1.2px solid var(--ink);padding-bottom:2px;margin-bottom:3px;}
.tent-group-row{display:flex;flex-wrap:wrap;gap:8px;}
.tent-tile{flex:1 1 0;min-width:1in;border:1.6px solid var(--ink);
  background:var(--warm);text-align:center;padding:4px 2px;}
.tent-tile .n{display:block;font-size:18pt;font-weight:700;line-height:1;}
.tent-tile .k{display:block;font-family:'SheetSans',sans-serif;font-weight:700;
  font-size:7.2pt;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);
  margin-top:2px;}
.tent-exploration{display:flex;align-items:stretch;border:1.6px solid var(--rule);
  margin-top:1px;}
.tent-exploration .k{font-family:'SheetSans',sans-serif;font-size:8pt;font-weight:700;
  letter-spacing:.08em;text-transform:uppercase;color:var(--muted);padding:5px 10px;
  background:var(--warm);display:flex;align-items:center;
  border-right:1.6px solid var(--rule);white-space:nowrap;}
.tent-exploration .v{flex:1;padding:5px 10px;font-size:12pt;font-weight:650;
  display:flex;align-items:center;}

@media print{
  body{background:#fff;}
  .toolbar{display:none !important;}
  .sheet{max-width:none;margin:0;padding:0;}
  .page{box-shadow:none;margin:0;padding:0 0 0.2in;min-height:0;background:#fff;}
  /* The printable height on letter is 10.18in (11in less the @page margins),
     so the screen cap of 10.2in would make a full page 1 taller than a
     printed page and Chrome would break it, printing the nameplate alone.
     `page_fit` has both heights for each paper. */
  .page[data-sec="core"]{max-height:__PRINTED__in;}
  /* With only empty space at its foot over the edge of the paper, Chrome finds
     no place to break there, and again prints the nameplate alone. */
  .page.long[data-sec="core"]{padding-bottom:0;}
  .page.long .col > :last-child{margin-bottom:0;}
  .page.long .block{break-inside:avoid;}
  *{-webkit-print-color-adjust:exact;print-color-adjust:exact;}
}
@page{size:__PAPER__;margin:0.42in 0.45in 0.4in;}
""".replace("__PAPER__", _PAPER.get(paper, _PAPER["letter"])).replace(
        "__SCREEN__", str(page_fit.SCREEN_HEIGHT.get(paper, page_fit.SCREEN_HEIGHT["letter"]))
    ).replace("__PRINTED__", str(page_fit.PRINTED_HEIGHT.get(paper, page_fit.PRINTED_HEIGHT["letter"])))


# --------------------------------------------------------------------------
# Section builders
# --------------------------------------------------------------------------


def _section(title: str, note: str = "") -> str:
    tail = f'<div class="sec-note">{note}</div>' if note else ""
    return f'<div class="sec">{_spiral(22)}<h2>{_esc(title)}</h2>{tail}</div>'


def _foot(name: str, label: str) -> str:
    return f'<div class="pagefoot"><span>{_esc(name)}</span>' f"<span>{_esc(label)}</span></div>"


def _card(
    entry: dict[str, Any],
    kicker: str = "",
    chosen: str = "",
    cost: Any = None,
    plain: bool = False,
    spell_rank: int | None = None,
    meta: str = "",
    title: str = "",
) -> str:
    """`title` overrides the heading. Used where the character's own spelling
    carries information the resolved entry's name does not -- "Advanced
    Maneuver (Combat Grab)" resolves to the Advanced Maneuver entry, and a
    repeatable feat taken three times would otherwise print three identical
    headings."""
    system = entry.get("system", {})
    if cost is None:
        actions = (system.get("actions") or {}).get("value")
        atype = (system.get("actionType") or {}).get("value") or ""
        cost = str(actions) if actions else (atype if atype in ("reaction", "free") else None)
    cost_glyph = _cost_glyphs(cost) if cost else ""
    kick = f'<span class="rank">{_esc(kicker)}</span>' if kicker else ""
    chosen_html = f'<div class="chosen"><b>As chosen</b> &nbsp;{_note_html(chosen)}</div>' if chosen else ""
    heightened_html = _heightened_note(entry) if spell_rank is not None else ""
    return f"""
<article class="card{' plain' if plain else ''}">
  <div class="card-hd"><h3>{cost_glyph}{_esc(title or entry['name'])}</h3>{kick}</div>
  <div class="card-traits">{_traits(entry.get('traits'), entry.get('rarity'))}</div>
  {meta}
  <div class="rules">{_rules_html(entry.get('desc_html', ''), spell_rank)}</div>
  {heightened_html}
  {chosen_html}
  <div class="src">{_esc(entry.get('source_book') or '')}</div>
</article>"""


def _spell_meta(entry: dict[str, Any], dc: int | None) -> str:
    system = entry.get("system", {})
    bits = []

    def add(label: str, value: str) -> None:
        if value:
            bits.append(f"<b>{label}</b> {value}")

    add("Range", _esc((system.get("range") or {}).get("value")))
    area = system.get("area")
    if area:
        add("Area", f'{_esc(area.get("value"))}-foot {_esc(area.get("type"))}')
    add("Targets", _esc((system.get("target") or {}).get("value")))
    add("Duration", _esc((system.get("duration") or {}).get("value")))
    save = (system.get("defense") or {}).get("save") or {}
    if save.get("statistic"):
        basic = "basic " if save.get("basic") else ""
        vs = f" vs. DC {dc}" if dc is not None else ""
        add("Defense", f'{basic}{_esc(save["statistic"]).title()} save{vs}')
    return f'<div class="meta">{"<span class=\'sep\'>|</span>".join(bits)}</div>' if bits else ""


def _equipment_summary_html(ctx: dict[str, Any]) -> str:
    ch = ctx["character"]
    money = ch.get("money") if isinstance(ch.get("money"), dict) else {}
    coins = []
    for denom in ("gp", "sp", "cp", "pp"):
        if money.get(denom):
            coins.append(f"{money[denom]} {denom}")
    wealth_str = ", ".join(coins) if coins else "0 gp"

    worn_items = []
    for a in ch.get("armor", []) or []:
        if isinstance(a, dict) and a.get("name"):
            worn_items.append(a["name"])
    for w in ch.get("weapons", []) or []:
        if isinstance(w, dict) and w.get("name"):
            worn_items.append(w["name"])
    for eq in ch.get("equipment", []) or []:
        if isinstance(eq, dict) and eq.get("name"):
            worn_items.append(eq["name"])
        elif isinstance(eq, (list, tuple)) and eq:
            worn_items.append(str(eq[0]))

    worn_str = _esc(", ".join(worn_items[:8])) if worn_items else "—"
    if len(worn_items) > 8:
        worn_str += " &hellip;"

    return f"""
      <div class="block">
        <div class="block-hd">Equipment Summary</div>
        <div class="statrow"><span class="nm">Wealth</span>
          <span class="tot" style="font-size:8.5pt">{_esc(wealth_str)}</span></div>
        <div class="note" style="margin-top:4px"><b>Worn / Carried</b> {worn_str}</div>
      </div>"""


def _as_recorded_line(ctx: dict[str, Any], *what: str) -> str:
    text = _as_recorded_text(ctx, *what)
    return f'<div class="note recorded">{text}</div>' if text else ""


def _as_recorded_text(ctx: dict[str, Any], *what: str) -> str:
    """The line that says from which level the gear, coins or spells above it
    are, on a sheet for another one. Empty if none of `what` is."""
    recorded = ctx["as_recorded"]
    if not recorded or not set(what) & set(recorded["what"]):
        return ""
    *others, last = recorded["what"]
    named = f"{', '.join(others)} and {last}" if others else last
    return f'<b>{named.capitalize()} as recorded at level {recorded["level"]}</b>, not for level {ctx["level"]}.'


def _strike_under(s: dict[str, Any], roomy: bool) -> list[tuple[str, bool]]:
    """The lines under a weapon's name in the Strikes table, each with whether
    it is the one with the runes. What its damage is made of only if `roomy`."""
    under = [(", ".join(t.replace("-", " ") for t in s["traits"]), False)]
    if s.get("rune_labels"):
        under.append((", ".join(s["rune_labels"]), True))
    # `display` is a free-text field players use for anything from "d6 via
    # Deadly Simplicity" to several sentences of build rationale. Short
    # ones are usually the mechanical note worth printing; long ones would
    # swamp the column, and a die mismatch is reported as a warning anyway.
    # Without a note of the player's it is just the weapon's name again.
    if s["display"] and len(s["display"]) <= 80 and s["display"].lower() != s["name"].lower():
        under.append((s["display"], False))
    origin = _damage_origin(s)
    # A plain Strength modifier needs no explaining.
    if roomy and not re.fullmatch(r"(?:Strength [+-]\d+)?", origin):
        under.append((f"Damage: {origin}", False))
    if roomy and s.get("note"):
        under.append((f"{s['note'][:1].upper()}{s['note'][1:]}", False))
    return under


def _damage_origin(s: dict[str, Any]) -> str:
    return ", ".join(filter(None, (s["damage_from"], s["stepped_by"] and f"{s['stepped_by']} (die)")))


def _strikes_table(strikes: list[dict[str, Any]], roomy: bool) -> str:
    rows = ""
    for s in strikes:
        under = "".join(
            f'<div class="tr{" rune" if etched else ""}">{_esc(text)}</div>' for text, etched in _strike_under(s, roomy)
        )
        rows += (
            f'<tr><td><div class="wn">{_esc(s["name"])}'
            f'{f" &times;{s['qty']}" if s["qty"] > 1 else ""}</div>{under}</td>'
            f'<td class="r bn">{_mod(s["attack"])}</td>'
            f'<td class="r" title="{_esc(_damage_origin(s))}">{_esc(s["damage"])}<div class="tr">{_esc(s["type"])}</div></td></tr>'
        )
    return f"""<table class="str">
          <tr><th>Attack</th><th class="r">Atk</th><th class="r">Damage</th></tr>
          {rows}
        </table>"""


def _left_out(strikes: list[dict[str, Any]], count: int) -> tuple[int, dict[str, Any] | None]:
    """How many Strikes are on the next page if page 1 has `count`, and the one
    that is a line below the table instead: an ordinary fist, which is the last
    of them, isn't worth a page of its own."""
    left = strikes[count:]
    return (0, left[0]) if count and len(left) == 1 and left[0]["ordinary"] else (len(left), None)


def _strike_notes(ctx: dict[str, Any], roomy: bool, count: int | None = None) -> list[str]:
    """The lines under the Strikes table, as HTML. `count` is how many of the
    Strikes it has, if not all."""
    notes = ["Multiple attack penalty &minus;5 / &minus;10, or &minus;4 / &minus;8 with an agile weapon."]
    continued, fist = _left_out(ctx["strikes"], len(ctx["strikes"]) if count is None else count)
    if fist:
        notes.insert(0, (
            f"<b>{_esc(fist['name'])} {_mod(fist['attack'])}</b>, {_esc(fist['damage'])} {_esc(fist['type'])} "
            f"({_esc(', '.join(fist['traits']))})."
        ))
    if continued:
        which = f"{continued} more Strike{'s' if continued > 1 else ''}" if continued < len(ctx["strikes"]) else "All Strikes"
        notes.insert(0, f"<b>{which} on the next page</b>, under Strikes, continued.")
    if at_times := ctx["derived"]["strikes"]["not_counted"]:
        listed = at_times if roomy else [
            ", ".join(n.partition(":")[0] for n in at_times) + f" (see the {'next page' if continued else 'Sheet Notes'})"
        ]
        notes.append(
            "<strong>Not included</strong>, as it doesn&rsquo;t always apply &mdash; "
            f"{'; '.join(map(_esc, listed))}."
        )
    return notes


def _armor_caption(ctx: dict[str, Any]) -> str:
    """What is worn, and the AC with a shield raised, above the AC."""
    d, prof_level = ctx["derived"], ctx["proficiency_level"]
    armor, shield, scales = ctx["armor"], ctx["shield"], d["armor"].get("unarmored_bonus_from")
    rank = d["armor_rank"] if armor else (ctx["character"].get("proficiencies") or {}).get("unarmored", 0) or 0
    caption = (
        f'<b>{_esc(armor["display_name"]) if armor else "Unarmored"}</b><span class="capmeta"> &middot; '
        + (f"{_esc(scales)} &middot; " if scales else "")
        + f'{_RANK_NAME.get(rank, "?")} ({_mod(m.proficiency_bonus(rank, prof_level))})'
        + (f' &middot; {_esc(", ".join(armor["rune_labels"]))}' if armor and armor.get("rune_labels") else "")
    )
    if shield:
        caption += f' &middot; <b>{d["shield"]["ac_raised"]}</b> raised'
        if taking_cover := d["shield"].get("ac_raised_taking_cover"):
            caption += f", <b>{taking_cover}</b> with Take Cover"
    return caption + "</span>"


def _shield_caption(shield: dict[str, Any]) -> str:
    runes = f'<span class="capmeta"> &middot; {_esc(", ".join(shield["runes"]))}</span>' if shield.get("runes") else ""
    return f"<b>{_esc(shield['display_name'])}</b>{runes}"


def _variants_in_use(ctx: dict[str, Any]) -> str:
    """The variants that change what the numbers on page 1 mean."""
    return ", ".join(variants.label(v) for v in variants.STATISTIC_VARIANTS if v in ctx["variant_rules"])


def _fit_pages(ctx: dict[str, Any], paper: str) -> None:
    """Decide what goes on the pages of a fixed size, page 1 and the tent
    card, before they are built: what doesn't fit one is cut off.

    Page 1 has as many of the Strikes as there is room for. The rest are on a
    page of their own (`_page_strikes`), and what the damage is made of is the
    first to go. If not even a page without Strikes is short enough, it can run
    on to a second sheet of paper, and a warning says so. The portrait gives way
    to the conditions below it."""
    strikes = ctx["strikes"]
    captions = _armor_caption(ctx), _shield_caption(ctx["shield"]) if ctx["shield"] else None

    def room(count: int, details: bool, notes_in_full: bool) -> float:
        rows = [
            page_fit.StrikeText(
                f"{s['name']} \u00d7{s['qty']}" if s["qty"] > 1 else s["name"], _strike_under(s, details),
                _mod(s["attack"]), s["damage"], s["type"],
            )
            for s in strikes[:count]
        ]
        notes = _strike_notes(ctx, notes_in_full, count) + [_as_recorded_text(ctx, "gear")]
        return page_fit.room_left(ctx, paper, *captions, rows, list(filter(None, notes)))

    # Whether an ordinary fist fits in the table changes nothing for the rest.
    fists = len(strikes) > 1 and strikes[-1]["ordinary"]
    details = len(strikes) - fists <= _ROOMY_STRIKES
    in_full = details and len(ctx["derived"]["strikes"]["not_counted"]) <= _ROOMY_STRIKE_NOTES
    plans = [
        *((n, details, in_full) for n in range(len(strikes), len(strikes) - fists - 1, -1)),
        *((n, False, False) for n in range(len(strikes), -1, -1)),
    ]
    count, details, in_full = next((plan for plan in plans if room(*plan) >= 0), plans[-1])
    ctx["page_1"] = {
        "strikes": count, "details": details, "notes_in_full": in_full, "runs_on": room(count, details, in_full) < 0,
    }
    if ctx["page_1"]["runs_on"]:
        ctx["warnings"] = ctx["warnings"] + [
            f"Page 1 doesn't fit on one sheet of paper, even without the Strikes, so it can run on to a second one. "
            f"Its longest part is the skills, {len(ctx['skills'])} of them."
        ]
    if ctx["portrait_html"] and (most := page_fit.portrait_room(ctx, paper, _variants_in_use(ctx))) is not None:
        ctx["portrait_html"] = ctx["portrait_html"].replace(
            'class="portrait"', f'class="portrait" style="max-height:{most:.0f}px"'
        )
    over = page_fit.tent_card(ctx, paper, [dc["label"] for dc in ctx["class_dcs"]], _exploration_activity(ctx))
    if over > 0:
        ctx["warnings"] = ctx["warnings"] + [
            f"The text on the tent card is about {max(over / 96, 0.1):.1f} inches too high for its half of the page, so "
            f"the top and bottom of it are cut off. A shorter exploration activity or name makes room."
        ]


def _page_strikes(ctx: dict[str, Any]) -> str:
    """The Strikes that page 1 has no room for, with everything there is to say
    about them, on the page after it."""
    count = ctx["page_1"]["strikes"]
    rest = ctx["strikes"][count:]
    if not _left_out(ctx["strikes"], count)[0]:
        return ""
    notes = "".join(f'<div class="note">{note}</div>' for note in _strike_notes(ctx, True))
    return f"""
<section class="page" data-sec="strikes">
  {_section("Strikes, continued", "Those that page 1<br>has no room for")}
  {_strikes_table(rest, True)}
  {notes}{_as_recorded_line(ctx, "gear")}
  {_foot(ctx['name'], "Strikes, continued")}
</section>"""


def _page_core(ctx: dict[str, Any]) -> str:
    ch, d = ctx["character"], ctx["derived"]
    abilities, level, prof_level = ctx["abilities"], ctx["level"], ctx["proficiency_level"]
    prof = ch.get("proficiencies", {}) or {}
    # Deliberately not called `name`: this function's return is one long
    # f-string evaluated at the end, so any loop variable named `name` in
    # between would silently replace the character's name in the nameplate.
    # That is exactly what happened -- four sheets printed a feat's name as
    # the character's -- so the binding is kept distinct.
    shield, character_name = ctx["shield"], ctx["name"]

    # Modifier is what's actually rolled with -- led in a single row without raw scores.
    abil_html = "".join(
        f'<div class="abil"><div class="k">{_ABILITY_NAMES[k][1]}</div>'
        f'<div class="m">{_mod(m.ability_mod(abilities[k]))}</div></div>'
        for k in _ABILITY_KEYS
    )

    def sk_row(r: dict[str, Any]) -> str:
        has_assurance = r.get("assurance") is not None
        # When an Assurance line follows, the skill's own row gives up its
        # separator so the pair reads as one visual group, with the
        # separator appearing after the Assurance line instead.
        no_line = " noline" if has_assurance else ""
        html = (
            f'<tr><td class="n{no_line}{"" if r["rank"] else " untr"}">{_esc(r["name"])}'
            f'<span class="ka">{r["key"]}</span></td>'
            f'<td class="p{no_line}">{_pips(r["rank"])}</td>'
            f'<td class="t{no_line}{"" if r["rank"] else " untr"}">{_mod(r["total"])}</td></tr>'
        )
        if has_assurance:
            html += (
                '<tr class="sk-assure"><td class="n">Assurance '
                '<span class="ka">10 + PROF</span></td><td class="p"></td>'
                f'<td class="t">{r["assurance"]}</td></tr>'
            )
        return html

    skills = ctx["skills"]
    mid = (len(skills) + 1) // 2
    left_skills = skills[:mid]
    right_skills = skills[mid:]
    left_sk_html = "".join(sk_row(r) for r in left_skills)
    right_sk_html = "".join(sk_row(r) for r in right_skills)
    sk_html = f'<div class="sk-grid"><table class="sk">{left_sk_html}</table><table class="sk">{right_sk_html}</table></div>'

    save_html = "".join(
        f'<div class="statrow"><span class="nm">{label}</span>'
        f"{_pips(prof.get(key, 0) or 0)}"
        f'<span class="rk">{_RANK_ABBR.get(prof.get(key, 0) or 0, "?")}</span>'
        f'<span class="tot">{_mod(d["saves"][key])}</span></div>'
        for key, label in (("fortitude", "Fortitude"), ("reflex", "Reflex"), ("will", "Will"))
    )

    fit = ctx["page_1"]
    strike_html = _strikes_table(ctx["strikes"][:fit["strikes"]], fit["details"]) if fit["strikes"] else ""
    strike_notes = "".join(
        f'<div class="note">{note}</div>'
        for note in _strike_notes(ctx, fit["notes_in_full"], fit["strikes"])
    )

    def mstat(label: str, value: Any) -> str:
        return (
            f'<div class="mstat"><span class="k">{label}</span>' f'<span class="v">{_esc(value)}</span></div>'
        )

    # The armour statistics that always exist, as a labelled grid rather than a
    # sentence: in a column this narrow the prose wrapped mid-value ("Dex cap
    # / +2"), which is exactly where a reader must not have to hunt.
    # `scales` is the feat that gives an item bonus while unarmored, which
    # explorer's clothing doesn't rule out.
    armor, scales = ctx["armor"], d["armor"].get("unarmored_bonus_from")
    if armor:
        ac_cells = (
            mstat("Item", _mod(d["armor"]["item_bonus"] if scales else armor["ac_bonus"]))
            + mstat("Dex cap", _mod(d["armor"]["dex_cap"] if scales else armor["dex_cap"]))
            + mstat("Check", armor["check_penalty"] or 0)
            + mstat("Speed", armor["speed_penalty"] or 0)
        )
    else:
        ac_cells = (
            mstat("Item", _mod(d["armor"]["item_bonus"]) if scales else "—")
            + mstat("Dex cap", _mod(d["armor"]["dex_cap"]) if scales else "—")
            + mstat("Check", 0) + mstat("Speed", 0)
        )

    shield_tile = ""
    if shield:
        # Shield HP is the one defensive number that changes during a fight --
        # Shield Block spends it -- so it gets a box to write in, alongside the
        # fixed values it has to be compared against.
        shield_tile = f"""
        <div class="itemcap">{_shield_caption(shield)}</div>
        <div class="tile">
          <div class="big"><div class="n">{shield['hardness']}</div>
            <div class="k">Hard&shy;ness</div></div>
          <div class="grid2">
            {mstat("AC raised", _mod(shield['ac_bonus']))}
            {mstat("Max HP", shield['hp'])}
            {mstat("Broken at", shield['broken_threshold'])}
            {mstat("Destroyed", 0)}
          </div>
        </div>
        <div class="writerow">
          <span class="k">Shield HP now</span><span class="box"></span>
        </div>"""

    conds = "".join(
        f'<div class="cond"><span class="box"></span>'
        f'<span class="cn">{_esc(n)}</span><span class="ce">{_esc(e)}</span></div>'
        for n, e in _CONDITIONS
    )

    portrait_html = ctx.get("portrait_html") or ""

    # Variants that change what the numbers on this page mean. In the right-hand
    # column because the left one is full on a dense build, and what doesn't
    # fit this page is cut off.
    variant_html = ""
    if in_use := _variants_in_use(ctx):
        # Stamina is lost before Hit Points and regained separately, so it gets
        # its own printed maximum and writing box.
        stamina_html = ""
        if stamina := d.get("stamina"):
            stamina_html = f"""
        <div class="hpboxes">
          <div class="hpbox"><div class="v">{stamina['stamina_points']}</div>
            <div class="k">Stamina</div></div>
          <div class="hpbox write"><div class="v"></div>
            <div class="k">Current</div></div>
          <div class="hpbox write"><div class="v">{_circles(stamina['resolve_points'], "hp")}</div>
            <div class="k">Resolve</div></div>
        </div>"""
        variant_html = f"""
      <div class="block"><div class="block-hd">Variant Rules</div>
        <div class="note"><b>{_esc(in_use)}</b></div>{stamina_html}
      </div>"""

    return f"""
<section class="page{' long' if fit["runs_on"] else ''}" data-sec="core">
  <div class="nameplate">{ctx['logo_html'] or _spiral(30)}
    <h1>{_esc(character_name)}</h1>
    <div class="cls">{_esc(ch.get('class') or '')} {level}
      <small>{_esc(ctx['subclass_label'])}</small></div>
  </div>
  <div class="identity{' pfs' if ch.get('faction') else ''}">
    <div class="f"><div class="lbl">Ancestry &amp; Heritage</div>
      <div class="v">{_esc(ch.get('ancestry') or '—')}{f'<br>{_esc(ch["heritage"])}' if ch.get('heritage') else ''}</div></div>
    <div class="f"><div class="lbl">Background</div>
      <div class="v">{_esc(ch.get('background') or '—')}</div></div>
    <div class="f"><div class="lbl">Deity</div>
      <div class="v">{_esc(ch.get('deity') or '—')}</div></div>
    <div class="f"><div class="lbl">Size / Speed</div>
      <div class="v">{_esc(ch.get('sizeName') or ctx['size'])} &middot;
        {ctx['speed']} ft.{f"<br>{ctx['other_speeds']}" if ctx['other_speeds'] else ""}</div></div>
    <div class="f"><div class="lbl">Languages</div>
      <div class="v sm">{_esc(", ".join(ch.get('languages') or []) or '—')}</div></div>
    <div class="f"><div class="lbl">Hero Points</div>
      <div class="v">{_circles(3)}</div></div>
    {f'<div class="f"><div class="lbl">PFS Faction</div>'
     f'<div class="v">{_esc(ch["faction"])}</div></div>' if ch.get('faction') else ''}
  </div>

  <div class="cols">
    <div class="col">
      <div class="block"><div class="block-hd">Attributes</div>
        <div class="abils">{abil_html}</div></div>
      <div class="block"><div class="block-hd">Defense</div>
        <div class="itemcap">{_armor_caption(ctx)}</div>
        <div class="tile">
          <div class="big"><div class="n">{d['ac']}</div><div class="k">AC</div></div>
          <div class="grid2">{ac_cells}</div>
        </div>{shield_tile}
      </div>
      <div style="display:grid;grid-template-columns:1.05fr 0.95fr;gap:6px;">
        <div class="block"><div class="block-hd">Hit Points</div>
          <div class="hpboxes">
            <div class="hpbox"><div class="v">{d['hp']}</div>
              <div class="k">Full</div></div>
            <div class="hpbox write"><div class="v"></div>
              <div class="k">Current</div></div>
            <div class="hpbox write"><div class="v"></div>
              <div class="k">Temp</div></div>
          </div>
          <div class="track">
            <div class="grp"><span class="lbl">Dying</span>{_circles(4, "hp")}</div>
            <div class="grp"><span class="lbl">Wounded</span>{_circles(3, "hp")}</div>
          </div>
        </div>
        <div class="block"><div class="block-hd">Saving Throws</div>{save_html}</div>
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;">
        <div class="block"><div class="block-hd">Perception &amp; Senses</div>
          <div class="statrow"><span class="nm">Perception</span>
            {_pips(prof.get('perception', 0) or 0)}
            <span class="rk">{_RANK_ABBR.get(prof.get('perception', 0) or 0, '?')}</span>
            <span class="tot">{_mod(d['perception'])}</span></div>
          {f'''<div class="statrow"><span class="nm">Initiative</span>
            <span class="tot">{_mod(d["initiative"])}</span></div>''' if d["initiative"] != d["perception"] else ""}
          {f'<div class="note"><b>Senses</b> {_esc(ctx["vision"])}</div>' if ctx["vision"] else ""}
        </div>
        <div class="block">
          <div class="block-hd">Class DC</div>
          {"".join(
              f'<div class="statrow"><span class="nm">{_esc(cd["label"])}</span>'
              f'{_pips(cd["rank"])}'
              f'<span class="rk">{_RANK_ABBR.get(cd["rank"], "?")}</span>'
              f'<span class="tot">{cd["dc"]}</span></div>'
              for cd in ctx["class_dcs"]
          )}
        </div>
      </div>
      <div class="block">
        <div class="block-hd">Skills <span class="hint">T &middot; E &middot; M &middot; L</span></div>
        {sk_html}
        {f'<div class="sk-foot">{ctx["armor_note"]}</div>' if ctx["armor_note"] else ""}
      </div>
      <div class="block"><div class="block-hd">Strikes</div>
        {strike_html}
        {strike_notes}{_as_recorded_line(ctx, "gear")}
      </div>
    </div>

    <div class="col">
      {portrait_html}{variant_html}
      <div class="block"><div class="block-hd">Conditions
        <span class="hint">tick &middot; write N</span></div>
        <div class="conds">{conds}</div>
      </div>
    </div>
  </div>

</section>"""


# Feats and features used to sit at the foot of this page, fitted by a
# character-count budget that stood in for "how many lines will this wrap to".
# The proxy failed on a dense build -- a level-14 animist with six feat
# categories and eighteen features spilled onto a second sheet anyway -- so
# they now have a page of their own (see _page_advancement), laid out by level
# the way the official sheet does it. That removes the budget, the guesswork,
# and the failure mode together.
#
# No footer on page 1 deliberately. Its content is packed to the margins, and a
# 6pt footer -- an unbreakable box -- was enough to spill a dense build onto a
# second sheet even when everything above it fit. The nameplate at the top of
# the page already identifies the character and the section.


#: How many rows of Strikes, and of what only adds to them at times, page 1
#: explains if it has the room (`_fit_pages`).
_ROOMY_STRIKES, _ROOMY_STRIKE_NOTES = 2, 3

_RECALL_KNOWLEDGE_SKILLS = ("Arcana", "Nature", "Occultism", "Religion")

#: Exploration activity shown when the character record doesn't say -- Search
#: is the one nobody has to think about (Perception vs. traps/secrets while
#: moving at normal speed), so a table with no stated convention defaults to
#: the same activity the core rules use as their own example.
_DEFAULT_EXPLORATION_ACTIVITY = "Search"


def _exploration_activity(ctx: dict[str, Any]) -> str:
    return str(ctx.get("exploration_activity") or _DEFAULT_EXPLORATION_ACTIVITY)


def _tent_tile(label: str, value: Any) -> str:
    return f'<div class="tent-tile"><span class="n">{value}</span>' f'<span class="k">{label}</span></div>'


def _tent_group(heading: str, tiles_html: str) -> str:
    return f'<div class="tent-group"><div class="tent-group-hd">{heading}</div>' f'<div class="tent-group-row">{tiles_html}</div></div>'


def _tent_panel_html(ctx: dict[str, Any]) -> str:
    """One half of the tent card -- see `_page_tent_card`. Built once and
    reused for both panels: the top one is rotated 180deg in CSS so the same
    markup reads right-side up from both sides of the fold, rather than
    generating two copies that could drift out of sync.
    """
    ch, d = ctx["character"], ctx["derived"]

    portrait_uri = ctx.get("portrait_uri")
    portrait_html = (
        f'<img class="tent-portrait" src="{portrait_uri}" alt="{_esc(ctx["name"])}">'
        if portrait_uri
        else '<div class="tent-portrait tent-portrait-blank"></div>'
    )

    saves_html = "".join(
        _tent_tile(label, _mod(d["saves"][key]))
        for key, label in (("fortitude", "Fort"), ("reflex", "Ref"), ("will", "Will"))
    )
    class_dc_html = "".join(_tent_tile(_esc(cd["label"]), cd["dc"]) for cd in ctx["class_dcs"])
    skills_by_name = {r["name"]: r for r in ctx["skills"]}
    recall_html = "".join(
        _tent_tile(name, _mod(skills_by_name[name]["total"]))
        for name in _RECALL_KNOWLEDGE_SKILLS
        if name in skills_by_name
    )

    return f"""
    <div class="tent-content">
      <div class="tent-data">
        <div class="tent-name">
          <h2>{_esc(ctx['name'])}</h2>
          <div class="tent-cls">{_esc(ch.get('class') or '')} {ctx['level']}
            <small>{_esc(ctx['subclass_label'])}</small></div>
        </div>
        <div class="tent-bigrow">
          {_tent_tile("AC", d['ac'])}
          {_tent_tile("Perception", _mod(d['perception']))}
          {_tent_tile("Speed", f"{ctx['speed']} ft")}
        </div>
        {_tent_group("Saves", saves_html)}
        {_tent_group("Class DC", class_dc_html)}
        {_tent_group("Recall Knowledge", recall_html)}
        <div class="tent-exploration">
          <span class="k">Exploration Activity</span>
          <span class="v">{_esc(_exploration_activity(ctx))}</span>
        </div>
      </div>
      <div class="tent-portrait-wrap">{portrait_html}</div>
    </div>"""


def _page_tent_card(ctx: dict[str, Any]) -> str:
    """A fold-in-half table tent: the character's portrait and at-a-glance
    combat stats, printed twice on one physical page so it stands up in front
    of the player readable from both sides.

    Fold along the middle. One panel is rotated 180deg in the flat HTML so
    that once folded, both panels read right-side up from their own side of
    the table, even though only one side of the paper is ever printed.

    The portrait runs the full height of each panel on the right, since it is
    what lets the rest of the table recognise the character at a glance; every
    number to its left -- AC, Perception, Speed, saving throws, every Class
    DC, the four recall-knowledge skills (Arcana, Nature, Occultism,
    Religion), and the character's exploration activity -- is set as large as
    the panel allows, since this card is read from across a table rather than
    held in hand like page 1.
    """
    panel_html = _tent_panel_html(ctx)
    return f"""
<section class="page tent" data-sec="tent-card">
  <div class="tent-panel tent-flip">{panel_html}</div>
  <div class="tent-panel">{panel_html}</div>
</section>"""



def _spell_cells(spell: dict[str, Any]) -> str:
    """The three columns that describe how a spell is cast rather than what it
    does: action cost, range and duration.

    All three are decisions made before the dice come out -- can I reach it,
    is it worth two of my three actions, will it still be running next round
    -- and having them in the slot table means the common case ("what can I
    cast at that thing") is answered without turning to the stat blocks. Used
    by every casting source on the sheet, not just an animist's.
    """
    system = spell.get("system", {}) or {}
    return (
        f'<td class="ac">{_cost_glyphs((system.get("time") or {}).get("value"), default="&mdash;")}'
        f'</td><td class="rg">{_spell_range(spell)}</td>'
        f'<td class="du">{_spell_duration(spell)}</td>'
    )


def _prep_table(
    blocks: list[dict[str, Any]],
    repertoire_shown_elsewhere: frozenset[str] = frozenset(),
    vessel_spells: frozenset[str] = frozenset(),
) -> str:
    """One consolidated slot-usage table spanning every spellcasting source
    on the character -- a class list, its font, focus spells, an
    archetype's repertoire, whatever's present -- rather than a separate
    table per source, so a player checks one place instead of flipping
    between pages. One row per distinct spell occupying a rank's slots,
    tagged with its source and action cost, and a hollow bubble per slot it
    fills -- a spell prepared into more than one slot (a Font with only
    Heal, prepared 4 times) reads as one row with several bubbles rather
    than a repeated stat block later on the page.

    A block named in `repertoire_shown_elsewhere` keeps its rank headers and
    its slot bubbles -- the resource still has to be tracked here -- but drops
    the spell rows beneath them, because something further down the page owns
    that list. Used for an animist's apparition spellcasting, whose repertoire
    prints under the apparition that granted each spell; printing it twice
    costs a page and makes the reader check which copy is current.

    `vessel_spells` names focus spells that are an apparition's vessel spell.
    Those collapse to one placeholder row: an animist's vessel spell is
    whichever apparition is primary, and *"when you Refocus, you can change
    which of your currently attuned apparitions is your primary"* -- so naming
    today's is wrong ten minutes later. The pool and its points still print;
    only the name is deferred to the apparition blocks below.

    Every rank (and the focus pool) opens with a **group header row**, then
    lists its spells beneath it -- one consistent shape down the page. What
    differs is *where the bubbles sit*, because that's what encodes how the
    resource actually works:

    - **Spontaneous / innate:** slots aren't tied to named spells. 2 rank-1
      slots against a 3-spell repertoire means *any two castings from those
      three*, not two of each. Bubbles go **on the group header**, once;
      the spell rows beneath carry none. Putting them per-spell would show
      6 uses where the character has 2.
    - **Focus:** all focus spells draw on one shared point pool, so the
      bubbles likewise sit on the header, once.
    - **Prepared:** a slot really is locked to a named spell, so bubbles
      stay **on the spell rows**. The header carries no bubbles -- just the
      rank's slot count as text, which makes an under-prepared rank visible
      (header says 3 slots, only 2 bubbles below).

    Focus *cantrips* (composition cantrips and the like) cost no Focus
    Point at all, so they're split out of the pool group and shown at will.

    Ordinary cantrips get the same group-header shape, carrying the count and
    the rank they're heightened to -- both facts are true of the whole group,
    and stating them once per group rather than once per cantrip is what keeps
    the header row meaning "here is a resource" all the way down the table.
    """
    # A group header states a resource, not a spell, so its Action, Range and
    # Duration cells are empty -- three cells written once here rather than
    # eight times below.
    blank = "<td></td><td></td><td></td>"
    rows = []
    for block in blocks:
        source = _esc(block["name"])
        kind = block["kind"].lower()
        elsewhere = block["name"] in repertoire_shown_elsewhere
        for r in block["ranks"]:
            if not r["spells"] and not (block.get("collection") and r["slots"]):
                continue
            if kind == "focus":
                pool = block.get("focus_points") or 0
                at_will = sorted({s["name"] for s in r["spells"] if s.get("at_will")})
                pooled = sorted({s["name"] for s in r["spells"] if not s.get("at_will")})
                by_name = {s["name"]: s for s in r["spells"]}
                # Every vessel spell in the pool becomes the same one deferred
                # row, however many apparitions contributed one.
                vessels = [n for n in pooled if n in vessel_spells]
                pooled = [n for n in pooled if n not in vessel_spells]
                if pooled or vessels:
                    lbl = (
                        "Focus pool — any combination below"
                        if len(pooled) + bool(vessels) > 1
                        else "Focus pool"
                    )
                    # "You have just one focus pool", whatever the sources
                    # (Player Core pg. 298), so its points print once.
                    uses = '<span class="dsc">same pool</span>' if block.get("pool_shown") else _circles(pool)
                    rows.append(
                        f'<tr class="grp"><td>{source}</td><td>Focus</td>'
                        f'<td class="nm">{lbl}</td>{blank}'
                        f'<td class="r last">{uses}</td></tr>'
                    )
                    if vessels:
                        rows.append(
                            f'<tr class="sub"><td></td><td></td>'
                            f'<td class="nm">Vessel spell of your primary '
                            f'apparition</td><td colspan="3" class="dsc">'
                            f"see the apparition blocks below</td>"
                            f'<td class="r last"></td></tr>'
                        )
                    for name in pooled:
                        rows.append(
                            f'<tr class="sub"><td></td><td></td>'
                            f'<td class="nm">{_esc(name)}</td>'
                            f"{_spell_cells(by_name[name])}"
                            f'<td class="r last"></td></tr>'
                        )
                for name in at_will:
                    rows.append(
                        f"<tr><td>{source}</td><td>Focus</td>"
                        f'<td class="nm">{_esc(name)}</td>'
                        f"{_spell_cells(by_name[name])}"
                        f'<td class="r last">at will</td></tr>'
                    )
                continue
            if r["rank"] == 0:
                by_name = {s["name"]: s for s in r["spells"]}
                names = sorted(by_name)
                # Every cantrip is cast at the same rank -- half the caster's
                # level, rounded up -- so the rank and the count belong on the
                # group header, said once, rather than repeated in the Uses
                # column against each of five names.
                heightened = by_name[names[0]].get("effective_rank", 0)
                rows.append(
                    f'<tr class="grp"><td>{source}</td><td>Cantrip</td>'
                    f'<td class="nm">At will</td>{blank}'
                    f'<td class="r last"><span class="dsc">{len(names)} known '
                    f"&middot; cast at rank {heightened}</span></td></tr>"
                )
                if elsewhere:
                    continue
                for name in names:
                    rows.append(
                        f'<tr class="sub"><td></td><td></td>'
                        f'<td class="nm">{_esc(name)}</td>'
                        f"{_spell_cells(by_name[name])}"
                        f'<td class="r last"></td></tr>'
                    )
                continue
            counts: dict[str, int] = {}
            by_name: dict[str, dict[str, Any]] = {}
            for spell in r["spells"]:
                counts[spell["name"]] = counts.get(spell["name"], 0) + 1
                by_name.setdefault(spell["name"], spell)
            if kind == "prepared" and not block.get("collection"):
                # Prepared ranks get the same group header as every other
                # source, for a consistent read down the page -- but the
                # bubbles stay on the spell rows, because here a slot really
                # is locked to a named spell. The header instead states the
                # rank's slot count as text, which makes an under-prepared
                # rank visible (3 slots, only 2 bubbles below).
                n = r["slots"] or sum(counts.values())
                rows.append(
                    f'<tr class="grp"><td>{source}</td><td>{r["rank"]}</td>'
                    f'<td class="nm">Prepared</td>{blank}'
                    f'<td class="r last"><span class="dsc">{n} '
                    f'slot{"" if n == 1 else "s"}</span></td></tr>'
                )
                for name in sorted(counts):
                    spell = by_name[name]
                    rows.append(
                        f'<tr class="sub"><td></td><td></td>'
                        f'<td class="nm">{_esc(name)}</td>'
                        f"{_spell_cells(spell)}"
                        f'<td class="r last">{_circles(counts[name])}</td></tr>'
                    )
            else:
                n = r["slots"] or 0
                label = "Any combination below" if len(counts) > 1 else "Slots"
                if elsewhere:
                    label = "Any attuned apparition spell of this rank"
                elif block.get("collection"):
                    label = "Any spell of the collection, of this rank or lower"
                rows.append(
                    f'<tr class="grp"><td>{source}</td><td>{r["rank"]}</td>'
                    f'<td class="nm">{label}</td>{blank}'
                    f'<td class="r last">{_circles(n)}</td></tr>'
                )
                if elsewhere:
                    continue
                for name in sorted(counts):
                    rows.append(
                        f'<tr class="sub"><td></td><td></td>'
                        f'<td class="nm">{_esc(name)}</td>'
                        f"{_spell_cells(by_name[name])}"
                        f'<td class="r last"></td></tr>'
                    )
    if not rows:
        return ""
    return f"""
  <table class="grid preptable">
    <thead><tr><th>Source</th><th>Rank</th><th>Spell</th><th class="ac">Action</th>
      <th class="rg">Range</th><th class="du">Duration</th>
      <th class="r last">Uses</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>"""


def _spellbooks(blocks: list[dict[str, Any]]) -> str:
    """What each source can prepare from, a line for each rank. The rules text
    of these spells is in the sheet only where they are prepared."""
    html = ""
    for block in blocks:
        if not block.get("book"):
            continue
        rows = "".join(
            f'<div><b>{"Cantrips" if rank == 0 else f"Rank {rank}"}</b> '
            f'{_esc(", ".join(sorted(names, key=str.lower)))}</div>'
            for rank, names in block["book"]
        )
        html += f'<div class="spellbook"><h4>{block["book_label"]} &middot; {_esc(block["name"])}</h4>{rows}</div>'
    return html


def _block_dc(block: dict[str, Any], abilities: dict[str, int], prof_level: int | None) -> int | None:
    """A casting block's spell DC, or None if its attribute isn't known."""
    if not block["ability"]:
        return None
    return 10 + m.total_bonus(abilities.get(block["ability"], 10), block["proficiency"] or 0, prof_level)


def _spell_index(ctx: dict[str, Any]) -> list[tuple]:
    """One entry per distinct spell to print a stat block for, carrying the
    rank, multiplicity, source and DC each card's heading needs. Pure
    arithmetic over the already-hydrated blocks."""
    level, prof_level, abilities = ctx["level"], ctx["proficiency_level"], ctx["abilities"]
    order: list[str] = []
    by_name: dict[str, dict[str, Any]] = {}

    # A known spell can occupy more than one slot -- at the same rank, or at
    # a higher one if it's prepared heightened -- and each such preparation
    # is a duplicate of the same known spell, not a distinct one. Collapse
    # to one entry per name with a multiplicity count so its stat block
    # prints once, even across different ranks and casting blocks.
    # Confirmed live: a spell prepared into both its base-rank slot and a
    # much higher heightened slot previously printed two separate cards
    # ("Rank 1" and "Rank 9") for what is mechanically one known spell.
    # When a duplicate is at a different rank, keep the higher one -- the
    # more heightened preparation is the more informative one to show.
    for block in ctx["spellcasting"]:
        dc = _block_dc(block, abilities, prof_level)

        for r in block["ranks"]:
            for spell in r["spells"]:
                name = spell["name"]
                if name not in by_name:
                    order.append(name)
                    by_name[name] = {
                        "spell": spell,
                        "rank": r["rank"],
                        "count": 0,
                        "source": block["name"],
                        "dc": dc,
                    }
                entry = by_name[name]
                entry["count"] += 1
                if r["rank"] > entry["rank"]:
                    entry["spell"] = spell
                    entry["rank"] = r["rank"]
                    entry["source"] = block["name"]
                    entry["dc"] = dc

    entries: list[tuple[str, dict[str, Any], int, int, str, int | None]] = [
        (name, e["spell"], e["rank"], e["count"], e["source"], e["dc"])
        for name, e in ((n, by_name[n]) for n in order)
    ]

    # Every apparition's vessel spell, not just the one the character file
    # happens to record. The slot table now defers the name to "vessel spell of
    # your primary apparition", and a Refocus can make any attuned apparition
    # primary -- so a sheet that carried the rules text for only one of them
    # would send the player to a book for the other two.
    have = set(by_name)
    focus = next((b for b in ctx["spellcasting"] if b["kind"].lower() == "focus"), None)
    if focus is not None:
        focus_dc = _block_dc(focus, abilities, prof_level)
        for app in ctx["apparitions"]:
            spell = app["vessel_spell"]
            if spell is None or spell["entry"] is None or spell["name"] in have:
                continue
            have.add(spell["name"])
            max_rank = min((level + 1) // 2, 10)
            entries.append(
                (
                    spell["name"],
                    {**spell["entry"], "effective_rank": max_rank},
                    max_rank,
                    1,
                    f"Vessel &middot; {app['name']}",
                    focus_dc,
                )
            )
    return entries


# Reading order for the ways a character can hold a spell. Only the ones this
# character actually has get printed -- the official sheet offers a tick-box
# per option because it's filled in by hand, but a rendered sheet knows the
# answer, and printing "not occult, not primal, not spontaneous" tells the
# reader nothing they'd act on. Anything outside this tuple (Focus) still
# prints, sorted after these.
_CASTER_KINDS = ("Prepared", "Spontaneous", "Innate")


def _boost_abilities(ch: dict[str, Any], level: int) -> list[str]:
    """Which abilities (as abbreviations, canonical STR..CHA order) were
    boosted at a given milestone level, from Pathbuilder's own
    `abilities.breakdown` boost history. 1st level folds in every
    creation-time source (ancestry free/fixed, background, class) alongside
    `mapLevelledBoosts["1"]`, since all of those land at character creation
    together; a later level reads only its own `mapLevelledBoosts`
    entry. Returns [] if `breakdown` is missing or malformed -- the caller
    falls back to an unlabeled "Attribute boosts" line rather than guessing.
    """
    breakdown = ch.get("abilities", {}).get("breakdown")
    if not isinstance(breakdown, dict):
        return []
    boosted: set[str] = set()
    sources = []
    if level == 1:
        sources += [
            "ancestryFree",
            "ancestryBoosts",
            "backgroundBoosts",
            "backgroundAbilities",
            "classBoosts",
        ]
    for key in sources:
        src = breakdown.get(key)
        if isinstance(src, list):
            boosted.update(a.lower() for a in src if isinstance(a, str))
    milestones = breakdown.get("mapLevelledBoosts")
    if isinstance(milestones, dict):
        src = milestones.get(str(level))
        if isinstance(src, list):
            boosted.update(a.lower() for a in src if isinstance(a, str))
    return [_ABILITY_NAMES[k][1] for k in _ABILITY_KEYS if k in boosted]


def _skill_increase_levels(class_name: str) -> list[int]:
    """Levels this class grants a Skill Increase, straight from
    `class_progression.skill_increase_levels` (read off the class item
    itself, not derived from the universal 3/5/7/9/.../19 rule -- a class
    can add its own beyond that baseline)."""
    rows = build_tools._fetchall(
        "SELECT skill_increase_levels FROM class_progression WHERE class_slug = ?",
        (build_tools._real_slug("classes", class_name or ""),),
    )
    if not rows or not rows[0]["skill_increase_levels"]:
        return []
    try:
        return json.loads(rows[0]["skill_increase_levels"])
    except (TypeError, ValueError):
        return []


_LORE_NAME_RE = re.compile(r"^[A-Z][A-Za-z'\- ]*\sLore$")


def _level1_skill_training(ch: dict[str, Any], safe: bool) -> tuple[list[str], int]:
    """Skills the character starts trained in at 1st level.

    When `safe` is True -- the character's current level is below its
    class's first Skill Increase level (see `_skill_increase_levels`), and
    no later feat trains a skill (see `_trained_after_level_1`) -- every
    skill or Lore currently trained was necessarily trained at 1st level. In
    that case the character's own current `proficiencies`/`lores` are the
    ground truth and are read directly, naming every one of them (fixed
    grants and free picks alike) with no need to reconcile against a
    computed pick count.

    Otherwise a currently-trained skill might have arrived later instead
    of at 1st level (a Skill Increase can train a brand-new skill, not
    only raise an existing one), so this can only name the *fixed* grants of
    the class, background, heritage and subclass (and any background Lore)
    from the database, falling back to a bare count for the rest -- the class's
    baseline `additional` slots, one per background ChoiceSet skill pick,
    and the level-1 Intelligence modifier if positive (the universal
    trained-skill-count rule; see `_level1_ability_score`'s caller in
    build_tools for why this must be the level-1 score, not the current
    one). That count's specific skill genuinely can't be named: Pathbuilder's
    export format doesn't record which skill a free pick chose, only the
    character's current (possibly since-increased) proficiency rank.
    """
    if safe:
        prof = ch.get("proficiencies", {}) or {}
        named = [skill.capitalize() for skill in sorted(m.KNOWN_SKILLS) if (prof.get(skill, 0) or 0) >= 2]
        named += [label for label, rank in _lore_entries(ch) if rank >= 2]
        return named, 0

    named: list[str] = []
    seen: set[str] = set()
    free = 0

    def add_named(skill: str) -> None:
        # PF2e's initial-proficiencies rule: a fixed grant that would
        # duplicate a skill the character is already trained in instead
        # trains a skill of the player's choice (Player Core, Skills step
        # of character creation) -- confirmed live where a Thaumaturge's
        # class-fixed Occultism collided with its background also fixing
        # Occultism. That replacement skill can't be named from Pathbuilder's
        # export format, so the second grant becomes an uncounted free pick
        # rather than a misleading repeated name.
        nonlocal free
        if skill.lower() in seen:
            free += 1
            return
        seen.add(skill.lower())
        named.append(skill)

    grants, archetypes = build_tools.character_skill_grants(ch)
    class_slug = build_tools._real_slug("classes", ch.get("class") or "")
    class_rows = build_tools._fetchall(
        "SELECT trained_skills FROM class_progression WHERE class_slug = ?",
        (class_slug,),
    )
    if class_rows and class_rows[0]["trained_skills"]:
        # Through the corrections, like every other reader -- the upstream row
        # omits the Ranger's Nature outright. See server/class_skills.py.
        class_trained = class_skills.apply(class_slug, json.loads(class_rows[0]["trained_skills"]), archetypes)
        for skill in class_trained.get("fixed", []) or []:
            if skill:
                add_named(skill.capitalize())
        for lore in class_trained.get("lore", []):
            add_named(lore)
        free += (class_trained.get("additional", 0) or 0) + len(class_trained.get("choice", []))

    background_slug = build_tools._real_slug("backgrounds", ch.get("background") or "")
    bg_rows = build_tools._fetchall(
        "SELECT trained_skills FROM background_boosts WHERE background_slug = ?",
        (background_slug,),
    )
    if bg_rows and bg_rows[0]["trained_skills"]:
        bg_trained = background_skills.apply(
            background_slug, json.loads(bg_rows[0]["trained_skills"]),
            build_tools.background_description(background_slug),
        )
        for skill in bg_trained.get("fixed", []) or []:
            if skill:
                add_named(skill.capitalize())
        # `lore` is a straight copy of the background item's own free text,
        # and isn't always a single clean name (confirmed live: concatenated
        # "UndeadLore " with no space, "X Lore or Y Lore" choice phrasing,
        # even one with a stray markdown "**" prefix). Only name it when it
        # unambiguously reads as one proper Lore name; anything else is a
        # choice or malformed entry, so it becomes an uncounted free pick
        # instead of a wrong or garbled name on the sheet.
        for lore in bg_trained.get("lore", []) or []:
            lore = lore.strip()
            if _LORE_NAME_RE.match(lore) and " or " not in lore and " and " not in lore:
                add_named(lore)
            else:
                free += 1
        free += build_tools.background_skill_picks(background_slug, bg_trained)

    for grant in grants:
        if grant.level == 1 and grant.rank_at(1):
            if grant.name:
                add_named(grant.label())
            else:
                free += 1

    level1_int = build_tools._level1_ability_score(ch, "int")
    if level1_int is None:
        level1_int = m.default_character_abilities(ch).get("int", 10)
    free += max(0, m.ability_mod(level1_int))

    return named, free


# Exports disagree about how to spell a feat's category: Pathbuilder's own
# writes bare lowercase slugs ('classfeature', 'skill'), while the
# hand-authored files in characters/ write prose ('Class Feat', 'Awarded
# Feat'). Normalise the slugs and leave anything already readable alone, so
# one table doesn't mix CLASSFEATURE and CLASS FEAT down the same column.
_ADV_CATEGORIES = {
    "class": "Class feat",
    "classfeature": "Class feature",
    "skill": "Skill feat",
    "general": "General feat",
    "ancestry": "Ancestry feat",
    "heritage": "Heritage",
    "archetype": "Archetype feat",
    "background": "Background",
    "feat": "Feat",
}


def _adv_category(category: str) -> str:
    text = (category or "").strip()
    return _ADV_CATEGORIES.get(text.lower(), text)


def _adv_side(category: str) -> str:
    """Which column of the advancement table a feat belongs in, following the
    official sheet's split: class feats and class features on the right,
    everything else -- ancestry, heritage, background, general, skill, and
    whatever a table calls its bonus feats -- on the left.

    Archetype feats sit on the class side because that is where their slot
    comes from: PF2e archetype feats are taken with class feat slots, not a
    category of their own.

    Some exports name a class feat after its class instead of the generic
    "Class Feat" label (confirmed live: 'Fighter Feat', 'Champion Feat').
    That doesn't contain "class", so without a fallback it lands on the left
    column mislabeled as an ancestry/general/skill feat -- self-contradictory
    against its own category text. Recognized left-side words are checked
    first so this fallback only catches what's left: a `'<Something> Feat'`
    label naming neither a known left-side category nor the generic
    right-side ones.
    """
    c = (category or "").lower()
    if "class" in c or "archetype" in c or "dedication" in c:
        return "class"
    if any(w in c for w in ("ancestry", "general", "skill", "heritage", "awarded", "bonus", "granted")):
        return "ancestry"
    if c.rsplit(" ", 1)[-1:] == ["feat"]:
        return "class"
    return "ancestry"


def _advancement(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per level from 1 to the character's, each with what was gained
    on the left (ancestry/general/skill) and right (class) side.

    Automatic grants are marked as such. Pathbuilder's level-up screen asks
    for the choices only, so a reader reconstructing this build in another
    tool needs to know which lines they will be prompted for and which simply
    happen.
    """
    ch, lib = ctx["character"], ctx["lib"]
    rows = [
        {"level": n, "ancestry": [], "class": [], "skill_increases": []}
        for n in range(1, max(1, ctx["level"]) + 1)
    ]

    def add(level: Any, side: str, label: str, note: str = "") -> None:
        try:
            n = int(level or 1)
        except (TypeError, ValueError):
            n = 1
        if not (1 <= n <= len(rows) and label):
            return
        # Several exports record the heritage both as the `heritage` field and
        # again as a Heritage-category feat. One line per thing gained.
        if any(i["label"].lower() == label.lower() for i in rows[n - 1][side]):
            return
        rows[n - 1][side].append({"label": label, "note": note})

    # Level 1 carries the character's identity before any chosen feat.
    for label, note in (
        (ch.get("ancestry"), "Ancestry"),
        (ch.get("heritage"), "Heritage"),
        (ch.get("background"), "Background"),
    ):
        if label:
            add(1, "ancestry", str(label), note)

    for feat in ch.get("feats", []) or []:
        if not (isinstance(feat, (list, tuple)) and feat):
            continue
        name = str(feat[0])
        category = str(feat[2]) if len(feat) > 2 and feat[2] else "Feat"
        chosen = str(feat[1]) if len(feat) > 1 and feat[1] else ""
        level = feat[3] if len(feat) > 3 else 1
        cat_key = category.strip().lower()
        if cat_key in ("skill increase", "skill training"):
            # A named Skill Increase, or a feat's own text granting brand-new
            # training in a specific skill (e.g. an archetype dedication's
            # "trained in Stealth or Thievery" -- "Skill Training" is this
            # project's own convention for that, parallel to "Skill
            # Increase", used when the grant genuinely can't be derived from
            # this project's data: some dedication grants are conditional on
            # the character's proficiency state *before* the feat was taken,
            # e.g. Rogue Dedication's "if already trained in both Stealth and
            # Thievery, train an additional skill instead" -- which a
            # snapshot export has no way to check) -- is a mechanical grant
            # like an attribute boost, not a chosen feat. It belongs with the
            # boost/training lines on the Advancement page (same visual
            # treatment, same "structural, not a pick from a list" meaning),
            # not blended into the feat column looking like one more feat
            # card. Pulled out here rather than through `add()`, and the
            # leading "Skill Increase: "/"Skill Training: " prefix (this
            # project's own naming convention, not Pathbuilder's) is
            # stripped since the skill reads better inline with its tier
            # change/source than repeated as a prefix.
            try:
                n = int(level or 1)
            except (TypeError, ValueError):
                n = 1
            if 1 <= n <= len(rows):
                skill = re.sub(rf"^\s*{re.escape(cat_key)}\s*:\s*", "", name, flags=re.IGNORECASE).strip()
                is_increase = cat_key == "skill increase"
                granted = len(feat) > 4 and feat[4] == character_replay.GRANTED_SKILL
                row = {
                    "label": "Automatic increase" if granted and is_increase
                    else "Skill increase" if is_increase else "Skill training",
                    "skill": skill or name,
                    "note": chosen,
                    "is_increase": is_increase,
                    # Not a pick: replay adds these for the heritage, class
                    # features and subclass options.
                    "granted": granted,
                }
                same = next(
                    (r for r in rows[n - 1]["skill_increases"]
                     if n > 1 and granted and r["granted"] and (r["label"], r["note"]) == (row["label"], chosen)),
                    None,
                )
                if same:
                    same["skill"] += f", {row['skill']}"
                else:
                    rows[n - 1]["skill_increases"].append(row)
            continue
        label = _adv_category(category)
        # A recorded note can run to a paragraph of build rationale (confirmed
        # live: a feat like Emblazon Armament). One clause of it identifies
        # the choice; the feat's own card on the Features page carries the
        # rest verbatim.
        note = label if not chosen else f"{label} &mdash; {_esc(_clip(chosen, 52))}"
        add(level, _adv_side(category), name, note)

    for feature in ctx["class_features"]:
        add(feature.get("granted_level"), "class", feature["name"], "Automatic")
    for feature in ctx["subclasses"]:
        add(feature["granted_level"], "class", feature["name"], "Chosen")
    return rows


def _trained_after_level_1(ctx: dict[str, Any], rows: list[dict[str, Any]]) -> bool:
    """Whether something gained above 1st level trains a skill: training
    recorded on a later row, or a later feat whose text grants it (Rogue
    Dedication at 2nd level). Skill increases are the caller's to check."""
    if any(not si["is_increase"] for r in rows[1:] for si in r["skill_increases"]):
        return True
    for feat in ctx["character"].get("feats", []) or []:
        if not (isinstance(feat, (list, tuple)) and len(feat) > 3 and feat[0]):
            continue
        try:
            later = 1 < int(feat[3] or 1) <= len(rows)
        except (TypeError, ValueError):
            continue
        if not later or str(feat[2] or "").strip().lower() == "skill increase":
            continue
        entry = ctx["lib"].get(str(feat[0]), "feat", quiet=True)
        if entry and feat_skill_grants.parse(entry["desc_html"])["grants"]:
            return True
    return False


def _page_advancement(ctx: dict[str, Any]) -> str:
    """The character's feats and class features as a level-by-level table,
    following the official sheet's second page: ancestry, general and skill
    feats down one column, class abilities down the other, one row per level.

    This is where feats live now. They used to be squeezed into the foot of
    page 1 under a length budget; giving them their own page is what lets a
    dense build print correctly without tuning constants per character."""
    rows = _advancement(ctx)
    if not any(r["ancestry"] or r["class"] for r in rows):
        return ""

    ch = ctx["character"]
    gradual_boosts = variants.GRADUAL_BOOSTS in ctx["variant_rules"]
    boost_levels = variants.boost_levels(ctx["variant_rules"])
    skill_inc_levels = set(_skill_increase_levels(ch.get("class") or ""))
    # Below the class's first Skill Increase level, only a feat can have
    # trained a skill since 1st level. If none has, the current proficiencies
    # can be read directly and named in full rather than falling back to a
    # bare pick count -- see _level1_skill_training.
    training_safe = ctx["level"] < min(skill_inc_levels, default=2) and not _trained_after_level_1(ctx, rows)

    def cell(items: list[dict[str, str]], extra: list[str] | None = None) -> str:
        html = "".join(
            f'<div class="adv-item">{_esc(i["label"])}'
            f'{f"<span class=\'cat\'>{i["note"]}</span>" if i["note"] else ""}'
            f"</div>"
            for i in items
        )
        for line in extra or []:
            html += f'<div class="adv-boost">{line}</div>'
        return html or '<span class="adv-none">&mdash;</span>'

    def ancestry_extra(r: dict[str, Any]) -> list[str]:
        extra = []
        boosted = _boost_abilities(ch, r["level"])
        # Also one at a level that has none, so that what the scores include shows.
        if boosted or r["level"] in boost_levels:
            line = "Attribute boost" if gradual_boosts and r["level"] > 1 else "Attribute boosts"
            extra.append(f"{line} ({', '.join(boosted)})" if boosted else line)
        if gradual_boosts and r["level"] == 1:
            extra.append("Gradual Attribute Boosts active (one boost at each of levels 2-5, 7-10, 12-15 and 17-20)")
        # Training recorded against this level by the character's own plan.
        # The native format names every free pick; only a Pathbuilder export,
        # which records ranks rather than choices, has to fall back to a count.
        recorded = [si for si in r["skill_increases"] if not si["is_increase"]]
        if r["level"] == 1:
            named, free = _level1_skill_training(ch, training_safe)
            # Each named pick displaces one of the counted free slots, so the
            # line reads "Athletics, Nature" rather than "Athletics, Nature,
            # +2 free" for the same two choices. When the current
            # proficiencies were read directly, the picks are named already.
            known = {m.lore_topic(n) for n in named}
            picks = [si["skill"] for si in recorded if m.lore_topic(si["skill"]) not in known]
            named = named + picks
            free = max(0, free - len(picks))
            parts = [_esc(n) for n in named] + ([f"+{free} free"] if free else [])
            if parts:
                extra.append(f"Skill training ({', '.join(parts)})")
        for si in r["skill_increases"]:
            if r["level"] == 1 and si in recorded:
                continue  # already named on the level-1 training line above
            # Clipped like the feat lines: a recorded note is often a
            # paragraph of build rationale, and the whole of it in a table cell
            # pushes the row off the page.
            note = f" ({_esc(_clip(si['note'], 52))})" if si["note"] else ""
            extra.append(f"{si['label']}: {_esc(si['skill'])}{note}")
        if r["level"] in skill_inc_levels and not any(
            si["is_increase"] and not si["granted"] for si in r["skill_increases"]
        ):
            extra.append("Skill increase")
        return extra

    body = "".join(
        f'<tr><td class="lvl">{r["level"]}</td>'
        f'<td>{cell(r["ancestry"], ancestry_extra(r))}</td>'
        f'<td class="col last">{cell(r["class"])}</td></tr>'
        for r in rows
    )
    return f"""
<section class="page" data-sec="advancement">
  {_section("Advancement", "Every feat and class feature,<br>in the order they were gained")}
  <table class="grid adv">
    <thead><tr><th class="lvl">Level</th>
      <th>Ancestry, general and skill feats</th>
      <th class="col last">Class abilities</th></tr></thead>
    <tbody>{body}</tbody>
  </table>
  <div class="note">Full rules text for every entry is on the Features page.
    Lines marked <b>automatic</b> are granted by the class rather than chosen,
    so no level-up screen will ask for them.</div>
  {_foot(ctx['name'], "Advancement")}
</section>"""


# "Primary Apparition: Witness to Ancient Battles" / "Attuned Apparition: ..."
# / "Bench Apparition: ..." -- the convention already used in characters/.
_APPARITION_RE = re.compile(
    r"^(primary|attuned|bench|second|third|fourth)\s+apparition\s*:\s*(.+)$", re.IGNORECASE
)
_APPARITION_SKILLS_RE = re.compile(r"Apparition Skills? (.+?) Apparition Spells")
_APPARITION_SPELLS_RE = re.compile(r"Apparition Spells (.+?) Vessel Spell")
_APPARITION_VESSEL_RE = re.compile(r"Vessel Spell (.+?)(?= Avatar|$)")
_APPARITION_RANK_RE = re.compile(
    r"(Cantrip|\d+(?:st|nd|rd|th))\s+(.+?)(?=\s+(?:Cantrip|\d+(?:st|nd|rd|th))\s+|$)"
)


def _apparitions(
    character: dict[str, Any], conn, lib: _Library, abilities: dict[str, int], prof_level: int | None,
    totals: dict[str, int],
) -> list[dict[str, Any]]:
    """An animist's apparitions, each with what attuning to it grants.

    An animist chooses which apparitions to attune during daily preparations,
    and -- the part that decides how this prints -- *"when you Refocus, you
    can change which of your currently attuned apparitions is your primary"*.
    The primary grants the vessel focus spell, so which vessel spell is live
    changes every ten minutes. Printing only today's primary would be wrong
    by one Refocus, so every apparition the character records gets a block
    with its own tick boxes.

    Everything but the names is derived. Each apparition's entry states its
    lore skills, its spell per rank and its vessel spell in a regular format,
    and the character's apparition repertoire is exactly the union of the
    attuned ones -- so the character file records names and nothing else.
    Two entries upstream write "Apparition Skill" singular, hence the `s?`.

    Each apparition's Lores carry their roll modifier, because this block is
    now the only place they appear: they are training the character has only
    while attuned, so the page-1 skills table -- which means "training I
    always have" -- leaves them out. Lore is Intelligence-based and the class
    grants it at trained, but a rank recorded against the Lore in the
    character file wins, since a skill increase spent there is real. `totals`
    are the modifiers of the recorded ones (`calculate_derived_stats`' `lores`).

    Every spell is resolved through the library so the block can print its
    action cost, range and duration alongside the name.
    """
    recorded = {label.lower(): rank for label, rank in _lore_entries(character)}

    def lore_rows(names: str) -> list[dict[str, Any]]:
        rows = []
        for raw in names.split(","):
            label = raw.strip()
            if not label:
                continue
            rank = recorded.get(label.lower(), 2)
            rows.append(
                {
                    "name": label,
                    "rank": rank,
                    "total": totals.get(m.lore_label(label), m.total_bonus(abilities["int"], rank, prof_level)),
                }
            )
        return rows

    def spell(rank_label: str, name: str) -> dict[str, Any]:
        return {"rank": rank_label, "name": name, "entry": lib.get(name, "spell")}

    found: list[dict[str, Any]] = []
    for special in character.get("specials", []) or []:
        match = _APPARITION_RE.match(str(special).strip())
        if not match:
            continue
        role, name = match.group(1).lower(), match.group(2).strip()
        row = conn.execute(
            "SELECT name, description FROM entries "
            "WHERE name = ? COLLATE NOCASE AND other_tags LIKE '%animist-apparition%'",
            (name,),
        ).fetchone()
        if row is None:
            continue
        text = re.sub(r"@UUID\[[^\]]*\]\{([^}]*)\}", r"\1", re.sub(r"<[^>]+>", " ", row["description"] or ""))
        text = re.sub(r"\s+", " ", text)
        skills = _APPARITION_SKILLS_RE.search(text)
        spells = _APPARITION_SPELLS_RE.search(text)
        vessel = _APPARITION_VESSEL_RE.search(text)
        by_rank = _APPARITION_RANK_RE.findall(f"{spells.group(1)} ") if spells else []
        vessel_name = vessel.group(1).strip() if vessel else ""
        found.append(
            {
                "name": row["name"],
                # "second"/"third"/"fourth apparition" name the class features that
                # grant extra slots, not a different kind of attunement.
                "primary": role == "primary",
                "bench": role == "bench",
                "lores": skills.group(1).strip() if skills else "",
                "lore_rows": lore_rows(skills.group(1) if skills else ""),
                "vessel": vessel_name,
                "vessel_spell": spell("Vessel", vessel_name) if vessel_name else None,
                "spells": [spell(rank, name.strip()) for rank, name in by_rank],
            }
        )
    return found


_REQUIREMENTS_RE = re.compile(r"Requirements? (.+?)(?=\s+(?:Trigger|Frequency|Effect)\b|$)")
_LORE_RE = re.compile(r"\b([A-Z][\w'-]*(?:[ -][A-Z][\w'-]*)*) Lore\b")


def _wandering_feats(
    character: dict[str, Any], apparitions: list[dict[str, Any]], conn
) -> list[dict[str, Any]]:
    """Each wandering feat the character has taken, with every option that
    slot could hold instead.

    The wandering trait (War of Immortals pg. 222): *"When you make your daily
    preparations, you can retrain any wandering feat you know for any other
    wandering feat available at the level you took the exchanged feat."* So a
    wandering feat is not a decision made once at 6th level -- it is a slot
    re-chosen every morning, exactly like prepared spells and attunement, and
    printing only today's pick makes the sheet wrong by one night's sleep.

    Which options are actually legal depends on that morning's attunement:
    most wandering feats require an attuned apparition granting a particular
    Lore ("Your attuned apparition grants Battlegrounds Lore or Volcano
    Lore"). The apparitions are already parsed for their own block, so each
    option can be marked against the character's recorded attunement rather
    than leaving the player to cross-reference two lists by hand.
    """
    attuned_lores = {
        lore.strip().lower()
        for app in apparitions
        if not app["bench"]
        for lore in app["lores"].split(",")
        if lore.strip()
    }
    slots = []
    for feat in character.get("feats", []) or []:
        if not (isinstance(feat, (list, tuple)) and feat):
            continue
        row = conn.execute(
            "SELECT name, level, traits FROM entries WHERE name = ? COLLATE NOCASE " "AND pack = 'feats'",
            (str(feat[0]),),
        ).fetchone()
        if row is None or "wandering" not in json.loads(row["traits"] or "[]"):
            continue
        try:
            slot_level = int(feat[3]) if len(feat) > 3 and feat[3] else row["level"]
        except (TypeError, ValueError):
            slot_level = row["level"]
        options = []
        for candidate in conn.execute(
            "SELECT name, level, description FROM entries WHERE pack = 'feats' "
            "AND traits LIKE '%wandering%' AND level <= ? ORDER BY level, name",
            (slot_level,),
        ):
            text = re.sub(
                r"@UUID\[[^\]]*\]\{([^}]*)\}", r"\1", re.sub(r"<[^>]+>", " ", candidate["description"] or "")
            )
            text = re.sub(r"\s+", " ", text)
            match = _REQUIREMENTS_RE.search(text)
            # Only an apparition-skill requirement gates *selection*; a feat
            # whose Requirements line is about something else (Apparition
            # Cloud wants your familiar adjacent) is always selectable.
            lores = _LORE_RE.findall(match.group(1)) if match else []
            needed = [f"{lore} Lore" for lore in lores]
            options.append(
                {
                    "name": candidate["name"],
                    "level": candidate["level"],
                    "needs": needed,
                    "available": (not needed) or any(n.lower() in attuned_lores for n in needed),
                    "selected": candidate["name"].lower() == str(feat[0]).lower(),
                }
            )
        slots.append({"taken": row["name"], "level": slot_level, "options": options})
    return slots


def _wandering_blocks(ctx: dict[str, Any]) -> str:
    """One block per wandering feat slot: every option it could hold, a bubble
    on the one selected, and each option's apparition gate checked against the
    attunement recorded above it."""
    slots = ctx["wandering"]
    if not slots:
        return ""
    blocks = ""
    for slot in slots:
        rows = ""
        for opt in slot["options"]:
            needs = " &middot; ".join(_esc(n) for n in opt["needs"]) or "no apparition requirement"
            rows += (
                f'<div class="wrow{"" if opt["available"] else " off"}">'
                f'<span class="bub{" on" if opt["selected"] else ""}"></span>'
                f'<span class="wnm">{_esc(opt["name"])}</span>'
                f'<span class="wlv">{opt["level"]}</span>'
                f'<span class="wrq">{needs}</span></div>'
            )
        blocks += f"""
  <div class="appar">
    <div class="ahd"><span class="anm" style="margin-left:0">Wandering feat
      &mdash; level {slot['level']} slot</span>
      <span class="aves">Today &middot; {_esc(slot['taken'])}</span></div>
    <div class="wlist">{rows}</div>
  </div>"""
    return f"""
  <div class="sub">Wandering feats</div>
  <div class="note">A wandering feat can be retrained for any other at your
    slot's level during daily preparations. Greyed options need a Lore your
    attuned apparitions don't currently grant.</div>
  {blocks}"""


def _apparition_blocks(ctx: dict[str, Any]) -> str:
    """One block per apparition: empty tick boxes for primary and attuned, the
    Lores attuning grants with their roll modifiers, and a spell table in the
    same shape as the slot table above it.

    Nothing is pre-ticked. Attunement is chosen at the table during daily
    preparations and the primary can move on any Refocus, so a printed tick
    would be a guess the player has to notice and correct; empty boxes are the
    menu they fill in.

    The Lores live here rather than in the page-1 skills table because they
    arrive and leave with the attunement, and their modifiers are printed so
    that ticking a box is all it takes to have a rollable number.
    """
    apparitions = ctx["apparitions"]
    if not apparitions:
        return ""
    max_rank = min((ctx["level"] + 1) // 2, 10)

    def castable(rank_label: str) -> bool:
        if rank_label.lower() == "cantrip":
            return True
        return int(re.sub(r"\D", "", rank_label) or 0) <= max_rank

    def row(spell: dict[str, Any], rank_label: str, cls: str = "") -> str:
        entry = spell["entry"]
        cells = (
            _spell_cells(entry)
            if entry
            else '<td class="ac">&mdash;</td><td class="rg">&mdash;</td>' '<td class="du">&mdash;</td>'
        )
        attr = f' class="{cls}"' if cls else ""
        return (
            f'<tr{attr}><td class="rk">{_esc(rank_label)}</td>'
            f'<td class="nm">{_esc(spell["name"])}</td>{cells}</tr>'
        )

    blocks = ""
    for app in apparitions:
        rows = ""
        if app["vessel_spell"]:
            rows += row(app["vessel_spell"], "Vessel", "ves")
        for spell in app["spells"]:
            if castable(spell["rank"]):
                label = "C" if spell["rank"].lower() == "cantrip" else spell["rank"]
                rows += row(spell, label)
        lores = (
            " &middot; ".join(
                f'{_esc(lore["name"])} <b>{_mod(lore["total"])}</b>' for lore in app["lore_rows"]
            )
            or "&mdash;"
        )
        blocks += f"""
  <div class="appar">
    <div class="ahd">
      <span class="tick"></span>Primary
      <span class="tick"></span>Attuned
      <span class="anm">{_esc(app['name'])}</span>
    </div>
    <div class="alore">Lore while attuned &mdash; {lores}</div>
    <table class="grid apptable">
      <thead><tr><th class="rk">Rank</th><th>Spell</th><th class="ac">Action</th>
        <th class="rg">Range</th><th class="du last">Duration</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
  </div>"""
    return f"""
  <div class="sub">Apparitions</div>
  <div class="note">Attuned at daily preparations; the primary can change on
    any Refocus, which changes your vessel spell. Tick today's. The vessel
    spell of whichever apparition is primary is the focus spell in the pool
    above; its Lores are skills only while it is attuned.</div>
  {blocks}"""


def _casting_groups(ctx: dict[str, Any]) -> list[tuple[tuple, dict[str, Any]]]:
    """The character's casting entries gathered into one group per set of
    statistics, as `((tradition, attribute, proficiency), group)` pairs.

    Grouped by that triple rather than one group per entry in `spellCasters`,
    because the triple is what the numbers are made of: a cleric's spell list
    and their divine font are two entries with one statistic between them, and
    printing the same DC twice under two headings invites the reader to look
    for a difference that isn't there. The sources sharing a group are named
    on its band.

    Innate casting sorts first. Everything else on the page was studied,
    prepared or bargained for; innate spells are the ones the character simply
    has, so they read as part of who they are rather than as today's
    loadout. The sort is stable, so within each of the two buckets the
    character's own order is preserved.
    """
    groups: dict[tuple[str, str, int], dict[str, Any]] = {}
    for block in ctx["spellcasting"]:
        key = (block["tradition"], block["ability"], block["proficiency"] or 0)
        group = groups.setdefault(key, {"names": [], "kinds": set(), "blocks": []})
        group["names"].append(block["name"])
        group["kinds"].add(block["kind"])
        group["blocks"].append(block)
    return sorted(groups.items(), key=lambda kv: 0 if "Innate" in kv[1]["kinds"] else 1)


def _casting_band(ctx: dict[str, Any], key: tuple, group: dict[str, Any]) -> str:
    """Tradition, spell attack, spell DC and proficiency for one group.

    The arithmetic is spelled out -- attribute, level, proficiency -- since
    this sits on a reference page, and a player checking a DC against a
    memory of it wants to see which part disagrees.
    """
    tradition, ability, rank = key
    prof_level, abilities = ctx["proficiency_level"], ctx["abilities"]
    mod = m.ability_mod(abilities.get(ability, 10))
    bonus = m.total_bonus(abilities.get(ability, 10), rank, prof_level)
    key_lbl = _ABILITY_NAMES.get(ability, ("", ability.upper()))[1]
    rank_lbl = _RANK_NAME.get(rank, "?")
    # The proficiency term carries its own bonus rather than just its name,
    # so the parts visibly sum to the figure above them: 4 + 2 + 2 = 8.
    level_lbl = "" if prof_level is None else f"level {prof_level} &middot; "
    drv = f"{key_lbl} {_mod(mod)} &middot; {level_lbl}{rank_lbl.lower()} {_mod(rank)}"
    attack, dc, dc_drv = _mod(bonus), str(10 + bonus), f"10 base &middot; {drv}"
    if not ability:
        attack = dc = "&mdash;"
        drv = dc_drv = "casting attribute not recorded"
    order = {k: i for i, k in enumerate(_CASTER_KINDS)}
    kinds = sorted(group["kinds"], key=lambda k: (order.get(k, 99), k))
    style = " &middot; ".join(_esc(x) for x in (tradition, *kinds) if x)
    return f"""
  <div class="castband">
    <div class="crow"><span class="clbl">Tradition</span>
      <span class="style">{style}</span>
      <span class="names">{" &middot; ".join(_esc(n) for n in group["names"])}</span>
    </div>
    <div class="crow"><span class="clbl">Statistics</span>
      <span class="cstat"><span class="k">Spell attack</span>
        <span class="v">{attack}</span>
        <span class="d">{drv}</span></span>
      <span class="cstat"><span class="k">Spell DC</span>
        <span class="v">{dc}</span>
        <span class="d">{dc_drv}</span></span>
      <span class="cstat"><span class="k">Proficiency</span>
        <span class="v">{_pips(rank)}</span>
        <span class="d">{_esc(rank_lbl)}</span></span>
    </div>
  </div>"""


def _page_spell_slots(ctx: dict[str, Any]) -> str:
    """The slot tables alone -- what's prepared, what's left to cast. Kept
    apart from the spell descriptions and placed among the quick-reference
    pages because it is consulted constantly during play and marked up as
    slots are spent, while the descriptions behind it are looked at once and
    would otherwise bury it under a dozen pages.

    One band and one table per set of statistics, each table listing only the
    spells its band's numbers apply to. A single combined table under stacked
    bands made the reader carry "which DC governs this row" down the page for
    themselves -- fine for a cleric whose two entries share a statistic, wrong
    for a magus whose innate cantrips are cast off a different attribute
    entirely."""
    if not ctx["spellcasting"]:
        return ""
    groups = _casting_groups(ctx)
    # An animist's apparition repertoire is printed under the apparition that
    # granted each spell, further down the page, so the slot table keeps the
    # bubbles and drops the duplicate list.
    elsewhere = frozenset(
        block["name"]
        for _, group in groups
        for block in group["blocks"]
        if ctx["apparitions"] and "apparition" in block["name"].lower()
    )
    # Likewise the vessel spell, which is whichever apparition is primary at
    # the moment and so is named only in the apparition blocks.
    vessels = frozenset(app["vessel"] for app in ctx["apparitions"] if app["vessel"])
    body = ""
    for key, group in groups:
        body += (
            f'<div class="castgroup">{_casting_band(ctx, key, group)}'
            f'{_prep_table(group["blocks"], elsewhere, vessels)}{_spellbooks(group["blocks"])}</div>'
        )
    body += _apparition_blocks(ctx) + _wandering_blocks(ctx)
    return f"""
<section class="page" data-sec="spellcasting">
  {_section("Spellcasting", "Statistics, slots and<br>what is left to cast")}
  {body or '<div class="rules"><p>No spells recorded.</p></div>'}{_as_recorded_line(ctx, "spells")}
  {_foot(ctx['name'], "Spellcasting")}
</section>"""


def _page_spells(ctx: dict[str, Any]) -> str:
    blocks = ctx["spellcasting"]
    if not blocks:
        return ""
    multi_source = len(blocks) > 1

    # Stat blocks run alphabetically by name across every source combined, not
    # grouped by rank or source -- the slot table earlier in the sheet is where
    # "what's in which slot" lives, so this list is purely for looking a spell
    # up. Each card's kicker still carries its rank/source so it's unambiguous
    # once you're looking at the spell itself.
    entries = _spell_index(ctx)

    cards = ""
    for name, spell, spell_rank, count, source, dc in sorted(entries, key=lambda e: e[0].lower()):
        rank_lbl = "Cantrip" if "cantrip" in spell["traits"] else f"Rank {spell_rank}"
        if count > 1:
            rank_lbl += f" ×{count}"
        kicker = f"{source} · {rank_lbl}" if multi_source else rank_lbl
        cards += _card(
            spell,
            kicker=kicker,
            cost=(spell["system"].get("time") or {}).get("value"),
            spell_rank=spell.get("effective_rank"),
            meta=_spell_meta(spell, dc),
        )

    return f"""
<section class="page" data-sec="spells">
  {_section("Spells", "Full rules text, alphabetical<br>"
                      "across every casting source")}
  {f'<div class="cards-flow">{cards}</div>' if cards else '<div class="rules"><p>No spells recorded.</p></div>'}
  {_foot(ctx['name'], "Spells")}
</section>"""


def _deity_card(info: dict[str, Any]) -> str:
    """Full deity block. Omitted entirely for a character who follows no
    deity; for one whose deity isn't in the rules data, a labelled block with
    ruled lines to fill in by hand, since a home-game pantheon is a legitimate
    thing for a sheet to carry."""
    if info["status"] == "none":
        return ""

    if info["status"] == "unrecognized":
        rows = "".join(
            f'<tr><td class="dl">{label}</td>' f'<td class="dv"><span class="fill"></span></td></tr>'
            for label in (
                "Divine Font",
                "Divine Sanctification",
                "Divine Skill",
                "Favored Weapon",
                "Domains",
                "Edicts",
                "Anathema",
            )
        )
        return f"""
  <article class="card deity">
    <div class="card-hd"><h3>{_esc(info['recorded'])}</h3>
      <span class="rank">Deity</span></div>
    <div class="rules"><p>Recorded on this character but not present in the
      rules data &mdash; a home-game or non-standard pantheon. Its details are
      left blank to fill in.</p></div>
    <table class="deityfacts">{rows}</table>
  </article>"""

    entry = info["entry"]
    rows = "".join(
        f'<tr><td class="dl">{label}</td><td class="dv">{value}</td></tr>' for label, value in info["facts"]
    )
    symbol = f'<img class="symbol" src="{info["symbol_uri"]}" alt="">' if info.get("symbol_uri") else ""
    return f"""
  <article class="card deity">
    <div class="card-hd"><h3>{_esc(entry['name'])}</h3>
      <span class="rank">{_esc(info.get('category', 'deity').title())}</span></div>
    <div class="deitybody">{symbol}
      <table class="deityfacts">{rows}</table></div>
    <div class="rules">{_rules_html(entry.get('desc_html', ''))}</div>
    <div class="src">{_esc(entry.get('source_book') or '')}</div>
  </article>"""


def _page_skill_actions(ctx: dict[str, Any]) -> str:
    actions = ctx["skill_actions"]
    if not actions:
        return ""
    # The kicker names the skill (or skills) that unlocked the action, which
    # is also what makes the page scannable: the reader arrives from the
    # skills table on page 1 knowing the skill, not the action. Alphabetical
    # by action name, because this is a reference page -- you come to it
    # already knowing what you want to look up.
    cards = "".join(
        _card(a, kicker=", ".join(a["skills"])) for a in sorted(actions, key=lambda a: a["name"].casefold())
    )
    return f"""
<section class="page" data-sec="skill-actions">
  {_section("Skill Actions",
            "Actions your training unlocks; those anyone<br>"
            "can attempt, and downtime, are omitted")}
  <div class="cards-flow">{cards}</div>
  {_foot(ctx['name'], "Skill Actions")}
</section>"""


def _page_features(ctx: dict[str, Any]) -> str:
    ch, lib = ctx["character"], ctx["lib"]
    cards = _deity_card(ctx["deity"])

    ancestry = lib.get(ch.get("ancestry") or "", "ancestry")
    if ancestry:
        stats = ctx["ancestry_stats"]
        if stats:
            cards += f"""
  <article class="card plain tight">
    <div class="card-hd"><h3>{_esc(ancestry['name'])} &mdash; ancestry statistics</h3></div>
    <div class="rules"><p><strong>Hit Points</strong> {stats['hp']}
      &nbsp;&middot;&nbsp; <strong>Size</strong> {_esc(ctx['size'])}
      &nbsp;&middot;&nbsp; <strong>Speed</strong> {", ".join(filter(None, (f"{ctx['speed']} ft.", ctx['other_speeds'])))}
      &nbsp;&middot;&nbsp; <strong>Senses</strong> {_esc(stats['vision'])}
      &nbsp;&middot;&nbsp; <strong>Languages</strong>
      {_esc(", ".join(ch.get('languages') or []) or '—')}</p></div>
  </article>"""
        cards += _card(ancestry, kicker="Ancestry")

    heritage = lib.get(ch.get("heritage") or "", "heritage")
    if heritage:
        cards += _card(heritage, kicker="Heritage")

    background = lib.get(ch.get("background") or "", "background")
    if background:
        cards += _card(background, kicker="Background")

    # Alphabetical from here on. The level a feature arrived at is still on
    # its kicker, and the advancement table already tells the story in level
    # order; this page is the one you search by name mid-encounter.
    for feature in sorted(ctx["class_features"], key=lambda f: f["name"].casefold()):
        cards += _card(feature, kicker=f"Class, level {feature['granted_level']}")
    for feature in sorted(ctx["subclasses"], key=lambda f: f["name"].casefold()):
        level = feature["granted_level"]
        cards += _card(feature, kicker="Chosen" if level == 1 else f"Chosen, level {level}")

    feats = []
    for feat in ch.get("feats", []) or []:
        if not (isinstance(feat, (list, tuple)) and feat):
            continue
        name = str(feat[0])
        note = str(feat[1]) if len(feat) > 1 and feat[1] else ""
        cat = str(feat[2]) if len(feat) > 2 and feat[2] else "Feat"
        lvl = feat[3] if len(feat) > 3 and feat[3] else None
        feats.append((name, note, cat, lvl))
    feats.sort(key=lambda f: (f[3] or 0, f[0]))

    # Collected as (heading, html) and sorted at the end rather than
    # concatenated in order, so that a feat handed over by a wrapper files
    # under its own name -- Combat Grab under C -- instead of trailing the
    # Advanced Maneuver that granted it. Its kicker still says where it came
    # from.
    feat_entries: list[tuple[str, str]] = []
    # Names the character records for themselves, so a feat handed over by a
    # wrapper is not printed twice when it was also taken in its own right.
    recorded_names = {n.strip().lower() for n, _, _, _ in feats}
    granted_shown: set[str] = set()
    for name, note, cat, lvl in feats:
        if cat.strip().lower() in ("skill increase", "skill training"):
            # Not a feat at all -- a proficiency-rank bump or a feat-granted
            # skill training, recorded in the feat array only so the
            # level-by-level advancement table has somewhere to put it (see
            # _advancement). No rules-database entry will ever exist for
            # either, so don't resolve it and don't report it unresolved;
            # that would flag an expected, structural non-match as if it
            # were a data problem on every character that has any skill
            # increases at all -- which is every character past 2nd level.
            continue
        entry = lib.get(name, "feat")
        if entry is None:
            continue
        kicker = f"{cat}{f', level {lvl}' if lvl else ''}"
        # A feat recorded with a trailing parenthetical -- "Advanced Maneuver
        # (Combat Grab)", "Assurance (Athletics)" -- resolves to the entry for
        # the *wrapper*, whose own name and rules text may say nothing about
        # the choice made inside it. Two things follow, and the sheet was
        # getting both wrong: the heading has to keep the recorded spelling,
        # or a repeatable wrapper taken three times prints three
        # indistinguishable cards; and where the parenthetical names another
        # feat, that feat's card has to be printed too, because "you gain a
        # fighter feat" is not something anyone can play from.
        qualifier = _strip_to_qualifier(name, entry["name"])
        feat_entries.append((name, _card(entry, kicker=kicker, title=name, chosen=note if note else "")))
        if not qualifier:
            continue
        granted = lib.get(qualifier, "feat", quiet=True)
        if granted is None:
            continue  # a skill or tradition, not a feat -- nothing to print
        key = granted["name"].strip().lower()
        if key in recorded_names or key in granted_shown:
            continue
        granted_shown.add(key)
        feat_entries.append((granted["name"], _card(granted, kicker=f"Granted by {entry['name']}")))

    feat_cards = "".join(html for _, html in sorted(feat_entries, key=lambda p: p[0].casefold()))

    cards_block = (
        f'<div class="cards-flow">{cards}</div>'
        if cards
        else '<div class="rules"><p>Nothing resolved.</p></div>'
    )
    feats_block = (
        f'<div class="sub">Feats</div><div class="cards-flow">{feat_cards}</div>' if feat_cards else ""
    )

    return f"""
<section class="page" data-sec="features">
  {_section("Features", "Ancestry, heritage, background<br>and class features, in full")}
  {cards_block}
  {feats_block}
  {_foot(ctx['name'], "Features")}
</section>"""


#: Coin values in copper, for adding an item's price to its runes' and
#: writing the total back out. Platinum is accepted on the way in because a
#: handful of entries are priced in it, but never written on the way out --
#: a rune-inclusive total is compared against other gear and a purse, both of
#: which are counted in gold.
_COIN_CP = {"pp": 1000, "gp": 100, "sp": 10, "cp": 1}


def _price_cp(entry: dict[str, Any] | None) -> int:
    """One rules entry's price in copper pieces."""
    price = ((entry or {}).get("system", {}).get("price") or {}).get("value") or {}
    total = 0
    for coin, factor in _COIN_CP.items():
        try:
            total += int(price.get(coin) or 0) * factor
        except (TypeError, ValueError):
            continue
    return total


def _price_text(cp: int) -> str:
    """Copper back into the way a price is written: high denomination first,
    and only the denominations that are actually non-zero."""
    gold, rest = divmod(max(cp, 0), 100)
    silver, copper = divmod(rest, 10)
    parts = [f"{value} {coin}" for value, coin in ((gold, "gp"), (silver, "sp"), (copper, "cp")) if value]
    return " ".join(parts) or "—"


def _signed_price_text(cp: int, plus: bool = False) -> str:
    """`_price_text`, but for a value that can legitimately be negative --
    the gold journal's own amounts and running balance, where `_price_text`'s
    own `max(cp, 0)` would silently floor a real negative number to zero
    rather than show the error it represents. `plus` prints a leading '+' on
    a non-negative value too, for a column of amounts where the sign is the
    point; the running balance itself never wants one, and prints an empty
    purse as "0 gp" where an amount of nothing (a free starting item) is a dash."""
    if not cp:
        return "—" if plus else "0 gp"
    if cp < 0:
        return f"-{_price_text(-cp)}"
    return ("+" if plus else "") + _price_text(cp)


def _weapon_rune_slugs(weapon: dict[str, Any]) -> list[str]:
    """Every rune etched on a weapon, as slugs, fundamentals included.

    The fundamentals are the reason this exists: potency lives in `pot` and
    striking in `increasedDice` or a name in the list, so the list alone
    describes only the property runes -- which for most characters means the
    cheap rune is on the sheet and the thousand-gold one is not.

    A potency or striking rune of the weapon's own prints in place of the one
    doubling rings copy onto it, and so does a property rune they suppress --
    the Inventory table's business is what was actually bought and etched,
    where the rings have changed this weapon's *effective* runes (still `pot`
    and the rest, still what the Strikes table uses).
    """
    own = strikes.own_runes_only(weapon) if weapon.get("runesFrom") else {"pot": weapon.get("ownPotency") or 0}
    slugs = []
    potency = own["pot"] or m.recorded_rune(weapon, "weapon-potency")
    if potency > 0:
        slugs.append(m.fundamental_rune("weapon-potency", potency))
    dice = _striking_dice(own)
    if dice == 1:
        dice = _striking_dice(weapon)
    if dice > 1:
        slugs.append(m.fundamental_rune("striking", dice - 1))
    slugs += _property_runes(weapon)
    named = {m.rune_slug(rune) for rune in slugs}
    return slugs + [rune for rune in _property_runes(own) if rune not in named]


def _armor_rune_slugs(armor: dict[str, Any]) -> list[str]:
    """The same for a suit of armor: potency, resilient, then property runes."""
    slugs = [m.fundamental_rune(kind, m.recorded_rune(armor, kind)) for kind in ("armor-potency", "resilient")]
    return [slug for slug in slugs if slug] + _property_runes(armor)


def _built_in_rune_slugs(entry: dict[str, Any] | None) -> list[str]:
    """Every rune a specific magic item comes with, as slugs."""
    system = (entry or {}).get("system") or {}
    potency = f"{(entry or {}).get('type')}-potency"
    kinds = {"striking": "striking", "resilient": "resilient", "reinforcing": "reinforcing"}
    if potency in m.FUNDAMENTAL_RUNES:
        kinds[potency] = "potency"
    built_in = [m.fundamental_rune(kind, m.built_in_rune(system, rune)) for kind, rune in kinds.items()]
    return [slug for slug in built_in if slug] + m.built_in_property_runes(system)


def _rune_price_cp(lib: _Library, rune: dict[str, Any] | None, built_in: list[str]) -> int:
    """What a rune adds to the price of an item that comes with `built_in`.
    "The Price of the upgrade is the difference between the two runes' Prices"
    (Weapon Potency, AoN Equipment.aspx?ID=2830), and a specific item's
    fundamental runes are upgraded as normal (Rules.aspx?ID=3179)."""
    if not rune:
        return 0

    def kind(slug: str) -> str:
        return m.rune_kind(slug) or _RUNE_TIER_RE.sub("", slug)

    same = [slug for slug in built_in if kind(slug) == kind(rune["slug"])]
    paid = [_price_cp(lib.by_slug(slug, "equipment")) for slug in same]
    return max(_price_cp(rune) - max(paid, default=0), 0)


def _used(item: dict[str, Any], state: str) -> str:
    """`state` with what was chosen in the item: "Invested; Arcana"."""
    chosen = [text.replace("-", " ").title() for text in item_choices.recorded(item)]
    return "; ".join([*([state] if state else []), *chosen])


def _inventory(ch: dict[str, Any], lib: _Library) -> tuple[str, list[str]]:
    """The inventory table's rows, plus the resolved item names in the order
    they were carried in -- the item-rules section prints its cards in that
    same order, so the two read as one list split across two sections rather
    than two independently sorted ones."""
    rows, seen = "", []
    containers = {
        str(key): (box or {}).get("containerName") or "container"
        for key, box in (ch.get("equipmentContainers") or {}).items()
    }

    def stowed(note: str, container: Any) -> str:
        """`note`, saying which container the item is in."""
        inside = f"In {containers[container]}" if container in containers else ""
        return "; ".join(x for x in (inside, note) if x)

    def add(
        name: str,
        qty: Any,
        note: str = "",
        runes: list[str] | None = None,
        runes_from: str = "",
        own_runes: list[str] | None = None,
        price_override_gp: float | None = None,
    ) -> None:
        nonlocal rows
        entry = lib.get(name, "item")
        if entry and entry["name"] not in seen:
            seen.append(entry["name"])
        # Name the item, and keep a player's own annotation in the notes column
        # where it reads as an annotation. Leaving "(emblazoned)" or "(worn)"
        # attached to the item's name makes a temporary or situational state
        # look like part of the equipment itself.
        display = entry["name"] if entry else name
        if entry and entry["name"].lower() != name.strip().lower():
            recorded = _strip_to_qualifier(name, entry["name"])
            if recorded:
                note = f"{note}; {recorded}" if note else recorded
        system = (entry or {}).get("system", {})
        bulk = (system.get("bulk") or {}).get("value")
        if bulk == 0.1:
            bulk_s = "L"
        elif bulk in (None, 0):
            bulk_s = "—"
        else:
            bulk_s = str(int(bulk) if float(bulk).is_integer() else bulk)

        # A rune is a priced item in its own right and every one of them is
        # Bulk 0, so an etched weapon weighs what it always did and costs what
        # it and its runes cost together. Printing the bare item price instead
        # answered "what is this worth" with the wrong order of magnitude.
        #
        # `own_runes` narrows which of `runes_from`'s borrowed runes were
        # actually bought -- plain doubling rings copy fundamentals only, so
        # a property rune etched directly on this item is real and priced
        # even while the item also carries someone else's fundamentals for
        # free. Omitted (the common case: nothing on this item is owned, or
        # `runes_from` isn't set at all) keeps the old all-or-nothing split.
        owned = {m.rune_slug(rune) for rune in own_runes or []}
        # A manual override stands in for the ingested entry's own price --
        # for a cost that is real RAW but written into another item's or
        # feat's prose rather than priced as an equipment-table row of its
        # own (the Orc Warmask's 50 gp attunement ceremony, described inside
        # the *feat*'s text rather than the *item*'s).
        base_cp = round(price_override_gp * 100) if price_override_gp is not None else _price_cp(entry)
        price_cp, labels = base_cp, []
        source = lib.by_slug(runes_from, "equipment") if runes_from else None
        built_in = _built_in_rune_slugs(entry)
        for text in runes or []:
            rune = _resolve_rune_entry(lib, text, quiet=True)
            label = _resolve_rune_name(lib, text)
            # Runes copied by doubling rings apply but were never bought, so
            # they are named without being charged for -- the price of the
            # rings is already on their own row.
            if runes_from and m.rune_slug(text) not in owned:
                label += f" (from {source['name'] if source else runes_from})"
            else:
                price_cp += _rune_price_cp(lib, rune, built_in)
            labels.append(label)
        if labels:
            note = f"{note}; {', '.join(labels)}" if note else ", ".join(labels)

        rows += (
            f'<tr><td class="nm">{_esc(display)}</td>'
            f'<td class="r">{_esc(qty)}</td>'
            f'<td class="r">{bulk_s}</td>'
            f'<td class="r">{_price_text(price_cp)}</td>'
            f'<td class="dsc last">{_esc(note)}</td></tr>'
        )

    for w in ch.get("weapons", []) or []:
        if isinstance(w, dict) and w.get("name"):
            add(
                w["name"],
                w.get("qty") or 1,
                stowed(_used(w, "Invested" if w.get("invested") else ""), w.get("container")),
                runes=_weapon_rune_slugs(w),
                runes_from=str(w.get("runesFrom") or ""),
                own_runes=[*(w.get("ownRunes") or []), m.fundamental_rune("weapon-potency", w.get("ownPotency") or 0)],
                price_override_gp=w.get("priceOverride"),
            )
    for a in ch.get("armor", []) or []:
        if isinstance(a, dict) and a.get("name"):
            add(
                a["name"],
                a.get("qty") or 1,
                stowed(_used(a, "Worn" if a.get("worn") else ""), a.get("container")),
                runes=_armor_rune_slugs(a),
                runes_from=str(a.get("runesFrom") or ""),
                own_runes=a.get("ownRunes"),
                price_override_gp=a.get("priceOverride"),
            )
    for item in ch.get("equipment", []) or []:
        if isinstance(item, (list, tuple)) and item:
            flags = [str(x) for x in item[2:]]
            add(
                str(item[0]),
                item[1] if len(item) > 1 else 1,
                stowed(
                    " ".join(f for f in flags if f not in containers),
                    next((f for f in flags if f in containers), None),
                ),
            )
        elif isinstance(item, dict) and item.get("name"):
            add(
                item["name"],
                item.get("qty") or 1,
                stowed(_used(item, "Invested" if item.get("invested") else ""), item.get("container")),
                runes=item.get("runes"),
                price_override_gp=item.get("priceOverride"),
            )
    return rows, seen


def _wealth(money: Any) -> str:
    """Coin purse and a ruled space for valuables, both to be filled in by
    hand. Denominations run high to low, matching how a price is written."""
    money = money if isinstance(money, dict) else {}
    coins = ""
    for denom in ("PP", "GP", "SP", "CP"):
        held = money.get(denom.lower())
        start = f'<span class="rec">{_esc(held)} at start</span>' if held else ""
        coins += f'<div class="coin"><div class="k">{denom}{start}</div>' f'<div class="v"></div></div>'
    blanks = ('<tr class="blank"><td></td><td class="r"></td>' '<td class="r last"></td></tr>') * 6
    return f"""
  <div class="sub">Wealth</div>
  <div class="wealth">{coins}</div>
  <table class="grid valuables">
    <tr><th>Gems, art and other valuables</th><th class="r">Price</th>
      <th class="r last">Bulk</th></tr>
    {blanks}
  </table>"""


def _bulk_line(bulk: dict[str, Any]) -> str:
    """The Bulk carried against its two limits, and what being over them does."""
    def amount(units: dict[str, Any]) -> str:
        return f"{units['bulk']}" + (f" and {units['light']} light" if units["light"] else "")

    parts = [
        f"<b>Bulk carried</b> {amount(bulk)}"
        + (f" ({bulk['coins']} of it coins)" if bulk["coins"] else ""),
        f"<b>Encumbered</b> above {bulk['encumbered_above']}",
        f"<b>Maximum</b> {bulk['maximum']}",
    ]
    if bulk["over_maximum"]:
        parts.append("<b>Over the maximum:</b> more than you can carry")
    elif bulk["encumbered"]:
        # Player Core pg. 443, Conditions.aspx?ID=70.
        parts.append("<b>You are encumbered:</b> clumsy 1 and a 10-foot penalty to all Speeds (not included elsewhere)")
    parts += [
        f"{_esc(c['name'])} holds {amount(c)}, over its {c['capacity']} Bulk"
        for c in bulk["containers"] if c["over_capacity"]
    ]
    if bulk["not_counted"]:
        parts.append(f"Not counted: {_esc(', '.join(bulk['not_counted']))}")
    return f'<div class="note bulk">{" &middot; ".join(parts)}</div>'


def _page_inventory(ctx: dict[str, Any]) -> str:
    """The carried-gear table alone -- what's on the character, how much it
    weighs, what it cost -- and a wealth block to keep by hand. A
    quick-reference page for the same reason the slot table is one: it's read
    and annotated at the table, and the item rules text it used to sit on top
    of pushed it behind pages nobody re-reads."""
    return f"""
<section class="page" data-sec="inventory">
  {_section("Inventory", "Carried gear, coin<br>and valuables")}
  <table class="grid">
    <tr><th>Item</th><th class="r">Qty</th><th class="r">Bulk</th>
      <th class="r">Price</th><th class="last">Notes</th></tr>
    {ctx["inventory_rows"] or
     '<tr><td colspan="5" class="dsc">Nothing recorded.</td></tr>'}
  </table>
  {_bulk_line(ctx["derived"]["bulk"])}{_as_recorded_line(ctx, "gear", "coins")}
  {_wealth(ctx['character'].get('money'))}
  {_foot(ctx['name'], "Inventory")}
</section>"""


#: How a ledger entry's `kind` prints as a heading word. Anything not listed
#: (there shouldn't be any, since the schema enumerates `kind`) falls back to
#: a title-cased version of the raw value rather than disappearing.
_LEDGER_KIND_LABELS = {
    "starting": "Starting purse",
    "startingSlot": "Starting slot",
    "purchase": "Purchase",
    "sale": "Sale",
    "treasure": "Treasure",
    "gift": "Gift",
    "income": "Income",
}


def _page_ledger(ctx: dict[str, Any]) -> str:
    """The gold journal: starting funds and every buy, sell, treasure or gift
    since, with a running balance -- the history `gear.currency` is always
    only a snapshot of. Absent entirely for a character with no ledger
    recorded, the same as every other section with nothing to show."""
    ledger = ctx["ledger"]
    if not ledger:
        return ""
    lib = ctx["lib"]
    rows, balance_cp = "", 0
    for entry in ledger:
        delta_cp = round(float(entry.get("gp") or 0) * 100)
        balance_cp += delta_cp
        label = _LEDGER_KIND_LABELS.get(
            str(entry.get("kind") or ""), str(entry.get("kind") or "").title() or "—"
        )

        item_html = ""
        slug = entry.get("item")
        if slug:
            found = lib.by_slug(str(slug), "equipment")
            name = found["name"] if found else str(slug).replace("-", " ")
            qty = entry.get("quantity") or 1
            item_html = f"{qty}&times; {_esc(name)}" if qty > 1 else _esc(name)

        rows += (
            f'<tr><td class="r">{_esc(entry.get("level"))}</td>'
            f"<td>{_esc(label)}</td>"
            f"<td>{item_html}</td>"
            f'<td class="r">{_signed_price_text(delta_cp, plus=True)}</td>'
            f'<td class="r">{_signed_price_text(balance_cp)}</td>'
            f'<td class="dsc last">{_esc(entry.get("note") or "")}</td></tr>'
        )

    return f"""
<section class="page" data-sec="ledger">
  {_section("Gold Journal", "Starting funds, and every purchase,<br>"
                            "sale, treasure and gift since")}
  <table class="grid">
    <tr><th>Lvl</th><th>Event</th><th>Item</th><th class="r">Amount</th>
      <th class="r">Balance</th><th class="last">Note</th></tr>
    {rows}
  </table>
  {_foot(ctx['name'], "Gold Journal")}
</section>"""


def _page_organized_play(ctx: dict[str, Any], conn) -> str:
    """The character's Pathfinder Society record: current standing plus every
    chronicle applied, in the order they were played. Reuses
    `chronicle_sheet`'s own page-building so this reads exactly like the
    standalone chronicle document that tool produces -- one definition of
    what a chronicle page looks like, not two that can drift apart.

    Imported lazily to avoid a module-level cycle: `chronicle_sheet` imports
    several helpers from this module already.

    A sheet for an earlier level leaves out the chronicles played above it.

    Absent entirely for a character with no `organizedPlay` block, the same
    as every other section with nothing to show.
    """
    op = ctx.get("organized_play")
    if not op:
        return ""
    from . import chronicle as ch
    from . import chronicle_sheet as cs

    log = op
    if isinstance(op, dict):
        log = _native.embedded_log(op, ctx["name"])
    result = ch.validate_chronicle_log(log, conn)
    earlier = ctx["earlier_level"]
    if earlier and result["derived"]:
        shown = ch.up_to_level(log, earlier)
        if shown is None:
            earlier = None
            ctx["warnings"] = ctx["warnings"] + [
                "The chronicles are not in order of character level, so what the character had at level "
                f"{ctx['level']} is unknown: all of them are printed, with the coins of today."
            ]
        elif len(shown["chronicles"]) < len(log["chronicles"]):
            log, result = shown, ch.validate_chronicle_log(shown, conn)
        else:
            earlier = None
    if not result["derived"]:
        # Not the shape of a chronicle log, so there is no record to lay out.
        # The rest of the sheet does not depend on it: say what is wrong here
        # rather than refusing to print the character.
        ctx["warnings"] = ctx["warnings"] + [
            f"organizedPlay does not match the schema: {issue['message']}" for issue in result["issues"]
        ]
        pages = [cs._page_findings(result)]
    else:
        entries = log["chronicles"]
        adventures = [ch.lookup_adventure(conn, e["adventure"]) for e in entries]

        pages = [cs._page_summary(log, result, adventures, ctx.get("logo_html", ""), through_level=earlier)]
        journal_page = cs._page_journal(log, result)
        if journal_page:
            pages.append(journal_page)
        findings_page = cs._page_findings(result)
        if findings_page:
            pages.append(findings_page)
        for i, (entry, adventure) in enumerate(zip(entries, adventures)):
            pages.append(cs._page_chronicle(entry, adventure, i, log, result))

    # These pages carry chronicle_sheet's own data-sec values (summary,
    # journal, findings, chronicles) so its standalone toolbar can toggle
    # them individually. Folded into this sheet, they read as one section --
    # the same "one shared toggle" treatment `extra_pages` gets under
    # "quick-reference" -- so every value is renamed to this section's own.
    html = "".join(pages)
    for key in ("summary", "journal", "findings", "chronicles"):
        html = html.replace(f'data-sec="{key}"', 'data-sec="pfs"')
    return html


def _interpolate_quickref(text: str, ctx: dict[str, Any]) -> str:
    """Resolve `{token}` placeholders in quick-reference text against derived stats."""
    if not text or "{" not in text:
        return text

    derived = ctx.get("derived") or {}
    abilities = ctx.get("abilities") or {}
    skills = derived.get("skills") or {}
    saves = derived.get("saves") or {}
    # A tradition whose casting attribute isn't known has no numbers to give.
    spellcasting = {t: v for t, v in (derived.get("spellcasting") or {}).items() if v["dc"] is not None}
    level = ctx.get("level") or 1
    speed = ctx.get("speed") or 25
    ac = derived.get("ac") or 10
    hp = derived.get("hp") or 10
    class_dc = derived.get("class_dc") or 10
    perception = derived.get("perception") or 0

    def _format_mod(n: int) -> str:
        return f"+{n}" if n >= 0 else str(n)

    skill_rows = ctx.get("skills") or []
    lore_totals: dict[str, int] = {}
    for row in skill_rows:
        name_clean = row["name"].lower().replace(" ", "-")
        lore_totals[name_clean] = row["total"]
        if name_clean.endswith("-lore"):
            lore_totals[name_clean.removesuffix("-lore")] = row["total"]

    def replace_token(match: re.Match) -> str:
        raw_token = match.group(1).strip()
        t = raw_token.lower()

        # Attribute modifiers
        if (
            t in ("str", "dex", "con", "int", "wis", "cha")
            or t.startswith("modifier:")
            or t.startswith("mod:")
        ):
            attr = t.split(":", 1)[1] if ":" in t else t
            if attr in abilities:
                return _format_mod(m.ability_mod(abilities[attr]))

        # Core stats
        if t == "ac":
            return str(ac)
        if t == "hp":
            return str(hp)
        if t == "speed":
            return str(speed)
        if t == "level":
            return str(level)
        if t == "perception":
            return _format_mod(perception)
        if t in ("init", "initiative"):
            return _format_mod(derived.get("initiative", perception))
        if t == "dc:perception":
            return str(10 + perception)

        # Saves & Save DCs
        save_aliases = {
            "fortitude": "fortitude",
            "fort": "fortitude",
            "reflex": "reflex",
            "ref": "reflex",
            "will": "will",
        }
        if t.startswith("save:"):
            s_name = save_aliases.get(t[5:], t[5:])
            if s_name in saves:
                return _format_mod(saves[s_name])
        if t in save_aliases:
            return _format_mod(saves[save_aliases[t]])
        if t.startswith("dc:"):
            s_name = save_aliases.get(t[3:], t[3:])
            if s_name in saves:
                return str(10 + saves[s_name])

        # Class & Spell DCs
        if t in ("dc:class", "class_dc"):
            return str(class_dc)
        if t in ("dc:spell", "spell_dc"):
            if spellcasting:
                max_dc = max(entry["dc"] for entry in spellcasting.values())
                return str(max_dc)
            return str(class_dc)
        if t.startswith("dc:spell:"):
            trad = t[9:]
            if trad in spellcasting:
                return str(spellcasting[trad]["dc"])
        if t in ("spell:attack", "attack:spell"):
            if spellcasting:
                max_atk = max(entry["attack"] for entry in spellcasting.values())
                return _format_mod(max_atk)
            return "+0"

        # Skills & Skill DCs
        if t in skills:
            return _format_mod(skills[t])
        if t.startswith("dc:"):
            sk = t[3:]
            if sk in skills:
                return str(10 + skills[sk])

        # Lore skills & Lore DCs
        if t.startswith("lore:"):
            lore_slug = m.correct_lore_spelling(t[5:])
            if lore_slug in lore_totals:
                return _format_mod(lore_totals[lore_slug])
            if lore_slug.removesuffix("-lore") in lore_totals:
                return _format_mod(lore_totals[lore_slug.removesuffix("-lore")])
        if t.startswith("dc:lore:"):
            lore_slug = m.correct_lore_spelling(t[8:])
            if lore_slug in lore_totals:
                return str(10 + lore_totals[lore_slug])
            if lore_slug.removesuffix("-lore") in lore_totals:
                return str(10 + lore_totals[lore_slug.removesuffix("-lore")])

        return match.group(0)

    res = re.sub(r"\{([^{}]+)\}", replace_token, text)
    res = re.sub(r"\+\+", "+", res)
    return res


def _page_quick_reference(ctx: dict[str, Any]) -> str:
    """Render structured quick-reference / tactical cards as printable HTML pages."""
    qr = ctx.get("quick_reference")
    if not qr or not isinstance(qr, dict):
        return ""

    pages_def = qr.get("pages")
    if not pages_def or not isinstance(pages_def, list):
        pages_def = [qr]

    out_pages: list[str] = []
    for p_def in pages_def:
        title = _interpolate_quickref(p_def.get("title") or qr.get("title") or "Tactical Reference", ctx)
        eyebrow = _interpolate_quickref(p_def.get("eyebrow") or qr.get("eyebrow") or "Quick Reference", ctx)
        subtitle = _interpolate_quickref(
            p_def.get("subtitle")
            or qr.get("subtitle")
            or f"<b>{_esc(ctx['name'])}</b> &middot; {_esc(str(ctx['character'].get('ancestry') or ''))} {_esc(str(ctx['character'].get('class') or ''))} {ctx['level']}",
            ctx,
        )
        lede = _interpolate_quickref(p_def.get("lede") or (qr.get("lede") if p_def is qr else "") or "", ctx)
        legend = p_def.get("legend") or (qr.get("legend") if p_def is qr else []) or []
        tables = p_def.get("tables") or (qr.get("tables") if p_def is qr else []) or []
        groups = p_def.get("groups") or (qr.get("groups") if p_def is qr else []) or []
        footer = _interpolate_quickref(
            p_def.get("footer") or (qr.get("footer") if p_def is qr else "") or "", ctx
        )

        legend_html = ""
        if legend:
            items_html = " ".join(
                f'<span><b>{_esc(item["label"])}</b> &mdash; {_esc(_interpolate_quickref(item.get("note") or "", ctx))}</span>'
                for item in legend
            )
            legend_html = f'<div class="qr-legend">{items_html}</div>'

        tables_html = ""
        for tbl in tables:
            t_title = _interpolate_quickref(tbl.get("title") or "", ctx)
            headers = tbl.get("headers") or []
            h_html = ""
            if headers:
                th_cells = "".join(f"<th>{_esc(h)}</th>" for h in headers)
                h_html = f"<tr>{th_cells}</tr>"
            rows_html = ""
            for r in tbl.get("rows") or []:
                r_label = _interpolate_quickref(r.get("label") or "", ctx)
                r_sub = _interpolate_quickref(r.get("sub") or "", ctx)
                sub_span = f'<span class="qr-sub">{_esc(r_sub)}</span>' if r_sub else ""
                r_detail = _interpolate_quickref(r.get("detail") or "", ctx)
                rows_html += f'<tr><td class="qr-wpn">{_esc(r_label)}{sub_span}</td><td class="qr-eff"><p>{_esc(r_detail)}</p></td></tr>'
            tables_html += f'<div class="qr-card qr-ko"><div class="qr-card-hd"><h2>{_esc(t_title)}</h2></div><table class="qr-ko-table">{h_html}{rows_html}</table></div>'

        col1_groups, col2_groups = [], []
        for i, g in enumerate(groups):
            if i % 2 == 0:
                col1_groups.append(g)
            else:
                col2_groups.append(g)

        def _render_col(g_list: list[dict[str, Any]]) -> str:
            cards = []
            for g in g_list:
                cat = g.get("category") or "other"
                badge = _interpolate_quickref(g.get("badge") or "", ctx)
                when = _interpolate_quickref(g.get("when") or "", ctx)
                g_title = _interpolate_quickref(g.get("title") or "", ctx)
                top_bits = []
                if badge:
                    top_bits.append(f'<span class="qr-tag">{_esc(badge)}</span>')
                if when:
                    top_bits.append(f'<span class="qr-when">{_esc(when)}</span>')
                top_html = f'<div class="qr-top">{"".join(top_bits)}</div>' if top_bits else ""
                header_html = f'<div class="qr-card-hd">{top_html}<h2>{_esc(g_title)}</h2></div>'

                moves_html = []
                for m_item in g.get("moves") or []:
                    m_name = _interpolate_quickref(m_item.get("name") or "", ctx)
                    m_cost = m_item.get("cost")
                    cost_html = _cost_glyphs(m_cost) if m_cost is not None else ""
                    traits = m_item.get("traits") or []
                    traits_html = "".join(
                        f'<span class="qr-trait {_esc(t)}">{_esc(t)}</span>' for t in traits
                    )
                    m_text = _interpolate_quickref(m_item.get("text") or "", ctx)
                    m_chip = _interpolate_quickref(m_item.get("chip") or "", ctx)
                    chip_tone = m_item.get("chipTone") or "gold"
                    chip_html = (
                        f'<span class="qr-chip {_esc(chip_tone)}">{_esc(m_chip)}</span>' if m_chip else ""
                    )

                    moves_html.append(
                        f'<div class="qr-move"><div class="qr-txt">'
                        f"<b>{cost_html}{_esc(m_name)}</b>{traits_html}"
                        f"<p>{_esc(m_text)}</p></div>{chip_html}</div>"
                    )
                moves_block = f'<div class="qr-moves">{"".join(moves_html)}</div>' if moves_html else ""
                cards.append(f'<div class="qr-card" data-k="{_esc(cat)}">{header_html}{moves_block}</div>')
            return f'<div class="qr-col">{"".join(cards)}</div>'

        cols_html = (
            f'<div class="qr-cols">{_render_col(col1_groups)}{_render_col(col2_groups)}</div>'
            if groups
            else ""
        )
        lede_html = f'<p class="qr-lede">{_esc(lede)}</p>' if lede else ""
        foot_html = f'<p class="qr-foot">{_esc(footer)}</p>' if footer else ""

        page_content = f"""
<section class="page" data-sec="quick-reference">
<div class="quickref">
  <div class="qr-head">
    <div>
      <p class="qr-eyebrow">{_esc(eyebrow)}</p>
      <h1>{_esc(title)}</h1>
    </div>
    <div class="qr-who">
      {subtitle}
    </div>
  </div>
  {lede_html}
  {legend_html}
  {tables_html}
  {cols_html}
  {foot_html}
</div>
{_foot(ctx['name'], "Quick Reference")}
</section>"""
        out_pages.append(page_content)

    return "".join(out_pages)


def _page_equipment(ctx: dict[str, Any]) -> str:
    if not ctx["item_rules"]:
        return ""
    item_cards = "".join(
        _card(entry, kicker=entry["type"].title(), plain=True)
        # Alphabetical, not inventory order: the inventory table is the list
        # you read down, and this is the reference you look things up in.
        for entry in sorted(ctx["item_rules"], key=lambda e: e["name"].casefold())
    )
    return f"""
<section class="page" data-sec="item-rules">
  {_section("Item Rules", "Full text for carried gear,<br>"
                          "in inventory order")}
  <div class="cards-flow">{item_cards}</div>
  {_foot(ctx['name'], "Item Rules")}
</section>"""


def _page_notes(ctx: dict[str, Any]) -> str:
    d = ctx["derived"]
    lib = ctx["lib"]
    unresolved, warnings, aliased = lib.unresolved, ctx["warnings"], lib.aliased

    warn_html = ""
    if unresolved or warnings:
        items = "".join(
            f"<li>{_esc(u['name'])} &mdash; no {_esc(u['kind'])} of that name in "
            f"the rules data, so its text is not on this sheet.</li>"
            for u in unresolved
        ) + "".join(f"<li>{_esc(w)}</li>" for w in warnings)
        warn_html = (
            f'<div class="warn"><strong>Check these.</strong>' f'<ul class="plainlist">{items}</ul></div>'
        )
    if aliased:
        rows = "".join(
            f"<li>&ldquo;{_esc(a['recorded'])}&rdquo; was matched to "
            f"<strong>{_esc(a['matched'])}</strong>.</li>"
            for a in aliased
        )
        warn_html += (
            '<div class="card plain tight"><div class="rules">'
            "<p><strong>Names matched inexactly.</strong> The character data and "
            "the rules data spell these differently; the rules text shown is for "
            "the entry named second.</p>"
            f'<ul class="plainlist">{rows}</ul></div></div>'
        )

    in_use = ctx["variant_rules"]
    without_level = variants.PROFICIENCY_WITHOUT_LEVEL in in_use
    level_term = "" if without_level else " + level"
    ac_level = "" if without_level else "level and\n        "
    if without_level:
        untrained = "take &minus;2, and level is never added."
    elif instead := d.get("untrained_proficiency"):
        untrained = (
            f"add {_mod(instead['value'])} to the ability modifier: the proficiency bonus that "
            f"{_esc(instead['source'])} gives in place of +0, in any Lore too. They still count as untrained."
        )
    else:
        untrained = "are the ability modifier alone.\n        Level is added only at trained rank or better."
    attacks = d["strikes"]
    strike_item = "".join(
        f" <strong>{_esc(a['name'])}</strong> {_mod(a['attack'])}: {_esc(a['attack_from'])}; {_esc(a['damage'])}"
        + (f": {_esc(a['damage_from'])}" if a["damage_from"] else "")
        + (f"; die from {_esc(a['die_from'])}" if a.get("die_from") else "")
        + (f"; {_esc(a['note'])}" if a.get("note") else "") + "."
        for a in attacks["attacks"]
    )
    if attacks["not_counted"]:
        strike_item += (
            " <strong>Not included</strong>, because it doesn&rsquo;t always apply: "
            f"{'; '.join(_esc(n) for n in attacks['not_counted'])}."
        )
    if instead := d.get("untrained_weapon_proficiency"):
        strike_item += (
            f" With a weapon you are untrained with, the proficiency bonus is {_mod(instead['value'])}, from "
            f"{_esc(instead['source'])}, in place of +0."
        )
    hp = d["hp_bonuses"]
    hp_sources = ", ".join(f"{_esc(s['source'])} {s['hit_points']:+d}" for s in hp["counted"])
    hp_note = f", plus {hp_sources}" if hp_sources else ""
    if hp["not_counted"]:
        hp_note += ". <strong>Not counted</strong>: " + "; ".join(_esc(n) for n in hp["not_counted"])
    other = d["statistic_bonuses"]
    bonus_item = ""
    if other["counted"]:
        names = {s: statistic_bonuses.label(s if s != "speed" else "land-speed") for s in other["counted"]}
        given = "; ".join(
            f"{_esc(names[statistic][0].upper() + names[statistic][1:])} "
            + ", ".join(f"{_mod(s['value'])} {_esc(s['type'])} ({_esc(s['source'])})" for s in sources)
            for statistic, sources in other["counted"].items()
        )
        bonus_item = (
            f"\n      <li><strong>Bonuses included</strong> &mdash; {given}. Bonuses of one type don&rsquo;t "
            "stack: only the highest counts.</li>"
        )
    if other["not_counted"]:
        bonus_item += (
            "\n      <li><strong>Not included</strong>, because they don&rsquo;t always apply &mdash; "
            f"{'; '.join(_esc(n) for n in other['not_counted'])}.</li>"
        )
    armor_source = (
        f" ({_esc(d['armor']['name'])}, which {_esc(d['armor']['granted_by'])} gives)"
        if d["armor"]["granted_by"] else ""
    )
    speed_bases = "; ".join(
        f"{kind} {speed['base']} feet ({_esc(speed['from'])})" for kind, speed in d["speeds"].items()
    )
    apex_item = ""
    if apex := (ctx["character"].get("_derivation") or {}).get("apex"):
        apex_item = (
            f"\n      <li><strong>{_ABILITY_NAMES[apex['attribute']][0]} {_mod(apex['modifier'])}</strong> &mdash; "
            f"{_mod(apex['modifier_from_boosts'])} from boosts, raised by {_esc(apex['item'])} while it is "
            "invested. Every number that uses it includes this.</li>"
        )
    stamina = d.get("stamina")
    hp_terms = "half the class HP" if stamina else "(class HP + Constitution modifier)"
    variant_items = ""
    if without_level:
        variant_items += (
            "<li><strong>Proficiency without Level</strong> &mdash; proficiency bonuses are "
            "+2, +4, +6 and +8 by rank, and &minus;2 untrained. A number printed inside rules "
            "text, such as an item&rsquo;s DC, is not adjusted: subtract that item&rsquo;s "
            "level from it.</li>"
        )
    if stamina:
        variant_items += (
            f"<li><strong>Stamina</strong> &mdash; {stamina['stamina_points']} Stamina Points: level "
            "&times; (half the class HP + Constitution modifier). "
            f"{stamina['resolve_points']} Resolve Points: the key attribute modifier.</li>"
        )
    for rule in variants.BUILD_VARIANTS:
        if rule in in_use:
            variant_items += (
                f"<li><strong>{_esc(variants.label(rule))}</strong> &mdash; changes which choices "
                "the build gets, not how a number here is worked out.</li>"
            )
    for rule in sorted(in_use.difference(variants.BUILD_VARIANTS, variants.STATISTIC_VARIANTS)):
        variant_items += (
            f"<li><strong>{_esc(variants.label(rule))}</strong> &mdash; recorded, but "
            "<strong>not applied</strong> to any number on this sheet.</li>"
        )
    variant_notes = (
        f'\n    <p><strong>Variant rules in use.</strong></p>\n    <ul class="plainlist">{variant_items}</ul>'
        if variant_items
        else ""
    )

    return f"""
<section class="page" data-sec="notes">
  {_section("Sheet Notes", "How each number was derived")}
  {warn_html}
  <div class="rules">
    <p>Every total on the first page was computed by this project&rsquo;s own
    <code>calculate_derived_stats</code>, from the character data as recorded.
    Proficiency ranks are taken from the character, never re-derived from class
    and level, so this sheet always matches the build it came from. Rules text
    is read from the ingested rules database rather than retyped.</p>{variant_notes}
    <ul class="plainlist">{apex_item}
      <li><strong>AC {d['ac']}</strong> &mdash; 10, plus the worn armor&rsquo;s
        item bonus, plus Dexterity capped by the armor{armor_source}, plus {ac_level}proficiency. A raised shield is not included; the AC with it
        raised is printed beside this one where a shield is carried.</li>
      <li><strong>HP {d['hp']}</strong> &mdash; ancestry HP, plus level &times;
        {hp_terms}{hp_note}.</li>
      <li><strong>Saves</strong> Fortitude {_mod(d['saves']['fortitude'])},
        Reflex {_mod(d['saves']['reflex'])}, Will {_mod(d['saves']['will'])}
        &mdash; ability modifier{level_term} + proficiency.</li>
      <li><strong>Perception {_mod(d['perception'])}</strong> and
        <strong>Class DC {d['class_dc']}</strong> &mdash; same arithmetic,
        Class DC on the key attribute
        ({_esc(ctx['character'].get('keyability', '')).upper()}).</li>
      <li><strong>Untrained skills</strong> {untrained}</li>{bonus_item}
      <li><strong>Shield</strong> Hardness, HP and Broken Threshold are the
        item&rsquo;s own values plus any etched rune. Bonuses from spells,
        feats and other effects are left out on purpose &mdash; a status bonus
        may not be active when you need the shield, so the printed figure is
        what it reliably blocks.</li>
      <li><strong>Strikes</strong> use the damage die recorded on the character,
        one size larger where a feat or feature makes it so; striking runes add
        dice. The attack roll uses Dexterity for ranged and thrown attacks, the
        better of Strength or Dexterity for finesse, Strength otherwise. Damage
        includes what the character&rsquo;s features, feats and worn items always
        add, by the rank with that weapon.{strike_item}</li>
    </ul>
    <p><strong>Speed</strong> starts from: {speed_bases}. The bonuses and
    penalties listed above are added, worn armor&rsquo;s Speed penalty among
    them. It is the Speed at rest: what only a rage, a stance or another shape
    gives is not included.</p>
    <p>Not modelled: temporary bonuses, a bonus to a Lore, a feat&rsquo;s bonus
    to anything other than AC, saves, Perception, initiative, skills, Strikes,
    Hit Points or Speed, focus points, and anything a rules-glossary entry adds
    that is not recorded in the character data.</p>
  </div>
  {_foot(ctx['name'], "Sheet Notes")}
</section>"""


#: The fields of a character file's `story`, in the order they print. Its
#: exploration activity is on the tent card.
_STORY_LABELS = {
    "concept": "Concept",
    "appearance": "Appearance",
    "roleplaying": "Roleplaying",
    "introduction": "Introduction",
    "backstory": "Backstory",
    "hooks": "Hooks for the GM",
}


def _player_text(character: dict[str, Any]) -> dict[str, list[tuple[str, Any]]]:
    """What the player wrote that no other page prints, as (heading, text or
    list of texts): the `story`, `notes` and `openItems` of a character file,
    and the notes on its Pathfinder Society record as a whole. The notes on one
    chronicle are on that chronicle's page. An export has `notes` at most."""
    if not _native.is_native(character):
        text = character.get("build", character).get("notes")
        return {"notes": [("Notes", text)] if isinstance(text, str) and text.strip() else []}
    story = character.get("story") if isinstance(character.get("story"), dict) else {}
    society = character.get("organizedPlay")
    notes = [
        (str(note.get("heading") or "Note"), note.get("body"))
        for note in character.get("notes") or [] if isinstance(note, dict)
    ]
    if isinstance(society, dict):
        notes.append(("Pathfinder Society", society.get("notes")))
    found = {
        "story": [(label, story.get(field)) for field, label in _STORY_LABELS.items()],
        "notes": notes,
        "open_items": [("Still to decide", character.get("openItems"))],
    }

    def written(text: Any) -> Any:
        return [t for t in text if str(t or "").strip()] if isinstance(text, list) else str(text or "").strip()

    return {part: [(heading, t) for heading, text in rows if (t := written(text))] for part, rows in found.items()}


def _page_story(ctx: dict[str, Any]) -> str:
    """The player's own text, on as many sheets of paper as it takes. Behind
    everything the sheet works out, so that no other page moves for it."""
    body = "".join(
        f"<h3>{_esc(heading)}</h3>"
        + (f"<ul>{''.join(f'<li>{_note_html(one)}</li>' for one in text)}</ul>" if isinstance(text, list)
           else _prose_html(text))
        for rows in ctx["player_text"].values() for heading, text in rows
    )
    if not body:
        return ""
    return f"""
<section class="page" data-sec="story">
  {_section("Story and Notes", "In the player&rsquo;s words,<br>as recorded")}
  <div class="prose">{body}</div>
  {_foot(ctx['name'], "Story and Notes")}
</section>"""


_OGL_PARAS = [
    "The following text is the property of Wizards of the Coast, Inc. and is Copyright 2000 Wizards of the Coast, Inc. (“Wizards”). All Rights Reserved.",
    "<b>1. Definitions:</b> (a)“Contributors” means the copyright and/or trademark owners who have contributed Open Game Content; (b)“Derivative Material” means copyrighted material including derivative works and translations (including into other computer languages), potation, modification, correction, addition, extension, upgrade, improvement, compilation, abridgment or other form in which an existing work may be recast, transformed or adapted; (c) “Distribute” means to reproduce, license, rent, lease, sell, broadcast, publicly display, transmit or otherwise distribute; (d)“Open Game Content” means the game mechanic and includes the methods, procedures, processes and routines to the extent such content does not embody the Product Identity and is an enhancement over the prior art and any additional content clearly identified as Open Game Content by the Contributor, and means any work covered by this License, including translations and derivative works under copyright law, but specifically excludes Product Identity. (e) “Product Identity” means product and product line names, logos and identifying marks including trade dress; artifacts; creatures characters; stories, storylines, plots, thematic elements, dialogue, incidents, language, artwork, symbols, designs, depictions, likenesses, formats, poses, concepts, themes and graphic, photographic and other visual or audio representations; names and descriptions of characters, spells, enchantments, personalities, teams, personas, likenesses and special abilities; places, locations, environments, creatures, equipment, magical or supernatural abilities or effects, logos, symbols, or graphic designs; and any other trademark or registered trademark clearly identified as Product identity by the owner of the Product Identity, and which specifically excludes the Open Game Content; (f) “Trademark” means the logos, names, mark, sign, motto, designs that are used by a Contributor to identify itself or its products or the associated products contributed to the Open Game License by the Contributor (g) “Use”, “Used” or “Using” means to use, Distribute, copy, edit, format, modify, translate and otherwise create Derivative Material of Open Game Content. (h) “You” or “Your” means the licensee in terms of this agreement.",
    "<b>2. The License:</b> This License applies to any Open Game Content that contains a notice indicating that the Open Game Content may only be Used under and in terms of this License. You must affix such a notice to any Open Game Content that you Use. No terms may be added to or subtracted from this License except as described by the License itself. No other terms or conditions may be applied to any Open Game Content distributed using this License.",
    "<b>3. Offer and Acceptance:</b> By Using the Open Game Content You indicate Your acceptance of the terms of this License.",
    "<b>4. Grant and Consideration:</b> In consideration for agreeing to use this License, the Contributors grant You a perpetual, worldwide, royalty-free, non-exclusive license with the exact terms of this License to Use, the Open Game Content.",
    "<b>5. Representation of Authority to Contribute:</b> If You are contributing original material as Open Game Content, You represent that Your Contributions are Your original creation and/or You have sufficient rights to grant the rights conveyed by this License.",
    "<b>6. Notice of License Copyright:</b> You must update the COPYRIGHT NOTICE portion of this License to include the exact text of the COPYRIGHT NOTICE of any Open Game Content You are copying, modifying or distributing, and You must add the title, the copyright date, and the copyright holder’s name to the COPYRIGHT NOTICE of any original Open Game Content you Distribute.",
    "<b>7. Use of Product Identity:</b> You agree not to Use any Product Identity, including as an indication as to compatibility, except as expressly licensed in another, independent Agreement with the owner of each element of that Product Identity. You agree not to indicate compatibility or co-adaptability with any Trademark or Registered Trademark in conjunction with a work containing Open Game Content except as expressly licensed in another, independent Agreement with the owner of such Trademark or Registered Trademark. The use of any Product Identity in Open Game Content does not constitute a challenge to the ownership of that Product Identity. The owner of any Product Identity used in Open Game Content shall retain all rights, title and interest in and to that Product Identity.",
    "<b>8. Identification:</b> If you distribute Open Game Content You must clearly indicate which portions of the work that you are distributing are Open Game Content.",
    "<b>9. Updating the License:</b> Wizards or its designated Agents may publish updated versions of this License. You may use any authorized version of this License to copy, modify and distribute any Open Game Content originally distributed under any version of this License.",
    "<b>10. Copy of this License:</b> You MUST include a copy of this License with every copy of the Open Game Content You Distribute.",
    "<b>11. Use of Contributor Credits:</b> You may not market or advertise the Open Game Content using the name of any Contributor unless You have written permission from the Contributor to do so.",
    "<b>12. Inability to Comply:</b> If it is impossible for You to comply with any of the terms of this License with respect to some or all of the Open Game Content due to statute, judicial order, or governmental regulation then You may not Use any Open Game Material so affected.",
    "<b>13. Termination:</b> This License will terminate automatically if You fail to comply with all terms herein and fail to cure such breach within 30 days of becoming aware of the breach. All sublicenses shall survive the termination of this License.",
    "<b>14. Reformation:</b> If any provision of this License is held to be unenforceable, such provision shall be reformed only to the extent necessary to make it enforceable.",
    "<b>15. COPYRIGHT NOTICE:</b> Open Game License v 1.0a Copyright 2000, Wizards of the Coast, Inc. System Reference Document © 2000, Wizards of the Coast, Inc.; Authors Jonathan Tweet, Monte Cook, Skip Williams, based on original material by E. Gary Gygax and Dave Arneson. Pathfinder Core Rulebook (Second Edition) © 2019, Paizo Inc.; Designers: Logan Bonner, Jason Bulmahn, Stephen Radney-MacFarland, and Mark Seifter. Additional Open Game Content from the Pathfinder sourcebooks listed on this sheet, © Paizo Inc.",
]


# The sheet embeds the Noto subsets as base64 WOFF2, which makes every
# rendered file a redistribution of the Font Software in its own right. OFL
# Condition 2 wants each such copy to carry the copyright notice *and* the
# licence; naming the licence is not enough, and the subsets no longer carry
# it internally (pyftsubset's default --name-IDs drops name IDs 13/14, the
# licence notice and URL -- see sheet_assets.py). So it is reproduced here,
# the same way the OGL is, and for the same reason.
_OFL_COPYRIGHT = (
    "Copyright 2022 The Noto Project Authors " "(https://github.com/notofonts/latin-greek-cyrillic)"
)

_OFL_PARAS = [
    "This Font Software is licensed under the SIL Open Font License, Version 1.1. "
    "This license is copied below, and is also available with a FAQ at: "
    "https://openfontlicense.org",
    "<b>SIL OPEN FONT LICENSE Version 1.1 &mdash; 26 February 2007</b>",
    "<b>PREAMBLE</b> The goals of the Open Font License (OFL) are to stimulate "
    "worldwide development of collaborative font projects, to support the font "
    "creation efforts of academic and linguistic communities, and to provide a "
    "free and open framework in which fonts may be shared and improved in "
    "partnership with others.",
    "The OFL allows the licensed fonts to be used, studied, modified and "
    "redistributed freely as long as they are not sold by themselves. The fonts, "
    "including any derivative works, can be bundled, embedded, redistributed "
    "and/or sold with any software provided that any reserved names are not used "
    "by derivative works. The fonts and derivatives, however, cannot be released "
    "under any other type of license. The requirement for fonts to remain under "
    "this license does not apply to any document created using the fonts or their "
    "derivatives.",
    "<b>DEFINITIONS</b> &ldquo;Font Software&rdquo; refers to the set of files "
    "released by the Copyright Holder(s) under this license and clearly marked as "
    "such. This may include source files, build scripts and documentation.",
    "&ldquo;Reserved Font Name&rdquo; refers to any names specified as such after "
    "the copyright statement(s).",
    "&ldquo;Original Version&rdquo; refers to the collection of Font Software "
    "components as distributed by the Copyright Holder(s).",
    "&ldquo;Modified Version&rdquo; refers to any derivative made by adding to, "
    "deleting, or substituting &mdash; in part or in whole &mdash; any of the "
    "components of the Original Version, by changing formats or by porting the "
    "Font Software to a new environment.",
    "&ldquo;Author&rdquo; refers to any designer, engineer, programmer, technical "
    "writer or other person who contributed to the Font Software.",
    "<b>PERMISSION &amp; CONDITIONS</b> Permission is hereby granted, free of "
    "charge, to any person obtaining a copy of the Font Software, to use, study, "
    "copy, merge, embed, modify, redistribute, and sell modified and unmodified "
    "copies of the Font Software, subject to the following conditions:",
    "<b>1)</b> Neither the Font Software nor any of its individual components, in "
    "Original or Modified Versions, may be sold by itself.",
    "<b>2)</b> Original or Modified Versions of the Font Software may be bundled, "
    "redistributed and/or sold with any software, provided that each copy contains "
    "the above copyright notice and this license. These can be included either as "
    "stand-alone text files, human-readable headers or in the appropriate "
    "machine-readable metadata fields within text or binary files as long as those "
    "fields can be easily viewed by the user.",
    "<b>3)</b> No Modified Version of the Font Software may use the Reserved Font "
    "Name(s) unless explicit written permission is granted by the corresponding "
    "Copyright Holder. This restriction only applies to the primary font name as "
    "presented to the users.",
    "<b>4)</b> The name(s) of the Copyright Holder(s) or the Author(s) of the Font "
    "Software shall not be used to promote, endorse or advertise any Modified "
    "Version, except to acknowledge the contribution(s) of the Copyright Holder(s) "
    "and the Author(s) or with their explicit written permission.",
    "<b>5)</b> The Font Software, modified or unmodified, in part or in whole, "
    "must be distributed entirely under this license, and must not be distributed "
    "under any other license. The requirement for fonts to remain under this "
    "license does not apply to any document created using the Font Software.",
    "<b>TERMINATION</b> This license becomes null and void if any of the above " "conditions are not met.",
    "<b>DISCLAIMER</b> THE FONT SOFTWARE IS PROVIDED &ldquo;AS IS&rdquo;, WITHOUT "
    "WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO ANY "
    "WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND "
    "NONINFRINGEMENT OF COPYRIGHT, PATENT, TRADEMARK, OR OTHER RIGHT. IN NO EVENT "
    "SHALL THE COPYRIGHT HOLDER BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER "
    "LIABILITY, INCLUDING ANY GENERAL, SPECIAL, INDIRECT, INCIDENTAL, OR "
    "CONSEQUENTIAL DAMAGES, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, "
    "ARISING FROM, OUT OF THE USE OR INABILITY TO USE THE FONT SOFTWARE OR FROM "
    "OTHER DEALINGS IN THE FONT SOFTWARE.",
]


def _page_legal(ctx: dict[str, Any]) -> str:
    orc = sorted(ctx["orc_books"])
    ogl = sorted(ctx["ogl_books"])

    # A deity block reproduces more than mechanics: a title, areas of concern,
    # edicts, anathema and iconography are Reserved Material under the ORC
    # License (Product Identity under the OGL), not the generic game content
    # either licence grants freely. Say which permission actually covers it,
    # in the terms of the deity's own licence, and only when such a block was
    # rendered.
    deity_note = ""
    if ctx["deity"]["status"] == "resolved":
        if ctx["deity"]["entry"]["regime"] == "OGL 1.0a":
            licence, reserved = "Open Game License", "Product Identity"
        else:
            licence, reserved = "ORC License", "Reserved Material"
        deity_note = (
            f"<p><strong>{reserved}.</strong> The mechanical content "
            "above &mdash; divine font, sanctification, skill, favored weapon, "
            "domains and spell lists &mdash; is generic game content under the "
            f"{licence}. A deity&rsquo;s name, title, areas of concern, "
            f"edicts, anathema, iconography and descriptive text are {reserved} "
            "under that licence and remain the property of Paizo Inc.; "
            "they appear here as a descriptive reference in a free, "
            "non-commercial character sheet under the Community Use Policy "
            f"above, not as an exercise of the {licence}.</p>"
        )
    orc_list = ", ".join(f"<em>{_esc(b)}</em>" for b in orc) or "—"
    ogl_section = ""
    if ogl:
        ogl_section = f"""
    <h4>Open Game License content</h4>
    <p>Rules text on this sheet drawn from {", ".join(f"<em>{_esc(b)}</em>" for b in ogl)}
    is Open Game Content, licensed under the Open Game License v1.0a,
    reproduced in full below. Original material on this sheet &mdash; the
    layout, the artwork, and everything about the character
    {_esc(ctx['name'])} &mdash; is not Open Game Content.</p>
    <h4>Open Game License Version 1.0a</h4>
    <div class="ogl">{"".join(f"<p>{p}</p>" for p in _OGL_PARAS)}</div>"""

    # One section, not two. Every notice here answers the same question --
    # what is on this sheet that isn't the author's, and under what permission
    # -- so the short attributions lead and the two full licence texts follow
    # them, rather than the font licence starting a section of its own that
    # reads as a separate subject.
    return f"""
<section class="page" data-sec="attribution">
  {_section("Notices & Attribution",
            "Licence text for the rules content<br>"
            "and the fonts reproduced here")}
  <div class="legal">
    <h4>Paizo Community Use Policy</h4>
    <p>This character sheet uses trademarks and/or copyrights owned by Paizo
    Inc., used under Paizo&rsquo;s Community Use Policy
    (paizo.com/licenses/communityuse). We are expressly prohibited from
    charging you to use or access this content. This character sheet is not
    published, endorsed, or specifically approved by Paizo. For more
    information about Paizo Inc. and Paizo products, visit paizo.com.</p>

    <h4>ORC License attribution notice</h4>
    <p>This work includes material from {orc_list}, &copy; Paizo Inc., used
    under the ORC License. The ORC License is available at paizo.com/orclicense
    and is registered with the U.S. Copyright Office, Library of Congress,
    TX&nbsp;9-307-067.</p>
    {deity_note}
    <h4>Artwork and typography</h4>
    <p>Every ornament and icon on this sheet &mdash; the spiral section marks,
    the proficiency boxes &mdash; is original inline
    SVG generated by this software. No publisher&rsquo;s artwork, logo, map or
    layout file is embedded. Typography is Noto Serif, Noto Serif Italic and
    Noto Sans, embedded as subsetted WOFF2 and licensed under the SIL Open Font
    License 1.1, reproduced in full below. Action glyphs use the community-created
    Pathfinder2eActions font by u/baughberick (via the PF2e for Foundry VTT system).</p>
    <p>{_esc(_OFL_COPYRIGHT)}</p>
    {ogl_section}
    <h4>SIL Open Font License Version 1.1</h4>
    <div class="ogl">{"".join(f"<p>{p}</p>" for p in _OFL_PARAS)}</div>
  </div>
  {_foot(ctx['name'], "Notices & Attribution")}
</section>"""


# --------------------------------------------------------------------------
# Context assembly
# --------------------------------------------------------------------------


def _ancestry_stats(conn, ancestry_name: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT hp, size, vision FROM ancestry_boosts WHERE ancestry_slug = ?",
        (ancestry_name.lower().replace(" ", "-"),),
    ).fetchone()
    if row is None:
        return None
    return {"hp": row["hp"], "size": row["size"], "vision": (row["vision"] or "normal").replace("-", " ")}


_SIZE_NAMES = {
    "tiny": "Tiny",
    "sm": "Small",
    "small": "Small",
    "med": "Medium",
    "medium": "Medium",
    "lg": "Large",
    "large": "Large",
}


def _armor_stats(
    character: dict[str, Any], lib: _Library, abilities: dict[str, int]
) -> tuple[dict | None, str]:
    """Worn armor's printable stats, with the Strength-threshold adjustment
    applied: meeting the armor's Strength value removes its check penalty and
    reduces its Speed penalty by 5 feet. Armor that is only carried isn't what
    Armor Class is worked out from, so it is passed over. A hide or shell that
    is armor counts whether it is recorded or not (`worn_armor`)."""
    worn = worn_armor.find(lib._conn, character)
    natural = worn if worn and worn.granted_by else None
    for item in [natural.row] if natural else character.get("armor", []) or []:
        if natural:
            entry = {"name": natural.name, "system": natural.system}
        elif not (isinstance(item, dict) and item.get("name") and item.get("worn")):
            continue
        else:
            entry = lib.get(item["name"], "item")
            if not entry or entry["type"] != "armor":
                continue
            if worn and item is worn.row and worn.adjusted_by:
                entry = {"name": f"{worn.name} with {' and '.join(worn.adjusted_by)}", "system": worn.system}
        system = entry["system"]
        potency = max(m.recorded_rune(item, "armor-potency"), m.built_in_rune(system, "potency"))
        tier = max(m.recorded_rune(item, "resilient"), m.built_in_rune(system, "resilient"))
        check = system.get("checkPenalty") or 0
        threshold = system.get("strength")
        str_mod = m.ability_mod(abilities["str"])
        note = ""
        if threshold is not None and str_mod >= threshold:
            # Kept to one line: this sits at the foot of the narrowest column
            # on page 1, where a long sentence costs three lines of height.
            note = (
                f"Strength {_mod(str_mod)} meets this armor&rsquo;s "
                f"{threshold} &mdash; no check penalty, Speed penalty "
                f"reduced by 5 ft."
            )
            check = 0
        return {
            # As with the shield above: name the resolved item, so the AC block
            # can't imply a temporary effect is in play.
            "display_name": entry["name"],
            "category": system.get("category") or "light",
            "ac_bonus": system.get("acBonus") or 0,
            "dex_cap": system.get("dexCap") if system.get("dexCap") is not None else 0,
            "check_penalty": check or 0,
            "speed_penalty": m.armor_speed_penalty(system, str_mod),
            "potency": potency,
            "rune_labels": _rune_labels(
                lib,
                ([f"+{potency} potency"] if potency else []) + ([m.rune_label("resilient", tier)] if tier else []),
                _property_runes(item),
                system,
            ),
        }, note
    return None, ""


def _subclass_label(subclasses: list[dict[str, Any]], character: dict[str, Any]) -> str:
    """Format the subclass and archetype subtitle under class & level on Page 1.

    Combines the class subclass choice (e.g. 'Flurry', 'Warpriest', 'Thief')
    and any taken archetype dedications (e.g. 'Fighter Archetype'). Falls back
    to 'Key attribute STR' when no subclass or archetype dedication is active.
    """
    parts = []
    # A choice only a later feat or feature is known to have added is not what
    # the character's subclass is called, even when the original isn't on record.
    if subclasses and subclasses[0].get("granted_level", 1) == 1:
        parts.append(subclasses[0]["name"])

    archetypes = []
    for feat in character.get("feats", []) or []:
        if isinstance(feat, (list, tuple)) and feat:
            name = str(feat[0]).strip()
            if name.lower().endswith(" dedication"):
                arch_name = name[:-11].strip()
                if arch_name and arch_name not in archetypes:
                    archetypes.append(arch_name)

    if archetypes:
        if len(archetypes) == 1:
            parts.append(f"{archetypes[0]} Archetype")
        else:
            arch_str = " & ".join(archetypes)
            parts.append(f"{arch_str} Archetypes")

    if parts:
        return " · ".join(parts)

    keyability = character.get("keyability")
    if keyability:
        return f"Key attribute {str(keyability).upper()}"
    return ""


def _license_split(lib: _Library) -> tuple[set[str], set[str]]:
    """Which sourcebooks the sheet reproduced text from, split by licence
    regime, so the attribution page lists only what is actually on the page."""
    orc: set[str] = set()
    ogl: set[str] = set()
    for entry in lib.used:
        if not entry.get("source_book"):
            continue
        (orc if entry["regime"] == "ORC License" else ogl).add(entry["source_book"])
    return orc, ogl


def _build_context(
    character: dict[str, Any],
    lib: _Library,
    conn,
) -> dict[str, Any]:
    level = int(character.get("level") or 1)
    prof_level = m.proficiency_level({**character, "level": level})
    abilities = m.default_character_abilities(character)
    derived = build_tools.calculate_derived_stats(character)
    prof = character.get("proficiencies", {}) or {}

    deity = _deity_info(character, lib)
    armor, armor_note = _armor_stats(character, lib, abilities)
    shield = _shield_stats(character, lib)
    strike_rows, warnings = _strikes(
        character, abilities, prof_level, prof, lib, deity, derived["weapon_ranks"],
        derived.get("untrained_weapon_proficiency", {}).get("value", 0),
    )
    ancestry_stats = _ancestry_stats(conn, character.get("ancestry") or "")
    subclasses = lib.subclass_selections(character.get("class") or "", character)

    size = _SIZE_NAMES.get(
        str(character.get("size") or (ancestry_stats or {}).get("size") or "").lower(),
        str(character.get("sizeName") or "Medium"),
    )

    # Both daily-preparation blocks read the same parsed apparitions: the
    # wandering feats' gates are Lore skills the attunement grants.
    apparitions = _apparitions(character, conn, lib, abilities, prof_level, derived["lores"])
    # A Lore an apparition grants is training that arrives with the morning's
    # attunement, so it belongs in the apparition block rather than the skills
    # table -- unless the character also holds it permanently, in which case
    # the background or feat that granted it keeps it on page 1.
    permanent = _permanent_lores(character, conn)
    hidden_lores = frozenset(
        lore["name"].lower()
        for app in apparitions
        for lore in app["lore_rows"]
        if lore["name"].lower() not in permanent
    )

    # The inventory table and the item rules text are two sections now, but
    # one walk of the character's gear -- built here so neither section has to
    # resolve the same items again to find out what the other will print.
    inventory_rows, carried = _inventory(character, lib)
    item_rules = [
        entry for entry in (lib.get(n, "item") for n in carried) if entry and entry.get("desc_html")
    ]

    as_recorded = (character.get("_derivation") or {}).get("as_recorded")
    return {
        "character": character,
        "lib": lib,
        "level": level,
        "proficiency_level": prof_level,
        "abilities": abilities,
        "derived": derived,
        "name": character.get("name") or "Unnamed character",
        "size": size,
        "speed": derived["speeds"]["land"]["total"],
        "other_speeds": ", ".join(
            f"{kind} {speed['total']} ft." for kind, speed in derived["speeds"].items() if kind != "land"
        ),
        # Only worth a line when it beats ordinary sight. A heritage can also
        # upgrade vision (item_senses), which isn't read here -- so this is the
        # ancestry baseline, and the character's own `specials` carry the rest.
        "vision": ((ancestry_stats or {}).get("vision") or "").replace("normal", ""),
        "deity": deity,
        "armor": armor,
        "armor_note": armor_note,
        "shield": shield,
        "strikes": strike_rows,
        "as_recorded": as_recorded,
        "warnings": ([as_recorded["note"]] if as_recorded else []) + warnings + [dc["note"] for dc in derived["class_dcs"] if "note" in dc]
        + derived["armor"]["conflicts"],
        "skills": _skill_rows(character, prof_level, derived, hidden_lores),
        "class_dcs": [
            {**dc, "label": f"{dc['class']} DC" if dc["class"] else "Class DC"} for dc in derived["class_dcs"]
        ],
        "exploration_activity": character.get("explorationActivity"),
        "skill_actions": _skill_actions(character, lib, conn),
        "apparitions": apparitions,
        "wandering": _wandering_feats(character, apparitions, conn),
        "inventory_rows": inventory_rows,
        "item_rules": item_rules,
        "spellcasting": _spellcasting(character, level, lib),
        "class_features": lib.class_features(character.get("class") or "", level, character),
        "subclasses": subclasses,
        # Repeating the class name under "Fighter 9" tells the reader nothing;
        # classes with no subclass mechanic get their key attribute instead.
        "subclass_label": _subclass_label(subclasses, character),
        "ancestry_stats": ancestry_stats,
        "ledger": character.get("ledger") or [],
        "quick_reference": character.get("quickReference"),
        "variant_rules": variants.active(character),
    }


# Sections a reader can switch off before printing, in document order. The
# statistics page and the two quick-reference tables are deliberately not
# among them: they are the sheet, and a switch that can empty it invites
# printing a character sheet with no character on it. Everything here is
# reference material that a player who keeps the rules to hand, or who has
# the file open on a phone, may not want on paper.
_OPTIONAL_SECTIONS = [
    ("advancement", "Advancement"),
    ("ledger", "Gold journal"),
    ("pfs", "Pathfinder Society"),
    ("skill-actions", "Skill actions"),
    ("spells", "Spells"),
    ("features", "Features"),
    ("item-rules", "Item rules"),
    ("quick-reference", "Quick reference"),
    ("tent-card", "Tent card"),
    ("notes", "Sheet notes"),
    ("story", "Story and notes"),
    ("attribution", "Notices"),
]

# Unchecking a box hides that section in this browser. It does not remove
# anything from the file -- which matters for the notices: the OGL and OFL
# text has to travel with what the sheet carries, and it still does. This is
# the print-dialog page range, in a form that doesn't need counting pages.
_NOTICES_TIP = "The licence text stays in the file either way &mdash; " "this only leaves it off the paper."


def replacing(out: Path, kind: str) -> list[str]:
    """A warning if writing `kind` to `out` replaces something else, such as
    the chronicle sheet of the same character. Rendering again to the same path
    is how a sheet is brought up to date, and needs none."""
    if not out.is_file():
        return []
    text = out.read_text(encoding="utf-8", errors="replace")
    if re.search('<section class="page(?: long)?" data-sec="core">', text):
        held = "a character sheet"
    elif " &mdash; Organized Play record</title>" in text:
        held = "a chronicle sheet"
    else:
        held = "a file that is not one of these sheets"
    return [] if held == kind else [f"{out.name} held {held}, which {kind} has now replaced."]


def _toolbar(sections: list[str]) -> str:
    picks = ""
    for key, label in _OPTIONAL_SECTIONS:
        if key not in sections:
            continue
        tip = f' title="{_NOTICES_TIP}"' if key == "attribution" else ""
        picks += f'<label{tip}><input type="checkbox" checked value="{key}">' f"{label}</label>"
    if picks:
        picks = f'<div class="picks"><b>Print:</b>{picks}</div>'
    return f"""
<div class="toolbar">
  <button onclick="window.print()">Print / Save as PDF</button>
  <span class="tip">Enable &ldquo;background graphics&rdquo; in the print dialog
    so the tinted panels come through.</span>
  {picks}
</div>
"""


# Fails open: with scripting off every box stays ticked and the whole sheet
# prints, which is the same behaviour the file had before the switches existed.
_TOGGLE_SCRIPT = """
<script>
document.querySelectorAll('.toolbar input[type=checkbox]').forEach(function (box) {
  box.addEventListener('change', function () {
    document.querySelectorAll('[data-sec="' + box.value + '"]').forEach(
      function (page) { page.classList.toggle('off', !box.checked); });
  });
});
</script>
"""


class _PageShape(HTMLParser):
    """Whether a caller's HTML is made of complete pages: `loose` if some of
    it is outside one, `unbalanced` if its tags would swallow or cut off what
    follows. Only container tags are matched up; HTML lets the rest be left open."""

    _CONTAINERS = frozenset({"article", "aside", "div", "footer", "header", "main", "ol", "section", "table", "ul"})
    _UNSEEN = frozenset({"link", "script", "style"})

    def __init__(self, markup: str):
        super().__init__()
        self.open: list[str] = []
        self.loose = self.unbalanced = False
        self.feed(markup)
        self.close()
        self.unbalanced |= bool(self.open)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        given = dict(attrs)
        page = "page" in (given.get("class") or "").split() and given.get("data-sec") == "quick-reference"
        self.loose |= not self.open and tag not in self._UNSEEN and not (page and tag in self._CONTAINERS)
        if tag in self._CONTAINERS:
            self.open.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag not in self._CONTAINERS:
            return
        if self.open and self.open[-1] == tag:
            self.open.pop()
        else:
            self.unbalanced = True

    def handle_data(self, data: str) -> None:
        self.loose |= not self.open and bool(data.strip()) and self.lasttag not in self._UNSEEN


def _extra_page_warnings(extra_pages: list[str]) -> list[str]:
    """What a caller's page won't do because of how it is written. It is
    inserted as it is either way."""
    found = []
    for index, markup in enumerate(extra_pages):
        shape = _PageShape(markup)
        if shape.unbalanced:
            found.append(
                f"extra_pages[{index}] has a container tag that isn't closed, or closes one it didn't open, "
                f"so the pages after it may run into it or lose their layout."
            )
        elif shape.loose:
            found.append(
                f'extra_pages[{index}] has content outside a <section class="page" data-sec="quick-reference">. '
                f"That content may not start on a new sheet of paper or follow the Quick reference checkbox."
            )
    return found


# --------------------------------------------------------------------------
# The tool
# --------------------------------------------------------------------------


@_native.warns_of_schema_errors
def render_character_sheet(
    character: _native.CharacterInput,
    output_path: str,
    paper: str = "letter",
    logo_path: str | None = None,
    symbol_dir: str | None = None,
    level: int | None = None,
    extra_pages: list[str] | None = None,
    variant_rules: list[str] | None = None,
    story_pages: bool = True,
) -> dict[str, Any]:
    """Write a print-ready, fully self-contained HTML character sheet and
    return a summary of what went onto it.

    `extra_pages` adds pages of the caller's own, such as a hand-written
    reference card, to the same file. **Each string is inserted exactly as
    given**: nothing in it is escaped, checked for safety or restyled, and a
    script in it runs when the sheet is opened, so pass only HTML you wrote or
    trust. Give each page as a complete
    `<section class="page" data-sec="quick-reference">...</section>`. The class
    starts it on a new sheet of paper, and the `data-sec` puts it under the
    toolbar's "Quick reference" checkbox. A `<style>` beside or inside the
    section works, but it applies to the whole document, so scope its rules
    under a class of your own. Anything else is inserted all the same, and
    `warnings` says what it won't do. The pages follow this project's own
    quick-reference cards (the character's `quickReference.pages`), ahead of
    the rules text and the licence page, which stays last.

    The rendered file has no external dependencies of any kind -- fonts are
    inlined as base64 WOFF2, all ornament is generated inline SVG, and nothing
    at all is fetched at view time -- so it can be sent to a player as a single
    attachment and printed unchanged. Open it and use the browser's own Print
    dialog (enable background graphics).

    A toolbar above the sheet, hidden when printing, carries a checkbox per
    optional section: skill actions, spells, features, item rules, the tent
    card, sheet notes, story and notices, each on by default and each shown only
    when the character has that section. Unchecking one hides it on screen
    and leaves it out of the print, so a player who keeps the rules to hand
    can print the statistics page and the two quick-reference tables alone.
    The statistics page, spellcasting slots and inventory have no switch:
    they are the sheet.
    Nothing is removed from the file itself -- notably the licence text, which
    has to travel with what the sheet carries and still does. The switches are
    the file's only script, some twenty lines inline; with scripting off every
    box stays ticked and the whole sheet prints as before.

    The HTML is written to `output_path` and deliberately not returned: a
    real sheet runs to 150 KB or more, which would swamp a tool response.

    Sections are ordered quick reference first, rules text behind it, since
    the tables are handled constantly during a session and the rules text is
    looked at once. Each is rendered only when the character data supports it:

    * `core` -- attributes, skills, AC and shield, saves, HP, Perception,
      strikes, spell DC, conditions tracker. One physical page, unless the
      skills alone are too many for it: then it can run on to a second, and
      `warnings` says so.
    * `strikes` -- the Strikes that page 1 has no room for, with a line on
      page 1 that they are here. `rendered.strikes_continued` counts them.
    * `advancement` -- every feat and class feature as a level-by-level
      table, ancestry/general/skill on one side and class abilities on the
      other, marking which lines are automatic rather than chosen.
    * `spellcasting` -- the slot table alone: every source's spells, what's
      prepared, and a bubble per slot to strike off as it's spent.
    * `inventory` -- the carried-gear table alone: quantity, Bulk, price.
    * `pfs` -- the character's Pathfinder Society record, read from a native
      document's `organizedPlay` block: a summary page (level, XP, currency
      on hand, Reputation per faction, adventures played), a gold journal, a
      validation page if anything about the chronicle chain doesn't add up,
      and one page per chronicle in the order it was applied. With an
      earlier `level`, only the chronicles played up to it, and the coins
      they left. Reuses
      `pfs_render_chronicle_sheet`'s own page layout, folded under one
      shared toggle rather than that tool's four. Absent for a Pathbuilder
      export, which has nowhere to carry this.
    * `skill-actions` -- the skill actions the character's training unlocks,
      in full. Trained-gated ones only (actions anyone can attempt untrained
      are the basic rules, not this character's options), and downtime
      actions are left off a play sheet.
    * `spells` -- every spell's complete rules text and traits, alphabetical
      across all casting sources.
    * `features` -- led by a deity block where there is one (see below), then
      ancestry, heritage, background, level-appropriate auto-granted class
      features, any detected subclass, and every feat.
    * `item-rules` -- full text for the carried gear, in inventory order.
    * `tent-card` -- a fold-in-half table tent: portrait, AC, Perception,
      Speed, saves, every Class DC, the four recall-knowledge skills (Arcana,
      Nature, Occultism, Religion) and the character's exploration activity
      (`story.explorationActivity` on a native document; defaults to
      "Search" for anything else), printed twice on one page so it stands up
      readable from both sides once folded. Always one physical page:
      `warnings` says when its text is too long for that and is cut off.
    * `notes` -- how each number was derived.
    * `story` -- what the player wrote: a native document's `story`, its
      `notes` (with those on its Society record as a whole) and, under a
      heading of their own, its `openItems`. As many pages as the text needs,
      and none without any.
    * `attribution` -- only the sourcebooks actually quoted.

    The deity block distinguishes three cases, reported as `deity.status`:

    * `none` -- the character follows no deity, including when the export
      writes its own placeholder ("Not set", an empty string, a dash). No
      block is rendered.
    * `resolved` -- the recorded name matched the rules data. Renders every
      mechanical field the game defines (divine font, sanctification, skill,
      favored weapon, primary and alternate domains, divine attribute, and the
      deity's cleric spells resolved to names by rank) followed by its full
      descriptive text: title, areas of concern, edicts, anathema, iconography.
      Pantheons, covenants and philosophies resolve here too, labelled as such.
    * `unrecognized` -- a name is recorded but isn't in the database, i.e. a
      home-game or non-standard pantheon. Renders a labelled block with ruled
      lines for the standard fields to be filled in by hand. This is *not*
      treated as a defect in the character data and is deliberately kept out
      of `unresolved`.

    Everything is derived from `character` plus this project's ingested rules
    data -- there is no authored commentary, so a sheet is exactly as complete
    as the character export it came from. Two things follow from that worth
    knowing before you call it:

    * A character with no `spellCasters` block gets no spell pages, even if
      the class is a caster. Pathbuilder exports populate it; hand-written
      character JSON often doesn't.
    * Class features come from the ingested `class_progression.granted_items`
      filtered to the character's level, because exports record only choices.
      A subclass (cleric doctrine, druid order) is read from the option names
      in the character's free-text `specials` and feat choices, which is
      best-effort -- check `subclass` in the result. Of several options of one
      choice, it is the one labelled primary ("Primary Apparition: ..."), or
      else the first recorded that no feat or later class feature added.

    `paper` accepts 'letter' (default) or 'a4'; it sets the @page size, and
    content reflows rather than being scaled.

    `logo_path` embeds an image top-left on page 1 in place of the sheet's own
    spiral mark -- intended for the Pathfinder logo from Paizo's Community Use
    Package, which the Community Use FAQ permits on free fan material. Accepts
    PNG, SVG, JPEG, GIF or WebP (not EPS or AI, which browsers can't display).
    The bytes are embedded verbatim and scaled by height with automatic width,
    so the logo is never recoloured, cropped or distorted -- the policy forbids
    altering a logo's colour, typography, design or proportions, and permits
    proportional resizing. Section headings keep the spiral, so the sheet still
    has a mark of its own. Omit to use the spiral everywhere.

    `symbol_dir` points at a directory of deity symbol images named after the
    deity ("Pharasma.png"), such as Paizo's Community Use "Pathfinder Religious
    Symbols" pack -- underscores in place of spaces are matched too, so
    "Sun_Wukong.png" resolves. When the character's deity resolves and a
    matching file exists, the symbol is embedded beside the deity block's stat
    table, again scaled by height only. A missing symbol is not an error: the
    block simply renders without one.

    Returns a dict with the output `path` and `bytes`, the `sections` written,
    counts of what was rendered, the detected `subclass`, the sourcebooks
    quoted under each licence, and -- importantly -- `unresolved` names and
    `warnings`. An item the export calls "Repair Kit" where the rules data has
    "Repair Toolkit" is reported there rather than guessed at or dropped
    silently, so treat a non-empty `unresolved` as something to fix in the
    character data.

    `story_pages=False` leaves the player's own text out of the file, for a
    sheet that others will read: it has the backstory, the hooks for the GM and
    the open questions in full. `story_pages` in the result has the headings
    that were printed, and is None without any.

    `level` applies only to a native character document, and replays its plan
    to that level before rendering -- so one file produces the sheet the
    character had at 1st, has now, or will have at 20th. Gear, coins and spells
    are those that the plan records for that level. Where it has none, they
    and the numbers they change are still those of the character's current level:
    `warnings` and a line on the sheet say so. `level` is ignored for a
    Pathbuilder export, which describes exactly one level and cannot be
    replayed to another.

    `variant_rules` says which variant rules are on, by the names
    `rules_list_variant_rules` gives. Left out, they are the ones a native
    document records in `build.variantRules`; a list passed here replaces those. Proficiency without Level and Stamina
    change the printed numbers exactly as they do
    `build_calculate_derived_stats`; the first page names them, and the notes
    page lists every variant in use, including any recorded but not applied.

    `character` accepts the document itself, or a string naming a
    `.pf2e.yaml` file on disk to load it from.
    """
    character = _native.resolve_input(character)
    # Accepts a native character document, a Pathbuilder envelope, or a bare
    # build. A native document is replayed to `level` first, which is what
    # makes rendering an earlier or later level a parameter rather than a
    # second file.
    # `as_legacy` returns the Pathbuilder-shaped build, which has no
    # organizedPlay field at all -- captured here, ahead of that conversion.
    player_text = _player_text(character) if story_pages else {}
    organized_play = character.get("organizedPlay") if _native.is_native(character) else None
    current_level = (character.get("identity") or {}).get("currentLevel") or 1
    character = variants.activate(_native.as_legacy(character, level), variant_rules)
    if paper not in _PAPER:
        raise ValueError(f"paper must be one of {sorted(_PAPER)}, got {paper!r}")

    out = Path(output_path).expanduser()
    if out.suffix.lower() not in (".html", ".htm"):
        raise ValueError(f"output_path must end in .html, got {out.name!r}")
    if not out.parent.exists():
        raise ValueError(f"directory does not exist: {out.parent}")

    if logo_path is None and _DEFAULT_LOGO_PATH.is_file():
        logo_path = str(_DEFAULT_LOGO_PATH)
    if symbol_dir is None and _DEFAULT_SYMBOL_DIR.is_dir():
        symbol_dir = str(_DEFAULT_SYMBOL_DIR)

    logo_html, logo_warnings, logo_bytes, logo_width = "", [], 0, 0.0
    if logo_path:
        uri, logo_warnings = _logo_data_uri(logo_path)
        logo_bytes = len(uri)
        # Size and seat the logo from its actual ink rather than its canvas, so
        # the visible wordmark matches the character name's cap height and sits
        # on its baseline. Negative margins cancel the file's transparent
        # padding: the image is moved, never rescaled non-uniformly or cropped.
        style = ""
        data = Path(logo_path).expanduser().read_bytes()
        bounds = _png_alpha_bounds(data)
        logo_width = math.inf  # as wide as the stylesheet lets it be
        if bounds:
            pad_top, pad_bottom = bounds
            ink = max(1e-3, 1.0 - pad_top - pad_bottom)
            box = _LOGO_INK_HEIGHT / ink
            logo_width = box * int.from_bytes(data[16:20], "big") / int.from_bytes(data[20:24], "big")
            style = (
                f"height:{box:.1f}px;"
                f"margin-top:{-box * pad_top:.1f}px;"
                # +3px leaves the ink a hair above the text box's bottom,
                # which puts it about on the name's baseline.
                f"margin-bottom:{3 - box * pad_bottom:.1f}px;"
            )
        logo_html = f'<img class="logo" src="{uri}" alt=""' f'{f" style=\"{style}\"" if style else ""}>'

    conn = get_connection()
    try:
        lib = _Library(conn, class_name=str(character.get("class") or ""))
        ctx = _build_context(character, lib, conn)
        ctx["logo_html"] = logo_html
        ctx["warnings"] = ctx["warnings"] + logo_warnings
        ctx["organized_play"] = organized_play
        ctx["player_text"] = player_text
        ctx["earlier_level"] = level if organized_play and level is not None and level < current_level else None

        portrait_val = character.get("portrait") or (character.get("identity") or {}).get("portrait")
        portrait_uri = _resolve_portrait_data_uri(
            portrait_val, output_path, class_name=character.get("class")
        )
        if portrait_uri:
            ctx["portrait_uri"] = portrait_uri
            ctx["portrait_html"] = (
                f'<div class="portrait-box">'
                f'<img class="portrait" src="{portrait_uri}" alt="{_esc(ctx["name"])}">'
                f"</div>"
            )
        else:
            ctx["portrait_uri"] = None
            ctx["portrait_html"] = ""
        ctx["logo_width"] = logo_width
        _fit_pages(ctx, paper)

        if symbol_dir and ctx["deity"]["status"] == "resolved":
            found = _find_symbol(symbol_dir, ctx["deity"]["entry"]["name"])
            if found:
                uri, sym_warnings = _logo_data_uri(str(found))
                ctx["deity"]["symbol_uri"] = uri
                ctx["deity"]["symbol_source"] = str(found)
                ctx["warnings"] = ctx["warnings"] + sym_warnings
        # Pages are built first: rendering is what populates the entry list the
        # licence page reads to decide which sourcebooks to credit.
        # Quick reference first, rules text behind it. The pages a player
        # actually handles mid-session -- the statistics page, the spell slot
        # table, the inventory -- are the first three, and every section that
        # exists to be looked something up in follows. Splitting the slot
        # table off its spell descriptions, and the inventory off its item
        # text, is what makes that possible: as one section each, the tables
        # were stranded on top of a dozen pages nobody re-reads.
        qr_pages = _page_quick_reference(ctx)
        if extra_pages:
            # Caller-supplied cards share the quick-reference toggle, so they
            # belong in reading order right after the cards this project
            # generates from the character's own data -- not stranded after
            # every other section, which is where a bare append would put them.
            qr_pages += "".join(extra_pages)
        pages = (
            _page_core(ctx)
            + _page_strikes(ctx)
            + _page_advancement(ctx)
            + _page_spell_slots(ctx)
            + _page_inventory(ctx)
            + _page_ledger(ctx)
            + _page_organized_play(ctx, conn)
            + qr_pages
            + _page_skill_actions(ctx)
            + _page_spells(ctx)
            + _page_features(ctx)
            + _page_equipment(ctx)
            + _page_tent_card(ctx)
            + _page_notes(ctx)
        )
        story = _page_story(ctx)
        pages += story
        orc_books, ogl_books = _license_split(lib)
        ctx["orc_books"], ctx["ogl_books"] = orc_books, ogl_books
        pages += _page_legal(ctx)

        # Reported in the order they appear in the file, and used to build the
        # toolbar's switches -- a box for a section this character has no pages
        # for would do nothing.
        sections = ["core"]
        if ctx["page_1"]["strikes"] < len(ctx["strikes"]):
            sections.append("strikes")
        if _page_advancement(ctx):
            sections.append("advancement")
        if ctx["spellcasting"]:
            sections.append("spellcasting")
        sections.append("inventory")
        if ctx["ledger"]:
            sections.append("ledger")
        if ctx["organized_play"]:
            sections.append("pfs")
        if qr_pages.strip():
            sections.append("quick-reference")
        if ctx["skill_actions"]:
            sections.append("skill-actions")
        if ctx["spellcasting"]:
            sections.append("spells")
        sections.append("features")
        if ctx["item_rules"]:
            sections.append("item-rules")
        sections += ["tent-card", "notes", *(["story"] if story else []), "attribution"]

        actions_font_b64 = _get_actions_font(conn)
        pfs_css = ""
        if ctx["organized_play"]:
            from . import chronicle_sheet as _chronicle_sheet

            pfs_css = _chronicle_sheet.scoped_css("pfs")
        doc = (
            '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f'<title>{_esc(ctx["name"])} &mdash; '
            f'{_esc(character.get("ancestry") or "")} '
            f'{_esc(character.get("class") or "")} {ctx["level"]}</title>\n'
            f"<style>{_stylesheet(paper, actions_font_b64=actions_font_b64)}{pfs_css}</style>\n</head>\n<body>\n"
            f'{_toolbar(sections)}<div class="sheet">{pages}</div>\n'
            f"{_TOGGLE_SCRIPT}</body>\n</html>\n"
        )
        ctx["warnings"] = ctx["warnings"] + replacing(out, "a character sheet")
        out.write_text(doc, encoding="utf-8")

        return {
            "path": str(out.resolve()),
            "bytes": len(doc.encode("utf-8")),
            "paper": paper,
            "logo": {"embedded": bool(logo_html), "source": logo_path, "data_uri_bytes": logo_bytes},
            "sections": sections,
            "rendered": {
                "skills": len(ctx["skills"]),
                "skill_actions": len(ctx["skill_actions"]),
                "strikes": len(ctx["strikes"]),
                "strikes_continued": _left_out(ctx["strikes"], ctx["page_1"]["strikes"])[0],
                "class_features": len(ctx["class_features"]),
                "feats": len([f for f in character.get("feats") or [] if f and not build_tools._is_skill_row(f)]),
                "spells": sum(len(r["spells"]) for b in ctx["spellcasting"] for r in b["ranks"]),
                "spellcasting_entries": len(ctx["spellcasting"]),
            },
            "story_pages": {
                part: [heading for heading, _ in rows] for part, rows in player_text.items() if rows
            } or None,
            "subclass": ctx["subclass_label"],
            # 'none'       -- character follows no deity, block omitted
            # 'resolved'   -- matched the rules data, full mechanics rendered
            # 'unrecognized' -- a name is recorded but isn't in the database
            #                 (home-game pantheon); a fill-in block is rendered
            #                 and this is NOT reported as a data error
            "deity": {
                "recorded": ctx["deity"]["recorded"],
                "status": ctx["deity"]["status"],
                "matched": (ctx["deity"]["entry"] or {}).get("name"),
                "facts": dict(ctx["deity"]["facts"]),
                "symbol": ctx["deity"].get("symbol_source"),
            },
            "licensing": {
                "orc_sources": sorted(orc_books),
                "ogl_sources": sorted(ogl_books),
            },
            "unresolved": lib.unresolved,
            "aliased": lib.aliased,
            "warnings": ctx["warnings"] + _extra_page_warnings(extra_pages or []),
        }
    finally:
        conn.close()
