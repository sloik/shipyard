"""Native ledger protocol: assigned execution, sealed receipts and readback.

Caller policy and storage arrive as explicit immutable ports; the codec is independent. Legacy
entrypoint identity is passed in, never guessed from this module's location.
"""
from __future__ import annotations
import copy
import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Mapping

from .native_evidence import (
    GIT_OBJECT_ID_RE,
    LedgerError,
    LedgerRefusal,
    SHA256_RE,
    VerdictAssemblyError,
    _PYTEST_COUNT_RE,
    _XCODE_CASE_RE,
    _parse_iso,
    _parse_pytest_text,
    _parse_xcodebuild_text,
    _receipt_digest,
    build_record,
    canonical_json,
    parse_junit,
    sha256_hex,
    verify_record,
)

_LOADED_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def source_digest() -> str:
    source = Path(__file__)
    if source.is_symlink() or source.parent.is_symlink():
        raise ValueError('native ledger source is linked')
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    if digest != _LOADED_SOURCE_SHA256:
        raise ValueError('native ledger source changed after import')
    return digest


@dataclass(frozen=True)
class _LedgerPromotionOwner:
    repository: Path
    run_id: str
    pid: int
    key: bytes = field(repr=False)
    # Process-local execution provenance, never serialized or worker-supplied.
    domain_receipts: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    consumed_domain_receipts: set[str] = field(default_factory=set, repr=False, compare=False)


def _new_ledger_promotion_owner(repository: Path, run_id: str) -> _LedgerPromotionOwner:
    """Controller-only capability: never serialize it or give it to a worker."""
    return _LedgerPromotionOwner(Path(repository).resolve(), str(run_id), os.getpid(), os.urandom(32))


def _check_ledger_owner(owner, repository: Path) -> None:
    if (not isinstance(owner, _LedgerPromotionOwner) or owner.pid != os.getpid()
            or owner.repository != Path(repository).resolve() or not owner.run_id):
        raise LedgerRefusal('promotion_owner_required')



@dataclass(frozen=True)
class LedgerServices:
    entrypoint: Path
    _run_git: Callable
    capture_verifier_footprint: Callable
    preflight_verification_destinations: Callable
    _verification_launch_admission: Callable
    verification_environment_setup: Callable
    persist_private: Callable
    _record_native_timing: Callable
    _suite_sample_stem: Callable
    write_ledger: Callable
    _head_pytest_capture: Callable
    kit_root: Path | None = None
    inherited_fds: tuple[int, ...] = ()


def plan_digest(plan: Mapping[str, Any], *, services: LedgerServices) -> str:
    binding = {key: plan.get(key) for key in (
        'spec_id', 'run_id', 'head_commit', 'implementation_head_digest',
        'containment_evidence_sha256', 'ledger_head', 'suite_commands', 'arm_working_directories')}
    if 'producer_observation' in plan:
        binding['producer_observation'] = plan['producer_observation']
    if 'producer_dependencies' in plan:
        binding['producer_dependencies'] = plan['producer_dependencies']
    if services is not None and services.kit_root is not None:
        binding['producer_subject_kit_root'] = str(services.kit_root.resolve())
    return sha256_hex(canonical_json(binding))


def native_results(native: Mapping[str, Any], *, services: LedgerServices) -> tuple[list[dict[str, Any]], int | None, str]:
    if native.get('format') == 'junit':
        xml = native['junit_xml'].encode('utf-8')
        digest = sha256_hex(xml)
        if digest != native['junit_sha256']:
            raise LedgerError('head JUnit digest mismatch')
        results, claimed = parse_junit(xml)
        return results, claimed, digest
    if native.get('format') == 'xcode-terminal':
        text = native['output_log']
        digest = sha256_hex(text.encode('utf-8'))
        if digest != native['output_sha256']:
            raise LedgerError('head native output digest mismatch')
        try:
            summary = _parse_xcodebuild_text(text)
        except VerdictAssemblyError as error:
            raise LedgerError(str(error)) from error
        rows = _XCODE_CASE_RE.findall(text)
        total = summary['passed'] + summary['failed'] + summary['skipped']
        ids = [f'{klass}.{method}' for klass, method, state in rows]
        if not rows or len(rows) != len(set(ids)) or len(rows) != total:
            raise LedgerError('native head output does not account for every test')
        return [{'id': name, 'status': {'passed': 'pass', 'failed': 'fail', 'skipped': 'unavailable'}[row[2]]}
                for name, row in zip(ids, rows)], total, digest
    raise LedgerError('head native proof format unavailable')


