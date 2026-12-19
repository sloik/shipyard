# Performance

How fast Shipyard is, and how to measure it. Design decisions are in
[ADR-006](adr/0006-performance-observability.md).

## Dashboard

Open the **Performance** tab (`#/performance`), or the kiosk view for a wall screen:
`http://localhost:9417/#/performance?kiosk=1` (add `&theme=light` or `&window=24h` if needed).
Alert thresholds are in Settings, or `PUT /api/performance/alerts/rules`. To see an alert fire
during development, call the stub child's `slow` tool (`{"name":"slow","arguments":{"ms":400}}`)
a few times with a low p95 threshold. `TestSlowStubToolFiresLatencyAlertSeenThroughMCP` does the
same.

The same data is available to MCP clients through the `shipyard__performance_summary`,
`shipyard__performance_metrics`, `shipyard__performance_alerts`, `shipyard__tool_stats`,
`shipyard__performance_compare` and `shipyard__events_query` tools (see the README).

### Long-term history: is performance going up or down?

Besides the 15m/1h/24h trends, Shipyard keeps one summary per UTC day for 90 days, for itself and
for each server and tool: calls, errors, average, p50/p95/p99 and maximum latency, and Shipyard's
daily peak memory and goroutines. Pick 7d, 30d or 90d on the dashboard, or pass `window=30d` to
`performance_metrics` and `tool_stats`. The "Up or down?" panel (and `performance_compare`,
`GET /api/performance/compare?baseline_days=7`) compares each tool's last 24 hours with the days
before and flags tools that got slower or fail more often. Daily history starts on the day this
version was installed.

## Benchmarks

```sh
make bench           # runs the benchmarks 6 times and compares with the baseline
make bench-baseline  # makes the latest run the new committed baseline
```

`make bench` installs a pinned `benchstat` into `.tools/bin`, writes the raw run to
`.bench/latest.txt` (ignored by git) and prints `benchstat docs/performance/baseline.txt
.bench/latest.txt`. Knobs: `BENCH_PKGS`, `BENCH_COUNT` (default 6), `BENCH_TIME` (default 1s).

Benchmarks are **not** a CI gate: timings on shared runners vary too much to fail a build
on. Compare on the same machine and treat differences inside benchstat's ± range as noise.
Close other heavy work first. The baseline was recorded on a busy machine, so its ± values
are wide. The non-interference gate is a deterministic test that runs with `make test`.

| Benchmark | What it measures |
|---|---|
| `ChildDirect` | The stub child's own round trip over its pipes, with no Shipyard in between. This is the child response time. |
| `ManagerSendRequest/capture=off` | One `tools/call` through Shipyard's manager to the stub child and back, without traffic capture. |
| `ManagerSendRequest/capture=on` | The same with capture to SQLite (the normal mode). |
| `ManagerSendRequest/capture=full_queue` | The same while the database is locked and the capture queue is full, so every capture is dropped. Calls must not slow down. |
| `JSONRPCParse/{request,response}` | The JSON parse that capture does for every proxied line. |
| `RecorderRecordRPC` | Recording one sample in the older 256-sample recorder (used by the History section of the Performance view and the debug bundle), with parallel callers. |
| `RecorderSnapshot` | A reader copying that recorder's full ring. |
| `MonitorRecordCall` | What a tool call pays to report itself to the performance monitor: one non-blocking channel send, from parallel callers. |
| `MonitorTick` | The monitor goroutine's once-a-second work with 500 tracked keys: drain, sample `runtime/metrics`, evaluate alerts, publish a snapshot. |
| `SnapshotQueries/*` | What a dashboard or MCP read costs: a 900-point series, a 24 h gauge series, tool stats over 500 keys, 500 events. |

The stub child is `internal/teststubchild`, built by the benchmark. It answers every
request at once, so the numbers show Shipyard's overhead, not a real tool's work.

## Baseline (2026-12-19, Apple M1 Max, busy machine)

| | median | per call |
|---|---|---|
| Stub child alone | 27 µs | 312 B, 2 allocs |
| Through Shipyard, capture off | 43 µs | 1.6 KB, 31 allocs |
| Through Shipyard, capture on | 50 µs (±125 %, noisy) | 4.5 KB, 70 allocs |
| Through Shipyard, queue full | 40 µs | 2.9 KB, 44 allocs |
| JSON-RPC parse | 0.65 µs | 120–232 B |

**Shipyard adds about 15–25 µs per call**, most of it from two extra pipe hops and the
goroutine handoff. Real MCP tools take milliseconds to seconds, so the proxy is well under
1 % of a typical call. Capture adds no measurable latency to the caller: it only parses and
queues, and SQLite writes happen on a background writer.

### Performance monitor (`internal/performance`)

| | median | allocations |
|---|---|---|
| Recording one call (request path) | about 50 ns | 0 |
| Monitor tick, once a second, 500 keys | about 25 µs | 29 |
| Series, 900 points | about 65 µs | about 210 KB |
| Tool stats, 500 keys | about 210 µs | 13 |
| Events, 500 | about 45 µs | 10 |

The monitor costs a tool call about 50 ns, against the 15–25 µs Shipyard already adds. Reads work
on an immutable snapshot and never touch the request path.

### Saved history

The monitor's 1 h and 24 h trends, tool stats, alert history and alert thresholds are saved once a
minute by the 5-second background writer and loaded in the background at startup, so they survive a
restart. The 15-minute window (1-second resolution) covers only the current run. See ADR-006
decision 8.

## Non-interference gate

`TestObservabilityDoesNotInterfereWithToolCalls` (`internal/proxy/interference_test.go`) runs with
`make test` and `make race`. It measures 200 tool calls idle, then 200 more while:

- the capture database is locked,
- four dashboard clients poll every performance endpoint,
- an MCP client runs the five performance query tools, including `events_query` with payloads
  (which reads the stalled store, with its timeout),
- a WebSocket client never reads,
- the monitor publishes every 5 ms instead of every second.

It fails if any call takes over a second, if the loaded p95 is above 10 × the idle p95 + 50 ms,
or if goroutines are left behind. A typical run: idle p95 30–100 µs, loaded p95 50–180 µs,
worst call under 1 ms, with 1,500–2,000 dashboard and MCP requests (600–850 of them MCP) during the
quarter-second measurement. Putting the
2026-12-17 bug back (capture waiting for the store on the request path) makes it fail.

### Found and fixed by these benchmarks

Before 2026-12-19 every call allocated about **70 KB**. 97 % of it came from
`performance.Recorder`, which copied its whole 256-sample buffer on every `RecordRPC` and
`RecordHTTP` once the buffer was full. That is O(N) work on the request path of every tool
call and every HTTP request. It is now a fixed ring (O(1), 0 allocations), and
`TestRecorder_RecordingAtCapacityDoesNotAllocate` guards it.
