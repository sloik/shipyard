package capture

import (
	"log/slog"
	"sync"
	"time"
)

// Capture is an observer: it must never delay the traffic it records. The
// proxy hands entries to Enqueue, which only appends to an in-memory FIFO, and
// one background writer stores them in order. Order matters because Insert
// correlates a response with the request stored before it.
const (
	captureQueueMaxEntries = 10000
	captureQueueMaxBytes   = 64 << 20

	// captureReadDrainTimeout bounds how long a read waits for queued entries.
	// On expiry the read returns what is stored so far.
	captureReadDrainTimeout = 5 * time.Second
	// captureCloseDrainTimeout bounds the drain in Close.
	captureCloseDrainTimeout = 10 * time.Second
)

// CaptureDone receives the stored row ID and optional latency. It runs on the
// writer goroutine, so it must not block or read from the Store.
type CaptureDone func(id int64, latencyMs *int64)

type queuedCapture struct {
	entry     *TrafficEntry
	sessionID int64
	done      CaptureDone
	barrier   chan struct{} // set on drain markers, which carry no entry
}

// captureQueue is ready to use as a zero value. The writer goroutine exists
// only while there is something to write.
type captureQueue struct {
	mu      sync.Mutex
	items   []queuedCapture
	entries int
	bytes   int64
	running bool
	closed  bool
	dropped uint64
}

// Enqueue hands an entry to the background writer and returns immediately. It
// reports false when the entry was dropped because the queue is full or the
// store is closing. The caller must not modify entry afterwards. done may be
// nil and is not called for a dropped entry.
func (s *Store) Enqueue(entry *TrafficEntry, sessionID int64, done CaptureDone) bool {
	q := &s.queue
	size := int64(len(entry.Payload))

	q.mu.Lock()
	defer q.mu.Unlock()
	// An oversized entry is still accepted when nothing else is waiting.
	full := q.entries >= captureQueueMaxEntries || (q.entries > 0 && q.bytes+size > captureQueueMaxBytes)
	if q.closed || full {
		q.dropped++
		// Log at 1, 2, 4, 8, ... drops so a long stall cannot flood the log.
		if q.dropped&(q.dropped-1) == 0 {
			slog.Warn("capture queue unavailable; traffic entry not recorded",
				"dropped_total", q.dropped, "queued", q.entries, "queued_bytes", q.bytes, "closing", q.closed)
		}
		return false
	}
	q.entries++
	q.bytes += size
	s.pushLocked(queuedCapture{entry: entry, sessionID: sessionID, done: done})
	return true
}

// pushLocked appends an item and makes sure a writer is running. Caller must
// hold s.queue.mu.
func (s *Store) pushLocked(item queuedCapture) {
	q := &s.queue
	q.items = append(q.items, item)
	if !q.running {
		q.running = true
		go s.writeQueuedCaptures()
	}
}

func (s *Store) writeQueuedCaptures() {
	q := &s.queue
	for {
		q.mu.Lock()
		if len(q.items) == 0 {
			q.items = nil
			q.running = false
			q.mu.Unlock()
			return
		}
		item := q.items[0]
		q.items[0] = queuedCapture{}
		q.items = q.items[1:]
		q.mu.Unlock()

		if item.barrier != nil {
			close(item.barrier)
			continue
		}

		size := int64(len(item.entry.Payload))
		var id int64
		var latencyMs *int64
		if item.sessionID > 0 {
			id, latencyMs = s.InsertWithSession(item.entry, item.sessionID)
		} else {
			id, latencyMs = s.Insert(item.entry)
		}
		// Release the budget only once stored: it bounds memory in use.
		q.mu.Lock()
		q.entries--
		q.bytes -= size
		q.mu.Unlock()
		if item.done != nil {
			item.done(id, latencyMs)
		}
	}
}

// drainCaptures waits until every entry queued before the call is stored, so a
// caller that just completed a request can read its captured pair. It reports
// false on timeout. It must not be called with s.mu held.
func (s *Store) drainCaptures(timeout time.Duration) bool {
	q := &s.queue
	q.mu.Lock()
	if !q.running {
		q.mu.Unlock()
		return true
	}
	barrier := make(chan struct{})
	s.pushLocked(queuedCapture{barrier: barrier})
	q.mu.Unlock()

	timer := time.NewTimer(timeout)
	defer timer.Stop()
	select {
	case <-barrier:
		return true
	case <-timer.C:
		return false
	}
}

// closeCaptureQueue stops accepting entries and drains what was accepted.
func (s *Store) closeCaptureQueue() {
	s.queue.mu.Lock()
	s.queue.closed = true
	s.queue.mu.Unlock()
	if !s.drainCaptures(captureCloseDrainTimeout) {
		slog.Warn("capture queue not fully written before close")
	}
}

// CaptureQueueStats returns the entries waiting to be stored and the total
// dropped since start. It takes only the queue's own lock, briefly.
func (s *Store) CaptureQueueStats() (queued int64, dropped uint64) {
	if s == nil {
		return 0, 0
	}
	return s.captureQueueStats()
}

// captureQueueStats returns the entries waiting to be stored and the total
// dropped since start.
func (s *Store) captureQueueStats() (queued int64, dropped uint64) {
	s.queue.mu.Lock()
	defer s.queue.mu.Unlock()
	return int64(s.queue.entries), s.queue.dropped
}
