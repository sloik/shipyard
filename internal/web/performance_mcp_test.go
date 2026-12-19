package web

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/sloik/shipyard/internal/capture"
	"github.com/sloik/shipyard/internal/performance"
)

var performanceToolNames = []string{
	"performance_summary", "performance_metrics", "performance_alerts", "tool_stats", "events_query",
	"performance_compare",
}

// callSelf runs a Shipyard MCP tool and decodes its structuredContent.
func callSelf(t *testing.T, srv *Server, name, args string, out any) map[string]interface{} {
	t.Helper()
	res, err := srv.DispatchSelf(context.Background(), name, json.RawMessage(args))
	if err != nil {
		t.Fatalf("%s(%s): %v", name, args, err)
	}
	content, _ := res["content"].([]map[string]string)
	if len(content) == 0 || content[0]["text"] == "" {
		t.Fatalf("%s: no text content: %+v", name, res)
	}
	if out != nil {
		raw, err := json.Marshal(res["structuredContent"])
		if err != nil {
			t.Fatal(err)
		}
		if err := json.Unmarshal(raw, out); err != nil {
			t.Fatalf("%s: decode structuredContent: %v: %s", name, err, raw)
		}
	}
	return res
}

func TestPerformanceToolsAreListedWithSchemas(t *testing.T) {
	srv := newTestServer(t)
	listed := map[string]bool{}
	for _, tool := range srv.SelfTools() {
		listed[tool.Name] = true
		var schema struct {
			Type       string                     `json:"type"`
			Properties map[string]json.RawMessage `json:"properties"`
		}
		if err := json.Unmarshal(tool.InputSchema, &schema); err != nil || schema.Type != "object" {
			t.Fatalf("%s: invalid input schema: %v %s", tool.Name, err, tool.InputSchema)
		}
		if tool.Description == "" {
			t.Fatalf("%s: no description", tool.Name)
		}
	}
	for _, name := range performanceToolNames {
		if !listed[name] {
			t.Fatalf("%s is not among Shipyard's MCP tools", name)
		}
	}
}

func TestMCPPerformanceSummary(t *testing.T) {
	srv := newTestServer(t)
	srv.Monitor().RecordCall(perfCall("alpha", "search", 10*time.Millisecond, true))
	srv.Monitor().Tick(time.Now())
	var out struct {
		Summary      performance.Summary `json:"summary"`
		ActiveAlerts []performance.Alert `json:"active_alerts"`
	}
	res := callSelf(t, srv, "performance_summary", `{}`, &out)
	if out.Summary.Calls1m != 1 || out.Summary.Errors1m != 1 || out.ActiveAlerts == nil {
		t.Fatalf("summary = %+v", out)
	}
	text := res["content"].([]map[string]string)[0]["text"]
	if !strings.Contains(text, "health") {
		t.Fatalf("text should state the health: %q", text)
	}
}

func TestMCPPerformanceMetrics(t *testing.T) {
	srv := newTestServer(t)
	srv.Monitor().RecordCall(perfCall("alpha", "search", 10*time.Millisecond, false))
	srv.Monitor().Tick(time.Now())

	var out performance.SeriesResult
	callSelf(t, srv, "performance_metrics", `{"metric":"calls_per_s","server":"alpha","tool":"search","window":"1h"}`, &out)
	if out.Metric != "calls_per_s" || len(out.Points) != 60 {
		t.Fatalf("series = %+v", out)
	}
	for _, bad := range []string{`{}`, `{"metric":"nope"}`, `{"metric":"goroutines","window":"2d"}`, `{"metric":5}`, `not json`} {
		if _, err := srv.DispatchSelf(context.Background(), "performance_metrics", json.RawMessage(bad)); err == nil {
			t.Fatalf("arguments %s accepted", bad)
		}
	}
}

