"""A local change: the commits of HEAD (or another revision) since it
branched off a base, the trunk by default. Read from the user's own
repository with git alone: nothing here asks GitHub, and nothing is
written to the repository.

git reference: https://git-scm.com/docs
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eigenaugen.src import github
from eigenaugen.src.context import ContextPull
from eigenaugen.src.errors import CommandError, EigenaugenError
from eigenaugen.src.gitrepo import (
    FORBIDDEN_PATH_SEGMENTS,
    REMOTE,
    DiffStat,
    GitRepo,
)
from eigenaugen.src.text import plural

# How tools, prompts, and reports name the local change, e.g. `local diff`.
LOCAL_KEY = "local"
# A local change is neither open nor merged anywhere.
LOCAL_STATE = "LOCAL"
HEAD = "HEAD"
# `review-local` options naming the base and the head; messages cite them.
BASE_OPTION = "--base"
HEAD_OPTION = "--head"
# Shown as the head of a detached HEAD.
DETACHED_HEAD = "detached HEAD"
# The branch REMOTE's default branch points at, set by `git clone` and
# `git remote set-head`.
REMOTE_HEAD = f"refs/remotes/{REMOTE}/HEAD"
REMOTE_PREFIX = f"{REMOTE}/"
LOCAL_BRANCH_PREFIX = "refs/heads/"
# Where a trunk branch lives, local first, and the prefix of its short name.
TRUNK_REF_PREFIXES = (
    (LOCAL_BRANCH_PREFIX, ""),
    (f"refs/remotes/{REMOTE_PREFIX}", REMOTE_PREFIX),
)
# Trunk names tried when REMOTE_HEAD is not set.
TRUNK_NAMES = ("main", "master")
# The upstream branch of a local branch REV, e.g. `main@{upstream}`.
UPSTREAM_SUFFIX = "@{upstream}"
# What precedes the repository's name in a remote URL: a slash, or the colon
# of `git@host:repo.git`. https://git-scm.com/docs/git-clone#_git_urls
URL_SEPARATOR_RE = re.compile(r"[/:]")
GIT_SUFFIX = ".git"
# Commits listed by metadata(); gh lists at most 100 files of a PR.
MAX_COMMITS = 100


@dataclass(frozen=True)
class LocalChange:
    """The commits under review, pinned like a PR."""

    # As REMOTE names the repository, else its directory's name.
    repo_name: str
    # Git directory shared by all worktrees: the clone source.
    git_dir: Path
    # BASE_OPTION as given, or the trunk.
    base_ref: str
    base_sha: str
    # The branch at HEAD, or the revision given with --head.
    head_ref: str
    head_sha: str
    # Where the diff starts.
    merge_base_sha: str
    # Base commits the head does not contain.
    behind_by: int
    # Head commits since the merge base.
    commits: int
    stat: DiffStat
    # For the user: what the diff leaves out or takes in unexpectedly.
    warnings: tuple[str, ...]

    @property
    def clone_dir(self) -> Path:
        """The clone all worktrees belong to; a bare repository itself."""
        return _clone_dir(self.git_dir)


def _clone_dir(git_dir: Path) -> Path:
    return git_dir.parent if git_dir.name == GIT_SUFFIX else git_dir


def _repository() -> tuple[GitRepo, Path]:
    """The work tree around the current directory, and its common git
    directory."""
    try:
        out = GitRepo(Path.cwd()).git(
            "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"
        )
    except CommandError:
        raise EigenaugenError(
            "review-local works only inside a git work tree -- cd into a clone"
        ) from None
    top, git_dir = out.splitlines()
    return GitRepo(Path(top)), Path(git_dir)


def _repo_name(repo: GitRepo, git_dir: Path) -> str:
    """The last part of REMOTE's URL, so that local reviews and PR reviews
    of a repository agree on its name; without one, the directory's name,
    the same in every worktree."""
    try:
        url = repo.git("remote", "get-url", REMOTE).strip().rstrip("/")
        name = URL_SEPARATOR_RE.split(url)[-1].removesuffix(GIT_SUFFIX)
    except CommandError:
        name = ""
    if name not in FORBIDDEN_PATH_SEGMENTS:
        return name
    return _clone_dir(git_dir).name.removesuffix(GIT_SUFFIX)


def _has_commit(repo: GitRepo, rev: str) -> bool:
    try:
        repo.commit(rev)
    except CommandError:
        return False
    return True


def trunk(repo: GitRepo) -> str:
    """The branch REPO's work merges into: the one REMOTE/HEAD points at,
    else main or master. The local branch, else the remote-tracking one."""
    names = TRUNK_NAMES
    try:
        target = repo.git("symbolic-ref", "--quiet", "--short", REMOTE_HEAD).strip()
        names = (target.removeprefix(REMOTE_PREFIX),)
    except CommandError:
        pass
    for name in names:
        for ref_prefix, short_prefix in TRUNK_REF_PREFIXES:
            if _has_commit(repo, ref_prefix + name):
                return short_prefix + name
    tried = ", ".join(names)
    raise EigenaugenError(
        f"cannot find the trunk (tried {tried}, local and {REMOTE}) -- "
        f"pass {BASE_OPTION}"
    )


def _commit(repo: GitRepo, rev: str, what: str) -> str:
    try:
        return repo.commit(rev)
    except CommandError:
        raise EigenaugenError(f"{what} {rev!r} names no commit") from None


def _head_ref(repo: GitRepo, head: str) -> str:
    """HEAD's branch, or HEAD as given."""
    if head != HEAD:
        return head
    try:
        return repo.git("symbolic-ref", "--quiet", "--short", HEAD).strip()
    except CommandError:
        return DETACHED_HEAD


