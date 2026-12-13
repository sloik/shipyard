Load when: `/nightshift run` or `/nightshift kickoff` reaches Covers.
Covers: run part 6 of 8: b; c; First scaffold only (SPEC-392); d; e.
Not here: authoring (`/nightshift spec`), blocked recovery (`unblock.md`); pinned executables: `pinned-briefs.md`, `pinned-checks.md`, `pinned-validator.md`.
Requires: ready installed-project spec; read in order: `run.md`, `run-2.md`, `run-3.md`, `run-4.md`, `run-5.md`, `run-6.md`, `run-7.md`, `run-8.md`.

# Run guide, part 6 of 8

## Rerun preparation and long-wait status (SPEC-NS-KIT-310)

Every fresh or repair worktree repeats the shared kickoff admission, ownership
proof and `kickoff_preflight.py permissions` path before briefing. A failed or
refused permission copy stops; an absent config warns and is recorded in the
seeded heartbeat. Do not reuse an older worktree's copied result as a new proof.
Read back the in_progress board status and keep stale observations in the run log.
On each long worker/verifier/fresh-main wait, post `nightshift.py status --spec
<ID> --alarm-after 20` at the existing monitoring interval. Keep unknown ETA and
its observation gaps; an approval wait outranks stale age. Record actual parent
phase boundaries through the existing RunEventLog, never by file mtimes or commits.


**Reviewed content intake (BUG-NS-KIT-316).** Every generated/manual suite/no-suite
brief uses the parent-assigned plan/hash and the shared ordered-intake block in
[pinned-briefs.md](pinned-briefs.md). Product source supports derivation; optional
conclusions stay withheld; required deliverables need the relevant both-arm
subject derivation before the read-only intake check and actual content review.
A phase label cannot prove thought or clear exposure. Preserve original rejected
verdicts, genuine failure reproduction and existing bounded replacement rules.

**b. Dispatch, hash-asserting read-only footprints over both assigned arms
(R4/R6/AC1/AC2).** Capture each arm's before/after tree hash *and* working-tree
entries; assert equal hashes and entry sets. Pre-existing dirt is not the
verifier's footprint; only added/removed entries are. Mutation or entries gained/
lost in *either* arm void the verdict; neither clean arm masks a dirty other:

```bash
# NIGHTSHIFT-FOOTPRINT-BEGIN
# usage: FOOTPRINT_BASELINE_BEFORE=$(footprint_before <baseline-worktree>)
#        FOOTPRINT_HEAD_BEFORE=$(footprint_before <head-worktree>)   # export/keep both in scope
#        ... dispatch the verifier ...
#        footprint_after <baseline-worktree> "$FOOTPRINT_BASELINE_BEFORE" baseline
#        footprint_after <head-worktree> "$FOOTPRINT_HEAD_BEFORE" head
# The captured value is the arm's tree hash on line 1 and its working-tree
# entries below it, so `footprint_after` set-compares what the verifier returned
# against what it was handed (SPEC-284). It is never a test of whether the
# worktree happened to be clean at dispatch: an entry in both snapshots was
# already there and is nobody's write, while an entry only after (added) or only
# before (removed) is the verifier's, whatever the path is called.
footprint_before() {
  git -C "$1" rev-parse 'HEAD^{tree}'
  git -C "$1" status --porcelain=v1 --untracked-files=all | LC_ALL=C sort
}
footprint_after() {
  local worktree="$1" before="$2" label="$3"
  local before_tree after_tree before_dirt after_dirt added removed
  before_tree=$(printf '%s\n' "$before" | head -n 1)
  before_dirt=$(printf '%s\n' "$before" | tail -n +2 | grep -v '^[[:space:]]*$' | LC_ALL=C sort)
  after_tree=$(git -C "$worktree" rev-parse 'HEAD^{tree}')
  after_dirt=$(git -C "$worktree" status --porcelain=v1 --untracked-files=all | grep -v '^[[:space:]]*$' | LC_ALL=C sort)
  if [ "$after_tree" != "$before_tree" ]; then echo "FOOTPRINT[$label]: violated (tree $before_tree -> $after_tree)"; return 1; fi
  added=$(comm -13 <(printf '%s\n' "$before_dirt") <(printf '%s\n' "$after_dirt") | grep -v '^[[:space:]]*$')
  removed=$(comm -23 <(printf '%s\n' "$before_dirt") <(printf '%s\n' "$after_dirt") | grep -v '^[[:space:]]*$')
  if [ -n "$added" ]; then echo "FOOTPRINT[$label]: violated (verifier added: $(echo $added))"; return 1; fi
  if [ -n "$removed" ]; then echo "FOOTPRINT[$label]: violated (verifier removed: $(echo $removed))"; return 1; fi
  echo "FOOTPRINT[$label]: clean ($after_tree)"; return 0
}
# NIGHTSHIFT-FOOTPRINT-END
```

