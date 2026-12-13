"""Exact, filesystem-backed dependency resolution across Nightshift projects.

The registry is discovery metadata, not an ownership oracle.  Ownership comes
only from finding an exact ``id:`` in a physical spec file under a registered
project path.  This keeps admission deterministic when boards are stopped and
prevents prefix guesses from silently selecting the wrong project.
"""

from __future__ import annotations

import json
import copy
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Sequence

import yaml

if __name__ == "__main__":
    sys.dont_write_bytecode = True

import spec_id as spec_id_grammar


@dataclass(frozen=True)
class ProjectRef:
    name: str
    path: Path
    port: int | None = None
    code: str | None = None


@dataclass(frozen=True)
class SpecRecord:
    spec_id: str
    status: str
    frontmatter: Mapping[str, Any]
    spec_path: Path
    project: ProjectRef

    def public_frontmatter(self) -> dict[str, Any]:
        item = dict(self.frontmatter)
        item.update({
            "id": self.spec_id,
            "status": self.status,
            "_external_project": self.project.name,
            "_external_project_path": str(self.project.path),
            "_external_spec_path": str(self.spec_path),
            "_external_port": self.project.port,
        })
        return item


@dataclass(frozen=True)
class DependencyResolution:
    resolved: Mapping[str, SpecRecord] = field(default_factory=dict)
    errors: Mapping[str, str] = field(default_factory=dict)
    registry_error: str | None = None

    def combined_specs(self, local_specs: Mapping[str, Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
        combined: dict[str, Mapping[str, Any]] = dict(local_specs)
        for spec_id, record in self.resolved.items():
            combined[spec_id] = record.public_frontmatter()
        return combined


@dataclass(frozen=True)
class QualifiedDependencyResolution:
    """Consumer-scoped planner inputs for explicit cross-project prerequisites."""

    dependency_keys: tuple[str, ...] = ()
    statuses: Mapping[str, str] = field(default_factory=dict)
    errors: Mapping[str, str] = field(default_factory=dict)
    details: Mapping[str, str] = field(default_factory=dict)


def qualified_dependency_key(consumer_id: str, project: str, spec_id: str) -> str:
    """Return an opaque key that cannot collide across consumers or projects."""
    return f"requires_specs:{consumer_id}:{project.upper()}:{spec_id}"


def parse_requires_specs(
    frontmatter: Mapping[str, Any],
) -> tuple[tuple[tuple[str, str], ...], str | None]:
    """Parse the additive ``requires_specs`` field with one strict contract.

    Absence is compatible and means no qualified prerequisites.  A declaration
    is a list of mappings with non-empty string ``project`` and ``spec`` values;
    malformed declarations are returned as local admission errors rather than
    raising and aborting a board load.
    """
    if "requires_specs" not in frontmatter:
        return (), None
    value = frontmatter.get("requires_specs")
    if not isinstance(value, list):
        return (), "requires_specs must be a list of {project, spec} mappings"

    parsed: list[tuple[str, str]] = []
    for index, entry in enumerate(value):
        if not isinstance(entry, Mapping):
            return (), f"requires_specs[{index}] must be a {{project, spec}} mapping"
        project = entry.get("project")
        spec_id = entry.get("spec")
        if not isinstance(project, str) or not project.strip():
            return (), f"requires_specs[{index}].project must be a non-empty string"
        if not isinstance(spec_id, str) or not spec_id.strip():
            return (), f"requires_specs[{index}].spec must be a non-empty string"
        parsed.append((project.strip().upper(), spec_id.strip()))
    return tuple(parsed), None


def parse_requires_specs_text(
    frontmatter_text: str,
) -> tuple[tuple[tuple[str, str], ...], str | None]:
    """Parse ``requires_specs`` from raw frontmatter without aborting its board."""
    if not re.search(r"^\s*requires_specs\s*:", frontmatter_text, re.MULTILINE):
        return (), None
    try:
        data = yaml.safe_load(frontmatter_text) or {}
    except yaml.YAMLError as exc:
        return (), f"requires_specs frontmatter is malformed: {exc}"
    if not isinstance(data, dict):
        return (), "requires_specs frontmatter must be a mapping"
    return parse_requires_specs(data)


def _expand_path(raw_path: str) -> Path:
    home = Path.home()
    argo_home = Path(os.environ.get("ARGO_HOME", home / "Dropbox" / "Argo"))
    expanded = raw_path.replace("{{HOME}}", str(home)).replace("{{ARGO_HOME}}", str(argo_home))
    return Path(os.path.expandvars(os.path.expanduser(expanded))).resolve()


def specs_dir_for_project(project_path: Path) -> Path | None:
    """Return a registered project's standard or flat specs directory."""
    candidates = (
        project_path / ".nightshift" / "specs",
        project_path / "specs",
    )
    existing = [candidate for candidate in candidates if candidate.is_dir()]
    if len(existing) == 2 and not _has_real_specs(existing[0]) and _has_real_specs(existing[1]):
        # SPEC-416: the kit checkout (canonical/) keeps its real specs in flat
        # ``specs/`` beside a synced ``.nightshift/specs`` holding only templates.
        return existing[1].resolve()
    return existing[0].resolve() if existing else None


def _has_real_specs(directory: Path) -> bool:
    return any(not path.name.startswith("_") for path in directory.glob("*.md"))


def propose_new_id(
    specs_dir: Path,
    kind: str = "SPEC",
    *,
    registry_path: Path | None = None,
    extra_ids: Iterable[str] = (),
) -> str | None:
    """SPEC-416 R6: the next ``{kind}-{CODE}-NNN`` for ``specs_dir``'s project.

    Never returns an ID present in any registered project.  ``None`` when the
    project has no registered ``code`` (callers keep their legacy minting).
    """
    resolver = DependencyRegistryResolver(Path(specs_dir), registry_path=registry_path, cache_seconds=0)
    project = resolver.current_project()
    if project is None or not project.code:
        return None
    return spec_id_grammar.mint_id(kind, project.code, set(resolver.all_ids()) | {str(item) for item in extra_ids})


def _worktree_origin(path: Path) -> Path | None:
    """Map any linked worktree path to the same path in its primary checkout.

    Git, rather than a directory naming convention, establishes repository
    identity. Preserve nested monorepo install paths; never consult the network.
    """
    path = path.resolve()
    # Ordinary checkouts and non-Git directories need no origin probe. A linked
    # checkout has a .git file at its root (possibly above a nested install).
    # This also avoids coupling unrelated board subprocess operations to Git.
    metadata = next((parent / ".git" for parent in (path, *path.parents)
                     if (parent / ".git").exists()), None)
    if metadata is None or not metadata.is_file():
        return None
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--show-toplevel",
             "--git-common-dir", "--is-bare-repository"],
            cwd=path, capture_output=True, text=True, timeout=5,
        )
        lines = result.stdout.splitlines()
        if result.returncode or len(lines) != 3 or lines[2] != "false":
            return None
        top, common = Path(lines[0]).resolve(), Path(lines[1]).resolve()
        origin = common.parent / path.relative_to(top)
        return origin if origin != path else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _match_project(projects: Sequence[ProjectRef], specs_dir: Path) -> ProjectRef | None:
    for candidate in (specs_dir, _worktree_origin(specs_dir)):
        if candidate is None:
            continue
        for project in projects:
            if specs_dir_for_project(project.path) == candidate:
                return project
        for project in projects:
            # A kit checkout keeps flat ``specs/`` beside a nested ``.nightshift`` copy.
            if (project.path / "specs").resolve() == candidate:
                return project
    return None


