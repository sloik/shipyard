# Metrics Schema — Failure Fields (SPEC-045 addendum) + Synthesis Gate Note

> This file documents the **failure-record fields** consumed by
> `canonical/knowledge_writer.py` (`extract_failure_info()` / `write_attempt()`).
> For the full per-spec metrics YAML schema, see `canonical/metrics/_SCHEMA.md`.
> SPEC-028 adds an optional `phases.synthesis_gate` block when Step 9.7 fires.

## Delivery evidence joins (SPEC-NS-KIT-209)

The existing `verification_report.py throughput-report` adds
`delivery_observations.schema_version: "1.0.0"`. Legacy project/lane distributions
remain separate. Declare optional local inputs with `--delivery-sources` pointing
to a JSON list of objects containing `kind`, `path`, and explicit opaque
`repository_id`/`project_id`. Relative paths resolve against that descriptor.
Inputs are read only, bounded to64 sources,2MiB per JSON/JSONL file and10,000 rows per source; existing SQLite stores use bounded read-only queries for at most256 explicit spec IDs.
The report never creates, binds or migrates a status store. `terminal_store` uses
the existing read-only projection accessor and explicit bounded `spec_ids`.

Supported kinds are `events`, `economics`, `fresh_main`, `dispatch`, `terminal`,
`terminal_store`, `native`, `activity`, and `release`. Native inputs retain the
suite-sample `kind: native`, `invocation_identity`, `native_exit_code`, `wall_s`
and original creation fields. No import launches a native command. Receipt-based
observations carry `observation_origin: receipt`; they cannot inflate emission
coverage or become additional independent samples. A completed release requires
existing positive-delivery validation against the declared `manifest_path` and,
when needed, `canonical_root`; a pending or opaque legacy release token proves
no released stage. Input locators never enter the public join output.

`records` are keyed by explicit repository/project, spec, run and optional attempt.
Stable observation IDs or receipt-content digests deduplicate identical repeats;
conflicting identities are quarantined in `unjoinable`. Only recorded economics
`lineage` creates `lineage_links`; spec-name similarity, filenames, mtimes and Git
dates do not create joins. Stages `ready_restored`, `candidate_accepted`,
`integrated`, `projection_complete` and `released` are independent nullable facts.
Ready restoration and an accepted decision awaiting projection do not imply
integration or release. Product, diagnostic, admissibility and settlement outcomes
remain separate; omitted measurements and original native age stay unknown.
Original interval endpoints survive; overlapping intervals are not summed into an
invented wall-clock duration. Avoided runtime is explicitly `estimated`, never
measured savings, execution or an additional sample.

Coverage counts independently retained supported demand receipts, then emitted
observations matching those demands. Mark a declared finite population complete
only when its full retained inventory was enumerated: `population_complete: true`.
Economics imports use recorded proposal action IDs, eligibility, dispositions and
validated record digests; fresh-main imports check advisory metadata against the
unchanged core decision digest. Dispatch matches are offers, not consumption.
Eligible replacement/amendment dispositions and abandoned demands remain in the denominator. Missing inventory,
unsupported populations, malformed receipts and incomplete legacy identity produce
unknown eligible/observed totals, never100percent inferred from emitted rows.
An empty, genuinely complete inventory is distinct from an unavailable population.

`delivery_observed` emissions use existing run logs. Their bounded public fields
are IDs, reason codes, digests, versions, enums, timestamps and numeric/unknown
measurements. Opaque repository/component IDs are recorded at the parent boundary
from its explicit Git/install context; readers never recover private paths.
Raw prompts, commands, environment/configuration values and private paths are not
projected. Optional normalization, context or sink failures cannot alter native
returns, reuse/recovery eligibility, required safety receipts, lifecycle, merge or
cleanup. Economics observations follow required receipt persistence and never
change its decision digest or owner disposition. Fresh-main consumption follows
the existing owner decision; the independent head and original native proof remain
required. Recovery observation is emitted after the existing Ready transition.

