"""SPEC310 shared kickoff observations. Admission precedes mutations; preview is advisory.

This module does not admit installation integrity, accept a verdict, merge or
terminalize a spec. The existing owners retain those responsibilities.
"""
from __future__ import annotations

import argparse
import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess

from spec_frontmatter import parse_spec_file
from scope_guard import _glob_match
from worktree_paths import assert_worktree_owner
from worktree_local_config import copy_local_config, load_local_config

MAX_OBSERVATION_BYTES = 8 * 1024 * 1024


class KickoffRefused(ValueError):
    def __init__(self, reason: str, observation: dict | None = None):
        super().__init__(reason)
        self.reason = reason
        self.observation = observation or {}


def _git(root: Path, *args: str, accepted=(0,)) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env['GIT_OPTIONAL_LOCKS'] = '0'
    result = subprocess.run(['git', '-C', str(root), *args], env=env,
        capture_output=True, timeout=30, check=False)
    if result.returncode not in accepted or len(result.stdout) > MAX_OBSERVATION_BYTES:
        raise KickoffRefused('kickoff_git_observation_unavailable')
    return result


def main_checkout(repo: Path, main_branch='main') -> tuple[Path, Path]:
    """Resolve the unique registered main checkout and this project's relative root."""
    repo = Path(repo).resolve()
    top = Path(_git(repo, 'rev-parse', '--show-toplevel').stdout.decode().strip()).resolve()
    relative = repo.relative_to(top)
    if not isinstance(main_branch, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]*', main_branch):
        raise KickoffRefused('kickoff_main_branch_invalid')
    raw = _git(top, 'worktree', 'list', '--porcelain', '-z').stdout.decode('utf-8')
    matches = []
    for block in raw.split('\0\0'):
        fields = dict(line.split(' ', 1) for line in block.split('\0') if ' ' in line)
        if fields.get('branch') == 'refs/heads/' + main_branch and fields.get('worktree'):
            matches.append(Path(fields['worktree']).resolve())
    if len(matches) != 1:
        raise KickoffRefused('kickoff_main_checkout_unavailable')
    return matches[0], matches[0] / relative


def kickoff_policy(*, dirty: bool, overlap: bool, allow_overlap: bool, permissions='unobserved') -> str:
    """One closed normalized refusal rule, reused at each actual observation boundary."""
    if any(type(value) is not bool for value in (dirty, overlap, allow_overlap)):
        return 'kickoff_inputs_invalid'
    if permissions not in ('unobserved', 'copied', 'absent', 'refused'):
        return 'kickoff_inputs_invalid'
    if dirty:
        return 'kickoff_main_tracked_changes'
    if overlap:
        return 'kickoff_scope_overlap'
    if permissions == 'refused':
        return 'kickoff_permissions_refused'
    return 'continue'


def clean_main(repo: Path, *, main_branch='main') -> dict:
    """Tracked and staged changes refuse; untracked paths are reported only."""
    top, project = main_checkout(repo, main_branch)
    head = _git(top, 'rev-parse', 'HEAD').stdout.decode().strip()
    staged = _git(top, 'diff', '--cached', '--name-only', '--no-renames', '-z', 'HEAD', '--').stdout
    working = _git(top, '-c', 'core.filemode=true', 'diff', '--name-only', '--no-renames', '-z', '--').stdout
    tracked = staged + b'\0' + working
    untracked = _git(top, 'ls-files', '--others', '--exclude-standard', '-z').stdout
    result = {'tracked': sorted(set(p.decode('utf-8') for p in tracked.split(b'\0') if p)),
              'untracked': sorted(set(p.decode('utf-8') for p in untracked.split(b'\0') if p)),
              'main_branch': main_branch, 'main_checkout': str(top), 'project_root': str(project),
              'main_commit': head}
    reason = kickoff_policy(dirty=bool(result['tracked']), overlap=False, allow_overlap=False)
    if reason != 'continue':
        raise KickoffRefused(reason, result)
    if _git(top, 'rev-parse', 'HEAD').stdout.decode().strip() != head:
        raise KickoffRefused('kickoff_original_source_changed', result)
    return result


def board_readback(spec_file: Path, *, online=True) -> dict:
    """Use the same read-only effective status interface as the board client."""
    import status_store
    parsed = parse_spec_file(spec_file)
    identity = parsed.frontmatter.get('id')
    if online:
        import board_ctl
        from urllib.parse import quote
        args = argparse.Namespace(project=None, specs_dir=str(spec_file.parent), port=None, control_port=None)
        try:
            value = board_ctl.Ctx(args).request('/api/spec/' + quote(str(identity), safe=''), timeout=1)
            seen = str(value['frontmatter']['status'])
            return {'seen': seen, 'board': 'in_progress' if seen == 'in_progress' else 'stale ' + seen, 'source': 'board'}
        except (board_ctl.CtlError, board_ctl._HttpStatus, KeyError, TypeError, ValueError):
            pass
    states = status_store.read_durable_states_readonly(
        status_store.default_db_path_for_specs_dir(spec_file.parent), [identity])
    view = status_store.effective_status_view(str(parsed.frontmatter.get('status', 'draft')),
        states.get(identity), spec_file.stat().st_mtime, spec_file)
    seen = str(view['effective'])
    return {'seen': seen, 'board': 'in_progress' if seen == 'in_progress' else 'stale ' + seen, 'source': 'offline'}


def _durable_state_for_safety(spec_file, identity):
    """Distinguish genuinely absent/empty store from unavailable durable state."""
    from status_store import default_db_path_for_specs_dir, read_durable_states_readonly
    db = default_db_path_for_specs_dir(Path(spec_file).parent)
    try:
        db.lstat()
    except FileNotFoundError:
        if any(os.path.lexists(str(db) + suffix) for suffix in ('-wal', '-shm')):
            raise KickoffRefused('kickoff_peer_state_unavailable', {'spec_id': identity})
        return None
    except OSError as error:
        raise KickoffRefused('kickoff_peer_state_unavailable', {'spec_id': identity}) from error
    if db.is_symlink() or not db.is_file():
        raise KickoffRefused('kickoff_peer_state_unavailable', {'spec_id': identity})
    states = read_durable_states_readonly(db, [identity])
    if identity not in states:
        raise KickoffRefused('kickoff_peer_state_unavailable', {'spec_id': identity})
    return states[identity]


def _peer_status_for_safety(spec_file, frontmatter):
    from status_store import effective_status_view
    identity = frontmatter['id']
    state = _durable_state_for_safety(spec_file, identity)
    # A tracked edit/clock is not a terminal owner observation. Admission must
    # retain every durable active worker until its owner records a later state.
    if state and state.get('status') == 'in_progress':
        return 'in_progress'
    return effective_status_view(str(frontmatter.get('status', 'draft')), state,
        Path(spec_file).stat().st_mtime, spec_file)['effective']


