# Configuration

`-n` selects how many slots one command requests; it does not change the total capacity:

```sh
slotfather run -n 3 -- make build
```

Use the shared capacity command:

```sh
slotfather slots             # show effective capacity and saved/automatic mode
slotfather slots 6           # save six slots for every future client
slotfather slots memory 5    # one slot per 5 GiB of memory
slotfather slots lower 4     # the lower of the CPU budget and one slot per 4 GiB
slotfather slots reset       # restore automatic capacity
```

A saved value persists across shells and process restarts in `capacity.json` under the shared state directory. No shell export or per-process total override is needed.

**Capacity modes** (#653). The CPU budget is `max(1, cores // 3)`; the memory budget for *G* GiB per slot is `max(1, floor(round(memory_GiB) / G))`, the memory counted in whole GiB (Linux's `MemTotal` is a little under the size a VM was given: 11.7 for 12). On Linux the memory is the limit of the queue's cgroup where it has one (see Linux), else `MemTotal`, which shrinks when a VM's balloon takes memory. A capacity that shrinks under waiters never strands them: a request larger than the capacity takes every slot when it starts (its holder's `SLOTFATHER_COUNT` and the history say how many), and `-n all` takes the capacity at its grant, also when it grew. The automatic default is the lower of the CPU budget and the memory budget at 4 GiB per slot: four slots on the 12-core, 32 GiB Mac (CPU-bound), two on a 6-core, 12 GiB VM, three on a 16-core machine with 12 GiB (memory-bound). Heavy leases on the Mac peaked at 2–3 GiB of summed resident memory per slot in the median and 6 GiB at most (the history of 2026-11-03; summed RSS counts shared pages once per process, so it overstates). `slots memory G` uses the memory budget alone, for a host where running out of memory kills jobs while too many runnable threads only slow them, such as a CI runner without swap; `slots lower G` the lower of both budgets. Both follow the machine: they save the mode, *G* and, on Linux, the saver's limited cgroup (`"cgroup"`), and every client works the count out again from that cgroup wherever it runs, so a VM given more memory gets more slots without a new save. They also save the count they give at the time as `slots`, which slotfather 0af7546 and older read alone (an older client keeps that count after the machine changes). Where the memory cannot be read the saved count holds (the automatic default: the CPU budget). `status`, `available`, `advise` and `run -n all` use the resulting count; `advise` adds `capacity_mode`, `gib_per_slot`, `memory_gib`, `memory_short` (why memory holds new leases back now, at a pressure warning or worse, or `null`), `memory_level` (`normal`, `warning`: one 1-slot lease at a time and worker budget capped at 2, or `short`: worker budget capped at 1), `memory_free_pct` (system free memory percentage, or `null`), `swap_used_mb` (used swap in MB, or `null`), `load_block` (why sustained CPU load holds new leases beside the slots others hold, or `null`; see CPU load admission in scheduling) and `memory_budget_block` (why the expected-peak memory budget, `memory_share` of the memory, holds the request back beside the leases others hold, or `null`; fathers#206).

**VM110** (#653: 6 vCPU, 11.7 GiB, no swap, about 1 GiB in use with nine idle runner services and the guest agent; the nine services in `ci-runners.slice` with `MemoryMax=10G`, each with `MemoryMax=6G`): `slotfather slots memory 5` with the command installed `--cgroup /ci.slice/ci-runners.slice`: two slots of the slice's 10 GiB, whatever the balloon does to `MemTotal` (the guard still reads `MemAvailable`). The Sid-Kit job that ran it out of memory had three headless Chromium renderers of 0.5–1.4 GiB each, about 5 GiB with the browser and Bun processes; on the Mac a 2-slot Sid-Kit browser run peaked at 4.3–9.2 GiB and 1-slot Vitest runs at 3.6–6.2 GiB. One heavy job is therefore about 5 GiB and two just fit: with two slots, Sid-Kit's and Data Grid's 2- and 3-slot browser checks and verifies (`heavy.sh 2`, `3`) run alone and two 1-slot jobs share the VM, with the Linux guard (under 1 GiB available, or memory stalls) holding a third start and per-service `MemoryMax` as the hard stop. The automatic default also gives two there, but by the CPU budget (`6 // 3`); `memory 5` keeps the count tied to memory when vCPUs are added and gives three at 16 GiB. Raise it (`memory 4`, three slots) only once runs under the queue show leases peaking well under 4 GiB per slot (`slotfather stats` on the VM).

**Changing capacity while the queue is busy** (#7). A change or reset applies at the next grant, whatever the queue holds; publication is atomic and uses the same lock as queue admission, and every client's plan (`run`, `yield`, a release, `status`, `available`, `advise`, the dashboard) reads the capacity under that lock. The change itself grants what it lets start, as a release does. Growing the capacity starts waiters that now fit at once; a running `-n all` lease keeps the grown capacity to itself (it counts as holding at least the whole capacity) until it ends. Shrinking it never preempts: running leases keep their slots, and nothing more starts until no more than the new capacity is held. Until then the queue is *draining*: `status` ends `6 of 4 slots held, draining 2`, `status --json` has `draining`, `slots` notes it on stderr, and the dashboard's SLOTS header and Settings status show it. A waiter larger than the new capacity takes every slot when it starts, as for a memory capacity that shrank. Clients since 1708378 (2026-11-03) fit a waiting request to a capacity that shrank under it; an older client sharing the queue can leave such a waiter waiting for slots that no longer exist, so check `slotfather version` on every host first. Older CLIs still refuse a change while busy; that refusal is their own and changes nothing in the queue. `run -n all` resolves capacity when it joins the queue and again when it is granted (the entry's `all`), so it keeps its exclusive meaning across a settings change or a memory capacity that moved.

| Variable | Purpose |
| --- | --- |
| `SLOTFATHER_DIR` | Shared queue directory. |
| `SLOTFATHER_CORES` | Host core-count override for capacity and advice (not the per-lease budget; see `SLOTFATHER_LEASE_CORES` below). |
| `SLOTFATHER_MEMORY_GIB` | Memory-size override, in GiB, for the memory budget. |
| `SLOTFATHER_POLICY` | `normal` (default), `background` (low QoS), or `bypass` (runs without a lease). |
| `SLOTFATHER_MIN_FREE_SWAP_MB` | Free-swap floor; default 512 MB. Linux: ignored while swap is off. macOS: fallback only when the kernel pressure level is unavailable; free memory % (`kern.memorystatus_level`) and swap used vs RAM (`vm.swapusage` / `hw.memsize`) are checked at every pressure level (see Memory admission in [scheduling](scheduling.md#memory-admission)). |
| `SLOTFATHER_MIN_FREE_MEM_PCT`, `_SHORT_FREE_MEM_PCT` | macOS: `kern.memorystatus_level` free-memory % warning and short floors; defaults 25 and 15 (hysteresis deadband +5%: clears at >= 30%). |
| `SLOTFATHER_WARN_SWAP_USED_PCT`, `_SHORT_SWAP_USED_PCT` | macOS: swap used as a percentage of physical RAM (`hw.memsize`) warning and short thresholds; defaults 50 and 65 (hysteresis deadband -10%: steps down from short below 55%, clears below 40%). |
| `SLOTFATHER_MIN_AVAILABLE_MB` | Linux: `MemAvailable` floor; default 1024 MB. |
| `SLOTFATHER_CGROUP` | Linux: the queue's cgroup v2 path (`/ci.slice/ci-runners.slice`); default the one `install.py --cgroup` wrote in, else the one saved with the capacity, else the caller's outermost limited cgroup. |
| `SLOTFATHER_MAX_PSI_SOME`, `_FULL` | Linux: PSI memory `avg10` limits in percent; defaults 10 and 5; `0` turns one off. `some` at its limit is a pressure warning, `full` a stop. |
| `SLOTFATHER_LEGACY_DIRS` | Colon-separated old queues; defaults to `~/.local/state/straylight-verification/slots`. Empty disables migration reads. |
| `SLOTFATHER_POLL` | How often a waiter checks its own entry, and its first interval between full looks at the queue, in seconds; default 2. |
| `SLOTFATHER_POLL_MAX` | Longest interval between a waiter's full looks (each runs `ps` under the queue lock); default 10. The interval grows by half while the reason to wait stays the same. A release grants waiters at once, so the backoff only delays reaping a crashed holder and recovery from memory pressure. |
| `SLOTFATHER_QUIET` | Suppress routine wait-progress, grant, yield, lock-wait, and advisory hint lines on stderr (`1`, `true`, `yes`, `on` enable; `0`, `false`, `no`, `off`, or unset disable; fathers#306). |
| `SLOTFATHER_PROGRESS_INTERVAL` | Minimum spacing, in seconds, between repeated wait-reason status dumps on stderr; default 60. `0` disables throttling; negative, non-finite, or non-numeric values fall back to the default (60 s). A changed wait reason during a throttle window is emitted once the interval elapses if it persists. |
| `SLOTFATHER_OVERTAKE_WINDOW` | Seconds after it queued during which a waiter that does not fit lets later requests that fit start first; default 600. With `window` and `0`, requests are served strictly in arrival order. |
| `SLOTFATHER_QUEUE` | `window`: this client grants by the order before #643 whatever `slotfather order` saved (see Ordering). |
| `SLOTFATHER_BACKFILL_SAFETY`, `_LIMIT`, `_FALLBACK`, `_OVERRUN` | Tighten this client's backfill below what `slotfather order` saved (higher safety or fallback, lower overrun or nonzero limit); looser values are ignored. |
| `SLOTFATHER_PRIORITY_INTERACTIVE`, `_BATCH` | Move this client's classes less than `slotfather order` saved (seconds; lower values only; 0: not at all). |
| `SLOTFATHER_WARNING_ADMITS` | `0`: this client's looks start nothing beside running leases under a memory-pressure warning, whatever `slotfather order --warning-admits` saved; `1` cannot turn on what the saved setting turned off. |
| `SLOTFATHER_YIELD_AFTER` | Ask holders to yield later than saved (seconds; higher values only), or `0`: this client's looks ask nobody. |
| `SLOTFATHER_SAMPLE_MAX` | Longest interval, in seconds, between a holder's looks at its command's process tree; default 10. |
| `SLOTFATHER_MACHINE_EVERY` | Seconds between machine samples while leases run; default 15. |
| `SLOTFATHER_LOAD_GATE` | Hold grants beside running leases at a lower sustained CPU load than `slotfather order --load-gate` saved (a multiple of the cores; lower nonzero values only, `0` cannot turn the saved gate off). |
| `SLOTFATHER_MEMORY_BUDGET_MB` | Explicit expected-peak memory budget cap in MB for this client's looks/runs (lower nonzero values only; `0` cannot disable a saved budget). |
| `SLOTFATHER_GROUP_CAPS` | Tighten per-group concurrency caps for this client's looks/runs (`browser=3` or `{"browser": 3}`; lower positive integers only, cannot raise or remove saved caps; invalid values warn on stderr). |
| `SLOTFATHER_LOADAVG` | Load test/diagnostic override for advice and the CPU load gate: one number or `load1 load5 load15`. |
| `SLOTFATHER_MEMORY_FILE` | Memory test seam: file containing `free_swap_MB pressure_level [free_pct] [swap_used_mb] [total_ram_mb]` (1 normal, 2 warning, 4 critical); it replaces both the macOS and the Linux signals, and the swap floor applies at every level. |
| `SLOTFATHER_CGROUP_ROOT` | Linux test seam: the cgroup v2 mount, default `/sys/fs/cgroup`. |
| `SLOTFATHER_PROC` | Linux test seam: a directory read as `/proc` for `meminfo`, `pressure/memory` and `PID/environ` (and the Linux paths then run on any host). |

The dashboard's colours are Godfather's: `GODFATHER_THEME`, `GODFATHER_TERMINAL_BG` and `_FG`; see
[its README](https://github.com/maxvyshniakov/fathers/tree/main/godfather#install-and-run) for those and the `SLOTFATHER_` names it
still reads.

A command receives `SLOTFATHER_LEASE`, `SLOTFATHER_SLOTS` (`SLOTFATHER_COUNT`), and `SLOTFATHER_LEASE_CORES` (`max(1, floor(min(count, total) * cores / total))`) for its lease, and a yieldable lease's command receives `SLOTFATHER_YIELD`, the path of its yield request (see Polite preemption). Cap tool concurrency (`CARGO_BUILD_JOBS`, `RAYON_NUM_THREADS`, `NEXTEST_TEST_THREADS`, `--maxWorkers`, `make -j`) to `SLOTFATHER_LEASE_CORES` (divided by `--jobs N` when running jobs in parallel); do not read `SLOTFATHER_CORES` as the lease budget, and do not fabricate lease variables to skip queue admission.
