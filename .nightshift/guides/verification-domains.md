Load when: configuring domain selection or native result reuse.
Covers: catalog ownership, impact, runtime profiles and invalidation.
Not here: workflow dispatch, lifecycle authority or release rollout approval.
Requires: committed catalog/profile and genuine native execution evidence.

# Verification domains

Nightshift's canonical source uses `suite_lanes.py` as its test-selection authority. The committed `commands.domain_catalog_file` identifies exact input owners, dependency edges and a disjoint test-module partition. `commands.domain_suite_policy: pytest-modules-v1` derives suite commands from `commands.test`; it preserves its interpreter, dependencies and worker options and replaces the complete test-root suffix with the suite's module inventory.

The selector considers declared scope, actual changed paths and applicable main drift together. A dependency change includes every transitive consumer. An unknown input, malformed catalog, incomplete partition or unsupported command syntax requires the original full command. Catalog mode does not generally exempt Markdown, specifications, reports or generated inputs. Missing evidence cannot be replaced by a declaration that files are unchanged.

A spec's sibling configuration owns its capture: `canonical/specs/...` uses `canonical/config.yaml`, and an installed `.nightshift/specs/...` uses that installation's configuration. Acceptance revalidates committed authority. Equal configuration text in a different namespace does not transfer ownership.

Named suite selection never removes source review, scope, integrity, independent-verifier, red-proof, head-execution or fresh-main requirements. Lint, type checks and builds keep their own policy. The complete aggregate test root and release qualification remain available. The filtered `test_fast` command is not a complete qualification.

Result reuse is a separate authority. The native domain library can capture and compose controlled results and restore them through a repository-bound durable store. The direct-Python post-merge profile below is opt-in; canonical cache admission remains disabled. Caller JSON, recomputed receipt hashes and collection-only output are not authenticated passes. Existing full-ledger readers continue to reject partial domain receipts. Source-bound formal campaigns and native runtime evidence retain their original inputs and timestamps.

Portable and headless checks may run on the existing Oracle runner. Checks requiring real macOS behavior remain on the Mac. Respect the combined six-pytest/two-TLC limit, including nested processes; use immutable source checkouts and retain commands, logs and exact case inventories. No VoiceOver checks.

## Opt-in post-merge native results

`commands.domain_results` can declare `policy: native-python-pytest-v1` and an `external_inputs` mapping of named repository-relative context files. This first profile requires `commands.test` to name the actual running Python executable followed by `-m pytest -q -n 0 -o junit_family=xunit2` and the complete test roots. The normal compiler supplies every module command. Every current tracked input must have an owner before cache admission; paths cannot become harmless merely by moving into an older baseline. Repository-file values must remain inside the owned repository. Explicit scoped external declarations below extend those context bindings; unsupported runner syntax remains unavailable.

The existing post-merge controller supplies its live capability and repository-bound StatusStore. Build and existing non-test gates run first. A complete qualification restores only compatible genuine native receipts, executes missing suites, and performs fresh complete aggregate discovery. Native failure fails the attempt without replay. An unavailable optional cache can leave a fully native passing result uncached; it cannot fabricate durable evidence. Reuse preserves original producer identities and timestamps and remains limited to the same controlled native context.

Unsupported or absent profiles retain ordinary native selection. Unknown/full selection retains the full command. Existing flaky-settlement context retains its prior policy. This route does not turn partial native records into legacy full-ledger proof or change a spec's lifecycle. Canonical's uv command remains outside this first result profile; canonical cache activation and verifier/release consumers are still pending.

The supported profile binds the actual resolved working directory; it cannot reuse a path-sensitive result in another worktree merely because Git content matches. Input hashes cover materialized file bytes and permissions, including Git-clean line-ending or mode differences. Inputs and runtime are snapshotted before collection and rechecked afterward. The declared owner inventory must match the current tracked names. A validator whose working directory differs from the prepared qualification is refused; the normal controller retains ordinary native validation for unsupported directory layouts.

## Opt-in uv runtime measurements

`native-uv-pytest-v1` retains the existing compiler's declared uv dependency tuple, Python selection, pytest options and module inventory. An owned wrapper records the interpreter, installed files (including files outside distribution metadata), bytecode, modes, import paths and effective environment before entering pytest. It appends only JUnit output and xunit2 metadata options. The native observation must match fresh probes; neither a passing native exit nor a controller-interpreter measurement can substitute for that match.

The existing parent-bound preflight materializer remains required. Literal shell and uv forms share one parser; unsupported expressions and unknown flags do not gain authority. Actual resolved virtualenv site paths, anchored source/config/environment identity and dependency-file checks survive replay. Durable reuse and complete fresh aggregate collection retain their existing ownership and case checks. Two ledger-owned observation destinations are excluded from the runtime environment digest; ordinary environment values remain bound. Audited suite code must treat those reserved destinations as observation channels. Canonical cache activation, complete external-state audit and remaining verifier/release integration are still pending.


## Explicit external tool and resource bindings

An opt-in profile can extend its existing `external_inputs` map with scoped
runtime declarations. For example:

```yaml
domain_results:
  policy: native-uv-pytest-v1
  external_inputs:
    javascript:
      kind: executable
      value: node
      suites: [viewer]
    browser:
      kind: environment-tree
      value: NIGHTSHIFT_BROWSER_RESOURCES
      suites: [viewer]
```

`executable` resolves a simple executable name from the actual cwd/PATH on every
observation. `environment-file` and `environment-tree` resolve the explicitly
named environment variable; configure the machine path privately. Suite names
must exist and may not be empty or duplicated. Legacy repository-relative file
values continue to apply to every suite. A resource declaration describes an
input; it grants no command, source-scope, lifecycle or result authority.

`playwright-headless-shells` (value `chromium`) follows Playwright's own lookup:
`PLAYWRIGHT_BROWSERS_PATH` when set, otherwise the per-user default cache. It binds
every `chromium_headless_shell-*` tree there, so ordinary sessions need no extra
setting; `PLAYWRIGHT_BROWSERS_PATH=0` or no headless build earns no reuse.

Tree identity covers complete relative membership, file bytes, permissions,
directory ownership and file-link resolution. Linked directories, links escaping
the tree, special files and trees exceeding100000 entries refuse reuse; missing
resources or invalid declarations retain ordinary native validation. Binding an
executable alone does not assert its shared libraries or runtime data are covered:
declare the actual additional inputs, or leave the profile unactivated. Packaged
Python distribution files are already observed; separate browser downloads and
PATH tools need their own bindings. A suite uses its declared resources; complete
composition also rechecks the union. Unchanged core results can survive a
viewer-only resource-content change. Canonical cache admission remains disabled
until the real resource inventory and complete qualification are finished.
