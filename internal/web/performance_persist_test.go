package web

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"testing"
	"time"

	"github.com/sloik/shipyard/internal/capture"
	"github.com/sloik/shipyard/internal/performance"
)

func openStoreAt(t *testing.T, dir string) *capture.Store {
	t.Helper()
	store, err := capture.NewStore(filepath.Join(dir, "test.db"), filepath.Join(dir, "test.jsonl"))
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	return store
}

func putRules(t *testing.T, srv *Server, rules []performance.AlertRule) {
	t.Helper()
	body, _ := json.Marshal(rules)
	w := httptest.NewRecorder()
	srv.handlePerformanceAlertRulesPut(w, httptest.NewRequest(http.MethodPut, "/api/performance/alerts/rules", bytes.NewReader(body)))
	if w.Code != http.StatusOK {
		t.Fatalf("PUT rules: %d %s", w.Code, w.Body.String())
	}
}

// Trends, alert history and alert thresholds survive a restart of Shipyard.
func TestPerformanceHistorySurvivesServerRestart(t *testing.T) {
	dir := t.TempDir()
	ctx := context.Background()

	storeA := openStoreAt(t, dir)
	a := NewServer(9999, storeA, NewHub())
	a.restorePerformance(ctx) // nothing saved yet

	rules := a.Monitor().AlertRules()
	for i := range rules {
		if rules[i].ID == "error_rate" {
			rules[i].Threshold, rules[i].MinCalls, rules[i].ForSeconds = 0, 1, 0
		}
	}
	putRules(t, a, rules)

	now := time.Now()
	a.Monitor().RecordCall(perfCall("alpha", "search", 10*time.Millisecond, false))
	a.Monitor().RecordCall(perfCall("alpha", "search", 30*time.Millisecond, true))
	a.Monitor().Tick(now)
	a.Monitor().Tick(now.Add(61 * time.Second)) // the minute is over
	if err := a.flushPerformanceRollups(); err != nil {
		t.Fatalf("flush: %v", err)
	}
	storeA.Close()

	storeB := openStoreAt(t, dir)
	t.Cleanup(func() { storeB.Close() })
	b := NewServer(9999, storeB, NewHub())
	b.restorePerformance(ctx)
	snap := b.Monitor().Snapshot()

	stats, err := snap.ToolStats(performance.ToolStatsQuery{Window: "24h"})
	if err != nil || len(stats) != 1 || stats[0].Calls != 2 || stats[0].Errors != 1 {
		t.Fatalf("restored tool stats = %+v (%v)", stats, err)
	}
	recent := snap.Alerts(performance.AlertQuery{}).Recent
	if len(recent) == 0 || recent[0].RuleID != "error_rate" {
		t.Fatalf("restored alert history = %+v", recent)
	}
	for _, r := range b.Monitor().AlertRules() {
		if r.ID == "error_rate" && (r.Threshold != 0 || r.MinCalls != 1) {
			t.Fatalf("alert thresholds were not restored: %+v", r)
		}
	}
}

// A rule change made before the saved history loads is not overwritten by
// the older saved rules.
func TestPerformanceRestoreKeepsNewerRuleChange(t *testing.T) {
	dir := t.TempDir()
	ctx := context.Background()
	storeA := openStoreAt(t, dir)
	a := NewServer(9999, storeA, NewHub())
	a.restorePerformance(ctx)
	rules := a.Monitor().AlertRules()
	rules[0].Threshold = 11
	putRules(t, a, rules)
	if err := a.flushPerformanceRollups(); err != nil {
		t.Fatal(err)
	}
	storeA.Close()

	storeB := openStoreAt(t, dir)
	t.Cleanup(func() { storeB.Close() })
	b := NewServer(9999, storeB, NewHub())
	newer := b.Monitor().AlertRules()
	newer[0].Threshold = 22
	putRules(t, b, newer)
	b.restorePerformance(ctx)
	if got := b.Monitor().AlertRules()[0].Threshold; got != 22 {
		t.Fatalf("threshold = %v, want the change made in this run (22)", got)
	}
}

// With the store stalled, handing batches to the writer never waits, and the
// queue stays bounded.
func TestPerformancePersistQueueIsBoundedWhileStoreStalled(t *testing.T) {
	srv, stall := newStallableServer(t)
	release := stall()
	defer release()

	batch := performance.PersistBatch{Rows: []performance.PersistRow{
		{Step: 60, Start: time.Now().Unix() / 60 * 60, Scope: "process", Data: json.RawMessage(`{}`)},
	}}
	start := time.Now()
	for i := 0; i < 3*maxQueuedPerformanceBatches; i++ {
		srv.persistPerformance(batch)
		srv.saveAlertRules()
	}
	if elapsed := time.Since(start); elapsed > time.Second {
		t.Fatalf("queueing took %v with the store stalled", elapsed)
	}
	srv.rollups.mu.Lock()
	queued, dropped := len(srv.rollups.series), srv.rollups.seriesDropped
	srv.rollups.mu.Unlock()
	if queued > maxQueuedPerformanceBatches || dropped == 0 {
		t.Fatalf("queued %d (max %d), dropped %d", queued, maxQueuedPerformanceBatches, dropped)
	}
}

// A failed write keeps the queued batches and settings for the next flush.
func TestPerformanceFlushRequeuesOnStoreError(t *testing.T) {
	srv := newTestServer(t)
	srv.persistPerformance(performance.PersistBatch{Rows: []performance.PersistRow{
		{Step: 60, Start: time.Now().Unix() / 60 * 60, Scope: "process", Data: json.RawMessage(`{}`)},
	}})
	srv.saveAlertRules()
	srv.store.Close() // every write now fails

	if err := srv.flushPerformanceRollups(); err == nil {
		t.Fatal("flush against a closed store reported success")
	}
	srv.rollups.mu.Lock()
	defer srv.rollups.mu.Unlock()
	if len(srv.rollups.series) != 1 || srv.rollups.settings[alertRulesSetting] == "" {
		t.Fatalf("after a failed write: %d batches, settings %v; want them kept", len(srv.rollups.series), srv.rollups.settings)
	}
}
