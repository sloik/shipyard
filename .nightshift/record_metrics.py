#!/usr/bin/env python3
"""
record_metrics.py — single-call per-spec metrics emission for the Nightshift loop.

Why this exists (SPEC-067 / canonical audit 2026-05-28):
    Step 13 previously asked the *model* to hand-author a ~60-field metrics YAML.
    Across real projects that step was honored in ~2% of runs — the busiest project
    (Cortex/api) produced 102 reports but 2 metric files. Hand-authoring a large
    schema is the first thing a loaded or less-capable model drops.

    This script moves the authoring burden from the model to deterministic code.
    The model supplies only what it actually knows (status, test counts, review
    cycles, failure info); everything derivable is derived:
        from git    -> files_changed, lines_added, lines_removed, commit hash + message
        from config -> model, harness, loop_version, review_mode
        computed    -> satisfaction dimensions, overall_score, classification

    It emits the SAME schema validate_metrics.py / analyze_metrics.py already
    consume (no consumer breaks), plus one additive field: `outcome` — a
    controlled vocabulary (done | partial | blocked | noop) that makes reports and
    metrics minable. For non-`completed` runs it also appends a one-line entry to
    failure-ledger.json so the failure path stops being invisible.

Usage:
    python3 record_metrics.py \
        --spec-id SPEC-XXX --spec-file specs/SPEC-XXX.md \
        --status completed --outcome done \
        --started-at 2026-05-28T10:00:00Z --completed-at 2026-05-28T10:45:00Z \
        --tests-total 18 --tests-passed 18 \
        [--lint-errors 0] [--type-errors 0] [--build-pass true] \
        [--review-cycles 1] [--completion-score 1.0] \
        [--files-read 0] [--knowledge-used 0] \
        [--patterns-written 0 --patterns-injected 0 --patterns-cited 0] \
        [--domain code] [--execution-mode sequential] \
        [--error-type test_failure --error-desc "..."]   # required when status != completed
        [--metrics-dir .nightshift/metrics] [--config .nightshift/config.yaml] \
        [--repo .] [--dry-run]

Exit codes:
    0 — metrics file written (and ledger appended if applicable)
    2 — bad arguments (e.g. non-completed status without --error-type/--error-desc)
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

try:
    import yaml
except ImportError:  # pragma: no cover - environment guard
    print("Error: PyYAML is required. Install with: pip install pyyaml", file=sys.stderr)
    sys.exit(2)

import spec_id as spec_id_grammar
import findings_ledger
from loop_events import PHASE_IDS, PHASE_MEASUREMENT_STATES, load_events
from token_usage import apply_token_measurements, derive_token_measurements

# status enum accepted by analyze_metrics.py / validate_metrics.py
STATUS_ENUM = {"completed", "failed", "blocked", "discarded", "partial"}
# additive controlled vocabulary for reports + cross-run mining
OUTCOME_ENUM = {"done", "partial", "blocked", "noop"}
METRICS_SCHEMA_VERSION = 2
FAILURE_CATEGORY_ENUM = {
    "test_failure",
    "test_hang",
    "build_broken",
    "build_error",
    "type_error",
    "lint_error",
    "timeout",
    "validation_failure",
    "rerun_failed",
    "migration_failed",
    "managed_copy_conflict",
    "extension_gap",
    "implementation",
    "test_infrastructure",
    "fixture_drift",
    "baseline_regression",
    "external_input",
    "evidence_gap",
    "unknown",
}
# `unknown` remains valid for the original four gate fields on legacy blocked
# rows. `absent` distinguishes a verifier that was never recorded from one that
# returned `fail`; `disputes_premise` is an independent verifier outcome.
EVIDENCE_RESULT_ENUM = {"pass", "fail", "unknown", "disputes_premise", "absent"}
VERIFIER_EVIDENCE_RESULT_ENUM = {"pass", "fail", "disputes_premise", "absent"}
BLOCKER_CLASS_ENUM = {
    "none",
    "implementation",
    "test_infrastructure",
    "fixture_drift",
    "baseline_regression",
    "external_input",
    "evidence_gap",
    "scope_violation",
    "unknown",
}
BLOCKER_SCOPE_ENUM = {"none", "in_scope", "out_of_scope", "mixed", "unknown"}
# SPEC-300-002 R4: durable per-terminal-commit record of whether check 6
# (evidence-gate scope enforcement) ran and what it found. `absent` is the
# legacy case -- no `Nightshift-Scope-Check` trailer at all, never an error
# (AC6). `not_run` is recorded, never silently omitted, when `scope_guard.py`
# was unavailable at the install (R9) -- distinct from `absent` because it
# still reflects a real terminal commit's trailer, just one that could not run
# the check rather than one written before the check existed.
SCOPE_CHECK_ENUM = {"clean", "amended", "violated", "refused", "not_run", "absent"}  # refused: BUG-NS-KIT-328
ORDINARY_WAIT_CATEGORY_ENUM = {"test_runtime", "api_runtime"}
MISSING_CAPABILITY_ENUM = {"browser_runtime", "api_runtime", "test_runtime"}

# SPEC-130: emission-time vocabulary normalization. VOCABULARY.md is the
# instruction; this table is the mechanism. Synonyms observed in the
# 2026-07-02 cross-project corpus (381 rows, 16 installs).
STATUS_ALIASES = {
    "done": "completed",
    "complete": "completed",
    "implemented": "completed",
    "success": "completed",
    "passed": "completed",
    "fail": "failed",
    "error": "failed",
}
# Model spellings → canonical id (case-insensitive lookup on the raw string).
MODEL_ALIASES = {
    "gpt-5 codex": "gpt-5-codex",
    "gpt5-codex": "gpt-5-codex",
    "codex-gpt-5": "gpt-5-codex",
    "codex": "gpt-5-codex",
}


def normalize_status(raw) -> tuple[str, str | None]:
    """Map a status synonym to the canonical enum (SPEC-130 R1).

    Returns (status, status_raw): status_raw is None when no mapping was
    needed. Out-of-vocab values pass through unchanged with a loud warning,
    preserving the original in status_raw.
    """
    s = str(raw or "").strip()
    lowered = s.lower()
    if lowered in STATUS_ENUM:
        return lowered, None if lowered == s else s
    if lowered in STATUS_ALIASES:
        return STATUS_ALIASES[lowered], s
    print(
        f"Warning: status '{s}' is outside VOCABULARY.md canonical set "
        f"{sorted(STATUS_ENUM)} — passing through, preserved in status_raw",
        file=sys.stderr,
    )
    return s, s


def _usable_model(value) -> bool:
    return str(value or "").strip().lower() not in ("", "?", "unknown")


def normalize_model(raw) -> tuple[str, str | None]:
    """Normalize a model string (SPEC-130 R2): case-fold + alias table.

    Returns (model, model_raw): model_raw is None when nothing changed.
    """
    s = str(raw or "").strip()
    if not _usable_model(s):
        return "unknown", s if s and s != "unknown" else None
    lowered = s.lower()
    canonical = MODEL_ALIASES.get(lowered, lowered)
    return canonical, s if canonical != s else None
# Fallback root-cause / suggestion text by error_type. Mirrors the small table in
# knowledge_writer.py so a failure row stays validate_metrics-compatible without
# forcing the model to author diagnosis prose. Overridable via CLI flags.
_ROOT_CAUSE_BY_ERROR_TYPE = {
    "test_failure": "One or more tests did not pass",
    "test_hang": "A test did not terminate within the time budget",
    "build_broken": "The build did not complete successfully",
    "build_error": "The build did not complete successfully",
    "type_error": "Static type checking reported errors",
    "lint_error": "The linter reported errors",
    "eval_timeout": "Eval exceeded configured time budget",
    "eval_run_failed": "Eval harness reported a non-success status",
    "timeout": "Step exceeded its time budget",
}
_SUGGESTION_BY_ERROR_TYPE = {
    "test_failure": "Inspect the failing assertion and fix the code or the test",
    "test_hang": "Add a timeout, reduce scope, or fix the non-terminating path",
    "build_broken": "Read the build log and resolve the first error",
    "build_error": "Read the build log and resolve the first error",
    "type_error": "Resolve the reported type mismatches",
    "lint_error": "Run the formatter/linter and address the findings",
    "eval_timeout": "Raise time budget, reduce eval scope, or switch to a faster model",
    "eval_run_failed": "Inspect the eval result payload and rerun",
    "timeout": "Increase the budget or split the work",
}

# satisfaction dimension weights (unchanged from the historical schema)
WEIGHTS = {
    "tests": 3,
    "lint": 1,
    "type_check": 1,
    "build": 2,
    "completion_verification": 3,
    "review": 2,
}


from nightshift_verification.native_timing import _parse_timestamp as _parse_timestamp


def derive_phase_measurements(events, run_id: str, spec_id: str) -> dict:
    """Pair controlled phase boundaries for one run without inventing a finish.

    A retry creates another measured interval for the same phase; the emitted
    duration is their sum. Overlapping starts are rejected as unavailable,
    preventing double-counting of nested/retried events.
    """
    result = {phase: {"duration_s": 0, "measurement_state": "unavailable"} for phase in PHASE_IDS}
    starts: dict[str, datetime] = {}
    totals = {phase: 0.0 for phase in PHASE_IDS}
    states: dict[str, str] = {}
    invalid: set[str] = set()
    for event in events:
        if event.get("run_id") != run_id or event.get("spec_id") != spec_id:
            continue
        phase = event.get("phase")
        if phase not in PHASE_IDS:
            continue
        event_type = event.get("event")
        ts = _parse_timestamp(event.get("ts"))
        if event_type == "phase_started":
            if ts is None or phase in starts:
                invalid.add(phase)
            else:
                starts[phase] = ts
        elif event_type == "phase_finished":
            state = event.get("measurement_state")
            if state not in PHASE_MEASUREMENT_STATES:
                invalid.add(phase)
                continue
            if state == "measured":
                start = starts.pop(phase, None)
                if start is None or ts is None or ts < start:
                    invalid.add(phase)
                else:
                    totals[phase] += (ts - start).total_seconds()
                    states[phase] = "measured"
            else:
                starts.pop(phase, None)
                states[phase] = state
    for phase in starts:
        states[phase] = "interrupted"
    for phase in PHASE_IDS:
        state = "unavailable" if phase in invalid else states.get(phase, "unavailable")
        result[phase] = {"duration_s": totals[phase] if state == "measured" else 0, "measurement_state": state}
    return result


def apply_phase_measurements(metrics: dict, measurements: dict, run_id: str) -> None:
    """Project event timing onto schema phase objects, retaining coordinator phases."""
    phases = metrics["phases"]
    for phase, timing in measurements.items():
        phases.setdefault(phase, {}).update(timing)
    metrics["run_id"] = run_id
    metrics["spec_duration_s"] = sum(
        timing["duration_s"] for timing in measurements.values()
        if timing["measurement_state"] == "measured"
    )
    metrics["spec_duration_state"] = (
        "measured" if any(t["measurement_state"] == "measured" for t in measurements.values())
        else "unavailable"
    )


def _run_git(repo: Path, args: list[str]) -> str:
    """Run a git command, returning stripped stdout or '' on any failure."""
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, ValueError):
        return ""


def _repo_root(repo: Path) -> str:
    """Return the git repository root for `repo`, or '' if it cannot be resolved.

    `_changed_files` returns paths relative to this root regardless of what
    `--repo` points at, so any join against those paths must anchor here.
    """
    return _run_git(repo, ["rev-parse", "--show-toplevel"])


def derive_git(repo: Path) -> dict:
    """Derive commit hash/message and changed-line counts from the latest commit."""
    commit_hash = _run_git(repo, ["log", "-1", "--format=%H"]) or "unknown"
    commit_message = _run_git(repo, ["log", "-1", "--format=%s"]) or "unknown"
    files_changed = lines_added = lines_removed = 0
    numstat = _run_git(repo, ["show", "--numstat", "--format=", "HEAD"])
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        added, removed, _path = parts
        files_changed += 1
        if added.isdigit():
            lines_added += int(added)
        if removed.isdigit():
            lines_removed += int(removed)
    return {
        "commit_hash": commit_hash,
        "commit_message": commit_message,
        "files_changed": files_changed,
        "lines_added": lines_added,
        "lines_removed": lines_removed,
    }


def derive_config(config_path: Path, model_override: str = "", harness_override: str = "") -> dict:
    """Resolve model/harness/loop_version/review_mode.

    Precedence for model & harness: explicit override > config.yaml > "unknown".
    `runtime.model` is intentionally blank in the template ("filled at runtime"),
    so the running model passes its own name via --model — without that the model
    field stays empty and cross-model comparison (the reason metrics exist) breaks.
    """
    defaults = {
        "model": "unknown",
        "harness": "unknown",
        "loop_version": "unknown",
        "review_mode": "self",
    }
    # config.yaml may be a multi-document YAML (the canonical template uses `---`
    # section separators), so merge every document's top-level keys rather than
    # failing on safe_load's single-document assumption.
    cfg = {}
    if config_path.is_file():
        try:
            for doc in yaml.safe_load_all(config_path.read_text()):
                if isinstance(doc, dict):
                    cfg.update(doc)
        except yaml.YAMLError:
            cfg = {}
    runtime = cfg.get("runtime", {}) or {}
    review = cfg.get("review", {}) or {}
    # SPEC-130 R3: '?'/'unknown'/blank never win the precedence chain — fall
    # through override (commit trailer) → config → literal "unknown".
    raw_model = next(
        (m for m in (model_override, runtime.get("model")) if _usable_model(m)),
        defaults["model"],
    )
    model, model_raw = normalize_model(raw_model)
    return {
        "model": model,
        "model_raw": model_raw,
        "harness": str(harness_override or runtime.get("harness") or defaults["harness"]),
        "loop_version": str(runtime.get("loop_version") or defaults["loop_version"]),
        "review_mode": str(review.get("mode") or defaults["review_mode"]),
    }


def compute_satisfaction(
    *,
    tests_total: int,
    tests_passed: int,
    lint_errors: int,
    type_errors: int,
    build_pass: bool,
    completion_score: float,
    review_cycles: int,
) -> dict:
    """Compute the weighted satisfaction block from objective inputs."""
    tests = 1.0 if tests_total == 0 else round(tests_passed / tests_total, 3)
    lint = 1.0 if lint_errors == 0 else 0.3
    type_check = 1.0 if type_errors == 0 else 0.3
    build = 1.0 if build_pass else 0.0
    completion = max(0.0, min(1.0, completion_score))
    review = 1.0 if review_cycles <= 1 else max(0.5, 1.0 - 0.1 * (review_cycles - 1))

    scores = {
        "tests": tests,
        "lint": lint,
        "type_check": type_check,
        "build": build,
        "completion_verification": completion,
        "review": round(review, 3),
    }
    weighted = sum(scores[d] * WEIGHTS[d] for d in WEIGHTS)
    overall = round(weighted / sum(WEIGHTS.values()), 3)
    classification = "high" if overall >= 0.8 else "medium" if overall >= 0.5 else "low"
    return {
        "overall_score": overall,
        "classification": classification,
        "dimensions": {d: {"score": scores[d], "weight": WEIGHTS[d]} for d in WEIGHTS},
    }


def build_metrics(args, git: dict, cfg: dict) -> dict:
    """Assemble the full schema-valid metrics mapping."""
    test_pass_rate = (
        1.0 if args.tests_total == 0 else round(args.tests_passed / args.tests_total, 3)
    )
    status, status_raw = normalize_status(args.status)
    if status_raw is None:
        status_raw = getattr(args, "status_raw", None)
    metrics = {
        "metrics_schema_version": METRICS_SCHEMA_VERSION,
        "task_id": args.spec_id,
        "spec_file": args.spec_file,
        "started_at": args.started_at,
        "completed_at": args.completed_at,
        "status": status,
        "outcome": args.outcome,
        "domain": args.domain,
        "loop_version": cfg["loop_version"],
        "model": cfg["model"],
        "harness": cfg["harness"],
        "review_mode": cfg["review_mode"],
        "phases": {
            "execution_mode": args.execution_mode,
            "preflight": {"clean_tree": True, "initial_tests_pass": True, "duration_s": 0, "measurement_state": "unavailable"},
            "context_load": {
                "files_read": args.files_read,
                "knowledge_entries_used": args.knowledge_used,
                "duration_s": 0, "measurement_state": "unavailable",
            },
            "test_planning": {"duration_s": 0, "measurement_state": "unavailable"},
            "test_writing": {
                "tests_written": args.tests_total,
                "tests_failing": max(0, args.tests_total - args.tests_passed),
                "duration_s": 0, "measurement_state": "unavailable",
            },
            "implementation": {
                "files_created": 0,
                "files_modified": git["files_changed"],
                "lines_added": git["lines_added"],
                "lines_removed": git["lines_removed"],
                "duration_s": 0, "measurement_state": "unavailable",
            },
            "review": {"cycles": args.review_cycles, "issues_found": [], "duration_s": 0, "measurement_state": "unavailable"},
            "validation": {
                "build_pass": args.build_pass,
                "build_errors": 0,
                "test_pass_rate": test_pass_rate,
                "tests_total": args.tests_total,
                "tests_passed": args.tests_passed,
                "lint_errors": args.lint_errors,
                "type_errors": args.type_errors,
                "duration_s": 0, "measurement_state": "unavailable",
            },
            "completion_verification": {
                "acceptance_criteria_met": status == "completed",
                "no_regression": True,
                "duration_s": 0, "measurement_state": "unavailable",
            },
        },
        "satisfaction": compute_satisfaction(
            tests_total=args.tests_total,
            tests_passed=args.tests_passed,
            lint_errors=args.lint_errors,
            type_errors=args.type_errors,
            build_pass=args.build_pass,
            completion_score=args.completion_score,
            review_cycles=args.review_cycles,
        ),
        "commit": {"hash": git["commit_hash"], "message": git["commit_message"]},
    }
    if status_raw is not None:
        metrics["status_raw"] = status_raw
    if cfg.get("model_raw"):
        metrics["model_raw"] = cfg["model_raw"]

    if status == "completed":
        injected = args.patterns_injected
        metrics["knowledge"] = {
            "pattern_written": args.patterns_written,
            "patterns_injected": injected,
            "patterns_cited": args.patterns_cited,
            "citation_rate": round(args.patterns_cited / injected, 3) if injected else 0,
        }
    else:
        generic_cause = f"Run ended with status '{status}'"
        generic_fix = "Inspect the run logs and address the first failure"
        metrics["failure"] = {
            "phase": args.error_phase or "validation",
            "error_type": args.error_type,
            "description": args.error_desc,
            "root_cause": args.error_root_cause
            or _ROOT_CAUSE_BY_ERROR_TYPE.get(args.error_type, generic_cause),
            "suggestion": args.error_suggestion
            or _SUGGESTION_BY_ERROR_TYPE.get(args.error_type, generic_fix),
        }
        failure_category = getattr(args, "failure_category", "")
        if failure_category:
            metrics["failure"]["category"] = failure_category
    ordinary_wait_category = getattr(args, "ordinary_wait_category", "")
    if ordinary_wait_category:
        missing_capability = args.missing_capability
        metrics["resolution"] = {
            "run_id": f"ordinary-wait:{args.spec_id}:{args.started_at}",
            "stage": "kickoff_gate",
            "attempt": 1,
            "prior_outcome": "none",
            "final_outcome": "waiting_external_input",
            "evidence_gate": {
                "report_exists": "unknown",
                "tests_passed": "fail" if args.tests_total > args.tests_passed else "unknown",
                "code_changed": "unknown",
                "acs_covered": "unknown",
            },
            "blocker_class": "none",
            "blocker_scope": "none",
            "unblock_attempts": 0,
            "unblock_limit": 1,
            "automatic_unblock_succeeded": False,
            "later_session_required": False,
            "resolution_latency_s": 0,
            "ordinary_wait": {
                "category": ordinary_wait_category,
                "missing_capability": missing_capability,
                "resolution_state": "awaiting_capability",
                "next_action": f"provide {missing_capability} and rerun the evidence gate",
            },
        }
    return metrics


# ---------------------------------------------------------------------------
# SPEC-NS-KIT-002-001: verification instrumentation.
#
# Per-dispatch verifier timings, per-stage timings and per-suite samples are
# recorded into a sidecar `<metrics_dir>/<spec_id>.verification.json` (the
# SPEC-092 `<id>.validation.json` precedent) and mirrored into the terminal
# commit as repeatable `Nightshift-Verifier-Dispatch` / `Nightshift-Stage-Timing`
# trailers. Both are folded additively into the metrics row under a top-level
# `verification` block. A value the coordinator could not measure is the string
# `unavailable`, never 0 (the row validator already forbids 0-as-unknown for
# phases; this block follows the same rule).
# ---------------------------------------------------------------------------

from nightshift_verification.native_timing import REDISPATCH_REASON_ENUM as REDISPATCH_REASON_ENUM
from nightshift_verification.native_timing import DISPATCH_OUTCOME_ENUM as DISPATCH_OUTCOME_ENUM
from nightshift_verification.native_timing import STAGE_ENUM as STAGE_ENUM
from nightshift_verification.native_timing import IOS_PHASE_KEYS as IOS_PHASE_KEYS
from nightshift_verification.native_timing import UNAVAILABLE as UNAVAILABLE
from nightshift_verification.native_timing import _ARM_RE as _ARM_RE
TRAILER_DISPATCH = "Nightshift-Verifier-Dispatch"
TRAILER_STAGE = "Nightshift-Stage-Timing"
TRAILER_VERIFIER_S = "Nightshift-Verification-Duration-S"


from nightshift_verification.native_timing import timing_sidecar_path as timing_sidecar_path


from nightshift_verification.native_timing import _num_or_unavailable as _num_or_unavailable


from nightshift_verification.native_timing import validate_timing_record as validate_timing_record


from nightshift_verification.native_timing import load_timing_sidecar as load_timing_sidecar


from nightshift_verification.native_timing import append_timing_record as append_timing_record


def render_timing_trailers(timing: dict) -> list[str]:
    """Terminal-commit trailer lines for a sidecar (one contiguous block, BUG-017)."""
    lines = []
    for d in timing.get("dispatches", []):
        lines.append(
            f"{TRAILER_DISPATCH}: {d['dispatch']} {d['started_at']} {d['ended_at']} "
            f"{d['outcome']} {d.get('redispatch_reason') or 'none'}"
        )
    for stage in STAGE_ENUM:
        if stage in timing.get("stages", {}):
            lines.append(f"{TRAILER_STAGE}: {stage}={timing['stages'][stage]}")
    if timing.get("dispatches"):
        from timing_observations import interval_union
        total = interval_union(timing["dispatches"])
        lines.append(f"{TRAILER_VERIFIER_S}: {total:g}" if type(total) in {int, float} else f"{TRAILER_VERIFIER_S}: {total}")
    return lines


def parse_timing_trailers(repo: Path, ref: str) -> dict:
    """Recover dispatches/stages from terminal trailers; malformed lines are skipped."""
    def values(key: str) -> list[str]:
        out = _run_git(
            repo, ["log", "-1", f"--format=%(trailers:key={key},valueonly,separator=%x0a)", ref]
        )
        return [ln.strip() for ln in out.splitlines() if ln.strip()]

    timing = {"schema_version": 1, "dispatches": [], "stages": {}, "samples": []}
    for line in values(TRAILER_DISPATCH):
        parts = line.split()
        if len(parts) != 5 or not parts[0].isdigit():
            continue
        try:
            timing["dispatches"].append(validate_timing_record("dispatch", {
                "dispatch": int(parts[0]), "started_at": parts[1], "ended_at": parts[2],
                "outcome": parts[3], "redispatch_reason": None if parts[4] == "none" else parts[4],
            }))
        except ValueError:
            continue
    for line in values(TRAILER_STAGE):
        stage, _, raw = line.partition("=")
        try:
            seconds = raw if raw == UNAVAILABLE else float(raw)
            record = validate_timing_record("stage", {"stage": stage, "seconds": seconds})
        except ValueError:
            continue
        timing["stages"][record["stage"]] = record["seconds"]
    return timing


def merge_timing(sidecar: dict, trailers: dict) -> dict:
    """Trailers (immutable, in history) win over the mutable sidecar where both exist."""
    return {
        "dispatches": trailers["dispatches"] or sidecar["dispatches"],
        "stages": {**sidecar["stages"], **trailers["stages"]},
        "samples": sidecar["samples"],
    }


def apply_verification_instrumentation(metrics: dict, timing: dict, project: str) -> None:
    """Additively fold recorded verification timing into one metrics row.

    No recorded data leaves the row untouched (legacy shape, duration_s 0 /
    unavailable). Samples alone never invent a verifier duration.
    """
    dispatches, stages, samples = timing["dispatches"], timing["stages"], timing["samples"]
    if project:
        metrics["project"] = project
    if not (dispatches or stages or samples):
        return
    block: dict = {"dispatch_count": len(dispatches), "dispatches": dispatches}
    if dispatches:
        from timing_observations import interval_union
        total = interval_union(dispatches)
        block["duration_s"] = total
        block["measurement_state"] = "measured" if total != UNAVAILABLE else UNAVAILABLE
        block["measurement_method"] = "derived" if total != UNAVAILABLE else UNAVAILABLE
        cv = metrics["phases"]["completion_verification"]
        if cv.get('measurement_state') in {None, 'unavailable'} and cv.get('duration_s') in {None, 0, UNAVAILABLE} and total != UNAVAILABLE:
            cv.update(duration_s=total, measurement_state='measured', measurement_method='derived',
                      measurement_sources=[{'dispatch': row['dispatch']} for row in dispatches])
    else:
        block["duration_s"], block["measurement_state"] = UNAVAILABLE, UNAVAILABLE
    block["stages"] = {stage: stages.get(stage, UNAVAILABLE) for stage in STAGE_ENUM}
    block["suites"] = samples
    metrics["verification"] = block


def derive_project(install_or_repo: Path) -> str:
    return install_or_repo.resolve().name


def main_record_timing(argv) -> int:
    p = argparse.ArgumentParser(description="Record one verification timing record (SPEC-NS-KIT-002-001).")
    p.add_argument("--record-timing", required=True, choices=["dispatch", "stage", "sample"])
    p.add_argument("--timing-json", required=True)
    p.add_argument("--run-id", default="")
    p.add_argument("--spec-id", required=True)
    p.add_argument("--metrics-dir", default=".nightshift/metrics")
    args = p.parse_args(argv)
    try:
        payload = json.loads(args.timing_json)
        if args.run_id:
            payload["run_id"] = args.run_id
        path = append_timing_record(Path(args.metrics_dir), args.spec_id, args.record_timing, payload)
    except (ValueError, OSError, TimeoutError) as exc:
        print(f"Error: cannot record {args.record_timing} timing: {exc}", file=sys.stderr)
        return 2
    print(f"Recorded {args.record_timing} timing in {path}")
    return 0


def main_render_timing_trailers(argv) -> int:
    p = argparse.ArgumentParser(description="Print terminal-commit timing trailers from the sidecar.")
    p.add_argument("--render-timing-trailers", action="store_true")
    p.add_argument("--spec-id", required=True)
    p.add_argument("--metrics-dir", default=".nightshift/metrics")
    p.add_argument("--run-id", default=None)
    args = p.parse_args(argv)
    from timing_observations import infer_run_id
    run_id = args.run_id or infer_run_id(Path(args.metrics_dir).parent, args.spec_id)
    for line in render_timing_trailers(
        load_timing_sidecar(timing_sidecar_path(Path(args.metrics_dir), args.spec_id), run_id=run_id)
    ):
        print(line)
    return 0


# BUG-NS-KIT-139: the terminal lifecycle trailer block is built here, never hand-written.
# The names mirror REQUIRED_LIFECYCLE_TRAILERS in hooks/commit-msg (a test pins them equal).
TERMINAL_LIFECYCLE_TRAILERS = (
    "Nightshift-Evidence-Schema",
    "Nightshift-Evidence-Attested",
    "Nightshift-Evidence-Report",
    "Nightshift-Evidence-Tests",
    "Nightshift-Evidence-Code",
    "Nightshift-Evidence-ACs",
    "Nightshift-Evidence-Verifier",
    "Nightshift-Blocker-Class",
    "Nightshift-Blocker-Scope",
    "Nightshift-Unblock-Attempts",
    "Nightshift-Unblock-Limit",
    "Nightshift-Parent-Tool-Calls",
    "Nightshift-Resolution-Kind",
)
_VERDICT_VERIFIER_VALUES = ("pass", "fail", "disputes_premise")
TERMINAL_EVIDENCE_SCHEMA = 'attested-v1'


def verdict_attested_acs(data) -> str:
    """Derive the disclosure from verdict rows, never from a CLI override.

    This does not validate clause approval or independent pass semantics; those
    belong to the parent verdict gate. Malformed claims cannot become `none`.
    Older verdicts without clause metadata disclose no attested clauses.
    """
    if not isinstance(data, dict):
        raise ValueError('attestation_declaration_invalid: verdict object required')
    rows = data.get('acs', [])
    if not isinstance(rows, list):
        raise ValueError('attestation_declaration_invalid: verdict AC rows must be a list')
    claimed = []
    identifiers = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('attestation_declaration_invalid: malformed verdict AC row')
        clauses = row.get('attested_clauses', [])
        if (not isinstance(clauses, list) or any(not isinstance(clause, str) or not clause.strip()
                or '\x00' in clause for clause in clauses) or len(set(clauses)) != len(clauses)):
            raise ValueError('attestation_declaration_invalid: malformed attested clauses')
        identifiers.append(row.get('id'))
        if clauses:
            claimed.append(row.get('id'))
    if not claimed:
        return 'none'
    if (any(not isinstance(ac, str) or not re.fullmatch(r'AC[0-9]+', ac) for ac in identifiers)
            or len(set(identifiers)) != len(identifiers)):
        raise ValueError('attestation_declaration_invalid: attested verdict AC identities must be unique')
    return ','.join(sorted(claimed, key=lambda ac: (int(ac[2:]), ac)))


def _unique_terminal_verdict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('attestation_declaration_invalid: duplicate verdict key')
        result[key] = value
    return result


def terminal_disclosure_matches(expected: str, message: str) -> bool:
    """Match the two disclosure fields to the parent-rendered receipt exactly.

    Legacy receipts require both fields absent. A current receipt requires the
    unique current schema and its exact disclosure; extra lines cannot override
    or upgrade a retained message contract.
    """
    fields = {}
    for name in ('Nightshift-Evidence-Schema', 'Nightshift-Evidence-Attested'):
        required = [line for line in expected.splitlines() if line.startswith(name + ':')]
        actual = [line for line in message.splitlines() if line.startswith(name + ':')]
        if len(required) > 1 or required != actual:
            return False
        fields[name] = required
    schema, attested = fields.values()
    if not schema and not attested:
        return True
    return (schema == ['Nightshift-Evidence-Schema: ' + TERMINAL_EVIDENCE_SCHEMA]
        and len(attested) == 1
        and re.fullmatch(r'Nightshift-Evidence-Attested: (?:none|AC[0-9]+(?:,AC[0-9]+)*)', attested[0]) is not None)


def verdict_evidence(data) -> tuple[str, str]:
    """(verifier, acs) evidence values from a parsed verifier-verdict.json.

    ACs is `pass` only when every entry passes, `fail` when any fails, else `unknown`.
    Verifier is the top-level verdict when it is a recognized value, else `absent`.
    """
    if not isinstance(data, dict):
        return "absent", "unknown"
    verdict = str(data.get("verdict") or "").lower()
    verifier = verdict if verdict in _VERDICT_VERIFIER_VALUES else "absent"
    acs = data.get("acs")
    statuses = [
        str(a.get("status") or "").lower() if isinstance(a, dict) else ""
        for a in (acs if isinstance(acs, list) else [])
    ]
    if "fail" in statuses:
        return verifier, "fail"
    if statuses and all(st == "pass" for st in statuses):
        return verifier, "pass"
    return verifier, "unknown"


def render_terminal_trailers(
    *,
    report: str,
    tests: str,
    code: str,
    acs: str,
    verifier: str,
    parent_tool_calls: str,
    resolution_kind: str,
    blocker_class: str = "none",
    blocker_scope: str = "none",
    unblock_attempts: int | str = 0,
    unblock_limit: int | str = 1,
    scope_check: str = "",
    unblock_rung: int | str = "",
    merged_revision: str = "",
    experimental_sample_for: str = "",
    model: str = "",
    attested: str = "none",
    evidence_schema: str = TERMINAL_EVIDENCE_SCHEMA,
) -> list[str]:
    """Terminal-commit trailer lines in the order the run guides prescribe (one block)."""
    if not isinstance(attested, str) or not re.fullmatch(r'none|AC[0-9]+(?:,AC[0-9]+)*', attested):
        raise ValueError('attestation_declaration_invalid: invalid terminal disclosure')
    if evidence_schema not in (TERMINAL_EVIDENCE_SCHEMA, 'legacy') or (evidence_schema == 'legacy' and attested != 'none'):
        raise ValueError('attestation_declaration_invalid: unsupported terminal evidence schema')
    optional = lambda key, value: [f"{key}: {value}"] if str(value) != "" else []  # noqa: E731
    return [
        *([f"Nightshift-Evidence-Schema: {TERMINAL_EVIDENCE_SCHEMA}",
           f"Nightshift-Evidence-Attested: {attested}"] if evidence_schema != 'legacy' else []),
        f"Nightshift-Evidence-Report: {report}",
        f"Nightshift-Evidence-Tests: {tests}",
        f"Nightshift-Evidence-Code: {code}",
        f"Nightshift-Evidence-ACs: {acs}",
        f"Nightshift-Evidence-Verifier: {verifier}",
        f"Nightshift-Blocker-Class: {blocker_class}",
        f"Nightshift-Blocker-Scope: {blocker_scope}",
        *optional("Nightshift-Scope-Check", scope_check),
        *optional("Nightshift-Merged-Revision", merged_revision),
        f"Nightshift-Unblock-Attempts: {unblock_attempts}",
        f"Nightshift-Unblock-Limit: {unblock_limit}",
        *optional("Nightshift-Unblock-Rung", unblock_rung),
        f"Nightshift-Parent-Tool-Calls: {parent_tool_calls}",
        f"Nightshift-Resolution-Kind: {resolution_kind}",
        *optional("Nightshift-Experimental-Sample-For", experimental_sample_for),
        *optional("Nightshift-Model", model),
    ]


def missing_terminal_trailers(message: str) -> list[str]:
    """Required names with no non-empty value in ``message`` (the hook's test)."""
    return [
        name for name in TERMINAL_LIFECYCLE_TRAILERS
        if not re.search(rf"(?m)^{name}:[ \t]*\S", message)
    ]


def _terminal_parser(commit: bool) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Render (or commit with) the terminal lifecycle trailer block (BUG-NS-KIT-139)."
    )
    p.add_argument("--render-terminal-trailers", action="store_true")
    p.add_argument("--commit-terminal", action="store_true")
    p.add_argument("--spec-id")
    p.add_argument("--outcome", choices=["done", "blocked"])
    p.add_argument("--verdict", help="verifier-verdict.json for this spec")
    p.add_argument("--assessment-state", type=Path, help="Closed reducer state for implementer-assessed-blocked only")
    p.add_argument("--evidence-report", choices=sorted(EVIDENCE_RESULT_ENUM))
    p.add_argument("--evidence-tests", choices=sorted(EVIDENCE_RESULT_ENUM))
    p.add_argument("--evidence-code", choices=sorted(EVIDENCE_RESULT_ENUM))
    p.add_argument("--parent-tool-calls", help="N, or 'unavailable' when not tallied")
    p.add_argument("--resolution-kind")
    p.add_argument("--blocker-class", choices=sorted(BLOCKER_CLASS_ENUM))
    p.add_argument("--blocker-scope", choices=sorted(BLOCKER_SCOPE_ENUM))
    p.add_argument("--unblock-attempts", default="0")
    p.add_argument("--unblock-limit", default="1")
    p.add_argument("--unblock-rung", default="")
    p.add_argument("--scope-check", default="", choices=["", *sorted(SCOPE_CHECK_ENUM)])
    p.add_argument("--merged-revision", default="")
    p.add_argument("--experimental-sample-for", default="")
    p.add_argument("--model", default="")
    p.add_argument("--body-file", default="")
    p.add_argument("--path", action="append", default=[])
    from timing_observations import wall_argument
    p.add_argument("--worker-wall-s", default="unavailable", type=wall_argument)
    p.add_argument("--verifier-wall-s", default="unavailable", type=wall_argument)
    p.add_argument("--telemetry-path", action="append", default=[], help="install-relative pre-terminal run telemetry")
    p.add_argument("--install-dir", type=Path)
    p.add_argument("--run-id", default="")
    p.add_argument("--attribution", action="append", default=[])
    p.add_argument("--repo", default=".")
    return p


