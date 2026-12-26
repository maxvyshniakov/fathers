# Spawnfather Changelog

Versions and release rules: [docs/agents/publishing.md](docs/agents/publishing.md#changelog-and-versions).

## Unreleased

### Added

- `spawnfather sweep` also reports unowned processes in T3 Code's worktrees (`$T3_WORKTREES_DIR`, else
  `$T3_HOME/worktrees` or `~/.t3/worktrees`): a browser or server left behind there is listed, and the sweep never
  stops it, even when its Claude Code session is gone (fathers#325). `T3 Code (Nightly).app` counts as T3 Code: what
  runs below it is left out of the report and never stopped as unowned.
- Antigravity and T3 Code session ownership: `spawnfather` now detects Antigravity (`ANTIGRAVITY_CONVERSATION_ID`,
  `ANTIGRAVITY_SESSION_ID`, `ANTIGRAVITY_AGENT` -> `kind = "antigravity"`) and T3 Code (`T3CODE_THREAD_ID`,
  `T3_THREAD_ID`, `T3_CODE_THREAD_ID`, `T3_SESSION_ID`, `T3_ACP_MCP_ENDPOINT` -> `kind = "t3"`) sessions, preferring
  the most specific session ID when both are present, recording the nearest live agent/launcher ancestor PID and start
  time (skipping transient tool-call shells), and reaping owned entries cleanly on `spawnfather sweep` once that
  session ancestor exits.
- `spawnfather gc [--dry-run] [--json] [--t3-root PATH] [--repo PATH]... [--idle DUR]` collects stale merged, clean,
  idle worktrees under `~/.t3/worktrees` (overridable via `$T3_WORKTREES_DIR` or `--t3-root`) and `.claude/worktrees/`
  inside given or discovered repositories completely standalone without Lanefather installed, preserving multi-repo
  `t3-<id>/` sibling unit safety and respecting active Lanefather lanes whenever present.
- `spawnfather reap --worktree` now accepts `--allow-integration` (advertised as `"allow-integration"` under
  `lifetimes.reap` in `capabilities --json`), lifting only the checked-out `integrate/*` integrity guard for an
  explicit `--worktree` reap while keeping the `integrate/*` branch ref intact (fathers#312).
  `--allow-integration` is refused with any selector other than `--worktree`.
- `spawnfather sweep` collects an unowned `integrate/*` worktree again: clean, merged, quiet for 7 days and with
  Lanefather's landing lock free, through the same guarded removal, always leaving the `integrate/*` branch in place
  (fathers#312).
- `spawnfather sweep` deletes a local branch that no worktree has once its tip is a strict ancestor of `origin/dev`,
  `origin/main` or `origin/master` as fetched and it has not moved for 24 hours (`worktrees.branches` in the report,
  a `resource.stopped` event with `kind: "branch"`). Never `dev`, `main`, `master`, an `integrate/*` branch, a branch
  that origin still has, one a rebase or bisect will return to, or one merged only by a squash or a rebase; the
  deletion is `git update-ref --no-deref -d refs/heads/BRANCH SHA`, so a branch that moved meanwhile stays.
- `spawnfather sweep` and `spawnfather gc` remove a T3 Code thread folder (`<T3 root>/<project>/t3-<id>/`) once it is
  empty: right after its last worktree went, and any that held nothing but at most a `.DS_Store` for an hour
  (`worktrees.thread_dirs` in the sweep's report, `thread_dirs` in gc's). Only `rmdir`: a folder holding anything else
  stays.
- `list --json` and `status --json` rows now include `started` (leader UTC epoch seconds, or `null` for `starting` /
  `resource` entries), `group` (whether the entry owns its process group), and `daemons` (`[{"pid", "started"}]` for
  verified detached `agent-browser` daemons, including `.pid`-backed daemons discovered in memory via cached session
  lookup without `lsof` or disk writes) so Slotfather can match ownership without approximating start bounds
  (fathers#281).
- `install.py` now smoke-checks every staged release (`--version` and `capabilities --json`) before switching `current`
  or launchers, rolls back both `current` and command wrappers atomically if activation fails, cleans up broken staged
  releases and stale `.pending-*` directories, and includes `CHANGELOG.md` in its clean-checkout check (fathers#268).
- Foreground `agent-browser` daemons are now owned automatically by the calling agent session (fathers#276).
  `install.py --mastack` adds `"agent-browser"` to the `PreToolUse` observer's `contains` list, and `spawnfather hook`
  parses foreground `agent-browser` calls without blocking, adopting newly started daemons under an `auto: "browser"`
  entry with `keep: "session"`, `browser_session`, and label `[agent-browser <session>]` shown in `spawnfather list`
  and `list --json`. Subsequent active commands naming the same session refresh its idle TTL (`own.browser_ttl`, 30 m
  by default); `SessionEnd` or idle-TTL expiry reaps the daemon by running `agent-browser --session <name> close` first
  and then signalling any remaining verified group/descendant processes. Human-started daemons (pre-existing before
  `PreToolUse` or reusing a session name after the agent daemon exited) are never touched.
- The sweep stops what a Claude Code session that has ended left behind (fathers#168). A process in a scratchpad or
  worktree that no entry owns, which launchd adopted after its shell exited, is stopped with its tree once two things
  are certain: its environment names the session it came from (`CLAUDE_CODE_SESSION_ID`, read with `ps -E` on macOS
  and from `/proc` on Linux), and that session is gone (its `SessionEnd` was recorded, or its own process is gone by
  pid and start time, and Claude Code's session registry names it with no running process). Anything less stays
  report-only, and the report says why. Nothing inside a Slotfather lease or held by an active entry is ever
  stopped, nor anything while Slotfather's leases cannot be read, nor an agent-browser daemon. `sweep --json` lists
  the stops in `stopped_unowned`, each with an `unowned.reaped` event; `sweep --dry-run` shows them as `would-stop`.
  The `SessionEnd` hook now also records the session's end.
- A lane can own its worktree and folders (fathers#171). `spawnfather own-resource --owner lane:PROJECT/ID --kind
  worktree|dir --id PATH` owns a lane's worktree, scratch or build directory with no TTL: neither the sweep nor an
  owner's end removes it, only `spawnfather reap --owner lane:PROJECT/ID`, a person's reap, or the folder going away.
  Owning it again for the same lane succeeds; two projects with the same lane id never cross. The new `dir` kind
  refuses `/`, the home folder, Spawnfather's state, symbolic links and any folder holding a Git repository or
  worktree.
- `reap` takes the requester's evidence for worktrees and folders: `--base REF` (work merged into a branch that is
  not promoted yet), `--disposable PATTERN` (ignored files that may go), `--override REASON` (lifts the guards about
  the work, never the ones that protect other work or Spawnfather itself; the stop event records the reason and what
  it lifted) and `--stop-inside` (first stops the leftover processes working inside, never a terminal's, an agent
  session's or anything below a live session). `reap --worktree PATH` removes a worktree no one owns through the
  same guards. `hand --owner lane:A --kind worktree --to lane:B` hands a lane's worktree to its fix lane.
  `capabilities --json` names this contract as `lifetimes`.
- `spawnfather reap --pid PID --started EPOCH --cmd CMD [--tree] --reason TEXT` stops a process no entry owns by
  the identity its caller read: its pid, the second it started and its command, all checked again before a signal
  (fathers#171). No sweep of Spawnfather's need have listed it; the rules of `reap --pid --force` still apply, and a
  pid that now runs another process, or none, is reported `gone`. Slotfather's `sweep --live` stops its leftovers
  through it. `--tree` takes the process's descendants too.
- `status --json` and `list --json` rows name the owner's kind (`owner_kind`) and a lane owner's project
  (`lane_project`), so a dashboard joins a lane's worktrees and folders to the right lane.

- A subagent's background Bash commands are owned on their own (fathers#166). `install.py --mastack` registers,
  through Mastack's lifecycle rewriters, `junkfather hook` for `run_in_background` Bash calls, with the permission
  rule `Bash(<bin>/junkfather background:*)` for the one line it puts before the agent's command; that line adopts
  the call's shell and leaves a watcher on it. The agent's command, its output and its exit status stay as they
  were. A subagent's call has a TTL set by `own.background_ttl` (2 h by default). A main-session call has no TTL.
  Both are cleaned up when the session ends. What the command `exec`s or leaves behind (`sleep 600 &`)
  is still its own. Only a call that is one explicit `junkfather own`, `own-resource` or `adopt` is left alone;
  `junkfather list; until ...; done` is owned. `list` and `status` show the owning subagent, and their rows gain
  `agent_type`, `auto` and `no_ttl`. On macOS `--mastack` also loads the sweep agent, as `--launchd` does.
- Reaping an adopted entry leaves out what another entry holds more firmly: an attached `junkfather own --keep-for
  session` run in an adopted shell keeps running, and a process adopted inside it is reaped by its own entry.
- junkfather owns resources that outlive the command that made them. `junkfather own --kind KIND -- CMD` runs CMD
  and owns the simulator, container, `tailscale serve` route or Safari Technology Preview instance it made (kinds
  `simulator`, `docker`, `tailscale-serve`, `safari-tp`); `junkfather own-resource --kind KIND --id ID` owns one that
  runs, and `--kind command --alive CMD --stop CMD` covers anything else. Their owner's end, their TTL and `reap`
  stop them through the kind's own command (`simctl shutdown`, `docker stop`, that serve route `off`, the app's
  quit), and the hourly sweep reports booted simulators, running containers and serve routes no one owns, without
  stopping them.
- `junkfather changelog --json [--since VERSION]` gives the installed release's changelog entries, newest first, for
  Godfather's what's new; the Unreleased ones come first, with no version and the installed commit, because an
  install from main is what they describe.
- `junkfather status`, `capabilities` and `changelog` print for people when run without `--json`: the `list` table
  with the unowned processes and the last sweep's time, one line of capabilities, the changelog by release. With
  `--json` they print what they always did.

- `junkfather settings` shows and changes three settings through Godfather's settings contract: the default TTL of
  `own`, `own-resource` and `adopt` (`own.default_ttl`), the sweep agent's interval (`sweep.interval`, applied when
  the agent is reinstalled) and the grace between SIGTERM and SIGKILL (`reap.grace`). `check`, `set` and `reset`
  take `--json` and `--revision`; a stale revision exits 3 and a read-only row exits 5. The command-line flags still
  win, and `capabilities --json` lists `settings` in its dashboard block.

- The hourly sweep says whose processes the busy cores belong to: a junkfather entry, a Slotfather lease (from
  `slotfather status --json`, left out with a note when Slotfather is missing), an agent session, or nobody, with
  the 10 busiest unattributed process trees. It stops nothing; the report is `cpu` in `sweep.json` and in
  `status --json`, whose version is now 2 (`capabilities --json` lists `versions: [2]`).
- The sweep removes agent-browser's session leftovers in `~/.agent-browser`: a session's files once its daemon and
  the pid in its name are gone and nothing changed for a day (downloaded browsers and saved sessions stay).
  `sweep --dry-run` lists them, and the report gives files and bytes.
- An agent-browser daemon that launchd adopted now belongs to the entry whose process started its session: it joins
  the entry's new `daemons` field and is reaped with it. One a Slotfather lease started counts for that lease in the
  CPU report, and one nobody owns that idled for an hour is reported, never stopped.
- Git worktrees are a resource kind: `junkfather own --kind worktree -- git worktree add ...` or `own-resource
  --kind worktree --id PATH` owns one, and its owner's end, its TTL or `reap` removes it with `git worktree remove`
  (and its branch when that branch's content is in the base), only when it is clean, merged by content, holds no
  ignored file beyond build output, no nested repository and no process; otherwise the stop fails and says why.
- The hourly sweep removes unowned worktrees of the repositories in the home folder that pass the same guards and
  were idle for a day, reports the others with branch, age and size in `unowned_resources`, and prunes worktree
  entries whose folder is gone. Worktrees of live Lanefather lanes are left to Lanefather.

### Changed

- `spawnfather reap --stop-inside` now scopes its follow-up `lsof` working-directory check to the candidate PIDs
  already identified before stopping (and always includes the current PID so empty matches stay fail-closed only on
  real `lsof` errors), avoiding redundant host-wide `lsof` scans (fathers#288).
- `spawnfather --help` now uses the shared compact, grouped layout (`own & manage`, `inspect & maintain`,
  `meta & hooks`, ≤ 80 columns), removing the duplicated inline cheatsheet in favour of `<command> --help`.
- Junkfather is now Spawnfather (fathers#170): the command is `spawnfather`, its state directory is
  `~/.local/state/spawnfather` (`$SPAWNFATHER_STATE`; legacy `$JUNKFATHER_*` environment variables still work), its
  releases live under `~/.local/share/spawnfather`, its hourly launchd agent is `com.spawnfather.sweep`, and its
  dashboard tag is `spwn`. Installing Spawnfather migrates an existing Junkfather state and settings directory in
  place behind a symbolic link, retires `com.junkfather.sweep`, updates Mastack and Claude Code hook entries while
  keeping the background rewriter off unless it was already enabled, and installs a forwarding `junkfather` wrapper
  that notes the rename on stderr and passes arguments and exit codes through unchanged.
- The minimum supported Python version is now 3.11 (fathers#218).
- The command line follows the CLI convention every tool shares (docs/cli.md, fathers#153). A refusal is one line,
  `junkfather: <reason>`, on stderr; a usage error adds `Try 'junkfather [COMMAND] --help'.` instead of argparse's
  usage text, and names the unknown command or option. `junkfather --version` prints what `junkfather version`
  does, and an unexpected exception prints one `internal error` line (exit 1) with its traceback in
  `logs/junkfather.log`. Exit codes moved: an entry, pid or `--alive` resource that does not exist exits 6 (it was
  1), a valid request the current state refuses exits 3 (it was 1: `adopt` or `reap --pid` of a protected or
  unlisted pid, `hand` or `extend` of an ended entry, an already owned resource), `own-resource --kind safari-tp`
  exits 2 (it was 1), and `sweep` while another sweep runs exits 75 (it was 0). The prefixes `junkfather adopt:`,
  `junkfather reap:`, `junkfather hand:`, `junkfather extend:`, `junkfather sweep:`, `junkfather own-resource:` and
  `junkfather settings:` are now `junkfather:`. Running `junkfather` without a command is a usage error on stderr
  rather than the help on stdout. Options are exact (`--dry` no longer means `--dry-run`). `own-resource` refusals
  of an id say why with the same codes: 2 for an id its kind cannot name, 6 when none runs, 3 for a stopped
  container or a main worktree. `reap` puts a failure's or a missing entry's line on stderr. A blank `--alive` or
  `--stop` is refused (2) again rather than registered.
- A reap no longer signals a leader it refused for a changed command: `known` lists the leader too, and the reap
  found it there again. Its recorded children are still stopped; `reap --force` still takes the leader.
- The command is now the second factor after pid and start time everywhere a process is signalled. A start time
  has one-second granularity, so a pid taken again within that second looked like the same process. Each member's
  command is recorded in the new entry field `known_seen`, and `reap --pid --force` refuses a pid whose command
  changed since the sweep listed it.
- A TTL reap that fails no longer makes the supervisor retry in a busy loop. It retries after 1 s, doubling up to
  60 s, and writes one `entry.reap_failed` event per run of failures.
- Entry files are written durably: fsync before the rename, then of the directory. A write that fails leaves
  the old file and no temp file, and one whose directory cannot be synced reports the error.
- junkfather lives in the `fathers` repository: install it with `python3 install.py junkfather` from a `fathers`
  checkout.

### Fixed

- `spawnfather reap --pid PID --force` and `spawnfather reap --pid PID --started EPOCH --cmd CMD [--tree]` now
  refuse to stop an unowned parent process whose descendant tree holds an active Spawnfather entry (including its
  live supervisor), naming the held entry instead of signalling it (fathers#326).
- `spawnfather sweep` no longer reports the processes of an entry it reaped in the same pass as unowned; one that
  still runs after the reap is reported (fathers#325).
- `spawnfather sweep --plist` writes an empty `$T3_WORKTREES_DIR` too, so the hourly sweep keeps T3 Code's worktrees
  turned off when they are; reload the agent with `install.py --launchd` (fathers#325).
- Worktree branch cleanup (`worktrees.branch_tip`) now checks the repository's `HEAD` via `_head_branch` so removing a
  linked worktree on a bare repository's `HEAD` target branch keeps the branch instead of leaving `HEAD` dangling, and
  `worktrees.delete_branch` reports a distinct refusal reason when `HEAD` cannot be read (fathers#319).
- `spawnfather sweep` orphan-branch cleanup (`worktrees.orphan_branches` and `worktrees.delete_branch`) now checks
  `git symbolic-ref -q HEAD` so a bare repository's `HEAD` target branch is never treated as an orphan even when it
  is not one of `dev`, `main`, or `master` (fathers#317).
- Multi-repo T3 Code thread worktrees (`<T3 root>/<project>/t3-<id>/<repo>`) are now guarded as a single unit in
  `spawnfather sweep` and `spawnfather reap --worktree` (fathers#310). A clean, merged sibling worktree is kept
  whenever any sibling Git repository in the same `t3-<id>/` folder is dirty, unmerged into its own upstream bases,
  active within the sweep's idle window, locked (excluding dead agent locks), marked `.keep`, or unreadable, or when
  any process works anywhere under `t3-<id>/`. `spawnfather capabilities --json` advertises `"t3-thread-guard"` under
  `lifetimes.reap`, and `sweep.plist()` now preserves an expanded `T3_HOME` when set (existing users with a custom
  `T3_HOME` must regenerate and reload the launchd sweep agent).
- `spawnfather sweep` now removes stale `.git/worktrees/*` admin entries individually for unowned, unlocked, missing
  worktrees under the repository's managed `.claude/worktrees/` and `.codex/worktrees/` directories instead of calling
  repo-wide `git worktree prune`, leaving broken-symlink worktrees and external unlocked missing worktrees intact
  (fathers#286).
- Internal ownership checks (`reap --pid`, `reap --pid --force`, `reap --pid --started`, `leftovers`, `--stop-inside`,
  and foreground `agent-browser` adoption) now share a single read-only `active_members` helper that includes
  unpersisted `.pid`-backed `agent-browser` daemons and their descendants without calling `lsof`, closing the window
  where a Chromium child of an unsupervised `adopt` daemon could be treated as unowned before the next sweep
  (fathers#293).
- `spawnfather reap` now accepts `--keep-branch` (advertised in `capabilities --json` under `lifetimes.reap`) so
  callers like `lanefather gc` can remove a worktree without deleting its branch, and `worktrees.listing` now parses
  `git -c core.quotePath=false worktree list --porcelain -z` via the shared `fathers_common.worktrees` parser so
  multi-line lock reasons (`\n\n`) and special paths parse identically across tools (fathers#283).
- Worktree reaping now recognizes `origin/dev` (and local `dev` when a repository has no `origin`) as a merge base,
  detects multi-commit squash-merges via a safe virtual-squash `git cherry` check when there are no merge commits in
  range, and treats ignored `artifacts/` build/test output as disposable (fathers#258).
- Worktree and directory removal guards no longer refuse when an unrelated setuid/setgid host binary (such as macOS
  `/usr/bin/top`) has an unreadable working directory under non-root `lsof`; normal processes whose working directory
  cannot be read still refuse removal.
- `spawnfather hook` now treats `SessionEnd` as an immediate session end only for terminal reasons
  (`prompt_input_exit`, `clear`, `logout`, `bypass_permissions_disabled`, or an omitted reason). For `reason: "other"`
  (used both by T3 Code between turns and by Claude Code on CLI signal/`-p` exits), it schedules a detached reap that
  verifies the owning session process has actually exited before reaping or marking the session ended for `leftovers`,
  leaving live T3 threads' `--keep-for session` entries untouched; transient reasons such as `resume` are ignored.
  `spawnfather own --help` documents `--keep-for session` vs `hand --to lane:...` for long-lived servers in T3 threads.
  When `sweep` finds an owned process entry already `gone`, it emits an `entry.gone` event with safe metadata (`how`,
  `exit` if known, `log`, `log_size`, `log_mtime`) and records a bounded `log_tail` only in local `sweep --json` and
  `sweep.json` (fathers#245).
- Spawnfather now shares its Claude Code and Codex agent-session patterns with Slotfather through
  `fathers_common.agents`, and its process-table reads fail closed when `ps` omits the caller or exits 1 with an
  error message on stderr (fathers#146).
- A worktree whose disposable build output sat in an otherwise empty folder (`desktop/node_modules/`) was kept as
  holding ignored files; only the ignored paths themselves count now.
- A worktree with submodules is refused with a clear reason instead of a failed `git worktree remove`, and a dead
  agent's worktree lock no longer keeps a worktree.

- Processes belonging to an entry currently being reaped are now treated as owned during `junkfather sweep` and
  skipped as already reaping by `junkfather reap --pid` instead of being reported as unowned; `junkfather reap
  --dry-run` on a resource whose liveness cannot be determined now reports `would-fail` to match a real reap; and
  worktrees of released Lanefather lanes remain treated as live until Lanefather marks the lane done (fathers#231).
- An attached command whose process-table read fails transiently as it exits now retries cleanly to the exited state
  instead of reporting zero remaining processes, a background-shell watcher backs off for 1 s rather than spinning when
  the process table cannot be read at expiry, shortening an entry's TTL during reap-failure backoff takes effect at the
  new deadline, and detached agent-browser daemons keep an auto-owned background entry alive after its shell exits
  (fathers#226).
- `junkfather reap --owner` and `junkfather reap --lane` now recheck ownership and lane under the store lock even
  without `--expired` or `--lifecycle`, and resource TTL retry streaks record `last_error` without repeating
  `resource.stop_failed` events while avoiding redundant process-table reads (fathers#217).
- `junkfather reap --pid PID --force` now goes straight to the unowned-process guard instead of matching live
  entries first, so a PID adopted or running under an active entry is refused rather than reaping that entry;
  `reap` records the exact lock-time skip reason (`owner changed`, `not expired`, `already exited`, `another reaper
  has it`, or a guard's refusal) without reloading outside the lock; `owner.detect` checks for a Claude ancestor
  once on a miss; and `resources.unowned` drops an unreachable `safari-tp` check (fathers#210).
- `events.jsonl` strips Unicode line and paragraph separators (`U+2028`, `U+2029`), caps general strings at 1000
  characters (400 for commands) and bounds the `events.lock` wait to 1 s, and `install.py` serializes installs under
  `.install.lock` and verifies existing releases through the shared `fathers_common` kit (fathers#117).
- `junkfather changelog --json --since` accepts build-suffixed versions and orders matching release headings by file
  order, and unindented prose ends a bullet's continuation lines as the shared changelog contract requires
  (fathers#119).
- The background-shell watcher re-reads a newly joined child's command after event registration so an `exec` between
  the process-table snapshot and kqueue/pidfd subscription is recorded at once (fathers#186).
- The background-shell watcher enforces the entry's finite TTL deadline while the owning agents are quiet, rechecking
  expiry under the store lock so a concurrent `extend` wins, and `junkfather extend` clears `no_ttl` on a
  main-session background entry (fathers#180).
- A lifecycle reap (`SubagentStop`, `SessionEnd`) rechecks the entry's owner under the store lock before marking it
  for reap, so an entry handed to another session after selection is skipped (fathers#189). The owner check now
  also holds when the reap carries a second guard (a TTL's), and covers resource entries the same way.
- Auto-owned background Bash calls survive `SubagentStop`, even when the hook reaps an explicitly owned runner
  that started them. TTL and session-end cleanup still apply (fathers#176).
- Usage errors name an unknown option even when it follows an option with a missing value (fathers#175).

## 0.1.0 - 2026-11-12

### Added

- `junkfather own` starts a command in a process group of its own and records its owner (Claude Code session,
  subagent, lane; Codex thread; or the calling process), TTL, pgid, command and cwd. Attached it passes output and
  exit status through and stops the group on SIGTERM, SIGINT or SIGHUP; `--detach` runs it under a supervisor with
  output to a log and returns at once. The TTL is enforced on the spot.
- `junkfather adopt PID` owns a process that already runs.
- `junkfather reap` ends entries by id, owner, subagent, lane or pid: SIGTERM, a grace period, SIGKILL, only to
  processes whose start time and command were verified, so a reused pid is never signalled. `--keep-for session`
  entries survive their subagent's stop; `junkfather hand ID --to SESSION` gives an entry to another session;
  `junkfather extend ID --ttl D` renews its TTL.
- `junkfather hook` for Claude Code's `SubagentStop`, `SessionEnd`, `Stop` and `PreToolUse` (which subagent ran a
  command), registered through Mastack's lifecycle hooks by `install.py --mastack`.
- `junkfather sweep` reaps expired entries and entries whose owner session is gone (Claude Code's session registry,
  the recorded process), and reports, without stopping them, unowned processes in agent scratchpads and worktrees;
  `reap --pid PID --force` stops one it listed. `sweep --plist` and `install.py --launchd` run it hourly.
- `junkfather list [--json]` shows what runs, whose it is, its age and its TTL left.
- `events.jsonl` records every start, adoption, exit, extension, hand-over, reap and sweep in Godfather's event
  schema version 1; `junkfather status --json` and `junkfather capabilities --json` give Godfather's dashboard
  its snapshot and contract.
