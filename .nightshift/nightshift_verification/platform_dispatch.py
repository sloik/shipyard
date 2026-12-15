"""Post-merge dispatch of selected Linux-platform catalog suites (SPEC-NS-KIT-340).

After an accepted merge the coordinator dispatches each selected Linux-platform
suite once to the shared Oracle queue ('tla-queue'), bound to the merged commit
and the suite's catalog input identity, records the returned result only when it
matches both, and reports every selected suite as pending until it is recorded or
expired. The four decisions ('dispatch', 'record', 'verdict', 'linux_selection')
have the signatures of SPEC-NS-KIT-339's conformance oracle
(formal/platform_dispatch/oracle.py) and are the ones the ledger below executes.

State lives in a durable ledger in the repository's Git common directory (beside
the StatusStore database), outside every tracked path. It is keyed by the frozen
request (merged commit, suite, input identity digest): one queue request per key;
a restarted coordinator recovers a queued job by its recorded id and never
resubmits it. The merge verdict this module reports is informational: it never
accepts, reverts or holds a merge.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import lzma
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

from .domain_catalog import CatalogError, DomainCatalog

SCHEMA_VERSION = 1
LINUX = 'linux'
STATUSES = ('none', 'dispatched', 'running', 'returned', 'recorded', 'expired')
TERMINAL = ('recorded', 'expired')
QUEUE_PROJECT = 'Nightshift'
QUEUE_TERMINAL = frozenset({'completed', 'cancelled', 'timed_out', 'resource_exhausted', 'interrupted', 'failed'})
LEDGER_DIR = 'nightshift-platform-dispatch'
MAX_INPUT_BYTES = 64 * 1024 * 1024      # the queue client's input cap
MAX_BUNDLE_MEMBERS = 15000              # the job workspace has 30,000 inodes
DEFAULT_TIMEOUT_S = 3600
SUITE_TIMEOUT_S = {'verification-linux': 14400}  # the lane's two-record trend case runs 2-3.5 h
DISPATCH_DEADLINE_S = 6 * 3600          # a slot the queue never accepted expires after this
RESULT_GRACE_S = 2 * 3600               # beyond the job timeout, for queue latency
WORKER = Path(__file__).with_name('platform_dispatch_worker.py')
BUNDLE_BASE = ('canonical', ':(exclude)canonical/reports', ':(exclude)canonical/eval-specs')
# The formal lane run by verification-linux reads these sources; the 64 MiB input cap
# and the job's inode budget exclude the retained proof packets (see the 20261122 run).
BUNDLE_PATHSPECS = {
    'verification-linux': BUNDLE_BASE + (
        'formal/nightshift', 'formal/coherence', 'formal/coherence_gate', 'formal/completion_waiver',
        'formal/platform_dispatch', 'formal/native_inventory', ':(glob)formal/**/*.tla',
        ':(glob)formal/**/configs/**', 'plans/Nightshift-Formal-Verification-Pilot.md'),
}

# Named refusals and expiries.
FOREIGN_COMMIT = 'platform_result_foreign_commit'
STALE_COMMIT = 'platform_result_stale_commit'
INPUT_MISMATCH = 'platform_result_input_mismatch'
FOREIGN_JOB = 'platform_result_foreign_job'
RECEIPT_MISSING = 'platform_result_receipt_missing'
QUEUE_UNAVAILABLE = 'queue_unavailable'
QUEUE_NOT_COMPLETED = 'queue_not_completed'
QUEUE_OUTPUTS_EXPIRED = 'queue_outputs_expired'
QUEUE_TIMEOUT = 'queue_timeout'
KIT_UNAVAILABLE = 'platform_dispatch_kit_unavailable'
BUNDLE_OVER_CAP = 'platform_bundle_over_input_cap'
SELECTION_UNAVAILABLE = 'platform_selection_unavailable'
DISPATCH_ERROR = 'platform_dispatch_error'
RECONCILE_ERROR = 'platform_reconcile_error'


class DispatchBlocked(Exception):
    """A slot cannot be dispatched now; 'retryable' says whether a later reconcile may."""

    def __init__(self, reason: str, detail: str = '', *, retryable: bool = True):
        super().__init__(reason + (': ' + detail if detail else ''))
        self.reason, self.detail, self.retryable = reason, detail, retryable


# --- the four decisions (SPEC-NS-KIT-339 oracle signatures) -------------------------------

def dispatch(status: str, jobs: int, queue_up: bool, restart: bool = False) -> tuple[str, int]:
    """Next (status, jobs) of one merge/suite slot. A restart reuses the recorded job."""
    if restart:
        return status, jobs
    if status == 'none' and queue_up:
        return 'dispatched', jobs + 1
    return status, jobs


def record(slot_commit, head, identity: str, outcome: str):
    """(status, credited commit or None, credit or None) for a returned result.

    Only an own-commit, own-input result is credited, and only to its own merge,
    never to the newer head. Anything else ends the slot as an explicit expiry.
    """
    if identity != 'own':
        return 'expired', None, None
    return 'recorded', slot_commit, outcome


def verdict(mac_done: bool, mac_pass: bool, slots: dict) -> str:
    """Merge verdict; 'slots' maps each selected Linux suite to (status, credit)."""
    if not mac_done or any(status not in TERMINAL for status, _ in slots.values()):
        return 'open'
    if not mac_pass or any(credit == 'fail' for _, credit in slots.values()):
        return 'failed'
    if all(credit == 'pass' for _, credit in slots.values()):
        return 'passed'
    return 'incomplete'


def linux_suites(catalog: DomainCatalog) -> frozenset:
    return frozenset(name for name, suite in catalog.suites.items() if suite.platform == LINUX)


def selection_for_paths(catalog: DomainCatalog, paths) -> frozenset:
    """The Linux-platform suites of the catalog's own impact of these changed paths."""
    return frozenset(catalog.impact(paths).suites) & linux_suites(catalog)


