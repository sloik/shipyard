package web

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/sloik/shipyard/internal/performance"
)

func perfCall(server, tool string, d time.Duration, failed bool) performance.CallEvent {
	return performance.CallEvent{Server: server, Method: "tools/call", Tool: tool, Duration: d, Failed: failed}
}

func getJSON(t *testing.T, h http.HandlerFunc, url string, want int, out any) {
	t.Helper()
	w := httptest.NewRecorder()
	h(w, httptest.NewRequest(http.MethodGet, url, nil))
	if w.Code != want {
		t.Fatalf("GET %s: status %d, want %d: %s", url, w.Code, want, w.Body.String())
	}
	if out != nil {
		if err := json.Unmarshal(w.Body.Bytes(), out); err != nil {
			t.Fatalf("GET %s: decode: %v: %s", url, err, w.Body.String())
		}
	}
}

func TestPerformanceSummaryEndpoint(t *testing.T) {
	srv := newTestServer(t)
	srv.Monitor().RecordCall(perfCall("alpha", "search", 10*time.Millisecond, false))
	srv.Monitor().RecordCall(perfCall("alpha", "search", 10*time.Millisecond, true))
	srv.Monitor().Tick(time.Now())

	var resp struct {
		Summary      performance.Summary `json:"summary"`
		ActiveAlerts []performance.Alert `json:"active_alerts"`
		Time         time.Time           `json:"time"`
	}
	getJSON(t, srv.handlePerformanceSummary, "/api/performance/summary", http.StatusOK, &resp)
	if resp.Summary.Calls1m != 2 || resp.Summary.Errors1m != 1 || resp.Summary.Health == "" || resp.Time.IsZero() {
		t.Fatalf("summary = %+v", resp)
	}
}

func TestPerformanceSeriesEndpoint(t *testing.T) {
	srv := newTestServer(t)
	srv.Monitor().RecordCall(perfCall("alpha", "search", 10*time.Millisecond, false))
	srv.Monitor().Tick(time.Now())

	getJSON(t, srv.handlePerformanceSeries, "/api/performance/series?metric=nope", http.StatusBadRequest, nil)
	getJSON(t, srv.handlePerformanceSeries, "/api/performance/series?metric=goroutines&step=abc", http.StatusBadRequest, nil)

	var res performance.SeriesResult
	getJSON(t, srv.handlePerformanceSeries, "/api/performance/series?metric=calls_per_s&server=alpha&tool=search&window=1h", http.StatusOK, &res)
	if res.Metric != "calls_per_s" || res.Window != "1h" || len(res.Points) != 60 {
		t.Fatalf("series = %+v (points %d)", res, len(res.Points))
	}

	var catalog struct {
		Metrics []string `json:"metrics"`
	}
	getJSON(t, srv.handlePerformanceSeries, "/api/performance/series", http.StatusBadRequest, &catalog)
	if len(catalog.Metrics) == 0 {
		t.Fatal("a missing metric should list the valid ones")
	}
}

func TestPerformanceToolsAndEventsEndpoints(t *testing.T) {
	srv := newTestServer(t)
	srv.Monitor().RecordCall(perfCall("alpha", "search", 10*time.Millisecond, false))
	srv.Monitor().RecordCall(perfCall("beta", "fetch", 900*time.Millisecond, true))
	srv.Monitor().Tick(time.Now())

	var tools struct {
		Tools []performance.ToolStat `json:"tools"`
	}
	getJSON(t, srv.handlePerformanceTools, "/api/performance/tools?sort=p95&window=15m", http.StatusOK, &tools)
	if len(tools.Tools) != 2 || tools.Tools[0].Tool != "fetch" {
		t.Fatalf("tools by p95 = %+v", tools.Tools)
	}
	getJSON(t, srv.handlePerformanceTools, "/api/performance/tools?sort=bogus", http.StatusBadRequest, nil)

	var events performance.EventPage
	getJSON(t, srv.handlePerformanceEvents, "/api/performance/events?status=error&limit=5", http.StatusOK, &events)
	if len(events.Events) != 1 || events.Events[0].Server != "beta" {
		t.Fatalf("events = %+v", events)
	}
	getJSON(t, srv.handlePerformanceEvents, "/api/performance/events?since=yesterday", http.StatusBadRequest, nil)
}

