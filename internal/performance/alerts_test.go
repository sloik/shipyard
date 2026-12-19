package performance

import (
	"testing"
	"time"
)

func TestDefaultAlertRules(t *testing.T) {
	rules := DefaultAlertRules()
	want := []string{"latency_p95", "error_rate", "heap", "goroutines", "capture_drops", "telemetry_drops", "restart_storm"}
	if len(rules) != len(want) {
		t.Fatalf("got %d rules, want %d", len(rules), len(want))
	}
	for i, id := range want {
		if rules[i].ID != id || !rules[i].Enabled || rules[i].Threshold <= 0 && id != "capture_drops" && id != "telemetry_drops" {
			t.Fatalf("rule %d = %+v, want enabled %q", i, rules[i], id)
		}
	}
}

func TestSetAlertRules_Validates(t *testing.T) {
	m := newTestMonitor(t)
	if err := m.SetAlertRules([]AlertRule{{ID: "nope", Threshold: 1, Severity: "warning", Enabled: true}}); err == nil {
		t.Fatal("unknown rule accepted")
	}
	bad := DefaultAlertRules()
	bad[0].Severity = "panic"
	if err := m.SetAlertRules(bad); err == nil {
		t.Fatal("unknown severity accepted")
	}
	bad = DefaultAlertRules()
	bad[0].ForSeconds = -1
	if err := m.SetAlertRules(bad); err == nil {
		t.Fatal("negative duration accepted")
	}
	ok := DefaultAlertRules()
	ok[1].Threshold = 0.5
	if err := m.SetAlertRules(ok); err != nil {
		t.Fatal(err)
	}
	m.Tick(t0)
	if got := m.Snapshot().Rules[1].Threshold; got != 0.5 {
		t.Fatalf("threshold in snapshot = %v", got)
	}
}

// A rule fires only after its condition holds for ForSeconds, and resolves
// once the condition clears. Both transitions are kept in the history.
func TestAlerts_PendingFiringResolved(t *testing.T) {
	now := t0
	m := NewMonitor(MonitorConfig{Now: func() time.Time { return now }})
	rules := DefaultAlertRules()
	for i := range rules {
		rules[i].Enabled = rules[i].ID == "error_rate"
		if rules[i].ID == "error_rate" {
			rules[i].ForSeconds = 10
			rules[i].MinCalls = 4
		}
	}
	if err := m.SetAlertRules(rules); err != nil {
		t.Fatal(err)
	}

	for i := 0; i < 5; i++ {
		m.RecordCall(call("alpha", "slow", time.Second, true))
	}
	m.Tick(now)
	snap := m.Snapshot()
	if len(snap.ActiveAlerts) != 1 || snap.ActiveAlerts[0].State != "pending" {
		t.Fatalf("want one pending alert, got %+v", snap.ActiveAlerts)
	}
	if snap.Summary.Health != "ok" {
		t.Fatalf("pending alert must not change health: %q", snap.Summary.Health)
	}

	now = t0.Add(11 * time.Second)
	m.Tick(now)
	snap = m.Snapshot()
	if len(snap.ActiveAlerts) != 1 || snap.ActiveAlerts[0].State != "firing" || snap.Summary.Health != "degraded" {
		t.Fatalf("want firing + degraded, got %+v health=%q", snap.ActiveAlerts, snap.Summary.Health)
	}

	// The failures age out of the 1-minute window.
	now = t0.Add(2 * time.Minute)
	m.Tick(now)
	snap = m.Snapshot()
	if len(snap.ActiveAlerts) != 0 || snap.Summary.Health != "ok" {
		t.Fatalf("want resolved, got %+v", snap.ActiveAlerts)
	}
	res := snap.Alerts(AlertQuery{})
	if len(res.Recent) != 2 || res.Recent[0].To != "resolved" || res.Recent[1].To != "firing" {
		t.Fatalf("history (newest first) = %+v", res.Recent)
	}
	if got := snap.Events(EventQuery{Kind: "alert"}); len(got.Events) != 2 {
		t.Fatalf("alert transitions are events too: %+v", got.Events)
	}
}

func TestAlerts_CounterRulesFireOnIncrease(t *testing.T) {
	now := t0
	m := NewMonitor(MonitorConfig{Now: func() time.Time { return now }})
	var dropped uint64
	m.SetProviders(Providers{CaptureQueue: func() (int64, uint64) { return 0, dropped }})
	m.Tick(now)
	if len(m.Snapshot().ActiveAlerts) != 0 {
		t.Fatalf("no drops yet: %+v", m.Snapshot().ActiveAlerts)
	}
	dropped = 3
	now = now.Add(time.Second)
	m.Tick(now)
	active := m.Snapshot().ActiveAlerts
	if len(active) != 1 || active[0].RuleID != "capture_drops" || active[0].State != "firing" || active[0].Value != 3 {
		t.Fatalf("want capture_drops firing with value 3, got %+v", active)
	}
}

func TestAlerts_CriticalMakesHealthCritical(t *testing.T) {
	m := newTestMonitor(t)
	rules := DefaultAlertRules()
	for i := range rules {
		if rules[i].ID == "goroutines" {
			rules[i].Threshold = 1 // any process has more than one goroutine
			rules[i].ForSeconds = 0
		}
	}
	if err := m.SetAlertRules(rules); err != nil {
		t.Fatal(err)
	}
	m.Tick(t0)
	if h := m.Snapshot().Summary.Health; h != "critical" {
		t.Fatalf("health = %q, want critical", h)
	}
}
