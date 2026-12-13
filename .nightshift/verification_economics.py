"""Opt-in recommendations at existing parent boundaries, never a lifecycle/cache owner.

Decision/context artifacts are the only persistence. Native receipts and supported
reuse APIs remain authoritative; this module cannot waive, run or stop a gate.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import spec_artifacts
from spec_frontmatter import parse_spec_file

SCHEMA = "1.0.0"
MEASURES = ("native_seconds", "preparation_seconds", "reasoning_seconds", "human_queue_wait_seconds", "invocations")
DISPOSITIONS = {"continue", "reuse", "propose_amendment", "recommend_replacement", "hold", "stop"}


class EconomicsError(ValueError):
    """Invalid context cannot authorize an automatic action."""


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EconomicsError(f"{label} must be named")
    return value


def _obligation_ids(spec_file: Path) -> list[str]:
    return re.findall(r"^\s*- \[[ xX]\] \*{0,2}((?:R|AC)-?\d+)\b", spec_file.read_text(), re.M)


def contract_digest(spec_file: Path) -> str:
    """Contract text, excluding status/checkbox/path-only metadata."""
    text = spec_file.read_text()
    sections = re.findall(r"(?ms)^## (?:Requirements|Acceptance Criteria|Live Evidence)[^\n]*\n(.*?)(?=^## |\Z)", text)
    return _digest([re.sub(r"\[[ xX]\]", "[]", section).strip() for section in sections])


def _number(value: Any, label: str, *, positive: bool = False, integer: bool = False) -> None:
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
            or value < 0 or (positive and value == 0) or (integer and not isinstance(value, int))):
        raise EconomicsError(f"invalid {label}")


def load_policy(root: Path) -> dict[str, Any]:
    """Use the canonical multidocument config reader; missing feature stays legacy."""
    from nightshift_coordinator import load_yaml
    path = Path(root) / "config.yaml"
    if not path.exists():
        return {}
    policy = load_yaml(path).get("verification_economics", {})
    if not isinstance(policy, Mapping):
        raise EconomicsError("verification_economics must be a mapping")
    return dict(policy)


def _policy(policy: Mapping[str, Any]) -> None:
    if type(policy.get("enabled", False)) is not bool:
        raise EconomicsError("enabled must be boolean")
    allowed = {"enabled", "soft_duration_seconds", "soft_invocations", "soft_spend", "task_seconds", "stage_seconds", "retry_allowance"}
    if set(policy) - allowed:
        raise EconomicsError("unknown economics policy field")
    for key in ("soft_duration_seconds", "soft_invocations"):
        if key in policy:
            _number(policy[key], key, positive=True, integer=key == "soft_invocations")
    for key in ("task_seconds", "retry_allowance"):
        if key in policy:
            _number(policy[key], key, positive=True, integer=key == "retry_allowance")
    if "stage_seconds" in policy:
        if not isinstance(policy["stage_seconds"], Mapping):
            raise EconomicsError("stage_seconds must be a mapping")
        for stage, value in policy["stage_seconds"].items():
            _text(stage, "stage")
            _number(value, "stage allowance", positive=True)
    if "soft_spend" in policy:
        spend = policy["soft_spend"]
        if not isinstance(spend, Mapping) or set(spend) != {"amount", "currency"}:
            raise EconomicsError("soft_spend requires amount and currency")
        _number(spend["amount"], "soft_spend", positive=True)
        _text(spend["currency"], "currency")


def _receipt(row: Mapping[str, Any]) -> dict[str, Any]:
    """Unknown values cannot be relabelled as zero. A zero needs measured provenance."""
    row = dict(row)
    if set(row) != {"receipt_id", "run_id", "evidence", "source", "measurements", "failures"}:
        raise EconomicsError("receipt shape mismatch")
    _text(row["receipt_id"], "receipt_id")
    _text(row["run_id"], "originating run")
    evidence = row["evidence"]
    if not isinstance(evidence, Mapping) or set(evidence) != {"path", "sha256"}:
        raise EconomicsError("receipt needs original hash reference")
    relative = Path(_text(evidence["path"], "receipt path"))
    if relative.is_absolute() or ".." in relative.parts:
        raise EconomicsError("receipt reference must be portable")
    if not isinstance(evidence["sha256"], str) or len(evidence["sha256"]) != 64:
        raise EconomicsError("receipt digest missing")
    if not isinstance(row["failures"], list):
        raise EconomicsError("failures must be retained as a list")
    measurements = row["measurements"]
    if not isinstance(measurements, Mapping) or set(measurements) != {*MEASURES, "spend"}:
        raise EconomicsError("every measurement must be measured or explicitly unknown")
    for key, value in measurements.items():
        if not isinstance(value, Mapping) or set(value) != {"value", "unit", "scope", "availability"}:
            raise EconomicsError("measurement shape mismatch")
        _text(value["scope"], "measurement scope")
        if key != "spend" and value["unit"] != ("count" if key == "invocations" else "seconds"):
            raise EconomicsError("measurement unit mismatch")
        if value["availability"] == "unknown":
            if value["value"] is not None:
                raise EconomicsError("unknown measurement cannot become fabricated zero")
        elif value["availability"] == "measured":
            _number(value["value"], key, integer=key == "invocations")
            _text(value["unit"], "measurement unit")
        else:
            raise EconomicsError("unknown measurement availability")
    return row


def _unknown_measurements() -> dict[str, Any]:
    result = {key: {"value": None, "unit": "count" if key == "invocations" else "seconds",
                    "scope": "not measured by this receipt", "availability": "unknown"} for key in MEASURES}
    result["spend"] = {"value": None, "unit": None, "scope": "provider billing unavailable", "availability": "unknown"}
    return result


def _lineage(spec_file: Path) -> list[str]:
    """The existing parent relationship carries recovery/new-run cumulative history."""
    ids: list[str] = []
    selected = spec_file
    while True:
        fm = parse_spec_file(selected).frontmatter
        spec_id = _text(fm.get("id"), "spec ID")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", spec_id):
            raise EconomicsError("unsafe spec identity")
        if spec_id in ids:
            raise EconomicsError("cyclic spec lineage")
        ids.append(spec_id)
        parent = fm.get("parent")
        if not parent:
            return ids
        matches = [p for p in spec_file.parent.glob("*.md") if not p.name.startswith("_")
                   and parse_spec_file(p).frontmatter.get("id") == parent]
        if len(matches) != 1:
            raise EconomicsError("unresolved parent lineage")
        selected = matches[0]



def lineage_history(spec_file: Path) -> list[dict[str, Any]]:
    """The original task includes all declared descendants, not just this run's chain."""
    spec_file = Path(spec_file)
    chain = _lineage(spec_file)
    root_id = chain[-1]
    own = _history(spec_artifacts.reports_root_for_spec_path(spec_file), [chain[0]])
    if any(row.get('lineage', [None])[-1] != root_id for row in own):
        raise EconomicsError('original task lineage changed; history cannot reset')
    declarations = []
    for path in spec_file.parent.glob('*.md'):
        if path.name.startswith('_'):
            continue
        frontmatter = parse_spec_file(path).frontmatter
        if frontmatter.get('id'):
            declarations.append((str(frontmatter['id']), frontmatter.get('parent')))
    members = {root_id}
    while True:
        expanded = members | {identity for identity, parent in declarations if parent in members}
        if expanded == members:
            break
        members = expanded
    if any(sum(identity == value for identity, _ in declarations) != 1 for value in members):
        raise EconomicsError('ambiguous task lineage cannot reset cumulative history')
    parents = dict(declarations)
    def depth(identity):
        seen = set()
        while identity != root_id:
            if identity in seen or identity not in parents:
                raise EconomicsError('cyclic task lineage')
            seen.add(identity)
            identity = parents[identity]
        return len(seen)
    identities = sorted(members, key=lambda identity: (-depth(identity), identity))
    return _history(spec_artifacts.reports_root_for_spec_path(spec_file), identities)

