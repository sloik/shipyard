package web

import (
	"strings"
	"testing"
)

func readIndexHTML(t *testing.T) string {
	t.Helper()
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	return string(html)
}

// The once-a-second "performance" WebSocket frame must be handled and stop
// there. The base handler treats any other frame as captured traffic, so an
// unhandled performance frame would add a bogus Traffic row every second.
func TestPerformanceWSFrameIsNotTreatedAsTraffic(t *testing.T) {
	content := readIndexHTML(t)
	idx := strings.Index(content, "data.type === 'performance'")
	if idx == -1 {
		t.Fatal("no WebSocket handler for the performance frame: the Traffic view would show it as a row")
	}
	branch := content[idx:]
	end := strings.Index(branch, "\n            }")
	if end == -1 {
		t.Fatal("cannot find the end of the performance frame branch")
	}
	branch = branch[:end]
	if !strings.Contains(branch, "return;") {
		t.Fatalf("the performance frame branch must return before the traffic handler:\n%s", branch)
	}
	if !strings.Contains(branch, "ShipyardPerformance") {
		t.Fatalf("the performance frame should go to the Performance view:\n%s", branch)
	}
}
