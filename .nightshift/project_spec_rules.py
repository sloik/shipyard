"""SPEC321: bounded inert project policy, captured separately from declarations.

No policy module, command, expression, regular expression, URL or interpolation
is executed. Bundles contain immutable bytes; no process-global/project-ID cache.
"""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess

import yaml

MAX_FILES, MAX_FILE_BYTES, MAX_TOTAL_BYTES = 8, 65536, 262144
MAX_RULES, MAX_TOKENS, MAX_TOKEN_BYTES = 64, 16, 128
MAX_CONDITIONS, MAX_FINDINGS, MAX_SPEC_BYTES = 8, 64, 1048576
MAX_CONFIG_BYTES = 2097152
FAMILY = 'project-spec-rule'
KINDS = frozenset({'required_section', 'required_table', 'forbidden_tokens'})


class PolicyError(ValueError):
    pass


@dataclass(frozen=True)
class CapturedPolicyBundle:
    project: str
    config_sha256: str
    files: tuple[str, ...] = ()
    sources: tuple[tuple[str, str, bytes], ...] = ()
    rules: tuple[bytes, ...] = ()
    errors: tuple[str, ...] = ()
    enabled: bool = False

    @property
    def policy_digest(self):
        return _hash(json.dumps([self.files, [(p, h) for p, h, _ in self.sources]], separators=(',', ':')).encode())


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PolicyError('duplicate JSON key')
        result[key] = value
    return result


def _text(value, label, *, size=256):
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > size or any(ord(c) < 32 for c in value):
        raise PolicyError('invalid ' + label)
    return value


def relative(value):
    _text(value, 'project-relative path', size=256)
    if (re.fullmatch(r'[A-Za-z0-9_./-]+', value) is None or value.startswith('/')
            or any(part in {'', '.', '..'} for part in value.split('/'))):
        raise PolicyError('unsafe project-relative path')
    return value


def _config_locator(value):
    """An opaque project-relative Git locator, never a declared policy filename.

    Git permits whitespace/brackets in components. Preserve those exact names;
    forbid normalization/escape aliases and NUL before captured lookup or dirfd IO.
    The separate policy-reference grammar in relative() remains unchanged.
    """
    if (not isinstance(value, str) or not value or len(value.encode('utf-8')) > 4096
            or '\0' in value or value.startswith('/')
            or any(part in {'', '.', '..'} for part in value.split('/'))):
        raise PolicyError('unsafe configuration locator')
    return value


def _scalar(value):
    return ((type(value) is bool) or (type(value) is int and abs(value) <= 1000000)
            or (isinstance(value, str) and bool(value.strip()) and len(value.encode()) <= 256))


