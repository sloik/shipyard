# Shipyard

**See every MCP call happening on your machine -- and replay any of them without an LLM.**

[![Go](https://img.shields.io/badge/Go-1.22+-00ADD8?logo=go&logoColor=white)](https://go.dev)
[![License](https://img.shields.io/badge/license-TBD-lightgrey)]()
[![CI](https://github.com/sloik/shipyard/actions/workflows/ci.yml/badge.svg)](https://github.com/sloik/shipyard/actions/workflows/ci.yml)

## What is Shipyard?

Shipyard is a traffic-inspecting proxy and web dashboard for the [Model Context Protocol](https://modelcontextprotocol.io/) (MCP). It sits between your MCP client (Claude Desktop, Claude Code, Cursor) and your MCP servers, capturing every JSON-RPC message in real time. A local web dashboard lets you browse traffic, invoke tools directly, and replay past requests -- no LLM required.

```
┌─────────────┐       stdio        ┌───────────┐       stdio        ┌────────────┐
│  MCP Client │◄──────────────────►│ Shipyard  │◄──────────────────►│ MCP Server │
│  (Claude,   │                    │   Proxy   │                    │ (filesystem│
│   Cursor)   │                    │           │                    │  git, etc) │
└─────────────┘                    └─────┬─────┘                    └────────────┘
                                         │
                                         │ http://localhost:9417
                                         ▼
                                  ┌──────────────┐
                                  │ Web Dashboard│
                                  │  (embedded)  │
                                  └──────────────┘
```

## Features

- **Traffic Timeline** -- real-time request/response capture for all JSON-RPC messages
- **Tool Browser** -- schema-driven forms for direct tool invocation without an LLM
- **Replay & History** -- one-click replay of any captured request, edit-and-replay, response diff
- **Multi-Server Management** -- run multiple MCP servers from a single config file
- **Auto-Import** -- discover servers from Claude Desktop, Claude Code, and Cursor configs
- **Session Recording** -- VCR-like cassettes for CI test fixtures (start/stop/export)
- **Performance dashboard** -- live health, memory, goroutines, call rate, p50/p95/p99 latency, error rate and alerts, with 15 min / 1 h / 24 h trends and a kiosk view for a wall screen (`#/performance?kiosk=1`). Its History section keeps the per-tool latency stats (up to 30 days), app health and the debug bundle. The same data is available to MCP clients through the `shipyard__performance_*` tools
- **Schema Change Detection** -- automatic polling alerts when a server's `tools/list` changes
- **Server Lifecycle** -- start, stop, restart servers from the dashboard; auto-restart on crash
- **Tool Conflict Detection** -- identifies duplicate tool names across servers

## Quick Start

## Parser fuzzing

Ordinary `go test ./...` and CI execute every checked-in `testdata/fuzz` seed as a
deterministic regression. If a focused fuzz run finds a crash or invariant failure,
minimize it, place the resulting corpus file under that target's
`testdata/fuzz/Fuzz.../` directory, and add a conventional deterministic test when
the behavior needs a clearer explanation.

Run each focused parser target locally for 30 seconds:

```bash
go test -run=^$ -fuzz=FuzzConfigDecodeRoundTrip -fuzztime=30s ./cmd/shipyard
go test -run=^$ -fuzz=FuzzJSONRPCRequestEnvelope -fuzztime=30s ./cmd/shipyard-mcp
go test -run=^$ -fuzz=FuzzMatchScopeDenyByDefault -fuzztime=30s ./internal/auth
go test -run=^$ -fuzz=FuzzTrafficQueryFilter -fuzztime=30s ./internal/web
```

### Wrap a single server

```bash
shipyard wrap --name filesystem -- npx -y @modelcontextprotocol/server-filesystem /tmp
```

### Run multiple servers from config

```bash
shipyard --config servers.json
```

The dashboard opens automatically in a native window. Add `--headless` to skip the window and open [http://localhost:9417](http://localhost:9417) in your browser instead.

### Expose Shipyard as one MCP server to external clients

If you want Claude CLI or Codex to connect to one Shipyard entry instead of
registering every child MCP separately, run the stdio bridge:

```bash
go run ./cmd/shipyard-mcp --api-base http://127.0.0.1:9417
```

This bridge:

- speaks MCP over stdio
- discovers Shipyard-managed tools through the local HTTP API
- exposes namespaced tools like `lmstudio__chat`
- lets multiple external clients connect through separate bridge processes while
  sharing one running Shipyard backend

Shipyard also exposes its own tools, under the `shipyard__` prefix:

| Tool | What it does |
|---|---|
| `status`, `list_servers`, `restart`, `stop` | Manage the child servers |
| `performance_summary` | Health, call rate, error rate, p50/p95/p99 latency, memory, goroutines, GC pauses, capture queue and drops, active alerts |
| `performance_metrics` | One metric's series over 15m, 1h, 24h, 7d, 30d or 90d (daily points, kept 90 days), optionally for one server or tool |
| `performance_alerts` | Active alerts, recent firing/resolved transitions and the alert rules |
| `tool_stats` | Calls, errors and latency percentiles per server and tool, sorted and limited |
| `performance_compare` | Up or down? Each tool's last 24 hours against its previous days (default 7): slower, faster, more or fewer errors, steady |
| `events_query` | Recent calls, child status changes and alert transitions, paginated; payloads only with `include_payload` (cut to 4 KiB, following each tool's `log_level`) |

The performance tools are read-only and answer from an in-memory snapshot, so they never slow
down proxied calls. Token scopes and gateway policy apply to them as to the other `shipyard` tools.
See `docs/performance.md`.

Example registration shape:

```json
{
  "mcpServers": {
    "shipyard": {
      "type": "stdio",
      "command": "go",
      "args": ["run", "./cmd/shipyard-mcp", "--api-base", "http://127.0.0.1:9417"]
    }
  }
}
```

### Codex note

Codex `exec` currently needs explicit per-tool approval entries for Shipyard-exposed
tools in `~/.codex/config.toml`. A server-wide setting such as
`mcp_servers.shipyard.approval_mode = "approve"` is not sufficient.

Minimal example:

```toml
[mcp_servers.shipyard]
command = "/Users/ed/Dropbox/Developer/Repos/shipyard/.shipyard-dev/bin/ShipyardBridge"
args = ["--api-base", "http://127.0.0.1:9417"]

[mcp_servers.shipyard.tools.shipyard__status]
approval_mode = "approve"

[mcp_servers.shipyard.tools.lmstudio__lms_status]
approval_mode = "approve"
```

To refresh the approval list for the currently exposed Shipyard tools:

```bash
curl -s http://127.0.0.1:9417/api/gateway/tools | jq -r '.tools[].name'
```

If you use the compiled bridge binary, rebuild it after bridge changes:

```bash
make build-mcp
```

To verify the documented Codex path end-to-end:

```bash
.shipyard-dev/verify-spec-125.sh
```

## Installation

### Desktop App (macOS)

Download `shipyard-macos.zip` from [Releases](https://github.com/sloik/shipyard/releases). Unzip and move `Shipyard.app` to your Applications folder.

Release artifacts are built as Wails v3 `.app` bundles. A local unsigned app can
be created from source with:

```bash
make package-macos
```

The package command runs the Wails v3 raw desktop build first and writes
`bin/Shipyard.app`. This is useful for local testing, but it is not a
Gatekeeper-ready distribution artifact.

**First launch for unsigned local builds:** Apple will block the app because it
is not code-signed with an Apple Developer ID. To allow it:

1. Try to open `Shipyard.app` -- macOS will block it
2. Open **System Settings → Privacy & Security**
3. Scroll down to the **Security** section -- you'll see a message about Shipyard being blocked
4. Click **Open Anyway** and confirm

macOS remembers your choice -- subsequent launches work normally. Alternatively, remove the quarantine attribute from the terminal:
```bash
xattr -d com.apple.quarantine /Applications/Shipyard.app
```

Maintainer release builds should be signed and notarized:

```bash
export SHIPYARD_MACOS_SIGN_IDENTITY="Developer ID Application: Name (TEAMID)"
make sign-macos
```

For notarization, first store Apple credentials in the keychain:

```bash
xcrun notarytool store-credentials "shipyard-notary" \
  --apple-id "apple-id@example.com" \
  --team-id "TEAMID" \
  --password "app-specific-password"
export SHIPYARD_MACOS_NOTARY_PROFILE="shipyard-notary"
make notarize-macos
```

`SHIPYARD_MACOS_SIGN_IDENTITY` is required for signing. `SHIPYARD_MACOS_NOTARY_PROFILE`
is required for notarization. The commands fail before signing or submitting if
those values are missing. `SIGN_IDENTITY` and `KEYCHAIN_PROFILE` are also
accepted for compatibility with Wails v3 Taskfile variable names. The ordinary
raw development build remains unchanged:

```bash
make wails-build
```

### CLI Binaries

Download the binary for your platform from [Releases](https://github.com/sloik/shipyard/releases), extract, and add to your `PATH`. Use `--headless` flag to run without a desktop window.

Available binaries: macOS (arm64, amd64), Linux (arm64, amd64), Windows (amd64, arm64).

### From Source

Requires Go 1.22+:

```bash
go install github.com/sloik/shipyard/cmd/shipyard@latest
```

### Homebrew (planned)

```bash
# Coming soon
brew install sloik/tap/shipyard
```

## Configuration Reference

### JSON Config File

```json
{
  "servers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"],
      "env": {},
      "cwd": ""
    },
    "git": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-git", "--repository", "/path/to/repo"]
    },
    "custom": {
      "command": "python",
      "args": ["my_server.py"],
      "env": {"DEBUG": "1"},
      "cwd": "/path/to/project"
    }
  },
  "web": {
    "port": 9417
  }
}
```

#### Server fields

| Field     | Type              | Required | Description                        |
|-----------|-------------------|----------|------------------------------------|
| `command` | string            | yes      | Executable to run                  |
| `args`    | string[]          | no       | Command-line arguments             |
| `env`     | map[string]string | no       | Extra environment variables        |
| `cwd`     | string            | no       | Working directory for the process  |

#### Web fields

| Field  | Type | Default | Description            |
|--------|------|---------|------------------------|
| `port` | int  | 9417    | Web dashboard port     |

### CLI Flags

| Flag            | Default | Description                          |
|-----------------|---------|--------------------------------------|
| `--config`      | (none)  | Path to JSON config file             |
| `--schema-poll` | `60s`   | Schema change polling interval       |
| `--name`        | `child` | Server display name (wrap mode only) |
| `--port`        | `9417`  | Web dashboard port (wrap mode only)  |

### Usage

```
shipyard wrap [--name NAME] [--port PORT] -- <command> [args...]
shipyard --config <servers.json> [--schema-poll DURATION]
```

## Auto-Import

Shipyard can discover MCP servers already configured in your local tools. The dashboard's auto-import feature scans:

- **Claude Desktop** -- `claude_desktop_config.json`
- **Claude Code** -- `~/.claude/` project configs

Servers found in these configs appear in the dashboard with a one-click import option. Already-imported servers are marked to avoid duplicates.

Access via the dashboard UI or directly:

```
GET http://localhost:9417/api/auto-import
```

## API Endpoints

The dashboard communicates via a REST API, also available for scripting:

| Method   | Path                                  | Description                      |
|----------|---------------------------------------|----------------------------------|
| `GET`    | `/api/traffic`                        | List captured traffic            |
| `GET`    | `/api/traffic/{id}`                   | Traffic entry detail             |
| `GET`    | `/api/servers`                        | List managed servers             |
| `POST`   | `/api/servers/{name}/restart`         | Restart a server                 |
| `POST`   | `/api/servers/{name}/stop`            | Stop a server                    |
| `GET`    | `/api/auto-import`                    | Scan for importable servers      |
| `GET`    | `/api/tools`                          | List all tools across servers    |
| `GET`    | `/api/tools/conflicts`                | Detect tool name conflicts       |
| `POST`   | `/api/tools/call`                     | Invoke a tool directly           |
| `POST`   | `/api/replay`                         | Replay a captured request        |
| `POST`   | `/api/sessions/start`                 | Start a recording session        |
| `GET`    | `/api/sessions`                       | List sessions                    |
| `GET`    | `/api/sessions/{id}`                  | Session detail                   |
| `GET`    | `/api/sessions/{id}/export`           | Export session as cassette       |
| `POST`   | `/api/sessions/{id}/stop`             | Stop a recording session         |
| `POST`   | `/api/sessions/{id}/replay`           | Replay an entire session         |
| `DELETE` | `/api/sessions/{id}`                  | Delete a session                 |
| `GET`    | `/api/schema/changes`                 | List schema changes              |
| `GET`    | `/api/schema/changes/{id}`            | Schema change detail             |
| `POST`   | `/api/schema/changes/{id}/ack`        | Acknowledge a schema change      |
| `GET`    | `/api/schema/current/{server}`        | Current tool schema for a server |
| `GET`    | `/api/schema/unacknowledged-count`    | Count of unacked schema changes  |
| `GET`    | `/api/profiling/summary`              | Latency profiling summary        |
| `GET`    | `/api/profiling/tools`                | Per-tool latency stats           |
| `GET`    | `/api/performance/summary`            | Performance health and KPIs      |
| `GET`    | `/api/performance/series`             | One metric's time series         |
| `GET`    | `/api/performance/tools`              | Per server/tool call stats       |
| `GET`    | `/api/performance/events`             | Recent calls, status changes, alerts |
| `GET`    | `/api/performance/alerts`             | Active alerts, history and rules |
| `PUT`    | `/api/performance/alerts/rules`       | Change alert thresholds          |
| `GET`    | `/ws`                                 | WebSocket for live updates       |

## Development

### Prerequisites

- Go 1.22+

### Build

```bash
go build ./cmd/shipyard/
```

### Test

```bash
go test ./...
```

### Tool Browser Smoke (headless browser)

The Go tests above are source-scan assertions over the embedded UI — they
verify strings exist, not that the UI behaves. A headless-browser smoke harness
(SPEC-BUG-149) drives real clicks against a live ephemeral Shipyard instance to
catch DOM/runtime regressions in the Tool Browser (group collapse toggling,
collapse retention across tool selection, persistence across reload).

```bash
npm install   # first run only — pulls playwright-core (no browser download)
make smoke
```

`make smoke` builds its throwaway binaries under `build/smoke/`, launches a throwaway Shipyard on an ephemeral
port, and drives the system Google Chrome via `playwright-core`. It is
intentionally **not** part of `make test`, so a missing browser never blocks the
Go suite. It skips gracefully (exit 0) when `node` or Chrome is unavailable.
Override the browser path with `CHROME_BIN=/path/to/chrome make smoke`.

### Lint

```bash
make quality
```

`make quality` is the repository's blocking local and CI contract: canonical
Go formatting, pinned Staticcheck analysis, `go vet`, GitHub Actions workflow
validation, JavaScript (including inline UI scripts) and zsh syntax checks,
builds, ordinary tests, and the race suite. The analyzer binaries are built
into `.tools/bin/` from exact versions recorded in `tools/go.mod` and
`tools/go.sum`; no global installation is required.

Run `make quality-self-test` to prove every static gate rejects its committed
invalid fixture. Staticcheck has no exclusions. Any future narrow exception
must identify the rule and exact location, explain why it is safe, and state
when it will be reviewed or removed in `.staticcheck.conf`.

### Dependency and workflow security

Run the deterministic local workflow-policy check with `make security-config-check`.
Run `make security-self-test` to verify both configured scanner command paths
propagate controlled known-bad findings without a live advisory lookup.
The CI security target additionally runs reachable-vulnerability analysis and
high-severity Go security analysis; it is scheduled weekly and runs for pull
requests. Dependency Review blocks pull requests that introduce a vulnerable
dependency at moderate severity or above. Scanner output is never uploaded as
an artifact. There are no approved gosec suppressions; any future suppression
must record its rule, exact location, rationale, owner, and revisit condition.

### macOS Wails GUI Smoke

After native desktop changes, run the repeatable macOS Wails v3 smoke:

```bash
scripts/macos-wails-gui-smoke.sh
```

The script builds Shipyard with `wails3 task build`, launches the native app,
checks the local HTTP server, records process/window evidence, and writes a
Markdown artifact under `reports/gui-smoke/`. The menu-bar tray steps are a
structured manual checklist because macOS menu-bar extras are brittle to inspect
without Accessibility permissions.

The checklist covers tray visibility, tray click show/toggle behavior, the
right-click menu items `Show Dashboard` and `Quit`, close-to-tray behavior, and
detaching a panel tab with `Open in New Window`.

### macOS Packaging and Release

### Canonical launchd runtime

`bin/shipyard` is the sole launchd-managed runtime binary. Smoke-harness
binaries are intentionally kept in ignored `build/smoke/` and never appear as
runtime choices. To replace the running service safely, run this from the
canonical checkout after its tests have passed:

```bash
make deploy-runtime
```

The deployment script runs the full browser smoke first, builds a temporary
replacement, migrates the LaunchAgent to the fresh
`com.argo.shipyard.app.canonical` label (avoiding the old label's code-hash
cache), and safely replaces an already-loaded canonical label. It verifies the
active program path, a changed live PID, and non-zero child tool counts before
archiving former binaries under `archive/runtime/`. On failure it restores the
prior canonical runtime and service (or the legacy service during a failed
first install) and retains the prior binaries.

Knobs: `SHIPYARD_HEALTH_ATTEMPTS` (seconds to wait for health, default 15;
raise it when a first start runs a one-time capture DB VACUUM),
`SHIPYARD_UNLOAD_ATTEMPTS` (seconds to wait for the old job to unload, default
120) and `SHIPYARD_HEALTH_ALLOW_EMPTY` (comma-separated server names allowed to
report 0 tools, e.g. an offline backend; at least one other child must still
have tools).

#### launchd log rotation

launchd appends the gateway's stdout/stderr to
`~/Library/Logs/Shipyard/shipyard-launchd.{out,err}.log`. The repo-owned
`scripts/rotate-launchd-logs.sh` rotates each `*.log` larger than 10 MB with
copy-truncate (the live file is truncated in place, so the fd launchd holds
stays valid) and keeps 3 rotated copies (`.1` to `.3`). It creates the log
directory if missing. Knobs: `SHIPYARD_LOG_DIR`, `SHIPYARD_LOG_MAX_BYTES`
(0 or negative disables rotation), `SHIPYARD_LOG_KEEP` (0 = truncate only).

Install the daily `com.argo.shipyard.logcap` LaunchAgent (replaces any older
agent with the same label) from the checkout that should own the script:

```bash
scripts/launchd/install-logcap.sh install     # renders the plist template, bootstraps, runs once
scripts/launchd/install-logcap.sh render      # print the rendered plist only
scripts/launchd/install-logcap.sh uninstall   # boot out and remove the plist
launchctl list | grep logcap                  # last exit status should be 0
```

The template is `scripts/launchd/com.argo.shipyard.logcap.plist`;
`__SCRIPT_PATH__` and `__LOG_DIR__` are substituted at install time. Re-run
`install` if the checkout moves. Test: `sh scripts/rotate-launchd-logs.test`
(also part of `make script-check`).

Shipyard uses Wails v3 packaging tasks for the desktop `.app` and GoReleaser for
the cross-platform headless CLI binaries.

| Command | Output | Credential behavior |
|---------|--------|---------------------|
| `make wails-build` | raw desktop-capable binary at `bin/shipyard` | no signing credentials required |
| `make package-macos` | unsigned `.app` bundle at `bin/Shipyard.app` | no signing credentials required |
| `make sign-macos` | signed `bin/Shipyard.app` | requires `SHIPYARD_MACOS_SIGN_IDENTITY` or `SIGN_IDENTITY` |
| `make notarize-macos` | signed, notarized, stapled `bin/Shipyard.app` | requires signing identity and `SHIPYARD_MACOS_NOTARY_PROFILE` or `KEYCHAIN_PROFILE` |
| `make snapshot` / `make release` | cross-platform CLI archives from GoReleaser | independent of macOS `.app` signing |

To inspect local signing prerequisites:

```bash
security find-identity -v -p codesigning
```

The macOS app package is produced by `wails3 task darwin:package`. Signing uses
`wails3 sign GOOS=darwin`, which runs `darwin:sign`. Notarization is explicit
through `wails3 task darwin:sign:notarize`.

### Capture retention

Captured traffic does not grow without bound. The defaults below apply when the `capture` block is absent from the config file:

| Setting (`capture` block) | Default | Meaning |
|---|---|---|
| `retention_days` | `60` | `traffic` rows older than this are deleted. Rows linked to a recorded session (`session_id IS NOT NULL`) are never pruned by age; `sessions`, `schema_snapshots` and `schema_changes` are never pruned. 60 days covers the dashboard's longest range (`30d`) plus its previous-period comparison. |
| `prune_interval_hours` | `6` | Prune runs at startup and then every N hours. |
| `jsonl_max_bytes` | `104857600` (100 MiB) | `shipyard.jsonl` is rotated when the next write would exceed this size. |
| `jsonl_keep` | `3` | Rotated files kept (`shipyard.jsonl.1` ... `.3`), so the backup is capped at about 400 MB. |

```json
{
  "servers": { },
  "capture": { "retention_days": 60, "prune_interval_hours": 6, "jsonl_max_bytes": 104857600, "jsonl_keep": 3 }
}
```

`0` or a negative value disables that limit: `retention_days <= 0` never prunes by age; `prune_interval_hours <= 0` prunes only at startup; `jsonl_max_bytes <= 0` never rotates; `jsonl_keep <= 0` keeps no rotated files (the file is discarded when it reaches the cap). Only the `--config` mode reads the `capture` block; `wrap` and the no-server mode use the defaults.

Space is returned to the OS: the database uses `auto_vacuum=INCREMENTAL`, and each prune runs `PRAGMA incremental_vacuum` and `wal_checkpoint(TRUNCATE)`. An existing database is converted once at startup with a `VACUUM` (expired rows are pruned first so the rewrite is smaller). The conversion checks free disk space first, logs its start, end and duration, and is skipped with a warning (retried on the next start) when space is short; it never blocks startup.

An existing `shipyard.jsonl` larger than `jsonl_max_bytes` is trimmed on first start to its last `jsonl_max_bytes` bytes (from a line boundary) so the space is actually freed. `/api/performance/runtime` reports `jsonl_total_bytes`, `last_prune_at` and `last_prune_rows_deleted` in its `store` section.

### UI

The web dashboard is a single HTML file with vanilla JS, embedded into the binary at compile time via `go:embed`. To edit the UI:

1. Edit files in `internal/web/ui/`
2. Rebuild: `go build ./cmd/shipyard/`
3. The design system lives in `internal/web/ui/ds.css` and `internal/web/ui/ds.js`

## Architecture

Shipyard is built with Go stdlib-first principles:

- **Proxy** -- stdio pipe relay using goroutines, one per server
- **Capture** -- SQLite (`internal/capture/store.go`) with a size-capped, rotating JSONL backup (see [Capture retention](#capture-retention))
- **Web** -- `net/http` server with `go:embed` for static assets
- **Dashboard** -- vanilla JS, WebSocket for live updates, no framework dependencies
- **Schema watcher** -- periodic `tools/list` polling with diff detection

For design decisions, see the Architecture Decision Records:

- [ADR-001: Cross-Platform Pivot](docs/adr/0001-cross-platform-pivot.md) -- why Shipyard moved from SwiftUI to proxy + web
- [ADR-002: Go Language Choice](docs/adr/0002-go-language-choice.md) -- why Go over Rust and Node
- [ADR-003: DevTools Positioning](docs/adr/0003-devtools-positioning.md) -- "Browser DevTools for MCP" product strategy
- [ADR-006: Performance Observability](docs/adr/0006-performance-observability.md) -- benchmarks, kiosk dashboard and MCP queries that never slow requests; see also [docs/performance.md](docs/performance.md)

## License

See [LICENSE](LICENSE) file.
