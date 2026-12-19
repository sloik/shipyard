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
2. **No Pencil source of truth.** The owner is retiring Pencil (2026-12-19). The Performance view is
   built only from the existing `ds.css`/`ds.js` tokens and components and is not in
   `UX-002-dashboard-design.pen`. On 2026-12-19 the owner also asked for UX-002 itself to be retired: it
   is marked `retired`, pointing to this ADR. The design system is now `ds.css`/`ds.js` plus the layout
   tests; values earlier specs took from the `.pen` file stay, protected by those tests. The `.pen`
   file is kept for reference.

3a. **Commit sign-off.** The repo's pre-commit hook rejects commits adding more than 500 lines
    unless `NIGHTSHIFT_ESCALATION_SIGNOFF=1` is set after the owner's sign-off. On 2026-12-19 the
    owner gave blanket sign-off for this work in this project. Slice 1 had already been split into
    three commits; the later slices are one commit each. The secrets/PII scan, lint and vet still run.
3b. **`#/performance` is the new view.** `#performance` used to be an alias for the Profiling view.
    It now opens the Performance view. Since decision 20, `#profiling` and `#history/performance`
    open it too.

### Architecture: observation never waits

3. **The hot path only hands off.** Code on the request path (`Manager.SendRequest` and
   `instrumentHTTP`) records a small fixed-size event with a non-blocking channel send. When the
   buffer (8,192 events) is full, the event is dropped and an atomic drop counter goes up. No I/O, no
   store lock, no allocation. The one extra cost is reading the tool name from a `tools/call`'s params
   (a small JSON decode), which happens only when a monitor is attached.
4. **One monitor goroutine, whatever the load.** `performance.Monitor` runs exactly one goroutine.
   It drains events into in-memory rings, samples `runtime/metrics` once a second (not
   `runtime.ReadMemStats`, which stops the world), evaluates alert rules and publishes a snapshot.
   It never starts more goroutines. *(The first draft had a separate sampler goroutine. One goroutine
   is simpler and needs no coordination between the two; providers that read other packages run on
   it once a second, never on the request path.)*
5. **Readers see immutable snapshots.** Every second the monitor goroutine publishes an immutable `Snapshot`
   through an `atomic.Pointer`. HTTP handlers, the WebSocket push and the MCP tools only load that
   pointer, so a reader can never block a writer or the request path. Results are bounded (limits,
   pagination, capped series length).
6. **Resolution.** Global series: 1 s × 15 min and 1 min × 24 h. Per server and per tool: 1 min × 60 min
   and 1 h × 24 h (cheaper; per-second per-tool data is not needed). The number of tracked keys is
   capped (512 server/method/tool keys, 128 servers), and further keys are merged into `(other)`. A
   ring slot is written only while its period is current, and a new period gets a new slot. So a
   snapshot copies slot pointers, shares the finished slots and clones only the current one.
7. **Percentiles from fixed log-bucket histograms.** Latency percentiles (p50/p95/p99) come from
   fixed histograms with log-spaced buckets (growth factor 1.5). Values are approximate (within one
   bucket, about ±25 %), and recording costs O(1).
8. **Trends survive restarts.** (Changed 2026-12-19 at the owner's request: the first version kept
   the rings in memory only, so every restart emptied the charts.) Once a minute the monitor
   goroutine hands out the minute that just ended: the process-wide call, HTTP and gauge slots, each
   server's and tool's minute slot, and the running hour slot of each server and tool that had
   calls. Alert transitions are handed out when they happen. The web server queues them (at most
   120 batches; the oldest is dropped and counted when the store is slow) for the existing 5-second
   background rollup writer, which stores them in `performance_series` and
   `performance_alert_history`; a batch or setting that fails to write is queued again for the next
   flush. The existing `performance_rollups` table could not serve: it has no
   percentiles and nothing per tool. At startup the saved data is loaded in the background and merged
   into the rings, so the 1 h and 24 h trends, tool stats and the alert history continue. The
   monitor saves nothing until that load finishes, because an earlier write could replace a saved
   row for the same minute. The 1-second ring is not saved: the 15-minute window shows only the
   current run. Active alerts are not restored; they are evaluated again from live data.
   Retention: 25 h, except per-tool minute rows (2 h, as they back only the last hour), and the
   newest 1,000 alert transitions. A counter total that went down (a restart) counts as a reset,
   so drop and restart series never show negative values.
9. **Live push at 1 Hz.** The dashboard gets one `performance` WebSocket message a second through the
   existing hub, whose `Broadcast` already skips slow clients. Pushes are never sent per event.
