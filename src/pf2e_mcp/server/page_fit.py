"""How tall the first page of a character sheet comes out, without a browser.

Page 1 is one sheet of paper, and what is below its bottom edge is cut off. A
browser is what lays the page out, so this can only work the heights out again,
from the widths of the letters in the sheet's fonts and the measurements in
`sheet._stylesheet`: a change to the styles of page 1 or of the tent card has to
be made here too. The result is a few pixels off for text that a browser breaks
elsewhere, on the side of too tall.

All lengths are CSS pixels, 96 to the inch. A font size is given in points, as
in the stylesheet.
"""

from __future__ import annotations

import html
import math
import re
from collections.abc import Iterable, Sequence
from typing import Any, NamedTuple

#: The advance widths of the embedded fonts, in thousandths of the font size,
#: for the characters from U+0020 to U+007E: measured in a browser with
#: `CanvasRenderingContext2D.measureText`. The serif's widths at any other
#: weight lie between the two; the sheet's sans is bold throughout page 1.
_WIDTHS = {
    "serif-400": (
        260, 332, 408, 559, 559, 896, 742, 220, 346, 346, 500, 559, 250, 310, 250, 288, 559, 559, 559, 559, 559, 559,
        559, 559, 559, 559, 286, 286, 559, 559, 559, 474, 921, 705, 654, 614, 727, 623, 590, 714, 793, 367, 357, 700,
        623, 938, 763, 742, 604, 742, 656, 544, 613, 717, 675, 1047, 660, 625, 592, 360, 288, 360, 559, 459, 274, 563,
        614, 492, 614, 535, 369, 538, 635, 320, 300, 585, 310, 945, 645, 577, 614, 614, 471, 451, 352, 635, 579, 862,
        578, 565, 511, 428, 559, 428, 559,
    ),
    "serif-700": (
        260, 382, 509, 565, 565, 906, 801, 290, 401, 401, 502, 565, 294, 310, 294, 288, 565, 565, 565, 565, 565, 565,
        565, 565, 565, 565, 304, 304, 565, 565, 565, 550, 921, 753, 672, 669, 767, 653, 621, 770, 819, 401, 396, 734,
        654, 952, 788, 787, 638, 787, 712, 579, 653, 747, 698, 1067, 733, 693, 667, 415, 288, 415, 559, 459, 334, 600,
        649, 527, 649, 572, 407, 560, 667, 352, 345, 637, 352, 986, 667, 614, 645, 648, 523, 481, 405, 667, 606, 856,
        646, 579, 529, 442, 565, 442, 565,
    ),
    "sans-700": (
        260, 282, 479, 646, 572, 902, 750, 266, 339, 339, 542, 572, 285, 320, 281, 415, 572, 572, 572, 572, 572, 572,
        572, 572, 572, 572, 281, 285, 572, 572, 572, 477, 898, 692, 665, 642, 732, 560, 549, 724, 765, 389, 331, 664,
        559, 943, 813, 791, 621, 791, 656, 551, 577, 756, 650, 967, 670, 626, 579, 331, 415, 331, 572, 411, 365, 599,
        632, 516, 632, 597, 387, 632, 650, 299, 298, 620, 298, 975, 650, 625, 632, 632, 447, 502, 434, 650, 571, 856,
        578, 571, 493, 394, 551, 394, 572,
    ),
}
#: For every other character: that of a wide letter.
_OTHER = 700


class Font(NamedTuple):
    size: float
    weight: int = 400
    sans: bool = False
    spacing: float = 0.0  # letter-spacing, in ems
    leading: float = 1.42  # line-height; this is the page's own

    @property
    def line(self) -> float:
        return self.size * self.leading * 4 / 3

    def width(self, text: str) -> float:
        total = 0.0
        for char in text:
            at = ord(char) - 32
            if not 0 <= at < 95:
                total += _OTHER
            elif self.sans:
                total += _WIDTHS["sans-700"][at]
            else:
                light, bold = _WIDTHS["serif-400"][at], _WIDTHS["serif-700"][at]
                total += light + (bold - light) * (self.weight - 400) / 300
        return (total / 1000 + self.spacing * len(text)) * self.size * 4 / 3


#: Some text in one font. A line of several, such as a bold name and what
#: follows it, is a sequence of these.
Run = tuple[str, Font]


