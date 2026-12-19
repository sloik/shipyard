package capture

import (
	"database/sql"
	"errors"
	"fmt"
	"time"
)

// Saved performance series (ADR-006). The performance monitor keeps its
// trends in memory; these tables let the 1 h and 24 h trends, the alert
// history and the alert thresholds survive a restart. The data is opaque to
// this package: the monitor encodes it. Only the background rollup writer
// writes here, never the request path.

// PerformanceDayRetention is how long daily rows (step 86400) are kept: the
// monitor's DayRetention plus a day.
const PerformanceDayRetention = 91 * 24 * time.Hour

// PerformanceAlertRetention is how many alert transitions are kept.
const PerformanceAlertRetention = 1000

const (
	perfSeriesRetention    = 25 * time.Hour // the longest trend window, plus a margin
	perfKeyMinuteRetention = 2 * time.Hour  // per-key minute rows back only the last hour
)

// PerformanceSeriesRow is one saved time slot. Scope is "process", "server"
// or "tool"; Step is the slot length in seconds and Start its unix start.
type PerformanceSeriesRow struct {
	Step   int64
	Start  int64
	Scope  string
	Server string
	Method string
	Tool   string
	Data   string
}

// PerformanceAlertRow is one saved alert transition.
type PerformanceAlertRow struct {
	Time time.Time
	Data string
}

// PerformanceSeriesBatch is what one background write stores, or what a load
// returns.
type PerformanceSeriesBatch struct {
	Rows   []PerformanceSeriesRow
	Alerts []PerformanceAlertRow
}

func (s *Store) createPerformanceSeriesSchema() error {
	_, err := s.db.Exec(`
		CREATE TABLE IF NOT EXISTS performance_series (
			step   INTEGER NOT NULL,
			start  INTEGER NOT NULL,
			scope  TEXT NOT NULL,
			server TEXT NOT NULL DEFAULT '',
			method TEXT NOT NULL DEFAULT '',
			tool   TEXT NOT NULL DEFAULT '',
			data   TEXT NOT NULL,
			PRIMARY KEY (step, start, scope, server, method, tool)
		);
		CREATE INDEX IF NOT EXISTS idx_performance_series_start ON performance_series(start);

		CREATE TABLE IF NOT EXISTS performance_alert_history (
			id   INTEGER PRIMARY KEY AUTOINCREMENT,
			ts   INTEGER NOT NULL,
			data TEXT NOT NULL
		);

		CREATE TABLE IF NOT EXISTS performance_settings (
			key   TEXT PRIMARY KEY,
			value TEXT NOT NULL
		);
	`)
	return err
}

// ApplyPerformanceSeries stores a batch in one transaction: a row replaces an
// earlier row for the same slot, and alert transitions are appended. Rows and
// transitions past their retention are deleted.
func (s *Store) ApplyPerformanceSeries(b PerformanceSeriesBatch, now time.Time) error {
	s.mu.Lock()
	defer s.mu.Unlock()

	tx, err := s.db.Begin()
	if err != nil {
		return fmt.Errorf("begin: %w", err)
	}
	defer tx.Rollback() //nolint:errcheck // after Commit this is a no-op

	for _, r := range b.Rows {
		if _, err := tx.Exec(`INSERT OR REPLACE INTO performance_series
			(step, start, scope, server, method, tool, data) VALUES (?, ?, ?, ?, ?, ?, ?)`,
			r.Step, r.Start, r.Scope, r.Server, r.Method, r.Tool, r.Data); err != nil {
			return fmt.Errorf("store series row: %w", err)
		}
	}
	for _, a := range b.Alerts {
		if _, err := tx.Exec(`INSERT INTO performance_alert_history (ts, data) VALUES (?, ?)`,
			a.Time.UnixNano(), a.Data); err != nil {
			return fmt.Errorf("store alert transition: %w", err)
		}
	}

	if _, err := tx.Exec(`DELETE FROM performance_series WHERE step <> 86400 AND start < ?`,
		now.Add(-perfSeriesRetention).Unix()); err != nil {
		return fmt.Errorf("prune series: %w", err)
	}
	if _, err := tx.Exec(`DELETE FROM performance_series WHERE step = 86400 AND start < ?`,
		now.Add(-PerformanceDayRetention).Unix()); err != nil {
		return fmt.Errorf("prune daily series: %w", err)
	}
	if _, err := tx.Exec(`DELETE FROM performance_series WHERE step = 60 AND scope <> 'process' AND start < ?`,
		now.Add(-perfKeyMinuteRetention).Unix()); err != nil {
		return fmt.Errorf("prune per-key minutes: %w", err)
	}
	if len(b.Alerts) > 0 {
		if _, err := tx.Exec(`DELETE FROM performance_alert_history WHERE id NOT IN
			(SELECT id FROM performance_alert_history ORDER BY ts DESC, id DESC LIMIT ?)`,
			PerformanceAlertRetention); err != nil {
			return fmt.Errorf("prune alert history: %w", err)
		}
	}
	return tx.Commit()
}

