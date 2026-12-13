#!/usr/bin/env python3
"""SPEC-291 R4: the canonical entrypoint for a ``draft``/``planned`` -> ``ready`` promotion.

Promotion edits have historically happened as a manual frontmatter edit (a
``promotion_gap.resolved: true`` set by hand) plus a commit like ``chore:
resolve SPEC-276 promotion gap and promote draft -> ready``. That trail
carries no reason and no record of the validation an agent performed. This
module gives that flow a single canonical entrypoint that:

- reuses ``promotion_gap_error``/``promotion_transition_error`` rather than
  reimplementing the gap-resolution gate (Out of Scope: this spec never
  changes *whether* a promotion is allowed, only *why* it durably records
  one);
- resolves a declared ``promotion_gap`` in its own frontmatter write (status
  unchanged) before the status transition, because
  ``write_spec_frontmatter``'s refusal gate reads the pre-mutation
  frontmatter -- a promotion attempted in the same write as its own gap
  resolution would still see the unresolved gap and refuse;
- delegates the actual ``draft``/``planned`` -> ``ready`` transition to
  ``StatusStore.transition_commit_backed``, which writes the durable
  checkpoint, the ``status-transition`` artifact, and the frontmatter, in
  that order;
- additionally persists the validation knowledge behind the promotion --
  the resolved gap's resolution rationale, and any agent-gathered findings
  or evidence -- as ``decision``/``context``/``validation-evidence``
  artifacts (R4), so a later reader reconstructs what was decided, why, and
  on what evidence from the artifact index alone.
"""
from __future__ import annotations

import argparse
import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import lifecycle
import release_handoff
import spec_artifacts
from spec_frontmatter import (
    parse_spec_file,
    promotion_gap_error,
    promotion_transition_error,
    spec_metadata_policy_for_specs_dir,
    write_spec_frontmatter,
)
from status_store import StatusStore


class PromotionError(RuntimeError):
    """Raised when a promotion cannot be durably performed."""


def readiness_refusal(
    frontmatter: Mapping[str, Any], body: str, *, reviewed: str | None = None,
    specs_dir: Path | None = None, spec_metadata_policy: Any = None,
) -> tuple[str | None, "lifecycle.ReadinessResult"]:
    """BUG-NS-KIT-100 R4: the intrinsic-readiness gate, shared with ``board_ctl.py rules check``.

    Returns ``(refusal, result)``: ``FAIL`` is always refused; ``REVIEW`` is refused unless
    a non-empty ``reviewed`` rationale is given. SPEC-419: the project's ``spec_metadata``
    policy (read from ``specs_dir``'s config unless passed) is part of readiness, so an invalid
    policy or a violating value refuses promotion with the config/metadata diagnostic.
    """
    if spec_metadata_policy is None and specs_dir is not None:
        spec_metadata_policy = spec_metadata_policy_for_specs_dir(specs_dir)
    result = lifecycle.intrinsic_readiness(frontmatter, body, spec_metadata_policy)
    spec_id = str(frontmatter.get("id") or "")
    findings = "; ".join(result.findings)
    if result.level is lifecycle.Readiness.FAIL:
        return f"promotion refused: {spec_id} intrinsic readiness FAIL: {findings}", result
    if result.level is lifecycle.Readiness.REVIEW and not (isinstance(reviewed, str) and reviewed.strip()):
        return (f"promotion refused: {spec_id} intrinsic readiness REVIEW: {findings}; "
                "record a rationale with --readiness-reviewed"), result
    return None, result


