"""Changing the text of a character file without touching the rest of it.

ruamel keeps the comments of a file it loads, but on the value *before* each
one. Take a list item out and the comment above the next goes with it, while
its own stays behind; add one at the end and it comes after the comment that
heads what follows. So the text is edited instead: where the parsed file says
each value is, the lines of what changed are replaced, and every other line
stays as it was written.

Nothing here is trusted to have worked: `updated` reads the result back, and
what doesn't come out as the document it was given is not used.
"""

from __future__ import annotations

import difflib
import json
import re
from typing import Any

from ruamel.yaml.error import YAMLError
from ruamel.yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode
from ruamel.yaml.scalarstring import LiteralScalarString

from . import character as ch

#: One replacement in the text: from, to, and what goes there.
Edit = tuple[int, int, str]

#: What says that two entries of a list are the same one, changed: the first of
#: these that both have.
_IDENTITY = ("level", "slot", "item", "adventure", "name", "heading", "title", "label", "pick")

_CONTROL = re.compile(r"[^\n\t\x20-\x7e\xa0-\ud7ff\ue000-\ufefe\uff00-\ufffd\U00010000-\U0010ffff]")


class _Whole(Exception):
    """This value can't be changed in parts, so it has to be replaced."""


def _readable(value: Any) -> Any:
    """`value` with its paragraphs as YAML block text, one line to a line.
    ruamel would write a string of several lines in quotes, with every line
    break as an escape."""
    if isinstance(value, dict):
        return {key: _readable(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_readable(child) for child in value]
    if isinstance(value, str) and "\n" in value and not value[0].isspace() and not value.endswith("\n\n"):
        if not _CONTROL.search(value):
            return LiteralScalarString(value)
    return value


def _lines(value: Any, column: int) -> str:
    """`value`, a mapping or a list, as text to go at `column`, without the
    indentation of its first line."""
    lines = ch.dumps(_readable(value)).rstrip("\n").split("\n")
    own = len(lines[0]) - len(lines[0].lstrip())
    return "\n".join(
        line[own:] if i == 0 else " " * column + line[own:] if line.strip() else "" for i, line in enumerate(lines)
    )


class _Text:
    def __init__(self, text: str) -> None:
        self.text = text
        self.edits: list[Edit] = []

    def line_start(self, at: int) -> int:
        return self.text.rfind("\n", 0, at) + 1

    def line_end(self, at: int) -> int:
        end = self.text.find("\n", at)
        return len(self.text) if end < 0 else end

    def alone(self, at: int) -> bool:
        """Whether nothing but indentation is before `at` on its line."""
        return not self.text[self.line_start(at) : at].strip()

    def end(self, node: Node, column: int) -> int:
        """Where `node` ends, without the comments and blank lines after it.
        `column` is where the key or dash it belongs to stands."""
        if isinstance(node, ScalarNode):
            if node.style not in ("|", ">"):
                return node.end_mark.index
            end = self.line_end(node.start_mark.index)
            at = end + 1
            while at < len(self.text):
                line = self.text[at : self.line_end(at)]
                if line.strip():
                    if len(line) - len(line.lstrip(" ")) <= column:
                        break
                    end = at + len(line)
                at += len(line) + 1
            return end
        if node.flow_style or not node.value:
            return node.end_mark.index
        last = node.value[-1]
        if isinstance(node, MappingNode):
            return self.pair_end(*last)
        return self.item_end(self.dash(node, last), last)

    def pair_end(self, key: Node, value: Node) -> int:
        if value.start_mark.index < key.end_mark.index:
            raise _Whole  # An alias: its value is written elsewhere.
        if value.start_mark.index == value.end_mark.index:
            return self.text.index(":", key.end_mark.index) + 1
        return self.end(value, key.start_mark.column)

    def item_end(self, dash: int, value: Node) -> int:
        if value.start_mark.index < dash:
            raise _Whole
        if value.start_mark.index == value.end_mark.index:
            return dash + 1
        return self.end(value, dash - self.line_start(dash))

    def dash(self, node: SequenceNode, value: Node) -> int:
        """Where the dash of the item `value` is."""
        column = node.start_mark.column
        at = self.line_start(min(value.start_mark.index, len(self.text)))
        while at >= self.line_start(node.start_mark.index):
            if self.text[at + column : at + column + 1] == "-" and (
                not self.text[at : at + column].strip() or at + column == node.start_mark.index
            ):
                return at + column
            if at == 0:
                break
            at = self.line_start(at - 1)
        raise _Whole

    # ------------------------------------------------------------- changes

    def replace(self, start: int, end: int, text: str) -> None:
        self.edits.append((start, end, text))

    def above(self, at: int) -> int:
        """Where the line of `at` starts, or the first of the comment lines
        right above it, which are about it."""
        start = self.line_start(at)
        while start:
            previous = self.line_start(start - 1)
            if not self.text[previous:start].lstrip().startswith("#"):
                break
            start = previous
        return start

    def remove(self, start: int, end: int) -> None:
        """Take out the lines from `start` to `end`, and what is said above them."""
        if not self.alone(start):
            raise _Whole
        # What is at the top of the file is about the file.
        first = self.above(start) or self.line_start(start)
        if first:
            self.replace(first - 1, self.line_end(end), "")
        else:
            self.replace(0, min(self.line_end(end) + 1, len(self.text)), "")

    def value(self, old: Any, new: Any, node: Node, whole: tuple[int, int, Any]) -> None:
        """Make `node`, which holds `old`, hold `new`. `whole` is where the key
        or dash it belongs to starts, where the value ends, and what to write
        there if the value has to be replaced: a mapping or list of one."""
        if _same(old, new):
            return
        before = len(self.edits)
        try:
            if isinstance(new, (dict, list)) and new and type(old) is type(new) and node.value and not node.flow_style:
                (self.mapping if isinstance(new, dict) else self.sequence)(old, new, node)
                return
        except _Whole:
            del self.edits[before:]
        start, end, written = whole
        column = start - self.line_start(start)
        short = _lines({"x": new}, 0).removeprefix("x:").strip()
        if (
            isinstance(node, ScalarNode)
            and node.style not in ("|", ">")
            and node.start_mark.index < node.end_mark.index
            and not isinstance(new, (dict, list))
            and short
            and "\n" not in short
        ):
            # A comment behind it stays.
            self.replace(node.start_mark.index, node.end_mark.index, short)
        else:
            self.replace(start, self.line_end(end), _lines(written, column))

    def mapping(self, old: dict[str, Any], new: dict[str, Any], node: MappingNode) -> None:
        pairs = {str(key.value): (key, value) for key, value in node.value}
        if len(pairs) != len(node.value) or pairs.keys() != old.keys():
            raise _Whole
        kept = [name for name in pairs if name in new]
        if not kept:
            raise _Whole
        for name, (key, value) in pairs.items():
            start, end = key.start_mark.index, self.pair_end(key, value)
            if name in new:
                self.value(old[name], new[name], value, (start, end, {name: new[name]}))
            else:
                self.remove(start, end)
        after = kept[0]
        for name in new:
            if name in pairs:
                after = name
                continue
            end = self.line_end(self.pair_end(*pairs[after]))
            column = node.start_mark.column
            self.replace(end, end, "\n" + " " * column + _lines({name: new[name]}, column))

    def sequence(self, old: list[Any], new: list[Any], node: SequenceNode) -> None:
        dashes = [self.dash(node, value) for value in node.value]
        if len(dashes) != len(old):
            raise _Whole
        ends = [self.item_end(dash, value) for dash, value in zip(dashes, node.value)]
        pairs = _pair(old, new)
        if not pairs or not all(map(self.alone, dashes)):
            raise _Whole
        for i, value in enumerate(node.value):
            if i in pairs:
                self.value(old[i], new[pairs[i]], value, (dashes[i], ends[i], [new[pairs[i]]]))
            else:
                self.remove(dashes[i], ends[i])
        old_at = {j: i for i, j in pairs.items()}
        # Ahead of all that stay: under the line that opens the list.
        at = self.above(dashes[0]) - 1
        column = node.start_mark.column
        for j, item in enumerate(new):
            if j in old_at:
                at = self.line_end(ends[old_at[j]])
            elif at < 0:
                raise _Whole
            else:
                self.replace(at, at, "\n" + " " * column + _lines([item], column))

    def result(self) -> str:
        out, at = [], 0
        # Additions in one place stay in the order they were made: the end of a
        # list comes before what follows the list.
        for start, end, text in sorted(self.edits, key=lambda edit: edit[:2]):
            if start < at:
                raise _Whole
            out += [self.text[at:start], text]
            at = end
        return "".join(out) + self.text[at:]


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def _same(old: Any, new: Any) -> bool:
    """Equal, and of the same type: Python has True == 1 == 1.0."""
    return _canonical(old) == _canonical(new)


def _alike(old: Any, new: Any) -> bool:
    if not (isinstance(old, dict) and isinstance(new, dict)):
        return False
    key = next((key for key in _IDENTITY if key in old and key in new), None)
    return key is not None and _same(old[key], new[key])


def _pair(old: list[Any], new: list[Any]) -> dict[int, int]:
    """Which item of `new` each item of `old` has become, by position. An item
    that is in neither place in the order is taken as removed and added."""
    pairs: dict[int, int] = {}
    matcher = difflib.SequenceMatcher(None, [*map(_canonical, old)], [*map(_canonical, new)], autojunk=False)
    for kind, i, i_end, j, j_end in matcher.get_opcodes():
        if kind == "equal":
            pairs.update(zip(range(i, i_end), range(j, j_end)))
        elif kind == "replace":
            for at in range(j, j_end):
                found = next((n for n in range(i, i_end) if _alike(old[n], new[at])), None)
                if found is not None:
                    pairs[found] = at
                    i = found + 1
    return pairs


def _reads_as(text: str, document: Any) -> bool:
    try:
        return _same(ch.to_plain(ch.loads(text)), document)
    except (YAMLError, ValueError):
        return False


def _edited(text: str, document: dict[str, Any]) -> str | None:
    try:
        old, root = ch.to_plain(ch.loads(text)), ch._yaml().compose(text)
        if not isinstance(root, MappingNode) or root.flow_style:
            return None
        change = _Text(text)
        if not _same(old, document):
            change.mapping(old, document, root)
        return change.result()
    except _Whole:
        return None


def updated(text: str | None, document: Any) -> tuple[str, bool]:
    """The text of a file that holds `document`: `text` with only what differs
    changed, or all of it written anew when there is none to go by. Also whether
    the comments in `text` were kept, which a few ways to write YAML prevent: an
    alias, or everything in braces as JSON has it."""
    document = ch.to_plain(document)
    if text is not None:
        edited = _edited(text, document)
        if edited is not None and _reads_as(edited, document):
            return edited, True
    for form in (_readable(document), document):
        written = ch.dumps(form)
        if _reads_as(written, document):
            return written, text is None or not re.search(r"^\s*#|\s#", text, re.MULTILINE)
    raise ValueError("The document holds a value that YAML can't give back as it is, such as NaN")
