# Lanefather

Coordinate parallel changes in a Git repository: give each task a worktree and a declared path scope, record what
was checked, merge through one integration branch, then review, publish and clean up.

When several people or coding agents work at once, branches alone do not tell you who owns a file, whether a test
result belongs to the latest code, or which worktree is safe to remove. Lanefather makes that workflow explicit
and keeps its evidence outside the disposable worktrees.

## What it solves

| Pain | Lanefather's part |
| --- | --- |
| Parallel tasks unexpectedly edit the same files | Lanes declare path claims and dependencies; registration checks conflicts, and checking widens claims to the actual diff. |
| A task says “tests passed” but its code changed afterwards | A verification receipt identifies the committed tree and configured check results. |
| Every task reruns everything while integration keeps moving | Lane checks, post-merge verification and the batch gate have distinct evidence and reuse rules; a result belongs to a tree and a plan, so a tree already verified with a plan on a platform is not checked again there ([results](docs/results.md)). |
| Several agents push or move shared branches at once | Landing and promotion use a shared lock; an optional reference-transaction hook guards agent updates to `dev` and `main`. |
| Finished work leaves branches, processes and build folders behind | `done` and conservative `gc` check ownership, merge state and worktree use before cleanup; `drop` removes a lane that adds nothing, and a red smoke a later green run cleared does not hold `done` ([routine cleanups](docs/reference.md#routine-cleanups-without---force-reason)). |

A **lane** is a registered unit of work, not an agent process or a machine slot. Path claims coordinate edits;
they are not filesystem locks. A landed lane can still have review or cleanup pending.

## Where it fits

Lanefather is aimed at POSIX development machines running parallel Git worktrees. Promotion currently follows an
opinionated `dev`/`main` branch policy. Full lane verification requires your project's check-contract adapter;
a plain `bun run verify` or `make test` command alone does not implement that contract.

[Repo-Kit](https://github.com/maxvyshniakov/repo-kit) can supply the verification adapter for configured Bun
libraries. [Slotfather](../slotfather) coordinates expensive executions across the
machine. They solve different problems: a lane can live for hours while acquiring execution leases only for its
checks or builds. You can also use protected-branch promotion with your own pre-push gate before adopting lanes.

## Requirements

- Python 3.11 or newer and Git. The installed Python runtime has no third-party dependencies.
- macOS or Linux/POSIX process and filesystem tools. Windows-native operation is not supported.
- Your project's verification adapter for `check`/`land`; project-specific build, install and deployment commands remain configuration.
- Authenticated Git/GitHub access for remote publication and the GitHub operations you use.
- Authenticated Claude and/or Antigravity (`agy`) CLIs for automatic AI reviews; `gh` for issue/comment integration.
- Slotfather when enabling its admission provider or configured execution leases.

Admission is intentionally conservative. The disk guard requires free space on the home filesystem of **40 GB plus
the lane cap times the largest recent lane** (decimal GB; the machine setting `host.min_disk_gb` in
`lanefather settings`, or `LANEFATHER_MIN_DISK_GB` above it, sets it). Registration also enforces the cap.
High load prints an advisory. See [admission configuration and override semantics](docs/admission.md).

## Install

```sh
git clone https://github.com/maxvyshniakov/fathers.git
cd fathers
python3 install.py lanefather    # or: python3 lanefather/install.py
```

Put `~/.local/bin` on `PATH`, then run `lanefather --version` and `lanefather capabilities --json`.
Installation creates an immutable release under `~/.local/share/lanefather/releases/<version>-<commit>` and
atomically updates `~/.local/share/lanefather/current` and the command; already-running commands keep their
release. Install from committed source. There is no documented PyPI/package-manager installation path.

### Upgrade, rollback and uninstall

- **Upgrade**: check out a newer committed revision and run `python3 install.py lanefather` (or
  `python3 lanefather/install.py`). `current` swaps atomically and never moves backwards during a normal install.
  Pruning keeps the three newest releases by version and build order (never file modification time), every release
  pinned by a live lane in registered state directories, and any release in use by a running process (a held
  `.lock` file or live `.pid` file), and removes stale `releases/.pending-<pid>` directories whose owning process
  has exited.
- **Stage without switching (`--no-switch`)**: `python3 install.py lanefather --no-switch` installs the committed
  revision into `releases/` without moving `current` or rewriting the command. Re-installing an older commit with
  `--no-switch` does not make it count as newest when pruning.
- **Rollback (`--rollback`)**: `python3 install.py lanefather --rollback` atomically points `current` at the
  previous release so `~/.local/bin/lanefather` runs it again without needing a clean Git checkout.
- **Uninstall (`--uninstall`)**: `python3 install.py lanefather --uninstall` removes `~/.local/bin/lanefather`,
  `current`, and unpinned releases while keeping any release pinned by a live lane or in use by a running process.

## Configure one repository

Create `.lanefather.toml` at its root. For a project using a Repo-Kit release containing the lane adapter:

```toml
project = "example-library"
state_dir = "~/.local/state/lanefather/example-library/lanes"
coding_standards = "AGENTS.md"

[checks]
verify = ".githooks/lane-check"
slot_env = "REPO_KIT_SLOT"

[admission]
provider = "slotfather"
```

Point `coding_standards` at your checked-in project rules. Commit the Repo-Kit-managed entry after `bun run repo-kit hooks sync`. The Slotfather provider requires a receiver with
`lane-admission --json` v1 support. It is explicit opt-in; existing configurations keep their previous admission
provider. Projects using another verifier implement [the check contract](#the-check-contract).

Keep state outside worktrees and use the same state location for all participants in an integration group.
The default Store is shared; choose a project-specific directory when you want independent lane IDs and queues.
`--config PATH` selects an explicit configuration. [Configuration reference](docs/reference.md#project-configuration)

## A lane's workflow

Start with a configured verifier, a clean repository and an integration worktree. Examples assume a local `dev`:

```sh
git worktree add -b integrate/work .claude/worktrees/integrate dev
lanefather start example-change --ticket none --base integrate/work --claims 'src/**' \
  --no-specifier 'tiny README walkthrough' --create
```

By default (`[lane] specifier = "required"`), non-fix lanes require either `--specifier PATH` (a pre-lane spec note)
or an explicit `--no-specifier REASON`; set `[lane] specifier = "optional"` in `.lanefather.toml` to opt out. The
command prints the task worktree and branch. Work there, commit the change, then:

```sh
lanefather check example-change
lanefather review example-change
lanefather land example-change --into /path/to/repository/.claude/worktrees/integrate
```

Non-exempt lanes require a finished pre-land review (with any blocking findings fixed or explicitly dispositioned)
before `land` will merge them. Landing merges the verified, reviewed task and verifies the merged tree. Use
`lanefather done ID` for cleanup that was retained. Ticket-linked tasks also follow the configured issue/report
requirements.

### AI review and external effects

`lanefather review` runs an authenticated AI reviewer; source diffs and context can be sent to that provider and can
consume its paid usage or quota. `promote --ship` also starts an overall review (findings can create a GitHub issue),
and `land`/`promote` can start background reviews on forced lands (`--force-reason`), stale delta commits, or post-hoc
audit samples. [Configure the reviewer](docs/reference.md#reviewer-configuration) before using those commands.

A project can set a review panel (`[review] panel = ["carbon", "fable"]`) to have several reviewers read the same diff at
once and compare them (`review ID --compare`). Single reviewers are chosen in order from `[roles.review]` via Mastack's
`bin/role review --json` (or directly from the models file when `bin/role` is absent), preserving any explicit `note`
defined on a choice.

`review.start` defaults to `manual`, so forced lands, stale delta reviews, post-hoc audit samples, and `promote --ship`
overall reviews print the review command instead of spawning a background reviewer (set `LANEFATHER_REVIEW_START=auto`,
`[review] start = "auto"`, or `lanefather settings set review.start auto` to opt into automatic background starts).
Required review still has to finish before promotion. Documentation-only changes outside steering files (and lanes
explicitly exempted by `[review.classes]` or `--fix-of`) do not require an independent review.

## Inspect before changing anything

```sh
lanefather list --json
lanefather show example-change --json
lanefather gc --dry-run --json
```

`show` reads saved lane context without starting checks, reviews or project hooks. Saved green evidence is not a
fresh execution of the current toolchain. Cleanup retains dirty, unmerged, owned or in-use worktrees when safety
cannot be established. A previously published active lane that bypassed `land` has no automatic retirement route;
its state must not be rewritten to pretend the missing workflow ran.

## Publish an integration

```sh
lanefather promote COMMIT_SHA          # dev
lanefather promote COMMIT_SHA --ship   # dev and main
```

Replace `COMMIT_SHA` with the integration commit you intend to publish. These commands publish remote branches. A configured verified-tree contract gets a batch gate; a library without
one relies on its mandatory pre-push gate. `--install` and `--deploy` execute only the project's configured steps.
Review, publication, local installation and remote deployment remain separate outcomes.

## The check contract

```text
<verify> --changed --base B --plan --json
<verify> --checks A,B | --suites S --keep-going --jobs N
```

The first answers a JSON verification plan; the second executes it and reports real per-check results.
[Full protocol and command reference](docs/reference.md#the-check-contract) ·
[Repo-Kit adapter](https://github.com/maxvyshniakov/repo-kit#working-with-lanefather)

## State and its versions

Lane records use schema 1. Existing extraction-era records and the historical tool are covered by compatibility
tests. A newer unknown schema is refused. Record/receipt keys, queue and lock formats require an explicit migration
when changed. Project launchers that pin an exact installed source may also require coordinated pin updates;
state compatibility does not make a different executable satisfy an old exact-source pin.

[State details](docs/reference.md#state-and-its-versions) · [Installed runtime contract](docs/reference.md#installed-runtime-contract)

## Lifetime admission

The opt-in Slotfather provider supplies the registration cap and advisory load readings to `start`, `next`,
`list` and `Project.readiness`. Lanefather counts and locks Store records and enforces claims, dependencies and
the disk floor. Projects use Slotfather execution slots for checks, smoke and gates through their verify adapter.
[Contract, failure handling and rollout](docs/admission.md)

## More detail

[Commands, configuration and architecture](docs/reference.md) · [Glossary](GLOSSARY.md) ·
[Terminology and compatibility](docs/terminology.md) · [Verification](docs/agents/checks.md)

## License

[MIT](LICENSE). Lanefather has no third-party runtime dependencies and vendors no third-party code. The files under
`tests/fixtures/` are frozen copies of the older tool Lanefather was extracted from, by the same author and under
the same license; `tests/fixtures/PROVENANCE.json` records their source.

Security reports: [SECURITY.md](SECURITY.md). Contributions: [CONTRIBUTING.md](CONTRIBUTING.md).