def declaration(config):
    """Only this exact optional key enables reads; null/absence reads no policy."""
    if not config or b'project_spec_rules' not in config:
        return ()
    if len(config) > MAX_CONFIG_BYTES:
        raise PolicyError('configuration exceeds byte cap')
    try:
        ordinary = list(yaml.safe_load_all(config.decode('utf-8')))
    except (UnicodeError, yaml.YAMLError, RecursionError) as error:
        raise PolicyError('malformed project rule configuration') from error
    ordinary_values = [row['project_spec_rules'] for row in ordinary if isinstance(row, dict) and 'project_spec_rules' in row]
    if not ordinary_values or all(value is None for value in ordinary_values):
        return ()
    # Duplicate-aware YAML is used only for enabled declarations. Other kit
    # configuration remains owned by its existing validators.
    class Loader(yaml.SafeLoader):
        pass
    def mapping(loader, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise PolicyError('duplicate or non-string configuration key')
            result[key] = loader.construct_object(value_node, deep=deep)
        return result
    Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    try:
        documents = list(yaml.load_all(config.decode('utf-8'), Loader=Loader))
    except (UnicodeError, yaml.YAMLError, RecursionError) as error:
        raise PolicyError('malformed project rule configuration') from error
    values = [row['project_spec_rules'] for row in documents if isinstance(row, dict) and 'project_spec_rules' in row]
    if len(values) > 1:
        raise PolicyError('duplicate project_spec_rules declaration')
    if not values or values[0] is None:
        return ()
    value = values[0]
    if not isinstance(value, dict) or set(value) != {'files'}:
        raise PolicyError('project_spec_rules must contain only files')
    files = value['files']
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        raise PolicyError('rule file count outside cap')
    result = tuple(relative(path) for path in files)
    if len(set(result)) != len(result):
        raise PolicyError('duplicate rule file declaration')
    return result


def parse_rules(data):
    if len(data) > MAX_FILE_BYTES:
        raise PolicyError('rule file exceeds byte cap')
    try:
        document = json.loads(data.decode('utf-8'), object_pairs_hook=_object,
            parse_constant=lambda _: (_ for _ in ()).throw(PolicyError('non-finite JSON constant')))
    except (UnicodeError, ValueError, RecursionError) as error:
        raise PolicyError('malformed or duplicate JSON rule data') from error
    if (not isinstance(document, dict) or set(document) != {'schema_version', 'rules'}
            or type(document['schema_version']) is not int or document['schema_version'] != 1):
        raise PolicyError('unsupported closed rule schema')
    rules = document['rules']
    if not isinstance(rules, list) or not 1 <= len(rules) <= MAX_RULES:
        raise PolicyError('rule count outside cap')
    for rule in rules:
        if not isinstance(rule, dict) or not {'id', 'kind', 'severity'} <= set(rule):
            raise PolicyError('rule requires id/kind/severity')
        if not isinstance(rule['id'], str) or re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,63}', rule['id']) is None:
            raise PolicyError('invalid local rule id')
        kind = rule['kind']
        if not isinstance(kind, str) or kind not in KINDS or rule['severity'] not in ('error', 'warning'):
            raise PolicyError('unknown rule kind or severity')
        extra = {'required_section': {'section', 'line_prefix'}, 'required_table': {'section', 'columns'},
                 'forbidden_tokens': {'tokens', 'case_sensitive'}}[kind]
        if set(rule) - ({'id', 'kind', 'severity', 'when'} | extra):
            raise PolicyError('unknown rule key')
        if kind in {'required_section', 'required_table'}:
            _text(rule.get('section'), 'section')
            if rule['section'].startswith('#'):
                raise PolicyError('section is an exact heading title without hashes')
        if kind == 'required_section' and 'line_prefix' in rule:
            _text(rule['line_prefix'], 'line prefix', size=128)
        if kind == 'required_table':
            columns = rule.get('columns')
            if not isinstance(columns, list) or not 1 <= len(columns) <= 16:
                raise PolicyError('table columns outside cap')
            for column in columns:
                _text(column, 'table column', size=128)
            if len(set(columns)) != len(columns):
                raise PolicyError('duplicate table column')
        if kind == 'forbidden_tokens':
            tokens = rule.get('tokens')
            if not isinstance(tokens, list) or not 1 <= len(tokens) <= MAX_TOKENS:
                raise PolicyError('token count outside cap')
            for token in tokens:
                _text(token, 'literal token', size=MAX_TOKEN_BYTES)
            if len(set(tokens)) != len(tokens) or type(rule.get('case_sensitive', True)) is not bool:
                raise PolicyError('duplicate token or invalid case_sensitive')
        when = rule.get('when', {})
        if not isinstance(when, dict) or set(when) - {'metadata', 'nfrs_any'}:
            raise PolicyError('unknown condition')
        metadata = when.get('metadata', {})
        if not isinstance(metadata, dict) or len(metadata) > MAX_CONDITIONS:
            raise PolicyError('metadata condition outside cap')
        for key, value in metadata.items():
            if not isinstance(key, str) or re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', key) is None or not _scalar(value):
                raise PolicyError('metadata condition must use bounded exact scalars')
        nfrs = when.get('nfrs_any', [])
        if not isinstance(nfrs, list) or len(nfrs) > 16 or ('nfrs_any' in when and not nfrs):
            raise PolicyError('NFR condition outside cap')
        if any(not isinstance(nfr, str) or re.fullmatch(r'NFR-[A-Z0-9-]{1,100}', nfr) is None for nfr in nfrs):
            raise PolicyError('invalid exact NFR condition')
    return rules


def _capture(config, project, read):
    files, sources, rules = (), [], []
    try:
        files = declaration(config)
        ids = set()
        for path in files:
            data = read(path)
            if sum(len(raw) for _, _, raw in sources) + len(data) > MAX_TOTAL_BYTES:
                raise PolicyError('total rule bytes exceed cap')
            source_hash = _hash(data)
            sources.append((path, source_hash, data))
            for rule in parse_rules(data):
                if rule['id'] in ids:
                    raise PolicyError('duplicate local rule id')
                ids.add(rule['id'])
                rules.append(json.dumps({**rule, '_source': path, '_sha256': source_hash}, sort_keys=True).encode())
                if len(rules) > MAX_RULES:
                    raise PolicyError('total rule count exceeds cap')
        return CapturedPolicyBundle(str(project), _hash(config), files, tuple(sources), tuple(rules), enabled=bool(files))
    except (OSError, PolicyError, ValueError, TypeError, RecursionError) as error:
        return CapturedPolicyBundle(str(project), _hash(config), files, tuple(sources), (),
            (f'{FAMILY}-invalid: {str(error)[:160] if isinstance(error, PolicyError) else "policy source unavailable or malformed"}',), True)


