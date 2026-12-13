Load when: following pinned-briefs.md for predeclared verifier baseline corrections.
Covers: the complete continuation section relocated from pinned-briefs.md.
Not here: parent workflow and gates (see pinned-briefs.md).
Requires: read pinned-briefs.md first; all its gates remain in force.

### Predeclared baseline corrections (BUG-NS-KIT-170)

Before any suite execution, the trusted dispatch caller may supply `expected_baseline_fix` with `schema_version: 1.0.0`, current `spec_id`, exact `source: {baseline_commit, head_commit, spec_sha256}`, unchanged complete configured `command`, and `targets: [{test_id, ac_id}]`.
Legacy nodes require literal AC bindings. Operational tuples use a parent `SamplingAnchor`/`sampling_provider`: retain approval bytes, expected digest and pinned contract outside author/verifier surfaces; freeze reviewed mappings and full ordered collections before dispatch. Plan, environment, rationale or human-labelled rows cannot authenticate themselves.
Use `run_expected_baseline_fix_sample` in both arms with unique invocation IDs, private external output and configured timeout. Operational members receive exact `command` and separate `sampling_anchor=dispatch.sampling_anchor`. Run every member in order with plugins/options, raw exits, closure and full collection; no masked shell tuple.
Ask the trusted shared eligibility/count helper for the independently reproduced decision using the original plan and both footprints before resampling. Only an eligible baseline-only correction may use one complete actual sample per arm; head/unexpected failures, changed tests/assertions, skips/xfails, flakes, launch gaps, missing proof and legacy plans keep the strict rule.


### Opt-in verification economics at parent boundaries (SPEC-NS-KIT-298)

Set `verification_economics.enabled: true` to protect supported parent preparation,
coordinator, recovery and native sampler routes. Disabled callers retain legacy
behavior and are explicitly unprotected. Raw shell is outside this boundary.
Use `verification_economics.admit_launch`; `checkpoint` is the shared durable
accounting/review record, never a lifecycle owner or a suite waiver.

Retain one original `plan`: `scope` (approved path patterns), `obligations`,
`commands` and `allowances`. Each command names `command`, `required`,
`duration_seconds` and `provenance: measured|estimated|unknown`; unknown duration
is null. Allowances optionally name `task_seconds`, `stage_seconds` and
`retry_allowance`; no numerical defaults or currency conversion are supplied.
Historical required verification above the task allowance holds before launch.
A missing plan holds. Every actual command must have an exact original command
entry also naming `role`, typed `obligations` coverage keys and `comparison`
(null except comparative commands). Cost-only historical entries cannot admit
an unplanned command. Candidate commands cannot cite a manual-method gap.
Typed obligations use `{id, method, locale, behavior}` with a commissioned
`method: manual|candidate_suite|focused_check|implementation|comparison`. Coverage keys are `id@method@locale@behavior`: EN and PL,
distinct behaviors and a mandatory candidate suite remain distinct even under
one AC. ID-only legacy plans cannot consume manual proof. Mapping a method to
commissioned language requires independent source review; IDs alone prove no
semantic match.

Every launch names `launch: {obligations, new_information,
evidence_insufficiency, role, comparison_purpose, expected_seconds}`. Obligations
are unresolved coverage keys; role is `candidate`, `baseline`, `focused` or
`implementation`. A justification sentence cannot manufacture a gap. Retained
evidence includes portable original `path`/`sha256` references, contract projection
and relevant input hashes (`input_root: project` resolves production paths from
the actual spec-derived project root; artifact references stay kit-relative);
manual observations bind candidate, locale, behavior,
completed outcome and indexed original owner authority. Candidate-suite proof
uses the existing ledger validator. Manual proof cannot satisfy that method.
Irrelevant report/status/checkbox edits preserve product proof; changed relevant
inputs invalidate only dependent observations.

Candidate-first plans use `sampling.policy: candidate_first_conditional_baseline`.
Run the independently required candidate suite. Admit a baseline only for
`failure_attribution`, `unproved_baseline_failure`, or an
`unresolved_comparative_experiment`, naming the unresolved comparison. A missing
ledger and the former default pair mandate are not comparison purposes.
A baseline command's `comparison: {kind, obligation, evidence}` binds its exact
comparative gap. For failure attribution, `evidence` names a logical key in the
current `comparison_evidence` map. That key retains `{process: {path, sha256},
raw: {path, sha256}}` for the actual failed candidate command with matching current
source identity, native exit and raw-output digest. An enum or unrelated failed
command is insufficient. Other comparative purposes require an indexed original
`comparative_obligation` record naming the unresolved experiment and candidate.
Candidate-only assembly/validation retains real head samples and both-arm
footprints, reports comparison unavailable and makes no comparative findings.
Existing flaky/sampling, scope, containment, acceptance and fresh-main gates remain.

