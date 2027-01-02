# lanefather

Harness-agnostic verification, verified/reviewed tree stamping, managed Git hooks (`reference-transaction` one-writer
barrier + `pre-push` gate), and atomic branch promotion (`dev` / `main`). Standard-library Python 3.11+ only.

## Core Commands

- `lanefather verify [--changed [--base REF] | --smoke | --checks A,B | --suites S,T] [--plan] [--keep-going] [--jobs N] [--json]`
  Run declarative `[[checks.steps]]` verification, print a changed-path plan, stamp clean full runs, and append check
  outcomes (with same-tree red→green flake flagging) to `<state>/verify-history.jsonl`.
- `lanefather stamp record|review|review-ui|check [REV] [--kind verify|review|review-ui|full] [--file NAME] [--json]`
  Manage the tree stamp ledgers in the Git common directory: `verified-trees` and `reviewed-trees` (the stamped
  tree, or one that differs only in `.md` files) and `reviewed-ui-trees` (the stamped tree, or one that differs in
  no `[gate] review_ui_paths` path). `stamp review --report FILE` also records the reviewer's `F*` and `W*` IDs and
  stamps only when each has a disposition ([reference](docs/reference.md#review-findings-and-dispositions)).
- `lanefather hooks sync [--check] [--force] [--json] | install [--force] [--json] | pre-push`
  Install and sync the canonical `reference-transaction` one-writer hook and clean-worktree `pre-push` gate. With
  `[gate] review_ui_paths`, a push that changes one of those paths needs `lanefather stamp review-ui` first.
- `lanefather promote <sha> [--ship] [--no-push] [--slots N] [--install [--deploy HOST]] [--skip-review REASON] [--skip-review-ui REASON] [--json]`
  Run the batch gate (if `<sha>` is not stamped; with `[checks] fast`, only that
  [short gate](docs/reference.md#short-gate) for `dev`), check the review stamp when `[review] required = true`, atomically
  push `dev` (and `main` with `--ship`) under the landing lock (`LANDING_TOKEN`), fast-forward local branches, and run
  configured `[[promote.install]]` / `[[promote.deploy]]` steps.
- `lanefather full take [--by NAME] [--json] | run [--remote NAME] [--branch NAME]`
  Claim a red [full run](docs/reference.md#the-full-run-in-the-background), so that promotes go on, or run it here. With
  `[checks] fast`, `promote` starts it in the background.
- `lanefather sync [--drop-local] [--remote NAME] [--wait SECONDS]`
  Fetch and fast-forward local promoted branches to the remote under the landing lock.
- `lanefather perf <sha>`
  Run the configured `perf` suite on `<sha>`.
- `lanefather shipped <version> --since REF [--head REF]`
  Comment `<version>` on issues fixed in `REF..HEAD` when `[tickets] release_comment = true`.
- `lanefather tickets [--check] [--json]`
  Report where commits and open GitHub issues disagree, with a `gh` command for each; it changes nothing. With
  `[tickets] outcomes = "required"`, `promote` and the `pre-push` gate refuse a push that mentions `#N` without
  `Fixes #N` or `Refs #N` ([reference](docs/reference.md#ticket-outcomes)).
- `lanefather gc [--dry-run] [--json]`
  Delegate worktree garbage collection to `spawnfather gc`.
- `lanefather settings | status | capabilities | changelog | version | help`
  Machine-local settings, compatibility status snapshot, versioned capabilities, changelog, and CLI help.

## Configuration (`.lanefather.toml`)

```toml
project = "my-repo"
state_dir = "~/.local/state/lanefather/my-repo"

[checks]
slots = 2

[[checks.steps]]
name = "lint"
command = ["ruff", "check"]
cheap = true

[[checks.steps]]
name = "test"
command = ["pytest"]
needs = ["lint"]

# Runs on every push, on each commit it adds: docs/reference.md, "Per-push steps".
[[checks.steps]]
name = "secrets"
command = ["sh", "-c", "gitleaks git --redact --log-opts=\"$LANEFATHER_PUSH_RANGE\""]
per_push = true

[gate]
md_source = ["release-notes/**"]

[review]
required = true

[tickets]
outcomes = "required"

[[promote.install]]
name = "install"
argv = ["python3", "install.py", "--expect", "{sha}"]
```

## Install

```sh
python3 lanefather/install.py
```

## Checks

```sh
python3 tools/checks.py run "lanefather lint"
python3 tools/checks.py run "lanefather tests"
```
