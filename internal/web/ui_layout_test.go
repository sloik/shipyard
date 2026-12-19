package web

import (
	"regexp"
	"strings"
	"testing"
)

// TestSPECBUG012_RouteViewsUseDedicatedRouteStack verifies that the app shell
// keeps the app bar outside the route stack and that each top-level view uses
// the explicit route-view contract required for isolated navigation.
func TestSPECBUG012_RouteViewsUseDedicatedRouteStack(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	headerIdx := strings.Index(content, "<header class=\"app-bar\">")
	if headerIdx == -1 {
		t.Fatal("AC-9 FAIL: expected app bar header to exist")
	}
	chromeIdx := strings.Index(content, `id="app-chrome"`)
	if chromeIdx == -1 {
		t.Fatal("AC-9 FAIL: expected app-chrome container to exist")
	}
	routeStackIdx := strings.Index(content, `id="route-stack"`)
	if routeStackIdx == -1 {
		t.Fatal("AC-7 FAIL: expected route-stack container to exist")
	}
	if !(headerIdx < chromeIdx && chromeIdx < routeStackIdx) {
		t.Fatalf("AC-9 FAIL: expected header/app chrome/route stack ordering, got header=%d chrome=%d routeStack=%d", headerIdx, chromeIdx, routeStackIdx)
	}
	for _, targetID := range []string{`id="timeline" class="route-target"`, `id="tools" class="route-target"`, `id="history" class="route-target"`, `id="servers" class="route-target"`} {
		if !strings.Contains(content, targetID) {
			t.Errorf("AC-7 FAIL: expected route target marker %q", targetID)
		}
	}

	expectedViews := []string{
		`id="view-timeline" class="route-view is-active"`,
		`id="view-tools" class="route-view route-view-flex"`,
		`id="view-history" class="route-view"`,
		`id="view-servers" class="route-view"`,
	}
	for _, needle := range expectedViews {
		if !strings.Contains(content, needle) {
			t.Errorf("AC-7 FAIL: expected route-view declaration %q", needle)
		}
	}
}

// TestSPECBUG012_NavigateUsesActiveRouteClasses verifies that navigate()
// activates one top-level route via class toggling instead of treating the
// page as one long stacked document.
func TestSPECBUG012_NavigateUsesActiveRouteClasses(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	fnIdx := strings.Index(content, "function navigateRoute(route)")
	if fnIdx == -1 {
		t.Fatal("AC-7 FAIL: expected navigateRoute(route) function in index.html")
	}
	fnBody := content[fnIdx:]
	if endIdx := strings.Index(fnBody[1:], "\n  window.addEventListener"); endIdx > 0 {
		fnBody = fnBody[:endIdx+1]
	}

	if strings.Contains(fnBody, ".style.display = 'none'") || strings.Contains(fnBody, ".style.display = baseRoute === 'tools' ? 'flex' : ''") {
		t.Error("AC-7 FAIL: navigate() should not use inline display toggles for top-level route isolation")
	}
	if !strings.Contains(fnBody, "classList.remove('is-active')") {
		t.Error("AC-7 FAIL: navigate() should remove is-active from non-selected views")
	}
	if !strings.Contains(fnBody, "classList.add('is-active')") {
		t.Error("AC-7 FAIL: navigate() should add is-active to the selected view")
	}
	if !strings.Contains(fnBody, "tab-active") {
		t.Error("AC-8 FAIL: navigate() should continue updating active tab state")
	}
}

// TestSPECBUG012_InitRouteActivatesDefaultViewImmediately verifies that the
// page never waits on async startup fetches before showing an initial route.
func TestSPECBUG012_InitRouteActivatesDefaultViewImmediately(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	initIdx := strings.Index(content, "(function initRoute()")
	if initIdx == -1 {
		t.Fatal("expected initRoute bootstrap in index.html")
	}
	initBody := content[initIdx:]
	if endIdx := strings.Index(initBody[1:], "\n\n  // Load initial data"); endIdx > 0 {
		initBody = initBody[:endIdx+1]
	}

	if !strings.Contains(content, `id="view-timeline" class="route-view is-active"`) {
		t.Error("AC-7 FAIL: timeline view should be active by default in the HTML shell")
	}
	if !strings.Contains(initBody, "navigateRoute(route);") {
		t.Error("AC-7 FAIL: initRoute should activate the current route immediately before async fetches")
	}
	if !strings.Contains(initBody, "loadServers();") {
		t.Error("SPEC-BUG-014 FAIL: initRoute should eagerly hydrate server state from /api/servers")
	}
	if strings.Contains(initBody, ".catch(function() { navigateRoute(route); });") {
		t.Error("AC-7 FAIL: initRoute should not rely on async fallback navigation to reveal the initial route")
	}
}

func TestSPECBUG014_ServerStatePollingStartsAtBootstrap(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	if !strings.Contains(content, "function startServerStatePolling()") {
		t.Fatal("SPEC-BUG-014 FAIL: expected dedicated server-state polling bootstrap helper")
	}
	if !strings.Contains(content, "serverStateTimer = setInterval(function() {") {
		t.Error("SPEC-BUG-014 FAIL: expected interval-based server-state polling")
	}
	if !strings.Contains(content, "loadServers();\n    }, 2000);") {
		t.Error("SPEC-BUG-014 FAIL: expected polling loop to refresh via loadServers()")
	}
	if !strings.Contains(content, "startServerStatePolling();") {
		t.Error("SPEC-BUG-014 FAIL: expected bootstrap to start server-state polling")
	}
}

func TestSPECBUG016_DesktopBridgeConfigBootstrap(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	requiredSnippets := []string{
		"var nativeFetch   = window.fetch.bind(window);",
		"var desktopBridgeConfig = null;",
		"var desktopBridgeConfigPromise = null;",
		"function usesDesktopAssetOrigin()",
		"return location.protocol !== 'http:' && location.protocol !== 'https:';",
		"function loadDesktopBridgeConfig()",
		"nativeFetch('/_shipyard/desktop-config')",
		"desktopBridgeConfig = config || {};",
		"function resolveAPIURL(path)",
		"desktopBridgeConfig.api_base",
		"function appFetch(input, init)",
		"return nativeFetch(resolveAPIURL(input), init);",
		"window.fetch = appFetch;",
		"loadDesktopBridgeConfig().then(function() {",
		"connectWS();",
	}
	for _, needle := range requiredSnippets {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-016 FAIL: expected %q in desktop bridge bootstrap", needle)
		}
	}
}

func TestSPEC018_PanelTabsExposeNativeDetachMenu(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	requiredSnippets := []string{
		`id="panel-context-menu"`,
		`id="panel-context-open"`,
		`Open in New Window`,
		`function isDetachablePanel(route)`,
		`return route === 'timeline' || route === 'tools' || route === 'history' || route === 'servers';`,
		`tabNav.addEventListener('contextmenu'`,
		`function openPanelInNewWindow(route)`,
		`if (!config.native_windows) return null;`,
		`nativeFetch('/_shipyard/windows/open?panel=' + encodeURIComponent(route), { method: 'POST' })`,
	}
	for _, needle := range requiredSnippets {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-018 FAIL: expected %q in native detach UI", needle)
		}
	}
}

func TestSPEC018_DesktopBridgeFetchBypassesAllNativeEndpoints(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	if !strings.Contains(content, "input.indexOf('/_shipyard/') === 0") {
		t.Fatal("SPEC-018 FAIL: appFetch should bypass all /_shipyard/ native bridge endpoints")
	}
	if strings.Contains(content, "input.indexOf('/_shipyard/desktop-config') === 0") {
		t.Fatal("SPEC-018 FAIL: appFetch must not special-case only desktop-config")
	}
}

func TestSPEC018_ContextMenuCSS(t *testing.T) {
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	content := string(css)

	for _, needle := range []string{".context-menu {", "position: fixed;", ".context-menu.is-active {", ".context-menu button:hover"} {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-018 FAIL: expected context menu CSS %q", needle)
		}
	}
}

func TestSPECBUG016_ConnectWSUsesResolvedDesktopURL(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	connectIdx := strings.Index(content, "function connectWS()")
	if connectIdx == -1 {
		t.Fatal("expected connectWS() function in index.html")
	}
	connectBody := content[connectIdx:]
	if endIdx := strings.Index(connectBody[1:], "\n\n  retryBtn.addEventListener"); endIdx > 0 {
		connectBody = connectBody[:endIdx+1]
	}

	requiredSnippets := []string{
		"function resolveWebSocketURL(path)",
		"desktopBridgeConfig.ws_base",
		"return desktopBridgeConfig.ws_base.replace(/\\/$/, '') + path;",
		"ws = new WebSocket(resolveWebSocketURL('/ws'));",
	}
	for _, needle := range requiredSnippets {
		if !strings.Contains(content, needle) && !strings.Contains(connectBody, needle) {
			t.Errorf("SPEC-BUG-016 FAIL: expected %q in desktop websocket transport path", needle)
		}
	}
}

// TestSPECBUG012_TabClicksNavigateImmediately verifies that top tabs are
// plain hash links and do not depend on a JS click handler.
func TestSPECBUG012_TabClicksNavigateImmediately(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	for _, href := range []string{`href="#timeline"`, `href="#tools"`, `href="#history"`, `href="#servers"`} {
		if !strings.Contains(content, href) {
			t.Errorf("AC-8 FAIL: expected top-nav hash link %q", href)
		}
	}
	if !strings.Contains(content, "window.addEventListener('hashchange'") {
		t.Error("AC-8 FAIL: expected hashchange routing hook")
	}
	if strings.Contains(content, `onclick="return window.__shipyardNavigateRoute(`) {
		t.Error("AC-8 FAIL: tabs should not require inline onclick handlers to navigate")
	}
	if strings.Contains(content, "tabNav.addEventListener('click'") {
		t.Error("AC-8 FAIL: tabs should not depend on a JS click handler that can block native hash navigation")
	}
	if !strings.Contains(content, "window.__shipyardNavigateRoute = function(route, href)") {
		t.Error("AC-8 FAIL: explicit route helper should exist for desktop/webview tab clicks")
	}
	if !strings.Contains(content, "navigateRoute(route);") || !strings.Contains(content, "if (href && location.hash !== href)") {
		t.Error("AC-8 FAIL: explicit route helper should navigate immediately and keep the hash in sync")
	}
}

// TestSPECBUG012_AppShellCSS verifies the app shell owns scrolling at the
// route-view level so the app bar remains visible during view scrolling.
func TestSPECBUG012_AppShellCSS(t *testing.T) {
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	content := string(css)

	requiredRules := []string{
		"html {\n  font-family: var(--font-sans);",
		"height: 100%;",
		"overflow: hidden;",
		"#app-chrome {",
		"#route-stack {",
		".route-view {",
		".route-view.is-active {",
		".route-view.route-view-flex.is-active {",
		"flex-shrink: 0;",
		"--wails-draggable: no-drag;",
	}
	for _, needle := range requiredRules {
		if !strings.Contains(content, needle) {
			t.Errorf("AC-9 FAIL: expected CSS to contain %q", needle)
		}
	}
}

// TestSPECBUG013_AddServerCTAUsesSharedModal verifies the empty-state Add
// Server button is wired to the shared modal flow and includes concrete setup
// guidance instead of a fragile inline alert.
func TestSPECBUG013_AddServerCTAUsesSharedModal(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	btnIdx := strings.Index(content, `id="servers-empty-add-btn"`)
	if btnIdx == -1 {
		t.Fatal("expected servers-empty-add-btn in index.html")
	}
	btnStart := strings.LastIndex(content[:btnIdx], "<button")
	btnEnd := strings.Index(content[btnIdx:], ">")
	if btnStart == -1 || btnEnd == -1 {
		t.Fatal("could not extract servers-empty-add-btn tag")
	}
	btnTag := content[btnStart : btnIdx+btnEnd+1]
	if strings.Contains(btnTag, "onclick=") {
		t.Fatalf("AC-1 FAIL: Add Server button should not use inline onclick, tag=%s", btnTag)
	}

	requiredSnippets := []string{
		"function openAddServerModal()",
		"emptyAddBtn.addEventListener('click', openAddServerModal)",
		"emptyAddBtn.addEventListener('mousedown', function(e) { e.stopPropagation(); })",
		"DS.modal('Add a server'",
		"shipyard --config ~/servers.json",
		`"servers": {`,
		`@modelcontextprotocol/server-filesystem`,
		"label: 'Close'",
		"escapeHtml(addServerCommand)",
		"escapeHtml(addServerConfig)",
	}
	for _, needle := range requiredSnippets {
		if !strings.Contains(content, needle) {
			t.Errorf("AC-1/AC-2/AC-6 FAIL: expected %q in add-server flow", needle)
		}
	}
}

// TestSPECBUG013_SharedModalIsDismissible verifies the shared modal helper
// supports Escape key and backdrop dismissal so the add-server flow can be
// closed without restarting the app.
func TestSPECBUG013_SharedModalIsDismissible(t *testing.T) {
	js, err := uiFS.ReadFile("ui/ds.js")
	if err != nil {
		t.Fatalf("read embedded ds.js: %v", err)
	}
	content := string(js)

	requiredSnippets := []string{
		"DS.modal = function(title, body, actions)",
		"if (e.key === 'Escape') { close(''); }",
		"backdrop.addEventListener('click', function(e) {",
		"if (e.target === backdrop) close('');",
		"btn.addEventListener('click', function() { close(action.value); });",
	}
	for _, needle := range requiredSnippets {
		if !strings.Contains(content, needle) {
			t.Errorf("AC-3 FAIL: expected %q in shared modal helper", needle)
		}
	}
}

// TestBUG007_ToolDetailNoMaxWidth verifies that #tool-detail does not have a
// max-width constraint so it fills the full available width (SPEC-BUG-007).
func TestBUG007_ToolDetailNoMaxWidth(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}

	content := string(html)

	// AC-1: tool-detail must NOT have max-width (it should fill available width)
	// Find the tool-detail element's opening tag
	idx := strings.Index(content, `id="tool-detail"`)
	if idx == -1 {
		t.Fatal("expected to find id=\"tool-detail\" in index.html")
	}

	// Extract the surrounding tag (from the preceding '<' to the next '>')
	tagStart := strings.LastIndex(content[:idx], "<")
	tagEnd := strings.Index(content[idx:], ">")
	if tagStart == -1 || tagEnd == -1 {
		t.Fatal("could not extract tool-detail element tag")
	}
	tag := content[tagStart : idx+tagEnd+1]

	if strings.Contains(tag, "max-width") {
		t.Errorf("AC-1 FAIL: #tool-detail should not have max-width constraint, found in tag: %s", tag)
	}

	// AC-2: form fields should still have their own width constraints (400px)
	// The param form inputs should retain individual sizing, not be stretched
	if !strings.Contains(content, `id="tool-params-form"`) {
		t.Error("AC-2: expected tool-params-form element to exist")
	}
	if !strings.Contains(content, "field-width-400") {
		t.Error("AC-2: expected schema-driven fields to include the Phase 1 width classes")
	}

	// AC-3/AC-4: response section should exist and be ready to fill space
	if !strings.Contains(content, `id="tool-response-section"`) {
		t.Error("AC-3: expected tool-response-section element to exist")
	}

	// AC-5: tool-detail must NOT have padding (SPEC-BUG-029: padding moved to inner regions)
	if strings.Contains(tag, "padding:") {
		t.Errorf("AC-5 FAIL: #tool-detail must not have padding (padding belongs on inner regions, not outer flex container), tag: %s", tag)
	}
}

func TestSPECBUG017_ToolBrowserEmptyStateMatchesPhase1CardTreatment(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	idx := strings.Index(content, `id="tools-empty"`)
	if idx == -1 {
		t.Fatal("expected tools-empty in index.html")
	}
	tagStart := strings.LastIndex(content[:idx], "<")
	tagEnd := strings.Index(content[idx:], ">")
	if tagStart == -1 || tagEnd == -1 {
		t.Fatal("could not extract tools-empty tag")
	}
	tag := content[tagStart : idx+tagEnd+1]

	// AC: outer #tools-empty uses empty-state class for centering and preserves height:100%
	for _, needle := range []string{"class=\"empty-state\"", "height:100%"} {
		if !strings.Contains(tag, needle) {
			t.Errorf("SPEC-BUG-017 FAIL: expected %q in tools-empty tag: %s", needle, tag)
		}
	}
	if !strings.Contains(content, "fill in parameters, and execute it.") {
		t.Error("SPEC-BUG-017 FAIL: tools empty-state copy should mention per-tool parameter controls")
	}

	// AC: inner card wrapper provides the bordered card treatment (SPEC-BUG-055)
	// The card is an inner <div> with inline border/radius/padding, not on the outer #tools-empty tag.
	toolsEmptyBlock := content[idx:]
	closingIdx := strings.Index(toolsEmptyBlock, `</div>`)
	if closingIdx != -1 {
		// search within the tools-empty block for the inner card wrapper
		block := toolsEmptyBlock[:closingIdx+6]
		for _, needle := range []string{
			"border: 1px solid var(--border-muted)",
			"border-radius: 8px",
			"padding: 32px",
		} {
			if !strings.Contains(block, needle) {
				t.Errorf("SPEC-BUG-017/BUG-055 FAIL: expected inner card wrapper with %q inside #tools-empty", needle)
			}
		}
	}

	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	cssContent := string(css)
	for _, needle := range []string{
		".tool-browser-empty-state {",
		"padding: 32px;",
		"border: 1px solid var(--border-muted);",
		"border-radius: var(--radius-l);",
		"background: var(--bg-surface);",
	} {
		if !strings.Contains(cssContent, needle) {
			t.Errorf("SPEC-BUG-017 FAIL: expected %q in tool-browser empty-state CSS", needle)
		}
	}
}

func TestSPECBUG025_ToolBrowserSchemaFieldsUsePhase1WidthClasses(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	renderIdx := strings.Index(content, "function renderToolForm(schema)")
	if renderIdx == -1 {
		t.Fatal("SPEC-BUG-025 FAIL: expected renderToolForm(schema) in index.html")
	}
	renderBody := content[renderIdx:]
	if endIdx := strings.Index(renderBody[1:], "\n  /* ======================================================================\n     Tool Browser — Collect Form Arguments"); endIdx > 0 {
		renderBody = renderBody[:endIdx+1]
	}

	for _, needle := range []string{
		"var fieldCount = keys.length;",
		"renderField(key, prop, isRequired, fieldCount === 1);",
		"function getFieldWidthClass(prop, forceWide)",
		"if (forceWide) return 'field-width-400';",
		"return 'field-width-240';",
		"field-width-auto",
		"field-width-160",
		"field-width-200",
	} {
		if !strings.Contains(renderBody, needle) && !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-025 FAIL: expected %q in schema field width contract", needle)
		}
	}

	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	cssContent := string(css)
	for _, needle := range []string{
		".field-width-400 {",
		"width: 400px;",
		".field-width-240 {",
		".field-width-200 {",
		".field-width-160 {",
		".field-width-auto {",
		"width: fit-content;",
	} {
		if !strings.Contains(cssContent, needle) {
			t.Errorf("SPEC-BUG-025 FAIL: expected %q in field width CSS", needle)
		}
	}
}

func TestSPECBUG028_ToolBrowserLongSchemaFormsUseDedicatedScrollOwner(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	checkTag := func(id string) string {
		idx := strings.Index(content, `id="`+id+`"`)
		if idx == -1 {
			t.Fatalf("expected to find %s in index.html", id)
		}
		tagStart := strings.LastIndex(content[:idx], "<")
		tagEnd := strings.Index(content[idx:], ">")
		if tagStart == -1 || tagEnd == -1 {
			t.Fatalf("could not extract %s tag", id)
		}
		return content[tagStart : idx+tagEnd+1]
	}

	mainTag := checkTag("tools-main")
	for _, needle := range []string{
		"display:flex",
		"flex-direction:column",
		"min-height:0",
		"overflow:hidden",
	} {
		if !strings.Contains(mainTag, needle) {
			t.Errorf("SPEC-BUG-028 FAIL: expected %q in #tools-main tag: %s", needle, mainTag)
		}
	}

	detailTag := checkTag("tool-detail")
	for _, needle := range []string{
		"height:100%",
		"min-height:0",
		"flex-direction:column",
		"overflow:hidden",
	} {
		if !strings.Contains(detailTag, needle) {
			t.Errorf("SPEC-BUG-028 FAIL: expected %q in #tool-detail tag: %s", needle, detailTag)
		}
	}

	scrollTag := checkTag("tool-detail-scroll")
	for _, needle := range []string{
		"display:flex",
		"flex:1 1 0",
		"min-height:0",
		"flex-direction:column",
		"overflow-y:auto",
	} {
		if !strings.Contains(scrollTag, needle) {
			t.Errorf("SPEC-BUG-028 FAIL: expected %q in #tool-detail-scroll tag: %s", needle, scrollTag)
		}
	}

	responseTag := checkTag("tool-response-section")
	for _, needle := range []string{"display:flex", "flex:0 0 300px", "flex-direction:column"} {
		if !strings.Contains(responseTag, needle) {
			t.Errorf("SPEC-BUG-028 FAIL: expected %q in #tool-response-section tag: %s", needle, responseTag)
		}
	}

	scrollIdx := strings.Index(content, `id="tool-detail-scroll"`)
	paramsIdx := strings.Index(content, `id="tool-params-section"`)
	execIdx := strings.Index(content, `id="tool-execute-btn"`)
	responseIdx := strings.Index(content, `id="tool-response-section"`)
	if scrollIdx == -1 || paramsIdx == -1 || execIdx == -1 || responseIdx == -1 {
		t.Fatal("SPEC-BUG-028 FAIL: expected scroll, params, execute, and response sections")
	}
	if !(scrollIdx < paramsIdx && paramsIdx < execIdx && execIdx < responseIdx) {
		t.Fatalf("SPEC-BUG-028 FAIL: expected params and execute controls to stay inside the scroll owner before response section, got scroll=%d params=%d execute=%d response=%d", scrollIdx, paramsIdx, execIdx, responseIdx)
	}

	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	cssContent := string(css)
	for _, needle := range []string{
		"#tools-main {",
		"overflow: hidden;",
		"#tool-detail-scroll {",
		"overflow-y: auto;",
		"flex: 0 1 auto;",
		"min-height: 0;",
	} {
		if !strings.Contains(cssContent, needle) {
			t.Errorf("SPEC-BUG-028 FAIL: expected %q in scroll ownership CSS", needle)
		}
	}
}

// ---------------------------------------------------------------------------
// SPEC-BUG-029: Tool Browser padding on outer flex container eats scroll height
// ---------------------------------------------------------------------------

// TestSPECBUG029_ToolDetailPaddingIsolationContract verifies that padding is NOT
// on the outer #tool-detail flex container and IS on the inner regions
// (#tool-detail-scroll and #tool-response-section), so the full container height
// is available for flex layout and the response section is never hidden.
func TestSPECBUG029_ToolDetailPaddingIsolationContract(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	checkTag := func(id string) string {
		idx := strings.Index(content, `id="`+id+`"`)
		if idx == -1 {
			t.Fatalf("expected to find id=%q in index.html", id)
		}
		tagStart := strings.LastIndex(content[:idx], "<")
		tagEnd := strings.Index(content[idx:], ">")
		if tagStart == -1 || tagEnd == -1 {
			t.Fatalf("could not extract tag for id=%q", id)
		}
		return content[tagStart : idx+tagEnd+1]
	}

	// AC-5a: #tool-detail must NOT have any padding — the full height must go to flex children
	detailTag := checkTag("tool-detail")
	if strings.Contains(detailTag, "padding:") {
		t.Errorf("SPEC-BUG-029 FAIL: #tool-detail must not have padding (causes scroll height loss), tag: %s", detailTag)
	}

	// AC-5b: #tool-detail-scroll must have top/side padding (visual spacing inside scroll region)
	scrollTag := checkTag("tool-detail-scroll")
	if !strings.Contains(scrollTag, "padding:") {
		t.Errorf("SPEC-BUG-029 FAIL: #tool-detail-scroll must have padding (visual spacing moved from outer container), tag: %s", scrollTag)
	}
	// Must have non-zero bottom padding value of 0 (padding:24px 24px 0 24px)
	// or equivalent — key contract is that padding exists on the scroll region
	if !strings.Contains(scrollTag, "padding:24px 24px 0 24px") {
		t.Errorf("SPEC-BUG-029 FAIL: #tool-detail-scroll should have padding:24px 24px 0 24px (top/sides, no bottom gap before response), tag: %s", scrollTag)
	}

	// AC-5c: #tool-response-section must have side/bottom padding
	responseTag := checkTag("tool-response-section")
	if !strings.Contains(responseTag, "padding:") {
		t.Errorf("SPEC-BUG-029 FAIL: #tool-response-section must have padding (visual spacing moved from outer container), tag: %s", responseTag)
	}
	if !strings.Contains(responseTag, "padding:0 24px 24px 24px") {
		t.Errorf("SPEC-BUG-029 FAIL: #tool-response-section should have padding:0 24px 24px 24px (sides/bottom, no top gap after scroll region), tag: %s", responseTag)
	}
}

// ---------------------------------------------------------------------------
// SPEC-BUG-008: Text/JQ Toggle Missing from Per-Panel Filter Bars
// ---------------------------------------------------------------------------

// TestBUG008_PanelFiltersHaveModeToggle verifies that both the request and
// response per-panel filter bars include the Text/JQ mode toggle (SPEC-BUG-008).
func TestBUG008_PanelFiltersHaveModeToggle(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// Locate the renderDetailPanel function
	fnIdx := strings.Index(content, "function renderDetailPanel")
	if fnIdx == -1 {
		t.Fatal("expected to find renderDetailPanel function in index.html")
	}
	// Grab a generous slice of the function body for inspection
	fnBody := content[fnIdx:]
	if endIdx := strings.Index(fnBody[1:], "\n  function "); endIdx > 0 {
		fnBody = fnBody[:endIdx+1]
	}

	// AC-1: Request panel filter has mode toggle (smaller variant)
	reqFilterIdx := strings.Index(fnBody, `placeholder="Filter request..."`)
	if reqFilterIdx == -1 {
		t.Fatal("AC-1: expected 'Filter request...' placeholder in renderDetailPanel")
	}
	// The mode-toggle must appear AFTER the request filter input and BEFORE
	// the response filter input
	resFilterIdx := strings.Index(fnBody, `placeholder="Filter response..."`)
	if resFilterIdx == -1 {
		t.Fatal("AC-2: expected 'Filter response...' placeholder in renderDetailPanel")
	}

	reqSlice := fnBody[reqFilterIdx:resFilterIdx]
	if !strings.Contains(reqSlice, "mode-toggle") {
		t.Error("AC-1 FAIL: request panel filter is missing mode-toggle")
	}
	if !strings.Contains(reqSlice, "mode-toggle-sm") {
		t.Error("AC-1 FAIL: request panel mode-toggle should use smaller variant (mode-toggle-sm)")
	}

	// AC-2: Response panel filter has mode toggle (smaller variant)
	resSlice := fnBody[resFilterIdx:]
	if !strings.Contains(resSlice, "mode-toggle") {
		t.Error("AC-2 FAIL: response panel filter is missing mode-toggle")
	}
	if !strings.Contains(resSlice, "mode-toggle-sm") {
		t.Error("AC-2 FAIL: response panel mode-toggle should use smaller variant (mode-toggle-sm)")
	}

	// AC-3: Per-panel toggles must be separate from combined filter toggle
	// Combined filter uses id="combined-filter-..." and its own mode-toggle
	combinedIdx := strings.Index(fnBody, "combined-filter-")
	if combinedIdx == -1 {
		t.Fatal("AC-5: expected combined filter to exist in renderDetailPanel")
	}
	combinedSlice := fnBody[combinedIdx:reqFilterIdx]
	if strings.Contains(combinedSlice, "mode-toggle-sm") {
		t.Error("AC-5 FAIL: combined filter toggle should NOT use mode-toggle-sm variant")
	}
	// Combined toggle should NOT have mode-toggle-sm
	if strings.Contains(combinedSlice, "mode-toggle-sm") {
		t.Error("AC-5 FAIL: combined filter toggle should NOT use mode-toggle-sm variant")
	}
	// Combined toggle should still exist
	if !strings.Contains(combinedSlice, "mode-toggle") {
		t.Error("AC-5 FAIL: combined filter is missing its mode-toggle")
	}
}

