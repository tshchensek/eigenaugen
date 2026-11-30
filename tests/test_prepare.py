"""prepare against local repositories standing in for GitHub; no network."""

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from eigenaugen.src import local, prepare
from eigenaugen.src.context import ReviewContext, Role, Source
from eigenaugen.src.errors import EigenaugenError
from eigenaugen.src.github import Comparison, PullRequest, PullTarget, Resolved
from eigenaugen.src.gitrepo import GitRepo
from eigenaugen.src.mcp_server.github_tools import GitHubTools, _file_pages
from eigenaugen.src.stacks import Relation, Stack, StackMember, StackSource
from eigenaugen.src.workspace import Workspace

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


def commit(repo: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "--quiet", "-m", "c")
    return git(repo, "rev-parse", "HEAD")


def new_origin(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "--quiet", "--initial-branch=main")
    git(path, "config", "uploadpack.allowAnySHA1InWant", "true")
    return path


def resolved(url: str, base: str, head: str, base_ref: str, head_ref: str) -> Resolved:
    return Resolved(
        PullRequest.from_url(url, base, head), 1, 1, 0, "OPEN", base_ref, head_ref
    )


@pytest.fixture
def world(tmp_path, monkeypatch):
    """o/r: #1 (main <- b1) with #2 stacked on it; x/y: #5. GitHub is faked."""
    for key, value in IDENTITY.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-gitconfig"))
    origin = new_origin(tmp_path / "o-r")
    base = commit(
        origin, {"app.py": "x = 1\n", ".gitattributes": "gen/** linguist-generated\n"}
    )
    head1 = commit(origin, {"app.py": "x = 2\n", "gen/api.py": "a = 1\n"})
    head2 = commit(origin, {"app.py": "x = 3\n"})
    other = new_origin(tmp_path / "x-y")
    other_base = commit(other, {"client.py": "call(1)\n"})
    other_head = commit(other, {"client.py": "call(2)\n"})
    origins = {"github.com/o/r": origin, "github.com/x/y": other}

    def fake_clone(spec, dest):
        subprocess.run(
            [
                "git",
                "clone",
                "--quiet",
                "--no-checkout",
                "--depth=1",
                f"file://{origins[spec]}",
                str(dest),
            ],
            check=True,
        )
        return GitRepo(dest)

    merge_bases = {"o/r#1": base, "o/r#2": head1, "x/y#5": other_base}
    monkeypatch.setattr(prepare.GitRepo, "clone", staticmethod(fake_clone))
    monkeypatch.setattr(
        prepare.github, "compare", lambda pr: Comparison(merge_bases[pr.key], 0)
    )
    pr1 = resolved("https://github.com/o/r/pull/1", base, head1, "main", "b1")
    pr2 = resolved("https://github.com/o/r/pull/2", head1, head2, "b1", "b2")
    pr5 = resolved("https://github.com/x/y/pull/5", other_base, other_head, "main", "f")
    stack = Stack(
        StackSource.BRANCHES,
        pr1.pr.key,
        None,
        (StackMember(pr1, 1, Relation.THIS), StackMember(pr2, 2, Relation.ABOVE)),
    )
    monkeypatch.setattr(
        prepare.stacks,
        "discover",
        lambda pull: stack if pull.pr.key == "o/r#1" else None,
    )
    by_ref = {
        ("5", "x/y"): pr5,
        ("1", "github.com/o/r"): pr1,
        ("2", "github.com/o/r"): pr2,
    }
    monkeypatch.setattr(
        prepare.github, "resolve", lambda ref: by_ref[(ref.ref, ref.repo)]
    )
    ws = Workspace(tmp_path / "ws")
    for directory in (ws.root, ws.session, ws.data, ws.repos):
        directory.mkdir()
    return ws, pr1


def test_prepare_clones_diffs_and_writes_context(world):
    ws, pr1 = world
    progress = []
    request = prepare.Request(related=[PullTarget("5", "x/y")])
    prepared = prepare.prepare(pr1, ws, request, progress.append)
    context = ReviewContext.load(prepared.context_file)
    assert list(context.pulls) == ["o/r#1", "o/r#2", "x/y#5"]
    assert [p.role for p in context.pulls.values()] == [
        Role.REVIEWED,
        Role.STACK,
        Role.RELATED,
    ]
    assert context.stacks[0].entries[1].relation == "above"
    # The agent's checkout is the reviewed head.
    assert (ws.checkout / "app.py").read_text() == "x = 2\n"
    reviewed = context.reviewed_pull
    assert "+x = 2" in reviewed.diff() and "gen/api.py" in reviewed.diff()
    assert reviewed.skim == {"gen/api.py": "generated"}
    assert "+x = 3" in context.pulls["o/r#2"].diff()
    assert Path(context.pulls["x/y#5"].repo_dir) == ws.repo_clone(
        "github.com", "x", "y"
    )
    assert [f.path for f in prepared.plan.files] == ["app.py", "gen/api.py"]
    assert any("branch chain, 2 PRs; it is at position 1" in line for line in progress)
    # The MCP tools read every pinned commit from the clones.
    _file_pages.cache_clear()
    tools = GitHubTools(context)
    assert tools.get_file({"pr": "x/y#5", "path": "client.py"}).endswith("call(2)\n")
    assert tools.get_file({"pr": "o/r#2", "path": "app.py"}).endswith("x = 3\n")
    merge_base = tools.get_file({"path": "app.py", "side": "merge-base"})
    assert merge_base.endswith("x = 1\n")


