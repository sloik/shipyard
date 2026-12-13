Load when: you ask "may I do X?", "is this spec ready?" or "which rule blocked me?", or you need to find where a Nightshift rule is written.
Covers: one row per rule family (digest, authoritative file and anchor, checking tool) and `board_ctl.py rules check <id>`, the read-only pre-flight over every machine-checkable rule.
Not here: the rule text itself (open the source), writing a spec (`/nightshift spec`), moving a status (`/nightshift board`), install soundness (`/nightshift validate`).
Requires: `.nightshift/board_ctl.py` and the kit's `validate_specs.py`, `scope_guard.py`, `spec_frontmatter.py`; python3 with PyYAML.

# Rules guide

Each digest below is a pointer, never a replacement: **when a digest and its source differ, the
source wins**, and the source is the file at the anchor in column 3. Paths are install-relative
(`.nightshift/...`); in the kit repository the same files sit under `canonical/`. This guide adds
no rule and changes none.

## 1. Where each rule lives

`Validator families` lists the `validate_specs.py` finding families (fnmatch globs over
`classify_finding_family`) that `rules check` reports under that row; `-` means none.

| Rule family | Digest | Authoritative source | Checked by | Validator families |
| --- | --- | --- | --- | --- |
| `draft-formats` | Raw amendment rows are one declared bare glob; LE forms use explicit action/outcome, covered-by or named owner step. Done history stays unchanged. | `SPEC-GUIDE.md#explicit-live-execution-forms-spec312` | `validate_specs.py` / `le_contract.py` | `live-item-format`, `scope-amendment-style` |
| `project-spec-rules` | Optional bounded JSON-only project rules add diagnostics; captures and built-in findings remain authoritative. | `SPEC-GUIDE.md#project-spec-rules` | `validate_specs.py`; file/directory/index, promotion and owned writers | `project-spec-rule*` |
| `spec-format` | Frontmatter parses, required fields and the current `template_version` are present, and `type:` is one value of the Spec Types registry (SPEC-GUIDE tables; `vocabulary-registry.yaml` carries the same set, a test pins it); an unregistered type is an error, except an audit warning on `done`, `superseded`, `retired` and `blocked` specs. A `superseded_by` pointer (SPEC-NS-KIT-352) must parse, sit on a `superseded` spec (or a `retired` NFR), and name a real, non-`closed` successor that is not the spec itself, a duplicate or a cycle; a new supersession needs one (or `closed`), and an open spec whose `after:` names a superseded spec gets a warning. Severity is the dependency matrix, with an error on a terminal spec only when the change sets its status or edits the pointer. | `SPEC-GUIDE.md#spec-types` | `validate_specs.py`; `rules check` (`spec-format/type`, the same registry loader; the validator's `unregistered-type` finding is shown there, not twice) | `missing-*`, `invalid-status-value`, `legacy-planning-status`, `attachments-*`, `followup-shape`, `*template-token`, `path-traversal-token`, `absolute-path-leak`, `block-reason-as-title`, `transfer-refusal-shape`, `known-limitations-shape`, `done-spec-unchecked-checkbox`, `unregistered-type`, `unclassified-finding`, `spec-id-*`, `registry-code-invalid`, `staged-configuration-invalid`, `deploy-environment`, `board-column-defaults`, `resolved-blocker-field-residual`, `artifact-*`, `untracked-*`, `ac-literal-pin*`, `superseded-by-missing`, `superseded-by-wrong-status`, `superseded-by-unknown-target`, `superseded-by-self`, `superseded-by-duplicate`, `superseded-by-cycle`, `superseded-by-closed-target`, `superseded-by-unresolved-project`, `superseded-by-dangling-chain`, `superseded-by-malformed`, `superseded-by-replacement-mismatch`, `after-names-superseded` |
| `state-rationale` | A new spec carries a `## State rationale` fenced YAML block whose status, reason, `reconsider_when` and record agree with its stored status. | `SPEC-GUIDE.md#state-rationale-why-a-spec-has-its-current-status-spec-357` | `validate_specs.py` | `state_rationale_*` |
| `lifecycle` | Status moves only along `lifecycle.LIFECYCLE_TRANSITIONS`; a judgment transition needs a reason; draft/planned to ready is refused while a `promotion_gap` is unresolved; `after:` and `requires_specs` must name real specs (the validator reports an unknown id: error on planned/ready/in_progress, WARNING on draft or a closed spec); promotion also needs `lifecycle.intrinsic_readiness` PASS, or REVIEW with `--readiness-reviewed <rationale>`. A project `spec_metadata` policy (SPEC-419) is part of that readiness: a missing, malformed or disallowed `version:` is an error on planned/ready/in_progress and a WARNING on a draft or closed spec. A `blocked` spec's `blocker_evidence` must name an existing evidence file (warning `blocker_evidence_unresolved`, BUG-NS-KIT-142). | `SPEC-GUIDE.md#draft-promotion-gaps-spec-210` | `rules check` (`lifecycle/promotion` via `promotion_transition_error` and `spec_promotion.readiness_refusal`, `lifecycle/dependencies`); `board_ctl.py transition` | `promotion-gap-*`, `status-sync-mismatch`, `unknown-dependency`, `spec-metadata-*`, `blocker-evidence-unresolved` |
| `attestation-contract` | Parent-attested clauses require the exact indexed owner approval; classification preserves the original refusal. | `SPEC-GUIDE.md#parent-attested-clauses-spec-ns-kit-281` | `validate_specs.py` | `attestation-approval-mismatch` |
| `known-flaky` | Trusted known-flaky qualification retains its original contract errors and warnings; registration alone grants no waiver. | `SPEC-GUIDE.md#trusted-known-flaky-qualification-spec-ns-kit-300` | `validate_specs.py` | `known-flaky` |
| `state-change-readback` | New state-changing AC wording names persisted readback after restart/reload; the lint stays advisory. | `SPEC-GUIDE.md#phase-4-acceptance-criteria` | `validate_specs.py` / `ac_review.py` | `state-change-readback` |
| `scope` | `scope.write` globs bound where the run may write; kit evidence paths are implicit; scope is read from `main`; `deny` wins. | `SPEC-GUIDE.md#write-scope` | `scope_guard.py check` through `rules check --diff` (`scope/diff`); the write-scope hooks at write time; `validate_specs.py` for the declaration's shape | - |
| `release-handoff` | A spec declares `release_handoff` as `required` or `exempt` with a reason; `required` needs a valid `release_plan` before Ready and a valid artifact in `release-handoffs/` for completion. | `ORCHESTRATOR.md#versioned-release-handoff-spec-189` | `validate_specs.py`, only where `release-manifest.json` sits next to it (kit repository); `skip` in an install | `release-handoff-*`, `*release*handoff*`, `release-plan-*` |
| `nfr` | Every active NFR that matches the spec is bound in `nfrs:` or waived in `nfr_waivers:`. | `SPEC-GUIDE.md#creating-an-nfr-spec` | `validate_specs.py`; `audit_nfr.py --check-all` | `nfr-*`, `scope-tags-shape` |
| `formal-coherence` | NFR-NS-KIT-266 I6 reference. | `references/formal-coherence-reference.md#i6-keep-invariants-coherent-across-models-added-2026-11-02` | `validate_specs.py` | `formal-coherence` |
| `real-use-evidence` | A feature declares `real_use_evidence`; a `required_before_done` spec needs every ticked Live Execution item to cite exactly one evidence file (paragraph "Real-use evidence (SPEC-238)" at the top of the guide). | `SPEC-GUIDE.md#interactive-spec-creation-guide` | `validate_specs.py` | `real-use-evidence`, `real-use-evidence-*`, `live-item-evidence-*` |
| `amendments` | A changed acceptance criterion needs an `## AC Amendments` row; widened scope needs a `## Scope Amendments` row; approvers and dates follow the tables. | `SPEC-GUIDE.md#ac-amendments` | `validate_specs.py` (`ac_amendment_undocumented`, scope amendment rows); `scope_guard.py` | `ac-amendment-*`, `scope-amendment-path-invalid`, `scope-amendment-unmatched` |
| `commit-hooks` | A commit subject is `[SPEC-ID] type: subject` (merges and reverts exempt); the secret/PII scan and the write-scope guard run at commit. | `GIT.md#commit-format` | `hooks/commit-msg` and `hooks/pre-commit` when you commit; not machine-checked by `rules check` | - |
| `merge` | The coordinator alone merges, one candidate at a time; `main` is re-validated after each merge and must stay green. | `GIT.md#merge-and-post-merge-validation` | not machine-checked | - |
| `no-test-loosening` | A test is never disabled, skipped or narrowed to go green; a criterion changes only through an AC Amendments row with an independent review. | `SPEC-GUIDE.md#ac-amendments` | not machine-checked (only the amendment row is, under `amendments`) | - |
| `worktree-isolation` | Concurrent workers each own one worktree and branch, never edit the shared checkout and never merge. | `GIT.md#branches-and-worktrees` | `hooks/protect-primary-branch.sh` and the write-scope hooks at write time; not machine-checked by `rules check` | - |

## 2. `board_ctl.py rules check <id> [--diff <rev-range>] [--main BRANCH] [--json]`

`python3 .nightshift/board_ctl.py rules check SPEC-ID` runs every machine-checkable rule above
against one spec and prints one line per check: `rule | pass/fail/skip | reason | source`.
`--specs-dir` and `--project` aim it at another spec set. Exit 0 when nothing failed, 5 when
any line is `fail`, 1 when the spec id is unknown.

| Line | What runs | `skip` when |
| --- | --- | --- |
| `spec-format`, `state-rationale`, `scope`, `release-handoff`, `nfr`, `real-use-evidence`, `amendments`, `attestation-contract`, `known-flaky`, `state-change-readback` | `validate_specs.py` on that file; each finding goes to the row its family or text names. A `WARNING:` makes the line `pass` with a count. | `release-handoff` only: no `release-manifest.json` next to the kit |
| `spec-format/type` | the `type:` value against the Spec Types tables of `SPEC-GUIDE.md` | `SPEC-GUIDE.md` is not installed |
| `lifecycle/dependencies` | `after:` and `requires_specs` resolved exactly, with each target's status in the reason | never |
| `lifecycle/start_prerequisites` | shared `dependency_registry.start_gate`: every `requires_specs` target must be `done`, at any worker limit; a waiting Ready spec is "not startable", not malformed. Registry: explicit selection, beside specs, kit nested layout, then the same install-relative main-worktree paths. No override flag: edit/remove the entry in a committed spec change. | `not_applicable` unless ready/in_progress |
| `lifecycle/promotion` | `spec_frontmatter.promotion_transition_error(spec, "ready")` and `spec_promotion.readiness_refusal` called directly | the effective status is not draft or planned |
| `scope/diff` | `git diff --name-only <rev-range>` classified by `scope_guard.py check --spec ID`, scope read from `--main` (default `main`) | no `--diff` |

- **Read-only.** It never constructs `StatusStore`; the effective status comes from the same
  read-only store reader as `list` and `show`. It writes nothing to the working tree, the index,
  bytecode or the store file; subprocesses run with `-B` and `GIT_OPTIONAL_LOCKS=0`. The one
  trace is SQLite's: a read-only open of the WAL store may create empty `-wal` and `-shm`
  files beside it (no store content, the store's bytes are unchanged).
- **Scope comes from `main`.** `--diff` judges paths against the `scope:` committed on the
  `--main` branch, never the working copy; a spec not yet committed there gets the project-root
  default, which allows every path.
- **It is a pre-flight, not the gate.** `lifecycle/promotion` mirrors what `spec_promotion.py`
  checks first; the real promotion can still be refused by a later gate. `skip` is not `pass`:
  read the reason.
- **Known gaps.** `rules check`'s dependency line resolves an unqualified `after:` id through the
  registry as well as locally, where the validator looks only in the specs directory.
  The kit that runs the command decides the handoff check: `--specs-dir` or `--project` aimed at
  another project's specs is checked against the running kit's `release-handoffs/`. A new `validate_specs.py` finding family must
  get a row here (`tests/test_board_ctl_rules.py` fails until it has one).

### AC literal pins (SPEC-NS-KIT-320)

The spec-format row includes ac-literal-pin, ac-literal-pin-allow-invalid and
ac-literal-pin-allowed, from the same shared AC-only classifier used by file,
staged, promotion, readiness and parent status/admission paths. See
[SPEC-GUIDE: literal inventory pins](../SPEC-GUIDE.md#literal-inventory-pins-spec-ns-kit-320).
Draft is advisory; new/changed planned/ready/in-progress ACs refuse. Promotion
is strict before persistence. Exact unchanged baseline ACs and historical Done
retain warnings rather than rewritten evidence. An allowance is local to its
AC declaration line and must explain a fixed contract; accepted allowances are
reported. No arbitrary semantic evaluation, external inventory query or count
updating occurs, and this lint cannot grant lifecycle or verifier authority.

## Draft formats and mid-run gate recovery (SPEC312)

Scope Amendments authorize a widening; matching `scope.write` performs it and
`scope.deny` removals need their own declared deny row. Use one bare glob per
authored row: no backticks, lists or whitespace. BUG304 runtime normalization
still accepts one optional code-span pair; normalization/matching parity and the
stricter raw-style diagnostic are deliberately different. Dates, human approval,
deny precedence and overlap containment remain required.

For `required_before_done`, each current LE item declares `action: <performable
action>; outcome: <observable outcome>`, `covered-by <named checks>` (or
`(covered-by: <named checks>)`), or `owner step: <named actor>`. These are bounded
forms, not proof or automatic ticks. Draft invalid forms warn; Planned/Ready
promotion refuses before writes; actual unchanged active baselines retain
adoption treatment and historical Done gets no new format judgment. Bold and
unbold LE IDs, continuations and unchecked items share one parser; duplicates
and malformed items refuse. Existing original evidence/attestation/project-prove
requirements still apply to checked items.

During an active admitted run, only kit-exempt paths may be committed on main.
Cause: other main changes move the immutable comparison surface. The actual
handoff reason is `managed_path_moved`; fix: retain the original candidate/run
and receipts, then let the owner close the original attempt through existing
normal persistence before a separately authorized fresh admission when needed.
Never silently move its baseline or reset its retry allowance.

Amend the running spec on main; do not merge or fast-forward main into the worker
branch to absorb it. Cause: worker spec scope differs from the admitted baseline
or an out-of-scope path appears. Check6 emits `SCOPE-CHECK: violated`, wrapped by
handoff reason `scope_gate` with detail `violated`. Fix: preserve the held original
run and diagnose with `git merge-base main <branch>` only. That command never
rewrites an admitted base, receipt, verified head or retry budget. Use an
owner-controlled fresh admission after normal closure, or the exact reconciliation
route below when eligible; never manufacture a new run to evade a held retry.

For AC-tick versus amendment conflicts, SPEC172/GIT.md equivalent self-spec
reconciliation is supported only after the ordinary held conflict, for that
assigned self-spec and the one existing retry. Original parent approval and
accepted independent projection must bind the original base/main/candidate/run,
receipt and complete normalized contract/amendment hashes. Only R/AC checkbox
markers normalize; LE, prose, scope and amendments remain significant. The
original candidate blob is the only resolution; verify the reproducible whole
tree and two parents, then run actual configured fresh-main validation. Other
conflicts stay held for owner-controlled recovery. No approval, evidence,
independence, overlap or sole-owner lifecycle rule is waived.

Cause: an LE item is still unchecked on the exact candidate/current LE contract.
The same completeness helper now refuses before integration and at terminal
close, naming the LE ID; the diagnostic family remains
`real-use-evidence-live-execution-incomplete`. Fix: perform the declared step and
retain genuine original evidence, or obtain the existing explicit owner
evidence-method authority, then use normal candidate verification again. A
covered-by or owner-step label never bypasses this check. Completed review may
precede LE completion, but integration cannot. Existing recovery remains for
unsupported paths; no early check grants Done.


### Bounded project rule files (SPEC-NS-KIT-321)

See [Project spec rules](../SPEC-GUIDE.md#project-spec-rules) for the closed JSON
schema, exact typed conditions, fixed caps, captured index/source identity and
consumer-retirement equivalence requirements. Absent/null is disabled. Local
rule findings append to canonical checks and grant no waiver or lifecycle power.

## Closed work (SPEC-NS-KIT-301-001)

`in_progress` first reaches `blocked`. Every close is a judgment with reason and
`closure: {kind, blocker, why}`: kind is constraint or decision; blocker/why
are non-empty strings. Store, transition artifact and State rationale retain
it; list/detail/panel show the durable note even after a raw ready edit.
The closed column has its own colour and defaults to hidden.
Decision is final. Constraint → planned needs reason, reconsider_when and
non-empty `lift_evidence` reference (not a verified fact).
Closed never runs or satisfies after; DAG/admission name dependency ID and kind.
`settled_non_delivering_statuses()` covers closed/superseded;
`terminal_statuses()` means no outgoing edge, excluding closed.
`board_ctl.py transition <ID> closed --reason R --closure-kind constraint|decision
--blocker B --why W` uses board/store. Reopen with `planned --reason R
--lift-evidence REF --reconsider-when W`.

## Parent contracts and direct-child progress

A spec with the existing non-executable `type: main` classification is shown
as **Parent contract** on its card and in detail. Its own status still describes
the whole contract. **Children: D/T Done** counts all unique direct child specs
whose `parent:` names it, including children hidden by board filters; it excludes
grandchildren and is neither product completion nor an effort percentage.
Detail lists the effective-status breakdown, direct-child links and the exact
parent reference. Links work with the existing keyboard and back navigation.
Missing parents are unavailable; main contracts with no children show zero.
Runnable features with children keep their existing type and execution rules.
Live boards and static snapshots share this meaning. Rendering or navigation
grants no lifecycle transition or execution authority. Main-contract copied
prompt labels describe child work; their underlying commands remain unchanged.