def _terminal_findings_path(args):
    """Resolve this explicit repo/spec owner without a caller-supplied opt-out."""
    from spec_frontmatter import parse_spec_file
    findings_ledger._spec(args.spec_id)
    root = Path(args.repo).resolve()
    matches = []
    for directory in (root / "specs", root / ".nightshift/specs", root / "canonical/specs"):
        candidates = {*directory.glob(f"{args.spec_id}.md"), *directory.glob(f"{args.spec_id}-*.md")}
        matches.extend(path for path in candidates if parse_spec_file(path).frontmatter.get("id") == args.spec_id)
    if len(matches) > 1:
        raise ValueError("finding gate: ambiguous terminal spec owner")
    return matches[0].parent.parent / "metrics" / findings_ledger.FILENAME if matches else None


def build_terminal_trailers(args) -> list[str]:
    """Validate the explicit inputs and render the block; ValueError names what is missing."""
    missing = [
        flag for flag, value in (
            ("--spec-id", args.spec_id), ("--outcome", args.outcome),
            ("--evidence-report", args.evidence_report), ("--evidence-tests", args.evidence_tests),
            ("--evidence-code", args.evidence_code), ("--parent-tool-calls", args.parent_tool_calls),
            ("--resolution-kind", args.resolution_kind),
        ) if not value
    ]
    if args.outcome == "blocked":
        missing += [
            flag for flag, value in (
                ("--blocker-class", args.blocker_class), ("--blocker-scope", args.blocker_scope),
            ) if not value
        ]
    if missing:
        raise ValueError("missing required input(s): " + ", ".join(missing))
    if not (args.parent_tool_calls == "unavailable" or args.parent_tool_calls.isdigit()):
        raise ValueError("--parent-tool-calls must be a count or 'unavailable'")
    finding_path = _terminal_findings_path(args)
    if finding_path is not None:
        try:
            findings_ledger.require_terminal_clear(finding_path, args.spec_id, terminal_status=args.outcome)
        except OSError as exc:
            raise ValueError("finding ledger unavailable for terminal trailers") from exc
    if args.resolution_kind == "implementer-assessed-blocked":
        from verifier_feedback import feedback_state_from_dict, implementer_assessment_terminal_evidence
        import hashlib

        if args.outcome != "blocked" or args.verdict or not args.assessment_state:
            raise ValueError("implementer-assessed-blocked requires blocked, --assessment-state and no --verdict")
        data = args.assessment_state.read_bytes()
        proof = implementer_assessment_terminal_evidence(feedback_state_from_dict(json.loads(data)))
        if proof["spec_id"] != args.spec_id:
            raise ValueError("assessment spec identity mismatch")
        relative = args.assessment_state.resolve().relative_to(Path(args.repo).resolve()).as_posix()
        return [*render_terminal_trailers(
            report=args.evidence_report, tests=args.evidence_tests, code=args.evidence_code,
            acs="unknown", verifier="absent", parent_tool_calls=args.parent_tool_calls,
            resolution_kind=args.resolution_kind, blocker_class=args.blocker_class, blocker_scope=args.blocker_scope,
            unblock_attempts=args.unblock_attempts, unblock_limit=args.unblock_limit,
            scope_check=args.scope_check, unblock_rung=args.unblock_rung),
            f"Nightshift-Evidence-Assessment: {relative}",
            f"Nightshift-Evidence-Assessment-SHA256: {hashlib.sha256(data).hexdigest()}"]
    if args.assessment_state:
        raise ValueError("--assessment-state is only valid for implementer-assessed-blocked")
    if not args.verdict:
        raise ValueError("missing required input(s): --verdict")
    try:
        data = json.loads(Path(args.verdict).read_text(), object_pairs_hook=_unique_terminal_verdict_object)
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read verdict file {args.verdict}: {exc}") from exc
    if not isinstance(data, dict) or data.get("spec_id") != args.spec_id:
        found = data.get("spec_id") if isinstance(data, dict) else None
        raise ValueError(f"verdict spec_id {found!r} does not match --spec-id {args.spec_id!r}")
    verifier, acs = verdict_evidence(data)
    if verifier == "absent":
        raise ValueError(f"verdict {data.get('verdict')!r} is not one of {', '.join(_VERDICT_VERIFIER_VALUES)}")
    return render_terminal_trailers(
        report=args.evidence_report, tests=args.evidence_tests, code=args.evidence_code,
        acs=acs, verifier=verifier, parent_tool_calls=args.parent_tool_calls,
        resolution_kind=args.resolution_kind,
        blocker_class=args.blocker_class if args.outcome == "blocked" else "none",
        blocker_scope=args.blocker_scope if args.outcome == "blocked" else "none",
        unblock_attempts=args.unblock_attempts, unblock_limit=args.unblock_limit,
        scope_check=args.scope_check, unblock_rung=args.unblock_rung,
        merged_revision=args.merged_revision,
        experimental_sample_for=args.experimental_sample_for, model=args.model,
        attested=verdict_attested_acs(data),
    )


