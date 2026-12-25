# Tokenfather Changelog

Versions: `tokenfather/__init__.py` names the version, and an installed release also names its commit
(`tokenfather --version`).

## Unreleased

### Added

- Standalone attribution without Lanefather: when `~/.local/state/lanefather` is absent or has no matching lane,
  `LaneIndex` now attributes sessions using T3 worktree thread IDs (`~/.t3/worktrees/<project>/t3-<id>/<repo>` or
  `<project>/<wt>`), `.claude/worktrees/<name>` / `.codex/worktrees/<name>` paths, live Git repository name + branch
  (read directly from `.git/HEAD` with zero subprocesses), or workspace directory name, while keeping full backward
  compatibility with existing Lanefather state files and rollup/report JSON schemas.
- `tokenfather` title-based task-role inference now recognizes explicit `research:` / `researcher:` task titles as the
  canonical `research` role.

- `tokenfather report` parses canonical `Role: <role>` headers from the first user message into `by_role` (falling
  back to `main`/`subagent`) with per-role `output_tokens`, `sessions`, and `by_model_effort` breakdowns, adds
  `turn_patterns` waste detectors (`truncation_spill_reads`, `same_path_rewrites`,
  `same_path_rewrite_output_tokens`, `consecutive_failed_commands`, `headless_update_steps`), and includes a
  `top_sessions` summary of the highest-cost sessions (`fathers#279`).
- `tokenfather status [--state-dir DIR] [--json]`: read-only snapshot over materialized `daily/*.jsonl` rollups
  reporting today's UTC usage totals and per-lane aggregates without scanning raw transcripts or mutating state
  (`fathers#266`).
- `tokenfather report` includes a `health` diagnostics block (JSON and text) reporting unattributed-lane weighted-unit
  and request shares, `unknown` cache-miss share, model IDs falling back to `[pricing.default]`, and actionable
  telemetry warnings (`fathers#272`).
- `tokenfather collect --rebuild` resets cursors and atomically rewrites `daily/*.jsonl` for rebuilt days under
  `collect.lock` idempotently while preserving historical days/records whose source transcripts were deleted
  (`fathers#261`).

### Changed

- Delegated subagents without a lane marker of their own now inherit their parent session's lane, worktree or
  `coordinator` attribution, for native Claude Code subagents and T3 delegated threads of any provider. Stored rows
  without a lane pick it up at the next `report`/`status` (`fathers#315`).
- `quota_limit_hits` counts only real rate-limit refusals, not `No response requested.`, authentication, billing or
  server-error rows. Rows collected by earlier versions carry no such marker and count as zero until
  `tokenfather collect --rebuild` (`fathers#315`).
- A model ID missing from `models.toml` is priced as its family (`claude-opus-5-5` as `opus`) before falling back to
  `[pricing.default]`, so a version bump no longer reprices history (`fathers#315`).
- `tokenfather capabilities --json` advertises the 4-character dashboard tag `"tokn"` (matching Godfather's
  `[a-z][a-z0-9]{0,3}` grammar) and `dashboard.snapshot` (`status --json`, `v: 1`, `poll: 10`) (`fathers#266`).
- `AntigravityAdapter` resolves `project`, `session_id` (using T3 `thread_id` when available from `statev2.sqlite`,
  while `agent_id` and `request_id` continue using the native conversation ID), and `subagent` role from read-only T3
  `statev2.sqlite`, unwrapped compact `tool_calls[].args` (restoring `shell_cmds` wait/small-read classification and
  per-turn worktree/repo root inference), `Worktree:` / `SYSTEM_MESSAGE` / `USER_INPUT` workspace headers, and
  `step_index`-joined `transcript_full.jsonl` when `truncated_fields` truncates `content` or `tool_calls`
  (`fathers#261`).
- `LaneIndex` enforces uniform 1:1 lane uniqueness across `transcript_path`, `subagent_id`, `session_id`, and
  `thread_id`, indexes reviewer sessions and checkouts from `<label>.review.json` (`delta` and `panel` included), and
  maps detached `<label>-checkout-<pid>` paths back to their owning lane (`fathers#261`).
