Load when: you run `/nightshift run` or `/nightshift kickoff` and have reached the steps listed under Covers.
Covers: part 3 of 8 of the run procedure: Step 5: Launch agent; Step 5b: Enforced liveness loop (monitor the background run); Watchdog cleanup assertion (SPEC-226); Durable pre-fix red proofs (SPEC-279); within: Worktree path and project-ownership gate; Branch-name active-spec resolution (SPEC-301); Subagent coverage (SPEC-300-004 R7); Capture the `agentId` from this launch result; Immediate launch-failure branch (before the heartbeat watchdog); Wake source 1 — completion notification; Wake source 2 — liveness watchdog (the hang case); This is still wake source 2, not a third one.
Not here: spec authoring (`/nightshift spec`), recovery of a blocked spec (`unblock.md`); the run's pinned executable blocks are in `pinned-briefs.md`, `pinned-checks.md` and `pinned-validator.md`.
Requires: a ready spec in an installed project; read the parts in order: `run.md`, `run-2.md`, `run-3.md`, `run-4.md`, `run-5.md`, `run-6.md`, `run-7.md`, `run-8.md`.

# Run guide, part 3 of 8

## Before any worker brief (SPEC-NS-KIT-310)

Use [shared kickoff preflights](kickoff.md#shared-kickoff-preflights-and-owner-status-spec-ns-kit-310)
before mutations: registered main must have no tracked/staged changes;
write-scope/touches overlap always refuses; --allow-overlap is diagnostic only.
Check unselected active peers; absent/coarse touches with peers refuse.
After verified worktree creation, use `kickoff_preflight.py permissions` and retain
the copied/absent/refused record. Refused stops before Agent; absent warns. Put
that result in the seeded shared heartbeat and the brief. Read the board status
back after the in_progress transition and record its actual seen value.
Before an approval-expected call and after a denied call, the worker publishes
waiting_on: owner_approval, waiting_command and waiting_since in that heartbeat.
During long waits post `nightshift.py status --spec <ID> --alarm-after 20` on the
same monitoring cadence; owner approval waits have their own blocker and age.


### Step 5: Launch agent

> **Precondition — verify before calling Agent():** for `commit-backed`, run
> `git log --oneline -1` and confirm the latest commit is `chore: mark {spec-id}
> in_progress`. For `private-local`, confirm the matching durable `in_progress`
> event/run ID and unchanged HEAD/index. If the selected proof is absent, return
> to Step 2. Do not proceed.

**Worktree path and project-ownership gate:** harness-managed `isolation: "worktree"`
is preferred. If the platform requires the parent to create a worktree manually, obtain
its path from the target project's installed resolver—never construct a sibling path
such as `<project>-nightshift-*` and never put it below the synchronized checkout:

```bash
WT=$(python3 <main-repo-abs>/.nightshift/worktree_paths.py plan \
  --repo <main-repo-abs> --spec {spec-id})
git -C <main-repo-abs> worktree add -b nightshift/{spec-id}-<run-id> "$WT"
python3 <main-repo-abs>/.nightshift/worktree_paths.py verify \
  --repo <main-repo-abs> --worktree "$WT"
python3 <main-repo-abs>/.nightshift/worktree_local_config.py copy \
  --repo <main-repo-abs> --worktree "$WT"
```

The verify command is a hard gate before launch, merge, or cleanup: it proves the
worktree shares the intended project's Git common directory. A path/ownership failure
stops the run; do not fall back to a Dropbox sibling. After a successful merge, remove
the worktree and branch immediately as required by Step 6.

**Branch-name active-spec resolution (SPEC-301):** only manual `git worktree add -b ...`
produces `nightshift/{spec-id}-<run-id>`. Harness `isolation: "worktree"` assigns its
own name (observed `worktree-agent-<hex>`); `scope_guard.py`'s `active_spec()` cannot
infer a spec from that hex. Every worker brief's Step4e must require inline
`NIGHTSHIFT_ACTIVE_SPEC={spec-id}` on every `git commit`; branch parsing alone
cannot enforce harness workers' `scope.write`.

**Subagent coverage (SPEC-300-004 R7):** `<project>/.claude/settings.json` installs
the project-level PreToolUse write-scope hook for every harness worktree worker
call, even if its worktree lacks settings. Harnesses ignoring project settings
or projects without installation retain the git pre-commit (SPEC-300-003) and
evidence gates (SPEC-300-002); the hook is the earliest layer, not the only one.

**Known, accepted gap — `NIGHTSHIFT_ACTIVE_SPEC` does not reach the
`PreToolUse` hook for a harness-launched worker (SPEC-300-004-001):** the checked
Agent schema exposes only `description`, `isolation`, `mode`, `model`, `name`,
`prompt`, `subagent_type`, and `team_name`: no environment/session-value parameter.
SPEC-301 empirically confirmed each Bash call gets a fresh shell, so `export`
cannot persist. A harness `worktree-agent-<hex>` branch also carries no spec ID.
Thus `scope_guard.py`'s `active_spec()` has neither input in real harness kickoffs:
`no_active_spec` allows, leaving spec-scoped `write`/`deny`/`read` unenforced by
PreToolUse. This is a confirmed coverage gap, not an open question or false-deny
risk (R4 resolution failures fall open). Universal spec-home and malformed-target
guards still fire. Git pre-commit scope enforcement (SPEC-300-003) remains effective
through inline `NIGHTSHIFT_ACTIVE_SPEC={spec-id}` on each commit subprocess, as does
the parent's evidence gate (SPEC-300-002). No harness-layer fix is available today
(SPEC-300-004-001 R1/R3); retain this explicit accepted limitation.

In `private-local`, after this verification and before launch, invoke
`project_private_state` with an explicit allowlist containing only the selected
spec, installed runtime/protocol, project configuration, and required knowledge.
The destination must remain ignored. Before merge, call `return_private_evidence`
with only report, metrics, verification artifacts, and heartbeat paths declared by
the run contract, then run `privacy-check --base-ref <main-ref>` on the worker.
Any tracked/staged/diff private path refuses integration and preserves the worktree.

Before launch, substitute absolute `<main-repo-abs>/.nightshift/reports/_wip/orchestrator-progress-{spec-id}.md`
for `{progress_file_abs}`. Create `_wip/` if absent and seed an ISO-8601 timestamp
plus `heartbeat_state: parent-seeded` now: start the launch staleness clock and
distinguish never-started from later-stalled heartbeats. Parent and run agent
must use this exact shared absolute path in Step5b.

Launch **in the background** (`run_in_background: true`): foreground blocks the
parent and prevents Step5b monitoring; background preserves parent control.

```
Agent({
  description: "nightshift run {spec-id}",
  prompt: <scaffolded brief>,        // with {progress_file_abs} substituted
  isolation: "worktree",
  mode: "bypassPermissions",
  run_in_background: true,           // REQUIRED — see note above
})
```

**Capture the `agentId` from this launch result** for Step5b `TaskStop` on a hang.
Display "Agent launched in background. Monitoring `{spec-id}`..." and enter Step5b
immediately. The harness's completion notification is wake source1 and supplies
the run's `<branch>`/`<path>`.

**Immediate launch-failure branch (before the heartbeat watchdog):** Rejected
launch or harness/launch error before shared `heartbeat_state: worker-started`
is `launch_failure`. Preserve timestamp, sanitized error, launch result and
heartbeat state in parent progress/report; never wait 20 minutes for watchdog.

Permit **exactly one** focused retry only for a retryable error needing no human
input or unsafe action. Reuse spec/run ID/parent claim/isolation policy; narrow
the brief to the launch blocker, required context and one deterministic check.
Record `launch_retry: 1` before dispatch. Workers still cannot change lifecycle
or merge.

If the first error is ineligible (credentials, policy approval, destructive or
unsafe action, ambiguity, or external input), or if that one retry is rejected
or completes before `worker-started` with another launch/harness error, stop
launching workers. Use the existing controller-backed blocked-resolution path,
with `blocker_class: launch_failure`, the preserved evidence, and the controller
produced next safe action. This is terminal `blocked`, not a stale heartbeat and
not an extra retry. If the focused retry starts successfully, continue through
the ordinary Step 5b liveness and Step 6 evidence gates, retaining the initial
launch failure in the final report.

### Step 5b: Enforced liveness loop (monitor the background run)

The parent **MUST** actively monitor the background run; this step is mandatory.
It never takes over implementation: on a confirmed hang it stops and escalates.

Exactly two things wake the parent. Handle each:

**Wake source 1 — completion notification.** When the background run agent finishes,
the harness surfaces a background-task completion notification to the parent. If
it carries a launch/harness error and the heartbeat never reached
`worker-started`, handle the immediate launch-failure branch in Step 5 first;
otherwise → go to Step 6 (post-run resolution).

**Wake source 2 — liveness watchdog (the hang case).** A hung run sends no
completion notification. Watch the SHARED heartbeat on a wall-clock timer,
not the run's unreadable isolated worktree:

`<main-repo-abs>/.nightshift/reports/_wip/orchestrator-progress-{spec-id}.md`

Immediately after launching (Step 5), arm a liveness watchdog with the **`Monitor`**
tool — a poll loop that exits, and thereby notifies the parent, on exactly one of
two conditions: the heartbeat reached a **terminal `heartbeat_state`** (`worker-done`
or `worker-blocked` — the run ended, this is `TERMINAL`, not a stall), or it has not
been touched for the stall threshold (1200s = 20 min — this is `STALL`). Do **not**
use `ScheduleWakeup` (it is `/loop`-only), and do **not** chain `sleep` commands
(long leading sleeps are blocked):

```bash
# Monitor watchdog — wakes the parent on EITHER a terminal heartbeat_state (the run
# ended cleanly) OR a heartbeat stale > 1200s (20 min).
# Terminal is checked FIRST and this ordering is load-bearing: a finished run's
# heartbeat is ALSO stale, so a staleness-first loop reports a false STALL on every
# completed run. Only line 1 is read — a terminal word elsewhere in the file must not
# disarm the watchdog on a genuinely hung run.
HB="<main-repo-abs>/.nightshift/reports/_wip/orchestrator-progress-{spec-id}.md"
TERMINAL_RE='^heartbeat_state:[[:space:]]*(worker-done|worker-blocked)([[:space:]]|$)'
while :; do
  if [ -f "$HB" ] && sed -n '1p' "$HB" | grep -Eq "$TERMINAL_RE"; then
    echo "TERMINAL: heartbeat for {spec-id} reached $(sed -n '1p' "$HB")"
    break
  fi
  if [ -f "$HB" ] && [ $(( $(date +%s) - $(stat -f %m "$HB") )) -gt 1200 ]; then
    echo "STALL: heartbeat for {spec-id} not advanced in >1200s"
    break
  fi
  sleep 60
done
```

(macOS: `stat -f %m`; Linux: `stat -c %Y`. The 60s inner poll is the watch's own
loop, not a leading sleep — the parent is not blocked while it runs.) **Capture the
watchdog's task ID when you arm it** — immediately record it as
`watchdog_task_id: <id>` in the parent progress state beside the run ID, claim,
and heartbeat reference. The parent needs that exact ID to `TaskStop` the watchdog
after the run resolves; a description or a later task-name search is not a substitute.

**This is still wake source 2, not a third one.** The watchdog wakes the parent once
and the parent routes on the message it printed: `TERMINAL` → go to Step 6
(post-run resolution) exactly as a completion notification would, recording the
terminal state read from line 1 and, before anything else, `worker_done_head: $(git rev-parse <branch>)`
in the parent progress artifact (pass it as `prepare-dispatch --head`; if the heartbeat carries
`head: <sha>`, `python3 .nightshift/verification_report.py merge-gate --heartbeat <HB> --branch <branch>`
printing `MERGE-GATE: stale_head` means the branch moved: do not dispatch the verifier); `STALL` → enter the escalation ladder below.
A `TERMINAL` wake never enters the ladder and is never recorded as a stall.

**Staleness escalation ladder** — when the watchdog fires `STALL`:

1. **First stall → classify, then grace.** Read the heartbeat's state marker.
   `heartbeat_state: parent-seeded` (or no `worker-started` marker) means
   **heartbeat never started**; `heartbeat_state: worker-started` means the
   heartbeat **stalled after start**. Record that exact classification, then
   re-arm the watchdog for ONE more interval. The run may be in one long step
   (large build, a slow model call), so do not escalate yet.
2. **Second consecutive stall (heartbeat still unchanged after the grace interval)
   → declare the run hung.** Do **not** try to "ping" the run agent — background
   subagents are not reliably pingable mid-run. Instead:
   - Stop the background run agent with `TaskStop`.
   - Mark the spec `blocked` on main via the failure-persistence helper (Step 6),
     reason e.g. `"kickoff run hung — heartbeat stale >40 min, no forward progress"`.
   - Append a `HANG` line to the heartbeat file for the post-mortem.
   - Cortex breadcrumb: `"Spec {spec-id} hung during kickoff run — stopped after stale heartbeat"`.
   - Leave the worktree in place for inspection. Tell the user what stalled (last
     recorded phase / action / commit SHA from the heartbeat) and the worktree path.

Until either wake source fires, remain idle: no direct run-agent polling or
implementation. Only watchdog and completion notification wake the parent.

### Watchdog cleanup assertion (SPEC-226)

Every terminal path — successful `done`, evidence-gate `blocked`, confirmed hung
run, and immediate launch failure (including its exhausted retry) — executes this
same parent-owned cleanup assertion before the parent becomes idle. The worker never
discharges it. The parent records the exact `watchdog_task_id`, asks the harness to
`TaskStop` that ID when it is armed, then enumerates the parent's running background
tasks and compares their IDs to the recorded ID.

Record one controlled result in both the parent progress artifact and final run
report:

| `watchdog_cleanup` | Meaning | Required action |
|---|---|---|
| `checked-clean` | The recorded watchdog ID is absent from the task listing after stop. | Continue terminal resolution. |
| `check-failed` | The recorded watchdog ID is still running, or `TaskStop` failed. | Report the failure; do not silently swallow it. Treat the terminal resolution as blocked/evidence-gap until it is resolved. |
| `check-not-run` | The harness has no task-listing capability, no watchdog was armed, or the parent could not perform the assertion. | Record the reason and whether human action is needed; this is graceful degradation, never a fabricated clean result. |

A terminal heartbeat does not prove watchdog cleanup; explicit stop and the
assertion are both required. A leaked task is a protocol defect: include its ID
in `check-failed` evidence. Before any `done`/`blocked` lifecycle commit, terminal
evidence must include cleanup result and task ID (or documented `check-not-run`
reason). Use exactly the three names above; missing is not clean.

> **Platform note.** The above is the Claude path (`Agent run_in_background` + a
> `Monitor` watchdog). On Codex, use its background-execution plus a wall-clock
> watch equivalent. If a platform offers neither background launch nor a wall-clock
> watch, this flow degrades to instruction-only: launch foreground and accept that
> a hung run will block the parent — state that limitation to the user before
> proceeding rather than pretending the run is monitored.

### Durable pre-fix red proofs (SPEC-279)

If an AC requires pre-fix regression failure, prose is insufficient. The observing
run commits a project-local artifact binding baseline revision, exact test-file
bytes and actually failing pytest node IDs:

```bash
python3 .nightshift/red_proof.py record \
  --root "$PROJECT_ROOT" \
  --artifact "$PROJECT_ROOT/.nightshift/red-proofs/{SPEC_ID}.json" \
  --spec-id "{SPEC_ID}" --baseline-revision "{RED_BASELINE}" \
  --test-file "{REPOSITORY_RELATIVE_TEST_FILE}" \
  --failing-test "{EXACT_FAILING_NODE_ID}" [...]
```

Use only observed red failures, inspect the JSON and commit before `work.completed`.
The artifact belongs to project history; same-spec reports may summarize but never
replace it. Never store it under `reports/`, withheld from the independent verifier.

When a later post-fix or integration run relies on that proof, the run agent
mechanically re-asserts it and commits the structured result before returning:

```bash
python3 .nightshift/red_proof.py reassert \
  --root "$PROJECT_ROOT" \
  --artifact "$PROJECT_ROOT/.nightshift/red-proofs/{SPEC_ID}.json" \
  --result "$PROJECT_ROOT/.nightshift/red-proofs/{SPEC_ID}-reassertion.json"
```

`reasserted` proves only byte identity with the committed test file, hence
`evidence_mode: inherited_committed_artifact` and `red_execution_performed: false`,
never newly observed red. Do not revert/reconstruct pre-fix code. Missing/changed
tests return successful evidence status `not_re_derivable` plus reason, not stale
pass or controller crash. Parent verifies artifact/result committed and verifier-readable
before dispatch.


### Opt-in verification economics at parent boundaries (SPEC-NS-KIT-298)

Before preparation or any sample, follow the full mandatory
[task-lineage admission contract](pinned-baselines.md#opt-in-verification-economics-at-parent-boundaries-spec-ns-kit-298).

Before any command that may prompt, declare `waiting_on: owner_approval`,
`waiting_command` and `waiting_since` in the heartbeat; remove these fields
when you resume. Read [worker local config and owner approval waits](worker-local-config.md).

### Validator rationale

These explanatory comments accompany the unchanged executable validator in
`pinned-validator.md`; its inline trust and read-only safety rules remain there.

```text
# [spec-file] also gates the AC-ID coverage check (below); [surface-repo] --
# the standalone verifier surface containing `verifier-baseline`/`verifier-head`
# -- additionally gates full scope.out_of_scope/.amended recomputation
# (SPEC-300-002 R6) and requires [spec-file] to be supplied too.
# SPEC-413: scope/amendments come from committed main ([main-root], branch
# defaults to main); only legacy standalone calls fall back to [spec-file].
    # Scope the AC-ID scan to the "## Acceptance Criteria" section only. A
    # whole-file scan false-positives on prose that mentions another spec's
    # AC (e.g. a child spec discussing its parent's "AC6") as if it were an
    # uncovered AC of the spec under verification. Falls back to whole-file
    # if the heading isn't found, so specs without this exact heading still
    # get a check rather than none.
    # BUG-024: `fixed` (baseline_all - head_any) requires a 100%-baseline-failure
    # precondition a genuinely intermittent flake almost never satisfies. `fixed`
    # and `flake_resolved` partition baseline_any - head_any ("failed at least
    # once in baseline, never in head") by whether the baseline failure was
    # total (`fixed`) or partial (`flake_resolved`) -- disjoint by construction,
    # since baseline_all and (baseline_any - baseline_all) already partition
    # baseline_any. flaky_observed's second term is narrowed to intersect with
    # head_any so a partial baseline flake that stops reproducing at head moves
    # to flake_resolved instead of staying silently absorbed in flaky_observed;
    # it stays disjoint from (head_any - head_all) since flake_resolved requires
    # head_any empty for that name while (head_any - head_all) requires it
    # present in head_any.
```

### Original sub-verification quotation rationale

boolean `.spec_defect`. Whenever this contract or the JSON example below it
needs quoting into a sub-verification brief, copy the canonical block
verbatim — do not paraphrase field names, the status/verdict enums, or key
ordering from memory (BUG-024 R6): reconstructing it from memory has
independently drifted on `acs` vs `acceptance_criteria`, the `unverifiable`
status enum, per-sample count shape, and `git_footprint` key ordering.

## Private capture after launch (SPEC255)

Immediately after obtaining the actual agentId, record the worker pointer with
`harness_sessions.py record --role worker --spec-id <ID> --native-agent-id <agentId>`
and the observed parent identity. Repeat for verifier, ac_review, unblock and
research launches with their actual role. Add first-action `record --self` with
the assigned spec/role to every worker brief. Missing identity skips capture;
never infer it from a branch, run ID or current card. See [private session lineage](harness-sessions.md).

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
