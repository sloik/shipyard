package performance

import (
	"fmt"
	"sort"
	"time"
)

// Snapshot is an immutable view of the monitor at one moment. Readers may
// keep and query it from any goroutine; nothing changes it after publication.
type Snapshot struct {
	Time         time.Time   `json:"time"`
	Summary      Summary     `json:"summary"`
	ActiveAlerts []Alert     `json:"active_alerts"`
	Rules        []AlertRule `json:"rules"`

	sec                int64
	calls1s, calls1m   ringView[callStats]
	http1s, http1m     ringView[callStats]
	gauges1s, gauges1m ringView[gaugeStats]
	calls1d, http1d    ringView[callStats]
	gauges1d           ringView[gaugeStats]
	tools              []*keyView
	servers            map[string]*keyView
	events             []Event
	alertHistory       []AlertTransition
}

// Summary holds the headline numbers of the dashboard. Call figures cover the
// last minute.
type Summary struct {
	Health        string `json:"health"` // ok, degraded (a warning fires) or critical
	UptimeSeconds int64  `json:"uptime_seconds"`

	Calls1m        uint64  `json:"calls_1m"`
	Errors1m       uint64  `json:"errors_1m"`
	CallsPerSecond float64 `json:"calls_per_second"`
	ErrorRate      float64 `json:"error_rate"`
	P50Ms          float64 `json:"p50_ms"`
	P95Ms          float64 `json:"p95_ms"`
	P99Ms          float64 `json:"p99_ms"`

	HTTPRequests1m uint64  `json:"http_requests_1m"`
	HTTPP95Ms      float64 `json:"http_p95_ms"`
	HTTPInflight   int64   `json:"http_inflight"`

	HeapBytes           float64 `json:"heap_bytes"`
	MemTotalBytes       float64 `json:"mem_total_bytes"`
	Goroutines          int     `json:"goroutines"`
	GCPauseP99Ms        float64 `json:"gc_pause_p99_ms"`
	CaptureQueueDepth   int64   `json:"capture_queue_depth"`
	CaptureDropsTotal   uint64  `json:"capture_drops_total"`
	TelemetryDropsTotal uint64  `json:"telemetry_drops_total"`
	ChildRestartsTotal  int64   `json:"child_restarts_total"`
	WSClients           int     `json:"ws_clients"`

	ActiveAlerts int `json:"active_alerts"`
	FiringAlerts int `json:"firing_alerts"`
}

// Event is one entry of the event log: a call, a child status change or an
// alert transition. It never contains payloads.
type Event struct {
	Seq        uint64    `json:"seq"`
	Time       time.Time `json:"time"`
	Kind       string    `json:"kind"` // call, lifecycle, alert
	Server     string    `json:"server,omitempty"`
	Method     string    `json:"method,omitempty"`
	Tool       string    `json:"tool,omitempty"`
	Status     string    `json:"status"`
	DurationMs float64   `json:"duration_ms,omitempty"`
	Reason     string    `json:"reason,omitempty"`
	RequestID  string    `json:"request_id,omitempty"`
	Message    string    `json:"message,omitempty"`
	Rule       string    `json:"rule,omitempty"`
	Severity   string    `json:"severity,omitempty"`
}

type keyView struct {
	key      toolKey
	minute   ringView[callStats]
	hour     ringView[callStats]
	day      ringView[callStats]
	lastSeen int64
}