- `detect_cache_miss` across all three provider adapters (`antigravity`, `claude-code`, `codex`) loads real provider
  TTLs from `models.toml` `[providers.<family>]`, excludes warm-prefix hits (`cache_read_tokens >= 80%` of
  `prev_context_tokens`), detects `USER_SETTINGS_CHANGE` prefix mutations, and reports unexplained cold hits honestly
  as `unknown` (`fathers#261`).
- `tokenfather --help` now uses the shared compact layout (≤ 80 columns, no wrapped command names).
- Tokenfather runs on the shared `fathers_common` modules (`fathers#208`, `fathers#117`): `tokenfather changelog
  --json` now answers Godfather's changelog contract (`{"v": 1, "tool": "tokenfather", "version", "source",
  "entries"}`, Unreleased entries first with the installed commit; an invalid `--since` exits 2) instead of the raw
  `text`, and `changelog` without `--json` lists the entries per release. The rollup's `cursors.json` and daily files
  are written with `fathers_common.atomic` (the directory is synced too), and the event log with
  `fathers_common.events`.

- `install.py` is built on `fathers_common.installer`: it refuses uncommitted shipping inputs, installs one at a time
  under `share/.install.lock`, stages an immutable release that must match an existing one byte for byte, smoke-checks
  it (`--version`, `changelog --json`) before `share/current` switches to it, and switches `current` back when the
  command cannot be written.

### Fixed

- `tokenfather status` no longer reads every request ever collected on each call. `collect` now keeps token sums per day
  in `sums/YYYY-MM-DD.json`, and `status` reads those, with late lane attribution and price changes still applied; on
  121 days of history a call went from 59 to about 1 CPU-second. The first `collect` after the update sums the existing
  history once; until then `status` reads the daily files (`fathers#324`).
- Role attribution, coordinator/worktree lane attribution, and cache-miss classification (`fathers#305`):
  - `extract_task_role` now recognizes `Act as the <role> sub-agent` / `You are [running as] a <role> sub-agent`
    openers (below explicit `Role:` headers), adapters fall back to delegated T3 thread titles and native subagent
    `agentType`/metadata roles, and `LaneIndex` infers `review`/`specify` roles from Lanefather review receipts and
    specifier links when `task_role` is empty.
  - `AntigravityAdapter`, `ClaudeCodeAdapter`, and `CodexAdapter` extract backticked/bulleted `Worktree:` headers and
    inline subagent `.claude/worktrees/...` / review-checkout paths from first user prompts (only when the turn cwd is
    empty or the main checkout of that same repo, never overriding an explicit T3 `worktreePath`); `T3WorkspaceIndex`
    exposes coordinator parent threads (`coordinator_sessions()`, subagent children only); and `LaneIndex` maps
    cleaned-up repo-scoped `/.claude/worktrees/lane-<id>` worktrees back to their owning lane and attributes
    `integrate/*` worktrees and coordinator threads on known Lanefather project roots to `lane_id="coordinator"`
    (`status="coordinator"`, excluded from `per_landed_lane` and `by_day`/`by_week` lane counts) while keeping
    unrelated repositories unattributed.
  - `detect_cache_miss` classifies `effort_change` (tracked via `prev_effort` across adapters) and >50% unmarked
    context collapses as `compaction` (after explicit `model_switch`/`compacted`/`prefix_mutated` and TTL expiry), and
    `RollupStore.read_records` backfills stale stored `"unknown"` cache misses to `implicit_eviction` / TTL using
    current provider policies (`classify_unknown_cache_miss`), while `collect --rebuild` separates `compaction` and
    `effort_change`.
- `T3WorkspaceIndex` now exposes bidirectional `thread_id <-> nativeId` session aliases (`session_aliases()`,
  `native_ids_for_thread()`, and all-provider `from_sqlite(..., providers=None)`), wired through `LaneIndex`,
  `RollupStore.collect`, and CLI `report`/`status` so `t3-thread://v2/<ws>/<id>` review and specifier refs attribute
  T3-delegated Claude Code and Codex sessions while preserving native-UUID `session_id` compatibility; `CodexAdapter`
  also falls back to `t3_info.workspace` (honoring ignored-path filtering) when `cwd` is empty (`fathers#294`).
