.PHONY: build test race bench bench-baseline bench-tools mcp-gap mcp-conformance coverage coverage-check coverage-check-probe format-check lint type-check script-check security-config-check security security-tools security-run security-govulncheck security-govulncheck-offline-fixture security-gosec security-self-test quality quality-self-test tools smoke smoke-build smoke-full deploy-runtime snapshot release wails-dev wails-build wails-build-server package-macos sign-macos notarize-macos build-mcp install-mcp

TOOLS_BIN := $(CURDIR)/.tools/bin
STATICCHECK := $(TOOLS_BIN)/staticcheck
ACTIONLINT := $(TOOLS_BIN)/actionlint
BENCHSTAT := $(TOOLS_BIN)/benchstat
GOVULNCHECK := $(TOOLS_BIN)/govulncheck
GOSEC := $(TOOLS_BIN)/gosec
GOVULNCHECK_OFFLINE_FIXTURE := $(CURDIR)/test/security-fixtures/govulncheck-offline
GOVULNCHECK_OFFLINE_DB := file://$(GOVULNCHECK_OFFLINE_FIXTURE)/vulndb

# The tool versions are pinned in tools/go.mod and tools/go.sum. Keeping the
# bootstrap in-repo makes local and CI analyzer behavior identical.
tools: $(STATICCHECK) $(ACTIONLINT)

$(STATICCHECK): tools/go.mod tools/go.sum
	@mkdir -p "$(TOOLS_BIN)"
	cd tools && go build -mod=readonly -o "$@" honnef.co/go/tools/cmd/staticcheck

$(ACTIONLINT): tools/go.mod tools/go.sum
	@mkdir -p "$(TOOLS_BIN)"
	cd tools && go build -mod=readonly -o "$@" github.com/rhysd/actionlint/cmd/actionlint

build:
	go build ./cmd/shipyard/

# SPEC-BUG-149/150: headless-browser smoke harness.
# Launches an ephemeral Shipyard instance and drives real clicks against the
# UI via playwright-core + the system Chrome. Intentionally OUTSIDE `make test`
# (the Go suite) so a missing browser/node never blocks unrelated work.
#
# `make smoke`      - fast path: Tool Browser only (the common case).
# `make smoke-full` - opt-in: Tool Browser + Servers + Traffic views
#                    (SPEC-BUG-150, SPEC-BUG-171/172).
#
# Skips gracefully (exit 0): node missing -> guarded here; Chrome or
# playwright-core missing -> guarded inside lib/harness.mjs.
# First run: `npm install` (pulls playwright-core; no browser download).
SMOKE_BIN_DIR := $(CURDIR)/build/smoke

# Shared: build the binaries the harness drives. Used by both smoke targets.
smoke-build:
	@mkdir -p "$(SMOKE_BIN_DIR)"
	go build -o "$(SMOKE_BIN_DIR)/shipyard-smoke" ./cmd/shipyard/
	go build -o "$(SMOKE_BIN_DIR)/stubchild-smoke" ./internal/teststubchild/

smoke:
	@command -v node >/dev/null 2>&1 || { echo "SKIP: node unavailable (install Node.js to run the smoke harness)"; exit 0; }
	@$(MAKE) smoke-build
	SHIPYARD_BIN="$(SMOKE_BIN_DIR)/shipyard-smoke" \
	STUBCHILD_BIN="$(SMOKE_BIN_DIR)/stubchild-smoke" \
	node test/smoke/tool_browser_smoke.mjs

# smoke-full: the fast Tool Browser checks PLUS the Servers view checks.
# Each harness launches/tears down its own ephemeral instance, so they run
# sequentially and independently.
smoke-full:
	@command -v node >/dev/null 2>&1 || { echo "SKIP: node unavailable (install Node.js to run the smoke harness)"; exit 0; }
	@$(MAKE) smoke-build
	SHIPYARD_BIN="$(SMOKE_BIN_DIR)/shipyard-smoke" \
	STUBCHILD_BIN="$(SMOKE_BIN_DIR)/stubchild-smoke" \
	node test/smoke/tool_browser_smoke.mjs
	SHIPYARD_BIN="$(SMOKE_BIN_DIR)/shipyard-smoke" \
	STUBCHILD_BIN="$(SMOKE_BIN_DIR)/stubchild-smoke" \
	node test/smoke/servers_smoke.mjs
	SHIPYARD_BIN="$(SMOKE_BIN_DIR)/shipyard-smoke" \
	STUBCHILD_BIN="$(SMOKE_BIN_DIR)/stubchild-smoke" \
	node test/smoke/traffic_smoke.mjs

# Builds, smoke-tests, and then atomically promotes the sole launchd runtime.
# The script refuses to archive legacy binaries until launchd proves the
# canonical runtime is live.
deploy-runtime:
	scripts/deploy-canonical-runtime.sh

# Build and install the MCP bridge (used by Claude Code CLI / Desktop)
# Requires ad-hoc signing so macOS will allow Claude Code to spawn it.
build-mcp:
	go build -o .shipyard-dev/bin/ShipyardBridge ./cmd/shipyard-mcp/
	codesign -s - --force .shipyard-dev/bin/ShipyardBridge

install-mcp: build-mcp

test:
	go test -count=1 ./...

race:
	go test -race -count=1 -timeout 5m ./...

# Performance benchmarks (docs/performance.md). Deliberately NOT part of
# `quality`, `test`, or CI: timings on shared machines are too noisy to gate on.
# The non-interference gate is a deterministic test that runs with `make test`.
BENCH_PKGS ?= ./internal/performance ./internal/proxy
BENCH_COUNT ?= 6
BENCH_TIME ?= 1s
BENCH_BASELINE := docs/performance/baseline.txt

