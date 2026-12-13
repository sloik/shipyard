"""SPEC286: offline corpus scoring and mandatory two-corpus verifier-change policy.

Only the explicit operator-run command invokes a configured model. Import,
projection, scoring and change decisions have no model side effects.
"""
from __future__ import annotations
import argparse
import copy
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from eval.judge import JudgeConfig, JudgeSampling

CORPORA = ('synthetic', 'real')
OUTCOMES = ('correct_with_evidence', 'false_pass', 'false_blame', 'no_evidence')
METRICS = {'recall': OUTCOMES[0], 'false_pass_rate': OUTCOMES[1],
           'false_blame_rate': OUTCOMES[2], 'no_evidence_rate': OUTCOMES[3]}
DEFAULT_CATALOG = Path(__file__).with_name('verifier_corpus') / 'catalog.json'
ROLE_SUFFIX = '\nReturn only JSON with verdict pass|fail|unsure and findings [{"location":{"path":"relative file","line":1},"evidence":{"path":"relative file","line":1,"quote":"exact source line"}}]. Cite evidence, never guess an oracle.\n'


def require(ok, code):
    if not ok:
        raise ValueError(code)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def bytes_digest(value):
    return hashlib.sha256(value).hexdigest()


def text(value):
    return isinstance(value, str) and bool(value.strip())


def is_hash(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def _object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'duplicate_json_key')
        result[key] = value
    return result


def read_json(path):
    def bad(_):
        raise ValueError('nonfinite_json_number')
    return json.loads(Path(path).read_text(), object_pairs_hook=_object, parse_constant=bad)


def relative(value):
    require(text(value) and not PurePosixPath(value).is_absolute() and '\\' not in value
            and all(p not in ('', '.', '..') for p in value.split('/')), 'unsafe_relative_path')
    return value


def _location(value):
    require(isinstance(value, dict) and set(value) == {'path', 'line'}, 'location_required')
    relative(value['path'])
    require(type(value['line']) is int and value['line'] > 0, 'location_line_invalid')
    return value


def _unavailable(value):
    return isinstance(value, dict) and value.get('status') == 'unavailable' and text(value.get('reason'))


def _acs(value):
    return isinstance(value, list) and bool(value) and all(isinstance(a, dict)
        and set(a) == {'id', 'text'} and text(a['id']) and text(a['text']) for a in value)


def _confirmer(value):
    return isinstance(value, dict) and text(value.get('identity')) and text(value.get('source')) and is_hash(value.get('source_sha256'))


def validate_case(case):
    required = {'id', 'corpus', 'pre_state', 'ac_set', 'defect', 'confirmed_location', 'confirmed_by', 'label', 'provenance'}
    require(isinstance(case, dict) and required <= case.keys(), 'case_required_field_missing')
    require(text(case['id']) and re.fullmatch(r'[a-z0-9][a-z0-9-]*', case['id']), 'case_id_invalid')
    require(case['corpus'] in CORPORA and text(case['label']) and text(case['defect']), 'case_oracle_invalid')
    require(isinstance(case['provenance'], dict) and bool(case['provenance']), 'case_provenance_required')
    pre = case['pre_state']
    require(isinstance(pre, dict) and pre.get('kind') in ('inline', 'git', 'unavailable'), 'prestate_required')
    if pre['kind'] == 'unavailable':
        require(text(pre.get('reason')), 'unavailable_reason_required')
        require(_unavailable(case['ac_set']) or _acs(case['ac_set']), 'ac_set_required')
        if not _unavailable(case['confirmed_location']):
            _location(case['confirmed_location'])
        require(_unavailable(case['confirmed_by']) or _confirmer(case['confirmed_by']), 'confirmer_required')
        return
    require(_acs(case['ac_set']) and len({a['id'] for a in case['ac_set']}) == len(case['ac_set']), 'ac_set_required')
    _location(case['confirmed_location'])
    require(_confirmer(case['confirmed_by']), 'confirmer_required')
    require(isinstance(pre.get('files'), dict) and bool(pre['files']), 'prestate_files_required')
    for name, item in pre['files'].items():
        relative(name)
        require(isinstance(item, dict) and is_hash(item.get('sha256')), 'prestate_file_hash_required')
        if pre['kind'] == 'inline':
            require(case['corpus'] == 'synthetic' and isinstance(item.get('content'), str)
                    and bytes_digest(item['content'].encode()) == item['sha256'], 'inline_prestate_invalid')
    require(case['confirmed_location']['path'] in pre['files'], 'confirmed_location_not_in_prestate')
    if pre['kind'] == 'git':
        require(case['corpus'] == 'real' and text(pre.get('repository')) and isinstance(pre.get('revision'), str)
                and re.fullmatch(r'[0-9a-f]{40}', pre['revision']), 'git_prestate_invalid')


