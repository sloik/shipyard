"""SPEC285: change-derived risk; this module grants no acceptance authority.

The parent supplies pinned diff/scope inputs and board-owned clean-run evidence.
Runtime consumers must obtain those inputs from committed source and the actual
ledger, not author fields. Structural gates remain mandatory at every tier.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import PurePosixPath
import re
from typing import Mapping

from scope_guard import _glob_match

TIERS = ('low', 'medium', 'high')
STRUCTURAL_GATES = ('fresh_independent_verifier', 'red_proof_binding',
                    'evidence_gate', 'integrity_verification')
DEFAULT_SENSITIVE_PATHS = (
    '**/LOOP.md', '**/BOOTSTRAP.md', '**/ORCHESTRATOR.md', '**/HUMAN-REVIEW.md',
    '**/SPEC-GUIDE.md', '**/GIT.md', '**/AGENTS.md', '**/CLAUDE.md',
    '**/REVIEW.md', '**/WATCHER.md', '**/LOOP-DOMAIN-MAP.md',
    '**/Skills/**', '**/skills/**', '**/guides/**', '**/hooks/**',
    '**/.github/workflows/**', '**/.gitlab-ci.yml', '**/Jenkinsfile',
    '**/.circleci/**', '**/.buildkite/**', '**/azure-pipelines.yml',
    '**/validators/**', '**/*validator*.py',
    '**/release-manifest*.json', '**/release*.py', '**/validate*.py',
    '**/verification_report.py', '**/red_proof.py', '**/scope_guard.py',
    '**/risk_tier.py', '**/deployment_tiers.py', '**/confidence_gate.py',
    '**/verify_cli.py', '**/suite_lanes.py', '**/persona_review.py', '**/findings_ledger.py',
    '**/status_store.py', '**/spec_artifacts.py', '**/nightshift_coordinator.py', '**/parallel_executor.py',
    '**/config.yaml', '**/config-reference.yaml', '**/config_migrations.py',
)
DOC_SUFFIXES = frozenset({'.md', '.rst', '.txt', '.adoc'})
CODE_SUFFIXES = frozenset({'.py', '.pyi', '.sh', '.bash', '.zsh', '.swift', '.m', '.mm',
    '.h', '.c', '.cpp', '.rs', '.go', '.js', '.jsx', '.ts', '.tsx', '.css', '.scss',
    '.html', '.json', '.yaml', '.yml', '.toml', '.xml', '.sql', '.kt', '.java',
    '.rb', '.php', '.cs', '.tla', '.cfg', '.plist', '.strings', '.xcstrings'})


@dataclass(frozen=True)
class CleanRunHistory:
    """Parent observation: count is a bounded lower bound; digest binds ledger + durable prefix.

    This is not a spec field, actor authentication or a signed authority token.
    """
    board: str
    consecutive_clean_runs: int
    ledger_sha256: str


@dataclass(frozen=True)
class RiskDecision:
    tier: str
    reasons: tuple[str, ...]
    head: str
    board: str
    input_sha256: str

    @property
    def structural_gates(self) -> tuple[str, ...]:
        return STRUCTURAL_GATES

    @property
    def independent_passes(self) -> int:
        return 2 if self.tier == 'high' else 1

    def review_policy(self, *, deployment: str | None = None,
                      confidence_escalation: bool = False) -> dict:
        """Compose strictness; never resolve an existing deployment/confidence hold."""
        return {'tier': self.tier, 'head': self.head,
            'structural_gates': list(self.structural_gates),
            'independent_passes': self.independent_passes,
            'adversarial_second_pass': self.tier == 'high',
            'owner_signoff': self.tier == 'high',
            'evidence_read_acknowledgement': self.tier == 'high',
            'existing_escalation_path': self.tier != 'low' or confidence_escalation,
            'on_completion': 'authorize' if (self.tier == 'high' or confidence_escalation
                or deployment not in (None, 'auto_merge')) else deployment,
            'binding': {'head': self.head, 'tier': self.tier, 'input_sha256': self.input_sha256}}


def _portable(value, *, pattern=False):
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    if any(ord(c) < 32 for c in value) or any(c in value for c in '\\:$`{}'):
        return False
    if value.startswith(('/', '~')) or '//' in value:
        return False
    if any(part in ('', '.', '..') for part in value.split('/')):
        return False
    if not pattern and any(c in value for c in '*?[]'):
        return False
    # The shared scope matcher does not interpret bracket expressions; do not
    # let an apparent glob silently mean a different scope.
    return '[' not in value and ']' not in value


def _risk_config_block(config):
    """Shared optional-block validation; runtime and authoring use identical reasons."""
    reasons = []
    block = {} if config is None else config
    if not isinstance(block, Mapping) or set(block) - {'enable_low', 'clean_runs_required', 'sensitive_paths'}:
        reasons.append('risk_config_malformed')
        block = {}
    sensitive = block.get('sensitive_paths', [])
    if not isinstance(sensitive, list) or not all(_portable(p, pattern=True) for p in sensitive):
        reasons.append('sensitive_paths_malformed')
        sensitive = []
    enabled = block.get('enable_low', False)
    if type(enabled) is not bool:
        reasons.append('risk_config_malformed')
    required = block.get('clean_runs_required')
    if required is not None and (type(required) is not int or required < 1):
        reasons.append('clean_threshold_malformed')
    elif enabled is True and required is None:
        reasons.append('clean_threshold_missing')
    return block, tuple(dict.fromkeys(reasons))


def risk_configuration_findings(config):
    """Optional absence preserves medium defaults; malformed presence is an error."""
    if not isinstance(config, Mapping):
        return ['risk_tiers: risk_config_malformed']
    if 'risk_tiers' not in config:
        return []
    if config['risk_tiers'] is None:
        return ['risk_tiers: risk_config_malformed']
    _, reasons = _risk_config_block(config['risk_tiers'])
    return ['risk_tiers: ' + reason for reason in reasons]


def derive_risk_tier(*, head: str, board: str, scope_write, changed_paths,
                     config: Mapping | None = None, floor: str | None = None,
                     author_tier=None, clean_history: CleanRunHistory | None = None) -> RiskDecision:
    """One deterministic derivation for each pinned head and complete changed-path plan.

    No omission produces low. Sensitive defaults are additive to the owner's
    list; configuring an empty list cannot disable protocol sensitivity.
    """
    reasons = []
    inputs = {'head': head, 'board': board, 'scope_write': scope_write,
              'changed_paths': changed_paths, 'config': config, 'floor': floor,
              'clean_history': (vars(clean_history) if isinstance(clean_history, CleanRunHistory)
                                else clean_history)}
    try:
        encoded = json.dumps(inputs, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        digest = hashlib.sha256(encoded).hexdigest()
    except (ValueError, TypeError):
        digest = hashlib.sha256(b'unreadable-risk-input').hexdigest()
        reasons.append('path_plan_unreadable')
    if not isinstance(head, str) or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', head):
        reasons.append('head_unpinned')
    if not isinstance(board, str) or not board.strip():
        reasons.append('board_identity_missing')
    if not isinstance(scope_write, list) or not scope_write:
        reasons.append('path_plan_missing')
    elif not all(_portable(path, pattern=True) for path in scope_write):
        reasons.append('path_plan_malformed')
    if not isinstance(changed_paths, list) or not changed_paths:
        reasons.append('diff_paths_missing')
    elif not all(_portable(path) for path in changed_paths):
        reasons.append('path_unclassifiable')
    elif isinstance(scope_write, list) and scope_write and all(_portable(p, pattern=True) for p in scope_write):
        if any(not any(_glob_match(pattern, path) for pattern in scope_write) for path in changed_paths):
            reasons.append('diff_outside_plan')
    block, config_reasons = _risk_config_block(config)
    reasons.extend(config_reasons)
    sensitive = block.get('sensitive_paths', [])
    enabled = block.get('enable_low', False)
    required = block.get('clean_runs_required')
    if floor is not None and floor not in TIERS:
        reasons.append('risk_floor_invalid')
    if reasons:
        return RiskDecision('high', tuple(dict.fromkeys(reasons)), head, board, digest)
    paths = sorted(set(changed_paths))
    if any(_glob_match(pattern, path) or _glob_match(path, pattern)
           for path in [*paths, *scope_write] for pattern in (*DEFAULT_SENSITIVE_PATHS, *sensitive)):
        tier = 'high'
        reasons.append('sensitive_path')
    elif any(PurePosixPath(path).suffix.lower() not in DOC_SUFFIXES | CODE_SUFFIXES for path in paths):
        tier = 'high'
        reasons.append('path_unclassifiable')
    else:
        tier = 'medium'
        reasons.append('board_default_medium')
        docs_only = all(PurePosixPath(path).suffix.lower() in DOC_SUFFIXES for path in paths)
        if enabled and docs_only:
            if clean_history is None:
                reasons.append('clean_history_missing')
            elif (not isinstance(clean_history, CleanRunHistory) or clean_history.board != board
                  or type(clean_history.consecutive_clean_runs) is not int
                  or clean_history.consecutive_clean_runs < 0
                  or not isinstance(clean_history.ledger_sha256, str)
                  or not re.fullmatch(r'[0-9a-f]{64}', clean_history.ledger_sha256)):
                tier = 'high'
                reasons.append('clean_history_invalid')
            elif clean_history.consecutive_clean_runs >= required:
                tier = 'low'
                reasons.append('explicit_low_with_clean_history')
            else:
                reasons.append('clean_history_insufficient')
    if floor is not None and TIERS.index(floor) > TIERS.index(tier):
        tier = floor
        reasons.append('spec_floor_raised')
    if author_tier is not None:
        reasons.append('author_tier_lower_ignored' if author_tier in TIERS
            and TIERS.index(author_tier) < TIERS.index(tier) else 'author_tier_ignored')
    return RiskDecision(tier, tuple(reasons), head, board, digest)


class RiskHistoryError(ValueError):
    """Unavailable history never establishes low-tier eligibility."""
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _history_git(root, *arguments, binary=False):
    import os
    import subprocess
    environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    try:
        result = subprocess.run(['git', '-C', str(root), *arguments], capture_output=True,
                                timeout=5, env=environment)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RiskHistoryError('clean_history_git_unavailable') from error
    if result.returncode:
        raise RiskHistoryError('clean_history_git_unavailable')
    return result.stdout if binary else result.stdout.decode('utf-8').strip()


def _history_coordinates(repo_root, kit_root):
    from pathlib import Path
    for selected in (Path(repo_root), Path(kit_root)):
        if any(part.is_symlink() for part in (selected, *selected.parents)):
            raise RiskHistoryError('clean_history_symlink')
    root, kit = Path(repo_root).resolve(), Path(kit_root).resolve()
    if _history_git(root, 'rev-parse', '--show-toplevel') != str(root):
        raise RiskHistoryError('clean_history_repository_mismatch')
    common = Path(_history_git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve()
    if not kit.is_relative_to(root) or kit.name not in ('.nightshift', 'canonical'):
        raise RiskHistoryError('clean_history_board_mismatch')
    relative = kit.relative_to(root).as_posix()
    board = hashlib.sha256((str(common) + '\0' + relative).encode()).hexdigest()
    return root, kit, common, relative, board


def board_identity(repo_root, kit_root):
    """Common Git directory plus relative kit identifies one board."""
    return _history_coordinates(repo_root, kit_root)[4]


def _completed_clean_candidate(decision, events, *, common, kit_relative):
    """Observe existing durable custody, without producing acceptance authority."""
    if decision['decision'] != 'done':
        return None
    try:
        payload = json.loads(decision['payload_json'])
        accepted = payload['completion_evidence']
        candidate = accepted['candidate_revision']
        if (accepted.get('ok') is not True or accepted.get('outcome') != 'accepted'
            or not isinstance(accepted.get('verifier'), dict) or accepted['verifier'].get('verdict') != 'pass'
            or not isinstance(candidate, str) or not re.fullmatch(r'[0-9a-f]{40}', candidate)
            or accepted.get('evidence_values') != {'report': 'pass', 'tests': 'pass', 'code': 'pass'}):
            return None
        receipts = [json.loads(event['payload_json']) for event in events]
        started = next((row for row in receipts if row.get('phase') == 'started'), None)
        completed = next((row for row in reversed(receipts) if row.get('phase') == 'completed'), None)
        if (started is None or completed is None or started != {**completed, 'phase': 'started'}
            or completed.get('event') != 'terminal_frontmatter_projection'
            or type(completed.get('decision_id')) is not int or completed['decision_id'] != decision['id']
            or completed.get('terminal') != 'done' or completed.get('repo_common_dir') != str(common)):
            return None
        path = completed.get('spec_path')
        base = completed.get('base_head')
        if (not _portable(path) or not path.startswith(kit_relative + '/specs/') or not path.endswith('.md')
            or not isinstance(base, str) or not re.fullmatch(r'[0-9a-f]{40}', base)):
            return None
        inputs = completed['completion_inputs']
        if (inputs.get('spec_id') != decision['spec_id'] or inputs.get('run_id') != decision['run_id']
            or type(inputs.get('decision_id')) is not int or inputs['decision_id'] != decision['id']
            or inputs.get('candidate_revision') != candidate or inputs.get('repo_common_dir') != str(common)
            or inputs.get('base_head') != base or inputs.get('evidence_values') != accepted['evidence_values']
            or inputs.get('verifier') != accepted.get('verifier')
            or not isinstance(completed.get('closure_sha256'), dict)
            or completed['closure_sha256'].get(path) != completed.get('expected_sha256')
            or not isinstance(completed.get('expected_sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', completed['expected_sha256'])):
            return None
        return candidate, base
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def load_clean_run_history(repo_root, kit_root, status_db, *, main_branch='main', max_runs=256):
    """Read a bounded consecutive clean prefix in durable terminal-decision order.

    Existing parent-owned acceptance/completed-projection custody AND explicit
    run-bound review observations are required. Unknown/legacy/incomplete or
    failed terminal observations end the prefix; they are never skipped. An
    all-clean truncated prefix is a lower bound, not an unbounded history claim.
    The observer does not write/backfill evidence or grant acceptance authority.
    """
    from contextlib import closing
    from pathlib import Path
    import sqlite3
    import findings_ledger

    if type(max_runs) is not int or not 1 <= max_runs <= 4096:
        raise RiskHistoryError('clean_history_budget_invalid')
    if not isinstance(main_branch, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./-]*', main_branch):
        raise RiskHistoryError('clean_history_main_invalid')
    try:
        root, kit, common, kit_relative, board = _history_coordinates(repo_root, kit_root)
        main_head = _history_git(root, 'rev-parse', '--verify', 'refs/heads/' + main_branch + '^{commit}')
    except RiskHistoryError:
        raise
    except (OSError, ValueError, TypeError) as error:
        raise RiskHistoryError('clean_history_repository_unavailable') from error
    ledger = kit / 'metrics' / findings_ledger.FILENAME
    database = Path(status_db)
    for selected in (ledger, database):
        if any(part.is_symlink() for part in (selected, *selected.parents)):
            raise RiskHistoryError('clean_history_symlink')
    if not database.is_file() or not database.resolve().is_relative_to(common):
        raise RiskHistoryError('clean_history_store_unavailable')
    try:
        with findings_ledger._locked(ledger) as stream:
            if stream is None:
                raise RiskHistoryError('clean_history_ledger_missing')
            body = stream.buffer.read(8 * 1024 * 1024 + 1)
            if len(body) > 8 * 1024 * 1024:
                raise RiskHistoryError('clean_history_ledger_budget_exceeded')
            rows = findings_ledger._decode(body.decode('utf-8'))
            with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute('PRAGMA query_only = ON')
                connection.execute('BEGIN')
                meta = dict(connection.execute('SELECT key, value FROM meta'))
                project = kit.parent.relative_to(root).as_posix()
                if (meta.get('repository_common_dir') != str(common)
                    or (project != '.' and meta.get('project_relpath') != project)
                    or (project == '.' and meta.get('project_relpath') not in (None, '.'))):
                    raise RiskHistoryError('clean_history_store_board_mismatch')
                decisions = [dict(row) for row in connection.execute(
                    'SELECT id, spec_id, run_id, decision, CASE WHEN length(CAST(payload_json AS BLOB)) <= 2097152 '
                    'THEN payload_json ELSE NULL END AS payload_json FROM terminal_decisions ORDER BY id DESC LIMIT ?',
                    (max_runs,))]
                records, count = [], 0
                for decision in decisions:
                    if decision['payload_json'] is None:
                        raise RiskHistoryError('clean_history_projection_budget_exceeded')
                    events = [dict(row) for row in connection.execute(
                        'SELECT id, CASE WHEN length(CAST(payload_json AS BLOB)) <= 2097152 THEN payload_json '
                        'ELSE NULL END AS payload_json FROM terminal_projection_events '
                        'WHERE spec_id = ? AND run_id = ? ORDER BY id LIMIT 65',
                        (decision['spec_id'], decision['run_id']))]
                    if len(events) > 64 or any(row['payload_json'] is None for row in events):
                        raise RiskHistoryError('clean_history_projection_budget_exceeded')
                    records.append({'decision': decision, 'projection': events})
                    candidate = _completed_clean_candidate(decision, events, common=common, kit_relative=kit_relative)
                    if candidate is None:
                        break
                    head, base = candidate
                    _history_git(root, 'merge-base', '--is-ancestor', head, base)
                    _history_git(root, 'merge-base', '--is-ancestor', base, main_head)
                    selected = [row for row in rows if row['spec'] == decision['spec_id']
                                and row.get('run_id') == decision['run_id']]
                    if any(row['spec'] == decision['spec_id'] and 'run_id' not in row for row in rows):
                        break  # unknown old rows cannot be attributed to a harmless earlier run
                    if (not selected or any(row.get('head') not in (None, head) for row in selected)
                        or any(row['event'] in {'finding', 'escalation', 'post_done_reopen'} for row in selected)):
                        break
                    rounds = [row for row in selected if row['event'] == 'round_result']
                    if (not rounds or not any(row['source'] == 'verifier' for row in rounds)
                        or any(row['result'] != 'pass' for row in rounds)):
                        break
                    # SPEC287 adds actual persona decisions to this same ledger.
                    # A completed run can be successful after repair without
                    # being clean: any failed, partial/diff or rethink round is
                    # ineligible for the no-findings clean prefix. In an actually
                    # clean persona history, each persona cleared round one in
                    # full. Legacy round_result alone cannot invent that evidence.
                    personas = [row for row in selected if row['event'] == 'persona_round']
                    sources = [row['source'] for row in personas]
                    legacy_personas = {row['source'] for row in rounds if row['source'].startswith('persona:')}
                    if (any(row['review_mode'] != 'full' or row['result'] != 'pass' or row['action'] != 'accept'
                            or type(row['round']) is not int or row['round'] != 1 for row in personas)
                            or len(sources) != len(set(sources)) or not legacy_personas.issubset(set(sources))):
                        break
                    count += 1
                binding = {'board': board, 'main_head': main_head, 'ledger_sha256': hashlib.sha256(body).hexdigest(),
                           'terminal_prefix': records}
                digest = hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
                return CleanRunHistory(board, count, digest)
    except RiskHistoryError:
        raise
    except (OSError, UnicodeError, ValueError, TypeError, sqlite3.Error) as error:
        raise RiskHistoryError('clean_history_unavailable') from error


_FRESH_HISTORY = object()
RISK_CAPTURE_REASONS = frozenset({
    'risk_source_unavailable', 'risk_source_not_regular', 'risk_source_budget_exceeded',
    'risk_source_changed', 'risk_spec_invalid', 'risk_parent_unavailable',
    'risk_parent_repository_mismatch', 'risk_spec_path_missing', 'risk_spec_identity_mismatch',
    'risk_config_malformed', 'risk_history_snapshot_invalid',
})


def _risk_json_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _risk_blob(root, revision, relative, *, optional=False):
    raw = _history_git(root, 'ls-tree', '-z', revision, '--', relative, binary=True)
    if not raw and optional:
        return None
    entries = raw.rstrip(b'\0').split(b'\0') if raw else []
    if len(entries) != 1:
        raise ValueError('risk_source_unavailable')
    entry, name = entries[0].split(b'\t', 1)
    mode, kind, oid = entry.split()
    if mode not in (b'100644', b'100755') or kind != b'blob' or name.decode() != relative:
        raise ValueError('risk_source_not_regular')
    size = int(_history_git(root, 'cat-file', '-s', oid.decode()))
    if size > 2 * 1024 * 1024:
        raise ValueError('risk_source_budget_exceeded')
    blob = _history_git(root, 'cat-file', 'blob', oid.decode(), binary=True)
    if len(blob) != size:
        raise ValueError('risk_source_changed')
    return blob


def _risk_spec(blob):
    import yaml
    from config_migrations import DuplicateKeyLoader
    from spec_frontmatter import _split_frontmatter
    mapping = yaml.load(_split_frontmatter(blob.decode('utf-8'))[0], Loader=DuplicateKeyLoader)
    if not isinstance(mapping, dict):
        raise ValueError('risk_spec_invalid')
    return mapping


def _capture_committed_risk(source, parent_root, *, baseline_ref, head_ref, spec_path,
                            spec_id, main_branch, history_snapshot=_FRESH_HISTORY):
    from pathlib import Path, PurePosixPath
    import yaml
    import config_migrations
    from scope_guard import scope_from_main
    from deployment_tiers import resolve_deployment_policy
    source = Path(source).resolve()
    parent = Path(parent_root).resolve() if parent_root is not None else None
    context = {'source_repository': str(source), 'parent_root': str(parent) if parent else None,
               'baseline_ref': baseline_ref, 'head_ref': head_ref, 'spec_path': spec_path,
               'spec_id': spec_id, 'main_branch': main_branch}
    authority, snapshot = {}, {'history': None, 'reason': None}
    head, board = '', ''
    try:
        head = _history_git(source, 'rev-parse', '--verify', '--end-of-options', str(head_ref) + '^{commit}')
        context['head_ref'] = head
        baseline = _history_git(source, 'rev-parse', '--verify', '--end-of-options', str(baseline_ref) + '^{commit}')
        context.update(head_ref=head, baseline_ref=baseline)
        if parent is None:
            raise ValueError('risk_parent_unavailable')
        if (_history_git(source, 'rev-parse', '--path-format=absolute', '--git-common-dir')
            != _history_git(parent, 'rev-parse', '--path-format=absolute', '--git-common-dir')):
            raise ValueError('risk_parent_repository_mismatch')
        main = _history_git(parent, 'rev-parse', '--verify', '--end-of-options', 'refs/heads/' + main_branch + '^{commit}')
        context['main_ref'] = main
        if not _portable(spec_path):
            raise ValueError('risk_spec_path_missing')
        path = PurePosixPath(spec_path)
        kit_relative = path.parent.parent.as_posix() if path.parent.name == 'specs' else '.nightshift'
        context['kit_relative'] = kit_relative
        board = board_identity(parent, parent / kit_relative)
        approved_raw = _risk_blob(parent, main, spec_path)
        candidate_raw = _risk_blob(source, head, spec_path)
        context.update(approved_spec_sha256=hashlib.sha256(approved_raw).hexdigest(),
                       candidate_spec_sha256=hashlib.sha256(candidate_raw).hexdigest())
        approved, candidate = _risk_spec(approved_raw), _risk_spec(candidate_raw)
        if approved.get('id') != spec_id or candidate.get('id') != spec_id:
            raise ValueError('risk_spec_identity_mismatch')
        config_path = kit_relative + '/config.yaml'
        config_raw = _risk_blob(parent, main, config_path, optional=True)
        context.update(config_path=config_path,
                       config_sha256=hashlib.sha256(config_raw).hexdigest() if config_raw is not None else None)
        config = (config_migrations.merge_config_documents(config_migrations.load_config_documents(config_raw.decode()))
                  if config_raw is not None else {})
        block = config.get('risk_tiers', {})
        if 'risk_tiers' in config and not isinstance(block, dict):
            raise ValueError('risk_config_malformed')
        raw_plan = (approved.get('scope') or {}).get('write') if isinstance(approved.get('scope', {}), dict) else None
        plan = scope_from_main(parent, spec_path, main_branch=main).write if isinstance(raw_plan, list) and raw_plan else None
        floors = [row.get('risk_tier_floor') for row in (approved, candidate) if row.get('risk_tier_floor') is not None]
        floor = (max(floors, key=TIERS.index) if all(value in TIERS for value in floors)
                 else 'invalid') if floors else None
        diff = _history_git(source, 'diff', '--name-only', '--no-renames', '-z', baseline, head, '--', binary=True)
        paths = [entry.decode('utf-8') for entry in diff.split(b'\0') if entry]
        context['changed_paths_sha256'] = hashlib.sha256(diff).hexdigest()
        deployment, findings = resolve_deployment_policy(config, approved.get('deploy_environment'))
        authority = {'scope_write': plan, 'risk_tiers': block,
                     'approved_floor': approved.get('risk_tier_floor'), 'deployment': deployment,
                     'deployment_findings': findings}
        _risk_json_hash(authority)  # reject non-JSON policy values rather than silently coercing them
        preliminary = derive_risk_tier(head=head, board=board, scope_write=plan, changed_paths=paths,
            config=block, floor=floor, author_tier=candidate.get('risk_tier'))
        history = None
        if preliminary.tier != 'high' and isinstance(block, dict) and block.get('enable_low') is True:
            if history_snapshot is _FRESH_HISTORY:
                from status_store import default_db_path_for_specs_dir
                try:
                    history = load_clean_run_history(parent, parent / kit_relative,
                        default_db_path_for_specs_dir(parent / kit_relative / 'specs'), main_branch=main_branch,
                        max_runs=min(block['clean_runs_required'], 4096))
                    snapshot['history'] = vars(history)
                except RiskHistoryError as error:
                    snapshot['reason'] = error.reason
            else:
                if not isinstance(history_snapshot, dict) or set(history_snapshot) != {'history', 'reason'}:
                    raise ValueError('risk_history_snapshot_invalid')
                snapshot = history_snapshot
                if snapshot['history'] is not None:
                    history = CleanRunHistory(**snapshot['history'])
        decision = derive_risk_tier(head=head, board=board, scope_write=plan, changed_paths=paths,
            config=block, floor=floor, author_tier=candidate.get('risk_tier'), clean_history=history)
        policy = {**decision.review_policy(deployment=deployment), 'reasons': list(decision.reasons)}
        if snapshot['reason']:
            policy['reasons'].append(snapshot['reason'])
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, yaml.YAMLError) as error:
        reason = str(error) if str(error) in RISK_CAPTURE_REASONS else 'risk_inputs_unavailable'
        authority = {'unavailable': reason, 'sources': {key: value for key, value in context.items() if key.endswith('sha256')}}
        decision = RiskDecision('high', (reason,), head, board, _risk_json_hash(authority))
        policy = {**decision.review_policy(), 'reasons': list(decision.reasons)}
    return {'schema_version': 1, 'context': context, 'authority': authority,
            'history_snapshot': snapshot, 'policy': policy}


def capture_committed_risk(source, parent_root, *, baseline_ref, head_ref, spec_path, spec_id, main_branch='main'):
    """Only the trusted parent producer captures fresh history; no spec/CLI override."""
    return _capture_committed_risk(source, parent_root, baseline_ref=baseline_ref, head_ref=head_ref,
        spec_path=spec_path, spec_id=spec_id, main_branch=main_branch)


def validate_committed_risk(record, *, parent_root, candidate_revision):
    """Recheck committed authority/inputs with the original dispatch observation.

    Normal review appends to the ledger. Its frozen parent observation is not
    replaced with a fresh count halfway through a run; a new dispatch recaptures.
    """
    if not isinstance(record, dict) or set(record) != {'schema_version', 'context', 'authority', 'history_snapshot', 'policy'}:
        raise ValueError('risk_assessment_invalid')
    from pathlib import Path
    context = record['context']
    if type(record['schema_version']) is not int or record['schema_version'] != 1 or not isinstance(context, dict):
        raise ValueError('risk_assessment_invalid')
    if context.get('head_ref') != candidate_revision or context.get('parent_root') != (str(Path(parent_root).resolve()) if parent_root else None):
        raise ValueError('risk_assessment_head_or_parent_mismatch')
    observed = _capture_committed_risk(parent_root or context['source_repository'], parent_root,
        baseline_ref=context['baseline_ref'], head_ref=context['head_ref'], spec_path=context['spec_path'],
        spec_id=context['spec_id'], main_branch=context['main_branch'], history_snapshot=record['history_snapshot'])
    if (observed['authority'] != record['authority'] or observed['policy'] != record['policy']
        or observed['context'].get('changed_paths_sha256') != context.get('changed_paths_sha256')):
        raise ValueError('risk_assessment_drift')


RISK_AUTHORIZATION_KIND = 'risk_tier_authorization'


def _risk_approval_context(record, *, spec_id, parent_root, candidate_revision):
    """Revalidate the parent assignment before choosing its existing artifact store."""
    from pathlib import Path
    validate_committed_risk(record, parent_root=parent_root, candidate_revision=candidate_revision)
    context, policy = record['context'], record['policy']
    if (not isinstance(spec_id, str) or not re.fullmatch(r'[A-Z][A-Z0-9-]*', spec_id)
            or context.get('spec_id') != spec_id or parent_root is None
            or not _portable(context.get('kit_relative'))):
        raise ValueError('risk_approval_context_invalid')
    binding = policy.get('binding')
    tier = policy.get('tier')
    if (tier not in TIERS or not isinstance(binding, dict)
            or set(binding) != {'head', 'tier', 'input_sha256'}
            or binding.get('head') != candidate_revision or policy.get('head') != candidate_revision
            or binding.get('tier') != tier or not isinstance(binding.get('input_sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', binding['input_sha256'])
            or policy.get('owner_signoff') is not (tier == 'high')
            or policy.get('evidence_read_acknowledgement') is not (tier == 'high')
            or type(policy.get('independent_passes')) is not int
            or policy['independent_passes'] != (2 if tier == 'high' else 1)):
        raise ValueError('risk_approval_binding_invalid')
    return Path(parent_root).resolve() / context['kit_relative'] / 'reports', policy, binding


def record_risk_authorization(record, *, spec_id, parent_root, candidate_revision,
                              actor, evidence_read):
    """Record explicit high-tier owner acknowledgement through the existing artifact writer.

    This is a coordinator API, not a spec field or a verifier-supplied approval.
    The caller obtains the owner's decision. The inherited actor heuristic is
    a guard against automation labels, not authentication of a human identity.
    No Git staging, commit, deployment authorization or acceptance is implied.
    """
    import spec_artifacts
    from deployment_tiers import is_agent_actor
    reports, policy, binding = _risk_approval_context(record, spec_id=spec_id,
        parent_root=parent_root, candidate_revision=candidate_revision)
    if policy['tier'] != 'high':
        raise ValueError('risk_owner_approval_not_required')
    if not isinstance(actor, str) or is_agent_actor(actor):
        raise ValueError('risk_owner_actor_invalid')
    if evidence_read is not True:
        raise ValueError('risk_evidence_read_acknowledgement_required')
    return spec_artifacts.write_artifact(reports, spec_id, type='decision', actor=actor,
        summary=f"approved high risk and read evidence at {candidate_revision[:12]}",
        content={'decision_kind': RISK_AUTHORIZATION_KIND, 'risk_binding': dict(binding),
                 'evidence_read_acknowledgement': True})


def _risk_unique_json(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('risk_approval_duplicate_key')
        result[key] = value
    return result


def check_risk_authorization(record, *, spec_id, parent_root, candidate_revision):
    """Fail closed on missing/unreadable/superseded approval; never add a new authority store.

    The latest risk decision is authoritative in index order. A malformed later
    decision cannot reveal an older approval as a fallback. Other readable
    decision kinds retain their existing, separate deployment/confidence rules.
    """
    import spec_artifacts
    from deployment_tiers import is_agent_actor
    reports, policy, binding = _risk_approval_context(record, spec_id=spec_id,
        parent_root=parent_root, candidate_revision=candidate_revision)
    if policy['tier'] != 'high':
        return True, 'risk_owner_approval_not_required'
    state, entries, _ = spec_artifacts.read_index_state(reports, spec_id)
    if state not in ('available', 'empty'):
        return False, 'risk_owner_approval_unavailable'
    # Duplicate index paths are ambiguous, including a decision relabelled as
    # another kind. Do not let the content reader's first match choose authority.
    paths = [entry.get('path') for entry in entries]
    if any(not isinstance(path, str) for path in paths) or len(paths) != len(set(paths)):
        return False, 'risk_owner_approval_invalid'
    for entry in reversed(entries):
        if entry.get('type') != 'decision':
            continue
        try:
            preview = spec_artifacts.read_indexed_artifact(reports, spec_id, entry.get('path'))
            data = json.loads(preview['content'], object_pairs_hook=_risk_unique_json)
            if (not isinstance(data, dict) or data.get('kind') != 'spec_artifact'
                    or type(data.get('schema_version')) is not int or data['schema_version'] != 1
                    or data.get('spec_id') != spec_id or data.get('type') != 'decision'
                    or any(data.get(key) != entry.get(key) for key in ('actor', 'created', 'summary'))):
                return False, 'risk_owner_approval_invalid'
            if data.get('decision_kind') != RISK_AUTHORIZATION_KIND:
                continue
            if (not isinstance(data.get('actor'), str) or is_agent_actor(data['actor'])
                    or data.get('evidence_read_acknowledgement') is not True
                    or _risk_json_hash(data.get('risk_binding')) != _risk_json_hash(binding)):
                return False, 'risk_owner_approval_mismatch'
            return True, 'risk_owner_approval_bound'
        except (spec_artifacts.ArtifactReadError, OSError, ValueError, TypeError, KeyError):
            return False, 'risk_owner_approval_invalid'
    return False, 'risk_owner_approval_missing'



def risk_review_assignment_projection(assignment):
    """Validate parent-selected distinct issuer slots; publish only this verifier's role.

    Slot labels bind assignments, not cryptographic identities or semantic
    independence. Actual harness dispatch and final verdict validation remain
    parent responsibilities. No first-verifier judgment belongs in this shape.
    """
    fields = {'schema_version', 'review_id', 'role', 'primary_verifier_id',
              'adversarial_verifier_id', 'implementer_ids'}
    if (not isinstance(assignment, dict) or set(assignment) != fields
            or type(assignment.get('schema_version')) is not int or assignment['schema_version'] != 1
            or not isinstance(assignment.get('review_id'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', assignment['review_id'])
            or assignment.get('role') not in ('primary', 'adversarial')):
        raise ValueError('risk_review_assignment_invalid')
    primary, adversarial = assignment['primary_verifier_id'], assignment['adversarial_verifier_id']
    implementers = assignment['implementer_ids']
    if (not isinstance(implementers, list) or len(implementers) > 64
            or any(not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', identity)
                   for identity in [primary, adversarial, *implementers])
            or primary == adversarial or primary in implementers or adversarial in implementers
            or len(implementers) != len(set(implementers))):
        raise ValueError('risk_review_issuer_not_independent')
    return {'schema_version': 1, 'review_id': assignment['review_id'], 'role': assignment['role'],
            'verifier_id': primary if assignment['role'] == 'primary' else adversarial}
