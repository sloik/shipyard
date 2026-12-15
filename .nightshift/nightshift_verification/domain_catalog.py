"""Validated input ownership and transitive suite dependencies.

This module supplies facts, not commands or evidence acceptance. suite_lanes
remains the selector; native producer/admission owners remain authoritative.
All paths are exact repository-relative Git names. Unknowns require full
qualification, including unknown documents and newly added fixture inputs.

Schema 2 (BUG-NS-KIT-366) lets a domain also own folders (``input_prefixes``,
each ending in ``/``). An exact entry wins over a prefix and the longest prefix
wins over a shorter one. Prefixes are expanded into the tracked files they
cover (:meth:`DomainCatalog.expanded`) before any input list or identity is
derived, so every consumer still sees one exact owner per tracked file. An
unexpanded catalog classifies paths but refuses required inputs.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
import hashlib
import json
from types import MappingProxyType
import re

_NAME = re.compile(r'^[A-Za-z][A-Za-z0-9_-]*$')


class CatalogError(ValueError):
    """Catalog cannot establish safe containment; caller must fall back full."""


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def _name(value: object) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value) or value in {'none', 'full'}:
        raise CatalogError('domain_catalog_name_invalid')
    return value


def _path(value: object) -> str:
    if (not isinstance(value, str) or not value or value != value.strip()
            or value.startswith('/') or '\\' in value
            or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or any(p in {'', '.', '..'} for p in value.split('/'))
            or any(c in value for c in '*?[]{}')):
        raise CatalogError('domain_catalog_exact_path_invalid')
    return value


def _prefix(value: object) -> str:
    if not isinstance(value, str) or not value.endswith('/') or value.endswith('//'):
        raise CatalogError('domain_catalog_prefix_invalid')
    _path(value[:-1])
    return value


def _list(value: object, validator: Callable[[object], str], *, nonempty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or (nonempty and not value):
        raise CatalogError('domain_catalog_list_invalid')
    values = tuple(validator(item) for item in value)
    if len(values) != len(set(values)):
        raise CatalogError('domain_catalog_duplicate_item')
    return tuple(sorted(values))


def _record(value: object, fields: set[str]) -> dict:
    if not isinstance(value, dict) or set(value) != fields:
        raise CatalogError('domain_catalog_fields_invalid')
    return value


@dataclass(frozen=True)
class Domain:
    inputs: tuple[str, ...]
    depends_on: tuple[str, ...]
    prefixes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Suite:
    domains: tuple[str, ...]
    test_modules: tuple[str, ...]
    platform: str


@dataclass(frozen=True)
class Impact:
    domains: tuple[str, ...]
    suites: tuple[str, ...]
    full_required: bool
    unknown_paths: tuple[str, ...]


@dataclass(frozen=True, init=False)
class DomainCatalog:
    """Immutable validated catalog. Dependency cycles conservatively cohere.

    Domain A depends on B means B's change affects A's checks, while A's input
    identity includes B's transitive inputs. A path has one owner. A test module
    belongs to one suite, whose declared domains must include that owner.
    """

    domains: Mapping[str, Domain]
    suites: Mapping[str, Suite]
    owners: Mapping[str, str]
    test_owners: Mapping[str, str]
    digest: str
    test_roots: tuple[str, ...]
    prefixes: Mapping[str, str]
    schema_version: int

    def __init__(self, data: object):
        root = _record(data, {'schema_version', 'domains', 'suites', 'test_roots'})
        if type(root['schema_version']) is not int or root['schema_version'] not in (1, 2):
            raise CatalogError('domain_catalog_version_invalid')
        version = root['schema_version']
        test_roots = _list(root['test_roots'], _path, nonempty=True)
        for key in ('domains', 'suites'):
            if not isinstance(root[key], dict) or not root[key]:
                raise CatalogError('domain_catalog_empty')
        domains = {}
        owners = {}
        prefixes = {}
        for raw_name, raw in root['domains'].items():
            name = _name(raw_name)
            if version == 1:
                row = _record(raw, {'inputs', 'depends_on'})
                inputs, folders = _list(row['inputs'], _path, nonempty=True), ()
            else:
                row = _record(raw, {'inputs', 'depends_on', 'input_prefixes'})
                inputs, folders = _list(row['inputs'], _path), _list(row['input_prefixes'], _prefix)
                if not inputs and not folders:
                    raise CatalogError('domain_catalog_list_invalid')
            dependencies = _list(row['depends_on'], _name)
            if name in dependencies:
                raise CatalogError('domain_catalog_self_dependency')
            for path in inputs:
                if path in owners:
                    raise CatalogError('domain_catalog_ambiguous_owner')
                owners[path] = name
            for folder in folders:
                if folder in prefixes:
                    raise CatalogError('domain_catalog_ambiguous_owner')
                prefixes[folder] = name
            domains[name] = Domain(inputs, dependencies, folders)
        ordered = tuple(sorted(prefixes, key=len, reverse=True))
        for path, name in owners.items():
            # One spelling per ownership: an exact row its own domain's folder
            # already covers would make the catalog's bytes depend on routine adds.
            if next((prefixes[f] for f in ordered if path.startswith(f)), None) == name:
                raise CatalogError('domain_catalog_redundant_input')
        if any(set(d.depends_on) - set(domains) for d in domains.values()):
            raise CatalogError('domain_catalog_dependency_unknown')
        suites = {}
        test_owners = {}
        for raw_name, raw in root['suites'].items():
            name = _name(raw_name)
            row = _record(raw, {'domains', 'test_modules', 'platform'})
            dependencies = _list(row['domains'], _name, nonempty=True)
            tests = _list(row['test_modules'], _path, nonempty=True)
            if set(dependencies) - set(domains):
                raise CatalogError('domain_catalog_suite_domain_unknown')
            if row['platform'] not in ('portable', 'macos', 'linux'):
                raise CatalogError('domain_catalog_platform_invalid')
            for test in tests:
                if not any(test.startswith(root + '/') for root in test_roots):
                    raise CatalogError('domain_catalog_test_root_missing')
                if not test.endswith('.py') or not test.rsplit('/', 1)[-1].startswith('test_'):
                    raise CatalogError('domain_catalog_test_module_invalid')
                if test in test_owners:
                    raise CatalogError('domain_catalog_test_partition_overlaps')
                owner = owners.get(test) or next((prefixes[f] for f in ordered if test.startswith(f)), None)
                if owner not in dependencies:
                    raise CatalogError('domain_catalog_test_owner_missing')
                test_owners[test] = name
            suites[name] = Suite(dependencies, tests, row['platform'])
        object.__setattr__(self, "schema_version", version)
        object.__setattr__(self, "prefixes", MappingProxyType(prefixes))
        object.__setattr__(self, "_ordered_prefixes", ordered)
        object.__setattr__(self, "test_roots", test_roots)
        object.__setattr__(self, "domains", MappingProxyType(domains))
        object.__setattr__(self, "suites", MappingProxyType(suites))
        object.__setattr__(self, "owners", MappingProxyType(owners))
        object.__setattr__(self, "test_owners", MappingProxyType(test_owners))
        # A dormant domain with no consuming suite could otherwise silently
        # turn a known changed source into an empty verification selection.
        consumed = set().union(*(self.dependencies(s.domains) for s in suites.values()))
        if consumed != set(domains):
            raise CatalogError('domain_catalog_domain_unqualified')
        object.__setattr__(self, "digest", _digest(self.to_data()))

    def to_data(self) -> dict:
        def domain(row: Domain) -> dict:
            data = {'inputs': list(row.inputs), 'depends_on': list(row.depends_on)}
            if self.schema_version == 2:
                data['input_prefixes'] = list(row.prefixes)
            return data
        return {'schema_version': self.schema_version, 'test_roots': list(self.test_roots),
                'domains': {name: domain(row) for name, row in sorted(self.domains.items())},
                'suites': {name: {'domains': list(row.domains), 'test_modules': list(row.test_modules),
                                  'platform': row.platform} for name, row in sorted(self.suites.items())}}

    def owner_of(self, path: str) -> str | None:
        """The exact owner, else the longest folder owner, else None (unknown)."""
        owner = self.owners.get(path)
        if owner is not None:
            return owner
        return next((self.prefixes[f] for f in self._ordered_prefixes if path.startswith(f)), None)

    def expanded(self, tracked_paths: Iterable[str]) -> 'DomainCatalog':
        """The same catalog with each folder replaced by the tracked files it owns.

        Exact entries keep their owner; a tracked file under a folder joins the
        domain of its longest folder. Untracked exact entries are kept (stale
        rows stay visible to containment checks). The result has no prefixes.
        """
        if not self.prefixes:
            return self
        added: dict[str, set[str]] = {name: set() for name in self.domains}
        for value in tracked_paths:
            if not value or value in self.owners:
                continue
            owner = self.owner_of(value)
            if owner is not None:
                added[owner].add(_path(value))
        data = self.to_data()
        for name, row in data['domains'].items():
            row['inputs'] = sorted(set(row['inputs']) | added[name])
            row['input_prefixes'] = []
        return DomainCatalog(data)

    def _require_expanded(self, domains: Iterable[str]) -> None:
        if any(self.domains[name].prefixes for name in domains):
            raise CatalogError('domain_catalog_prefixes_unexpanded')

    def dependencies(self, names: Iterable[str]) -> set[str]:
        """Input closure, including the starting domains; cycles terminate."""
        reached = set(names)
        if reached - set(self.domains):
            raise CatalogError('domain_catalog_domain_unknown')
        pending = list(reached)
        while pending:
            for dependency in self.domains[pending.pop()].depends_on:
                if dependency not in reached:
                    reached.add(dependency)
                    pending.append(dependency)
        return reached

    def impact(self, paths: Iterable[str]) -> Impact:
        """Reverse closure: no unknown or malformed input can select none."""
        changed, unknown = set(), set()
        for value in paths:
            path = _path(value)
            owner = self.owner_of(path)
            if owner is None:
                unknown.add(path)
            else:
                changed.add(owner)
        if unknown:
            return Impact(tuple(sorted(self.domains)), tuple(sorted(self.suites)), True, tuple(sorted(unknown)))
        reached = set(changed)
        while True:
            consumers = {name for name, row in self.domains.items() if reached.intersection(row.depends_on)}
            if consumers <= reached:
                break
            reached.update(consumers)
        suites = {name for name, suite in self.suites.items() if reached.intersection(suite.domains)}
        return Impact(tuple(sorted(reached)), tuple(sorted(suites)), False, ())

    def required_inputs(self, suite_name: str) -> tuple[str, ...]:
        try:
            suite = self.suites[suite_name]
        except (KeyError, TypeError) as error:
            raise CatalogError('domain_catalog_suite_unknown') from error
        domains = self.dependencies(suite.domains)
        self._require_expanded(domains)
        return tuple(sorted({path for name in domains for path in self.domains[name].inputs}))

    def assert_inventory(self, collected_modules: Iterable[str]) -> None:
        """A complete aggregate collection must equal the disjoint partition."""
        modules = [_path(path) for path in collected_modules]
        if len(modules) != len(set(modules)) or set(modules) != set(self.test_owners):
            raise CatalogError('domain_catalog_test_partition_incomplete')

    def assert_tracked_inventory(self, tracked_paths: Iterable[str]) -> None:
        """Conservative discovery guard; native aggregate collection also checks.

        A new test module under a declared test root cannot be omitted by a
        stale catalog. Explicit roots bind the existing full-suite scope;
        unrelated projects' test trees are not implicitly part of that suite.
        """
        modules = [path for path in tracked_paths
                   if any(path.startswith(root + '/') for root in self.test_roots)
                   and path.endswith('.py') and path.rsplit('/', 1)[-1].startswith('test_')]
        self.assert_inventory(modules)

    def assert_dependency_edges(self, observed_edges: Iterable[tuple[str, str]]) -> None:
        """Audit imports/runtime inputs as (consumer path, consumed path).

        An unknown endpoint or missing transitive declaration refuses the
        catalog. This audits supplied observations; callers must also inventory
        dynamic calls, data/configuration and fixtures, not just AST imports.
        """
        for consumer, consumed in observed_edges:
            left, right = self.owner_of(_path(consumer)), self.owner_of(_path(consumed))
            if left is None or right is None or right not in self.dependencies([left]):
                raise CatalogError('domain_catalog_undeclared_dependency')

    def suite_projection(self, suite_name: str) -> dict:
        """Bind this suite's policy and complete dependency graph, not siblings.

        The complete catalog still controls discovery/partition/selection and
        aggregate admission. A projection is only a native-input identity; it
        cannot authorize omissions or serve as a replacement catalog.
        """
        self.required_inputs(suite_name)  # shared unknown-suite refusal
        suite = self.suites[suite_name]
        closure = self.dependencies(suite.domains)
        return {'schema_version': 1, 'suite': suite_name,
                'test_roots': [root for root in self.test_roots
                               if any(path.startswith(root + '/') for path in suite.test_modules)],
                'declaration': {'domains': list(suite.domains),
                                'test_modules': list(suite.test_modules), 'platform': suite.platform},
                'domains': {name: {'inputs': list(self.domains[name].inputs),
                                   'depends_on': list(self.domains[name].depends_on)}
                            for name in sorted(closure)}}

    def input_identity(self, suite_name: str, read_bytes: Callable[[str], bytes]) -> dict:
        """Hash the exact input closure supplied by an owned Git/file reader.

        Missing/unreadable/non-byte inputs refuse. This is an identity, never a
        passing result, authentic native receipt, or reuse authorization.
        Tool/command/environment/platform and native integrity remain separate
        mandatory admission identities owned by the existing consumers.
        """
        rows = []
        for path in self.required_inputs(suite_name):
            try:
                content = read_bytes(path)
            except (OSError, ValueError, KeyError) as error:
                raise CatalogError('domain_catalog_input_unavailable') from error
            if not isinstance(content, bytes):
                raise CatalogError('domain_catalog_input_not_bytes')
            rows.append({'path': path, 'sha256': hashlib.sha256(content).hexdigest()})
        projection = self.suite_projection(suite_name)
        return {'schema_version': 2, 'catalog_projection': projection,
                'catalog_projection_sha256': _digest(projection), 'suite': suite_name,
                'platform': self.suites[suite_name].platform, 'inputs': rows,
                'inputs_sha256': _digest({'catalog_projection': projection, 'inputs': rows})}


def load_catalog_json(text: str) -> dict:
    """Decode committed JSON without silently overwriting duplicate authority."""
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise CatalogError('domain_catalog_duplicate_json_key')
            result[key] = value
        return result
    def constant(value):
        raise CatalogError('domain_catalog_nonfinite_json')
    try:
        data = json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except (TypeError, json.JSONDecodeError) as error:
        raise CatalogError('domain_catalog_json_invalid') from error
    DomainCatalog(data)
    return data
