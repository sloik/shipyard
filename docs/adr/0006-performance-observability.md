# ADR-006: Performance Observability (benchmarks, kiosk dashboard, MCP queries)

**Status:** Accepted
**Date:** 2026-12-19
**Deciders:** Project maintainer (owner), AI assistant

## Context

The owner asked for three things: benchmarks that show how much Shipyard adds per call; a visual
performance dashboard with a kiosk view (trends, alerts, memory); and MCP tools for querying the same
metrics and events. All of it must be asynchronous and must never interfere with request processing.

Two incidents on 2026-12-17 (commits `b898e7b`, `e6e7a1b`) showed what goes wrong otherwise: telemetry
and capture writes held the capture store lock on the request path, goroutines rose from 70 to 16,000
and tool calls timed out. Observability is useful only if it cannot cause that again.

## Decisions

### Process

1. **No Nightshift for this work.** The owner is retiring Nightshift. The work is done directly in one
   session without specs, a spec board or worker/verifier agents. Commits use the no-spec form of
   `e6e7a1b`: a `feat:`/`chore:` subject, and a body that says the owner asked for it without a spec.
2. **No Pencil source of truth for this view.** UX-002 ("the `.pen` file is the single source of truth
   for dashboard UI") is still marked active, but the owner is retiring Pencil (2026-12-19). The
   Performance view is built only from the existing `ds.css`/`ds.js` tokens and components. It is not
   in `UX-002-dashboard-design.pen`. Formally retiring UX-002 is still open (see Open items).

### Architecture: observation never waits

3. **The hot path only hands off.** Code on the request path (`Manager.SendRequest`, the stdio proxy,
   `instrumentHTTP`) records a small fixed-size event with a non-blocking channel send. When the
   buffer is full the event is dropped and an atomic drop counter goes up. No I/O, no store lock, no
   allocation that depends on payload size.
4. **One aggregator, one sampler, fixed goroutine count.** `performance.Monitor` runs exactly two
   goroutines: an aggregator that drains events into in-memory rings, and a sampler that reads
   `runtime/metrics` once a second (not `runtime.ReadMemStats`, which stops the world) and evaluates
   alert rules. Neither starts more goroutines, whatever the load.
5. **Readers see immutable snapshots.** Every second the aggregator publishes an immutable `Snapshot`
   through an `atomic.Pointer`. HTTP handlers, the WebSocket push and the MCP tools only load that
   pointer, so a reader can never block a writer or the request path. Results are bounded (limits,
   pagination, capped series length).
6. **Resolution.** Global series: 1 s × 15 min and 1 min × 24 h. Per server and per tool: 1 min × 60 min
   and 1 h × 24 h (cheaper; per-second per-tool data is not needed). The number of tracked keys is
   capped, and further keys are merged into `(other)`.
7. **Percentiles from fixed log-bucket histograms.** Latency percentiles (p50/p95/p99) come from
   fixed histograms with log-spaced buckets (growth factor 1.5). Values are approximate (within one
   bucket, about ±25 %), and recording costs O(1).
8. **Persistence stays as it is.** The new rings are in memory only. Long-term history continues to use
   the existing 5-second background rollup writer (`internal/web/performance_rollup.go`). After a
   restart the 24 h rings start empty.
9. **Live push at 1 Hz.** The dashboard gets one `performance` WebSocket message a second through the
   existing hub, whose `Broadcast` already skips slow clients. Pushes are never sent per event.
10. **Alerts are evaluated by the sampler only.** The rules cover p95 latency, error rate, heap,
    goroutines, capture drops, telemetry drops and restart storms. Default thresholds can be changed
    in settings. States are firing/resolved, with a bounded history.
11. **Events are in memory and contain no payloads.** `events_query` reads a bounded in-memory ring of
    call and lifecycle events. Payloads are fetched only with `include_payload=true`. They come from
    the capture store with a bounded timeout, on the MCP caller's goroutine and never on the proxy
    path, and they are capped in size and redacted.

### Benchmarks

12. **Benchmarks are not a CI gate.** Timing on shared CI runners is too noisy to fail builds on. `make
    bench` runs them and `docs/performance/baseline.txt` stores a benchstat-format baseline to compare
    against. The CI gate for non-interference is a deterministic test: tool calls keep their latency
    while the store is stalled and the dashboard and MCP queries are under load, and the goroutine
    count stays bounded.

### UI

13. **Profiling stays.** The new Performance view (`#/performance`, kiosk mode `#/performance?kiosk=1`)
    is added next to the existing Profiling view and links to it. Whether to merge or retire Profiling
    is a separate decision for the owner.
14. **No chart library.** Sparklines and trend charts are hand-drawn SVG, so the embedded binary does
    not grow.

## Consequences

- Recording a call costs about one channel send and a few atomic operations. The benchmarks in
  `docs/performance.md` report the measured cost.
- Under extreme load the dashboard can lose events (counted as telemetry drops and shown as such),
  but requests are never slowed by it.
- Percentiles are approximate.
- Metrics older than the in-memory windows exist only in the persisted rollups.

## Open items

- Formally retire UX-002 / the `.pen` file (owner decision pending; this ADR only exempts the
  Performance view).
- Whether to merge Profiling into Performance (recommendation in the final report).
