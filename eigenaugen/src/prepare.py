"""Everything a review reads, gathered before the agent starts: the
reviewed PR's stack, related PRs and their stacks, merge bases, clones,
diffs, and the review context file the MCP server serves them from. A
local review reads one local change from a clone of the user's
repository.

TARGET's whole stack and its related PRs may each get a review. Their
PRs are gathered, pinned, cloned, and diffed once (`gather`,
`materialize`); `for_review` then writes one PR's review context, the
other PRs as its context.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from eigenaugen.src import github, stacks
from eigenaugen.src.context import (
    ContextPull,
    ReviewContext,
    Role,
    Source,
    StackEntry,
    StackInfo,
)
from eigenaugen.src.diffplan import SKIM_ATTRIBUTES, DiffPlan, classify
from eigenaugen.src.diffs import primary_path, split_sections
from eigenaugen.src.errors import EigenaugenError
from eigenaugen.src.github import PullRequest, PullTarget, Resolved
from eigenaugen.src.gitrepo import GitRepo
from eigenaugen.src.local import LOCAL_KEY, LOCAL_STATE, LocalChange
from eigenaugen.src.proc import ENCODING
from eigenaugen.src.stacks import Stack, StackSource
from eigenaugen.src.workspace import Workspace

# One context and coverage file per review: context-0.json, coverage-0.json.
CONTEXT_STEM = "context"
COVERAGE_STEM = "coverage"
JSON_SUFFIX = ".json"
DIFFS_DIRNAME = "diffs"
DIFF_SUFFIX = ".diff"

ProgressCallback = Callable[[str], None]


@dataclass(frozen=True)
class Request:
    """Context options from the command line."""

    # --stack, bottom first; None: discover the stack (unless discover off).
    stack: Sequence[PullTarget] | None = None
    # --related
    related: Sequence[PullTarget] = field(default_factory=tuple)
    # False with --no-stack.
    discover: bool = True
    # TARGET's stack, named by its URL; replaces --stack and discovery.
    known_stack: Stack | None = None
    # --target-only: review TARGET alone, never its whole stack.
    target_only: bool = False


@dataclass(frozen=True)
class Prepared:
    context: ReviewContext
    context_file: Path
    # The reviewed PR's diff plan.
    plan: DiffPlan
    stacks: tuple[Stack, ...]
    # The agent's checkout of the reviewed head commit.
    checkout: Path


@dataclass(frozen=True)
class Gathered:
    """Every PR the reviews read, each pinned once for all of them."""

    # Key of TARGET, the PR the review was started for.
    target: str
    # TARGET's stack: found, given with --stack, or named by its URL.
    stack: Stack | None
    # Keys of the --related PRs, as given.
    related: tuple[str, ...]
    # TARGET's stack first, then the related PRs' stacks.
    stacks: tuple[Stack, ...]
    # Key -> PR and its role in TARGET's review.
    pulls: dict[str, tuple[Resolved, Role]]
    # Keys of the PRs to review, bottom first.
    reviews: tuple[str, ...]

    def context_of(self, key: str) -> tuple[dict[str, Role], tuple[Stack, ...]]:
        """Roles and stacks of KEY's review, as if KEY were TARGET: KEY's
        stack, then the other named PRs (TARGET, --related) and their
        stacks."""
        own = home = next((s for s in self.stacks if s.anchor == key), None)
        if own is None and self.stack is not None and key in self.stack.keys:
            own, home = self.stack.anchored(key), self.stack
        others = tuple(stack for stack in self.stacks if stack is not home)
        roles = {key: Role.REVIEWED}

        def add(keys: Sequence[str], role: Role) -> None:
            # Added in ROLE_PRIORITY order: a PR keeps its first role.
            for other in keys:
                if other in self.pulls:
                    roles.setdefault(other, role)

        if own is not None:
            add(own.keys, Role.STACK)
        add([self.target, *self.related], Role.RELATED)
        for stack in others:
            add(stack.keys, Role.RELATED_STACK)
        return roles, (own, *others) if own is not None else others


@dataclass(frozen=True)
class Materials:
    """The gathered PRs with their clones and diffs, shared by all reviews."""

    gathered: Gathered
    # Key -> PR, with its role in TARGET's review.
    pulls: dict[str, ContextPull]
    # Repository spec -> its clone.
    repos: dict[str, GitRepo]


def _resolve_ref(ref: PullTarget, reviewed: PullRequest) -> Resolved:
    """A bare number names a PR of the reviewed PR's repository."""
    if ref.repo is None and github.PR_NUMBER_RE.fullmatch(ref.ref):
        ref = PullTarget(ref.ref, reviewed.repo_spec)
    return github.resolve(ref)


def _stack_members(stack: Stack) -> list[Resolved]:
    return [member.pull for member in stack.members]


