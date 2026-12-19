package web

import (
	"context"
	"encoding/json"
	"log/slog"
	"time"

	"github.com/sloik/shipyard/internal/capture"
	"github.com/sloik/shipyard/internal/performance"
)

// Saving the performance monitor's trends, alert history and alert rules
// (ADR-006 decision 8). The monitor hands out a batch once a minute; it is
// queued here and written by the 5-second background rollup writer
// (performance_rollup.go), never on the request path. At startup the saved
// data is loaded in the background and merged into the monitor.

const (
	// maxQueuedPerformanceBatches bounds the queue while the store is slow:
	// two hours of minutes. When it is full the oldest batch is dropped.
	maxQueuedPerformanceBatches = 120

	alertRulesSetting = "alert_rules"
)

// persistPerformance queues a batch for the background writer. It never
// waits for the store.
func (s *Server) persistPerformance(b performance.PersistBatch) {
	if s.store == nil {
		return
	}
	batch := capture.PerformanceSeriesBatch{Rows: make([]capture.PerformanceSeriesRow, 0, len(b.Rows))}
	for _, r := range b.Rows {
		batch.Rows = append(batch.Rows, capture.PerformanceSeriesRow{Step: r.Step, Start: r.Start, Scope: r.Scope,
			Server: r.Server, Method: r.Method, Tool: r.Tool, Data: string(r.Data)})
	}
	for _, a := range b.Alerts {
		data, err := json.Marshal(a)
		if err != nil {
			continue
		}
		batch.Alerts = append(batch.Alerts, capture.PerformanceAlertRow{Time: a.Time, Data: string(data)})
	}

	rb := &s.rollups
	rb.mu.Lock()
	defer rb.mu.Unlock()
	if len(rb.series) >= maxQueuedPerformanceBatches {
		rb.series = rb.series[1:]
		rb.seriesDropped++
	}
	rb.series = append(rb.series, batch)
	s.scheduleRollupFlushLocked()
}

// requeuePerformance puts back what a failed flush could not write, ahead of
// anything queued since. A setting queued since is newer and wins. The queue
// bound still applies; the oldest batches go first.
func (s *Server) requeuePerformance(series []capture.PerformanceSeriesBatch, settings map[string]string) {
	rb := &s.rollups
	rb.mu.Lock()
	defer rb.mu.Unlock()
	merged := append(series, rb.series...)
	if over := len(merged) - maxQueuedPerformanceBatches; over > 0 {
		merged = merged[over:]
		rb.seriesDropped += uint64(over)
	}
	rb.series = merged
	for k, v := range settings {
		if rb.settings == nil {
			rb.settings = make(map[string]string)
		}
		if _, newer := rb.settings[k]; !newer {
			rb.settings[k] = v
		}
	}
	s.scheduleRollupFlushLocked()
}

// saveAlertRules queues the current alert rules for the background writer
// and marks them as changed in this run.
func (s *Server) saveAlertRules() {
	s.alertRulesChanged.Store(true)
	if s.store == nil {
		return
	}
	data, err := json.Marshal(s.monitor.AlertRules())
	if err != nil {
		return
	}
	rb := &s.rollups
	rb.mu.Lock()
	defer rb.mu.Unlock()
	if rb.settings == nil {
		rb.settings = make(map[string]string)
	}
	rb.settings[alertRulesSetting] = string(data)
	s.scheduleRollupFlushLocked()
}

// restorePerformance loads saved trends, alert history and alert rules into
// the monitor. Start runs it in the background; until it finishes the
// monitor does not save anything (a write could replace a saved row).
func (s *Server) restorePerformance(ctx context.Context) {
	if s.store == nil {
		s.monitor.Restore(performance.PersistBatch{})
		return
	}
	type loaded struct {
		batch capture.PerformanceSeriesBatch
		rules string
		err   error
	}
	done := make(chan loaded, 1)
	go func() {
		var l loaded
		l.batch, l.err = s.store.LoadPerformanceSeries(time.Now().Add(-25*time.Hour), performance.DefaultAlertHistory)
		if l.err == nil {
			l.rules, _, l.err = s.store.PerformanceSetting(alertRulesSetting)
		}
		done <- l
	}()
	var l loaded
	select {
	case l = <-done:
	case <-ctx.Done():
		return
	}
	if l.err != nil {
		slog.Warn("performance history not restored", "error", l.err)
	}

	saved := performance.PersistBatch{Rows: make([]performance.PersistRow, 0, len(l.batch.Rows))}
	for _, r := range l.batch.Rows {
		saved.Rows = append(saved.Rows, performance.PersistRow{Step: r.Step, Start: r.Start, Scope: r.Scope,
			Server: r.Server, Method: r.Method, Tool: r.Tool, Data: json.RawMessage(r.Data)})
	}
	for _, a := range l.batch.Alerts {
		var t performance.AlertTransition
		if err := json.Unmarshal([]byte(a.Data), &t); err == nil {
			saved.Alerts = append(saved.Alerts, t)
		}
	}
	if err := s.monitor.Restore(saved); err != nil {
		slog.Warn("some performance history was not restored", "error", err)
	}

	if l.rules != "" && !s.alertRulesChanged.Load() {
		var rules []performance.AlertRule
		if err := json.Unmarshal([]byte(l.rules), &rules); err != nil {
			slog.Warn("saved alert rules not restored", "error", err)
			return
		}
		if err := s.monitor.SetAlertRules(knownRules(rules, s.monitor.AlertRules())); err != nil {
			slog.Warn("saved alert rules not restored", "error", err)
		}
	}
}

// knownRules drops saved rules that this version no longer has.
func knownRules(saved, current []performance.AlertRule) []performance.AlertRule {
	known := make(map[string]bool, len(current))
	for _, r := range current {
		known[r.ID] = true
	}
	out := saved[:0:0]
	for _, r := range saved {
		if known[r.ID] {
			out = append(out, r)
		}
	}
	return out
}
