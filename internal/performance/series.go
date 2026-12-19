package performance

import "math"

// ---- latency histogram ----------------------------------------------------

// histBuckets log-spaced buckets: bucket i holds durations up to
// histFirstNs * histGrowth^i. The last bucket also takes everything longer.
// Percentiles are therefore approximate (within one bucket, about ±25 %), and
// adding a value is O(1) without allocation.
const (
	histBuckets = 44
	histFirstNs = 10_000 // 10 µs
	histGrowth  = 1.5
)

var histUpperNs = func() (b [histBuckets]int64) {
	v := float64(histFirstNs)
	for i := range b {
		b[i] = int64(v)
		v *= histGrowth
	}
	return b
}()

type histogram [histBuckets]uint32

func histBucket(ns int64) int {
	lo, hi := 0, histBuckets-1
	for lo < hi { // first bucket whose upper bound is >= ns
		mid := (lo + hi) / 2
		if histUpperNs[mid] >= ns {
			hi = mid
		} else {
			lo = mid + 1
		}
	}
	return lo
}

// quantileNs returns the upper bound of the bucket holding quantile q, or 0
// when the histogram is empty.
func (h *histogram) quantileNs(q float64, count uint64) int64 {
	if count == 0 {
		return 0
	}
	rank := uint64(math.Ceil(q * float64(count)))
	if rank == 0 {
		rank = 1
	}
	var seen uint64
	for i, n := range h {
		seen += uint64(n)
		if seen >= rank {
			return histUpperNs[i]
		}
	}
	return histUpperNs[histBuckets-1]
}

// ---- call statistics ------------------------------------------------------

// callStats aggregates the calls of one time slot. It holds no pointers, so a
// value copy is a deep copy.
type callStats struct {
	count  uint64
	errors uint64
	sumNs  int64
	maxNs  int64
	hist   histogram
}

func (c *callStats) add(ns int64, failed bool) {
	if ns < 0 {
		ns = 0
	}
	c.count++
	if failed {
		c.errors++
	}
	c.sumNs += ns
	if ns > c.maxNs {
		c.maxNs = ns
	}
	c.hist[histBucket(ns)]++
}

func (c *callStats) merge(o *callStats) {
	c.count += o.count
	c.errors += o.errors
	c.sumNs += o.sumNs
	if o.maxNs > c.maxNs {
		c.maxNs = o.maxNs
	}
	for i, n := range o.hist {
		c.hist[i] += n
	}
}

// quantileMs is the bucket's upper bound, capped at the largest value seen.
func (c *callStats) quantileMs(q float64) float64 {
	return float64(min(c.hist.quantileNs(q, c.count), c.maxNs)) / 1e6
}

func (c *callStats) errorRate() float64 {
	if c.count == 0 {
		return 0
	}
	return float64(c.errors) / float64(c.count)
}

func (c *callStats) avgMs() float64 {
	if c.count == 0 {
		return 0
	}
	return float64(c.sumNs) / float64(c.count) / 1e6
}

// ---- gauges ---------------------------------------------------------------

// Gauge indexes. Counter gauges hold running totals; their series show the
// increase per step.
const (
	gHeapBytes = iota
	gMemTotalBytes
	gGoroutines
	gGCPauseP99Ms
	gCaptureQueue
	gCaptureDropsTotal
	gTelemetryDropsTotal
	gRestartsTotal
	gWSClients
	gHTTPInflight
	numGauges
)

func isCounterGauge(g int) bool {
	return g == gCaptureDropsTotal || g == gTelemetryDropsTotal || g == gRestartsTotal
}

// gaugeStats holds every gauge for one slot: the latest sample and the peak.
type gaugeStats struct {
	set  bool
	last [numGauges]float64
	max  [numGauges]float64
}

func (g *gaugeStats) observe(values *[numGauges]float64) {
	for i, v := range values {
		if !g.set || v > g.max[i] {
			g.max[i] = v
		}
		g.last[i] = v
	}
	g.set = true
}

// ---- time-series ring -----------------------------------------------------

// tsRing keeps one slot per step for the last len(slots) steps. A slot is
// written only while its period is current; a new period gets a newly
// allocated slot. So once a period has passed its slot never changes, and a
// view can share it with readers without copying.
type tsRing[S any] struct {
	step  int64 // seconds
	slots []*tsSlot[S]
}

type tsSlot[S any] struct {
	start int64 // unix seconds, a multiple of step
	v     S
}

func newTSRing[S any](stepSeconds int64, n int) tsRing[S] {
	return tsRing[S]{step: stepSeconds, slots: make([]*tsSlot[S], n)}
}

// at returns the slot for the period containing sec, creating it if needed.
// sec must not go backwards: the monitor's clock is monotonic.
func (r *tsRing[S]) at(sec int64) *S {
	start := sec - mod(sec, r.step)
	i := int(mod(start/r.step, int64(len(r.slots))))
	s := r.slots[i]
	if s == nil || s.start != start {
		s = &tsSlot[S]{start: start}
		r.slots[i] = s
	}
	return &s.v
}

// peek returns the slot that starts at start, or nil.
func (r *tsRing[S]) peek(start int64) *S {
	if len(r.slots) == 0 {
		return nil
	}
	s := r.slots[int(mod(start/r.step, int64(len(r.slots))))]
	if s == nil || s.start != start {
		return nil
	}
	return &s.v
}

// view returns an immutable view as of sec: a copy of the slot pointers with
// the current (still mutable) slot cloned.
func (r *tsRing[S]) view(sec int64) ringView[S] {
	v := ringView[S]{step: r.step, slots: make([]*tsSlot[S], len(r.slots))}
	copy(v.slots, r.slots)
	start := sec - mod(sec, r.step)
	i := int(mod(start/r.step, int64(len(r.slots))))
	if cur := v.slots[i]; cur != nil && cur.start == start {
		clone := *cur
		v.slots[i] = &clone
	}
	return v
}

type ringView[S any] struct {
	step  int64
	slots []*tsSlot[S]
}

// get returns the slot that starts at start, or nil when it has no data.
func (v ringView[S]) get(start int64) *S {
	if len(v.slots) == 0 {
		return nil
	}
	s := v.slots[int(mod(start/v.step, int64(len(v.slots))))]
	if s == nil || s.start != start {
		return nil
	}
	return &s.v
}

// sumCalls merges the call slots whose period starts in [from, to].
func sumCalls(v ringView[callStats], from, to int64) callStats {
	var out callStats
	if v.step <= 0 { // an empty snapshot
		return out
	}
	for start := from - mod(from, v.step); start <= to; start += v.step {
		if s := v.get(start); s != nil {
			out.merge(s)
		}
	}
	return out
}

func mod(a, b int64) int64 {
	m := a % b
	if m < 0 {
		m += b
	}
	return m
}
