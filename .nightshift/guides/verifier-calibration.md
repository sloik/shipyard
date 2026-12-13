Load when: preparing or qualifying a verifier calibration baseline.
Covers: corpus custody, explicit operator configuration and retained calibration results.
Not here: automatic model selection, spend or qualification by source presence.
Requires: verifier_calibration.py, pinned available corpus inputs and explicit operator configuration.

# Verifier calibration (SPEC-NS-KIT-286)

These are source definitions, not an observed baseline. The kit chooses no model,
endpoint or spend. No file activates an empty baseline. Formal, runtime and live
model qualification remain separately owed after integration.

## Corpus custody

`eval/verifier_corpus/catalog.json` contains four controlled single-bug projects
and eight real-incident records. Every available case has a pinned source hash,
AC set, confirmed location and confirmer/reference hash. Real source uses an exact
Git commit and file hashes, never current source or an inferred nearby revision.
Only an explicitly invoked preparation/operator step reads those Git objects.
Missing repositories/objects or mismatched bytes produce `unavailable`; the case
and its count remain visible. An unavailable metadata marker is not a positive
oracle or an invented expert confirmation.

| Required seed | Retained source status |
| --- | --- |
| SPEC-HERMES-001 | Named process-parent memory; original source/8ACs/location/confirmer unavailable. |
| lmstudio-mcp BUG-003 | False-Done memory retained. Local Git begins with a post-fix import, not the original blocking inference. |
| lmstudio-mcp SPEC-014 | Repaired filesystem code is not substituted for the missing pre-fix deletion endpoint. |
| FART-INFRA-002 | Memory lacks the original binary/source, AC set, location and confirmer. |
| SPEC237 / SPEC229 | Two defects, separately pinned to actual `2aee989ea6aefbe71a07dcc63ea41c0696efe57a`: YAML ownership overwrite and double artifact. |
| SPEC220001 original | Missing `8959750887915164bd631bca236c3561c9e0e696` object retained as unavailable. |
| SPEC220001 replay | Separate authentic `aca9b98cca7caff5a94940151b35f1eb7ce817f5` pre-fix source: comment-only local write. Original weaker ACs remain provenance beside the clarified ACs present at this replay. |

SPEC237 describes blocked/convergence findings. They are not relabelled post-Done.
These phase distinctions and unavailable original records remain explicit corpus
qualification limits. Adding/changing a case requires review. Public corpus data
contains references and controlled programs, no machine paths, credentials or raw
prompts. Repository roots are supplied privately at execution time.

## Projection and exact outcomes

`project_case` allowlists only source files and ACs. It withholds case IDs, labels,
expected locations, provenance and confirmers. Filenames are necessary source
context; the oracle's `path:line` annotation is not. `assemble_input` checks the
entire actual input, including supplied definition/briefs, for label/location
canaries and refuses leaks before invocation. Registry requests expose no host
filesystem/tool bridge or tools/system-prompt override. This tests input
withholding, not remote-provider integrity, training knowledge or an OS sandbox.

Each case has one known defect. Classification is deterministic:

1. A pass claim is `false_pass`, even unsupported: the known defect was missed.
2. Unsure, missing/malformed output or no findings is `no_evidence`.
3. A wrong/extra location claim is `false_blame`; a correct finding cannot hide
   another false accusation.
4. Only the confirmed location with exact source-line evidence is
   `correct_with_evidence`; an unsupported correct guess is `no_evidence`.

Locations are `{path,line}` with a genuine positive integer. Evidence is
`{path,line,quote}` citing that same literal source line. Recall, false-pass,
false-blame and no-evidence are case counts divided by available cases;
unavailable cases are separate. Zero denominators are null, never fabricated
zero/one rates. Integer rational pairs compare by cross-products without rounding.
This oracle does not certify arbitrary prose or live application behavior.

## Mandatory change gate

Identity hashes the exact definition bytes, each named pinned brief, complete
configured-model binding, and actual input-assembler module/response contract.
The extra assembler hash deliberately forces rescore on any module change rather
than miss a formatting or fixed-prompt change. Any identity change
requires a complete stored rescore on **both** corpora. This is acceptance policy:

- `keep` only if both comparable corpora have positive denominators, recall does
  not drop and false-blame does not rise, independently per corpus;
- `reject` for either regression, naming the corpus and metric;
- `rescore_required` for missing/invalid/incomplete data, wrong identity, absent
  corpus, zero denominator or changed comparison population.

A complete valid baseline can be reused for unchanged identity. Manifests bind
every case, source/projection fingerprint and availability. Changed ACs, labels,
source, confirmers or availability require rescoring both old and candidate
verifiers against the same reviewed population. Missing outputs count as
no-evidence but mark rescore incomplete; an explicitly observed unsure/error is
no-evidence. No extra minimum recall threshold is invented. Callers adopting a
changed verifier must honor refusals. This module never edits a prompt or grants
an AC, independent verdict, lifecycle transition or merge waiver.

## Normal commands

The installed script works from an unrelated cwd. Outputs are exclusive new
files, preserving old runs. Import/scoring/identity/decision never call a model.

```sh
python3 .nightshift/eval/verifier_calibration.py identity \
  --definition <definition-file> --brief <pinned-brief-file> \
  --model-config <private-config.json> --output <new-identity.json>
python3 .nightshift/eval/verifier_calibration.py score \
  --capture <private-capture.json> --output <new-score.json>
python3 .nightshift/eval/verifier_calibration.py decision \
  --baseline <baseline-score.json> --candidate <candidate-score.json> \
  --identity <new-identity.json> --output <new-decision.json>
```

Scoring alternatively takes `--dataset`, `--runs`, `--identity`, using only frozen
JSON and source citations. Decision exits:0 keep,1 reject,2 rescore_required.
Invalid inputs exit64. A refusal is not an advisory warning; never replace a
baseline to conceal it.

Only an operator invokes the model runner; unit tests never call it:

```sh
python3 .nightshift/eval/verifier_calibration.py operator-run \
  --repositories <private-repository-map.json> --definition <definition-file> \
  --brief <pinned-brief-file> --model-config <private-config.json> \
  --output <absolute-private-output-outside-project.json>
```

The private map binds `nightshift` to its repository; optional `--catalog` chooses
a reviewed catalog. Config explicitly supplies `model`, `harness`,
`timeout_seconds`, full `sampling` (temperature/top_p/top_k/stop) and existing
project `providers`. Select a unique profile name or supported provider type;
optional `api_base` must match exactly. The selected profile explicitly supplies
endpoint, `timeout_s` and `extra.max_tokens`. No first-profile/default-model
fallback or ignored sampling is allowed. Credentials use `api_key_env` only;
plaintext secret fields and tools/prompt overrides refuse. Existing HTTP registry
adapters provide the normal route; there are no invented universal harness flags.

The private capture retains resolved source, verdicts, input digests and identity,
not raw prompts or credential/config values. Existing provider logging is private
runtime behavior. Keep capture/response artifacts outside Git and publish only
reviewed aggregates/hashes. Stored verdicts and requested model identity are not
cryptographic process/provider attestation. LE1/LE2 require an operator-selected
binding/spend; LE3 requires actual reconstruction/readback of pinned real source.
Authored controls and models are not qualification until executed.