def _parse_spec(path: Path, *, source_cache: dict | None = None) -> tuple[str, str, dict[str, Any]] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    if not text.startswith("---"):
        return None
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None
    try:
        frontmatter = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(frontmatter, dict) or not frontmatter.get("id"):
        return None
    spec_id = str(frontmatter["id"])
    status = str(frontmatter.get("status") or "unknown").lower()
    if source_cache is not None:
        source_cache[path.resolve()] = parts[2]
    return spec_id, status, frontmatter


def _local_owners(records: Iterable[SpecRecord], consumer_specs_dir: Path) -> list[SpecRecord]:
    """One physical-locality predicate, shared by resolution and diagnostics."""
    return [record for record in records if record.spec_path.parent == consumer_specs_dir]


def _after_error(spec_id: str, owners: Sequence[SpecRecord], registry_error: str | None) -> str:
    """The existing resolver messages, shared without another resolver refresh."""
    if owners:
        locations = ", ".join(sorted(str(item.spec_path) for item in owners))
        return f"ambiguous dependency {spec_id}: found in {locations}"
    suffix = f"; registry unavailable: {registry_error}" if registry_error else ""
    return f"unresolved dependency {spec_id}{suffix}"


def _qualified_record(projects, records, project_name: str, spec_id: str):
    """Exact existing project lookup, over an already captured structural pass."""
    normalized_project = str(project_name).strip().upper()
    normalized_spec = str(spec_id).strip()
    matches = [project for project in projects if project.name.upper() == normalized_project]
    if not matches:
        return None, f"unknown project {normalized_project}"
    if len(matches) != 1:
        return None, f"ambiguous registered project {normalized_project}"
    project = matches[0]
    matching_records = [record for record in records.get(normalized_spec, ())
                        if record.project.path == project.path]
    if len(matching_records) == 1:
        return matching_records[0], None
    if not matching_records:
        return None, f"missing spec {normalized_spec} in project {normalized_project}"
    return None, f"ambiguous spec {normalized_spec} in project {normalized_project}"