func TestPerformanceAlertsEndpointAndRules(t *testing.T) {
	srv := newTestServer(t)
	srv.Monitor().Tick(time.Now())

	var alerts performance.AlertsResult
	getJSON(t, srv.handlePerformanceAlerts, "/api/performance/alerts", http.StatusOK, &alerts)
	if len(alerts.Rules) != len(performance.DefaultAlertRules()) {
		t.Fatalf("rules = %+v", alerts.Rules)
	}

	put := func(body string) *httptest.ResponseRecorder {
		w := httptest.NewRecorder()
		srv.handlePerformanceAlertRulesPut(w, httptest.NewRequest(http.MethodPut, "/api/performance/alerts/rules", strings.NewReader(body)))
		return w
	}
	if w := put(`[{"id":"nope","threshold":1,"severity":"warning","enabled":true}]`); w.Code != http.StatusBadRequest {
		t.Fatalf("unknown rule: status %d", w.Code)
	}
	if w := put(`not json`); w.Code != http.StatusBadRequest {
		t.Fatalf("bad JSON: status %d", w.Code)
	}
	w := put(`[{"id":"heap","threshold":2048,"for_seconds":5,"severity":"critical","enabled":false}]`)
	if w.Code != http.StatusOK {
		t.Fatalf("valid rule: status %d: %s", w.Code, w.Body.String())
	}
	for _, r := range srv.Monitor().AlertRules() {
		if r.ID == "heap" && (r.Threshold != 2048 || r.Enabled || r.Severity != "critical") {
			t.Fatalf("heap rule not updated: %+v", r)
		}
	}
}

// Alert rules are part of the settings, next to the secrets backend.
func TestSettingsIncludePerformanceAlertRules(t *testing.T) {
	srv := newTestServer(t)
	var resp settingsResponse
	getJSON(t, srv.handleSettingsGet, "/api/settings", http.StatusOK, &resp)
	if len(resp.PerformanceAlerts) != len(performance.DefaultAlertRules()) {
		t.Fatalf("settings performance_alerts = %+v", resp.PerformanceAlerts)
	}

	w := httptest.NewRecorder()
	srv.handleSettingsPost(w, httptest.NewRequest(http.MethodPost, "/api/settings",
		strings.NewReader(`{"performance_alerts":[{"id":"goroutines","threshold":9000,"for_seconds":10,"severity":"critical","enabled":true}]}`)))
	if w.Code != http.StatusOK {
		t.Fatalf("POST settings with alert rules only: %d %s", w.Code, w.Body.String())
	}
	for _, r := range srv.Monitor().AlertRules() {
		if r.ID == "goroutines" && r.Threshold != 9000 {
			t.Fatalf("goroutines rule not updated: %+v", r)
		}
	}

	w = httptest.NewRecorder()
	srv.handleSettingsPost(w, httptest.NewRequest(http.MethodPost, "/api/settings", strings.NewReader(`{}`)))
	if w.Code != http.StatusBadRequest {
		t.Fatalf("empty settings POST: status %d, want 400", w.Code)
	}
}

// Every HTTP request is counted by the monitor, and the in-flight gauge
// returns to zero.
func TestInstrumentHTTP_RecordsIntoMonitor(t *testing.T) {
	srv := newTestServer(t)
	h := srv.instrumentHTTP(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	}))
	for i := 0; i < 3; i++ {
		h.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/ping", nil))
	}
	srv.Monitor().Tick(time.Now())
	s := srv.Monitor().Snapshot().Summary
	if s.HTTPRequests1m != 3 || s.HTTPInflight != 0 {
		t.Fatalf("summary = %+v", s)
	}
}

// The dashboard gets one "performance" message per published snapshot over
// the existing hub.
func TestMonitorPublishesToWebSocketHub(t *testing.T) {
	srv := newTestServer(t)
	ch := srv.hub.Subscribe()
	defer srv.hub.Unsubscribe(ch)
	if got := srv.hub.ClientCount(); got != 1 {
		t.Fatalf("ClientCount = %d, want 1", got)
	}

	srv.Monitor().Tick(time.Now())
	select {
	case raw := <-ch:
		var msg struct {
			Type    string              `json:"type"`
			Summary performance.Summary `json:"summary"`
			Gauges  map[string]float64  `json:"gauges"`
		}
		if err := json.Unmarshal(raw, &msg); err != nil {
			t.Fatal(err)
		}
		if msg.Type != "performance" || msg.Summary.Health == "" || msg.Summary.WSClients != 1 {
			t.Fatalf("message = %s", raw)
		}
	case <-time.After(time.Second):
		t.Fatal("no performance message published")
	}
}

func TestPerformanceCompareEndpoint(t *testing.T) {
	srv := newTestServer(t)
	srv.Monitor().RecordCall(perfCall("alpha", "search", 10*time.Millisecond, false))
	srv.Monitor().Tick(time.Now())

	var res performance.CompareResult
	getJSON(t, srv.handlePerformanceCompare, "/api/performance/compare?baseline_days=14&min_calls=1&server=alpha", http.StatusOK, &res)
	if res.BaselineDays != 14 || len(res.Tools) != 1 || res.Tools[0].Verdict == "" {
		t.Fatalf("compare = %+v", res)
	}
	getJSON(t, srv.handlePerformanceCompare, "/api/performance/compare?baseline_days=abc", http.StatusBadRequest, nil)
	getJSON(t, srv.handlePerformanceCompare, "/api/performance/compare?baseline_days=400", http.StatusBadRequest, nil)
}