def _patterns(front: dict) -> list[str]:
    values = (front.get('scope') or {}).get('write') if isinstance(front.get('scope'), dict) else None
    if (not isinstance(values, list) or not values or any(not isinstance(p, str) or not p.strip()
            or p.startswith('/') or '..' in p.split('/') or '\\' in p for p in values)):
        raise KickoffRefused('kickoff_write_scope_unavailable')
    return values


def scopes_overlap(left: str, right: str) -> bool:
    """Conservative glob intersection; ambiguous wildcard intersections refuse.

    Shared scope matching supplies exact pattern/literal cases. Fixed directory
    prefixes bound wildcard pairs; a reported pair may overlap, never an inferred
    claim that arbitrary glob languages are disjoint.
    """
    if _glob_match(left, right) or _glob_match(right, left):
        return True
    def prefix(value):
        fixed = re.split(r'[*?\[]', value, maxsplit=1)[0]
        return fixed.rsplit('/', 1)[0] if any(c in value for c in '*?[') else value
    a, b = prefix(left), prefix(right)
    return not a or not b or a == b or a.startswith(b + '/') or b.startswith(a + '/')


_PARENT_ISSUER = object()


@dataclass(frozen=True)
class _KickoffPublication:
    """Exact bytes issued by the retained parent, never a caller declaration."""
    owner: object
    path: Path
    before_sha256: str
    expected: bytes
    config: bytes
    issuer: object


class _ParentKickoff(dict):
    """Process-local original capture; JSON labels cannot recreate this parent input."""
    def __init__(self, result, *, issuer):
        if issuer is not _PARENT_ISSUER:
            raise ValueError('kickoff_parent_issuer_required')
        super().__init__(result)
        self._issuer = issuer
        self._publication = None
        self._source = (Path(result['main_checkout']) / result['spec_relative_path']).read_bytes()
        self._config = (Path(result['main_checkout']) / result['spec_relative_path']).parent.parent.joinpath('config.yaml').read_bytes()
        self._index = _git(Path(result['main_checkout']), 'ls-files', '--stage', '-z').stdout
        if result['admission_kind'] == 'clean_kickoff':
            self._verify_initial_source()
        self['config_sha256'] = hashlib.sha256(self._config).hexdigest()
        self['index_sha256'] = hashlib.sha256(self._index).hexdigest()
        self._sealed = json.dumps(self, sort_keys=True, separators=(',', ':'))


    def _verify_initial_source(self):
        """No post-clean dirty snapshot becomes original parent authority."""
        top, revision = Path(self['main_checkout']), self['main_commit']
        expected = []
        for row in _git(top, 'ls-tree', '-r', '-z', '--full-tree', revision).stdout.split(b'\0'):
            if row:
                metadata, name = row.split(b'\t', 1)
                mode, _kind, oid = metadata.split(b' ')
                expected.append(mode + b' ' + oid + b' 0\t' + name + b'\0')
        spec = top / self['spec_relative_path']
        config = spec.parent.parent / 'config.yaml'
        spec_blob = _git(top, 'show', revision + ':' + self['spec_relative_path'], accepted=(0, 128))
        config_blob = _git(top, 'show', revision + ':' + config.relative_to(top).as_posix(), accepted=(0, 128))
        if (self._index != b''.join(expected) or spec_blob.returncode or config_blob.returncode
                or self._source != spec_blob.stdout or self._config != config_blob.stdout
                or _git(top, 'diff', '--quiet', '--', accepted=(0, 1)).returncode
                or _git(top, 'ls-files', '--stage', '-z').stdout != self._index
                or spec.read_bytes() != self._source or config.read_bytes() != self._config
                or _git(top, 'rev-parse', 'HEAD').stdout.decode().strip() != revision):
            raise KickoffRefused('kickoff_original_source_changed')


def kickoff_admission(repo: Path, spec_file: Path, *, main_branch='main', allow_overlap=False) -> dict:
    if type(allow_overlap) is not bool:
        raise KickoffRefused('kickoff_allow_overlap_invalid')
    result = clean_main(repo, main_branch=main_branch)  # first observation, before any caller mutation
    result['admission_kind'] = 'clean_kickoff'
    result = _current_peer_admission(repo, spec_file, result, allow_overlap)
    from known_limitations import kickoff_decision  # SPEC-NS-KIT-271: pin; stale plan stays held
    limitations = kickoff_decision(Path(result['project_root']), spec_file, main_branch)
    if limitations is not None:
        result['known_limitations'] = limitations
        if limitations['stale']:
            raise KickoffRefused('kickoff_known_limitation_reference_stale', result)
    return _ParentKickoff(result, issuer=_PARENT_ISSUER)


def _kickoff_publication_bytes(previous) -> bytes:
    """Recompute from hash-bound original bytes, never receipt/current bytes."""
    import io
    import yaml
    from spec_frontmatter import _split_frontmatter, _serialise_frontmatter
    if type(previous._source) is not bytes or hashlib.sha256(previous._source).hexdigest() != previous['spec_sha256']:
        raise KickoffRefused('kickoff_original_source_changed')
    # Match parse_spec_file's UTF-8/universal-newline read exactly.
    text = io.StringIO(previous._source.decode('utf-8'), newline=None).read()
    front, body, trailing = _split_frontmatter(text)
    data = yaml.safe_load(front) or {}
    data['status'] = 'in_progress'
    for key in ('blocked_reason', 'failure_reason', 'error_type'):
        data.pop(key, None)
    return ('---\n' + _serialise_frontmatter(data) + '---'
        + ('\n' if trailing else '') + body).encode('utf-8')


def publish_kickoff_status(repo: Path, spec_file: Path, previous: dict, *, store,
                           run_id: str, allow_overlap=False) -> None:
    """Publish default-mode start through the existing writer, preserving capture.

    Expected bytes are derived before the writer runs, exactly like the owned
    controller publication path. This issues no commit or status-store override.
    """
    from nightshift_coordinator import set_spec_status
    from telemetry_state import settings
    recheck_launch_admission(repo, spec_file, previous, allow_overlap=allow_overlap)
    if previous._publication is not None:
        raise KickoffRefused('kickoff_publication_already_issued')
    path = Path(previous['main_checkout']) / previous['spec_relative_path']
    config = path.parent.parent / 'config.yaml'
    policy = config.read_bytes()
    if settings(path.parent.parent)['in_progress_publication'] != 'commit':
        raise KickoffRefused('kickoff_publication_mode_changed')
    expected = _kickoff_publication_bytes(previous)
    receipt = _KickoffPublication(previous, path.resolve(), previous['spec_sha256'],
                                 expected, policy, _PARENT_ISSUER)
    if config.read_bytes() != policy:
        raise KickoffRefused('kickoff_publication_mode_changed')
    set_spec_status(path, 'in_progress', delivery_run_id=run_id, store=store)
    if path.read_bytes() != expected or config.read_bytes() != policy:
        raise KickoffRefused('kickoff_publication_bytes_changed')
    previous._publication = receipt


