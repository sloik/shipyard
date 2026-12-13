Load when: `/nightshift run` or `/nightshift kickoff` reaches Covers.
Covers: Step5c a independent verification before merge; Git-mutation caveat (SPEC-309 R3, AC2); `{scope_summary}` (R5); trusted kit/arm isolation (SPEC-NS-KIT-002-004); baseline reuse (SPEC-NS-KIT-002-002); declared external evidence (SPEC-288).
Not here: `/nightshift spec`; blocked recovery (`unblock.md`); executables: `pinned-briefs.md`, `pinned-checks.md`, `pinned-validator.md`.
Requires: ready installed spec; ordered reading: `run.md`, `run-2.md`, `run-3.md`, `run-4.md`, `run-5.md`, `run-6.md`, `run-7.md`, `run-8.md`.

# Run guide, part 4 of 8

### Step 5c: Independent verification pass (before the merge decision)

Authoritative worker results: publish `work.completed` exactly once with
parent-observed `passed`,`failed`,`blocked`,`cancelled` or `unknown`. A launch
failure with no work must not fabricate this event.

```bash
PROJECT_ROOT=$(git rev-parse --show-toplevel) &&
"$PROJECT_ROOT/.nightshift/extension_checkpoint.sh" \
  --project-root "$PROJECT_ROOT" --run-id "{RUN_ID}" \
  --spec-id "{SPEC_ID}" --run-kind "{RUN_KIND}" \
  --event work.completed --outcome "{WORK_OUTCOME}"
```

Before independent verifier preparation/dispatch,publish its actual boundary
exactly once:

```bash
PROJECT_ROOT=$(git rev-parse --show-toplevel) &&
"$PROJECT_ROOT/.nightshift/extension_checkpoint.sh" \
  --project-root "$PROJECT_ROOT" --run-id "{RUN_ID}" \
  --spec-id "{SPEC_ID}" --run-kind "{RUN_KIND}" \
  --event verification.requested --outcome unknown
```

At wake1/Step5b `TERMINAL`,dispatch `nightshift-verifier`,audit below;parent
never re-derives evidence and retains merge/lifecycle/metrics decisions. Also
mandatory for `domain: protocol`/`type: docs`,`commands.test: null`: (a-alt),
not self-check (SPEC-ARGO-061 R1/R2). Sole exception: Step6 explicitly labeled
`self-verified-experimental`,pre-designated measurement;original
`SPEC-ARGO-038-001`→canonical `SPEC-223`. Read live Resolution-Kind designator,
never routine fallback.

> Validator recomputes classifications from names/counts,compares declaration.
> `DECLARED_MATCH: no` means contradictory evidence;never just trust reports.

**a. Compose the verifier brief.** Exactly five inputs: branch,baseline commit,
declared suites,declared write scope (SPEC-300-002 R5),verbatim ACs;no worker conclusions.

**Final acceptance (BUG-NS-KIT-309 a).** Full name-only scope
diff stays. `author_artifact_name`/`spec_bookkeeping` never block either timing,
even fresh remedial PASS;never hide/retime. Before-derivation
`author_conclusion`/`required_deliverable` block PASS;later reads retain ordering/
independence. Both [pinned briefs](pinned-briefs.md) require source/test/result
derivation before trusted-kit `verification_report.py verify-evidence-projection --surface <assigned-arm>
--candidate-revision-digest <dispatch-candidate-digest>` per arm for declared
SPEC-391 projections. Independently check facts/candidate/source-artifact/committed-
projection digests. Missing narrative/unprojected required content is unverifiable;
placeholders prove nothing. Closed declarations/field allowlist/withholding/
exposure rules unchanged.

If exposed,record it in `contamination` and continue;per-exposure `{class, timing}`.

Known exposure provenance may set `kit_mandated_command: true`/`false`,never
acceptance authority. Refusals retain class/timing/rule/provenance (omitted=
`unknown`);free-text detail cannot set provenance.

**Git-mutation-evidence caveat (SPEC-309 R3,AC2).** Step4g isolation forbids
verifier/worker commit-class Git and reliable external `git status`/`git log`.
Before dispatch predeclare ACs needing independent real `git commit` as
`unverifiable`: "cannot independently re-execute commit-class git mutation under worktree isolation".
Never promise full rerun (BUG-021);see matching template Rules/worked example.