class DependencyRegistryResolver:
    """Resolve exact dependency IDs with a short structural cache."""

    def __init__(
        self,
        specs_dir: Path,
        *,
        registry_path: Path | None = None,
        cache_seconds: float = 5.0,
    ) -> None:
        self.specs_dir = Path(specs_dir).resolve()
        # Explicit selection is authoritative, including when missing. Otherwise
        # precedence is beside specs, kit nested layout, then the same paths in
        # the main checkout of this Git repository. Existing invalid files never
        # fall through to a lower-priority (possibly stale) registry.
        beside = self.specs_dir.parent / "projects-registry.json"
        nested = self.specs_dir.parent / ".nightshift" / "projects-registry.json"
        candidates = [Path(registry_path).resolve()] if registry_path is not None else [beside, nested]
        if registry_path is None and not any(path.exists() for path in candidates) and (origin := _worktree_origin(self.specs_dir)) is not None:
            candidates += [origin.parent / "projects-registry.json", origin.parent / ".nightshift" / "projects-registry.json"]
        self.registry_candidates = tuple(dict.fromkeys(path.resolve() for path in candidates))
        self.registry_path = next((path for path in self.registry_candidates if path.exists()), self.registry_candidates[0])
        self.cache_seconds = max(0.0, cache_seconds)
        self._loaded_at = 0.0
        self._records: dict[str, list[SpecRecord]] = {}
        self._registry_error: str | None = None
        self._projects: list[ProjectRef] = []
        self._current: ProjectRef | None = None
        self._reference_sources: dict[Path, str] = {}
        self._reference_targets: tuple = ()
        self._reference_registry_rows: tuple = ()

    def invalidate(self) -> None:
        self._loaded_at = 0.0

    def resolve(
        self,
        dependency_ids: Iterable[str],
        *,
        local_specs: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> DependencyResolution:
        local_specs = local_specs or {}
        self._refresh_if_stale()
        resolved: dict[str, SpecRecord] = {}
        errors: dict[str, str] = {}
        for spec_id in sorted({str(value) for value in dependency_ids if value}):
            owners = self._records.get(spec_id, [])
            # A unique local after prerequisite is independent of fleet ID reuse.
            local_owners = _local_owners(owners, self.specs_dir)
            if len(local_owners) == 1:
                owners = local_owners
            if len(owners) == 1:
                record = owners[0]
                local = local_specs.get(spec_id)
                if local is not None and record.spec_path.parent == self.specs_dir:
                    record = SpecRecord(
                        record.spec_id,
                        str(local.get("status") or record.status).lower(),
                        dict(local),
                        record.spec_path,
                        record.project,
                    )
                resolved[spec_id] = record
            elif len(owners) > 1:
                errors[spec_id] = _after_error(spec_id, owners, self._registry_error)
            else:
                errors[spec_id] = _after_error(spec_id, owners, self._registry_error)
        return DependencyResolution(resolved, errors, self._registry_error)

    def records_for(self, spec_ids: Iterable[str]) -> tuple[dict[str, tuple[SpecRecord, ...]], str | None]:
        """Return the shared fleet enumeration for proactive consumers.

        Consumers such as the frontmatter validator need to warn when an ID is
        minted, before an ``after:`` reference reaches ``resolve()``. Keeping
        this access here prevents each consumer from independently interpreting
        the registry and its standard/flat specs-directory conventions.
        """
        self._refresh_if_stale()
        requested = {str(value) for value in spec_ids if value}
        return (
            {spec_id: tuple(self._records.get(spec_id, ())) for spec_id in requested},
            self._registry_error,
        )

    def current_project(self) -> ProjectRef | None:
        """The registered project owning ``specs_dir`` (``None`` when unregistered).

        Any Git linked worktree resolves to its registered primary checkout,
        preserving the install-relative path within a monorepo.
        """
        self._refresh_if_stale()
        return self._current

    def all_ids(self) -> set[str]:
        """Every spec ID found in any registered project (and this specs dir)."""
        self._refresh_if_stale()
        return set(self._records)

    def resolve_in_project(self, project_name: str, spec_id: str) -> tuple[SpecRecord | None, str | None]:
        """Resolve one explicit cross-project prerequisite without mutating it.

        ``after:`` deliberately has no access to this method.  A qualified
        ``requires_specs`` entry owns the project selector, so duplicate IDs in
        other registered projects cannot turn a consumer's local admission into
        a fleet-wide graph failure.
        """
        self._refresh_if_stale()
        return _qualified_record(self._projects, self._records, project_name, spec_id)

    def resolve_qualified(
        self,
        consumer_id: str,
        requirements: Sequence[tuple[str, str]],
        *,
        parse_error: str | None = None,
    ) -> QualifiedDependencyResolution:
        """Resolve one consumer's qualified prerequisites without fleet ambiguity."""
        if parse_error:
            key = qualified_dependency_key(consumer_id, "MALFORMED", "requires_specs")
            return QualifiedDependencyResolution((key,), errors={key: parse_error})

        keys: list[str] = []
        statuses: dict[str, str] = {}
        errors: dict[str, str] = {}
        details: dict[str, str] = {}
        for project, spec_id in requirements:
            key = qualified_dependency_key(consumer_id, project, spec_id)
            keys.append(key)
            record, error = self.resolve_in_project(project, spec_id)
            if error:
                errors[key] = error
                continue
            assert record is not None
            statuses[key] = record.status
            details[key] = f"project {project}, spec {spec_id}, status {record.status}"
        return QualifiedDependencyResolution(tuple(keys), statuses, errors, details)

    def _refresh_if_stale(self) -> None:
        if self._loaded_at and time.monotonic() - self._loaded_at < self.cache_seconds:
            return
        records: dict[str, list[SpecRecord]] = {}
        projects, registry_error = self._load_projects()
        current = _match_project(projects, self.specs_dir)
        registered_current = current
        if current is None:
            root = self.specs_dir.parent.parent if self.specs_dir.parent.name == ".nightshift" else self.specs_dir.parent
            current = ProjectRef(root.name.upper(), root)
        scan_targets: list[tuple[ProjectRef, Path]] = [(current, self.specs_dir)]
        scan_targets.extend(
            (project, project_specs)
            for project in projects
            if project != registered_current
            and (project_specs := specs_dir_for_project(project.path)) is not None
        )

        reference_sources: dict[Path, str] = {}
        seen_paths: set[Path] = set()
        for project, project_specs in scan_targets:
            for spec_path in sorted(project_specs.glob("*.md")):
                resolved_path = spec_path.resolve()
                if resolved_path in seen_paths:
                    continue
                seen_paths.add(resolved_path)
                parsed = _parse_spec(spec_path, source_cache=reference_sources)
                if parsed is None:
                    continue
                spec_id, status, frontmatter = parsed
                record = SpecRecord(spec_id, status, frontmatter, resolved_path, project)
                records.setdefault(spec_id, []).append(record)

        self._reference_sources = reference_sources
        self._reference_targets = tuple((project, directory.resolve()) for project, directory in scan_targets)
        self._records = records
        self._registry_error = registry_error
        self._projects = projects
        self._current = registered_current
        self._loaded_at = time.monotonic()

    def _load_projects(self) -> tuple[list[ProjectRef], str | None]:
        self._reference_registry_rows = ()
        if not self.registry_path.is_file():
            return [], "projects-registry.json missing"
        try:
            payload = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return [], str(exc)
        rows = payload.get("projects") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return [], "projects must be a list"
        projects: list[ProjectRef] = []
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get("path"), str)
                    or not row["path"].strip()
                    or ("name" in row and (not isinstance(row["name"], str) or not row["name"].strip()))):
                return [], "projects entries must have a path and a non-empty name when supplied"
            port = row.get("port")
            code = row.get("code")
            try:
                project_path = _expand_path(row["path"])
            except (OSError, ValueError, RuntimeError) as exc:
                return [], f"invalid project path: {exc}"
            projects.append(ProjectRef(
                str(row.get("name") or Path(row["path"]).name).upper(),
                project_path,
                port if isinstance(port, int) else None,
                code if isinstance(code, str) and code else None,
            ))
        self._reference_registry_rows = tuple(dict(row) for row in rows)
        return projects, None


