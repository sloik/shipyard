#!/usr/bin/env python3
"""SPEC-052: Verification report artifact helpers."""

from __future__ import annotations

import argparse
import contextlib
import copy
import fnmatch
import hashlib
import hmac
import json
import math
import os
import platform
import re
import shutil
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import uuid
import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

# A legacy standalone static reader need not execute native evidence helpers.
try:
    from nightshift_verification import native_evidence as _native_evidence
except ImportError as error:
    if error.name not in {'nightshift_verification', 'nightshift_verification.native_evidence'}:
        raise
    _native_evidence = None


try:
    from nightshift_verification import native_context as _native_context
except ImportError:
    _native_context = None  # Static-only inspection, not native fallback evidence.


def _evidence_codec():
    from nightshift_verification import native_evidence
    return native_evidence


try:  # pragma: no cover - deployed install may be incomplete
    from execution_context import KitRootError, load_commands, resolve_kit_root
except Exception:  # pragma: no cover - deployed install may be incomplete
    KitRootError = None  # type: ignore[assignment,misc]
    load_commands = None  # type: ignore[assignment]
    resolve_kit_root = None  # type: ignore[assignment]

try:  # pragma: no cover - deployed install may be incomplete
    from execution_context import sanitized_preflight_projection as _preflight_projection
except Exception:  # pragma: no cover - deployed install may be incomplete
    _preflight_projection = None  # type: ignore[assignment]

# SPEC-289: the canonical, fail-closed anchor vocabulary shared with
# validate_specs.py. It is imported, never reimplemented: a second token parser
# is exactly how the two gates came to disagree about what a portable path is.
# An install missing the module does not silently fall back to literal tokens --
# `_resolve_declared_root` refuses any anchored declaration instead.
try:  # pragma: no cover - deployed install may be incomplete
    import path_vars
except Exception:  # pragma: no cover - deployed install may be incomplete
    path_vars = None  # type: ignore[assignment]

SEVERITIES = {"CRITICAL", "WARNING", "SUGGESTION"}
DIMENSIONS = {"completeness", "correctness", "coherence"}
FINAL_ASSESSMENTS = {"pass", "pass_with_warnings", "fail"}
ATTESTATION_REFUSALS = frozenset({'projectable_source', 'attestation_order_violation',
    'attestation_drift', 'no_independent_clause', 'attested_test_evidence',
    'attestation_approval_mismatch', 'attestation_declaration_invalid', 'declaration_not_identical'})

# SPEC-284 retired ``VERIFIER_FOOTPRINT_EXCLUSIONS`` from this module.  It named
# a single project's generated artifact in order to paper over an emptiness test
# on the *after* snapshot.  The before/after set comparison in
# ``verifier_footprint_errors`` cancels pre-existing dirt of every kind, in every
# project, without the shared kit hardcoding anyone's tooling.
VERIFIER_REPORT_ROOTS = ("reports/", ".nightshift/reports/", "canonical/reports/")
# Metrics artifacts are never withheld wholesale (unlike reports): an unrelated
# spec's metrics file is ordinary tracked content and must stay reachable (R2).
# Only the subset identified as belonging to the spec under verification is
# withheld, through the same same-spec identity rule already used for reports.
VERIFIER_METRICS_ROOTS = ("metrics/", ".nightshift/metrics/", "canonical/metrics/")
VERIFIER_VERDICT_REQUIRED_KEYS = frozenset({
    "spec_id", "branch", "baseline_commit", "head_commit", "verdict",
    "acs", "suites", "git_footprint", "scope", "contamination",
})
# SPEC-NS-KIT-002-005 R2: a non-null `contamination` is one exposure object or a list of them.
CONTAMINATION_CLASSES = frozenset({
    "spec_bookkeeping", "author_artifact_name", "required_deliverable", "author_conclusion",
})
CONTAMINATION_TIMINGS = frozenset({"before_derivation", "after_derivation"})
CONTAMINATION_KEYS = frozenset({"class", "timing", "detail", "kit_mandated_command"})
VERIFIER_IDENTITY_SCHEMA_VERSION = "1.0.0"
CONTAINMENT_EVIDENCE_SCHEMA_VERSION = "1.7.0"
# SPEC-398: the one fixed body written at a withheld same-spec report path that
# exists in an arm's own tree, so a retained document linking to that report
# still resolves. It is a module constant, never derived from the withheld blob.
PLACEHOLDER_REPORT_BODY = (
    "Nightshift verifier surface placeholder.\n"
    "The original report at this path is withheld from the verifier surface.\n"
    "This file is intentionally content-free; it is not evidence about the spec.\n"
)
PLACEHOLDER_REPORT_SHA256 = hashlib.sha256(PLACEHOLDER_REPORT_BODY.encode("utf-8")).hexdigest()
# SPEC-288: the one declaration form that turns a `context.required_inputs` entry
# into external evidence. Two parts, deliberately: the source repository root is
# *declared*, not inferred from the path, so a human reading the spec sees which
# repository is being trusted, and so "an absolute path escaping its source
# repository" stays a constructible, separately-diagnosable refusal instead of
# collapsing into "that directory is not a repository".
EXTERNAL_INPUT_PREFIX = "external-evidence:"
EXTERNAL_INPUT_SEPARATOR = "#"
EXTERNAL_INPUT_NAMESPACE = ".nightshift-verifier-inputs"
EXTERNAL_INPUT_MANIFEST = "MANIFEST.json"
# Bounds for a declared directory snapshot. They exist so "a directory" can never
# mean "an unbounded import"; a declaration needing more than this should name the
# individual files its ACs actually read.
EXTERNAL_INPUT_MAX_MEMBERS = 256
EXTERNAL_INPUT_MAX_BYTES = 8 * 1024 * 1024
EXTERNAL_SOURCE_DOMAIN = b"nightshift.verifier.external-source.v1\0"
# SPEC-390-002: a retained preflight result is declared as
# `preflight-proof:<project-relative-path>` in `context.required_inputs`. It is not
# external evidence: the retained file is ignored, untracked, and holds local
# paths and test output, so only a sanitized, parsed projection is ever shown to
# a verifier -- in its own namespace, never inside the external-input one.
PREFLIGHT_PROOF_PREFIX = "preflight-proof:"
PREFLIGHT_PROOF_NAMESPACE = ".nightshift-verifier-proof"
PREFLIGHT_PROOF_FILE = "preflight-proof.json"
PREFLIGHT_PROOF_SCHEMA_VERSION = "1.0.0"
PREFLIGHT_PROOF_MAX_BYTES = 1024 * 1024
PREFLIGHT_PROOF_KEYS = frozenset({
    "schema_version", "retrieval", "result_sha256", "projection",
    "bound_candidate_revision_digest",
})
PREFLIGHT_PROOF_RETRIEVALS = frozenset({
    "ok", "missing", "path_not_contained", "digest_mismatch", "no_reference_digest",
    "malformed", "declaration_invalid",
})
PREFLIGHT_PROJECTION_KEYS = frozenset({
    "schema_version", "result_sha256", "spec_id", "timestamp", "ok",
    "blocking_failure_count", "git_clean", "install_admission", "declared_test",
})
# SPEC-390-002-001: which trusted copy of this module the verifier runs for
# `verify-preflight-proof` -- never the candidate arm's own copy.
PREFLIGHT_CHECKER_PROVENANCE = frozenset({"baseline_arm", "installed"})
PREFLIGHT_CHECKER_RELATIVE_PATHS = (
    "canonical/verification_report.py",
    ".nightshift/verification_report.py",
    "verification_report.py",
)
SPEC_IDENTITY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
GIT_OBJECT_ID_RE = _native_evidence.GIT_OBJECT_ID_RE if _native_evidence is not None else (re.compile('[0-9a-f]{40,64}'))
CANDIDATE_REVISION_DOMAIN = b"nightshift.verifier.candidate-revision.v1\0"
CONTAINMENT_BINDING_DOMAIN = b"nightshift.verifier.containment-binding.v1\0"
IMPLEMENTATION_HEAD_DOMAIN = b"nightshift.verifier.implementation-head.v1\0"


class VerifierSurfacePreparationError(RuntimeError):
    """Controlled pre-dispatch failure; the harness must launch no verifier."""


def _public_risk_policy(policy, surface_head):
    """Project head coordinates; original candidate approval remains private."""
    projected = copy.deepcopy(policy)
    projected['head'] = surface_head
    projected['binding']['head'] = surface_head
    projected['head_coordinate'] = 'verifier-surface'
    return projected


@dataclass(frozen=True)
class PreparedVerifierDispatch:
    """Validated private preparation state for one harness dispatch.

    ``evidence`` remains parent-owned.  Only :meth:`public_plan` may cross the
    harness boundary, which deliberately omits the source repository, report
    paths, and parent-owned evidence path.
    """

    repository: Path
    evidence_path: Path
    evidence: dict[str, Any]
    evidence_sha256: str
    suite_commands: tuple[str, ...]
    spec_id: str
    run_id: str
    # SPEC-NS-KIT-002-002 R5: absent (None) unless the caller supplied a ledger.
    ledger_baseline: dict[str, Any] | None = None
    # SPEC-NS-KIT-002-003 R1: true only from ledger evidence of an active flaky entry.
    flaky_suspected: bool = False
    # SPEC-NS-KIT-002-004 R3/R5: isolation assignment, dispatch-time arm footprints and the
    # trusted-tooling record (the last only when a CLI caller resolved one).
    arm_isolation: dict[str, Any] | None = None
    footprint_before: dict[str, Any] | None = None
    trusted_tooling: dict[str, Any] | None = None
    # SPEC-NS-KIT-008 R2: true when a spec path was given and projection was declined.
    spec_projection_declined: bool = False
    expected_baseline_fix: dict[str, Any] | None = None
    sampling_anchor: SamplingAnchor | None = None
    suite_environment: dict[str, Any] | None = None
    economics_binding: str | None = None

    def public_plan(self) -> dict[str, Any]:
        commits = self.evidence["surface_commits"]
        surface_repositories = self.evidence["surface_repositories"]
        plan = {
            "schema_version": "2.0.0",
            "identity_schema_version": VERIFIER_IDENTITY_SCHEMA_VERSION,
            "spec_id": self.spec_id,
            "run_id": self.run_id,
            "surface_kind": "standalone-sanitized-git",
            "repository": str(self.repository),
            "baseline_ref": "verifier-baseline",
            "head_ref": "verifier-head",
            "baseline_commit": commits["baseline"],
            "head_commit": commits["head"],
            # SPEC-282 (R1/R2/AC3): each arm is already materialized as its own
            # runnable, read-only working directory under the same standalone
            # surface -- the verifier never checks out or materializes a ref
            # itself, it only names the already-assigned directory per arm.
            "arm_working_directories": dict(surface_repositories),
            "implementation_head_digest": self.evidence["implementation_head_digest"],
            "brief_kind": "normal" if self.suite_commands else "no-test-suite",
            "suite_commands": list(self.suite_commands),
            "containment_evidence_sha256": self.evidence_sha256,
            # SPEC-NS-KIT-002-003 R1/R5: counts come from the one canonical rule.
            "sampling": sampling_plan(flaky_suspected=self.flaky_suspected),
            "arm_isolation": self.arm_isolation or build_arm_isolation(),
        }
        if 'source_review_contract' in self.evidence:
            plan['source_review_contract'] = copy.deepcopy(self.evidence['source_review_contract'])
        if self.evidence.get('project_verifier') is not None:
            plan['project_verifier'] = copy.deepcopy(self.evidence['project_verifier']['contract'])
            plan['prove_receipt_head_coordinate'] = 'verifier-surface'
        if self.evidence.get('handoff_coverage') is not None:
            from handoff_coverage import public_projection
            plan['handoff_coverage'] = public_projection(self.evidence['handoff_coverage'])
        if self.economics_binding is not None:
            plan['economics_binding'] = self.economics_binding
            plan['sampling']['policy'] = 'candidate_first_conditional_baseline'
        if self.suite_environment is not None:
            plan['suite_environment'] = copy.deepcopy(self.suite_environment)
        if self.expected_baseline_fix is not None:
            plan["sampling"]["expected_baseline_fix"] = copy.deepcopy(self.expected_baseline_fix)
        if self.evidence.get('suite_capture') is not None:
            record = self.evidence['suite_capture']['record']
            plan['suite_selection'] = copy.deepcopy(record)
            plan['verification_lane'] = record['verification_lane']
        if self.evidence.get('risk_assessment') is not None:
            plan['risk_policy'] = _public_risk_policy(
                self.evidence['risk_assessment']['policy'], plan['head_commit'])
        if 'risk_review_assignment' in self.evidence:
            from risk_tier import risk_review_assignment_projection
            plan['risk_review_assignment'] = risk_review_assignment_projection(self.evidence['risk_review_assignment'])
        if self.evidence.get('attested_capture') is not None:
            plan['attested_clauses'] = attested_clause_map(self.evidence['attested_evidence_declaration']['entries'])
        if self.evidence.get('retained_capture_history') is not None:
            plan['parent_capture_history_required'] = True
        normalisation = self.evidence.get("spec_normalisation")
        if isinstance(normalisation, dict) and normalisation.get("scope_summary"):
            # SPEC-NS-KIT-002-005 R1a: the brief's `{scope_summary}`, with withheld
            # earlier-attempt names already neutral; the exact scope stays with the gate.
            plan["scope_summary"] = normalisation["scope_summary"]
        if self.evidence.get("spec_contract"):
            plan["spec_contract"] = dict(self.evidence["spec_contract"])  # BUG-NS-KIT-140 R5
        if self.spec_projection_declined:
            plan["spec_projection"] = "declined"
        if self.footprint_before is not None:
            plan["footprint_before"] = self.footprint_before
        if self.evidence.get(DOCUMENT_INTAKE_KEY) is not None:
            plan[DOCUMENT_INTAKE_KEY] = copy.deepcopy(self.evidence[DOCUMENT_INTAKE_KEY])
            contract = _document_contract_binding(self.evidence)
            if contract is not None:
                plan["document_intake_contract"] = contract
        if self.trusted_tooling is not None:
            plan["trusted_tooling"] = self.trusted_tooling
        proof = self.evidence.get("declared_preflight_proof")
        if proof is not None:
            # SPEC-390-002: present only when the spec declared a preflight proof, so a
            # dispatch without one keeps its exact prior plan. The digest, not the
            # revision, is what the verifier binds the projected proof to.
            plan["preflight_proof"] = {
                "projected_path": proof["projected_path"],
                "projected_sha256": proof["projected_sha256"],
                "candidate_revision_digest": self.evidence["candidate_revision_digest"],
            }
            # SPEC-390-002-001: name the trusted copy of this checker the verifier must
            # run, and flag a candidate that edited the checker itself.
            baseline_checker = _arm_checker_bytes(surface_repositories.get("baseline"))
            head_checker = _arm_checker_bytes(surface_repositories.get("head"))
            plan["preflight_proof"]["checker_provenance"] = (
                "baseline_arm" if baseline_checker is not None else "installed"
            )
            plan["preflight_proof"]["candidate_changed_checker"] = (
                baseline_checker != head_checker
            )
        projection = self.evidence.get("declared_evidence_projection")
        if projection is not None:
            # SPEC-391: present only when the spec declared an evidence projection.
            plan["evidence_projection"] = {
                "projected_path": projection["projected_path"],
                "projected_sha256": projection["projected_sha256"],
                "candidate_revision_digest": self.evidence["candidate_revision_digest"],
                **_checker_provenance(surface_repositories),
            }
        if self.ledger_baseline is not None:
            plan["ledger_baseline"] = dict(self.ledger_baseline)
        if "ledger_head" in self.evidence:
            plan["ledger_head"] = copy.deepcopy(self.evidence["ledger_head"])
        return plan


def _arm_checker_bytes(arm: Any) -> bytes | None:
    """Bytes of the arm's own `verification_report.py`, or None when it has none."""
    if not arm:
        return None
    for relative in PREFLIGHT_CHECKER_RELATIVE_PATHS:
        candidate = Path(arm) / relative
        if candidate.is_file() and not candidate.is_symlink():
            return candidate.read_bytes()
    return None


def _domain_digest(domain: bytes, *parts: bytes) -> str:
    digest = hashlib.sha256()
    digest.update(domain)
    for index, part in enumerate(parts):
        if index:
            digest.update(b"\0")
        digest.update(part)
    return digest.hexdigest()


def candidate_revision_digest(candidate_revision: str) -> str:
    """Return the protocol digest for one parent-private exact Git revision."""
    if not isinstance(candidate_revision, str) or not GIT_OBJECT_ID_RE.fullmatch(
        candidate_revision
    ):
        raise ValueError("candidate revision must be a lowercase Git object ID")
    return _domain_digest(CANDIDATE_REVISION_DOMAIN, candidate_revision.encode("ascii"))


def containment_prebinding_projection(
    evidence: dict[str, Any], *, spec_id: str, run_id: str,
    candidate_digest: str,
) -> dict[str, Any]:
    """Build the closed canonical projection used before final evidence hashing."""
    if not isinstance(spec_id, str) or not spec_id or not isinstance(run_id, str) or not run_id:
        raise ValueError("spec and run identity are required")
    if not SHA256_HEX_RE.fullmatch(candidate_digest):
        raise ValueError("candidate revision digest must be lowercase SHA-256")
    excluded = evidence.get("excluded_paths")
    probes = evidence.get("report_reachability")
    if not isinstance(excluded, dict) or not isinstance(probes, list):
        raise ValueError("containment evidence is incomplete")
    excluded_set = sorted({
        path
        for values in excluded.values()
        if isinstance(values, list)
        for path in values
        if isinstance(path, str)
    })
    normalized_probes = sorted(
        (
            {"ref": item.get("ref"), "path": item.get("path"),
             "unreachable": item.get("unreachable")}
            for item in probes if isinstance(item, dict)
        ),
        key=lambda item: (str(item["ref"]), str(item["path"])),
    )
    projection = {
        "identity_schema_version": VERIFIER_IDENTITY_SCHEMA_VERSION,
        "spec_id": spec_id,
        "run_id": run_id,
        "candidate_revision_digest": candidate_digest,
        "synthetic_head_tree": evidence.get("head_tree"),
        "excluded_paths": excluded_set,
        "report_reachability": normalized_probes,
        "shared_object_database": evidence.get("shared_object_database"),
    }
    if not isinstance(projection["synthetic_head_tree"], str):
        raise ValueError("synthetic head tree is missing")
    if projection["shared_object_database"] is not False:
        raise ValueError("verifier surface shares an object database")
    if evidence.get(DOCUMENT_INTAKE_KEY) is not None:
        intake = evidence[DOCUMENT_INTAKE_KEY]
        if not isinstance(intake, dict) or not SHA256_HEX_RE.fullmatch(str(intake.get("manifest_sha256", ""))):
            raise ValueError("document intake binding is incomplete")
        if (not isinstance(intake.get("manifest"), dict)
                or hashlib.sha256(json.dumps(intake["manifest"], sort_keys=True, separators=(",", ":")).encode()).hexdigest() != intake["manifest_sha256"]
                or not isinstance(intake.get("object_probes"), list)
                or not isinstance(intake.get("retained_probes"), list)):
            raise ValueError("document intake manifest/probes are malformed")
        projection["document_intake_manifest_sha256"] = intake["manifest_sha256"]
        projection["document_intake_object_probes"] = intake.get("object_probes")
        projection["document_intake_retained_probes"] = intake.get("retained_probes")
    if 'source_review_contract' in evidence:
        from source_compliance import digest
        projection['source_review_contract_sha256'] = digest(evidence['source_review_contract'])
    if evidence.get('suite_capture') is not None:
        from suite_lanes import digest
        projection['suite_capture_sha256'] = digest(evidence['suite_capture'])
    if evidence.get('project_verifier') is not None:
        from verify_cli import parse_verifier
        binding = evidence['project_verifier']
        if (not isinstance(binding, dict) or set(binding) != {'contract', 'config_path', 'config_sha256'}
                or parse_verifier({'verifier': binding['contract']}) is None):
            raise ValueError('verify_dispatch_binding_invalid')
        projection['project_verifier_sha256'] = hashlib.sha256(
            json.dumps(binding, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if evidence.get('handoff_coverage') is not None:
        from handoff_coverage import digest
        coverage = evidence['handoff_coverage']
        if coverage.get('candidate_revision_digest') != candidate_digest or coverage.get('structural_only') is not True:
            raise ValueError('coverage_candidate_stale')
        projection['handoff_coverage_sha256'] = digest(coverage)
        projection['handoff_coverage_context_sha256'] = digest(evidence['handoff_coverage_context'])
    if evidence.get('risk_assessment') is not None:
        from risk_tier import _risk_json_hash
        assessment = evidence['risk_assessment']
        if (not isinstance(assessment, dict) or type(assessment.get('schema_version')) is not int
            or assessment['schema_version'] != 1 or not isinstance(assessment.get('context'), dict)
            or not isinstance(assessment.get('policy'), dict)
            or candidate_revision_digest(assessment['context'].get('head_ref', '')) != candidate_digest):
            raise ValueError('risk_assessment_binding_invalid')
        projection['risk_assessment_sha256'] = _risk_json_hash(assessment)
    if 'risk_review_assignment' in evidence:
        from risk_tier import risk_review_assignment_projection, _risk_json_hash
        risk_review_assignment_projection(evidence['risk_review_assignment'])
        if evidence.get('risk_assessment', {}).get('policy', {}).get('tier') != 'high':
            raise ValueError('risk_review_assignment_not_required')
        projection['risk_review_assignment_sha256'] = _risk_json_hash(evidence['risk_review_assignment'])
    return projection


def derive_verifier_identity(
    evidence: dict[str, Any], *, spec_id: str, run_id: str,
    candidate_revision: str,
) -> dict[str, str]:
    """Derive the three ordered digests for the split identity contract."""
    candidate_digest = candidate_revision_digest(candidate_revision)
    projection = containment_prebinding_projection(
        evidence, spec_id=spec_id, run_id=run_id,
        candidate_digest=candidate_digest,
    )
    canonical_projection = json.dumps(
        projection, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")
    binding_digest = _domain_digest(CONTAINMENT_BINDING_DOMAIN, canonical_projection)
    implementation_digest = _domain_digest(
        IMPLEMENTATION_HEAD_DOMAIN,
        candidate_digest.encode("ascii"),
        binding_digest.encode("ascii"),
    )
    return {
        "identity_schema_version": VERIFIER_IDENTITY_SCHEMA_VERSION,
        "candidate_revision_digest": candidate_digest,
        "containment_binding_digest": binding_digest,
        "implementation_head_digest": implementation_digest,
    }


def validate_prepared_dispatch_identity(
    *, dispatch_plan: dict[str, Any], containment_evidence: dict[str, Any],
    spec_id: str, run_id: str, candidate_revision: str,
) -> dict[str, str]:
    """Bind a prepared launch to its private capture; grant no verdict acceptance.

    No independent review or suite result exists before the verifier launches.
    Their final acceptance requirements remain in validate_dispatch_identity.
    """
    return _validate_dispatch_binding(dispatch_plan=dispatch_plan,
        containment_evidence=containment_evidence, verdict=None,
        spec_id=spec_id, run_id=run_id, candidate_revision=candidate_revision)


def validate_dispatch_identity(
    *, dispatch_plan: dict[str, Any], containment_evidence: dict[str, Any],
    verdict: dict[str, Any], spec_id: str, run_id: str,
    candidate_revision: str,
) -> dict[str, str]:
    """Validate final identity, independent source review and assigned suite proof."""
    if not isinstance(verdict, dict):
        raise ValueError("verifier final verdict must be an object")
    return _validate_dispatch_binding(dispatch_plan=dispatch_plan,
        containment_evidence=containment_evidence, verdict=verdict,
        spec_id=spec_id, run_id=run_id, candidate_revision=candidate_revision)


def _validate_dispatch_binding(
    *, dispatch_plan: dict[str, Any], containment_evidence: dict[str, Any],
    verdict: dict[str, Any] | None, spec_id: str, run_id: str,
    candidate_revision: str,
) -> dict[str, str]:
    """Shared binding checks; only the final entrypoint supplies a verdict."""
    final_verdict = verdict
    verdict = {} if verdict is None else verdict
    if containment_evidence.get('prehandoff_context') is not None:
        validate_prehandoff_evidence(containment_evidence, candidate_revision)
    identity = derive_verifier_identity(
        {
            key: value for key, value in containment_evidence.items()
            if key not in {
                "spec_id", "run_id", "identity_schema_version",
                "candidate_revision_digest", "containment_binding_digest",
                "implementation_head_digest",
            }
        },
        spec_id=spec_id,
        run_id=run_id,
        candidate_revision=candidate_revision,
    )
    if containment_evidence.get('handoff_coverage') is not None:
        from handoff_coverage import validate_bound
        coverage_context = containment_evidence['handoff_coverage_context']
        validate_bound(containment_evidence['handoff_coverage'], Path(coverage_context['repository']),
            candidate=candidate_revision, spec_id=spec_id, current_ref=coverage_context['current_ref'],
            authority_root=Path(coverage_context['authority_root']) if coverage_context['authority_root'] else None)
    evidence_bytes = (
        json.dumps(containment_evidence, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    evidence_sha = hashlib.sha256(evidence_bytes).hexdigest()
    surface_commits = containment_evidence.get("surface_commits")
    expected_head = (
        surface_commits.get("head") if isinstance(surface_commits, dict) else None
    )
    setup = containment_evidence.get('suite_environment')
    if setup is not None and (not isinstance(setup, Mapping) or dispatch_plan.get('suite_environment') != setup or setup.get('launch_allowed') is not True):
        raise ValueError('verifier setup environment unavailable or mismatched')
    from handoff_coverage import public_projection
    checks = (
        dispatch_plan.get('project_verifier') == (containment_evidence.get('project_verifier') or {}).get('contract'),
        dispatch_plan.get('prove_receipt_head_coordinate') == ('verifier-surface' if containment_evidence.get('project_verifier') else None),
        dispatch_plan.get('handoff_coverage') == public_projection(containment_evidence.get('handoff_coverage')),
        dispatch_plan.get(DOCUMENT_INTAKE_KEY) == containment_evidence.get(DOCUMENT_INTAKE_KEY),
        dispatch_plan.get("document_intake_contract") == _document_contract_binding(containment_evidence),
        dispatch_plan.get("ledger_head") == containment_evidence.get("ledger_head"),
        dispatch_plan.get("schema_version") == "2.0.0",
        dispatch_plan.get("identity_schema_version") == VERIFIER_IDENTITY_SCHEMA_VERSION,
        containment_evidence.get("identity_schema_version") == VERIFIER_IDENTITY_SCHEMA_VERSION,
        dispatch_plan.get("spec_id") == containment_evidence.get("spec_id") == spec_id,
        dispatch_plan.get("run_id") == containment_evidence.get("run_id") == run_id,
        dispatch_plan.get("head_commit") == expected_head,
        dispatch_plan.get("implementation_head_digest")
        == containment_evidence.get("implementation_head_digest")
        == identity["implementation_head_digest"],
        containment_evidence.get("candidate_revision_digest")
        == identity["candidate_revision_digest"],
        containment_evidence.get("containment_binding_digest")
        == identity["containment_binding_digest"],
        dispatch_plan.get("containment_evidence_sha256") == evidence_sha,
    )
    if final_verdict is not None:
        checks += (
            expected_head == verdict.get("head_commit"),
            identity["implementation_head_digest"] == verdict.get("implementation_head_digest"),
            verdict.get("identity_schema_version") == VERIFIER_IDENTITY_SCHEMA_VERSION,
            verdict.get("spec_id") == spec_id,
        )
    if not all(checks):
        raise ValueError("verifier dispatch identity mismatch")
    if 'risk_review_assignment' in containment_evidence:
        from risk_tier import risk_review_assignment_projection, _risk_json_hash
        assigned = risk_review_assignment_projection(containment_evidence['risk_review_assignment'])
        if _risk_json_hash(dispatch_plan.get('risk_review_assignment')) != _risk_json_hash(assigned):
            raise ValueError('risk_review_assignment_mismatch')
    elif 'risk_review_assignment' in dispatch_plan:
        raise ValueError('risk_review_assignment_unbound')
    if containment_evidence.get('source_review_contract') is not None:
        from source_compliance import digest, validate_verdict
        if digest(dispatch_plan.get('source_review_contract')) != digest(containment_evidence['source_review_contract']):
            raise ValueError('source_review_private_binding_changed')
        if final_verdict is not None:
            validate_verdict(dispatch_plan, verdict)
    suite_capture = containment_evidence.get('suite_capture')
    if suite_capture is not None:
        from suite_lanes import validate_capture, digest
        record = validate_capture(suite_capture, candidate_revision=candidate_revision,
            parent_root=_registered_main_capture_root(Path(suite_capture['source_root']), suite_capture['main_branch']))
        if (digest(dispatch_plan.get('suite_selection')) != digest(record)
                or dispatch_plan.get('suite_commands') != record['commands']
                or dispatch_plan.get('verification_lane') != record['verification_lane']):
            raise ValueError('suite_selection_binding_invalid')
        if final_verdict is not None and (
                digest(verdict.get('suite_selection')) != digest(record)
                or verdict.get('verification_lane') != record['verification_lane']):
            raise ValueError('suite_selection_binding_invalid')
    elif 'suite_selection' in dispatch_plan or 'verification_lane' in dispatch_plan:
        raise ValueError('suite_capture_required')
    assessment = containment_evidence.get('risk_assessment')
    if assessment is not None:
        from risk_tier import _risk_json_hash, validate_committed_risk
        if (not isinstance(dispatch_plan.get('risk_policy'), dict)
            or _risk_json_hash(dispatch_plan['risk_policy']) != _risk_json_hash(
                _public_risk_policy(assessment['policy'], dispatch_plan['head_commit']))
            or assessment['context'].get('spec_id') != spec_id):
            raise ValueError('risk_policy_assignment_mismatch')
        context = assessment['context']
        parent = _registered_main_capture_root(
            Path(context.get('parent_root') or context['source_repository']), context['main_branch'])
        validate_committed_risk(assessment, parent_root=parent, candidate_revision=candidate_revision)
    elif 'risk_policy' in dispatch_plan:
        raise ValueError('risk_policy_unbound')
    retained_history = containment_evidence.get('retained_capture_history')
    required_history = dispatch_plan.get('parent_capture_history_required', False)
    if type(required_history) is not bool or required_history != (retained_history is not None):
        raise ValueError('attestation_approval_mismatch: parent capture history binding missing')
    if retained_history is not None and verdict.get('verdict') == 'pass':
        _validate_retained_capture_history_binding(containment_evidence, retained_history,
            spec_id=spec_id, candidate_revision=candidate_revision)
    if 'attested_clauses' in dispatch_plan and not isinstance(dispatch_plan['attested_clauses'], dict):
        raise ValueError('attestation_approval_mismatch: invalid public clause mapping')
    capture = containment_evidence.get('attested_capture')
    declaration = containment_evidence.get('attested_evidence_declaration')
    if capture is not None or declaration is not None:
        if not isinstance(capture, dict) or not isinstance(declaration, dict):
            raise ValueError('attestation_approval_mismatch: missing private capture binding')
        expected = attested_clause_map(declaration.get('entries', ()))
        if not expected or dispatch_plan.get('attested_clauses') != expected:
            raise ValueError('attestation_approval_mismatch: public clauses differ from parent evidence')
        if 'verdict' in verdict:
            validate_parent_attested_verdict(containment_evidence, verdict,
                candidate_revision=candidate_revision, spec_id=spec_id, run_id=run_id)
    elif dispatch_plan.get('attested_clauses') or (isinstance(verdict.get('acs'), list) and any(
            isinstance(row, Mapping) and row.get('attested_clauses') not in (None, []) for row in verdict['acs'])):
        raise ValueError('attestation_approval_mismatch: undeclared attestation')
    return identity


try:
    from nightshift_verification.native_context import GitFootprint
except ImportError:  # Static-only standalone inspection; native calls require the bundle.
    @dataclass(frozen=True)
    class GitFootprint:
        """A read-only snapshot of the worktree assigned to a verifier.

        The caller supplies the worktree under test.  Deliberately accepting no
        parent-checkout argument prevents a dirty coordinator checkout from
        contaminating the verifier's footprint decision.
        """

        tree: str
        porcelain: str



def _force_add_tracked_paths(worktree: Path, paths: Iterable[str]) -> None:
    """Force-add exactly *paths* into *worktree*'s index (SPEC-342).

    Uses ``--pathspec-from-file``/``--pathspec-file-nul`` rather than a plain
    argv pathspec list for two reasons that a small fixture cannot surface but
    a real kit checkout (thousands of tracked paths) can: argv length limits
    (``ARG_MAX``), and paths whose bytes are not valid UTF-8 (materialized via
    ``surrogateescape`` upstream in ``_materialize_ref``, then round-tripped
    here through ``os.fsencode`` rather than a text-mode subprocess argv).
    """
    paths = list(paths)
    if not paths:
        return
    payload = b"\0".join(os.fsencode(path) for path in paths)
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=".pathspec")
    try:
        handle.write(payload)
        handle.close()
        result = subprocess.run(
            [
                "git", "-C", str(worktree), "add", "-f",
                f"--pathspec-from-file={handle.name}", "--pathspec-file-nul",
            ],
            capture_output=True, check=False, env=_git_environment(),
        )
        if result.returncode:
            raise RuntimeError(
                result.stderr.decode("utf-8", "replace").strip()
                or "git add -f --pathspec-from-file failed"
            )
    finally:
        os.unlink(handle.name)


def _run_git(worktree: Path, *args: str) -> str:
    from nightshift_verification.native_context import _run_git as implementation
    return implementation(worktree, *args)


def _git_bytes(repository: Path, *args: str) -> bytes:
    from nightshift_verification.native_context import _git_bytes as implementation
    return implementation(repository, *args)


def _git_environment(**extra: str) -> dict[str, str]:
    """Return a deterministic Git environment without ambient repository links."""

    from nightshift_verification.native_context import _git_environment as implementation
    return implementation(**extra)


def _normalise_repo_path(path: str) -> str:
    from nightshift_verification.native_context import _normalise_repo_path as implementation
    return implementation(path)


def is_verifier_report_path(path: str, *, explicit: Iterable[str] = ()) -> bool:
    """Return whether a tracked path carries worker/verifier conclusions."""
    normalised = _normalise_repo_path(path)
    exact = {_normalise_repo_path(item) for item in explicit}
    return normalised in exact or normalised.startswith(VERIFIER_REPORT_ROOTS)


def is_verifier_metrics_path(path: str) -> bool:
    """Return whether a tracked path is a per-run metrics artifact.

    Unlike reports, metrics have no explicit-report analogue and no blanket
    withholding: every metrics path stays reachable unless it is separately
    identified as belonging to the spec under verification.
    """
    normalised = _normalise_repo_path(path)
    return normalised.startswith(VERIFIER_METRICS_ROOTS) and normalised.endswith(".yaml")


def normalise_spec_identity(spec_id: str) -> str:
    """Return the spec identity used to scope same-spec containment.

    Deliberately strict and deliberately raising.  Same-spec exclusion cannot be
    computed without an identity to compare against, and SPEC-239 R5 requires that
    case to fail closed rather than emit a surface with the weaker guarantee.
    """
    candidate = spec_id.strip() if isinstance(spec_id, str) else ""
    if not SPEC_IDENTITY_RE.fullmatch(candidate):
        raise ValueError(
            "same-spec containment requires a spec identifier, got: " f"{spec_id!r}"
        )
    return candidate


def _git_batch_blobs(repository: Path, object_ids: Iterable[str]) -> dict[str, bytes]:
    """Read many blobs through one ``git cat-file --batch`` process.

    Content-based same-spec detection reads every tracked report at both refs, and
    the dispatch boundary recomputes it.  One subprocess per blob would put several
    hundred process spawns on the live dispatch path of a repository that already
    carries ~180 reports, several of them tens of kilobytes.
    """
    ids = sorted({object_id for object_id in object_ids})
    if not ids:
        return {}
    result = subprocess.run(
        ["git", "-C", str(repository), "cat-file", "--batch"],
        input=("\n".join(ids) + "\n").encode("ascii"),
        capture_output=True,
        check=False,
        env=_git_environment(),
    )
    if result.returncode:
        raise RuntimeError(
            result.stderr.decode("utf-8", "replace").strip()
            or "git cat-file --batch failed"
        )
    bodies: dict[str, bytes] = {}
    stream = result.stdout
    offset = 0
    for _ in ids:
        newline = stream.find(b"\n", offset)
        if newline < 0:
            raise RuntimeError("truncated git cat-file --batch stream")
        header = stream[offset:newline].decode("ascii", "replace").split()
        if len(header) != 3 or header[1] != "blob":
            raise RuntimeError(f"unexpected git cat-file --batch record: {header}")
        size = int(header[2])
        start = newline + 1
        bodies[header[0]] = stream[start:start + size]
        offset = start + size + 1
    if set(bodies) != set(ids):
        raise RuntimeError("git cat-file --batch did not return every requested blob")
    return bodies


def same_spec_report_exclusions(
    source_repository: Path,
    *,
    spec_id: str,
    report_objects: dict[str, dict[str, str]],
) -> dict[str, str]:
    """Return ``{path: rule}`` for tracked reports that identify *spec_id*.

    Two rules, recorded separately so containment evidence stays auditable.
    ``path`` catches the ordinary sibling — ``…-SPEC-235-001-unblock4.md`` — and
    ``content`` catches the report whose filename says nothing but whose body
    discusses the spec under verification.

    Matching is substring, not exact-token, and that asymmetry is intentional.
    Verifying ``SPEC-235`` withholds ``SPEC-235-001``'s reports as well; verifying
    ``SPEC-235-001`` does not withhold ``SPEC-235``'s by path, and relies on the
    content rule for the ones that actually discuss it.  Over-exclusion costs
    reachability only for *related* specs, while R3's fixture guarantee is scoped
    to unrelated ones.
    """
    token = normalise_spec_identity(spec_id).lower().encode("utf-8")
    rules: dict[str, str] = {}
    by_object: dict[str, set[str]] = {}
    for objects in report_objects.values():
        for path, object_id in objects.items():
            if token in path.lower().encode("utf-8"):
                rules[path] = "path"
            else:
                by_object.setdefault(object_id, set()).add(path)
    pending = {
        object_id: paths
        for object_id, paths in by_object.items()
        if any(path not in rules for path in paths)
    }
    bodies = _git_batch_blobs(source_repository, pending)
    for object_id, paths in sorted(pending.items()):
        if token in bodies[object_id].lower():
            for path in paths:
                rules.setdefault(path, "content")
    return dict(sorted(rules.items()))


class DeclaredInputRefusal(ValueError):
    """One predeclared external input that may not be materialized (SPEC-288 R3).

    Carries the declaration, a stable machine reason, and the human detail, so a
    refusal is never a bare "escapes" and never a silent skip. ``records`` holds
    the containment-evidence rows computed up to and including the refusal, so the
    caller can persist refusal evidence before failing the dispatch closed (R4).
    """

    def __init__(
        self, declaration: str, reason: str, detail: str,
        *, records: list[dict[str, Any]] | None = None,
    ) -> None:
        self.declaration = declaration
        self.reason = reason
        self.detail = detail
        self.records = records or []
        super().__init__(
            f"declared external input refused: {declaration!r} [{reason}] {detail}"
        )


@dataclass(frozen=True)
class ProjectedInputFile:
    """One byte-exact projection target inside the verifier surface."""

    path: str
    body: bytes


@dataclass(frozen=True)
class ResolvedExternalInput:
    """One admitted declaration: its evidence row and its projected bytes."""

    record: dict[str, Any]
    files: tuple[ProjectedInputFile, ...]


def _unquote_yaml_scalar(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        return text[1:-1].strip()
    return re.sub(r"\s+#.*$", "", text).strip()


def _spec_frontmatter(spec_text: str) -> str:
    lines = spec_text.splitlines()
    if not lines or lines[0].strip() != "---":
        return ""
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            return "\n".join(lines[1:index])
    return ""


def spec_required_inputs(spec_text: str) -> list[str]:
    """Return ``context.required_inputs`` from one spec's frontmatter.

    A deliberately small reader rather than a YAML dependency: this module already
    runs in deployed installs that may not carry PyYAML, and the declaration it
    must read is a flat list of scalars under one nested key. Anything it cannot
    read is simply not a declaration, which fails closed — an entry this parser
    drops is an entry that grants no evidence authority.
    """
    block: list[str] = []
    inside = False
    for line in _spec_frontmatter(spec_text).splitlines():
        if not inside:
            inside = line.rstrip() == "context:"
            continue
        if line.strip() and not line.startswith((" ", "\t")):
            break
        block.append(line)
    items: list[str] = []
    collecting = False
    for line in block:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if collecting:
            if stripped.startswith("- "):
                items.append(_unquote_yaml_scalar(stripped[2:]))
                continue
            collecting = False
        match = re.fullmatch(r"required_inputs:\s*(.*)", stripped)
        if match is None:
            continue
        inline = match.group(1).strip()
        if inline.startswith("[") and inline.endswith("]"):
            items.extend(
                _unquote_yaml_scalar(part)
                for part in inline[1:-1].split(",")
                if part.strip()
            )
        elif not inline:
            collecting = True
    return [item for item in items if item]


def declared_external_inputs(spec_text: str) -> list[str]:
    """Return the external-evidence declarations, in declaration order."""
    return [
        item for item in spec_required_inputs(spec_text)
        if item.startswith(EXTERNAL_INPUT_PREFIX)
    ]


def resolve_declared_attested_evidence(
    source_repository: Path, *, baseline_ref: str, head_ref: str, spec_path: str | None,
) -> dict[str, Any] | None:
    """Compare the fourth declaration kind at exact committed verifier arms.

    This records declaration identity only, never approval, capture validity or
    permission to accept an attested clause. The parent retains this record.
    """
    if spec_path is None:
        return None
    import yaml
    from spec_frontmatter import normalize_attested_evidence, attested_evidence_sha256, AttestedEvidenceError

    relative = _normalise_repo_path(spec_path)
    arms = {}
    for label, ref in (("baseline", baseline_ref), ("head", head_ref)):
        text = _blob_text_at_ref(source_repository, ref, relative) or ""
        try:
            fm = yaml.safe_load(_spec_frontmatter(text))
        except yaml.YAMLError as error:
            raise DeclaredInputRefusal('attested_evidence', 'attestation_declaration_invalid',
                                       'unreadable committed spec frontmatter') from error
        if fm is None:
            fm = {}
        if not isinstance(fm, dict):
            raise DeclaredInputRefusal('attested_evidence', 'attestation_declaration_invalid',
                                       'committed spec frontmatter must be a mapping')
        arms[label] = (fm, text)
    if arms['baseline'][0].get('attested_evidence', []) != arms['head'][0].get('attested_evidence', []):
        raise DeclaredInputRefusal('attested_evidence', 'declaration_not_identical',
            f'attested_evidence in {relative} differs between verifier arms; a candidate cannot change its own evidence declaration')
    normalized = []
    for fm, text in arms.values():
        try:
            normalized.append(normalize_attested_evidence(fm, text))
        except AttestedEvidenceError as error:
            raise DeclaredInputRefusal('attested_evidence', error.reason, error.detail) from error
    if not normalized[1]:
        return None
    return {'spec_path': relative, 'declaration_sha256': attested_evidence_sha256(normalized[1]),
            'entries': list(normalized[1])}


def required_external_input_findings(frontmatter: Mapping[str, Any]) -> list[str]:
    """Validate the explicit mandatory subset; ordinary paths are unchanged."""
    context = frontmatter.get("context")
    if not isinstance(context, dict) or "required_external_inputs" not in context:
        return []
    required = context["required_external_inputs"]
    declared = context.get("required_inputs")
    if declared is None:
        declared = []
    if (not isinstance(required, list)
            or any(not isinstance(item, str) or not item.startswith(EXTERNAL_INPUT_PREFIX)
                   for item in required)
            or len(set(required)) != len(required)
            or not isinstance(declared, list)
            or any(not isinstance(item, str) for item in declared)):
        return ["required_external_inputs_schema"]
    if any(item not in declared for item in required):
        return ["required_external_declaration_missing"]
    return []


def verifier_input_readiness(
    project_root: Path, spec_file: Path, *, baseline_ref: str = "HEAD",
    expected: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only, launch-time eligibility using the existing pinned resolver.

    The returned object is privacy safe and carries no acceptance authority.
    Call again at launch, optionally comparing a previous binding. Final dispatch
    independently resolves both arms and retains its declaration-equality gate.
    """
    import yaml

    def refused(reason: str, category: str = "project_setup") -> dict[str, Any]:
        return {"schema_version": 1, "eligible": False, "reason": reason,
                "category": category, "inputs": []}

    try:
        root = project_root.resolve()
        path = spec_file.resolve().relative_to(root).as_posix()
        current_text = spec_file.read_text(encoding="utf-8")
        current = yaml.safe_load(_spec_frontmatter(current_text)) or {}
        if not isinstance(current, dict):
            return refused("required_external_inputs_schema")
        def has_external(fm):
            ctx = fm.get("context")
            if not isinstance(ctx, dict):
                return False
            values = ctx.get("required_inputs")
            return ("required_external_inputs" in ctx
                    or isinstance(values, list) and any(
                        isinstance(item, str) and item.startswith(EXTERNAL_INPUT_PREFIX)
                        for item in values))
        selected = has_external(current)
        if not selected:
            # A working edit removing all declarations cannot impersonate legacy.
            try:
                old = _blob_text_at_ref(root, baseline_ref, path)
                old_fm = yaml.safe_load(_spec_frontmatter(old or "")) or {}
                selected = isinstance(old_fm, dict) and has_external(old_fm)
            except (RuntimeError, ValueError):
                pass  # Legacy non-Git fixtures retain their local-input contract.
        if not selected:
            return {"schema_version": 1, "eligible": True, "reason": "not_required",
                    "category": "eligibility", "inputs": []}
        problems = required_external_input_findings(current)
        if problems:
            return refused(problems[0])
        baseline = _run_git(root, "rev-parse", "--verify", baseline_ref + "^{commit}").strip()
        committed_text = _blob_text_at_ref(root, baseline, path)
        if committed_text is None:
            return refused("spec_baseline_missing")
        committed = yaml.safe_load(_spec_frontmatter(committed_text)) or {}
        problems = required_external_input_findings(committed)
        if problems:
            return refused(problems[0])
        def requirements(fm):
            ctx = fm.get("context") or {}
            return {key: ctx.get(key) or [] for key in ("required_inputs", "required_external_inputs")}
        if (current.get("id") != committed.get("id")
                or requirements(current) != requirements(committed)
                or declared_external_inputs(current_text) != declared_external_inputs(committed_text)):
            return refused("spec_binding_changed")
        # Reject unsupported declaration spellings that the deployed flat parser
        # cannot read; a mandatory YAML value must never silently disappear.
        declared = [item for item in requirements(committed)["required_inputs"]
                    if isinstance(item, str) and item.startswith(EXTERNAL_INPUT_PREFIX)]
        if declared != declared_external_inputs(committed_text):
            return refused("required_external_inputs_schema")
        _, records = resolve_declared_external_inputs(
            root, baseline_ref=baseline, head_ref=baseline, spec_path=path,
            spec_id=str(committed.get("id", "")))
        inputs = external_input_manifest(records)["inputs"]
        binding = {"project": str(root), "spec_path": path, "baseline": baseline,
                   "spec_sha256": hashlib.sha256(committed_text.encode()).hexdigest(),
                   "requirements": requirements(committed), "inputs": inputs,
                   "resolver_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
        digest = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
        if expected is not None and (not expected.get("eligible")
                                     or expected.get("binding_sha256") != digest):
            return refused("input_binding_changed", "source_availability")
        return {"schema_version": 1, "eligible": True, "reason": "eligible",
                "category": "eligibility", "spec_path": path, "baseline_commit": baseline,
                "binding_sha256": digest, "inputs": inputs}
    except DeclaredInputRefusal as exc:
        # Never echo declaration/detail: both may contain private host locators.
        return refused(exc.reason, "source_availability")
    except (OSError, ValueError, TypeError, RuntimeError, yaml.YAMLError):
        return refused("input_readiness_unavailable", "source_availability")


def _blob_text_at_ref(repository: Path, ref: str, path: str) -> str | None:
    """Return one tracked file's text at *ref*, or None when it is not a blob."""
    probe = subprocess.run(
        ["git", "-C", str(repository), "cat-file", "-t", f"{ref}:{path}"],
        capture_output=True, check=False, env=_git_environment(),
    )
    if probe.returncode or probe.stdout.decode("ascii", "replace").strip() != "blob":
        return None
    return _git_bytes(repository, "cat-file", "blob", f"{ref}:{path}").decode(
        "utf-8", "surrogateescape"
    )


def _tracked_entries(repository: Path, ref: str) -> dict[str, tuple[str, str]]:
    """Return ``{path: (mode, object_id)}`` for every tracked entry at *ref*."""
    entries: dict[str, tuple[str, str]] = {}
    for raw in _git_bytes(repository, "ls-tree", "-rz", ref).split(b"\0"):
        if not raw:
            continue
        metadata, raw_path = raw.split(b"\t", 1)
        mode, _kind, object_id = metadata.decode("ascii").split()
        entries[raw_path.decode("utf-8", "surrogateescape")] = (mode, object_id)
    return entries


def _external_source_identity(repository: Path) -> str:
    """Return a host-path-free identity for one external source repository.

    Derived from the repository's root commit(s), so the same repository yields
    the same identity from any checkout location and the identity discloses no
    filesystem path to the verifier (R2/R4).
    """
    roots = sorted(_run_git(repository, "rev-list", "--max-parents=0", "HEAD").split())
    if not roots:
        raise ValueError("external source repository has no commits")
    return _domain_digest(
        EXTERNAL_SOURCE_DOMAIN, *(root.encode("ascii") for root in roots)
    )[:16]


def _refuse(declaration: str, reason: str, detail: str) -> DeclaredInputRefusal:
    return DeclaredInputRefusal(declaration, reason, detail)


def _resolve_declared_root(declaration: str, raw_root: str, project_root: Path) -> Path:
    """Resolve the *repository-root component* of a declaration (SPEC-289 R1).

    A stored spec may not carry a literal host path -- SPEC-071 rejects one as a
    leak -- so the only portable spelling of a source repository is an anchored
    token such as ``{{ARGO_HOME}}/...``. SPEC-288 expanded ``~`` and nothing else,
    which made that spelling refusable as "not a Git repository" and left no form
    that both gates accept. Resolution therefore goes through the same
    ``path_vars`` primitive the validator's vocabulary comes from, in fail-closed
    ``execute`` mode, against *project_root* -- never ``Path.home()``, never the
    ambient working directory.

    Scope is deliberately the root component only: the repository-relative half of
    the declaration has already passed the absolute/traversal checks as a literal
    string and is never token-expanded, so no anchor can move a member outside the
    repository it was declared against.

    Every failure is a refusal, named ``anchor_resolution`` so it is not confused
    with a resolved root that turns out not to be a repository, and every detail is
    built from the *declared* text: a refusal record must not publish the host path
    an anchor would have resolved to.
    """
    if "{{" not in raw_root:
        # Unanchored declaration: SPEC-288 behaviour, byte for byte.
        return Path(os.path.expanduser(raw_root))
    if path_vars is None:  # pragma: no cover - incomplete install
        raise _refuse(
            declaration, "anchor_resolution",
            f"declared source repository {raw_root!r} is anchored, but this install "
            "has no path_vars module to resolve it",
        )
    try:
        resolved = path_vars.resolve(raw_root, project_root, mode="execute")
    except path_vars.ResolutionError as exc:
        raise _refuse(
            declaration, "anchor_resolution",
            f"declared source repository {raw_root!r} names anchor "
            f"{{{{{exc.token}}}}}, which does not resolve from the subject project root",
        ) from exc
    except Exception as exc:  # noqa: BLE001 - any resolver failure fails closed
        raise _refuse(
            declaration, "anchor_resolution",
            f"declared source repository {raw_root!r} could not be resolved",
        ) from exc
    if "{{" in resolved:
        # ``path_vars`` leaves tokens inside code fences/spans verbatim. A root
        # that survives resolution with a token still in it is not an anchor, and
        # admitting it literally would be the inline-token escape hatch R4 forbids.
        raise _refuse(
            declaration, "anchor_resolution",
            f"declared source repository {raw_root!r} still holds an unresolved "
            "token after anchor resolution",
        )
    return Path(os.path.expanduser(resolved))


def _resolve_one_declaration(
    declaration: str, *, spec_id: str, report_paths: Iterable[str],
    total_bytes: int, project_root: Path,
) -> ResolvedExternalInput:
    """Resolve one declaration to pinned, projectable bytes, or refuse it.

    Every exit that is not an admission raises :class:`DeclaredInputRefusal` with
    a distinct reason. Declaration alone never overrides containment: the
    same-spec and report-root rules are applied first, so a declared own report is
    refused *as* an own report rather than admitted because it was declared (R3).

    SPEC-289 adds one seam and moves nothing else: the repository-root component is
    resolved through ``path_vars`` against *project_root* where SPEC-288 called
    ``os.path.expanduser``. It sits after the containment rules and before the
    first source read, so an anchor can neither buy its way past same-spec
    withholding nor cause a byte to be read before it is known to be resolvable.
    """
    value = declaration[len(EXTERNAL_INPUT_PREFIX):].strip()
    if EXTERNAL_INPUT_SEPARATOR not in value:
        raise _refuse(
            declaration, "malformed_declaration",
            f"expected {EXTERNAL_INPUT_PREFIX}<repository-root>"
            f"{EXTERNAL_INPUT_SEPARATOR}<repository-relative-path>",
        )
    raw_root, raw_path = value.split(EXTERNAL_INPUT_SEPARATOR, 1)
    raw_root, raw_path = raw_root.strip(), raw_path.strip()
    if not raw_root or not raw_path:
        raise _refuse(declaration, "malformed_declaration", "empty repository root or path")
    if PurePosixPath(raw_path).is_absolute():
        raise _refuse(
            declaration, "absolute_path_escapes_source_repository",
            f"declared path {raw_path!r} is absolute and therefore names content "
            "outside its declared source repository",
        )
    if ".." in PurePosixPath(raw_path).parts:
        raise _refuse(
            declaration, "path_traversal",
            f"declared path {raw_path!r} traverses out of its source repository",
        )
    try:
        relative_path = _normalise_repo_path(raw_path)
    except ValueError as exc:
        raise _refuse(declaration, "path_traversal", str(exc)) from exc

    token = normalise_spec_identity(spec_id).lower()
    if token in relative_path.lower():
        raise _refuse(
            declaration, "same_spec_report",
            f"declared path {relative_path!r} identifies the spec under "
            "verification; declaration does not override same-spec containment",
        )
    if is_verifier_report_path(relative_path, explicit=report_paths):
        raise _refuse(
            declaration, "report_root",
            f"declared path {relative_path!r} lies in a withheld report root",
        )

    root = _resolve_declared_root(declaration, raw_root, project_root)
    if not root.is_absolute():
        raise _refuse(
            declaration, "not_a_git_repository",
            f"declared source repository {raw_root!r} is not an absolute path",
        )
    if not root.is_dir():
        raise _refuse(
            declaration, "not_a_git_repository",
            f"declared source repository {raw_root!r} is not a directory",
        )
    try:
        toplevel = Path(_run_git(root, "rev-parse", "--show-toplevel").strip()).resolve()
    except Exception as exc:  # noqa: BLE001 - any git failure is the same refusal
        raise _refuse(
            declaration, "not_a_git_repository",
            f"declared source repository {raw_root!r} is not a Git repository",
        ) from exc
    if toplevel != root.resolve():
        raise _refuse(
            declaration, "not_a_git_repository",
            f"declared source repository {raw_root!r} is not a repository root",
        )

    absolute = root / relative_path
    if absolute.is_symlink() or any(
        (root / PurePosixPath(relative_path).parents[index]).is_symlink()
        for index in range(len(PurePosixPath(relative_path).parents) - 1)
    ):
        raise _refuse(
            declaration, "symlink",
            f"declared path {relative_path!r} is, or is reached through, a symlink",
        )

    if _source_claim_is_live(root, absolute) is True:
        raise _refuse(declaration, 'live_session',
            'a process-proofed coordinator session holds an unexpired source claim')

    entries = _tracked_entries(root, "HEAD")
    prefix = '' if relative_path == '.' else relative_path + "/"
    members = {
        path: entry for path, entry in entries.items() if path.startswith(prefix)
    }
    if relative_path not in entries and not members:
        raise _refuse(
            declaration,
            "untracked" if absolute.exists() else "missing",
            f"declared path {relative_path!r} is "
            + ("not tracked at HEAD" if absolute.exists() else "absent"),
        )
    status = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain=v1", "--untracked-files=all",
         "--", relative_path],
        capture_output=True, check=False, env=_git_environment(),
    )
    if status.returncode:
        raise _refuse(declaration, "mutable", "could not read source repository status")
    dirt = [line for line in status.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
    if dirt:
        untracked = [line for line in dirt if line.startswith("??")]
        raise _refuse(
            declaration,
            "untracked_member" if untracked and relative_path not in entries else "mutable",
            f"declared path {relative_path!r} is not immutable at HEAD: "
            f"{(untracked or dirt)[0]}",
        )

    identity = _external_source_identity(root)
    commit = _run_git(root, "rev-parse", "--verify", "HEAD^{commit}").strip()
    namespace = f"{EXTERNAL_INPUT_NAMESPACE}/{identity}"
    selected = (
        {relative_path: entries[relative_path]} if relative_path in entries else members
    )
    kind = "file" if relative_path in entries else "directory"
    if kind == "directory" and len(selected) > EXTERNAL_INPUT_MAX_MEMBERS:
        raise _refuse(
            declaration, "directory_bounds_exceeded",
            f"declared directory {relative_path!r} has {len(selected)} tracked members, "
            f"over the {EXTERNAL_INPUT_MAX_MEMBERS} bound",
        )
    files: list[ProjectedInputFile] = []
    member_records: list[dict[str, Any]] = []
    running = total_bytes
    for path, (mode, object_id) in sorted(selected.items()):
        if relative_path == '.' and (token in path.lower() or is_verifier_report_path(path, explicit=report_paths)):
            raise _refuse(declaration, 'report_root',
                'whole-repository selection contains withheld report or same-spec paths')
        if mode == "120000":
            raise _refuse(
                declaration, "symlink_member" if kind == "directory" else "symlink",
                f"tracked entry {path!r} is a symlink and may not be projected",
            )
        if mode not in {"100644", "100755"}:
            raise _refuse(
                declaration, "unsupported_entry_type",
                f"tracked entry {path!r} has unsupported mode {mode}",
            )
        body = _git_bytes(root, "cat-file", "blob", object_id)
        running += len(body)
        if running > EXTERNAL_INPUT_MAX_BYTES:
            raise _refuse(
                declaration, "directory_bounds_exceeded",
                f"declared inputs exceed the {EXTERNAL_INPUT_MAX_BYTES}-byte projection bound",
            )
        if is_verifier_metrics_path(path) and token.encode("utf-8") in body.lower():
            raise _refuse(
                declaration, "same_spec_content",
                f"tracked entry {path!r} is a metrics artifact whose content "
                "identifies the spec under verification",
            )
        files.append(ProjectedInputFile(path=f"{namespace}/{path}", body=body))
        member_records.append({
            "source_path": path,
            "object_id": object_id,
            "projected_path": f"{namespace}/{path}",
            "sha256": hashlib.sha256(body).hexdigest(),
            "byte_count": len(body),
        })
    record: dict[str, Any] = {
        "declaration": declaration,
        "source_repository": str(root.resolve()),
        "source_repository_id": identity,
        "source_commit": commit,
        "source_path": relative_path,
        "kind": kind,
        "object_id": _run_git(root, "rev-parse", 'HEAD^{tree}' if relative_path == '.' else f"HEAD:{relative_path}").strip(),
        "projected_path": namespace if relative_path == '.' else f"{namespace}/{relative_path}",
        "byte_count": sum(member["byte_count"] for member in member_records),
        "handling": "admitted",
    }
    if kind == "file":
        record["sha256"] = member_records[0]["sha256"]
    else:
        record["member_count"] = len(member_records)
        record["members"] = member_records
    return ResolvedExternalInput(record=record, files=tuple(files))


def resolve_declared_external_inputs(
    source_repository: Path,
    *,
    baseline_ref: str,
    head_ref: str,
    spec_path: str | None,
    spec_id: str,
    report_paths: Iterable[str] = (),
) -> tuple[list[ResolvedExternalInput], list[dict[str, Any]]]:
    """Resolve the spec's declared external inputs for one dispatch (R1/R2/R3).

    The declaration is read from the *spec file as committed at each verifier
    arm*, never from the working tree. Both arms must carry the identical
    external-evidence declaration list: a candidate that adds, changes, or removes
    one during its own run gains no evidence authority, and the disagreement is
    refused before a surface exists rather than resolved in either arm's favour.

    Entries without the ``external-evidence:`` marker are ordinary upstream-artifact
    declarations. They are left exactly as they were before SPEC-288 — not resolved,
    not projected, not recorded — so a dispatch that declares no external evidence
    is unchanged in every observable way.

    *source_repository* is also the anchor-resolution context for SPEC-289: it is
    the subject project root this dispatch was constructed against. It is derived
    here rather than passed in, deliberately — the surface build and the after-the-
    fact re-derivation that compares against the recorded rows both enter through
    this function, and a resolution context they could supply separately is one
    they could supply differently.
    """
    if spec_path is None:
        return [], []
    normalized_spec_path = _normalise_repo_path(spec_path)
    baseline_text = _blob_text_at_ref(source_repository, baseline_ref, normalized_spec_path)
    head_text = _blob_text_at_ref(source_repository, head_ref, normalized_spec_path)
    baseline_declarations = declared_external_inputs(baseline_text or "")
    head_declarations = declared_external_inputs(head_text or "")
    if baseline_declarations != head_declarations:
        raise DeclaredInputRefusal(
            json.dumps(
                {"baseline": baseline_declarations, "head": head_declarations},
                sort_keys=True,
            ),
            "declaration_not_identical",
            f"external-evidence declarations in {normalized_spec_path} differ between "
            "the verifier arms; a candidate may not change its own spec's declared "
            "inputs during its run",
            records=[{
                "declaration": declaration,
                "handling": "refused",
                "reason": "declaration_not_identical",
                "arm": arm,
            } for arm, declarations in (
                ("baseline", baseline_declarations), ("head", head_declarations)
            ) for declaration in declarations],
        )
    resolved: list[ResolvedExternalInput] = []
    records: list[dict[str, Any]] = []
    total = 0
    for declaration in baseline_declarations:
        try:
            item = _resolve_one_declaration(
                declaration, spec_id=spec_id, report_paths=report_paths,
                total_bytes=total, project_root=source_repository,
            )
        except DeclaredInputRefusal as refusal:
            refusal.records = records + [{
                "declaration": refusal.declaration,
                "handling": "refused",
                "reason": refusal.reason,
                "detail": refusal.detail,
            }]
            raise
        total += int(item.record["byte_count"])
        claimed = {
            projected.path for earlier in resolved for projected in earlier.files
        } & {projected.path for projected in item.files}
        if claimed:
            # Two declarations that project to the same path -- a directory and a
            # file inside it, most plausibly. Caught here, before the destination
            # exists, rather than mid-materialization: a refusal must never leave a
            # half-built surface behind.
            refusal = _refuse(
                declaration, "projection_collision",
                f"declaration projects to {sorted(claimed)[0]!r}, which an earlier "
                "declaration already claims",
            )
            refusal.records = records + [{
                "declaration": refusal.declaration,
                "handling": "refused",
                "reason": refusal.reason,
                "detail": refusal.detail,
            }]
            raise refusal
        resolved.append(item)
        records.append(item.record)
    if resolved:
        for label, ref in (("baseline", baseline_ref), ("head", head_ref)):
            colliding = sorted(
                path for path in _tracked_entries(source_repository, ref)
                if path == EXTERNAL_INPUT_NAMESPACE
                or path.startswith(EXTERNAL_INPUT_NAMESPACE + "/")
            )
            if colliding:
                raise DeclaredInputRefusal(
                    baseline_declarations[0], "namespace_collision",
                    f"the subject repository tracks {colliding[0]!r} at {label}, which "
                    f"would collide with the projected evidence namespace",
                    records=records,
                )
    return resolved, records


def external_input_manifest(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the verifier-visible manifest for projected external evidence (R4).

    Deliberately a *sanitized* view of the same rows the parent records: the
    declaration string and the source repository's filesystem location are dropped,
    because neither is needed to tell a projection from native subject-repository
    content, and a host path in the surface is exactly what this mechanism must
    never hand a verifier.
    """
    return {
        "schema_version": "1.0.0",
        "namespace": EXTERNAL_INPUT_NAMESPACE,
        "note": (
            "Files under this namespace are byte-exact projections of tracked, "
            "committed content from another repository, declared in advance by "
            "this spec's context.required_inputs and identical at both verifier "
            "arms. They are not part of the subject repository under verification."
        ),
        "inputs": [
            {
                key: value for key, value in record.items()
                if key not in {"declaration", "source_repository"}
            }
            for record in records
            if record.get("handling") == "admitted"
        ],
    }


def declared_preflight_proofs(spec_text: str) -> list[str]:
    """Return the ``preflight-proof:`` declarations in ``context.required_inputs``."""
    return [
        item for item in spec_required_inputs(spec_text)
        if item.startswith(PREFLIGHT_PROOF_PREFIX)
    ]


def resolve_declared_preflight_proofs(
    source_repository: Path, *, baseline_ref: str, head_ref: str, spec_path: str | None,
) -> list[str]:
    """Return the spec's preflight-proof declarations, identical at both arms (R2).

    Same rule as external evidence: a candidate that adds, changes, or removes the
    declaration during its own run gains no evidence authority, so a disagreement
    between the arms is refused before any surface exists.
    """
    if spec_path is None:
        return []
    normalized = _normalise_repo_path(spec_path)
    baseline = declared_preflight_proofs(
        _blob_text_at_ref(source_repository, baseline_ref, normalized) or ""
    )
    head = declared_preflight_proofs(
        _blob_text_at_ref(source_repository, head_ref, normalized) or ""
    )
    if baseline != head:
        raise DeclaredInputRefusal(
            json.dumps({"baseline": baseline, "head": head}, sort_keys=True),
            "declaration_not_identical",
            f"preflight-proof declarations in {normalized} differ between the verifier "
            "arms; a candidate may not change its own spec's declared proof",
        )
    return baseline


def _contained_retained_path(source_repository: Path, raw_path: str) -> tuple[str, Path] | None:
    """Return a project-relative path and file for a declared retained result.

    None unless the path is relative, free of traversal, and neither it nor any
    parent is a symlink, so the parent never reads outside the source repository.
    """
    if not raw_path or PurePosixPath(raw_path.replace("\\", "/")).is_absolute():
        return None
    try:
        relative = _normalise_repo_path(raw_path)
    except ValueError:
        return None
    root = source_repository.resolve()
    parts = PurePosixPath(relative).parts
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink():
            return None
    if not _within_surface(current.resolve(), root):
        return None
    return relative, current


def resolve_preflight_proof(
    source_repository: Path, declarations: list[str], *, reference_sha256: str | None,
) -> tuple[dict[str, Any], dict[str, Any], bytes]:
    """Build the sanitized proof document for one declared retained preflight result.

    Returns ``(document, evidence_record, projected_bytes)``. Only a closed,
    parsed projection ever leaves this function (never the retained bytes, a host
    path, or the raw candidate revision), and a proof that cannot be established
    is *reported* with a stable reason rather than refused, so the verifier can
    answer ``unverifiable`` (R4). ``reference_sha256`` is the digest the parent
    recorded for the retained result out of band; the author's own summary is not
    a reference, and without one the result is unverifiable.
    """
    retrieval = "ok"
    declared_path: str | None = None
    result_digest: str | None = None
    projection: dict[str, Any] | None = None
    bound_digest: str | None = None
    if len(declarations) != 1:
        retrieval = "declaration_invalid"
    else:
        contained = _contained_retained_path(
            source_repository, declarations[0][len(PREFLIGHT_PROOF_PREFIX):].strip()
        )
        if contained is None:
            retrieval = "path_not_contained"
        else:
            declared_path, target = contained
            if not target.is_file():
                retrieval = "missing"
            elif target.stat().st_size > PREFLIGHT_PROOF_MAX_BYTES:
                retrieval = "malformed"
            else:
                body = target.read_bytes()
                observed = hashlib.sha256(body).hexdigest()
                if reference_sha256 is None:
                    retrieval = "no_reference_digest"
                elif observed != reference_sha256:
                    retrieval = "digest_mismatch"
                else:
                    try:
                        if _preflight_projection is None:
                            raise ValueError("preflight projection is unavailable")
                        projection = _preflight_projection(
                            json.loads(body.decode("utf-8")), result_sha256=observed
                        )
                        result_digest = observed
                        head = projection.pop("repository_head", None)
                        bound_digest = candidate_revision_digest(head) if head else None
                    except (ValueError, UnicodeDecodeError):
                        retrieval, projection, result_digest = "malformed", None, None
    document = {
        "schema_version": PREFLIGHT_PROOF_SCHEMA_VERSION,
        "retrieval": retrieval,
        "result_sha256": result_digest,
        "projection": projection,
        "bound_candidate_revision_digest": bound_digest,
    }
    body_out = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8")
    projected_path = f"{PREFLIGHT_PROOF_NAMESPACE}/{PREFLIGHT_PROOF_FILE}"
    record = {
        "kind": "preflight-proof",
        "declared_path": declared_path,
        "retrieval": retrieval,
        "reference_sha256": reference_sha256,
        "result_sha256": result_digest,
        "bound_candidate_revision_digest": bound_digest,
        "projected_path": projected_path,
        "projected_sha256": hashlib.sha256(body_out).hexdigest(),
    }
    return document, record, body_out


def verify_preflight_proof(
    proof: Any, *, expected_candidate_revision_digest: str,
) -> dict[str, Any]:
    """Judge one projected proof document for the verifier (R3/R4).

    Trusts nothing but the closed document: its shape, its digest consistency,
    its binding to the expected candidate digest, and the ``ok``, installation
    admission and declared-test outcomes recorded in it. Anything missing,
    foreign or contradictory is ``unverifiable`` with every applicable reason.
    """
    def unverifiable(*reasons: str) -> dict[str, Any]:
        return {"result": "unverifiable", "reasons": list(reasons)}

    if not isinstance(proof, dict) or set(proof) != PREFLIGHT_PROOF_KEYS:
        return unverifiable("malformed")
    if proof["schema_version"] != PREFLIGHT_PROOF_SCHEMA_VERSION:
        return unverifiable("malformed")
    retrieval = proof["retrieval"]
    if retrieval not in PREFLIGHT_PROOF_RETRIEVALS:
        return unverifiable("malformed")
    if retrieval != "ok":
        return unverifiable(retrieval)
    projection = proof["projection"]
    if (
        not isinstance(projection, dict)
        or set(projection) != PREFLIGHT_PROJECTION_KEYS
        or not isinstance(proof["result_sha256"], str)
        or projection["result_sha256"] != proof["result_sha256"]
        or not isinstance(projection["install_admission"], dict)
        or not isinstance(projection["declared_test"], dict)
    ):
        return unverifiable("malformed")
    reasons: list[str] = []
    bound = proof["bound_candidate_revision_digest"]
    if bound is None:
        reasons.append("unbound")
    elif bound != expected_candidate_revision_digest:
        reasons.append("wrong_candidate")
    if projection["ok"] is not True or projection["blocking_failure_count"] != 0:
        reasons.append("not_ok")
    admission = projection["install_admission"]
    coverage = admission.get("coverage")
    covered = (
        isinstance(coverage, dict)
        and isinstance(coverage.get("applicable"), int)
        and coverage["applicable"] > 0
        and coverage.get("checked") == coverage["applicable"]
        and coverage.get("failed") == 0
    )
    if admission.get("ok") is not True or admission.get("admission") != "allow" or not covered:
        reasons.append("admission_not_allowed")
    test = projection["declared_test"]
    if test.get("configured") is not True or test.get("skipped") is not False or test.get("exit") != 0:
        reasons.append("test_not_passed")
    if admission.get("invocation_id") is None or admission.get("artifact_sha256") is None:
        reasons.append("invocation_unidentified")
    if reasons:
        return unverifiable(*reasons)
    return {"result": "verified", "reasons": []}


def check_projected_preflight_proof(
    surface_root: Path, *, expected_candidate_revision_digest: str,
) -> dict[str, Any]:
    """Read the projected proof from one verifier arm and judge it (R3)."""
    target = Path(surface_root) / PREFLIGHT_PROOF_NAMESPACE / PREFLIGHT_PROOF_FILE
    if target.is_symlink() or not target.is_file():
        return {"result": "unverifiable", "reasons": ["missing"]}
    try:
        proof = json.loads(target.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {"result": "unverifiable", "reasons": ["malformed"]}
    return verify_preflight_proof(
        proof, expected_candidate_revision_digest=expected_candidate_revision_digest
    )


def _project_preflight_proof(destination: Path, body: bytes) -> list[str]:
    """Write the proof document into one materialized arm snapshot (R2)."""
    relative = f"{PREFLIGHT_PROOF_NAMESPACE}/{PREFLIGHT_PROOF_FILE}"
    target = destination / relative
    if target.exists():
        raise ValueError(f"projected preflight proof collides inside the surface: {relative}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if not _within_surface(target.resolve(), destination.resolve()):
        raise ValueError(f"projected preflight proof resolves outside the surface: {relative}")
    target.write_bytes(body)
    target.chmod(0o644)
    return [relative]


# SPEC-391: a spec may declare, in its own frontmatter, a bounded projection of
# same-spec report-only artifacts the verifier needs but may not read. Only the
# declared JSON fields -- never the blob -- reach the verifier, each document
# bound to the exact candidate and baseline revisions and to the source blob
# digests. A spec that declares nothing is untouched.
EVIDENCE_PROJECTION_KEY = "verifier_evidence_projection"
EVIDENCE_PROJECTION_NAMESPACE = ".nightshift-verifier-evidence"
EVIDENCE_PROJECTION_FILE = "evidence-projection.json"
EVIDENCE_PROJECTION_SCHEMA_VERSION = "1.0.0"
EVIDENCE_MAX_ARTIFACTS = 8
EVIDENCE_MAX_FIELDS = 32
EVIDENCE_MAX_SOURCE_BYTES = 1024 * 1024
EVIDENCE_MAX_ITEMS = 256
EVIDENCE_MAX_STRING = 512
EVIDENCE_MAX_DOCUMENT_BYTES = 256 * 1024
EVIDENCE_DOCUMENT_KEYS = frozenset({
    "schema_version", "candidate_revision_digest", "baseline_revision_digest", "entries",
})
EVIDENCE_ENTRY_KEYS = frozenset({
    "path", "retrieval", "head_sha256", "baseline_sha256", "declared_fields", "fields",
})
EVIDENCE_RETRIEVALS = frozenset({"ok", "missing", "malformed", "field_missing", "overbroad"})
# A field naming an author conclusion is never projected: the verifier derives
# its own outcome from facts, not from the author's pass/fail.
EVIDENCE_CONCLUSION_TOKENS = frozenset({
    "pass", "passed", "passes", "fail", "failed", "fails", "failure", "failures", "verdict",
    "conclusion", "conclusions", "summary", "result", "results", "status", "ok", "success",
    "succeeded", "approved", "approval", "assessment", "outcome", "satisfied", "green",
    "secret", "token", "password", "credential", "credentials", "log", "logs", "stdout",
    "stderr", "output",
})
_EVIDENCE_SEGMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}(\[\*\])?")
_EVIDENCE_HOST_PATH_RE = re.compile(
    r"(?:^|[\s\"'=(])(?:/(?:Users|home|private|var|tmp|etc|opt|root)\b|[A-Za-z]:[\\/]|~/)"
)
_EVIDENCE_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")


def _evidence_tokens(segment: str) -> set[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", segment.replace("[*]", ""))
    return {part for part in _EVIDENCE_TOKEN_SPLIT_RE.split(spaced.lower()) if part}


def declared_evidence_projection(spec_text: str) -> list[dict[str, Any]] | None:
    """Return the spec's ``verifier_evidence_projection`` declaration, or None when absent.

    Same small hand-reader as :func:`spec_required_inputs` (no YAML dependency in
    installs), but a declaration that is present and unreadable raises ValueError so
    the dispatch fails closed instead of silently granting nothing.
    """
    lines = _spec_frontmatter(spec_text).splitlines()
    start = next(
        (i for i, line in enumerate(lines) if line.rstrip() == f"{EVIDENCE_PROJECTION_KEY}:"),
        None,
    )
    if start is None:
        return None
    items: list[dict[str, Any]] = []
    collecting = False
    for line in lines[start + 1:]:
        if line.strip() and not line.startswith((" ", "\t")):
            break
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if collecting and stripped.startswith("- ") and not stripped.startswith("- path:"):
            items[-1]["fields"].append(_unquote_yaml_scalar(stripped[2:]))
            continue
        collecting = False
        if stripped.startswith("- "):
            stripped = stripped[2:].strip()
            items.append({"path": None, "fields": []})
        if not items:
            raise ValueError("projection entry must start with '- path:'")
        key, sep, value = stripped.partition(":")
        value = value.strip()
        if not sep or key not in {"path", "fields"}:
            raise ValueError(f"unsupported projection key: {key!r}")
        if key == "path":
            if items[-1]["path"] is not None or not value:
                raise ValueError("projection entry needs exactly one path")
            items[-1]["path"] = _unquote_yaml_scalar(value)
        elif value.startswith("[") and value.endswith("]"):
            items[-1]["fields"].extend(
                _unquote_yaml_scalar(part) for part in value[1:-1].split(",") if part.strip()
            )
        elif not value:
            collecting = True
        else:
            raise ValueError("projection fields must be a list")
    if not items or any(item["path"] is None or not item["fields"] for item in items):
        raise ValueError("projection declaration is empty or incomplete")
    return items


def _validate_evidence_declaration(items: list[dict[str, Any]], withheld: set[str]) -> list[dict[str, Any]]:
    """Refuse an overbroad or undeclared projection before any surface exists."""
    def refuse(reason: str, detail: str) -> DeclaredInputRefusal:
        return _refuse(json.dumps(items, sort_keys=True), reason, detail)

    if len(items) > EVIDENCE_MAX_ARTIFACTS:
        raise refuse("projection_overbroad", f"more than {EVIDENCE_MAX_ARTIFACTS} artifacts")
    checked: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        try:
            path = _normalise_repo_path(item["path"])
        except ValueError as error:
            raise refuse("projection_path_invalid", str(error)) from error
        if not path.endswith(".json"):
            raise refuse("projection_path_not_json", f"{path} is not a JSON artifact")
        if path in seen:
            raise refuse("declaration_invalid", f"{path} is declared twice")
        seen.add(path)
        if path not in withheld:
            raise refuse(
                "projection_path_not_withheld",
                f"{path} is not a withheld same-spec report; nothing to project",
            )
        if len(item["fields"]) > EVIDENCE_MAX_FIELDS or len(set(item["fields"])) != len(item["fields"]):
            raise refuse("projection_overbroad", f"{path} declares too many or repeated fields")
        for selector in item["fields"]:
            segments = selector.split(".")
            if (
                len(segments) > 6
                or not all(_EVIDENCE_SEGMENT_RE.fullmatch(segment) for segment in segments)
            ):
                raise refuse("projection_selector_invalid", f"{path}: {selector!r}")
            denied = set().union(*(_evidence_tokens(segment) for segment in segments)) & EVIDENCE_CONCLUSION_TOKENS
            if denied:
                raise refuse(
                    "projection_selector_denied",
                    f"{path}: {selector!r} names {sorted(denied)}; conclusions, logs and secrets are never projected",
                )
        checked.append({"path": path, "fields": list(item["fields"])})
    return checked


class _FieldMissing(Exception):
    pass


def _select_evidence_field(value: Any, segments: list[str]) -> Any:
    segment, rest = segments[0], segments[1:]
    wildcard = segment.endswith("[*]")
    key = segment[:-3] if wildcard else segment
    if not isinstance(value, dict) or key not in value:
        raise _FieldMissing(segment)
    value = value[key]
    if wildcard:
        if not isinstance(value, list):
            raise _FieldMissing(segment)
        if len(value) > EVIDENCE_MAX_ITEMS:
            raise ValueError("too many items")
        return [_select_evidence_field(item, rest) if rest else item for item in value]
    return _select_evidence_field(value, rest) if rest else value


def _evidence_leaf_ok(value: Any) -> bool:
    if isinstance(value, list):
        return len(value) <= EVIDENCE_MAX_ITEMS and all(_evidence_leaf_ok(item) for item in value)
    if value is None or isinstance(value, (bool, int)):
        return True
    if isinstance(value, float):
        return value == value and abs(value) != float("inf")
    return (
        isinstance(value, str)
        and len(value) <= EVIDENCE_MAX_STRING
        and _EVIDENCE_HOST_PATH_RE.search(value) is None
    )


def _evidence_entry(path: str, fields: list[str], head_body: bytes | None, baseline_body: bytes | None) -> dict[str, Any]:
    """Project one artifact: closed shape, scalar leaves only, never the blob itself."""
    entry: dict[str, Any] = {
        "path": path, "retrieval": "ok",
        "head_sha256": hashlib.sha256(head_body).hexdigest() if head_body is not None else None,
        "baseline_sha256": hashlib.sha256(baseline_body).hexdigest() if baseline_body is not None else None,
        "declared_fields": list(fields), "fields": {},
    }
    if head_body is None:
        entry["retrieval"] = "missing"
        return entry
    if len(head_body) > EVIDENCE_MAX_SOURCE_BYTES:
        entry["retrieval"] = "overbroad"
        return entry
    try:
        data = json.loads(head_body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        entry["retrieval"] = "malformed"
        return entry
    projected: dict[str, Any] = {}
    for selector in fields:
        try:
            value = _select_evidence_field(data, selector.split("."))
        except _FieldMissing:
            entry["retrieval"] = "field_missing"
            return entry
        except ValueError:
            entry["retrieval"] = "overbroad"
            return entry
        if not _evidence_leaf_ok(value):
            entry["retrieval"] = "overbroad"
            return entry
        projected[selector] = value
    entry["fields"] = projected
    return entry


def _git_blob_or_none(repository: Path, ref: str, path: str) -> bytes | None:
    probe = subprocess.run(
        ["git", "-C", str(repository), "cat-file", "-t", f"{ref}:{path}"],
        capture_output=True, check=False, env=_git_environment(),
    )
    if probe.returncode or probe.stdout.decode("ascii", "replace").strip() != "blob":
        return None
    return _git_bytes(repository, "cat-file", "blob", f"{ref}:{path}")


def resolve_evidence_projection(
    source_repository: Path, *, baseline_ref: str, head_ref: str, spec_path: str | None,
    withheld_paths: Any,
) -> tuple[dict[str, Any], dict[str, Any], bytes] | None:
    """Build the sanitized evidence document for a declared report-only projection.

    None when the spec declares nothing (the unchanged dispatch). The declaration is
    read at both arms and must be identical, so a candidate cannot widen its own
    evidence. *withheld_paths* is a callable returning the set the surface withholds;
    a declared path outside it is refused. Sources are the committed blobs at the
    exact refs -- never the working tree -- so the document is bound to the candidate.
    """
    if spec_path is None:
        return None
    normalized = _normalise_repo_path(spec_path)
    parsed: dict[str, list[dict[str, Any]] | None] = {}
    for label, ref in (("baseline", baseline_ref), ("head", head_ref)):
        try:
            parsed[label] = declared_evidence_projection(
                _blob_text_at_ref(source_repository, ref, normalized) or ""
            )
        except ValueError as error:
            raise _refuse(EVIDENCE_PROJECTION_KEY, "declaration_invalid", str(error)) from error
    if parsed["baseline"] != parsed["head"]:
        raise _refuse(
            EVIDENCE_PROJECTION_KEY, "declaration_not_identical",
            f"{EVIDENCE_PROJECTION_KEY} in {normalized} differs between the verifier arms; "
            "a candidate may not change its own spec's declared evidence",
        )
    if parsed["head"] is None:
        return None
    declarations = _validate_evidence_declaration(parsed["head"], set(withheld_paths()))
    candidate = candidate_revision_digest(
        _run_git(source_repository, "rev-parse", "--verify", f"{head_ref}^{{commit}}").strip()
    )
    baseline = candidate_revision_digest(
        _run_git(source_repository, "rev-parse", "--verify", f"{baseline_ref}^{{commit}}").strip()
    )
    entries = [
        _evidence_entry(
            item["path"], item["fields"],
            _git_blob_or_none(source_repository, head_ref, item["path"]),
            _git_blob_or_none(source_repository, baseline_ref, item["path"]),
        )
        for item in declarations
    ]
    document = {
        "schema_version": EVIDENCE_PROJECTION_SCHEMA_VERSION,
        "candidate_revision_digest": candidate,
        "baseline_revision_digest": baseline,
        "entries": entries,
    }
    body = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if len(body) > EVIDENCE_MAX_DOCUMENT_BYTES:
        raise _refuse(EVIDENCE_PROJECTION_KEY, "projection_overbroad", "projected document exceeds its cap")
    record = {
        "kind": "evidence-projection",
        "declared": declarations,
        "candidate_revision_digest": candidate,
        "baseline_revision_digest": baseline,
        "entries": [
            {key: entry[key] for key in ("path", "retrieval", "head_sha256", "baseline_sha256")}
            for entry in entries
        ],
        "projected_path": f"{EVIDENCE_PROJECTION_NAMESPACE}/{EVIDENCE_PROJECTION_FILE}",
        "projected_sha256": hashlib.sha256(body).hexdigest(),
    }
    return document, record, body


def verify_evidence_projection(
    document: Any, *, expected_candidate_revision_digest: str,
) -> dict[str, Any]:
    """Judge one projected evidence document for the verifier (SPEC-391 R2/R3).

    Generic and closed: shape, binding to the expected candidate, per-artifact
    retrieval, declared-vs-projected field equality, and a re-scan for conclusion
    names and private paths. Anything missing, foreign or contradictory is
    ``unverifiable`` with every applicable reason. What the facts *mean* is the
    verifier's own independent check, not this function's.
    """
    def unverifiable(*reasons: str) -> dict[str, Any]:
        return {"result": "unverifiable", "reasons": sorted(set(reasons))}

    if (
        not isinstance(document, dict) or set(document) != EVIDENCE_DOCUMENT_KEYS
        or document["schema_version"] != EVIDENCE_PROJECTION_SCHEMA_VERSION
        or not isinstance(document["entries"], list) or not document["entries"]
    ):
        return unverifiable("malformed")
    reasons: list[str] = []
    for key in ("candidate_revision_digest", "baseline_revision_digest"):
        if not isinstance(document[key], str) or not SHA256_HEX_RE.fullmatch(document[key]):
            return unverifiable("malformed")
    if document["candidate_revision_digest"] != expected_candidate_revision_digest:
        reasons.append("wrong_candidate")
    for entry in document["entries"]:
        if (
            not isinstance(entry, dict) or set(entry) != EVIDENCE_ENTRY_KEYS
            or entry["retrieval"] not in EVIDENCE_RETRIEVALS
            or not isinstance(entry["fields"], dict)
            or not isinstance(entry["declared_fields"], list)
        ):
            return unverifiable("malformed")
        if entry["retrieval"] != "ok":
            reasons.append(entry["retrieval"])
            continue
        if not isinstance(entry["head_sha256"], str) or not SHA256_HEX_RE.fullmatch(entry["head_sha256"]):
            reasons.append("unbound")
        if sorted(entry["fields"]) != sorted(entry["declared_fields"]):
            reasons.append("fields_mismatch")
        if any(_evidence_tokens(name) & EVIDENCE_CONCLUSION_TOKENS for name in entry["fields"]):
            reasons.append("conclusion_field")
        if not all(_evidence_leaf_ok(value) for value in entry["fields"].values()):
            reasons.append("overbroad")
    return unverifiable(*reasons) if reasons else {"result": "verified", "reasons": []}


def check_projected_evidence(
    surface_root: Path, *, expected_candidate_revision_digest: str,
) -> dict[str, Any]:
    """Read the projected evidence from one verifier arm and judge it."""
    target = Path(surface_root) / EVIDENCE_PROJECTION_NAMESPACE / EVIDENCE_PROJECTION_FILE
    if target.is_symlink() or not target.is_file():
        return {"result": "unverifiable", "reasons": ["missing"]}
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {"result": "unverifiable", "reasons": ["malformed"]}
    return verify_evidence_projection(
        document, expected_candidate_revision_digest=expected_candidate_revision_digest
    )


def _source_claim_is_live(repository: Path, selected: Path) -> bool | None:
    """Read existing coordinator claims and verify PID plus process start time.

    None means ownership could not be established, never a live-session waiver.
    An active label, recent heartbeat or PID alone is insufficient. This adapter
    creates no coordinator state and does not acquire or renew a claim.
    """
    import sqlite3
    from urllib.parse import quote
    root = repository.resolve()
    selected = Path(os.path.abspath(selected))
    if not selected.is_relative_to(root):
        return None
    database = os.environ.get('AGENT_CHAT_LOCAL_COORDINATOR_DB') or str(
        Path.home() / '.agent-chat-mcp/local-coordinator.db')
    escaped = str(root).replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '/%'
    try:
        connection = sqlite3.connect('file:' + quote(str(Path(database).absolute())) + '?mode=ro',
                                     uri=True, timeout=0.2)
        try:
            rows = connection.execute(
                "SELECT c.canonical_path,c.expires_at,s.status,s.ended_at,"
                "s.harness_pid,s.harness_started_at FROM local_path_claims c "
                "JOIN local_sessions s ON s.session_id=c.session_id "
                "WHERE c.canonical_path=? OR c.canonical_path LIKE ? ESCAPE '\\'",
                (str(root), escaped)).fetchmany(257)
        finally:
            connection.close()
    except (sqlite3.Error, OSError, ValueError):
        return None
    if len(rows) > 256:
        return None  # bounded inspection cannot establish ownership
    now = datetime.now(timezone.utc)
    selected_directory = selected.is_dir()
    candidates: dict[int, set[str]] = {}
    for path, expires_at, status, ended_at, pid, started_at in rows:
        if (not isinstance(path, str) or not Path(path).is_absolute()
                or status == 'ended' or ended_at is not None
                or type(pid) is not int or pid <= 0
                or not isinstance(started_at, str) or not started_at.strip()):
            continue
        claimed = Path(path)
        if not claimed.is_relative_to(root):
            continue
        # A parent claim covers the selected member; a child claim covers part
        # of a selected directory. Sibling claims do not own this source.
        if not (selected.is_relative_to(claimed) or (selected_directory and claimed.is_relative_to(selected))):
            continue
        expiry = _parse_iso(expires_at)
        if expiry is None or expiry.tzinfo is None or expiry <= now:
            continue
        candidates.setdefault(pid, set()).add(' '.join(started_at.split()))
    if not candidates:
        return False
    try:
        process = subprocess.run(['ps', '-p', ','.join(str(pid) for pid in sorted(candidates)),
            '-o', 'pid=', '-o', 'lstart=', '-o', 'stat='], capture_output=True,
            text=True, check=False, timeout=2, env={**os.environ, 'LC_ALL': 'C'})
    except (OSError, subprocess.TimeoutExpired):
        return None
    if process.returncode != 0:
        return False
    for line in process.stdout.splitlines():
        fields = line.split()
        if (len(fields) == 7 and fields[0].isdigit()
                and not fields[-1].startswith(('Z', 'X'))
                and ' '.join(fields[1:6]) in candidates.get(int(fields[0]), set())):
            return True
    return False


def _attested_source_identity(path: Path, *, repository_root: bool = False) -> dict[str, str]:
    """Hash reachable file/link/directory state without following directory links."""
    import stat

    def node(item: Path):
        mode = item.lstat().st_mode
        if stat.S_ISLNK(mode):
            return ['symlink', os.readlink(item)]
        if stat.S_ISREG(mode):
            digest = hashlib.sha256()
            with item.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
            return ['file', digest.hexdigest()]
        if stat.S_ISDIR(mode):
            return ['directory']
        raise OSError('unsupported source type')

    first = node(path)
    if first[0] == 'file':
        return {'sha256': first[1]}
    records = [['.', *first]]
    if first[0] == 'directory':
        def fail(error):
            raise error
        for directory, directories, files in os.walk(path, followlinks=False, onerror=fail):
            if repository_root and Path(directory) == path:
                directories[:] = [name for name in directories if name != '.git']
                files[:] = [name for name in files if name != '.git']
            directories.sort()
            for name in sorted(directories + files):
                item = Path(directory) / name
                records.append([item.relative_to(path).as_posix(), *node(item)])
    payload = json.dumps(sorted(records), separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return {'sha256': hashlib.sha256(payload).hexdigest()}


def _host_source_is_outside_git(target: Path) -> bool | None:
    """Qualify host-only state using the resolved source and Git discovery.

    An unreadable path, broken Git marker or failed discovery is unknown. A
    successful bare/worktree discovery is never host-only, even when the caller
    bound a directory below the repository or supplied ambient discovery limits.
    """
    try:
        resolved = target.resolve(strict=True)
        directory = resolved if resolved.is_dir() else resolved.parent
        for parent in (directory, *directory.parents):
            try:
                (parent / '.git').lstat()
            except FileNotFoundError:
                continue
            else:
                return False
        result = subprocess.run(['git', '-C', str(directory), 'rev-parse', '--absolute-git-dir'],
            capture_output=True, text=True, check=False, timeout=2,
            env=_git_environment(LC_ALL='C', GIT_CEILING_DIRECTORIES='',
                                 GIT_DISCOVERY_ACROSS_FILESYSTEM='1'))
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return None
    if result.returncode == 0 and result.stdout.strip():
        return False
    if result.returncode != 0 and result.stderr.strip().startswith('fatal: not a git repository'):
        return True
    return None


def _validate_attested_source_anchor(source_id: str, source_root: Path, source_path: str,
                                    project_root: Path) -> None:
    """Bind a portable anchored name before any source read, using path_vars.

    The parent chooses the explicit project root. Normal capture/validation use
    the same trusted main root; standalone probes use their subject root.
    Identifiers without anchors retain their exact private binding semantics.
    """
    from spec_frontmatter import attested_source_is_portable
    if not attested_source_is_portable(source_id):
        raise DeclaredInputRefusal('attested_evidence', 'attestation_declaration_invalid',
            'source must be a portable identifier or supported anchored path')
    if not source_id.startswith('{{'):
        return
    try:
        if path_vars is None:
            raise ValueError('path resolver unavailable')
        expanded = path_vars.resolve(source_id, Path(project_root).resolve(), mode='execute')
        if '{{' in expanded or not Path(expanded).is_absolute():
            raise ValueError('unresolved source anchor')
        relative = '.' if source_path == '.' else _normalise_repo_path(source_path)
        bound = Path(source_root).resolve() / relative
        if bound.resolve() != Path(expanded).resolve():
            raise ValueError('binding does not match source anchor')
    except Exception as error:
        raise DeclaredInputRefusal('attested_evidence', 'attestation_declaration_invalid',
            'anchored source must resolve to its exact private parent binding') from error


def probe_projection(
    source_repository: Path, *, source_id: str, source_root: Path, source_path: str,
    baseline_ref: str, head_ref: str, spec_path: str | None, spec_id: str,
    report_paths: Iterable[str] = (), preflight_proof_sha256: str | None = None,
    anchor_root: Path | None = None,
) -> dict[str, Any]:
    """Observe the three real projection routes without creating a surface.

    Host bindings are private call arguments, never emitted. A route observation
    is not attestation approval, source ownership proof or capture validation.
    JSON projection availability uses the actual arm-identical spec declaration;
    missing selectors are reported rather than invented from authored content.
    """
    from spec_frontmatter import ATTESTATION_REASONS, _attested_relative_path
    relative = '.' if source_path == '.' else _normalise_repo_path(source_path)
    if relative != '.' and not _attested_relative_path(relative):
        raise ValueError('source path must be repository-relative')
    subject = source_repository.resolve()
    root = source_root.resolve()
    _validate_attested_source_anchor(source_id, root, relative, anchor_root or subject)
    target = root / relative
    # A private binding may name a directory inside or above the repository.
    # Probe the actual available route rather than manufacture a refusal by
    # passing that arbitrary directory as the external repository root.
    try:
        discovered = Path(_run_git(target if target.is_dir() else target.parent,
                                   'rev-parse', '--show-toplevel').strip()).resolve()
    except Exception:
        discovered = None
    if discovered is not None and target.is_relative_to(discovered):
        root = discovered
        relative = target.relative_to(root).as_posix()
        if relative != '.' and not _attested_relative_path(relative):
            raise ValueError('source must identify a contained repository member or its root')
    reports = tuple(report_paths)
    routes = []
    identity: dict[str, str] = {}
    # Observe mutable directory/file bytes as well as committed provenance.
    parts = PurePosixPath(relative).parts
    symlink_parent = any((root.joinpath(*parts[:index])).is_symlink() for index in range(1, len(parts)))
    if not symlink_parent:
        try:
            identity.update(_attested_source_identity(target, repository_root=(discovered is not None and target == discovered)))
        except OSError:
            pass  # capture admission must separately qualify unreachable sources
    try:
        identity['head'] = _run_git(root, 'rev-parse', '--verify', 'HEAD^{commit}').strip()
        identity['blob'] = _run_git(root, 'rev-parse', '--verify',
            'HEAD^{tree}' if relative == '.' else 'HEAD:' + relative).strip()
    except Exception:
        pass  # no fabricated HEAD/blob for an untracked or non-repository source
    external_reason = None
    try:
        _resolve_one_declaration(f'{EXTERNAL_INPUT_PREFIX}{root}{EXTERNAL_INPUT_SEPARATOR}{relative}',
            spec_id=spec_id, report_paths=reports, total_bytes=0, project_root=subject)
        routes.append({'route': 'external-evidence', 'admitted': True, 'reason': None})
    except DeclaredInputRefusal as error:
        external_reason = error.reason
        routes.append({'route': 'external-evidence', 'admitted': False, 'reason': error.reason})
    # Use the retained-proof reader even when the source is outside the project;
    # its containment check then supplies the real refusal.
    retained = target.relative_to(subject).as_posix() if target.is_relative_to(subject) else str(target)
    _, proof, _ = resolve_preflight_proof(subject, [PREFLIGHT_PROOF_PREFIX + retained],
                                          reference_sha256=preflight_proof_sha256)
    routes.append({'route': 'preflight-proof', 'admitted': proof['retrieval'] == 'ok',
                   'reason': None if proof['retrieval'] == 'ok' else proof['retrieval']})
    projection_reason = 'source_not_declared'
    projection_admitted = False
    try:
        report_objects = {label: _tracked_report_objects(subject, ref, report_paths=reports)
                          for label, ref in (('baseline', baseline_ref), ('head', head_ref))}
        same_reports = same_spec_report_exclusions(subject, spec_id=spec_id, report_objects=report_objects)
        same_metrics = same_spec_report_exclusions(subject, spec_id=spec_id,
            report_objects={label: _tracked_metrics_objects(subject, ref)
                            for label, ref in (('baseline', baseline_ref), ('head', head_ref))})
        withheld = _withheld_report_paths(reports, report_objects['baseline'], report_objects['head'],
                                           same_reports, same_metrics)
        projection = resolve_evidence_projection(subject, baseline_ref=baseline_ref,
            head_ref=head_ref, spec_path=spec_path, withheld_paths=lambda: withheld)
        if projection is not None and root == subject:
            entry = next((row for row in projection[0]['entries'] if row['path'] == relative), None)
            if entry is not None:
                projection_admitted = entry['retrieval'] == 'ok'
                projection_reason = None if projection_admitted else entry['retrieval']
    except DeclaredInputRefusal as error:
        projection_reason = error.reason
    routes.append({'route': 'verifier_evidence_projection', 'admitted': projection_admitted,
                   'reason': projection_reason})
    admitted = any(row['admitted'] for row in routes)
    reason = None if admitted or external_reason not in ATTESTATION_REASONS else external_reason
    if not admitted and external_reason == 'not_a_git_repository':
        declaration = resolve_declared_attested_evidence(subject, baseline_ref=baseline_ref,
            head_ref=head_ref, spec_path=spec_path)
        requested = {row['reason'] for row in declaration['entries'] if row['source'] == source_id} if declaration else set()
        if requested == {'host_only_state'} and _host_source_is_outside_git(target) is True:
            reason = 'host_only_state'
    tool = Path(__file__)
    return {'schema_version': 1, 'source': source_id, 'source_identity': identity,
            'tool_version': 'verification_report.py:sha256:' + hashlib.sha256(tool.read_bytes()).hexdigest(),
            'routes': routes, 'admitted': admitted,
            'reason': reason}


def attested_artifact_is_test_evidence(body: bytes) -> bool:
    """Recognize native/structured test results by content, including wrappers.

    A negative classification is not capture validity or proof of independence.
    Native text uses the same parsers as verifier sample assembly. Structured
    signatures include malformed samples: corrupting counts cannot make a test
    result eligible for attestation.
    """
    try:
        xml_root = ET.fromstring(body)
    except (ET.ParseError, LookupError, ValueError):
        pass
    else:
        if xml_root.tag.rsplit('}', 1)[-1] in ('testsuite', 'testsuites'):
            return True
    encoding = 'utf-16' if body.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
    text = body.decode(encoding, errors='replace')
    try:
        pending = [json.loads(text)]
    except (ValueError, RecursionError):
        pending = [text]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if {'executed', 'failing', 'failed', 'passed', 'skipped'} <= value.keys():
                return True
            checks = value.get('checks')
            commands = checks.get('commands') if isinstance(checks, dict) else None
            declared = commands.get('test') if isinstance(commands, dict) else None
            projected = value.get('declared_test')
            if any(isinstance(result, dict) and {'exit', 'exit_code', 'skipped'}.intersection(result)
                   for result in (declared, projected)):
                return True  # raw/sanitized preflight test outcomes cannot be laundered through a capture hash
            if {'nodeid', 'outcome'} <= value.keys():
                return True
            summary = value.get('summary')
            if (isinstance(value.get('tests'), list) and isinstance(summary, dict)
                    and {'total', 'passed', 'failed', 'error', 'skipped', 'collected'}.intersection(summary)):
                return True
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str):
            stripped = value.lstrip()
            if stripped.startswith(('{', '[')):
                try:
                    nested = json.loads(value)
                except (ValueError, RecursionError):
                    pass
                else:
                    if isinstance(nested, (dict, list)):
                        pending.append(nested)
            if re.match(r'(?:<\?xml[^>]*>\s*)?<(?:[\w-]+:)?testsuites?\b', stripped):
                return True
            try:
                parse_raw_sample(value)
                return True
            except (VerdictAssemblyError, LookupError, ValueError):
                # Invalid native output remains test evidence when its native
                # runner signature is present. It cannot earn a waiver by
                # deleting a failure name or introducing contradictory totals.
                if ((_PYTEST_COUNT_RE.search(value) and re.search(r'\bin\s+[0-9.]+s\b', value))
                        or _UNITTEST_RAN_RE.search(value)
                        or _XCODE_SUMMARY_RE.search(value) or _XCODE_CASE_RE.search(value)):
                    return True
    return False


def capture_attested_evidence(source_repository: Path, *, baseline_ref: str, head_ref: str,
    spec_path: str, spec_id: str, declaration_sha256: str, context: Mapping[str, Any],
    capturing_actor: str, main_branch: str = 'main', report_paths: Iterable[str] = ()) -> dict[str, Any]:
    """Create parent captures from actual probes; neither approve nor accept them.

    Capture time comes from this process. The retained declaration and current
    main must agree, and the source checkout itself must be main. Subsequent
    approval and heartbeat/dispatch gates still enforce exact bytes and ordering.
    """
    from spec_artifacts import publish_attested_capture, reports_root_for_spec_path
    import yaml

    def refuse(reason, detail):
        raise DeclaredInputRefusal('attested_evidence', reason, detail)

    parent = Path(source_repository).resolve()
    spec_id = normalise_spec_identity(spec_id)
    if (not isinstance(context, Mapping) or set(context) != {'parent_root', 'source_bindings'}
            or not isinstance(context['parent_root'], (str, Path))
            or not Path(context['parent_root']).is_absolute()
            or Path(context['parent_root']).resolve() != parent
            or not isinstance(capturing_actor, str)
            or not re.fullmatch(r'parent:\S[^\r\n|]*', capturing_actor)):
        refuse('attestation_approval_mismatch', 'capture requires this main checkout and a parent actor')
    if (_run_git(parent, 'rev-parse', '--show-toplevel').strip() != str(parent)
            or _run_git(parent, 'symbolic-ref', '--quiet', '--short', 'HEAD').strip() != main_branch):
        refuse('attestation_approval_mismatch', 'capture must run in the repository main checkout')
    declaration = resolve_declared_attested_evidence(parent, baseline_ref=baseline_ref,
        head_ref=head_ref, spec_path=spec_path)
    if (declaration is None or declaration['declaration_sha256'] != declaration_sha256
            or resolve_declared_attested_evidence(parent, baseline_ref=main_branch,
                head_ref=main_branch, spec_path=spec_path) != declaration):
        refuse('attestation_approval_mismatch', 'reviewed declaration must match both arms and current main')
    for ref in (baseline_ref, head_ref, main_branch):
        metadata = yaml.safe_load(_spec_frontmatter(_blob_text_at_ref(parent, ref, declaration['spec_path']) or ''))
        if not isinstance(metadata, dict) or metadata.get('id') != spec_id:
            refuse('attestation_approval_mismatch', 'capture belongs to a different committed spec')
    spec_coordinate = _contained_retained_path(parent, declaration['spec_path'])
    if spec_coordinate is None:
        refuse('attestation_declaration_invalid', 'parent spec cannot traverse symlinks')
    reports = reports_root_for_spec_path(spec_coordinate[1])
    if _contained_retained_path(parent, reports.relative_to(parent).as_posix()) is None:
        refuse('attestation_declaration_invalid', 'capture history cannot traverse symlinks')
    entries = declaration['entries']
    bindings = context['source_bindings']
    if not isinstance(bindings, Mapping) or set(bindings) != {row['source'] for row in entries}:
        refuse('attestation_declaration_invalid', 'capture bindings must cover exactly the declared sources')
    observations = {}
    report_paths = tuple(report_paths)
    for identifier, binding in bindings.items():
        if (not isinstance(binding, Mapping) or not {'root', 'path'} <= set(binding)
                or set(binding) - {'root', 'path', 'preflight_proof_sha256'}
                or not isinstance(binding['root'], (str, Path)) or not Path(binding['root']).is_absolute()
                or not isinstance(binding['path'], str)
                or (binding.get('preflight_proof_sha256') is not None and
                    (not isinstance(binding['preflight_proof_sha256'], str)
                     or not re.fullmatch(r'[0-9a-f]{64}', binding['preflight_proof_sha256'])))):
            refuse('attestation_declaration_invalid', 'invalid private source binding')
        _validate_attested_source_anchor(identifier, Path(binding['root']), binding['path'], parent)
        source = _contained_retained_path(Path(binding['root']), binding['path'])
        if source is not None and source[1].is_file() and attested_artifact_is_test_evidence(source[1].read_bytes()):
            refuse('attested_test_evidence', 'test-result source cannot become an attested capture')
        probe = probe_projection(parent, source_id=identifier, source_root=Path(binding['root']),
            source_path=binding['path'], baseline_ref=baseline_ref, head_ref=head_ref,
            spec_path=spec_path, spec_id=spec_id, report_paths=report_paths,
            preflight_proof_sha256=binding.get('preflight_proof_sha256'), anchor_root=parent)
        if probe['admitted']:
            refuse('projectable_source', 'a projection route admits the source')
        if {row['reason'] for row in entries if row['source'] == identifier} != {probe['reason']}:
            refuse('attestation_drift', 'observed reason differs from the declared capture reason')
        if 'sha256' not in probe['source_identity']:
            refuse('attestation_drift', 'a new capture requires reachable source bytes')
        observations[identifier] = {'identifier': identifier,
            'identity': {'sha256': probe['source_identity']['sha256']},
            'capture_command': 'verification_report.py capture-attested-evidence',
            'captured_at': _iso(utc_now()), 'capturing_actor': capturing_actor, 'probe': probe}
    # Read/probe every source before publishing any artifact. A partial publish
    # failure still cannot create approval or pass the later all-artifact gate.
    publications = []
    for artifact in sorted({row['artifact'] for row in entries}):
        identifiers = sorted({row['source'] for row in entries if row['artifact'] == artifact})
        capture = {'schema_version': 1, 'kind': 'attested_evidence_capture', 'spec_id': spec_id,
            'declaration_sha256': declaration_sha256, 'sources': [observations[key] for key in identifiers]}
        body = (json.dumps(capture, sort_keys=True, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        publications.append(publish_attested_capture(parent, reports, spec_id,
            artifact=artifact, body=body, actor=capturing_actor))
    return {'declaration_sha256': declaration_sha256,
        'capture_sha256': {record['artifact']: record['sha256'] for record in publications},
        'publications': publications, 'approved': False}


def validate_attested_captures(
    source_repository: Path, *, baseline_ref: str, head_ref: str, spec_path: str | None,
    spec_id: str, capture_root: Path, approval_root: Path, source_bindings: Mapping[str, Any],
    worker_done_at: str, dispatch_at: str, report_paths: Iterable[str] = (),
) -> dict[str, Any] | None:
    """Validate parent-owned captures using actual source reads and fresh probes.

    The parent chooses immutable approval/capture roots and private source bindings;
    completion/dispatch timestamps must come from its real heartbeat/launch path.
    This helper neither authenticates that caller nor accepts a verdict. Normal
    dispatch and final verdict wiring must retain those premises.
    """
    from spec_artifacts import find_attested_evidence_approval, ArtifactError
    declaration = resolve_declared_attested_evidence(source_repository,
        baseline_ref=baseline_ref, head_ref=head_ref, spec_path=spec_path)
    if declaration is None:
        return None
    report_paths = tuple(report_paths)

    def refuse(reason, detail):
        raise DeclaredInputRefusal('attested_evidence', reason, detail)

    import yaml
    for ref in (baseline_ref, head_ref):
        metadata = yaml.safe_load(_spec_frontmatter(
            _blob_text_at_ref(source_repository, ref, declaration['spec_path']) or ''))
        if not isinstance(metadata, dict) or metadata.get('id') != spec_id:
            refuse('attestation_approval_mismatch', 'capture approval belongs to a different committed spec')

    def utc_stamp(value):
        parsed = _parse_iso(value)
        if parsed is None or parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
            refuse('attestation_order_violation', 'explicit UTC capture/completion/dispatch timestamps required')
        return parsed

    done, launched = utc_stamp(worker_done_at), utc_stamp(dispatch_at)
    if done > launched:
        refuse('attestation_order_violation', 'worker completion cannot be later than dispatch')
    try:
        approval = find_attested_evidence_approval(approval_root, spec_id, declaration['declaration_sha256'])
    except ArtifactError as error:
        raise DeclaredInputRefusal('attested_evidence', 'attestation_approval_mismatch', 'exact parent approval unavailable') from error
    rows = declaration['entries']
    expected_artifacts = {row['artifact'] for row in rows}
    if set(approval['capture_sha256']) != expected_artifacts:
        refuse('attestation_approval_mismatch', 'owner approval must pin every exact capture artifact')
    if (not isinstance(source_bindings, Mapping)
            or set(source_bindings) != {row['source'] for row in rows}):
        refuse('attestation_declaration_invalid', 'parent source bindings must cover exactly the declared sources')
    result = {'declaration_sha256': declaration['declaration_sha256'], 'capture_sha256': {}, 'sources': []}
    for artifact in sorted(expected_artifacts):
        contained = _contained_retained_path(capture_root, artifact)
        try:
            if contained is None or not contained[1].is_file():
                raise OSError('capture unavailable')
            body = contained[1].read_bytes()
        except OSError as error:
            raise DeclaredInputRefusal('attested_evidence', 'attestation_drift', 'approved capture unavailable') from error
        digest = hashlib.sha256(body).hexdigest()
        if digest != approval['capture_sha256'][artifact]:
            refuse('attestation_approval_mismatch', 'capture bytes changed; explicit reapproval required')
        candidate_capture = _git_blob_or_none(source_repository, head_ref, artifact)
        if candidate_capture is not None and hashlib.sha256(candidate_capture).hexdigest() != digest:
            refuse('attestation_approval_mismatch', 'candidate capture differs from the approved parent artifact')
        if attested_artifact_is_test_evidence(body):
            refuse('attested_test_evidence', 'test-result capture cannot be attested')
        try:
            capture = json.loads(body, object_pairs_hook=_unique_json_object)
        except (ValueError, UnicodeError, RecursionError) as error:
            raise DeclaredInputRefusal('attested_evidence', 'attestation_declaration_invalid', 'capture must be unambiguous JSON') from error
        if (not isinstance(capture, dict) or set(capture) != {'schema_version', 'kind', 'spec_id', 'declaration_sha256', 'sources'}
                or type(capture.get('schema_version')) is not int or capture['schema_version'] != 1
                or capture.get('kind') != 'attested_evidence_capture' or capture.get('spec_id') != spec_id
                or capture.get('declaration_sha256') != declaration['declaration_sha256']
                or not isinstance(capture.get('sources'), list)):
            refuse('attestation_declaration_invalid', 'capture envelope does not match the declaration')
        expected_sources = {row['source'] for row in rows if row['artifact'] == artifact}
        seen = set()
        for source in capture['sources']:
            if (not isinstance(source, dict) or set(source) != {'identifier', 'identity', 'capture_command', 'captured_at', 'capturing_actor', 'probe'}
                    or not isinstance(source.get('identifier'), str) or source['identifier'] not in expected_sources
                    or source['identifier'] in seen
                    or any(not isinstance(source.get(key), str) or not source[key].strip()
                           or any(c in source[key] for c in '\r\n\0') for key in ('capture_command', 'capturing_actor'))
                    or not re.fullmatch(r'parent:\S[^\r\n|]*', source['capturing_actor'])):
                refuse('attestation_declaration_invalid', 'capture source/provenance fields are invalid')
            identifier = source['identifier']
            seen.add(identifier)
            captured = utc_stamp(source['captured_at'])
            if not captured < done or not captured < launched:
                refuse('attestation_order_violation', 'capture must precede worker completion and verifier dispatch')
            identity = source['identity']
            if (not isinstance(identity, dict) or set(identity) not in ({'sha256'}, {'head', 'blob'})
                    or any(not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}' if key == 'sha256' else r'[0-9a-f]{40}|[0-9a-f]{64}', value)
                           for key, value in identity.items())):
                refuse('attestation_declaration_invalid', 'capture must bind SHA-256 or HEAD and blob')
            recorded = source['probe']
            if (not isinstance(recorded, dict) or set(recorded) != {'schema_version', 'source', 'source_identity', 'tool_version', 'routes', 'admitted', 'reason'}
                    or type(recorded.get('schema_version')) is not int or recorded['schema_version'] != 1
                    or recorded.get('source') != identifier or type(recorded.get('admitted')) is not bool
                    or (recorded.get('reason') is not None and not isinstance(recorded['reason'], str))
                    or not isinstance(recorded.get('source_identity'), dict)
                    or any(recorded['source_identity'].get(key) != value for key, value in identity.items())
                    or not isinstance(recorded.get('routes'), list) or len(recorded['routes']) != 3):
                refuse('attestation_declaration_invalid', 'capture probe identity is invalid')
            route_names = ('external-evidence', 'preflight-proof', 'verifier_evidence_projection')
            for route, name in zip(recorded['routes'], route_names):
                if (not isinstance(route, dict) or set(route) != {'route', 'admitted', 'reason'}
                        or route.get('route') != name or type(route.get('admitted')) is not bool
                        or (route['reason'] is not None and not isinstance(route['reason'], str))):
                    refuse('attestation_declaration_invalid', 'capture must retain all three probe observations')
            if recorded['admitted'] != any(route['admitted'] for route in recorded['routes']):
                refuse('attestation_declaration_invalid', 'capture probe contradicts its routes')
            binding = source_bindings[identifier]
            if (not isinstance(binding, Mapping) or not {'root', 'path'} <= set(binding)
                    or not set(binding) <= {'root', 'path', 'preflight_proof_sha256'}
                    or not isinstance(binding['root'], (str, Path)) or not Path(binding['root']).is_absolute()
                    or not isinstance(binding['path'], str)
                    or (binding.get('preflight_proof_sha256') is not None and
                        (not isinstance(binding['preflight_proof_sha256'], str)
                         or not re.fullmatch(r'[0-9a-f]{64}', binding['preflight_proof_sha256'])))):
                refuse('attestation_declaration_invalid', 'invalid private parent source binding')
            _validate_attested_source_anchor(identifier, Path(binding['root']), binding['path'], capture_root)
            source_file = _contained_retained_path(Path(binding['root']), binding['path'])
            if source_file is not None and source_file[1].is_file():
                try:
                    source_body = source_file[1].read_bytes()
                except OSError:
                    pass  # the fresh probe below must record unavailable drift
                else:
                    if attested_artifact_is_test_evidence(source_body):
                        refuse('attested_test_evidence', 'a capture hash cannot hide native test-result source bytes')
            current = probe_projection(source_repository, source_id=identifier,
                source_root=Path(binding['root']), source_path=binding['path'],
                baseline_ref=baseline_ref, head_ref=head_ref, spec_path=spec_path, spec_id=spec_id,
                report_paths=report_paths, preflight_proof_sha256=binding.get('preflight_proof_sha256'),
                anchor_root=capture_root)
            if recorded['admitted'] or current['admitted']:
                refuse('projectable_source', 'a projection route admits the source')
            if recorded['tool_version'] != current['tool_version']:
                refuse('attestation_drift', 'probe tool changed; recapture and reapproval required')
            reasons = {row['reason'] for row in rows if row['source'] == identifier}
            if len(reasons) != 1 or recorded['reason'] not in reasons:
                refuse('attestation_declaration_invalid', 'capture probe reason does not match the declaration')
            unreachable = 'sha256' not in current['source_identity']
            if unreachable:
                if identifier not in approval['unreachable_sources']:
                    refuse('attestation_drift', 'drift_unverifiable requires explicit owner acknowledgement')
            elif (current['reason'] != recorded['reason']
                    or any(current['source_identity'].get(key) != value for key, value in identity.items())):
                refuse('attestation_drift', 'source bytes or probe reason changed; recapture and reapproval required')
            result['sources'].append({'identifier': identifier, 'drift_unverifiable': unreachable})
        if seen != expected_sources:
            refuse('attestation_declaration_invalid', 'capture omits declared sources')
        result['capture_sha256'][artifact] = digest
    return result


def attested_clause_map(entries: Iterable[Mapping[str, Any]]) -> dict[str, list[str]]:
    """Public clause text only; multiple source proofs do not duplicate a clause."""
    if entries is None or isinstance(entries, (str, bytes, Mapping)):
        raise ValueError('attestation_approval_mismatch: clause entries must be a sequence')
    clauses = {}
    for row in entries:
        if (not isinstance(row, Mapping) or not isinstance(row.get('ac'), str)
                or not isinstance(row.get('clause'), str) or not row['clause'].strip()):
            raise ValueError('attestation_approval_mismatch: malformed clause declaration')
        values = clauses.setdefault(row['ac'], [])
        if row['clause'] not in values:
            values.append(row['clause'])
    return clauses


def validate_attested_verdict_rows(spec_text: str, verdict: Mapping[str, Any],
                                   expected: Mapping[str, list[str]] | None) -> None:
    """Check disclosure and a structural per-AC floor, never invent a verifier pass.

    The verifier's status/evidence must judge the independent remainder. Lexical
    substance excludes identity/relation/status labels; this is not a semantic
    proof that an arbitrary claim can be judged independently.
    """
    from spec_frontmatter import attested_ac_texts
    rows = verdict.get('acs')
    if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
        raise ValueError('attestation_approval_mismatch: per-AC records required')
    if not expected:
        if any(row.get('attested_clauses') not in (None, []) for row in rows):
            raise ValueError('attestation_approval_mismatch: undeclared attested clauses')
        return
    acs = attested_ac_texts(spec_text)
    if (not isinstance(expected, Mapping) or not set(expected) <= set(acs)
            or any(not isinstance(value, list) or not value or any(not isinstance(text, str) or not text for text in value)
                   or len(value) != len(set(value)) for value in expected.values())):
        raise ValueError('attestation_approval_mismatch: invalid approved clause partition')
    seen = set()
    labels = {'ac', 'and', 'or', 'the', 'an', 'is', 'are', 'was', 'were', 'be', 'been',
              'of', 'to', 'in', 'on', 'for', 'with', 'by', 'as', 'it', 'its', 'this', 'that',
              'true', 'false', 'pass', 'passed', 'fail', 'failed', 'ok', 'done', 'verified',
              'independent', 'independently', 'clause', 'evidence'}
    for row in rows:
        ac = row.get('id')
        if not isinstance(ac, str) or ac not in acs or ac in seen:
            raise ValueError('attestation_approval_mismatch: duplicate or unknown AC')
        seen.add(ac)
        stated = row.get('attested_clauses')
        approved = expected.get(ac, [])
        if (not isinstance(stated, list) or any(not isinstance(text, str) for text in stated)
                or len(stated) != len(set(stated)) or sorted(stated) != sorted(approved)):
            raise ValueError('attestation_approval_mismatch: per-AC clauses must match the exact approved text')
        original = acs[ac]
        covered = set()
        for clause in approved:
            if clause not in original:
                raise ValueError('attestation_approval_mismatch: clause is absent from the assigned AC')
            offset = original.find(clause)
            while offset >= 0:
                covered.update(range(offset, offset + len(clause)))
                offset = original.find(clause, offset + 1)
        remainder = ''.join(' ' if offset in covered else character for offset, character in enumerate(original))
        remainder = re.sub(r'^\s*[-*]\s+\[[ xX]\]\s*(?:\*\*)?AC[1-9][0-9]*', '', remainder)
        remainder = re.sub(r'\b(?:AC|R)[1-9][0-9]*\b', '', remainder)
        substantive = [word for word in re.findall(r'[^\W\d_]{2,}', remainder, re.UNICODE)
                       if word.lower() not in labels]
        if verdict.get('verdict') == 'pass' and (not substantive or row.get('status') != 'pass'
                or not isinstance(row.get('evidence'), str) or not row['evidence'].strip()):
            raise ValueError('no_independent_clause: every AC needs a substantive independent remainder that passed')
    if seen != set(acs):
        raise ValueError('attestation_approval_mismatch: every AC must be covered')


def validate_parent_attested_verdict(evidence: Mapping[str, Any], verdict: Mapping[str, Any], *,
    candidate_revision: str, spec_id: str, run_id: str) -> dict[str, Any] | None:
    """Fresh parent checks; public declaration text never substitutes for capture authority."""
    capture = evidence.get('attested_capture')
    declaration = evidence.get('attested_evidence_declaration')
    if capture is None and declaration is None:
        validate_attested_verdict_rows('', verdict, None)
        return None
    try:
        parent = Path(capture['context']['parent_root'])
        if capture['source_head'] != candidate_revision:
            raise ValueError('attestation_approval_mismatch: capture candidate changed')
        expected = attested_clause_map(declaration['entries'])
        spec_text = _blob_text_at_ref(parent, candidate_revision, declaration['spec_path']) or ''
        validate_attested_verdict_rows(spec_text, verdict, expected)
        if verdict.get('verdict') != 'pass':
            return None
        fresh = _prepare_attested_capture_context(parent, baseline_ref=capture['source_baseline'],
            head_ref=candidate_revision, spec_path=declaration['spec_path'], spec_id=spec_id, run_id=run_id,
            report_paths=evidence['explicit_report_paths'], context=capture['context'],
            main_branch=capture['main_branch'], dispatch_at=capture['dispatch_at'])
        actual = resolve_declared_attested_evidence(parent, baseline_ref=capture['source_baseline'],
            head_ref=candidate_revision, spec_path=declaration['spec_path'])
        if (actual != declaration or fresh is None or fresh['context'] != capture['context']
                or fresh['heartbeat_sha256'] != capture['heartbeat_sha256']
                or fresh.get('capture_history') != capture.get('capture_history')
                or fresh['validation']['capture_sha256'] != capture['validation']['capture_sha256']):
            raise ValueError('attestation_approval_mismatch: dispatch capture binding changed')
        record_attested_verdict_validation(parent, declaration['spec_path'], {
            'schema_version': 1, 'spec_id': spec_id, 'run_id': run_id,
            'implementation_head_digest': evidence['implementation_head_digest'],
            'containment_evidence_sha256': hashlib.sha256((json.dumps(dict(evidence), indent=2, sort_keys=True) + '\n').encode()).hexdigest(),
            'checks_only': 'capture_integrity_and_declared_independent_partition',
            'capture_validation': fresh['validation']})
        return fresh['validation']
    except ValueError as error:
        reason = getattr(error, 'reason', str(error).split(':', 1)[0])
        if reason not in ATTESTATION_REFUSALS:
            reason = 'attestation_approval_mismatch'
        raise ValueError(reason + ': parent attestation check refused') from error
    except (KeyError, TypeError, OSError, RuntimeError) as error:
        raise ValueError('attestation_approval_mismatch: parent capture evidence unavailable') from error


def record_attested_verdict_validation(parent: Path, spec_path: str, receipt: Mapping[str, Any]) -> None:
    """Retain current drift_unverifiable observations in the existing evidence index.

    The receipt is not verdict acceptance. Repeated equal observations replay;
    every caller performs the actual checks before consulting this record.
    """
    from spec_artifacts import (reports_root_for_spec_path, _read_index_strict,
        read_indexed_artifact, write_artifact, ArtifactReadError, ArtifactError)
    reports = reports_root_for_spec_path(parent / spec_path)
    spec_id = receipt['spec_id']
    digest = hashlib.sha256(canonical_json(dict(receipt))).hexdigest()
    summary = 'attested verdict validation ' + digest
    state, entries, _ = _read_index_strict(reports, spec_id)
    if state != 'ok':
        raise ValueError('attestation_approval_mismatch: parent evidence index unavailable')
    for entry in reversed(entries):
        if entry.get('type') != 'validation-evidence' or entry.get('summary') != summary:
            continue
        try:
            payload = json.loads(read_indexed_artifact(reports, spec_id, entry.get('path'))['content'],
                                 object_pairs_hook=_unique_json_object)
        except (ArtifactReadError, ValueError):
            continue
        if (isinstance(payload, dict) and payload.get('kind') == 'spec_artifact'
                and type(payload.get('schema_version')) is int and payload['schema_version'] == 1
                and payload.get('spec_id') == spec_id and payload.get('type') == 'validation-evidence'
                and payload.get('actor') == entry.get('actor') == 'parent:attestation-validator'
                and canonical_json(payload.get('attested_verdict_validation')) == canonical_json(dict(receipt))):
            return
    try:
        write_artifact(reports, spec_id, type='validation-evidence', actor='parent:attestation-validator',
            summary=summary, content={'attested_verdict_validation': dict(receipt)},
            filename='attested-verdict-validation-' + digest)
    except ArtifactError as error:
        raise ValueError('attestation_approval_mismatch: parent validation evidence could not be retained') from error


def _project_evidence_projection(destination: Path, body: bytes) -> list[str]:
    """Write the evidence document into one materialized arm snapshot."""
    relative = f"{EVIDENCE_PROJECTION_NAMESPACE}/{EVIDENCE_PROJECTION_FILE}"
    target = destination / relative
    if target.exists():
        raise ValueError(f"projected evidence collides inside the surface: {relative}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if not _within_surface(target.resolve(), destination.resolve()):
        raise ValueError(f"projected evidence resolves outside the surface: {relative}")
    target.write_bytes(body)
    target.chmod(0o644)
    return [relative]


def _withheld_report_paths(
    report_paths: Iterable[str], baseline_objects: dict[str, str], head_objects: dict[str, str],
    same_spec_reports: Iterable[str], same_spec_metrics: Iterable[str],
) -> set[str]:
    """Every path the surface withholds: the complement of the retained-report rule."""
    changed = {
        path for path in {*baseline_objects, *head_objects}
        if baseline_objects.get(path) != head_objects.get(path)
    }
    return {*report_paths, *same_spec_reports, *same_spec_metrics, *changed}


def _checker_provenance(surface_repositories: dict[str, Any]) -> dict[str, Any]:
    baseline_checker = _arm_checker_bytes(surface_repositories.get("baseline"))
    head_checker = _arm_checker_bytes(surface_repositories.get("head"))
    return {
        "checker_provenance": "baseline_arm" if baseline_checker is not None else "installed",
        "candidate_changed_checker": baseline_checker != head_checker,
    }


def _project_external_inputs(
    destination: Path, resolved: Iterable[ResolvedExternalInput],
    records: list[dict[str, Any]],
) -> list[str]:
    """Write the projected evidence into one materialized arm snapshot (R2).

    Only regular files are ever created, always beneath *destination*, and each
    target is re-checked against the surface root after its parents exist. Nothing
    here can produce a link the verifier could follow out of the surface.
    """
    items = list(resolved)
    if not items:
        return []
    surface_root = destination.resolve()
    written: list[str] = []
    for item in items:
        for projected in item.files:
            target = destination / projected.path
            if target.exists():
                raise ValueError(
                    f"projected external input collides inside the surface: {projected.path}"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            if not _within_surface(target.resolve(), surface_root):
                raise ValueError(
                    f"projected external input resolves outside the verifier surface: "
                    f"{projected.path}"
                )
            target.write_bytes(projected.body)
            target.chmod(0o644)
            written.append(projected.path)
    manifest = destination / EXTERNAL_INPUT_NAMESPACE / EXTERNAL_INPUT_MANIFEST
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        json.dumps(external_input_manifest(records), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    manifest.chmod(0o644)
    written.append(f"{EXTERNAL_INPUT_NAMESPACE}/{EXTERNAL_INPUT_MANIFEST}")
    return sorted(written)


def _seal_projected_inputs(roots: Iterable[Path], projected_paths: Iterable[str]) -> None:
    """Make every projection read-only in every materialized location (AC2).

    Runs last, after both arm working directories exist, so no snapshot rebuild
    ever has to clear a read-only file. Git records only the executable bit, so
    dropping write permission leaves both arms byte- and status-clean.
    """
    paths = list(projected_paths)
    for root in roots:
        for relative in paths:
            candidate = root / relative
            if candidate.is_file() and not candidate.is_symlink():
                candidate.chmod(0o444)


def _clear_snapshot(destination: Path) -> None:
    for child in destination.iterdir():
        if child.name == ".git":
            continue
        if child.is_symlink() or child.is_file():
            child.unlink()
        else:
            shutil.rmtree(child)


def _within_surface(candidate: Path, destination: Path) -> bool:
    """True when *candidate* is *destination* itself or lives beneath it."""
    try:
        return Path(os.path.commonpath((destination, candidate))) == destination
    except ValueError:
        # Unrelated roots (or a relative/absolute mix) share no common path.
        return False


def _materialize_symlink(
    link: str, *, target: Path, destination: Path, path: str
) -> dict[str, str] | None:
    """Materialize one tracked symlink into the surface, or refuse it (SPEC-285).

    Three cases, and the distinction the previous single check could not draw:

    * **Relative link text.** Resolved against the entry's own parent inside the
      surface. This is the traversal the containment guard exists for, so a
      resolution outside *destination* is still refused — fail-closed, with the
      path and the link text named (R2/R5).
    * **Absolute link text landing inside the surface.** Kept as a symlink; it
      is already contained.
    * **Absolute link text landing outside the surface.** Not a traversal
      attempt but ordinary out-of-repo content — Argo Home's tracked
      ``AGENTS.md -> ~/.claude/CLAUDE.md`` is the motivating case. Materialized
      as a regular file holding the link text: the entry stays visible and the
      verifier can see what it pointed at, while a plain file cannot be followed
      anywhere, so containment holds trivially (R1/R3/R4).

    ``(target.parent / link)`` is deliberately *not* used for an absolute link:
    pathlib discards the left operand for an absolute right-hand side, which is
    exactly how the old check came to reject every absolute target.

    Returns the containment-evidence record for a transformed entry, or ``None``
    when the entry was materialized as an ordinary symlink.
    """
    if not link:
        raise ValueError(
            f"unrepresentable tracked symlink for verifier surface: {path} "
            f"(empty link target)"
        )
    if PurePosixPath(link).is_absolute():
        if _within_surface(Path(link).resolve(), destination):
            target.symlink_to(link)
            return None
        target.write_bytes(link.encode("utf-8", "surrogateescape"))
        target.chmod(0o644)
        return {"path": path, "target": link, "handling": "link-text-file"}
    if not _within_surface((target.parent / link).resolve(), destination):
        raise ValueError(
            f"relative tracked symlink traverses out of the verifier surface: "
            f"{path} -> {link} (resolves outside the surface destination)"
        )
    target.symlink_to(link)
    return None


def _tracked_objects_matching(
    source_repository: Path,
    ref: str,
    *,
    predicate,
) -> dict[str, str]:
    """Return tracked ``{path: blob_id}`` pairs at one trusted ref matching *predicate*."""
    objects: dict[str, str] = {}
    entries = _git_bytes(source_repository, "ls-tree", "-rz", ref).split(b"\0")
    for raw in entries:
        if not raw:
            continue
        metadata, raw_path = raw.split(b"\t", 1)
        _mode, kind, object_id = metadata.decode("ascii").split()
        path = _normalise_repo_path(raw_path.decode("utf-8", "surrogateescape"))
        if kind == "blob" and predicate(path):
            objects[path] = object_id
    return objects


def _tracked_report_objects(
    source_repository: Path,
    ref: str,
    *,
    report_paths: Iterable[str],
) -> dict[str, str]:
    """Return tracked report paths and blob IDs for one trusted ref."""
    return _tracked_objects_matching(
        source_repository, ref,
        predicate=lambda path: is_verifier_report_path(path, explicit=report_paths),
    )


def _tracked_metrics_objects(source_repository: Path, ref: str) -> dict[str, str]:
    """Return tracked metrics paths and blob IDs for one trusted ref."""
    return _tracked_objects_matching(
        source_repository, ref, predicate=is_verifier_metrics_path,
    )


DOCUMENT_CLASSES = frozenset({"product_source", "required_deliverable", "optional_conclusion", "unclassified"})
DOCUMENT_INTAKE_KEY = "document_intake"
DOCUMENT_INTAKE_PATH = ".nightshift-verifier-intake.json"


def _document_objects(source: Path, ref: str) -> dict[str, str]:
    """Regular tracked artifacts only; symlinks retain the existing containment rules."""
    objects = {}
    for raw in _git_bytes(source, "ls-tree", "-rz", ref).split(b"\0"):
        if not raw:
            continue
        metadata, raw_path = raw.split(b"\t", 1)
        mode, kind, object_id = metadata.decode("ascii").split()
        if kind == "blob" and mode in {"100644", "100755"}:
            objects[_normalise_repo_path(raw_path.decode("utf-8", "surrogateescape"))] = object_id
    return objects


def document_intake_inventory(source: Path, *, baseline_ref: str, head_ref: str, spec_id: str,
                              spec_path: str | None, excluded_paths: Iterable[str] = ()) -> dict[str, Any]:
    """Neutral content-review skeleton; unclassified output is never permission.

    All changed artifacts require explicit roles, including code/assets. Context
    paths and same-spec narrative content nominate additional review, not access.
    The existing spec projection and report/metrics withholding own their inputs.
    """
    spec_id = normalise_spec_identity(spec_id)
    revisions = {arm: _run_git(source, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
                 for arm, ref in (("baseline", baseline_ref), ("head", head_ref))}
    objects = {arm: _document_objects(source, revision) for arm, revision in revisions.items()}
    excluded = set(excluded_paths)
    if spec_path:
        excluded.add(_normalise_repo_path(spec_path))
    paths = set(objects["baseline"]) | set(objects["head"])
    eligible = {p for p in paths - excluded if objects["baseline"].get(p) != objects["head"].get(p)
                and not is_verifier_report_path(p)}
    changed_paths = sorted({_normalise_repo_path(path.decode("utf-8", "surrogateescape"))
        for path in _git_bytes(source, "diff", "--name-only", "-z",
                               revisions["baseline"], revisions["head"], "--").split(b"\0") if path})
    eligible |= {p for p in changed_paths if p in paths - excluded and not is_verifier_report_path(p)}
    narratives = {p for p in paths - excluded if not is_verifier_report_path(p)
                  and (PurePosixPath(p).suffix.lower() in {".md", ".markdown", ".rst", ".txt", ".adoc"}
                       or ".agent-context" in PurePosixPath(p).parts
                       or PurePosixPath(p).name in {"AGENTS.md", "CLAUDE.md"})}
    context = {p for p in narratives if ".agent-context" in PurePosixPath(p).parts
               or PurePosixPath(p).name in {"AGENTS.md", "CLAUDE.md"}}
    bodies = _git_batch_blobs(source, {oid for p in narratives | eligible for arm in ARM_LABELS
                                      if (oid := objects[arm].get(p)) is not None})
    token = spec_id.lower().encode()
    eligible |= context | {p for p in narratives if any(token in bodies[objects[arm][p]].lower()
                                                       for arm in ARM_LABELS if p in objects[arm])}
    documents = []
    for path in sorted(eligible):
        documents.append({"path": path, "subjects": [], "arms": {
            arm: ({"sha256": hashlib.sha256(bodies[objects[arm][path]]).hexdigest(), "classification": "unclassified"}
                  if path in objects[arm] else None) for arm in ARM_LABELS}})
    return {"schema_version": 1, "spec_id": spec_id,
            "baseline_revision_digest": candidate_revision_digest(revisions["baseline"]),
            "candidate_revision_digest": candidate_revision_digest(revisions["head"]),
            "source_changed_paths": changed_paths,
            "documents": documents}


def prepare_document_intake_inventory(source: Path, *, baseline_ref: str, head_ref: str,
                                      spec_id: str, spec_path: str | None,
                                      report_paths: Iterable[str], main_branch: str = 'main') -> dict[str, Any]:
    """Neutral parent review input using normal preparation's protected inputs."""
    refs = {arm: _run_git(source, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
            for arm, ref in (("baseline", baseline_ref), ("head", head_ref))}
    reports = tuple(sorted({_normalise_repo_path(path) for path in report_paths}))
    report_objects = {arm: _tracked_report_objects(source, ref, report_paths=reports)
                      for arm, ref in refs.items()}
    metrics_objects = {arm: _tracked_metrics_objects(source, ref) for arm, ref in refs.items()}
    same_reports = same_spec_report_exclusions(source, spec_id=spec_id, report_objects=report_objects)
    same_metrics = same_spec_report_exclusions(source, spec_id=spec_id, report_objects=metrics_objects)
    excluded = _withheld_report_paths(reports, report_objects["baseline"], report_objects["head"],
                                      same_reports, same_metrics)
    declaration = resolve_declared_attested_evidence(source, baseline_ref=refs['baseline'],
        head_ref=refs['head'], spec_path=spec_path)
    if declaration is not None:
        excluded |= {row['artifact'] for row in declaration['entries']}
    history = _retained_capture_history_context(source, spec_id=spec_id,
        spec_path=spec_path, main_branch=main_branch)
    if history is not None:
        excluded |= {row['artifact'] for row in history['history']['entries']}
    return document_intake_inventory(source, baseline_ref=refs["baseline"], head_ref=refs["head"],
                                     spec_id=spec_id, spec_path=spec_path, excluded_paths=excluded)


def resolve_document_intake(source: Path, *, baseline_ref: str, head_ref: str, spec_id: str,
                            spec_path: str | None, excluded_paths: Iterable[str] = (),
                            classification: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Validate exact content classifications, never a claim of independence.

    Optional conclusions are absent from each arm; required/product content is
    retained. Object aliases that could re-expose a withheld body refuse, rather
    than silently removing required source from the other arm.
    """
    revisions = {arm: _run_git(source, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
                 for arm, ref in (("baseline", baseline_ref), ("head", head_ref))}
    excluded_paths = tuple(excluded_paths)
    expected = document_intake_inventory(source, baseline_ref=revisions["baseline"], head_ref=revisions["head"],
        spec_id=spec_id, spec_path=spec_path, excluded_paths=excluded_paths)
    def refuse(reason, detail):
        raise DeclaredInputRefusal(DOCUMENT_INTAKE_KEY, reason, detail)
    if classification is None:
        if expected["documents"]:
            refuse("document_intake_unclassified", "review the exact inventory content before dispatch")
        classification = expected
    if not isinstance(classification, Mapping) or set(classification) != set(expected):
        refuse("document_intake_shape", "use the closed content classification shape; no independence assertions")
    if type(classification.get("schema_version")) is not int or classification["schema_version"] != 1:
        refuse("document_intake_shape", "schema_version must be integer1")
    for key in ("spec_id", "baseline_revision_digest", "candidate_revision_digest", "source_changed_paths"):
        if classification.get(key) != expected[key]:
            refuse("document_intake_identity", "classification belongs to different assigned inputs")
    rows = classification.get("documents")
    if not isinstance(rows, list) or len(rows) != len(expected["documents"]):
        refuse("document_intake_inventory", "classify every nominated artifact exactly once")
    by_path = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"path", "subjects", "arms"} or not isinstance(row["path"], str):
            refuse("document_intake_shape", "malformed artifact row")
        if row["path"] in by_path:
            refuse("document_intake_inventory", "duplicate artifact classification")
        subjects = row["subjects"]
        if (not isinstance(subjects, list) or any(not isinstance(item, str) or not re.fullmatch(r"AC[1-9][0-9]*", item) for item in subjects)
                or len(set(subjects)) != len(subjects)):
            refuse("document_intake_subject", "subjects must be unique contractual AC identifiers")
        by_path[row["path"]] = row
    if set(by_path) != {r["path"] for r in expected["documents"]}:
        refuse("document_intake_inventory", "classification paths differ from actual source inventory")
    withheld = {arm: [] for arm in ARM_LABELS}
    for original in expected["documents"]:
        row = by_path[original["path"]]
        arms = row["arms"]
        if not isinstance(arms, dict) or set(arms) != set(ARM_LABELS):
            refuse("document_intake_shape", "classify both assigned arms")
        for arm in ARM_LABELS:
            recorded, actual = arms[arm], original["arms"][arm]
            if actual is None:
                if recorded is not None:
                    refuse("document_intake_content", "classification invents an absent artifact")
                continue
            if not isinstance(recorded, dict) or set(recorded) != {"sha256", "classification"}:
                refuse("document_intake_shape", "invalid source classification")
            if recorded["sha256"] != actual["sha256"]:
                refuse("document_intake_content", "source content changed after classification")
            kind = recorded["classification"]
            if not isinstance(kind, str) or kind not in DOCUMENT_CLASSES:
                refuse("document_intake_shape", "unknown content role")
            if kind == "unclassified":
                refuse("document_intake_unclassified", "ambiguous content cannot grant access")
            if kind == "required_deliverable" and not row["subjects"]:
                refuse("document_intake_subject", "required deliverables need relevant AC subjects")
            if kind == "optional_conclusion":
                withheld[arm].append(row["path"])
    objects = {arm: _document_objects(source, revision) for arm, revision in revisions.items()}
    hidden_ids = {objects[arm][path] for arm in ARM_LABELS for path in withheld[arm]}
    excluded = set(excluded_paths)
    for arm in ARM_LABELS:
        if any(oid in hidden_ids and path not in withheld[arm] and path not in excluded for path, oid in objects[arm].items()):
            refuse("document_intake_alias", "a retained source alias would expose optional conclusions")
    manifest = {**expected, "documents": [copy.deepcopy(by_path[row["path"]]) for row in expected["documents"]]}
    return {"manifest": manifest, "withheld": withheld,
            "manifest_sha256": hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}


def _document_intake_bytes(record: Mapping[str, Any]) -> bytes:
    return (json.dumps(record["manifest"], sort_keys=True, separators=(",", ":")) + "\n").encode()


def _document_contract_binding(evidence: Mapping[str, Any]) -> dict[str, str] | None:
    normalisation = evidence.get("spec_normalisation")
    if evidence.get(DOCUMENT_INTAKE_KEY) is not None and isinstance(normalisation, dict):
        head = normalisation.get("arms", {}).get("head", {})
        if head.get("present"):
            return {"path": normalisation["spec_path"], "sha256": head["projected_sha256"]}
    return None


def _unique_json_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate input key")
        value[key] = item
    return value


def load_document_intake(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("classification input must be a regular file")
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_json_object)
        if not isinstance(value, dict):
            raise ValueError("classification input must be an object")
        return value
    except (OSError, ValueError) as error:
        raise DeclaredInputRefusal(DOCUMENT_INTAKE_KEY, "document_intake_input", "classification input is unreadable or malformed") from error


def _document_filesystem_exposures(destination: Path, optional_hashes: set[str]) -> set[str]:
    exposed_hashes = set()
    if optional_hashes:
        def unreadable(error):
            raise ValueError("cannot inspect optional document filesystem reachability") from error
        for directory, children, files in os.walk(destination, onerror=unreadable):
            children[:] = [name for name in children if name != ".git"]
            for name in children:
                child = Path(directory) / name
                if child.is_symlink() and not child.resolve(strict=True).is_relative_to(destination):
                    raise ValueError("document intake directory alias leaves assigned surface")
            for name in files:
                target = Path(directory) / name
                if name == ".git":
                    continue
                if not target.resolve(strict=True).is_relative_to(destination) or not target.is_file():
                    raise ValueError("document intake file alias leaves assigned surface or is not regular")
                digest = hashlib.sha256(target.read_bytes()).hexdigest()
                if digest in optional_hashes:
                    exposed_hashes.add(digest)
    return exposed_hashes


def _document_object_probes(source: Path, destination: Path, record: Mapping[str, Any],
                            refs: Mapping[str, str]) -> list[dict[str, Any]]:
    """Check optional bytes absent even as dangling/other-format Git objects.

    hash-object without -w computes the destination format's blob ID and writes
    nothing. Generated projections containing the same bytes also fail this test.
    """
    probes = []
    optional_hashes = {entry["sha256"] for row in record["manifest"]["documents"]
                       for entry in row["arms"].values()
                       if entry is not None and entry["classification"] == "optional_conclusion"}
    exposed_hashes = _document_filesystem_exposures(destination, optional_hashes)
    for row in record["manifest"]["documents"]:
        for arm in ARM_LABELS:
            entry = row["arms"][arm]
            if entry is None or entry["classification"] != "optional_conclusion":
                continue
            body = _git_bytes(source, "show", f"{refs[arm]}:{row['path']}")
            if hashlib.sha256(body).hexdigest() != entry["sha256"]:
                raise ValueError("document intake source content changed")
            hashed = subprocess.run(["git", "-C", str(destination), "hash-object", "--stdin"],
                                    input=body, capture_output=True, env=_git_environment())
            oid = hashed.stdout.decode("ascii").strip()
            if hashed.returncode or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid):
                raise ValueError("cannot compute withheld document object identity")
            probe = subprocess.run(["git", "-C", str(destination), "cat-file", "--batch-check=%(objectname) %(objecttype)"],
                                   input=(oid + "\n").encode(), capture_output=True, env=_git_environment())
            output = probe.stdout.decode("ascii", "replace").strip()
            if probe.returncode or not (output == oid + " missing" or output.startswith(oid + " blob")):
                raise ValueError("cannot establish withheld document object reachability")
            target = destination / f"verifier-{arm}" / row["path"]
            path_absent = not target.exists() and not target.is_symlink()
            if arm == "head":
                root_target = destination / row["path"]
                path_absent = path_absent and not root_target.exists() and not root_target.is_symlink()
            probes.append({"arm": arm, "path": row["path"], "sha256": entry["sha256"],
                           "object_id": oid, "object_unreachable": output == oid + " missing",
                           "filesystem_unreachable": entry["sha256"] not in exposed_hashes,
                           "path_unreachable": bool(path_absent)})
    return probes


def _document_retained_probes(destination: Path, arms: Mapping[str, str], record: Mapping[str, Any]) -> list[dict[str, Any]]:
    probes = []
    for row in record["manifest"]["documents"]:
        for arm in ARM_LABELS:
            entry = row["arms"][arm]
            if entry is None or entry["classification"] == "optional_conclusion":
                continue
            target = Path(arms[arm]) / row["path"]
            matched = False
            try:
                committed = _git_bytes(destination, "show", f"verifier-{arm}:{row['path']}")
                matched = (target.is_file() and not target.is_symlink()
                           and target.resolve().is_relative_to(Path(arms[arm]).resolve())
                           and hashlib.sha256(target.read_bytes()).hexdigest() == entry["sha256"]
                           and hashlib.sha256(committed).hexdigest() == entry["sha256"])
            except (OSError, ValueError, RuntimeError):
                pass
            probes.append({"arm": arm, "path": row["path"], "sha256": entry["sha256"], "retained_exact": bool(matched)})
    return probes


def check_document_intake(plan: Mapping[str, Any], *, path: str, phase: str,
                          derived_subjects: Iterable[str] = (), arm: str | None = None) -> dict[str, Any]:
    """Check access against a trusted parent dispatch plan, without returning bodies.

    Subject/phase declarations enforce the instruction contract only. They do
    not prove independent thought, authorize a verdict or clear prior exposure.
    No source repository, original optional body or evidence store is consulted.
    """
    def refused(reason):
        return {"result": "unverifiable", "reasons": [reason]}
    try:
        if phase not in {"before_derivation", "after_derivation"}:
            return refused("document_intake_order")
        if arm is not None and arm not in ARM_LABELS:
            return refused("document_intake_identity")
        selected_arms = (arm,) if arm is not None else ARM_LABELS
        path = _normalise_repo_path(path)
        record = plan[DOCUMENT_INTAKE_KEY]
        manifest = record["manifest"]
        if (manifest["spec_id"] != plan["spec_id"]
                or hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest() != record["manifest_sha256"]
                or record["projected_path"] != DOCUMENT_INTAKE_PATH
                or hashlib.sha256(_document_intake_bytes(record)).hexdigest() != record["projected_sha256"]):
            return refused("document_intake_identity")
        rows = [row for row in manifest["documents"] if row["path"] == path]
        if len(rows) != 1:
            return refused("document_intake_inventory")
        row = rows[0]
        entries = [row["arms"][label] for label in selected_arms if row["arms"][label] is not None]
        if not entries or any(entry["classification"] not in DOCUMENT_CLASSES - {"unclassified"} for entry in entries):
            return refused("document_intake_unclassified")
        if any(entry["classification"] == "optional_conclusion" for entry in entries):
            return refused("document_intake_optional")
        subjects = list(derived_subjects)
        required = any(entry["classification"] == "required_deliverable" for entry in entries)
        if (any(not isinstance(subject, str) or not re.fullmatch(r"AC[1-9][0-9]*", subject) for subject in subjects)
                or len(set(subjects)) != len(subjects)):
            return refused("document_intake_subject")
        if required and (not row["subjects"] or phase != "after_derivation"
                         or not set(row["subjects"]) <= set(subjects)):
            return refused("document_intake_order")
        repository = Path(plan["repository"]).resolve()
        roots = {arm: Path(plan["arm_working_directories"][arm]).resolve() for arm in ARM_LABELS}
        before = {}
        for arm, root in roots.items():
            if root != repository / f"verifier-{arm}":
                return refused("document_intake_identity")
            expected_commit = plan[f"{arm}_commit"]
            if (_run_git(root, "rev-parse", "HEAD").strip() != expected_commit
                    or _run_git(repository, "rev-parse", f"verifier-{arm}^{{commit}}").strip() != expected_commit):
                return refused("document_intake_identity")
            before[arm] = capture_verifier_footprint(root)
            if {"tree": before[arm].tree, "porcelain": before[arm].porcelain} != plan["footprint_before"][arm]:
                return refused("document_intake_footprint")
            if (not _projection_is_contained(root, DOCUMENT_INTAKE_PATH, record["projected_sha256"])
                    or _git_bytes(root, "show", f"HEAD:{DOCUMENT_INTAKE_PATH}") != _document_intake_bytes(record)):
                return refused("document_intake_surface_changed")
        if required or subjects:
            contract = plan["document_intake_contract"]
            contract_path = _normalise_repo_path(contract["path"])
            body = _git_bytes(roots["head"], "show", f"HEAD:{contract_path}")
            if (hashlib.sha256(body).hexdigest() != contract["sha256"]
                    or not _projection_is_contained(roots["head"], contract_path, contract["sha256"])):
                return refused("document_intake_surface_changed")
            actual_subjects = acceptance_criterion_ids(body.decode("utf-8"))
            if not set(subjects) <= actual_subjects or not set(row["subjects"]) <= actual_subjects:
                return refused("document_intake_subject")
        if not all(probe["retained_exact"] for probe in _document_retained_probes(
                repository, {arm: str(root) for arm, root in roots.items()},
                {"manifest": {"documents": [row]}})):
            return refused("document_intake_surface_changed")
        for arm, entry in row["arms"].items():
            target = roots[arm] / path
            if entry is None and (target.exists() or target.is_symlink()):
                return refused("document_intake_surface_changed")
        # Recheck withheld objects and arbitrary filesystem aliases at intake;
        # dispatch-time probes alone cannot justify access after tampering.
        for probe in record["object_probes"]:
            if not all(probe.get(key) is True for key in ("object_unreachable", "path_unreachable", "filesystem_unreachable")):
                return refused("document_intake_identity")
            oid = probe["object_id"]
            observed = subprocess.run(["git", "-C", str(repository), "cat-file", "--batch-check=%(objectname) %(objecttype)"],
                                      input=(oid+"\n").encode(), capture_output=True, env=_git_environment())
            if observed.returncode or observed.stdout.strip() != (oid+" missing").encode():
                return refused("document_intake_object_reachable")
            target = roots[probe["arm"]] / probe["path"]
            if target.exists() or target.is_symlink():
                return refused("document_intake_object_reachable")
        if _document_filesystem_exposures(repository, {probe["sha256"] for probe in record["object_probes"]}):
            return refused("document_intake_object_reachable")
        if any(capture_verifier_footprint(root) != before[arm] for arm, root in roots.items()):
            return refused("document_intake_footprint")
        return {"result": "verified", "reasons": [], "path": path, "phase": phase,
                "subjects": sorted(subjects), "arms": {arm: entry["sha256"] if entry else None
                                                        for arm, entry in row["arms"].items() if arm in selected_arms}}
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
        return refused("document_intake_binding_unavailable")


_LINK_TOKEN_RE = re.compile(r"[^\s()<>\"'`\[\]{},;|]+")


def _referenced_placeholder_paths(
    source_repository: Path,
    ref: str,
    *,
    candidates: Iterable[str],
    report_paths: Iterable[str],
    retained_report_paths: Iterable[str],
    same_spec_metrics_paths: Iterable[str],
) -> set[str]:
    """Return the withheld *candidates* that this arm's retained text refers to (SPEC-398).

    A placeholder exists to keep a retained document's link to a withheld report
    resolvable. A candidate is therefore given one only when it is tracked in this
    arm's own tree *and* some file that survives into the arm names it, either as a
    relative link that resolves to it (or as its exact repo-root-relative path). A candidate nothing
    refers to stays fully absent and unreachable, exactly as before. The scan is the
    same one the dispatch gate recomputes from the source.
    """
    wanted = set(candidates)
    if not wanted:
        return set()
    retained = set(retained_report_paths)
    same_spec_metrics = set(same_spec_metrics_paths)
    present: set[str] = set()
    scannable: dict[str, str] = {}
    for raw in _git_bytes(source_repository, "ls-tree", "-rz", ref).split(b"\0"):
        if not raw:
            continue
        metadata, raw_path = raw.split(b"\t", 1)
        mode, kind, object_id = metadata.decode("ascii").split()
        path = _normalise_repo_path(raw_path.decode("utf-8", "surrogateescape"))
        if kind != "blob":
            continue
        if path in same_spec_metrics:
            continue
        if path in wanted and path not in retained:
            present.add(path)
            continue
        if is_verifier_report_path(path, explicit=report_paths) and path not in retained:
            continue
        if mode in {"100644", "100755"}:
            scannable[path] = object_id
    if not present:
        return set()
    bodies = _git_batch_blobs(source_repository, scannable.values())
    referenced: set[str] = set()
    for path, object_id in sorted(scannable.items()):
        try:
            text = bodies[object_id].decode("utf-8")
        except UnicodeDecodeError:
            continue
        directory = str(PurePosixPath(path).parent)
        for token in _LINK_TOKEN_RE.findall(text):
            if "/" not in token:
                continue
            target = token.split("#", 1)[0].split("?", 1)[0]
            if not target:
                continue
            try:
                resolved = _normalise_repo_path(
                    os.path.normpath(os.path.join(directory, target))
                )
            except ValueError:
                resolved = ""
            if resolved in present:
                referenced.add(resolved)
            elif target in present:
                referenced.add(target)
    return referenced


def _materialize_ref(
    source_repository: Path,
    destination: Path,
    ref: str,
    *,
    report_paths: Iterable[str],
    retained_report_paths: Iterable[str] = (),
    same_spec_metrics_paths: Iterable[str] = (),
    placeholder_paths: Iterable[str] = (),
    placeholders_written: list[str] | None = None,
    optional_conclusion_paths: Iterable[str] = (),
) -> tuple[list[str], list[dict[str, str]], list[str]]:
    """Materialize one tracked snapshot without sharing the source object DB.

    Returns the withheld paths, the per-entry record of every tracked symlink
    materialized as something other than a symlink (SPEC-285), and every path
    actually written to *destination* from the source ref's tracked tree (SPEC-342).
    The withheld-paths list and the materialized-paths list are kept apart
    deliberately: a withheld path must be *unreachable* from the surface, while a
    materialized entry is present on disk and must survive into the arm's commit
    even if the destination's own (also source-tracked) ``.gitignore`` would
    otherwise cause a plain ``git add -A`` to skip it -- a source-tracked file
    that also matches an ignore pattern (e.g. a force-added, intentionally
    retained report) must still end up in the commit with identical bytes.
    """
    _clear_snapshot(destination)
    surface_root = destination.resolve()
    excluded: list[str] = []
    transformed: list[dict[str, str]] = []
    materialized: list[str] = []
    placeholders: list[str] = []
    placeholder_set = _referenced_placeholder_paths(
        source_repository, ref,
        candidates=placeholder_paths,
        report_paths=report_paths,
        retained_report_paths=retained_report_paths,
        same_spec_metrics_paths=same_spec_metrics_paths,
    )
    retained = set(retained_report_paths)
    same_spec_metrics = set(same_spec_metrics_paths)
    optional_conclusions = set(optional_conclusion_paths)
    entries = _git_bytes(source_repository, "ls-tree", "-rz", ref).split(b"\0")
    for raw in entries:
        if not raw:
            continue
        metadata, raw_path = raw.split(b"\t", 1)
        mode, kind, object_id = metadata.decode("ascii").split()
        path = _normalise_repo_path(raw_path.decode("utf-8", "surrogateescape"))
        if path in optional_conclusions:
            excluded.append(path)
            continue
        if path in same_spec_metrics:
            excluded.append(path)
            continue
        if is_verifier_report_path(path, explicit=report_paths) and path not in retained:
            excluded.append(path)
            if path in placeholder_set and kind == "blob":
                # SPEC-398: only because the withheld path exists in this arm's
                # own tree. The withheld blob is never read here.
                target = destination / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(PLACEHOLDER_REPORT_BODY.encode("utf-8"))
                target.chmod(0o644)
                placeholders.append(path)
                materialized.append(path)
            continue
        if kind != "blob" or mode not in {"100644", "100755", "120000"}:
            raise ValueError(f"unsupported tracked entry for verifier surface: {path} ({mode} {kind})")
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        body = _git_bytes(source_repository, "cat-file", "blob", object_id)
        if mode == "120000":
            record = _materialize_symlink(
                body.decode("utf-8", "surrogateescape"),
                target=target, destination=surface_root, path=path,
            )
            if record is not None:
                transformed.append(record)
        else:
            target.write_bytes(body)
            target.chmod(0o755 if mode == "100755" else 0o644)
        materialized.append(path)
    if placeholders_written is not None:
        placeholders_written.extend(sorted(placeholders))
    return sorted(excluded), sorted(transformed, key=lambda record: record["path"]), sorted(materialized)


def _placeholder_intact(repository: Path, ref: str, path: str) -> bool:
    """True when *path* at *ref* holds exactly the fixed placeholder body (SPEC-398)."""
    probe = subprocess.run(
        ["git", "-C", str(repository), "show", f"{ref}:{path}"],
        capture_output=True, check=False, env=_git_environment(),
    )
    return probe.returncode == 0 and probe.stdout == PLACEHOLDER_REPORT_BODY.encode("utf-8")


# ---- SPEC-NS-KIT-002-005: contractual spec projection (R1/R1a/R1b)

SPEC_PROJECTION_MARKER = "<!-- nightshift-verifier-projection: contractual sections only -->"
SPEC_PROOF_SECTIONS = ("Requirements", "Acceptance Criteria")
SPEC_CONTRACT_SECTIONS = (*SPEC_PROOF_SECTIONS, "Out of Scope")
# BUG-NS-KIT-140 R1: the AC Amendments table follows Acceptance Criteria verbatim; it names the
# criterion text in force, so withholding it left the verifier judging a superseded line.
SPEC_PROJECTED_SECTIONS = (
    "Requirements", "Acceptance Criteria", "AC Amendments", "Out of Scope", "Scope Amendments",
)
_CHECKBOX_LINE_RE = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+)\[([xX ])\]((?:\s.*)?)$")


class SpecProjectionError(ValueError):
    """The verifier's spec copy could not be proven to keep the contract text."""


class ProjectedSectionsError(SpecProjectionError):
    def __init__(self, reason: str, detail: str):
        self.reason = reason
        super().__init__(f"{reason}: {detail}")


# BUG308: declarations cannot turn retained author/lifecycle outcomes into contract.
SPEC_WITHHELD_SECTION_CATEGORIES = (
    "state rationale", "block reason", "blocker", "unblock", "live execution",
    "outcome", "outcomes", "result", "results", "finding", "findings", "conclusion", "conclusions",
    "verification", "retrospective",
    "implementation notes", "test evidence", "test results", "context", "progress", "session notes",
)


def _section_prefix_matches(prefix: str, heading: str) -> bool:
    return heading == prefix or heading.startswith(prefix + " ")


def _withheld_section_collision(heading: str) -> bool:
    text = " ".join(re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKC", heading).casefold()))
    return any(text == term or text.startswith(term + " ") or term.startswith(text + " ")
               or (" " + term + " ") in (" " + text + " ")
               for term in SPEC_WITHHELD_SECTION_CATEGORIES)


def projected_section_declarations(config: Mapping[str, Any]) -> tuple[str, ...]:
    """Closed optional config list; shared with install admission, never spec YAML."""
    if "verification" not in config:
        return ()
    verification = config["verification"]
    if not isinstance(verification, dict):
        raise ProjectedSectionsError("projected_sections_invalid", "verification must be a mapping")
    if "projected_sections" not in verification:
        return ()
    items = verification["projected_sections"]
    if (not isinstance(items, list) or len(items) > 16
            or any(not isinstance(item, str) or not item or item != item.strip()
                   or len(item) > 128 or any(unicodedata.category(c) in {"Cc", "Cf"} for c in item)
                   or any(c in item for c in "#`[]<>\\") for item in items)
            or len(set(items)) != len(items)):
        raise ProjectedSectionsError("projected_sections_invalid", "use at most16 unique nonempty heading strings")
    for item in items:
        if _withheld_section_collision(item):
            raise ProjectedSectionsError("projected_sections_withheld", "declaration collides with a withheld category")
    return tuple(items)


def _extra_contract_headings(spec_text: str, declarations: Iterable[str]) -> tuple[str, ...]:
    raw_headings = re.findall(r"(?m)^## ([^\r\n]+?)\s*$", spec_text)
    headings = tuple(dict.fromkeys(raw_headings))
    selected = tuple(heading for heading in headings if heading not in SPEC_PROJECTED_SECTIONS
                     and any(_section_prefix_matches(prefix, heading) for prefix in declarations))
    if any(_withheld_section_collision(heading)
           or any(unicodedata.category(c) in {"Cc", "Cf"} for c in heading) for heading in selected):
        raise ProjectedSectionsError("projected_sections_withheld", "matched source heading is a withheld category")
    if any(raw_headings.count(heading) > 1 for heading in selected):
        raise SpecProjectionError("projected_section_duplicate: matching headings must be unique")
    return selected


def _referenced_contract_headings(spec_text: str) -> set[str]:
    """Bounded explicit syntax, not inference of arbitrary natural-language intent."""
    contract = "\n".join(_spec_section(spec_text, name) or "" for name in SPEC_PROOF_SECTIONS)
    referenced = set()
    for heading in re.findall(r"(?m)^## ([^\r\n]+?)\s*$", spec_text):
        if heading in SPEC_PROJECTED_SECTIONS:
            continue
        name = heading.split(" (", 1)[0]
        slug = re.sub(r"[^a-z0-9 -]", "", heading.casefold()).replace(" ", "-")
        if (re.search(r"(?i)(?<!\w)" + re.escape(name) + r"\s+(?:table|section)\b", contract)
                or any(re.search(r"[`\"']" + re.escape(label) + r"[`\"']", contract)
                       for label in (heading, name))
                or re.search(r"\]\(#" + re.escape(slug) + r"\)", contract)):
            referenced.add(heading)
    return referenced


def _projected_sections_from_main(source: Path, spec_path: str, main_branch: str) -> tuple[tuple[str, ...], dict]:
    """Resolve only the committed main kit config, including for per-arm contracts."""
    import config_migrations

    relative = (PurePosixPath(_normalise_repo_path(spec_path)).parent.parent / "config.yaml").as_posix()
    commit = subprocess.run(["git", "rev-parse", "--verify", f"{main_branch}^{{commit}}"],
                            cwd=source, capture_output=True, text=True)
    if commit.returncode:
        # Legacy config-free library fixtures need no new main-ref dependency.
        if not _run_git(source, "ls-tree", "HEAD", "--", relative).strip():
            return (), {}
        raise SpecProjectionError("projected_sections_main_unavailable")
    revision = commit.stdout.strip()
    entry = _run_git(source, "ls-tree", revision, "--", relative).strip()
    if not entry:
        return (), {}
    mode = entry.split(maxsplit=1)[0]
    if mode not in {"100644", "100755"}:
        raise SpecProjectionError("projected_sections_config_not_regular")
    raw = _git_bytes(source, "cat-file", "blob", f"{revision}:{relative}")
    try:
        config = config_migrations.merge_config_documents(config_migrations.load_config_documents(raw.decode("utf-8")))
    except (ValueError, UnicodeError) as error:
        raise SpecProjectionError("projected_sections_config_invalid") from error
    declarations = projected_section_declarations(config)
    record = {"path": relative, "main_revision_digest": candidate_revision_digest(revision),
              "sha256": hashlib.sha256(raw).hexdigest(), "declarations": list(declarations)} if declarations else {}
    return declarations, record


def _neutralise_checkboxes(text: str) -> str:
    return "\n".join(
        f"{m.group(1)}[ ]{m.group(3)}" if (m := _CHECKBOX_LINE_RE.match(line)) else line
        for line in text.split("\n")
    )


def _spec_section(text: str, heading: str) -> str | None:
    start = re.search(r"(?m)^## " + re.escape(heading) + r"[ \t]*$", text)
    if start is None:
        return None
    following = re.search(r"(?m)^## ", text[start.end():])
    end = start.end() + following.start() if following else len(text)
    return text[start.start():end].rstrip("\n")


def _same_apart_from_checkbox_state(original: str, projected: str) -> bool:
    """True when the two texts differ only by checkbox markers, the projected one unticked."""
    left, right = original.split("\n"), projected.split("\n")
    if len(left) != len(right):
        return False
    for before, after in zip(left, right):
        if before == after:
            continue
        a, b = _CHECKBOX_LINE_RE.match(before), _CHECKBOX_LINE_RE.match(after)
        if not (a and b and a.group(1) == b.group(1) and a.group(3) == b.group(3) and b.group(2) == " "):
            return False
    return True


def _spec_release_handoff(spec_text: str) -> str | None:
    """Canonical YAML for the exact declared value; absent is distinct from null.

    Parse the original frontmatter before serializing just this contractual key,
    so multiline values and aliases do not inherit missing lifecycle fields.
    Ordinary specs without the key retain the dependency-free projection path.
    """
    frontmatter = _spec_frontmatter(spec_text)
    if "release_handoff" not in frontmatter and "\\" not in frontmatter and not re.search(r"(?m)^\s*<<\s*:", frontmatter):
        return None
    try:
        import yaml
        data = yaml.safe_load(frontmatter)
        if not isinstance(data, dict):
            raise SpecProjectionError("release_handoff frontmatter is not a mapping")
        if "release_handoff" not in data:
            return None
        return yaml.safe_dump(
            {"release_handoff": data["release_handoff"]}, sort_keys=True, allow_unicode=True,
        )
    except (ImportError, ValueError) as exc:
        raise SpecProjectionError("release_handoff cannot be parsed") from exc
    except yaml.YAMLError as exc:
        raise SpecProjectionError("release_handoff cannot be parsed") from exc


def _prove_contract_unchanged(original: str, projected: str, *, projected_sections: Iterable[str] = ()) -> None:
    if _spec_release_handoff(original) != _spec_release_handoff(projected):
        raise SpecProjectionError("projection alters the release_handoff declaration")
    extra = _extra_contract_headings(original, projected_sections)
    missing = _referenced_contract_headings(original) - set(SPEC_PROJECTED_SECTIONS) - set(extra)
    if missing:
        raise SpecProjectionError("projected_section_required: explicit contract reference would be omitted")
    for heading in (*SPEC_PROOF_SECTIONS, *extra):
        before, after = _spec_section(original, heading), _spec_section(projected, heading)
        if before is None:
            if after is not None:
                raise SpecProjectionError(f"projection invented section {heading!r}")
            continue
        if after is None or not _same_apart_from_checkbox_state(before, after):
            raise SpecProjectionError(f"projection alters the {heading!r} text")


def _spec_scope_block(frontmatter_lines: list[str]) -> list[str]:
    for index, line in enumerate(frontmatter_lines):
        if line.rstrip() == "scope:":
            end = index + 1
            while end < len(frontmatter_lines) and (
                not frontmatter_lines[end].strip() or frontmatter_lines[end].startswith((" ", "\t"))
            ):
                end += 1
            return [item for item in frontmatter_lines[index:end] if item.strip()]
    return []


class _AttemptNames:
    """Neutral, indexed placeholders for withheld earlier-attempt artifact names (R1a)."""

    def __init__(self, names: Iterable[str]) -> None:
        self._names = sorted({name for name in names if name}, key=lambda item: (-len(item), item))
        self.used: dict[str, str] = {}

    def _pattern(self, name: str) -> re.Pattern[str]:
        return re.compile(r"(?<![\w./*-])" + re.escape(name) + r"(?![\w/*-]|\.\w)")

    def mentions(self, text: str) -> list[str]:
        return sorted(name for name in self._names if self._pattern(name).search(text))

    def replace(self, text: str) -> str:
        for name in self._names:
            def token(_match: re.Match[str], name: str = name) -> str:
                return self.used.setdefault(name, f"<earlier-attempt-artifact-{len(self.used) + 1}>")
            text = self._pattern(name).sub(token, text)
        return text

    def records(self) -> list[dict[str, str]]:
        return sorted(
            ({"placeholder": value, "name": name} for name, value in self.used.items()),
            key=lambda item: item["placeholder"],
        )


IMPLICIT_SCOPE_RULE = (
    "Kit-owned evidence paths (`reports/**`, `metrics/**`, `red-proofs/**`, `runs/**`, "
    "`knowledge/attempts/**`, `release-handoffs/**`, `reports/_wip/**`, and this spec's own file) "
    "are always writable; a new `SPEC-*.md`/`NFR-*.md` file is writable only in the project's "
    "specs directory; targets with malformed names are never writable."
)


def _complete_scope_summary(summary: str | None, scope: Mapping[str, Any] | None = None) -> str:
    """Presentation only: preserve declarations and add the canonical rule once."""
    declared = (summary or "").replace(". " + IMPLICIT_SCOPE_RULE, "").replace(IMPLICIT_SCOPE_RULE, "").strip(" ;")
    if not declared:
        scope = scope or {}
        writes = scope.get("write") or []
        fields = ["write: " + (", ".join(writes) if writes else "project root (default)")]
        for key in ("read", "deny"):
            values = scope.get(key)
            if values:
                fields.append(f"{key}: " + (values if isinstance(values, str) else ", ".join(values)))
        declared = "; ".join(fields)
    return declared + ". " + IMPLICIT_SCOPE_RULE


def _scope_summary(block: list[str]) -> str:
    entries: list[str] = []
    key: str | None = None
    items: list[str] = []

    def flush() -> None:
        if key is not None and items:
            entries.append(f"{key}: " + ", ".join(items))

    for line in block[1:]:
        header = re.match(r"^\s+([A-Za-z_]+):\s*(.*)$", line)
        if header:
            flush()
            key, items = header.group(1), []
            value = header.group(2).strip()
            if value.startswith("[") and value.endswith("]"):
                items.extend(_unquote_yaml_scalar(part) for part in value[1:-1].split(",") if part.strip())
            elif value:
                items.append(_unquote_yaml_scalar(value))
            continue
        item = re.match(r"^\s*-\s+(.*?)\s*$", line)
        if item and key is not None:
            items.append(_unquote_yaml_scalar(item.group(1)))
    flush()
    if not any(entry.startswith("write:") for entry in entries):
        entries.insert(0, "write: project root (default)")
    return _complete_scope_summary("; ".join(entries))


def project_spec_for_verifier(
    spec_text: str, *, withheld_names: Iterable[str] = (), projected_sections: Iterable[str] = (),
) -> tuple[str, dict[str, Any]]:
    """The verifier's spec copy: contractual sections only, checkboxes neutralised.

    Keeps the frontmatter ``id``, exact semantic ``release_handoff`` value and ``scope:`` block (a missing ``scope:`` would
    resolve to the permissive default), the exact Requirements / Acceptance Criteria /
    Out of Scope sections and the ``## Scope Amendments`` table (so a hand-written
    verdict's ``amended`` classification still recomputes without ``--main-root``), and
    Additional sections come only from the caller's trusted-main config declaration;
    they are proved unchanged and hash-recorded. No status, State rationale or
    unblock history is included. Names of withheld earlier-attempt
    artifacts become neutral placeholders in the scope block and in Out of Scope (the
    gate then refuses to classify from this copy without ``--main-root``, so a placeholder
    can never loosen a ``deny:``); Requirements and Acceptance Criteria are never rewritten.
    A spec without an Acceptance Criteria section is not projected.  The projection
    is proven against the original (:func:`_prove_contract_unchanged`) or this raises.
    """
    if isinstance(projected_sections, (str, bytes)) or projected_sections is None:
        raise ProjectedSectionsError("projected_sections_invalid", "use an iterable of heading strings")
    try:
        items = list(projected_sections)
    except TypeError as error:
        raise ProjectedSectionsError("projected_sections_invalid", "use an iterable of heading strings") from error
    declarations = projected_section_declarations({"verification": {"projected_sections": items}})
    extra = _extra_contract_headings(spec_text, declarations)
    original_sha = hashlib.sha256(spec_text.encode("utf-8", "surrogateescape")).hexdigest()
    if _spec_section(spec_text, "Acceptance Criteria") is None:
        if declarations:
            raise SpecProjectionError("projected_sections_need_acceptance_criteria")
        return spec_text, {
            "projection": "skipped_no_acceptance_criteria",
            "original_sha256": original_sha, "projected_sha256": original_sha,
        }
    names = _AttemptNames(withheld_names)
    frontmatter = _spec_frontmatter(spec_text).split("\n")
    spec_id = next((line for line in frontmatter if re.match(r"^id:\s*\S", line)), None)
    release_contract = _spec_release_handoff(spec_text)
    if release_contract is not None and names.mentions(release_contract):
        raise SpecProjectionError("release_handoff mentions a withheld author artifact")
    block = _spec_scope_block(frontmatter)
    kept_block = [names.replace(line) for line in block]
    mentions: list[str] = []
    sections: list[str] = []
    headings = (*SPEC_PROJECTED_SECTIONS[:2], *extra, *SPEC_PROJECTED_SECTIONS[2:])
    for heading in headings:
        section = _spec_section(spec_text, heading)
        if section is None:
            continue
        if heading in (*SPEC_PROOF_SECTIONS, *extra):
            mentions.extend(names.mentions(section))
        else:
            section = names.replace(section)
        sections.append(_neutralise_checkboxes(section) + "\n")
    head = ["---", *([spec_id] if spec_id else []),
            *(release_contract.splitlines() if release_contract is not None else []), *kept_block, "---"]
    projected = "\n".join(head) + "\n" + SPEC_PROJECTION_MARKER + "\n\n" + "\n".join(sections)
    _prove_contract_unchanged(spec_text, projected, projected_sections=declarations)
    return projected, {
        "projection": "contractual_sections",
        "original_sha256": original_sha,
        "projected_sha256": hashlib.sha256(projected.encode("utf-8", "surrogateescape")).hexdigest(),
        "withheld_names": names.records(),
        "contract_mentions_withheld": sorted(set(mentions)),
        "release_handoff": {
            "present": release_contract is not None,
            "sha256": hashlib.sha256(release_contract.encode("utf-8")).hexdigest()
            if release_contract is not None else None,
        },
        "scope_summary": _scope_summary(kept_block),
        "ac_amendment_rows": _ac_amendment_row_count(spec_text),
        **({"projected_sections": {"declarations": list(declarations), "sections": [
            {"heading": heading, "sha256": hashlib.sha256(
                _neutralise_checkboxes(_spec_section(spec_text, heading)).encode("utf-8", "surrogateescape")
            ).hexdigest()} for heading in extra]}} if declarations else {}),
    }


def _ac_amendment_row_count(spec_text: str) -> int:
    section = _spec_section(spec_text, "AC Amendments") or ""
    rows = [line for line in section.split("\n") if line.lstrip().startswith("|")]
    return max(0, len(rows) - 2)  # header and separator


class ContractRefRefusal(ValueError):
    """``--contract-ref`` cannot be admitted (BUG-NS-KIT-140 R5); nothing is prepared."""

    def __init__(self, reason: str, detail: str) -> None:
        self.reason, self.detail = reason, detail
        super().__init__(f"contract ref refused [{reason}] {detail}")


def resolve_contract_ref(
    source_repository: Path, contract_ref: str, spec_path: str, main_branch: str = "main",
) -> tuple[str, str]:
    """``(commit, spec text)`` at *contract_ref*, which must be main or one of its ancestors."""
    def commit_of(ref: str) -> str | None:
        probe = subprocess.run(
            ["git", "-C", str(source_repository), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            capture_output=True, check=False, env=_git_environment(),
        )
        return probe.stdout.decode("ascii", "replace").strip() if probe.returncode == 0 else None

    commit, main_commit = commit_of(contract_ref), commit_of(main_branch)
    ancestor = commit is not None and main_commit is not None and subprocess.run(
        ["git", "-C", str(source_repository), "merge-base", "--is-ancestor", commit, main_commit],
        capture_output=True, check=False, env=_git_environment(),
    ).returncode == 0
    if not ancestor or commit is None:
        raise ContractRefRefusal(
            "contract_ref_not_main", f"--contract-ref must be {main_branch} or one of its ancestors",
        )
    text = _blob_text_at_ref(source_repository, commit, _normalise_repo_path(spec_path))
    if text is None:
        raise ContractRefRefusal("contract_ref_spec_missing", "the spec is absent at --contract-ref")
    return commit, text


def _contract_projection(
    source_repository: Path, contract_ref: str, spec_path: str, main_branch: str,
    withheld_names: Iterable[str],
) -> tuple[bytes, dict[str, Any], dict[str, str]]:
    commit, text = resolve_contract_ref(source_repository, contract_ref, spec_path, main_branch)
    declarations, config_record = _projected_sections_from_main(source_repository, spec_path, main_branch)
    projected, record = project_spec_for_verifier(text, withheld_names=withheld_names, projected_sections=declarations)
    if config_record:
        record["projection_config"] = config_record
    contract = {
        "ref": contract_ref, "commit": commit,
        "original_sha256": record["original_sha256"], "projected_sha256": record["projected_sha256"],
    }
    return projected.encode("utf-8", "surrogateescape"), {"present": True, **record}, contract


def _spec_projection_for_ref(
    source_repository: Path, ref: str, spec_path: str, withheld_names: Iterable[str],
    *, main_branch: str = "main",
) -> tuple[bytes | None, dict[str, Any]]:
    """Recomputable per-arm projection of the spec at *ref* (``None`` body when absent)."""
    original = _blob_text_at_ref(source_repository, ref, spec_path)
    if original is None:
        return None, {"present": False}
    declarations, config_record = _projected_sections_from_main(source_repository, spec_path, main_branch)
    projected, record = project_spec_for_verifier(original, withheld_names=withheld_names, projected_sections=declarations)
    if config_record:
        record["projection_config"] = config_record
    return projected.encode("utf-8", "surrogateescape"), {"present": True, **record}


def _write_spec_projection(
    destination: Path, spec_path: str, body: bytes | None, record: dict[str, Any],
) -> dict[str, Any]:
    target = destination / spec_path
    if body is not None and target.is_file() and not target.is_symlink():
        target.write_bytes(body)
    elif body is not None:
        record = {"present": False, "projection": "skipped_not_a_regular_file"}
    return record


def spec_normalisation_evidence(
    arms: Mapping[str, dict[str, Any]], spec_path: str,
) -> dict[str, Any]:
    head = arms.get("head", {})
    return {
        "spec_path": spec_path,
        "arms": {label: dict(arms[label]) for label in ARM_LABELS},
        "scope_summary": head.get("scope_summary") or arms.get("baseline", {}).get("scope_summary"),
    }


def _write_refusal_evidence(
    evidence_path: Path, spec_id: str, spec_path: str | None, refusal: DeclaredInputRefusal,
) -> None:
    # R4: a refused input is recorded, not merely raised. The record is durable
    # before the failure propagates, and is deliberately not a surface: nothing
    # of the refused source was read into a snapshot, so no rejected byte can
    # reach either arm.
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    evidence_path.write_text(
        json.dumps({
            "schema_version": CONTAINMENT_EVIDENCE_SCHEMA_VERSION,
            "surface_kind": "refused-declared-external-input",
            "same_spec_id": spec_id,
            "spec_path": spec_path,
            "refusal": {
                "declaration": refusal.declaration,
                "reason": refusal.reason,
                "detail": refusal.detail,
            },
            "declared_external_inputs": refusal.records,
        }, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def prepare_verifier_surface(
    source_repository: Path,
    destination: Path,
    *,
    baseline_ref: str,
    head_ref: str,
    report_paths: Iterable[str],
    evidence_path: Path,
    spec_id: str,
    spec_path: str | None = None,
    preflight_proof_sha256: str | None = None,
    project_spec: bool = False,
    contract_ref: str | None = None,
    main_branch: str = "main",
    document_intake: Mapping[str, Any] | None = None,
    attested_capture_paths: Iterable[str] = (),
) -> dict[str, Any]:
    """Build a standalone Git repo with candidate conclusions removed.

    A linked worktree is deliberately rejected as the destination: worktrees
    share the source object database and therefore leave excluded candidate
    report blobs reachable through Git even when absent from the checkout.

    Three rules withhold a tracked report, and containment evidence records each
    one separately (``explicit_report_paths``, ``same_spec_excluded_paths``, and
    the remainder of ``excluded_paths``):

    * the explicit run-report paths;
    * every report whose path or content identifies *spec_id* (SPEC-239) —
      keyed on subject matter, not on whether the candidate touched the file,
      because a sibling report from an earlier round of the same spec is
      byte-identical across both arms and would otherwise be retained;
    * every remaining report the candidate added, removed, or changed.

    Byte-identical reports belonging to *other* specs are still retained so
    unchanged canonical tests may consume their own fixtures; their exact
    content hashes are recorded in containment evidence.

    Metrics artifacts (SPEC-243-003) get a narrower, fourth rule recorded in
    ``same_spec_excluded_metrics_paths``: a metrics file whose path or content
    identifies *spec_id* is withheld the same way a same-spec report is.
    Unlike reports, an unrelated spec's metrics file is never withheld and
    needs no retention bookkeeping — it was never a candidate for exclusion.

    Same-spec resolution runs before the destination repository exists, so a
    failure to compute it leaves no surface behind at all.

    A tracked symlink whose target is absolute and lands outside the surface is
    materialized as a regular file holding the link text and recorded in
    ``transformed_symlinks`` (SPEC-285); a *relative* link that traverses out is
    still refused outright.

    When *spec_path* names the spec under verification, its predeclared
    external-evidence inputs are resolved before the destination exists, pinned to
    the source repository's committed objects, and projected byte-exactly into
    ``.nightshift-verifier-inputs/`` inside *both* arms (SPEC-288). Evidence
    provenance is not an arm-dependent variable: only the subject repository
    content differs between arms, so the same projection is committed to each. A
    refusal writes durable refusal evidence and leaves no surface at all. Omitting
    *spec_path* — or declaring no external evidence — leaves every byte of this
    function's behaviour as it was.

    With *project_spec* (and *spec_path*), each arm's copy of that spec is replaced by its
    contractual projection (SPEC-NS-KIT-002-005, :func:`project_spec_for_verifier`); the
    original hashes and withheld names go to parent-owned containment evidence under
    ``spec_normalisation``.  Off by default at this library seam (SPEC-NS-KIT-008 flips the default at the
    ``prepare-dispatch`` CLI, whose ``--no-project-spec`` passes False): an unprojected dispatch is unchanged.

    A ``preflight-proof:`` declaration (SPEC-390-002) is projected the same way
    but as a *sanitized parsed document* in ``.nightshift-verifier-proof/``, built
    from the retained result and bound to the candidate by digest; *preflight_proof_sha256*
    is the coordinator's out-of-band digest of that retained result. An absent,
    altered, uncontained, or differently-bound proof is recorded and projected as
    unverifiable, never silently dropped.
    """
    source_repository = source_repository.resolve()
    destination = destination.resolve()
    source_ref_labels = {"baseline": baseline_ref, "head": head_ref}
    baseline_ref, head_ref = (_run_git(source_repository, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
                              for ref in (baseline_ref, head_ref))
    # BUG-NS-KIT-328: an obsolete comparison baseline (the head merged main history the
    # baseline lacks) is refused here, before any evidence, surface or suite work.
    _comparison_context_authority().require_fresh_comparison_context(
        source_repository, consumer="preparation", baseline=baseline_ref, head=head_ref, main_branch=main_branch)
    report_paths = tuple(sorted({_normalise_repo_path(path) for path in report_paths}))
    if destination.exists() and any(destination.iterdir()):
        raise ValueError("verifier surface destination must be empty")
    if Path(evidence_path).resolve().is_relative_to(destination):
        raise ValueError('parent containment evidence must remain outside the verifier surface')
    spec_id = normalise_spec_identity(spec_id)
    try:
        attested_declaration = resolve_declared_attested_evidence(
            source_repository, baseline_ref=baseline_ref, head_ref=head_ref, spec_path=spec_path)
        if attested_declaration is not None and not project_spec:
            raise DeclaredInputRefusal('attested_evidence', 'attestation_declaration_invalid',
                                       'attested evidence requires the sanitized spec projection')
        attested_artifacts = {row['artifact'] for row in attested_declaration['entries']} if attested_declaration else set()
        history_paths = {_normalise_repo_path(path) for path in attested_capture_paths}
        automatic_history = None
        if not history_paths:
            automatic_history = _retained_capture_history_context(source_repository,
                spec_id=spec_id, spec_path=spec_path, main_branch=main_branch, head_ref=head_ref)
            if automatic_history is not None:
                history_paths |= {row['artifact'] for row in automatic_history['history']['entries']}
        attested_artifacts |= history_paths
        resolved_inputs, input_records = resolve_declared_external_inputs(
            source_repository,
            baseline_ref=baseline_ref,
            head_ref=head_ref,
            spec_path=spec_path,
            spec_id=spec_id,
            report_paths=report_paths,
        )
        proof_declarations = resolve_declared_preflight_proofs(
            source_repository, baseline_ref=baseline_ref, head_ref=head_ref,
            spec_path=spec_path,
        )
        if any(declaration[len(PREFLIGHT_PROOF_PREFIX):].strip() in attested_artifacts
               for declaration in proof_declarations):
            raise DeclaredInputRefusal('attested_evidence', 'attestation_declaration_invalid',
                'capture artifacts cannot become projected preflight evidence')
    except DeclaredInputRefusal as refusal:
        _write_refusal_evidence(evidence_path, spec_id, spec_path, refusal)
        raise
    proof_record: dict[str, Any] | None = None
    proof_body = b""
    if proof_declarations:
        _document, proof_record, proof_body = resolve_preflight_proof(
            source_repository, proof_declarations,
            reference_sha256=preflight_proof_sha256,
        )
    baseline_report_objects = _tracked_report_objects(
        source_repository, baseline_ref, report_paths=report_paths
    )
    head_report_objects = _tracked_report_objects(
        source_repository, head_ref, report_paths=report_paths
    )
    same_spec_reports = same_spec_report_exclusions(
        source_repository,
        spec_id=spec_id,
        report_objects={
            "baseline": baseline_report_objects, "head": head_report_objects,
        },
    )
    baseline_metrics_objects = _tracked_metrics_objects(source_repository, baseline_ref)
    head_metrics_objects = _tracked_metrics_objects(source_repository, head_ref)
    same_spec_metrics = same_spec_report_exclusions(
        source_repository,
        spec_id=spec_id,
        report_objects={
            "baseline": baseline_metrics_objects, "head": head_metrics_objects,
        },
    )
    withheld_reports = _withheld_report_paths(report_paths, baseline_report_objects, head_report_objects,
                                               same_spec_reports, same_spec_metrics)
    try:
        intake = resolve_document_intake(source_repository, baseline_ref=baseline_ref, head_ref=head_ref,
            spec_id=spec_id, spec_path=spec_path, excluded_paths=withheld_reports | attested_artifacts, classification=document_intake)
        for ref in (baseline_ref, head_ref):
            if _run_git(source_repository, "ls-tree", ref, "--", DOCUMENT_INTAKE_PATH).strip():
                raise DeclaredInputRefusal(DOCUMENT_INTAKE_KEY, "document_intake_namespace", "reserved parent metadata path exists in source")
        if not intake["manifest"]["documents"] and not attested_artifacts.intersection(intake['manifest']['source_changed_paths']):
            intake = None
    except DeclaredInputRefusal as refusal:
        _write_refusal_evidence(evidence_path, spec_id, spec_path, refusal)
        raise
    # SPEC-391: resolved before any surface exists; a refusal leaves nothing behind.
    try:
        evidence_resolved = resolve_evidence_projection(
            source_repository, baseline_ref=baseline_ref, head_ref=head_ref,
            spec_path=spec_path,
            withheld_paths=lambda: _withheld_report_paths(
                report_paths, baseline_report_objects, head_report_objects,
                same_spec_reports, same_spec_metrics,
            ) | attested_artifacts,
        )
    except DeclaredInputRefusal as refusal:
        _write_refusal_evidence(evidence_path, spec_id, spec_path, refusal)
        raise
    # R1: proven before any surface exists, so an unprovable projection leaves nothing behind.
    spec_projections: dict[str, tuple[bytes | None, dict[str, Any]]] = {}
    spec_contract: dict[str, str] | None = None
    if contract_ref is not None and not (spec_path and project_spec):
        raise ContractRefRefusal("contract_ref_needs_projection", "--contract-ref needs --spec-path and spec projection")
    if spec_path and project_spec:
        withheld_spec_names = sorted({*report_paths, *same_spec_reports, *same_spec_metrics, *attested_artifacts})
        if contract_ref is not None:
            # BUG-NS-KIT-140 R5: one contract, projected from main, for both arms.
            body, arm_record, spec_contract = _contract_projection(
                source_repository, contract_ref, spec_path, main_branch, withheld_spec_names,
            )
            spec_projections = {label: (body, dict(arm_record)) for label in ARM_LABELS}
    if spec_path and project_spec and contract_ref is None:
        spec_projections = {
            label: _spec_projection_for_ref(
                source_repository, ref, _normalise_repo_path(spec_path), withheld_spec_names,
                main_branch=main_branch,
            )
            for label, ref in (("baseline", baseline_ref), ("head", head_ref))
        }
    destination.mkdir(parents=True, exist_ok=True)
    source_common = Path(_run_git(source_repository, "rev-parse", "--git-common-dir").strip())
    if not source_common.is_absolute():
        source_common = (source_repository / source_common).resolve()
    subprocess.run(
        ["git", "init", "-q", str(destination)], check=True, env=_git_environment()
    )
    target_common = Path(_run_git(destination, "rev-parse", "--git-common-dir").strip())
    if not target_common.is_absolute():
        target_common = (destination / target_common).resolve()
    if target_common.resolve() == source_common.resolve():
        raise ValueError("verifier surface may not share the source Git object database")
    _run_git(destination, "config", "user.name", "Nightshift verifier surface")
    _run_git(destination, "config", "user.email", "verifier@example.invalid")
    explicit_reports = set(report_paths)
    # The three withholding rules are recorded as disjoint sets so a reader can
    # reconstruct which one took which path. A run report that is also same-spec is
    # attributed to the explicit rule, which is the narrower and older claim.
    same_spec_exclusions = {
        path: rule
        for path, rule in same_spec_reports.items()
        if path not in explicit_reports
    }
    retained_reports = {
        path: object_id
        for path, object_id in baseline_report_objects.items()
        if path not in explicit_reports
        and path not in same_spec_reports
        and head_report_objects.get(path) == object_id
    }
    retained_bodies = _git_batch_blobs(source_repository, retained_reports.values())
    retained_hashes = {
        path: hashlib.sha256(retained_bodies[object_id]).hexdigest()
        for path, object_id in sorted(retained_reports.items())
    }
    refs = (("baseline", baseline_ref), ("head", head_ref))
    commits: dict[str, str] = {}
    projected_paths: list[str] = []
    excluded_by_ref: dict[str, list[str]] = {}
    transformed_by_ref: dict[str, list[dict[str, str]]] = {}
    placeholders_by_ref: dict[str, list[str]] = {}
    spec_arms: dict[str, dict[str, Any]] = {}
    fixed_env = _git_environment(
        GIT_AUTHOR_DATE="2000-01-01T00:00:00Z",
        GIT_COMMITTER_DATE="2000-01-01T00:00:00Z",
    )
    for label, ref in refs:
        placeholders_by_ref[label] = []
        excluded_by_ref[label], transformed_by_ref[label], materialized_paths = _materialize_ref(
            source_repository,
            destination,
            ref,
            report_paths=report_paths,
            retained_report_paths=retained_reports,
            same_spec_metrics_paths=same_spec_metrics,
            placeholder_paths=same_spec_exclusions,
            placeholders_written=placeholders_by_ref[label],
            optional_conclusion_paths=(set(intake['withheld'][label] if intake else ()) | attested_artifacts)
                if attested_artifacts else (intake['withheld'][label] if intake else ()),
        )
        if spec_path and project_spec:
            spec_arms[label] = _write_spec_projection(
                destination, _normalise_repo_path(spec_path), *spec_projections[label],
            )
        projected_paths = _project_external_inputs(
            destination, resolved_inputs, input_records
        )
        if intake:
            target = destination / DOCUMENT_INTAKE_PATH
            if target.exists() or target.is_symlink():
                raise ValueError("document intake metadata collides with a projected input")
            target.write_bytes(_document_intake_bytes(intake))
            target.chmod(0o444)
        proof_paths = (
            _project_preflight_proof(destination, proof_body) if proof_record else []
        )
        # SPEC-342: force-add exactly the paths this ref's source tree actually
        # tracked (and this function chose to materialize). A plain `add -A`
        # respects the destination's own `.gitignore` -- which is itself a
        # source-tracked file and may deliberately match a retained, tracked
        # path (e.g. a force-added report under an otherwise-ignored
        # directory) -- and would silently drop that file from the arm's
        # commit even though it is genuinely tracked in the source at *ref*.
        # Everything else (external-input projections, worktree bookkeeping)
        # still goes through a plain `add -A` and remains subject to
        # `.gitignore` exactly as before.
        evidence_paths = (
            _project_evidence_projection(destination, evidence_resolved[2])
            if evidence_resolved else []
        )
        _force_add_tracked_paths(destination, [*materialized_paths, *([DOCUMENT_INTAKE_PATH] if intake else [])])
        _run_git(destination, "add", "-A")
        result = subprocess.run(
            ["git", "-C", str(destination), "commit", "--allow-empty", "-qm", f"verifier {label} snapshot"],
            env=fixed_env, capture_output=True, text=True, check=False,
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or f"could not commit {label} snapshot")
        commits[label] = _run_git(destination, "rev-parse", "HEAD").strip()
        _run_git(destination, "tag", f"verifier-{label}")

    # R1/R2 (SPEC-282): both refs so far exist only as tags inside the
    # standalone repository's single working tree (left checked out at
    # whichever ref was materialized last). A verifier confined to read-only
    # commands cannot turn a tag into a runnable filesystem tree itself, so the
    # parent-owned boundary must do it here, from the same sanitized
    # containment projection and without touching the source repository's
    # object database. Two linked worktrees of the standalone repo (not of the
    # source) satisfy that: they share only the *standalone* repo's own object
    # database with each other, never with `source_repository`.
    surface_repositories: dict[str, str] = {}
    for label in ("baseline", "head"):
        arm_dir = destination / f"verifier-{label}"
        _run_git(destination, "worktree", "add", "--detach", str(arm_dir), f"verifier-{label}")
        surface_repositories[label] = str(arm_dir)
    _seal_projected_inputs(
        [destination, *(Path(path) for path in surface_repositories.values())],
        [*projected_paths, *proof_paths, *evidence_paths, *([DOCUMENT_INTAKE_PATH] if intake else []),
         # Intake rechecks the exact projected contract as a read-only input.
         # Seal it after all snapshot rebuilds, in the root and both arm trees.
         *([_normalise_repo_path(spec_path)] if intake and spec_path and project_spec else [])],
    )

    placeholder_records = [
        {"arm": label, "path": path, "sha256": PLACEHOLDER_REPORT_SHA256}
        for label in ("baseline", "head")
        for path in placeholders_by_ref[label]
    ]
    placeholder_keys = {(record["arm"], record["path"]) for record in placeholder_records}
    probes = []
    optional_union = {path for paths in intake["withheld"].values() for path in paths} if intake else set()
    excluded_paths = sorted((set(excluded_by_ref["baseline"]) | set(excluded_by_ref["head"])) - optional_union)
    for path in excluded_paths:
        for label in ("baseline", "head"):
            probe = subprocess.run(
                ["git", "-C", str(destination), "cat-file", "-e", f"verifier-{label}:{path}"],
                capture_output=True, check=False, env=_git_environment(),
            )
            if (label, path) in placeholder_keys:
                # SPEC-398: present by design, but only as the fixed placeholder.
                if not _placeholder_intact(destination, f"verifier-{label}", path):
                    raise RuntimeError("worker report remains reachable from verifier surface")
                probes.append({
                    "ref": label, "path": path, "unreachable": False, "placeholder": True,
                })
                continue
            probes.append({"ref": label, "path": path, "unreachable": probe.returncode != 0})
    if intake:
        for label in ARM_LABELS:
            for path in intake["withheld"][label]:
                probe = subprocess.run(["git", "-C", str(destination), "cat-file", "-e", f"verifier-{label}:{path}"],
                                       capture_output=True, env=_git_environment())
                probes.append({"ref": label, "path": path, "unreachable": probe.returncode != 0})
        intake = {**intake, "projected_path": DOCUMENT_INTAKE_PATH,
                  "projected_sha256": hashlib.sha256(_document_intake_bytes(intake)).hexdigest(),
                  "retained_probes": _document_retained_probes(destination, surface_repositories, intake),
                  "object_probes": _document_object_probes(source_repository, destination, intake,
                                                           {"baseline": baseline_ref, "head": head_ref})}
        if not all(row["object_unreachable"] and row["path_unreachable"] and row["filesystem_unreachable"] for row in intake["object_probes"]):
            refusal = DeclaredInputRefusal(DOCUMENT_INTAKE_KEY, "document_intake_object_reachable", "optional conclusion bytes remain in verifier object database")
            _write_refusal_evidence(evidence_path, spec_id, spec_path, refusal)
            raise refusal
        if not all(row["retained_exact"] for row in intake["retained_probes"]):
            refusal = DeclaredInputRefusal(DOCUMENT_INTAKE_KEY, "document_intake_surface_changed", "required/product source bytes changed in verifier surface")
            _write_refusal_evidence(evidence_path, spec_id, spec_path, refusal)
            raise refusal
    if not probes or not all(probe["unreachable"] or probe.get("placeholder") for probe in probes):
        raise RuntimeError("worker report remains reachable from verifier surface")
    evidence = {
        "schema_version": CONTAINMENT_EVIDENCE_SCHEMA_VERSION,
        "surface_kind": "standalone-sanitized-git",
        "source_refs": source_ref_labels,
        "surface_commits": commits,
        "surface_repositories": surface_repositories,
        "excluded_paths": excluded_by_ref,
        # SPEC-285: entries that are present in the surface but not as the type
        # the source tree carries. Recorded per ref, per entry, with the original
        # link target, so a verifier can tell a transformed entry from one whose
        # content simply differs.
        "transformed_symlinks": transformed_by_ref,
        "explicit_report_paths": list(report_paths),
        "same_spec_id": spec_id,
        "same_spec_excluded_paths": same_spec_exclusions,
        "same_spec_excluded_metrics_paths": dict(sorted(same_spec_metrics.items())),
        "retained_historical_report_sha256": retained_hashes,
        "report_reachability": probes,
        "placeholder_report_paths": placeholder_records,
        "shared_object_database": False,
        "head_tree": _run_git(destination, "rev-parse", "HEAD^{tree}").strip(),
    }
    if intake:
        evidence[DOCUMENT_INTAKE_KEY] = intake
    if attested_declaration is not None:
        evidence['attested_evidence_declaration'] = attested_declaration
    if attested_artifacts:
        evidence['attested_capture_artifact_paths'] = sorted(attested_artifacts)
    if automatic_history is not None:
        if not _parent_capture_surface_contained(destination, evidence,
                root=Path(automatic_history['parent_root']), capture_sha256={},
                history=automatic_history['history']):
            refusal = DeclaredInputRefusal('attested_evidence', 'attestation_declaration_invalid',
                'retained parent capture remains reachable in manual surface')
            _write_refusal_evidence(evidence_path, spec_id, spec_path, refusal)
            raise refusal
        if attested_declaration is None:
            evidence['retained_capture_history'] = automatic_history
    if input_records:
        # SPEC-288 R4. Absent, not empty, when nothing was declared: a dispatch
        # that imports no external evidence stays byte-identical to a pre-SPEC-288
        # one, including this file and every digest derived from it.
        evidence["declared_external_inputs"] = input_records
        evidence["declared_external_input_spec_path"] = _normalise_repo_path(spec_path or "")
        evidence["projected_external_input_paths"] = projected_paths
    if spec_arms and any(arm.get("present") for arm in spec_arms.values()):
        # SPEC-NS-KIT-002-005 R1: absent when no spec was supplied or it exists in neither
        # arm, so such a dispatch stays byte-identical. Parent-owned: the original hashes
        # and the withheld names never reach the verifier.
        evidence["spec_normalisation"] = spec_normalisation_evidence(
            spec_arms, _normalise_repo_path(spec_path),
        )
        if spec_contract is not None:
            evidence["spec_contract"] = spec_contract
    if proof_record is not None:
        # SPEC-390-002: absent, not empty, when no proof was declared, for the same
        # byte-identity reason as the external-input rows above.
        evidence["declared_preflight_proof"] = proof_record
        evidence["projected_preflight_proof_paths"] = proof_paths
    if evidence_resolved:
        # SPEC-391: absent, not empty, when nothing was declared (byte-identical dispatch).
        evidence["declared_evidence_projection"] = evidence_resolved[1]
        evidence["projected_evidence_projection_paths"] = evidence_paths
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    evidence_path.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return evidence


def configured_suite_command(source_repository: Path) -> str | None:
    """Read the declared canonical suite command for verifier dispatch (SPEC-243-001).

    Resolves *source_repository*'s Nightshift kit root the same way the LOOP's
    own command execution does (``preflight.resolve_kit_root``) and reads
    ``commands.test`` from that project's ``config.yaml`` with the kit's one
    shared multi-document config reader (``preflight.load_commands``) --
    reusing both rather than adding a second, independently-drifting parser.

    Fails closed to ``None`` on any absence or malformation: a missing kit
    root, an unreadable/malformed config.yaml, or a ``commands.test`` value
    that is missing, null, empty, or not a string. Callers must treat
    ``None`` as "no configured suite" and select the no-test-suite dispatch
    path rather than fabricate suite evidence (R3).
    """
    if load_commands is None or resolve_kit_root is None or KitRootError is None:
        return None
    try:
        kit_root = resolve_kit_root(source_repository)
    except KitRootError:
        return None
    except Exception:
        return None
    try:
        commands = load_commands(kit_root / "config.yaml")
    except Exception:
        return None
    if not isinstance(commands, dict):
        return None
    command = commands.get("test")
    if not isinstance(command, str) or not command.strip():
        return None
    return command.strip()


def _projection_is_contained(root: Path, relative: str, digest: str) -> bool:
    """True when one projected input is a contained, read-only, byte-exact file."""
    target = root / relative
    return (
        not target.is_symlink()
        and target.is_file()
        and _within_surface(target.resolve(), root.resolve())
        and hashlib.sha256(target.read_bytes()).hexdigest() == digest
        and not target.stat().st_mode & 0o222
    )


def verification_environment_setup(command: list[str], *, root: Path, output_root: Path,
                                   timeout_s: float | None = None, previous: dict | None = None, environment: dict | None = None,
                                   materialize: bool = False, resolve_kit=None) -> dict:
    """The parent/dispatch/sample setup contract; setup is never suite evidence."""

    from nightshift_verification.native_context import verification_environment_setup as implementation
    return implementation(command, root=root, output_root=output_root, timeout_s=timeout_s, previous=previous, environment=environment, materialize=materialize, resolve_kit=resolve_kit)


def _dispatch_environment_setup(evidence: Mapping[str, Any], suites: Iterable[str], evidence_path: Path,
                                spec_id: str, run_id: str, *, materialize: bool = False) -> dict | None:
    if not suites:
        return None
    import execution_context as preflight
    import shlex
    root = evidence_path.parent / '_wip' / 'suite-environment' / (spec_id + '-' + uuid.uuid4().hex)
    root.mkdir(parents=True, mode=0o700)
    arms = {}
    allowed = True
    for arm, path in evidence['surface_repositories'].items():
        results = []
        for index, command in enumerate(suites):
            record = verification_environment_setup(shlex.split(command), root=Path(path), output_root=root, materialize=materialize)
            persist_private(root, f'{arm}-{index}.json', json.dumps(record, sort_keys=True))
            results.append(preflight.suite_environment_public(record))
            allowed &= record['launch_allowed']
        arms[arm] = results
    return {'schema_version': 1, 'launch_allowed': bool(allowed), 'is_suite_sample': False,
            'arms': arms, 'spec_id': spec_id, 'run_id': run_id}


def load_attestation_context(path: Path | None, spec_path: str | None) -> dict[str, Any] | None:
    """Read the parent's bounded private transport; it carries no approval authority."""
    if path is None:
        return None
    import stat
    from spec_artifacts import reports_root_for_spec_path
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError('private transport is not a regular file')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                data = stream.read(EVIDENCE_MAX_SOURCE_BYTES + 1)
        finally:
            os.close(fd)
        if len(data) > EVIDENCE_MAX_SOURCE_BYTES:
            raise ValueError('private transport is oversized')
        context = json.loads(data, object_pairs_hook=_unique_json_object)
        if not isinstance(context, dict) or not isinstance(context.get('parent_root'), str) or spec_path is None:
            raise ValueError('parent coordinates required')
        parent = Path(context['parent_root'])
        expected = reports_root_for_spec_path(parent / _normalise_repo_path(spec_path)) / '_wip'
        if not parent.is_absolute() or path.parent.resolve() != expected.resolve():
            raise ValueError('transport must stay in the parent private reports directory')
        return context
    except (OSError, ValueError, TypeError, RecursionError) as error:
        raise DeclaredInputRefusal('attested_evidence', 'attestation_approval_mismatch', 'private parent capture context unavailable') from error


def _registered_main_capture_root(source_repository: Path, main_branch: str) -> Path | None:
    """Resolve the unique real main checkout using the existing Git boundary."""
    try:
        checkouts = []
        current = None
        for field in _run_git(source_repository, 'worktree', 'list', '--porcelain', '-z').split('\0'):
            if field.startswith('worktree '):
                current = Path(field[len('worktree '):]).resolve()
            elif field == 'branch refs/heads/' + main_branch:
                checkouts.append(current)
        if len(checkouts) != 1 or checkouts[0] is None:
            return None
        parent = checkouts[0]
        def common(repository):
            return (repository / _run_git(repository, 'rev-parse', '--git-common-dir').strip()).resolve()
        if (common(parent) != common(source_repository.resolve())
                or _run_git(parent, 'symbolic-ref', '--quiet', '--short', 'HEAD').strip() != main_branch):
            return None
        return parent
    except (OSError, ValueError, RuntimeError):
        return None


def _retained_capture_history_context(source_repository: Path, *, spec_id: str,
    spec_path: str | None, main_branch: str, head_ref: str | None = None) -> dict[str, Any] | None:
    """Derive negative history inputs from main even after declaration removal.

    Without registered main, visible history in the source/primary checkout
    refuses preparation; an ordinary history-free library call stays compatible.
    Supported dispatch CLI separately requires trusted main before preparation.
    History never creates an attested clause, approval or verdict authority.
    """
    from spec_artifacts import read_attested_capture_history, reports_root_for_spec_path, ArtifactError
    parent = _registered_main_capture_root(source_repository, main_branch)
    candidates = {parent} if parent is not None else {source_repository.resolve()}
    if parent is None:
        try:
            first = next(field[len('worktree '):] for field in _run_git(source_repository,
                'worktree', 'list', '--porcelain', '-z').split('\0') if field.startswith('worktree '))
            candidates.add(Path(first).resolve())
        except (OSError, ValueError, RuntimeError, StopIteration):
            pass
    found = []
    try:
        for base in sorted(candidates):
            roots = {base / 'reports', base / '.nightshift/reports', base / 'canonical/reports'}
            if spec_path is not None:
                coordinate = _contained_retained_path(base, spec_path)
                if coordinate is not None:
                    roots.add(reports_root_for_spec_path(coordinate[1]))
            for reports in sorted(roots):
                relative = reports.relative_to(base).as_posix()
                if _contained_retained_path(base, relative) is None:
                    raise ArtifactError('unsafe parent history root')
                records = read_attested_capture_history(reports, spec_id)
                if records:
                    found.append({'spec_id': spec_id, 'reports_root': relative,
                        'entries': [{key: value for key, value in row.items() if key not in {'body', 'envelope'}}
                                    for row in records]})
        if parent is None and found:
            raise ArtifactError('registered main required for retained history')
        if len(found) > 1:
            raise ArtifactError('ambiguous parent history owner')
    except (ArtifactError, ValueError, OSError) as error:
        raise DeclaredInputRefusal('attested_evidence', 'attestation_declaration_invalid',
            'retained parent capture history cannot be established') from error
    if not found:
        return None
    result = {'parent_root': str(parent), 'main_branch': main_branch, 'spec_path': spec_path,
              'history': found[0]}
    if head_ref is not None:
        result['source_head'] = _run_git(source_repository, 'rev-parse', '--verify', f'{head_ref}^{{commit}}').strip()
    return result


def _validate_retained_capture_history_binding(evidence: Mapping[str, Any], binding: Mapping[str, Any], *,
    spec_id: str, candidate_revision: str) -> None:
    """Recheck a retired-only negative boundary before accepting pass."""
    try:
        parent = Path(binding['parent_root'])
        if binding['source_head'] != candidate_revision or binding['history']['spec_id'] != spec_id:
            raise ValueError('retained history identity changed')
        if binding['spec_path'] is not None and resolve_declared_attested_evidence(parent,
                baseline_ref=binding['main_branch'], head_ref=binding['main_branch'],
                spec_path=binding['spec_path']) is not None:
            raise ValueError('main declaration changed since retired-only dispatch')
        fresh = _retained_capture_history_context(parent, spec_id=spec_id, spec_path=binding['spec_path'],
            main_branch=binding['main_branch'], head_ref=candidate_revision)
        if fresh != binding or evidence.get('attested_capture_artifact_paths') != sorted(
                {row['artifact'] for row in binding['history']['entries']}):
            raise ValueError('retained history changed since dispatch')
        arms = evidence['surface_repositories']
        if len(arms) != 2 or not _parent_capture_surface_contained(Path(next(iter(arms.values()))),
                evidence, root=parent, capture_sha256={}, history=binding['history']):
            raise ValueError('retained capture remains reachable')
    except (KeyError, TypeError, OSError, RuntimeError, ValueError) as error:
        raise ValueError('attestation_approval_mismatch: retained parent capture history refused') from error


def _prepare_attested_capture_context(source_repository: Path, *, baseline_ref: str, head_ref: str,
    spec_path: str | None, spec_id: str, run_id: str, report_paths: Iterable[str],
    context: Mapping[str, Any] | None, main_branch: str, dispatch_at: str | None) -> dict[str, Any] | None:
    """Parent transport only: derive authority roots and read the real terminal heartbeat."""
    spec_id = normalise_spec_identity(spec_id)
    declaration = resolve_declared_attested_evidence(source_repository,
        baseline_ref=baseline_ref, head_ref=head_ref, spec_path=spec_path)
    if declaration is None:
        return None
    if dispatch_at is None:
        dispatch_at = _iso(utc_now())
    from spec_artifacts import _read_heartbeat_bytes, _HeartbeatProblem, reports_root_for_spec_path

    def refuse(reason, detail):
        raise DeclaredInputRefusal('attested_evidence', reason, detail)

    if (not isinstance(context, Mapping) or set(context) != {'parent_root', 'source_bindings'}
            or not isinstance(context['parent_root'], (str, Path)) or not Path(context['parent_root']).is_absolute()):
        refuse('attestation_approval_mismatch', 'trusted parent capture context required')
    parent = Path(context['parent_root']).resolve()
    if _registered_main_capture_root(source_repository, main_branch) != parent:
        refuse('attestation_approval_mismatch', 'capture context must use this repository main checkout')
    if resolve_declared_attested_evidence(parent, baseline_ref=main_branch, head_ref=main_branch,
                                          spec_path=spec_path) != declaration:
        refuse('attestation_approval_mismatch', 'current main declaration differs from the captured worker contract')
    if _contained_retained_path(parent, declaration['spec_path']) is None:
        refuse('attestation_approval_mismatch', 'parent spec coordinates cannot traverse symlinks')
    reports = reports_root_for_spec_path(parent / declaration['spec_path'])
    if _contained_retained_path(parent, reports.relative_to(parent).as_posix()) is None:
        refuse('attestation_approval_mismatch', 'parent approval root cannot traverse symlinks')
    try:
        heartbeat = _read_heartbeat_bytes(reports, f'orchestrator-progress-{spec_id}.md')
        lines = heartbeat.decode('utf-8').splitlines()
    except (_HeartbeatProblem, UnicodeError) as error:
        raise DeclaredInputRefusal('attested_evidence', 'attestation_order_violation', 'worker completion heartbeat unavailable') from error
    fields = {}
    for line in lines:
        key, separator, value = line.partition(':')
        if separator:
            key, value = key.strip(), value.strip().strip('\"\'')
            if key in fields:
                refuse('attestation_order_violation', 'ambiguous completion heartbeat fields')
            fields[key] = value
    stamps = [fields[key] for key in ('time', 'timestamp', 'timestamp_utc') if key in fields]
    exact_head = _run_git(source_repository, 'rev-parse', '--verify', f'{head_ref}^{{commit}}').strip()
    if (not lines or lines[0].strip() != 'heartbeat_state: worker-done'
            or fields.get('run_id') != run_id or heartbeat_declared_head('\n'.join(lines)) != exact_head
            or len(stamps) != 1):
        refuse('attestation_order_violation', 'completion heartbeat must bind the terminal run, head and timestamp')
    # Paths stay in parent evidence; only approved clause text reaches the plan.
    def path_only(value):
        if isinstance(value, Path):
            return str(value)
        raise TypeError('non-JSON parent context')
    try:
        normalized = json.loads(json.dumps(dict(context), default=path_only))
    except (ValueError, TypeError) as error:
        raise DeclaredInputRefusal('attested_evidence', 'attestation_declaration_invalid', 'invalid private parent transport') from error
    from spec_artifacts import read_attested_capture_history, ArtifactError
    try:
        generations = read_attested_capture_history(reports, spec_id)
    except ArtifactError as error:
        raise DeclaredInputRefusal('attested_evidence', 'attestation_declaration_invalid',
            'parent capture history cannot be established') from error
    history = {'spec_id': spec_id, 'reports_root': reports.relative_to(parent).as_posix(),
               'entries': [{key: value for key, value in record.items() if key not in {'body', 'envelope'}} for record in generations]}
    captures = validate_attested_captures(source_repository, baseline_ref=baseline_ref, head_ref=head_ref,
        spec_path=spec_path, spec_id=spec_id, capture_root=parent, approval_root=reports,
        source_bindings=normalized['source_bindings'], worker_done_at=stamps[0], dispatch_at=dispatch_at,
        report_paths=report_paths)
    return {'context': normalized, 'validation': captures, 'capture_history': history, 'worker_done_at': stamps[0],
            'dispatch_at': dispatch_at, 'heartbeat_sha256': hashlib.sha256(heartbeat).hexdigest(),
            'main_branch': main_branch, 'source_head': exact_head,
            'source_baseline': _run_git(source_repository, 'rev-parse', '--verify', f'{baseline_ref}^{{commit}}').strip()}


def _attested_capture_surface_contained(destination: Path, evidence: Mapping[str, Any], capture: Mapping[str, Any]) -> bool:
    """Reject direct capture aliases in Git objects or the assigned filesystems."""
    return _parent_capture_surface_contained(destination, evidence,
        root=Path(capture['context']['parent_root']),
        capture_sha256=capture['validation']['capture_sha256'], history=capture.get('capture_history'))


def _parent_capture_surface_contained(destination: Path, evidence: Mapping[str, Any], *,
    root: Path, capture_sha256: Mapping[str, str], history: Mapping[str, Any] | None) -> bool:
    """One negative body/path check shared by active and retired-only dispatches."""
    expected = {}
    bodies = []
    paths = set(capture_sha256)
    if history is not None:
        from spec_artifacts import read_attested_capture_history, ArtifactError
        try:
            contained = _contained_retained_path(root, history['reports_root'])
            if contained is None:
                return False
            reports = contained[1]
            generations = read_attested_capture_history(reports, history['spec_id'])
            metadata = [{key: value for key, value in record.items() if key not in {'body', 'envelope'}} for record in generations]
            if metadata != history['entries']:
                return False
        except (ArtifactError, OSError, ValueError, KeyError, TypeError):
            return False
        paths.update(record['artifact'] for record in generations)
        bodies.extend((record['body'], record['sha256']) for record in generations)
        bodies.extend((record['envelope'], record['envelope_sha256']) for record in generations)
    for relative, digest in capture_sha256.items():
        contained = _contained_retained_path(root, relative)
        if contained is None or not contained[1].is_file():
            return False
        body = contained[1].read_bytes()
        if hashlib.sha256(body).hexdigest() != digest:
            return False
        bodies.append((body, digest))
    for body, digest in bodies:
        oid = subprocess.run(['git', '-C', str(destination), 'hash-object', '--stdin'],
            input=body, capture_output=True, check=True, env=_git_environment()).stdout.decode().strip()
        if subprocess.run(['git', '-C', str(destination), 'cat-file', '-e', oid],
                          capture_output=True, env=_git_environment()).returncode == 0:
            return False
        expected.setdefault(len(body), set()).add(digest)
    for relative in paths:
        for arm in evidence['surface_repositories'].values():
            target = Path(arm) / relative
            if target.exists() or target.is_symlink():
                return False
    roots = {destination, *(Path(arm) for arm in evidence['surface_repositories'].values())}
    for scan_root in roots:
        for directory, dirs, files in os.walk(scan_root, followlinks=False):
            dirs[:] = [name for name in dirs if name != '.git' and not (Path(directory) / name).is_symlink()]
            for name in files:
                item = Path(directory) / name
                if item.is_symlink() or not item.is_file():
                    continue
                candidates = expected.get(item.stat().st_size)
                if candidates and hashlib.sha256(item.read_bytes()).hexdigest() in candidates:
                    return False
    return True


class PrehandoffRefused(VerifierSurfacePreparationError):
    """A declared static guard could not establish a clean candidate result."""

    def __init__(self, reason: str, record: Mapping[str, Any]) -> None:
        self.reason, self.record = reason, dict(record)
        super().__init__(reason)


def prehandoff_decision(enabled: bool, current: bool, cached: bool, observed: bool,
                       captured: bool, zero: bool) -> str:
    """Normalized decision used by the actual guard and deferred native oracle."""
    if any(type(value) is not bool for value in (enabled, current, cached, observed, captured, zero)):
        raise ValueError('prehandoff decision needs literal booleans')
    return ('disabled' if not enabled else 'refuse' if not current else 'reuse' if cached
            else 'execute' if not observed else 'pass' if captured and zero else 'refuse')


def _prehandoff_configuration(repository: Path, revision: str, spec_path=None):
    from config_migrations import validate_config_structure, ConfigParseError
    import lifecycle
    if spec_path is not None:
        if not isinstance(spec_path, str) or not lifecycle.is_safe_relative_posix_path(spec_path):
            raise ValueError('prehandoff_config_invalid')
        layouts = ((PurePosixPath(spec_path).parent.parent / 'config.yaml').as_posix(),)
    else:
        layouts = ('.nightshift/config.yaml', 'canonical/config.yaml', 'config.yaml')
    configs = [relative for relative in layouts if subprocess.run(
        ['git', '-C', str(repository), 'cat-file', '-e', f'{revision}:{relative}'], capture_output=True).returncode == 0]
    if not configs:
        return None
    if len(configs) != 1:
        raise ValueError('prehandoff_config_ambiguous')
    raw = _git_bytes(repository, 'show', f'{revision}:{configs[0]}')
    try:
        commands = validate_config_structure(raw.decode('utf-8')).get('commands', {})
    except (ConfigParseError, UnicodeError) as error:
        raise ValueError('prehandoff_config_invalid') from error
    if 'prehandoff' not in commands:
        return None
    command, timeout = commands['prehandoff'], commands.get('prehandoff_timeout_s', 60)
    if not isinstance(command, str) or not command.strip() or '\x00' in command or type(timeout) is not int or not 1 <= timeout <= 300:
        raise ValueError('prehandoff_config_invalid')
    command = command.strip()
    if re.search(r'(?i)(?:^|[\s/;&|])(?:xcodebuild|simctl|osascript|release_coordinator\.py)(?:$|[\s;&|])', command):
        raise ValueError('prehandoff_static_policy')
    return configs[0], raw, command, timeout


def _prehandoff_binding(repository: Path, revision: str, configuration, environment):
    config, raw, command, timeout = configuration
    common = Path(_run_git(repository, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()).resolve()
    tree = _run_git(repository, 'rev-parse', f'{revision}^{{tree}}').strip()
    def digest(value): return hashlib.sha256(value).hexdigest()
    return {'candidate_revision': revision, 'config_path': config, 'config_sha256': digest(raw),
        'command_sha256': digest(command.encode()), 'timeout_s': timeout, 'inputs_digest': tree,
        'repository_identity': digest(str(common).encode()), 'working_directory_sha256': digest(str(repository.resolve()).encode()),
        'environment_sha256': digest(json.dumps(dict(environment), sort_keys=True, separators=(',', ':')).encode()),
        'shell_sha256': digest(Path('/bin/sh').read_bytes()), 'tool_sha256': digest(Path(__file__).read_bytes())}


def _prehandoff_file(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError('prehandoff_result_unavailable')
    digest, count = hashlib.sha256(), 0
    with path.open('rb') as stream:
        while chunk := stream.read(65536):
            digest.update(chunk);count += len(chunk)
    return {'path': str(path.resolve()), 'bytes': count, 'sha256': digest.hexdigest()}


def _prehandoff_native_valid(record, repository):
    try:
        if (not isinstance(record, Mapping) or type(record.get('schema_version')) is not int or record['schema_version'] != 2
                or record.get('status') != 'passed' or record.get('reason') not in {'prehandoff_passed', 'prehandoff_reused'}
                or record.get('marks_done') is not False):
            return False
        observation = record['observation'];native = observation['native']
        if native.get('state') != 'captured' or type(native.get('exit_code')) is not int or native['exit_code'] != 0:
            return False
        root = Path(record['artifact_root']).resolve()
        if root.is_relative_to(Path(repository).resolve()):
            return False
        descriptors = [record['raw_output'], observation['native_exit_file'], observation['diagnostic']]
        for item in descriptors:
            path = Path(item['path'])
            if (not path.resolve().is_relative_to(root) or type(item['bytes']) is not int
                    or _prehandoff_file(path) != {key: item[key] for key in ('path', 'bytes', 'sha256')}):
                return False
        exit_path = Path(observation['native_exit_file']['path'])
        if exit_path.stat().st_size > 1048576:
            return False
        return json.loads(exit_path.read_text(), object_pairs_hook=_unique_json_object) == native
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return False


def _prehandoff_cached(path, binding, repository):
    try:
        path = Path(path)
        if path.is_symlink() or path.resolve().is_relative_to(repository) or path.stat().st_size > 2097152:
            return None
        record = json.loads(path.read_text(), object_pairs_hook=_unique_json_object)
        if isinstance(record, Mapping) and 'prehandoff' in record:
            record = record['prehandoff']
        if (not isinstance(record, Mapping) or any(type(record.get(key)) is not type(value) or record.get(key) != value
                for key, value in binding.items()) or not _prehandoff_native_valid(record, repository)):
            return None
        return dict(record), _prehandoff_file(path)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def validate_prehandoff_evidence(evidence, candidate_revision, *, repository=None, require_clean=False, require_head=False):
    """Parent-only original receipt check; never executes a command or changes state."""
    context = evidence.get('prehandoff_context')
    if context is None and repository is None:
        return  # Legacy caller without original source coordinates; coordinator supplies them.
    source = Path(context['repository'] if context else repository).resolve()
    try:
        revision = _run_git(source, 'rev-parse', '--verify', f'{candidate_revision}^{{commit}}').strip()
    except RuntimeError as exc:
        raise ValueError('prehandoff_candidate_unavailable') from exc
    if repository is not None:
        common = lambda root: _run_git(Path(root), 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()
        if common(source) != common(repository):
            raise ValueError('prehandoff_repository_changed')
    configuration = _prehandoff_configuration(source, revision, context.get('spec_path') if context else None)
    record = evidence.get('prehandoff')
    if configuration is None:
        if record is not None:
            raise ValueError('prehandoff_config_changed')
        return
    if not isinstance(record, Mapping):
        raise ValueError('prehandoff_receipt_missing')
    if ((require_head or require_clean) and _run_git(source, 'rev-parse', 'HEAD').strip() != revision
            or require_clean and _run_git(source, 'status', '--porcelain', '--untracked-files=normal').strip()):
        raise ValueError('prehandoff_candidate_changed')
    binding = _prehandoff_binding(source, revision, configuration, os.environ)
    # The original observed environment/cwd is retained, not rewritten using a
    # consuming parent process's different environment. Reuse rechecks all fields.
    comparable = set(binding) - {'environment_sha256', 'working_directory_sha256'}
    if any(type(record.get(key)) is not type(binding[key]) or record.get(key) != binding[key] for key in comparable):
        raise ValueError('prehandoff_identity_changed')
    if not _prehandoff_native_valid(record, source):
        raise ValueError('prehandoff_result_unavailable')


def run_prehandoff_guard(repository: Path, head_ref: str, output: Path, *,
                         spec_path: str | None = None, reuse_from: Path | None = None) -> dict[str, Any] | None:
    """Static parent tooling, never independent verifier evidence or source review.

    Reuse only a valid exact source/config/command/tree/environment/tool observation.
    Changed/legacy/malformed cache refreshes natively; actual refusal never passes.
    """
    from functools import partial
    repository = repository.resolve();output = Path(output).resolve()
    revision = _run_git(repository, 'rev-parse', '--verify', f'{head_ref}^{{commit}}').strip()
    record = {'schema_version': 2, 'candidate_revision': revision, 'status': 'refused', 'marks_done': False}
    if output.is_relative_to(repository):
        raise PrehandoffRefused('prehandoff_output_not_private', record)
    # Preserve original raw/receipt generations on refresh, including failures.
    prior = reuse_from or output / 'guard.json'
    actual = output / ('refresh-' + uuid.uuid4().hex) if (output / 'guard.json').exists() else output
    def refuse(reason):
        record.update(reason=reason, artifact_root=str(actual))
        receipt = persist_private(actual, 'guard.json', json.dumps(record, sort_keys=True))
        raise PrehandoffRefused(reason, {**record, 'record_file': receipt})
    try:
        configuration = _prehandoff_configuration(repository, revision, spec_path)
    except ValueError as error:
        refuse(str(error))
    if configuration is None:
        return None
    environment = dict(os.environ)
    binding = _prehandoff_binding(repository, revision, configuration, environment)
    record.update(binding)
    def candidate_clean():
        return (_run_git(repository, 'rev-parse', 'HEAD').strip() == revision
                and not _run_git(repository, 'status', '--porcelain', '--untracked-files=normal').strip())
    clean = candidate_clean()
    cached = _prehandoff_cached(prior, binding, repository) if clean else None
    action = prehandoff_decision(True, clean, cached is not None, False, False, False)
    if action == 'refuse':
        refuse('prehandoff_candidate_not_clean')
    if action == 'reuse':
        if not candidate_clean():
            refuse('prehandoff_candidate_changed')
        original, descriptor = cached
        record.update(status='passed', reason='prehandoff_reused', reused=True,
            observation=original['observation'], raw_output=original['raw_output'],
            artifact_root=original['artifact_root'], reused_from=descriptor)
        persist_private(actual, 'guard-reuse-' + uuid.uuid4().hex + '.json', json.dumps(record, sort_keys=True))
        return record
    try:
        preflight_verification_destinations(metrics_dir=actual / 'metrics', output_dir=actual,
            read_only_arms=[repository], environment=environment)
        native = run_native_observed(['/bin/sh', '-c', configuration[2]], out_dir=actual,
            inventory_fn=lambda _: {'kind': 'static_guard'}, native_timeout_s=configuration[3],
            popen=partial(subprocess.Popen, cwd=repository, stdin=subprocess.DEVNULL, env=environment,
                          start_new_session=True), owned_process_group=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        refuse('prehandoff_setup_failed')
    record.update(observation=native, artifact_root=str(actual), reused=False)
    if not candidate_clean():
        refuse('prehandoff_candidate_changed')
    captured = native.get('native', {}).get('state') == 'captured'
    code = native.get('native', {}).get('exit_code')
    if prehandoff_decision(True, True, False, True, captured, type(code) is int and code == 0) != 'pass':
        refuse('prehandoff_timeout' if native.get('native', {}).get('reason') == 'native_timeout'
               else 'prehandoff_result_unavailable' if not captured else 'prehandoff_failed')
    try:
        record['raw_output'] = _prehandoff_file(actual / 'native-output.log')
    except (OSError, ValueError):
        refuse('prehandoff_result_unavailable')
    record.update(status='passed', reason='prehandoff_passed')
    persist_private(actual, 'guard.json', json.dumps(record, sort_keys=True))
    return record


def capture_project_verifier(repository: Path, revision: str, *, spec_path: str | None = None) -> dict | None:
    """Capture optional authority from committed config, never the dirty worktree."""
    from config_migrations import validate_config_structure
    from verify_cli import parse_verifier, VerifyRefusal
    layouts = (('canonical/config.yaml',) if spec_path and spec_path.startswith('canonical/')
               else ('.nightshift/config.yaml',) if spec_path and spec_path.startswith('.nightshift/')
               else ('.nightshift/config.yaml', 'canonical/config.yaml'))
    found = []
    for relative in layouts:
        exists = subprocess.run(['git', '-C', str(repository), 'cat-file', '-e',
                                 f'{revision}:{relative}'], capture_output=True)
        if exists.returncode == 0:
            raw = _git_bytes(repository, 'show', f'{revision}:{relative}')
            contract = parse_verifier(validate_config_structure(raw.decode('utf-8')))
            if contract is not None:
                public_bytes = json.dumps(contract, sort_keys=True, ensure_ascii=False)
                if str(repository.resolve()) in public_bytes or revision in public_bytes:
                    raise VerifyRefusal('verify_private_context_refused')
                found.append({'contract': contract, 'config_path': relative,
                              'config_sha256': hashlib.sha256(raw).hexdigest()})
    if len(found) > 1:
        raise VerifyRefusal('verify_config_ambiguous')
    return found[0] if found else None


def run_project_verifier(prepared: PreparedVerifierDispatch, command: str, *, evidence_root: Path,
                         source_review: Mapping[str, Any] | None = None) -> dict:
    """Normal parent dispatch seam; expose only the assigned synthetic head.

    Binding uses parent-held containment evidence and current sanitized Git arm.
    A verifier-surface receipt cannot discharge a project-candidate LE receipt.
    """
    from verify_cli import run_command, resolve_command, VerifyRefusal
    evidence_bytes = prepared.evidence_path.read_bytes()
    durable = json.loads(evidence_bytes)
    if hashlib.sha256(evidence_bytes).hexdigest() != prepared.evidence_sha256 or durable != prepared.evidence:
        raise VerifyRefusal('verify_dispatch_binding_changed')
    # public_plan's identity includes the private contract hash via prebinding.
    plan = prepared.public_plan()
    expected = derive_verifier_identity(durable, spec_id=prepared.spec_id, run_id=prepared.run_id,
        candidate_revision=durable['risk_assessment']['context']['head_ref'])
    if expected['containment_binding_digest'] != durable.get('containment_binding_digest'):
        raise VerifyRefusal('verify_dispatch_binding_changed')
    repository = Path(plan['arm_working_directories']['head'])
    observed = _run_git(repository, 'rev-parse', 'HEAD').strip()
    if observed != plan['head_commit']:
        raise VerifyRefusal('verify_stale_head')
    if _run_git(repository, 'status', '--porcelain', '--untracked-files=all').strip():
        raise VerifyRefusal('verify_surface_dirty')
    # Permission resolution has no native effects. Refuse forbidden/disabled
    # commands before requesting execution authority for an allowed command.
    resolve_command(plan.get('project_verifier'), command)
    from source_compliance import launch
    phase = launch(plan, source_review, arm='head', command=command, root=repository, project_verifier=True)
    result = run_command(plan.get('project_verifier'), command, repository=repository,
        evidence_root=evidence_root, head_sha=observed, coordinate='verifier-surface',
        dispatch_plan=plan, source_review=source_review)
    return {**result, 'source_review_launch': phase}


@dataclass(frozen=True)
class _DispatchInputCapture:
    """Parent-only provenance and input identity; never an approval or receipt."""
    source_repository: str
    spec_path: str | None
    main_branch: str
    spec_id: str
    run_id: str
    labels: tuple[tuple[str, str], ...]
    commits: tuple[tuple[str, str], ...]

    def provenance(self, source_repository: Path, *, baseline_ref: str, head_ref: str,
                   contract_ref: str | None, spec_path: str | None, main_branch: str,
                   spec_id: str, run_id: str) -> dict[str, str]:
        # Closed tuples make the shared record immutable even across nominal roles.
        for rows in (self.labels, self.commits):
            if (type(rows) is not tuple or any(type(row) is not tuple or len(row) != 2
                    or any(type(value) is not str or not value for value in row) for row in rows)):
                raise ValueError('dispatch_input_capture_invalid')
        keys = tuple(key for key, _ in self.labels)
        if (keys not in {('baseline', 'head'), ('baseline', 'head', 'contract')}
                or tuple(key for key, _ in self.commits) != keys
                or any(not GIT_OBJECT_ID_RE.fullmatch(value) for _, value in self.commits)):
            raise ValueError('dispatch_input_capture_invalid')
        supplied = {'baseline': baseline_ref, 'head': head_ref}
        if contract_ref is not None:
            supplied['contract'] = contract_ref
        if (dict(self.commits) != supplied
                or self.source_repository != str(Path(source_repository).resolve())
                or (self.spec_path, self.main_branch, self.spec_id, self.run_id)
                   != (spec_path, main_branch, spec_id, run_id)):
            raise ValueError('dispatch_input_capture_mismatch')
        return dict(self.labels)


def _comparison_context_authority():
    """BUG-NS-KIT-328: the one comparison-context classifier, its reasons and exit class
    (scope_guard.py beside this module); no consumer keeps its own copy."""
    import scope_guard
    return scope_guard


def _print_comparison_context_refusal(refusal: Any) -> int:
    """The shared invalid-intake contract: evidence_gap on stderr, nothing written, one exit class."""
    print(json.dumps({"status": "evidence_gap", "controller_reason": refusal.reason,
                      "comparison_context": refusal.context.as_dict()}, sort_keys=True), file=sys.stderr)
    return _comparison_context_authority().COMPARISON_CONTEXT_EXIT


def prepare_verifier_dispatch(
    source_repository: Path,
    destination: Path,
    *,
    baseline_ref: str,
    head_ref: str,
    report_paths: Iterable[str],
    evidence_path: Path,
    spec_id: str,
    run_id: str,
    suite_commands: Iterable[str] | None = None,
    spec_path: str | None = None,
    preflight_proof_sha256: str | None = None,
    ledger_path: Path | None = None,
    ledger_identity: dict[str, Any] | None = None,
    ledger_now: Any = None,
    arm_isolation: dict[str, Any] | None = None,
    trusted_tooling: dict[str, Any] | None = None,
    project_spec: bool = False,
    contract_ref: str | None = None,
    main_branch: str = "main",
    expected_baseline_fix: Mapping[str, Any] | None = None,
    sampling_provider: Any = None,
    materialize_suite_environment: bool = False,
    economics_context: Mapping[str, Any] | None = None,
    economics_binding: Path | None = None,
    document_intake: Mapping[str, Any] | None = None,
    attestation_context: Mapping[str, Any] | None = None,
    risk_review_assignment: Mapping[str, Any] | None = None,
    review_mode: str = 'full',
    coverage_authorities: Mapping[str, Any] | None = None,
    prehandoff_receipt: Path | None = None,
    _captured_inputs: _DispatchInputCapture | None = None,
) -> PreparedVerifierDispatch:
    """Prepare the sole verifier surface and emit a sanitized launch plan.

    Normal and no-test-suite routes call this same boundary.  The durable
    evidence is reloaded and independently checked before a plan exists, so a
    preparation or reachability failure cannot degrade to the source worktree.
    """
    # SPEC285: every observer/guard/surface and risk capture uses one pinned
    # source pair, even when the caller supplied moving branch names.
    if type(review_mode) is not str or review_mode != 'full':
        raise ValueError('persona_verifier_diff_only_refused')
    if _captured_inputs is None:
        original_source_refs = {'baseline': baseline_ref, 'head': head_ref}
    else:
        if type(_captured_inputs) is not _DispatchInputCapture:
            raise ValueError('dispatch_input_capture_invalid')
        original_source_refs = _captured_inputs.provenance(source_repository,
            baseline_ref=baseline_ref, head_ref=head_ref, contract_ref=contract_ref,
            spec_path=spec_path, main_branch=main_branch, spec_id=spec_id, run_id=run_id)
    if risk_review_assignment is not None:
        from risk_tier import risk_review_assignment_projection
        risk_review_assignment = copy.deepcopy(dict(risk_review_assignment))
        risk_review_assignment_projection(risk_review_assignment)
    try:
        baseline_ref, head_ref = (_run_git(source_repository, 'rev-parse', '--verify',
            '--end-of-options', f'{ref}^{{commit}}').strip() for ref in (baseline_ref, head_ref))
    except (OSError, ValueError, RuntimeError) as error:
        raise VerifierSurfacePreparationError('source revision unavailable') from error
    # BUG-NS-KIT-328: before suite selection, economics or any surface exists. On the
    # risk-paired route prepare_risk_verifier_dispatches runs its read-only input capture
    # and shared risk observation first; each role's dispatch then stops here.
    _comparison_context_authority().require_fresh_comparison_context(
        source_repository, consumer="preparation", baseline=baseline_ref, head=head_ref, main_branch=main_branch)
    if contract_ref is not None:
        if not (spec_path and project_spec):
            raise ContractRefRefusal("contract_ref_needs_projection", "--contract-ref needs --spec-path and spec projection")
        if _captured_inputs is None:
            original_source_refs['contract'] = contract_ref
        # Input identity is immutable; later calls still check current-main authority.
        contract_ref, _ = resolve_contract_ref(source_repository.resolve(), contract_ref, spec_path, main_branch)
    from suite_lanes import capture_selection
    suite_capture = capture_selection(source_repository, baseline_ref=baseline_ref, head_ref=head_ref,
        spec_path=spec_path, main_branch=main_branch, override_commands=suite_commands)
    if not suite_capture['record']['executable']:
        raise VerifierSurfacePreparationError('suite_full_command_unavailable')
    suite_commands = tuple(suite_capture['record']['commands'])
    from handoff_coverage import capture as capture_handoff_coverage
    report_paths = tuple(report_paths)
    coverage_parent = _registered_main_capture_root(source_repository, main_branch)
    coverage_current_ref = contract_ref or main_branch
    coverage_record = capture_handoff_coverage(source_repository, candidate=head_ref,
        spec_id=spec_id, spec_path=spec_path, report_paths=report_paths,
        current_ref=coverage_current_ref, authority_root=coverage_parent, authorities=coverage_authorities)
    prehandoff = run_prehandoff_guard(source_repository, head_ref,
        evidence_path.with_name(evidence_path.stem + '-prehandoff-' + uuid.uuid4().hex), spec_path=spec_path,
        reuse_from=prehandoff_receipt or evidence_path)
    suite_commands = tuple(suite_commands)
    admission = _verification_launch_admission(source_repository, spec_id=spec_id, run_id=run_id,
        command=' && '.join(suite_commands) or 'contractual no-suite verification', arm='head',
        action='prepare_dispatch', action_id='prepare-dispatch', phase='prepare',
        spec_path=spec_path, source_ref=head_ref, context=economics_context, binding=economics_binding)
    if admission is not None and not admission['launch_allowed']:
        raise VerifierSurfacePreparationError('verification economics hold: ' + ','.join(admission['reason_codes']))
    if admission is not None and economics_binding is None:
        # Direct API/CLI context reaches every subsequent sample too.
        economics_binding = evidence_path.with_name(evidence_path.stem + '-economics-binding.json')
        economics_binding.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        economics_binding.write_text(json.dumps(admission['_parent_transport'], sort_keys=True))
    # SPEC-NS-KIT-002-004 R3: refuse a plan whose arms share a device or differ in runtime
    # before any surface exists (ArmIsolationError, never degraded to a preparation error).
    suite_commands = tuple(suite_commands)
    arm_isolation = build_arm_isolation(
        (arm_isolation or {}).get("devices"), (arm_isolation or {}).get("runtime"),
    )
    if contract_ref is not None:
        # BUG-NS-KIT-140 R5: refused before any surface exists, with its own reason.
        if not (spec_path and project_spec):
            raise ContractRefRefusal("contract_ref_needs_projection", "--contract-ref needs --spec-path and spec projection")
        resolve_contract_ref(source_repository.resolve(), contract_ref, spec_path, main_branch)
    try:
        source_repository = source_repository.resolve()
        destination = destination.resolve()
        normalized_reports = tuple(sorted({_normalise_repo_path(path) for path in report_paths}))
        suites = tuple(suite_commands)
        if (
            destination == source_repository
            or destination.is_relative_to(source_repository)
            or source_repository.is_relative_to(destination)
        ):
            raise ValueError("verifier surface must be outside the source repository")
        if not all(isinstance(command, str) and command.strip() for command in suites):
            raise ValueError("suite commands must be non-empty strings")
        source_text = str(source_repository)
        if any(
            source_text in command
            or any(report_path in command for report_path in normalized_reports)
            for command in suites
        ):
            raise ValueError("suite command discloses the source repository or report path")
        attested_capture = _prepare_attested_capture_context(source_repository,
            baseline_ref=baseline_ref, head_ref=head_ref, spec_path=spec_path, spec_id=spec_id,
            run_id=run_id, report_paths=normalized_reports, context=attestation_context,
            main_branch=main_branch, dispatch_at=None)
        retained_capture_history = (_retained_capture_history_context(source_repository,
            spec_id=spec_id, spec_path=spec_path, main_branch=main_branch, head_ref=head_ref)
            if attested_capture is None else None)
        history_paths = ([row['artifact'] for row in attested_capture['capture_history']['entries']]
            if attested_capture is not None else
            [row['artifact'] for row in retained_capture_history['history']['entries']]
            if retained_capture_history is not None else [])
        dispatch_at = attested_capture['dispatch_at'] if attested_capture is not None else None
        evidence = prepare_verifier_surface(
            source_repository,
            destination,
            baseline_ref=baseline_ref,
            head_ref=head_ref,
            report_paths=normalized_reports,
            evidence_path=evidence_path,
            spec_id=spec_id,
            spec_path=spec_path,
            preflight_proof_sha256=preflight_proof_sha256,
            project_spec=project_spec,
            contract_ref=contract_ref,
            main_branch=main_branch,
            document_intake=document_intake,
            **({'attested_capture_paths': history_paths} if history_paths else {}),
        )
        if contract_ref is not None:
            # Keep the caller label as provenance; the commit remains captured.
            evidence['spec_contract']['ref'] = original_source_refs['contract']
        if coverage_record is not None:
            evidence['handoff_coverage'] = coverage_record
            evidence['handoff_coverage_context'] = {'repository': str(coverage_parent or source_repository.resolve()),
                'current_ref': coverage_current_ref, 'authority_root': str(coverage_parent) if coverage_parent else None}
        evidence['prehandoff_context'] = {'repository': str(source_repository.resolve()), 'spec_path': spec_path}
        if prehandoff is not None:
            evidence['prehandoff'] = prehandoff
        if attested_capture is not None:
            if not _attested_capture_surface_contained(destination, evidence, attested_capture):
                raise DeclaredInputRefusal('attested_evidence', 'attestation_declaration_invalid', 'parent capture remains reachable in verifier surface')
            evidence['attested_capture'] = attested_capture
        if retained_capture_history is not None:
            if not _parent_capture_surface_contained(destination, evidence,
                    root=Path(retained_capture_history['parent_root']), capture_sha256={},
                    history=retained_capture_history['history']):
                raise DeclaredInputRefusal('attested_evidence', 'attestation_declaration_invalid',
                    'retained parent capture remains reachable in verifier surface')
            evidence['retained_capture_history'] = retained_capture_history
        exact_candidate_revision = _run_git(
            source_repository, "rev-parse", "--verify", f"{head_ref}^{{commit}}"
        ).strip()
        from risk_tier import capture_committed_risk
        evidence['suite_capture'] = suite_capture
        project_verifier = capture_project_verifier(source_repository, head_ref, spec_path=spec_path)
        if project_verifier is not None:
            evidence['project_verifier'] = project_verifier
        evidence['source_refs'] = original_source_refs
        evidence['risk_assessment'] = capture_committed_risk(source_repository,
            _registered_main_capture_root(source_repository, main_branch),
            baseline_ref=baseline_ref, head_ref=exact_candidate_revision,
            spec_path=spec_path, spec_id=spec_id, main_branch=main_branch)
        if risk_review_assignment is not None:
            evidence['risk_review_assignment'] = risk_review_assignment
        if ledger_path is not None:
            evidence["ledger_head"] = _ledger_head_binding(source_repository, head_ref, suites, Path(ledger_path), ledger_identity)
        from handoff_coverage import validate_projection
        validate_projection(coverage_record, Path(evidence['surface_repositories']['head']), evidence['surface_commits']['head'])
        from source_compliance import capture_contract
        evidence['source_review_contract'] = capture_contract(evidence, spec_id=spec_id, run_id=run_id,
            spec_path=(evidence.get('spec_normalisation') or {}).get('spec_path'), commands=suite_commands)
        identity = derive_verifier_identity(
            evidence,
            spec_id=spec_id,
            run_id=run_id,
            candidate_revision=exact_candidate_revision,
        )
        evidence = {
            **evidence,
            "spec_id": spec_id,
            "run_id": run_id,
            **identity,
        }
        evidence_bytes_to_write = (
            json.dumps(evidence, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        evidence_tmp = evidence_path.with_suffix(evidence_path.suffix + ".tmp")
        evidence_tmp.write_bytes(evidence_bytes_to_write)
        os.replace(evidence_tmp, evidence_path)
        evidence_bytes = evidence_path.read_bytes()
        durable_evidence = json.loads(evidence_bytes)
        probes = durable_evidence.get("report_reachability")
        excluded = durable_evidence.get("excluded_paths")
        excluded_paths = (
            {
                path
                for values in excluded.values()
                if isinstance(values, list)
                for path in values
                if isinstance(path, str)
            }
            if isinstance(excluded, dict)
            else set()
        )
        expected_probes = {
            (label, report_path)
            for report_path in excluded_paths
            for label in ("baseline", "head")
        }
        observed_probes = {
            (probe.get("ref"), probe.get("path"))
            for probe in probes
            if isinstance(probe, dict) and probe.get("unreachable") is True
        } if isinstance(probes, list) else set()
        commits = durable_evidence.get("surface_commits")
        retained = durable_evidence.get("retained_historical_report_sha256")
        # Recompute same-spec scope from the source rather than trusting the record
        # the same call just wrote, and require it to be a strict subset of what the
        # surface actually withheld.
        same_spec = durable_evidence.get("same_spec_excluded_paths")
        observed_same_spec = {
            path: rule
            for path, rule in same_spec_report_exclusions(
                source_repository,
                spec_id=spec_id,
                report_objects={
                    "baseline": _tracked_report_objects(
                        source_repository, baseline_ref, report_paths=normalized_reports
                    ),
                    "head": _tracked_report_objects(
                        source_repository, head_ref, report_paths=normalized_reports
                    ),
                },
            ).items()
            if path not in set(normalized_reports)
        }
        same_spec_metrics = durable_evidence.get("same_spec_excluded_metrics_paths")
        observed_same_spec_metrics = same_spec_report_exclusions(
            source_repository,
            spec_id=spec_id,
            report_objects={
                "baseline": _tracked_metrics_objects(source_repository, baseline_ref),
                "head": _tracked_metrics_objects(source_repository, head_ref),
            },
        )
        # SPEC-398: a withheld path may be present only as a recorded placeholder
        # whose arm commit and checked-out file both hold exactly the fixed body.
        # The expected placeholder set is recomputed from the source (the same-spec
        # rule applied to each arm's own tree), not trusted from the written record.
        expected_placeholders = sorted(
            (
                {"arm": label, "path": path, "sha256": PLACEHOLDER_REPORT_SHA256}
                for label, ref in (("baseline", baseline_ref), ("head", head_ref))
                for path in _referenced_placeholder_paths(
                    source_repository, ref,
                    candidates=observed_same_spec,
                    report_paths=normalized_reports,
                    retained_report_paths=retained if isinstance(retained, dict) else (),
                    same_spec_metrics_paths=observed_same_spec_metrics,
                )
            ),
            key=lambda record: (record["arm"], record["path"]),
        )
        placeholders_ready = (
            durable_evidence.get("placeholder_report_paths") == expected_placeholders
        )
        if placeholders_ready:
            arm_roots = durable_evidence.get("surface_repositories", {})
            for record in expected_placeholders:
                arm_file = Path(arm_roots[record["arm"]]) / record["path"]
                placeholders_ready = (
                    placeholders_ready
                    and _placeholder_intact(
                        destination, f"verifier-{record['arm']}", record["path"]
                    )
                    and arm_file.is_file()
                    and not arm_file.is_symlink()
                    and arm_file.read_bytes() == PLACEHOLDER_REPORT_BODY.encode("utf-8")
                )
                if placeholders_ready:
                    observed_probes.add((record["arm"], record["path"]))
        observed_retained: dict[str, str] = {}
        if isinstance(retained, dict):
            for path in retained:
                baseline_body = _git_bytes(
                    destination, "show", f"verifier-baseline:{path}"
                )
                head_body = _git_bytes(destination, "show", f"verifier-head:{path}")
                if baseline_body != head_body:
                    raise ValueError("retained historical report differs between refs")
                observed_retained[path] = hashlib.sha256(head_body).hexdigest()
        # SPEC-288 R2/R4: recompute the declared-input resolution from the source
        # instead of trusting the record this same call just wrote, then require the
        # projection to be present, byte-exact, regular, read-only, and contained in
        # *both* arms. A projection that cannot be re-derived is not evidence.
        observed_attested = resolve_declared_attested_evidence(
            source_repository, baseline_ref=baseline_ref, head_ref=head_ref, spec_path=spec_path)
        observed_capture_paths = {row['artifact'] for row in observed_attested['entries']} if observed_attested else set()
        attested_declaration_ready = durable_evidence.get('attested_evidence_declaration') == observed_attested
        if attested_capture is not None:
            observed_capture = _prepare_attested_capture_context(source_repository,
                baseline_ref=baseline_ref, head_ref=head_ref, spec_path=spec_path, spec_id=spec_id,
                run_id=run_id, report_paths=normalized_reports, context=attestation_context,
                main_branch=main_branch, dispatch_at=dispatch_at)
            observed_capture_paths |= {record['artifact'] for record in observed_capture['capture_history']['entries']}
            attested_declaration_ready = (attested_declaration_ready
                and durable_evidence.get('attested_capture') == observed_capture
                and durable_evidence.get('attested_capture_artifact_paths') == sorted(observed_capture_paths)
                and _attested_capture_surface_contained(destination, durable_evidence, observed_capture))
        else:
            attested_declaration_ready = attested_declaration_ready and 'attested_capture' not in durable_evidence
            observed_retained_history = _retained_capture_history_context(source_repository,
                spec_id=spec_id, spec_path=spec_path, main_branch=main_branch, head_ref=head_ref)
            attested_declaration_ready = (attested_declaration_ready
                and durable_evidence.get('retained_capture_history') == observed_retained_history)
            if observed_retained_history is not None:
                observed_capture_paths |= {row['artifact'] for row in observed_retained_history['history']['entries']}
                attested_declaration_ready = (attested_declaration_ready
                    and durable_evidence.get('attested_capture_artifact_paths') == sorted(observed_capture_paths)
                    and _parent_capture_surface_contained(destination, durable_evidence,
                        root=Path(observed_retained_history['parent_root']), capture_sha256={},
                        history=observed_retained_history['history']))
        recorded_inputs = durable_evidence.get("declared_external_inputs")
        observed_inputs, observed_records = resolve_declared_external_inputs(
            source_repository,
            baseline_ref=baseline_ref,
            head_ref=head_ref,
            spec_path=spec_path,
            spec_id=spec_id,
            report_paths=normalized_reports,
        )
        projection_ready = recorded_inputs is None and not observed_records
        if not projection_ready:
            arm_directories = [
                Path(path)
                for path in durable_evidence.get("surface_repositories", {}).values()
            ]
            expected_projection = {
                projected.path: hashlib.sha256(projected.body).hexdigest()
                for item in observed_inputs for projected in item.files
            }
            manifest_relative = f"{EXTERNAL_INPUT_NAMESPACE}/{EXTERNAL_INPUT_MANIFEST}"
            projection_ready = (
                recorded_inputs == observed_records
                and bool(expected_projection)
                and durable_evidence.get("projected_external_input_paths")
                == sorted([*expected_projection, manifest_relative])
                and len(arm_directories) == 2
                and all(
                    _projection_is_contained(arm, relative, digest)
                    for arm in arm_directories
                    for relative, digest in expected_projection.items()
                )
                and all(
                    json.loads((arm / manifest_relative).read_text(encoding="utf-8"))
                    == external_input_manifest(observed_records)
                    for arm in arm_directories
                )
                and not any(
                    entry.is_symlink()
                    for arm in arm_directories
                    for entry in (arm / EXTERNAL_INPUT_NAMESPACE).rglob("*")
                )
            )
        # SPEC-390-002: recompute the proof from the retained result and require the
        # recorded row and both arms' projected bytes to match it exactly; absent on
        # both sides is the unchanged no-proof dispatch.
        recorded_proof = durable_evidence.get("declared_preflight_proof")
        observed_declarations = resolve_declared_preflight_proofs(
            source_repository, baseline_ref=baseline_ref, head_ref=head_ref,
            spec_path=spec_path,
        )
        if not observed_declarations:
            proof_ready = (
                recorded_proof is None
                and "projected_preflight_proof_paths" not in durable_evidence
            )
        else:
            _document, observed_proof, observed_body = resolve_preflight_proof(
                source_repository, observed_declarations,
                reference_sha256=preflight_proof_sha256,
            )
            proof_arms = [
                Path(path)
                for path in durable_evidence.get("surface_repositories", {}).values()
            ]
            proof_ready = (
                recorded_proof == observed_proof
                and durable_evidence.get("projected_preflight_proof_paths")
                == [observed_proof["projected_path"]]
                and len(proof_arms) == 2
                and all(
                    _projection_is_contained(
                        arm, observed_proof["projected_path"],
                        hashlib.sha256(observed_body).hexdigest(),
                    )
                    for arm in proof_arms
                )
            )
        # SPEC-391: recompute the evidence projection from the source (withheld set
        # included) and require the record and both arms' bytes to match exactly.
        recorded_evidence = durable_evidence.get("declared_evidence_projection")
        observed_evidence = resolve_evidence_projection(
            source_repository, baseline_ref=baseline_ref, head_ref=head_ref,
            spec_path=spec_path,
            withheld_paths=lambda: _withheld_report_paths(
                normalized_reports,
                _tracked_report_objects(source_repository, baseline_ref, report_paths=normalized_reports),
                _tracked_report_objects(source_repository, head_ref, report_paths=normalized_reports),
                observed_same_spec, observed_same_spec_metrics,
            ) | observed_capture_paths,
        )
        if observed_evidence is None:
            evidence_ready = (
                recorded_evidence is None
                and "projected_evidence_projection_paths" not in durable_evidence
            )
        else:
            evidence_arms = [
                Path(path) for path in durable_evidence.get("surface_repositories", {}).values()
            ]
            evidence_ready = (
                recorded_evidence == observed_evidence[1]
                and durable_evidence.get("projected_evidence_projection_paths")
                == [observed_evidence[1]["projected_path"]]
                and len(evidence_arms) == 2
                and all(
                    _projection_is_contained(
                        arm, observed_evidence[1]["projected_path"],
                        hashlib.sha256(observed_evidence[2]).hexdigest(),
                    )
                    for arm in evidence_arms
                )
            )
        # SPEC-NS-KIT-002-005 R1: recompute each arm's spec projection from the source and
        # require the recorded evidence, the arm commit and the checked-out file to match it.
        recorded_spec = durable_evidence.get("spec_normalisation")
        spec_ready = recorded_spec is None and "spec_normalisation" not in durable_evidence
        if spec_path and project_spec:
            spec_rel = _normalise_repo_path(spec_path)
            withheld_now = sorted({*normalized_reports, *observed_same_spec, *observed_same_spec_metrics})
            if observed_capture_paths:
                withheld_now = sorted(set(withheld_now) | observed_capture_paths)
            observed_arms: dict[str, dict[str, Any]] = {}
            spec_ready = True
            observed_contract: dict[str, str] | None = None
            contract_body: bytes | None = None
            contract_arm: dict[str, Any] = {}
            if contract_ref is not None:
                contract_body, contract_arm, observed_contract = _contract_projection(
                    source_repository, contract_ref, spec_rel, main_branch, withheld_now,
                )
                observed_contract['ref'] = original_source_refs['contract']
            spec_ready = spec_ready and durable_evidence.get("spec_contract") == observed_contract
            for label, ref in (("baseline", baseline_ref), ("head", head_ref)):
                if contract_ref is not None:
                    body, observed_arms[label] = contract_body, dict(contract_arm)
                    arm_target = Path(durable_evidence["surface_repositories"][label]) / spec_rel
                    if not arm_target.is_file() or arm_target.is_symlink():
                        observed_arms[label] = {"present": False, "projection": "skipped_not_a_regular_file"}
                else:
                    body, observed_arms[label] = _spec_projection_for_ref(
                        source_repository, ref, spec_rel, withheld_now,
                        main_branch=main_branch,
                    )
                if body is None:
                    continue
                arm_dir = Path(durable_evidence["surface_repositories"][label])
                arm_file = arm_dir / spec_rel
                spec_ready = spec_ready and (
                    observed_arms[label].get("projection") == "skipped_not_a_regular_file"
                    or (
                        _git_bytes(destination, "show", f"verifier-{label}:{spec_rel}") == body
                        and arm_file.is_file() and not arm_file.is_symlink()
                        and arm_file.read_bytes() == body
                    )
                )
            if any(arm.get("present") for arm in observed_arms.values()):
                spec_ready = spec_ready and recorded_spec == spec_normalisation_evidence(
                    observed_arms, spec_rel,
                )
            else:
                spec_ready = spec_ready and recorded_spec is None
        # BUG316: role/access metadata is recomputed from the same exact source
        # pair, not trusted because the materializer just wrote a JSON record.
        observed_intake = resolve_document_intake(source_repository, baseline_ref=baseline_ref, head_ref=head_ref,
            spec_id=spec_id, spec_path=spec_path,
            excluded_paths=_withheld_report_paths(normalized_reports,
                _tracked_report_objects(source_repository, baseline_ref, report_paths=normalized_reports),
                _tracked_report_objects(source_repository, head_ref, report_paths=normalized_reports),
                observed_same_spec, observed_same_spec_metrics) |
                observed_capture_paths,
                classification=document_intake)
        if observed_intake["manifest"]["documents"] or observed_capture_paths.intersection(observed_intake['manifest']['source_changed_paths']):
            observed_intake = {**observed_intake, "projected_path": DOCUMENT_INTAKE_PATH,
                "projected_sha256": hashlib.sha256(_document_intake_bytes(observed_intake)).hexdigest(),
                "retained_probes": _document_retained_probes(destination, durable_evidence["surface_repositories"], observed_intake),
                "object_probes": _document_object_probes(source_repository, destination, observed_intake,
                    {"baseline": baseline_ref, "head": head_ref})}
            optional_union = {p for values in observed_intake["withheld"].values() for p in values}
            expected_probes = ({(arm, p) for arm in ARM_LABELS for p in excluded_paths - optional_union}
                               | {(arm, p) for arm in ARM_LABELS for p in observed_intake["withheld"][arm]})
            document_ready = (durable_evidence.get(DOCUMENT_INTAKE_KEY) == observed_intake
                and observed_intake["manifest"]["candidate_revision_digest"] == identity["candidate_revision_digest"]
                and all(row["object_unreachable"] and row["path_unreachable"] and row["filesystem_unreachable"] for row in observed_intake["object_probes"])
                and all(row["retained_exact"] for row in observed_intake["retained_probes"])
                and all(_projection_is_contained(Path(arm), DOCUMENT_INTAKE_PATH, observed_intake["projected_sha256"])
                        for arm in durable_evidence["surface_repositories"].values())
                and all(hashlib.sha256(_git_bytes(destination, "show", f"verifier-{arm}:{DOCUMENT_INTAKE_PATH}")).hexdigest()
                        == observed_intake["projected_sha256"] for arm in ARM_LABELS))
        else:
            document_ready = (DOCUMENT_INTAKE_KEY not in durable_evidence
                and all(not (Path(arm) / DOCUMENT_INTAKE_PATH).exists() and not (Path(arm) / DOCUMENT_INTAKE_PATH).is_symlink()
                        for arm in durable_evidence["surface_repositories"].values()))
        if durable_evidence.get('source_review_contract') != capture_contract(durable_evidence,
                spec_id=spec_id, run_id=run_id, spec_path=(durable_evidence.get('spec_normalisation') or {}).get('spec_path'),
                commands=suite_commands):
            raise ValueError('source_review_contract_changed')
        from suite_lanes import validate_capture
        validate_capture(durable_evidence['suite_capture'], candidate_revision=exact_candidate_revision,
            parent_root=_registered_main_capture_root(source_repository, main_branch))
        from risk_tier import validate_committed_risk
        if durable_evidence.get('project_verifier') != capture_project_verifier(source_repository, head_ref, spec_path=spec_path):
            raise ValueError('verify_dispatch_binding_changed')
        if durable_evidence.get('handoff_coverage') != capture_handoff_coverage(source_repository,
                candidate=head_ref, spec_id=spec_id, spec_path=spec_path, report_paths=normalized_reports,
                current_ref=coverage_current_ref, authority_root=coverage_parent, authorities=coverage_authorities):
            raise ValueError('coverage_binding_changed')
        validate_committed_risk(durable_evidence['risk_assessment'],
            parent_root=_registered_main_capture_root(source_repository, main_branch),
            candidate_revision=exact_candidate_revision)
        ready = (
            projection_ready
            and attested_declaration_ready
            and proof_ready
            and evidence_ready
            and spec_ready
            and document_ready
            and placeholders_ready
            and durable_evidence == evidence
            and bool(normalized_reports)
            and durable_evidence.get("surface_kind") == "standalone-sanitized-git"
            and durable_evidence.get("shared_object_database") is False
            and observed_probes == expected_probes
            and isinstance(retained, dict)
            and observed_retained == retained
            and isinstance(same_spec, dict)
            and same_spec == observed_same_spec
            and isinstance(same_spec_metrics, dict)
            and same_spec_metrics == observed_same_spec_metrics
            and durable_evidence.get("same_spec_id")
            == normalise_spec_identity(spec_id)
            and set(same_spec) <= excluded_paths
            and set(same_spec_metrics) <= excluded_paths
            and not set(same_spec) & set(retained)
            and not set(same_spec_metrics) & set(retained)
            and isinstance(commits, dict)
            and set(commits) == {"baseline", "head"}
            and durable_evidence.get("spec_id") == spec_id
            and durable_evidence.get("run_id") == run_id
            and all(
                SHA256_HEX_RE.fullmatch(str(durable_evidence.get(key, "")))
                for key in (
                    "candidate_revision_digest",
                    "containment_binding_digest",
                    "implementation_head_digest",
                )
            )
            and derive_verifier_identity(
                {
                    key: value for key, value in durable_evidence.items()
                    if key not in {
                        "spec_id", "run_id", "identity_schema_version",
                        "candidate_revision_digest", "containment_binding_digest",
                        "implementation_head_digest",
                    }
                },
                spec_id=spec_id,
                run_id=run_id,
                candidate_revision=exact_candidate_revision,
            ) == identity
            and _run_git(destination, "rev-parse", "verifier-baseline").strip() == commits["baseline"]
            and _run_git(destination, "rev-parse", "verifier-head").strip() == commits["head"]
            # R1/R2 (SPEC-282): both arms must already be runnable, checked-out
            # working directories -- not merely tags -- before dispatch, and each
            # must actually resolve to its own arm's commit.
            and isinstance(durable_evidence.get("surface_repositories"), dict)
            and set(durable_evidence["surface_repositories"]) == {"baseline", "head"}
            and all(
                Path(durable_evidence["surface_repositories"][label]).is_dir()
                for label in ("baseline", "head")
            )
            and all(
                _run_git(
                    Path(durable_evidence["surface_repositories"][label]), "rev-parse", "HEAD"
                ).strip() == commits[label]
                for label in ("baseline", "head")
            )
        )
    except DeclaredInputRefusal as exc:
        _write_refusal_evidence(evidence_path, spec_id, spec_path, exc)
        raise VerifierSurfacePreparationError('verifier surface preparation failed') from exc
    except Exception as exc:
        raise VerifierSurfacePreparationError("verifier surface preparation failed") from exc

    if not ready:
        raise VerifierSurfacePreparationError("verifier surface reachability assertion failed")
    ledger_baseline = None
    if ledger_path is not None:
        baseline_identity = ledger_identity or {}
        ledger_baseline = _project_ledger_baseline(
            source_repository, destination, durable_evidence, baseline_ref,
            Path(ledger_path), baseline_identity, evidence_path, ledger_now,
            suites=suites,
        )
    flaky = False
    if ledger_path is not None:
        flaky = flaky_suspected_from_evidence(
            load_ledger(Path(ledger_path)), now=ledger_now,
        )
    bound_fix = None
    sampling_anchor = None
    if sampling_provider is not None:
        if expected_baseline_fix is not None:
            raise ValueError("conflicting sampling authority")
        sampling_anchor = sampling_provider({"spec_id": spec_id, "run_id": run_id})
        bound_fix = bind_operational_sampling(source_repository, sampling_anchor,
            spec_path=spec_path, spec_id=spec_id, run_id=run_id,
            baseline_ref=baseline_ref, head_ref=head_ref, suite_commands=suites,
            evidence=durable_evidence, destination=destination)
        sampling_anchor = replace(sampling_anchor,
            dispatch_sha256=hashlib.sha256(canonical_json(bound_fix)).hexdigest())
    if expected_baseline_fix is not None:
        bound_fix = bind_expected_baseline_fix(
            source_repository, expected_baseline_fix, spec_path=spec_path,
            spec_id=spec_id, run_id=run_id, baseline_ref=baseline_ref,
            head_ref=head_ref, suite_commands=suites, evidence=durable_evidence,
        )
    setup = _dispatch_environment_setup(durable_evidence, suites, evidence_path, spec_id, run_id, materialize=materialize_suite_environment)
    if setup is not None:
        durable_evidence['suite_environment'] = setup
        evidence_bytes = (json.dumps(durable_evidence, indent=2, sort_keys=True) + '\n').encode()
        evidence_path.write_bytes(evidence_bytes)
    if economics_binding is not None:
        transport = json.loads(economics_binding.read_text())
        transport['arms'] = {label: {'root': str(path), 'commit': durable_evidence['surface_commits'][label],
            'footprint': {'tree': fp.tree, 'porcelain': fp.porcelain}}
            for label, path in durable_evidence['surface_repositories'].items()
            for fp in [capture_verifier_footprint(Path(path))]}
        economics_binding.write_text(json.dumps(transport, sort_keys=True))
    # Observational only: a storage failure cannot authorize or cancel verification.
    try:
        from loop_events import open_run_log, record_suite_selection
        event_install = source_repository / Path(suite_capture['config_path']).parent
        record_suite_selection(open_run_log(event_install, run_id), spec_id, suite_capture['record'])
    except Exception:
        pass
    return PreparedVerifierDispatch(
        economics_binding=str(economics_binding.resolve()) if economics_binding else None,
        suite_environment=setup,
        repository=destination,
        evidence_path=evidence_path.resolve(),
        evidence=durable_evidence,
        evidence_sha256=hashlib.sha256(evidence_bytes).hexdigest(),
        suite_commands=suites,
        spec_id=spec_id,
        run_id=run_id,
        ledger_baseline=ledger_baseline,
        expected_baseline_fix=bound_fix,
        sampling_anchor=sampling_anchor,
        spec_projection_declined=bool(spec_path and not project_spec),
        flaky_suspected=flaky,
        arm_isolation=arm_isolation,
        footprint_before={
            label: {"tree": fp.tree, "porcelain": fp.porcelain}
            for label, fp in capture_verifier_footprints({
                arm: Path(durable_evidence["surface_repositories"][arm]) for arm in ARM_LABELS
            }).items()
        },
        trusted_tooling=trusted_tooling,
    )


def _project_ledger_baseline(
    source_repository: Path,
    destination: Path,
    evidence: dict[str, Any],
    baseline_ref: str,
    ledger_path: Path,
    identity_extras: dict[str, Any],
    evidence_path: Path,
    now: Any,
    *, suites: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """SPEC-NS-KIT-002-002 R5: project a matching main ledger read-only into both arms.

    Never raises and never weakens the dispatch: any doubt (missing module, unreadable or
    tampered ledger, identity/coverage/staleness mismatch, a projection that cannot be
    re-derived) yields `not_matched` and the verifier runs a real baseline. The head arm
    is never affected; it always gets its own full run.
    """
    outcome: dict[str, Any] = {"status": "not_matched", "reason": "projection_failed"}
    try:
        identity_extras = ledger_identity_extras(identity_extras, suites=suites)
        record = read_ledger_for_reuse(ledger_path)
        try:
            relative = ledger_path.resolve().relative_to(source_repository).as_posix()
        except ValueError:
            relative = LEDGER_RELATIVE_PATH
        identity = identity_from_extras(
            source_repository, baseline_ref, identity_extras, exempt=[relative], ledger_path=relative,
        )
        moment = now or utc_now()
        decision = reuse_decision(record, identity, now=moment)
        if not decision["reuse"]:
            outcome = {"status": "not_matched", "reason": decision["reason"],
                       "record_digest": decision.get("record_digest"), "label": None}
        else:
            arms = [Path(p) for p in evidence["surface_repositories"].values()]
            body = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")
            exclude = destination / ".git" / "info" / "exclude"
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with exclude.open("a", encoding="utf-8") as handle:
                handle.write("/.nightshift-ledger/\n")
            for arm in arms:
                target = arm / PROJECTED_RELATIVE_PATH
                target.parent.mkdir(parents=True, exist_ok=True)
                if not _within_surface(target.resolve(), arm.resolve()):
                    raise ValueError("ledger projection resolves outside the arm")
                target.write_bytes(body)
                target.chmod(0o444)
            # Re-derive from what is actually on disk in every arm, not from the record
            # this same call just wrote.
            for arm in arms:
                reread = json.loads((arm / PROJECTED_RELATIVE_PATH).read_bytes())
                again = reuse_decision(reread, identity, now=moment)
                if not again["reuse"] or again["record_digest"] != decision["record_digest"]:
                    raise ValueError("projected ledger failed re-derivation")
            outcome = {
                "status": "matched", "reason": decision["reason"], "label": "reused",
                "record_digest": decision["record_digest"],
                "identity_digest": decision["identity_digest"],
                "projected_path": PROJECTED_RELATIVE_PATH,
                **({"inputs": decision["inputs"], "inputs_digest": decision["inputs_digest"]}
                   if "inputs" in decision else {}),
            }
    except Exception as error:  # noqa: BLE001 - fail closed to a real baseline run
        outcome = {"status": "not_matched", "reason": error.reason if isinstance(error, LedgerRefusal) else "projection_failed"}
        for raw in evidence.get("surface_repositories", {}).values():
            stale = Path(raw) / ".nightshift-ledger" / "baseline.json"
            if stale.exists():
                stale.chmod(0o644)
                stale.unlink()
    outcome.setdefault("record_digest", None)
    outcome.setdefault("label", None)
    try:
        sidecar = evidence_path.with_name(evidence_path.stem + ".ledger-match.json")
        sidecar.write_text(json.dumps(outcome, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError:
        pass
    return outcome


def contamination_exposures(value: Any) -> list[dict[str, Any]] | None:
    """The classified exposures of a verdict's ``contamination``; ``None`` when unclassified.

    ``null`` is no exposure (``[]``).  A legacy free-text or otherwise malformed value
    is *unclassified* (``None``) and callers must treat it as blocking.
    """
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    if not all(isinstance(item, dict) for item in items):
        return None
    for item in items:
        if (
            not isinstance(item.get("class"), str)
            or not isinstance(item.get("timing"), str)
            or item.get("class") not in CONTAMINATION_CLASSES
            or item.get("timing") not in CONTAMINATION_TIMINGS
            or not set(item) <= CONTAMINATION_KEYS
            or not isinstance(item.get("detail", ""), str)
            or ('kit_mandated_command' in item and type(item['kit_mandated_command']) is not bool)
        ):
            return None
    return list(items)


def contamination_errors(value: Any) -> list[str]:
    """Schema errors for a *structured* contamination value (strings are legacy, see above)."""
    if value is None or (not isinstance(value, (dict, list))):
        return []
    if contamination_exposures(value) is None:
        return ["contamination must be null or {class, timing[, detail]} objects with closed class/timing values"]
    return []


def validate_verifier_verdict_dict(data: dict[str, Any]) -> list[str]:
    """Validate the independent-verifier envelope fields owned by the kit."""
    errors = [f"missing top-level key '{key}'" for key in sorted(VERIFIER_VERDICT_REQUIRED_KEYS - data.keys())]
    if data.get("kind") == "budget_expiry" or data.get("verdict") == "budget_expiry":
        errors.append("budget_expiry is evidence of an expired budget, never a verdict (SPEC-NS-KIT-002-007 R3)")
    if data.get("verdict") not in {"pass", "fail", "disputes_premise"}:
        errors.append(f"verdict not in enum: {data.get('verdict')!r}")
    errors.extend(contamination_errors(data.get("contamination")))
    identity_present = any(
        key in data for key in ("identity_schema_version", "implementation_head_digest")
    )
    if identity_present:
        if data.get("identity_schema_version") != VERIFIER_IDENTITY_SCHEMA_VERSION:
            errors.append("unknown verifier identity schema")
        if not SHA256_HEX_RE.fullmatch(str(data.get("implementation_head_digest", ""))):
            errors.append("invalid implementation_head_digest")
    return errors


def verifier_surface_self_test() -> dict[str, Any]:
    """Managed release smoke contract for containment and verdict semantics."""
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        source = root / "source"
        surface = root / "surface"
        no_suite_surface = root / "surface-no-suite"
        source.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True)
        _run_git(source, "config", "user.name", "Nightshift smoke")
        _run_git(source, "config", "user.email", "smoke@example.invalid")
        (source / "code.py").write_text("VALUE = 1\n", encoding="utf-8")
        # An earlier round of the spec under verification and an unrelated spec's
        # fixture, both byte-identical across the two arms. The smoke contract is
        # that the first is withheld and the second stays reachable (SPEC-239).
        sibling = source / "canonical/reports/SMOKE/earlier-round.md"
        sibling.parent.mkdir(parents=True)
        sibling.write_text("earlier SMOKE conclusion\n", encoding="utf-8")
        unrelated = source / "canonical/reports/OTHER-SPEC/fixture.md"
        unrelated.parent.mkdir(parents=True)
        unrelated.write_text("unrelated fixture\n", encoding="utf-8")
        # SPEC-243-003: a same-spec metrics artifact and an unrelated spec's
        # metrics artifact, both present unmodified across both arms. The smoke
        # contract is that the first is withheld and the second stays reachable.
        same_spec_metrics_fixture = source / "canonical/metrics/2026-01-01_001_SMOKE.yaml"
        same_spec_metrics_fixture.parent.mkdir(parents=True, exist_ok=True)
        same_spec_metrics_fixture.write_text("task_id: SMOKE\nstatus: completed\n", encoding="utf-8")
        unrelated_metrics_fixture = source / "canonical/metrics/2026-01-01_001_OTHER-SPEC.yaml"
        unrelated_metrics_fixture.write_text("task_id: OTHER-SPEC\nstatus: completed\n", encoding="utf-8")
        # SPEC-285: the tracked-symlink pair a real repository carries — one
        # absolute link to ordinary content outside the repo, one relative link
        # that stays inside it. The smoke contract is that the surface builds at
        # all, that the first becomes a visible link-text file recorded in
        # containment evidence, and that the second is still a working symlink.
        outside_target = root / "outside-the-repository" / "CLAUDE.md"
        outside_target.parent.mkdir(parents=True, exist_ok=True)
        outside_target.write_text("out-of-repository content\n", encoding="utf-8")
        os.symlink(str(outside_target), source / "AGENTS.md")
        in_surface_link = source / "docs/AGENTS.md"
        in_surface_link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink("../AGENTS.md", in_surface_link)
        # SPEC-288: a second repository holding committed evidence, and the two
        # spec files that declare it -- one admissible, one that declares a report
        # path and must be refused even though it is declared. Both declarations
        # are committed at the baseline, which is the whole point: a declaration
        # the candidate could add mid-run would not be identical across the arms.
        evidence_source = root / "evidence-source"
        evidence_source.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(evidence_source)], check=True)
        _run_git(evidence_source, "config", "user.name", "Nightshift smoke evidence")
        _run_git(evidence_source, "config", "user.email", "evidence@example.invalid")
        (evidence_source / "results").mkdir()
        (evidence_source / "results/run-manifest.json").write_text(
            '{"run": "smoke", "models": 2}\n', encoding="utf-8"
        )
        _run_git(evidence_source, "add", "-A")
        _run_git(evidence_source, "commit", "-qm", "retained evidence")
        smoke_spec = source / "canonical/specs/SMOKE.md"
        smoke_spec.parent.mkdir(parents=True, exist_ok=True)
        smoke_spec.write_text(
            "---\nid: SMOKE\ncontext:\n  required_inputs:\n"
            f"  - {EXTERNAL_INPUT_PREFIX}{evidence_source}"
            f"{EXTERNAL_INPUT_SEPARATOR}results/run-manifest.json\n---\n\n# smoke\n",
            encoding="utf-8",
        )
        denied_spec = source / "canonical/specs/SMOKE-DENIED.md"
        denied_spec.write_text(
            "---\nid: SMOKE\ncontext:\n  required_inputs:\n"
            f"  - {EXTERNAL_INPUT_PREFIX}{source}"
            f"{EXTERNAL_INPUT_SEPARATOR}canonical/reports/OTHER-SPEC/fixture.md\n---\n",
            encoding="utf-8",
        )
        # Exercise the current public contracts with real, committed toy inputs.
        from handoff_coverage import obligations, digest as coverage_digest
        home = source / ".nightshift"
        home.mkdir()
        (source / "canonical/config.yaml").write_text("commands:\n  test: python -m pytest -q\n")
        (home / "scope_guard.py").write_bytes(Path(__file__).with_name("scope_guard.py").read_bytes())
        checks = source / "tests"
        checks.mkdir()
        (checks / "test_smoke.py").write_text("from pathlib import Path\n\ndef test_code():\n    assert Path('code.py').read_text() in {'VALUE = 1\\n', 'VALUE = 2\\n'}\n")
        (checks / "test_document.py").write_bytes((checks / "test_smoke.py").read_bytes())
        contract = "\n## Requirements\n\n- [ ] R1: Preserve readable assigned fixture inputs.\n\n## Acceptance Criteria\n\n- [ ] AC1: Read the supplied code value as one or two.\n"
        smoke_spec.write_text(smoke_spec.read_text() + contract)
        denied_spec.write_text(denied_spec.read_text() + contract)
        docs_spec = source / "canonical/specs/DOCS-ONLY.md"
        docs_spec.write_text("---\nid: DOCS-ONLY\nscope:\n  write: [docs/readme.md]\n---\n" + contract)
        def smoke_map(spec, identity):
            rows = obligations(spec.read_text())
            check_path = "tests/test_smoke.py" if identity == "SMOKE" else "tests/test_document.py"
            return "\n```nightshift-handoff-map\n" + json.dumps({"schema_version": 1,
                "spec_id": identity, "contract_sha256": coverage_digest(rows),
                "rows": [{"id": key, "checks": [{"kind": "python", "path": check_path,
                    "selector": "test_code", "intended_behavior": "Read the actual assigned code file and require its baseline or head value"}]} for key in rows]}) + "\n```\n"
        docs_report = source / "canonical/reports/docs-only.md"
        docs_report.write_text("docs structural mapping\n" + smoke_map(docs_spec, "DOCS-ONLY"))
        def smoke_review(baseline_ref, head_ref, selected, identity, report_path):
            review = document_intake_inventory(source, baseline_ref=baseline_ref, head_ref=head_ref,
                spec_id=identity, spec_path=selected, excluded_paths=(report_path, "canonical/reports/docs-only.md"))
            roles = {name: "product_source" for name in ("code.py", "tests/test_smoke.py", "canonical/config.yaml", ".nightshift/scope_guard.py", "AGENTS.md", "docs/AGENTS.md",
                "canonical/specs/SMOKE.md", "canonical/specs/SMOKE-DENIED.md", "canonical/specs/DOCS-ONLY.md")}
            for row in review["documents"]:
                role = roles[row["path"]]
                for entry in row["arms"].values():
                    if entry is not None:
                        entry["classification"] = role
            return review
        _run_git(source, "add", "-A")
        _run_git(source, "commit", "-qm", "baseline")
        baseline = _run_git(source, "rev-parse", "HEAD").strip()
        report = source / "canonical/reports/nightshift-report.md"
        report.write_text("worker conclusion\n" + smoke_map(smoke_spec, "SMOKE"), encoding="utf-8")
        (source / "code.py").write_text("VALUE = 2\n", encoding="utf-8")
        _run_git(source, "add", "-A")
        _run_git(source, "commit", "-qm", "head")
        head = _run_git(source, "rev-parse", "HEAD").strip()
        prepared = prepare_verifier_dispatch(
            source, surface, baseline_ref=baseline, head_ref=head,
            report_paths=["canonical/reports/nightshift-report.md"],
            evidence_path=root / "containment.json",
            spec_id="SMOKE", run_id="smoke-run",
            suite_commands=["python -m pytest -q"],
            spec_path="canonical/specs/SMOKE.md", project_spec=True,
            document_intake=smoke_review(baseline, head, "canonical/specs/SMOKE.md", "SMOKE", "canonical/reports/nightshift-report.md"),
        )
        no_suite = prepare_verifier_dispatch(
            source, no_suite_surface, baseline_ref=baseline, head_ref=baseline,
            report_paths=["canonical/reports/docs-only.md"],
            evidence_path=root / "containment-no-suite.json",
            spec_id="DOCS-ONLY", run_id="smoke-run-no-suite",
            spec_path="canonical/specs/DOCS-ONLY.md", project_spec=True,
            document_intake=smoke_review(baseline, baseline, "canonical/specs/DOCS-ONLY.md", "DOCS-ONLY", "canonical/reports/docs-only.md"),
        )
        plan = prepared.public_plan()
        no_suite_plan = no_suite.public_plan()
        forbidden_values = {str(source.resolve()), "canonical/reports/nightshift-report.md"}
        import copy
        privacy_plans = copy.deepcopy([plan, no_suite_plan])
        for public, baseline_ref, head_ref in zip(privacy_plans, (baseline, baseline), (head, baseline)):
            expected_names = sorted(filter(None, _run_git(source, "diff", "--no-renames", "--name-only", baseline_ref, head_ref, "--").splitlines()))
            intake = public.get("document_intake")
            inventory = intake["manifest"].pop("source_changed_paths") if intake is not None else []
            if inventory != expected_names:
                raise RuntimeError("complete original-source inventory contract failed")
        serialized_plans = json.dumps(privacy_plans, sort_keys=True)
        if any(value in serialized_plans for value in forbidden_values):
            raise RuntimeError("dispatch plan disclosed source repository or report path")
        if (
            plan["repository"] != str(surface.resolve())
            or plan["brief_kind"] != "normal"
            or no_suite_plan["repository"] != str(no_suite_surface.resolve())
            or no_suite_plan["brief_kind"] != "no-test-suite"
            or no_suite_plan["suite_commands"]
        ):
            raise RuntimeError("normal/no-test-suite dispatch plan contract failed")
        # R1/R2/AC1/AC3 (SPEC-282): each arm is its own already-materialized,
        # runnable, checked-out working directory under the same standalone
        # surface -- distinct from each other and from `repository` -- and a
        # read-only command against each succeeds without any verifier-side
        # checkout or file-materialization step.
        for one_plan, one_surface in ((plan, surface), (no_suite_plan, no_suite_surface)):
            arms = one_plan["arm_working_directories"]
            if set(arms) != {"baseline", "head"}:
                raise RuntimeError("dispatch plan did not assign both arm working directories")
            head_dir = Path(arms["head"])
            baseline_dir = Path(arms["baseline"])
            if head_dir == baseline_dir:
                raise RuntimeError("baseline and head arms resolved to the same directory")
            if not head_dir.is_relative_to(one_surface.resolve()) or not baseline_dir.is_relative_to(
                one_surface.resolve()
            ):
                raise RuntimeError("arm working directory escaped the standalone surface")
            for label, workdir in (("baseline", baseline_dir), ("head", head_dir)):
                probe = subprocess.run(
                    ["git", "-C", str(workdir), "status", "--porcelain=v1"],
                    capture_output=True, check=False, env=_git_environment(),
                )
                if probe.returncode:
                    raise RuntimeError(f"read-only command failed against {label} arm surface")
        evidence = prepared.evidence
        if evidence["same_spec_excluded_paths"] != {
            "canonical/reports/SMOKE/earlier-round.md": "path"
        } or set(evidence["retained_historical_report_sha256"]) != {
            "canonical/reports/OTHER-SPEC/fixture.md", "canonical/reports/docs-only.md"
        }:
            raise RuntimeError("same-spec containment smoke contract failed")
        if (surface / "canonical/reports/SMOKE/earlier-round.md").exists() or not (
            surface / "canonical/reports/OTHER-SPEC/fixture.md"
        ).exists():
            raise RuntimeError("same-spec containment surface contract failed")
        if evidence["same_spec_excluded_metrics_paths"] != {
            "canonical/metrics/2026-01-01_001_SMOKE.yaml": "path"
        }:
            raise RuntimeError("same-spec metrics containment smoke contract failed")
        if (surface / "canonical/metrics/2026-01-01_001_SMOKE.yaml").exists() or not (
            surface / "canonical/metrics/2026-01-01_001_OTHER-SPEC.yaml"
        ).exists():
            raise RuntimeError("same-spec metrics containment surface contract failed")
        for ref in ("verifier-baseline", "verifier-head"):
            probe = subprocess.run(
                ["git", "-C", str(surface), "cat-file", "-e",
                 f"{ref}:canonical/metrics/2026-01-01_001_SMOKE.yaml"],
                capture_output=True, check=False, env=_git_environment(),
            )
            if probe.returncode == 0:
                raise RuntimeError("same-spec metrics blob remains reachable from verifier surface")
        # SPEC-285 containment: the absolute out-of-repo link is a plain file
        # holding its link text and is declared as transformed; the in-surface
        # relative link is untouched and still followable in the head arm.
        transformed = evidence.get("transformed_symlinks")
        expected_transform = {
            "path": "AGENTS.md",
            "target": str(outside_target),
            "handling": "link-text-file",
        }
        if not isinstance(transformed, dict) or set(transformed) != {"baseline", "head"} or any(
            expected_transform not in transformed[label] for label in ("baseline", "head")
        ):
            raise RuntimeError("transformed symlink containment evidence contract failed")
        materialized_link_text = surface / "AGENTS.md"
        arm_relative_link = Path(evidence["surface_repositories"]["head"]) / "docs/AGENTS.md"
        if (
            materialized_link_text.is_symlink()
            or not materialized_link_text.is_file()
            or materialized_link_text.read_text(encoding="utf-8") != str(outside_target)
            or not arm_relative_link.is_symlink()
            or os.readlink(arm_relative_link) != "../AGENTS.md"
        ):
            raise RuntimeError("tracked symlink materialization contract failed")
        # SPEC-288: the declared-external-input contract, both halves. An admitted
        # declaration is projected byte-exactly, read-only, into both arms and is
        # described to the verifier without a host path; a declared report path is
        # refused with durable refusal evidence and no surface at all.
        external = prepare_verifier_dispatch(
            source, root / "surface-external", baseline_ref=baseline, head_ref=head,
            report_paths=["canonical/reports/nightshift-report.md"],
            evidence_path=root / "containment-external.json",
            spec_id="SMOKE", run_id="smoke-run-external",
            spec_path="canonical/specs/SMOKE.md", project_spec=True,
            document_intake=smoke_review(baseline, head, "canonical/specs/SMOKE.md", "SMOKE", "canonical/reports/nightshift-report.md"),
        )
        admitted = external.evidence.get("declared_external_inputs")
        projected_relative = (
            f"{EXTERNAL_INPUT_NAMESPACE}/{admitted[0]['source_repository_id']}"
            "/results/run-manifest.json"
        ) if isinstance(admitted, list) and admitted else ""
        if (
            not isinstance(admitted, list)
            or len(admitted) != 1
            or admitted[0].get("handling") != "admitted"
            or admitted[0].get("sha256") != hashlib.sha256(
                b'{"run": "smoke", "models": 2}\n'
            ).hexdigest()
            or admitted[0].get("projected_path") != projected_relative
        ):
            raise RuntimeError("declared external input evidence contract failed")
        for label in ("baseline", "head"):
            arm = Path(external.evidence["surface_repositories"][label])
            projected = arm / projected_relative
            manifest_path = arm / EXTERNAL_INPUT_NAMESPACE / EXTERNAL_INPUT_MANIFEST
            manifest_text = manifest_path.read_text(encoding="utf-8")
            if (
                projected.is_symlink()
                or not projected.is_file()
                or projected.read_bytes() != b'{"run": "smoke", "models": 2}\n'
                or projected.stat().st_mode & 0o222
                or str(evidence_source) in manifest_text
                or str(source) in manifest_text
                or json.loads(manifest_text)["inputs"][0]["source_path"]
                != "results/run-manifest.json"
            ):
                raise RuntimeError(
                    f"projected external evidence contract failed in the {label} arm"
                )
        refused_surface = root / "surface-refused"
        refused_evidence_path = root / "containment-refused.json"
        try:
            prepare_verifier_dispatch(
                source, refused_surface, baseline_ref=baseline, head_ref=head,
                report_paths=["canonical/reports/nightshift-report.md"],
                evidence_path=refused_evidence_path,
                spec_id="SMOKE", run_id="smoke-run-refused",
                spec_path="canonical/specs/SMOKE-DENIED.md", project_spec=True,
                document_intake=smoke_review(baseline, head, "canonical/specs/SMOKE-DENIED.md", "SMOKE", "canonical/reports/nightshift-report.md"),
            )
        except VerifierSurfacePreparationError:
            refusal = json.loads(refused_evidence_path.read_text(encoding="utf-8"))
        else:
            raise RuntimeError("declared report-root input was not refused")
        if (
            refusal.get("refusal", {}).get("reason") != "report_root"
            or refusal.get("surface_kind") != "refused-declared-external-input"
            or any(refused_surface.rglob("fixture.md"))
        ):
            raise RuntimeError("declared-input refusal contract failed")
        verdict = {
            "spec_id": "SMOKE", "branch": "smoke", "baseline_commit": baseline,
            "head_commit": plan["head_commit"],
            "identity_schema_version": plan["identity_schema_version"],
            "implementation_head_digest": plan["implementation_head_digest"],
            "verdict": "pass", "acs": [{"id": "AC1", "status": "pass", "evidence": "smoke"}],
            "suites": [],
            # SPEC-284: per arm, both snapshots, so the managed smoke contract
            # carries the exact shape the validator recomputes from.
            "git_footprint": {
                label: {
                    "tree_before": evidence["head_tree"],
                    "tree_after": evidence["head_tree"],
                    "porcelain_before": "",
                    "porcelain_after": "",
                }
                for label in ("baseline", "head")
            },
            # SPEC-300-002 R6: required alongside contamination in the same
            # smoke contract.
            "scope": {"checked": [], "out_of_scope": [], "amended": []},
        }
        missing_errors = validate_verifier_verdict_dict(verdict)
        verdict["contamination"] = None
        if not missing_errors or validate_verifier_verdict_dict(verdict):
            raise RuntimeError("verifier verdict contamination contract failed")
        return evidence


def capture_verifier_footprint(worktree: Path) -> GitFootprint:
    """Capture the verifier footprint from its assigned worktree only."""

    from nightshift_verification.native_context import capture_verifier_footprint as implementation
    return implementation(worktree)


def porcelain_entries(porcelain: str) -> set[str]:
    """Split a ``status --porcelain=v1`` snapshot into comparable entries.

    The unit of comparison is the whole ``XY path`` line, not the path alone: a
    path present in both snapshots under a *different* status (untracked, then
    staged) changed while the verifier held the worktree, and that is a write
    even though the path itself cancels.
    """
    return {line for line in porcelain.splitlines() if line.strip()}


def _footprint_paths(entries: Iterable[str]) -> list[str]:
    """Name paths, not raw status lines, in a footprint diagnostic."""
    return sorted(entry[3:] if len(entry) > 3 else entry.strip() for entry in entries)


def verifier_footprint_errors(before: GitFootprint, after: GitFootprint) -> list[str]:
    """Validate a verifier's worktree-local, read-only Git footprint (SPEC-284).

    The working-tree half is a set comparison of the two snapshots, never an
    emptiness test on *after*.  An entry in both was already there when the
    verifier was handed the worktree and is not attributable to it.  An entry
    only in *after* was added; an entry only in *before* was removed.  Both are
    writes -- including by a verifier that tidies up after itself, which should
    leave a symmetric snapshot rather than a shorter one.
    """
    errors: list[str] = []
    if before.tree != after.tree:
        errors.append(f"verifier mutated the repo tree: {before.tree} -> {after.tree}")
    before_entries = porcelain_entries(before.porcelain)
    after_entries = porcelain_entries(after.porcelain)
    added = _footprint_paths(after_entries - before_entries)
    removed = _footprint_paths(before_entries - after_entries)
    if added:
        errors.append("verifier added to the worktree: " + "; ".join(added))
    if removed:
        errors.append(
            "verifier removed pre-existing worktree state: " + "; ".join(removed)
        )
    return errors


def capture_verifier_footprints(worktrees: dict[str, Path]) -> dict[str, GitFootprint]:
    """Capture the footprint of every assigned arm surface (R4, SPEC-282)."""
    return {label: capture_verifier_footprint(worktree) for label, worktree in worktrees.items()}


def verifier_footprint_errors_multi(
    before: dict[str, GitFootprint], after: dict[str, GitFootprint]
) -> list[str]:
    """Validate every assigned arm surface's read-only footprint (R4, SPEC-282).

    Mutation, or a working-tree entry either arm gained or lost while the
    verifier held it, is an error; a clean baseline arm never masks a dirty head
    arm or vice versa.  Each arm is compared against its own dispatch snapshot,
    so one arm's pre-existing dirt is never charged to the other (SPEC-284).
    """
    if set(before) != set(after):
        return [f"footprint arms mismatch: before={sorted(before)} after={sorted(after)}"]
    errors: list[str] = []
    for label in sorted(before):
        for message in verifier_footprint_errors(before[label], after[label]):
            errors.append(f"{label}: {message}")
    return errors


def acceptance_criterion_ids(spec_text: str) -> set[str]:
    """Extract AC IDs from this spec's Acceptance Criteria section only."""
    section = re.search(
        r"^##\s+Acceptance Criteria\s*$(.*?)(?=^##\s|\Z)",
        spec_text,
        re.MULTILINE | re.DOTALL,
    )
    return set(re.findall(r"\bAC\d+\b", section.group(1) if section else ""))


def uncovered_acceptance_criteria(spec_text: str, reported_ids: Iterable[str]) -> list[str]:
    """Return current-spec AC IDs absent from a verifier's per-AC evidence."""
    return sorted(acceptance_criterion_ids(spec_text) - set(reported_ids))


def verifier_worktree_boundary(worktree: Path) -> str:
    """Canonical wording for the parent/verifier isolation boundary."""
    return (
        f"Run every read-only Git footprint command against the assigned worktree "
        f"({worktree}), never the parent or coordinator checkout. Parent-checkout "
        "dirtiness is outside the verifier footprint."
    )


@dataclass
class VerificationIssue:
    severity: str
    dimension: str
    summary: str
    evidence: str
    recommendation: str
    file: str | None = None
    line: int | None = None
    rationale: str | None = None
    follow_up: str | None = None
    finding_id: str | None = None
    finding_class: str | None = None

    def validate(self) -> list[str]:
        errors = []
        if self.severity not in SEVERITIES:
            errors.append(f"invalid severity: {self.severity}")
        if self.dimension not in DIMENSIONS:
            errors.append(f"invalid dimension: {self.dimension}")
        for field_name in ("summary", "evidence", "recommendation"):
            if not getattr(self, field_name):
                errors.append(f"missing issue field: {field_name}")
        if self.severity == "WARNING" and not (self.rationale or self.follow_up):
            errors.append("WARNING issue requires rationale or follow_up")
        if self.finding_id is not None and (not isinstance(self.finding_id, str) or not self.finding_id.strip()):
            errors.append("finding_id must be a nonempty string when supplied")
        if self.finding_class is not None and (not self.finding_id or not isinstance(self.finding_class, str)
                                               or not self.finding_class.strip()):
            errors.append("finding_class requires a stable finding_id and a nonempty class")
        return errors


@dataclass
class VerificationReport:
    spec_id: str
    generated_at: str
    dimensions: dict[str, dict[str, Any]]
    issues: list[VerificationIssue] = field(default_factory=list)
    commands_run: list[dict[str, Any]] = field(default_factory=list)
    tool: str = "nightshift"
    model: str | None = None
    skipped_checks: list[dict[str, str]] = field(default_factory=list)
    advisory_judge: dict[str, Any] | None = None

    @property
    def final_assessment(self) -> str:
        if any(issue.severity == "CRITICAL" for issue in self.issues):
            return "fail"
        if any(issue.severity == "WARNING" for issue in self.issues):
            return "pass_with_warnings"
        return "pass"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["issues"] = [asdict(issue) for issue in self.issues]
        for issue in data["issues"]:
            for optional in ("finding_id", "finding_class"):
                if issue[optional] is None:
                    del issue[optional]  # preserve the legacy serialization shape
        if data["advisory_judge"] is None:
            del data["advisory_judge"]  # disabled role preserves the legacy byte shape
        data["final_assessment"] = self.final_assessment
        return data


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def make_report(spec_id: str, *, issues: Iterable[VerificationIssue] = (), commands_run: list[dict[str, Any]] | None = None, dimensions: dict[str, dict[str, Any]] | None = None, skipped_checks: list[dict[str, str]] | None = None, advisory_judge: dict[str, Any] | None = None) -> VerificationReport:
    base_dimensions = {
        "completeness": {"status": "pass", "summary": "No completeness issues found."},
        "correctness": {"status": "pass", "summary": "No correctness issues found."},
        "coherence": {"status": "pass", "summary": "No coherence issues found."},
    }
    if dimensions:
        base_dimensions.update(dimensions)
    issue_list = list(issues)
    for issue in issue_list:
        if issue.severity == "CRITICAL":
            base_dimensions[issue.dimension]["status"] = "fail"
        elif issue.severity == "WARNING" and base_dimensions[issue.dimension].get("status") != "fail":
            base_dimensions[issue.dimension]["status"] = "warning"
    return VerificationReport(
        spec_id=spec_id,
        generated_at=now_iso(),
        dimensions=base_dimensions,
        issues=issue_list,
        commands_run=commands_run or [],
        skipped_checks=skipped_checks or [],
        advisory_judge=copy.deepcopy(advisory_judge),
    )


def validate_report_dict(data: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    for key in ("spec_id", "generated_at", "dimensions", "issues", "commands_run", "final_assessment"):
        if key not in data:
            errors.append(f"missing required key: {key}")
    if data.get("final_assessment") not in FINAL_ASSESSMENTS:
        errors.append(f"invalid final_assessment: {data.get('final_assessment')}")
    dimensions = data.get("dimensions") or {}
    for dim in DIMENSIONS:
        if dim not in dimensions:
            errors.append(f"missing dimension: {dim}")
    for idx, raw in enumerate(data.get("issues") or []):
        try:
            issue = VerificationIssue(**{k: raw.get(k) for k in VerificationIssue.__dataclass_fields__})
        except TypeError as exc:
            errors.append(f"issue {idx} malformed: {exc}")
            continue
        errors.extend(f"issue {idx}: {err}" for err in issue.validate())
    if data.get("final_assessment") == "fail" and not any((i or {}).get("severity") == "CRITICAL" for i in data.get("issues") or []):
        errors.append("final_assessment fail requires at least one CRITICAL issue")
    return errors


def render_markdown(data: dict[str, Any]) -> str:
    lines = [f"# Verification Report: {data.get('spec_id', 'UNKNOWN')}", ""]
    lines.append("## Summary")
    lines.append("")
    lines.append("| Dimension | Status | Summary |")
    lines.append("|---|---|---|")
    for dim in ("completeness", "correctness", "coherence"):
        info = (data.get("dimensions") or {}).get(dim, {})
        lines.append(f"| {dim.title()} | {info.get('status', 'unknown')} | {info.get('summary', '')} |")
    lines.append("")
    lines.append(f"Final assessment: **{data.get('final_assessment', 'unknown')}**")
    for severity in ("CRITICAL", "WARNING", "SUGGESTION"):
        lines += ["", f"## {severity}"]
        issues = [i for i in data.get("issues", []) if i.get("severity") == severity]
        if not issues:
            lines.append("None.")
            continue
        for issue in issues:
            loc = f" ({issue.get('file')}:{issue.get('line')})" if issue.get("file") and issue.get("line") else ""
            lines.append(f"- **{issue.get('dimension')}**: {issue.get('summary')}{loc}")
            lines.append(f"  Evidence: {issue.get('evidence')}")
            lines.append(f"  Recommendation: {issue.get('recommendation')}")
            if issue.get("rationale"):
                lines.append(f"  Rationale: {issue.get('rationale')}")
            if issue.get("follow_up"):
                lines.append(f"  Follow-up: {issue.get('follow_up')}")
    lines += ["", "## Commands Run"]
    if not data.get("commands_run"):
        lines.append("None recorded.")
    for command in data.get("commands_run", []):
        lines.append(f"- `{command.get('command')}` -> exit {command.get('exit_code')}: {command.get('summary', '')}")
    if data.get("skipped_checks"):
        lines += ["", "## Skipped Checks"]
        for skipped in data["skipped_checks"]:
            lines.append(f"- {skipped.get('name')}: {skipped.get('reason')}")
    if data.get("advisory_judge") is not None:
        lines += ["", "## Advisory judge", "Advisory only; acceptance remains deterministic.",
                  "```json", json.dumps(data["advisory_judge"], sort_keys=True, indent=2), "```"]
    return "\n".join(lines) + "\n"


def write_report(report: VerificationReport, reports_root: Path) -> tuple[Path, Path]:
    report_dir = reports_root / report.spec_id
    report_dir.mkdir(parents=True, exist_ok=True)
    data = report.to_dict()
    json_path = report_dir / "verification.json"
    md_path = report_dir / "verification.md"
    tmp_json = json_path.with_suffix(".json.tmp")
    tmp_md = md_path.with_suffix(".md.tmp")
    tmp_json.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp_md.write_text(render_markdown(data), encoding="utf-8")
    os.replace(tmp_json, json_path)
    os.replace(tmp_md, md_path)
    return json_path, md_path


def load_report(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def completion_gate(report_json: Path, *, override_reason_file: Path | None = None) -> tuple[bool, list[str]]:
    if not report_json.exists():
        return False, [f"verification report missing: {report_json}"]
    data = load_report(report_json)
    errors = validate_report_dict(data)
    if errors:
        return False, errors
    if data.get("final_assessment") == "fail":
        critical = [i.get("summary", "critical issue") for i in data.get("issues", []) if i.get("severity") == "CRITICAL"]
        return False, ["verification has CRITICAL issue(s): " + "; ".join(critical)]
    warnings = [i for i in data.get("issues", []) if i.get("severity") == "WARNING" and not (i.get("rationale") or i.get("follow_up"))]
    if warnings:
        return False, ["WARNING issue lacks rationale/follow_up: " + warnings[0].get("summary", "warning")]
    if data.get("final_assessment") == "pass_with_warnings" and override_reason_file and not override_reason_file.exists():
        return False, [f"warning acceptance requires override reason file: {override_reason_file}"]
    if report_json.parent.parent.name == "reports":
        import findings_ledger
        try:
            findings_ledger.require_terminal_clear(
                report_json.parent.parent.parent / "metrics" / findings_ledger.FILENAME, data["spec_id"])
        except (OSError, findings_ledger.FindingsError) as exc:
            return False, [str(exc)]
    return True, []


PREFLIGHT_DIGEST_RECORD_DIRS = (
    "canonical/metrics", ".nightshift/metrics", "metrics",
)


class PreflightDigestRefusal(ValueError):
    """The out-of-band digest record cannot be used; ``reason`` is the stable name."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def recorded_preflight_digest(
    source_repository: Path, *, spec_id: str, head_ref: str,
) -> str | None:
    """Return the digest preflight recorded out of band, or None when no record exists.

    SPEC-390-002-002: read only from the parent-private, untracked record under
    ``<metrics_dir>/_wip/preflight-digests/`` -- never from the spec, a report or
    any committed file. A record for a different head, or an unreadable one, is a
    refusal with a named reason rather than a silent fallback.
    """
    root = source_repository.resolve()
    name = f"{normalise_spec_identity(spec_id)}.json"
    record_path = next(
        (
            candidate
            for candidate in (root / rel / "_wip" / "preflight-digests" / name
                              for rel in PREFLIGHT_DIGEST_RECORD_DIRS)
            if candidate.is_file() and not candidate.is_symlink()
        ),
        None,
    )
    if record_path is None:
        return None
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
        recorded_head = record["repository_head"]
        digest = record["result_sha256"]
        valid = (
            record.get("spec_id") == spec_id
            and isinstance(recorded_head, str) and GIT_OBJECT_ID_RE.fullmatch(recorded_head)
            and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise PreflightDigestRefusal("preflight_digest_record_invalid") from None
    if not valid:
        raise PreflightDigestRefusal("preflight_digest_record_invalid")
    try:
        resolved_head = _run_git(root, "rev-parse", "--verify", f"{head_ref}^{{commit}}").strip()
    except Exception:  # noqa: BLE001 - any resolution failure is a named refusal
        raise PreflightDigestRefusal("preflight_digest_head_unresolvable") from None
    if recorded_head != resolved_head:
        raise PreflightDigestRefusal("preflight_digest_head_mismatch")
    return digest


# ---------------------------------------------------------------------------
# SPEC-NS-KIT-002-001: suite-sample wrapper and per-project throughput report.
# ---------------------------------------------------------------------------

_PYTEST_COUNT_RE = _native_evidence._PYTEST_COUNT_RE if _native_evidence is not None else (re.compile('(\\d+) (passed|failed|skipped|errors?)\\b'))
_UNITTEST_RAN_RE = _native_evidence._UNITTEST_RAN_RE if _native_evidence is not None else (re.compile('^Ran (\\d+) tests? in ', re.M))
_UNITTEST_SKIP_RE = _native_evidence._UNITTEST_SKIP_RE if _native_evidence is not None else (re.compile('skipped=(\\d+)'))
_XCODE_EXECUTED_RE = _native_evidence._XCODE_EXECUTED_RE if _native_evidence is not None else (re.compile('Executed (\\d+) tests?, with (?:(\\d+) tests? skipped and )?\\d+ failures? \\(\\d+ unexpected\\) in [0-9.]+ \\(([0-9.]+)\\) seconds'))
_NS_PHASE_RE = _native_evidence._NS_PHASE_RE if _native_evidence is not None else (re.compile('^NS-PHASE (\\w+)=([0-9]+(?:\\.[0-9]+)?)\\s*$', re.M))
_IOS_PHASE_KEYS = _native_evidence._IOS_PHASE_KEYS if _native_evidence is not None else (('simulator_create_s', 'simulator_boot_s', 'build_for_testing_s', 'test_execution_s'))


def parse_suite_output(output: str, *, xcode: bool = False) -> dict[str, Any]:
    """Best-effort executed/skipped counts and iOS phases; unknown stays `unavailable`."""

    return _evidence_codec().parse_suite_output(output, xcode=xcode)


def preflight_verification_destinations(*, metrics_dir: Path, output_dir: Path | None,
                                       read_only_arms: Iterable[Path] = (),
                                       temporary_dir: Path | None = None,
                                       environment: Mapping[str, str] | None = None) -> dict[str, str]:
    """Resolve every actual sink before mkdir, setup, spool or native execution."""

    from nightshift_verification.native_context import preflight_verification_destinations as implementation
    return implementation(metrics_dir=metrics_dir, output_dir=output_dir, read_only_arms=read_only_arms, temporary_dir=temporary_dir, environment=environment)


def _verification_launch_admission(repository: Path, *, spec_id: str, run_id: str, command: str,
                                   arm: str, action: str, action_id: str, phase: str,
                                   spec_path: str | None = None, source_ref: str = 'HEAD',
                                   context: Mapping[str, Any] | None = None,
                                   binding: Path | None = None,
                                   environment: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    from nightshift_verification.native_context import _verification_launch_admission as implementation
    return implementation(repository, spec_id=spec_id, run_id=run_id, command=command, arm=arm, action=action, action_id=action_id, phase=phase, spec_path=spec_path, source_ref=source_ref, context=context, binding=binding, environment=environment)


def run_suite_sample(command: list[str], *, spec_id: str, arm: str, suite: str, sample: int, metrics_dir: Path, xcode: bool=False, output_dir: Path | None=None, heavy: bool=False, lease_store: Any=None, heavy_config: Mapping[str, Any] | None=None, economics_context: Mapping[str, Any] | None=None, economics_binding: Path | None=None, read_only_arms: Iterable[Path]=(), temporary_dir: Path | None=None, native_timeout_s: float | None=None, dispatch_plan: Mapping[str, Any] | None=None, source_review: Mapping[str, Any] | None=None) -> int:
    from nightshift_verification.native_backend import run_suite_sample as implementation
    from nightshift_verification.native_backend import SampleServices
    services = SampleServices(preflight_verification_destinations=preflight_verification_destinations, _verification_launch_admission=_verification_launch_admission, _suite_sample_stem=_suite_sample_stem, verification_environment_setup=verification_environment_setup, persist_private=persist_private, _run_suite_sample=_run_suite_sample, _record_gate_wait=_record_gate_wait, load_heavy_config=load_heavy_config, is_heavy_command=is_heavy_command, CoordinatorLeaseStore=CoordinatorLeaseStore, lease_session_id=lease_session_id, heavy_suite_lease=heavy_suite_lease, resolve_kit_root=resolve_kit_root)
    return implementation(command, spec_id=spec_id, arm=arm, suite=suite, sample=sample, metrics_dir=metrics_dir, xcode=xcode, output_dir=output_dir, heavy=heavy, lease_store=lease_store, heavy_config=heavy_config, economics_context=economics_context, economics_binding=economics_binding, read_only_arms=read_only_arms, temporary_dir=temporary_dir, native_timeout_s=native_timeout_s, dispatch_plan=dispatch_plan, source_review=source_review, services=services)


def _record_gate_wait(metrics_dir: Path, spec_id: str, waited_s: float) -> None:
    from nightshift_verification.native_backend import _record_gate_wait as implementation
    return implementation(metrics_dir, spec_id, waited_s)


class _SuiteSampleSpool:
    """Lazy compatibility adapter for the sole durable capture implementation."""

    def __init__(self, root: Path, stem: str):
        from nightshift_verification.native_capture import SuiteSampleSpool
        self._spool = SuiteSampleSpool(root, stem, persist_private=persist_private)

    def __getattr__(self, name):
        return getattr(self._spool, name)

    def write_raw(self, data):
        return self._spool.write_raw(data)

    def sync_raw(self):
        return self._spool.sync_raw()

    def append(self, record):
        return self._spool.append(record)

    def publish(self, suffix, text=None):
        return self._spool.publish(suffix, text)

    def close(self):
        return self._spool.close()


def _prepare_suite_sample_spool(root: Path, stem: str):
    from nightshift_verification.native_capture import prepare_spool
    return prepare_spool(root, stem, spool_factory=_SuiteSampleSpool)


def _suite_sample_stem(spec_id: str, arm: str, suite: str, sample: int) -> str:
    from nightshift_verification.native_capture import sample_stem
    return sample_stem(spec_id, arm, suite, sample)


def _run_suite_sample(
    command: list[str], *, spec_id: str, arm: str, suite: str, sample: int,
    metrics_dir: Path, xcode: bool, output_dir: Path | None,
    economics_context: Mapping[str, Any] | None = None, economics_binding: Path | None = None,
    read_only_arms: Iterable[Path] = (), temporary_dir: Path | None = None,
    native_timeout_s: float | None = None,
    dispatch_plan: Mapping[str, Any] | None = None, source_review: Mapping[str, Any] | None = None,
) -> int:
    from nightshift_verification.native_capture import CaptureServices, run_sample
    from record_metrics import append_timing_record
    services = CaptureServices(
        capture_verifier_footprint=capture_verifier_footprint,
        preflight_verification_destinations=preflight_verification_destinations,
        verification_launch_admission=_verification_launch_admission,
        prepare_spool=_prepare_suite_sample_spool, utc_now=utc_now,
        bounded_summary=bounded_summary, append_timing_record=append_timing_record)
    return run_sample(command, services=services, spec_id=spec_id, arm=arm,
        suite=suite, sample=sample, metrics_dir=metrics_dir, xcode=xcode,
        output_dir=output_dir, economics_context=economics_context,
        economics_binding=economics_binding, read_only_arms=read_only_arms,
        temporary_dir=temporary_dir, native_timeout_s=native_timeout_s,
        dispatch_plan=dispatch_plan, source_review=source_review)


def _distribution(values: list[float]) -> dict[str, Any] | str:
    if not values:
        return "unavailable"
    import statistics

    ordered = sorted(values)
    p90 = ordered[min(len(ordered) - 1, max(0, -(-len(ordered) * 9 // 10) - 1))]
    return {
        "n": len(ordered), "min": ordered[0], "median": statistics.median(ordered),
        "p90": p90, "max": ordered[-1],
    }


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _default_project_label(metrics_dir: Path) -> str:
    resolved = metrics_dir.resolve()
    if resolved.name == "metrics":
        parent = resolved.parent
        return parent.parent.name if parent.name == ".nightshift" else parent.name
    return resolved.name


def _collect_lane_events(metrics_dir: Path) -> list[dict[str, Any]]:
    """SPEC-NS-KIT-108: `lane_recorded` events from the run streams beside a metrics dir."""
    runs = metrics_dir.resolve().parent / "runs"
    if not runs.is_dir():
        return []
    try:
        from loop_events import load_events
    except ImportError:  # a copy of this module run without its sibling cannot read lanes
        return []

    found: list[dict[str, Any]] = []
    for events_file in sorted(runs.glob("*/events.jsonl")):
        found += [e for e in load_events(events_file) if e.get("event") == "lane_recorded"]
    return found


def _summarize_lanes(events: list[dict[str, Any]]) -> dict[str, Any]:
    lanes: dict[str, dict[str, Any]] = {}
    for event in events:
        lane = event.get("lane")
        if lane not in ("small", "full"):
            continue
        bucket = lanes.setdefault(lane, {"runs": 0, "values": {}, "reasons": {}})
        bucket["runs"] += 1
        for name in ("parent_tool_calls", "worker_wall_s", "verifier_wall_s", "verifier_dispatches"):
            if _is_number(event.get(name)):
                bucket["values"].setdefault(name, []).append(event[name])
        for reason in event.get("redispatch_reasons") or []:
            bucket["reasons"][reason] = bucket["reasons"].get(reason, 0) + 1
    return {
        lane: {
            "runs": b["runs"],
            **{name: _distribution(b["values"].get(name, []))
               for name in ("parent_tool_calls", "worker_wall_s", "verifier_wall_s", "verifier_dispatches")},
            "redispatch_reasons": dict(sorted(b["reasons"].items())),
        }
        for lane, b in sorted(lanes.items())
    }


def _delivery_receipt_observations(raw: dict, kind: str, source: dict) -> list[dict]:
    """Read supported receipt fields without converting them into new emitted events."""
    import hashlib
    base = {key: raw.get(key) for key in ('repository_id', 'project_id', 'spec_id', 'run_id', 'attempt_id', 'action_id')}
    digest = hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()
    base.update(event='delivery_observed', observation_id=digest, observation_origin='receipt',
                source_receipt_digest=digest)
    if kind == 'terminal':
        rows = []
        if raw.get('decision') == 'done':
            rows.append({**base, 'stage': 'candidate_accepted', 'admissibility_outcome': 'accepted'})
            if raw.get('projection') in {'completed', 'metadata_completed'}:
                rows.append({**base, 'observation_id': digest + ':projection', 'stage': 'projection_complete'})
        elif raw.get('decision') == 'blocked':
            rows.append({**base, 'settlement_outcome': 'failed'})
        if raw.get('integration_outcome') == 'accepted':
            rows.append({**base, 'observation_id': digest + ':integration', 'stage': 'integrated'})
        return rows or [base]
    if kind == 'native':
        native = raw.get('retained_native', raw)
        if not isinstance(native, dict) or native.get('kind') != 'native':
            raise ValueError('unsupported native receipt')
        code = native.get('native_exit_code')
        outcome = 'passed' if code == 0 and not isinstance(code, bool) else 'failed' if isinstance(code, int) and not isinstance(code, bool) else 'unknown'
        return [{**base, 'product_outcome': outcome,
            'native_created_at': native.get('created'), 'native_age_s': native.get('native_age_s'),
            'measurements': {'native_seconds': native.get('wall_s')},
            'started_at': native.get('started_at'), 'ended_at': native.get('ended_at')}]
    if kind == 'activity':
        return [{**base, 'started_at': raw.get('started_at'), 'ended_at': raw.get('ended_at'),
                 'measurements': {'parent_tool_calls': raw.get('parent_tool_calls')}}]
    if kind == 'dispatch':
        offer = raw.get('ledger_baseline')
        return [{**base, 'action_id': raw.get('action_id') or 'baseline-reuse',
                 'source_receipt_digest': offer.get('record_digest') if isinstance(offer, dict) else None,
                 'disposition': 'offered' if isinstance(offer, dict) and offer.get('status') == 'matched' else 'not_offered',
                 'reason_code': 'missing_transport' if offer is None else offer.get('reason') if isinstance(offer, dict) else None}]
    if kind == 'release':
        row = base
        if raw.get('status') == 'completed' and isinstance(source.get('manifest_path'), (str, Path)):
            import release_handoff
            manifest_path = Path(source['manifest_path'])
            if manifest_path.is_symlink() or manifest_path.stat().st_size > 2 * 1024 * 1024:
                raise ValueError('unbounded manifest')
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
            canonical = Path(source['canonical_root']) if source.get('canonical_root') else None
            if not release_handoff.validate_positive_delivery(raw, spec_id=str(raw.get('spec_id', '')),
                                                               manifest=manifest, canonical=canonical):
                row = {**base, 'stage': 'released'}
        return [row]
    raise ValueError('unsupported receipt kind')


def build_delivery_observation_report(sources: list[dict]) -> dict[str, Any]:
    """Read declared local receipts; no discovery, store construction or eligibility call."""
    from loop_events import normalize_delivery_observation
    import verification_economics as economics
    import re
    observations, demands, unjoinable = {}, {}, []
    observation_conflicts, demand_conflicts = set(), set()
    duplicate_count = 0
    complete_populations = []
    lineage_links = set()
    released_proofs = set()
    population_unknown = False
    def reject(code):
        unjoinable.append({'reason_code': code})
    def group(row):
        return tuple(row.get(key) for key in ('repository_id', 'project_id', 'spec_id', 'run_id', 'attempt_id'))
    def associated(row, source):
        row = dict(row)
        for key in ('repository_id', 'project_id'):
            explicit = source.get(key)
            if explicit is not None and row.get(key) not in (None, explicit):
                reject('source_identity_conflict')
                return None
            if row.get(key) is None:
                row[key] = explicit
        return row
    if len(sources) > 64:
        reject('source_limit')
        sources = sources[:64]
        population_unknown = True
    for source in sources:
        if not isinstance(source, dict) or not isinstance(source.get('kind'), str) or source.get('kind') not in {'events', 'economics', 'fresh_main', 'dispatch', 'terminal', 'terminal_store', 'native', 'activity', 'release'}:
            reject('unsupported_source')
            population_unknown = True
            continue
        kind = source['kind']
        try:
            path = Path(source['path'])
            if path.is_symlink() or (kind != 'terminal_store' and path.stat().st_size > 2 * 1024 * 1024):
                raise ValueError('unbounded source')
            if kind == 'terminal_store':
                import status_store
                spec_ids = source.get('spec_ids')
                if not isinstance(spec_ids, list) or len(spec_ids) > 256 or not all(isinstance(s, str) for s in spec_ids):
                    raise ValueError('explicit bounded spec identities required')
                states = status_store.read_terminal_projection_diagnostics_readonly(path, spec_ids)
                if not states:
                    raise ValueError('terminal evidence unavailable')
                items = [{**state, 'spec_id': spec_id} for spec_id, state in states.items()]
                kind = 'terminal'
            else:
                text = path.read_text(encoding='utf-8')
                items = [json.loads(line) for line in text.splitlines() if line.strip()] if kind == 'events' else json.loads(text)
            items = items if isinstance(items, list) else [items]
            if len(items) > 10000:
                raise ValueError('unbounded population')
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            reject('malformed_source')
            if kind in {'economics', 'fresh_main'}:
                population_unknown = True
            continue
        if kind in {'economics', 'fresh_main', 'dispatch'}:
            population = normalize_delivery_observation({
                'repository_id': source.get('repository_id'), 'project_id': source.get('project_id'),
                'spec_id': 'POPULATION', 'run_id': 'POPULATION', 'observation_id': 'population'})
            if population is None:
                reject('missing_population_identity')
                population_unknown = True
            elif source.get('population_complete') is True:
                complete_populations.append({'kind': kind, 'repository_id': population['repository_id'],
                    'project_id': population['project_id'], 'retained_records': len(items)})
            else:
                population_unknown = True
        if kind == 'dispatch':
            for raw in items:
                offer = raw.get('ledger_baseline') if isinstance(raw, dict) else None
                context = associated(raw, source) if isinstance(raw, dict) else None
                action = raw.get('action_id') or 'baseline-reuse' if isinstance(raw, dict) else None
                probe = normalize_delivery_observation({**(context or {}), 'action_id': action, 'observation_id': action})
                if probe is None or not isinstance(offer, dict) or not isinstance(offer.get('status'), str) or offer.get('status') not in {'matched', 'not_matched'}:
                    reject('dispatch_population_unavailable')
                    population_unknown = True
                    continue
                receipt = offer.get('record_digest')
                receipt = receipt if isinstance(receipt, str) and re.fullmatch(r'[a-f0-9]{64}', receipt) else None
                key = (*group(probe), action)
                value = {'eligible': offer['status'] == 'matched', 'source_receipt_digest': receipt}
                if key in demands and demands[key] != value:
                    demand_conflicts.add(key)
                else:
                    demands[key] = value
        if kind not in {'events', 'economics', 'fresh_main'}:
            adapted = []
            for raw in items:
                try:
                    if not isinstance(raw, dict):
                        raise ValueError('receipt object required')
                    converted = _delivery_receipt_observations(raw, kind, source)
                    for row in converted:
                        if row.get('stage') == 'released':
                            released_proofs.add(row['observation_id'])
                    adapted.extend(converted)
                except (OSError, ValueError, TypeError, KeyError, RecursionError):
                    reject('malformed_optional_receipt')
            items, kind = adapted, 'events'
        for raw in items:
            if kind == 'events':
                if isinstance(raw, dict) and raw.get('event') == 'lane_recorded':
                    reject('legacy_lane_identity_unavailable')
                    continue
                if isinstance(raw, dict) and raw.get('event') != 'delivery_observed':
                    continue
                row = associated(raw, source) if isinstance(raw, dict) else None
                row = normalize_delivery_observation(row)
                if row is None:
                    reject('missing_observation_identity')
                    continue
                key = (row['repository_id'], row['project_id'], row['observation_id'])
                if key in observations:
                    if observations[key] != row:
                        observation_conflicts.add(key)
                    else:
                        duplicate_count += 1
                else:
                    observations[key] = row
            else:
                if kind == 'economics':
                    record = raw.get('verification_economics') if isinstance(raw, dict) else None
                    if not isinstance(record, dict) or record.get('schema_version') != economics.SCHEMA or record.get('record_digest') != economics._digest({k: v for k, v in record.items() if k != 'record_digest'}):
                        reject('invalid_demand_receipt')
                        population_unknown = True
                        continue
                    proposal = record.get('proposal')
                    action = proposal.get('action_id') if isinstance(proposal, dict) else None
                    context = associated(record, source)
                    reuse = record.get('reuse')
                else:
                    record = raw.get('delivery_demand') if isinstance(raw, dict) else None
                    core = {k: v for k, v in raw.items() if k != 'delivery_demand'} if isinstance(raw, dict) else {}
                    core_digest = hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()
                    if not isinstance(record, dict) or record.get('demand_receipt_digest') != core_digest or record.get('eligibility') is not core.get('reuse') or record.get('source_receipt_digest') != core.get('record_digest'):
                        reject('invalid_demand_receipt')
                        population_unknown = True
                        continue
                    action = record.get('action_id')
                    context = associated(record, source)
                    reuse = {'eligible': record.get('eligibility'), 'record_digest': record.get('source_receipt_digest')}
                probe = normalize_delivery_observation({**(context or {}), 'observation_id': action})
                if context is None or probe is None or not isinstance(reuse, dict) or not isinstance(reuse.get('eligible'), bool):
                    reject('missing_demand_identity')
                    population_unknown = True
                    continue
                lineage = record.get('lineage')
                if isinstance(lineage, list) and lineage and lineage[0] == probe['spec_id']:
                    for parent in lineage[1:]:
                        valid = normalize_delivery_observation({**probe, 'spec_id': parent})
                        if valid is not None and parent != probe['spec_id']:
                            lineage_links.add((probe['repository_id'], probe['project_id'], probe['spec_id'], parent))
                key = (*group(probe), action)
                receipt = reuse.get('record_digest')
                receipt = receipt if isinstance(receipt, str) and re.fullmatch(r'[a-f0-9]{64}', receipt) else None
                demand = {'eligible': reuse['eligible'], 'source_receipt_digest': receipt}
                if key in demands and demands[key] != demand:
                    demand_conflicts.add(key)
                else:
                    demands[key] = demand
    for key in observation_conflicts:
        observations.pop(key, None)
        reject('observation_identity_conflict')
    for key in demand_conflicts:
        demands.pop(key, None)
        reject('demand_identity_conflict')
        population_unknown = True
    groups = {}
    stages = ('ready_restored', 'candidate_accepted', 'integrated', 'projection_complete', 'released')
    def bucket(key):
        if key not in groups:
            groups[key] = {**dict(zip(('repository_id', 'project_id', 'spec_id', 'run_id', 'attempt_id'), key)),
                'stages': {stage: None for stage in stages}, 'observations': [],
                'outcomes': {domain: [] for domain in ('product', 'diagnostic', 'admissibility', 'settlement')}}
        return groups[key]
    matched_demands, consumed, fallback_count, avoided = set(), set(), 0, []
    for key in demands:
        bucket(key[:5])
    for row in sorted(observations.values(), key=lambda r: r['observation_id']):
        record = bucket(group(row))
        record['observations'].append(row)
        # A lane event claiming release is not independent release proof.
        if row['stage'] and (row['stage'] != 'released' or row['observation_id'] in released_proofs):
            record['stages'][row['stage']] = True
        for domain in record['outcomes']:
            value = row[domain + '_outcome']
            if value and value not in record['outcomes'][domain]:
                record['outcomes'][domain].append(value)
                record['outcomes'][domain].sort()
        key = (*group(row), row['action_id'])
        demand = demands.get(key)
        if demand is not None and demand['eligible'] and row['observation_origin'] == 'emitted':
            matched_demands.add(key)
        if row['disposition'] == 'consumed':
            if demand and demand['eligible'] and row['source_receipt_digest'] is not None and row['source_receipt_digest'] == demand['source_receipt_digest']:
                consumed.add(row['source_receipt_digest'])
                if row['source_native_seconds'] is not None:
                    avoided.append(row['source_native_seconds'])
            else:
                reject('consumption_receipt_not_matched')
        if row['disposition'] == 'native_fallback':
            fallback_count += 1
    known = bool(complete_populations) and not population_unknown
    records = [groups[key] for key in sorted(groups, key=lambda values: tuple(value or '' for value in values))]
    return {'schema_version': '1.0.0', 'records': records, 'duplicate_observations': duplicate_count,
        'lineage_links': [dict(zip(('repository_id', 'project_id', 'spec_id', 'parent_spec_id'), link)) for link in sorted(lineage_links)],
        'unjoinable': sorted(unjoinable, key=lambda item: item['reason_code']),
        'coverage': {'eligible': sum(d['eligible'] for d in demands.values()) if known else None,
            'observed': len(matched_demands) if known else None,
            'source_population': 'declared_complete_supported_demands' if known else 'unknown',
            'sample_state': 'population_unknown' if not known else 'no_samples' if not any(d['eligible'] for d in demands.values()) else 'observed',
            'populations': sorted(complete_populations, key=lambda item: json.dumps(item, sort_keys=True))},
        'consumed_receipts': sorted(consumed), 'native_fallbacks': fallback_count,
        'avoided_runtime': {'kind': 'estimated', 'seconds': sum(avoided) if consumed and len(avoided) == len(consumed) else None}}


def build_throughput_report(sources: list[tuple[str, Path]], *, delivery_sources: list[dict] | None = None) -> dict[str, Any]:
    """Aggregate per-project verification distributions from metrics rows (R5).

    Rows lacking the SPEC-NS-KIT-002-001 fields are counted but contribute
    nothing to verification statistics; a statistic with no data is
    `unavailable`, never 0.
    """
    import yaml

    gathered: dict[str, dict[str, Any]] = {}
    lane_events: dict[str, list[dict[str, Any]]] = {}
    for label, directory in sources:
        fallback = label or _default_project_label(directory)
        lane_events.setdefault(fallback, []).extend(_collect_lane_events(directory))
        for path in sorted(directory.glob("*.yaml")):
            try:
                row = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError):
                continue
            if not isinstance(row, dict) or "task_id" not in row:
                continue
            project = str(row.get("project") or fallback)
            bucket = gathered.setdefault(project, {
                "rows": 0, "instrumented_rows": 0, "wall": [], "share": [], "dispatches": [],
                "reasons": {}, "arms": {},
            })
            bucket["rows"] += 1
            wall = None
            try:
                start = datetime.fromisoformat(str(row["started_at"]).replace("Z", "+00:00"))
                end = datetime.fromisoformat(str(row["completed_at"]).replace("Z", "+00:00"))
                if end >= start:
                    wall = (end - start).total_seconds()
                    bucket["wall"].append(wall)
            except (KeyError, ValueError, TypeError):
                pass
            block = row.get("verification")
            if not isinstance(block, dict):
                continue
            bucket["instrumented_rows"] += 1
            dispatches = [d for d in block.get("dispatches") or [] if isinstance(d, dict)]
            if dispatches:
                bucket["dispatches"].append(len(dispatches))
                if _is_number(block.get("duration_s")) and wall:
                    bucket["share"].append(block["duration_s"] / wall)
            for d in dispatches:
                reason = d.get("redispatch_reason")
                if reason:
                    bucket["reasons"][reason] = bucket["reasons"].get(reason, 0) + 1
            counts_by_pair: dict[tuple, int] = {}
            for s in block.get("suites") or []:
                if isinstance(s, dict) and s.get("arm"):
                    key = (str(s["arm"]), s.get("suite"))
                    counts_by_pair[key] = counts_by_pair.get(key, 0) + 1
            for (arm, _suite), count in counts_by_pair.items():
                bucket["arms"].setdefault(arm, []).append(count)
    projects = {}
    for project in sorted(set(lane_events) - set(gathered)):
        if lane_events[project]:
            gathered[project] = {"rows": 0, "instrumented_rows": 0, "wall": [], "share": [],
                                 "dispatches": [], "reasons": {}, "arms": {}}
    for project, b in sorted(gathered.items()):
        projects[project] = {
            "rows": b["rows"],
            "instrumented_rows": b["instrumented_rows"],
            "wall_s": _distribution(b["wall"]),
            "verification_share_of_wall": _distribution(b["share"]),
            "dispatches_per_spec": _distribution(b["dispatches"]),
            "redispatch_reasons": dict(sorted(b["reasons"].items())),
            "samples_per_arm": {arm: _distribution(v) for arm, v in sorted(b["arms"].items())},
        }
        lanes = _summarize_lanes(lane_events.get(project, []))
        if lanes:
            projects[project]["lanes"] = lanes
    if delivery_sources is None:
        delivery_sources = [{'kind': 'events', 'path': path} for _label, directory in sources
            for path in sorted((directory.resolve().parent / 'runs').glob('*/events.jsonl'))]
    return {"schema_version": 1, "projects": projects,
            "delivery_observations": build_delivery_observation_report(delivery_sources)}


def _fmt_distribution(value: Any, *, share: bool = False) -> str:
    if value == "unavailable":
        return "unavailable"

    def one(x: float) -> str:
        return f"{x:.0%}" if share else f"{x:g}"

    return (f"n={value['n']} min={one(value['min'])} median={one(value['median'])} "
            f"p90={one(value['p90'])} max={one(value['max'])}")


def render_throughput_report(data: dict[str, Any]) -> str:
    lines = ["# Verification throughput report", ""]
    for project, p in data["projects"].items():
        lines += [
            f"## {project}",
            f"- metrics rows: {p['rows']} (instrumented: {p['instrumented_rows']})",
            f"- wall time per row (s): {_fmt_distribution(p['wall_s'])}",
            f"- verification share of wall: {_fmt_distribution(p['verification_share_of_wall'], share=True)}",
            f"- dispatches per spec: {_fmt_distribution(p['dispatches_per_spec'])}",
            "- re-dispatch reasons: "
            + (", ".join(f"{k}={v}" for k, v in p["redispatch_reasons"].items()) or "none recorded"),
        ]
        arms = p["samples_per_arm"]
        if arms:
            lines += [f"- samples per arm ({arm}): {_fmt_distribution(v)}" for arm, v in arms.items()]
        else:
            lines.append("- samples per arm: unavailable")
        for lane, lv in p.get("lanes", {}).items():
            lines.append(f"- lane {lane}: runs={lv['runs']}")
            lines += [f"  - {name}: {_fmt_distribution(lv[name])}" for name in
                      ("parent_tool_calls", "worker_wall_s", "verifier_wall_s", "verifier_dispatches")]
            lines.append("  - re-dispatch reasons: "
                         + (", ".join(f"{k}={v}" for k, v in lv["redispatch_reasons"].items()) or "none recorded"))
        lines.append("")
    delivery = data.get('delivery_observations')
    if delivery is not None:
        coverage = delivery['coverage']
        eligible = coverage['eligible'] if coverage['eligible'] is not None else 'unknown'
        observed = coverage['observed'] if coverage['observed'] is not None else 'unknown'
        lines += ['## delivery observations',
            f"eligible={eligible} observed={observed} source_population={coverage['source_population']}",
            f"consumed_receipts={len(delivery['consumed_receipts'])} native_fallbacks={delivery['native_fallbacks']} unjoinable={len(delivery['unjoinable'])}",
            'avoided runtime is estimated; absent stages and measurements remain unknown.']
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# SPEC-223: parent context spend by verification lane, read from recorded telemetry.
#
# Read-only.  The method below is fixed in code (and in the spec) before any report is read, so a
# later reader cannot choose arms or thresholds after seeing the data.  Arm A = `lane: small`,
# arm B = `lane: full`, both independently verified; a run lacking a lane tag is never given an arm.
# ---------------------------------------------------------------------------

LANE_SPEND_METHOD: dict[str, Any] = {
    "arms": {"A": "lane: small", "B": "lane: full"},
    "admitted_resolution_kinds": [
        "implemented_verified_merged", "implemented_verified_remediated_merged", "verifier-dispatched",
    ],
    "min_n_per_arm": 5,
    "metric": "parent tool calls per run",
    "ratio_threshold": 0.7,
    "permutations": 10000,
    "permutation_seed": 223,
    "alpha": 0.05,
    "arm_b_comparability": "at most 4 ACs and at most one non-support scope.write path (SPEC-NS-KIT-108 rule)",
    "p_value": "two-sided permutation test on the difference of medians, (extreme + 1) / (permutations + 1)",
}
_LANE_KINDS = frozenset(LANE_SPEND_METHOD["admitted_resolution_kinds"])
_LANE_EXCLUSIONS = (
    "blocked", "reverted", "predates_lane_telemetry", "missing_lane_tag",
    "resolution_kind_not_independently_verified", "conflicting_counts", "missing_parent_tool_calls",
    "spec_not_lane_comparable",
)
_LANE_SUPPORT_PATH_RE = re.compile(
    r"^(?:canonical/|\.nightshift/)?(?:(?:tests|reports|specs|red-proofs|release-handoffs)/|CHANGELOG\.md$|release-manifest\.json$)"
)
_LANE_SPEC_ID_RE = re.compile(r"\b((?:SPEC|BUG)-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)\b")
_LANE_TRAILER_RE = re.compile(r"^(Nightshift-[A-Za-z-]+):\s*(.*?)\s*$")


def _lane_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value >= 0 and int(value) == value:
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _lane_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=check)


def collect_lane_trailers(repo: Path, rev: str) -> list[dict[str, Any]]:
    """One record per commit at or below `rev` that carries a tool-call or resolution-kind trailer."""
    out = _lane_git(
        repo, "log", rev, "--grep=^Nightshift-Parent-Tool-Calls", "--grep=^Nightshift-Resolution-Kind",
        "--format=%H%x1f%cI%x1f%s%x1f%B%x1e",
    ).stdout
    cutoff = _lane_cutoff(repo, rev)
    reverted: set[str] = set()
    for body in _lane_git(repo, "log", rev, "--grep=This reverts commit", "--format=%B%x1e").stdout.split("\x1e"):
        reverted.update(m[:8] for m in re.findall(r"This reverts commit ([0-9a-f]{7,40})", body))
    records = []
    for chunk in out.split("\x1e"):
        if not chunk.strip():
            continue
        sha, when, subject, body = (chunk.lstrip("\n").split("\x1f", 3) + ["", "", ""])[:4]
        trailers = {}
        for line in body.splitlines():
            match = _LANE_TRAILER_RE.match(line)
            if match:
                trailers[match.group(1)] = match.group(2)
        found = _LANE_SPEC_ID_RE.search(trailers.get("Nightshift-Spec-Id", "") or subject)
        if not found:
            continue
        records.append({
            "commit": sha[:8], "time": when, "subject": subject, "spec_id": found.group(1),
            "parent_tool_calls": _lane_int(trailers.get("Nightshift-Parent-Tool-Calls")),
            "resolution_kind": trailers.get("Nightshift-Resolution-Kind") or None,
            "blocker_class": trailers.get("Nightshift-Blocker-Class") or None,
            "run_id": trailers.get("Nightshift-Run-Id") or None,
            "reverted": any(sha.startswith(r) for r in reverted),
            "predates_lane": bool(cutoff) and _lane_git(repo, "merge-base", "--is-ancestor", sha, cutoff,
                                                         check=False).returncode == 0,
            "_sha": sha,
        })
    return records


def _lane_cutoff(repo: Path, rev: str) -> str | None:
    """The earliest commit that introduced the `lane_recorded` event (SPEC-NS-KIT-108)."""
    out = _lane_git(repo, "log", rev, "-S", "lane_recorded", "--format=%H", "--", "loop_events.py",
                    "canonical/loop_events.py", check=False).stdout.split()
    return out[-1] if out else None


def _lane_spec_file(specs_dir: Path, spec_id: str) -> Path | None:
    if not specs_dir.is_dir():
        return None
    for path in sorted(specs_dir.iterdir()):
        stem = path.name.rsplit(".", 1)[0]
        if stem == spec_id or (stem.startswith(spec_id + "-") and not stem[len(spec_id) + 1:][:1].isdigit()):
            return path
    return None


def lane_spec_shape(text: str) -> dict[str, Any]:
    """AC count and the non-support `scope.write` paths of a spec."""
    section = re.search(r"^## Acceptance Criteria\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
    acs = len(re.findall(r"^- \[[ xX]\] AC\d+", section.group(1), re.M)) if section else 0
    paths: list[str] = []
    lines = text.split("---", 2)[1].splitlines() if text.startswith("---") else []
    in_write = False
    for line in lines:
        if re.match(r"^\s+write:\s*$", line):
            in_write = True
        elif in_write and re.match(r"^\s*-\s+\S", line):
            paths.append(line.split("-", 1)[1].strip())
        elif in_write:
            break
    return {"ac_count": acs, "module_paths": [p for p in paths if not _LANE_SUPPORT_PATH_RE.match(p)]}


def _lane_events(runs_dir: Path | None) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    lanes: dict[str, list[dict]] = {}
    tokens: dict[str, list[dict]] = {}
    if runs_dir is None:
        return lanes, tokens
    from telemetry_state import event_files
    for events_file in event_files(runs_dir.parent):
        try:
            lines = events_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or not event.get("spec_id"):
                continue
            item = {**event, "_run": events_file.parent.name}
            if event.get("event") == "lane_recorded":
                lanes.setdefault(str(event["spec_id"]), []).append(item)
            elif event.get("event") == "token_usage":
                tokens.setdefault(str(event["spec_id"]), []).append(item)
    return lanes, tokens


def _lane_metrics(metrics_dir: Path | None) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    if metrics_dir is None:
        return rows
    try:
        import yaml
    except ImportError:
        return rows
    from telemetry_state import telemetry_roots
    paths = [path for root in telemetry_roots(metrics_dir.parent, "metrics") for path in root.glob("*.yaml")]
    for path in sorted(set(paths)):
        try:
            row = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        block = row.get("verification") if isinstance(row, dict) else None
        if isinstance(block, dict) and row.get("task_id"):
            rows[str(row["task_id"])] = block
    return rows


def _lane_runs(trailers: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group commits into runs: per spec and blocked/not-blocked; mark commits are the sources when present."""
    groups: dict[tuple[str, bool], list[dict]] = {}
    for rec in sorted(trailers, key=lambda r: (r["time"], r["commit"])):
        blocked = "blocked" in rec["subject"] or (rec.get("blocker_class") not in (None, "", "none", "absent"))
        groups.setdefault((rec["spec_id"], blocked), []).append({**rec, "_blocked": blocked})
    runs = []
    for key in sorted(groups):
        members = groups[key]
        marks = [m for m in members if re.search(r"\bmark \S+ (?:done|blocked)", m["subject"])]
        runs.append(marks or members)
    return runs


def _quartile_summary(values: list[float]) -> dict[str, Any]:
    import statistics

    ordered = sorted(values)
    low, _mid, high = statistics.quantiles(ordered, n=4, method="inclusive") if len(ordered) > 1 else (
        ordered[0], ordered[0], ordered[0])
    return {"median": round(statistics.median(ordered), 3), "iqr": [round(low, 3), round(high, 3)]}


def _permutation_p(a: list[float], b: list[float]) -> float:
    import random
    import statistics

    seed, count = LANE_SPEND_METHOD["permutation_seed"], LANE_SPEND_METHOD["permutations"]
    observed = abs(statistics.median(a) - statistics.median(b))
    rng, pool, extreme = random.Random(seed), list(a) + list(b), 0
    for _ in range(count):
        rng.shuffle(pool)
        if abs(statistics.median(pool[: len(a)]) - statistics.median(pool[len(a):])) >= observed - 1e-9:
            extreme += 1
    return round((extreme + 1) / (count + 1), 3)


def build_lane_spend_report(
    *, project: str, trailers: list[dict[str, Any]], runs_dir: Path | None, metrics_dir: Path | None,
    spec_reader: Any, rev: str | None = None,
) -> dict[str, Any]:
    lane_events, token_events = _lane_events(runs_dir)
    metrics = _lane_metrics(metrics_dir)
    commit_runs = _lane_runs(trailers)
    by_spec: dict[str, list[list[dict]]] = {}
    for members in commit_runs:
        by_spec.setdefault(members[0]["spec_id"], []).append(members)
    # Pair lane events to terminal runs from the newest end: the last event belongs to the last run.
    paired: dict[int, dict] = {}
    unpaired: list[tuple[str, dict]] = []
    for spec_id in sorted(set(by_spec) | set(lane_events)):
        runs, events = by_spec.get(spec_id, []), lane_events.get(spec_id, [])
        runs = sorted(runs, key=lambda m: m[-1]["time"])
        for index in range(1, max(len(runs), len(events)) + 1):
            run = runs[-index] if index <= len(runs) else None
            event = events[-index] if index <= len(events) else None
            if run is not None and event is not None:
                paired[id(run)] = event
            elif event is not None:
                unpaired.append((spec_id, event))
    rows: list[dict[str, Any]] = []
    units = [(m[0]["spec_id"], m, paired.get(id(m))) for m in commit_runs] + [(s, None, e) for s, e in unpaired]
    for spec_id, members, event in units:
        row = _lane_row(spec_id, members, event, token_events, metrics, spec_reader)
        rows.append(row)
    rows.sort(key=lambda r: (r["spec_id"], r["commit"] or "", r["run"] or ""))
    return _lane_verdict(project, rev, rows)


def _lane_row(spec_id, members, event, token_events, metrics, spec_reader) -> dict[str, Any]:
    sources: set[str] = set()
    conflicts: list[dict[str, Any]] = []
    latest = members[-1] if members else None
    row: dict[str, Any] = {
        "spec_id": spec_id, "commit": latest["commit"] if latest else None,
        "run": event["_run"] if event else None, "lane": None, "arm": None, "exclusion_reason": None,
        "resolution_kind": None, "parent_tool_calls": None, "ac_count": None, "verifier_dispatches": None,
        "verifier_wall_s": None, "redispatch_reasons": [], "parent_tokens": None,
    }
    calls: dict[str, int] = {}
    if members:
        sources.add("trailer")
        for m in members:
            value = _lane_int(m.get("parent_tool_calls"))
            if value is not None:
                calls.setdefault("trailer", value)
                if calls["trailer"] != value:
                    conflicts.append({"field": "parent_tool_calls", "values": {"trailer": calls["trailer"],
                                                                                 "trailer:" + m["commit"]: value}})
        row["resolution_kind"] = next((m["resolution_kind"] for m in reversed(members) if m.get("resolution_kind")), None)
    if event:
        sources.add("event:lane_recorded")
        row["lane"] = event.get("lane") if event.get("lane") in ("small", "full") else None
        value = _lane_int(event.get("parent_tool_calls"))
        if value is not None:
            calls["event"] = value
        row["verifier_dispatches"] = _lane_int(event.get("verifier_dispatches"))
        wall = event.get("verifier_wall_s")
        row["verifier_wall_s"] = round(wall, 3) if _is_number(wall) else None
        row["redispatch_reasons"] = sorted(event.get("redispatch_reasons") or [])
        measured = [t for t in token_events.get(spec_id, []) if t["_run"] == event["_run"] and t.get("role") == "parent"
                    and t.get("measurement_state") == "measured"
                    and _is_number(t.get("input_tokens")) and _is_number(t.get("output_tokens"))]
        if measured:
            sources.add("token_usage")
            row["parent_tokens"] = int(sum(t["input_tokens"] + t["output_tokens"] for t in measured))
    block = metrics.get(spec_id)
    if block is not None:
        sources.add("metrics")
        dispatches = [d for d in block.get("dispatches") or [] if isinstance(d, dict)]
        if row["verifier_dispatches"] is None and dispatches:
            row["verifier_dispatches"] = len(dispatches)
        elif dispatches and row["verifier_dispatches"] != len(dispatches):
            conflicts.append({"field": "verifier_dispatches",
                              "values": {"event": row["verifier_dispatches"], "metrics": len(dispatches)}})
        if row["verifier_wall_s"] is None and _is_number(block.get("duration_s")):
            row["verifier_wall_s"] = round(block["duration_s"], 3)
    seen = {k: v for k, v in calls.items() if not k.startswith("trailer:")}
    if len(set(seen.values())) > 1:
        conflicts = [c for c in conflicts if c["field"] != "parent_tool_calls"]
        conflicts.append({"field": "parent_tool_calls", "values": dict(sorted(seen.items()))})
    row["conflicts"] = conflicts
    row["parent_tool_calls"] = None if conflicts and any(c["field"] == "parent_tool_calls" for c in conflicts) \
        else next(iter(seen.values()), None)
    row["sources"] = sorted(sources)
    text = spec_reader(spec_id, latest)
    shape = lane_spec_shape(text) if text else None
    row["ac_count"] = shape["ac_count"] if shape else None
    row["exclusion_reason"] = _lane_exclusion(row, members, shape)
    if row["exclusion_reason"] is None:
        row["arm"] = "A" if row["lane"] == "small" else "B"
    row["_historical"] = row["exclusion_reason"] == "predates_lane_telemetry"
    return row


def _lane_exclusion(row, members, shape) -> str | None:
    if members and any(m["_blocked"] for m in members):
        return "blocked"
    if members and any(m.get("reverted") for m in members):
        return "reverted"
    if row["lane"] is None:
        if members and any(m.get("predates_lane") for m in members):
            return "predates_lane_telemetry"
        return "missing_lane_tag"
    if row["resolution_kind"] not in _LANE_KINDS:
        return "resolution_kind_not_independently_verified"
    if row["conflicts"]:
        return "conflicting_counts"
    if row["parent_tool_calls"] is None:
        return "missing_parent_tool_calls"
    if row["lane"] == "full" and (shape is None or shape["ac_count"] > 4 or len(shape["module_paths"]) > 1):
        return "spec_not_lane_comparable"
    return None


def _lane_verdict(project: str, rev: str | None, rows: list[dict[str, Any]]) -> dict[str, Any]:
    arms = {"A": [], "B": []}
    for row in rows:
        if row["arm"]:
            arms[row["arm"]].append(row["parent_tool_calls"])
    historical = [r for r in rows if r.pop("_historical")]
    kinds = [r for r in historical if r["resolution_kind"] in _LANE_KINDS and r["parent_tool_calls"] is not None]
    data: dict[str, Any] = {
        "schema_version": 1, "project": project, "rev": rev, "method": LANE_SPEND_METHOD,
        "min_n_per_arm": LANE_SPEND_METHOD["min_n_per_arm"],
        "arms": {k: {"n": len(v), "values": sorted(v)} for k, v in arms.items()},
        "runs": rows,
        "exclusion_counts": {r: sum(1 for x in rows if x["exclusion_reason"] == r) for r in _LANE_EXCLUSIONS},
        "historical_full_lane": {
            "n": len(kinds), "runs": [{k: r[k] for k in ("spec_id", "commit", "parent_tool_calls", "resolution_kind")}
                                      for r in kinds],
            **(_quartile_summary([r["parent_tool_calls"] for r in kinds]) if kinds else {}),
        },
    }
    if min(len(arms["A"]), len(arms["B"])) < LANE_SPEND_METHOD["min_n_per_arm"]:
        data["verdict"] = "insufficient data"
        return data
    for name in ("A", "B"):
        data["arms"][name].update(_quartile_summary(arms[name]))
    ratio = data["arms"]["A"]["median"] / data["arms"]["B"]["median"] if data["arms"]["B"]["median"] else None
    p_value = _permutation_p(arms["A"], arms["B"])
    data["effect"] = {"ratio": round(ratio, 3) if ratio is not None else None}
    data["p_value"] = p_value
    holds = ratio is not None and ratio <= LANE_SPEND_METHOD["ratio_threshold"] and p_value < LANE_SPEND_METHOD["alpha"]
    data["verdict"] = "holds" if holds else "does not hold"
    secondary: dict[str, Any] = {}
    for name in ("A", "B"):
        group = [r for r in rows if r["arm"] == name]
        reasons: dict[str, int] = {}
        for r in group:
            for reason in r["redispatch_reasons"]:
                reasons[reason] = reasons.get(reason, 0) + 1
        secondary[name] = {
            f: [r[f] for r in group if r[f] is not None]
            for f in ("verifier_dispatches", "verifier_wall_s", "parent_tokens")
        }
        secondary[name]["redispatch_reasons"] = dict(sorted(reasons.items()))
    data["secondary"] = secondary
    return data


def render_lane_spend_report(data: dict[str, Any]) -> str:
    m = data["method"]
    lines = [
        f"# Lane spend report: {data['project']}", "",
        f"Source revision: {data['rev'] or 'not git-backed'}", "",
        "## Method (pre-declared)", "",
        f"- Arms: A = {m['arms']['A']}, B = {m['arms']['B']}; both independently verified "
        f"({', '.join(m['admitted_resolution_kinds'])}).",
        f"- Arm B comparability: {m['arm_b_comparability']}.",
        f"- Minimum N: {m['min_n_per_arm']} admitted runs per arm; otherwise `insufficient data`.",
        f"- Metric: {m['metric']}. Holds when median(A) <= {m['ratio_threshold']} x median(B) and "
        f"p < {m['alpha']} ({m['p_value']}; {m['permutations']} permutations, seed {m['permutation_seed']}).",
        "", f"## Verdict: {data['verdict']}", "", "## Arms", "",
    ]
    for name in ("A", "B"):
        arm = data["arms"][name]
        line = f"- {name}: n={arm['n']} values={arm['values']}"
        if "median" in arm:
            line += f" median={arm['median']:g} iqr={arm['iqr'][0]:g}-{arm['iqr'][1]:g}"
        lines.append(line)
    if "effect" in data:
        lines.append(f"- ratio (A/B median): {data['effect']['ratio']}; p_value: {data['p_value']}")
        for name in ("A", "B"):
            sec = data["secondary"][name]
            lines.append(f"- secondary {name}: verifier_dispatches={sec['verifier_dispatches']} "
                         f"verifier_wall_s={sec['verifier_wall_s']} parent_tokens={sec['parent_tokens']} "
                         f"redispatch_reasons={sec['redispatch_reasons']}")
    hist = data["historical_full_lane"]
    lines += ["", "## Historical full-lane trailers (before lane telemetry; not an arm)", "",
              f"- n={hist['n']}" + (f" median={hist['median']:g} iqr={hist['iqr'][0]:g}-{hist['iqr'][1]:g}"
                                    if hist["n"] else "")]
    lines += ["", "## Exclusions", ""]
    lines += [f"- {reason}: {count}" for reason, count in data["exclusion_counts"].items()]
    lines += ["", "## Runs", "", "| spec | commit | lane | kind | calls | arm / exclusion | sources |", "| --- | --- | --- | --- | --- | --- | --- |"]
    for r in data["runs"]:
        lines.append(f"| {r['spec_id']} | {r['commit'] or '-'} | {r['lane'] or '-'} | {r['resolution_kind'] or '-'} | "
                     f"{r['parent_tool_calls'] if r['parent_tool_calls'] is not None else '-'} | "
                     f"{r['arm'] or r['exclusion_reason']} | {', '.join(r['sources'])} |")
    conflicts = [r for r in data["runs"] if r["conflicts"]]
    if conflicts:
        lines += ["", "## Conflicts", ""]
        lines += [f"- {r['spec_id']}: {json.dumps(c, sort_keys=True)}" for r in conflicts for c in r["conflicts"]]
    return "\n".join(lines) + "\n"


def lane_spend_main(args: argparse.Namespace) -> int:
    project = args.project or _default_project_label(args.metrics_dir)
    repo = args.git_repo
    if args.trailers_file is not None:
        try:
            trailers = [json.loads(ln) for ln in args.trailers_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except (OSError, ValueError) as exc:
            print(f"lane-spend-report: cannot read trailers file: {exc}", file=sys.stderr)
            return 2
        rev = None
    elif repo is not None:
        try:
            rev = _lane_git(repo, "rev-parse", args.rev).stdout.strip()
            trailers = collect_lane_trailers(repo, rev)
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"lane-spend-report: cannot read git history: {exc}", file=sys.stderr)
            return 2
    else:
        print("lane-spend-report requires --git-repo or --trailers-file", file=sys.stderr)
        return 2

    def spec_reader(spec_id: str, record: dict | None) -> str | None:
        if repo is not None and args.trailers_file is None and record and record.get("_sha"):
            for base in args.specs_dir_in_repo:
                names = _lane_git(repo, "ls-tree", "--name-only", record["_sha"], base + "/", check=False).stdout.split()
                for name in names:
                    stem = Path(name).name.rsplit(".", 1)[0]
                    if stem == spec_id or (stem.startswith(spec_id + "-") and not stem[len(spec_id) + 1:][:1].isdigit()):
                        shown = _lane_git(repo, "show", f"{record['_sha']}:{name}", check=False)
                        return shown.stdout if shown.returncode == 0 else None
            return None
        found = _lane_spec_file(args.specs_dir, spec_id) if args.specs_dir else None
        return found.read_text(encoding="utf-8") if found else None

    runs_dir = args.runs_dir if args.runs_dir is not None else args.metrics_dir.resolve().parent / "runs"
    data = build_lane_spend_report(project=project, trailers=trailers, runs_dir=runs_dir,
                                   metrics_dir=args.metrics_dir, spec_reader=spec_reader, rev=rev)
    text = json.dumps(data, indent=2, sort_keys=True) + "\n" if args.json else render_lane_spend_report(data)
    if args.out is not None:
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


# ---------------------------------------------------------------------------
# SPEC-NS-KIT-002-002: main test-status ledger.
#
# A git-tracked, identity-bound record of the per-test status of main. It lets the protocol
# run the full suite once, re-run only what a fix could affect, excuse a known failure only
# when it is exactly the same failure, and reuse a result only when every identity input
# provably matches. Design rule (X1): anything not proven to match -- identity, digest,
# coverage, staleness -- means no reuse; callers fall back to a real run. Every function fails
# closed; none turns uncertainty into a pass. Lives in this managed module so it ships with
# the kit (a separate module would need a nightshift-sync.py release-set entry).
# ---------------------------------------------------------------------------

LEDGER_SCHEMA_VERSION = _native_evidence.LEDGER_SCHEMA_VERSION if _native_evidence is not None else (1)
LEDGER_RELATIVE_PATH = _native_context.LEDGER_RELATIVE_PATH if _native_context is not None else ('.nightshift/test-status-ledger.json')
PROJECTED_RELATIVE_PATH = ".nightshift-ledger/baseline.json"
STATUSES = _native_evidence.STATUSES if _native_evidence is not None else (('pass', 'fail', 'flaky', 'unavailable'))
NON_PASS = _native_evidence.NON_PASS if _native_evidence is not None else (('fail', 'flaky', 'unavailable'))
DEFAULT_ENTRY_EXPIRY_DAYS = _native_evidence.DEFAULT_ENTRY_EXPIRY_DAYS if _native_evidence is not None else (30)
DEFAULT_RECEIPT_TTL_DAYS = _native_evidence.DEFAULT_RECEIPT_TTL_DAYS if _native_evidence is not None else (7)
LABELS = _native_evidence.LABELS if _native_evidence is not None else (('executed', 'reused'))
BUG_LINK_RE = _native_evidence.BUG_LINK_RE if _native_evidence is not None else (re.compile('^(?:BUG|SPEC)-[A-Za-z0-9][A-Za-z0-9-]*$'))
SHA256_RE = _native_evidence.SHA256_RE if _native_evidence is not None else (re.compile('^[0-9a-f]{64}$'))

# Paths whose change never alters what a test can observe: the spec corpus and
# run reports. Deliberately narrow; docs, config, resources and gate scripts all
# stay inside the identity.
_EXEMPT_RE = _native_context._EXEMPT_RE if _native_context is not None else (re.compile('^(?:canonical/|\\.nightshift/)?(?:specs|reports)/'))

# Changes that make "which tests are affected" unknowable, so a full run is
# forced (R4). Compared case-insensitively against the full relative path.
DEFAULT_FORCE_FULL_PATTERNS = _native_context.DEFAULT_FORCE_FULL_PATTERNS if _native_context is not None else (('*.xcodeproj/*', '*.pbxproj', '*.xcworkspace/*', '*.xcconfig', '*.plist', '*.entitlements', '*.xcassets/*', 'package.swift', 'package.resolved', 'podfile*', 'pyproject.toml', 'setup.py', 'setup.cfg', 'requirements*.txt', '*conftest.py', '*config.yaml', 'makefile', '*/resources/*', 'resources/*', '*helper*', '*lifecycle*', '*appdelegate*', '*persistence*', '*migration*'))
_TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:test_[^/]*\.py|[^/]*_test\.py|[^/]*Tests?\.swift|[^/]*Tests?\.m)$"
)


if _native_evidence is not None:
    LedgerError = _native_evidence.LedgerError
else:  # Static-only standalone inspection; native methods require the bundle.
    class LedgerError(ValueError):
        """The ledger or a record could not be built or trusted."""



try:
    from nightshift_verification.native_evidence import LedgerRefusal
except ImportError:  # Static-only standalone inspection; native calls require the bundle.
    class LedgerRefusal(LedgerError):
        """A bounded public reason; private paths/exception contents stay private."""

        def __init__(self, reason: str):
            self.reason = reason
            super().__init__(reason)



try:
    from nightshift_verification.native_ledger import _LedgerPromotionOwner
except ImportError:  # Static-only standalone inspection; native calls require the bundle.
    @dataclass(frozen=True)
    class _LedgerPromotionOwner:
        repository: Path
        run_id: str
        pid: int
        key: bytes = field(repr=False)
        # Process-local execution provenance, never serialized or worker-supplied.
        domain_receipts: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
        consumed_domain_receipts: set[str] = field(default_factory=set, repr=False, compare=False)



def _new_ledger_promotion_owner(repository: Path, run_id: str) -> _LedgerPromotionOwner:
    """Controller-only capability: never serialize it or give it to a worker."""

    from nightshift_verification.native_ledger import _new_ledger_promotion_owner as implementation
    return implementation(repository, run_id)


def _check_ledger_owner(owner, repository: Path) -> None:
    from nightshift_verification.native_ledger import _check_ledger_owner as implementation
    return implementation(owner, repository)


def ledger_promotion_binding(owner, repository: Path, spec_id: str, *,
                             decision: Mapping[str, Any], source: Mapping[str, Any],
                             pending: Mapping[str, Any], proof_kind: str = 'reused_head') -> dict:
    """Bind the existing decision/pending pair to its live integration owner."""
    _check_ledger_owner(owner, repository)
    body = {'schema_version': 1, 'spec_id': spec_id, 'run_id': owner.run_id,
            'owner_digest': sha256_hex(owner.key), 'proof_kind': proof_kind,
            'main_commit': _ledger_git(repository, 'rev-parse', 'HEAD').decode().strip(),
            'source_receipt_digest': source['receipt_digest'],
            'pending_receipt_digest': pending['receipt_digest'], 'decision': dict(decision)}
    return {**body, 'owner_mac': hmac.new(owner.key, canonical_json(body), hashlib.sha256).hexdigest()}


_LEDGER_TELEMETRY_ROOTS = _native_context._LEDGER_TELEMETRY_ROOTS if _native_context is not None else (('.nightshift/metrics/', '.nightshift/runs/', 'canonical/metrics/', 'canonical/runs/'))


def _ledger_telemetry_exempt(path: str, command: str, enabled: bool) -> bool:
    from nightshift_verification.native_context import _ledger_telemetry_exempt as implementation
    return implementation(path, command, enabled)


_RUNNER_UNDECLARED = object()


def ledger_identity_extras(extras: Any = None, *, command: Any = None,
                           suites: Iterable[str] | None = None,
                           exclude_kit_telemetry: bool | None = None,
                           runner_kind: Any = _RUNNER_UNDECLARED) -> dict[str, Any]:
    """One command/config binding for handoff, head, main and ledger promotion.

    SPEC-NS-KIT-347: `runner_kind` is a configured `commands.test_runner`; pass it only when
    the key is present. An unsupported or empty value is refused, never ignored.
    """
    if extras is None:
        extras = {}
    if not isinstance(extras, Mapping):
        raise LedgerRefusal('identity_file_unreadable')
    if extras.get('_ledger_identity_error'):
        raise LedgerRefusal('identity_file_unreadable')
    result = dict(extras)
    assigned = tuple(str(value).strip() for value in suites) if suites is not None else (() if command is None else (str(command).strip(),))
    declared = result.get('command')
    if declared is not None and not isinstance(declared, str):
        raise LedgerRefusal('identity_command_mismatched')
    declared = declared.strip() if declared else ''
    if assigned:
        if len(assigned) != 1 or not assigned[0]:
            raise LedgerRefusal('identity_command_missing')
        if declared and declared != assigned[0]:
            raise LedgerRefusal('identity_command_mismatched')
        declared = assigned[0]
    if not declared:
        raise LedgerRefusal('identity_command_missing')
    result['command'] = declared
    if exclude_kit_telemetry is not None:
        result['exclude_kit_telemetry'] = exclude_kit_telemetry
    if type(result.get('exclude_kit_telemetry', True)) is not bool:
        raise LedgerRefusal('identity_policy_invalid')
    if runner_kind is not _RUNNER_UNDECLARED:
        if runner_kind is None:
            raise LedgerRefusal('unsupported_runner_kind')
        if result.get('runner_kind', runner_kind) != runner_kind:
            raise LedgerRefusal('identity_runner_mismatched')
        result['runner_kind'] = runner_kind
    if 'runner_kind' in result and _ledger_runner_kind(result['runner_kind']) is None:
        raise LedgerRefusal('unsupported_runner_kind')
    if '_suite' in result:
        _check_suite_extras(result['_suite'])
    return result


# --------------------------------------------------------------------------- multi-suite identity (SPEC-NS-KIT-348)
# A list-form commands.test gives every declared suite its own ledger, its own
# transport records and its own identity. The suite identity is the ordinary
# single-command identity of that suite's command plus a "suite" binding: the
# configuration file is replaced by a digest of the configuration with
# commands.test projected to this one suite (name and command; bounds are not
# part of what was tested) and test_build reduced to its command, and the
# sibling suites' ledger files are not inputs. Changing one suite's command
# (or any bound) therefore invalidates only that suite's baseline; changing the
# shared build command, any other configuration or any other tracked input
# invalidates every suite. A string commands.test never reaches this code.

_SUITE_EXTRAS_KEYS = frozenset({'name', 'config_path', 'ledger_paths'})


def _check_suite_extras(value: Any) -> None:
    if (not isinstance(value, Mapping) or set(value) != _SUITE_EXTRAS_KEYS
            or not isinstance(value['name'], str) or not isinstance(value['config_path'], str)
            or not isinstance(value['ledger_paths'], list) or not value['ledger_paths']
            or not all(isinstance(path, str) and path for path in value['ledger_paths'])):
        raise LedgerRefusal('identity_suite_invalid')


def suite_ledger_path(ledger_path: str, name: str) -> str:
    """``.nightshift/test-status-ledger.json`` -> ``.nightshift/test-status-ledger.<name>.json``."""
    path = str(ledger_path)
    if not path.endswith('.json'):
        raise LedgerRefusal('promotion_path_invalid')
    return path[:-len('.json')] + '.' + name + '.json'


def suite_transport_key(spec_id: str, suite: str | None) -> str:
    """Transport file key: the spec ID, or ``<spec>.<suite>`` for one declared suite."""
    return spec_id if suite is None else spec_id + '.' + suite


def ledger_config_path(repository: Path) -> str:
    """Repository-relative path of the configuration the gates read."""
    if resolve_kit_root is None:
        raise LedgerRefusal('identity_config_unavailable')
    repository = Path(repository).resolve()
    top = Path(_ledger_git(repository, 'rev-parse', '--show-toplevel').decode().strip()).resolve()
    try:
        return (Path(resolve_kit_root(repository)).resolve() / 'config.yaml').relative_to(top).as_posix()
    except Exception as error:
        raise LedgerRefusal('identity_config_unavailable') from error


def _config_at(repository: Path, ref: str, config_path: str) -> dict[str, Any]:
    from config_migrations import load_config_documents, merge_config_documents
    try:
        return merge_config_documents(load_config_documents(_ledger_git(repository, 'show', f'{ref}:{config_path}')))
    except (LedgerError, ValueError) as error:
        raise LedgerRefusal('identity_config_unavailable') from error


def suite_plan_at(repository: Path, ref: str, config_path: str):
    """The validated list-form plan declared at *ref*, or None for a string commands.test."""
    import run_validation
    commands = _config_at(repository, ref, config_path).get('commands')
    try:
        return run_validation.plan_for(commands if isinstance(commands, dict) else {})
    except run_validation.TestSuitesError as error:
        raise LedgerRefusal('identity_suite_invalid') from error


def suite_identity_extras(extras: Any, plan, name: str, *, config_path: str, ledger_path: str,
                          exclude_kit_telemetry: bool | None = None,
                          runner_kind: Any = _RUNNER_UNDECLARED) -> dict[str, Any]:
    """Identity extras for one declared suite of *plan* (SPEC-NS-KIT-347 runner kind passes through)."""
    suite = next((row for row in plan.suites if row.name == name), None)
    if suite is None:
        raise LedgerRefusal('identity_suite_invalid')
    result = ledger_identity_extras(extras, suites=(suite.command,), exclude_kit_telemetry=exclude_kit_telemetry,
                                    runner_kind=runner_kind)
    result['_suite'] = {'name': name, 'config_path': config_path,
                        'ledger_paths': sorted(suite_ledger_path(ledger_path, row.name) for row in plan.suites)}
    _check_suite_extras(result['_suite'])
    return result


def _projection_json(value: Any) -> Any:
    import datetime as _datetime
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise LedgerRefusal('identity_config_projection_unavailable')
        return {key: _projection_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_projection_json(item) for item in value]
    if isinstance(value, (_datetime.date, _datetime.datetime)):
        return value.isoformat()  # YAML dates; a deterministic, lossless spelling
    if value is None or type(value) in (str, int, bool) or (type(value) is float and math.isfinite(value)):
        return value
    raise LedgerRefusal('identity_config_projection_unavailable')


def _suite_binding_at(repository: Path, ref: str, declared: Mapping[str, Any], command: str) -> dict[str, Any]:
    _check_suite_extras(declared)
    config = _config_at(repository, ref, declared['config_path'])
    import run_validation
    commands = config.get('commands') if isinstance(config.get('commands'), dict) else {}
    try:
        plan = run_validation.plan_for(commands)
    except run_validation.TestSuitesError as error:
        raise LedgerRefusal('identity_suite_invalid') from error
    if plan is None:
        raise LedgerRefusal('identity_suite_invalid')
    suite = next((row for row in plan.suites if row.name == declared['name']), None)
    if suite is None or suite.command != command:
        raise LedgerRefusal('identity_command_mismatched')
    root = _suite_ledger_root(declared)
    if sorted(suite_ledger_path(root, row.name) for row in plan.suites) != sorted(declared['ledger_paths']):
        raise LedgerRefusal('identity_suite_invalid')
    projected_commands = dict(commands)
    projected_commands['test'] = [{'name': suite.name, 'command': suite.command}]
    if plan.build is not None:
        projected_commands['test_build'] = {'command': plan.build.command}
    projected = dict(config)
    projected['commands'] = projected_commands
    return {'name': suite.name, 'config_path': declared['config_path'],
            'config_sha256': sha256_hex(canonical_json(_projection_json(projected))),
            'ledger_paths': sorted(declared['ledger_paths'])}


def _suite_ledger_root(declared: Mapping[str, Any]) -> str:
    """Recover the configured ledger path from this suite's own ledger path."""
    marker = '.' + declared['name'] + '.json'
    own = [path for path in declared['ledger_paths'] if path.endswith(marker)]
    if len(own) != 1:
        raise LedgerRefusal('identity_suite_invalid')
    return own[0][:-len(marker)] + '.json'


def load_ledger_identity(path: Path) -> dict[str, Any]:
    """Retain an identity-file refusal through ordinary baseline/head bindings."""
    try:
        value = json.loads(Path(path).read_text())
        if not isinstance(value, dict):
            raise ValueError('not a mapping')
        return value
    except (OSError, ValueError):
        return {'_ledger_identity_error': 'identity_file_unreadable'}


def ledger_transport_root(root: Path) -> Path:
    """Keep existing transport paths while ignoring only their private Git output."""
    root = Path(root).resolve()
    repository = Path(_ledger_git(root, 'rev-parse', '--show-toplevel').decode().strip()).resolve()
    relative = (root / 'reports/_wip').relative_to(repository).as_posix()
    exclude = Path(_ledger_git(root, 'rev-parse', '--path-format=absolute', '--git-path', 'info/exclude').decode().strip())
    exclude.parent.mkdir(parents=True, exist_ok=True)
    entry = '/' + relative + '/ledger-*'
    # Append-only local ignore, never a tracked project-input modification.
    with exclude.open('a+', encoding='utf-8') as handle:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        if entry not in handle.read().splitlines():
            handle.write('\n' + entry + '\n')
    destination = root / 'reports/_wip'
    destination.mkdir(parents=True, exist_ok=True)
    return destination


def utc_now() -> datetime:
    return _evidence_codec().utc_now()


def _iso(moment: datetime) -> str:
    return _evidence_codec()._iso(moment)


def _parse_iso(value: Any) -> datetime | None:
    return _evidence_codec()._parse_iso(value)


def canonical_json(value: Any) -> bytes:
    return _evidence_codec().canonical_json(value)


def sha256_hex(data: bytes) -> str:
    return _evidence_codec().sha256_hex(data)


# --------------------------------------------------------------------------- identity


def _ledger_git(repo: Path, *args: str) -> bytes:
    from nightshift_verification.native_context import _ledger_git as implementation
    return implementation(repo, *args)


def compute_inputs_digest(repo: Path, ref: str, *, exempt: Iterable[str] = (),
                          command: str = '', exclude_kit_telemetry: bool = True) -> str:
    """Digest every tracked path at *ref* except spec/report corpora and *exempt* paths."""

    from nightshift_verification.native_context import compute_inputs_digest as implementation
    return implementation(repo, ref, exempt=exempt, command=command, exclude_kit_telemetry=exclude_kit_telemetry)


def _ledger_input_policy(inputs: Any) -> dict[str, list[str]]:
    from nightshift_verification.native_context import _ledger_input_policy as implementation
    return implementation(inputs)


def _ledger_runner_kind(value: Any) -> str | None:
    from nightshift_verification.native_context import ledger_runner_kind as implementation
    return implementation(value)


def _ledger_known_runner(command: str, runner_kind: str | None = None) -> bool:
    # No shell evaluation, arbitrary script dependency guessing or external launch.
    from nightshift_verification.native_context import _ledger_known_runner as implementation
    return implementation(command, runner_kind)


def _ledger_mandatory_input(path: str, mode: str, command: str) -> bool:
    from nightshift_verification.native_context import _ledger_mandatory_input as implementation
    return implementation(path, mode, command)


def _ledger_policy_inputs(repo: Path, ref: str, command: str, inputs: Any,
                          exempt: Iterable[str], ledger_path: str,
                          exclude_kit_telemetry: bool = True,
                          runner_kind: str | None = None) -> tuple[str, dict[str, Any]]:
    from nightshift_verification.native_context import _ledger_policy_inputs as implementation
    return implementation(repo, ref, command, inputs, exempt, ledger_path, exclude_kit_telemetry, runner_kind)


def default_toolchain() -> dict[str, str]:
    from nightshift_verification.native_context import default_toolchain as implementation
    return implementation()


def build_identity(
    repo: Path,
    ref: str,
    *,
    command: str,
    selection: str = "full",
    flags: Iterable[str] = (),
    env: Mapping[str, str] | None = None,
    toolchain: Mapping[str, str] | None = None,
    device_policy: Mapping[str, str] | None = None,
    host: str | None = None,
    exempt: Iterable[str] = (),
    inputs: Mapping[str, Any] | None = None,
    ledger_path: str = LEDGER_RELATIVE_PATH,
    exclude_kit_telemetry: bool = True,
    suite: Mapping[str, Any] | None = None,
    runner_kind: str | None = None,
) -> dict[str, Any]:
    """The full identity a result is bound to (parent spec, Design decisions)."""

    from nightshift_verification.native_context import build_identity as implementation
    return implementation(repo, ref, command=command, selection=selection, flags=flags, env=env, toolchain=toolchain, device_policy=device_policy, host=host, exempt=exempt, inputs=inputs, ledger_path=ledger_path, exclude_kit_telemetry=exclude_kit_telemetry, runner_kind=runner_kind,
                          **({'suite': suite} if suite is not None else {}))


def identity_digest(identity: Mapping[str, Any]) -> str:
    return _evidence_codec().identity_digest(identity)


# --------------------------------------------------------------------------- parsing results

_NORMALISERS = _native_evidence._NORMALISERS if _native_evidence is not None else (((re.compile('0x[0-9a-fA-F]+'), '<addr>'), (re.compile('/(?:private/)?(?:var|tmp)/[^\\s\\"\']+'), '<tmp>'), (re.compile('\\bline \\d+'), 'line <n>'), (re.compile('\\b\\d+(?:\\.\\d+)?\\s?(?:ms|s|sec|seconds)\\b'), '<dur>')))


def failure_signature(kind: str, message: str) -> str:
    """Stable signature of one failure: type plus normalised first message line."""

    return _evidence_codec().failure_signature(kind, message)


def parse_junit(xml_bytes: bytes) -> tuple[list[dict[str, Any]], int]:
    """Per-test results from JUnit XML, plus the total the report itself claims.

    Skipped tests are `unavailable`, never `pass`. Test IDs are
    ``file::Class::name`` when the report carries ``file``, else
    ``classname::name``.
    """

    return _evidence_codec().parse_junit(xml_bytes)


# --------------------------------------------------------------------------- records


def _receipt_digest(record: Mapping[str, Any]) -> str:
    return _evidence_codec()._receipt_digest(record)


def build_record(
    identity: Mapping[str, Any],
    results: Iterable[Mapping[str, Any]],
    *,
    run_id: str,
    commit: str,
    native_result: Mapping[str, Any],
    evidence_digest: str,
    now: datetime,
    wrapper_output: Mapping[str, Any] | None = None,
    bug_links: Mapping[str, str] | None = None,
    previous: Mapping[str, Any] | None = None,
    reported_total: int | None = None,
    label: str = "executed",
    entry_expiry_days: int = DEFAULT_ENTRY_EXPIRY_DAYS,
    receipt_ttl_days: int = DEFAULT_RECEIPT_TTL_DAYS,
) -> dict[str, Any]:
    """Build a sealed ledger record. Every non-pass entry must link a BUG spec (R2)."""

    return _evidence_codec().build_record(identity, results, run_id=run_id, commit=commit, native_result=native_result, evidence_digest=evidence_digest, now=now, wrapper_output=wrapper_output, bug_links=bug_links, previous=previous, reported_total=reported_total, label=label, entry_expiry_days=entry_expiry_days, receipt_ttl_days=receipt_ttl_days)


def verify_record(record: Any) -> list[str]:
    """Structural and integrity errors; an empty list means the receipt is trusted."""

    return _evidence_codec().verify_record(record)


def entry_active(entry: Mapping[str, Any], now: datetime) -> bool:
    expiry = _parse_iso(entry.get("expires_at"))
    return expiry is not None and expiry > now


# --------------------------------------------------------------------------- decisions


def reuse_decision(record: Any, identity: Mapping[str, Any], *, now: datetime) -> dict[str, Any]:
    """May this record stand in for a real full run of *identity*? (R5/R6.)"""

    from nightshift_verification.native_context import reuse_decision as implementation
    return implementation(record, identity, now=now)


def _owns(test_id: str, patterns: Iterable[str]) -> bool:
    for pattern in patterns:
        if not pattern:
            continue
        if test_id == pattern or test_id.startswith((pattern + "::", pattern + "/", pattern + ".")):
            return True
        if any(ch in pattern for ch in "*?[") and fnmatch.fnmatchcase(test_id, pattern):
            return True
    return False


def classify_failures(
    record: Any,
    current_failures: Mapping[str, str | None],
    *,
    now: datetime,
    owned: Iterable[str] = (),
    obligations: Iterable[str] = (),
) -> dict[str, Any]:
    """Excuse only the exact same test failing with the same signature (R3).

    Everything else is a regression. A test the spec changes or owns, and any
    current AC/safety/NFR obligation, is never excused.
    """
    owned, obligations = list(owned), list(obligations)
    trusted = not verify_record(record)
    tests = record["tests"] if trusted else {}
    excused: list[str] = []
    regressions: list[dict[str, str]] = []
    for test_id, signature in sorted(current_failures.items()):
        entry = tests.get(test_id)
        if not trusted:
            reason = "untrusted_ledger"
        elif _owns(test_id, owned):
            reason = "spec_owned"
        elif _owns(test_id, obligations):
            reason = "obligation"
        elif not isinstance(entry, dict) or entry.get("status") not in ("fail", "flaky"):
            reason = "new_failure"
        elif not entry_active(entry, now):
            reason = "expired"
        elif signature is None or entry.get("signature") != signature:
            reason = "signature_changed"
        else:
            excused.append(test_id)
            continue
        regressions.append({"id": test_id, "reason": reason})
    return {"proceed": not regressions, "excused": excused, "regressions": regressions}


def ledger_preflight(
    record: Any, identity: Mapping[str, Any], *, now: datetime,
    owned: Iterable[str] = (), obligations: Iterable[str] = (),
) -> dict[str, Any]:
    """Pre-flight from the ledger alone: only when its identity matches the current tree."""
    decision = reuse_decision(record, identity, now=now)
    if not decision["reuse"]:
        return {"proceed": False, "action": "run_full", **decision}
    failures = {i: e.get("signature") for i, e in record["tests"].items() if e["status"] == "fail"}
    outcome = classify_failures(record, failures, now=now, owned=owned, obligations=obligations)
    return {**decision, **outcome, "action": "reuse" if outcome["proceed"] else "run_full"}


def plan_targeted_rerun(
    *,
    failed_ids: Iterable[str],
    changed_files: Iterable[str],
    known_ids: Iterable[str] = (),
    explicit_dependents: Mapping[str, Iterable[str]] | None = None,
    force_full_patterns: Iterable[str] = DEFAULT_FORCE_FULL_PATTERNS,
) -> dict[str, Any]:
    """What to re-run after a fix (R4). A final full candidate run is always required."""
    changed = [path.strip("/") for path in changed_files]
    for path in changed:
        lowered = path.lower()
        if any(fnmatch.fnmatchcase(lowered, pattern.lower()) for pattern in force_full_patterns):
            return {"mode": "full", "reason": f"forced_full:{path}", "selectors": [], "final_full_run": True}
    known = sorted(set(known_ids))
    selectors = set(failed_ids)
    for path in changed:
        if _TEST_FILE_RE.search(path):
            classes = {
                "::".join(parts[:2])
                for parts in (i.split("::") for i in known if i == path or i.startswith(path + "::"))
                if len(parts) >= 3
            }
            module_level = any(
                len(i.split("::")) < 3 for i in known if i.startswith(path + "::")
            )
            if classes and not module_level:
                selectors |= classes
            else:
                selectors.add(path)  # whole file: module-level tests, or nothing known
        for dependent in (explicit_dependents or {}).get(path, ()):
            selectors.add(dependent)
    return {"mode": "targeted", "reason": "explicit_coverage", "selectors": sorted(selectors), "final_full_run": True}


# --------------------------------------------------------------------------- sampling rule
# SPEC-NS-KIT-002-003 R1/R2/R5: the ONE conditional sample-count rule. The dispatch plan, the
# verifier brief and every parent-side guard derive their counts from here; no seam hardcodes
# "3 per arm". The verdict validator embedded in guides/pinned-validator.md is a self-contained script and applies
# the same rule on a recorded verdict; tests pin that the two agree.

SAMPLES_DEFAULT = 1
SAMPLES_ESCALATED = 3
SAMPLING_ESCALATION_TRIGGERS = (
    "flaky_suspected",
    "head_failure_not_excused_by_ledger",
    "arms_disagree",
    "samples_within_arm_disagree",
    "launch_failure_without_supporting_control",
)

LAUNCH_SUSPECTED = "launch_infrastructure_suspected"
LAUNCH_SUPPORTED = "launch_infrastructure_supported"
LAUNCH_FAILURE = "launch_failure"
LAUNCH_CONTROL_ARMS = ("baseline", "alternate_device")


def _expected_fix_targets(spec_text: str, targets: Any) -> list[dict[str, str]]:
    """Exact existing pytest identifiers must occur in their already-declared AC."""
    if not isinstance(targets, list) or not targets:
        raise ValueError("expected fix requires exact targets")
    section = _spec_section(spec_text, "Acceptance Criteria") or ""
    result = []
    for row in targets:
        if not isinstance(row, Mapping) or set(row) != {"test_id", "ac_id"}:
            raise ValueError("malformed expected fix target")
        test_id, ac_id = row["test_id"], row["ac_id"]
        if not isinstance(test_id, str) or not isinstance(ac_id, str) or not re.fullmatch(r"AC[1-9][0-9]*", ac_id):
            raise ValueError("malformed exact test/AC identity")
        path, sep, test = test_id.partition("::")
        if not sep or not path.endswith(".py") or not test or _normalise_repo_path(path) != path:
            raise ValueError("unsupported or unsafe exact test identity")
        line = next((line for line in section.splitlines() if re.match(
            r"^- \[.\] " + re.escape(ac_id) + r"\b", line)), "")
        if test_id not in re.findall(r"`([^`]+)`", line):
            raise ValueError("test is unrelated to the declared AC")
        result.append({"test_id": test_id, "ac_id": ac_id})
    if len({row["test_id"] for row in result}) != len(result):
        raise ValueError("duplicate expected test identity")
    return result


def _configured_test_at_ref(repository: Path, ref: str, config_path: str) -> str | None:
    import yaml
    config = {}
    try:
        for doc in yaml.safe_load_all(_git_bytes(repository, "show", f"{ref}:{config_path}")):
            if isinstance(doc, dict):
                config.update(doc)
    except yaml.YAMLError as error:
        raise ValueError("malformed configured complete suite") from error
    command = (config.get("commands") or {}).get("test")
    return command.strip() if isinstance(command, str) else None


_EXPECTED_FIX_PYTEST_OBSERVER = r'''import json, os, shlex
from pathlib import Path
import pytest
_binding = json.loads(os.environ["NIGHTSHIFT_PYTEST_BINDING"])
_collections, _reports, _workers, _errors = {}, [], set(), []
_subtests = []
_config = None
_active = False
_target = None
def pytest_configure(config):
    global _config, _active, _target
    _config = config
    # Only the selected invocation's controller captures. Real xdist workers
    # forward collection and phase reports to that controller through xdist.
    _active = (os.environ.get("NIGHTSHIFT_PYTEST_OWNER") == __name__
        and not hasattr(config, "workerinput")
        and os.environ.get("NIGHTSHIFT_PYTEST_CONTROLLER_PID", str(os.getpid())) == str(os.getpid()))
    if not _active:
        return
    os.environ["NIGHTSHIFT_PYTEST_CONTROLLER_PID"] = str(os.getpid())
    _target = Path(os.environ["NIGHTSHIFT_PYTEST_OBSERVATION"])
    # Own options are already parsed. Children must not inherit this destination.
    owned = os.environ.pop("NIGHTSHIFT_PYTEST_OWNED_JUNIT", None)
    if owned is not None:
        os.environ["PYTEST_ADDOPTS"] = shlex.join([
            option for option in shlex.split(os.environ.get("PYTEST_ADDOPTS", ""))
            if option != "--junitxml=" + owned])
def pytest_collection_finish(session):
    if _active and not session.config.getoption("numprocesses", default=0):
        _collections["serial"] = [item.nodeid for item in session.items]
@pytest.hookimpl(optionalhook=True)
def pytest_xdist_node_collection_finished(node, ids):
    if not _active:
        return
    worker = node.gateway.id
    if worker in _collections:
        _errors.append("duplicate worker collection")
    _collections[worker] = list(ids)
@pytest.hookimpl(optionalhook=True)
def pytest_testnodeready(node):
    if _active:
        _workers.add(node.gateway.id)
@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    if _active and error:
        _errors.append("worker terminated: " + str(error))
def pytest_collectreport(report):
    if _active and report.failed:
        _errors.append("collection error")
def pytest_runtest_logreport(report):
    if not _active:
        return
    # pytest 9 reports each unittest subTest as an extra call report with the
    # parent's nodeid. Keep it out of the one-phase-per-node reports; the
    # reader folds it into its parent (BUG-NS-KIT-338).
    if type(report).__name__ == "SubtestReport":
        _subtests.append({"nodeid": report.nodeid, "outcome": report.outcome})
        return
    _reports.append({"nodeid": report.nodeid, "when": report.when,
        "outcome": report.outcome, "wasxfail": hasattr(report, "wasxfail") or str(report.longrepr).startswith("[XPASS(strict)]"),
        "rerun": hasattr(report, "rerun") or report.outcome == "rerun"})
@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    if not _active:
        return
    data = {"schema_version": "1.0.0", "binding": _binding,
        "collections": _collections, "workers": sorted(_workers),
        "reports": _reports, "subtests": _subtests, "errors": _errors,
        "session_exitstatus": int(exitstatus), "completed": True}
    temporary = _target.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, sort_keys=True))
    temporary.replace(_target)
'''


def _strip_owned_pytest_junit(environment: dict[str, str]) -> None:
    """Remove only a previous Nightshift owner's inherited JUnit option."""
    import shlex
    owned = environment.pop("NIGHTSHIFT_PYTEST_OWNED_JUNIT", None)
    if owned is not None:
        options = shlex.split(environment.get("PYTEST_ADDOPTS", ""))
        environment["PYTEST_ADDOPTS"] = shlex.join([
            option for option in options if option != "--junitxml=" + owned])


def _pytest_observer_environment(environment: Mapping[str, str], *, module: str,
                                 observer_dir: Path, binding: Mapping[str, Any],
                                 observation: Path, junit_xml: Path | None = None) -> dict[str, str]:
    """Start a distinct observer owner without inheriting its parent's capture."""
    import shlex
    env = dict(environment)
    _strip_owned_pytest_junit(env)
    env.pop("NIGHTSHIFT_PYTEST_CONTROLLER_PID", None)
    env["NIGHTSHIFT_PYTEST_OWNER"] = module
    env["PYTEST_PLUGINS"] = ",".join(filter(None, (env.get("PYTEST_PLUGINS", ""), module)))
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (env.get("PYTHONPATH", ""), str(observer_dir))))
    env["NIGHTSHIFT_PYTEST_BINDING"] = json.dumps(binding, sort_keys=True)
    env["NIGHTSHIFT_PYTEST_OBSERVATION"] = str(observation)
    if junit_xml is not None:
        existing = env.get("PYTEST_ADDOPTS", "").strip()
        option = shlex.quote("--junitxml=" + str(junit_xml))
        env["PYTEST_ADDOPTS"] = (existing + " " + option).strip()
        env["NIGHTSHIFT_PYTEST_OWNED_JUNIT"] = str(junit_xml)
    return env



def _validated_observer_economics_environment(base: Mapping[str, str], effective: Mapping[str, str], *,
        module: str, observer_dir: Path, binding: Mapping[str, Any], observation: Path) -> dict[str, str]:
    """Normalize only this exact trusted observational transform, never selection.

    The random external observer name/path is operational telemetry. Every
    inherited flag, plugin, path and other environment value remains in the
    governing identity and must survive unchanged in the actual child mapping.
    """
    expected = dict(base)
    old_junit = expected.pop('NIGHTSHIFT_PYTEST_OWNED_JUNIT', None)
    if old_junit is not None:
        expected['PYTEST_ADDOPTS'] = shlex.join([value for value in shlex.split(expected.get('PYTEST_ADDOPTS', ''))
            if value != '--junitxml=' + old_junit])
    expected.pop('NIGHTSHIFT_PYTEST_CONTROLLER_PID', None)
    expected.update(NIGHTSHIFT_PYTEST_OWNER=module,
        PYTEST_PLUGINS=','.join(filter(None, (base.get('PYTEST_PLUGINS', ''), module))),
        PYTHONPATH=os.pathsep.join(filter(None, (base.get('PYTHONPATH', ''), str(observer_dir)))),
        NIGHTSHIFT_PYTEST_BINDING=json.dumps(binding, sort_keys=True),
        NIGHTSHIFT_PYTEST_OBSERVATION=str(observation))
    if dict(effective) != expected:
        raise ValueError('observer environment changed inherited execution or selection inputs')
    return dict(base)


def _expected_fix_observer_digest() -> str:
    return hashlib.sha256(_EXPECTED_FIX_PYTEST_OBSERVER.encode()).hexdigest()


# BUG-NS-KIT-338: retained observer identities that predate the subtest fold.
# That observer recorded subtest reports as repeated call phases, so its
# evidence is refused by name and is never reinterpreted under the fold.
_SUPERSEDED_EXPECTED_FIX_OBSERVERS = {
    "25b9d09112cd49c9b02950aad8958fd7b1ce76aa1deb75e7a656678aaa90c2e0":
        "pytest_observer_predates_subtest_fold",
}


def _expected_fix_observer_binding(plan: Mapping[str, Any], arm: str,
                                   invocation: str) -> dict[str, Any]:
    declaration = plan["sampling"]["expected_baseline_fix"]
    return {**{key: declaration[key] for key in (
        "spec_id", "run_id", "command", "issued_at", "source_identity",
        "baseline_commit", "head_commit", "implementation_head_digest", "spec_sha256")},
        "arm": arm, "invocation_identity": invocation,
        "observer_sha256": _expected_fix_observer_digest()}


def run_expected_baseline_fix_sample(plan: Mapping[str, Any], *, arm: str,
                                    invocation_identity: str, output_dir: Path,
                                    native_timeout_s: float, command: str | None = None,
                                    sampling_anchor: SamplingAnchor | None = None,
                                    environment: Mapping[str, str] | None = None,
                                    metrics_dir: Path | None = None,
                                    source_review: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Execute the unchanged configured command; retain trusted pytest observations.

    The observer adds no selection/pytest option. Inherited plugins, options and
    import paths survive; its random module lives last on an external path.
    Native output/terminal metadata persist before any transport is interpreted.
    """
    if (arm not in ARM_LABELS or not isinstance(invocation_identity, str) or not invocation_identity.strip()
        or type(native_timeout_s) not in {int, float} or not math.isfinite(native_timeout_s) or native_timeout_s <= 0):
        raise ValueError("invalid bounded native invocation")
    declaration = plan["sampling"]["expected_baseline_fix"]
    superseded = _SUPERSEDED_EXPECTED_FIX_OBSERVERS.get(declaration.get("pytest_observer_sha256"))
    if superseded is not None:
        raise ValueError("superseded pytest observer identity (" + superseded + "): re-issue the declaration")
    if declaration.get("pytest_observer_sha256") != _expected_fix_observer_digest():
        raise ValueError("untrusted pytest observer identity")
    if declaration.get("schema_version") == "2.0.0":
        _authenticate_sampling_plan(plan, sampling_anchor)
        if command not in declaration["commands"]:
            raise ValueError("unapproved operational command")
        plan = _operational_member_plan(plan, command)
        declaration = plan["sampling"]["expected_baseline_fix"]
    command = declaration["command"]
    if command not in plan["suite_commands"]:
        raise ValueError("configured suite mismatch")
    root = Path(plan["arm_working_directories"][arm]).resolve()
    output_dir = output_dir.resolve()
    if any(output_dir.is_relative_to(Path(path).resolve())
           for path in plan["arm_working_directories"].values()):
        raise ValueError("native artifacts require private external scratch")
    from source_compliance import launch
    source_review_launch = launch(plan, source_review, arm=arm, command=command, root=root)
    base_environment = dict(os.environ if environment is None else environment)
    preflight_verification_destinations(metrics_dir=output_dir / 'metrics', output_dir=output_dir,
        read_only_arms=[Path(path) for path in plan['arm_working_directories'].values()], environment=base_environment)
    observer_dir = output_dir / 'observer'
    module = '_nightshift_pytest_observer_' + uuid.uuid4().hex
    observation_path = output_dir / 'pytest-observation.json'
    binding = _expected_fix_observer_binding(plan, arm, invocation_identity)
    env = _pytest_observer_environment(base_environment, module=module, observer_dir=observer_dir,
        binding=binding, observation=observation_path)
    governing_environment = _validated_observer_economics_environment(base_environment, env,
        module=module, observer_dir=observer_dir, binding=binding, observation=observation_path)
    admission = _verification_launch_admission(root, spec_id=plan.get('spec_id', declaration['spec_id']), run_id=plan.get('run_id', declaration['run_id']),
        command=command, arm=arm, action='expected_baseline_fix', action_id=invocation_identity,
        phase='sample', binding=Path(plan['economics_binding']) if plan.get('economics_binding') else None,
        environment=governing_environment)
    if admission is not None and not admission['launch_allowed']:
        raise ValueError('verification economics hold: ' + ','.join(admission['reason_codes']))
    output_dir.mkdir(parents=True, exist_ok=False)
    observer_dir.mkdir()
    observer_path = observer_dir / (module + '.py')
    observer_path.write_text(_EXPECTED_FIX_PYTEST_OBSERVER)
    import shlex
    import execution_context as preflight
    setup = verification_environment_setup(shlex.split(command), root=root, output_root=output_dir, environment=env)
    persist_private(output_dir, 'setup-preflight.json', json.dumps(setup, sort_keys=True))
    if not setup['launch_allowed']:
        log = output_dir / 'native-output.log'
        log.write_text('Setup prerequisite unavailable: ' + ','.join(setup['reason_codes']) + '\n')
        native = {'exit_code': None, 'timed_out': False, 'denied': True, 'launched': False,
                  'process_group_id': None, 'process_group_closed': True}
        entry = {'path': str(log), 'arm': arm, 'invocation_identity': invocation_identity, 'native': native,
                 'evidence_gap': 'verification_environment_unavailable', 'is_suite_sample': False,
                 'setup_preflight': preflight.suite_environment_public(setup),
                 'sampling_observation': {'command': command, 'completed': False}}
        persist_private(output_dir, 'sample-entry.json', json.dumps(entry, sort_keys=True))
        return entry
    _validated_observer_economics_environment(base_environment, env, module=module,
        observer_dir=observer_dir, binding=binding, observation=observation_path)
    started = datetime.now(timezone.utc).isoformat()
    moment = time.monotonic()
    timed_out, denied, code = False, False, None
    process_group_id = None
    log = output_dir / "native-output.log"
    with log.open("w") as sink:
        try:
            source_review_launch = launch(plan, source_review, arm=arm, command=command, root=root)
            process = subprocess.Popen(["/bin/sh", "-c", command], cwd=root,
                env=env, stdout=sink, stderr=subprocess.STDOUT, start_new_session=True)
            process_group_id = process.pid
            try:
                code = process.wait(timeout=native_timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
        except (OSError, ValueError) as error:
            denied = True
            sink.write(str(error))
    ended = datetime.now(timezone.utc).isoformat()
    process_group_closed = True
    if process_group_id is not None:
        try:
            os.killpg(process_group_id, 0)
        except ProcessLookupError:
            pass
        else:
            process_group_closed = False
            os.killpg(process_group_id, signal.SIGKILL)
    native = {"exit_code": code, "timed_out": timed_out, "denied": denied,
              "process_group_id": process_group_id, "process_group_closed": process_group_closed}
    terminal = {"arm": arm, "invocation_identity": invocation_identity,
        "source_review_launch": source_review_launch, "raw_sha256": hashlib.sha256(log.read_bytes()).hexdigest(),
        "command": command, "started_at": started, "ended_at": ended,
        "duration_s": round(time.monotonic() - moment, 3),
        "native_timeout_s": native_timeout_s,
        "effective_environment_sha256": sha256_hex(canonical_json(env)),
        "governing_environment_sha256": sha256_hex(canonical_json(governing_environment)), **native}
    (output_dir / "native-terminal.json").write_text(json.dumps(terminal, indent=2) + "\n")
    _record_native_timing(plan, terminal, out_dir=output_dir, arm=arm,
        suite='expected-baseline-fix', sample=1, invocation_identity=invocation_identity, metrics_dir=metrics_dir)
    observation = {"command": command, "started_at": started, "ended_at": ended}
    try:
        if hashlib.sha256(observer_path.read_bytes()).hexdigest() != binding["observer_sha256"]:
            raise ValueError("observer bytes changed")
        payload = observation_path.read_bytes()
        observation["pytest_observation"] = json.loads(payload)
        observation["pytest_observation_sha256"] = hashlib.sha256(payload).hexdigest()
    except (OSError, ValueError) as error:
        observation["pytest_observation_error"] = str(error)
    entry = {"path": str(log), "arm": arm, "invocation_identity": invocation_identity,
        "native": native, "sampling_observation": observation,
        "source_execution": {"path": str(output_dir / "native-terminal.json"),
            "sha256": hashlib.sha256((output_dir / "native-terminal.json").read_bytes()).hexdigest()}}
    (output_dir / "sample-entry.json").write_text(json.dumps(entry, indent=2) + "\n")
    return entry


def _expected_fix_pytest_inventory(obs: Mapping[str, Any], plan: Mapping[str, Any],
                                   arm: str) -> dict[str, str] | None:
    """Read complete phase/collection proof; never infer omitted pytest events."""
    try:
        return _read_expected_fix_pytest_inventory(obs, plan, arm)
    except ValueError:
        return None


def _read_expected_fix_pytest_inventory(obs: Mapping[str, Any], plan: Mapping[str, Any],
                                        arm: str) -> dict[str, str]:
    """Fold subtest reports into complete per-node phases; raise ValueError naming a refusal.

    Exactly one setup, call and teardown per collected node. pytest 9 subtest
    reports are kept apart by the observer: each must name a collected node with
    a call phase, and a failed subtest fails its node even though pytest reports
    the parent's own call as passed (BUG-NS-KIT-338, model SPEC-NS-KIT-337).
    """
    data = obs.get("pytest_observation")
    if not isinstance(data, Mapping):
        raise ValueError("missing_pytest_observation")
    binding = data.get("binding")
    if isinstance(binding, Mapping) and binding.get("observer_sha256") in _SUPERSEDED_EXPECTED_FIX_OBSERVERS:
        raise ValueError(_SUPERSEDED_EXPECTED_FIX_OBSERVERS[binding["observer_sha256"]])
    if (set(data) != {"schema_version", "binding", "collections", "workers", "reports", "subtests", "errors", "session_exitstatus", "completed"}
        or data.get("schema_version") != "1.0.0"
        or hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest() != obs.get("pytest_observation_sha256")):
        raise ValueError("malformed_pytest_observation")
    if binding != _expected_fix_observer_binding(plan, arm, obs["invocation_identity"]):
        raise ValueError("pytest_observation_binding_mismatch")
    if (data.get("completed") is not True or data.get("errors") != []
        or type(data.get("session_exitstatus")) is not int
        or data["session_exitstatus"] != obs["native"].get("exit_code")):
        raise ValueError("incomplete_pytest_observation")
    collections = data.get("collections")
    workers = data.get("workers")
    if not isinstance(collections, dict) or not collections or not isinstance(workers, list):
        raise ValueError("incomplete_pytest_collection")
    if any(not isinstance(worker, str) or not worker for worker in workers) or len(set(workers)) != len(workers) or set(collections) != (set(workers) if workers else {"serial"}):
        raise ValueError("incomplete_pytest_collection")
    groups = list(collections.values())
    if any(not isinstance(ids, list) or not ids or len(set(ids)) != len(ids)
           or any(not isinstance(name, str) or "::" not in name for name in ids)
           or set(ids) != set(groups[0]) for ids in groups):
        raise ValueError("incomplete_pytest_collection")
    reports = data.get("reports")
    if not isinstance(reports, list):
        raise ValueError("malformed_pytest_observation")
    phases: dict[str, dict[str, str]] = {name: {} for name in groups[0]}
    for row in reports:
        if (not isinstance(row, dict) or set(row) != {"nodeid", "when", "outcome", "wasxfail", "rerun"} or row.get("nodeid") not in phases
            or row.get("when") not in {"setup", "call", "teardown"}
            or row.get("outcome") not in {"passed", "failed"}
            or row.get("wasxfail") is not False or row.get("rerun") is not False):
            raise ValueError("unsupported_pytest_phase_report")
        bucket = phases[row["nodeid"]]
        if row["when"] in bucket:
            raise ValueError("duplicate_pytest_phase")
        bucket[row["when"]] = row["outcome"]
    # Subtest reports are checked before phase completeness so that a subtest
    # of a node without a call phase is refused by its own name.
    subtests = data.get("subtests")
    if not isinstance(subtests, list):
        raise ValueError("malformed_pytest_observation")
    failed_subtests = set()
    for row in subtests:
        if (not isinstance(row, dict) or set(row) != {"nodeid", "outcome"}
                or row.get("outcome") not in {"passed", "failed"}):
            raise ValueError("unsupported_pytest_subtest")
        if row["nodeid"] not in phases:
            raise ValueError("orphan_pytest_subtest")
        if "call" not in phases[row["nodeid"]]:
            raise ValueError("pytest_subtest_without_call_phase")
        if row["outcome"] == "failed":
            failed_subtests.add(row["nodeid"])
    if any(set(row) != {"setup", "call", "teardown"} or row["setup"] != "passed"
           or row["teardown"] != "passed" for row in phases.values()):
        raise ValueError("incomplete_pytest_phases")
    inventory = {name: "FAILED" if name in failed_subtests else row["call"].upper()
                 for name, row in phases.items()}
    # There is no JUnit on this path: the folded outcome must agree with the
    # native exit status, or a dropped failed subtest would read as a pass.
    if ("FAILED" in inventory.values()) != (data["session_exitstatus"] != 0):
        raise ValueError("folded_outcome_disagrees_with_native_exit")
    return inventory


def _expected_fix_failing_agrees(inventory: Mapping[str, str], failing: Iterable[str]) -> bool:
    """The folded FAILED set must equal the native top-level failing membership."""
    return {name for name, status in inventory.items() if status == "FAILED"} == set(failing)


@dataclass(frozen=True)
class SamplingAnchor:
    """Parent-injected trust context; never loaded from a plan or environment.

    The parent retains approval bytes and expected digest outside author and
    verifier surfaces. The returned dispatch context also seals the exact neutral
    binding before any observation. This is distinct from terminal authoring proof.
    """
    approval_path: Path
    expected_sha256: str
    pinned_contract_ref: str
    frozen_at: str
    source_repository: Path
    dispatch_sha256: str | None = None


def _sampling_anchor_payload(anchor: SamplingAnchor | None) -> dict[str, Any] | None:
    if anchor is None:
        return None
    if type(anchor) is not SamplingAnchor:
        raise ValueError("untrusted sampling anchor type")
    return {**asdict(anchor), "approval_path": str(anchor.approval_path),
            "source_repository": str(anchor.source_repository)}


def _sampling_anchor_from_payload(payload: Mapping[str, Any] | None) -> SamplingAnchor | None:
    # Only the trusted validator launcher supplies this separate private payload.
    if payload is None:
        return None
    return SamplingAnchor(**{**payload, "approval_path": Path(payload["approval_path"]),
                             "source_repository": Path(payload["source_repository"])})


def _sampling_authority(anchor: SamplingAnchor | None, *, excluded: Iterable[Path] = ()) -> dict[str, Any]:
    if type(anchor) is not SamplingAnchor:
        raise ValueError("missing trusted sampling anchor")
    source = anchor.source_repository.resolve()
    path = anchor.approval_path
    if (not path.is_file() or path.is_symlink()
        or any(path.resolve().is_relative_to(root.resolve()) for root in (source, *excluded))):
        raise ValueError("candidate-controlled sampling anchor")
    body = path.read_bytes()
    if len(body) > 131072 or not SHA256_HEX_RE.fullmatch(anchor.expected_sha256) or hashlib.sha256(body).hexdigest() != anchor.expected_sha256:
        raise ValueError("sampling approval digest mismatch")
    document = json.loads(body)
    keys = {"schema_version", "spec_id", "run_id", "issued_at", "source", "contract_ref", "spec_path", "commands", "members", "targets"}
    if not isinstance(document, dict) or set(document) != keys or document["schema_version"] != "2.0.0":
        raise ValueError("malformed operational sampling authority")
    if document["contract_ref"] != anchor.pinned_contract_ref or not GIT_OBJECT_ID_RE.fullmatch(anchor.pinned_contract_ref):
        raise ValueError("wrong pinned sampling contract")
    issued, frozen = _parse_iso(document["issued_at"]), _parse_iso(anchor.frozen_at)
    if issued > frozen or frozen > datetime.now(timezone.utc):
        raise ValueError("invalid sampling issue/freeze chronology")
    commands = document["commands"]
    if not isinstance(commands, list) or not commands or any(not isinstance(cmd, str) or not cmd.strip() for cmd in commands) or len(set(commands)) != len(commands):
        raise ValueError("invalid approved command tuple")
    import shlex
    for command in commands:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        if any(token in {";", "&&", "||", "|", "&", ">", ">>", "<", "(", ")"} for token in lexer):
            raise ValueError("operational members must have separate unmasked native exits")
    members = document["members"]
    if not isinstance(members, list) or len(members) != len(commands):
        raise ValueError("incomplete reviewed tuple")
    for command, member in zip(commands, members):
        if not isinstance(member, dict) or set(member) != {"command", "collection"} or member["command"] != command:
            raise ValueError("changed reviewed command order")
        nodes = member["collection"]
        if not isinstance(nodes, list) or not nodes or len(set(nodes)) != len(nodes):
            raise ValueError("missing complete reviewed collection")
        for node in nodes:
            _sampling_test_source(source, document["source"]["baseline_commit"], node, require_assertion=False)
            _sampling_test_source(source, document["source"]["head_commit"], node, require_assertion=False)
    spec_path = _normalise_repo_path(document["spec_path"])
    contract = _git_bytes(source, "show", f"{anchor.pinned_contract_ref}:{spec_path}").decode()
    import yaml
    if (yaml.safe_load(_spec_frontmatter(contract)) or {}).get("id") != document["spec_id"]:
        raise ValueError("wrong sampling contract spec")
    targets = document["targets"]
    if not isinstance(targets, list) or not targets:
        raise ValueError("no approved sampling targets")
    seen = set()
    for target in targets:
        if not isinstance(target, dict) or set(target) != {"test_id", "command", "section", "contract_text", "artifact", "test_sha256", "rationale"}:
            raise ValueError("malformed source-reviewed target")
        node, command = target["test_id"], target["command"]
        if (node in seen or command not in commands
            or node not in members[commands.index(command)]["collection"]):
            raise ValueError("unapproved target mapping")
        seen.add(node)
        section = target["section"]
        if section not in {"Requirements", "Acceptance Criteria", "Scope Amendments"}:
            raise ValueError("unsupported target relevance")
        text = target["contract_text"]
        if not isinstance(text, str) or not text.strip() or text not in (_spec_section(contract, section) or "").splitlines():
            raise ValueError("changed target contract reference")
        if section == "Scope Amendments" and not re.search(r"\|\s*human:[^|]+\|\s*$", text):
            raise ValueError("unapproved scope amendment")
        for revision in document["source"]["baseline_commit"], document["source"]["head_commit"]:
            arm_spec = _git_bytes(source, "show", f"{revision}:{spec_path}").decode()
            if _neutralise_checkboxes(text) not in _neutralise_checkboxes(_spec_section(arm_spec, section) or "").splitlines():
                raise ValueError("source contract mapping changed")
        artifact = _normalise_repo_path(target["artifact"])
        for revision in document["source"]["baseline_commit"], document["source"]["head_commit"]:
            _git_bytes(source, "show", f"{revision}:{artifact}")
        scope = ((yaml.safe_load(_spec_frontmatter(contract)) or {}).get("scope") or {}).get("write") or []
        if section != "Scope Amendments" and scope and not any(fnmatch.fnmatchcase(artifact, glob) for glob in scope):
            raise ValueError("reviewed target artifact outside approved scope")
        if artifact not in text or not isinstance(target["rationale"], str) or not 1 <= len(target["rationale"]) <= 1000:
            raise ValueError("unsupported target relevance")
        baseline_source, _baseline_node = _sampling_test_source(source, document["source"]["baseline_commit"], node)
        head_source, head_node = _sampling_test_source(source, document["source"]["head_commit"], node)
        if baseline_source != head_source or hashlib.sha256(head_source).hexdigest() != target["test_sha256"]:
            raise ValueError("changed reviewed test assertions/source")
        # Check the bounded source relationship as well as the trusted review.
        # Python module imports or literal artifact references must actually occur.
        import ast
        tree = ast.parse(head_source)
        module = artifact.removesuffix(".py").replace("/", ".")
        imported_names = {alias.asname or alias.name for item in ast.walk(tree)
            if isinstance(item, ast.ImportFrom) and item.module == module for alias in item.names}
        imported_names.update(alias.asname or alias.name.split(".")[0] for item in ast.walk(tree)
            if isinstance(item, ast.Import) for alias in item.names if alias.name == module)
        used_names = {item.id for item in ast.walk(head_node) if isinstance(item, ast.Name)}
        literals = {item.value for item in ast.walk(tree) if isinstance(item, ast.Constant) and isinstance(item.value, str)}
        artifact_parts = set(PurePosixPath(artifact).parts)
        if not (imported_names & used_names) and artifact not in literals and not artifact_parts <= literals:
            raise ValueError("unsupported source-to-artifact relevance")
    return document


def _sampling_test_source(repository: Path, revision: str, node: str, *, require_assertion: bool = True) -> tuple[bytes, Any]:
    import ast
    if not isinstance(node, str):
        raise ValueError("invalid reviewed node")
    path, separator, name = node.partition("::")
    if not separator or not path.endswith(".py") or _normalise_repo_path(path) != path:
        raise ValueError("unsafe reviewed test node")
    body = _git_bytes(repository, "show", f"{revision}:{path}")
    tree = ast.parse(body)
    current = tree
    for component in name.split("::"):
        component = component.split("[", 1)[0]
        matches = [item for item in current.body if isinstance(item, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == component]
        if len(matches) != 1:
            raise ValueError("reviewed node does not exist")
        current = matches[0]
    # Target mappings retain an assertion proof; clean collection nodes only need
    # source existence, since pytest.raises is a valid independent passing test.
    if require_assertion and not any(isinstance(item, ast.Assert) for item in ast.walk(current)):
        raise ValueError("reviewed assertion proof missing")
    return body, current


def bind_operational_sampling(repository: Path, anchor: SamplingAnchor, *, spec_path: str | None,
    spec_id: str, run_id: str, baseline_ref: str, head_ref: str, suite_commands: Iterable[str],
    evidence: Mapping[str, Any], destination: Path) -> dict[str, Any]:
    """Bind the externally authenticated reviewed tuple before native execution."""
    document = _sampling_authority(anchor, excluded=(destination,))
    baseline = _run_git(repository, "rev-parse", f"{baseline_ref}^{{commit}}").strip()
    head = _run_git(repository, "rev-parse", f"{head_ref}^{{commit}}").strip()
    if (anchor.source_repository.resolve() != repository.resolve() or document["spec_id"] != spec_id
        or document["run_id"] != run_id or document["spec_path"] != spec_path
        or document["commands"] != list(suite_commands)
        or document["source"] != {"baseline_commit": baseline, "head_commit": head,
            "spec_sha256": hashlib.sha256(_git_bytes(repository, "show", f"{head}:{spec_path}")).hexdigest()}):
        raise ValueError("operational sampling identity/tuple mismatch")
    return {"schema_version": "2.0.0", "spec_id": spec_id, "run_id": run_id,
        "issued_at": anchor.frozen_at, "approval_sha256": anchor.expected_sha256,
        "commands": list(document["commands"]), "members": copy.deepcopy(document["members"]),
        "spec_path": spec_path, "spec_sha256": document["source"]["spec_sha256"],
        "source_identity": {"baseline_revision_digest": candidate_revision_digest(baseline),
                            "candidate_revision_digest": candidate_revision_digest(head)},
        "baseline_commit": evidence["surface_commits"]["baseline"],
        "head_commit": evidence["surface_commits"]["head"],
        "implementation_head_digest": evidence["implementation_head_digest"],
        "targets": [{"test_id": row["test_id"], "command": row["command"]} for row in document["targets"]],
        "pytest_observer_sha256": _expected_fix_observer_digest()}


def _authenticate_sampling_plan(plan: Mapping[str, Any], anchor: SamplingAnchor | None) -> dict[str, Any]:
    declaration = plan["sampling"]["expected_baseline_fix"]
    roots = [Path(plan["repository"]), *map(Path, plan["arm_working_directories"].values())]
    document = _sampling_authority(anchor, excluded=roots)
    if not anchor.dispatch_sha256 or hashlib.sha256(canonical_json(declaration)).hexdigest() != anchor.dispatch_sha256:
        raise ValueError("changed or unfrozen operational dispatch")
    expected = bind_operational_sampling(anchor.source_repository, anchor,
        spec_path=document["spec_path"], spec_id=plan["spec_id"], run_id=plan["run_id"],
        baseline_ref=document["source"]["baseline_commit"], head_ref=document["source"]["head_commit"],
        suite_commands=plan["suite_commands"], evidence={"surface_commits": {
            arm: plan[arm + "_commit"] for arm in ARM_LABELS},
            "implementation_head_digest": plan["implementation_head_digest"]}, destination=Path(plan["repository"]))
    if declaration != expected:
        raise ValueError("operational sampling binding mismatch")
    for arm in ARM_LABELS:
        root = Path(plan["arm_working_directories"][arm])
        if _run_git(root, "rev-parse", "HEAD").strip() != plan[arm + "_commit"]:
            raise ValueError("changed assigned operational identity")
        for member in document["members"]:
            for node in member["collection"]:
                path = node.split("::", 1)[0]
                committed = _git_bytes(Path(plan["repository"]), "show", f"{plan[arm + '_commit']}:{path}")
                file = root / path
                if not file.is_file() or file.is_symlink() or file.read_bytes() != committed:
                    raise ValueError("changed operational collection source")
    return document


def _operational_member_plan(plan: Mapping[str, Any], command: str) -> dict[str, Any]:
    member = copy.deepcopy(plan)
    declaration = member["sampling"]["expected_baseline_fix"]
    declaration.pop("approval_sha256"); declaration.pop("commands"); declaration.pop("members")
    declaration.update(schema_version="1.0.0", command=command, config_path="")
    declaration["targets"] = [{"test_id": row["test_id"], "ac_id": "AC1"}
        for row in declaration["targets"] if row["command"] == command]
    return member


def expected_baseline_fix_eligibility(suite: Mapping[str, Any], *, plan: Mapping[str, Any] | None = None,
    footprint: Mapping[str, Any] | None = None, suites: Iterable[Mapping[str, Any]] | None = None,
    sampling_anchor: SamplingAnchor | None = None) -> dict[str, Any]:
    declaration = ((plan or {}).get("sampling") or {}).get("expected_baseline_fix")
    if not isinstance(declaration, Mapping) or declaration.get("schema_version") != "2.0.0":
        return _legacy_expected_baseline_fix_eligibility(suite, plan=plan, footprint=footprint)
    def refused(reason: str) -> dict[str, Any]:
        return {"eligible": False, "reason": reason,
                "claim": "observed correction; determinism and future flakes unestablished"}
    try:
        document = _authenticate_sampling_plan(plan, sampling_anchor)
        rows = list(suites or [])
        if [row.get("command") for row in rows] != document["commands"] or suite not in rows:
            return refused("incomplete_or_changed_operational_tuple")
        invocations = set()
        expected_failures = {row["test_id"] for row in document["targets"]}
        actual_failures = set()
        for row, member in zip(rows, document["members"]):
            command = row["command"]
            member_plan = _operational_member_plan(plan, command)
            proof = _legacy_expected_baseline_fix_eligibility(row, plan=member_plan,
                footprint=footprint, _operational=True)
            if not proof["eligible"]:
                return proof
            for arm in ARM_LABELS:
                for sample in row["samples"][arm]:
                    observation = sample["sampling_observation"]
                    if observation["native"].get("process_group_closed") is not True:
                        return refused("native_process_group_not_closed")
                    invocation = observation["invocation_identity"]
                    if invocation in invocations:
                        return refused("reused_or_unknown_invocation")
                    invocations.add(invocation)
                    inventory = _expected_fix_pytest_inventory(observation, member_plan, arm)
                    if inventory is None or list(inventory) != member["collection"]:
                        return refused("incomplete_reviewed_collection")
                    if arm == "baseline":
                        actual_failures.update(sample["failing"])
                    # Independently preserve every reviewed collection source.
                    for node in member["collection"]:
                        path = node.split("::", 1)[0]
                        bodies = [_git_bytes(Path(plan["repository"]), "show", f"{plan[a + '_commit']}:{path}") for a in ARM_LABELS]
                        if bodies[0] != bodies[1]:
                            return refused("assertions_or_test_source_changed")
                        for label, body in zip(ARM_LABELS, bodies):
                            file = Path(plan["arm_working_directories"][label]) / path
                            if not file.is_file() or file.is_symlink() or file.read_bytes() != body:
                                return refused("test_source_proof_unknown")
        for arm in ARM_LABELS:
            counts = [len(row["samples"][arm]) for row in rows]
            if len(set(counts)) != 1:
                return refused("incomplete_operational_draw")
            ended = None
            for draw in range(counts[0]):
                for row in rows:
                    observation = row["samples"][arm][draw]["sampling_observation"]
                    if ended is not None and _parse_iso(observation["started_at"]) < ended:
                        return refused("changed_operational_execution_order")
                    ended = _parse_iso(observation["ended_at"])
        if not actual_failures or not actual_failures <= expected_failures:
            return refused("unexpected_baseline_or_head_failure")
        return {"eligible": True, "reason": "approved_complete_operational_observed_correction",
                "claim": "observed correction; determinism and future flakes unestablished"}
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError, AttributeError, SyntaxError):
        return refused("untrusted_or_invalid_operational_authority")


def bind_expected_baseline_fix(
    repository: Path, declaration: Mapping[str, Any], *, spec_path: str | None,
    spec_id: str, run_id: str, baseline_ref: str, head_ref: str,
    suite_commands: Iterable[str], evidence: Mapping[str, Any],
) -> dict[str, Any]:
    """Opt-in dispatch input, bound before execution; never an author result."""
    if not isinstance(declaration, Mapping) or set(declaration) != {
        "schema_version", "spec_id", "source", "command", "targets"
    } or declaration.get("schema_version") != "1.0.0" or declaration.get("spec_id") != spec_id or not spec_path:
        raise ValueError("malformed expected baseline fix declaration")
    spec_path = _normalise_repo_path(spec_path)
    baseline = _run_git(repository, "rev-parse", f"{baseline_ref}^{{commit}}").strip()
    head = _run_git(repository, "rev-parse", f"{head_ref}^{{commit}}").strip()
    spec_blob = _git_bytes(repository, "show", f"{head}:{spec_path}")
    source = {"baseline_commit": baseline, "head_commit": head,
              "spec_sha256": hashlib.sha256(spec_blob).hexdigest()}
    if declaration["source"] != source:
        raise ValueError("expected baseline fix source identity mismatch")
    text = spec_blob.decode("utf-8")
    import yaml
    if (yaml.safe_load(_spec_frontmatter(text)) or {}).get("id") != spec_id:
        raise ValueError("expected baseline fix spec identity mismatch")
    targets = _expected_fix_targets(text, declaration["targets"])
    if resolve_kit_root is None:
        raise ValueError("configured complete suite unavailable")
    config_path = (resolve_kit_root(repository) / "config.yaml").relative_to(repository).as_posix()
    command = declaration["command"]
    if not isinstance(command, str) or command not in tuple(suite_commands) or any(
        _configured_test_at_ref(repository, ref, config_path) != command for ref in (baseline, head)
    ):
        raise ValueError("expected baseline fix requires the unchanged complete configured suite")
    return {"schema_version": "1.0.0", "spec_id": spec_id, "run_id": run_id,
            "issued_at": now_iso(), "command": command, "config_path": config_path,
            "spec_path": spec_path, "spec_sha256": source["spec_sha256"],
            "source_identity": {"baseline_revision_digest": candidate_revision_digest(baseline),
                                "candidate_revision_digest": candidate_revision_digest(head)},
            "baseline_commit": evidence["surface_commits"]["baseline"],
            "head_commit": evidence["surface_commits"]["head"],
            "implementation_head_digest": evidence["implementation_head_digest"],
            "targets": targets, "pytest_observer_sha256": _expected_fix_observer_digest()}


def validate_expected_baseline_fix(
    suite: Mapping[str, Any], *, plan: Mapping[str, Any],
    footprint: Mapping[str, Any], verdict: Mapping[str, Any],
    sampling_anchor: SamplingAnchor | None = None,
) -> dict[str, Any]:
    """Trusted validator seam; preserve identity and independently reproduced proof checks."""
    if any(verdict.get(k) != plan.get(k) for k in ("spec_id","baseline_commit","head_commit","implementation_head_digest")):
        raise ValueError("expected baseline fix: verdict identity mismatch")
    fix = expected_baseline_fix_eligibility(suite, plan=plan, footprint=footprint,
        suites=verdict.get("suites"), sampling_anchor=sampling_anchor)
    if suite.get("sampling_eligibility") != fix:
        raise ValueError("expected baseline fix: eligibility disagrees with independently reproduced proof")
    return fix


def _legacy_expected_baseline_fix_eligibility(
    suite: Mapping[str, Any], *, plan: Mapping[str, Any] | None = None,
    footprint: Mapping[str, Any] | None = None,
    _operational: bool = False,
) -> dict[str, Any]:
    """Independently reproduce proof, fail closed; one pair observes a correction."""
    def result(reason: str, eligible: bool = False) -> dict[str, Any]:
        return {"eligible": eligible, "reason": reason,
                "claim": "observed correction; determinism and future flakes unestablished"}
    declaration = ((plan or {}).get("sampling") or {}).get("expected_baseline_fix")
    if declaration is None:
        return result("no_preexecution_declaration")
    try:
        if set(declaration) != {"schema_version", "spec_id", "run_id", "issued_at", "command",
            "config_path", "spec_path", "spec_sha256", "source_identity", "baseline_commit",
            "head_commit", "implementation_head_digest", "targets", "pytest_observer_sha256"} or declaration["schema_version"] != "1.0.0":
            return result("malformed_declaration")
        superseded = _SUPERSEDED_EXPECTED_FIX_OBSERVERS.get(declaration["pytest_observer_sha256"])
        if superseded is not None:
            return result(superseded)
        if declaration["pytest_observer_sha256"] != _expected_fix_observer_digest():
            return result("untrusted_pytest_observer")
        if any(declaration[key] != plan.get(key) for key in (
            "spec_id", "run_id", "baseline_commit", "head_commit", "implementation_head_digest")):
            return result("declaration_identity_mismatch")
        if suite.get("command") != declaration["command"] or declaration["command"] not in plan.get("suite_commands", []):
            return result("configured_suite_mismatch")
        if suite.get("flaky_suspected") or (plan.get("sampling") or {}).get("flaky_suspected") or suite.get("launch_failures") or "baseline_unavailable" in suite:
            return result("observed_instability_or_launch_gap")
        if not isinstance(footprint, Mapping):
            return result("missing_footprint_proof")
        source_identity = declaration["source_identity"]
        if not isinstance(source_identity, Mapping) or set(source_identity) != {
            "baseline_revision_digest", "candidate_revision_digest"
        } or not all(SHA256_HEX_RE.fullmatch(str(value)) for value in source_identity.values()) or not SHA256_HEX_RE.fullmatch(str(declaration["spec_sha256"])):
            return result("malformed_source_identity")
        issued = _parse_iso(declaration["issued_at"])
        surface = Path(plan["repository"])
        targets = declaration["targets"]
        expected = {row["test_id"] for row in targets}
        samples = suite.get("samples") or {}
        sets = {arm: [set(sample.get("failing", [])) for sample in samples.get(arm, [])]
                for arm in ARM_LABELS}
        if any(not rows for rows in sets.values()):
            return result("missing_actual_sample")
        if any(any(row != rows[0] for row in rows) for rows in sets.values()):
            return result("observed_intra_arm_disagreement")
        if (not _operational and not sets["baseline"][0]) or not sets["baseline"][0] <= expected or sets["head"][0]:
            return result("unexpected_baseline_or_head_failure")
        blobs = {}
        inventories = {}
        invocations = set()
        for arm in ARM_LABELS:
            root = Path(plan["arm_working_directories"][arm])
            revision = plan[arm + "_commit"]
            if _run_git(surface, "rev-parse", "verifier-" + arm).strip() != revision or _run_git(root, "rev-parse", "HEAD").strip() != revision:
                return result("assigned_identity_mismatch")
            fp = footprint[arm]
            if not fp.get("tree_before") or fp["tree_before"] != fp.get("tree_after") or fp["tree_after"] != _run_git(root, "rev-parse", "HEAD^{tree}").strip():
                return result("footprint_violation")
            before = {line for line in fp["porcelain_before"].splitlines() if line.strip()}
            after = {line for line in fp["porcelain_after"].splitlines() if line.strip()}
            actual = {line for line in _run_git(root, "status", "--porcelain=v1", "--untracked-files=all").splitlines() if line.strip()}
            if before != after or after != actual:
                return result("footprint_violation")
            if not _operational and _configured_test_at_ref(surface, revision, declaration["config_path"]) != declaration["command"]:
                return result("configured_suite_mismatch")
            spec = _git_bytes(surface, "show", f"{revision}:{declaration['spec_path']}").decode()
            # Surface specs may have neutralised bookkeeping; exact AC bindings must remain.
            if not _operational and _expected_fix_targets(spec, targets) != targets:
                return result("ac_binding_mismatch")
            blobs[arm] = {}
            for target in targets:
                path = target["test_id"].split("::", 1)[0]
                blob = _git_bytes(surface, "show", f"{revision}:{path}")
                file = root / path
                if not file.is_file() or file.is_symlink() or not file.resolve().is_relative_to(root.resolve()) or file.read_bytes() != blob:
                    return result("test_source_proof_unknown")
                import ast
                tree = ast.parse(blob)
                # Whole-file byte preservation covers assertions, fixtures and decorators.
                if not any(isinstance(node, ast.Assert) for node in ast.walk(tree)):
                    return result("assertion_proof_unknown")
                blobs[arm][path] = hashlib.sha256(blob).hexdigest()
            for sample in samples[arm]:
                obs = sample.get("sampling_observation")
                if (not isinstance(obs, Mapping) or sample.get("executed") is False
                    or "reused" in sample or "ledger_digest" in sample
                    or sample.get("diagnostic_probe") or obs.get("diagnostic_probe")
                    or obs.get("arm") != arm or obs.get("command") != declaration["command"]):
                    return result("missing_actual_native_proof")
                invocation = obs.get("invocation_identity")
                if not isinstance(invocation, str) or not invocation.strip() or invocation in invocations:
                    return result("reused_or_unknown_invocation")
                invocations.add(invocation)
                if _parse_iso(obs["started_at"]) <= issued or _parse_iso(obs["ended_at"]) < _parse_iso(obs["started_at"]):
                    return result("post_result_declaration")
                native = obs["native"]
                observed = suite_process_record(obs["output"], arm=arm,
                    invocation_identity=invocation, exit_code=native.get("exit_code"),
                    timed_out=native.get("timed_out", False), denied=native.get("denied", False))
                if observed["state"] != "completed" or any(sample.get(key) != observed["summary"].get(key) for key in ("failing", "failed", "passed", "skipped")):
                    return result("native_membership_or_count_gap")
                if "pytest_observation" in obs or "pytest_observation_error" in obs:
                    inventory = _expected_fix_pytest_inventory(obs, plan, arm)
                    if inventory is None:
                        return result("collection_proof_unknown")
                    rows = list(inventory.items())
                else:
                    outer = re.split(r"^=+ (?:FAILURES|ERRORS|short test summary info) =+", obs["output"], maxsplit=1, flags=re.M)[0]
                    rows = re.findall(r"^(\S+::\S+)\s+(PASSED|FAILED|SKIPPED|XFAIL|XPASS)\b", outer, re.M)
                    collection = re.findall(r"collected (\d+) items?", outer)
                    if len(collection) != 1 or len(rows) != int(collection[0]) or len(dict(rows)) != len(rows):
                        return result("collection_proof_unknown")
                    inventory = dict(rows)
                if len(rows) != sample["passed"] + sample["failed"] + sample["skipped"] or sum(status == "PASSED" for status in inventory.values()) != sample["passed"]:
                    return result("native_membership_or_count_gap")
                if not expected <= inventory.keys() or any(status not in {"PASSED", "FAILED"} for status in inventory.values()):
                    return result("target_removed_skipped_xfailed_or_unknown")
                if not _expected_fix_failing_agrees(inventory, sample["failing"]):
                    return result("native_membership_or_count_gap")
                if arm in inventories and inventories[arm] != inventory:
                    return result("observed_intra_arm_disagreement")
                inventories[arm] = inventory
        if blobs["baseline"] != blobs["head"]:
            return result("assertions_or_test_source_changed")
        if inventories["baseline"].keys() != inventories["head"].keys():
            return result("collection_changed")
        return result("predeclared_baseline_only_observed_correction", True)
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError, AttributeError, SyntaxError):
        return result("incomplete_or_invalid_proof")


def required_samples_per_arm(
    *,
    flaky_suspected: bool = False,
    head_failure_unexcused: bool = False,
    arms_disagree: bool = False,
    samples_disagree: bool = False,
    unsupported_launch_failure: bool = False,
) -> int:
    """1 sample per arm; 3 only when any escalation trigger holds (R2)."""
    escalate = (
        flaky_suspected or head_failure_unexcused or arms_disagree
        or samples_disagree or unsupported_launch_failure
    )
    return SAMPLES_ESCALATED if escalate else SAMPLES_DEFAULT


def flaky_suspected_from_evidence(
    record: Any = None,
    suite_test_ids: Iterable[str] = (),
    *,
    now: datetime | None = None,
    prior_disagreeing_sample: bool = False,
) -> bool:
    """`flaky_suspected` is true only from evidence (R1), otherwise false.

    Evidence is an active (unexpired) ledger entry marked `flaky` for a test in the suite
    (all entries when ``suite_test_ids`` is empty), or a prior disagreeing sample in this run.
    An untrusted or absent ledger is never evidence.
    """
    if prior_disagreeing_sample:
        return True
    if not isinstance(record, Mapping) or verify_record(record):
        return False
    moment = now or utc_now()
    ids = list(suite_test_ids)
    for test_id, entry in record["tests"].items():
        if not isinstance(entry, Mapping) or entry.get("status") != "flaky":
            continue
        if ids and not _owns(test_id, ids) and test_id not in ids:
            continue
        if entry_active(entry, moment):
            return True
    return False


def launch_failure_unsupported(failure: Any) -> bool:
    """True when a launch failure still counts as a failure/evidence gap (a disagreement)."""
    if not isinstance(failure, Mapping) or failure.get("classification") != LAUNCH_SUPPORTED:
        return True
    probe = failure.get("control_probe")
    return not (isinstance(probe, Mapping) and str(probe.get("run", "")).strip())


def suite_required_samples(
    suite: Mapping[str, Any], *, head_failure_unexcused: bool = False,
    plan: Mapping[str, Any] | None = None, footprint: Mapping[str, Any] | None = None,
    suites: Iterable[Mapping[str, Any]] | None = None, sampling_anchor: SamplingAnchor | None = None,
) -> int:
    """Required samples per arm for one verdict suite entry; mirrors the pinned-validator.md validator."""
    samples = suite.get("samples") or {}
    sets = {
        arm: [set(one.get("failing") or []) for one in samples.get(arm) or []]
        for arm in ("baseline", "head")
    }
    any_ = {arm: set().union(*v) if v else set() for arm, v in sets.items()}
    all_ = {arm: set.intersection(*v) if v else set() for arm, v in sets.items()}
    return required_samples_per_arm(
        flaky_suspected=bool(suite.get("flaky_suspected")),
        head_failure_unexcused=head_failure_unexcused,
        arms_disagree=any_["baseline"] != any_["head"] and not (
            not head_failure_unexcused and expected_baseline_fix_eligibility(
                suite, plan=plan, footprint=footprint, suites=suites, sampling_anchor=sampling_anchor)["eligible"]),
        samples_disagree=any_["baseline"] != all_["baseline"] or any_["head"] != all_["head"],
        unsupported_launch_failure=any(
            launch_failure_unsupported(f) for f in suite.get("launch_failures") or []
        ),
    )


def sampling_plan(*, flaky_suspected: bool = False) -> dict[str, Any]:
    """The `sampling` block of the dispatch plan; the brief quotes it instead of a number."""
    return {
        "default_samples_per_arm": SAMPLES_DEFAULT,
        "escalated_samples_per_arm": SAMPLES_ESCALATED,
        "flaky_suspected": bool(flaky_suspected),
        "required_samples_per_arm": required_samples_per_arm(flaky_suspected=flaky_suspected),
        "escalate_when": list(SAMPLING_ESCALATION_TRIGGERS),
    }


def classify_launch_failure(
    failed_run: str,
    control: Mapping[str, Any] | None = None,
    *,
    detail: str = "",
) -> dict[str, Any]:
    """R3/R4: record a failure at app launch before any test step; never drop or pass it.

    ``failed_run`` names the exact failed run (arm, device, attempt). ``control`` is the single
    bounded control probe, or None when none ran:
    ``{"kind": "baseline"|"alternate_device", "run": str, "device": str,
    "candidate_passed": bool, "baseline_failed_same_way": bool}``. Control evidence (the
    identical candidate passing on the control, or the baseline failing the same way) SUPPORTS an
    infrastructure hypothesis; it does not establish causality, so the original failure, the
    probe identity and the residual uncertainty are always retained. Only supported failures are
    excluded from the 3-sample disagreement trigger; without that evidence the sample stays a
    failure/evidence gap and counts as disagreement.
    """
    if not isinstance(failed_run, str) or not failed_run.strip():
        raise ValueError("launch failure must name the exact failed run")
    record: dict[str, Any] = {
        "classification": LAUNCH_SUSPECTED,
        "failed_run": failed_run,
        "detail": detail,
        "counts_as_pass": False,
        "counts_as_disagreement": True,
        "control_probe": None,
        "residual_uncertainty": "no control probe evidence: cause unestablished; remains a failure",
    }
    if control is None:
        return record
    if not isinstance(control, Mapping) or control.get("kind") not in LAUNCH_CONTROL_ARMS:
        raise ValueError("control probe kind must be one of %s" % (LAUNCH_CONTROL_ARMS,))
    if not str(control.get("run", "")).strip():
        raise ValueError("control probe must name its exact run")
    probe = {
        "kind": control["kind"],
        "run": control["run"],
        "device": control.get("device", ""),
        "candidate_passed": bool(control.get("candidate_passed")),
        "baseline_failed_same_way": bool(control.get("baseline_failed_same_way")),
    }
    record["control_probe"] = probe
    supported = (
        (control["kind"] == "alternate_device" and probe["candidate_passed"])
        or (control["kind"] == "baseline" and (probe["candidate_passed"] or probe["baseline_failed_same_way"]))
    )
    if supported:
        record["classification"] = LAUNCH_SUPPORTED
        record["counts_as_disagreement"] = False
        record["residual_uncertainty"] = (
            "control evidence supports an infrastructure hypothesis; causality is not established "
            "and the original failure may still be a candidate defect"
        )
    else:
        record["classification"] = LAUNCH_FAILURE
        record["residual_uncertainty"] = (
            "control probe did not support an infrastructure hypothesis; the failure stands"
        )
    return record


def launch_failure_errors(suite: Mapping[str, Any]) -> list[str]:
    """Guard: every recorded launch failure retains its failed run, probe and uncertainty."""
    errors: list[str] = []
    for index, item in enumerate(suite.get("launch_failures") or []):
        label = "launch_failures[%d]" % index
        if not isinstance(item, Mapping):
            errors.append("%s: not an object" % label)
            continue
        if item.get("classification") not in (LAUNCH_SUSPECTED, LAUNCH_SUPPORTED, LAUNCH_FAILURE):
            errors.append("%s: unknown classification %r" % (label, item.get("classification")))
        if not str(item.get("failed_run", "")).strip():
            errors.append("%s: original failed run dropped" % label)
        if item.get("counts_as_pass") is not False:
            errors.append("%s: a launch failure may never count as a pass" % label)
        if not str(item.get("residual_uncertainty", "")).strip():
            errors.append("%s: residual uncertainty not retained" % label)
        if item.get("classification") == LAUNCH_SUPPORTED:
            probe = item.get("control_probe")
            if not isinstance(probe, Mapping) or not str(probe.get("run", "")).strip():
                errors.append("%s: supported without a retained control probe" % label)
            if item.get("counts_as_disagreement") is not False:
                errors.append("%s: supported failure inconsistent disagreement flag" % label)
        elif item.get("counts_as_disagreement") is not True:
            errors.append("%s: unsupported launch failure must count as disagreement" % label)
    return errors


def dedup_fresh_main(
    head_record: Any, merged_identity: Mapping[str, Any], *, now: datetime, run_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """R6: reuse the verifier's head run as fresh-main only when identities are equal."""
    decision = reuse_decision(head_record, merged_identity, now=now)
    if not decision["reuse"]:
        return None, {**decision, "action": "run_full_fresh_main"}
    updated = copy.deepcopy(head_record)
    updated.update({
        "label": "reused",
        "reused_from": {
            "receipt_digest": head_record["receipt_digest"],
            "originating_run": head_record["originating_run"],
            "integration_run": run_id,
        },
    })
    updated["receipt_digest"] = _receipt_digest(updated)
    return updated, {**decision, "action": "reuse_head_run"}


# --------------------------------------------------------------------------- storage


def load_ledger(path: Path) -> dict[str, Any] | None:
    """Parsed ledger, or None when absent/unreadable (callers then run for real)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_ledger_for_reuse(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError as error:
        raise LedgerRefusal('ledger_missing') from error
    except (OSError, ValueError) as error:
        raise LedgerRefusal('ledger_unreadable') from error
    if not isinstance(data, dict):
        raise LedgerRefusal('ledger_untrusted')
    return data


def write_ledger(path: Path, record: Mapping[str, Any]) -> None:
    from nightshift_verification.native_ledger import write_ledger as implementation
    return implementation(path, record)


def promote_main_ledger(repository: Path, transport: Path, *, spec_id: str,
                        ledger_path: str, extras: Mapping[str, Any], owner=None,
                        main_branch: str = 'main', status_store=None,
                        terminal_decision: Mapping[str, Any] | None = None,
                        now: datetime | None = None, suite: str | None = None) -> dict[str, Any]:
    """Single-owner bookkeeping after accepted integration; every doubt refuses.

    *suite* (SPEC-NS-KIT-348) promotes one declared suite: its transport names
    carry the suite and *ledger_path*/*extras* are that suite's own.

    The capability and MAC protect the controller decision, not TLC/native
    authenticity. Original producer/admission/native checks remain mandatory.
    Git mutations rely on the existing exclusive integration-owner discipline.
    """
    repository, transport = Path(repository).resolve(), Path(transport)
    path = None
    before = None
    before_mode = None
    wrote = False
    lock = None
    base = None
    relative = None
    try:
        _check_ledger_owner(owner, repository)
        if not re.fullmatch(r'[A-Z][A-Z0-9-]*', spec_id):
            raise LedgerRefusal('promotion_spec_mismatch')
        try:
            relative = _normalise_repo_path(ledger_path)
        except ValueError as error:
            raise LedgerRefusal('promotion_path_invalid') from error
        if not relative.endswith('.json') or any(character in relative for character in '*?[]\r\n\x00'):
            raise LedgerRefusal('promotion_path_invalid')
        literal = ':(literal)' + relative
        path = repository / relative
        cursor = path
        while cursor != repository:
            if cursor.is_symlink():
                raise LedgerRefusal('promotion_path_invalid')
            cursor = cursor.parent
        if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
            raise LedgerRefusal('promotion_path_invalid')
        common = Path(_ledger_git(repository, 'rev-parse', '--path-format=absolute', '--git-common-dir').decode().strip())
        lock = (common / 'nightshift-ledger-promotion.lock').open('a+b')
        import fcntl
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise LedgerRefusal('promotion_owner_busy') from error
        key = suite_transport_key(spec_id, suite)
        pending_route = read_ledger_for_reuse(transport / f'ledger-pending-{key}.json')
        producer = pending_route.get('producer')
        native_route = isinstance(producer, Mapping) and producer.get('kind') == 'fresh-main-native-v1'
        decision_name = f'ledger-{"native-decision" if native_route else "decision"}-{key}.json'
        try:
            payload = json.loads((transport / decision_name).read_text())
        except FileNotFoundError as error:
            raise LedgerRefusal('promotion_decision_missing') from error
        except (OSError, ValueError) as error:
            raise LedgerRefusal('promotion_decision_invalid') from error
        binding = payload.get('promotion')
        if not isinstance(binding, dict):
            raise LedgerRefusal('promotion_owner_required')
        body = {key: value for key, value in binding.items() if key != 'owner_mac'}
        if binding.get('owner_digest') != sha256_hex(owner.key) or binding.get('run_id') != owner.run_id:
            raise LedgerRefusal('promotion_owner_mismatch')
        if not hmac.compare_digest(str(binding.get('owner_mac', '')),
                hmac.new(owner.key, canonical_json(body), hashlib.sha256).hexdigest()):
            raise LedgerRefusal('promotion_decision_invalid')
        if binding.get('spec_id') != spec_id:
            raise LedgerRefusal('promotion_spec_mismatch')
        decision = binding['decision']
        if any(payload.get(key) != value for key, value in decision.items()):
            raise LedgerRefusal('promotion_decision_invalid')
        if (not isinstance(terminal_decision, Mapping) or terminal_decision.get('spec_id') != spec_id
                or terminal_decision.get('decision') != 'done'
                or terminal_decision.get('source') != 'integration_queue'):
            raise LedgerRefusal('promotion_integration_required')
        from status_store import StatusStore
        if not isinstance(status_store, StatusStore):
            raise LedgerRefusal('promotion_integration_required')
        status_store.require_repository(repository)
        stored = status_store.get_terminal_decision(spec_id, terminal_decision['run_id'])
        state = status_store.get_state(spec_id) or {}
        projections = status_store.get_terminal_projection_history(spec_id, terminal_decision['run_id'])
        if (stored != terminal_decision or state.get('status') != 'done'
                or state.get('run_id') != terminal_decision['run_id']
                or (state.get('payload') or {}).get('terminal_decision_id') != terminal_decision['decision_id']
                or not any(event['payload'].get('phase') == 'completed' for event in projections)):
            raise LedgerRefusal('promotion_integration_required')
        fresh = (stored.get('payload') or {}).get('fresh_main') or {}
        if fresh.get('ok') is not True or fresh.get('revision') != binding.get('main_commit'):
            raise LedgerRefusal('promotion_integration_mismatch')
        proof_kind = binding.get('proof_kind')
        if proof_kind not in {'reused_head', 'executed_main'}:
            raise LedgerRefusal('promotion_proof_kind_invalid')
        native_main = proof_kind == 'executed_main'
        original = read_ledger_for_reuse(transport / f'ledger-{"native" if native_main else "head"}-{key}.json')
        proof_errors = fresh_main_run_errors(original, spec_id=spec_id) if native_main else head_run_errors(original, require_admission=True, spec_id=spec_id)
        if proof_errors:
            raise LedgerRefusal('promotion_source_untrusted')
        if decision.get('action') != ('record_native_main' if native_main else 'reuse_head_run'):
            raise LedgerRefusal('promotion_decision_invalid')
        if native_main and original['commit'] != binding['main_commit']:
            raise LedgerRefusal('promotion_integration_mismatch')
        accepted = ((stored.get('payload') or {}).get('completion_evidence') or {}).get('candidate_revision')
        if not native_main and accepted is not None and accepted != original['head_admission']['candidate']:
            raise LedgerRefusal('promotion_candidate_mismatch')
        pending = read_ledger_for_reuse(transport / f'ledger-pending-{key}.json')
        if verify_record(pending) or pending.get('receipt_digest') != binding.get('pending_receipt_digest'):
            raise LedgerRefusal('promotion_pending_invalid')
        if (original['receipt_digest'] != binding['source_receipt_digest']
                or decision.get('record_digest') != original['receipt_digest']):
            raise LedgerRefusal('promotion_source_changed')
        moment = now or utc_now()
        base = _ledger_git(repository, 'rev-parse', 'HEAD').decode().strip()
        if _ledger_git(repository, 'symbolic-ref', '--short', 'HEAD').decode().strip() != main_branch:
            raise LedgerRefusal('promotion_main_required')
        try:
            _ledger_git(repository, 'merge-base', '--is-ancestor', original['commit'] if native_main else original['head_admission']['candidate'], base)
            if native_main and accepted is not None:
                _ledger_git(repository, 'merge-base', '--is-ancestor', accepted, original['commit'])
        except LedgerError as error:
            raise LedgerRefusal('promotion_candidate_not_integrated') from error
        identity = identity_from_extras(repository, base, extras, exempt=[relative], ledger_path=relative)
        checked = reuse_decision(original, identity, now=moment)
        if not checked['reuse']:
            raise LedgerRefusal(checked['reason'])
        if decision.get('identity_digest') != identity_digest(identity):
            raise LedgerRefusal('identity_changed')
        created = _parse_iso(pending.get('created'))
        if created is None or created > moment:
            raise LedgerRefusal('promotion_pending_invalid')
        expected = original if native_main else dedup_fresh_main(original, identity, now=created, run_id=owner.run_id)[0]
        if pending != expected:
            raise LedgerRefusal('promotion_pending_invalid')
        if path.is_file() and load_ledger(path) == pending:
            return {'status': 'already_promoted', 'reason': 'identity_match', 'record_digest': pending['receipt_digest']}
        if _ledger_git(repository, 'status', '--porcelain', '--untracked-files=no').strip():
            raise LedgerRefusal('promotion_checkout_dirty')
        tracked = bool(_ledger_git(repository, 'ls-files', '-z', '--', literal))
        if path.exists() and not tracked:
            raise LedgerRefusal('promotion_unowned_ledger')
        before = path.read_bytes() if path.exists() else None
        before_mode = path.stat().st_mode & 0o777 if path.exists() else None
        if _ledger_git(repository, 'rev-parse', 'HEAD').decode().strip() != base:
            raise LedgerRefusal('promotion_main_changed')
        write_ledger(path, pending)
        wrote = True
        _ledger_git(repository, 'add', '--', literal)
        if (_ledger_git(repository, 'rev-parse', 'HEAD').decode().strip() != base
                or identity_from_extras(repository, base, extras, exempt=[relative], ledger_path=relative) != identity):
            raise LedgerRefusal('promotion_main_changed')
        if (_ledger_git(repository, 'diff', '--name-only').strip()
                or _ledger_git(repository, 'diff', '--cached', '--name-only').decode().splitlines() != [relative]
                or load_ledger(path) != pending):
            raise LedgerRefusal('promotion_checkout_dirty')
        replay_binding = '\n'.join([
            f'Nightshift-Ledger-Decision: {terminal_decision["decision_id"]}',
            f'Nightshift-Ledger-Path: {relative}',
            f'Nightshift-Ledger-Receipt: {pending["receipt_digest"]}',
        ])
        _ledger_git(repository, 'commit', '--only', '-m', f'chore: promote {spec_id} test ledger',
                    '-m', replay_binding, '--', literal)
        commit = _ledger_git(repository, 'rev-parse', 'HEAD').decode().strip()
        if (_ledger_git(repository, 'rev-parse', 'HEAD^1').decode().strip() != base
                or _ledger_git(repository, 'diff-tree', '--no-commit-id', '--name-only', '-r', commit).decode().splitlines() != [relative]
                or load_ledger(path) != pending):
            raise LedgerRefusal('promotion_postcondition_failed')
        return {'status': 'promoted', 'reason': 'identity_match', 'record_digest': pending['receipt_digest'], 'commit': commit}
    except Exception as error:  # optional optimization: never convert a doubt into delivery
        if wrote and path is not None and _ledger_git(repository, 'rev-parse', 'HEAD').decode().strip() == base:
            if before is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(before)
                if before_mode is not None:
                    path.chmod(before_mode)
            _ledger_git(repository, 'reset', '--quiet', 'HEAD', '--', ':(literal)' + relative)
        return {'status': 'refused', 'reason': error.reason if isinstance(error, LedgerRefusal) else 'promotion_refused'}
    finally:
        if lock is not None:
            lock.close()

def _multi_suite_plan_or_none(source: Path, ref: str):
    """(plan, config_path) for a list-form commands.test at *ref*; (None, None) otherwise.

    An unresolvable configuration keeps the single-command path exactly as
    before; an invalid list form refuses (LedgerRefusal).
    """
    try:
        config_path = ledger_config_path(source)
        config = _config_at(source, ref, config_path)
    except LedgerRefusal:
        return None, None
    commands = config.get('commands') if isinstance(config.get('commands'), dict) else {}
    if not isinstance(commands.get('test'), list) and commands.get('test_build') is None:
        return None, None
    return suite_plan_at(source, ref, config_path), config_path


def suite_head_plan(plan: Mapping[str, Any], name: str) -> dict[str, Any]:
    """The one-suite view of a multi-suite dispatch plan (deterministic; the merge gate rebuilds it)."""
    rows = [row for row in (plan.get('ledger_head') or {}).get('suites') or [] if row.get('name') == name]
    if len(rows) != 1 or rows[0].get('status') != 'ready':
        raise LedgerError('dispatch has no eligible full head identity for this suite')
    return {**plan, 'ledger_head': {'status': 'ready', 'identity': rows[0]['identity']}}


def _ledger_head_binding(source: Path, ref: str, suites: tuple[str, ...], ledger_path: Path, extras: Any) -> dict[str, Any]:
    """Bind original head inputs privately; expose no source checkout coordinates."""
    try:
        plan, config_path = _multi_suite_plan_or_none(source, ref)
        if plan is not None:
            # SPEC-NS-KIT-348: one identity per declared suite, in declared order.
            if tuple(suites) != tuple(plan.commands):
                raise LedgerRefusal('identity_command_mismatched')
            try:
                relative = ledger_path.resolve().relative_to(source).as_posix()
            except ValueError:
                relative = LEDGER_RELATIVE_PATH
            rows = []
            for suite in plan.suites:
                suite_extras = suite_identity_extras(extras, plan, suite.name, config_path=config_path, ledger_path=relative)
                own = suite_ledger_path(relative, suite.name)
                identity = identity_from_extras(source, ref, suite_extras, exempt=[own], ledger_path=own)
                if identity['selection'] != 'full':
                    raise LedgerError('head selection is not full')
                rows.append({'name': suite.name, 'status': 'ready', 'identity': identity})
            return {'status': 'ready', 'suites': rows}
        if len(suites) != 1:
            raise LedgerRefusal('identity_command_missing')
        extras = ledger_identity_extras(extras, suites=suites)
        try:
            relative = ledger_path.resolve().relative_to(source).as_posix()
        except ValueError:
            relative = LEDGER_RELATIVE_PATH
        original = identity_from_extras(source, ref, extras, exempt=[relative], ledger_path=relative)
        if original['selection'] != 'full':
            raise LedgerError('head selection is not full')
        return {'status': 'ready', 'identity': original}
    except (LedgerError, ValueError, KeyError, TypeError, RuntimeError) as error:
        return {'status': 'unavailable', 'reason': error.reason if isinstance(error, LedgerRefusal) else 'ledger_head_identity_unavailable'}


def _native_ledger_services():
    from nightshift_verification.native_ledger import LedgerServices
    return LedgerServices(entrypoint=Path(__file__).resolve(),
        _run_git=_run_git,
        capture_verifier_footprint=capture_verifier_footprint,
        preflight_verification_destinations=preflight_verification_destinations,
        _verification_launch_admission=_verification_launch_admission,
        verification_environment_setup=verification_environment_setup,
        persist_private=persist_private,
        _record_native_timing=_record_native_timing,
        _suite_sample_stem=_suite_sample_stem,
        write_ledger=write_ledger,
        _head_pytest_capture=_head_pytest_capture,
)


def _head_plan_digest(plan: Mapping[str, Any]) -> str:
    from nightshift_verification.native_ledger import plan_digest
    return plan_digest(plan, services=_native_ledger_services())


def _head_native_results(native: Mapping[str, Any]) -> tuple[list[dict[str, Any]], int | None, str]:
    from nightshift_verification.native_ledger import native_results
    return native_results(native, services=_native_ledger_services())


def _head_pytest_capture(command: str, junit: Path, environment: dict[str, str]) -> bool:
    from nightshift_verification.native_ledger import pytest_capture
    return pytest_capture(command, junit, environment, services=_native_ledger_services())

def head_run_errors(record: Any, *, plan: Mapping[str, Any] | None = None,
                    require_admission: bool = False, spec_id: str | None = None) -> list[str]:
    from nightshift_verification.native_ledger import head_errors
    return head_errors(record, plan=plan, require_admission=require_admission, spec_id=spec_id, services=_native_ledger_services())


def fresh_main_run_errors(record: Any, *, plan: Mapping[str, Any] | None = None,
                          spec_id: str | None = None) -> list[str]:
    from nightshift_verification.native_ledger import fresh_main_errors
    return fresh_main_errors(record, plan=plan, spec_id=spec_id, services=_native_ledger_services())


def _full_native_run_errors(record: Any, *, producer_kind: str,
                           plan: Mapping[str, Any] | None = None,
                           require_admission: bool = False, spec_id: str | None = None) -> list[str]:
    from nightshift_verification.native_ledger import run_errors
    return run_errors(record, producer_kind=producer_kind, plan=plan, require_admission=require_admission, spec_id=spec_id, services=_native_ledger_services())


def run_ledger_head(plan: Mapping[str, Any], out_dir: Path, *, metrics_dir: Path | None = None, source_review=None) -> dict[str, Any]:
    if isinstance((plan.get('ledger_head') or {}).get('suites'), list):
        return _run_ledger_head_suites(plan, out_dir, metrics_dir=metrics_dir, source_review=source_review)
    outcome = _run_ledger_full(plan, out_dir, purpose='head', source_review=source_review)
    if metrics_dir is not None:
        _publish_private_native_timings(plan, out_dir, metrics_dir)
    return outcome


def _run_ledger_head_suites(plan: Mapping[str, Any], out_dir: Path, *, metrics_dir: Path | None, source_review) -> dict[str, Any]:
    """SPEC-NS-KIT-348: one independent head run and record per declared suite.

    Each suite runs in its own private subdirectory with its own one-suite plan
    view. The outcome passes only when every suite's native run passed.
    """
    outcomes: dict[str, Any] = {}
    for row in plan['ledger_head']['suites']:
        name = row['name']
        if not isinstance(name, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', name):
            raise LedgerError('invalid suite name in dispatch')
        suite_dir = Path(out_dir) / ('suite-' + name)
        suite_plan = suite_head_plan(plan, name)
        outcomes[name] = _run_ledger_full(suite_plan, suite_dir, purpose='head', source_review=source_review)
        if metrics_dir is not None:
            _publish_private_native_timings(suite_plan, suite_dir, metrics_dir)
    exits = [outcome.get('native_exit') for outcome in outcomes.values()]
    failed = [name for name, outcome in outcomes.items() if outcome.get('native_exit') != 0]
    return {'native_exit': 0 if not failed else next((code for code in exits if code not in (0, None)), None),
            'wrapper_exit': next((outcome.get('wrapper_exit') for outcome in outcomes.values()
                                  if outcome.get('native_exit') is None), None),
            'failed_suites': failed, 'suites': outcomes}


def run_ledger_fresh_main(repository: Path, out_dir: Path, *, spec_id: str,
                          run_id: str, command: str, extras: Mapping[str, Any],
                          timeout_s: float, ledger_path: str = LEDGER_RELATIVE_PATH,
                          economics_binding: Path | None = None,
                          metrics_dir: Path | None = None, native_observer: dict | None = None) -> dict[str, Any]:
    """Capture the owner's actual full main run, never an extra verifier run."""
    repository, out_dir = Path(repository).resolve(), Path(out_dir).resolve()
    if out_dir == repository or out_dir.is_relative_to(repository):
        raise LedgerError('fresh-main native evidence requires external private scratch')
    commit = _ledger_git(repository, 'rev-parse', 'HEAD').decode().strip()
    identity_error = None
    try:
        configured = ledger_identity_extras(extras, suites=(command,))
        identity = identity_from_extras(repository, commit, configured,
            exempt=[ledger_path], ledger_path=ledger_path)
    except (LedgerError, ValueError, TypeError) as error:
        # Invalid reuse configuration must not fabricate a ledger or prevent
        # the original native validation. Capture its actual command, but make
        # this fallback proof ineligible for configured-ledger promotion.
        identity_error = error.reason if isinstance(error, LedgerRefusal) else 'identity_derivation_failed'
        identity = build_identity(repository, commit, command=command)
    footprint = capture_verifier_footprint(repository)
    plan = {'spec_id': spec_id, 'run_id': run_id, 'head_commit': commit,
            'implementation_head_digest': identity_digest(identity),
            'ledger_head': {'status': 'ready', 'identity': identity},
            'suite_commands': [command], 'arm_working_directories': {'head': str(repository)},
            'native_timeout_s': timeout_s,
            'footprint_before': {'head': asdict(footprint)}}
    if economics_binding is not None:
        plan['economics_binding'] = str(economics_binding)
    persist_private(out_dir, 'fresh-main-plan.json', json.dumps(plan, sort_keys=True))
    outcome = _run_ledger_full(plan, out_dir, purpose='fresh_main', native_timeout_s=timeout_s, native_observer=native_observer)
    # Observe after native/footprint/ledger authority has finished; this copy
    # must never affect its result or require another suite execution.
    target = metrics_dir or (repository / '.nightshift' / 'metrics' if (repository / '.nightshift' / 'config.yaml').is_file() else None)
    if target is not None:
        _publish_private_native_timings(plan, out_dir, target)
    if identity_error is not None:
        outcome.update(record_status='unavailable', reason=identity_error)
        outcome.pop('record', None)
    return outcome


def _run_ledger_full(plan: Mapping[str, Any], out_dir: Path, *, purpose: str,
                     native_timeout_s: float | None = None, source_review=None, native_observer: dict | None = None) -> dict[str, Any]:
    from nightshift_verification.native_ledger import run_full
    return run_full(plan, out_dir, purpose=purpose, native_timeout_s=native_timeout_s, source_review=source_review, native_observer=native_observer, services=_native_ledger_services())


def stage_fresh_main_ledger(record: Any, repository: Path, transport: Path, *,
                            spec_id: str, owner, suite: str | None = None) -> dict[str, Any]:
    """Stage an actual executed-main record; this does not project or commit it.

    *suite* (SPEC-NS-KIT-348) stages one declared suite under its own transport names.
    """
    _check_ledger_owner(owner, repository)
    if (not re.fullmatch(r'[A-Z][A-Z0-9-]*', spec_id)
            or fresh_main_run_errors(record, spec_id=spec_id)):
        raise LedgerRefusal('promotion_source_untrusted')
    if record['commit'] != _ledger_git(repository, 'rev-parse', 'HEAD').decode().strip():
        raise LedgerRefusal('promotion_main_changed')
    decision = {'action': 'record_native_main', 'reuse': False, 'reason': 'native_passed',
                'record_digest': record['receipt_digest'], 'identity_digest': record['identity_digest']}
    binding = ledger_promotion_binding(owner, repository, spec_id, decision=decision,
        source=record, pending=record, proof_kind='executed_main')
    key = suite_transport_key(spec_id, suite)
    write_ledger(Path(transport) / f'ledger-native-{key}.json', record)
    write_ledger(Path(transport) / f'ledger-pending-{key}.json', record)
    persist_private(Path(transport), f'ledger-native-decision-{key}.json', json.dumps({**decision, 'promotion': binding}, sort_keys=True))
    return decision


def _merge_gate_retain_suites(args, plan, evidence, bound, wip: Path, spec_id: str, root: Path, suite_rows) -> None:
    """Retain each declared suite's head record (``--suite-head-record NAME=PATH``).

    A suite without a trusted record records its own run_full_fresh_main
    decision; the other suites are unaffected (per-suite reuse, AC3).
    """
    supplied: dict[str, Path] = {}
    for value in getattr(args, 'suite_head_record', None) or []:
        name, separator, path = str(value).partition('=')
        if not separator or name in supplied:
            raise MergeGateRefused('invalid suite head record argument')
        supplied[name] = Path(path)
    for row in suite_rows:
        name = row.get('name') if isinstance(row, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', name):
            raise MergeGateRefused('invalid suite name in dispatch')
        key = suite_transport_key(spec_id, name)
        (wip / f"ledger-head-{key}.json").unlink(missing_ok=True)
        try:
            if name not in supplied:
                raise LedgerError("independent head proof missing")
            retained = retain_accepted_head(load_ledger(supplied[name]), plan, evidence,
                candidate=bound, ledger_root=root, suite=name)
            decision = {"action": "head_proof_retained", "receipt_digest": retained["receipt_digest"]}
        except (LedgerError, ValueError, OSError, KeyError, TypeError) as error:
            decision = {"action": "run_full_fresh_main", "reason": "head_proof_untrusted", "detail": str(error)}
        persist_private(wip, f"ledger-head-transport-{key}.json", json.dumps(decision, sort_keys=True))


def retain_accepted_head(record: Any, plan: Mapping[str, Any], evidence: Mapping[str, Any],
                         *, candidate: str, ledger_root: Path, suite: str | None = None) -> dict[str, Any]:
    """Parent-only transport after the candidate's existing merge gate succeeds.

    *suite* (SPEC-NS-KIT-348) retains one declared suite's head record against
    its one-suite plan view, under its own transport name.
    """
    if plan.get('ledger_head') != evidence.get('ledger_head'):
        raise LedgerError('head identity differs from private dispatch evidence')
    if suite is not None:
        plan = suite_head_plan(plan, suite)
    elif isinstance((plan.get('ledger_head') or {}).get('suites'), list):
        raise LedgerError('multi-suite head proof needs its suite name')
    errors = head_run_errors(record, plan=plan)
    if errors:
        raise LedgerError(errors[0])
    if candidate_revision_digest(candidate) != evidence.get('candidate_revision_digest') or not re.fullmatch(r'[A-Z][A-Z0-9-]*', plan['spec_id']):
        raise LedgerError('head candidate/spec identity mismatch')
    retained = copy.deepcopy(record)
    retained['head_admission'] = {'kind': 'accepted-merge-gate-v1', 'candidate': candidate, 'executed_head': record['commit'],
        'spec_id': plan['spec_id'], 'plan_digest': _head_plan_digest(plan),
        'original_receipt_digest': record['receipt_digest'], 'accepted_at': _iso(utc_now())}
    retained['receipt_digest'] = _receipt_digest(retained)
    write_ledger(ledger_transport_root(ledger_root) / f"ledger-head-{suite_transport_key(plan['spec_id'], suite)}.json", retained)
    return retained


# --------------------------------------------------------------------------- verdict assembly
# SPEC-NS-KIT-002-004: the kit, not the verifier, derives scope, the five classification lists,
# identity and schema shape.  The embedded pinned-validator.md validator stays the only judge: it is run,
# never reimplemented, before anything is written.

class ArmIsolationError(ValueError):
    """Arm isolation (R3) violated; ``reason`` is a controller reason code."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason, self.detail = reason, detail


class TrustedKitError(RuntimeError):
    """The main branch's trusted copy of the kit cannot be established (R5)."""


if _native_evidence is not None:
    VerdictAssemblyError = _native_evidence.VerdictAssemblyError
else:  # Static-only standalone inspection; native methods require the bundle.
    class VerdictAssemblyError(ValueError):
        """The verifier-supplied input or a raw sample cannot yield a verdict."""



ARM_LABELS = ("baseline", "head")
TRUSTED_KIT_ENV = "NIGHTSHIFT_TRUSTED_KIT_RECORD"
SKILL_RELATIVE_PATH = "Skills/nightshift/SKILL.md"
# SPEC-NS-KIT-101 R1/R2: the pinned executable blocks live in these guides, one marker -> one guide.
# This map is the single source for the guide loader and for the trusted-kit snapshot set.
GUIDES_RELATIVE_DIR = "guides"
PINNED_BLOCK_GUIDES = {
    "# NIGHTSHIFT-VERDICT-VALIDATOR-BEGIN": "pinned-validator.md",
    "# NIGHTSHIFT-BRIEF-CHECK-BEGIN": "pinned-checks.md",
    "# NIGHTSHIFT-SCOPE-GATE-BEGIN": "pinned-checks.md",
    "<!-- NIGHTSHIFT-VERIFIER-BRIEF-BEGIN -->": "pinned-briefs.md",
    "<!-- NIGHTSHIFT-VERIFIER-BRIEF-NOSUITE-BEGIN -->": "pinned-briefs.md",
}
TEMPLATE_GUIDE = "pinned-briefs.md"
PINNED_GUIDE_NAMES = tuple(sorted({*PINNED_BLOCK_GUIDES.values(), TEMPLATE_GUIDE}))
VERDICT_TEMPLATE_SENTENCE = "This is the canonical verdict-JSON template block."


def interpreter_identity() -> str:
    return f"{platform.python_implementation()} {platform.python_version()}"


def build_arm_isolation(
    devices: Mapping[str, str] | None = None, runtimes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """R3: the plan's isolation block -- distinct per-arm devices, or sequential execution."""
    runtime = {arm: (runtimes or {}).get(arm) for arm in ARM_LABELS}
    interpreter = interpreter_identity()
    if devices:
        if set(devices) != set(ARM_LABELS) or not all(
            isinstance(v, str) and v.strip() for v in devices.values()
        ):
            raise ArmIsolationError("arm_isolation_invalid", "a device is required for each of baseline and head")
        if devices["baseline"] == devices["head"]:
            raise ArmIsolationError(
                "arm_device_overlap", f"both arms are assigned device {devices['baseline']!r}",
            )
        if not all(runtime.values()):
            raise ArmIsolationError("surface_env_gap", "a runtime is required for each arm when devices are assigned")
        mode, assigned = "devices", {arm: devices[arm] for arm in ARM_LABELS}
    else:
        mode, assigned = "sequential", None
    if None not in runtime.values() and runtime["baseline"] != runtime["head"]:
        raise ArmIsolationError(
            "surface_env_gap",
            f"arm runtimes differ: baseline {runtime['baseline']!r}, head {runtime['head']!r}",
        )
    # `interpreter` is the dispatcher's own identity, recorded for audit; the suite may run under
    # another interpreter (e.g. `uv run`), so only an explicit runtime and arm equality gate.
    return {"mode": mode, "devices": assigned, "runtime": runtime, "interpreter": interpreter}


_ABSENT_WINDOW_TEXT = {"", "none", "null"}


def _window_value(value: Any) -> str | None:
    """A window end as text, or None when it is absent (None, empty, or a stringified null)."""
    if value is None:
        return None
    text = str(value).strip()
    return None if text.lower() in _ABSENT_WINDOW_TEXT else text


def _recorded_arm_isolation(observed: Mapping[str, Any]) -> dict[str, Any]:
    """R6: the arm_isolation as recorded in the verdict, without absent-equivalent window fields."""
    out = {key: value for key, value in observed.items() if key not in ARM_LABELS}
    for arm in ARM_LABELS:
        entry = dict(observed[arm])
        for key in ("started_at", "ended_at"):
            if key in entry and _window_value(entry[key]) is None:
                del entry[key]
        out[arm] = entry
    return out


def check_observed_arm_isolation(plan_isolation: Mapping[str, Any], observed: Any) -> None:
    """R3: reject a verdict whose arms overlapped or used a runtime unlike the plan, before any judgment."""
    if not isinstance(observed, Mapping) or not all(isinstance(observed.get(a), Mapping) for a in ARM_LABELS):
        raise ArmIsolationError(
            "arm_isolation_missing",
            'input must record arm_isolation for baseline and head: {"baseline": {"runtime": ...}, "head": {"runtime": ...}}'
        )
    runtime = plan_isolation.get("runtime") or {}
    seen_runtime = {arm: observed[arm].get("runtime") for arm in ARM_LABELS}
    if not all(isinstance(v, str) and v.strip() for v in seen_runtime.values()):
        raise ArmIsolationError("arm_isolation_missing", "each arm must record the runtime it ran on")
    if seen_runtime["baseline"] != seen_runtime["head"]:
        raise ArmIsolationError(
            "surface_env_gap",
            f"arms ran on different runtimes: baseline {seen_runtime['baseline']!r}, head {seen_runtime['head']!r}",
        )
    for arm in ARM_LABELS:
        if runtime.get(arm) is not None and seen_runtime[arm] != runtime[arm]:
            raise ArmIsolationError(
                "surface_env_gap", f"{arm} ran on runtime {seen_runtime[arm]!r}, plan assigns {runtime[arm]!r}",
            )
    devices = plan_isolation.get("devices")
    if devices:
        seen = {arm: observed[arm].get("device") for arm in ARM_LABELS}
        if seen["baseline"] == seen["head"]:
            raise ArmIsolationError("arm_device_overlap", f"both arms ran on device {seen['baseline']!r}")
        for arm in ARM_LABELS:
            if seen[arm] != devices.get(arm):
                raise ArmIsolationError(
                    "arm_device_mismatch", f"{arm} ran on {seen[arm]!r}, plan assigns {devices.get(arm)!r}",
                )
        return
    spans = {}
    for arm in ARM_LABELS:
        start, end = (_window_value(observed[arm].get(k)) for k in ("started_at", "ended_at"))
        if start is None and end is None:
            continue
        if start is None or end is None:
            raise ArmIsolationError("arm_isolation_invalid", f"{arm} window needs both started_at and ended_at")
        try:
            spans[arm] = (datetime.fromisoformat(start), datetime.fromisoformat(end))
        except ValueError as exc:
            raise ArmIsolationError("arm_isolation_invalid", f"{arm} window is not ISO-8601: {exc}") from exc
    if len(spans) == 2 and spans["baseline"][0] < spans["head"][1] and spans["head"][0] < spans["baseline"][1]:
        raise ArmIsolationError("arm_overlap", "sequential arms ran at overlapping times")


# ---- trusted tooling (R5)

def _plain_git(repo: Path, *args: str, check: bool = True) -> str | None:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    if result.returncode:
        if check:
            raise TrustedKitError(result.stderr.strip() or f"git {args[0]} failed")
        return None
    return result.stdout


def _main_kit_entries(source: Path, main_branch: str, kit_rel: str) -> tuple[str | None, dict[str, str]]:
    commit = _plain_git(source, "rev-parse", "--verify", f"{main_branch}^{{commit}}", check=False)
    if commit is None:
        return None, {}
    commit = commit.strip()
    listing = _plain_git(source, "ls-tree", "-r", "-z", commit, "--", f"{kit_rel}/", check=False) or ""
    entries: dict[str, str] = {}
    for record in listing.split("\0"):
        meta, _, path = record.partition("\t")
        parts = meta.split()
        if len(parts) == 3 and parts[1] == "blob":
            entries[path] = parts[2]
    skill = _plain_git(source, "rev-parse", "--verify", f"{commit}:{kit_rel}/{SKILL_RELATIVE_PATH}", check=False)
    if skill:
        entries[SKILL_RELATIVE_PATH] = skill.strip()
    pinned = {SKILL_RELATIVE_PATH}
    for guide in PINNED_GUIDE_NAMES:  # R2: the guides the verifier reads travel with SKILL.md
        rel = f"{GUIDES_RELATIVE_DIR}/{guide}"
        oid = _plain_git(source, "rev-parse", "--verify", f"{commit}:{kit_rel}/{rel}", check=False)
        if oid:
            entries[rel] = oid.strip()
            pinned.add(rel)
    prefix = '' if kit_rel == '.' else kit_rel.rstrip('/') + '/'
    relative = {name[len(prefix):]: oid for name, oid in entries.items()
                if name.startswith(prefix)}
    # Regular runtime packages travel as packages; report/run/test artifacts
    # never become executable tooling or public trusted-tool inventory.
    packages = {name.split('/')[0] for name in relative
                if name.count('/') == 1 and name.endswith('/__init__.py')
                and name.split('/')[0] not in {'reports', 'runs', 'tests', 'metrics'}}
    selected = {name: oid for name, oid in relative.items()
                if name.endswith('.py') and ('/' not in name or name.split('/')[0] in packages)}
    for name in pinned:
        if name in entries:
            selected[name] = entries[name]
    return commit, selected



def resolve_trusted_kit(
    source: Path, *, main_branch: str = "main", module_dir: Path | None = None,
) -> dict[str, Any]:
    """R5: compare the running kit with main's copy of it; record which copy is trusted.

    The record carries no absolute path.  ``matches`` is False when any main-tracked kit module
    (or SKILL.md, or a pinned guide) differs from the running one, i.e. the running copy is not main's.
    """
    here = (module_dir or Path(__file__).resolve().parent).resolve()
    source = Path(source).resolve()
    record: dict[str, Any] = {"main_branch": main_branch, "copy": "installed", "matches": False}
    own_top = _plain_git(here, "rev-parse", "--show-toplevel", check=False)
    source_top = _plain_git(source, "rev-parse", "--show-toplevel", check=False)
    if own_top is None or source_top is None:
        record["reason"] = "kit_not_in_git" if own_top is None else "source_not_git"
        return record
    own_top_path = Path(own_top.strip()).resolve()
    kit_rel = here.relative_to(own_top_path).as_posix() if here != own_top_path else "."
    in_candidate = own_top_path == Path(source_top.strip()).resolve()
    commit, entries = _main_kit_entries(source, main_branch, kit_rel)
    if commit is None or "verification_report.py" not in entries:
        if in_candidate:
            raise TrustedKitError(
                f"{main_branch} has no tracked kit at {kit_rel}; the candidate's own copy cannot be trusted"
            )
        record["reason"] = "main_has_no_kit"
        return record
    paths = [here / n for n in entries]
    hashed = subprocess.run(
        ["git", "hash-object", "--no-filters", "--stdin-paths"],
        input="\n".join(str(p) for p in paths if p.is_file()) + "\n",
        capture_output=True, text=True, check=False, cwd=here,
    ).stdout.split()
    local = dict(zip([n for n, p in zip(entries, paths) if p.is_file()], hashed))
    differing = sorted(n for n, oid in entries.items() if local.get(n) != oid)
    bodies = _git_batch_blobs(source, entries.values())
    record.update({
        "copy": "main", "main_commit": commit, "kit_path": kit_rel, "matches": not differing,
        "differing": differing,
        "snapshot_paths": sorted(entries),
        "sha256": {
            name: hashlib.sha256(bodies[entries[name]]).hexdigest()
            for name in entries
        },
    })
    record["_entries"] = entries
    return record


def materialize_trusted_kit(source: Path, record: Mapping[str, Any], destination: Path) -> Path:
    """Write main's kit modules, SKILL.md and the pinned guides from the object database into ``destination``."""
    entries = record["_entries"]
    bodies = _git_batch_blobs(Path(source).resolve(), entries.values())
    destination.mkdir(parents=True, exist_ok=True)
    for name, oid in entries.items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(bodies[oid])
    return destination


def public_trusted_record(record: Mapping[str, Any], *, reexecuted: bool) -> dict[str, Any]:
    return {**{k: v for k, v in record.items() if not k.startswith("_")}, "reexecuted": reexecuted}


def ensure_trusted_kit(source: Path, argv: list[str], *, main_branch: str = "main") -> tuple[dict[str, Any], int | None]:
    """R5: return (record, None) when running main's copy, else re-run the command from it.

    A candidate that modified the kit is still verified by main's copy: this process
    materializes main's modules into a private directory, re-executes the same argv there and
    returns its exit code.  The record travels to the child through the environment.
    """
    inherited = os.environ.get(TRUSTED_KIT_ENV)
    if inherited:
        record = json.loads(inherited)
        expected = (record.get("sha256") or {}).get("verification_report.py")
        if record.get("reexecuted") and expected != hashlib.sha256(Path(__file__).read_bytes()).hexdigest():
            raise TrustedKitError("re-executed copy does not match the recorded main copy")
        if record.get("reexecuted"):
            declared = record.get('snapshot_paths')
            if declared is not None and (not isinstance(declared, list)
                    or any(not isinstance(name, str) for name in declared)
                    or len(set(declared)) != len(declared)
                    or set(declared) != set(record.get('sha256') or {})
                    or 'verification_report.py' not in declared):
                raise TrustedKitError('incomplete recorded trusted-tool snapshot')
            for name, digest in (record.get("sha256") or {}).items():
                relative = PurePosixPath(name)
                if (relative.is_absolute() or not relative.parts or relative.as_posix() != name
                        or any(part in {'', '.', '..'} for part in relative.parts)
                        or '\\' in name):
                    raise TrustedKitError("invalid recorded trusted-tool path")
                target = Path(__file__).resolve().parent / relative
                if (target.is_symlink() or any(parent.is_symlink() for parent in target.parents
                        if parent != Path(__file__).resolve().parent and parent.is_relative_to(Path(__file__).resolve().parent))
                        or not target.is_file()
                        or hashlib.sha256(target.read_bytes()).hexdigest() != digest):
                    raise TrustedKitError("re-executed dependency does not match the recorded main copy")
        return record, None
    record = resolve_trusted_kit(source, main_branch=main_branch)
    if record["copy"] != "main" or record["matches"]:
        return public_trusted_record(record, reexecuted=False), None
    public = public_trusted_record(record, reexecuted=True)
    with tempfile.TemporaryDirectory(prefix="ns-trusted-kit-") as scratch:
        kit = materialize_trusted_kit(source, record, Path(scratch) / "kit")
        proc = subprocess.run(
            [sys.executable, str(kit / "verification_report.py"), *argv],
            env={**os.environ, TRUSTED_KIT_ENV: json.dumps(public, sort_keys=True)}, check=False,
        )
    return public, proc.returncode


# ---- raw sample parsing

_PYTEST_FAIL_LINE_RE = _native_evidence._PYTEST_FAIL_LINE_RE if _native_evidence is not None else (re.compile('^(?:FAILED|ERROR) (\\S+?)(?: - .*)?$', re.M))


_UNITTEST_RAN_RE = _native_evidence._UNITTEST_RAN_RE if _native_evidence is not None else (re.compile('^Ran (\\d+) tests? in [\\d.]+s\\s*$', re.M))
_UNITTEST_RESULT_RE = _native_evidence._UNITTEST_RESULT_RE if _native_evidence is not None else (re.compile('^(OK|FAILED) ?(?:\\((.*)\\))?\\s*$', re.M))
_UNITTEST_HEADER_RE = _native_evidence._UNITTEST_HEADER_RE if _native_evidence is not None else (re.compile('^(?:FAIL|ERROR): (\\S+) \\(([\\w.]+)\\)(?: .*)?$', re.M))
_XCODE_CASE_RE = _native_evidence._XCODE_CASE_RE if _native_evidence is not None else (re.compile("^Test Case '-\\[(\\S+) (\\S+)\\]' (passed|failed|skipped)\\b", re.M))
_XCODE_SUMMARY_RE = _native_evidence._XCODE_SUMMARY_RE if _native_evidence is not None else (re.compile('^\\s*Executed (\\d+) tests?, with (?:(\\d+) tests? skipped and )?(\\d+) failures?\\b', re.M))
_SAMPLE_FORMATS_MESSAGE = _native_evidence._SAMPLE_FORMATS_MESSAGE if _native_evidence is not None else ('the raw output matches no accepted sample format. Accepted: pytest -q (a summary line such as \'3 passed in 0.1s\'), junit XML, python -m unittest (\'Ran N tests in Xs\' then OK or FAILED (...) with FAIL:/ERROR: headers), xcodebuild test (\'Test Case ... passed|failed\' lines and \'Executed N tests, with F failures\'). Any other runner: supply a structured sample {"executed": true, "failing": [names], "failed": n, "passed": n, "skipped": n} with failed == len(failing)')


def _parse_pytest_text(text: str, summary: list[str]) -> dict[str, Any]:
    # Pytest captures child runner output inside failure diagnostics. Only the
    # final outer short-summary section owns top-level failure membership.
    return _evidence_codec()._parse_pytest_text(text, summary)


def _parse_unittest_text(text: str) -> dict[str, Any]:
    return _evidence_codec()._parse_unittest_text(text)


def _parse_xcodebuild_text(text: str) -> dict[str, Any]:
    return _evidence_codec()._parse_xcodebuild_text(text)


def parse_raw_sample(text: str) -> dict[str, Any]:
    """Parse one raw per-sample output (junit xml, pytest -q, unittest or xcodebuild text) into a verdict sample.

    Detection is by evidence, not order: a text that matches more than one recogniser is refused.
    """

    return _evidence_codec().parse_raw_sample(text)


def _parse_junit(text: str) -> dict[str, Any]:
    return _evidence_codec()._parse_junit(text)


def classify_sample_sets(baseline: list[set[str]], head: list[set[str]], *, known_flaky_waived: list[str] | None = None) -> dict[str, list[str]]:
    """Existing five lists; qualified flakes are removed before every formula."""
    if known_flaky_waived is not None:
        from known_flaky import classify_sets
        return classify_sets(baseline, head, known_flaky_waived)
    b_any, b_all = set().union(*baseline), set.intersection(*baseline)
    h_any, h_all = set().union(*head), set.intersection(*head)
    return {
        "regressed": sorted(h_all - b_any),
        "newly_flaky": sorted((h_any - h_all) - b_any),
        "flaky_observed": sorted((h_any - h_all) | ((b_any - b_all) & h_any)),
        "fixed": sorted(b_all - h_any),
        "flake_resolved": sorted((b_any - b_all) - h_any),
    }


# ---- scope

def safe_canonical_protocol_files(kit_dir: Path) -> frozenset[str] | None:
    """Read the literal or registry-backed declaration without candidate execution.

    The registry dialect is deliberately inert: literal tuples, an annotations
    future import and undecorated functions without evaluated defaults. Its
    protocol accessor must be exactly a fresh list of the declared tuple.
    Unknown indirection/mutation refuses instead of importing the candidate.
    """
    import ast
    from pathlib import Path

    def declaration(tree, name):
        rows = [n for n in tree.body if isinstance(n, ast.Assign)
                and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                and n.targets[0].id == name]
        stores = [n for n in ast.walk(tree) if isinstance(n, ast.Name)
                  and isinstance(n.ctx, (ast.Store, ast.Del)) and n.id == name]
        return rows[0].value if len(rows) == len(stores) == 1 else None

    def inventory(value):
        values = ast.literal_eval(value)
        if (not isinstance(values, (list, tuple)) or not values
                or any(not isinstance(v, str) or not v or v != v.strip()
                       or v.startswith('/') or '\\' in v
                       or any(ord(c) < 32 or ord(c) == 127 for c in v)
                       or any(p in ('', '.', '..') for p in v.split('/'))
                       or any(c in v for c in '*?[]{}') for v in values)
                or len(values) != len(set(values))):
            raise ValueError('invalid protocol declaration')
        return frozenset(values)

    try:
        root = Path(kit_dir)
        sync = root.parent / 'nightshift-sync.py'
        if root.is_symlink() or sync.is_symlink():
            return None
        tree = ast.parse(sync.read_text(encoding='utf-8'))
        value = declaration(tree, 'CANONICAL_PROTOCOL_FILES')
        if value is None:
            return None
        if not isinstance(value, ast.Call):
            return inventory(value)  # Retain the original literal declaration.
        if (not isinstance(value.func, ast.Name) or value.func.id != 'protocol_files'
                or value.args or value.keywords):
            return None
        bindings = [n for n in tree.body if isinstance(n, ast.ImportFrom)
                    for a in n.names if (a.asname or a.name) == 'protocol_files']
        if (len(bindings) != 1 or bindings[0].level
                or bindings[0].module != 'nightshift_contracts.managed_payload'
                or not any(a.name == 'protocol_files' and not a.asname for a in bindings[0].names)
                or any(isinstance(n, ast.Name) and n.id == 'protocol_files'
                       and isinstance(n.ctx, (ast.Store, ast.Del)) for n in ast.walk(tree))
                or any(isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name == 'protocol_files'
                       for n in tree.body)
                or any(isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
                       and n.value.id == 'CANONICAL_PROTOCOL_FILES' for n in ast.walk(tree))):
            return None
        directory = root / 'nightshift_contracts'
        registry = directory / 'managed_payload.py'
        if directory.is_symlink() or registry.is_symlink():
            return None
        registry_tree = ast.parse(registry.read_text(encoding='utf-8'))
        if sum(isinstance(n, ast.ImportFrom) and n.module == '__future__'
               and any(a.name == 'annotations' for a in n.names)
               for n in registry_tree.body) != 1:
            return None
        for node in registry_tree.body:
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                continue
            if (isinstance(node, ast.ImportFrom) and node.module == '__future__'
                    and not node.level and all(a.name == 'annotations' and not a.asname for a in node.names)):
                continue
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id in {'_PROTOCOL_FILES', '_SEED_FILES'}):
                ast.literal_eval(node.value)
                continue
            if (isinstance(node, ast.FunctionDef) and node.name not in {'list', '_PROTOCOL_FILES', '_SEED_FILES'}
                    and not node.decorator_list and not node.args.defaults
                    and not any(v is not None for v in node.args.kw_defaults)):
                continue
            return None
        accessors = [n for n in registry_tree.body if isinstance(n, ast.FunctionDef) and n.name == 'protocol_files']
        if len(accessors) != 1:
            return None
        accessor = accessors[0]
        if (accessor.args.args or accessor.args.posonlyargs or accessor.args.kwonlyargs
                or accessor.args.vararg or accessor.args.kwarg):
            return None
        expected = ast.parse('def protocol_files():\n    return list(_PROTOCOL_FILES)\n').body[0].body
        if [ast.dump(n, include_attributes=False) for n in accessor.body] != [ast.dump(n, include_attributes=False) for n in expected]:
            return None
        data = declaration(registry_tree, '_PROTOCOL_FILES')
        if not isinstance(data, ast.Tuple):
            return None
        return inventory(data)
    except (OSError, SyntaxError, ValueError, TypeError):
        return None



def harden_scope_guard() -> Any:
    """Pin this kit's physical resolver before replacing candidate-code loads."""
    expected = Path(__file__).resolve().with_name("scope_guard.py")
    if not expected.is_file():
        raise ImportError("trusted kit scope_guard.py is unavailable")
    import scope_guard
    if Path(getattr(scope_guard, "__file__", "") or "").resolve() != expected:
        raise ImportError("scope resolver imported outside the trusted kit")
    scope_guard._canonical_protocol_files = safe_canonical_protocol_files
    return scope_guard


@contextlib.contextmanager
def hardened_scope_guard():
    """`harden_scope_guard`, undone on exit so an in-process caller's module stays stock."""
    import scope_guard

    original = scope_guard._canonical_protocol_files
    try:
        yield harden_scope_guard()
    finally:
        scope_guard._canonical_protocol_files = original


def derive_verdict_scope(
    surface: Path, spec_file: Path, *, main_root: Path | None = None, main_branch: str = "main",
) -> dict[str, list[str]]:
    """`scope` exactly as the embedded validator recomputes it (spec read from the head arm / main)."""
    with hardened_scope_guard() as scope_guard:
        return _derive_verdict_scope(
            scope_guard, surface, spec_file, main_root=main_root, main_branch=main_branch)


def verifier_scope_inventory(surface: Path) -> list[str]:
    """Read the complete assigned inventory; this grants no scope or acceptance."""
    with hardened_scope_guard() as scope_guard:
        return _verifier_scope_inventory(scope_guard, surface)


def _verifier_scope_inventory(scope_guard: Any, surface: Path) -> list[str]:
    env = _git_environment()
    refs = {arm: _run_git(surface, "rev-parse", "--verify", "--end-of-options",
                         f"verifier-{arm}^{{commit}}").strip() for arm in ARM_LABELS}
    diff = subprocess.run(
        ["git", "diff", "--no-ext-diff", "--no-textconv", "-z", "--name-only",
         "--diff-filter=ACDMR", refs["baseline"], refs["head"], "--"],
        cwd=surface, capture_output=True, env=env,
    )
    if diff.returncode:
        raise VerdictAssemblyError("cannot diff verifier-baseline..verifier-head in the surface")
    return scope_guard.merge_source_intake_inventory(
        surface, sorted(p for p in diff.stdout.decode("utf-8", "surrogateescape").split("\0") if p),
        env=env, refs=refs)


def _derive_verdict_scope(
    scope_guard: Any, surface: Path, spec_file: Path, *, main_root: Path | None, main_branch: str,
) -> dict[str, list[str]]:
    kit_dir = spec_file.resolve().parent.parent
    spec_text = spec_file.read_text(encoding="utf-8")
    if main_root is None and SPEC_PROJECTION_MARKER in spec_text and "<earlier-attempt-artifact-" in spec_text:
        raise VerdictAssemblyError(
            "the spec copy carries placeholdered scope entries; pass --main-root so scope is read from main"
        )
    scope = scope_guard.resolve_scope(spec_text)
    diff_paths = _verifier_scope_inventory(scope_guard, surface)
    project_root = Path(surface)
    try:
        spec_relpath = str(spec_file.resolve().relative_to(project_root.resolve()))
    except ValueError:
        spec_relpath = str(spec_file)
    if main_root is not None:
        main_relpath = None
        for base in (main_root.resolve(), project_root.resolve()):
            try:
                rel = spec_file.resolve().relative_to(base)
            except ValueError:
                continue
            if rel.parts and rel.parts[0] in ("verifier-baseline", "verifier-head"):
                rel = Path(*rel.parts[1:])
            main_relpath = str(rel)
            break
        main_relpath = main_relpath or spec_relpath
        shown = subprocess.run(
            ["git", "show", f"{main_branch}:{main_relpath}"], cwd=main_root, capture_output=True, text=True,
        )
        if shown.returncode:
            raise VerdictAssemblyError(f"cannot read {main_branch}:{main_relpath} from the main root for scope")
        spec_text = shown.stdout
        scope = scope_guard.scope_from_main(main_root, main_relpath, main_branch)
    amend_globs: list[str] = []
    heading = re.search(r"^## Scope Amendments\s*$([\s\S]*?)(?=^## |\Z)", spec_text, re.M)
    if heading:
        for line in heading.group(1).split("\n"):
            s = line.strip()
            if not s.startswith("|") or re.match(r"^\|[\s:|-]*\|?$", s):
                continue
            cells = [c.strip() for c in s.strip("|").split("|")]
            if not any(cells) or cells[0] == "Date" or len(cells) < 5 or not cells[1]:
                continue
            amend_globs.append(cells[1])
    out_of_scope, amended = [], []
    for path in diff_paths:
        if scope_guard.classify_write(path, scope, project_root, kit_dir, spec_relpath).allowed:
            continue
        (amended if any(scope_guard._glob_match(g, path) for g in amend_globs) else out_of_scope).append(path)
    return {"checked": diff_paths, "out_of_scope": sorted(out_of_scope), "amended": sorted(amended)}


# ---- assembly

def guide_dirs(skill_path: Path) -> list[Path]:
    """Where the guides of the kit holding ``skill_path`` live (SPEC-NS-KIT-101 R1).

    The kit layout puts SKILL.md at ``<kit>/Skills/nightshift/SKILL.md`` and the guides at
    ``<kit>/guides``; a global skill install delivers them beside SKILL.md (BUG-NS-KIT-102).
    ``--skill`` therefore implies its own kit root; nothing is read from anywhere else.
    """
    skill = Path(skill_path).resolve()
    return [skill.parents[2] / GUIDES_RELATIVE_DIR, skill.parent / GUIDES_RELATIVE_DIR]


def load_guide(skill_path: Path, name: str) -> str:
    """The text of the named guide, resolved from the kit that holds ``skill_path``; fails closed."""
    for directory in guide_dirs(skill_path):
        candidate = directory / name
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    raise VerdictAssemblyError(f"guide {name} not found beside {skill_path}; pass --skill of a kit that ships it")


def _load_validator_source(skill_path: Path) -> str:
    begin, end = "# NIGHTSHIFT-VERDICT-VALIDATOR-BEGIN", "# NIGHTSHIFT-VERDICT-VALIDATOR-END"
    text = load_guide(skill_path, PINNED_BLOCK_GUIDES[begin])
    if begin not in text or end not in text:
        raise VerdictAssemblyError("pinned-validator.md carries no embedded verdict validator")
    return text[text.index(begin):text.index(end) + len(end)]


def locate_skill(explicit: Path | None = None) -> Path:
    candidates = [explicit] if explicit else [
        Path(__file__).resolve().parent / SKILL_RELATIVE_PATH,
        Path.home() / ".claude" / "skills" / "nightshift" / "SKILL.md",
    ]
    for candidate in candidates:
        if candidate is not None and candidate.is_file():
            return candidate
    raise VerdictAssemblyError("SKILL.md (embedded verdict validator) not found; pass --skill")



def validate_known_flaky_suite(plan, suite, *, project_root=None):
    """Trusted intake re-reads baseline policy rather than accepting recorded claims."""
    if not isinstance(plan, Mapping):
        raise VerdictAssemblyError('known_flaky_trusted_dispatch_context_required')
    import known_flaky
    expected = Path(__file__).resolve().with_name('known_flaky.py')
    if Path(known_flaky.__file__).resolve() != expected:
        raise VerdictAssemblyError('known_flaky_trusted_reader_unavailable')
    return known_flaky.validate_suite_projection(plan, suite, project_root=project_root)


def validate_known_flaky_summary(verdict):
    import known_flaky
    expected = known_flaky.aggregate(verdict.get('suites') or [])
    declared = verdict.get('known_flaky')
    if json.dumps(expected, sort_keys=True) != json.dumps(declared, sort_keys=True):
        raise VerdictAssemblyError('known_flaky_count_or_visibility_disagrees')
    return expected

def run_embedded_validator(
    verdict_path: Path, spec_file: Path, surface: Path, main_root: Path | None, main_branch: str,
    skill_path: Path, *, dispatch_plan: Mapping[str, Any] | None = None,
    sampling_anchor: SamplingAnchor | None = None,
    attestation_evidence: Mapping[str, Any] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the embedded validator with this (trusted) kit's scope_guard pinned in sys.modules.

    Verify and harden this kit's physical resolver before reading worker data, then pass
    that exact object through caller-owned runpy globals. The standalone validator's
    intended-kit import route is not used, so candidate code cannot supply the classifier.
    Bytecode is not written (it would dirty the arm).
    """
    if dispatch_plan and 'source_review_contract' in dispatch_plan:
        from source_compliance import validate_verdict
        try:
            validate_verdict(dispatch_plan, json.loads(verdict_path.read_text(), object_pairs_hook=_unique_json_object))
        except (ValueError, TypeError, KeyError, OSError) as error:
            return subprocess.CompletedProcess(['source-review-parent-validator'], 1,
                stdout=f'SCHEMA:     reject: {error}\nGATE:       reject\n', stderr='')
    if ((attestation_evidence is not None and not isinstance(attestation_evidence, Mapping))
            or (dispatch_plan is not None and not isinstance(dispatch_plan, Mapping))):
        return subprocess.CompletedProcess(['attested-parent-validator'], 1,
            stdout='SCHEMA:     reject: attestation_approval_mismatch\nGATE:       reject\n', stderr='')
    if ((dispatch_plan or {}).get('attested_clauses') or (dispatch_plan or {}).get('parent_capture_history_required')
            or (attestation_evidence is not None and any(attestation_evidence.get(key) is not None
                for key in ('attested_capture', 'attested_evidence_declaration', 'retained_capture_history')))):
        try:
            if attestation_evidence is None:
                raise ValueError('attestation_approval_mismatch: private parent evidence required')
            verdict = json.loads(verdict_path.read_text(), object_pairs_hook=_unique_json_object)
            capture = attestation_evidence.get('attested_capture') or attestation_evidence['retained_capture_history']
            validate_dispatch_identity(dispatch_plan=dict(dispatch_plan or {}), containment_evidence=dict(attestation_evidence),
                verdict=verdict, spec_id=str(dispatch_plan['spec_id']), run_id=str(dispatch_plan['run_id']),
                candidate_revision=capture['source_head'])
        except (KeyError, TypeError, ValueError, OSError) as error:
            reason = str(error).split(':', 1)[0]
            if reason not in ATTESTATION_REFUSALS:
                reason = 'attestation_approval_mismatch'
            return subprocess.CompletedProcess(['attested-parent-validator'], 1,
                stdout=f'SCHEMA:     reject: {reason}\nGATE:       reject\n', stderr='')
    if ((dispatch_plan or {}).get('suite_selection') is not None
            or (attestation_evidence or {}).get('suite_capture') is not None):
        try:
            if attestation_evidence is None:
                raise ValueError('suite_capture_required')
            verdict = json.loads(verdict_path.read_text(), object_pairs_hook=_unique_json_object)
            capture = attestation_evidence['suite_capture']
            validate_dispatch_identity(dispatch_plan=dict(dispatch_plan), containment_evidence=dict(attestation_evidence),
                verdict=verdict, spec_id=str(dispatch_plan['spec_id']), run_id=str(dispatch_plan['run_id']),
                candidate_revision=capture['head_ref'])
        except (KeyError, TypeError, ValueError, OSError) as error:
            return subprocess.CompletedProcess(['suite-parent-validator'], 1,
                stdout=f'SCHEMA:     reject: {error}\nGATE:       reject\n', stderr='')
    with tempfile.TemporaryDirectory(prefix="ns-validator-") as scratch:
        script = Path(scratch) / "validate_verdict.py"
        script.write_text(_load_validator_source(skill_path), encoding="utf-8")
        argv = [str(verdict_path), str(spec_file), str(surface)]
        if main_root is not None:
            argv += [str(main_root), main_branch]
        plan_path = Path(scratch) / "dispatch-plan.json"
        plan_path.write_text(json.dumps(dispatch_plan), encoding="utf-8")
        anchor_path = Path(scratch) / "trusted-sampling-context.json"
        anchor_path.write_text(json.dumps(_sampling_anchor_payload(sampling_anchor)))
        bootstrap = (
            "import runpy, sys, json; sys.path.insert(0, sys.argv[1]); import verification_report as v; "
            "scope=v.harden_scope_guard(); plan=json.load(open(sys.argv[2])); "
            "anchor=v._sampling_anchor_from_payload(json.load(open(sys.argv[3]))); sys.argv = sys.argv[4:]; "
            "runpy.run_path(sys.argv[0], run_name='__main__', init_globals={"
            "'_nightshift_sampling_checker':lambda *a,**kw:v.validate_expected_baseline_fix(*a,sampling_anchor=anchor,**kw),"
            "'_nightshift_attestation_checker':v.validate_attested_verdict_rows,"
            "'_nightshift_source_review_checker':__import__('source_compliance').validate_verdict,"
            "'_nightshift_known_flaky_checker':lambda suite:v.validate_known_flaky_suite(plan,suite,project_root=__import__('pathlib').Path(sys.argv[2]).resolve().parent.parent.parent),"
            "'_nightshift_known_flaky_summary_checker':v.validate_known_flaky_summary,"
            "'_nightshift_dispatch_plan':plan,'_nightshift_trusted_scope_guard':scope})"
        )
        return subprocess.run(
            [sys.executable, "-c", bootstrap, str(Path(__file__).resolve().parent), str(plan_path), str(anchor_path), str(script), *argv],
            capture_output=True, text=True, check=False,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )


def _read_sample(entry: Any, base: Path, *, collect_failure_messages: bool = False) -> dict[str, Any]:
    if not isinstance(entry, Mapping):
        raise VerdictAssemblyError("a sample must be an object")
    if "path" in entry or "output" in entry:
        source_execution = entry.get('source_execution')
        if source_execution is None and 'path' in entry:
            raw_path = base / str(entry['path'])
            receipt = raw_path.with_suffix('.process.json')
            if receipt.is_file():
                source_execution = {'path': str(receipt.resolve()), 'sha256': hashlib.sha256(receipt.read_bytes()).hexdigest()}
        text = entry["output"] if "output" in entry else (base / str(entry["path"])).read_text(encoding="utf-8", errors="replace")
        if "native" in entry:
            native = entry["native"]
            if not isinstance(native, Mapping):
                raise VerdictAssemblyError("native observation must be an object")
            record = suite_process_record(text, arm=str(entry.get("arm", "unknown")),
                invocation_identity=str(entry.get("invocation_identity", "unknown")),
                exit_code=native.get("exit_code"), timed_out=native.get("timed_out", False),
                denied=native.get("denied", False), diagnostic=entry.get("diagnostic"), evidence_root=base)
            if record["state"] != "completed":
                raise VerdictAssemblyError("native sample unavailable: " + str(record["evidence_gap"]))
            sample = {**record["summary"], "process": record}
            if source_execution is not None:
                sample["source_execution"] = source_execution
            if "sampling_observation" in entry:
                observation = entry["sampling_observation"]
                if not isinstance(observation, Mapping):
                    raise VerdictAssemblyError("sampling observation must be an object")
                sample["sampling_observation"] = {**observation, "output": text,
                    "native": dict(native), "arm": entry.get("arm"),
                    "invocation_identity": entry.get("invocation_identity")}
                for marker in ("executed", "reused", "ledger_digest", "diagnostic_probe"):
                    if marker in entry:
                        sample[marker] = entry[marker]
            if collect_failure_messages:
                from known_flaky import attach_observations
                sample = attach_observations(sample, text)
            return sample
        parsed = parse_raw_sample(text)
        if source_execution is not None:
            parsed["source_execution"] = source_execution
        if collect_failure_messages:
            from known_flaky import attach_observations
            parsed = attach_observations(parsed, text)
        return parsed
    return dict(entry)  # structured sample (reused ledger baseline, first-scaffold attempt)


def _assigned_head_scope_root(plan: Mapping[str, Any], spec_file: Path) -> Path:
    """Bind classification to the assigned checkout; Git inventory stays container-wide.

    This verifies local arm/spec coordinates. The existing parent identity gate
    still binds the public plan to private containment evidence and candidate.
    """
    import yaml

    try:
        raw_container = Path(plan["repository"])
        container = raw_container.resolve(strict=True)
        common = Path(_run_git(container, "rev-parse", "--git-common-dir").strip())
        common = (container / common).resolve()
        roots = {}
        for arm in ARM_LABELS:
            raw = Path(plan["arm_working_directories"][arm])
            if ".." in raw.parts or ".." in raw_container.parts:
                raise ValueError("traversal in assigned root")
            root = raw.resolve(strict=True)
            root.relative_to(container)
            if root == container or Path(_run_git(root, "rev-parse", "--show-toplevel").strip()).resolve() != root:
                raise ValueError("assigned arm is not a corresponding checkout")
            arm_common = Path(_run_git(root, "rev-parse", "--git-common-dir").strip())
            if (root / arm_common).resolve() != common:
                raise ValueError("foreign object database")
            ref = f"verifier-{arm}"
            if plan.get(f"{arm}_ref") != ref:
                raise ValueError("substituted arm reference")
            expected = plan[f"{arm}_commit"]
            if (_run_git(root, "rev-parse", "HEAD").strip() != expected
                    or _run_git(container, "rev-parse", ref).strip() != expected):
                raise ValueError("stale or swapped arm identity")
            roots[arm] = root
        if roots["baseline"] == roots["head"] or ".." in spec_file.parts:
            raise ValueError("aliased arms or spec traversal")
        spec = spec_file.resolve(strict=True)
        relative = spec.relative_to(roots["head"]).as_posix()
        kit_guard = spec.parent.parent / "scope_guard.py"
        if spec.parent.name != "specs" or not kit_guard.is_file():
            raise ValueError("spec has no corresponding kit")
        kit_guard.resolve().relative_to(roots["head"])
        text = spec.read_text(encoding="utf-8")
        front = yaml.safe_load(_spec_frontmatter(text)) or {}
        if (not isinstance(front, Mapping) or front.get("id") != plan["spec_id"]
                or _git_bytes(roots["head"], "show", f"HEAD:{relative}") != spec.read_bytes()):
            raise ValueError("foreign or changed spec contract")
        return roots["head"]
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, yaml.YAMLError) as error:
        raise VerdictAssemblyError(f"scope arm binding refused: {error}") from error


def assemble_verdict(
    plan: Mapping[str, Any], supplied: Mapping[str, Any], *, input_dir: Path, spec_file: Path,
    main_root: Path | None = None, main_branch: str = "main",
    sampling_anchor: SamplingAnchor | None = None,
) -> dict[str, Any]:
    """Build the verdict dict from the plan and the verifier's small input; no validation here."""
    check_observed_arm_isolation(plan.get("arm_isolation") or build_arm_isolation(), supplied.get("arm_isolation"))
    acs, suites_in = supplied.get("acs"), supplied.get("suites", [])
    if not isinstance(acs, list) or not all(isinstance(a, Mapping) for a in acs):
        raise VerdictAssemblyError("input.acs must be a list of {id, status, evidence} objects")
    if not isinstance(suites_in, list):
        raise VerdictAssemblyError("input.suites must be a list")
    import known_flaky
    project_root_for_flakes = Path(spec_file).resolve().parent.parent.parent
    try:
        register = known_flaky.plan_register(plan, project_root=project_root_for_flakes)
        paths = known_flaky.plan_paths(plan, project_root=project_root_for_flakes) if register.present else ()
    except ValueError as error:
        raise VerdictAssemblyError(str(error)) from error
    suites: list[dict[str, Any]] = []
    commands = list(plan.get("suite_commands") or [])
    for index, item in enumerate(suites_in):
        name = item.get("name") or f"suite-{index + 1}"
        arms: dict[str, list[dict[str, Any]]] = {}
        for arm in ARM_LABELS:
            raw = (item.get("samples") or {}).get(arm)
            if arm == 'baseline' and raw in (None, []) and (plan.get('sampling') or {}).get('policy') == 'candidate_first_conditional_baseline':
                arms[arm] = []
                continue
            if not isinstance(raw, list) or not raw:
                raise VerdictAssemblyError(f"suite {name!r}: no {arm} samples supplied")
            parsed = []
            for number, entry in enumerate(raw):
                try:
                    parsed.append(_read_sample(entry, input_dir, **({"collect_failure_messages": True} if register.present else {})))
                except (VerdictAssemblyError, OSError) as exc:
                    raise VerdictAssemblyError(f"suite {name!r} {arm} sample {number}: {exc}") from exc
            arms[arm] = parsed
        suite: dict[str, Any] = {
            "name": name,
            "command": item.get("command") or (commands[index] if index < len(commands) else ""),
            "flaky_suspected": bool(item.get("flaky_suspected", (plan.get("sampling") or {}).get("flaky_suspected", False))),
            "samples": arms,
        }
        for key in ("launch_failures", "baseline_unavailable"):
            if key in item:
                suite[key] = item[key]
        qualified = None
        waived = set()
        if register.present:
            qualified = known_flaky.suite_qualification(register, suite, paths,
                command_kind=known_flaky.plan_command_kind(plan, suite, project_root=project_root_for_flakes))
            suite['known_flaky'] = qualified
            waived = set(qualified['known_flaky_waived'])
        if not arms['baseline']:
            if any((set(row.get('failing') or []) - waived)
                   or ((row.get('failed', 0) or row.get('exit_code', 0)) and not waived)
                   for row in arms['head']):
                raise VerdictAssemblyError('candidate failed: unresolved failure attribution requires explicit comparison admission')
            suite['baseline_not_required'] = {'policy': 'candidate_first_conditional_baseline',
                                               'reason': 'no_unresolved_comparison'}
        suite["classification"] = (
            {k: [] for k in ("regressed", "newly_flaky", "flaky_observed", "fixed", "flake_resolved")}
            if "baseline_unavailable" in item
            else classify_sample_sets(
                [set(s.get("failing") or []) for s in arms["baseline"]],
                [set(s.get("failing") or []) for s in arms["head"]],
                **({"known_flaky_waived": sorted(waived)} if register.present else {}),
            )
        )
        if register.present and "baseline_unavailable" in item:
            suite["classification"]["known_flaky_waived"] = []
        suites.append(suite)
    if contamination_exposures(supplied.get("contamination")) is None:
        raise VerdictAssemblyError(
            "contamination must be null or {class, timing[, detail]} objects (R2 closed values)"
        )
    dispute = supplied.get("premise_dispute")
    unregistered_failure = bool(register.present and not register.errors and any(
        set(sample.get("failing") or []) - set((suite.get("known_flaky") or {}).get("known_flaky_waived", []))
        for suite in suites for sample in suite["samples"]["head"]))
    derived = (
        "disputes_premise" if dispute
        else "fail" if unregistered_failure or any(a.get("status") == "fail" for a in acs) or any(s["classification"]["regressed"] for s in suites)
        else "pass"
    )
    stated = supplied.get("verdict")
    if stated is not None and stated != derived and not (stated == "fail" and derived == "pass"):
        raise VerdictAssemblyError(f"stated verdict {stated!r} contradicts the supplied evidence (derived {derived!r})")
    verdict_value = stated if stated is not None else derived
    surface = _assigned_head_scope_root(plan, spec_file)
    footprint = supplied.get("git_footprint")
    if footprint is None:
        before = plan.get("footprint_before")
        if not isinstance(before, Mapping):
            raise VerdictAssemblyError("no git_footprint supplied and the plan carries no footprint_before")
        after = capture_verifier_footprints({a: Path(plan["arm_working_directories"][a]) for a in ARM_LABELS})
        footprint = {
            a: {
                "tree_before": before[a]["tree"], "tree_after": after[a].tree,
                "porcelain_before": before[a]["porcelain"], "porcelain_after": after[a].porcelain,
            }
            for a in ARM_LABELS
        }
    if (plan.get("sampling") or {}).get("expected_baseline_fix") is not None:
        for suite in suites:
            suite["sampling_eligibility"] = expected_baseline_fix_eligibility(
                suite, plan=plan, footprint=footprint, suites=suites, sampling_anchor=sampling_anchor)
    return {
        "spec_id": plan["spec_id"],
        "branch": supplied.get("branch") or f"nightshift/{plan['spec_id']}-{plan['run_id']}",
        "baseline_commit": plan["baseline_commit"],
        "head_commit": plan["head_commit"],
        "identity_schema_version": plan["identity_schema_version"],
        "implementation_head_digest": plan["implementation_head_digest"],
        **({"suite_selection": copy.deepcopy(plan["suite_selection"]),
             "verification_lane": plan["verification_lane"]} if "suite_selection" in plan else {}),
        **({"source_review": supplied.get("source_review"), "source_failure_basis": supplied.get("source_failure_basis")}
           if "source_review_contract" in plan else {}),
        "verdict": verdict_value,
        "acs": [dict(a) for a in acs],
        "suites": suites,
        **({"known_flaky": known_flaky.aggregate(suites)} if register.present else {}),
        "git_footprint": footprint,
        "scope": derive_verdict_scope(surface, spec_file, main_root=main_root, main_branch=main_branch),
        "premise_dispute": dispute,
        "contamination": supplied.get("contamination"),
        "arm_isolation": _recorded_arm_isolation(supplied["arm_isolation"]),
    }


def _native_timing_target(plan, out_dir, metrics_dir=None):
    from nightshift_verification.native_context import _native_timing_target as implementation
    return implementation(plan, out_dir, metrics_dir, install_root=Path(__file__).resolve().parent)


def _record_native_timing(plan, payload, *, out_dir, arm, suite, sample,
                          invocation_identity=None, metrics_dir=None):
    from nightshift_verification.native_context import _record_native_timing as implementation
    return implementation(plan, payload, out_dir=out_dir, arm=arm, suite=suite, sample=sample, invocation_identity=invocation_identity, metrics_dir=metrics_dir, install_root=Path(__file__).resolve().parent)


def _publish_private_native_timings(plan, out_dir, metrics_dir):
    from record_metrics import append_timing_record, load_timing_sidecar, timing_sidecar_path
    try:
        rows = load_timing_sidecar(timing_sidecar_path(Path(out_dir) / 'timing' / 'metrics', str(plan['spec_id'])),
                                   run_id=plan.get('run_id'))['samples']
        for row in rows:
            append_timing_record(Path(metrics_dir), str(plan['spec_id']), 'sample', row, _parent_import=True)
    except (OSError, ValueError, TimeoutError) as error:
        print(f'warning: parent native timing publication unavailable: {error}', file=sys.stderr)


def _retained_sample_timing(entry, input_dir, plan, arm):
    """Read the sampler's own adjacent receipt; a prose/pass verdict proves no exit/time."""
    if not isinstance(entry, Mapping) or not isinstance(entry.get('path'), str):
        return {}
    root = Path(input_dir).resolve()
    raw = (root / entry['path']).resolve()
    if not raw.is_relative_to(root):
        return {}
    process = raw.with_suffix('.process.json')
    try:
        if process.is_symlink() or not process.resolve().is_relative_to(root) or process.stat().st_size > 8 * 1024 * 1024:
            return {}
        digest = hashlib.sha256()
        with raw.open('rb') as handle:
            while chunk := handle.read(65536):
                digest.update(chunk)
        receipt = json.loads(process.read_text())['retained_native']
        if not isinstance(receipt, Mapping):
            return {}
        if (receipt.get('kind') != 'native' or receipt.get('spec_id') != plan.get('spec_id')
                or receipt.get('run_id') != plan.get('run_id') or receipt.get('arm') != arm
                or receipt.get('raw_sha256') != digest.hexdigest()):
            return {}
        return receipt
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def record_admitted_sample_timings(plan, verdict, *, input_dir, spec_file, supplied=None, main_root=None, metrics_dir=None):
    """Append only samples already admitted by the unchanged canonical validator.

    Reused baseline data is not a new native attempt. Raw legacy outputs may
    lack endpoints/exit; retain that gap instead of deriving them from a pass.
    """
    if metrics_dir is None and main_root is not None:
        relative = Path(spec_file).resolve().relative_to(Path(plan['arm_working_directories']['head']).resolve())
        metrics_dir = (Path(main_root) / relative).parent.parent / 'metrics'
    for suite in verdict.get('suites', []):
        for arm, samples in suite.get('samples', {}).items():
            for index, sample in enumerate(samples, 1):
                if sample.get('reused') or sample.get('executed') is False:
                    continue
                observation = sample.get('sampling_observation') or {}
                source_suite = next((row for row in (supplied or {}).get('suites', []) if row.get('name') == suite['name']), {})
                source_rows = source_suite.get('samples', {}).get(arm, [])
                entry = source_rows[index - 1] if index <= len(source_rows) else {}
                native = _retained_sample_timing(entry, input_dir, plan, arm) or (sample.get('process') or {}).get('retained_native') or observation.get('native') or {}
                timing = {**native, **{key: observation[key] for key in ('started_at', 'ended_at') if key in observation}}
                identity = observation.get('invocation_identity') or native.get('invocation_identity')
                if not identity:
                    identity = hashlib.sha256(json.dumps([plan.get('run_id'), suite['name'], arm, index, sample], sort_keys=True).encode()).hexdigest()
                _record_native_timing(plan, timing, out_dir=input_dir, arm=arm, suite=suite['name'],
                    sample=native.get('sample', index), invocation_identity=identity, metrics_dir=metrics_dir)


def _source_refusal_report(error: ValueError, verdict: Mapping[str, Any]) -> str:
    """Add passive input context; never revalidate or authorize a refused verdict."""
    lines = [str(error)]
    for suite in verdict.get("suites", []):
        for arm, samples in suite.get("samples", {}).items():
            for index, sample in enumerate(samples):
                label = f"Reported sample, {suite.get('name')}/{arm}[{index}]"
                if sample.get("executed") is False:
                    lines.append(f"{label}: declared executed:false — not a passing sample")
                elif sample.get("passed", 0) == 0 and sample.get("failed", 0) == 0 and not sample.get("failing"):
                    lines.append(f"{label}: zero-count placeholder — no evidence the suite actually ran")
    footprint = verdict.get("git_footprint")
    for arm, row in (footprint.items() if isinstance(footprint, Mapping) else ()):
        keys = ("tree_before", "tree_after", "porcelain_before", "porcelain_after")
        if isinstance(row, Mapping) and all(isinstance(row.get(key), str) for key in keys):
            before = GitFootprint(row["tree_before"], row["porcelain_before"])
            after = GitFootprint(row["tree_after"], row["porcelain_after"])
            for message in verifier_footprint_errors(before, after):
                message = message.replace("added to the worktree", "added to the working tree")
                lines.append(f"Reported snapshots, {arm}: {message}")
    return "\n".join(lines)


def assemble_and_validate(
    plan: Mapping[str, Any], supplied: Mapping[str, Any], *, input_dir: Path, spec_file: Path,
    main_root: Path | None = None, main_branch: str = "main", skill_path: Path | None = None,
    sampling_anchor: SamplingAnchor | None = None,
    attestation_evidence: Mapping[str, Any] | None = None,
    metrics_dir: Path | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """R1/R2: assemble, run the embedded validator, and return (verdict or None, validator report).

    ``None`` means refused; the report then names the exact defect.
    """
    verdict = assemble_verdict(
        plan, supplied, input_dir=input_dir, spec_file=spec_file, main_root=main_root, main_branch=main_branch, sampling_anchor=sampling_anchor,
    )
    from source_compliance import SourceReviewRefusal, validate_verdict
    try:
        validate_verdict(plan, verdict)
    except SourceReviewRefusal as error:
        # The embedded validator can reproduce a native guard. A source refusal
        # must return before reaching it or recording any admitted timing.
        return None, _source_refusal_report(error, verdict)
    with tempfile.TemporaryDirectory(prefix="ns-verdict-") as scratch:
        draft = Path(scratch) / "verdict.json"
        draft.write_text(json.dumps(verdict, indent=2, sort_keys=True), encoding="utf-8")
        result = run_embedded_validator(
            draft, spec_file, _assigned_head_scope_root(plan, spec_file), main_root, main_branch, locate_skill(skill_path), dispatch_plan=plan, sampling_anchor=sampling_anchor,
            **({'attestation_evidence': attestation_evidence} if attestation_evidence is not None else {}),
        )
    report = (result.stdout + result.stderr).strip()
    if result.returncode == 0:
        try:
            record_admitted_sample_timings(plan, verdict, input_dir=input_dir, spec_file=spec_file,
                supplied=supplied, main_root=main_root, metrics_dir=metrics_dir)
        except (OSError, ValueError, TypeError) as error:
            print(f'warning: admitted timing observation unavailable: {error}', file=sys.stderr)
    return (verdict if result.returncode == 0 else None), report


class MergeGateRefused(ValueError):
    """BUG-NS-KIT-107: the branch tip or an identity field is not the verified candidate."""


def validate_risk_review_pair(plan: Mapping[str, Any], evidence: Mapping[str, Any],
    verdict: Mapping[str, Any], peer_review: Mapping[str, Any] | None, *,
    candidate: str, skill_path: Path | None = None,
    sampling_anchors: Mapping[str, SamplingAnchor] | None = None) -> dict[str, Any]:
    """Audit both required high-tier verdicts through the ordinary native gates.

    The peer is parent-owned plan/evidence/verdict data, never a worker's
    assertion that another pass happened. Slot labels alone do not authenticate
    harnesses; the parent retains dispatch custody. No retry/repair allowance,
    deployment approval or lifecycle authority is created by this function.
    """
    from risk_tier import risk_review_assignment_projection, _risk_json_hash
    from verifier_feedback import validate_verifier_verdict
    if not isinstance(peer_review, Mapping) or set(peer_review) != {'plan', 'evidence', 'verdict'}:
        raise MergeGateRefused('risk_second_pass_missing')
    anchors = {} if sampling_anchors is None else sampling_anchors
    if (not isinstance(anchors, Mapping) or set(anchors) - {'primary', 'adversarial'}
            or any(type(anchor) is not SamplingAnchor for anchor in anchors.values())):
        raise MergeGateRefused('risk_sampling_context_invalid')
    primary = {'plan': plan, 'evidence': evidence, 'verdict': verdict}
    review_group = None
    policy_hash = None
    databases = []
    accepted = []
    try:
        for role, item in (('primary', primary), ('adversarial', peer_review)):
            if any(not isinstance(item.get(key), Mapping) for key in ('plan', 'evidence', 'verdict')):
                raise ValueError('risk_second_pass_invalid')
            current_plan, current_evidence, current_verdict = (dict(item[key]) for key in ('plan', 'evidence', 'verdict'))
            assessment = current_evidence['risk_assessment']
            context = assessment['context']
            assignment = current_evidence['risk_review_assignment']
            public_assignment = risk_review_assignment_projection(assignment)
            if public_assignment['role'] != role or assessment['policy']['tier'] != 'high':
                raise ValueError('risk_second_pass_role_mismatch')
            group = {key: value for key, value in assignment.items() if key != 'role'}
            if review_group is None:
                review_group = group
                policy_hash = _risk_json_hash(assessment['policy'])
            elif (_risk_json_hash(group) != _risk_json_hash(review_group)
                    or _risk_json_hash(assessment['policy']) != policy_hash
                    or current_plan.get('spec_id') != plan.get('spec_id')
                    or current_plan.get('run_id') != plan.get('run_id')):
                raise ValueError('risk_second_pass_group_or_policy_mismatch')
            validate_dispatch_identity(dispatch_plan=current_plan, containment_evidence=current_evidence,
                verdict=current_verdict, spec_id=str(plan['spec_id']), run_id=str(plan['run_id']),
                candidate_revision=candidate)
            if current_plan.get('arm_working_directories') != current_evidence.get('surface_repositories'):
                raise ValueError('risk_second_pass_surface_mismatch')
            spec_file = Path(current_plan['arm_working_directories']['head']) / context['spec_path']
            surface = _assigned_head_scope_root(current_plan, spec_file)
            common = str(Path(_run_git(surface, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()).resolve())
            if common in databases:
                raise ValueError('risk_second_pass_shared_object_database')
            databases.append(common)
            expected_ac_ids = acceptance_criterion_ids(spec_file.read_text(encoding='utf-8'))
            validate_verifier_verdict(current_verdict, spec_id=str(plan['spec_id']),
                implementation_head_digest=current_plan['implementation_head_digest'],
                verifier_head_commit=current_plan['head_commit'], expected_ac_ids=expected_ac_ids,
                verifier_id=public_assignment['verifier_id'], implementer_ids=assignment['implementer_ids'],
                final_acceptance=True)
            if (current_verdict.get('verdict') != 'pass'
                    or any(row.get('status') != 'pass' for row in current_verdict['acs'])):
                raise ValueError('risk_second_pass_not_pass')
            with tempfile.TemporaryDirectory(prefix='ns-risk-review-audit-') as scratch:
                verdict_path = Path(scratch) / 'verdict.json'
                verdict_path.write_text(json.dumps(current_verdict), encoding='utf-8')
                audit = run_embedded_validator(verdict_path, spec_file, surface,
                    Path(context['parent_root']), context['main_branch'], locate_skill(skill_path),
                    dispatch_plan=current_plan, attestation_evidence=current_evidence,
                    sampling_anchor=anchors.get(role))
            if type(audit.returncode) is not int or audit.returncode != 0:
                raise ValueError('risk_second_pass_native_validation_failed')
            # Match both recorded footprints to the assigned launch observation
            # and the actual current arms; a clean-looking invented report cannot
            # stand in for this final physical read. This is not a historical
            # no-write proof beyond the existing before/after contract.
            physical = capture_verifier_footprints({arm: Path(current_plan['arm_working_directories'][arm]) for arm in ARM_LABELS})
            for arm in ARM_LABELS:
                observed = current_verdict['git_footprint'][arm]
                before = current_plan['footprint_before'][arm]
                if (observed['tree_before'] != before['tree'] or observed['porcelain_before'] != before['porcelain']
                        or observed['tree_after'] != physical[arm].tree or observed['porcelain_after'] != physical[arm].porcelain):
                    raise ValueError('risk_second_pass_footprint_mismatch')
            accepted.append({'role': role, 'verifier_id': public_assignment['verifier_id'],
                'implementation_head_digest': current_plan['implementation_head_digest'],
                'verdict_sha256': _risk_json_hash(current_verdict),
                'containment_evidence_sha256': current_plan['containment_evidence_sha256'],
                'native_audit_sha256': hashlib.sha256((audit.stdout + audit.stderr).encode()).hexdigest()})
        # Recheck current committed authority after the potentially long audits.
        # This does not assert an atomic multi-repository/OS snapshot.
        for item in (primary, peer_review):
            validate_dispatch_identity(dispatch_plan=dict(item['plan']), containment_evidence=dict(item['evidence']),
                verdict=dict(item['verdict']), spec_id=str(plan['spec_id']), run_id=str(plan['run_id']),
                candidate_revision=candidate)
    except (KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise MergeGateRefused('risk_required_reviews_rejected') from error
    return {'review_id': review_group['review_id'], 'candidate_revision_digest': candidate_revision_digest(candidate),
            'risk_policy_sha256': policy_hash, 'passes': accepted}


def check_merge_gate(
    plan: Mapping[str, Any], evidence: Mapping[str, Any], verdict: Mapping[str, Any],
    *, candidate: str, branch_head: str,
    risk_peer_review: Mapping[str, Any] | None = None, skill_path: Path | None = None,
    risk_sampling_anchors: Mapping[str, SamplingAnchor] | None = None,
    confidence_result: Any = None,
    main_root: Path | None = None, main_branch: str = "main",
    known_flaky_settlement: dict | None = None,
) -> str:
    """Check 7 (Head bound): the merge target is exactly the revision the verifier judged.

    Reuses `candidate_revision_digest` / `validate_dispatch_identity`; each distinct
    tamper surfaces its own detail.  Returns the bound candidate SHA.
    """
    if not isinstance(candidate, str) or not GIT_OBJECT_ID_RE.fullmatch(candidate):
        raise MergeGateRefused("candidate is not a lowercase Git object ID")
    if branch_head != candidate:
        raise MergeGateRefused(
            f"branch tip {str(branch_head)[:12]} is not the verified candidate {candidate[:12]}"
        )
    if evidence.get("candidate_revision_digest") != candidate_revision_digest(candidate):
        raise MergeGateRefused("evidence candidate_revision_digest does not match the candidate")
    if plan.get("implementation_head_digest") != evidence.get("implementation_head_digest"):
        raise MergeGateRefused("plan implementation_head_digest does not match the evidence")
    if verdict.get("implementation_head_digest") != plan.get("implementation_head_digest"):
        raise MergeGateRefused("verdict implementation_head_digest does not match the plan")
    if verdict.get("head_commit") != plan.get("head_commit"):
        raise MergeGateRefused("verdict head_commit does not match the plan")
    try:
        validate_dispatch_identity(
            dispatch_plan=dict(plan), containment_evidence=dict(evidence), verdict=dict(verdict),
            spec_id=str(plan.get("spec_id")), run_id=str(plan.get("run_id")), candidate_revision=candidate,
        )
    except ValueError as error:
        raise MergeGateRefused(f"dispatch identity does not re-derive from the candidate ({error})") from error
    if evidence.get('handoff_coverage') is not None:
        from le_contract import capture as capture_live_completion
        context=evidence['handoff_coverage_context']
        try:
            capture_live_completion(Path(context['repository']), candidate=candidate,
                spec_path=evidence['handoff_coverage']['spec_path'], current_ref=context['current_ref'])
        except ValueError as error:
            raise MergeGateRefused(str(error)) from error
    from confidence_gate import bind_parent_confidence_result
    try:
        confidence_review = bind_parent_confidence_result(confidence_result)
    except ValueError as error:
        raise MergeGateRefused('confidence_parent_context_invalid') from error
    if confidence_review is not None and confidence_review['needs_escalation']:
        raise MergeGateRefused('confidence_review_needed')
    if 'risk_assessment' in evidence:
        from risk_tier import check_risk_authorization
        assessment = evidence['risk_assessment']
        try:
            authorized, reason = check_risk_authorization(assessment,
                spec_id=str(plan.get('spec_id')), parent_root=assessment['context']['parent_root'],
                candidate_revision=candidate)
        except (KeyError, TypeError, ValueError, OSError) as error:
            raise MergeGateRefused('risk_owner_approval_invalid') from error
        if not authorized:
            raise MergeGateRefused(reason)
        if assessment['policy']['tier'] == 'high':
            validate_risk_review_pair(plan, evidence, verdict, risk_peer_review,
                candidate=candidate, skill_path=skill_path, sampling_anchors=risk_sampling_anchors)
    import known_flaky
    if known_flaky.has_waiver_schema(verdict):
        if main_root is None:
            raise MergeGateRefused('known_flaky_main_context_required')
        try:
            current = _run_git(Path(main_root), 'rev-parse', '--verify', main_branch + '^{commit}').strip()
            view = known_flaky.GitView(Path(main_root), current)
            context = (evidence.get('risk_assessment') or {}).get('context') or {}
            relative = Path(context['spec_path']) if context.get('spec_path') else known_flaky.spec_path_in_view(view, str(plan['spec_id']))
            projection = known_flaky.merge_qualification(plan, verdict, repo=Path(main_root),
                main_revision=current, candidate=candidate, project_root=Path(main_root), spec_path=relative)
            if known_flaky_settlement is not None:
                known_flaky_settlement.update({'settlement': 'known_flaky_waived' if projection['waived_count'] else 'strict',
                    **projection, 'main_revision': current, 'spec_id': plan['spec_id'], 'run_id': plan['run_id'],
                    'native_exits': [sample.get('process', {}).get('native_exit_code', sample.get('exit_code'))
                        for suite in verdict['suites'] for sample in (suite.get('samples') or {}).get('head', [])]})
        except (ValueError, KeyError, TypeError, OSError) as error:
            raise MergeGateRefused(str(error)) from error
    return candidate


def heartbeat_declared_head(text: str) -> str | None:
    """The optional `head: <sha>` line a worker writes beside its terminal heartbeat_state."""
    for line in text.splitlines()[:40]:
        match = re.match(r"^head:[ \t]*([0-9a-f]{40}|[0-9a-f]{64})[ \t]*$", line)
        if match:
            return match.group(1)
    return None


def merge_gate_main(args: argparse.Namespace) -> int:
    def refuse(detail: str) -> int:
        print(f"MERGE-GATE: stale_head {detail}", file=sys.stderr)
        return 1

    try:
        branch_head = _run_git(args.repo, "rev-parse", "--verify", f"{args.branch}^{{commit}}").strip()
        if args.heartbeat is not None:
            declared = heartbeat_declared_head(args.heartbeat.read_text(encoding="utf-8"))
            if declared is not None and declared != branch_head:
                return refuse(f"heartbeat head {declared[:12]} is not the branch tip {branch_head[:12]}")
        if args.plan is None:
            if args.heartbeat is None:
                print("merge-gate needs --plan/--evidence/--verdict or --heartbeat", file=sys.stderr)
                return 2
            print(f"MERGE-GATE: head {branch_head}")
            return 0
        if args.evidence is None or args.verdict is None or args.candidate is None:
            print("merge-gate: --plan needs --evidence, --verdict and --candidate", file=sys.stderr)
            return 2
        plan = json.loads(args.plan.read_text(encoding="utf-8"))
        evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
        peer_inputs = tuple(getattr(args, key, None) for key in ('peer_plan', 'peer_evidence', 'peer_verdict'))
        if any(path is not None for path in peer_inputs) and not all(path is not None for path in peer_inputs):
            raise MergeGateRefused('risk_second_pass_incomplete_inputs')
        peer_review = ({key: json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_json_object)
            for key, path in zip(('plan', 'evidence', 'verdict'), peer_inputs)} if all(peer_inputs) else None)
        known_settlement = {}
        bound = check_merge_gate(
            plan, evidence, json.loads(args.verdict.read_text(encoding="utf-8")),
            candidate=args.candidate, branch_head=branch_head, risk_peer_review=peer_review,
            skill_path=getattr(args, 'skill', None),
            main_root=args.main_root or args.repo, main_branch=args.main_branch,
            known_flaky_settlement=known_settlement,
        )
        if known_settlement:
            root = args.main_root or args.repo
            persist_private(ledger_transport_root(Path(root)),
                'known-flaky-merge-' + str(plan['spec_id']) + '.json', json.dumps(known_settlement, sort_keys=True))
        if "ledger_head" in plan:
            root = getattr(args, "ledger_root", None) or getattr(args, "main_root", None) or args.repo
            spec_id = str(plan["spec_id"])
            if not re.fullmatch(r"[A-Z][A-Z0-9-]*", spec_id):
                raise MergeGateRefused("invalid ledger spec identity")
            wip = ledger_transport_root(Path(root))
            suite_rows = (plan.get("ledger_head") or {}).get("suites")
            if isinstance(suite_rows, list):
                # SPEC-NS-KIT-348: one retained head record per declared suite.
                _merge_gate_retain_suites(args, plan, evidence, bound, wip, spec_id, Path(root), suite_rows)
            else:
                (wip / f"ledger-head-{spec_id}.json").unlink(missing_ok=True)
                record_path = getattr(args, "head_record", None)
                try:
                    if record_path is None:
                        raise LedgerError("independent head proof missing")
                    retained = retain_accepted_head(load_ledger(record_path), plan, evidence,
                        candidate=bound, ledger_root=Path(root))
                    decision = {"action": "head_proof_retained", "receipt_digest": retained["receipt_digest"]}
                except (LedgerError, ValueError, OSError, KeyError, TypeError) as error:
                    decision = {"action": "run_full_fresh_main", "reason": "head_proof_untrusted", "detail": str(error)}
                persist_private(wip, f"ledger-head-transport-{spec_id}.json", json.dumps(decision, sort_keys=True))
    except MergeGateRefused as refusal:
        return refuse(str(refusal))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        return refuse(f"unreadable input ({type(error).__name__})")
    if known_settlement:
        print('known_flaky_waived: count=' + str(known_settlement['waived_count']) + ' ids=' + json.dumps(known_settlement['known_flaky_waived']))
    print(f"MERGE-GATE: bound {bound}")
    return 0


def validate_verdict_main(args: argparse.Namespace) -> int:
    """Run the embedded validator on a (hand-written) verdict with the trusted scope_guard pinned."""
    try:
        plan = json.loads(args.plan.read_text(encoding="utf-8"))
        spec_file = args.spec_file or Path(plan["arm_working_directories"]["head"]) / args.spec_path
        result = run_embedded_validator(
            args.verdict, spec_file, _assigned_head_scope_root(plan, spec_file), args.main_root, args.main_branch,
            locate_skill(args.skill), dispatch_plan=plan,
            **({'attestation_evidence': json.loads(args.evidence.read_text(), object_pairs_hook=_unique_json_object)}
               if getattr(args, 'evidence', None) is not None else {}),
        )
    except (VerdictAssemblyError, KeyError, ValueError, OSError, TypeError) as refusal:
        print(f"validate-verdict refused: {refusal}", file=sys.stderr)
        return 1
    print((result.stdout + result.stderr).strip())
    return result.returncode


def assemble_verdict_main(args: argparse.Namespace, trusted: Mapping[str, Any]) -> int:
    try:
        plan = json.loads(args.plan.read_text(encoding="utf-8"))
        supplied = json.loads(args.input.read_text(encoding="utf-8"))
        repository = Path(plan["repository"]).resolve()
        if args.out is not None and (args.out.resolve() == repository or args.out.resolve().is_relative_to(repository)):
            raise VerdictAssemblyError("--out must be outside the verifier surface (a write there voids the verdict)")
        spec_file = args.spec_file or Path(plan["arm_working_directories"]["head"]) / args.spec_path
        if not spec_file.is_file():
            raise VerdictAssemblyError("spec file not found in the head arm; pass --spec-path or --spec-file")
        verdict, report = assemble_and_validate(
            plan, supplied, input_dir=args.input.resolve().parent, spec_file=spec_file,
            main_root=args.main_root, main_branch=args.main_branch, skill_path=args.skill,
            metrics_dir=getattr(args, "metrics_dir", None),
            **({'attestation_evidence': json.loads(args.evidence.read_text(), object_pairs_hook=_unique_json_object)}
               if getattr(args, 'evidence', None) is not None else {}),
        )
    except ArmIsolationError as refusal:
        print(f"assemble-verdict refused: {refusal}", file=sys.stderr)
        return 2
    except (VerdictAssemblyError, KeyError, ValueError, OSError, TrustedKitError) as refusal:
        print(f"assemble-verdict refused: {refusal}", file=sys.stderr)
        return 1
    if verdict is None:
        print(f"assemble-verdict refused; validator output:\n{report}", file=sys.stderr)
        return 1
    verdict["trusted_tooling"] = dict(trusted)
    body = json.dumps(verdict, indent=2, sort_keys=True) + "\n"
    if args.out is None:
        print(body, end="")
        print(report, file=sys.stderr)
    else:
        args.out.write_text(body, encoding="utf-8")
        print(report)
    return 0


# --------------------------------------------------------------------------- CLI


def identity_from_extras(
    repo: Path, ref: str, extras: Mapping[str, Any], *, exempt: Iterable[str] = (),
    ledger_path: str = LEDGER_RELATIVE_PATH,
) -> dict[str, Any]:
    """Identity at *ref* from a JSON-style mapping of command/selection/flags/env/..."""
    extras = ledger_identity_extras(extras)
    if "inputs" in extras and extras["inputs"] is None:
        raise LedgerError("input declaration cannot be null; omit it for legacy identity")
    suite = None
    if '_suite' in extras:
        suite = _suite_binding_at(repo, ref, extras['_suite'], extras.get('command') or '')
    return build_identity(
        repo, ref, command=extras.get("command") or "",
        selection=extras.get("selection", "full"), flags=extras.get("flags", ()),
        env=extras.get("env"), toolchain=extras.get("toolchain"),
        device_policy=extras.get("device_policy"), host=extras.get("host"), exempt=exempt,
        inputs=extras.get("inputs"), ledger_path=ledger_path,
        exclude_kit_telemetry=extras.get('exclude_kit_telemetry', True),
        runner_kind=extras.get("runner_kind"),
        **({'suite': suite} if suite is not None else {}),
    )


def _identity_from_args(args: argparse.Namespace) -> dict[str, Any]:
    extras: dict[str, Any] = {}
    configured_command = None
    if getattr(args, 'config', None) and isinstance(((_cli_config(args).get('commands') or {}).get('test')), list):
        return _suite_identity_from_args(args)
    if getattr(args, 'suite', None):
        raise LedgerRefusal('identity_suite_invalid')  # --suite needs a list-form commands.test
    if getattr(args, 'config', None):
        from config_migrations import load_config_documents, merge_config_documents
        try:
            config = merge_config_documents(load_config_documents(Path(args.config).read_text()))
            settings = config.get('test_status_ledger') or {}
            commands = config.get('commands') or {}
            configured_command = commands.get('test')
            extras = ledger_identity_extras(settings.get('identity'), command=configured_command,
                exclude_kit_telemetry=settings.get('exclude_kit_telemetry', True),
                **({'runner_kind': commands['test_runner']} if 'test_runner' in commands else {}))
        except (OSError, ValueError, AttributeError) as error:
            if isinstance(error, LedgerRefusal):
                raise
            raise LedgerRefusal('identity_file_unreadable') from error
    if getattr(args, "identity_file", None):
        extras.update(load_ledger_identity(Path(args.identity_file)))
    if args.command_text:
        extras["command"] = args.command_text
    extras = ledger_identity_extras(extras, command=configured_command)
    ledger_rel = args.ledger_relpath
    identity = identity_from_extras(
        Path(args.repo), args.ref, extras, exempt=[ledger_rel] if ledger_rel else [],
        ledger_path=ledger_rel or LEDGER_RELATIVE_PATH,
    )
    if getattr(args, 'out', None) and args.cmd == 'identity':
        output = Path(args.out)
        persist_private(output.parent, output.name, json.dumps(extras, indent=2, sort_keys=True) + '\n')
    return identity


def _cli_config(args: argparse.Namespace) -> dict[str, Any]:
    from config_migrations import load_config_documents, merge_config_documents
    try:
        config = merge_config_documents(load_config_documents(Path(args.config).read_text()))
    except (OSError, ValueError) as error:
        raise LedgerRefusal('identity_file_unreadable') from error
    return config if isinstance(config, dict) else {}


def _suite_identity_from_args(args: argparse.Namespace) -> dict[str, Any]:
    """SPEC-NS-KIT-348: ``ledger identity --config C --suite NAME`` for a list-form commands.test."""
    import run_validation
    config = _cli_config(args)
    if not getattr(args, 'suite', None) or args.command_text:
        raise LedgerRefusal('identity_command_missing')  # one named suite; its command comes from config
    try:
        plan = run_validation.plan_for(config.get('commands') or {})
    except run_validation.TestSuitesError as error:
        raise LedgerRefusal('identity_suite_invalid') from error
    repo = Path(args.repo).resolve()
    top = Path(_ledger_git(repo, 'rev-parse', '--show-toplevel').decode().strip()).resolve()
    try:
        config_path = Path(args.config).resolve().relative_to(top).as_posix()
    except ValueError as error:
        raise LedgerRefusal('identity_config_unavailable') from error
    settings = config.get('test_status_ledger') or {}
    base = settings.get('identity')
    if getattr(args, 'identity_file', None):
        base = {**(base or {}), **load_ledger_identity(Path(args.identity_file))}
    ledger_rel = args.ledger_relpath or LEDGER_RELATIVE_PATH
    commands = config.get('commands') or {}
    extras = suite_identity_extras(base, plan, args.suite, config_path=config_path, ledger_path=ledger_rel,
                                   exclude_kit_telemetry=settings.get('exclude_kit_telemetry', True),
                                   **({'runner_kind': commands['test_runner']} if 'test_runner' in commands else {}))
    own = suite_ledger_path(ledger_rel, args.suite)
    identity = identity_from_extras(repo, args.ref, extras, exempt=[own], ledger_path=own)
    if getattr(args, 'out', None) and args.cmd == 'identity':
        output = Path(args.out)
        persist_private(output.parent, output.name, json.dumps(extras, indent=2, sort_keys=True) + '\n')
    return identity


def _common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", default=".")
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--command-text", default=None, help="exact test command")
    parser.add_argument("--identity-file", default=None, help="JSON with selection/flags/env/toolchain/device_policy/host/inputs")
    parser.add_argument("--ledger-relpath", default=LEDGER_RELATIVE_PATH)


def ledger_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="verification_report.py ledger", description="Main test-status ledger")
    sub = parser.add_subparsers(dest="cmd", required=True)
    identity = sub.add_parser("identity")
    _common(identity)
    identity.add_argument('--config', type=Path, help='derive extras from test_status_ledger.identity and commands.test')
    identity.add_argument('--out', type=Path, help='write the raw identity-extras file for handoff')
    identity.add_argument('--suite', default=None, help='one declared suite of a list-form commands.test (SPEC-NS-KIT-348)')
    head = sub.add_parser("head-run")
    head.add_argument("--plan", required=True, type=Path)
    head.add_argument("--out-dir", required=True, type=Path)
    head.add_argument("--metrics-dir", type=Path)
    head.add_argument("--source-review", type=Path, required=True)
    head.add_argument("--source-review-sha256", required=True)
    rec = sub.add_parser("record")
    _common(rec)
    rec.add_argument("--junit", required=True)
    rec.add_argument("--run-id", required=True)
    rec.add_argument("--exit-code", type=int, required=True)
    rec.add_argument("--out", required=True)
    rec.add_argument("--previous", default=None)
    rec.add_argument("--bug", action="append", default=[], help="TEST_ID=BUG-ID")
    rec.add_argument("--label", default="executed", choices=LABELS)
    chk = sub.add_parser("check")
    _common(chk)
    chk.add_argument("--ledger", required=True)
    chk.add_argument("--owned", action="append", default=[])
    chk.add_argument("--obligation", action="append", default=[])
    pln = sub.add_parser("plan")
    pln.add_argument("--failed", action="append", default=[])
    pln.add_argument("--changed", action="append", default=[])
    pln.add_argument("--ledger", default=None)
    args = parser.parse_args(argv)
    now = utc_now()
    try:
        if args.cmd == "head-run":
            from source_compliance import load_reference
            outcome = run_ledger_head(json.loads(args.plan.read_text()), args.out_dir,
                metrics_dir=args.metrics_dir, source_review=load_reference({'path': str(args.source_review), 'sha256': args.source_review_sha256}))
            print(json.dumps(outcome, sort_keys=True))
            return outcome["native_exit"] if outcome["native_exit"] is not None else (outcome.get("wrapper_exit") or 74)
        if args.cmd == "identity":
            identity = _identity_from_args(args)
            print(json.dumps({"identity": identity, "identity_digest": identity_digest(identity)}, sort_keys=True))
            return 0
        if args.cmd == "record":
            xml_bytes = Path(args.junit).read_bytes()
            results, claimed = parse_junit(xml_bytes)
            previous = load_ledger(Path(args.previous)) if args.previous else None
            record = build_record(
                _identity_from_args(args), results, run_id=args.run_id,
                commit=_ledger_git(Path(args.repo), "rev-parse", args.ref).decode().strip(),
                native_result={"exit_code": args.exit_code, "junit_sha256": sha256_hex(xml_bytes)},
                evidence_digest=sha256_hex(xml_bytes), now=now,
                bug_links=dict(item.split("=", 1) for item in args.bug),
                previous=previous, reported_total=claimed, label=args.label,
            )
            write_ledger(Path(args.out), record)
            print(json.dumps({"receipt_digest": record["receipt_digest"], "coverage": record["coverage"]}, sort_keys=True))
            return 0
        if args.cmd == "check":
            outcome = ledger_preflight(
                load_ledger(Path(args.ledger)), _identity_from_args(args), now=now,
                owned=args.owned, obligations=args.obligation,
            )
            print(json.dumps(outcome, sort_keys=True))
            return 0 if outcome.get("proceed") else 1
        if args.cmd == "plan":
            known = list((load_ledger(Path(args.ledger)) or {}).get("tests", {})) if args.ledger else []
            print(json.dumps(plan_targeted_rerun(failed_ids=args.failed, changed_files=args.changed, known_ids=known), sort_keys=True))
            return 0
    except (LedgerError, OSError, ValueError, ET.ParseError) as exc:
        print(f"test-status-ledger: {exc}", file=sys.stderr)
        return 2
    return 2


# ---------------------------------------------------------------------------
# SPEC-NS-KIT-002-007: heavy-suite lease, separate budgets, cleanup observation,
# bounded diagnostics and the one-shot verifier handoff. Every external effect
# (coordinator store, clock, process table, subprocesses) is an injectable seam.
# ---------------------------------------------------------------------------

import time as _time

# R1: one reserved key per host; the coordinator store is local, so the key needs no repo
# component. The directory is the coordinator's own, never an ancestor of a working path.
try:
    from nightshift_verification.native_backend import HEAVY_LEASE_KEY, HEAVY_DEFAULTS
except ImportError:
    # Static-only compatibility defaults cannot execute a native sample.
    HEAVY_LEASE_KEY = os.path.join(os.path.realpath(os.path.expanduser("~")), ".agent-chat-mcp", ".nightshift-heavy-suite")
    HEAVY_DEFAULTS: dict[str, Any] = {"command_patterns": ("xcodebuild",), "wait_limit_s": 1800.0, "poll_s": 5.0}



try:
    from nightshift_verification.native_backend import LeaseUnavailable
except ImportError:
    LeaseUnavailable = None  # Static-only reader, no native execution eligibility.


def load_heavy_config(config_path: Path | None) -> dict[str, Any]:
    from nightshift_verification.native_backend import load_heavy_config as implementation
    return implementation(config_path)


def is_heavy_command(command: str, patterns: Iterable[str]) -> bool:
    from nightshift_verification.native_backend import is_heavy_command as implementation
    return implementation(command, patterns)


try:
    from nightshift_verification.native_backend import CoordinatorLeaseStore
except ImportError:
    CoordinatorLeaseStore = None  # Static-only reader, no native execution eligibility.


def lease_session_id() -> str:
    from nightshift_verification.native_backend import lease_session_id as implementation
    return implementation()


def heavy_suite_lease(store: Any, *, session: str, wait_limit_s: float=1800.0, poll_s: float=5.0, clock: Any=_time.monotonic, sleep: Any=_time.sleep):
    from nightshift_verification.native_backend import heavy_suite_lease as implementation
    return implementation(store, session=session, wait_limit_s=wait_limit_s, poll_s=poll_s, clock=clock, sleep=sleep)


# R2/R3/R4: budgets come from recorded history (child 001 sidecars), never from one fixed run clock.
BUDGET_DEFAULTS_S = {"surface_preparation": 1800.0, "verifier_sample": 1800.0, "verifier_overhead": 300.0,
                     "integration": 3600.0}
BUDGET_MARGIN = 2.0
INTEGRATION_STAGES = ("post_verdict_gates", "post_verdict_scope", "post_verdict_terminal_integrity",
                      "post_verdict_fresh_main", "merge_cleanup", "cleanup_diagnostic")
CLEANUP_DRAIN_S = 120.0


def _sidecars(metrics_dir: Path | None) -> list[dict[str, Any]]:
    import record_metrics
    from telemetry_state import telemetry_roots, deduplicate
    if metrics_dir is None:
        return []
    directory = Path(metrics_dir)
    roots = telemetry_roots(directory.parent, 'metrics') if directory.name == 'metrics' else [directory]
    rows = deduplicate([record_metrics.load_timing_sidecar(path) for root in roots
                        for path in sorted(root.glob('*.verification.json'))])
    projected = []
    for row in rows:
        samples = []
        for sample in row['samples']:
            if sample.get('observation_origin') == 'parent_import':
                continue
            if sample.get('invocation_identity') or sample.get('run_id'):
                # Before BUG311 the writer upserted this exact logical key.
                # Preserve that budget view while telemetry keeps every attempt.
                key = (sample.get('suite'), sample.get('arm'), sample.get('sample'))
                samples = [prior for prior in samples if
                           (prior.get('suite'), prior.get('arm'), prior.get('sample')) != key]
            samples.append(sample)
        projected.append({**row, 'samples': samples})
    return projected


def _positive(value: Any) -> bool:
    from nightshift_verification.native_evidence import _positive as implementation
    return implementation(value)


def derive_budget_s(history: Iterable[float], default_s: float, *, margin: float = BUDGET_MARGIN) -> float:
    """margin x the slowest recorded value, never below the conservative default; default alone without history."""
    values = [float(v) for v in history if _positive(v)]
    return round(max(default_s, margin * max(values)), 3) if values else float(default_s)


def prepare_dispatch_timeout_s(metrics_dir: Path | None) -> float:
    history = [s["stages"].get("surface_preparation") for s in _sidecars(metrics_dir)]
    return derive_budget_s(history, BUDGET_DEFAULTS_S["surface_preparation"])


def verifier_budget_s(metrics_dir: Path | None, *, samples_per_arm: int = SAMPLES_DEFAULT, arms: int = 2,
                      suites: int = 1) -> float:
    """Suite time x sample count (+ fixed overhead). Takes no worker input: the worker cannot spend it."""
    walls = [x.get("wall_s") for s in _sidecars(metrics_dir) for x in s["samples"]]
    per_sample = derive_budget_s(walls, BUDGET_DEFAULTS_S["verifier_sample"])
    return round(per_sample * max(1, samples_per_arm) * max(1, arms) * max(1, suites)
                 + BUDGET_DEFAULTS_S["verifier_overhead"], 3)


def integration_budget_s(metrics_dir: Path | None) -> float:
    """Merge + fresh-main gates + cleanup, from recorded post-verdict stage sums, plus the owned-process drain."""
    totals = []
    for sidecar in _sidecars(metrics_dir):
        parts = [sidecar["stages"].get(name) for name in INTEGRATION_STAGES]
        parts = [p for p in parts if _positive(p)]
        if parts:
            totals.append(sum(parts))
    return round(derive_budget_s(totals, BUDGET_DEFAULTS_S["integration"]) + CLEANUP_DRAIN_S, 3)


class Budget:
    """One independent time budget; expiry of one never touches another."""

    def __init__(self, name: str, limit_s: float, *, clock: Any = _time.monotonic) -> None:
        self.name, self.limit_s, self._clock = name, float(limit_s), clock
        self._started: float | None = None

    def start(self) -> "Budget":
        self._started = self._clock()
        return self

    def elapsed_s(self) -> float:
        return round(self._clock() - self._started, 3) if self._started is not None else 0.0

    def expired(self) -> bool:
        return self._started is not None and self.elapsed_s() >= self.limit_s


def budget_expiry_record(budget: Budget, partial: Iterable[Any]) -> dict[str, Any]:
    """`budget_expiry`: partial samples are kept as evidence; it is never a verdict."""
    return {"kind": "budget_expiry", "budget": budget.name, "limit_s": round(budget.limit_s, 3),
            "elapsed_s": budget.elapsed_s(), "partial_samples": list(partial), "is_verdict": False}


def run_within_budget(budget: Budget, steps: Iterable[tuple[str, Any]]) -> dict[str, Any]:
    """Run steps while the budget lasts; a step that overruns keeps its result as a partial sample."""
    budget.start()
    done: list[Any] = []
    for name, step in steps:
        if budget.expired():
            return {"completed": done, "expiry": budget_expiry_record(budget, done)}
        done.append({"step": name, "result": step()})
        if budget.expired():
            return {"completed": done, "expiry": budget_expiry_record(budget, done)}
    return {"completed": done, "expiry": None}


def integration_decision(verdict_passed: bool, integration: Budget, *, run_elapsed_s: float = 0.0,
                         whole_run_limit_s: float | None = None) -> dict[str, Any]:
    """R4: a passed independent verdict is never reverted/blocked by a whole-run clock; only the
    integration budget's own expiry is recorded (as `budget_expiry`)."""
    if not verdict_passed:
        return {"proceed": False, "reason": "no_passing_verdict", "expiry": None}
    if integration.expired():
        return {"proceed": False, "reason": "integration_budget_expired",
                "expiry": budget_expiry_record(integration, [])}
    return {"proceed": True, "reason": "integration_budget_remaining", "expiry": None,
            "whole_run_clock_ignored": whole_run_limit_s is not None and run_elapsed_s >= whole_run_limit_s}


# R6: durable private diagnostics first, bounded stdout second.
def persist_private(directory: Path, name: str, text: str) -> dict[str, Any]:
    from nightshift_verification.native_context import persist_private as implementation
    return implementation(directory, name, text)


def bounded_summary(record: Mapping[str, Any], text: str, *, head: int = 5, tail: int = 20, width: int = 240) -> str:
    """Path, hash and a few head/tail lines: a marker can never be lost to transport truncation."""

    from nightshift_verification.native_context import bounded_summary as implementation
    return implementation(record, text, head=head, tail=tail, width=width)


# R7: observation of an already-signalled, positively owned helper. This code has no signalling
# capability at all: it only reads inventories, so it can never send a second signal.
def observe_signalled_cleanup(
    owned: Iterable[Mapping[str, Any]], read_inventory: Any, *, drain_s: float = 60.0, poll_s: float = 2.0,
    clock: Any = _time.monotonic, sleep: Any = _time.sleep, out_dir: Path | None = None,
) -> dict[str, Any]:
    """`owned` rows: {pid, start, owner} captured at the single TERM. Inventories: {complete, rows}
    where rows carry pid/start/owner/argv and the observer's own row has control=True. Absence
    counts only in a complete inventory that contains the positive control; a present row with the
    same pid/start/owner (whatever its argv, e.g. an exiting label) is still draining. With
    `out_dir` each inventory is written to a private file as it is read."""
    original = copy.deepcopy([dict(o) for o in owned])
    pending = {o["pid"]: o for o in original}
    confirmed: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    inventories: list[dict[str, Any]] = []
    deadline, last_reason = clock() + drain_s, "drain_expired"
    while pending:
        try:
            inventory = read_inventory()
            if not isinstance(inventory, Mapping):
                raise ValueError("inventory is not an object")
        except Exception as error:  # noqa: BLE001 - an unreadable inventory is evidence of nothing
            inventory = {"complete": False, "rows": [], "error": type(error).__name__}
        inventories.append(copy.deepcopy(dict(inventory)))
        if out_dir is not None:  # every inventory is durable as it is read
            persist_private(out_dir, f"cleanup-inventory-{len(inventories):03d}.json",
                            json.dumps(inventory, sort_keys=True, default=str))
        rows = [r for r in inventory.get("rows") or [] if isinstance(r, Mapping)]
        proof = inventory.get("complete") is True
        control = any(r.get("control") for r in rows)
        last_reason = "drain_expired" if proof and control else ("control_missing" if proof else "incomplete_inventory")
        for pid, target in list(pending.items()):
            row = next((r for r in rows if r.get("pid") == pid and not r.get("control")), None)
            if row is None:
                if proof and control:
                    confirmed.append(target)
                    del pending[pid]
                continue
            if row.get("start") is None or row.get("owner") is None:
                gaps.append({"pid": pid, "reason": "unknown_identity"})
            elif row["start"] != target["start"]:
                gaps.append({"pid": pid, "reason": "pid_reuse_or_changed_start"})
            elif row["owner"] != target["owner"]:
                gaps.append({"pid": pid, "reason": "foreign_identity"})
            else:
                continue  # same PID/start/owner: transient label, keep observing, never a proof
            del pending[pid]
        if not pending or clock() >= deadline:
            break
        sleep(poll_s)
    gaps.extend({"pid": pid, "reason": last_reason} for pid in pending)
    return {"cleanup": "confirmed" if not gaps else "gap", "confirmed": confirmed, "gaps": gaps,
            "inventories": inventories, "signals_sent": 0, "original_owned": original}


# R8: native exit, diagnostics, transport and cleanup are separate fields.
SUCCESS_MARKER_RE = _native_evidence.SUCCESS_MARKER_RE if _native_evidence is not None else (re.compile('(?:\\*\\* TEST SUCCEEDED \\*\\*|Test Suite .* passed|\\d+ passed)'))


def native_record(exit_code: Any, *, timed_out: bool = False, output: str = "") -> dict[str, Any]:
    """The native exit is whatever was captured; a success marker or later test-case rows never infer exit 0."""

    return _evidence_codec().native_record(exit_code, timed_out=timed_out, output=output)


def top_level_summary_counts(output: str) -> dict[str, Any] | None:
    """Count evidence independent of named membership, never a completed sample."""

    return _evidence_codec().top_level_summary_counts(output)


def suite_process_record(
    output: str, *, arm: str, invocation_identity: str, exit_code: Any,
    timed_out: bool = False, denied: bool = False, diagnostic: Any = None,
    evidence_root: Path | None = None,
) -> dict[str, Any]:
    """Native observation and diagnostic hypothesis never confer acceptance."""

    return _evidence_codec().suite_process_record(output, arm=arm, invocation_identity=invocation_identity, exit_code=exit_code, timed_out=timed_out, denied=denied, diagnostic=diagnostic, evidence_root=evidence_root)


def persist_setup_recovery(
    directory: Path, *, identity: Mapping[str, Any], prerequisite: Mapping[str, Any],
    next_action: str, responsible_actor: str,
) -> dict[str, Any]:
    """Stable blocker evidence for the existing controller's fingerprint guard.

    Invocation timestamps and repeated raw logs belong in separate process records:
    putting them here would spuriously reopen an unchanged prerequisite fingerprint.
    This function schedules nothing; prepare/record/finalize retain sole retry authority.
    """
    if not identity or not prerequisite or not next_action.strip() or not responsible_actor.strip():
        raise ValueError("setup recovery requires identity, prerequisite, next action and responsible actor")
    payload = {"schema_version": 1, "identity": dict(identity), "prerequisite": dict(prerequisite),
               "next_action": next_action, "responsible_actor": responsible_actor,
               "automatic_relaunch": False, "retry_route": "unblock_spec.prepare"}
    target = directory / "setup-recovery.json"
    if target.exists():
        previous = json.loads(target.read_text())
        if (not isinstance(previous, dict) or set(previous) != set(payload)
                or previous.get("schema_version") != 1 or previous.get("automatic_relaunch") is not False
                or previous.get("retry_route") != "unblock_spec.prepare"
                or not all(isinstance(previous.get(key), dict) and previous[key]
                           for key in ("identity", "prerequisite"))
                or not all(isinstance(previous.get(key), str) and previous[key].strip()
                           for key in ("next_action", "responsible_actor"))):
            actor = previous.get("responsible_actor") if isinstance(previous, dict) else None
            actor = actor if isinstance(actor, str) and actor.strip() else responsible_actor
            raise ValueError(f"existing setup recovery evidence is invalid; {actor}: repair recorded identity/prerequisite before retry")
        if previous.get("identity") == payload["identity"] and previous.get("prerequisite") == payload["prerequisite"]:
            # Action/actor wording is not a changed prerequisite. Retain the
            # first responsible action so editorial churn cannot reopen retries.
            payload = previous
    evidence = persist_private(directory, "setup-recovery.json", json.dumps(payload, sort_keys=True))
    return {**payload, **evidence}


def run_native_observed(
    argv: list[str], *, out_dir: Path, inventory_fn: Any, native_timeout_s: float, inventory_timeout_s: float = 5.0,
    popen: Any = subprocess.Popen, transport: str = "ok", cleanup: Mapping[str, Any] | None = None,
    owned_process_group: bool = False,
) -> dict[str, Any]:
    """Run a native command while a diagnostic inventory runs under its own timeout.

    A diagnostic timeout never cancels the native command. The native exit is persisted the
    moment it is available, before diagnostics are rendered. Nothing but our own direct child is
    ever signalled, and only on native timeout."""
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    log_path = out_dir / "native-output.log"
    with open(log_path, "wb") as sink:
        proc = popen(argv, stdout=sink, stderr=subprocess.STDOUT)
        diagnostic: dict[str, Any]
        try:
            diagnostic = {"state": "ok", "inventory": inventory_fn(inventory_timeout_s)}
        except (TimeoutError, subprocess.TimeoutExpired):
            diagnostic = {"state": "timeout", "inventory": None}
        except Exception as error:  # noqa: BLE001 - diagnostics are never the native outcome
            diagnostic = {"state": "unavailable", "inventory": None, "error": type(error).__name__}
        timed_out, code = False, None
        try:
            code = proc.wait(timeout=native_timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            with contextlib.suppress(Exception):
                if owned_process_group:
                    os.killpg(proc.pid, signal.SIGKILL)  # caller created this session
                else:
                    proc.kill()  # our own direct child only
            with contextlib.suppress(Exception):
                proc.wait(timeout=5)
    output = log_path.read_text(encoding="utf-8", errors="replace")
    native = native_record(code, timed_out=timed_out, output=output)
    native_file = persist_private(out_dir, "native-exit.json", json.dumps(native, sort_keys=True))
    diag_file = persist_private(out_dir, "diagnostics.json", json.dumps(diagnostic, sort_keys=True, default=str))
    return {"native": native, "diagnostic": {"state": diagnostic["state"], **diag_file},
            "transport": {"state": transport}, "cleanup": dict(cleanup) if cleanup else {"cleanup": "unknown"},
            "native_exit_file": native_file, "output": bounded_summary(
                {"path": str(log_path)}, output)}


def command_inventory(argv: list[str], timeout_s: float) -> dict[str, Any]:
    """Real process-table reader: raises on timeout instead of waiting forever."""
    done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, check=True)
    return {"complete": True, "rows": [], "raw_lines": len(done.stdout.splitlines())}


# R5: one-shot handoff after worker-done.
HANDOFF_PLACEHOLDER_RE = re.compile(r"\{(?:spec-id|branch|baseline_commit|suite_commands|scope_summary|"
                                    r"acceptance_criteria_verbatim|verdict_path|required_samples_per_arm|"
                                    r"escalated_samples_per_arm)\}")


class HandoffRefused(RuntimeError):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason, self.detail = reason, detail


# The worker never supplies this authority in its metadata. The parent owns
# this separate transport and pins its descriptor before invoking handoff.
_HANDOFF_PARENT_ISSUER = object()


@dataclass(frozen=True)
class ParentHandoffDirection:
    path: Path
    sha256: str
    record_json: str
    issuer: object = field(repr=False)

    def __post_init__(self):
        if self.issuer is not _HANDOFF_PARENT_ISSUER:
            raise HandoffRefused('handoff_parent_authority_required')

    def record(self):
        return json.loads(self.record_json)


def _handoff_binding(req):
    root, worker = req.project_root.resolve(), req.worktree.resolve()
    common = subprocess.run(['git', '-C', str(root), 'rev-parse', '--path-format=absolute',
        '--git-common-dir'], capture_output=True, text=True, timeout=30)
    if common.returncode or not re.fullmatch('[0-9a-f]{40}', req.worker_done_head):
        raise HandoffRefused('handoff_parent_binding_invalid')
    return {'spec_id': req.spec_id, 'run_id': req.run_id, 'head': req.worker_done_head,
            'project_sha256': hashlib.sha256(str(root).encode()).hexdigest(),
            'repository_sha256': hashlib.sha256(str(Path(common.stdout.strip()).resolve()).encode()).hexdigest(),
            'worker_sha256': hashlib.sha256(str(worker).encode()).hexdigest()}


def _private_parent_file(path, req):
    import stat
    path = Path(path)
    resolved = path.resolve()
    if (not path.is_absolute() or resolved.is_relative_to(req.worktree.resolve())
        or resolved.is_relative_to(req.project_root.resolve())
        or any(part.is_symlink() for part in [path, *path.parents])):
        raise HandoffRefused('handoff_parent_context_custody')
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
        or info.st_mode & 0o077 or info.st_size > 65536):
        raise HandoffRefused('handoff_parent_context_custody')
    return path.read_bytes()


def load_parent_handoff_direction(req):
    """Only the parent request transport supplies this file and expected pin."""
    if req.parent_direction is None or not isinstance(req.parent_direction_sha256, str) or not re.fullmatch('[0-9a-f]{64}', req.parent_direction_sha256):
        raise HandoffRefused('handoff_parent_authority_required', 'directed_by needs a parent-issued context and pin')
    try:
        raw = _private_parent_file(req.parent_direction, req)
        if hashlib.sha256(raw).hexdigest() != req.parent_direction_sha256:
            raise HandoffRefused('handoff_parent_context_changed')
        record = json.loads(raw, object_pairs_hook=_unique_json_object)
        expected = _handoff_binding(req)
        if (not isinstance(record, dict)
            or set(record) != set(expected) | {'schema_version', 'directed_by', 'actor_role', 'worker_identity'}
            or type(record['schema_version']) is not int or record['schema_version'] != 1
            or any(record[key] != value for key, value in expected.items())):
            raise HandoffRefused('handoff_parent_binding_invalid')
        if (record['actor_role'] not in {'owner', 'parent'}
            or any(not isinstance(record[key], str) or not record[key].strip()
                   or len(record[key]) > 256 or any(ord(c) < 32 for c in record[key])
                   for key in ['directed_by', 'worker_identity'])
            or record['directed_by'] == record['worker_identity']):
            raise HandoffRefused('handoff_parent_identity_invalid')
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise HandoffRefused('handoff_parent_context_invalid', str(error)) from error
    return ParentHandoffDirection(Path(req.parent_direction), req.parent_direction_sha256,
        json.dumps(record, sort_keys=True), _HANDOFF_PARENT_ISSUER)


def issue_parent_handoff_direction(req, *, directory, directed_by, worker_identity, actor_role='parent'):
    """Control-plane API: parent creates/pins this; never accept it from worker JSON."""
    directory = Path(directory).absolute()
    if (directory.resolve().is_relative_to(req.project_root.resolve())
        or directory.resolve().is_relative_to(req.worktree.resolve())
        or any(p.is_symlink() for p in [directory, *directory.parents])):
        raise HandoffRefused('handoff_parent_context_custody')
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    record = {**_handoff_binding(req), 'schema_version': 1, 'directed_by': directed_by,
              'worker_identity': worker_identity, 'actor_role': actor_role}
    raw = (json.dumps(record, sort_keys=True) + '\n').encode()
    digest = hashlib.sha256(raw).hexdigest()
    path = directory / ('handoff-direction-' + digest + '.json')
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        if _private_parent_file(path, req) != raw:
            raise HandoffRefused('handoff_parent_context_changed')
    else:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw); stream.flush(); os.fsync(stream.fileno())
    # Validate the same actual transport used by the supported CLI.
    bound = copy.copy(req); bound.parent_direction = path; bound.parent_direction_sha256 = digest
    load_parent_handoff_direction(bound)
    return {'path': str(path), 'sha256': digest}


def _worker_handoff_fields(path):
    import stat
    path = Path(path)
    if any(part.is_symlink() for part in [path, *path.parents]):
        raise HandoffRefused('handoff_fields', 'worker metadata symlink refused')
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024 * 1024:
        raise HandoffRefused('handoff_fields', 'worker metadata must be a bounded regular file')
    data = json.loads(path.read_bytes(), object_pairs_hook=_unique_json_object)
    if not isinstance(data, dict) or set(data) - {'testing', 'risk', 'how_to_revert'}:
        raise HandoffRefused('handoff_fields', 'worker may supply only testing/risk/how_to_revert; directed_by is parent-owned')
    return data


def render_handoff_run_lines(handoffs):
    """One labelled field per spec, preserving every supplied value verbatim."""
    from validate_specs import validate_handoff_field_presence
    lines = []
    seen = set()
    for item in handoffs:
        if not isinstance(item, dict) or not isinstance(item.get('spec_id'), str) or item['spec_id'] in seen:
            raise HandoffRefused('handoff_report_input_invalid')
        seen.add(item['spec_id'])
        if not any(key in item for key in ('testing', 'risk', 'how_to_revert')):
            continue  # existing legacy report bytes need no new block
        errors = validate_handoff_field_presence(item)
        if errors or not isinstance(item.get('directed_by'), str) or not item['directed_by'].strip():
            raise HandoffRefused('handoff_report_input_invalid', '; '.join(errors) or 'directed_by missing')
        lines.extend([f"## {item['spec_id']}", 'Testing: ' + item['testing'],
                      'Risk: ' + item['risk'], 'How to revert: ' + item['how_to_revert'],
                      'Directed by: ' + item['directed_by'], ''])
    return '\n'.join(lines)


def handoff_report_main(args):
    if len(args.handoff) != len(args.sha256):
        raise HandoffRefused('handoff_report_input_invalid', 'one parent-recorded digest is required per handoff')
    records = []
    for path, digest in zip(args.handoff, args.sha256):
        if not re.fullmatch('[0-9a-f]{64}', digest) or path.is_symlink():
            raise HandoffRefused('handoff_report_input_invalid')
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise HandoffRefused('handoff_report_input_changed')
        records.append(json.loads(raw, object_pairs_hook=_unique_json_object))
    sys.stdout.write(render_handoff_run_lines(records))
    return 0


@dataclass
class HandoffRequest:
    project_root: Path
    worktree: Path
    spec_id: str
    spec_path: str
    run_id: str
    baseline: str
    branch: str
    worker_done_head: str
    receipt_ref: str
    receipt_sha256: str
    report_path: str
    private_dir: Path
    result_path: Path
    main_branch: str = "main"
    suite_commands: list[str] = field(default_factory=list)
    metrics_dir: Path | None = None
    no_suite: bool = False
    materialize_suite_environment: bool = False
    run_kind: str = "kickoff"
    kit_root: Path | None = None
    evidence: Path | None = None
    economics_context: Mapping[str, Any] | None = None
    ledger_path: Path | None = None
    ledger_identity_file: Path | None = None
    document_intake: Path | None = None
    attestation_context: Path | None = None
    coverage_authorities: Path | None = None
    prehandoff_receipt: Path | None = None
    worker_handoff: Path | None = None
    parent_direction: Path | None = None
    parent_direction_sha256: str | None = None


def _skill_block(skill: Path, begin: str, end: str) -> str:
    """A pinned block, read from its guide in the kit that holds ``skill`` (never from SKILL.md)."""
    guide = PINNED_BLOCK_GUIDES.get(begin)
    try:
        text = load_guide(skill, guide) if guide else ""
    except VerdictAssemblyError as error:
        raise HandoffRefused("skill_block_missing", f"{begin}: {error}") from error
    if begin not in text or end not in text:
        raise HandoffRefused("skill_block_missing", begin)
    return text[text.index(begin):text.index(end) + len(end)]


def _ac_block(spec_text: str) -> str:
    found = re.search(r"## Acceptance Criteria\n(.*?)\n## ", spec_text, re.S)
    if not found:
        raise HandoffRefused("acceptance_criteria_missing")
    return found.group(1).strip()


def compose_handoff_brief(skill: Path, spec_text: str, plan: Mapping[str, Any], verdict_path: Path, *, project_root: Path | None = None) -> str:
    """Verifier brief from the SKILL template: ACs verbatim and canonical verdict.

    The shared template states SPEC-391's existing declared-projection intake
    path after independent derivation. This composer grants no projection access
    and changes no checker or acceptance decision (BUG-NS-KIT-294).
    """
    if plan.get('suite_commands') and (plan.get('suite_environment') or {}).get('launch_allowed') is not True:
        raise HandoffRefused('verification_environment_unavailable', 'Setup eligibility is required before composing a suite verifier brief.')
    import yaml

    suites = list(plan.get("suite_commands") or [])
    coverage_addition = ('\nStructural handoff check identities (not proof of relevance or correctness): ' +
        json.dumps(plan['handoff_coverage'], sort_keys=True) + '\nInspect actual linkage/assertions and reject disconnected or tautological checks.\n'
        if plan.get('handoff_coverage') else '')
    suite_addition = ("\nAssigned suite selection: " + json.dumps(plan["suite_selection"], sort_keys=True) + "\n"
                      if "suite_selection" in plan else "")
    tag = "VERIFIER-BRIEF" if suites else "VERIFIER-BRIEF-NOSUITE"
    block = _skill_block(skill, f"<!-- NIGHTSHIFT-{tag}-BEGIN -->", f"<!-- NIGHTSHIFT-{tag}-END -->")
    # BUG-NS-KIT-166: a stale/manual template must not silently dispatch without
    # the same ordered intake contract as the canonical generated route.
    intake_begin = "<!-- NIGHTSHIFT-ORDERED-DELIVERABLE-INTAKE-BEGIN -->"
    intake_end = "<!-- NIGHTSHIFT-ORDERED-DELIVERABLE-INTAKE-END -->"
    if (intake_begin not in block or intake_end not in block
            or block.index(intake_end) <= block.index(intake_begin) + len(intake_begin)
            or not block[block.index(intake_begin) + len(intake_begin):block.index(intake_end)].strip()):
        raise HandoffRefused("required_deliverable_intake_missing", tag)
    text = load_guide(skill, TEMPLATE_GUIDE)
    template = text[:text.index(VERDICT_TEMPLATE_SENTENCE)]
    verdict_block = template[template.rindex("```json") + len("```json"):template.rindex("```")].strip("\n")
    from known_flaky import RegisterError, verifier_brief_parts
    trusted_project = project_root or Path(plan['arm_working_directories']['head'])
    try:
        block, verdict_block = verifier_brief_parts(trusted_project, plan['baseline_commit'],
            tag=tag, block=block, verdict_json=verdict_block)
    except RegisterError as error:
        raise HandoffRefused('known_flaky_brief_compatibility_unavailable', str(error)) from error
    front = yaml.safe_load(spec_text.split("---")[1]) or {}
    scope = _complete_scope_summary(plan.get("scope_summary"), front.get("scope"))
    sampling = plan.get("sampling") or {}
    values = {
        "spec-id": str(plan["spec_id"]), "branch": f"{plan['head_ref']} ({plan['head_commit']})",
        "baseline_commit": str(plan["baseline_commit"]),
        "suite_commands": "; ".join(f"`{c}`" for c in suites) or "none (no-test-suite: suites must be [])",
        "scope_summary": scope, "acceptance_criteria_verbatim": _ac_block(spec_text),
        "verdict_path": str(verdict_path),
        "required_samples_per_arm": str(sampling.get("required_samples_per_arm", SAMPLES_DEFAULT)),
        "escalated_samples_per_arm": str(sampling.get("escalated_samples_per_arm", SAMPLES_ESCALATED)),
    }
    for key, value in values.items():
        block = block.replace("{" + key + "}", value)
    # The template's example scope path names a run report, which the contamination scan flags in a
    # parent-authored brief; the example value is neutral, the shape stays canonical.
    verdict_block = verdict_block.replace("nightshift-report", "example-file")
    if plan.get('attested_clauses'):
        from spec_frontmatter import attested_ac_texts
        example = json.loads(verdict_block)
        ac_example = example['acs'][0]
        example['acs'] = [{**ac_example, 'id': ac,
            'attested_clauses': list(plan['attested_clauses'].get(ac, []))}
            for ac in attested_ac_texts(spec_text)]
        verdict_block = json.dumps(example, indent=2, ensure_ascii=False)
    arms = plan["arm_working_directories"]
    scope_instruction = (
        f"scope.checked must equal exactly the output of `git -C {plan['repository']} diff --name-only "
        "--diff-filter=ACDMR verifier-baseline verifier-head --` (rename-aware). scope.amended holds paths only.\n"
    )
    if plan.get(DOCUMENT_INTAKE_KEY) is not None:
        tool = Path(__file__).resolve()
        if not tool.is_file() or not tool.with_name("scope_guard.py").is_file():
            raise HandoffRefused("scope_tooling_unavailable", "Retained trusted scope tooling is unavailable.")
        for root in arms.values():
            if tool.is_relative_to(Path(root).resolve()):
                raise HandoffRefused("scope_tooling_unavailable", "Scope tooling must be parent-assigned outside both arms.")
        hashes = (plan.get("trusted_tooling") or {}).get("sha256", {})
        for name in ("verification_report.py", "scope_guard.py"):
            if name in hashes and hashlib.sha256(tool.with_name(name).read_bytes()).hexdigest() != hashes[name]:
                raise HandoffRefused("scope_tooling_unavailable", "Scope tooling differs from the assigned trusted kit.")
        command = shlex.join([sys.executable, "-B", str(tool), "scope-inventory",
                              "--surface", str(plan["repository"]), "--"])
        scope_instruction = (
            f"scope.checked must equal exactly the output of `{command}`. "
            "scope.checked is the sorted union of the synthetic name-only diff and the exact "
            "source_changed_paths in the parent-bound intake manifest, excluding only "
            f"{DOCUMENT_INTAKE_PATH}; withholding cannot hide source writes. "
            "scope.amended holds paths only.\n"
            "Tooling exception: execute only this parent-assigned trusted command and read its sibling Python modules; "
            "the parent must retain this kit and interpreter until verification ends. "
            "No other parent/source/history/evidence access is granted.\n"
        )
    header = (
        "Assigned verifier surface (your ONLY working directories; never read anything else under /Users):\n"
        f"- repository: {plan['repository']}\n- baseline arm dir: {arms['baseline']}\n- head arm dir: {arms['head']}\n"
        f"Scope classification project root: {arms['head']} (matching head spec/kit only; repository supplies Git inventory).\n"
        f"Identity fields to copy into the verdict: baseline_commit={plan['baseline_commit']}, "
        f"head_commit={plan['head_commit']}, branch=\"{plan['head_ref']}\", "
        f"implementation_head_digest={plan['implementation_head_digest']}, identity_schema_version=\"1.0.0\".\n"
        + scope_instruction +
        "git_footprint: record `git -C <arm> rev-parse HEAD^{tree}` and `git -C <arm> status --porcelain` "
        "before and after your work, per arm.\n"
        "A test file that exists only at head is NOT a suite entry: cite its head result in the AC evidence strings.\n"
        f"Canonical verdict JSON template (copy shape exactly):\n```json\n{verdict_block}\n```\n\n"
    )
    if plan.get(DOCUMENT_INTAKE_KEY) is not None:
        plan_digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        header += (
            f"Parent-assigned neutral plan input (explicit directory exception): {verdict_path.parent / 'plan.json'}; "
            f"SHA-256 {plan_digest}. Read this exact plan only; it grants no access to other parent files.\n"
            "Use its document_intake manifest for source roles and its exact both-arm bindings. "
            "The verify-document-intake command needs this plan and this parent-assigned hash. "
            "A verified intake is a content/ordering check, never an independent verdict or proof of thought.\n"
        )
    declaration = sampling.get("expected_baseline_fix")
    if isinstance(declaration, Mapping) and declaration.get("schema_version") == "2.0.0":
        header += (
            "Operational sampling: execute every approved command separately, in the declared order, on both arms. "
            "One complete observed pair qualifies only through the trusted parent sampling context and tuple-wide checker; "
            "the public plan does not authenticate approval. Retain raw exits and complete collection for the clean members too.\n"
            + "Neutral expected targets: " + json.dumps(declaration["targets"], sort_keys=True) + "\n"
        )
    if 'source_review_contract' in plan:
        plan_digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        header += (f"Parent-assigned neutral plan input (explicit directory exception): {verdict_path.parent / 'plan.json'}; SHA-256 {plan_digest}. Read only this file.\n"
            "Before any suite/native verifier command, independently inspect current source against EVERY R/AC. Keep execution-dependent or uncertain findings distinct.\n"
            "Write schema_version=1, implementation_head_digest, head_commit, verifier_id, status=completed (or interrupted), and rows of id/outcome/evidence/anchors.\n"
            "Outcomes: source_supported, source_mismatch, execution_required, uncertain. Anchors name arm/path/start_line/end_line/blob_sha256/excerpt_sha256 in committed product source; reports and author conclusions are excluded.\n"
            "Use record-source-review --plan <plan.json> --plan-sha256 <assigned-hash> --input <independent-review.json> --output-dir <private-output>. A record establishes identity/order, never independent reasoning or semantic truth.\n"
            "A conclusive mismatch holds automatic native execution. Independently issue the ordinary failed-AC verdict with exact source evidence and source_failure_basis=independent_source_contract_judgment; preserve all exposure/reproduction and remediation gates.\n"
            "Otherwise run every exact assigned suite and required samples in the existing arm order. suite-sample requires --plan/--plan-sha256 and --source-review/--source-review-sha256. Preserve the retained process receipt for every sample.\n"
            "Include the completed source_review record in verdict input. Source clearance is never PASS, never fewer samples; uncertainty alone is never FAIL. Interrupted records cannot launch; restart rechecks current clean arms. No-suite verdicts need substantive source support for every AC.\n")
    out = header + suite_addition + coverage_addition + block
    if plan.get('attested_clauses'):
        out += ('\nThe following attested clauses are excluded from independent judgement. '
                'Do not read or validate parent capture artifacts. Independently judge the remaining clauses of every AC.\n'
                'Each per-AC attested_clauses list must match these exclusions, using [] for other ACs. '
                'Status and evidence describe only the independent remainder; every AC needs a substantive remainder that passed.\n'
                + json.dumps(plan['attested_clauses'], ensure_ascii=False, sort_keys=True) + '\n')
    if HANDOFF_PLACEHOLDER_RE.search(out):
        raise HandoffRefused("brief_placeholder_unfilled", HANDOFF_PLACEHOLDER_RE.search(out).group(0))
    return out


class RealHandoffSteps:
    """Production effects for `handoff`; tests substitute a fake with the same methods."""

    def __init__(self, req: HandoffRequest, *, skill: Path | None = None) -> None:
        self.req = req
        self.skill = locate_skill(skill)
        self.kit = req.kit_root or Path(__file__).resolve().parent

    def _git(self, *args: str) -> str:
        done = subprocess.run(["git", "-C", str(self.req.project_root), *args], capture_output=True, text=True)
        if done.returncode != 0:
            raise HandoffRefused("git_failed", " ".join(args[:2]))
        return done.stdout

    def branch_head(self) -> str:
        return self._git("rev-parse", self.req.branch).strip()

    def managed_drift(self) -> list[str]:
        names = self._git("diff", "--name-only", self.req.baseline, self.req.main_branch).splitlines()
        return [n for n in names if n and not _EXEMPT_RE.match(n)]

    def terminal_integrity(self) -> tuple[str, str]:
        import managed_payload_provenance as provenance

        result = provenance.verify_terminal_integrity(
            self.req.worktree / '.nightshift', spec_id=self.req.spec_id, receipt_ref=self.req.receipt_ref,
            receipt_sha256=self.req.receipt_sha256, run_id=None)
        return str(result.outcome), str(result.reason_code)

    def scope_gate(self) -> dict[str, Any]:
        import textwrap

        # BUG-NS-KIT-328: the supplied baseline and branch (the gate's own pair; handoff has
        # already pinned the branch to the worker-done head) are classified before any path
        # is; an obsolete pair stops here with the shared reason and its correction.
        guard = _comparison_context_authority()
        context = guard.classify_comparison_context(
            self.req.project_root, baseline=self.req.baseline, head=self.req.branch,
            main_branch=self.req.main_branch)
        if guard.refuses(context, "scope"):
            return {"status": context.reason, "output": context.render()[-2000:],
                    "comparison_context": context.as_dict()}
        block = _skill_block(self.skill, "# NIGHTSHIFT-SCOPE-GATE-BEGIN", "# NIGHTSHIFT-SCOPE-GATE-END")
        with tempfile.TemporaryDirectory(prefix="ns-scope-gate-") as scratch:
            script = Path(scratch) / "scope_gate.py"
            script.write_text(textwrap.dedent("   " + block) + "\n", encoding="utf-8")
            done = subprocess.run(
                [sys.executable, str(script), str(self.req.project_root), self.req.spec_path, self.req.main_branch,
                 self.req.baseline, self.req.branch], capture_output=True, text=True,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        status = next((ln.split(":", 1)[1].strip() for ln in done.stdout.splitlines() if ln.startswith("SCOPE-CHECK:")),
                      "unknown")
        return {"status": status, "output": done.stdout[-2000:]}

    def report_check(self) -> list[str]:
        import validate_specs

        path = Path(self.req.worktree) / self.req.report_path
        if not path.is_file():
            return ["run report missing"]
        findings = validate_specs.validate_report_headings(path)
        from handoff_coverage import capture, CoverageRefusal
        try:
            capture(self.req.worktree, candidate=self.req.worker_done_head, spec_id=self.req.spec_id,
                spec_path=self.req.spec_path, report_paths=[self.req.report_path], current_ref=self.req.main_branch,
                authority_root=self.req.project_root,
                authorities=json.loads(self.req.coverage_authorities.read_text()) if getattr(self.req, 'coverage_authorities', None) else None)
        except (CoverageRefusal, OSError, ValueError) as error:
            findings.append(str(error))
        if "❌" in path.read_text(encoding="utf-8"):
            findings.append("report contains a failed-check marker")
        return findings

    def handoff_details(self):
        import yaml
        from validate_specs import handoff_fields_required, validate_handoff_revert_lines
        try:
            text = self._git('show', f'{self.req.main_branch}:{self.req.spec_path}')
            fm = yaml.safe_load(text.split('---', 2)[1]) or {}
            created = fm.get('created')
            birth = None
            if created is None:
                dates = self._git('log', self.req.main_branch, '--follow', '--diff-filter=A',
                    '--format=%cs', '--', self.req.spec_path).splitlines()
                if not dates:
                    raise HandoffRefused('handoff_fields', 'trusted source creation date unavailable')
                birth = dates[-1]
            required = handoff_fields_required(created, source_birth=birth)
            if not required and self.req.worker_handoff is None:
                return {}
            worker = _worker_handoff_fields(self.req.worker_handoff) if self.req.worker_handoff else {}
            from validate_specs import validate_handoff_field_presence
            missing = validate_handoff_field_presence(worker)
            if missing:
                raise HandoffRefused('handoff_fields', '; '.join(missing))
            direction = load_parent_handoff_direction(self.req)
            details = {**worker, 'directed_by': direction.record()['directed_by'], 'head': self.req.worker_done_head}
            errors = validate_handoff_revert_lines(details, created=created, source_birth=birth,
                recorded_head=self.req.worker_done_head, parent_direction=direction.record())
            if errors:
                raise HandoffRefused('handoff_fields', '; '.join(errors))
            details['direction_context_sha256'] = direction.sha256
            return details
        except (OSError, ValueError, IndexError, TypeError) as error:
            raise HandoffRefused('handoff_fields', str(error)) from error

    def recheck_handoff_details(self, original):
        if self.handoff_details() != original:
            raise HandoffRefused('handoff_fields_changed')

    def verification_economics(self) -> dict[str, Any]:
        import verification_economics as economics
        from nightshift_coordinator import load_yaml

        spec_file = self.req.project_root / self.req.spec_path
        policy = economics.load_policy(spec_file.parent.parent)
        if not policy.get("enabled", False):
            return {"status": "disabled", "launch_allowed": True, "marks_done": False}
        context = dict(self.req.economics_context or {})
        intent = context.pop("intent", {})
        from suite_lanes import capture_selection
        selection = capture_selection(self.req.worktree, baseline_ref=self.req.baseline,
            head_ref=self.req.worker_done_head, spec_path=self.req.spec_path, main_branch=self.req.main_branch,
            override_commands=(() if self.req.no_suite else self.req.suite_commands or None))['record']
        if not selection['executable']:
            raise HandoffRefused('suite_full_command_unavailable')
        commands = selection['commands'] or ['no-suite contractual verification']
        command = " && ".join(commands)
        spec_file = self.req.project_root / self.req.spec_path
        proposal = economics.pinned_proposal(self.req.worktree, spec_file,
            source_ref=self.req.worker_done_head, command=command, action="prepare_dispatch",
            action_id="prepare-dispatch",
            expected_new_evidence=intent.get("expected_new_evidence", ""),
            changed_boundary=intent.get("changed_boundary", ""))
        return economics.admit_launch(spec_file.parent.parent, spec_file, run_id=self.req.run_id,
                                    proposal=proposal, context=context, policy=policy, phase='review')

    def prepare_dispatch(self, timeout_s: float) -> dict[str, Any]:
        req = self.req
        surface = req.private_dir / "surface"
        evidence = req.evidence or (req.project_root / ".nightshift" / "reports" / f"{req.spec_id}-verifier-surface.json")
        argv = [sys.executable, str(Path(__file__).resolve()), "prepare-dispatch", "--source", str(req.worktree),
                "--destination", str(surface), "--baseline", req.baseline, "--head", req.worker_done_head,
                "--spec-id", req.spec_id, "--run-id", req.run_id, "--report-path", req.report_path,
                "--evidence", str(evidence), "--spec-path", req.spec_path]
        if req.economics_context is not None:
            binding = req.private_dir / 'economics-binding.json'
            binding.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            binding.write_text(json.dumps({'root': str((req.project_root / req.spec_path).parent.parent), 'repository': str(req.worktree),
                'spec_file': str(req.project_root / req.spec_path), 'source_ref': req.worker_done_head,
                'run_id': req.run_id, 'context': dict(req.economics_context)}, sort_keys=True))
            argv += ['--economics-binding', str(binding)]
        for command in req.suite_commands:
            argv += ["--suite-command", command]
        if req.no_suite:
            argv.append("--no-suite")
        if req.materialize_suite_environment:
            argv.append("--materialize-suite-environment")
        if req.ledger_path is not None:
            argv += ["--ledger", str(req.ledger_path)]
        if req.ledger_identity_file is not None:
            argv += ["--ledger-identity-file", str(req.ledger_identity_file)]
        if req.document_intake is not None:
            argv += ["--document-intake", str(req.document_intake.resolve())]
        if req.attestation_context is not None:
            argv += ['--attestation-context', str(req.attestation_context)]
        if req.coverage_authorities is not None:
            argv += ['--coverage-authorities', str(req.coverage_authorities)]
        if req.prehandoff_receipt is not None:
            argv += ['--prehandoff-receipt', str(req.prehandoff_receipt)]
        shutil.rmtree(surface, ignore_errors=True)
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s)
        except subprocess.TimeoutExpired as error:
            raise HandoffRefused("prepare_dispatch_timeout", f"{timeout_s:g}s derived budget") from error
        if done.returncode != 0:
            try:
                diagnostic = json.loads(done.stderr)
                reason = diagnostic.get('controller_reason', '')
                if reason.startswith('prehandoff_') and diagnostic.get('guard_file'):
                    self.prehandoff = json.loads(Path(diagnostic['guard_file']['path']).read_text())
            except (OSError, ValueError, TypeError, AttributeError):
                reason = ''
            raise HandoffRefused(reason if reason.startswith(('prehandoff_', 'comparison_context_'))
                                 else 'prepare_dispatch_failed', done.stderr[-300:])
        if evidence.is_file():
            try:
                self.prehandoff = json.loads(evidence.read_text()).get('prehandoff')
            except (OSError, ValueError, AttributeError):
                raise HandoffRefused('prehandoff_result_unavailable')
        return json.loads(done.stdout)

    def build_brief(self, plan: Mapping[str, Any]) -> tuple[str, str]:
        spec_text = self._git("show", f"{self.req.main_branch}:{self.req.spec_path}")
        return compose_handoff_brief(self.skill, spec_text, plan, self.req.private_dir / "verdict.json",
            project_root=(Path(plan["arm_working_directories"]["head"]) / self.req.spec_path).parent.parent.parent), spec_text

    def brief_check(self, brief_path: Path, spec_copy: Path) -> tuple[bool, str]:
        block = _skill_block(self.skill, "# NIGHTSHIFT-BRIEF-CHECK-BEGIN", "# NIGHTSHIFT-BRIEF-CHECK-END")
        done = subprocess.run(["bash", "-c", f'{block}\nbrief_check "$1" "$2"', "bash", str(brief_path), str(spec_copy)],
                              capture_output=True, text=True)
        return done.returncode == 0 and "BRIEF: clean" in done.stdout, done.stdout[-500:]

    def checkpoint(self, event: str) -> None:
        script = self.kit / "extension_checkpoint.sh"
        if not script.is_file():
            return
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run([str(script), "--project-root", str(self.req.project_root), "--run-id", self.req.run_id,
                            "--spec-id", self.req.spec_id, "--run-kind", self.req.run_kind, "--event", event,
                            "--outcome", "passed" if event == "work.completed" else "unknown"],
                           capture_output=True, text=True, timeout=60)

    def record_stage(self, stage: str, seconds: float) -> None:
        import record_metrics

        if self.req.metrics_dir is not None:
            with contextlib.suppress(ValueError, OSError, TimeoutError):
                record_metrics.append_timing_record(self.req.metrics_dir, self.req.spec_id, "stage",
                                                    {"stage": stage, "seconds": round(seconds, 3)})


def run_handoff(req: HandoffRequest, steps: Any, *, clock: Any = _time.monotonic) -> dict[str, Any]:
    """Every post-worker-done step in one invocation; refuses if the worker head moved (R5)."""
    done: list[str] = []
    economics_summary = None
    handoff_details = None
    # A poller can tell "running" from "crashed": the record exists before any step runs.
    persist_private(req.result_path.parent, req.result_path.name,
                    json.dumps({"status": "running", "spec_id": req.spec_id}, sort_keys=True))

    def head_unmoved(label: str) -> None:
        done.append(f"head_check:{label}")
        head = steps.branch_head()
        if head != req.worker_done_head:
            # BUG-NS-KIT-107 R5: the stale_head family (formerly worker_head_moved); detail unchanged.
            raise HandoffRefused("stale_head", f"{label}: branch head differs from worker-done head")

    try:
        head_unmoved("start")
        done.append("managed_drift")
        moved = steps.managed_drift()
        if moved:
            raise HandoffRefused("managed_path_moved", ", ".join(moved[:5]))
        done.append("terminal_integrity")  # exactly once, run_id=None, before anything touches main
        outcome, reason = steps.terminal_integrity()
        if outcome != "allow":
            raise HandoffRefused("terminal_integrity", f"{outcome} {reason}")
        done.append("scope_gate")
        gate = steps.scope_gate()
        if gate.get("comparison_context") is not None:
            raise HandoffRefused(gate["status"], gate["output"][-300:])
        if gate["status"] not in {"clean", "amended", "not_run"}:
            raise HandoffRefused("scope_gate", gate["status"])
        done.append("report_check")
        findings = steps.report_check()
        if findings:
            raise HandoffRefused("report_check", "; ".join(findings))
        details_step = getattr(steps, 'handoff_details', None)
        if details_step is not None:
            handoff_details = details_step()
        economics_step = getattr(steps, "verification_economics", None)
        if economics_step is not None:
            try:
                economics_summary = economics_step()
            except ValueError as error:
                raise HandoffRefused("verification_economics_invalid", str(error)) from error
            if economics_summary.get("status") != "disabled":
                done.append("verification_economics")
            if not economics_summary["launch_allowed"]:
                result = {"status": "review_needed", "spec_id": req.spec_id, "steps": done,
                          "verification_economics": economics_summary, "marks_done": False}
                persisted = persist_private(req.result_path.parent, req.result_path.name, json.dumps(result, sort_keys=True))
                return {**result, "result_file": persisted}
        done.append("prepare_dispatch")
        timeout_s = prepare_dispatch_timeout_s(req.metrics_dir)
        started = clock()
        plan = steps.prepare_dispatch(timeout_s)
        steps.record_stage("surface_preparation", clock() - started)
        if plan.get('suite_commands') and (plan.get('suite_environment') or {}).get('launch_allowed') is not True:
            raise HandoffRefused('verification_environment_unavailable', 'Repair the recorded runtime/cache/output prerequisite before suite launch; setup is not a test sample.')
        done.append("brief")
        brief, spec_text = steps.build_brief(plan)
        req.private_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        brief_file = persist_private(req.private_dir, "brief.md", brief)
        persist_private(req.private_dir, "plan.json", json.dumps(plan, sort_keys=True))
        spec_copy = req.private_dir.with_name(req.private_dir.name + "-spec-copy.md")
        spec_copy.write_text(spec_text, encoding="utf-8")
        done.append("brief_check")
        clean, text = steps.brief_check(Path(brief_file["path"]), spec_copy)
        if not clean:
            raise HandoffRefused("brief_contaminated", text.strip()[:300])
        head_unmoved("final")
        if handoff_details is not None:
            steps.recheck_handoff_details(handoff_details)
        for event in ("work.completed", "verification.requested"):
            done.append(f"checkpoint:{event}")
            steps.checkpoint(event)
        result = {"status": "ok", "spec_id": req.spec_id, "steps": done, "brief": brief_file,
                  "private_dir": str(req.private_dir), "head": req.worker_done_head,
                  "prepare_dispatch_timeout_s": timeout_s, "scope_check": gate["status"],
                  "verifier_budget_s": verifier_budget_s(
                      req.metrics_dir, samples_per_arm=int((plan.get("sampling") or {}).get(
                          "required_samples_per_arm", SAMPLES_DEFAULT)),
                      suites=len(plan.get("suite_commands") or []) or 1),
                  "integration_budget_s": integration_budget_s(req.metrics_dir)}
        if handoff_details:
            result.update(handoff_details)
        if "ledger_baseline" in plan:
            result["ledger_baseline"] = copy.deepcopy(plan["ledger_baseline"])
    except HandoffRefused as refusal:
        result = {"status": "refused", "spec_id": req.spec_id, "reason": refusal.reason, "detail": refusal.detail,
                  "steps": done}
    if getattr(steps, 'prehandoff', None) is not None:
        result['prehandoff'] = steps.prehandoff
    if economics_summary is not None and economics_summary.get("status") != "disabled":
        result["verification_economics"] = economics_summary
    persisted = persist_private(req.result_path.parent, req.result_path.name, json.dumps(result, sort_keys=True))
    if result.get('status') == 'ok' and not req.no_suite and bool(plan.get('suite_commands', req.suite_commands)):
        try:
            from loop_events import observe_delivery_boundary
            import spec_artifacts
            install = spec_artifacts.reports_root_for_spec_path(req.project_root / req.spec_path).parent
            offer = plan.get('ledger_baseline')
            known = isinstance(offer, dict) and offer.get('status') in {'matched', 'not_matched'}
            observe_delivery_boundary(install, req.spec_id, run_id=req.run_id, action_id='baseline-reuse',
                eligibility=offer['status'] == 'matched' if known else None,
                disposition='offered' if known and offer['status'] == 'matched' else 'not_offered',
                reason_code=offer.get('reason') if known else 'missing_transport',
                source_receipt_digest=offer.get('record_digest') if known else None,
                demand_receipt_digest=persisted.get('sha256'))
        except Exception:
            pass
    return {**result, "result_file": persisted}


def handoff_main(args: argparse.Namespace) -> int:
    root = args.project_root.resolve()
    req = HandoffRequest(
        project_root=root, worktree=args.worktree.resolve(), spec_id=args.spec_id, spec_path=args.spec_path,
        run_id=args.run_id, baseline=args.baseline, branch=args.branch, worker_done_head=args.worker_done_head,
        receipt_ref=args.receipt_ref, receipt_sha256=args.receipt_sha256, report_path=args.report_path,
        private_dir=args.private_dir.resolve(),
        result_path=(args.result_path or root / ".nightshift" / "reports" / args.spec_id / "handoff.json").resolve(),
        main_branch=args.main_branch, suite_commands=list(args.suite_command), metrics_dir=args.metrics_dir,
        no_suite=args.no_suite, materialize_suite_environment=args.materialize_suite_environment, run_kind=args.run_kind, kit_root=args.kit_root, evidence=args.evidence,
        economics_context=json.loads(args.economics_context.read_text()) if getattr(args, "economics_context", None) else None,
        ledger_path=args.ledger, ledger_identity_file=args.ledger_identity_file,
        document_intake=args.document_intake,
        attestation_context=getattr(args, 'attestation_context', None),
        coverage_authorities=getattr(args, 'coverage_authorities', None),
        prehandoff_receipt=getattr(args, 'prehandoff_receipt', None),
        worker_handoff=getattr(args, 'worker_handoff', None),
        parent_direction=getattr(args, 'parent_direction', None),
        parent_direction_sha256=getattr(args, 'parent_direction_sha256', None))
    try:
        steps = RealHandoffSteps(req, skill=args.skill)
    except VerdictAssemblyError as error:
        print(json.dumps({"status": "refused", "reason": "skill_missing", "detail": str(error)}), file=sys.stderr)
        return 2
    result = run_handoff(req, steps)
    print(json.dumps({k: result[k] for k in ("status", "reason", "steps", "result_file", "private_dir", "ledger_baseline") if k in result},
                     sort_keys=True))
    return 0 if result["status"] == "ok" else 2



def main(argv: list[str] | None = None) -> int:
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    if raw_argv and not raw_argv[0].startswith("-") and raw_argv[0] not in {
        "prepare-dispatch",
        "prepare-surface",
        "document-intake-inventory",
        "verify-document-intake",
        "scope-inventory",
        "verifier-self-test",
        "verify-preflight-proof",
        "verify-evidence-projection",
        "suite-sample",
        "record-source-review",
        "throughput-report",
        "lane-spend-report",
        "ledger",
        "assemble-verdict",
        "validate-verdict",
        "trusted-kit",
        "handoff",
        "handoff-report",
        "merge-gate",
        "findings",
        "probe-projection",
        "capture-attested-evidence",
    }:
        data = load_report(Path(raw_argv[0]))
        errors = validate_report_dict(data)
        if errors:
            for err in errors:
                print(err, file=sys.stderr)
            return 1
        print(render_markdown(data))
        return 0
    if raw_argv[:1] == ["ledger"]:
        return ledger_main(raw_argv[1:])
    if raw_argv[:1] == ["findings"]:
        import findings_ledger
        return findings_ledger.main(raw_argv[1:])
    parser = argparse.ArgumentParser(description="Nightshift verification helpers")
    subparsers = parser.add_subparsers(dest="command")
    probe = subparsers.add_parser('probe-projection')
    probe.add_argument('--source', required=True, type=Path)
    probe.add_argument('--source-id', required=True)
    probe.add_argument('--source-root', required=True, type=Path)
    probe.add_argument('--source-path', required=True)
    probe.add_argument('--baseline', required=True)
    probe.add_argument('--head', required=True)
    probe.add_argument('--spec-id', required=True)
    probe.add_argument('--spec-path', default=None)
    probe.add_argument('--report-path', action='append', default=[])
    probe.add_argument('--preflight-proof-sha256', default=None)
    capture = subparsers.add_parser('capture-attested-evidence')
    capture.add_argument('--source', required=True, type=Path)
    capture.add_argument('--baseline', required=True)
    capture.add_argument('--head', required=True)
    capture.add_argument('--spec-id', required=True)
    capture.add_argument('--spec-path', required=True)
    capture.add_argument('--declaration-sha256', required=True)
    capture.add_argument('--attestation-context', required=True, type=Path)
    capture.add_argument('--capturing-actor', required=True)
    capture.add_argument('--main-branch', default='main')
    capture.add_argument('--report-path', action='append', default=[])
    inventory = subparsers.add_parser("document-intake-inventory")
    inventory.add_argument("--source", required=True, type=Path)
    inventory.add_argument("--baseline", required=True)
    inventory.add_argument("--head", required=True)
    inventory.add_argument("--spec-id", required=True)
    inventory.add_argument("--spec-path", default=None)
    inventory.add_argument("--report-path", action="append", required=True)
    inventory.add_argument('--main-branch', default='main')
    intake_check = subparsers.add_parser("verify-document-intake")
    intake_check.add_argument("--plan", required=True, type=Path)
    intake_check.add_argument("--plan-sha256", required=True)
    intake_check.add_argument("--path", required=True)
    intake_check.add_argument("--phase", required=True, choices=("before_derivation", "after_derivation"))
    intake_check.add_argument("--derived-subject", action="append", default=[])
    intake_check.add_argument("--arm", choices=ARM_LABELS, default=None)
    prepare = subparsers.add_parser("prepare-surface")
    prepare.add_argument("--source", required=True, type=Path)
    prepare.add_argument("--destination", required=True, type=Path)
    prepare.add_argument("--baseline", required=True)
    prepare.add_argument("--head", required=True)
    prepare.add_argument("--report-path", action="append", required=True)
    prepare.add_argument("--evidence", required=True, type=Path)
    prepare.add_argument("--spec-id", required=True)
    prepare.add_argument("--spec-path", default=None)
    prepare.add_argument("--document-intake", type=Path, default=None)
    prepare.add_argument('--main-branch', default='main')
    dispatch = subparsers.add_parser("prepare-dispatch")
    dispatch.add_argument('--economics-context', type=Path)
    dispatch.add_argument('--economics-binding', type=Path)
    dispatch.add_argument('--risk-paired', action='store_true',
        help='Prepare the policy-required nominal verifier roles before launching either')
    dispatch.add_argument('--primary-verifier-id')
    dispatch.add_argument('--adversarial-verifier-id')
    dispatch.add_argument('--adversarial-destination', type=Path)
    dispatch.add_argument('--adversarial-evidence', type=Path)
    dispatch.add_argument('--implementer-id', action='append', default=[])
    dispatch.add_argument("--source", required=True, type=Path)
    dispatch.add_argument("--destination", required=True, type=Path)
    dispatch.add_argument("--baseline", required=True)
    dispatch.add_argument("--head", required=True)
    dispatch.add_argument("--report-path", action="append", required=True)
    dispatch.add_argument("--evidence", required=True, type=Path)
    dispatch.add_argument("--spec-id", required=True)
    dispatch.add_argument("--run-id", required=True)
    dispatch.add_argument("--suite-command", action="append", default=[])
    dispatch.add_argument("--materialize-suite-environment", action="store_true",
        help="Parent-owned bounded UV dependency preparation; never executes the configured suite")
    # SPEC-NS-KIT-004 R1: docs/design specs: emit the no-test-suite brief and never
    # default to commands.test.
    dispatch.add_argument("--no-suite", action="store_true")
    dispatch.add_argument('--review-mode', default='full')
    # SPEC-288: repository-relative path of the spec under verification. Supplying
    # it is what permits that spec's predeclared external evidence to be projected;
    # omitting it leaves the dispatch exactly as it was before SPEC-288.
    dispatch.add_argument("--spec-path", default=None)
    dispatch.add_argument("--document-intake", type=Path, default=None)
    dispatch.add_argument('--attestation-context', type=Path, default=None)
    dispatch.add_argument('--coverage-authorities', type=Path, default=None)
    dispatch.add_argument('--prehandoff-receipt', type=Path, default=None)
    # SPEC-NS-KIT-002-005 R1: give the verifier each arm's contractual spec projection.
    # SPEC-NS-KIT-008: default-on; --project-spec is an accepted no-op, --no-project-spec opts out.
    dispatch.add_argument("--project-spec", dest="project_spec", action="store_true", default=True)
    dispatch.add_argument("--no-project-spec", dest="project_spec", action="store_false")
    # BUG-NS-KIT-140 R5: project both arms' spec from main (or an ancestor), not from each arm.
    dispatch.add_argument("--contract-ref", default=None)
    # SPEC-390-002: the coordinator's own SHA-256 of the retained preflight result a
    # `preflight-proof:` declaration names. Never taken from the spec or the report.
    prepare.add_argument("--preflight-proof-sha256", default=None)
    dispatch.add_argument("--preflight-proof-sha256", default=None)
    # SPEC-NS-KIT-002-002: optional main test-status ledger projected as a reused baseline.
    dispatch.add_argument("--ledger", type=Path, default=None)
    dispatch.add_argument("--ledger-identity-file", type=Path, default=None)
    # SPEC-NS-KIT-002-004: R3 isolation (LABEL=VALUE, baseline/head) and R5 trusted main copy.
    dispatch.add_argument("--arm-device", action="append", default=[])
    dispatch.add_argument("--arm-runtime", action="append", default=[])
    dispatch.add_argument("--main-branch", default="main")
    assemble = subparsers.add_parser("assemble-verdict")
    assemble.add_argument("--metrics-dir", type=Path, default=None, help="parent timing destination; default main-root install or private input metrics")
    assemble.add_argument("--plan", required=True, type=Path)
    assemble.add_argument('--evidence', type=Path, default=None)
    assemble.add_argument("--input", required=True, type=Path)
    assemble.add_argument("--spec-path", default=None)
    assemble.add_argument("--spec-file", type=Path, default=None)
    assemble.add_argument("--main-root", type=Path, default=None)
    assemble.add_argument("--main-branch", default="main")
    assemble.add_argument("--skill", type=Path, default=None)
    assemble.add_argument("--out", type=Path, default=None)
    validate = subparsers.add_parser("validate-verdict")
    validate.add_argument("--plan", required=True, type=Path)
    validate.add_argument('--evidence', type=Path, default=None)
    validate.add_argument("--verdict", required=True, type=Path)
    validate.add_argument("--spec-path", default=None)
    validate.add_argument("--spec-file", type=Path, default=None)
    validate.add_argument("--main-root", type=Path, default=None)
    validate.add_argument("--main-branch", default="main")
    validate.add_argument("--skill", type=Path, default=None)
    trusted = subparsers.add_parser("trusted-kit")
    trusted.add_argument("--source", required=True, type=Path)
    trusted.add_argument("--main-branch", default="main")
    trusted.add_argument("--materialize", type=Path, default=None)
    inventory = subparsers.add_parser("scope-inventory")
    inventory.add_argument("--surface", required=True, type=Path)
    inventory.add_argument("paths", nargs="*", help=argparse.SUPPRESS)
    gate = subparsers.add_parser("merge-gate")
    gate.add_argument("--plan", type=Path, default=None)
    gate.add_argument("--evidence", type=Path, default=None)
    gate.add_argument("--verdict", type=Path, default=None)
    gate.add_argument("--peer-plan", type=Path, default=None)
    gate.add_argument("--peer-evidence", type=Path, default=None)
    gate.add_argument("--peer-verdict", type=Path, default=None)
    gate.add_argument("--branch", required=True)
    gate.add_argument("--candidate", default=None)
    gate.add_argument("--head-record", type=Path, default=None)
    gate.add_argument("--suite-head-record", action="append", default=[],
                      help="NAME=PATH: one declared suite's head record (list-form commands.test, SPEC-NS-KIT-348)")
    gate.add_argument("--ledger-root", type=Path, default=None)
    gate.add_argument("--heartbeat", type=Path, default=None)
    gate.add_argument("--repo", type=Path, default=Path.cwd())
    gate.add_argument("--main-root", type=Path, default=None)
    gate.add_argument("--main-branch", default="main")
    handoff_report = subparsers.add_parser('handoff-report')
    handoff_report.add_argument('--handoff', action='append', type=Path, required=True)
    handoff_report.add_argument('--sha256', action='append', required=True)
    hand = subparsers.add_parser("handoff")
    hand.add_argument("--project-root", type=Path, default=Path.cwd())
    hand.add_argument("--worktree", required=True, type=Path)
    for name in ("spec-id", "spec-path", "run-id", "baseline", "branch", "worker-done-head", "receipt-ref",
                 "receipt-sha256", "report-path"):
        hand.add_argument(f"--{name}", required=True)
    hand.add_argument("--private-dir", required=True, type=Path)
    hand.add_argument("--result-path", type=Path, default=None)
    hand.add_argument("--main-branch", default="main")
    hand.add_argument("--suite-command", action="append", default=[])
    hand.add_argument("--no-suite", action="store_true")
    hand.add_argument("--materialize-suite-environment", action="store_true")
    hand.add_argument("--metrics-dir", type=Path, default=None)
    hand.add_argument("--run-kind", default="kickoff", choices=("run", "kickoff"))
    hand.add_argument("--kit-root", type=Path, default=None)
    hand.add_argument("--evidence", type=Path, default=None)
    hand.add_argument("--ledger", type=Path, default=None)
    hand.add_argument("--ledger-identity-file", type=Path, default=None)
    hand.add_argument("--document-intake", type=Path, default=None)
    hand.add_argument('--attestation-context', type=Path, default=None)
    hand.add_argument('--coverage-authorities', type=Path, default=None)
    hand.add_argument('--prehandoff-receipt', type=Path, default=None)
    hand.add_argument('--worker-handoff', type=Path, default=None,
                      help='worker testing/risk/how_to_revert JSON; no actor authority')
    hand.add_argument('--parent-direction', type=Path, default=None,
                      help='separate parent-controlled sealed context, never worker input')
    hand.add_argument('--parent-direction-sha256', default=None)
    hand.add_argument("--skill", type=Path, default=None)
    hand.add_argument("--economics-context", type=Path, default=None,
                      help="parent intent, receipt references and exact owner disposition; opt-in config only")
    subparsers.add_parser("verifier-self-test")
    sample = subparsers.add_parser("suite-sample")
    source = subparsers.add_parser('record-source-review')
    source.add_argument('--plan', type=Path, required=True)
    source.add_argument('--plan-sha256', required=True)
    source.add_argument('--input', type=Path, required=True)
    source.add_argument('--output-dir', type=Path, required=True)
    for flag in ('--plan', '--source-review'):
        sample.add_argument(flag, type=Path)
        sample.add_argument(flag+'-sha256')
    sample.add_argument("--spec-id", required=True)
    sample.add_argument("--arm", required=True)
    sample.add_argument("--suite", required=True)
    sample.add_argument("--sample", type=int, default=1)
    sample.add_argument('--economics-context', type=Path)
    sample.add_argument('--economics-binding', type=Path)
    sample.add_argument('--read-only-arm', action='append', default=[], type=Path)
    sample.add_argument('--temporary-dir', type=Path)
    sample.add_argument('--native-timeout-s', type=float, default=None)
    sample.add_argument("--metrics-dir", type=Path, default=Path(".nightshift/metrics"))
    sample.add_argument("--xcode", action="store_true")
    sample.add_argument("--output-dir", type=Path, default=None,
                        help="persist full output here first and print a bounded summary (SPEC-NS-KIT-002-007 R6)")
    sample.add_argument("--no-heavy-lease", action="store_true")
    sample.add_argument("suite_command", nargs=argparse.REMAINDER)
    report = subparsers.add_parser("throughput-report")
    report.add_argument("--metrics-dir", action="append", required=True)
    report.add_argument("--delivery-sources", type=Path, default=None,
                        help="declared local evidence descriptors; optional read-only coverage join")
    report.add_argument("--json", action="store_true")
    report.add_argument("--out", type=Path, default=None)
    lane = subparsers.add_parser("lane-spend-report")
    lane.add_argument("--metrics-dir", type=Path, required=True)
    lane.add_argument("--runs-dir", type=Path, default=None)
    lane.add_argument("--git-repo", type=Path, default=None)
    lane.add_argument("--rev", default="HEAD", help="pin the git history read, so a re-run is byte-identical")
    lane.add_argument("--trailers-file", type=Path, default=None, help="offline JSONL of trailer records")
    lane.add_argument("--specs-dir", type=Path, default=None)
    lane.add_argument("--specs-dir-in-repo", action="append", default=None)
    lane.add_argument("--project", default=None)
    lane.add_argument("--json", action="store_true")
    lane.add_argument("--out", type=Path, default=None)
    evidence_check = subparsers.add_parser("verify-evidence-projection")
    evidence_check.add_argument("--surface", required=True, type=Path)
    evidence_check.add_argument("--candidate-revision-digest", required=True)
    proof_check =subparsers.add_parser("verify-preflight-proof")
    proof_check.add_argument("--surface", required=True, type=Path)
    proof_check.add_argument("--candidate-revision-digest", required=True)
    args = parser.parse_args(raw_argv)
    if args.command == "scope-inventory":
        if args.paths:
            parser.error("scope-inventory does not accept path filters")
        try:
            names = verifier_scope_inventory(args.surface)
            if any(name.splitlines() != [name] for name in names):
                raise ValueError("scope inventory contains a name unrepresentable as one output line")
        except (ImportError, OSError, RuntimeError, ValueError) as error:
            print(f"scope-inventory refused: {type(error).__name__}", file=sys.stderr)
            return 2
        if names:
            print("\n".join(names))
        return 0
    if args.command == 'prepare-dispatch' and args.review_mode != 'full':
        print('prepare-dispatch refused: persona_verifier_diff_only_refused', file=sys.stderr)
        return 2
    if args.command == 'prepare-dispatch':
        role_values = (args.primary_verifier_id, args.adversarial_verifier_id,
                       args.adversarial_destination, args.adversarial_evidence)
        if ((args.risk_paired and any(value is None for value in role_values))
                or (not args.risk_paired and (any(value is not None for value in role_values)
                                             or args.implementer_id))):
            print('prepare-dispatch refused: risk_pair_arguments_incomplete', file=sys.stderr)
            return 2
    if args.command == 'probe-projection':
        try:
            record = probe_projection(args.source, source_id=args.source_id,
                source_root=args.source_root, source_path=args.source_path,
                baseline_ref=args.baseline, head_ref=args.head, spec_path=args.spec_path,
                spec_id=args.spec_id, report_paths=args.report_path,
                preflight_proof_sha256=args.preflight_proof_sha256)
        except (ValueError, OSError, RuntimeError) as error:
            # Failure details may contain private source bindings. Publish only
            # the exception class, never a host path from an underlying reader.
            print(json.dumps({'status': 'evidence_gap', 'reason': 'projection_probe_unavailable',
                              'error_type': type(error).__name__}), file=sys.stderr)
            return 2
        print(json.dumps(record, sort_keys=True))
        return 0
    trusted_record: dict[str, Any] | None = None
    if args.command in {"prepare-dispatch", "assemble-verdict", "validate-verdict", "merge-gate", "capture-attested-evidence"}:
        # SPEC-NS-KIT-002-004 R5: these commands always run from main's copy of the kit.
        trust_source = args.source if args.command in {"prepare-dispatch", "capture-attested-evidence"} else (args.main_root or Path.cwd())
        try:
            trusted_record, rerun = ensure_trusted_kit(trust_source, raw_argv, main_branch=args.main_branch)
        except TrustedKitError as refusal:
            print(json.dumps({"status": "evidence_gap", "controller_reason": "trusted_kit_unavailable",
                              "detail": str(refusal)}, sort_keys=True), file=sys.stderr)
            return 2
        if rerun is not None:
            return rerun
    if args.command == 'capture-attested-evidence':
        from spec_artifacts import ArtifactError
        try:
            result = capture_attested_evidence(args.source, baseline_ref=args.baseline,
                head_ref=args.head, spec_path=args.spec_path, spec_id=args.spec_id,
                declaration_sha256=args.declaration_sha256,
                context=load_attestation_context(args.attestation_context, args.spec_path),
                capturing_actor=args.capturing_actor, main_branch=args.main_branch,
                report_paths=args.report_path)
        except (ValueError, OSError, RuntimeError, ArtifactError) as error:
            reason = error.reason if isinstance(error, DeclaredInputRefusal) else 'attestation_declaration_invalid'
            print(json.dumps({'status': 'evidence_gap', 'reason': reason,
                'error_type': type(error).__name__}), file=sys.stderr)
            return 2
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.command == "trusted-kit":
        try:
            record = resolve_trusted_kit(args.source, main_branch=args.main_branch)
            if args.materialize is not None:
                if record["copy"] != "main":
                    raise TrustedKitError(f"no main copy to materialize ({record.get('reason')})")
                materialize_trusted_kit(args.source, record, args.materialize)
        except TrustedKitError as refusal:
            print(f"trusted-kit: {refusal}", file=sys.stderr)
            return 2
        print(json.dumps(public_trusted_record(record, reexecuted=False), sort_keys=True))
        return 0
    if args.command == 'handoff-report':
        try:
            return handoff_report_main(args)
        except (HandoffRefused, OSError, ValueError) as error:
            print(str(error), file=sys.stderr)
            return 2
    if args.command == "handoff":
        return handoff_main(args)
    if args.command == "merge-gate":
        return merge_gate_main(args)
    if args.command == "validate-verdict":
        return validate_verdict_main(args)
    if args.command == "assemble-verdict":
        return assemble_verdict_main(args, trusted_record or {})
    if args.command == 'record-source-review':
        from source_compliance import load_reference, review, publish, _json
        plan = load_reference({'path': str(args.plan), 'sha256': args.plan_sha256})
        request = _json(args.input.read_bytes())
        record = review(plan, request)
        reference = publish(plan, record, args.output_dir)
        if os.environ.get('NIGHTSHIFT_RUN_ID') and (args.output_dir.parent / 'config.yaml').is_file():
            from loop_events import open_run_log
            open_run_log(args.output_dir.parent, plan['run_id']).emit('step_completed', plan['spec_id'],
                step='source_review', status=record['status'], review_sha256=record['review_sha256'])
        print(json.dumps(reference, sort_keys=True))
        return 0
    if args.command == "suite-sample":
        from source_compliance import load_reference
        plan = load_reference({'path': str(args.plan), 'sha256': args.plan_sha256}) if args.plan else None
        source_review = load_reference({'path': str(args.source_review), 'sha256': args.source_review_sha256}) if args.source_review else None
        command = list(args.suite_command)
        if command and command[0] == "--":
            command = command[1:]
        if not command:
            print("suite-sample requires a command after --", file=sys.stderr)
            return 2
        return run_suite_sample(
            command, spec_id=args.spec_id, arm=args.arm, suite=args.suite,
            sample=args.sample, metrics_dir=args.metrics_dir, xcode=args.xcode,
            dispatch_plan=plan, source_review=source_review,
            output_dir=args.output_dir, heavy=not args.no_heavy_lease,
            economics_context=json.loads(args.economics_context.read_text()) if args.economics_context else None,
            economics_binding=args.economics_binding, read_only_arms=args.read_only_arm, temporary_dir=args.temporary_dir,
            **({'native_timeout_s': args.native_timeout_s} if args.native_timeout_s is not None else {}),
        )
    if args.command == "lane-spend-report":
        args.specs_dir_in_repo = args.specs_dir_in_repo or ["canonical/specs", ".nightshift/specs", "specs"]
        return lane_spend_main(args)
    if args.command == "throughput-report":
        sources: list[tuple[str, Path]] = []
        for raw in args.metrics_dir:
            label, sep, location = raw.partition("=")
            directory = Path(location if sep else raw)
            if not directory.is_dir():
                print(f"throughput-report: not a directory: {directory.name}", file=sys.stderr)
                return 2
            sources.append((label if sep else "", directory))
        delivery_sources = None
        if args.delivery_sources is not None:
            try:
                if args.delivery_sources.is_symlink() or args.delivery_sources.stat().st_size > 2 * 1024 * 1024:
                    raise ValueError('unbounded descriptor')
                delivery_sources = json.loads(args.delivery_sources.read_text(encoding='utf-8'))
                if not isinstance(delivery_sources, list):
                    raise ValueError('descriptor list required')
                delivery_sources = [dict(item) if isinstance(item, dict) else {} for item in delivery_sources]
                for item in delivery_sources:
                    for key in ('path', 'manifest_path', 'canonical_root'):
                        if isinstance(item.get(key), str) and not Path(item[key]).is_absolute():
                            item[key] = args.delivery_sources.parent / item[key]
            except (OSError, ValueError, TypeError, RecursionError):
                delivery_sources = [{'kind': 'unsupported'}]
        data = build_throughput_report(sources, delivery_sources=delivery_sources)
        text = json.dumps(data, indent=2, sort_keys=True) if args.json else render_throughput_report(data)
        if args.out is not None:
            args.out.write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
        return 0
    if args.command == "verify-evidence-projection":
        outcome = check_projected_evidence(
            args.surface,
            expected_candidate_revision_digest=args.candidate_revision_digest,
        )
        print(json.dumps(outcome, sort_keys=True))
        return 0 if outcome["result"] == "verified" else 1
    if args.command == "verify-preflight-proof":
        outcome = check_projected_preflight_proof(
            args.surface,
            expected_candidate_revision_digest=args.candidate_revision_digest,
        )
        print(json.dumps(outcome, sort_keys=True))
        return 0 if outcome["result"] == "verified" else 1
    if args.command == "verify-document-intake":
        try:
            if args.plan.is_symlink() or not args.plan.is_file():
                raise ValueError("plan is not a regular file")
            body = args.plan.read_bytes()
            if hashlib.sha256(body).hexdigest() != args.plan_sha256:
                raise ValueError("plan differs from parent assignment")
            plan = json.loads(body, object_pairs_hook=_unique_json_object)
            outcome = check_document_intake(plan, path=args.path, phase=args.phase,
                                            derived_subjects=args.derived_subject, arm=args.arm)
        except (OSError, ValueError, RuntimeError):
            outcome = {"result": "unverifiable", "reasons": ["document_intake_identity"]}
        print(json.dumps(outcome, sort_keys=True))
        return 0 if outcome["result"] == "verified" else 1
    if args.command == "document-intake-inventory":
        try:
            result = prepare_document_intake_inventory(args.source, baseline_ref=args.baseline,
                head_ref=args.head, spec_id=args.spec_id, spec_path=args.spec_path,
                report_paths=args.report_path, main_branch=args.main_branch)
        except (OSError, ValueError, RuntimeError):
            print(json.dumps({"status": "refused", "reason": "document_intake_inventory_unavailable"}), file=sys.stderr)
            return 2
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.command in {"prepare-surface", "prepare-dispatch"}:
        try:
            classification = load_document_intake(args.document_intake)
        except DeclaredInputRefusal as refusal:
            _write_refusal_evidence(args.evidence, args.spec_id, args.spec_path, refusal)
            print(json.dumps({"status": "evidence_gap", "controller_reason": "verifier_surface_unavailable",
                              "document_intake_reason": refusal.reason}), file=sys.stderr)
            return 2
    if args.command in {"prepare-surface", "prepare-dispatch"}:
        context_refusal = _comparison_context_authority().ComparisonContextRefusal
    if args.command == "prepare-surface":
        try:
            prepare_verifier_surface(
                args.source, args.destination, baseline_ref=args.baseline,
                head_ref=args.head, report_paths=args.report_path, evidence_path=args.evidence,
                spec_id=args.spec_id, spec_path=args.spec_path,
                preflight_proof_sha256=args.preflight_proof_sha256,
                document_intake=classification, main_branch=args.main_branch,
            )
        except context_refusal as refusal:
            return _print_comparison_context_refusal(refusal)
        except (ValueError, OSError, RuntimeError) as error:
            print(json.dumps({'status': 'evidence_gap',
                'reason': error.reason if isinstance(error, DeclaredInputRefusal) else 'surface_preparation_unavailable',
                'error_type': type(error).__name__}), file=sys.stderr)
            return 2
        return 0
    if args.command == "prepare-dispatch":
        # R2/SPEC-243-001: when the caller supplies no explicit --suite-command,
        # derive the default from the source project's own declared config
        # rather than falling back silently to the no-test-suite brief.
        suite_commands = list(args.suite_command)
        if args.no_suite and suite_commands:
            print("--no-suite conflicts with --suite-command", file=sys.stderr)
            return 2
        if not suite_commands and not args.no_suite:
            suite_commands = None
        proof_digest = args.preflight_proof_sha256
        if proof_digest is None:
            # SPEC-390-002-002: no explicit flag -> the out-of-band record preflight
            # wrote. Consulted only when the spec declares a proof, so a spec with
            # none is untouched; an absent record leaves `no_reference_digest`.
            try:
                declared = resolve_declared_preflight_proofs(
                    args.source.resolve(), baseline_ref=args.baseline,
                    head_ref=args.head, spec_path=args.spec_path,
                )
            except (DeclaredInputRefusal, ValueError, RuntimeError):
                declared = []  # the dispatch below reports its own refusal
            if declared:
                try:
                    proof_digest = recorded_preflight_digest(
                        args.source, spec_id=args.spec_id, head_ref=args.head,
                    )
                except PreflightDigestRefusal as refusal:
                    print(json.dumps({
                        "status": "evidence_gap",
                        "controller_reason": refusal.reason,
                    }, sort_keys=True), file=sys.stderr)
                    return 2
        try:
            dispatch_options = dict(
                coverage_authorities=json.loads(args.coverage_authorities.read_text()) if getattr(args, 'coverage_authorities', None) else None,
                prehandoff_receipt=getattr(args, 'prehandoff_receipt', None),
                baseline_ref=args.baseline,
                economics_context=json.loads(args.economics_context.read_text()) if args.economics_context else None,
                economics_binding=args.economics_binding,
                head_ref=args.head, report_paths=args.report_path,
                suite_commands=suite_commands,
                materialize_suite_environment=args.materialize_suite_environment,
                spec_id=args.spec_id, run_id=args.run_id, spec_path=args.spec_path,
                review_mode=args.review_mode,
                preflight_proof_sha256=proof_digest,
                project_spec=args.project_spec,
                contract_ref=args.contract_ref, main_branch=args.main_branch,
                document_intake=classification,
                **({'attestation_context': load_attestation_context(args.attestation_context, args.spec_path)}
                   if args.attestation_context is not None else {}),
                ledger_path=args.ledger,
                arm_isolation={
                    "devices": dict(item.split("=", 1) for item in args.arm_device) or None,
                    "runtime": dict(item.split("=", 1) for item in args.arm_runtime) or None,
                },
                trusted_tooling=trusted_record,
                ledger_identity=(
                    load_ledger_identity(args.ledger_identity_file)
                    if args.ledger is not None and args.ledger_identity_file is not None else None
                ),
            )
            if args.risk_paired:
                prepared_roles = prepare_risk_verifier_dispatches(args.source,
                    destinations={'primary': args.destination, 'adversarial': args.adversarial_destination},
                    evidence_paths={'primary': args.evidence, 'adversarial': args.adversarial_evidence},
                    verifier_ids={'primary': args.primary_verifier_id, 'adversarial': args.adversarial_verifier_id},
                    implementer_ids=args.implementer_id, **dispatch_options)
            else:
                prepared = prepare_verifier_dispatch(args.source, args.destination,
                    evidence_path=args.evidence, **dispatch_options)
        except context_refusal as refusal:
            return _print_comparison_context_refusal(refusal)
        except (ArmIsolationError, ContractRefRefusal) as refusal:
            print(json.dumps({
                "status": "evidence_gap", "controller_reason": refusal.reason,
                "detail": refusal.detail,
            }, sort_keys=True), file=sys.stderr)
            return 2
        except DeclaredInputRefusal as refusal:
            _write_refusal_evidence(args.evidence, args.spec_id, args.spec_path, refusal)
            print(json.dumps({'status': 'evidence_gap', 'controller_reason': 'verifier_surface_unavailable',
                              'attestation_reason': refusal.reason}), file=sys.stderr)
            return 2
        except PrehandoffRefused as refusal:
            print(json.dumps({'status': 'evidence_gap', 'controller_reason': refusal.reason,
                              'check_sha256': refusal.record.get('command_sha256'),
                              'guard_file': refusal.record.get('record_file')}, sort_keys=True), file=sys.stderr)
            return 2
        except VerifierSurfacePreparationError as refusal:
            diagnostic = ({"document_intake_reason": refusal.__cause__.reason}
                          if isinstance(refusal.__cause__, DeclaredInputRefusal)
                          and refusal.__cause__.declaration == DOCUMENT_INTAKE_KEY else {})
            if isinstance(refusal.__cause__, DeclaredInputRefusal) and refusal.__cause__.declaration == 'attested_evidence':
                diagnostic['attestation_reason'] = refusal.__cause__.reason
            print(json.dumps({
                "status": "evidence_gap",
                "controller_reason": "verifier_surface_unavailable",
                **diagnostic,
            }, sort_keys=True), file=sys.stderr)
            return 2
        except (ValueError, OSError, RuntimeError):
            if not args.risk_paired:
                raise
            print(json.dumps({'status': 'evidence_gap',
                'controller_reason': 'risk_dispatch_preparation_unavailable'}, sort_keys=True), file=sys.stderr)
            return 2
        if args.risk_paired:
            # Only complete prepared tuples become launchable. Private source,
            # owner-decision and prior-review material stays in parent evidence.
            result = {'schema_version': 1, 'dispatches': [
                {'role': role, 'verifier_id': args.primary_verifier_id if role == 'primary'
                    else args.adversarial_verifier_id, 'plan': item.public_plan()}
                for role, item in zip(('primary', 'adversarial'), prepared_roles)]}
            print(json.dumps(result, sort_keys=True))
        else:
            print(json.dumps(prepared.public_plan(), sort_keys=True))
        return 0
    if args.command == "verifier-self-test":
        verifier_surface_self_test()
        return 0
    parser.error("a report path or subcommand is required")


def prepare_risk_verifier_dispatches(source_repository: Path, *, destinations: Mapping[str, Path],
    evidence_paths: Mapping[str, Path], verifier_ids: Mapping[str, str],
    implementer_ids: Iterable[str] = (), **dispatch_options) -> tuple[PreparedVerifierDispatch, ...]:
    """Prepare the required nominal passes before the parent launches either harness.

    Both high-tier surfaces are independent standalone repositories produced by
    the normal boundary. No verdict, retry/repair authority or first-review
    conclusion is accepted here. Any second preparation failure returns no
    launchable tuple; existing refusal evidence and partial surfaces remain.
    Non-high risk prepares only the primary and adds no nominal second pass.
    """
    from risk_tier import capture_committed_risk, risk_review_assignment_projection, _risk_json_hash
    options = dict(dispatch_options)
    if '_captured_inputs' in options:
        raise ValueError('dispatch_input_capture_parent_owned')
    if type(options.get('review_mode', 'full')) is not str or options.get('review_mode', 'full') != 'full':
        raise ValueError('persona_verifier_diff_only_refused')
    if 'risk_review_assignment' in options:
        raise ValueError('risk_review_assignment_parent_owned')
    options['report_paths'] = tuple(options.get('report_paths', ()))
    if options.get('suite_commands') is not None:
        options['suite_commands'] = tuple(options['suite_commands'])
    labels = [('baseline', str(options['baseline_ref'])), ('head', str(options['head_ref']))]
    for key in ('baseline_ref', 'head_ref'):
        options[key] = _run_git(source_repository, 'rev-parse', '--verify',
            '--end-of-options', str(options[key]) + '^{commit}').strip()
    main_branch = options.get('main_branch', 'main')
    if options.get('contract_ref') is not None:
        if not (options.get('spec_path') and options.get('project_spec')):
            raise ContractRefRefusal('contract_ref_needs_projection',
                '--contract-ref needs --spec-path and spec projection')
        labels.append(('contract', str(options['contract_ref'])))
        options['contract_ref'], _ = resolve_contract_ref(Path(source_repository).resolve(),
            options['contract_ref'], options['spec_path'], main_branch)
    commits = [('baseline', options['baseline_ref']), ('head', options['head_ref'])]
    if options.get('contract_ref') is not None:
        commits.append(('contract', options['contract_ref']))
    options['_captured_inputs'] = _DispatchInputCapture(
        str(Path(source_repository).resolve()), options.get('spec_path'), main_branch,
        options['spec_id'], options['run_id'], tuple(labels), tuple(commits))
    parent = _registered_main_capture_root(source_repository, main_branch)
    assessment = capture_committed_risk(source_repository, parent,
        baseline_ref=options['baseline_ref'], head_ref=options['head_ref'],
        spec_path=options.get('spec_path'), spec_id=options['spec_id'], main_branch=main_branch)
    roles = ('primary', 'adversarial') if assessment['policy']['tier'] == 'high' else ('primary',)
    implementers = list(implementer_ids)
    if (len(implementers) > 64 or any(not isinstance(identity, str)
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', identity) for identity in implementers)
            or len(implementers) != len(set(implementers))):
        raise ValueError('risk_review_issuer_not_independent')
    if len(roles) == 2:
        group = {'schema_version': 1, 'review_id': hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
                 'role': 'primary', 'primary_verifier_id': verifier_ids.get('primary'),
                 'adversarial_verifier_id': verifier_ids.get('adversarial'), 'implementer_ids': implementers}
        risk_review_assignment_projection(group)  # refuse reused/implementer issuer before surface writes
    else:
        identity = verifier_ids.get('primary')
        if (not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', identity)
                or identity in implementers):
            raise ValueError('risk_review_issuer_not_independent')
        group = None
    roots = [Path(destinations[role]).resolve() for role in roles]
    outputs = [Path(evidence_paths[role]).resolve() for role in roles]
    if (any(a == b or a.is_relative_to(b) or b.is_relative_to(a)
            for i, a in enumerate(roots) for b in roots[i+1:])
            or len(outputs) != len(set(outputs))
            or any(output == root or output.is_relative_to(root) for output in outputs for root in roots)):
        raise ValueError('risk_review_surfaces_not_isolated')
    prepared = []
    for role in roles:
        current = prepare_verifier_dispatch(source_repository, destinations[role],
            evidence_path=evidence_paths[role], **options,
            **({'risk_review_assignment': {**group, 'role': role}} if group is not None else {}))
        # A concurrently changed owner policy cannot leave a mixed pair launchable.
        if _risk_json_hash(current.evidence['risk_assessment']['policy']) != _risk_json_hash(assessment['policy']):
            raise VerifierSurfacePreparationError('risk_review_policy_changed_during_preparation')
        prepared.append(current)
    return tuple(prepared)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
