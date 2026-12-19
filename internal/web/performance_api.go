package web

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"net/url"
	"strconv"
	"time"

	"github.com/sloik/shipyard/internal/performance"
)

// The performance dashboard and the MCP query tools read the monitor's latest
// immutable snapshot (ADR-006). No handler here touches the capture store or
// waits for the monitor, so none can slow tool calls.

// Monitor returns the server's performance monitor.
func (s *Server) Monitor() *performance.Monitor {
	return s.monitor
}

// newMonitor creates the monitor with providers that read other parts of the
// server. Providers run on the monitor goroutine once a second.
func (s *Server) newMonitor() *performance.Monitor {
	m := performance.NewMonitor(performance.MonitorConfig{})
	m.OnPersist(s.persistPerformance)
	m.SetProviders(performance.Providers{
		CaptureQueue: func() (int64, uint64) {
			if s.store == nil {
				return 0, 0
			}
			return s.store.CaptureQueueStats()
		},
		ChildRestarts: func() int64 {
			if s.proxies == nil {
				return 0
			}
			var total int64
			for _, srv := range s.proxies.Servers() {
				total += int64(srv.RestartCount)
			}
			return total
		},
		WSClients: func() int {
			if s.hub == nil {
				return 0
			}
			return s.hub.ClientCount()
		},
	})
	m.OnPublish(s.publishPerformance)
	return m
}

// performanceMessage is pushed to dashboard clients once a second.
type performanceMessage struct {
	Type         string              `json:"type"`
	Time         time.Time           `json:"time"`
	Summary      performance.Summary `json:"summary"`
	ActiveAlerts []performance.Alert `json:"active_alerts"`
}

// publishPerformance runs on the monitor goroutine. Hub.Broadcast never waits:
// it skips clients whose buffer is full.
func (s *Server) publishPerformance(snap *performance.Snapshot) {
	if s.hub == nil || s.hub.ClientCount() == 0 {
		return
	}
	data, err := json.Marshal(performanceMessage{Type: "performance", Time: snap.Time,
		Summary: snap.Summary, ActiveAlerts: nonNilAlerts(snap.ActiveAlerts)})
	if err != nil {
		slog.Debug("performance message not sent", "error", err)
		return
	}
	s.hub.Broadcast(data)
}

func nonNilAlerts(a []performance.Alert) []performance.Alert {
	if a == nil {
		return []performance.Alert{}
	}
	return a
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func writeJSONError(w http.ResponseWriter, err error, extra map[string]any) {
	body := map[string]any{"error": err.Error()}
	for k, v := range extra {
		body[k] = v
	}
	writeJSON(w, http.StatusBadRequest, body)
}

// GET /api/performance/summary
func (s *Server) handlePerformanceSummary(w http.ResponseWriter, _ *http.Request) {
	snap := s.monitor.Snapshot()
	writeJSON(w, http.StatusOK, map[string]any{
		"time":          snap.Time,
		"summary":       snap.Summary,
		"active_alerts": nonNilAlerts(snap.ActiveAlerts),
	})
}

// GET /api/performance/series?metric=&server=&tool=&window=&step=
func (s *Server) handlePerformanceSeries(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	step, err := intParam(q, "step", 0)
	if err != nil {
		writeJSONError(w, err, nil)
		return
	}
	if q.Get("metric") == "" {
		writeJSONError(w, fmt.Errorf("metric is required"), map[string]any{"metrics": performance.MetricNames()})
		return
	}
	res, err := s.monitor.Snapshot().Series(performance.SeriesQuery{
		Metric: q.Get("metric"), Server: q.Get("server"), Tool: q.Get("tool"),
		Window: q.Get("window"), StepSeconds: step,
	})
	if err != nil {
		writeJSONError(w, err, map[string]any{"metrics": performance.MetricNames()})
		return
	}
	writeJSON(w, http.StatusOK, res)
}

// GET /api/performance/tools?server=&tool=&window=&sort=&limit=
func (s *Server) handlePerformanceTools(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	limit, err := intParam(q, "limit", 0)
	if err != nil {
		writeJSONError(w, err, nil)
		return
	}
	stats, err := s.monitor.Snapshot().ToolStats(performance.ToolStatsQuery{
		Server: q.Get("server"), Tool: q.Get("tool"), Window: q.Get("window"),
		Sort: q.Get("sort"), Limit: limit,
	})
	if err != nil {
		writeJSONError(w, err, nil)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"tools": stats})
}