START_EDIT_ROUTE = "To start anyway, edit or remove requires_specs in a committed spec change."


def start_gate(specs_dir: Path, frontmatter: Mapping[str, Any], *, registry_path: Path | None = None) -> dict[str, Any]:
    """Read-only start admission; only exact, uniquely resolved Done targets pass.

    Empty declarations require no registry. Reasons retain declaration order and
    belong only to this consumer. There is deliberately no dependency override.
    """
    consumer = str(frontmatter.get("id") or "<unknown consumer>")
    requirements, malformed = parse_requires_specs(frontmatter)
    reasons: list[dict[str, Any]] = []

    def refuse(code: str, project: str, spec: str, status: str | None, detail: str) -> None:
        reasons.append({"code": code, "project": project, "spec": spec, "status": status,
                        "message": f"{code}: consumer {consumer}, project {project}, spec {spec}: {detail}. {START_EDIT_ROUTE}"})

    if malformed:
        refuse("requires_specs_malformed", "<malformed>", "<malformed>", None, malformed)
        return {"ok": False, "reasons": reasons}
    if not requirements:
        return {"ok": True, "reasons": []}
    resolver = DependencyRegistryResolver(specs_dir, registry_path=registry_path)
    _, registry_error = resolver.records_for(())
    for project, spec in requirements:
        if registry_error:
            if not resolver.registry_path.exists():
                refuse("cross_project_registry_missing", project, spec, None,
                       "registry missing; tried " + ", ".join(str(path) for path in resolver.registry_candidates))
            else:
                refuse("cross_project_registry_invalid", project, spec, None,
                       f"invalid registry {resolver.registry_path}: {registry_error}")
            continue
        record, error = resolver.resolve_in_project(project, spec)
        if error:
            code = ("cross_project_ambiguous" if error.startswith("ambiguous") else
                    "cross_project_unknown_project" if error.startswith("unknown project") else
                    "cross_project_missing_spec")
            refuse(code, project, spec, None, error)
        elif record is not None and record.status != "done":
            refuse("cross_project_prerequisite_not_done", project, spec, record.status,
                   f"observed status {record.status}; done is required")
    return {"ok": not reasons, "reasons": reasons, "registry_path": str(resolver.registry_path),
            "registry_paths_tried": [str(path) for path in resolver.registry_candidates]}