def _history(reports: Path, ids: list[str]) -> list[dict[str, Any]]:
    rows = []
    for spec_id in ids:
        state, entries, _ = spec_artifacts.read_index_state(reports, spec_id)
        if state not in {"missing", "available", "empty"}:
            raise EconomicsError("artifact index cannot reset cumulative history")
        retained = {f"artifacts/{path.name}" for path in spec_artifacts.artifacts_dir(reports, spec_id).glob("verification-economics-*.json")}
        if retained - {entry.get("path") for entry in entries}:
            raise EconomicsError("retained economics artifacts missing from index; history cannot reset")
        for ordinal, entry in enumerate(entries):
            if entry.get("type") not in {"decision", "context"}:
                continue
            artifact = spec_artifacts.read_indexed_artifact(reports, spec_id, entry["path"])
            payload = json.loads(artifact["content"])
            record = payload.get("verification_economics")
            if record is not None:
                if record.get("schema_version") != SCHEMA or record.get("record_digest") != _digest(
                        {k: v for k, v in record.items() if k != "record_digest"}):
                    raise EconomicsError("decision schema/digest mismatch")
                if record.get('spec_id') != spec_id:
                    raise EconomicsError('economics record owner differs from indexed lineage owner')
                if 'lineage_sequence' in record:
                    _number(record['lineage_sequence'], 'lineage order', positive=True, integer=True)
                rows.append((record, str(payload.get('created', '')), ids.index(spec_id), ordinal))
    # New rows have a lineage-wide order allocated under the same record lock.
    # Legacy rows predate this field; their timestamps/ancestry retain a stable
    # fallback, and never outrank a subsequently sequenced concern.
    ordered = sorted(rows, key=lambda item:
        (1, item[0]['lineage_sequence']) if 'lineage_sequence' in item[0]
        else (0, item[1], -item[2], item[3]))
    seen, sequences, result = set(), {}, []
    for record, *_ in ordered:
        digest = record['record_digest']
        sequence = record.get('lineage_sequence')
        if sequence is not None and sequence in sequences and sequences[sequence] != digest:
            raise EconomicsError('conflicting lineage order cannot authorize a launch')
        if sequence is not None:
            sequences[sequence] = digest
        if digest not in seen:
            result.append(record)
            seen.add(digest)
    return result


def _seal_record(record: dict[str, Any], history: list[dict[str, Any]]) -> dict[str, Any]:
    """Order semantic changes once; replay retains the original digest/order."""
    body = {key: value for key, value in record.items() if key not in {'record_digest', 'lineage_sequence'}}
    previous = next((row for row in reversed(history) if
        {key: value for key, value in row.items() if key not in {'record_digest', 'lineage_sequence'}} == body), None)
    record.pop('lineage_sequence', None)
    if previous is not None:
        if 'lineage_sequence' in previous:
            record['lineage_sequence'] = previous['lineage_sequence']
    else:
        record['lineage_sequence'] = max((row.get('lineage_sequence', 0) for row in history), default=0) + 1
    record['record_digest'] = _digest({key: value for key, value in record.items() if key != 'record_digest'})
    return record