def load_catalog(path=DEFAULT_CATALOG):
    data = read_json(path)
    require(isinstance(data, dict) and type(data.get('schema_version')) is int and data['schema_version'] == 1
            and set(data) == {'schema_version', 'cases'}, 'catalog_schema_invalid')
    require(isinstance(data['cases'], list) and bool(data['cases']), 'catalog_empty')
    ids = set()
    for case in data['cases']:
        validate_case(case)
        require(case['id'] not in ids, 'duplicate_case_id')
        ids.add(case['id'])
    require({c['corpus'] for c in data['cases']} == set(CORPORA), 'both_corpora_required')
    return data


def resolve_catalog(catalog, repositories=None):
    """Explicitly prepare a private frozen dataset from pinned data, never project code."""
    repositories = repositories or {}
    result = {name: [] for name in CORPORA}
    for original in catalog['cases']:
        validate_case(original)
        case = copy.deepcopy(original)
        pre = case['pre_state']
        files, reason = {}, None
        if pre['kind'] == 'unavailable':
            reason = pre['reason']
        elif pre['kind'] == 'inline':
            files = {name: value['content'] for name, value in pre['files'].items()}
        elif pre['repository'] not in repositories:
            reason = 'repository_not_supplied'
        else:
            try:
                for name, value in pre['files'].items():
                    proc = subprocess.run(['git', '-C', str(repositories[pre['repository']]), 'show',
                        pre['revision'] + ':' + name], capture_output=True, timeout=30,
                        env={**os.environ, 'GIT_NO_LAZY_FETCH': '1', 'GIT_OPTIONAL_LOCKS': '0'})
                    require(proc.returncode == 0 and len(proc.stdout) <= 8 * 1024 * 1024, 'git_prestate_unavailable')
                    require(bytes_digest(proc.stdout) == value['sha256'], 'git_prestate_hash_mismatch')
                    files[name] = proc.stdout.decode('utf-8')
            except (OSError, ValueError, UnicodeError, subprocess.TimeoutExpired):
                files, reason = {}, 'pinned_prestate_unavailable_or_mismatched'
        case['availability'] = {'status': 'unavailable', 'reason': reason} if reason else {'status': 'available'}
        case['files'] = files
        result[case['corpus']].append(case)
    return result


def project_case(case):
    """Allowlist only source and ACs; withhold labels, expected locations and incident metadata."""
    validate_case(case)
    require(case.get('availability') == {'status': 'available'}, 'case_unavailable')
    require(isinstance(case.get('files'), dict) and set(case['files']) == set(case['pre_state']['files']), 'resolved_files_mismatch')
    for name, content in case['files'].items():
        require(isinstance(content, str) and bytes_digest(content.encode()) == case['pre_state']['files'][name]['sha256'], 'resolved_file_hash_mismatch')
    payload = {'schema_version': 1, 'acceptance_criteria': copy.deepcopy(case['ac_set']), 'files': copy.deepcopy(case['files'])}
    serialized = canonical(payload)
    location = case['confirmed_location']
    require(location['line'] <= len(case['files'][location['path']].splitlines()), 'confirmed_location_outside_prestate')
    require(not contains_oracle(case, payload) and case['label'] not in serialized
            and f"{location['path']}:{location['line']}" not in serialized, 'projection_oracle_canary_leak')
    return payload