// buildSnapshotLocked copies slot pointers, not data: finished slots never
// change, and current slots are cloned.
func (m *Monitor) buildSnapshotLocked(now time.Time) *Snapshot {
	st := &m.st
	sec := st.sec
	s := &Snapshot{
		Time:     now,
		sec:      sec,
		calls1s:  st.calls1s.view(sec),
		calls1m:  st.calls1m.view(sec),
		http1s:   st.http1s.view(sec),
		http1m:   st.http1m.view(sec),
		gauges1s: st.gauges1s.view(sec),
		gauges1m: st.gauges1m.view(sec),
		calls1d:  st.calls1d.view(sec),
		http1d:   st.http1d.view(sec),
		gauges1d: st.gauges1d.view(sec),
		tools:    make([]*keyView, 0, len(st.tools)),
		servers:  make(map[string]*keyView, len(st.servers)),
		events:   st.events[:len(st.events):len(st.events)],
		Rules:    append([]AlertRule(nil), st.rules...),
	}
	s.alertHistory = st.alertHistory[:len(st.alertHistory):len(st.alertHistory)]
	for _, ks := range st.tools {
		s.tools = append(s.tools, ks.viewLocked(sec))
	}
	for name, ks := range st.servers {
		s.servers[name] = ks.viewLocked(sec)
	}

	for _, r := range st.rules { // stable order
		if a := st.alerts[r.ID]; a != nil {
			c := *a
			s.ActiveAlerts = append(s.ActiveAlerts, c)
		}
	}

	calls := sumCalls(s.calls1s, sec-59, sec)
	httpCalls := sumCalls(s.http1s, sec-59, sec)
	g := st.gaugeNow
	sum := Summary{
		Health:              "ok",
		UptimeSeconds:       int64(now.Sub(m.start).Seconds()),
		Calls1m:             calls.count,
		Errors1m:            calls.errors,
		CallsPerSecond:      float64(calls.count) / 60,
		ErrorRate:           calls.errorRate(),
		P50Ms:               calls.quantileMs(0.50),
		P95Ms:               calls.quantileMs(0.95),
		P99Ms:               calls.quantileMs(0.99),
		HTTPRequests1m:      httpCalls.count,
		HTTPP95Ms:           httpCalls.quantileMs(0.95),
		HTTPInflight:        int64(g[gHTTPInflight]),
		HeapBytes:           g[gHeapBytes],
		MemTotalBytes:       g[gMemTotalBytes],
		Goroutines:          int(g[gGoroutines]),
		GCPauseP99Ms:        g[gGCPauseP99Ms],
		CaptureQueueDepth:   int64(g[gCaptureQueue]),
		CaptureDropsTotal:   uint64(g[gCaptureDropsTotal]),
		TelemetryDropsTotal: uint64(g[gTelemetryDropsTotal]),
		ChildRestartsTotal:  int64(g[gRestartsTotal]),
		WSClients:           int(g[gWSClients]),
		ActiveAlerts:        len(s.ActiveAlerts),
	}
	for _, a := range s.ActiveAlerts {
		if a.State != "firing" {
			continue
		}
		sum.FiringAlerts++
		if a.Severity == "critical" {
			sum.Health = "critical"
		} else if sum.Health == "ok" {
			sum.Health = "degraded"
		}
	}
	s.Summary = sum
	return s
}

// viewLocked rebuilds the key's view only when it changed since the last one.
func (k *keyState) viewLocked(sec int64) *keyView {
	if k.dirty || k.view == nil {
		k.view = &keyView{key: k.key, minute: k.minute.view(sec), hour: k.hour.view(sec), day: k.day.view(sec), lastSeen: k.lastSeen}
		k.dirty = false
	}
	return k.view
}

// ---- series ---------------------------------------------------------------

// MaxSeriesPoints bounds every series response.
const MaxSeriesPoints = 1440

type SeriesQuery struct {
	Metric      string
	Server      string
	Tool        string
	Window      string // 15m (default), 1h, 24h
	StepSeconds int    // 0 picks a default for the window
}

type SeriesPoint struct {
	T int64    `json:"t"` // unix seconds, start of the step
	V *float64 `json:"v"` // null when there is no data
}

type SeriesResult struct {
	Metric      string `json:"metric"`
	Unit        string `json:"unit"`
	Server      string `json:"server,omitempty"`
	Tool        string `json:"tool,omitempty"`
	Window      string `json:"window"`
	StepSeconds int64  `json:"step_seconds"`
	// LastSeconds is what rates in the last point (the current slot) are
	// divided by: the seconds that have passed, but at least a quarter of
	// the step, so one early call does not read as a spike.
	LastSeconds int64         `json:"last_seconds"`
	Points      []SeriesPoint `json:"points"`
}

type metricSource uint8

const (
	srcCalls metricSource = iota
	srcHTTP
	srcGauge
)

type metricDef struct {
	unit   string
	source metricSource
	gauge  int
	calls  func(c *callStats, step int64) (float64, bool)
}

