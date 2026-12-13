Load when: detecting recurring findings for independent source-fix review.
Covers: explicit ledger input, bounded proposals and retained evidence.
Not here: automatic protocol edits, owner acceptance or lifecycle transitions.
Requires: source_fix_trigger.py, a valid findings ledger and an explicit output directory.

# Recurring finding source-fix proposals (SPEC288)

This detector reads one explicit findings ledger and writes only an explicit
output directory. It never changes protocol, skills, lint, findings/dispositions,
owner decisions, lifecycle state, the256 insight queue, Cortex or another store.
Eligibility means ready for independent owner review, never owner acceptance.

## Detect one board

Run `python3 .nightshift/source_fix_trigger.py --root . --ledger PRIVATE_LEDGER
--output reports/source-fix-run --threshold 3`. Supply the actual private ledger
path at runtime only. The default is at least3 distinct spec IDs per exact
recorded finding class. A positive integer threshold can be selected explicitly.
Five findings, rounds, dispositions or personas on one spec count once. Only
actual finding events count; round/persona summary events are not findings.
The observation is recorded historical class appearances, including dispositions;
it does not assert findings are correct, unresolved or still current. One board
is one supplied ledger. Fleet-project span is a separate299 contract.

A missing, unreadable, symlink, oversized, malformed, conflicting, invalid UTF8
or torn ledger is unavailable; it is never an observed-none success. A valid
empty ledger is observed-none. The existing284 shared-lock decoder/fold remains
the sole finding contract. No new finding classification/store is introduced.

Class names are represented by full opaque class hashes. The output requires public SPEC/BUG/NFR/QUESTIONS/EVAL spec identifiers, refusing
overloaded private IDs. It includes only class IDs, evidence spec IDs, counts, source digest and bounded proposal
fields. Actor, reviewer, run, head, native session IDs, transcripts, raw ledger
rows, private absolute paths, URLs and secret-shaped values are not exported.
A source digest is a source identity, not a native-session identity. Treat input
class/spec fields as their declared ledger identities; never overload them with
private session data. Proposal text with redaction becomes ineligible pending
owner review. The sanitizer does not prove arbitrary natural-language privacy.

## Supply meaningful proposals explicitly

Use `--proposals proposals.json`, a project-relative JSON object containing
`schema_version: 1` and `proposals: [...]`. Each proposal has exactly these fields:

- `class_id`: one actual recurring class from this ledger.
- `rule_id`, `rule_version`: bounded explicit rule identifiers.
- `rule_source`: project-relative `path` and exact `sha256`; that source contains
  the exact proposed rule text, rather than an unrelated placeholder file.
- `proposed_rule`: nonempty text up to2000 characters.
- `removes`: nonempty text up to1000 characters naming what becomes redundant.
- `lintable`: an actual JSON boolean, subject to independent semantic review.
- `targets`: explicit `{kind, path}` objects; kind is prose, lint or validator.
- `adherence`: null for non-prose, or `{violating, clean}` source references.

The detector never guesses a rule, deletion, lintability or target from a class.
Without explicit input it emits an ineligible candidate requiring proposal input.
A lintable prose-only proposal refuses; add a lint or validator target. Mixed
prose+lint/validator still adds prose and requires the same adherence pair.
Targets describe proposals only. They are never opened for modification.

## Parent-controlled read-only adherence

The supported probe is the in-process `literal-presence-v1` engine. It tests a
bounded literal in fixture text with contains/missing mode; it has no process,
import, regex, callback, tool or command capability. It reads exact pinned rule,
violating and clean sources. Its actual observed results must be violating=true
and clean=false; always-flag and never-flag behavior fail. Source references
reject traversal/symlink/race, bound bytes and recheck after both observations.
The sources and parent profile must remain current. Missing, unknown, unsupported
reviewer mode, changed source or mismatched rule/profile stays ineligible.

The parent supplies `--parent-profile-reference JSON` separately from proposal
data. It references an original indexed context/decision using the existing
artifact transport (`path`, `sha256`). The original actor must be parent: or
coordinator:. The `source_fix_probe` object has exactly schema_version1, engine,
rule_binding, fixtures, mode and literal. `rule_binding` hashes the explicit rule ID,
version, source reference and proposed text. `fixtures` pins the exact original
violating/clean path+hash pair, so proposal replacement cases cannot inherit it.
No proposed result/read_only/command
fields are accepted. The parent context's provenance/control is an explicit
external assumption; an actor label does not authenticate a parent or a human.
No owner authorization is inferred from that context.

`ac_review.py` remains an amendment-schema gate, not an adherence runner.
General English reviewer modes are unsupported here. A literal probe can
separate fixtures while being semantically disconnected from the intended rule.
The retained wrong-probe control demonstrates that boundary: such a receipt is
only structural eligibility under the independent semantic-fidelity assumption.
It cannot establish rule relevance, general adherence or owner approval. The
owner must review whether the probe/fixtures meaningfully exercise the rule.

## Output and later acceptance

Use a fresh explicit output directory when source changes. The detector writes
per-class proposal/candidate JSON and inventory.json, using exclusive, symlink-
refusing directory descriptors; exact replays are byte-idempotent. Conflicting
existing output refuses, preserving previous artifacts. A successful source-bound
observation is not a permanent freshness guarantee: re-run eligibility against
current sources/profile before any later owner acceptance. No scheduling,
256 harvest/routing, fleet ingestion or destination application is performed.
LE real-ledger, real-proposal and failed-adherence observations remain separate
from synthetic unit/native/formal definitions and require actual later evidence.
