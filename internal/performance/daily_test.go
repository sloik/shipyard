package performance

import (
	"testing"
	"time"
)

// dayT0 is the start of a UTC day.
var dayT0 = time.Unix(1_800_000_000-1_800_000_000%86400, 0).UTC()

// atDay is noon on day d after dayT0 (negative: before).
func atDay(d int) time.Time { return dayT0.Add(time.Duration(d)*24*time.Hour + 12*time.Hour) }

// recordAt records n calls at a time, then ticks past the minute so that it
// is saved, as the once-a-second ticker would.
func recordAt(m *Monitor, at time.Time, server, tool string, d time.Duration, n int, failed bool) {
	for i := 0; i < n; i++ {
		m.RecordCall(call(server, tool, d, failed))
	}
	m.Tick(at)
	m.Tick(at.Add(61 * time.Second))
}

// monitorFrom returns a monitor whose clock starts at start; it only moves
// forward with Tick.
func monitorFrom(start time.Time) *Monitor {
	return NewMonitor(MonitorConfig{Now: func() time.Time { return start }})
}

func TestDailyHistory_SeriesAndToolStatsCoverDays(t *testing.T) {
	m := monitorFrom(atDay(-3))
	recordAt(m, atDay(-3), "alpha", "search", 10*time.Millisecond, 30, false)
	recordAt(m, atDay(-1), "alpha", "search", 10*time.Millisecond, 20, true)
	recordAt(m, atDay(0), "alpha", "search", 10*time.Millisecond, 5, false)

	s := m.Snapshot()
	r := mustSeries(t, s, SeriesQuery{Metric: "calls_per_s", Window: "7d"})
	if r.StepSeconds != 86400 || len(r.Points) != 7 {
		t.Fatalf("7d window: step %d, %d points; want daily, 7 points", r.StepSeconds, len(r.Points))
	}
	if got := seriesTotal(r); int(got+0.5) != 55 {
		t.Fatalf("7d calls = %v, want 55", got)
	}
	keyed := mustSeries(t, s, SeriesQuery{Metric: "error_rate", Window: "30d", Server: "alpha", Tool: "search"})
	if len(keyed.Points) != 30 || keyed.StepSeconds != 86400 {
		t.Fatalf("30d keyed window: step %d, %d points", keyed.StepSeconds, len(keyed.Points))
	}
	if v := keyed.Points[len(keyed.Points)-2].V; v == nil || *v != 1 {
		t.Fatalf("yesterday's error rate = %v, want 1", v)
	}

	for _, w := range []string{"7d", "30d", "90d"} {
		stats, err := s.ToolStats(ToolStatsQuery{Window: w})
		if err != nil {
			t.Fatal(err)
		}
		if len(stats) != 1 || stats[0].Calls != 55 || stats[0].Errors != 20 {
			t.Fatalf("tool_stats %s = %+v", w, stats)
		}
	}
	// A day outside the window is not counted: on day 8, 7d means days 2-8.
	recordAt(m, atDay(1), "alpha", "search", time.Millisecond, 1, false)
	recordAt(m, atDay(8), "alpha", "search", time.Millisecond, 1, false)
	if stats, _ := m.Snapshot().ToolStats(ToolStatsQuery{Window: "7d"}); len(stats) != 1 || stats[0].Calls != 1 {
		t.Fatalf("7d after a week = %+v, want only the newest call", stats)
	}
}

// upsert keeps the newest version of each saved row, as the store does.
func upsert(b PersistBatch) PersistBatch {
	type k struct {
		step, start         int64
		scope, server, tool string
		method              string
	}
	seen := map[k]int{}
	var out PersistBatch
	for _, r := range b.Rows {
		key := k{r.Step, r.Start, r.Scope, r.Server, r.Tool, r.Method}
		if i, ok := seen[key]; ok {
			out.Rows[i] = r
			continue
		}
		seen[key] = len(out.Rows)
		out.Rows = append(out.Rows, r)
	}
	out.Alerts = b.Alerts
	return out
}

