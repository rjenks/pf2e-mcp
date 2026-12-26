"""How the rules data names the options of a class's subclass-style choices,
used both to parse prerequisites and to read a character's record.

Every option carries a choice-group tag, '<class>-<category>': 'rogue-racket',
'magus-hybrid-study', 'sorcerer-bloodline'. An option's own name may or may not
include the category ('Thief', 'Storm Order', 'Bloodline: Fey', 'Way of the
Sniper'), and whoever refers to it may add or drop it ('thief racket', 'Fey').
"""

from __future__ import annotations

import re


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
