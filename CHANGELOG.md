# Changelog

## Unreleased

### Added
- Benchmarks for the proxy round trip (stub child alone, through Shipyard with capture off, on, and with a full capture queue), the JSON-RPC parse and runtime sample recording. Run them with `make bench`, which compares against `docs/performance/baseline.txt`. See `docs/performance.md`. They are not a CI gate.
- ADR-006 records the decisions for performance observability (benchmarks, dashboard, MCP queries).

### Changed
- Capture retention policy (SPEC-SHIPYD-001): `traffic` rows older than 60 days are pruned at startup and every 6 hours in bounded batches; session-linked rows, `sessions`, `schema_snapshots` and `schema_changes` are never pruned.
- `shipyard.jsonl` is no longer append-only forever: it rotates at 100 MiB keeping 3 rotated files. An existing oversized file is trimmed to its tail on first start.
- The database is converted once to `auto_vacuum=INCREMENTAL` (one-time `VACUUM`, skipped with a warning if disk space is short). Prunes return space to the OS via `incremental_vacuum` and `wal_checkpoint(TRUNCATE)`.
- New optional `capture` config block (`retention_days`, `prune_interval_hours`, `jsonl_max_bytes`, `jsonl_keep`); `0` or negative disables the limit.
- launchd log rotation: repo-owned `scripts/rotate-launchd-logs.sh` (10 MB, keep 3, copy-truncate) plus `scripts/launchd/` plist template and installer for `com.argo.shipyard.logcap` (SPEC-SHIPYD-001 R6).
- `/api/performance/runtime` store stats now include `jsonl_total_bytes`, `last_prune_at` and `last_prune_rows_deleted`.

### Fixed
- Recording a runtime performance sample no longer copies the whole 256-sample buffer once it is full. Every tool call and HTTP request used to allocate about 70 KB for this; recording is now O(1) with no allocation.
- A slow or locked capture database no longer delays tool calls or HTTP responses. Traffic entries are stored by one bounded background writer (10,000 entries, 64 MiB; overflow is dropped and counted), and performance samples are merged in memory and written every 5 seconds. `/api/performance/runtime` store stats now include `capture_queued` and `capture_dropped`.

### Tests
- `cmd/shipyard` tests now run with an isolated home directory so they can never open the real Shipyard data directory.