func TestDailyHistory_SurvivesRestart(t *testing.T) {
	m, log := persistingMonitor(t, atDay(-5))
	recordAt(m, atDay(-5), "alpha", "search", 10*time.Millisecond, 10, false)
	recordAt(m, atDay(-2), "alpha", "search", 30*time.Millisecond, 7, true)
	// The current day is saved while it is still going.
	recordAt(m, atDay(0), "alpha", "search", 10*time.Millisecond, 3, false)
	m.Tick(atDay(0).Add(2 * time.Minute))

	saved := upsert(log.merged())
	day := atDay(-2).Unix() - atDay(-2).Unix()%86400
	if findRow(saved.Rows, 86400, day, "tool", "alpha", "search") == nil {
		t.Fatalf("no day row for the tool in %d saved rows", len(saved.Rows))
	}
	if findRow(saved.Rows, 86400, day, "process", "", "") == nil {
		t.Fatal("no day row for the process")
	}

	now := atDay(0).Add(3 * time.Minute)
	m2 := NewMonitor(MonitorConfig{Now: func() time.Time { return now }})
	if err := m2.Restore(saved); err != nil {
		t.Fatal(err)
	}
	m2.Tick(now)
	stats, err := m2.Snapshot().ToolStats(ToolStatsQuery{Window: "7d"})
	if err != nil {
		t.Fatal(err)
	}
	if len(stats) != 1 || stats[0].Calls != 20 || stats[0].Errors != 7 || stats[0].MaxMs < 29 {
		t.Fatalf("7d after restart = %+v, want 20 calls, 7 errors", stats)
	}
	r := mustSeries(t, m2.Snapshot(), SeriesQuery{Metric: "calls_per_s", Window: "7d"})
	if got := seriesTotal(r); int(got+0.5) != 20 {
		t.Fatalf("7d process calls after restart = %v, want 20", got)
	}
}

func TestDailyHistory_RestoreKeepsNinetyDays(t *testing.T) {
	m, log := persistingMonitor(t, atDay(-100))
	recordAt(m, atDay(-100), "alpha", "old", time.Millisecond, 4, false)
	recordAt(m, atDay(-80), "alpha", "kept", time.Millisecond, 4, false)

	// Room for two tools: a tool older than 90 days must not take one.
	now := atDay(0)
	m2 := NewMonitor(MonitorConfig{Now: func() time.Time { return now }, MaxTrackedTools: 2})
	m2.Restore(upsert(log.merged()))
	recordAt(m2, now, "alpha", "fresh", time.Millisecond, 1, false)
	stats, _ := m2.Snapshot().ToolStats(ToolStatsQuery{Window: "90d"})
	names := map[string]uint64{}
	for _, st := range stats {
		names[st.Tool] = st.Calls
	}
	if len(stats) != 2 || names["kept"] != 4 || names["fresh"] != 1 {
		t.Fatalf("90d after restart = %+v, want kept (4) and fresh (1)", stats)
	}
}

func TestCompare_FlagsToolsAgainstTheirBaseline(t *testing.T) {
	m := monitorFrom(atDay(-9))
	for d := -9; d <= -2; d++ { // baseline days
		recordAt(m, atDay(d), "alpha", "slower", 10*time.Millisecond, 20, false)
		recordAt(m, atDay(d), "alpha", "steady", 10*time.Millisecond, 20, false)
		recordAt(m, atDay(d), "alpha", "faster", 80*time.Millisecond, 20, false)
		recordAt(m, atDay(d), "alpha", "failing", 10*time.Millisecond, 20, false)
		recordAt(m, atDay(d), "alpha", "rare", 10*time.Millisecond, 1, false)
	}
	// The last 24 hours.
	recordAt(m, atDay(0), "alpha", "slower", 60*time.Millisecond, 30, false)
	recordAt(m, atDay(0), "alpha", "steady", 10*time.Millisecond, 30, false)
	recordAt(m, atDay(0), "alpha", "faster", 10*time.Millisecond, 30, false)
	recordAt(m, atDay(0), "alpha", "failing", 10*time.Millisecond, 20, true)
	recordAt(m, atDay(0), "alpha", "failing", 10*time.Millisecond, 10, false)
	recordAt(m, atDay(0), "alpha", "rare", 500*time.Millisecond, 1, false)

	res, err := m.Snapshot().Compare(CompareQuery{})
	if err != nil {
		t.Fatal(err)
	}
	if res.BaselineDays != 7 || res.MinCalls != 20 {
		t.Fatalf("defaults: %d baseline days, min calls %d", res.BaselineDays, res.MinCalls)
	}
	got := map[string]ToolComparison{}
	for _, c := range res.Tools {
		got[c.Tool] = c
	}
	for tool, want := range map[string]string{
		"slower": "slower", "steady": "steady", "faster": "faster",
		"failing": "more_errors", "rare": "not_enough_data",
	} {
		if got[tool].Verdict != want {
			t.Errorf("%s: verdict %q, want %q (%+v)", tool, got[tool].Verdict, want, got[tool])
		}
	}
	if c := got["slower"]; c.Baseline.Calls != 140 || c.Current.Calls != 30 || c.P95Change < 0.5 {
		t.Errorf("slower: %+v", c)
	}
	// Problems first.
	if len(res.Tools) == 0 || res.Tools[0].Verdict != "more_errors" && res.Tools[0].Verdict != "slower" {
		t.Errorf("first row is %q; regressions should come first", res.Tools[0].Verdict)
	}
	if res.Process.Current.Calls == 0 || res.Process.Baseline.Calls == 0 {
		t.Errorf("process comparison is empty: %+v", res.Process)
	}
}

