package performance

import (
	"testing"
	"time"
)

// BenchmarkRecorderRecordRPC measures the per-call cost the request path pays
// to record a sample, with the ring already full, from parallel callers.
func BenchmarkRecorderRecordRPC(b *testing.B) {
	rec := NewRecorder(DefaultMaxSamples)
	sample := RPCSample{Timestamp: time.Now(), Server: "stub", Method: "tools/call", Result: "ok", DurationMs: 3}
	for i := 0; i < DefaultMaxSamples; i++ {
		rec.RecordRPC(sample)
	}
	b.ReportAllocs()
	b.ResetTimer()
	b.RunParallel(func(pb *testing.PB) {
		for pb.Next() {
			rec.RecordRPC(sample)
		}
	})
}

// BenchmarkRecorderSnapshot measures a reader copying the full ring.
func BenchmarkRecorderSnapshot(b *testing.B) {
	rec := NewRecorder(DefaultMaxSamples)
	for i := 0; i < DefaultMaxSamples; i++ {
		rec.RecordRPC(RPCSample{Server: "stub", Method: "tools/call", Result: "ok"})
	}
	b.ReportAllocs()
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		if len(rec.RPC()) != DefaultMaxSamples {
			b.Fatal("short snapshot")
		}
	}
}
