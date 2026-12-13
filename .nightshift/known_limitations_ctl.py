#!/usr/bin/env python3
"""SPEC-NS-KIT-271 CLI: list/show/propose/approve/review/revoke/supersede,
validate a candidate catalog, explain a run's dispositions and list stale
planning references.

Mutations append to the working-tree catalog only. Approval authority takes
effect when the owner's event reaches the trusted ref (main); candidate
branches can propose, never authorize (see 'validate --baseline').
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import known_limitations as kl  # noqa: E402


def _catalog(args):
    if getattr(args, 'worktree', False):
        return kl.load_worktree_catalog(args.root)
    return kl.load_catalog(args.root, args.trusted_ref)


def _time(value: str) -> datetime:
    return kl.parse_time(value)


def _emit(args, payload, lines):
    print(json.dumps(payload, indent=1, sort_keys=True) if args.json else '\n'.join(lines))


def cmd_list(args):
    catalog = _catalog(args)
    rows = [{'id': s.id, 'revision': s.revision, 'status': s.status, 'check': s.body['check'],
             'stage': s.body['stage'], 'category': s.body['category'], 'expires': s.expires}
            for s in sorted(catalog.records.values(), key=lambda s: s.id)]
    _emit(args, {'source': catalog.source, 'commit': catalog.commit, 'present': catalog.present,
                 'errors': list(catalog.errors), 'records': rows},
          ['%(id)s rev %(revision)s %(status)s %(check)s [%(stage)s] %(category)s expires=%(expires)s' % row
           for row in rows] + ['ERROR ' + e for e in catalog.errors] or ['(no known limitations)'])
    return 1 if catalog.errors else 0


def cmd_show(args):
    catalog = _catalog(args)
    state = catalog.records.get(args.id)
    if state is None:
        print('unknown record ' + args.id, file=sys.stderr)
        return 1
    view = state.view()
    _emit(args, view, [json.dumps(view, indent=1, sort_keys=True)])
    return 0


def _mutate(args, function, **kwargs):
    try:
        event = function(args.root, args.id, **kwargs)
    except kl.LimitationError as error:
        print('refused: ' + str(error), file=sys.stderr)
        return 2
    _emit(args, event, ['%s %s rev %s by %s (seq %s); commit to the trusted ref for it to take effect'
                        % (event['event'], event['id'], event['revision'], event['actor'], event['seq'])])
    return 0


def cmd_propose(args):
    try:
        body = json.loads(Path(args.record).read_text())
    except (OSError, ValueError) as error:
        print('refused: unreadable record JSON: ' + str(error), file=sys.stderr)
        return 2
    return _mutate(args, kl.propose, body=body, actor=args.actor)


def cmd_approve(args):
    return _mutate(args, kl.approve, actor=args.actor, expires=_time(args.expires), reference=args.reference)


def cmd_review(args):
    return _mutate(args, kl.review, actor=args.actor, expires=_time(args.expires), reference=args.reference)


def cmd_revoke(args):
    return _mutate(args, kl.revoke, actor=args.actor, reason=args.reason)


def cmd_supersede(args):
    return _mutate(args, kl.supersede, actor=args.actor, reason=args.reason, superseded_by=args.by)


def cmd_validate(args):
    """Edit validation; with --baseline, refuse candidate-added authority events."""
    worktree = kl.load_worktree_catalog(args.root)
    problems = list(worktree.errors)
    added = []
    if args.baseline:
        baseline = kl.load_catalog(args.root, args.baseline)
        if baseline.errors and baseline.present:
            problems.extend('baseline: ' + e for e in baseline.errors)
        else:
            added = kl.candidate_authority_events(baseline, worktree)
            problems.extend('candidate authority event refused: %(event)s %(id)s' % row for row in added)
    _emit(args, {'valid': not problems, 'problems': problems, 'candidate_authority_events': added},
          ['valid' if not problems else 'INVALID'] + problems)
    return 0 if not problems else 1


def cmd_explain(args):
    data = json.loads(Path(args.settlement).read_text())
    settlement = data.get('known_limitations', data)
    rows = settlement.get('rows') or []
    lines = ['outcome=%s native_exit=%s accepted=%s blocking=%s' % (
        settlement.get('outcome'), settlement.get('native_exit'), settlement.get('accepted'),
        settlement.get('blocking'))] + kl.explain(rows)
    _emit(args, settlement, lines)
    return 0


def _spec_plans(specs_dir: Path) -> dict:
    import yaml
    plans = {}
    for path in sorted(specs_dir.glob('*.md')):
        text = path.read_text(errors='replace')
        if not text.startswith('---\n'):
            continue
        try:
            front = yaml.safe_load(text.split('---', 2)[1]) or {}
        except yaml.YAMLError:
            continue
        refs = front.get('known_limitations') if isinstance(front, dict) else None
        if refs:
            plans[str(front.get('id') or path.stem)] = refs if isinstance(refs, list) else [refs]
    return plans


def cmd_plans(args):
    catalog = _catalog(args)
    plans = _spec_plans(Path(args.specs))
    stale = kl.stale_plan_references(catalog, plans, now=kl.utcnow())
    _emit(args, {'plans': plans, 'stale': stale},
          ['%(spec_id)s -> %(record)s rev %(revision)s REVIEW: %(reasons)s' % row for row in stale]
          or ['%d planning reference(s), none stale' % sum(len(v) for v in plans.values())])
    return 1 if stale else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--root', default='.', help='project Git repository root')
    parser.add_argument('--trusted-ref', default='main', help='trusted ref for authority reads')
    parser.add_argument('--json', action='store_true')
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('list', 'show', 'plans'):
        p = sub.add_parser(name)
        p.add_argument('--worktree', action='store_true', help='read the working tree (no authority)')
        if name == 'show':
            p.add_argument('id')
        if name == 'plans':
            p.add_argument('--specs', required=True, help='spec directory to scan')
    p = sub.add_parser('propose'); p.add_argument('id'); p.add_argument('--record', required=True)
    p.add_argument('--actor', required=True)
    for name in ('approve', 'review'):
        p = sub.add_parser(name); p.add_argument('id'); p.add_argument('--actor', required=True)
        p.add_argument('--expires', required=True); p.add_argument('--reference', required=True)
    p = sub.add_parser('revoke'); p.add_argument('id'); p.add_argument('--actor', required=True)
    p.add_argument('--reason', required=True)
    p = sub.add_parser('supersede'); p.add_argument('id'); p.add_argument('--actor', required=True)
    p.add_argument('--reason', required=True); p.add_argument('--by', required=True)
    p = sub.add_parser('validate'); p.add_argument('--baseline')
    p = sub.add_parser('explain'); p.add_argument('settlement')
    args = parser.parse_args(argv)
    try:
        return globals()['cmd_' + args.command](args)
    except kl.LimitationError as error:
        print('refused: ' + str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
