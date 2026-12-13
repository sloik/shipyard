"""Scoped native execution using the existing process-local native ledger owner.

No raw-file trust or alternate lifecycle authority. Receipts remain partial in
the legacy ledger. Restarted owners must restore through the repository-bound
durable authority; an exported artifact cannot enroll itself.
"""
from __future__ import annotations

from dataclasses import asdict
import copy
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import platform
import shlex
import stat
import subprocess
import sys

from .domain_catalog import DomainCatalog
from .domain_runtime import external_inputs_for_suite, runtime_context

_LOADED_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def source_digest():
    path = Path(__file__)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('domain runs source is linked')
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != _LOADED_SOURCE_SHA256:
        raise ValueError('domain runs source changed after import')
    return digest


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


def _file(path):
    path = Path(path)
    if not path.is_file():
        raise ValueError('domain_context_file_unavailable')
    return hashlib.sha256(path.read_bytes()).hexdigest()




def _state(repository):
    from . import native_backend as ledger
    footprint = ledger.capture_verifier_footprint(repository)
    if footprint.porcelain.strip():
        raise ValueError('domain_clean_source_required')
    commit = ledger._ledger_git(repository, 'rev-parse', 'HEAD').decode().strip()
    return commit, footprint


def _identity(repository, catalog, suite, inventory, environment, external_files, run_id, execution=None, producer=None):
    from . import native_backend as ledger
    external_files = external_inputs_for_suite(external_files, suite)
    if environment != dict(os.environ) or environment.get('PYTEST_ADDOPTS', '').strip():
        raise ValueError('domain_effective_environment_mismatch')
    commit, _ = _state(repository)
    # One immutable tree supplies both discovery and exact selected-file modes.
    # NUL framing preserves names; object IDs never substitute for physical bytes.
    raw_tree = ledger._ledger_git(repository, 'ls-tree', '-r', '-z', commit)
    if raw_tree and not raw_tree.endswith(b'\0'):
        raise ValueError('domain_committed_tree_invalid')
    tree = {}
    for entry in raw_tree.split(b'\0')[:-1]:
        metadata, raw_name = entry.split(b'\t', 1)
        mode, kind, _ = metadata.split(b' ')
        name = os.fsdecode(raw_name)
        if name in tree:
            raise ValueError('domain_committed_tree_invalid')
        tree[name] = (mode, kind)
    catalog.assert_tracked_inventory(tree)
    if suite not in host_suites(catalog):
        raise ValueError('domain_platform_unavailable')
    modes = {}
    def read(path):
        mode, kind = tree.get(path, (None, None))
        if mode not in (b'100644', b'100755') or kind != b'blob':
            raise ValueError('domain_input_not_regular_blob')
        target = repository / path
        metadata = target.lstat()
        if not stat.S_ISREG(metadata.st_mode) or not target.resolve().is_relative_to(repository.resolve()):
            raise ValueError('domain_input_not_regular_owned_worktree_file')
        modes[path] = {'git': mode.decode(),
                       'worktree': format(stat.S_IMODE(metadata.st_mode), '04o')}
        # Git filters and core.filemode can leave a clean index while changing
        # what the native process actually reads or observes on the filesystem.
        return target.read_bytes()
    source = catalog.input_identity(suite, read)
    source['input_modes'] = modes
    source['materialization'] = 'worktree-bytes-and-permissions-v1'
    from .domain_producer import observe as producer_context
    from .domain_producer import bound_root
    producer_inputs = producer_context(bound_root(repository, producer))
    command = shlex.join([sys.executable, '-m', 'pytest', '-q', '-n', '0',
                          '-o', 'junit_family=xunit2', *catalog.suites[suite].test_modules])
    runtime = runtime_context(environment, external_files, working_directory=repository) if execution is None else None
    extra = {}
    native_environment = {}
    if execution is not None:
        command = execution.command(catalog.suites[suite].test_modules)
        runtime = execution.observe(repository, environment, external_files, run_id)
        extra = {'execution_profile': 'native-uv-pytest-v1',
                 'declared_command': execution.declared_command(catalog.suites[suite].test_modules)}
        child = execution.child_environment(environment, external_files, run_id, working_directory=repository)
        native_environment = {key: child[key] for key in
                              ('NIGHTSHIFT_DOMAIN_EXTERNAL_INPUTS', 'NIGHTSHIFT_DOMAIN_LAUNCHER_UV')}
    if producer is not None and producer.kit_root is not None:
        extra['producer_subject_kit_root'] = str(producer.kit_root)
    return {'selection': 'domain', 'command': command, 'env': native_environment,
            'working_directory': str(repository.resolve()),
            'controlled_run_context': {'NIGHTSHIFT_RUN_ID': run_id, 'NIGHTSHIFT_LEDGER_HEAD_CAPTURE': '1'},
            'coverage_scope': {'kind': 'domain', 'suite': suite, 'inventory': copy.deepcopy(inventory)},
            'inputs_digest': source['inputs_sha256'], 'domain_inputs': source,
            'runtime': runtime, 'producer_inputs': producer_inputs, **extra}


