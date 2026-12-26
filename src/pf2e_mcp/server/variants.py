"""Which variant rules a character uses, and which ones this server applies.

A variant is only on because someone said so, in one of two places: a tool's
`variant_rules` argument, or a native document's `build.variantRules`, which
replay carries into the Pathbuilder-shaped dict as `variantRules`. The argument
wins: a caller that passes one says which variants are on, and one that doesn't
gets what the document says. A Pathbuilder export has no field for it, but one
variant shows in it: only Gradual Attribute Boosts puts boosts at levels other
than the usual ones. `activate` puts the outcome in that dict, so everything
computed from it -- the calculator, spellcasting and the sheet -- sees the same
variants.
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

#: The levels that give free attribute boosts, four at each.
BOOST_LEVELS = (1, 5, 10, 15, 20)
#: Under Gradual Attribute Boosts (Gamemastery Guide pg. 182, AoN
#: Rules.aspx?ID=1300) each level after 1st in here gives one boost, and "a
#: character can't boost the same attribute score more than once per set".
GRADUAL_BOOST_SETS = ((2, 3, 4, 5), (7, 8, 9, 10), (12, 13, 14, 15), (17, 18, 19, 20))
GRADUAL_BOOST_LEVELS = (1, *(level for group in GRADUAL_BOOST_SETS for level in group))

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
        # Replay's `_derivation` marks a native document, which has a field to
        # name the variant in.
        if "_derivation" in character or character.get("variantRules") is not None:
            return character
        if not shows_gradual_boosts(_free_boost_levels(character)):
            return character
        variant_rules = [GRADUAL_BOOSTS]
    return {**character, "variantRules": list(variant_rules)}


def boost_levels(rules: Iterable[str]) -> tuple[int, ...]:
    """The levels that give free attribute boosts under these normalized variants."""
    return GRADUAL_BOOST_LEVELS if GRADUAL_BOOSTS in rules else BOOST_LEVELS


def shows_gradual_boosts(levels: Iterable[int]) -> bool:
    """Whether free boosts at these levels mean Gradual Attribute Boosts is in use."""
    return not set(levels) <= set(BOOST_LEVELS)


def _free_boost_levels(character: dict[str, Any]) -> set[int]:
    """The levels at which `abilities.breakdown` has free boosts, in either of
    the spellings exports use: `mapLevelledBoosts`, or `lvl1` to `lvl20`."""
    breakdown = (character.get("abilities") or {}).get("breakdown")
    if not isinstance(breakdown, dict):
        return set()
    by_level = {
        **{key.removeprefix("lvl"): value for key, value in breakdown.items() if key.startswith("lvl")},
        **(breakdown.get("mapLevelledBoosts") or {}),
    }
    return {int(level) for level, boosts in by_level.items() if boosts and str(level).isdigit()}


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
