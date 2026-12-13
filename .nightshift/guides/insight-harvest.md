Load when: selecting or reviewing owner-authorized insight proposals.
Covers: private lineage selection, bounded harvest and explicit owner disposition.
Not here: automatic transcript access or destination writes.
Requires: insight_harvest.py, the shared status store and the required original owner authority.

# Owner-selected insight proposals (SPEC256)

Selection reads the same private status store as session lineage, transcript file
stats and the already supported non-transcript retention/settings configuration.
It never scans event logs or transcript content. Parent verifier-failure,
validated feedback, AC-veto and actually entered unblock-rung producers persist
closed metadata in that same database. Two distinct entered rungs qualify;
a skipped rung or a role label does not. Missing/unknown retention is counted
and skipped. Priority is expiring, blocked/fail/veto, then two entered rungs.

Use `python3 .nightshift/insight_harvest.py --root . select` to list opaque lineage
row IDs. Use `board_ctl.py insights [SPEC-ID] [--state proposed] [--json]` for the
private queue. `board_ctl.py sessions SPEC-ID` adds each row's harvested flag,
including successful zero-candidate analyses. Reads never initialize or migrate
SQLite; pending WAL/symlink/unsupported schema state refuses observation.

At session end, including a host `/boot end`, query `sessions --expiring`.
A nonempty result offers the owner the existing harvest command; empty means no
offer. This instruction grants no permission to open a transcript, launch an
analyzer, write a candidate, accept a route or write a destination. No timer,
daemon or external boot/evolve skill change is introduced. A blocked run may
show a post-terminal hint to consider `insight_harvest.py select`.

Before `harvest ROW --analyzer EXECUTABLE --analyzer-sha256 SHA256
--owner-reference JSON`, the original indexed human instruction must bind the
exact action, lineage row, current stat identity and analyzer digest. The JSON
reference uses the existing original indexed `owner_authority` transport, with
`authorized_by` and an exact `insight_selection` object. A human actor label is
an external trust assumption, not human authentication. Source implementation
approval is never authorization to harvest real data. Selection and approval
preparation may stat the source; transcript reads start only after approval.

The supported analyzer is an offline executable process accepting the closed
JSON protocol on stdin and returning one JSON array on stdout. It receives only
the runtime source path and in-memory lineage identities. It has no tool channel,
credentials, session-resume interface, Write/Edit/SendMessage, network, file
writes or child-process authority. The macOS Seatbelt adapter allows only system
runtime reads, its pinned executable and that transcript; unsupported hosts,
remote/CLI-agent dependencies or missing enforcement refuse. Linux is currently
unsupported: bwrap alone cannot prove the required child-process restriction.
Do not substitute a Python callback, `read_only: true` flag or unsafe fallback.
Native isolation fixtures must qualify the actual host before real use.

The parent bounds source bytes to8MiB, analyzer output to1MiB/64 candidates,
timeout to120 seconds and uses no shell. Source identity, file descriptor,
mtime and content digest are checked before and after analysis; source replacement,
symlink and same-mtime changes refuse. A successful receipt is unique per lineage
row and mtime, even with zero candidates; a conflicting source refuses replay.
Native IDs exist only in harness_sessions. The candidate table stores its row FK
and span, and the private view derives identities by join. Public proposals and
reports carry only opaque candidate/lineage IDs. Never export native IDs, paths,
resume commands, transcripts or raw analyzer output to reports/observability.

Candidates have one summary (max500 chars), a kind, a proposed destination and
one-line reason. `evidence_ref` has matching spec/run/role/agent identities,
positive source-bounded line span and an optional copied `quote` (max300 chars).
The quote is truncated independently of summary; this is the explicit R2/AC2
schema clarification. Paths, URLs, secret-shaped tokens and native identities
are redacted before persistence. This is a bounded metadata sanitizer, not a
proof that arbitrary natural language contains no sensitive fact; owner review
is still required before publishing/applying any proposal.

Owner route commands bind candidate ID, version, action, destination and reason
in an original indexed instruction. `accept`, `reroute`, and `discard` append
actor/reason audit entries. Rerouted remains unaccepted until a fresh explicit
accept. Exact stale decisions/replays refuse without changing the candidate.
Every destination produces only a candidate/version artifact in
`reports/SPEC-NS-KIT-256/proposals/`: DevKB/project-knowledge patch proposals,
Cortex `cortex_propose` payload, follow-up draft stub, evolve input, or discard
receipt. The discard receipt contains only candidate ID and owner reason.
No real knowledge, Cortex, Argo or specs destination is written. A follow-up
stub reserves no ID; use the normal spec-creation workflow later.

`insight_harvest.py export --for evolve` emits JSONL exactly when
`state == accepted AND (destination == argo_evolve OR kind == protocol_friction)`.
One row is emitted once even if both terms match. Proposed, rerouted, discarded
and unknown states never export. The kit produces data only; `/evolve` consumes
it under its own separately authorized flow. A proposal is never a lifecycle
waiver, independent verdict, assertion-relevance proof or real-use completion.