def test_explicit_stack_keeps_the_reviewed_pins(world):
    _, pr1 = world
    request = prepare.Request(stack=[PullTarget("1"), PullTarget("2")], discover=False)
    gathered = prepare.gather(pr1, request, lambda line: None)
    assert gathered.stack.source == StackSource.EXPLICIT
    assert gathered.pulls["o/r#1"][0] is pr1
    assert [role for _, role in gathered.pulls.values()] == [
        Role.REVIEWED,
        Role.STACK,
    ]
    # Neither a GitHub stack nor related PRs: TARGET alone is reviewed.
    assert gathered.reviews == ("o/r#1",)


def test_related_must_not_be_the_reviewed_pr(world):
    _, pr1 = world
    request = prepare.Request(related=[PullTarget("1")], discover=False)
    with pytest.raises(EigenaugenError, match="names the reviewed PR"):
        prepare.gather(pr1, request, lambda line: None)


def roles_of(prepared: prepare.Prepared) -> dict[str, Role]:
    context = ReviewContext.load(prepared.context_file)
    return {key: pull.role for key, pull in context.pulls.items()}


def test_each_pr_of_a_run_gets_its_own_context(world):
    ws, pr1 = world
    request = prepare.Request(related=[PullTarget("5", "x/y")])
    gathered = prepare.gather(pr1, request, lambda line: None)
    # Related PRs make the run review TARGET's stack and each related PR.
    assert gathered.reviews == ("o/r#1", "o/r#2", "x/y#5")
    materials = prepare.materialize(gathered, ws, lambda line: None)
    first, second, related = (
        prepare.for_review(materials, key, ws, number)
        for number, key in enumerate(gathered.reviews)
    )
    assert roles_of(first) == {
        "o/r#1": Role.REVIEWED,
        "o/r#2": Role.STACK,
        "x/y#5": Role.RELATED,
    }
    # o/r#2 sees the stack from its own position.
    assert roles_of(second) == {
        "o/r#2": Role.REVIEWED,
        "o/r#1": Role.STACK,
        "x/y#5": Role.RELATED,
    }
    stack = ReviewContext.load(second.context_file).stacks[0]
    assert stack.anchor == "o/r#2"
    assert [(e.key, e.relation) for e in stack.entries] == [
        ("o/r#1", "below"),
        ("o/r#2", "this"),
    ]
    assert [f.path for f in second.plan.files] == ["app.py"]
    # The related PR is reviewed as TARGET would be; TARGET is related to it.
    assert roles_of(related) == {
        "x/y#5": Role.REVIEWED,
        "o/r#1": Role.RELATED,
        "o/r#2": Role.RELATED_STACK,
    }
    related_context = ReviewContext.load(related.context_file)
    assert [s.anchor for s in related_context.stacks] == ["o/r#1"]
    assert related.checkout == ws.repo_clone("github.com", "x", "y")
    assert (related.checkout / "client.py").read_text() == "call(2)\n"
    # One context and one coverage file per review.
    files = {
        (p.context_file, p.context.coverage_file) for p in (first, second, related)
    }
    assert len({f for pair in files for f in pair}) == 6
    _file_pages.cache_clear()
    tools = GitHubTools(related_context)
    assert tools.get_file({"path": "client.py"}).endswith("call(2)\n")


def test_reviews_check_out_their_own_heads(world):
    ws, pr1 = world
    request = prepare.Request(related=[PullTarget("2")])
    gathered = prepare.gather(pr1, request, lambda line: None)
    materials = prepare.materialize(gathered, ws, lambda line: None)
    second = prepare.for_review(materials, "o/r#2", ws, 1)
    assert second.checkout == ws.checkout
    assert (ws.checkout / "app.py").read_text() == "x = 3\n"
    first = prepare.for_review(materials, "o/r#1", ws, 0)
    assert (first.checkout / "app.py").read_text() == "x = 2\n"