func callMetric(unit string, fn func(c *callStats, step int64) (float64, bool)) metricDef {
	return metricDef{unit: unit, source: srcCalls, calls: fn}
}

func latency(q float64) func(c *callStats, _ int64) (float64, bool) {
	return func(c *callStats, _ int64) (float64, bool) { return c.quantileMs(q), c.count > 0 }
}

var perSecond = func(c *callStats, step int64) (float64, bool) { return float64(c.count) / float64(step), true }

// Metrics lists every metric Series accepts. Call metrics accept server and
// tool filters; the others describe the whole process.
var metricDefs = map[string]metricDef{
	"calls_per_s":    callMetric("calls/s", perSecond),
	"errors_per_s":   callMetric("errors/s", func(c *callStats, step int64) (float64, bool) { return float64(c.errors) / float64(step), true }),
	"error_rate":     callMetric("ratio", func(c *callStats, _ int64) (float64, bool) { return c.errorRate(), c.count > 0 }),
	"latency_p50_ms": callMetric("ms", latency(0.50)),
	"latency_p95_ms": callMetric("ms", latency(0.95)),
	"latency_p99_ms": callMetric("ms", latency(0.99)),
	"latency_max_ms": callMetric("ms", func(c *callStats, _ int64) (float64, bool) { return float64(c.maxNs) / 1e6, c.count > 0 }),
	"latency_avg_ms": callMetric("ms", func(c *callStats, _ int64) (float64, bool) { return c.avgMs(), c.count > 0 }),

	"http_requests_per_s": {unit: "requests/s", source: srcHTTP, calls: perSecond},
	"http_latency_p95_ms": {unit: "ms", source: srcHTTP, calls: latency(0.95)},

	"heap_bytes":          {unit: "bytes", source: srcGauge, gauge: gHeapBytes},
	"mem_total_bytes":     {unit: "bytes", source: srcGauge, gauge: gMemTotalBytes},
	"goroutines":          {unit: "count", source: srcGauge, gauge: gGoroutines},
	"gc_pause_p99_ms":     {unit: "ms", source: srcGauge, gauge: gGCPauseP99Ms},
	"capture_queue_depth": {unit: "entries", source: srcGauge, gauge: gCaptureQueue},
	"capture_drops":       {unit: "entries", source: srcGauge, gauge: gCaptureDropsTotal},
	"telemetry_drops":     {unit: "events", source: srcGauge, gauge: gTelemetryDropsTotal},
	"child_restarts":      {unit: "restarts", source: srcGauge, gauge: gRestartsTotal},
	"ws_clients":          {unit: "count", source: srcGauge, gauge: gWSClients},
	"http_inflight":       {unit: "count", source: srcGauge, gauge: gHTTPInflight},
}

// MetricNames returns the metric names Series accepts, sorted.
func MetricNames() []string {
	names := make([]string, 0, len(metricDefs))
	for n := range metricDefs {
		names = append(names, n)
	}
	sort.Strings(names)
	return names
}

type windowSpec struct {
	span        int64
	defaultStep int64
}

var windows = map[string]windowSpec{
	"15m": {900, 5},
	"1h":  {3600, 60},
	"24h": {86400, 300},
	// Daily windows, one point per UTC day, kept for DayRetention days.
	"7d":  {7 * daySeconds, daySeconds},
	"30d": {30 * daySeconds, daySeconds},
	"90d": {90 * daySeconds, daySeconds},
}

// WindowNames lists the accepted windows, shortest first.
var WindowNames = []string{"15m", "1h", "24h", "7d", "30d", "90d"}

func isDaily(spec windowSpec) bool { return spec.defaultStep == daySeconds }

func parseWindow(w string) (string, windowSpec, error) {
	if w == "" {
		w = "15m"
	}
	spec, ok := windows[w]
	if !ok {
		return "", windowSpec{}, fmt.Errorf("unknown window %q (use 15m, 1h, 24h, 7d, 30d or 90d)", w)
	}
	return w, spec, nil
}