10. **Alerts are evaluated by the monitor goroutine only.** The rules cover p95 latency, error rate, heap,
    goroutines, capture drops, telemetry drops and restart storms. Default thresholds can be changed
    in settings. States are firing/resolved, with a bounded history.
11. **Events are in memory and contain no payloads.** `events_query` reads a bounded in-memory ring of
    call, lifecycle and alert events. Payloads are fetched only with `include_payload=true`, for at
    most 20 events. They come from the capture store, never on the proxy path: one lookup runs at a
    time (a second caller is told the payloads are unavailable), and the MCP caller waits at most
    2 s, so a stalled store holds at most one goroutine. Payloads are cut to 4 KiB and follow each
    tool's `log_level` like the access log: `status_only` and `none` return no payload, `args_only`
    only the request. All five performance tools are read-only, take strict arguments (unknown
    fields are errors) and go through the same token scope and gateway policy checks as the other
    `shipyard` tools.

### Benchmarks

12. **Alert thresholds are saved.** They can be changed through `/api/settings`
    (`performance_alerts`) or `PUT /api/performance/alerts/rules`. Each change is saved in
    `performance_settings` by the same background writer and restored at startup. A change made in
    the current run before the saved rules load wins over them, and saved rules this version no
    longer has are ignored. (The first version kept them in memory only.)
13. **Benchmarks are not a CI gate.** Timing on shared CI runners is too noisy to fail builds on. `make
    bench` runs them and `docs/performance/baseline.txt` stores a benchstat-format baseline to compare
    against. The CI gate for non-interference is a deterministic test: tool calls keep their latency
    while the store is stalled and the dashboard and MCP queries are under load, and the goroutine
    count stays bounded (`TestObservabilityDoesNotInterfereWithToolCalls` in
    `internal/proxy/interference_test.go`). Putting the 2026-12-17 bug back (capture waiting for the
    store on the request path) makes it fail, so it is a real guard.

### UI

14. **Profiling stays (superseded by decision 20).** The new Performance view (`#/performance`, kiosk
    mode `#/performance?kiosk=1`) was added next to the existing Profiling view, and merging was left to
    the owner.
15. **No chart library.** Sparklines and trend charts are hand-drawn SVG, so the embedded binary does
    not grow.
16. **How the view is built.** `internal/web/ui/performance.js` renders the view; `index.html` only
    holds its markup and calls `show`/`hide` on route changes. Live tiles and the alert strip come from
    the 1 Hz `performance` WebSocket message; when no message has arrived for 5 s the view says so and
    polls `/api/performance/summary` every 2 s instead. Trends, tool tables and alert history are
    fetched again every 5 s (15m window), 15 s (1h) or 60 s (24h), one request batch at a time, and
    not at all while the tab is hidden. Styles use ds.css tokens only.
17. **Chart colors.** Series use the first three categorical slots of the dataviz reference palette
    (dark: `#338ced`, `#e76624`, `#00a888`; light: `#257de0`, `#f47230`, `#00b894`), checked with its
    validator against `--bg-surface` in both themes. On white, orange and aqua have low contrast, so
    every chart has a legend with current values and a hover tooltip; identity never rests on color
    alone. Status colors (warning, danger) are used only for alerts and tile states, never for series.
    Charts have one y axis starting at zero, and gaps where there is no data.
18. **Kiosk mode.** `#/performance?kiosk=1` hides the app bar and banners and enlarges the tiles and
    charts. Optional `theme=dark|light` (restored on exit) and `window=15m|1h|24h`. Esc or "Exit kiosk"
    leaves it; "Full screen" appears only where the browser supports it. Changing the window in kiosk
    mode updates the address, so a wall screen can be bookmarked.
19. **A percentile never exceeds the maximum.** A percentile is the upper bound of its histogram
    bucket, capped at the largest value seen, so a single slow call does not read up to 50 % higher
    than it was.
20. **Profiling is part of Performance.** (Owner, 2026-12-19: "follow your recommendations", which
    lifted decision 14.) The Profiling tab and view are gone. Everything they had moved unchanged, ids
    included, into a "History" section of the Performance view: ranges up to 30 days from the capture
    database, the server filter, the stat cards, the sortable per-tool table, App Health and the debug
    bundle. `#profiling` and `#history/performance` open Performance. Because this section reads the
    capture database, it loads when the view opens and when its filters change, never on the
    live-refresh timer, and it is hidden and not loaded in kiosk mode. `/api/profiling/*` stays.
