---
id: UX-002
priority: 2
type: main
status: retired
supersedes: UX-001
after: [SPEC-BUG-001, SPEC-001]
created: 2026-04-04
---

# UX-002: Dashboard Design — Pencil Source of Truth (RETIRED 2026-12-19)

> **Retired by the owner on 2026-12-19** (Pencil is being sunset; see
> `docs/adr/0006-performance-observability.md`, decision 2). The `.pen` file is no
> longer the source of truth and new UI does not need a Pencil design. The design
> system is `internal/web/ui/ds.css` and `ds.js`, plus the layout tests in
> `internal/web/ui_layout_test.go`. Values that earlier specs took from the `.pen`
> file stay as they are, protected by those tests. The `.pen` file is kept for
> reference only.

## Principle

**The Pencil design file is the spec.** All dashboard UI must match `UX-002-dashboard-design.pen` exactly. No implementation detail is invented outside the design — if it's not in the `.pen` file, it doesn't get built. If there's a discrepancy between the design and the implementation, the design wins.

## Design File

**Location:** `.nightshift/specs/UX-002-dashboard-design.pen`

This file is the single source of truth for all Shipyard web dashboard UI. It is maintained in Pencil and covers all phases.

## Scope — Full Dashboard (All Phases)

The design covers all four phases of the dashboard, designed together for visual consistency:

### Phase 0: Traffic Timeline
- Header with branding, connection status, server count
- Filter bar: server dropdown, method filter, direction toggle, clear button
- Traffic table: timestamp, direction, server, method, status badge, latency
- Row expansion: detail panel with full JSON payload (syntax highlighted)
- Correlated view: request + matched response side by side
- Copy-to-clipboard on payloads
- Pagination
- Empty state with getting-started guidance

### Phase 1: Tool Browser + Invocation (SPEC-002)
- Sidebar: tool list grouped by server, search/filter
- Tool detail: name, description, input schema
- Schema-driven form: auto-generated fields from JSON Schema
- Execute button + response display
- Execution appears in traffic timeline

### Phase 2: Replay + History (SPEC-003)
- Replay button on any traffic entry
- Edit-and-replay: opens form with pre-filled arguments
- Search bar: free text across payloads, method, server
- Time range filter
- Response diff: side-by-side comparison of two executions

### Phase 3: Multi-Server Dashboard (SPEC-004)
- Server status cards: name, status indicator (green/red/yellow), tool count
- Health monitoring: uptime, last crash, restart count
- Per-server controls: start/stop/restart buttons
- Server config display: command, args, env

## Design System Gate

**Before any UI spec can start implementation**, verify that every UI element it requires exists as a reusable component in the `.pen` design system frame. If a component is missing, it must be added to the design system first — this is a blocker, not a nice-to-have.

Checklist for each spec:
1. List all UI elements the spec needs
2. Cross-reference against the design system components in the `.pen` file
3. If any are missing → create them in the design system frame before designing screens
4. Only then compose the screen using those components

## Implementation Rules

1. **Read the .pen file** via Pencil MCP tools before writing any HTML/CSS/JS
2. **Match the design pixel-for-pixel** — colors, spacing, typography, layout
3. **No external dependencies** — all CSS/JS inline in `internal/web/ui/index.html`
4. **JSON syntax highlighting** uses the existing `highlightJSON()` from SPEC-BUG-001
5. **Dark theme** — the design defines the color palette; implementation uses CSS variables
6. **Light theme** — all variables have dark/light values; implementation uses CSS variables with theme switching
7. **Responsive** — dashboard should work at 1024px+ width (no mobile needed)

## Target Files

- `internal/web/ui/index.html` — full implementation of the design
- Additional HTML files if the design requires multiple pages (unlikely for Phase 0)

## Acceptance Criteria

- [x] AC-1: Design file (`UX-002-dashboard-design.pen`) is complete and covers all four phases
- [x] AC-2: Phase 0 traffic timeline matches the design exactly
- [x] AC-3: Traffic rows have alternating backgrounds and clear visual hierarchy
- [x] AC-4: Relative timestamps ("2s ago") with absolute on hover
- [x] AC-5: Detail panel shows request + matched response side by side with JSON highlighting
- [x] AC-6: Copy-to-clipboard button on JSON payloads
- [x] AC-7: Server filter populated dynamically from actual traffic data
- [x] AC-8: Direction toggle (all / client→server / server→client) works
- [x] AC-9: Empty state matches design
- [x] AC-10: No visual element exists in the implementation that isn't in the design
- [x] AC-11: No external dependencies — all CSS/JS inline in single HTML file
- [x] AC-12: Phase 1-3 designs are present in the .pen file (implementation deferred to their respective specs)

## Audit — 2026-09-24

Checked against a `-tags server` build driven headlessly (Chromium, 1440×900,
`test/smoke/lib/harness.mjs` + `internal/teststubchild`) and the `.pen` frames
`rRx2E` (timeline) / `ApsQe` (empty state).

| AC | Result | Evidence / follow-up |
|----|--------|----------------------|
| AC-1 | pass | `.pen` has Phase 0–3 frames plus Phase 4 and per-state frames |
| AC-2 | pass (fixed) | SPEC-BUG-173 (live rows missed method/latency), SPEC-BUG-174 (REQ rows stayed `pending`; `ok`/`error` labels kept instead of the design's `200 OK`), SPEC-BUG-175 (filter bar drift) |
| AC-3 | pass | alternate rows use `rgba(177,186,196,0.03)` = design `$row-alt` `#b1bac408`; expanded row has 3 px accent left border |
| AC-4 | pass | `relativeTime()` text with `title` = absolute UTC timestamp |
| AC-5 | pass | REQUEST/RESPONSE panes side by side; line-level `jt-*` colours per design |
| AC-6 | pass (fixed) | copy put line numbers on the clipboard and dropped newlines; fixed by SPEC-BUG-172 |
| AC-7 | pass | `#filter-server` options built from observed traffic (`All servers`, `alpha`) |
| AC-8 | pass (fixed) | "All" emptied the table (History toggles too); fixed by SPEC-BUG-171 |
| AC-9 | pass (fixed) | layout and copy differed from `ApsQe`; fixed by SPEC-BUG-176 using the design's copy ("design wins") |
| AC-10 | pass (fixed) | extra filter-bar entry badge removed by SPEC-BUG-175. Known sanctioned deviation: infinite scroll replaced the design's pagination footer (SPEC-BUG-113); the `.pen` footer was not updated |
| AC-11 | pass | no remote/CDN assets; `ds.css`/`ds.js` are embedded, the documented SPEC-005 exception |
| AC-12 | pass | Phase 1–3 frames present (`d1yZ4`, `YAgf3`, `t7hu7`, …) |

## Workflow

1. Design all phases in Pencil (this session)
2. Implement Phase 0 UI to match the design
3. When SPEC-002/003/004 are built, their UI implementation must also match this design
