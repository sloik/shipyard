package performance

import (
	"fmt"
	"sort"
	"time"
)

// Comparison thresholds. A tool is "slower" when its p95 rose by at least
// half and by at least 5 ms, "faster" when it fell by at least a third and
// 5 ms, and has "more_errors"/"fewer_errors" when its error rate moved by at
// least 5 percentage points. Both windows need MinCalls calls for a verdict.
const (
	compareSlowerRatio   = 0.5
	compareFasterRatio   = -1.0 / 3
	compareMinDeltaMs    = 5.0
	compareErrorRateStep = 0.05
	// MaxBaselineDays: the baseline ends before the day that the last 24
	// hours start in, so two of the kept days can never be part of it.
	MaxBaselineDays = DayRetention - 2
)

type CompareQuery struct {
	Server       string
	Tool         string
	BaselineDays int // default 7, at most MaxBaselineDays
	MinCalls     int // calls each window needs for a verdict; default 20
	Limit        int // default 50, at most 200
}

// CallSummary describes the calls of one window.
type CallSummary struct {
	Calls     uint64  `json:"calls"`
	Errors    uint64  `json:"errors"`
	ErrorRate float64 `json:"error_rate"`
	AvgMs     float64 `json:"avg_ms"`
	P50Ms     float64 `json:"p50_ms"`
	P95Ms     float64 `json:"p95_ms"`
	P99Ms     float64 `json:"p99_ms"`
	MaxMs     float64 `json:"max_ms"`
}

func summarize(c *callStats) CallSummary {
	return CallSummary{Calls: c.count, Errors: c.errors, ErrorRate: c.errorRate(), AvgMs: c.avgMs(),
		P50Ms: c.quantileMs(0.50), P95Ms: c.quantileMs(0.95), P99Ms: c.quantileMs(0.99),
		MaxMs: float64(c.maxNs) / 1e6}
}

// ToolComparison compares one tool's last 24 hours with its baseline.
// Verdict is one of more_errors, slower, faster, fewer_errors, steady or
// not_enough_data.
type ToolComparison struct {
	Server          string      `json:"server"`
	Method          string      `json:"method"`
	Tool            string      `json:"tool,omitempty"`
	Current         CallSummary `json:"current"`
	Baseline        CallSummary `json:"baseline"`
	P95Change       float64     `json:"p95_change"`        // relative: 0.5 is 50 % slower
	ErrorRateChange float64     `json:"error_rate_change"` // in rate units: 0.05 is 5 points
	Verdict         string      `json:"verdict"`
}

// ProcessComparison compares Shipyard itself. Peaks: the highest value in the
// last 24 hours against the average daily peak of the baseline days.
type ProcessComparison struct {
	Current                  CallSummary `json:"current"`
	Baseline                 CallSummary `json:"baseline"`
	HTTPCurrent              CallSummary `json:"http_current"`
	HTTPBaseline             CallSummary `json:"http_baseline"`
	PeakHeapBytes            float64     `json:"peak_heap_bytes"`
	BaselinePeakHeapBytes    float64     `json:"baseline_peak_heap_bytes"`
	PeakGoroutines           float64     `json:"peak_goroutines"`
	BaselinePeakGoroutines   float64     `json:"baseline_peak_goroutines"`
	BaselineDaysWithActivity int         `json:"baseline_days_with_activity"`
}

type CompareResult struct {
	CurrentFrom  time.Time         `json:"current_from"`
	CurrentTo    time.Time         `json:"current_to"`
	BaselineFrom time.Time         `json:"baseline_from"`
	BaselineTo   time.Time         `json:"baseline_to"`
	BaselineDays int               `json:"baseline_days"`
	MinCalls     int               `json:"min_calls"`
	Tools        []ToolComparison  `json:"tools"`
	Process      ProcessComparison `json:"process"`
}

var verdictOrder = map[string]int{"more_errors": 0, "slower": 1, "faster": 2, "fewer_errors": 3, "steady": 4, "not_enough_data": 5}