REFERENCE_SIGNALS = ('same_project', 'same_repository', 'code_family',
                     'body_mention', 'code_owner', 'prefix_match', 'legacy_listed')


class _ReferenceSnapshot:
    """One ordinary structural refresh, then no refresh or second spec walk.

    The resolver's inherited linked-worktree origin probe remains its authority;
    ranking never launches Git. A supplied resolver is never replaced/reconfigured.
    """
    def __init__(self, resolver):
        resolver._refresh_if_stale()
        self.records = MappingProxyType({key: tuple(SpecRecord(r.spec_id, r.status,
                        MappingProxyType(copy.deepcopy(dict(r.frontmatter))), r.spec_path, r.project) for r in records)
                        for key, records in resolver._records.items()})
        self.projects = tuple(resolver._projects)
        self.error = resolver._registry_error
        self.sources = MappingProxyType(dict(resolver._reference_sources))
        self.targets = tuple(resolver._reference_targets)
        self.rows = tuple(copy.deepcopy(resolver._reference_registry_rows))
        self.repositories = {}
        self.legacy = {}

    def project(self, directory):
        return next((project for project, target in self.targets if target == directory), None)

    def repository(self, project_path):
        path = Path(project_path).resolve()
        if path not in self.repositories:
            # Deliberately not _worktree_origin: this is an advisory toplevel
            # signal, not a substitute for Git-backed resolver ownership.
            try:
                self.repositories[path] = next((parent for parent in (path, *path.parents)
                    if (parent / '.git').exists()), None)
            except OSError:
                self.repositories[path] = None
        return self.repositories[path]

    def prefixes(self, project):
        prefixes = []
        for row in self.rows:
            if str(row.get('name') or Path(str(row.get('path', ''))).name).upper() != project.name.upper():
                continue
            try:
                if _expand_path(str(row['path'])) != project.path:
                    continue
            except (KeyError, OSError, ValueError, RuntimeError):
                continue
            values = row.get('spec_prefixes', [])
            if isinstance(values, list):
                prefixes.extend(value for value in values if isinstance(value, str) and value)
        return tuple(prefixes)

    def legacy_ids(self, project):
        key = (project.name, project.path, project.code)
        if key not in self.legacy:
            ids = set()
            if spec_id_grammar.code_shape_error(project.code) is None:
                directory = next((target for item, target in self.targets if item == project), None)
                if directory is not None:
                    path = directory.parent / 'spec-id-legacy' / f'{project.code}.json'
                    try:
                        data = json.loads(path.read_text(encoding='utf-8'))
                        values = data.get('ids')
                        if data.get('project_code', project.code) == project.code and isinstance(values, list):
                            ids = {value for value in values if isinstance(value, str)}
                    except (OSError, ValueError, TypeError, AttributeError):
                        pass
            self.legacy[key] = ids
        return self.legacy[key]


