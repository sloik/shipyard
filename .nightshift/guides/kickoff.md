Load when: you run `/nightshift kickoff [spec-id]`, the parent-monitored wrapper around `/nightshift run`.
Covers: the receipt validity window (24 h), what the parent kickoff agent does and must not do, the small-spec lane checklist and lane telemetry, and the platform-neutral delegation wording.
Not here: the run steps themselves (`run.md` and its continuation guides) and the terminal-integrity rule (kept in SKILL.md).
Requires: `.nightshift/guides/run.md`; the parent's retained installation admission receipt.

# Kickoff guide

## Shared kickoff preflights and owner status (SPEC-NS-KIT-310)

Before installation admission, lifecycle writes, cleanup or worktree creation,
run `python3 .nightshift/kickoff_preflight.py admission --repo <project-root>
--spec-file <spec-path>`. Tracked/staged changes on the registered main checkout
refuse and name paths; untracked paths are reported only. Scope overlap with
another in_progress spec always refuses, including unselected active peers.
Legacy `--allow-overlap` is diagnostic only; retain the refusal JSON in the run log.
The coordinator rechecks scope/touches before publication and actual launch.
Absent/coarse touches with an active peer are incompatible. Repeat admission
immediately before a manual worker launch; no preview authorizes overlap.

After creating and proving worktree ownership, call
`python3 .nightshift/kickoff_preflight.py permissions --repo <project-root>
--worktree <worker-root>` before composing its brief. Record `permissions:
copied|absent|refused` and the actual copy records. Absent warns about approval
prompts; any refused/failed copy stops before briefing, including when the old
local-config `required` option was false. No broad permission grant is added.
After the in_progress transition, use `kickoff_preflight.py readback --spec-file
<spec-path>` and log `board: in_progress` or `board: stale <seen-status>`.
A stale read-back is a recorded observation, never acceptance or a new owner.

Seed the existing shared heartbeat with the permission result and UTC clock.
The actual dispatcher calls `seed_heartbeat`; manual parents use that same API
with the selected spec/run and the observed copied/absent result. The worker
must publish `waiting_on: owner_approval`, `waiting_command` and `waiting_since`
before an approval-expected call and after any denial, clearing them on resolution.
An unconfigured coordinator implementation hook refuses; a fabricated worker
success or commit is not a supported fallback. Use a real isolated harness.

On every long worker/verifier/fresh-main wait, post
`python3 .nightshift/nightshift.py status --spec <ID> --project-root <project-root>
--alarm-after 20` at the normal heartbeat monitoring interval. Exit3 means a
stale heartbeat or an owner approval wait; the latter keeps its distinct blocker
and age. Status launches no poller and writes no state. Defaults are20 minutes
and3 complete earlier same-lane lineages (`--min-samples` overrides the latter).
ETA is labelled `measured-history (n=N)` or unknown; no known lane/start, clock
gap or insufficient samples yields unknown. Elapsed uses the original lineage
start across run IDs; overlapping stage durations are never summed. A pending
SQLite WAL is explicitly unavailable to this no-sidecar-write reader.

Record each real phase boundary in the existing RunEventLog (`phase_started`,
actual spec/run/UTC clock): worker, handoff, verifier-baseline, verifier-head,
gate, close or integration. When SPEC-306 supplies it, copy its actual selected
`verification_lane` into that event. A prepared plan alone does not prove an arm
is running. The board-client equivalent is `board_ctl.py run-status`; existing
`board_ctl.py status` still reports board-service health.


**The retained receipt is only valid for `MAX_RECEIPT_AGE` (24 h) after
admission (SPEC-387).** A kickoff run that outlives 24 h will have its
terminal-integrity check reject the retained receipt as stale — reported as
indeterminate `NS-MPI-RECEIPT-INVALID` with a `receipt_check.check == "stale"`
field carrying the observed age and the 24 h limit, never as a duplicate
contradiction. As with any indeterminate/deny result, the parent preserves
the worker branch/worktree exactly as above; it must never accept this run's
result against a freshly obtained admission — that "fresh admission is not a
valid replacement" rule above applies here too. The remedy is to re-admit
(a genuinely fresh installation admission and receipt) and re-run the spec
from that admission, so its own terminal-integrity check falls inside the
24 h window on its own run. Never regenerate or backdate an admission to
retroactively cover this run's already-changed bytes — that would defeat the
receipt's binding to the exact admitted artifact.