def _upstream_note(
    repo: GitRepo, base_ref: str, head_sha: str, merge_base: str
) -> str | None:
    """A warning when BASE_REF is a local branch behind its upstream so
    that the diff takes in commits the upstream already has."""
    try:
        upstream = repo.git(
            "rev-parse",
            "--abbrev-ref",
            "--verify",
            "--quiet",
            "--end-of-options",
            base_ref + UPSTREAM_SUFFIX,
        ).strip()
        upstream_base = repo.merge_base(head_sha, repo.commit(upstream))
    except CommandError:
        # Not a local branch with an upstream; the upstream is gone or
        # shares no history with the head.
        return None
    # Only when the upstream's merge base descends from the diff's start.
    if repo.count(upstream_base, merge_base):
        return None
    extra = repo.count(merge_base, upstream_base)
    if not extra:
        return None
    return (
        f"the diff takes in {plural(extra, 'commit')} that {upstream} already "
        f"has: {base_ref} is behind it -- update {base_ref}, or pass "
        f"{BASE_OPTION} {upstream}"
    )


def _uncommitted_note(repo: GitRepo) -> str | None:
    """A warning when tracked files have changes not in any commit.
    --no-optional-locks: status does not refresh the user's index."""
    out = repo.git(
        "--no-optional-locks", "status", "--porcelain", "--untracked-files=no"
    )
    files = len(out.splitlines())
    if not files:
        return None
    return (
        f"uncommitted changes to {plural(files, 'file')} are not reviewed, "
        "only commits -- commit them to include them"
    )


def resolve(base: str | None, head: str = HEAD) -> LocalChange:
    """Pin the change: HEAD's commits since its merge base with BASE (the
    trunk when None), in the repository around the current directory."""
    repo, git_dir = _repository()
    base_ref = base or trunk(repo)
    base_sha = _commit(repo, base_ref, BASE_OPTION)
    head_sha = _commit(repo, head, HEAD_OPTION)
    try:
        merge_base = repo.merge_base(base_sha, head_sha)
    except CommandError:
        raise EigenaugenError(
            f"{base_ref} and {head} share no history; nothing to diff against"
        ) from None
    notes = [_upstream_note(repo, base_ref, head_sha, merge_base)]
    if head == HEAD:
        notes.append(_uncommitted_note(repo))
    return LocalChange(
        repo_name=_repo_name(repo, git_dir),
        git_dir=git_dir,
        base_ref=base_ref,
        base_sha=base_sha,
        head_ref=_head_ref(repo, head),
        head_sha=head_sha,
        merge_base_sha=merge_base,
        behind_by=repo.count(head_sha, base_sha),
        commits=repo.count(merge_base, head_sha),
        stat=repo.diff_stat(merge_base, head_sha),
        warnings=tuple(note for note in notes if note),
    )


def metadata(change: ContextPull) -> dict[str, Any]:
    """What get_pull_request returns for a local CHANGE, which has no title
    or body: its refs and commit messages, newest first, read from its
    clone. Field names follow `gh pr view --json`, as github.metadata."""
    repo = GitRepo(Path(change.repo_dir))
    old, new = change.merge_base_sha, change.head_sha
    return {
        "source": change.source,
        "baseRefName": change.base_ref,
        "headRefName": change.head_ref,
        "totalCommits": repo.count(old, new),
        "commits": [
            {"oid": c.sha, "messageHeadline": c.subject, "messageBody": c.body}
            for c in repo.log(old, new, MAX_COMMITS)
        ],
        github.PINNED_KEY: github.pinned(change.base_sha, change.head_sha),
    }
