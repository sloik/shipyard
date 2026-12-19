# Changelog

## Unreleased

### Added
- Benchmarks for the proxy round trip (stub child alone, through Shipyard with capture off, on, and with a full capture queue), the JSON-RPC parse and runtime sample recording. Run them with `make bench`, which compares against `docs/performance/baseline.txt`. See `docs/performance.md`. They are not a CI gate.
- ADR-006 records the decisions for performance observability (benchmarks, dashboard, MCP queries).
- Performance monitor (`internal/performance.Monitor`). It keeps in-memory series (1 s for 15 min and 1 min for 24 h; per server and per tool, 1 min for 60 min and 1 h for 24 h) of call rate, error rate, p50/p95/p99 latency, heap, Go memory, goroutines, GC pause p99, capture queue depth and drops, telemetry drops, child restarts, HTTP requests in flight and WebSocket clients. It also keeps an event log of calls, child status changes and alert transitions. Recording a call is one non-blocking channel send (about 50 ns, no allocation); a single goroutine aggregates, and readers get immutable snapshots.
- Alerts with defaults for p95 latency, error rate, heap, goroutines, capture drops, telemetry drops and restart storms. They move through pending, firing and resolved, and keep a history. Thresholds are in `/api/settings` (`performance_alerts`) and `PUT /api/performance/alerts/rules`.
- New endpoints: `GET /api/performance/summary`, `/series`, `/tools`, `/events` and `/alerts`. A `performance` WebSocket message is sent once a second while a dashboard is connected.
- The performance trends (1 h and 24 h windows), tool stats, alert history and alert thresholds survive a restart. The minute that just ended is saved once a minute by the 5-second background writer (new tables `performance_series`, `performance_alert_history`, `performance_settings`) and loaded in the background at startup. The 15-minute window at 1-second resolution still covers only the current run.
- Shipyard MCP tools for performance queries: `performance_summary`, `performance_metrics`, `performance_alerts`, `tool_stats` and `events_query`. They are read-only, answer from the monitor's snapshot and are paginated and bounded. `events_query` returns payloads only with `include_payload=true`: at most 20 events, cut to 4 KiB, following each tool's `log_level`, with a 2-second limit on waiting for the capture store.
- Performance view (`#/performance`, new tab next to Profiling): health, KPI tiles with sparklines (memory, goroutines, calls per second, p95 latency, error rate, capture queue), trend charts for latency, traffic and memory over 15 min, 1 h or 24 h, active alerts, slowest and most-failing tools, and alert history. Live over the WebSocket, hand-drawn SVG, dark and light themes.
- The Profiling view is now the History section of the Performance view (owner decision, ADR-006 decision 20). Nothing was removed: ranges up to 30 days, server filter, per-tool table, App Health and the debug bundle are all there. `#profiling` and `#history/performance` open Performance. The section loads when the view opens and when its filters change, never on the live refresh, and not in kiosk mode.
- 90 days of daily history: one summary per UTC day for Shipyard and for each server and tool (calls, errors, average, p50/p95/p99, max; daily peak memory and goroutines), saved and restored like the hourly trends. New windows `7d`, `30d` and `90d` in the dashboard, `/api/performance/series` and `/tools`, `performance_metrics` and `tool_stats` (ADR-006 decision 21). Daily history starts on the day of the upgrade.
- "Up or down?": `GET /api/performance/compare`, the MCP tool `performance_compare` and a dashboard panel compare each tool's last 24 hours with its previous days (default 7) and flag tools that got slower (p95 +50 % and +5 ms), faster, or more or less error-prone (±5 points).
- Calls a client makes in wrap mode (`shipyard wrap -- <child>`) are now counted in the performance monitor: the proxy pairs each request on stdin with the child's response (bounded to 1,024 pending calls). Calls the dashboard makes meanwhile are still counted once (ADR-006 decision 22).
- Kiosk mode for wall screens: `#/performance?kiosk=1` (optional `theme=dark|light`, `window=15m|1h|24h|7d|30d|90d`). Esc leaves it.
- The test stub child (`internal/teststubchild`) has two more tools: `slow` (answers after `arguments.ms`) and `fail` (answers with a JSON-RPC error).
- Non-interference gate: `TestObservabilityDoesNotInterfereWithToolCalls` checks that tool calls keep their latency while the store is stalled and the dashboard and MCP queries are under load, that goroutines stay bounded during the load (peak at most 32 above the start; a per-request goroutine reached 1,156) and that none are left behind.

### Changed
- Capture retention policy (SPEC-SHIPYD-001): `traffic` rows older than 60 days are pruned at startup and every 6 hours in bounded batches; session-linked rows, `sessions`, `schema_snapshots` and `schema_changes` are never pruned.
- `shipyard.jsonl` is no longer append-only forever: it rotates at 100 MiB keeping 3 rotated files. An existing oversized file is trimmed to its tail on first start.
- The database is converted once to `auto_vacuum=INCREMENTAL` (one-time `VACUUM`, skipped with a warning if disk space is short). Prunes return space to the OS via `incremental_vacuum` and `wal_checkpoint(TRUNCATE)`.
- New optional `capture` config block (`retention_days`, `prune_interval_hours`, `jsonl_max_bytes`, `jsonl_keep`); `0` or negative disables the limit.
- launchd log rotation: repo-owned `scripts/rotate-launchd-logs.sh` (10 MB, keep 3, copy-truncate) plus `scripts/launchd/` plist template and installer for `com.argo.shipyard.logcap` (SPEC-SHIPYD-001 R6).
- `/api/performance/runtime` store stats now include `jsonl_total_bytes`, `last_prune_at` and `last_prune_rows_deleted`.

### Fixed
- A rate in the time slot still in progress (calls/s, errors/s, HTTP requests/s) is now per second of the slot so far (at least a quarter of the step, so an early call is no spike); before, the current minute (and now today) showed as a dip. Series include `last_seconds`.
- If the saved performance history cannot be read at startup, Shipyard retries (1 s, doubling, at most 1 min) and saves nothing until it works. Before, it restored nothing and started saving, which could replace stored rows with only the current run's data.
- The four range stat cards of the latency history (Total Calls, Avg Latency, P95 Latency, Error Rate) were never visible: they used the Traffic drawer's hidden `.detail-panel` class. They now show, in a grid.
- Data race between a child starting and the first request to it: the managed proxy's stdin writer is now attached and read atomically. It dated from the first Tool Browser version and showed up once a test ran a real child under `-race`.
- Performance percentiles are capped at the largest call seen; before, one 400 ms call could show a p95 of 568 ms (the top of its histogram bucket).
- The dashboard no longer starts restoring performance history when it fails to start, and stops waiting for the restore when it shuts down (a load already in progress ends with an error that is ignored).
- The dashboard's Traffic view no longer shows the once-a-second `performance` WebSocket frame as a captured message.
- Recording a runtime performance sample no longer copies the whole 256-sample buffer once it is full. Every tool call and HTTP request used to allocate about 70 KB for this; recording is now O(1) with no allocation.
- A slow or locked capture database no longer delays tool calls or HTTP responses. Traffic entries are stored by one bounded background writer (10,000 entries, 64 MiB; overflow is dropped and counted), and performance samples are merged in memory and written every 5 seconds. `/api/performance/runtime` store stats now include `capture_queued` and `capture_dropped`.

### Tests
- `cmd/shipyard` tests now run with an isolated home directory so they can never open the real Shipyard data directory.
