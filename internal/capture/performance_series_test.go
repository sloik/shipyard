package capture

import (
	"strconv"
	"testing"
	"time"
)

func seriesKey(r PerformanceSeriesRow) string {
	return strconv.FormatInt(r.Step, 10) + "/" + strconv.FormatInt(r.Start, 10) + "/" + r.Scope + "/" + r.Server + "/" + r.Method + "/" + r.Tool
}

func TestPerformanceSeries_ApplyLoadReplaceAndPrune(t *testing.T) {
	s := newTestStore(t)
	now := time.Unix(1_800_000_000, 0)
	sec := now.Unix()
	hour := sec - sec%3600

	first := PerformanceSeriesBatch{
		Rows: []PerformanceSeriesRow{
			{Step: 60, Start: sec - 120, Scope: "process", Data: `{"p":1}`},
			{Step: 60, Start: sec - 60, Scope: "tool", Server: "alpha", Method: "tools/call", Tool: "search", Data: `{"t":1}`},
			{Step: 3600, Start: hour, Scope: "tool", Server: "alpha", Method: "tools/call", Tool: "search", Data: `{"h":1}`},
			// Per-key minute rows are only needed for the last hour.
			{Step: 60, Start: sec - 3*3600, Scope: "server", Server: "alpha", Data: `{"old":1}`},
			// Everything else is kept for 25 hours.
			{Step: 60, Start: sec - 26*3600, Scope: "process", Data: `{"old":2}`},
			{Step: 3600, Start: hour - 26*3600, Scope: "tool", Server: "alpha", Method: "tools/call", Tool: "search", Data: `{"old":3}`},
		},
		Alerts: []PerformanceAlertRow{
			{Time: now.Add(-3 * time.Minute), Data: `{"a":1}`},
			{Time: now.Add(-2 * time.Minute), Data: `{"a":2}`},
		},
	}
	if err := s.ApplyPerformanceSeries(first, now); err != nil {
		t.Fatalf("apply: %v", err)
	}
	// A later write of the same period replaces it.
	second := PerformanceSeriesBatch{
		Rows: []PerformanceSeriesRow{
			{Step: 60, Start: sec - 60, Scope: "tool", Server: "alpha", Method: "tools/call", Tool: "search", Data: `{"t":2}`},
		},
		Alerts: []PerformanceAlertRow{{Time: now.Add(-time.Minute), Data: `{"a":3}`}},
	}
	if err := s.ApplyPerformanceSeries(second, now); err != nil {
		t.Fatalf("apply: %v", err)
	}

	got, err := s.LoadPerformanceSeries(now.Add(-25*time.Hour), 2)
	if err != nil {
		t.Fatalf("load: %v", err)
	}
	rows := map[string]string{}
	for _, r := range got.Rows {
		rows[seriesKey(r)] = r.Data
	}
	want := map[string]string{
		seriesKey(first.Rows[0]): `{"p":1}`,
		seriesKey(first.Rows[1]): `{"t":2}`,
		seriesKey(first.Rows[2]): `{"h":1}`,
	}
	if len(rows) != len(want) {
		t.Fatalf("rows = %v, want %v", rows, want)
	}
	for k, v := range want {
		if rows[k] != v {
			t.Fatalf("row %s = %q, want %q (all: %v)", k, rows[k], v, rows)
		}
	}
	if len(got.Alerts) != 2 || got.Alerts[0].Data != `{"a":2}` || got.Alerts[1].Data != `{"a":3}` {
		t.Fatalf("alerts = %+v, want the newest two, oldest first", got.Alerts)
	}
	if !got.Alerts[1].Time.Equal(now.Add(-time.Minute)) {
		t.Fatalf("alert time = %v", got.Alerts[1].Time)
	}
}

func TestPerformanceSeries_AlertHistoryIsBounded(t *testing.T) {
	s := newTestStore(t)
	now := time.Unix(1_800_000_000, 0)
	var b PerformanceSeriesBatch
	for i := 0; i < PerformanceAlertRetention+50; i++ {
		b.Alerts = append(b.Alerts, PerformanceAlertRow{Time: now.Add(time.Duration(i) * time.Second), Data: strconv.Itoa(i)})
	}
	if err := s.ApplyPerformanceSeries(b, now); err != nil {
		t.Fatal(err)
	}
	got, err := s.LoadPerformanceSeries(time.Time{}, PerformanceAlertRetention+100)
	if err != nil {
		t.Fatal(err)
	}
	if len(got.Alerts) != PerformanceAlertRetention || got.Alerts[0].Data != "50" {
		t.Fatalf("kept %d alerts starting at %q, want %d starting at 50", len(got.Alerts), got.Alerts[0].Data, PerformanceAlertRetention)
	}
}

func TestPerformanceSettings(t *testing.T) {
	s := newTestStore(t)
	if _, ok, err := s.PerformanceSetting("alert_rules"); err != nil || ok {
		t.Fatalf("missing setting: ok=%v err=%v", ok, err)
	}
	for _, v := range []string{`[1]`, `[2]`} {
		if err := s.SetPerformanceSetting("alert_rules", v); err != nil {
			t.Fatal(err)
		}
		got, ok, err := s.PerformanceSetting("alert_rules")
		if err != nil || !ok || got != v {
			t.Fatalf("setting = %q %v %v, want %q", got, ok, err, v)
		}
	}
}
