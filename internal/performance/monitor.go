package performance

import (
	"context"
	"math"
	"runtime/metrics"
	"sync"
	"sync/atomic"
	"time"
)

// Monitor collects call metrics, runtime gauges, events and alerts for the
// performance dashboard and the MCP query tools (ADR-006).
//
// It must never slow the traffic it observes. Recording (RecordCall,
// RecordLifecycle, HTTPStart/HTTPEnd) is a non-blocking channel send or an
// atomic add: O(1), no I/O, no lock shared with the store, no allocation. When
// the buffer is full the event is dropped and counted. One goroutine drains
// the buffer, samples runtime/metrics once a second, evaluates the alert rules
// and publishes an immutable Snapshot. Readers only load that snapshot.
type Monitor struct {
	now      func() time.Time
	cfg      MonitorConfig
	events   chan monitorEvent
	dropped  atomic.Uint64
	inflight atomic.Int64
	snap     atomic.Pointer[Snapshot]
	started  atomic.Bool
	start    time.Time

	// mu is held by the monitor goroutine (or Tick) while it changes state.
	// Recorders and snapshot readers never take it.
	mu        sync.Mutex
	providers Providers
	onPublish func(*Snapshot)
	onPersist func(PersistBatch)
	st        state
}

// CallKind tells tool and child calls apart from dashboard HTTP requests.
type CallKind uint8

const (
	CallRPC  CallKind = iota // a JSON-RPC call to a child server
	CallHTTP                 // an HTTP request to Shipyard's own API
)

// CallEvent describes one finished call. Strings are only referenced, never
// copied, so recording does not allocate.
type CallEvent struct {
	Kind      CallKind
	Server    string
	Method    string
	Tool      string // tools/call only
	RequestID string
	Duration  time.Duration
	Failed    bool
	Reason    string // why it failed: error, timeout, canceled
}

// LifecycleEvent records a child server status change.
type LifecycleEvent struct {
	Server  string
	Status  string
	Message string
}

// Providers supply gauges owned by other packages. They are called by the
// monitor goroutine once a second, never on the request path.
type Providers struct {
	CaptureQueue  func() (queued int64, dropped uint64)
	ChildRestarts func() int64
	WSClients     func() int
}

// MonitorConfig sizes the monitor. Zero values take the defaults.
type MonitorConfig struct {
	Now               func() time.Time
	EventBuffer       int // pending events before drops (default 8192)
	MaxTrackedTools   int // distinct server/method/tool keys (default 512)
	MaxTrackedServers int // distinct servers (default 128)
	EventHistory      int // events kept for queries (default 5000)
	AlertHistory      int // alert transitions kept (default 200)
}

// OtherKey replaces server and tool names beyond the tracked-key limits.
const OtherKey = "(other)"

// DefaultAlertHistory is how many alert transitions a monitor keeps by default.
const DefaultAlertHistory = 200

type evKind uint8

const (
	evCall evKind = iota
	evLifecycle
)

type monitorEvent struct {
	kind evKind
	call CallEvent
	life LifecycleEvent
}

type toolKey struct{ server, method, tool string }

// DayRetention is how many days of daily history the monitor keeps (and
// saves) per process, server and tool.
const DayRetention = 90

const daySeconds = 86400

type keyState struct {
	key      toolKey
	minute   tsRing[callStats] // 1 min x 60
	hour     tsRing[callStats] // 1 h x 24
	day      tsRing[callStats] // 1 day x DayRetention (UTC days)
	lastSeen int64
	dirty    bool
	view     *keyView
}

func newKeyState(k toolKey) *keyState {
	return &keyState{
		key:    k,
		minute: newTSRing[callStats](60, 60),
		hour:   newTSRing[callStats](3600, 24),
		day:    newTSRing[callStats](daySeconds, DayRetention),
		dirty:  true,
	}
}

func (k *keyState) add(sec, ns int64, failed bool) {
	k.minute.at(sec).add(ns, failed)
	k.hour.at(sec).add(ns, failed)
	k.day.at(sec).add(ns, failed)
	k.lastSeen = sec
	k.dirty = true
}

