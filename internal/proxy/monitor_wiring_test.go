package proxy

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"testing"
	"time"

	"github.com/sloik/shipyard/internal/performance"
	"github.com/sloik/shipyard/internal/web"
)

// newFakeChildManager registers server "alpha" whose fake child answers every
// request, except tools/call of tool "fail", which gets a JSON-RPC error.
func newFakeChildManager(t *testing.T) *Manager {
	t.Helper()
	m := NewManager()
	p := NewProxy("alpha", "echo", nil, nil, "", nil, web.NewHub())
	mp := m.Register("alpha", p)
	p.managed = mp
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
				ID     string `json:"id"`
				Params struct {
					Name string `json:"name"`
				} `json:"params"`
			}
			if json.Unmarshal(sc.Bytes(), &req) != nil {
				continue
			}
			if req.Params.Name == "fail" {
				fmt.Fprintf(childOut, `{"jsonrpc":"2.0","id":%q,"error":{"code":-1,"message":"boom"}}`+"\n", req.ID)
				continue
			}
			fmt.Fprintf(childOut, `{"jsonrpc":"2.0","id":%q,"result":{"ok":true}}`+"\n", req.ID)
		}
	}()
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(func() {
		cancel()
		childIn.Close()
		childOut.Close()
	})
	go p.pipeAndTap(ctx, shipyardIn, io.Discard, "server→client")
	return m
}

func TestSendRequest_RecordsCallsInMonitor(t *testing.T) {
	m := newFakeChildManager(t)
	mon := performance.NewMonitor(performance.MonitorConfig{})
	m.SetMonitor(mon)

	ctx := context.Background()
	if _, err := m.SendRequest(ctx, "alpha", "tools/call", json.RawMessage(`{"name":"search","arguments":{}}`)); err != nil {
		t.Fatal(err)
	}
	if _, err := m.SendRequest(ctx, "alpha", "tools/call", json.RawMessage(`{"name":"fail"}`)); err != nil {
		t.Fatal(err)
	}
	if _, err := m.SendRequest(ctx, "alpha", "tools/list", nil); err != nil {
		t.Fatal(err)
	}
	mon.Tick(time.Now())

	stats, err := mon.Snapshot().ToolStats(performance.ToolStatsQuery{Window: "15m"})
	if err != nil {
		t.Fatal(err)
	}
	byTool := map[string]performance.ToolStat{}
	for _, s := range stats {
		byTool[s.Method+"|"+s.Tool] = s
	}
	if s := byTool["tools/call|search"]; s.Calls != 1 || s.Errors != 0 || s.Server != "alpha" {
		t.Fatalf("search = %+v (all %+v)", s, stats)
	}
	if s := byTool["tools/call|fail"]; s.Calls != 1 || s.Errors != 1 {
		t.Fatalf("a JSON-RPC error counts as a failed call: %+v", s)
	}
	if s := byTool["tools/list|"]; s.Calls != 1 {
		t.Fatalf("tools/list = %+v", s)
	}

	events := mon.Snapshot().Events(performance.EventQuery{Kind: "call", Tool: "search"})
	if len(events.Events) != 1 || events.Events[0].RequestID == "" {
		t.Fatalf("call event must carry the request ID sent to the child: %+v", events.Events)
	}
}

func TestSetStatus_RecordsLifecycleEvent(t *testing.T) {
	m := newFakeChildManager(t)
	mon := performance.NewMonitor(performance.MonitorConfig{})
	m.SetMonitor(mon)
	m.SetStatus("alpha", "crashed", "exit status 1")
	mon.Tick(time.Now())
	events := mon.Snapshot().Events(performance.EventQuery{Kind: "lifecycle"})
	if len(events.Events) != 1 || events.Events[0].Status != "crashed" || events.Events[0].Message != "exit status 1" {
		t.Fatalf("lifecycle events = %+v", events.Events)
	}
}
