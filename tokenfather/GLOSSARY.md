# Glossary

Terms shared with the other tools (tool, source, capabilities, contract, snapshot, event log, agent session, lane) are
in the [fathers glossary](../GLOSSARY.md).

- **Provider adapter**: a module under `tokenfather/adapters/` (`claude_code`, `codex`, `antigravity`) implementing
  `ProviderAdapter` (`discover` and `parse_lines`). Each adapter reads one harness's local transcripts and emits
  normalized `RequestRecord` rows without leaking provider-specific fields into the core schema.
- **Request record**: one normalized model API request (`RequestRecord`), stored as one JSON line (`v: 1`) in
  `daily/YYYY-MM-DD.jsonl`. Carries provider, `request_id`, UTC timestamp, host, project, session/agent identity, model
  and effort, token counts (`input_tokens`, `output_tokens`, `reasoning_tokens`, `cache_read_tokens`,
  `cache_write_tokens`, `cache_write_ttl_buckets`), invoked tool names, turn classifications (`is_wait_turn`,
  `is_small_read_turn`), cache-miss fields and optional lane attribution.
- **Daily rollup**: the per-UTC-day JSON Lines store (`daily/YYYY-MM-DD.jsonl`) under Tokenfather's state directory.
  Rows are deduplicated by `(provider, request_id)` — keeping the fuller record when `output_tokens` or `tools` grows —
  and written atomically by `collect`.
- **Day sums**: one day's requests summed by lane, model and agent role (`sums/YYYY-MM-DD.json`), derived from the
  daily rollup by `collect` so `status` need not read every request. Requests without a lane, or with only
  `coordinator`, are summed per session and path, so a lane recorded later still claims them.
- **Cursor**: per-transcript incremental read state in `cursors.json` (`v: 1`), recording `inode`, `size`, byte
  `offset`, `provider`, and any adapter-local parser state. `collect` reads only newly appended complete newline-ended
  lines and resets to byte 0 if a file's inode changes or its size shrinks.
- **Lane attribution**: joining a `RequestRecord` to a Lanefather lane (`lane_id`, `lane_project`). Tokenfather first
  matches unique 1:1 agent and reviewer metadata (`transcript_path`, `subagent_id`, `session_id`/`thread_id`, and
  `<label>.review.json` sidecar receipts), then falls back to longest-prefix matching against the lane's worktree or
  detached `<label>-checkout-<pid>` review checkout path. A delegated subagent with no lane marker of its own inherits
  its nearest attributable parent session's lane, worktree or `coordinator`.
- **Causal cache miss**: a non-first request with context over 30,000 tokens where uncached context
  (`input_tokens + cache_write_tokens`) exceeds 50% of context and prior context was not mostly served from cache
  (`cache_read_tokens < 80%` of prior context). Classified by cause (`cache_miss_reason`): `model_switch`, `compaction`,
  `prefix_mutated`, `effort_change`, `resume`, `wake_after_ttl`, `implicit_eviction`, or `unknown`.
- **Price weight**: relative per-token multiplier (`input`, `output`, `cache_read`, `cache_write_short`,
  `cache_write_long`, `cache_write_default`, scaled by `tier_multiplier`) loaded from `models.toml` (or built-in
  defaults) to compute comparable `weighted_units` across models and providers.
