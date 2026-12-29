"""Read a report back into data: verdict, findings, questions.

The format is defined in prompts/system.md, section Report format. A model
writes the report, so the parser takes small departures from the format,
and lists in `problems` whatever it could not read.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from textwrap import dedent

from eigenaugen.src.markdown import NEWLINE, mark_code, sections

SECTION_PREFIX = "## "
FINDING_PREFIX = "### "


class Section(StrEnum):
    VERDICT = "Verdict"
    SUMMARY = "Summary"
    FINDINGS = "Findings"
    QUESTIONS = "Questions"


class Verdict(StrEnum):
    REQUEST_CHANGES = "REQUEST CHANGES"
    COMMENT = "COMMENT"
    APPROVE = "APPROVE"


class Severity(StrEnum):
    BLOCKER = "blocker"
    MAJOR = "major"
    MINOR = "minor"
    NIT = "nit"


class Label(StrEnum):
    """Bullets of a finding, e.g. `* Severity: blocker`."""

    SEVERITY = "Severity"
    AXIS = "Axis"
    LOCATION = "Location"
    PROBLEM = "Problem"
    FAILURE_SCENARIO = "Failure scenario"
    REPRODUCTION = "Reproduction"
    FIX = "Fix"
    REFERENCE = "Reference"


OPTIONAL_LABELS = (Label.REPRODUCTION, Label.REFERENCE)

VERDICT_RE = re.compile(
    rf"\*\*(?P<verdict>{'|'.join(Verdict)})\*\*(?:\s*-+)?\s*(?P<reason>.*)"
)
SUMMARY_ROW_RE = re.compile(r"\|\s*[0-9]+\s*\|.*")
FINDING_HEADING_RE = re.compile(r"(?P<number>[0-9]+)\.\s+(?P<title>.+)")
LABEL_CHOICE = "|".join(Label)
LABEL_JOINER = " and "
# One bullet may answer two labels: `* Location and problem: ...`.
FIELD_RE = re.compile(
    rf"[*-]\s+(?:\*\*)?(?P<labels>(?:{LABEL_CHOICE})"
    rf"(?:{LABEL_JOINER}(?:{LABEL_CHOICE}))*)(?:\*\*)?:(?:\*\*)?\s*(?P<value>.*)",
    re.IGNORECASE,
)
LABELS_BY_NAME = {label.lower(): label for label in Label}
LIST_ITEM_RE = re.compile(r"(?:[0-9]+\.|[*-])\s+(?P<text>.*)")

# Marks line numbers of the diff's old side, in or after the code span.
BASE_MARK = "(base)"
BASE_MARK_RE = rf"(?P<base>\s*{re.escape(BASE_MARK)})?"
CODE_SPAN_RE = re.compile(rf"`(?P<code>[^`]+)`{BASE_MARK_RE}")
LINE_RANGE = r"[0-9]+(?:-[0-9]+)?"
# `path:12`, `path:12-20`, `path:3, 7-9`, or `:12` for the path before it.
LOCATION_RE = re.compile(
    rf"(?P<path>[^:]*):(?P<lines>{LINE_RANGE}(?:,\s*{LINE_RANGE})*){BASE_MARK_RE}"
)
PATH_SEPARATOR = "/"
# A file without a line: holds a slash or ends in an extension. Without a
# slash it may be a symbol instead, e.g. `Coverage.save`.
PATH_RE = re.compile(rf"[^\s:]*{PATH_SEPARATOR}[^\s:]*|[^\s:]*\.[A-Za-z][A-Za-z0-9]*")


@dataclass(frozen=True)
class Finding:
    number: int
    title: str
    # A Severity, or what the report says instead.
    severity: str | None
    axis: str | None
    # `path:line` or `path:start-end`; old-side lines end in BASE_MARK.
    locations: tuple[str, ...]
    problem: str | None
    failure_scenario: str | None
    # Empty when nothing runs, e.g. for a documentation finding.
    reproduction_steps: tuple[str, ...]
    suggested_fix: str | None
    reference: str | None


@dataclass(frozen=True)
class ParsedReport:
    verdict: Verdict | None
    verdict_reason: str | None
    # What the change does, in the reviewer's words.
    change_summary: str | None
    findings: tuple[Finding, ...]
    questions: tuple[str, ...]
    # Where the report departs from its format; empty when all was read.
    problems: tuple[str, ...]


def _join(first: str, rest: list[str]) -> str:
    """A list item's text: its FIRST line, and REST without the item's
    indentation."""
    return NEWLINE.join([first, dedent(NEWLINE.join(rest))]).strip()


def _merge[Key](pairs: Iterable[tuple[Key, str]]) -> dict[Key, str]:
    """PAIRS as a dict. A repeated key keeps all its texts, one below the
    other."""
    merged: dict[Key, str] = {}
    for key, text in pairs:
        merged[key] = NEWLINE.join([merged[key], text]) if key in merged else text
    return merged


def _items(text: str) -> tuple[str, ...]:
    """The items of a markdown list; other text ahead of them comes first."""
    items: list[tuple[str, list[str]]] = [("", [])]
    for line, is_code in mark_code(text.split(NEWLINE)):
        match = None if is_code else LIST_ITEM_RE.fullmatch(line)
        if match:
            items.append((match["text"], []))
        else:
            items[-1][1].append(line)
    joined = (_join(first, rest) for first, rest in items)
    return tuple(item for item in joined if item)


def _fields(body: str) -> dict[Label, str]:
    """Label -> text of a finding's bullets. A line that opens no known
    bullet belongs to the one above it."""
    bullets: list[tuple[list[Label], str, list[str]]] = []
    for line, is_code in mark_code(body.split(NEWLINE)):
        match = None if is_code else FIELD_RE.fullmatch(line)
        if match:
            names = match["labels"].lower().split(LABEL_JOINER)
            labels = [LABELS_BY_NAME[name] for name in names]
            bullets.append((labels, match["value"], []))
        elif bullets:
            bullets[-1][2].append(line)
    return _merge(
        (label, text)
        for labels, value, rest in bullets
        if (text := _join(value, rest))
        for label in labels
    )


def _locations(text: str) -> tuple[str, ...]:
    """The files and lines TEXT names in code spans, in full: in
    "`a.py:1`, `:7`" the second is `a.py:7`. A name with neither line nor
    slash may be a symbol: it counts only when TEXT names nothing better.
    TEXT itself if it names no file at all."""
    found: list[str] = []
    bare_names: list[str] = []
    path = ""
    for span in CODE_SPAN_RE.finditer(text):
        code = span["code"].strip()
        if match := LOCATION_RE.fullmatch(code):
            path = match["path"] or path
            mark = f" {BASE_MARK}" if match["base"] or span["base"] else ""
            found.append(f"{path}:{match['lines']}{mark}")
        elif PATH_RE.fullmatch(code):
            is_path = PATH_SEPARATOR in code
            (found if is_path else bare_names).append(code)
            path = code if is_path else path or code
    named = found or bare_names or ([text] if text else [])
    return tuple(dict.fromkeys(named))


def _finding(number: int, title: str, body: str, problems: list[str]) -> Finding:
    fields = _fields(body)
    for label in Label:
        if label not in fields and label not in OPTIONAL_LABELS:
            problems.append(f"finding {number} has no {label}")
    severity = fields.get(Label.SEVERITY)
    if severity is not None:
        severity = severity.lower()
        if severity not in list(Severity):
            problems.append(f"finding {number} has unknown severity {severity!r}")
    return Finding(
        number=number,
        title=title,
        severity=severity,
        axis=fields.get(Label.AXIS),
        locations=_locations(fields.get(Label.LOCATION, "")),
        problem=fields.get(Label.PROBLEM),
        failure_scenario=fields.get(Label.FAILURE_SCENARIO),
        reproduction_steps=_items(fields.get(Label.REPRODUCTION, "")),
        suggested_fix=fields.get(Label.FIX),
        reference=fields.get(Label.REFERENCE),
    )


def _findings(text: str, problems: list[str]) -> tuple[Finding, ...]:
    found = []
    for heading, body in sections(text, FINDING_PREFIX):
        match = FINDING_HEADING_RE.fullmatch(heading)
        if match:
            number = int(match["number"])
            found.append(_finding(number, match["title"], body, problems))
        else:
            problems.append(f"finding without a number: {heading!r}")
    return tuple(found)


def parse(report: str) -> ParsedReport:
    """REPORT, without its footer, as data. Never fails: what cannot be
    read is None or missing, and named in `problems`."""
    problems: list[str] = []
    parts = _merge(sections(report, SECTION_PREFIX))
    first, _, rest = parts.get(Section.VERDICT, "").partition(NEWLINE)
    verdict = VERDICT_RE.fullmatch(first.strip())
    if verdict is None:
        problems.append("no verdict")
    findings = _findings(parts.get(Section.FINDINGS, ""), problems)
    summary = parts.get(Section.SUMMARY, "").split(NEWLINE)
    listed = sum(1 for row in summary if SUMMARY_ROW_RE.fullmatch(row.strip()))
    if listed != len(findings):
        problems.append(
            f"{Section.SUMMARY} lists {listed} findings, "
            f"{Section.FINDINGS} describes {len(findings)}"
        )
    return ParsedReport(
        verdict=Verdict(verdict["verdict"]) if verdict else None,
        verdict_reason=(verdict["reason"].strip() or None) if verdict else None,
        change_summary=rest.strip() or None,
        findings=findings,
        questions=_items(parts.get(Section.QUESTIONS, "")),
        problems=tuple(problems),
    )
