Load when: recording or inspecting private harness session lineage.
Covers: native session capture, explicit hooks and the shared lineage store.
Not here: transcript content or lifecycle authority.
Requires: harness_sessions.py, status_store.py and an observed native session identity.

# Private harness session lineage

`harness_sessions.py` stores bounded identifiers only in the shared Git-common-dir
status DB, additive schema7. There is one lineage table, many rows per spec/run/
role/harness, and no transcript text/path/URL in it. Missing run becomes
`unknown-run` only when the selected spec resolves; unresolved specs store nothing.
Repeated identity preserves original provenance and advances clocks only.

Before launching agents on an installed project, explicitly register Claude hooks:
`python3 .nightshift/harness_sessions.py install-hooks --project-root <project>`.
The idempotent installer adds SessionStart/SubagentStart/SubagentStop to the
project's existing Claude settings, preserving other hooks and permissions. It
never runs merely by importing/capturing. Hooks and capture CLI failures produce
one bounded warning and exit0; they cannot accept or block a run. Invalid direct
record API inputs raise before writing. No Shipyard dependency or transcript copy.

Immediately after every observed worker/verifier/AC-review/unblock/research launch,
run `python3 .nightshift/harness_sessions.py record --spec-id <ID> --role <role>
--native-agent-id <observed-agent-id> --parent-native-session-id <observed-parent-id>`.
Only pass observed values. The native session comes from the existing environment
precedence (Claude, Codex, Hermes); no value means no record. Never substitute a
Nightshift run ID, branch or guessed native session. Use the real shared source
project root (`--project-root`) when the agent's CWD differs. Never create a second
lineage DB inside a contained verifier arm; the parent launch capture is the
fallback when the agent cannot access the shared source project. First-action
self-report is `record --self --spec-id <ID> --role <assigned-role>` with that root.

Read locally with `board_ctl.py sessions <ID> [--run RUN] [--json]`, or
`sessions --expiring [--within DAYS]`. JSON includes a lossless parent/child tree
by run/role; ambiguous parents stay unlinked. `who` includes every unended row,
harness/role and parent counts; this is not proof of process liveness or ownership.
Reads do not migrate/checkpoint SQLite; pending WAL is explicitly unavailable.
Never paste real row output, IDs (even hashes/truncations), hints or paths into
reports, static board exports, fleet payloads or an observability mirror. Retain
synthetic fixtures and aggregate outcomes only.

Claude transcript discovery uses documented filenames/stat only; no transcript
is opened. Settings precedence is managed, project-local, shared project, user;
30days is the absent-key default. Malformed settings give unknown and one warning.
Expiry uses transcript mtime plus days. The default21-day window is configurable
as `harness_sessions.expiring_within_days`; --within overrides it. This mtime is
retention metadata, never a liveness signal. Codex/Hermes retention and unsupported
transcript locations remain unknown. Long hashed Claude directory names and
ambiguous/deleted-worktree locations remain unknown rather than guessed.

Resume hints are advisory. Present parents may have Claude fork/resume or Codex
resume hints; absent transcripts are gone. Present subagents remain transcript_only
until LE1 proves parent messaging survival. Unsupported existence/capability is
unknown, never a claim that a session is gone. No automatic resume or transcript
harvesting is implemented here; SPEC256 owns harvesting separately.

Official contracts reviewed2026-11-06: [Claude hooks](https://code.claude.com/docs/en/hooks),
[session locations](https://code.claude.com/docs/en/sessions#where-transcripts-are-stored),
[settings precedence](https://code.claude.com/docs/en/settings#settings-precedence),
[Codex resume](https://learn.chatgpt.com/docs/developer-commands?surface=cli#codex-resume).
Environment-native IDs remain observed/optional rather than guaranteed API inputs.