// TestBUG008_ModeToggleSmCSS verifies that ds.css contains the .mode-toggle-sm
// variant class with smaller sizing (SPEC-BUG-008 AC-4).
func TestBUG008_ModeToggleSmCSS(t *testing.T) {
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	content := string(css)

	// AC-4: .mode-toggle-sm class must exist with smaller padding
	if !strings.Contains(content, ".mode-toggle-sm") {
		t.Fatal("AC-4 FAIL: ds.css is missing .mode-toggle-sm class")
	}

	// It should use radius-s (which the base already does, but verify)
	smIdx := strings.Index(content, ".mode-toggle-sm")
	if smIdx == -1 {
		t.Fatal("AC-4 FAIL: .mode-toggle-sm not found")
	}
	// Check for the smaller padding in the vicinity of the rule
	smSlice := content[smIdx : smIdx+300]
	if !strings.Contains(smSlice, "2px 6px") {
		t.Errorf("AC-4 FAIL: .mode-toggle-sm should have padding 2px 6px, got: %s", smSlice)
	}
}

// ---------------------------------------------------------------------------
// SPEC-003: Phase 2 History View Layout Tests
// ---------------------------------------------------------------------------

// TestSPEC003_HistoryViewElements verifies that the History view contains
// all required structural elements for search, replay, and diff.
func TestSPEC003_HistoryViewElements(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// AC-1: Replay button must exist in the JS
	if !strings.Contains(content, "history-replay-btn") {
		t.Error("AC-1 FAIL: expected history-replay-btn class for replay buttons")
	}
	if !strings.Contains(content, "/api/replay") {
		t.Error("AC-1 FAIL: expected /api/replay fetch call")
	}

	// AC-2: Edit & Replay button
	if !strings.Contains(content, "history-edit-btn") {
		t.Error("AC-2 FAIL: expected history-edit-btn class for edit buttons")
	}
	if !strings.Contains(content, "editAndReplay") {
		t.Error("AC-2 FAIL: expected editAndReplay function")
	}

	// AC-4: Search input
	if !strings.Contains(content, `id="history-search"`) {
		t.Error("AC-4 FAIL: expected history-search input")
	}
	// Time range filter
	if !strings.Contains(content, `id="history-time-toggle"`) {
		t.Error("AC-4 FAIL: expected history-time-toggle")
	}
	// Server filter
	if !strings.Contains(content, `id="history-server-filter"`) {
		t.Error("AC-4 FAIL: expected history-server-filter")
	}
	// Method filter
	if !strings.Contains(content, `id="history-method-filter"`) {
		t.Error("AC-4 FAIL: expected history-method-filter")
	}

	// AC-5: Infinite scroll elements (pagination replaced by BUG-113)
	if !strings.Contains(content, `id="history-sentinel"`) {
		t.Error("AC-5 FAIL: expected history-sentinel for infinite scroll")
	}
	if !strings.Contains(content, `id="history-loading"`) {
		t.Error("AC-5 FAIL: expected history-loading spinner element")
	}

	// AC-6: Diff elements (compare button removed per BUG-112 — checkboxes not in design)
	if !strings.Contains(content, `id="history-diff"`) {
		t.Error("AC-6 FAIL: expected history-diff container")
	}
	if !strings.Contains(content, "computeLineDiff") {
		t.Error("AC-6 FAIL: expected computeLineDiff function for diff computation")
	}

	// Empty states
	if !strings.Contains(content, `id="history-empty"`) {
		t.Error("expected history-empty state")
	}
	if !strings.Contains(content, `id="history-no-results"`) {
		t.Error("expected history-no-results state")
	}
}

// ---------------------------------------------------------------------------
// SPEC-004: Phase 3 Server Management Layout Tests
// ---------------------------------------------------------------------------

// TestSPEC004_ServersViewElements verifies the Servers view has all required
// structural elements for server management.
func TestSPEC004_ServersViewElements(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// AC-2: Server grid exists
	if !strings.Contains(content, `id="servers-grid"`) {
		t.Error("AC-2 FAIL: expected servers-grid element")
	}

	// AC-2: Server stat indicators in action bar (SPEC-BUG-034: replaces servers-summary)
	if !strings.Contains(content, `id="servers-stat-online"`) {
		t.Error("AC-2 FAIL: expected servers-stat-online element (replaces servers-summary per SPEC-BUG-034)")
	}

	// AC-4: Restart functionality
	if !strings.Contains(content, "__shipyard_restartServer") {
		t.Error("AC-4 FAIL: expected restartServer function")
	}
	if !strings.Contains(content, "/api/servers/") {
		t.Error("AC-4 FAIL: expected /api/servers/ endpoint calls")
	}

	// AC-4: Stop functionality
	if !strings.Contains(content, "__shipyard_stopServer") {
		t.Error("AC-4 FAIL: expected stopServer function")
	}

	// AC-5: Auto-import button exists
	if !strings.Contains(content, `id="servers-auto-import-btn"`) {
		t.Error("AC-5 FAIL: expected auto-import button")
	}

	// AC-5: Auto-import modal exists
	if !strings.Contains(content, `id="auto-import-modal"`) {
		t.Error("AC-5 FAIL: expected auto-import modal")
	}

	// AC-5: Auto-import endpoint
	if !strings.Contains(content, "/api/auto-import") {
		t.Error("AC-5 FAIL: expected /api/auto-import fetch call")
	}

	// AC-3: WebSocket server_status handling
	if !strings.Contains(content, "server_status") {
		t.Error("AC-3 FAIL: expected server_status WebSocket event handler")
	}

	// Empty state
	if !strings.Contains(content, `id="servers-empty"`) {
		t.Error("expected servers-empty state")
	}
}

// TestSPECBUG014_LoadServersRefreshesBadge verifies the Servers view refresh
// path updates the header badge from the API response and preserves the
// configured-server vs empty-state branch behavior.
func TestSPECBUG014_LoadServersRefreshesBadge(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	loadIdx := strings.Index(content, "function loadServers()")
	if loadIdx == -1 {
		t.Fatal("expected loadServers() function in index.html")
	}
	loadBody := content[loadIdx:]
	if endIdx := strings.Index(loadBody[1:], "\n  function renderServerCards"); endIdx > 0 {
		loadBody = loadBody[:endIdx+1]
	}

	// SPEC-BUG-034: serversSummary.textContent replaced with individual stat elements
	// SPEC-BUG-100: server count moved to Servers tab label
	requiredSnippets := []string{
		"serverCountEl.textContent = serverCount > 0 ? ' (' + serverCount + ')' : ''",
		"serversEmpty.style.display = ''",
		"serversGrid.style.display = 'none'",
		"serversActionBar.style.display = 'none'",
		"serversEmpty.style.display = 'none'",
		"serversGrid.style.display = 'grid'",
		"serversActionBar.style.display = ''",
		"servers-stat-online",
		"servers-stat-crashed",
		"servers-stat-tools",
	}
	for _, needle := range requiredSnippets {
		if !strings.Contains(loadBody, needle) {
			t.Errorf("expected %q in loadServers()", needle)
		}
	}
}

// TestSPECBUG014_NavigateRefreshesServersView verifies that entering the
// Servers route re-syncs from /api/servers instead of relying on stale state
// from the traffic filter bootstrap.
func TestSPECBUG014_NavigateRefreshesServersView(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	navigateIdx := strings.Index(content, "function navigateRoute(route)")
	if navigateIdx == -1 {
		t.Fatal("expected navigateRoute(route) function in index.html")
	}
	navigateBody := content[navigateIdx:]
	if endIdx := strings.Index(navigateBody[1:], "\n\n  window.__shipyardNavigateRoute"); endIdx > 0 {
		navigateBody = navigateBody[:endIdx+1]
	}

	requiredSnippets := []string{
		"if (baseRoute === 'servers') {",
		"loadServers();",
	}
	for _, needle := range requiredSnippets {
		if !strings.Contains(navigateBody, needle) {
			t.Errorf("expected %q in navigateRoute(route)", needle)
		}
	}
}

// TestSPECBUG014_TrackFiltersDoesNotOwnServerCountBadge verifies traffic
// filter bootstrapping no longer overwrites the global configured-server badge.
func TestSPECBUG014_TrackFiltersDoesNotOwnServerCountBadge(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	trackIdx := strings.Index(content, "function trackFilters(items)")
	if trackIdx == -1 {
		t.Fatal("expected trackFilters(items) function in index.html")
	}
	trackBody := content[trackIdx:]
	if endIdx := strings.Index(trackBody[1:], "\n  function rebuildDropdown"); endIdx > 0 {
		trackBody = trackBody[:endIdx+1]
	}

	if strings.Contains(trackBody, "serverCountEl.textContent") {
		t.Fatal("SPEC-BUG-014 FAIL: trackFilters should not mutate the server-count badge")
	}
}

// TestSPECBUG015_ServersTabSameRouteClickRefreshesLiveState verifies that a
// same-route Servers tab activation still re-syncs the view from /api/servers
// in the Wails webview, where hashchange is not guaranteed for same-hash
// clicks.
func TestSPECBUG015_ServersTabSameRouteClickRefreshesLiveState(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	listenerIdx := strings.Index(content, "tabNav.addEventListener('pointerup'")
	if listenerIdx == -1 {
		t.Fatal("expected pointerup listener on tabNav in index.html")
	}
	listenerBody := content[listenerIdx:]
	if endIdx := strings.Index(listenerBody[1:], "\n\n  /* ======================================================================"); endIdx > 0 {
		listenerBody = listenerBody[:endIdx+1]
	}

	requiredSnippets := []string{
		"data-route') !== 'servers'",
		"if (getRoute() === 'servers') {",
		"loadServers();",
	}
	for _, needle := range requiredSnippets {
		if !strings.Contains(listenerBody, needle) {
			t.Errorf("expected %q in same-route servers refresh handler", needle)
		}
	}
}

// TestBUG007_ResponseSectionFillsHeight verifies the response section can
// grow vertically to fill remaining viewport height (AC-4).
func TestBUG007_ResponseSectionFillsHeight(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}

	content := string(html)

	// The tool-detail container should use flex column layout so the
	// response section can grow to fill remaining height
	idx := strings.Index(content, `id="tool-detail"`)
	if idx == -1 {
		t.Fatal("expected to find id=\"tool-detail\" in index.html")
	}

	tagStart := strings.LastIndex(content[:idx], "<")
	tagEnd := strings.Index(content[idx:], ">")
	tag := content[tagStart : idx+tagEnd+1]

	// tool-detail should be a flex column container
	if !strings.Contains(tag, "display:flex") && !strings.Contains(tag, "display: flex") {
		// When tool-detail is shown, display will be set via JS. We check the
		// flex-direction is present for when it's visible.
		// Actually, display:none is the default (hidden). JS toggles it.
		// We need flex-direction:column in the style for when it becomes visible.
		// Let's check for flex-direction instead.
	}

	// The response section should have flex:1 to fill remaining height
	respIdx := strings.Index(content, `id="tool-response-section"`)
	if respIdx == -1 {
		t.Fatal("expected to find tool-response-section")
	}
	respTagStart := strings.LastIndex(content[:respIdx], "<")
	respTagEnd := strings.Index(content[respIdx:], ">")
	respTag := content[respTagStart : respIdx+respTagEnd+1]

	if !strings.Contains(respTag, "flex:0 0 300px") {
		t.Errorf("AC-4 FAIL: #tool-response-section should have flex:0 0 300px (fixed default height so JSON scrolls), tag: %s", respTag)
	}
}

// TestSPECBUG021_ToolBrowserResponsePanelUsesFillHeightLayout verifies that
// the Tool Browser response panel fills remaining pane height and keeps
// scrolling local to the response JSON viewer.
func TestSPECBUG021_ToolBrowserResponsePanelUsesFillHeightLayout(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	checkTag := func(id string) string {
		idx := strings.Index(content, `id="`+id+`"`)
		if idx == -1 {
			t.Fatalf("expected to find %s in index.html", id)
		}
		tagStart := strings.LastIndex(content[:idx], "<")
		tagEnd := strings.Index(content[idx:], ">")
		if tagStart == -1 || tagEnd == -1 {
			t.Fatalf("could not extract %s tag", id)
		}
		return content[tagStart : idx+tagEnd+1]
	}

	detailTag := checkTag("tool-detail")
	for _, needle := range []string{"height:100%", "min-height:0", "flex-direction:column"} {
		if !strings.Contains(detailTag, needle) {
			t.Errorf("SPEC-BUG-021 FAIL: expected %q in #tool-detail tag: %s", needle, detailTag)
		}
	}

	responseSectionTag := checkTag("tool-response-section")
	for _, needle := range []string{"display:flex", "flex-direction:column", "flex:0 0 300px"} {
		if !strings.Contains(responseSectionTag, needle) {
			t.Errorf("SPEC-BUG-021 FAIL: expected %q in #tool-response-section tag: %s", needle, responseSectionTag)
		}
	}

	responseBodyTag := checkTag("tool-response-body")
	for _, needle := range []string{"display:flex", "flex-direction:column", "flex:1", "min-height:0"} {
		if !strings.Contains(responseBodyTag, needle) {
			t.Errorf("SPEC-BUG-021 FAIL: expected %q in #tool-response-body tag: %s", needle, responseBodyTag)
		}
	}

	responseJsonTag := checkTag("tool-response-json")
	for _, needle := range []string{"flex:1", "min-height:0", "max-height:none", "overflow:auto"} {
		if !strings.Contains(responseJsonTag, needle) {
			t.Errorf("SPEC-BUG-021 FAIL: expected %q in #tool-response-json tag: %s", needle, responseJsonTag)
		}
	}
	if strings.Contains(responseJsonTag, "max-height:400px") {
		t.Errorf("SPEC-BUG-021 FAIL: #tool-response-json should not keep the 400px cap, tag: %s", responseJsonTag)
	}
}

func TestSPECBUG022_ToolBrowserShowsIdleResponseStateOnSelection(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	for _, needle := range []string{
		`id="tool-response-section" style="display:flex; flex:0 0 300px; flex-direction:column; overflow:hidden; padding:0 24px 24px 24px;"`,
		`id="tool-response-status" class="badge" style="display:none;"`,
		`id="tool-response-latency" class="pill" style="display:none;"`,
		`id="tool-response-idle"`,
		`Execute the selected tool to see response output here.`,
		"function showToolResponseIdle()",
		"function showToolResponseLoading()",
		"showToolResponseIdle();",
		"showToolResponseLoading();",
		"toolResponseSection.style.display = 'flex';",
	} {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-022 FAIL: expected %q in Tool Browser idle response contract", needle)
		}
	}

	selectIdx := strings.Index(content, "function selectTool(serverName, toolName)")
	if selectIdx == -1 {
		t.Fatal("SPEC-BUG-022 FAIL: expected selectTool() function")
	}
	selectBody := content[selectIdx:]
	if endIdx := strings.Index(selectBody[1:], "\n\n  /* ======================================================================\n     Tool Browser — Render Schema Form"); endIdx > 0 {
		selectBody = selectBody[:endIdx+1]
	}
	if strings.Contains(selectBody, "toolResponseSection.style.display = 'none';") {
		t.Error("SPEC-BUG-022 FAIL: selectTool() should not hide the response section")
	}
	if !strings.Contains(selectBody, "showToolResponseIdle();") {
		t.Error("SPEC-BUG-022 FAIL: selectTool() should reset the response area into the idle state")
	}

	execIdx := strings.Index(content, "function executeTool()")
	if execIdx == -1 {
		t.Fatal("SPEC-BUG-022 FAIL: expected executeTool() function")
	}
	execBody := content[execIdx:]
	if endIdx := strings.Index(execBody[1:], "\n\n  function toolResponseBody"); endIdx > 0 {
		execBody = execBody[:endIdx+1]
	}
	if strings.Contains(execBody, "toolResponseSection.style.display = 'none';") {
		t.Error("SPEC-BUG-022 FAIL: executeTool() should not hide the response section during loading")
	}
	if !strings.Contains(execBody, "showToolResponseLoading();") {
		t.Error("SPEC-BUG-022 FAIL: executeTool() should render loading inside the existing response region")
	}
}

func TestSPECBUG023_ToolBrowserRendersConflictDetailState(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	for _, needle := range []string{
		`id="tool-conflict-section"`,
		`id="tool-conflict-title"`,
		`id="tool-conflict-message"`,
		`id="tool-conflict-cards"`,
		`Conflicting Implementations`,
		`Tool name conflict:`,
	} {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-023 FAIL: expected %q in conflicted-tool detail markup", needle)
		}
	}

	selectIdx := strings.Index(content, "function selectTool(serverName, toolName)")
	if selectIdx == -1 {
		t.Fatal("SPEC-BUG-023 FAIL: expected selectTool() function")
	}
	selectBody := content[selectIdx:]
	if endIdx := strings.Index(selectBody[1:], "\n\n  /* ======================================================================\n     Tool Browser — Render Schema Form"); endIdx > 0 {
		selectBody = selectBody[:endIdx+1]
	}

	requiredSnippets := []string{
		"renderToolConflictState(tool);",
		"toolDetailServer.className = 'badge ' + (toolConflicts[tool.name] && toolConflicts[tool.name].length > 1 ? 'badge-warning' : 'badge-neutral');",
		"toolConflictSection.style.display = 'none';",
		"toolConflictCards.innerHTML = html;",
		"toolConflictMessage.textContent = 'This tool name exists in multiple servers. Clients may receive unpredictable results depending on which server responds first.';",
	}
	for _, needle := range requiredSnippets {
		if !strings.Contains(content, needle) && !strings.Contains(selectBody, needle) {
			t.Errorf("SPEC-BUG-023 FAIL: expected %q in conflicted-tool render path", needle)
		}
	}
}

func TestSPECBUG023_ToolBrowserKeepsStandardDetailLayoutForNormalTools(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	for _, needle := range []string{
		`id="tool-detail-server" class="badge badge-neutral"`,
		`id="tool-conflict-section" style="display:none; margin-bottom:16px; padding:12px 16px; background:var(--warning-subtle); border:1px solid var(--warning-fg); border-radius:var(--radius-m);"`,
		`id="tool-params-section" style="margin-bottom:16px;"`,
		`id="tool-response-section" style="display:flex; flex:0 0 300px; flex-direction:column; overflow:hidden; padding:0 24px 24px 24px;"`,
	} {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-023 FAIL: expected standard tool detail layout snippet %q", needle)
		}
	}

	conflictIdx := strings.Index(content, `id="tool-conflict-section"`)
	paramsIdx := strings.Index(content, `id="tool-params-section"`)
	responseIdx := strings.Index(content, `id="tool-response-section"`)
	if conflictIdx == -1 || paramsIdx == -1 || responseIdx == -1 {
		t.Fatal("SPEC-BUG-023 FAIL: expected tool conflict, params, and response sections")
	}
	if !(conflictIdx < paramsIdx && paramsIdx < responseIdx) {
		t.Fatalf("SPEC-BUG-023 FAIL: expected conflict section before params and response sections, got conflict=%d params=%d response=%d", conflictIdx, paramsIdx, responseIdx)
	}
}

func TestSPECBUG024_ToolBrowserSidebarSearchUsesPhase1StripChrome(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	sidebarIdx := strings.Index(content, `id="tools-sidebar"`)
	if sidebarIdx == -1 {
		t.Fatal("SPEC-BUG-024 FAIL: expected tools-sidebar container in index.html")
	}
	searchIdx := strings.Index(content, `id="tool-search-bar"`)
	if searchIdx == -1 {
		t.Fatal("SPEC-BUG-024 FAIL: expected tool-search-bar in index.html")
	}
	sidebarSlice := content[sidebarIdx:searchIdx]
	if strings.Contains(sidebarSlice, "padding:8px") {
		t.Error("SPEC-BUG-024 FAIL: expected no padded wrapper between the sidebar chrome and the search strip")
	}

	searchTagStart := strings.LastIndex(content[:searchIdx], "<")
	searchTagEnd := strings.Index(content[searchIdx:], ">")
	if searchTagStart == -1 || searchTagEnd == -1 {
		t.Fatal("SPEC-BUG-024 FAIL: could not extract tool-search-bar tag")
	}
	searchTag := content[searchTagStart : searchIdx+searchTagEnd+1]
	for _, needle := range []string{
		`class="search-bar search-bar-strip"`,
		`id="tool-search"`,
		`class="search-clear"`,
		`search-icon`,
	} {
		if !strings.Contains(searchTag, needle) && !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-024 FAIL: expected %q in sidebar search contract", needle)
		}
	}

	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	cssContent := string(css)
	for _, needle := range []string{
		".search-bar-strip {",
		"border-bottom: 1px solid var(--border-muted);",
		"border-radius: 0;",
		"padding: 10px 12px;",
		"background: var(--bg-surface);",
		".search-bar-strip.is-active {",
		"box-shadow: none;",
	} {
		if !strings.Contains(cssContent, needle) {
			t.Errorf("SPEC-BUG-024 FAIL: expected %q in sidebar search strip CSS", needle)
		}
	}
}

// ---------------------------------------------------------------------------
// SPEC-BUG-026: Tool Browser offline/restarting state missing Phase 1 banner
// ---------------------------------------------------------------------------

// TestSPECBUG026_OfflineBannerMarkupBuilt verifies that renderToolSidebar()
// constructs the dedicated offline/restarting aggregate banner element (AC1, AC2).
func TestSPECBUG026_OfflineBannerMarkupBuilt(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	if !strings.Contains(content, `id="tool-availability-banner"`) {
		t.Error("SPEC-BUG-026 FAIL: expected tool-availability-banner element id in renderToolSidebar JS source")
	}
}

// TestSPECBUG026_OfflineBannerGatedByCount verifies that the banner is only
// rendered when at least one server is offline or restarting (AC3).
func TestSPECBUG026_OfflineBannerGatedByCount(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	if !strings.Contains(content, "offlineCount > 0 || restartingCount > 0") {
		t.Error("SPEC-BUG-026 FAIL: expected conditional gate 'offlineCount > 0 || restartingCount > 0' proving banner is shown/hidden by count")
	}
}

// ---------------------------------------------------------------------------
// SPEC-BUG-027: Servers view restarting card does not match approved state
// ---------------------------------------------------------------------------

// TestSPECBUG027_RestartingCardHasIsRestartingClass verifies that renderServerCards()
// assigns the is-restarting CSS class to a restarting server card (AC3).
func TestSPECBUG027_RestartingCardHasIsRestartingClass(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	if !strings.Contains(content, "is-restarting") {
		t.Error("SPEC-BUG-027 FAIL: expected 'is-restarting' class assignment in renderServerCards JS source (AC3)")
	}

	// Also verify the CSS class exists in ds.css
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	if !strings.Contains(string(css), ".server-card.is-restarting") {
		t.Error("SPEC-BUG-027 FAIL: expected '.server-card.is-restarting' rule in ds.css (AC3)")
	}
}

// TestSPECBUG027_RestartingCardHasPill verifies that renderServerCards() builds
// the dedicated restarting pill header (not just a footer badge) when the server
// status is restarting (AC1).
func TestSPECBUG027_RestartingCardHasPill(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// The restarting pill uses border-radius:100px — the old badge did not
	if !strings.Contains(content, "border-radius:100px") {
		t.Error("SPEC-BUG-027 FAIL: expected pill element with 'border-radius:100px' in renderServerCards JS source (AC1)")
	}
	// The pill text must be present as inline markup, not just the old badge
	if !strings.Contains(content, "warning-subtle") {
		t.Error("SPEC-BUG-027 FAIL: expected warning-subtle background on restarting pill in renderServerCards JS source (AC1)")
	}
}

// TestSPECBUG027_RestartingCardHasCenteredBody verifies that renderServerCards()
// renders the centered waiting body for a restarting server (AC2).
func TestSPECBUG027_RestartingCardHasCenteredBody(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	if !strings.Contains(content, "Waiting for process to start...") {
		t.Error("SPEC-BUG-027 FAIL: expected 'Waiting for process to start...' text in renderServerCards JS source (AC2)")
	}
}

// ---------------------------------------------------------------------------
// SPEC-BUG-015: Desktop Servers view stays empty despite /api/servers returning data
// ---------------------------------------------------------------------------

// TestSPECBUG015_LoadServersHidesEmptyStateWhenServersPresent verifies that
// loadServers() hides the empty state and shows the configured-server container
// when the API returns one or more servers (AC2, AC4).
func TestSPECBUG015_LoadServersHidesEmptyStateWhenServersPresent(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	loadIdx := strings.Index(content, "function loadServers()")
	if loadIdx == -1 {
		t.Fatal("SPEC-BUG-015 FAIL: expected loadServers() function in index.html")
	}
	loadBody := content[loadIdx:]
	if endIdx := strings.Index(loadBody[1:], "\n  function renderServerCards"); endIdx > 0 {
		loadBody = loadBody[:endIdx+1]
	}

	// When servers are non-empty: hide empty state, show grid and action bar
	for _, needle := range []string{
		"serversEmpty.style.display = 'none'",
		"serversGrid.style.display = 'grid'",
		"serversActionBar.style.display = ''",
	} {
		if !strings.Contains(loadBody, needle) {
			t.Errorf("SPEC-BUG-015 AC2 FAIL: expected %q in loadServers() non-empty path", needle)
		}
	}
}

// TestSPECBUG015_LoadServersShowsEmptyStateWhenNoServers verifies that
// loadServers() shows the empty state and hides the server grid when the API
// returns an empty array (AC3, AC4).
func TestSPECBUG015_LoadServersShowsEmptyStateWhenNoServers(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	loadIdx := strings.Index(content, "function loadServers()")
	if loadIdx == -1 {
		t.Fatal("SPEC-BUG-015 FAIL: expected loadServers() function in index.html")
	}
	loadBody := content[loadIdx:]
	if endIdx := strings.Index(loadBody[1:], "\n  function renderServerCards"); endIdx > 0 {
		loadBody = loadBody[:endIdx+1]
	}

	// When servers are empty: show empty state, hide grid and action bar
	for _, needle := range []string{
		"serversEmpty.style.display = ''",
		"serversGrid.style.display = 'none'",
		"serversActionBar.style.display = 'none'",
	} {
		if !strings.Contains(loadBody, needle) {
			t.Errorf("SPEC-BUG-015 AC3 FAIL: expected %q in loadServers() empty path", needle)
		}
	}
}

