package web

import (
	"errors"
	"log/slog"
	"math"
	"sync"
	"time"

	"github.com/sloik/shipyard/internal/capture"
)

// performanceRollupFlushInterval is how long samples are collected in memory
// before one write stores them all.
const performanceRollupFlushInterval = 5 * time.Second

// rollupBuffer collects performance samples in memory. Every HTTP request
// records one, so recording must not touch the store: when it did, requests
// queued on the store lock and delayed tool calls by minutes on a busy machine.
// The zero value is ready to use.
type rollupBuffer struct {
	mu        sync.Mutex
	pending   map[time.Time]*capture.PerformanceRollupDelta // keyed by bucket start
	scheduled bool

	// The performance monitor's saved trends and settings (performance_persist.go).
	series        []capture.PerformanceSeriesBatch
	seriesDropped uint64
	settings      map[string]string

	flushMu sync.Mutex // serialises flushes; never held while recording
}

// recordPerformanceRollup adds a sample to the in-memory buffer and makes sure
// a background flush is scheduled. It never waits for the store.
func (s *Server) recordPerformanceRollup(sample capture.PerformanceRollupSample) {
	if s.store == nil {
		return
	}
	if sample.Timestamp.IsZero() {
		sample.Timestamp = time.Now()
	}
	bucket := capture.PerformanceBucketStart(sample.Timestamp)

	b := &s.rollups
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.pending == nil {
		b.pending = make(map[time.Time]*capture.PerformanceRollupDelta)
	}
	delta := b.pending[bucket]
	if delta == nil {
		delta = &capture.PerformanceRollupDelta{BucketStart: bucket}
		b.pending[bucket] = delta
	}
	delta.Add(sample)
	s.scheduleRollupFlushLocked()
}

// scheduleRollupFlushLocked arms one background flush. Only one is ever armed
// or running, so a stalled store cannot accumulate goroutines. Caller must hold
// s.rollups.mu.
func (s *Server) scheduleRollupFlushLocked() {
	b := &s.rollups
	if b.scheduled {
		return
	}
	b.scheduled = true
	time.AfterFunc(performanceRollupFlushInterval, func() {
		if err := s.flushPerformanceRollups(); err != nil {
			slog.Debug("performance rollup skipped", "error", err)
		}
		b.mu.Lock()
		defer b.mu.Unlock()
		b.scheduled = false
		if len(b.pending) > 0 || len(b.series) > 0 || len(b.settings) > 0 {
			s.scheduleRollupFlushLocked()
		}
	})
}

// flushPerformanceRollups stores all buffered samples, waiting for a flush that
// is already running. Readers of the history call it to see current data.
func (s *Server) flushPerformanceRollups() error {
	if s.store == nil {
		return nil
	}
	b := &s.rollups
	b.flushMu.Lock()
	defer b.flushMu.Unlock()

	b.mu.Lock()
	pending, series, settings := b.pending, b.series, b.settings
	b.pending, b.series, b.settings = nil, nil, nil
	b.mu.Unlock()

	var errs []error
	var failedSeries []capture.PerformanceSeriesBatch
	failedSettings := map[string]string{}
	for _, batch := range series {
		if err := s.store.ApplyPerformanceSeries(batch, time.Now()); err != nil {
			errs = append(errs, err)
			failedSeries = append(failedSeries, batch)
		}
	}
	for key, value := range settings {
		if err := s.store.SetPerformanceSetting(key, value); err != nil {
			errs = append(errs, err)
			failedSettings[key] = value
		}
	}
	if len(failedSeries) > 0 || len(failedSettings) > 0 {
		s.requeuePerformance(failedSeries, failedSettings)
	}
	if len(pending) == 0 {
		return errors.Join(errs...)
	}

	current, err := s.currentRuntimePerformance()
	if err != nil {
		return errors.Join(append(errs, err)...)
	}
	// Clamp instead of wrapping: heap size is uint64, the rollup column int64.
	heap := int64(math.MaxInt64)
	if h := current.Memory.HeapAllocBytes; h <= math.MaxInt64 {
		heap = int64(h)
	}
	for _, delta := range pending {
		delta.Goroutines = int64(current.Goroutines)
		delta.HeapAllocBytes = heap
		delta.DBFileSizeBytes = current.Store.DBFileSizeBytes
		delta.TrafficRows = current.Store.TrafficRows
		delta.SchemaSnapshotRows = current.Store.SchemaSnapshotRows
		delta.AccessLogRows = current.Store.AccessLogRows
		errs = append(errs, s.store.ApplyPerformanceRollup(*delta))
	}
	return errors.Join(errs...)
}