```
Agent({
  description: "nightshift verify {spec-id}",
  subagent_type: "nightshift-verifier",
  prompt: <composed verifier brief, naming DISPATCH_PLAN.arm_working_directories.baseline and .head as the two mandatory workdirs, one per arm, for every command>,
  mode: "bypassPermissions",
})
```

Use only `DISPATCH_PLAN` standalone repository, never run worktree. Both
`DISPATCH_PLAN.arm_working_directories.baseline`/`.head` are checked out/runnable/
read-only. Explicitly target each command's correct arm (`workdir` or `git -C`);
verifier never checks out refs, creates worktrees or materializes files.
Unsupported harness assignment forbids launch: controlled evidence gap. Parent
retains run worktree/both arms until validated verdict, then owns cleanup.

**c. Verdict schema.** Default verifier input: `{acs, arm_isolation:
{baseline|head: {runtime, device?}}, suites: [{name, samples: {baseline|head: [{"path": <raw
pytest -q or junit output>}]}}], premise_dispute, contamination}`. Parent runs
`verification_report.py assemble-verdict --plan <plan.json> --input <file> --spec-path <spec>
--main-root <root> --out <verdict>` to derive identity/scope/five lists/footprint,
validate and refuse exact defects. Full hand-written JSON remains valid. No-suite
`suites: []` is legitimate; `acs` must be nonempty, each with nonempty JSON-string
evidence, never structured values. Both required footprint arms remain; extra
top-level footprint keys allowed. Empty suites need no schema workaround:

[Pinned in `.nightshift/guides/pinned-briefs.md`: the verdict-JSON template block and its sentence - byte-exact, not repeated here.]

`assemble-verdict` accepts `pytest -q`, junit XML, `python -m unittest` and `xcodebuild test` output; other/ambiguous two-form output is refused. Other runners need a structured sample `{"executed": true, "failing": [names], "failed": n, "passed": n, "skipped": n}`, where `failed` equals `len(failing)`. Arm window null/empty/`"None"`/`"null"` is absent: both `started_at` and `ended_at` or neither.

Samples represent actual runs (R3, SPEC-282). `"executed": false`, missing arm
samples and zero passed/failed/failing-name placeholders each produce controlled
evidence gaps, never empty passes. Never invent counts; genuinely unrun arms
remain evidence gaps.

**First scaffold only (SPEC-392).** A genuinely unavailable baseline is represented
separately with optional `suites[].baseline_unavailable`; it is never a passing
sample or a regression comparison. The exact shape is:

```json
{"schema_version":"1.0.0","reason":"first_scaffold_absent","baseline_commit":"<assigned synthetic baseline SHA>","head_commit":"<assigned synthetic head SHA>","scaffold_paths":["app/Example.xcodeproj/project.pbxproj"],"guard":{"path":"scripts/quality.sh","sha256":"<tracked baseline file SHA-256>"},"config_path":".nightshift/config.yaml","command":"bash scripts/quality.sh test"}
```