A separately commissioned future adoption study may stop at20 eligible deliveries
or14 days. Coverage90percent and a20percent candidate-to-integration median reduction
are hypotheses, not implementation acceptance criteria. Preregister scope, producer
identity and compatible comparisons separately; insufficient evidence is inconclusive.
No extra native runs or new completion/live gate are introduced to collect samples.

## Emission path (SPEC-067)

Per-spec metrics are emitted by **`canonical/record_metrics.py`**, not hand-authored
by the model. The script writes one schema-valid YAML, deriving most fields from git
and `config.yaml` and computing the `satisfaction` block from objective inputs. See
LOOP.md Step 13 for the invocation. There is no separate post-run JSON aggregate —
`analyze_metrics.py` reads the per-spec YAMLs directly.

## Follow-up lineage and incidence metrics (SPEC-236)

`followup_metrics.py` seals versioned JSON lineage records beneath the ignored
metrics/report surface. Each record has a stable operation key, project/run/source
IDs, optional created child ID, closed cause/detail/phase/outcome values, derived
`source_contract_incomplete`, source hash, timestamp, and approved relative evidence
references. Replays are byte-idempotent. The aggregate reports explicit numerator,
eligible denominator, nullable value and `sample_state`; it treats a recorded zero
suggestion decision as an eligible observation. Fleet/public projections allow only
controlled categories, counts, rates, time buckets and source hashes.

## Private Dropbox observability boundary (SPEC-187)

When explicitly enrolled, `observability.sink: private-dropbox` stores immutable
private artifacts outside the repository. Public configuration and aggregate-safe
projections contain only controlled categorical/count/duration values and
fingerprints. Redacted private evidence remains in the operator store. Raw logs,
prompts, command arguments, environment values, secrets, application/user data,
absolute paths, and remote URLs are forbidden in every class.

## Prospective real-use experiments (SPEC-238)

Tracked `experiments/*.yaml` descriptors preregister a revision-bound hypothesis,
eligible population, event chain, numerator/denominator, thresholds, stopping rule,
producer fingerprint, privacy class, and invalidating assumptions. The private
observability store owns immutable `experiment_event` and `experiment_result`
objects. Events are per-project sequence/hash chained and carry only UUIDs,
digests, controlled identifiers, enums, booleans, counts, durations, and versions.

`reports/_wip/experiment-status.json` is replaceable derived state. The board
`/api/experiments` route and fleet snapshot expose only experiment/source IDs,
revision, state, review trigger, sample state, eligible count, integer numerator
and denominator, nullable value, evidence scope, conclusion, and bounded timing.
Raw observations never cross that projection. Empty denominators are
`sample_state: no_samples` with `value: null`; passive observations cannot support
a controlled or randomized claim. Unsupported or invalidated sealed results use
the existing SPEC-236 follow-up processor exactly once.

## Recovery telemetry and run projection (SPEC-188)

Recovery observations use the existing run event stream only: `capability_probe`,
`recovery_attempt_started`, `recovery_attempt_finished`, `recovery_escalated`,
`block_evaluated`, and `run_resolved`. Payloads are controlled enums, booleans,
counts, bounded durations, hashes, and approved relative evidence references.
Analytics deduplicate by run ID and use explicit numerator/denominator/no-sample
results for capability failure, automatic recovery, fresh-worker rescue, and
premature blocks. A private sink failure is `awaiting_sync`, never a reason to
alter implementation evidence or lifecycle resolution.

## Fleet evidence snapshot (SPEC-156-001)

On demand only, `fleet_metrics.py` reads an explicit local registry of managed
project paths and writes the single replaceable, gitignored
`reports/_wip/fleet-metrics-snapshot.json`. It uses bounded concurrency (at
most four projects) and emits only allowlisted categorical outcomes/failures,
counts, durations, timestamps, source hashes, registered project identity,
portable path, kit/schema version, and release fingerprint. Raw metric YAML,
URLs, branches, commits, prose, logs, environment/configuration values and
application/user data never enter the snapshot.

