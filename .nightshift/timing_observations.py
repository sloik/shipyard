"""BUG311: observational interval derivation, never verifier/budget authority."""
from __future__ import annotations
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path

from nightshift_verification.native_timing import UNAVAILABLE as UNAVAILABLE


from nightshift_verification.native_timing import stamp as stamp


def positive(value):
    return type(value) in {int, float} and math.isfinite(value) and value > 0


from nightshift_verification.native_timing import interval_union as interval_union


from nightshift_verification.native_timing import validate_identity as validate_identity


def infer_run_id(install, spec_id):
    """Explicit environment or actual active checkpoint; never a guessed latest file."""
    run = os.environ.get('NIGHTSHIFT_RUN_ID')
    if run:
        validate_identity(run)
        return run
    from status_store import default_db_path_for_specs_dir, read_durable_states_readonly
    try:
        state = read_durable_states_readonly(default_db_path_for_specs_dir(Path(install) / 'specs'), [spec_id]).get(spec_id)
        return state.get('run_id') if state and state.get('status') == 'in_progress' else None
    except (OSError, ValueError, RuntimeError):
        return None


def _source(row):
    return {'event': row.get('event', 'verifier_dispatch'),
            'id': row.get('source_event_id') or row.get('dispatch') or hashlib.sha256(
                json.dumps(row, sort_keys=True).encode()).hexdigest(),
            'timestamp': row.get('ts', row.get('timestamp', row.get('started_at')))}


def derive_lane_timings(events, dispatches, *, run_id, spec_id, worker_wall_s=UNAVAILABLE,
                        verifier_wall_s=UNAVAILABLE):
    validate_identity(run_id)
    own = [row for row in events if row.get('run_id') == run_id and row.get('spec_id') == spec_id]
    starts = [row for row in own if row.get('event') in {'run.started', 'run_started'}]
    ends = [row for row in own if row.get('event') in {
        'work.completed', 'worker_done', 'worker_finished', 'handoff', 'handoff_completed'}]
    result = {}
    for field, supplied in [('worker_wall_s', worker_wall_s), ('verifier_wall_s', verifier_wall_s)]:
        result[field] = supplied if type(supplied) in {int, float} and math.isfinite(supplied) and supplied >= 0 else UNAVAILABLE
        result[field + '_measurement_state'] = 'reported' if result[field] != UNAVAILABLE else UNAVAILABLE
        result[field + '_sources'] = [{'kind': 'caller'}] if result[field] != UNAVAILABLE else []
    if run_id is None:
        return result  # No derivation from several legacy rows with unknown run identity.
    if (result['worker_wall_s'] == UNAVAILABLE and starts and ends and
            all(stamp(row.get('ts', row.get('timestamp'))) for row in starts + ends)):
        start = min(starts, key=lambda row: stamp(row.get('ts', row.get('timestamp'))))
        end = min(ends, key=lambda row: stamp(row.get('ts', row.get('timestamp'))))
        value = interval_union([{'started_at': start.get('ts', start.get('timestamp')),
                                 'ended_at': end.get('ts', end.get('timestamp'))}])
        if type(value) in {int, float} and math.isfinite(value) and value >= 0:
            result.update(worker_wall_s=value, worker_wall_s_measurement_state='derived',
                          worker_wall_s_sources=[_source(start), _source(end)])
    if result['verifier_wall_s'] == UNAVAILABLE:
        bound = [row for row in dispatches if row.get('run_id') == run_id
                 and row.get('spec_id') in (None, spec_id)]
        value = interval_union(bound)
        if type(value) in {int, float} and math.isfinite(value) and value >= 0:
            result.update(verifier_wall_s=value, verifier_wall_s_measurement_state='derived',
                          verifier_wall_s_sources=[_source(row) for row in bound])
    return result


def validate_spec_id(spec_id):
    import re
    if not isinstance(spec_id, str) or re.fullmatch(r'[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+', spec_id) is None:
        raise ValueError('invalid timing spec identity')


def timing_records(install, spec_id, *, run_id=None):
    from telemetry_state import telemetry_roots, deduplicate
    from nightshift_verification.native_timing import load_timing_sidecar
    validate_spec_id(spec_id)
    validate_identity(run_id)
    records = []
    for root in telemetry_roots(Path(install), 'metrics'):
        records += load_timing_sidecar(root / (spec_id + '.verification.json'))['dispatches']
    records = deduplicate(records)
    return [row for row in records if row.get('run_id') == run_id] if run_id else records


def observe_lane(install, run_id, spec_id, **reported):
    from loop_events import open_run_log
    events = open_run_log(install, run_id).read_all()
    lane = next((row for row in reversed(events) if row.get('spec_id') == spec_id and row.get('event') in {'lane_recorded', 'lane_timing_recorded'}), {})
    for field in ('worker_wall_s', 'verifier_wall_s'):
        if field not in reported and lane.get(field + '_measurement_state') != 'derived':
            reported[field] = lane.get(field, UNAVAILABLE)
    return derive_lane_timings(events,
        timing_records(install, spec_id, run_id=run_id), run_id=run_id, spec_id=spec_id, **reported)


def apply_lane_fallback(metrics, observation):
    """Keep real measured phases (including measured zero) and all their provenance."""
    metrics['lane_timing'] = observation
    for field, phase in [('worker_wall_s', 'implementation'), ('verifier_wall_s', 'completion_verification')]:
        target = metrics.setdefault('phases', {}).setdefault(phase, {})
        if (target.get('measurement_state') not in {None, 'unavailable'} or
                target.get('duration_s') not in {None, 0, UNAVAILABLE}):
            continue
        value = observation.get(field)
        if type(value) in {int, float} and math.isfinite(value) and value >= 0:
            target.update(duration_s=observation[field], measurement_state='measured',
                          measurement_method=observation[field + '_measurement_state'],
                          measurement_sources=observation[field + '_sources'])


from nightshift_verification.native_timing import native_sample as native_sample


def record_sample(metrics_dir, spec_id, payload, **identity):
    from nightshift_verification.native_timing import record_sample as implementation
    return implementation(metrics_dir, spec_id, payload, _infer_run_id=infer_run_id, **identity)


def wall_argument(raw):
    if raw == UNAVAILABLE:
        return raw
    value = float(raw)
    if not math.isfinite(value) or value < 0:
        raise ValueError('wall time must be nonnegative finite or unavailable')
    return value
