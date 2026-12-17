package capture

import (
	"database/sql"
	"fmt"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func newQueueStore(t *testing.T) (*Store, string) {
	t.Helper()
	dir := t.TempDir()
	dbPath := filepath.Join(dir, "test.db")
	cfg := DefaultConfig()
	cfg.NoBackgroundPrune = true
	s, err := NewStoreWithConfig(dbPath, filepath.Join(dir, "test.jsonl"), cfg)
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	t.Cleanup(func() { s.Close() })
	return s, dbPath
}

// holdWriter parks the background writer until the returned func is called.
func holdWriter(t *testing.T, s *Store) (release func()) {
	t.Helper()
	entered, gate := make(chan struct{}), make(chan struct{})
	if !s.Enqueue(&TrafficEntry{Timestamp: time.Now(), Direction: DirectionClientToServer, Method: "hold", Payload: "{}", Status: "ok"}, 0,
		func(int64, *int64) { close(entered); <-gate }) {
		t.Fatal("hold entry dropped")
	}
	<-entered
	return func() { close(gate) }
}

func TestEnqueue_PreservesOrderAndCorrelatesPairs(t *testing.T) {
	s, _ := newQueueStore(t)
	const pairs = 200
	base := time.Now()
	for i := 0; i < pairs; i++ {
		id := fmt.Sprintf("m-%d", i)
		s.Enqueue(&TrafficEntry{Timestamp: base, Direction: DirectionClientToServer, Method: "tools/call", MessageID: id, Payload: "{}", Status: "pending"}, 0, nil)
		s.Enqueue(&TrafficEntry{Timestamp: base.Add(5 * time.Millisecond), Direction: DirectionServerToClient, MessageID: id, Payload: "{}", Status: "ok", IsResponse: true}, 0, nil)
	}
	page, err := s.Query(1, 2*pairs+1, "", "") // must see everything queued above
	if err != nil {
		t.Fatalf("Query: %v", err)
	}
	if len(page.Items) != 2*pairs {
		t.Fatalf("got %d rows, want %d", len(page.Items), 2*pairs)
	}
	for _, e := range page.Items {
		if e.Status != "ok" || e.Method != "tools/call" || e.MatchedID == 0 || e.LatencyMs == nil || *e.LatencyMs != 5 {
			t.Fatalf("row not correlated: %+v", e)
		}
	}
}

func TestEnqueue_DropsAndCountsWhenFull(t *testing.T) {
	entry := func(payload string) *TrafficEntry {
		return &TrafficEntry{Timestamp: time.Now(), Direction: DirectionClientToServer, Payload: payload, Status: "ok"}
	}
	t.Run("entries", func(t *testing.T) {
		s, _ := newQueueStore(t)
		release := holdWriter(t, s)
		for i := 0; i < captureQueueMaxEntries; i++ {
			if !s.Enqueue(entry("{}"), 0, nil) {
				t.Fatalf("entry %d dropped below the limit", i)
			}
		}
		if s.Enqueue(entry("{}"), 0, nil) {
			t.Fatal("entry accepted above the limit")
		}
		if queued, dropped := s.captureQueueStats(); queued != captureQueueMaxEntries || dropped != 1 {
			t.Fatalf("queued=%d dropped=%d", queued, dropped)
		}
		release()
	})
	t.Run("bytes", func(t *testing.T) {
		s, _ := newQueueStore(t)
		release := holdWriter(t, s)
		if !s.Enqueue(entry(strings.Repeat("x", captureQueueMaxBytes)), 0, nil) {
			t.Fatal("first large entry dropped")
		}
		if s.Enqueue(entry("{}"), 0, nil) {
			t.Fatal("entry accepted above the byte limit")
		}
		release()
		if !s.drainCaptures(30 * time.Second) {
			t.Fatal("queue did not drain")
		}
		if !s.Enqueue(entry("{}"), 0, nil) {
			t.Fatal("entry dropped after the queue drained")
		}
	})
}

func TestEnqueue_TagsSession(t *testing.T) {
	s, _ := newQueueStore(t)
	id, err := s.StartSession("rec", "alpha")
	if err != nil {
		t.Fatalf("StartSession: %v", err)
	}
	s.Enqueue(&TrafficEntry{Timestamp: time.Now(), Direction: DirectionClientToServer, Method: "a", Payload: "{}", Status: "ok"}, id, nil)
	s.Enqueue(&TrafficEntry{Timestamp: time.Now(), Direction: DirectionClientToServer, Method: "b", Payload: "{}", Status: "ok"}, 0, nil)
	if err := s.StopSession(id); err != nil {
		t.Fatalf("StopSession: %v", err)
	}
	sess, err := s.GetSession(id)
	if err != nil {
		t.Fatalf("GetSession: %v", err)
	}
	if sess.RequestCount != 1 {
		t.Fatalf("request_count = %d, want 1", sess.RequestCount)
	}
}

func TestClose_WritesQueuedEntries(t *testing.T) {
	s, dbPath := newQueueStore(t)
	for i := 0; i < 100; i++ {
		s.Enqueue(&TrafficEntry{Timestamp: time.Now(), Direction: DirectionClientToServer, Payload: "{}", Status: "ok"}, 0, nil)
	}
	if err := s.Close(); err != nil {
		t.Fatalf("Close: %v", err)
	}
	if s.Enqueue(&TrafficEntry{Timestamp: time.Now(), Payload: "{}"}, 0, nil) {
		t.Fatal("entry accepted after Close")
	}
	db, err := sql.Open("sqlite3", dbPath)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	var n int
	if err := db.QueryRow("SELECT COUNT(*) FROM traffic").Scan(&n); err != nil {
		t.Fatal(err)
	}
	if n != 100 {
		t.Fatalf("stored %d entries, want 100", n)
	}
}