def project_root(config_path):
    path = Path(config_path).absolute()
    result = subprocess.run(['git', '-C', str(path.parent), 'rev-parse', '--show-toplevel'], capture_output=True, text=True)
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else path.parent.parent.resolve()


def config_relative_to_project(config_path, root):
    """Normalize only the outer trusted anchor; retain all child components."""
    path, root = Path(config_path).absolute(), Path(root).resolve()
    anchor = next((parent for parent in reversed(path.parents) if parent.resolve() == root), None)
    if anchor is None:
        raise PolicyError('configuration is outside the project anchor')
    return _config_locator(path.relative_to(anchor).as_posix())


def same_typed_input(left, right, _seen=None):
    """Compare parsed inputs without Python's Boolean/numeric aliases."""
    if type(left) is not type(right):
        return False
    seen = set() if _seen is None else _seen
    pair = (id(left), id(right))
    if pair in seen:
        return True
    seen.add(pair)
    if isinstance(left, dict):
        tagged = {(type(key), key): value for key, value in right.items()}
        return len(left) == len(right) and all(
            (type(key), key) in tagged and same_typed_input(value, tagged[type(key), key], seen)
            for key, value in left.items())
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(same_typed_input(a, b, seen) for a, b in zip(left, right))
    if isinstance(left, (set, frozenset)):
        return {(type(value), value) for value in left} == {(type(value), value) for value in right}
    return left is right or left == right


def _regular_read(root, relative_path, cap, *, configuration=False):
    (_config_locator if configuration else relative)(relative_path)
    parts = PurePosixPath(relative_path).parts
    descriptors = []
    try:
        current = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        descriptors.append(current)
        for part in parts[:-1]:
            current = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            descriptors.append(current)
        member = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current)
        descriptors.append(member)
        metadata = os.fstat(member)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > cap:
            raise PolicyError('policy source is not a bounded regular file')
        with os.fdopen(os.dup(member), 'rb') as handle:
            data = handle.read(cap + 1)
        if len(data) > cap:
            raise PolicyError('policy source exceeds byte cap')
        return data
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def capture(config_path, *, root=None):
    config_path = Path(config_path).absolute()
    root = Path(root).resolve() if root is not None else project_root(config_path)
    try:
        if config_path.is_file() and config_path.stat().st_size > MAX_CONFIG_BYTES:
            raise PolicyError('configuration exceeds byte cap')
        config = config_path.read_bytes() if config_path.is_file() else b''
        # Disabled installs preserve compatibility without following rule paths.
        if not declaration(config):
            return CapturedPolicyBundle(str(root), _hash(config))
        # Normalize only the trusted project anchor (e.g. macOS /var alias).
        # Preserve every component beneath it for descriptor no-follow checks.
        config_relative = config_relative_to_project(config_path, root)
        config = _regular_read(root, config_relative, MAX_CONFIG_BYTES, configuration=True)
        return _capture(config, root, lambda path: _regular_read(root, path, MAX_FILE_BYTES))
    except (OSError, ValueError, TypeError, RecursionError, RuntimeError) as error:
        return CapturedPolicyBundle(str(root), '', errors=(f'{FAMILY}-invalid: {str(error)[:160] if isinstance(error, PolicyError) else "policy source unavailable or malformed"}',), enabled=True)


