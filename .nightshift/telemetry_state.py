"""SPEC-307: run telemetry routing; lifecycle and finding authorities never move.

State is repository-shared (including linked worktrees), project/install namespaced,
and stored beside the existing StatusStore DB under Git's common directory. This
module never changes Git's index or infers persistence policy from ignore rules.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

import yaml


class TelemetryStateError(ValueError):
    pass


def settings(install: Path) -> dict:
    config = Path(install) / 'config.yaml'
    merged = {}
    if config.exists():
        for doc in yaml.safe_load_all(config.read_text(encoding='utf-8')):
            if isinstance(doc, dict):
                merged.update(doc)
    section = merged.get('nightshift_state') or {}
    if not isinstance(section, dict):
        raise TelemetryStateError('nightshift_state must be a mapping')
    result = {'telemetry': section.get('telemetry', 'tracked'),
              'in_progress_publication': section.get('in_progress_publication', 'commit')}
    for key, allowed in [('telemetry', {'tracked', 'state-dir'}),
                         ('in_progress_publication', {'commit', 'status-store'})]:
        if not isinstance(result[key], str) or result[key] not in allowed:
            raise TelemetryStateError(f'invalid nightshift_state.{key}: {result[key]!r}')
    return result


def state_root(install: Path) -> Path:
    from worktree_paths import default_db_path_for_specs_dir
    install = Path(install).resolve()
    # The DB already handles repository/project isolation. Distinguish multiple
    # install directories in one project, while preserving linked-worktree identity.
    identity = hashlib.sha256(install.name.encode()).hexdigest()[:16]
    database = default_db_path_for_specs_dir(install / 'specs')
    common = subprocess.run(['git', '-C', str(install), 'rev-parse', '--path-format=absolute',
                             '--git-common-dir'], capture_output=True, text=True)
    if common.returncode:
        # Outside a repository there is no promise that a hidden path is ignored.
        raise TelemetryStateError('shared telemetry requires a Git repository')
    common_path = Path(common.stdout.strip()).resolve()
    root = database.parent / 'nightshift-telemetry' / identity
    if not root.resolve().is_relative_to(common_path):
        raise TelemetryStateError('telemetry state must remain inside the Git common directory')
    return root


def is_run_telemetry(relative: Path) -> bool:
    relative = Path(relative)
    if relative.is_absolute() or '..' in relative.parts or not relative.parts:
        return False
    if relative.parts[0] == 'runs':
        return len(relative.parts) >= 3 and relative.name in {
            'events.jsonl', 'close.json', 'terminal-receipt.json', 'economics.json', 'timing.json', 'sample-timings.json'} or (relative.parts[0] == 'runs' and 'events' in relative.parts and 'checkpoints' not in relative.parts)
    if relative.parts[0] != 'metrics' or len(relative.parts) < 2:
        return False
    # These are durable authorities / report inputs, even though located in metrics.
    if any(part in {'findings-ledger.jsonl', 'test-status-ledger', 'test-status-ledger.json',
                    'test-status-ledger.jsonl', '_SCHEMA.md', 'gaps'} for part in relative.parts):
        return False
    return (relative.suffix in {'.yaml', '.yml'} or
            relative.name.endswith(('.verification.json', '.validation.json')) or
            relative.name == 'failure-ledger.json' or
            relative.parts[1] in {'coordinator', 'economics', 'timing', 'suite-sample'})


def telemetry_path(install: Path, relative: str | Path, *, postcommit: bool = False) -> Path:
    install, relative = Path(install), Path(relative)
    if relative.is_absolute() or '..' in relative.parts:
        raise TelemetryStateError('telemetry path must be contained and install-relative')
    if is_run_telemetry(relative) and relative.parts[0] == 'runs' and len(relative.parts) >= 3:
        try:
            postcommit = postcommit or (state_root(install) / 'runs' / relative.parts[1] / 'terminal-receipt.json').is_file()
        except TelemetryStateError:
            pass
    if is_run_telemetry(relative) and relative.parts[0] == 'metrics':
        import os
        run = os.environ.get('NIGHTSHIFT_RUN_ID', '')
        if run and Path(run).name == run:
            try:
                postcommit = postcommit or (state_root(install) / 'runs' / run / 'terminal-receipt.json').is_file()
            except TelemetryStateError:
                pass
    if is_run_telemetry(relative) and (postcommit or settings(install)['telemetry'] == 'state-dir'):
        root = state_root(install)
        destination = root / relative
        if not destination.resolve().is_relative_to(root.resolve()):
            raise TelemetryStateError('telemetry path escapes the ignored state root')
        return destination
    return install / relative


def resolve_telemetry_directory(directory: Path) -> Path:
    directory = Path(directory)
    if directory.name in {'metrics', 'runs'} and (directory.parent / 'config.yaml').exists():
        return (state_root(directory.parent) / directory.name
                if settings(directory.parent)['telemetry'] == 'state-dir' else directory)
    return directory


def telemetry_roots(install: Path, category: str) -> list[Path]:
    if category not in {'metrics', 'runs'}:
        raise TelemetryStateError('only run telemetry has alternate readers')
    install = Path(install)
    roots = [install / category]
    try:
        roots.append(state_root(install) / category)
    except TelemetryStateError:
        if settings(install)['telemetry'] == 'state-dir':
            raise
    return list(dict.fromkeys(roots))


def event_files(install: Path, run_id: str | None = None) -> list[Path]:
    if run_id is not None and (Path(run_id).name != run_id or run_id in {'.', '..'}):
        raise TelemetryStateError('run id must be a single path component')
    return sorted({p for root in telemetry_roots(install, 'runs')
                   for p in (root.glob('*/events.jsonl') if run_id is None else [root / run_id / 'events.jsonl'])
                   if p.is_file()})


def deduplicate(rows: list[dict]) -> list[dict]:
    seen, result = set(), []
    for row in rows:
        identity = json.dumps(row, sort_keys=True, separators=(',', ':'))
        if identity not in seen:
            seen.add(identity)
            result.append(row)
    return result


def terminal_paths(install: Path, paths: list[str | Path]) -> list[Path]:
    """Return only tracked-mode run telemetry; reject authority/path confusion."""
    install = Path(install).resolve()
    selected = []
    for raw in paths:
        path = Path(raw)
        relative = path.relative_to(install) if path.is_absolute() else path
        if not is_run_telemetry(relative):
            raise TelemetryStateError(f'not a run telemetry path: {raw}')
        target = telemetry_path(install, relative)
        if target.is_symlink() or not target.resolve().is_relative_to(
                (state_root(install) if settings(install)['telemetry'] == 'state-dir' else install).resolve()):
            raise TelemetryStateError('telemetry path escapes its selected root')
        if settings(install)['telemetry'] == 'tracked':
            if not target.is_file():
                raise TelemetryStateError(f'missing pre-terminal telemetry: {target}')
            selected.append(target)
    return selected


def transition_rows(store, spec_id: str, run_id: str) -> list[dict]:
    return [{"status": row["status"], "at": row["created_at"],
             "actor": (row.get("payload") or {}).get("actor", row.get("source") or "unknown"),
             "run_id": row.get("run_id"), "checkpoint_id": row["checkpoint_id"]}
            for row in store.get_run_history(spec_id, run_id)]


def capture_close_publication(repository: Path, spec_path: Path, spec_id: str,
                              run_id: str, store) -> dict | None:
    """Capture only real run telemetry for the existing immutable parent receipt.

    No receipt is created for a legacy fixture/run with no telemetry/settings.
    Original receipts are replayed verbatim; callers never recapture them.
    """
    import base64
    repository, spec_path = Path(repository).resolve(), Path(spec_path).resolve()
    install = spec_path.parent.parent
    selected = settings(install)
    configured = {}
    config = install / 'config.yaml'
    if config.is_file():
        for doc in yaml.safe_load_all(config.read_text()):
            if isinstance(doc, dict):
                configured.update(doc.get('nightshift_state') or {})
    files = event_files(install, run_id)
    timing = telemetry_path(install, Path('metrics') / (spec_id + '.verification.json'))
    if not (files or timing.is_file() or {'telemetry', 'in_progress_publication'} & set(configured)):
        return None
    from loop_events import open_run_log
    log = open_run_log(install, run_id)
    from timing_observations import observe_lane
    log.emit('lane_timing_recorded', spec_id, **observe_lane(install, run_id, spec_id))
    log.emit('terminal_prepared', spec_id)
    files = [log.events_file]
    for relative in [Path('metrics') / (spec_id + '.verification.json'),
                     Path('metrics') / (spec_id + '.validation.json'),
                     Path('metrics') / 'economics' / run_id / (spec_id + '.json')]:
        path = telemetry_path(install, relative)
        if path.is_file():
            files.append(path)
    for root in telemetry_roots(install, 'metrics'):
        files.extend(root.glob(f'*_{spec_id}.yaml'))
    entries = {}
    if selected['telemetry'] == 'tracked':
        for path in sorted(set(files)):
            if not path.resolve().is_relative_to(install):
                continue  # postcommit metrics already belong to ignored state
            if path.is_symlink() or path.stat().st_nlink != 1:
                raise TelemetryStateError('telemetry closure requires ordinary nonlinked files')
            relative = path.relative_to(install)
            if not is_run_telemetry(relative):
                raise TelemetryStateError('authority cannot enter a telemetry closure')
            data = path.read_bytes()
            entries[path.relative_to(repository).as_posix()] = {
                'sha256': hashlib.sha256(data).hexdigest(),
                'bytes_b64': base64.b64encode(data).decode('ascii')}
    if sum(len(row['bytes_b64']) for row in entries.values()) > 8 * 1024 * 1024:
        raise TelemetryStateError('telemetry closure exceeds 8 MiB encoded bound')
    return {'schema_version': 1, **selected, 'spec_id': spec_id, 'run_id': run_id,
            'entries': entries, 'transitions': transition_rows(store, spec_id, run_id)}


def validate_close_publication(repository: Path, relative_spec: str, spec_id: str,
                               run_id: str, publication: dict, store) -> tuple[dict[str, bytes], list[str]]:
    """Re-derive receipt scope, hashes and durable history without trusting bytes.

    Payload bytes can nominate only this run's known telemetry paths. Product,
    report, finding, ledger and other-run paths are refused before any write.
    """
    import base64
    import re
    repository = Path(repository).resolve()
    install = (repository / relative_spec).parent.parent
    required = {'schema_version', 'telemetry', 'in_progress_publication', 'spec_id',
                'run_id', 'entries', 'transitions'}
    if (not isinstance(publication, dict) or set(publication) != required or
            type(publication['schema_version']) is not int or publication['schema_version'] != 1 or
            publication['spec_id'] != spec_id or publication['run_id'] != run_id or
            {key: publication[key] for key in settings(install)} != settings(install)):
        raise TelemetryStateError('publication snapshot identity/mode mismatch')
    rows, actual = publication['transitions'], transition_rows(store, spec_id, run_id)
    if not isinstance(rows, list) or json.dumps(rows, sort_keys=True) != json.dumps(actual[:len(rows)], sort_keys=True):
        raise TelemetryStateError('publication transitions differ from durable history')
    terminal_rows = [row for row in actual if row['status'] in {'done', 'blocked'}]
    if terminal_rows and (not rows or rows[-1]['checkpoint_id'] < terminal_rows[0]['checkpoint_id']):
        raise TelemetryStateError('publication omits actual terminal transition history')
    if publication['in_progress_publication'] == 'status-store' and not any(
            row['status'] == 'in_progress' for row in rows):
        raise TelemetryStateError('durable-only publication lacks its actual start history')
    if not isinstance(publication['entries'], dict) or len(publication['entries']) > 1024:
        raise TelemetryStateError('telemetry closure entries must be bounded')
    if publication['telemetry'] == 'state-dir' and publication['entries']:
        raise TelemetryStateError('state-dir telemetry cannot enter a tracked closure')
    closure, total = {}, 0
    for name, record in publication['entries'].items():
        if not isinstance(name, str) or not isinstance(record, dict) or set(record) != {'sha256', 'bytes_b64'}:
            raise TelemetryStateError('malformed telemetry entry')
        path = Path(name)
        if path.is_absolute() or '..' in path.parts:
            raise TelemetryStateError('unsafe telemetry closure path')
        try:
            relative = (repository / path).relative_to(install)
        except ValueError as exc:
            raise TelemetryStateError('telemetry belongs to another install') from exc
        allowed = (relative == Path('runs') / run_id / 'events.jsonl' or
                   relative == Path('metrics') / (spec_id + '.verification.json') or
                   relative == Path('metrics') / (spec_id + '.validation.json') or
                   relative == Path('metrics') / 'economics' / run_id / (spec_id + '.json') or
                   (len(relative.parts) == 2 and relative.parts[0] == 'metrics' and
                    re.fullmatch(r'\d{4}-\d{2}-\d{2}_\d+_' + re.escape(spec_id) + r'\.yaml', relative.name)))
        if not allowed or not is_run_telemetry(relative):
            raise TelemetryStateError('telemetry closure path is not owned by this close')
        try:
            data = base64.b64decode(record['bytes_b64'], validate=True)
        except (ValueError, TypeError) as exc:
            raise TelemetryStateError('malformed telemetry bytes') from exc
        total += len(record['bytes_b64'])
        if total > 8 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != record['sha256']:
            raise TelemetryStateError('telemetry closure hash/bound mismatch')
        closure[name] = data
    trailers = ['Nightshift-Run-ID: ' + run_id]
    trailers += ['Nightshift-Transition: ' + json.dumps(row, sort_keys=True, separators=(',', ':')) for row in rows]
    return closure, trailers


def record_observed_terminal(repository: Path, install: Path, spec_id: str, run_id: str) -> None:
    """Retain actual postcommit telemetry; this is not a lifecycle authority."""
    repository = Path(repository)
    subject = subprocess.check_output(['git', '-C', str(repository), 'log', '-1', '--format=%s'], text=True).strip()
    if subject not in {f'chore: mark {spec_id} done', f'chore: mark {spec_id} blocked'}:
        raise TelemetryStateError('terminal observation requires the actual terminal commit')
    receipt = telemetry_path(install, Path('runs') / run_id / 'terminal-receipt.json', postcommit=True)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    value = {'spec': spec_id, 'run': run_id,
             'terminal_commit': subprocess.check_output(['git', '-C', str(repository), 'rev-parse', 'HEAD'], text=True).strip(),
             'terminal_time': subprocess.check_output(['git', '-C', str(repository), 'log', '-1', '--format=%cI'], text=True).strip()}
    if receipt.exists() and json.loads(receipt.read_text()) != value:
        raise TelemetryStateError('observed terminal receipt cannot be replaced')
    receipt.write_text(json.dumps(value, sort_keys=True) + '\n')


def resolve_telemetry_destination(path: Path) -> Path:
    """Route an explicitly named run output while preserving unrelated outputs."""
    path = Path(path)
    for install in path.resolve().parents:
        if (install / 'config.yaml').is_file():
            relative = path.resolve().relative_to(install)
            return telemetry_path(install, relative) if is_run_telemetry(relative) else path
    return path


def coalesce_metrics(rows: list[dict]) -> list[dict]:
    """Join preterminal measurements and actual postcommit projection by run.

    Preserve measured optional fields; actual terminal identity/time supersedes
    preterminal commit metadata. Distinct observed terminal commits are retained
    as separate rows rather than silently treating them as the same authority.
    """
    result, positions = [], {}
    def terminal(row):
        spec = row.get('task_id') or row.get('spec_id')
        return (row.get('commit') or {}).get('message') in {
            f'chore: mark {spec} done', f'chore: mark {spec} blocked'}
    for row in deduplicate(rows):
        run, spec = row.get('run_id'), row.get('task_id') or row.get('spec_id')
        if not run or not spec:
            result.append(row)
            continue
        key = (str(spec), str(run))
        if key not in positions:
            positions[key] = len(result)
            result.append(row)
            continue
        index = positions[key]
        previous = result[index]
        if terminal(previous) and terminal(row) and (previous.get('commit') or {}).get('hash') != (row.get('commit') or {}).get('hash'):
            result.append(row)
            continue
        measured, observed = (previous, row) if terminal(row) else (row, previous)
        merged = {**observed, **measured}
        if terminal(observed):
            for field in ('commit', 'completed_at', 'status', 'outcome', 'resolution'):
                if field in observed:
                    merged[field] = observed[field]
        result[index] = merged
    return result
