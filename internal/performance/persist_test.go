package performance

import (
	"testing"
	"time"
)

// t0 is minute-aligned, ten minutes into an hour.
var persistT0 = time.Unix(1_800_000_000-1_800_000_000%3600+600, 0)

type persistLog struct{ batches []PersistBatch }

func (p *persistLog) merged() PersistBatch {
	var out PersistBatch
	for _, b := range p.batches {
		out.Rows = append(out.Rows, b.Rows...)
		out.Alerts = append(out.Alerts, b.Alerts...)
	}
	return out
}

// persistingMonitor returns a monitor at t whose persisted batches are logged.
// It restores nothing, which also lets it start persisting.
func persistingMonitor(t *testing.T, at time.Time) (*Monitor, *persistLog) {
	t.Helper()
	m := NewMonitor(MonitorConfig{Now: func() time.Time { return at }})
	log := &persistLog{}
	m.OnPersist(func(b PersistBatch) { log.batches = append(log.batches, b) })
	m.Restore(PersistBatch{})
	return m, log
}

func findRow(rows []PersistRow, step, start int64, scope, server, tool string) *PersistRow {
	for i := range rows {
		r := &rows[i]
		if r.Step == step && r.Start == start && r.Scope == scope && r.Server == server && r.Tool == tool {
			return r
		}
	}
	return nil
}

func TestMonitor_PersistsEachCompletedMinuteOnce(t *testing.T) {
	m, log := persistingMonitor(t, persistT0)
	m.RecordCall(call("alpha", "search", 20*time.Millisecond, false))
	m.RecordCall(call("alpha", "search", 20*time.Millisecond, true))
	m.Tick(persistT0.Add(5 * time.Second))
	if len(log.merged().Rows) != 0 {
		t.Fatalf("persisted a minute that is not over: %+v", log.batches)
	}

	m.Tick(persistT0.Add(61 * time.Second))
	rows := log.merged().Rows
	t0 := persistT0.Unix()
	hour := t0 - t0%3600
	for _, want := range []struct {
		step, start         int64
		scope, server, tool string
	}{
		{60, t0, "process", "", ""},
		{60, t0, "server", "alpha", ""},
		{60, t0, "tool", "alpha", "search"},
		{3600, hour, "tool", "alpha", "search"},
		{3600, hour, "server", "alpha", ""},
	} {
		if findRow(rows, want.step, want.start, want.scope, want.server, want.tool) == nil {
			t.Fatalf("no %+v row in %d persisted rows", want, len(rows))
		}
	}
	if r := findRow(rows, 60, t0, "tool", "alpha", "search"); r.Method != "tools/call" || len(r.Data) == 0 {
		t.Fatalf("tool row = %+v", r)
	}

	n := len(rows)
	m.Tick(persistT0.Add(62 * time.Second))
	if len(log.merged().Rows) != n {
		t.Fatal("the same minute was persisted twice")
	}
}

func TestMonitor_PersistWaitsForRestore(t *testing.T) {
	m := NewMonitor(MonitorConfig{Now: func() time.Time { return persistT0 }})
	log := &persistLog{}
	m.OnPersist(func(b PersistBatch) { log.batches = append(log.batches, b) })
	m.RecordCall(call("alpha", "search", time.Millisecond, false))
	m.Tick(persistT0.Add(time.Second))
	m.Tick(persistT0.Add(61 * time.Second))
	if len(log.batches) != 0 {
		t.Fatal("persisted before the saved history was restored; that write could replace saved rows")
	}
	m.Restore(PersistBatch{})
	m.Tick(persistT0.Add(62 * time.Second))
	if findRow(log.merged().Rows, 60, persistT0.Unix(), "tool", "alpha", "search") == nil {
		t.Fatal("minutes that ended before the restore were never persisted")
	}
}

