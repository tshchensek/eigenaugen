"""Command line: `eigenaugen review ...`."""

import argparse
import os
import time
from enum import StrEnum

from eigenaugen.src import (
    coverage,
    github,
    local,
    log,
    prepare,
    proc,
    prompt_loader,
    report,
    review_file,
    reviewer,
    stacks,
)
from eigenaugen.src.constants import (
    CLAUDE_BIN,
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    ENTRYPOINT_ENV,
    ENTRYPOINT_UNSET,
    GH_BIN,
    GIT_BIN,
    SHORT_SHA_LEN,
    VERSION,
    Destination,
    Effort,
    ExitCode,
)
from eigenaugen.src.errors import CommandError, EigenaugenError
from eigenaugen.src.github import PullTarget, Resolved
from eigenaugen.src.prepare import Materials, Prepared
from eigenaugen.src.review_file import Subject
from eigenaugen.src.reviewer import Review
from eigenaugen.src.stacks import Stack
from eigenaugen.src.text import plural
from eigenaugen.src.workspace import Workspace, workspace

PROG = "eigenaugen"
REVIEW_INTRO = "Review a GitHub pull request along these axes:"
REVIEW_OUTPUTS = "The report goes to stdout, progress to stderr."
SAVED_HELP = "Each review is also saved as a JSON file in\n{folder}"
HELP_INDENT = "  "
REVIEW_CONTEXT = (
    "Its stack (GitHub stacked PRs, or a chain of base and head branches) is\n"
    "found and cross-checked, as are PRs named with --related.\n"
    "For a GitHub stack (found, or named by its URL) or PRs named with\n"
    "--related, each PR of the stack and each related PR gets its own review\n"
    "and report, bottom first; --target-only reviews TARGET alone."
)
REVIEW_EXAMPLES = """\
examples:
  eigenaugen review 123                                    # inside a clone of the repo
  eigenaugen review https://github.com/OWNER/REPO/pull/123
  eigenaugen review https://github.com/OWNER/REPO/pull/123/changes
  eigenaugen review OWNER/REPO 123
  eigenaugen review 123 --post                             # also post it to the PR
  eigenaugen review 122 --stack 120,121,122,123            # stack given, bottom first
  eigenaugen review 122 --related OTHER/REPO#45            # also review another repo's PR
  eigenaugen review https://github.com/OWNER/REPO/stack/350
  eigenaugen review 122 --target-only                      # this PR alone, its stack as context
"""
# In a run of several reviews, each report on stdout starts with its PR.
REPORT_TITLE = "# {url}\n\n"
REPORTS_SEPARATOR = "\n"
REF_LIST_SEPARATOR = ","
PR_REF_HELP = "PR: NUMBER (same repository), URL, or OWNER/REPO#NUMBER"
LOCAL_INTRO = "Review local commits along these axes:"
LOCAL_SCOPE = (
    "The diff runs from the merge base of the base and the head to the head, as\n"
    "a pull request's would. It is computed in a private clone of the repository\n"
    "around the current directory; GitHub is not used, nothing is posted.\n"
    "Uncommitted changes are not reviewed.\n"
    "\n"
    "--model and --effort set the main reviewer's. As in review, it farms out\n"
    "work to subagents and picks each one's model and effort, the cheapest that\n"
    "does the job."
)
LOCAL_EXAMPLES = """\
examples:
  eigenaugen review-local                        # HEAD's commits since the trunk
  eigenaugen review-local --base origin/release  # HEAD's commits since another branch
  eigenaugen review-local --base HEAD~3          # the last 3 commits
  eigenaugen review-local --head topic           # branch topic's commits since the trunk
"""


class Command(StrEnum):
    REVIEW = "review"
    REVIEW_LOCAL = "review-local"


PROG_DESCRIPTION = "Pull request review with Claude Code."
# `eigenaugen -h` lists only commands; argparse keeps their options per command.
COMMAND_HELP_HINT = (
    f"Run '{PROG} COMMAND -h' for a command's options, e.g. {PROG} {Command.REVIEW} -h"
)


def _axes_description(intro: str, *tail: str) -> str:
    """Command help: INTRO, the axes from the system prompt, TAIL."""
    axes = [
        f"{HELP_INDENT}{axis.number}. {axis.label}"
        for axis in prompt_loader.review_axes()
    ]
    return "\n".join([intro, *axes, "", *tail])


