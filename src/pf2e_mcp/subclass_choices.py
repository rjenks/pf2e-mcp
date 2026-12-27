"""How the rules data names the options of a class's subclass-style choices,
used both to parse prerequisites and to read a character's record.

Every option carries a choice-group tag, '<class>-<category>': 'rogue-racket',
'magus-hybrid-study', 'sorcerer-bloodline'. An option's own name may or may not
include the category ('Thief', 'Storm Order', 'Bloodline: Fey', 'Way of the
Sniper'), and whoever refers to it may add or drop it ('thief racket', 'Fey').
"""

from __future__ import annotations

import re
from typing import Collection

#: The choice group of a class archetype that isn't an option of one of its
#: class's choices. One that is has the tag of that choice as well.
CLASS_ARCHETYPE = "class-archetype"


def choice_group(tags: Collection[str], key: str | None = None, asked: Collection[str] = ()) -> str | None:
    """The one of an option's tags to file it under: `key`, what it is recorded
    under, if that is one of them. Otherwise one of the choices the character
    makes (`asked`): an ikon is also tagged as a body, weapon or worn ikon.
    Failing that, one that `key` spells without its class ('doctrine')."""
    if key in tags:
        return key
    words = (key or "").replace("-", " ")
    return min(
        tags,
        key=lambda tag: (tag not in asked, words not in category_phrases(tag)[:1], tag == CLASS_ARCHETYPE, tag),
        default=None,
    )


def category_phrases(tag: str) -> tuple[str, ...]:
    """The words for a choice group, longest first: 'magus-hybrid-study' ->
    ('hybrid study', 'study'). Without apostrophes, as tags are written."""
    words = tag.split("-")[1:]
    return tuple(dict.fromkeys((" ".join(words), words[-1]))) if words else ()


def option_key(text: str, tag: str) -> str:
    """`text` reduced to what identifies an option within its choice group:
    'Storm Order' and 'storm' alike, or 'Bloodline: Fey' and 'fey bloodline'."""
    key = " ".join(re.sub(r"['’]", "", text).lower().split()).rstrip(".")
    for phrase in category_phrases(tag):
        key = re.sub(rf"^{re.escape(phrase)}(?:: | of the | of )(?=.)", "", key)
        key = key.removesuffix(f" {phrase}")
    return key
