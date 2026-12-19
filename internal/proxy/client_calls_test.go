package proxy

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"strings"
	"testing"
	"time"

	"github.com/sloik/shipyard/internal/performance"
	"github.com/sloik/shipyard/internal/web"
)

func TestClientCalls_PairsRequestsWithResponses(t *testing.T) {
	c := newClientCalls(8)
	t0 := time.Unix(1_800_000_000, 0)
	c.request([]byte(`{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"search","arguments":{}}}`), t0)
	c.request([]byte(`{"jsonrpc":"2.0","method":"notifications/initialized"}`), t0) // no id: never answered
	c.request([]byte(`{"jsonrpc":"2.0","id":"s1","result":{}}`), t0)                // the client answering the server
	c.request([]byte(`not json`), t0)                                               // ignored
	c.request([]byte(`{"jsonrpc":"2.0","id":"a","method":"tools/list"}`), t0)
	if n := c.len(); n != 2 {
		t.Fatalf("%d pending calls, want 2 (the two requests with an id)", n)
	}

	if _, ok := c.response([]byte(`{"jsonrpc":"2.0","id":99,"result":{}}`), t0); ok {
		t.Fatal("a response to an unknown id was counted")
	}
	if _, ok := c.response([]byte(`{"jsonrpc":"2.0","id":3,"method":"sampling/createMessage"}`), t0); ok {
		t.Fatal("a request from the server was counted as a response")
	}
	ev, ok := c.response([]byte(`{"jsonrpc":"2.0","id":7,"error":{"code":-1,"message":"no"}}`), t0.Add(40*time.Millisecond))
	if !ok || ev.Method != "tools/call" || ev.Tool != "search" || ev.Duration != 40*time.Millisecond || !ev.Failed || ev.Reason != "error" {
		t.Fatalf("event = %+v, %v", ev, ok)
	}
	// "a" (a string) and a numeric id are different ids.
	if _, ok := c.response([]byte(`{"jsonrpc":"2.0","id":7,"result":{}}`), t0); ok {
		t.Fatal("the same response was counted twice")
	}
	ev, ok = c.response([]byte(`{"jsonrpc":"2.0","id":"a","result":{"tools":[]}}`), t0.Add(time.Millisecond))
	if !ok || ev.Method != "tools/list" || ev.Tool != "" || ev.Failed {
		t.Fatalf("tools/list event = %+v, %v", ev, ok)
	}
	if c.len() != 0 {
		t.Fatalf("%d calls still pending", c.len())
	}
}

func TestClientCalls_AreBounded(t *testing.T) {
	c := newClientCalls(4)
	t0 := time.Unix(1_800_000_000, 0)
	for i := 0; i < 100; i++ {
		c.request([]byte(`{"jsonrpc":"2.0","id":`+itoa(i)+`,"method":"tools/list"}`), t0)
	}
	if n := c.len(); n != 4 {
		t.Fatalf("%d pending calls, want the cap of 4", n)
	}
	if c.untracked() != 96 {
		t.Fatalf("untracked = %d, want 96", c.untracked())
	}
	// Unanswered calls expire, which makes room again.
	c.request([]byte(`{"jsonrpc":"2.0","id":"late","method":"tools/list"}`), t0.Add(clientCallTTL+time.Second))
	if _, ok := c.response([]byte(`{"jsonrpc":"2.0","id":"late","result":{}}`), t0.Add(clientCallTTL+2*time.Second)); !ok {
		t.Fatal("a call made after the old ones expired was not tracked")
	}
	if c.len() != 0 {
		t.Fatalf("%d calls pending after expiry", c.len())
	}
}

// In wrap mode (`shipyard wrap -- <child>`) the client talks to the child
// over Shipyard's stdin and stdout, not through the Manager. Those calls are
// counted too, once each, and calls the dashboard makes at the same time are
// not counted twice.
func TestWrapModeClientCallsAreCounted(t *testing.T) {
	bin := buildStubChild(t)
	now := time.Now()
	mon := performance.NewMonitor(performance.MonitorConfig{Now: func() time.Time { return now }})
	m := NewManager()
	m.SetMonitor(mon)
	p := NewProxy("stub", bin, nil, nil, "", nil, web.NewHub())
	mp := m.Register("stub", p)
	p.SetManaged(mp)

	clientR, clientW := io.Pipe()
	outR, outW := io.Pipe()
	p.output = outW
	p.proxyClientInputFn = func(ctx context.Context, w *childInputWriter) error {
		return p.proxyClientInput(ctx, w, clientR)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		_ = p.Run(ctx)
	}()
	t.Cleanup(func() {
		cancel()
		clientW.Close()
		outW.Close()
		<-done
	})

	replies := make(chan string, 16)
	go func() {
		sc := bufio.NewScanner(outR)
		for sc.Scan() {
			replies <- sc.Text()
		}
	}()
	send := func(line string) {
		if _, err := io.WriteString(clientW, line+"\n"); err != nil {
			t.Fatal(err)
		}
	}
	waitFor := func(id string) {
		t.Helper()
		deadline := time.After(10 * time.Second)
		for {
			select {
			case r := <-replies:
				if strings.Contains(r, `"id":`+id) {
					return
				}
			case <-deadline:
				t.Fatalf("no reply with id %s", id)
			}
		}
	}

	send(`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}`)
	waitFor("1")
	send(`{"jsonrpc":"2.0","method":"notifications/initialized"}`)
	send(`{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"echo","arguments":{"text":"hi"}}}`)
	waitFor("2")
	send(`{"jsonrpc":"2.0","id":"x","method":"tools/call","params":{"name":"fail","arguments":{}}}`)
	waitFor(`"x"`)
	// The dashboard calls the same child meanwhile, through the Manager.
	callCtx, callCancel := context.WithTimeout(ctx, 10*time.Second)
	defer callCancel()
	if _, err := m.SendRequest(callCtx, "stub", "tools/call", json.RawMessage(`{"name":"echo","arguments":{}}`)); err != nil {
		t.Fatalf("dashboard call: %v", err)
	}

	// A client call is recorded just after the client gets its reply, so
	// wait (briefly) until the expected calls are in.
	var stats []performance.ToolStat
	var got map[string]performance.ToolStat
	for deadline := time.Now().Add(5 * time.Second); ; {
		mon.Tick(now.Add(time.Second))
		var err error
		if stats, err = mon.Snapshot().ToolStats(performance.ToolStatsQuery{Window: "15m"}); err != nil {
			t.Fatal(err)
		}
		got = map[string]performance.ToolStat{}
		for _, s := range stats {
			got[s.Method+" "+s.Tool] = s
		}
		if got["tools/call fail"].Calls >= 1 && got["tools/call echo"].Calls >= 2 || time.Now().After(deadline) {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if s := got["tools/call echo"]; s.Calls != 2 {
		t.Errorf("echo: %d calls, want 2 (one from the client, one from the dashboard): %+v", s.Calls, stats)
	}
	if s := got["tools/call fail"]; s.Calls != 1 || s.Errors != 1 {
		t.Errorf("fail: %+v, want 1 call that failed", s)
	}
	if _, ok := got["notifications/initialized "]; ok {
		t.Error("a notification was counted as a call")
	}
	if s, ok := got["initialize "]; !ok || s.Calls < 1 {
		t.Errorf("the client's initialize was not counted: %+v", stats)
	}
}
