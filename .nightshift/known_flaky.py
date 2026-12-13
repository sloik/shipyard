#!/usr/bin/env python3
"""SPEC300: project-owned known flakes, read exclusively from caller-pinned Git refs.

This policy qualifies observed test failures; it never changes native results,
creates a register, executes candidate code, retries a suite or grants integration
or lifecycle authority. An absent register adds no wire fields.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from typing import Any, Callable, Mapping
import xml.etree.ElementTree as ET

import yaml

REGISTER = '.nightshift/known-flaky.yaml'
ENTRY_FIELDS = frozenset({'test_id', 'symptom_pattern', 'evidence', 'fix_spec', 'added', 'paths', 'owner_authorization'})
OWNER_FIELDS = frozenset({'by', 'date', 'reference'})
EXCERPT_LIMIT = 2000
REPORT_BEGIN = '<!-- NIGHTSHIFT-KNOWN-FLAKY-BEGIN -->'
REPORT_END = '<!-- NIGHTSHIFT-KNOWN-FLAKY-END -->'


class RegisterError(ValueError):
    pass


class UniqueLoader(yaml.SafeLoader):
    """Ambiguous duplicate YAML fields are malformed, including authorization."""


def _unique_mapping(loader, node, deep=False):
    explicit = set()
    for key_node, _value_node in node.value:
        if key_node.tag == 'tag:yaml.org,2002:merge':
            continue
        key = loader.construct_object(key_node, deep=deep)
        try:
            if key in explicit:
                raise RegisterError('duplicate YAML field: ' + str(key))
            explicit.add(key)
        except TypeError as error:
            raise RegisterError('unhashable YAML field') from error
    loader.flatten_mapping(node)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _iso_date(value):
    if type(value) is date:
        return value.isoformat()
    if not isinstance(value, str) or re.fullmatch(r'\d{4}-\d{2}-\d{2}', value) is None:
        raise RegisterError('expected ISO date')
    try:
        date.fromisoformat(value)
    except ValueError as error:
        raise RegisterError('expected ISO date') from error
    return value


def _relative(value, *, glob=False):
    if not _text(value) or '\\' in value or '\x00' in value:
        return False
    path = PurePosixPath(value)
    return not path.is_absolute() and '..' not in path.parts and bool(path.parts) and value == path.as_posix()


def git_environment():
    # Neither Git repository selection nor a register path comes from environment.
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_NO_REPLACE_OBJECTS='1', GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0')
    return env


def _git(repo, *args):
    try:
        proc = subprocess.run(['git', '-C', str(repo), *args], env=git_environment(),
                              capture_output=True, check=False)
    except OSError as error:
        raise RegisterError('trusted Git input unavailable') from error
    if type(proc.returncode) is not int or proc.returncode or not isinstance(proc.stdout, bytes):
        raise RegisterError('trusted Git input unavailable')
    return proc.stdout


class GitView:
    """Blob-only Git reads; index mode is for edit validation, never for waivers."""
    def __init__(self, repo: Path, ref: str, *, staged=False):
        self.repo = Path(repo).resolve()
        self.staged = staged
        self.git_root = Path(_git(self.repo, 'rev-parse', '--show-toplevel').decode().strip()).resolve()
        relative = self.repo.relative_to(self.git_root).as_posix()
        self.prefix = '' if relative == '.' else relative + '/'
        self.ref = 'INDEX' if staged else _git(self.repo, 'rev-parse', '--verify', '--end-of-options', str(ref) + '^{commit}').decode().strip()
        self._paths = None

    def paths(self):
        if self._paths is None:
            raw = _git(self.git_root, 'ls-files', '--stage', '-z') if self.staged else _git(self.git_root, 'ls-tree', '-rz', '--full-tree', self.ref)
            result = {}
            for item in raw.split(b'\0'):
                if not item:
                    continue
                info, name = item.split(b'\t', 1)
                fields = info.decode().split()
                mode, oid = (fields[0], fields[1]) if self.staged else (fields[0], fields[2])
                if self.staged and fields[2] != '0':
                    raise RegisterError('unmerged register/reference index')
                if mode in {'100644', '100755'}:
                    decoded = name.decode('utf-8', 'surrogateescape')
                    if decoded.startswith(self.prefix):
                        result[decoded[len(self.prefix):]] = oid
            self._paths = result
        return self._paths

    def blob(self, name):
        if not _relative(name):
            return None
        oid = self.paths().get(name)
        if oid is None:
            return None
        body = _git(self.repo, 'cat-file', 'blob', oid)
        return body

    def reference_paths(self, reference):
        if not _text(reference):
            return []
        if _relative(reference) and reference in self.paths():
            return [reference]
        matches = []
        for name in self.paths():
            if not name.endswith('.md') or not name.startswith(('.nightshift/specs/', '.nightshift/knowledge/', 'docs/')):
                continue
            stem = PurePosixPath(name).stem
            if stem == reference or stem.startswith(reference + '-'):
                body = self.blob(name).decode('utf-8', 'replace')
                front = _frontmatter(body)
                if stem == reference or isinstance(front, dict) and front.get('id') == reference:
                    matches.append(name)
        return matches

    def resolves(self, reference):
        return len(self.reference_paths(reference)) == 1

    def fix_status(self, spec_id):
        paths = self.reference_paths(spec_id)
        if len(paths) != 1:
            return None
        return (_frontmatter(self.blob(paths[0]).decode('utf-8', 'replace')) or {}).get('status')


def _frontmatter(text):
    try:
        return yaml.load(text.split('---', 2)[1], Loader=UniqueLoader) if text.startswith('---\n') else {}
    except (IndexError, ValueError, yaml.YAMLError):
        return {}


def validate_document(document, *, resolve_reference: Callable[[str], bool], fix_status=lambda _id: None):
    """Schema oracle; production callers supply the actual pinned GitView resolver."""
    errors, warnings, normalized = [], [], []
    if not isinstance(document, dict) or set(document) != {'schema_version', 'entries'}:
        return {'valid': False, 'errors': ['register fields must be exactly schema_version and entries'], 'warnings': [], 'entries': []}
    if type(document['schema_version']) is not int or document['schema_version'] != 1 or not isinstance(document['entries'], list):
        return {'valid': False, 'errors': ['unsupported schema_version or non-list entries'], 'warnings': [], 'entries': []}
    seen = set()
    for number, entry in enumerate(document['entries']):
        try:
            if not isinstance(entry, dict) or set(entry) != ENTRY_FIELDS:
                raise RegisterError('entry fields must match the exact schema')
            if not all(_text(entry[key]) for key in ['test_id', 'symptom_pattern', 'evidence', 'fix_spec']):
                raise RegisterError('entry text fields must be nonempty strings')
            test = entry['test_id']
            if test in seen or any(char in test for char in '*?[]'):
                raise RegisterError('duplicate test_id or glob characters in test_id')
            seen.add(test)
            if entry['fix_spec'] != 'awaiting' and re.fullmatch(r'(?:SPEC|BUG|NFR)-[A-Z0-9]+(?:-[A-Z0-9]+)*', entry['fix_spec']) is None:
                raise RegisterError('fix_spec must be an owning spec ID or awaiting')
            try:
                re.compile(entry['symptom_pattern'])
            except re.error as error:
                raise RegisterError('invalid symptom_pattern regex') from error
            paths = entry['paths']
            if not isinstance(paths, list) or not paths or not all(_relative(path, glob=True) for path in paths):
                raise RegisterError('paths must be nonempty project-relative globs')
            owner = entry['owner_authorization']
            if not isinstance(owner, dict) or set(owner) != OWNER_FIELDS:
                raise RegisterError('owner_authorization fields must match the exact schema')
            if not _text(owner['by']) or re.fullmatch(r'human:\S(?:.*\S)?', owner['by']) is None:
                raise RegisterError('owner_authorization.by must name human: identity')
            if not _text(owner['reference']) or not resolve_reference(owner['reference']):
                raise RegisterError('owner authorization reference is unresolvable or ambiguous')
            copied = {**entry, 'added': _iso_date(entry['added']), 'paths': list(paths),
                      'owner_authorization': {**owner, 'date': _iso_date(owner['date'])}}
            normalized.append(copied)
            if entry['fix_spec'] != 'awaiting' and fix_status(entry['fix_spec']) == 'done':
                warnings.append('fix_spec_done')
        except (RegisterError, TypeError) as error:
            errors.append(f'entry {number}: {error}')
    return {'valid': not errors, 'errors': errors, 'warnings': warnings, 'entries': normalized if not errors else []}


@dataclass(frozen=True)
class Register:
    present: bool
    source: str
    revision: str
    blob_sha256: str | None
    entries: tuple
    errors: tuple = ()
    warnings: tuple = ()

    def reference(self, test_id):
        return f'{self.revision}:{REGISTER}#test_id={test_id}'


def load_register(repo, trusted_ref, *, source, staged=False):
    if source not in {'baseline', 'main', 'validation'} or staged and source != 'validation':
        raise RegisterError('register trust source refused')
    view, body = None, None
    try:
        view = GitView(Path(repo), trusted_ref, staged=staged)
        body = view.blob(REGISTER)
        # A symlink is present but not an acceptable project-owned register blob.
        if body is None:
            raw = _git(view.git_root, 'ls-files', '--stage', '--', view.prefix + REGISTER) if staged else _git(view.git_root, 'ls-tree', view.ref, '--', view.prefix + REGISTER)
            if raw.strip():
                raise RegisterError('register must be a regular Git blob')
            return Register(False, source, view.ref, None, ())
        data = yaml.load(body.decode('utf-8'), Loader=UniqueLoader)
        result = validate_document(data, resolve_reference=view.resolves, fix_status=view.fix_status)
        return Register(True, source, view.ref, hashlib.sha256(body).hexdigest(), tuple(result['entries']), tuple(result['errors']), tuple(result['warnings']))
    except (RegisterError, ValueError, UnicodeError, yaml.YAMLError) as error:
        return Register(True, source, view.ref if view is not None else '',
                        hashlib.sha256(body).hexdigest() if body is not None else None, (), (str(error),))


def changed_paths(repo, baseline, head):
    before = _git(repo, 'rev-parse', '--verify', '--end-of-options', str(baseline) + '^{commit}').decode().strip()
    after = _git(repo, 'rev-parse', '--verify', '--end-of-options', str(head) + '^{commit}').decode().strip()
    # --no-renames retains both removed and added paths, including renamed tests.
    git_root = Path(_git(repo, 'rev-parse', '--show-toplevel').decode().strip()).resolve()
    raw = _git(git_root, 'diff', '--no-ext-diff', '--no-textconv', '--no-renames', '--no-relative', '--name-only', '-z', before, after, '--')
    relative = Path(repo).resolve().relative_to(git_root).as_posix()
    prefix = '' if relative == '.' else relative + '/'
    names = [path.decode('utf-8', 'surrogateescape') for path in raw.split(b'\0') if path]
    return tuple(name[len(prefix):] for name in names if name.startswith(prefix))


def normal_sample(sample):
    if not isinstance(sample, Mapping) or sample.get('executed') is not True or sample.get('reused'):
        return False
    for field in ['passed', 'failed', 'skipped']:
        if type(sample.get(field, 0)) is not int or sample.get(field, 0) < 0:
            return False
    names = sample.get('failing')
    if not isinstance(names, list) or any(not _text(name) for name in names) or len(names) != len(set(names)):
        return False
    if sample.get('failed', len(names)) != len(names) or sample.get('passed', 0) + sample.get('failed', 0) == 0:
        return False
    if any(sample.get(key) for key in ['timed_out', 'crashed', 'launch_failed', 'summary_mismatch']):
        return False
    for field in ['native_exit', 'exit_code']:
        if field in sample and (type(sample[field]) is not int or sample[field] < 0 or sample[field] in {124, 126, 127, 137, 139}):
            return False
    for field in ['suite_state', 'execution_state']:
        if field in sample and sample[field] not in {'normal', 'completed'}:
            return False
    process = sample.get('process')
    if process is not None:
        if not isinstance(process, Mapping) or process.get('state') != 'completed':
            return False
        native_exit = process.get('native_exit_code')
        if type(native_exit) is not int or native_exit < 0 or native_exit in {124, 126, 127, 137, 139}:
            return False
        if (native_exit == 0) != (sample.get('failed', 0) == 0):
            return False
    if sample.get('identity_ambiguous'):
        return False
    return True


def path_matches(path, pattern):
    """Project-relative glob: ** crosses zero or more complete directories.

    Segment fnmatch retains bracket/negation syntax, while * and ? cannot
    silently cross a separator. A literal directory protects its descendants.
    """
    names, patterns = tuple(path.split('/')), tuple(pattern.rstrip('/').split('/'))
    if not any(char in pattern for char in '*?[') and path.startswith(pattern.rstrip('/') + '/'):
        return True
    previous = [True] + [False] * len(names)
    for component in patterns:
        following = [False] * (len(names) + 1)
        if component == '**':
            following[0] = previous[0]
            for index in range(1, len(names) + 1):
                following[index] = previous[index] or following[index - 1]
        else:
            for index, name in enumerate(names, 1):
                following[index] = previous[index - 1] and fnmatch.fnmatchcase(name, component)
        previous = following
    return previous[-1]


def qualify(register: Register, samples, paths, *, command_kind='test', launch_failures=()):
    """All observed failures must individually pass every guard; no native field is rewritten."""
    waived, reasons, excerpts = set(), {}, {}
    failing = sorted({name for sample in samples for name in sample.get('failing', [])})
    entries = {entry['test_id']: entry for entry in register.entries}
    for test in failing:
        entry = entries.get(test)
        observed = [sample for sample in samples if test in sample.get('failing', [])]
        reason = None
        if command_kind != 'test': reason = 'non_test_command'
        elif register.source not in {'baseline', 'main'} or re.fullmatch(r'[0-9a-f]{40}', register.revision) is None: reason = 'untrusted_register_source'
        elif register.errors: reason = 'malformed_register'
        elif REGISTER in paths: reason = 'candidate_register_write_forbidden'
        elif entry is None: reason = 'unregistered'
        elif any(path_matches(path, pattern) for path in paths for pattern in entry['paths']): reason = 'registered_path_touched'
        elif launch_failures or any(not normal_sample(sample) for sample in samples): reason = 'abnormal_execution'
        elif any(test in sample.get('skipped_tests', []) or sample.get('outcomes', {}).get(test) in {'skipped', 'removed', 'renamed'} for sample in samples): reason = 'test_not_failed_at_head'
        elif any(sample.get('outcomes_complete') is True and test not in sample.get('outcomes', {}) for sample in samples): reason = 'test_removed_or_renamed_at_head'
        elif any(test not in sample.get('failing', []) and sample.get('skipped', 0) and sample.get('outcomes', {}).get(test) != 'pass' for sample in samples): reason = 'test_skip_identity_unavailable'
        else:
            messages = [sample.get('failure_messages', {}).get(test) for sample in observed]
            if not messages or any(not _text(message) for message in messages): reason = 'failure_message_missing'
            elif any(re.search(entry['symptom_pattern'], message) is None for message in messages): reason = 'symptom_mismatch'
            else:
                waived.add(test)
                excerpts[test] = messages[-1][:EXCERPT_LIMIT]
        if reason: reasons[test] = reason
    return {'known_flaky_waived': sorted(waived), 'waived_count': len(waived),
            'entry_references': {test: register.reference(test) for test in sorted(waived)},
            'failure_excerpts': excerpts, 'guard_refusals': reasons,
            'register_revision': register.revision, 'register_sha256': register.blob_sha256,
            'register_findings': list(register.errors), 'register_warnings': list(register.warnings)}


def failure_messages(text, failing):
    """Observed text only; ambiguous or missing association grants no waiver."""
    names = set(failing)
    messages = {}
    if text.lstrip().startswith('<'):
        try:
            root = ET.fromstring(text)
            for case in root.iter('testcase'):
                key = f"{case.get('classname')}::{case.get('name')}" if case.get('classname') else str(case.get('name'))
                node = case.find('failure')
                if node is None:
                    node = case.find('error')
                if key in names and node is not None:
                    message = '\n'.join(part for part in [node.get('message', ''), ''.join(node.itertext())] if part)
                    if key in messages:
                        messages.pop(key, None)  # duplicate test identity is not an oracle
                    elif message.strip():
                        messages[key] = message
        except ET.ParseError:
            return {}
    else:
        # Only the final native pytest summary owns names/messages. Inner runner
        # output and arbitrary traceback prose never supply another test's text.
        headers = list(re.finditer(r'^=+ short test summary info =+\s*$', text, re.M))
        outer = text[headers[-1].end():] if headers else text
        for match in re.finditer(r'^(?:FAILED|ERROR) (\S+?)(?: - (.*))?$', outer, re.M):
            name, message = match.groups()
            if name in names and message and message.strip():
                messages[name] = message
        # unittest headers delimit actual per-test diagnostics, independent of
        # summary totals. Repeated/ambiguous ownership never borrows a message.
        rows = list(re.finditer(r'^(?:FAIL|ERROR): (\S+) \(([\w.]+)\)(?: .*)?$', text, re.M))
        for index, match in enumerate(rows):
            method, dotted = match.groups()
            name = dotted if dotted.rsplit('.', 1)[-1] == method else dotted + '.' + method
            if name in names:
                block = text[match.end():rows[index + 1].start() if index + 1 < len(rows) else len(text)]
                if block.strip():
                    messages[name] = block.strip()
        for match in re.finditer(r'^.*?error: -\[(\S+) (\S+)\] : (.+)$', text, re.M):
            name = match[1] + '.' + match[2]
            if name in names:
                messages[name] = match[3]
    return messages


def attach_observations(sample, text):
    """Called only when a trusted register is present: preserve absent wire bytes."""
    outcomes, complete, ambiguous = {}, False, False
    if text.lstrip().startswith('<'):
        try:
            root = ET.fromstring(text)
            complete = root.tag in {'testsuite', 'testsuites'}
            for case in root.iter('testcase'):
                key = f"{case.get('classname')}::{case.get('name')}" if case.get('classname') else str(case.get('name'))
                if key in outcomes:
                    ambiguous = True
                outcomes[key] = 'skipped' if case.find('skipped') is not None else 'fail' if case.find('failure') is not None or case.find('error') is not None else 'pass'
        except ET.ParseError:
            complete = False
    else:
        for klass, method, state in re.findall(r"^Test Case '-\[(\S+) (\S+)\]' (passed|failed|skipped)\b", text, re.M):
            outcomes[klass + '.' + method] = {'passed': 'pass', 'failed': 'fail', 'skipped': 'skipped'}[state]
    return {**sample, 'failure_messages': failure_messages(text, sample.get('failing', [])),
            'outcomes': outcomes, 'outcomes_complete': complete, 'identity_ambiguous': ambiguous,
            'skipped_tests': sorted(test for test, outcome in outcomes.items() if outcome == 'skipped')}



def plan_register(plan, *, project_root=None):
    """The parent-authored dispatch plan selects baseline authority; no new selector."""
    repo = Path(project_root) if project_root is not None else Path(plan['repository'])
    actual = _git(repo, 'rev-parse', '--verify', '--end-of-options', 'verifier-baseline^{commit}').decode().strip()
    if actual != plan['baseline_commit']:
        raise RegisterError('trusted baseline reference differs from dispatch identity')
    return load_register(repo, actual, source='baseline')


def plan_paths(plan, *, project_root=None):
    repo = Path(project_root) if project_root is not None else Path(plan['repository'])
    actual = _git(repo, 'rev-parse', '--verify', '--end-of-options', 'verifier-head^{commit}').decode().strip()
    if actual != plan['head_commit']:
        raise RegisterError('candidate reference differs from dispatch identity')
    return changed_paths(repo, plan['baseline_commit'], actual)


def classify_sets(baseline, head, waived):
    """Remove qualified tests before all existing formulas and sample comparisons."""
    waived = set(waived)
    b = [set(row) - waived for row in baseline] or [set()]
    h = [set(row) - waived for row in head]
    b_any, b_all = set().union(*b), set.intersection(*b)
    h_any, h_all = set().union(*h), set.intersection(*h)
    return {'regressed': sorted(h_all - b_any), 'newly_flaky': sorted((h_any - h_all) - b_any),
            'flaky_observed': sorted((h_any - h_all) | ((b_any - b_all) & h_any)),
            'fixed': sorted(b_all - h_any), 'flake_resolved': sorted((b_any - b_all) - h_any),
            'known_flaky_waived': sorted(waived)}


def suite_qualification(register, suite, paths, *, command_kind='test'):
    samples = (suite.get('samples') or {}).get('head') or []
    launch_failures = list(suite.get('launch_failures') or ())
    if suite.get('baseline_unavailable'):
        launch_failures.append('baseline_unavailable')
    return qualify(register, samples, paths, command_kind=command_kind,
                   launch_failures=launch_failures)



def plan_command_kind(plan, suite, *, project_root=None):
    command = suite.get('command')
    if not isinstance(command, str) or command not in (plan.get('suite_commands') or []):
        return 'non-test'
    view = GitView(Path(project_root) if project_root is not None else Path(plan['repository']), plan['baseline_commit'])
    body = view.blob('.nightshift/config.yaml')
    if body is not None:
        try:
            configuration = yaml.load(body.decode('utf-8'), Loader=UniqueLoader)
            commands = configuration.get('commands', {}) if isinstance(configuration, dict) else {}
            for key in ['build', 'lint', 'type_check', 'typecheck']:
                value = commands.get(key)
                if command == value or isinstance(value, list) and command in value:
                    return 'non-test'
        except (UnicodeError, ValueError, yaml.YAMLError):
            return 'non-test'
    return 'test'


def recompute_suite(plan, suite, *, project_root=None):
    register = plan_register(plan, project_root=project_root)
    if not register.present:
        return None
    return suite_qualification(register, suite, plan_paths(plan, project_root=project_root),
                               command_kind=plan_command_kind(plan, suite, project_root=project_root))


def validate_suite_projection(plan, suite, *, project_root=None):
    """Independent intake recomputation; recorded waiver claims never select policy."""
    expected = recompute_suite(plan, suite, project_root=project_root)
    declared = suite.get('known_flaky')
    if expected is None:
        if declared is not None or (suite.get('classification') or {}).get('known_flaky_waived'):
            raise RegisterError('known_flaky_claim_without_trusted_register')
        return None
    if json.dumps(declared, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise RegisterError('known_flaky_projection_disagrees_with_trusted_recomputation')
    samples = suite.get('samples') or {}
    classification = classify_sets([set(row.get('failing') or []) for row in samples.get('baseline', [])],
                                   [set(row.get('failing') or []) for row in samples.get('head', [])],
                                   expected['known_flaky_waived'])
    if suite.get('classification') != classification:
        raise RegisterError('known_flaky_bucket_disagrees_with_trusted_recomputation')
    return expected

def aggregate(suites):
    rows = [row.get('known_flaky') for row in suites if isinstance(row.get('known_flaky'), dict)]
    if not rows:
        return None
    ids = sorted({test for row in rows for test in row['known_flaky_waived']})
    return {'known_flaky_waived': ids, 'waived_count': len(ids),
            'entry_references': {test: row['entry_references'][test] for row in rows for test in row['known_flaky_waived']},
            'failure_excerpts': {test: row['failure_excerpts'][test] for row in rows for test in row['known_flaky_waived']}}


def report_block(record):
    """Conditional completion report section; no absent-register text injection."""
    if not record or not record.get('known_flaky_waived'):
        return ''
    return REPORT_BEGIN + '\n```json\n' + json.dumps(record, sort_keys=True, indent=2) + '\n```\n' + REPORT_END


def validate_completion_report(report, verdict):
    expected = aggregate(verdict.get('suites') or [])
    if not expected or not expected['known_flaky_waived']:
        return
    text = report.decode('utf-8') if isinstance(report, bytes) else str(report)
    if text.count(REPORT_BEGIN) != 1 or text.count(REPORT_END) != 1:
        raise RegisterError('known_flaky_completion_projection_missing')
    raw = text.split(REPORT_BEGIN, 1)[1].split(REPORT_END, 1)[0].strip()
    if not raw.startswith('```json\n') or not raw.endswith('```'):
        raise RegisterError('known_flaky_completion_projection_invalid')
    try:
        actual = json.loads(raw[len('```json\n'):-3])
    except (ValueError, TypeError) as error:
        raise RegisterError('known_flaky_completion_projection_invalid') from error
    if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise RegisterError('known_flaky_completion_projection_mismatch')



def write_completion_supplement(verifier_file, verdict, *, spec_id, run_id, candidate):
    """Parent-owned observation after admission; never rewrite worker report bytes.

    The existing completion-evidence directory is validated by the coordinator.
    This report does not authorize a waiver or select policy for any reader.
    """
    record = aggregate(verdict.get('suites') or [])
    if record is None:
        return None
    import tempfile
    verifier_file = Path(verifier_file)
    digest = hashlib.sha256(verifier_file.read_bytes()).hexdigest()
    name = 'known-flaky-' + hashlib.sha256(candidate.encode()).hexdigest() + '.md'
    destination = verifier_file.parent / name
    text = ('# Known-flaky completion observations\n\n'
            + json.dumps({'spec_id': spec_id, 'run_id': run_id, 'candidate_revision': candidate,
                          'verifier_sha256': digest}, sort_keys=True) + '\n\n' + report_block(record))
    validate_completion_report(text, verdict)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=destination.parent,
                prefix='.known-flaky-', delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(text)
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {'path': '.nightshift/completion-evidence/' + name,
            'sha256': hashlib.sha256(text.encode()).hexdigest(),
            'verifier_sha256': digest, 'candidate_revision': candidate, 'run_id': run_id}


def settlement_context(repo, *, baseline, head, main_branch, spec_id, run_id, install):
    revision = _git(repo, 'rev-parse', '--verify', '--end-of-options', main_branch + '^{commit}').decode().strip()
    actual = _git(repo, 'rev-parse', '--verify', 'HEAD^{commit}').decode().strip()
    if actual != revision:
        raise RegisterError('settlement checkout is not current main')
    register = load_register(repo, revision, source='main')
    if not register.present:
        return None
    return {'repo': Path(repo), 'baseline': baseline, 'head': head, 'main_branch': main_branch,
            'main_revision': revision, 'register': register, 'spec_id': spec_id,
            'run_id': run_id, 'install': Path(install)}


def settle_native(context, native, *, command):
    """Qualify one original owner capture; native exit/text remain unchanged."""
    if context is None:
        return None
    current = _git(context['repo'], 'rev-parse', '--verify', '--end-of-options', context['main_branch'] + '^{commit}').decode().strip()
    checked_out = _git(context['repo'], 'rev-parse', '--verify', 'HEAD^{commit}').decode().strip()
    if current != context['main_revision'] or checked_out != current:
        return {'settlement': 'strict', 'qualified_pass': False,
                'native_exit': native.get('native_exit'), 'reason': 'main_tip_changed_during_execution',
                'known_flaky_waived': [], 'waived_count': 0, 'entry_references': {}, 'failure_excerpts': {}}
    from verification_report import suite_process_record
    output = native.get('junit_xml') or native.get('raw_output')
    if output is None:
        output = '\n'.join([native.get('stdout') or '', native.get('stderr') or ''])
    code = native.get('native_exit', native.get('exit_code'))
    timed_out = native.get('native_timed_out', native.get('timed_out', False))
    record = suite_process_record(output, arm='head', invocation_identity='known-flaky-settlement',
                                  exit_code=code, timed_out=timed_out)
    sample = {**(record.get('summary') or {}), 'process': record}
    sample = attach_observations(sample, output)
    paths = changed_paths(context['repo'], context['baseline'], context['head'])
    result = qualify(context['register'], [sample], paths)
    actual_failures = set(sample.get('failing') or [])
    accepted = bool(type(code) is int and code != 0 and actual_failures
                    and normal_sample(sample) and actual_failures == set(result['known_flaky_waived']))
    return {**result, 'settlement': 'known_flaky_waived' if accepted else 'strict',
            'qualified_pass': accepted, 'native_exit': code,
            'native_timed_out': timed_out, 'command_sha256': hashlib.sha256(command.encode()).hexdigest(),
            'raw_stdout_sha256': hashlib.sha256((native.get('stdout') or native.get('raw_output') or '').encode()).hexdigest(),
            'raw_stderr_sha256': hashlib.sha256((native.get('stderr') or '').encode()).hexdigest(),
            'spec_id': context['spec_id'], 'run_id': context['run_id'],
            'main_revision': context['main_revision']}


def _safe_identity(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value) is not None


def publish_visibility(context, settlements):
    """Parent-owned observation only, never a proof or a source for later waivers."""
    if context is None or not settlements:
        return
    if not _safe_identity(context['spec_id']) or not _safe_identity(context['run_id']):
        raise RegisterError('known_flaky_visibility_identity_invalid')
    combined = aggregate([{'known_flaky': row} for row in settlements])
    payload = {**combined, 'spec_id': context['spec_id'], 'run_id': context['run_id'],
               'main_revision': context['main_revision'],
               'native_exits': [row.get('native_exit') for row in settlements],
               'settlements': settlements}
    # Existing telemetry routing decides tracked versus ignored state storage.
    from telemetry_state import telemetry_path
    relative = Path('runs') / context['run_id'] / 'known-flaky.json'
    target = telemetry_path(context['install'], relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps(payload, sort_keys=True, indent=2) + '\n')
    temporary.replace(target)
    completion = target.with_name('known-flaky-completion.md')
    completion.write_text('# Known-flaky completion: ' + context['spec_id'] + '\n\nRun: ' + context['run_id'] + '\n\n' + report_block(combined) + '\n')
    pointer = telemetry_path(context['install'], Path('metrics') / ('known-flaky-' + context['spec_id'] + '.json'))
    pointer.parent.mkdir(parents=True, exist_ok=True)
    temporary = pointer.with_suffix('.tmp')
    temporary.write_text(json.dumps(payload, sort_keys=True, indent=2) + '\n')
    temporary.replace(pointer)


def visible_for_spec(install, spec_id):
    """Read a bounded observation; never promote its contents to acceptance."""
    if not _safe_identity(spec_id):
        return None
    from telemetry_state import telemetry_path
    path = telemetry_path(Path(install), Path('metrics') / ('known-flaky-' + spec_id + '.json'))
    try:
        if path.is_symlink():
            return None
        record = json.loads(path.read_text())
        names = record.get('known_flaky_waived')
        if (record.get('spec_id') != spec_id or not _safe_identity(record.get('run_id'))
                or not isinstance(names, list) or names != sorted(set(names))
                or type(record.get('waived_count')) is not int or record['waived_count'] != len(names)
                or set(record.get('entry_references') or {}) != set(names)
                or set(record.get('failure_excerpts') or {}) != set(names)):
            return None
        return {key: record[key] for key in ['spec_id', 'run_id', 'known_flaky_waived', 'waived_count', 'entry_references', 'failure_excerpts']}
    except (OSError, ValueError, TypeError, KeyError):
        return None


def registration_brief(repo, trusted_ref):
    """Potential IDs only. R4 guards dominate all agent guidance."""
    register = load_register(repo, trusted_ref, source='baseline')
    return _registration_brief(register)


def _registration_brief(register):
    if not register.present or register.errors or not register.entries:
        return ''
    ids = sorted(entry['test_id'] for entry in register.entries)
    return ('\n## Known-flaky registrations (trusted ref)\n'
            + json.dumps(ids) + '\n'
            'Registration alone grants no waiver. The parent must first check trusted source, '
            'unchanged registered paths, matching observed message and normal execution. '
            'For parent-qualified failures only: do not investigate, rerun, re-baseline or fix '
            'these tests; do not edit the project register. A refused guard or any unregistered '
            'failure remains real and follows normal investigation/verification.\n')


def validate_worktree(repo):
    """Edit validation only. Working-tree bytes can never become waiver authority."""
    root = Path(repo).resolve()
    path = root / REGISTER
    if not path.exists() and not path.is_symlink():
        return {'valid': True, 'present': False, 'errors': [], 'warnings': []}
    try:
        if path.is_symlink() or not path.is_file():
            raise RegisterError('register must be a regular file')
        view = GitView(root, 'HEAD', staged=True)
        result = validate_document(yaml.load(path.read_text(), Loader=UniqueLoader),
                                   resolve_reference=view.resolves, fix_status=view.fix_status)
        return {**result, 'present': True}
    except (OSError, ValueError, yaml.YAMLError) as error:
        return {'valid': False, 'present': True, 'errors': [str(error)], 'warnings': []}




def capture_baseline(repo):
    try:
        return _git(repo, 'rev-parse', '--verify', 'HEAD^{commit}').decode().strip()
    except RegisterError:
        return None


def owner_context(repo, spec_file, config, *, baseline, spec_id, run_id):
    if baseline is None:
        return None
    install = Path(spec_file).resolve().parent.parent
    try:
        head = _git(repo, 'rev-parse', '--verify', 'HEAD^{commit}').decode().strip()
        return settlement_context(install.parent, baseline=baseline, head=head,
            main_branch=str((config.get('git') or {}).get('main_branch', 'main')),
            spec_id=spec_id, run_id=run_id, install=install)
    except RegisterError:
        return None  # unavailable trusted policy never grants a waiver


# Original-format compatibility DATA for actual absent-register rendering only.
# Source: the immutable prefeature pinned brief at the revision below. These
# literals ship with this managed module; no historical Git/test/archive reads
# occur at runtime. Current producer/header/validation logic remains authoritative.
ABSENT_BRIEF_SOURCE_REVISION = 'a38fa22e3cf188b423b4182b257e8aaadbe541d6'
_ABSENT_BRIEF_DATA = {'VERIFIER-BRIEF': ('ae02bbc76cd1bef1bef044c4824a29b38fbd6d28624704c30b90002a75853384', '<!-- NIGHTSHIFT-VERIFIER-BRIEF-BEGIN -->\n\n**First action — private session pointer (SPEC255):**\n`python3 .nightshift/harness_sessions.py record --self --role verifier --spec-id {spec-id}`\nat parent shared source root, never read-only arm. Root/identity unavailable:\nparent launch capture, never guessed IDs. Real lineage only local status DB,\nnever verdicts/reports. Best-effort; `guides/harness-sessions.md`.\n\nBefore native work independently inspect current contained source/all R/AC.\n`record-source-review`: source_mismatch/execution_required/uncertain; conclusions/\nmaps are not derivation. Conclusive mismatch holds suites for ordinary independent\nfailed-AC judgment/exact anchors; anchors alone cannot FAIL; exposed failures need\nown reproduction. Otherwise keep all assigned commands/samples/arm order; pass\nneutral plan/hash and source-review file/hash to `suite-sample`, include source_review\nin verdict input. No clearance PASS/reduction; interrupted/stale/dirty records cannot launch.\n\nIndependent verifier for {spec-id}: not code author, not told author conclusions.\n\n**Owner approval wait (SPEC-NS-KIT-231):** Before prompts set same heartbeat\n`waiting_on: owner_approval`, `waiting_command: <one-line command or reason>`,\n`waiting_since: <ISO-8601 UTC>`; retain `heartbeat_state: worker-started`.\nUnexpected prompt: declare now; resume: remove fields. Command≤200, strip controls/\nenv values. Valid nonterminal wait=`waiting_on_approval` at any age: show command/\nage (unknown timestamp absent/invalid), "owner needed". Never kill/restart/retry\nfor wait; ask worker+owner before stall action. Terminal wins; otherwise retain\nphase/20/40-minute/silent-worker ladder.\n\nFive inputs:\n- Branch: {branch}, materialized `verifier-head` in assigned standalone surface\n- Baseline: {baseline_commit}, materialized `verifier-baseline` there\n- Declared suites: {suite_commands}\n- Write scope: {scope_summary}. Diff paths outside it without main\n  `## Scope Amendments` coverage are out of scope even if related.\n- Verbatim ACs:\n<!-- NIGHTSHIFT-BRIEF-SPEC-QUOTE-BEGIN -->\n{acceptance_criteria_verbatim}\n<!-- NIGHTSHIFT-BRIEF-SPEC-QUOTE-END -->\n`## AC Amendments` names the criterion text in force: latest row for that AC,\nincluding updated ACs. Superseded wording is not a defect of the implementation.\n\nJudge ACs yourself in assigned surface: head versus baseline; no-suite uses\ncommitted text/docs/config correctness, not test passes.\n\nVerdict JSON contract: `spec_id`, `branch`, `baseline_commit`, `head_commit`,\n`identity_schema_version`="1.0.0", lowercase SHA-256 `implementation_head_digest`,\n`verdict`=pass|fail|disputes_premise, nonempty `acs`, `suites`, `git_footprint`,\n`scope`, `contamination`. `scope` (SPEC-300-002 R6):\n`{"checked": [...], "out_of_scope": [...], "amended": [...]}` repo-relative inventory\npaths (trusted `scope-inventory`): all changes/denied without main\n`## Scope Amendments` coverage/denied with coverage. AC `status: pass | fail | unverifiable`;\n`evidence`=nonempty JSON string, command+observation, never array/object/number/null.\nFootprint: both `baseline`/`head`, each `tree_before`, `tree_after`,\n`porcelain_before`, `porcelain_after`; extra top-level keys allowed.\nSuites: declared command, named baseline/head samples; `regressed`, `newly_flaky`,\n`flaky_observed`, `fixed`, `flake_resolved` lists (BUG-024).\nContamination keys (closed): `class`, `timing`, `detail`, `kit_mandated_command`.\n`class` and `timing` are required; `detail` is an optional string. The optional\n`kit_mandated_command` Boolean records kit-command provenance. No other key is\naccepted: use `detail`, never `note`, for an exposure explanation.\nSet `contamination` to null, or per exposure `{class: spec_bookkeeping | author_artifact_name |\nrequired_deliverable | author_conclusion, timing: before_derivation | after_derivation}`. A `disputes_premise`\nverdict additionally includes `premise_dispute.claim`, `.evidence`, and\nboolean `.spec_defect`. Sub-briefs copy contract/example verbatim, never memory-\nreconstruct fields/enums/sample shapes/key order (BUG-024 R6).\n\nParent `assemble-verdict` input (derives identity/`scope`/classifications/footprint):\n~~~json\n{"acs":[{"id":"AC1","status":"pass","evidence":"<command run> -> <observed result>"}],"arm_isolation":{"baseline":{"runtime":"<runtime id>","device":"<assigned device>"},"head":{"runtime":"<same runtime id>","device":"<assigned device>"}},"suites":[{"name":"<declared suite>","samples":{"baseline":[{"path":"baseline-1.txt"}],"head":[{"path":"head-1.txt"}]}}],"premise_dispute":null,"contamination":[{"class":"spec_bookkeeping","timing":"after_derivation","detail":"Observed bookkeeping after independent derivation"}]}\n~~~\n`runtime`: same nonempty string. Sequential: one fixed raw-identity command per arm.\nOnly matching raw interpreter/tool versions and exact hashes permits an\nassigned logical label; retain AC/private evidence. copied labels prove nothing.\nNo label for missing/incompatible identity. JAR filename isn\'t a version.\nUnassigned: measured runtime.\n`devices` plan: assigned `device`; otherwise omit.\nAccepted sample forms: `pytest -q` output, junit XML, `python -m unittest` output and\n`xcodebuild test` output. Any other output is refused, as is output that matches two forms. Structured form:\n`{"executed": true, "failing": [names], "failed": n, "passed": n, "skipped": n}`;\n`failed` equals `len(failing)`. Before recording samples/timestamps, follow the mandatory\n[sample input contract](pinned-baselines.md#sample-input-contract).\nFull canonical verdict-JSON remains valid.\n\n<!-- NIGHTSHIFT-ORDERED-DELIVERABLE-INTAKE-BEGIN -->\nContent roles (BUG-NS-KIT-316):\n- Exact parent plan/SHA-256 binds candidate/arms/source bytes/original names.\n  Names nominate, never classify/prove independence. Derive from product; optional\n  conclusions absent: no history/parent/other-session recovery. Unknown→parent repair.\n- Before reviewed reads run trusted `verification_report.py\n  verify-document-intake --plan <assigned-plan> --plan-sha256 <assigned-hash>\n  --path <source-relative-path> --phase <before_derivation|after_derivation>`.\n  Roles differ: `--arm baseline`/`--arm head`; omit=both. Check both footprints/all\n  withholding. Required reads need `--derived-subject ACn` per\n  relevant both-arm-derived AC, then inspect content. Hashes/declarations prove no inspection/thought.\n  Keep honest exposure/timing/final refusal/remediation.\n1. Derive independently first: each relevant production behavior, test assertions,\n   actual command results on both read-only arms; preserve your observations outside.\n   Metadata/path existence or unrelated AC cannot authorize underived conclusions.\n   Target reads; no broad searches/whole diffs with premature outcomes.\n2. Inspect required deliverables afterward: bytes/digests versus each arm\'s\n   committed bytes, candidate/both footprints; a placeholder cannot replace evidence.\n   For already-declared bounded machine-readable projection (SPEC-391), after\n   source/test/result derivation use existing trusted-kit\n   `verification_report.py verify-evidence-projection --surface <assigned-arm>\n   --candidate-revision-digest <dispatch-candidate-digest>` both arms; match plan\'s\n   candidate/source-artifact digests and committed-projection digests; independently check\n   facts. Keep closed declaration/field allowlist/source withholding. Only present\n   checked AC facts count; missing narrative/unprojected required content remains unverifiable.\n   No declaration→ordinary intake; no projection fallback/new report access.\n   `required_deliverable / after_derivation` only for prior-derived subjects.\n3. Instruction order, not OS-staging. Unavoidable/accidental early reads retain actual\n   class/`before_derivation`/capability-evidence gaps, no invented derivation; unsafe\n   early final acceptance refuses. Exposed failures need own native reproduction;\n   conclusions: remediation lead-only. Keep original rejected evidence.\n<!-- NIGHTSHIFT-ORDERED-DELIVERABLE-INTAKE-END -->\n\nRules:\n1. READ-ONLY. Run tests and read files. Never edit, create, delete, stage, commit,\n   merge, rebase, stash, or change lifecycle state. Apply the Canonical\n   verifier-gate boundary above; a non-empty verifier-surface footprint voids\n   your verdict.\n2. This run/progress/same-spec reports are structurally unreachable; that is the\n   entire guarantee. Other-spec fixtures may remain; any file may quote conclusions.\n   Never access source checkouts outside the assigned surface. If an author\n   conclusion about this spec appears anywhere, record `contamination` with actual\n   before/after derivation timing and continue.\n   SPEC-398: a retained link to a withheld same-spec report present in that arm’s\n   tree gets fixed content-free placeholder text, never report bytes. It may enter\n   the diff; containment lists `placeholder_report_paths`. Absent-arm targets stay\n   broken; no configured command is skipped/rewritten. Failure due to placeholder\n   **content**, not link existence, is `disputes_premise` with\n   `premise_dispute.spec_defect: false` and path, never PASS or candidate defect.\n3. Follow plan sampling. `candidate_first_conditional_baseline`: independently\n   obtain mandatory candidate evidence first. Passing candidate/no unresolved\n   comparison needs no baseline; assembly emits `baseline_not_required`, no\n   comparative findings. Failed candidate or named unproved baseline behavior/\n   comparative experiment needs current parent admission before baseline preparation/\n   execution; cache absence/old pair mandate is insufficient. Preserve both footprints\n   and mandatory candidate suite. Legacy: take {required_samples_per_arm} per arm;\n   escalate to {escalated_samples_per_arm}, reporting every sample, only for\n   flaky-suspected suites, unexcused head failures, arm disagreement or within-arm\n   sample disagreement. `flaky_suspected` is true only for an active ledger-marked\n   flaky suite test or prior disagreeing sample in this run; otherwise false.\n   Pre-test launch failure is never dropped/PASS: retain exact failed run in\n   `suites[].launch_failures` as `launch_infrastructure_suspected`; run ONE bounded\n   same-test baseline or alternate same-model/runtime device control. Identical\n   candidate PASS there or identical baseline failure supports (does not establish)\n   infrastructure cause: `launch_infrastructure_supported`, retaining original\n   failure, probe identity/uncertainty. Otherwise `launch_failure`: disagreement.\n4. Report failing NAMES per sample; totals alone are rejected.\n5. Wrong spec/parent expectations or disagreement with any run gate/tool/parent\n   claim: prefer first-class `verdict: disputes_premise` over forced pass/fail.\n   Include claim, evidence and explicit `spec_defect: true | false` stating whether\n   a requirement/AC of *this spec* is wrong/unmeetable, even for an unrelated dispute.\n6. If isolation refuses independent real Git commit-class execution (`git add`,\n   `git commit`, `git worktree add`) required by an AC, mark it `unverifiable`\n   with specific reason, e.g. "cannot independently re-execute commit-class git mutation under worktree isolation".\n   Never force pass/fail: sandbox limits are not implementation defects.\n7. Write Verdict input to {verdict_path}; print nothing else substantive.\n<!-- NIGHTSHIFT-VERIFIER-BRIEF-END -->'), 'VERIFIER-BRIEF-NOSUITE': ('6713121f2c9251a8c86704ad204d1fecc30837c81a665de676c127bd32faf2f8', '<!-- NIGHTSHIFT-VERIFIER-BRIEF-NOSUITE-BEGIN -->\n\n**First action — private session pointer (SPEC255):**\n`python3 .nightshift/harness_sessions.py record --self --role verifier --spec-id {spec-id}`\nat parent shared source root, never read-only arm. Root/identity unavailable:\nparent launch capture, never guessed IDs. Real lineage only local status DB,\nnever verdicts/reports. Best-effort; `guides/harness-sessions.md`.\n\nBefore native work independently inspect current contained source/all R/AC.\n`record-source-review`: source_mismatch/execution_required/uncertain; conclusions/\nmaps are not derivation. Conclusive mismatch holds suites for ordinary independent\nfailed-AC judgment/exact anchors; anchors alone cannot FAIL; exposed failures need\nown reproduction. Otherwise keep all assigned commands/samples/arm order; pass\nneutral plan/hash and source-review file/hash to `suite-sample`, include source_review\nin verdict input. No clearance PASS/reduction; interrupted/stale/dirty records cannot launch.\n\nIndependent verifier for {spec-id}: not code author, not told author conclusions.\n\n**Owner approval wait (SPEC-NS-KIT-231):** Before prompts set same heartbeat\n`waiting_on: owner_approval`, `waiting_command: <one-line command or reason>`,\n`waiting_since: <ISO-8601 UTC>`; retain `heartbeat_state: worker-started`.\nUnexpected prompt: declare now; resume: remove fields. Command≤200, strip controls/\nenv values. Valid nonterminal wait=`waiting_on_approval` at any age: show command/\nage (unknown timestamp absent/invalid), "owner needed". Never kill/restart/retry\nfor wait; ask worker+owner before stall action. Terminal wins; otherwise retain\nphase/20/40-minute/silent-worker ladder.\n\nFive inputs:\n- Branch: {branch}, materialized `verifier-head` in assigned standalone surface\n- Baseline: {baseline_commit}, materialized `verifier-baseline` there\n- Declared suites: none; inspect diff/changed committed files per AC.\n- Write scope: {scope_summary}. Diff paths outside it without main\n  `## Scope Amendments` coverage are out of scope even if related.\n- Verbatim ACs:\n<!-- NIGHTSHIFT-BRIEF-SPEC-QUOTE-BEGIN -->\n{acceptance_criteria_verbatim}\n<!-- NIGHTSHIFT-BRIEF-SPEC-QUOTE-END -->\n`## AC Amendments` names the criterion text in force: latest row for that AC,\nincluding updated ACs. Superseded wording is not a defect of the implementation.\n\nJudge ACs yourself in assigned surface: head versus baseline; no-suite uses\ncommitted text/docs/config correctness, not test passes.\n\nVerdict JSON contract: `spec_id`, `branch`, `baseline_commit`, `head_commit`,\n`identity_schema_version`="1.0.0", lowercase SHA-256 `implementation_head_digest`,\n`verdict`=pass|fail|disputes_premise, nonempty `acs`, `suites`, `git_footprint`,\n`scope`, `contamination`. `scope` (SPEC-300-002 R6):\n`{"checked": [...], "out_of_scope": [...], "amended": [...]}` repo-relative inventory\npaths (trusted `scope-inventory`): all changes/denied without main\n`## Scope Amendments` coverage/denied with coverage. AC `status: pass | fail | unverifiable`;\n`evidence`=nonempty JSON string, command+observation, never array/object/number/null.\nFootprint: both `baseline`/`head`, each `tree_before`, `tree_after`,\n`porcelain_before`, `porcelain_after`; extra top-level keys allowed.\nNo-suite `suites: []`; contamination null or `{class, timing}` (closed values above).\nContamination keys (closed): `class`, `timing`, `detail`, `kit_mandated_command`.\n`class` and `timing` are required; `detail` is an optional string. The optional\n`kit_mandated_command` Boolean records kit-command provenance. No other key is\naccepted: use `detail`, never `note`, for an exposure explanation.\n`disputes_premise` also needs `premise_dispute.claim`, `.evidence`, Boolean\n`.spec_defect`. Sub-briefs copy canonical contract verbatim, never memory\nparaphrase (BUG-024 R6).\n\nParent `assemble-verdict` input (derives identity/`scope`/footprint):\n~~~json\n{"acs":[{"id":"AC1","status":"pass","evidence":"<command run> -> <observed result>"}],"arm_isolation":{"baseline":{"runtime":"<runtime id>","device":"<assigned device>"},"head":{"runtime":"<same runtime id>","device":"<assigned device>"}},"suites":[],"premise_dispute":null,"contamination":[{"class":"spec_bookkeeping","timing":"after_derivation","detail":"Observed bookkeeping after independent derivation"}]}\n~~~\n`runtime`: same nonempty string. Sequential: one fixed raw-identity command per arm.\nOnly matching raw interpreter/tool versions and exact hashes permits an\nassigned logical label; retain AC/private evidence. copied labels prove nothing.\nNo label for missing/incompatible identity. JAR filename isn\'t a version.\nUnassigned: measured runtime.\n`devices` plan: assigned `device`; otherwise omit.\n`started_at`/`ended_at`: optional ISO-8601. Full canonical verdict-JSON remains valid.\n\n<!-- NIGHTSHIFT-ORDERED-DELIVERABLE-INTAKE-BEGIN -->\nContent roles (BUG-NS-KIT-316):\n- Exact parent plan/SHA-256 binds candidate/arms/source bytes/original names.\n  Names nominate, never classify/prove independence. Derive from product; optional\n  conclusions absent: no history/parent/other-session recovery. Unknown→parent repair.\n- Before reviewed reads run trusted `verification_report.py\n  verify-document-intake --plan <assigned-plan> --plan-sha256 <assigned-hash>\n  --path <source-relative-path> --phase <before_derivation|after_derivation>`.\n  Roles differ: `--arm baseline`/`--arm head`; omit=both. Check both footprints/all\n  withholding. Required reads need `--derived-subject ACn` per\n  relevant both-arm-derived AC, then inspect content. Hashes/declarations prove no inspection/thought.\n  Keep honest exposure/timing/final refusal/remediation.\n1. Derive independently first: each relevant production behavior, test assertions,\n   actual command results on both read-only arms; preserve your observations outside.\n   Metadata/path existence or unrelated AC cannot authorize underived conclusions.\n   Target reads; no broad searches/whole diffs with premature outcomes.\n2. Inspect required deliverables afterward: bytes/digests versus each arm\'s\n   committed bytes, candidate/both footprints; a placeholder cannot replace evidence.\n   For already-declared bounded machine-readable projection (SPEC-391), after\n   source/test/result derivation use existing trusted-kit\n   `verification_report.py verify-evidence-projection --surface <assigned-arm>\n   --candidate-revision-digest <dispatch-candidate-digest>` both arms; match plan\'s\n   candidate/source-artifact digests and committed-projection digests; independently check\n   facts. Keep closed declaration/field allowlist/source withholding. Only present\n   checked AC facts count; missing narrative/unprojected required content remains unverifiable.\n   No declaration→ordinary intake; no projection fallback/new report access.\n   `required_deliverable / after_derivation` only for prior-derived subjects.\n3. Instruction order, not OS-staging. Unavoidable/accidental early reads retain actual\n   class/`before_derivation`/capability-evidence gaps, no invented derivation; unsafe\n   early final acceptance refuses. Exposed failures need own native reproduction;\n   conclusions: remediation lead-only. Keep original rejected evidence.\n<!-- NIGHTSHIFT-ORDERED-DELIVERABLE-INTAKE-END -->\n\nRules:\n1. READ-ONLY. Read files and run `git diff`/`git show`; never edit, create,\n   delete, stage, commit, merge, rebase, stash, or change lifecycle state. Apply\n   the Canonical verifier-gate boundary above; a non-empty verifier-surface\n   footprint voids your verdict.\n2. This run/progress/same-spec reports are structurally unreachable; that is the\n   entire guarantee. Other-spec fixtures may remain; any file may quote conclusions.\n   Never access source checkouts outside the assigned surface. If an author\n   conclusion about this spec appears anywhere, record `contamination` with actual\n   before/after derivation timing and continue.\n   SPEC-398: a retained link to a withheld same-spec report present in that arm’s\n   tree gets fixed content-free placeholder text, never report bytes. It may enter\n   the diff; containment lists `placeholder_report_paths`. Absent-arm targets stay\n   broken; no configured command is skipped/rewritten. Failure due to placeholder\n   **content**, not link existence, is `disputes_premise` with\n   `premise_dispute.spec_defect: false` and path, never PASS or candidate defect.\n3. Derive each AC yourself: `git diff verifier-baseline..verifier-head` for named\n   files; inspect changed head content/config/schema (exact strings/sections,\n   parse config, claimed file existence). Author claims are not evidence.\n4. Evidence=actual command+observation, e.g. `grep -n "pattern" path/to/file` ->\n   "found at line42, exact match" or\n   `python3 -c "import yaml; yaml.safe_load(open(\'x.yaml\'))"` -> "parses clean".\n   Bare "looks correct"/"confirmed" lacks command+observation and is rejected\n   (same nonempty evidence check as suite path); never write it.\n5. `suites: []` is valid; no samples. Never fabricate suite/command/pass-fail\n   samples to satisfy schema. Per-AC evidence bears the suite-evidence burden.\n6. If the spec\'s or the parent\'s stated expectation is itself wrong, or if you\n   disagree with something else about this run, return `verdict:\n   disputes_premise` with the claim, the evidence, and an explicit\n   `spec_defect: true | false`, exactly as in the suite-based brief.\n7. If isolation refuses independent real Git commit-class execution (`git add`,\n   `git commit`, `git worktree add`) required by an AC, mark it `unverifiable`\n   with specific reason, e.g. "cannot independently re-execute commit-class git mutation under worktree isolation".\n   Never force pass/fail: sandbox limits are not implementation defects.\n8. Write Verdict input to {verdict_path}; print nothing else substantive.\n<!-- NIGHTSHIFT-VERIFIER-BRIEF-NOSUITE-END -->'), 'VERDICT-JSON': ('cf2bd568e6bf2ae7cfbd00380dfe79516eaffc5aa5324f95a9bf2f6c6718bee0', '{\n  "spec_id": "SPEC-XXX",\n  "branch": "nightshift/SPEC-XXX-<run-id>",\n  "baseline_commit": "<sha>",\n  "head_commit": "<sha>",\n  "identity_schema_version": "1.0.0",\n  "implementation_head_digest": "<lowercase-sha256>",\n  "verdict": "pass | fail | disputes_premise",\n  "acs": [\n    {"id": "AC1", "status": "pass | fail | unverifiable", "evidence": "<command + observed result>"}\n  ],\n  "suites": [\n    {\n      "name": "<suite label>",\n      "command": "<exact command>",\n      "flaky_suspected": false,\n      "samples": {\n        "baseline": [{"executed": true, "failing": ["pkg/mod.py::test_a"], "failed": 1, "passed": 617}],\n        "head":     [{"executed": true, "failing": [], "failed": 0, "passed": 618}]\n      },\n      "classification": {\n        "regressed": [], "newly_flaky": [], "flaky_observed": ["pkg/mod.py::test_a"], "fixed": [],\n        "flake_resolved": []\n      }\n    }\n  ],\n  "git_footprint": {\n    "baseline": {"tree_before": "<sha>", "tree_after": "<sha>", "porcelain_before": "", "porcelain_after": ""},\n    "head":     {"tree_before": "<sha>", "tree_after": "<sha>", "porcelain_before": "", "porcelain_after": ""}\n  },\n  "scope": {\n    "checked": ["src/search/index.py", "reports/2026-09-04-nightshift-report.md"],\n    "out_of_scope": [],\n    "amended": []\n  },\n  "premise_dispute": null,\n  "contamination": null\n}')}

def absent_brief_template(tag):
    """Return integrity-bound source data, never a caller-selected source file."""
    if tag not in _ABSENT_BRIEF_DATA:
        raise RegisterError('absent_brief_template_unknown')
    expected, text = _ABSENT_BRIEF_DATA[tag]
    if hashlib.sha256(text.encode('utf-8')).hexdigest() != expected:
        raise RegisterError('absent_brief_template_changed')
    return text


GUIDANCE_BEGIN = '<!-- NIGHTSHIFT-KNOWN-FLAKY-GUIDANCE-BEGIN -->'
GUIDANCE_END = '<!-- NIGHTSHIFT-KNOWN-FLAKY-GUIDANCE-END -->'


def render_brief_guidance(text, guidance):
    """Remove the whole conditional region, including its own newline, when absent."""
    pattern = re.escape(GUIDANCE_BEGIN) + r'.*?' + re.escape(GUIDANCE_END) + r'\n?'
    return re.sub(pattern, lambda _match: guidance, text, flags=re.S)


def verifier_brief_parts(repo, trusted_ref, *, tag, block, verdict_json):
    """Select old-format DATA only for an actually absent trusted Git register.

    Empty/malformed/present registers retain their existing compact-template
    route. No worker field or empty guidance string can select compatibility.
    """
    if tag not in {'VERIFIER-BRIEF', 'VERIFIER-BRIEF-NOSUITE'}:
        raise RegisterError('verifier_brief_tag_unknown')
    register = load_register(repo, trusted_ref, source='baseline')
    if not register.present:
        return absent_brief_template(tag), absent_brief_template('VERDICT-JSON')
    return render_brief_guidance(block, _registration_brief(register)), verdict_json


def completion_tests_qualified(tests, verdict, *, review, repo, main_revision, candidate, install, spec_path):
    """The new failed-test route needs original observations plus private dispatch custody.

    This does not change a raw exit/count/status to success. It returns only the
    separately qualified admission decision. Old artifacts take the old route.
    """
    if not has_waiver_schema(verdict) or tests.get('status') != 'fail':
        return False
    if any(type(tests.get(key)) is not int or tests[key] < 0 for key in ('tests_total', 'tests_passed')):
        return False
    if not isinstance(tests.get('commands'), list) or not tests['commands'] or any(
            not isinstance(row, Mapping) or not _text(row.get('command')) or type(row.get('exit_code')) is not int
            for row in tests['commands']):
        return False
    claimed = aggregate(verdict.get('suites') or [])
    if not claimed or not claimed['known_flaky_waived']:
        return False
    if not isinstance(review, Mapping) or not isinstance(review.get('plan'), Mapping):
        raise RegisterError('known_flaky_private_dispatch_context_required')
    plan = review['plan']
    project = Path(install).parent
    merge_qualification(plan, verdict, repo=repo, main_revision=main_revision, candidate=candidate,
                        project_root=project, spec_path=spec_path)
    claimed = aggregate(verdict.get('suites') or [])
    if not claimed or not claimed['known_flaky_waived']:
        return False
    register = load_register(project, main_revision, source='main')
    if not register.present or register.errors:
        return False
    # Merge-base inventory is the candidate's edits, not a peer's later main edits.
    base = _git(repo, 'merge-base', main_revision, candidate).decode().strip()
    paths = changed_paths(project, base, candidate)
    if tests.get('status') != 'fail' or tests['tests_total'] <= tests['tests_passed']:
        return False
    samples = tests.get('known_flaky_samples')
    if not isinstance(samples, list) or not samples:
        return False
    commands = tests.get('commands') or []
    allocated = set(plan.get('suite_commands') or [])
    test_commands = [row for row in commands if row['command'] in allocated]
    if ([row['command'] for row in test_commands] != list(plan.get('suite_commands') or [])
            or len(test_commands) != len(samples)
            or any(row['exit_code'] != 0 and row['command'] not in allocated for row in commands)):
        return False
    observed_total, observed_passed, observed_skipped = 0, 0, 0
    original_project = (Path(plan['arm_working_directories']['head']) / spec_path).parent.parent.parent
    for command, row in zip(test_commands, samples):
        if not isinstance(row, Mapping) or set(row) != {'command', 'sample'} or row['command'] != command['command']:
            return False
        sample = row['sample']
        if not normal_sample(sample) or not isinstance(sample.get('process'), Mapping):
            return False
        if sample['process'].get('native_exit_code') != command['exit_code']:
            return False
        kind = plan_command_kind(plan, {'command': command['command']}, project_root=original_project)
        result = qualify(register, [sample], paths, command_kind=kind)
        if set(sample['failing']) != set(result['known_flaky_waived']):
            return False
        observed_total += sample['passed'] + sample['failed']
        observed_passed += sample['passed']
        observed_skipped += sample.get('skipped', 0)
    return ((tests['tests_total'], tests['tests_passed']) == (observed_total, observed_passed)
            and type(tests.get('tests_skipped', 0)) is int
            and tests.get('tests_skipped', 0) == observed_skipped)




def issue_terminal_qualification(tests, tests_bytes, verdict, *, review, repo, main_revision, candidate, install, spec_path, spec_id, run_id, verifier_sha256):
    """Parent-only producer after ordinary identity/coverage admission.

    The receipt binds original immutable bytes and records a qualified product
    decision. It never changes raw test status, counts or command exits.
    """
    if not completion_tests_qualified(tests, verdict, review=review, repo=repo,
            main_revision=main_revision, candidate=candidate, install=install, spec_path=spec_path):
        raise RegisterError('known_flaky_completion_not_qualified')
    plan = review['plan']
    base = _git(repo, 'merge-base', main_revision, candidate).decode().strip()
    commands = list(plan['suite_commands'])
    return {'schema_version': 1, 'kind': 'parent_qualified_known_flaky',
        'spec_id': spec_id, 'run_id': run_id, 'candidate_revision': candidate,
        'qualified_main_revision': main_revision, 'candidate_base': base,
        'tests_sha256': hashlib.sha256(tests_bytes).hexdigest(),
        'verifier_sha256': verifier_sha256,
        'raw_status': tests['status'], 'raw_total': tests['tests_total'],
        'raw_passed': tests['tests_passed'], 'raw_skipped': tests.get('tests_skipped', 0),
        'native_exits': [row['exit_code'] for row in tests['commands']],
        'test_command_sha256': [hashlib.sha256(command.encode()).hexdigest() for command in commands],
        'known_flaky_waived': aggregate(verdict['suites'])['known_flaky_waived'],
        'waived_count': aggregate(verdict['suites'])['waived_count']}


def recheck_terminal_qualification(tests, tests_bytes, accepted, *, project_root, candidate, main_revision, spec_id, run_id):
    """Actual terminal-owner check: immutable native observations + current main.

    Only the parent-accepted completion envelope can carry this receipt. A field
    in worker tests JSON does not opt in. The durable merge/fresh-main checks
    remain owned by lifecycle and run before this independent policy recheck.
    """
    record = accepted.get('known_flaky_qualification')
    fields = {'schema_version', 'kind', 'spec_id', 'run_id', 'candidate_revision',
        'qualified_main_revision', 'candidate_base', 'tests_sha256', 'verifier_sha256',
        'raw_status', 'raw_total', 'raw_passed', 'raw_skipped', 'native_exits',
        'test_command_sha256', 'known_flaky_waived', 'waived_count'}
    def require(ok, reason):
        if not ok:
            raise RegisterError('known_flaky_terminal_' + reason)
    require(isinstance(record, dict) and set(record) == fields, 'parent_receipt_missing_or_shape')
    require(isinstance(tests, dict), 'immutable_tests_shape')
    require(accepted.get('ok') is True and accepted.get('outcome') == 'accepted'
        and accepted.get('reason_code') == 'NS-COMP-EVIDENCE-ACCEPTED', 'parent_acceptance_missing')
    require(type(record['schema_version']) is int and record['schema_version'] == 1
        and record['kind'] == 'parent_qualified_known_flaky', 'receipt_version')
    require(record['spec_id'] == accepted.get('spec_id') == spec_id
        and record['run_id'] == accepted.get('run_id') == run_id
        and record['candidate_revision'] == accepted.get('candidate_revision') == candidate, 'identity')
    require(record['tests_sha256'] == hashlib.sha256(tests_bytes).hexdigest(), 'immutable_tests_hash')
    require(isinstance(accepted.get('verifier'), Mapping), 'verifier_binding')
    require(record['verifier_sha256'] == accepted['verifier'].get('sha256')
        and re.fullmatch(r'[0-9a-f]{64}', str(record['verifier_sha256'])) is not None, 'verifier_binding')
    require(tests.get('status') == record['raw_status'] == 'fail', 'raw_status')
    for field, raw in [('tests_total', 'raw_total'), ('tests_passed', 'raw_passed'), ('tests_skipped', 'raw_skipped')]:
        require(type(tests.get(field, 0)) is int and type(record[raw]) is int
            and tests.get(field, 0) == record[raw] and record[raw] >= 0, 'raw_counts')
    require(record['raw_total'] > record['raw_passed'], 'no_failed_native_witness')
    commands = tests.get('commands')
    require(isinstance(commands, list) and bool(commands) and all(isinstance(row, dict)
        and _text(row.get('command')) and type(row.get('exit_code')) is int for row in commands), 'raw_commands')
    require(isinstance(record['native_exits'], list) and all(type(code) is int for code in record['native_exits'])
        and record['native_exits'] == [row['exit_code'] for row in commands], 'native_exit_binding')
    digests = record['test_command_sha256']
    require(isinstance(digests, list) and all(isinstance(h, str) and re.fullmatch(r'[0-9a-f]{64}', h) for h in digests)
        and bool(digests), 'parent_command_binding')
    require(all(row['exit_code'] == 0 or hashlib.sha256(row['command'].encode()).hexdigest() in digests
        for row in commands), 'non_test_failure')
    before = record['qualified_main_revision']; base = record['candidate_base']
    require(all(isinstance(sha, str) and re.fullmatch(r'[0-9a-f]{40}', sha)
        for sha in [before, base, candidate, main_revision]), 'revision_binding')
    require(_git(project_root, 'merge-base', before, candidate).decode().strip() == base, 'candidate_base_binding')
    _git(project_root, 'merge-base', '--is-ancestor', before, main_revision)
    _git(project_root, 'merge-base', '--is-ancestor', candidate, main_revision)
    register = load_register(project_root, main_revision, source='main')
    require(register.present and not register.errors, 'current_main_register')
    paths = changed_paths(project_root, base, candidate)
    rows = tests.get('known_flaky_samples')
    test_commands = [row for row in commands if hashlib.sha256(row['command'].encode()).hexdigest() in digests]
    require([hashlib.sha256(row['command'].encode()).hexdigest() for row in test_commands] == digests, 'parent_suite_inventory')
    require(isinstance(rows, list) and len(rows) == len(test_commands) and bool(rows), 'native_samples')
    observed_total = observed_passed = observed_skipped = 0
    waived = set()
    for command, row in zip(test_commands, rows):
        require(isinstance(row, dict) and set(row) == {'command', 'sample'} and row['command'] == command['command'], 'sample_command')
        sample = row['sample']
        require(normal_sample(sample) and isinstance(sample.get('process'), Mapping)
            and sample['process']['native_exit_code'] == command['exit_code'], 'native_observation')
        kind = plan_command_kind({'baseline_commit': main_revision, 'suite_commands': [command['command']]},
                                 {'command': command['command']}, project_root=project_root)
        result = qualify(register, [sample], paths, command_kind=kind)
        require(set(sample['failing']) == set(result['known_flaky_waived']), 'current_main_unwaived_failure')
        waived.update(result['known_flaky_waived'])
        observed_total += sample['passed'] + sample['failed']
        observed_passed += sample['passed']; observed_skipped += sample.get('skipped', 0)
    require((observed_total, observed_passed, observed_skipped) ==
        (record['raw_total'], record['raw_passed'], record['raw_skipped']), 'count_correspondence')
    require(type(record['waived_count']) is int and record['waived_count'] == len(waived) > 0
        and record['known_flaky_waived'] == sorted(waived), 'waiver_correspondence')
    return {'settlement': 'known_flaky_waived', 'known_flaky_waived': sorted(waived),
            'waived_count': len(waived), 'current_main_revision': main_revision,
            'raw_status': tests['status'], 'native_exits': record['native_exits']}


def has_waiver_schema(verdict):
    return ('known_flaky' in verdict or any('known_flaky' in row or
            'known_flaky_waived' in (row.get('classification') or {}) for row in verdict.get('suites') or []))


def merge_qualification(plan, verdict, *, repo, main_revision, candidate, project_root, spec_path):
    """Replay the original observations against main's current policy, without reruns."""
    if not has_waiver_schema(verdict):
        return None
    if json.dumps(verdict.get('known_flaky'), sort_keys=True) != json.dumps(aggregate(verdict.get('suites') or []), sort_keys=True):
        raise RegisterError('known_flaky_count_or_visibility_disagrees')
    original_project = (Path(plan['arm_working_directories']['head']) / spec_path).parent.parent.parent
    for suite in verdict.get('suites') or []:
        if 'known_flaky' in suite or 'known_flaky_waived' in (suite.get('classification') or {}):
            validate_suite_projection(plan, suite, project_root=original_project)
    register = load_register(project_root, main_revision, source='main')
    base = _git(repo, 'merge-base', main_revision, candidate).decode().strip()
    paths = changed_paths(project_root, base, candidate)
    settlements = []
    for suite in verdict.get('suites') or []:
        result = suite_qualification(register, suite, paths,
            command_kind=plan_command_kind(plan, suite, project_root=original_project))
        failures = {name for sample in (suite.get('samples') or {}).get('head', []) for name in sample.get('failing', [])}
        if failures - set(result['known_flaky_waived']):
            raise RegisterError('known_flaky_main_settlement_has_unwaived_failures')
        settlements.append({'known_flaky': result})
    return aggregate(settlements)