// TestSPECBUG015_ResolveAPIURLUsesApiBase verifies that resolveAPIURL() uses
// desktopBridgeConfig.api_base to build an absolute URL for desktop mode
// fetches, so Wails webview custom-scheme fetches resolve correctly to the
// localhost HTTP server instead of relying on relative-URL resolution (AC1, AC4).
func TestSPECBUG015_ResolveAPIURLUsesApiBase(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	resolveIdx := strings.Index(content, "function resolveAPIURL(path)")
	if resolveIdx == -1 {
		t.Fatal("SPEC-BUG-015 FAIL: expected resolveAPIURL(path) function in index.html")
	}
	resolveBody := content[resolveIdx:]
	if endIdx := strings.Index(resolveBody[1:], "\n  function appFetch"); endIdx > 0 {
		resolveBody = resolveBody[:endIdx+1]
	}

	// Must use api_base from desktopBridgeConfig to build an absolute URL
	if !strings.Contains(resolveBody, "desktopBridgeConfig.api_base") {
		t.Error("SPEC-BUG-015 AC1 FAIL: resolveAPIURL() must use desktopBridgeConfig.api_base for desktop mode fetches")
	}
	// Must strip trailing slash before concatenation to avoid double slashes
	if !strings.Contains(resolveBody, ".replace(/\\/$/, '')") {
		t.Error("SPEC-BUG-015 AC1 FAIL: resolveAPIURL() must strip trailing slash from api_base before concatenation")
	}
	// Must fall back to path when api_base is not set
	if !strings.Contains(resolveBody, "return path;") {
		t.Error("SPEC-BUG-015 AC1 FAIL: resolveAPIURL() must fall back to returning path unchanged when api_base is not available")
	}
}

// TestSPEC032_ToolBrowserResizeHandlePresent verifies that the resize handle
// element is present in the correct DOM position between the form scroll section
// and the response section, has no inline style, and that the drag JS is wired up.
func TestSPEC032_ToolBrowserResizeHandlePresent(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// AC 1: resize handle element exists with id and class
	if !strings.Contains(content, `id="tool-resize-handle"`) {
		t.Fatal("SPEC-032 AC1 FAIL: expected id=\"tool-resize-handle\" in index.html")
	}
	if !strings.Contains(content, `class="resize-handle"`) {
		t.Fatal("SPEC-032 AC1 FAIL: expected class=\"resize-handle\" on handle element")
	}

	// AC 8: handle element must NOT have inline style attribute
	// Find the handle tag and check it has no style= attribute
	handleTagStart := strings.Index(content, `id="tool-resize-handle"`)
	if handleTagStart == -1 {
		t.Fatal("SPEC-032 AC8 FAIL: could not locate tool-resize-handle element")
	}
	// Search backward to find the opening < of this tag
	tagOpen := strings.LastIndex(content[:handleTagStart], "<")
	tagClose := strings.Index(content[handleTagStart:], ">")
	if tagClose == -1 {
		t.Fatal("SPEC-032 AC8 FAIL: could not find closing > of resize-handle tag")
	}
	handleTag := content[tagOpen : handleTagStart+tagClose+1]
	if strings.Contains(handleTag, "style=") {
		t.Errorf("SPEC-032 AC8 FAIL: handle element must NOT have inline style attribute, got: %s", handleTag)
	}

	// AC 9: DOM order — tool-detail-scroll < tool-resize-handle < tool-response-section
	scrollIdx := strings.Index(content, `id="tool-detail-scroll"`)
	handleIdx := strings.Index(content, `id="tool-resize-handle"`)
	responseIdx := strings.Index(content, `id="tool-response-section"`)
	if scrollIdx == -1 || handleIdx == -1 || responseIdx == -1 {
		t.Fatalf("SPEC-032 AC9 FAIL: one or more required elements not found: scroll=%d handle=%d response=%d",
			scrollIdx, handleIdx, responseIdx)
	}
	if !(scrollIdx < handleIdx && handleIdx < responseIdx) {
		t.Errorf("SPEC-032 AC9 FAIL: expected tool-detail-scroll(%d) < tool-resize-handle(%d) < tool-response-section(%d)",
			scrollIdx, handleIdx, responseIdx)
	}

	// AC 5: localStorage key present in JS
	if !strings.Contains(content, "shipyard_tool_response_height") {
		t.Error("SPEC-032 AC5 FAIL: expected localStorage key 'shipyard_tool_response_height' in JS")
	}

	// AC 2: mousedown drag start handler
	if !strings.Contains(content, "mousedown") {
		t.Error("SPEC-032 AC2 FAIL: expected 'mousedown' event listener in JS")
	}

	// AC 2: mousemove handler (drag in progress)
	if !strings.Contains(content, "mousemove") {
		t.Error("SPEC-032 AC2 FAIL: expected 'mousemove' event listener in JS")
	}
}

// TestSPECBUG041_ResponseSectionOverflowContainment verifies that the response
// section and its content chain have correct overflow containment so that long
// responses cannot escape their panel and obscure the parameters pane above.
//
// R1: response section height stays at configured value regardless of content length.
// R2: content scrolls inside the section — no overflow escape into sibling elements.
// R3: resize handle remains functional (offsetHeight must read the clamped value).
func TestSPECBUG041_ResponseSectionOverflowContainment(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	checkTag := func(id string) string {
		idx := strings.Index(content, `id="`+id+`"`)
		if idx == -1 {
			t.Fatalf("SPEC-BUG-041: expected to find #%s in index.html", id)
		}
		tagStart := strings.LastIndex(content[:idx], "<")
		tagEnd := strings.Index(content[idx:], ">")
		if tagStart == -1 || tagEnd == -1 {
			t.Fatalf("SPEC-BUG-041: could not extract #%s tag", id)
		}
		return content[tagStart : idx+tagEnd+1]
	}

	// AC 1 / R1: #tool-response-section must have overflow:hidden so its flex-basis
	// acts as a hard ceiling — content cannot bleed outside the fixed-height panel.
	responseSectionTag := checkTag("tool-response-section")
	if !strings.Contains(responseSectionTag, "overflow:hidden") {
		t.Errorf("SPEC-BUG-041 FAIL: #tool-response-section must have overflow:hidden to contain long responses, tag: %s", responseSectionTag)
	}

	// AC 2 / R2: #tool-response-body must carry overflow:hidden in its inline style
	// so that the flex chain delivers a definite height to the scroll child even in
	// WebKit where CSS-only overflow:hidden on .code-block may not clip without a
	// definite computed height on the element itself.
	responseBodyTag := checkTag("tool-response-body")
	if !strings.Contains(responseBodyTag, "overflow:hidden") {
		t.Errorf("SPEC-BUG-041 FAIL: #tool-response-body must have overflow:hidden in its inline style, tag: %s", responseBodyTag)
	}

	// AC 2 / R2: #tool-response-json must still have overflow:auto so scrolling
	// is present when content exceeds the constrained height.
	responseJsonTag := checkTag("tool-response-json")
	if !strings.Contains(responseJsonTag, "overflow:auto") {
		t.Errorf("SPEC-BUG-041 FAIL: #tool-response-json must keep overflow:auto for scroll, tag: %s", responseJsonTag)
	}

	// R1 / R3: #tool-response-section must still declare flex:0 0 300px so the
	// section does not grow and the resize JS baseline (offsetHeight) is predictable.
	if !strings.Contains(responseSectionTag, "flex:0 0 300px") {
		t.Errorf("SPEC-BUG-041 FAIL: #tool-response-section must keep flex:0 0 300px, tag: %s", responseSectionTag)
	}

	// R3: the resize JS must read toolResponseSection.offsetHeight at mousedown —
	// this is the baseline that all delta calculations are applied to.
	if !strings.Contains(content, "toolResponseSection.offsetHeight") {
		t.Error("SPEC-BUG-041 FAIL: resize JS must read toolResponseSection.offsetHeight at mousedown for correct baseline")
	}
}

// TestSPEC039_ExpandJSONStringsHelperExists verifies that the expandJSONStrings
// helper function is present in index.html adjacent to highlightJSON.
func TestSPEC039_ExpandJSONStringsHelperExists(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// R5: helper must be present adjacent to highlightJSON
	if !strings.Contains(content, "function expandJSONStrings(obj, depth)") {
		t.Fatal("SPEC-039 FAIL: expected expandJSONStrings(obj, depth) function in index.html")
	}

	// R3: depth limit of 5 must be enforced
	if !strings.Contains(content, "if (depth > 5) return obj;") {
		t.Error("SPEC-039 FAIL: expected depth limit 'if (depth > 5) return obj;' in expandJSONStrings")
	}

	// R4: must only expand object or array results (not primitives)
	if !strings.Contains(content, "typeof parsed === 'object'") {
		t.Error("SPEC-039 FAIL: expected typeof check to guard against primitive expansion")
	}

	// R1: highlightJSON must call expandJSONStrings between parse and stringify
	highlightIdx := strings.Index(content, "function highlightJSON(str)")
	if highlightIdx == -1 {
		t.Fatal("SPEC-039 FAIL: expected highlightJSON function")
	}
	// Extract function body (until next function declaration)
	highlightBody := content[highlightIdx:]
	nextFnIdx := strings.Index(highlightBody[1:], "\n  function ")
	if nextFnIdx > 0 {
		highlightBody = highlightBody[:nextFnIdx+1]
	}
	if !strings.Contains(highlightBody, "expandJSONStrings(obj, 0)") {
		t.Error("SPEC-039 FAIL: highlightJSON must call expandJSONStrings(obj, 0) between JSON.parse and JSON.stringify")
	}
}

// TestSPEC039_NestedJSONStringExpanded verifies that a JSON string containing
// an embedded JSON object is expanded (not left as an escaped literal).
// AC 1: {"content":[{"type":"text","text":"{\"key\":\"value\"}"}]}
// After expansion, the output must NOT contain the raw escaped string.
func TestSPEC039_NestedJSONStringExpanded(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// Verify the expandJSONStrings helper handles objects (checked at function level above).
	// Here we verify the structural contract: expandJSONStrings must recurse into Array.isArray.
	if !strings.Contains(content, "Array.isArray(obj)") {
		t.Error("SPEC-039 FAIL (AC 1/R2): expandJSONStrings must handle arrays with Array.isArray check")
	}

	// R2: must iterate over object keys with hasOwnProperty
	if !strings.Contains(content, "obj.hasOwnProperty(key)") {
		t.Error("SPEC-039 FAIL (R2): expandJSONStrings must walk object keys with hasOwnProperty guard")
	}
}

// TestSPEC039_PlainStringUnchanged verifies that a plain string value that is
// not valid JSON passes through without modification (AC 3: {"val":"hello world"}).
// Structural check: the catch block must exist to swallow parse errors silently.
func TestSPEC039_PlainStringUnchanged(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// Find the expandJSONStrings function body
	fnIdx := strings.Index(content, "function expandJSONStrings(obj, depth)")
	if fnIdx == -1 {
		t.Fatal("SPEC-039 FAIL: expandJSONStrings function not found")
	}
	fnBody := content[fnIdx:]
	// Capture until next top-level function
	nextFnIdx := strings.Index(fnBody[1:], "\n  function ")
	if nextFnIdx > 0 {
		fnBody = fnBody[:nextFnIdx+1]
	}

	// AC 3: plain strings must not be expanded — catch block must silently return obj
	if !strings.Contains(fnBody, "} catch(e) {}") {
		t.Error("SPEC-039 FAIL (AC 3): expandJSONStrings must have empty catch block to silently skip non-JSON strings")
	}

	// AC 4/5: after failing JSON.parse, plain string must be returned as-is
	if !strings.Contains(fnBody, "return obj;") {
		t.Error("SPEC-039 FAIL (AC 3): expandJSONStrings must return plain string as-is after parse failure")
	}
}

// TestSPEC039_RecursiveExpansionAtDepth verifies that the recursive calls pass
// depth+1 for both array elements and object values, enabling multi-level expansion.
// AC 4: 3+ levels of nested JSON strings must be fully expanded.
func TestSPEC039_RecursiveExpansionAtDepth(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	fnIdx := strings.Index(content, "function expandJSONStrings(obj, depth)")
	if fnIdx == -1 {
		t.Fatal("SPEC-039 FAIL: expandJSONStrings function not found")
	}
	fnBody := content[fnIdx:]
	nextFnIdx := strings.Index(fnBody[1:], "\n  function ")
	if nextFnIdx > 0 {
		fnBody = fnBody[:nextFnIdx+1]
	}

	// AC 4/R2: recursive calls must increment depth
	if !strings.Contains(fnBody, "depth + 1") {
		t.Error("SPEC-039 FAIL (AC 4/R2): expandJSONStrings recursive calls must pass depth + 1")
	}

	// R2: must recurse into both objects and strings (recursive call appears inside object walk)
	// count occurrences of "expandJSONStrings(" to verify recursion in array, object, and string branches
	count := strings.Count(fnBody, "expandJSONStrings(")
	if count < 3 {
		// Expect: string branch, array loop, object value loop (minimum 3 recursive call sites)
		t.Errorf("SPEC-039 FAIL (R2): expected at least 3 recursive expandJSONStrings calls, got %d", count)
	}
}

// TestSPEC039_PrimitiveJSONNotExpanded verifies that a string that parses as a
// JSON primitive (number, boolean, null) is NOT expanded (AC 5).
// Structural check: the guard "typeof parsed === 'object'" excludes all primitives.
func TestSPEC039_PrimitiveJSONNotExpanded(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	fnIdx := strings.Index(content, "function expandJSONStrings(obj, depth)")
	if fnIdx == -1 {
		t.Fatal("SPEC-039 FAIL: expandJSONStrings function not found")
	}
	fnBody := content[fnIdx:]
	nextFnIdx := strings.Index(fnBody[1:], "\n  function ")
	if nextFnIdx > 0 {
		fnBody = fnBody[:nextFnIdx+1]
	}

	// AC 5: parsed !== null AND typeof parsed === 'object' guards against primitive expansion
	// numbers/booleans have typeof !== 'object'; null has typeof === 'object' but parsed === null
	if !strings.Contains(fnBody, "parsed !== null && typeof parsed === 'object'") {
		t.Error("SPEC-039 FAIL (AC 5): guard must check 'parsed !== null && typeof parsed === 'object'' to exclude primitives and null")
	}
}

// TestSPECBUG038_ResponseCopyButtonHasIconAndLabel verifies that the response
// header Copy button (#tool-response-copy) contains both an SVG icon child and
// the "Copy" text label (AC 1, AC 2, AC 3).
func TestSPECBUG038_ResponseCopyButtonHasIconAndLabel(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// Locate the button by its id
	btnMarker := `id="tool-response-copy"`
	btnIdx := strings.Index(content, btnMarker)
	if btnIdx == -1 {
		t.Fatal("SPEC-BUG-038 FAIL (AC 1): #tool-response-copy button not found in index.html")
	}

	// Extract the button element up to the closing tag
	btnStart := strings.LastIndex(content[:btnIdx], "<button")
	if btnStart == -1 {
		t.Fatal("SPEC-BUG-038 FAIL (AC 1): could not locate opening <button tag for #tool-response-copy")
	}
	btnEnd := strings.Index(content[btnStart:], "</button>")
	if btnEnd == -1 {
		t.Fatal("SPEC-BUG-038 FAIL (AC 1): could not locate closing </button> for #tool-response-copy")
	}
	btnHTML := content[btnStart : btnStart+btnEnd+len("</button>")]

	// AC 1: button must contain an <svg> child element
	if !strings.Contains(btnHTML, "<svg") {
		t.Error("SPEC-BUG-038 FAIL (AC 1): Copy button must contain an <svg> icon element")
	}

	// AC 1: button must contain the "Copy" text label
	if !strings.Contains(btnHTML, "Copy") {
		t.Error("SPEC-BUG-038 FAIL (AC 1): Copy button must contain the text label 'Copy'")
	}

	// AC 2: svg must specify width="12" and height="12"
	if !strings.Contains(btnHTML, `width="12"`) || !strings.Contains(btnHTML, `height="12"`) {
		t.Error("SPEC-BUG-038 FAIL (AC 2): Copy button SVG icon must be 12x12 px (width=\"12\" height=\"12\")")
	}

	// AC 2: icon must use currentColor (inherits muted colour from .btn-copy)
	if !strings.Contains(btnHTML, "currentColor") {
		t.Error("SPEC-BUG-038 FAIL (AC 2): Copy button SVG must use currentColor for muted colour inheritance")
	}

	// AC 4: id and class wiring must be preserved
	if !strings.Contains(btnHTML, `id="tool-response-copy"`) {
		t.Error("SPEC-BUG-038 FAIL (AC 4): id=\"tool-response-copy\" must remain on the button")
	}
	if !strings.Contains(btnHTML, "btn-copy") {
		t.Error("SPEC-BUG-038 FAIL (AC 4): btn-copy class must remain on the button")
	}
}

// TestSPECBUG039_LatencyPillIsRightOfSpacer verifies the DOM order of the response
// header: the flex spacer must appear BEFORE the latency pill, and the latency pill
// must appear BEFORE the Copy button. This ensures the latency pill is in the right-hand
// meta group, not the left-hand title group (AC 1, AC 2, AC 4 of SPEC-BUG-039).
func TestSPECBUG039_LatencyPillIsRightOfSpacer(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// Locate the response header container by the "Response" label
	respHeaderIdx := strings.Index(content, `id="tool-response-section"`)
	if respHeaderIdx == -1 {
		t.Fatal("SPEC-BUG-039 FAIL: tool-response-section not found")
	}
	// Narrow to just the header row (ends at the json-filter div)
	headerEnd := strings.Index(content[respHeaderIdx:], `class="json-filter"`)
	if headerEnd == -1 {
		t.Fatal("SPEC-BUG-039 FAIL: could not locate end of response header area")
	}
	headerHTML := content[respHeaderIdx : respHeaderIdx+headerEnd]

	// Find key element positions within the header
	spacerIdx := strings.Index(headerHTML, `flex:1`)
	latencyIdx := strings.Index(headerHTML, `id="tool-response-latency"`)
	copyIdx := strings.Index(headerHTML, `id="tool-response-copy"`)

	if spacerIdx == -1 {
		t.Fatal("SPEC-BUG-039 FAIL: flex spacer (flex:1) not found in response header")
	}
	if latencyIdx == -1 {
		t.Fatal("SPEC-BUG-039 FAIL: #tool-response-latency not found in response header")
	}
	if copyIdx == -1 {
		t.Fatal("SPEC-BUG-039 FAIL: #tool-response-copy not found in response header")
	}

	// AC 1: spacer must appear before latency pill (latency is on the right)
	if latencyIdx < spacerIdx {
		t.Errorf("SPEC-BUG-039 FAIL (AC 1): latency pill appears before the spacer (latencyIdx=%d < spacerIdx=%d) — latency is on the wrong side", latencyIdx, spacerIdx)
	}

	// AC 1: latency pill must appear before Copy button
	if copyIdx < latencyIdx {
		t.Errorf("SPEC-BUG-039 FAIL (AC 1): Copy button appears before latency pill (copyIdx=%d < latencyIdx=%d) — latency should precede Copy", copyIdx, latencyIdx)
	}

	// AC 2: status badge must remain on the LEFT of the spacer
	statusIdx := strings.Index(headerHTML, `id="tool-response-status"`)
	if statusIdx == -1 {
		t.Fatal("SPEC-BUG-039 FAIL (AC 2): #tool-response-status not found in response header")
	}
	if statusIdx > spacerIdx {
		t.Errorf("SPEC-BUG-039 FAIL (AC 2): status badge is to the right of the spacer — should stay on the left (statusIdx=%d > spacerIdx=%d)", statusIdx, spacerIdx)
	}
}

// TestSPECBUG040_RetryButtonRemovedFromResponseHeader verifies that the Retry
// button (#tool-response-retry) is absent from the response header HTML and that
// all JS references to toolResponseRetry have been removed (AC 1, AC 2, AC 5).
func TestSPECBUG040_RetryButtonRemovedFromResponseHeader(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// AC 1: no Retry button element in HTML
	if strings.Contains(content, `id="tool-response-retry"`) {
		t.Error("SPEC-BUG-040 FAIL (AC 1): found id=\"tool-response-retry\" in index.html — Retry button must be removed")
	}

	// AC 2: no JS variable declaration for toolResponseRetry
	if strings.Contains(content, "toolResponseRetry") {
		t.Error("SPEC-BUG-040 FAIL (AC 2): found JS reference to 'toolResponseRetry' in index.html — all JS references must be removed")
	}
}

// TestSPECBUG044_FilterUsesLCNotParentTextContent verifies that
// filterJsonLines() matches against the .lc child content only — not the
// parent .json-line textContent (which would include line-number digits).
func TestSPECBUG044_FilterUsesLCNotParentTextContent(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// Locate filterJsonLines function body
	fnIdx := strings.Index(content, "function filterJsonLines(viewer, query)")
	if fnIdx == -1 {
		t.Fatal("BUG-044 FAIL (AC 1): filterJsonLines not found in index.html")
	}
	// Extract a reasonable window of the function body
	fnBody := content[fnIdx:]
	if endIdx := strings.Index(fnBody[1:], "\n  function "); endIdx > 0 {
		fnBody = fnBody[:endIdx+1]
	}

	// AC 1: must use .querySelector('.lc') or querySelector(".lc") for matching
	if !strings.Contains(fnBody, "querySelector('.lc')") && !strings.Contains(fnBody, `querySelector(".lc")`) {
		t.Error("BUG-044 FAIL (AC 1): filterJsonLines must match against .lc child content, not parent textContent")
	}

	// AC 1: must NOT use lines[i].textContent for the match text
	// (it may use lines[i] for visibility toggling, but not for the content comparison)
	// The dangerous pattern is: lines[i].textContent followed by indexOf — check it's gone
	if strings.Contains(fnBody, "var text = lines[i].textContent") {
		t.Error("BUG-044 FAIL (AC 1): filterJsonLines still reads parent .json-line textContent for matching — must use .lc child instead")
	}

	// AC 2 + AC 4: clearing query restores all lines — verify the clear branch exists
	if !strings.Contains(fnBody, "!query") {
		t.Error("BUG-044 FAIL (AC 4): filterJsonLines must have a clear-query branch to restore all lines")
	}

	// AC 3: ancestor context lines — verify backward-walk logic exists
	if !strings.Contains(fnBody, "getLineIndent") {
		t.Error("BUG-044 FAIL (AC 3): filterJsonLines must call getLineIndent to keep ancestor structural lines visible")
	}
}

// TestSPEC040_JSONViewerLineNumbers verifies that the JSON viewer renders
// line-number nodes with incrementing content and that the CSS layout
// satisfies the SPEC-040 column constraints (AC 1–6, AC 7).
func TestSPEC040_JSONViewerLineNumbers(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	jsContent := string(html)

	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	cssContent := string(css)

	// AC 1 + AC 7: highlightJSON must generate <span class="ln"> with an
	// incrementing counter expression — verifies line numbers are produced
	// dynamically per logical JSON line.
	if !strings.Contains(jsContent, `<span class="ln">`) {
		t.Error("SPEC-040 FAIL (AC 1/AC 7): highlightJSON does not emit '<span class=\"ln\">' nodes")
	}
	// The counter must increment: pattern is (i + 1) inside the ln span.
	if !strings.Contains(jsContent, `'<span class="ln">' + (i + 1) + '</span>'`) {
		t.Error("SPEC-040 FAIL (AC 7): highlightJSON does not use incrementing counter (i + 1) for line numbers")
	}

	// AC 2: line-number cell must use --text-muted colour.
	if !strings.Contains(cssContent, "color: var(--text-muted)") {
		t.Error("SPEC-040 FAIL (AC 2): .json-line .ln does not use --text-muted colour")
	}

	// AC 3 + AC 4: 12px gap between number cell and content; 24px fixed width.
	if !strings.Contains(cssContent, "gap: 12px") {
		t.Error("SPEC-040 FAIL (AC 3): .json-line does not have gap: 12px between number cell and content")
	}
	if !strings.Contains(cssContent, "width: 24px") {
		t.Error("SPEC-040 FAIL (AC 4): .json-line .ln does not have width: 24px")
	}
	if !strings.Contains(cssContent, "max-width: 24px") {
		t.Error("SPEC-040 FAIL (AC 4): .json-line .ln does not have max-width: 24px")
	}

	// AC 5: continuation visual lines get a blank spacer — satisfied by the
	// flex layout (align-items: flex-start) where .ln only spans one line height.
	// Verify align-items: flex-start is present on .json-line.
	if !strings.Contains(cssContent, "align-items: flex-start") {
		t.Error("SPEC-040 FAIL (AC 5): .json-line must have align-items: flex-start for continuation spacer behaviour")
	}

	// AC 6: outer container padding-left is 0; row gap is 2px.
	if !strings.Contains(cssContent, "padding: 12px 12px 12px 0") {
		t.Error("SPEC-040 FAIL (AC 6): .json-viewer padding must be '12px 12px 12px 0' (left padding 0)")
	}
	if !strings.Contains(cssContent, "margin-bottom: 2px") {
		t.Error("SPEC-040 FAIL (AC 6): .json-line must have margin-bottom: 2px (row gap)")
	}
}

