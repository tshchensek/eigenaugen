import json
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from eigenaugen.src import review_file
from eigenaugen.src.constants import VERSION
from eigenaugen.src.context import ContextPull, ReviewContext, Role
from eigenaugen.src.diffplan import DiffPlan
from eigenaugen.src.github import PullRequest
from eigenaugen.src.prepare import Prepared
from eigenaugen.src.reviewer import Review, RunStats

HEAD = "b" * 40
PR = PullRequest.from_url("https://github.com/o/r/pull/7", "a" * 40, HEAD)
FINISHED = datetime(2026, 12, 29, 17, 45, 1, 900_000, tzinfo=UTC)
REPORT = """\
## Verdict
**COMMENT** --- one nit

## Summary
| 1 | nit | DRY | `a.py:1` | Twice |

## Findings
### 1. Twice
* Severity: nit
* Axis: DRY
* Location: `a.py:1`
* Problem: written twice
* Failure scenario: one copy changes -> they differ
* Reproduction:
  1. Change one.
  2. Compare.
* Fix: share it
"""


@pytest.fixture
def record() -> review_file.Record:
    pull = ContextPull(
        key=PR.key,
        url=PR.url,
        base_sha=PR.base_sha,
        head_sha=HEAD,
        merge_base_sha="c" * 40,
        behind_by=0,
        role=Role.REVIEWED,
        state="OPEN",
        changed_files=1,
        additions=2,
        deletions=3,
        repo_dir="src",
        diff_file="d",
    )
    context = ReviewContext(PR.key, {PR.key: pull}, (), "c")
    prepared = Prepared(context, Path("c"), DiffPlan.build("", {}), (), Path("src"))
    stats = RunStats("s", "m", 1.5, 3, {"m": 1.5}, {"code-tracer": 1})
    outcome = Review(REPORT, stats, {}, 1)
    return review_file.build(prepared, outcome, "low", 61.234, f"{REPORT}\nfooter\n")


def test_file_name_and_content(record, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    folder = review_file.pull_folder(PR)
    assert folder == tmp_path / ".local" / "eigenaugen" / "r" / "review-7"
    pinned = review_file.Record(FINISHED, HEAD, record.report, record.data)
    path = review_file.save(pinned, folder)
    epoch_s = int(datetime(2026, 12, 29, 17, 45, 1, tzinfo=UTC).timestamp())
    assert path == folder / f"20261229-174501Z-{HEAD}-{epoch_s}.json"
    assert list(folder.iterdir()) == [path]
    root = tmp_path / review_file.REVIEWS_DIR
    assert stat.S_IMODE(root.stat().st_mode) == review_file.REVIEWS_DIR_MODE
    saved = json.loads(path.read_text())
    assert saved["finished_at"].endswith("Z")
    del saved["finished_at"]
    assert saved == {
        "format_version": 1,
        "eigenaugen_version": VERSION,
        "change": {
            "source": "github",
            "key": "o/r#7",
            "url": PR.url,
            "base_sha": "a" * 40,
            "merge_base_sha": "c" * 40,
            "head_sha": HEAD,
            "changed_files": 1,
            "additions": 2,
            "deletions": 3,
        },
        "verdict": "COMMENT",
        "verdict_reason": "one nit",
        "change_summary": None,
        "findings": [
            {
                "number": 1,
                "title": "Twice",
                "severity": "nit",
                "axis": "DRY",
                "locations": ["a.py:1"],
                "problem": "written twice",
                "failure_scenario": "one copy changes -> they differ",
                "reproduction_steps": ["Change one.", "Compare."],
                "suggested_fix": "share it",
                "reference": None,
            }
        ],
        "questions": [],
        "is_complete": True,
        "unread_pages": {},
        "parse_problems": [],
        "run": {
            "effort": "low",
            "elapsed_s": 61.2,
            "session_id": "s",
            "model": "m",
            "cost_usd": 1.5,
            "turns": 3,
            "model_costs": {"m": 1.5},
            "subagents": {"code-tracer": 1},
        },
        "report": f"{REPORT}\nfooter\n",
    }


def test_a_failed_write_leaves_nothing_behind(record, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    def full(*args):
        raise OSError("no space left on device")

    monkeypatch.setattr("eigenaugen.src.files.os.replace", full)
    folder = review_file.pull_folder(PR)
    with pytest.raises(OSError, match="no space"):
        review_file.save(record, folder)
    assert list(folder.iterdir()) == []
