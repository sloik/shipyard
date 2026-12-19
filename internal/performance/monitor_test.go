package performance

import (
	"context"
	"runtime"
	"sync"
	"testing"
	"time"
)

var t0 = time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)

func newTestMonitor(t *testing.T) *Monitor {
	t.Helper()
	return NewMonitor(MonitorConfig{Now: func() time.Time { return t0 }})
}

func call(server, tool string, d time.Duration, failed bool) CallEvent {
	return CallEvent{Server: server, Method: "tools/call", Tool: tool, Duration: d, Failed: failed}
}

// ---- hot path -------------------------------------------------------------

// Recording must never wait: with nobody draining, a full buffer drops the
// event and counts it.
func TestMonitor_RecordNeverBlocksAndCountsDrops(t *testing.T) {
	m := NewMonitor(MonitorConfig{EventBuffer: 4})
	done := make(chan struct{})
	go func() {
		defer close(done)
		for i := 0; i < 100; i++ {
			m.RecordCall(call("a", "x", time.Millisecond, false))
		}
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("RecordCall blocked with a full buffer")
	}
	if got := m.TelemetryDropped(); got != 96 {
		t.Fatalf("dropped = %d, want 96", got)
	}
}

func TestMonitor_RecordCallDoesNotAllocate(t *testing.T) {
	m := NewMonitor(MonitorConfig{EventBuffer: 1})
	ev := call("server", "tool", 3*time.Millisecond, false)
	if allocs := testing.AllocsPerRun(1000, func() { m.RecordCall(ev) }); allocs != 0 {
		t.Fatalf("RecordCall allocates %.1f times per call, want 0", allocs)
	}
}

func TestMonitor_NilIsSafe(t *testing.T) {
	var m *Monitor
	m.RecordCall(call("a", "x", time.Millisecond, false))
	m.RecordLifecycle(LifecycleEvent{Server: "a", Status: "online"})
	m.HTTPStart()
	m.HTTPEnd()
	if m.Snapshot() == nil {
		t.Fatal("nil monitor must return an empty snapshot")
	}
}

// ---- aggregation ----------------------------------------------------------

func TestMonitor_TickAggregatesCalls(t *testing.T) {
	m := newTestMonitor(t)
	for i := 0; i < 8; i++ {
		m.RecordCall(call("alpha", "search", 10*time.Millisecond, false))
	}
	m.RecordCall(call("alpha", "search", 900*time.Millisecond, true))
	m.RecordCall(call("beta", "fetch", 20*time.Millisecond, true))
	m.Tick(t0)

	s := m.Snapshot().Summary
	if s.Calls1m != 10 || s.Errors1m != 2 {
		t.Fatalf("calls=%d errors=%d, want 10, 2", s.Calls1m, s.Errors1m)
	}
	if s.ErrorRate < 0.19 || s.ErrorRate > 0.21 {
		t.Fatalf("error rate = %v, want 0.2", s.ErrorRate)
	}
	if s.P50Ms < 5 || s.P50Ms > 20 {
		t.Fatalf("p50 = %vms, want about 10ms", s.P50Ms)
	}
	if s.P99Ms < 500 {
		t.Fatalf("p99 = %vms, want the 900ms outlier's bucket", s.P99Ms)
	}

	stats, err := m.Snapshot().ToolStats(ToolStatsQuery{Window: "15m"})
	if err != nil {
		t.Fatal(err)
	}
	if len(stats) != 2 || stats[0].Server != "alpha" || stats[0].Tool != "search" || stats[0].Calls != 9 || stats[0].Errors != 1 {
		t.Fatalf("tool stats = %+v", stats)
	}
}

func TestMonitor_HTTPIsSeparateFromToolCalls(t *testing.T) {
	m := newTestMonitor(t)
	m.RecordCall(CallEvent{Kind: CallHTTP, Method: "GET", Duration: time.Millisecond})
	m.HTTPStart()
	m.Tick(t0)
	s := m.Snapshot().Summary
	if s.Calls1m != 0 || s.HTTPRequests1m != 1 || s.HTTPInflight != 1 {
		t.Fatalf("summary = %+v", s)
	}
	m.HTTPEnd()
	m.Tick(t0.Add(time.Second))
	if got := m.Snapshot().Summary.HTTPInflight; got != 0 {
		t.Fatalf("in-flight after done = %d", got)
	}
}