def collect(repository, catalog, suite, out_dir, *, environment, timeout_s, execution=None):
    """Collect the real inventory in the actual source/runtime context."""
    out_dir = Path(out_dir).resolve()
    repository = Path(repository).resolve()
    if type(timeout_s) not in (int, float) or not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError('domain_deadline_invalid')
    if out_dir == repository or out_dir.is_relative_to(repository):
        raise ValueError('domain_private_output_required')
    out_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    target = out_dir / 'inventory.json'
    argv = [sys.executable, str(Path(__file__).with_name('domain_inventory.py').resolve()),
            '-q', '-n', '0', '--collect-only', '-o', 'junit_family=xunit2',
            *(catalog.test_roots if suite is None else catalog.suites[suite].test_modules)]
    if execution is not None:
        argv = execution.collection_argv(catalog.test_roots if suite is None else catalog.suites[suite].test_modules)
    before = _state(repository)
    collection_environment = {**environment, 'NIGHTSHIFT_DOMAIN_INVENTORY': str(target)}
    if execution is not None:
        # A nested collection owns neither its caller's runtime observation nor
        # its caller's JUnit destination. Collection is not native evidence.
        collection_environment.pop('NIGHTSHIFT_DOMAIN_RUNTIME_OUTPUT', None)
        collection_environment.pop('NIGHTSHIFT_LEDGER_JUNIT', None)
    done = subprocess.run(argv, cwd=repository, env=collection_environment,
                          capture_output=True, timeout=timeout_s)
    (out_dir / 'stdout.log').write_bytes(done.stdout)
    (out_dir / 'stderr.log').write_bytes(done.stderr)
    (out_dir / 'command.json').write_text(json.dumps({'argv': argv, 'exit_code': done.returncode}) + '\n')
    if done.returncode != 0 or before != _state(repository):
        raise ValueError('domain_collection_failed_or_source_changed')
    rows = json.loads(target.read_text())
    if (not isinstance(rows, list) or not rows or any(set(r) != {'node_id', 'junit_id'} for r in rows)
            or len({r['node_id'] for r in rows}) != len(rows)
            or len({r['junit_id'] for r in rows}) != len(rows)):
        raise ValueError('domain_inventory_invalid')
    return sorted(rows, key=lambda row: row['node_id'])



def host_suites(catalog):
    """Suites this host can genuinely execute: portable plus its own platform.

    Another platform's suite earns no execution, reuse or composition credit
    here. Its cases must not be collected on this host; compose's fresh full
    root discovery refuses any case that no host suite covers.
    """
    current = {'Darwin': 'macos', 'Linux': 'linux'}.get(platform.system())
    return tuple(name for name, row in sorted(catalog.suites.items())
                 if row.platform in ('portable', current))