def test_a_related_pr_in_the_stack_is_reviewed_once(world):
    _, pr1 = world
    request = prepare.Request(related=[PullTarget("2")], discover=True)
    gathered = prepare.gather(pr1, request, lambda line: None)
    assert gathered.reviews == ("o/r#1", "o/r#2")
    assert gathered.pulls["o/r#2"][1] == Role.STACK


def github_stack(world, monkeypatch) -> Stack:
    """o/r#1 and #2 as a GitHub stack, found by discovery."""
    _, pr1 = world
    pr2 = prepare.github.resolve(PullTarget("2", "github.com/o/r"))
    stack = Stack(
        StackSource.GITHUB,
        pr1.pr.key,
        577,
        (StackMember(pr1, 1, Relation.THIS), StackMember(pr2, 2, Relation.ABOVE)),
    )
    monkeypatch.setattr(
        prepare.stacks,
        "discover",
        lambda pull: stack if pull.pr.key == "o/r#1" else None,
    )
    return stack


def test_a_github_stack_is_reviewed_whole(world, monkeypatch):
    _, pr1 = world
    github_stack(world, monkeypatch)
    gathered = prepare.gather(pr1, prepare.Request(), lambda line: None)
    assert gathered.reviews == ("o/r#1", "o/r#2")
    target_only = prepare.Request(target_only=True)
    assert prepare.gather(pr1, target_only, lambda line: None).reviews == ("o/r#1",)
    # A branch chain alone keeps the review to TARGET.
    gathered = prepare.gather(
        pr1,
        prepare.Request(stack=[PullTarget("1"), PullTarget("2")]),
        lambda line: None,
    )
    assert gathered.reviews == ("o/r#1",)


def test_a_known_stack_replaces_discovery(world, monkeypatch):
    _, pr1 = world
    stack = github_stack(world, monkeypatch)
    monkeypatch.setattr(prepare.stacks, "discover", pytest.fail)
    # Naming the stack URL's bottom PR with --related is no error.
    request = prepare.Request(
        known_stack=stack, related=[PullTarget("1")], discover=False
    )
    gathered = prepare.gather(pr1, request, lambda line: None)
    assert gathered.stack is stack and gathered.related == ()
    assert gathered.reviews == ("o/r#1", "o/r#2")
    lone = replace(stack, members=stack.members[:1])
    alone = prepare.gather(
        pr1, prepare.Request(known_stack=lone, discover=False), lambda line: None
    )
    assert (alone.stack, alone.reviews) == (None, ("o/r#1",))


def test_prepare_local_reads_commits_only(tmp_path, monkeypatch):
    for key, value in IDENTITY.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-gitconfig"))
    repo = tmp_path / "user"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    files = {"app.py": "x = 1\n", ".gitignore": ".env\n", "yarn.lock": "a\n"}
    base = commit(repo, files)
    git(repo, "switch", "--quiet", "-c", "topic")
    commit(repo, {"app.py": "x = 2\n", "yarn.lock": "b\n"})
    # Ignored, untracked, and uncommitted: none of it is reviewed.
    (repo / ".env").write_text("SECRET=1\n")
    (repo / "notes.txt").write_text("untracked\n")
    (repo / "app.py").write_text("x = 3\n")
    monkeypatch.chdir(repo)
    ws = Workspace(tmp_path / "ws")
    for directory in (ws.root, ws.session, ws.data, ws.repos):
        directory.mkdir()
    progress = []
    prepared = prepare.prepare_local(local.resolve(None), ws, progress.append)
    context = ReviewContext.load(prepared.context_file)
    pull = context.reviewed_pull
    assert (context.reviewed, pull.source, pull.role) == (
        "local",
        Source.LOCAL,
        Role.REVIEWED,
    )
    assert (pull.base_ref, pull.head_ref, pull.url) == ("main", "topic", "")
    assert pull.skim == {"yarn.lock": "lockfile"}
    assert "+x = 2" in pull.diff()
    assert (ws.checkout / "app.py").read_text() == "x = 2\n"
    assert not (ws.checkout / ".env").exists()
    assert not (ws.checkout / "notes.txt").exists()
    assert prepared.plan.summary(context.reviewed).startswith("local diff: 2 files")
    assert (repo / "app.py").read_text() == "x = 3\n"
    # The MCP tools read the local clone.
    _file_pages.cache_clear()
    tools = GitHubTools(context)
    page = tools.get_pull_request({})
    header, body = page.split("\n", 1)
    assert header == "[local change, page 1 of 1]"
    data = json.loads(body)
    assert data["pinned"]["mergeBaseOid"] == base
    assert (data["role"], data["totalCommits"]) == ("reviewed", 1)
    assert tools.get_file({"path": "app.py", "side": "base"}).endswith("x = 1\n")
    assert tools.get_file({"pr": "local", "path": "app.py"}).endswith("x = 2\n")
