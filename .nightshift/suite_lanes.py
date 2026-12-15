#!/usr/bin/env python3
"""SPEC-NS-KIT-306: one conservative suite lattice for every acceptance consumer.

Selection is independent of risk. ``full`` absorbs named suites; ``none`` is
bottom. Git capture is read-only and freezes committed authority, never worker
YAML. The returned public decision contains no repository paths or raw source.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
from typing import Any, Callable, Iterable, Mapping

from scope_guard import _glob_match, scope_from_main

SCHEMA_VERSION = 1
STRUCTURAL_GATES = ('fresh_independent_verifier', 'red_proof_binding', 'head_execution',
                    'scope', 'evidence_gate', 'integrity_verification', 'fresh_main')
_NAME = re.compile(r'^[A-Za-z0-9_-]+$')
_DOC_EXTENSIONS = frozenset({'.md', '.rst', '.txt', '.adoc'})


class SuiteOverrideRefused(ValueError):
    def __init__(self, paths: Iterable[str], reason: str = 'suite_override_narrower'):
        self.reason = reason
        self.uncovered_paths = tuple(sorted(set(paths)))
        super().__init__(reason + ': ' + ', '.join(self.uncovered_paths))


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()


def valid_pattern(value: Any) -> bool:
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and not value.startswith('/') and '\\' not in value and '\x00' not in value
            and '\n' not in value and '..' not in value.split('/')
            and not any(symbol in value for symbol in '[]{}'))


def path_matches(path: str, patterns: Iterable[str]) -> bool:
    return any(_glob_match(pattern, path) for pattern in patterns)


def exempt_path(path: str) -> bool:
    # Same kit evidence categories as scope_guard, at either supported kit home.
    parts = PurePosixPath(path).parts
    relative = '/'.join(parts[1:]) if parts and parts[0] in {'.nightshift', 'canonical'} else path
    return (relative.startswith(('specs/', 'reports/', 'metrics/', 'red-proofs/', 'runs/',
                                 'knowledge/attempts/', 'release-handoffs/'))
            or PurePosixPath(path).suffix.lower() in _DOC_EXTENSIONS)


def resolve_catalog_configuration(config: Mapping[str, Any], read_text: Callable[[str], str],
                                  tracked_paths: Iterable[str] | None = None) -> dict[str, Any]:
    """Resolve one catalog through the caller's exact configuration authority.

    Git acceptance supplies a pinned-object reader; an installation diagnostic
    supplies its owned current-root reader. Invalid/unavailable data stays an
    explicit invalid declaration, never a fallback to inline worker data.
    Absence preserves the complete legacy configuration and its values.

    BUG-NS-KIT-366: a catalog that owns folders is expanded against
    *tracked_paths* (the tracked files of the tree being evaluated), so the
    resolved configuration holds one exact owner per file. Without a tracked
    list such a catalog stays an invalid declaration (selection falls back full).
    """
    result = copy.deepcopy(dict(config))
    commands = result.get('commands')
    if not isinstance(commands, dict) or 'domain_catalog_file' not in commands:
        return result
    try:
        from nightshift_verification.domain_catalog import DomainCatalog, CatalogError, _path, load_catalog_json
        path = _path(commands['domain_catalog_file'])
        data = load_catalog_json(read_text(path))
        catalog = DomainCatalog(data)
        if catalog.prefixes:
            if tracked_paths is None:
                raise CatalogError('domain_catalog_prefixes_unexpanded')
            data = catalog.expanded(tracked_paths).to_data()
        commands['domain_catalog'] = data
    except (OSError, ValueError, TypeError, ImportError):
        commands['domain_catalog'] = None
    return result


def read_catalog_in_root(root: Path, path: str) -> str:
    """Read diagnostic/current-workspace data without following an escape."""
    root = root.resolve()
    target = (root / path).resolve()
    try:
        target.relative_to(root)
    except ValueError as error:
        raise ValueError('suite_domain_catalog_outside_root') from error
    return target.read_text(encoding='utf-8')


def declarations(config: Mapping[str, Any]) -> tuple[str | None, dict[str, dict[str, Any]]]:
    commands = config.get('commands', {})
    if not isinstance(commands, dict):
        raise ValueError('suite_declaration_malformed')
    full = commands.get('test')
    if isinstance(full, list):
        # SPEC-NS-KIT-348: list form is the full lane as its declared suites, in
        # order. An invalid list, or one combined with named lane suites or a
        # domain catalog, is malformed: never executable, never a fallback.
        import run_validation as suite_commands
        try:
            plan = suite_commands.plan_for(commands)
        except suite_commands.TestSuitesError as error:
            raise ValueError('suite_declaration_malformed') from error
        return tuple(plan.commands), {}
    if full is not None and not isinstance(full, str):
        raise ValueError('suite_declaration_malformed')
    full = full.strip() or None if isinstance(full, str) else None
    raw = commands.get('suites', {})
    if not isinstance(raw, dict):
        raise ValueError('suite_declaration_malformed')
    if 'domain_suite_policy' in commands and not any(key in commands for key in ('domain_catalog', 'domain_catalog_file')):
        raise ValueError('suite_domain_catalog_missing')
    if 'domain_catalog' in commands or 'domain_catalog_file' in commands:
        try:
            from nightshift_verification.domain_catalog import DomainCatalog, CatalogError
            catalog = DomainCatalog(commands.get('domain_catalog'))
            if 'domain_suite_policy' in commands:
                from nightshift_verification.domain_commands import POLICY, compile_commands
                if commands['domain_suite_policy'] != POLICY or raw:
                    raise CatalogError('domain_catalog_competing_commands')
                raw = compile_commands(full, catalog)
            if set(raw) != set(catalog.suites):
                raise CatalogError('domain_catalog_suite_commands_incomplete')
            compiled = {}
            for name, declaration in raw.items():
                if (not isinstance(declaration, dict) or set(declaration) != {'command'}
                        or not isinstance(declaration['command'], str) or not declaration['command'].strip()):
                    raise CatalogError('domain_catalog_suite_command_invalid')
                compiled[name] = {'command': declaration['command'],
                                  'inputs': list(catalog.required_inputs(name))}
            raw = compiled
        except (ValueError, TypeError, AttributeError, ImportError) as error:
            raise ValueError('suite_domain_catalog_invalid') from error
    suites = {}
    for name, declaration in raw.items():
        if (not isinstance(name, str) or not _NAME.fullmatch(name) or name == 'none'
                or not isinstance(declaration, dict) or set(declaration) - {'command', 'inputs'}):
            raise ValueError('suite_declaration_malformed')
        command, inputs = declaration.get('command'), declaration.get('inputs')
        if (not isinstance(command, str) or not command.strip() or not isinstance(inputs, list)
                or not inputs or not all(valid_pattern(pattern) for pattern in inputs)
                or (name == 'full' and command.strip() != full)):
            raise ValueError('suite_declaration_malformed')
        suites[name] = {'command': command.strip(), 'inputs': sorted(set(inputs))}
    return full, suites


def derived_code_paths(config: Mapping[str, Any]) -> list[str]:
    """Legacy explicit paths/union; catalog mode retains all arbitrary hook gates."""
    commands = config.get('commands', {})
    if not isinstance(commands, dict):
        raise ValueError('suite_declaration_malformed')
    explicit = commands.get('code_paths')
    if any(key in commands for key in ('domain_catalog', 'domain_catalog_file')):
        # code_paths gates arbitrary lint/type-check commands, not just tests.
        # Domain test facts cannot prove those commands ignore an unknown path.
        # Empty is the existing 'retain all gates' sentinel, not 'no tests'.
        if explicit is not None and (not isinstance(explicit, list) or not all(valid_pattern(item) for item in explicit)):
            raise ValueError('code_paths_malformed')
        return []
    if explicit is not None:
        if not isinstance(explicit, list) or not all(valid_pattern(item) for item in explicit):
            raise ValueError('code_paths_malformed')
        return sorted(set(explicit))
    _, suites = declarations(config)
    return sorted({pattern for row in suites.values() for pattern in row['inputs']})


def configuration_warnings(config: Mapping[str, Any], tracked_paths: Iterable[str]) -> list[tuple[str, str]]:
    tracked = tuple(tracked_paths)
    try:
        _, suites = declarations(config)
        derived_code_paths(config)
        domain_mode = any(key in config.get('commands', {}) for key in ('domain_catalog', 'domain_catalog_file'))
        if domain_mode:
            from nightshift_verification.domain_catalog import DomainCatalog
            DomainCatalog(config['commands'].get('domain_catalog')).assert_tracked_inventory(tracked)
    except ValueError as error:
        return [('NS-CFG-SUITE-MALFORMED', str(error))]
    findings = []
    tracked_set = set(tracked)
    for name, row in suites.items():
        for pattern in row['inputs']:
            present = pattern in tracked_set if domain_mode else any(_glob_match(pattern, path) for path in tracked)
            if not present:
                findings.append(('NS-CFG-SUITE-INPUT-EMPTY', f'commands.suites.{name}: {pattern} matches no tracked path'))
    explicit = config.get('commands', {}).get('code_paths')
    if explicit is not None and not domain_mode:
        declared = [pattern for row in suites.values() for pattern in row['inputs']]
        disagreement = [path for path in tracked if path_matches(path, explicit) != path_matches(path, declared)]
        if disagreement:
            findings.append(('NS-CFG-CODE-PATHS-DISAGREE', 'commands.code_paths differs from suite inputs: ' + ', '.join(sorted(disagreement))))
    return findings


def policy_configuration(config: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize only actual suite dependencies; unsupported values fail full."""
    # Only suite policy fields affect this decision. Unrelated YAML values
    # (including legal dates in project metadata) are not an input dependency.
    raw_commands = config.get('commands', {}) if isinstance(config, Mapping) else None
    policy_commands = ({key: raw_commands[key] for key in ('test', 'suites', 'domain_catalog_file', 'domain_catalog', 'domain_suite_policy', 'domain_results') if key in raw_commands}
                       if isinstance(raw_commands, dict) else None)
    try:
        json.dumps(policy_commands, allow_nan=False)
    except (TypeError, ValueError):
        full_value = raw_commands.get('test') if isinstance(raw_commands, dict) else None
        policy_commands = {'test': full_value if isinstance(full_value, str) else None, 'suites': None}
    return {'commands': policy_commands}


