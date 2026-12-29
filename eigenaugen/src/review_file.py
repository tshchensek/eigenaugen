"""One JSON file per finished review, in the user's home directory."""

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from eigenaugen.src import report_parser
from eigenaugen.src.constants import VERSION
from eigenaugen.src.files import write_atomic
from eigenaugen.src.github import PullRequest
from eigenaugen.src.prepare import Prepared
from eigenaugen.src.report_parser import ParsedReport
from eigenaugen.src.reviewer import Review

# Below the home directory.
REVIEWS_DIR = Path(".local", "eigenaugen")
# Reviews quote private code: only their owner may list or open them.
REVIEWS_DIR_MODE = 0o700
FOLDER_PREFIX = "review-"
LOCAL_FOLDER = f"{FOLDER_PREFIX}local"
FILE_SUFFIX = ".json"
# UTC, e.g. 20261229-174501Z; names sort by time.
FILE_TIME_FORMAT = "%Y%m%d-%H%M%SZ"
JSON_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
JSON_INDENT = 2
# Decimals of the elapsed seconds.
ELAPSED_DECIMALS = 1
# Raised when a key is removed, renamed, or changes meaning; not for a new key.
FORMAT_VERSION = 1
# Where the files are, for --help.
PULL_FOLDER_HELP = f"~/{REVIEWS_DIR}/REPO/{FOLDER_PREFIX}NUMBER/"
LOCAL_FOLDER_HELP = f"~/{REVIEWS_DIR}/REPO/{LOCAL_FOLDER}/"


@dataclass(frozen=True)
class Record:
    """A finished review: what its file is named after, and what it holds."""

    finished: datetime
    head_sha: str
    report: ParsedReport
    data: dict[str, Any]


def _folder(repo_name: str, name: str) -> Path:
    return Path.home() / REVIEWS_DIR / repo_name / name


def pull_folder(pr: PullRequest) -> Path:
    return _folder(pr.repo, f"{FOLDER_PREFIX}{pr.number}")


def local_folder(repo_name: str) -> Path:
    return _folder(repo_name, LOCAL_FOLDER)


def build(
    prepared: Prepared, outcome: Review, effort: str, elapsed_s: float, text: str
) -> Record:
    """The review as data. TEXT is the report as printed, footer included:
    it holds whatever the parser could not read."""
    finished = datetime.now(UTC)
    pull = prepared.context.reviewed_pull
    parsed = report_parser.parse(outcome.report)
    data = {
        "format_version": FORMAT_VERSION,
        "eigenaugen_version": VERSION,
        "finished_at": finished.strftime(JSON_TIME_FORMAT),
        "change": {
            "source": pull.source,
            "key": pull.key,
            "url": pull.url or None,
            "base_sha": pull.base_sha,
            "merge_base_sha": pull.merge_base_sha,
            "head_sha": pull.head_sha,
            "changed_files": pull.changed_files,
            "additions": pull.additions,
            "deletions": pull.deletions,
        },
        "verdict": parsed.verdict,
        "verdict_reason": parsed.verdict_reason,
        "change_summary": parsed.change_summary,
        "findings": [asdict(finding) for finding in parsed.findings],
        "questions": parsed.questions,
        # False when diff pages stayed unread: findings may be missing.
        "is_complete": not outcome.unread,
        # Review chunk -> its unread pages.
        "unread_pages": outcome.unread,
        # Where the fields above may differ from `report`.
        "parse_problems": parsed.problems,
        "run": {
            "effort": effort,
            "elapsed_s": round(elapsed_s, ELAPSED_DECIMALS),
            **asdict(outcome.stats),
        },
        "report": text,
    }
    return Record(finished, pull.head_sha, parsed, data)


def save(record: Record, folder: Path) -> Path:
    """Write RECORD into FOLDER as
    YYYYMMDD-HHMMSSZ-<reviewed commit>-<epoch seconds>.json."""
    (Path.home() / REVIEWS_DIR).mkdir(
        mode=REVIEWS_DIR_MODE, parents=True, exist_ok=True
    )
    folder.mkdir(parents=True, exist_ok=True)
    stamp = record.finished.strftime(FILE_TIME_FORMAT)
    epoch_s = int(record.finished.timestamp())
    path = folder / f"{stamp}-{record.head_sha}-{epoch_s}{FILE_SUFFIX}"
    write_atomic(path, json.dumps(record.data, indent=JSON_INDENT) + "\n")
    return path
