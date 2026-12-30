import io
import json
from pathlib import Path

import pytest

from eigenaugen.src import cli, prompt_loader, review_file
from eigenaugen.src.constants import VERSION_FILE, ExitCode
from eigenaugen.src.context import ContextPull, ReviewContext, Role, Source
from eigenaugen.src.diffplan import DiffPlan
from eigenaugen.src.errors import CommandError, EigenaugenError
from eigenaugen.src.github import PullRequest, PullTarget, Resolved, StackTarget
from eigenaugen.src.gitrepo import DiffStat
from eigenaugen.src.local import LocalChange
from eigenaugen.src.prepare import Gathered, Materials, Prepared
from eigenaugen.src.reviewer import Review, RunStats
from eigenaugen.src.stacks import Relation, Stack, StackMember, StackSource

PR = PullRequest.from_url("https://github.com/o/r/pull/1", "a" * 40, "b" * 40)


@pytest.fixture(autouse=True)
def reviews_dir(tmp_path, monkeypatch) -> Path:
    """Where reviews are saved: never the real home directory."""
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path / review_file.REVIEWS_DIR


def test_review_defaults_are_opus_xhigh():
    args = cli.parse_args(["review", "123"])
    assert args.command == "review"
    assert (args.model, args.effort, args.post) == ("opus", "xhigh", False)
    assert args.pull == PullTarget("123")


@pytest.mark.parametrize(
    "argv,target",
    [
        (
            ["review", "https://github.com/o/r/pull/9/changes"],
            PullTarget("https://github.com/o/r/pull/9"),
        ),
        (["review", "o/r", "9"], PullTarget("9", "o/r")),
        (["review", "o/r", "9", "--post"], PullTarget("9", "o/r")),
    ],
)
def test_review_targets(argv, target):
    assert cli.parse_args(argv).pull == target


def test_top_level_help_points_to_command_help(capsys):
    with pytest.raises(SystemExit):
        cli.parse_args(["-h"])
    # argparse wraps the epilog to the terminal width; compare unwrapped.
    assert cli.COMMAND_HELP_HINT in " ".join(capsys.readouterr().out.split())


