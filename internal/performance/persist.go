package performance

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"slices"
	"sort"
)

// Saving and restoring trends (ADR-006 decision 8). Once a minute the monitor
// goroutine hands the minute that just ended to OnPersist: the process-wide
// call, HTTP and gauge slots, each server's and tool's minute slot, and the
// running hour slot of each server and tool that had calls. Alert transitions
// go out when they happen. The web server queues these for its 5-second
// background rollup writer. Restore loads them back at startup; the 1-second
// ring is not saved, so the 15-minute window covers only the current run.
//
// Persisting starts only after Restore: a slot written before the saved rows
// are loaded could replace a saved row for the same minute.

// PersistRow is one saved slot. Scope is "process", "server" or "tool".
type PersistRow struct {
	Step   int64
	Start  int64
	Scope  string
	Server string
	Method string
	Tool   string
	Data   json.RawMessage
}

// PersistBatch is what OnPersist receives and Restore takes.
type PersistBatch struct {
	Rows   []PersistRow
	Alerts []AlertTransition
}

const (
	scopeProcess = "process"
	scopeServer  = "server"
	scopeTool    = "tool"
)

// OnPersist sets a function called with each batch to save, outside the
// monitor's lock. It must not block.
func (m *Monitor) OnPersist(fn func(PersistBatch)) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.onPersist = fn
}

// ---- collecting (monitor goroutine, under the lock) ------------------------

type rawRow struct {
	step, start int64
	scope       string
	key         toolKey
	calls       *callStats
	http        *callStats
	gauges      *gaugeStats
}

type rawBatch struct {
	rows   []rawRow
	alerts []AlertTransition
}

func copyOf[S any](p *S) *S {
	if p == nil {
		return nil
	}
	c := *p
	return &c
}

// collectPersistLocked returns the minutes that ended since the last call and
// the alert transitions not yet handed out, or nil when there is nothing.
func (m *Monitor) collectPersistLocked(sec int64) *rawBatch {
	st := &m.st
	if !st.persistReady || m.onPersist == nil {
		return nil
	}
	var b rawBatch
	cur := sec - mod(sec, 60)
	from := st.persistedMinute + 60
	if oldest := cur - int64(len(st.calls1m.slots))*60; from < oldest {
		from = oldest
	}
	type hourKey struct {
		scope string
		key   toolKey
		hour  int64
	}
	// Hour and day rows cover periods that may still be going; they are
	// saved again (replacing the stored row) every minute something changed.
	hours := map[hourKey]*keyState{}
	days := map[hourKey]*keyState{}
	processDays := map[int64]bool{}
	keyRows := func(scope string, keys func(yield func(*keyState) bool), p int64) {
		for ks := range keys {
			if s := ks.minute.peek(p); s != nil {
				b.rows = append(b.rows, rawRow{step: 60, start: p, scope: scope, key: ks.key, calls: copyOf(s)})
				hours[hourKey{scope, ks.key, p - mod(p, 3600)}] = ks
				days[hourKey{scope, ks.key, p - mod(p, daySeconds)}] = ks
			}
		}
	}
	for p := from; p < cur; p += 60 {
		calls, http, gauges := st.calls1m.peek(p), st.http1m.peek(p), st.gauges1m.peek(p)
		if calls != nil || http != nil || gauges != nil {
			b.rows = append(b.rows, rawRow{step: 60, start: p, scope: scopeProcess,
				calls: copyOf(calls), http: copyOf(http), gauges: copyOf(gauges)})
			processDays[p-mod(p, daySeconds)] = true
		}
		keyRows(scopeServer, mapValues(st.servers), p)
		keyRows(scopeTool, mapValues(st.tools), p)
	}
	for hk, ks := range hours {
		if s := ks.hour.peek(hk.hour); s != nil {
			b.rows = append(b.rows, rawRow{step: 3600, start: hk.hour, scope: hk.scope, key: hk.key, calls: copyOf(s)})
		}
	}
	for dk, ks := range days {
		if s := ks.day.peek(dk.hour); s != nil {
			b.rows = append(b.rows, rawRow{step: daySeconds, start: dk.hour, scope: dk.scope, key: dk.key, calls: copyOf(s)})
		}
	}
	for d := range processDays {
		calls, http, gauges := st.calls1d.peek(d), st.http1d.peek(d), st.gauges1d.peek(d)
		b.rows = append(b.rows, rawRow{step: daySeconds, start: d, scope: scopeProcess,
			calls: copyOf(calls), http: copyOf(http), gauges: copyOf(gauges)})
	}
	if from < cur {
		st.persistedMinute = cur - 60
	}
	b.alerts, st.pendingAlerts = st.pendingAlerts, nil
	if len(b.rows) == 0 && len(b.alerts) == 0 {
		return nil
	}
	return &b
}

func mapValues[K comparable](m map[K]*keyState) func(yield func(*keyState) bool) {
	return func(yield func(*keyState) bool) {
		for _, v := range m {
			if !yield(v) {
				return
			}
		}
	}
}

