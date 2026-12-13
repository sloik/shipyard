"""Observe complete managed producer provenance, never passing-test authority."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat

from nightshift_contracts.managed_payload import protocol_files
from nightshift_contracts import payload_validation
from .domain_catalog import _path

_LOADED_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def source_digest():
    path = Path(__file__)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('domain producer source is linked')
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != _LOADED_SOURCE_SHA256:
        raise ValueError('domain producer source changed after import')
    return digest


@dataclass(frozen=True)
class ProducerBinding:
    """Parent-process tool/subject binding, never serialized receipt authority.

    A separately materialized tool must contain the complete current managed
    payload. Selecting its location cannot select a different implementation.
    The existing native ledger owner still authenticates every result.
    """
    repository: Path
    root: Path
    pid: int
    kit_root: Path | None = None
    lease_fd: int | None = None

    @classmethod
    def bind(cls, repository, root, *, kit_root=None):
        value = cls(Path(repository).resolve(), Path(root).absolute(), os.getpid(),
                    None if kit_root is None else Path(kit_root).resolve())
        value.validate(repository)
        return value

    def validate(self, repository):
        from . import native_backend, domain_runs, domain_qualification
        source_digest()
        domain_runs.source_digest()
        domain_qualification.source_digest()
        repository = Path(repository).resolve()
        if (self.pid != os.getpid() or repository != self.repository
                or self.root == repository or self.root.is_relative_to(repository)):
            raise ValueError('domain_producer_binding_mismatch')
        if self.lease_fd is not None:
            held = os.fstat(self.lease_fd)
            lease = (self.root.parent / 'lease.lock').lstat()
            if (held.st_dev, held.st_ino) != (lease.st_dev, lease.st_ino):
                raise ValueError('domain_producer_lease_mismatch')
        current = observe(native_backend.producer_root())
        artifact = observe(self.root)
        resolved = Path(artifact['root'])
        if resolved != self.root or resolved == repository or resolved.is_relative_to(repository):
            raise ValueError('domain_producer_binding_mismatch')
        if current['files'] != artifact['files']:
            raise ValueError('domain_producer_execution_source_mismatch')
        allowed = {row['path'] for row in artifact['files']} | {artifact['metadata']['path']}
        if artifact['origin'] != 'installed':
            raise ValueError('domain_producer_artifact_namespace_required')
        for path in resolved.rglob('*'):
            if path.is_symlink() or (not path.is_dir() and path.relative_to(resolved).as_posix() not in allowed):
                raise ValueError('domain_producer_artifact_unmanaged_input')
        if self.kit_root is not None:
            from execution_context import validate_subject_kit_root
            if validate_subject_kit_root(repository, kit_root=self.kit_root) != self.kit_root:
                raise ValueError('domain_producer_subject_kit_mismatch')
        return resolved

    def services(self, repository):
        from . import native_backend
        return native_backend.ledger_services(tool_root=self.validate(repository), kit_root=self.kit_root,
            inherited_fds=() if self.lease_fd is None else (self.lease_fd,))


@contextmanager
def tool_artifact(repository, directory, *, kit_root=None):
    """Prepare one owned stable tool namespace and lease it through native use.

    A partial/foreign artifact is never repaired by guessing ownership. It is
    retained and refused; callers must use broader fresh verification instead.
    Existing managed files are updated in place under the lease, preserving
    every unchanged file's actual filesystem identity.
    """
    import fcntl
    from dataclasses import replace
    import managed_payload_provenance as payload
    from . import native_backend
    repository, directory = Path(repository).resolve(), Path(directory).absolute()
    if (directory != directory.resolve() or directory == repository
            or directory.is_relative_to(repository)):
        raise ValueError('domain_producer_artifact_directory_invalid')
    expected_owner = {'schema_version': 1, 'kind': 'owned-domain-tool-v1',
                      'repository': str(repository), 'uid': os.getuid()}
    owner_path = directory / 'owner.json'
    created = False
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        created = True
    except FileExistsError:
        metadata = directory.lstat()
        if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid()
                or stat.S_IMODE(metadata.st_mode) != 0o700):
            raise ValueError('domain_producer_artifact_owner_required')
    if created:
        with owner_path.open('x') as stream:
            json.dump(expected_owner, stream, sort_keys=True)
        owner_path.chmod(0o600)
    if (_regular(owner_path)['mode'] not in {'0600', '0644'}
            or json.loads(owner_path.read_text()) != expected_owner):
        raise ValueError('domain_producer_artifact_owner_required')
    descriptor = os.open(directory / 'lease.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        metadata = os.fstat(descriptor)
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                or metadata.st_nlink != 1 or stat.S_IMODE(metadata.st_mode) != 0o600):
            raise ValueError('domain_producer_artifact_lease_invalid')
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('domain_producer_artifact_busy') from exc
        source = native_backend.producer_root()
        original = observe(source)
        manifest = (payload.load_manifest(source / 'release-manifest.json', label='tool source manifest')
                    if original['origin'] == 'canonical' else payload.retained_manifest(source))
        target = directory / '.nightshift'
        names = {row['path'] for row in original['files']}
        if target.exists() or target.is_symlink():
            previous = observe(target)  # Complete prior manifest, bytes and modes.
            if previous['origin'] != 'installed' or {row['path'] for row in previous['files']} != names:
                raise ValueError('domain_producer_artifact_scope_changed')
            allowed = names | {payload_validation.MARKER}
            for path in target.rglob('*'):
                if path.is_symlink() or (not path.is_dir() and path.relative_to(target).as_posix() not in allowed):
                    raise ValueError('domain_producer_artifact_unmanaged_input')
        else:
            target.mkdir(mode=0o700)
        for row in original['files']:
            destination = target / row['path']
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not destination.exists() or _regular(destination) != {k: row[k] for k in ('sha256', 'mode')}:
                contents = (source / row['path']).read_bytes()
                if hashlib.sha256(contents).hexdigest() != row['sha256']:
                    raise ValueError('domain_producer_source_changed_during_copy')
                destination.write_bytes(contents)
                destination.chmod(int(row['mode'], 8))
        marker = {'kit_version': manifest['kit_version'], 'fingerprint': manifest['fingerprint'],
                  'schema_version': manifest['schema_version'], 'release_manifest': manifest}
        contents = json.dumps(marker, sort_keys=True) + '\n'
        marker_path = target / payload_validation.MARKER
        if not marker_path.exists() or marker_path.read_text() != contents:
            marker_path.write_text(contents)
            marker_path.chmod(0o600)
        if observe(source) != original:
            raise ValueError('domain_producer_source_changed_during_copy')
        binding = replace(ProducerBinding.bind(repository, target, kit_root=kit_root), lease_fd=descriptor)
        yield binding
    finally:
        # Do not explicitly LOCK_UN: inherited wrapper descriptors must retain
        # this same open-file-description lock after the parent closes its copy.
        os.close(descriptor)


def bound_root(repository, producer=None):
    """Reject exported dictionaries and foreign-process bindings at the port."""
    from . import native_backend
    if producer is None:
        return native_backend.producer_root()
    if type(producer) is not ProducerBinding:
        raise ValueError('domain_parent_producer_binding_required')
    return producer.validate(repository)


def _regular(path):
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError('domain_producer_regular_file_required')
    with path.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    return {'sha256': digest, 'mode': format(stat.S_IMODE(metadata.st_mode), '04o')}


def observe(root):
    """Bind the loaded tool's package independently from its mutable subject.

    The registry supplies scope. Existing manifest/marker and packaging-closure
    readers validate declarations; actual bytes/full modes supply identity.
    None of these observations enroll a receipt or authorize a lifecycle write.
    """
    import managed_payload_provenance as payload
    root = Path(root).absolute()
    try:
        if root.is_symlink() or not root.is_dir():
            raise ValueError('domain_producer_owned_directory_required')
        root = root.resolve()
        names = protocol_files()
        if not names or len(names) != len(set(names)):
            raise ValueError('domain_producer_scope_invalid')
        for name in names:
            _path(name)
        selector = None
        canonical_manifest = root / 'release-manifest.json'
        if canonical_manifest.exists() or canonical_manifest.is_symlink():
            if root.name != 'canonical':
                raise ValueError('domain_producer_namespace_ambiguous')
            selection_path = root.parent / 'nightshift-sync.py'
            selection_metadata = _regular(selection_path)
            import release  # Canonical sync selection remains a delivery integration.
            selected = release._load_module_from(selection_path, '_domain_producer_selection').CANONICAL_PROTOCOL_FILES
            if type(selected) is not list or selected != names:
                raise ValueError('domain_producer_scope_disagrees')
            selector = {'path': str(selection_path), **selection_metadata}
            metadata_path = canonical_manifest
            _regular(metadata_path)
            manifest = payload.load_manifest(metadata_path, label='native producer manifest')
            origin = 'canonical'
        else:
            metadata_path = root / payload_validation.MARKER
            _regular(metadata_path)
            manifest = payload.retained_manifest(root)
            valid, errors = payload_validation.verify_install(root, manifest)
            if not valid:
                raise ValueError('domain_producer_install_invalid')
            origin = 'installed'
        entries = payload_validation.release_entries(manifest)
        if {entry['path'] for entry in entries} != set(names) or len(entries) != len(names):
            raise ValueError('domain_producer_scope_incomplete')
        expected = {entry['path']: entry for entry in entries}
        files = []
        directories = {'.': format(stat.S_IMODE(root.stat().st_mode), '04o')}
        for name in sorted(names):
            path = root / name
            parent = path.parent
            while parent != root:
                metadata = parent.lstat()
                if not stat.S_ISDIR(metadata.st_mode):
                    raise ValueError('domain_producer_owned_directory_required')
                directories[parent.relative_to(root).as_posix()] = format(stat.S_IMODE(metadata.st_mode), '04o')
                parent = parent.parent
            observed = _regular(path)
            row = expected[name]
            if (type(row.get('executable')) is not bool or observed['sha256'] != row['sha256']
                    or bool(int(observed['mode'], 8) & 0o111) != row['executable']):
                raise ValueError('domain_producer_payload_changed')
            files.append({'path': name, **observed})
        gaps = payload_validation.managed_import_gaps(root, names) + payload_validation.managed_local_resource_gaps(root, names)
        if gaps:
            raise ValueError('domain_producer_managed_closure_incomplete')
        return {'schema_version': 1, 'root': str(root), 'origin': origin,
                'files': files, 'directories': dict(sorted(directories.items())),
                'metadata': {'path': metadata_path.name, **_regular(metadata_path)},
                'selection': selector}
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError('domain_producer_context_unavailable') from exc


def compatible(original, current, observation):
    """Compare a genuine old producer against an independently validated current one.

    This is input compatibility only. The native ledger owner must authenticate
    the original receipt first; this function cannot enroll or rewrite evidence.
    Identity/acceptance compiler sources remain pinned even if the native child
    did not read them. Both complete package declarations still have to agree.
    """
    from . import producer_observation as observed
    try:
        root = Path(current['root'])
        if (observed.errors(observation, root=root)
                or observation['qualified_for_reuse'] is not True):
            return False
        if observation.get('coverage') == 'closed-whole-namespace-v1':
            return (original == current
                    and observation['whole_snapshot'] == observed.closed_namespace_snapshot(root))
        for key in ('schema_version', 'root', 'origin', 'directories', 'selection'):
            if original[key] != current[key]:
                return False
        for key in ('path', 'mode'):
            if original['metadata'][key] != current['metadata'][key]:
                return False
        old = {row['path']: row for row in original['files']}
        new = {row['path']: row for row in current['files']}
        if set(old) != set(new) or len(old) != len(original['files']) or len(new) != len(current['files']):
            return False
        compiler = {'managed_payload_provenance.py', 'release.py', 'spec_id.py',
            'project_spec_rules.py', 'path_vars.py', 'suite_lanes.py',
            'verification_report.py', 'execution_context.py', 'source_compliance.py',
            'worktree_paths.py', 'status_store.py', 'telemetry_state.py',
            'timing_observations.py', 'record_metrics.py'}
        for name in old:
            if (name in compiler or name.startswith(('nightshift_verification/', 'nightshift_contracts/'))):
                if old[name] != new[name]:
                    return False
        events = observation['path_events']
        facts = observation['dependency_facts']
        # Read and metadata facts must correspond to the originally executed
        # package, not to a different valid package's fabricated dependency list.
        for name, row in facts['files'].items():
            if name in old and any(row[key] != old[name][key] for key in ('sha256', 'mode')):
                return False
        return facts == observed.dependency_facts(root, events, observed.metadata_snapshot(root))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False