def _review_keys(
    target: str, stack: Stack | None, related: Sequence[str], request: Request
) -> tuple[str, ...]:
    """TARGET alone; or, for a GitHub stack or related PRs, every PR of
    TARGET's stack, bottom first, then every related PR not in it."""
    github_stack = stack is not None and stack.source == StackSource.GITHUB
    if request.target_only or not (related or github_stack):
        return (target,)
    keys = stack.keys if stack is not None else [target]
    return tuple(dict.fromkeys([*keys, *related]))


def gather(
    reviewed: Resolved, request: Request, on_progress: ProgressCallback
) -> Gathered:
    """The stacks found, every PR the reviews read, and which to review."""
    found: list[Stack] = []
    if request.known_stack is not None:
        # A lone open PR has no stack, as in discovery.
        if len(request.known_stack.members) > 1:
            found.append(request.known_stack)
    elif request.stack is not None:
        pulls = [_resolve_ref(ref, reviewed.pr) for ref in request.stack]
        # The reviewed PR keeps the commits it was pinned to.
        pulls = [reviewed if p.pr.key == reviewed.pr.key else p for p in pulls]
        found.append(stacks.explicit(reviewed, pulls))
    elif request.discover and (stack := stacks.discover(reviewed)):
        found.append(stack)
    related: list[Resolved] = []
    for ref in request.related:
        pull = _resolve_ref(ref, reviewed.pr)
        if pull.pr.key == reviewed.pr.key:
            if request.known_stack is not None:
                # The stack URL's bottom PR; nobody named it.
                continue
            raise EigenaugenError(f"--related names the reviewed PR {pull.pr.key}")
        related.append(pull)
    related_stacks = []
    if request.discover:
        related_stacks = [s for pull in related if (s := stacks.discover(pull))]
    pulls_by_key: dict[str, tuple[Resolved, Role]] = {}

    def add(pulls: list[Resolved], role: Role) -> None:
        # Added in ROLE_PRIORITY order: a PR keeps its first role and pins.
        for pull in pulls:
            pulls_by_key.setdefault(pull.pr.key, (pull, role))

    add([reviewed], Role.REVIEWED)
    for stack in found:
        add(_stack_members(stack), Role.STACK)
    add(related, Role.RELATED)
    for stack in related_stacks:
        add(_stack_members(stack), Role.RELATED_STACK)
    all_stacks = (*found, *related_stacks)
    for stack in all_stacks:
        this = next(m for m in stack.members if m.pull.pr.key == stack.anchor)
        on_progress(
            f"{stack.anchor}: {stack.describe()}; it is at position {this.position}"
        )
    target_stack = found[0] if found else None
    related_keys = tuple(pull.pr.key for pull in related)
    return Gathered(
        target=reviewed.pr.key,
        stack=target_stack,
        related=related_keys,
        stacks=all_stacks,
        pulls=pulls_by_key,
        reviews=_review_keys(reviewed.pr.key, target_stack, related_keys, request),
    )


def _stack_info(stack: Stack) -> StackInfo:
    return StackInfo(
        anchor=stack.anchor,
        source=stack.source,
        number=stack.number,
        description=stack.describe(),
        entries=tuple(
            StackEntry(m.pull.pr.key, m.position, m.relation) for m in stack.members
        ),
    )


def _clones(
    reviewed: PullRequest, pulls: list[Resolved], ws: Workspace
) -> dict[str, GitRepo]:
    """One clone per repository, holding every pinned commit of its PRs.

    The reviewed repository's clone is the agent's checkout of the head.
    """
    by_repo: dict[str, list[PullRequest]] = {}
    for pull in pulls:
        by_repo.setdefault(pull.pr.repo_spec, []).append(pull.pr)
    repos = {}
    for spec, prs in by_repo.items():
        first = prs[0]
        dest = (
            ws.checkout
            if spec == reviewed.repo_spec
            else ws.repo_clone(first.host, first.owner, first.repo)
        )
        repos[spec] = GitRepo.clone(spec, dest)
    return repos


def _skim(repo: GitRepo, diff: str, merge_base: str) -> dict[str, str]:
    """Skimmed files of DIFF. Attributes come from the merge base, so a PR
    cannot mark its own files as generated or vendored."""
    paths = [primary_path(section) for section in split_sections(diff)]
    attributes = repo.attributes(merge_base, paths, SKIM_ATTRIBUTES)
    return {path: str(reason) for path, reason in classify(diff, attributes).items()}


def _diffs_dir(ws: Workspace) -> Path:
    diffs_dir = ws.data / DIFFS_DIRNAME
    diffs_dir.mkdir()
    return diffs_dir


def _write_diff(
    repo: GitRepo, merge_base: str, head: str, diff_file: Path
) -> dict[str, str]:
    """Write the diff from MERGE_BASE to HEAD to DIFF_FILE; return its
    skimmed files."""
    diff = repo.diff(merge_base, head)
    diff_file.write_text(diff, encoding=ENCODING)
    return _skim(repo, diff, merge_base)


