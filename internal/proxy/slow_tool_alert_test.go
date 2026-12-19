package proxy

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/sloik/shipyard/internal/performance"
	"github.com/sloik/shipyard/internal/web"
)

// A slow tool on a real child process, called through the manager, fires the
// p95 latency alert, and an MCP client sees it through performance_alerts and
// tool_stats.
func TestSlowStubToolFiresLatencyAlertSeenThroughMCP(t *testing.T) {
	if testing.Short() {
		t.Skip("builds and runs a child process")
	}
	store, _ := newBenchStore(t)
	mgr := startManagedStub(t, buildStubChild(t), store)
	srv := web.NewServer(0, store, web.NewHub())
	srv.SetProxyManager(mgr)
	handler, err := srv.Handler()
	if err != nil {
		t.Fatal(err)
	}

	// Lower the p95 threshold through the API, as a user would in Settings.
	rules := srv.Monitor().AlertRules()
	for i := range rules {
		if rules[i].ID == "latency_p95" {
			rules[i].Threshold, rules[i].MinCalls, rules[i].ForSeconds = 100, 3, 0
		}
	}
	body, _ := json.Marshal(rules)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodPut, "/api/performance/alerts/rules", bytes.NewReader(body)))
	if rec.Code != http.StatusOK {
		t.Fatalf("PUT rules: %d %s", rec.Code, rec.Body.String())
	}

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	for i := 0; i < 4; i++ {
		if _, err := mgr.SendRequest(ctx, "stub", "tools/call",
			json.RawMessage(`{"name":"slow","arguments":{"ms":250}}`)); err != nil {
			t.Fatalf("slow call %d: %v", i, err)
		}
	}
	srv.Monitor().Tick(time.Now())

	res, err := srv.DispatchSelf(ctx, "performance_alerts", json.RawMessage(`{"state":"firing"}`))
	if err != nil {
		t.Fatal(err)
	}
	var alerts performance.AlertsResult
	remarshal(t, res["structuredContent"], &alerts)
	var fired bool
	for _, a := range alerts.Active {
		fired = fired || a.RuleID == "latency_p95" && a.State == "firing" && a.Value >= 250
	}
	if !fired {
		t.Fatalf("latency_p95 did not fire: %+v", alerts.Active)
	}

	res, err = srv.DispatchSelf(ctx, "tool_stats", json.RawMessage(`{"server":"stub","tool":"slow"}`))
	if err != nil {
		t.Fatal(err)
	}
	var stats struct {
		Tools []performance.ToolStat `json:"tools"`
	}
	remarshal(t, res["structuredContent"], &stats)
	if len(stats.Tools) != 1 || stats.Tools[0].Calls != 4 || stats.Tools[0].MaxMs < 250 {
		t.Fatalf("tool_stats for the slow tool = %+v", stats.Tools)
	}
}

func remarshal(t *testing.T, in, out any) {
	t.Helper()
	b, err := json.Marshal(in)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(b, out); err != nil {
		t.Fatalf("decode %s: %v", b, err)
	}
}