func TestCompare_BaselineExcludesTheCurrentWindow(t *testing.T) {
	now := atDay(0)
	m := monitorFrom(atDay(-1))
	// Yesterday overlaps the last 24 hours, so it is not part of the baseline.
	recordAt(m, atDay(-1).Add(2*time.Hour), "alpha", "search", 10*time.Millisecond, 50, false)
	m.Tick(now)
	res, err := m.Snapshot().Compare(CompareQuery{BaselineDays: 3, MinCalls: 1})
	if err != nil {
		t.Fatal(err)
	}
	if len(res.Tools) != 1 || res.Tools[0].Baseline.Calls != 0 {
		t.Fatalf("baseline took calls from the current window: %+v", res.Tools)
	}
	if _, err := m.Snapshot().Compare(CompareQuery{BaselineDays: 89}); err == nil {
		t.Fatal("a baseline longer than the saved history should be refused")
	}
}

// A rate for the slot that is still going is per second of the slot so far,
// so today does not show as a dip on the daily charts.
func TestSeries_CurrentSlotRateUsesElapsedTime(t *testing.T) {
	m := monitorFrom(dayT0)
	now := dayT0.Add(6 * time.Hour) // a quarter of the day
	for i := 0; i < 216; i++ {
		m.RecordCall(call("alpha", "search", time.Millisecond, i%2 == 0))
	}
	m.Tick(now)
	r := mustSeries(t, m.Snapshot(), SeriesQuery{Metric: "calls_per_s", Window: "7d"})
	last := r.Points[len(r.Points)-1]
	elapsed := float64(6*3600 + 1)
	if last.V == nil || *last.V < 216/elapsed*0.99 || *last.V > 216/elapsed*1.01 {
		t.Fatalf("today's calls/s = %v, want 216 calls over %v s (%v)", last.V, elapsed, 216/elapsed)
	}
	e := mustSeries(t, m.Snapshot(), SeriesQuery{Metric: "errors_per_s", Window: "7d", Server: "alpha", Tool: "search"})
	if v := e.Points[len(e.Points)-1].V; v == nil || *v < 108/elapsed*0.99 || *v > 108/elapsed*1.01 {
		t.Fatalf("today's errors/s = %v, want %v", v, 108/elapsed)
	}
}

// Early in a slot the elapsed time is tiny; dividing by it would turn one
// call into a spike. The divisor is at least a quarter of the step.
func TestSeries_CurrentSlotRateHasNoEarlySpike(t *testing.T) {
	m := monitorFrom(dayT0)
	m.RecordCall(call("alpha", "search", time.Millisecond, false))
	m.Tick(dayT0.Add(2 * time.Second))
	for _, w := range []struct {
		window  string
		divisor float64
	}{{"7d", 86400 / 4}, {"1h", 60 / 4}} {
		r := mustSeries(t, m.Snapshot(), SeriesQuery{Metric: "calls_per_s", Window: w.window})
		last := r.Points[len(r.Points)-1]
		if last.V == nil || *last.V > 1/w.divisor*1.001 {
			t.Errorf("%s: one call 2 s into the slot reads %v/s, want at most 1/%v", w.window, last.V, w.divisor)
		}
		if float64(r.LastSeconds) != w.divisor {
			t.Errorf("%s: last_seconds = %d, want the divisor %v", w.window, r.LastSeconds, w.divisor)
		}
	}
}