Independently run each assigned arm’s configured command three times. Baseline
samples: `executed: true`, `exit_code: 78`, `discovered: 0`, `passed: 0`,
`failed: 0`, `skipped: 0`, `failing: []`, `output_sha256` of stdout+stderr bytes.
Head: explicit execution, exit0, equal nonzero discovered/passed, zero failed/
skipped, no failing names. All five lists stay empty: no executable baseline
means no fix/regression comparison; head failures still cannot pass.

Validation binds standalone surface/exact refs/arm heads, safe scaffold paths
absent at baseline/present at head, baseline tracked guard bytes/hash and plain
launcher/guard argv to both arms’ tracked command. Reproduce each baseline attempt
with `shell=False`, 30-second timeout, unchanged footprint, matching exit78/output
digest. Only `bash`, `sh`, `python3`; no shell expressions/launcher flags replacing
tracked guard. Establish missing first scaffold, never infer from failing tests/
missing tools. Ordinary executable baselines keep existing sample/regression rules.
Say comparison unavailable, never baseline passed. Identity/scope/containment/
contamination/both-arm read-only duties remain.

`disputes_premise` requires `premise_dispute.claim`, `.evidence` (R5) and Boolean
`.spec_defect` (R2, SPEC-ARGO-049): verifier states whether this spec’s requirement/AC
is wrong/unmeetable. Step5c(e) routes on that field, never parent text inference;
missing field is rejected.

Classification is defined over sample sets, not totals — `any` is the union across
an arm's samples, `all` the intersection:

| Bucket | Definition | Meaning |
|---|---|---|
| `regressed` | `head_all − baseline_any` | fails in **every** head sample, in **no** baseline sample |
| `newly_flaky` | `(head_any − head_all) − baseline_any` | new intermittent failure — not a pass, not a deterministic regression |
| `flaky_observed` | `(head_any − head_all) ∪ ((baseline_any − baseline_all) ∩ head_any)` | pre-existing flake, still reproducing in some head sample; never a regression |
| `fixed` | `baseline_all − head_any` | fails in **every** baseline sample, in **no** head sample — a deterministic failure that is now deterministically gone |
| `flake_resolved` | `(baseline_any − baseline_all) − head_any` | an **intermittent** (not all-fail) baseline failure that reproduces in **zero** head samples — a flake that stopped reproducing, distinct from `fixed`'s all-fail precondition (BUG-024) |

`newly_flaky` reports introduced intermittent failures, including races that
escape an all-head-fail rule. Report them; merging requires a decision.

`fixed`/`flake_resolved` partition `baseline_any − head_any` into total/partial
baseline failures and are disjoint (BUG-024). Intermittent baseline failures
remain `flaky_observed` only while reproducing in head:
`(baseline_any − baseline_all) ∩ head_any`; with zero head failures they move to
`flake_resolved`. This only removes failures, never adds them, and weakens neither
`regressed` nor the standard per-arm/3x-minimum `need` sampling rule (Gap Protocol
stop-immediately clause).

**d. Validate the verdict — this is the audit (R3/R4/R5).** One command; it recomputes
every classification from the submitted names and never trusts the verifier's arithmetic:

[Pinned in `.nightshift/guides/pinned-validator.md`: NIGHTSHIFT-VERDICT-VALIDATOR - byte-exact, not repeated here.]

[Pinned in `.nightshift/guides/pinned-validator.md`: the `GATE: reject` rule that follows the validator - byte-exact, not repeated here.]

**e. Route on the validated verdict.**

Before routing a validated `fail` to terminal blocking, use the managed
`verifier_feedback.py` boundary. Only a current, independently
produced failure (no `contamination`, or its R3 exposure rule met) with complete AC evidence and a clean footprint can create the
parent-signed packet. The parent selects exactly one remediation mode per round
(`resume_original` or `fresh_worker`), preserves the original authority, and
requires a newly independent verifier on the changed head before integration.
The bound is two rounds (`remediation_limit`, SPEC-266 resilience ladder): the
second runs only when the fresh valid failure's failed ACs are a strict subset of
the packet's, with a new packet and a new fresh verifier; a failure that is not a
strict subset, or any failure after the second round, exhausts the bounded path
(SPEC-411).
The verifier and remediation actor never communicate directly, mutate lifecycle,
merge, or self-accept.

