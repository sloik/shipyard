package web

import (
	"net/http"
	"net/http/httptest"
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

func readUIFile(t *testing.T, name string) string {
	t.Helper()
	b, err := uiFS.ReadFile("ui/" + name)
	if err != nil {
		t.Fatalf("read embedded %s: %v", name, err)
	}
	return string(b)
}

// The Performance view is a top-level route with its own tab, route target
// and view, next to Profiling (ADR-006 decisions 3b and 14).
func TestPerformanceViewIsATopLevelRoute(t *testing.T) {
	content := readIndexHTML(t)
	for _, needle := range []string{
		`href="#performance" data-route="performance"`,
		`<div id="performance" class="route-target" aria-hidden="true"></div>`,
		`<main id="view-performance" class="route-view">`,
		`performance: document.getElementById('view-performance')`,
	} {
		if !strings.Contains(content, needle) {
			t.Errorf("missing %q", needle)
		}
	}
	// Profiling was merged into Performance (owner, 2026-12-19; ADR-006
	// decision 20). Its old addresses open Performance; nothing routes to a
	// separate Profiling view any more.
	if !strings.Contains(content, `if (hash === 'history/performance' || hash === 'profiling') return 'performance';`) {
		t.Error("#profiling and #history/performance should open Performance")
	}
	for _, gone := range []string{`return 'profiling'`, `baseRoute = 'profiling'`, `navigateRoute('profiling')`, `profiling: document.getElementById`} {
		if strings.Contains(content, gone) {
			t.Errorf("still routes to a separate Profiling view: %q", gone)
		}
	}
	// Query parameters (kiosk=1, window=…) do not change the route.
	if !strings.Contains(content, `location.hash.replace(/^#\/?/, '').split('?')[0]`) {
		t.Error("getRoute must ignore the query part of the hash, or #/performance?kiosk=1 falls back to Traffic")
	}
}

// navigateRoute starts the Performance view when it opens and stops it (its
// timers, and kiosk mode) when another route opens.
func TestPerformanceViewStartsAndStopsWithItsRoute(t *testing.T) {
	content := readIndexHTML(t)
	start := strings.Index(content, "function navigateRoute(route)")
	if start == -1 {
		t.Fatal("navigateRoute not found")
	}
	body := content[start:]
	if end := strings.Index(body[1:], "\n  function "); end > 0 {
		body = body[:end+1]
	}
	for _, needle := range []string{
		`if (baseRoute === 'performance')`,
		`window.ShipyardPerformance.show(location.hash)`,
		`window.ShipyardPerformance.hide()`,
	} {
		if !strings.Contains(body, needle) {
			t.Errorf("navigateRoute: missing %q", needle)
		}
	}
}

// performance.js loads before the main script, so a page opened directly on
// #/performance?kiosk=1 finds the view's code on its first navigation.
func TestPerformanceScriptLoadsBeforeMainScript(t *testing.T) {
	content := readIndexHTML(t)
	perf := strings.Index(content, `<script src="/performance.js"></script>`)
	ds := strings.Index(content, `<script src="/ds.js"></script>`)
	main := strings.Index(content, "<script>\n(function() {\n  'use strict';")
	if perf == -1 || ds == -1 || main == -1 {
		t.Fatalf("script tags not found: performance.js=%d ds.js=%d main=%d", perf, ds, main)
	}
	if !(ds < perf && perf < main) {
		t.Fatalf("want ds.js, then performance.js, then the main script; got %d, %d, %d", ds, perf, main)
	}
}

func TestPerformanceViewMarkup(t *testing.T) {
	content := readIndexHTML(t)
	start := strings.Index(content, `<main id="view-performance"`)
	if start == -1 {
		t.Fatal("view-performance not found")
	}
	view := content[start:]
	view = view[:strings.Index(view, "</main>")]
	for _, id := range []string{
		`id="pv-health"`, `id="pv-updated"`, `id="pv-alerts"`, `id="pv-tiles"`, `id="pv-charts"`,
		`id="pv-slow-tools"`, `id="pv-error-tools"`, `id="pv-alert-history"`, `id="pv-compare"`,
		`id="pv-window"`, `id="pv-kiosk-btn"`, `id="pv-exit-kiosk"`,
	} {
		if !strings.Contains(view, id) {
			t.Errorf("Performance view: missing %s", id)
		}
	}
	for _, w := range []string{`data-window="15m"`, `data-window="1h"`, `data-window="24h"`,
		`data-window="7d"`, `data-window="30d"`, `data-window="90d"`} {
		if !strings.Contains(view, w) {
			t.Errorf("window selector: missing %s", w)
		}
	}
	// The former Profiling view is the "History" section: long ranges from the
	// capture database, the per-tool table, App Health and the debug bundle.
	for _, id := range []string{
		`id="pv-history-section"`, `id="history-performance-view"`, `id="perf-range"`, `id="perf-server"`,
		`id="perf-debug-bundle-btn"`, `id="perf-app-health"`, `id="perf-table-body"`, `value="30d"`,
	} {
		if !strings.Contains(view, id) {
			t.Errorf("Performance view: missing the former Profiling element %s", id)
		}
	}
	if strings.Contains(view, `href="#profiling"`) {
		t.Error("the Performance view links to a Profiling view that no longer exists")
	}
}

// The history section reads the capture database, so it loads when the view
// opens (and when its filters change), never on a timer and never in kiosk
// mode, where a wall screen would query it all day.
func TestPerformanceHistoryLoadsOnDemandOnly(t *testing.T) {
	content := readIndexHTML(t)
	start := strings.Index(content, "function navigateRoute(route)")
	body := content[start:]
	if end := strings.Index(body[1:], "\n  function "); end > 0 {
		body = body[:end+1]
	}
	if !strings.Contains(body, `if (!/[?&]kiosk=1(&|$)/.test(location.hash)) loadPerformance();`) {
		t.Error("navigateRoute should load the history section when Performance opens, except in kiosk mode")
	}
	css := readUIFile(t, "ds.css")
	if !strings.Contains(css, "body.pv-kiosk #pv-history-section") {
		t.Error("kiosk mode should hide the history section")
	}
	js, err := uiFS.ReadFile("ui/performance.js")
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(js), "loadPerformance") || strings.Contains(string(js), "/api/profiling") {
		t.Error("performance.js refreshes on a timer and must not load the capture-database history")
	}
}