def pytest_capture(command: str, junit: Path, environment: dict[str, str], *, services: LedgerServices) -> bool:
    """Add only an output option for direct pytest; retain its command and selection."""
    if any(char in command for char in ';&|`$<>\n\r'):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    runtime_wrapper = str(services.entrypoint.resolve().parent / 'nightshift_verification/domain_runtime.py')
    if any(word == runtime_wrapper and index > 0
           and re.fullmatch(r'python(?:3(?:\.\d+)?)?', Path(words[index - 1]).name)
           and words[index + 1:index + 2] == ['--pytest'] for index, word in enumerate(words)):
        # This owned wrapper appends only the ledger's JUnit output option.
        return True
    if words[:2] == ['uv', 'run']:
        words = words[2:]
        while words[:1] == ['--with'] and len(words) >= 2:
            words = words[2:]
    if not words:
        return False
    executable = Path(words[0]).name
    if not (executable in {'pytest', 'pytest-3'} or
            (re.fullmatch(r'python(?:3(?:\.\d+)?)?', executable) and words[1:3] == ['-m', 'pytest'])):
        return False
    environment['PYTEST_ADDOPTS'] = (environment.get('PYTEST_ADDOPTS', '') +
                                    ' --junitxml=' + shlex.quote(str(junit))).strip()
    return True


def head_errors(record: Any, *, services: LedgerServices, plan: Mapping[str, Any] | None=None, require_admission: bool=False, spec_id: str | None=None) -> list[str]:
    _full_native_run_errors = partial(run_errors, services=services)
    return _full_native_run_errors(record, producer_kind='independent-head-native-v1',
        plan=plan, require_admission=require_admission, spec_id=spec_id)


def fresh_main_errors(record: Any, *, services: LedgerServices, plan: Mapping[str, Any] | None=None, spec_id: str | None=None) -> list[str]:
    _full_native_run_errors = partial(run_errors, services=services)
    errors = _full_native_run_errors(record, producer_kind='fresh-main-native-v1',
        plan=plan, spec_id=spec_id)
    if errors:
        return errors
    native = record['native_result']
    receipt = native['process_receipt']
    if (native.get('execution_purpose') != 'fresh_main' or receipt.get('suite') != 'fresh-main-full'
            or receipt.get('timed_out') is not False or native.get('timed_out') is not False
            or type(receipt.get('native_timeout_s')) not in (int, float)
            or not math.isfinite(receipt['native_timeout_s']) or receipt['native_timeout_s'] <= 0):
        return ['fresh-main native purpose/deadline mismatch']
    if plan is not None and receipt['native_timeout_s'] != plan.get('native_timeout_s'):
        return ['fresh-main configured deadline mismatch']
    return []


