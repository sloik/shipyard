Load when: configuring or invoking a project verification CLI.
Covers: optional command contracts, isolation and retained prove receipts.
Not here: inventing project commands or replacing independent acceptance.
Requires: verify_cli.py, a real project CLI and the declared isolation capability.

# Optional project verify contract

## Repo interview

Find the repository's actual surface, documented startup, existing harness,
selectors, source-of-truth storage, dependencies and isolation capabilities.
Interview the code before asking its owner. Record unsupported capabilities as
refusals. Never invent a project's command during installation or migration.
Absent `verifier` and `verifier: null` are disabled with identical behavior.
Schema3.4 adds only this disabled representation; present blocks survive unchanged.

An enabled block declares `identity: {kind: cli, name: tools/verify}` (or kind
`skill` with a checkout-relative skill path), `subcommands` mapping the closed
names `doctor`, `drive`, `inspect`, `prove` to argv arrays beginning with an
executable checkout-relative path, `verifier_allowlist: [doctor, prove]`, and
`sources: {persisted_state: state/result.json}`. Only declare commands the project
actually implements. Sources identify retained source-of-truth files relative to
`NIGHTSHIFT_VERIFY_DATA`. This source mapping is owner authority, not a claim that
an arbitrary response body proves application state. Shell strings, shell
executables, command switches, unknown command names and unknown fields refuse.

## Launch

Ready means usable: migrations, seed data, authentication and the mapped journey
must work from an empty isolated data directory. Derive port and data ownership
from the exact checkout; never connect to an existing user's instance. Record the
owned process, data and port identities. No shared instance or unsafe fallback.

## Doctor

Doctor is read-only against the checkout and the user's state. Name the owner of
the checkout-derived port/data directory and compare actual observed ownership,
build and readiness. A Boolean returned by a command is not proof of ownership.
The verifier's doctor runs with a disposable writable HOME/data root and a
read-only checkout. Failure or unavailable host isolation refuses the run.

## Drive

Use real selectors and user paths from the repository, including preconditions.
The implementer may use the project's drive and inspect commands. The verifier
can resolve and execute only configured doctor/prove names explicitly listed in
`verifier_allowlist`; drive, inspect and arbitrary shell input always refuse.
The normal parent seam is `verification_report.run_project_verifier`, using the
captured committed contract and assigned sanitized arm. Do not substitute caller
supplied config or the source repository for that dispatch boundary.

## Evidence

Schema1 receipt is `prove-receipt.json` retained in the new evidence root:

```json
{"schema_version":1,"head_sha":"<assigned exact head>","head_coordinate":"verifier-surface","exit_status":0,"evidence_survived_cleanup":true,"skipped_steps":[],"steps":[{"kind":"launch","action":"launch owned instance","result":"usable"},{"kind":"doctor","action":"observe instance ownership","result":"owned"},{"kind":"action","action":"real mapped journey","result":"submitted"},{"kind":"readback","action":"read persisted state","result":"expected record","readback":{"source":"retained-state-file","source_id":"persisted_state","sha256":"<actual retained file sha256>"}},{"kind":"cleanup","action":"stop owned instance","result":"evidence retained"}]}
```

Closed step kinds are `launch`, `doctor`, `action`, `readback`, `cleanup`. Unknown
kinds refuse as data validation. Each step names its action and observed result.
Readback requires a configured source ID and actual post-cleanup file bytes whose
SHA256 matches; `response` and echo readbacks refuse. False cleanup survival,
noninteger exit/schema, missing steps, skipped steps, duplicate JSON keys, stale
heads, symlinks and changed/missing retained files refuse. A true flag alone
cannot establish survival. Files are observed after command exit and cleanup.
A hash proves file identity, not application semantics or process authenticity;
the feature journey must explain why the configured file is authoritative.

Head coordinates are deliberately distinct. `verifier-surface` binds the exact
synthetic sanitized head supplied in the public plan and environment; raw parent
candidate SHA/private context never crosses the verifier boundary. A normal LE
`(prove-receipt: reports/<spec>/run/prove-receipt.json)` uses
`project-candidate`, pinned by parent completion binding `candidate_revision`.
That is the implementation commit before evidence/lifecycle commits; the receipt
never chooses the accepted candidate. The normal LE gate permits only the spec,
its reports and cited retained files to differ afterwards; any implementation
change refuses stale proof. Do not commit a receipt claiming its own containing
commit as its head. Synthetic receipts cannot substitute for project LE evidence.
Existing `(evidence: <path>)` citations remain unchanged.

## Cleanup

Stop only owned processes; never kill by process name. Remove instances and
scratch state while retaining the configured evidence files and receipt. The
execution boundary creates a fresh data root outside the checkout, clears the
environment, disables network, and makes checkout/system runtime files read-only.
macOS requires Seatbelt `sandbox-exec`; Linux requires Bubblewrap namespaces.
Missing tools, denied host capabilities or command failure refuse, with no
unsandboxed fallback. Project CLIs must use `NIGHTSHIFT_VERIFY_DATA` for writable
state. Doctor data is removed; prove data stays for independent admission.

## Feature map

Use [the feature template](../references/verify-cli/features/feature.md), keeping
all four H2 headings. List every user-facing route and prerequisite, real harness
handles and observable authoritative end state. Missing preconditions fail the
journey rather than weakening it. Maintain an index and source ownership.

## Prove before handover

Run launch, doctor, one mapped real feature, evidence capture, cleanup and actual
post-cleanup survival before declaring the generated skill usable. Clean up failed
attempts too. List every setup/action/observation skipped by a stand-in environment;
these remain unverified until the target covers them. A receipt with skipped
steps is incomplete and cannot discharge LE. No tests or native campaign were run
while this implementation-first source definition was authored.
