"""local against real git repositories; no network."""

import subprocess
from pathlib import Path

import pytest

from eigenaugen.src import local
from eigenaugen.src.context import ContextPull, Role, Source
from eigenaugen.src.errors import EigenaugenError
from eigenaugen.src.gitrepo import GitRepo

IDENTITY = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(repo: Path, files: dict[str, str], message: str = "c") -> str:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "--quiet", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def user(tmp_path, monkeypatch) -> Path:
    """A clone of a remote, with branch topic two commits ahead of main;
    the current directory."""
    for key, value in IDENTITY.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-gitconfig"))
    remote = tmp_path / "remote"
    remote.mkdir()
    git(remote, "init", "--quiet", "--initial-branch=main")
    commit(remote, {"app.py": "x = 1\n"})
    repo = tmp_path / "user"
    git(tmp_path, "clone", "--quiet", str(remote), str(repo))
    git(repo, "switch", "--quiet", "-c", "topic")
    commit(repo, {"app.py": "x = 2\n"}, "Raise x\n\nBecause 2 > 1.")
    commit(repo, {"lib.py": "y = 1\n"}, "Add lib")
    monkeypatch.chdir(repo)
    return repo


def test_resolve_defaults_to_the_trunk(user):
    main = git(user, "rev-parse", "main")
    change = local.resolve(None)
    assert (change.base_ref, change.head_ref) == ("main", "topic")
    assert change.base_sha == change.merge_base_sha == main
    assert change.head_sha == git(user, "rev-parse", "HEAD")
    assert (change.commits, change.behind_by) == (2, 0)
    assert (change.stat.files, change.stat.additions, change.stat.deletions) == (
        2,
        2,
        1,
    )
    assert change.git_dir == user / ".git"
    assert change.repo_name == "remote"
    assert change.warnings == ()


def test_trunk_lookup_order(user, tmp_path):
    repo = GitRepo(user)
    assert local.trunk(repo) == "main"
    git(user, "branch", "--quiet", "-D", "main")
    assert local.trunk(repo) == "origin/main"
    # origin/HEAD names the trunk, even when main and master exist.
    git(user, "push", "--quiet", "origin", "topic:develop")
    git(user, "remote", "set-head", "origin", "develop")
    assert local.trunk(repo) == "origin/develop"
    # Without origin/HEAD: main, else master; each local, else origin's.
    git(user, "remote", "set-head", "origin", "--delete")
    assert local.trunk(repo) == "origin/main"
    alone = tmp_path / "alone"
    alone.mkdir()
    git(alone, "init", "--quiet", "--initial-branch=master")
    commit(alone, {"a": "a\n"})
    assert local.trunk(GitRepo(alone)) == "master"
    git(alone, "branch", "--quiet", "-m", "trunk")
    with pytest.raises(EigenaugenError, match="cannot find the trunk.*pass --base"):
        local.trunk(GitRepo(alone))


def test_repo_name(user, tmp_path, monkeypatch):
    # Every worktree of the repository gives the same name.
    git(user, "worktree", "add", "--quiet", "--detach", str(tmp_path / "other"))
    monkeypatch.chdir(tmp_path / "other")
    for url, name in (
        ("git@github.com:o/app.git", "app"),
        ("git@host:app.git", "app"),
        ("https://github.com/o/app", "app"),
        ("ssh://git@host:22/o/app.git/", "app"),
        # No usable name: the directory's.
        ("/srv/app/.git", "user"),
        ("..", "user"),
    ):
        git(user, "remote", "set-url", "origin", url)
        assert local._repo_name(GitRepo(Path.cwd()), user / ".git") == name
    git(user, "remote", "remove", "origin")
    assert local.resolve("HEAD~1").repo_name == "user"


def test_base_and_head_are_any_commits(user):
    first = git(user, "rev-parse", "HEAD~1")
    change = local.resolve("HEAD~1")
    assert (change.merge_base_sha, change.commits, change.stat.files) == (first, 1, 1)
    git(user, "switch", "--quiet", "main")
    other = local.resolve(None, head="topic")
    assert (other.base_ref, other.head_ref, other.commits) == ("main", "topic", 2)
    git(user, "switch", "--quiet", "--detach", "topic")
    assert local.resolve(None).head_ref == local.DETACHED_HEAD