def _reference_specs(snapshot, directory, supplied):
    if supplied is None:
        for key in sorted(snapshot.records):
            for record in sorted(_local_owners(snapshot.records[key], directory), key=lambda r: str(r.spec_path)):
                yield record.frontmatter, snapshot.sources.get(record.spec_path, ''), record.status
        return
    if isinstance(supplied, Mapping):
        supplied = [supplied] if 'id' in supplied or 'frontmatter' in supplied else supplied.values()
    for item in supplied:
        if isinstance(item, SpecRecord):
            matching = [r for r in snapshot.records.get(item.spec_id, ()) if
                        r.spec_path == item.spec_path and r.status == item.status and r.frontmatter == item.frontmatter]
            body = snapshot.sources.get(item.spec_path, '') if matching else ''
            yield copy.deepcopy(dict(item.frontmatter)), body, item.status
        elif isinstance(item, Mapping):
            frontmatter = item.get('frontmatter', item)
            if not isinstance(frontmatter, Mapping):
                raise TypeError('supplied spec frontmatter must be a mapping')
            fm = copy.deepcopy(dict(frontmatter))
            body = next((item[key] for key in ('_body', 'body', 'body_md')
                         if isinstance(item.get(key), str)), '')
            yield fm, body, fm.get('status', 'unknown')
        else:
            raise TypeError('supplied specs must contain frontmatter mappings or SpecRecord values')


