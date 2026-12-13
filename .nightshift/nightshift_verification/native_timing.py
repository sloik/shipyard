"""Observed timing schemas and locked publication, without report authority."""
from __future__ import annotations
from contextlib import contextmanager
from datetime import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time

_LOADED_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def source_digest() -> str:
    source = Path(__file__)
    if source.is_symlink() or source.parent.is_symlink():
        raise ValueError('native timing source is linked')
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    if digest != _LOADED_SOURCE_SHA256:
        raise ValueError('native timing source changed after import')
    return digest


def _parse_timestamp(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


REDISPATCH_REASON_ENUM = {
    "defect_fail", "unauditable_verdict", "contamination", "surface_env_gap",
    "stale_head", "budget_expiry", "other",
}


DISPATCH_OUTCOME_ENUM = {"pass", "fail", "no_verdict", "rejected", "other"}


STAGE_ENUM = (
    "worker_implementation", "surface_preparation", "verifier", "post_verdict_gates",
    "post_verdict_scope", "post_verdict_terminal_integrity", "post_verdict_fresh_main",
    "merge_cleanup", "coordination_gate_wait", "cleanup_diagnostic",
)


IOS_PHASE_KEYS = ("simulator_create_s", "simulator_boot_s", "build_for_testing_s", "test_execution_s")


UNAVAILABLE = "unavailable"


_ARM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def timing_sidecar_path(metrics_dir: Path, spec_id: str) -> Path:
    from telemetry_state import telemetry_path
    metrics_dir = Path(metrics_dir)
    if metrics_dir.name != "metrics":
        return metrics_dir / f"{spec_id}.verification.json"
    return telemetry_path(metrics_dir.parent, Path("metrics") / f"{spec_id}.verification.json")


def _num_or_unavailable(payload: dict, key: str, *, integer: bool = False, field: str = "") -> object:
    value = payload.get(key, UNAVAILABLE)
    if value is None or value == UNAVAILABLE:
        return UNAVAILABLE
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
    if ok and integer and int(value) != value:
        ok = False
    if not ok:
        raise ValueError(f"{field or key} must be a non-negative {'integer' if integer else 'number'} or 'unavailable'")
    return int(value) if integer else (round(float(value), 3) if isinstance(value, float) else value)


def validate_timing_record(kind: str, payload: dict) -> dict:
    """Validate and normalise one dispatch/stage/sample record; raise ValueError."""
    if not isinstance(payload, dict):
        raise ValueError(f"{kind} record must be an object")
    validate_identity(payload.get("run_id"), payload.get("invocation_identity"))
    if kind == "dispatch":
        number = payload.get("dispatch")
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            raise ValueError("dispatch must be an integer >= 1")
        start, end = _parse_timestamp(payload.get("started_at")), _parse_timestamp(payload.get("ended_at"))
        if start is None:
            raise ValueError("started_at must be an ISO-8601 timestamp")
        if end is None or end < start:
            raise ValueError("ended_at must be an ISO-8601 timestamp not before started_at")
        outcome = payload.get("outcome")
        if outcome not in DISPATCH_OUTCOME_ENUM:
            raise ValueError(f"outcome must be one of {sorted(DISPATCH_OUTCOME_ENUM)}")
        reason = payload.get("redispatch_reason")
        if number == 1 and reason is not None:
            raise ValueError("redispatch_reason must be null for dispatch 1")
        if number > 1 and reason not in REDISPATCH_REASON_ENUM:
            raise ValueError(
                f"redispatch_reason must be one of {sorted(REDISPATCH_REASON_ENUM)} for dispatch {number}"
            )
        return {
            **({"run_id": payload["run_id"]} if payload.get("run_id") else {}),
            "dispatch": number, "started_at": payload["started_at"], "ended_at": payload["ended_at"],
            "duration_s": round((end - start).total_seconds(), 3),
            "outcome": outcome, "redispatch_reason": reason,
        }
    if kind == "stage":
        stage = payload.get("stage")
        if stage not in STAGE_ENUM:
            raise ValueError(f"stage must be one of {list(STAGE_ENUM)}")
        return {"stage": stage, "seconds": _num_or_unavailable(payload, "seconds", field="seconds")}
    if kind == "sample":
        number = payload.get("sample")
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            raise ValueError("sample must be an integer >= 1")
        suite, arm = payload.get("suite"), payload.get("arm")
        if not isinstance(suite, str) or not _ARM_RE.fullmatch(suite):
            raise ValueError("suite must be a short identifier")
        if not isinstance(arm, str) or not _ARM_RE.fullmatch(arm):
            raise ValueError("arm must be a short identifier")
        wall = _num_or_unavailable(payload, "wall_s", field="wall_s")
        record = {
            "suite": suite, "arm": arm, "sample": number, "wall_s": wall,
            "executed_tests": _num_or_unavailable(payload, "executed_tests", integer=True),
            "skipped_tests": _num_or_unavailable(payload, "skipped_tests", integer=True),
            "load_start": _num_or_unavailable(payload, "load_start"),
            "load_end": _num_or_unavailable(payload, "load_end"),
        }
        if payload.get("ios_phases") is not None:
            ios = payload["ios_phases"]
            if not isinstance(ios, dict) or set(ios) - set(IOS_PHASE_KEYS):
                raise ValueError(f"ios_phases keys must be within {list(IOS_PHASE_KEYS)}")
            record["ios_phases"] = {k: _num_or_unavailable(ios, k, field=k) for k in IOS_PHASE_KEYS}
        for field in ('run_id', 'invocation_identity', 'started_at', 'ended_at', 'duration_s', 'exit'):
            if field in payload and payload[field] is not None:
                record[field] = payload[field]
        if any(key in record for key in ('started_at', 'ended_at', 'duration_s', 'exit')):
            for endpoint in ('started_at', 'ended_at'):
                if record.get(endpoint, UNAVAILABLE) != UNAVAILABLE and stamp(record[endpoint]) is None:
                    raise ValueError('invalid native sample ' + endpoint)
            if record.get('exit', UNAVAILABLE) != UNAVAILABLE and type(record['exit']) is not int:
                raise ValueError('invalid native sample exit')
            observed_duration = interval_union([record])
            if record.get('duration_s', UNAVAILABLE) != observed_duration:
                raise ValueError('native sample duration must match both endpoints')
        if 'run_id' in record or 'invocation_identity' in record:
            validate_identity(record.get('run_id'), record.get('invocation_identity'))
        return record
    raise ValueError(f"unknown timing record kind {kind!r}")


def load_timing_sidecar(path: Path, *, run_id: str | None = None) -> dict:
    """Read a sidecar; absent or unreadable yields an empty (uninstrumented) record."""
    empty = {"schema_version": 1, "dispatches": [], "stages": {}, "samples": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict):
        return empty
    return {
        "schema_version": 1,
        "dispatches": [d for d in data.get("dispatches", []) if isinstance(d, dict) and (run_id is None or d.get("run_id") == run_id)],
        "stages": data.get("stages") if isinstance(data.get("stages"), dict) else {},
        "samples": [s for s in data.get("samples", []) if isinstance(s, dict) and (run_id is None or s.get("run_id") == run_id)],
    }


def publish_timing_record(metrics_dir: Path, spec_id: str, kind: str, payload: dict, *, _parent_import: bool = False, _infer_run_id=None) -> Path:
    """Validate then upsert one record into the spec's sidecar (atomic, locked)."""
    if not isinstance(payload, dict):
        raise ValueError(f"{kind} record must be an object")
    payload = dict(payload)
    validate_identity(payload.get('run_id'), payload.get('invocation_identity'))
    run_id = payload.get('run_id') or (_infer_run_id(Path(metrics_dir).parent, spec_id) if _infer_run_id is not None else None)
    if run_id and kind in {'dispatch', 'sample'}:
        validate_identity(run_id, payload.get('invocation_identity'))
        payload['run_id'] = run_id
    record = validate_timing_record(kind, payload)
    path = timing_sidecar_path(metrics_dir, spec_id)
    with metrics_write_lock(metrics_dir):
        data = load_timing_sidecar(path)
        if kind == "dispatch":
            data["dispatches"] = sorted(
                [d for d in data["dispatches"] if (d.get("run_id"), d.get("dispatch")) != (record.get("run_id"), record["dispatch"])] + [record],
                key=lambda d: d["dispatch"],
            )
        elif kind == "stage":
            data["stages"][record["stage"]] = record["seconds"]
        else:
            def key(row):
                return ((row.get('run_id'), row.get('invocation_identity')) if row.get('invocation_identity')
                        else (row.get('run_id'), row.get('suite'), row.get('arm'), row.get('sample')))
            prior = next((row for row in data['samples'] if key(row) == key(record)), None)
            if prior and record.get('invocation_identity'):
                for field in ('suite', 'arm', 'sample', 'started_at', 'ended_at', 'duration_s', 'exit'):
                    if field in prior and field in record and prior[field] != record[field]:
                        raise ValueError('native timing invocation identity cannot be rewritten')
            if _parent_import is True:
                if prior and prior.get('observation_origin') != 'parent_import':
                    record = {**record, **prior}  # Never remove an actual sampler's wall/budget history.
                else:
                    record['observation_origin'] = 'parent_import'
                    record['budget_eligible'] = False
            data['samples'] = [row for row in data['samples'] if key(row) != key(record)] + [record]
        data["spec_id"] = spec_id
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    return path


@contextmanager
def metrics_write_lock(metrics_dir: Path):
    """Serialize all emitters on the directory itself, without a stray lockfile."""
    from telemetry_state import resolve_telemetry_directory
    metrics_dir = resolve_telemetry_directory(metrics_dir)
    metrics_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(metrics_dir, os.O_RDONLY)
    locked = False
    try:
        deadline = time.monotonic() + 10
        while not locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("metrics directory writer lock timed out")
                time.sleep(0.05)
        yield
    finally:
        if locked:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def stamp(value):
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return result if result.tzinfo is not None else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def interval_union(records):
    """Return the union, not duration sums. An incomplete interval stays unknown."""
    intervals = []
    for row in records:
        start, end = stamp(row.get('started_at')), stamp(row.get('ended_at'))
        if start is None or end is None or end <= start:
            return UNAVAILABLE
        intervals.append((start, end))
    if not intervals:
        return UNAVAILABLE
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    total = sum((end - start).total_seconds() for start, end in merged)
    return round(total, 6) if math.isfinite(total) and total >= 0 else UNAVAILABLE


def validate_identity(run_id, invocation_identity=None):
    import re
    for label, value in [('run_id', run_id), ('invocation_identity', invocation_identity)]:
        if value is not None and (not isinstance(value, str) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value) is None):
            raise ValueError('invalid timing ' + label)