def linux_selection(changed, catalog: DomainCatalog | None = None) -> frozenset:
    """Linux suites selected by a set of changed catalog domains (one owned input each)."""
    catalog = catalog or kit_catalog()
    domains = sorted(changed)
    if set(domains) - set(catalog.domains):
        raise CatalogError('domain_catalog_domain_unknown')
    return selection_for_paths(catalog, [catalog.domains[name].inputs[0] for name in domains])


def kit_catalog() -> DomainCatalog:
    """This kit's own catalog (canonical/ or an install's .nightshift/)."""
    from .domain_catalog import load_catalog_json
    return DomainCatalog(load_catalog_json(Path(__file__).resolve().parents[1].joinpath(
        'domain-dependencies.json').read_text()))


def classify_result(request: dict, receipt, *, job: str, other_commits=()) -> tuple[str, str | None]:
    """('own' | 'other_commit' | 'other_inputs', named reason) of a returned receipt."""
    if not isinstance(receipt, dict):
        return 'other_inputs', RECEIPT_MISSING
    if receipt.get('commit') != request['commit']:
        return 'other_commit', STALE_COMMIT if receipt.get('commit') in set(other_commits) else FOREIGN_COMMIT
    if receipt.get('job') != job or receipt.get('request_key') != request['request_key']:
        return 'other_inputs', FOREIGN_JOB
    if any(receipt.get(field) != request[field]
           for field in ('suite', 'inputs_sha256', 'bundle_sha256', 'runtime_sha256', 'tests')):
        return 'other_inputs', INPUT_MISMATCH
    return 'own', None


def queue_outcome(outcome, job: str) -> tuple[str | None, str | None]:
    """('pass' | 'fail', None) for a completed native job, else (None, named expiry)."""
    if not isinstance(outcome, dict) or outcome.get('schema') != 1 or outcome.get('job') != job:
        return None, QUEUE_UNAVAILABLE
    kind = outcome.get('kind')
    if kind == 'native' and outcome.get('source') == 'native' and type(outcome.get('exit')) is int:
        return ('pass' if outcome['exit'] == 0 else 'fail'), None
    if kind == 'not_completed':
        return None, QUEUE_TIMEOUT if outcome.get('status') == 'timed_out' else QUEUE_NOT_COMPLETED
    if kind == 'outputs_expired':
        return None, QUEUE_OUTPUTS_EXPIRED
    return None, QUEUE_UNAVAILABLE


# --- durable ledger ------------------------------------------------------------------------

def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def slot_id(commit: str, suite: str, inputs_sha256: str) -> str:
    return _digest([commit, suite, inputs_sha256])[:32]


def request_key(commit: str, suite: str, inputs_sha256: str) -> str:
    return 'ns340-' + suite + '-' + commit[:12] + '-' + inputs_sha256[:12]