Packet admission recomputes the containment binding from the parent-private exact
candidate revision, then requires the verdict's synthetic `head_commit` and opaque
`implementation_head_digest` to equal the dispatch plan and evidence. A legacy
failure verdict without the digest is rejected as `legacy_verdict_identity`.
After remediation, compare exact private Git revisions first, prepare a new
contained surface, validate its new identity pair, persist it, and only then
request the fresh verifier. Reducer events and replay keys use the digest, not the
Git object ID.

Invalid/contaminated verdicts create no packet and permit only one replacement
verifier on the unchanged head. Remediation or dispatch failure, unchanged head,
a second invalid verdict, or a fresh valid failure that earns no second round
(not a strict failed-AC subset, or the second round already spent) exhausts the
bounded path and resolves through controlled blocked policy. A valid
`disputes_premise` verdict is neither: it spends no replacement verifier or
remediation and the reducer hands it to the parent decision path below with the
verdict's `spec_defect` (terminal reason `premise_dispute`, next action
`parent_decision`); an incomplete dispute (no claim, evidence or boolean
`spec_defect`) is an invalid verdict. Record each actor attempt separately
from the parent delivery result via the configured SPEC-224 adapter. The typed
admission seam handles both sources without adding another lifecycle owner
(SPEC-235-001).
`implementer_blocked` is an attempt fact that opens a parent-owned assessment:
retain and hash-inventory the candidate, validate the closed diagnosis envelope,
classify mechanical evidence, use at most one read-only diagnostician for safe
uncertainty, and dispatch at most one bounded `resume_original` or
`fresh_specialist` repair. Reuse keyed effects after callback loss, polling, or
restart; never renew allowances on reconnect. A changed repair must pass a newly
independent verifier and the coordinator's serialized fresh-main integration
before delivery may close.

After the verdict validator has produced the auditable verdict, publish the
actual verification outcome exactly once. Map `pass` to `passed`, `fail` to
`failed`, and an unresolved or unauditable result to `unknown`; this optional
publication does not change the routing table below.

```bash
PROJECT_ROOT=$(git rev-parse --show-toplevel) &&
"$PROJECT_ROOT/.nightshift/extension_checkpoint.sh" \
  --project-root "$PROJECT_ROOT" --run-id "{RUN_ID}" \
  --spec-id "{SPEC_ID}" --run-kind "{RUN_KIND}" \
  --event verification.completed --outcome "{VERIFICATION_OUTCOME}"
```

| `VERDICT` | Parent action |
|---|---|
| `pass` | continue to Step 6; check 5 of the evidence gate is satisfied |
| `fail` | do not merge; Step 6's controller-backed unblock path |
| `disputes_premise` with `premise_dispute.spec_defect: true` | **not a failure**, and never a merge on the verifier's authority. The verifier's own R2 field says a requirement or AC of *this spec* is wrong or unmeetable. Record the dispute verbatim in the run report and parent progress artifact, then submit any loosened AC to the independent `nightshift-ac-reviewer`, retain its valid `reports/<SPEC>/ac-review.json`, and add the approved old → new row to `## AC Amendments`; re-run the gate and continue to `done`. A veto leaves the expectation intact and routes to blocked/user authorization. The dispute is evidence for a parent decision, never the decision itself. |
| `disputes_premise` with `premise_dispute.spec_defect: false` | **not a failure, and not an unresolved spec expectation** (SPEC-ARGO-049 R1/R3). The verifier's own R2 field says no requirement or AC of this spec is in question — the dispute is against something else (an enforcement gate, a tool, a parent-level claim outside the spec). There is no spec expectation to amend, and `blocked`/`evidence_gap` stays reserved for a genuinely unresolved **spec** expectation (R3), so it does not apply here either. Record the dispute verbatim in the run report and the parent progress artifact, file it as follow-up work (a new spec or TODO item — cite the ID once created), and continue to the ordinary evidence gate: once the follow-up is filed, this verdict satisfies check 5 (Step 6). |
| missing / `GATE: reject` | treat as `evidence_gap`; do not merge |