func TestMCPPerformanceAlertsAndToolStats(t *testing.T) {
	srv := newTestServer(t)
	srv.Monitor().RecordCall(perfCall("alpha", "search", 10*time.Millisecond, false))
	srv.Monitor().RecordCall(perfCall("alpha", "search", 10*time.Millisecond, false))
	srv.Monitor().RecordCall(perfCall("beta", "fetch", 900*time.Millisecond, true))
	srv.Monitor().Tick(time.Now())

	var alerts performance.AlertsResult
	callSelf(t, srv, "performance_alerts", `{"limit":5}`, &alerts)
	if len(alerts.Rules) == 0 || alerts.Active == nil {
		t.Fatalf("alerts = %+v", alerts)
	}

	var stats struct {
		Tools []performance.ToolStat `json:"tools"`
	}
	callSelf(t, srv, "tool_stats", `{"sort":"errors","limit":1,"window":"15m"}`, &stats)
	if len(stats.Tools) != 1 || stats.Tools[0].Tool != "fetch" {
		t.Fatalf("tool_stats = %+v", stats.Tools)
	}
	if _, err := srv.DispatchSelf(context.Background(), "tool_stats", json.RawMessage(`{"sort":"bogus"}`)); err == nil {
		t.Fatal("bad sort accepted")
	}
}

func TestMCPEventsQuery_NoPayloadByDefaultAndPages(t *testing.T) {
	srv := newTestServer(t)
	for i := 0; i < 5; i++ {
		srv.Monitor().RecordCall(perfCall("alpha", "search", time.Millisecond, false))
	}
	srv.Monitor().Tick(time.Now())

	var page struct {
		Events     []map[string]any `json:"events"`
		NextCursor uint64           `json:"next_cursor"`
	}
	callSelf(t, srv, "events_query", `{"server":"alpha","limit":3}`, &page)
	if len(page.Events) != 3 || page.NextCursor == 0 {
		t.Fatalf("page = %+v", page)
	}
	for _, e := range page.Events {
		if _, ok := e["request_payload"]; ok {
			t.Fatalf("payload returned without include_payload: %+v", e)
		}
	}
	var next struct {
		Events []map[string]any `json:"events"`
	}
	callSelf(t, srv, "events_query", `{"server":"alpha","limit":3,"cursor":`+jsonNumber(page.NextCursor)+`}`, &next)
	if len(next.Events) != 2 {
		t.Fatalf("second page has %d events, want 2", len(next.Events))
	}
	if _, err := srv.DispatchSelf(context.Background(), "events_query", json.RawMessage(`{"since":"yesterday"}`)); err == nil {
		t.Fatal("bad since accepted")
	}
}

func jsonNumber(n uint64) string {
	b, _ := json.Marshal(n)
	return string(b)
}

// captureCall stores a request/response pair as the manager would and records
// the matching call event.
func captureCall(t *testing.T, srv *Server, server, tool, reqID, args, result string) {
	t.Helper()
	req := &capture.TrafficEntry{Timestamp: time.Now(), Direction: capture.DirectionClientToServer, ServerName: server,
		Method: "tools/call", MessageID: reqID, Status: "pending",
		Payload: `{"jsonrpc":"2.0","id":"` + reqID + `","method":"tools/call","params":{"name":"` + tool + `","arguments":` + args + `}}`}
	srv.store.Insert(req)
	resp := &capture.TrafficEntry{Timestamp: time.Now(), Direction: capture.DirectionServerToClient, ServerName: server,
		MessageID: reqID, Status: "ok", IsResponse: true,
		Payload: `{"jsonrpc":"2.0","id":"` + reqID + `","result":` + result + `}`}
	srv.store.Insert(resp)
	srv.Monitor().RecordCall(performance.CallEvent{Server: server, Method: "tools/call", Tool: tool,
		RequestID: reqID, Duration: time.Millisecond})
}

