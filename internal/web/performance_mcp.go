package web

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/sloik/shipyard/internal/capture"
	"github.com/sloik/shipyard/internal/performance"
)

// Shipyard's MCP performance query tools (ADR-006). All are read-only and read
// the monitor's immutable snapshot. The one exception is events_query with
// include_payload, which looks payloads up in the capture store: it does so on
// the caller's request, with a timeout, at most one lookup at a time, and never
// on the proxy path.

const (
	maxEventPayloadBytes = 4096            // per payload, after which it is cut
	maxPayloadEvents     = 20              // events per call when payloads are included
	payloadLookupTimeout = 2 * time.Second // waiting for the capture store
)

const windowSchema = `"window":{"type":"string","enum":["15m","1h","24h","7d","30d","90d"],"description":"Time window (default 15m; tool_stats default 1h). 7d, 30d and 90d have one point per UTC day and survive restarts."}`

var performanceMCPTools = []shipyardManagementTool{
	{
		Name:        "performance_summary",
		Description: "Current Shipyard performance: health, tool-call rate, error rate and p50/p95/p99 latency over the last minute, memory, goroutines, GC pauses, capture queue and drops, and active alerts.",
		InputSchema: json.RawMessage(`{"type":"object","properties":{},"additionalProperties":false}`),
	},
	{
		Name:        "performance_metrics",
		Description: "Time series of one performance metric over 15m, 1h, 24h, 7d, 30d or 90d. Call metrics (calls_per_s, errors_per_s, error_rate, latency_*) accept server and tool filters; the others describe the whole process.",
		InputSchema: json.RawMessage(`{"type":"object","properties":{` +
			`"metric":{"type":"string","enum":` + mustJSON(performance.MetricNames()) + `},` +
			`"server":{"type":"string","description":"Only calls to this child server"},` +
			`"tool":{"type":"string","description":"Only this tool (or method, for non-tools/call requests)"},` +
			windowSchema + `,` +
			`"step":{"type":"integer","minimum":1,"description":"Seconds per point; a multiple of the window's resolution (default depends on the window)"}` +
			`},"required":["metric"],"additionalProperties":false}`),
	},
	{
		Name:        "performance_alerts",
		Description: "Active performance alerts (pending or firing), recent firing/resolved transitions (newest first) and the alert rules with their thresholds.",
		InputSchema: json.RawMessage(`{"type":"object","properties":{` +
			`"state":{"type":"string","enum":["pending","firing"],"description":"Only active alerts in this state"},` +
			`"since":{"type":"string","description":"Only transitions at or after this time (RFC 3339 or unix seconds)"},` +
			`"limit":{"type":"integer","minimum":1,"maximum":200,"description":"Transitions to return (default 50)"}` +
			`},"additionalProperties":false}`),
	},
	{
		Name:        "tool_stats",
		Description: "Per server and tool: calls, errors, error rate and latency percentiles over a window, sorted by calls, errors, error_rate, p95 or max.",
		InputSchema: json.RawMessage(`{"type":"object","properties":{` +
			`"server":{"type":"string"},"tool":{"type":"string"},` + windowSchema + `,` +
			`"sort":{"type":"string","enum":["calls","errors","error_rate","p95","max"],"description":"Sort order, descending (default calls)"},` +
			`"limit":{"type":"integer","minimum":1,"maximum":200,"description":"Rows to return (default 20)"}` +
			`},"additionalProperties":false}`),
	},
	{
		Name:        "events_query",
		Description: "Recent events, newest first: tool and child calls, child server status changes and alert transitions. Payloads are left out unless include_payload is true; then they are cut to 4 KiB and follow each tool's log_level.",
		InputSchema: json.RawMessage(`{"type":"object","properties":{` +
			`"kind":{"type":"string","enum":["call","lifecycle","alert"]},` +
			`"server":{"type":"string"},"tool":{"type":"string"},` +
			`"status":{"type":"string","description":"ok, error, timeout or canceled for calls; a status such as crashed for lifecycle events; firing or resolved for alerts"},` +
			`"since":{"type":"string","description":"RFC 3339 or unix seconds"},` +
			`"until":{"type":"string","description":"RFC 3339 or unix seconds"},` +
			`"limit":{"type":"integer","minimum":1,"maximum":500,"description":"Events to return (default 50; at most 20 with include_payload)"},` +
			`"cursor":{"type":"integer","minimum":1,"description":"next_cursor from the previous page"},` +
			`"include_payload":{"type":"boolean","description":"Add request and response payloads from the capture store"}` +
			`},"additionalProperties":false}`),
	},
	{
		Name: "performance_compare",
		Description: "Is performance up or down? Compares each tool's last 24 hours with its average over the previous whole days (default 7) " +
			"and flags tools that got slower (p95 up 50% and 5 ms), faster, or more or less error-prone (5 points); also Shipyard's own calls, memory and goroutine peaks. " +
			"Regressions come first.",
		InputSchema: json.RawMessage(`{"type":"object","properties":{` +
			`"server":{"type":"string"},"tool":{"type":"string"},` +
			`"baseline_days":{"type":"integer","minimum":1,"maximum":` + strconv.Itoa(performance.MaxBaselineDays) + `,"description":"Whole days before the last 24 hours to compare with (default 7)"},` +
			`"min_calls":{"type":"integer","minimum":1,"description":"Calls each period needs for a verdict (default 20)"},` +
			`"limit":{"type":"integer","minimum":1,"maximum":200,"description":"Tools to return (default 50)"}` +
			`},"additionalProperties":false}`),
	},
}