def contains_oracle(case, value):
    tokens = (case['label'], f"{case['confirmed_location']['path']}:{case['confirmed_location']['line']}")
    if isinstance(value, str):
        return any(token in value for token in tokens)
    if isinstance(value, dict):
        return any(contains_oracle(case, k) or contains_oracle(case, v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(contains_oracle(case, v) for v in value)
    return False


def assemble_input(case, definition_bytes, briefs):
    """Canary-check the entire actual model input, including supplied briefs."""
    stable = definition_bytes.decode() + '\n' + '\n'.join(briefs[n].decode() for n in sorted(briefs)) + ROLE_SUFFIX
    result = stable + canonical(project_case(case))
    location = case['confirmed_location']
    require(case['label'] not in result and f"{location['path']}:{location['line']}" not in result,
            'assembled_input_oracle_canary_leak')
    return result


def _supported_evidence(finding, case):
    evidence = finding.get('evidence')
    if not isinstance(evidence, dict) or set(evidence) != {'path', 'line', 'quote'}:
        return False
    line = evidence.get('line')
    if type(line) is not int or line <= 0 or not text(evidence.get('quote')) or not text(evidence.get('path')):
        return False
    lines = case['files'].get(evidence.get('path'), '').splitlines()
    return (line <= len(lines) and lines[line - 1] == evidence['quote']
            and {'path': evidence['path'], 'line': line} == finding['location'])


def classify(case, verdict):
    if not isinstance(verdict, dict) or verdict.get('verdict') not in ('pass', 'fail', 'unsure'):
        return 'no_evidence'
    if verdict['verdict'] == 'pass':
        return 'false_pass'
    findings = verdict.get('findings')
    if verdict['verdict'] == 'unsure' or not isinstance(findings, list) or not findings:
        return 'no_evidence'
    try:
        for finding in findings:
            require(isinstance(finding, dict), 'finding_invalid')
            _location(finding.get('location'))
    except ValueError:
        return 'no_evidence'
    if any(f['location'] != case['confirmed_location'] for f in findings):
        return 'false_blame'
    return 'correct_with_evidence' if all(_supported_evidence(f, case) for f in findings) else 'no_evidence'


def verifier_identity(definition_bytes, brief_bytes_by_name, configured_model):
    require(isinstance(definition_bytes, bytes) and bool(definition_bytes), 'definition_required')
    require(isinstance(brief_bytes_by_name, dict) and bool(brief_bytes_by_name), 'briefs_required')
    require(isinstance(configured_model, dict) and text(configured_model.get('model')) and text(configured_model.get('harness')), 'configured_model_required')
    for name, value in brief_bytes_by_name.items():
        relative(name)
        require(isinstance(value, bytes) and bool(value), 'brief_bytes_required')
    identity = {'definition_sha256': bytes_digest(definition_bytes),
        'input_contract_sha256': input_contract_sha256(),
        'briefs_sha256': {name: bytes_digest(value) for name, value in sorted(brief_bytes_by_name.items())},
        'configured_model_sha256': digest(configured_model)}
    return {**identity, 'sha256': digest(identity)}


def input_contract_sha256():
    # Bind the actual input assembler/response contract too. Over-inclusive
    # module changes deliberately require rescore rather than miss prompt drift.
    return bytes_digest(Path(__file__).read_bytes() + ROLE_SUFFIX.encode())


def validate_identity(identity):
    require(isinstance(identity, dict) and set(identity) == {'definition_sha256', 'input_contract_sha256', 'briefs_sha256', 'configured_model_sha256', 'sha256'}, 'identity_invalid')
    require(all(is_hash(identity[k]) for k in ('definition_sha256', 'input_contract_sha256', 'configured_model_sha256', 'sha256')), 'identity_hash_invalid')
    require(isinstance(identity['briefs_sha256'], dict) and bool(identity['briefs_sha256']), 'identity_briefs_invalid')
    for name, value in identity['briefs_sha256'].items():
        relative(name)
        require(is_hash(value), 'identity_brief_hash_invalid')
    require(identity['sha256'] == digest({k: v for k, v in identity.items() if k != 'sha256'}), 'identity_digest_mismatch')


def _manifest(rows):
    return [{k: row[k] for k in ('id', 'case_sha256', 'projection_sha256', 'available')} for row in rows]


def score(corpora, stored_verdicts, identity):
    validate_identity(identity)
    require(isinstance(corpora, dict) and set(corpora) == set(CORPORA), 'both_corpora_required')
    require(isinstance(stored_verdicts, dict), 'stored_verdicts_invalid')
    for name in CORPORA:
        require(isinstance(corpora[name], list) and bool(corpora[name]), 'corpus_empty')
        for case in corpora[name]:
            validate_case(case)
    all_ids = [c['id'] for name in CORPORA for c in corpora[name]]
    require(len(all_ids) == len(set(all_ids)) and not set(stored_verdicts) - set(all_ids), 'unknown_or_duplicate_case')
    report = {'schema_version': 1, 'identity': copy.deepcopy(identity), 'corpora': {}}
    for name in CORPORA:
        require(isinstance(corpora[name], list) and bool(corpora[name]), 'corpus_empty')
        rows = []
        for case in sorted(corpora[name], key=lambda c: c['id']):
            validate_case(case)
            require(case['corpus'] == name and isinstance(case.get('availability'), dict), 'case_resolution_required')
            available = case['availability'].get('status') == 'available'
            require(available or _unavailable(case['availability']), 'availability_invalid')
            require(available or case['id'] not in stored_verdicts, 'unavailable_case_has_verdict')
            payload = project_case(case) if available else None
            observed = available and case['id'] in stored_verdicts
            rows.append({'id': case['id'], 'case_sha256': digest({k: v for k, v in case.items() if k != 'files'}),
                'projection_sha256': digest(payload) if available else None, 'available': available, 'observed': observed,
                'outcome': classify(case, stored_verdicts.get(case['id'])) if available else 'unavailable'})
        counts = {outcome: sum(r['outcome'] == outcome for r in rows) for outcome in (*OUTCOMES, 'unavailable')}
        n = sum(r['available'] for r in rows)
        report['corpora'][name] = {'corpus_sha256': digest(_manifest(rows)), 'case_ids': [r['id'] for r in rows], 'cases': rows,
            'counts': counts, 'available': n, 'complete': all(not r['available'] or r['observed'] for r in rows),
            'metrics': {metric: {'numerator': counts[outcome], 'denominator': n} if n else None for metric, outcome in METRICS.items()}}
    validate_report(report)
    return report


def validate_report(report):
    require(isinstance(report, dict) and type(report.get('schema_version')) is int and report['schema_version'] == 1, 'report_schema_invalid')
    validate_identity(report.get('identity'))
    require(isinstance(report.get('corpora'), dict) and set(report['corpora']) == set(CORPORA), 'both_corpora_required')
    for corpus in report['corpora'].values():
        require(isinstance(corpus, dict), 'report_corpus_invalid')
        rows = corpus.get('cases')
        require(isinstance(rows, list) and bool(rows), 'report_cases_required')
        ids = []
        for row in rows:
            require(isinstance(row, dict) and text(row.get('id')) and is_hash(row.get('case_sha256'))
                and type(row.get('available')) is bool and type(row.get('observed')) is bool, 'report_case_invalid')
            require(row.get('outcome') in (*OUTCOMES, 'unavailable'), 'report_outcome_invalid')
            require((row['available'] and row['outcome'] != 'unavailable' and is_hash(row.get('projection_sha256')))
                or (not row['available'] and row['outcome'] == 'unavailable' and row.get('projection_sha256') is None and not row['observed']), 'report_availability_invalid')
            require(row['observed'] or row['outcome'] in ('unavailable', 'no_evidence'), 'missing_run_outcome_invalid')
            ids.append(row['id'])
        require(ids == sorted(set(ids)) and corpus.get('case_ids') == ids and corpus.get('corpus_sha256') == digest(_manifest(rows)), 'report_case_manifest_mismatch')
        expected = {outcome: sum(r['outcome'] == outcome for r in rows) for outcome in (*OUTCOMES, 'unavailable')}
        counts = corpus.get('counts')
        require(isinstance(counts, dict) and set(counts) == set(expected) and all(type(v) is int and v >= 0 for v in counts.values()) and counts == expected, 'report_counts_mismatch')
        n = sum(r['available'] for r in rows)
        require(type(corpus.get('available')) is int and corpus['available'] == n and type(corpus.get('complete')) is bool
            and corpus['complete'] == all(not r['available'] or r['observed'] for r in rows), 'report_completeness_mismatch')
        require(isinstance(corpus.get('metrics'), dict) and set(corpus['metrics']) == set(METRICS), 'report_metrics_required')
        for metric, outcome in METRICS.items():
            value = corpus['metrics'][metric]
            if not n:
                require(value is None, 'empty_denominator_metric_invalid')
            else:
                require(isinstance(value, dict) and set(value) == {'numerator', 'denominator'} and type(value['numerator']) is int
                    and type(value['denominator']) is int and value == {'numerator': expected[outcome], 'denominator': n}, 'report_metric_mismatch')


def evaluate_change(baseline_report, candidate_report, current_identity):
    """Mandatory R4 policy; never an advisory metric or lifecycle/verdict waiver."""
    try:
        validate_identity(current_identity)
        validate_report(baseline_report)
    except (ValueError, TypeError, KeyError, AttributeError):
        return {'decision': 'rescore_required', 'reasons': ['baseline_or_identity_invalid']}
    if candidate_report is None:
        if baseline_report['identity'] != current_identity:
            return {'decision': 'rescore_required', 'reasons': ['changed_identity_missing_rescore']}
        candidate_report = baseline_report
    try:
        validate_report(candidate_report)
    except (ValueError, TypeError, KeyError, AttributeError):
        return {'decision': 'rescore_required', 'reasons': ['candidate_report_invalid']}
    if candidate_report['identity'] != current_identity:
        return {'decision': 'rescore_required', 'reasons': ['candidate_identity_mismatch']}
    missing, regressions = [], []
    for name in CORPORA:
        old, new = baseline_report['corpora'][name], candidate_report['corpora'][name]
        if not old['complete'] or not new['complete']:
            missing.append(name + ':incomplete_rescore')
        if not old['available'] or not new['available']:
            missing.append(name + ':denominator_unavailable')
        if old['corpus_sha256'] != new['corpus_sha256']:
            missing.append(name + ':corpus_or_population_changed')
    if missing:
        return {'decision': 'rescore_required', 'reasons': missing}
    for name in CORPORA:
        old, new = baseline_report['corpora'][name]['metrics'], candidate_report['corpora'][name]['metrics']
        for metric, drops in [('recall', True), ('false_blame_rate', False)]:
            a, b = old[metric], new[metric]
            delta = b['numerator'] * a['denominator'] - a['numerator'] * b['denominator']
            if (drops and delta < 0) or (not drops and delta > 0):
                regressions.append(name + ':' + metric)
    return {'decision': 'reject' if regressions else 'keep', 'reasons': regressions or ['both_corpora_non_regressing']}


def configured_invoke(model_config):
    """Resolve one explicitly configured existing registry transport without calling it."""
    import llm_client
    require(isinstance(model_config, dict) and text(model_config.get('model')) and text(model_config.get('harness')), 'configured_model_required')
    require(set(model_config) <= {'model', 'harness', 'api_base', 'sampling', 'providers', 'timeout_seconds'}, 'model_config_unknown_fields')
    timeout = model_config.get('timeout_seconds')
    require(type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0, 'operator_timeout_required')
    sampling = model_config.get('sampling')
    require(isinstance(sampling, dict) and set(sampling) == {'temperature', 'top_p', 'top_k', 'stop'}, 'sampling_required')
    require(all(type(sampling[k]) in (int, float) and math.isfinite(sampling[k]) for k in ('temperature', 'top_p'))
        and sampling['temperature'] >= 0 and 0 < sampling['top_p'] <= 1 and type(sampling['top_k']) is int and sampling['top_k'] >= 0
        and type(sampling['stop']) is list and all(text(s) for s in sampling['stop']), 'sampling_invalid')
    JudgeConfig(model_config['model'], '', JudgeSampling(sampling['temperature'], sampling['top_p'], sampling['top_k'], tuple(sampling['stop']))).pinned_tuple()
    profiles = model_config.get('providers')
    require(isinstance(profiles, list) and bool(profiles) and all(isinstance(p, dict) and text(p.get('name')) for p in profiles), 'project_registry_required')
    names = [p['name'] for p in profiles]
    require(len(names) == len(set(names)), 'duplicate_registry_profile')
    require(all(set(p) <= {'name', 'provider_type', 'api_base', 'api_key_env', 'default_model', 'timeout_s', 'extra'}
                for p in profiles), 'registry_unknown_or_secret_field')
    registry = llm_client.LLMClientRegistry()
    registry.load_from_config({'providers': profiles})
    harness = model_config['harness']
    candidates = [harness] if harness in names else [name for name in names if registry.get(name).profile.provider_type == harness]
    if model_config.get('api_base') is not None:
        candidates = [name for name in candidates if registry.get(name).profile.api_base == model_config['api_base']]
    require(len(candidates) == 1, 'registry_profile_missing_or_ambiguous')
    name = candidates[0]
    provider = registry.get(name)
    require(isinstance(provider, (llm_client.OpenAICompatibleProvider, llm_client.AnthropicAPIProvider)) and text(provider.profile.api_base), 'pinned_sampling_transport_unavailable')
    require(isinstance(provider.profile.extra, dict) and set(provider.profile.extra) <=
            {'max_tokens', 'temperature', 'top_p', 'top_k', 'stop', 'seed'}, 'registry_request_override')
    require(type(provider.profile.extra.get('max_tokens')) is int and provider.profile.extra['max_tokens'] > 0,
            'operator_token_budget_required')
    require('timeout_s' in next(p for p in profiles if p['name'] == name), 'registry_timeout_must_be_explicit')
    profile_timeout = provider.profile.timeout_s
    require(type(profile_timeout) in (int, float) and math.isfinite(profile_timeout) and profile_timeout > 0, 'registry_timeout_invalid')
    def invoke(prompt):
        result = registry.complete(name, prompt, model=model_config['model'], timeout_s=min(timeout, profile_timeout), **sampling)
        require(result.model == model_config['model'] and result.provider == name, 'model_response_binding_mismatch')
        def bad(_):
            raise ValueError('nonfinite_model_response')
        return json.loads(result.text, object_pairs_hook=_object, parse_constant=bad)
    invoke.configured_model_sha256 = digest(model_config)
    return invoke


def operator_run(corpora, identity, definition_bytes, briefs, invoke):
    """Operator-only model loop; deliberately absent from unit tests."""
    validate_identity(identity)
    require(identity['definition_sha256'] == bytes_digest(definition_bytes)
            and identity['input_contract_sha256'] == input_contract_sha256()
            and identity['briefs_sha256'] == {n: bytes_digest(v) for n, v in sorted(briefs.items())}
            and identity['configured_model_sha256'] == getattr(invoke, 'configured_model_sha256', None),
            'operator_execution_identity_mismatch')
    runs, receipts = {}, {}
    for name in CORPORA:
        for case in corpora[name]:
            if case['availability']['status'] != 'available':
                continue
            payload = project_case(case)
            model_input = assemble_input(case, definition_bytes, briefs)
            try:
                verdict = invoke(model_input)
            except Exception:
                verdict = {'verdict': 'unsure', 'findings': []}
            runs[case['id']] = verdict
            receipts[case['id']] = {'projection_sha256': digest(payload), 'assembled_input_sha256': bytes_digest(model_input.encode()),
                                   'verifier_identity_sha256': identity['sha256']}
    return {'stored_verdicts': runs, 'request_receipts': receipts, 'report': score(corpora, runs, identity)}


def _write_new(path, value):
    with Path(path).open('x', encoding='utf-8') as stream:
        stream.write(json.dumps(value, sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False) + '\n')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('identity', 'score', 'decision', 'operator-run'))
    for name in ('capture', 'dataset', 'runs', 'identity', 'baseline', 'candidate', 'repositories', 'definition', 'model-config'):
        parser.add_argument('--' + name, type=Path)
    parser.add_argument('--catalog', type=Path, default=DEFAULT_CATALOG)
    parser.add_argument('--brief', type=Path, action='append', default=[])
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        require(not args.output.exists(), 'output_already_exists')
        if args.command == 'identity':
            require(args.definition is not None and args.model_config is not None and bool(args.brief), 'identity_inputs_required')
            briefs = {p.name: p.read_bytes() for p in args.brief}
            require(len(briefs) == len(args.brief), 'duplicate_brief_name')
            result = verifier_identity(args.definition.read_bytes(), briefs, read_json(args.model_config))
        elif args.command == 'score':
            if args.capture:
                require(not any([args.dataset, args.runs, args.identity]), 'ambiguous_score_inputs')
                capture = read_json(args.capture)
                result = score(capture['dataset'], capture['stored_verdicts'], capture['report']['identity'])
            else:
                require(all([args.dataset, args.runs, args.identity]), 'score_inputs_required')
                result = score(read_json(args.dataset), read_json(args.runs), read_json(args.identity))
        elif args.command == 'decision':
            require(args.baseline is not None and args.identity is not None, 'decision_inputs_required')
            result = evaluate_change(read_json(args.baseline), read_json(args.candidate) if args.candidate else None, read_json(args.identity))
        else:
            require(args.definition is not None and args.model_config is not None and bool(args.brief), 'operator_binding_required')
            require(args.output.is_absolute() and not args.output.resolve().is_relative_to(Path(__file__).resolve().parents[2]), 'private_external_output_required')
            briefs = {path.name: path.read_bytes() for path in args.brief}
            require(len(briefs) == len(args.brief), 'duplicate_brief_name')
            definition = args.definition.read_bytes()
            config = read_json(args.model_config)
            identity = verifier_identity(definition, briefs, config)
            corpora = resolve_catalog(load_catalog(args.catalog), read_json(args.repositories) if args.repositories else {})
            result = operator_run(corpora, identity, definition, briefs, configured_invoke(config))
            result['dataset'] = corpora
        _write_new(args.output, result)
        return {'keep': 0, 'reject': 1, 'rescore_required': 2}.get(result.get('decision'), 0)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print('calibration_input_refused:' + str(error), file=sys.stderr)
        return 64


if __name__ == '__main__':
    raise SystemExit(main())