def _rank_reference_candidates(snapshot, directory, raw, body, records):
    consumer = snapshot.project(directory)
    consumer_code = consumer.code if consumer else None
    consumer_repository = snapshot.repository(consumer.path if consumer else directory)
    projects = [{'name': p.name, 'path': str(p.path), 'code': p.code} for p in snapshot.projects]
    code_owner = spec_id_grammar.project_for_spec_id(raw, projects)
    relevant_lines = [line for line in body.splitlines() if raw in line]
    rows = []
    for record in records:
        project = record.project
        stem = record.spec_path.stem
        slug = (stem[len(record.spec_id):] if stem.casefold().startswith(record.spec_id.casefold()) else stem).strip('-_')
        tokens = {word.casefold() for word in re.findall(r'[^\W_]+', slug) if len(word) >= 4}
        mentioned = any(tokens.intersection(word.casefold() for word in re.findall(r'[^\W_]+', line))
                        for line in relevant_lines)
        repository = snapshot.repository(project.path)
        same_family = bool(consumer_code and project.code and
                           consumer_code.split('-')[0] == project.code.split('-')[0])
        signals = dict(zip(REFERENCE_SIGNALS, (
            bool(_local_owners((record,), directory)),
            consumer_repository is not None and repository == consumer_repository,
            same_family, mentioned,
            code_owner is not None and code_owner['path'] == str(project.path) and code_owner['name'] == project.name,
            max((len(prefix) for prefix in snapshot.prefixes(project) if raw.startswith(prefix)), default=0),
            record.spec_id in snapshot.legacy_ids(project),
        )))
        # The seventh signal remains visible but NEVER participates in order.
        score = tuple(signals[name] for name in REFERENCE_SIGNALS[:-1])
        rows.append({'project': project.name, 'spec': record.spec_id, 'status': record.status,
                     'spec_path': str(record.spec_path), 'signals': signals,
                     'signal_tuple': list(score), 'recommended': False})
    rows.sort(key=lambda row: (*(-int(v) for v in row['signal_tuple']), row['project'], row['spec'], row['spec_path']))
    for index, row in enumerate(rows):
        row['rank'] = index + 1
        row['recommended'] = all(tuple(row['signal_tuple']) > tuple(other['signal_tuple'])
                                 for other in rows if other is not row)
    return rows