def commit_kickoff_status(repo: Path, spec_file: Path, previous: dict, *, allow_overlap=False):
    """Finish default publication, then observe its actual clean source anew.

    The original capture remains unchanged. Only its exact issued status bytes
    may enter this ordinary commit; hooks run normally and cannot change the
    accepted source contract or add another committed path.
    """
    recheck_launch_admission(repo, spec_file, previous, allow_overlap=allow_overlap)
    publication = previous._publication
    if type(publication) is not _KickoffPublication:
        raise KickoffRefused('kickoff_publication_required')
    top = Path(previous['main_checkout'])
    relative = previous['spec_relative_path']
    commit = _git(top, 'commit', '--only', '-m', f"chore: mark {previous['spec_id']} in_progress",
                  '--', relative, accepted=(0, 1))
    if commit.returncode:
        raise KickoffRefused('kickoff_publication_commit_failed')
    revision = _git(top, 'rev-parse', 'HEAD').stdout.decode().strip()
    before = previous['main_commit']
    if (_git(top, 'rev-list', '--parents', '-n', '1', revision).stdout.decode().split() != [revision, before]
            or _git(top, 'diff-tree', '--no-commit-id', '--name-only', '--no-renames', '-r', '-z', revision).stdout
                != relative.encode() + b'\0'
            or _git(top, 'show', revision + ':' + relative).stdout != publication.expected
            or _git(top, 'ls-tree', revision, '--', relative).stdout.split(b' ', 1)[0]
                != _git(top, 'ls-tree', before, '--', relative).stdout.split(b' ', 1)[0]):
        raise KickoffRefused('kickoff_publication_commit_changed')
    return kickoff_admission(repo, spec_file, main_branch=previous['main_branch'], allow_overlap=allow_overlap)


def _ordinary_kickoff_source_exact(previous, child, publication):
    """Retain original index identity; only exact own publication may be staged."""
    from telemetry_state import is_run_telemetry
    top = Path(previous['main_checkout'])
    if (hashlib.sha256(previous._config).hexdigest() != previous['config_sha256']
            or hashlib.sha256(previous._index).hexdigest() != previous['index_sha256']):
        return False
    allowed = {previous._index}
    own_name = previous['spec_relative_path'].encode('utf-8')
    own_records = [row.partition(b'\t')[0] for row in previous._index.split(b'\0')
                   if row.partition(b'\t')[2] == own_name]
    if len(own_records) != 1 or child.is_symlink():
        return False
    mode, _oid, stage = own_records[0].split(b' ')
    if (stage != b'0' or mode not in {b'100644', b'100755'}
            or bool(child.stat().st_mode & 0o111) != (mode == b'100755')):
        return False
    if publication is not None:
        records = previous._index.split(b'\0')
        relative = previous['spec_relative_path'].encode('utf-8')
        for index, record in enumerate(records):
            metadata, separator, name = record.partition(b'\t')
            if separator and name == relative:
                mode, _oid, stage = metadata.split(b' ')
                if stage != b'0':
                    return False
                blob = b'blob ' + str(len(publication.expected)).encode('ascii') + b'\0' + publication.expected
                records[index] = mode + b' ' + hashlib.sha1(blob).hexdigest().encode('ascii') + b' 0\t' + name
                allowed.add(b'\0'.join(records))
                break
    if _git(top, 'ls-files', '--stage', '-z').stdout not in allowed:
        return False
    changed = _git(top, '-c', 'core.filemode=true', 'diff', '--name-only', '--no-renames', '-z', '--').stdout
    for name in changed.split(b'\0'):
        if not name:
            continue
        selected = top / name.decode('utf-8')
        if selected == child:
            continue  # Exact original/publication bytes are checked separately.
        try:
            relative = selected.relative_to(child.parent.parent)
        except ValueError:
            return False
        if not is_run_telemetry(relative) or selected.is_symlink():
            return False
    return True


def recheck_launch_admission(repo: Path, spec_file: Path, previous: dict, *, allow_overlap=False) -> dict:
    """Fresh peer/own-source check using the ORIGINAL parent-retained clean kickoff.

    Not a clean-checkout attestation: owned telemetry/publication may now exist.
    No CLI accepts a caller-supplied prior result or skips initial clean kickoff.
    """
    if (type(previous) is not _ParentKickoff or getattr(previous, '_issuer', None) is not _PARENT_ISSUER
            or getattr(previous, '_sealed', None) != json.dumps(previous, sort_keys=True, separators=(',', ':'))
            or previous.get('admission_kind') not in {'clean_kickoff', 'controller_child_source_capture'}
            or previous.get('tracked') != [] or previous.get('reason') != 'kickoff_admitted'):
        raise KickoffRefused('kickoff_original_admission_required')
    top, project = main_checkout(repo, previous['main_branch'])
    if str(top) != previous.get('main_checkout') or str(project) != previous.get('project_root'):
        raise KickoffRefused('kickoff_original_source_changed')
    session = getattr(previous, '_controller_session', None)
    child = (top / previous['spec_relative_path']).resolve()
    if previous.get('admission_kind') == 'controller_child_source_capture':
        if (type(session) is not _ControllerSession or session.captures.get(child) is not previous):
            raise KickoffRefused('controller_original_owner_required')
        session.capture_for(child)
    elif session is not None:
        raise KickoffRefused('controller_original_owner_required')
    if session is None and (child.parent.parent / 'config.yaml').read_bytes() != previous._config:
        raise KickoffRefused('kickoff_original_source_changed')
    result = {'main_checkout': str(top), 'project_root': str(project),
        'main_branch': previous['main_branch'], 'initial_main_commit': previous['main_commit'],
        'admission_kind': 'launch_peer_recheck', 'clean_main_attestation': 'initial_only'}
    try:
        result = _current_peer_admission(repo, spec_file, result, allow_overlap, _session=session)
    except KickoffRefused:
        raise
    except (OSError, ValueError) as error:
        raise KickoffRefused('kickoff_original_source_changed') from error
    expected_sha = hashlib.sha256(session._expected(child)).hexdigest() if session is not None else previous.get('spec_sha256')
    publication = getattr(previous, '_publication', None)
    if publication is not None:
        if (session is not None or type(publication) is not _KickoffPublication
                or publication.issuer is not _PARENT_ISSUER or publication.owner is not previous
                or publication.path != child or publication.before_sha256 != previous.get('spec_sha256')
                or (child.parent.parent / 'config.yaml').read_bytes() != publication.config
                or publication.expected != _kickoff_publication_bytes(previous)):
            raise KickoffRefused('kickoff_original_source_changed', result)
        expected_sha = hashlib.sha256(publication.expected).hexdigest()
    if session is None and not _ordinary_kickoff_source_exact(previous, child, publication):
        raise KickoffRefused('kickoff_original_source_changed', result)
    if (result['spec_sha256'] != expected_sha or result['spec_id'] != previous.get('spec_id')
            or result['spec_relative_path'] != previous.get('spec_relative_path')
            or (session is None and _git(top, 'rev-parse', 'HEAD').stdout.decode().strip() != previous['main_commit'])):
        raise KickoffRefused('kickoff_original_source_changed', result)
    return result


