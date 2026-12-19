package proxy

import (
	"sync"
	"testing"
)

// Run attaches the child input writer while requests may already be in
// flight (the dashboard can call a tool while the child is starting), so
// attaching and reading it must be synchronized. Run with -race.
func TestManagedProxyInputWriterAttachIsRaceFree(t *testing.T) {
	mp := &managedProxy{}
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		mp.SetInputWriter(newChildInputWriter())
	}()
	go func() {
		defer wg.Done()
		for i := 0; i < 1000; i++ {
			if w := mp.writer(); w != nil {
				_ = w
				return
			}
		}
	}()
	wg.Wait()
	if mp.writer() == nil {
		t.Fatal("writer not attached")
	}
}
