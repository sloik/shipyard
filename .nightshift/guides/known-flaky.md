Load when: validating or applying an owner-approved known-flaky registration.
Covers: exact registration, attribution and bounded verification policy.
Not here: blanket skips, new failure enrollment or release acceptance.
Requires: known_flaky.py and the project-owned register with its human authorization.

# Project-owned known-flaky registrations

The owner may commit `.nightshift/known-flaky.yaml` in the project. The kit never
creates, installs, syncs or overwrites this file. Workers and verifiers cannot
edit it, including through a broad spec scope. Removing an entry needs no new
authorization. Adding or changing one needs its complete human authorization.

```yaml
schema_version: 1
entries:
  - test_id: tests.test_network::test_timeout
    symptom_pattern: 'known upstream timeout'
    evidence: reports/recorded-timeout.txt
    fix_spec: awaiting
    added: '2026-11-07'
    paths: ['src/network/**', 'tests/test_network.py']
    owner_authorization:
      by: human:project-owner
      date: '2026-11-07'
      reference: specs/approved-network-exception.md
```

The root and each entry accept exactly the fields shown. `entries: []` is valid.
IDs are exact native test identities, never globs. The symptom is a valid regex;
paths are nonempty project-relative globs. `*`/`?` and bracket classes match
within one path component; `**` matches zero or more components. Literal
directories protect their descendants. Evidence is a nonempty recorded path
or ID. The fix is a spec ID or `awaiting`; a Done fix emits a warning. The human
reference must resolve to one tracked file or one unambiguous spec/document ID
in the selected Git epoch. Dates use ISO dates. Unknown/missing keys, duplicate
IDs or YAML fields, invalid types/dates/regex and unresolved references refuse
validation. Future schema versions do not confer a waiver.

Validate an owner edit with `python3 .nightshift/known_flaky.py validate --repo .`.
The hook validates the staged register and its staged reference files; canonical
spec validation checks the actual project edit. Those edit validators do not
supply waiver authority. `--ref <commit>` inspects committed schema only.

The verifier reads only the committed `verifier-baseline` selected in its private
dispatch plan. Settlement re-reads the exact current-main commit. Worktree files,
candidate registers and environment register selectors are inert. Every waiver
requires an untouched registered path set, actual matching failure text, normal
nonempty execution and consistent counts. Crashes, timeouts, launch/summary gaps,
skips, removed/renamed tests and all non-test commands retain strict behavior.
Any unregistered failure blocks. Registration alone never authorizes ignoring a
failure or changing a baseline.

Qualified IDs are removed before classification and sample-disagreement formulas.
A waived-only disagreement requires no extra discrimination samples. The native
exit and raw counts remain unchanged; only the separately recorded product gate
and `known_flaky_waived` settlement may pass. Queue serialization and native ledger
reuse remain governed by their existing contracts. Removing an entry on main
restores strict treatment of retained failures without rewriting their output.

The verdict, current-main settlement, completion report, board detail and
`board_ctl status` expose `known_flaky_waived`, the count, trusted entry references
and bounded actual failure excerpts. They are observations, never authority for a
later waiver. The parent writes a digest/identity-bound completion supplement in its existing
`.nightshift/completion-evidence/` directory after admitting the verifier result;
the immutable worker report remains unchanged. Fresh-main writes its own run
supplement. The report block can be inspected with
`python3 .nightshift/known_flaky.py report --verdict <verdict.json>`. Never edit a
candidate or rerun verification merely to add later observations to an earlier report. Completion input retains `tests.status=fail`,
original command exits and raw totals when its failures were real. Its optional
`tests.known_flaky_samples` contains one `{command, sample}` per allocated suite,
using the unchanged parsed native sample (including process exit and actual
failure messages), in command order. The parent independently rechecks the private
dispatch plan and current main, all counts, messages and every guard. The parent
completion provider retains `known_flaky_review: {plan, evidence}` privately (or
uses its existing validated risk-review context); worker artifacts cannot supply
this context. Dispatch identity and handoff coverage must match before admission; these rows
cannot authorize a waiver by themselves. Missing custody or observations refuse.

Only parent-qualified failures should be excluded from investigation, reruns,
re-baselining and fixes. Unregistered failures and any refused guard follow normal
investigation. An absent register takes the original strict wire path, including
old verdicts without the new bucket. Whole-kit distribution uses the ordinary
pending handoff; installing the helper and this guide never enrolls project YAML.

At terminal closure, the original all-raw-pass path remains available. A failed
immutable test artifact needs the separate parent-issued qualification, bound to
its exact bytes, verifier digest, spec/run/candidate, original native exits and
counts, command digests and premerge ancestry. Closure rereads current-main
policy and every failure/path guard; removing an entry blocks a new current
closure without rewriting historical observations. Worker JSON alone cannot
choose this alternative. `evidence_values.tests=pass` is the product gate only;
`known_flaky_qualification` explicitly preserves raw fail/status/count/exit.
Keep original raw channels privately; portable samples retain their actual
parsed metrics/messages/exit and content digests, not private host paths.
