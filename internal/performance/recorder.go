package performance

import (
	"encoding/json"
	"net/http"
	"sync"
	"time"
)

const DefaultMaxSamples = 256

// HTTPSample is a redacted timing sample for one HTTP request.
type HTTPSample struct {
	Timestamp    time.Time `json:"timestamp"`
	Method       string    `json:"method"`
	Route        string    `json:"route"`
	StatusCode   int       `json:"status_code"`
	DurationMs   int64     `json:"duration_ms"`
	ResponseSize int64     `json:"response_size"`
}

// RPCSample is a redacted timing sample for one child JSON-RPC request.
type RPCSample struct {
	Timestamp  time.Time `json:"timestamp"`
	Server     string    `json:"server"`
	Method     string    `json:"method"`
	Result     string    `json:"result"`
	Reason     string    `json:"reason,omitempty"`
	DurationMs int64     `json:"duration_ms"`
}

// Recorder keeps bounded, redacted runtime performance samples. Recording runs
// on the request path, so it is O(1) and does not allocate: each kind of sample
// is kept in a fixed-size ring that overwrites its oldest entry.
type Recorder struct {
	mu   sync.RWMutex
	http ring[HTTPSample]
	rpc  ring[RPCSample]
}

func NewRecorder(maxSamples int) *Recorder {
	if maxSamples <= 0 {
		maxSamples = DefaultMaxSamples
	}
	return &Recorder{
		http: newRing[HTTPSample](maxSamples),
		rpc:  newRing[RPCSample](maxSamples),
	}
}

func (r *Recorder) RecordHTTP(sample HTTPSample) {
	if r == nil {
		return
	}
	if sample.Timestamp.IsZero() {
		sample.Timestamp = time.Now().UTC()
	}
	r.mu.Lock()
	r.http.add(sample)
	r.mu.Unlock()
}

func (r *Recorder) RecordRPC(sample RPCSample) {
	if r == nil {
		return
	}
	if sample.Timestamp.IsZero() {
		sample.Timestamp = time.Now().UTC()
	}
	r.mu.Lock()
	r.rpc.add(sample)
	r.mu.Unlock()
}

// HTTP returns a copy of the HTTP samples, oldest first.
func (r *Recorder) HTTP() []HTTPSample {
	if r == nil {
		return nil
	}
	r.mu.RLock()
	defer r.mu.RUnlock()
	return r.http.snapshot()
}

// RPC returns a copy of the RPC samples, oldest first.
func (r *Recorder) RPC() []RPCSample {
	if r == nil {
		return nil
	}
	r.mu.RLock()
	defer r.mu.RUnlock()
	return r.rpc.snapshot()
}

// ring is a fixed-capacity buffer that overwrites its oldest item. It is not
// safe for concurrent use.
type ring[T any] struct {
	items []T
	next  int // index the next item is written to
	full  bool
}

func newRing[T any](capacity int) ring[T] {
	return ring[T]{items: make([]T, capacity)}
}

func (r *ring[T]) add(item T) {
	r.items[r.next] = item
	r.next++
	if r.next == len(r.items) {
		r.next = 0
		r.full = true
	}
}

// snapshot returns a copy of the items, oldest first.
func (r *ring[T]) snapshot() []T {
	if !r.full {
		return append([]T(nil), r.items[:r.next]...)
	}
	out := make([]T, 0, len(r.items))
	out = append(out, r.items[r.next:]...)
	return append(out, r.items[:r.next]...)
}

// ResponseRecorder captures status and byte count without observing payloads.
type ResponseRecorder struct {
	http.ResponseWriter
	StatusCode int
	Size       int64
}

func NewResponseRecorder(w http.ResponseWriter) *ResponseRecorder {
	return &ResponseRecorder{ResponseWriter: w, StatusCode: http.StatusOK}
}

func (rw *ResponseRecorder) WriteHeader(statusCode int) {
	rw.StatusCode = statusCode
	rw.ResponseWriter.WriteHeader(statusCode)
}

func (rw *ResponseRecorder) Write(b []byte) (int, error) {
	n, err := rw.ResponseWriter.Write(b)
	rw.Size += int64(n)
	return n, err
}

func (rw *ResponseRecorder) Unwrap() http.ResponseWriter {
	return rw.ResponseWriter
}

func RPCResultFromResponse(raw json.RawMessage) string {
	var envelope struct {
		Error json.RawMessage `json:"error"`
	}
	if len(raw) == 0 || json.Unmarshal(raw, &envelope) != nil {
		return "ok"
	}
	if len(envelope.Error) > 0 && string(envelope.Error) != "null" {
		return "error"
	}
	return "ok"
}