The snapshot records registered/reachable/missing project and eligible-run
denominators, zero-sample windows, source metric hashes, and observations
classified as `single_observation`, `repeated_single_project`, or
`cross_project`. These fields are evidence rather than collection gates:
`/evolve` retains its existing sufficiency and approval decisions. No release
invokes collection, no scheduler is installed, and no fleet ledger/database or
canonical mutation path exists.

## Lifecycle classification events (SPEC-162-001)

`lifecycle_metrics.emit_lifecycle_event()` writes
`event: lifecycle_classification`, `schema_version: 1` through the same durable
`RunEventLog.emit()` path as loop events. Required fields are `spec_id`,
`from_status`, `to_status`, readiness (`PASS`, `REVIEW`, or `FAIL`),
derived `run_state`, and boolean `classified`. Optional evidence fields record
corrections, ambiguity/discussion resolution, blocker validation/reason/dwell,
transition durations, scope revision, partial-value preservation, and gap-spec
outcomes. Scope events may additionally record `scope_split`, moved
requirement/AC mappings, outcome (`done` or `partial`), and
completed-evidence preservation.

An intrinsic readiness review may add a prose-free `contract_review` payload:

```yaml
contract_review:
  requirements_reviewed: 2
  acceptance_criteria_reviewed: 3
  items:
    - kind: requirement
      id: R2
      reasons: [ambiguous_or_unbounded, missing_oracle]
    - kind: acceptance_criterion
      id: AC3
      reasons: [stale_or_unverified_baseline]
```

Record every contract review that examines R/ACs, including clean reviews with
`items: []`. The counts are item-observation denominators, so a later review of
the same revised item is a new observation. Each flagged item counts once in its
rate and once under every applicable reason. The controlled reasons are
`ambiguous_or_unbounded`, `delegated_material_decision`,
`non_testable_or_tautological`, `stale_or_unverified_baseline`,
`dependency_drift`, `environment_unreproducible`, `scope_overload`, and
`missing_oracle`. The payload permits only counts, canonical R/AC identifiers,
item kinds, and reason codes; never copy requirement or AC prose into it.

`lifecycle_metrics.calibrate_lifecycle_events()` is the executable definition
of every policy metric. Each rate emits `numerator`, `denominator`, `value`, and
`sample_state`. An empty eligible population is `{denominator: 0, value: null,
sample_state: no_samples}`; it is never reported as a zero failure rate.

| Metric | Denominator | Numerator / output |
|---|---|---|
| `false_block_rate` | evaluated blocked classifications | corrected non-blockers |
| `dependency_wait_misclassification_rate` | ordinary dependency waits | waits corrected from blocked |
| `planned_rejection_rate` | proposed `planned` transitions | rejected proposals |
| `draft_escape_rate` | classifications originating in `draft` | premature admissions |
| `ready_to_draft_rate` | classifications originating in `ready` | resolutions to `draft` |
| `classification_correction_rate` | all classified events | corrected classifications |
| `status_ambiguity_rate` | all classified events | `REVIEW`/ambiguous classifications |
| `blocked_validity_rate` | evaluated blocked classifications | evidence-valid blockers |
| `partial_value_preservation_rate` | partial outcomes | preserved completed evidence |
| `classification_discussion_rule_rate` | resolved discussions | discussions producing a reusable rule |
| `requirement_contract_friction_rate` | requirement observations in recorded contract reviews | flagged requirement observations |
| `acceptance_criterion_contract_friction_rate` | AC observations in recorded contract reviews | flagged AC observations |
| `contract_friction_rate` | all R/AC observations in recorded contract reviews | all flagged observations |