def spec_path_in_view(view, spec_id):
    found = []
    for path in view.paths():
        if path.startswith('.nightshift/specs/') and path.endswith('.md'):
            front = _frontmatter(view.blob(path).decode('utf-8', 'replace'))
            if isinstance(front, dict) and front.get('id') == spec_id:
                found.append(path)
    if len(found) != 1:
        raise RegisterError('known_flaky_project_spec_identity_unavailable')
    return Path(found[0])


def visible_runs(install):
    from telemetry_state import telemetry_path
    directory = telemetry_path(Path(install), Path('metrics'))
    result = []
    for path in sorted(directory.glob('known-flaky-*.json')):
        spec_id = path.name[len('known-flaky-'):-len('.json')]
        record = visible_for_spec(install, spec_id)
        if record is not None and record['waived_count']:
            result.append(record)
    return result

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    validate = sub.add_parser('validate')
    validate.add_argument('--repo', type=Path, default=Path('.'))
    validate.add_argument('--ref')
    validate.add_argument('--staged', action='store_true')
    report = sub.add_parser('report')
    report.add_argument('--verdict', required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == 'validate':
        if not args.staged and args.ref is None:
            result = validate_worktree(args.repo)
            print(json.dumps({key: result[key] for key in ['valid', 'present', 'errors', 'warnings']}, sort_keys=True))
            return 0 if result['valid'] else 1
        record = load_register(args.repo, args.ref or 'HEAD', source='validation', staged=args.staged)
        print(json.dumps({'valid': not record.errors, 'present': record.present,
                          'errors': list(record.errors), 'warnings': list(record.warnings)}, sort_keys=True))
        return 1 if record.errors else 0
    verdict = json.loads(args.verdict.read_text())
    print(report_block(aggregate(verdict.get('suites') or [])), end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