type state struct {
	sec int64 // latest second seen; the clock never goes backwards

	calls1s, calls1m   tsRing[callStats]
	http1s, http1m     tsRing[callStats]
	gauges1s, gauges1m tsRing[gaugeStats]
	calls1d, http1d    tsRing[callStats]  // 1 day x DayRetention
	gauges1d           tsRing[gaugeStats] // daily peak and latest value
	gaugeNow           [numGauges]float64

	tools   map[toolKey]*keyState
	servers map[string]*keyState

	events []Event // append-only; snapshots share a prefix
	seq    uint64

	rules        []AlertRule
	alerts       map[string]*Alert
	alertHistory []AlertTransition // append-only like events

	rtSamples   []metrics.Sample
	pausePrev   []uint64
	pauseBounds []float64

	// Saving (persist.go): nothing is handed out before Restore.
	persistReady    bool
	persistedMinute int64             // start of the last minute handed out
	pendingAlerts   []AlertTransition // transitions not yet handed out
}

const (
	rtHeap = iota
	rtTotal
	rtGoroutines
	rtPauses
)

func NewMonitor(cfg MonitorConfig) *Monitor {
	if cfg.Now == nil {
		cfg.Now = time.Now
	}
	if cfg.EventBuffer <= 0 {
		cfg.EventBuffer = 8192
	}
	if cfg.MaxTrackedTools <= 0 {
		cfg.MaxTrackedTools = 512
	}
	if cfg.MaxTrackedServers <= 0 {
		cfg.MaxTrackedServers = 128
	}
	if cfg.EventHistory <= 0 {
		cfg.EventHistory = 5000
	}
	if cfg.AlertHistory <= 0 {
		cfg.AlertHistory = DefaultAlertHistory
	}
	m := &Monitor{
		now:    cfg.Now,
		cfg:    cfg,
		events: make(chan monitorEvent, cfg.EventBuffer),
		start:  cfg.Now(),
	}
	m.st = state{
		calls1s:  newTSRing[callStats](1, 900),
		calls1m:  newTSRing[callStats](60, 1440),
		calls1d:  newTSRing[callStats](daySeconds, DayRetention),
		http1d:   newTSRing[callStats](daySeconds, DayRetention),
		gauges1d: newTSRing[gaugeStats](daySeconds, DayRetention),
		http1s:   newTSRing[callStats](1, 900),
		http1m:   newTSRing[callStats](60, 1440),
		gauges1s: newTSRing[gaugeStats](1, 900),
		gauges1m: newTSRing[gaugeStats](60, 1440),
		tools:    make(map[toolKey]*keyState),
		servers:  make(map[string]*keyState),
		rules:    DefaultAlertRules(),
		alerts:   make(map[string]*Alert),
		sec:      m.start.Unix(),
	}
	m.st.persistedMinute = m.st.sec - mod(m.st.sec, 60) - 60
	m.st.rtSamples = runtimeSamples()
	m.mu.Lock()
	m.snap.Store(m.buildSnapshotLocked(m.start))
	m.mu.Unlock()
	return m
}

func runtimeSamples() []metrics.Sample {
	names := [...]string{
		rtHeap:       "/memory/classes/heap/objects:bytes",
		rtTotal:      "/memory/classes/total:bytes",
		rtGoroutines: "/sched/goroutines:goroutines",
		rtPauses:     "/sched/pauses/total/gc:seconds",
	}
	supported := make(map[string]bool)
	for _, d := range metrics.All() {
		supported[d.Name] = true
	}
	if !supported[names[rtPauses]] {
		names[rtPauses] = "/gc/pauses:seconds" // before Go 1.22
	}
	samples := make([]metrics.Sample, len(names))
	for i, n := range names {
		samples[i].Name = n
	}
	return samples
}

// ---- recording (request path) ---------------------------------------------

// RecordCall records a finished call without ever waiting.
func (m *Monitor) RecordCall(ev CallEvent) {
	if m == nil {
		return
	}
	select {
	case m.events <- monitorEvent{kind: evCall, call: ev}:
	default:
		m.dropped.Add(1)
	}
}

// RecordLifecycle records a child status change without ever waiting.
func (m *Monitor) RecordLifecycle(ev LifecycleEvent) {
	if m == nil {
		return
	}
	select {
	case m.events <- monitorEvent{kind: evLifecycle, life: ev}:
	default:
		m.dropped.Add(1)
	}
}

// HTTPStart and HTTPEnd bracket an HTTP request for the in-flight gauge.
func (m *Monitor) HTTPStart() {
	if m != nil {
		m.inflight.Add(1)
	}
}

func (m *Monitor) HTTPEnd() {
	if m != nil {
		m.inflight.Add(-1)
	}
}