Classify scope using the assigned head-arm project root and matching spec/kit,
never another arm/kit/spec. The standalone repository supplies exact container
Git change paths,not the classification root.

**`{scope_summary}` (R5).** Read configured-main `scope:` via
`scope_guard.scope_from_main`,never worker. Empty `scope.write`/absent scope→
`project root (default)`;otherwise verbatim write globs,e.g.
`src/search/** (deny: none)`. Immediately append this fixed implicit-rule sentence
verbatim regardless of scope: "Kit-owned
evidence paths (`reports/**`, `metrics/**`, `red-proofs/**`, `runs/**`, `knowledge/attempts/**`, `release-handoffs/**`, `reports/_wip/**`, and this spec's own file) are always
writable; a new `SPEC-*.md`/`NFR-*.md` file is writable only in the project's specs
directory; targets with malformed names are never writable." Use this template
verbatim:

**Canonical verifier-gate boundary (SPEC-228,SPEC-239,SPEC-282;both briefs).**
Before briefs,`.nightshift/verification_report.py
prepare-dispatch` creates the sole read surface: standalone sanitized Git with
independent objects,synthetic `verifier-baseline`/`verifier-head` refs and two
runnable checked-out arms of that repository only. Refs alone are insufficient;
source-linked worktrees,sparse/deleted files and prompt bans are ineligible:
source objects retain report blobs. Retain tracked paths except run reports,
this-spec path/content reports and remaining candidate-added/removed/changed
reports. Keep unchanged other-spec fixtures: subject-scoped withholding.
Durable containment: three separate classes,retained-report hashes,exact arm
directories;require `git cat-file -e` failure per withheld path/both refs.
Unknown same-spec scope/missing arm refuses `verifier_surface_unavailable`.
Public JSON only: repository/synthetic refs/commits,
`arm_working_directories.baseline`/`.head`,neutral suite tuple/brief kind,
containment digest;no source/report/private-evidence paths. Nonzero/invalid plan
or unsupported exclusive two-arm assignment forbids dispatch: controlled
`evidence_gap`/`verifier_surface_unavailable`,never run-worktree/self-check fallback.

### Reviewed source content (BUG-NS-KIT-316)

Pre-preparation,trusted `verification_report.py document-intake-inventory` uses
same `--source`,`--baseline`,`--head`,`--spec-id`,`--spec-path`,`--report-path`.
Retain neutral JSON outside arms. Review actual bytes/present arm as
`product_source`/`required_deliverable`/`optional_conclusion`;required subjects
name actual ACs. No blanket classification/independence claim.
`--document-intake <review.json>` serves prepare-surface/prepare-dispatch/handoff.
Unknown/stale/unclassified refuses. Preserve product/required bytes;remove
optional conclusions/aliases from files and standalone objects.

Every manual/generated suite/no-suite brief carries exact public `plan.json`
path/SHA-256 outside arms (generated handoff’s private transport). Only that plan
is a directory exception,no other parent-file access. Follow shared intake in
[pinned-briefs.md](pinned-briefs.md). Scope merges original source_changed_paths:
withholding cannot hide writes;refusal grants no recovery read.

```bash
DISPATCH_PLAN=$(python3 .nightshift/verification_report.py prepare-dispatch \
  --source <run-worktree> --destination <new-empty-verifier-repository> \
  --baseline <baseline-commit> --head <candidate-commit> \
  --spec-id <spec-id> --run-id <run-id> \
  --document-intake <review.json> \
  --report-path <repo-relative-run-report> \
  --evidence .nightshift/reports/<spec-id>/verifier-surface.json \
  [--spec-path <repo-relative-spec-file> [--no-project-spec]] \
  [--suite-command <exact-configured-command> ...]) || {
    echo 'verifier_surface_unavailable: do not call Agent' >&2
    exit 2
  }
```

Docs/design `--no-suite` selects no-suite,skips `commands.test`;`handoff`
conflicts with `--suite-command`. Handoff checks worker-done head
before/after composition (`stale_head`). Otherwise repeat exact approved
`--suite-command`;explicit overrides never merge defaults. No flags derives
source `commands.test` (SPEC-243-001);absent/empty/malformed→no-suite,never fake
evidence. Require exact JSON `DISPATCH_PLAN` schema. Assign only repository,
`arm_working_directories.baseline`/`.head`,`verifier-baseline`/`verifier-head`,
synthetic commits,suites/sampling. Fill `{required_samples_per_arm}`/
`{escalated_samples_per_arm}` from `DISPATCH_PLAN.sampling.required_samples_per_arm`/
`.escalated_samples_per_arm`;source/report inputs remain private.
Default `--spec-path` projects unticked contract (SPEC-NS-KIT-002-005/008);
`--no-project-spec` opts out for SPEC-289 external evidence (`spec_projection: declined`).
Quote projected ACs into brief/`brief_check`;use `DISPATCH_PLAN.scope_summary`.
Withhold every same-spec report, attempt and event as `--report-path`;
keep briefs, scratch and verdict paths out of any directory holding author artifacts.
Projection includes `## AC Amendments`.
Pin inputs once. Amendments: `--contract-ref main`,unchanged candidate
(`spec_contract`);do not commit main's spec onto the candidate (`scope_self_edit`,check6).

`handoff`/`prepare-dispatch`: keep result receipts at `<worktree>/.nightshift`;no main fallback.

**Kit/isolation (SPEC-NS-KIT-002-004).** Changed
`prepare-dispatch`/`assemble-verdict` rerun main (`DISPATCH_PLAN.trusted_tooling`).
Validate: `verification_report.py validate-verdict --plan <plan.json> --verdict <file> --spec-path <spec>`
with pinned `scope_guard`;see [checks](pinned-checks.md). Scope/terminal-integrity use
`verification_report.py trusted-kit --source <run-worktree> --materialize <dir>`,
never candidate. `DISPATCH_PLAN.arm_isolation`: `sequential`/dispatcher interpreter
or per-arm `--arm-device baseline=<id>
--arm-device head=<id>` and `--arm-runtime baseline=<rt> --arm-runtime head=<rt>`.
Shared device→`arm_device_overlap`;differing or explicit-plan-mismatched runtimes
→`surface_env_gap`.

**Reused baseline (SPEC-NS-KIT-002-002).** Projects with main test-status ledgers
pass `--ledger <ledger.json> --ledger-identity-file
<identity.json>` to `handoff`/`prepare-dispatch`. For `ledger_baseline.status: matched`,
you may read baseline `.nightshift-ledger/baseline.json` and record one sample
`{"executed": true, "reused": true, "ledger_digest": "<ledger_baseline.record_digest>",
"failing": [<the ledger's failing names>], "passed": N, "failed": M}`. Head always
needs real independent execution. Reuse requires baseline arm/valid marker/
projected-ledger digest,never counts toward escalation. `not_matched`: run baseline.

**Identity and promotion (BUG-NS-KIT-305).** Private handoff identity command:
`python3 <trusted-kit>/verification_report.py ledger identity --repo <project-root> --config <config.yaml> --out <identity.json>`.
Raw extras,e.g. `{"command":"python3 -m pytest","flags":[]}`,derive from
`test_status_ledger.identity`/normalized `commands.test`,never ledger records.
Missing command: one assigned full suite;conflicting explicit command refuses.
After accepted integration/durable Done projection,sole serial owner commits
only reused/executed ledger;never copy `_wip`. Default exclusions only
`.nightshift/metrics/`,`.nightshift/runs/`,`canonical/metrics/`,`canonical/runs/`;
command-referenced inputs remain. `test_status_ledger.exclude_kit_telemetry: false`
opts out,changing identity. Public codes: `identity_file_unreadable`,
`identity_command_missing`,`identity_command_mismatched`,`ledger_missing`,
`ledger_unreadable`,`ledger_untrusted`,`identity_changed`,`stale_receipt`,
`projection_failed`,bounded `promotion_*`;never private contents/paths.
No-suite emits no missed-baseline observation.


Before head sample execution,read [run-5.md](run-5.md),
**Independent head proof and fresh-main reuse**,for independent head capture/accepted proof transport.

### Optional external asset evidence: setup and sharing

Before external-input setup/sharing,follow [external-evidence.md](external-evidence.md)
(installed `.nightshift/guides/external-evidence.md`,canonical
`canonical/guides/external-evidence.md`) alongside this declaration contract.

**Declared external evidence (SPEC-288).** `--spec-path` alone admits predeclared
external durable benchmark/reference evidence under containment. Without it
`prepare-dispatch` retains pre-SPEC-288 behavior;upgrades alone change no dispatch.

<a id="external-evidence-declaration-contract"></a>

*The declaration contract.* Declare external input in the spec's own frontmatter:
one `context.required_inputs` entry,exactly:

```yaml
context:
  required_inputs:
  - "external-evidence:{{ANCHOR}}/path/to/source-repository#repository/relative/path"
```

Require source root left,relative path right (no absolute/`..`);one file or
bounded directory. Unmarked entries remain unresolved/unprojected upstream artifacts.

*The root is anchored,not literal (SPEC-289).* SPEC-071 forbids stored host
paths (`/Users/...`). Quote YAML;roots `{{PROJECT_ROOT}}`/`{{ARGO_HOME}}`/
`{{HOME}}`: validator-shared `path_vars` resolves fail-closed solely from subject
`--source` run worktree,never main. PROJECT_ROOT: only that checkout;repositories
beside main need HOME/ARGO_HOME. ARGO_HOME: `$ARGO_HOME` or `session.md` walk-up
from subject root. Unresolved: `anchor_resolution` before source reads. Limits:

- Only the root resolves;right-hand tokens stay literal and refuse as `missing`.
  Anchors select repositories,not members.
- No literal escape: backtick/code-span tokens remain verbatim in `path_vars`
  and refuse as `anchor_resolution`;they cannot hide host paths.
- Validation rejects `{{PROJECT_ROOT}}/../other-repo`. Use `{{HOME}}` or
  `{{ARGO_HOME}}` that contains the sibling on every host;`..` is forbidden.

Four enforced properties:

1. **Declaration,not capability.** Lists from both committed specs,never working files,must match;candidate `external-evidence:` additions/edits/removals refuse before launch—no self-authority.
2. **Projection,not reference.** Both arms get pinned Git-object bytes at `.nightshift-verifier-inputs/<source-repository-id>/<source-path>`: regular read-only files,never host paths/symlinks/shared objects. Copies survive source deletion;identical provenance,only subject content differs.
3. **Containment wins.** Report-root/this-spec paths refuse despite declaration;SPEC-228/239 withholding unchanged.
4. **Record everything.** `declared_external_inputs`: declaration,source identity/ pinned commit,object ID,projected path,SHA-256,handling. Before failure retain durable `refused-declared-external-input`. Sanitized `.nightshift-verifier-inputs/MANIFEST.json` distinguishes projections,excluding declaration strings/source filesystem locations.

*The source need only be a Git repository with clean committed declared content.
Unmanaged and `committed_kit: opt_out` sources (e.g. `Tools/benchmarks`) qualify;
no kit release,`.nightshift/` or config is required.

*Failure modes.* Every one fails closed — no surface,no partial import,no silent
skip — and names both the declaration and the reason:

|Reason|Condition|
|---|---|
|`declaration_not_identical`|arms’ `external-evidence:` lists differ|
|`malformed_declaration`|missing `#` or empty root/path|
|`same_spec_report`|path identifies this spec|
|`report_root`|path under withheld report root|
|`same_spec_content`|metrics content names this spec|
|`absolute_path_escapes_source_repository`|right-hand path absolute|
|`path_traversal`|right-hand path contains `..`|
|`anchor_resolution`|root `{{ANCHOR}}` unknown/unavailable from subject root/still unresolved|
|`not_a_git_repository`|resolved root is not Git repository root|
|`symlink` / `symlink_member`|path/parent/directory member is link|
|`missing`|path absent|
|`untracked` / `untracked_member`|not committed at source HEAD|
|`mutable`|dirty source path|
|`unsupported_entry_type`|tracked nonregular file|
|`directory_bounds_exceeded`|over256 members or8 MiB total|
|`namespace_collision`|subject tracks `.nightshift-verifier-inputs/`|
|`projection_collision`|overlapping projections (directory/member file)|

Refusal: controlled `evidence_gap`/`verifier_surface_unavailable`. Read retained
declaration/reason,fix declaration,redispatch;never give verifier direct path.

*Brief addition.* When the plan's surface carries projected evidence,tell the
verifier so,without naming any source location: "Files under
`.nightshift-verifier-inputs/` are read-only projections of predeclared external
evidence,described in that directory's `MANIFEST.json`;they are not part of the
repository under verification. Cite them from your assigned arm only."


`release_handoff` (BUG-NS-KIT-163) projects exact assigned-contract semantic value
to both arms;absence stays absent. Prove declaration hash with R/AC/scope.
Withheld author-artifact names refuse preparation,never substitution changing
release semantics. Corpus identity/existence/tracking checks remain;no release grant.


### Suite-sample output identity and retained native evidence (BUG-NS-KIT-181)

`--suite unit` labels suite;argv follows `--`,e.g.
`--suite unit -- python -m pytest -q tests/unit`;never command-as-label.
Spec/arm/suite labels: ASCII1..64,initial alphanumeric then alphanumeric/underscore/
hyphen/dot;samples positive. Invalid labels/unusable sinks refuse before launch.

`--output-dir` preopens unique private `.suite-sample-*` spool there;otherwise
`<metrics-dir>/suite-sample` with live stdout. `raw.log` preserves exact native/
non-UTF-8 bytes. Before final names/summaries/timings,`native.jsonl` fsyncs actual
command/invocation/native exit. Missing identity stays unavailable;diagnostic
decoding never changes raw evidence.

Log/process-projection/summary failure is separate wrapper failure with surviving
spool paths/digests. Secondary metrics failure preserves native return: native0
storage/presentation failure→wrapper error74;known nonzero native exit unchanged.
If all authorized sinks fail,evidence unavailable;drain healthy child,no replay.
Recovered counts cannot supply exit. Keep original failed wrapper and recovered
native artifacts distinct.

Before suite dispatch,consume plan setup eligibility (ORCHESTRATOR.md § Verification environment setup,SPEC-NS-KIT-157). Setup is never a test sample.

Before implementation,instruction apply/coordinator checks trusted external inputs (SPEC-NS-KIT-175;SPEC-GUIDE.md § Required external input readiness). Exit0 is not eligibility: repair setup before a new run;never replace its receipt.

SPEC209 is advisory: throughput-report --delivery-sources joins declared receipts;
unknown populations stay unknown. Restoration/integration/projection/release differ.
Keep required gates/native proof;metrics-schema.md defines schema/optional study.

### Parent capture admission (SPEC-NS-KIT-281)

`runtime-captured` AC rewording cannot authorize out-of-surface evidence.
Preserve original AC text/approved clause partition;each AC needs its passing
independent remainder.

Nonempty `attested_evidence`: parent capture in
[run-5](run-5.md#parent-capture-procedure-spec-ns-kit-281) precedes completion.
Normal prepare-dispatch/handoff gets `--attestation-context <private-context.json>`;
preserve projection. Main reports/_wip context contains only `parent_root`/exact
`source_bindings`: absolute private `root`,relative `path`,applicable
`preflight_proof_sha256`. Coordinates,never approval.

Dispatch derives main approval/capture roots,reads real worker-done run/head/
time heartbeat and re-probes all three projection routes. Capture precedes both
completion/dispatch;late capture cannot fix ordering. Projectable sources refuse.
Retain private dispatch evidence outside arms for parent validation. Verifier gets
only public plan/clause appendix/sanitized arms;no captures/context/approvals/host paths.

### Optional standalone static guard (SPEC-NS-KIT-317)

`commands.prehandoff`: shared pre-dispatch guard on frozen clean candidate;
`commands.prehandoff_timeout_s`=1..300/default60. Absent off,empty invalid. Only
standalone tooling/source checks;hosted XCTest scans stay full-suite until a
consumer moves them. Never replace suites. Project reviews unsandboxed shell
wrappers;obvious native-suite/simulator commands refuse,no implicit launch.
Failure/timeout/setup/drift refuses `prehandoff_*`. Original exits/input-command
hashes/raw channels stay in private guard/dispatch/handoff evidence,withheld
from public plan. Exact valid receipts can reuse. Link later controller findings
to eligible guards privately as `finding_class: prehandoff_guard_miss`;PASS
never implies coverage.

### Shared suite selection (SPEC-NS-KIT-306)

Ordinary `prepare-dispatch`: parent committed-main config/approved scope plus
unioned no-renames diff→public `suite_selection`/`verification_lane`;fresh-main
shares selector with drift. Decision-only/no-acceptance inspection:
`python .nightshift/suite_lanes.py --baseline <base> --head <candidate> --spec-path <spec>`.
`commands.test`=full;named `commands.suites`=commands/input globs. Uncovered code/
malformed declaration/outside-plan change/unavailable diff→full;missing commands
refuses. `--no-suite`/`--suite-command` only widen;narrowing refuses before native
work. Copy selection/lane/exact commands to verdict. All lanes retain scope/
independent verifier/head execution/evidence/integrity/red-proof/fresh-main gates
and risk/sampling/confidence/repair;skips never pass. Hook derives code paths
from inputs only if code_paths unset;install warns unmatched inputs/explicit
code-path disagreement.

## Structural coverage before independent review (SPEC318)

Ordinary `handoff`/all `prepare-dispatch` routes require current candidate-bound
R/AC map before materialization. Missing IDs,blank/unknown/renamed checks,echo
intent,stale candidate/contract,duplicates,worker waivers refuse. Runnable
checks survive sanitized head unchanged. Parent
`--coverage-authorities <private-json>` references indexed original human methods;
exact candidate/accepted-contract/ID approvals stay outside worker/public packets.
Brief exposes neutral obligation/check IDs/structural-only marker,no intent/
conclusions/authority paths. Independently derive behavior/inspect linkage,
assertions/results;reject disconnected/tautological checks despite complete map.
No structural PASS or replacement of suites/sampling/risk-pair/attestation/
containment/receipts/independence/fresh-main/sole-owner lifecycle/integration.
Completion/resumed integration recheck original binding;replay cannot rewrite.

SPEC-NS-KIT-319: before native execution,independently inspect current contained
product source against every R/AC;conclusions/maps are not derivation. Use
`verification_report.py record-source-review` for completed candidate-bound findings,
separating execution requirements/uncertainty. Mismatches hold automatic suites
and use independent failed-AC/remediation;anchors alone cannot authorize FAIL,
and exposed failures need own native reproduction. Clearance grants no PASS or
command/sample reduction. Every `suite-sample` gets assigned neutral plan/hash
and completed source-review file/hash;restart rechecks clean arms/exact contract.
Keep records outside arms and native process receipts. No-suite ACs need substantive
source support;uncertainty is neither failure nor PASS.

### Exact static receipt reuse (SPEC-NS-KIT-317-001)
Reuse only same clean candidate and exact config/command/tracked tree,effective
environment/cwd/shell/observer source identity. Parent checks original private
native exit/diagnostic/raw bytes. Changed/malformed cache refreshes observation;
failed refresh refuses,retaining generations. `--prehandoff-receipt` selects
private prior guard/dispatch receipt for prepare-dispatch/handoff. Never replace
independent source review/native suite evidence. Tracked suite-selection telemetry
is no clean-reuse exemption;product/report/authoritative finding/test-status
ledger dirt refuses. Parent checks pinned inputs/channels;ordinary branch/merge
and fresh per-launch verifier-arm checks retain authority. Wrappers/external/
ignored inputs remain project policy,not shell sandbox protection.


### Trusted known-flaky qualification (SPEC-NS-KIT-300)

Parent-supplied IDs from trusted Git ref: follow `guides/known-flaky.md`.
Registration alone is no waiver: require normal execution,matching observed
messages and untouched registered paths. Only parent-qualified failures: no
investigation/rerun/re-baseline/fix of the test;never edit project register.
Unregistered failure/refused guard remains real. Preserve native exits/counts,
separate qualified decision/exact report block. No register: existing strict flow.