// ---- encoding (outside the lock) ------------------------------------------

type callStatsJSON struct {
	N uint64      `json:"n"`
	E uint64      `json:"e,omitempty"`
	S int64       `json:"s"`
	X int64       `json:"x"`
	H [][2]uint64 `json:"h"` // [bucket, count] for non-empty buckets
}

type processJSON struct {
	Calls  *callStatsJSON        `json:"calls,omitempty"`
	HTTP   *callStatsJSON        `json:"http,omitempty"`
	Gauges map[string][2]float64 `json:"gauges,omitempty"` // name: [last, max]
}

var gaugeNames = [numGauges]string{
	gHeapBytes:           "heap_bytes",
	gMemTotalBytes:       "mem_total_bytes",
	gGoroutines:          "goroutines",
	gGCPauseP99Ms:        "gc_pause_p99_ms",
	gCaptureQueue:        "capture_queue_depth",
	gCaptureDropsTotal:   "capture_drops_total",
	gTelemetryDropsTotal: "telemetry_drops_total",
	gRestartsTotal:       "child_restarts_total",
	gWSClients:           "ws_clients",
	gHTTPInflight:        "http_inflight",
}

func encodeCalls(c *callStats) *callStatsJSON {
	if c == nil {
		return nil
	}
	out := &callStatsJSON{N: c.count, E: c.errors, S: c.sumNs, X: c.maxNs, H: [][2]uint64{}}
	for i, n := range c.hist {
		if n > 0 {
			out.H = append(out.H, [2]uint64{uint64(i), uint64(n)})
		}
	}
	return out
}

func decodeCalls(j *callStatsJSON) *callStats {
	if j == nil {
		return nil
	}
	c := &callStats{count: j.N, errors: j.E, sumNs: j.S, maxNs: j.X}
	for _, b := range j.H {
		// Persisted rows are data, not trusted code: clamp instead of
		// letting an out-of-range bucket or count wrap (gosec G115).
		bucket, count := b[0], b[1]
		i := histBuckets - 1
		if bucket < histBuckets {
			i = int(bucket)
		}
		if count > math.MaxUint32 || uint64(c.hist[i]) > math.MaxUint32-count {
			c.hist[i] = math.MaxUint32
		} else {
			c.hist[i] += uint32(count)
		}
	}
	return c
}

func (b *rawBatch) encode() PersistBatch {
	out := PersistBatch{Alerts: b.alerts, Rows: make([]PersistRow, 0, len(b.rows))}
	for _, r := range b.rows {
		var v any
		if r.scope == scopeProcess {
			p := processJSON{Calls: encodeCalls(r.calls), HTTP: encodeCalls(r.http)}
			if g := r.gauges; g != nil && g.set {
				p.Gauges = make(map[string][2]float64, numGauges)
				for i, name := range gaugeNames {
					p.Gauges[name] = [2]float64{g.last[i], g.max[i]}
				}
			}
			v = p
		} else {
			v = encodeCalls(r.calls)
		}
		data, err := json.Marshal(v)
		if err != nil { // plain numbers and strings: cannot happen
			continue
		}
		out.Rows = append(out.Rows, PersistRow{Step: r.step, Start: r.start, Scope: r.scope,
			Server: r.key.server, Method: r.key.method, Tool: r.key.tool, Data: data})
	}
	return out
}

func decodeRow(r PersistRow) (rawRow, error) {
	raw := rawRow{step: r.Step, start: r.Start, scope: r.Scope, key: toolKey{r.Server, r.Method, r.Tool}}
	switch r.Scope {
	case scopeProcess:
		if r.Step != 60 && r.Step != daySeconds {
			return raw, fmt.Errorf("process row with step %d", r.Step)
		}
		var p processJSON
		if err := json.Unmarshal(r.Data, &p); err != nil {
			return raw, err
		}
		raw.calls, raw.http = decodeCalls(p.Calls), decodeCalls(p.HTTP)
		if len(p.Gauges) > 0 {
			g := &gaugeStats{set: true}
			for i, name := range gaugeNames {
				if v, ok := p.Gauges[name]; ok {
					g.last[i], g.max[i] = v[0], v[1]
				}
			}
			raw.gauges = g
		}
	case scopeServer, scopeTool:
		if r.Step != 60 && r.Step != 3600 && r.Step != daySeconds {
			return raw, fmt.Errorf("%s row with step %d", r.Scope, r.Step)
		}
		var c callStatsJSON
		if err := json.Unmarshal(r.Data, &c); err != nil {
			return raw, err
		}
		raw.calls = decodeCalls(&c)
	default:
		return raw, fmt.Errorf("unknown scope %q", r.Scope)
	}
	return raw, nil
}

// ---- restoring --------------------------------------------------------------