// Snapshots are immutable: later events and ticks never change one already
// handed to a reader.
func TestSnapshot_IsImmutable(t *testing.T) {
	m := newTestMonitor(t)
	m.RecordCall(call("alpha", "search", time.Millisecond, false))
	m.Tick(t0)
	old := m.Snapshot()

	for i := 0; i < 5; i++ {
		m.RecordCall(call("alpha", "search", time.Millisecond, false))
	}
	m.Tick(t0) // same second: mutates the live current slot
	m.Tick(t0.Add(2 * time.Minute))

	if old.Summary.Calls1m != 1 {
		t.Fatalf("old summary changed: %+v", old.Summary)
	}
	stats, _ := old.ToolStats(ToolStatsQuery{Window: "1h"})
	if len(stats) != 1 || stats[0].Calls != 1 {
		t.Fatalf("old tool stats changed: %+v", stats)
	}
	series, _ := old.Series(SeriesQuery{Metric: "calls_per_s", Window: "15m", StepSeconds: 1})
	var total float64
	for _, p := range series.Points {
		if p.V != nil {
			total += *p.V
		}
	}
	if total != 1 {
		t.Fatalf("old series changed: total %v", total)
	}
}

func TestMonitor_TrackedKeysAreCapped(t *testing.T) {
	m := NewMonitor(MonitorConfig{Now: func() time.Time { return t0 }, MaxTrackedTools: 3})
	for i := 0; i < 10; i++ {
		m.RecordCall(call("alpha", string(rune('a'+i)), time.Millisecond, false))
	}
	m.Tick(t0)
	stats, _ := m.Snapshot().ToolStats(ToolStatsQuery{Window: "15m", Limit: 100})
	if len(stats) != 4 { // 3 tracked + (other)
		t.Fatalf("got %d rows, want 4: %+v", len(stats), stats)
	}
	var other *ToolStat
	for i := range stats {
		if stats[i].Tool == OtherKey {
			other = &stats[i]
		}
	}
	if other == nil || other.Calls != 7 {
		t.Fatalf("overflow row = %+v", other)
	}
}

// ---- runtime and provider gauges ------------------------------------------

func TestMonitor_TickSamplesGauges(t *testing.T) {
	m := newTestMonitor(t)
	queued, dropped, restarts := int64(7), uint64(2), int64(1)
	m.SetProviders(Providers{
		CaptureQueue:  func() (int64, uint64) { return queued, dropped },
		ChildRestarts: func() int64 { return restarts },
		WSClients:     func() int { return 3 },
	})
	m.Tick(t0)
	s := m.Snapshot().Summary
	if s.Goroutines <= 0 || s.HeapBytes <= 0 || s.MemTotalBytes <= 0 {
		t.Fatalf("runtime gauges not sampled: %+v", s)
	}
	if s.CaptureQueueDepth != 7 || s.CaptureDropsTotal != 2 || s.ChildRestartsTotal != 1 || s.WSClients != 3 {
		t.Fatalf("provider gauges = %+v", s)
	}

	dropped, restarts = 5, 4
	m.Tick(t0.Add(time.Second))
	series, err := m.Snapshot().Series(SeriesQuery{Metric: "capture_drops", Window: "15m", StepSeconds: 1})
	if err != nil {
		t.Fatal(err)
	}
	last := series.Points[len(series.Points)-1]
	if last.V == nil || *last.V != 3 {
		t.Fatalf("capture_drops is a counter: want an increase of 3 in the last step, got %+v", last)
	}
}

// ---- concurrency ----------------------------------------------------------

// The monitor runs one goroutine whatever the load: recording and reading
// never start goroutines (the 70 -> 16,000 goroutine incident must not be
// possible through telemetry).
func TestMonitor_GoroutineCountIsFixedUnderLoad(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	m := NewMonitor(MonitorConfig{})
	before := runtime.NumGoroutine()
	m.Start(ctx)
	m.Start(ctx) // idempotent

	var wg sync.WaitGroup
	for w := 0; w < 50; w++ {
		wg.Add(1)
		go func(w int) {
			defer wg.Done()
			for i := 0; i < 2000; i++ {
				m.RecordCall(call("s", string(rune('a'+w%26)), time.Duration(i)*time.Microsecond, i%10 == 0))
				if i%200 == 0 {
					snap := m.Snapshot()
					_, _ = snap.ToolStats(ToolStatsQuery{Window: "15m"})
					_, _ = snap.Series(SeriesQuery{Metric: "latency_p95_ms", Window: "15m"})
					_ = snap.Events(EventQuery{Limit: 10})
				}
			}
		}(w)
	}
	wg.Wait()

	deadline := time.Now().Add(2 * time.Second)
	for runtime.NumGoroutine() > before+1 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if got := runtime.NumGoroutine(); got > before+1 {
		t.Fatalf("goroutines = %d after load, want at most %d (one monitor goroutine)", got, before+1)
	}
}

// ---- events ---------------------------------------------------------------