## Two receipts and the superseded close (SPEC-NS-KIT-007)

The kickoff takes two receipts, both retained by the parent and neither replaceable by a later admission:

- **Result receipt**, admitted against the worker worktree's install (`<worktree>/.nightshift`, the
  coordinator's `_worker_install_root`) at launch, once the worktree exists. It is checked there at
  terminal, never against the main checkout, so another session's sealed release on main cannot hit it.
  `python3 .nightshift/run_validation.py ... --integrity-install <worktree>/.nightshift
  --integrity-receipt <ref> --integrity-receipt-sha256 <sha> --run-id <run>` passes that same worker install.
  `handoff`/`prepare-dispatch`: keep result receipts at `<worktree>/.nightshift`; no main fallback.
  `handoff` selects that worker install; manual `prepare-dispatch` does not replace its retained terminal-integrity check.
- **Control-plane receipt**, admitted against the parent's own install (`.nightshift`, no spec id) at launch.

Resolve a terminal check in this order, control plane first:

1. A control-plane `NS-MPI-RELEASE-SUPERSEDED` means a sealed release landed after launch. Take exactly one
   fresh shared admission against the parent install and re-check once; any second failure is a
   control-plane failure and stops integration. The result receipt is never re-admitted here.
2. A result-receipt `NS-MPI-RELEASE-SUPERSEDED` ends the run with outcome `superseded`: no merge, no
   cleanup, branch and worktree preserved, the spec returned to `ready` by a status-store transition
   record citing the attempt artifact (`acceptance/attempts/<invocation>-<sha>.json`), then a new
   admission and a new run. The old candidate is never accepted under the new receipt.
3. `receipt_check.check == "stored-result"` is a read-back of an earlier decision. With a deny current
   code it is handled exactly as that deny; with `allow` it is logged (artifact, `prior_attempts`) and accepted.

A fleet project with a single-install layout has no separate worker install, so it takes path 2.

Use this command when a board-copied prompt or human explicitly wants a parent
agent to start and monitor a Nightshift run without doing implementation work.

`/nightshift kickoff <spec-id>` is a wrapper around `/nightshift run <spec-id>`
with `kickoff_parent: true`.

The parent kickoff agent:
- invokes the `/nightshift run` flow below,
- resolves the explicit state policy and records `in_progress` on main before launch
  (commit-backed lifecycle commit or private-local durable event),
- launches or coordinates the run/orchestrator agent,
- injects the **Kickoff Parent Context** section into the launched agent brief,
- monitors progress while the run is active,
- dispatches an independent `nightshift-verifier` when the run resolves and audits
  its structured verdict with the Step 5c validator, rather than re-deriving the
  evidence in its own context,
- autonomously resolves the run at completion: verifies evidence, merges and
  cleans up if sufficient, or invokes the controller-backed unblock protocol
  before a terminal blocked escalation.

The parent kickoff agent does **not** implement, research, validate, or code the
spec directly. The run/orchestrator agent owns Nightshift startup, instruction
packet generation, context loading, implementation, validation, metrics, reports,
and commits.

This wording is intentionally platform-neutral. In Claude, use the available
Agent/subagent mechanism. In Codex, use the available agent/delegation mechanism.
If no subagent mechanism is available, report that limitation before falling back
to inline execution.

## Small-spec lane (SPEC-NS-KIT-108)