func TestMonitor_HistorySurvivesRestart(t *testing.T) {
	a, log := persistingMonitor(t, persistT0)
	for i := 0; i < 10; i++ {
		a.RecordCall(call("alpha", "search", time.Duration(10+i)*time.Millisecond, i < 2))
	}
	a.Tick(persistT0.Add(time.Second))
	a.Tick(persistT0.Add(61 * time.Second))
	a.RecordCall(call("beta", "fetch", 5*time.Millisecond, false))
	a.Tick(persistT0.Add(62 * time.Second))
	a.Tick(persistT0.Add(121 * time.Second))
	wantStats, err := a.Snapshot().ToolStats(ToolStatsQuery{Window: "24h", Server: "alpha"})
	if err != nil || len(wantStats) != 1 {
		t.Fatalf("before restart: %v %+v", err, wantStats)
	}

	t1 := persistT0.Add(10 * time.Minute)
	b := NewMonitor(MonitorConfig{Now: func() time.Time { return t1 }})
	b.Restore(log.merged())
	snap := b.Snapshot()

	stats, err := snap.ToolStats(ToolStatsQuery{Window: "24h", Sort: "calls"})
	if err != nil {
		t.Fatal(err)
	}
	if len(stats) != 2 || stats[0].Tool != "search" || stats[0].Calls != 10 || stats[0].Errors != 2 || stats[1].Calls != 1 {
		t.Fatalf("restored tool stats = %+v", stats)
	}
	if stats[0].P95Ms != wantStats[0].P95Ms || stats[0].MaxMs != wantStats[0].MaxMs {
		t.Fatalf("restored latency p95 %v max %v, want %v %v", stats[0].P95Ms, stats[0].MaxMs, wantStats[0].P95Ms, wantStats[0].MaxMs)
	}

	for _, window := range []string{"1h", "24h"} {
		calls, err := snap.Series(SeriesQuery{Metric: "calls_per_s", Window: window})
		if err != nil {
			t.Fatal(err)
		}
		if got := seriesTotal(calls); got < 10.5 || got > 11.5 {
			t.Fatalf("%s calls restored: %v, want 11", window, got)
		}
		heap, _ := snap.Series(SeriesQuery{Metric: "heap_bytes", Window: window})
		if !hasValue(heap) {
			t.Fatalf("%s heap series empty after restart", window)
		}
		keyed, _ := snap.Series(SeriesQuery{Metric: "calls_per_s", Server: "alpha", Tool: "search", Window: window})
		if got := seriesTotal(keyed); got < 9.5 || got > 10.5 {
			t.Fatalf("%s alpha/search calls restored: %v, want 10", window, got)
		}
	}
	// The 1-second ring covers only the current run.
	short, _ := snap.Series(SeriesQuery{Metric: "calls_per_s", Window: "15m"})
	if seriesTotal(short) != 0 {
		t.Fatalf("15m series shows restored data: %v", seriesTotal(short))
	}
}

// seriesTotal turns per-second rates back into a count.
// seriesTotal turns a rate series back into a count: each point covers its
// step, the last one only the part that has passed.
func seriesTotal(r SeriesResult) float64 {
	var total float64
	for i, p := range r.Points {
		if p.V != nil {
			covered := r.StepSeconds
			if i == len(r.Points)-1 {
				covered = r.LastSeconds
			}
			total += *p.V * float64(covered)
		}
	}
	return total
}

func hasValue(r SeriesResult) bool {
	for _, p := range r.Points {
		if p.V != nil {
			return true
		}
	}
	return false
}

func TestMonitor_RestoreMergesAndKeepsSnapshotsImmutable(t *testing.T) {
	// The previous run's minute and this run's first minute are the same
	// minute: Shipyard restarted within it.
	a, log := persistingMonitor(t, persistT0)
	for i := 0; i < 4; i++ {
		a.RecordCall(call("alpha", "search", time.Millisecond, false))
	}
	a.Tick(persistT0.Add(time.Second))
	a.Tick(persistT0.Add(61 * time.Second))

	b := NewMonitor(MonitorConfig{Now: func() time.Time { return persistT0.Add(30 * time.Second) }})
	b.RecordCall(call("alpha", "search", time.Millisecond, false))
	b.Tick(persistT0.Add(31 * time.Second))
	before := b.Snapshot()

	b.Restore(log.merged())
	after, _ := b.Snapshot().ToolStats(ToolStatsQuery{Window: "1h"})
	if len(after) != 1 || after[0].Calls != 5 {
		t.Fatalf("merged stats = %+v, want 5 calls", after)
	}
	old, _ := before.ToolStats(ToolStatsQuery{Window: "1h"})
	if len(old) != 1 || old[0].Calls != 1 {
		t.Fatalf("restore changed an earlier snapshot: %+v", old)
	}
}

