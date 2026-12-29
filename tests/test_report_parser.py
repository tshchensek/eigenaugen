import re

import pytest

from eigenaugen.src import prompt_loader, report_parser
from eigenaugen.src.report_parser import Label, Section, Severity, Verdict

REPORT = """\
## Verdict
**REQUEST CHANGES** --- SQL injection in `find`

Adds user search.

## Summary
| # | Severity | Axis | Location | Finding |
|---|----------|------|----------|---------|
| 1 | blocker | Injection/auth | `api/users.py:42` | SQL built from a parameter |
| 2 | minor | Documentation | `README.md:3` | Stale docs |

## Findings
### 1. SQL built from a request parameter
* Severity: blocker
* Axis: Injection/auth
* Location: `api/users.py:42`, `:57-60`; `api/old.py:7` (base)
* Problem:
  * The name goes into the query unescaped.
  * Nothing checks it.
* Failure scenario: `name="' OR 1=1 --"` -> every user is returned
* Reproduction:
  1. Start the server:
     ```sh
     1. not a step
     * Fix: not a field
     ### 9. not a finding
     ```
  2. `curl '/users?name=%27%20OR%201=1%20--'` returns every user, not none.
* Fix: bind the parameter:
  ```python
  cursor.execute(QUERY, (name,))
  ```
* Reference: https://docs.python.org/3/library/sqlite3.html

### 2. Stale docs
* Severity: minor
* Axis: Documentation
* **Location and problem:**
  * `README.md:3`: names a removed option.
* Failure scenario: a reader passes `--old` -> usage error
* Fix: delete the line.

## Questions
1. `api/users.py:9`: is this public?
2. Who calls it?

## Coverage
| Axis | Result |
|------|--------|
| Documentation | #2 |
"""


def test_a_report_in_the_format_is_read_in_full():
    parsed = report_parser.parse(REPORT)
    assert parsed.problems == ()
    assert parsed.verdict == Verdict.REQUEST_CHANGES
    assert parsed.verdict_reason == "SQL injection in `find`"
    assert parsed.change_summary == "Adds user search."
    assert parsed.questions == (
        "`api/users.py:9`: is this public?",
        "Who calls it?",
    )
    first, second = parsed.findings
    assert (first.number, first.title) == (1, "SQL built from a request parameter")
    assert (first.severity, first.axis) == (Severity.BLOCKER, "Injection/auth")
    assert first.locations == (
        "api/users.py:42",
        "api/users.py:57-60",
        "api/old.py:7 (base)",
    )
    assert first.problem == (
        "* The name goes into the query unescaped.\n* Nothing checks it."
    )
    assert first.failure_scenario.endswith("-> every user is returned")
    start, request = first.reproduction_steps
    assert start.startswith("Start the server:\n```sh\n1. not a step\n")
    assert request.startswith("`curl ")
    assert first.suggested_fix == (
        "bind the parameter:\n```python\ncursor.execute(QUERY, (name,))\n```"
    )
    assert first.reference == "https://docs.python.org/3/library/sqlite3.html"
    # One bullet for two labels; no steps, no reference.
    assert second.locations == ("README.md:3",)
    assert second.problem == "* `README.md:3`: names a removed option."
    assert (second.reproduction_steps, second.reference) == ((), None)


def test_a_report_without_findings():
    parsed = report_parser.parse(
        "## Verdict\n**APPROVE** --- no issues\n\n## Summary\nNo findings.\n"
    )
    assert parsed.verdict == Verdict.APPROVE
    assert (parsed.findings, parsed.questions, parsed.problems) == ((), (), ())


@pytest.mark.parametrize(
    "old,new,problem",
    [
        ("**REQUEST CHANGES**", "Looks bad", "no verdict"),
        ("* Severity: minor", "* Severity: high", "finding 2 has unknown severity"),
        ("* Fix: delete the line.\n", "", "finding 2 has no Fix"),
        ("### 2. Stale", "### Stale", "finding without a number: 'Stale docs'"),
        ("### 2. Stale docs", "", "Summary lists 2 findings, Findings describes 1"),
    ],
)
def test_departures_from_the_format_are_named(old, new, problem):
    assert REPORT.count(old) == 1
    parsed = report_parser.parse(REPORT.replace(old, new))
    assert any(found.startswith(problem) for found in parsed.problems)


def test_steps_and_fixes_may_begin_with_a_code_block():
    text = REPORT.replace("  1. Start the server:\n     ```sh", "  1. ```sh")
    text = text.replace("* Fix: delete the line.", "* Fix: ```sh\n  rm x\n  ```")
    parsed = report_parser.parse(text)
    assert parsed.problems == ()
    first, second = parsed.findings
    assert first.reproduction_steps[0].startswith("```sh\n1. not a step\n")
    assert len(first.reproduction_steps) == 2
    assert second.suggested_fix == "```sh\nrm x\n```"
    assert len(parsed.questions) == 2


def test_repeated_bullets_and_sections_are_all_kept():
    text = REPORT.replace(
        "* Fix: delete the line.",
        "* Fix: delete the line.\n* Reference: A\n* Reference: B",
    )
    parsed = report_parser.parse(f"{text}\n## Questions\n1. Why?\n")
    assert parsed.findings[1].reference == "A\nB"
    assert parsed.questions[-2:] == ("Who calls it?", "Why?")


def test_symbols_are_no_locations():
    assert report_parser._locations(
        "`src/coverage.py:48` (`Coverage.save`, `os.replace`), `:54`"
    ) == ("src/coverage.py:48", "src/coverage.py:54")


def test_locations_without_lines():
    assert report_parser._locations("`a.py`, `:3`") == ("a.py:3",)
    assert report_parser._locations("`README.md`") == ("README.md",)
    assert report_parser._locations("`Makefile`, everywhere") == (
        "`Makefile`, everywhere",
    )
    assert report_parser._locations("`src/a.py`, `:3`") == ("src/a.py", "src/a.py:3")


def test_the_prompt_defines_what_the_parser_reads():
    report_format = prompt_loader.section("Report format")
    for name in Section:
        assert f"\n## {name}\n" in report_format
    # In this order, each once.
    findings, _, _ = report_format.partition(f"## {Section.QUESTIONS}")
    assert re.findall(r"^\* ([^:]+):", findings, re.MULTILINE) == list(Label)
    grades = prompt_loader.section("Severity and verdict")
    for value in (*Severity, *Verdict):
        assert f"| {value} |" in grades