// Kiosk mode hides the app chrome and enlarges the tiles; it is a CSS state
// on the body that leaving the route removes.
func TestPerformanceKioskCSS(t *testing.T) {
	css := readUIFile(t, "ds.css")
	for _, needle := range []string{
		"body.pv-kiosk header.app-bar",
		"body.pv-kiosk #global-banners",
		"body.pv-kiosk #pv-exit-kiosk",
		"#performance:target ~ #app-chrome #view-performance",
		".pv-tile",
		".pv-spark",
		".pv-chart",
	} {
		if !strings.Contains(css, needle) {
			t.Errorf("ds.css: missing %q", needle)
		}
	}
}

// performance.js is embedded and served next to ds.js.
func TestPerformanceScriptIsServed(t *testing.T) {
	srv := newTestServer(t)
	handler, err := srv.Handler()
	if err != nil {
		t.Fatal(err)
	}
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/performance.js", nil))
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "ShipyardPerformance") {
		t.Fatalf("GET /performance.js: %d, %d bytes", w.Code, w.Body.Len())
	}
	if ct := w.Header().Get("Content-Type"); !strings.Contains(ct, "javascript") {
		t.Fatalf("Content-Type = %q", ct)
	}
}

// The History section's four range stat cards (Total Calls, Avg Latency,
// P95, Error Rate) used the .detail-panel class, which ds.css hides (it is
// the Traffic detail drawer), so they never showed, in the old Profiling
// view either.
func TestPerformanceHistoryStatCardsAreVisible(t *testing.T) {
	content := readIndexHTML(t)
	start := strings.Index(content, `<div id="perf-stats"`)
	if start == -1 {
		t.Fatal("perf-stats not found")
	}
	block := content[start:]
	block = block[:strings.Index(block, `<!-- Color Legend -->`)]
	if strings.Contains(block, `class="detail-panel"`) {
		t.Error("perf-stats cards use .detail-panel, which is display:none")
	}
	if n := strings.Count(block, `class="pv-stat-card"`); n != 4 {
		t.Errorf("perf-stats: %d pv-stat-card cards, want 4", n)
	}
	css := readUIFile(t, "ds.css")
	if !strings.Contains(css, ".pv-stat-card {") {
		t.Error("ds.css: missing .pv-stat-card")
	}
	// loadPerformance shows the cards by clearing the inline display, which
	// also dropped the intended grid; the grid has to come from ds.css.
	if !strings.Contains(css, "#perf-stats { display: grid; }") {
		t.Error("ds.css: #perf-stats must be a grid when shown")
	}
}
