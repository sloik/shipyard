"""SPEC319 source-first observations and native admission, not another verdict store.

A resolved anchor establishes bytes, not semantic adequacy or independent thought.
Only the existing independent failure/verdict and parent feedback gates judge a
finding. These records cannot produce PASS or waive sampling/exposure rules.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess
from typing import Any, Mapping

SCHEMA_VERSION = 1
ARM_LABELS = ('baseline', 'head')
OUTCOMES = frozenset({'source_supported', 'source_mismatch', 'execution_required', 'uncertain'})
MAX_ROWS = 512
MAX_ANCHORS = 16
MAX_ANCHOR_LINES = 64
MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_RECORD_BYTES = 2 * 1024 * 1024


class SourceReviewRefusal(ValueError):
    def __init__(self, reason: str, detail: str = ''):
        self.reason = reason
        super().__init__(reason + (': ' + detail if detail else ''))


def require(value, reason, detail=''):
    if not value:
        raise SourceReviewRefusal(reason, detail)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def _git(root: Path, *args: str) -> bytes:
    result = subprocess.run(['git', *args], cwd=root, capture_output=True, check=False)
    require(result.returncode == 0, 'source_review_git_unavailable')
    return result.stdout


def _path(value):
    require(isinstance(value, str) and value and not any(char in value for char in ('\0','\n','\r','\\')),
            'source_review_path_invalid')
    path = PurePosixPath(value)
    require(not path.is_absolute() and '..' not in path.parts and path.as_posix() == value,
            'source_review_path_invalid')
    return value


def _blob(root: Path, path: str) -> bytes:
    _path(path)
    mode = _git(root, 'ls-tree', 'HEAD', '--', path).split(maxsplit=1)
    require(mode and mode[0] in {b'100644', b'100755'}, 'source_review_anchor_not_regular')
    size = int(_git(root, 'cat-file', '-s', 'HEAD:' + path))
    require(size <= MAX_SOURCE_BYTES, 'source_review_anchor_unbounded')
    return _git(root, 'show', 'HEAD:' + path)


def capture_contract(evidence: Mapping[str, Any], *, spec_id: str, run_id: str,
                     spec_path: str | None, commands: tuple[str, ...]) -> dict:
    from handoff_coverage import find_spec, obligations
    roots = evidence['surface_repositories']
    head = Path(roots['head'])
    selected = spec_path or find_spec(head, 'HEAD', spec_id, None)
    require(selected is not None, 'source_review_contract_missing')
    source = _blob(head, selected).decode('utf-8')
    contract = obligations(source)
    require(contract and any(key.startswith('AC') for key in contract), 'source_review_contract_missing')
    arms = {}
    for arm in ARM_LABELS:
        root = Path(roots[arm])
        arms[arm] = {'commit': evidence['surface_commits'][arm],
                     'tree': _git(root, 'rev-parse', 'HEAD^{tree}').decode().strip()}
    return {'schema_version': SCHEMA_VERSION, 'spec_id': spec_id, 'run_id': run_id,
            'spec_path': selected, 'contract_sha256': digest(contract),
            'obligations': {key: hashlib.sha256(value.encode()).hexdigest() for key,value in contract.items()},
            'arms': arms, 'commands': list(commands), 'observation_only': True}


def validate_contract(plan: Mapping[str, Any]) -> dict[str, str]:
    from handoff_coverage import obligations
    contract = plan.get('source_review_contract')
    require(isinstance(contract, dict) and type(contract.get('schema_version')) is int
            and contract['schema_version'] == SCHEMA_VERSION and contract.get('observation_only') is True,
            'source_review_contract_missing')
    require(contract['spec_id'] == plan.get('spec_id') and contract['run_id'] == plan.get('run_id')
            and contract['commands'] == plan.get('suite_commands'), 'source_review_assignment_changed')
    for arm in ARM_LABELS:
        root = Path(plan['arm_working_directories'][arm]).resolve()
        expected = contract['arms'][arm]
        require(_git(root,'rev-parse','HEAD').decode().strip() == expected['commit'] == plan[arm+'_commit'],
                'source_review_candidate_changed')
        require(_git(root,'rev-parse','HEAD^{tree}').decode().strip() == expected['tree'], 'source_review_tree_changed')
        require(_git(root,'status','--porcelain=v1','--untracked-files=all') == b'', 'source_review_arm_dirty')
    source = _blob(Path(plan['arm_working_directories']['head']), contract['spec_path']).decode('utf-8')
    actual = obligations(source)
    require(digest(actual) == contract['contract_sha256']
            and {key: hashlib.sha256(value.encode()).hexdigest() for key,value in actual.items()} == contract['obligations'],
            'source_review_contract_changed')
    return actual


def _anchor(plan: Mapping[str, Any], value: Mapping[str, Any]) -> dict:
    from verification_report import check_document_intake, DOCUMENT_INTAKE_KEY
    require(isinstance(value, dict) and set(value) == {'arm','path','start_line','end_line','blob_sha256','excerpt_sha256'},
            'source_review_anchor_shape')
    arm, path = value['arm'], _path(value['path'])
    require(arm in ARM_LABELS, 'source_review_anchor_arm')
    # Documents with a declared role must follow BUG316's existing ordering.
    intake = plan.get(DOCUMENT_INTAKE_KEY)
    if intake is not None:
        documents = intake['manifest']['documents']
        row = next((row for row in documents if row['path'] == path), None)
        if row is not None:
            classification = (row['arms'].get(arm) or {}).get('classification')
            require(classification == 'product_source', 'source_review_not_product_source')
            outcome = check_document_intake(plan, path=path, phase='before_derivation', arm=arm)
            require(outcome.get('result') == 'verified', 'source_review_document_intake')
    require(not any(part in {'reports','metrics','runs','red-proofs'} for part in PurePosixPath(path).parts),
            'source_review_not_product_source')
    root = Path(plan['arm_working_directories'][arm])
    data = _blob(root, path)
    start, end = value['start_line'], value['end_line']
    lines = data.decode('utf-8').splitlines(keepends=True)
    require(type(start) is int and type(end) is int and 1 <= start <= end <= len(lines)
            and end - start + 1 <= MAX_ANCHOR_LINES, 'source_review_anchor_lines')
    require(hashlib.sha256(data).hexdigest() == value['blob_sha256']
            and hashlib.sha256(''.join(lines[start-1:end]).encode()).hexdigest() == value['excerpt_sha256'],
            'source_review_anchor_changed')
    return dict(value)


def _substantive(value: Any, obligation: str) -> bool:
    if not isinstance(value, str) or not 16 <= len(value.strip()) <= 4096:
        return False
    words = lambda text: set(re.findall(r'[a-z][a-z0-9_]+', text.lower()))
    claim, repeated = words(value), words(obligation)
    return len(claim) >= 4 and len(claim - repeated) >= 2


def _check_review_issuer(plan: Mapping[str, Any], verifier_id: str) -> None:
    """Consume only the parent-assigned public projection, never its private group.

    The assigned plan/hash and final private projection check retain custody of
    the role and review ID. This gate binds this observation to its own issuer.
    Absent/None assignments retain the ordinary nonpaired review path.
    """
    assignment = plan.get('risk_review_assignment')
    if assignment is None:
        return
    require(isinstance(assignment, dict)
            and set(assignment) == {'schema_version', 'review_id', 'role', 'verifier_id'}
            and type(assignment.get('schema_version')) is int and assignment['schema_version'] == 1
            and isinstance(assignment.get('review_id'), str)
            and re.fullmatch(r'[0-9a-f]{64}', assignment['review_id'])
            and assignment.get('role') in ('primary', 'adversarial')
            and isinstance(assignment.get('verifier_id'), str)
            and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', assignment['verifier_id']),
            'source_review_assignment_changed')
    require(verifier_id == assignment['verifier_id'], 'source_review_verifier_changed')


def review(plan: Mapping[str, Any], request: Mapping[str, Any]) -> dict:
    """Check identity/anchors/basic relevance; semantic adequacy remains a reviewer assumption."""
    obligations = validate_contract(plan)
    require(isinstance(request, dict) and set(request) == {'schema_version','implementation_head_digest','head_commit',
            'verifier_id','status','rows'}, 'source_review_shape')
    require(type(request['schema_version']) is int and request['schema_version'] == SCHEMA_VERSION,
            'source_review_schema')
    require(request['implementation_head_digest'] == plan['implementation_head_digest']
            and request['head_commit'] == plan['head_commit'], 'source_review_candidate_changed')
    require(isinstance(request['verifier_id'], str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', request['verifier_id']),
            'source_review_verifier_invalid')
    _check_review_issuer(plan, request['verifier_id'])
    require(request['status'] in {'completed','interrupted'}, 'source_review_status')
    rows = request['rows']
    require(isinstance(rows, list) and len(rows) <= MAX_ROWS, 'source_review_rows')
    seen, checked = set(), []
    for row in rows:
        require(isinstance(row, dict) and set(row) == {'id','outcome','evidence','anchors'}, 'source_review_row_shape')
        key = row['id']
        require(isinstance(key,str) and key in obligations and key not in seen, 'source_review_obligation', str(key))
        seen.add(key)
        require(row['outcome'] in OUTCOMES, 'source_review_outcome')
        require(_substantive(row['evidence'], obligations[key]), 'source_review_tautological', key)
        require(isinstance(row['anchors'], list) and len(row['anchors']) <= MAX_ANCHORS, 'source_review_anchors')
        anchors = [_anchor(plan, anchor) for anchor in row['anchors']]
        if row['outcome'] in {'source_supported','source_mismatch'}:
            require(any(anchor['arm'] == 'head' and anchor['path'] != plan['source_review_contract']['spec_path'] for anchor in anchors),
                    'source_review_disconnected', key)
            # An actual structural target (when available) or explicit contract
            # path must be represented. This rejects disconnected fixture claims,
            # but does not infer arbitrary semantic relevance from a filename.
            mapping = next((item for item in (plan.get('handoff_coverage') or {}).get('rows',[]) if item['id']==key), None)
            targets = {check['path'] for check in mapping['checks'] if check.get('path')} if mapping else set()
            explicit = set(re.findall(r'`([^`\n]+/[^`\n]+)`', obligations[key]))
            if targets or explicit:
                require(any(anchor['path'] in targets | explicit for anchor in anchors), 'source_review_disconnected', key)
        checked.append({'id':key,'outcome':row['outcome'],'evidence':row['evidence'].strip(),'anchors':anchors})
    if request['status'] == 'completed':
        require(seen == set(obligations), 'source_review_coverage', ','.join(sorted(set(obligations)-seen)))
    failed = [row['id'] for row in checked if row['outcome'] == 'source_mismatch']
    if failed:
        require(any(key.startswith('AC') for key in failed), 'source_review_failed_ac_link_missing')
    record = dict(request, rows=checked)
    record['contract_sha256'] = digest(plan['source_review_contract'])
    record['finding_quality'] = 'independent_reviewer_assumption_not_anchor_proof'
    record['review_sha256'] = digest(record)
    return record


def validate_review(plan: Mapping[str, Any], record: Mapping[str, Any]) -> dict:
    require(isinstance(record, dict), 'source_review_missing')
    require(set(record) == {'schema_version','implementation_head_digest','head_commit','verifier_id','status','rows',
            'contract_sha256','finding_quality','review_sha256'}, 'source_review_shape')
    request = {key:value for key,value in record.items() if key not in {'contract_sha256','finding_quality','review_sha256'}}
    rebuilt = review(plan, request)
    require(digest(rebuilt) == digest(record), 'source_review_binding_changed')
    return rebuilt


def _json(data: bytes) -> dict:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, 'source_review_duplicate_key')
            result[key] = value
        return result
    return json.loads(data, object_pairs_hook=unique,
        parse_constant=lambda value: require(False, 'source_review_nonfinite'))


def load_reference(value: Any, *, base: Path | None = None) -> dict:
    if isinstance(value, dict) and set(value) in ({'path','sha256'}, {'path','sha256','review_sha256'}):
        path = Path(value['path'])
        path = path if path.is_absolute() else (base or Path.cwd()) / path
        require(path.is_file() and not path.is_symlink() and path.stat().st_size <= MAX_RECORD_BYTES,
                'source_review_record_unavailable')
        data = path.read_bytes()
        require(hashlib.sha256(data).hexdigest() == value['sha256'], 'source_review_record_changed')
        return _json(data)
    require(isinstance(value, dict), 'source_review_missing')
    return dict(value)


def publish(plan: Mapping[str, Any], record: Mapping[str, Any], directory: Path) -> dict:
    validate_review(plan, record)
    root = directory.resolve()
    require(not any(root == Path(arm).resolve() or root.is_relative_to(Path(arm).resolve())
                    for arm in plan['arm_working_directories'].values()), 'source_review_output_inside_arm')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / ('source-review-' + record['review_sha256'] + '.json')
    data = (json.dumps(record, indent=2, sort_keys=True) + '\n').encode()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        require(not path.is_symlink() and path.read_bytes() == data, 'source_review_conflicting_replay')
    else:
        with os.fdopen(fd,'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    return {'path':str(path),'sha256':hashlib.sha256(data).hexdigest(),'review_sha256':record['review_sha256']}


def _contained(root: Path) -> bool:
    return any(parent.name in {'verifier-head','verifier-baseline'} for parent in (root.resolve(), *root.resolve().parents))


def launch(plan: Mapping[str, Any] | None, source_review: Mapping[str, Any] | None, *,
           arm: str, command: Any, root: Path, project_verifier: bool = False) -> dict | None:
    """Every supported verifier launch rechecks current source before setup/processes."""
    if plan is None:
        require(not _contained(root), 'source_review_required_before_native')
        return None  # Standalone worker/main validation is not independent verifier evidence.
    record = validate_review(plan, load_reference(source_review))
    require(record['status'] == 'completed', 'source_review_incomplete')
    failed = [row['id'] for row in record['rows'] if row['outcome'] == 'source_mismatch']
    require(not failed, 'source_review_mismatch', ','.join(failed))
    require(arm in ARM_LABELS and Path(plan['arm_working_directories'][arm]).resolve() == root.resolve(),
            'source_review_arm_changed')
    if project_verifier:
        from verify_cli import resolve_command
        words = list(resolve_command(plan['project_verifier'],command))
        assigned_command = command
    else:
        declared = plan['suite_commands']
        if isinstance(command, str):
            require(command in declared, 'source_review_command_changed')
            assigned_command = command
            words = shlex.split(command)  # Logical command; actual argv callers use the branch below.
        else:
            words = list(command)
            if len(words)==3 and words[0] in {'bash','sh','/bin/bash','/bin/sh'} and words[1]=='-c':
                require(words[2] in declared, 'source_review_command_changed')
                assigned_command = words[2]
                words = shlex.split(words[2])
            else:
                matches = [item for item in declared if words == shlex.split(item) and shlex.join(words) == item]
                require(len(matches) == 1, 'source_review_command_changed')
                assigned_command = matches[0]
    return {'schema_version':SCHEMA_VERSION,'review_sha256':record['review_sha256'],
            'implementation_head_digest':plan['implementation_head_digest'],'head_commit':plan['head_commit'],
            'contract_sha256':record['contract_sha256'],'arm':arm,'command':words,'assigned_command':assigned_command,
            'observation_only':True}


def validate_failure(plan: Mapping[str, Any], record: Mapping[str, Any], verdict: Mapping[str, Any]) -> None:
    """A source observation alone cannot create FAIL: retain independent failed-AC judgment."""
    record = validate_review(plan, record)
    require(record['status']=='completed' and verdict.get('verdict')=='fail', 'source_review_not_a_failure')
    mismatch = {row['id']:row for row in record['rows'] if row['outcome']=='source_mismatch' and row['id'].startswith('AC')}
    failed = [item for item in verdict.get('acs',[]) if item.get('status')=='fail']
    require(mismatch and failed and {item['id'] for item in failed} == set(mismatch), 'source_review_failed_ac_mismatch')
    for item in failed:
        require(item.get('evidence') == mismatch[item['id']]['evidence'], 'source_review_failure_judgment_changed')
    require(verdict.get('source_failure_basis')=='independent_source_contract_judgment', 'source_review_judgment_required')
    # This structural linkage is not a proof of semantic correctness. The
    # ordinary independent-verdict/controller assessment remains authoritative.


def _sample_receipt(sample: Mapping[str, Any], plan: Mapping[str, Any], record: Mapping[str, Any], arm: str, command: str) -> str:
    ref = sample.get('source_execution')
    require(isinstance(ref,dict) and set(ref)=={'path','sha256'}, 'source_review_native_receipt_missing')
    path = Path(ref['path'])
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= MAX_RECORD_BYTES,
            'source_review_native_receipt_missing')
    require(not any(path.resolve().is_relative_to(Path(root).resolve()) for root in plan['arm_working_directories'].values()),
            'source_review_native_receipt_inside_arm')
    data = path.read_bytes()
    require(hashlib.sha256(data).hexdigest()==ref['sha256'], 'source_review_native_receipt_changed')
    receipt = _json(data)
    native = receipt.get('retained_native', receipt)
    binding = native.get('source_review_launch')
    expected = launch(plan, record, arm=arm, command=command, root=Path(plan['arm_working_directories'][arm]))
    require(digest(binding)==digest(expected), 'source_review_native_binding_changed')
    require(native.get('arm') == arm and isinstance(native.get('invocation_identity'),str)
            and bool(native['invocation_identity']), 'source_review_native_identity_changed')
    if 'retained_native' in receipt:
        require(native.get('run_id') == plan['run_id'] and native.get('spec_id') == plan['spec_id']
                and native.get('raw_complete') is True and type(native.get('native_exit_code')) is int,
                'source_review_native_identity_changed')
    else:
        require(type(native.get('exit_code')) is int, 'source_review_native_not_launched')
    require(native.get('launch_denied') is not True and native.get('launched') is not False,
            'source_review_native_not_launched')
    if path.name.endswith('.process.json'):
        raw = path.with_name(path.name[:-len('.process.json')] + '.log')
    else:
        raw = path.parent/'native-output.log'
    require(raw.is_file() and not raw.is_symlink(), 'source_review_native_raw_missing')
    require(hashlib.sha256(raw.read_bytes()).hexdigest()==native.get('raw_sha256'), 'source_review_native_raw_changed')
    from verification_report import suite_process_record
    observed = suite_process_record(raw.read_text(encoding='utf-8', errors='replace'), arm=arm,
        invocation_identity=native['invocation_identity'], exit_code=native.get('native_exit_code', native.get('exit_code')),
        timed_out=native.get('timed_out', False), denied=native.get('launch_denied', native.get('denied', False)))
    require(observed['state'] == 'completed', 'source_review_native_result_unavailable')
    require(all(sample.get(key) == observed['summary'].get(key) for key in ('failing','failed','passed','skipped')),
            'source_review_native_summary_changed')
    return native['invocation_identity']


def validate_verdict(plan: Mapping[str, Any], verdict: Mapping[str, Any]) -> None:
    if 'source_review_contract' not in plan:
        return  # Original archived receipts remain readable; new producers always bind the contract.
    record = validate_review(plan, verdict.get('source_review'))
    require(record['status']=='completed', 'source_review_incomplete')
    mismatches = [row for row in record['rows'] if row['outcome']=='source_mismatch']
    if mismatches:
        validate_failure(plan, record, verdict)
        require(not verdict.get('suites'), 'source_review_mismatch_has_native_samples')
        return
    if verdict.get('verdict')=='fail' and not verdict.get('suites'):
        raise SourceReviewRefusal('source_review_uncertain_not_failure')
    if verdict.get('verdict')!='pass':
        return  # Ordinary native-failure/uncertainty and exposure checks remain unchanged.
    commands = plan['suite_commands']
    suites = verdict.get('suites')
    require(isinstance(suites,list) and [suite.get('command') for suite in suites] == commands,
            'source_review_assigned_suites_incomplete')
    if not commands:
        require(all(row['outcome']=='source_supported' for row in record['rows'] if row['id'].startswith('AC')),
                'source_review_execution_evidence_missing')
    invocations = set()
    for suite in suites:
        samples = suite.get('samples',{})
        required = (plan.get('sampling') or {}).get('required_samples_per_arm', 1)
        require(type(required) is int and required in {1,3}, 'source_review_sampling_assignment_invalid')
        head = samples.get('head') or []
        require(len([sample for sample in head if not sample.get('reused') and sample.get('executed') is not False]) >= required,
                'source_review_assigned_samples_incomplete')
        for arm in ARM_LABELS:
            if arm == 'baseline' and suite.get('baseline_unavailable'):
                continue  # Original bounded first-scaffold guard reproduction remains mandatory in the pinned validator.
            for sample in samples.get(arm,[]):
                if arm=='baseline' and sample.get('reused'):
                    continue  # Existing exact baseline reuse policy remains authoritative.
                invocation = _sample_receipt(sample,plan,record,arm,suite['command'])
                require(invocation not in invocations, 'source_review_native_replayed_sample')
                invocations.add(invocation)