def _errors(record, identity, *, producer=None, for_reuse=False):
    from . import native_backend as ledger
    options = {}
    if producer is not None:
        from .domain_producer import bound_root
        bound_root(identity['working_directory'], producer)
        options['services'] = producer.services(identity['working_directory'])
    errors = ledger._full_native_run_errors(record, producer_kind='domain-native-v1', **options)
    if errors:
        return errors
    native = record['native_result']
    receipt = native['process_receipt']
    expected = {row['junit_id'] for row in identity['coverage_scope']['inventory']}
    original = record['identity']
    same = original == identity
    observation = native.get('producer_observation')
    if (for_reuse and type(observation) is dict
            and observation.get('qualify_dependencies') is True
            and observation.get('qualified_for_reuse') is not True):
        return ['domain_producer_dependencies_unqualified']
    qualified = type(observation) is dict and observation.get('qualified_for_reuse') is True
    if (not same or qualified) and {key: value for key, value in original.items() if key != 'producer_inputs'} == {
            key: value for key, value in identity.items() if key != 'producer_inputs'}:
        from .domain_producer import compatible
        same = compatible(original['producer_inputs'], identity['producer_inputs'],
                          observation)
    if (not same or record['coverage'] != 'partial'
            or set(record['tests']) != expected or any(r['status'] != 'pass' for r in record['tests'].values())
            or native.get('execution_purpose') != 'domain' or native.get('timed_out') is not False
            or receipt.get('timed_out') is not False
            or receipt.get('cwd') != identity.get('working_directory')
            or receipt.get('suite') != 'domain-' + identity['coverage_scope']['suite']):
        return ['domain_result_identity_or_coverage_mismatch']
    if (identity.get('execution_profile') == 'native-uv-pytest-v1'
            and _digest(native.get('runtime_context')) != _digest(identity['runtime'])):
        return ['domain_native_runtime_context_mismatch']
    return []


def execute(owner, repository, catalog: DomainCatalog, suite, out_dir, *, spec_id,
            environment, external_files, timeout_s, execution=None, observe_producer=False,
            qualify_producer=False, producer=None):
    """Only actual native capture can enroll a receipt with the existing owner."""
    from . import native_backend as ledger
    repository, out_dir = Path(repository).resolve(), Path(out_dir).resolve()
    ledger._check_ledger_owner(owner, repository)
    if type(observe_producer) is not bool:
        raise ValueError('domain_producer_observation_flag_invalid')
    if type(qualify_producer) is not bool or (qualify_producer and not observe_producer):
        raise ValueError('domain_producer_qualification_flag_invalid')
    if out_dir.exists():
        raise ValueError('domain_output_already_exists')
    if dict(os.environ) != environment:
        raise ValueError('domain_effective_environment_mismatch')
    if environment.get('PYTHONDONTWRITEBYTECODE') != '1':
        raise ValueError('domain_read_only_python_required')
    before_collection = _identity(repository, catalog, suite, [], environment, external_files, owner.run_id, execution, producer)
    inventory = collect(repository, catalog, suite, out_dir / 'collection', environment=environment, timeout_s=timeout_s, execution=execution)
    identity = _identity(repository, catalog, suite, inventory, environment, external_files, owner.run_id, execution, producer)
    if {**before_collection, 'coverage_scope': identity['coverage_scope']} != identity:
        raise ValueError('domain_collection_inputs_changed')
    commit, footprint = _state(repository)
    plan = {'spec_id': spec_id, 'run_id': owner.run_id, 'head_commit': commit,
            'domain_suite': suite, 'implementation_head_digest': ledger.identity_digest(identity),
            'ledger_head': {'status': 'ready', 'identity': identity},
            'suite_commands': [identity['command']], 'arm_working_directories': {'head': str(repository)},
            'native_timeout_s': timeout_s, 'footprint_before': {'head': asdict(footprint)}}
    if execution is not None:
        plan['domain_runtime_output'] = str(out_dir / 'native' / 'runtime-context.json')
    if observe_producer:
        plan['producer_observation'] = True
    if qualify_producer:
        plan['producer_dependencies'] = True
    options = {} if producer is None else {'services': producer.services(repository)}
    result = ledger._run_ledger_full(plan, out_dir / 'native', purpose='domain', native_timeout_s=timeout_s, **options)
    if result.get('record_status') != 'sealed':
        return result
    record = json.loads(Path(result['record']).read_text())
    current = _identity(repository, catalog, suite, inventory, environment, external_files, owner.run_id, execution, producer)
    if _errors(record, current, producer=producer):
        raise ValueError('domain_native_result_refused')
    digest = record['receipt_digest']
    owner.domain_receipts[digest] = hmac.new(owner.key, digest.encode(), hashlib.sha256).hexdigest()
    return {**result, 'domain_record': record}