def main_render_terminal_trailers(argv) -> int:
    args = _terminal_parser(False).parse_args(argv)
    try:
        lines = build_terminal_trailers(args)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print("\n".join(lines))
    return 0


def prepare_terminal_telemetry(args) -> tuple[list[str], list[str]]:
    """Freeze observed telemetry before terminal Git mutation; never predict commit time."""
    from telemetry_state import telemetry_path, terminal_paths, is_run_telemetry, settings
    from status_store import StatusStore
    install = args.install_dir
    if install is None:
        for raw in args.path:
            candidate = Path(args.repo).resolve() / raw
            if candidate.parent.name == "specs" and candidate.suffix == ".md":
                install = candidate.parent.parent
                break
    if install is None:
        if args.telemetry_path:
            raise ValueError("--telemetry-path requires --install-dir or an explicit spec path")
        return list(args.path), []
    install = Path(install).resolve()
    args.install_dir = install
    selected = list(args.telemetry_path)
    for raw in args.path:
        path = (Path(args.repo).resolve() / raw).resolve()
        if path.is_relative_to(install):
            relative = path.relative_to(install)
            if settings(install)["telemetry"] == "state-dir" and is_run_telemetry(relative):
                raise ValueError("state-dir run telemetry must never be staged")
    trailers = []
    if args.run_id:
        trailers.append("Nightshift-Run-ID: " + args.run_id)
        store = StatusStore.for_specs_dir(install / "specs")
        for row in store.get_run_history(args.spec_id, args.run_id):
            trailers.append("Nightshift-Transition: " + json.dumps({
                "status": row["status"], "at": row["created_at"], "actor":
                (row.get("payload") or {}).get("actor", row.get("source", "unknown")),
                "run_id": row.get("run_id"), "checkpoint_id": row["checkpoint_id"]},
                separators=(",", ":"), sort_keys=True))
        from loop_events import open_run_log
        log = open_run_log(install, args.run_id)
        # This is a preparation boundary, deliberately not a completion event.
        from timing_observations import observe_lane
        reported = {field: getattr(args, field, UNAVAILABLE)
                    for field in ('worker_wall_s', 'verifier_wall_s')
                    if getattr(args, field, UNAVAILABLE) != UNAVAILABLE}
        log.emit('lane_timing_recorded', args.spec_id, **observe_lane(install, args.run_id, args.spec_id, **reported))
        log.emit("terminal_prepared", args.spec_id, outcome=args.outcome)
        selected.append(str(Path("runs") / args.run_id / "events.jsonl"))
        close = telemetry_path(install, Path("runs") / args.run_id / "close.json")
        close.parent.mkdir(parents=True, exist_ok=True)
        close.write_text(json.dumps({"spec": args.spec_id, "run": args.run_id,
            "outcome": args.outcome, "terminal_commit": "unknown", "terminal_time": "unknown"},
            sort_keys=True) + "\n")
        selected.append(str(Path("runs") / args.run_id / "close.json"))
    # Fold only this close's generated telemetry. Finding/ledger/report authority
    # is staged only through the existing explicit --path contract.
    for path in _metrics_candidate_paths(install / "metrics", f"*_{args.spec_id}.yaml"):
        if path.is_relative_to(install):
            selected.append(str(path.relative_to(install)))
    validation = telemetry_path(install, Path("metrics") / f"{args.spec_id}.validation.json")
    if validation.is_file():
        selected.append(str(Path("metrics") / validation.name))
    if args.run_id:
        economics = telemetry_path(install, Path("metrics") / "economics" / args.run_id / (args.spec_id + ".json"))
        if economics.is_file():
            selected.append(str(Path("metrics") / "economics" / args.run_id / economics.name))
    timing = timing_sidecar_path(install / "metrics", args.spec_id)
    if timing.is_file():
        selected.append(str(Path("metrics") / timing.name))
        trailers.extend(render_timing_trailers(load_timing_sidecar(timing, run_id=args.run_id or None)))
    paths = [*args.path, *[str(path) for path in terminal_paths(install, selected)]]
    return list(dict.fromkeys(paths)), trailers