def run_errors(record: Any, *, services: LedgerServices, producer_kind: str, plan: Mapping[str, Any] | None=None, require_admission: bool=False, spec_id: str | None=None) -> list[str]:
    """Verify executed native proof, then its accepted parent transport when consumed."""
    _head_plan_digest = partial(plan_digest, services=services)
    _head_native_results = partial(native_results, services=services)
    errors = verify_record(record)
    if errors:
        return errors
    try:
        native, producer = record['native_result'], record['producer']
        if record['label'] != 'executed' or producer['kind'] != producer_kind:
            raise ValueError('record is not an independently executed head')
        kit_root = None if services.kit_root is None else str(services.kit_root.resolve())
        if producer.get('subject_kit_root') != kit_root:
            raise ValueError('native producer subject kit mismatch')
        from nightshift_verification.native_capture import source_digest as capture_source_digest
        from .native_evidence import source_digest as codec_source_digest
        from .native_context import source_digest as context_source_digest
        from .native_backend import source_digest as backend_source_digest
        from .native_timing import source_digest as timing_source_digest
        if (producer['helper_sha256'] != sha256_hex(services.entrypoint.read_bytes())
                or producer.get('capture_sha256') != capture_source_digest()
                or producer.get('ledger_sha256') != source_digest()
                or producer.get('codec_sha256') != codec_source_digest()
                or producer.get('context_sha256') != context_source_digest()
                or producer.get('backend_sha256') != backend_source_digest()
                or producer.get('timing_sha256') != timing_source_digest()):
            raise ValueError('untrusted head producer')
        if 'producer_observation' in native:
            from . import producer_observation
            if (producer.get('observation_sha256') != producer_observation.source_digest()
                    or producer_observation.errors(native['producer_observation'],
                        root=services.entrypoint.resolve().parent)):
                raise ValueError('untrusted producer observation')
        if plan is not None and plan.get('producer_observation') is True:
            if 'producer_observation' not in native:
                raise ValueError('assigned producer observation missing')
        if native['executed'] is not True or type(native['exit_code']) is not int or native['exit_code'] != 0:
            raise ValueError('head native execution did not pass')
        if native['created'] != record['created'] or native['command'] != record['identity']['command']:
            raise ValueError('original native creation/command mismatch')
        receipt = native['process_receipt']
        if (receipt['kind'] != 'native' or receipt['arm'] != 'head'
                or receipt['spec_id'] != producer['spec_id'] or receipt['run_id'] != record['originating_run']
                or receipt['command'] != ['bash', '-c', native['command']]
                or receipt['created'] != native['created'] or receipt['native_exit_code'] != native['exit_code']
                or receipt['launch_denied'] is not False or receipt['raw_complete'] is not True
                or receipt['raw_sha256'] != sha256_hex(native['raw_output'].encode('utf-8'))):
            raise ValueError('head native process receipt mismatch')
        results, claimed, digest = _head_native_results(native)
        if record['evidence_digest'] != digest:
            raise ValueError('head evidence digest mismatch')
        rebuilt = build_record(record['identity'], results, run_id=record['originating_run'],
            commit=record['commit'], native_result=native, evidence_digest=digest,
            now=_parse_iso(record['created']), reported_total=claimed,
            bug_links={name: item['bug'] for name, item in record['tests'].items() if 'bug' in item})
        if any(record[key] != rebuilt[key] for key in ('tests', 'counts', 'coverage', 'executed_ids')):
            raise ValueError('head coverage does not rederive from native JUnit')
        if spec_id is not None and producer['spec_id'] != spec_id:
            raise ValueError('head spec identity mismatch')
        if plan is not None:
            binding = plan['ledger_head']
            if (binding.get('status') != 'ready' or binding['identity'] != record['identity']
                    or plan['head_commit'] != record['commit']
                    or producer['plan_digest'] != _head_plan_digest(plan)
                    or producer['spec_id'] != plan['spec_id']
                    or record['originating_run'] != plan['run_id']):
                raise ValueError('head proof differs from accepted dispatch')
        if require_admission:
            admission = record['head_admission']
            if (admission['kind'] != 'accepted-merge-gate-v1'
                    or admission['executed_head'] != record['commit']
                    or not GIT_OBJECT_ID_RE.fullmatch(admission['candidate'])
                    or admission['plan_digest'] != producer['plan_digest']
                    or admission['spec_id'] != producer['spec_id']
                    or not SHA256_RE.fullmatch(admission['original_receipt_digest'])
                    or _parse_iso(admission['accepted_at']) is None):
                raise ValueError('head proof has no accepted parent admission')
            original = copy.deepcopy(record)
            del original['head_admission']
            original['receipt_digest'] = admission['original_receipt_digest']
            if verify_record(original):
                raise ValueError('original independent receipt changed during admission')
    except (ValueError, KeyError, TypeError, AttributeError, ET.ParseError, OSError) as error:
        return [str(error)]
    return []


