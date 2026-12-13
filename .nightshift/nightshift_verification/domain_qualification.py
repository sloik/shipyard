"""Controller-owned post-merge qualification, never worker JSON admission.

The first execution profile binds the existing native producer's exact Python
command. Other runners keep their ordinary selected native path until their
actual runtime/profile correspondence is implemented and qualified.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import copy
import hashlib
import os
from pathlib import Path
import shlex
import sqlite3
import sys

from .domain_catalog import DomainCatalog, _path
from . import domain_runs as runs
from .domain_runtime import UvExecution

POLICY = 'native-python-pytest-v1'
_LOADED_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def source_digest():
    path = Path(__file__)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('domain qualification source is linked')
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != _LOADED_SOURCE_SHA256:
        raise ValueError('domain qualification source changed after import')
    return digest


def prepare(owner, repository, capture, store, out_dir, *, spec_id, producer=None, artifact_directory=None):
    """Resolve only committed policy; absence/unsupported profile grants no cache.

    Existing selection remains authoritative on the ordinary native path. A
    full/unknown selection is never replaced by cached domain composition.
    """
    import suite_lanes
    from . import native_backend as ledger
    from status_store import StatusStore
    commands = capture.get('inputs', {}).get('config', {}).get('commands', {})
    policy = commands.get('domain_results')
    if policy is None:
        return None
    decision = suite_lanes.validate_capture(capture, parent_root=Path(repository))
    if (type(policy) is not dict or set(policy) != {'policy', 'external_inputs'}
            or not isinstance(policy['policy'], str)
            or policy['policy'] not in {POLICY, 'native-uv-pytest-v1'} or type(policy['external_inputs']) is not dict
            or commands.get('domain_suite_policy') != 'pytest-modules-v1'
            or decision['selected'] in (['none'], ['full'])
            or capture.get('fresh_main') is not True or type(store) is not StatusStore):
        return None
    repository = Path(repository).resolve()
    ledger._check_ledger_owner(owner, repository)
    store.require_repository(repository)
    catalog = DomainCatalog(commands.get('domain_catalog'))
    # This is the actual native command, including its metadata convention.
    # Do not assume a uv/npm/shell-created runtime equals this interpreter.
    full = [sys.executable, '-m', 'pytest', '-q', '-n', '0', '-o', 'junit_family=xunit2',
            *catalog.test_roots]
    execution = None
    if policy['policy'] == 'native-uv-pytest-v1':
        try:
            execution = UvExecution.from_command(commands['test'], catalog)
        except ValueError:
            return None
        full = shlex.split(commands['test'])
    elif shlex.split(commands['test']) != full:
        return None
    _, declarations = suite_lanes.declarations({'commands': commands})
    for suite, row in catalog.suites.items():
        expected = full[:-len(catalog.test_roots)] + list(row.test_modules)
        if shlex.split(declarations[suite]['command']) != expected:
            return None
    external = {}
    for name, relative in policy['external_inputs'].items():
        if not isinstance(name, str) or not name:
            return None
        if isinstance(relative, dict):
            from .domain_runtime import external_inputs_for_suite, _external_input
            try:
                selected = external_inputs_for_suite({name: relative})
                if set(relative['suites']) - set(catalog.suites):
                    return None
                _external_input(selected[name], dict(os.environ), repository)
            except (ValueError, TypeError, KeyError, OSError):
                return None
            external[name] = copy.deepcopy(relative)
            continue
        path = repository / _path(relative)
        if not path.resolve().is_relative_to(repository) or relative not in catalog.owners:
            return None
        external[name] = path
    if runs._state(repository)[0] != capture['authority_ref']:
        raise ValueError('domain_qualification_current_main_required')
    tracked = ledger._ledger_git(repository, 'ls-tree', '-r', '--name-only', '-z', 'HEAD').decode().rstrip('\0').split('\0')
    if set(tracked) != set(catalog.owners):
        return None  # Unclassified or stale input declarations earn no cache credit.
    # Unsupported producer packaging earns no cache credit; the ordinary
    # selected native path and its existing non-test guards remain available.
    from .domain_producer import observe as producer_context, bound_root
    try:
        producer_context(bound_root(repository, producer))
    except ValueError:
        return None
    out_dir = Path(out_dir).resolve()
    if out_dir == repository or out_dir.is_relative_to(repository) or out_dir.exists():
        raise ValueError('domain_qualification_private_output_required')
    return Qualification(owner, repository, copy.deepcopy(capture), store, out_dir,
                         spec_id, catalog, external, dict(os.environ), execution, producer,
                         Path(artifact_directory).resolve() if artifact_directory is not None else out_dir.parent / 'domain-tool')


@dataclass
class Qualification:
    owner: object
    repository: Path
    capture: dict
    store: object
    out_dir: Path
    spec_id: str
    catalog: DomainCatalog
    external_files: dict
    environment: dict
    execution: object = None
    producer: object = None
    artifact_directory: Path | None = None

    def _preflight(self, expected_commands, working_directory):
        """Accept only actual native runs or ordinary authenticated restoration.

        One complete case composition is returned directly to the controller;
        its public JSON is not a new transport or a legacy full-run receipt.
        """
        import suite_lanes
        from . import native_backend as ledger
        from status_store import StatusStoreError
        ledger._check_ledger_owner(self.owner, self.repository)
        if Path(working_directory).resolve() != self.repository:
            raise ValueError('domain_qualification_working_directory_mismatch')
        current = prepare(self.owner, self.repository, self.capture, self.store,
                          self.out_dir, spec_id=self.spec_id, producer=self.producer,
                          artifact_directory=self.artifact_directory)
        if (current is None or current.catalog.digest != self.catalog.digest
                or current.external_files != self.external_files or current.execution != self.execution):
            raise ValueError('domain_qualification_profile_changed')
        decision = suite_lanes.validate_capture(self.capture, parent_root=self.repository)
        if (list(expected_commands) != decision['commands']
                or runs._state(self.repository)[0] != self.capture['authority_ref']
                or dict(os.environ) != self.environment):
            raise ValueError('domain_qualification_consumption_binding_changed')
        return decision

    def run(self, *, expected_commands, working_directory, timeout_s):
        """Keep one owned producer lease through native execution and composition."""
        from contextlib import ExitStack
        from . import native_backend as ledger
        from .domain_producer import tool_artifact
        self._preflight(expected_commands, working_directory)
        if self.producer is not None:
            return self._run(expected_commands=expected_commands,
                             working_directory=working_directory, timeout_s=timeout_s)
        from execution_context import validate_subject_kit_root
        if ledger.producer_root() == self.repository / 'canonical':
            kit_root = validate_subject_kit_root(self.repository, kit_root=ledger.producer_root())
        elif (self.repository / '.nightshift/config.yaml').exists():
            kit_root = validate_subject_kit_root(self.repository, kit_root=self.repository / '.nightshift')
        else:
            kit_root = None  # Ordinary fixture/application with no installed kit.
        with ExitStack() as stack:
            try:
                binding = stack.enter_context(tool_artifact(self.repository,
                    self.artifact_directory or self.out_dir.parent / 'domain-tool', kit_root=kit_root))
            except (OSError, ValueError) as error:
                if 'source changed after import' in str(error) or 'source is linked' in str(error):
                    raise
                return {'passed': False, 'fallback': True,
                        'reason': 'domain_producer_artifact_unavailable',
                        'cache_findings': ['domain_producer_artifact_unavailable']}
            return replace(self, producer=binding)._run(expected_commands=expected_commands,
                working_directory=working_directory, timeout_s=timeout_s)

    def full_fallback(self):
        """Broaden through the existing selector's authenticated upward override."""
        import suite_lanes
        if runs._state(self.repository)[0] != self.capture['authority_ref']:
            raise ValueError('domain_qualification_current_main_required')
        suite_lanes.validate_capture(self.capture, parent_root=self.repository)
        full, _ = suite_lanes.declarations(self.capture['inputs']['config'])
        capture = suite_lanes.capture_selection(self.repository,
            baseline_ref=self.capture['baseline_ref'], head_ref=self.capture['head_ref'],
            spec_path=self.capture['spec_path'], main_branch=self.capture['main_branch'],
            fresh_main=self.capture['fresh_main'], override_commands=[full])
        decision = suite_lanes.validate_capture(capture, parent_root=self.repository)
        if decision['selected'] != ['full'] or not decision['executable']:
            raise ValueError('domain_full_fallback_unavailable')
        return decision

    def _run(self, *, expected_commands, working_directory, timeout_s):
        from . import native_backend as ledger
        import suite_lanes
        from status_store import StatusStoreError
        decision = self._preflight(expected_commands, working_directory)
        self.out_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
        cache_findings = []
        suites = runs.host_suites(self.catalog)
        candidates = {name: [] for name in suites}
        try:
            for digest in self.store.domain_execution_candidates(self.repository, run_id=self.owner.run_id):
                try:
                    persisted = self.store.get_domain_execution(self.repository, digest)
                    name = persisted['record']['identity']['coverage_scope']['suite']
                    if name in candidates:
                        candidates[name].append(digest)
                except (StatusStoreError, sqlite3.Error, ValueError, TypeError, KeyError):
                    cache_findings.append('domain_candidate_refused')
        except (StatusStoreError, sqlite3.Error, OSError):
            cache_findings.append('domain_candidate_lookup_unavailable')
        records = {}
        context = {'environment': self.environment, 'external_files': self.external_files,
                   'execution': self.execution}
        if self.producer is not None:
            context['producer'] = self.producer
        for suite in suites:
            for digest in candidates[suite]:
                restored = runs.restore(self.owner, self.repository, self.catalog, suite, self.store,
                                        digest, now=ledger.utc_now(), **context)
                if restored['reuse']:
                    records[suite] = restored['domain_record']
                    break
            if suite in records:
                continue
            native = runs.execute(self.owner, self.repository, self.catalog, suite,
                                  self.out_dir / ('suite-' + suite), spec_id=self.spec_id,
                                  timeout_s=timeout_s, observe_producer=True,
                                  qualify_producer=True, **context)
            if native.get('native_exit') != 0 or native.get('native_timed_out') is not False:
                return {'passed': False, 'reason': 'domain_native_qualification_failed',
                        'suite': suite, 'native': native, 'cache_findings': cache_findings}
            if native.get('record_status') != 'sealed':
                # A passing framework run that cannot seal (e.g. a genuine
                # skip is not a pass) earns no domain credit; the ordinary
                # full native verification decides instead of a false failure.
                return {'passed': False, 'fallback': True,
                        'reason': 'domain_native_result_unsealed',
                        'suite': suite, 'native': native, 'cache_findings': cache_findings}
            observation = native['domain_record']['native_result'].get('producer_observation', {})
            if observation.get('qualified_for_reuse') is not True:
                return {'passed': False, 'fallback': True,
                        'reason': 'domain_producer_dependencies_unqualified',
                        'suite': suite, 'native': native, 'cache_findings': cache_findings}
            records[suite] = native['domain_record']
            try:
                options = {} if self.producer is None else {'producer': self.producer}
                self.store.record_domain_execution(self.repository, records[suite], owner=self.owner, **options)
            except (StatusStoreError, sqlite3.Error, OSError):
                cache_findings.append('domain_native_persistence_unavailable')
        composition = runs.compose(self.owner, self.repository, self.catalog, records,
                                   self.out_dir / 'aggregate', now=ledger.utc_now(),
                                   timeout_s=timeout_s, **context)
        # Scope and committed selection are still mandatory after collection.
        if (suite_lanes.validate_capture(self.capture, parent_root=self.repository) != decision
                or runs._state(self.repository)[0] != self.capture['authority_ref']):
            raise ValueError('domain_qualification_consumption_binding_changed')
        return {'passed': True, 'composition': composition, 'cache_findings': cache_findings}