A spec is small-lane eligible when it has **at most 4 ACs**, changes **one module** (its `scope.write` is one
module plus its tests and the spec's own evidence), and has **no managed-payload change beyond that module's own
edit, the CHANGELOG line and the mechanical consequences of that edit** (the `release.write_manifest` reseal and,
in the kit repository, the fixture re-record it forces); adding, removing or renaming a managed file, or touching
an enrolment list, makes it a full-lane spec. Anything else uses the full flow above. The lane trims paperwork, never a gate: head binding, scope, terminal integrity
and independent verification are identical in both lanes.

For both full and small lanes, scope permission is not operation ownership. Resolve operation ownership in the
explicit route brief under existing authority (`ORCHESTRATOR.md` § Serialized integration queue and fresh-main
validation). On broker-owned routes, workers return relative-path intents for parent-owned CHANGELOG/version/
release-handoff surfaces and their manifest reseal; workers do not edit or reseal them. A legitimate worker-owned
mechanical operation on another route names its surface and operation explicitly. Missing or conflicting ownership
is a bounded issue to the parent before edits, not an implicit transfer of authority.

The worker brief for this lane is one page: the spec path, its `scope.write`, explicit operation ownership
(parent-owned intents or expressly assigned worker operations), the baseline commit, the exact suite
command, the report path, and the line "Read `.nightshift/guides/worker-small.md` instead of LOOP.md". It keeps the
heartbeat file path and drops the long Kickoff Parent Context text.

Condensed parent checklist, in order (the run guides give the detail of each command):

1. Take the two receipts and record `in_progress` (see above); create the worktree; launch the worker with the brief.
2. On `TERMINAL`, read the branch tip once. That sha is the candidate for everything below.
3. Run the scope gate against the candidate (`scope_guard.py`, run-7 check 6).
4. **Independent verification is mandatory.** `prepare-dispatch` with `--head <candidate-sha>`, dispatch one
   `nightshift-verifier`, then `assemble-verdict` and `validate-verdict` until the validator prints `GATE: accept`.
   The parent never re-derives the evidence itself and never substitutes a self-check.
   If the spec was amended on main after the candidate was built, re-run `prepare-dispatch` with `--contract-ref main` and the same `--head`; do not commit main's spec onto the candidate to refresh the contract.
5. Run the terminal-integrity check with the retained receipts (control plane first, as above).
6. **The merge-gate check is mandatory.** `verification_report.py merge-gate --plan --evidence --verdict --branch
   --candidate <candidate-sha>` must print `MERGE-GATE: bound <sha>`; merge exactly that sha, never the branch name.
   `stale_head` means re-verify the new tip (`stale_head` redispatch reason).
   After the exact merge, complete the existing fresh-main validation; a failure enters the same sole owner's
   settlement before integration resumes (GIT.md).
   Before merging, run `python3 release.py finding-floor` on the candidate; exit 1 refuses the merge.
7. Record `done` (transition artifact and trailers, `followup_processor.py` once, cleanup) and emit the lane event.
   Build the trailers with `record_metrics.py --commit-terminal` (BUG-NS-KIT-139).
   Before the done commit run `spec_artifacts.py untracked-refs <spec-file>`: commit its `outside` paths first, stage its `stage_with_done` paths in the done commit.

## Lane telemetry (both lanes)

Every kickoff records which lane it used, once, at terminal resolution, through the run event log
(`loop_events.py`, event `lane_recorded`); installs report the comparison with the existing
`verification_report.py throughput-report --metrics-dir .nightshift/metrics`, so no further release is needed.

```bash
python3 .nightshift/loop_events.py lane --run-id <run-id> --spec-id <spec-id> --lane <small|full> \
  --parent-tool-calls <N|unavailable> --worker-wall-s <S|unavailable> \
  --verifier-wall-s <S|unavailable> --verifier-dispatches <N> [--redispatch-reason <reason> ...]
```

`<N>` is the same parent tool-call count as the `Nightshift-Parent-Tool-Calls` trailer; `worker-wall-s` runs from worker
launch to `TERMINAL`; `verifier-wall-s` is the sum of the dispatch durations recorded with
`record_metrics.py --record-timing dispatch`; each re-dispatch adds one reason from that command's closed list. A
value the parent could not measure is `unavailable`, never 0.

Before implementation, normal instruction apply/coordinator admission checks trusted external inputs (SPEC-NS-KIT-175); follow SPEC-GUIDE.md § Required external input readiness. Exit0 alone is not eligibility; repair setup before a new run, never replace its receipt.

## Worker local config and approval waits (SPEC-NS-KIT-231)

After worktree ownership verify, use the same `worktree_local_config.py copy`
command documented in run-3.md before launch, including harness-created
worktrees. Include the following declaration contract in the worker brief:

**Owner approval wait (SPEC-NS-KIT-231).** Before any command that may prompt,
write `waiting_on: owner_approval`, `waiting_command: <one-line command or reason>`
and `waiting_since: <ISO-8601 UTC>` in the same heartbeat file; keep
`heartbeat_state: worker-started`. If a prompt is unexpected, declare the wait
at once. Remove these fields when you resume. Never include environment values;
command text has control characters removed and is limited to 200 characters.
A valid non-terminal declaration is `waiting_on_approval` at any age: show the
sanitized command and wait age (unknown for an absent/invalid timestamp), and
report "owner needed". Do not kill, restart or retry the worker because of this
wait; ask the worker and the owner before any stall action. Terminal states still
win. Without a valid wait declaration, the existing phase/20/40-minute ladder
and silent-worker stall behavior remain unchanged.


### Current launch reconciliation (SPEC-NS-KIT-298)

Follow [the task-lineage admission contract](pinned-baselines.md#opt-in-verification-economics-at-parent-boundaries-spec-ns-kit-298)
before preparation and every sample. Current owner concerns invalidate prior
automatic authority. Preserve exact completed manual observations and required
candidate-suite debt; use candidate-first conditional baseline plans. Pass the
current parent binding through wrappers and keep every output/metrics/temp sink
outside both arms. Report opt-out as unprotected. Reuse exact indexed owner/read
authority when current; completed authorized procedures need no second approval.


### Done and accepted integration

For an economics-enabled install, `PUT /api/spec/{id}/status` with `status: done`
requires an existing accepted parent integration decision on actual main. The
board reuses its original delivery run and terminal decision, including a retry
following interrupted metadata projection. The direct API and offline
`board_ctl transition` do not manufacture a new delivery record or verifier pass.
An unmerged candidate is refused even if current HEAD contains it on another
branch. A later main metadata commit is permitted by ancestry.

An explicitly authorized status-only API update may include
`status_only_authority: {spec_id: ..., action: status_only_done,
acknowledge_unmerged: true, owner_instruction: ..., authority_ref: ...}`.
It remains `delivered: false, unmerged: true` in retained metadata. The exact
owner instruction must authorize the status-only operation; requesting Done
alone does not authorize suite or distribution waivers. With no status store,
protected Done requires this explicit exception. Opt-out is unprotected and does
not assert verified delivery.


### Completion warnings and release delivery

Only `WARNING: ` is advisory. Valid pending re-pin permits Done, not delivery.
API warnings reach drag/dropdown; 400: detail/errors/warnings.
Invalid manifest/handoff blocks checkpoint. Whole-kit release
re-pins/delivers; BUG-337 exempts installs without bookkeeping. Board/CLI share
gate; `in_progress` remains kickoff-owned. Raw or unsupported Done writes refuse;
the guarded offline `board_ctl transition` supports Done replay of the existing
accepted original delivery.
Persistence failure: reconcile recovery artifact/file, retry supported writer;
never edit state manually.


<a id="parent-tool-call-tally"></a>

**Parent tool-call tally (mandatory — R1/R2, SPEC-ARGO-059).** Every completed kickoff resolution
records the parent coordinator's own tool-call count for this pass in a git-tracked artifact — not
optional, not left to discretion. **Counted:** every tool call the parent itself makes, starting
immediately after launching the run agent (Step 5) and ending at this pass's terminal resolution
(the `done` or `blocked` lifecycle commit below) — monitoring, the Step 5c verifier dispatch and
audit, the evidence gate, and the resolution commit itself all count. **Not counted:** anything the
launched run worker or the Step 5c verifier did inside their own agent invocations — the worker's
count is already captured separately (the Agent completion notification's `tool_uses` field).
There is no API-level ground truth to check this against: it is necessarily a self-tally the parent
keeps and reports as it goes, not an independently audited number — state it as counted, never
rounded or estimated. Record it in the terminal lifecycle commit (`done` or `blocked`, both below,
`commit-backed` policy only — see note there for `private-local`) as two trailers, never only in the
report or the gitignored progress artifact:

```
Nightshift-Parent-Tool-Calls: <N>
Nightshift-Resolution-Kind: <verifier-dispatched|self-verified|self-verified-experimental>
```

The optional [standalone static guard](run-4.md#optional-standalone-static-guard-spec-ns-kit-317)
runs through the same dispatch boundary for kickoff, normal and no-suite handoffs.
It does not replace the independent full suite. Hosted native source checks are ineligible.


### Owned controller containers

A main controller runs declared children; it is not another delegated worker.
Only the actual coordinator's live owner/run context, pinned parent/child tree,
and entered ancestor stack can establish that distinction. No type label,
legacy flag, worker JSON or ignored-ID list does so. Siblings, unrelated main
specs and real workers still undergo strict current overlap checks.
Initial clean admission checks index and worktree independently. Later owner
status/event writes need exact produced-byte receipts; only original protected
integration/projection receipts can advance product source. Foreign code,
config, contract, alias, staged bytes or modes refuse. Context closes on every
completion/error; completed child captures cannot be reused. This is not a
cross-process atomicity or whole-NFR proof; final native qualification remains.
