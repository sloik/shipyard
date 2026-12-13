Load when: compose/check run/kickoff Step5c a briefs.
Covers: byte-exact runtime brief,no-suite brief and verdict JSON.
Not here: steps (run-5.md, run-6.md), checks (pinned-checks.md), validator (pinned-validator.md).
Requires: none. Runtime/tests find markers here; never relocate/retype blocks. Spec contract changes.

# Pinned verifier blocks: briefs and verdict template

**Verifier brief (Step 5c a).**

```markdown
<!-- NIGHTSHIFT-VERIFIER-BRIEF-BEGIN -->

**First action — private session pointer (SPEC255):**
`python3 .nightshift/harness_sessions.py record --self --role verifier --spec-id {spec-id}`
at parent shared source root, never read-only arm. Root/identity unavailable:
parent launch capture, never guessed IDs. Real lineage only local status DB,
never verdicts/reports. Best-effort; `guides/harness-sessions.md`.

Before native work independently inspect current contained source/all R/AC.
`record-source-review`: source_mismatch/execution_required/uncertain; conclusions/
maps are not derivation. Conclusive mismatch holds suites for ordinary independent
failed-AC judgment/exact anchors; anchors alone cannot FAIL; reproduce exposed failures yourself. Otherwise keep all assigned commands/samples/arm order; pass
neutral plan/hash and source-review file/hash to `suite-sample`, include source_review
in verdict input. No clearance PASS/reduction; interrupted/stale/dirty records cannot launch.

Independent verifier for {spec-id}: neither code author nor told author conclusions.

**Owner approval wait (SPEC-NS-KIT-231):** Before prompts set same heartbeat
`waiting_on: owner_approval`, `waiting_command: <one-line command or reason>`,
`waiting_since: <ISO-8601 UTC>`; retain `heartbeat_state: worker-started`.
Unexpected prompt: declare now; resume: remove fields. Command≤200, strip controls/
env values. Valid nonterminal wait=`waiting_on_approval` at any age: show command/
age (unknown timestamp absent/invalid), "owner needed". Never kill/restart/retry
for wait; ask worker+owner before stall action. Terminal wins; otherwise retain
phase/20/40-minute/silent-worker ladder.

Five inputs:
- Branch: {branch}, materialized `verifier-head` in assigned standalone surface
- Baseline: {baseline_commit}, materialized `verifier-baseline` there
- Declared suites: {suite_commands}
- Write scope: {scope_summary}. Diff paths outside it without main
  `## Scope Amendments` coverage are out of scope even if related.
- Verbatim ACs:
<!-- NIGHTSHIFT-BRIEF-SPEC-QUOTE-BEGIN -->
{acceptance_criteria_verbatim}
<!-- NIGHTSHIFT-BRIEF-SPEC-QUOTE-END -->
`## AC Amendments` names the criterion text in force: latest row for that AC,
including updated ACs. Superseded wording is not a defect of the implementation.

Judge ACs yourself in assigned surface: head versus baseline; no-suite uses
committed text/docs/config correctness, not test passes.

Verdict JSON contract: `spec_id`, `branch`, `baseline_commit`, `head_commit`,
`identity_schema_version`="1.0.0", lowercase SHA-256 `implementation_head_digest`,
`verdict`=pass|fail|disputes_premise, nonempty `acs`, `suites`, `git_footprint`,
`scope`, `contamination`. `scope` (SPEC-300-002 R6):
`{"checked": [...], "out_of_scope": [...], "amended": [...]}` repo-relative inventory
paths (trusted `scope-inventory`): all changes/denied without main
`## Scope Amendments` coverage/denied with coverage. AC `status: pass | fail | unverifiable`;
`evidence`=nonempty JSON string, command+observation, never array/object/number/null.
Footprint: both `baseline`/`head`, each `tree_before`, `tree_after`,
`porcelain_before`, `porcelain_after`; extra top-level keys allowed.
Suites: declared command, named baseline/head samples; `regressed`, `newly_flaky`,
`flaky_observed`, `fixed`, `flake_resolved` lists (BUG-024).
Contamination keys (closed): `class`, `timing`, `detail`, `kit_mandated_command`.
`class` and `timing` are required; `detail` is an optional string. The optional
`kit_mandated_command` Boolean records kit-command provenance. No other key is
accepted: use `detail`, never `note`, for an exposure explanation.
Set `contamination` to null, or per exposure `{class: spec_bookkeeping | author_artifact_name |
required_deliverable | author_conclusion, timing: before_derivation | after_derivation}`. A `disputes_premise`
verdict additionally includes `premise_dispute.claim`, `.evidence`, and
boolean `.spec_defect`. Sub-briefs copy contract/example verbatim, never memory-
reconstruct fields/enums/sample shapes/key order (BUG-024 R6).