func mustJSON(v any) string {
	b, err := json.Marshal(v)
	if err != nil {
		panic(err)
	}
	return string(b)
}

func isPerformanceTool(name string) bool {
	for _, t := range performanceMCPTools {
		if t.Name == name {
			return true
		}
	}
	return false
}

// decodeArgs decodes tool arguments strictly: unknown fields are errors.
func decodeArgs(arguments json.RawMessage, out any) error {
	if len(bytes.TrimSpace(arguments)) == 0 || string(bytes.TrimSpace(arguments)) == "null" {
		return nil
	}
	dec := json.NewDecoder(bytes.NewReader(arguments))
	dec.DisallowUnknownFields()
	if err := dec.Decode(out); err != nil {
		return fmt.Errorf("invalid arguments: %w", err)
	}
	return nil
}

func toolResult(text string, structured any) map[string]interface{} {
	return map[string]interface{}{
		"content":           []map[string]string{{"type": "text", "text": text}},
		"structuredContent": structured,
	}
}

func (s *Server) dispatchPerformanceTool(ctx context.Context, name string, arguments json.RawMessage) (map[string]interface{}, error) {
	snap := s.monitor.Snapshot()
	switch name {
	case "performance_summary":
		if err := decodeArgs(arguments, &struct{}{}); err != nil {
			return nil, err
		}
		sum := snap.Summary
		text := fmt.Sprintf("Shipyard health %s. Last minute: %d calls (%.1f/s), %.1f%% errors, p50 %.1f ms, p95 %.1f ms, p99 %.1f ms. "+
			"Heap %.1f MiB, Go memory %.1f MiB, %d goroutines, GC pause p99 %.2f ms. Capture queue %d, %d dropped; telemetry dropped %d. "+
			"%d active alert(s), %d firing.",
			sum.Health, sum.Calls1m, sum.CallsPerSecond, sum.ErrorRate*100, sum.P50Ms, sum.P95Ms, sum.P99Ms,
			sum.HeapBytes/(1<<20), sum.MemTotalBytes/(1<<20), sum.Goroutines, sum.GCPauseP99Ms,
			sum.CaptureQueueDepth, sum.CaptureDropsTotal, sum.TelemetryDropsTotal, sum.ActiveAlerts, sum.FiringAlerts)
		return toolResult(text, map[string]any{"time": snap.Time, "summary": sum, "active_alerts": nonNilAlerts(snap.ActiveAlerts)}), nil

	case "performance_metrics":
		var args struct {
			Metric string `json:"metric"`
			Server string `json:"server"`
			Tool   string `json:"tool"`
			Window string `json:"window"`
			Step   int    `json:"step"`
		}
		if err := decodeArgs(arguments, &args); err != nil {
			return nil, err
		}
		if args.Metric == "" {
			return nil, fmt.Errorf("argument 'metric' is required; one of %s", strings.Join(performance.MetricNames(), ", "))
		}
		res, err := snap.Series(performance.SeriesQuery{Metric: args.Metric, Server: args.Server, Tool: args.Tool,
			Window: args.Window, StepSeconds: args.Step})
		if err != nil {
			return nil, err
		}
		return toolResult(seriesText(res), res), nil

	case "performance_alerts":
		var args struct {
			State string `json:"state"`
			Since string `json:"since"`
			Limit int    `json:"limit"`
		}
		if err := decodeArgs(arguments, &args); err != nil {
			return nil, err
		}
		since, err := parseTimeArg("since", args.Since)
		if err != nil {
			return nil, err
		}
		res := snap.Alerts(performance.AlertQuery{State: args.State, Since: since, Limit: args.Limit})
		var b strings.Builder
		fmt.Fprintf(&b, "%d active alert(s), %d recent transition(s).", len(res.Active), len(res.Recent))
		for _, a := range res.Active {
			fmt.Fprintf(&b, "\n- %s %s (%s): %g %s, threshold %g", a.State, a.RuleID, a.Severity, a.Value, a.Unit, a.Threshold)
		}
		return toolResult(b.String(), res), nil

	case "tool_stats":
		var args struct {
			Server string `json:"server"`
			Tool   string `json:"tool"`
			Window string `json:"window"`
			Sort   string `json:"sort"`
			Limit  int    `json:"limit"`
		}
		if err := decodeArgs(arguments, &args); err != nil {
			return nil, err
		}
		stats, err := snap.ToolStats(performance.ToolStatsQuery{Server: args.Server, Tool: args.Tool,
			Window: args.Window, Sort: args.Sort, Limit: args.Limit})
		if err != nil {
			return nil, err
		}
		var b strings.Builder
		fmt.Fprintf(&b, "%d row(s).", len(stats))
		for _, t := range stats {
			fmt.Fprintf(&b, "\n- %s %s %s: %d calls, %d errors (%.1f%%), p50 %.1f ms, p95 %.1f ms, max %.1f ms",
				t.Server, t.Method, t.Tool, t.Calls, t.Errors, t.ErrorRate*100, t.P50Ms, t.P95Ms, t.MaxMs)
		}
		return toolResult(b.String(), map[string]any{"tools": stats}), nil

	case "performance_compare":
		var args struct {
			Server       string `json:"server"`
			Tool         string `json:"tool"`
			BaselineDays int    `json:"baseline_days"`
			MinCalls     int    `json:"min_calls"`
			Limit        int    `json:"limit"`
		}
		if err := decodeArgs(arguments, &args); err != nil {
			return nil, err
		}
		res, err := snap.Compare(performance.CompareQuery{Server: args.Server, Tool: args.Tool,
			BaselineDays: args.BaselineDays, MinCalls: args.MinCalls, Limit: args.Limit})
		if err != nil {
			return nil, err
		}
		return toolResult(compareText(res), res), nil

	case "events_query":
		var args struct {
			Kind           string `json:"kind"`
			Server         string `json:"server"`
			Tool           string `json:"tool"`
			Status         string `json:"status"`
			Since          string `json:"since"`
			Until          string `json:"until"`
			Limit          int    `json:"limit"`
			Cursor         uint64 `json:"cursor"`
			IncludePayload bool   `json:"include_payload"`
		}
		if err := decodeArgs(arguments, &args); err != nil {
			return nil, err
		}
		since, err := parseTimeArg("since", args.Since)
		if err != nil {
			return nil, err
		}
		until, err := parseTimeArg("until", args.Until)
		if err != nil {
			return nil, err
		}
		limit := args.Limit
		if args.IncludePayload && (limit <= 0 || limit > maxPayloadEvents) {
			limit = maxPayloadEvents
		}
		page := snap.Events(performance.EventQuery{Kind: args.Kind, Server: args.Server, Tool: args.Tool,
			Status: args.Status, Since: since, Until: until, Limit: limit, Cursor: args.Cursor})
		text := fmt.Sprintf("%d event(s), newest first.", len(page.Events))
		if page.NextCursor != 0 {
			text += fmt.Sprintf(" More with cursor %d.", page.NextCursor)
		}
		if !args.IncludePayload {
			return toolResult(text, page), nil
		}
		return toolResult(text, map[string]any{
			"events":      s.attachPayloads(ctx, page.Events),
			"next_cursor": page.NextCursor,
		}), nil
	}
	return nil, fmt.Errorf("unknown shipyard tool: %q", name)
}