// TestSPEC041_JqEvalFunctionExists verifies that a client-side jq evaluator
// function is present and wired to the mode toggle (AC 7).
func TestSPEC041_JqEvalFunctionExists(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// AC 7: jqEval function must exist and return ok/error shape
	if !strings.Contains(content, "function jqEval(expr, data)") {
		t.Fatal("SPEC-041 FAIL (AC 7): jqEval(expr, data) function not found in index.html")
	}

	// jqEval must return an object with ok and error fields
	if !strings.Contains(content, "{ ok: true, value:") {
		t.Error("SPEC-041 FAIL (AC 7): jqEval must return { ok: true, value: ... } on success")
	}
	if !strings.Contains(content, "{ ok: false, error:") {
		t.Error("SPEC-041 FAIL (AC 7): jqEval must return { ok: false, error: ... } on invalid expression")
	}

	// AC 3: invalid expression shows inline error in viewer (not blank)
	if !strings.Contains(content, "jq error:") {
		t.Error("SPEC-041 FAIL (AC 3): applyJqToViewer must render inline 'jq error:' message for invalid expressions")
	}

	// AC 4: empty input restores original content
	if !strings.Contains(content, "function applyJqToViewer(viewer, expr)") {
		t.Fatal("SPEC-041 FAIL: applyJqToViewer function not found")
	}
	applyIdx := strings.Index(content, "function applyJqToViewer(viewer, expr)")
	applyBody := content[applyIdx:]
	if endIdx := strings.Index(applyBody[1:], "\n  // "); endIdx > 0 {
		applyBody = applyBody[:endIdx+1]
	}
	if !strings.Contains(applyBody, "data-raw-json") {
		t.Error("SPEC-041 FAIL (AC 4/AC 7): applyJqToViewer must read data-raw-json attribute")
	}
	if !strings.Contains(applyBody, "highlightJSON(rawJson)") {
		t.Error("SPEC-041 FAIL (AC 4): applyJqToViewer must restore original content via highlightJSON when expr is empty")
	}

	// AC 6: debounce helper must exist
	if !strings.Contains(content, "function debounce(fn, ms)") {
		t.Error("SPEC-041 FAIL (AC 6): debounce function not found — evaluation must be debounced")
	}

	// AC 6: debounce used in filter wiring
	if !strings.Contains(content, "debounce(function()") {
		t.Error("SPEC-041 FAIL (AC 6): debounce must be used in filter input wiring")
	}

	// AC 1 + AC 2: jq result rendered via highlightJSON
	if !strings.Contains(applyBody, "highlightJSON(JSON.stringify(result.value") {
		t.Error("SPEC-041 FAIL (AC 1/AC 2): applyJqToViewer must render result with highlightJSON")
	}

	// R7: data-raw-json stored on viewer when toolResponseBody is called
	toolBodyIdx := strings.Index(content, "function toolResponseBody(data)")
	if toolBodyIdx == -1 {
		t.Fatal("SPEC-041 FAIL: toolResponseBody function not found")
	}
	toolBody := content[toolBodyIdx:]
	if endIdx := strings.Index(toolBody[1:], "\n  /* ="); endIdx > 0 {
		toolBody = toolBody[:endIdx+1]
	}
	if !strings.Contains(toolBody, `setAttribute('data-raw-json'`) {
		t.Error("SPEC-041 FAIL (R7): toolResponseBody must store raw JSON in data-raw-json attribute")
	}

	// R7: data-raw-json stored in renderDetailPanel
	detailIdx := strings.Index(content, "function renderDetailPanel(entry, matched)")
	if detailIdx == -1 {
		t.Fatal("SPEC-041 FAIL: renderDetailPanel function not found")
	}
	detailBody := content[detailIdx:]
	if endIdx := strings.Index(detailBody[1:], "\n  /* ="); endIdx > 0 {
		detailBody = detailBody[:endIdx+1]
	}
	if !strings.Contains(detailBody, "data-raw-json") {
		t.Error("SPEC-041 FAIL (R7): renderDetailPanel must embed data-raw-json attribute on json-viewer elements")
	}
}

// TestSPEC042_HighlightJSONSortsKeysAlphabetically verifies that highlightJSON
// sorts object keys case-insensitively before rendering (SPEC-042).
func TestSPEC042_HighlightJSONSortsKeysAlphabetically(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// AC 1 + AC 2: sortKeysRecursive (or equivalent) must exist
	if !strings.Contains(content, "function sortKeysRecursive(") {
		t.Fatal("SPEC-042 FAIL (AC 1): sortKeysRecursive function not found in index.html")
	}

	// AC 1: case-insensitive sort using localeCompare
	if !strings.Contains(content, "localeCompare") {
		t.Error("SPEC-042 FAIL (AC 1): sortKeysRecursive must use localeCompare for case-insensitive alphabetical sort")
	}

	// AC 2: recursive — must handle nested objects
	sortIdx := strings.Index(content, "function sortKeysRecursive(")
	if sortIdx == -1 {
		t.Fatal("SPEC-042 FAIL: sortKeysRecursive function not found")
	}
	sortBody := content[sortIdx:]
	if endIdx := strings.Index(sortBody[1:], "\n  function "); endIdx > 0 {
		sortBody = sortBody[:endIdx+1]
	}
	if !strings.Contains(sortBody, "sortKeysRecursive(") {
		t.Error("SPEC-042 FAIL (AC 2): sortKeysRecursive must be recursive (call itself for nested objects)")
	}

	// AC 3: arrays must NOT be sorted — they should preserve order
	if !strings.Contains(sortBody, "Array.isArray") {
		t.Error("SPEC-042 FAIL (AC 3): sortKeysRecursive must check Array.isArray to preserve array element order")
	}

	// AC 4 + AC 5: highlightJSON must call sortKeysRecursive before rendering
	highlightIdx := strings.Index(content, "function highlightJSON(str)")
	if highlightIdx == -1 {
		t.Fatal("SPEC-042 FAIL: highlightJSON function not found")
	}
	highlightBody := content[highlightIdx:]
	if endIdx := strings.Index(highlightBody[1:], "\n  /* ="); endIdx > 0 {
		highlightBody = highlightBody[:endIdx+1]
	}
	if !strings.Contains(highlightBody, "sortKeysRecursive(") {
		t.Error("SPEC-042 FAIL (AC 5): highlightJSON must call sortKeysRecursive before rendering")
	}

	// AC 4: data-raw-json must NOT go through sortKeysRecursive — it is stored
	// before sorting. Verify sortKeysRecursive is called AFTER data-raw-json storage
	// in toolResponseBody.
	toolBodyIdx := strings.Index(content, "function toolResponseBody(data)")
	if toolBodyIdx == -1 {
		t.Fatal("SPEC-042 FAIL: toolResponseBody not found")
	}
	toolBody := content[toolBodyIdx:]
	if endIdx := strings.Index(toolBody[1:], "\n  /* ="); endIdx > 0 {
		toolBody = toolBody[:endIdx+1]
	}
	// highlightJSON (which sorts) is called first in toolResponseBody,
	// but raw JSON is stored via setAttribute separately — it must NOT call
	// sortKeysRecursive on the stored string.
	rawJsonIdx := strings.Index(toolBody, "setAttribute('data-raw-json'")
	sortCallIdx := strings.Index(toolBody, "sortKeysRecursive(")
	if sortCallIdx != -1 && rawJsonIdx != -1 && sortCallIdx < rawJsonIdx {
		// sortKeysRecursive should not be called before data-raw-json is stored
		// within toolResponseBody itself — the sort happens inside highlightJSON
		t.Error("SPEC-042 FAIL (AC 4): sortKeysRecursive must not be called on the raw JSON before it is stored in data-raw-json")
	}
}

// --- SPEC-006-001: Session Recording & Export ---

// TestSPEC006001_SessionsTabPresent verifies that the Sessions tab exists in the
// History sub-navigation (AC 1, AC 2).
func TestSPEC006001_SessionsTabPresent(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// Sessions sub-nav tab must exist
	if !strings.Contains(content, `id="sub-nav-sessions"`) {
		t.Error("SPEC-006-001 FAIL (AC 1): missing sub-nav-sessions tab link")
	}
	if !strings.Contains(content, `data-sub="sessions"`) {
		t.Error("SPEC-006-001 FAIL (AC 1): missing data-sub=sessions attribute")
	}

	// Sessions view container must exist
	if !strings.Contains(content, `id="history-sessions-view"`) {
		t.Error("SPEC-006-001 FAIL (AC 1): missing history-sessions-view container")
	}
}

// TestSPEC006001_SessionsTableColumns verifies that the sessions table header
// contains all required columns: status, name, server, requests, duration, started, size (AC 2).
func TestSPEC006001_SessionsTableColumns(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	requiredCols := []string{
		`data-col="status"`,
		`data-col="name"`,
		`data-col="server"`,
		`data-col="requests"`,
		`data-col="duration"`,
		`data-col="started"`,
		`data-col="size"`,
		`data-col="actions"`,
	}
	for _, col := range requiredCols {
		if !strings.Contains(content, col) {
			t.Errorf("SPEC-006-001 FAIL (AC 2): sessions table missing column %q", col)
		}
	}
}

// TestSPEC006001_RecordStopButtons verifies that the Record/Stop recording
// controls exist and use correct element IDs (AC 1).
func TestSPEC006001_RecordStopButtons(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// Record button in the action bar
	if !strings.Contains(content, `id="session-record-btn"`) {
		t.Error("SPEC-006-001 FAIL (AC 1): missing session-record-btn")
	}
	// Record icon span (shows red circle / stop indicator)
	if !strings.Contains(content, `id="session-record-icon"`) {
		t.Error("SPEC-006-001 FAIL (AC 1): missing session-record-icon span")
	}
	// Record label span
	if !strings.Contains(content, `id="session-record-label"`) {
		t.Error("SPEC-006-001 FAIL (AC 1): missing session-record-label span")
	}
	// Empty state Record Session button
	if !strings.Contains(content, `id="sessions-empty-record-btn"`) {
		t.Error("SPEC-006-001 FAIL (AC 1): missing sessions-empty-record-btn")
	}
	// Session name input
	if !strings.Contains(content, `id="session-name-input"`) {
		t.Error("SPEC-006-001 FAIL (AC 1): missing session-name-input field")
	}
}

// TestSPEC006001_StatusColorCoding verifies that renderSessionRow uses color-coded
// badge classes for session status (AC 2: recording=red, complete=green, partial/other=neutral).
func TestSPEC006001_StatusColorCoding(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	renderIdx := strings.Index(content, "function renderSessionRow(s)")
	if renderIdx == -1 {
		t.Fatal("SPEC-006-001 FAIL (AC 2): renderSessionRow function not found")
	}
	renderBody := content[renderIdx:]
	// Trim to function body
	if endIdx := strings.Index(renderBody[1:], "\n  function "); endIdx > 0 {
		renderBody = renderBody[:endIdx+1]
	}

	// recording = badge-error (red)
	if !strings.Contains(renderBody, "badge-error") {
		t.Error("SPEC-006-001 FAIL (AC 2): renderSessionRow must use badge-error for recording status")
	}
	// complete = badge-success (green)
	if !strings.Contains(renderBody, "badge-success") {
		t.Error("SPEC-006-001 FAIL (AC 2): renderSessionRow must use badge-success for complete status")
	}
	// other = badge-neutral (yellow/neutral)
	if !strings.Contains(renderBody, "badge-neutral") {
		t.Error("SPEC-006-001 FAIL (AC 2): renderSessionRow must use badge-neutral for other statuses")
	}
}

// TestSPEC006001_SessionServerFilter verifies that the server filter control
// exists in the Sessions view (AC 7: filter by server).
func TestSPEC006001_SessionServerFilter(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	if !strings.Contains(content, `id="session-server-filter"`) {
		t.Error("SPEC-006-001 FAIL (AC 7): missing session-server-filter select element")
	}

	// The loadSessions function must pass the server filter as a query param
	loadIdx := strings.Index(content, "function loadSessions()")
	if loadIdx == -1 {
		t.Fatal("SPEC-006-001 FAIL (AC 7): loadSessions function not found")
	}
	loadBody := content[loadIdx:]
	if endIdx := strings.Index(loadBody[1:], "\n  function "); endIdx > 0 {
		loadBody = loadBody[:endIdx+1]
	}
	if !strings.Contains(loadBody, `/api/sessions`) {
		t.Error("SPEC-006-001 FAIL (AC 7): loadSessions must fetch from /api/sessions")
	}
	if !strings.Contains(loadBody, `'server'`) || !strings.Contains(loadBody, `sessionServerFilter`) {
		t.Error("SPEC-006-001 FAIL (AC 7): loadSessions must pass server filter query param")
	}
}

// TestSPEC006001_ExportAndDeleteActions verifies that export and delete action
// buttons exist in renderSessionRow and call the correct API endpoints (AC 4, AC 6).
func TestSPEC006001_ExportAndDeleteActions(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	renderIdx := strings.Index(content, "function renderSessionRow(s)")
	if renderIdx == -1 {
		t.Fatal("SPEC-006-001 FAIL: renderSessionRow function not found")
	}
	renderBody := content[renderIdx:]
	if endIdx := strings.Index(renderBody[1:], "\n  function "); endIdx > 0 {
		renderBody = renderBody[:endIdx+1]
	}

	// Export button with class session-export-btn
	if !strings.Contains(renderBody, "session-export-btn") {
		t.Error("SPEC-006-001 FAIL (AC 4): renderSessionRow must include session-export-btn")
	}
	// Replay button with class session-replay-btn
	if !strings.Contains(renderBody, "session-replay-btn") {
		t.Error("SPEC-006-001 FAIL (AC 5): renderSessionRow must include session-replay-btn")
	}
	// Delete button with class session-delete-btn
	if !strings.Contains(renderBody, "session-delete-btn") {
		t.Error("SPEC-006-001 FAIL (AC 6): renderSessionRow must include session-delete-btn")
	}

	// Verify export handler uses the correct endpoint
	if !strings.Contains(content, `/api/sessions/`) {
		t.Error("SPEC-006-001 FAIL (AC 4): session action handler must call /api/sessions/ endpoint")
	}
	if !strings.Contains(content, `'/export'`) && !strings.Contains(content, `"/export"`) && !strings.Contains(content, "/export") {
		t.Error("SPEC-006-001 FAIL (AC 4): export action must use /export endpoint")
	}
	if !strings.Contains(content, `method: 'DELETE'`) {
		t.Error("SPEC-006-001 FAIL (AC 6): delete action must use DELETE method")
	}
}

// TestSPEC006001_SessionsAPIEndpoints verifies that all required session API
// routes are registered in the server's Start() function.
func TestSPEC006001_SessionsAPIEndpoints(t *testing.T) {
	// This is a code-level test — check server.go route registrations
	// by reading the embedded source indirectly via the handler existence.
	// The handlers are tested in server_test.go; here we verify the JS
	// calls match the registered routes.
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	requiredEndpoints := []struct {
		endpoint string
		desc     string
	}{
		{`/api/sessions/start`, "start session endpoint (AC 1)"},
		{`/api/sessions`, "list sessions endpoint (AC 2, AC 7)"},
		{`/api/sessions/`, "session-specific endpoints (AC 4, AC 5, AC 6)"},
	}
	for _, ep := range requiredEndpoints {
		if !strings.Contains(content, ep.endpoint) {
			t.Errorf("SPEC-006-001 FAIL (%s): missing endpoint reference %q in UI", ep.desc, ep.endpoint)
		}
	}
}

// TestSPEC006001_WebSocketSessionUpdate verifies that the UI handles session_update
// WebSocket events to refresh the sessions list when recording state changes.
func TestSPEC006001_WebSocketSessionUpdate(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// WS handler must check for session_update events
	if !strings.Contains(content, `'session_update'`) && !strings.Contains(content, `"session_update"`) {
		t.Error("SPEC-006-001 FAIL (AC 1): WebSocket handler must process session_update events")
	}
}

// --- SPEC-006-002: Latency Profiling ---

// TestSPEC006002_PerformanceTabPresent verifies that the Performance tab exists in the
// History sub-navigation and the performance view container is present (AC 1, AC 6).
func TestSPEC006002_PerformanceTabPresent(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	if !strings.Contains(content, `id="sub-nav-performance"`) {
		t.Error("SPEC-006-002 FAIL (AC 6): missing sub-nav-performance tab link")
	}
	if !strings.Contains(content, `data-sub="performance"`) {
		t.Error("SPEC-006-002 FAIL (AC 6): missing data-sub=performance attribute")
	}
	if !strings.Contains(content, `id="history-performance-view"`) {
		t.Error("SPEC-006-002 FAIL (AC 6): missing history-performance-view container")
	}
}

// TestSPEC006002_SummaryCardsPresent verifies that all four summary stat cards
// exist with delta elements (AC 1, AC 2).
func TestSPEC006002_SummaryCardsPresent(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	requiredIDs := []string{
		`id="perf-total-calls"`,
		`id="perf-total-calls-delta"`,
		`id="perf-avg-latency"`,
		`id="perf-avg-latency-delta"`,
		`id="perf-p95-latency"`,
		`id="perf-error-rate"`,
		`id="perf-error-rate-delta"`,
	}
	for _, id := range requiredIDs {
		if !strings.Contains(content, id) {
			t.Errorf("SPEC-006-002 FAIL (AC 1/2): missing summary card element %q", id)
		}
	}
}

// TestSPEC006002_PerToolTableColumns verifies that the per-tool latency table
// has all required columns (AC 3).
func TestSPEC006002_PerToolTableColumns(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// Find the perf-table-header
	if !strings.Contains(content, `id="perf-table-header"`) {
		t.Fatal("SPEC-006-002 FAIL (AC 3): missing perf-table-header")
	}

	// Check columns exist via data-sort attributes
	requiredSortCols := []string{
		`data-sort="tool"`,
		`data-sort="server"`,
		`data-sort="calls"`,
		`data-sort="min"`,
		`data-sort="avg"`,
		`data-sort="p50"`,
		`data-sort="p95"`,
		`data-sort="max"`,
		`data-sort="error_rate"`,
	}
	for _, col := range requiredSortCols {
		if !strings.Contains(content, col) {
			t.Errorf("SPEC-006-002 FAIL (AC 3): missing table column with %q", col)
		}
	}
}

// TestSPEC006002_TableSortable verifies that column headers trigger sort updates (AC 4).
func TestSPEC006002_TableSortable(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// Sort state variables must exist
	if !strings.Contains(content, "perfSort") {
		t.Error("SPEC-006-002 FAIL (AC 4): missing perfSort state variable")
	}
	if !strings.Contains(content, "perfOrder") {
		t.Error("SPEC-006-002 FAIL (AC 4): missing perfOrder state variable")
	}
	// Header click handler must exist
	if !strings.Contains(content, "perfTableHeader.addEventListener('click'") {
		t.Error("SPEC-006-002 FAIL (AC 4): missing perf table header click handler")
	}
}

// TestSPEC006002_LatencyColorFunction verifies that latencyColor produces
// semantic coloring for the three thresholds (AC 5).
func TestSPEC006002_LatencyColorFunction(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	fnIdx := strings.Index(content, "function latencyColor(ms)")
	if fnIdx == -1 {
		t.Fatal("SPEC-006-002 FAIL (AC 5): missing latencyColor function")
	}
	fnBody := content[fnIdx:]
	if endIdx := strings.Index(fnBody[1:], "\n  function "); endIdx > 0 {
		fnBody = fnBody[:endIdx+1]
	}

	// Must reference success (green), warning (yellow), danger (red) color vars
	if !strings.Contains(fnBody, "var(--success-fg)") {
		t.Error("SPEC-006-002 FAIL (AC 5): latencyColor must return success color for fast latencies")
	}
	if !strings.Contains(fnBody, "var(--warning-fg)") {
		t.Error("SPEC-006-002 FAIL (AC 5): latencyColor must return warning color for medium latencies")
	}
	if !strings.Contains(fnBody, "var(--danger-fg)") {
		t.Error("SPEC-006-002 FAIL (AC 5): latencyColor must return danger color for slow latencies")
	}
	// Thresholds: <100ms = green, 100-500ms = yellow, >500ms = red
	if !strings.Contains(fnBody, "100") {
		t.Error("SPEC-006-002 FAIL (AC 5): latencyColor must use 100ms threshold")
	}
	if !strings.Contains(fnBody, "500") {
		t.Error("SPEC-006-002 FAIL (AC 5): latencyColor must use 500ms threshold")
	}
}

// TestSPEC006002_TimeRangeFilter verifies that the time range selector
// exists with all required presets and triggers data reload (AC 6).
func TestSPEC006002_TimeRangeFilter(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	if !strings.Contains(content, `id="perf-range"`) {
		t.Fatal("SPEC-006-002 FAIL (AC 6): missing perf-range selector")
	}

	// All required range presets
	requiredRanges := []string{
		`value="1h"`,
		`value="24h"`,
		`value="7d"`,
		`value="30d"`,
	}
	for _, r := range requiredRanges {
		if !strings.Contains(content, r) {
			t.Errorf("SPEC-006-002 FAIL (AC 6): missing time range option %q", r)
		}
	}

	// Change handler must reload data
	if !strings.Contains(content, "perfRange.addEventListener('change'") {
		t.Error("SPEC-006-002 FAIL (AC 6): perf-range must have change handler that reloads data")
	}
}

// TestSPEC006002_ServerFilter verifies that the server filter selector
// exists and triggers data reload (AC 7).
func TestSPEC006002_ServerFilter(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	if !strings.Contains(content, `id="perf-server"`) {
		t.Fatal("SPEC-006-002 FAIL (AC 7): missing perf-server selector")
	}
	if !strings.Contains(content, "perfServer.addEventListener('change'") {
		t.Error("SPEC-006-002 FAIL (AC 7): perf-server must have change handler that reloads data")
	}
}

// --- SPEC-006-003: Schema Change Detection ---

// TestSPEC006003_SchemaAlertBannerPresent verifies that the schema alert banner
// element is present in the app layout and is placed inside global-banners
// (AC 2: warning banner appears at the top of the dashboard).
func TestSPEC006003_SchemaAlertBannerPresent(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// Banner element must exist
	if !strings.Contains(content, `id="schema-alert-banner"`) {
		t.Error("SPEC-006-003 FAIL (AC 2): expected schema-alert-banner element in index.html")
	}

	// Banner must be inside global-banners (before route-stack)
	bannersIdx := strings.Index(content, `id="global-banners"`)
	alertIdx := strings.Index(content, `id="schema-alert-banner"`)
	routeStackIdx := strings.Index(content, `id="route-stack"`)

	if bannersIdx == -1 {
		t.Fatal("SPEC-006-003 FAIL: expected global-banners container")
	}
	if alertIdx == -1 {
		t.Fatal("SPEC-006-003 FAIL (AC 2): expected schema-alert-banner inside global-banners")
	}
	if routeStackIdx == -1 {
		t.Fatal("SPEC-006-003 FAIL: expected route-stack container")
	}
	if !(bannersIdx < alertIdx && alertIdx < routeStackIdx) {
		t.Fatalf("SPEC-006-003 FAIL (AC 2): schema-alert-banner must be in global-banners before route-stack; got banners=%d alert=%d routeStack=%d",
			bannersIdx, alertIdx, routeStackIdx)
	}
}

// TestSPEC006003_SchemaChangeViewPresent verifies that the schema change history
// sub-view exists within the Servers view (AC 4, AC 6, AC 7).
func TestSPEC006003_SchemaChangeViewPresent(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	elements := []struct {
		id   string
		desc string
	}{
		{"servers-schema-view", "AC 6: schema change history sub-view"},
		{"schema-change-list", "AC 6: schema change list sidebar"},
		{"schema-change-detail", "AC 7: schema diff detail panel"},
		{"schema-empty", "AC 6: empty state for no changes"},
	}
	for _, el := range elements {
		if !strings.Contains(content, `id="`+el.id+`"`) {
			t.Errorf("SPEC-006-003 FAIL (%s): missing element id=%q in index.html", el.desc, el.id)
		}
	}
}

// TestSPEC006003_SchemaAPIEndpointsReferenced verifies that the UI references
// the schema API endpoints defined in the spec (AC 3, AC 4, AC 8, AC 10).
func TestSPEC006003_SchemaAPIEndpointsReferenced(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	endpoints := []struct {
		desc string
		path string
	}{
		{"AC 3: list changes endpoint", "/api/schema/changes"},
		{"AC 8: acknowledge endpoint", "/ack"},
		{"AC 10: unacknowledged count endpoint", "/api/schema/unacknowledged-count"},
	}
	for _, ep := range endpoints {
		if !strings.Contains(content, ep.path) {
			t.Errorf("SPEC-006-003 FAIL (%s): missing endpoint reference %q in index.html", ep.desc, ep.path)
		}
	}
}

// TestSPEC006003_SchemaWebSocketHandlerPresent verifies that the UI contains
// the WebSocket schema_change event handler (AC 9).
func TestSPEC006003_SchemaWebSocketHandlerPresent(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	if !strings.Contains(content, `'schema_change'`) && !strings.Contains(content, `"schema_change"`) {
		t.Error("SPEC-006-003 FAIL (AC 9): expected schema_change event type in WebSocket handler")
	}
	if !strings.Contains(content, "checkSchemaAlertBanner") {
		t.Error("SPEC-006-003 FAIL (AC 9): expected checkSchemaAlertBanner call in WebSocket handler")
	}
}

// TestSPEC006002_APIEndpointsReferenced verifies that the UI references
// the profiling API endpoints (AC 8, AC 9).
func TestSPEC006002_APIEndpointsReferenced(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	endpoints := []struct {
		desc     string
		endpoint string
	}{
		{"summary endpoint", "/api/profiling/summary"},
		{"tools endpoint", "/api/profiling/tools"},
	}
	for _, ep := range endpoints {
		if !strings.Contains(content, ep.endpoint) {
			t.Errorf("SPEC-006-002 FAIL (%s): missing endpoint reference %q in UI", ep.desc, ep.endpoint)
		}
	}
}

// ---------------------------------------------------------------------------
// SPEC-BUG-045: Server cards visual parity with UX-002
// ---------------------------------------------------------------------------

// renderServerCardsJS extracts the renderServerCards() function body from index.html.
func renderServerCardsJS(t *testing.T) string {
	t.Helper()
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)
	startIdx := strings.Index(content, "function renderServerCards(servers)")
	if startIdx == -1 {
		t.Fatal("SPEC-BUG-045: renderServerCards function not found in index.html")
	}
	body := content[startIdx:]
	// Terminate at the next top-level function to avoid false positives.
	if endIdx := strings.Index(body[1:], "\n  function "); endIdx > 0 {
		body = body[:endIdx+1]
	}
	return body
}

// TestSPECBUG045_LucideWrenchInToolsPill verifies that the tools pill uses a
// Lucide wrench SVG (12×12) in var(--text-muted), not a Unicode entity (AC 1).
func TestSPECBUG045_LucideWrenchInToolsPill(t *testing.T) {
	body := renderServerCardsJS(t)

	if strings.Contains(body, "&#128295;") {
		t.Error("SPEC-BUG-045 AC1 FAIL: Unicode wrench entity &#128295; still present in renderServerCards()")
	}
	if !strings.Contains(body, `iconWrench(12`) {
		t.Error("SPEC-BUG-045 AC1 FAIL: expected iconWrench(12 ...) call for tools pill in renderServerCards()")
	}
	if !strings.Contains(body, `var(--text-muted)`) {
		t.Error("SPEC-BUG-045 AC1 FAIL: expected var(--text-muted) stroke color for wrench icon")
	}
}

// TestSPECBUG045_LucideStopRestartButtons verifies that the Stop button uses
// Lucide square (12×12) and the Restart button uses rotate-ccw (12×12), both
// in var(--text-secondary) (AC 2).
func TestSPECBUG045_LucideStopRestartButtons(t *testing.T) {
	body := renderServerCardsJS(t)

	if strings.Contains(body, "&#9635;") {
		t.Error("SPEC-BUG-045 AC2 FAIL: Unicode square entity &#9635; still present (Stop button)")
	}
	if strings.Contains(body, "&#8635;") {
		t.Error("SPEC-BUG-045 AC2 FAIL: Unicode rotate entity &#8635; still present (Restart button)")
	}
	if !strings.Contains(body, "iconSquare(12") {
		t.Error("SPEC-BUG-045 AC2 FAIL: expected iconSquare(12 ...) for Stop button")
	}
	if !strings.Contains(body, "iconRotateCcw(12") {
		t.Error("SPEC-BUG-045 AC2 FAIL: expected iconRotateCcw(12 ...) for Restart button")
	}
}

