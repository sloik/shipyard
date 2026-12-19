package proxy

import (
	"testing"
	"time"

	"github.com/sloik/shipyard/internal/capture"
	"github.com/sloik/shipyard/internal/web"
)

// A proxy without a capture store forwards traffic and records nothing. The
// benchmarks use this mode to measure the proxy without capture.
func TestCaptureMessage_NilStoreIsANoOp(t *testing.T) {
	p := NewProxy("alpha", "echo", nil, nil, "", nil, web.NewHub())
	defer func() {
		if r := recover(); r != nil {
			t.Fatalf("captureMessage panicked without a store: %v", r)
		}
	}()
	p.captureMessage([]byte(`{"jsonrpc":"2.0","id":1,"method":"tools/list"}`), capture.DirectionClientToServer, time.Now())
}
