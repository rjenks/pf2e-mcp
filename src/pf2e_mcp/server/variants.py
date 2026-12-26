"""Which variant rules a character uses, and which ones this server applies.

A variant is only ever on because someone said so, in one of two places: a
tool's `variant_rules` argument, or a native document's `build.variantRules`,
which replay carries into the Pathbuilder-shaped dict as `variantRules`.
The argument wins: a caller that passes one says which variants are on, and one
that doesn't gets what the document says. `activate` puts the outcome in that
dict, so everything computed from it -- the calculator, spellcasting and the
sheet -- sees the same variants.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

FREE_ARCHETYPE = "free-archetype"
ANCESTRY_PARAGON = "ancestry-paragon"
GRADUAL_BOOSTS = "gradual-ability-boosts"
PROFICIENCY_WITHOUT_LEVEL = "proficiency-without-level"
STAMINA = "stamina"

#: Variants that change which choices a build gets.
BUILD_VARIANTS = (FREE_ARCHETYPE, ANCESTRY_PARAGON, GRADUAL_BOOSTS)
#: Variants that change the calculated statistics.
STATISTIC_VARIANTS = (PROFICIENCY_WITHOUT_LEVEL, STAMINA)
#: Variants with no mechanical support: named, never applied.
UNSUPPORTED = ("automatic-bonus-progression", "dual-class", "level-0-characters", "mythic-characters")

# The rules database's slug follows the variant's printed name; the character
# schema's enum says "ability".
_ALIASES = {"gradual-attribute-boosts": GRADUAL_BOOSTS}
_NAMES = {GRADUAL_BOOSTS: "Gradual Attribute Boosts", PROFICIENCY_WITHOUT_LEVEL: "Proficiency without Level"}


def normalize(value: str) -> str:
    """Fold a variant-rule spelling to the kebab-case form used here.

    Two legitimate sources name variants with two different conventions: the
    native character schema's `build.variantRules` (camelCase --
    `'freeArchetype'`) and the rules database's own slugs, what
    `rules_list_variant_rules` returns (kebab-case -- `'free-archetype'`).
    Comparing the raw string against only one of those silently no-ops for
    callers using the other, so every membership check normalizes first.
    """
    kebab = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", str(value).strip())
    kebab = re.sub(r"[\s_]+", "-", kebab).lower()
    return _ALIASES.get(kebab, kebab)


def rule_set(variant_rules: Iterable[str] | None) -> frozenset[str]:
    return frozenset(normalize(v) for v in variant_rules or [])


def label(rule: str) -> str:
    """The printed name of a normalized variant."""
    return _NAMES.get(rule) or rule.replace("-", " ").title()


def activate(character: dict[str, Any], variant_rules: Iterable[str] | None) -> dict[str, Any]:
    """`character` with the caller's variants, if any were passed, in place of
    the ones it records. An empty list turns them all off."""
    if variant_rules is None:
        return character
    return {**character, "variantRules": list(variant_rules)}


def active(character: dict[str, Any]) -> frozenset[str]:
    """The normalized variants a Pathbuilder-shaped character is using."""
    return rule_set(character.get("variantRules"))


def split_class_hp(class_hp: int) -> tuple[int, int]:
    """(Hit Points, Stamina Points) a level gives from the class under the
    Stamina variant, before Constitution, which goes to Stamina.

    The variant's own table (Gamemastery Guide pg. 200) halves each class
    value, 6/8/10/12 to 3/4/5/6. It lists the classes of its day; a later class
    has one of the same four values, so its row is known by that."""
    hit_points = class_hp // 2
    return hit_points, class_hp - hit_points