def _save(
    ws: Workspace,
    reviewed: str,
    pulls: dict[str, ContextPull],
    found: tuple[Stack, ...],
    number: int,
    checkout: Path,
) -> Prepared:
    """Write the context of review NUMBER of WS: PULLS, REVIEWED first;
    plan REVIEWED's diff."""
    context = ReviewContext(
        reviewed=reviewed,
        pulls=pulls,
        stacks=tuple(_stack_info(stack) for stack in found),
        coverage_file=str(ws.data / f"{COVERAGE_STEM}-{number}{JSON_SUFFIX}"),
    )
    context_file = ws.data / f"{CONTEXT_STEM}-{number}{JSON_SUFFIX}"
    context.save(context_file)
    pull = pulls[reviewed]
    plan = DiffPlan.build(pull.diff(), pull.skim)
    return Prepared(context, context_file, plan, found, checkout)


def materialize(
    gathered: Gathered, ws: Workspace, on_progress: ProgressCallback
) -> Materials:
    """Clone the gathered PRs' repositories into WS and compute their diffs."""
    pulls = [pull for pull, _ in gathered.pulls.values()]
    comparisons = {pull.pr.key: github.compare(pull.pr) for pull in pulls}
    on_progress(f"cloning {len({p.pr.repo_spec for p in pulls})} repositories")
    target = gathered.pulls[gathered.target][0]
    repos = _clones(target.pr, pulls, ws)
    for spec, repo in repos.items():
        repo.fetch(
            sha
            for pull in pulls
            if pull.pr.repo_spec == spec
            for sha in (
                pull.pr.head_sha,
                comparisons[pull.pr.key].merge_base_sha,
                pull.pr.base_sha,
            )
        )
    diffs_dir = _diffs_dir(ws)
    context_pulls = {}
    for number, (key, (pull, role)) in enumerate(gathered.pulls.items()):
        repo = repos[pull.pr.repo_spec]
        comparison = comparisons[key]
        on_progress(f"computing the diff of {key}")
        diff_file = diffs_dir / f"{number}{DIFF_SUFFIX}"
        skim = _write_diff(repo, comparison.merge_base_sha, pull.pr.head_sha, diff_file)
        context_pulls[key] = ContextPull(
            key=key,
            url=pull.pr.url,
            base_sha=pull.pr.base_sha,
            head_sha=pull.pr.head_sha,
            merge_base_sha=comparison.merge_base_sha,
            behind_by=comparison.behind_by,
            role=role,
            state=pull.state,
            changed_files=pull.changed_files,
            additions=pull.additions,
            deletions=pull.deletions,
            repo_dir=str(repo.path),
            diff_file=str(diff_file),
            skim=skim,
        )
    return Materials(gathered, context_pulls, repos)


def for_review(materials: Materials, key: str, ws: Workspace, number: int) -> Prepared:
    """Check out KEY's head and write the context of KEY's review, review
    NUMBER of WS: KEY reviewed, the other PRs as its context. Reviews run
    one at a time; each checks out its own head."""
    roles, found = materials.gathered.context_of(key)
    pulls = {k: replace(materials.pulls[k], role=role) for k, role in roles.items()}
    reviewed = pulls[key]
    repo = materials.repos[reviewed.pr.repo_spec]
    repo.checkout(reviewed.head_sha)
    return _save(ws, key, pulls, found, number, repo.path)


def prepare(
    reviewed: Resolved,
    ws: Workspace,
    request: Request,
    on_progress: ProgressCallback,
) -> Prepared:
    """Gather the review's PRs into WS and write the context of REVIEWED's
    review."""
    materials = materialize(gather(reviewed, request, on_progress), ws, on_progress)
    return for_review(materials, reviewed.pr.key, ws, 0)


def prepare_local(
    change: LocalChange, ws: Workspace, on_progress: ProgressCallback
) -> Prepared:
    """Clone the user's repository into WS, check out CHANGE's head, and
    write the review context. The clone is the agent's checkout; files the
    commits do not hold (ignored, untracked, uncommitted) are not in it."""
    on_progress("cloning the local repository")
    repo = GitRepo.clone_local(change.git_dir, ws.checkout)
    repo.checkout(change.head_sha)
    on_progress(f"computing the diff of {LOCAL_KEY}")
    diff_file = _diffs_dir(ws) / f"0{DIFF_SUFFIX}"
    skim = _write_diff(repo, change.merge_base_sha, change.head_sha, diff_file)
    pull = ContextPull(
        key=LOCAL_KEY,
        url="",
        base_sha=change.base_sha,
        head_sha=change.head_sha,
        merge_base_sha=change.merge_base_sha,
        behind_by=change.behind_by,
        role=Role.REVIEWED,
        state=LOCAL_STATE,
        changed_files=change.stat.files,
        additions=change.stat.additions,
        deletions=change.stat.deletions,
        repo_dir=str(repo.path),
        diff_file=str(diff_file),
        skim=skim,
        source=Source.LOCAL,
        base_ref=change.base_ref,
        head_ref=change.head_ref,
    )
    return _save(ws, LOCAL_KEY, {LOCAL_KEY: pull}, (), 0, ws.checkout)
