"""Find the structure of a markdown text: what is code, what is a section.

Code blocks: https://spec.commonmark.org/current/#fenced-code-blocks
"""

import re
from collections.abc import Iterable, Iterator

NEWLINE = "\n"
# A fence line at any indentation, since code blocks sit in list items too.
# The text after an opening backtick fence holds no backtick.
FENCE_RE = re.compile(r"\s*(?P<fence>`{3,}(?=[^`]*$)|~{3,})(?P<info>.*)")


def mark_code(lines: Iterable[str]) -> Iterator[tuple[str, bool]]:
    """Each line of LINES, and whether it belongs to a fenced code block."""
    opening = None
    for line in lines:
        match = FENCE_RE.fullmatch(line)
        if opening is None:
            if match:
                opening = match["fence"]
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
