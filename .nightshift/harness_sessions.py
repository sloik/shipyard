"""SPEC255: private, identifiers-only session pointers, never transcript contents.

Only record() and StatusStore write lineage. Read surfaces use an immutable
SQLite reader; locating a transcript uses directory entries/stat, never open().
Capture failures are deliberately non-fatal at the hook/CLI boundary.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import stat
import sys

ROLES = frozenset({'coordinator', 'orchestrator', 'worker', 'verifier', 'ac_review', 'research', 'unblock', 'other'})
HARNESSES = frozenset({'claude-code', 'codex', 'hermes', 'other'})
CAPTURE_SOURCES = frozenset({'hook', 'skill_launch', 'self_report'})
IDENTITY = re.compile(r'[A-Za-z0-9_.:-]{1,160}\Z')
FIELDS = ('spec_id', 'run_id', 'role', 'harness', 'native_session_id', 'native_agent_id',
          'parent_native_session_id', 'model', 'agent_type', 'worktree_fingerprint',
          'first_seen_at', 'last_seen_at', 'ended_at', 'capture_source')
KEY = ('spec_id', 'run_id', 'role', 'harness', 'native_session_id', 'native_agent_id')
WARNING = 'WARNING: harness session capture unavailable'


def unique_pairs(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError('lineage duplicate JSON key')
        data[key] = value
    return data


def utc(value=None):
    if value is None:
        parsed = datetime.now(timezone.utc)
    elif isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    else:
        raise ValueError('lineage timestamp invalid')
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError('lineage requires explicit timezone')
    return parsed.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def normalize(row):
    from observability_store import _sanitize, ObservabilityStoreError
    if not isinstance(row, dict) or set(row) != set(FIELDS):
        raise ValueError('lineage fields invalid')
    data = dict(row)
    for name in ('first_seen_at', 'last_seen_at', 'ended_at'):
        if name == 'ended_at' and data[name] is None:
            continue
        if data[name] is None:
            raise ValueError('lineage timestamp missing')
        data[name] = utc(data[name])
    try:
        _sanitize(data)
    except ObservabilityStoreError:
        raise ValueError('lineage sensitive value refused') from None
    if any(isinstance(value, str) and re.search(r'(?i)(?:^sk-(?:proj-|svcacct-)?[a-z0-9_-]{8,}|(?:api[_-]?key|secret|password|token|authorization|bearer)[:=])', value) for value in data.values()):
        raise ValueError('lineage secret-shaped value refused')
    for name in FIELDS:
        if name.endswith('_at') or name == 'worktree_fingerprint':
            continue
        if data[name] is None and name in {'native_agent_id', 'parent_native_session_id'}:
            continue
        if not isinstance(data[name], str) or not IDENTITY.fullmatch(data[name]):
            raise ValueError('lineage requires bounded identity codes')
    if data['role'] not in ROLES or data['harness'] not in HARNESSES or data['capture_source'] not in CAPTURE_SOURCES:
        raise ValueError('lineage closed vocabulary invalid')
    if not isinstance(data['worktree_fingerprint'], str) or not re.fullmatch('[0-9a-f]{64}', data['worktree_fingerprint']):
        raise ValueError('lineage worktree fingerprint invalid')
    for name in ('first_seen_at', 'last_seen_at', 'ended_at'):
        if name == 'ended_at' and data[name] is None:
            continue
        if data[name] is None:
            raise ValueError('lineage timestamp missing')
        data[name] = utc(data[name])
    if data['last_seen_at'] < data['first_seen_at'] or data['ended_at'] is not None and data['ended_at'] < data['first_seen_at']:
        raise ValueError('lineage clocks reversed')
    if data['ended_at'] is not None:
        data['last_seen_at'] = max(data['last_seen_at'], data['ended_at'])
    return data


def specs_directory(project_root, explicit=None):
    if explicit is not None:
        return Path(explicit).resolve()
    root = Path(project_root).resolve()
    for path in (root / '.nightshift/specs', root / 'canonical/specs', root / 'specs'):
        if path.is_dir():
            return path
    return root / '.nightshift/specs'


def known_spec(specs_dir, identity):
    if not isinstance(identity, str) or not IDENTITY.fullmatch(identity):
        return False
    from spec_frontmatter import parse_spec_file
    found = []
    for path in Path(specs_dir).glob(identity + '*.md'):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            if parse_spec_file(path).frontmatter.get('id') == identity:
                found.append(path)
        except (ValueError, OSError):
            continue
    return len(found) == 1


def record(*, project_root, spec_id, run_id=None, role='worker', harness,
           native_session_id, native_agent_id=None, parent_native_session_id=None,
           model='unknown', agent_type='unknown', capture_source='self_report',
           first_seen_at=None, last_seen_at=None, ended_at=None, specs_dir=None):
    """Known spec, possibly unknown run; no guessed identity or parallel store."""
    from status_store import StatusStore
    directory = specs_directory(project_root, specs_dir)
    if not known_spec(directory, spec_id):
        return None
    if run_id is not None and not isinstance(run_id, str):
        raise ValueError('lineage run identity invalid')
    first = utc(first_seen_at)
    row = normalize(dict(spec_id=spec_id, run_id=run_id or 'unknown-run', role=role, harness=harness,
        native_session_id=native_session_id, native_agent_id=native_agent_id,
        parent_native_session_id=parent_native_session_id, model=model or 'unknown',
        agent_type=agent_type or 'unknown', capture_source=capture_source,
        worktree_fingerprint=hashlib.sha256(str(Path(project_root).resolve()).encode()).hexdigest(),
        first_seen_at=first, last_seen_at=first if last_seen_at is None else last_seen_at, ended_at=ended_at))
    return StatusStore.for_specs_dir(directory).record_harness_session(row)


def read_rows(specs_dir, spec_id=None, run_id=None, *, include_id=False):
    """No migration, WAL/shm creation, checkpoint or lineage writes on a read."""
    from status_store import default_db_path_for_specs_dir
    path = default_db_path_for_specs_dir(Path(specs_dir))
    if not path.exists():
        return []
    if path.is_symlink() or Path(str(path) + '-wal').exists():
        raise ValueError('lineage read unavailable: pending WAL or symlink')
    filters, values = [], []
    for name, value in (('spec_id', spec_id), ('run_id', run_id)):
        if value is not None:
            if not isinstance(value, str) or not IDENTITY.fullmatch(value):
                raise ValueError('lineage query identity invalid')
            filters.append(name + '=?'); values.append(value)
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='harness_sessions'").fetchone() is None:
                return []
            sql = 'SELECT ' + ('id,' if include_id else '') + ','.join(FIELDS) + ' FROM harness_sessions'
            if filters:
                sql += ' WHERE ' + ' AND '.join(filters)
            return [dict(row) for row in conn.execute(sql + ' ORDER BY first_seen_at,id', values)]
    except sqlite3.Error:
        raise ValueError('lineage read unavailable') from None


def env_identity(environ=None):
    env = os.environ if environ is None else environ
    for name, harness in (('CLAUDE_CODE_SESSION_ID', 'claude-code'), ('CODEX_THREAD_ID', 'codex'), ('HERMES_SESSION_ID', 'hermes')):
        value = env.get(name, '')
        if isinstance(value, str) and value.strip():
            return {'harness': harness, 'native_session_id': value.strip()}
    return None


def _regular_stat(path):
    # Stat only, also refusing symlink components. Never inspect transcript data.
    for part in (path, *path.parents):
        if part.is_symlink():
            raise ValueError('lineage transcript symlink')
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('lineage transcript not regular')
    return info


def transcript_locator(project_root, row, *, home=None, environ=None):
    """Documented Claude layout only; unsupported/ambiguous locations stay unknown."""
    if row['harness'] != 'claude-code':
        return None
    env = os.environ if environ is None else environ
    home = (Path.home() if home is None else Path(home)).resolve()
    root = Path(env.get('CLAUDE_CONFIG_DIR') or home / '.claude')
    encoded = re.sub('[^A-Za-z0-9]', '-', str(Path(project_root).resolve()))
    override = env.get('CLAUDE_CODE_PROJECT_DIR_NAME') if env.get('CLAUDE_CONFIG_DIR') else None
    if override and re.fullmatch('[A-Za-z0-9_-]{1,64}', override) and override.lower() not in {'con','prn','aux','nul',*(f'com{i}' for i in range(1,10)),*(f'lpt{i}' for i in range(1,10))}:
        encoded = override
    if len(encoded) > 200:
        return None  # Documented hash suffix, algorithm not established here.
    session, agent = row['native_session_id'], row['native_agent_id']
    if not IDENTITY.fullmatch(session) or agent is not None and not IDENTITY.fullmatch(agent):
        raise ValueError('lineage locator identity invalid')
    relative = Path(session + '.jsonl') if agent is None else Path(session) / 'subagents' / ('agent-' + agent + '.jsonl')
    direct = root / 'projects' / encoded / relative
    fingerprint = hashlib.sha256(str(Path(project_root).resolve()).encode()).hexdigest()
    if row['worktree_fingerprint'] == fingerprint:
        return direct
    # A deleted worker path cannot be reconstructed from its one-way fingerprint.
    # Filename-only discovery is bounded and never reads another transcript.
    candidates = []
    for number, parent in enumerate((root / 'projects').glob('*')):
        if number >= 10000:
            return None
        candidate = parent / relative
        if not parent.is_symlink() and candidate.exists():
            candidates.append(candidate)
    return candidates[0] if len(candidates) == 1 else None


def resume_hint(project_root, row):
    harness = row['harness']
    if harness not in {'claude-code', 'codex'}:
        return None
    session = row['parent_native_session_id'] or row['native_session_id'] if row['native_agent_id'] else row['native_session_id']
    if not session or not IDENTITY.fullmatch(session):
        return None
    hint = ['claude', '--resume', session, '--fork-session'] if harness == 'claude-code' else ['codex', 'resume', session]
    # Child messaging survival across restart is unverified, so never promise it.
    return shlex.join(hint) + (' # then SendMessage to ' + row['native_agent_id'] + '; survival unverified' if row['native_agent_id'] else '')


def retention(project_root, *, harness='claude-code', home=None, managed_paths=None, environ=None):
    if harness != 'claude-code':
        return {'days': None, 'source': 'unknown', 'warnings': []}
    env = os.environ if environ is None else environ
    home = (Path.home() if home is None else Path(home)).resolve()
    config = Path(env.get('CLAUDE_CONFIG_DIR') or home / '.claude')
    if managed_paths is None:
        managed_paths = [Path('/Library/Application Support/ClaudeCode/managed-settings.json')] if sys.platform == 'darwin' else [Path('/etc/claude-code/managed-settings.json')]
    paths = [(p, 'managed') for p in managed_paths] + [
        (Path(project_root) / '.claude/settings.local.json', 'project-local'),
        (Path(project_root) / '.claude/settings.json', 'project'), (config / 'settings.json', 'user')]
    selected = None
    try:
        for path, source in paths:
            if not path.exists():
                continue
            _regular_stat(path)
            if path.stat().st_size > 1024 * 1024:
                raise ValueError('settings too large')
            data = json.loads(path.read_text(), object_pairs_hook=unique_pairs)
            if not isinstance(data, dict):
                raise ValueError('settings not object')
            if 'cleanupPeriodDays' in data:
                days = data['cleanupPeriodDays']
                if type(days) is not int or days < 1 or days > 365000:
                    raise ValueError('invalid retention')
                if selected is None:
                    selected = {'days': days, 'source': source, 'warnings': []}
    except (OSError, ValueError, TypeError):
        return {'days': None, 'source': 'unknown', 'warnings': ['WARNING: harness retention unavailable']}
    return selected or {'days': 30, 'source': 'default', 'warnings': []}


def expiring_window(specs_dir, override=None):
    if override is not None:
        value = override
    else:
        from config_migrations import load_config_documents, merge_config_documents
        path = Path(specs_dir).parent / 'config.yaml'
        config = merge_config_documents(load_config_documents(path.read_text())) if path.exists() else {}
        value = config.get('harness_sessions', {}).get('expiring_within_days', 21)
    if type(value) is not int or not 0 <= value <= 365000:
        raise ValueError('lineage expiry window invalid')
    return value


def describe_row(project_root, row, *, within=21, now=None, home=None, environ=None, managed_paths=None):
    result = dict(row)
    path = transcript_locator(project_root, row, home=home, environ=environ)
    state, info = 'unknown', None
    if path is not None:
        try:
            info = _regular_stat(path); state = 'present'
        except FileNotFoundError:
            state = 'missing'
        except (OSError, ValueError):
            pass
    policy = retention(project_root, harness=row['harness'], home=home, managed_paths=managed_paths, environ=environ)
    expires = datetime.fromtimestamp(info.st_mtime, timezone.utc) + timedelta(days=policy['days']) if info is not None and policy['days'] is not None else None
    clock = datetime.fromisoformat(utc(now).replace('Z','+00:00'))
    retention_state = ('missing' if state == 'missing' else 'unknown' if expires is None
                       else 'expiring' if expires <= clock + timedelta(days=within) else 'ok')
    hint = resume_hint(project_root, row)
    resumability = ('gone' if state == 'missing' else 'transcript_only' if state == 'present' and row['native_agent_id']
                    else 'resumable' if state == 'present' and hint else 'unknown')
    result.update(transcript_state=state, resume_hint=hint, resumability=resumability,
        expires_at=utc(expires) if expires is not None else None, retention_state=retention_state,
        retention_source=policy['source'], warnings=policy['warnings'])
    return result


def sessions(project_root, *, specs_dir=None, spec_id=None, run_id=None, within=None, expiring=False, include_id=False, **observation):
    directory = specs_directory(project_root, specs_dir)
    window = expiring_window(directory, within)
    rows = [describe_row(project_root, row, within=window, **observation) for row in read_rows(directory, spec_id, run_id, include_id=include_id)]
    if expiring:
        rows = [row for row in rows if row['retention_state'] == 'expiring']
    return rows


def tree(rows):
    """Lossless run/role grouping; ambiguous parent matches are never guessed."""
    groups, nodes = {}, [dict(row, children=[]) for row in rows]
    for index, row in enumerate(rows):
        parents = [number for number, candidate in enumerate(rows)
                   if number != index and row['native_agent_id'] is not None
                   and row['parent_native_session_id'] is not None
                   and candidate['native_agent_id'] is None
                   and candidate['native_session_id'] == row['parent_native_session_id']
                   and candidate['harness'] == row['harness'] and candidate['run_id'] == row['run_id']
                   and candidate['spec_id'] == row['spec_id']]
        if len(parents) == 1:
            nodes[parents[0]]['children'].append(nodes[index])
        else:
            groups.setdefault(row['run_id'], {}).setdefault(row['role'], []).append(nodes[index])
    return groups


def resolve_capture_spec(project_root, directory, env):
    explicit = env.get('NIGHTSHIFT_SPEC_ID') or env.get('NIGHTSHIFT_SELECTED_SPEC_ID')
    if explicit:
        return explicit if known_spec(directory, explicit) else None
    # Only identity-bearing current claim/heartbeat records; never choose a spec
    # by branch, latest mtime, last run or the existence of any active card.
    found = set()
    from telemetry_state import telemetry_roots
    for base in telemetry_roots(Path(directory).parent, 'runs'):
        for pattern in ('*/heartbeat.json', '*/claim.json', '*/*/heartbeat.json'):
            for path in base.glob(pattern):
                if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
                    continue
                data = json.loads(path.read_text(), object_pairs_hook=unique_pairs)
                if data.get('run_id') == env.get('NIGHTSHIFT_RUN_ID') and env.get('NIGHTSHIFT_RUN_ID') and known_spec(directory, data.get('spec_id')):
                    found.add(data['spec_id'])
    return next(iter(found)) if len(found) == 1 else None


def capture(project_root, *, role='worker', spec_id=None, run_id=None, payload=None, environ=None,
            native_agent_id=None, native_session_id=None, harness=None, parent_native_session_id=None,
            model=None, agent_type=None, source='self_report', specs_dir=None):
    env = dict(os.environ if environ is None else environ)
    directory = specs_directory(project_root, specs_dir)
    identity = spec_id or resolve_capture_spec(project_root, directory, env)
    if not identity or not known_spec(directory, identity):
        return None
    ended = None
    if payload is not None:
        if not isinstance(payload, dict) or payload.get('hook_event_name') not in {'SessionStart','SubagentStart','SubagentStop'}:
            raise ValueError('lineage hook payload invalid')
        harness, native_session_id = 'claude-code', payload.get('session_id')
        native_agent_id = payload.get('agent_id') if payload['hook_event_name'] != 'SessionStart' else None
        if payload['hook_event_name'] != 'SessionStart':
            if not native_agent_id:
                raise ValueError('lineage child identity missing')
            parent_native_session_id = native_session_id
        model, agent_type = payload.get('model') or model, payload.get('agent_type') or agent_type
        source = 'hook'
        ended = utc() if payload['hook_event_name'] == 'SubagentStop' else None
    if native_session_id is None:
        observed = env_identity(env)
        if observed is None:
            return None
        harness, native_session_id = observed['harness'], observed['native_session_id']
    return record(project_root=project_root, specs_dir=directory, spec_id=identity,
        run_id=run_id or env.get('NIGHTSHIFT_RUN_ID'), role=role, harness=harness,
        native_session_id=native_session_id, native_agent_id=native_agent_id,
        parent_native_session_id=parent_native_session_id, model=model or env.get('NIGHTSHIFT_MODEL') or 'unknown',
        agent_type=agent_type or 'unknown', capture_source=source, first_seen_at=ended, ended_at=ended)


def install_hooks(project_root, *, install_dir=None):
    """Explicit fixture/operator action only; never run while importing/capturing."""
    root = Path(project_root).resolve()
    install = Path(install_dir or Path(__file__).parent).resolve()
    path = root / '.claude/settings.json'
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('lineage hook settings symlink')
    data = json.loads(path.read_text(), object_pairs_hook=unique_pairs) if path.exists() else {}
    if not isinstance(data, dict) or not isinstance(data.get('hooks', {}), dict):
        raise ValueError('lineage hook settings invalid')
    hooks = data.setdefault('hooks', {})
    command = shlex.join([str(install / 'hooks/harness-session-capture.sh'), '--project-root', str(root)])
    import yaml
    registration = yaml.safe_load((install / 'hooks/guard-registry.yaml').read_text())['harness_capture_hooks']
    if registration != {'marker':'nightshift-harness-lineage', 'script':'hooks/harness-session-capture.sh', 'events':['SessionStart','SubagentStart','SubagentStop']}:
        raise ValueError('lineage hook registration invalid')
    for event in registration['events']:
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            raise ValueError('lineage hook entries invalid')
        entries[:] = [entry for entry in entries if not isinstance(entry, dict) or not entry.get('nightshift-harness-lineage')]
        entries.append({'nightshift-harness-lineage': True, 'hooks': [{'type':'command','command':command,'timeout':10}]})
    path.parent.mkdir(parents=True, exist_ok=True)
    import tempfile
    with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,prefix='.lineage-',delete=False) as output:
        temporary = Path(output.name)
        output.write(json.dumps(data, indent=2) + '\n')
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def _main(argv=None):
    class CaptureParser(argparse.ArgumentParser):
        def error(self, message):
            raise ValueError('lineage capture arguments invalid')
    parser = CaptureParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for command in ('record','hook','install-hooks'):
        p = sub.add_parser(command); p.add_argument('--project-root', type=Path, default=Path.cwd()); p.add_argument('--specs-dir', type=Path)
        if command != 'install-hooks':
            p.add_argument('--spec-id'); p.add_argument('--run-id'); p.add_argument('--role', default=None)
            p.add_argument('--self', action='store_true'); p.add_argument('--harness'); p.add_argument('--native-session-id')
            p.add_argument('--native-agent-id'); p.add_argument('--parent-native-session-id'); p.add_argument('--model'); p.add_argument('--agent-type')
    args = parser.parse_args(argv)
    try:
        if args.command == 'install-hooks':
            install_hooks(args.project_root)
        else:
            payload = json.loads(sys.stdin.read(65537), object_pairs_hook=unique_pairs) if args.command == 'hook' else None
            hook_types = {'nightshift-worker':'worker', 'nightshift-verifier':'verifier',
                          'nightshift-ac-review':'ac_review', 'nightshift-unblock':'unblock',
                          'nightshift-orchestrator':'orchestrator', 'Explore':'research'}
            role = args.role or ('coordinator' if payload and payload.get('hook_event_name') == 'SessionStart'
                                else hook_types.get(payload.get('agent_type'),'other') if payload else 'worker')
            capture(args.project_root, specs_dir=args.specs_dir, role=role, spec_id=args.spec_id, run_id=args.run_id,
                payload=payload, harness=args.harness, native_session_id=args.native_session_id,
                native_agent_id=args.native_agent_id, parent_native_session_id=args.parent_native_session_id,
                model=args.model, agent_type=args.agent_type, source='self_report' if args.self else 'skill_launch')
    except Exception:
        # No raw exception/payload/ID/path is copied into stderr or a report.
        print(WARNING, file=sys.stderr)
        return 1 if args.command == 'install-hooks' else 0
    return 0


def _adapter_environment(harness, environ=None):
    env = os.environ if environ is None else environ
    key = {'claude-code':'CLAUDE_CODE_SESSION_ID', 'codex':'CODEX_THREAD_ID', 'hermes':'HERMES_SESSION_ID'}.get(harness)
    return {'harness':harness,'native_session_id':env[key]} if key and env.get(key) else None


def _adapter_locator(harness, project_root, row, **options):
    return transcript_locator(project_root, {**row,'harness':harness}, **options)


def _adapter_hint(harness, project_root, row):
    return resume_hint(project_root, {**row,'harness':harness})


from functools import partial
from types import MappingProxyType
ADAPTERS = MappingProxyType({name: MappingProxyType({
    'env_identity':partial(_adapter_environment,name),
    'transcript_locator':partial(_adapter_locator,name),
    'resume_hint':partial(_adapter_hint,name),
    'retention':partial(retention,harness=name),
}) for name in sorted(HARNESSES)})


def main(argv=None):
    try:
        return _main(argv)
    except Exception:
        print(WARNING, file=sys.stderr)
        return 0


if __name__ == '__main__':
    raise SystemExit(main())