_SESSION_MARKER_MODULE = 'nightshift_ledger_session_marker'
# SPEC-NS-KIT-347: counts top-level pytest sessions independently of a wrapper's terminal output.
# It is found as a pytest11 entry point of a run-private distribution on PYTHONPATH, so a wrapper
# that replaces PYTHONPATH only loses the count (terminal-only check), never the pytest run.
_SESSION_MARKER_SOURCE = '''import json, os, subprocess
_ACTIVE = "NIGHTSHIFT_LEDGER_SESSION_ACTIVE"
def _note(event, **extra):
    target = os.environ.get("NIGHTSHIFT_LEDGER_SESSION_LOG")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": event, "pid": os.getpid(), **extra}, sort_keys=True) + "\\n")
def _ancestors(limit=12):
    chain, pid = [os.getppid()], os.getppid()
    for _ in range(limit):
        try:
            out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:
            break
        if not out.isdigit() or int(out) <= 1:
            break
        pid = int(out)
        chain.append(pid)
    return chain
def pytest_sessionstart(session):
    if hasattr(session.config, "workerinput"):
        return
    if os.environ.get(_ACTIVE):
        # Started underneath another session; the parent decides whether it is attributable.
        session.config._nightshift_nested_session = True
        _note("nested", active=os.environ.get(_ACTIVE), ancestors=_ancestors())
        return
    os.environ[_ACTIVE] = str(os.getpid())
    _note("start")
def pytest_sessionfinish(session, exitstatus):
    if hasattr(session.config, "workerinput") or getattr(session.config, "_nightshift_nested_session", False):
        return
    os.environ.pop(_ACTIVE, None)
    _note("finish", exitstatus=int(exitstatus), junit=getattr(session.config.option, "xmlpath", None))
'''
_SESSION_MARKER_DIST = 'nightshift_ledger_session_marker-0.dist-info'


def _write_session_marker(marker_dir: Path) -> None:
    marker_dir.mkdir(mode=0o700, exist_ok=True)
    (marker_dir / (_SESSION_MARKER_MODULE + '.py')).write_text(_SESSION_MARKER_SOURCE, encoding='utf-8')
    dist = marker_dir / _SESSION_MARKER_DIST
    dist.mkdir(mode=0o700, exist_ok=True)
    (dist / 'METADATA').write_text('Metadata-Version: 2.1\nName: nightshift-ledger-session-marker\nVersion: 0\n', encoding='utf-8')
    (dist / 'entry_points.txt').write_text(f'[pytest11]\n{_SESSION_MARKER_MODULE} = {_SESSION_MARKER_MODULE}\n', encoding='utf-8')


def _declared_pytest_session_errors(log: Path, junit: Path) -> tuple[str | None, str]:
    """(refusal, mode): exactly one top-level pytest session ran, passed and wrote the JUnit report.

    Only a log with no rows at all (the marker was not loadable, for example because the wrapper
    replaced PYTHONPATH) gives the named weaker mode `terminal_only`. A `nested` row counts as
    nested only while the counted session is open, from another process whose ancestry includes
    the counted session; any other nested row is refused.
    """
    try:
        rows = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines() if line.strip()] if log.is_file() else []
    except (OSError, ValueError):
        return 'unreadable pytest session log', 'marked'
    if not all(isinstance(row, dict) for row in rows):
        return 'unreadable pytest session log', 'marked'
    if not rows:
        return None, 'terminal_only'
    starts = [index for index, row in enumerate(rows) if row.get('event') == 'start']
    finishes = [index for index, row in enumerate(rows) if row.get('event') == 'finish']
    if len(starts) != 1 or len(finishes) != 1:
        return f'{len(starts)} pytest sessions started and {len(finishes)} finished; exactly one must run', 'marked'
    opened, closed = starts[0], finishes[0]
    counted, finish = rows[opened]['pid'], rows[closed]
    if closed < opened or finish.get('pid') != counted or not isinstance(finish.get('junit'), str):
        return 'the pytest session did not write the JUnit report', 'marked'
    if Path(finish['junit']).resolve() != junit.resolve():
        return 'the pytest session did not write the JUnit report', 'marked'
    for index, row in enumerate(rows):
        if row.get('event') in {'start', 'finish'}:
            continue
        ancestors = row.get('ancestors')
        if (row.get('event') != 'nested' or not opened < index < closed or row.get('pid') == counted
                or not isinstance(ancestors, list) or counted not in ancestors
                or row.get('active') != str(counted)):
            return 'a pytest session ran outside the counted session', 'marked'
    if finish.get('exitstatus') != 0:
        return f"the counted pytest session failed (exitstatus {finish.get('exitstatus')})", 'marked'
    return None, 'marked'