The private `--economics-context <json>` transport carries current plan, launch,
receipts, evidence and owner signals. Handoff forwards a parent-owned
`--economics-binding` file; preparation and each sample reread it. Direct
`prepare-dispatch`, `suite-sample`, expected-baseline and native-head wrappers
consume the same boundary; direct inner sampler calls cannot bypass it.
Coordinator accepts `--economics-context`; its provider rereads the file before
implementation and candidate validation. Reuse the same binding with existing
`RunEventLog(..., economics_binding=...)` heartbeat/phase events (or the parent's
`NIGHTSHIFT_ECONOMICS_BINDING`). Those events observe the actual clock. Stable
interval IDs deduplicate; overlapping task/stage intervals use their union;
rollback/unavailable values stay unknown. Current tracked production changes
against the retained kickoff revision expose scope growth. Native, implementation,
preparation and human/queue wait stay separate. Original receipts/failures survive.

Use `owner_signal: {event_id, statement}` to retain the original concern epoch.
Duplicate concern events replay; a new owner event with identical wording is a
new authority boundary. A concern stays held across restarts, recovery and new
run IDs. Numeric allowances, scope growth and no-information repeats use the same
reason-coded record. Healthy running children continue; the next launch holds.
A hold never declares Done/Blocked or stops independent eligible work.

A continuation binds `decision_digest`, `kind: continue`, `authorized_by:
human:<owner>`, `statement`, `evidence_delta` and finite positive
`budget: {invocations, duration_seconds}`. Actual admission also requires
`owner_authority: {reference, request}` for the indexed original human
instruction, covering action/current candidate/exact command/scope/decision and
concern. Each exact continuation is consumed
once, under a lineage lock, and cannot renew itself. Preparation and native
execution have distinct actions; review prechecks consume neither. Exhausted,
stale, changed-input and wrong-authority dispositions refuse. `reuse` delegates
eligibility to the ledger/recovery owner; `propose_amendment` and
`recommend_replacement` hold for the existing amendment/owner path. A disposition
cannot invent evidence, waive a candidate suite or erase an explicit concern.

Reuse completed manual authority through `authority_eligibility` using the
original indexed human decision and exact action/candidate/locale/behavior/scope.
Recording an already authorized observation needs zero extra approval requests.
`required_read_eligibility` reuses an indexed read record only for unchanged
applicable inputs; changed stack/protocol hashes require their read again.
Generic Done instructions never imply suite/TestFlight waivers. Newly blocking
oracle claims flow through `ac_review.validate_oracle_claims`, with original
requirement quotes, observation boundaries, retained evidence and independent
source review; structural validation alone cannot establish owner intent.

Before any sampler setup/mkdir/native child, preflight output, metrics, setup and
temporary destinations after path/symlink resolution. All must lie outside both
read-only arms. External output with default in-arm metrics refuses and names
`--metrics-dir`; pass `--read-only-arm` for nonstandard arm names. Preserve
post-command footprints and polluted historical records. Preflight proves no
suite pass. No application benchmark or extra native pair is run for economics.


### Verification economics summary at verification/recovery (SPEC-NS-KIT-183)

Opt-in full/small/recovery parents use `verification_economics.checkpoint`:
`status`, `reason_codes`, `decision`, `disposition`, `unmet_obligations` and scoped
`cumulative` measurements belong in the existing parent brief/progress/report.
See `run-3.md` § Opt-in verification economics at parent boundaries for setup,
finite fixtures and authority. `unblock_spec.prepare` / `resume_recovery` expose
the same summary before retry; pass `--economics-context <private-json>`.
`review_needed` stops automatic launch; retain original eligibility, failures and
unmet gates. Existing reuse/authority contracts, healthy operations, hard budgets,
default/opt-out behavior and distinct fresh-main remain unchanged.


### Sample input contract

`arm_isolation.<arm>.runtime` is required for both arms and must be the same non-empty string: for a
sequential plan run one fixed command (e.g. `python3 -c "import sys;print(sys.version)"`) in each arm
directory and copy its output; under a `devices` plan also set `device` to that arm's assigned device
(omit `device` otherwise). `started_at`/`ended_at` (ISO-8601) are optional for each arm. A sample is the raw `pytest -q` (or junit) output of one run, as `{"path": <file>}` or `{"output": <text>}`.
Accepted sample forms: `pytest -q` output, junit XML, `python -m unittest` output (`Ran N tests`, then `OK` or `FAILED (...)` with `FAIL:`/`ERROR:` headers) and `xcodebuild test` output (`Test Case ... passed|failed` lines plus `Executed N tests, with F failures`). Any other output is refused, and so is output that matches two forms. For another runner give a structured sample instead of `{"path": ...}`: `{"executed": true, "failing": [names], "failed": n, "passed": n, "skipped": n}`, where `failed` equals `len(failing)`.
A `started_at`/`ended_at` that is null, empty, `"None"` or `"null"` counts as absent: give both fields of an arm or neither (one alone is refused).