// LoadPerformanceSeries returns the rows whose slot starts at or after since
// (daily rows: at or after daySince) and the newest maxAlerts alert
// transitions, oldest first.
func (s *Store) LoadPerformanceSeries(since, daySince time.Time, maxAlerts int) (PerformanceSeriesBatch, error) {
	var out PerformanceSeriesBatch
	rows, err := s.db.Query(`SELECT step, start, scope, server, method, tool, data
		FROM performance_series WHERE (step <> 86400 AND start >= ?) OR (step = 86400 AND start >= ?)
		ORDER BY start, step`, since.Unix(), daySince.Unix())
	if err != nil {
		return out, fmt.Errorf("load series: %w", err)
	}
	defer rows.Close()
	for rows.Next() {
		var r PerformanceSeriesRow
		if err := rows.Scan(&r.Step, &r.Start, &r.Scope, &r.Server, &r.Method, &r.Tool, &r.Data); err != nil {
			return out, fmt.Errorf("scan series: %w", err)
		}
		out.Rows = append(out.Rows, r)
	}
	if err := rows.Err(); err != nil {
		return out, fmt.Errorf("load series: %w", err)
	}

	if maxAlerts <= 0 {
		return out, nil
	}
	alerts, err := s.db.Query(`SELECT ts, data FROM (
		SELECT id, ts, data FROM performance_alert_history ORDER BY ts DESC, id DESC LIMIT ?
	) ORDER BY ts, id`, maxAlerts)
	if err != nil {
		return out, fmt.Errorf("load alert history: %w", err)
	}
	defer alerts.Close()
	for alerts.Next() {
		var ts int64
		var a PerformanceAlertRow
		if err := alerts.Scan(&ts, &a.Data); err != nil {
			return out, fmt.Errorf("scan alert history: %w", err)
		}
		a.Time = time.Unix(0, ts)
		out.Alerts = append(out.Alerts, a)
	}
	return out, alerts.Err()
}

// PerformanceSetting returns a saved performance setting.
func (s *Store) PerformanceSetting(key string) (string, bool, error) {
	var v string
	err := s.db.QueryRow(`SELECT value FROM performance_settings WHERE key = ?`, key).Scan(&v)
	if err != nil {
		if errors.Is(err, sql.ErrNoRows) {
			return "", false, nil
		}
		return "", false, fmt.Errorf("load setting %s: %w", key, err)
	}
	return v, true, nil
}

// SetPerformanceSetting saves a performance setting.
func (s *Store) SetPerformanceSetting(key, value string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, err := s.db.Exec(`INSERT OR REPLACE INTO performance_settings (key, value) VALUES (?, ?)`, key, value); err != nil {
		return fmt.Errorf("save setting %s: %w", key, err)
	}
	return nil
}