def _reference_findings(snapshot, directory, supplied=None):
    from lifecycle import NON_ADMISSION_STATUSES
    findings = []
    for fm, body, status in _reference_specs(snapshot, directory, supplied):
        dependent_id = str(fm.get('id') or '')
        terminal = isinstance(status, str) and status in NON_ADMISSION_STATUSES
        after = fm.get('after', [])
        after = after if isinstance(after, list) else []
        def finding(kind, field, index, raw, detail, records=(), duplicates=False):
            candidates = _rank_reference_candidates(snapshot, directory, raw, body, records) if isinstance(raw, str) else []
            recommended = next((item for item in candidates if item['recommended']), None)
            if kind == 'malformed' and duplicates:
                fix = {'kind': 'delete_duplicate'}
            elif recommended is None:
                fix = {'kind': 'remove'}
            elif kind == 'unresolved' and recommended['signals']['same_project']:
                fix = {'kind': 'replace_local', 'from': raw, 'to': recommended['spec']}
            else:
                fix = {'kind': 'qualify', 'remove_after': [raw],
                       'add_requires_specs': [{'project': recommended['project'], 'spec': recommended['spec']}]}
            row = {'kind': kind, 'dependent_id': dependent_id, 'dependent_status': status,
                   'field': field, 'index': index, 'raw': copy.deepcopy(raw), 'detail': detail,
                   'terminal': terminal, 'candidates': candidates, 'suggested_fix': fix}
            if kind == 'malformed':
                row['duplicates_after'] = duplicates
            findings.append(row)
        for index, raw in enumerate(after):
            if not isinstance(raw, str) or not raw:
                continue  # after's field grammar remains the validator's authority
            owners = snapshot.records.get(raw, ())
            if _local_owners(owners, directory):
                continue  # local duplicate-ID validation remains unchanged
            if len(owners) > 1:
                finding('ambiguous', 'after', index, raw, _after_error(raw, owners, snapshot.error), owners)
            elif not owners:
                near = [record for key in sorted(snapshot.records) if key.startswith(raw + '-')
                        for record in snapshot.records[key]]
                finding('unresolved', 'after', index, raw, _after_error(raw, (), snapshot.error), near)
            elif not terminal:
                finding('unqualified_cross_project', 'after', index, raw,
                        f'cross-project dependency {raw} requires an explicit project', owners)
        requirements, error = parse_requires_specs(fm)
        if error:
            raw = fm.get('requires_specs')
            index = re.match(r'requires_specs\[(\d+)\]', error)
            duplicates = isinstance(raw, list) and bool(raw) and all(isinstance(item, str) and item in after for item in raw)
            finding('malformed', 'requires_specs', int(index[1]) if index else None, raw, error, duplicates=duplicates)
        else:
            for index, (project, spec) in enumerate(requirements):
                _, error = _qualified_record(snapshot.projects, snapshot.records, project, spec)
                if error:
                    finding('unresolved_qualified', 'requires_specs', index,
                            fm['requires_specs'][index], error)
    return findings


def reference_findings(consumer_specs_dir, specs=None, *, resolver=None, registry_path=None):
    """Return advisory diagnostics, never apply a fix or make an admission decision.

    Supplied corpus (including an empty corpus) is authoritative for dependents;
    `_body`/`body`/`body_md` or a frontmatter/body wrapper supplies staged body text.
    Ownership is exclusively the resolver's one captured structural enumeration.
    """
    directory = Path(consumer_specs_dir).resolve()
    if resolver is None:
        resolver = DependencyRegistryResolver(directory, registry_path=registry_path)
    return _reference_findings(_ReferenceSnapshot(resolver), directory, specs)


def fleet_reference_findings(resolver):
    """One existing scan for every registered project, even with cache_seconds=0."""
    snapshot = _ReferenceSnapshot(resolver)
    findings = []
    seen = set()
    for project, directory in sorted(snapshot.targets, key=lambda item: (item[0].name, str(item[1]))):
        if project not in snapshot.projects or directory in seen:
            continue
        seen.add(directory)
        findings.extend(_reference_findings(snapshot, directory))
    return findings


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Read-only cross-project start prerequisites")
    sub = parser.add_subparsers(dest="command", required=True)
    gate = sub.add_parser("start-gate", help="check prerequisites before any start mutation")
    gate.add_argument("--specs-dir", type=Path, required=True)
    gate.add_argument("spec_id")
    gate.add_argument("--registry", type=Path)
    gate.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    records = [parsed for path in sorted(args.specs_dir.glob("*.md"))
               if not path.name.startswith("_") and (parsed := _parse_spec(path)) is not None
               and parsed[0] == args.spec_id]
    if len(records) != 1:
        result = {"ok": False, "reasons": [{"code": "consumer_spec_missing" if not records else "consumer_spec_ambiguous",
                  "project": "<consumer>", "spec": args.spec_id, "status": None,
                  "message": f"consumer {args.spec_id} must resolve to exactly one spec in {args.specs_dir}. {START_EDIT_ROUTE}"}]}
    else:
        result = start_gate(args.specs_dir, records[0][2], registry_path=args.registry)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print("\n".join(reason["message"] for reason in result["reasons"]) or f"{args.spec_id}: start prerequisites satisfied")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
