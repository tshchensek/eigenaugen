"""Local clones for reading pinned commits: checkout, diffs, files,
attributes, history. No GitHub API limits apply: diffs and files of any
size.

git reference: https://git-scm.com/docs
"""

import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from eigenaugen.src import proc
from eigenaugen.src.constants import GH_BIN, GIT_BIN
from eigenaugen.src.errors import EigenaugenError

# Shallow, blob-less clone without a checkout: commits and trees of one
# commit up front; file contents are fetched lazily, in batches, by
# checkout and diff.
CLONE_FLAGS = ("--depth=1", "--filter=blob:none", "--no-checkout", "--quiet")
# Clone of a repository on this machine: borrows its objects through
# objects/info/alternates instead of copying them, and writes nothing there.
LOCAL_CLONE_FLAGS = ("--shared", "--no-checkout", "--quiet")
FETCH_FLAGS = ("--quiet", "--depth=1")
# `git log` fields per commit: SHA, subject line, body. -z ends each commit
# with NUL, which commit messages cannot contain.
LOG_FORMAT = "--format=%H%n%s%n%b"
LOG_FLAGS = ("-z", "--no-color", "--no-show-signature", LOG_FORMAT)
LOG_FIELDS = 3
NEWLINE = "\n"
# `git diff --numstat` prints ADDED TAB DELETED TAB PATH; `-` for binary.
NUMSTAT_SEPARATOR = "\t"
NUMSTAT_BINARY = "-"
REMOTE = "origin"
GIT_ENV_OVERRIDES = {
    # Reviews read source; skip downloading Git LFS objects.
    "GIT_LFS_SKIP_SMUDGE": "1",
    # Fail instead of hanging on a credential prompt.
    "GIT_TERMINAL_PROMPT": "0",
}
# Settings from the user's git config that would change what git prints:
# octal-escaped non-ASCII paths, attributes from a global attributes file.
CONFIG_OVERRIDES = (
    "-c",
    "core.quotePath=false",
    "-c",
    f"core.attributesFile={os.devnull}",
)
# A diff in the format diffs.py parses, whatever the user's git config says
# about colors, prefixes, external diff tools, or textconv filters.
DIFF_FLAGS = (
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--no-relative",
    "--find-renames",
    "--src-prefix=a/",
    "--dst-prefix=b/",
)
NUL = "\0"
# `git check-attr -z` prints PATH NUL ATTRIBUTE NUL VALUE NUL per pair.
CHECK_ATTR_FIELDS = 3
PATH_SEPARATOR = "/"
FORBIDDEN_PATH_SEGMENTS = ("", ".", "..")


def validate_repo_path(path: str) -> str:
    """Return PATH if it is a plain repository-relative file path.

    Rejects absolute paths, empty segments, and `.`/`..` segments, so a
    path names a file inside the commit and nothing else.
    """
    segments = path.split(PATH_SEPARATOR)
    if any(seg in FORBIDDEN_PATH_SEGMENTS for seg in segments):
        raise EigenaugenError(f"invalid repository path: {path!r}")
    return path


def _env() -> dict[str, str]:
    return {**os.environ, **GIT_ENV_OVERRIDES}


@dataclass(frozen=True)
class Commit:
    sha: str
    subject: str
    body: str


@dataclass(frozen=True)
class DiffStat:
    files: int
    additions: int
    deletions: int