// Series returns one metric over a window, oldest point first.
func (s *Snapshot) Series(q SeriesQuery) (SeriesResult, error) {
	def, ok := metricDefs[q.Metric]
	if !ok {
		return SeriesResult{}, fmt.Errorf("unknown metric %q", q.Metric)
	}
	window, spec, err := parseWindow(q.Window)
	if err != nil {
		return SeriesResult{}, err
	}
	keyed := q.Server != "" || q.Tool != ""
	if keyed && def.source != srcCalls {
		return SeriesResult{}, fmt.Errorf("metric %q describes the whole process; it takes no server or tool", q.Metric)
	}

	// Pick the finest ring that covers the window.
	var calls ringView[callStats]
	var gauges ringView[gaugeStats]
	var base int64
	switch {
	case keyed:
		var views []*keyView
		if q.Tool == "" {
			if v := s.servers[q.Server]; v != nil {
				views = []*keyView{v}
			}
		} else {
			for _, v := range s.tools {
				if v.key.tool == q.Tool && (q.Server == "" || v.key.server == q.Server) {
					views = append(views, v)
				}
			}
		}
		switch {
		case isDaily(spec):
			base, calls = daySeconds, mergeKeyViews(views, func(v *keyView) ringView[callStats] { return v.day }, daySeconds)
		case window == "24h":
			base, calls = 3600, mergeKeyViews(views, func(v *keyView) ringView[callStats] { return v.hour }, 3600)
		default:
			base, calls = 60, mergeKeyViews(views, func(v *keyView) ringView[callStats] { return v.minute }, 60)
		}
	case def.source == srcGauge && isDaily(spec):
		gauges, base = s.gauges1d, daySeconds
	case def.source == srcGauge:
		gauges, base = s.gauges1s, 1
		if window != "15m" {
			gauges, base = s.gauges1m, 60
		}
	case isDaily(spec):
		calls, base = s.calls1d, daySeconds
		if def.source == srcHTTP {
			calls = s.http1d
		}
	default:
		calls, base = s.calls1s, 1
		if def.source == srcHTTP {
			calls = s.http1s
		}
		if window != "15m" {
			calls, base = s.calls1m, 60
			if def.source == srcHTTP {
				calls = s.http1m
			}
		}
	}

	step := int64(q.StepSeconds)
	if step == 0 {
		step = max(spec.defaultStep, base)
	}
	if step < base || step%base != 0 {
		return SeriesResult{}, fmt.Errorf("step_seconds must be a multiple of %d for window %s", base, window)
	}
	n := spec.span / step
	if n > MaxSeriesPoints {
		return SeriesResult{}, fmt.Errorf("step_seconds %d gives %d points; the limit is %d", step, n, MaxSeriesPoints)
	}
	if n < 1 {
		n = 1
	}

	res := SeriesResult{Metric: q.Metric, Unit: def.unit, Server: q.Server, Tool: q.Tool,
		Window: window, StepSeconds: step, Points: make([]SeriesPoint, 0, n)}
	last := s.sec - mod(s.sec, step)
	first := last - (n-1)*step
	res.LastSeconds = currentSlotDivisor(s.sec, last, step)
	if def.source == srcGauge {
		res.Points = gaugePoints(gauges, def.gauge, first, n, step)
		return res, nil
	}
	for t := first; t <= last; t += step {
		c := sumCalls(calls, t, t+step-1)
		p := SeriesPoint{T: t}
		// The current slot is not over: a rate is per second of it so far.
		if v, ok := def.calls(&c, currentSlotDivisor(s.sec, t, step)); ok {
			p.V = &v
		}
		res.Points = append(res.Points, p)
	}
	return res, nil
}

// currentSlotDivisor is the time a rate in the slot starting at t is per:
// the whole step for a finished slot; for the current one the seconds that
// have passed, but at least a quarter of the step.
func currentSlotDivisor(now, t, step int64) int64 {
	return min(step, max(now-t+1, step/4, 1))
}