// Restore merges saved slots and alert transitions into the monitor and then
// lets it persist. Rows outside the in-memory windows are skipped. Data
// recorded since startup is kept: a slot of the same period is merged. Active
// alerts are not restored; they are evaluated from live data. Restore returns
// an error for rows it could not decode, after applying the others.
func (m *Monitor) Restore(b PersistBatch) error {
	if m == nil {
		return nil
	}
	rows := make([]rawRow, 0, len(b.Rows))
	var errs []error
	for _, r := range b.Rows {
		raw, err := decodeRow(r)
		if err != nil {
			errs = append(errs, fmt.Errorf("%s row %d/%d: %w", r.Scope, r.Step, r.Start, err))
			continue
		}
		rows = append(rows, raw)
	}
	// Newest first: when there are more tools than MaxTrackedTools, the ones
	// seen most recently get their own keys and older ones fold into
	// OtherKey (daily rows reach back DayRetention days).
	sort.SliceStable(rows, func(i, j int) bool { return rows[i].start > rows[j].start })
	alerts := slices.Clone(b.Alerts)
	sort.SliceStable(alerts, func(i, j int) bool { return alerts[i].Time.Before(alerts[j].Time) })

	m.mu.Lock()
	defer m.mu.Unlock()
	st := &m.st
	now := m.now()
	sec := m.clockLocked(now)
	minute, hour, day := sec-mod(sec, 60), sec-mod(sec, 3600), sec-mod(sec, daySeconds)
	oldestDay := day - (DayRetention-1)*daySeconds
	for _, r := range rows {
		if r.start > sec {
			continue
		}
		if r.step == daySeconds && r.start < oldestDay {
			continue
		}
		if r.scope == scopeProcess && r.step == daySeconds {
			if r.calls != nil {
				restoreSlot(&st.calls1d, r.start, *r.calls, mergeCalls)
			}
			if r.http != nil {
				restoreSlot(&st.http1d, r.start, *r.http, mergeCalls)
			}
			if r.gauges != nil {
				restoreSlot(&st.gauges1d, r.start, *r.gauges, mergeGauges)
			}
			continue
		}
		if r.scope == scopeProcess {
			if r.start <= minute-int64(len(st.calls1m.slots))*60 {
				continue
			}
			if r.calls != nil {
				restoreSlot(&st.calls1m, r.start, *r.calls, mergeCalls)
			}
			if r.http != nil {
				restoreSlot(&st.http1m, r.start, *r.http, mergeCalls)
			}
			if r.gauges != nil {
				restoreSlot(&st.gauges1m, r.start, *r.gauges, mergeGauges)
			}
			continue
		}
		var ks *keyState
		if r.step == 60 && r.start <= minute-60*60 || r.step == 3600 && r.start <= hour-24*3600 {
			continue
		}
		if r.scope == scopeServer {
			ks = m.serverKeyLocked(r.key.server)
		} else {
			ks = m.toolKeyLocked(r.key)
		}
		switch r.step {
		case 60:
			restoreSlot(&ks.minute, r.start, *r.calls, mergeCalls)
		case 3600:
			restoreSlot(&ks.hour, r.start, *r.calls, mergeCalls)
		case daySeconds:
			restoreSlot(&ks.day, r.start, *r.calls, mergeCalls)
		default:
			continue
		}
		ks.lastSeen = max(ks.lastSeen, min(r.start+r.step-1, sec))
		ks.dirty = true
	}

	if len(alerts) > 0 {
		if limit := m.cfg.AlertHistory; len(alerts) > limit {
			alerts = alerts[len(alerts)-limit:]
		}
		history := make([]AlertTransition, 0, len(alerts)+len(st.alertHistory))
		history = append(history, alerts...)
		st.alertHistory = append(history, st.alertHistory...)
	}
	st.persistReady = true
	m.snap.Store(m.buildSnapshotLocked(now))
	return errors.Join(errs...)
}

// restoreSlot puts a saved slot into a ring unless a newer period holds its
// place. A slot of the same period is merged into a new slot, so snapshots
// that share the old one do not change.
func restoreSlot[S any](r *tsRing[S], start int64, v S, merge func(dst *S, src *S)) {
	if r.step <= 0 || mod(start, r.step) != 0 {
		return
	}
	i := int(mod(start/r.step, int64(len(r.slots))))
	cur := r.slots[i]
	switch {
	case cur == nil || cur.start < start:
		r.slots[i] = &tsSlot[S]{start: start, v: v}
	case cur.start == start:
		merged := &tsSlot[S]{start: start, v: cur.v}
		merge(&merged.v, &v)
		r.slots[i] = merged
	}
}

func mergeCalls(dst, src *callStats) { dst.merge(src) }

// mergeGauges keeps the current run's latest values and the higher peaks.
func mergeGauges(dst, src *gaugeStats) {
	if !dst.set {
		*dst = *src
		return
	}
	for i := range dst.max {
		dst.max[i] = max(dst.max[i], src.max[i])
	}
}

// publishPersist encodes and hands out a batch; the monitor goroutine calls it
// outside the lock.
func publishPersist(fn func(PersistBatch), b *rawBatch) {
	if fn == nil || b == nil {
		return
	}
	fn(b.encode())
}