bench-tools:
	@mkdir -p "$(TOOLS_BIN)"
	GOBIN="$(TOOLS_BIN)" go install golang.org/x/perf/cmd/benchstat@v0.0.0-20261209194708-331cfee220ce

bench: bench-tools
	@mkdir -p .bench
	go test -run '^$$' -bench . -benchmem -benchtime $(BENCH_TIME) -count $(BENCH_COUNT) $(BENCH_PKGS) | tee .bench/latest.txt
	"$(BENCHSTAT)" $(BENCH_BASELINE) .bench/latest.txt

# Replace the committed baseline with the latest `make bench` run.
bench-baseline:
	@test -s .bench/latest.txt || { echo "run 'make bench' first"; exit 1; }
	cp .bench/latest.txt $(BENCH_BASELINE)

# SPEC-BUG-181: MCP 2026 migration harnesses. Deliberately NOT part of
# `quality`, `test`, or CI. `mcp-gap` reports the known gaps G1-G7, which stay
# red until SPEC-BUG-182..185 close them. `mcp-conformance` runs the pinned
# official conformance CLI against the fixture server and clients (needs node).
mcp-gap:
	scripts/mcp-gap-suite.sh

mcp-conformance:
	scripts/mcp-conformance.sh

# The checked-in baseline is a floor, never an automatically rewritten target.
# `coverage` emits a fresh, deterministic report; `coverage-check` makes that
# report blocking for both CI and Nightshift.
coverage:
	python3 scripts/coverage_ratchet.py collect

coverage-check: coverage
	python3 scripts/coverage_ratchet.py check

# A controlled regression fixture proves the ratchet rejects both a lower total
# and a lower package floor. It succeeds only when the check rejects it.
coverage-check-probe:
	@! python3 scripts/coverage_ratchet.py check --report .nightshift/coverage-fixtures/regressed.json

format-check:
	@unformatted="$$(git ls-files '*.go' | xargs gofmt -l)"; test -z "$$unformatted" || { echo "Go files require gofmt:"; printf '%s\n' "$$unformatted"; exit 1; }

lint: tools
	"$(STATICCHECK)" ./...

type-check:
	go vet ./...

script-check: tools
	"$(ACTIONLINT)" .github/workflows/*.yml
	node scripts/check-js-syntax.mjs internal/web/ui/ds.js internal/web/ui/performance.js internal/web/ui/index.html
	node --test internal/web/testdata/*.test.mjs
	zsh -n scripts/*.sh
	zsh scripts/deploy-canonical-runtime.test
	sh scripts/rotate-launchd-logs.test

# Static workflow policy is local and deterministic; scans remain a separate
# explicit target because their vulnerability databases are intentionally fresh.
security-config-check:
	scripts/check-security-config.sh

security-tools:
	@mkdir -p "$(TOOLS_BIN)"
	GOBIN="$(TOOLS_BIN)" go install golang.org/x/vuln/cmd/govulncheck@v1.4.0
	GOBIN="$(TOOLS_BIN)" go install github.com/securego/gosec/v2/cmd/gosec@v2.22.10

# No scanner output is uploaded or echoed through an environment expansion.
# There are currently no gosec suppressions; any future exception must carry
# rule, exact location, rationale, owner, and revisit condition in the policy.
security-govulncheck:
	"$(GOVULNCHECK)" ./...

# This is deliberately separate from the production scanner target above. It
# proves the pinned govulncheck release can consume the checked-in advisory
# fixture over file:// while Go module and checksum lookups are disabled.
security-govulncheck-offline-fixture:
	GOPROXY=off GOSUMDB=off GOVCS='*:off' "$(GOVULNCHECK)" -C "$(GOVULNCHECK_OFFLINE_FIXTURE)" -db "$(GOVULNCHECK_OFFLINE_DB)" ./...

# gosec walks directories itself, so it would also load the nested Go modules
# below. It cannot type-check them from the root module, and those load errors
# fail the gate even with zero findings. They are not part of the shipped
# module (`go list ./...` excludes them), and the fixture has its own offline
# govulncheck target above.
GOSEC_EXCLUDE_DIRS := -exclude-dir=test/security-fixtures/govulncheck-offline

security-gosec:
	"$(GOSEC)" -exclude-generated -severity high $(GOSEC_EXCLUDE_DIRS) ./...

security-run: security-config-check security-govulncheck security-gosec

security: security-tools security-run

# Hermetic wrappers prove both command paths propagate a scanner finding without
# requiring a live vulnerability database or weakening production configuration.
security-self-test:
	scripts/security-negative-tests.sh "$(MAKE)" "$(CURDIR)"

# The canonical blocking quality contract. CI and local development must call
# this target rather than duplicating a subset of its checks.
quality: format-check lint type-check script-check security-config-check build test race

# Negative probes prove that each static gate is capable of rejecting malformed
# input. They are intentionally separate from the normal quality target.
quality-self-test: tools
	scripts/quality-negative-tests.sh "$(STATICCHECK)" "$(ACTIONLINT)"

snapshot:
	goreleaser release --snapshot --clean

release:
	goreleaser release --clean

# Desktop app targets require the wails3 CLI at the github.com/wailsapp/wails/v3
# version in go.mod (scripts/check-security-config.sh enforces the CI pin).
wails-dev:
	wails3 dev

wails-build:
	wails3 task build

wails-build-server:
	wails3 task build:server

package-macos:
	wails3 task darwin:package

sign-macos:
	wails3 sign GOOS=darwin

notarize-macos:
	wails3 task darwin:sign:notarize