// mergeKeyViews sums several keys into one ring view (for a tool name shared
// by several servers). A single key is returned as it is.
func mergeKeyViews(views []*keyView, pick func(*keyView) ringView[callStats], step int64) ringView[callStats] {
	if len(views) == 0 {
		return ringView[callStats]{step: step}
	}
	if len(views) == 1 {
		return pick(views[0])
	}
	first := pick(views[0])
	out := ringView[callStats]{step: first.step, slots: make([]*tsSlot[callStats], len(first.slots))}
	for _, v := range views {
		for i, slot := range pick(v).slots {
			if slot == nil {
				continue
			}
			if out.slots[i] == nil || out.slots[i].start < slot.start {
				out.slots[i] = &tsSlot[callStats]{start: slot.start}
			}
			if out.slots[i].start == slot.start {
				out.slots[i].v.merge(&slot.v)
			}
		}
	}
	return out
}

// gaugePoints returns the peak per step, or for counters the increase per
// step.
func gaugePoints(v ringView[gaugeStats], g int, first, n, step int64) []SeriesPoint {
	points := make([]SeriesPoint, 0, n)
	if v.step <= 0 { // an empty snapshot
		for t := first; t < first+n*step; t += step {
			points = append(points, SeriesPoint{T: t})
		}
		return points
	}
	counter := isCounterGauge(g)
	var prev float64
	havePrev := false
	if counter { // the latest value before the first step
		for t := first - 1; t >= first-step && t >= first-int64(len(v.slots))*v.step; t -= v.step {
			if s := v.get(t - mod(t, v.step)); s != nil && s.set {
				prev, havePrev = s.last[g], true
				break
			}
		}
	}
	for t := first; t < first+n*step; t += step {
		p := SeriesPoint{T: t}
		var peak, inc float64
		found := false
		for b := t; b < t+step; b += v.step {
			s := v.get(b)
			if s == nil || !s.set {
				continue
			}
			if !found || s.max[g] > peak {
				peak = s.max[g]
			}
			found = true
			if counter {
				// A total that went down was reset (Shipyard restarted), so
				// the new total is the increase since then.
				cur := s.last[g]
				if havePrev {
					if d := cur - prev; d >= 0 {
						inc += d
					} else {
						inc += cur
					}
				}
				prev, havePrev = cur, true
			}
		}
		switch {
		case !found:
		case counter:
			p.V = &inc
		default:
			p.V = &peak
		}
		points = append(points, p)
	}
	return points
}

// ---- tool statistics ------------------------------------------------------

type ToolStatsQuery struct {
	Server string
	Tool   string
	Window string // 15m, 1h (default), 24h, 7d, 30d, 90d
	Sort   string // calls (default), errors, error_rate, p95, max
	Limit  int    // default 20, at most 200
}

type ToolStat struct {
	Server    string    `json:"server"`
	Method    string    `json:"method"`
	Tool      string    `json:"tool,omitempty"`
	Calls     uint64    `json:"calls"`
	Errors    uint64    `json:"errors"`
	ErrorRate float64   `json:"error_rate"`
	P50Ms     float64   `json:"p50_ms"`
	P95Ms     float64   `json:"p95_ms"`
	P99Ms     float64   `json:"p99_ms"`
	MaxMs     float64   `json:"max_ms"`
	AvgMs     float64   `json:"avg_ms"`
	LastSeen  time.Time `json:"last_seen"`
}

