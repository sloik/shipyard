# Performance

How fast Shipyard is, and how to measure it. Design decisions are in
[ADR-006](adr/0006-performance-observability.md).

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
| `RecorderRecordRPC` | Recording one runtime sample on the request path, with parallel callers. |
| `RecorderSnapshot` | A reader copying the full sample ring. |

The stub child is `internal/teststubchild`, built by the benchmark. It answers every
request at once, so the numbers show Shipyard's overhead, not a real tool's work.

## Baseline (2026-12-19, Apple M1 Max, busy machine)

| | median | per call |
|---|---|---|
| Stub child alone | 29 µs | 312 B, 2 allocs |
| Through Shipyard, capture off | 54 µs (±95 %, noisy) | 1.6 KB, 31 allocs |
| Through Shipyard, capture on | 45 µs | 4.4 KB, 69 allocs |
| Through Shipyard, queue full | 48 µs | 2.9 KB, 44 allocs |
| JSON-RPC parse | 0.6 µs | 120–232 B |

**Shipyard adds about 15–25 µs per call**, most of it from two extra pipe hops and the
goroutine handoff. Real MCP tools take milliseconds to seconds, so the proxy is well under
1 % of a typical call. Capture adds no measurable latency to the caller: it only parses and
queues, and SQLite writes happen on a background writer.

### Found and fixed by these benchmarks

Before 2026-12-19 every call allocated about **70 KB**. 97 % of it came from
`performance.Recorder`, which copied its whole 256-sample buffer on every `RecordRPC` and
`RecordHTTP` once the buffer was full. That is O(N) work on the request path of every tool
call and every HTTP request. It is now a fixed ring (O(1), 0 allocations), and
`TestRecorder_RecordingAtCapacityDoesNotAllocate` guards it.
