package performance

import (
	"fmt"
	"testing"
	"time"
)

// BenchmarkMonitorRecordCall is the per-call cost on the request path: one
// non-blocking channel send, from parallel callers, with the monitor draining.
func BenchmarkMonitorRecordCall(b *testing.B) {
	m := NewMonitor(MonitorConfig{})
	stop := make(chan struct{})
	defer close(stop)
	go func() {
		for {
			select {
			case <-stop:
				return
			default:
				m.Tick(time.Now())
			}
		}
	}()
	ev := CallEvent{Server: "stub", Method: "tools/call", Tool: "echo", Duration: 3 * time.Millisecond}
	b.ReportAllocs()
	b.ResetTimer()
	b.RunParallel(func(pb *testing.PB) {
		for pb.Next() {
			m.RecordCall(ev)
		}
	})
}

// loadedMonitor has 500 server/tool keys (20 servers) with a minute of history.
func loadedMonitor() *Monitor {
	now := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
	m := NewMonitor(MonitorConfig{Now: func() time.Time { return now }, EventBuffer: 1 << 14})
	for sec := 0; sec < 60; sec++ {
		for i := 0; i < 500; i++ {
			m.RecordCall(CallEvent{Server: fmt.Sprintf("s%d", i%20), Method: "tools/call",
				Tool: fmt.Sprintf("t%d", i), Duration: time.Duration(i) * time.Millisecond, Failed: i%17 == 0})
		}
		m.Tick(now.Add(time.Duration(sec) * time.Second))
	}
	return m
}

// dailyLoadedMonitor has the same 500 keys with calls on each of 90 days, so
// every day ring is full.
func dailyLoadedMonitor() *Monitor {
	start := time.Date(2026, 9, 21, 12, 0, 0, 0, time.UTC)
	m := NewMonitor(MonitorConfig{Now: func() time.Time { return start }})
	for d := 0; d < DayRetention; d++ {
		for i := 0; i < 500; i++ {
			m.RecordCall(CallEvent{Server: fmt.Sprintf("s%d", i%20), Method: "tools/call",
				Tool: fmt.Sprintf("t%d", i), Duration: time.Duration(i+d) * time.Millisecond, Failed: i%17 == 0})
		}
		m.Tick(start.Add(time.Duration(d) * 24 * time.Hour))
	}
	return m
}

// BenchmarkMonitorTick is the once-a-second work of the monitor goroutine:
// drain, sample runtime/metrics, evaluate alerts, publish a snapshot.
func BenchmarkMonitorTick(b *testing.B) {
	m := loadedMonitor()
	now := m.Snapshot().Time
	b.ReportAllocs()
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		m.RecordCall(CallEvent{Server: "s1", Method: "tools/call", Tool: "t1", Duration: time.Millisecond})
		m.Tick(now.Add(time.Duration(i) * time.Second))
	}
}

// BenchmarkSnapshotQueries measures what a dashboard or MCP read costs.
func BenchmarkSnapshotQueries(b *testing.B) {
	snap := loadedMonitor().Snapshot()
	b.Run("series_15m_1s", func(b *testing.B) {
		b.ReportAllocs()
		for i := 0; i < b.N; i++ {
			if _, err := snap.Series(SeriesQuery{Metric: "latency_p95_ms", Window: "15m", StepSeconds: 1}); err != nil {
				b.Fatal(err)
			}
		}
	})
	b.Run("series_24h_gauge", func(b *testing.B) {
		b.ReportAllocs()
		for i := 0; i < b.N; i++ {
			if _, err := snap.Series(SeriesQuery{Metric: "heap_bytes", Window: "24h"}); err != nil {
				b.Fatal(err)
			}
		}
	})
	b.Run("tool_stats_500_keys", func(b *testing.B) {
		b.ReportAllocs()
		for i := 0; i < b.N; i++ {
			if _, err := snap.ToolStats(ToolStatsQuery{Window: "1h", Sort: "p95"}); err != nil {
				b.Fatal(err)
			}
		}
	})
	daily := dailyLoadedMonitor().Snapshot()
	b.Run("tool_stats_90d_500_keys", func(b *testing.B) {
		b.ReportAllocs()
		for i := 0; i < b.N; i++ {
			if _, err := daily.ToolStats(ToolStatsQuery{Window: "90d", Sort: "p95"}); err != nil {
				b.Fatal(err)
			}
		}
	})
	b.Run("series_90d_tool", func(b *testing.B) {
		b.ReportAllocs()
		for i := 0; i < b.N; i++ {
			if _, err := daily.Series(SeriesQuery{Metric: "latency_p95_ms", Window: "90d", Tool: "t7"}); err != nil {
				b.Fatal(err)
			}
		}
	})
	b.Run("compare_500_keys_90d", func(b *testing.B) {
		b.ReportAllocs()
		for i := 0; i < b.N; i++ {
			if _, err := daily.Compare(CompareQuery{BaselineDays: MaxBaselineDays, Limit: 200}); err != nil {
				b.Fatal(err)
			}
		}
	})
	b.Run("events_500", func(b *testing.B) {
		b.ReportAllocs()
		for i := 0; i < b.N; i++ {
			snap.Events(EventQuery{Limit: 500})
		}
	})
}