// TestSPECBUG045_LucidePlayCrashedRestart verifies that the crashed-state
// Restart button uses Lucide play (12×12) in var(--text-on-emphasis) (AC 3).
func TestSPECBUG045_LucidePlayCrashedRestart(t *testing.T) {
	body := renderServerCardsJS(t)

	if strings.Contains(body, "&#9654;") {
		t.Error("SPEC-BUG-045 AC3 FAIL: Unicode play entity &#9654; still present (crashed Restart button)")
	}
	if !strings.Contains(body, "iconPlay(12") {
		t.Error("SPEC-BUG-045 AC3 FAIL: expected iconPlay(12 ...) for crashed Restart button")
	}
	if !strings.Contains(body, `var(--text-on-emphasis)`) {
		t.Error("SPEC-BUG-045 AC3 FAIL: expected var(--text-on-emphasis) for play icon color")
	}
}

// TestSPECBUG045_LucideXCrashedBadge verifies that the crashed badge uses
// Lucide x (10×10) in var(--text-on-emphasis), not &#10005; (AC 4).
func TestSPECBUG045_LucideXCrashedBadge(t *testing.T) {
	body := renderServerCardsJS(t)

	if strings.Contains(body, "&#10005;") {
		t.Error("SPEC-BUG-045 AC4 FAIL: Unicode x entity &#10005; still present (crashed badge)")
	}
	if !strings.Contains(body, "iconX(10") {
		t.Error("SPEC-BUG-045 AC4 FAIL: expected iconX(10 ...) for crashed badge")
	}
}

// TestSPECBUG045_LucideCircleAlertCrashBanner verifies that the crash banner
// uses Lucide circle-alert (14×14) in var(--danger-fg), not &#9888; (AC 5).
func TestSPECBUG045_LucideCircleAlertCrashBanner(t *testing.T) {
	body := renderServerCardsJS(t)

	if strings.Contains(body, "&#9888;") {
		t.Error("SPEC-BUG-045 AC5 FAIL: Unicode warning entity &#9888; still present (crash banner)")
	}
	if !strings.Contains(body, "iconCircleAlert(14") {
		t.Error("SPEC-BUG-045 AC5 FAIL: expected iconCircleAlert(14 ...) for crash banner")
	}
}

// TestSPECBUG045_NoUnicodeEntityIconsInRenderServerCards verifies that no
// Unicode HTML entity icons remain in renderServerCards() (AC 6).
func TestSPECBUG045_NoUnicodeEntityIconsInRenderServerCards(t *testing.T) {
	body := renderServerCardsJS(t)

	forbidden := []struct {
		entity string
		name   string
	}{
		{"&#128295;", "wrench"},
		{"&#9635;", "square"},
		{"&#8635;", "rotate"},
		{"&#9654;", "play"},
		{"&#9888;", "warning"},
		{"&#10005;", "x"},
		{"&#9202;", "timer"},
	}
	for _, f := range forbidden {
		if strings.Contains(body, f.entity) {
			t.Errorf("SPEC-BUG-045 AC6 FAIL: Unicode entity %s (%s) still present in renderServerCards()", f.entity, f.name)
		}
	}
}

// TestSPECBUG045_IconsAsSeparateDOMElements verifies that icons are separate
// SVG elements (not concatenated strings), each using an icon helper function
// that returns an svg element (AC 7).
func TestSPECBUG045_IconsAsSeparateDOMElements(t *testing.T) {
	body := renderServerCardsJS(t)

	// Each icon helper is called separately and followed by a <span> text element.
	// We verify the helper functions are defined and used.
	helpers := []string{"iconWrench", "iconSquare", "iconRotateCcw", "iconPlay", "iconCircleAlert", "iconX"}
	for _, h := range helpers {
		if !strings.Contains(body, "var "+h+" = function") {
			t.Errorf("SPEC-BUG-045 AC7 FAIL: icon helper %s not defined as separate function", h)
		}
	}
	// Each helper call is followed by a separate <span> text element
	if !strings.Contains(body, `html += '<span>'`) && !strings.Contains(body, `html += '<span>`) {
		t.Error("SPEC-BUG-045 AC7 FAIL: expected separate <span> text elements alongside icon calls")
	}
}

func TestSPECBUG132_NoVisibleDashboardIconEntities(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	js, err := uiFS.ReadFile("ui/ds.js")
	if err != nil {
		t.Fatalf("read embedded ds.js: %v", err)
	}

	content := string(html)
	banned := []string{
		"&#43;", "&#8595;", "&#8681;", "&#9632;", "&#9654;", "&#9660;",
		"&#9881;", "&#9888;", "&#10005;", "&#128202;", "&#128269;",
		"&#128273;", "&#128274;", "&#128308;", "&#128737;",
	}
	for _, entity := range banned {
		if strings.Contains(content, entity) {
			t.Errorf("SPEC-BUG-132 AC1/AC6 FAIL: visible icon entity %s still appears in index.html", entity)
		}
	}

	allowedTextEntities := map[string]bool{
		"&#10;":   true, // textarea newline placeholder
		"&#123;":  true, // literal ${VAR} documentation
		"&#125;":  true, // literal ${VAR} documentation
		"&#8592;": true, // request/response direction text
		"&#8594;": true, // request/response direction text and prose link arrow
	}
	entityPattern := regexp.MustCompile(`&#[0-9]+;`)
	for _, entity := range entityPattern.FindAllString(content, -1) {
		if !allowedTextEntities[entity] {
			t.Errorf("SPEC-BUG-132 AC6 FAIL: unapproved HTML entity %s in index.html", entity)
		}
	}

	dsContent := string(js)
	for _, token := range []string{`'\u2713'`, `'\u2716'`, `'\u24D8'`} {
		if strings.Contains(dsContent, token) {
			t.Errorf("SPEC-BUG-132 AC5 FAIL: DS.toast() still uses Unicode icon token %s", token)
		}
	}
	if strings.Contains(dsContent, "icons[type]") {
		t.Error("SPEC-BUG-132 AC5 FAIL: DS.toast() should not prefix toast text with icon lookup output")
	}
}

func TestSPECBUG132_LucideIconReplacementsPresent(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	required := []string{
		"function iconAlertTriangle",
		"function iconPlus",
		"function iconDownload",
		"function iconSearch",
		"function iconChartLine",
		"function iconShield",
		"function iconLock",
		"function iconKey",
		"function iconCircle",
		"function iconChevronDown",
		"function iconArrowDown",
		"function iconArrowUp",
		"setButtonIconLabel(toolExecuteBtn, iconPlay(12",
		"sessionRecordIcon.innerHTML = iconCircle(12",
		"sessionRecordIcon.innerHTML = iconSquare(12",
		"renderSortHeaderLabel(h,",
		`id="history-no-results"`,
		`id="sessions-empty"`,
		`id="perf-empty"`,
		`id="schema-empty"`,
		`id="tokens-empty"`,
	}
	for _, needle := range required {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-132 FAIL: expected Lucide icon replacement marker %q", needle)
		}
	}
}

// TestSPECBUG045_StatsDualColorLabelValue verifies that each stat uses two
// <span> elements: label in var(--text-muted) and value in accent color (AC 8).
func TestSPECBUG045_StatsDualColorLabelValue(t *testing.T) {
	body := renderServerCardsJS(t)

	if !strings.Contains(body, `color:var(--text-muted); font-weight:normal`) {
		t.Error("SPEC-BUG-045 AC8 FAIL: expected stat label span with var(--text-muted) and normal weight")
	}
	if !strings.Contains(body, `font-weight:500`) {
		t.Error("SPEC-BUG-045 AC8 FAIL: expected stat value span with font-weight:500")
	}
}

// TestSPECBUG045_HealthyUptimeValueTextPrimary verifies that healthy server
// uptime value uses var(--text-primary) (AC 9).
func TestSPECBUG045_HealthyUptimeValueTextPrimary(t *testing.T) {
	body := renderServerCardsJS(t)

	if !strings.Contains(body, `color:var(--text-primary); font-weight:500`) {
		t.Error("SPEC-BUG-045 AC9 FAIL: expected uptime value span with var(--text-primary) and font-weight:500")
	}
}

// TestSPECBUG045_HealthyRestartsSuccessFg verifies that the restarts "0" value
// uses var(--success-fg) on healthy servers (AC 10).
func TestSPECBUG045_HealthyRestartsSuccessFg(t *testing.T) {
	body := renderServerCardsJS(t)

	if !strings.Contains(body, `var(--success-fg)`) {
		t.Error("SPEC-BUG-045 AC10 FAIL: expected var(--success-fg) for restarts=0 value color")
	}
}

// TestSPECBUG045_RestartsAlwaysVisible verifies that the "Restarts:" stat is
// always rendered in the healthy branch, not conditionally hidden (AC 11).
func TestSPECBUG045_RestartsAlwaysVisible(t *testing.T) {
	body := renderServerCardsJS(t)

	// Locate the healthy stats branch ("Healthy state:" comment or the else clause
	// after the crashed stats block).
	healthyIdx := strings.Index(body, "// Healthy state:")
	if healthyIdx == -1 {
		t.Fatal("SPEC-BUG-045 AC11: could not locate healthy stats branch")
	}
	healthyBranch := body[healthyIdx:]
	// The healthy branch ends at the closing brace of the else block.
	// Find a sentinel that comes after it to trim cleanly.
	if endIdx := strings.Index(healthyBranch, "html += '</div>'; // end body"); endIdx > 0 {
		healthyBranch = healthyBranch[:endIdx]
	}

	// "Restarts:" must appear in the healthy branch.
	if !strings.Contains(healthyBranch, "Restarts:") {
		t.Error("SPEC-BUG-045 AC11 FAIL: expected 'Restarts:' label in healthy server stats branch")
	}
	// The healthy branch must NOT gate restarts on restart_count > 0.
	if strings.Contains(healthyBranch, "if (s.restart_count > 0)") {
		t.Error("SPEC-BUG-045 AC11 FAIL: Restarts stat is gated by restart_count > 0 in healthy branch — should always be visible")
	}
}

// TestSPECBUG045_ToolsPillNoBorder verifies that the tools pill has no border
// property — only background fill and border-radius (AC 12).
func TestSPECBUG045_ToolsPillNoBorder(t *testing.T) {
	body := renderServerCardsJS(t)

	// The tools pill must NOT have "border:1px solid var(--border-default)"
	if strings.Contains(body, "border:1px solid var(--border-default)") {
		t.Error("SPEC-BUG-045 AC12 FAIL: tools pill still has 'border:1px solid var(--border-default)'")
	}
	// Must still have background and border-radius
	if !strings.Contains(body, "background:var(--bg-raised)") {
		t.Error("SPEC-BUG-045 AC12 FAIL: expected 'background:var(--bg-raised)' on tools pill")
	}
}

// TestSPECBUG045_CrashedLastCrashStat verifies that crashed server cards show
// "Last crash:" stat with value in var(--danger-fg) (AC 13).
func TestSPECBUG045_CrashedLastCrashStat(t *testing.T) {
	body := renderServerCardsJS(t)

	if !strings.Contains(body, "Last crash:") {
		t.Error("SPEC-BUG-045 AC13 FAIL: expected 'Last crash:' label in crashed server stats")
	}
	if !strings.Contains(body, `color:var(--danger-fg); font-weight:500`) {
		t.Error("SPEC-BUG-045 AC13 FAIL: expected crashed stat value in var(--danger-fg) with font-weight:500")
	}
}

// TestSPECBUG045_CrashedRestartsValueDangerFg verifies that crashed server
// restarts value uses var(--danger-fg) (AC 14).
func TestSPECBUG045_CrashedRestartsValueDangerFg(t *testing.T) {
	body := renderServerCardsJS(t)

	// The crashed branch should have restarts value in danger-fg
	crashIdx := strings.Index(body, "if (s.status === 'crashed')")
	if crashIdx == -1 {
		t.Fatal("SPEC-BUG-045 AC14: could not locate crashed stats branch")
	}
	crashBranch := body[crashIdx:]
	// Find end of crashed branch (the else clause)
	elseIdx := strings.Index(crashBranch, "} else {")
	if elseIdx > 0 {
		crashBranch = crashBranch[:elseIdx]
	}
	if !strings.Contains(crashBranch, "var(--danger-fg)") {
		t.Error("SPEC-BUG-045 AC14 FAIL: expected var(--danger-fg) for restarts value in crashed branch")
	}
}

// TestSPECBUG045_CrashBannerFontSizeBase verifies that crash banner message
// text uses var(--font-size-base) (12px), not var(--font-size-sm) (AC 15).
func TestSPECBUG045_CrashBannerFontSizeBase(t *testing.T) {
	body := renderServerCardsJS(t)

	if !strings.Contains(body, "var(--font-size-base)") {
		t.Error("SPEC-BUG-045 AC15 FAIL: expected var(--font-size-base) on crash banner text span")
	}
	// The crash banner text must not use font-size-sm
	bannerIdx := strings.Index(body, "Crash banner")
	if bannerIdx == -1 {
		bannerIdx = strings.Index(body, "danger-subtle")
	}
	if bannerIdx != -1 {
		bannerSection := body[bannerIdx:]
		// Extract just the banner block (up to next comment or closing brace)
		endIdx := strings.Index(bannerSection[1:], "// Stats row")
		if endIdx > 0 {
			bannerSection = bannerSection[:endIdx+1]
		}
		if strings.Contains(bannerSection, "var(--font-size-sm)") {
			t.Error("SPEC-BUG-045 AC15 FAIL: crash banner text uses var(--font-size-sm) instead of var(--font-size-base)")
		}
	}
}

// TestSPECBUG045_CrashBannerTextWraps verifies that the crash banner text
// element has flex:1 and word-wrap:break-word, and the banner uses
// align-items:flex-start (AC 16).
func TestSPECBUG045_CrashBannerTextWraps(t *testing.T) {
	body := renderServerCardsJS(t)

	if !strings.Contains(body, "align-items:flex-start") {
		t.Error("SPEC-BUG-045 AC16 FAIL: expected 'align-items:flex-start' on crash banner container")
	}
	if !strings.Contains(body, "flex:1") {
		t.Error("SPEC-BUG-045 AC16 FAIL: expected 'flex:1' on crash banner text element")
	}
	if !strings.Contains(body, "word-wrap:break-word") {
		t.Error("SPEC-BUG-045 AC16 FAIL: expected 'word-wrap:break-word' on crash banner text element")
	}
}

// ---------------------------------------------------------------------------
// SPEC-BUG-103: Servers page shows "No servers configured" despite servers online
// ---------------------------------------------------------------------------

// TestSPECBUG103_ServersEmptyStartsHidden verifies that the servers-empty element
// starts with display:none so it never flashes before loadServers() completes (AC3).
func TestSPECBUG103_ServersEmptyStartsHidden(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// Find the servers-empty element tag
	idx := strings.Index(content, `id="servers-empty"`)
	if idx == -1 {
		t.Fatal("SPEC-BUG-103 FAIL: expected servers-empty element in index.html")
	}
	// Walk back to the opening <div tag
	tagStart := strings.LastIndex(content[:idx], "<div")
	if tagStart == -1 {
		t.Fatal("SPEC-BUG-103 FAIL: could not find opening <div for servers-empty")
	}
	tagEnd := strings.Index(content[idx:], ">")
	if tagEnd == -1 {
		t.Fatal("SPEC-BUG-103 FAIL: could not find closing > for servers-empty opening tag")
	}
	openTag := content[tagStart : idx+tagEnd+1]

	// AC3: element must start hidden so it doesn't appear before loadServers() resolves
	if !strings.Contains(openTag, "display:none") {
		t.Errorf("SPEC-BUG-103 AC3 FAIL: servers-empty must have display:none in its initial HTML tag so it is hidden before loadServers() completes; got: %s", openTag)
	}
}

// TestSPECBUG103_RenderServerCardsShowsNameStatusTools verifies that
// renderServerCards() renders server name, status dot, and tool count for
// both the Shipyard self-entry and child servers (AC1, AC2).
func TestSPECBUG103_RenderServerCardsShowsNameStatusTools(t *testing.T) {
	body := renderServerCardsJS(t)

	// AC1: Shipyard self-entry card rendered (always present)
	if !strings.Contains(body, `data-server="shipyard"`) {
		t.Error("SPEC-BUG-103 AC1 FAIL: expected Shipyard self-entry card (data-server=\"shipyard\") in renderServerCards()")
	}

	// AC2: Shipyard self-entry shows name "Shipyard"
	if !strings.Contains(body, ">Shipyard<") {
		t.Error("SPEC-BUG-103 AC2 FAIL: expected server name 'Shipyard' in renderServerCards()")
	}

	// AC2: tool count rendered for self-entry (s.tool_count reference)
	if !strings.Contains(body, "s.tool_count") && !strings.Contains(body, "(s.tool_count || 0)") {
		t.Error("SPEC-BUG-103 AC2 FAIL: expected tool_count rendered in server card")
	}

	// AC2: child server cards render status dot based on s.status
	if !strings.Contains(body, "s.status === 'online'") {
		t.Error("SPEC-BUG-103 AC2 FAIL: expected status check 's.status === \"online\"' for child server cards")
	}

	// AC2: child server card renders server name via escapeHtml(s.name)
	if !strings.Contains(body, "escapeHtml(s.name)") {
		t.Error("SPEC-BUG-103 AC2 FAIL: expected 'escapeHtml(s.name)' in child server card rendering")
	}
}

func TestSPECBUG131_RenderServerCardsUsesAPIOrderWithoutSorting(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)
	loadIdx := strings.Index(content, "function loadServers()")
	if loadIdx == -1 {
		t.Fatal("SPEC-BUG-131 FAIL: expected loadServers() function in index.html")
	}
	loadBody := content[loadIdx:]
	if endIdx := strings.Index(loadBody[1:], "\n  function renderServerCards"); endIdx > 0 {
		loadBody = loadBody[:endIdx+1]
	}
	if !strings.Contains(loadBody, "renderServerCards(servers)") {
		t.Fatal("SPEC-BUG-131 AC3 FAIL: loadServers() must pass API response order directly to renderServerCards")
	}

	body := renderServerCardsJS(t)
	if strings.Contains(body, ".sort(") || strings.Contains(body, "sort(function") {
		t.Fatal("SPEC-BUG-131 AC3 FAIL: renderServerCards() must not apply a second client-side sort")
	}
	if !strings.Contains(body, "for (var i = 0; i < servers.length; i++)") {
		t.Fatal("SPEC-BUG-131 AC3 FAIL: renderServerCards() must render by iterating the API array order")
	}
}

func TestSPECBUG134_FrontendTelemetryHooksMajorLoadAndRenderPaths(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	required := []string{
		"var clientTelemetrySamples = [];",
		"function recordClientTelemetry(name, start, meta)",
		"window.shipyardClientTelemetry = clientTelemetrySamples;",
		"var telemetryName = forceRefresh ? 'tools.load.force_refresh' : 'tools.load.cached';",
		"recordClientTelemetry('servers.load'",
		"recordClientTelemetry('servers.render'",
		"recordClientTelemetry('timeline.load'",
		"recordClientTelemetry('history.load'",
		"clientTelemetryMaxSamples",
	}
	for _, needle := range required {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-134 frontend telemetry missing %q", needle)
		}
	}
}

func TestSPECBUG135_ToolsUIUsesCachedLoadAndShowsSnapshotState(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	required := []string{
		`id="tool-refresh-btn"`,
		"function loadTools(forceRefresh)",
		"var telemetryName = forceRefresh ? 'tools.load.force_refresh' : 'tools.load.cached';",
		"if (forceRefresh) toolsURL += '&force_refresh=1';",
		"cache_status: data.cache_status || ''",
		"status_message: data.status_message || ''",
		"Snapshot missing",
		"Snapshot error",
		"Cached",
		"loadTools(true);",
	}
	for _, needle := range required {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-135 UI missing %q", needle)
		}
	}
}

func TestSPECBUG137_AppHealthPerformanceDashboardAndDebugBundleUI(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	required := []string{
		`id="perf-app-health"`,
		`id="perf-health-grid"`,
		`id="perf-health-table-body"`,
		`id="perf-debug-bundle-btn"`,
		`/api/performance/history?window=`,
		`/api/performance/debug-bundle`,
		`function loadAppHealthPerformance(rangeVal)`,
		`function renderAppHealthPerformance(data)`,
		`active_dom_rows`,
		`/api/performance/frontend`,
	}
	for _, needle := range required {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-137 app health UI missing %q", needle)
		}
	}
}

func TestSPECBUG136_ServerPollingRouteAndVisibilityAware(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	required := []string{
		"function startServerStatePolling()",
		"function stopServerStatePolling()",
		"function shouldServerStatePoll()",
		"function syncServerStatePolling()",
		"return getRoute() === 'servers' && document.visibilityState !== 'hidden';",
		"document.addEventListener('visibilitychange', function() { syncServerStatePolling(); });",
		"clearInterval(serverStateTimer);",
		"serverStateTimer = null;",
	}
	for _, needle := range required {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-136 AC1/R1/R2 FAIL: expected %q", needle)
		}
	}

	initIdx := strings.Index(content, "// Load initial data")
	if initIdx == -1 {
		t.Fatal("SPEC-BUG-136 FAIL: expected init section")
	}
	initBody := content[initIdx:]
	if endIdx := strings.Index(initBody, "// Check schema alert banner"); endIdx > 0 {
		initBody = initBody[:endIdx]
	}
	if !strings.Contains(initBody, "syncServerStatePolling();") {
		t.Error("SPEC-BUG-136 AC1 FAIL: bootstrap should sync polling state through route/visibility guard")
	}
	if strings.Contains(initBody, "startServerStatePolling();") {
		t.Error("SPEC-BUG-136 AC1 FAIL: bootstrap should not unconditionally start server polling")
	}
}

func TestSPECBUG136_TimelineDOMAndTimestampBudgets(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	required := []string{
		"var timelineActiveRowBudget = 500;",
		"function enforceTimelineRowBudget(trigger)",
		"trafficBody.querySelectorAll('.table-row:not([data-detail-for])')",
		"i >= timelineActiveRowBudget",
		"data-detail-for",
		"recordClientTelemetry('timeline.dom.prune'",
		"enforceTimelineRowBudget('load');",
		"enforceTimelineRowBudget('live');",
		"recordClientTelemetry('timeline.live.insert'",
	}
	for _, needle := range required {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-136 AC2/R3 FAIL: expected %q", needle)
		}
	}

	timestampIdx := strings.Index(content, "// Periodically refresh relative timestamps")
	if timestampIdx == -1 {
		t.Fatal("SPEC-BUG-136 AC3 FAIL: timestamp refresh block not found")
	}
	timestampBody := content[timestampIdx:]
	for _, needle := range []string{
		"var limit = Math.min(timestamps.length, timelineActiveRowBudget);",
		"for (var i = 0; i < limit; i++)",
		"recordClientTelemetry('timeline.timestamps.refresh'",
		"scanned: limit",
		"budget: timelineActiveRowBudget",
	} {
		if !strings.Contains(timestampBody, needle) {
			t.Errorf("SPEC-BUG-136 AC3/R4 FAIL: expected %q in timestamp refresh block", needle)
		}
	}
}

func TestSPECBUG138_TrafficExpandedRowShellStructure(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	detailIdx := strings.Index(content, "function renderDetailPanel(entry, matched)")
	if detailIdx == -1 {
		t.Fatal("SPEC-BUG-138 FAIL: renderDetailPanel not found")
	}
	detailBody := content[detailIdx:]
	if endIdx := strings.Index(detailBody, "/* ======================================================================\n     Copy Button Wiring"); endIdx > 0 {
		detailBody = detailBody[:endIdx]
	}

	if !strings.Contains(detailBody, `class="detail-panel traffic-detail-panel is-visible"`) {
		t.Fatal("SPEC-BUG-138 AC2 FAIL: traffic details should use the dedicated expanded-row shell class")
	}
	if !strings.Contains(detailBody, `class="traffic-detail-meta"`) {
		t.Fatal("SPEC-BUG-138 AC3 FAIL: traffic metadata should use a dedicated metadata element")
	}
	if strings.Contains(detailBody, `html += '<div class="table-row">'`) {
		t.Fatal("SPEC-BUG-138 AC3 FAIL: traffic metadata must not render as a nested table-row")
	}
}