// TelemetryDropped returns how many events were dropped because the buffer
// was full.
func (m *Monitor) TelemetryDropped() uint64 {
	if m == nil {
		return 0
	}
	return m.dropped.Load()
}

// ---- reading --------------------------------------------------------------

var emptySnapshot = &Snapshot{Summary: Summary{Health: "ok"}}

// Snapshot returns the latest published snapshot. It never blocks.
func (m *Monitor) Snapshot() *Snapshot {
	if m == nil {
		return emptySnapshot
	}
	return m.snap.Load()
}

// ---- configuration --------------------------------------------------------

// SetProviders sets the gauges owned by other packages.
func (m *Monitor) SetProviders(p Providers) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.providers = p
}

// OnPublish sets a function called with every new snapshot, outside the
// monitor's lock. It must not block: the WebSocket push uses it.
func (m *Monitor) OnPublish(fn func(*Snapshot)) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.onPublish = fn
}

// ---- the monitor goroutine ------------------------------------------------

// Start runs the monitor goroutine until ctx ends. Calling it again does
// nothing.
func (m *Monitor) Start(ctx context.Context) {
	if m == nil || !m.started.CompareAndSwap(false, true) {
		return
	}
	go m.run(ctx)
}

func (m *Monitor) run(ctx context.Context) {
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case ev := <-m.events:
			now := m.now()
			m.mu.Lock()
			sec := m.clockLocked(now)
			m.applyLocked(ev, sec, now)
			m.drainLocked(sec, now, 1024)
			m.mu.Unlock()
		case <-ticker.C:
			m.Tick(m.now())
		}
	}
}

// Tick drains pending events, samples gauges, evaluates alerts and publishes
// a snapshot. The monitor goroutine calls it once a second; tests call it
// directly instead of Start.
func (m *Monitor) Tick(now time.Time) {
	m.mu.Lock()
	sec := m.clockLocked(now)
	m.drainLocked(sec, now, cap(m.events))
	m.sampleLocked(sec)
	m.evaluateAlertsLocked(sec, now)
	snap := m.buildSnapshotLocked(now)
	m.snap.Store(snap)
	publish := m.onPublish
	persist, toPersist := m.onPersist, m.collectPersistLocked(sec)
	m.mu.Unlock()
	if publish != nil {
		publish(snap)
	}
	publishPersist(persist, toPersist)
}

func (m *Monitor) clockLocked(now time.Time) int64 {
	if sec := now.Unix(); sec > m.st.sec {
		m.st.sec = sec
	}
	return m.st.sec
}

// drainLocked applies at most limit pending events, so a flood cannot keep
// the monitor from publishing.
func (m *Monitor) drainLocked(sec int64, now time.Time, limit int) {
	for i := 0; i < limit; i++ {
		select {
		case ev := <-m.events:
			m.applyLocked(ev, sec, now)
		default:
			return
		}
	}
}

func (m *Monitor) applyLocked(ev monitorEvent, sec int64, now time.Time) {
	st := &m.st
	if ev.kind == evLifecycle {
		m.appendEventLocked(Event{Time: now, Kind: "lifecycle", Server: ev.life.Server,
			Status: ev.life.Status, Message: ev.life.Message})
		return
	}
	c := ev.call
	ns := c.Duration.Nanoseconds()
	if c.Kind == CallHTTP {
		st.http1s.at(sec).add(ns, c.Failed)
		st.http1m.at(sec).add(ns, c.Failed)
		st.http1d.at(sec).add(ns, c.Failed)
		return
	}
	st.calls1s.at(sec).add(ns, c.Failed)
	st.calls1m.at(sec).add(ns, c.Failed)
	st.calls1d.at(sec).add(ns, c.Failed)
	m.serverKeyLocked(c.Server).add(sec, ns, c.Failed)
	m.toolKeyLocked(toolKey{c.Server, c.Method, c.Tool}).add(sec, ns, c.Failed)
	m.appendEventLocked(Event{Time: now, Kind: "call", Server: c.Server, Method: c.Method, Tool: c.Tool,
		Status: callStatus(c), Reason: c.Reason, RequestID: c.RequestID,
		DurationMs: float64(ns) / 1e6})
}

func callStatus(c CallEvent) string {
	if !c.Failed {
		return "ok"
	}
	if c.Reason == "timeout" || c.Reason == "canceled" {
		return c.Reason
	}
	return "error"
}