func TestMonitor_RestoreIgnoresRowsOutsideItsWindows(t *testing.T) {
	old, oldLog := persistingMonitor(t, persistT0.Add(-48*time.Hour))
	old.RecordCall(call("alpha", "old", time.Millisecond, false))
	old.Tick(persistT0.Add(-48*time.Hour + time.Second))
	old.Tick(persistT0.Add(-48*time.Hour + 61*time.Second))

	// Exactly 24 h ahead (a clock that jumped back), so these rows map to the
	// same ring slots as the real rows below and would push them out.
	ahead := persistT0.Add(24 * time.Hour)
	future, futureLog := persistingMonitor(t, ahead)
	future.RecordCall(call("alpha", "future", time.Millisecond, false))
	future.Tick(ahead.Add(time.Second))
	future.Tick(ahead.Add(61 * time.Second))

	real, realLog := persistingMonitor(t, persistT0)
	real.RecordCall(call("alpha", "real", time.Millisecond, false))
	real.Tick(persistT0.Add(time.Second))
	real.Tick(persistT0.Add(61 * time.Second))

	// With room for one tool, a key restored from 2 days ago would take it.
	b := NewMonitor(MonitorConfig{Now: func() time.Time { return persistT0.Add(10 * time.Minute) }, MaxTrackedTools: 1})
	saved := oldLog.merged()
	saved.Rows = append(saved.Rows, realLog.merged().Rows...)
	saved.Rows = append(saved.Rows, futureLog.merged().Rows...)
	b.Restore(saved)
	stats, _ := b.Snapshot().ToolStats(ToolStatsQuery{Window: "24h"})
	if len(stats) != 1 || stats[0].Tool != "real" || stats[0].Calls != 1 {
		t.Fatalf("want only the real row restored, got %+v", stats)
	}
	if got := seriesTotal(mustSeries(t, b.Snapshot(), SeriesQuery{Metric: "calls_per_s", Window: "24h"})); got < 0.5 || got > 1.5 {
		t.Fatalf("process series total %v, want the real row's 1 call", got)
	}
}

func mustSeries(t *testing.T, s *Snapshot, q SeriesQuery) SeriesResult {
	t.Helper()
	r, err := s.Series(q)
	if err != nil {
		t.Fatal(err)
	}
	return r
}

func TestMonitor_AlertHistorySurvivesRestart(t *testing.T) {
	a, log := persistingMonitor(t, persistT0)
	rules := a.AlertRules()
	for i := range rules {
		if rules[i].ID == "error_rate" {
			rules[i].Threshold, rules[i].MinCalls, rules[i].ForSeconds = 0, 1, 0
		}
	}
	if err := a.SetAlertRules(rules); err != nil {
		t.Fatal(err)
	}
	a.RecordCall(call("alpha", "search", time.Millisecond, true))
	a.Tick(persistT0.Add(time.Second))
	if len(log.merged().Alerts) == 0 {
		t.Fatal("an alert transition was not persisted when it happened")
	}

	b := NewMonitor(MonitorConfig{Now: func() time.Time { return persistT0.Add(5 * time.Minute) }})
	b.Restore(log.merged())
	recent := b.Snapshot().Alerts(AlertQuery{}).Recent
	if len(recent) == 0 || recent[0].RuleID != "error_rate" || recent[0].To != "firing" {
		t.Fatalf("restored alert history = %+v", recent)
	}
	if active := b.Snapshot().ActiveAlerts; len(active) != 0 {
		t.Fatalf("restored an active alert; alerts must be re-evaluated from live data: %+v", active)
	}
}

func TestGaugeSeries_CounterResetAcrossRestart(t *testing.T) {
	var drops int64 = 100
	a, log := persistingMonitor(t, persistT0)
	a.SetProviders(Providers{CaptureQueue: func() (int64, uint64) { return 0, uint64(drops) }})
	a.Tick(persistT0.Add(time.Second))
	a.Tick(persistT0.Add(61 * time.Second))

	// The new run starts counting from zero.
	t1 := persistT0.Add(5 * time.Minute)
	b := NewMonitor(MonitorConfig{Now: func() time.Time { return t1 }})
	b.SetProviders(Providers{CaptureQueue: func() (int64, uint64) { return 0, 3 }})
	b.Restore(log.merged())
	b.Tick(t1.Add(time.Second))

	s := mustSeries(t, b.Snapshot(), SeriesQuery{Metric: "capture_drops", Window: "1h"})
	var total float64
	for _, p := range s.Points {
		if p.V != nil {
			if *p.V < 0 {
				t.Fatalf("negative drop count at %d", p.T)
			}
			total += *p.V
		}
	}
	if total != 3 {
		t.Fatalf("drops over the restart = %v, want 3 (the new run's count after the reset)", total)
	}
}