Record the outcome in both the report and the lifecycle commit trailer
`Nightshift-Evidence-Verifier:` (Step 6). Canonical `record_metrics.py` reads a
fixed set of trailer keys and ignores unknown ones, so this trailer is durable and
greppable in git today but is **not** yet consumed into metrics.


**Runs predating this instruction have unavailable counts.** Future readers
(including `SPEC-ARGO-038-001`) must never estimate/reconstruct/backfill them.
SPEC-ARGO-061 forbids retroactive relabeling of pre-convention `self-verified`
commits as `self-verified-experimental`.

### Structured native failures and setup recovery (SPEC-NS-KIT-160)

`suite-sample --output-dir <private>` persists full output and `.process.json`: arm, invocation identity, raw SHA-256, native exit, completed/unavailable state and independent count evidence.
Pytest names come from the final outer summary; nested failures remain diagnostics. Unittest subtest and Xcode assertion-event counts remain distinct from named failed cases; ambiguous membership or mixed formats remain gaps.
JUnit uses suite testcase members, never diagnostic elements. Missing/conflicting summaries, denied collection and native timeouts are unavailable, never completed samples or passes.
Raw entries may bind `native: {exit_code, timed_out, denied}`, `arm` and `invocation_identity`; legacy raw-only intake retains its existing contract.
Implementation/fixture/environment hypotheses require nonempty relative, hash-verified evidence under the evidence root; otherwise use inconclusive. Labels never establish causal controls or acceptance.
Persist `persist_setup_recovery(directory, identity=..., prerequisite=..., next_action=..., responsible_actor=...)`; name `setup-recovery.json` as existing `blocker_evidence` and keep timestamped invocation logs separate.
The first action/actor stays fixed for unchanged identity/prerequisite. Invalid prior evidence requires repair before retry; wording/log churn cannot reopen the fingerprint.
Only changed recorded identity/prerequisite enters `unblock_spec.prepare` and its existing bounded attempt ledger. This helper schedules no launch, adds no budget and grants no override.
Sampling is unchanged: normally one per arm; three for unexcused head failure, arm/sample disagreement, supported flakiness or unsupported launch failure. Diagnostic probes cannot replace samples, exits, controls or the independent verdict.

### Predeclared baseline corrections (BUG-NS-KIT-170)

Before execution use `prepare_verifier_dispatch(..., expected_baseline_fix=...)` for the exact `pinned-briefs.md` declaration, public plan `sampling.expected_baseline_fix`. No added waiver, writer, lifecycle, integration or release authority.
Use `suite_required_samples(suite, plan=original_plan, footprint=both_arm_footprints)` after the actual configured pair; operational tuples additionally require every ordered `suites` member and separate `sampling_anchor`. Assembly and embedded/public validation receive that same trusted context and independently recheck tuple-wide eligibility; missing/altered approval, clean-member failures or collection gaps preserve escalation.
Eligibility requires complete collection/outcome proof and unchanged target Python test-file bytes with assertions. Trusted pytest observations support unchanged quiet/xdist commands; complete verbose native rows remain supported. Other runners or unverifiable edits retain the strict count; no silent suite narrowing is allowed.
The earlier SPEC-NS-KIT-160 sampling paragraph describes legacy plans; this opt-in is its sole narrowly proved baseline-only exception. One pair observes a correction and establishes no statistical determinism, future reliability or measured savings. AC derivation, containment, original receipts, remediation, serial exact-head integration, fresh-main and whole-kit release gates stay in force.

### Required authored deliverables: ordered intake (BUG-NS-KIT-166)

