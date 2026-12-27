# Statistics

```sh
slotfather stats                      # every request in the history, grouped by label and command kind
slotfather stats --since 24h --by kind
slotfather stats --since 2026-11-02 --label 'request-*' --json
```

While `run`'s command runs, its holder looks at the command's process tree: first after half a second, then each interval half as long again, up to `SLOTFATHER_SAMPLE_MAX` seconds (default 10), and once more after the command exits. One `ps` over the machine per look; nothing per second.

- **CPU** (`cpu`, seconds of user plus system time) is the command's own rusage from `wait4`, which already holds every descendant that a parent inside the tree reaped, short-lived ones included, plus `cpu_detached`: processes that left the tree. A child whose parent exits is adopted by launchd/init (or `systemd --user` on Linux) and its CPU never reaches the command's rusage, so it stays the lease's and counts its last sampled CPU time; so does a child of launchd/init or Linux `systemd --user` started during the lease whose environment carries the lease's `SLOTFATHER_LEASE` (macOS shows the environment of the user's own processes that are not Apple platform binaries). Processes born and gone between two looks outside the reaped tree are missed, as is a child that exits while its parent never waits for it and the parent then exits (launchd reaps the zombie), and work done by daemons (Docker's VM, launchd services) is not the lease's.
- **Memory**: `rss_peak_mb` and `rss_mean_mb`, the sum of resident memory over the tree at each look (time-weighted mean; shared pages count once per process). The peak is at least the largest single process from rusage.
- `wall` (seconds, monotonic), `cores_peak` (peak sampled or mean cores used), `cores_p10`, `cores_p50`, and `cores_p90` (time-weighted active-core percentiles over periodic samples while the lease is held; yielded intervals are excluded, and the final tail between the last periodic sample and `Watch.stop()` is reflected in `cpu`/`wall`/`cores_peak` rather than an extra rate sample), `under_budget_s` and `over_budget_s` (seconds sampled below 0.5× or above 1.0× the lease's core budget while held), `over_cores_s` and `over_cores_samples` (when a partial-capacity lease exceeded 1.5 times its slots' cores), `processes` seen, `samples` taken, and the machine's `cores` and `capacity` at release. Lines carry `"v": 2`; lines written before (no `v`, no usage) still read and count in waits and runs. Nested runs record nothing of their own; leases taken by an older slotfather or through the library `acquire()` record no usage.