def native_sample(payload, *, arm, suite, sample, run_id=None, invocation_identity=None,
                  budget_eligible=True):
    """Actual retained native endpoints/exit only; missing observations stay unknown."""
    validate_identity(run_id, invocation_identity)
    if type(sample) is not int or sample < 1:
        raise ValueError('invalid native timing sample identity')
    start, end = payload.get('started_at'), payload.get('ended_at')
    if payload.get('denied') is True or payload.get('launch_denied') is True:
        start = end = None
    duration = interval_union([{'started_at': start, 'ended_at': end}])
    exit_code = payload.get('native_exit_code', payload.get('exit_code'))
    return {'suite': suite, 'arm': arm, 'sample': sample,
            'run_id': run_id, 'invocation_identity': invocation_identity,
            'started_at': start if stamp(start) else UNAVAILABLE,
            'ended_at': end if stamp(end) else UNAVAILABLE,
            'duration_s': duration, 'exit': exit_code if type(exit_code) is int else UNAVAILABLE,
            'budget_eligible': budget_eligible}


def record_sample(metrics_dir, spec_id, payload, *, _infer_run_id=None, **identity):
    row = native_sample(payload, **identity)
    # Imported observations never become new budget evidence merely by being
    # copied into telemetry. Existing sampler wall_s observations are preserved.
    row['wall_s'] = payload.get('wall_s', UNAVAILABLE)
    return publish_timing_record(Path(metrics_dir), spec_id, 'sample', row, _parent_import=identity.get('budget_eligible') is False, _infer_run_id=_infer_run_id)


def append_timing_record(metrics_dir: Path, spec_id: str, kind: str, payload: dict, *, _parent_import: bool = False) -> Path:
    """Legacy API: retain active-run inference outside native publication."""
    from timing_observations import infer_run_id
    return publish_timing_record(metrics_dir, spec_id, kind, payload,
        _parent_import=_parent_import, _infer_run_id=infer_run_id)
