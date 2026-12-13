Load when: you run `/nightshift run` or `/nightshift kickoff` and have reached the steps listed under Covers.
Covers: part 5 of 8 of the run procedure: continues with: Declared preflight proof (SPEC-390-002); Declared evidence projection (SPEC-391); Closure packet: SPEC-ARGO-067 (parent-owned, SPEC-289 R6); a-alt; Worked example (illustrative, not tied to a live spec).
Not here: spec authoring (`/nightshift spec`), recovery of a blocked spec (`unblock.md`); the run's pinned executable blocks are in `pinned-briefs.md`, `pinned-checks.md` and `pinned-validator.md`.
Requires: a ready spec in an installed project; read the parts in order: `run.md`, `run-2.md`, `run-3.md`, `run-4.md`, `run-5.md`, `run-6.md`, `run-7.md`, `run-8.md`.

# Run guide, part 5 of 8

**Reviewed content intake (BUG-NS-KIT-316).** Every generated/manual suite/no-suite
brief uses the parent-assigned plan/hash and the shared ordered-intake block in
[pinned-briefs.md](pinned-briefs.md). Product source supports derivation; optional
conclusions stay withheld; required deliverables need the relevant both-arm
subject derivation before the read-only intake check and actual content review.
A phase label cannot prove thought or clear exposure. Preserve original rejected
verdicts, genuine failure reproduction and existing bounded replacement rules.

**Independent head proof and fresh-main reuse (BUG-NS-KIT-199).** `handoff` forwards both
ledger options through its existing gates and returns `ledger_baseline` alongside the result;
the dispatch plan and ledger-match sidecar retain the same decision. Missing, malformed,
mismatched, stale or partial baseline evidence is not reusable. For an enabled candidate-first plan, this does not authorize a baseline: require a current unresolved comparative purpose before preparation or execution.

For an opted-in single full suite, `ledger_head.status: ready` binds its original input identity
without exposing the private candidate SHA. Run the assigned independent head sample using the
trusted helper, not the candidate's copy:

```bash
python3 <trusted-kit>/verification_report.py ledger head-run \
  --plan <public-plan.json> --out-dir <private-native-evidence-outside-head>
```

This executes exact declared command in assigned head, capturing native exit/
original time. Direct pytest adds only JUnit output option, preserving selection/
command; other commands may emit fresh JUnit to `NIGHTSHIFT_LEDGER_JUNIT`; complete
named XCTest terminal output also qualifies. Remove stale JUnit first. Missing
output, ambiguous membership, skips, unsupported/multiple commands, checkout
mutation or native failure forbids fresh-main reuse. Retain native output/normal
verifier obligations; reuse never adds independent samples or replaces head run.

After candidate plan/evidence/verdict merge-gate acceptance, parent adds
`--head-record <native-evidence>/record.json --ledger-root <coordinator-project-root>`
to same `merge-gate`. Only accepted producer-bound proof goes to
`reports/_wip/ledger-head-<spec-id>.json`. Missing/refused proof clears stale
transport and records full fresh-main fallback, waiving no gate. Enabled
`test_status_ledger.enabled` coordinator checks native proof/producer/admission/
identity/coverage/expiry, recording `reports/_wip/ledger-decision-<spec-id>.json`.
Match yields `reused` pending ledger/`reused_from`, preserving original identity/
proof/time; every doubt uses full fresh-main validation. No adoption/fleet claim.

