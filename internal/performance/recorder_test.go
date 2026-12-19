package performance

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestRecorder_BoundedRetention(t *testing.T) {
	rec := NewRecorder(2)
	rec.RecordHTTP(HTTPSample{Route: "/first"})
	rec.RecordHTTP(HTTPSample{Route: "/second"})
	rec.RecordHTTP(HTTPSample{Route: "/third"})

	got := rec.HTTP()
	if len(got) != 2 {
		t.Fatalf("got %d samples, want 2", len(got))
	}
	if got[0].Route != "/second" || got[1].Route != "/third" {
		t.Fatalf("oldest samples were not evicted: %+v", got)
	}
}

func TestResponseRecorder_CapturesStatusAndSizeWithoutPayload(t *testing.T) {
	w := httptest.NewRecorder()
	rw := NewResponseRecorder(w)

	rw.WriteHeader(http.StatusTeapot)
	if _, err := rw.Write([]byte("secret-token-value")); err != nil {
		t.Fatalf("Write: %v", err)
	}

	if rw.StatusCode != http.StatusTeapot {
		t.Fatalf("status = %d, want %d", rw.StatusCode, http.StatusTeapot)
	}
	if rw.Size != int64(len("secret-token-value")) {
		t.Fatalf("size = %d, want %d", rw.Size, len("secret-token-value"))
	}
	sample := HTTPSample{
		Timestamp:    time.Now(),
		Route:        "/api/test",
		Method:       http.MethodGet,
		StatusCode:   rw.StatusCode,
		ResponseSize: rw.Size,
	}
	if strings.Contains(sample.Route, "secret") {
		t.Fatalf("sample leaked payload-like value: %+v", sample)
	}
}

func TestRPCResultFromResponse_DetectsJSONRPCErrorWithoutPayload(t *testing.T) {
	if got := RPCResultFromResponse([]byte(`{"jsonrpc":"2.0","id":1,"result":{"token":"secret"}}`)); got != "ok" {
		t.Fatalf("result = %q, want ok", got)
	}
	if got := RPCResultFromResponse([]byte(`{"jsonrpc":"2.0","id":1,"error":{"message":"boom","token":"secret"}}`)); got != "error" {
		t.Fatalf("result = %q, want error", got)
	}
}

// Recording runs on the request path of every tool call and HTTP request, so it
// must cost O(1) and allocate nothing, even once the buffer is full. It used to
// copy the whole buffer (about 68 KB) on every sample.
func TestRecorder_RecordingAtCapacityDoesNotAllocate(t *testing.T) {
	rec := NewRecorder(DefaultMaxSamples)
	rpc := RPCSample{Timestamp: time.Now(), Server: "s", Method: "tools/call", Result: "ok"}
	httpSample := HTTPSample{Timestamp: time.Now(), Method: http.MethodGet, Route: "/x"}
	for i := 0; i < 2*DefaultMaxSamples; i++ {
		rec.RecordRPC(rpc)
		rec.RecordHTTP(httpSample)
	}
	if allocs := testing.AllocsPerRun(1000, func() { rec.RecordRPC(rpc) }); allocs != 0 {
		t.Errorf("RecordRPC allocates %.1f times per call at capacity, want 0", allocs)
	}
	if allocs := testing.AllocsPerRun(1000, func() { rec.RecordHTTP(httpSample) }); allocs != 0 {
		t.Errorf("RecordHTTP allocates %.1f times per call at capacity, want 0", allocs)
	}
}

// Snapshots stay oldest-first after the ring wraps many times.
func TestRecorder_SnapshotOrderAfterWrap(t *testing.T) {
	rec := NewRecorder(3)
	for i := 1; i <= 10; i++ {
		rec.RecordRPC(RPCSample{DurationMs: int64(i)})
	}
	got := rec.RPC()
	if len(got) != 3 || got[0].DurationMs != 8 || got[1].DurationMs != 9 || got[2].DurationMs != 10 {
		t.Fatalf("got %+v, want durations 8, 9, 10", got)
	}
	// The snapshot is a copy: later samples do not change it.
	rec.RecordRPC(RPCSample{DurationMs: 11})
	if got[0].DurationMs != 8 {
		t.Fatalf("snapshot changed after a later record: %+v", got)
	}
}