# One authority for terminal CLI outcomes (BUG-NS-KIT-313). Argparse also uses 2.
# Input/build/telemetry-preparation refusals use 2 before assembly.
# Assembled disclosure/missing-trailer/staging/Git failures retain 1.
TERMINAL_EXIT_OK = 0
TERMINAL_EXIT_FAILURE = 1
TERMINAL_EXIT_PREASSEMBLY = 2


def validate_terminal_body(body: str, subject: str) -> None:
    """Refuse a repeated subject or a final paragraph shaped as Git trailers.

    The body is prose; generated and attribution trailers belong to the one
    final block. Folded trailer continuations count as part of that paragraph.
    """
    if not body:
        return
    if body.splitlines()[0].strip() == subject:
        raise ValueError("body first line repeats the generated subject")
    paragraph = re.split(r"\n[ \t]*\n", body)[-1].splitlines()
    seen = False
    for line in paragraph:
        if re.fullmatch(r"[A-Za-z0-9-]+[ \t]*:[ \t]*.*", line):
            seen = True
        elif not (seen and line[:1] in {" ", "\t"}):
            return
    if seen:
        raise ValueError("body last paragraph is trailer-shaped; body must not override the generated trailer block")


def main_commit_terminal(argv) -> int:
    """Assemble `chore: mark <ID> <outcome>` + body + one trailer block and commit explicit paths."""
    args = _terminal_parser(True).parse_args(argv)
    try:
        if not args.path:
            raise ValueError("missing required input(s): --path")
        subject = f"chore: mark {args.spec_id} {args.outcome}"
        body = Path(args.body_file).read_text().strip() if args.body_file else ""
        validate_terminal_body(body, subject)
        lines = build_terminal_trailers(args)
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return TERMINAL_EXIT_PREASSEMBLY
    message = subject + "\n\n"
    if body:
        message += body + "\n\n"
    message += "\n".join([*lines, *[a.strip() for a in args.attribution if a.strip()]]) + "\n"
    if not terminal_disclosure_matches('\n'.join(lines), message):
        print('Error: terminal disclosure is derived; body and attribution must not override it', file=sys.stderr)
        return TERMINAL_EXIT_FAILURE
    absent = missing_terminal_trailers(message)
    if absent:
        print("Error: assembled message is missing required trailer(s): " + ", ".join(absent), file=sys.stderr)
        return TERMINAL_EXIT_FAILURE
    # BUG313 input/body/trailer refusals above retain their original precedence
    # and exit codes. Qualification is the next gate, before telemetry or staging.
    try:
        from nightshift_verification.completion_policy import resolve_completion_spec, require_completion_qualification
        if args.outcome == 'done':
            completion_spec = resolve_completion_spec(Path(args.repo), args.spec_id)
            if completion_spec is not None:
                # SPEC-NS-KIT-343-002: the Done of a durable formal_only admission of this same
                # candidate HEAD is accepted; every other refusal is NS-RELEASE-QUALIFICATION as before.
                require_completion_qualification(completion_spec, args.outcome, formal_only='record')
        args.path, telemetry_trailers = prepare_terminal_telemetry(args)
        lines.extend(telemetry_trailers)
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return TERMINAL_EXIT_PREASSEMBLY
    # Rebuild the final block with the genuine observed telemetry, in the same
    # position as before; attribution can never override a derived disclosure.
    message = subject + "\n\n"
    if body:
        message += body + "\n\n"
    message += "\n".join([*lines, *[a.strip() for a in args.attribution if a.strip()]]) + "\n"
    if not terminal_disclosure_matches('\n'.join(lines), message):
        print('Error: terminal disclosure is derived; body and attribution must not override it', file=sys.stderr)
        return TERMINAL_EXIT_FAILURE
    absent = missing_terminal_trailers(message)
    if absent:
        print("Error: assembled message is missing required trailer(s): " + ", ".join(absent), file=sys.stderr)
        return TERMINAL_EXIT_FAILURE
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".msg", delete=False) as handle:
        handle.write(message)
        message_path = handle.name
    try:
        # Explicit paths only: stage the named paths (new report artifacts are untracked), then
        # commit exactly them so another session's staged files are never swept in.
        staged = subprocess.run(
            ["git", "-C", args.repo, "add", "-A", "--", *args.path],
            capture_output=True, text=True, check=False,
        )
        if staged.returncode != 0:
            sys.stderr.write(staged.stderr)
            return TERMINAL_EXIT_FAILURE
        result = subprocess.run(
            ["git", "-C", args.repo, "commit", "-F", message_path, "--", *args.path],
            capture_output=True, text=True, check=False,
        )
    finally:
        os.unlink(message_path)
    sys.stdout.write(result.stdout)
    if result.returncode != 0:
        sys.stderr.write(result.stderr)
        return TERMINAL_EXIT_FAILURE
    if args.run_id and args.install_dir:
        from telemetry_state import record_observed_terminal
        record_observed_terminal(Path(args.repo), args.install_dir, args.spec_id, args.run_id)
    return TERMINAL_EXIT_OK



