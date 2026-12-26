# Scheduling

`grant()` runs in every client that looks at the queue (each waiting request, every few seconds, and each release), and it starts the waiting requests `plan()` picks:

1. Waiters are taken in arrival order, moved by their priority and its ageing (see Priority below), with the requests that came after a normal or interactive head behind it (rule 3); each that fits starts.
2. A waiting request that does not fit lets later requests that fit start first for `SLOTFATHER_OVERTAKE_WINDOW` seconds after it queued (600), as before.
3. The first waiting request past its window that does not fit is the **head**. Its start is **reserved**: the moment the held leases' expected ends free enough slots for it, and never later than any earlier look reserved it (the entry keeps it as `reserved`; each look takes the earlier of that and what it projects now). A later request that fits starts before it only if three times (*safety*) its expected run ends by that reserved start, or if it takes only spare slots: those the head will not need at its projected start even if the leases expected to run on past it are the largest ones (EASY backfill, made independent of which lease ends first). The run of a lease back in the queue after a yield is what is left of it: its expected run less what it ran before it yielded, and at least the *overrun* share of that. *Later* means it came after the head, whatever its class: once a waiter served as normal or interactive is the head, an interactive request that came after it is not ranked ahead of it any more, it passes only as backfill. The reservation of a head still served as batch binds later batch work only (rule 5). Short work keeps flowing beside a waiting all-slot request, and nothing that came after such a head can move its start later; only the leases it waited for, running on past their estimates, and work that passed it running more than *safety* times its estimate can. A request that came before the head and moves ahead of it in the class order (ageing, `reprioritize`) becomes the head instead, and the reservation is its. With a *limit* (`--limit S`, off since the reservation: 0), from the moment the head has waited it nothing passes at all, as before.
4. A waiting request whose client gives up first is no head (`run --wait`, the library's `acquire(wait=...)`, writes the moment on its entry as `until`): when even the held leases' expected ends free its slots only after it gives up, counting the *overrun* of a lease already past its expected run as the head's reservation does, it would leave without running, so the next waiting request past its window that does not fit is the head instead and requests that fit pass it. This holds past its limit too (#5): nothing passes a head from then on, but the leases it waits for still run on, and on 2026-11-10 three `-n all --wait 3300` reruns were the head for the last ten minutes of their wait behind checks an hour past their estimates, then left without running beside idle slots. It keeps its head while any held lease's run is unknown (it may end any moment; counting the fallback would give the head up on a guess and make its give-up come true) or slots are held in an earlier queue; it still starts if its slots come free before it gives up. A lease back in the queue after a yield keeps its head whatever its first wait said. Older clients read past `until` and hold back for such a waiting request as before.
5. A **batch** request never holds back a waiting normal or interactive request (#5) until it has aged to normal (*aging_batch*, 30 minutes), whatever its slot count, also when it is back in the queue after a yield. While such a request waits, the batch one is no head, and a start it was promised before lapses: it moves nobody behind it, and it is promised a new one when it is the head again. When every such request starts at once, the batch one stays the head, with a new start promised beside them. Once aged to normal, its reservation is firm against every class (rule 3). A batch request for the **whole machine** (`-n all`, or a count of at least the capacity) does not start either, since it would shut that work out for its whole run. Once no normal or interactive request waits, it is the head as before: it holds later batch work back, the held leases drain, and it starts by its limit plus the overrun of what passed it. Each look decides again, so the head comes and goes with the other work. On 2026-11-10 a batch, yieldable `-n all` measurement ranked at its arrival plus 1800 s became the head in front of normal lane checks that came later, and past its limit kept five slots idle behind one running check. Normal and interactive requests keep the head as before, also when they are yieldable.
6. A head whose reserved start has passed while leases with **no end estimate** (no run like them in the history) still hold its slots was promised by guesses that failed (fathers#160): their end is the fallback's and then the overrun's guess, and the projection slips with every look. Then a later request that fits the free slots also starts when its p90 run (its run type's p90, else the history's for its kind, else its expected run, else the fallback) ends by the head's start as now projected. A head still blocked so *reservation_timeout* seconds (1800; `order --reservation-timeout S`, `0`: never) past its reserved start gives way: it holds nobody back, keeps its reservation and its place, and is the head again once those leases end. Once it gave way (its entry's `head_dropped`), only leases granted before then let it give way again: what was granted since does not, so a stream of new work cannot keep it waiting; and while it gives way, a request with no run like it in the history is not admitted before it. A `reservation_timeout` other than its default saved in order.json makes a slotfather before it refuse
the file and fall back to the window order, as for the class, ageing and warn knobs (`slotfather order` says so). Its client's waiting line says `LABEL gave way: its reserved start passed 31m40s ago while leases with no end estimate hold its slots (A, B, C)`; queue.log says it once and EVENTS gets `request.head_dropped` with `blocked_by` (id, label, pid) and `late`; its entry keeps `head_dropped` (when) while it gives way. `status` adds `head LABEL blocked by leases A (pid N), B (pid M) with no end estimate; K slots idle` for such a head and tags one that gave way `gave-way-to=A,B`; `status --json` adds `blocked_by` (label, pid) and `idle_slots` to that head and `gave_way` to one that gave way, only there. A lease past a known estimate is no such lease: its end moves by the overrun rule, as before. On 2026-11-16 an `-n all` measurement, batch aged to interactive (rule 5 and Ageing: intended), was the head from 02:15 for two hours behind three 1-slot lane checks blocked on a cache lock (fathers#159), with about 20 requests, 1-slot `bun install` steps among them, waiting beside 5 idle slots.

Expected runs come from `history.jsonl` (its last megabyte, read only when a request fits behind a head and kept in `estimates.json` beside it until the history changes, so other processes, releases and `available` read the small file; a file another version wrote is worked out again): the median of the last 20 released runs of the closest earlier kind of request, trying in turn the same label and command kind (`stats`' kind: program and first argument, with a runner's `run` target, a shell's `-c` command and no `env VAR=…`), the same label family (the label up to its ticket or agent id: `lane`, `post-merge`) and kind, that family with a check list of about the same size (`verify.sh --checks` of 128 to 255 checks), the kind under any label, about that size under any label, the same label, and the same family. Reaped leases and requests that gave up are left out: a reaped lease's time runs to whenever a look noticed its holder had died (an orphan of a hung CI job kept its slot for 2800 s), and one that gave up never ran. This leans the estimates short for a kind whose runs are often killed after real work (a CI job cancelled or timed out late in its run): only its runs that finished count. A request like nothing before counts as running the *fallback* (3600 s), so with the default limit it passes a head only into spare slots. A held lease past its expected run is expected to run on for the *overrun* share (half) of what it has run so far, because a run that overran its kind tends to be a long one.

`available` and `advise` answer for a request of unknown run (the fallback) unless given the command: `slotfather available --label L -- COMMAND...`, `slotfather advise [--max N] --label L -- COMMAND...`; `advise` reports the run it expected as `run_estimate` (`null`: unknown).

**Settings.** `slotfather order` shows the order and its numbers; `slotfather order backfill|window`, `--warning-admits 1|0` (see Memory admission), `--load-gate X` (see CPU load admission), `--safety X` (at least 1), `--limit S` (0, the default: no limit), `--fallback S`, `--overrun X`, the classes' `--interactive S`, `--batch S` and `--yield-after S`, the ageing steps `--aging-batch S` and `--aging-normal S` the long-wait signal's `--warn-wait S` (see Ageing below), a blocked head's `--reservation-timeout S` (rule 6), and the idle thresholds `--idle-cpu C` and `--idle-after S` (see below); a time takes seconds or a unit, `90`, `90s`, `30m`, `1.5h`, save them for every client in `order.json` beside the queue, like `slots` saves capacity, and `slotfather order reset` restores the defaults. They take effect at the next look at the queue, also while it is busy. Every client's look grants for the whole queue, so a client's environment can only tighten them: `SLOTFATHER_QUEUE=window`, or a higher `SLOTFATHER_BACKFILL_SAFETY` or `_FALLBACK`, a lower `_OVERRUN` or a lower nonzero `_LIMIT`, a lower `SLOTFATHER_PRIORITY_INTERACTIVE` or `_BATCH` (classes move requests less), a higher `SLOTFATHER_YIELD_AFTER` or `0` (nobody is asked), a higher `SLOTFATHER_AGING_BATCH` or `_AGING_NORMAL` or `0` (classes move requests less); looser values are ignored. `SLOTFATHER_WARN_WAIT` decides nothing for other clients and sets this client's own long-wait signal either way. A saved file that cannot be read gives the window order. The class, ageing and warn knobs are written to `order.json` only when they differ from their defaults: a slotfather before them refuses a file with keys it does not know and falls back to the window order, and `slotfather order` says so when it saves one.

**When an estimate is wrong.** A request that runs longer than expected delays the head by the difference. The reservation bounds it: none passes that is expected to end after the reserved start, which never moves later, so beyond the leases it waited for, the head waits only for the overrun of what passed it, at least *safety* times its estimate. Before the reservation the head's start moved on with the held leases' overrun, more work was let through against the later start, and only the limit (then 2700 s) stopped it, by letting nothing through at all. An overestimate only keeps a request behind the head, as the window order did. The replays below with estimates halved, doubled and scattered (each one off by a random factor, e^N(0,1)) keep the longest wait of large requests at the current order's.

**Mixed versions.** A slotfather before ageing reads past `reserved`, `aged`, `reprioritized` and `reprioritized_at` on entries, and keeps its own head limit (2700 s): `order.json` holds `limit` only when it is not 0, so an older client reading a file without it keeps that bound, the only one it has. A file saved before this version holds `"limit": 2700` and keeps it until `slotfather order --limit 0`. Every client keeps the head's reservation by the shared settings, whatever its environment tightens (`SLOTFATHER_QUEUE=window`, a longer ageing step), so such a client neither drops nor resets it; a lease that yields drops any reservation an older client granted it with. A lease back in the queue after a yield keeps its pin just behind the waiter it yielded to, also when that waiter came before the head; it then starts ahead of the head with the rest of its run, as before. its looks rank by the class a request asked (or the one `reprioritize` set), without ageing or reservations, so until every client is updated a look of either version may start what its own order allows. Queue entries, `history.jsonl` and every output (`status`, `available`, `advise`, `slots`, `history`, the lease variables and nesting) are unchanged, so old and new clients share one queue. An older client grants by its own order whenever it looks, so until every client is updated the queue admits what either order allows: a new client's look starts a short request an old one would hold back, and an old client's look keeps today's behaviour for what the new order would refuse. Straylight's vendored `tools/slotfather` predates the history, so its runs are not in the estimates until it uses this one.

**Alternative current policy.** `slotfather order window` uses arrival order and the
overtaking window without priority offsets or yield requests. `--yield-after 0`
disables cooperative yield requests while keeping the backfill policy.

### Priority

`run --priority interactive|normal|batch` (library: `acquire(..., priority="interactive")`)
sets the request's priority. **interactive** is work a person or agent is waiting
on, such as a focused test. **batch** is unattended work or measurements;
`-n all` does not set priority by itself. Omitted priority is **normal**.
Priority and ticket use their own named options, not metadata.

The priority moves where a waiting request stands in the order, by a fixed offset: an interactive waiting request queues as if it came *interactive* seconds (1800) earlier, a batch one as if it came *batch* seconds (1800) later. Ageing (below) moves a waiting request up a class as it waits, so a batch request is served as normal after 30 minutes and as interactive after 90, each time at its own arrival. The window order (`slotfather order window`) has no classes.

Apart from rule 5 above, priority changes only the order in which `plan()` takes the waiting requests; the window, the head and its reservation then work as before on that order, and the window and the limit count from when a request really queued. The head is the first waiting request in priority order that is past its window and does not fit; from then on, unless it is still served as batch (rule 5), the requests that came after it are behind it whatever their class (rule 3), so only requests that came before it can rank ahead of it, and they do only by ageing or `reprioritize`. The bound: a head starts once the leases held when it became the head end, plus the overrun of what passed it; a batch request becomes a possible head once it has aged to normal (rule 5: until then, while normal or interactive requests keep coming and waiting, it is no head, and before ageing a batch `-n all` measurement waited until they stopped, six hours on 2026-11-11). The replay tests have these traces. An interactive request that does not fit becomes the head in its turn and gets the head's reservation. A lease that yielded and does not fit becomes a head too; its limit counts from when it yielded.

### Ageing

A waiting request moves up one priority after waiting *aging_batch* seconds as batch (1800: its served priority becomes normal) and *aging_normal* more as normal (3600: then interactive); a normal request becomes interactive after *aging_normal*. `0` stops it at that priority. An aged request keeps its arrival: it ranks as a request of its served priority that came when it came, so it is ahead of every later request of that priority, and a batch request reaches interactive after 90 minutes at most, from when it queued. Ageing moves a request only up, and only while it waits: a held lease keeps its priority, and one back in the queue after a yield ages from when it yielded. Queue ordering, rule 5 (an aged batch request is served as normal and no longer defers), and yield asks (a request aged to interactive asks) all read the served priority; the exception is the `2.5 × G × cores` interactive CPU load fast-path (see CPU load admission), which checks the requested or reprioritized priority rather than the served priority. `grant()` writes the served priority a request was granted at as `aged` on its entry; the history line keeps `priority`, the priority asked, and adds `aged`.

`slotfather reprioritize PID|LABEL interactive|normal|batch` moves one request (a label must name exactly one, or one waiting request) to another class without losing its place: its `since` stays, so it ranks as a request of the new class that came when it came; its ageing starts again from the change (`reprioritized_at` on the entry), so a request moved down stays there for the new class's steps. Only its owner may (the uid of its holder); the entry keeps the class it asked first as `reprioritized`, queue.log records `reprioritized LABEL (pid N) from A to B` (EVENTS shows it), the history line adds `reprioritized`, and the queue grants at once. Queueing the request again instead gives it a new arrival: on 2026-11-11 the Safari run lost six hours of seniority that way, twice.

**Long waits.** A request that has waited *warn_wait* seconds (1800; `0`: never) says so on its client's stderr and again every 15 minutes: `slot: LABEL (pid N, CLASS) waiting 45m00s behind 3 earlier requests and 8 running leases: est. start 18:40; reprioritize with: slotfather reprioritize N interactive` (no hint once it is interactive). Each such line also goes to queue.log as `waiting long: ...`, which EVENTS shows, and `status` flags the request with `long-wait=45m00s` (`status --json`: `long_wait`, `waited`).

**Expected starts.** `status` gives every waiting request `est-start=` (UTC), and `status --json` `est_start`: when the queue is expected to start it if nothing more comes. `schedule.forecast()` plays the queue forward with the same `plan()`: each held lease ends at its expected end (overrun counted), each grant runs its expected run, the head keeps its reservation, and requests age as they wait; the expected-peak budget counts; memory pressure, yields and give-ups are left out, except that a request memory holds back now has no expected start. `?` (`null`) where it cannot tell: slots held in an earlier queue. `status` also shows the class a request is served in (`priority=`, `aged-from=`, `reprioritized-from=`; JSON `effective_priority`, `aged`, `reprioritized`) and marks the head with its reserved start (`head reserved=`; JSON `head`, `reserved`).

#### Example

Eight slots; seven held by lane checks expected to end between 18:05 and 18:20, one free. At 17:00 a Safari profile run asks for `-n all` as batch, and interactive tests keep coming, one a minute: half of them run 20 s, half 5 minutes.

- 17:00 to 17:30: batch, it lets the tests go first (rule 5); each starts in the free slot or as a check ends.
- 17:30: it has aged to normal, ranks at its arrival, 17:00, ahead of every test that came after it, and is past its window: it is the head. The checks then running are expected to end by 17:34, its reserved start.
- 17:30 to 17:34: a 20 s test passes (3 × 20 s ends before 17:34); a 5-minute test waits behind it (3 × 5 min does not). A test that comes now is no longer ranked ahead of it, though interactive.
- One check runs on to 17:38: the reservation stays 17:34, so from 17:34 on nothing passes, and the run starts at 17:38, when the check ends. Before ageing and reservations it started only once the tests stopped coming.

### Memory admission

`grant()` lets the requests `plan()` starts through the resource gate inside `schedule.Admission` (`Admission.plan_grants()`, reading `platform.memory_level()` lazily via `schedule.Host`), one look at a time:

- **normal**: every request the order starts, starts.
- **warning** (macOS `kern.memorystatus_vm_pressure_level` 2, `kern.memorystatus_level` < 25%, or `vm.swapusage` used >= 50% of physical RAM; Linux PSI `some avg10` at `SLOTFATHER_MAX_PSI_SOME`, default 10%): beside running leases only a 1-slot request starts (or `-n 1-MAX` clamped to 1), and only one lease at a time: a request starts when no running lease was granted while memory was not normal (its entry carries `pressed`). A second 1-slot request waits until that lease releases, or until the level is normal again. Requests of 2 or more slots and `-n all` wait; a 1-slot request behind one of them may start first. Even on an idle machine, a ranged `-n MIN-MAX` request clamps to `max(MIN, min(count, 2))`, and `advise` caps `jobs` to at most 2.
- **short** (macOS level 4, free memory < 15%, swap used >= 65% of RAM, or level >= 2 with swap used >= 50% of RAM; free swap under `SLOTFATHER_MIN_FREE_SWAP_MB` where it counts; and on Linux PSI `full avg10` at `SLOTFATHER_MAX_PSI_FULL` (5%), `MemAvailable` or the cgroup's headroom under `SLOTFATHER_MIN_AVAILABLE_MB`): nothing starts beside running leases, and `advise` caps `jobs` to 1.
- **hysteresis** (fathers#277): `grant()` persists the active memory-pressure latch in `memory_hold.json` under the queue lock (read-only in `status` and `advise`, expiring after 300 s if stale). Recovery requires clearing the deadband (`vm_pressure_level == 1`, free memory >= 30%, swap used < 40% of RAM; stepping down from `short` to `warning` requires free memory >= 20%, swap used < 55% of RAM, and—while `vm_pressure_level >= 2`—swap used < 40% of RAM or `vm_pressure_level == 1`).
- An idle machine (no slot held) starts its first request whatever the level (clamping ranged `-n MIN-MAX` to `max(MIN, 1)` under `short` and `max(MIN, min(count, 2))` under `warning`); granted under warning or worse, it is the one lease of a warning.

`slotfather order --warning-admits 0` saves the rule before it: a warning stops like critical. The default is 1; it is written to `order.json` only when 0 (older clients refuse keys they do not know), and `SLOTFATHER_WARNING_ADMITS=0` turns it off for one client's looks. `pressed` stays on a lease until it releases: a lease granted under one warning still counts if the level goes back to warning while it runs; a lease granted while memory is normal never counts. A request memory holds back says why on its client's stderr (`slot: LABEL waits for 1 slot(s): memory pressure warning: one 1-slot lease at a time`), in `status` (`memory-wait="..."`), `status --json` (`memory_wait`, else `null`) and its long-wait line; its expected start is `?` (`null`), since no forecast knows when memory recovers. While memory holds a request back no yield is asked. A lease that yields drops `pressed`; its next grant decides again. A request the gate holds back keeps the head's reservation if it is the head. The dashboard's admission follows the rule (one slot under warning, none beside a pressed lease). A slotfather before this rule reads past `pressed` and stops at a warning, so until every client is updated a warning admits what the newer looks allow; an older client's grant on an idle machine under warning writes no `pressed`, so a newer look may start one more 1-slot lease beside it.

### CPU load admission

`grant()` also holds requests back under sustained CPU load (fathers#184; enforced inside `schedule.Admission`), whatever the free slots. The load is `min(load1, load5)`, so a short burst does not count,
and the unleased load is that less the held slots' share of the cores (`held × cores / slots`), as `advise` counts
it. With `load_gate` *G* (default 1):

- an idle machine (no slot held) starts its first request whatever the load, so work always makes progress;
- beside running leases, `normal`, `batch`, and multi-slot or `-n all` requests wait while the unleased load is at
  least *G* × cores, or the load itself is at least 1.5 × *G* × cores (leases that run more threads than their slots
  saturate the machine too). Requests start again on the first look after the load drops under both;
- beside running leases, an explicitly `interactive` 1-slot request (or `-n 1-MAX` clamped to 1 slot, not `-n all`)
  may still start when slots are free and memory/group guards allow it, up to an upper load ceiling of
  2.5 × *G* × cores (`LOAD_INTERACTIVE_PEAK`). Aged `normal`/`batch` requests keep the normal load gate.

On the 12-core Mac's telemetry (fathers#184: 30,512 intervals over 15 days) an unleased load of at least the cores
came with a median real CPU use of 98.9%, and under 50% in 1.1% of the samples. `slotfather order --load-gate X`
saves another multiple (`0` turns the gate off); it is written to `order.json` only when not 1, and
`SLOTFATHER_LOAD_GATE` lowers it for one client's looks. A request the load holds back says why on its client's
stderr (`slot: LABEL waits for 1 slot(s): CPU load 25.0: 22.0 unleased is at or above 12 cores`), in `status`
(`load-wait="..."`), `status --json` (`load_wait`, else `null`) and its long-wait line; its expected start is `?`
(`null`), and no yield is asked. The dashboard's admission is 0 beside running leases while the gate holds, and its
block says why (`load_block`); `advise` reports `load_block` when other leases hold slots (`null` on an idle machine), without shrinking its job count.
Likewise for the expected-peak memory budget (`memory_share` of the memory, fathers#9, optionally capped by
`slotfather order --memory-budget-mb MB` / `SLOTFATHER_MEMORY_BUDGET_MB`, fathers#251): the dashboard's admission is 0
beside running leases whose expected peak memory and a new request's exceed it, its block says why
(`memory_budget_block`), and so does `advise` for the request it is asked about (fathers#206), along with effective
`memory_gib`, `gib_per_slot` (`gib_per_slot_source`: `"configured"` or `"derived"`), `recommended_gib_per_slot`,
`memory_budget_mb`, and `memory_expected_mb` even in `fixed` capacity mode on macOS.
A waiting request whose slots are free but whose expected peak is not takes its turn like one short of slots
(fathers#323): smaller requests pass it within the overtaking window; after it, it is the head, its start is reserved for
when the running leases' expected ends free its memory, and a later request passes only if it ends before then or takes
slots and memory the head will not need. A request above the whole budget is promised an idle machine the same way.
A request that memory pressure or CPU load holds back takes no slots or memory from those behind it and is not the head,
so under a warning a 1-slot request starts past a larger one that must wait. A lease is asked to yield only when the
budget would let the waiting request start in its place.
`SLOTFATHER_LOADAVG` replaces the host's load averages for tests. A Slotfather before this rule grants regardless
of the load, so until every client is updated an older client's look may start a request the newer ones hold back.

### Per-group concurrency caps

`slotfather order --group-cap GROUP=N` (and `SLOTFATHER_GROUP_CAPS=GROUP=N`, tightening only; fathers#251) caps how
many leases belonging to `GROUP` may run concurrently across the machine (`N >= 1`; `GROUP=off` or `GROUP=0` removes
the cap). A lease's groups come from explicit `meta` tags (`group`, `suite`, `kind`) and built-in `browser` detection
on `label`/`meta` (`browser`, `control`, `story checks`, `playwright`) and explicit `playwright` / `story-checks`
commands on `cmd`. When a group is at its cap, excess matching waiters wait without holding back non-matching work
(including batch work and yield requests), with `group-wait="..."` in `status`, `group_wait` and `group_caps` in
`status --json`, a `group caps` status row in `settings --json`, and `group_cap_block` in `advise`. An older client
that does not know `group_caps` rejects the unknown key in `order.json`, falls back to window order, and grants
without per-group caps until updated.

### Core-weighted requests

A slot is a share of the cores (`cores / slots`), and a request asks for the slots its work needs: a browser check
that runs three engines uses 3–6 cores, which one slot of a 12-core, 8-slot machine (1.5 cores) does not hold, and
eight such one-slot leases keep the load at three or four times the cores (fathers#148). Admission is unchanged:
the load gate above still holds grants at the same multiple of the cores. What changes is the slot count a request
asks for:

- `run --cores C` takes the slots that hold *C* cores, `ceil(C / (cores / slots))`, at least one and at most the
  capacity: `--cores 6` is 4 slots at 1.5 cores per slot, 2 at 3. It replaces `-n` (both together are refused);
  `SLOTFATHER_SLOTS` and `SLOTFATHER_LEASE_CORES` follow the slots it took.
- `run --cores auto` takes the slots that hold the median cores its label family's last 20 measured runs used
  (CPU seconds over wall seconds, as the history records them; at least 5 runs), else a built-in calibrated CPU
  profile for known multi-core command invocations (`test:storybook` ~5.0 cores, `typecheck` ~4.0 cores,
  `check:consumer` ~4.0 cores, `lane-check` / `lanefather check` ~1.2 cores; clamped to machine capacity; fathers#306),
  else one slot, and says so on stderr unless `--quiet` / `SLOTFATHER_QUIET=1` is set.
- Plain `slotfather run` (when neither `-n` nor `--cores` is passed) uses the same weight lookup (`runtype.weight()`):
  measured history when at least 5 runs exist, else the built-in calibrated profile for matching command invocations,
  else one slot. Explicit `-n N` and `--cores C` always take precedence.
- Whatever it asked for, `run` warns once it holds its slots when the family's median use (or calibrated profile when
  history has fewer than 5 runs) was at least 1.5 times the cores those slots hold and more slots would hold it:
  `slot: warning: browser requests used a median 6.0 cores (p90 7.2) over their last 12 runs; 1 slot holds 3 cores, 2
  would hold that use (-n 2, or --cores auto)`. The opposite hint, for a request far above its use, is in
  [statistics](statistics.md) (asks against use).
- `advise` reports the weighted slot count as `weight` (see [api](api.md), core weight), for `--cores C` or, by
  default, the family's measured use; `jobs` is unchanged.
- `status` tags a held lease whose holder last measured its tree at 1.5 times its slots' cores or more:
  `over-cores=6.1/3` (cores used now / cores held). `history` marks such a finished lease `used 6.0 cores > 3 held`
  (or `used 2.5 cores (peak 6.0 > 3 held)` for a multi-second burst), and `stats` lists such families under "asks far
  below use" and counts qualifying runs under `over-cores runs:` (`--json`: `cores_peak`, `over_cores_runs`).
- At lease release, when a non-session, partial-capacity lease exceeded 1.5 times its slots' cores (`CORES_OVER * held`)
  for at least 2 samples and 5 s (or averaged at least that over 5 s or more), Slotfather prints a warning on stderr
  (`slot: warning: ...; cap concurrency to $SLOTFATHER_LEASE_CORES`) and records `over-cores:` in `queue.log` and a
  `lease.over_cores` (`level: "warn"`) event in `events.jsonl` (fathers#260). Single-sample blips, `-n all`, 1-slot
  capacities, sessions, and nested/bypass runs stay silent.

An all-slot request and a session ask for the machine rather than for cores and are left out. A family is the label
without its ticket or agent id, so `browser-17` and `browser-18` weigh together; the library's `acquire()` and
`-n N` callers ask what they asked before.

#### Advisory caller contract

Slotfather is **advisory**: it does not enforce cgroups or OS CPU caps on running process trees, and the CPU load gate
(`1.5 × cores`) holds back *new* admissions rather than throttling running leases. Slotfather intentionally does not
auto-export tool-specific concurrency variables (`CARGO_BUILD_JOBS`, `RAYON_NUM_THREADS`, `GOMAXPROCS`) or auto-demote
leases with `nice` / `taskpolicy -b` (which pins Apple Silicon builds to efficiency cores). Callers stay within their
budget by:

- Reading `SLOTFATHER_LEASE_CORES` (`max(1, floor(min(count, total) * cores / total))`), exported alongside
  `SLOTFATHER_LEASE`, `SLOTFATHER_SLOTS` (`SLOTFATHER_COUNT`), and `SLOTFATHER_YIELD`. `SLOTFATHER_CORES` is the
  host core-count override, **not** the lease budget.
- Dividing `SLOTFATHER_LEASE_CORES` across parallel jobs (`max(1, SLOTFATHER_LEASE_CORES // jobs)`) when setting
  `CARGO_BUILD_JOBS`, `RAYON_NUM_THREADS`, `NEXTEST_TEST_THREADS`, `--maxWorkers`, or `make -j`.
- Wrapping heavy builds and compiler invocations in `slotfather run` so they do not contribute to unleased
  `outside_cpu`.
- Opting into `SLOTFATHER_POLICY=background` when OS background QoS (`taskpolicy -b nice -n 10`) is wanted.

### Idle leases

A running lease is **idle** (#12) when its command's process tree has used less than `idle_cpu` cores (0.1 by default) for `idle_after` seconds (300) or more, with no process starting or ending in between: a build that spawns short compiler processes is never idle, and neither is a short pause for the network, a disk or a browser. The holder measures its own tree each time it samples it (the same samples as the history's usage), counting each process's own CPU and that of the children it reaped, so workers started and gone between two samples count, and records since when it has been low in `<entry>.idle` beside its queue entry, with an expiry by its own sampling interval; a lower `idle_cpu` than a run was built under starts that run again; every reader applies `idle_after` to that record, so the dashboard, `status` (`idle=23m`), `status --json` (`idle_since`) and the yield ask share one definition. A record past its expiry (three of its holder's longest sampling intervals, at least 30 s) says nothing, and older holders write none: their leases are never idle. While a request waits that the slots of an idle lease would start, a look asks that lease to yield through the same yield request as polite preemption, when it is `yieldable` and was asked fewer than YIELDS_MAX times; a lease that cannot yield is only marked. The scheduler never stops or kills an owner. Holders and readers decide idle by the saved settings alone, as every look decides yield requests, so that clients agree; `SLOTFATHER_IDLE_CPU` (lower) and `SLOTFATHER_IDLE_AFTER` (higher) only change what this client's `slotfather order` and Settings report as effective. Like the class knobs, they are written to `order.json` only when they differ from their defaults.

### Polite preemption

A holder that opted in (`run --yieldable`, `acquire(..., yieldable=True)`) can be asked to give its slots back for a while; it is never stopped, killed or signalled, and a holder that did not opt in is never asked. An **interactive** waiting request asks when it has waited *yield_after* seconds (120), does not fit, and by the held leases' expected ends would not get its slots within another *yield_after*. It asks only yieldable holders of a lower priority that have held their slots *yield_after* seconds since their last grant and have yielded fewer than two times; only as many as it needs (first those already asked, then batch before normal, then the one expected to run longest); and only when the queue would then start it, with the asked holders back among the waiting requests. Every look decides again: a request no longer needed (the waiting request started or left) is withdrawn.

The waiting request's own client may ask later or never (`SLOTFATHER_YIELD_AFTER`); that rides on its queue entry as `yield_after`, and every client's look decides yield requests by the saved settings and those entries alone, so clients with different environments do not write and withdraw each other's requests. A holder asked to yield checks once more that the waiting request would then start, and keeps its slots when it would not. The yield request is a file beside the holder's queue entry, `<entry>.yield`, whose path the lease's command gets in `SLOTFATHER_YIELD`; it holds `{"by", "label", "priority", "count", "at"}` of the waiting request that asked. `slotfather yield` from inside the lease (the library's `lease.yield_slots()`) yields if asked and the waiting request still waits: the lease goes back to the queue (the same entry and holder, state `waiting`) just behind that waiting request, pinned there whatever its priority (it is half done and holds its memory), the queue grants at once so the waiting request starts, and the command returns when the lease is granted again with its slots. Without a yield request it returns at once, saying `no yield requested`; it exits 0 either way. A nested `slotfather run` under a yielded lease waits until the lease is back. `status` shows `yieldable`, `asked-to-yield-for=LABEL` and `yielded=N`; `status --json` adds `priority`, `yieldable`, `yields`, `yield_asked` (the request or `null`) and `position` (a waiting request's place in the order the queue serves); the dashboard's details panel shows the request; `queue.log` records asks, withdrawals and yields. The history line of a lease that yielded carries `yields` and `yielded` (seconds back in the queue); its wait and run count from its first grant, and `stats` leaves the yielded time out of cores per slot.

#### What a client implements to be preemptible

Straylight's `tools/verify.py` and `tools/heavy.py` and Sid-Kit's `scripts/heavy.sh` and `scripts/verify.mjs` are the intended clients; they are not changed here.

1. **Opt in when taking the lease**: `slotfather run --yieldable --priority batch ... -- COMMAND` (Sid-Kit's `heavy.sh`), or, for a client that holds its lease in-process (Straylight's `verify.py` through `tools/slot_lease.py`), `acquire(count, label, command, yieldable=True, priority="batch", meta={...})`.
2. **Look for a request between steps**, whenever a step ends and none of the lease's own work runs: Straylight between checks, Sid-Kit between `verify.mjs` steps. The look is one `stat`: `[ -e "$SLOTFATHER_YIELD" ]` in a shell, `os.path.exists(os.environ.get("SLOTFATHER_YIELD", ""))` in Python, `lease.yield_requested()` in-process. With parallel jobs (`--jobs N`), stop starting new steps once a request is seen and let the running ones finish first.
3. **Yield**: run `slotfather yield` (in-process `lease.yield_slots()`); it blocks while the lease is back in the queue. Then go on with the next step, with the same slots. Nothing has to be undone: a yield happens between steps. **If `slotfather yield` exits non-zero** (in-process: raises `SlotError`), the lease is gone (its holder was reaped, the queue removed) or the command did not run inside it: stop, and do not run further steps unleased. Exit 0 means the lease is held, whether or not it yielded.
4. **Never** yield in the middle of a step or a measurement (a measurement does not opt in), never kill or signal a process to make room, and do not start new work under the lease while yielding.

A client may ignore a request: the waiting request then waits as it would have, and the request is withdrawn once it is no longer needed.

**Mixed versions.** A slotfather before classes (`3e3a621` and earlier, Straylight's vendored copy) ignores them and the requests: its looks grant in arrival order, so until every client runs this version a waiting request may start as either order allows. It lists a yielded lease as a waiting request and may grant it again before the waiting request it yielded to; `slotfather yield` then returns as usual. Since the yield itself grants at once, the waiting request normally starts before an older client looks.

See [architecture](architecture.md#scheduling-design-decisions) for the replay methodology and why these defaults were chosen.