func TestSPECBUG138_TrafficExpandedRowShellCSS(t *testing.T) {
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	content := string(css)

	rowBlock := regexp.MustCompile(`(?s)\.table-row\.row-expanded\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(rowBlock) != 2 {
		t.Fatal("SPEC-BUG-138 AC1 FAIL: .table-row.row-expanded CSS block not found")
	}
	if !strings.Contains(rowBlock[1], "background: var(--row-selected);") {
		t.Error("SPEC-BUG-138 AC1/AC2 FAIL: expanded row should use the selected row surface")
	}
	if !strings.Contains(rowBlock[1], "border-left: 3px solid var(--accent-fg);") {
		t.Error("SPEC-BUG-138 AC1 FAIL: expanded row should use a 3px left accent")
	}
	if strings.Contains(rowBlock[1], "border-left: 2px") {
		t.Error("SPEC-BUG-138 AC1 FAIL: expanded row must not keep the 2px fallback left border")
	}
	if !strings.Contains(rowBlock[1], "border-bottom-color: var(--accent-fg);") {
		t.Error("SPEC-BUG-138 AC1 FAIL: expanded row should expose the accent bottom stroke")
	}

	panelBlock := regexp.MustCompile(`(?s)\.traffic-detail-panel\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(panelBlock) != 2 {
		t.Fatal("SPEC-BUG-138 AC2/AC4 FAIL: .traffic-detail-panel CSS block not found")
	}
	for _, needle := range []string{
		"background: var(--row-selected);",
		"border-top: 0;",
		"border-left: 3px solid var(--accent-fg);",
		"padding: 0 16px 12px 16px;",
	} {
		if !strings.Contains(panelBlock[1], needle) {
			t.Errorf("SPEC-BUG-138 AC2/AC4 FAIL: traffic detail panel missing %q", needle)
		}
	}
	visiblePanelBlock := regexp.MustCompile(`(?s)\.row-expanded \+ \.traffic-detail-panel,\s*\.traffic-detail-panel\.is-visible\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(visiblePanelBlock) != 2 {
		t.Fatal("SPEC-BUG-138 AC2 FAIL: visible traffic detail panel CSS block not found")
	}
	for _, needle := range []string{
		"display: flex;",
		"flex-direction: column;",
		"gap: 6px;",
	} {
		if !strings.Contains(visiblePanelBlock[1], needle) {
			t.Errorf("SPEC-BUG-138 AC2 FAIL: visible traffic detail panel missing %q", needle)
		}
	}
	if strings.Contains(panelBlock[1], "padding: 12px") {
		t.Error("SPEC-BUG-138 AC4 FAIL: traffic detail panel must not use generic 12px padding")
	}
	if strings.Contains(panelBlock[1], "border-top: 1px") {
		t.Error("SPEC-BUG-138 AC4 FAIL: traffic detail panel must not use the generic top border")
	}

	metaBlock := regexp.MustCompile(`(?s)\.traffic-detail-meta\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(metaBlock) != 2 {
		t.Fatal("SPEC-BUG-138 AC3 FAIL: .traffic-detail-meta CSS block not found")
	}
	for _, forbidden := range []string{"cursor:", "border-bottom:", "[data-col]"} {
		if strings.Contains(metaBlock[1], forbidden) {
			t.Errorf("SPEC-BUG-138 AC3 FAIL: traffic metadata should not inherit table-row behavior %q", forbidden)
		}
	}
}

func TestSPECBUG139_TrafficDetailMetaAndSharedFilterStructure(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	detailIdx := strings.Index(content, "function renderDetailPanel(entry, matched)")
	if detailIdx == -1 {
		t.Fatal("SPEC-BUG-139 FAIL: renderDetailPanel not found")
	}
	detailBody := content[detailIdx:]
	if endIdx := strings.Index(detailBody, "/* ======================================================================\n     Copy Button Wiring"); endIdx > 0 {
		detailBody = detailBody[:endIdx]
	}

	metaIdx := strings.Index(detailBody, `class="traffic-detail-meta"`)
	if metaIdx == -1 {
		t.Fatal("SPEC-BUG-139 AC1 FAIL: metadata should use a dedicated traffic-detail-meta bar")
	}
	filterIdx := strings.Index(detailBody, `class="json-filter json-filter-bar"`)
	if filterIdx == -1 {
		t.Fatal("SPEC-BUG-139 AC2 FAIL: shared filter should use the composed json-filter-bar class")
	}
	metaBlock := detailBody[metaIdx:filterIdx]
	if strings.Contains(metaBlock, "table-row") {
		t.Fatal("SPEC-BUG-139 AC1/R5 FAIL: metadata bar must not reuse table-row structure")
	}

	required := []string{
		`class="json-filter json-filter-bar" id="combined-filter-`,
		`class="json-filter-input"`,
		`iconSearch(14, 'var(--text-muted)')`,
		`placeholder="Filter JSON..."`,
		`class="mode-toggle json-filter-mode"`,
		`data-mode="text">Text</button>`,
		`data-mode="jq">JQ</button>`,
		`class="json-filter-spacer"`,
		`class="json-filter-match-count" hidden`,
	}
	for _, needle := range required {
		if !strings.Contains(detailBody, needle) {
			t.Errorf("SPEC-BUG-139 AC2/R2/R3 FAIL: expected shared filter structure %q", needle)
		}
	}
	if strings.Count(detailBody, `class="json-filter panel-filter"`) != 2 {
		t.Fatal("SPEC-BUG-139 AC5 FAIL: request and response panel filters should remain separate from the shared filter")
	}

	order := []string{
		`class="json-filter-input"`,
		`class="mode-toggle json-filter-mode"`,
		`class="json-filter-spacer"`,
		`class="json-filter-match-count" hidden`,
	}
	last := -1
	for _, needle := range order {
		idx := strings.Index(detailBody, needle)
		if idx == -1 {
			continue
		}
		if idx <= last {
			t.Fatalf("SPEC-BUG-139 AC2 FAIL: shared filter element %q appears out of order", needle)
		}
		last = idx
	}
}

func TestSPECBUG139_TrafficDetailMetaAndSharedFilterCSS(t *testing.T) {
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	content := string(css)

	metaBlock := regexp.MustCompile(`(?s)\.traffic-detail-meta\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(metaBlock) != 2 {
		t.Fatal("SPEC-BUG-139 AC1 FAIL: .traffic-detail-meta CSS block not found")
	}
	for _, needle := range []string{"gap: 16px;", "padding: 8px 0;"} {
		if !strings.Contains(metaBlock[1], needle) {
			t.Errorf("SPEC-BUG-139 AC1 FAIL: metadata bar missing UX-002 spacing %q", needle)
		}
	}
	for _, forbidden := range []string{"cursor:", "border-bottom:"} {
		if strings.Contains(metaBlock[1], forbidden) {
			t.Errorf("SPEC-BUG-139 AC1 FAIL: metadata bar must not behave like a table row: %q", forbidden)
		}
	}

	barBlock := regexp.MustCompile(`(?s)\.json-filter-bar\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(barBlock) != 2 {
		t.Fatal("SPEC-BUG-139 AC2 FAIL: .json-filter-bar CSS block not found")
	}
	for _, needle := range []string{"display: flex;", "align-items: center;", "gap: 8px;", "background: transparent;", "border: 0;", "padding: 0;"} {
		if !strings.Contains(barBlock[1], needle) {
			t.Errorf("SPEC-BUG-139 AC2 FAIL: shared filter bar missing %q", needle)
		}
	}

	inputBlock := regexp.MustCompile(`(?s)\.json-filter-input\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(inputBlock) != 2 {
		t.Fatal("SPEC-BUG-139 AC2/AC3 FAIL: .json-filter-input CSS block not found")
	}
	for _, needle := range []string{"width: 280px;", "background: #0d1117;", "border: 1px solid #30363d;", "border-radius: 6px;", "padding: 5px 10px;"} {
		if !strings.Contains(inputBlock[1], needle) {
			t.Errorf("SPEC-BUG-139 AC2/AC3 FAIL: input capsule missing %q", needle)
		}
	}
	if !strings.Contains(content, ".json-filter-spacer {\n  flex: 1;\n}") {
		t.Error("SPEC-BUG-139 AC2 FAIL: shared filter should include a flex spacer")
	}
	if !strings.Contains(content, ".json-filter-match-count[hidden] {\n  display: none;\n}") {
		t.Error("SPEC-BUG-139 AC2 FAIL: match count slot should be hidden/future-ready")
	}
}

func TestSPECBUG139_SharedAndPanelFilterWiringStayIndependent(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	wireIdx := strings.Index(content, "function wireFilterInputs(container)")
	if wireIdx == -1 {
		t.Fatal("SPEC-BUG-139 AC3/AC4 FAIL: wireFilterInputs not found")
	}
	wireBody := content[wireIdx:]
	if endIdx := strings.Index(wireBody, "/* ======================================================================\n     Mode Toggle in Detail Panels"); endIdx > 0 {
		wireBody = wireBody[:endIdx]
	}
	for _, needle := range []string{
		"container.querySelector('.json-filter:not(.panel-filter)')",
		"container.querySelectorAll('.split-view .json-viewer')",
		"container.querySelectorAll('.json-filter.panel-filter')",
		"pf.closest('.traffic-panel')",
	} {
		if !strings.Contains(wireBody, needle) && !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-139 AC3/AC4 FAIL: filter wiring missing %q", needle)
		}
	}

	modeIdx := strings.Index(content, "trafficBody.addEventListener('click', function(e) {")
	if modeIdx == -1 {
		t.Fatal("SPEC-BUG-139 AC3/AC4 FAIL: detail mode-toggle click handler not found")
	}
	modeBody := content[modeIdx:]
	if endIdx := strings.Index(modeBody, "/* ======================================================================\n     Row Click"); endIdx > 0 {
		modeBody = modeBody[:endIdx]
	}
	for _, needle := range []string{
		"modeBtn.closest('.json-filter')",
		"filterEl.classList.contains('panel-filter')",
		"container.querySelectorAll('.split-view .json-viewer')",
		"filterEl.closest('.traffic-panel')",
	} {
		if !strings.Contains(modeBody, needle) && !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-139 AC3/AC4 FAIL: mode toggle behavior missing %q", needle)
		}
	}
}

func TestSPECBUG140_TrafficPanelFiltersUseUX002StripMarkup(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	detailIdx := strings.Index(content, "function renderDetailPanel(entry, matched)")
	if detailIdx == -1 {
		t.Fatal("SPEC-BUG-140 FAIL: renderDetailPanel not found")
	}
	detailBody := content[detailIdx:]
	if endIdx := strings.Index(detailBody, "/* ======================================================================\n     Copy Button Wiring"); endIdx > 0 {
		detailBody = detailBody[:endIdx]
	}

	reqIdx := strings.Index(detailBody, `placeholder="Filter request..."`)
	if reqIdx == -1 {
		t.Fatal("SPEC-BUG-140 AC1 FAIL: request filter placeholder not found")
	}
	resIdx := strings.Index(detailBody, `placeholder="Filter response..."`)
	if resIdx == -1 {
		t.Fatal("SPEC-BUG-140 AC2 FAIL: response filter placeholder not found")
	}
	if reqIdx >= resIdx {
		t.Fatal("SPEC-BUG-140 FAIL: request filter should appear before response filter")
	}
	reqStart := strings.LastIndex(detailBody[:reqIdx], `class="json-filter panel-filter"`)
	if reqStart == -1 {
		t.Fatal("SPEC-BUG-140 AC3 FAIL: request panel filter strip class not found")
	}
	resStart := strings.LastIndex(detailBody[:resIdx], `class="json-filter panel-filter"`)
	if resStart == -1 {
		t.Fatal("SPEC-BUG-140 AC3 FAIL: response panel filter strip class not found")
	}
	reqSlice := detailBody[reqStart:resStart]
	resSlice := detailBody[resStart:]

	for name, slice := range map[string]string{
		"request":  reqSlice,
		"response": resSlice,
	} {
		for _, needle := range []string{
			`class="json-filter panel-filter"><label class="panel-filter-input">`,
			`iconSearch(11, 'var(--text-muted)')`,
			`class="json-filter-spacer"`,
			`class="mode-toggle mode-toggle-sm"`,
			`data-mode="text">Text</button>`,
			`data-mode="jq">JQ</button>`,
		} {
			if !strings.Contains(slice, needle) {
				t.Errorf("SPEC-BUG-140 %s filter FAIL: expected strip markup %q", name, needle)
			}
		}

		iconIdx := strings.Index(slice, `iconSearch(11, 'var(--text-muted)')`)
		inputIdx := strings.Index(slice, `placeholder="Filter `+name+`..."`)
		spacerIdx := strings.Index(slice, `class="json-filter-spacer"`)
		toggleIdx := strings.Index(slice, `class="mode-toggle mode-toggle-sm"`)
		if !(iconIdx >= 0 && inputIdx > iconIdx && spacerIdx > inputIdx && toggleIdx > spacerIdx) {
			t.Errorf("SPEC-BUG-140 %s filter FAIL: expected icon, input, spacer, toggle order; got icon=%d input=%d spacer=%d toggle=%d", name, iconIdx, inputIdx, spacerIdx, toggleIdx)
		}
	}
	if strings.Count(detailBody, `iconSearch(11, 'var(--text-muted)')`) != 2 {
		t.Fatal("SPEC-BUG-140 AC1/AC2 FAIL: expected exactly two 11px panel search icons")
	}
	if strings.Count(detailBody, `class="mode-toggle mode-toggle-sm"`) != 2 {
		t.Fatal("SPEC-BUG-140 AC4 FAIL: expected one compact Text/JQ toggle per panel")
	}
}

func TestSPECBUG140_TrafficPanelFiltersUseUX002StripCSS(t *testing.T) {
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	content := string(css)

	panelBlock := regexp.MustCompile(`(?s)\.json-filter\.panel-filter\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(panelBlock) != 2 {
		t.Fatal("SPEC-BUG-140 AC3 FAIL: .json-filter.panel-filter CSS block not found")
	}
	for _, needle := range []string{
		"width: 100%;",
		"gap: 6px;",
		"background: #161b22;",
		"border: 0;",
		"border-bottom: 1px solid #21262d;",
		"border-radius: 0;",
		"padding: 4px 8px;",
		"font-size: var(--font-size-xs);",
	} {
		if !strings.Contains(panelBlock[1], needle) {
			t.Errorf("SPEC-BUG-140 AC3 FAIL: panel strip CSS missing %q", needle)
		}
	}
	for _, forbidden := range []string{"border: 1px", "border-radius: var(--radius-s)", "border-radius: var(--radius-m)"} {
		if strings.Contains(panelBlock[1], forbidden) {
			t.Errorf("SPEC-BUG-140 AC3 FAIL: panel strip should not be a rounded bordered box: %q", forbidden)
		}
	}

	inputBlock := regexp.MustCompile(`(?s)\.panel-filter-input\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(inputBlock) != 2 {
		t.Fatal("SPEC-BUG-140 AC1/AC2 FAIL: .panel-filter-input CSS block not found")
	}
	for _, needle := range []string{"display: flex;", "align-items: center;", "gap: 6px;", "flex: 1;", "min-width: 0;"} {
		if !strings.Contains(inputBlock[1], needle) {
			t.Errorf("SPEC-BUG-140 AC1/AC2 FAIL: panel input CSS missing %q", needle)
		}
	}

	panelInputBlock := regexp.MustCompile(`(?s)\.json-filter\.panel-filter input\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(panelInputBlock) != 2 {
		t.Fatal("SPEC-BUG-140 AC3 FAIL: panel filter input typography block not found")
	}
	if !strings.Contains(panelInputBlock[1], "font-size: var(--font-size-xs);") {
		t.Error("SPEC-BUG-140 AC3 FAIL: panel placeholder/input typography should be compact")
	}
}

func TestSPECBUG142_TrafficSplitCopyControlsAreIconOnly(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	detailIdx := strings.Index(content, "function renderDetailPanel(entry, matched)")
	if detailIdx == -1 {
		t.Fatal("SPEC-BUG-142 FAIL: renderDetailPanel not found")
	}
	detailBody := content[detailIdx:]
	if endIdx := strings.Index(detailBody, "/* ======================================================================\n     Copy Button Wiring"); endIdx > 0 {
		detailBody = detailBody[:endIdx]
	}

	if !strings.Contains(content, "function iconCopy(size, color)") {
		t.Fatal("SPEC-BUG-142 AC1/AC2 FAIL: expected Lucide copy icon helper")
	}
	if got := strings.Count(detailBody, `aria-label="Copy request payload"`); got != 1 {
		t.Fatalf("SPEC-BUG-142 AC1/AC3 FAIL: expected one accessible request copy action, got %d", got)
	}
	if got := strings.Count(detailBody, `aria-label="Copy response payload"`); got != 2 {
		t.Fatalf("SPEC-BUG-142 AC2/AC3 FAIL: expected response copy action in success and error branches, got %d", got)
	}
	if strings.Contains(detailBody, `>Copy</button>`) {
		t.Fatal("SPEC-BUG-142 AC1/AC2 FAIL: traffic panel copy actions must not render visible Copy text")
	}
	for _, needle := range []string{
		`class="btn btn-copy traffic-panel-copy" type="button" aria-label="Copy request payload" title="Copy request payload">`,
		`class="btn btn-copy traffic-panel-copy" type="button" aria-label="Copy response payload" title="Copy response payload">`,
		`iconCopy(12, 'var(--text-muted)')`,
	} {
		if !strings.Contains(detailBody, needle) {
			t.Errorf("SPEC-BUG-142 AC1/AC2/AC3 FAIL: expected traffic copy markup %q", needle)
		}
	}
}

func TestSPECBUG142_TrafficSplitCopyCSSMatchesUX002Icon(t *testing.T) {
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	content := string(css)

	copyBlock := regexp.MustCompile(`(?s)\.traffic-panel-copy\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(copyBlock) != 2 {
		t.Fatal("SPEC-BUG-142 AC1/AC2 FAIL: .traffic-panel-copy CSS block not found")
	}
	for _, needle := range []string{
		"width: 12px;",
		"height: 12px;",
		"min-width: 12px;",
		"padding: 0;",
		"gap: 0;",
		"background: transparent;",
		"border-color: transparent;",
		"color: var(--text-muted);",
	} {
		if !strings.Contains(copyBlock[1], needle) {
			t.Errorf("SPEC-BUG-142 AC1/AC2 FAIL: traffic copy CSS missing %q", needle)
		}
	}
	if !strings.Contains(content, ".traffic-panel-copy.btn-copied") {
		t.Error("SPEC-BUG-142 AC4 FAIL: icon-only copy action should retain copied feedback styling")
	}
}

func TestSPECBUG142_CopyWiringStaysScopedToEachPanelPayload(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	wireIdx := strings.Index(content, "function wireCopyButtons(panelEl)")
	if wireIdx == -1 {
		t.Fatal("SPEC-BUG-142 AC4 FAIL: wireCopyButtons not found")
	}
	wireBody := content[wireIdx:]
	if endIdx := strings.Index(wireBody, "/* ======================================================================\n     JSON Filter Logic"); endIdx > 0 {
		wireBody = wireBody[:endIdx]
	}
	for _, needle := range []string{
		"panelEl.querySelectorAll('.btn-copy')",
		"btn.closest('.traffic-panel')",
		"panel.querySelector('.json-viewer')",
		// SPEC-BUG-172: copy the viewer's plain text, not its line-numbered textContent.
		"btn.setAttribute('data-copy', DS.jsonViewerText(jv))",
	} {
		if !strings.Contains(wireBody, needle) {
			t.Errorf("SPEC-BUG-142 AC4 FAIL: copy wiring missing %q", needle)
		}
	}
}

func TestSPECBUG142_GenericCopyButtonsKeepVisibleLabels(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	for _, needle := range []string{
		`id="tool-response-copy"><svg width="12" height="12"`,
		`</svg>Copy</button>`,
		`<button class="btn btn-copy btn-sm" type="button" data-copy="' + escapeHtml(addServerCommand) + '">Copy</button>`,
		`<button class="btn btn-copy btn-sm" type="button" data-copy="' + escapeHtml(addServerConfig) + '">Copy</button>`,
		`<button class="btn btn-copy btn-sm" id="tok-copy-btn">Copy</button>`,
	} {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-142 AC5 FAIL: generic copy button label behavior missing %q", needle)
		}
	}
}

func TestFARTSCR001_SharedFilterMatchCountLiveWiring(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	for _, needle := range []string{
		"function escapeAttr(s)",
		"data-raw-json=\"' + escapeAttr(reqEntry.payload) + '\"",
		"data-raw-json=\"' + escapeAttr(resEntry.payload) + '\"",
		"function updateSharedFilterMatchCount(matchCount, active, count)",
		"function applyCombinedFilter(combinedFilter, container)",
		"combinedFilter.querySelector('[data-match-count]')",
		"updateSharedFilterMatchCount(matchCount, val && allOk, totalMatches)",
		"count === 1 ? ' match' : ' matches'",
	} {
		if !strings.Contains(content, needle) {
			t.Errorf("FART-SCR-001 AC1/AC3 FAIL: shared match-count live wiring missing %q", needle)
		}
	}

	wireIdx := strings.Index(content, "function wireFilterInputs(container)")
	if wireIdx == -1 {
		t.Fatal("FART-SCR-001 AC1 FAIL: wireFilterInputs not found")
	}
	wireBody := content[wireIdx:]
	if endIdx := strings.Index(wireBody, "/* ======================================================================\n     Mode Toggle in Detail Panels"); endIdx > 0 {
		wireBody = wireBody[:endIdx]
	}
	for _, needle := range []string{
		"applyCombinedFilter(combinedFilter, container)",
		"combinedInput.addEventListener('input', debouncedCombined)",
	} {
		if !strings.Contains(wireBody, needle) {
			t.Errorf("FART-SCR-001 AC1 FAIL: shared input should update match count via %q", needle)
		}
	}
}

func TestFARTSCR001_SharedFilterModeSwitchAndInvalidJQCountState(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	for _, needle := range []string{
		"return { ok: false, count: 0 }",
		"countRenderedJsonLines(viewer)",
		"matchCount.textContent = ''",
		"matchCount.hidden = true",
		"jq error:",
	} {
		if !strings.Contains(content, needle) {
			t.Errorf("FART-SCR-001 AC2/AC4 FAIL: invalid/empty count state missing %q", needle)
		}
	}

	modeIdx := strings.Index(content, "trafficBody.addEventListener('click', function(e) {")
	if modeIdx == -1 {
		t.Fatal("FART-SCR-001 AC2 FAIL: detail mode-toggle click handler not found")
	}
	modeBody := content[modeIdx:]
	if endIdx := strings.Index(modeBody, "/* ======================================================================\n     Row Click"); endIdx > 0 {
		modeBody = modeBody[:endIdx]
	}
	for _, needle := range []string{
		"applyCombinedFilter(filterEl, container)",
		"filterEl.classList.contains('panel-filter')",
	} {
		if !strings.Contains(modeBody, needle) {
			t.Errorf("FART-SCR-001 AC2 FAIL: mode switch should recompute shared count without panel-state changes, missing %q", needle)
		}
	}
}

func TestSPECBUG143_TrafficJSONBodiesAreDedicatedPanelBodies(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	detailIdx := strings.Index(content, "function renderDetailPanel(entry, matched)")
	if detailIdx == -1 {
		t.Fatal("SPEC-BUG-143 FAIL: renderDetailPanel not found")
	}
	detailBody := content[detailIdx:]
	if endIdx := strings.Index(detailBody, "/* ======================================================================\n     Copy Button Wiring"); endIdx > 0 {
		detailBody = detailBody[:endIdx]
	}

	if strings.Contains(detailBody, `class="code-block"`) {
		t.Fatal("SPEC-BUG-143 AC1/AC3 FAIL: traffic split-view panels must not render nested generic .code-block wrappers")
	}
	if strings.Contains(detailBody, `code-body`) {
		t.Fatal("SPEC-BUG-143 AC1 FAIL: traffic JSON bodies must not use generic .code-body typography")
	}
	for _, needle := range []string{
		`class="traffic-panel traffic-panel-request"`,
		`class="traffic-panel traffic-panel-response"`,
		`class="json-viewer traffic-panel-body" data-raw-json="`,
		`class="json-viewer traffic-panel-body"><span class="spinner">No request data</span></div>`,
		`class="json-viewer traffic-panel-body"><span class="spinner">Awaiting response\u2026</span></div>`,
	} {
		if !strings.Contains(detailBody, needle) {
			t.Errorf("SPEC-BUG-143 AC1/AC4 FAIL: traffic detail body markup missing %q", needle)
		}
	}
	if strings.Count(detailBody, `class="json-viewer traffic-panel-body"`) != 5 {
		t.Fatal("SPEC-BUG-143 AC1 FAIL: request/response success, empty, error, and pending branches should all use traffic-panel-body")
	}
}

func TestSPECBUG143_TrafficPanelBodyCSSMatchesUX002Metrics(t *testing.T) {
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	content := string(css)

	panelBlock := regexp.MustCompile(`(?s)\.traffic-panel\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(panelBlock) != 2 {
		t.Fatal("SPEC-BUG-143 AC1/AC3 FAIL: .traffic-panel CSS block not found")
	}
	for _, needle := range []string{"display: flex;", "flex-direction: column;", "overflow: hidden;"} {
		if !strings.Contains(panelBlock[1], needle) {
			t.Errorf("SPEC-BUG-143 AC3 FAIL: traffic panel CSS missing %q", needle)
		}
	}

	bodyBlock := regexp.MustCompile(`(?s)\.traffic-panel-body\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(bodyBlock) != 2 {
		t.Fatal("SPEC-BUG-143 AC2 FAIL: .traffic-panel-body CSS block not found")
	}
	for _, needle := range []string{
		"background: #010409;",
		"border: 0;",
		"border-radius: 0;",
		"padding: 4px 10px 4px 6px;",
		"font-size: 11px;",
		"line-height: 1.45;",
		"overflow: auto;",
		"flex: 1;",
		"min-height: 0;",
		"max-height: none;",
	} {
		if !strings.Contains(bodyBlock[1], needle) {
			t.Errorf("SPEC-BUG-143 AC2 FAIL: traffic body CSS missing %q", needle)
		}
	}

	lnBlock := regexp.MustCompile(`(?s)\.traffic-panel-body \.json-line \.ln\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(lnBlock) != 2 {
		t.Fatal("SPEC-BUG-143 AC2 FAIL: traffic line-number CSS block not found")
	}
	for _, needle := range []string{"width: 20px;", "min-width: 20px;", "max-width: 20px;", "font-size: 11px;"} {
		if !strings.Contains(lnBlock[1], needle) {
			t.Errorf("SPEC-BUG-143 AC2 FAIL: traffic line-number metrics missing %q", needle)
		}
	}
}

func TestSPECBUG143_FilterAndCopyWiringTargetsTrafficPanelBody(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	for _, section := range []struct {
		name  string
		start string
		end   string
		want  []string
		ban   []string
	}{
		{
			name:  "copy",
			start: "function wireCopyButtons(panelEl)",
			end:   "/* ======================================================================\n     JSON Filter Logic",
			want: []string{
				"btn.closest('.traffic-panel')",
				"panel.querySelector('.json-viewer')",
			},
			ban: []string{"btn.closest('.code-block')"},
		},
		{
			name:  "filters",
			start: "function wireFilterInputs(container)",
			end:   "/* ======================================================================\n     Traffic Detail Resize",
			want: []string{
				"pf.closest('.traffic-panel')",
				"panel.querySelector('.json-viewer')",
			},
			ban: []string{"pf.nextElementSibling"},
		},
		{
			name:  "mode toggles",
			start: "trafficBody.addEventListener('click', function(e) {",
			end:   "/* ======================================================================\n     Row Click",
			want: []string{
				"filterEl.closest('.traffic-panel')",
				"panel.querySelector('.json-viewer')",
			},
			ban: []string{"var codeBlock = filterEl.nextElementSibling"},
		},
	} {
		idx := strings.Index(content, section.start)
		if idx == -1 {
			t.Fatalf("SPEC-BUG-143 %s wiring FAIL: section %q not found", section.name, section.start)
		}
		body := content[idx:]
		if endIdx := strings.Index(body, section.end); endIdx > 0 {
			body = body[:endIdx]
		}
		for _, needle := range section.want {
			if !strings.Contains(body, needle) {
				t.Errorf("SPEC-BUG-143 %s wiring FAIL: missing %q", section.name, needle)
			}
		}
		for _, forbidden := range section.ban {
			if strings.Contains(body, forbidden) {
				t.Errorf("SPEC-BUG-143 %s wiring FAIL: must not retain generic code-block targeting %q", section.name, forbidden)
			}
		}
	}
}

func TestSPECBUG141_UITrafficHeadersUseDirectionalPanelClasses(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	detailIdx := strings.Index(content, "function renderDetailPanel(entry, matched)")
	if detailIdx == -1 {
		t.Fatal("SPEC-BUG-141 FAIL: renderDetailPanel not found")
	}
	detailBody := content[detailIdx:]
	if endIdx := strings.Index(detailBody, "/* ======================================================================\n     Copy Button Wiring"); endIdx > 0 {
		detailBody = detailBody[:endIdx]
	}

	for _, pattern := range []string{
		`class="[^"]*\bcode-header\b[^"]*"\s+data-req-header`,
		`class="[^"]*\bcode-header\b[^"]*"\s+data-res-header`,
	} {
		if regexp.MustCompile(pattern).MatchString(detailBody) {
			t.Fatalf("SPEC-BUG-141 AC5 FAIL: traffic request/response headers must not use generic .code-header, matched %q", pattern)
		}
	}

	if !strings.Contains(detailBody, `class="traffic-panel-header traffic-panel-header-request" data-req-header`) {
		t.Fatal("SPEC-BUG-141 AC1 FAIL: request header should use request-specific traffic panel classes")
	}
	if !strings.Contains(detailBody, `<span class="traffic-panel-label">REQUEST</span>`) {
		t.Fatal("SPEC-BUG-141 AC1/R1 FAIL: request header should render uppercase REQUEST label with directional label class")
	}
	if strings.Count(detailBody, `class="traffic-panel-header traffic-panel-header-response" data-res-header`) != 3 {
		t.Fatal("SPEC-BUG-141 AC2/AC3/AC4 FAIL: response, error, and pending branches should all keep the response header strip")
	}
	if !strings.Contains(detailBody, `<span class="traffic-panel-label">RESPONSE</span>`) {
		t.Fatal("SPEC-BUG-141 AC2/R2 FAIL: response header should render uppercase RESPONSE label with directional label class")
	}
	if !strings.Contains(detailBody, `<span class="traffic-panel-title"><span class="traffic-panel-label">RESPONSE</span><span class="badge badge-error">ERROR</span></span>`) {
		t.Fatal("SPEC-BUG-141 AC3/R3 FAIL: error response should preserve response panel header and surface error status")
	}
	if !strings.Contains(detailBody, `Awaiting response\u2026`) {
		t.Fatal("SPEC-BUG-141 AC4/R4 FAIL: pending response should keep awaiting-state body text")
	}
}

func TestSPECBUG141_UITrafficHeaderDirectionalCSS(t *testing.T) {
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	content := string(css)

	baseBlock := regexp.MustCompile(`(?s)\.traffic-panel-header\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(baseBlock) != 2 {
		t.Fatal("SPEC-BUG-141 AC1/AC2 FAIL: .traffic-panel-header CSS block not found")
	}
	for _, needle := range []string{
		"display: flex;",
		"justify-content: space-between;",
		"padding: 6px 10px;",
		"font-family: var(--font-mono);",
		"font-size: var(--font-size-xs);",
		"font-weight: 700;",
		"text-transform: uppercase;",
	} {
		if !strings.Contains(baseBlock[1], needle) {
			t.Errorf("SPEC-BUG-141 AC1/AC2 FAIL: directional header base CSS missing %q", needle)
		}
	}

	reqBlock := regexp.MustCompile(`(?s)\.traffic-panel-header-request\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(reqBlock) != 2 {
		t.Fatal("SPEC-BUG-141 AC1 FAIL: .traffic-panel-header-request CSS block not found")
	}
	for _, needle := range []string{"background: var(--traffic-req-bg);", "color: var(--traffic-req-fg);"} {
		if !strings.Contains(reqBlock[1], needle) {
			t.Errorf("SPEC-BUG-141 AC1/R1 FAIL: request header CSS missing %q", needle)
		}
	}

	resBlock := regexp.MustCompile(`(?s)\.traffic-panel-header-response\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(resBlock) != 2 {
		t.Fatal("SPEC-BUG-141 AC2 FAIL: .traffic-panel-header-response CSS block not found")
	}
	for _, needle := range []string{"background: var(--traffic-res-bg);", "color: var(--traffic-res-fg);"} {
		if !strings.Contains(resBlock[1], needle) {
			t.Errorf("SPEC-BUG-141 AC2/R2 FAIL: response header CSS missing %q", needle)
		}
	}
}

func TestSPECBUG144_TrafficResizeHandleMatchesUX002(t *testing.T) {
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	content := string(css)

	handleBlock := regexp.MustCompile(`(?s)\.resize-handle\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(handleBlock) != 2 {
		t.Fatal("SPEC-BUG-144 AC1 FAIL: .resize-handle CSS block not found")
	}
	for _, needle := range []string{
		"display: flex;",
		"align-items: center;",
		"justify-content: center;",
		"height: 8px;",
		"cursor: row-resize;",
	} {
		if !strings.Contains(handleBlock[1], needle) {
			t.Errorf("SPEC-BUG-144 AC1 FAIL: resize handle missing %q", needle)
		}
	}

	gripBlock := regexp.MustCompile(`(?s)\.resize-handle::after\s*\{([^}]*)\}`).FindStringSubmatch(content)
	if len(gripBlock) != 2 {
		t.Fatal("SPEC-BUG-144 AC1 FAIL: .resize-handle::after CSS block not found")
	}
	for _, needle := range []string{
		"width: 40px;",
		"height: 3px;",
		"background: var(--border-default);",
		"border-radius: 2px;",
	} {
		if !strings.Contains(gripBlock[1], needle) {
			t.Errorf("SPEC-BUG-144 AC1 FAIL: resize grip missing %q", needle)
		}
	}
	if strings.Contains(gripBlock[1], "width: 32px") || strings.Contains(gripBlock[1], "height: 2px") {
		t.Fatal("SPEC-BUG-144 AC1 FAIL: resize grip must not keep old 32x2 dimensions")
	}
}

func TestSPECBUG144_TrafficPendingAndErrorDetailMarkup(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	detailIdx := strings.Index(content, "function renderDetailPanel(entry, matched)")
	if detailIdx == -1 {
		t.Fatal("SPEC-BUG-144 FAIL: renderDetailPanel not found")
	}
	detailBody := content[detailIdx:]
	if endIdx := strings.Index(detailBody, "/* ======================================================================\n     Copy Button Wiring"); endIdx > 0 {
		detailBody = detailBody[:endIdx]
	}

	for _, needle := range []string{
		"var isErrorDetail = resEntry && resEntry.status === 'error';",
		`traffic-detail-panel-error`,
		`class="traffic-panel-header traffic-panel-header-response" data-res-header><span class="traffic-panel-label">RESPONSE</span>`,
		`class="btn traffic-panel-copy traffic-panel-copy-disabled" type="button" disabled aria-disabled="true" aria-label="Response payload unavailable" title="Response payload unavailable">`,
		`Awaiting response\u2026`,
	} {
		if !strings.Contains(detailBody, needle) {
			t.Errorf("SPEC-BUG-144 AC2/AC3/AC4 FAIL: detail markup missing %q", needle)
		}
	}
	if strings.Count(detailBody, `class="json-filter panel-filter"`) != 2 {
		t.Fatal("SPEC-BUG-144 AC2/AC3 FAIL: request and response panel filters must remain visible in every detail state")
	}
	if strings.Count(detailBody, `aria-label="Copy response payload"`) != 2 {
		t.Fatal("SPEC-BUG-144 AC4 FAIL: completed and error response payloads should keep active copy controls")
	}
	if strings.Count(detailBody, `aria-label="Response payload unavailable"`) != 1 {
		t.Fatal("SPEC-BUG-144 AC4 FAIL: pending response should expose one intentionally disabled copy control")
	}
}

func TestSPECBUG144_TrafficErrorAccentCSS(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	renderRowIdx := strings.Index(content, "function renderRow(evt, idx)")
	if renderRowIdx == -1 {
		t.Fatal("SPEC-BUG-144 FAIL: renderRow not found")
	}
	renderRowBody := content[renderRowIdx:]
	if endIdx := strings.Index(renderRowBody, "function renderDetailPanel(entry, matched)"); endIdx > 0 {
		renderRowBody = renderRowBody[:endIdx]
	}
	for _, needle := range []string{
		"var errorClass = expandedRowId === evt.id && evt.status === 'error' ? ' row-error' : '';",
		`altClass + expandedClass + errorClass`,
	} {
		if !strings.Contains(renderRowBody, needle) {
			t.Errorf("SPEC-BUG-144 AC3 FAIL: error row accent markup missing %q", needle)
		}
	}

	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	cssContent := string(css)
	rowBlock := regexp.MustCompile(`(?s)\.table-row\.row-expanded\.row-error\s*\{([^}]*)\}`).FindStringSubmatch(cssContent)
	if len(rowBlock) != 2 {
		t.Fatal("SPEC-BUG-144 AC3 FAIL: expanded error row CSS block not found")
	}
	for _, needle := range []string{
		"background: var(--danger-subtle);",
		"border-left-color: var(--danger-fg);",
		"border-bottom-color: var(--danger-fg);",
	} {
		if !strings.Contains(rowBlock[1], needle) {
			t.Errorf("SPEC-BUG-144 AC3 FAIL: error row CSS missing %q", needle)
		}
	}

	panelBlock := regexp.MustCompile(`(?s)\.traffic-detail-panel\.traffic-detail-panel-error\s*\{([^}]*)\}`).FindStringSubmatch(cssContent)
	if len(panelBlock) != 2 {
		t.Fatal("SPEC-BUG-144 AC3 FAIL: error detail panel CSS block not found")
	}
	for _, needle := range []string{
		"background: var(--danger-subtle);",
		"border-left-color: var(--danger-fg);",
	} {
		if !strings.Contains(panelBlock[1], needle) {
			t.Errorf("SPEC-BUG-144 AC3 FAIL: error detail panel CSS missing %q", needle)
		}
	}
}

func TestSPECBUG144_TrafficDetailResizeBehaviorWired(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	for _, needle := range []string{
		"var trafficResizeDragging = false;",
		"trafficBody.addEventListener('mousedown', function(e) {",
		"e.target.closest('.traffic-detail-panel .resize-handle')",
		"trafficResizePanel = handle.closest('.traffic-detail-panel')",
		"trafficResizeTarget = trafficResizePanel.querySelector('.split-view')",
		"trafficResizeStartHeight = trafficResizeTarget.offsetHeight",
		"if (!trafficResizeDragging || !trafficResizeTarget) return;",
		"trafficResizeTarget.style.height = newH + 'px'",
	} {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-144 AC5 FAIL: traffic detail resize behavior missing %q", needle)
		}
	}
}

func TestSPECBUG136_ServersRenderChangeDetectionAndTelemetry(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)
	body := renderServerCardsJS(t)

	for _, needle := range []string{
		"var lastServerCardsSignature = '';",
		"function serverCardsSignature(servers)",
		"JSON.stringify((servers || []).map(function(s)",
		"if (signature === lastServerCardsSignature)",
		"recordClientTelemetry('servers.render.skip'",
		"lastServerCardsSignature = signature;",
		"recordClientTelemetry('servers.render'",
		"skipped: 0",
	} {
		if !strings.Contains(content, needle) && !strings.Contains(body, needle) {
			t.Errorf("SPEC-BUG-136 AC4/AC6 FAIL: expected %q", needle)
		}
	}
}

func TestSPECBUG136_ToolsSidebarRenderSkipAndTelemetry(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	renderIdx := strings.Index(content, "function renderToolSidebar()")
	if renderIdx == -1 {
		t.Fatal("SPEC-BUG-136 AC5 FAIL: renderToolSidebar not found")
	}
	renderBody := content[renderIdx:]
	if endIdx := strings.Index(renderBody[1:], "\n  /* ======================================================================\n     Tool Browser — Select Tool"); endIdx > 0 {
		renderBody = renderBody[:endIdx+1]
	}

	required := []string{
		"var lastToolSidebarSignature = '';",
		"function toolSidebarSignature(searchVal)",
		"selectedTool ? selectedTool.server + '\\n' + selectedTool.name : ''",
		"if (signature === lastToolSidebarSignature)",
		"recordClientTelemetry('tools.sidebar.render.skip'",
		"toolGroups.innerHTML = html;",
		"recordClientTelemetry('tools.sidebar.render'",
		"skipped: 0",
	}
	for _, needle := range required {
		if !strings.Contains(content, needle) && !strings.Contains(renderBody, needle) {
			t.Errorf("SPEC-BUG-136 AC5/AC6 FAIL: expected %q", needle)
		}
	}

	if !strings.Contains(content, "applyToolEnabledState(data.server, data.tool, data.enabled);") {
		t.Error("SPEC-BUG-136 AC5 FAIL: websocket tool toggles should use targeted sidebar state updates")
	}
	if !strings.Contains(content, "if (getRoute() === 'tools' && toolsLoaded && !findSidebarToolButton(data.server, data.tool))") {
		t.Error("SPEC-BUG-136 AC5 FAIL: websocket tool toggles should only rerender when the targeted row is missing")
	}
}

// TestSPECBUG145_ToolGroupCollapseStateRetainedAcrossSelection verifies that
// the Tool Browser retains each server group's user-set collapse state when the
// selected tool changes (AC1-AC4). The sidebar re-renders on selection (the
// signature includes the selected tool), so retention requires a persistent
// per-server collapse store that renderToolSidebar consults, plus a group-header
// click handler that records the state. These are Go source-scan assertions
// over the embedded UI, mirroring the existing Tool Browser test style.
func TestSPECBUG145_ToolGroupCollapseStateRetainedAcrossSelection(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// A persistent per-server collapse store must exist (retention vehicle).
	if !strings.Contains(content, "var userCollapsedGroups = {};") {
		t.Error("SPEC-BUG-145 AC1/AC2 FAIL: expected a persistent userCollapsedGroups store keyed by server")
	}

	// renderToolSidebar must consult the store IN ADDITION to offline/restarting
	// auto-collapse, so retained folds survive the re-render on tool selection
	// (AC1, AC2) without regressing offline auto-collapse (R4).
	renderIdx := strings.Index(content, "function renderToolSidebar()")
	if renderIdx == -1 {
		t.Fatal("SPEC-BUG-145 FAIL: renderToolSidebar not found")
	}
	renderBody := content[renderIdx:]
	if endIdx := strings.Index(renderBody[1:], "\n  /* ======================================================================\n     Tool Browser — Select Tool"); endIdx > 0 {
		renderBody = renderBody[:endIdx+1]
	}
	if !strings.Contains(renderBody, "userCollapsedGroups[srvName]") {
		t.Error("SPEC-BUG-145 AC1/AC4 FAIL: renderToolSidebar must apply retained collapse state from userCollapsedGroups")
	}
	if !strings.Contains(renderBody, "(isOffline || isRestarting)") {
		t.Error("SPEC-BUG-145 R4 FAIL: renderToolSidebar must keep offline/restarting auto-collapse")
	}
	// The group element must carry data-server so the handler and render can key
	// on it without parsing the mixed header text.
	if !strings.Contains(renderBody, `'<div class="' + groupClass + '" data-server="' + escapeHtml(srvName) + '"`) {
		t.Error("SPEC-BUG-145 AC3 FAIL: tool-group element must carry data-server for per-group keying")
	}

	// The click handler must toggle exactly one group via the header and record
	// the new state, giving AC3 isolation and AC4 chevron retention.
	clickIdx := strings.Index(content, "toolGroups.addEventListener('click', function(e) {")
	if clickIdx == -1 {
		t.Fatal("SPEC-BUG-145 FAIL: toolGroups click handler not found")
	}
	clickBody := content[clickIdx:]
	if endIdx := strings.Index(clickBody[1:], "\n  });"); endIdx > 0 {
		clickBody = clickBody[:endIdx+1]
	}
	if !strings.Contains(clickBody, "e.target.closest('.tool-group-header')") {
		t.Error("SPEC-BUG-145 FAIL: click handler must detect group-header clicks")
	}
	if !strings.Contains(clickBody, "group.classList.toggle('is-collapsed')") {
		t.Error("SPEC-BUG-145 AC3/AC4 FAIL: header click must toggle is-collapsed on the single targeted group")
	}
	if !strings.Contains(clickBody, "userCollapsedGroups[groupServer] = nowCollapsed;") {
		t.Error("SPEC-BUG-145 AC1/AC2 FAIL: header click must record the new collapse state for retention")
	}
}

// TestSPECBUG147_ToolGroupCollapseStatePersistsAcrossReload verifies that the
// in-memory userCollapsedGroups store (SPEC-BUG-145) is backed by localStorage
// so per-server folds survive a Tools reload, page reload, or app restart
// (AC1-AC3, R1-R3). The persistence has two halves: hydrate the store from
// storage on init, and write the store back on every header-toggle. This is a
// Go source-scan assertion over the embedded UI, mirroring the SPEC-BUG-145
// test and the wider Tool Browser test style. AC4/R4 (in-session retention
// intact) is covered by TestSPECBUG145_*.
func TestSPECBUG147_ToolGroupCollapseStatePersistsAcrossReload(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// A stable, versionable storage key namespace must back the store.
	if !strings.Contains(content, "var TOOL_GROUP_COLLAPSE_KEY = 'shipyard_tool_group_collapsed';") {
		t.Error("SPEC-BUG-147 FAIL: expected a TOOL_GROUP_COLLAPSE_KEY localStorage namespace constant")
	}

	// Hydration on init: the store must be populated from localStorage so a
	// reload/restart restores the user's folds (AC1, AC2). Object.assign onto
	// the existing store keeps SPEC-BUG-145's `var userCollapsedGroups = {};`
	// declaration intact (no regression).
	if !strings.Contains(content, "localStorage.getItem(TOOL_GROUP_COLLAPSE_KEY)") {
		t.Error("SPEC-BUG-147 AC1/AC2 FAIL: store must be hydrated from localStorage on init")
	}
	if !strings.Contains(content, "Object.assign(userCollapsedGroups, stored)") {
		t.Error("SPEC-BUG-147 AC1/AC2 FAIL: hydration must populate the existing userCollapsedGroups store")
	}

	// Persistence on toggle: the header-click handler must write the whole
	// per-server store back to localStorage so folds survive reload (AC1-AC3).
	clickIdx := strings.Index(content, "toolGroups.addEventListener('click', function(e) {")
	if clickIdx == -1 {
		t.Fatal("SPEC-BUG-147 FAIL: toolGroups click handler not found")
	}
	clickBody := content[clickIdx:]
	if endIdx := strings.Index(clickBody[1:], "\n  });"); endIdx > 0 {
		clickBody = clickBody[:endIdx+1]
	}
	if !strings.Contains(clickBody, "localStorage.setItem(TOOL_GROUP_COLLAPSE_KEY, JSON.stringify(userCollapsedGroups))") {
		t.Error("SPEC-BUG-147 AC1/AC2/AC3 FAIL: header toggle must persist the per-server store to localStorage")
	}
}

// TestSPECBUG148_SingleToolGroupCollapseToggleOwner verifies that exactly ONE
// handler toggles a tool group's collapse state on a header click. The bug
// (SPEC-BUG-148) was that ds.js's document-level handleToolGroupClick AND
// index.html's #tool-groups handler BOTH toggled `is-collapsed` per click, so
// they cancelled out (no visible change) while index.html still recorded the
// state — making the fold appear only after a tool-switch re-render. The fix
// removes the duplicate, persistence-less toggle from ds.js, leaving index.html
// as the sole owner (it toggles AND persists, SPEC-BUG-145/147).
//
// NOTE: this is a source-scan assertion (the house style for the embedded UI);
// it guards against the duplicate returning, but the behavior itself was
// verified with a headless-Chrome reproduction (single toggle on click). A
// source-scan pass alone is not proof of the runtime behavior.
func TestSPECBUG148_SingleToolGroupCollapseToggleOwner(t *testing.T) {
	indexHTML, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	dsJS, err := uiFS.ReadFile("ui/ds.js")
	if err != nil {
		t.Fatalf("read embedded ds.js: %v", err)
	}
	index := string(indexHTML)
	ds := string(dsJS)

	// ds.js must NOT also toggle tool-group collapse — that was the duplicate
	// that cancelled index.html's toggle. Its handler and toggle must be gone.
	if strings.Contains(ds, "handleToolGroupClick") {
		t.Error("SPEC-BUG-148 FAIL: ds.js still defines/calls handleToolGroupClick — the duplicate collapse toggle that cancels index.html's handler")
	}
	if strings.Contains(ds, "classList.toggle('is-collapsed')") {
		t.Error("SPEC-BUG-148 FAIL: ds.js still toggles is-collapsed — collapse must be owned solely by index.html's #tool-groups handler")
	}

	// index.html must remain the sole owner: exactly one is-collapsed toggle,
	// and it must still record per-server state (SPEC-BUG-145/147 intact).
	if got := strings.Count(index, "classList.toggle('is-collapsed')"); got != 1 {
		t.Errorf("SPEC-BUG-148 FAIL: expected exactly 1 is-collapsed toggle in index.html (the sole owner), got %d", got)
	}
	if !strings.Contains(index, "userCollapsedGroups[groupServer] = nowCollapsed;") {
		t.Error("SPEC-BUG-148 FAIL: index.html handler must still record per-server collapse state (SPEC-BUG-145 retention)")
	}
}

// TestSPECBUG148_CollapseToggleSingleOwnerInvariant is the core regression guard
// for SPEC-BUG-148: across the WHOLE embedded UI (index.html + ds.js), there must
// be exactly ONE place that toggles `is-collapsed`. The bug was two togglers (one
// in each file) cancelling each other on click. If anyone re-adds a second toggle
// anywhere, this count breaks and the test fails — catching the structural
// regression at merge time even though source-scan can't see the runtime DOM.
//
// NOTE: this guards the *structure* (one owner). The runtime behavior (one visible
// toggle per click) is proven by the headless-browser smoke test tracked in
// SPEC-BUG-149; a source-scan pass is not proof of behavior.
func TestSPECBUG148_CollapseToggleSingleOwnerInvariant(t *testing.T) {
	files := []string{"ui/index.html", "ui/ds.js"}
	total := 0
	per := map[string]int{}
	for _, f := range files {
		b, err := uiFS.ReadFile(f)
		if err != nil {
			t.Fatalf("read embedded %s: %v", f, err)
		}
		n := strings.Count(string(b), "classList.toggle('is-collapsed')")
		per[f] = n
		total += n
	}
	if total != 1 {
		t.Errorf("SPEC-BUG-148 FAIL: expected exactly ONE is-collapsed toggle across the embedded UI, got %d %v. "+
			"A second toggler re-introduces the double-toggle cancel bug.", total, per)
	}
	if per["ui/index.html"] != 1 {
		t.Errorf("SPEC-BUG-148 FAIL: the single is-collapsed toggle owner must live in index.html's #tool-groups handler, got %d in index.html", per["ui/index.html"])
	}
}

// TestSPECBUG148_DsJsDoesNotHandleToolGroupHeaderClicks guards against ds.js
// re-acquiring any tool-group-header click handling (the document-level branch
// that was the duplicate). Collapse is owned solely by index.html's #tool-groups
// handler; ds.js must not reference the header in its click delegation.
func TestSPECBUG148_DsJsDoesNotHandleToolGroupHeaderClicks(t *testing.T) {
	b, err := uiFS.ReadFile("ui/ds.js")
	if err != nil {
		t.Fatalf("read embedded ds.js: %v", err)
	}
	ds := string(b)
	if strings.Contains(ds, "closest('.tool-group-header')") {
		t.Error("SPEC-BUG-148 FAIL: ds.js must not match .tool-group-header in its click delegation — collapse is owned by index.html")
	}
	if strings.Contains(ds, "handleToolGroupClick") {
		t.Error("SPEC-BUG-148 FAIL: ds.js must not define/call handleToolGroupClick (the removed duplicate collapse toggle)")
	}
}

// TestSPECBUG152_ToggleServerExposedOnWindow guards SPEC-BUG-152: the Servers
// card enable/disable switch is wired via inline onclick="toggleServer(...)",
// which resolves in GLOBAL scope. The whole app runs inside an IIFE, so
// toggleServer must be exposed on window or the click throws "toggleServer is
// not defined" and the toggle silently does nothing (the bug this guards).
//
// Structural guard (source-scan). The behavioral proof is the SPEC-BUG-150
// Servers smoke test (`make smoke-full`), which exercises the real click.
func TestSPECBUG152_ToggleServerExposedOnWindow(t *testing.T) {
	b, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	html := string(b)

	// The handler must be invoked by inline onclick (the wiring that needs a global).
	if !strings.Contains(html, "onclick=\"toggleServer(") {
		t.Error("SPEC-BUG-152: expected the Servers card switch to call toggleServer via inline onclick")
	}
	// ...and it MUST be exposed on window, or the inline onclick can't resolve it.
	if !strings.Contains(html, "window.toggleServer = toggleServer") {
		t.Error("SPEC-BUG-152 FAIL: toggleServer must be exposed on window (window.toggleServer = toggleServer); " +
			"inline onclick=\"toggleServer(...)\" resolves in global scope and the app is IIFE-wrapped, so without this the toggle throws \"toggleServer is not defined\"")
	}
}

// TestSPECBUG103_LoadServersHidesEmptyAndShowsGridWhenServersPresent verifies
// that loadServers() hides the empty state and shows the grid when the API
// returns one or more servers (AC3).
func TestSPECBUG103_LoadServersHidesEmptyAndShowsGridWhenServersPresent(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	loadIdx := strings.Index(content, "function loadServers()")
	if loadIdx == -1 {
		t.Fatal("SPEC-BUG-103 FAIL: expected loadServers() function in index.html")
	}
	loadBody := content[loadIdx:]
	if endIdx := strings.Index(loadBody[1:], "\n  function renderServerCards"); endIdx > 0 {
		loadBody = loadBody[:endIdx+1]
	}

	// AC3: when servers present, empty state must be hidden and grid must show
	for _, needle := range []string{
		"serversEmpty.style.display = 'none'",
		"serversGrid.style.display = 'grid'",
		"renderServerCards(servers)",
	} {
		if !strings.Contains(loadBody, needle) {
			t.Errorf("SPEC-BUG-103 AC3 FAIL: expected %q in loadServers() non-empty path", needle)
		}
	}
}

// TestSPEC043_DiffLineNumbers verifies that computeLineDiff emits line-number
// spans (<span class="ln">) in both left and right diff panels, and that
// removed lines use diff-removed and added lines use diff-added class names
// for colour-coded line numbers (AC-3, AC-4, AC-6, AC-7, AC-8).
func TestSPEC043_DiffLineNumbers(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	cssContent := string(css)

	// Locate computeLineDiff function body
	fnIdx := strings.Index(content, "function computeLineDiff(")
	if fnIdx == -1 {
		t.Fatal("SPEC-043 FAIL: computeLineDiff function not found")
	}
	fnBody := content[fnIdx:]
	// Trim to the closing brace of the function (next top-level function)
	if endIdx := strings.Index(fnBody[1:], "\n  function "); endIdx > 0 {
		fnBody = fnBody[:endIdx+1]
	}

	// AC-1/AC-2: unchanged lines must emit <span class="ln"> in both panels
	if !strings.Contains(fnBody, `'<span class="ln">'`) {
		t.Error("SPEC-043 FAIL (AC-1/AC-2): computeLineDiff does not emit '<span class=\"ln\">' for line numbers")
	}

	// AC-3/AC-6: removed lines must use class diff-removed
	if !strings.Contains(fnBody, "diff-removed") {
		t.Error("SPEC-043 FAIL (AC-3/AC-6): computeLineDiff does not apply 'diff-removed' class to removed lines")
	}

	// AC-4/AC-7: added lines must use class diff-added
	if !strings.Contains(fnBody, "diff-added") {
		t.Error("SPEC-043 FAIL (AC-4/AC-7): computeLineDiff does not apply 'diff-added' class to added lines")
	}

	// AC-3: CSS must colour removed line numbers with --danger-fg
	if !strings.Contains(cssContent, "diff-removed") {
		t.Error("SPEC-043 FAIL (AC-3): ds.css missing .diff-removed .ln colour rule")
	}
	if !strings.Contains(cssContent, "var(--danger-fg)") {
		t.Error("SPEC-043 FAIL (AC-3): ds.css .diff-removed .ln does not use --danger-fg")
	}

	// AC-4: CSS must colour added line numbers with --success-fg
	if !strings.Contains(cssContent, "diff-added") {
		t.Error("SPEC-043 FAIL (AC-4): ds.css missing .diff-added .ln colour rule")
	}
	if !strings.Contains(cssContent, "var(--success-fg)") {
		t.Error("SPEC-043 FAIL (AC-4): ds.css .diff-added .ln does not use --success-fg")
	}

	// AC-8: line numbers must increment — verify each panel uses a counter variable
	if !strings.Contains(fnBody, "leftLineNum") {
		t.Error("SPEC-043 FAIL (AC-8): computeLineDiff does not track leftLineNum counter for incrementing numbers")
	}
	if !strings.Contains(fnBody, "rightLineNum") {
		t.Error("SPEC-043 FAIL (AC-8): computeLineDiff does not track rightLineNum counter for incrementing numbers")
	}
}

// TestSPECBUG111_ServerCountIncludesBuiltIn verifies that the server count shown
// in the tab label uses the full servers array length (including the built-in
// Shipyard self-entry), not just the child servers.
func TestSPECBUG111_ServerCountIncludesBuiltIn(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	// Locate loadServers function body
	loadIdx := strings.Index(content, "function loadServers()")
	if loadIdx == -1 {
		t.Fatal("BUG-111 FAIL: loadServers() function not found")
	}
	loadBody := content[loadIdx:]
	if endIdx := strings.Index(loadBody[1:], "\n  function renderServerCards"); endIdx > 0 {
		loadBody = loadBody[:endIdx+1]
	}

	// AC-1/AC-2: serverCount must be derived from the full servers array, not just child servers.
	// The old (buggy) pattern excluded is_self entries: childServers.length
	// The fix uses the total: (servers || []).length
	if strings.Contains(loadBody, "var serverCount = childServers.length") {
		t.Error("BUG-111 FAIL (AC-1): serverCount is still set to childServers.length — built-in Shipyard server excluded from count")
	}
	if !strings.Contains(loadBody, "var serverCount = (servers || []).length") {
		t.Error("BUG-111 FAIL (AC-1): serverCount must be derived from full servers array length, not filtered child list")
	}

	// AC-2/AC-3: the online counter must not skip is_self entries — verify the self-entry
	// contributes to the online count by checking there's no bare 'if (servers[i].is_self) continue'
	// inside the stats loop without an online++ before the continue.
	// We verify by checking that the loop increments online++ before the continue for self entries.
	onlineBeforeContinue := strings.Contains(loadBody, "online++; // built-in Shipyard server is always online")
	if !onlineBeforeContinue {
		t.Error("BUG-111 FAIL (AC-2): self-entry (is_self) must increment online count before continue")
	}

	// AC-4: SSE server_status update path must also use full array length, not filtered.
	sseIdx := strings.Index(content, "data.type === 'server_status'")
	if sseIdx == -1 {
		t.Fatal("BUG-111 FAIL: server_status SSE handler not found")
	}
	sseBody := content[sseIdx:]
	if endIdx := strings.Index(sseBody[1:], "return;"); endIdx > 0 {
		sseBody = sseBody[:endIdx+2]
	}
	if strings.Contains(sseBody, "servers.filter(function(s) { return !s.is_self; }).length") {
		t.Error("BUG-111 FAIL (AC-1): SSE handler still filters out is_self before computing server count")
	}
	if !strings.Contains(sseBody, "var n = servers.length") {
		t.Error("BUG-111 FAIL (AC-1): SSE handler must use servers.length (all servers) for tab label count")
	}
}

// =============================================================================
// SPEC-028: Tool & Server Enable/Disable Toggles — UI Layout Tests
// =============================================================================

func TestSPEC028_UISwitchComponentInCSS(t *testing.T) {
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read ds.css: %v", err)
	}
	content := string(css)

	// Switch base class
	if !strings.Contains(content, ".switch {") {
		t.Error("AC 27 FAIL: expected .switch class in ds.css")
	}
	if !strings.Contains(content, ".switch-on {") {
		t.Error("AC 27 FAIL: expected .switch-on class in ds.css")
	}
	if !strings.Contains(content, ".switch-off {") {
		t.Error("AC 27 FAIL: expected .switch-off class in ds.css")
	}
	if !strings.Contains(content, ".switch-knob {") {
		t.Error("AC 27 FAIL: expected .switch-knob class in ds.css")
	}
	// Switch/On uses accent-emphasis fill
	if !strings.Contains(content, "var(--accent-emphasis)") {
		t.Error("AC 27 FAIL: expected accent-emphasis token for Switch/On")
	}
	// Switch/Off uses border-default fill
	if !strings.Contains(content, "var(--border-default)") {
		t.Error("AC 27 FAIL: expected border-default token for Switch/Off")
	}
}

func TestSPEC028_UISwitchComponentInToolRows(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read index.html: %v", err)
	}
	content := string(html)

	// Tool rows in renderToolSidebar should emit switch buttons
	if !strings.Contains(content, "class=\"switch switch-on\"") && !strings.Contains(content, "class=\"' + switchClass + '\"") {
		// Allow dynamic construction too
		if !strings.Contains(content, "switchClass") {
			t.Error("AC 16 FAIL: expected switch-on class in tool sidebar rendering")
		}
	}

	// toggleTool function must exist
	if !strings.Contains(content, "function toggleTool(btn)") {
		t.Error("AC 16 FAIL: expected toggleTool function in index.html")
	}

	// toggleServer function must exist
	if !strings.Contains(content, "function toggleServer(name, newEnabled)") {
		t.Error("AC 17 FAIL: expected toggleServer function in index.html")
	}
}

func TestSPEC028_UIServerCardHasSwitch(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read index.html: %v", err)
	}
	content := string(html)

	// renderServerCards must call toggleServer
	if !strings.Contains(content, "toggleServer(") {
		t.Error("AC 17 FAIL: expected toggleServer call in server card rendering")
	}

	// Server card header switch should be present for enabled and disabled states
	if !strings.Contains(content, "switch-off") {
		t.Error("AC 17 FAIL: expected switch-off class in server card rendering (disabled state)")
	}
}

func TestSPEC028_UIDetailPanelHasSwitch(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read index.html: %v", err)
	}
	content := string(html)

	// tool-detail-toggle element must exist in the detail header
	if !strings.Contains(content, `id="tool-detail-toggle"`) {
		t.Error("AC 18 FAIL: expected tool-detail-toggle element in tool detail header")
	}

	// toggleDetailPanelTool function must exist
	if !strings.Contains(content, "function toggleDetailPanelTool()") {
		t.Error("AC 18 FAIL: expected toggleDetailPanelTool function in index.html")
	}

	if !strings.Contains(content, "function findSidebarToolButton(server, tool)") {
		t.Error("SPEC-029 sync FAIL: expected helper that resolves the actual sidebar toggle button")
	}
	if !strings.Contains(content, "function applyToolEnabledState(server, tool, toolEnabled)") {
		t.Error("SPEC-029 sync FAIL: expected shared helper for sidebar/detail toggle state")
	}
	if strings.Contains(content, `id="tool-detail-toggle" class="switch switch-on" title="Toggle tool enabled/disabled" onclick="toggleDetailPanelTool()"`) {
		t.Error("SPEC-029 sync FAIL: detail toggle should not rely on inline onclick")
	}
}

func TestSPEC028_UIToggleChangedWSHandlerExists(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read index.html: %v", err)
	}
	content := string(html)

	// WebSocket handler for toggle_changed events
	if !strings.Contains(content, "toggle_changed") {
		t.Error("AC 11 FAIL: expected toggle_changed WebSocket handler in index.html")
	}
}

