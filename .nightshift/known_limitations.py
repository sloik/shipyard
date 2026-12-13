#!/usr/bin/env python3
"""SPEC-NS-KIT-271: accepted known limitations and scoped check relaxation.

A known limitation lets one exactly matching, owner-approved failure stop
blocking progress as a nonblocking 'accepted_limitation'. It never rewrites the
raw native outcome, never claims a green suite, never grants operation
authority and never suppresses an unmatched failure. Absent catalog: strict.

Authority model (R2, R7):
- The catalog is an append-only, hash-chained JSONL event log at CATALOG.
  Authority is read only from a caller-pinned trusted Git ref (the main
  branch), never from working-tree or candidate bytes (known_flaky.GitView).
- Approval, review, revocation and supersession need an owner identity
  ('human:<name>', the completion-waiver shape) different from the proposer,
  and approval seals the exact proposed body digest. A candidate diff that adds
  an authority event is refused at integration (candidate_authority_events).
- Every handoff re-reads the current trusted catalog: a changed revision,
  revocation, expiry, rewritten history or changed inputs blocks reuse.

Formal contract: formal/known_limitations (SPEC-NS-KIT-272); its conformance
oracles run against this module in tests/test_known_limitations_conformance.py.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import platform
import re
import shlex
import sys
from typing import Any, Callable, Iterable, Mapping

CATALOG = '.nightshift/known-limitations.jsonl'
SCHEMA_VERSION = 1
CATEGORIES = frozenset({'external', 'platform', 'deferred', 'intentionally-not-fixed'})
RAW_OUTCOMES = frozenset({'pass', 'fail', 'unavailable', 'skipped'})
QUALIFIABLE_RAW = frozenset({'fail', 'unavailable', 'skipped'})
EVENTS = frozenset({'proposed', 'approved', 'reviewed', 'revoked', 'superseded'})
AUTHORITY_EVENTS = frozenset({'approved', 'reviewed', 'revoked', 'superseded'})
APPLICABILITY = ('project', 'environment', 'runtime', 'version', 'source', 'config')
IDENTITY = ('check', 'stage', 'signature')
RECORD_FIELDS = frozenset({'check', 'stage', 'signature', 'source_paths', 'applicability', 'evidence', 'category', 'reason',
                           'uncertainty', 'impact', 'workaround', 'unavailable_capabilities', 'verification',
                           'allowed_raw', 'allowed_disposition', 'omission'})
OMISSION_FIELDS = frozenset({'allowed', 'replacement_check'})
PLAN_FIELDS = frozenset({'record', 'revision', 'impact', 'workaround', 'verification'})
ZERO = '0' * 64
_ID = re.compile(r'KL-[A-Z0-9]+(?:-[A-Z0-9]+)*')
_OWNER = re.compile(r'human:[A-Za-z0-9][A-Za-z0-9._-]*')
_ACTOR = re.compile(r'(?:human|agent):[A-Za-z0-9][A-Za-z0-9._-]*')
_IMPACT = re.compile(r'(?:[A-Z]+(?:-[A-Z0-9]+)*:)?(?:R|AC|LE)[0-9]+')
_SHA = re.compile(r'[0-9a-f]{64}')
_WILDCARD = frozenset('*?[]')


class LimitationError(ValueError):
    """A refused catalog mutation or malformed catalog input."""


def actor_key(value) -> str:
    """Identity of a person/agent for separation of duties: role prefix, case and
    punctuation are ignored (human:Ed, human:ed., agent:ed are one actor).

    This is a spelling guard, not authentication: authority ultimately rests on
    who can write the trusted main ref plus the integration broker hold."""
    name = str(value).split(':', 1)[-1].casefold()
    return re.sub(r'[^a-z0-9]', '', name)


def same_actor(left, right) -> bool:
    return actor_key(left) == actor_key(right) or not actor_key(left) or not actor_key(right)


def owner_identity_valid(value) -> bool:
    """Same declared-owner shape as the completion waiver; not authentication."""
    return isinstance(value, str) and _OWNER.fullmatch(value) is not None


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def parse_time(value) -> datetime:
    if not isinstance(value, str) or re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', value) is None:
        raise LimitationError('expected UTC timestamp YYYY-MM-DDTHH:MM:SSZ')
    return datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


def body_digest(body: Mapping[str, Any]) -> str:
    return sha256(canonical_json(body))


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip()) and chr(0) not in value


def _exact(value) -> bool:
    """Exact identity text: no wildcard/glob characters, no surrounding space."""
    return _text(value) and value == value.strip() and not (set(value) & _WILDCARD)


def _text_list(value, *, nonempty=True, pattern=None) -> bool:
    return (isinstance(value, list) and (bool(value) or not nonempty)
            and all(_text(item) and (pattern is None or pattern.fullmatch(item)) for item in value)
            and len(set(value)) == len(value))


def validate_body(body) -> list[str]:
    """Schema of a proposed record body. Narrow scope: every identity exact."""
    if not isinstance(body, dict) or set(body) != RECORD_FIELDS:
        return ['record fields must match the exact schema']
    errors = []
    for key in IDENTITY:
        if not _exact(body[key]):
            errors.append(key + ' must be exact nonempty text without wildcards')
    paths = body['source_paths']
    if (not _text_list(paths) or any(p.startswith('/') or '\\' in p or '..' in p.split('/') for p in paths)):
        errors.append('source_paths must list relative globs covering the check file and its relevant sources')
    app = body['applicability']
    if not isinstance(app, dict) or set(app) != set(APPLICABILITY) or not all(_exact(app[k]) for k in APPLICABILITY):
        errors.append('applicability must name exact project/environment/runtime/version/source/config')
    if not _text_list(body['evidence']) or not all(_SHA.fullmatch(item) for item in body['evidence']):
        errors.append('evidence must be nonempty sha256 digests')
    if body['category'] not in CATEGORIES:
        errors.append('category must be one of ' + ', '.join(sorted(CATEGORIES)))
    for key in ('reason', 'uncertainty', 'workaround'):
        if not _text(body[key]):
            errors.append(key + ' must be nonempty text')
    if not _text_list(body['impact'], pattern=_IMPACT):
        errors.append('impact must list affected R/AC/LE identifiers')
    if not _text_list(body['unavailable_capabilities'], nonempty=False):
        errors.append('unavailable_capabilities must be a list of text')
    if not _text_list(body['verification']):
        errors.append('verification must list the remaining verification gaps')
    if (not isinstance(body['allowed_raw'], list) or not body['allowed_raw']
            or not set(body['allowed_raw']) <= QUALIFIABLE_RAW or len(set(body['allowed_raw'])) != len(body['allowed_raw'])):
        errors.append('allowed_raw must be a nonempty subset of fail/unavailable/skipped')
    if not _text(body['allowed_disposition']):
        errors.append('allowed_disposition must be text')
    omission = body['omission']
    if (not isinstance(omission, dict) or set(omission) != OMISSION_FIELDS or type(omission['allowed']) is not bool
            or not (omission['replacement_check'] is None or _exact(omission['replacement_check']))):
        errors.append('omission must be {allowed: bool, replacement_check: exact check or null}')
    return errors


# ---------------------------------------------------------------- catalog

@dataclass
class RecordState:
    id: str
    revision: int
    status: str
    body: dict
    body_sha256: str
    proposer: str
    approver: str | None = None
    expires: str | None = None
    superseded_by: str | None = None
    history: list = field(default_factory=list)

    def view(self) -> dict:
        return {'id': self.id, 'revision': self.revision, 'status': self.status, 'body': self.body,
                'body_sha256': self.body_sha256, 'proposer': self.proposer, 'approver': self.approver,
                'expires': self.expires, 'superseded_by': self.superseded_by, 'history': list(self.history)}


def _digest_lines(lines) -> str:
    return sha256(b''.join(line + b'\n' for line in lines))


@dataclass(frozen=True)
class Catalog:
    present: bool
    authority: bool
    source: str
    commit: str | None
    lines: tuple
    records: Mapping[str, RecordState]
    errors: tuple = ()

    @property
    def digest(self) -> str:
        return _digest_lines(self.lines)

    def pin(self) -> dict:
        """Kickoff pin: exact trusted history position and per-record revision."""
        return {'commit': self.commit, 'digest': self.digest, 'events': len(self.lines),
                'revisions': {key: state.revision for key, state in sorted(self.records.items())},
                'valid': not self.errors, 'authority': self.authority}

    def extends(self, pin: Mapping[str, Any] | None) -> bool:
        """Append-only across trusted revisions: the pinned history is a prefix."""
        if not pin:
            return True
        count = pin.get('events')
        if type(count) is not int or count > len(self.lines):
            return False
        return _digest_lines(self.lines[:count]) == pin.get('digest')


def _event_errors(event, number) -> list[str]:
    if not isinstance(event, dict):
        return [f'event {number}: not an object']
    base = {'schema_version', 'seq', 'prev', 'event', 'id', 'revision', 'actor', 'at'}
    extra = {'proposed': {'record'}, 'approved': {'expires', 'body_sha256', 'reference'},
             'reviewed': {'expires', 'body_sha256', 'reference'}, 'revoked': {'reason'},
             'superseded': {'reason', 'superseded_by'}}.get(event.get('event'))
    if extra is None:
        return [f'event {number}: unknown event kind']
    if set(event) != base | extra:
        return [f'event {number}: fields must match the {event.get("event")} schema']
    if type(event['schema_version']) is not int or event['schema_version'] != SCHEMA_VERSION:
        return [f'event {number}: unsupported schema_version']
    if type(event['seq']) is not int or type(event['revision']) is not int or event['revision'] < 1:
        return [f'event {number}: seq/revision must be integers']
    if not isinstance(event['id'], str) or _ID.fullmatch(event['id']) is None:
        return [f'event {number}: id must look like KL-<NAME>']
    if not isinstance(event['actor'], str) or _ACTOR.fullmatch(event['actor']) is None:
        return [f'event {number}: actor must be human:<name> or agent:<name>']
    try:
        parse_time(event['at'])
        if 'expires' in event:
            parse_time(event['expires'])
    except LimitationError as error:
        return [f'event {number}: {error}']
    return []


def fold(lines: Iterable[bytes]) -> tuple[dict[str, RecordState], list[str]]:
    """Replay the hash-chained event log; any break or illegal transition is an error."""
    records: dict[str, RecordState] = {}
    errors: list[str] = []
    previous = ZERO
    for number, line in enumerate(lines, 1):
        try:
            event = json.loads(line.decode('utf-8'))
        except (UnicodeError, ValueError):
            errors.append(f'event {number}: not JSON')
            break
        problems = _event_errors(event, number)
        if problems:
            errors.extend(problems)
            break
        if event['seq'] != number or event['prev'] != previous:
            errors.append(f'event {number}: history chain broken (rewritten or reordered)')
            break
        previous = sha256(line)
        problem = _apply(records, event)
        if problem:
            errors.append(f'event {number}: {problem}')
            break
    return records, errors


def _apply(records: dict[str, RecordState], event: dict) -> str | None:
    kind, key, actor = event['event'], event['id'], event['actor']
    state = records.get(key)
    entry = {'seq': event['seq'], 'event': kind, 'revision': event['revision'], 'actor': actor, 'at': event['at']}
    if 'reference' in event:
        entry['reference'] = event['reference']
    if kind == 'proposed':
        problems = validate_body(event['record'])
        if problems:
            return 'invalid proposal: ' + '; '.join(problems)
        expected = 1 if state is None else state.revision + 1
        if state is not None and state.status not in {'revoked', 'superseded'}:
            return 'a live record cannot be re-proposed; revoke or supersede it first'
        if event['revision'] != expected:
            return 'proposal revision must be ' + str(expected)
        history = [] if state is None else state.history
        records[key] = RecordState(key, expected, 'proposed', event['record'], body_digest(event['record']),
                                   actor, history=history + [entry])
        return None
    if state is None:
        return 'unknown record'
    if not owner_identity_valid(actor):
        return kind + ' requires an owner identity (human:<name>)'
    if kind in {'approved', 'reviewed'} and same_actor(actor, state.proposer):
        return 'self-approval refused: the approver must differ from the proposer'
    if kind == 'approved':
        if state.status != 'proposed' or event['revision'] != state.revision:
            return 'approval must name the current proposed revision'
        if event['body_sha256'] != state.body_sha256 or not _text(event['reference']):
            return 'approval must seal the exact proposed body and cite its owner reference'
        state.status, state.approver, state.expires = 'approved', actor, event['expires']
    elif kind == 'reviewed':
        if state.status != 'approved' or event['revision'] != state.revision + 1:
            return 'review must follow an approval and advance the revision'
        if event['body_sha256'] != state.body_sha256 or not _text(event['reference']):
            return 'review must seal the exact current body and cite its owner reference'
        if parse_time(event['expires']) <= parse_time(state.expires):
            return 'review must extend the expiry'
        state.revision, state.approver, state.expires = event['revision'], actor, event['expires']
    else:
        if state.status in {'revoked', 'superseded'} or event['revision'] != state.revision + 1:
            return kind + ' must advance the revision of a live record'
        if not _text(event['reason']):
            return kind + ' needs a reason'
        if kind == 'superseded':
            if not isinstance(event['superseded_by'], str) or _ID.fullmatch(event['superseded_by']) is None \
                    or event['superseded_by'] == key:
                return 'superseded_by must name another record'
            state.superseded_by = event['superseded_by']
        state.revision, state.status = event['revision'], kind
    state.history = state.history + [entry]
    return None


def parse_catalog(body: bytes | None, *, authority: bool, source: str, commit: str | None) -> Catalog:
    if body is None:
        return Catalog(False, authority, source, commit, (), {})
    if body and not body.endswith(b'\n'):
        return Catalog(True, authority, source, commit, (), {}, ('catalog must end with a newline',))
    lines = tuple(body.split(b'\n')[:-1]) if body else ()
    records, errors = fold(lines)
    return Catalog(True, authority, source, commit, lines, records if not errors else {}, tuple(errors))


def load_catalog(repo, trusted_ref: str) -> Catalog:
    """Authority read: the catalog blob at a caller-pinned trusted Git ref only."""
    from known_flaky import GitView, RegisterError, _git
    try:
        view = GitView(Path(repo), trusted_ref)
        body = view.blob(CATALOG)
        if body is None:
            listed = _git(view.git_root, 'ls-tree', view.ref, '--', view.prefix + CATALOG)
            if listed.strip():
                return Catalog(True, True, 'trusted', view.ref, (), {}, ('catalog must be a regular Git blob',))
        return parse_catalog(body, authority=True, source='trusted', commit=view.ref)
    except (RegisterError, OSError, ValueError) as error:
        # Unavailable trusted input never grants anything; it is reported, not absent.
        return Catalog(True, True, 'trusted', None, (), {}, ('trusted catalog unavailable: ' + str(error),))


def load_worktree_catalog(root) -> Catalog:
    """Edit/proposal view. Working-tree bytes never become acceptance authority."""
    path = Path(root) / CATALOG
    if path.is_symlink():
        return Catalog(True, False, 'worktree', None, (), {}, ('catalog must be a regular file',))
    try:
        body = path.read_bytes()
    except FileNotFoundError:
        body = None
    return parse_catalog(body, authority=False, source='worktree', commit=None)


def _append(root, event: dict) -> dict:
    """Append one event to the working-tree log under an exclusive lock."""
    path = Path(root) / CATALOG
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a+b') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        existing = handle.read()
        current = parse_catalog(existing or None, authority=False, source='worktree', commit=None)
        if current.errors:
            raise LimitationError('catalog invalid; refusing to append: ' + '; '.join(current.errors))
        event = {'schema_version': SCHEMA_VERSION, 'seq': len(current.lines) + 1,
                 'prev': sha256(current.lines[-1]) if current.lines else ZERO, **event}
        candidate = parse_catalog(existing + canonical_json(event) + b'\n', authority=False,
                                  source='worktree', commit=None)
        if candidate.errors:
            raise LimitationError(candidate.errors[-1])
        handle.write(canonical_json(event) + b'\n')
        handle.flush()
        os.fsync(handle.fileno())
    return event


def propose(root, record_id: str, body: dict, *, actor: str, at: datetime | None = None) -> dict:
    """A worker or owner may propose; a proposal never grants anything."""
    if not isinstance(actor, str) or _ACTOR.fullmatch(actor) is None:
        raise LimitationError('actor must be human:<name> or agent:<name>')
    problems = validate_body(body)
    if problems:
        raise LimitationError('proposal refused: ' + '; '.join(problems))
    current = load_worktree_catalog(root).records.get(record_id)
    revision = 1 if current is None else current.revision + 1
    return _append(root, {'event': 'proposed', 'id': record_id, 'revision': revision, 'actor': actor,
                          'at': iso(at or utcnow()), 'record': body})


def _authority_event(root, kind, record_id, *, actor, at, **extra) -> dict:
    if not owner_identity_valid(actor):
        raise LimitationError(kind + ' refused: the actor must be the owner (human:<name>); '
                              'a worker, verifier or coordinator cannot authorize a limitation')
    state = load_worktree_catalog(root).records.get(record_id)
    if state is None:
        raise LimitationError('unknown record ' + str(record_id))
    if kind in {'approved', 'reviewed'} and same_actor(actor, state.proposer):
        raise LimitationError('self-approval refused: the approver must differ from the proposer')
    revision = state.revision if kind == 'approved' else state.revision + 1
    if kind in {'approved', 'reviewed'}:
        extra['body_sha256'] = state.body_sha256
    return _append(root, {'event': kind, 'id': record_id, 'revision': revision, 'actor': actor,
                          'at': iso(at or utcnow()), **extra})


def approve(root, record_id, *, actor, expires: datetime, reference: str, at=None) -> dict:
    return _authority_event(root, 'approved', record_id, actor=actor, at=at, expires=iso(expires), reference=reference)


def review(root, record_id, *, actor, expires: datetime, reference: str, at=None) -> dict:
    return _authority_event(root, 'reviewed', record_id, actor=actor, at=at, expires=iso(expires), reference=reference)


def revoke(root, record_id, *, actor, reason: str, at=None) -> dict:
    return _authority_event(root, 'revoked', record_id, actor=actor, at=at, reason=reason)


def supersede(root, record_id, *, actor, reason: str, superseded_by: str, at=None) -> dict:
    return _authority_event(root, 'superseded', record_id, actor=actor, at=at, reason=reason,
                            superseded_by=superseded_by)


def candidate_authority_events(baseline: Catalog, candidate: Catalog) -> list[dict]:
    """Authority events a candidate adds. A candidate may propose, never authorize."""
    if not candidate.present:
        return [{'seq': None, 'event': 'history_removed', 'id': None}] if baseline.lines else []
    if candidate.errors or not candidate.extends({'events': len(baseline.lines), 'digest': baseline.digest}):
        return [{'seq': None, 'event': 'history_rewritten', 'id': None}]
    added = []
    for line in candidate.lines[len(baseline.lines):]:
        event = json.loads(line)
        if event['event'] in AUTHORITY_EVENTS:
            added.append({'seq': event['seq'], 'event': event['event'], 'id': event['id']})
    return added


# ---------------------------------------------------------------- evaluation

def native_valid(observation: Mapping[str, Any]) -> bool:
    """Raw native classification must be internally consistent; no aliasing."""
    raw, code, executed = observation.get('raw'), observation.get('exit'), observation.get('executed')
    if type(executed) is not bool or raw not in RAW_OUTCOMES:
        return False
    if raw == 'pass':
        return executed and type(code) is int and code == 0
    if raw == 'fail':
        return executed and type(code) is int and code != 0
    return not executed and code is None


def _result(observation, disposition, reason, state=None) -> dict:
    planning = None
    if disposition == 'accepted_limitation' and state is not None:
        planning = planning_constraint(state)
    return {'disposition': disposition, 'reason': reason, 'raw': observation.get('raw'),
            'exit': observation.get('exit'), 'executed': observation.get('executed'),
            'check': observation.get('check'),
            'record': state.id if state is not None else None,
            'revision': state.revision if state is not None else None, 'planning': planning}


def candidates(catalog: Catalog, observation: Mapping[str, Any]) -> list[RecordState]:
    """Exact check+stage+signature lookup; an explicit record pin must also agree."""
    wanted = observation.get('record')
    found = [state for state in catalog.records.values()
             if all(state.body[key] == observation.get(key) for key in IDENTITY)]
    if wanted is not None:
        found = [state for state in found if state.id == wanted]
    return found


def evaluate(catalog: Catalog, observation: Mapping[str, Any], *, now: datetime) -> dict:
    """Disposition for one observed check: pass, accepted_limitation or blocked.

    Raw outcome/exit/execution are copied unchanged. Every refusal is blocking.
    """
    if not native_valid(observation):
        return _result(observation, 'blocked', 'malformed_native_outcome')
    if observation['raw'] != 'pass' and 'signature' in observation and not _exact(observation.get('signature')):
        problem = observation.get('signature_problem')
        return _result(observation, 'blocked', 'signature_unavailable_' + problem
                       if problem in ('truncated', 'elided', 'verbosity') else 'signature_unavailable')
    if observation.get('identity_error'):
        return _result(observation, 'blocked', 'identity_dirty' if str(observation['identity_error']).startswith('identity_dirty')
                       else 'identity_unresolved')
    if observation.get('additional_failures'):
        return _result(observation, 'blocked', 'unmatched_additional_failure')
    if observation['raw'] == 'pass':
        return _result(observation, 'pass', 'native_pass')
    if not catalog.present:
        return _result(observation, 'blocked', 'no_catalog')
    if not catalog.authority:
        return _result(observation, 'blocked', 'untrusted_catalog')
    if catalog.errors:
        return _result(observation, 'blocked', 'catalog_invalid')
    if observation.get('evidence_known') is not True:
        return _result(observation, 'blocked', 'unknown_evidence')
    found = candidates(catalog, observation)
    if not found:
        return _result(observation, 'blocked', 'no_matching_record')
    if len(found) > 1:
        return _result(observation, 'blocked', 'ambiguous_records')
    state = found[0]
    app = observation.get('applicability')
    if not isinstance(app, Mapping) or any(state.body['applicability'][key] != app.get(key) for key in APPLICABILITY):
        return _result(observation, 'blocked', 'applicability_mismatch')
    if state.status != 'approved' or not owner_identity_valid(state.approver) or same_actor(state.approver, state.proposer):
        return _result(observation, 'blocked', 'not_approved')
    if type(now) is not datetime or now.tzinfo is None or not now < parse_time(state.expires):
        return _result(observation, 'blocked', 'expired')
    body = state.body
    if body['allowed_disposition'] != 'accepted_limitation' or observation['raw'] not in body['allowed_raw']:
        return _result(observation, 'blocked', 'disposition_not_allowed')
    required = observation.get('nfr_required') or []
    if any(item not in (observation.get('nfr_waived') or []) for item in required):
        return _result(observation, 'blocked', 'nfr_waiver_required')
    if observation['raw'] == 'skipped':
        replacement = observation.get('replacement') or {}
        check = body['omission']['replacement_check']
        if not body['omission']['allowed'] or check is None:
            return _result(observation, 'blocked', 'omission_not_approved')
        if not (replacement.get('check') == check and native_valid(replacement) and replacement.get('raw') == 'pass'):
            return _result(observation, 'blocked', 'replacement_evidence_missing')
    return _result(observation, 'accepted_limitation', 'approved_known_limitation', state)


def settle(catalog: Catalog, observations: list, *, now: datetime, unparsed_failure: bool = False) -> dict:
    """Whole-run settlement: qualified only when every failure is accepted."""
    rows = [evaluate(catalog, item, now=now) for item in observations]
    blocking = [row for row in rows if row['disposition'] == 'blocked']
    accepted = [row for row in rows if row['disposition'] == 'accepted_limitation']
    if unparsed_failure or blocking:
        outcome = 'failed'
    elif accepted:
        outcome = 'qualified_with_limitations'
    else:
        outcome = 'passed'
    return {'outcome': outcome, 'rows': rows, 'unparsed_failure': bool(unparsed_failure),
            'accepted': len(accepted), 'blocking': len(blocking) + (1 if unparsed_failure else 0)}


def planning_constraint(state: RecordState) -> dict:
    body = state.body
    return {'record': state.id, 'revision': state.revision, 'impact': list(body['impact']),
            'workaround': body['workaround'], 'verification': list(body['verification'])}


def consume_plan(catalog: Catalog, plan, *, now: datetime, requires: Iterable[str] = (),
                 observation: Mapping[str, Any] | None = None) -> dict:
    """A downstream plan is ready only on the current approved constraint and
    only when it does not request a capability the limitation makes unavailable.
    With an observation, the current failure must still be the accepted one."""
    if not isinstance(plan, Mapping) or set(plan) != PLAN_FIELDS:
        return {'ready': False, 'review_needed': True, 'reasons': ['plan_fields']}
    reasons = []
    if observation is not None:
        current = evaluate(catalog, observation, now=now)
        if current['disposition'] != 'accepted_limitation' or current['record'] != plan['record']:
            reasons.append('applicability_not_current')
    state = catalog.records.get(plan['record']) if catalog.authority and not catalog.errors else None
    if state is None:
        reasons.append('record_unavailable')
    else:
        if state.status != 'approved' or not now < parse_time(state.expires):
            reasons.append('record_not_current')
        if state.revision != plan['revision']:
            reasons.append('revision_changed')
        if planning_constraint(state) != dict(plan):
            reasons.append('constraint_changed')
        if set(requires) & set(state.body['unavailable_capabilities']):
            reasons.append('impossible_guarantee')
    return {'ready': not reasons, 'review_needed': bool(reasons), 'reasons': reasons}


def validate_body_or_raise(body) -> None:
    problems = validate_body(body)
    if problems:
        raise LimitationError('; '.join(problems))


def plan_reference_errors(refs) -> list[str]:
    """Spec frontmatter 'known_limitations': exact planning constraints (R5)."""
    if not isinstance(refs, list) or not refs:
        return ['known_limitations must be a nonempty list of planning references']
    errors = []
    for index, ref in enumerate(refs):
        prefix = 'known_limitations[%d]' % index
        if not isinstance(ref, dict) or set(ref) != PLAN_FIELDS:
            errors.append(prefix + ' must have exactly record, revision, impact, workaround, verification')
            continue
        if not isinstance(ref['record'], str) or _ID.fullmatch(ref['record']) is None:
            errors.append(prefix + '.record must be a KL-<NAME> catalog id')
        if type(ref['revision']) is not int or ref['revision'] < 1:
            errors.append(prefix + '.revision must be a positive integer')
        if not _text_list(ref['impact'], pattern=_IMPACT):
            errors.append(prefix + '.impact must list affected R/AC/LE identifiers')
        if not _text(ref['workaround']):
            errors.append(prefix + '.workaround must be nonempty text')
        if not _text_list(ref['verification']):
            errors.append(prefix + '.verification must list the remaining verification gaps')
    return errors


def stale_plan_references(catalog: Catalog, plans: Mapping[str, list], *, now: datetime) -> list[dict]:
    """Specs whose declared limitation references need review."""
    stale = []
    for spec_id, refs in sorted(plans.items()):
        for ref in refs or []:
            verdict = consume_plan(catalog, ref, now=now)
            if not verdict['ready']:
                stale.append({'spec_id': spec_id, 'record': ref.get('record') if isinstance(ref, Mapping) else None,
                              'revision': ref.get('revision') if isinstance(ref, Mapping) else None,
                              'reasons': verdict['reasons']})
    return stale


# ---------------------------------------------------------------- workflow

def operation_authorized(*, owned: bool, cleanup_known: bool, disclosure_permitted: bool,
                         integrity_ok: bool) -> bool:
    """Protected effects need their own facts. No limitation input exists here."""
    return all(value is True for value in (owned, cleanup_known, disclosure_permitted, integrity_ok))


class Workflow:
    """Kickoff pin, serialized acceptance and handoff recheck for one run.

    load() returns the current trusted catalog (production: load_catalog at the
    main branch). Receipts are append-only JSONL under a lock; accepted
    receipts are never rewritten by later catalog changes.
    """

    def __init__(self, load: Callable[[], Catalog], receipts: Path, *, run_id: str,
                 clock: Callable[[], datetime] = utcnow, spec_id: str | None = None):
        self.load, self.receipts, self.run_id, self.clock = load, Path(receipts), run_id, clock
        self.spec_id = spec_id
        self.pinned: dict | None = None

    def kickoff(self) -> dict:
        self.pinned = self.load().pin()
        return self.pinned

    def _decide(self, observation, catalog: Catalog) -> dict:
        if self.pinned is not None and not catalog.extends(self.pinned):
            return _result(observation, 'blocked', 'catalog_history_rewritten')
        result = evaluate(catalog, observation, now=self.clock())
        if result['disposition'] == 'accepted_limitation' and self.pinned is not None:
            if self.pinned['revisions'].get(result['record']) != result['revision']:
                return _result(observation, 'blocked', 'revision_changed_since_kickoff')
        if result['disposition'] == 'accepted_limitation':
            state = catalog.records[result['record']]
            grant = [e for e in state.history if e['event'] in {'approved', 'reviewed'}][-1]
            result['approval'] = {'approver': state.approver, 'reference': grant.get('reference'),
                                  'at': grant['at'], 'expires': state.expires}
        return result

    def accept(self, observation, *, stage: str) -> dict:
        """Atomic: re-read the trusted catalog inside the receipt lock, then record."""
        self.receipts.parent.mkdir(parents=True, exist_ok=True)
        with open(self.receipts, 'a+b') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            catalog = self.load()
            result = self._decide(observation, catalog)
            receipt = {'run_id': self.run_id, 'spec_id': self.spec_id, 'stage': stage, 'at': iso(self.clock()),
                       'catalog_commit': catalog.commit, 'catalog_digest': catalog.digest, **result}
            handle.write(canonical_json(receipt) + b'\n')
            handle.flush()
            os.fsync(handle.fileno())
        return result

    def handoff(self, observation, *, stage: str) -> dict:
        """Kickoff/verification/recovery/integration: never reuse a cached decision."""
        return self.accept(observation, stage=stage)

    def on_repair_opportunity(self, observation, *, dispatch: Callable[[str, str], None], key: str,
                              spent: int, limit: int, kind: str = 'repair') -> dict:
        """Repair or corrective rerun only for a blocking failure with allowance left.

        The exact accepted issue is never repaired or rerun again, and a
        limitation never renews a spent allowance (spent/limit come from the
        caller's actual dispatch ledger, not from the catalog).
        """
        if kind not in {'repair', 'corrective-rerun'} or type(spent) is not int or type(limit) is not int:
            raise LimitationError('repair opportunity needs kind and integer spent/limit')
        result = self.accept(observation, stage='repair-opportunity')
        if result['disposition'] == 'blocked' and spent < limit:
            dispatch(kind, key)
        return result

    def original_receipts(self) -> list[dict]:
        try:
            return [json.loads(line) for line in self.receipts.read_bytes().splitlines() if line]
        except FileNotFoundError:
            return []


# ---------------------------------------------------------------- native adapter

_FAILED = re.compile(r'^(?:FAILED|ERROR) (\S+?)(?: - (.*))?$')


def failing_tests(output: str) -> list[tuple[str, str]]:
    """Exact (node id, short reason) pairs from pytest's short summary."""
    seen, result = set(), []
    for line in (output or '').splitlines():
        match = _FAILED.match(line.strip())
        if match and match.group(1) not in seen:
            seen.add(match.group(1))
            result.append((match.group(1), (match.group(2) or '').strip()))
    return result


def environment_identity(config: Mapping[str, Any] | None) -> dict:
    config = config or {}
    project = config.get('project')
    project = (project.get('code') or project.get('name')) if isinstance(project, Mapping) else project
    return {'project': str(project or 'unknown'), 'environment': sys.platform + '-' + platform.machine(),
            'runtime': 'python' + '.'.join(map(str, sys.version_info[:2])),
            'version': str(config.get('kit_version') or 'unknown')}


_SECTION = re.compile(r'^_+ (.+?) _+$')
# Only memory-address forms are masked ("object at 0x10a4f", "<Foo at 0x7f..>"); every other
# hex literal (status codes, checksums) is part of the failure and must match exactly.
_ADDRESS = re.compile(r'\bat 0x[0-9a-fA-F]+\b')
# pytest's own assertion-detail truncation: such a section does not identify one failure.
_TRUNCATED = re.compile(r"use '?-vv?'? to (?:get more diff|show)|full output truncated|\(\d+ more lines?\)"
                        r"|omitting \d+ identical items|\.\.\.full diff", re.IGNORECASE)
_PHASE_PREFIXES = ('', 'ERROR at setup of ', 'ERROR at teardown of ')
_SUMMARY = re.compile(r'^(FAILED|ERROR) (\S+?)(?: - .*)?$')


def summary_entries(output: str) -> list[tuple[str, str]]:
    """Every (kind, node id) short-summary entry, including several phases of one test."""
    entries = []
    for line in (output or '').splitlines():
        match = _SUMMARY.match(line.strip())
        if match:
            entries.append((match.group(1), match.group(2)))
    return entries


def _sections(output: str) -> tuple[dict, set, set]:
    sections, duplicate, truncated, elided, current = {}, set(), set(), set(), None
    for raw in (output or '').splitlines():
        line = raw.rstrip()
        header = _SECTION.match(line)
        if header and set(header.group(1)) <= {'_', ' '}:
            header = None  # chained-exception separator inside a section, not a new test
        if header:
            current = header.group(1)
            if current in sections:
                duplicate.add(current)
            sections.setdefault(current, [])
            continue
        if line.startswith('=' * 5):
            current = None
            continue
        if current is None:
            continue
        if _TRUNCATED.search(line):
            truncated.add(current)
        if re.match(r'^E(\s|$)', line) and '...' in line:
            elided.add(current)  # saferepr elision: the hidden part does not identify the failure
        if re.match(r'^E(\s|$)', line):
            sections[current].append(_ADDRESS.sub('at 0x?', ' '.join(line[1:].split())))
    return sections, duplicate, truncated | {'elided:' + name for name in elided}


def failure_signature_details(output: str) -> dict:
    """node id -> {'signature': 'sha256:<digest>' | None, 'problem': None | reason}.

    The digest covers, in phase order, every failing phase section of the test
    (call, setup error, teardown error) with all of its 'E' lines in full. The
    width-truncated short summary is never used. A missing or ambiguous phase
    section, a phase without 'E' lines, or pytest's own detail truncation
    ('Use -v to get more diff', '(N more lines)', ...) refuses: records for such
    assertions need -vv (or equivalent) output.
    """
    sections, duplicate, truncated = _sections(output)
    counts = {}
    for _kind, node in summary_entries(output):
        counts[node] = counts.get(node, 0) + 1
    result = {}
    for node, count in counts.items():
        key = '.'.join(node.split('::')[1:])
        names = [prefix + key for prefix in _PHASE_PREFIXES if key and prefix + key in sections]
        problem = None
        if not key or len(names) != count or any(name in duplicate for name in names):
            problem = 'unavailable'
        elif any(name in truncated for name in names):
            problem = 'truncated'
        elif any('elided:' + name in truncated for name in names):
            problem = 'elided'
        elif any(not sections[name] for name in names):
            problem = 'unavailable'
        text = '\n'.join((name[:len(name) - len(key)] or 'call') + '\n' + '\n'.join(sections[name]) for name in names)
        result[node] = {'signature': None if problem else 'sha256:' + sha256(text.encode()), 'problem': problem}
    return result


def failure_signatures(output: str) -> dict:
    """node id -> 'sha256:<digest>' or None (refused); see failure_signature_details."""
    return {node: row['signature'] for node, row in failure_signature_details(output).items()}


def _tracked(repo, revision: str) -> dict:
    """Tracked entries at revision -> (mode, oid); paths relative to repo (the run's cwd)."""
    from known_flaky import _git
    files = {}
    for item in _git(repo, 'ls-tree', '-r', '-z', revision, '--', '.').split(b'\0'):
        if item:
            info, name = item.split(b'\t', 1)
            fields = info.decode().split()
            files[name.decode('utf-8', 'surrogateescape')] = (fields[0], fields[2])
    return files


def _refuse_dirty(repo, revision: str, names: set, node_file: str | None) -> None:
    """Identity is computed from the committed tree; it must equal the files that ran.

    For a working-tree run (revision HEAD), an uncommitted edit of any identity
    file, or an untracked file with the executed test file's name, refuses.
    """
    if revision != 'HEAD':
        return
    from known_flaky import _git
    modified = {n.decode('utf-8', 'surrogateescape') for n in
                _git(repo, 'diff', '--name-only', '-z', '--relative', 'HEAD', '--', '.').split(b'\0') if n}
    untracked = {n.decode('utf-8', 'surrogateescape') for n in
                 _git(repo, 'ls-files', '--others', '--exclude-standard', '-z', '--', '.').split(b'\0') if n}
    if modified & set(names):
        raise LimitationError('identity_dirty: uncommitted change to ' + ', '.join(sorted(modified & set(names))))
    if node_file and any(n == node_file or n.endswith('/' + node_file) for n in untracked):
        raise LimitationError('identity_dirty: an untracked file shadows the executed test file name')


def _regular(files: dict, names: Iterable[str]) -> list:
    rows = []
    for name in names:
        mode, oid = files[name]
        if mode not in ('100644', '100755'):
            raise LimitationError('identity_unresolved: not a regular tracked file (symlink/submodule): ' + name)
        rows.append([name, oid])
    return rows


def path_identity(repo, revision: str, paths: Iterable[str]) -> str:
    """Digest of exact Git blob IDs for declared config paths; unresolved refuses."""
    files = _tracked(repo, revision)
    names = sorted(set(paths))
    missing = [name for name in names if name not in files]
    if not names or missing:
        raise LimitationError('identity_unresolved: config path not tracked: ' + ', '.join(missing))
    _refuse_dirty(repo, revision, set(names), None)
    return sha256(canonical_json(_regular(files, names)))


def source_identity(repo, revision: str, source_paths: Iterable[str], check: str) -> str:
    """Digest of every tracked file matched by the record's declared source globs.

    Each glob must match a tracked file, and the check's test file (node id
    relative to the pytest rootdir, which may be a subdirectory) must resolve to
    exactly one matched file. Imported modules are covered by declaring them.
    """
    from known_flaky import path_matches
    files = _tracked(repo, revision)
    matched = set()
    for pattern in source_paths:
        hit = {name for name in files if path_matches(name, pattern)}
        if not hit:
            raise LimitationError('identity_unresolved: source glob matches no tracked file: ' + str(pattern))
        matched |= hit
    # The executed test file: the node id is relative to the pytest rootdir, which may be a
    # subdirectory. It must resolve to exactly one tracked file anywhere in the run tree
    # (a same-named decoy elsewhere refuses), and that file must be a declared source.
    node_file = str(check).split('::', 1)[0]
    owners = [name for name in files if name == node_file or name.endswith('/' + node_file)]
    if len(owners) != 1 or owners[0] not in matched:
        raise LimitationError('identity_unresolved: the executed test file is not exactly one declared source')
    _refuse_dirty(repo, revision, matched, node_file)
    return sha256(canonical_json(_regular(files, sorted(matched))))


def suite_observations(catalog: Catalog, *, stage: str, output: str, native_exit, identity: Mapping[str, str],
                       source_identity: Callable[[RecordState], tuple], verbosity: int | None = 2) -> tuple[list, bool]:
    """Observations for one failed suite; an unparsed nonzero exit stays blocking."""
    failures = failure_signature_details(output)
    observations = []
    for node, detail in failures.items():
        if verbosity is None or verbosity < 2:  # default-verbosity output elides silently (saferepr)
            detail = {'signature': None, 'problem': 'verbosity'}
        signature = detail['signature']
        observation = {'check': node, 'stage': stage, 'signature': signature, 'raw': 'fail',
                       'signature_problem': detail['problem'],
                       'exit': native_exit, 'executed': True, 'evidence_known': True,
                       'additional_failures': [], 'record': None}
        found = candidates(catalog, observation) if not catalog.errors and signature else []
        source = config = None
        if len(found) == 1:
            try:
                source, config = source_identity(found[0])
            except LimitationError as error:
                observation['identity_error'] = str(error)
        observation['applicability'] = {**identity, 'source': source, 'config': config}
        observations.append(observation)
    unparsed = type(native_exit) is not int or native_exit == 0 or not failures
    return observations, unparsed


def public_row(row: Mapping[str, Any], observation: Mapping[str, Any]) -> dict:
    """Privacy-safe export: identifiers and digests, no logs, paths or messages."""
    return {'check': observation.get('check'), 'stage': observation.get('stage'),
            'signature_sha256': sha256(str(observation.get('signature')).encode()),
            'disposition': row['disposition'], 'reason': row['reason'], 'raw': row['raw'],
            'exit': row['exit'], 'executed': row['executed'], 'record': row['record'],
            'revision': row['revision'], 'planning': row['planning'], 'approval': row.get('approval')}


def explain(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    """Distinct labels: pass, known accepted limitation, new failure, unverified omission."""
    lines = []
    for row in rows:
        if row['disposition'] == 'pass':
            label = 'PASS'
        elif row['disposition'] == 'accepted_limitation':
            label = ('KNOWN-LIMITATION(not-executed,approved-replacement)' if row['raw'] == 'skipped'
                     else 'KNOWN-LIMITATION') + ' %s rev %s' % (row['record'], row['revision'])
        elif row.get('raw') in {'skipped', 'unavailable'}:
            label = 'UNVERIFIED-OMISSION'
        else:
            label = 'NEW-FAILURE'
        lines.append('%s %s raw=%s exit=%s reason=%s' % (label, row.get('check') or '-', row['raw'], row['exit'],
                                                          row['reason']))
    return lines


def check_identity(repo, revision: str, check: str, config_paths: Iterable[str],
                   source_paths: Iterable[str]) -> tuple[str, str]:
    """Observed source/config identity for one record; unresolved raises."""
    return source_identity(repo, revision, source_paths, check), path_identity(repo, revision, config_paths)


class RunContext:
    """Coordinator adapter: one pinned Workflow per run; strict when unavailable.

    Built at kickoff (pin); settle_suite runs at verification and integration
    and re-reads the trusted catalog each time (Workflow.handoff).
    """

    def __init__(self, repo, *, trusted_ref: str, run_id: str, receipts: Path, config: Mapping[str, Any] | None,
                 config_paths: Iterable[str], head: str = 'HEAD', nfr_waived: Iterable[str] = (),
                 clock: Callable[[], datetime] = utcnow, spec_id: str | None = None, pin_ref: str | None = None):
        self.repo, self.trusted_ref, self.head = Path(repo), trusted_ref, head
        self.identity = environment_identity(config)
        self.config_paths = tuple(config_paths)
        self.nfr_waived = list(nfr_waived)
        self.workflow = Workflow(lambda: load_catalog(self.repo, self.trusted_ref), receipts, run_id=run_id,
                                 clock=clock, spec_id=spec_id)
        if pin_ref is None:
            self.pin = self.workflow.kickoff()
        else:  # recheck an earlier kickoff (e.g. the candidate's baseline), never re-pin now
            self.pin = self.workflow.pinned = load_catalog(self.repo, pin_ref).pin()

    @classmethod
    def for_run(cls, repo, **kwargs) -> 'RunContext | None':
        """None (strict, no new wire fields) when neither trusted nor candidate catalog exists."""
        trusted = load_catalog(repo, kwargs['trusted_ref'])
        if not trusted.present and not load_worktree_catalog(repo).present:
            return None
        return cls(repo, **kwargs)

    def candidate_authority_events(self) -> list[dict]:
        return candidate_authority_events(self.workflow.load(), load_worktree_catalog(self.repo))

    def settle_suite(self, *, stage: str, output: str, native_exit, command: str | None = None) -> dict:
        catalog = self.workflow.load()
        observations, unparsed = suite_observations(
            catalog, stage=stage, output=output, native_exit=native_exit, identity=self.identity,
            verbosity=effective_verbosity(command, cwd=self.repo),
            source_identity=lambda state: check_identity(self.repo, self.head, state.body['check'], self.config_paths,
                                                         state.body['source_paths']))
        rows = []
        for observation in observations:
            observation['nfr_waived'] = list(self.nfr_waived)
            row = self.workflow.handoff(observation, stage=stage)
            rows.append(public_row(row, observation))
        blocking = [row for row in rows if row['disposition'] == 'blocked'] + ([None] if unparsed else [])
        accepted = [row for row in rows if row['disposition'] == 'accepted_limitation']
        outcome = 'failed' if blocking else 'qualified_with_limitations' if accepted else 'failed'
        return {'outcome': outcome, 'stage': stage, 'native_exit': native_exit, 'native_result': 'failed',
                'accepted': len(accepted), 'blocking': len(blocking), 'unparsed_failure': unparsed,
                'catalog_commit': catalog.commit, 'pinned_events': self.pin.get('events'), 'rows': rows}

    @staticmethod
    def aggregate(settlements: list) -> dict:
        return {'outcome': ('qualified_with_limitations' if settlements and
                            all(s['outcome'] == 'qualified_with_limitations' for s in settlements) else 'failed'),
                'native_exit': next((s['native_exit'] for s in settlements), None),
                'accepted': sum(s['accepted'] for s in settlements),
                'blocking': sum(s['blocking'] for s in settlements),
                'rows': [row for s in settlements for row in s['rows']], 'suites': settlements}


RECEIPTS = ('reports', '_wip', 'known-limitations')
_PUBLIC_RECEIPT = ('run_id', 'spec_id', 'stage', 'at', 'check', 'disposition', 'reason', 'raw', 'exit', 'executed',
                   'record', 'revision', 'planning', 'approval', 'catalog_commit')


def receipts_path(install, run_id: str) -> Path:
    return Path(install).joinpath(*RECEIPTS) / (str(run_id) + '.jsonl')


def visible_runs(install) -> list[dict]:
    """Retained acceptance receipts for board/CLI explanation; public fields only."""
    directory = Path(install).joinpath(*RECEIPTS)
    rows = []
    for path in sorted(directory.glob('*.jsonl')) if directory.is_dir() else []:
        if path.is_symlink():
            continue
        for line in path.read_bytes().splitlines():
            try:
                receipt = json.loads(line)
            except ValueError:
                continue
            if isinstance(receipt, dict) and receipt.get('spec_id'):
                rows.append({key: receipt.get(key) for key in _PUBLIC_RECEIPT})
    return rows


def visible_for_spec(install, spec_id: str) -> dict | None:
    """None when this spec has no limitation decisions (payload unchanged)."""
    rows = [row for row in visible_runs(install) if row['spec_id'] == spec_id]
    if not rows:
        return None
    return {'decisions': rows, 'explanation': explain(rows),
            'accepted': sum(row['disposition'] == 'accepted_limitation' for row in rows),
            'blocked': sum(row['disposition'] == 'blocked' for row in rows)}


# ---------------------------------------------------------------- handoff adapters (R4)

def kickoff_decision(project_root, spec_file, trusted_ref: str, *, now: datetime | None = None) -> dict | None:
    """Kickoff: pin the trusted catalog and check the spec's planning references.

    None when there is no catalog and the spec declares no reference (strict,
    unchanged admission). Stale references keep the plan held (R5).
    """
    import yaml
    text = Path(spec_file).read_text(encoding='utf-8')
    front = yaml.safe_load(text.split('---', 2)[1]) if text.startswith('---\n') else {}
    refs = (front or {}).get('known_limitations') if isinstance(front, dict) else None
    catalog = load_catalog(project_root, trusted_ref)
    if not catalog.present and not refs:
        return None
    spec_id = str((front or {}).get('id') or Path(spec_file).stem)
    stale = stale_plan_references(catalog, {spec_id: refs if isinstance(refs, list) else [refs]},
                                  now=now or utcnow()) if refs else []
    pin = catalog.pin()
    return {'pin': {key: pin[key] for key in ('commit', 'digest', 'events', 'valid')},
            'references': len(refs) if isinstance(refs, list) else int(bool(refs)), 'stale': stale}


def candidate_authority_at(repo, trusted_ref: str, candidate_ref: str) -> list[dict]:
    """Integration: authority events a candidate revision adds over the trusted ref."""
    trusted = load_catalog(repo, trusted_ref)
    candidate = load_catalog(repo, candidate_ref)
    unavailable = [c for c in (trusted, candidate) if c.commit is None and c.errors]
    if unavailable or (not trusted.present and not candidate.present):
        return []  # unreadable Git input: the queue cannot merge it either; no hold decided here
    if trusted.errors and trusted.present:
        return [{'seq': None, 'event': 'trusted_catalog_invalid', 'id': None}]
    return candidate_authority_events(trusted, candidate)


def recheck_terminal(tests: Mapping[str, Any], *, project_root, install, run_id: str, trusted_ref: str,
                     now: datetime | None = None) -> dict:
    """Terminal closeout: qualified test evidence must still rest on parent receipts
    and on records that are current, approved and unexpired at the main ref."""
    now = now or utcnow()
    settlement = tests.get('known_limitations') if isinstance(tests, Mapping) else None
    if not isinstance(settlement, Mapping) or tests.get('status') != 'qualified_with_limitations':
        raise LimitationError('known_limitations_terminal_evidence_missing')
    commands = tests.get('commands')
    if (settlement.get('outcome') != 'qualified_with_limitations' or type(settlement.get('blocking')) is not int
            or settlement['blocking'] != 0 or type(settlement.get('native_exit')) is not int
            or settlement['native_exit'] == 0 or not isinstance(commands, list) or not commands
            or not all(isinstance(c, Mapping) and type(c.get('exit_code')) is int for c in commands)
            or all(c['exit_code'] == 0 for c in commands)):
        raise LimitationError('known_limitations_terminal_not_qualified')
    rows = settlement.get('rows')
    if not isinstance(rows, list) or not rows or any(r.get('disposition') != 'accepted_limitation' for r in rows):
        raise LimitationError('known_limitations_terminal_not_qualified')
    receipts = {(r.get('check'), r.get('record'), r.get('revision'))
                for r in Workflow(lambda: None, receipts_path(install, run_id), run_id=run_id).original_receipts()
                if r.get('run_id') == run_id and r.get('disposition') == 'accepted_limitation'}
    catalog = load_catalog(project_root, trusted_ref)
    for row in rows:
        if (row.get('check'), row.get('record'), row.get('revision')) not in receipts:
            raise LimitationError('known_limitations_terminal_parent_receipt_missing')
        state = None if catalog.errors else catalog.records.get(row.get('record'))
        if (state is None or state.status != 'approved' or state.revision != row.get('revision')
                or not now < parse_time(state.expires)):
            raise LimitationError('known_limitations_terminal_current_main_record')
    return {'rechecked': len(rows), 'catalog_commit': catalog.commit}


# ---------------------------------------------------------------- effective pytest verbosity (r3)

_VALUE_SHORT = set('kmcpoWrn')  # short options whose value follows (attached or as next token)
_VALUE_LONG = {'--rootdir', '--basetemp', '--tb', '--junitxml', '--junit-xml', '--confcutdir', '--deselect', '--ignore',
               '--ignore-glob', '--maxfail', '--durations', '--log-level', '--log-file', '--import-mode', '--color',
               '--capture', '--override-ini', '--pyargs', '--dist', '--numprocesses', '--config-file', '--verbosity'}


def _count_verbosity(tokens, start: int = 0) -> int:
    level, skip = start, False
    for index, token in enumerate(tokens):
        if skip:
            skip = False
            continue
        if token == '--verbose':
            level += 1
        elif token == '--quiet':
            level -= 1
        elif token.startswith('--verbosity='):
            level = int(token.split('=', 1)[1])
        elif token == '--verbosity':
            level = int(tokens[index + 1]) if index + 1 < len(tokens) else level
            skip = True
        elif token in _VALUE_LONG:
            skip = True
        elif token.startswith('-') and not token.startswith('--') and len(token) > 1:
            for position, char in enumerate(token[1:]):
                if char == 'v':
                    level += 1
                elif char == 'q':
                    level -= 1
                elif char in _VALUE_SHORT:
                    skip = position == len(token) - 2  # value is the next token when nothing is attached
                    break
    return level


def _ini_addopts(directory: Path, explicit: str | None) -> list:
    """addopts of the ini file pytest would use (closest of pytest.ini/pyproject/tox/setup.cfg)."""
    import configparser
    import tomllib
    def read(path):
        if path.name == 'pyproject.toml':
            options = tomllib.loads(path.read_text()).get('tool', {}).get('pytest', {}).get('ini_options')
            if options is None:
                return None
            value = options.get('addopts', '')
            return value if isinstance(value, list) else shlex.split(str(value))
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(path.read_text())
        section = {'pytest.ini': 'pytest', 'tox.ini': 'pytest', 'setup.cfg': 'tool:pytest'}.get(path.name, 'pytest')
        if not parser.has_section(section):
            return [] if path.name == 'pytest.ini' else None
        return shlex.split(parser.get(section, 'addopts', fallback=''))
    if explicit is not None:
        path = Path(explicit) if Path(explicit).is_absolute() else directory / explicit
        return [] if str(path) == os.devnull or not path.is_file() else (read(path) or [])
    for folder in [directory, *directory.parents]:
        for name in ('pytest.ini', 'pyproject.toml', 'tox.ini', 'setup.cfg'):
            path = folder / name
            if path.is_file():
                found = read(path)
                if found is not None:
                    return found
    return []


def effective_verbosity(command, *, cwd, env=None) -> int | None:
    """Net pytest verbosity of a configured test command, or None when unknowable.

    Counts ini addopts, then PYTEST_ADDOPTS, then argv (pytest's own order). A
    command that does not invoke pytest directly (a wrapper script) is unknowable:
    signatures then refuse instead of trusting elided default-verbosity output.
    """
    import shlex as _shlex
    if not isinstance(command, str) or not command.strip():
        return None
    env = os.environ if env is None else env
    try:
        tokens = _shlex.split(command)
        directory = Path(cwd)
        start = None
        for index, token in enumerate(tokens):
            if token == 'cd' and index + 1 < len(tokens) and start is None:
                directory = directory / tokens[index + 1]
            if token.rsplit('/', 1)[-1] in ('pytest', 'py.test'):  # 'pytest', '/x/bin/pytest', 'python -m pytest'
                start = index + 1
                break
        if start is None:
            return None
        argv = []
        for token in tokens[start:]:
            if token in ('&&', '||', ';', '|'):
                break
            argv.append(token)
        explicit = None
        for index, token in enumerate(argv):
            if token in ('-c', '--config-file') and index + 1 < len(argv):
                explicit = argv[index + 1]
            elif token.startswith('--config-file='):
                explicit = token.split('=', 1)[1]
        addopts = _ini_addopts(directory, explicit)
        return _count_verbosity([*addopts, *_shlex.split(env.get('PYTEST_ADDOPTS', '')), *argv])
    except (ValueError, OSError, IndexError):
        return None
