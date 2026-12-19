package performance

import (
	"fmt"
	"math"
	"time"
)

// AlertRule is one built-in alert. The set of rules and what each one measures
// is fixed; the threshold, duration, severity and enabled flag can be changed.
type AlertRule struct {
	ID          string  `json:"id"`
	Description string  `json:"description"`
	Unit        string  `json:"unit"`
	Threshold   float64 `json:"threshold"`   // fires when the value is above it
	ForSeconds  int     `json:"for_seconds"` // how long it must hold before firing
	MinCalls    int     `json:"min_calls"`   // call-based rules: ignore smaller samples
	Severity    string  `json:"severity"`    // warning or critical
	Enabled     bool    `json:"enabled"`
}

// Alert is a rule whose condition currently holds.
type Alert struct {
	RuleID      string     `json:"rule_id"`
	Severity    string     `json:"severity"`
	Description string     `json:"description"`
	State       string     `json:"state"` // pending or firing
	Value       float64    `json:"value"`
	Threshold   float64    `json:"threshold"`
	Unit        string     `json:"unit"`
	Since       time.Time  `json:"since"`
	FiringSince *time.Time `json:"firing_since,omitempty"`
}

// AlertTransition records an alert starting to fire or resolving.
type AlertTransition struct {
	Time      time.Time `json:"time"`
	RuleID    string    `json:"rule_id"`
	Severity  string    `json:"severity"`
	To        string    `json:"to"` // firing or resolved
	Value     float64   `json:"value"`
	Threshold float64   `json:"threshold"`
	Message   string    `json:"message"`
}

// DefaultAlertRules returns the built-in rules with their default settings.
func DefaultAlertRules() []AlertRule {
	return []AlertRule{
		{ID: "latency_p95", Description: "p95 tool-call latency over the last minute", Unit: "ms",
			Threshold: 5000, ForSeconds: 30, MinCalls: 5, Severity: "warning", Enabled: true},
		{ID: "error_rate", Description: "share of failed tool calls over the last minute", Unit: "ratio",
			Threshold: 0.10, ForSeconds: 30, MinCalls: 10, Severity: "warning", Enabled: true},
		{ID: "heap", Description: "Go heap in use", Unit: "bytes",
			Threshold: 1 << 30, ForSeconds: 60, Severity: "warning", Enabled: true},
		{ID: "goroutines", Description: "goroutines (a runaway count means work is queuing up)", Unit: "count",
			Threshold: 5000, ForSeconds: 30, Severity: "critical", Enabled: true},
		{ID: "capture_drops", Description: "traffic entries dropped by the capture queue in the last minute", Unit: "count",
			Threshold: 0, Severity: "warning", Enabled: true},
		{ID: "telemetry_drops", Description: "performance events dropped in the last minute", Unit: "count",
			Threshold: 0, Severity: "warning", Enabled: true},
		{ID: "restart_storm", Description: "child server restarts in the last 10 minutes", Unit: "count",
			Threshold: 2, Severity: "critical", Enabled: true},
	}
}

// AlertRules returns the current rules.
func (m *Monitor) AlertRules() []AlertRule {
	m.mu.Lock()
	defer m.mu.Unlock()
	return append([]AlertRule(nil), m.st.rules...)
}

// SetAlertRules changes the settings of the rules it names; other rules keep
// theirs. Descriptions and units cannot be changed. Nothing changes when any
// rule is invalid.
func (m *Monitor) SetAlertRules(rules []AlertRule) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	next := append([]AlertRule(nil), m.st.rules...)
	seen := make(map[string]bool)
	for _, r := range rules {
		i := ruleIndex(next, r.ID)
		switch {
		case i < 0:
			return fmt.Errorf("unknown alert rule %q", r.ID)
		case seen[r.ID]:
			return fmt.Errorf("alert rule %q given twice", r.ID)
		case r.Severity != "warning" && r.Severity != "critical":
			return fmt.Errorf("alert rule %q: severity must be warning or critical", r.ID)
		case r.ForSeconds < 0 || r.ForSeconds > 86400:
			return fmt.Errorf("alert rule %q: for_seconds must be 0-86400", r.ID)
		case r.MinCalls < 0:
			return fmt.Errorf("alert rule %q: min_calls must not be negative", r.ID)
		case r.Threshold < 0 || math.IsNaN(r.Threshold) || math.IsInf(r.Threshold, 0):
			return fmt.Errorf("alert rule %q: threshold must be a non-negative number", r.ID)
		}
		seen[r.ID] = true
		next[i].Threshold = r.Threshold
		next[i].ForSeconds = r.ForSeconds
		next[i].MinCalls = r.MinCalls
		next[i].Severity = r.Severity
		next[i].Enabled = r.Enabled
	}
	m.st.rules = next
	return nil
}

