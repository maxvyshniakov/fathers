# Domain

- Context: multi-provider agent token usage collection, incremental daily rollups, and lane attribution.
- Glossary: [GLOSSARY.md](../../GLOSSARY.md); shared terms: [fathers glossary](../../../GLOSSARY.md).
- Compatibility: add fields, never rename or repurpose existing keys in place; bump `v` for any breaking shape change
  and keep older readers working during transitions:
  - `cursors.json` (`v: 1`): incremental per-file read offsets (`inode`, `size`, `offset`, `provider`) and adapter
    cursor state; missing, corrupt, or older cursors safely fall back to re-reading from byte 0.
  - `daily/*.jsonl` (`v: 1`): normalized `RequestRecord` rows keyed by `(provider, request_id)` and written atomically.
    `collect --rebuild` rewrites rebuilt days atomically while preserving rows whose source transcripts no longer exist
    on disk.
  - `sums/*.json` (`v: 1`): each day file's token sums, written by `collect` and read by `status`. Derived, so never the
    only copy of anything: `source` names the day file's `inode`, `size` and `mtime_ns`, and a sum that is missing,
    malformed, of another `v` or of another `source` is ignored and the day file read instead. Sums keep raw token
    counts, not weighted units, and rows without a settled lane keep their identity, because prices and lane
    attribution are applied at read time. Bump `v` when what `status` needs from a row changes.
  - `status --json` (`v: 1`): read-only dashboard snapshot (`today` summary and `lanes` list) polled by Godfather
    ([godfather/SPEC.md](../../../godfather/SPEC.md)). `status` must never scan transcripts or mutate state.
  - `events.jsonl` (`v: 1`): shared fathers event schema (`usage.collected`, `usage.daily`), backed by
    `fathers_common.events` and validated by [common/eventcheck.py](../../../common/eventcheck.py).
- Adapter isolation: provider-specific transcript discovery, parsing, and raw payload fields stay inside
  `tokenfather/adapters/` and never leak into core modules (`schema.py`, `store.py`, `report.py`, `attribution.py`).
  Adapters implement `ProviderAdapter` (`discover`, `parse_lines`) and emit normalized `RequestRecord` rows using the
  `ProviderCachePolicy` loaded from `pricing.py`.
- ADR location: `docs/adr/`, numbered `0001-slug.md`; none recorded yet.