def derive_selection(config: Mapping[str, Any], scope_write: Iterable[str], diff_paths: Iterable[str] | None,
                     *, tracked_paths: Iterable[str] = (), drift_paths: Iterable[str] = (),
                     override_commands: Iterable[str] | None = None) -> dict[str, Any]:
    """Pure conservative selection. Missing/uncovered inputs never become none."""
    config = policy_configuration(config)
    scope, tracked, drift = list(scope_write), sorted(set(tracked_paths)), sorted(set(drift_paths))
    domain_mode = any(key in (config.get('commands') or {}) for key in ('domain_catalog', 'domain_catalog_file'))
    is_exempt = (lambda path: False) if domain_mode else exempt_path
    actual = None if diff_paths is None else sorted(set(diff_paths))
    full, suites, malformed = None, {}, False
    try:
        full, suites = declarations(config)
        if domain_mode:
            from nightshift_verification.domain_catalog import DomainCatalog
            DomainCatalog(config['commands'].get('domain_catalog')).assert_tracked_inventory(tracked)
    except (ValueError, TypeError, AttributeError, ImportError):
        malformed = True
        raw = config.get('commands', {}) if isinstance(config, Mapping) else {}
        value = raw.get('test') if isinstance(raw, dict) else None
        full = value.strip() if isinstance(value, str) and value.strip() else None
    selected, covered, uncovered = set(), set(), set()
    reason, source = 'suite_scope_derived', 'scope'
    if malformed or not all(valid_pattern(item) for item in scope):
        selected, reason = {'full'}, 'suite_declaration_malformed'
    elif actual is None:
        selected, reason, source = {'full'}, 'suite_diff_unavailable', 'diff'
    elif any(not valid_pattern(path) or any(c in path for c in '*?[') for path in actual + drift):
        selected, reason, source = {'full'}, 'suite_diff_malformed', 'diff'
    elif any(not path_matches(path, scope) and not is_exempt(path) for path in actual):
        selected, reason, source = {'full'}, 'suite_diff_outside_scope', 'diff'
        uncovered.update(path for path in actual if not path_matches(path, scope) and not is_exempt(path))
    else:
        expanded = {path for path in tracked + (actual or []) if path_matches(path, scope)}
        # A literal deleted/new path still contributes; an unexpandable glob is
        # unknown, rather than evidence that its possible code impact is empty.
        for pattern in scope:
            if not any(_glob_match(pattern, path) for path in expanded):
                if any(c in pattern for c in '*?['):
                    if not is_exempt(pattern):
                        uncovered.add(pattern)
                else:
                    expanded.add(pattern)
        # Catalog inputs are validated exact names, not globs. Index their
        # consumers once; scanning every suite's entire closure per changed
        # path becomes quadratic on a complete repository inventory.
        exact_consumers: dict[str, set[str]] = {}
        if domain_mode:
            for name, row in suites.items():
                for path in row['inputs']:
                    exact_consumers.setdefault(path, set()).add(name)
        def classify(paths: Iterable[str]) -> set[str]:
            result = set()
            for path in paths:
                matches = (exact_consumers.get(path, set()) if domain_mode else
                           {name for name, row in suites.items() if path_matches(path, row['inputs'])})
                if matches:
                    covered.add(path)
                    result.update(matches)
                elif not is_exempt(path):
                    uncovered.add(path)
                    result.add('full')
            return {'full'} if 'full' in result else result
        scoped = classify(sorted(expanded))
        changed = classify((actual or []) + drift)
        selected = scoped | changed
        if 'full' in selected:
            selected = {'full'}
        if changed - scoped or drift:
            source = 'diff'
            reason = 'suite_diff_derived'
        if uncovered:
            selected, reason = {'full'}, 'suite_path_uncovered'
            if set(uncovered) & set((actual or []) + drift):
                source = 'diff'
    required = set(selected)
    override = None
    if override_commands is not None:
        override_commands = list(override_commands)
        requested = set()
        for command in override_commands:
            if not isinstance(command, str) or not command.strip():
                raise SuiteOverrideRefused(uncovered or (actual or scope), 'suite_override_unknown')
            command = command.strip()
            if full and (command in full if isinstance(full, tuple) else command == full):
                requested.add('full')
            else:
                names = {name for name, row in suites.items() if row['command'] == command}
                if not names:
                    raise SuiteOverrideRefused(uncovered or (actual or scope), 'suite_override_unknown')
                requested.update(names)
        if 'full' not in requested and ('full' in required or not required <= requested):
            required_paths = sorted(set((actual or []) + scope + drift))
            raise SuiteOverrideRefused(uncovered or required_paths)
        selected = {'full'} if 'full' in requested else requested
        override = {'requested': sorted(requested) or ['none'], 'reason_code': 'suite_override_upward',
                    'derived': sorted(required) or ['none']}
    names = sorted(selected) or ['none']
    commands = ((list(full) if isinstance(full, tuple) else [full]) if names == ['full'] and full else
                list(dict.fromkeys(suites[name]['command'] for name in names if name not in {'none', 'full'})))
    inputs = {'config': config, 'scope_write': scope, 'diff_paths': actual, 'drift_paths': drift, 'tracked_paths': tracked}
    return {'schema_version': SCHEMA_VERSION, 'selected': names, 'verification_lane': '+'.join(names),
            'source': source, 'reason_code': reason, 'covered_path_count': len(covered),
            'uncovered_path_count': len(uncovered), 'commands': commands, 'override': override,
            'input_sha256': digest(inputs), 'structural_gates': list(STRUCTURAL_GATES),
            'execution_required': names != ['none'], 'executable': names == ['none'] or bool(commands)}


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(['git', *args], cwd=root, text=True, capture_output=True, check=False)
    if result.returncode:
        raise ValueError('suite_git_input_unavailable')
    return result.stdout