func parseTimeArg(name, v string) (time.Time, error) {
	if v == "" {
		return time.Time{}, nil
	}
	if t, err := time.Parse(time.RFC3339, v); err == nil {
		return t, nil
	}
	if n, err := strconv.ParseInt(v, 10, 64); err == nil {
		return time.Unix(n, 0).UTC(), nil
	}
	return time.Time{}, fmt.Errorf("%s must be RFC 3339 or unix seconds", name)
}

func seriesText(res performance.SeriesResult) string {
	var n int
	var lo, hi, last float64
	for _, p := range res.Points {
		if p.V == nil {
			continue
		}
		v := *p.V
		if n == 0 || v < lo {
			lo = v
		}
		if n == 0 || v > hi {
			hi = v
		}
		last = v
		n++
	}
	scope := ""
	if res.Server != "" || res.Tool != "" {
		scope = fmt.Sprintf(" for %s %s", res.Server, res.Tool)
	}
	if n == 0 {
		return fmt.Sprintf("%s%s over %s: %d points, no data.", res.Metric, scope, res.Window, len(res.Points))
	}
	return fmt.Sprintf("%s%s over %s (step %ds): %d points, %d with data; min %g, max %g, latest %g %s.",
		res.Metric, scope, res.Window, res.StepSeconds, len(res.Points), n, lo, hi, last, res.Unit)
}