func TestMCPEventsQuery_IncludePayloadIsCappedAndRespectsLogLevel(t *testing.T) {
	srv := newTestServer(t)
	srv.SetToolLogLevels(map[string]map[string]string{"alpha": {"secret": "status_only", "argsonly": "args_only"}})
	big := `{"text":"` + strings.Repeat("x", 10000) + `"}`
	captureCall(t, srv, "alpha", "search", "shipyard-901", `{"q":"hello"}`, big)
	captureCall(t, srv, "alpha", "secret", "shipyard-902", `{"password":"hunter2"}`, `{"ok":true}`)
	captureCall(t, srv, "alpha", "argsonly", "shipyard-903", `{"q":"visible"}`, `{"token":"hidden"}`)
	srv.Monitor().Tick(time.Now())

	var page struct {
		Events []map[string]any `json:"events"`
	}
	callSelf(t, srv, "events_query", `{"include_payload":true,"limit":10}`, &page)
	byTool := map[string]map[string]any{}
	for _, e := range page.Events {
		byTool[e["tool"].(string)] = e
	}

	search := byTool["search"]
	req, _ := search["request_payload"].(string)
	resp, _ := search["response_payload"].(string)
	if !strings.Contains(req, `"q":"hello"`) || resp == "" {
		t.Fatalf("search payloads missing: %+v", search)
	}
	if len(resp) > maxEventPayloadBytes+64 || search["payload_truncated"] != true {
		t.Fatalf("response not capped (%d bytes): truncated=%v", len(resp), search["payload_truncated"])
	}

	secret := byTool["secret"]
	if _, ok := secret["request_payload"]; ok || strings.Contains(secret["payload_status"].(string), "hunter2") {
		t.Fatalf("status_only tool leaked its payload: %+v", secret)
	}
	if secret["payload_status"] != "withheld by log_level status_only" {
		t.Fatalf("payload_status = %v", secret["payload_status"])
	}

	argsOnly := byTool["argsonly"]
	if r, _ := argsOnly["request_payload"].(string); !strings.Contains(r, "visible") {
		t.Fatalf("args_only should keep the request: %+v", argsOnly)
	}
	if _, ok := argsOnly["response_payload"]; ok {
		t.Fatalf("args_only leaked the response: %+v", argsOnly)
	}
}

// With the capture store stalled, include_payload answers in bounded time and
// says the payloads are unavailable.
func TestMCPEventsQuery_IncludePayloadWithStalledStore(t *testing.T) {
	srv, stall := newStallableServer(t)
	srv.Monitor().RecordCall(performance.CallEvent{Server: "alpha", Method: "tools/call", Tool: "search",
		RequestID: "shipyard-1", Duration: time.Millisecond})
	srv.Monitor().Tick(time.Now())
	// Something queued behind the lock makes reads wait for the writer.
	srv.store.Enqueue(&capture.TrafficEntry{Direction: capture.DirectionClientToServer, Payload: "{}"}, 0, nil)
	release := stall()
	defer release()
	srv.store.Enqueue(&capture.TrafficEntry{Direction: capture.DirectionClientToServer, Payload: "{}"}, 0, nil)

	start := time.Now()
	var page struct {
		Events []map[string]any `json:"events"`
	}
	callSelf(t, srv, "events_query", `{"include_payload":true}`, &page)
	if elapsed := time.Since(start); elapsed > payloadLookupTimeout+time.Second {
		t.Fatalf("events_query took %v with a stalled store", elapsed)
	}
	if len(page.Events) != 1 || !strings.HasPrefix(page.Events[0]["payload_status"].(string), "unavailable") {
		t.Fatalf("events = %+v", page.Events)
	}
}

