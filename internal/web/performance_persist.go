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

// loadPerformanceHistoryFromStore reads the saved trends (daily rows back
// DayRetention days), alert history and alert rules.
func (s *Server) loadPerformanceHistoryFromStore() (capture.PerformanceSeriesBatch, string, error) {
	now := time.Now()
	batch, err := s.store.LoadPerformanceSeries(now.Add(-25*time.Hour),
		now.Add(-performance.DayRetention*24*time.Hour), performance.DefaultAlertHistory)
	if err != nil {
		return batch, "", err
	}
	rules, _, err := s.store.PerformanceSetting(alertRulesSetting)
	return batch, rules, err
}

// restorePerformance loads saved trends, alert history and alert rules into
// the monitor. Start runs it in the background; until it finishes the
// monitor does not save anything (a write could replace a saved row). A
// failed load is retried until it works or ctx ends: restoring nothing would
// let the monitor save today's daily rows over the stored ones.
func (s *Server) restorePerformance(ctx context.Context) {
	if s.store == nil {
		s.monitor.Restore(performance.PersistBatch{})
		return
	}
	load := s.loadPerformanceHistory
	if load == nil {
		load = s.loadPerformanceHistoryFromStore
	}
	type loaded struct {
		batch capture.PerformanceSeriesBatch
		rules string
		err   error
	}
	delay := s.restoreRetryDelay
	if delay <= 0 {
		delay = time.Second
	}
	var l loaded
	for {
		done := make(chan loaded, 1)
		go func() {
			var r loaded
			r.batch, r.rules, r.err = load()
			done <- r
		}()
		select {
		case l = <-done:
		case <-ctx.Done():
			return
		}
		if l.err == nil {
			break
		}
		slog.Warn("performance history not loaded yet; retrying", "error", l.err, "retry_in", delay)
		select {
		case <-time.After(delay):
		case <-ctx.Done():
			return
		}
		delay = min(2*delay, time.Minute)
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