@dataclass(frozen=True)
class GitRepo:
    path: Path

    def git(self, *args: str, input_text: str | None = None) -> str:
        """Run git ARGS in this repository; return its stdout."""
        argv = [GIT_BIN, "-C", str(self.path), *CONFIG_OVERRIDES, *args]
        return proc.run(argv, env=_env(), input_text=input_text)

    @classmethod
    def clone(cls, repo_spec: str, dest: Path) -> "GitRepo":
        """A fresh clone of REPO_SPEC ([HOST/]OWNER/REPO) in DEST, so the
        user's own clones are never touched."""
        proc.run(
            [GH_BIN, "repo", "clone", repo_spec, str(dest), "--", *CLONE_FLAGS],
            env=_env(),
        )
        return cls(dest)

    @classmethod
    def clone_local(cls, git_dir: Path, dest: Path) -> "GitRepo":
        """A clone in DEST of the repository on this machine whose git
        directory is GIT_DIR; GIT_DIR is only read."""
        argv = [GIT_BIN, *CONFIG_OVERRIDES, "clone", *LOCAL_CLONE_FLAGS]
        proc.run([*argv, "--", str(git_dir), str(dest)], env=_env())
        return cls(dest)

    def commit(self, rev: str) -> str:
        """Full SHA of the commit REV names; CommandError if none."""
        rev_commit = f"{rev}^{{commit}}"
        return self.git(
            "rev-parse", "--verify", "--quiet", "--end-of-options", rev_commit
        ).strip()

    def merge_base(self, *shas: str) -> str:
        """Best common ancestor of SHAS; CommandError if they share none."""
        return self.git("merge-base", *shas).strip()

    def count(self, old: str, new: str) -> int:
        """Commits reachable from NEW but not from OLD."""
        return int(self.git("rev-list", "--count", f"{old}..{new}"))

    def log(self, old: str, new: str, limit: int) -> list[Commit]:
        """The newest LIMIT commits reachable from NEW but not from OLD."""
        out = self.git("log", *LOG_FLAGS, f"--max-count={limit}", f"{old}..{new}")
        commits = []
        for record in out.split(NUL):
            if record:
                sha, subject, body = record.split(NEWLINE, LOG_FIELDS - 1)
                commits.append(Commit(sha, subject, body.strip()))
        return commits

    def diff_stat(self, old: str, new: str) -> DiffStat:
        """Files and lines the diff from OLD to NEW changes; a binary file
        counts no lines."""
        out = self.git("diff", "--numstat", *DIFF_FLAGS, old, new)
        files = additions = deletions = 0
        for line in out.splitlines():
            added, deleted, _ = line.split(NUMSTAT_SEPARATOR, 2)
            files += 1
            if added != NUMSTAT_BINARY:
                additions += int(added)
                deletions += int(deleted)
        return DiffStat(files, additions, deletions)

    def fetch(self, shas: Iterable[str]) -> None:
        """Fetch commits by SHA. Works for PRs from forks too: GitHub keeps
        their commits reachable from the base repository."""
        self.git("fetch", *FETCH_FLAGS, REMOTE, *dict.fromkeys(shas))

    def checkout(self, sha: str) -> None:
        self.git("checkout", "--quiet", "--detach", sha)

    def diff(self, old: str, new: str) -> str:
        """Unified diff from commit OLD to commit NEW."""
        return self.git("diff", *DIFF_FLAGS, old, new)

    def file(self, sha: str, path: str) -> str:
        """Contents of PATH at commit SHA."""
        return self.git("cat-file", "blob", f"{sha}:{validate_repo_path(path)}")

    def attributes(
        self, sha: str, paths: Iterable[str], names: Iterable[str]
    ) -> dict[str, dict[str, str]]:
        """Path -> {attribute: value} for NAMES, read from the
        .gitattributes files of commit SHA."""
        listed = list(dict.fromkeys(paths))
        if not listed:
            return {}
        out = self.git(
            "check-attr",
            "-z",
            "--stdin",
            "--source",
            sha,
            *names,
            input_text=NUL.join(listed) + NUL,
        )
        fields = out.split(NUL)
        result: dict[str, dict[str, str]] = {}
        for start in range(0, len(fields) - CHECK_ATTR_FIELDS + 1, CHECK_ATTR_FIELDS):
            path, name, value = fields[start : start + CHECK_ATTR_FIELDS]
            result.setdefault(path, {})[name] = value
        return result