// Through the real /mcp endpoint with auth on: a token scoped to the tool can
// call it, a token scoped to another shipyard tool cannot.
func TestMCPPerformanceToolsGoThroughTokenScopes(t *testing.T) {
	srv, authStore := newTestServerWithAuth(t)
	srv.SetProxyManager(&mockProxyManager{})
	srv.Monitor().RecordCall(perfCall("alpha", "search", time.Millisecond, false))
	srv.Monitor().Tick(time.Now())
	handler, err := srv.Handler()
	if err != nil {
		t.Fatal(err)
	}
	allowed, _, err := authStore.GenerateToken("perf", 0, []string{"shipyard:performance_summary"})
	if err != nil {
		t.Fatal(err)
	}
	other, _, err := authStore.GenerateToken("status-only", 0, []string{"shipyard:status"})
	if err != nil {
		t.Fatal(err)
	}
	call := func(token string) map[string]any {
		body := `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"shipyard__performance_summary","arguments":{}}}`
		req := httptest.NewRequest(http.MethodPost, "/mcp", strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		var resp map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatalf("decode %q: %v", w.Body.String(), err)
		}
		return resp
	}

	ok := call(allowed)
	result, _ := ok["result"].(map[string]any)
	sc, _ := result["structuredContent"].(map[string]any)
	if sc == nil || sc["summary"] == nil {
		t.Fatalf("in-scope call: %v", ok)
	}
	denied := call(other)
	errObj, _ := denied["error"].(map[string]any)
	if errObj == nil || errObj["code"] != float64(-32001) {
		t.Fatalf("out-of-scope call was not refused with -32001: %v", denied)
	}

	// Every performance tool goes through the same scope check.
	args := map[string]string{"performance_metrics": `{"metric":"calls_per_s"}`}
	for _, name := range performanceToolNames {
		scoped, _, err := authStore.GenerateToken("only-"+name, 0, []string{"shipyard:" + name})
		if err != nil {
			t.Fatal(err)
		}
		a := args[name]
		if a == "" {
			a = `{}`
		}
		body := `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"shipyard__` + name + `","arguments":` + a + `}}`
		for _, tc := range []struct {
			token   string
			allowed bool
		}{{scoped, true}, {other, false}} {
			req := httptest.NewRequest(http.MethodPost, "/mcp", strings.NewReader(body))
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("Authorization", "Bearer "+tc.token)
			w := httptest.NewRecorder()
			handler.ServeHTTP(w, req)
			var resp map[string]any
			if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
				t.Fatalf("%s: decode %q: %v", name, w.Body.String(), err)
			}
			errObj, _ := resp["error"].(map[string]any)
			if tc.allowed && (errObj != nil || resp["result"] == nil) {
				t.Fatalf("%s with its own scope: %v", name, resp)
			}
			if !tc.allowed && (errObj == nil || errObj["code"] != float64(-32001)) {
				t.Fatalf("%s without its scope was not refused with -32001: %v", name, resp)
			}
		}
	}
}

func TestMCPPerformanceCompare(t *testing.T) {
	srv := newTestServer(t)
	srv.Monitor().RecordCall(perfCall("alpha", "search", 10*time.Millisecond, false))
	srv.Monitor().Tick(time.Now())

	var res performance.CompareResult
	call := callSelf(t, srv, "performance_compare", `{"baseline_days":3,"min_calls":1}`, &res)
	if res.BaselineDays != 3 || len(res.Tools) != 1 || res.Tools[0].Tool != "search" || res.Tools[0].Current.Calls != 1 {
		t.Fatalf("compare = %+v", res)
	}
	text := call["content"].([]map[string]string)[0]["text"]
	if !strings.Contains(text, "search") {
		t.Fatalf("text should name the tool: %q", text)
	}
	for _, bad := range []string{`{"baseline_days":0.5}`, `{"baseline_days":400}`, `{"extra":1}`} {
		if _, err := srv.DispatchSelf(context.Background(), "performance_compare", json.RawMessage(bad)); err == nil {
			t.Fatalf("arguments %s accepted", bad)
		}
	}
	// The daily windows are accepted by the other tools too.
	var stats struct {
		Tools []performance.ToolStat `json:"tools"`
	}
	callSelf(t, srv, "tool_stats", `{"window":"30d"}`, &stats)
	if len(stats.Tools) != 1 {
		t.Fatalf("tool_stats 30d = %+v", stats.Tools)
	}
	var series performance.SeriesResult
	callSelf(t, srv, "performance_metrics", `{"metric":"heap_bytes","window":"90d"}`, &series)
	if len(series.Points) != 90 {
		t.Fatalf("90d heap series has %d points", len(series.Points))
	}
	srv.Monitor().RecordCall(performance.CallEvent{Server: "alpha", Method: "tools/list", Duration: time.Millisecond})
	srv.Monitor().Tick(time.Now())
	call = callSelf(t, srv, "performance_compare", `{"min_calls":1}`, nil)
	if text := call["content"].([]map[string]string)[0]["text"]; !strings.Contains(text, "alpha tools/list") {
		t.Fatalf("a method without a tool should be named by its method: %q", text)
	}
}