class Ledger:
    """Atomic JSON records under one exclusive lock: slots, merges and staged jobs."""

    def __init__(self, root: Path):
        self.root = Path(root)

    @contextlib.contextmanager
    def locked(self):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self.root / '.lock', 'a+b') as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            yield self

    def _write(self, path: Path, value: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        body = json.dumps(value, sort_keys=True, indent=1).encode() + b'\n'
        descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', suffix='.tmp', dir=path.parent)
        try:
            with os.fdopen(descriptor, 'wb') as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @staticmethod
    def _read(path: Path):
        if not path.exists():
            return None
        value = json.loads(path.read_text())
        if not isinstance(value, dict) or value.get('schema_version') != SCHEMA_VERSION:
            raise ValueError('platform dispatch ledger record is invalid: ' + path.name)
        return value

    def slot(self, sid: str):
        return self._read(self.root / 'slots' / (sid + '.json'))

    def put_slot(self, slot: dict) -> None:
        if slot['status'] not in STATUSES or slot['jobs'] > 1:
            raise ValueError('platform dispatch slot state is invalid')
        self._write(self.root / 'slots' / (slot['slot_id'] + '.json'), slot)

    def slots(self) -> list[dict]:
        return [self._read(p) for p in sorted((self.root / 'slots').glob('*.json'))]

    def merge(self, commit: str):
        return self._read(self.root / 'merges' / (commit + '.json'))

    def put_merge(self, merge: dict) -> None:
        self._write(self.root / 'merges' / (merge['commit'] + '.json'), merge)

    def merges(self) -> list[dict]:
        return [self._read(p) for p in sorted((self.root / 'merges').glob('*.json'))]

    def job_dir(self, sid: str) -> Path:
        return self.root / 'jobs' / sid


def _git(repo: Path, *args: str, binary: bool = False):
    done = subprocess.run(['git', *args], cwd=repo, capture_output=True, check=False)
    if done.returncode:
        raise ValueError('git ' + args[0] + ' failed: ' + done.stderr.decode('utf-8', 'replace').strip()[-200:])
    return done.stdout if binary else done.stdout.decode()


def ledger_root(repo: Path) -> Path:
    """The repository's own durable state directory: its Git common directory."""
    return Path(_git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()) / LEDGER_DIR


# --- queue adapter -------------------------------------------------------------------------

class QueueClient:
    """The shared 'tla-queue' client; every non-native answer is an explicit state, never a pass."""

    def __init__(self, executable: str | None = None, *, project: str = QUEUE_PROJECT, runner=subprocess.run):
        self.executable = executable or shutil.which('tla-queue')
        self.project, self.runner = project, runner

    def _run(self, *args: str):
        if not self.executable:
            raise DispatchBlocked(QUEUE_UNAVAILABLE, 'tla-queue client missing')
        return self.runner([self.executable, *args], capture_output=True, text=True, check=False)

    def submit(self, source: Path, key: str, timeout_s: int, command: list[str]) -> str:
        done = self._run('submit', '--project', self.project, '--source', str(source), '--request-key', key,
                         '--timeout', str(timeout_s), '--output', 'results', '--', *command)
        if done.returncode != 0:
            raise DispatchBlocked(QUEUE_UNAVAILABLE, (done.stderr or '').strip()[-300:])
        try:
            ack = json.loads(done.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise DispatchBlocked(QUEUE_UNAVAILABLE, 'unreadable submit acknowledgement') from None
        if not isinstance(ack, dict):
            raise DispatchBlocked(QUEUE_UNAVAILABLE, 'malformed submit acknowledgement')
        job = ack.get('job')
        if ack.get('request_key') != key or not isinstance(job, str) or not job:
            raise DispatchBlocked(QUEUE_UNAVAILABLE, 'acknowledgement names another request')
        return job

    def status(self, job: str) -> dict:
        done = self._run('status', job)
        try:
            row = json.loads(done.stdout) if done.returncode == 0 else None
        except ValueError:
            row = None
        if not isinstance(row, dict) or not isinstance(row.get('status'), str):
            raise DispatchBlocked(QUEUE_UNAVAILABLE, (done.stderr or '').strip()[-300:])
        return row

    def wait(self, job: str, fetch: Path, outcome_file: Path) -> dict:
        """Called only once the job is terminal; the '--outcome' file is the answer."""
        self._run('wait', '--fetch', str(fetch), '--outcome', str(outcome_file), job)
        try:
            return json.loads(outcome_file.read_text())
        except (OSError, ValueError):
            return {'schema': 1, 'job': job, 'kind': 'unavailable', 'source': 'queue'}


# --- frozen request: selection, identity, bundle --------------------------------------------

def changed_paths(repo: Path, before: str, after: str) -> list[str]:
    raw = _git(repo, 'diff', '--no-renames', '--name-only', '-z', before, after, '--')
    return [path for path in raw.split('\0') if path]


def catalog_at(repo: Path, commit: str, config_rel: str) -> DomainCatalog | None:
    """The catalog the merged commit's own configuration declares; None when it declares none."""
    from config_migrations import load_config_documents, merge_config_documents
    from suite_lanes import resolve_catalog_configuration
    try:
        text = _git(repo, 'show', commit + ':' + config_rel)
    except ValueError:
        return None
    config = merge_config_documents(load_config_documents(text))
    declared = 'domain_catalog_file' in (config.get('commands') or {})
    tracked = _git(repo, 'ls-tree', '-r', '--name-only', '-z', commit).rstrip('\0').split('\0')
    config = resolve_catalog_configuration(config, lambda path: _git(repo, 'show', commit + ':' + path),
                                           tracked_paths=[path for path in tracked if path])
    data = (config.get('commands') or {}).get('domain_catalog')
    if data is None and declared:
        raise CatalogError('domain_catalog_declared_but_unavailable')
    return DomainCatalog(data) if data is not None else None


class CommitReader:
    """Exact blob bytes of one commit through one 'git cat-file --batch' process."""

    def __init__(self, repo: Path, commit: str):
        raw = _git(repo, 'ls-tree', '-r', '-z', '--full-tree', commit, binary=True)
        self.tree = {}
        for entry in raw.split(b'\0')[:-1]:
            meta, name = entry.split(b'\t', 1)
            mode, kind, oid = meta.split(b' ')
            self.tree[os.fsdecode(name)] = (mode, kind, oid)
        self.process = subprocess.Popen(['git', 'cat-file', '--batch'], cwd=repo,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def read(self, path: str) -> bytes:
        mode, kind, oid = self.tree.get(path, (None, None, None))
        if kind != b'blob' or mode not in (b'100644', b'100755'):
            raise KeyError(path)
        self.process.stdin.write(oid + b'\n')
        self.process.stdin.flush()
        header = self.process.stdout.readline().split()
        data = self.process.stdout.read(int(header[2]))
        self.process.stdout.read(1)
        return data

    def close(self) -> None:
        self.process.stdin.close()
        self.process.wait()


def load_kit(kit_dir: Path) -> dict:
    """The pinned job kit: runtime archive (+ optional pylibs and Oracle tool pins)."""
    try:
        kit = json.loads((Path(kit_dir) / 'kit.json').read_text())
        runtime = Path(kit_dir) / kit['runtime']
        if hashlib.sha256(runtime.read_bytes()).hexdigest() != kit['runtime_sha256']:
            raise DispatchBlocked(KIT_UNAVAILABLE, 'runtime archive differs from its pin')
        if not isinstance(kit.get('python_prefix'), str):
            raise DispatchBlocked(KIT_UNAVAILABLE, 'kit.json lacks python_prefix')
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise DispatchBlocked(KIT_UNAVAILABLE, type(error).__name__) from None
    kit['dir'] = str(Path(kit_dir).resolve())
    return kit


def _bundle(repo: Path, commit: str, suite: str, target: Path) -> tuple[str, int]:
    """Deterministic xz-compressed 'git archive' of the suite's source subset."""
    pathspecs = BUNDLE_PATHSPECS.get(suite, BUNDLE_BASE)
    tar_path = target.with_suffix('.tar-tmp')
    with tar_path.open('wb') as out:
        done = subprocess.run(['git', 'archive', '--format=tar', commit, '--', *pathspecs], cwd=repo,
                              stdout=out, stderr=subprocess.PIPE, check=False)
    if done.returncode:
        tar_path.unlink(missing_ok=True)
        raise ValueError('git archive failed')
    with tarfile.open(tar_path) as archive:
        members = sum(1 for _ in archive)
    if members > MAX_BUNDLE_MEMBERS:
        tar_path.unlink()
        raise DispatchBlocked(BUNDLE_OVER_CAP, str(members) + ' members', retryable=False)
    digest = hashlib.sha256()
    with tar_path.open('rb') as source, lzma.open(target, 'wb', preset=6) as sink:
        for chunk in iter(lambda: source.read(1 << 20), b''):
            sink.write(chunk)
    tar_path.unlink()
    with target.open('rb') as data:
        for chunk in iter(lambda: data.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest(), members


def stage(repo: Path, slot: dict, ledger: Ledger, kit_dir: Path) -> dict:
    """Write the job's immutable inputs once; a retry reuses them byte for byte."""
    staged = ledger.job_dir(slot['slot_id']) / 'source'
    request_path = staged / 'request.json'
    if request_path.exists():
        return json.loads(request_path.read_text())
    kit = load_kit(kit_dir)
    ledger.job_dir(slot['slot_id']).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    building = Path(tempfile.mkdtemp(prefix='.stage-', dir=ledger.job_dir(slot['slot_id']).parent))
    try:
        bundle_sha, members = _bundle(repo, slot['commit'], slot['suite'], building / 'source.tar.xz')
        shutil.copyfile(Path(kit['dir']) / kit['runtime'], building / 'runtime.tar.gz')
        if kit.get('pylibs'):
            shutil.copytree(Path(kit['dir']) / kit['pylibs'], building / 'pylibs', symlinks=False)
        shutil.copyfile(WORKER, building / 'worker.py')
        size = sum(p.stat().st_size for p in building.rglob('*') if p.is_file())
        if size > MAX_INPUT_BYTES - 1024 * 1024:
            raise DispatchBlocked(BUNDLE_OVER_CAP, str(size) + ' bytes', retryable=False)
        tests = list(slot['tests'])
        root = tests[0].split('/', 1)[0] if all('/' in t for t in tests) else ''
        if root and not all(t.startswith(root + '/') for t in tests):
            root = ''
        request = {'schema_version': SCHEMA_VERSION, 'request_key': slot['request_key'], 'commit': slot['commit'],
                   'suite': slot['suite'], 'inputs_sha256': slot['inputs_sha256'], 'tests': tests,
                   'test_cwd': root, 'bundle_sha256': bundle_sha, 'bundle_members': members,
                   'runtime_sha256': kit['runtime_sha256'], 'python_prefix': kit['python_prefix'],
                   'worker_sha256': hashlib.sha256(WORKER.read_bytes()).hexdigest(),
                   'tools': kit.get('tools') or {}, 'timeout_s': SUITE_TIMEOUT_S.get(slot['suite'], DEFAULT_TIMEOUT_S),
                   'command': list(kit.get('launcher') or ['python3', '-I', '-B']) + ['worker.py']}
        (building / 'request.json').write_text(json.dumps(request, sort_keys=True, indent=1) + '\n')
        staged.parent.mkdir(parents=True, exist_ok=True)
        os.replace(building, staged)
    finally:
        if building.exists():
            shutil.rmtree(building)
    return request


# --- coordinator operations -----------------------------------------------------------------

def _now(now):
    return time.time() if now is None else now


def _event(slot: dict, at: float, event: str, **fields) -> None:
    slot['updated_at'] = at
    slot['history'] = (slot.get('history') or [])[-49:] + [{'at': at, 'event': event, **fields}]


def _deadline(slot: dict) -> float:
    """When an unsettled slot expires: its job's timeout plus grace, or the dispatch deadline."""
    if slot.get('job') and slot.get('dispatched_at') is not None:
        return slot['dispatched_at'] + (slot.get('request') or {}).get('timeout_s', DEFAULT_TIMEOUT_S) + RESULT_GRACE_S
    return slot['created_at'] + DISPATCH_DEADLINE_S


def _expire(slot: dict, reason: str, at: float, detail: str = '') -> None:
    slot.update(status='expired', reason=reason, detail=detail, credit=None, credited_commit=None)
    _event(slot, at, 'expired', reason=reason)


def _try_submit(repo, slot, ledger, client, kit_dir, at):
    """One dispatch attempt of a slot with no job yet; the queue's ACK alone makes it dispatched.

    The dispatch decision is consulted first: unless it moves this slot from 'none' to
    'dispatched' with exactly one more job, nothing is submitted."""
    planned = dispatch(slot['status'], slot['jobs'], True)
    if planned != ('dispatched', slot['jobs'] + 1):
        _event(slot, at, 'dispatch_refused', status=slot['status'], jobs=slot['jobs'])
        return
    try:
        request = stage(repo, slot, ledger, kit_dir)
        slot['request'] = request
        slot['submit_attempts'] = slot.get('submit_attempts', 0) + 1
        job = client.submit(ledger.job_dir(slot['slot_id']) / 'source', slot['request_key'],
                            request['timeout_s'], request['command'])
    except DispatchBlocked as blocked:
        slot.update(reason=blocked.reason, detail=blocked.detail)
        status, jobs = dispatch(slot['status'], slot['jobs'], False)
        slot.update(status=status, jobs=jobs)
        if not blocked.retryable:
            _expire(slot, blocked.reason, at, blocked.detail)
        else:
            _event(slot, at, 'dispatch_blocked', reason=blocked.reason)
        return
    status, jobs = planned
    slot.update(status=status, jobs=jobs, job=job, reason=None, detail='', dispatched_at=at)
    _event(slot, at, 'dispatched', job=job)


def dispatch_merge(repo: Path, commit: str, *, before: str | None = None, config_rel: str,
                   ledger: Ledger | None = None, client: QueueClient | None = None,
                   kit_dir: Path | None = None, mac: tuple[bool, bool] | None = None,
                   mac_source: str = 'explicit', spec_id: str | None = None,
                   now: float | None = None) -> dict | None:
    """R1: dispatch each selected Linux suite of this merge once. None: no catalog declared."""
    repo = Path(repo).resolve()
    commit = _git(repo, 'rev-parse', '--verify', commit + '^{commit}').strip()
    before = _git(repo, 'rev-parse', '--verify', (before or commit + '^1') + '^{commit}').strip()
    catalog = catalog_at(repo, commit, config_rel)
    if catalog is None:
        return None
    ledger = ledger or Ledger(ledger_root(repo))
    kit_dir = Path(kit_dir) if kit_dir is not None else ledger.root / 'kit'
    client = client or QueueClient()
    at = _now(now)
    selected = sorted(selection_for_paths(catalog, changed_paths(repo, before, commit)))
    with ledger.locked():
        merge = ledger.merge(commit) or {'schema_version': SCHEMA_VERSION, 'commit': commit, 'created_at': at,
                                         'slots': {}, 'mac': {'done': False, 'pass': False}}
        if mac is not None:
            merge['mac'] = {'done': mac[0], 'pass': mac[1], 'source': mac_source}
        # Selection is monotone per merge commit: a re-dispatch (another base, another
        # caller) may add suites but never drops one, so a pending slot stays visible.
        selected = sorted(set(merge.get('selected') or ()) | set(selected))
        bases = list(merge.get('bases') or ([merge['before']] if merge.get('before') else []))
        if before not in bases:
            bases.append(before)
        merge.update(before=before, bases=bases, config=config_rel, selected=selected,
                     spec_id=spec_id if spec_id is not None else merge.get('spec_id'))
        reader = CommitReader(repo, commit) if any(s not in merge['slots'] for s in selected) else None
        try:
            for suite in selected:
                if suite in merge['slots']:
                    continue  # this merge's suite already has its one slot
                inputs = catalog.input_identity(suite, reader.read)['inputs_sha256']
                sid = slot_id(commit, suite, inputs)
                merge['slots'][suite] = sid
                if ledger.slot(sid) is not None:
                    continue
                slot = {'schema_version': SCHEMA_VERSION, 'slot_id': sid, 'commit': commit, 'suite': suite,
                        'inputs_sha256': inputs, 'request_key': request_key(commit, suite, inputs),
                        'tests': list(catalog.suites[suite].test_modules), 'status': 'none', 'jobs': 0,
                        'job': None, 'reason': None, 'detail': '', 'credit': None, 'credited_commit': None,
                        'created_at': at, 'updated_at': at, 'history': []}
                _event(slot, at, 'selected')
                ledger.put_slot(slot)  # the intent is durable before the queue sees the request
                _try_submit(repo, slot, ledger, client, kit_dir, at)
                ledger.put_slot(slot)
        finally:
            if reader is not None:
                reader.close()
        ledger.put_merge(merge)
    return merge_status(ledger, commit)


def set_mac(ledger: Ledger, commit: str, *, done: bool, passed: bool) -> None:
    with ledger.locked():
        merge = ledger.merge(commit)
        if merge is None:
            raise ValueError('unknown merge')
        merge['mac'] = {'done': done, 'pass': passed, 'source': 'explicit'}
        ledger.put_merge(merge)


def _settle(repo, slot, ledger, client, at):
    """Poll one job; once terminal, fetch its outcome and record or expire the slot."""
    request = slot['request']
    try:
        row = client.status(slot['job'])
    except DispatchBlocked as blocked:
        if at > slot['dispatched_at'] + request['timeout_s'] + RESULT_GRACE_S:
            _expire(slot, blocked.reason, at, blocked.detail)
        return
    if row['status'] not in QUEUE_TERMINAL:
        if row['status'] == 'running' and slot['status'] == 'dispatched':
            slot['status'] = 'running'
            _event(slot, at, 'running')
        if at > slot['dispatched_at'] + request['timeout_s'] + RESULT_GRACE_S:
            _expire(slot, QUEUE_TIMEOUT, at, 'no terminal state by the deadline')
        return
    # A fresh fetch directory per attempt: a crash during a fetch leaves an orphan
    # directory that a later attempt never collides with.
    ledger.job_dir(slot['slot_id']).mkdir(parents=True, exist_ok=True, mode=0o700)
    attempt = Path(tempfile.mkdtemp(prefix='fetch-', dir=ledger.job_dir(slot['slot_id'])))
    slot['fetches'] = slot.get('fetches', 0) + 1
    outcome = client.wait(slot['job'], attempt / 'outputs', attempt / 'outcome.json')
    if outcome.get('kind') == 'unavailable' and at <= slot['dispatched_at'] + request['timeout_s'] + RESULT_GRACE_S:
        _event(slot, at, 'fetch_unavailable')  # 75: the same job may be fetched again later
        return
    slot.update(status='returned', outcome=outcome)
    _event(slot, at, 'returned', kind=outcome.get('kind'))
    ledger.put_slot(slot)
    credit_outcome, reason = queue_outcome(outcome, slot['job'])
    if credit_outcome is None:
        _expire(slot, reason, at)
        return
    try:
        receipt = json.loads((attempt / 'outputs' / 'results' / 'receipt.json').read_text())
    except (OSError, ValueError):
        receipt = None
    others = [m['commit'] for m in ledger.merges() if m['commit'] != slot['commit']]
    identity, why = classify_result(request, receipt, job=slot['job'], other_commits=others)
    head = _git(repo, 'rev-parse', 'HEAD').strip()
    status, credited, credit = record(slot['commit'], head, identity, credit_outcome)
    if status == 'expired':
        _expire(slot, why, at)
        return
    slot.update(status=status, credit=credit, credited_commit=credited, reason=None, detail='')
    _event(slot, at, 'recorded', credit=credit)


def reconcile(repo: Path, *, ledger: Ledger | None = None, client: QueueClient | None = None,
              kit_dir: Path | None = None, now: float | None = None) -> list[dict]:
    """Advance every unsettled slot. Run by each post-merge hook, the CLI and after a restart."""
    repo = Path(repo).resolve()
    ledger = ledger or Ledger(ledger_root(repo))
    kit_dir = Path(kit_dir) if kit_dir is not None else ledger.root / 'kit'
    client = client or QueueClient()
    at = _now(now)
    changed = []
    with ledger.locked():
        for slot in ledger.slots():
            if slot['status'] in TERMINAL:
                continue
            before = (slot['status'], slot['jobs'], slot.get('job'))
            try:
                if slot.get('job'):
                    # A restarted coordinator recovers the accepted job by its frozen key.
                    slot['status'], slot['jobs'] = dispatch(slot['status'], slot['jobs'], True, restart=True)
                    _settle(repo, slot, ledger, client, at)
                elif at > slot['created_at'] + DISPATCH_DEADLINE_S:
                    _expire(slot, slot.get('reason') or QUEUE_UNAVAILABLE, at, slot.get('detail', ''))
                else:
                    _try_submit(repo, slot, ledger, client, kit_dir, at)
            except Exception as error:  # one slot's failure never stops the others
                detail = type(error).__name__ + ': ' + str(error)[:300]
                slot.update(status=before[0] if before[0] != 'returned' else 'running', reason=RECONCILE_ERROR,
                            detail=detail)
                _event(slot, at, 'reconcile_error', detail=detail)
                if at > _deadline(slot):
                    _expire(slot, RECONCILE_ERROR, at, detail)
            ledger.put_slot(slot)
            if (slot['status'], slot['jobs'], slot.get('job')) != before:
                changed.append({'suite': slot['suite'], 'commit': slot['commit'], 'status': slot['status'],
                                'reason': slot.get('reason')})
            if slot['status'] in TERMINAL:
                shutil.rmtree(ledger.job_dir(slot['slot_id']) / 'source', ignore_errors=True)
    return changed


def merge_status(ledger: Ledger, commit: str) -> dict:
    """R3: the merge verdict with each selected Linux suite's state; pending is never complete."""
    merge = ledger.merge(commit)
    if merge is None:
        raise ValueError('unknown merge')
    linux, slots = {}, {}
    for suite in merge['selected']:
        sid = merge['slots'].get(suite)
        slot = ledger.slot(sid) if sid else None
        status = slot['status'] if slot else 'none'
        credit = slot['credit'] if slot else None
        slots[suite] = (status, credit)
        linux[suite] = {'status': status, 'pending': status not in TERMINAL, 'credit': credit,
                        'reason': slot.get('reason') if slot else None, 'job': slot.get('job') if slot else None}
    value = verdict(merge['mac']['done'], merge['mac']['pass'], slots)
    if merge.get('selection_error') and value == 'passed':
        value = 'incomplete'
    return {'commit': commit, 'spec_id': merge.get('spec_id'), 'mac': merge['mac'], 'linux': linux,
            'pending': sorted(s for s, row in linux.items() if row['pending']), 'verdict': value,
            'selection_error': merge.get('selection_error')}


def after_accepted_merge(repo_root, decision, handle, *, client: QueueClient | None = None,
                         now: float | None = None) -> dict | None:
    """IntegrationBroker hook for one accepted decision. The merge already happened:
    a failure here is recorded against the merge and never alters integration."""
    repo = Path(repo_root).resolve()
    commit = getattr(decision, 'main_after', '')
    spec = getattr(handle, 'canonical_spec_path', None)
    if not commit or spec is None or not Path(spec).resolve().is_relative_to(repo):
        return None  # no project authority inside this repository to select from
    try:
        from project_spec_rules import config_relative_for_spec
        config_rel = config_relative_for_spec(Path(spec).resolve().relative_to(repo).as_posix())
        mac, source = mac_result(decision)
        result = dispatch_merge(repo, commit, before=getattr(decision, 'main_before', None) or None,
                                config_rel=config_rel, client=client, mac=mac, mac_source=source,
                                spec_id=getattr(handle, 'spec_id', None), now=now)
        if result is not None:
            reconcile(repo, client=client, now=now)
            result = merge_status(Ledger(ledger_root(repo)), result['commit'])
        return result
    except Exception as error:  # the merge has landed: record, never raise into integration
        record_hook_error(repo, commit, getattr(handle, 'spec_id', None), error, now=now)
        return None


def mac_result(decision) -> tuple[tuple[bool, bool], str]:
    """The Mac post-merge result of an accepted decision, and where it came from.

    A decision carrying an explicit fresh-main record ('fresh_main': {'ok': bool}) is used
    as is. Otherwise the serialized queue accepts a candidate only after its fresh-main
    validation passed, so the result is recorded as assumed from that acceptance."""
    fresh = getattr(decision, 'fresh_main', None)
    if isinstance(fresh, dict) and type(fresh.get('ok')) is bool:
        return (True, fresh['ok']), 'fresh_main'
    return (True, getattr(decision, 'outcome', None) == 'accepted'), 'assumed_from_acceptance'


def record_hook_error(repo, commit, spec_id, error, *, now=None) -> None:
    """Record a post-merge dispatch failure on its merge; the merge can then never read 'passed'."""
    detail = type(error).__name__ + ': ' + str(error)[:300]
    reason = SELECTION_UNAVAILABLE if isinstance(error, (OSError, ValueError, KeyError, subprocess.SubprocessError)) \
        else DISPATCH_ERROR
    try:
        ledger = Ledger(ledger_root(Path(repo)))
        with ledger.locked():
            merge = ledger.merge(commit) or {'schema_version': SCHEMA_VERSION, 'commit': commit,
                                             'created_at': _now(now), 'slots': {}, 'selected': [],
                                             'mac': {'done': True, 'pass': True,
                                                     'source': 'assumed_from_acceptance'}}
            merge.update(spec_id=spec_id, selection_error={'reason': reason, 'detail': detail})
            ledger.put_merge(merge)
    except Exception as failure:  # the ledger itself is unusable: say so, never raise
        print('platform dispatch: ' + reason + ' for ' + str(commit) + ': ' + detail
              + ' (not recorded: ' + type(failure).__name__ + ')', file=sys.stderr)


# --- CLI -------------------------------------------------------------------------------------

def _config_for(repo: Path, commit: str, explicit: str | None) -> str:
    if explicit:
        return explicit
    for candidate in ('canonical/config.yaml', '.nightshift/config.yaml', 'config.yaml'):
        try:
            if catalog_at(repo, commit, candidate) is not None:
                return candidate
        except (ValueError, CatalogError):
            continue
    raise SystemExit('no configuration at ' + commit + ' declares a domain catalog')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='python3 -m nightshift_verification.platform_dispatch',
                                     description=__doc__.split('\n\n')[0])
    parser.add_argument('--repo', default='.')
    parser.add_argument('--client', default=None, help='tla-queue client (default: from PATH)')
    parser.add_argument('--kit', default=None, help='job kit directory (default: <ledger>/kit)')
    sub = parser.add_subparsers(dest='op', required=True)
    p = sub.add_parser('dispatch', help='dispatch the selected Linux suites of one merge commit')
    p.add_argument('--commit', required=True)
    p.add_argument('--before', default=None, help='the merge base side (default: first parent)')
    p.add_argument('--config', default=None, help='repository-relative configuration declaring the catalog')
    p.add_argument('--mac', choices=('pending', 'passed', 'failed'), default=None,
                   help='record the Mac post-merge result (default: keep the recorded one, pending if new)')
    p.add_argument('--spec-id', default=None)
    p = sub.add_parser('mac', help='record the Mac post-merge result of one merge')
    p.add_argument('--commit', required=True)
    p.add_argument('--result', choices=('passed', 'failed'), required=True)
    sub.add_parser('reconcile', help='poll, record or expire every unsettled slot')
    p = sub.add_parser('status', help='JSON merge verdicts with their Linux suites')
    p.add_argument('--commit', default=None)
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    ledger = Ledger(ledger_root(repo))
    client = QueueClient(args.client)
    kit = Path(args.kit) if args.kit else None
    if args.op == 'dispatch':
        commit = _git(repo, 'rev-parse', '--verify', args.commit + '^{commit}').strip()
        mac = {'pending': (False, False), 'passed': (True, True), 'failed': (True, False), None: None}[args.mac]
        result = dispatch_merge(repo, commit, before=args.before, config_rel=_config_for(repo, commit, args.config),
                                ledger=ledger, client=client, kit_dir=kit, mac=mac, spec_id=args.spec_id)
        print(json.dumps(result, indent=1, sort_keys=True))
        return 0
    if args.op == 'mac':
        commit = _git(repo, 'rev-parse', '--verify', args.commit + '^{commit}').strip()
        set_mac(ledger, commit, done=True, passed=args.result == 'passed')
        print(json.dumps(merge_status(ledger, commit), indent=1, sort_keys=True))
        return 0
    if args.op == 'reconcile':
        print(json.dumps(reconcile(repo, ledger=ledger, client=client, kit_dir=kit), indent=1, sort_keys=True))
        return 0
    commits = ([_git(repo, 'rev-parse', '--verify', args.commit + '^{commit}').strip()] if args.commit
               else [m['commit'] for m in ledger.merges()])
    print(json.dumps([merge_status(ledger, c) for c in commits], indent=1, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