**Automatic ledger commit (BUG-NS-KIT-305).** After immutable acceptance, durable
Done/tracked projection, sole integration-owner callback rechecks original proof,
spec/digests/expiry/current-main identity and commits only `test_status_ledger.path`.
Reuse preserves original proof/time. Otherwise existing validator captures its
actual full fresh-main command once; sealed PASS stages `executed` through same
promoter, no rerun. Failure/timeout/incomplete proof cannot change ledger. Refusal
retains prior ledger/private bounded diagnostic, granting no acceptance/sample.
Transport: project-root `reports/_wip/ledger-*` with narrow Git-private ignore.
Baseline/head/promotion share builder and [run-4.md, Identity and promotion](run-4.md#run-guide-part-4-of-8)
identity command/JSON/telemetry opt-out/refusals. Root `metrics/`, `runs/`, config,
hooks and command-named telemetry stay inputs; absent suite transport records
`missing_transport`.

**Declared preflight proof (SPEC-390-002).** For ordinary preflight ACs (e.g.
admission `allow`), verifier receives sanitized parsed candidate-bound proof,
not ignored/untracked retained output containing paths/test output or author
summaries. As with external evidence require `--spec-path`; undeclared dispatch
behavior stays unchanged.

*Declaration.* One entry of `context.required_inputs`, a **project-relative** path
to the retained result (never absolute, never containing `..`, never through a
symlink), identical at both verifier arms:

```yaml
context:
  required_inputs:
  - "preflight-proof:reports/_wip/<run>/<SPEC-ID>.preflight.json"
```

*Coordinator step.* Run ordinary preflight on exact clean candidate; retain its
`repository_head` result outside Git. Out-of-band digest identifies actual output,
never spec/report/summary data. A declaration cannot carry a digest of output
naming its own commit. Older results without `repository_head` are `unbound`.
Supply digest either way:

- *Automatic (default).* Preflight writes SHA-256 to
  `<metrics_dir>/_wip/preflight-digests/<SPEC-ID>.json` with `spec_id`,
  `repository_head`, `result_sha256`: parent-private/untracked, overwritten per
  spec, not written for null head. Without `--preflight-proof-sha256`,
  `prepare-dispatch` consults it only for declared proofs and compares full
  resolved `--head`. Wrong head/unreadable record refuses exit2:
  `controller_reason` `preflight_digest_head_mismatch`/`preflight_digest_record_invalid`.
  Absent record keeps `no_reference_digest`.
- *Manual.* Compute retained-file SHA-256 and pass `--preflight-proof-sha256`;
  explicit flag wins.

*What the verifier sees.* Both-arm read-only
`.nightshift-verifier-proof/preflight-proof.json`, separate from
`.nightshift-verifier-inputs/`. Closed revalidated digest/enum/Boolean/count/ID
allowlist: `retrieval`, `result_sha256`, `bound_candidate_revision_digest` (no raw
commit), `projection` of `spec_id`, `timestamp`, `ok`, `blocking_failure_count`,
`git_clean`, `install_admission` (`ok`, `admission`, `invocation_id`,
`artifact_sha256`, `integrity_receipt_sha256`, `coverage`), `declared_test`
(`configured`, `exit`, `skipped`). No raw output/commands/host paths/free text.
All three withholding classes/audit remain. Only declared proofs add containment
`declared_preflight_proof` and public `preflight_proof` (`projected_path`,
`projected_sha256`, `candidate_revision_digest`, `checker_provenance`,
`candidate_changed_checker`).

*Verifier check (trusted copy, SPEC-390-002-001).* Use the copy named by
`plan.preflight_proof.checker_provenance` with `--surface` at head:
`baseline_arm`=`<baseline arm>/canonical/verification_report.py` or installed-project
`<baseline arm>/.nightshift/verification_report.py`; `installed`=parent
`.nightshift/verification_report.py`. Never use candidate/head checker: edited
checkers could certify themselves.

```bash
python3 <trusted copy>/verification_report.py verify-preflight-proof \
  --surface <head arm directory> \
  --candidate-revision-digest <plan.preflight_proof.candidate_revision_digest>
```

State trusted copy (`baseline_arm`/`installed`) in AC evidence.
`plan.preflight_proof.candidate_changed_checker` marks baseline/head checker
differences. Head-only checking then refuses, as does unnamed provenance; rerun
trusted copy or mark AC `unverifiable`.

Output `{"result": ..., "reasons": [...]}`, exit0 only for `verified`: closed
self-consistent document, plan candidate digest, `ok`, no blocking failures,
identified invocation, admission `allow`/all applicable checks passed and declared
test executed exit0. Otherwise report `unverifiable` with all reasons, not failed
dispatch.

| Reason | Condition |
| --- | --- |
| `missing` | no retained file at the declared path, or no projected proof in the arm |
| `path_not_contained` | the declared path is absolute, traverses, or is reached through a symlink; nothing is read |
| `no_reference_digest` | the coordinator supplied no `--preflight-proof-sha256` |
| `digest_mismatch` | the retained bytes differ from the coordinator's digest (altered) |
| `malformed` | unparseable result, oversize (over 1 MiB), or a projection that is not the closed document |
| `declaration_invalid` | more than one `preflight-proof:` entry |
| `unbound` | the result recorded no `repository_head` |
| `wrong_candidate` | the result ran against a different commit than the dispatch head |
| `not_ok`, `admission_not_allowed`, `test_not_passed`, `invocation_unidentified` | the projected outcome itself fails |

If the two arms' declarations differ the dispatch is refused
(`declaration_not_identical`), as for external evidence. Report `unverifiable`
as the AC outcome when the check does; never re-derive the proof from the
author's summary.

*Brief addition.* "`.nightshift-verifier-proof/preflight-proof.json` is a
sanitized projection of a retained preflight result. Judge the AC from the output
of `verify-preflight-proof`, run from the trusted copy named by
`plan.preflight_proof.checker_provenance` (never the head arm's own copy) with
`--surface` at the head arm, and state that copy in the AC note; if it is
`unverifiable`, report the AC as unverifiable and say which reason."

**Declared evidence projection (SPEC-391).** A spec whose AC rests on a same-spec JSON
report artifact the verifier may not read (a report-only acceptance) declares
`verifier_evidence_projection:` in its frontmatter. Like the other declarations it needs
`--spec-path`; without a declaration `prepare-dispatch` behaves exactly as before.

*Declaration.* A list of entries, each a `path:` (a project-relative `.json` artifact, at
most 8 entries) and a `fields:` list of selectors (at most 32 per entry, for example
`rows[*].sha256`):

```yaml
verifier_evidence_projection:
  - path: reports/<SPEC-ID>/artifacts/<artifact>.json
    fields:
      - rows[*].sha256
```

*What the verifier gets.* `prepare-dispatch` writes a sanitized document to
`.nightshift-verifier-evidence/evidence-projection.json` in both arms (never the blob),
bound to the candidate and baseline revision digests and to the head and baseline blob
SHA-256s; the public plan gains `evidence_projection`. Judge it with
`python3 .nightshift/verification_report.py verify-evidence-projection --surface <arm>
--candidate-revision-digest <digest>`.

*Refusals.* Selectors that name conclusions, logs or secrets, undeclared paths, non-JSON
files, dict leaves, host paths, oversize values and declarations that differ between arms
are refused or marked unverifiable. Fix the *declaration* and re-dispatch; never hand the
verifier the path directly.

**Closure packet: SPEC-ARGO-067 (parent-owned, SPEC-289 R6).** First consumer067
was blocked by missing SPEC-288 then SPEC-289’s anchor defect. Execute in order;
no model loading or parent self-check substitution.

1. **Declaration.** One entry, quoted, in 067's `context.required_inputs`:

   ```yaml
   context:
     required_inputs:
     - "external-evidence:{{HOME}}/Dropbox/Developer/ManagedProjects/Tools/benchmarks#results/2026-08-23T202546Z_agentic-unified-ctx131072"
   ```

   Use `{{HOME}}`: benchmarks is outside Argo Home; `{{ARGO_HOME}}`/
   `{{PROJECT_ROOT}}` cannot reach it and `..` is forbidden. As measured2026-08-30,
   this exact run has57 clean tracked regular files, 2,504,722bytes, no symlinks;
   within256/8MiB bounds. Never widen to `results/` (insufficient headroom).
2. **New baseline.** Historical `14bdd483f5fb43dfd9bcd1d204645ca6da84934b`
   predates declaration, so cannot satisfy identical arms. Commit declaration
   edit alone on Argo `main`; use that commit as new baseline.
3. **New candidate.** Preserved `nightshift/SPEC-ARGO-067-20260830` at `0672ea66`
   cannot dispatch as-is. Rebase/recreate on new baseline with same declaration;
   change nothing else. Retained evidence/report/metrics stay byte-identical;
   diff against `0672ea66` must show only declaration-line movement.
4. **Dedicated run ID.** Allocate fresh ID; preserve both blocked-run records,
   never reuse/overwrite their IDs.
5. **Rebuild the surface** using documented `prepare-dispatch`, 067 `--spec-path`
   (otherwise declaration inert), fresh empty destination and fresh `--evidence`
   under new ID. Before dispatch confirm admitted `member_count`57 and both
   arms’ projections in containment evidence.
6. **Dispatch the independent verifier** with emitted plan/brief addition. It
   reads assigned-arm projection, never benchmarks host path; no parent self-check.
7. **Terminalize only from verdict.** PASS→done; FAIL→ladder with findings.
   Step5 refusal→controlled `evidence_gap`/`verifier_surface_unavailable`: fix
   declaration and repeat from step2. Parent evidence reads never resolve067.
8. **No rerun, ever.** No local model, LM Studio server or benchmark rerun.
   Evidence is committed2026-08-23 bytes, projection only copies them. If any
   step seems to need model sampling, stop/report: that step is wrong.

The versioned dispatch identity has two non-interchangeable values. `head_commit`
is the synthetic Git object ID used only inside the standalone repository.
`implementation_head_digest` is an opaque lowercase SHA-256 binding over the
parent-private candidate revision and containment projection. Copy both unchanged
into the verifier verdict. Never derive one from the other or expose the exact
candidate revision.

From each assigned arm only, collect `git_footprint.baseline`/`.head` with
`tree_before`, `tree_after`, `porcelain_before`, `porcelain_after`; never use
`repository`/other arm. Both snapshots allow validator set-comparison, not trusted
conclusions: preexisting dirt is not your footprint. Preserve verbatim
`status --porcelain=v1 --untracked-files=all`, including empty text. Source worktree/
parent remain outside capability after preparation. Delimited verbatim AC quote
is complete current set; infer no other IDs. Suite headers use exact configured
commands and neutral `suite-1`, `suite-2`, ... only: no expected counts/results/
comments/worker prose.

[Pinned in `.nightshift/guides/pinned-briefs.md`: NIGHTSHIFT-VERIFIER-BRIEF - byte-exact, not repeated here.]

**a-alt. No-test-suite verifier brief (docs/protocol-type specs, SPEC-ARGO-061 R2).**
Dispatch remains unconditional (R1 Decision), even with absent/empty/malformed
`config.yaml` `commands.test`. Protocol/docs changes may have no applicable suite
even in projects declaring one (SPEC-243-001); this project declares a dependency-
complete command, so its doc/protocol specs generally route here by change type.
Only brief shape/`suites` change; dispatch, footprint and validator remain. Use
this verbatim instead of (a) for empty/`null` `{suite_commands}`:

[Pinned in `.nightshift/guides/pinned-briefs.md`: NIGHTSHIFT-VERIFIER-BRIEF-NOSUITE - byte-exact, not repeated here.]

**Worked example (illustrative, not tied to a live spec).** A docs spec's AC1
reads "the SKILL.md Step 5c intro paragraph states dispatch is unconditional."
The verifier's per-AC entry:

```json
{"id": "AC1", "status": "pass",
 "evidence": "grep -n 'dispatch a `nightshift-verifier` agent' Skills/nightshift/SKILL.md at verifier-head -> found at line 1201, matches the AC's quoted text exactly"}
```

Command plus actual observation; `suites: []`. Schema, footprint and validator
otherwise stay unchanged.

**Worked example — git-mutation-heavy spec (BUG-021, SPEC-309 AC3, resolved).**
BUG-021 required real `git commit` exercising a genuine pre-commit hook. Isolation
refused worker Git, even `git status`; `/usr/bin/git` cannot bypass Step4g. Under
R2 the coordinator ran live proof and reported: "executed by the coordinator, not a worktree-isolated worker,
because SPEC-300-003's pre-commit hook can only be exercised at real commit time."
Verifier could reproduce read-only steps, not commits: R3/Rule6–7 ACs remain
`unverifiable` ("cannot independently re-execute commit-class git mutation under worktree isolation"),
never fail. This classification/direct-coordinator fallback is cause-independent (BUG-310).

**Forbidden-content check on the composed brief (R2/AC2), scoped to the
parent-authored text (R1/R2/AC1/AC5).** Immediately pre-dispatch check actual brief,
not template, for pasted worker reports. Delimited `{acceptance_criteria_verbatim}`
may legitimately match; exempt `NIGHTSHIFT-BRIEF-SPEC-QUOTE-BEGIN`/`-END` hits only
after `<spec-file>` confirmation per line-position occurrence, never string identity.
Missing/unreadable spec fails closed (SPEC-ARGO-048 AC5).

[Pinned in `.nightshift/guides/pinned-checks.md`: NIGHTSHIFT-BRIEF-CHECK - byte-exact, not repeated here.]

Never dispatch `contaminated` briefs. Remove flagged parent lines
(`[not spec-traceable]`) and recheck. `[inside quote block but NOT found in spec file]`
means inserted/altered non-spec text: fix quote, never widen exemption. Genuine
delimited spec lines are exempt with `<spec-file>`; keep required verbatim ACs.

> **Containment boundary.** Phrase scan protects parent text; standalone surface
> protects read capability. Never assign source checkout; report blobs stay absent
> from verifier objects. Non-null `contamination` is real signal. Scan retains its
> fixed phrase alternation, not semantic leak detection: differently worded leaks
> escape it. SPEC-ARGO-048 changes assertion, not coverage; widening is out of scope.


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

### Final canonical packaging before configured suites (SPEC-NS-KIT-162)

After all final managed edits/CHANGELOG, before expensive suites run
`python3 canonical/release.py check-final-manifest --canonical canonical`.
Nonzero stops launch/names paths. Read-only result binds manifest, complete
managed bytes/modes and applicable pending handoff membership. Supported canonical
preflight checks identically before commands.

Finish edits, explicitly regenerate with existing release authoring helper,
recheck. Every launch needs current identity: managed/mode/manifest/handoff edits
invalidate prior evidence. Checker never regenerates/bumps/reseals history/patches
installs. Installed preflight keeps own admission, no canonical manifest requirement.


### Current launch reconciliation (SPEC-NS-KIT-298)

Follow [the task-lineage admission contract](run-3.md#opt-in-verification-economics-at-parent-boundaries-spec-ns-kit-298)
before preparation and every sample. Current owner concerns invalidate prior
automatic authority. Preserve exact completed manual observations and required
candidate-suite debt; use candidate-first conditional baseline plans. Pass the
current parent binding through wrappers and keep every output/metrics/temp sink
outside both arms. Report opt-out as unprotected. Reuse exact indexed owner/read
authority when current; completed authorized procedures need no second approval.

### Parent capture procedure (SPEC-NS-KIT-281)

A `runtime-captured` AC rewording is not the sanctioned route for
out-of-surface evidence. Preserve the original AC text and the approved
clause partition; each AC still needs a passing independent remainder.

1. Keep the declared block identical in baseline, candidate and current main.
   Obtain explicit user approval bound to its reviewed canonical declaration
   hash before Ready; later declaration changes/removal require re-approval.
2. From trusted main, run `verification_report.py probe-projection --source
   <subject-root> --source-id <portable-id> --source-root <private-root>
   --source-path <relative-member> --baseline <baseline> --head <head>
   --spec-id <id> --spec-path <relative-spec>`. Supply ordinary `--report-path`
   inputs and a retained `--preflight-proof-sha256` when applicable. This observes
   external-evidence, preflight-proof and verifier_evidence_projection; it grants
   no waiver. Preserve the actual refusal reason rather than choosing a label.
3. Before worker completion, create a private context in main's reports/_wip,
   as described in [run-4](run-4.md#parent-capture-admission-spec-ns-kit-281).
   Run trusted `verification_report.py capture-attested-evidence --source
   <main-root> --baseline <baseline> --head <head> --spec-id <id> --spec-path
   <relative-spec> --declaration-sha256 <reviewed-hash> --attestation-context
   <private-context.json> --capturing-actor parent:<identity>`, with the same
   report-path inputs. It reads/probes actual sources, derives UTC capture times
   and retains generations in the existing artifact index before publication.
   Its returned capture hashes are review inputs, never automatic approval.
4. Obtain explicit approval for the exact capture hashes through the existing
   approval request's `capture_sha256`. Keep every prior generation/decision.
   Reachable source drift requires recapture and re-approval; unreachable drift
   requires explicit `unreachable_sources` acknowledgment and is disclosed as
   `drift_unverifiable`. A new capture requires reachable bytes. Native test-result
   sources/artifacts remain forbidden, even renamed, wrapped or hash-only.
5. Use normal dispatch with the private context and retain its parent evidence.
   The parent rechecks captures before a pass; every AC's independent remainder
   must actually pass. The verifier never reads or validates parent captures.

`host_only_state` and `live_session` are distinct closed reason names requiring
actual host/repository/ownership qualification; an asserted label or an advisory
claim is not liveness proof. Other closed reasons retain the actual projection
refusal: not_a_git_repository, mutable, directory_bounds_exceeded,
untracked_member, symlink, report_root and declaration_not_identical. Qualification
of all reasons and runtime/model conformance remains required for SPEC281.

Refusals: `projectable_source` means a normal route admits the source;
`attestation_order_violation` means capture/completion/dispatch timing is invalid;
`attestation_drift` means source/tool/reason stability or explicit unreachable
acknowledgment failed; `no_independent_clause` means an AC lacks a passing
independent remainder; `attested_test_evidence` forbids test evidence in this lane;
`attestation_approval_mismatch` means exact approval/capture binding is absent;
`attestation_declaration_invalid` means shape/source/provenance is invalid;
`declaration_not_identical` means the committed declaration arms differ.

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