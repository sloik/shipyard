package proxy

import (
	"bufio"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"io"
	"path/filepath"
	"testing"
	"time"

	"github.com/sloik/shipyard/internal/capture"
	"github.com/sloik/shipyard/internal/web"
)

// A stalled capture store must not delay tool calls in either direction, and
// the correlated pair must be readable once the store recovers.
func TestSendRequest_CompletesWhileStoreIsStalled(t *testing.T) {
	dir := t.TempDir()
	dbPath := filepath.Join(dir, "test.db")
	cfg := capture.DefaultConfig()
	cfg.NoBackgroundPrune = true
	store, err := capture.NewStoreWithConfig(dbPath, filepath.Join(dir, "test.jsonl"), cfg)
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	t.Cleanup(func() { store.Close() })

	m := NewManager()
	p := NewProxy("alpha", "echo", nil, nil, "", store, web.NewHub())
	mp := m.Register("alpha", p)
	p.managed = mp

	// Fake child: answers every request line on its stdout.
	childIn, shipyardOut := io.Pipe()
	shipyardIn, childOut := io.Pipe()
	cw := newChildInputWriter()
	cw.attach(shipyardOut)
	mp.SetInputWriter(cw)
	mp.initReady = true
	go func() {
		sc := bufio.NewScanner(childIn)
		for sc.Scan() {
			var req struct {
				ID string `json:"id"`
			}
			if json.Unmarshal(sc.Bytes(), &req) == nil {
				fmt.Fprintf(childOut, `{"jsonrpc":"2.0","id":%q,"result":{"ok":true}}`+"\n", req.ID)
			}
		}
	}()
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(func() {
		cancel()
		childIn.Close()
		childOut.Close()
	})
	go p.pipeAndTap(ctx, shipyardIn, io.Discard, capture.DirectionServerToClient)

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
		if !released {
			released = true
			_, _ = blocker.Exec("ROLLBACK")
			blocker.Close()
		}
	}
	defer release()

	const calls = 5
	done := make(chan error, 1)
	go func() {
		for i := 0; i < calls; i++ {
			if _, err := m.SendRequest(ctx, "alpha", "tools/call", json.RawMessage(`{"name":"x"}`)); err != nil {
				done <- err
				return
			}
		}
		done <- nil
	}()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("SendRequest: %v", err)
		}
	case <-time.After(3 * time.Second):
		release()
		<-done
		t.Fatal("SendRequest blocked on the stalled capture store")
	}

	release()
	page, err := store.Query(1, 50, "", "")
	if err != nil {
		t.Fatalf("Query: %v", err)
	}
	if len(page.Items) != 2*calls {
		t.Fatalf("captured %d rows, want %d", len(page.Items), 2*calls)
	}
	for _, e := range page.Items {
		if e.Status != "ok" || e.MatchedID == 0 || e.Method != "tools/call" || e.LatencyMs == nil {
			t.Errorf("row %d not correlated: %+v", e.ID, e)
		}
	}
}