def _inactive_malformed_requires_peer(top: Path, peer: Path) -> dict:
    """Recognize only an unambiguous committed inactive consumer, never a lane."""
    import stat
    import yaml
    from dependency_registry import parse_requires_specs_text
    from spec_frontmatter import _split_frontmatter, allowed_statuses_for_spec
    def refuse():
        raise KickoffRefused('kickoff_peer_source_unavailable')
    relative = peer.relative_to(top).as_posix()
    info = peer.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        refuse()
    raw = peer.read_bytes()
    head = _git(top, 'show', 'HEAD:' + relative, accepted=(0, 128))
    indexed = _git(top, 'show', ':' + relative, accepted=(0, 128))
    records = _git(top, 'ls-files', '--stage', '-z', '--', relative).stdout.rstrip(b'\0').split(b'\0')
    if (head.returncode or indexed.returncode or raw != head.stdout or raw != indexed.stdout
        or len(records) != 1):
        refuse()
    mode, _oid, stage = records[0].split(b'\t', 1)[0].split()
    if stage != b'0' or mode not in {b'100644', b'100755'}:
        refuse()
    try:
        front, _body, _newline = _split_frontmatter(raw.decode('utf-8'))
        _requirements, error = parse_requires_specs_text(front)
        if not error or not error.startswith('requires_specs frontmatter is malformed:'):
            refuse()
        tokens = list(yaml.scan(front))
        if any(isinstance(token, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken, yaml.tokens.TagToken)) for token in tokens):
            refuse()
        roots = []
        fields = {}
        for index, token in enumerate(tokens):
            if not isinstance(token, yaml.tokens.KeyToken):
                continue
            key = tokens[index + 1]
            if not isinstance(key, yaml.tokens.ScalarToken):
                refuse()
            if key.value == '<<':
                refuse()
            if token.start_mark.column == 0:
                roots.append((key.value, token.start_mark.index))
            if key.value in {'id', 'status', 'requires_specs'}:
                fields.setdefault(key.value, []).append((index, token, key))
        if any(len(fields.get(key, [])) != 1 for key in ('id', 'status', 'requires_specs')):
            refuse()
        selected = {}
        for name in ('id', 'status'):
            index, token, key = fields[name][0]
            value = tokens[index + 3]
            if (token.start_mark.column != 0 or not key.plain
                or not isinstance(tokens[index + 2], yaml.tokens.ValueToken)
                or not isinstance(value, yaml.tokens.ScalarToken) or not value.plain
                or value.start_mark.line != key.start_mark.line):
                refuse()
            selected[name] = value.value
        req_index, req_token, req_key = fields['requires_specs'][0]
        if req_token.start_mark.column != 0 or not req_key.plain:
            refuse()
        start = req_token.start_mark.index
        end = next((position for _name, position in roots if position > start), len(front))
        # The malformed region must be this one declared field. The rest is
        # parsed by the normal YAML loader, with no repaired replacement file.
        try:
            yaml.safe_load(front[start:end])
        except yaml.YAMLError:
            pass
        else:
            refuse()
        projection = yaml.safe_load(front[:start] + front[end:])
        if not isinstance(projection, dict) or any(type(projection.get(key)) is not str or projection[key] != value for key, value in selected.items()):
            refuse()
        identity, status = selected['id'], selected['status']
        if not re.fullmatch(r'[A-Z][A-Z0-9-]*', identity) or status not in allowed_statuses_for_spec(projection) or status == 'in_progress':
            refuse()
    except (yaml.YAMLError, UnicodeError, ValueError, IndexError) as error:
        raise KickoffRefused('kickoff_peer_source_unavailable') from error
    durable = _durable_state_for_safety(peer, identity)
    if durable and (durable.get('status') == 'in_progress'
                    or durable.get('status') not in allowed_statuses_for_spec(projection)):
        raise KickoffRefused('kickoff_peer_state_unavailable', {'spec_id': identity})
    if peer.read_bytes() != raw:
        refuse()
    return projection


def _current_peer_admission(repo, spec_file, result, allow_overlap, *, _session=None):
    top = Path(_git(repo, 'rev-parse', '--show-toplevel').stdout.decode().strip()).resolve()
    declared = Path(spec_file)
    declared = declared if declared.is_absolute() else Path(repo).resolve() / declared
    relative = declared.resolve().relative_to(top)
    main_spec = Path(result['main_checkout']) / relative
    parsed = parse_spec_file(main_spec)
    identity = parsed.frontmatter.get('id')
    if not isinstance(identity, str) or not re.fullmatch(r'[A-Z][A-Z0-9-]*', identity):
        raise KickoffRefused('kickoff_spec_identity_invalid')
    _durable_state_for_safety(main_spec, identity)  # availability also matters with no other peer files
    result.update(spec_sha256=hashlib.sha256(main_spec.read_bytes()).hexdigest(),
                  spec_relative_path=relative.as_posix())
    own = _patterns(parsed.frontmatter)
    overlaps = []
    def touches(front):
        value = front.get('touches')
        if (not isinstance(value, list) or not value or any(not isinstance(x, str) or
                x.strip() in {'', '.', '/', '*', '**'} for x in value)):
            return None
        return value
    own_touches = touches(parsed.frontmatter)
    seen_ids = {identity}
    for peer in sorted(main_spec.parent.glob('*.md')):
        if peer.name.startswith('_'):
            continue  # templates are not specs (validate_specs skips them too)
        if peer.is_symlink() or not peer.resolve().is_relative_to(top):
            raise KickoffRefused('kickoff_peer_source_unavailable')
        if peer.resolve() == main_spec.resolve():
            continue
        from spec_frontmatter import FrontmatterError
        malformed = False
        try:
            frontmatter = parse_spec_file(peer).frontmatter
        except FrontmatterError:
            frontmatter = _inactive_malformed_requires_peer(top, peer)
            malformed = True
        peer_id = frontmatter.get('id')
        if _session is not None and _session.excludes(peer, main_spec):
            continue
        if peer_id and peer_id in seen_ids:
            raise KickoffRefused('kickoff_spec_identity_ambiguous')
        if peer_id:
            seen_ids.add(peer_id)
        if not peer_id:
            if frontmatter.get('status') == 'in_progress':
                overlaps.append({'spec_id': 'unknown', 'kind': 'missing_active_identity'})
            continue
        if _peer_status_for_safety(peer, frontmatter) != 'in_progress':
            continue
        if malformed:
            raise KickoffRefused('kickoff_peer_source_unavailable')
        try:
            patterns = _patterns(frontmatter)
        except KickoffRefused:
            patterns = ['**']
        peer_touches = touches(frontmatter)
        if own_touches is None or peer_touches is None:
            overlaps.append({'spec_id': peer_id, 'kind': 'missing_or_coarse_touches'})
        else:
            overlaps.extend({'spec_id': peer_id, 'kind': 'touches', 'scope': a, 'peer_scope': b}
                for a in own_touches for b in peer_touches if scopes_overlap(a, b))
        overlaps.extend({'spec_id': peer_id, 'scope': a, 'peer_scope': b}
                        for a in own for b in patterns if scopes_overlap(a, b))
    result.update(spec_id=identity, overlaps=overlaps, allow_overlap=allow_overlap,
                  override_effect='diagnostic_only',
                  reason='kickoff_scope_overlap' if overlaps else 'kickoff_admitted')
    reason = kickoff_policy(dirty=False, overlap=bool(overlaps), allow_overlap=allow_overlap)
    if reason != 'continue':
        raise KickoffRefused(reason, result)
    return result