The same aggregation emits status-resolution, blocker-reason, scope-revision
and gap-extraction distributions; contract-friction reason and item-kind
distributions; blocker dwell summaries;
`planned_to_ready_time_s`; and `ready_to_runnable_time_s_by_gate`. Historical
calibration is separate from the current deterministic readiness result. Early
contract friction measures revisions caught before implementation; late GAP
requirement patterns remain a separate escape signal and are not reinterpreted.

## `outcome` field (SPEC-067)

An **additive** root field carrying a controlled vocabulary so reports and metrics
are minable: `done | partial | blocked | noop`. It sits alongside `status` (which
keeps its existing enum `completed|failed|blocked|discarded|partial`, so existing
consumers are unaffected). `noop` (with `status: completed`) marks a run that needed
no code change — already satisfied or a duplicate — so no-op runs are countable
instead of masquerading as feature work. The report template's `**Outcome:**` line
must match the `--outcome` passed to `record_metrics.py`.

## Versioned terminal evidence (SPEC-208)

New records emitted by `record_metrics.py` carry `metrics_schema_version: 2`.
Version 2 requires the root `outcome` to use the canonical vocabulary above. A
terminal `blocked` record must also carry `failure.category`, chosen from the
controlled categories accepted by `record_metrics.py` and
`validate_metrics.py`. Free-form descriptions remain private to the original
metric record and are never promoted into a fleet snapshot.

Historical records without `metrics_schema_version` are interpreted as version
1. They remain readable: missing or unfamiliar outcomes become explicit
`unknown` observations at the fleet boundary, and blocked rows without a safe
category remain unclassified. The collector may normalize only these stable
aliases to `done`: `complete`, `completed`, `implemented`, `pass`, `passed`, and
`success`. Compound or caveated values are not guessed.

Each fleet snapshot exposes two evidence-quality rates with an integer
`numerator`, integer `eligible_denominator`, and nullable `value`:

| Metric | Numerator | Eligible denominator |
|---|---|---|
| `fleet_unknown_outcome_rate` | collected rows whose normalized outcome is `unknown` | all collected metric rows |
| `fleet_blocked_classification_rate` | blocked rows with a controlled failure category | all blocked rows |

The first rate is a defect rate, so lower is better; the second is a coverage
rate, so higher is better. When the eligible denominator is zero, `value` is
`null` rather than a misleading zero.

## Purpose

SPEC-045 relaxed the previously-mandatory `failure.root_cause` and
`failure.suggestion` fields to **optional**. This allows raw failure
records produced by handlers that don't yet perform diagnosis (e.g., the
eval harness's `metrics/failure-ledger.json`) to flow through the
knowledge extractor without being silently dropped. When these fields
are absent, the extractor derives fallback text from `error_type`.

## Failure record (minimum viable)

A failure record is any mapping that contains at least:

- `error_type` (string) — a short category key (e.g., `test_failure`,
  `eval_timeout`, `build_broken`).
- `description` (string) — a one-line human summary of what failed.

Either field alone is sufficient for the record to be accepted, but
both are strongly recommended.

### Optional fields

| Field | Type | Semantics |
|-------|------|-----------|
| `phase` | string | Loop phase that produced the failure (e.g., `validation`, `implementation`). Preserved if present; otherwise empty. |
| `root_cause` | string | Explicit root-cause analysis. **Preserved verbatim when non-empty** — no fallback override. |
| `suggestion` | string | Explicit remediation hint. **Preserved verbatim when non-empty**. |
| `details` | mapping | Arbitrary structured context (e.g., `eval_id`, `model`). Used for spec-ID derivation in `failure-ledger.json` entries. |

## Examples

### Explicit-diagnosis form (preferred)

```yaml
failure:
  phase: "validation"
  error_type: "test_failure"
  description: "assert_equal failed in test_parse_commas"
  root_cause: "Mocked dependency returned wrong type"
  suggestion: "Fix the stub to return a DecimalField, not str"
```

Both `root_cause` and `suggestion` are preserved verbatim by
`extract_failure_info()`; fleet feedback never copies this diagnosis prose.

