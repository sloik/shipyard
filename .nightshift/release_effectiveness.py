"""Private observation provider; no qualification, completion or release authority.

Consumers supply a descriptor accepted by experiment_protocol and immutable
identities from their actual producer. Output observation delegates to the existing strict qualification reader; it
never grants workflow approval, installs an experiment, or infers efficacy.
Capture failures are bounded receipts, independent of the observed outcome.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import uuid

from experiment_protocol import EVENT_OUTCOMES, event_outcome_allowed, build_event, validate_descriptor
from experiment_evidence import _events, append_event
from observability_store import (
    ObservabilityStoreError, capture_checkpoint, capture_context, capture_lock,
    read_artifacts, read_capture_gaps, read_capture_seals, seal_to_outbox,
    write_or_outbox,
)
from observability_store import (
    PRIVATE_DROPBOX, StoreContext, _atomic_create, _canonical, _capture_dirs, _capture_file,
    _capture_outbox, _git, _validated_root, fingerprint, load_observability_sink, write_artifact,
)

STAGES = frozenset({'qualification', 'completion', 'preflight', 'preparation', 'probe',
    'suite', 'rollout', 'interrupted', 'unknown', 'current_fleet', 'migration', 'apply',
    'smoke', 'commit', 'verification', 'skill_delivery', 'handoff'})
REASONS = frozenset({'accepted', 'policy_refusal', 'source_drift', 'preparation_failed',
    'probe_failed', 'suite_failed', 'fleet_failed', 'interrupted', 'unknown',
    'current_fleet_refusal', 'migration_failed', 'apply_failed', 'smoke_failed',
    'commit_failed', 'verification_failed', 'skill_delivery_failed', 'handoff_failed'})
EVENTS = frozenset({'release_qualification.started', 'release_qualification.finished',
    'release_completion.checked', 'release_attempt.started', 'release_attempt.qualified',
    'release_attempt.finished', 'release_diagnostic.disposition'})
PAYLOAD_SCHEMA = {'stage': 'identifier', 'reason_code': 'identifier', 'qualified': 'boolean',
    'attempt_number': 'nonnegative_integer', 'first_attempt': 'boolean',
    'proof_present': 'boolean', 'capture_complete': 'boolean', 'disposition': 'identifier'}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
        ensure_ascii=True).encode()).hexdigest()


def _sha(value):
    if not isinstance(value, str) or re.fullmatch(r'[0-9a-f]{64}', value) is None:
        raise ValueError('immutable digest required')
    return value


@dataclass(frozen=True)
class SourceIdentity:
    """Caller-bound facts, never an admission receipt or an approval decision."""
    source_digest: str
    manifest_digest: str
    release_fingerprint: str
    intent_digest: str
    proof_digest: str | None = None

    def __post_init__(self):
        for value in (self.source_digest, self.manifest_digest,
                      self.release_fingerprint, self.intent_digest):
            _sha(value)
        if self.proof_digest is not None:
            _sha(self.proof_digest)


def release_intent(project_id, version, target_digests):
    """Stable across source repairs/requalification; membership is order independent."""
    uuid.UUID(project_id)
    if not isinstance(version, str) or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version):
        raise ValueError('bounded release version required')
    targets = sorted({_sha(value) for value in target_digests})
    if not targets or len(targets) > 4096:
        raise ValueError('bounded target inventory required')
    return digest([project_id, version, targets])


def checkpoint_for(events):
    attempts = Counter()
    for event in events:
        if event['event_name'] == 'release_attempt.started':
            key = event['source_class'] + ':' + event['correlations']['subject_digest']
            # The highest recorded number, never fewer than the stored starts: a lost attempt (a persisted
            # post-enrollment gap marker) shifts later numbers without a stored start of its own.
            attempts[key] = max(attempts[key] + 1, event['payload']['attempt_number'])
    return {'sequence': events[-1]['sequence'] if events else 0,
            'event_hash': events[-1]['event_hash'] if events else None,
            'attempts': dict(attempts), 'seal_digest': None,
            'operations': sorted({e['operation_id'] for e in events})}


POST_GAP_REASONS = frozenset({'capture_unavailable', 'capture_refused', 'mapping_unavailable'})
_POST_GAP_KEYS = frozenset({'schema_version', 'common_fingerprint', 'gap_id', 'reason', 'coverage_key',
                            'operation_digest', 'source_class', 'release_fingerprint'})


def _common_fingerprint(repo):
    common = Path(_git(repo, 'rev-parse', '--git-common-dir'))
    return fingerprint((common if common.is_absolute() else repo / common).resolve())


def _check_post_gap(core, common):
    """Closed shape of a post-enrollment capture gap marker; anything else refuses."""
    try:
        key = core['coverage_key']
        if (set(core) != _POST_GAP_KEYS or core['schema_version'] != 1 or core['common_fingerprint'] != common
                or core['reason'] not in POST_GAP_REASONS or str(uuid.UUID(core['gap_id'])) != core['gap_id']
                or core['source_class'] not in (None, 'passive', 'controlled')
                or any(v is not None and (not isinstance(v, str) or re.fullmatch(r'[0-9a-f]{64}', v) is None)
                       for v in (key, core['operation_digest'], core['release_fingerprint']))):
            raise ValueError('shape')
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ObservabilityStoreError('post-enrollment gap marker is invalid') from exc
    return core


def persist_post_enrollment_gap(config, repo, reason, *, operation=None, coverage_key=None,
                                operation_digest=None, source_class=None, release_fingerprint=None):
    """Best-effort durable marker that a capture was lost after enrollment.

    Writes only into an ALREADY enrolled private store (the repository family's registry; any checkout of it,
    enrolled or not) and/or enrolled outbox, whichever is reachable; never enrolls, never raises, grants no authority.
    Returns whether at least one durable marker exists.
    """
    stored = False
    try:
        repo, config = Path(repo).resolve(), Path(config)
        if config.is_symlink() or not config.is_file() or load_observability_sink(config) != PRIVATE_DROPBOX:
            return False
        common = _common_fingerprint(repo)
        seed = uuid.UUID(operation) if operation else uuid.uuid4()
        core = {'schema_version': 1, 'common_fingerprint': common,
                'gap_id': str(uuid.uuid5(seed, 'capture_gap:' + reason)), 'reason': reason,
                'coverage_key': coverage_key, 'operation_digest': operation_digest, 'source_class': source_class,
                'release_fingerprint': release_fingerprint}
        _check_post_gap(core, common)
    except Exception:
        return False
    now = datetime.now(UTC).isoformat()
    try:
        root = Path(os.environ['NIGHTSHIFT_DROPBOX_ROOT'])
        if root.is_symlink():
            raise ObservabilityStoreError('root is symlinked')
        _validated_root(repo, root)
        registry = root / 'nightshift-observability' / 'registry' / (common + '.json')
        if registry.is_symlink() or not registry.is_file():
            raise ObservabilityStoreError('no enrolled private store')
        body = json.loads(registry.read_text())
        project = str(uuid.UUID(body['project_id']))
        if body != {'schema_version': 1, 'project_id': project, 'common_fingerprint': common}:
            raise ObservabilityStoreError('private registry is not this repository family\'s')
        # The project (repository family) is what is enrolled, not this checkout: a linked worktree that has not
        # itself captured online still loses attempts into the same project. write_artifact stores one marker and
        # enrolls nothing (no origin, location or registry record), so the family's enrollment is unchanged.
        context = StoreContext(root.resolve(), repo, project, common, fingerprint(repo))
        write_artifact(context, kind='run_manifest', artifact_id=core['gap_id'], run_sequence=0,
                       producer='release_coordinator', payload={'capture_gap': core, 'observed_at': now})
        stored = True
    except Exception:
        pass
    try:
        outbox, common_out = _capture_outbox(repo)
        parent = outbox / 'checkpoints' / common_out
        if not (parent / 'enrollment.json').is_file():
            raise ObservabilityStoreError('no enrolled outbox')
        _capture_dirs((outbox, outbox / 'checkpoints', parent))
        folder = parent / 'post-enrollment-gaps'
        _capture_dirs((folder,), create=True)
        body = {**core, 'observed_at': now}
        _atomic_create(folder / (core['gap_id'] + '.json'),
                       _canonical({'body': body, 'sha256': hashlib.sha256(_canonical(body)).hexdigest()}))
        stored = True
    except Exception:
        pass
    return stored


def read_post_enrollment_gaps(context, *, online=True, release_fingerprint=None, intent=None):
    """Union (by gap id) of post-enrollment markers in the enrolled outbox and the private store.

    A marker bound to another project or repository family is ignored. With `release_fingerprint` a marker of
    another release is ignored (the summary's population is the release, whatever its install set or intent);
    with `intent` only markers keyed by that release intent are kept (attempt numbering is per intent). A marker
    whose capture could not name its release or intent always counts.
    """
    found = {}
    wanted = lambda core: (release_fingerprint is None or core['release_fingerprint'] in (None, release_fingerprint)) and (
        intent is None or core['coverage_key'] in (None, intent))
    outbox, common = _capture_outbox(context.repo)
    folder = outbox / 'checkpoints' / common / 'post-enrollment-gaps'
    if folder.exists() or folder.is_symlink():
        _capture_dirs((outbox, outbox / 'checkpoints', folder.parent, folder))
        with os.scandir(folder) as entries:
            paths = sorted(Path(e.path) for e in entries)
        if len(paths) > 4096:
            raise ObservabilityStoreError('post-enrollment gap inventory is oversized')
        for path in paths:
            body = dict(_capture_file(path))
            when = body.pop('observed_at', None)
            if body.get('common_fingerprint') != common:
                continue  # another repository family's marker is not this store's
            try:
                datetime.fromisoformat(when)
            except (TypeError, ValueError) as exc:
                raise ObservabilityStoreError('post-enrollment gap marker is invalid') from exc
            core = _check_post_gap(body, common)
            if path.name != core['gap_id'] + '.json':
                raise ObservabilityStoreError('post-enrollment gap marker is invalid')
            if wanted(core):
                found[core['gap_id']] = core
    if online:
        for row in read_artifacts(context, kind='run_manifest'):
            if 'capture_gap' in row['payload']:
                if row['payload'].get('project_id') != context.project_id:
                    continue  # bound to another project
                core = _check_post_gap(row['payload']['capture_gap'], context.common_fingerprint)
                if row['artifact_id'] != core['gap_id']:
                    raise ObservabilityStoreError('post-enrollment gap marker is invalid')
                if wanted(core):
                    found[core['gap_id']] = core
    return [found[k] for k in sorted(found)]


def capture_inventory(context, descriptor):
    """Read original objects and verified seals, deduplicating delivery only.

    Original immutable evidence stays in its existing store/outbox. Pending seals
    are visible, never imported here. Corrupt or divergent originals refuse.
    """
    events = read_artifacts(context, kind='experiment_event')
    manifests = read_artifacts(context, kind='run_manifest')
    indexed = {(row['kind'], row['artifact_id']): row for row in [*events, *manifests]}
    pending = 0
    for seal in read_capture_seals(context):
        payload = seal['payload']
        if seal['kind'] == 'experiment_event':
            if payload.get('experiment_event', {}).get('experiment_id') != descriptor['experiment_id']:
                continue
        elif seal['kind'] != 'run_manifest' or 'release_diagnostic' not in payload:
            continue
        old = indexed.get((seal['kind'], seal['artifact_id']))
        if old:
            clean = lambda body: {k: v for k, v in body.items() if k != 'created_at'}
            if clean(old['payload']) != clean(payload):
                raise ObservabilityStoreError('sealed delivery conflicts with original')
            continue
        pending += 1
        indexed[(seal['kind'], seal['artifact_id'])] = seal
        (events if seal['kind'] == 'experiment_event' else manifests).append(seal)
    checked = _events(events, descriptor)
    diagnostics = {}
    for row in manifests:
        body = row['payload']
        if 'release_diagnostic' in body:
            key = body.get('diagnostic_digest')
            if key != digest(body['release_diagnostic']):
                raise ObservabilityStoreError('private diagnostic digest mismatch')
            diagnostics[key] = body['release_diagnostic']
    return checked, pending, diagnostics


def _checked_checkpoint(context, descriptor, events=None):
    state = capture_checkpoint(context, descriptor['experiment_id'])
    seals = read_capture_seals(context)
    if state['seal_digest'] is not None and not any(
            s['_seal_digest'] == state['seal_digest'] for s in seals):
        raise ObservabilityStoreError('known capture seal is missing')
    if events is not None:
        length = state['sequence']
        expected = checkpoint_for(events[:length])
        if len(events) < length or any(state[k] != expected[k]
                for k in ('sequence', 'event_hash', 'attempts', 'operations')):
            raise ObservabilityStoreError('known capture history is missing or divergent')
    return state


def _store_fault(exc):
    """Only a store/transport fault is a lost observation; a caller's refused input is not persisted as a gap."""
    return isinstance(exc, (OSError, ObservabilityStoreError))


class Capture:
    """One immutable producer operation; each retry has a distinct attempt UUID.

    Reusing the UUID means delivery retry of the same operation, not a new run.
    Source population is explicit and never inferred from environment switches.
    Constructor/emit failures produce gaps, never workflow decisions.
    """
    def __init__(self, *, config, repo, descriptor, identity, boundary,
                 attempt_id=None, source_class='passive'):
        self.repo = Path(repo).resolve()
        self._config = config
        self.receipts = []
        self.context = None
        self._emitted = {}
        self.identity = identity
        self.qualified = False
        self.started_at = datetime.now(UTC)  # observation start, never a proof input
        try:
            if not isinstance(identity, SourceIdentity):
                raise ValueError('source identity required')
            if boundary not in {'qualification', 'completion', 'attempt'} or source_class not in {'passive', 'controlled'}:
                raise ValueError('uncontrolled operation')
            self.boundary, self.source_class = boundary, source_class
            self.operation = str(uuid.UUID(attempt_id)) if attempt_id else str(uuid.uuid4())
            self.descriptor = validate_descriptor(descriptor)
            if any(self.descriptor['event_schemas'].get(name) != PAYLOAD_SCHEMA for name in EVENTS):
                raise ValueError('provider event schema mismatch')
            self.correlations = {'subject_digest': identity.intent_digest,
                'inventory_digest': identity.source_digest, 'package_digest': identity.manifest_digest,
                'run_digest': digest(self.operation)}
            if identity.proof_digest:
                self.correlations['admission_digest'] = identity.proof_digest
            config = Path(config)
            if not config.is_file() or config.is_symlink():
                raise ValueError('invalid private observation config')
            with capture_lock(self.repo, self.descriptor['experiment_id']):
                context, online, created = capture_context(config, self.repo,
                    coverage_key=identity.intent_digest)
                self.context = context
                if online:
                    events, _, _ = capture_inventory(context, self.descriptor)
                    if not created:
                        _checked_checkpoint(context, self.descriptor, events)
                    capture_checkpoint(context, self.descriptor['experiment_id'], checkpoint_for(events))
                else:
                    known = _checked_checkpoint(context, self.descriptor)
                    if attempt_id and self.operation in known['operations']:
                        # Restarting a known operation while its original stream is unreachable: its first
                        # emission is refused (offline original operation), so the loss is persisted now,
                        # before any emission, and never by the refused emission itself.
                        self._gap('capture_unavailable', persist=True)
                if read_capture_gaps(context) or read_post_enrollment_gaps(
                        context, online=online, release_fingerprint=identity.release_fingerprint):
                    self._gap('unknown_prior_capture', persist=False)
            self.attempt_number = 0
        except Exception as exc:
            self.context = None
            self._gap('capture_unavailable', persist=_store_fault(exc))

    def _gap(self, reason, persist=False):
        self.receipts.append({'status': reason, 'sample_state': 'instrumentation_gap'})
        if persist:
            identity = getattr(self, 'identity', None)
            persist_post_enrollment_gap(getattr(self, '_config', None), self.repo, reason,
                operation=getattr(self, 'operation', None),
                coverage_key=identity.intent_digest if isinstance(identity, SourceIdentity) else None,
                release_fingerprint=identity.release_fingerprint if isinstance(identity, SourceIdentity) else None,
                operation_digest=digest(self.operation) if getattr(self, 'operation', None) else None,
                source_class=getattr(self, 'source_class', None))
        try:
            print('[nightshift effectiveness] instrumentation_gap: ' + reason, file=sys.stderr)
        except Exception:
            pass

    def emit(self, name, outcome, *, stage, reason='accepted', qualified=False,
             diagnostic=None, disposition='not_applicable', output_record=None):
        """Capture actual caller facts, returning transport status or an explicit gap.

        No path/log/command/environment diagnostic is accepted. Qualified is an
        observation supplied by the real authority, never a decision by telemetry.
        """
        if self.context is None:
            return {'status': 'instrumentation_gap'}
        try:
            names = {'qualification': {'release_qualification.started', 'release_qualification.finished'},
                'completion': {'release_completion.checked'},
                'attempt': {n for n in EVENTS if n.startswith('release_attempt.') or n == 'release_diagnostic.disposition'}}
            if not event_outcome_allowed(name, outcome, qualified=qualified) or name not in names[self.boundary] or stage not in STAGES or reason not in REASONS:
                raise ValueError('uncontrolled category')
            if type(qualified) is not bool or disposition not in {'not_applicable', 'investigate', 'remediation_linked', 'accepted_risk'}:
                raise ValueError('uncontrolled diagnostic')
            output_scope = (self.boundary == 'qualification' and name == 'release_qualification.finished'
                and outcome == 'succeeded' and qualified is True)
            declared_output = isinstance(diagnostic,dict) and 'output_record_digest' in diagnostic
            if (declared_output or output_record is not None) and not output_scope:
                raise ValueError('output proof belongs only to successful qualification')
            if output_record is not None and not declared_output:
                raise ValueError('native output requires its explicit diagnostic digest')
            if declared_output: _sha(diagnostic['output_record_digest'])
            if qualified and self.identity.proof_digest is None and not declared_output:
                raise ValueError('qualified observation requires original proof or validated native output')
            terminal = name.endswith('.finished') or name in {
                'release_completion.checked', 'release_attempt.qualified', 'release_diagnostic.disposition'}
            if terminal and diagnostic is None:
                diagnostic = {}
            if disposition in {'remediation_linked', 'accepted_risk'} and (
                    not isinstance(diagnostic, dict) or 'followup_digest' not in diagnostic):
                raise ValueError('immutable follow-up identity required')
            # Same operation/name is immutable, even if the caller supplies a
            # later conflicting result. Original outcome cannot be overwritten.
            request = digest([name, outcome, stage, reason, qualified, diagnostic, disposition])
            if name in self._emitted:
                prior, receipt = self._emitted[name]
                if prior != request:
                    raise ValueError('operation event changed')
                return dict(receipt, status='idempotent')
            with capture_lock(self.repo, self.descriptor['experiment_id']):
                try:
                    events, pending, _ = capture_inventory(self.context, self.descriptor)
                    _checked_checkpoint(self.context, self.descriptor, events)
                    state = checkpoint_for(events)
                    online = True
                except (OSError, ObservabilityStoreError):
                    if self.context.root.exists():
                        raise
                    state = _checked_checkpoint(self.context, self.descriptor)
                    events, online, pending = [], False, True
                    if self.operation in state['operations'] and not self._emitted:
                        raise ValueError('offline original operation requires original stream')
                same = [e for e in events if e['operation_id'] == self.operation]
                # Existing exact observations are immutable delivery retries,
                # not new qualification. Only FIRST output publication validates
                # the genuine newly produced record; it grants no workflow result.
                if declared_output and not any(e['event_name'] == name for e in same):
                    actual_output = _native_qualification_output(self.repo,output_record,self.identity,self.started_at)
                    if actual_output != diagnostic['output_record_digest']:
                        raise ValueError('qualification output digest mismatch')
                for prior in same:
                    if any(prior['correlations'].get(k) != v for k,v in self.correlations.items()) or prior['source_class'] != self.source_class:
                        raise ValueError('attempt identity rebound')
                started = next((e for e in same if e['event_name'] == 'release_attempt.started'), None)
                key = self.source_class + ':' + self.identity.intent_digest
                ongoing = 'release_attempt.started' in self._emitted
                lost = 0
                if not started and not ongoing:
                    # Attempts lost after enrollment (a persisted marker whose operation never stored any
                    # event) are earlier attempts of this intent: this one cannot be attempt 1 again.
                    known = {e['correlations'].get('run_digest') for e in events} | {digest(op) for op in state['operations']}
                    lost = len({m['operation_digest'] for m in read_post_enrollment_gaps(
                        self.context, online=online, intent=self.identity.intent_digest)
                        if m['operation_digest'] not in (None, self.correlations['run_digest'])
                        and m['operation_digest'] not in known and m['source_class'] in (None, self.source_class)})
                number = (started['payload']['attempt_number'] if started else
                    self.attempt_number if ongoing else state['attempts'].get(key, 0) + 1 + lost)
                if name != 'release_attempt.started' and self.boundary == 'attempt' and not (started or ongoing):
                    raise ValueError('release start observation required')
                correlations = dict(self.correlations)
                if diagnostic is not None:
                    allowed = {'native_exit_code', 'suite_runs', 'native_record_digest', 'preparation_digest', 'followup_digest', 'output_record_digest'}
                    if not isinstance(diagnostic, dict) or set(diagnostic) - allowed:
                        raise ValueError('private diagnostic has unknown fields')
                    for k,v in diagnostic.items():
                        if k in {'native_exit_code', 'suite_runs'}:
                            if type(v) is not int or abs(v) > 2**31 or (k == 'suite_runs' and v < 0):
                                raise ValueError('invalid diagnostic number')
                        else:
                            _sha(v)
                    body = {'stage': stage, 'reason_code': reason, 'disposition': disposition,
                        'source_digest': self.identity.source_digest, 'manifest_digest': self.identity.manifest_digest,
                        'proof_digest': self.identity.proof_digest, 'attempt_digest': correlations['run_digest'], **diagnostic}
                    correlations['state_digest'] = digest(body)
                    write_or_outbox(self.context, kind='run_manifest',
                        artifact_id=str(uuid.uuid5(uuid.UUID(self.operation), name + ':diagnostic')),
                        run_sequence=0, producer='release_coordinator',
                        payload={'release_diagnostic': body, 'diagnostic_digest': digest(body)})
                payload = {'stage': stage, 'reason_code': reason, 'qualified': qualified,
                    'attempt_number': number, 'first_attempt': number == 1,
                    'proof_present': self.identity.proof_digest is not None or declared_output,
                    'capture_complete': not any(r.get('sample_state') == 'instrumentation_gap' for r in self.receipts),
                    'disposition': disposition}
                event = build_event(self.descriptor,
                    event_id=str(uuid.uuid5(uuid.UUID(self.operation), name)),
                    project_id=self.context.project_id, sequence=state['sequence']+1,
                    previous_event_hash=state['event_hash'], operation_id=self.operation,
                    event_name=name, producer='release_coordinator',
                    release_fingerprint=self.identity.release_fingerprint, source_class=self.source_class,
                    occurred_at=datetime.now(UTC).isoformat(),
                    idempotency_key=digest([self.operation, name]), correlations=correlations,
                    outcome=outcome, payload=payload)
                # A resumed delivery retains original timestamp and sequence.
                prior = next((e for e in same if e['event_name'] == name), None)
                if prior:
                    for field in ('correlations', 'outcome', 'payload', 'release_fingerprint'):
                        if prior[field] != event[field]:
                            raise ValueError('original event differs')
                    receipt = {'status': 'idempotent', 'event_hash': prior['event_hash']}
                else:
                    if online and not pending:
                        receipt = append_event(self.context, self.descriptor, event)
                    else:
                        receipt = seal_to_outbox(self.context, {'kind': 'experiment_event',
                            'artifact_id': event['event_id'], 'payload': {'project_id': self.context.project_id,
                            'run_sequence': event['sequence'], 'producer': 'release_coordinator', 'experiment_event': event}})
                    state['sequence'], state['event_hash'] = event['sequence'], event['event_hash']
                    state['operations'] = sorted(set(state['operations']) | {self.operation})
                    state['seal_digest'] = receipt['content_hash'] if receipt.get('status') == 'awaiting_sync' else None
                    if name == 'release_attempt.started':
                        state['attempts'][key] = number
                    capture_checkpoint(self.context, self.descriptor['experiment_id'], state)
                self.attempt_number = number
                self._emitted[name] = request, receipt
                self.receipts.append({'event': name, **receipt})
                return receipt
        except Exception as exc:
            self._gap('capture_refused', persist=_store_fault(exc))
            return {'status': 'instrumentation_gap'}

    def observe(self, operation, *, success, failure):
        """Preserve the actual returned value or original exception unchanged.

        success/failure map the producer's actual result to emit keyword fields;
        mapping/transport failure cannot change that original result.
        """
        try:
            result = operation()
        except BaseException as exc:
            try:
                self.emit(**failure(exc))
            except BaseException:
                self._gap('mapping_unavailable')
            raise
        try:
            self.emit(**success(result))
        except BaseException:
            self._gap('mapping_unavailable')
        return result




def _native_qualification_output(repo, output_record, identity, not_before):
    """Observe a newly produced proof through the EXISTING strict authority.

    This returns an output artifact digest, never an approval or workflow result.
    Original input proof/correlations stay immutable, including explicit None.
    """
    if output_record is None: raise ValueError('new native output record required')
    canonical = Path(repo).resolve()/'canonical'
    path = Path(os.path.abspath(output_record))
    if not path.is_relative_to(canonical/'reports/_wip'):
        raise ValueError('native output outside owned capture source')
    for parent in (path,*path.parents):
        if parent == canonical: break
        if parent.is_symlink(): raise ValueError('native output is symlinked')
    raw = path.read_bytes(); record = json.loads(raw)
    if (record.get('phase') != 'qualification' or not isinstance(record.get('recorded_at'),str)
            or _summary_time(record['recorded_at']) < not_before):
        raise ValueError('native output must be newly produced by qualification')
    from nightshift_verification import completion_policy as authority
    decision = authority.evaluate_qualification(canonical)
    if not decision.get('reusable') or decision.get('record') != path.name:
        raise ValueError('existing native qualification authority refused output')
    manifest_raw = (canonical/'release-manifest.json').read_bytes()
    manifest = json.loads(manifest_raw)
    if (identity.source_digest != authority.qualification_source_digest(canonical)
            or identity.manifest_digest != hashlib.sha256(manifest_raw).hexdigest()
            or identity.release_fingerprint != manifest['fingerprint']):
        raise ValueError('native output source identity mismatch')
    if path.read_bytes() != raw: raise ValueError('native output changed while observed')
    return hashlib.sha256(raw).hexdigest()


SUMMARY_ANALYZER = 'release-effectiveness-summary-v1'


def _release_summary_contract(value):
    """Sole domain contract, invoked after generic descriptor validation."""
    hypothesis = value['hypotheses']
    if (type(value['schema_version']) is not int or value['analyzer'] != SUMMARY_ANALYZER or value['event_contract'] != 'release_observation.v1'
            or value['event_schemas'] != {name: PAYLOAD_SCHEMA for name in EVENTS}
            or len(hypothesis) != 1):
        raise ValueError('release effectiveness descriptor contract mismatch')
    claim = hypothesis[0]
    if (claim['denominator_event'] != 'release_attempt.started'
            or claim['numerator_event'] != 'release_attempt.finished'
            or claim['required_chain'] != ['release_attempt.started', 'release_attempt.qualified', 'release_attempt.finished']
            or set(claim['eligible_events']) != EVENTS
            or claim['deduplication_keys'] != ['subject_digest']
            or claim['evidence_class'] != 'passive' or claim['unit_of_analysis'] != 'release_intent'):
        raise ValueError('release effectiveness hypothesis mismatch')
    return value


def _summary_descriptor(descriptor):
    """Direct summary APIs also require this domain, not any generic analyzer."""
    return _release_summary_contract(validate_descriptor(descriptor))


def _summary_time(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _summary_diagnostic(event, diagnostics):
    """Validate linked private diagnosis; never export its raw dictionary."""
    key = event['correlations'].get('state_digest')
    body = diagnostics.get(key)
    required = {'stage','reason_code','disposition','source_digest','manifest_digest',
                'proof_digest','attempt_digest'}
    optional = {'native_exit_code','suite_runs','native_record_digest','preparation_digest','followup_digest','output_record_digest'}
    if (not isinstance(body, dict) or set(body) - required - optional
            or not required.issubset(body) or key != digest(body)):
        return None
    expected = {'stage':event['payload']['stage'], 'reason_code':event['payload']['reason_code'],
        'disposition':event['payload']['disposition'],
        'source_digest':event['correlations']['inventory_digest'],
        'manifest_digest':event['correlations']['package_digest'],
        'proof_digest':event['correlations'].get('admission_digest'),
        'attempt_digest':event['correlations']['run_digest']}
    if any(body[k] != v for k,v in expected.items()):
        return None
    for field in optional & set(body):
        value = body[field]
        if field in {'native_exit_code','suite_runs'}:
            if type(value) is not int or abs(value) > 2**31 or (field == 'suite_runs' and value < 0):
                return None
        elif not isinstance(value,str) or re.fullmatch(r'[0-9a-f]{64}',value) is None:
            return None
    if body['disposition'] in {'remediation_linked','accepted_risk'} and 'followup_digest' not in body:
        return None
    return body


def analyze_events(descriptor, events, *, diagnostics=None, now=None,
                   pending_deliveries=0, capture_gaps=0):
    """Deterministic privacy-safe summary; has no workflow or mutation authority.

    This event-only interface cannot establish complete private capture on its
    own. Missing linked diagnoses are explicit gaps. Use analyze_private for
    ordinary enrolled-store qualification, including checkpoint and seal checks.
    """
    from datetime import timedelta
    descriptor = _summary_descriptor(descriptor)
    if type(pending_deliveries) is not int or pending_deliveries < 0 or type(capture_gaps) is not int or capture_gaps < 0:
        raise ValueError('capture counts require nonnegative integers')
    checked = _events(({'payload':{'experiment_event':e}} for e in events),descriptor)
    diagnostics = {} if diagnostics is None else diagnostics
    if not isinstance(diagnostics,dict):
        raise ValueError('diagnostic inventory must be a mapping')
    current = now or datetime.now(UTC)
    if current.tzinfo is None: current = current.replace(tzinfo=UTC)
    observation = descriptor['observation']; beginning = _summary_time(observation['started_at'])
    deadline = beginning + timedelta(days=observation['maximum_window_days'])
    groups = {}; excluded = 0; gaps = capture_gaps
    for event in checked:
        if (event['producer'] != 'release_coordinator'
                or event['release_fingerprint'] != observation['start_release_fingerprint']
                or not beginning <= _summary_time(event['occurred_at']) <= min(current, deadline)):
            excluded += 1; continue
        key = (event['project_id'],event['source_class'],event['operation_id'])
        groups.setdefault(key,[]).append(event)
    populations = {}
    for population in ('passive','controlled'):
        rows = []; refusals = Counter(); checks = Counter(); boundary_pending = Counter()
        for (project,population_key,operation), records in sorted(groups.items()):
            if population_key != population: continue
            first = records[0]; by_name = {e['event_name']:e for e in records}
            identity_keys = ('subject_digest','inventory_digest','package_digest','run_digest','admission_digest')
            if len(by_name) != len(records): raise ValueError('operation contains duplicate event names')
            identity = {k:first['correlations'].get(k) for k in identity_keys}
            if any(k not in first['correlations'] for k in identity_keys[:-1]):
                raise ValueError('operation lacks immutable identity')
            if identity['run_digest'] != digest(operation): raise ValueError('operation digest mismatch')
            if any(any(e['correlations'].get(k) != identity[k] for k in identity_keys) for e in records):
                raise ValueError('operation identity rebound')
            for e in records:
                p = e['payload']
                diagnosis = _summary_diagnostic(e,diagnostics)
                output_present = bool(e['event_name'] == 'release_qualification.finished'
                    and e['outcome'] == 'succeeded' and p['qualified'] and diagnosis
                    and 'output_record_digest' in diagnosis)
                if (p['stage'] not in STAGES or p['reason_code'] not in REASONS
                        or p['disposition'] not in {'not_applicable','investigate','remediation_linked','accepted_risk'}
                        or p['proof_present'] != (identity['admission_digest'] is not None or output_present)
                        or p['first_attempt'] != (p['attempt_number'] == 1)):
                    raise ValueError('operation category or identity mismatch')
                if not p['capture_complete'] or e['outcome'] == 'unknown': gaps += 1
                if e['event_name'] in {'release_qualification.finished','release_completion.checked'}:
                    checks[e['event_name']] += 1
                    if e['outcome'] == 'refused': refusals[e['event_name']+':'+p['reason_code']] += 1
                    if _summary_diagnostic(e,diagnostics) is None: gaps += 1
            if 'release_qualification.started' in by_name and 'release_qualification.finished' not in by_name:
                boundary_pending['qualification'] += 1
            start = by_name.get('release_attempt.started')
            terminal = by_name.get('release_attempt.finished')
            qualification = by_name.get('release_attempt.qualified')
            disposition = by_name.get('release_diagnostic.disposition')
            if start is None:
                if terminal or qualification or disposition: gaps += 1
                continue
            number = start['payload']['attempt_number']
            if number < 1 or any(e['payload']['attempt_number'] != number for e in records):
                raise ValueError('attempt number changed')
            qualification_diagnostic = _summary_diagnostic(qualification,diagnostics) if qualification else None
            valid_qualification = bool(qualification and qualification['outcome'] == 'succeeded'
                and qualification['payload']['qualified'] and qualification['payload']['proof_present']
                and start['sequence'] < qualification['sequence']
                and (not terminal or qualification['sequence'] < terminal['sequence'])
                and qualification_diagnostic is not None
                and qualification_diagnostic.get('native_exit_code',0) == 0)
            diagnostic = _summary_diagnostic(terminal,diagnostics) if terminal else None
            if terminal and (terminal['sequence'] <= start['sequence'] or diagnostic is None): gaps += 1
            if terminal and terminal['outcome'] == 'succeeded' and diagnostic is not None and diagnostic.get('native_exit_code',0) != 0: gaps += 1
            if qualification and not valid_qualification: gaps += 1
            if terminal and terminal['payload']['qualified'] and not valid_qualification: gaps += 1
            if terminal and terminal['outcome'] not in {'succeeded','failed','refused','interrupted','unknown'}:
                raise ValueError('release terminal outcome invalid')
            if disposition and (disposition['outcome'] != 'succeeded' or not terminal or disposition['sequence'] <= terminal['sequence']
                    or _summary_diagnostic(disposition,diagnostics) is None): gaps += 1
            linked = _summary_diagnostic(disposition,diagnostics) if disposition and disposition['outcome'] == 'succeeded' else None
            outcome = terminal['outcome'] if terminal else 'pending'
            rows.append({'project_digest':digest(project),'intent_digest':identity['subject_digest'],
                'operation_digest':identity['run_digest'],'source_digest':identity['inventory_digest'],
                'manifest_digest':identity['package_digest'],'proof_digest':identity['admission_digest'],
                'attempt_number':number,'first_attempt':number == 1,'outcome':outcome,
                'valid_qualification':valid_qualification,
                'supported_success':bool(terminal and outcome == 'succeeded' and diagnostic is not None
                    and diagnostic.get('native_exit_code',0) == 0
                    and valid_qualification and terminal['payload']['qualified']
                    and all(e['payload']['capture_complete'] for e in records)),
                'stage':terminal['payload']['stage'] if terminal else 'unknown',
                'reason_code':terminal['payload']['reason_code'] if terminal else 'unknown',
                'diagnostic_digest':terminal['correlations'].get('state_digest') if terminal else None,
                'followup_disposition':linked['disposition'] if linked else 'pending',
                'followup_digest':linked.get('followup_digest') if linked else None})
        # Stable intent groups retain failures across source repairs and retries.
        intents = {}
        for row in rows: intents.setdefault((row['project_digest'],row['intent_digest']),[]).append(row)
        first_rows = []; retry_rows = []
        for attempts in intents.values():
            numbers = sorted(r['attempt_number'] for r in attempts)
            if numbers != list(range(1,len(attempts)+1)):
                gaps += 1
            first_rows.extend(r for r in attempts if r['attempt_number'] == 1)
            retry_rows.extend(r for r in attempts if r['attempt_number'] > 1)
        failures = Counter()
        for row in rows:
            if row['valid_qualification'] and row['outcome'] in {'failed','refused','interrupted','unknown'}:
                failures[':'.join([row['stage'],row['reason_code'],row['source_digest']])] += 1
        metric = lambda values: {'numerator':sum(r['supported_success'] for r in values),'denominator':len(values)}
        qualified_by_source = Counter(r['source_digest'] for r in rows if r['valid_qualification'])
        refusal_rates = {key:{'numerator':count,'denominator':checks[key.split(':',1)[0]]}
                         for key,count in sorted(refusals.items())}
        failure_rates = {key:{'numerator':count,'denominator':qualified_by_source[key.rsplit(':',1)[1]],
                              'denominator_basis':'qualified_attempts_with_source'}
                         for key,count in sorted(failures.items())}
        populations[population] = {'attempts':len(rows),'intents':len(intents),
            'first_attempt_supported_release':metric(first_rows),'retry_supported_release':metric(retry_rows),
            'qualification_completion_checks':dict(sorted(checks.items())),
            'refusals_by_boundary_reason':dict(sorted(refusals.items())),
            'refusal_denominator':sum(checks.values()),
            'refusal_rates_by_boundary_reason':refusal_rates,
            'qualified_failure_denominator':sum(qualified_by_source.values()),
            'qualified_attempts_by_source':dict(sorted(qualified_by_source.items())),
            'qualified_failures_by_stage_reason_source':dict(sorted(failures.items())),
            'qualified_failure_rates_by_stage_reason_source':failure_rates,
            'pending_attempts':sum(r['outcome']=='pending' for r in rows),
            'interrupted_attempts':sum(r['outcome']=='interrupted' for r in rows),
            'boundary_pending':dict(sorted(boundary_pending.items())), 'rows':rows}
    metric = populations['passive']['first_attempt_supported_release']
    eligible,numerator = metric['denominator'],metric['numerator']
    value = numerator/eligible if eligible else None
    hypothesis = descriptor['hypotheses'][0]; minimum = observation['minimum_eligible_observations']
    gap = bool(gaps or excluded or pending_deliveries)
    pending = populations['passive']['pending_attempts'] + sum(populations['passive']['boundary_pending'].values())
    # A passive attempt exists but none is a first attempt (its first attempt was lost): the gap is reported, not
    # hidden behind "no samples".
    lost_first = eligible == 0 and gap and populations['passive']['attempts'] > 0
    state = ('instrumentation_gap' if lost_first else 'no_samples' if eligible == 0 else 'instrumentation_gap' if gap else
             'incomplete' if pending else 'insufficient_samples' if eligible < minimum else 'sampled')
    conclusion = None
    if state == 'sampled':
        conclusion = ('supported' if value >= hypothesis['supported_at_or_above'] else
                      'not_supported' if value < hypothesis['not_supported_below'] else 'inconclusive')
    return {'schema_version':1,'experiment_id':descriptor['experiment_id'],
        'source_spec_id':descriptor['source_spec_id'],'hypothesis_revision':descriptor['hypothesis_revision'],
        'analyzer':SUMMARY_ANALYZER,'state':'resolved' if conclusion is not None else 'review_due' if current >= deadline or eligible >= minimum else 'registered' if not checked else 'collecting',
        'sample_state':state,'eligible':eligible,'numerator':numerator,'denominator':eligible,'value':value,
        'conclusion':conclusion,'review_trigger':observation['review_trigger'],
        'evidence_scope':'none' if not eligible else 'cross_project' if len({r['project_digest'] for r in populations['passive']['rows']}) > 1 else 'single_observation' if eligible == 1 else 'repeated_single_project',
        'window':{'started_at':observation['started_at'],'deadline':deadline.isoformat()},
        'capture':{'gaps':gaps,'excluded_events':excluded,'pending_deliveries':pending_deliveries,
                   'complete':not gap}, 'populations':populations,
        'evidence_hashes':[e['event_hash'] for e in checked],
        'causal_prevention_claim':'not_established_by_refusal_counts'}


def summary_context(config, repo):
    """Resolve existing enrolled identity strictly read-only; never create it."""
    import os
    from observability_store import (StoreContext, load_observability_sink, fingerprint,
        _capture_outbox, _capture_file, _validated_root, PRIVATE_DROPBOX)
    config,repo = Path(config),Path(repo).resolve()
    if config.is_symlink() or not config.is_file() or load_observability_sink(config) != PRIVATE_DROPBOX:
        raise ObservabilityStoreError('summary requires explicit private capture config')
    outbox,common = _capture_outbox(repo)
    root = Path(os.environ['NIGHTSHIFT_DROPBOX_ROOT'])
    if root.is_symlink(): raise ObservabilityStoreError('summary root is symlinked')
    _validated_root(repo,root)
    cached = _capture_file(outbox/'checkpoints'/common/'enrollment.json')
    expected = {'schema_version':1,'common_fingerprint':common,
        'root_fingerprint':fingerprint(root.resolve()),
        'config_sha256':hashlib.sha256(config.read_bytes()).hexdigest()}
    if set(cached) != {*expected,'project_id'} or any(cached[k] != v for k,v in expected.items()):
        raise ObservabilityStoreError('summary enrollment binding changed')
    if type(cached['schema_version']) is not int or not isinstance(cached['project_id'],str):
        raise ObservabilityStoreError('summary enrollment identity type invalid')
    project = str(uuid.UUID(cached['project_id']))
    registry = root/'nightshift-observability'/'registry'/(common+'.json')
    if registry.is_symlink() or not registry.is_file():
        raise ObservabilityStoreError('summary private registry missing')
    body = json.loads(registry.read_text())
    if (not isinstance(body,dict) or type(body.get('schema_version')) is not int
            or body != {'schema_version':1,'project_id':project,'common_fingerprint':common}):
        raise ObservabilityStoreError('summary private registry mismatch')
    context = StoreContext(root.resolve(),repo,project,common,fingerprint(repo))
    origins = read_artifacts(context,kind='origin')
    if not any(row.get('artifact_id') == context.checkout_fingerprint and all(
            row['payload'].get(k) == v for k,v in {'project_id':project,
            'common_fingerprint':common,'checkout_fingerprint':context.checkout_fingerprint,
            'source_locator':'git-common:'+common}.items()) for row in origins):
        raise ObservabilityStoreError('summary existing checkout origin missing')
    return context


def analyze_private(config, repo, descriptor, *, now=None):
    """Supported read-only provider/store boundary, including known capture gaps."""
    descriptor = _summary_descriptor(descriptor)
    context = summary_context(config,repo)
    events,pending,diagnostics = capture_inventory(context,descriptor)
    checkpoint = _checked_checkpoint(context,descriptor,events)
    if checkpoint['sequence'] != len(events):
        raise ObservabilityStoreError('summary capture checkpoint is not complete')
    return analyze_events(descriptor,events,diagnostics=diagnostics,now=now,
        pending_deliveries=pending,
        capture_gaps=len(read_capture_gaps(context))+len(read_post_enrollment_gaps(
            context, release_fingerprint=descriptor['observation']['start_release_fingerprint'])))


def summary_main(argv=None):
    import argparse
    from experiment_protocol import load_descriptor, ExperimentProtocolError
    from experiment_evidence import ExperimentEvidenceError
    parser = argparse.ArgumentParser(description='Read-only private release effectiveness summary; no release authority.')
    parser.add_argument('--descriptor',type=Path,required=True)
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--repo',type=Path,required=True)
    parser.add_argument('--now')
    args = parser.parse_args(argv)
    try:
        result = analyze_private(args.config,args.repo,load_descriptor(args.descriptor),
            now=_summary_time(args.now) if args.now else None)
        print(json.dumps(result,sort_keys=True)); return 0
    except (OSError,ValueError,KeyError,TypeError,ExperimentProtocolError,ExperimentEvidenceError,ObservabilityStoreError):
        print(json.dumps({'status':'invalid','reason':'release_effectiveness_summary_refused'})); return 1


if __name__ == '__main__': raise SystemExit(summary_main())
