"""Find the structure of a markdown text: what is code, what is a section.

Code blocks: https://spec.commonmark.org/current/#fenced-code-blocks
"""

import re
from collections.abc import Iterable, Iterator

NEWLINE = "\n"
# A fence line at any indentation, since code blocks sit in list items too.
# The text after an opening backtick fence holds no backtick.
FENCE = r"(?P<fence>`{3,}(?=[^`]*$)|~{3,})"
FENCE_RE = re.compile(rf"\s*{FENCE}(?P<info>.*)")
# A list item may begin with a code block, as in "1. ```sh"; reports also
# begin one after a bullet's label, as in "* Fix: ```sh".
MARKED_FENCE_RE = re.compile(
    rf"\s*(?:(?:[0-9]+[.)]|[*+-])\s+)+(?:[^`:]+:\**\s+)?{FENCE}.*"
)


def mark_code(lines: Iterable[str]) -> Iterator[tuple[str, bool]]:
    """Each line of LINES, and whether it belongs to a fenced code block.
    A line that opens a block after a list marker counts as text: it is
    where the list item starts."""
    opening = None
    for line in lines:
        match = FENCE_RE.fullmatch(line)
        if opening is None:
            if opens := match or MARKED_FENCE_RE.fullmatch(line):
                opening = opens["fence"]
            yield line, match is not None
            continue
        yield line, True
        if match and match["fence"].startswith(opening) and not match["info"].strip():
            opening = None


def sections(text: str, prefix: str) -> list[tuple[str, str]]:
    """(heading, body) of each section of TEXT whose heading line starts
    with PREFIX, e.g. `## `. Text before the first one is left out."""
    found: list[tuple[str, list[str]]] = []
    for line, is_code in mark_code(text.split(NEWLINE)):
        if not is_code and line.startswith(prefix):
            found.append((line.removeprefix(prefix).strip(), []))
        elif found:
            found[-1][1].append(line)
    return [(heading, NEWLINE.join(body).strip()) for heading, body in found]