func TestSnapshot_EventsFilterAndPage(t *testing.T) {
	m := newTestMonitor(t)
	for i := 0; i < 5; i++ {
		m.RecordCall(call("alpha", "search", time.Millisecond, false))
	}
	m.RecordCall(CallEvent{Server: "alpha", Method: "tools/call", Tool: "search", Duration: time.Second, Failed: true, Reason: "timeout"})
	m.RecordCall(call("beta", "fetch", time.Millisecond, false))
	m.RecordLifecycle(LifecycleEvent{Server: "beta", Status: "crashed", Message: "exit 1"})
	m.Tick(t0)
	snap := m.Snapshot()

	all := snap.Events(EventQuery{Limit: 100})
	if len(all.Events) != 8 {
		t.Fatalf("got %d events, want 8", len(all.Events))
	}
	if all.Events[0].Kind != "lifecycle" || all.Events[0].Status != "crashed" {
		t.Fatalf("newest first: got %+v", all.Events[0])
	}

	failed := snap.Events(EventQuery{Status: "timeout"})
	if len(failed.Events) != 1 || failed.Events[0].Tool != "search" || failed.Events[0].DurationMs != 1000 {
		t.Fatalf("timeout filter = %+v", failed.Events)
	}

	page1 := snap.Events(EventQuery{Server: "alpha", Limit: 4})
	if len(page1.Events) != 4 || page1.NextCursor == 0 {
		t.Fatalf("page1 = %+v", page1)
	}
	page2 := snap.Events(EventQuery{Server: "alpha", Limit: 4, Cursor: page1.NextCursor})
	if len(page2.Events) != 2 || page2.NextCursor != 0 {
		t.Fatalf("page2 = %+v", page2)
	}
	if page2.Events[0].Seq >= page1.Events[3].Seq {
		t.Fatal("pages overlap")
	}
}

func TestMonitor_EventHistoryIsBounded(t *testing.T) {
	m := NewMonitor(MonitorConfig{Now: func() time.Time { return t0 }, EventHistory: 10, EventBuffer: 1000})
	for i := 0; i < 55; i++ {
		m.RecordCall(call("a", "x", time.Millisecond, false))
		if i%7 == 0 {
			m.Tick(t0)
		}
	}
	m.Tick(t0)
	page := m.Snapshot().Events(EventQuery{Limit: 500})
	if len(page.Events) > 20 || len(page.Events) < 10 {
		t.Fatalf("kept %d events, want between 10 and 20", len(page.Events))
	}
	if page.Events[0].Seq != 55 {
		t.Fatalf("newest seq = %d, want 55", page.Events[0].Seq)
	}
}

// ---- series ---------------------------------------------------------------

func TestSnapshot_SeriesValidatesAndBounds(t *testing.T) {
	m := newTestMonitor(t)
	m.RecordCall(call("alpha", "search", 10*time.Millisecond, false))
	m.Tick(t0)
	snap := m.Snapshot()

	if _, err := snap.Series(SeriesQuery{Metric: "nope"}); err == nil {
		t.Fatal("unknown metric accepted")
	}
	if _, err := snap.Series(SeriesQuery{Metric: "goroutines", Window: "2d"}); err == nil {
		t.Fatal("unknown window accepted")
	}
	if _, err := snap.Series(SeriesQuery{Metric: "goroutines", Server: "alpha"}); err == nil {
		t.Fatal("process metric accepted a server filter")
	}
	for _, w := range []string{"15m", "1h", "24h"} {
		res, err := snap.Series(SeriesQuery{Metric: "calls_per_s", Window: w})
		if err != nil {
			t.Fatalf("%s: %v", w, err)
		}
		if len(res.Points) == 0 || len(res.Points) > MaxSeriesPoints {
			t.Fatalf("%s: %d points", w, len(res.Points))
		}
	}
	keyed, err := snap.Series(SeriesQuery{Metric: "latency_p95_ms", Server: "alpha", Tool: "search", Window: "1h"})
	if err != nil {
		t.Fatal(err)
	}
	last := keyed.Points[len(keyed.Points)-1]
	if last.V == nil || *last.V < 5 || *last.V > 20 {
		t.Fatalf("keyed p95 = %+v", last)
	}
}

// A percentile is a bucket's upper bound, which can be above every recorded
// value; it must never exceed the largest one.
func TestQuantileNeverExceedsMax(t *testing.T) {
	var c callStats
	for i := 0; i < 6; i++ {
		c.add((400 * time.Millisecond).Nanoseconds(), false)
	}
	if p95, maxMs := c.quantileMs(0.95), float64(c.maxNs)/1e6; p95 > maxMs {
		t.Fatalf("p95 %v ms > max %v ms", p95, maxMs)
	}
}