Generated/manual suite/no-suite briefs preserve the same
`NIGHTSHIFT-ORDERED-DELIVERABLE-INTAKE` block in `pinned-briefs.md` verbatim.
Before substantive required conclusions, derive relevant source behavior/test
assertions/actual results in exact assigned arms; retain observations outside.
Metadata/path existence/unrelated ACs do not establish derivation. Target reads,
not outcome-document searches. Then inspect real deliverable/committed digest.
Ordering creates neither staged access nor content-free substitution.

Report actual exposure: unavoidable/accidental early reads stay
`before_derivation` with capability/evidence gaps, never relabeled PASS. Supported
late reads are `required_deliverable / after_derivation`. Preserve rejected
evidence, exact identity/both footprints, exposed-failure native reproduction
and lead-only remediation; assembly/strict final admission remain unchanged.

### Canonical hand-back packaging identity (SPEC-NS-KIT-162)

Before an expensive configured canonical suite, retain the supported
`release.py check-final-manifest` result for the final managed candidate. Treat
its manifest, payload and handoff digests as one binding, never as permission to
reuse a green result after edits. A mismatch stops launch until final edits and
explicit regeneration are complete. The helper is a packaging check; existing
whole-kit release validation and the sole serial integration owner remain in force.

Before recovery, follow the mandatory
[verification/recovery accounting](pinned-baselines.md#verification-economics-summary-at-verificationrecovery-spec-ns-kit-183).

Blocks/setup: ORCHESTRATOR.md.


Before preparation or any sample, follow the mandatory
[launch reconciliation](kickoff.md#current-launch-reconciliation-spec-ns-kit-298).

### Parent validation of attested clauses (SPEC-NS-KIT-281)

For attested plans, parent supplies private preparation
`--evidence <parent-dispatch-evidence.json>` to trusted `assemble-verdict`/
`validate-verdict` with normal plan/input-or-verdict/spec arguments. Never use
verifier-written evidence/public plan as substitute or send private evidence to
verifier. Missing evidence refuses. Before PASS revalidate frozen dispatch
identity, declaration, captures, source probes and exact owner approval.

Each AC row includes `attested_clauses`, exactly the approved clause set for that
AC, or `[]`. The ordinary evidence/status describe only the independently judged
remainder; every AC must retain substantive independently verified content.
A checks-only capture receipt records integrity and drift observations, never an
overall acceptance decision. Suite samples stay independently verifier-sourced.

The same private `--evidence` is required when the public plan sets
`parent_capture_history_required: true` after a declaration is removed or emptied.
This flag binds retained-history containment and grants no attested exclusions.
Inventory and dispatch derive capture exclusions from registered main; inventory
accepts the same optional `--main-branch` name. Keep original changed-path scope
checks even when only capture bodies are withheld and the document list is empty.

SPEC-NS-KIT-319: before native execution, independently inspect current contained
product source against every R/AC; conclusions/maps are not derivation. Use
`verification_report.py record-source-review` for completed candidate-bound findings,
separating execution requirements/uncertainty. Mismatches hold automatic suites
and use independent failed-AC/remediation; anchors alone cannot authorize FAIL,
and exposed failures need own native reproduction. Clearance grants no PASS or
command/sample reduction. Every `suite-sample` gets assigned neutral plan/hash
and completed source-review file/hash; restart rechecks clean arms/exact contract.
Keep records outside arms and native process receipts. No-suite ACs need substantive
source support; uncertainty is neither failure nor PASS.

### Trusted known-flaky qualification (SPEC-NS-KIT-300)

Parent-supplied IDs from trusted Git ref: follow `guides/known-flaky.md`.
Registration alone is no waiver: require normal execution, matching observed
messages and untouched registered paths. Only parent-qualified failures: no
investigation/rerun/re-baseline/fix of the test; never edit project register.
Unregistered failure/refused guard remains real. Preserve native exits/counts,
separate qualified decision/exact report block. No register: existing strict flow.
