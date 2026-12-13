"""SPEC310 read-only owner status from existing checkpoints, heartbeats and lineage.

No file mtime, Git movement or presumed process activity is a clock or phase.
Missing evidence stays unknown. This command grants no lifecycle authority.
"""
from __future__ import annotations

import sys
if __name__ == '__main__':
    sys.dont_write_bytecode = True

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import sqlite3
from statistics import median

from kickoff_preflight import main_checkout
from liveness_classifier import STALE_THRESHOLD_MIN

DEFAULT_MIN_SAMPLES = 3
DEFAULT_ALARM_AFTER = STALE_THRESHOLD_MIN
EXIT_ALARM = 3
MAX_FILE_BYTES = 1024 * 1024
MAX_CHECKPOINTS = 10000
PHASES = ('worker', 'handoff', 'verifier-baseline', 'verifier-head', 'gate', 'close', 'integration')
ALIASES = {**{phase: phase for phase in PHASES}, 'implementation': 'worker',
    'context_loading': 'worker', 'test_writing': 'worker', 'preflight': 'worker',
    'baseline': 'verifier-baseline', 'candidate': 'verifier-head',
    'verification': 'gate', 'validation': 'gate', 'completion_verification': 'gate',
    'commit_changelog': 'close', 'metrics_logging': 'close', 'report_generation': 'close'}


def epoch(value):
    if type(value) in (int, float):
        return float(value) if math.isfinite(value) and value >= 0 else None
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.timestamp() if parsed.tzinfo is not None and parsed.utcoffset().total_seconds() == 0 else None
    except (ValueError, OverflowError):
        return None


def _duration(intervals):
    """Wall span of complete observations; never sum overlapping stages."""
    if not isinstance(intervals, list) or not intervals:
        return None
    bounds = []
    for row in intervals:
        if not isinstance(row, dict):
            return None
        start, end = epoch(row.get('start')), epoch(row.get('end'))
        if start is None or end is None or end < start:
            return None
        bounds.append((start, end))
    return max(end for _, end in bounds) - min(start for start, _ in bounds)


def project_status(spec_id, *, records, heartbeat, lineage_start, current_intervals,
                   completed_tasks, lane, now, min_samples=DEFAULT_MIN_SAMPLES,
                   alarm_after=DEFAULT_ALARM_AFTER):
    """Pure finite projection shared by CLI/board. Owner wait outranks stale age."""
    if type(min_samples) is not int or min_samples < 1:
        raise ValueError('owner_status_min_samples_invalid')
    if type(alarm_after) not in (int, float) or not math.isfinite(alarm_after) or alarm_after <= 0:
        raise ValueError('owner_status_alarm_threshold_invalid')
    current = epoch(now)
    if current is None:
        raise ValueError('owner_status_clock_invalid')
    start = epoch(lineage_start)
    elapsed = current - start if start is not None and start <= current else None
    gaps = []
    candidates = []
    for row in [*records, heartbeat]:
        when = epoch(row.get('at', row.get('timestamp')))
        phase = ALIASES.get(row.get('phase'))
        if phase and when is not None and when <= current:
            candidates.append((when, phase))
        elif phase:
            gaps.append('phase_clock_unknown')
    phase = max(candidates, default=(0, 'unknown'))[1]
    hb_at = epoch(heartbeat.get('timestamp'))
    hb_age = (current - hb_at) / 60 if hb_at is not None and hb_at <= current else None
    waiting = heartbeat.get('waiting_on') == 'owner_approval'
    latest = max((row for row in records if epoch(row.get('at')) is not None and epoch(row['at']) <= current),
                 key=lambda row: epoch(row['at']), default={})
    if waiting:
        blocker = 'waiting_on_owner_approval'
    elif hb_age is not None and hb_age >= alarm_after:
        blocker = 'stale_heartbeat'
    elif latest.get('blocker') in ('held_review_needed', 'host_queue'):
        blocker = latest['blocker']
    elif heartbeat.get('waiting_on') == 'host_queue':
        blocker = 'host_queue'
    else:
        blocker = 'none'
    clock_gap = bool(gaps) or start is None or start > current
    if current_intervals and _duration(current_intervals) is None:
        clock_gap = True
    samples = []
    seen = set()
    for task in completed_tasks:
        identity = task.get('lineage_id')
        end = epoch(task.get('completed_at'))
        # Only actual earlier completed tasks with a known identical lane count.
        if (not identity or identity in seen or task.get('status') != 'done' or not lane
                or task.get('lane') != lane or end is None or start is None or end >= start):
            continue
        seen.add(identity)
        duration = _duration(task.get('intervals'))
        if duration is not None:
            samples.append(duration)
    eta = max(0.0, median(samples) - elapsed) if (len(samples) >= min_samples and elapsed is not None and not clock_gap) else None
    if hb_age is None:
        gaps.append('heartbeat_clock_unknown')
    return {'spec_id': spec_id, 'phase': phase, 'elapsed_seconds': elapsed,
        'eta_seconds': eta, 'eta_samples': len(samples),
        'eta_provenance': f'measured-history (n={len(samples)})' if eta is not None else 'unknown',
        'lane': lane, 'blocker': blocker, 'heartbeat_age_minutes': hb_age,
        'waiting_age_minutes': ((current - epoch(heartbeat['waiting_since'])) / 60
            if waiting and epoch(heartbeat.get('waiting_since')) is not None
            and epoch(heartbeat['waiting_since']) <= current else None),
        'alarm': waiting or (hb_age is not None and hb_age >= alarm_after),
        'observation_gaps': sorted(set(gaps))}


