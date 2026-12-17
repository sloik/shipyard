package web

import (
	"database/sql"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/sloik/shipyard/internal/capture"
)

// newStallableServer returns a server plus a function that holds SQLite's write
// lock from a second connection, so every store write blocks until release.
func newStallableServer(t *testing.T) (*Server, func() (release func())) {
	t.Helper()
	dir := t.TempDir()
	dbPath := filepath.Join(dir, "test.db")
	cfg := capture.DefaultConfig()
	cfg.NoBackgroundPrune = true
	store, err := capture.NewStoreWithConfig(dbPath, filepath.Join(dir, "test.jsonl"), cfg)
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	t.Cleanup(func() { store.Close() })

	stall := func() func() {
		blocker, err := sql.Open("sqlite3", dbPath)
		if err != nil {
			t.Fatalf("open blocker: %v", err)
		}
		blocker.SetMaxOpenConns(1)
		if _, err := blocker.Exec("BEGIN IMMEDIATE"); err != nil {
			t.Fatalf("hold write lock: %v", err)
		}
		released := false
		release := func() {
			if released {
				return
			}
			released = true
			if _, err := blocker.Exec("ROLLBACK"); err != nil {
				t.Errorf("release write lock: %v", err)
			}
			blocker.Close()
		}
		t.Cleanup(release)
		return release
	}
	return NewServer(9999, store, NewHub()), stall
}

// A stalled capture store must not delay HTTP responses: performance telemetry
// is recorded off the request path.
func TestInstrumentHTTP_RespondsWhileStoreIsStalled(t *testing.T) {
	srv, stall := newStallableServer(t)
	mux := http.NewServeMux()
	mux.HandleFunc("GET /ping", func(w http.ResponseWriter, _ *http.Request) {
		time.Sleep(2 * time.Millisecond) // a 0 ms request is not counted
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("POST /api/performance/frontend", srv.handlePerformanceFrontend)
	handler := srv.instrumentHTTP(mux)

	release := stall()

	const requests = 20
	done := make(chan struct{})
	go func() {
		defer close(done)
		for i := 0; i < requests; i++ {
			handler.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/ping", nil))
		}
		handler.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodPost, "/api/performance/frontend",
			strings.NewReader(`{"name":"x","duration_ms":7,"active_dom_rows":3}`)))
	}()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		release()
		<-done
		t.Fatal("HTTP requests blocked on the stalled capture store")
	}

	// Nothing is lost: once the store recovers, history has every sample.
	release()
	if err := srv.flushPerformanceRollups(); err != nil {
		t.Fatalf("flushPerformanceRollups: %v", err)
	}
	rollups, err := srv.store.ListPerformanceRollups(time.Time{}, 10)
	if err != nil {
		t.Fatalf("ListPerformanceRollups: %v", err)
	}
	var httpCount, frontendCount, domRows int64
	for _, r := range rollups {
		httpCount += r.HTTPCount
		frontendCount += r.FrontendCount
		domRows = max(domRows, r.ActiveDOMRows)
	}
	if httpCount < requests || frontendCount != 1 || domRows != 3 {
		t.Fatalf("http=%d frontend=%d dom=%d, want >=%d, 1, 3", httpCount, frontendCount, domRows, requests)
	}
}