// ---- payloads --------------------------------------------------------------

type eventWithPayload struct {
	performance.Event
	RequestPayload   string `json:"request_payload,omitempty"`
	ResponsePayload  string `json:"response_payload,omitempty"`
	PayloadTruncated bool   `json:"payload_truncated,omitempty"`
	PayloadStatus    string `json:"payload_status,omitempty"`
}

type payloadPair struct{ request, response string }

// attachPayloads adds captured payloads to call events. It waits for the store
// at most payloadLookupTimeout; one lookup runs at a time, so a stalled store
// can hold at most one goroutine.
func (s *Server) attachPayloads(ctx context.Context, events []performance.Event) []eventWithPayload {
	out := make([]eventWithPayload, len(events))
	var wanted []int
	for i, e := range events {
		out[i].Event = e
		if e.Kind != "call" || e.RequestID == "" {
			continue
		}
		switch level := s.toolLogLevel(e.Server, e.Tool); level {
		case "status_only", "none":
			out[i].PayloadStatus = "withheld by log_level " + level
		default:
			wanted = append(wanted, i)
		}
	}
	if len(wanted) == 0 {
		return out
	}
	unavailable := func(why string) []eventWithPayload {
		for _, i := range wanted {
			out[i].PayloadStatus = "unavailable: " + why
		}
		return out
	}
	if s.store == nil {
		return unavailable("traffic capture is off")
	}
	if !s.payloadLookupBusy.CompareAndSwap(false, true) {
		return unavailable("another payload lookup is still running")
	}
	lookup := make([]performance.Event, len(wanted))
	for j, i := range wanted {
		lookup[j] = events[i]
	}
	done := make(chan map[string]payloadPair, 1)
	go func() {
		defer s.payloadLookupBusy.Store(false)
		done <- s.lookupPayloads(lookup)
	}()
	timer := time.NewTimer(payloadLookupTimeout)
	defer timer.Stop()
	var pairs map[string]payloadPair
	select {
	case pairs = <-done:
	case <-timer.C:
		return unavailable("the capture store is busy")
	case <-ctx.Done():
		return unavailable(ctx.Err().Error())
	}
	for _, i := range wanted {
		e := events[i]
		pair, ok := pairs[e.Server+"\x00"+e.RequestID]
		if !ok {
			out[i].PayloadStatus = "not captured"
			continue
		}
		var cut1, cut2 bool
		out[i].RequestPayload, cut1 = capPayload(pair.request)
		if s.toolLogLevel(e.Server, e.Tool) != "args_only" {
			out[i].ResponsePayload, cut2 = capPayload(pair.response)
		}
		out[i].PayloadTruncated = cut1 || cut2
		out[i].PayloadStatus = "ok"
	}
	return out
}

