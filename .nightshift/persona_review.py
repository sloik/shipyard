"""SPEC287: bounded persona review over the existing append-only finding ledger.

The controller owns slot labels and approved class rules. Git snapshots establish
which declared literal instances were inspected, not semantic completeness of a
class, human identity, or independent verifier acceptance. No scheduler/store or
verifier repair allowance is introduced here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from typing import Mapping

import findings_ledger as ledger
from recovery_convergence import RepairRoute

MODES = ('full', 'diff')
ACTIONS = ('accept', 'patch', 'rethink', 'full_clearance', 'stalled')
MAX_PATCH_ROUNDS = 2
STALL_AFTER = 5
MAX_FILES = 256
MAX_INSTANCES = 4096
MAX_BLOB_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
SHA = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')
DIGEST = re.compile(r'[0-9a-f]{64}')


class PersonaReviewError(ValueError):
    pass


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    allow_nan=False).encode()).hexdigest()


def require_review_mode(*, actor_role, round_number, review_mode):
    if actor_role == 'verifier':
        if type(review_mode) is not str or review_mode != 'full':
            raise PersonaReviewError('persona_verifier_diff_only_refused')
        return
    if (actor_role != 'persona' or type(round_number) is not int or round_number < 1
            or type(review_mode) is not str or review_mode not in MODES):
        raise PersonaReviewError('persona_review_mode_invalid')
    if round_number == 1 and review_mode != 'full':
        raise PersonaReviewError('persona_first_round_requires_full')


def validate_persona_policy(*, rethink_after_round=2, class_rules=None):
    if type(rethink_after_round) is not int or rethink_after_round != MAX_PATCH_ROUNDS:
        raise PersonaReviewError('persona_rethink_policy_invalid')
    rules = {} if class_rules is None else class_rules
    if not isinstance(rules, Mapping) or len(rules) > 64:
        raise PersonaReviewError('persona_class_rules_invalid')
    for name, rule in rules.items():
        if (not isinstance(name, str) or not name.strip() or len(name) > 512
                or not isinstance(rule, Mapping) or set(rule) != {'literal'}
                or not isinstance(rule['literal'], str) or not rule['literal']
                or len(rule['literal']) > 1024 or any(char in rule['literal'] for char in ('\n', '\r', '\x00'))):
            raise PersonaReviewError('persona_class_rules_invalid')
    return dict(rules)


def decide_persona_action(*, round_number, required_open, review_mode, rethink_after_round=2):
    require_review_mode(actor_role='persona', round_number=round_number, review_mode=review_mode)
    if type(rethink_after_round) is not int or rethink_after_round != MAX_PATCH_ROUNDS:
        raise PersonaReviewError('persona_rethink_policy_invalid')
    if type(required_open) is not int or required_open < 0:
        raise PersonaReviewError('persona_required_count_invalid')
    if round_number > STALL_AFTER:
        return 'stalled'
    if required_open == 0:
        return 'accept' if review_mode == 'full' else 'full_clearance'
    return 'rethink' if round_number >= rethink_after_round else 'patch'


def _git(root, *args, binary=False):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    result = subprocess.run(['git', '-C', str(root), *args], env=env,
                            capture_output=True, text=not binary, timeout=10)
    if result.returncode:
        raise PersonaReviewError('persona_source_unavailable')
    return result.stdout if binary else result.stdout.strip()


def _pin(root, value):
    if not isinstance(value, str) or not value or value.startswith('-'):
        raise PersonaReviewError('persona_source_unavailable')
    pinned = _git(root, 'rev-parse', '--verify', '--end-of-options', value + '^{commit}')
    if not SHA.fullmatch(pinned):
        raise PersonaReviewError('persona_source_unavailable')
    return pinned


def _path(value):
    if (not isinstance(value, str) or not value or value.startswith('/') or '\\' in value
            or any(ord(char) < 32 for char in value) or str(PurePosixPath(value)) != value
            or any(part in ('.', '..') for part in value.split('/'))):
        raise PersonaReviewError('persona_location_invalid')
    return value


def _blob(root, head, path, *, remaining=None):
    path = _path(path)
    entry = _git(root, 'ls-tree', '-z', head, '--', path, binary=True)
    if not entry:
        return None  # deleted in this immutable snapshot
    parts = entry.rstrip(b'\0').split(b'\t', 1)
    if len(parts) != 2 or parts[1].decode('utf-8') != path:
        raise PersonaReviewError('persona_source_unavailable')
    mode, kind, oid = parts[0].split()
    if mode not in (b'100644', b'100755') or kind != b'blob':
        raise PersonaReviewError('persona_source_not_regular')
    size = int(_git(root, 'cat-file', '-s', oid.decode()))
    if size > MAX_BLOB_BYTES or (remaining is not None and size > remaining):
        raise PersonaReviewError('persona_source_budget_exceeded')
    raw = _git(root, 'cat-file', 'blob', oid.decode(), binary=True)
    if len(raw) != size:
        raise PersonaReviewError('persona_source_unavailable')
    return raw


def capture_class_instances(repo_root, *, baseline, head, class_rules, classes):
    """Capture declared literal matches in actual changed regular UTF-8 blobs.

    The parent supplies rules from approved committed config, never the report.
    A literal inventory proves coverage of that rule only, not all possible
    semantic instances of an arbitrarily named class.
    """
    if Path(_git(repo_root, 'rev-parse', '--show-toplevel')).resolve() != Path(repo_root).resolve():
        raise PersonaReviewError('persona_repository_root_required')
    base, at = _pin(repo_root, baseline), _pin(repo_root, head)
    if not isinstance(class_rules, Mapping):
        raise PersonaReviewError('persona_class_rules_invalid')
    selected = sorted(set(classes))
    literals = {}
    for name in selected:
        rule = class_rules.get(name)
        if (not isinstance(name, str) or not name.strip() or not isinstance(rule, Mapping)
                or set(rule) != {'literal'} or not isinstance(rule.get('literal'), str)
                or not rule['literal'] or len(rule['literal']) > 1024 or '\n' in rule['literal']):
            raise PersonaReviewError('persona_class_rule_missing_or_invalid')
        literals[name] = rule['literal']
    paths = [part.decode('utf-8') for part in _git(repo_root, 'diff', '--no-ext-diff', '--name-only', '--no-renames',
             '-z', base, at, '--', binary=True).split(b'\0') if part]
    if len(paths) > MAX_FILES:
        raise PersonaReviewError('persona_source_budget_exceeded')
    result = {name: [] for name in selected}
    total = 0
    for path in sorted(set(paths)):
        raw = _blob(repo_root, at, path, remaining=MAX_TOTAL_BYTES - total)
        if raw is None:
            continue
        total += len(raw)
        if total > MAX_TOTAL_BYTES:
            raise PersonaReviewError('persona_source_budget_exceeded')
        try:
            if b'\x00' in raw:
                raise UnicodeError('binary source')
            lines = raw.decode('utf-8').splitlines()
        except UnicodeError as error:
            raise PersonaReviewError('persona_source_not_utf8') from error
        for line_number, line in enumerate(lines, 1):
            for name, literal in literals.items():
                start = 0
                while (column := line.find(literal, start)) >= 0:
                    if sum(len(items) for items in result.values()) >= MAX_INSTANCES:
                        raise PersonaReviewError('persona_source_budget_exceeded')
                    location = {'path': path, 'line': line_number, 'column': column + 1,
                                'code_sha256': hashlib.sha256(raw).hexdigest()}
                    result[name].append({**location, 'instance_digest': _hash(location)})
                    start = column + max(1, len(literal))
    return {'baseline': base, 'head': at, 'instances': result}


def validate_class_fixes(repo_root, *, baseline, head, class_rules, fixes):
    if not isinstance(fixes, list):
        raise PersonaReviewError('persona_fixes_invalid')
    checked, seen = {}, set()
    for fix in fixes:
        if (not isinstance(fix, Mapping) or set(fix) != {'finding_class', 'review_head', 'instances'}
                or not isinstance(fix['finding_class'], str) or fix['finding_class'] in seen
                or not isinstance(fix['instances'], list)):
            raise PersonaReviewError('persona_fixes_invalid')
        name = fix['finding_class']
        seen.add(name)
        before = capture_class_instances(repo_root, baseline=baseline, head=fix['review_head'],
                                        class_rules=class_rules, classes=[name])
        actual = before['instances'][name]
        if not actual or _hash(sorted(fix['instances'], key=_hash)) != _hash(sorted(actual, key=_hash)):
            raise PersonaReviewError('persona_class_instances_incomplete')
        after = capture_class_instances(repo_root, baseline=baseline, head=head,
                                       class_rules=class_rules, classes=[name])
        if after['instances'][name]:
            raise PersonaReviewError('persona_class_instances_remaining')
        checked[name] = {'review_head': before['head'], 'inventory_sha256': _hash(before),
                         'cleared_head': after['head'], 'instances': actual}
    return checked


def _observations(repo_root, head, report):
    if (not isinstance(report, Mapping) or not isinstance(report.get('issues'), list)
            or report.get('final_assessment') not in ('pass', 'pass_with_warnings', 'fail')):
        raise PersonaReviewError('persona_report_invalid')
    result, ids, total = [], set(), 0
    if len(report['issues']) > 256:
        raise PersonaReviewError('persona_report_invalid')
    for issue in report['issues']:
        if (not isinstance(issue, Mapping) or not isinstance(issue.get('finding_id'), str)
                or not issue['finding_id'].strip() or issue['finding_id'] in ids
                or not isinstance(issue.get('finding_class'), str) or not issue['finding_class'].strip()
                or issue['finding_class'] == 'unclassified' or not isinstance(issue.get('severity'), str)
                or issue['severity'] not in ledger.SEVERITIES
                or not isinstance(issue.get('location'), Mapping)
                or set(issue['location']) != {'path', 'line'} or type(issue['location']['line']) is not int
                or issue['location']['line'] < 1):
            raise PersonaReviewError('persona_finding_class_or_location_invalid')
        ids.add(issue['finding_id'])
        location = dict(issue['location'])
        raw = _blob(repo_root, head, location['path'], remaining=MAX_TOTAL_BYTES - total)
        if raw is None or location['line'] > len(raw.splitlines()):
            raise PersonaReviewError('persona_location_invalid')
        total += len(raw)
        if total > MAX_TOTAL_BYTES:
            raise PersonaReviewError('persona_source_budget_exceeded')
        result.append({'finding_id': issue['finding_id'], 'class': issue['finding_class'],
                       'severity': issue['severity'], 'location_digest': _hash(location),
                       'code_sha256': hashlib.sha256(raw).hexdigest()})
    return result


def record_persona_round(path, repo_root, report, *, spec, run_id, baseline, head, persona,
                         source_identity, actor, round_number, review_mode='full',
                         class_rules=None, fixes=None, rethink_after_round=2):
    """Serialize one source-bound decision and findings in the existing ledger.

    A full-clearance observation may follow a clean diff observation in the same
    logical round/head. Only a full literal pass with no required open findings
    accepts. Replays bind the original request; conflicting replays are refused.
    """
    require_review_mode(actor_role='persona', round_number=round_number, review_mode=review_mode)
    class_rules = validate_persona_policy(rethink_after_round=rethink_after_round, class_rules=class_rules)
    ledger._spec(spec)
    ledger._text(run_id, 'run_id')
    ledger._text(persona, 'persona')
    ledger._text(source_identity, 'source_identity')
    ledger._text(actor, 'actor')
    if ledger._identity(source_identity) == ledger._identity(actor):
        raise PersonaReviewError('persona_controller_is_raiser')
    if not isinstance(report, Mapping) or report.get('spec_id') != spec:
        raise PersonaReviewError('persona_spec_mismatch')
    base, at = _pin(repo_root, baseline), _pin(repo_root, head)
    observations = _observations(repo_root, at, report)
    fixes = [] if fixes is None else fixes
    checked = validate_class_fixes(repo_root, baseline=base, head=at,
                                  class_rules={} if class_rules is None else class_rules, fixes=fixes)
    source = 'persona:' + persona
    common = {'spec': spec, 'run_id': run_id, 'head': at, 'source': source,
              'source_identity': source_identity, 'actor': actor, 'round': round_number}
    request = _hash({'report': report, 'fixes': fixes, 'rules': class_rules, 'baseline': base,
                     'head': at, 'source': source, 'source_identity': source_identity,
                     'actor': actor, 'round': round_number, 'mode': review_mode,
                     'rethink_after_round': rethink_after_round})
    decision = {}

    def build(rows):
        nonlocal decision
        history = [row for row in rows if row['event'] == 'persona_round' and row['spec'] == spec
                   and row.get('run_id') == run_id and row['source'] == source]
        same = [row for row in history if row['round'] == round_number and row['review_mode'] == review_mode]
        if same:
            if len(same) != 1 or same[0]['request_sha256'] != request:
                raise PersonaReviewError('persona_round_replay_conflict')
            decision = same[0]
            return [decision]
        if any(row['round'] > round_number for row in history):
            raise PersonaReviewError('persona_round_regressed')
        prior = {row['round'] for row in history if row['round'] < round_number}
        if prior != set(range(1, round_number)):
            raise PersonaReviewError('persona_round_history_incomplete')
        peer = [row for row in history if row['round'] == round_number]
        if peer and (review_mode != 'full' or len(peer) != 1 or peer[0]['action'] != 'full_clearance'
                     or peer[0]['head'] != at):
            raise PersonaReviewError('persona_full_clearance_head_or_order_mismatch')
        if any(row['action'] == 'accept' for row in history):
            raise PersonaReviewError('persona_review_already_cleared')
        known = {(item['class'], item['location_digest']): item for row in history for item in row['observations']}
        additions, suppressed = [], 0
        latest = ledger._fold(rows)['latest']
        for item in observations:
            previous = known.get((item['class'], item['location_digest']))
            old = latest.get((spec, item['finding_id']))
            if previous is not None and previous['finding_id'] != item['finding_id']:
                raise PersonaReviewError('persona_finding_identity_changed')
            if old is not None and old['class'] != item['class']:
                raise PersonaReviewError('persona_finding_identity_changed')
            if previous is not None and previous['code_sha256'] == item['code_sha256']:
                suppressed += 1
                if old is not None and ledger.SEVERITIES[item['severity']] > ledger.SEVERITIES[old['severity']]:
                    additions.append({**common, 'event': 'finding', 'finding_id': old['finding_id'],
                        'source_identity': old['source_identity'], 'severity': item['severity'],
                        'class': item['class'], 'disposition': 'open'})
                continue
            additions.append({**common, 'event': 'finding', 'finding_id': item['finding_id'],
                              'source_identity': old['source_identity'] if old else source_identity,
                              'severity': item['severity'], 'class': item['class'], 'disposition': 'open'})
        for old in latest.values():
            if old['spec'] != spec or old['source'] != source or old['disposition'] != 'open' or old['class'] not in checked:
                continue
            if old['finding_id'] in {item['finding_id'] for item in observations}:
                raise PersonaReviewError('persona_fix_still_reported')
            fix = checked[old['class']]
            prior_observations = [item for row in rows if row['event'] == 'persona_round'
                and row['spec'] == spec and row['source'] == source and row['head'] == fix['review_head']
                for item in row['observations'] if item['finding_id'] == old['finding_id']]
            covered = {(_hash({'path': item['path'], 'line': item['line']}), item['code_sha256'])
                       for item in fix['instances']}
            if ((old['head'] != fix['review_head'] and not prior_observations)
                    or any((item['location_digest'], item['code_sha256']) not in covered for item in prior_observations)):
                raise PersonaReviewError('persona_fix_review_head_mismatch')
            additions.append({**common, 'event': 'finding', 'finding_id': old['finding_id'],
                              'source_identity': old['source_identity'],
                              'severity': old['severity'], 'class': old['class'], 'disposition': 'fixed'})
        folded = ledger._fold([*rows, *(ledger.validate_record(row) for row in additions)])
        required = sum(row['spec'] == spec and row['source'] == source and row['disposition'] == 'open'
                       and row['severity'] in ('CRITICAL', 'WARNING') for row in folded['latest'].values())
        # A declared failed review cannot be promoted by omitting its findings.
        if report['final_assessment'] == 'fail':
            required = max(1, required)
        action = decide_persona_action(round_number=round_number, required_open=required,
                                       review_mode=review_mode, rethink_after_round=rethink_after_round)
        decision = {**common, 'event': 'persona_round', 'review_mode': review_mode,
                    'result': 'pass' if required == 0 else 'fail', 'action': action,
                    'suppressed_repeats': suppressed, 'observations': observations,
                    'class_coverage_sha256': _hash(checked), 'review_base': base, 'request_sha256': request}
        if action == 'rethink':
            decision['route'] = RepairRoute.FRESH_SPECIALIST.value
        return [*additions, decision]

    persisted = ledger.append_derived(Path(path), build)
    decision = persisted[-1]
    return {**decision, 'rethink_brief': ({'route': RepairRoute.FRESH_SPECIALIST.value,
            'reason': 'persona_round_limit', 'next_round': round_number + 1,
            'review_surface': 'full', 'preserve_existing_work': True} if decision['action'] == 'rethink' else None)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--ledger', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--spec', required=True)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--baseline', required=True)
    parser.add_argument('--head', required=True)
    parser.add_argument('--kit-relative', default='.nightshift')
    parser.add_argument('--main-branch', default='main')
    parser.add_argument('--persona', required=True)
    parser.add_argument('--source-identity', required=True)
    parser.add_argument('--actor', required=True)
    parser.add_argument('--round', required=True, type=int)
    parser.add_argument('--review-mode', choices=MODES, default='full')
    parser.add_argument('--fixes', type=Path)
    args = parser.parse_args(argv)
    try:
        from config_migrations import load_config_documents, merge_config_documents
        base = _pin(args.repo, args.baseline)
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]*', args.main_branch):
            raise PersonaReviewError('persona_source_unavailable')
        approved = _pin(args.repo, 'refs/heads/' + args.main_branch)
        raw = _blob(args.repo, approved, _path(args.kit_relative + '/config.yaml'))
        config = merge_config_documents(load_config_documents(raw.decode())) if raw is not None else {}
        review = config.get('review', {})
        if not isinstance(review, Mapping):
            raise PersonaReviewError('persona_review_config_invalid')
        ledger_path = args.ledger if args.ledger.is_absolute() else args.repo.resolve() / args.ledger
        decision = record_persona_round(ledger_path, args.repo, json.loads(args.report.read_text()),
            spec=args.spec, run_id=args.run_id, baseline=base, head=args.head, persona=args.persona,
            source_identity=args.source_identity, actor=args.actor, round_number=args.round,
            review_mode=args.review_mode, class_rules=review.get('finding_class_rules', {}),
            fixes=json.loads(args.fixes.read_text()) if args.fixes else [],
            rethink_after_round=review.get('persona_rethink_after_round', 2))
    except (ValueError, OSError, TypeError, KeyError, subprocess.SubprocessError) as error:
        print(json.dumps({'outcome': 'refused', 'reason': str(error)}))
        return 2
    print(json.dumps(decision, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