## SPEC-028 synthesis gate note

When a research or analysis spec has direct code dependents, Step 9.7 writes
an optional metrics section:

```yaml
phases:
  synthesis_gate:
    triggered: true
    dependent_specs: [SPEC-YYY, SPEC-ZZZ]
    interface_validation: passed|failed
    handoff_artifact_path: "knowledge/handoffs/SPEC-XXX.json"
    knowledge_pattern_path: "knowledge/patterns/SPEC-XXX-findings.md"
    duration_s: N
```

This block is omitted entirely when the gate is not applicable. Absence means
"not triggered", not "failed to run".

### Minimal form (fallback kicks in)

```json
{
  "error_type": "eval_timeout",
  "description": "Eval EVAL-002 for model google/gemma-4-31b ended with status 'timeout'",
  "spec_file": "eval-specs/EVAL-002-csv-parser.md"
}
```

The extractor derives:

- `root_cause` → `"Eval exceeded configured time budget"`
- `suggestion` → `"Raise time budget, reduce eval scope, or switch to faster model"`

## Fallback derivation table

Source of truth lives in `canonical/knowledge_writer.py`
(`_ROOT_CAUSE_BY_ERROR_TYPE`, `_SUGGESTION_BY_ERROR_TYPE`). Current
covered error types:

- `test_failure`, `test_hang`
- `build_broken`, `build_error`
- `type_error`, `lint_error`
- `eval_timeout`, `eval_run_failed`
- `aider_failure`, `timeout`

Unknown `error_type` values fall back to generic "inspect logs" text.
The table is intentionally small — LLM-based inference and a formal
taxonomy are out of scope for SPEC-045.

## Fleet feedback evidence

`python3 canonical/fleet_feedback.py report [--refresh] [--json]` reports existing
controlled fleet observations, evidence-quality denominators and staged lesson filename
counts. It never publishes per-project failure prose or creates a proposal queue.
`--refresh` invokes the existing collector only when explicitly requested; its own
canonical WIP snapshot is the only output. See `guides/knowledge.md#fleet-feedback-report`.

## Controlled verifier-remediation fields (SPEC-235)

Role-aware attempt and parent-delivery records use controlled fields only:

| Field | Type | Contract |
| --- | --- | --- |
| `role` | enum | `implementer`, `diagnostician`, `repairer`, `verifier`, `remediator`, or `parent` |
| `agent_outcome` | enum | `completed`, `blocked`, `refused`, `failed`, `stalled`, `unavailable`, `passed`, or `cancelled` |
| `reason` | enum | Controlled reducer reason; never prose conclusions |
| `head_digest` | string/null | Exact candidate Git digest |
| `artifact_refs` | list | Project-relative path plus SHA-256 only |
| `idempotency_key` | string | Stable run/spec/head/effect identity |
| `attempt_ordinal` | integer | Remediation and replacement budgets are independently bounded at `1/1` |
| `duration_s` | number | Measured non-negative duration |
| `human_action_required` | boolean | True only for external authority/input, safety/scope refusal, exhausted budgets, or adapter failure |
| `next_action` | enum | Controlled controller/operator action |
| `recovery_source` | enum/null | `verifier_failure`, `implementer_blocked`, or null |
| `diagnosis_class` | enum/null | One of the seven SPEC-235-001 controlled classes |
| `causal_confidence` | enum/null | `demonstrated`, `supported`, `uncertain`, or null |
| `candidate_preserved` | boolean | Whether retained candidate identity/evidence is present |
| `repair_route` | enum/null | `resume_original`, `fresh_specialist`, or null |
| `diagnostician_allowance` | object | Exact `{used, limit}` with limit fixed at one |
| `repair_allowance` | object | Exact `{used, limit}` with limit fixed at one |
| `operator_action` | enum/null | Safe controlled action when human input is required |
| `delivery_phase` | enum | Current parent-owned durable reducer phase |