def reuse(owner, repository, catalog, suite, record, *, environment, external_files, now, execution=None, producer=None):
    """No caller-provided JSON, even structurally valid, enrolls itself."""
    from . import native_backend as ledger
    ledger._check_ledger_owner(owner, repository)
    try:
        if not isinstance(record, dict) or not isinstance(record.get('receipt_digest'), str):
            return {'reuse': False, 'reason': 'domain_receipt_invalid'}
        digest = record['receipt_digest']
        expected = hmac.new(owner.key, digest.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(owner.domain_receipts.get(digest, ''), expected):
            return {'reuse': False, 'reason': 'domain_native_owner_required'}
        identity = _identity(Path(repository), catalog, suite,
            record['identity']['coverage_scope']['inventory'], environment, external_files, owner.run_id, execution, producer)
        errors = _errors(record, identity, producer=producer, for_reuse=True)
        if errors or not (ledger._parse_iso(record['created']) <= now < ledger._parse_iso(record['expires_at'])):
            return {'reuse': False, 'reason': 'domain_identity_or_native_changed'}
        return {'reuse': True, 'label': 'reused', 'original_receipt_digest': digest,
                'original_created': record['created'], 'original_expires_at': record['expires_at'],
                'original_commit': record['commit'], 'identity_digest': record['identity_digest']}
    except (KeyError, TypeError, ValueError, OSError):
        return {'reuse': False, 'reason': 'domain_receipt_invalid'}


def restore(owner, repository, catalog, suite, store, receipt_digest, *, environment, external_files, now, execution=None, producer=None):
    """Re-enter through repository-bound durable authority, never an artifact.

    A process restart may resume the same logical run/context. A different
    controlled run id invalidates reuse until an audited profile establishes
    that context's equivalence; no blanket instrumentation exemption is made.
    """
    from . import native_backend as ledger
    import sqlite3
    from status_store import StatusStore, StatusStoreError
    ledger._check_ledger_owner(owner, repository)
    if type(store) is not StatusStore:
        return {'reuse': False, 'reason': 'domain_bound_store_required'}
    try:
        persisted = store.get_domain_execution(repository, receipt_digest)
        if persisted is None:
            return {'reuse': False, 'reason': 'domain_durable_receipt_missing'}
        record = persisted['record']
        identity = _identity(Path(repository), catalog, suite,
            record['identity']['coverage_scope']['inventory'], environment, external_files, owner.run_id, execution, producer)
        if _errors(record, identity, producer=producer, for_reuse=True) or not (ledger._parse_iso(record['created']) <= now < ledger._parse_iso(record['expires_at'])):
            return {'reuse': False, 'reason': 'domain_durable_identity_changed'}
        ledger._ledger_git(Path(repository), 'merge-base', '--is-ancestor', record['commit'], 'HEAD')
        owner.domain_receipts[receipt_digest] = hmac.new(owner.key, receipt_digest.encode(), hashlib.sha256).hexdigest()
        owner.consumed_domain_receipts.add(receipt_digest)
        return {**reuse(owner, repository, catalog, suite, record, environment=environment,
                        external_files=external_files, now=now, execution=execution, producer=producer), 'domain_record': record}
    except (StatusStoreError, sqlite3.Error, KeyError, ValueError, TypeError, OSError):
        return {'reuse': False, 'reason': 'domain_durable_receipt_refused'}


def compose(owner, repository, catalog, records, out_dir, *, environment,
            external_files, now, timeout_s, execution=None, producer=None):
    """Account for every currently collected case without inventing fresh runs.

    An authentic compatible result for every suite this host can run is
    required; another platform's suite must collect no case here, which the
    aggregate discovery below proves rather than assumes. Full native
    root discovery must equal the disjoint domain inventories; this prevents a
    partition from hiding an added, deselected or reassociated aggregate case.
    The returned scope is domain composition, never a legacy full-run receipt.
    """
    from . import native_backend as ledger
    ledger._check_ledger_owner(owner, repository)
    if not isinstance(records, dict) or set(records) != set(host_suites(catalog)):
        raise ValueError('domain_composition_incomplete')
    before = _state(repository)
    def observe_context():
        complete_external = external_inputs_for_suite(external_files)
        return (runtime_context(environment, complete_external, working_directory=repository) if execution is None else
                execution.observe(repository, environment, complete_external, owner.run_id))
    context = observe_context()
    accepted = {}
    cases = set()
    case_bindings = {}
    for suite, record in sorted(records.items()):
        decision = reuse(owner, repository, catalog, suite, record,
                         environment=environment, external_files=external_files, now=now, execution=execution, producer=producer)
        if not decision['reuse']:
            raise ValueError('domain_composition_receipt_refused:' + decision['reason'])
        inventory = record['identity']['coverage_scope']['inventory']
        current = {row['node_id'] for row in inventory}
        if cases & current:
            raise ValueError('domain_composition_case_overlap')
        cases.update(current)
        case_bindings.update((row['node_id'], row['junit_id']) for row in inventory)
        digest = record['receipt_digest']
        accepted[suite] = {**decision, 'label': 'reused' if digest in owner.consumed_domain_receipts else 'executed'}
    aggregate = collect(repository, catalog, None, Path(out_dir), environment=environment, timeout_s=timeout_s, execution=execution)
    if case_bindings != {row['node_id']: row['junit_id'] for row in aggregate}:
        raise ValueError('domain_composition_aggregate_inventory_mismatch')
    # Zero-case modules are still covered by tracked discovery; their absence
    # from collected node ids cannot erase a tracked test module from policy.
    catalog.assert_tracked_inventory(ledger._ledger_git(repository, 'ls-tree', '-r', '--name-only', before[0]).decode().splitlines())
    if before != _state(repository) or context != observe_context():
        raise ValueError('domain_composition_inputs_changed')
    # Recheck every scoped input after collection; an external callback or a
    # concurrent integration cannot make an earlier decision current by fiat.
    consumption_time = max(now, ledger.utc_now())
    for suite, record in records.items():
        if not reuse(owner, repository, catalog, suite, record, environment=environment,
                     external_files=external_files, now=consumption_time, execution=execution, producer=producer)['reuse']:
            raise ValueError('domain_composition_inputs_changed')
    body = {'schema_version': 1, 'kind': 'owned-domain-composition-v1',
            'scope': 'complete-domain-inventory', 'current_commit': before[0],
            'catalog_sha256': catalog.digest, 'suites': accepted,
            'case_count': len(cases), 'inventory_sha256': _digest(aggregate),
            'owner_run_id': owner.run_id}
    result = {**body, 'owner_mac': hmac.new(owner.key, ledger.canonical_json(body), hashlib.sha256).hexdigest()}
    owner.consumed_domain_receipts.update(record['receipt_digest'] for record in records.values())
    return result