def promote_to_ready(
    spec_path: Path,
    *,
    reason: str,
    run_id: str,
    status_store: StatusStore,
    actor: str = "coordinator",
    target_status: str = "ready",
    gap_resolution: Mapping[str, Any] | None = None,
    resolution_rationale: str | None = None,
    findings: Iterable[str] = (),
    evidence: Iterable[str] = (),
    readiness_reviewed: str | None = None,
) -> dict[str, Any]:
    """Promote one spec from ``draft``/``planned`` to ``ready`` (or ``planned``).

    ``gap_resolution`` merges into the spec's existing ``promotion_gap``
    mapping (e.g. ``{"resolved": True}`` or ``{"waived_reason": "..."}``) when
    a declared gap is currently unresolved. Supplying it without a declared
    gap, or without ``resolution_rationale``, is refused -- gap resolution
    must itself be evidenced.

    Returns ``{"checkpoint": ..., "artifacts": [...]}`` -- the durable status
    checkpoint and every artifact entry this call wrote.
    """
    if not isinstance(reason, str) or not reason.strip():
        raise PromotionError("promotion requires a non-empty reason")

    path = Path(spec_path).resolve()
    parsed = parse_spec_file(path)
    fm = parsed.frontmatter
    spec_id = str(fm.get("id") or "")
    if not spec_id:
        raise PromotionError(f"spec id missing from {path.name}")
    current_status = str(fm.get("status") or "")
    if current_status not in {"draft", "planned"}:
        raise PromotionError(
            f"promotion refused: {spec_id} status is {current_status!r}, "
            "not draft or planned"
        )

    from project_spec_rules import capture_for_spec, verify_current
    from validate_specs import validate_project_spec_rules
    project_policy = capture_for_spec(path)
    policy_findings = validate_project_spec_rules({**fm, 'status': target_status}, parsed.body, path,
        policy_bundle=project_policy, promotion=True)
    fatal_policy = [item for item in policy_findings if not item.startswith('WARNING: ')]
    if fatal_policy:
        raise PromotionError('; '.join(fatal_policy))
    findings = list(findings) + [item for item in policy_findings if item.startswith('WARNING: ')]
    from ac_literal_pins import findings as ac_pin_findings
    from validate_specs import validate_draft_formats
    format_results = validate_draft_formats({**fm, 'status': target_status}, parsed.body, path, promotion=True)
    if any(not item.startswith('WARNING: ') for item in format_results):
        raise PromotionError('; '.join(format_results))
    pin_findings = ac_pin_findings({**fm, 'status': target_status}, parsed.body, promotion=True)
    fatal_pins = [item for item in pin_findings if not item.startswith('WARNING: ')]
    if fatal_pins:
        raise PromotionError('; '.join(fatal_pins))
    # Accepted local reasons remain visible in ordinary indexed context records.
    findings = list(findings) + [item for item in pin_findings if item.startswith('WARNING: ')]

    # R4: refuse before any write (including the gap-resolution write below).
    from validate_specs import validate_attested_evidence
    attestation_findings = validate_attested_evidence({**fm, 'status': target_status}, parsed.body, path,
                                                      require_approval=target_status == 'ready')
    if attestation_findings:
        raise PromotionError('; '.join(attestation_findings))
    readiness_refused, readiness = readiness_refusal(
        fm, parsed.body, reviewed=readiness_reviewed, specs_dir=path.parent)
    if readiness_refused:
        raise PromotionError(readiness_refused)
    manifest_path = path.parent.parent / "release-manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        errors = release_handoff.validate_spec_handoff({**fm, "status": target_status}, path.parent.parent, manifest)
        blocking = [item for item in errors if not item.startswith("WARNING:")]
        if blocking:
            raise PromotionError(f"promotion refused: {spec_id} release-plan validation: " + "; ".join(blocking))

    declared_gap = fm.get("promotion_gap")
    gap_kind = declared_gap.get("kind") if isinstance(declared_gap, Mapping) else None
    unresolved = declared_gap is not None and promotion_gap_error(
        fm, specs_dir=path.parent
    ) is not None

    policy_changed = verify_current(project_policy, path.parent.parent / "config.yaml")
    if policy_changed:
        raise PromotionError("; ".join(policy_changed))
    if unresolved:
        if gap_resolution is None:
            raise PromotionError(
                f"promotion refused: {spec_id} has an unresolved promotion_gap "
                f"{gap_kind!r}; supply gap_resolution"
            )
        if not isinstance(resolution_rationale, str) or not resolution_rationale.strip():
            raise PromotionError(
                "resolving a promotion_gap requires a non-empty resolution_rationale"
            )

        def _resolve_gap(current: dict[str, Any]) -> dict[str, Any]:
            gap = dict(current.get("promotion_gap") or {})
            gap.update(gap_resolution)
            return {**current, "promotion_gap": gap}

        parsed = write_spec_frontmatter(path, _resolve_gap)
        fm = parsed.frontmatter

    refusal = promotion_transition_error(fm, target_status, specs_dir=path.parent)
    if refusal:
        raise PromotionError(refusal)

    policy_changed = verify_current(project_policy, path.parent.parent / "config.yaml")
    if policy_changed:
        raise PromotionError("; ".join(policy_changed))
    checkpoint = status_store.transition_commit_backed(
        path, target_status, run_id=run_id, source="promotion",
        reason=reason, actor=actor,
    )

    reports_root = spec_artifacts.reports_root_for_spec_path(path)
    written: list[dict[str, Any]] = []

    if unresolved:
        decision = lifecycle.decision_record(
            trigger=f"promotion_gap:{gap_kind}",
            current_state=current_status,
            candidates=[target_status],
            reason=str(declared_gap.get("reason", "")) if isinstance(declared_gap, Mapping) else "",
            findings=list(findings),
            resolution=str(resolution_rationale),
            rationale=str(resolution_rationale),
            authority=actor,
        )
        written.append(spec_artifacts.write_artifact(
            reports_root, spec_id, type="decision", actor=actor,
            summary=f"resolved promotion_gap {gap_kind}: {str(resolution_rationale)[:100]}",
            content={"decision": decision, "gap_resolution": dict(gap_resolution or {})},
        ))

    if readiness.level is lifecycle.Readiness.REVIEW:
        review_rationale = str(readiness_reviewed).strip()
        written.append(spec_artifacts.write_artifact(
            reports_root, spec_id, type="decision", actor=actor,
            summary=f"reviewed intrinsic readiness REVIEW: {review_rationale[:100]}",
            content={"decision": lifecycle.decision_record(
                trigger="intrinsic_readiness:REVIEW", current_state=current_status,
                candidates=[target_status], reason="; ".join(readiness.findings),
                findings=list(readiness.findings), resolution=review_rationale,
                rationale=review_rationale, authority=actor)},
        ))

    findings = list(findings)
    if findings:
        written.append(spec_artifacts.write_artifact(
            reports_root, spec_id, type="context", actor=actor,
            summary=f"{len(findings)} finding(s) gathered for promotion to {target_status}",
            content={"findings": findings},
        ))

    evidence = list(evidence)
    if evidence:
        written.append(spec_artifacts.write_artifact(
            reports_root, spec_id, type="validation-evidence", actor=actor,
            summary=f"validation performed for promotion to {target_status}",
            content={"evidence": evidence},
        ))

    return {"checkpoint": checkpoint, "artifacts": written}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec_file", type=Path)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--reason", required=True)
    parser.add_argument("--actor", default="coordinator")
    parser.add_argument("--target-status", default="ready", choices=("ready", "planned"))
    parser.add_argument("--gap-resolved", action="store_true")
    parser.add_argument("--gap-waived-reason")
    parser.add_argument("--resolution-rationale")
    parser.add_argument("--readiness-reviewed", metavar="RATIONALE",
                        help="accept an intrinsic-readiness REVIEW result, recording this rationale")
    parser.add_argument("--finding", action="append", default=[])
    parser.add_argument("--evidence", action="append", default=[])
    return parser


def main(argv: list[str] | None = None) -> int:
    ns = build_parser().parse_args(argv)
    gap_resolution: dict[str, Any] | None = None
    if ns.gap_resolved:
        gap_resolution = {"resolved": True}
    elif ns.gap_waived_reason:
        gap_resolution = {"waived_reason": ns.gap_waived_reason}

    store = StatusStore.for_specs_dir(ns.spec_file.resolve().parent)
    try:
        result = promote_to_ready(
            ns.spec_file, reason=ns.reason, run_id=ns.run_id, status_store=store,
            actor=ns.actor, target_status=ns.target_status,
            gap_resolution=gap_resolution, resolution_rationale=ns.resolution_rationale,
            findings=ns.finding, evidence=ns.evidence,
            readiness_reviewed=ns.readiness_reviewed,
        )
    except PromotionError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        return 1
    print(json.dumps({"ok": True, **result}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
