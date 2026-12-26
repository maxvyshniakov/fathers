# Tokenfather

Multi-provider agent token usage collector, incremental daily rollup, and lane-attributed reporter for Claude Code,
Codex, and Antigravity / T3 Code. Standard-library Python 3.11+ only, part of [fathers](../README.md).

## Install

From a committed checkout of the repository:

```sh
python3 install.py tokenfather
```

Or invoke Tokenfather's installer directly:

```sh
python3 tokenfather/install.py [--python /path/to/python3] [--bin DIR] [--share DIR]
```

Options:

- `--python PATH`: Python 3.11+ interpreter for the installed command.
- `--bin DIR`: launcher directory (default `~/.local/bin`).
- `--share DIR`: release directory (default `~/.local/share/tokenfather`).

Each install stages an immutable release under `share/releases/<version>-<commit>`, smoke-checks `--version` and
`changelog --json`, swaps `share/current` atomically, writes the `tokenfather` launcher, and keeps the three newest
releases. Verify an install with `tokenfather --version`.

## Usage

```sh
tokenfather collect [--rebuild] [--state-dir DIR] [--json]
tokenfather status [--state-dir DIR] [--json]
tokenfather report [--since D] [--until D] [--project P] [--no-collect] [--state-dir DIR] [--models PATH] [--json]
tokenfather capabilities [--json]
tokenfather changelog [--since VERSION] [--json]
tokenfather --version
```

- `collect`: scans local transcripts (`~/.claude/projects`, `~/.codex/sessions`, and
  `~/.t3/userdata/providers/antigravity`) from each file's saved cursor, updates `daily/YYYY-MM-DD.jsonl`, attributes
  records to Lanefather lanes, and appends a `usage.collected` event when new requests are recorded. `--rebuild` resets
  cursors and rewrites daily rollups atomically while preserving rows whose source transcripts were deleted.
- `status`: prints a read-only snapshot (`v: 1`) of today's UTC usage and lane totals from existing daily rollups
  (through their per-day sums) without scanning transcripts or writing state. Polled by Godfather (`status --json`).
- `report`: collects new transcripts (unless `--no-collect` is passed) and summarizes usage by provider, model/effort,
  agent role, day, ISO week, lane, causal cache misses, turn patterns, and attribution/pricing health. `--since` and
  `--until` accept ISO-8601 dates or timestamps; `--project` filters by substring match on project or lane project;
  `--models` overrides `models.toml` for price weights.
- `capabilities`: prints Tokenfather's version, supported providers (`claude-code`, `codex`, `antigravity`), and
  Godfather dashboard contract (`snapshot` and `events`).
- `changelog`: prints the installed release's changes (`Unreleased` first), or the `changelog --json` contract reply
  filtered by `--since VERSION`.

## Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `TOKENFATHER_STATE` | `~/.local/state/tokenfather` | State directory holding cursors, daily rollups, and lock file (overridden by `--state-dir`). |
| `TOKENFATHER_EVENTS` | `~/.local/state/tokenfather/events.jsonl` | Path to Tokenfather's shared event log. |
| `TOKENFATHER_MODELS` | `$MASTACK_MODELS`, else `~/mastack/models.toml` | `models.toml` path for price weights and provider cache TTL policies (falls back to built-in defaults if absent). |
| `LANEFATHER_STATE` | `~/.local/state/lanefather` | Additional Lanefather state directory scanned for lane records and `<label>.review.json` receipts during attribution. |

## State layout

Under `~/.local/state/tokenfather/` (or `TOKENFATHER_STATE` / `--state-dir`):

- `cursors.json`: `v: 1` per-transcript read state (`inode`, `size`, byte `offset`, `provider`, and adapter state).
- `daily/YYYY-MM-DD.jsonl`: `v: 1` normalized `RequestRecord` rows per UTC day, deduplicated by
  `(provider, request_id)`.
- `sums/YYYY-MM-DD.json`: `v: 1` token sums of one day file, written by `collect` for `status`. Safe to delete: `status`
  reads the day file while its sums are missing or out of date, and the next `collect` writes them again.
- `collect.lock`: advisory `flock` serializing concurrent `collect` runs.

Event log (default `~/.local/state/tokenfather/events.jsonl`, overridden only by `TOKENFATHER_EVENTS` — independent of
`TOKENFATHER_STATE` / `--state-dir`):

- `events.jsonl`: `v: 1` append-only event log in the shared fathers schema (`usage.collected`, `usage.daily`), rotated
  at 4 MiB.

## Docs

- [GLOSSARY.md](GLOSSARY.md): Tokenfather-specific terms (provider adapter, request record, daily rollup, cursor, lane
  attribution, causal cache miss, price weight).
- [docs/agents/domain.md](docs/agents/domain.md): state/contract compatibility and adapter isolation rules.
- [CLI convention](../docs/cli.md) and [fathers glossary](../GLOSSARY.md).