def _hours(seconds):
    if seconds is None:
        return 'unknown'
    minutes = int(seconds // 60)
    return f'{minutes // 60}:{minutes % 60:02d}'


def status_line(row):
    age = row['heartbeat_age_minutes']
    age_text = 'unknown' if age is None else f'{age:.1f}'
    return (f"{row['spec_id']} phase={row['phase']} elapsed={_hours(row['elapsed_seconds'])} "
        f"eta={_hours(row['eta_seconds'])} blocker={row['blocker']} heartbeat_age={age_text} "
        f"eta_source=\"{row['eta_provenance']}\"")


def _read(path):
    """Bound regular owned data reads; never follow a linked source."""
    path = Path(path)
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError('owner_status_linked_input')
    with path.open('rb') as stream:
        raw = stream.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError('owner_status_input_too_large')
    return raw.decode('utf-8')


def _heartbeat(kit, spec_id):
    path = kit / 'reports/_wip' / f'orchestrator-progress-{spec_id}.md'
    try:
        text = _read(path)
    except (OSError, ValueError):
        return {}
    values = {}
    for line in text.splitlines():
        key, sep, value = line.partition(':')
        if sep and key.strip() in {'heartbeat_state', 'phase', 'timestamp', 'waiting_on', 'waiting_since', 'run_id', 'spec_id'}:
            values[key.strip()] = value.strip()
    if values.get('spec_id', spec_id) != spec_id:
        return {}
    return values


def _checkpoints(specs_dir):
    """No SQLite-created WAL/SHM sidecars: pending WAL is reported unavailable.

    A stable, existing main database can be read immutable. A live WAL requires
    the existing board/status owner to finish its checkpoint before this strict
    no-write reader can use it. Heartbeat/event/lineage observations remain usable.
    """
    import status_store
    path = status_store.default_db_path_for_specs_dir(specs_dir)
    wal = Path(str(path) + '-wal')
    if not path.is_file() or path.is_symlink():
        return [], ['durable_status_unavailable']
    if wal.is_file() and wal.stat().st_size:
        return [], ['durable_status_wal_pending']
    try:
        from contextlib import closing
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute('PRAGMA query_only=ON')
            rows = connection.execute('SELECT spec_id,status,created_at,run_id,step,payload_json FROM status_checkpoints ORDER BY id DESC LIMIT ?',
                                      (MAX_CHECKPOINTS + 1,)).fetchall()
        if wal.is_file() and wal.stat().st_size:
            return [], ['durable_status_wal_changed']
        truncated = len(rows) > MAX_CHECKPOINTS
        values = []
        for row in reversed(rows[:MAX_CHECKPOINTS]):
            item = dict(row)
            item['payload'] = json.loads(item.pop('payload_json'))
            values.append(item)
        return values, ['durable_status_history_truncated'] if truncated else []
    except (OSError, ValueError, sqlite3.Error):
        return [], ['durable_status_unavailable']


def _lane(value):
    if not isinstance(value, dict):
        return None
    lane = value.get('verification_lane')
    if isinstance(lane, str) and re.fullmatch(r'[A-Za-z0-9._:+-]+', lane):
        return lane
    selection = value.get('suite_selection')
    selected = selection.get('selected') if isinstance(selection, dict) else None
    if isinstance(selected, str) and re.fullmatch(r'[A-Za-z0-9._:+-]+', selected):
        return selected
    if isinstance(selected, list) and len(selected) <= 64 and all(isinstance(item, str) and re.fullmatch(r'[A-Za-z0-9._:+-]+', item) for item in selected):
        return '+'.join(sorted(set(selected))) or 'none'
    return None


def _exported_close_tasks(rows, specs, latest, checkpoints, roots):
    """Use actual durable lineage starts and observed closes, never worker time as run start."""
    def root_for(identity):
        if identity in roots:
            value = roots[identity]
            return value if isinstance(value, str) and value in specs else None
        seen = set()
        while identity in specs and specs[identity][1].get('parent'):
            if identity in seen:
                return None
            seen.add(identity)
            parent = specs[identity][1]['parent']
            if not isinstance(parent, str):
                return None
            identity = parent
        return identity if identity in specs else None
    known_runs = {(row['spec_id'], row.get('run_id')) for row in checkpoints}
    grouped = {}
    for row in rows:
        identity = row.get('spec')
        if not isinstance(identity, str) or identity not in specs or (identity, row.get('run')) not in known_runs:
            continue
        root = root_for(identity)
        if root is not None:
            grouped.setdefault(root, []).append(row)
    result = []
    for root, records in grouped.items():
        members = {root, *(row['spec'] for row in records)}
        if any(latest.get(identity, {}).get('status', specs[identity][1].get('status')) != 'done' for identity in members):
            continue
        starts = [epoch(row['created_at']) for row in checkpoints
                  if row['spec_id'] in members and row['status'] == 'in_progress']
        if not starts or any(value is None for value in starts):
            continue
        ends, lanes, valid = [], set(), True
        for row in records:
            end = epoch(row.get('terminal_time'))
            lane = _lane({'verification_lane': row.get('lane')})
            commit = row.get('terminal_commit')
            if (end is None or not lane or not isinstance(commit, str)
                    or re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', commit) is None):
                valid = False
                break
            windows = [('worker_start', 'worker_end'), ('verifier_a_start', 'verifier_a_end'),
                       ('verifier_b_start', 'verifier_b_end')]
            for first, last in windows:
                raw = (row.get(first), row.get(last))
                observed = [value not in (None, 'unknown') for value in raw]
                values = [epoch(value) for value in raw]
                if any(observed) and (not all(observed) or None in values
                        or values[0] > values[1] or values[1] > end):
                    valid = False
            ends.append(end)
            lanes.add(lane)
        if valid and len(lanes) == 1 and ends and max(ends) >= min(starts):
            result.append({'lineage_id': root, 'status': 'done', 'completed_at': max(ends),
                'lane': next(iter(lanes)), 'intervals': [{'start': min(starts), 'end': max(ends)}]})
    return result


def collect_status(project_root: Path, *, spec_id=None, now=None, min_samples=DEFAULT_MIN_SAMPLES,
                   alarm_after=DEFAULT_ALARM_AFTER, main_branch='main'):
    """Read actual board/checkpoint, event and indexed lineage sources in main coordinates."""
    if type(min_samples) is not int or min_samples < 1:
        raise ValueError('owner_status_min_samples_invalid')
    if type(alarm_after) not in (int, float) or not math.isfinite(alarm_after) or alarm_after <= 0:
        raise ValueError('owner_status_alarm_threshold_invalid')
    from spec_frontmatter import parse_spec_file
    import verification_economics as economics
    import spec_artifacts
    _, project = main_checkout(project_root, main_branch)
    kit = next((path for path in (project / '.nightshift', project / 'canonical', project)
                if (path / 'specs').is_dir()), None)
    if kit is None:
        raise ValueError('owner_status_specs_unavailable')
    specs = {}
    for path in sorted((kit / 'specs').glob('*.md')):
        try:
            parsed = parse_spec_file(path)
            identity = parsed.frontmatter.get('id')
            if identity:
                if identity in specs:
                    raise ValueError('owner_status_duplicate_spec')
                specs[identity] = (path, parsed.frontmatter)
        except OSError:
            continue
    if spec_id is not None and spec_id not in specs:
        raise ValueError('owner_status_spec_not_found')
    checkpoint_rows, gaps = _checkpoints(kit / 'specs')
    latest = {row['spec_id']: row for row in checkpoint_rows}
    heartbeats = {identity: _heartbeat(kit, identity) for identity in specs}
    active = [identity for identity, (_, front) in specs.items()
              if latest.get(identity, {}).get('status', front.get('status')) == 'in_progress'
              or (front.get('status') not in ('done', 'closed') and heartbeats[identity].get('heartbeat_state') in ('worker-started', 'parent-seeded'))]
    wanted = [spec_id] if spec_id is not None else active
    records = {identity: [] for identity in specs}
    for row in checkpoint_rows:
        if row['spec_id'] in records:
            payload = row['payload'] if isinstance(row['payload'], dict) else {}
            records[row['spec_id']].append({'at': row['created_at'], 'phase': payload.get('phase'),
                'blocker': payload.get('blocker'), **({'verification_lane': payload['verification_lane']} if 'verification_lane' in payload else {})})
    # Only registered, repository-owned worktrees whose branches identify a
    # selected active task are inspected. No filesystem activity proxy is used.
    kits = [kit]
    from kickoff_preflight import _git
    from worktree_paths import assert_worktree_owner
    top = Path(_git(project, 'rev-parse', '--show-toplevel').stdout.decode().strip()).resolve()
    project_relative = project.relative_to(top)
    kit_relative = kit.relative_to(project)
    raw = _git(project, 'worktree', 'list', '--porcelain', '-z').stdout.decode()
    for block in raw.split('\0\0'):
        fields = dict(line.split(' ', 1) for line in block.split('\0') if ' ' in line)
        branch = fields.get('branch', '')
        if not fields.get('worktree') or not any(identity in branch for identity in wanted):
            continue
        worker = Path(fields['worktree']).resolve()
        candidate = worker / project_relative / kit_relative
        try:
            assert_worktree_owner(top, worker)
            if candidate.is_dir() and candidate not in kits:
                kits.append(candidate)
        except (OSError, ValueError, RuntimeError):
            gaps.append('worker_records_unavailable')
    # Existing event stream; phase clocks are declarations, not file mtimes.
    from telemetry_state import telemetry_roots, event_files
    for path in sorted({path for source in kits for path in event_files(source)}):
        try:
            for line in _read(path).splitlines():
                row = json.loads(line)
                identity = row.get('spec_id')
                if identity in records:
                    records[identity].append({'at': row.get('ts'), 'phase': row.get('phase'),
                        'blocker': row.get('blocker'), **({'verification_lane': row['verification_lane']} if 'verification_lane' in row else {})})
        except (OSError, ValueError, TypeError):
            gaps.append('run_events_unavailable')
    for path in sorted({path for source in kits for root in telemetry_roots(source, 'runs')
                        for pattern in ('*/checkpoints/*.json', '*/*/checkpoints/*.json') for path in root.glob(pattern)}):
        try:
            row = json.loads(_read(path))
            identity = row.get('spec_id')
            if identity in records:
                import loop_events
                records[identity].append({'at': row.get('timestamp'), 'phase': loop_events.STEP_NAMES.get(row.get('step'))})
        except (OSError, ValueError, TypeError):
            gaps.append('run_checkpoint_unavailable')
    # Per-spec indexed reader validates actual source digests; group by declared
    # lineage afterwards so replayed run IDs cannot reset elapsed or ETA samples.
    families = {}
    histories = {}
    for identity, (path, front) in specs.items():
        try:
            rows = economics._history(spec_artifacts.reports_root_for_spec_path(path), [identity])
            histories[identity] = rows
            for row in rows:
                chain = row.get('lineage')
                root = chain[-1] if isinstance(chain, list) and chain else identity
                families.setdefault(root, {})[row['record_digest']] = row
        except (OSError, ValueError, RuntimeError):
            histories[identity] = []
            if identity in wanted:
                gaps.append('lineage_history_unavailable')
    completed = []
    for root, rows in families.items():
        ordered = sorted(rows.values(), key=lambda row: row.get('lineage_sequence', 0))
        state = next((row.get('task_lineage') for row in reversed(ordered) if isinstance(row.get('task_lineage'), dict)), None)
        if state is None:
            continue
        member_ids = {value for row in ordered for value in row.get('lineage', [])}
        done = all(latest.get(identity, {}).get('status', specs.get(identity, (None, {}))[1].get('status')) == 'done' for identity in member_ids)
        intervals = state.get('intervals')
        valid_end = max((epoch(row.get('end')) for row in intervals or [] if epoch(row.get('end')) is not None), default=None)
        lane = next((_lane(row) for row in reversed(ordered) if _lane(row)), None)
        lane = lane or next((_lane(row) for identity in member_ids for row in reversed(records.get(identity, [])) if _lane(row)), None)
        completed.append({'lineage_id': root, 'status': 'done' if done else 'in_progress',
            'completed_at': valid_end, 'intervals': intervals, 'lane': lane})
    # Export is observational, bounded by this reader and never a status authority.
    try:
        from analyze_metrics import export_close_rows
        closes = export_close_rows(kit, read_text=_read)
    except (OSError, ValueError, TypeError, RuntimeError):
        closes = []
        gaps.append('close_export_unavailable')
    roots = {}
    for root, indexed in families.items():
        for record in indexed.values():
            for member in record.get('lineage', []):
                roots[member] = root if member not in roots or roots[member] == root else None
    present = {task['lineage_id'] for task in completed}
    completed.extend(task for task in _exported_close_tasks(closes, specs, latest, checkpoint_rows, roots)
                     if task['lineage_id'] not in present)
    for close in closes:
        identity = close.get('spec')
        if identity not in records or close.get('run') != latest.get(identity, {}).get('run_id'):
            continue
        for field, phase in [('worker_start', 'worker'), ('worker_end', 'handoff'),
                ('verifier_b_start', 'verifier-baseline'), ('verifier_a_start', 'verifier-head'),
                ('terminal_time', 'close')]:
            if close.get(field) not in (None, 'unknown'):
                records[identity].append({'at': close[field], 'phase': phase,
                    'verification_lane': close.get('lane')})
    result = []
    for identity in wanted:
        history = histories.get(identity, [])
        declared_root, seen = identity, set()
        while specs.get(declared_root, (None, {}))[1].get('parent'):
            if declared_root in seen:
                declared_root = None
                break
            seen.add(declared_root)
            parent = specs[declared_root][1].get('parent')
            if not isinstance(parent, str) or parent not in specs:
                declared_root = None
                break
            declared_root = parent
        root = next((row['lineage'][-1] for row in reversed(history) if row.get('lineage')), declared_root)
        family = list(families.get(root, {}).values())
        members = {identity, *(value for value in [root, *seen] if value), *(value for row in family for value in row.get('lineage', []))}
        if family:
            last = max(family, key=lambda row: row.get('lineage_sequence', 0))
            try:
                owner = last['spec_id']
                path = specs[owner][0]
                payload = json.loads(spec_artifacts.read_indexed_artifact(
                    spec_artifacts.reports_root_for_spec_path(path), owner,
                    'artifacts/verification-economics-' + last['record_digest'] + '.json')['content'])
                choice = (last.get('disposition') or {}).get('kind')
                held = last.get('recommendation') == 'review_needed' and choice not in ('continue', 'reuse')
                records[identity].append({'at': payload.get('created'),
                    'blocker': 'held_review_needed' if held else 'none'})
            except (KeyError, TypeError, ValueError, OSError, spec_artifacts.ArtifactReadError):
                gaps.append('review_hold_observation_unavailable')
        starts = [epoch(row['created_at']) for row in checkpoint_rows if row['spec_id'] in members and row['status'] == 'in_progress']
        states = [row['task_lineage'] for row in sorted(family, key=lambda row: row.get('lineage_sequence', 0)) if isinstance(row.get('task_lineage'), dict)]
        intervals = states[-1].get('intervals') if states else None
        if not any(value is not None for value in starts) and intervals:
            starts = [epoch(row.get('start')) for row in intervals if row.get('stage') == 'preparation']
        start = min((value for value in starts if value is not None), default=None) if root is not None else None
        lane = next((_lane(row) for row in reversed(records[identity]) if _lane(row)), None)
        lane = lane or next((_lane(row) for row in reversed(history) if _lane(row)), None)
        row = project_status(identity, records=records[identity], heartbeat=heartbeats[identity],
            lineage_start=start, current_intervals=intervals, completed_tasks=completed, lane=lane,
            now=(now or datetime.now(timezone.utc)).isoformat(), min_samples=min_samples, alarm_after=alarm_after)
        row['observation_gaps'] = sorted(set(row['observation_gaps']) | set(gaps))
        if 'durable_status_history_truncated' in gaps:
            row['elapsed_seconds'] = row['eta_seconds'] = None
            row['eta_provenance'] = 'unknown'
        result.append(row)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, prog='nightshift status')
    own = Path(__file__).resolve().parent
    default_project = own.parent if own.name == '.nightshift' else own if (own / 'specs').is_dir() else Path.cwd()
    parser.add_argument('--project-root', type=Path, default=default_project)
    parser.add_argument('--spec')
    parser.add_argument('--min-samples', type=int, default=DEFAULT_MIN_SAMPLES,
                        help='minimum measured completed same-lane lineages (default: 3)')
    parser.add_argument('--alarm-after', type=float, default=DEFAULT_ALARM_AFTER,
                        help='heartbeat alarm age in minutes (default: 20); owner waits always alarm')
    parser.add_argument('--main-branch', default='main')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    try:
        rows = collect_status(args.project_root, spec_id=args.spec, min_samples=args.min_samples,
            alarm_after=args.alarm_after, main_branch=args.main_branch)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        print('nightshift status: observation unavailable', file=__import__('sys').stderr)
        return 2
    if args.json:
        print(json.dumps({'specs': rows, 'read_only': True}, sort_keys=True))
    else:
        for row in rows:
            print(status_line(row))
    return EXIT_ALARM if any(row['alarm'] for row in rows) else 0


if __name__ == '__main__':
    raise SystemExit(main())
