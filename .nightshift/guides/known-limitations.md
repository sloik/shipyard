Load when: proposing, approving, explaining or planning around an accepted known limitation.
Covers: catalog lifecycle, owner approval, exact matching, qualified completion and planning references.
Not here: blanket skips, global allowlists, new failure enrollment, NFR overrides or operation authority.
Requires: known_limitations.py, known_limitations_ctl.py and an owner-approved record on the trusted main ref.

# Accepted known limitations (SPEC-NS-KIT-271)

A known limitation is an owner-approved, exactly scoped failure that may stop
blocking progress. It is **not** a pass: the check keeps its raw outcome
(fail/unavailable/skipped) and its native exit, and the run completes as
'qualified_with_limitations'. Formal contract: formal/known_limitations
(SPEC-NS-KIT-272). Module: known_limitations.py. CLI: known_limitations_ctl.py.

## Catalog and lifecycle

The catalog is '.nightshift/known-limitations.jsonl', an append-only,
hash-chained event log (proposed, approved, reviewed, revoked, superseded).
Each record has a stable 'KL-<NAME>' id and a revision. It also carries:
- exact check, stage and failure signature: `sha256:` over the full `E` lines of every failing phase of the test (call, setup error, teardown error), in phase order. It is width-independent and never uses pytest's truncated short summary. Only memory addresses (`at 0x…`) are masked; other hex values, such as status codes, must match.
- `source_paths`: relative globs (from the run's working directory) covering the check's test file and the modules it relies on. The source digest covers every tracked file they match. Each glob must match, and the test file must resolve to exactly one matched file (a subdirectory rootdir is fine), otherwise `identity_unresolved`.
- applicability: project, environment, runtime, version, the source digest above and the config Git-blob digest
- evidence digests, category (external, platform, deferred, intentionally-not-fixed), reason and explicit uncertainty
- impacted R/AC/LE, workaround and unavailable capabilities
- remaining verification gaps
- allowed raw outcomes and the omission policy

Revision rules:
- Review, revocation and supersession advance the revision.
- A revoked or superseded record can be re-proposed as a new revision.
- History is never rewritten. A broken chain, or a history that no longer extends the run's kickoff pin, makes the catalog invalid (strict).

~~~sh
python3 known_limitations_ctl.py --root <repo> propose KL-X --record record.json --actor agent:<worker>
python3 known_limitations_ctl.py --root <repo> approve KL-X --actor human:<owner> --expires 2027-01-01T00:00:00Z --reference <owner decision>
python3 known_limitations_ctl.py --root <repo> list | show KL-X | review | revoke | supersede
python3 known_limitations_ctl.py --root <repo> validate --baseline <main sha>   # candidate edits
python3 known_limitations_ctl.py --root <repo> explain <run metadata.json>
python3 known_limitations_ctl.py --root <repo> plans --specs <specs dir>        # stale planning references
~~~

## Approval roles

- Anyone, including a worker ('agent:<name>'), may propose. A proposal grants nothing.
- Only an owner identity ('human:<name>', the completion-waiver shape) may approve, review, revoke or supersede. Approval must come from someone other than the proposer. It seals the exact proposed body digest and cites the owner decision reference.
- Proposer and approver are compared by actor key: role prefix, case and punctuation are ignored, so 'agent:ed', 'human:Ed' and 'human:ed.' are one actor. This is a spelling guard, not authentication. Authority ultimately rests on who can write the trusted main ref, plus the integration hold (broker and every queue merge iteration) on candidates that add authority events.
- Authority is read only from the trusted ref (the main branch) at every handoff. Working-tree or candidate bytes never grant anything. Environment variables, labels and edited record fields cannot supply authority.
- A candidate diff that adds an authority event fails verification and integration with 'known_limitations_candidate_authority_edit'. The owner's event has to reach main through its own commit.
- One approval covers its declared scope. Unchanged later runs reuse it without a new prompt.

## Qualified completion

- **Kickoff:** pins the trusted catalog. The fresh-main ledger path rechecks the candidate's baseline pin; it never re-pins at integration.
- **Verification and integration:** re-read it. A changed revision, revocation, supersession, expiry (exclusive) or rewritten history blocks the stale run.
- **Matching:** each failing pytest node must match exactly one approved record on check, stage, signature and every applicability axis. Any unmatched failure, unparsed failure or timeout keeps the run failed. A new failure is never auto-enrolled because it resembles an old one.
- **Repair loops:** a qualified suite is not repaired or rerun for the accepted issue, and a limitation never renews a spent repair allowance.
- **Omissions:** an omission ('skipped') needs its own approval, plus a named replacement check that actually ran and passed. It is reported as not executed.
- **Coverage today:** the coordinator's single-spec validate, main-spec integration and fresh-main ledger paths. Multi-suite integration plans, related stacks and domain qualification stay strict.
- **Strict default:** no catalog anywhere means unchanged strict behaviour and no new metadata fields.

## Fail-safe refusals

These never qualify. They stay ordinary blocking failures:
- Output without failure detail (`--tb=no` or `line`), a phase without its own section, or an ambiguous section name: `signature_unavailable`.
- Effective pytest verbosity below 2: `signature_unavailable_verbosity`. At default verbosity pytest elides reprs silently, so two different failures can print the same text. Verbosity is counted from ini `addopts`, `PYTEST_ADDOPTS` and the command's own flags, with `-q` netted against `-v`. A wrapper command that does not invoke pytest directly cannot be counted and refuses. Run the qualifying suite with `-vv`.
- Any `...` in a section's `E` lines (saferepr elision, even at `-vv`, for example from a custom `__repr__`): `signature_unavailable_elided`.
- pytest's own detail truncation ("Use -v to get more diff", "(N more lines)", "Full output truncated"): `signature_unavailable_truncated`.
- Messages containing temporary paths, timestamps, random values or other per-run data: the signature changes on every rerun, so they never match.
- `source_paths` globs that match the catalog file itself (for example `**`): the approval commit changes the catalog, so the source digest recorded at proposal can never match again.
- Tracked generated files under a declared glob: any regeneration changes the digest and invalidates the record.
- A same-named test file elsewhere in the run tree, or a tracked symlink or submodule among the declared sources: `identity_unresolved`.
- Source and config identity come from the committed tree, so they must equal the files that ran. An uncommitted edit of a declared source or config file, or an untracked file with the executed test file's name, refuses with `identity_dirty`.
- Address masking trade-off: `at 0x…` is masked so that object reprs match across reruns. A status code printed in that exact form (for example "failed at 0x05") is masked too. Prefer messages that print such codes without "at", or include the code elsewhere in the message.

## NFR and operation boundaries

- A check that enforces a stricter NFR still needs that spec's explicit 'nfr_waivers' entry. Catalog approval does not override it.
- A limitation is never authority for signalling a foreign process, claiming unknown cleanup, disclosure, forged evidence, destructive effects or integrity bypass. Operation guards keep their own preconditions.
- There is no blanket skip and no global regex allowlist.

## Planning references

Specs that plan around a limitation declare it in frontmatter:

~~~yaml
known_limitations:
  - record: KL-X
    revision: 1
    impact: [SPEC-ABC-1:AC2]
    workaround: verify AC2 with the replacement probe
    verification: [native AC2 check unverified]
~~~

- validate_specs checks the shape.
- 'plans' lists references that are revoked, expired, superseded or revised, so they can be reviewed.
- A plan that requests a capability the limitation makes unavailable stays held until it is explicitly revised.

## Board and audit

- Acceptance receipts are append-only under 'reports/_wip/known-limitations/<run>.jsonl'. Earlier receipts survive later revocation.
- Board spec detail ('known_limitations') and 'board_ctl.py status' show the receipts with record revision, approval provenance and planning impact. The labels are PASS, KNOWN-LIMITATION, NEW-FAILURE and UNVERIFIED-OMISSION.
- Exports carry identifiers and digests only: no logs, failure messages, paths or credentials.

## Case study: BUG-NS-KIT-251 (historical motivation only)

BUG-NS-KIT-251 was completed under an exact-payload owner completion waiver. Its native suite passed (8323 passed). Its guarded headroom refusal and a stage-unknown access denial stayed failed. Neither was fixed or made green.

That waiver is not a catalog record. It is never activated globally and is not current proof. Under this feature, each of those failures would need its own exact, reproducible, owner-approved record, and the run would still report its raw failures.