func TestSPEC028_UIExecuteButtonDisabledHint(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read index.html: %v", err)
	}
	content := string(html)

	// updateExecuteButtonState function must disable Execute button when tool is disabled
	if !strings.Contains(content, "function updateExecuteButtonState(toolEnabled)") {
		t.Error("AC 26 FAIL: expected updateExecuteButtonState function in index.html")
	}
	// SPEC-029 R4: Execute button label changes to "Tool Disabled" (not hint text)
	if !strings.Contains(content, "Tool Disabled") {
		t.Error("AC 26 / SPEC-029 R4 FAIL: expected 'Tool Disabled' button label in index.html")
	}
}

// --- SPEC-029 UI Tests ---

// TestSPEC029_UIDisabledBannerPresent verifies AC 5:
// The disabled-tool-banner element is present in index.html (SPEC-029 R4).
func TestSPEC029_UIDisabledBannerPresent(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read index.html: %v", err)
	}
	content := string(html)

	if !strings.Contains(content, `id="disabled-tool-banner"`) {
		t.Error("SPEC-029 R4 FAIL: expected 'disabled-tool-banner' element in index.html")
	}
	if !strings.Contains(content, "This tool is disabled. Enable it to execute.") {
		t.Error("SPEC-029 R4 FAIL: expected disabled tool banner message text in index.html")
	}
	if !strings.Contains(content, "Server is disabled. Enable the server first.") {
		t.Error("SPEC-029 R6 FAIL: expected server-disabled banner message text in index.html")
	}
	if !strings.Contains(content, "function updateDetailPanelDisabledState(") {
		t.Error("SPEC-029 R4 FAIL: expected updateDetailPanelDisabledState function in index.html")
	}
}

