package proxy

import (
	"bufio"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"os/exec"
	"path/filepath"
	"testing"
	"time"

	"github.com/sloik/shipyard/internal/capture"
	"github.com/sloik/shipyard/internal/web"
)

// Benchmarks for the proxy round trip. Run them with `make bench`; see
// docs/performance.md. They are not a CI gate: timings on shared runners are
// too noisy. The non-interference gate is a deterministic test.

const benchToolCall = `{"name":"echo","arguments":{"text":"hello from the benchmark"}}`

// buildStubChild compiles internal/teststubchild, a minimal MCP child that
// answers every request immediately.
func buildStubChild(b *testing.B) string {
	b.Helper()
	quietLogs(b)
	out := filepath.Join(b.TempDir(), "stubchild")
	cmd := exec.Command("go", "build", "-o", out, "github.com/sloik/shipyard/internal/teststubchild")
	if msg, err := cmd.CombinedOutput(); err != nil {
		b.Fatalf("build stub child: %v\n%s", err, msg)
	}
	return out
}

// quietLogs discards log output, which would otherwise interleave with the
// benchmark lines that benchstat parses.
func quietLogs(b *testing.B) {
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(io.Discard, nil)))
	b.Cleanup(func() { slog.SetDefault(prev) })
}

func newBenchStore(b *testing.B) (*capture.Store, string) {
	b.Helper()
	dir := b.TempDir()
	dbPath := filepath.Join(dir, "bench.db")
	cfg := capture.DefaultConfig()
	cfg.NoBackgroundPrune = true
	store, err := capture.NewStoreWithConfig(dbPath, filepath.Join(dir, "bench.jsonl"), cfg)
	if err != nil {
		b.Fatalf("NewStore: %v", err)
	}
	b.Cleanup(func() { store.Close() })
	return store, dbPath
}

// startManagedStub runs the stub child behind a Manager, as `shipyard --config`
// does, and waits until it answers.
func startManagedStub(b *testing.B, bin string, store *capture.Store) *Manager {
	b.Helper()
	m := NewManager()
	p := NewProxy("stub", bin, nil, nil, "", store, web.NewHub())
	mp := m.Register("stub", p)
	p.SetManaged(mp)
	// Managed proxies get no client on stdin.
	p.proxyClientInputFn = func(ctx context.Context, _ *childInputWriter) error {
		<-ctx.Done()
		return nil
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		_ = p.Run(ctx)
	}()
	b.Cleanup(func() {
		cancel()
		<-done
	})

	deadline := time.Now().Add(10 * time.Second)
	for {
		callCtx, callCancel := context.WithTimeout(ctx, time.Second)
		_, err := m.SendRequest(callCtx, "stub", "tools/call", json.RawMessage(benchToolCall))
		callCancel()
		if err == nil {
			return m
		}
		if time.Now().After(deadline) {
			b.Fatalf("stub child never answered: %v", err)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// stallStore holds SQLite's write lock from a second connection, so the
// capture writer blocks and the bounded queue fills up.
func stallStore(b *testing.B, dbPath string) {
	b.Helper()
	blocker, err := sql.Open("sqlite3", dbPath)
	if err != nil {
		b.Fatalf("open blocker: %v", err)
	}
	blocker.SetMaxOpenConns(1)
	if _, err := blocker.Exec("BEGIN IMMEDIATE"); err != nil {
		b.Fatalf("hold write lock: %v", err)
	}
	b.Cleanup(func() {
		_, _ = blocker.Exec("ROLLBACK")
		blocker.Close()
	})
}

// BenchmarkChildDirect is the baseline: the stub child's own round trip over
// its stdin/stdout pipes, with no Shipyard in between.
func BenchmarkChildDirect(b *testing.B) {
	bin := buildStubChild(b)
	cmd := exec.Command(bin)
	stdin, err := cmd.StdinPipe()
	if err != nil {
		b.Fatal(err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		b.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		b.Fatal(err)
	}
	b.Cleanup(func() {
		stdin.Close()
		_ = cmd.Wait()
	})
	reader := bufio.NewReader(stdout)

	b.ReportAllocs()
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		req := fmt.Sprintf(`{"jsonrpc":"2.0","id":%d,"method":"tools/call","params":%s}`+"\n", i, benchToolCall)
		if _, err := io.WriteString(stdin, req); err != nil {
			b.Fatal(err)
		}
		if _, err := reader.ReadBytes('\n'); err != nil {
			b.Fatal(err)
		}
	}
}

// BenchmarkManagerSendRequest measures one tools/call through Shipyard's
// manager to the stub child and back: the path every gateway tool call takes.
func BenchmarkManagerSendRequest(b *testing.B) {
	bin := buildStubChild(b)
	params := json.RawMessage(benchToolCall)

	run := func(b *testing.B, m *Manager) {
		ctx := context.Background()
		b.ReportAllocs()
		b.ResetTimer()
		for i := 0; i < b.N; i++ {
			if _, err := m.SendRequest(ctx, "stub", "tools/call", params); err != nil {
				b.Fatal(err)
			}
		}
	}

	b.Run("capture=off", func(b *testing.B) {
		run(b, startManagedStub(b, bin, nil))
	})
	b.Run("capture=on", func(b *testing.B) {
		store, _ := newBenchStore(b)
		run(b, startManagedStub(b, bin, store))
	})
	b.Run("capture=full_queue", func(b *testing.B) {
		store, dbPath := newBenchStore(b)
		m := startManagedStub(b, bin, store)
		stallStore(b, dbPath)
		// Fill the capture queue to its limit; every later capture is dropped.
		for store.Enqueue(&capture.TrafficEntry{Direction: capture.DirectionClientToServer, Payload: "{}"}, 0, nil) {
		}
		run(b, m)
	})
}

// BenchmarkJSONRPCParse measures the parse that captureMessage does for every
// proxied line.
func BenchmarkJSONRPCParse(b *testing.B) {
	lines := map[string][]byte{
		"request":  []byte(`{"jsonrpc":"2.0","id":42,"method":"tools/call","params":` + benchToolCall + `}`),
		"response": []byte(`{"jsonrpc":"2.0","id":42,"result":{"content":[{"type":"text","text":"stub child handled the benchmark call with a moderately sized result body"}]}}`),
	}
	for name, raw := range lines {
		b.Run(name, func(b *testing.B) {
			b.ReportAllocs()
			b.SetBytes(int64(len(raw)))
			for i := 0; i < b.N; i++ {
				var msg jsonRPCMessage
				if err := json.Unmarshal(raw, &msg); err != nil {
					b.Fatal(err)
				}
			}
		})
	}
}
