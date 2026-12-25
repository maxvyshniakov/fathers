# slotfather

One queue for expensive work on a shared machine. Builds, tests and agents request capacity before starting,
so independent terminals, projects and automation share one budget.

## Why use it?

A test runner, a compiler and several coding agents can each decide to use every core. Started together, they
compete for memory, make the machine unresponsive and turn benchmark results into noise. Per-project worker
settings do not coordinate those separate processes.

Slotfather gives them one place to wait and a visible answer to “what is using the machine?”:

- Wrap a build or test command and it waits until its requested slots are available.
- Give an interactive check priority over unattended batch work.
- Reserve all cooperating slots for a benchmark instead of timing it beside another wrapped build.
- Inspect the queue, process/lease ancestry and history when work seems stuck.
- Reuse a parent's lease through nested scripts instead of reserving the same work twice.

Use it on a development workstation or shared runner when expensive commands overlap. It runs any command and
does not require a specific build system, repository layout or AI agent.

## How the tools fit

Slotfather coordinates **execution capacity**. [Lanefather](../lanefather) coordinates
repository tasks, path claims, integration and cleanup. [Repo-Kit](https://github.com/maxvyshniakov/repo-kit) runs
configured checks and package releases. Slotfather works on its own; the others can use its leases for heavy phases.
A long-lived lane is not a long-lived machine reservation.

The budget is cooperative and **advisory**: a slot is **not a CPU or memory limit**, `load-gate` holds back *new*
admissions rather than throttling running trees, and unwrapped commands can still compete with leased work. `slotfather
run` exports `SLOTFATHER_LEASE_CORES` (not `SLOTFATHER_CORES`, which is the host override) so scripts and `--jobs N`
runners can cap `CARGO_BUILD_JOBS`, `RAYON_NUM_THREADS`, `NEXTEST_TEST_THREADS`, `--maxWorkers`, or `make -j`, and
warns at release when a lease sustains or bursts far above its core budget; opt into `SLOTFATHER_POLICY=background` for
OS background QoS. `-n all` is exclusive among participating Slotfather jobs. The queue is local to one machine and
shared state location; it is not a distributed scheduler or a sandbox.

## Dashboard

The live dashboard is [Godfather](../godfather), which reads Slotfather through its
[JSON contracts](docs/api.md#dashboard-contracts). Install it beside Slotfather; `slotfather` in a terminal (or
`slotfather dashboard ARGS`) then runs `godfather ARGS`. [More](docs/dashboard.md).

## Install

Requires Git for source installation and Python 3.11+ on macOS or Linux. The installed commands use only the Python
standard library; Linux needs procps-compatible `ps`.

```sh
git clone https://github.com/maxvyshniakov/fathers.git
cd fathers
python3 install.py slotfather    # or: python3 slotfather/install.py
```

Put `~/.local/bin` on your `PATH`. Re-running the installer smoke-checks the new release
and updates all three commands atomically without cancelling running work. It pins them to
the installer’s interpreter, so a project’s virtual environment does not change their Python.
Use `python3 slotfather/install.py --rollback` to return to the previous release, `--prune`
to remove unused older releases (sparing any in-use release), and `--uninstall` to remove
the commands while keeping queue state.

[Installation, upgrade, rollback, prune, uninstall and service accounts](docs/installation.md)

## Run work

```sh
slotfather run -n 1 --label tests --priority interactive -- python3 -m unittest discover
slotfather run -n 2 -- make build
slotfather run -n all -- ./benchmark.sh
slotfather run --cores 6 -- npx playwright test   # the slots six cores need
```

A request waits until it can start, holds its slots while the command runs, then
returns the command’s exit status. Nested calls reuse the ancestor’s lease. `--cores C` asks for the slots that C
cores need instead of `-n`, and `--cores auto` (or plain `slotfather run` without `-n`) uses the label family's
measured runs when available, falling back to built-in calibrated CPU profiles for known multi-core commands
(`test:storybook`, `typecheck`, `check:consumer`, `lane-check`); `run` warns when that use is far above what its slots
hold ([core-weighted requests](docs/scheduling.md#core-weighted-requests)). Pass `--quiet` (`-q`, or
`SLOTFATHER_QUIET=1`) to suppress routine wait-progress and advisory stderr lines.
Use `--wait 60` to give up after a minute with exit code 75. A measurement series drains the queue once with a
[session](docs/sessions.md): `slotfather session start --label perf`, then `slotfather run --session perf -- ...`.
Without `--label` the request is named after its project, command and lane, such as `straylight · lane 743 ·
check` (`SLOTFATHER_GIT_FACTS=0` leaves git out). `--priority` is `interactive`, `normal` (the default) or `batch`; `--ticket ID`
optionally associates the request with an issue.

A slot is a scheduling budget, **not a CPU or memory limit**. By default, capacity
is the lower of one slot per three cores and one per 4 GiB of memory, with a
minimum of one. On Linux, a limited cgroup can determine the memory budget.

```sh
slotfather slots           # show capacity and how it was chosen
slotfather slots 6         # save a shared capacity of six; applies at the next grant
slotfather slots reset     # return to automatic sizing
```

Requests normally follow arrival order. Short work can pass a request that does
not fit, subject to the queue’s backfill rules. Low memory or swap can delay new
work; an otherwise idle machine can still start its first request.

[Capacity and configuration](docs/configuration.md) ·
[Ordering, priorities and cooperative yielding](docs/scheduling.md)

## Watch the queue

```sh
slotfather                         # in a terminal: the live dashboard (runs godfather)
slotfather status                  # a plain-text queue summary
slotfather status --json --pid 4242 # find a process’s lease
slotfather wait -n 1 --timeout 60   # block quietly until a gated slot is free (or --pid/--label/--drain)
slotfather procs --json --pid 4242  # read-only process, lease and session ancestry
```

[The dashboard](docs/dashboard.md) · [JSON status and metadata](docs/api.md)

## Inspect usage and leftover processes

```sh
slotfather history 20
slotfather stats --since 24h --by kind
slotfather available
slotfather advise --max 4
slotfather sweep
```

`available` reports queue space before memory checks; the dashboard's admission also
applies memory policy. `advise` recommends a worker budget; it does not reserve slots. `sweep` is a dry run by
default. Only `sweep --live` stops eligible leftover processes.

[Statistics](docs/statistics.md) · [Sweep](docs/sweep.md) ·
[Linux and cgroups](docs/linux.md)

[Domain glossary](GLOSSARY.md) · [Naming and compatibility](docs/terminology.md)

## Architecture

The commands are thin entry points into `src/slotfather/`: queue files, leases,
scheduling, OS inspection and views have separate modules. State upgrades preserve
active leases; CLI and query-version changes follow explicit migration contracts.
[Modules, state versions and safe changes](docs/architecture.md).
`slotfather version` identifies the installed source; [remote installation](docs/installation.md)
uses the same verified source snapshot.

## Development

```sh
slotfather run -n 1 --label "slotfather tests" -- python3 ../tools/checks.py run "slotfather tests"
```

[Lint and strict type checks](docs/agents/checks.md) use a baseline that can only shrink.

The dashboard media above are Godfather's (copied from its README); they are made there.

[Verification](docs/testing.md) · [Architecture](docs/architecture.md)

Lifetime workflow registrations can use the separate, stateless
[`lane-admission --json` contract](docs/lane-admission.md); it does not reserve
slots or reinterpret the execution worker budget. Receiver migration and caller
activation remain explicit delivery steps.

## License

[MIT](LICENSE). The initial extraction retains its [source provenance](PROVENANCE.json).
