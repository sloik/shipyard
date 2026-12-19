package proxy

import (
	"bufio"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"runtime"
	"sort"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/sloik/shipyard/internal/capture"
	"github.com/sloik/shipyard/internal/web"
)

// TestObservabilityDoesNotInterfereWithToolCalls is the non-interference gate
// of ADR-006. Tool calls through the manager must keep their latency while:
//   - the capture store is stalled (its SQLite write lock is held),
//   - dashboard clients poll every performance endpoint,
//   - MCP clients run the performance query tools,
//   - a WebSocket client never reads its messages,
//   - the monitor publishes a snapshot every few milliseconds.
//
// Benchmarks are not a CI gate; this test is. It checks that nothing blocks
// (no call takes more than a second) and that latency stays within a generous
// tolerance of an idle baseline measured in the same run, then that the
// goroutine count returns to where it was.
func TestObservabilityDoesNotInterfereWithToolCalls(t *testing.T) {
	if testing.Short() {
		t.Skip("load test")
	}
	dir := t.TempDir()
	dbPath := filepath.Join(dir, "test.db")
	cfg := capture.DefaultConfig()
	cfg.NoBackgroundPrune = true
	store, err := capture.NewStoreWithConfig(dbPath, filepath.Join(dir, "test.jsonl"), cfg)
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	t.Cleanup(func() { store.Close() })

	hub := web.NewHub()
	m := NewManager()
	p := NewProxy("alpha", "echo", nil, nil, "", store, hub)
	mp := m.Register("alpha", p)
	p.managed = mp
	childIn, shipyardOut := io.Pipe()
	shipyardIn, childOut := io.Pipe()
	cw := newChildInputWriter()
	cw.attach(shipyardOut)
	mp.SetInputWriter(cw)
	mp.initReady = true
	go func() { // fake child: answers every request at once
		sc := bufio.NewScanner(childIn)
		for sc.Scan() {
			var req struct {
				ID string `json:"id"`
			}
			if json.Unmarshal(sc.Bytes(), &req) == nil {
				fmt.Fprintf(childOut, `{"jsonrpc":"2.0","id":%q,"result":{"content":[]}}`+"\n", req.ID)
			}
		}
	}()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	t.Cleanup(func() {
		childIn.Close()
		childOut.Close()
	})
	go p.pipeAndTap(ctx, shipyardIn, io.Discard, capture.DirectionServerToClient)

	srv := web.NewServer(0, store, hub)
	srv.SetProxyManager(m)
	handler, err := srv.Handler()
	if err != nil {
		t.Fatal(err)
	}

	measure := func(n int) []time.Duration {
		t.Helper()
		lat := make([]time.Duration, 0, n)
		params := json.RawMessage(`{"name":"search","arguments":{"q":"x"}}`)
		for i := 0; i < n; i++ {
			start := time.Now()
			callCtx, callCancel := context.WithTimeout(ctx, 5*time.Second)
			_, err := m.SendRequest(callCtx, "alpha", "tools/call", params)
			callCancel()
			if err != nil {
				t.Fatalf("tool call %d: %v", i, err)
			}
			lat = append(lat, time.Since(start))
		}
		sort.Slice(lat, func(i, j int) bool { return lat[i] < lat[j] })
		return lat
	}
	p95 := func(lat []time.Duration) time.Duration { return lat[len(lat)*95/100] }

	measure(20) // warm up
	idle := measure(200)
	runtime.GC()
	goroutinesBefore := runtime.NumGoroutine()

	// --- load ---------------------------------------------------------------
	srv.Monitor().Start(ctx)
	blocker, err := sql.Open("sqlite3", dbPath)
	if err != nil {
		t.Fatal(err)
	}
	blocker.SetMaxOpenConns(1)
	if _, err := blocker.Exec("BEGIN IMMEDIATE"); err != nil {
		t.Fatalf("hold write lock: %v", err)
	}
	released := false
	release := func() {
		if !released {
			released = true
			_, _ = blocker.Exec("ROLLBACK")
			blocker.Close()
		}
	}
	defer release()

	stuckWS := hub.Subscribe() // never read
	defer hub.Unsubscribe(stuckWS)

	loadCtx, stopLoad := context.WithCancel(ctx)
	var wg sync.WaitGroup
	var requests atomic.Int64
	endpoints := []string{
		"/api/performance/summary",
		"/api/performance/series?metric=latency_p95_ms&window=15m&step=1",
		"/api/performance/series?metric=calls_per_s&server=alpha&tool=search&window=24h",
		"/api/performance/series?metric=heap_bytes&window=24h",
		"/api/performance/tools?window=24h&sort=p95",
		"/api/performance/events?limit=500",
		"/api/performance/alerts",
		"/api/performance/compare?baseline_days=88&limit=200",
		"/api/performance/tools?window=90d&sort=p95",
		"/api/performance/series?metric=calls_per_s&window=90d",
	}
	for w := 0; w < 4; w++ {
		wg.Add(1)
		go func(w int) {
			defer wg.Done()
			for i := 0; loadCtx.Err() == nil; i++ {
				rec := httptest.NewRecorder()
				handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, endpoints[(w+i)%len(endpoints)], nil))
				if rec.Code != http.StatusOK {
					t.Errorf("GET %s: %d %s", endpoints[(w+i)%len(endpoints)], rec.Code, rec.Body.String())
					return
				}
				requests.Add(1)
			}
		}(w)
	}
	// Two MCP clients: one cycles through the snapshot queries, the other asks
	// for payloads, which reads the stalled store and waits up to its timeout.
	var mcpRequests atomic.Int64
	for _, tools := range [][]mcpCall{mcpPerformanceToolCalls(), {mcpPayloadCall}} {
		wg.Add(1)
		go func(tools []mcpCall) {
			defer wg.Done()
			for i := 0; loadCtx.Err() == nil; i++ {
				c := tools[i%len(tools)]
				if _, err := srv.DispatchSelf(loadCtx, c.name, json.RawMessage(c.args)); err != nil && loadCtx.Err() == nil {
					t.Errorf("MCP %s: %v", c.name, err)
					return
				}
				requests.Add(1)
				mcpRequests.Add(1)
			}
		}(tools)
	}
	wg.Add(1)
	go func() { // publish far more often than the real 1 Hz
		defer wg.Done()
		for loadCtx.Err() == nil {
			srv.Monitor().Tick(time.Now())
			time.Sleep(5 * time.Millisecond)
		}
	}()

	// Peak goroutines during the load. The load itself adds 7 (4 HTTP, 2 MCP,
	// 1 ticker), the monitor 1, this sampler 1 and the single-flight payload
	// lookup 1; anything growing per request (the 70 -> 16,000 regression
	// fixed in e6e7a1b) goes far past the bound.
	var peak atomic.Int64
	sampled := make(chan struct{})
	go func() {
		defer close(sampled)
		for loadCtx.Err() == nil {
			if n := int64(runtime.NumGoroutine()); n > peak.Load() {
				peak.Store(n)
			}
			time.Sleep(time.Millisecond)
		}
	}()

	time.Sleep(50 * time.Millisecond) // let the load ramp up
	loaded := measure(200)
	stopLoad()
	wg.Wait()
	<-sampled
	release()

	t.Logf("idle p50=%v p95=%v max=%v; loaded p50=%v p95=%v max=%v; %d dashboard/MCP requests (%d MCP); goroutines %d before, peak %d",
		idle[len(idle)/2], p95(idle), idle[len(idle)-1],
		loaded[len(loaded)/2], p95(loaded), loaded[len(loaded)-1], requests.Load(), mcpRequests.Load(),
		goroutinesBefore, peak.Load())

	if limit := int64(goroutinesBefore + 32); peak.Load() > limit {
		t.Fatalf("goroutines peaked at %d under load (before %d, limit %d): something grows per request", peak.Load(), goroutinesBefore, limit)
	}
	if requests.Load() < 100 || mcpRequests.Load() < 50 {
		t.Fatalf("only %d dashboard/MCP requests (%d MCP) ran; the load did not happen", requests.Load(), mcpRequests.Load())
	}
	if worst := loaded[len(loaded)-1]; worst > time.Second {
		t.Fatalf("a tool call took %v under observability load: something blocked it", worst)
	}
	if limit := 10*p95(idle) + 50*time.Millisecond; p95(loaded) > limit {
		t.Fatalf("loaded p95 %v exceeds tolerance %v (idle p95 %v)", p95(loaded), limit, p95(idle))
	}

	// Calls were recorded even though the store was stalled.
	srv.Monitor().Tick(time.Now())
	if s := srv.Monitor().Snapshot().Summary; s.Calls1m < 400 {
		t.Fatalf("monitor saw %d calls in the last minute, want at least 400", s.Calls1m)
	}

	// No goroutines left behind: one monitor goroutine was started.
	deadline := time.Now().Add(3 * time.Second)
	for runtime.NumGoroutine() > goroutinesBefore+1 && time.Now().Before(deadline) {
		time.Sleep(20 * time.Millisecond)
	}
	if got := runtime.NumGoroutine(); got > goroutinesBefore+1 {
		t.Fatalf("goroutines: %d before load, %d after (want at most +1 for the monitor)", goroutinesBefore, got)
	}
}

type mcpCall struct{ name, args string }

// mcpPerformanceToolCalls lists the MCP performance query tools with arguments.
func mcpPerformanceToolCalls() []mcpCall {
	return []mcpCall{
		{"performance_summary", `{}`},
		{"performance_metrics", `{"metric":"latency_p95_ms","window":"15m","step":1}`},
		{"performance_metrics", `{"metric":"calls_per_s","server":"alpha","tool":"search","window":"24h"}`},
		{"performance_alerts", `{"limit":200}`},
		{"tool_stats", `{"window":"24h","sort":"p95","limit":200}`},
		{"events_query", `{"limit":500}`},
		{"performance_compare", `{"baseline_days":88,"limit":200}`},
		{"tool_stats", `{"window":"90d","sort":"p95","limit":200}`},
	}
}

// mcpPayloadCall reads payloads from the (stalled) capture store.
var mcpPayloadCall = mcpCall{"events_query", `{"include_payload":true}`}