// Compare sets the last 24 hours against the BaselineDays whole UTC days
// before them. The day the last 24 hours start in is left out of the
// baseline, so no call is counted on both sides.
func (s *Snapshot) Compare(q CompareQuery) (CompareResult, error) {
	if q.BaselineDays == 0 {
		q.BaselineDays = 7
	}
	if q.BaselineDays < 1 || q.BaselineDays > MaxBaselineDays {
		return CompareResult{}, fmt.Errorf("baseline_days must be between 1 and %d", MaxBaselineDays)
	}
	if q.MinCalls <= 0 {
		q.MinCalls = 20
	}
	if q.Limit <= 0 {
		q.Limit = 50
	}
	q.Limit = min(q.Limit, 200)

	curFrom := s.sec - daySeconds + 1
	baseTo := curFrom - mod(curFrom, daySeconds) - 1 // end of the day before
	baseFrom := baseTo + 1 - int64(q.BaselineDays)*daySeconds
	res := CompareResult{
		CurrentFrom: time.Unix(curFrom, 0).UTC(), CurrentTo: time.Unix(s.sec, 0).UTC(),
		BaselineFrom: time.Unix(baseFrom, 0).UTC(), BaselineTo: time.Unix(baseTo, 0).UTC(),
		BaselineDays: q.BaselineDays, MinCalls: q.MinCalls, Tools: []ToolComparison{},
	}

	for _, v := range s.tools {
		if (q.Server != "" && v.key.server != q.Server) || (q.Tool != "" && v.key.tool != q.Tool) {
			continue
		}
		cur := sumCalls(v.hour, curFrom, s.sec)
		base := sumCalls(v.day, baseFrom, baseTo)
		if cur.count == 0 && base.count == 0 {
			continue
		}
		res.Tools = append(res.Tools, compareCalls(v.key, &cur, &base, uint64(q.MinCalls)))
	}
	sort.Slice(res.Tools, func(i, j int) bool {
		a, b := res.Tools[i], res.Tools[j]
		if verdictOrder[a.Verdict] != verdictOrder[b.Verdict] {
			return verdictOrder[a.Verdict] < verdictOrder[b.Verdict]
		}
		if a.P95Change != b.P95Change {
			return a.P95Change > b.P95Change
		}
		if a.Server != b.Server {
			return a.Server < b.Server
		}
		return a.Tool < b.Tool
	})
	if len(res.Tools) > q.Limit {
		res.Tools = res.Tools[:q.Limit]
	}

	p := &res.Process
	cur, base := sumCalls(s.calls1m, curFrom, s.sec), sumCalls(s.calls1d, baseFrom, baseTo)
	p.Current, p.Baseline = summarize(&cur), summarize(&base)
	hcur, hbase := sumCalls(s.http1m, curFrom, s.sec), sumCalls(s.http1d, baseFrom, baseTo)
	p.HTTPCurrent, p.HTTPBaseline = summarize(&hcur), summarize(&hbase)
	p.PeakHeapBytes = gaugePeak(s.gauges1m, gHeapBytes, curFrom, s.sec)
	p.PeakGoroutines = gaugePeak(s.gauges1m, gGoroutines, curFrom, s.sec)
	var heapSum, gorSum float64
	for d := baseFrom; d <= baseTo; d += daySeconds {
		if g := s.gauges1d.get(d); g != nil && g.set {
			heapSum += g.max[gHeapBytes]
			gorSum += g.max[gGoroutines]
			p.BaselineDaysWithActivity++
		}
	}
	if n := float64(p.BaselineDaysWithActivity); n > 0 {
		p.BaselinePeakHeapBytes, p.BaselinePeakGoroutines = heapSum/n, gorSum/n
	}
	return res, nil
}

func compareCalls(k toolKey, cur, base *callStats, minCalls uint64) ToolComparison {
	c := ToolComparison{Server: k.server, Method: k.method, Tool: k.tool,
		Current: summarize(cur), Baseline: summarize(base)}
	if c.Baseline.P95Ms > 0 {
		c.P95Change = c.Current.P95Ms/c.Baseline.P95Ms - 1
	}
	c.ErrorRateChange = c.Current.ErrorRate - c.Baseline.ErrorRate
	delta := c.Current.P95Ms - c.Baseline.P95Ms
	switch {
	case cur.count < minCalls || base.count < minCalls:
		c.Verdict = "not_enough_data"
	case c.ErrorRateChange >= compareErrorRateStep:
		c.Verdict = "more_errors"
	case c.P95Change >= compareSlowerRatio && delta >= compareMinDeltaMs:
		c.Verdict = "slower"
	case c.P95Change <= compareFasterRatio && -delta >= compareMinDeltaMs:
		c.Verdict = "faster"
	case c.ErrorRateChange <= -compareErrorRateStep:
		c.Verdict = "fewer_errors"
	default:
		c.Verdict = "steady"
	}
	return c
}

func gaugePeak(v ringView[gaugeStats], g int, from, to int64) float64 {
	var peak float64
	if v.step <= 0 {
		return 0
	}
	for t := from - mod(from, v.step); t <= to; t += v.step {
		if s := v.get(t); s != nil && s.set && s.max[g] > peak {
			peak = s.max[g]
		}
	}
	return peak
}
