"""One JSON file per finished review, in the user's home directory."""

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from eigenaugen.src import report_parser
from eigenaugen.src.constants import VERSION
from eigenaugen.src.files import write_new
from eigenaugen.src.github import PullRequest
from eigenaugen.src.local import LocalChange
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
# Seconds to look ahead for a free name when reviews of one commit finish in
# the same second.
MAX_NAME_SHIFT_S = 60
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
class Subject:
    """What a review is about, and the folder its files go in."""

    # HOST/OWNER/REPO, or a local change's clone. Folders leave out the
    # owner, so only this tells repositories of the same name apart.
    repository: str
    folder: Path


@dataclass(frozen=True)
class Record:
    """A finished review: what its file is named after, and what it holds."""

    folder: Path
    finished: datetime
    head_sha: str
    report: ParsedReport
    data: dict[str, Any]


def _folder(repo_name: str, name: str) -> Path:
    return Path.home() / REVIEWS_DIR / repo_name / name


def pull_subject(pr: PullRequest) -> Subject:
    return Subject(pr.repo_spec, _folder(pr.repo, f"{FOLDER_PREFIX}{pr.number}"))


def local_subject(change: LocalChange) -> Subject:
    return Subject(str(change.clone_dir), _folder(change.repo_name, LOCAL_FOLDER))


def build(
    subject: Subject,
    prepared: Prepared,
    outcome: Review,
    effort: str,
    elapsed_s: float,
    text: str,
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
            "repository": subject.repository,
            "key": pull.key,
            "url": pull.url or None,
            # As the user named them; known for a local change only.
            "base_ref": pull.base_ref or None,
            "head_ref": pull.head_ref or None,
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
    return Record(subject.folder, finished, pull.head_sha, parsed, data)


def _file_name(moment: datetime, head_sha: str) -> str:
    stamp = moment.strftime(FILE_TIME_FORMAT)
    return f"{stamp}-{head_sha}-{int(moment.timestamp())}{FILE_SUFFIX}"


def save(record: Record) -> Path:
    """Write RECORD into its folder as
    YYYYMMDD-HHMMSSZ-<reviewed commit>-<epoch seconds>.json. No file is ever
    replaced: when the name is taken, the next free second is used."""
    root = Path.home() / REVIEWS_DIR
    root.mkdir(mode=REVIEWS_DIR_MODE, parents=True, exist_ok=True)
    # mkdir leaves the mode of a directory that exists alone.
    root.chmod(REVIEWS_DIR_MODE)
    record.folder.mkdir(parents=True, exist_ok=True)
    text = json.dumps(record.data, indent=JSON_INDENT) + "\n"
    for shift_s in range(MAX_NAME_SHIFT_S):
        moment = record.finished + timedelta(seconds=shift_s)
        path = record.folder / _file_name(moment, record.head_sha)
        try:
            write_new(path, text)
        except FileExistsError:
            continue
        return path
    raise FileExistsError(f"no free file name in {record.folder}")