def _config_authority_path(spec_path: str | None, authority_paths: Iterable[str]) -> str | None:
    """A spec and its sibling configuration have the same namespace owner.

    This is the same sibling-home convention as project_spec_rules.capture_for_spec.
    A missing owning config never grants a different installation authority.
    Spec-less legacy project capture preserves its historical discovery order.
    """
    if spec_path is not None:
        if not valid_pattern(spec_path) or any(c in spec_path for c in '*?'):
            raise ValueError('suite_spec_path_invalid')
        from project_spec_rules import config_relative_for_spec
        candidates = [config_relative_for_spec(spec_path)]
    else:
        candidates = ['.nightshift/config.yaml', 'config.yaml', 'canonical/config.yaml']
    known = set(authority_paths)
    return next((path for path in candidates if path in known), None)


def capture_selection(root: Path, *, baseline_ref: str, head_ref: str, spec_path: str | None,
                      main_branch: str = 'main', fresh_main: bool = False,
                      override_commands: Iterable[str] | None = None) -> dict[str, Any]:
    """Capture exact Git inputs. All Git operations read objects; none run hooks."""
    from config_migrations import load_config_documents, merge_config_documents
    root = root.resolve()
    baseline, head, authority = (_git(root, 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}').strip()
                                 for ref in (baseline_ref, head_ref, main_branch))
    authority_paths = _git(root, 'ls-tree', '-r', '--name-only', '-z', authority).rstrip('\0').split('\0')
    config_path = _config_authority_path(spec_path, authority_paths)
    config = {}
    malformed = False
    if config_path:
        try:
            config = merge_config_documents(load_config_documents(_git(root, 'show', f'{authority}:{config_path}')))
        except ValueError:
            malformed = True
    else:
        malformed = True
    tracked = _git(root, 'ls-tree', '-r', '--name-only', '-z', head).rstrip('\0').split('\0')
    config = resolve_catalog_configuration(config, lambda path: _git(root, 'show', f'{authority}:{path}'),
                                           tracked_paths=tracked)
    config = policy_configuration(config)
    scope = scope_from_main(root, spec_path, main_branch).write if spec_path else []
    try:
        changed = _git(root, 'diff', '--no-renames', '--name-only', '-z', baseline, head, '--').rstrip('\0').split('\0')
        changed = [path for path in changed if path]
        drift = (_git(root, 'diff', '--no-renames', '--name-only', '-z', baseline, authority, '--').rstrip('\0').split('\0')
                 if fresh_main else [])
        drift = [path for path in drift if path]
    except ValueError:
        changed, drift = None, []
    if malformed:
        commands = config.get('commands')
        config = {'commands': {**(commands if isinstance(commands, dict) else {}), 'suites': None}}
    override_commands = list(override_commands) if override_commands is not None else None
    inputs = {'config': config, 'scope_write': scope, 'diff_paths': changed, 'tracked_paths': tracked, 'drift_paths': drift}
    record = derive_selection(**inputs, override_commands=override_commands)
    return {'schema_version': SCHEMA_VERSION, 'source_root': str(root), 'baseline_ref': baseline,
            'head_ref': head, 'authority_ref': authority, 'config_path': config_path,
            'spec_path': spec_path, 'main_branch': main_branch, 'fresh_main': fresh_main,
            'inputs': inputs, 'override_commands': override_commands, 'record': record}


