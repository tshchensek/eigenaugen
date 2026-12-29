# Changelog
What changed in each eigenaugen version, newest first. The current
version is in [VERSION](VERSION); how versions are bumped and released:
[README, Versioning](README.md#versioning).

Each version has one section, headed `## X.Y.Z - YYYY-MM-DD`, with
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) groups (Added,
Changed, Deprecated, Removed, Fixed, Security). Its body becomes the
notes of GitHub Release `vX.Y.Z`.

## 0.4.0 - 2026-12-29
### Added
- Each review is also saved as a JSON file:
  `~/.local/eigenaugen/REPO/review-NUMBER/` for `review`,
  `~/.local/eigenaugen/REPO/review-local/` for `review-local`. It holds
  the verdict, the findings (severity, locations, reproduction steps,
  suggested fix), the questions, run figures, and the report as printed.
  Stdout is unchanged. A review that cannot be saved exits `1`; `--post`
  still posts it.
- Findings in the report have a `Reproduction` bullet: numbered steps to
  see the failure, left out when nothing runs.

## 0.3.0 - 2026-11-29
### Added
- `eigenaugen review https://github.com/OWNER/REPO/stack/NUMBER`: reviews
  every open PR of a GitHub stack, named by its URL.
- Whole-stack reviews: one review and report per PR, bottom first, each
  with the other PRs as context; `--post` posts each report to its own
  PR. A failed or incomplete review fails the run; the reviews after it
  still run.
- `--target-only`: reviews TARGET alone, its stack and related PRs as
  cross-checked context (the behavior before this version).

### Changed
- A GitHub stack found by discovery, and PRs named with `--related`, now
  start a whole-stack review: each PR of TARGET's stack and each related
  PR is reviewed, each once. Related PRs' own stacks stay context. A
  branch chain or `--stack` without `--related` still reviews TARGET
  alone.

## 0.2.0 - 2026-11-28
### Added
- `eigenaugen review-local [--base REV] [--head REV]`: reviews local
  commits, from their merge base with `--base` (default: the trunk,
  found by eigenaugen) to the head, without GitHub. Same axes, sandbox,
  completeness check, report, and subagent model choice as `review`;
  commit messages stand in for the PR title and body. Warns about
  uncommitted changes and about a `--base` behind its upstream.

## 0.1.0 - 2026-11-15
First versioned release.

### Added
- `eigenaugen review`: reviews one GitHub PR with Claude Code in a
  read-only sandbox; report to stdout, `--post` as a COMMENT review.
- Review axes in `prompts/system.md`, including Schema compatibility and
  Cross-PR conflicts.
- Diffs computed locally in blob-less clones, paged and chunked; a run
  that leaves review pages unread fails and is never posted.
- Stack discovery (GitHub stacked PRs, base/head branch chains), and
  `--stack`, `--related`, `--no-stack`.
- `scripts/bootstrap.sh` and `scripts/install.sh` on macOS and Linux
  (glibc, x86_64 or aarch64).
- Versions: `VERSION`, `eigenaugen --version`, the version in the review
  footer, this changelog; CI checks bumps on PRs and releases new
  versions from `main`.