- `LaneIndex` now parses `t3-thread://v2/<ws>/<id>` `ref` URIs from `.review.json` receipts (top-level, `recorded`,
  `panel`, and `delta`) and indexes optional `specifier.session`/`specifier.thread_id` links from lane JSON records;
  `AntigravityAdapter` ignores `~/mastack` paths and keeps `explicit_cwd` sticky over read-only tool paths;
  `detect_cache_miss` classifies `cache_write == 0` within-TTL misses on implicit-cache providers (Google/Antigravity)
  as `implicit_eviction`; and `build_report` excludes zero-token `<synthetic>` quota/limit rows from
  `health.default_priced_models` while counting them under `health.quota_limit_hits` (`fathers#290`).
- `CodexAdapter` now resolves T3-delegated Codex subagents via shared `tokenfather/adapters/t3.py` (`.codex` ancestry
  lookup in `resolve_t3_db_path`, `T3WorkspaceIndex.from_sqlite(..., providers=("codex",))`, and first-user
  `SUBAGENT_HEADER_RE` fallback), and `AntigravityAdapter`, `ClaudeCodeAdapter`, and `CodexAdapter` validate cursor and
  metadata `agent_role` and string fields strictly without `str(...)` coercion (`fathers#292`).
- `ClaudeCodeAdapter` now shares read-only T3 `statev2.sqlite` (`claudeAgent` / `claude-code`) and
  `SUBAGENT_HEADER_RE` lookup with `AntigravityAdapter` via `tokenfather/adapters/t3.py`, classifying T3-delegated
  top-level Claude Code child transcripts as `agent_role = "subagent"` (applying the 5m subagent TTL and `"short"`
  fallback cache bucket) while preserving `*/subagents/*.jsonl` precedence for native Claude Code subagents
  (`fathers#280`).
- `AntigravityAdapter` now treats `t3_info.is_subagent` as authoritative when T3 knows the thread (falling back to
  explicit subagent headers only when T3 metadata is absent), streams `transcript_full.jsonl` in a single pass keeping
  only `content` and `tool_calls` for needed truncated steps, and shares review-label/checkout and agent-family
  mappings with Lanefather via `fathers_common` (`fathers#273`).
- CLI usage refusals (`report --since`/`--until`, `changelog --since`, and parser errors) now follow `docs/cli.md`
  strictly (exit `2`, empty stdout, two-line stderr with `Try 'tokenfather <command> --help'.`), and `OSError` at the
  CLI boundary exits `1` with a single-line `tokenfather: <reason>` message and no traceback (`fathers#266`).
- `RollupStore` and `RequestRecord.from_dict` validate cursor `inode`/`offset`/`size` and daily JSONL row fields
  strictly without `int()`/`str()` coercion, resetting invalid cursors to `0` and skipping malformed rows cleanly
  (`fathers#266`).

## 0.1.0 - 2026-11-21

### Added

- Multi-provider agent token usage collector and reporter (`fathers#199`): provider adapters for Claude Code
  (`~/.claude/projects/*/*.jsonl` and `*/subagents/*.jsonl` + `.meta.json`), Codex
  (`~/.codex/sessions/**/rollout-*.jsonl`), and Antigravity / T3 Code
  (`~/.t3/userdata/providers/antigravity/**/brain/*/.system_generated/logs/transcript.jsonl`), normalizing token and
  cache accounting into a provider-agnostic schema.

- Incremental daily rollup under `~/.local/state/tokenfather/` (`cursors.json` + `daily/YYYY-MM-DD.jsonl`) that reads
  only new transcript lines on subsequent runs and survives deleted transcripts, plus schema-v1 summary events in the
  shared fathers event ledger.

- Lane attribution joining requests to Lanefather lanes via recorded agent metadata (`fathers#200`) with worktree-cwd
  fallback, and `tokenfather report [--since D] [--until D] [--project P] [--json]` reading price weights from
  `mastack`'s `models.toml` when present else built-in defaults.