### Existing accounting and reporting continuation

The original accounting, reporting and identity details below remain applicable.
Use the SPEC-NS-KIT-298 admission contract above for current typed launch/owner
schemas and conditional baseline decisions; its holds govern the next launch.
The former unconditional pair requirement is retired.

### Opt-in verification economics at parent boundaries (SPEC-NS-KIT-183)

When `verification_economics.enabled: true`, the full and small parent use the
same `verification_economics.checkpoint` decision/disposition summary. Include
its `status`, `reason_codes`, `decision` and `disposition` hash references,
`unmet_obligations` and separately scoped `cumulative` measurements in the existing
parent progress, next brief and report. Preserve native failure artifacts.
The default/opt-out route keeps its existing launch behavior and gate inventory.

Before expensive preparation, `verification_report.run_handoff` calls
`RealHandoffSteps.verification_economics`; supply the optional parent
`--economics-context <private-json>` transport. Its `intent` names a stable
`action_id`, `expected_new_evidence` and/or `changed_boundary`. Reuse that action ID
on a restart; a distinct proposed action gets a distinct ID. Current source,
contract, runtime/environment and exact command identities are recaptured, never
copied from the owner's old disposition. Environment values are hashed privately.

Owner cost/oververification signals and repeats without named new evidence are
on within this opt-in feature. Numeric soft thresholds have no defaults.
`soft_duration_seconds` compares observed native command wall time; it does not
pretend to measure reasoning, preparation or waiting. `soft_invocations` compares
observed launches. `soft_spend: {amount, currency}` uses only retained known spend
in that exact currency; unknown spend alone is not a refusal. No extra native
sample, application benchmark, polling loop or cost/provider collection is added.

Use `import_native_receipt` for existing `suite-sample` process/native records;
use `import_timing_receipt` for retained completed `record_metrics` stage snapshots
(`surface_preparation` or `coordination_gate_wait`). Pass these as `receipts` in
the transport, retaining their portable original file/hash references. Native,
preparation, reasoning and human/queue time are separate; unmeasured values are
unknown. Same-receipt imports deduplicate across recovery/new run IDs and spec
parents in indexed decision/context artifacts. Changed or missing originals,
conflicting identities and corrupt history refuse rather than reset the budget.

A nonempty `owner_signal` or another reason yields `review_needed` before launch.
It is a recommendation, never blocked, Done or permission to skip a required gate.
The parent retains the original decision and supplies one immutable `disposition`:
`decision_digest`, `kind`, `authorized_by: human:<owner>`, `statement`,
`evidence_delta` and `budget`. Supported kinds are `continue`, `reuse`,
`propose_amendment` and `recommend_replacement`. A continuation's evidence delta
must name the proposed new evidence or changed boundary, with finite positive
`budget: {invocations, duration_seconds}`. No agent judgment waives a gate.
Drift or additional receipts invalidates the old disposition; reevaluate without
resetting the retained lineage. A conflicting disposition is refused.

`reuse` delegates to existing ledger/recovery eligibility APIs with current pinned
identity and contract binding; it grants no fresh-main/safety/scope waiver. The
parent applies the existing eligible reuse plan and retains all still-required
obligations. An amendment/replacement is only a proposal for its existing authority
contract. A healthy already-running operation is never signalled by this soft
checkpoint; existing hard budgets, original receipts,
sole lifecycle/integration owner and distinct fresh-main gate remain unchanged.

Prelaunch fixture inventory is finite: unchanged-proof owner review; changed-source
or runtime continuation; identity/replay/unknown-cost/receipt-lineage controls;
owner/no-new-evidence/each configured soft trigger; unauthorized waiver, fabricated
zero, budget reset and terminal-Done refusal; healthy-operation and opt-out controls.
First delivery observes only the two disposable LE1 entrypoints with actual decision
artifacts and launch dispositions. Measurement is not an adoption/savings claim.

Before this step, read [Worker local config and owner approval waits](worker-local-config.md) for the required continuation instructions.

Before any command that may prompt, declare `waiting_on: owner_approval`,
`waiting_command` and `waiting_since` in the heartbeat; remove these fields
when you resume. Follow the linked guide for the complete copy/wait contract.

Native-head review pins the full effective CLI-child environment, including its
owned capture options, before authority is evaluated. Unowned selection changes
remain identity changes. The expected-baseline sampler validates its exact trusted
observer additions before normalizing those additions for economics; inherited
`PYTEST_ADDOPTS`, plugins, paths and other execution values remain bound and
unchanged. Explicit execution environments also feed temporary-destination
preflight. Neither wrapper mutates the parent's global environment.