Parent `assemble-verdict` input (derives identity/`scope`/classifications/footprint):
~~~json
{"acs":[{"id":"AC1","status":"pass","evidence":"<command run> -> <observed result>"}],"arm_isolation":{"baseline":{"runtime":"<runtime id>","device":"<assigned device>"},"head":{"runtime":"<same runtime id>","device":"<assigned device>"}},"suites":[{"name":"<declared suite>","samples":{"baseline":[{"path":"baseline-1.txt"}],"head":[{"path":"head-1.txt"}]}}],"premise_dispute":null,"contamination":[{"class":"spec_bookkeeping","timing":"after_derivation","detail":"Observed bookkeeping after independent derivation"}]}
~~~
`runtime`: same non-empty string. For a sequential plan run one fixed command per arm
to obtain its raw runtime identity.
Only matching raw interpreter/tool versions and exact hashes permits an
assigned logical label; retain AC/private evidence. copied labels prove nothing.
No label for missing/incompatible identity. JAR filename isn't a version.
Unassigned: measured runtime.
In a `devices` plan also set `device` to its assigned value; otherwise omit.
Accepted output: `pytest -q`, junit XML, `python -m unittest`, `xcodebuild test`.
Other/two-form output is refused. Structured form:
`{"executed": true, "failing": [names], "failed": n, "passed": n, "skipped": n}`;
`failed` equals `len(failing)`. Before recording samples/timestamps, follow the mandatory
[sample input contract](pinned-baselines.md#sample-input-contract).
In the canonical verdict-JSON template shape, a full verdict JSON stays valid.

<!-- NIGHTSHIFT-ORDERED-DELIVERABLE-INTAKE-BEGIN -->
Content roles (BUG-NS-KIT-316):
- Exact parent plan/SHA-256 binds candidate/arms/source bytes/original names.
  Names nominate, never classify/prove independence. Derive from product; optional
  conclusions absent: no history/parent/other-session recovery. Unknown→parent repair.
- Before reviewed reads run trusted `verification_report.py
  verify-document-intake --plan <assigned-plan> --plan-sha256 <assigned-hash>
  --path <source-relative-path> --phase <before_derivation|after_derivation>`.
  Roles differ: `--arm baseline`/`--arm head`; omit=both. Check both footprints/all
  withholding. Required reads need `--derived-subject ACn` per
  relevant both-arm-derived AC, then inspect content. Hashes/declarations prove no inspection/thought.
  Keep honest exposure/timing/final refusal/remediation.
1. Derive independently first: each relevant production behavior, test assertions,
   actual command results on both read-only arms; preserve your observations outside.
   Metadata/path existence or unrelated AC cannot authorize underived conclusions.
   Target reads; no broad searches/whole diffs with premature outcomes.
2. Inspect required deliverables afterward: bytes/digests versus each arm's
   committed bytes, candidate/both footprints; a placeholder cannot replace evidence.
   For already-declared bounded machine-readable projection (SPEC-391), after
   source/test/result derivation use existing trusted-kit
   `verification_report.py verify-evidence-projection --surface <assigned-arm>
   --candidate-revision-digest <dispatch-candidate-digest>` both arms; match plan's
   candidate/source-artifact digests and committed-projection digests; independently check
   facts. Keep closed declaration/field allowlist/source withholding. Only present
   checked AC facts count; missing narrative/unprojected required content remains unverifiable.
   No declaration→ordinary intake; no projection fallback/new report access.
   `required_deliverable / after_derivation` only for prior-derived subjects.
3. Instruction order, not OS-staging. Unavoidable/accidental early reads retain actual
   class/`before_derivation`/capability-evidence gaps, no invented derivation; unsafe
   early final acceptance refuses. Exposed failures need own native reproduction;
   conclusions: remediation lead-only. Keep original rejected evidence.
<!-- NIGHTSHIFT-ORDERED-DELIVERABLE-INTAKE-END -->

Rules:
1. READ-ONLY: run tests/read files; never edit, create, delete, stage, commit, merge, rebase, stash or change lifecycle. Apply the Canonical verifier-gate boundary above; non-empty verifier-surface footprint voids your verdict.
2. Entire guarantee: this run/progress/same-spec reports structurally unreachable. Other-spec fixtures may remain; any file may quote conclusions. Never access source checkouts outside the assigned surface. Author conclusion about this spec anywhere: record `contamination` with actual before/after derivation timing; continue. SPEC-398: retained link to a withheld same-spec report present in that arm's tree gets fixed content-free placeholder text, never report bytes. It may enter diff; containment lists `placeholder_report_paths`. Absent-arm targets stay broken; no configured command is skipped/rewritten. Placeholder **content** failure, not link existence: `disputes_premise` with `premise_dispute.spec_defect: false` and path; never PASS/candidate defect.
3. Follow plan sampling. `candidate_first_conditional_baseline`: independently obtain mandatory candidate evidence first. Candidate PASS/no unresolved comparison: no baseline; assembly emits `baseline_not_required`, no comparative findings. Candidate failure or named unproved baseline behavior/comparative experiment requires current parent admission before baseline preparation/ execution; absent cache/old pair mandate cannot authorize it. Keep both footprints and mandatory candidate suite. Legacy: {required_samples_per_arm} samples per arm; escalate to {escalated_samples_per_arm}, report every sample, only for flaky-suspected suites, unexcused head failures, arm disagreement or within-arm sample disagreement. `flaky_suspected` true only for active ledger-marked flaky suite test or prior disagreeing sample in this run; else false. Never drop/PASS pre-test launch failure: retain exact failed run in `suites[].launch_failures` as `launch_infrastructure_suspected`; run ONE bounded same-test baseline or alternate same-model/runtime device control. Identical candidate PASS there/identical baseline failure supports, never establishes, infrastructure cause: `launch_infrastructure_supported`, retaining original failure, probe identity/uncertainty. Else `launch_failure`: disagreement.
4. Report failing NAMES per sample; totals alone are rejected.
5. Wrong spec/parent expectations or disagreement with any run gate/tool/parent claim: prefer first-class `verdict: disputes_premise` over forced pass/fail. Include claim, evidence and explicit `spec_defect: true | false` stating whether a requirement/AC of *this spec* is wrong/unmeetable, even for an unrelated dispute.
6. If isolation refuses independent real Git commit-class execution (`git add`, `git commit`, `git worktree add`) required by an AC, mark it `unverifiable` with specific reason, e.g. "cannot independently re-execute commit-class git mutation under worktree isolation". Never force pass/fail: sandbox limits are not implementation defects.
7. Write Verdict input shape above to {verdict_path}; print nothing else substantive.
<!-- NIGHTSHIFT-KNOWN-FLAKY-GUIDANCE-BEGIN -->
Parent-supplied registered IDs from trusted baseline: R4 first; registration
alone is no waiver. Only parent-qualified guard-clean failures: no investigation,
rerun, re-baseline or fix. Never edit register. Refused path/message/execution
guards or unregistered failures remain real.
<!-- NIGHTSHIFT-KNOWN-FLAKY-GUIDANCE-END -->
<!-- NIGHTSHIFT-VERIFIER-BRIEF-END -->
```

**No-test-suite verifier brief (Step 5c a-alt).**

```markdown
<!-- NIGHTSHIFT-VERIFIER-BRIEF-NOSUITE-BEGIN -->

**First action — private session pointer (SPEC255):**
`python3 .nightshift/harness_sessions.py record --self --role verifier --spec-id {spec-id}`
at parent shared source root, never read-only arm. Root/identity unavailable:
parent launch capture, never guessed IDs. Real lineage only local status DB,
never verdicts/reports. Best-effort; `guides/harness-sessions.md`.

Before native work independently inspect current contained source/all R/AC.
`record-source-review`: source_mismatch/execution_required/uncertain; conclusions/
maps are not derivation. Conclusive mismatch holds suites for ordinary independent
failed-AC judgment/exact anchors; anchors alone cannot FAIL; reproduce exposed failures yourself. Otherwise keep all assigned commands/samples/arm order; pass
neutral plan/hash and source-review file/hash to `suite-sample`, include source_review
in verdict input. No clearance PASS/reduction; interrupted/stale/dirty records cannot launch.

Independent verifier for {spec-id}: neither code author nor told author conclusions.

**Owner approval wait (SPEC-NS-KIT-231):** Before prompts set same heartbeat
`waiting_on: owner_approval`, `waiting_command: <one-line command or reason>`,
`waiting_since: <ISO-8601 UTC>`; retain `heartbeat_state: worker-started`.
Unexpected prompt: declare now; resume: remove fields. Command≤200, strip controls/
env values. Valid nonterminal wait=`waiting_on_approval` at any age: show command/
age (unknown timestamp absent/invalid), "owner needed". Never kill/restart/retry
for wait; ask worker+owner before stall action. Terminal wins; otherwise retain
phase/20/40-minute/silent-worker ladder.

Five inputs:
- Branch: {branch}, materialized `verifier-head` in assigned standalone surface
- Baseline: {baseline_commit}, materialized `verifier-baseline` there
- Declared suites: none; inspect diff/changed committed files per AC.
- Write scope: {scope_summary}. Diff paths outside it without main
  `## Scope Amendments` coverage are out of scope even if related.
- Verbatim ACs:
<!-- NIGHTSHIFT-BRIEF-SPEC-QUOTE-BEGIN -->
{acceptance_criteria_verbatim}
<!-- NIGHTSHIFT-BRIEF-SPEC-QUOTE-END -->
`## AC Amendments` names the criterion text in force: latest row for that AC,
including updated ACs. Superseded wording is not a defect of the implementation.

Judge ACs yourself in assigned surface: head versus baseline; no-suite uses
committed text/docs/config correctness, not test passes.

Verdict JSON contract: `spec_id`, `branch`, `baseline_commit`, `head_commit`,
`identity_schema_version`="1.0.0", lowercase SHA-256 `implementation_head_digest`,
`verdict`=pass|fail|disputes_premise, nonempty `acs`, `suites`, `git_footprint`,
`scope`, `contamination`. `scope` (SPEC-300-002 R6):
`{"checked": [...], "out_of_scope": [...], "amended": [...]}` repo-relative inventory
paths (trusted `scope-inventory`): all changes/denied without main
`## Scope Amendments` coverage/denied with coverage. AC `status: pass | fail | unverifiable`;
`evidence`=nonempty JSON string, command+observation, never array/object/number/null.
Footprint: both `baseline`/`head`, each `tree_before`, `tree_after`,
`porcelain_before`, `porcelain_after`; extra top-level keys allowed.
No-suite `suites: []`; contamination null or `{class, timing}` (closed values above).
Contamination keys (closed): `class`, `timing`, `detail`, `kit_mandated_command`.
`class` and `timing` are required; `detail` is an optional string. The optional
`kit_mandated_command` Boolean records kit-command provenance. No other key is
accepted: use `detail`, never `note`, for an exposure explanation.
`disputes_premise` also needs `premise_dispute.claim`, `.evidence`, Boolean
`.spec_defect`. Sub-briefs copy canonical contract verbatim, never memory
paraphrase (BUG-024 R6).

Parent `assemble-verdict` input (derives identity/`scope`/footprint):
~~~json
{"acs":[{"id":"AC1","status":"pass","evidence":"<command run> -> <observed result>"}],"arm_isolation":{"baseline":{"runtime":"<runtime id>","device":"<assigned device>"},"head":{"runtime":"<same runtime id>","device":"<assigned device>"}},"suites":[],"premise_dispute":null,"contamination":[{"class":"spec_bookkeeping","timing":"after_derivation","detail":"Observed bookkeeping after independent derivation"}]}
~~~
`runtime`: same non-empty string. For a sequential plan run one fixed command per arm
to obtain its raw runtime identity.
Only matching raw interpreter/tool versions and exact hashes permits an
assigned logical label; retain AC/private evidence. copied labels prove nothing.
No label for missing/incompatible identity. JAR filename isn't a version.
Unassigned: measured runtime.
In a `devices` plan also set `device` to its assigned value; otherwise omit.
`started_at`/`ended_at`: optional ISO-8601. In the canonical verdict-JSON template shape, a full verdict JSON stays valid.

<!-- NIGHTSHIFT-ORDERED-DELIVERABLE-INTAKE-BEGIN -->
Content roles (BUG-NS-KIT-316):
- Exact parent plan/SHA-256 binds candidate/arms/source bytes/original names.
  Names nominate, never classify/prove independence. Derive from product; optional
  conclusions absent: no history/parent/other-session recovery. Unknown→parent repair.
- Before reviewed reads run trusted `verification_report.py
  verify-document-intake --plan <assigned-plan> --plan-sha256 <assigned-hash>
  --path <source-relative-path> --phase <before_derivation|after_derivation>`.
  Roles differ: `--arm baseline`/`--arm head`; omit=both. Check both footprints/all
  withholding. Required reads need `--derived-subject ACn` per
  relevant both-arm-derived AC, then inspect content. Hashes/declarations prove no inspection/thought.
  Keep honest exposure/timing/final refusal/remediation.
1. Derive independently first: each relevant production behavior, test assertions,
   actual command results on both read-only arms; preserve your observations outside.
   Metadata/path existence or unrelated AC cannot authorize underived conclusions.
   Target reads; no broad searches/whole diffs with premature outcomes.
2. Inspect required deliverables afterward: bytes/digests versus each arm's
   committed bytes, candidate/both footprints; a placeholder cannot replace evidence.
   For already-declared bounded machine-readable projection (SPEC-391), after
   source/test/result derivation use existing trusted-kit
   `verification_report.py verify-evidence-projection --surface <assigned-arm>
   --candidate-revision-digest <dispatch-candidate-digest>` both arms; match plan's
   candidate/source-artifact digests and committed-projection digests; independently check
   facts. Keep closed declaration/field allowlist/source withholding. Only present
   checked AC facts count; missing narrative/unprojected required content remains unverifiable.
   No declaration→ordinary intake; no projection fallback/new report access.
   `required_deliverable / after_derivation` only for prior-derived subjects.
3. Instruction order, not OS-staging. Unavoidable/accidental early reads retain actual
   class/`before_derivation`/capability-evidence gaps, no invented derivation; unsafe
   early final acceptance refuses. Exposed failures need own native reproduction;
   conclusions: remediation lead-only. Keep original rejected evidence.
<!-- NIGHTSHIFT-ORDERED-DELIVERABLE-INTAKE-END -->

Rules:
1. READ-ONLY. Read files and run `git diff`/`git show`; never edit, create, delete, stage, commit, merge, rebase, stash, or change lifecycle state. Apply the Canonical verifier-gate boundary above; a non-empty verifier-surface footprint voids your verdict.
2. Entire guarantee: this run/progress/same-spec reports structurally unreachable. Other-spec fixtures may remain; any file may quote conclusions. Never access source checkouts outside the assigned surface. Author conclusion about this spec anywhere: record `contamination` with actual before/after derivation timing; continue. SPEC-398: retained link to a withheld same-spec report present in that arm's tree gets fixed content-free placeholder text, never report bytes. It may enter diff; containment lists `placeholder_report_paths`. Absent-arm targets stay broken; no configured command is skipped/rewritten. Placeholder **content** failure, not link existence: `disputes_premise` with `premise_dispute.spec_defect: false` and path; never PASS/candidate defect.
3. Derive each AC yourself: `git diff verifier-baseline..verifier-head` for named files; inspect changed head content/config/schema (exact strings/sections, parse config, claimed file existence). Author claims are not evidence.
4. Evidence=actual command+observation, e.g. `grep -n "pattern" path/to/file` -> "found at line42, exact match" or `python3 -c "import yaml; yaml.safe_load(open('x.yaml'))"` -> "parses clean". Bare "looks correct"/"confirmed" lacks command+observation and is rejected (same nonempty evidence check as suite path); never write it.
5. `suites: []` is valid; no samples. Never fabricate suite/command/pass-fail samples to satisfy schema. Per-AC evidence bears the suite-evidence burden.
6. Wrong spec/parent expectation or other run disagreement: return `verdict:
   disputes_premise` with claim, evidence and explicit `spec_defect: true | false`,
   exactly as in the suite-based brief.
7. If isolation refuses independent real Git commit-class execution (`git add`, `git commit`, `git worktree add`) required by an AC, mark it `unverifiable` with specific reason, e.g. "cannot independently re-execute commit-class git mutation under worktree isolation". Never force pass/fail: sandbox limits are not implementation defects.
8. Write Verdict input shape above to {verdict_path}; print nothing else substantive.
<!-- NIGHTSHIFT-KNOWN-FLAKY-GUIDANCE-BEGIN -->
Parent-supplied registered IDs from trusted baseline: R4 first; registration
alone is no waiver. Only parent-qualified guard-clean failures: no investigation,
rerun, re-baseline or fix. Never edit register. Refused path/message/execution
guards or unregistered failures remain real.
<!-- NIGHTSHIFT-KNOWN-FLAKY-GUIDANCE-END -->
<!-- NIGHTSHIFT-VERIFIER-BRIEF-NOSUITE-END -->
```

**Verdict-JSON template (Step 5c).**

```json
{"spec_id":"SPEC-XXX","branch":"nightshift/SPEC-XXX-<run-id>","baseline_commit":"<sha>","head_commit":"<sha>","identity_schema_version":"1.0.0","implementation_head_digest":"<lowercase-sha256>","verdict":"pass | fail | disputes_premise","acs":[{"id":"AC1","status":"pass | fail | unverifiable","evidence":"<command + observed result>"}],"suites":[{"name":"<suite label>","command":"<exact command>","flaky_suspected":false,"samples":{"baseline":[{"executed":true,"failing":["pkg/mod.py::test_a"],"failed":1,"passed":617}],"head":[{"executed":true,"failing":[],"failed":0,"passed":618}]},"classification":{"regressed":[],"newly_flaky":[],"flaky_observed":["pkg/mod.py::test_a"],"fixed":[],"flake_resolved":[]}}],"git_footprint":{"baseline":{"tree_before":"<sha>","tree_after":"<sha>","porcelain_before":"","porcelain_after":""},"head":{"tree_before":"<sha>","tree_after":"<sha>","porcelain_before":"","porcelain_after":""}},"scope":{"checked":["src/search/index.py","reports/2026-09-04-nightshift-report.md"],"out_of_scope":[],"amended":[]},"premise_dispute":null,"contamination":null}
```

This is the canonical verdict-JSON template block.

Read [baseline corrections](pinned-baselines.md) before dispatch.

### Attested clause appendix (SPEC-NS-KIT-281)

A `runtime-captured` AC rewording is not the sanctioned route for
out-of-surface evidence. Preserve the original AC text and the approved
clause partition; each AC still needs a passing independent remainder.

If public plan has `attested_clauses`, apply alongside either brief. Parent gives
exact excluded clause texts; retain every original AC and independently judge
remaining content. Each AC verdict carries exact assigned `attested_clauses` or
`[]`; evidence/status judge remainder, all must pass for overall PASS. Never read
private captures/approvals/source bindings/dispatch evidence. Appendix/artifacts
cannot supply samples or missing independent clauses. Return actual controlled
gaps; never repair parent evidence.

Read [source review and worker handoff](run-8.md#source-review-and-worker-handoff) before preparing either brief.