def permission_summary(records: list[dict], *, required: bool = True) -> dict:
    allowed = {'copied', 'unchanged', 'absent'}
    def optional_io_failure(row):
        return (required is False and isinstance(row, dict) and row.get('action') == 'failed'
                and row.get('reason') in {'copy_failed', 'source_read_failed'})
    refused = any(not isinstance(row, dict) or
                  (row.get('action') not in allowed and not optional_io_failure(row)) for row in records)
    state = 'refused' if refused else 'copied' if any(row.get('action') in {'copied', 'unchanged'} for row in records) else 'absent'
    warning = 'worker may hit approval prompts: local permission config absent' if state == 'absent' else ''
    if state != 'refused' and any(optional_io_failure(row) for row in records):
        warning = 'worker may hit approval prompts: optional local permission config unavailable'
    return {'permissions': state, 'records': records, 'warning': warning}


def prepare_worktree_permissions(repo: Path, worktree: Path, *, config=None) -> dict:
    """Called only after worktree creation/ownership proof, before any worker brief."""
    assert_worktree_owner(repo, worktree)
    settings = load_local_config(repo) if config is None else config
    result = permission_summary(copy_local_config(repo, worktree, config=settings),
                                required=settings.get('required', True))
    reason = kickoff_policy(dirty=False, overlap=False, allow_overlap=False, permissions=result['permissions'])
    if reason != 'continue':
        raise KickoffRefused(reason, result)
    return result


def seed_heartbeat(project_root: Path, spec_id: str, run_id: str, permissions: str, *, now=None) -> Path:
    if permissions not in {'copied', 'absent'} or not re.fullmatch(r'[A-Z][A-Z0-9-]*', spec_id):
        raise KickoffRefused('kickoff_heartbeat_seed_invalid')
    if not isinstance(run_id, str) or not re.fullmatch(r'[A-Za-z0-9._:-]+', run_id):
        raise KickoffRefused('kickoff_heartbeat_seed_invalid')
    now = now or datetime.now(timezone.utc)
    kit = Path(project_root) / '.nightshift'
    if not kit.is_dir() and (Path(project_root) / 'config.yaml').is_file():
        kit = Path(project_root)
    path = kit / 'reports/_wip' / f'orchestrator-progress-{spec_id}.md'
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (f'heartbeat_state: parent-seeded\nspec_id: {spec_id}\nrun_id: {run_id}\n'
            f'phase: worker\npermissions: {permissions}\ntimestamp: {now.isoformat()}\n')
    temporary = path.with_suffix('.tmp')
    temporary.write_text(body, encoding='utf-8')
    os.replace(temporary, path)
    return path


def open_lane_heads(repo: Path, specs_dir: Path, *, exclude_spec=None) -> dict[str, str]:
    active = []
    for path in Path(specs_dir).glob('*.md'):
        if path.name.startswith('_'):
            continue  # templates are not specs
        parsed = parse_spec_file(path)
        identity = parsed.frontmatter.get('id')
        if identity and identity != exclude_spec and board_readback(path, online=False)['seen'] == 'in_progress':
            active.append(identity)
    raw = _git(repo, 'worktree', 'list', '--porcelain', '-z').stdout.decode()
    heads = {}
    for block in raw.split('\0\0'):
        fields = dict(line.split(' ', 1) for line in block.split('\0') if ' ' in line)
        branch = fields.get('branch', '').removeprefix('refs/heads/')
        if any(re.search(r'(?<![A-Z0-9-])' + re.escape(identity) + r'(?![A-Z0-9-])', branch) for identity in active):
            heads[branch] = fields['HEAD']
    return heads