While leases run, holders also append a machine sample to `machine.jsonl` at most every `SLOTFATHER_MACHINE_EVERY` seconds (default 15; shared between holders by the file's age and a lock of its own, never the queue lock): load averages, the cumulative CPU ticks (busy is the change between samples), the memory-pressure level and free-memory percentage, swap, and the slots held. It rotates like the history.

**Outside leases.** While the one-minute load is at least one, the sample also reads one `ps` of the machine and
takes out every process a held lease owns, by the rule `status --json --pid` and `procs` follow: its holder's tree,
a process whose own or ancestor's environment carries the lease's `SLOTFATHER_LEASE` (read for at most 32 processes
outside every tree: up to 16 detached roots whose subtree uses at least 1 % CPU, and the rest from the busiest
individual processes of at least 1 % CPU), and a detached browser or WebKit XPC helper attributed to it. When what is left
comes to at least one core of `ps` CPU share, the sample stores it as `outside`: `cpu` (cores), `processes`, and
`top`, the 8 busiest groups by command family and owner, each with its `cpu` and `processes`. A family is the
program's name or the outermost app bundle it runs from (`node`, `Google Chrome`, `WindowServer`), never an
argument or a directory, which can hold secrets and paths. An owner is the Spawnfather entry whose verified leader tree,
owned process group (`group` not `false`), or verified detached `daemons` hold the process (`spawnfather LABEL`; the
holder asks `spawnfather list --json` at most once a minute), else
the nearest agent or terminal session above it (`claude 4120`), else none. A quieter sample stores no `outside`.
`ps` CPU share is a decaying average of the last seconds on macOS and the average over the process's life on Linux.
Machine samples are now version 2 (carrying `outside` when unleased work meets the threshold); version 1 samples still read and count in the machine part. Measured on a
12-core Mac with about 870 processes: the `ps` and the attribution take about 0.1 s of CPU per sample, plus about
0.2 s for the Spawnfather call once a minute; a fault in any of it leaves `outside` out, never the sample or the
lease.

`stats` groups requests by normalized family/phase and command kind by default (`--by both`: explicit `meta.family`/`meta.kind`, derived ` · ` labels with lane/ticket IDs stripped so distinct phases stay separate, else the normalized label prefix; use `--by exact` for raw label × kind, `--by label` for raw labels, `--by family` for label/metadata family, or `--by meta.KEY` for a metadata key where missing keys group under `-`). Command kind is the program and first argument (`bun run-browser-checks.mjs`, `verify.sh --checks [95]` for a list of 95 checks). Per group it gives the median and 90th-percentile wait and run, typical slots, mean cores used (CPU seconds over wall seconds), **cores used per slot held** (CPU seconds over wall seconds times slots), peak cores (`cores_peak` in `--json`), median intra-lease active-core percentiles (`active_cores_p10`/`active_cores_p50`/`active_cores_p90` in `--json` — note per-run `cores_p90` in `history.jsonl` is intra-lease active-core p90, whereas `stats`'s `cores_p90` is p90 of per-lease mean cores and `active_cores_p90` is the median of per-lease `cores_p90`), total `under_budget_s` and `over_budget_s` (and an `active cores` summary line in text when recorded), over-cores run count (`over_cores_runs` in `--json`, and `over-cores runs:` in text when nonzero), and the peak resident memory (`rss_peak_mb`). Below it: the same over every measured lease, and the slots at which that use would fill the cores; the mean slots held while any lease ran and how often all were held; and from the machine samples, the share of time the one-minute load stood over the cores (more runnable threads than cores) and under them, the mean CPU busy share, how often a slot's worth of cores sat idle, busy cores per held slot (includes work without a lease), memory pressure and the least free swap; and "outside
leases": the hours of samples that stored `outside`, the core-hours outside leases over them, and those core-hours
by family and by owner, busiest first (`--json`: `outside`, with `samples`, `hours`, `core_hours`, `families` and
`owners`). A sample's groups past its top 8 count in its total but not by family or owner. `--json` prints all of it; `--top N` limits the table.

**Choosing capacity.** `slotfather slots N` should make the slots' use fill the cores without holding the load over them: with *c* cores used per slot held, *cores / c* slots fill the machine. Check the machine part too: much time over the cores with all slots held means fewer slots; a slot's cores often idle while requests wait means more.

**Asks against use.** `stats` also lists, per label family (the label without its ticket or agent id:
`lane-636-measure` is `lane`), the median slots asked, the median cores used and the cores those slots hold, and the
slots that median use needs; families whose use is at most half of what they ask, in fewer slots, are printed under
"asks far above use" (`--json`: `asks`, every family with `over_ask`). `run -n N` (N above 1, not `all`) prints a
one-line hint when the family's last 20 measured runs (at least 5) used that little: `slot: hint: lane requests
used a median 1.6 cores over their last 12 runs; 3 slots hold 9 cores, 1 would hold that use (-n 1)`. The other
way round, families whose median use is at least 1.5 times what they ask, in more slots, are printed under "asks far
below use" with their p90 (`--json`: `under_ask` and `cores_p90` on every row), and `run` warns when its family's
runs used that much more than its slots hold (see [core-weighted requests](scheduling.md#core-weighted-requests)).
`--by family`
groups the table by family, and `--by derived` by the label the project, command and lane give (`label_derived`,
else the label), whatever `--label` said.

**Another host.** A runner host's history rotates and its CI logs expire; keep it here:

```sh
ssh RUNNER 'cat ~/.local/state/slotfather/history.jsonl.1 ~/.local/state/slotfather/history.jsonl 2>/dev/null' \
  | slotfather history import RUNNER
slotfather stats --host RUNNER --since 30d
```

`cat` works with any slotfather on the runner, since the history is JSON lines (`slotfather history export` prints
the same on this release). Import adds only lines it does not have, ordered by their end, and never rotates; the
runner user's state directory replaces `~/.local/state/slotfather` for a pinned install (`--user`). `stats --host`
takes the cores and capacity the lines recorded; machine samples and sweeps stay on the runner.

Use `--by ticket` or `--by priority` to group by request fields. `--by meta.KEY`
groups only custom caller tags; the retired built-in metadata names are refused.