def test_stale_trunk_is_reported(user):
    """topic was rebased onto a newer origin/main; local main lags."""
    remote = user.parent / "remote"
    commit(remote, {"other.py": "z = 1\n"})
    git(user, "fetch", "--quiet")
    git(user, "rebase", "--quiet", "origin/main")
    change = local.resolve(None)
    assert change.commits == 3
    (warning,) = change.warnings
    assert warning == (
        "the diff takes in 1 commit that origin/main already has: main is "
        "behind it -- update main, or pass --base origin/main"
    )
    assert local.resolve("origin/main").warnings == ()
    assert local.resolve("origin/main").commits == 2


def test_uncommitted_changes_are_reported(user):
    (user / "untracked.txt").write_text("u\n")
    assert local.resolve(None).warnings == ()
    (user / "app.py").write_text("x = 3\n")
    (user / "lib.py").write_text("y = 2\n")
    (warning,) = local.resolve(None).warnings
    assert warning.startswith("uncommitted changes to 2 files are not reviewed")
    # Only HEAD has a work tree to compare with.
    assert local.resolve(None, head="topic").warnings == ()


def test_resolve_errors(user, tmp_path, monkeypatch):
    with pytest.raises(EigenaugenError, match="--base 'nope' names no commit"):
        local.resolve("nope")
    # Never read as an option.
    with pytest.raises(EigenaugenError, match="--base '--all' names no commit"):
        local.resolve("--all")
    with pytest.raises(EigenaugenError, match="--head 'nope' names no commit"):
        local.resolve(None, head="nope")
    git(user, "switch", "--quiet", "--orphan", "island")
    commit(user, {"i": "i\n"})
    with pytest.raises(EigenaugenError, match="share no history"):
        local.resolve("main")
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(EigenaugenError, match="only inside a git work tree"):
        local.resolve(None)


def test_resolve_in_a_linked_worktree(user, monkeypatch):
    tree = user.parent / "tree"
    git(user, "worktree", "add", "--quiet", "-b", "wt", str(tree), "main")
    commit(tree, {"w.py": "w = 1\n"})
    monkeypatch.chdir(tree)
    change = local.resolve(None)
    assert (change.head_ref, change.commits, change.git_dir) == ("wt", 1, user / ".git")


def change_pull(user: Path, change: local.LocalChange) -> ContextPull:
    return ContextPull(
        key=local.LOCAL_KEY,
        url="",
        base_sha=change.base_sha,
        head_sha=change.head_sha,
        merge_base_sha=change.merge_base_sha,
        behind_by=change.behind_by,
        role=Role.REVIEWED,
        state=local.LOCAL_STATE,
        changed_files=change.stat.files,
        additions=change.stat.additions,
        deletions=change.stat.deletions,
        repo_dir=str(user),
        diff_file="",
        source=Source.LOCAL,
        base_ref=change.base_ref,
        head_ref=change.head_ref,
    )


def test_metadata_lists_commits_newest_first(user, monkeypatch):
    change = local.resolve(None)
    data = local.metadata(change_pull(user, change))
    assert data["source"] == "local"
    assert (data["baseRefName"], data["headRefName"]) == ("main", "topic")
    assert data["totalCommits"] == 2
    assert [c["messageHeadline"] for c in data["commits"]] == ["Add lib", "Raise x"]
    assert data["commits"][1]["messageBody"] == "Because 2 > 1."
    assert data["commits"][0]["oid"] == change.head_sha
    assert data["pinned"] == {
        "baseRefOid": change.base_sha,
        "headRefOid": change.head_sha,
    }
    monkeypatch.setattr(local, "MAX_COMMITS", 1)
    capped = local.metadata(change_pull(user, change))
    assert (len(capped["commits"]), capped["totalCommits"]) == (1, 2)