def append_failure_ledger(ledger_path: Path, args, now: str, dry_run: bool) -> None:
    """Append a minimal failure record (matches metrics-schema.md minimal form)."""
    entry = {
        "timestamp": now,
        "status": args.status,
        "raw_status": None,
        "source_file": args.spec_file,
        "error_type": args.error_type,
        "description": args.error_desc,
        "details": {"spec_id": args.spec_id, "outcome": args.outcome},
        "spec_file": args.spec_file,
    }
    if dry_run:
        print(
            f"[dry-run] would append failure-ledger entry: {entry['error_type']}",
            file=sys.stderr,
        )
        return
    from telemetry_state import telemetry_path
    if Path(ledger_path).parent.name == "metrics":
        ledger_path = telemetry_path(Path(ledger_path).parent.parent, Path("metrics") / Path(ledger_path).name)
    existing = []
    if ledger_path.is_file():
        try:
            existing = json.loads(ledger_path.read_text()) or []
            if not isinstance(existing, list):
                existing = []
        except json.JSONDecodeError:
            existing = []
    existing.append(entry)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(json.dumps(existing, indent=2) + "\n")


def next_sequence(metrics_dir: Path, date: str) -> str:
    """Return a sequence above every occupied filename for this date."""
    if not metrics_dir.is_dir():
        return "001"
    prefix = re.compile(rf"^{re.escape(date)}_(\d+)_")
    occupied = (
        int(match.group(1))
        for path in metrics_dir.glob(f"{date}_*.yaml")
        if (match := prefix.match(path.name))
    )
    return f"{max(occupied, default=0) + 1:03d}"


from nightshift_verification.native_timing import metrics_write_lock as metrics_write_lock


def write_new_metrics_row(metrics_dir: Path, date: str, spec_id: str, metrics: dict, *, output_dir: Path | None = None) -> Path:
    """Publish a new row without ever opening an existing row for writing."""
    from telemetry_state import resolve_telemetry_directory
    path = Path(metrics_dir) / findings_ledger.FILENAME
    destination = output_dir if output_dir is not None else resolve_telemetry_directory(Path(metrics_dir))
    destination.mkdir(parents=True, exist_ok=True)
    if metrics.get("outcome") in {"done", "blocked"} or metrics.get("status") in {"completed", "blocked"}:
        # The same lock serializes new finding observations and actual terminal
        # metrics publication; no check-then-write window or nested ledger read.
        with findings_ledger.terminal_guard(path, spec_id, terminal_status=(
                "blocked" if metrics.get("outcome") == "blocked" or metrics.get("status") == "blocked" else "done")) as rows:
            projected = {**metrics, **findings_ledger.projection_from_rows(rows, spec_id)}
            return _publish_new_metrics_row(destination, date, spec_id, projected)
    projected = {**metrics, **findings_ledger.metrics_projection(path, spec_id)}
    return _publish_new_metrics_row(destination, date, spec_id, projected)


def _publish_new_metrics_row(metrics_dir: Path, date: str, spec_id: str, metrics: dict) -> Path:
    """Caller holds any required terminal finding guard and metrics writer lock."""
    contents = yaml.safe_dump(metrics, sort_keys=False)
    for _ in range(16):
        path = metrics_dir / f"{date}_{next_sequence(metrics_dir, date)}_{spec_id}.yaml"
        created = False
        try:
            with path.open("x", encoding="utf-8") as stream:
                created = True
                stream.write(contents)
            return path
        except FileExistsError:
            continue
        except OSError:
            if created:
                path.unlink(missing_ok=True)
            raise
    raise FileExistsError("metrics sequence remained occupied after 16 retries")


# ---------------------------------------------------------------------------
# Mark-commit mode (SPEC-086): emit metrics MECHANICALLY at the parent's
# main-side `chore: mark <id> done|blocked` commit, with zero agent-supplied
# args. SPEC-067's record_metrics still needed the agent to *invoke* it with
# run-only args at the end of a run — a droppable terminal step (audit 2026-06-14
# measured 1.6% capture). This path is invoked by hooks/post-commit so the agent
# is not in the loop. Everything is derived from git + the spec's report.
# ---------------------------------------------------------------------------

# BUG-018: the spec-ID family prefix is an explicit enumerated set, not a
# generic `[A-Z]+-` wildcard — a wildcard would risk matching an ordinary,
# non-lifecycle commit subject that happens to start with a capitalized
# word and a hyphen followed by digits, which the Gap Protocol's
# stop-immediately clause forbids. The three families below are this
# project's own documented spec-ID conventions (see `specs/_TEMPLATE.md`,
# `specs/_TEMPLATE-BUGFIX.md`, `specs/_TEMPLATE-NFR.md`); no other prefix
# (e.g. the one-off `FART-TEST-*` fixture ID) is a real spec-completion
# family, and none has ever appeared in a `chore: mark ... done|blocked`
# commit subject in this repo's history.
_MARK_COMMIT_ID = spec_id_grammar.COMMIT_ID_PATTERN
MARK_COMMIT_RE = re.compile(
    r"^chore: mark (" + _MARK_COMMIT_ID + r") (done|blocked)$"
)
# SPEC-256: a subject that clearly *intends* to be a mark-done/blocked commit — it
# begins with the strict prefix and names a terminal outcome word — but carries
# extra trailing content (e.g. the historical `— <reason>` suffix) must not be
# confused with an ordinary, unrelated commit. MARK_COMMIT_RE staying silent on
# those is correct (most commits aren't mark-commits at all); this near-miss
# pattern exists only to distinguish "not a mark-commit" from "a mark-commit
# whose subject drifted from the strict grammar" so the latter can fail loudly.
_MARK_COMMIT_NEAR_MISS_RE = re.compile(
    r"^chore: mark (" + _MARK_COMMIT_ID + r") (done|blocked)\b(.+)$"
)
# BUG-NS-KIT-139 R8: legacy bracketed subject, accepted only by --correct-commit (both IDs equal).
_LEGACY_BRACKETED_MARK_RE = re.compile(
    r"^\[(" + _MARK_COMMIT_ID + r")\] chore: mark (" + _MARK_COMMIT_ID + r") (done|blocked)$"
)
_BRACKETED_MARK_NEAR_MISS_RE = re.compile(
    r"^\[(" + _MARK_COMMIT_ID + r")\] chore: mark (" + _MARK_COMMIT_ID + r") (done|blocked)\b"
)
_REPORT_TESTS_RE = re.compile(r"[Tt]ests?\s+passed:?\s*(\d+)\s*/\s*(\d+)")


def _changed_files(repo: Path, ref: str) -> list[str]:
    """Files touched by a single commit (repo-relative paths)."""
    out = _run_git(repo, ["show", "--name-only", "--format=", ref])
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def find_in_progress_sha(repo: Path, spec_id: str, before: str) -> str:
    """Most-recent `chore: mark <spec_id> in_progress` commit at or before `before`."""
    out = _run_git(repo, ["log", "--format=%H %s", "-n", "1000", before])
    target = f"chore: mark {spec_id} in_progress"
    legacy = f"[{spec_id}] {target}"  # BUG-NS-KIT-139 R8: read-only legacy bracketed form
    for line in out.splitlines():
        sha, _, subj = line.partition(" ")
        if subj.strip() in (target, legacy):
            return sha
    return ""


def commit_iso(repo: Path, ref: str) -> str:
    """Committer date of `ref` in ISO-8601, or '' on failure."""
    return _run_git(repo, ["log", "-1", "--format=%cI", ref]) or ""


def commit_trailer(repo: Path, ref: str, key: str) -> str:
    """Return one Git trailer value from ``ref``, stripped."""
    return _run_git(
        repo,
        ["log", "-1", f"--format=%(trailers:key={key},valueonly,separator=)", ref],
    ).strip()


_NIGHTSHIFT_TRAILER_LINE_RE = re.compile(r"(?m)^(Nightshift-[A-Za-z0-9-]+):\s*\S")
_RECOGNIZED_TRAILER_KEY_RE = re.compile(r"(?m)^(Nightshift-[A-Za-z0-9-]+):")


def detect_dropped_nightshift_trailers(repo: Path, ref: str) -> list[str]:
    """Return `Nightshift-*` keys that appear, trailer-shaped, in the raw commit
    body of ``ref`` but that git's own trailer parser did NOT recognize (BUG-017).

    Git's trailer machinery only treats the last blank-line-delimited paragraph
    of a commit message as trailers, and only when every line in that paragraph
    is trailer-shaped. A second trailer-shaped paragraph appended after the
    `Nightshift-*` block (e.g. a separate `Co-Authored-By`/`Claude-Session`
    block), or free-form prose glued directly onto the `Nightshift-*` block with
    no blank line, both silently defeat that recognition. This is a read-only
    diagnostic: it never fixes or rewrites the commit, it only lets a caller
    report the mismatch instead of silently treating it as "trailer absent."
    """
    body = _run_git(repo, ["log", "-1", "--format=%B", ref])
    raw_keys = set(_NIGHTSHIFT_TRAILER_LINE_RE.findall(body))
    if not raw_keys:
        return []
    recognized_text = _run_git(
        repo, ["log", "-1", "--format=%(trailers:only,unfold)", ref]
    )
    recognized_keys = set(_RECOGNIZED_TRAILER_KEY_RE.findall(recognized_text))
    return sorted(raw_keys - recognized_keys)