def _words(runs: Iterable[Run]) -> list[tuple[float, float]]:
    """The width of each piece of text that can't be broken, and of the space
    before it. A browser also breaks a line behind a hyphen between letters."""
    found: list[tuple[float, float]] = []
    space, joined = 0.0, False
    for text, font in runs:
        for token in re.findall(r"\s+|\S+", text):
            if token.isspace():
                space, joined = font.width(" "), False
                continue
            for piece in re.split(r"(?<=[^\W\d]-)(?=[^\W\d])", token):
                if joined:
                    before, gap = found[-1]
                    found[-1] = (before + font.width(piece), gap)
                else:
                    found.append((font.width(piece), space))
                space, joined = 0.0, False
            joined = True
    return found


def longest_word(runs: Iterable[Run]) -> float:
    return max((width for width, _ in _words(runs)), default=0.0)


def width(runs: Iterable[Run]) -> float:
    return sum(font.width(text) for text, font in runs)


def lines(runs: Iterable[Run], available: float) -> int:
    """How many lines some text takes, at least one."""
    count, used = 1, 0.0
    for word, space in _words(runs):
        if used and used + space + word > available + 0.1:
            count, used = count + 1, word
        else:
            used += (space if used else 0) + word
    return count


# ---------------------------------------------------------------- the pages


class Sheet(NamedTuple):
    """The room on page 1: the width between its margins, and the height at
    which it is cut off, counted from its top edge."""

    width: float
    height: float


#: How high page 1 can be on each paper, in inches: a little less than what
#: the margins of `@page` leave, or the browser would move all below the
#: nameplate to a second sheet. The stylesheet takes it from here.
PRINTED_HEIGHT = {"letter": 10.1, "a4": 10.75}
#: And on screen, where the page is as wide for either.
SCREEN_HEIGHT = {"letter": 10.2, "a4": 10.85}

#: `.page[data-sec="core"]` has 0.35in margins on either side, inside those of
#: the paper in print and of `.sheet` on screen.
_PRINTED = {
    "letter": Sheet((8.5 - 0.9 - 0.7) * 96, PRINTED_HEIGHT["letter"] * 96),
    "a4": Sheet((210 / 25.4 - 0.9 - 0.7) * 96, PRINTED_HEIGHT["a4"] * 96),
}


def _on_screen(paper: str) -> Sheet:
    return Sheet(8.5 * 96 - 16 - 0.7 * 96, SCREEN_HEIGHT[paper] * 96)


#: To allow for what a browser rounds. Of 230 made-up characters with one to
#: ten Strikes, long names, many Lores, shields and runes, laid out by Chrome on
#: both papers, none came out more than 0.1 longer than estimated, and most were
#: less than 5 shorter.
SLACK = 3.0

_GAP = 7.0  # below each block
_HEADING = 19.1  # `.block-hd`
_SMALL = Font(6.5, leading=1.38)  # `.note`

#: The blocks whose height doesn't depend on the character.
_ATTRIBUTES, _HIT_POINTS_AND_SAVES, _CONDITIONS = 54.8, 110.9, 141.4


def _note(runs: Sequence[Run], available: float) -> float:
    return 3 + _SMALL.line * lines(runs, available)


def tagged(markup: str, plain: Font, bold: Font) -> list[Run]:
    """The text of some HTML in which `<b>` is all that changes the font."""
    parts = re.split(r"<(/?)(?:b|strong)>", markup)
    runs = [(parts[0], plain)]
    for closing, text in zip(parts[1::2], parts[2::2], strict=True):
        runs.append((text, plain if closing else bold))
    return [(html.unescape(re.sub(r"<[^>]+>", "", text)), font) for text, font in runs]