def merge_preview(repo: Path, candidate: str, *, main_branch='main', open_heads=None) -> dict:
    """Actual merge-tree preview; creates Git merge objects, never a merge/index change."""
    pairs = {main_branch: main_branch, **(open_heads or {})}
    results = []
    candidate = _git(repo, 'rev-parse', '--verify', '--end-of-options', candidate + '^{commit}').stdout.decode().strip()
    for label, ref in pairs.items():
        try:
            head = _git(repo, 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}').stdout.decode().strip()
            result = _git(repo, 'merge-tree', '--write-tree', '--name-only', '--no-messages', '-z', head, candidate, accepted=(0, 1))
            parts = result.stdout.decode('utf-8').split('\0')
            paths = []
            if result.returncode == 1:
                for path in parts[1:]:
                    if not path:
                        break
                    paths.append(path)
            results.append({'branch': label, 'head': head, 'conflicts': sorted(set(paths)),
                            'outcome': 'conflict' if result.returncode else 'clean'})
        except (OSError, ValueError, subprocess.SubprocessError):
            results.append({'branch': label, 'outcome': 'unavailable', 'conflicts': []})
    return {'advisory': True, 'candidate': candidate, 'branches': results, 'integration_authority': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    admission = commands.add_parser('admission')
    admission.add_argument('--repo', type=Path, required=True)
    admission.add_argument('--spec-file', type=Path, required=True)
    admission.add_argument('--main-branch', default='main')
    admission.add_argument('--allow-overlap', action='store_true')
    permissions = commands.add_parser('permissions')
    permissions.add_argument('--repo', type=Path, required=True)
    permissions.add_argument('--worktree', type=Path, required=True)
    readback = commands.add_parser('readback')
    readback.add_argument('--spec-file', type=Path, required=True)
    preview = commands.add_parser('merge-preview')
    preview.add_argument('--repo', type=Path, required=True)
    preview.add_argument('--candidate', required=True)
    preview.add_argument('--main-branch', default='main')
    preview.add_argument('--specs-dir', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'admission':
            result = kickoff_admission(args.repo, args.spec_file, main_branch=args.main_branch, allow_overlap=args.allow_overlap)
        elif args.command == 'permissions':
            result = prepare_worktree_permissions(args.repo, args.worktree)
        elif args.command == 'readback':
            result = board_readback(args.spec_file)
        else:
            result = merge_preview(args.repo, args.candidate, main_branch=args.main_branch,
                open_heads=open_lane_heads(args.repo, args.specs_dir))
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(json.dumps({'reason': getattr(error, 'reason', 'kickoff_observation_unavailable'),
                          'observation': getattr(error, 'observation', {})}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())


class _ControllerSession:
    """Existing coordinator's controller stack and exact owned-write receipts.

    This process-local object is never accepted from JSON/worker results. It is
    entered only by _run_main_spec; it neither delegates nor grants delivery.
    """
    def __init__(self, owner, root_spec, *, issuer):
        if issuer is not _PARENT_ISSUER:
            raise KickoffRefused('controller_original_owner_required')
        self._issuer = issuer
        self.owner, self.run_id = owner, owner.metrics.run_id
        self._original_owner = owner
        if not isinstance(self.run_id, str) or not self.run_id:
            raise KickoffRefused('controller_original_owner_required')
        self.root_entry = Path(root_spec).absolute()
        self.root_spec = self.root_entry.resolve()
        original = kickoff_admission(owner.project_root, self.root_spec,
            main_branch=str((owner.config.get('git') or {}).get('main_branch', 'main')))
        self.top = Path(original['main_checkout'])
        self.base = original['main_commit']
        self.initial = dict(original)
        self.sources, self.children, self.captures, self.produced, self.aliases = {}, {}, {}, {}, {}
        self.frames, self.open, self.completed, self.workers = [], True, set(), set()
        self.config = json.dumps(owner.config, sort_keys=True)
        config = owner._install_root() / 'config.yaml'
        self.config_entry = config.absolute()
        self.config_path = self.config_entry.resolve()
        self.config_link = os.readlink(self.config_entry) if self.config_entry.is_symlink() else None
        self.config_bytes = config.read_bytes() if config.exists() else None
        self._capture_tree(self.root_entry, set())
        root_id = parse_spec_file(self.root_spec).frontmatter['id']
        state = _durable_state_for_safety(self.root_spec, root_id)
        declared_active = parse_spec_file(self.root_spec).frontmatter.get('status') == 'in_progress'
        if (declared_active or (state or {}).get('status') == 'in_progress') and (not state or state.get('run_id') != self.run_id):
            raise KickoffRefused('controller_original_owner_required')
        self.event_log = getattr(owner, '_economics_log', None)
        self.event_path, self.event_before = None, b''
        if self.event_log is not None:
            from telemetry_state import telemetry_path
            self.event_path = telemetry_path(self.event_log.nightshift_dir,
                Path('runs') / self.event_log.run_id / 'events.jsonl').resolve()
            self.event_before = self.event_path.read_bytes() if self.event_path.exists() else b''
            if self.event_path.is_relative_to(self.top):
                blob = _git(self.top, 'show', self.base + ':' + self.event_path.relative_to(self.top).as_posix(), accepted=(0,128))
                if (blob.stdout if blob.returncode == 0 else b'') != self.event_before:
                    raise KickoffRefused('controller_unreceipted_source_change')
        owner._controller_session = self
        # Source capture precedes controller publication. It is not a child
        # launch admission: every actual child entry still scans current peers.
        for path, raw in self.sources.items():
            parsed = parse_spec_file(path)
            value = {**self.initial, 'admission_kind': 'controller_child_source_capture',
                'spec_id': parsed.frontmatter['id'], 'spec_sha256': hashlib.sha256(raw).hexdigest(),
                'spec_relative_path': path.relative_to(self.top).as_posix()}
            capture = _ParentKickoff(value, issuer=_PARENT_ISSUER)
            capture._controller_session = self
            self.captures[path] = capture
        self._seal()

    def _state_digest(self):
        value = {'owner': id(self.owner), 'original_owner': id(self._original_owner), 'run': self.run_id, 'root': str(self.root_spec),
            'initial': self.initial, 'top': str(self.top), 'root_entry': str(self.root_entry), 'base': self.base, 'open': self.open,
            'workers': sorted(str(p) for p in self.workers),
            'event_log': id(self.event_log), 'event_path': str(self.event_path),
            'event_before': hashlib.sha256(self.event_before).hexdigest(),
            'frames': [str(p) for p in self.frames], 'completed': sorted(str(p) for p in self.completed),
            'config': self.config, 'config_path': str(self.config_path), 'config_entry': str(self.config_entry),
            'config_link': self.config_link,
            'aliases': {str(p):[str(target),link] for p,(target,link) in self.aliases.items()},
            'config_sha256': hashlib.sha256(self.config_bytes).hexdigest() if self.config_bytes is not None else None,
            'sources': {str(p):hashlib.sha256(raw).hexdigest() for p,raw in self.sources.items()},
            'children': {str(p):[str(c) for c in rows] for p,rows in self.children.items()},
            'captures': {str(p):[id(c),c._sealed] for p,c in self.captures.items()},
            'produced': {str(p):[hashlib.sha256(raw).hexdigest() for raw in rows] for p,rows in self.produced.items()}}
        return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()

    def _seal(self):
        self._state_seal = self._state_digest()

    def _capture_tree(self, path, ancestors):
        entry = Path(path).absolute();path = entry.resolve()
        self.aliases[entry] = (path, os.readlink(entry) if entry.is_symlink() else None)
        if path in ancestors or path in self.sources:
            raise KickoffRefused('controller_child_identity_ambiguous')
        path.relative_to(self.top)
        raw = path.read_bytes();parsed = parse_spec_file(path)
        if not isinstance(parsed.frontmatter.get('id'), str):
            raise KickoffRefused('controller_child_identity_invalid')
        if any(parse_spec_file(other).frontmatter['id'] == parsed.frontmatter['id'] for other in self.sources):
            raise KickoffRefused('controller_child_identity_ambiguous')
        self.sources[path] = raw
        if parsed.frontmatter.get('type') == 'main':
            ids = parsed.frontmatter.get('implementation_order') or parsed.frontmatter.get('children')
            if not isinstance(ids, list) or not ids or any(not isinstance(x, str) for x in ids) or len(set(ids)) != len(ids):
                raise KickoffRefused('controller_children_invalid')
            entries = tuple(self.owner._child_spec_path(path, identity).absolute() for identity in ids)
            paths = tuple(child.resolve() for child in entries)
            if any(not child.is_file() or parse_spec_file(child).frontmatter.get('id') != identity for child, identity in zip(paths, ids)):
                raise KickoffRefused('controller_child_identity_invalid')
            self.children[path] = paths
            for child in entries:self._capture_tree(child, ancestors | {path})

    def _live(self):
        if (getattr(self, '_issuer', None) is not _PARENT_ISSUER or not getattr(self, 'open', False)
                or getattr(self.owner, '_controller_session', None) is not self
                or self.owner.metrics.run_id != self.run_id
                or getattr(self.owner, '_economics_log', None) is not self.event_log):
            raise KickoffRefused('controller_context_stale_or_foreign')
        try:
            intact = self._state_seal == self._state_digest()
        except (AttributeError, TypeError, ValueError):
            intact = False
        if not intact:raise KickoffRefused('controller_context_mutated')

    def _expected(self, path):
        return self.produced.get(path, [self.sources[path]])[-1]

    def _verify_environment(self):
        self._live()
        if (self.owner._install_root() / 'config.yaml').absolute() != self.config_entry:
            raise KickoffRefused('controller_config_changed')
        if json.dumps(self.owner.config, sort_keys=True) != self.config:
            raise KickoffRefused('controller_config_changed')
        if (self.config_entry.resolve() != self.config_path or
                (os.readlink(self.config_entry) if self.config_entry.is_symlink() else None) != self.config_link):
            raise KickoffRefused('controller_config_changed')
        current = self.config_path.read_bytes() if self.config_path.exists() else None
        if current != self.config_bytes:
            raise KickoffRefused('controller_config_changed')
        for parent,children in self.children.items():
            front = parse_spec_file(parent).frontmatter
            ids = front.get('implementation_order') or front.get('children') or []
            if (not isinstance(ids,list) or any(not isinstance(identity,str) for identity in ids)
                    or tuple(self.owner._child_spec_path(parent, identity).resolve() for identity in ids) != children):
                raise KickoffRefused('controller_child_membership_changed')
        for entry,(target,link) in self.aliases.items():
            if entry.resolve() != target or (os.readlink(entry) if entry.is_symlink() else None) != link:
                raise KickoffRefused('controller_contract_changed')
        for path in self.sources:
            if path.resolve() != path or path.is_symlink():
                raise KickoffRefused('controller_contract_changed')

    def _verify_contracts(self):
        self._verify_environment()
        for path in self.sources:
            if path.read_bytes() != self._expected(path):
                raise KickoffRefused('controller_contract_changed')

    def _verify_history(self, base=None, *, head='HEAD', dirty=True):
        base = base or self.base
        if _git(self.top, 'merge-base', '--is-ancestor', base, head).returncode:
            raise KickoffRefused('controller_source_changed')
        previous = base
        for revision in _git(self.top, 'rev-list', '--reverse', base + '..' + head).stdout.decode().splitlines():
            parents = _git(self.top, 'rev-list', '--parents', '-n', '1', revision).stdout.decode().split()
            if parents != [revision, previous]:
                raise KickoffRefused('controller_publication_parentage_changed')
            paths = _git(self.top, 'diff', '--name-only', '--no-renames', '-z', previous, revision).stdout.decode().split('\0')
            paths = [name for name in paths if name]
            if not paths:raise KickoffRefused('controller_unreceipted_commit')
            for name in paths:
                path = self.top / name
                mode = self._tree_mode(revision, name)
                expected_mode = self._tree_mode(previous, name) or '100644'
                if mode not in {'100644','100755'} or mode != expected_mode:
                    raise KickoffRefused('controller_publication_mode_changed')
                raw = _git(self.top, 'show', revision + ':' + name).stdout
                if raw not in self.produced.get(path, []):
                    raise KickoffRefused('controller_unreceipted_source_change')
            previous = revision
        # No path-prefix dirt allowance: each tracked dirty byte needs the
        # actual current owner's exact status/event production receipt.
        if not dirty:return
        names = set()
        for args in [('diff','--cached','--name-only','--no-renames','-z','HEAD'),
                     ('-c','core.filemode=true','diff','--name-only','--no-renames','-z')]:
            names.update(name for name in _git(self.top,*args).stdout.decode().split('\0') if name)
        for name in names:
            path = self.top / name
            if path.is_symlink() or not path.is_file():
                raise KickoffRefused('controller_unreceipted_source_change')
            index = _git(self.top,'ls-files','--stage','-z','--',name).stdout.decode().split('\0')
            entries = [line.split('\t',1)[0].split() for line in index if line]
            mode = self._tree_mode('HEAD',name) or '100644'
            if (len(entries)!=1 or entries[0][2]!='0' or entries[0][0]!=mode
                    or mode not in {'100644','100755'}
                    or ('100755' if path.stat().st_mode & 0o111 else '100644') != mode):
                raise KickoffRefused('controller_publication_mode_changed')
            baseline = _git(self.top,'show','HEAD:'+name,accepted=(0,128))
            allowed = self.produced.get(path,[]) + ([baseline.stdout] if baseline.returncode==0 else [])
            indexed = _git(self.top,'show',':'+name).stdout
            if indexed not in allowed or path.read_bytes() not in allowed:
                raise KickoffRefused('controller_unreceipted_source_change')

    def _tree_mode(self, revision, name):
        row = _git(self.top,'ls-tree','-z',revision,'--',name).stdout.decode().split('\0')[0]
        return row.split()[0] if row else None

    def verify(self):
        self._verify_contracts();self._verify_history()

    def enter(self, path):
        path = Path(path).resolve();self.verify()
        if self.workers:raise KickoffRefused('controller_sequential_worker_active')
        if path not in self.children or (self.frames and path not in self.children[self.frames[-1]]):
            raise KickoffRefused('controller_child_membership_changed')
        if not self.frames and path != self.root_spec:
            raise KickoffRefused('controller_original_owner_required')
        self.frames.append(path);self._seal()

    def leave(self, path):
        self._live()
        if not self.frames or self.frames[-1] != Path(path).resolve():
            self.close();raise KickoffRefused('controller_stack_changed')
        self.frames.pop();self._seal()
        if not self.frames:self.close()

    def close(self):
        self.open = False;self.frames = [];self.workers = set();self._state_seal = None
        owner = getattr(self, '_original_owner', None)
        if owner is not None and getattr(owner, '_controller_session', None) is self:
            owner._controller_session = None

    def capture_for(self, child):
        child = Path(child).resolve();self.verify()
        if self.workers:raise KickoffRefused('controller_sequential_worker_active')
        if not self.frames or child not in self.children[self.frames[-1]] or child in self.completed:
            raise KickoffRefused('controller_child_membership_changed')
        if child in self.frames:
            raise KickoffRefused('controller_cannot_delegate')
        return self.captures[child]

    def begin_worker(self, child):
        child = Path(child).resolve();self.capture_for(child)
        if child in self.children:
            raise KickoffRefused('controller_cannot_delegate')
        self.workers.add(child);self._seal()

    def end_worker(self, child):
        if not self.open:return
        self._live();self.workers.discard(Path(child).resolve());self._seal()

    def excludes(self, peer, child):
        child, peer = Path(child).resolve(), Path(peer).resolve()
        self._verify_contracts()
        if not self.frames or child not in self.children[self.frames[-1]]:
            raise KickoffRefused('controller_child_membership_changed')
        return peer in self.frames  # actual entered ancestors only, never a type whitelist

    def _adopt_delivery(self, path):
        """Consume only original protected owner integration/projection receipts."""
        from lifecycle import validate_delivery_closeout
        from status_store import StatusStore
        from spec_artifacts import derive_terminal_first_projection
        store = StatusStore.for_specs_dir(path.parent)
        receipt = validate_delivery_closeout(path, store=store, delivery_run_id=self.run_id,
            main_branch=self.initial['main_branch'])
        if receipt.get('protected') is not True or receipt.get('delivered') is not True:
            return False
        identity = parse_spec_file(path).frontmatter['id']
        decision = store.get_terminal_decision(identity, self.run_id)
        attempt = ((decision or {}).get('payload') or {}).get('merge_attempt') or {}
        merge = attempt.get('payload') or {}
        target, before = receipt['validated_revision'], merge.get('main_before')
        if (merge.get('main_after') != target or not isinstance(before, str)
                or not re.fullmatch(r'[0-9a-f]{40}', before) or not re.fullmatch(r'[0-9a-f]{40}', target)):
            raise KickoffRefused('controller_delivery_source_foreign')
        # An accepted child is not authority to bless unrelated prior main work.
        self._verify_history(head=before, dirty=False)
        if _git(self.top, 'merge-base', '--is-ancestor', before, target).returncode:
            raise KickoffRefused('controller_delivery_source_foreign')
        history = store.get_terminal_projection_history(identity, self.run_id)
        completed = [event['payload'] for event in history if event['payload'].get('phase') == 'completed']
        if completed:
            event = completed[-1]
            if (type(event.get('decision_id')) is not int or event.get('decision_id') != decision['decision_id'] or event.get('checkout_root') != str(self.top)
                    or 'completion_inputs' not in event):
                raise KickoffRefused('controller_projection_receipt_changed')
            closure, _trailers = derive_terminal_first_projection(self.top, identity, self.run_id,
                decision, event['spec_path'], event['base_head'], event['completion_inputs'], publication_store=store)
            if event.get('closure_sha256') != {name: hashlib.sha256(raw).hexdigest() for name, raw in closure.items()}:
                raise KickoffRefused('controller_projection_receipt_changed')
            if event['spec_path'] != path.relative_to(self.top).as_posix() or path.read_bytes() != closure[event['spec_path']]:
                raise KickoffRefused('controller_projection_receipt_changed')
            for name, raw in closure.items():
                selected = self.top / name
                if Path(name).is_absolute() or '..' in Path(name).parts or selected.is_symlink() or not selected.resolve().is_relative_to(self.top):
                    raise KickoffRefused('controller_projection_receipt_changed')
                if selected.read_bytes() != raw:raise KickoffRefused('controller_projection_receipt_changed')
                self.produced.setdefault(selected, []).append(raw)
            self._seal()
        elif path.read_bytes() != self._expected(path):
            raise KickoffRefused('controller_projection_receipt_required')
        self._verify_contracts()
        self._verify_history(target)
        self.base = target;self._seal()
        return True

    def publish_status(self, path, status):
        """Call the unchanged status writer and retain its exact produced bytes."""
        from spec_frontmatter import _serialise_frontmatter
        from nightshift_coordinator import set_spec_status
        path = Path(path).resolve();self._verify_environment()
        for other in self.sources:
            if other != path and other.read_bytes() != self._expected(other):
                raise KickoffRefused('controller_contract_changed')
        if path not in self.sources or (path not in self.frames and (not self.frames or path not in self.children[self.frames[-1]])):
            raise KickoffRefused('controller_child_membership_changed')
        if status not in {'in_progress', 'done'}:
            raise KickoffRefused('controller_publication_kind_invalid')
        try:
            if status == 'done':self._adopt_delivery(path)
            self._verify_contracts();self._verify_history()
            parsed = parse_spec_file(path)
            data = dict(parsed.frontmatter);data['status'] = status
            for key in ('blocked_reason', 'failure_reason', 'error_type'):data.pop(key, None)
            fm = _serialise_frontmatter(data)
            expected = ('---\n' + fm + '---' + ('\n' if parsed.end_delim_trailing_newline else '') + parsed.body).encode('utf-8')
            from telemetry_state import settings
            store_only = status == 'in_progress' and settings(path.parent.parent)['in_progress_publication'] == 'status-store'
            if store_only:expected = path.read_bytes()
            set_spec_status(path, status, delivery_run_id=self.run_id)
            if path.read_bytes() != expected:
                raise KickoffRefused('controller_publication_bytes_changed')
            if store_only:
                from status_store import StatusStore
                state = StatusStore.for_specs_dir(path.parent).get_state(data['id'])
                if not state or state.get('run_id') != self.run_id or state.get('status') != 'in_progress':
                    raise KickoffRefused('controller_publication_owner_changed')
            self.produced.setdefault(path, []).append(expected)
            if status == 'done':self.completed.add(path)
            self._seal()
            self._verify_contracts();self._verify_history()
        except BaseException:
            self.close();raise

    def emit_phase(self, spec_id, phase, finished):
        self._live()
        log = getattr(self.owner, '_economics_log', None)
        if log is None:return
        from telemetry_state import telemetry_path
        path = telemetry_path(log.nightshift_dir, Path('runs') / log.run_id / 'events.jsonl').resolve()
        if path != self.event_path or log.run_id != self.run_id or spec_id not in {parse_spec_file(p).frontmatter['id'] for p in self.sources}:
            raise KickoffRefused('controller_observation_owner_changed')
        before = path.read_bytes() if path.exists() else b''
        if before != self.produced.get(path, [self.event_before])[-1]:
            self.close();raise KickoffRefused('controller_observation_bytes_changed')
        event = 'phase_finished' if finished else 'phase_started'
        log.emit(event, spec_id=spec_id, phase=phase, **({'measurement_state': 'measured'} if finished else {}))
        after = path.read_bytes() if path.exists() else b''
        if after == before:return  # observational sink unavailable grants no source authority
        rows = after[len(before):].splitlines() if after.startswith(before) else []
        if len(rows) != 1:
            self.close();raise KickoffRefused('controller_observation_bytes_changed')
        row = json.loads(rows[0])
        if row.get('run_id') != self.run_id or row.get('spec_id') != spec_id or row.get('event') != event or row.get('phase') != phase:
            self.close();raise KickoffRefused('controller_observation_owner_changed')
        self.produced.setdefault(path, []).append(after);self._seal()
