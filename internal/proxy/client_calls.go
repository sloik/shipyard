package proxy

import (
	"encoding/json"
	"sync"
	"sync/atomic"
	"time"

	"github.com/sloik/shipyard/internal/performance"
)

// Calls a client makes over Shipyard's stdin (wrap mode) do not pass through
// the Manager, so the proxy pairs each request with its response itself and
// hands the finished call to the performance monitor (ADR-006). The tracker
// is bounded and never waits on anything but its own short lock, which only
// the client reader and the child reader take.

const (
	maxPendingClientCalls = 1024
	// clientCallTTL: a call with no response by then is forgotten (not counted).
	clientCallTTL = 10 * time.Minute
)

type clientCall struct {
	start  time.Time
	method string
	tool   string
}

type clientCalls struct {
	mu      sync.Mutex
	pending map[string]clientCall // by the raw JSON id, so 1 and "1" differ
	max     int
	skipped atomic.Uint64 // requests not tracked because the map was full
}

func newClientCalls(max int) *clientCalls {
	return &clientCalls{pending: make(map[string]clientCall), max: max}
}

// rpcEnvelope holds only what pairing needs.
type rpcEnvelope struct {
	ID     json.RawMessage `json:"id"`
	Method string          `json:"method"`
	Params struct {
		Name string `json:"name"`
	} `json:"params"`
	Result json.RawMessage `json:"result"`
	Error  json.RawMessage `json:"error"`
}

func parseEnvelope(raw []byte) (rpcEnvelope, bool) {
	var e rpcEnvelope
	if len(raw) == 0 || raw[0] != '{' || json.Unmarshal(raw, &e) != nil {
		return e, false
	}
	if len(e.ID) == 0 || string(e.ID) == "null" {
		return e, false // a notification: never answered
	}
	return e, true
}

// request notes a client → child message that awaits a response.
func (c *clientCalls) request(raw []byte, now time.Time) {
	e, ok := parseEnvelope(raw)
	if !ok || e.Method == "" {
		return // not a request (or a response the client sends to the child)
	}
	call := clientCall{start: now, method: e.Method}
	if e.Method == "tools/call" {
		call.tool = e.Params.Name
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.pending) >= c.max {
		for id, p := range c.pending {
			if now.Sub(p.start) > clientCallTTL {
				delete(c.pending, id)
			}
		}
		if len(c.pending) >= c.max {
			c.skipped.Add(1)
			return
		}
	}
	c.pending[string(e.ID)] = call
}

// response matches a child → client message to a pending request and
// returns the finished call.
func (c *clientCalls) response(raw []byte, now time.Time) (performance.CallEvent, bool) {
	e, ok := parseEnvelope(raw)
	if !ok || e.Method != "" {
		return performance.CallEvent{}, false // a request or notification from the child
	}
	c.mu.Lock()
	call, found := c.pending[string(e.ID)]
	if found {
		delete(c.pending, string(e.ID))
	}
	c.mu.Unlock()
	if !found {
		return performance.CallEvent{}, false
	}
	ev := performance.CallEvent{Method: call.method, Tool: call.tool, RequestID: string(e.ID), Duration: now.Sub(call.start)}
	if len(e.Error) > 0 && string(e.Error) != "null" {
		ev.Failed, ev.Reason = true, "error"
	}
	return ev, true
}

func (c *clientCalls) len() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return len(c.pending)
}

func (c *clientCalls) untracked() uint64 { return c.skipped.Load() }