def capture_index(root, config_relative, entries, read_blob):
    """Read ONLY captured index/tree object IDs; no filesystem fallback."""
    root = Path(root).resolve()
    def read(path, cap, *, configuration=False):
        (_config_locator if configuration else relative)(path)
        for parent in (PurePosixPath(path), *PurePosixPath(path).parents):
            member = entries.get(parent.as_posix())
            if member and member['mode'] in {'120000', '160000'}:
                raise PolicyError('non-regular index policy component')
        entry = entries.get(path)
        if entry is None or entry['mode'] not in {'100644', '100755'}:
            raise PolicyError('missing regular captured policy source')
        size = subprocess.run(['git', '-C', str(root), 'cat-file', '-s', entry['sha']], capture_output=True)
        if size.returncode or not size.stdout.strip().isdigit() or int(size.stdout) > cap:
            raise PolicyError('captured policy exceeds byte cap or is unavailable')
        data = read_blob(entry['sha'])
        if len(data) > cap:
            raise PolicyError('captured policy exceeds byte cap')
        return data
    try:
        _config_locator(config_relative)
        entry = entries.get(config_relative)
        if entry is None:
            return CapturedPolicyBundle(str(root), _hash(b''))
        if entry['mode'] == '120000':
            import posixpath
            target, seen = config_relative, set()
            for _ in range(8):
                if target in seen:
                    raise PolicyError('cyclic captured configuration symlink')
                seen.add(target)
                member = entries.get(target)
                if member is None:
                    raise PolicyError('missing captured configuration target')
                if member['mode'] != '120000':
                    config = read(target, MAX_CONFIG_BYTES, configuration=True)
                    if not declaration(config):
                        return CapturedPolicyBundle(str(root), _hash(config))
                    raise PolicyError('enabled configuration must be regular')
                destination = read_blob(member['sha']).decode('utf-8')
                if destination.startswith('/'):
                    raise PolicyError('escaping captured configuration symlink')
                target = _config_locator(posixpath.normpath(posixpath.join(posixpath.dirname(target), destination)))
            raise PolicyError('captured configuration symlink bound exceeded')
        config = read(config_relative, MAX_CONFIG_BYTES, configuration=True)
        return _capture(config, root, lambda path: read(path, MAX_FILE_BYTES))
    except (OSError, ValueError, TypeError, KeyError) as error:
        return CapturedPolicyBundle(str(root), '', errors=(f'{FAMILY}-invalid: {str(error)[:160] if isinstance(error, PolicyError) else "policy source unavailable or malformed"}',), enabled=True)


def capture_revision(root, config_relative, revision='HEAD'):
    root = Path(root).resolve()
    tree = subprocess.run(['git', '-C', str(root), 'ls-tree', '-r', '-z', revision], capture_output=True)
    if tree.returncode:
        return CapturedPolicyBundle(str(root), '', errors=(f'{FAMILY}-invalid: baseline source unavailable',), enabled=True)
    entries = {}
    for record in tree.stdout.split(b'\0'):
        if record:
            meta, path = record.split(b'\t', 1)
            mode, _, sha = meta.decode().split()
            entries[path.decode()] = {'mode': mode, 'sha': sha}
    def blob(sha):
        result = subprocess.run(['git', '-C', str(root), 'cat-file', 'blob', sha], capture_output=True)
        if result.returncode:
            raise PolicyError('captured policy blob unavailable')
        return result.stdout
    return capture_index(root, config_relative, entries, blob)


def config_relative_for_spec(spec_relative):
    """Project configuration sibling for an already-bound spec locator."""
    return (PurePosixPath(spec_relative).parent.parent / 'config.yaml').as_posix()


def capture_for_spec(spec_path, config_path=None, *, source_context=None):
    config_path = Path(config_path) if config_path is not None else Path(spec_path).parent.parent / 'config.yaml'
    if source_context is not None:
        root = Path(source_context.repository).resolve()
        config_relative = config_relative_for_spec(source_context.spec_path)
        entries = getattr(source_context, 'index_entries', None)
        if entries is not None:
            def blob(sha):
                result = subprocess.run(['git', '-C', str(root), 'cat-file', 'blob', sha], capture_output=True)
                if result.returncode:
                    raise PolicyError('captured index policy blob unavailable')
                return result.stdout
            return capture_index(root, config_relative, entries, blob)
        if not Path(spec_path).resolve().is_relative_to(root):
            return capture_revision(root, config_relative, source_context.revision)
    return capture(config_path)


def source_receipt(bundle):
    """Audit the actual capture; this is never an acceptance token or caller field."""
    if not bundle.enabled:
        return None
    if bundle.errors:
        raise PolicyError('invalid policy cannot produce a source receipt')
    return {'schema_version': 1, 'project_sha256': _hash(bundle.project.encode()),
            'config_sha256': bundle.config_sha256, 'policy_sha256': bundle.policy_digest,
            'sources': [{'path': path, 'sha256': digest, 'bytes': len(data)} for path, digest, data in bundle.sources]}


def verify_current(bundle, config_path):
    current = capture(config_path, root=bundle.project)
    if not bundle.enabled and not current.enabled:
        return []
    if (current.errors or current.project != bundle.project or current.config_sha256 != bundle.config_sha256
            or current.sources != bundle.sources or current.files != bundle.files):
        return [f'{FAMILY}-source-changed: captured policy differs before persistence']
    return []