func (m *Monitor) serverKeyLocked(server string) *keyState {
	st := &m.st
	if ks := st.servers[server]; ks != nil {
		return ks
	}
	if len(st.servers) >= m.cfg.MaxTrackedServers {
		server = OtherKey
		if ks := st.servers[server]; ks != nil {
			return ks
		}
	}
	ks := newKeyState(toolKey{server: server})
	st.servers[server] = ks
	return ks
}

func (m *Monitor) toolKeyLocked(k toolKey) *keyState {
	st := &m.st
	if ks := st.tools[k]; ks != nil {
		return ks
	}
	if len(st.tools) >= m.cfg.MaxTrackedTools {
		k = toolKey{server: OtherKey, tool: OtherKey}
		if ks := st.tools[k]; ks != nil {
			return ks
		}
	}
	ks := newKeyState(k)
	st.tools[k] = ks
	return ks
}

// appendEventLocked appends to the event log. Snapshots hold a prefix of the
// slice, which appends never touch; compaction copies into a new array.
func (m *Monitor) appendEventLocked(ev Event) {
	st := &m.st
	st.seq++
	ev.Seq = st.seq
	if len(st.events) >= 2*m.cfg.EventHistory {
		kept := make([]Event, m.cfg.EventHistory, 2*m.cfg.EventHistory)
		copy(kept, st.events[len(st.events)-m.cfg.EventHistory:])
		st.events = kept
	}
	st.events = append(st.events, ev)
}

// sampleLocked reads runtime/metrics (which, unlike runtime.ReadMemStats,
// does not stop the world) and the providers, and stores one gauge sample.
func (m *Monitor) sampleLocked(sec int64) {
	st := &m.st
	metrics.Read(st.rtSamples)
	var v [numGauges]float64
	v[gHeapBytes] = sampleValue(st.rtSamples[rtHeap])
	v[gMemTotalBytes] = sampleValue(st.rtSamples[rtTotal])
	v[gGoroutines] = sampleValue(st.rtSamples[rtGoroutines])
	v[gGCPauseP99Ms] = m.pauseP99MsLocked()
	if p := m.providers.CaptureQueue; p != nil {
		queued, dropped := p()
		v[gCaptureQueue] = float64(queued)
		v[gCaptureDropsTotal] = float64(dropped)
	}
	if p := m.providers.ChildRestarts; p != nil {
		v[gRestartsTotal] = float64(p())
	}
	if p := m.providers.WSClients; p != nil {
		v[gWSClients] = float64(p())
	}
	v[gTelemetryDropsTotal] = float64(m.dropped.Load())
	v[gHTTPInflight] = float64(m.inflight.Load())
	st.gaugeNow = v
	st.gauges1s.at(sec).observe(&v)
	st.gauges1m.at(sec).observe(&v)
	st.gauges1d.at(sec).observe(&v)
}

func sampleValue(s metrics.Sample) float64 {
	switch s.Value.Kind() {
	case metrics.KindUint64:
		return float64(s.Value.Uint64())
	case metrics.KindFloat64:
		return s.Value.Float64()
	}
	return 0
}

// pauseP99MsLocked returns the 99th percentile of GC pauses since the last
// sample, in milliseconds, or 0 when there were none.
func (m *Monitor) pauseP99MsLocked() float64 {
	st := &m.st
	s := st.rtSamples[rtPauses]
	if s.Value.Kind() != metrics.KindFloat64Histogram {
		return 0
	}
	h := s.Value.Float64Histogram()
	if len(st.pausePrev) != len(h.Counts) {
		st.pausePrev = make([]uint64, len(h.Counts))
		st.pauseBounds = append([]float64(nil), h.Buckets...)
		copy(st.pausePrev, h.Counts)
		return 0
	}
	var total uint64
	for i, n := range h.Counts {
		total += n - st.pausePrev[i]
	}
	var p99 float64
	if total > 0 {
		rank := (total*99 + 99) / 100
		var seen uint64
		for i, n := range h.Counts {
			seen += n - st.pausePrev[i]
			if seen >= rank {
				upper := st.pauseBounds[i+1] // seconds
				if math.IsInf(upper, 1) {
					upper = st.pauseBounds[i]
				}
				p99 = upper * 1000
				break
			}
		}
	}
	copy(st.pausePrev, h.Counts)
	return p99
}