def _header(ctx: dict[str, Any], width_: float) -> float:
    """From the top of the page to the two columns."""
    ch = ctx["character"]
    name = [(str(ctx["name"]), Font(23, 700, leading=0.98))]
    class_line = [(f"{ch.get('class') or ''} {ctx['level']}", Font(11, 640, leading=1.15))]
    label = [(str(ctx["subclass_label"]).upper(), Font(6.4, sans=True, spacing=0.09, leading=1.15))]
    # Two items of a flex row, which both give way when there is too little room.
    logo = bool(ctx["logo_html"])
    room = width_ - 24 - (min(ctx["logo_width"], 0.34 * width_) if logo else 30)
    wanted = width(name), max(width(class_line), width(label))
    if sum(wanted) <= room:
        name_width, label_width = wanted
    else:
        label_width = max(wanted[1] * room / sum(wanted), longest_word(class_line), longest_word(label))
        name_width = max(room - label_width, longest_word(name))
    plate = 7 + max(
        (34 if ctx["logo_width"] == math.inf else 30) if logo else 31,
        lines(name, name_width) * name[0][1].line,
        lines(class_line, label_width) * class_line[0][1].line + 2 + lines(label, label_width) * label[0][1].line,
    )

    value, small = Font(8.6, 620, leading=1.25), Font(7.4, 600, leading=1.25)
    size = ch.get("sizeName") or ctx["size"]
    fields = [
        ("Ancestry & Heritage", [ch.get("ancestry") or "-", ch.get("heritage")], value),
        ("Background", [ch.get("background") or "-"], value),
        ("Deity", [ch.get("deity") or "-"], value),
        ("Size / Speed", [f"{size} \u00b7 {ctx['speed']} ft.", ctx["other_speeds"]], value),
        ("Languages", [", ".join(ch.get("languages") or []) or "-"], small),
        ("Hero Points", ["-"], value),
        *([("PFS Faction", [ch["faction"]], value)] if ch.get("faction") else []),
    ]
    column = width_ / len(fields) - 8
    caption = Font(5.9, sans=True, spacing=0.085, leading=1.2)
    identity = max(
        10 + caption.line * lines([(title.upper(), caption)], column)
        + sum(font.line * lines([(str(text), font)], column) for text in texts if text)
        for title, texts, font in fields
    )
    return 0.3 * 96 + plate + identity + 8


def _defense(armor: str, shield: str | None, column: float) -> float:
    """The armor's and the shield's captions, as HTML, each over its box."""
    plain, bold = Font(7, leading=1.3), Font(7.5, 700, leading=1.3)

    def caption(markup: str) -> float:
        return 2 + bold.line * lines(tagged(markup, plain, bold), column)

    height = _HEADING + caption(armor) + 49.9
    return height if shield is None else height + 6 + caption(shield) + 49.9 + 6 + 26


def _perception_and_class_dc(ctx: dict[str, Any], column: float) -> float:
    half, row = (column - 6) / 2, 27.6
    left = row * (1 + (ctx["derived"]["initiative"] != ctx["derived"]["perception"]))
    if ctx["vision"]:
        left += _note([(f"Senses {ctx['vision']}", _SMALL)], half)
    # Beside the label are the pips, the rank and the DC.
    label = Font(8.2, 620)
    right = sum(max(row, 6.8 + label.line * lines([(dc["label"], label)], half - 88.4)) + 1 for dc in ctx["class_dcs"])
    return _HEADING + max(left + 1, right) + _GAP


def _skills(ctx: dict[str, Any], column: float) -> float:
    name, key = Font(7.6, 700), Font(5.4, sans=True, spacing=0.05)
    available = (column - 8) / 2 - 52

    def row(skill: dict[str, Any]) -> float:
        text = lines([(skill["name"], name), (f" {skill['key'].upper()}", key)], available) * name.line
        return max(18.9, text) + (2.6 if skill.get("assurance") is None else 0.8 + 15.1)

    rows = [row(skill) for skill in ctx["skills"]]
    middle = (len(rows) + 1) // 2
    height = _HEADING + max(sum(rows[:middle]), sum(rows[middle:]))
    if ctx["armor_note"]:
        foot = Font(6.4, leading=1.35)
        height += 4 + foot.line * lines(tagged(ctx["armor_note"], foot, foot), column)
    return height


class StrikeText(NamedTuple):
    """What a row of the Strikes table says: the lines under the weapon's
    name, each with whether it is the one with the runes, and the numbers."""

    name: str
    under: Sequence[tuple[str, bool]]
    attack: str
    damage: str
    kind: str