// GET /api/performance/compare?server=&tool=&baseline_days=&min_calls=&limit=
func (s *Server) handlePerformanceCompare(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	var cq performance.CompareQuery
	var err error
	for _, p := range []struct {
		name string
		dst  *int
	}{{"baseline_days", &cq.BaselineDays}, {"min_calls", &cq.MinCalls}, {"limit", &cq.Limit}} {
		if *p.dst, err = intParam(q, p.name, 0); err != nil {
			writeJSONError(w, err, nil)
			return
		}
	}
	cq.Server, cq.Tool = q.Get("server"), q.Get("tool")
	res, err := s.monitor.Snapshot().Compare(cq)
	if err != nil {
		writeJSONError(w, err, nil)
		return
	}
	writeJSON(w, http.StatusOK, res)
}

// GET /api/performance/events?kind=&server=&tool=&status=&since=&until=&limit=&cursor=
func (s *Server) handlePerformanceEvents(w http.ResponseWriter, r *http.Request) {
	eq, err := eventQueryFromValues(r.URL.Query())
	if err != nil {
		writeJSONError(w, err, nil)
		return
	}
	writeJSON(w, http.StatusOK, s.monitor.Snapshot().Events(eq))
}

func eventQueryFromValues(q url.Values) (performance.EventQuery, error) {
	var eq performance.EventQuery
	var err error
	if eq.Limit, err = intParam(q, "limit", 0); err != nil {
		return eq, err
	}
	cursor, err := intParam(q, "cursor", 0)
	if err != nil {
		return eq, err
	}
	if cursor > 0 {
		eq.Cursor = uint64(cursor)
	}
	if eq.Since, err = timeParam(q, "since"); err != nil {
		return eq, err
	}
	if eq.Until, err = timeParam(q, "until"); err != nil {
		return eq, err
	}
	eq.Kind, eq.Server, eq.Tool, eq.Status = q.Get("kind"), q.Get("server"), q.Get("tool"), q.Get("status")
	return eq, nil
}

// GET /api/performance/alerts?state=&since=&limit=
func (s *Server) handlePerformanceAlerts(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	limit, err := intParam(q, "limit", 0)
	if err != nil {
		writeJSONError(w, err, nil)
		return
	}
	since, err := timeParam(q, "since")
	if err != nil {
		writeJSONError(w, err, nil)
		return
	}
	writeJSON(w, http.StatusOK, s.monitor.Snapshot().Alerts(performance.AlertQuery{
		State: q.Get("state"), Since: since, Limit: limit,
	}))
}

// PUT /api/performance/alerts/rules with a JSON array of rules.
func (s *Server) handlePerformanceAlertRulesPut(w http.ResponseWriter, r *http.Request) {
	var rules []performance.AlertRule
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10)).Decode(&rules); err != nil {
		writeJSONError(w, fmt.Errorf("invalid JSON: %w", err), nil)
		return
	}
	if err := s.monitor.SetAlertRules(rules); err != nil {
		writeJSONError(w, err, nil)
		return
	}
	s.saveAlertRules()
	writeJSON(w, http.StatusOK, map[string]any{"rules": s.monitor.AlertRules()})
}

func intParam(q url.Values, name string, def int) (int, error) {
	v := q.Get(name)
	if v == "" {
		return def, nil
	}
	n, err := strconv.Atoi(v)
	if err != nil {
		return 0, fmt.Errorf("%s must be an integer", name)
	}
	return n, nil
}

// timeParam accepts RFC 3339 or unix seconds.
func timeParam(q url.Values, name string) (time.Time, error) {
	v := q.Get(name)
	if v == "" {
		return time.Time{}, nil
	}
	if t, err := time.Parse(time.RFC3339, v); err == nil {
		return t, nil
	}
	if n, err := strconv.ParseInt(v, 10, 64); err == nil {
		return time.Unix(n, 0).UTC(), nil
	}
	return time.Time{}, fmt.Errorf("%s must be RFC 3339 or unix seconds", name)
}