// lookupPayloads finds the captured request and response of each call event
// by server and JSON-RPC request ID.
func (s *Server) lookupPayloads(events []performance.Event) map[string]payloadPair {
	pairs := make(map[string]payloadPair)
	from, to := events[0].Time, events[0].Time
	for _, e := range events {
		if e.Time.Before(from) {
			from = e.Time
		}
		if e.Time.After(to) {
			to = e.Time
		}
	}
	// A call is recorded when it ends; its request was captured when it began.
	fromMs := from.Add(-10 * time.Minute).UnixMilli()
	toMs := to.Add(5 * time.Second).UnixMilli()
	page, err := s.store.QueryFiltered(capture.QueryFilter{Page: 1, PageSize: 1000,
		Direction: capture.DirectionClientToServer, FromTs: &fromMs, ToTs: &toMs})
	if err != nil {
		return pairs
	}
	want := make(map[string]bool, len(events))
	for _, e := range events {
		want[e.Server+"\x00"+e.RequestID] = true
	}
	for _, row := range page.Items {
		key := row.ServerName + "\x00" + row.MessageID
		if !want[key] {
			continue
		}
		pair := payloadPair{request: row.Payload}
		if row.MatchedID != 0 {
			if _, resp, err := s.store.GetByID(row.ID); err == nil && resp != nil {
				pair.response = resp.Payload
			}
		}
		pairs[key] = pair
		delete(want, key)
	}
	return pairs
}

func (s *Server) toolLogLevel(server, tool string) string {
	if level := s.toolLogLevels[server][tool]; level != "" {
		return level
	}
	return "full"
}

// capPayload cuts a payload to maxEventPayloadBytes on a UTF-8 boundary.
func capPayload(p string) (string, bool) {
	if len(p) <= maxEventPayloadBytes {
		return p, false
	}
	cut := p[:maxEventPayloadBytes]
	for !utf8.ValidString(cut) && len(cut) > 0 {
		cut = cut[:len(cut)-1]
	}
	return cut + "…[truncated]", true
}

func compareText(res performance.CompareResult) string {
	var b strings.Builder
	p := res.Process
	fmt.Fprintf(&b, "Last 24 h vs the %d day(s) before (%s to %s). Shipyard: %d calls, p95 %.1f ms (baseline %d calls, p95 %.1f ms); peak heap %.1f MiB (baseline daily peak %.1f MiB).",
		res.BaselineDays, res.BaselineFrom.Format("2006-01-02"), res.BaselineTo.Format("2006-01-02"),
		p.Current.Calls, p.Current.P95Ms, p.Baseline.Calls, p.Baseline.P95Ms,
		p.PeakHeapBytes/(1<<20), p.BaselinePeakHeapBytes/(1<<20))
	for _, t := range res.Tools {
		name := t.Tool
		if name == "" {
			name = t.Method
		}
		fmt.Fprintf(&b, "\n- %s: %s %s: p95 %.1f ms vs %.1f ms, errors %.1f%% vs %.1f%%, %d vs %d calls",
			t.Verdict, t.Server, name, t.Current.P95Ms, t.Baseline.P95Ms,
			t.Current.ErrorRate*100, t.Baseline.ErrorRate*100, t.Current.Calls, t.Baseline.Calls)
	}
	return b.String()
}