Actor outcomes never copy directly into spec lifecycle. The parent terminal row
is a separate delivery decision. Packet bodies, verdict prose, logs, prompts,
commands, environment values and private paths are not metrics fields.

## Finding dispositions and recorded human activity (SPEC-NS-KIT-284)

The append-only `metrics/findings-ledger.jsonl` records stable finding IDs across
rounds with source/raiser identity, spec/head, severity, supplied class and
`fixed|wrong|intentional|immaterial|open` disposition. Controllers record the rows;
the recorded raiser cannot disposition its own finding. Provenance is immutable,
rounds cannot regress and an open severity cannot be downgraded out of the gate.
Stable event IDs make retries idempotent; conflicting IDs or corrupt/torn rows
are refused without rewriting history.

The report command derives verifier precision from latest verifier findings:
fixed divided by all non-open dispositions. An empty denominator yields null.
It separately prints open and unclassified counts and verifier/per-persona
rounds-to-pass. Only explicit, contiguous review-round results establish a first
pass; missing data remains null. No finding is silently excluded because its
class is unclassified.

Per-spec YAML adds optional `findings`, `human_touches` and `post_done_reopen`.
`findings.schema_version: 1` and `observation_scope: recorded_events_only` identify
the projection; its counts and nullable rounds are detailed in
`metrics/_SCHEMA.md`. Human touches count explicit owner-signoff and escalation
events with distinct stable IDs. Reopen observations require a retained
`prior_done_ref`; they record a fact and grant no lifecycle authority. Counts do
not infer unrecorded activity. Existing token fields and legacy YAML remain valid.

Actual terminal metrics publication holds the finding lock through the write and
refuses open CRITICAL/WARNING IDs. SUGGESTION may remain open. Read-only report
and dry-run checks create nothing; actual first publication serializes creation
of an empty ledger. This metrics boundary does not substitute for the separate
parent/store lifecycle-acceptance boundary.


### BUG-NS-KIT-311 observational timing

Lane wall fields are optional. Omitted/`unavailable` values use this run's actual
`run.started` checkpoint to worker completion/handoff, and the union of its verifier
dispatch intervals. Worker launch is a separate boundary. Invalid, missing, equal
or reversed endpoints remain `unavailable`; overlapping intervals count once.
Finite caller numbers (including reported zero) retain `reported` provenance.
Derived values have `<field>_measurement_state: derived` and `<field>_sources`;
terminal `lane_timing` retains those labels. Phase fallback fills only unavailable
zero/missing durations, uses `measurement_method: derived|reported`, and preserves
measured values, measured zero and their sources. No terminal completion time is
invented at preparation.

Dispatches bind `run_id`; native samples additionally retain `invocation_identity`,
`arm`, suite/sample ordinal, `started_at`, `ended_at`, `duration_s` and integer
`exit` (or `unavailable`). Run/attempt identities are bounded identifiers. Repeated
imports are idempotent; conflicting native identities refuse overwrite, while
separate attempts and historical runs remain visible. Use `--run-id` with timing
record/trailer CLIs when no active checkpoint/environment supplies it. Both tracked
and shared ignored telemetry roots are read; only the configured root is written.

Accepted parent assembly and actual baseline/fresh-main paths append observations
without rerunning suites. `assemble-verdict --metrics-dir` selects an explicit
authoritative metrics destination; otherwise the installed kit/spec or supplied
main-root resolves it, with private standalone fallback. Adjacent hash-bound native
receipts supply endpoints/exit; legacy raw output alone leaves them unavailable.
Parent-derived `observation_origin: parent_import`, `budget_eligible: false` is
internal observational provenance, never accepted from caller JSON. Such imports
cannot replace ordinary sampler history or inflate verifier budget allowance.
The budget-only projection retains the legacy latest ordinary sample per suite/arm/ordinal, while raw sidecars preserve every invocation. The existing native `wall_s` budget source and budget formulas remain unchanged.