def _bounded_int(value: str, default: int = 0) -> int:
    """Parse a non-negative integer trailer, using ``default`` when malformed."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _committed_verdict(repo: Path, spec_id: str, mark_commit: str):
    """Parsed `reports/<spec_id>/verifier-verdict.json` as committed at ``mark_commit``, or None."""
    candidates = []
    for path in _changed_files(repo, mark_commit):
        if "/specs/" in path and path.endswith(".md"):
            root = path.rsplit("/specs/", 1)[0]
            candidates.append(f"{root}/reports/{spec_id}/verifier-verdict.json")
    candidates += [
        f"canonical/reports/{spec_id}/verifier-verdict.json",
        f".nightshift/reports/{spec_id}/verifier-verdict.json",
    ]
    for candidate in dict.fromkeys(candidates):
        text = _run_git(repo, ["show", f"{mark_commit}:{candidate}"])
        if not text:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("spec_id") in (None, spec_id):
            return data
    return None


def derive_resolution(
    repo: Path,
    spec_id: str,
    mark_commit: str,
    in_progress_sha: str,
    final_outcome: str,
    trailer_commit: str | None = None,
) -> dict:
    """Derive the parent-authoritative kickoff resolution from git history.

    The in-progress commit is the stable run identity. Repeated blocked/done
    transitions for that run become ordered attempts, so a later recovery does
    not overwrite or fragment the original kickoff outcome.
    """
    run_id = in_progress_sha or (
        _run_git(repo, ["rev-parse", mark_commit]) or mark_commit
    )
    history_range = f"{run_id}..{mark_commit}" if in_progress_sha else mark_commit
    history = _run_git(repo, ["log", "--reverse", "--format=%H%x09%s", history_range])
    transitions = []
    for line in history.splitlines():
        sha, _, subject = line.partition("\t")
        match = MARK_COMMIT_RE.match(subject)
        if match and match.group(1) == spec_id:
            transitions.append((sha, match.group(2)))
    current_sha = _run_git(repo, ["rev-parse", mark_commit]) or mark_commit
    current_index = next(
        (i for i, (sha, _) in enumerate(transitions) if sha == current_sha),
        len(transitions) - 1,
    )
    prior_outcome = transitions[current_index - 1][1] if current_index > 0 else "none"
    stage = "recovery" if any(
        outcome == "blocked" for _, outcome in transitions[:current_index]
    ) else "kickoff_gate"

    default_evidence = "pass" if final_outcome == "done" else "unknown"
    evidence_commit = trailer_commit or mark_commit
    evidence_keys = {
        "report_exists": "Nightshift-Evidence-Report",
        "tests_passed": "Nightshift-Evidence-Tests",
        "code_changed": "Nightshift-Evidence-Code",
        "acs_covered": "Nightshift-Evidence-ACs",
    }
    evidence_gate = {}
    raw_evidence = {
        field: commit_trailer(repo, evidence_commit, trailer_key).lower()
        for field, trailer_key in evidence_keys.items()
    }
    raw_verifier = commit_trailer(
        repo, evidence_commit, "Nightshift-Evidence-Verifier"
    ).lower()
    # BUG-NS-KIT-139 R6: a done commit with no evidence trailer at all no longer defaults to
    # pass; the evidence comes from the committed verifier verdict, else it is unknown.
    evidence_source = "trailers"
    verdict_fields: dict = {}
    if final_outcome == "done" and not raw_verifier and not any(raw_evidence.values()):
        verdict = _committed_verdict(repo, spec_id, mark_commit)
        if verdict is None:
            evidence_source, default_evidence = "none", "unknown"
        else:
            evidence_source, default_evidence = "verdict", "unknown"
            verdict_fields["verifier"], verdict_fields["acs_covered"] = verdict_evidence(verdict)
    for field in evidence_keys:
        value = raw_evidence[field]
        evidence_gate[field] = (
            value if value in EVIDENCE_RESULT_ENUM else default_evidence
        )
    if "acs_covered" in verdict_fields:
        evidence_gate["acs_covered"] = verdict_fields["acs_covered"]
    verifier_verdict = raw_verifier or verdict_fields.get("verifier", "")
    evidence_gate["verifier"] = (
        verifier_verdict
        if verifier_verdict in VERIFIER_EVIDENCE_RESULT_ENUM
        else "absent"
    )

    blocker_class = commit_trailer(
        repo, evidence_commit, "Nightshift-Blocker-Class"
    ).lower()
    blocker_scope = commit_trailer(
        repo, evidence_commit, "Nightshift-Blocker-Scope"
    ).lower()
    blocker_class = blocker_class if blocker_class in BLOCKER_CLASS_ENUM else (
        "none" if final_outcome == "done" else "unknown"
    )
    blocker_scope = blocker_scope if blocker_scope in BLOCKER_SCOPE_ENUM else (
        "none" if final_outcome == "done" else "unknown"
    )
    unblock_attempts = _bounded_int(
        commit_trailer(repo, evidence_commit, "Nightshift-Unblock-Attempts")
    )
    unblock_limit = _bounded_int(
        commit_trailer(repo, evidence_commit, "Nightshift-Unblock-Limit")
    )
    unblock_rung = _bounded_int(
        commit_trailer(repo, evidence_commit, "Nightshift-Unblock-Rung")
    )
    scope_check = commit_trailer(
        repo, evidence_commit, "Nightshift-Scope-Check"
    ).lower()
    scope_check = scope_check if scope_check in SCOPE_CHECK_ENUM else "absent"

    started = datetime.fromisoformat(commit_iso(repo, run_id).replace("Z", "+00:00"))
    completed = datetime.fromisoformat(
        commit_iso(repo, mark_commit).replace("Z", "+00:00")
    )
    resolution = {
        "run_id": run_id,
        "stage": stage,
        "attempt": current_index + 1,
        "prior_outcome": prior_outcome,
        "final_outcome": final_outcome,
        "evidence_gate": evidence_gate,
        "blocker_class": blocker_class,
        "blocker_scope": blocker_scope,
        "scope_check": scope_check,
        "unblock_attempts": unblock_attempts,
        "unblock_limit": unblock_limit,
        "automatic_unblock_succeeded": (
            final_outcome == "done"
            and prior_outcome == "none"
            and unblock_attempts > 0
        ),
        "later_session_required": stage == "recovery",
        "resolution_latency_s": max(0.0, (completed - started).total_seconds()),
    }
    kind = commit_trailer(repo, evidence_commit, "Nightshift-Resolution-Kind").lower()
    if kind == "implementer-assessed-blocked":
        resolution.update(resolution_kind=kind, recovery_source="implementer_blocked",
                          verifier_dispatches=0, verifier_samples=0, verified_delivery=False)
        evidence_gate.update(verifier="absent", acs_covered="unknown")
    if evidence_source != "trailers":
        resolution["evidence_source"] = evidence_source
    if 1 <= unblock_rung <= 5:
        resolution["unblock_rung"] = unblock_rung
    # BUG-NS-KIT-107 R3: the merged revision, only when the trailer is present, so rows
    # for older commits keep their exact shape.
    merged = commit_trailer(repo, evidence_commit, "Nightshift-Merged-Revision").lower()
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", merged):
        resolution["merged_revision"] = merged
    return resolution


def derive_local_resolution(
    store,
    spec_id: str,
    run_id: str,
    *,
    evidence_gate: dict[str, str] | None = None,
) -> dict:
    """Derive kickoff resolution from one durable private-local lifecycle event.

    This is the local-event counterpart to :func:`derive_resolution`. It intentionally
    accepts an existing ``StatusStore`` instance so attribution never consults Git history.
    """
    events = [
        event
        for event in store.get_run_history(spec_id, run_id)
        if event.get("source") == "private-local-coordinator"
    ]
    if not events:
        raise ValueError(f"no durable lifecycle events for {spec_id} run {run_id}")
    started = next((event for event in events if event.get("status") == "in_progress"), None)
    terminal = next(
        (event for event in reversed(events) if event.get("status") in {"done", "blocked"}),
        None,
    )
    if started is None:
        raise ValueError(f"run {run_id} has no durable in_progress event")
    if terminal is None:
        raise ValueError(f"run {run_id} has not reached a terminal state")
    final_outcome = str(terminal["status"])
    payload = terminal.get("payload") or {}
    default_evidence = "pass" if final_outcome == "done" else "unknown"
    supplied = evidence_gate or payload.get("evidence_gate") or {}
    evidence = {
        key: supplied.get(key, default_evidence)
        if supplied.get(key, default_evidence) in EVIDENCE_RESULT_ENUM
        else default_evidence
        for key in ("report_exists", "tests_passed", "code_changed", "acs_covered")
    }
    verifier_verdict = supplied.get("verifier", "absent")
    evidence["verifier"] = (
        verifier_verdict
        if verifier_verdict in VERIFIER_EVIDENCE_RESULT_ENUM
        else "absent"
    )
    started_at = datetime.fromisoformat(str(started["created_at"]).replace("Z", "+00:00"))
    completed_at = datetime.fromisoformat(str(terminal["created_at"]).replace("Z", "+00:00"))
    unblock_attempts = _bounded_int(str(payload.get("unblock_attempts", 0)))
    unblock_limit = _bounded_int(str(payload.get("unblock_limit", 0)))
    return {
        "run_id": run_id,
        "stage": str(payload.get("stage") or "kickoff_gate"),
        "attempt": _bounded_int(str(payload.get("attempt", 1)), default=1),
        "prior_outcome": str(payload.get("prior_outcome") or "none"),
        "final_outcome": final_outcome,
        "evidence_gate": evidence,
        "blocker_class": str(payload.get("blocker_class") or ("none" if final_outcome == "done" else "unknown")),
        "blocker_scope": str(payload.get("blocker_scope") or ("none" if final_outcome == "done" else "unknown")),
        "unblock_attempts": unblock_attempts,
        "unblock_limit": unblock_limit,
        "automatic_unblock_succeeded": final_outcome == "done" and unblock_attempts > 0,
        "later_session_required": str(payload.get("stage") or "kickoff_gate") == "recovery",
        "resolution_latency_s": max(0.0, (completed_at - started_at).total_seconds()),
    }


def derive_git_span(repo: Path, base: str, head: str, scope: str = "") -> dict:
    """Like derive_git() but diffs base..head (the real spec work span), optionally
    scoped to a directory, and reads the commit identity from `head` rather than HEAD.
    Falls back to `git show head` when no base is known."""
    commit_hash = _run_git(repo, ["log", "-1", "--format=%H", head]) or head
    commit_message = _run_git(repo, ["log", "-1", "--format=%s", head]) or "unknown"
    files_changed = lines_added = lines_removed = 0
    if base:
        args = ["diff", "--numstat", f"{base}..{head}"]
        if scope:
            args += ["--", scope]
        numstat = _run_git(repo, args)
    else:
        numstat = _run_git(repo, ["show", "--numstat", "--format=", head])
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        added, removed, _path = parts
        files_changed += 1
        if added.isdigit():
            lines_added += int(added)
        if removed.isdigit():
            lines_removed += int(removed)
    return {
        "commit_hash": commit_hash,
        "commit_message": commit_message,
        "files_changed": files_changed,
        "lines_added": lines_added,
        "lines_removed": lines_removed,
    }


def parse_report_tests(reports_dir: Path, spec_id: str) -> tuple[int, int]:
    """Best-effort (total, passed) from the newest report naming this spec.
    Returns (0, 0) if no machine-readable `Tests passed: X/Y` line is found —
    a present-but-coarse row beats an absent one (audit R1)."""
    if not reports_dir.is_dir():
        return (0, 0)
    candidates = sorted(reports_dir.glob(f"*{spec_id}*.md"), reverse=True)
    for rep in candidates:
        try:
            m = _REPORT_TESTS_RE.search(rep.read_text())
        except OSError:
            continue
        if m:
            return (int(m.group(2)), int(m.group(1)))  # (total, passed)
    return (0, 0)


def _metrics_candidate_paths(metrics_dir: Path, pattern: str) -> list[Path]:
    from telemetry_state import telemetry_roots
    directory = Path(metrics_dir)
    roots = telemetry_roots(directory.parent, "metrics") if directory.name == "metrics" else [directory]
    return sorted({path for root in roots for path in root.glob(pattern)})


def existing_metrics_for_commit(metrics_dir: Path, spec_id: str, commit_hash: str) -> bool:
    """Idempotency guard: True if a metrics file for this spec already records this
    commit hash — so a re-fired hook (or an agent that already emitted richly) is
    not clobbered/duplicated."""
    for f in _metrics_candidate_paths(metrics_dir, f"*_{spec_id}.yaml"):
        try:
            data = yaml.safe_load(f.read_text())
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(data, dict) and (data.get("commit") or {}).get("hash") == commit_hash:
            return True
    return False


def existing_metrics_for_run_id(metrics_dir: Path, spec_id: str, run_id: str) -> bool:
    """An explicit stable run identity is written only once for a spec."""
    for path in _metrics_candidate_paths(metrics_dir, f"*_{spec_id}.yaml"):
        try:
            data = yaml.safe_load(path.read_text())
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(data, dict) and data.get("run_id") == run_id:
            return True
    return False


def metrics_paths_for_commit(metrics_dir: Path, spec_id: str, commit_hash: str) -> list[Path]:
    """Return every metrics row bound to one terminal commit identity."""
    paths = []
    for path in _metrics_candidate_paths(metrics_dir, f"*_{spec_id}.yaml"):
        try:
            data = yaml.safe_load(path.read_text())
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(data, dict) and (data.get("commit") or {}).get("hash") == commit_hash:
            paths.append(path)
    return paths


def derive_block_reason(spec_file: Path) -> str:
    """Pull a 'Block Reason' line from the spec body for the failure ledger, if present."""
    try:
        text = spec_file.read_text()
    except OSError:
        return ""
    m = re.search(r"(?im)^.*?block\s*reason[:\s]+(.+)$", text)
    return m.group(1).strip()[:200] if m else ""


def main_mark_commit(argv) -> int:
    """Derive + emit a metrics row from a `chore: mark <id> done|blocked` commit.

    No-ops (exit 0) on any commit that is not a mark-done/blocked at all, or that
    cannot be routed to an install. Idempotent. On a NEAR-MISS subject — one that
    begins with the strict `chore: mark <spec-id> ` prefix and names a terminal
    outcome word but carries extra trailing content (SPEC-256/R2) — returns exit
    code 2 with a diagnostic on stderr instead of silently no-op'ing, so a drifted
    subject is never mistaken for "nothing to do here." Never raises. The
    hooks/post-commit caller invokes this with `|| true` and no steps after it, so
    a non-zero return here never aborts the commit or any later hook logic.
    """
    p = argparse.ArgumentParser(description="Emit metrics from a mark-done/blocked commit.")
    p.add_argument("--mark-commit", required=True, help="commit SHA (e.g. HEAD)")
    p.add_argument("--repo", default=".")
    p.add_argument("--events-file", default="", help="Run events JSONL used for measured phase timing")
    p.add_argument("--run-id", default="", help="Stable run id required with --events-file")
    p.add_argument("--model", default="")
    p.add_argument("--harness", default="")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)

    repo = Path(args.repo)
    subject = _run_git(repo, ["log", "-1", "--format=%s", args.mark_commit])
    m = MARK_COMMIT_RE.match(subject)
    if not m:
        near_miss = _MARK_COMMIT_NEAR_MISS_RE.match(subject) or _BRACKETED_MARK_NEAR_MISS_RE.match(subject)
        if near_miss:
            print(
                "[mark-commit] ERROR: subject looks like a mark-done/blocked commit "
                f"but does not match the required grammar: {subject!r}\n"
                "  Expected exactly: 'chore: mark <spec-id> done' or "
                "'chore: mark <spec-id> blocked' (no suffix — put any reason in the "
                "commit body).",
                file=sys.stderr,
            )
            return 2
        return 0  # not a mark-done/blocked commit — silent no-op (the common case)
    spec_id, mark_word = m.group(1), m.group(2)
    outcome = mark_word  # done | blocked
    status = "completed" if mark_word == "done" else "blocked"

    # Route to the install from the spec file changed in this commit.
    spec_rel = next(
        (f for f in _changed_files(repo, args.mark_commit)
         if "/specs/" in f and f.endswith(".md")),
        "",
    )
    if not spec_rel:
        return 0  # cannot route without a spec file in the commit
    repo_root = _repo_root(repo)
    if not repo_root:
        print(
            f"[mark-commit] ERROR: cannot resolve git repository root for --repo {args.repo!r} "
            "(git rev-parse --show-toplevel failed).",
            file=sys.stderr,
        )
        return 2
    spec_path = Path(repo_root) / spec_rel
    install_dir = spec_path.parent.parent          # <install>/specs/X.md -> <install>
    metrics_dir = install_dir / "metrics"
    from telemetry_state import state_root
    postcommit_metrics = state_root(install_dir) / "metrics"
    config_path = install_dir / "config.yaml"
    reports_dir = install_dir / "reports"

    commit_hash = _run_git(repo, ["rev-parse", args.mark_commit]) or args.mark_commit
    if not args.dry_run and existing_metrics_for_commit(metrics_dir, spec_id, commit_hash):
        print(f"[mark-commit] metrics already recorded for {spec_id} @ {commit_hash[:8]}")
        return 0

    in_progress_sha = find_in_progress_sha(repo, spec_id, args.mark_commit)
    started_at = commit_iso(repo, in_progress_sha) if in_progress_sha else commit_iso(repo, args.mark_commit)
    completed_at = commit_iso(repo, args.mark_commit)
    observed_run = args.run_id or commit_trailer(repo, args.mark_commit, "Nightshift-Run-ID")
    if observed_run:
        from status_store import StatusStore
        history = StatusStore.for_specs_dir(install_dir / "specs").get_run_history(spec_id, observed_run)
        started = next((row for row in history if row['status'] == 'in_progress'), None)
        if started is not None:
            started_at = started['created_at']
    # Prefer authoritative validation.json (SPEC-092) over best-effort report-parsing.
    vjson = metrics_dir / f"{spec_id}.validation.json"
    lint_errors = type_errors = 0
    build_pass = True
    if vjson.is_file():
        try:
            v = json.loads(vjson.read_text())
            tests_total = int(v.get("tests_total", 0))
            tests_passed = int(v.get("tests_passed", 0))
            lint_errors = int(v.get("lint_errors", 0))
            type_errors = int(v.get("type_errors", 0))
            build_pass = bool(v.get("build_pass", True))
        except (OSError, json.JSONDecodeError, ValueError):
            tests_total, tests_passed = parse_report_tests(reports_dir, spec_id)
    else:
        tests_total, tests_passed = parse_report_tests(reports_dir, spec_id)
    git = derive_git_span(repo, in_progress_sha, args.mark_commit, scope=str(install_dir))
    # Model attribution (audit F3): the parent MAY add a `Nightshift-Model: <id>` trailer
    # to the mark-done commit so the row is model-attributed. The hook can't otherwise
    # know which model ran. Best-effort: precedence trailer > --model > config > "unknown".
    model_trailer = _run_git(
        repo,
        ["log", "-1", "--format=%(trailers:key=Nightshift-Model,valueonly,separator=)", args.mark_commit],
    ).strip()
    cfg = derive_config(config_path, model_override=args.model or model_trailer, harness_override=args.harness)

    resolution = derive_resolution(
        repo,
        spec_id,
        args.mark_commit,
        in_progress_sha,
        outcome,
    )
    blocker_class = str(resolution.get("blocker_class") or "unknown")

    # BUG-017 R3: never silently absorb a Nightshift-* trailer that's present in
    # the commit body but that git's own trailer parser failed to recognize
    # (e.g. a second trailer-shaped paragraph, or prose glued onto the block
    # with no blank line) into a default/absent value without surfacing it.
    dropped_trailers = detect_dropped_nightshift_trailers(repo, args.mark_commit)
    if dropped_trailers:
        print(
            "[mark-commit] WARNING (BUG-017): commit body contains Nightshift-* "
            "trailer-shaped line(s) that git's trailer parser did not recognize: "
            f"{', '.join(dropped_trailers)}. This usually means a second "
            "trailer-shaped paragraph follows the Nightshift-* block (git only "
            "reads the LAST paragraph), or free-form prose is glued directly onto "
            "it with no blank line. The metrics row below will reflect these as "
            "absent/default, not their true declared values.",
            file=sys.stderr,
        )
    ns = SimpleNamespace(
        spec_id=spec_id,
        spec_file=spec_rel,
        started_at=started_at,
        completed_at=completed_at,
        status=status,
        outcome=outcome,
        domain="code",
        execution_mode="sequential",
        files_read=0,
        knowledge_used=0,
        tests_total=tests_total,
        tests_passed=tests_passed,
        review_cycles=1,
        build_pass=build_pass,
        lint_errors=lint_errors,
        type_errors=type_errors,
        completion_score=1.0 if status == "completed" else 0.0,
        patterns_written=0,
        patterns_injected=0,
        patterns_cited=0,
        error_phase="validation",
        error_type="" if status == "completed" else "run_blocked",
        error_desc="" if status == "completed" else (derive_block_reason(spec_path) or f"Spec {spec_id} marked blocked"),
        error_root_cause="",
        error_suggestion="",
        failure_category="" if status == "completed" else (
            blocker_class if blocker_class in FAILURE_CATEGORY_ENUM else "unknown"
        ),
    )

    metrics = build_metrics(ns, git, cfg)
    metrics["resolution"] = resolution
    if observed_run:
        metrics["run_id"] = observed_run
        from loop_events import open_run_log
        actual_events = open_run_log(install_dir, observed_run).read_all()
        apply_phase_measurements(metrics, derive_phase_measurements(actual_events, observed_run, spec_id), observed_run)
        apply_token_measurements(metrics, derive_token_measurements(actual_events, observed_run, spec_id))
    apply_verification_instrumentation(
        metrics,
        merge_timing(
            load_timing_sidecar(timing_sidecar_path(metrics_dir, spec_id), run_id=observed_run or None),
            parse_timing_trailers(repo, args.mark_commit),
        ),
        derive_project(install_dir.parent),
    )
    if observed_run:
        from timing_observations import observe_lane, apply_lane_fallback
        lane = next((row for row in reversed(actual_events) if row.get('event') in {'lane_recorded', 'lane_timing_recorded'} and row.get('spec_id') == spec_id), {})
        apply_lane_fallback(metrics, observe_lane(install_dir, observed_run, spec_id,
            worker_wall_s=lane.get('worker_wall_s', UNAVAILABLE) if lane.get('worker_wall_s_measurement_state') != 'derived' else UNAVAILABLE,
            verifier_wall_s=lane.get('verifier_wall_s', UNAVAILABLE) if lane.get('verifier_wall_s_measurement_state') != 'derived' else UNAVAILABLE))
    date = completed_at[:10] if len(completed_at) >= 10 else "0000-00-00"

    if args.dry_run:
        try:
            findings_ledger.require_terminal_clear(metrics_dir / findings_ledger.FILENAME, spec_id, terminal_status=outcome)
            metrics.update(findings_ledger.metrics_projection(metrics_dir / findings_ledger.FILENAME, spec_id))
        except (OSError, findings_ledger.FindingsError) as exc:
            print(f"[mark-commit] ERROR: {exc}", file=sys.stderr)
            return 2
        print(yaml.safe_dump(metrics, sort_keys=False))
        if status != "completed":
            print(f"[dry-run] would append failure-ledger entry for {spec_id}", file=sys.stderr)
        return 0

    try:
        with metrics_write_lock(metrics_dir):
            if existing_metrics_for_commit(metrics_dir, spec_id, commit_hash):
                print(f"[mark-commit] metrics already recorded for {spec_id} @ {commit_hash[:8]}")
                return 0
            out_path = write_new_metrics_row(metrics_dir, date, spec_id, metrics, output_dir=postcommit_metrics)
            if status != "completed":
                now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                append_failure_ledger(postcommit_metrics / "failure-ledger.json", ns, now, dry_run=False)
    except (OSError, TimeoutError, findings_ledger.FindingsError) as exc:
        print(f"[mark-commit] ERROR: metrics emission failed: {exc}", file=sys.stderr)
        return 2
    print(f"[mark-commit] wrote {out_path}")
    if status != "completed":
        print(f"[mark-commit] appended failure-ledger entry for {spec_id}")
    return 0


def main_correct_commit(argv) -> int:
    """Re-emit corrected trailers into one existing terminal metrics row.

    This is deliberately separate from mark-commit mode: hooks only invoke the
    latter, while a correction must be an explicit operator action on a
    non-terminal correction commit.
    """
    p = argparse.ArgumentParser(description="Correct one terminal metrics row without rewriting Git history.")
    p.add_argument("--correct-commit", required=True, help="SHA of the original terminal mark commit")
    p.add_argument("--repo", default=".")
    args = p.parse_args(argv)

    repo = Path(args.repo)
    bad_subject = _run_git(repo, ["log", "-1", "--format=%s", args.correct_commit])
    bad_match = MARK_COMMIT_RE.match(bad_subject)
    if bad_match:
        spec_id, outcome = bad_match.group(1), bad_match.group(2)
    else:
        legacy = _LEGACY_BRACKETED_MARK_RE.match(bad_subject)
        if not legacy or legacy.group(1) != legacy.group(2):
            print("Error: --correct-commit must name a terminal chore: mark <spec-id> done|blocked commit.", file=sys.stderr)
            return 2
        spec_id, outcome = legacy.group(1), legacy.group(3)
    bad_commit = _run_git(repo, ["rev-parse", args.correct_commit]) or args.correct_commit

    correction_commit = _run_git(repo, ["rev-parse", "HEAD"])
    correction_subject = _run_git(repo, ["log", "-1", "--format=%s", "HEAD"])
    if MARK_COMMIT_RE.match(correction_subject) or _LEGACY_BRACKETED_MARK_RE.match(correction_subject):
        print(
            "Error: correction commit subject must not match MARK_COMMIT_RE; "
            "use a distinct correction subject so it cannot create another terminal transition.",
            file=sys.stderr,
        )
        return 2

    spec_rel = next(
        (path for path in _changed_files(repo, bad_commit)
         if "/specs/" in path and path.endswith(".md")),
        "",
    )
    if not spec_rel:
        print("Error: original terminal commit has no changed spec file to route its metrics row.", file=sys.stderr)
        return 2
    repo_root = _repo_root(repo)
    if not repo_root:
        print(
            f"Error: cannot resolve git repository root for --repo {args.repo!r} "
            "(git rev-parse --show-toplevel failed).",
            file=sys.stderr,
        )
        return 2
    install_dir = (Path(repo_root) / spec_rel).parent.parent
    metrics_dir = install_dir / "metrics"
    rows = metrics_paths_for_commit(metrics_dir, spec_id, bad_commit)
    if len(rows) != 1:
        print(
            f"Error: expected exactly one metrics row for {spec_id} @ {bad_commit[:8]}, found {len(rows)}.",
            file=sys.stderr,
        )
        return 2

    row_path = rows[0]
    try:
        metrics = yaml.safe_load(row_path.read_text())
    except (OSError, yaml.YAMLError) as exc:
        print(f"Error: cannot read metrics row {row_path}: {exc}", file=sys.stderr)
        return 2
    if not isinstance(metrics, dict):
        print(f"Error: metrics row {row_path} is not a YAML mapping.", file=sys.stderr)
        return 2

    in_progress_sha = find_in_progress_sha(repo, spec_id, bad_commit)
    metrics["resolution"] = derive_resolution(
        repo,
        spec_id,
        bad_commit,
        in_progress_sha,
        outcome,
        trailer_commit=correction_commit,
    )
    from validate_metrics import validate_metrics_data

    errors = validate_metrics_data(metrics)
    if errors:
        print("Error: corrected metrics row would remain invalid: " + "; ".join(errors), file=sys.stderr)
        return 2
    row_path.write_text(yaml.safe_dump(metrics, sort_keys=False))
    print(f"[correct-commit] corrected {row_path} from {correction_commit[:8]}")
    return 0


def main_verify_amend_head(argv) -> int:
    """Hard-stop an amend if the branch tip changed after the caller's commit."""
    p = argparse.ArgumentParser(description="Require the captured branch tip before git commit --amend.")
    p.add_argument("--verify-amend-head", required=True, help="exact 40-character SHA captured after the caller's commit")
    p.add_argument("--repo", default=".")
    args = p.parse_args(argv)

    if not re.fullmatch(r"[0-9a-f]{40}", args.verify_amend_head):
        print("Error: --verify-amend-head must be the exact 40-character captured SHA.", file=sys.stderr)
        return 2
    current = _run_git(Path(args.repo), ["rev-parse", "HEAD"])
    if current != args.verify_amend_head:
        print(
            "Refusing git commit --amend: HEAD no longer matches this session's captured commit. "
            "Do not rewrite shared history; create a separate correction commit and run "
            "record_metrics.py --correct-commit <bad-terminal-sha>.",
            file=sys.stderr,
        )
        return 2
    return 0


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Emit one schema-valid Nightshift metrics file.")
    p.add_argument("--spec-id", required=True)
    p.add_argument("--spec-file", required=True)
    p.add_argument(
        "--status",
        required=True,
        # SPEC-130: aliases accepted here are normalized to STATUS_ENUM at emission
        choices=sorted(STATUS_ENUM | set(STATUS_ALIASES)),
    )
    p.add_argument("--outcome", required=True, choices=sorted(OUTCOME_ENUM))
    p.add_argument("--started-at", required=True)
    p.add_argument("--completed-at", required=True)
    p.add_argument("--tests-total", type=int, default=0)
    p.add_argument("--tests-passed", type=int, default=0)
    p.add_argument("--lint-errors", type=int, default=0)
    p.add_argument("--type-errors", type=int, default=0)
    p.add_argument("--build-pass", default="true", choices=["true", "false"])
    p.add_argument("--review-cycles", type=int, default=1)
    p.add_argument("--completion-score", type=float, default=1.0)
    p.add_argument("--files-read", type=int, default=0)
    p.add_argument("--knowledge-used", type=int, default=0)
    p.add_argument("--patterns-written", type=int, default=0)
    p.add_argument("--patterns-injected", type=int, default=0)
    p.add_argument("--patterns-cited", type=int, default=0)
    p.add_argument("--model", default="", help="Override config runtime.model (the model running the loop)")
    p.add_argument("--harness", default="", help="Override config runtime.harness")
    p.add_argument("--domain", default="code")
    p.add_argument("--execution-mode", default="sequential")
    p.add_argument("--error-phase", default="")
    p.add_argument("--error-type", default="")
    p.add_argument("--error-desc", default="")
    p.add_argument("--error-root-cause", default="")
    p.add_argument("--error-suggestion", default="")
    p.add_argument("--failure-category", choices=sorted(FAILURE_CATEGORY_ENUM), default="")
    p.add_argument("--ordinary-wait-category", choices=sorted(ORDINARY_WAIT_CATEGORY_ENUM))
    p.add_argument("--missing-capability", choices=sorted(MISSING_CAPABILITY_ENUM))
    p.add_argument("--metrics-dir", default=".nightshift/metrics")
    p.add_argument("--config", default=".nightshift/config.yaml")
    p.add_argument("--repo", default=".")
    p.add_argument("--events-file", default="", help="Run events JSONL used for measured phase timing")
    p.add_argument("--run-id", default="", help="Stable run id required with --events-file")
    p.add_argument("--dry-run", action="store_true")
    return p.parse_args(argv)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--correct-commit" in argv:
        return main_correct_commit(argv)
    if "--verify-amend-head" in argv:
        return main_verify_amend_head(argv)
    if "--mark-commit" in argv:
        return main_mark_commit(argv)
    if "--commit-terminal" in argv:
        return main_commit_terminal(argv)
    if "--render-terminal-trailers" in argv:
        return main_render_terminal_trailers(argv)
    if "--record-timing" in argv:
        return main_record_timing(argv)
    if "--render-timing-trailers" in argv:
        return main_render_timing_trailers(argv)

    args = parse_args(argv)
    args.build_pass = args.build_pass == "true"
    # SPEC-130: normalize once at entry; build_metrics picks up status_raw.
    args.status, args.status_raw = normalize_status(args.status)

    if args.outcome == "blocked" and not args.failure_category:
        if args.error_type in FAILURE_CATEGORY_ENUM:
            args.failure_category = args.error_type
        else:
            print(
                "Error: blocked metrics require --failure-category from the controlled vocabulary",
                file=sys.stderr,
            )
            return 2

    if bool(args.ordinary_wait_category) != bool(args.missing_capability):
        p_error = "ordinary evidence waits require both --ordinary-wait-category and --missing-capability"
        print(f"Error: {p_error}", file=sys.stderr)
        return 2

    if args.status != "completed" and not (args.error_type and args.error_desc):
        print(
            f"Error: status '{args.status}' requires --error-type and --error-desc "
            "(the failure path must be recorded, not invisible).",
            file=sys.stderr,
        )
        return 2

    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    date = args.completed_at[:10] if len(args.completed_at) >= 10 else "0000-00-00"

    git = derive_git(Path(args.repo))
    cfg = derive_config(Path(args.config), model_override=args.model, harness_override=args.harness)
    metrics = build_metrics(args, git, cfg)
    if args.events_file or args.run_id:
        if not (args.events_file and args.run_id):
            print("Error: --events-file and --run-id must be supplied together", file=sys.stderr)
            return 2
        run_events = load_events(Path(args.events_file))
        apply_phase_measurements(
            metrics, derive_phase_measurements(run_events, args.run_id, args.spec_id), args.run_id
        )
        # SPEC-298: token telemetry is optional-additive; a run with no
        # token_usage events yields an explicit unavailable aggregate, not
        # zero counts (R4). Legacy rows that never reach this branch have
        # no `token_usage` key at all and remain valid.
        apply_token_measurements(
            metrics, derive_token_measurements(run_events, args.run_id, args.spec_id)
        )

    metrics_dir = Path(args.metrics_dir)
    apply_verification_instrumentation(
        metrics,
        load_timing_sidecar(timing_sidecar_path(metrics_dir, args.spec_id), run_id=args.run_id or None),
        derive_project(Path(args.repo)),
    )
    if args.run_id:
        from timing_observations import observe_lane, apply_lane_fallback
        apply_lane_fallback(metrics, observe_lane(Path(args.metrics_dir).parent, args.run_id, args.spec_id))
    if args.dry_run:
        try:
            if args.outcome in {"done", "blocked"} or args.status in {"completed", "blocked"}:
                findings_ledger.require_terminal_clear(metrics_dir / findings_ledger.FILENAME, args.spec_id, terminal_status=args.outcome)
            metrics.update(findings_ledger.metrics_projection(metrics_dir / findings_ledger.FILENAME, args.spec_id))
        except (OSError, findings_ledger.FindingsError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(yaml.safe_dump(metrics, sort_keys=False))
        if args.status != "completed":
            append_failure_ledger(metrics_dir / "failure-ledger.json", args, now, True)
    else:
        try:
            with metrics_write_lock(metrics_dir):
                if args.run_id and existing_metrics_for_run_id(metrics_dir, args.spec_id, args.run_id):
                    print(f"Metrics already recorded for {args.spec_id} run {args.run_id}")
                    return 0
                out_path = write_new_metrics_row(metrics_dir, date, args.spec_id, metrics)
                if args.status != "completed":
                    append_failure_ledger(metrics_dir / "failure-ledger.json", args, now, False)
        except (OSError, TimeoutError, findings_ledger.FindingsError) as exc:
            print(f"Error: metrics emission failed: {exc}", file=sys.stderr)
            return 2
        print(f"Wrote {out_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