func (s *Snapshot) ToolStats(q ToolStatsQuery) ([]ToolStat, error) {
	if q.Window == "" {
		q.Window = "1h"
	}
	window, spec, err := parseWindow(q.Window)
	if err != nil {
		return nil, err
	}
	sortKey := q.Sort
	if sortKey == "" {
		sortKey = "calls"
	}
	metric, ok := map[string]func(*ToolStat) float64{
		"calls":      func(t *ToolStat) float64 { return float64(t.Calls) },
		"errors":     func(t *ToolStat) float64 { return float64(t.Errors) },
		"error_rate": func(t *ToolStat) float64 { return t.ErrorRate },
		"p95":        func(t *ToolStat) float64 { return t.P95Ms },
		"max":        func(t *ToolStat) float64 { return t.MaxMs },
	}[sortKey]
	if !ok {
		return nil, fmt.Errorf("unknown sort %q (use calls, errors, error_rate, p95 or max)", q.Sort)
	}
	limit := q.Limit
	if limit <= 0 {
		limit = 20
	}
	limit = min(limit, 200)

	out := []ToolStat{}
	for _, v := range s.tools {
		if (q.Server != "" && v.key.server != q.Server) || (q.Tool != "" && v.key.tool != q.Tool) {
			continue
		}
		var c callStats
		switch {
		case isDaily(spec): // whole days, today included, like the series
			today := s.sec - mod(s.sec, daySeconds)
			c = sumCalls(v.day, today-(spec.span/daySeconds-1)*daySeconds, s.sec)
		case window == "24h":
			c = sumCalls(v.hour, s.sec-spec.span+1, s.sec)
		default:
			c = sumCalls(v.minute, s.sec-spec.span+1, s.sec)
		}
		if c.count == 0 {
			continue
		}
		out = append(out, ToolStat{
			Server: v.key.server, Method: v.key.method, Tool: v.key.tool,
			Calls: c.count, Errors: c.errors, ErrorRate: c.errorRate(),
			P50Ms: c.quantileMs(0.50), P95Ms: c.quantileMs(0.95), P99Ms: c.quantileMs(0.99),
			MaxMs: float64(c.maxNs) / 1e6, AvgMs: c.avgMs(),
			LastSeen: time.Unix(v.lastSeen, 0).UTC(),
		})
	}
	sort.Slice(out, func(i, j int) bool {
		a, b := metric(&out[i]), metric(&out[j])
		if a != b {
			return a > b
		}
		if out[i].Server != out[j].Server {
			return out[i].Server < out[j].Server
		}
		if out[i].Tool != out[j].Tool {
			return out[i].Tool < out[j].Tool
		}
		return out[i].Method < out[j].Method
	})
	if len(out) > limit {
		out = out[:limit]
	}
	return out, nil
}

// ---- events and alerts ----------------------------------------------------

type EventQuery struct {
	Kind   string // call, lifecycle, alert
	Server string
	Tool   string
	Status string // ok, error, timeout, canceled; for alerts firing/resolved
	Since  time.Time
	Until  time.Time
	Limit  int    // default 50, at most 500
	Cursor uint64 // return events older than this sequence number
}

type EventPage struct {
	Events     []Event `json:"events"`
	NextCursor uint64  `json:"next_cursor,omitempty"`
}

// Events returns matching events, newest first.
func (s *Snapshot) Events(q EventQuery) EventPage {
	limit := q.Limit
	if limit <= 0 {
		limit = 50
	}
	limit = min(limit, 500)
	page := EventPage{Events: []Event{}}
	for i := len(s.events) - 1; i >= 0; i-- {
		e := s.events[i]
		if q.Cursor != 0 && e.Seq >= q.Cursor {
			continue
		}
		if (q.Kind != "" && e.Kind != q.Kind) || (q.Server != "" && e.Server != q.Server) ||
			(q.Tool != "" && e.Tool != q.Tool) || (q.Status != "" && e.Status != q.Status) ||
			(!q.Since.IsZero() && e.Time.Before(q.Since)) || (!q.Until.IsZero() && e.Time.After(q.Until)) {
			continue
		}
		if len(page.Events) == limit {
			page.NextCursor = page.Events[limit-1].Seq
			break
		}
		page.Events = append(page.Events, e)
	}
	return page
}

type AlertQuery struct {
	State string // pending or firing: filters the active alerts
	Since time.Time
	Limit int // transitions, default 50, at most 200
}

type AlertsResult struct {
	Active []Alert           `json:"active"`
	Recent []AlertTransition `json:"recent"`
	Rules  []AlertRule       `json:"rules"`
}

// Alerts returns the active alerts and recent transitions, newest first.
func (s *Snapshot) Alerts(q AlertQuery) AlertsResult {
	limit := q.Limit
	if limit <= 0 {
		limit = 50
	}
	limit = min(limit, 200)
	res := AlertsResult{Active: []Alert{}, Recent: []AlertTransition{}, Rules: s.Rules}
	for _, a := range s.ActiveAlerts {
		if q.State == "" || a.State == q.State {
			res.Active = append(res.Active, a)
		}
	}
	for i := len(s.alertHistory) - 1; i >= 0 && len(res.Recent) < limit; i-- {
		if t := s.alertHistory[i]; q.Since.IsZero() || !t.Time.Before(q.Since) {
			res.Recent = append(res.Recent, t)
		}
	}
	return res
}