def test_version_flag_prints_the_version_file(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.parse_args(["--version"])
    assert exc.value.code == 0
    version = VERSION_FILE.read_text().strip()
    assert capsys.readouterr().out == f"{cli.PROG} {version}\n"


def test_review_help_lists_every_axis(capsys):
    with pytest.raises(SystemExit):
        cli.parse_args(["review", "-h"])
    out = capsys.readouterr().out
    for axis in prompt_loader.review_axes():
        assert f"{axis.number}. {axis.label}\n" in out


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["review"],
        ["review", "o/r"],
        ["review", "123", "456"],
        ["review", "nope"],
        ["review", "123", "--effort", "huge"],
        ["frobnicate", "1"],
    ],
)
def test_bad_arguments_exit_with_usage(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.parse_args(argv)
    assert exc.value.code == 2
    assert "usage:" in capsys.readouterr().err


@pytest.mark.parametrize(
    "value,expected", [("cli", "cli"), ("", "unset"), (None, "unset")]
)
def test_caller_entrypoint(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", value)
    assert cli.caller_entrypoint() == expected


def not_a_repo(argv, **_kw):
    raise CommandError(argv, 128, "fatal: not a git repository")


def test_bare_number_needs_a_clone(monkeypatch):
    monkeypatch.setattr(cli.proc, "run", not_a_repo)
    with pytest.raises(EigenaugenError, match="only inside a clone"):
        cli.require_repo_context(PullTarget("123"))


@pytest.mark.parametrize("target", [PullTarget(PR.url), PullTarget("1", "o/r")])
def test_url_and_repo_targets_work_anywhere(monkeypatch, target):
    monkeypatch.setattr(cli.proc, "run", not_a_repo)
    cli.require_repo_context(target)


@pytest.fixture
def no_preflight(monkeypatch):
    monkeypatch.setattr(cli.proc, "require", lambda *cmds: None)
    monkeypatch.setattr(cli, "require_repo_context", lambda target: None)
    monkeypatch.setattr(cli.reviewer, "check_login", lambda: None)


def test_empty_pr_skips_review(monkeypatch, no_preflight):
    monkeypatch.setattr(cli.github, "resolve", lambda target: Resolved(PR, 0, 0, 0))
    monkeypatch.setattr(cli.prepare, "prepare", pytest.fail)
    assert cli.main(["review", "1"]) == ExitCode.OK


def test_context_options():
    args = cli.parse_args(
        ["review", "2", "--stack", "1, 2,o/r#3", "--related", "x/y#5", "--no-stack"]
    )
    assert args.stack_refs == [PullTarget("1"), PullTarget("2"), PullTarget("3", "o/r")]
    assert args.related_refs == [PullTarget("5", "x/y")]
    assert args.no_stack
    defaults = cli.parse_args(["review", "2"])
    assert (defaults.stack_refs, defaults.related_refs, defaults.no_stack) == (
        None,
        [],
        False,
    )


@pytest.mark.parametrize(
    "argv",
    [["review", "2", "--stack", "1,,2"], ["review", "2", "--related", "x/y"]],
)
def test_bad_context_refs_exit_with_usage(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.parse_args(argv)
    assert exc.value.code == 2
    assert "OWNER/REPO#NUMBER" in capsys.readouterr().err


PLAN = DiffPlan.build("diff --git a/a b/a\n@@ -0,0 +1 @@\n+x\n", {})


def context_pull(key: str, changed_files: int = 1) -> ContextPull:
    # A local change has no URL.
    owner_repo, _, number = key.partition("#")
    return ContextPull(
        key=key,
        url=f"https://github.com/{owner_repo}/pull/{number}" if number else "",
        base_sha="a" * 40,
        head_sha="b" * 40,
        merge_base_sha="c" * 40,
        behind_by=0,
        role=Role.REVIEWED,
        state="OPEN",
        changed_files=changed_files,
        additions=1,
        deletions=0,
        repo_dir="src",
        diff_file="d",
        source=Source.GITHUB if number else Source.LOCAL,
    )


def fake_reviews(monkeypatch, unread_by_key, empty=(), failing=()):
    """Fakes for the PR lookup, preparation, and the agent runs: one review
    per key of UNREAD_BY_KEY, in order. Keys in EMPTY change no files; the
    agent fails on keys in FAILING."""
    keys = tuple(unread_by_key)
    pulls = {key: context_pull(key, 0 if key in empty else 1) for key in keys}
    gathered = Gathered(keys[0], None, (), (), {}, keys)
    materials = Materials(gathered, pulls, {})
    reviewed = []

    def for_review(materials, key, ws, number):
        reviewed.append((key, number))
        context = ReviewContext(key, {key: pulls[key]}, (), "c")
        return Prepared(context, Path("c"), PLAN, (), Path("src"))

    monkeypatch.setattr(cli.github, "resolve", lambda target: Resolved(PR, 1, 1, 0))
    monkeypatch.setattr(cli.prepare, "gather", lambda *a, **kw: gathered)
    monkeypatch.setattr(cli.prepare, "materialize", lambda *a, **kw: materials)
    monkeypatch.setattr(cli.prepare, "for_review", for_review)
    local_context = ReviewContext(keys[0], pulls, (), "c")
    local_prepared = Prepared(local_context, Path("c"), PLAN, (), Path("src"))
    monkeypatch.setattr(cli.prepare, "prepare_local", lambda *a, **kw: local_prepared)
    monkeypatch.setattr(cli.report, "context_line", lambda context: None)
    stats = RunStats("s", "m", 0.0, 1, {}, {})
    runs = []

    def review(prepared, ws, **kw):
        key = prepared.context.reviewed
        if key in failing:
            raise EigenaugenError(f"agent failed on {key}")
        runs.append(kw)
        return Review(f"## Verdict\nok {key}", stats, unread_by_key[key], 2)

    monkeypatch.setattr(cli.reviewer, "review", review)
    return runs, reviewed


def fake_review(monkeypatch, unread, key=PR.key):
    """Fakes for one review of KEY."""
    runs, _ = fake_reviews(monkeypatch, {key: unread})
    return runs


def test_unread_diff_fails_and_is_not_posted(monkeypatch, no_preflight, capsys):
    fake_review(monkeypatch, {1: [1]})
    monkeypatch.setattr(cli.github, "post_review", pytest.fail)
    assert cli.main(["review", "1", "--post"]) == ExitCode.ERROR
    captured = capsys.readouterr()
    assert "UNREAD: chunk 1 page 1" in captured.out
    assert "unread after 2 runs: chunk 1 page 1; not posted" in captured.err


def test_complete_review_is_posted(monkeypatch, no_preflight, capsys):
    fake_review(monkeypatch, {})
    posted = []
    monkeypatch.setattr(
        cli.github, "post_review", lambda pr, body: posted.append(body) or "url"
    )
    assert cli.main(["review", "1", "--post"]) == ExitCode.OK
    assert "- Diff: 1 file, +1 -0; 1 review page in 1 chunk; all read" in posted[0]
    assert "--resume" not in posted[0]
    out = capsys.readouterr().out
    assert "--resume s" in out
    # A lone review's report has no title.
    assert out.startswith("## Verdict\nok")


def saved_reviews(folder: Path) -> list[dict]:
    return [json.loads(path.read_text()) for path in sorted(folder.iterdir())]


def test_each_review_is_saved(monkeypatch, no_preflight, reviews_dir, capsys):
    fake_reviews(monkeypatch, {"o/r#1": {}, "o/r#2": {}, "x/y#2": {}})
    assert cli.main(["review", "1"]) == ExitCode.OK
    captured = capsys.readouterr()
    for folder, key in (
        ("r/review-1", "o/r#1"),
        ("r/review-2", "o/r#2"),
        ("y/review-2", "x/y#2"),
    ):
        (saved,) = saved_reviews(reviews_dir / folder)
        assert (saved["change"]["key"], saved["is_complete"]) == (key, True)
        # The report as printed, without the title a run of several adds.
        assert saved["report"].startswith(f"## Verdict\nok {key}\n\n---\n")
        assert saved["report"] in captured.out
        assert f"saved review: {reviews_dir / folder}/" in captured.err
    # The fake report is not in the format; the file and the log say so.
    assert saved["parse_problems"] == ["no verdict"]
    assert "report not in the expected format: no verdict" in captured.err


def test_unread_review_is_saved_as_incomplete(monkeypatch, no_preflight, reviews_dir):
    fake_review(monkeypatch, {1: [1]})
    assert cli.main(["review", "1"]) == ExitCode.ERROR
    (saved,) = saved_reviews(reviews_dir / "r" / "review-1")
    assert (saved["is_complete"], saved["unread_pages"]) == (False, {"1": [1]})


class ClosedPipe(io.StringIO):
    """stdout after the reader, e.g. a pager, has quit."""

    def write(self, text):
        raise BrokenPipeError


def test_a_review_that_cannot_be_printed_is_still_saved(
    monkeypatch, no_preflight, reviews_dir
):
    fake_review(monkeypatch, {})
    monkeypatch.setattr("sys.stdout", ClosedPipe())
    with pytest.raises(BrokenPipeError):
        cli.main(["review", "1"])
    (saved,) = saved_reviews(reviews_dir / "r" / "review-1")
    assert saved["report"].startswith("## Verdict\nok")


def test_a_local_review_that_cannot_be_printed_is_still_saved(
    monkeypatch, local_preflight, reviews_dir
):
    monkeypatch.setattr(cli.local, "resolve", lambda base, head: local_change(1))
    fake_review(monkeypatch, {}, key="local")
    monkeypatch.setattr("sys.stdout", ClosedPipe())
    with pytest.raises(BrokenPipeError):
        cli.main(["review-local"])
    assert len(saved_reviews(reviews_dir / "r" / "review-local")) == 1


def test_a_review_that_cannot_be_saved_is_still_posted(
    monkeypatch, no_preflight, reviews_dir, capsys
):
    fake_review(monkeypatch, {})
    posted = capture_posts(monkeypatch)
    reviews_dir.parent.mkdir()
    reviews_dir.write_text("a file, not a directory")
    assert cli.main(["review", "1", "--post"]) == ExitCode.ERROR
    assert len(posted) == 1
    captured = capsys.readouterr()
    assert captured.out.startswith("## Verdict\nok")
    assert "[ERROR] review not saved: " in captured.err


def test_errors_exit_nonzero_without_traceback(monkeypatch, no_preflight, capsys):
    def boom(target):
        raise EigenaugenError("gh failed")

    monkeypatch.setattr(cli.github, "resolve", boom)
    assert cli.main(["review", "1"]) == ExitCode.ERROR
    assert "gh failed" in capsys.readouterr().err


STACK_URL = "https://github.com/o/r/stack/350"


@pytest.mark.parametrize(
    "url,target",
    [
        (STACK_URL, StackTarget("github.com", "o", "r", 350)),
        (f"{STACK_URL}/?tab=x", StackTarget("github.com", "o", "r", 350)),
        (
            "https://ghe.example/o/r/stack/7#top",
            StackTarget("ghe.example", "o", "r", 7),
        ),
    ],
)
def test_stack_url_targets(url, target):
    args = cli.parse_args(["review", url, "--related", "x/y#5"])
    assert (args.stack_target, args.pull) == (target, None)
    assert args.stack_target.url == target.url
    assert args.related_refs == [PullTarget("5", "x/y")]


def test_pr_targets_are_no_stack_urls():
    args = cli.parse_args(["review", "2", "--target-only"])
    assert (args.stack_target, args.pull, args.target_only) == (
        None,
        PullTarget("2"),
        True,
    )
    assert not cli.parse_args(["review", "2"]).target_only


@pytest.mark.parametrize(
    "extra,message",
    [
        (["--stack", "1,2"], "--stack cannot be used with a stack URL"),
        (["--target-only"], "--target-only needs a PR as TARGET"),
    ],
)
def test_stack_url_rejects_conflicting_options(extra, message, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.parse_args(["review", STACK_URL, *extra])
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def capture_posts(monkeypatch) -> list[tuple[str, str]]:
    posted = []

    def post_review(pr, body):
        posted.append((pr.key, body))
        return f"{pr.url}#review"

    monkeypatch.setattr(cli.github, "post_review", post_review)
    return posted


def test_each_pr_of_a_run_is_reviewed_and_posted(monkeypatch, no_preflight, capsys):
    _, reviewed = fake_reviews(monkeypatch, {"o/r#1": {}, "o/r#2": {}})
    posted = capture_posts(monkeypatch)
    assert cli.main(["review", "1", "--post"]) == ExitCode.OK
    assert reviewed == [("o/r#1", 0), ("o/r#2", 1)]
    assert [key for key, _ in posted] == ["o/r#1", "o/r#2"]
    assert posted[1][1].startswith("## Verdict\nok o/r#2")
    captured = capsys.readouterr()
    assert captured.out.startswith(
        "# https://github.com/o/r/pull/1\n\n## Verdict\nok o/r#1"
    )
    assert "\n\n# https://github.com/o/r/pull/2\n\n## Verdict\nok o/r#2" in captured.out
    assert "2 reviews, bottom first: o/r#1, o/r#2" in captured.err
    assert "review 2 of 2: o/r#2" in captured.err


def test_a_failed_review_fails_the_run_not_the_rest(monkeypatch, no_preflight, capsys):
    unread = {"o/r#1": {1: [1]}, "o/r#2": {}, "o/r#3": {}, "o/r#4": {}}
    _, reviewed = fake_reviews(
        monkeypatch, unread, empty=("o/r#3",), failing=("o/r#2",)
    )
    posted = capture_posts(monkeypatch)
    assert cli.main(["review", "1", "--post"]) == ExitCode.ERROR
    # Unread, failed, and empty PRs are not posted; the review after them is.
    assert [key for key, _ in posted] == ["o/r#4"]
    assert [key for key, _ in reviewed] == ["o/r#1", "o/r#2", "o/r#4"]
    err = capsys.readouterr().err
    assert "o/r#1: the review left diff pages unread after 2 runs" in err
    assert "o/r#2: agent failed on o/r#2" in err
    assert "o/r#3: no changed files; not reviewed" in err


def test_a_lone_failed_review_reports_as_before(monkeypatch, no_preflight, capsys):
    fake_reviews(monkeypatch, {PR.key: {}}, failing=(PR.key,))
    assert cli.main(["review", "1"]) == ExitCode.ERROR
    captured = capsys.readouterr()
    assert captured.err.rstrip().endswith(f"[ERROR] agent failed on {PR.key}")
    assert "reviews, bottom first" not in captured.err


def stack_of(*numbers: int) -> Stack:
    members = tuple(
        StackMember(
            Resolved(
                PullRequest.from_url(
                    f"https://github.com/o/r/pull/{n}", "a" * 40, "b" * 40
                ),
                1,
                1,
                0,
            ),
            position,
            Relation.THIS if position == 1 else Relation.ABOVE,
        )
        for position, n in enumerate(numbers, 1)
    )
    return Stack(StackSource.GITHUB, members[0].pull.pr.key, 350, members)


def test_stack_url_starts_from_its_bottom_open_pr(monkeypatch, no_preflight, capsys):
    fake_reviews(monkeypatch, {"o/r#3": {}, "o/r#4": {}})
    monkeypatch.setattr(cli.github, "resolve", pytest.fail)
    stack = stack_of(3, 4)
    looked_up = []
    monkeypatch.setattr(
        cli.stacks, "from_url", lambda target: looked_up.append(target) or stack
    )
    gathered = cli.prepare.gather
    requests = []

    def gather(reviewed, request, on_progress):
        requests.append((reviewed, request))
        return gathered(reviewed, request, on_progress)

    monkeypatch.setattr(cli.prepare, "gather", gather)
    assert cli.main(["review", STACK_URL]) == ExitCode.OK
    assert looked_up == [StackTarget("github.com", "o", "r", 350)]
    reviewed, request = requests[0]
    assert reviewed is stack.members[0].pull
    assert request.known_stack is stack and not request.target_only
    assert f"{STACK_URL}: GitHub stack #350, 2 PRs" in capsys.readouterr().err


def test_stack_url_without_open_prs_has_nothing_to_review(
    monkeypatch, no_preflight, capsys
):
    monkeypatch.setattr(cli.stacks, "from_url", lambda target: None)
    monkeypatch.setattr(cli.prepare, "gather", pytest.fail)
    assert cli.main(["review", STACK_URL]) == ExitCode.OK
    assert f"{STACK_URL}: no open PRs; nothing to review" in capsys.readouterr().err


def test_review_local_arguments():
    args = cli.parse_args(["review-local"])
    assert (args.command, args.base, args.head) == ("review-local", None, "HEAD")
    assert (args.model, args.effort) == ("opus", "xhigh")
    args = cli.parse_args(
        ["review-local", "--base", "origin/dev", "--head", "t", "--effort", "low"]
    )
    assert (args.base, args.head, args.effort) == ("origin/dev", "t", "low")


@pytest.mark.parametrize(
    "argv",
    [
        ["review-local", "main"],
        ["review-local", "--base"],
        ["review-local", "--post"],
        ["review-local", "--stack", "1"],
        ["review-local", "--effort", "huge"],
    ],
)
def test_review_local_rejects_pr_options(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.parse_args(argv)
    assert exc.value.code == 2
    assert "usage:" in capsys.readouterr().err


def test_review_local_help_lists_every_axis(capsys):
    with pytest.raises(SystemExit):
        cli.parse_args(["review-local", "-h"])
    out = capsys.readouterr().out
    for axis in prompt_loader.review_axes():
        assert f"{axis.number}. {axis.label}\n" in out
    assert "GitHub is not used" in out
    # The main reviewer keeps choosing cheaper models for subagents.
    assert "picks each one's model and effort" in out


def local_change(files: int, warnings: tuple[str, ...] = ()) -> LocalChange:
    return LocalChange(
        repo_name="r",
        git_dir=Path(".git"),
        base_ref="main",
        base_sha="a" * 40,
        head_ref="topic",
        head_sha="b" * 40,
        merge_base_sha="c" * 40,
        behind_by=0,
        commits=files,
        stat=DiffStat(files, files, 0),
        warnings=warnings,
    )


@pytest.fixture
def local_preflight(monkeypatch):
    monkeypatch.setattr(cli.proc, "require", lambda *cmds: None)
    monkeypatch.setattr(cli.reviewer, "check_login", lambda: None)
    monkeypatch.setattr(cli.github, "resolve", pytest.fail)
    monkeypatch.setattr(cli.github, "post_review", pytest.fail)


def test_empty_local_change_skips_review(monkeypatch, local_preflight, capsys):
    monkeypatch.setattr(cli.local, "resolve", lambda base, head: local_change(0))
    monkeypatch.setattr(cli.prepare, "prepare_local", pytest.fail)
    assert cli.main(["review-local"]) == ExitCode.OK
    assert "nothing to review" in capsys.readouterr().err


def test_review_local_prints_and_saves_the_report(
    monkeypatch, local_preflight, reviews_dir, capsys
):
    change = local_change(1, ("uncommitted changes to 1 file are not reviewed",))
    resolved = []
    monkeypatch.setattr(
        cli.local, "resolve", lambda base, head: resolved.append((base, head)) or change
    )
    runs = fake_review(monkeypatch, {}, key="local")
    argv = ["review-local", "--base", "dev", "--head", "topic"]
    assert cli.main(argv) == ExitCode.OK
    assert resolved == [("dev", "topic")]
    assert runs[0]["destination"] == "stdout"
    captured = capsys.readouterr()
    assert captured.out.startswith(
        "## Verdict\nok local\n\n---\nReviewed commit `bbbbbbbbbbbb`"
    )
    assert "- Diff: 1 file, +1 -0; 1 review page in 1 chunk; all read" in captured.out
    assert "topic at bbbbbbbbbbbb since main (merge base cccccccccccc): 1 commit" in (
        captured.err
    )
    assert "[WARN]  uncommitted changes to 1 file are not reviewed" in captured.err
    assert "local diff: 1 files" in captured.err
    (saved,) = saved_reviews(reviews_dir / "r" / "review-local")
    assert saved["report"] == captured.out
    assert (saved["change"]["source"], saved["change"]["url"]) == ("local", None)


def test_unread_local_diff_fails(monkeypatch, local_preflight, capsys):
    monkeypatch.setattr(cli.local, "resolve", lambda base, head: local_change(1))
    fake_review(monkeypatch, {1: [1]}, key="local")
    assert cli.main(["review-local"]) == ExitCode.ERROR
    captured = capsys.readouterr()
    assert "UNREAD: chunk 1 page 1" in captured.out
    assert captured.err.rstrip().endswith("unread after 2 runs: chunk 1 page 1")