def _strikes(rows: Sequence[StrikeText] | None, notes: Sequence[str], column: float) -> float:
    """The Strikes block, with what is under its table as HTML. None for a
    block without the table, no rows for a table that says there are none."""
    name, figure, attack = Font(7.8, 640), Font(7.8), Font(9, 700)
    small, rune = Font(6.2, leading=1.35), Font(6.2, 600, leading=1.35)
    weapons = [
        [[(row.name, name)], *([(text.title() if etched else text, rune if etched else small)] for text, etched in row.under)]
        for row in rows or ()
    ]
    height = _HEADING
    if rows:
        height += 14.3
        # A browser gives each column its longest word, and shares out the
        # rest by how much more each would need for its longest line.
        cells = [
            [line for weapon in weapons for line in weapon],
            [[(row.attack, attack)] for row in rows] + [[("ATK", Font(5.7, sans=True, spacing=0.075))]],
            [[(row.damage, figure)] for row in rows] + [[("DAMAGE", Font(5.7, sans=True, spacing=0.075))]],
        ]
        least = [max(map(longest_word, cell)) + 3 for cell in cells]
        most = [max(map(width, cell)) + 3 for cell in cells]
        if sum(most) <= column:
            widths = [wanted * column / sum(most) for wanted in most]
        else:
            share = max(column - sum(least), 0) / max(sum(most) - sum(least), 1)
            widths = [low + (high - low) * share for low, high in zip(least, most, strict=True)]
        for row, weapon in zip(rows, weapons, strict=True):
            height += 7 + max(
                sum(line[0][1].line * lines(line, widths[0] - 3) for line in weapon),
                figure.line * lines([(row.damage, figure)], widths[2] - 3) + (small.line if row.kind else 0),
            )
    elif rows is not None:
        height += 14.3 + 7 + small.line
    bold = _SMALL._replace(weight=700)
    return height + sum(_note(tagged(markup, _SMALL, bold), column) for markup in notes)


def room_left(
    ctx: dict[str, Any], paper: str, armor: str, shield: str | None, rows: Sequence[StrikeText] | None,
    notes: Sequence[str],
) -> float:
    """How much of page 1 is free below its left column, or a negative number
    for what would be cut off. `armor`, `shield` and `notes` are the HTML of
    the captions and of the lines under the Strikes. In print, that is: on
    screen the column is wider, and so never longer."""
    page = _PRINTED[paper]
    column = (page.width - 14) / 2
    return page.height - SLACK - (
        _header(ctx, page.width) + _ATTRIBUTES + _GAP + _defense(armor, shield, column) + _GAP
        + _HIT_POINTS_AND_SAVES + _perception_and_class_dc(ctx, column) + _skills(ctx, column) + _GAP
        + _strikes(rows, notes, column)
    )


def _variant_rules(names: str, stamina: bool, column: float) -> float:
    bold = _SMALL._replace(weight=700)
    return _HEADING + _note([(names, bold)], column) + (42 if stamina else 0) + _GAP


def portrait_room(ctx: dict[str, Any], paper: str, variants_in_use: str) -> float | None:
    """The most height the portrait can have for the conditions below it to
    stay on page 1, in print and on screen, or None if it fits as it is."""
    room = []
    for page in (_PRINTED[paper], _on_screen(paper)):
        column = (page.width - 14) / 2
        others = _header(ctx, page.width) + _CONDITIONS + _GAP
        if variants_in_use:
            others += _variant_rules(variants_in_use, bool(ctx["derived"].get("stamina")), column)
        left = page.height - SLACK - others
        # `.portrait`: as wide as the column, 9 to 16, and no higher than 6.8in.
        if min(column * 16 / 9, 6.8 * 96) + _GAP > left:
            room.append(left - _GAP)
    return min(room, default=None)


def tent_card(ctx: dict[str, Any], paper: str, class_dcs: Sequence[str], activity: str) -> float:
    """By how much the text on one half of the tent card is higher than the
    half, or a negative number."""
    # The panel, less the portrait and the gap beside it.
    column = (_PRINTED[paper].width + 0.7 * 96) - 0.6 * 96 - 2.3 * 96 - 12
    name, label = Font(26, 700, leading=1), Font(7.6, sans=True, spacing=0.08, leading=1.15)
    class_line = Font(13, 640, leading=1.15)
    height = (
        6 + name.line * lines([(str(ctx["name"]), name)], column)
        + 3 + class_line.line * lines([(f"{ctx['character'].get('class') or ''} {ctx['level']}", class_line)], column)
        + 2 + label.line * lines([(str(ctx["subclass_label"]).upper(), label)], column)
    )
    # AC, Perception and Speed; the saves; Recall Knowledge.
    height += 59 + 65.3 * 2
    tile = Font(7.2, sans=True, spacing=0.08, leading=1.15)
    across = int((column + 8) // (96 + 8))
    height += 18.3
    for at in range(0, len(class_dcs), across):
        row = class_dcs[at:at + across]
        each = (column - 8 * (len(row) - 1)) / len(row) - 6
        height += 36 + tile.line * max(lines([(text.upper(), tile)], each) for text in row) + (8 if at else 0)
    said = Font(12, 650, leading=1.15)
    beside = width([("EXPLORATION ACTIVITY", Font(8, sans=True, spacing=0.08))]) + 22
    height += 13 + said.line * lines([(activity, said)], column - beside - 22)
    return height + 5 * 6 - (10 - 0.4) * 96 / 2