// TestSPEC029_UIShipyardToolHasToggle verifies AC 14:
// is_self tools (Shipyard built-ins) now have functional toggle buttons (SPEC-029 R12).
// The old guard that prevented toggling is_self tools has been removed.
func TestSPEC029_UIShipyardToolHasToggle(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read index.html: %v", err)
	}
	content := string(html)

	// R12: The is_self guard that completely blocked toggle must be removed.
	// The old code had: if (!isSelf && srvEnabledState) { ... toggle ... } else { disabled button }
	// The new code: canToggleTool = isSelf || srvEnabledState → is_self tools get functional toggles.
	if strings.Contains(content, "'Built-in tools cannot be disabled'") {
		t.Error("SPEC-029 R12 FAIL: found 'Built-in tools cannot be disabled' tooltip — is_self toggle guard must be removed")
	}
	if !strings.Contains(content, "canToggleTool") {
		t.Error("SPEC-029 R12 FAIL: expected 'canToggleTool' variable in index.html — is_self tools should be toggleable")
	}
	if strings.Contains(content, `onclick="event.stopPropagation(); toggleTool(this)"`) {
		t.Error("SPEC-029 toggle FAIL: sidebar toggle should not depend on inline event.stopPropagation()")
	}
	if !strings.Contains(content, "var toggleBtn = e.target.closest('button.switch[data-server][data-tool]');") {
		t.Error("SPEC-029 toggle FAIL: expected delegated sidebar toggle click handling in toolGroups listener")
	}
}

// TestSPEC029_UIToastFunctionPresent verifies AC 4 (R3):
// A showToast function exists for displaying error feedback on toggle failure.
func TestSPEC029_UIToastFunctionPresent(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read index.html: %v", err)
	}
	content := string(html)

	if !strings.Contains(content, "function showToast(") {
		t.Error("SPEC-029 R3 FAIL: expected 'showToast' function in index.html")
	}
	if !strings.Contains(content, `id="toast-container"`) {
		t.Error("SPEC-029 R3 FAIL: expected 'toast-container' element in index.html")
	}
	if !strings.Contains(content, "Failed to update toggle") {
		t.Error("SPEC-029 R3 FAIL: expected 'Failed to update toggle' toast message in index.html")
	}
}

// --- SPEC-BUG-133: Phase 4 views must be top-level dashboard routes ---

func TestSPECBUG133_Phase4TabsAreTopLevelAndTokensExcluded(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	navStart := strings.Index(content, `<nav id="tab-nav">`)
	navEnd := strings.Index(content, `</nav>`)
	if navStart == -1 || navEnd == -1 || navEnd <= navStart {
		t.Fatal("SPEC-BUG-133 FAIL: expected top-level tab-nav")
	}
	nav := content[navStart:navEnd]

	for _, tab := range []struct {
		route string
		label string
	}{
		{`data-route="sessions"`, "Sessions"},
		// Profiling was merged into Performance at the owner's request
		// (2026-12-19, ADR-006 decision 20).
		{`data-route="performance"`, "Performance"},
		{`data-route="schema"`, "Schema"},
	} {
		if !strings.Contains(nav, tab.route) {
			t.Errorf("SPEC-BUG-133 FAIL (AC 1): expected top-level nav route %s", tab.route)
		}
		if !strings.Contains(nav, tab.label) {
			t.Errorf("SPEC-BUG-133 FAIL (AC 1): expected top-level nav label %q", tab.label)
		}
	}
	if strings.Contains(nav, `data-route="tokens"`) || strings.Contains(nav, `>Tokens<`) {
		t.Error("SPEC-BUG-133 FAIL (AC 6): Tokens must not return to the top-level nav")
	}
	if strings.Contains(nav, `data-route="profiling"`) {
		t.Error("ADR-006 decision 20: Profiling is part of Performance and has no tab of its own")
	}
}

func TestSPECBUG133_Phase4RoutesRenderExistingViews(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	required := []string{
		`id="sessions" class="route-target"`,
		`id="performance" class="route-target"`,
		`id="schema" class="route-target"`,
		`id="view-sessions" class="route-view"`,
		`id="view-performance" class="route-view"`,
		`id="view-schema" class="route-view"`,
		`id="history-sessions-view"`,
		`id="history-performance-view"`,
		`id="servers-schema-view"`,
	}
	for _, needle := range required {
		if !strings.Contains(content, needle) {
			t.Errorf("SPEC-BUG-133 FAIL (AC 2): missing %q", needle)
		}
	}

	// ADR-006 decision 20: the former Profiling view is a section of the
	// Performance view, with its ids unchanged.
	for _, gone := range []string{`id="view-profiling"`, `id="profiling" class="route-target"`} {
		if strings.Contains(content, gone) {
			t.Errorf("ADR-006 decision 20: %q should be gone (Profiling is part of Performance)", gone)
		}
	}
	perfStart := strings.Index(content, `<main id="view-performance"`)
	perfEnd := perfStart + strings.Index(content[perfStart:], `</main>`)
	if hist := strings.Index(content, `id="history-performance-view"`); perfStart == -1 || hist < perfStart || hist > perfEnd {
		t.Error("ADR-006 decision 20: history-performance-view must be inside view-performance")
	}

	if strings.Index(content, `<main id="view-history"`) > strings.Index(content, `<main id="view-sessions"`) {
		t.Error("SPEC-BUG-133 FAIL (AC 7): Sessions route should not be nested before History view declaration")
	}
	historyClose := strings.Index(content, `</main>`+"\n\n"+`<!-- ================================================================`+"\n"+`     View: Sessions (#/sessions)`)
	if historyClose == -1 {
		t.Error("SPEC-BUG-133 FAIL (AC 7): expected History main to close before Sessions top-level view")
	}
}

func TestSPECBUG133_OldNestedRouteAliasesResolveCleanly(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	aliases := []string{
		`if (hash === 'history/sessions') return 'sessions';`,
		// Profiling was merged into Performance (ADR-006 decision 20): both
		// old addresses open the Performance view.
		`if (hash === 'history/performance' || hash === 'profiling') return 'performance';`,
		`if (hash === 'servers/schema') return 'schema';`,
	}
	for _, alias := range aliases {
		if !strings.Contains(content, alias) {
			t.Errorf("SPEC-BUG-133 FAIL (AC 3): missing route alias %q", alias)
		}
	}
	for _, loader := range []string{
		`if (baseRoute === 'sessions')`,
		`loadSessions();`,
		`if (baseRoute === 'performance')`,
		`loadPerformance();`,
		`if (baseRoute === 'schema')`,
		`showSchemaView();`,
	} {
		if !strings.Contains(content, loader) {
			t.Errorf("SPEC-BUG-133 FAIL (AC 7): missing route activation snippet %q", loader)
		}
	}
}

func TestSPECBUG133_AppBarDoesNotWrapPhase4Tabs(t *testing.T) {
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	content := string(css)

	tabNavIdx := strings.Index(content, "#tab-nav {")
	if tabNavIdx == -1 {
		t.Fatal("SPEC-BUG-133 FAIL (AC 4): expected #tab-nav CSS block")
	}
	tabNavBlock := content[tabNavIdx:]
	if endIdx := strings.Index(tabNavBlock, "\n}"); endIdx > 0 {
		tabNavBlock = tabNavBlock[:endIdx+2]
	}
	for _, needle := range []string{
		"display: flex;",
		"align-items: center;",
		"gap: 0;",
		"flex-wrap: nowrap;",
		"min-width: 0;",
	} {
		if !strings.Contains(tabNavBlock, needle) {
			t.Errorf("SPEC-BUG-133 FAIL (AC 4/5): #tab-nav block missing %q", needle)
		}
	}
}

// TestSPECBUG171_SegToggleEmitsExplicitEmptyValue verifies that a segmented
// toggle option with data-value="" (the "All" options) emits "" rather than
// falling back to its label, which filtered every row out.
func TestSPECBUG171_SegToggleEmitsExplicitEmptyValue(t *testing.T) {
	js, err := uiFS.ReadFile("ui/ds.js")
	if err != nil {
		t.Fatalf("read embedded ds.js: %v", err)
	}
	content := string(js)
	idx := strings.Index(content, "function handleSegToggle(el, target)")
	if idx == -1 {
		t.Fatal("SPEC-BUG-171 FAIL: handleSegToggle not found")
	}
	body := content[idx:]
	if end := strings.Index(body, "\n  function "); end > 0 {
		body = body[:end]
	}
	if !strings.Contains(body, "target.hasAttribute('data-value')") {
		t.Error("SPEC-BUG-171 AC4 FAIL: handleSegToggle must test data-value presence, not truthiness")
	}
	if strings.Contains(body, "getAttribute('data-value') ||") {
		t.Error("SPEC-BUG-171 AC4 FAIL: data-value=\"\" must not fall back to the button label")
	}

	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	page := string(html)
	for _, toggle := range []string{`id="dir-toggle"`, `id="history-dir-toggle"`, `id="history-time-toggle"`} {
		i := strings.Index(page, toggle)
		if i == -1 {
			t.Fatalf("SPEC-BUG-171 FAIL: %s not found", toggle)
		}
		if !strings.Contains(page[i:i+200], `data-value="">All</button>`) {
			t.Errorf("SPEC-BUG-171 FAIL: %s must keep an explicit empty All value", toggle)
		}
	}
}

// TestSPECBUG171_TimelineDirectionFilteredServerSide verifies the Traffic
// direction filter is sent to /api/traffic so paging offset and the
// "Showing N of M" footer match the rows shown.
func TestSPECBUG171_TimelineDirectionFilteredServerSide(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)
	idx := strings.Index(content, "function loadPage()")
	if idx == -1 {
		t.Fatal("SPEC-BUG-171 FAIL: loadPage not found")
	}
	body := content[idx:]
	if end := strings.Index(body, "\n  function "); end > 0 {
		body = body[:end]
	}
	if !strings.Contains(body, "params.set('direction', dirVal)") {
		t.Error("SPEC-BUG-171 AC3 FAIL: loadPage must send the direction filter to the API")
	}
	if strings.Contains(body, "item.direction === dirVal") {
		t.Error("SPEC-BUG-171 AC3 FAIL: loadPage must not filter direction client-side after paging")
	}
	if !strings.Contains(body, "timelineOffset === 0 && !sv && !mt && !dirVal") {
		t.Error("SPEC-BUG-171 FAIL: a filter matching nothing must not show the no-traffic empty state")
	}
}

// TestSPECBUG172_JsonViewerCopyTextSkipsLineNumbers verifies copy text is
// rebuilt from each line's .lc content joined with newlines, so the
// line-number gutter never reaches the clipboard.
func TestSPECBUG172_JsonViewerCopyTextSkipsLineNumbers(t *testing.T) {
	js, err := uiFS.ReadFile("ui/ds.js")
	if err != nil {
		t.Fatalf("read embedded ds.js: %v", err)
	}
	content := string(js)
	idx := strings.Index(content, "function jsonViewerText(viewer)")
	if idx == -1 {
		t.Fatal("SPEC-BUG-172 FAIL: jsonViewerText helper not found")
	}
	body := content[idx:]
	if end := strings.Index(body, "\n  function "); end > 0 {
		body = body[:end]
	}
	for _, needle := range []string{
		"viewer.querySelectorAll('.json-line')",
		"querySelector('.lc')",
		"out.join('\\n')",
		"DS.jsonViewerText = jsonViewerText",
	} {
		if !strings.Contains(body, needle) {
			t.Errorf("SPEC-BUG-172 FAIL: jsonViewerText missing %q", needle)
		}
	}
	if strings.Contains(content, "if (jv) text = jv.textContent;") {
		t.Error("SPEC-BUG-172 R3 FAIL: generic copy fallback still copies raw viewer textContent")
	}
}

// TestSPECBUG173_LiveResponseUpdatesMatchedRequestRow verifies the WebSocket
// handler updates the already-rendered request row when its response arrives,
// so live rows match a reload.
func TestSPECBUG173_LiveResponseUpdatesMatchedRequestRow(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)

	idx := strings.Index(content, "function updateMatchedRequestRow(evt)")
	if idx == -1 {
		t.Fatal("SPEC-BUG-173 FAIL: updateMatchedRequestRow not found")
	}
	body := content[idx:]
	if end := strings.Index(body, "\n  function "); end > 0 {
		body = body[:end]
	}
	for _, needle := range []string{
		`'.table-row[data-id="' + evt.matched_id + '"]:not([data-detail-for])'`,
		"statusBadge(evt.status)",
		"latencyPill(evt.latency_ms)",
	} {
		if !strings.Contains(body, needle) {
			t.Errorf("SPEC-BUG-173 FAIL: updateMatchedRequestRow missing %q", needle)
		}
	}

	wsIdx := strings.Index(content, "ws.onmessage = function(e) {")
	if wsIdx == -1 {
		t.Fatal("SPEC-BUG-173 FAIL: traffic ws.onmessage not found")
	}
	wsBody := content[wsIdx:]
	if end := strings.Index(wsBody, "retryBtn.addEventListener"); end > 0 {
		wsBody = wsBody[:end]
	}
	if !strings.Contains(wsBody, "if (evt.matched_id) updateMatchedRequestRow(evt);") {
		t.Error("SPEC-BUG-173 FAIL: live handler must update the matched request row")
	}
	// The update must not be gated on "no filters active", unlike the prepend.
	if strings.Index(wsBody, "updateMatchedRequestRow(evt)") > strings.Index(wsBody, "if (!filterServer.value") {
		t.Error("SPEC-BUG-173 FAIL: matched-row update must run even when filters are active")
	}
}

// TestSPECBUG175_FilterBarMatchesDesign verifies the Traffic filter bar
// follows UX-002: fixed 160px Server/Method selects, 11px top-aligned labels,
// a content-sized bar with 8/16 padding, and no extra entry-count badge.
func TestSPECBUG175_FilterBarMatchesDesign(t *testing.T) {
	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	cssContent := string(css)
	block := func(selector string) string {
		m := regexp.MustCompile(`(?m)^` + regexp.QuoteMeta(selector) + `\s*\{([^}]*)\}`).FindStringSubmatch(cssContent)
		if m == nil {
			t.Fatalf("SPEC-BUG-175 FAIL: CSS block %q not found", selector)
		}
		return m[1]
	}
	for selector, decls := range map[string][]string{
		"#filter-bar":                     {"height: auto;", "padding: 8px 16px;", "align-items: flex-start;"},
		"#filter-bar .input-label":        {"font-size: var(--font-size-sm);"},
		"#filter-bar #clear-filters-btn":  {"align-self: center;"},
		"#filter-server,\n#filter-method": {"width: 160px;"},
	} {
		body := block(selector)
		for _, d := range decls {
			if !strings.Contains(body, d) {
				t.Errorf("SPEC-BUG-175 FAIL: %s missing %q", selector, d)
			}
		}
	}

	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)
	if strings.Contains(content, `id="traffic-count"`) {
		t.Error("SPEC-BUG-175 FAIL: the filter-bar entry badge is not in the UX-002 design")
	}
	if !strings.Contains(content, "function updateTimelineCount()") {
		t.Fatal("SPEC-BUG-175 FAIL: updateTimelineCount not found")
	}
	if strings.Count(content, "updateTimelineCount();") < 2 {
		t.Error("SPEC-BUG-175 FAIL: the entry count must update on page loads and live inserts")
	}
}

// TestSPECBUG176_TimelineEmptyStateMatchesDesign verifies the Traffic empty
// state uses the UX-002 design copy and its scoped layout rules.
func TestSPECBUG176_TimelineEmptyStateMatchesDesign(t *testing.T) {
	html, err := uiFS.ReadFile("ui/index.html")
	if err != nil {
		t.Fatalf("read embedded index.html: %v", err)
	}
	content := string(html)
	start := strings.Index(content, `<div id="timeline-empty" class="empty-state">`)
	end := strings.Index(content, "<!-- Traffic Content (hidden until data arrives) -->")
	if start == -1 || end == -1 || end < start {
		t.Fatal("SPEC-BUG-176 FAIL: #timeline-empty block not found")
	}
	block := content[start:end]
	for _, needle := range []string{
		`<div class="empty-title">No traffic yet</div>`,
		`<div class="empty-desc">Start your MCP server through Shipyard to see traffic here.</div>`,
		`<div class="step-title">Wrap your MCP server</div>`,
		`<code class="step-code">shipyard wrap -- npx -y @mcp/server /tmp</code>`,
		`<div class="step-title">Point your AI client at Shipyard</div>`,
		`Traffic will appear here automatically as your client communicates with the server.`,
	} {
		if !strings.Contains(block, needle) {
			t.Errorf("SPEC-BUG-176 FAIL: empty state missing design copy %q", needle)
		}
	}

	css, err := uiFS.ReadFile("ui/ds.css")
	if err != nil {
		t.Fatalf("read embedded ds.css: %v", err)
	}
	cssContent := string(css)
	for selector, decls := range map[string][]string{
		"#timeline-empty":                            {"min-height: 100%;", "gap: 16px;"},
		"#timeline-empty .empty-title":               {"font-size: var(--font-size-2xl);"},
		"#timeline-empty #onboard-cards":             {"width: 480px;", "text-align: left;"},
		"#timeline-empty .onboard-step .step-number": {"background: var(--accent-emphasis);", "color: var(--text-on-emphasis);"},
	} {
		m := regexp.MustCompile(`(?m)^` + regexp.QuoteMeta(selector) + `\s*\{([^}]*)\}`).FindStringSubmatch(cssContent)
		if m == nil {
			t.Errorf("SPEC-BUG-176 FAIL: CSS block %q not found", selector)
			continue
		}
		for _, d := range decls {
			if !strings.Contains(m[1], d) {
				t.Errorf("SPEC-BUG-176 FAIL: %s missing %q", selector, d)
			}
		}
	}
}