def _cumulative(receipts: list[dict[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key in MEASURES:
        values = [r["measurements"][key] for r in receipts]
        known = [v["value"] for v in values if v["availability"] == "measured"]
        result[key] = {"value": sum(known) if values and len(known) == len(values) else None,
                       "known_subtotal": sum(known) if known else None,
                       "unit": "count" if key == "invocations" else "seconds",
                       "scope": "deduplicated original receipts; categories remain separate"}
    currencies = {r["measurements"]["spend"]["unit"] for r in receipts
                  if r["measurements"]["spend"]["availability"] == "measured"}
    result["spend"] = {}
    for currency in sorted(currencies):
        values = [r["measurements"]["spend"] for r in receipts]
        known = [v["value"] for v in values if v["availability"] == "measured" and v["unit"] == currency]
        result["spend"][currency] = {"value": sum(known) if len(known) == len(values) else None,
                                      "known_subtotal": sum(known), "unit": currency}
    return result



def canonical_command(command: str, *, environment: Mapping[str, str] | None = None) -> str:
    """Canonical simple argv spelling; shell syntax/expansion stays byte-exact."""
    import shlex
    selected_environment = os.environ if environment is None else environment
    if any(character in command for character in ('$','`','\n','\\','=')) or selected_environment.get('BASH_ENV') or selected_environment.get('ENV'):
        return command
    quote = None
    for character in command:
        if character in {"'", '"'}:
            if quote is None:
                quote = character
            elif quote == character:
                quote = None
        elif quote is None and character in ';&|<>()*?[]{}~#!':
            return command
    try:
        tokens = shlex.split(command)
    except ValueError:
        return command
    if tokens and tokens[0] in {'if','then','else','elif','fi','for','while','until','do','done','case','esac','in','function','time','select','coproc'}:
        return command
    return shlex.join(tokens)


def pinned_proposal(repo: Path, spec_file: Path, *, source_ref: str, command: str,
                    action: str, action_id: str, expected_new_evidence: str = "",
                    changed_boundary: str = "", environment: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Capture current identities through the existing input/toolchain identity API."""
    from nightshift_verification.native_context import build_identity
    excluded = {"NIGHTSHIFT_ESCALATION_SIGNOFF", "NIGHTSHIFT_ACTIVE_SPEC", "NIGHTSHIFT_COORDINATOR_SESSION", "NIGHTSHIFT_RUN_ID"}
    selected_environment = os.environ if environment is None else environment
    env_digest = _digest({k: v for k, v in selected_environment.items() if k not in excluded})
    identity = build_identity(repo, source_ref, command=canonical_command(command, environment=selected_environment), env={"environment_digest": env_digest, "shell_command_policy": "byte_exact" if selected_environment.get("BASH_ENV") or selected_environment.get("ENV") else "simple_argv"},
                              host=_digest(platform.node()))
    spec_text = spec_file.read_bytes()
    obligations = _obligation_ids(spec_file)
    return {"action": action, "action_id": action_id, "obligations": obligations,
            "identity": {"source": identity["inputs_digest"], "spec": contract_digest(spec_file),
                         "environment": {k: identity[k] for k in ("env", "toolchain", "device_policy", "host")},
                         "command": {k: identity[k] for k in ("command", "selection", "flags")}},
            "expected_new_evidence": expected_new_evidence, "changed_boundary": changed_boundary}


def import_native_receipt(root: Path, relative_path: str, *, run_id: str) -> dict[str, Any]:
    """Fold an existing suite-sample receipt, without a new native telemetry launch."""
    path = Path(root) / relative_path
    if Path(relative_path).is_absolute() or ".." in Path(relative_path).parts or path.is_symlink():
        raise EconomicsError("native receipt requires a portable regular reference")
    payload = json.loads(path.read_text())
    native = payload.get("retained_native", payload)
    if native.get("kind") != "native":
        raise EconomicsError("not a supported suite-sample native receipt")
    measurements = _unknown_measurements()
    for key, value in (("native_seconds", native.get("wall_s")),
                       ("invocations", 0 if native.get("launch_denied") is True else 1)):
        if value is not None:
            measurements[key].update(value=value, availability="measured", scope="suite-sample command wall time" if key == "native_seconds" else "suite-sample observed launch")
    spend = native.get("spend")
    if isinstance(spend, Mapping) and spend.get("amount") is not None:
        measurements["spend"].update(value=spend["amount"], unit=spend.get("currency"),
                                     scope="available spend retained by original receipt", availability="measured")
    return _receipt({"receipt_id": _text(native.get("invocation_identity"), "native invocation identity"),
                     "run_id": native.get("run_id") or "unknown:" + _text(native.get("invocation_identity"), "native invocation identity"),
                     "source": {"kind": "native"},
                     "evidence": {"path": relative_path, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()},
                     "measurements": measurements,
                     "failures": payload.get("failure_names", []) or ([{"evidence_gap": payload["evidence_gap"], "native_exit_code": native.get("native_exit_code")}] if payload.get("evidence_gap") else [] if native.get("native_exit_code") == 0 else
                                 [{"native_exit_code": native.get("native_exit_code"), "state": payload.get("state", "unknown")}])})


def import_timing_receipt(root: Path, relative_path: str, *, run_id: str, stage: str) -> dict[str, Any]:
    """Read retained normal-boundary instrumentation, keeping nonnative categories distinct.

    Sidecars are mutable while work runs; import only a retained final snapshot. A
    later changed original fails closed rather than resetting/double-counting it.
    """
    from nightshift_verification import native_timing as record_metrics
    categories = {"surface_preparation": "preparation_seconds", "coordination_gate_wait": "human_queue_wait_seconds"}
    if stage not in categories:
        raise EconomicsError("stage cannot be relabelled as reasoning/native time")
    path = Path(root) / relative_path
    payload = json.loads(path.read_text())
    validated = record_metrics.validate_timing_record("stage", {"stage": stage, "seconds": payload.get("stages", {}).get(stage)})
    measurements = _unknown_measurements()
    seconds = validated["seconds"]
    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
        measurements[categories[stage]].update(value=seconds, availability="measured", scope=f"record_metrics stage {stage}; completed retained snapshot")
    return _receipt({"receipt_id": _digest({"run_id": run_id, "stage": stage, "path": relative_path}),
                     "run_id": run_id, "source": {"kind": "timing", "stage": stage},
                     "evidence": {"path": relative_path, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()},
                     "measurements": measurements, "failures": []})


def supported_reuse(context: Mapping[str, Any], identity: Mapping[str, Any], *, now: datetime) -> dict[str, Any]:
    """Always ask the existing owner, including on replay; never mint reuse eligibility."""
    proof = context.get("reuse")
    if proof is None:
        return {"eligible": False, "reason": "no_supported_proof"}
    if not isinstance(proof, Mapping):
        raise EconomicsError("reuse proof must name its supported API")
    if proof.get("kind") == "ledger":
        from nightshift_verification.native_context import reuse_decision
        current = {"inputs_digest": identity["source"], **identity["environment"], **identity["command"]}
        if proof.get("spec_digest") != identity["spec"]:
            return {"eligible": False, "reason": "contract_binding_missing_or_changed"}
        decision = reuse_decision(proof.get("record"), current, now=now)
        return {"eligible": decision["reuse"], "api": "verification_report.reuse_decision", **decision}
    if proof.get("kind") == "recovery":
        from unblock_spec import recovery_eligibility
        if proof.get("spec_digest") != identity["spec"] or proof.get("identity") != identity:
            return {"eligible": False, "reason": "recovery_boundary_mismatch"}
        decision = recovery_eligibility(proof["record"], proof["current"], now=now)
        return {"api": "unblock_spec.recovery_eligibility", **decision}
    raise EconomicsError("unsupported reuse API")


def _checkpoint_unlocked(root: Path, spec_file: Path, *, run_id: str, proposal: Mapping[str, Any],
               context: Mapping[str, Any] | None = None, policy: Mapping[str, Any] | None = None,
               now: datetime | None = None, controller: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Record then recommend at a stable boundary. No execution or lifecycle effect."""
    root, spec_file = Path(root).resolve(), Path(spec_file).resolve()
    policy = dict(policy) if policy is not None else load_policy(root)
    _policy(policy)
    if not policy.get("enabled", False):
        return {"status": "disabled", "launch_allowed": True, "marks_done": False}
    now = now or datetime.now(timezone.utc)
    context = dict(context or {})
    if set(context) - {"receipts", "owner_signal", "disposition", "reuse", "plan", "boundary", "launch", "evidence", "owner_authority", "required_reads", "oracle_claims", "oracle_reviews", "comparison_evidence", "plan_amendment", "_consume", "_strict", "_boundary"}:
        raise EconomicsError("unsupported context (budget reset/waiver/lifecycle not permitted)")
    proposal = dict(proposal)
    if set(proposal) != {"action_id", "action", "obligations", "identity", "expected_new_evidence", "changed_boundary"}:
        raise EconomicsError("proposal shape mismatch")
    _text(proposal["action"], "proposed action")
    _text(proposal["action_id"], "stable parent action ID")
    _text(run_id, "run_id")
    if not isinstance(proposal["obligations"], list) or not proposal["obligations"]:
        raise EconomicsError("unmet obligations must be retained")
    for obligation in proposal["obligations"]:
        _text(obligation, "obligation ID")
    if not set(proposal["obligations"]).issubset(_obligation_ids(spec_file)):
        raise EconomicsError("proposal names an unknown requirement/AC obligation")
    identity = proposal["identity"]
    if not isinstance(identity, Mapping) or set(identity) != {"source", "spec", "environment", "command"}:
        raise EconomicsError("exact source/spec/environment/command identity required")
    if any(value is None or value == "" or value == {} for value in identity.values()):
        raise EconomicsError("incomplete pinned identity")
    if any(not isinstance(identity[key], str) or not re.fullmatch(r"[a-f0-9]{64}", identity[key]) for key in ("source", "spec")):
        raise EconomicsError("source/spec digest identity required")
    if not isinstance(identity["environment"], Mapping) or set(identity["environment"]) != {"env", "toolchain", "device_policy", "host"}:
        raise EconomicsError("environment identity shape mismatch")
    if not isinstance(identity["command"], Mapping) or set(identity["command"]) != {"command", "selection", "flags"}:
        raise EconomicsError("command identity shape mismatch")
    _text(identity["command"]["command"], "exact command")
    for key in ("expected_new_evidence", "changed_boundary"):
        if not isinstance(proposal[key], str):
            raise EconomicsError("evidence/boundary must be a named string")
    reports = spec_artifacts.reports_root_for_spec_path(spec_file)
    ids = _lineage(spec_file)
    history = lineage_history(spec_file)
    receipts: dict[str, dict[str, Any]] = {}
    for row in [r for prior in history for r in prior["receipts"]] + list(context.get("receipts", [])):
        validated = _receipt(row)
        evidence_path = root / validated["evidence"]["path"]
        if (evidence_path.is_symlink() or not evidence_path.is_file()
                or not evidence_path.resolve().is_relative_to(root)
                or hashlib.sha256(evidence_path.read_bytes()).hexdigest() != validated["evidence"]["sha256"]):
            raise EconomicsError("original receipt missing or changed; preserve history")
        source = validated["source"]
        if source == {"kind": "native"}:
            observed = import_native_receipt(root, validated["evidence"]["path"], run_id=validated["run_id"])
        elif isinstance(source, Mapping) and source.get("kind") == "timing" and set(source) == {"kind", "stage"}:
            observed = import_timing_receipt(root, validated["evidence"]["path"], run_id=validated["run_id"], stage=source["stage"])
        else:
            raise EconomicsError("unsupported measurement source")
        if observed != validated:
            raise EconomicsError("fabricated measurement or receipt identity differs from original observation")
        key = validated["receipt_id"]
        if key in receipts and receipts[key] != validated:
            raise EconomicsError("receipt identity conflict; history cannot reset")
        receipts[key] = validated
    totals = _cumulative(list(receipts.values()))
    reuse = supported_reuse(context, identity, now=now)
    lineage_state, lineage_reasons = _reconcile_lineage(root, spec_file, history, context, proposal, policy, now)
    reasons = list(lineage_reasons)
    owner_control = next((row['owner_control'] for row in reversed(history) if row.get('owner_control')), None)
    if owner_control:
        reasons.append('owner_' + owner_control['kind'])
    latest_signal = next((row.get('owner_signal') for row in reversed(history) if row.get('owner_signal')), '')
    incoming_signal = context.get('owner_signal')
    # An old parent context cannot roll a newer durable concern back. A genuinely
    # new source event has a fresh identity even when its wording is unchanged.
    known_signal = any(row.get('owner_signal') == incoming_signal for row in history)
    signal = latest_signal if latest_signal and known_signal and incoming_signal != latest_signal else incoming_signal or latest_signal
    if isinstance(signal, Mapping):
        if set(signal) != {'event_id', 'statement'}:
            raise EconomicsError('owner concern requires original event ID and statement')
        _text(signal['event_id'], 'owner concern event ID')
        _text(signal['statement'], 'owner concern statement')
    elif not isinstance(signal, str):
        raise EconomicsError("owner signal must be named")
    if signal:
        reasons.append("owner_signal")
    repeated = any(r["proposal"]["action"] == proposal["action"] and r["proposal"]["identity"] == identity
                   and (r["run_id"] != run_id or r["proposal"]["action_id"] != proposal["action_id"]) for r in history)
    if (repeated or reuse["eligible"]) and not proposal["expected_new_evidence"].strip() and not proposal["changed_boundary"].strip():
        reasons.append("no_new_evidence")
    native = totals["native_seconds"]["known_subtotal"]
    count = totals["invocations"]["known_subtotal"]
    if "soft_duration_seconds" in policy and native is not None and native >= policy["soft_duration_seconds"]:
        reasons.append("soft_duration")
    if "soft_invocations" in policy and count is not None and count >= policy["soft_invocations"]:
        reasons.append("soft_invocations")
    if "soft_spend" in policy:
        limit = policy["soft_spend"]
        amount = totals["spend"].get(limit["currency"], {}).get("known_subtotal")
        if amount is not None and amount >= limit["amount"]:
            reasons.append("soft_spend")
    # A cost concern belongs to the lineage, not the latest run/command. No
    # automatic action can erase it by omitting yesterday's owner signal.
    sticky = {reason for old in history if old.get("recommendation") == "review_needed"
              for reason in old.get("reason_codes", []) if reason not in {"owner_hold", "owner_stop", "no_new_evidence", "evidence_gap", "baseline_purpose_missing", "plan_missing", "unplanned_command", "evidence_method_mismatch", "plan_obligations_missing", "required_reads_changed", "missing_owner_authority"}}
    launch = context.get('launch') or {}
    launch_key = _digest({'identity': identity,
        'boundary': context.get('_boundary', 'execution'),
        'role': launch.get('role'), 'obligations': sorted(launch.get('obligations', []))})
    if any(old.get('automatic_launch_consumed') == launch_key for old in history):
        reasons.append('no_new_evidence')
    reasons = sorted(set(reasons) | sticky)
    decision = {"schema_version": SCHEMA, "spec_id": ids[0], "run_id": run_id, "lineage": ids,
                "proposal": proposal, "policy": policy, "owner_signal": signal,
                "receipts": sorted(receipts.values(), key=lambda r: r["receipt_id"]),
                "cumulative": totals, "reuse": reuse, "reason_codes": reasons,
                "recommendation": "review_needed" if reasons else "continue",
                "unmet_obligations": proposal["obligations"], "marks_done": False}
    if lineage_state is not None:
        decision["task_lineage"] = lineage_state
    if controller is not None:
        if set(controller) != {"packet_id", "issuance_id"}:
            raise EconomicsError("controller binding requires packet and issuance")
        for value in controller.values():
            _text(value, "controller binding")
        decision["controller"] = dict(controller)
    if reasons and lineage_state is not None:
        concern_signal = signal or next((row.get('owner_signal') for row in reversed(history) if row.get('owner_signal')), '')
        decision['concern_id'] = _digest({'lineage': ids[-1], 'reasons': reasons, 'owner_event': concern_signal})
    # The recommendation is independent of disposition, and stable on identical replay.
    prior = next((old for old in reversed(history) if "disposition" not in old
                  and {k: v for k, v in old.items() if k not in {"record_digest", "run_id", "lineage_sequence"}} ==
                      {k: v for k, v in decision.items() if k != "run_id"}), None)
    if prior is not None:
        decision["run_id"] = prior["run_id"]
    _seal_record(decision, history)
    def persist(record: dict[str, Any], artifact_type: str) -> dict[str, str]:
        digest = record["record_digest"]
        matches = [r for r in history if r["record_digest"] == digest]
        filename = f"verification-economics-{digest}.json"
        path = spec_artifacts.artifacts_dir(reports, ids[0]) / filename
        if not matches and not path.exists():
            spec_artifacts.write_artifact(reports, ids[0], type=artifact_type, actor="parent",
                                         summary=f"Verification economics {record.get('recommendation', 'disposition')}",
                                         content={"verification_economics": record}, filename=filename)
        if not path.is_file():
            # A parent's identical decision does not replace this spec's own durable context.
            spec_artifacts.write_artifact(reports, ids[0], type=artifact_type, actor="parent",
                                         summary="Verification economics context", content={"verification_economics": record}, filename=filename)
        return {"path": str(path.relative_to(root)), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    repeated_concern = decision.get('concern_id') and any(row.get('concern_id') == decision['concern_id'] for row in history)
    reference = persist(decision, "context" if repeated_concern else "decision")
    disposition = context.get("disposition")
    applied = None
    if disposition is not None:
        if not isinstance(disposition, Mapping) or set(disposition) != {
                "decision_digest", "kind", "authorized_by", "statement", "evidence_delta", "budget"}:
            raise EconomicsError("disposition requires exact decision, owner authority and finite budget")
        if disposition["decision_digest"] != decision["record_digest"]:
            old = next((row for row in history if row['record_digest'] == disposition['decision_digest']), None)
            # Time can advance inside one finite window. Changed inputs, command,
            # evidence, concern or scope never inherit that window.
            original_state = (old or {}).get('task_lineage') or {}
            current_state = decision.get('task_lineage') or {}
            seconds = current_state.get('task_seconds')
            prior_seconds = original_state.get('task_seconds')
            elapsed = seconds - prior_seconds if seconds is not None and prior_seconds is not None else None
            same = old is not None and original_state and current_state and all(old.get(key) == decision.get(key)
                for key in ('proposal', 'policy', 'owner_signal', 'receipts', 'reason_codes', 'controller', 'concern_id'))
            same = same and all(original_state.get(key) == current_state.get(key)
                for key in ('plan', 'evidence_references', 'evidence', 'launch', 'observed_scope', 'owner_authority', 'required_reads'))
            window = disposition.get('budget', {}).get('duration_seconds')
            if not (same and elapsed is not None and elapsed >= 0 and isinstance(window, (float, int)) and elapsed <= window):
                raise EconomicsError("stale disposition: pinned identity or cumulative history changed")
        kind = disposition["kind"]
        if kind == 'continue' and context.get('_strict') and set(reasons) & {
                'evidence_gap', 'baseline_purpose_missing', 'missing_owner_authority', 'required_reads_changed',
                'plan_missing', 'unplanned_command', 'evidence_method_mismatch', 'plan_obligations_missing'}:
            raise EconomicsError('continuation cannot manufacture an eligible evidence gap, method, planned command or authority')
        if kind not in DISPOSITIONS:
            raise EconomicsError("no disposition may skip gates or mark Done")
        actor = _text(disposition["authorized_by"], "owner authority")
        if not actor.startswith("human:"):
            raise EconomicsError("agent cost judgment cannot waive a mandatory gate")
        _text(disposition["statement"], "owner statement")
        if kind == "continue":
            delta = _text(disposition["evidence_delta"], "new evidence delta")
            if delta not in {proposal["expected_new_evidence"], proposal["changed_boundary"]}:
                raise EconomicsError("continuation must name the proposed real new evidence/boundary")
            budget = disposition["budget"]
            if not isinstance(budget, Mapping) or set(budget) != {"invocations", "duration_seconds"}:
                raise EconomicsError("continuation needs finite invocation and duration budget")
            _number(budget["invocations"], "budget invocations", positive=True, integer=True)
            _number(budget["duration_seconds"], "budget duration", positive=True)
            expected = (context.get('launch') or {}).get('expected_seconds')
            if expected is not None and expected > budget['duration_seconds']:
                raise EconomicsError('continuation duration allowance cannot cover the proposed launch')
        elif kind == "reuse" and not reuse["eligible"]:
            raise EconomicsError("reuse refused by existing API")
        if "_consume" in context and any(old.get("allowance_consumed") == _digest(disposition) for old in history):
            raise EconomicsError("continuation allowance exhausted; exact launch already consumed")
        applied = dict(disposition)
        previous = [r["disposition"] for r in history if "disposition" in r
                    and r["disposition"]["decision_digest"] == decision["record_digest"]]
        if any(old != applied for old in previous):
            raise EconomicsError("immutable disposition conflicts with retained owner choice")
    disposition_ref = None
    if applied is not None:
        retained = {**decision, "disposition": applied}
        if applied['kind'] in {'hold', 'stop'}:
            retained['owner_control'] = {'kind': applied['kind'], 'authorized_by': applied['authorized_by'],
                'statement': applied['statement'], 'decision_digest': applied['decision_digest']}
        if context.get("_consume") and applied["kind"] == "continue":
            retained["allowance_consumed"] = _digest(applied)
            retained["automatic_launch_consumed"] = launch_key
        _seal_record(retained, [*history, decision])
        disposition_ref = persist(retained, "context")
    if context.get('_consume') and applied is None and not reasons:
        consumed = {**decision, 'automatic_launch_consumed': launch_key}
        _seal_record(consumed, [*history, decision])
        persist(consumed, 'context')
    # SPEC209: advisory emission follows required immutable receipt persistence.
    # Never add observation fields to the digest-bound economics decision.
    try:
        from loop_events import observe_delivery_boundary
        observe_delivery_boundary(reports.parent, ids[0], run_id=run_id,
            action_id=proposal['action_id'], eligibility=reuse['eligible'],
            disposition='abandoned' if applied and applied['kind'] in {'recommend_replacement', 'propose_amendment'} else
                'offered' if reuse['eligible'] else 'not_offered',
            source_receipt_digest=reuse.get('record_digest'),
            demand_receipt_digest=decision['record_digest'], reason_code=reuse.get('reason'))
    except Exception:
        pass
    status = applied["kind"] if applied else decision["recommendation"]
    if applied and applied["kind"] == "continue" and set(reasons) & {"evidence_gap", "baseline_purpose_missing", "missing_owner_authority", "required_reads_changed", "plan_missing", "unplanned_command", "evidence_method_mismatch", "plan_obligations_missing"}:
        status = "review_needed"  # authority cannot invent an unresolved obligation
    return {"schema_version": SCHEMA, "status": status, "launch_allowed": status == "continue",
            "decision_digest": decision["record_digest"], "concern_id": decision.get("concern_id"), "decision": reference, "disposition": disposition_ref,
            "reason_codes": reasons, "unmet_obligations": proposal["obligations"],
            "cumulative": totals, "reuse": reuse, "marks_done": False}


def _union_seconds(intervals: list[Mapping[str, Any]]) -> float | None:
    if not intervals or any(row.get('start') is None or row.get('end') is None or
                            row['end'] < row['start'] for row in intervals):
        return None
    end = None
    total = 0.0
    for row in sorted(intervals, key=lambda item: item['start']):
        start, stop = row['start'], row['end']
        total += max(0, stop - max(start, end if end is not None else start))
        end = max(stop, end if end is not None else stop)
    return total


def _retained_json(root: Path, reference: Mapping[str, Any]) -> Mapping[str, Any]:
    relative = Path(_text(reference.get('path'), 'original evidence path'))
    path = root / relative
    if (relative.is_absolute() or '..' in relative.parts or path.is_symlink()
            or not path.is_file() or not path.resolve().is_relative_to(root.resolve())
            or hashlib.sha256(path.read_bytes()).hexdigest() != reference.get('sha256')):
        raise EconomicsError('original evidence missing or changed')
    value = json.loads(path.read_text())
    if not isinstance(value, Mapping):
        raise EconomicsError('original evidence must be an object')
    return value


def _indexed_payload(root: Path, reference: Mapping[str, Any], field: str, *, human: bool = False) -> Mapping[str, Any]:
    """Read the existing indexed artifact, never a caller-created authority envelope."""
    original = _retained_json(root, reference)
    parts = Path(reference['path']).parts
    if len(parts) < 4 or parts[-2] != 'artifacts':
        raise EconomicsError('authority/read provenance requires an indexed original artifact')
    spec_id = parts[-3]
    reports = root.joinpath(*parts[:-3])
    try:
        indexed = spec_artifacts.read_indexed_artifact(reports, spec_id, 'artifacts/' + parts[-1])
        payload = json.loads(indexed['content'])
    except (ValueError, OSError, spec_artifacts.ArtifactError) as error:
        raise EconomicsError('indexed original authority/read record unavailable') from error
    if payload != original or payload.get('spec_id') != spec_id or payload.get('type') not in {'decision', 'context'}:
        raise EconomicsError('original authority/read index binding mismatch')
    if human and not str(payload.get('actor', '')).startswith('human:'):
        raise EconomicsError('original owner instruction must retain its human actor')
    value = payload.get(field)
    if not isinstance(value, Mapping):
        raise EconomicsError('original indexed artifact lacks ' + field)
    if human and value.get('authorized_by') != payload.get('actor'):
        raise EconomicsError('original authority actor does not match indexed human actor')
    return value


def indexed_owner_authority(root: Path, reference: Mapping[str, Any]) -> Mapping[str, Any]:
    """Shared original instruction reader for owner/evidence-method consumers."""
    return _indexed_payload(Path(root), reference, 'owner_authority', human=True)


def authority_eligibility(root: Path, reference: Mapping[str, Any], request: Mapping[str, Any]) -> dict[str, Any]:
    """An original instruction covers only its explicitly named action and scope.

    Completed authorized observations need no second approval to retain evidence.
    A generic completion request cannot manufacture a suite or release waiver.
    """
    original = _indexed_payload(Path(root), reference, 'owner_authority', human=True)
    fields = ('action', 'candidate', 'locale', 'behavior', 'scope') + tuple(key for key in ('decision_digest', 'concern_id', 'budget') if key in request)
    missing = [key for key in fields if not request.get(key) or original.get(key) != request[key]]
    if not str(original.get('authorized_by', '')).startswith('human:') or not original.get('instruction'):
        missing.append('original_owner_instruction')
    return {'eligible': not missing, 'missing_authority': missing,
            'approval_requests': 0 if not missing else 1, 'waivers': []}


def required_read_eligibility(root: Path, reference: Mapping[str, Any], inputs: Mapping[str, str]) -> dict[str, Any]:
    original = _indexed_payload(Path(root), reference, 'required_read')
    changed = list(set(original.get('inputs', {})) - set(inputs))
    for key, digest in inputs.items():
        relative = Path(key)
        current = Path(root) / relative
        if (relative.is_absolute() or '..' in relative.parts or current.is_symlink()
            or not current.is_file() or hashlib.sha256(current.read_bytes()).hexdigest() != digest
            or original.get('inputs', {}).get(key) != digest):
            changed.append(key)
    changed.sort()
    return {'eligible': not changed, 'required_reads': changed}


def _evidence_eligibility(root: Path, spec_file: Path, evidence: list[Any], proposal: Mapping[str, Any], bindings: list[dict[str, Any]]) -> dict[str, Any]:
    eligible, refused = {}, []
    for reference in evidence:
        original = _retained_json(root, reference)
        obligations = original.get('obligations', [])
        if not obligations or not set(obligations).issubset(_obligation_ids(spec_file)):
            raise EconomicsError('evidence must map real obligations')
        valid = original.get('contract_digest') == contract_digest(spec_file)
        inputs = original.get('inputs')
        if not isinstance(inputs, Mapping) or not inputs:
            raise EconomicsError('evidence requires explicit relevant input bindings')
        input_root = original.get('input_root', 'kit')
        if input_root not in {'kit', 'project'}:
            raise EconomicsError('evidence input root must be kit or project')
        kit_root = spec_file.parent.parent
        production_root = kit_root.parent if kit_root.name in {'canonical', '.nightshift'} else kit_root
        selected_root = production_root if input_root == 'project' else root
        for relative, digest in inputs.items():
            path = selected_root / relative
            valid = valid and not Path(relative).is_absolute() and '..' not in Path(relative).parts
            valid = valid and path.is_file() and not path.is_symlink() and hashlib.sha256(path.read_bytes()).hexdigest() == digest
        kind = original.get('kind')
        if kind == 'manual':
            binding = {key: original.get(key) for key in ('action', 'candidate', 'locale', 'behavior', 'scope')}
            authority = original.get('authority')
            if not isinstance(authority, Mapping) or not authority_eligibility(root, authority, binding)['eligible']:
                valid = False
            if original.get('completed') is not True or original.get('outcome') != 'pass':
                valid = False
        elif kind == 'candidate_suite':
            # A caller's pass statement is never a native proof. Delegate suite
            # identity, completeness, freshness and eligibility to the ledger.
            current = {'inputs_digest': proposal['identity']['source'], **proposal['identity']['environment'],
                       **proposal['identity']['command']}
            from nightshift_verification.native_context import reuse_decision
            valid = valid and reuse_decision(original.get('record'), current, now=datetime.now(timezone.utc))['reuse']
        else:
            raise EconomicsError('unsupported evidence boundary')
        for obligation in obligations:
            matching = [item for item in bindings if item['id'] == obligation and item['method'] == kind
                        and (not item.get('locale') or item['locale'] == original.get('locale'))
                        and (not item.get('behavior') or item['behavior'] == original.get('behavior'))]
            for item in matching:
                eligible.update({item['key']: kind}) if valid else refused.append(item['key'])
    return {'eligible': eligible, 'ineligible': sorted(set(refused))}


def _reconcile_lineage(root: Path, spec_file: Path, history: list[dict[str, Any]], context: Mapping[str, Any],
                       proposal: Mapping[str, Any], policy: Mapping[str, Any], now: datetime) -> tuple[Any, list[str]]:
    previous = [row['task_lineage'] for row in history if row.get('task_lineage')]
    if not previous and not any(key in context for key in ('plan', 'boundary', 'launch')):
        return None, []
    complete_prior = next((old for old in reversed(previous) if old.get('plan_complete', True)), None)
    plan = complete_prior['plan'] if complete_prior else context.get('plan')
    plan_complete = plan is not None
    if plan is None:
        plan = {'scope': [], 'obligations': _obligation_ids(spec_file), 'commands': [], 'allowances': {}}
    if not isinstance(plan, Mapping) or set(plan) != {'scope', 'obligations', 'commands', 'allowances'}:
        raise EconomicsError('plan requires original scope, obligations, commands and allowances')
    original_plan = previous[0].get('original_plan', previous[0]['plan']) if previous else plan
    amendment = context.get('plan_amendment')
    if complete_prior and context.get('plan', plan) != plan:
        amended = context['plan']
        if not isinstance(amendment, Mapping):
            raise EconomicsError('original task plan is immutable; amendment authority required')
        authority = indexed_owner_authority(root, amendment)
        if (authority.get('action') != 'evidence_method_amendment'
            or authority.get('candidate_source') != proposal['identity']['source']
            or authority.get('original_plan_digest') != _digest(plan)
            or authority.get('accepted_plan') != amended or not authority.get('instruction')):
            raise EconomicsError('plan amendment does not bind original plan, candidate and exact accepted method')
        plan = amended
        plan_complete = True
    bindings = []
    for item in plan['obligations']:
        if isinstance(item, str):
            descriptor = {'id': item, 'method': 'unspecified', 'locale': '', 'behavior': '', 'key': item}
        elif isinstance(item, Mapping) and set(item) == {'id', 'method', 'locale', 'behavior'}:
            descriptor = dict(item)
            if item['method'] not in {'manual', 'candidate_suite', 'focused_check', 'implementation', 'comparison'}:
                raise EconomicsError('unsupported commissioned evidence method')
            if item['method'] == 'manual' and (not item['locale'] or not item['behavior']):
                raise EconomicsError('manual obligation must name locale and behavior')
            descriptor['key'] = '@'.join(item[key] for key in ('id', 'method', 'locale', 'behavior'))
        else:
            raise EconomicsError('obligation requires ID and commissioned method/locale/behavior')
        if descriptor['id'] not in _obligation_ids(spec_file):
            raise EconomicsError('plan names unknown obligations')
        bindings.append(descriptor)
    if len({item['key'] for item in bindings}) != len(bindings):
        raise EconomicsError('duplicate obligation binding')
    reasons = ['plan_missing'] if context.get('_strict') and not plan_complete else []
    if context.get('_strict') and set(_obligation_ids(spec_file)) - {item['id'] for item in bindings}:
        reasons.append('plan_obligations_missing')
    import subprocess
    import fnmatch
    original_revision = previous[0].get('original_revision') if previous else None
    if original_revision is None:
        observed = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=root, capture_output=True, text=True)
        original_revision = observed.stdout.strip() if observed.returncode == 0 else None
    observed_scope = None
    if original_revision:
        kit_root = spec_file.parent.parent
        project_root = kit_root.parent if kit_root.name in {'canonical', '.nightshift'} else kit_root
        observed_scope = observed_production_changes(project_root, kit_root, spec_file, original_revision)
        if any(not any(fnmatch.fnmatchcase(path, pattern) for pattern in plan['scope']) for path in observed_scope):
            reasons.append('scope_growth')
    intervals = {row['id']: row for old in previous for row in old['intervals']}
    boundary = context.get('boundary')
    if boundary:
        if not isinstance(boundary, Mapping):
            raise EconomicsError('boundary must be an object')
        if boundary.get('scope') is not None and any(not any(fnmatch.fnmatchcase(path, pattern) for pattern in plan['scope']) for path in boundary['scope']):
            reasons.append('scope_growth')
        interval = boundary.get('interval')
        if interval is not None:
            if set(interval) != {'id', 'stage', 'start', 'end'} or interval['stage'] not in {'implementation', 'native', 'preparation', 'human_queue_wait'}:
                raise EconomicsError('interval requires stable ID, stage, start and end')
            _text(interval['id'], 'interval ID')
            for key in ('start', 'end'):
                if interval[key] is not None:
                    _number(interval[key], 'clock')
            if interval['id'] in intervals and intervals[interval['id']] != interval:
                raise EconomicsError('interval identity conflict')
            intervals[interval['id']] = dict(interval)
    rows = sorted(intervals.values(), key=lambda row: row['id'])
    task = _union_seconds(rows)
    stages = {stage: _union_seconds([row for row in rows if row['stage'] == stage])
              for stage in ('implementation', 'native', 'preparation', 'human_queue_wait')}
    allowance = plan['allowances'].get('task_seconds', policy.get('task_seconds'))
    if allowance is not None:
        _number(allowance, 'task allowance', positive=True)
        if task is not None and task >= allowance:
            reasons.append('task_allowance')
    stage_allowances = plan['allowances'].get('stage_seconds', policy.get('stage_seconds', {}))
    for stage, limit in stage_allowances.items():
        _number(limit, 'stage allowance', positive=True)
        if stages.get(stage) is not None and stages[stage] >= limit:
            reasons.append('stage_allowance')
    commands = []
    for command in plan['commands']:
        if set(command) not in ({'command', 'required', 'duration_seconds', 'provenance'}, {'command', 'required', 'duration_seconds', 'provenance', 'role', 'obligations', 'comparison'}):
            raise EconomicsError('planned command requires cost and provenance')
        if command['provenance'] not in {'measured', 'estimated', 'unknown'}:
            raise EconomicsError('duration provenance must be measured, estimated or unknown')
        duration = command['duration_seconds']
        if command['provenance'] == 'unknown':
            if duration is not None:
                raise EconomicsError('unknown cost cannot become a numeric default')
        else:
            _number(duration, 'planned duration')
        commands.append(dict(command))
    required = [row['duration_seconds'] for row in commands if row['required']]
    required_cost = sum(required) if required and all(value is not None for value in required) else None
    known_required = [value for value in required if value is not None]
    known_required_cost = sum(known_required) if known_required else None
    required_provenance = {kind: (sum(values) if values else None)
        for kind in ('measured', 'estimated')
        for values in [[row['duration_seconds'] for row in commands if row['required'] and row['provenance'] == kind]]}
    required_provenance['unknown_commands'] = sum(1 for row in commands if row['required'] and row['provenance'] == 'unknown')
    if allowance is not None and known_required_cost is not None and known_required_cost > allowance:
        reasons.append('required_verification_exceeds_allowance')
    actions = {(row['proposal']['action'], row['proposal']['action_id']) for row in history}
    retry = plan['allowances'].get('retry_allowance', policy.get('retry_allowance'))
    if retry is not None:
        _number(retry, 'retry allowance', positive=True, integer=True)
        if len(actions) >= retry and (proposal['action'], proposal['action_id']) not in actions:
            reasons.append('retry_allowance')
    references = {_digest(ref): ref for old in previous for ref in old.get('evidence_references', [])}
    references.update({_digest(ref): ref for ref in context.get('evidence', [])})
    eligibility = _evidence_eligibility(root, spec_file, list(references.values()), proposal, bindings)
    owner_authority = None
    if context.get('owner_authority'):
        authority = context['owner_authority']
        owner_authority = authority_eligibility(root, authority['reference'], authority['request'])
        if not owner_authority['eligible']:
            reasons.append('missing_owner_authority')
    reads = None
    if context.get('required_reads'):
        declaration = context['required_reads']
        reads = required_read_eligibility(root, declaration['reference'], declaration['inputs'])
        if not reads['eligible']:
            reasons.append('required_reads_changed')
    unresolved = sorted({item['key'] for item in bindings} - set(eligibility['eligible']))
    launch = context.get('launch')
    if launch is not None:
        if not isinstance(launch, Mapping) or set(launch) != {'obligations', 'new_information', 'evidence_insufficiency', 'role', 'comparison_purpose', 'expected_seconds'}:
            raise EconomicsError('launch requires structured current gap, information, role and cost')
        gap = launch['obligations']
        if context.get('_strict'):
            command_policy = proposal['identity']['environment']['env'].get('shell_command_policy', 'byte_exact')
            def command_matches(value):
                return isinstance(value, str) and (value == proposal['identity']['command']['command'] or
                    command_policy == 'simple_argv' and canonical_command(value, environment={}) == proposal['identity']['command']['command'])
            planned = [row for row in commands if command_matches(row['command'])
                       and row.get('role') == launch['role'] and set(row.get('obligations', [])) == set(gap)]
            if not planned:
                reasons.append('unplanned_command')
            methods = {'candidate': {'candidate_suite'}, 'baseline': {'comparison'},
                       'focused': {'focused_check'}, 'implementation': {'implementation'}}
            selected_bindings = [row for row in bindings if row['key'] in gap]
            if len(selected_bindings) != len(gap) or any(row['method'] not in methods.get(launch['role'], set()) for row in selected_bindings):
                reasons.append('evidence_method_mismatch')
            if launch['role'] == 'baseline' and planned:
                comparison = planned[0].get('comparison')
                if not isinstance(comparison, Mapping) or set(comparison) != {'kind', 'obligation', 'evidence'} or comparison['kind'] != launch['comparison_purpose'] or comparison['obligation'] not in gap:
                    reasons.append('baseline_purpose_missing')
                elif comparison['kind'] == 'failure_attribution':
                    reference = comparison['evidence']
                    if isinstance(reference, str):
                        reference = context.get('comparison_evidence', {}).get(reference)
                    valid = isinstance(reference, Mapping) and set(reference) == {'process', 'raw'}
                    proof = _retained_json(root, reference['process']) if valid else {}
                    native = proof.get('retained_native', proof)
                    raw = reference['raw'] if valid else {}
                    raw_path = root / str(raw.get('path', ''))
                    import shlex
                    observed_command = native.get('command')
                    if isinstance(observed_command, list):
                        observed_command = observed_command[2] if len(observed_command) == 3 and observed_command[:2] in (['bash', '-c'], ['sh', '-c']) else shlex.join(observed_command)
                    if (not valid or Path(str(raw.get('path', ''))).is_absolute() or '..' in Path(str(raw.get('path', ''))).parts
                        or raw_path.is_symlink() or not raw_path.is_file()
                        or hashlib.sha256(raw_path.read_bytes()).hexdigest() != raw.get('sha256')
                        or raw.get('sha256') != native.get('raw_sha256')
                        or native.get('kind') != 'native' or native.get('native_exit_code') in (None, 0)
                        or native.get('launch_denied') is True or native.get('arm') not in {'head', 'candidate'}
                        or not command_matches(observed_command)
                        or native.get('candidate_source') != proposal['identity']['source']):
                        reasons.append('baseline_purpose_missing')
                else:
                    proof = _indexed_payload(root, comparison['evidence'], 'comparative_obligation')
                    if (proof.get('obligation') != comparison['obligation'] or proof.get('kind') != comparison['kind']
                        or proof.get('candidate_source') != proposal['identity']['source'] or proof.get('status') != 'unresolved'
                        or not proof.get('experiment')):
                        reasons.append('baseline_purpose_missing')
        # A typed plan makes EN, PL, manual behavior and candidate suite separate
        # obligations even when they map to the same AC. IDs alone cannot erase
        # one method by supplying proof from another observation boundary.
        if (not gap or not set(gap).issubset(unresolved) or not launch['new_information']
                or not launch['evidence_insufficiency']):
            reasons.append('evidence_gap')
        if launch['role'] not in {'candidate', 'baseline', 'focused', 'implementation'}:
            raise EconomicsError('unknown launch role')
        if launch['role'] == 'baseline' and launch['comparison_purpose'] not in {
                'failure_attribution', 'unproved_baseline_failure', 'unresolved_comparative_experiment'}:
            reasons.append('baseline_purpose_missing')
        if launch['expected_seconds'] is not None:
            _number(launch['expected_seconds'], 'expected cost')
    return {'plan': dict(plan), 'original_plan': original_plan, 'plan_amendment': amendment, 'plan_complete': plan_complete, 'original_revision': original_revision, 'observed_scope': observed_scope, 'intervals': rows, 'task_seconds': task, 'stages': stages,
            'required_verification_seconds': required_cost, 'required_verification_known_seconds': known_required_cost,
            'required_verification_provenance': required_provenance, 'evidence': eligibility,
            'evidence_references': list(references.values()), 'owner_authority': None, 'required_reads': reads,
            'obligation_bindings': bindings, 'unresolved_obligations': unresolved, 'launch': launch}, reasons


def admit_launch(root: Path, spec_file: Path, *, run_id: str, proposal: Mapping[str, Any],
                 context: Mapping[str, Any] | None = None, policy: Mapping[str, Any] | None = None,
                 now: datetime | None = None, phase: str = 'sample', controller: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Actual launch consumer. Preparation never reserves authority for a later sample."""
    selected = dict(policy) if policy is not None else load_policy(Path(root))
    if not selected.get('enabled', False):
        return {'status': 'disabled', 'launch_allowed': True, 'coverage': 'unprotected_opt_out', 'marks_done': False}
    context = dict(context or {})
    context.pop('intent', None)
    if 'launch' not in context:
        # Missing gap is retained as a hold, not replaced by justification prose.
        context['launch'] = {'obligations': [], 'new_information': '', 'evidence_insufficiency': '',
                             'role': 'focused', 'comparison_purpose': '', 'expected_seconds': None}
    claims = context.get('oracle_claims', [])
    if claims:
        from ac_review import validate_oracle_claims
        errors = validate_oracle_claims(spec_file, claims, context.get('oracle_reviews', []))
        if errors:
            raise EconomicsError('oracle review: ' + '; '.join(errors))
    if context.get('disposition', {}).get('kind') == 'continue':
        preview = {key: value for key, value in context.items() if key not in {'disposition', 'owner_authority'}}
        preview.update(_strict=True, _consume=False,
            _boundary='preparation' if phase == 'prepare' or (phase == 'review' and proposal['action'] == 'prepare_dispatch') else 'execution')
        current = checkpoint(root, spec_file, run_id=run_id, proposal=proposal, context=preview,
            policy=selected, now=now, controller=controller)
        if any(row.get('allowance_consumed') == _digest(context['disposition']) for row in lineage_history(spec_file)):
            raise EconomicsError('continuation allowance exhausted; exact launch already consumed')
        authority = context.get('owner_authority')
        if not isinstance(authority, Mapping):
            raise EconomicsError('actual continuation requires indexed original owner authority')
        request = authority.get('request', {})
        expected = {'action': proposal['action'], 'candidate': proposal['identity']['source'],
                    'locale': 'verification', 'behavior': proposal['identity']['command']['command'],
                    'decision_digest': context['disposition']['decision_digest'],
                    'budget': context['disposition']['budget']}
        current_record = json.loads((Path(root) / current['decision']['path']).read_text())['verification_economics']
        expected['scope'] = current_record['task_lineage']['plan']['scope']
        if current.get('concern_id') is not None and request.get('concern_id') != current['concern_id']:
            raise EconomicsError('stale owner concern authority')
        if any(request.get(key) != value for key, value in expected.items()) or not request.get('scope'):
            raise EconomicsError('owner authority does not cover exact current launch and concern')
        original_authority = indexed_owner_authority(Path(root), authority['reference'])
        if original_authority.get('authorized_by') != context['disposition']['authorized_by']:
            raise EconomicsError('wrong owner authority for exact continuation')
        if not authority_eligibility(Path(root), authority['reference'], request)['eligible']:
            raise EconomicsError('indexed original owner authority does not cover continuation')
    context['_strict'] = True
    context['_boundary'] = 'preparation' if phase == 'prepare' or (phase == 'review' and proposal['action'] == 'prepare_dispatch') else 'execution'
    context['_consume'] = phase in {'sample', 'prepare'}
    result = checkpoint(root, spec_file, run_id=run_id, proposal=proposal, context=context,
                        policy=selected, now=now, controller=controller)
    if set(result['reason_codes']) & {'evidence_gap', 'baseline_purpose_missing', 'missing_owner_authority', 'required_reads_changed', 'plan_missing', 'unplanned_command', 'evidence_method_mismatch', 'plan_obligations_missing'}:
        result.update(status='review_needed', launch_allowed=False)
    return result


def checkpoint(root: Path, spec_file: Path, **kwargs: Any) -> dict[str, Any]:
    """Serialize economics reconciliation/publication under the existing parent record.

    The lock contains no state and is shared by recovery and descendant spec IDs.
    """
    import fcntl
    selected = kwargs.get('policy')
    selected = dict(selected) if selected is not None else load_policy(Path(root))
    if not selected.get('enabled', False):
        return _checkpoint_unlocked(root, spec_file, **kwargs)
    ids = _lineage(Path(spec_file))
    reports = spec_artifacts.reports_root_for_spec_path(Path(spec_file))
    reports.mkdir(parents=True, exist_ok=True)
    lock = reports / ('.verification-economics-' + ids[-1] + '.lock')
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        return _checkpoint_unlocked(root, spec_file, **kwargs)
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def observed_production_changes(repository: Path, kit_root: Path, spec_file: Path, revision: str) -> list[str]:
    """Use existing scope-owner metadata rules, including untracked production."""
    import subprocess
    import scope_guard
    result = subprocess.run(['git', 'diff', '--name-only', revision, '--'], cwd=repository, capture_output=True, text=True)
    untracked = subprocess.run(['git', 'ls-files', '--others', '--exclude-standard'], cwd=repository, capture_output=True, text=True)
    if result.returncode or untracked.returncode:
        raise EconomicsError('current production scope observation unavailable')
    paths = set(result.stdout.splitlines()) | set(untracked.stdout.splitlines())
    owner_kit = spec_file.parent.parent.resolve()
    owner_project = owner_kit.parent if owner_kit.name in {'canonical', '.nightshift'} else owner_kit
    relative_spec = spec_file.resolve().relative_to(owner_project).as_posix()
    observed_kit = repository / owner_kit.relative_to(owner_project)
    scope = scope_guard.resolve_scope(spec_file.read_text())
    return sorted(path for path in paths if path and scope_guard.classify_write(path, scope,
        repository, observed_kit, relative_spec).reason not in {'implicit_kit_path', 'spec_self', 'heartbeat'})