21. **Daily history for 90 days, and "up or down?".** (Owner, 2026-12-19: keep "some time slot" of
    averages, not every log, to see whether performance goes up or down and what each tool
    averages.) No question was needed; the design follows from decisions 6–8.
    - *What is kept:* one slot per UTC day, 90 days, for the process (calls, HTTP, gauges with the
      daily peak and last value) and for each server and tool (calls, errors, total and max
      duration and the full latency histogram, so averages and p50/p95/p99 over any set of days
      are exact merges, not averages of percentiles). The same `callStats` slots as the minute and
      hour rings, filled by the same monitor goroutine; nothing new on the request path.
    - *Saving:* a day row (step 86400) is saved like an hour row: rewritten every minute in which
      its key had calls, and the store keeps day rows 91 days (other rows still 25 h). At startup
      day rows are loaded from 91 days back and restored newest first, so with more than 512 tools
      the recent ones keep their own keys. Day rows older than 90 days are ignored on restore.
    - *A failed load no longer restores nothing.* Before, a load error restored an empty batch,
      which also let the monitor start saving; with day rows that would replace the stored day
      with this run's calls only. Now the load is retried (1 s, doubling, at most 1 min) until it
      works or Shipyard stops, and nothing is saved meanwhile.
    - *Windows 7d, 30d and 90d* in `/api/performance/series` and `/tools`, the dashboard and the
      `performance_metrics` and `tool_stats` tools: one point per day, today included.
    - *Comparison:* `Snapshot.Compare`, `GET /api/performance/compare` and the MCP tool
      `performance_compare` set each tool's last 24 hours (hour ring) against the previous
      `baseline_days` whole days (default 7, at most 88) that end before the day the 24 hours start
      in, so no call counts on both sides. Verdicts: `slower` when p95 rose by at least 50 % and
      5 ms; `faster` when it fell by a third and 5 ms; `more_errors`/`fewer_errors` at ±5 error-rate
      points; `steady` otherwise; `not_enough_data` below `min_calls` (default 20) on either side.
      Regressions sort first. Shipyard itself: calls, HTTP, peak heap and goroutines against the
      average daily peak. The dashboard shows it as an "Up or down?" panel, refreshed once a minute.
    - *Cost:* a day slot holds a 44-bucket histogram (about 400 B). Worst case 512 tools + 128
      servers × 90 days ≈ 23 MB if every key had calls on every day; typical use is far less, as
      slots are allocated only for days with calls. Storage: one row per key per day.
    - *The current slot is a rate so far.* A per-second rate in the slot still in progress is
      divided by the seconds that have passed, not the full step, so today does not show as a dip.
      The divisor is at least a quarter of the step, so one call just after midnight UTC (or at the
      start of a minute) is not a spike; `last_seconds` in a series is that divisor. Daily charts label
      points with UTC dates, the tooltip marks today "(so far)", and rates under 0.01/s read per
      hour. The "Calls" column compares the last 24 hours with the average baseline day.
    - *Known gap:* versions before this one saved no day rows, so daily history starts on the day
      of the upgrade; that first day counts only calls made after it. The baseline leaves out the
      day the last 24 hours start in, so verdicts need two to three days of history: until then
      every tool shows `not_enough_data`.

22. **Wrap-mode calls are counted.** (Owner, 2026-12-19: "follow your recommendations".) In wrap
    mode the client talks to the child over Shipyard's stdin and stdout, not through the Manager.
    The proxy now notes each client request that has an id (method, tool, start time) before
    writing it to the child, and pairs it with the child's response once the Manager has had its
    look (responses to the dashboard's own calls are taken by the Manager and counted there, so
    nothing is counted twice). Notifications, the client's answers to the child and requests from
    the child are ignored. The pending map is bounded (1,024 calls; when full, unanswered calls
    older than 10 minutes are dropped and further requests go untracked) and is only touched by the
    client and child readers. Cost, only when a monitor is set: one JSON decode of each line in
    each direction (about 0.6 µs for a small message, growing with its size). The request side runs
    before the line is forwarded, because the request must be tracked before its response can
    arrive; the response side runs after the client has the line. A call that never gets a
    response is not counted (no timeout event).

## Consequences

- Recording a call costs about one channel send and a few atomic operations. The benchmarks in
  `docs/performance.md` report the measured cost.
- Under extreme load the dashboard can lose events (counted as telemetry drops and shown as such),
  but requests are never slowed by it.
- Percentiles are approximate.
- The 1 h and 24 h trends survive restarts; up to a minute of data before a crash or shutdown is
  lost, as is the 15-minute window at 1-second resolution.
- Beyond 24 h only daily slots are kept (90 days): no hourly detail for older days. The older
  per-minute `performance_rollups` (30 days, no percentiles, nothing per tool) remain for History.

## Open items

- `events_query` and the live tiles read the monitor's snapshot, which is published once a second, so
  a call shows up there up to a second after it ends.

