#!/usr/bin/env python3
"""Schema gate for independent AC-loosening reviews (SPEC-260)."""
from __future__ import annotations

import argparse
import json
import hashlib
import re
from pathlib import Path
from typing import Any


VERDICTS = {"approve", "veto", "redirect"}
KINDS = {"loosened", "covered-by", "runtime-captured", "moved-to"}


ORACLE_BOUNDARIES = {"native_role", "metadata", "visible_state", "direct_action", "command_dispatch"}


# SPEC290: a literal, source-owned adoption boundary; never derived from today().
READBACK_CUTOVER = "2026-11-08"
READBACK_FINDING = "state_change_readback: drive, reload, read persisted state; name restart/reload followed by store/file/API-of-record readback; UI/response echo alone is insufficient"
_STATE_CHANGE = re.compile(r"\b(?:persist(?:s|ed|ing)?|sav(?:e[ds]?|ing)|creat(?:e[ds]?|ing)|updat(?:e[ds]?|ing)|delet(?:e[ds]?|ing)|writ(?:e[sn]?|ing)|written)\b", re.I)
_RESET = re.compile(r"\b(restart|reload)(?:s|ed|ing)?\b", re.I)
_READ_SOURCE = re.compile(r"\b(?:read(?:s|ing|back)?|read[- ]back|quer(?:y|ies|ying)|inspect(?:s|ed|ing)?|fetch(?:es|ed|ing)?)\b[^.!?\n]{0,100}?\b(store|database|file|api[- ]of[- ]record|api\s+of\s+record|system\s+of\s+record)\b", re.I)
_NEGATED = re.compile(r"\b(?:without|never|not|no|before)\s+(?:\w+\s+){0,2}$", re.I)


def classify_readback(text: str) -> dict[str, object]:
    """Bounded authoring heuristic, not proof that a persisted read occurred.

    The markers name readback after a reset, including an explicit "read ...
    after restarting" clause. Negated/before-reset actions and a UI/response
    echo without an independently named source read do not discharge the rule.
    """
    if type(text) is not str:
        raise ValueError("AC readback text must be a string")
    normalized = re.sub(r"\s+", " ", text.replace("`", ""))
    claim = bool(_STATE_CHANGE.search(normalized))
    resets = [m for m in _RESET.finditer(normalized)
              if not _NEGATED.search(normalized[max(0, m.start()-35):m.start()])]
    reset = resets[0].group(1).lower() if resets else "none"
    reads = [m for m in _READ_SOURCE.finditer(normalized)
             if not _NEGATED.search(normalized[max(0, m.start()-35):m.start()])]
    ordered = [m for m in reads if any(
        a.end() <= m.start() or (
            m.end() <= a.start() and re.search(r"\bafter\s+(?:\w+\s+){0,2}$", normalized[m.end():a.start()], re.I)
        ) for a in resets)]
    readback = "none"
    if ordered:
        source = ordered[0].group(1).lower()
        readback = "api_of_record" if "record" in source else "store" if source in {"store", "database"} else "file"
    elif re.search(r"\b(?:ui|response|http|toast|screen)\b", normalized, re.I):
        readback = "echo"
    return {"claim": claim, "reset": reset, "readback": readback,
            "satisfies": not claim or (reset != "none" and readback in {"store", "file", "api_of_record"})}


def readback_epoch(created) -> str:
    """Unknown is a separate observation, never a historical exemption."""
    import datetime
    if type(created) is datetime.date:
        created = created.isoformat()
    if type(created) is not str or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", created):
        return "unknown"
    try:
        datetime.date.fromisoformat(created)
    except ValueError:
        return "unknown"
    return "before" if created < READBACK_CUTOVER else "at" if created == READBACK_CUTOVER else "after"


def readback_ac_items(body: str) -> dict[str, str]:
    """Extract only actual AC items, including bold IDs and continuations."""
    block = re.search(r"^## Acceptance Criteria\s*\n(.*?)(?=^## |\Z)", body, re.M | re.S)
    if not block:
        return {}
    return {k: v for k, v in _oracle_source_requirements(block.group(1)).items() if k.startswith("AC")}


def readback_lint_findings(frontmatter: dict, body: str) -> list[str]:
    """The new lint is warning-only; ordinary validation retains its own errors."""
    epoch = readback_epoch(frontmatter.get("created"))
    if epoch == "before":
        return []
    violations = [key for key, text in readback_ac_items(body).items()
                  if not classify_readback(text)["satisfies"]]
    if not violations:
        return []
    applicability = "adoption unknown; creation date cannot establish exemption; " if epoch == "unknown" else ""
    return ["WARNING: " + applicability + key + ": " + READBACK_FINDING for key in violations]