def review_description() -> str:
    """`review -h` text."""
    saved = SAVED_HELP.format(folder=review_file.PULL_FOLDER_HELP)
    return _axes_description(REVIEW_INTRO, REVIEW_CONTEXT, REVIEW_OUTPUTS, saved)


def local_description() -> str:
    """`review-local -h` text."""
    saved = SAVED_HELP.format(folder=review_file.LOCAL_FOLDER_HELP)
    return _axes_description(LOCAL_INTRO, LOCAL_SCOPE, REVIEW_OUTPUTS, saved)


def _add_agent_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Claude model alias or ID (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--effort",
        default=DEFAULT_EFFORT,
        choices=list(Effort),
        help=f"reasoning effort (default: {DEFAULT_EFFORT})",
    )


def _add_review_local(commands: argparse._SubParsersAction) -> None:
    parser = commands.add_parser(
        Command.REVIEW_LOCAL,
        help="review local commits, without GitHub",
        description=local_description(),
        epilog=LOCAL_EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        local.BASE_OPTION,
        metavar="REV",
        help=(
            "branch or commit the change is compared with (default: the trunk, "
            f"the branch {local.REMOTE_PREFIX}HEAD points at, else "
            f"{' or '.join(local.TRUNK_NAMES)}; the local branch, else "
            f"{local.REMOTE_PREFIX}NAME)"
        ),
    )
    parser.add_argument(
        local.HEAD_OPTION,
        default=local.HEAD,
        metavar="REV",
        help=f"commit to review (default: {local.HEAD})",
    )
    _add_agent_options(parser)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog=PROG, description=PROG_DESCRIPTION, epilog=COMMAND_HELP_HINT
    )
    parser.add_argument("--version", action="version", version=f"{PROG} {VERSION}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    review = commands.add_parser(
        Command.REVIEW,
        help="review a GitHub pull request",
        description=review_description(),
        epilog=REVIEW_EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    review.add_argument(
        "target",
        metavar="TARGET",
        help="PR number (inside a clone), PR URL, OWNER/REPO, or GitHub stack URL",
    )
    review.add_argument(
        "number", nargs="?", metavar="NUMBER", help="PR number, after OWNER/REPO"
    )
    review.add_argument(
        "--post",
        action="store_true",
        help="also post the report as a COMMENT review on the reviewed commit",
    )
    _add_agent_options(review)
    review.add_argument(
        "--stack",
        metavar="PR,PR,...",
        help=(
            "the PRs of TARGET's stack, bottom first, TARGET included; "
            f"replaces discovery. {PR_REF_HELP}"
        ),
    )
    review.add_argument(
        "--related",
        metavar="PR",
        action="append",
        default=[],
        help=(
            "a related PR, e.g. in another repository, cross-checked like a "
            "stack member and reviewed too; its stack is cross-checked only. "
            f"Repeatable. {PR_REF_HELP}"
        ),
    )
    review.add_argument(
        "--no-stack",
        action="store_true",
        help="do not discover stacks (TARGET's or related PRs')",
    )
    review.add_argument(
        "--target-only",
        action="store_true",
        help=(
            "review TARGET alone; its stack and related PRs are cross-checked, "
            "not reviewed"
        ),
    )
    _add_review_local(commands)
    args = parser.parse_args(argv)
    if args.command != Command.REVIEW:
        return args
    args.stack_target = (
        github.parse_stack_url(args.target) if args.number is None else None
    )
    if args.stack_target is not None:
        if args.stack is not None:
            review.error("--stack cannot be used with a stack URL, which names one")
        if args.target_only:
            review.error("--target-only needs a PR as TARGET, not a stack URL")
    try:
        args.pull = (
            None
            if args.stack_target is not None
            else github.parse_target(args.target, args.number)
        )
        args.stack_refs = (
            None
            if args.stack is None
            else [
                github.parse_ref(ref.strip())
                for ref in args.stack.split(REF_LIST_SEPARATOR)
            ]
        )
        args.related_refs = [github.parse_ref(ref) for ref in args.related]
    except EigenaugenError as exc:
        review.error(str(exc))
    return args


def caller_entrypoint() -> str:
    """CLAUDE_CODE_ENTRYPOINT of whoever launched this program. The agent
    cannot read it itself: the CLI sets its own value (sdk-cli)."""
    return os.environ.get(ENTRYPOINT_ENV) or ENTRYPOINT_UNSET


def require_repo_context(target: PullTarget) -> None:
    """A bare PR number needs a clone to name the repository."""
    if target.repo is not None or not github.PR_NUMBER_RE.fullmatch(target.ref):
        return
    try:
        proc.run([GIT_BIN, "rev-parse", "--is-inside-work-tree"])
    except CommandError:
        raise EigenaugenError(
            "a bare PR number works only inside a clone -- pass a PR URL or "
            "OWNER/REPO NUMBER instead"
        ) from None


def _run_agent(
    prepared: Prepared,
    ws: Workspace,
    args: argparse.Namespace,
    destination: Destination,
) -> Review:
    plan = prepared.plan
    log.info(f"{plan.summary(prepared.context.reviewed)}; review mode {plan.mode}")
    log.info(f"reviewing with {args.model}, effort {args.effort}; takes minutes")
    return reviewer.review(
        prepared,
        ws,
        model=args.model,
        effort=args.effort,
        destination=destination,
        caller_entrypoint=caller_entrypoint(),
        on_progress=log.info,
    )


def _report_parts(
    prepared: Prepared, outcome: Review, head_sha: str, effort: str, elapsed_s: float
) -> tuple:
    """Arguments of report.compose for a finished review."""
    scope = [report.diff_line(prepared.plan, outcome.unread)]
    if context := report.context_line(prepared.context):
        scope.append(context)
    return (outcome.report, head_sha, effort, outcome.stats, elapsed_s, scope)


def _save(
    subject: Subject,
    prepared: Prepared,
    outcome: Review,
    effort: str,
    elapsed_s: float,
    text: str,
) -> ExitCode:
    """Save the review of SUBJECT, whose printed report is TEXT, as a JSON
    file. A failure is logged, not raised: --post still has to run."""
    record = review_file.build(subject, prepared, outcome, effort, elapsed_s, text)
    for problem in record.report.problems:
        log.warn(f"report not in the expected format: {problem}")
    try:
        path = review_file.save(record)
    except OSError as exc:
        log.error(f"review not saved: {exc}")
        return ExitCode.ERROR
    log.info(f"saved review: {path}")
    return ExitCode.OK


def _log_unread(outcome: Review, suffix: str = "", prefix: str = "") -> None:
    log.error(
        f"{prefix}the review left diff pages unread after {outcome.rounds} runs: "
        f"{coverage.describe(outcome.unread)}{suffix}"
    )


def _target(args: argparse.Namespace) -> tuple[Resolved, Stack | None] | None:
    """The PR the review starts from, TARGET or a stack URL's bottom open
    PR, and the stack the URL names; None when there is nothing to review."""
    if args.stack_target is not None:
        stack = stacks.from_url(args.stack_target)
        if stack is None:
            log.warn(f"{args.stack_target.url}: no open PRs; nothing to review")
            return None
        log.info(f"{args.stack_target.url}: {stack.describe()}")
        return stack.members[0].pull, stack
    resolved = github.resolve(args.pull)
    pr = resolved.pr
    log.info(
        f"{pr.url} at {pr.head_sha[:SHORT_SHA_LEN]}: {resolved.changed_files} "
        f"files, +{resolved.additions} -{resolved.deletions}"
    )
    if resolved.changed_files == 0:
        log.warn("no changed files; nothing to review")
        return None
    return resolved, None


def _review_one(
    materials: Materials,
    key: str,
    number: int,
    ws: Workspace,
    args: argparse.Namespace,
    started: float,
) -> ExitCode:
    """Review KEY, review NUMBER of the run; print its report, save it,
    and post it with --post. A run of several reviews titles each report."""
    many = len(materials.gathered.reviews) > 1
    destination = Destination.GITHUB if args.post else Destination.STDOUT
    prepared = prepare.for_review(materials, key, ws, number)
    outcome = _run_agent(prepared, ws, args, destination)
    pull = prepared.context.reviewed_pull
    elapsed_s = time.monotonic() - started
    parts = _report_parts(prepared, outcome, pull.head_sha, args.effort, elapsed_s)
    text = report.compose(*parts)
    title = REPORT_TITLE.format(url=pull.url) if many else ""
    separator = REPORTS_SEPARATOR if many and number else ""
    subject = review_file.pull_subject(pull.pr)
    # Print, save, post: whichever fails, the report is not lost. Printing
    # fails when stdout is a closed pipe or a full disk.
    try:
        print(f"{separator}{title}{text}", end="", flush=True)
    finally:
        code = _save(subject, prepared, outcome, args.effort, elapsed_s, text)
    if outcome.unread:
        # Never post a review that did not read the whole diff.
        suffix = "; not posted" if args.post else ""
        _log_unread(outcome, suffix, f"{key}: " if many else "")
        return ExitCode.ERROR
    if args.post:
        # PR readers cannot resume a session on this machine.
        posted = github.post_review(pull.pr, report.compose(*parts, resume=False))
        log.info(f"posted review: {posted}")
    return code


def _review_all(
    materials: Materials, ws: Workspace, args: argparse.Namespace, started: float
) -> ExitCode:
    """Review each PR of the run in turn, bottom first. A failed review of
    several fails the run, not the reviews after it."""
    keys = materials.gathered.reviews
    many = len(keys) > 1
    if many:
        log.info(f"{len(keys)} reviews, bottom first: {', '.join(keys)}")
    code = ExitCode.OK
    for number, key in enumerate(keys):
        if many:
            log.info(f"review {number + 1} of {len(keys)}: {key}")
        if materials.pulls[key].changed_files == 0:
            log.warn(f"{key}: no changed files; not reviewed")
        else:
            try:
                outcome = _review_one(materials, key, number, ws, args, started)
                if outcome != ExitCode.OK:
                    code = ExitCode.ERROR
            except EigenaugenError as exc:
                if not many:
                    raise
                log.error(f"{key}: {exc}")
                code = ExitCode.ERROR
        # Each footer times its own review; the first includes preparation.
        started = time.monotonic()
    return code


def review(args: argparse.Namespace) -> ExitCode:
    started = time.monotonic()
    proc.require(GH_BIN, GIT_BIN, CLAUDE_BIN)
    if args.pull is not None:
        require_repo_context(args.pull)
    reviewer.check_login()
    target = _target(args)
    if target is None:
        return ExitCode.OK
    resolved, known_stack = target
    request = prepare.Request(
        stack=args.stack_refs,
        related=args.related_refs,
        discover=not args.no_stack,
        known_stack=known_stack,
        target_only=args.target_only,
    )
    with workspace() as ws:
        log.info("gathering the PRs, clones, and diffs the review reads")
        gathered = prepare.gather(resolved, request, on_progress=log.info)
        materials = prepare.materialize(gathered, ws, on_progress=log.info)
        return _review_all(materials, ws, args, started)


def review_local(args: argparse.Namespace) -> ExitCode:
    started = time.monotonic()
    proc.require(GIT_BIN, CLAUDE_BIN)
    change = local.resolve(args.base, args.head)
    stat = change.stat
    log.info(
        f"{change.head_ref} at {change.head_sha[:SHORT_SHA_LEN]} since "
        f"{change.base_ref} (merge base {change.merge_base_sha[:SHORT_SHA_LEN]}): "
        f"{plural(change.commits, 'commit')}, {stat.files} files, "
        f"+{stat.additions} -{stat.deletions}"
    )
    for warning in change.warnings:
        log.warn(warning)
    if stat.files == 0:
        log.warn("no changed files; nothing to review")
        return ExitCode.OK
    reviewer.check_login()
    with workspace() as ws:
        prepared = prepare.prepare_local(change, ws, on_progress=log.info)
        outcome = _run_agent(prepared, ws, args, Destination.STDOUT)
    elapsed_s = time.monotonic() - started
    parts = _report_parts(prepared, outcome, change.head_sha, args.effort, elapsed_s)
    text = report.compose(*parts)
    subject = review_file.local_subject(change)
    try:
        print(text, end="", flush=True)
    finally:
        code = _save(subject, prepared, outcome, args.effort, elapsed_s, text)
    if outcome.unread:
        _log_unread(outcome)
        return ExitCode.ERROR
    return code


COMMANDS = {Command.REVIEW: review, Command.REVIEW_LOCAL: review_local}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return COMMANDS[args.command](args)
    except EigenaugenError as exc:
        log.error(str(exc))
        return ExitCode.ERROR
    except KeyboardInterrupt:
        log.error("interrupted")
        return ExitCode.INTERRUPTED