func ruleIndex(rules []AlertRule, id string) int {
	for i, r := range rules {
		if r.ID == id {
			return i
		}
	}
	return -1
}

// ruleValueLocked returns the measured value of a rule and whether there is
// enough data to judge it.
func (m *Monitor) ruleValueLocked(r AlertRule, sec int64) (float64, bool) {
	st := &m.st
	switch r.ID {
	case "latency_p95", "error_rate":
		c := sumLiveCalls(&st.calls1s, sec-59, sec)
		if c.count == 0 || (r.MinCalls > 0 && c.count < uint64(r.MinCalls)) {
			return 0, false
		}
		if r.ID == "latency_p95" {
			return c.quantileMs(0.95), true
		}
		return c.errorRate(), true
	case "heap":
		return st.gaugeNow[gHeapBytes], true
	case "goroutines":
		return st.gaugeNow[gGoroutines], true
	case "capture_drops":
		return m.counterIncreaseLocked(gCaptureDropsTotal, sec, 60), true
	case "telemetry_drops":
		return m.counterIncreaseLocked(gTelemetryDropsTotal, sec, 60), true
	case "restart_storm":
		return m.counterIncreaseLocked(gRestartsTotal, sec, 600), true
	}
	return 0, false
}

func sumLiveCalls(r *tsRing[callStats], from, to int64) callStats {
	return sumCalls(ringView[callStats]{step: r.step, slots: r.slots}, from, to)
}

// counterIncreaseLocked returns how much a counter gauge grew over the last
// span seconds, measured from the oldest sample in that span.
func (m *Monitor) counterIncreaseLocked(g int, sec, span int64) float64 {
	v := ringView[gaugeStats]{step: m.st.gauges1s.step, slots: m.st.gauges1s.slots}
	for start := sec - span; start < sec; start++ {
		if s := v.get(start); s != nil && s.set {
			if inc := m.st.gaugeNow[g] - s.last[g]; inc > 0 {
				return inc
			}
			return 0
		}
	}
	return 0
}

func (m *Monitor) evaluateAlertsLocked(sec int64, now time.Time) {
	st := &m.st
	for _, r := range st.rules {
		active := st.alerts[r.ID]
		value, ok := m.ruleValueLocked(r, sec)
		holds := r.Enabled && ok && value > r.Threshold
		switch {
		case holds && active == nil:
			active = &Alert{RuleID: r.ID, Severity: r.Severity, Description: r.Description,
				State: "pending", Since: now, Unit: r.Unit}
			st.alerts[r.ID] = active
			fallthrough
		case holds:
			active.Value, active.Threshold, active.Severity = value, r.Threshold, r.Severity
			if active.State == "pending" && now.Sub(active.Since) >= time.Duration(r.ForSeconds)*time.Second {
				active.State = "firing"
				firingSince := now
				active.FiringSince = &firingSince
				m.transitionLocked(now, r, "firing", value)
			}
		case active != nil:
			if active.State == "firing" {
				m.transitionLocked(now, r, "resolved", value)
			}
			delete(st.alerts, r.ID)
		}
	}
}

func (m *Monitor) transitionLocked(now time.Time, r AlertRule, to string, value float64) {
	st := &m.st
	msg := fmt.Sprintf("%s %s: %s is %s (threshold %s)", r.ID, to, r.Description,
		formatValue(value, r.Unit), formatValue(r.Threshold, r.Unit))
	t := AlertTransition{Time: now, RuleID: r.ID, Severity: r.Severity, To: to,
		Value: value, Threshold: r.Threshold, Message: msg}
	if limit := m.cfg.AlertHistory; len(st.alertHistory) >= 2*limit {
		kept := make([]AlertTransition, limit, 2*limit)
		copy(kept, st.alertHistory[len(st.alertHistory)-limit:])
		st.alertHistory = kept
	}
	st.alertHistory = append(st.alertHistory, t)
	if len(st.pendingAlerts) >= m.cfg.AlertHistory { // not handed out yet: keep the newest
		st.pendingAlerts = st.pendingAlerts[1:]
	}
	st.pendingAlerts = append(st.pendingAlerts, t)
	m.appendEventLocked(Event{Time: now, Kind: "alert", Status: to, Message: msg, Severity: r.Severity, Rule: r.ID})
}

func formatValue(v float64, unit string) string {
	switch unit {
	case "ms":
		return fmt.Sprintf("%.0f ms", v)
	case "ratio":
		return fmt.Sprintf("%.1f%%", v*100)
	case "bytes":
		return fmt.Sprintf("%.0f MiB", v/(1<<20))
	}
	return fmt.Sprintf("%.0f", v)
}