def run_full(plan: Mapping[str, Any], out_dir: Path, *, services: LedgerServices, purpose: str, native_timeout_s: float | None=None, source_review=None, native_observer: dict | None=None) -> dict[str, Any]:
    """Execute the assigned full head command; never seal caller-supplied native status."""
    _run_git = services._run_git
    capture_verifier_footprint = services.capture_verifier_footprint
    preflight_verification_destinations = services.preflight_verification_destinations
    _verification_launch_admission = services._verification_launch_admission
    verification_environment_setup = services.verification_environment_setup
    persist_private = services.persist_private
    _record_native_timing = services._record_native_timing
    _suite_sample_stem = services._suite_sample_stem
    write_ledger = services.write_ledger
    _head_pytest_capture = services._head_pytest_capture
    _head_plan_digest = partial(plan_digest, services=services)
    _head_native_results = partial(native_results, services=services)
    head_run_errors = partial(head_errors, services=services)
    fresh_main_run_errors = partial(fresh_main_errors, services=services)
    _full_native_run_errors = partial(run_errors, services=services)
    binding = plan.get('ledger_head') or {}
    if ('producer_observation' in plan
            and type(plan['producer_observation']) is not bool):
        raise LedgerError('producer observation flag must be boolean')
    if ('producer_dependencies' in plan and
            (type(plan['producer_dependencies']) is not bool
             or (plan['producer_dependencies'] and plan.get('producer_observation') is not True))):
        raise LedgerError('producer dependencies require assigned observation')
    if purpose not in {'head', 'fresh_main', 'domain'}:
        raise LedgerError('invalid full-run purpose')
    if purpose != 'domain' and plan.get('producer_observation') is True:
        raise LedgerError('producer observation requires domain execution')
    if purpose in {'fresh_main', 'domain'} and (type(native_timeout_s) not in (int, float)
            or not math.isfinite(native_timeout_s) or native_timeout_s <= 0):
        raise LedgerError('fresh-main needs the configured native timeout')
    suite = 'ledger-head-full' if purpose == 'head' else 'fresh-main-full'
    if purpose == 'domain':
        suite = 'domain-' + plan['domain_suite']
        _suite_sample_stem(plan['spec_id'], 'head', suite, 1)
    if binding.get('status') != 'ready':
        raise LedgerError('dispatch has no eligible full head identity')
    command = binding['identity']['command']
    if plan.get('suite_commands') != [command] and not (
            # SPEC-NS-KIT-348: one declared suite of a multi-suite dispatch.
            'suite' in binding['identity'] and command in (plan.get('suite_commands') or [])):
        raise LedgerError('head command differs from dispatch')
    arm = Path(plan['arm_working_directories']['head']).resolve()
    out_dir = out_dir.resolve()
    if out_dir == arm or out_dir.is_relative_to(arm):
        raise LedgerError('native head evidence must be outside the assigned checkout')
    if _run_git(arm, 'rev-parse', 'HEAD').strip() != plan['head_commit']:
        raise LedgerError('assigned head moved before native execution')
    before = capture_verifier_footprint(arm)
    if purpose in {'fresh_main', 'domain'} and before.porcelain.strip():
        raise LedgerError('fresh-main ledger requires a clean assigned checkout')
    expected = (plan.get('footprint_before') or {}).get('head')
    if expected != {'tree': before.tree, 'porcelain': before.porcelain}:
        raise LedgerError('assigned head changed before native execution')
    # Pin the actual effective child environment, including controlled capture
    # additions, before reviewing authority. The CLI child inherits these exact
    # values; no process-wide environment mutation or selection exclusion.
    if purpose == 'head':
        from source_compliance import launch
        launch(plan, source_review, arm='head', command=command, root=arm)
    environment = {**os.environ, **binding['identity'].get('env', {}),
        'PYTHONDONTWRITEBYTECODE': '1', 'NIGHTSHIFT_LEDGER_JUNIT': str(out_dir / 'junit.xml')}
    if purpose == 'domain' and 'domain_runtime_output' in plan:
        if Path(plan['domain_runtime_output']).resolve() != out_dir / 'runtime-context.json':
            raise LedgerError('domain runtime observation destination mismatch')
        environment['NIGHTSHIFT_DOMAIN_RUNTIME_OUTPUT'] = plan['domain_runtime_output']
    capture = _head_pytest_capture(command, out_dir / 'junit.xml', environment)
    # SPEC-NS-KIT-347: a declared runner kind selects the parser; undeclared commands keep
    # today's behaviour. A wrapper declared to drive pytest gets the same JUnit output option.
    from .native_context import ledger_runner_kind
    runner_kind = ledger_runner_kind(binding['identity'].get('runner_kind'))
    if runner_kind == 'pytest' and not capture:
        environment['PYTEST_ADDOPTS'] = (environment.get('PYTEST_ADDOPTS', '') +
                                        ' --junitxml=' + shlex.quote(str(out_dir / 'junit.xml'))).strip()
        capture = True
    session_log, marker_dir = out_dir / 'pytest-sessions.jsonl', out_dir / 'pytest-session-marker'
    # Only the kit sets the session-marker variables; a wrapper never inherits them.
    for name in ('NIGHTSHIFT_LEDGER_SESSION_ACTIVE', 'NIGHTSHIFT_LEDGER_SESSION_LOG'):
        environment.pop(name, None)
    if runner_kind == 'pytest':
        # Every pytest session that sees this PYTHONPATH auto-loads the run-private marker plugin.
        environment['PYTHONPATH'] = os.pathsep.join(filter(None, (str(marker_dir), environment.get('PYTHONPATH', ''))))
        environment['NIGHTSHIFT_LEDGER_SESSION_LOG'] = str(session_log)
    environment.update(NIGHTSHIFT_LEDGER_HEAD_CAPTURE='1', NIGHTSHIFT_RUN_ID=str(plan['run_id']))
    preflight_verification_destinations(metrics_dir=out_dir / 'metrics', output_dir=out_dir,
        read_only_arms=[Path(path) for path in plan['arm_working_directories'].values()], environment=environment)
    admission = _verification_launch_admission(arm, spec_id=plan['spec_id'], run_id=plan['run_id'],
        command=command, arm='head', action='suite_sample', action_id=f'head:{suite}:1',
        phase='review', binding=Path(plan['economics_binding']) if plan.get('economics_binding') else None,
        environment=environment)
    if admission is not None and not admission['launch_allowed']:
        raise LedgerError('verification economics hold: ' + ','.join(admission['reason_codes']))
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    junit, target = out_dir / 'junit.xml', out_dir / 'record.json'
    for old in (junit, target, session_log):
        old.unlink(missing_ok=True)
    if runner_kind == 'pytest':
        _write_session_marker(marker_dir)
    if purpose == 'domain' and 'domain_runtime_output' in plan:
        setup_directory = out_dir / 'environment-setup'
        setup_directory.mkdir(mode=0o700)
        # The suite-sample child resolves the subject kit from --kit-root; the
        # parent must key the uv runtime receipt on the same kit's config.
        import functools as _functools
        from execution_context import validate_subject_kit_root as _validate_subject_kit_root
        setup = verification_environment_setup(['bash', '-c', command], root=arm,
            output_root=setup_directory, timeout_s=native_timeout_s,
            environment=environment, materialize=True,
            resolve_kit=(_functools.partial(_validate_subject_kit_root, kit_root=services.kit_root)
                         if services.kit_root is not None else None))
        persist_private(setup_directory, 'parent-setup.json', json.dumps(setup, sort_keys=True))
        if not setup['launch_allowed']:
            raise LedgerError('domain UV setup refused: ' + ','.join(setup['reason_codes']))
    from nightshift_verification.native_capture import source_digest as capture_source_digest
    capture_digest = capture_source_digest()
    from .native_evidence import source_digest as codec_source_digest
    codec_digest = codec_source_digest()
    from .native_context import source_digest as context_source_digest
    context_digest = context_source_digest()
    from .native_backend import source_digest as backend_source_digest
    backend_digest = backend_source_digest()
    from .native_timing import source_digest as timing_source_digest
    timing_digest = timing_source_digest()
    protocol_digest = source_digest()
    helper_digest = sha256_hex(services.entrypoint.read_bytes())
    sample_root = out_dir / ('native-sample-' + uuid.uuid4().hex)
    argv = [sys.executable, str(services.entrypoint.resolve()), 'suite-sample', '--spec-id', plan['spec_id'],
            '--arm', 'head', '--suite', suite, '--metrics-dir', str(out_dir / 'metrics'),
            '--output-dir', str(sample_root), '--', 'bash', '-c', command]
    if services.kit_root is not None:
        argv[3:3] = ['--kit-root', str(services.kit_root.resolve())]
    if purpose == 'head':
        from source_compliance import load_reference
        transport_plan = persist_private(out_dir, 'source-plan.json', json.dumps(dict(plan), sort_keys=True))
        transport_review = persist_private(out_dir, 'source-review.json', json.dumps(load_reference(source_review), sort_keys=True))
        for flag, path in (('--plan', out_dir / 'source-plan.json'), ('--source-review', out_dir / 'source-review.json')):
            argv[argv.index('--'):argv.index('--')] = [flag, str(path), flag+'-sha256', hashlib.sha256(path.read_bytes()).hexdigest()]
    for path in plan['arm_working_directories'].values():
        argv[argv.index('--'):argv.index('--')] = ['--read-only-arm', str(path)]
    if plan.get('economics_binding'):
        argv[argv.index('--'):argv.index('--')] = ['--economics-binding', plan['economics_binding']]
    if native_timeout_s is not None:
        argv[argv.index('--'):argv.index('--')] = ['--native-timeout-s', str(native_timeout_s)]
    observation = None
    observation_digest = None
    prefix = []
    if purpose == 'domain' and plan.get('producer_observation') is True:
        from . import producer_observation
        observation_digest = producer_observation.source_digest()
        observation, prefix = producer_observation.prepare(
            services.entrypoint.resolve().parent, out_dir / 'producer-observation', cwd=arm,
            qualify_dependencies=plan.get('producer_dependencies') is True)
    with (out_dir / 'wrapper-output.log').open('wb') as sink:
        done = subprocess.run(prefix + argv, cwd=arm, stdout=sink,
            stderr=subprocess.STDOUT, env=environment,
            **({'pass_fds': services.inherited_fds} if services.inherited_fds else {}))
    if observation is not None:
        observation = producer_observation.finish(observation, wrapper_exit=done.returncode)
    result = {'native_exit': None, 'wrapper_exit': done.returncode,
              'record_status': 'unavailable', 'reason': 'head_proof_unavailable'}
    try:
        stem = _suite_sample_stem(plan['spec_id'], 'head', suite, 1)
        process = json.loads((sample_root / (stem + '.process.json')).read_text())
        receipt = process['retained_native']
        if (purpose in {'fresh_main', 'domain'} and receipt.get('kind') == 'native'
                and receipt.get('spec_id') == plan['spec_id'] and receipt.get('run_id') == plan['run_id']
                and receipt.get('command') == ['bash', '-c', command]
                and receipt.get('suite') == suite and type(receipt.get('native_exit_code')) is int):
            # Native outcome survives diagnostic/storage failure; an incomplete
            # proof still cannot become an eligible ledger record.
            result['native_exit'] = receipt['native_exit_code']
            result['native_timed_out'] = receipt.get('timed_out')
        if (receipt.get('kind') == 'native' and receipt.get('spec_id') == plan['spec_id']
                and receipt.get('run_id') == plan['run_id'] and receipt.get('arm') == 'head'
                and receipt.get('command') == ['bash', '-c', command] and receipt.get('suite') == suite):
            _record_native_timing(plan, receipt, out_dir=out_dir, arm='fresh-main' if purpose == 'fresh_main' else 'head',
                suite=suite, sample=receipt.get('sample', 1), invocation_identity=receipt.get('invocation_identity'),
                metrics_dir=out_dir / 'timing' / 'metrics')
        if not receipt['raw_complete'] or receipt['launch_denied']:
            raise LedgerError('suite-sample native receipt unavailable')
        raw = (sample_root / (stem + '.log')).read_bytes()
        if sha256_hex(raw) != receipt['raw_sha256']:
            raise LedgerError('suite-sample native bytes changed')
        (out_dir / 'native-output.log').write_bytes(raw)
        created = _parse_iso(receipt['created'])
        if created is None:
            raise LedgerError('suite-sample native creation time unavailable')
        native = {'exit_code': receipt['native_exit_code'], 'executed': True, 'created': receipt['created'],
                  'command': command, 'process_receipt': receipt, 'raw_output': raw.decode('utf-8'),
                  'capture': {'pytest_junit_output_option': capture}}
        if observation is not None:
            native['producer_observation'] = observation
        if purpose == 'domain' and 'domain_runtime_output' in plan:
            native['runtime_context'] = json.loads(Path(plan['domain_runtime_output']).read_text())
        result['native_exit'] = native['exit_code']
        if purpose in {'fresh_main', 'domain'}:
            native.update(execution_purpose=purpose, timed_out=receipt.get('timed_out'))
            result['native_timed_out'] = receipt.get('timed_out')
    except (LedgerError, ValueError, OSError, KeyError, TypeError) as error:
        result['detail'] = str(error)
        persist_private(out_dir, 'head-result.json', json.dumps(result, sort_keys=True))
        return result
    try:
        after = capture_verifier_footprint(arm)
        if before != after or _run_git(arm, 'rev-parse', 'HEAD').strip() != plan['head_commit']:
            raise LedgerError('head checkout mutated during native execution')
        if runner_kind == 'pytest' and not junit.is_file():
            raise LedgerError('declared_runner_output_mismatch: declared pytest wrote no JUnit report')
        if runner_kind == 'pytest':
            session_error, result['declared_pytest_sessions'] = _declared_pytest_session_errors(session_log, junit)
            if session_error is not None:
                raise LedgerError('declared_runner_output_mismatch: declared pytest wrapper: ' + session_error)
        if runner_kind == 'pytest':
            # One pytest session must own the report; a second session would overwrite it.
            session_text = (out_dir / 'native-output.log').read_text(encoding='utf-8')
            summary = [line for line in session_text.splitlines() if _PYTEST_COUNT_RE.search(line) and ' in ' in line]
            try:
                if not summary:
                    raise VerdictAssemblyError('no pytest session summary')
                _parse_pytest_text(session_text, summary)
            except VerdictAssemblyError as error:
                raise LedgerError('declared_runner_output_mismatch: declared pytest output is not one '
                                  f'pytest session: {error}') from error
        if junit.is_file() and runner_kind in (None, 'pytest'):
            xml = junit.read_bytes()
            native.update({'format': 'junit', 'junit_xml': xml.decode('utf-8'), 'junit_sha256': sha256_hex(xml)})
        else:
            text = (out_dir / 'native-output.log').read_text(encoding='utf-8')
            native.update({'format': 'xcode-terminal', 'output_log': text, 'output_sha256': sha256_hex(text.encode())})
        if native_observer is not None:
            # Observe this actual captured attempt after source/footprint checks.
            # Failed execution stays failed and can never seal a passing ledger.
            native_observer.update(copy.deepcopy(native))
        try:
            results, claimed, digest = _head_native_results(native)
        except (LedgerError, ET.ParseError) as error:
            if runner_kind is None:
                raise
            raise LedgerError(f'declared_runner_output_mismatch: declared {runner_kind} output did not parse: {error}') from error
        record = build_record(binding['identity'], results, run_id=plan['run_id'],
            commit=plan['head_commit'], native_result=native, evidence_digest=digest,
            now=created, reported_total=claimed)
        record['producer'] = {'kind': {'head': 'independent-head-native-v1',
            'fresh_main': 'fresh-main-native-v1', 'domain': 'domain-native-v1'}[purpose],
            'helper_sha256': helper_digest, 'capture_sha256': capture_digest,
            'ledger_sha256': protocol_digest, 'codec_sha256': codec_digest,
            'context_sha256': context_digest, 'backend_sha256': backend_digest, 'timing_sha256': timing_digest,
            'spec_id': plan['spec_id'], 'plan_digest': _head_plan_digest(plan)}
        if observation_digest is not None:
            record['producer']['observation_sha256'] = observation_digest
        if services.kit_root is not None:
            record['producer']['subject_kit_root'] = str(services.kit_root.resolve())
        record['receipt_digest'] = _receipt_digest(record)
        if purpose == 'domain':
            errors = _full_native_run_errors(record, producer_kind='domain-native-v1', plan=plan)
        else:
            errors = head_run_errors(record, plan=plan) if purpose == 'head' else fresh_main_run_errors(record, plan=plan)
        if errors:
            raise LedgerError(errors[0])
        write_ledger(target, record)
        result.update({'record_status': 'sealed', 'reason': {'head': 'independent_head_executed',
                       'fresh_main': 'fresh_main_executed', 'domain': 'domain_executed'}[purpose],
                       'record': str(target), 'receipt_digest': record['receipt_digest']})
    except (LedgerError, ValueError, KeyError, OSError, ET.ParseError) as error:
        result['detail'] = str(error)
    persist_private(out_dir, 'native-exit.json', json.dumps(native, sort_keys=True))
    persist_private(out_dir, 'head-result.json', json.dumps(result, sort_keys=True))
    return result




def write_ledger(path: Path, record: Mapping[str, Any]) -> None:
    errors = verify_record(dict(record))
    if errors:
        raise LedgerError("refusing to write an invalid ledger: " + errors[0])
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