def _proposed_readback_finding(item) -> str | None:
    proposal = item.get("proposal") if isinstance(item, dict) else None
    proposed = proposal.get("new") if isinstance(proposal, dict) else None
    # Missing/malformed proposed text remains the existing schema's refusal.
    if isinstance(proposed, str) and not classify_readback(proposed)["satisfies"]:
        return READBACK_FINDING
    return None


def _oracle_requirements(spec_file):
    """Extract actual bold/unbold R/AC paragraphs rather than trusting ID labels."""
    return _oracle_source_requirements(Path(spec_file).read_text(encoding="utf-8"))


def _oracle_source_requirements(text):
    result = {}
    current = None
    for line in text.splitlines():
        match = re.match(r"^\s*-\s*\[[ xX]\]\s*(?:\*\*)?((?:R|AC)[0-9]+)\b(.*)", line)
        if match:
            current = match[1]
            tail = match[2].replace("**", "").lstrip(" :")
            result[current] = tail
        elif current is not None and line.startswith("  ") and line.strip():
            result[current] += " " + line.strip()
        else:
            current = None
    return {key: " ".join(value.split()) for key, value in result.items()}


def validate_oracle_claims(spec_file, claims, reviews) -> list[str]:
    """Admit mapped blocking oracles, with distinct observation boundaries.

    This verifies source/evidence/review binding. Independent source review must
    assess semantic entailment; text length or an ID is never its substitute.
    Invalid claims remain proposed contract changes, not product failures.
    """
    errors = []
    if not isinstance(claims, list) or not isinstance(reviews, list):
        return ["oracle claims/reviews must be lists"]
    try:
        requirements = _oracle_requirements(spec_file)
    except (OSError, ValueError) as exc:
        return [f"oracle source unavailable: {exc}"]
    root = Path(spec_file).resolve().parent.parent
    seen = set()
    for claim in claims:
        if not isinstance(claim, dict):
            errors.append("proposed oracle change: claim must be an object")
            continue
        cid = claim.get("id")
        prefix = f"proposed oracle change {cid}: "
        if not isinstance(cid, str) or not cid or cid in seen:
            errors.append(prefix + "unique claim id required")
        seen.add(str(cid))
        ids, quotes = claim.get("requirement_ids"), claim.get("requirement_quotes")
        if (not isinstance(ids, list) or not ids or not isinstance(quotes, dict)
            or set(quotes) != set(ids)
            or any(not isinstance(key, str) or key not in requirements
                   or quotes.get(key) != requirements[key] for key in ids)):
            errors.append(prefix + "actual requirement/AC source mapping required")
        assertion = claim.get("assertion")
        if not isinstance(assertion, str) or not assertion.strip() or not claim.get("justification"):
            errors.append(prefix + "assertion and justification required")
        boundary = claim.get("boundary")
        if not isinstance(boundary, str) or boundary not in ORACLE_BOUNDARIES:
            errors.append(prefix + "unknown observation boundary")
        mapped = " ".join(quotes[key] for key in ids) if isinstance(ids, list) and isinstance(quotes, dict) and all(isinstance(key, str) and isinstance(quotes.get(key), str) for key in ids) else ""
        # A requested visible control does not commission a platform-native role.
        if boundary == "native_role" and ("AXButton" not in mapped and "native role" not in mapped.lower()):
            errors.append(prefix + "native role is stronger than the mapped contract")
        evidence = claim.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            errors.append(prefix + "observation evidence required")
        else:
            supported = False
            for item in evidence:
                if not isinstance(item, dict):
                    errors.append(prefix + "invalid evidence descriptor")
                    continue
                name = item.get("path")
                path = root / name if isinstance(name, str) else root
                try:
                    path.resolve().relative_to(root)
                    data = path.read_bytes()
                except (ValueError, OSError):
                    errors.append(prefix + "observation source unavailable or outside install")
                    continue
                if hashlib.sha256(data).hexdigest() != item.get("sha256"):
                    errors.append(prefix + "observation source hash mismatch")
                if item.get("boundary") == boundary:
                    supported = True
            if not supported:
                errors.append(prefix + "observation boundary is unsupported (metadata cannot prove visible rendering or dispatch)")
        digest = hashlib.sha256(json.dumps(claim, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        matching = [r for r in reviews if isinstance(r, dict) and r.get("claim_id") == cid
                    and r.get("claim_sha256") == digest and r.get("verdict") == "approve"
                    and r.get("reviewer_run_id") and r.get("reviewer_run_id") != claim.get("proposer_run_id")
                    and r.get("requirement_analysis") and r.get("boundary_analysis")]
        if not claim.get("proposer_run_id") or len(matching) != 1:
            errors.append(prefix + "one independent, exact-claim semantic source review required")
    return errors


def _payload_oracle_errors(payload):
    if "oracle_claims" not in payload:
        return []
    if not payload.get("spec_file"):
        return ["proposed oracle change: spec_file required"]
    return validate_oracle_claims(payload["spec_file"], payload["oracle_claims"], payload.get("oracle_reviews", []))


def review(proposal: dict[str, Any]) -> dict[str, Any]:
    """Make the conservative, evidence-only reviewer decision for every AC."""
    acs = proposal.get("acs", [])
    rung2 = str(proposal.get("rung2_evidence", ""))
    no_rung2 = not rung2 or "zero commits" in rung2 or "zero verifier" in rung2
    decisions = []
    for item in acs if isinstance(acs, list) else []:
        result = dict(item)
        readback_finding = _proposed_readback_finding(item)
        if readback_finding:
            result["readback_findings"] = [readback_finding]
        if no_rung2:
            result["verdict"] = "veto"
            result["evidence"] = "missing rung-2 commits and verifier rounds"
        elif _proposed_readback_finding(item):
            result["verdict"] = "veto"
            result["evidence"] = _proposed_readback_finding(item)
        elif item.get("covered_by"):
            result["verdict"] = "redirect"
            result["redirect"] = str(item["covered_by"])
            result["evidence"] = "done spec satisfies the proposed criterion verbatim"
        else:
            result["verdict"] = "veto"
            result["evidence"] = "independent reviewer needs a cited covering spec/AC or runtime gate"
        decisions.append(result)
    result = {**proposal, "acs": decisions}
    if "oracle_claims" in proposal:
        result["oracle_errors"] = _payload_oracle_errors(proposal)
        result["oracle_disposition"] = "proposed_change" if result["oracle_errors"] else "accepted_mapping"
    return result


def validate(payload: dict[str, Any], *, max_loosened: int = 2) -> list[str]:
    """Return deterministic schema/rule failures; empty means auditable."""
    errors: list[str] = _payload_oracle_errors(payload)
    for key in ("spec_id", "reviewer_run_id", "rung2_evidence", "smallest_change_evidence", "acs"):
        if not payload.get(key):
            errors.append(f"missing required field: {key}")
    acs = payload.get("acs")
    if not isinstance(acs, list) or not acs:
        return errors + ["acs must be a non-empty list"]
    loosened = 0
    for index, item in enumerate(acs):
        prefix = f"acs[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} must be an object")
            continue
        if not item.get("id"):
            errors.append(f"{prefix}.id is required")
        verdict = item.get("verdict")
        if verdict not in VERDICTS:
            errors.append(f"{prefix}.verdict must be approve, veto, or redirect")
        if not item.get("evidence"):
            errors.append(f"{prefix}.evidence is required")
        proposal = item.get("proposal")
        if not isinstance(proposal, dict):
            errors.append(f"{prefix}.proposal is required")
            continue
        original, proposed, kind = proposal.get("original"), proposal.get("new"), proposal.get("kind")
        if not isinstance(original, str) or not original.strip():
            errors.append(f"{prefix}.proposal.original is required; an AC may never be deleted")
        if not isinstance(proposed, str) or not proposed.strip():
            errors.append(f"{prefix}.proposal.new is required; an AC may never be deleted")
        readback_finding = _proposed_readback_finding(item)
        if readback_finding and verdict != "veto":
            errors.append(f"{prefix}: {readback_finding}; echo-only criterion requires veto")
        if kind not in KINDS:
            errors.append(f"{prefix}.proposal.kind is invalid")
        if kind == "loosened" and verdict == "approve":
            loosened += 1
        if verdict == "redirect" and not item.get("redirect"):
            errors.append(f"{prefix}.redirect is required for redirect")
    if loosened > max_loosened:
        errors.append(f"approves {loosened} loosenings; maximum is {max_loosened}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("validate", help="only supported operation")
    parser.add_argument("verdict", type=Path)
    parser.add_argument("--max-loosened", type=int, default=2)
    args = parser.parse_args(argv)
    try:
        payload = json.loads(args.verdict.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"SCHEMA: reject: {exc}")
        return 1
    errors = validate(payload, max_loosened=args.max_loosened) if isinstance(payload, dict) else ["verdict must be an object"]
    for error in errors:
        print(f"SCHEMA: reject: {error}")
    print("GATE: " + ("accept" if not errors else "reject"))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