def _applies(rule, fm):
    when = rule.get('when', {})
    for key, value in when.get('metadata', {}).items():
        actual = fm.get(key)
        if type(actual) is not type(value) or actual != value:
            return False
    nfrs = when.get('nfrs_any', [])
    declared = fm.get('nfrs')
    return not nfrs or (isinstance(declared, list) and any(nfr in declared for nfr in nfrs))


def _sections(body):
    sections, heading, lines, fence = {}, None, [], None
    for line in body.splitlines():
        marker = re.fullmatch(r' {0,3}(`{3,}|~{3,})(.*)', line)
        if fence is not None:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= fence[1] and not marker[2].strip():
                fence = None
            continue
        if marker:
            fence = (marker[1][0], len(marker[1]))
            continue
        match = re.fullmatch(r'#{1,6} +([^#].*?) *#*', line)
        if match:
            if heading is not None:
                sections.setdefault(heading, []).extend(lines)
            heading, lines = match[1].strip(), []
        elif heading is not None:
            lines.append(line)
    if heading is not None:
        sections.setdefault(heading, []).extend(lines)
    return sections


def decision(enabled, valid, applies, satisfied, warning):
    """Finite policy decision used by evaluator and native correspondence oracle."""
    if any(type(value) is not bool for value in (enabled, valid, applies, satisfied, warning)):
        raise PolicyError('decision inputs must be literal booleans')
    if not enabled:
        return 'disabled'
    if not valid:
        return 'invalid'
    if not applies or satisfied:
        return 'clear'
    return 'warning' if warning else 'error'


def evaluate(bundle, fm, body):
    initial = decision(bundle.enabled, not bool(bundle.errors), True, True, False)
    if initial == 'disabled':
        return []
    if initial == 'invalid':
        return list(bundle.errors)
    if not isinstance(body, str) or len(body.encode()) > MAX_SPEC_BYTES:
        return [f'{FAMILY}-invalid: spec exceeds match byte cap']
    sections = _sections(body)
    findings = []
    for encoded in bundle.rules:
        rule = json.loads(encoded)
        applies = _applies(rule, fm)
        if not applies:
            continue
        kind, evidence, missing = rule['kind'], '', False
        if kind == 'required_section':
            section = sections.get(rule['section'])
            missing = section is None or ('line_prefix' in rule and not any(line.strip().startswith(rule['line_prefix']) for line in section))
            evidence = 'required section/line ' + rule['section']
        elif kind == 'required_table':
            rows = sections.get(rule['section'], [])
            found = False
            for index, line in enumerate(rows[:-2]):
                columns = [cell.strip() for cell in line.strip().strip('|').split('|')]
                separators = [cell.strip() for cell in rows[index + 1].strip().strip('|').split('|')]
                data = [cell.strip() for cell in rows[index + 2].strip().strip('|').split('|')]
                if (columns == rule['columns'] and len(separators) == len(columns)
                        and all(re.fullmatch(r':?-{3,}:?', cell) for cell in separators)
                        and len(data) == len(columns) and all(data)):
                    found = True
                    break
            missing, evidence = not found, 'required table ' + rule['section']
        else:
            haystack = body if rule.get('case_sensitive', True) else body.casefold()
            hits = [token for token in rule['tokens'] if (token if rule.get('case_sensitive', True) else token.casefold()) in haystack]
            missing, evidence = bool(hits), 'forbidden literal ' + (hits[0] if hits else '')
        result = decision(True, True, applies, not missing, rule['severity'] == 'warning')
        if result in {'error', 'warning'}:
            prefix = 'WARNING: ' if result == 'warning' else ''
            findings.append(prefix + f"{FAMILY}: {rule['id']} {rule['_source']}@{rule['_sha256']}: excerpt={evidence[:160]}")
            if len(findings) >= MAX_FINDINGS:
                break
    return findings


def findings(bundle, fm, body, *, baseline_bundle=None, unchanged=False, promotion=False):
    result = evaluate(bundle, fm, body)
    historical = (not promotion and unchanged and not bundle.errors and baseline_bundle is not None
                  and not baseline_bundle.errors and bundle.policy_digest == baseline_bundle.policy_digest)
    if historical:
        return [row if row.startswith('WARNING: ') else 'WARNING: ' + row + ' [unchanged captured baseline]' for row in result]
    return result