def validate_capture(capture: Mapping[str, Any], *, candidate_revision: str | None = None,
                     parent_root: Path | None = None) -> dict[str, Any]:
    """Parent validation rederives the decision and reloads pinned authority."""
    if (not isinstance(capture, dict) or type(capture.get('schema_version')) is not int
            or capture['schema_version'] != SCHEMA_VERSION or 'config_path' not in capture):
        raise ValueError('suite_capture_invalid')
    root = parent_root or Path(capture['source_root'])
    if candidate_revision is not None and capture['head_ref'] != candidate_revision:
        raise ValueError('suite_capture_candidate_mismatch')
    expected = derive_selection(**capture['inputs'], override_commands=capture['override_commands'])
    if digest(expected) != digest(capture['record']):
        raise ValueError('suite_selection_binding_invalid')
    current = capture_selection(root, baseline_ref=capture['baseline_ref'], head_ref=capture['head_ref'],
        spec_path=capture['spec_path'], main_branch=capture['main_branch'], fresh_main=capture['fresh_main'],
        override_commands=capture['override_commands'])
    if (current['config_path'] != capture['config_path']
            or digest(current['inputs']) != digest(capture['inputs'])
            or digest(current['record']) != digest(capture['record'])):
        raise ValueError('suite_committed_authority_changed')
    return expected


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository', type=Path, default=Path.cwd())
    parser.add_argument('--baseline', required=True)
    parser.add_argument('--head', required=True)
    parser.add_argument('--spec-path', required=True)
    parser.add_argument('--main-branch', default='main')
    parser.add_argument('--fresh-main', action='store_true')
    args = parser.parse_args()
    capture = capture_selection(args.repository, baseline_ref=args.baseline, head_ref=args.head,
                                spec_path=args.spec_path, main_branch=args.main_branch, fresh_main=args.fresh_main)
    print(json.dumps(capture['record'], sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
