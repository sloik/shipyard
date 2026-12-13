#!/usr/bin/env python3
"""Parent-owned drive-to-done state machine for blocked Nightshift specs.

The module records evidence outcomes and produces bounded worker briefs.  It does
not launch workers, change lifecycle state, commit, or merge; those effects remain
with the kickoff parent and the ordinary fresh-main evidence/verifier gates.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Mapping

import yaml
from ac_review import validate as validate_ac_review
from loop_events import open_run_log
from unblock_spec import AC_REVIEW_ELIGIBILITY, RETRY_CLOSED, _attempts_dir, _install_root, finalize, inspect_packet, prepare


class LadderError(ValueError):
    """Invalid drive-to-done request or evidence result."""


RUNG_PLAN = (
    {"rung": 1, "name": "bounded repair", "effect": "run the default unblock flow"},
    {"rung": 2, "name": "work-to-done", "effect": "dispatch one evidence-only implementer"},
    {"rung": 3, "name": "coverage / runtime-capture", "effect": "annotate per-AC evidence without changing AC text"},
    {"rung": 4, "name": "AC review", "effect": "request SPEC-260 review when available"},
    {"rung": 5, "name": "authorize", "effect": "stop and ask the user to authorize"},
)
ESCALATING_OUTCOMES = frozenset({"failed", "skipped", "unavailable"})
RESULT_OUTCOMES = ESCALATING_OUTCOMES | {"passed", "awaiting_evidence"}


def _start_rung(from_rung: int | None) -> int:
    if from_rung is None:
        return 1
    if from_rung not in {2, 3, 4}:
        raise LadderError("--from-rung must be 2 through 4")
    return from_rung


def _reviewer_available(root: Path) -> bool:
    return (
        Path(__file__).with_name("ac_review.py").is_file()
        and (root / ".claude" / "agents" / "nightshift-ac-reviewer.md").is_file()
    )


def _max_loosened(root: Path) -> int:
    """Read the optional reviewer cap; malformed config remains conservative."""
    try:
        data: dict[str, Any] = {}
        for document in yaml.safe_load_all((root / "config.yaml").read_text(encoding="utf-8")):
            if isinstance(document, dict):
                data.update(document)
        value = data.get("unblock", {}).get("ac_review", {}).get("max_loosened_per_pass", 2)
        return value if isinstance(value, int) and value >= 0 else 2
    except (OSError, yaml.YAMLError, AttributeError):
        return 2


def plan_ladder(spec_file: Path, project_root: Path, run_id: str, *,
                from_rung: int | None = None, dry_run: bool = False,
                retry_override: bool = False) -> dict[str, Any]:
    """Inspect admission first; only an admitted non-preview call issues a packet."""
    start = _start_rung(from_rung)
    packet = inspect_packet(spec_file, project_root, run_id,
                            retry_override=retry_override, allow_escalation=True)
    if not packet["admitted"]:
        authority_needed = packet["reason"] == RETRY_CLOSED
        return {"mode": "authorization-required" if authority_needed else "ineligible",
                "run_id": run_id, "spec_id": packet.get("spec_id", ""),
                "from_rung": start, "admission": packet, "plan": [],
                "terminal_state": "blocked", "human_action_needed": authority_needed,
                "rungs": [], "next_action":
                "parent must obtain human retry_override and use a new run identity" if authority_needed else packet["reason"]}
    if not dry_run:
        packet = prepare(spec_file, project_root, run_id, retry_override=retry_override, allow_escalation=True)
    if packet.get("finalize_only"):
        return {"mode": "finalize-only", "run_id": run_id, "spec_id": packet["spec_id"],
                "from_rung": None, "admission": packet, "plan": []}
    return {"mode": "drive to done", "run_id": run_id, "spec_id": packet["spec_id"],
            "from_rung": start, "admission": packet,
            "plan": [dict(item) for item in RUNG_PLAN if item["rung"] >= start]}


def build_worker_brief(packet: Mapping[str, Any], *, rung: int) -> str:
    """Build a bounded evidence-only brief; it confers no parent authority."""
    if rung not in {1, 2, 3, 4}:
        raise LadderError("worker briefs are available only for rungs 1 through 4")
    evidence = ", ".join(item["path"] for item in packet.get("evidence", []))
    guardrails = "\n".join(f"- {item}" for item in packet["guardrails"])
    rung_instruction = {
        1: "Perform only the bounded unblock repair.",
        2: (
            "Work the spec toward done. Subagents are permitted within this bounded rung. "
            "Resilience ladder: capability probe -> smallest safe repair -> post-repair "
            "probe -> one fresh-worker or transport-rebind probe."
        ),
        3: (
            "Assess every AC for cited covered-by or runtime-captured evidence; do not "
            "change acceptance-criterion text."
        ),
        4: "Return only the independent SPEC-260 AC-review verdict and its evidence.",
    }[rung]
    return (
        f"Drive to done rung {rung} for {packet['spec_id']}.\n"
        f"Bounded task: {packet['bounded_task']}\n"
        f"Rung instruction: {rung_instruction}\n"
        f"Pinned evidence: {evidence}\n"
        f"Prior attempts: {json.dumps(packet['prior_attempts'], sort_keys=True)}\n"
        f"Guardrails:\n{guardrails}\n"
        "The worker must not change lifecycle state or merge; it returns only "
        "intervention and verification evidence.\n"
        f"Verification gate: {packet['verification_gate']}\n"
    )


def _refs(packet: Mapping[str, Any], result: Mapping[str, Any]) -> list[str]:
    refs = result.get("evidence_refs")
    if refs is None:
        refs = [item["path"] for item in packet.get("evidence", [])]
    if not isinstance(refs, list) or not all(isinstance(item, str) for item in refs):
        raise LadderError("evidence_refs must be a list of project-relative paths")
    for ref in refs:
        path = Path(ref)
        if path.is_absolute() or ".." in path.parts:
            raise LadderError("evidence_refs must be project-relative")
    return refs


def _emit(root: Path, packet: Mapping[str, Any], rung: int, outcome: str,
          refs: list[str]) -> dict[str, Any]:
    record = {"rung": rung, "outcome": outcome, "evidence_refs": refs}
    from insight_harvest import capture_run_signal
    if outcome not in {'skipped','unavailable','authorization_required'}:
        capture_run_signal(root,spec_id=packet['spec_id'],run_id=str(packet['run_id']),
            kind='unblock_rung',ordinal=rung,event_key='unblock:'+str(rung))
    if outcome == 'veto':
        capture_run_signal(root,spec_id=packet['spec_id'],run_id=str(packet['run_id']),
            kind='ac_veto',event_key='ac-veto:'+str(rung))
    open_run_log(root, str(packet["run_id"])).emit(
        "unblock_rung", packet["spec_id"], **record,
    )
    return record


def _result(results: Mapping[int, Mapping[str, Any]], rung: int) -> Mapping[str, Any]:
    value = results.get(rung, {"outcome": "awaiting_evidence"})
    outcome = value.get("outcome")
    if outcome not in RESULT_OUTCOMES:
        raise LadderError(f"invalid rung {rung} outcome")
    return value


def _verified_done(result: Mapping[str, Any]) -> bool:
    return (
        result.get("outcome") == "passed"
        and result.get("evidence_gate") == "pass"
        and result.get("verifier") == "pass"
    )


def drive_to_done(spec_file: Path, project_root: Path, run_id: str, *,
                  from_rung: int | None = None, dry_run: bool = False,
                  results: Mapping[int, Mapping[str, Any]] | None = None,
                  reviewer_available: bool | None = None,
                  retry_override: bool = False) -> dict[str, Any]:
    """Advance sequentially through recorded rung evidence.

    A ``done`` return is an evidence conclusion for the parent.  This function
    deliberately performs no lifecycle transition; the parent must still run the
    ordinary fresh-main gate and terminal commit path. The one exception is
    ``finalize-only`` mode: when this run's own automatic ``succeeded`` attempt is
    already on file, no worker is dispatched and the ladder only finalizes it.
    """
    root = _install_root(Path(project_root).resolve()).resolve()
    summary = plan_ladder(spec_file, project_root, run_id, from_rung=from_rung,
                          dry_run=dry_run, retry_override=retry_override)
    if dry_run or summary["mode"] in {"authorization-required", "ineligible"}:
        return summary
    packet = summary["admission"]
    if summary["mode"] == "finalize-only":
        attempt = _attempts_dir(root) / f"{str(packet['packet_id']).replace(':', '_')}-succeeded.md"
        return {**summary, "terminal_state": finalize(packet, attempt, root),
                "human_action_needed": False, "rungs": []}
    result_map = results or {}
    entered: list[dict[str, Any]] = []
    current = summary["from_rung"]

    if current == 1 and packet["eligibility"] == "skipped":
        entered.append(_emit(root, packet, 1, "skipped", _refs(packet, {})))
        current = 2
    elif current == 1 and packet["eligibility"] == AC_REVIEW_ELIGIBILITY:
        # SPEC-351 R3: this spec/AC combination already failed independent
        # verification 2+ times -- route straight to rung 4 (AC review)
        # instead of burning another blind bounded-repair/work-to-done/
        # coverage attempt on the same AC.
        for skipped_rung in (1, 2, 3):
            entered.append(_emit(root, packet, skipped_rung, "skipped", _refs(packet, {})))
        current = 4

    while current <= 4:
        if current == 4:
            available = _reviewer_available(root) if reviewer_available is None else reviewer_available
            if not available:
                entered.append(_emit(root, packet, 4, "unavailable", _refs(packet, {})))
                current = 5
                break
        rung_result = _result(result_map, current)
        outcome = str(rung_result["outcome"])
        if current == 4:
            verdict = rung_result.get("ac_review")
            review_errors = validate_ac_review(verdict, max_loosened=_max_loosened(root)) if isinstance(verdict, dict) else ["missing AC-review verdict"]
            vetoed = not review_errors and any(item.get("verdict") == "veto" for item in verdict["acs"])
            if vetoed:
                entered.append(_emit(root, packet, 4, "veto", _refs(packet, rung_result)))
                subsequent = rung_result.get("post_veto_attempt")
                if not isinstance(subsequent, Mapping) or subsequent.get("outcome") != "failed":
                    return {
                        **summary, "terminal_state": "blocked", "last_rung": 4,
                        "human_action_needed": False, "rungs": entered,
                        "next_action": "record one subsequent failed implementer attempt before authorization",
                    }
                entered.append(_emit(root, packet, 4, "failed", _refs(packet, subsequent)))
                current = 5
                break
            if review_errors:
                outcome = "failed"
        rung_result = {**rung_result, "outcome": outcome}
        if outcome == "passed" and not _verified_done(rung_result):
            raise LadderError("a passed rung requires the ordinary evidence gate and fresh verifier")
        entered.append(_emit(root, packet, current, outcome, _refs(packet, rung_result)))
        if _verified_done(rung_result):
            return {
                **summary, "terminal_state": "done", "last_rung": current,
                "human_action_needed": False, "rungs": entered,
                "lifecycle_action": "parent must apply the ordinary fresh-main done path",
            }
        if outcome not in ESCALATING_OUTCOMES:
            return {
                **summary, "terminal_state": "blocked", "last_rung": current,
                "human_action_needed": False, "rungs": entered,
                "next_action": build_worker_brief(packet, rung=current),
            }
        current += 1

    entered.append(_emit(root, packet, 5, "authorization_required", _refs(packet, {})))
    return {
        **summary, "terminal_state": "blocked", "last_rung": 5,
        "human_action_needed": True, "rungs": entered,
        "next_action": "ask the user to authorize the recorded drive-to-done proposal",
    }


def _load_results(path: Path | None) -> dict[int, Mapping[str, Any]]:
    if path is None:
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise LadderError("results file must contain an object keyed by rung")
    if not all(isinstance(value, dict) for value in payload.values()):
        raise LadderError("each rung result must be an object")
    return {int(key): value for key, value in payload.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec_file", type=Path)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--to-done", action="store_true", required=True)
    parser.add_argument("--from-rung", type=int, choices=(2, 3, 4))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--retry-override", action="store_true", help="existing human retry authority; requires a new run after failure")
    parser.add_argument("--results", type=Path, help="recorded worker/verifier evidence keyed by rung")
    args = parser.parse_args(argv)
    result = drive_to_done(
        args.spec_file, args.root, args.run_id, from_rung=args.from_rung,
        dry_run=args.dry_run, results=_load_results(args.results), retry_override=args.retry_override,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
