"""Canonical completion/source qualification authority, independent of release execution.

The coordinator retains its CLI and compatibility exports; lifecycle callers use
this sole policy implementation. Native execution and deployment remain outside.
"""
from __future__ import annotations
import copy
import hashlib
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterable, MutableMapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
import config_migrations
import release
import release_handoff


def _release_entrypoint() -> Path:
    return Path(__file__).resolve().parents[1] / "release_coordinator.py"


def _policy_source_digest(canonical: Path) -> str:
    """The qualified source must contain the policy actually executing here."""
    source = Path(canonical) / "nightshift_verification/completion_policy.py"
    if source.is_symlink() or source.parent.is_symlink():
        raise ValueError("qualification policy source identity changed")
    actual = Path(__file__).read_bytes()
    if not source.is_file() or source.read_bytes() != actual:
        raise ValueError("qualification policy source identity changed")
    return hashlib.sha256(actual).hexdigest()


CANONICAL_SUITE_DURATION_GLOB = "canonical-suite-duration-*.json"

SUITE_REUSE_MAX_AGE_S = 24 * 3600

RELEASE_MECHANICAL_PATHS = (
    "config.yaml",  # kit version source
    "config-reference.yaml",
    "LOOP.md",
    "Skills/nightshift/SKILL.md",
    "CHANGELOG.md",
    "release-manifest.json",
    "release-handoffs/**",
    "tests/fixtures/spec-229-006/**",
    "spec-id-legacy/**",  # legacy spec-id lists the cut re-freezes
)

RELEASE_VERSION_LINE_PATHS = (
    "config.yaml",
    "config-reference.yaml",
    "LOOP.md",
    "Skills/nightshift/SKILL.md",
)

RELEASE_MECHANICAL_TESTS = (
    "tests/test_release.py",
    "tests/test_release_handoff.py",
    "tests/test_spec_229_006_live_e2e.py",
    "tests/test_spec_417_005_slim_skill.py",
    "tests/test_spec_id_validation.py",
    "tests/test_spec_id_docs.py",
    "tests/test_managed_payload_provenance.py",
    "tests/test_managed_payload_acceptance.py",
)

def _run(
    command: list[str],
    *,
    cwd: Path,
    check: bool = False,
    timeout: int | None = None,
    binary: bool = False,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        command,
        cwd=cwd,
        text=not binary,
        capture_output=True,
        check=check,
        timeout=timeout,
    )

def _repair_environment_digest() -> str:
    """Bind the caller environment, excluding control-only invocation metadata."""
    excluded = {"NIGHTSHIFT_ESCALATION_SIGNOFF", "NIGHTSHIFT_ACTIVE_SPEC",
                "NIGHTSHIFT_COORDINATOR_SESSION", "NIGHTSHIFT_RUN_ID", "PYTEST_CURRENT_TEST"}
    return hashlib.sha256(json.dumps({key: value for key, value in os.environ.items()
                                     if key not in excluded}, sort_keys=True).encode()).hexdigest()

def _native_selection_run_digest(binding: dict) -> str | None:
    """One capture identity, shared by controller, workers and retained reader."""
    if not isinstance(binding, dict):
        return None
    run = binding.get("repair_selection_run_id")
    command = binding.get("command")
    context = binding.get("repair_execution_context")
    if (type(run) is not str or re.fullmatch(r"[a-f0-9]{32}", run) is None
            or not isinstance(command, list) or not command
            or any(type(arg) is not str for arg in command)
            or (context is not None and not isinstance(context, dict))):
        return None
    try:
        data = {"run": run, "command": command, "context": context}
        return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    except (TypeError, ValueError):
        return None

def _native_worker_selection_errors(binding: dict, collections: dict, workers: list) -> list[str]:
    """Fail closed on missing or incoherent worker selection custody."""
    digest = _native_selection_run_digest(binding)
    if (digest is None or not isinstance(collections, dict) or type(workers) is not list
            or any(type(worker) is not str for worker in workers)
            or len(workers) != len(set(workers))):
        return ["worker_selection_identity_invalid"]
    receipts = binding.get("repair_worker_selection", {})
    deselected = binding.get("repair_deselected", 0)
    if type(deselected) is not int or deselected != 0:
        return ["controller_deselected"]
    if not isinstance(receipts, dict) or set(receipts) != set(workers):
        return ["worker_selection_set_mismatch"]
    if workers and set(collections) != set(workers):
        return ["worker_collection_set_mismatch"]
    errors = []
    fields = {"schema_version", "worker", "run_sha256", "collection_sha256", "collection_count", "deselected", "complete"}
    for worker in workers:
        receipt, ids = receipts[worker], collections.get(worker)
        if (not isinstance(receipt, dict) or set(receipt) != fields
                or type(receipt.get("schema_version")) is not int or receipt.get("schema_version") != 1
                or receipt.get("worker") != worker or receipt.get("run_sha256") != digest
                or receipt.get("complete") is not True or type(ids) is not list
                or any(type(nodeid) is not str for nodeid in ids)
                or len(ids) != len(set(ids))
                or type(receipt.get("collection_count")) is not int
                or receipt.get("collection_count") != len(ids)
                or receipt.get("collection_sha256") != hashlib.sha256(json.dumps(ids, separators=(",", ":")).encode()).hexdigest()
                or type(receipt.get("deselected")) is not int or receipt.get("deselected") < 0):
            errors.append("worker_selection_invalid:" + worker)
        elif receipt["deselected"]:
            errors.append("worker_deselected:" + worker)
    return errors

RELEASE_PREPARATION_FORMAL = (
    "tests/test_formal_audit_trace_mutations.py",
    "tests/test_formal_current_trace_capture.py",
)

RELEASE_PREPARATION_SENTINELS = (
    "tests/test_board_search_benchmark.py::test_production_guard_has_no_functional_window_override_and_caps_arm",
    "tests/test_board_search_benchmark.py::test_execution_phase_collection_orders_reuses_and_retains_first_abort",
)

def _canonical_tree_state(canonical: Path) -> tuple[str | None, bool]:
    """Return (HEAD commit, tree clean) for canonical/ and its nested formal suite.

    Clean means ``git status --porcelain`` is empty for canonical/ (tracked
    changes and untracked, non-ignored files); outside a git work tree the
    commit is ``None`` and the tree is never clean.
    """
    head = _run(["git", "rev-parse", "HEAD"], cwd=canonical)
    if head.returncode:
        return None, False
    status = _run(["git", "status", "--porcelain", "--", "."], cwd=canonical)
    try:
        _formal_source_binding(canonical)
    except (OSError, ValueError, KeyError, TypeError):
        return head.stdout.strip(), False
    return head.stdout.strip(), status.returncode == 0 and not status.stdout.strip()

def _mechanical_path(path: str) -> bool:
    return any(
        path.startswith(rule[:-2]) if rule.endswith("/**") else path == rule
        for rule in RELEASE_MECHANICAL_PATHS
    )

def _newest_suite_record(canonical: Path) -> tuple[str, dict] | None:
    directory = _owned_qualification_path(canonical / "reports" / "_wip",canonical)
    if not directory.is_dir():
        return None
    for path in sorted(directory.glob(CANONICAL_SUITE_DURATION_GLOB), reverse=True):
        _owned_qualification_path(path,canonical)
        try:
            record = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(record, dict):
            return path.name, record
    return None

_PYTEST_CONFIG_NAMES = ('pytest.toml', '.pytest.toml', 'pytest.ini', '.pytest.ini',
                        'pyproject.toml', 'tox.ini', 'setup.cfg')

_PYTEST_DISCOVERY_NAMES = ('conftest.py', *_PYTEST_CONFIG_NAMES)

_NATIVE_TEST_ARGUMENT_DIRS = ('canonical/tests', 'formal/nightshift/tests')

def _native_discovery_files():
    """Bound each selected test directory and every in-project ancestor once."""
    directories = {Path('.')}
    for argument in _NATIVE_TEST_ARGUMENT_DIRS:
        directory = Path(argument)
        directories.update((directory, *directory.parents))
    return ('.gitignore', *(str(directory/name) for directory in sorted(directories)
                            for name in _PYTEST_DISCOVERY_NAMES))

_NATIVE_DISCOVERY_FILES = _native_discovery_files()

_EXTERNAL_NATIVE_PATHS = ('formal', ':(top,glob)*.py', *_NATIVE_DISCOVERY_FILES)

def _formal_git_tree(canonical: Path, revision: str = "HEAD") -> dict:
    """Portable native inputs outside canonical, including ancestor discovery.

    Root Python modules are direct leaves, never a recursive '*.py' pathspec.
    Missing ancestor config/conftest identities are explicit at every revision.
    """
    canonical = Path(canonical).resolve()
    root = canonical.parent
    result = _run(["git", "ls-tree", "-r", "-z", revision, "--", "formal", *_NATIVE_DISCOVERY_FILES], cwd=root, binary=True)
    if result.returncode:
        # Existing non-Git release fixtures/exports have no nested formal tree.
        # They still cannot establish qualification, which requires a Git HEAD.
        if not (root / "formal").exists() and not (root / "formal").is_symlink() and _run(
                ["git", "rev-parse", "--is-inside-work-tree"], cwd=root).returncode:
            return {}
        raise ValueError("nested formal source history unavailable")
    files = {}
    root_entries = _run(["git", "ls-tree", "-z", revision], cwd=root, binary=True)
    if root_entries.returncode:
        raise ValueError("native root source history unavailable")
    roots = []
    for row in root_entries.stdout.split(b"\0"):
        if row:
            _, name = row.decode().split("\t", 1)
            if name.endswith('.py'):
                roots.append(row)
    for row in [*result.stdout.split(b"\0"), *roots]:
        if row:
            metadata, name = row.decode().split("\t", 1)
            mode, kind, oid = metadata.split()
            if (not (name.startswith("formal/") or name in _NATIVE_DISCOVERY_FILES or ('/' not in name and name.endswith('.py')))
                    or mode not in {"100644", "100755"} or kind != "blob"):
                raise ValueError("native external sources must be regular tracked files")
            files[name] = {"mode": mode, "oid": oid}
    for name in _NATIVE_DISCOVERY_FILES:
        files.setdefault(name, {"mode": "missing", "oid": None})
    return files

def _formal_source_binding(canonical: Path) -> dict:
    """Close HEAD, index, actual bytes/modes and nonignored discovery inputs.

    No checkout/common-dir paths enter the identity: unchanged linked checkouts
    can reuse the same native FULL. Git metadata is batched, never per-file.
    """
    canonical = Path(canonical).resolve()
    root = canonical.parent
    expected = _formal_git_tree(canonical)
    if (root / "formal").is_symlink():
        raise ValueError("symlinked nested formal source directory")
    index = _run(["git", "ls-files", "--stage", "-v", "-z", "--", *_EXTERNAL_NATIVE_PATHS], cwd=root, binary=True)
    scan = ["git", "-c", "core.untrackedCache=false", "-c", "core.fsmonitor=false"]
    status = _run([*scan, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", *_EXTERNAL_NATIVE_PATHS], cwd=root, binary=True)
    ignored = _run([*scan, "ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--", *_EXTERNAL_NATIVE_PATHS, "canonical/tests", ":(top,glob)canonical/*.py"], cwd=root, binary=True)
    if index.returncode or status.returncode or ignored.returncode:
        if not expected and not (root / "formal").exists() and _run(
                ["git", "rev-parse", "--is-inside-work-tree"], cwd=root).returncode:
            return {}  # Non-Git legacy source fixtures retain their old policy.
        raise ValueError("nested formal source state unavailable")
    indexed = {}
    for row in index.stdout.split(b"\0"):
        if row:
            flag, rest = row[:2], row[2:]
            if flag != b"H ":
                raise ValueError("nested formal source index flags must be ordinary")
            metadata, name = rest.decode().split("\t", 1)
            mode, oid, stage = metadata.split()
            if stage != "0" or mode not in {"100644", "100755"}:
                raise ValueError("nested formal source index is unmerged or nonregular")
            indexed[name] = {"mode": mode, "oid": oid}
    tracked = {name: identity for name, identity in expected.items() if identity['mode'] != 'missing'}
    if status.stdout or indexed != tracked:
        raise ValueError("nested formal sources require clean committed HEAD and index")
    directories = {root / "formal"} if any(name.startswith('formal/') for name in tracked) else set()
    for name in tracked:
        directories.update((root / name).parents)
    for directory in directories:
        if directory == root or not directory.is_relative_to(root):
            continue
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("nested formal source directory missing or symlinked")
    if any(directory.is_symlink() for directory in (root / "formal/nightshift", root / "formal/nightshift/tests", canonical / "tests")):
        raise ValueError("symlinked suite discovery directory")
    # The validator recursively discovers both test_*.py and *_test.py.
    # Reject every ignored Python source, including imported helpers, rather
    # than allowing Git ignore rules to hide a consumed module or test name.
    # The ordinary canonical pytest suite also discovers ignored Python files:
    # close its test/helper namespace in this same batched inventory.
    # Git's recursive inventory does not follow ignored directory symlinks.
    for raw in ignored.stdout.split(b"\0"):
        if raw:
            name = raw.decode()
            if (not name.startswith(("formal/", "canonical/tests/")) or name.endswith(".py")
                    or name in _NATIVE_DISCOVERY_FILES or (root / name).is_symlink()):
                raise ValueError("ignored suite Python source or symlink is unbound")
    bound = {}
    for name, identity in expected.items():
        if identity['mode'] == 'missing':
            bound[name] = {**identity, 'sha256': None}
            continue
        path = root / name
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode) or ("100755" if mode & 0o111 else "100644") != identity["mode"]:
            raise ValueError("nested formal source type or mode changed")
        body = path.read_bytes()
        algorithm = {40: "sha1", 64: "sha256"}.get(len(identity["oid"]))
        if algorithm is None or hashlib.new(algorithm, b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest() != identity["oid"]:
            raise ValueError("nested formal source bytes differ from committed source")
        bound[name] = {**identity, "sha256": hashlib.sha256(body).hexdigest()}
    return bound

QUALIFICATION_REFUSAL = "NS-RELEASE-QUALIFICATION"

QUALIFICATION_COMMAND = "python3 canonical/release_coordinator.py --qualify"

def _qualification_refuse(reason: str) -> None:
    if str(reason).startswith(QUALIFICATION_REFUSAL + ":"):
        raise ValueError(reason)
    raise ValueError(f"{QUALIFICATION_REFUSAL}: {reason}; recovery: {QUALIFICATION_COMMAND}")

def canonical_source_for_spec(spec_path: Path) -> Path | None:
    """Identify source by repository layout, never by an installed helper's cwd.

    A canonical-looking source must validate or refuse; malformed identity cannot
    turn a guarded implementation into an ordinary installed application.
    """
    spec_path = Path(spec_path).absolute()
    lexical_canonical = spec_path.parent.parent
    # Inspect lexical source boundaries BEFORE Git can follow a directory link
    # into a different ordinary repository. No linked directory downgrades scope.
    if lexical_canonical.name == 'canonical' and spec_path.parent.name == 'specs':
        for component in (spec_path,*spec_path.parents):
            if component.is_symlink():
                _qualification_refuse('symlinked canonical source identity')
    existing = spec_path.parent
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    root = _run(["git", "rev-parse", "--show-toplevel"], cwd=existing)
    if root.returncode:
        return None
    canonical = Path(root.stdout.strip()) / "canonical"
    if spec_path.parent != canonical / "specs":
        return None
    current_marker = any((canonical / name).exists() for name in ("release-manifest.json", "release_coordinator.py")) or (canonical.parent / "nightshift-sync.py").exists()
    tracked_marker = _run(["git", "cat-file", "-e", "HEAD:canonical/release-manifest.json"], cwd=canonical.parent).returncode == 0
    if not current_marker and not tracked_marker:
        return None
    if canonical.is_symlink() or spec_path.parent.is_symlink() or spec_path.is_symlink():
        _qualification_refuse("symlinked canonical source identity")
    if not (canonical / "release-manifest.json").exists():
        _qualification_refuse("canonical source manifest missing")
    try:
        manifest = json.loads((canonical / "release-manifest.json").read_text())
        managed = {entry["path"] for entry in manifest["files"]}
        if not {"release_coordinator.py", "status_transition.py", "hooks/commit-msg"} <= managed:
            raise ValueError("canonical managed source identity incomplete")
        if not (canonical.parent / "nightshift-sync.py").is_file():
            raise ValueError("canonical sync source missing")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        _qualification_refuse(f"canonical source identity unavailable: {exc}")
    return canonical

def _qualification_frontmatter(data: bytes) -> dict:
    import yaml
    try:
        if not data.startswith(b"---\n"):
            raise ValueError("missing frontmatter")
        from spec_frontmatter import _split_frontmatter
        header, _, _ = _split_frontmatter(data.decode())
        value = yaml.load(header, Loader=config_migrations.DuplicateKeyLoader)
        if not isinstance(value, dict):
            raise ValueError("frontmatter is not a mapping")
        if "release_handoff" in value and not isinstance(value["release_handoff"], dict):
            raise ValueError("release_handoff is not a mapping")
        return value
    except (yaml.YAMLError, IndexError, UnicodeError) as exc:
        raise ValueError("malformed canonical spec: " + str(exc)) from exc

def _qualification_required(canonical: Path, relative: str, candidate: bytes) -> bool:
    sources = [candidate]
    prefix = _run(["git", "rev-parse", "--show-prefix"], cwd=canonical).stdout.strip()
    original = _run(["git", "show", "HEAD:" + prefix + relative], cwd=canonical, binary=True)
    if original.returncode == 0:
        sources.append(original.stdout)
    declarations = [_qualification_frontmatter(data).get("release_handoff") for data in sources]
    if any(isinstance(item, dict) and item.get("impact") == "required" for item in declarations):
        return True
    if all(isinstance(item, dict) and item.get("impact") == "exempt"
           and isinstance(item.get("reason"), str) and item["reason"].strip() for item in declarations):
        return False
    _qualification_refuse("canonical release classification missing or invalid; declare required or a valid explicit exemption before completion")

def _qualification_binding(canonical: Path, manifest: dict) -> dict:
    """Inputs not safely represented by the version-only mechanical policy."""
    paths = (*RELEASE_PREPARATION_FORMAL, "tests/test_board_search_benchmark.py",
             "tests/search_reference.py", "board.py")
    return {"sync_sha256": hashlib.sha256((canonical.parent / "nightshift-sync.py").read_bytes()).hexdigest(),
            "suite": manifest["canonical_suite"],
            "formal_sources": _formal_source_binding(canonical),
            "preparation_sources": {name: hashlib.sha256((canonical / name).read_bytes()).hexdigest()
                                    for name in paths}}

def _gate_module(canonical: Path):
    """A private validator instance: cached calls never patch board/global modules."""
    return release._load_module_from(canonical / "validate_specs.py", "_qualification_floor_" + uuid.uuid4().hex)

def _gate_path_identity(path: Path) -> dict | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(mode):
        raise ValueError("qualification input symlink is not a closed readset: " + str(path))
    if stat.S_ISDIR(mode):
        return {"kind": "directory"}
    if not stat.S_ISREG(mode):
        raise ValueError("qualification input is not regular: " + str(path))
    return {"kind": "file", "mode": stat.S_IMODE(mode),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

def _gate_document_references(canonical: Path, document: Path) -> tuple[set[str], list[str]]:
    """Paths followed by the ORIGINAL validators, preserving spaces exactly."""
    import lifecycle
    from validate_specs import (parse_frontmatter_and_body, _live_execution_items,
                                _BRIEF_FIELD, _EVIDENCE_REFERENCE)
    text = document.read_text(encoding="utf-8", errors="replace")
    tokens, objects = [], []
    if document.parent == canonical / "specs":
        fm, body, _, _ = parse_frontmatter_and_body(text)
        # Bind prospective LE evidence without treating its checkbox as proof.
        prospective = re.sub(r"(?m)^(- )\[ \]( \*\*LE\d+:)", r"\1[x]\2", text)
        _, _, live = _live_execution_items(prospective.splitlines())
        tokens += list(live.values())
        if isinstance(fm, dict):
            declaration = fm.get("real_use_evidence")
            if isinstance(declaration, dict) and isinstance(declaration.get("deferred"), list):
                for row in declaration["deferred"]:
                    if isinstance(row, dict): tokens += [row.get("descriptor"), row.get("lineage_record")]
            tokens.append(fm.get("blocker_evidence"))
        try:
            rationale = lifecycle.parse_state_rationale(body or "")
        except lifecycle.StateRationaleError:
            rationale = None
        if isinstance(rationale, dict) and isinstance(rationale.get("evidence"), list):
            tokens += [row.get("path") for row in rationale["evidence"]
                       if isinstance(row, dict) and row.get("kind") == "file" and not row.get("project")]
            for row in rationale["evidence"]:
                if (isinstance(row, dict) and row.get("kind") == "git" and not row.get("project")
                        and re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", str(row.get("commit", "")))
                        and lifecycle.is_safe_relative_posix_path(row.get("path"))):
                    objects += [row["commit"] + "^{commit}", row["commit"] + ":" + row["path"]]

        for name, value in _BRIEF_FIELD.findall(body or ""):
            if name.strip() == "Evidence":
                tokens += [a or b for a, b in _EVIDENCE_REFERENCE.findall(value)]
    elif document.suffix == ".json":
        try:
            value = json.loads(text)
        except ValueError:
            value = None
        if isinstance(value, dict):
            sources = value.get("sources")
            if isinstance(sources, dict): tokens += list(sources)
            binding = value.get("completion_binding")
            proofs = binding.get("le_evidence") if isinstance(binding, dict) else None
            if isinstance(proofs, dict):
                tokens += [row.get("path") for row in proofs.values() if isinstance(row, dict)]
    return {token for token in tokens if isinstance(token, str) and lifecycle.is_safe_relative_posix_path(token)}, objects

def _owned_qualification_path(path: Path, root: Path) -> Path:
    """Reject aliases from root outward before any descendant stat/read."""
    root = Path(root).resolve()
    candidate = Path(os.path.abspath(path))
    if not candidate.is_relative_to(root):
        raise ValueError('qualification input escapes owned repository')
    current = root
    for part in candidate.relative_to(root).parts:
        current = current/part
        if current.is_symlink():
            raise ValueError('qualification input is symlinked')
    return candidate

def _qualification_registry(canonical: Path) -> Path:
    """Select an existing owned namespace before the resolver can touch fleet.

    Use the resolver's existing local precedence, with no main/global fallback.
    Raw external project paths refuse before expand/resolve/stat/glob. The normal
    validator still owns all schema, dependency, uniqueness and floor semantics.
    """
    canonical = Path(canonical).resolve()
    candidates = (canonical/'projects-registry.json', canonical/'.nightshift/projects-registry.json')
    selected = None
    for path in candidates:
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError('qualification registry must be owned regular metadata')
        if path.exists(): selected = path; break
    if selected is None or not selected.is_file():
        raise ValueError('canonical-owned qualification registry is missing; no global registry fallback')
    value = json.loads(selected.read_text())
    if not isinstance(value,dict) or not isinstance(value.get('projects'),list):
        raise ValueError('qualification registry schema unavailable')
    for row in value['projects']:
        raw = row.get('path') if isinstance(row,dict) else None
        if not isinstance(raw,str) or not raw:
            raise ValueError('qualification namespace requires explicit owned project paths')
        # Match the existing resolver's supported expansion LEXICALLY, before
        # its resolve/stat/glob can touch any candidate outside the owned root.
        home = Path.home()
        argo_home = Path(os.environ.get('ARGO_HOME',home/'Dropbox/Argo'))
        expanded = raw.replace('{{HOME}}',str(home)).replace('{{ARGO_HOME}}',str(argo_home))
        expanded = os.path.expandvars(os.path.expanduser(expanded))
        if not Path(expanded).is_absolute() or '{{' in expanded:
            raise ValueError('qualification namespace has unresolved project path')
        path = Path(os.path.abspath(expanded))
        if not path.is_relative_to(canonical):
            raise ValueError('qualification namespace escapes canonical-owned metadata')
        _owned_qualification_path(path,canonical)
    return selected

def _qualification_resolver(canonical: Path, *, specs_dir=None, cache_seconds=0):
    from dependency_registry import DependencyRegistryResolver
    registry = _qualification_registry(canonical)
    target = Path(os.path.abspath(specs_dir or canonical/'specs'))
    if not target.is_relative_to(Path(canonical).resolve()):
        raise ValueError('qualification resolver owner escapes canonical metadata')
    _owned_qualification_path(target,canonical)
    return DependencyRegistryResolver(target,registry_path=registry,cache_seconds=cache_seconds)

def _gate_inputs(canonical: Path, *, external: list[str] | None = None, previous: dict | None = None) -> dict:
    """Hash actual validation inputs, including ignored evidence and membership.

    Consumers recheck the producer's exact namespace candidates, never discover
    installs. Unchanged document hashes reuse only reference extraction, not a
    stat/mtime assertion or a cached validation success.
    """
    from dependency_registry import DependencyRegistryResolver, specs_dir_for_project
    import artifact_reachability
    root, local, owned = canonical.parent, {}, {}
    tracked = _run(["git", "ls-files", "--stage", "-z", "--", "."], cwd=canonical, binary=True)
    flags = _run(["git", "ls-files", "-v", "-z", "--", "."], cwd=canonical, binary=True)
    if tracked.returncode or flags.returncode:
        raise ValueError("qualification tracked-input inventory unavailable")
    if any(row and not row.startswith(b"H ") for row in flags.stdout.split(b"\0")):
        raise ValueError("qualification requires ordinary index flags; assume-unchanged/skip-worktree source is unbound")
    for row in tracked.stdout.split(b"\0"):
        if row:
            meta, name = row.decode().split("\t", 1)
            mode, oid, stage = meta.split()
            if stage != "0" or mode not in {"100644", "100755"}:
                raise ValueError("unmerged or nonregular qualification inputs")
            owned[name] = mode
    paths = {canonical / name for name in owned}
    excluded = set(artifact_reachability.REPORTS_EXCLUDED_NAMES)
    for name in ("specs", "reports", "runs", "release-handoffs", "guides", "metrics", "spec-id-legacy"):
        base = canonical / name; paths.add(base)
        if not base.is_dir(): continue
        for directory, dirs, files in os.walk(base, followlinks=False):
            here = Path(directory)
            if here == canonical / "reports":
                dirs[:] = [d for d in dirs if d not in excluded and not d.startswith('.')]
            dirs[:] = [d for d in dirs if d not in {"__pycache__", ".pytest_cache"}]
            paths.add(here); paths.update(here / n for n in dirs + files)
    paths.add(root / "nightshift-sync.py")
    for path in sorted(paths):
        _owned_qualification_path(path,root)
        local[path.relative_to(root).as_posix()] = _gate_path_identity(path)
    documents = [p for p in paths if (p.parent == canonical / "specs" or
                 (p.suffix == ".json" and (p.name == "evidence.json" or p.parent.name == "artifacts"))) and (local.get(p.relative_to(root).as_posix()) or {}).get("kind") == "file"]
    reference_inputs, git_references = {}, {}
    resolved_root = root.resolve()
    for document in documents:
        name = document.relative_to(root).as_posix()
        if previous and previous["local"].get(name) == local[name] and name in previous["references"]:
            candidates = previous["references"][name]
            git_references[name] = previous.get("git_references", {}).get(name, [])
        else:
            references, git_references[name] = _gate_document_references(canonical, document)
            candidates = sorted({(base / token).relative_to(root).as_posix()
                                 for token in references
                                 for base in (canonical / "specs", canonical, root)})
        reference_inputs[name] = candidates
        for name in candidates:
            if name in local: continue
            path = _owned_qualification_path(root / name,root)
            if path.exists() and not path.resolve().is_relative_to(resolved_root):
                raise ValueError("qualification referenced input escapes repository")
            local[name] = _gate_path_identity(path)
    requests = sorted({value for refs in git_references.values() for value in refs})
    git_evidence = {}
    if requests:
        checked = subprocess.run(["git", "cat-file", "--batch-check"], cwd=canonical,
                                 input="".join(value + "\n" for value in requests), capture_output=True, text=True)
        rows = checked.stdout.splitlines()
        if checked.returncode or len(rows) != len(requests):
            raise ValueError("qualification referenced Git evidence unavailable")
        observed = {query: (row.split()[-2] if not row.endswith(" missing") else "missing")
                    for query, row in zip(requests, rows)}
        git_evidence = {name: [observed[value] for value in values] for name, values in git_references.items() if values}
    resolver = _qualification_resolver(canonical)
    registry = {str(p): _gate_path_identity(p) for p in resolver.registry_candidates}
    if external is None:
        projects, registry_error = resolver._load_projects()
        if registry_error: raise ValueError("qualification registry rejected: " + registry_error)
        # Retain BOTH layouts: creating a real nested spec can change the
        # resolver's preference even when the formerly selected flat dir stays.
        external = sorted({str(project.path / suffix) for project in projects
                           for suffix in (".nightshift/specs", "specs")
                           if (project.path / suffix).resolve() != (canonical / "specs").resolve()})
    namespace = {}
    for name in external:
        directory = Path(name)
        namespace[name] = {"directory": _gate_path_identity(directory),
                           "members": {p.name: _gate_path_identity(p) for p in sorted(directory.glob("*.md"))}}
    common = _run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=canonical)
    if common.returncode:
        raise ValueError("qualification Git provenance unavailable")
    common_dir = Path(common.stdout.strip())
    git_paths = {name: _gate_path_identity(common_dir / name)
                 for name in ("shallow", "info/grafts", "info/attributes", "info/exclude", "objects/info/alternates")}
    replacements = _run(["git", "for-each-ref", "--format=%(refname) %(objectname)", "refs/replace"], cwd=canonical)
    config = _run(["git", "config", "--null", "--list"], cwd=canonical)
    if replacements.returncode or config.returncode:
        raise ValueError("qualification Git interpretation unavailable")
    return {"local": local, "references": reference_inputs, "git_references": git_references, "git_evidence": git_evidence, "owned": owned, "registry": registry, "namespace": namespace,
            "git": {"paths": git_paths, "replace": replacements.stdout, "config": config.stdout,
                    "environment": {k: v for k, v in os.environ.items() if k.startswith(("GIT_CONFIG_", "GIT_REPLACE_")) or k in {"GIT_NO_REPLACE_OBJECTS", "GIT_SHALLOW_FILE", "GIT_GRAFT_FILE", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_OBJECT_DIRECTORY", "GIT_NAMESPACE"}}}}

def _json_scalar(value):
    """JSON form of a YAML scalar that json cannot encode (dates and times)."""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _gate_namespace_resolver(canonical: Path, saved: dict | None = None):
    from dependency_registry import DependencyRegistryResolver, ProjectRef, SpecRecord
    resolver = _qualification_resolver(canonical,cache_seconds=float("inf"))
    if saved is None:
        resolver._refresh_if_stale()
        project = lambda p: {"name": p.name, "path": str(p.path), "port": p.port, "code": p.code} if p else None
        # Gate evidence is retained as JSON. YAML parses an unquoted ``created:``
        # as a date, so store the JSON form (dates as ISO strings) and build the
        # resolver from that same saved form, so a capture and its later replay
        # validate identical frontmatter.
        saved = {"error": resolver._registry_error, "current": project(resolver._current),
                 "projects": [project(p) for p in resolver._projects],
                 "records": [{"id": r.spec_id, "status": r.status,
                              "frontmatter": json.loads(json.dumps(r.frontmatter, default=_json_scalar)),
                              "path": str(r.spec_path), "project": project(r.project)}
                             for group in resolver._records.values() for r in group]}
        return _gate_namespace_resolver(canonical, saved)
    else:
        project = lambda p: ProjectRef(p["name"], Path(p["path"]), p["port"], p["code"]) if p else None
        resolver._registry_error = saved["error"]
        resolver._current = project(saved["current"])
        resolver._projects = [project(p) for p in saved["projects"]]
        resolver._records = {}
        for r in saved["records"]:
            record = SpecRecord(r["id"], r["status"], r["frontmatter"], Path(r["path"]), project(r["project"]))
            resolver._records.setdefault(r["id"], []).append(record)
        resolver._loaded_at = time.monotonic()
    return resolver, saved

def _gate_floor_errors(module, results: dict, canonical: Path) -> tuple[list[str], dict]:
    baseline = json.loads((canonical / "metrics/validation-error-floor-baseline.json").read_text())
    corpus = module._collect_frontmatters_for_paths([str(canonical / "specs")])
    summary = module.finding_family_summary(results, corpus)
    changes = module.diff_finding_family_summaries(baseline, summary)["changes"]
    errors = []
    for change in changes:
        if change["change"] == "added":
            errors.append(f"validation error floor: new finding family {change['family']!r} (count={change['count']}) not present in baseline")
        elif change["change"] == "changed" and change["after"]["count"] > change["before"]["count"]:
            errors.append(f"validation error floor: finding family {change['family']!r} grew {change['before']['count']} -> {change['after']['count']}")
    return errors, summary

def _capture_qualification_gates(canonical: Path, manifest: dict, *, previous: dict | None = None) -> dict:
    """Run the original global producer once; retain its actual per-file results."""
    from preflight import release_invariant_preflight
    evidence = {"schema_version": 1, "producer_sha256": hashlib.sha256(_release_entrypoint().read_bytes()).hexdigest(),
                "policy_sha256": _policy_source_digest(canonical),
                "inputs": _gate_inputs(canonical), "invariants": release_invariant_preflight(canonical, manifest),
                "history_head": _canonical_tree_state(canonical)[0],
                "per_spec": {}, "namespace_results": {}, "floor_errors": [], "floor_summary": None}
    if evidence["invariants"]["findings"]:
        raise ValueError("release invariants failed")
    if (canonical / "metrics/validation-error-floor-baseline.json").is_file():
        module = _gate_module(canonical)
        resolver, evidence["namespace_resolver"] = _gate_namespace_resolver(canonical)
        module.DependencyRegistryResolver = lambda specs_dir,*a,**k: _qualification_resolver(canonical,specs_dir=specs_dir)
        original = module.validate_file
        def capture(path, *args, **kwargs):
            if (previous and path.name in previous["per_spec"]
                    and evidence["inputs"]["git_evidence"].get(canonical.name+"/specs/"+path.name) == previous["inputs"]["git_evidence"].get(canonical.name+"/specs/"+path.name)):
                result = list(previous["per_spec"][path.name])
            else:
                result = original(path, *args, **kwargs)
            evidence["per_spec"][path.name] = result
            return list(result)
        module.validate_file = capture
        for name in ("fleet_uniqueness_findings", "new_id_findings"):
            def retain(*args, _name=name, _original=getattr(module, name), **kwargs):
                result = _original(*args, **kwargs)
                evidence["namespace_results"][_name] = copy.deepcopy(result)
                return result
            setattr(module, name, retain)
        results = module.validate_directory(canonical / "specs")
        evidence["floor_errors"], evidence["floor_summary"] = _gate_floor_errors(module, results, canonical)
        evidence["results"] = results
    if evidence["floor_errors"]:
        raise ValueError("; ".join(evidence["floor_errors"]))
    after = _gate_inputs(canonical, external=list(evidence["inputs"]["namespace"]), previous=evidence["inputs"])
    if after != evidence["inputs"]:
        raise ValueError("validation inputs changed during floor production")
    evidence["digest"] = _instruction_digest(evidence)
    return evidence

def _refresh_qualification_gates(canonical: Path, manifest: dict, evidence: dict | None) -> dict:
    if evidence is None:
        return _capture_qualification_gates(canonical, manifest)
    current = _gate_inputs(canonical, external=list(evidence["inputs"]["namespace"]), previous=evidence["inputs"])
    if current == evidence["inputs"]:
        return evidence
    # External namespace drift cannot invalidate the native code execution, but
    # must refresh the TRUE global floor after a long FULL before sealing it.
    before = evidence["inputs"]
    if any(current[key] != before[key] for key in ("local", "owned", "git")):
        raise ValueError("material validation inputs changed during native FULL")
    return _capture_qualification_gates(canonical, manifest, previous=evidence)

def _validation_evidence(canonical: Path, full_path: Path, record: dict) -> dict | None:
    digest = hashlib.sha256(full_path.read_bytes()).hexdigest()
    for path in sorted((canonical / "reports/_wip").glob("canonical-qualification-validation-*.json"), reverse=True):
        saved = json.loads(path.read_text())
        if not isinstance(saved.get("full_record"), str):
            raise ValueError("unbound qualification validation refresh")
        if saved.get("full_record") == full_path.name:
            if (saved.get("schema_version") != 1 or saved.get("full_record_sha256") != digest
                    or saved.get("outcome") != "passed" or not saved.get("source_commit")
                    or not isinstance(saved.get("projection_paths"), list)
                    or saved.get("source_commit") != saved.get("qualification_gates", {}).get("history_head")
                    or saved.get("digest") != _instruction_digest({k:v for k,v in saved.items() if k != "digest"})):
                raise ValueError("latest qualification validation refresh failed or lost its native/source binding")
            return saved["qualification_gates"]
    return record.get("qualification_gates")

def _qualified_gate_check(canonical: Path, evidence: dict | None, projected: set[str], mechanical: set[str], *, staged: bool) -> None:
    if not isinstance(evidence, dict) or evidence.get("schema_version") != 1:
        raise ValueError("native qualification lacks producer-bound validation inputs; run --qualify")
    material = {k: v for k, v in evidence.items() if k != "digest"}
    if (evidence.get("digest") != _instruction_digest(material)
            or evidence.get("producer_sha256") != hashlib.sha256(_release_entrypoint().read_bytes()).hexdigest()
            or evidence.get("policy_sha256") != hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
            or evidence.get("policy_sha256") != _policy_source_digest(canonical)
            or evidence.get("floor_errors") or evidence.get("invariants", {}).get("findings")):
        raise ValueError("qualification validation result binding changed")
    anchor = evidence.get("history_head")
    head = _canonical_tree_state(canonical)[0]
    if not anchor or not head:
        raise ValueError("qualification validation history anchor missing")
    if anchor != head:
        ancestor = _run(["git", "merge-base", "--is-ancestor", anchor, head], cwd=canonical)
        history = _run(["git", "log", "-p", "--format=", anchor + ".." + head, "--", "specs"], cwd=canonical)
        if ancestor.returncode or history.returncode or re.search(r"(?m)^\+status: ready\s*$", history.stdout):
            raise ValueError("validation ready-history inputs changed; refresh with --qualify")
    original = evidence["inputs"]
    current = _gate_inputs(canonical, external=list(original["namespace"]), previous=original)
    allowed = {canonical.name + "/" + name for name in projected | mechanical}
    # Directory creation is eligible only along a verified projected path.
    parents = {p for name in allowed for p in (str(a) for a in Path(name).parents) if p != "."}
    local_before, local_now = dict(original["local"]), dict(current["local"])
    reference_delta = {ref for inputs in (original, current) for name in allowed
                       for ref in inputs["references"].get(name, [])}
    for name in reference_delta:
        # Only missing prefix candidates from proven changed documents may
        # appear/disappear. A new existing evidence input is never erased.
        if local_before.get(name) is None and local_now.get(name) is None:
            local_before.pop(name, None); local_now.pop(name, None)
    for name in allowed:
        local_before.pop(name, None); local_now.pop(name, None)
    for name in parents:
        if local_before.get(name) is None and local_now.get(name) == {"kind": "directory"}:
            local_before.pop(name, None); local_now.pop(name)
    if local_before != local_now:
        raise ValueError("validation filesystem/evidence/directory inputs changed: " + ", ".join(sorted(k for k in set(local_before) | set(local_now) if local_before.get(k) != local_now.get(k))[:3]))
    before_owned, now_owned = dict(original["owned"]), dict(current["owned"])
    for name in projected | mechanical:
        before_owned.pop(name, None); now_owned.pop(name, None)
    if ({k:v for k,v in current["git_evidence"].items() if k not in allowed} != {k:v for k,v in original["git_evidence"].items() if k not in allowed}):
        raise ValueError("validation referenced Git object availability changed")
    if (before_owned != now_owned or current["registry"] != original["registry"]
            or current["namespace"] != original["namespace"] or current["git"] != original["git"]):
        raise ValueError("validation tracking/namespace/Git inputs changed")
    if not projected:
        return
    if evidence.get("floor_summary") is None:
        return  # original undeclared-floor policy remains unchanged
    module = _gate_module(canonical)
    targets = {Path(name).name for name in projected if name.startswith("specs/")}
    corpus = module._load_directory_frontmatters(canonical / "specs")
    target_ids = {str(_qualification_frontmatter((canonical / "specs" / name).read_bytes()).get("id")) for name in targets}
    affected = set(targets)
    for path in (canonical / "specs").glob("*.md"):
        if path.name.startswith('_'):
            continue
        fm = _qualification_frontmatter(path.read_bytes())
        deferred = fm.get("real_use_evidence", {}).get("deferred", []) if isinstance(fm.get("real_use_evidence"), dict) else []
        if any(isinstance(row, dict) and str(row.get("instrumentation_spec_id")) in target_ids for row in deferred):
            affected.add(path.name)
    resolver, _ = _gate_namespace_resolver(canonical, evidence["namespace_resolver"])
    module.DependencyRegistryResolver = lambda specs_dir,*a,**k: _qualification_resolver(canonical,specs_dir=specs_dir)
    original_validate = module.validate_file
    def cached(path, *args, **kwargs):
        return original_validate(path, *args, **kwargs) if path.name in affected else list(evidence["per_spec"][path.name])
    module.validate_file = cached
    for name in ("fleet_uniqueness_findings", "new_id_findings"):
        original_namespace = getattr(module, name)
        def namespace(specs_dir, files, _name=name, _original=original_namespace):
            # Original namespace routines validate targets, keeping complete
            # unchanged findings; namespace bytes are already bound above.
            retained = copy.deepcopy(evidence["namespace_results"][_name])
            retained.update(_original(specs_dir, [p for p in files if p.name in targets]))
            return retained
        setattr(module, name, namespace)
    # A supported helper may prospectively stage ONLY its validated terminal
    # artifacts. The normal hook uses the actual captured index, no exception.
    tracked = set(current["owned"])
    if not staged:
        tracked.update(projected)
    module.reports_tracked_paths = lambda c: {name for name in tracked if name.startswith("reports/")}
    results = module.validate_directory(canonical / "specs")
    errors, _ = _gate_floor_errors(module, results, canonical)
    if errors:
        raise ValueError("; ".join(errors))

def _validate_native_raw_capture(canonical: Path, path: Path, proof: dict, command: list,
                                 environment: str, *, commit: str, source_binding: dict) -> None:
    """Validate retained capture consistency without reopening its historical cwd.

    Context is emitted by the real child observer. Hashes associate the retained
    channels/producer/source; they are not cryptographic process attestation.
    Other qualification gates, including owned namespace and environment reuse,
    remain independent and may refuse an otherwise valid portable native capture.
    """
    def capture_file(row):
        if not isinstance(row, dict) or set(row) != {'path', 'sha256'} or not isinstance(row['path'], str) or Path(row['path']).name != row['path']:
            raise ValueError('native raw capture identity invalid')
        target = path.parent / row['path']
        if target.is_symlink() or hashlib.sha256(target.read_bytes()).hexdigest() != row['sha256']:
            raise ValueError('native raw capture changed')
        return target

    execution = json.loads(capture_file(proof.get('raw_capture')).read_text())
    context = proof.get('observation', {}).get('binding', {}).get('repair_execution_context')
    fields = {'schema_version', 'cwd', 'canonical_commit', 'source_sha256', 'producer_sha256'}
    if (not isinstance(context, dict) or set(context) != fields
            or type(context.get('schema_version')) is not int or context['schema_version'] != 1
            or not isinstance(context.get('cwd'), str) or not Path(context['cwd']).is_absolute()
            or chr(0) in context['cwd']
            or not isinstance(commit, str) or re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', commit) is None
            or context.get('canonical_commit') != commit
            or context.get('source_sha256') != _instruction_digest(source_binding)):
        raise ValueError('native raw capture source context changed or missing')
    producer = _GitSource(canonical, commit).get('release_coordinator.py')
    if not isinstance(producer, bytes) or context.get('producer_sha256') != hashlib.sha256(producer).hexdigest():
        raise ValueError('native raw capture producer identity changed')
    if (not isinstance(execution, dict)
            or set(execution) != {'schema_version', 'argv', 'cwd', 'exit_code', 'channels',
                                  'environment_sha256', 'producer_sha256', 'context_sha256'}
            or type(execution.get('schema_version')) is not int or execution['schema_version'] != 2
            or execution.get('argv') != command or execution.get('cwd') != context['cwd']
            or type(execution.get('exit_code')) is not int or execution['exit_code'] != proof['native_exit_code']
            or execution.get('environment_sha256') != environment
            or execution.get('producer_sha256') != context['producer_sha256']
            or execution.get('context_sha256') != _instruction_digest(context)
            or proof['observation']['binding'].get('command') != command
            or not isinstance(execution.get('channels'), dict) or set(execution['channels']) != {'stdout', 'stderr'}):
        raise ValueError('native raw capture command/outcome binding changed')
    for channel in execution['channels'].values():
        capture_file(channel)

def _validate_qualified_native(canonical: Path, path: Path, record: dict) -> None:
    proof = record['native_proof']
    if (record.get('suite_passed') is not True or type(proof.get('schema_version')) is not int
            or proof.get('schema_version') != 1
            or type(proof.get('native_exit_code')) is not int
            or type(proof.get('observation',{}).get('session_exitstatus')) is not int):
        raise ValueError('native outcome/schema requires genuine typed fields')
    manifest = json.loads((canonical / "release-manifest.json").read_text())
    if manifest["canonical_suite"] != release.CANONICAL_SUITE:
        raise ValueError("canonical complete-suite declaration differs from its existing authority")
    command = _suite_argv(manifest["canonical_suite"], "command")
    if (proof.get("command") != command or proof.get("base_command") != manifest["canonical_suite"]["command"]
            or proof.get("native_exit_code") != 0
            or not proof.get("runtime")):
        raise ValueError("native command/dependency/preparation binding changed or missing")
    qualification = record.get("qualification")
    if not isinstance(qualification, dict):
        raise ValueError("native qualification preparation binding missing")
    retained = {key: value for key, value in qualification.items() if key not in {"environment_sha256", "preparation"}}
    preparation = qualification.get("preparation", {})
    environment = qualification.get("environment_sha256")
    if (retained != _qualification_binding(canonical, manifest) or not isinstance(environment, str)
            or re.fullmatch(r"[a-f0-9]{64}", environment) is None
            or proof.get("environment_sha256") != environment
            or preparation.get("environment_sha256") != environment
            or preparation.get("status") != "passed"):
        raise ValueError("native/preparation environment or material inputs changed")
    expected_sources = (*RELEASE_PREPARATION_FORMAL, "tests/test_board_search_benchmark.py")
    if preparation.get("sources") != {name: retained["preparation_sources"][name] for name in expected_sources}:
        raise ValueError("preparation source identities missing or changed")
    steps = preparation.get("steps", {})
    expected_steps = {"formal_collection": [*command[:-1], "--collect-only", *RELEASE_PREPARATION_FORMAL],
                      "harness_sentinels": [*command[:-1], *RELEASE_PREPARATION_SENTINELS]}
    if set(steps) != set(expected_steps) or any(type(steps[key].get("returncode")) is not int or steps[key].get("returncode") != 0 or steps[key].get("argv") != argv for key, argv in expected_steps.items()):
        raise ValueError("preparation native outcomes missing or changed")
    for row in proof["runtime"]:
        runtime = Path(row["path"])
        if hashlib.sha256(runtime.read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError("native runtime/dependency identity changed")
    _validate_native_raw_capture(canonical,path,proof,command,environment,
                                 commit=record["canonical_commit"],source_binding=retained)
    observation = proof.get("observation", {})
    selection_errors = _native_worker_selection_errors(observation.get("binding"),
        observation.get("collections"), observation.get("workers"))
    if selection_errors:
        raise ValueError("native inventory incomplete: worker selection custody invalid: " + "; ".join(selection_errors))
    inventory = release_handoff._repair_native_inventory(record, path)
    if not inventory or "PASS" not in inventory.values() or any(value not in {"PASS", "SKIP"} for value in inventory.values()):
        raise ValueError("native inventory is not a complete passing run")

def _mechanical_sources(canonical: Path, current: dict[str, bytes], changed: set[str], modes: dict | None = None) -> dict:
    return {name: {"sha256": hashlib.sha256(current[name]).hexdigest(),
                   "mode": modes.get(name) if modes is not None else
                           ("100755" if (canonical / name).stat().st_mode & 0o111 else "100644")}
            if name in current else None for name in sorted(changed)}

def _mechanical_subset_argv(manifest: dict) -> list[str]:
    return _suite_argv({**manifest["canonical_suite"], "subset": [
        *manifest["canonical_suite"]["command"][:-1], *RELEASE_MECHANICAL_TESTS]}, "subset")

def _mechanical_qualification_valid(canonical: Path, full_path: Path, record: dict,
                                    sources: dict, projected: set[str]) -> bool:
    """Supplemental subset proof never substitutes FULL or renews its age."""
    for path in sorted((canonical / "reports/_wip").glob("canonical-qualification-mechanical-*.json"), reverse=True):
        relevant = False
        try:
            evidence = json.loads(path.read_text())
            if (evidence.get("original_record") != {"path": full_path.name, "sha256": hashlib.sha256(full_path.read_bytes()).hexdigest()}
                    or evidence.get("mechanical_sources") != sources):
                continue
            relevant = True
            proof = evidence["native_proof"]
            manifest = json.loads((canonical / "release-manifest.json").read_text())
            if (evidence.get("source_inputs") != _qualification_binding(canonical, manifest)
                    or evidence.get("tree_clean_start") is not True or evidence.get("tree_clean_end") is not True
                    or proof.get("command") != _mechanical_subset_argv(manifest)
                    or proof.get("base_command") != manifest["canonical_suite"]["command"]
                    or proof.get("runtime") != record["native_proof"]["runtime"]
                    or proof.get("environment_sha256") != record["qualification"]["environment_sha256"]
                    or proof.get("native_exit_code") != 0):
                return False
            checked = _git_source_bytes(canonical, evidence["canonical_commit"])
            current = _git_source_bytes(canonical, _canonical_tree_state(canonical)[0])
            if any(checked.get(name) != current.get(name) for name in (set(checked) | set(current)) - projected):
                return False
            _validate_native_raw_capture(canonical,path,proof,_mechanical_subset_argv(manifest),record['qualification']['environment_sha256'],
                                         commit=evidence['canonical_commit'],source_binding=evidence['source_inputs'])
            inventory = release_handoff._repair_native_inventory(evidence, path)
            return ("PASS" in inventory.values() and all(value in {"PASS", "SKIP"} for value in inventory.values())
                    and {node.split("::", 1)[0] for node in inventory} == set(RELEASE_MECHANICAL_TESTS))
        except (OSError, ValueError, KeyError, TypeError, SyntaxError):
            if relevant:
                return False
    return False

def qualification_source_digest(canonical: Path) -> str:
    """Observation identity of actual source/bindings, never a proof or a pass."""
    canonical = Path(canonical).resolve()
    manifest = json.loads((canonical/'release-manifest.json').read_text())
    commit, clean = _canonical_tree_state(canonical)
    return _instruction_digest({'commit':commit,'clean':clean,
        'binding':_qualification_binding(canonical,manifest)})

def _qualification_capture(canonical: Path, boundary: str, *, targets=(),
                           observation_class=None, descriptor=None):
    """Metadata-only observation setup; no discovery, approval or result mutation.

    The managed experiment seed remains inactive. Explicit private registration
    supplies a descriptor, through the API or the owned config, before capture.
    """
    try:
        from observability_store import load_observability_sink
        config = canonical/'config.yaml'
        if load_observability_sink(config) is None: return None
        from observability_store import _merged_yaml
        import release_effectiveness as provider
        from experiment_protocol import load_descriptor, validate_descriptor
        settings = _merged_yaml(config).get('observability',{})
        if observation_class is None:
            observation_class = settings.get('release_effectiveness_source_class','passive')
        if observation_class not in {'passive','controlled'}:
            raise ValueError('explicit observation population is invalid')
        if descriptor is None:
            declared = settings.get('release_effectiveness_descriptor')
            path = Path(declared) if declared else canonical/'experiments/EXP-NS-KIT-250-RELEASE-01.yaml'
            if not path.is_absolute(): path = canonical/path
            if path.is_symlink() or not path.is_file(): raise ValueError('private descriptor unavailable')
            descriptor = load_descriptor(path)
        descriptor = validate_descriptor(copy.deepcopy(descriptor))
        raw = (canonical/'release-manifest.json').read_bytes(); manifest = json.loads(raw)
        if descriptor['observation']['start_release_fingerprint'] != manifest['fingerprint']:
            raise ValueError('experiment is not preregistered for this release fingerprint')
        common = _run(['git','rev-parse','--path-format=absolute','--git-common-dir'],cwd=canonical)
        if common.returncode: raise ValueError('observation repository identity unavailable')
        project = str(uuid.uuid5(uuid.NAMESPACE_URL,common.stdout.strip()))
        target_digests = [provider.digest(str(Path(target).absolute())) for target in targets] or [provider.digest('canonical-source')]
        proof = None
        found = _newest_suite_record(canonical)
        if found:
            path = canonical/'reports/_wip'/found[0]
            try:
                _validate_qualified_native(canonical,path,found[1])
                proof = hashlib.sha256(path.read_bytes()).hexdigest()
            except (OSError,ValueError,KeyError,TypeError,AttributeError): pass
        identity = provider.SourceIdentity(qualification_source_digest(canonical),
            hashlib.sha256(raw).hexdigest(),manifest['fingerprint'],
            provider.release_intent(project,manifest['kit_version'],target_digests),proof)
        return provider.Capture(config=config,repo=canonical.parent,descriptor=descriptor,
            identity=identity,boundary=boundary,source_class=observation_class)
    except Exception:
        # An instrumentation gap cannot become a workflow refusal or success.
        print('[nightshift effectiveness] instrumentation_gap: capture_unavailable',file=sys.stderr)
        return None

def _observe_completion_qualification(canonical: Path, decision: dict, *, target: str, staged: bool) -> None:
    supplied = Path(target)
    target_path = (supplied if supplied.is_absolute() else canonical.parent/supplied
                   if supplied.parts and supplied.parts[0] == 'canonical' else
                   canonical/supplied if len(supplied.parts) > 1 else canonical/'specs'/supplied)
    capture = _qualification_capture(canonical,'completion',targets=(target_path,))
    if capture is None: return
    capture.emit('release_completion.checked','accepted' if decision['reusable'] else 'refused',
        stage='completion',reason='accepted' if decision['reusable'] else 'policy_refusal',
        qualified=bool(decision['reusable']),diagnostic={})

_SOURCE_BLOBS: dict[tuple[str, str], bytes] = {}

_SOURCE_BLOB_BYTES = 0

_SOURCE_BLOB_MAX = 16 * 1024 * 1024

class _GitSource(MutableMapping):
    def __init__(self, canonical: Path, revision: str):
        self.canonical, self.overrides = canonical, {}
        prefix = _run(["git", "rev-parse", "--show-prefix"], cwd=canonical).stdout.strip()
        tree = _run(["git", "rev-parse", "--verify", revision + "^{tree}"], cwd=canonical)
        common = _run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=canonical)
        if tree.returncode or common.returncode:
            raise ValueError("qualified source identity unavailable")
        self.common = str(Path(common.stdout.strip()).resolve())
        kind = _run(["git", "rev-parse", "--show-object-format"], cwd=canonical)
        if kind.returncode: raise ValueError("Git object format unavailable")
        self.object_format = kind.stdout.strip()
        listing = _run(["git", "ls-tree", "-r", "-z", "--full-tree", tree.stdout.strip(), "--", prefix], cwd=canonical.parent, binary=True)
        if listing.returncode: raise ValueError("qualified source inventory unavailable")
        self.identities = {}
        for row in listing.stdout.split(b"\0"):
            if row:
                meta, name = row.split(b"\t", 1)
                mode, kind, oid = meta.split()
                if mode in {b"100644", b"100755"} and kind == b"blob":
                    self.identities[name.decode().removeprefix(prefix)] = oid.decode()

    def __getitem__(self, name):
        global _SOURCE_BLOB_BYTES
        if name in self.overrides: return self.overrides[name]
        oid = self.identities[name]
        key = (self.common, oid)
        if key in _SOURCE_BLOBS: return _SOURCE_BLOBS[key]
        # Raw content-addressed bytes are independent of mutable replacement
        # refs and archive export attributes. The gate binds interpretation too.
        proc = subprocess.run(["git", "cat-file", "blob", oid], cwd=self.canonical,
                              env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"}, capture_output=True)
        if proc.returncode: raise ValueError("qualified source blob unavailable")
        data = proc.stdout
        if len(data) <= _SOURCE_BLOB_MAX:
            while _SOURCE_BLOBS and _SOURCE_BLOB_BYTES + len(data) > _SOURCE_BLOB_MAX:
                oldest = next(iter(_SOURCE_BLOBS)); _SOURCE_BLOB_BYTES -= len(_SOURCE_BLOBS.pop(oldest))
            _SOURCE_BLOBS[key] = data; _SOURCE_BLOB_BYTES += len(data)
        return data

    def __setitem__(self, name, value):
        self.overrides[name] = value
        self.identities[name] = hashlib.new(self.object_format, b"blob " + str(len(value)).encode() + b"\0" + value).hexdigest()

    def __delitem__(self, name):
        del self.identities[name]; self.overrides.pop(name, None)

    def __iter__(self): return iter(self.identities)
    def __len__(self): return len(self.identities)
    def __contains__(self, name): return name in self.identities
    def pop(self, name, default=None):
        if name in self.identities:
            del self[name]
        return default

def _git_source_bytes(canonical: Path, revision: str) -> dict[str, bytes]:
    """Explicit materializer for callers that need bytes; gates use lazy trees."""
    return dict(_GitSource(canonical, revision))

def _native_version_metadata_only(path: str, before: bytes, after: bytes) -> bool:
    """Native reuse permits only the kit's identified version scalar."""
    import yaml

    def normalize(raw: bytes) -> str:
        text = raw.decode()
        if path == "LOOP.md":
            matches = list(re.finditer(r"(?m)^\*\*Kit Version:\*\* (\d+\.\d+\.\d+)(?= \| \*\*Date:\*\* )", text))
            if len(matches) != 1 or text[:matches[0].start()].strip() != "# Autonomous Execution Loop":
                # Small fixtures may consist of the metadata alone.
                if len(matches) != 1 or text[:matches[0].start()].strip():
                    raise ValueError("ambiguous kit metadata")
            start, end = matches[0].span(1)
        else:
            offset, document, key = 0, text, "kit_version"
            if path == "Skills/nightshift/SKILL.md":
                if not text.startswith("---\n"):
                    raise ValueError("missing skill frontmatter")
                boundary = re.search(r"(?m)^---[ \t]*$", text[4:])
                if boundary is None:
                    raise ValueError("missing skill frontmatter boundary")
                offset, document, key = 4, text[4:4 + boundary.start()], "version"
            # Duplicate keys/aliases must not disguise which scalar is metadata.
            values = list(yaml.load_all(document, Loader=config_migrations.DuplicateKeyLoader))
            nodes = list(yaml.compose_all(document))
            if len(values) != len(nodes) or any(value is not None and not isinstance(value, dict) for value in values):
                raise ValueError("version metadata documents are not mappings")
            entries = [(k, v) for node in nodes if isinstance(node, yaml.MappingNode)
                       for k, v in node.value if k.value == key]
            if len(entries) != 1 or not isinstance(entries[0][1], yaml.ScalarNode):
                raise ValueError("missing scalar version metadata")
            field = entries[0][1]
            scalar = document[field.start_mark.index:field.end_mark.index]
            match = re.fullmatch(r"([\"']?)(\d+\.\d+\.\d+)\1", scalar)
            if match is None:
                raise ValueError("nonliteral version metadata")
            start = offset + field.start_mark.index + match.start(2)
            end = offset + field.start_mark.index + match.end(2)
        return text[:start] + "<kit-version>" + text[end:]

    try:
        return before != after and normalize(before) == normalize(after)
    except (ValueError, UnicodeError, yaml.YAMLError):
        return False

# Every key lifecycle.validate_delivery_closeout / retain_status_only_authority can return.
_STORE_DELIVERY_KEYS = frozenset({"protected", "delivered", "unmerged", "candidate_revision", "validated_revision",
                                  "delivery_run_id", "terminal_decision_id", "status_only_authority",
                                  "authority_record"})
# The status-only shape (an owner-approved Done of unmerged work) is never completion metadata
# (BUG-NS-KIT-364): it stays in the contract, so such a Done still needs its explicit waiver.
_STATUS_ONLY_DELIVERY_KEYS = frozenset({"status_only_authority", "authority_record"})


def _store_completion_delivery(delivery) -> bool:
    """The delivery block of a merged or unprotected store Done, which the hook treats as terminal
    completion metadata. Any other key, or any status-only or unmerged marker, keeps it in the contract."""
    return (isinstance(delivery, dict) and set(delivery) <= _STORE_DELIVERY_KEYS
            and not set(delivery) & _STATUS_ONLY_DELIVERY_KEYS
            and delivery.get("delivered") is not False and delivery.get("unmerged") is not True)


def _terminal_spec_contract(data: bytes) -> tuple[dict, str, tuple[bool, ...]]:
    import yaml
    text = data.decode()
    if not text.startswith("---\n"):
        raise ValueError("terminal spec frontmatter unavailable")
    from spec_frontmatter import _split_frontmatter
    _, body, _ = _split_frontmatter(text)
    frontmatter = _qualification_frontmatter(data)
    frontmatter.pop("status", None)
    # BUG-NS-KIT-362: the StatusStore writes a delivery block on Done; a block holding
    # only the store's own keys is terminal completion metadata, anything else is contract.
    delivery = frontmatter.get("delivery")
    if _store_completion_delivery(delivery):
        frontmatter.pop("delivery")
    # Only actual level-two headings outside fenced examples are structural.
    lines, checkboxes, section, fenced, rationale_count = [], [], "", False, 0
    for line in body.splitlines(keepends=True):
        if not fenced and line.startswith("## "):
            section = line.strip()
            if section == "## State rationale":
                rationale_count += 1
                if rationale_count > 1:
                    raise ValueError("duplicate State rationale section")
        if section != "## State rationale":
            prefixes = {"## Requirements": "R", "## Acceptance Criteria": "AC", "## Live Execution Checklist": "LE"}
            if not fenced and section in prefixes:
                pattern = r"^(- )\[[ xX]\]( (?:\*\*)?" + prefixes[section] + r"\d+(?=[: (\*]).*)$"
                if re.match(pattern, line):
                    checkboxes.append(line[3].lower() == "x")
                line = re.sub(pattern, r"\1[ ]\2", line)
            lines.append(line)
        if line.startswith(("```", "~~~")):
            fenced = not fenced
    body = "".join(lines)
    return frontmatter, body.strip(), tuple(checkboxes)

def _terminal_projection_paths(canonical: Path, base: dict[str, bytes], current: dict[str, bytes],
                               targets: set[str]) -> set[str]:
    """Closed lifecycle projection: exact contract plus append-only native artifacts."""
    import yaml
    allowed = set()
    for target in targets:
        if target not in base or target not in current:
            raise ValueError("terminal projection requires existing qualified spec")
        old_contract = _terminal_spec_contract(base[target])
        new_contract = _terminal_spec_contract(current[target])
        if (old_contract[:2] != new_contract[:2] or len(old_contract[2]) != len(new_contract[2])
                or any(old and not new for old, new in zip(old_contract[2], new_contract[2]))):
            raise ValueError("spec contract changed beyond terminal completion metadata: " + target)
        old = _qualification_frontmatter(base[target])
        new = _qualification_frontmatter(current[target])
        if old.get("status") not in {"ready", "in_progress"} or new.get("status") != "done":
            raise ValueError("projection is not implementation completion")
        allowed.add(target)
        spec = str(new["id"])
        index = f"reports/{spec}/artifacts/index.json"
        before = json.loads(base[index]) if index in base else {"schema_version": 1, "spec_id": spec, "entries": []}
        after = json.loads(current[index]) if index in current else before
        old_entries, entries = before["entries"], after["entries"]
        if entries[:len(old_entries)] != old_entries or {k:v for k,v in before.items() if k != "entries"} != {k:v for k,v in after.items() if k != "entries"}:
            raise ValueError("terminal artifact index is not append-only")
        additions = entries[len(old_entries):]
        if len(additions) != 1:
            raise ValueError("terminal projection requires one matching native transition artifact")
        import lifecycle
        from spec_frontmatter import _split_frontmatter
        _, rationale_body, _ = _split_frontmatter(current[target].decode())
        rationale = lifecycle.parse_state_rationale(rationale_body)
        if lifecycle.validate_state_rationale_mapping(rationale):
            raise ValueError("terminal State rationale is malformed")
        for entry in additions:
            from lifecycle import ARTIFACT_INDEX_FIELDS
            if any(not str(entry.get(field, "")).strip() for field in ARTIFACT_INDEX_FIELDS):
                raise ValueError("terminal artifact index entry incomplete")
            if not re.fullmatch(r"artifacts/[A-Za-z0-9_.-]+\.json", str(entry.get("path", ""))):
                raise ValueError("terminal artifact path unsafe")
            artifact = f"reports/{spec}/{entry['path']}"
            if artifact in base or artifact not in current or entry.get("type") != "status-transition":
                raise ValueError("terminal artifact is not a new status transition")
            content = json.loads(current[artifact])
            if (content.get("type") != "status-transition" or content.get("spec_id") != spec
                    or content.get("from") != old["status"] or content.get("to") != "done"
                    or content.get("kind") != "spec_artifact" or content.get("schema_version") != 1
                    or any(content.get(field) != entry.get(field) for field in ("type", "created", "actor", "summary"))
                    or not str(content.get("reason", "")).strip()):
                raise ValueError("terminal transition artifact mismatch")
            if (rationale.get("record") != entry["path"] or rationale.get("status") != "done"
                    or not lifecycle.state_rationale_snapshots_equal(rationale, content.get("state_rationale", {}))):
                raise ValueError("terminal rationale/artifact binding mismatch")
            allowed.add(artifact)
        if after != before:
            allowed.add(index)
    return allowed

def evaluate_qualification(canonical: Path, *, targets: set[str] | None = None,
                           staged: bool = False, now: datetime | None = None,
                           execution_context: bool = False, _producer_gates: dict | None = None,
                           _waiver_spec_id: str | None = None) -> dict:
    """Strict native eligibility shared by completion and qualified release reuse.

    ``_waiver_spec_id`` (SPEC-NS-KIT-336) is used only to bind and re-check an owner
    waiver: that spec's own waiver and consumption records (files and index
    entries) are invisible and changed paths are visited in sorted order, so the
    refusal a waiver binds is a deterministic function of the source state and is
    not altered by recording or consuming the waiver. Every other caller is unchanged.
    """
    canonical = Path(canonical).resolve()
    def refuse(reason: str) -> dict:
        return {"reusable": False, "reason": reason}
    try:
        found = _newest_suite_record(canonical)
        if found is None:
            return refuse("no native qualification record")
        name, record = found
        path = canonical / "reports/_wip" / name
        commit = record.get("canonical_commit")
        if record.get("suite_passed") is not True or not commit or record.get("tree_clean_start") is not True or record.get("tree_clean_end") is not True:
            return refuse("latest run failed, unbound or dirty")
        age = ((now or datetime.now(UTC)) - datetime.fromisoformat(record["recorded_at"])).total_seconds()
        if not 0 <= age <= SUITE_REUSE_MAX_AGE_S:
            return refuse("qualification outside 24 hour window")
        _validate_qualified_native(canonical, path, record)
        if _producer_gates and record.get("qualification_gates"):
            if _producer_gates["inputs"]["git"] != record["qualification_gates"]["inputs"]["git"]:
                return refuse("native Git interpretation changed")
        if execution_context and not _canonical_tree_state(canonical)[1]:
            return refuse("suite reuse requires clean committed canonical source")
        if execution_context and record["qualification"]["environment_sha256"] != _repair_environment_digest():
            return refuse("suite execution environment changed")
        base = _GitSource(canonical, commit)
        mode_diff = _run(["git", "diff", "--summary", commit, *( ["--cached"] if staged else [] ), "--", "."], cwd=canonical)
        if mode_diff.returncode or any("mode change" in line for line in mode_diff.stdout.splitlines()):
            return refuse("canonical source mode changed")
        head = _run(["git", "rev-parse", "HEAD"], cwd=canonical).stdout.strip()
        if _run(["git", "merge-base", "--is-ancestor", commit, head], cwd=canonical).returncode:
            return refuse("native qualification commit is not an ancestor of current source")
        current = _GitSource(canonical, head)
        prefix = _run(["git", "rev-parse", "--show-prefix"], cwd=canonical).stdout.strip()
        status = _run(["git", "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", "."], cwd=canonical, binary=True)
        if status.returncode:
            return refuse("canonical source state unavailable")
        for raw in status.stdout.split(b"\0"):
            if not raw:
                continue
            line = raw.decode()
            if line[0] in "RC" or line[1] in "RC":
                return refuse("canonical rename/copy requires fresh qualification")
            name_changed = line[3:]
            if not name_changed.startswith(prefix):
                return refuse("canonical source path identity unavailable")
            name_changed = name_changed[len(prefix):]
            if _waiver_spec_id is not None and name_changed.startswith(
                    f"reports/{_waiver_spec_id}/artifacts/{COMPLETION_WAIVER_PREFIX}"):
                continue
            if staged and line[1] != " ":
                return refuse("unstaged canonical changes invalidate staged qualification")
            file = canonical / name_changed
            if file.is_symlink():
                return refuse("symlinked canonical change")
            if staged:
                blob = _run(["git", "show", ":" + prefix + name_changed], cwd=canonical, binary=True)
                if blob.returncode:
                    current.pop(name_changed, None)
                else:
                    current[name_changed] = blob.stdout
            elif file.is_file():
                current[name_changed] = file.read_bytes()
            else:
                current.pop(name_changed, None)
        if _waiver_spec_id is not None:
            _hide_waiver_index_entries(current, _waiver_spec_id, canonical)
        changed = {name for name in set(base) | set(current) if base.identities.get(name) != current.identities.get(name)}
        terminal = set(targets or ()) & changed
        # Later release recognizes only Done specs whose entire original contract is retained.
        terminal.update(name for name in changed if name.startswith("specs/") and name.endswith(".md"))
        projected = _terminal_projection_paths(canonical, base, current, terminal) if terminal else set()
        for name in (sorted(changed - projected) if _waiver_spec_id is not None else changed - projected):
            if not _mechanical_path(name):
                return refuse("non-mechanical source changed: " + name)
            if name in RELEASE_VERSION_LINE_PATHS:
                if not _native_version_metadata_only(name, base.get(name, b""), current.get(name, b"")):
                    return refuse(name + " changed beyond version lines")
        index_modes = {}
        if staged:
            index = _run(["git", "ls-files", "--stage", "--full-name", "-z", "--", "."], cwd=canonical, binary=True)
            if index.returncode:
                return refuse("staged source modes unavailable")
            for row in index.stdout.split(b"\0"):
                if row:
                    metadata, name = row.decode().split("\t", 1)
                    mode, _, stage = metadata.split()
                    if stage != "0":
                        return refuse("unmerged canonical source index")
                    index_modes[name.removeprefix(prefix)] = mode
        for name in changed & projected:
            if staged and index_modes.get(name) != "100644":
                return refuse("terminal projection index mode must be non-executable regular")
            file = canonical / name
            if not file.is_file() or file.is_symlink() or stat.S_IMODE(file.stat().st_mode) & 0o111:
                return refuse("terminal projection requires regular non-executable files")
        mechanical_sources = _mechanical_sources(canonical, current, changed - projected, index_modes if staged else None)
        if mechanical_sources and not execution_context and not _mechanical_qualification_valid(canonical, path, record, mechanical_sources, projected):
            return refuse("mechanical projection requires native subset proof from --qualify")
        manifest = json.loads((canonical / "release-manifest.json").read_text())
        _qualified_gate_check(canonical, _producer_gates or _validation_evidence(canonical, path, record), projected, changed - projected, staged=staged)
        return {"reusable": True, "reason": "native qualification with bounded terminal/mechanical projection",
                "record": path.name, "commit": commit, "changed_paths": sorted(changed),
                "mechanical_sources": mechanical_sources, "projection_paths": sorted(projected)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SyntaxError) as exc:
        return refuse("native qualification unavailable: " + str(exc))

def require_completion_qualification(spec_path: Path, status: str = "done", *, staged: bool = False,
                                     waiver: str | None = None, formal_only: str | None = None) -> dict | None:
    """Refuse Done without a current native qualification.

    SPEC-NS-KIT-336: ``waiver`` is None for every existing caller, whose decisions
    are unchanged. The durable transition boundary passes ``'admit'`` and the
    commit check ``'record'``; then, and only when the gate refuses and the spec
    has a recorded owner waiver, the waiver decides (see
    ``completion_admission``) and a waived admission is returned instead of None.
    Requesting a mode is not an admission: only a valid owner record admits.

    SPEC-NS-KIT-343-002: ``formal_only`` is None for every existing caller. The durable
    transition passes 'admit', the terminal commit helper 'record'; then, when the
    gate refuses and the spec has formal-only records, the FormalOnly branch decides
    first (see _completion_formal_only_admission) and a formal_only admission is
    returned. Without formal-only records the refusal is unchanged byte for byte.
    """
    if status != "done":
        return
    candidate = Path(spec_path).absolute().parent.parent
    canonical = candidate if candidate.name == "canonical" else None
    try:
        canonical = canonical_source_for_spec(spec_path)
        if canonical is None:
            return
        data = _qualification_frontmatter(Path(spec_path).read_bytes())
        target = Path(spec_path).absolute().relative_to(canonical).as_posix()
        if not _qualification_required(canonical, target, Path(spec_path).read_bytes()):
            return
        targets = {target} if data.get("status") == "done" else set()
        decision = evaluate_qualification(canonical, targets=targets, staged=staged)
    except (ValueError, OSError) as exc:
        if canonical is not None:
            _observe_completion_qualification(canonical, {"reusable": False, "reason": str(exc)},
                                                     target=Path(spec_path).name, staged=staged)
        _qualification_refuse(str(exc))
    _observe_completion_qualification(canonical, decision, target=target, staged=staged)
    if not decision["reusable"]:
        formal_problem = None
        if formal_only is not None:
            try:
                admission, formal_problem = _completion_formal_only_admission(
                    canonical, Path(spec_path), data, mode=formal_only, staged=staged)
            except (ValueError, OSError) as exc:
                admission, formal_problem = None, "formal_only_unavailable: " + str(exc)
            if admission is not None:
                return admission
        if waiver is not None:
            admission = _completion_waiver_admission(canonical, Path(spec_path), data, targets, decision,
                                                     mode=waiver, staged=staged)
            if admission is not None:
                return admission
        _qualification_refuse(decision["reason"] + (f"; formal-only admission refused: {formal_problem}"
                                                    if formal_problem else ""))

def resolve_completion_spec(repo: Path, identifier: str) -> Path | None:
    """Resolve the exact canonical owner; ordinary installed apps stay unchanged."""
    repo = Path(repo).resolve()
    top = _run(['git','rev-parse','--show-toplevel'],cwd=repo)
    if top.returncode: _qualification_refuse('terminal repository identity unavailable')
    canonical = Path(top.stdout.strip())/'canonical'
    if canonical_source_for_spec(canonical/'specs/_qualification-source.md') is None:
        return None
    if not isinstance(identifier,str) or not re.fullmatch(r'(?:SPEC|BUG|NFR|QUESTIONS)-[A-Z0-9][A-Z0-9-]{0,190}',identifier):
        _qualification_refuse('terminal spec identifier is invalid')
    matches = []
    for path in sorted((canonical/'specs').glob(identifier+'*.md')):
        if path.name != identifier+'.md' and not path.name.startswith(identifier+'-'): continue
        if path.is_symlink(): _qualification_refuse('terminal spec owner is symlinked')
        data = _qualification_frontmatter(path.read_bytes())
        if data.get('id') == identifier: matches.append(path)
    if len(matches) != 1: _qualification_refuse('terminal spec owner missing or ambiguous')
    return matches[0]

def check_staged_completion(repo: Path, terminal_spec_id: str | None = None) -> None:
    """Check every staged Done plus an explicit terminal subject, deduplicated."""
    repo = Path(repo).resolve()
    top = _run(['git','rev-parse','--show-toplevel'],cwd=repo)
    if top.returncode: _qualification_refuse('terminal repository identity unavailable')
    repo = Path(top.stdout.strip()); canonical = repo/'canonical'
    names = _run(['git','diff','--cached','--name-only','-z','--no-renames','--diff-filter=ACM','--','canonical/specs'],cwd=repo,binary=True)
    if names.returncode: _qualification_refuse('staged canonical spec inventory unavailable')
    selected = {raw.decode() for raw in names.stdout.split(b'\0') if raw}
    explicit = resolve_completion_spec(repo,terminal_spec_id) if terminal_spec_id is not None else None
    explicit_name = explicit.relative_to(repo).as_posix() if explicit else None
    if explicit_name: selected.add(explicit_name)
    for name in sorted(selected):
        blob = _run(['git','show',':'+name],cwd=repo,binary=True)
        if blob.returncode: _qualification_refuse('staged spec unavailable')
        try:
            data = _qualification_frontmatter(blob.stdout);relative = name.removeprefix('canonical/')
            if canonical_source_for_spec(repo/name) is None: continue
            if ((data.get('status') == 'done' or name == explicit_name)
                    and _qualification_required(canonical,relative,blob.stdout)):
                canonical_source_for_spec(repo/name)
                decision = evaluate_qualification(canonical,
                    targets={relative} if data.get('status') == 'done' else set(),staged=True)
            else: continue
        except ValueError as exc:
            _observe_completion_qualification(canonical,{'reusable':False,'reason':str(exc)},target=name,staged=True)
            _qualification_refuse(str(exc))
        _observe_completion_qualification(canonical,decision,target=relative,staged=True)
        if not decision['reusable']:
            # SPEC-NS-KIT-343-002: the commit of a durable formal_only Done of this same
            # candidate (staged content classified too). No formal-only record: unchanged.
            formal_problem = None
            if data.get('status') == 'done':
                try:
                    formal, formal_problem = _completion_formal_only_admission(
                        canonical, repo/name, data, mode='record', staged=True)
                except (ValueError, OSError) as exc:
                    formal, formal_problem = None, 'formal_only_unavailable: ' + str(exc)
                if formal is not None:
                    continue
            # SPEC-NS-KIT-336: the commit of a transition already admitted by an owner
            # waiver (consumed, same HEAD, same refusal). No recorded waiver: unchanged.
            # The refusal is re-read from the working tree, as the waiver bound it and
            # the transition re-checked it; the staged view adds only index-state noise.
            if data.get('status') == 'done' and _completion_waiver_admission(
                    canonical,repo/name,data,{relative},decision,mode='record',staged=False) is not None:
                continue
            _qualification_refuse(decision['reason'] + (f'; formal-only admission refused: {formal_problem}'
                                                        if formal_problem else ''))

# --- SPEC-NS-KIT-336: owner-recorded completion waiver ---------------------------
# The decision below transcribes formal/completion_waiver/oracle.py (SPEC-NS-KIT-336-001)
# and is pinned to it over the oracle's whole finite domain by
# tests/test_completion_waiver.py. A waiver is an indexed 'decision' artifact
# written only by record_completion_waiver; consumption is an exclusive-create
# artifact plus a store-owned marker on the waived Done checkpoint.

COMPLETION_WAIVER_PREFIX = "completion-waiver-"
COMPLETION_WAIVER_CONSUMED_PREFIX = "completion-waiver-consumed-"
_OWNER_IDENTITY = re.compile(r"human:\S(?:[^\n\r|]*\S)?")
_FOLLOW_UP_ID = re.compile(r"(?:SPEC|BUG|NFR)-[A-Z0-9][A-Z0-9-]{0,190}")
_WAIVER_FIELDS = frozenset({"schema_version", "gate", "spec_id", "canonical_commit", "refusal_reason",
                            "refusal_sha256", "owner", "recorded_at", "scope_note", "follow_up"})


@dataclass(frozen=True)
class CompletionAdmission:
    kind: str  # 'qualified' | 'exempt' | 'formal_only' | 'waived' | 'refused'
    reason: str
    consumes_waiver: bool = False


def owner_identity_valid(value) -> bool:
    """The repository's declared-owner shape (`human:<name>`); not authentication."""
    return isinstance(value, str) and _OWNER_IDENTITY.fullmatch(value) is not None


def completion_refusal_sha256(reason: str) -> str:
    return hashlib.sha256(reason.encode("utf-8")).hexdigest()


def completion_waiver_problem(*, spec_id: str, commit: str, refusal_sha256: str | None, waiver) -> str | None:
    """None when ``waiver`` may admit this Done; else the refusal code (oracle order)."""
    if waiver is None:
        return "no_waiver"
    if waiver.get("spec_id") != spec_id:
        return "waiver_other_spec"
    if waiver.get("canonical_commit") != commit:
        return "waiver_other_commit"
    if refusal_sha256 is None or waiver.get("refusal_sha256") != refusal_sha256:
        return "waiver_refusal_changed"
    if not owner_identity_valid(waiver.get("owner")):
        return "waiver_not_owner"
    if not waiver.get("follow_up"):
        return "waiver_without_follow_up"
    if waiver.get("consumed") is not False:
        return "waiver_already_used"
    return None


def completion_admission(*, input_valid: bool, existing_pass: bool, release_impact: bool, qualified: bool,
                         spec_id: str, commit: str, refusal_sha256: str | None, waiver,
                         formal_only: dict | None = None) -> CompletionAdmission:
    """The completion decision: qualified, exempt, formal-only, waived by a valid owner record, or refused.

    The gate's existing input, acceptance, classification and qualification
    checks keep their order and precedence; a waiver is consulted only for a
    refused release-impact Done and is consumed by exactly that transition.
    SPEC-NS-KIT-343-002: ``formal_only`` ({'classification', 'records'}) is None for
    every existing caller, whose decisions are unchanged; when given, the FormalOnly
    branch (oracle order) precedes the waiver and never consumes it.
    """
    if not input_valid:
        return CompletionAdmission("refused", "invalid_input")
    if not existing_pass:
        return CompletionAdmission("refused", "existing_guard")
    if not release_impact:
        return CompletionAdmission("exempt", "not_release_impact")
    if qualified:
        return CompletionAdmission("qualified", "current_qualification")
    if formal_only is not None and formal_only_applies(formal_only["classification"], formal_only["records"]):
        return CompletionAdmission("formal_only", "formal_only_records")
    problem = completion_waiver_problem(spec_id=spec_id, commit=commit, refusal_sha256=refusal_sha256, waiver=waiver)
    if problem is not None:
        return CompletionAdmission("refused", problem)
    return CompletionAdmission("waived", "owner_waiver", consumes_waiver=True)


def _utc_stamp() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _canonical_head(canonical: Path) -> str:
    head = _run(["git", "rev-parse", "HEAD"], cwd=canonical)
    if head.returncode or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head.stdout.strip()):
        raise ValueError("canonical commit unavailable")
    return head.stdout.strip()


def _follow_up_resolves(spec_path: Path, spec_id: str, follow_up) -> bool:
    """The follow-up names another spec that exists beside this one."""
    if not isinstance(follow_up, str) or not _FOLLOW_UP_ID.fullmatch(follow_up) or follow_up == spec_id:
        return False
    for path in sorted(Path(spec_path).parent.glob(follow_up + "*.md")):
        if path.name != follow_up + ".md" and not path.name.startswith(follow_up + "-"):
            continue
        try:
            if not path.is_symlink() and _qualification_frontmatter(path.read_bytes()).get("id") == follow_up:
                return True
        except (OSError, ValueError):
            continue
    return False


def _hide_waiver_index_entries(current, spec_id: str, canonical: Path) -> None:
    """Present the spec's artifact index without its completion-waiver entries (waiver mode only).

    An index that differs from HEAD only by waiver entries is presented as HEAD's
    exact bytes; otherwise it is re-serialized as spec_artifacts writes it.
    """
    name = f"reports/{spec_id}/artifacts/index.json"
    if name not in current:
        return
    try:
        data = json.loads(current[name])
        entries = [entry for entry in data["entries"] if not str((entry or {}).get("path", "")).rsplit("/", 1)[-1]
                   .startswith(COMPLETION_WAIVER_PREFIX)]
    except (ValueError, KeyError, TypeError, AttributeError):
        return  # an unreadable index is judged by the ordinary rules
    if len(entries) != len(data["entries"]):
        hidden = {**data, "entries": entries}
        prefix = _run(["git", "rev-parse", "--show-prefix"], cwd=canonical).stdout.strip()
        head = _run(["git", "show", "HEAD:" + prefix + name], cwd=canonical, binary=True)
        try:
            same = head.returncode == 0 and json.loads(head.stdout) == hidden
        except ValueError:
            same = False
        current[name] = head.stdout if same else (json.dumps(hidden, indent=2) + "\n").encode()


def _waiver_refusal(canonical: Path, spec_id: str, targets: set[str], *, staged: bool) -> str | None:
    """The refusal a waiver binds: deterministic and independent of the spec's own artifact records."""
    decision = evaluate_qualification(canonical, targets=targets, staged=staged, _waiver_spec_id=spec_id)
    return None if decision["reusable"] else str(decision["reason"])


def _consumption_name(waiver_id: str) -> str:
    return COMPLETION_WAIVER_CONSUMED_PREFIX + waiver_id[:16] + ".json"


def _consumption_valid(reports: Path, spec_id: str, waiver_id: str) -> bool:
    """An indexed, well-formed consumption record of exactly this waiver (commit check only)."""
    import spec_artifacts
    try:
        payload = json.loads(spec_artifacts.read_indexed_artifact(
            reports, spec_id, "artifacts/" + _consumption_name(waiver_id))["content"])
        body = payload["completion_waiver_consumption"]
        return (payload.get("kind") == "spec_artifact" and payload.get("type") == "decision"
                and payload.get("spec_id") == spec_id and body.get("waiver_id") == waiver_id
                and body.get("admission") == "waived" and body.get("schema_version") == 1)
    except (spec_artifacts.ArtifactReadError, ValueError, KeyError, TypeError, AttributeError):
        return False


WAIVED_TRANSITION_EVIDENCE = "completion-admission: waived (owner waiver, not qualified)"


def _waived_transition_problem(spec_path: Path, spec_id: str, waiver_id: str) -> str | None:
    """Commit check: this waiver was consumed by an actual durable waived Done transition.

    A consumption record alone is not enough (any writer can add a file). The
    store's latest checkpoint must be Done with the gate-written marker for this
    waiver and its consumption record, the consumption record must name that
    checkpoint's run, and the native status-transition artifact of that run must
    list the waived admission. No store database is ever created here.
    """
    import spec_artifacts
    import status_store
    specs_dir = Path(spec_path).resolve().parent
    consumption = "artifacts/" + _consumption_name(waiver_id)
    try:
        if not Path(status_store.default_db_path_for_specs_dir(specs_dir)).is_file():
            return "waiver_transition_not_recorded"
        state = status_store.StatusStore.for_specs_dir(specs_dir).get_state(spec_id)
    except Exception:  # an unavailable store never admits
        return "waiver_transition_not_recorded"
    marker = ((state or {}).get("payload") or {}).get("completion_admission") or {}
    if (not state or state.get("status") != "done" or not state.get("run_id") or marker.get("kind") != "waived"
            or marker.get("waiver_id") != waiver_id or marker.get("consumption_artifact") != consumption):
        return "waiver_transition_not_recorded"
    reports = spec_artifacts.reports_root_for_spec_path(Path(spec_path))
    try:
        body = json.loads(spec_artifacts.read_indexed_artifact(reports, spec_id, consumption)["content"])
        if body["completion_waiver_consumption"].get("run_id") != state["run_id"]:
            return "waiver_transition_not_recorded"
    except (spec_artifacts.ArtifactReadError, ValueError, KeyError, TypeError, AttributeError):
        return "waiver_transition_not_recorded"
    for entry in reversed(spec_artifacts.read_index(reports, spec_id)):
        if not isinstance(entry, dict) or entry.get("type") != "status-transition":
            continue
        try:
            content = json.loads(spec_artifacts.read_indexed_artifact(reports, spec_id, entry.get("path"))["content"])
        except (spec_artifacts.ArtifactReadError, ValueError, TypeError):
            continue
        evidence = content.get("evidence") if isinstance(content, dict) else None
        if (isinstance(evidence, list) and content.get("to") == "done" and content.get("run_id") == state["run_id"]
                and WAIVED_TRANSITION_EVIDENCE in evidence and f"reports/{spec_id}/{consumption}" in evidence):
            return None
    return "waiver_transition_artifact_missing"


def _latest_completion_waiver(spec_path: Path, spec_id: str) -> tuple[dict | None, str | None]:
    """The newest indexed owner waiver as a decision view, or (None, None) when none was recorded.

    A malformed newest record never falls back to an older one: it is returned
    as an unusable view (no owner), so the gate refuses rather than guessing.
    """
    import spec_artifacts
    reports = spec_artifacts.reports_root_for_spec_path(Path(spec_path))
    for entry in reversed(spec_artifacts.read_index(reports, spec_id)):
        if not isinstance(entry, dict) or entry.get("type") != "decision":
            continue
        relative = str(entry.get("path", ""))
        name = relative.rsplit("/", 1)[-1]
        if not name.startswith(COMPLETION_WAIVER_PREFIX) or name.startswith(COMPLETION_WAIVER_CONSUMED_PREFIX):
            continue
        unusable = {"spec_id": spec_id, "malformed": True}
        try:
            payload = json.loads(spec_artifacts.read_indexed_artifact(reports, spec_id, relative)["content"])
        except (spec_artifacts.ArtifactReadError, ValueError, KeyError, TypeError):
            return unusable, relative
        record = payload.get("completion_waiver") if isinstance(payload, dict) else None
        if (not isinstance(record, dict) or set(record) != _WAIVER_FIELDS or record.get("schema_version") != 1
                or record.get("gate") != QUALIFICATION_REFUSAL or not isinstance(record.get("refusal_reason"), str)
                or record.get("refusal_sha256") != completion_refusal_sha256(record["refusal_reason"])
                or payload.get("kind") != "spec_artifact" or payload.get("type") != "decision"
                or payload.get("waiver_id") != hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
                or name != COMPLETION_WAIVER_PREFIX + payload["waiver_id"][:16] + ".json"):
            return unusable, relative
        owner = record["owner"]
        if payload.get("actor") != owner or entry.get("actor") != owner:
            owner = None  # the indexed author must be the recorded owner
        waiver_id = payload["waiver_id"]
        consumed = os.path.lexists(spec_artifacts.artifacts_dir(reports, spec_id) / _consumption_name(waiver_id))
        return {"consumption_valid": consumed and _consumption_valid(reports, spec_id, waiver_id),
                "spec_id": record["spec_id"] if payload.get("spec_id") == record["spec_id"] else None,
                "canonical_commit": record["canonical_commit"], "refusal_sha256": record["refusal_sha256"],
                "owner": owner, "consumed": consumed, "waiver_id": waiver_id, "artifact": relative,
                "follow_up": record["follow_up"] if _follow_up_resolves(spec_path, spec_id, record["follow_up"]) else None,
                "recorded_follow_up": record["follow_up"], "refusal_reason": record["refusal_reason"]}, relative
    return None, None


def _completion_waiver_admission(canonical: Path, spec_path: Path, data: dict, targets: set[str], decision: dict,
                                 *, mode: str, staged: bool) -> dict | None:
    """Decide a refused release-impact Done against the spec's recorded owner waiver.

    Returns None when no waiver was recorded (the caller raises its original
    refusal, byte-for-byte). 'admit' (a new durable transition) needs an
    unconsumed waiver; 'record' (committing that transition) needs the waiver
    that transition consumed. Both need the same spec, HEAD and current refusal.
    """
    if mode not in {"admit", "record"}:
        raise ValueError("completion waiver mode must be admit or record")
    spec_id = str(data.get("id") or "")
    view, relative = _latest_completion_waiver(spec_path, spec_id)
    if relative is None:
        return None
    reason = _waiver_refusal(canonical, spec_id, targets, staged=staged)
    digest = None if reason is None else completion_refusal_sha256(reason)
    head = _canonical_head(canonical)
    problem = None
    if mode == "record" and view is not None and not view.get("malformed"):
        if view["consumed"] is True and view["consumption_valid"]:
            # Its own durable waived transition consumed it; this commit records that Done.
            problem = _waived_transition_problem(spec_path, spec_id, view["waiver_id"])
            view = {**view, "consumed": False}
        else:
            problem = "waiver_not_consumed_by_transition"
    if view is not None and view.get("malformed"):
        problem = "waiver_malformed"
    if problem is None:
        result = completion_admission(input_valid=True, existing_pass=True, release_impact=True, qualified=False,
                                      spec_id=spec_id, commit=head, refusal_sha256=digest, waiver=view)
        if result.kind == "waived" and result.consumes_waiver:
            return {"kind": "waived", "mode": mode, "spec_id": spec_id, "spec_path": str(Path(spec_path).absolute()),
                    "waiver_id": view["waiver_id"],
                    "waiver_artifact": view["artifact"], "consumption_artifact": "artifacts/" + _consumption_name(view["waiver_id"]),
                    "owner": view["owner"], "follow_up": view["follow_up"], "canonical_commit": head,
                    "refusal_reason": reason, "refusal_sha256": digest}
        problem = result.reason
    _qualification_refuse(f"{decision['reason']}; owner waiver {relative} refused: {problem}")


def record_completion_waiver(spec_path: Path, *, owner: str, follow_up: str, scope_note: str,
                             recorded_at: str | None = None) -> dict:
    """Owner-facing entrypoint: record one waiver for the gate's current refusal.

    Binds the spec, the current canonical HEAD and the exact current refusal
    (reason and SHA-256). Refuses a non-owner author, a missing or unknown
    follow-up spec, a non-canonical or release-exempt spec and a gate that
    currently admits. The record is an indexed decision artifact; it admits one
    later Done transition at the same HEAD while the refusal is unchanged.
    """
    import spec_artifacts
    if not owner_identity_valid(owner):
        raise ValueError("completion waiver refused: the author must be the owner (human:<name>); "
                         "a worker, verifier or coordinator cannot record a waiver")
    spec_path = Path(spec_path).absolute()
    data = _qualification_frontmatter(spec_path.read_bytes())
    spec_id = data.get("id")
    if not isinstance(spec_id, str) or not spec_id:
        raise ValueError("completion waiver refused: spec identity required")
    if not isinstance(scope_note, str) or not scope_note.strip() or len(scope_note) > 1000 \
            or any(character in scope_note for character in "\r\n"):
        raise ValueError("completion waiver refused: a single-line scope note is required")
    if not _follow_up_resolves(spec_path, spec_id, follow_up):
        raise ValueError("completion waiver refused: the follow-up must name another existing spec")
    canonical = canonical_source_for_spec(spec_path)
    if canonical is None:
        raise ValueError("completion waiver refused: not a canonical source spec; the completion gate does not apply")
    target = spec_path.relative_to(canonical).as_posix()
    if not _qualification_required(canonical, target, spec_path.read_bytes()):
        raise ValueError("completion waiver refused: the spec is release-exempt; the gate admits it without a waiver")
    head = _canonical_head(canonical)
    reason = _waiver_refusal(canonical, spec_id, {target} if data.get("status") == "done" else set(), staged=False)
    if reason is None:
        raise ValueError("completion waiver refused: the current native qualification passes; no waiver is needed")
    stamp = recorded_at or _utc_stamp()
    record = {"schema_version": 1, "gate": QUALIFICATION_REFUSAL, "spec_id": spec_id, "canonical_commit": head,
              "refusal_reason": reason, "refusal_sha256": completion_refusal_sha256(reason), "owner": owner,
              "recorded_at": stamp, "scope_note": scope_note.strip(), "follow_up": follow_up}
    waiver_id = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
    reports = spec_artifacts.reports_root_for_spec_path(spec_path)
    if os.path.lexists(spec_artifacts.artifacts_dir(reports, spec_id) / (COMPLETION_WAIVER_PREFIX + waiver_id[:16] + ".json")):
        raise ValueError("completion waiver refused: an identical waiver record already exists")
    entry = spec_artifacts.write_artifact(
        reports, spec_id, type="decision", actor=owner, created=stamp,
        summary=f"completion waiver by {owner}: Done without native qualification; follow-up {follow_up}",
        content={"waiver_id": waiver_id, "completion_waiver": record},
        filename=COMPLETION_WAIVER_PREFIX + waiver_id[:16])
    return {"artifact": entry["path"], "waiver_id": waiver_id, **record}


def consume_completion_waiver(spec_path: Path, admission: dict, *, run_id: str, actor: str) -> dict:
    """Consume a waived admission exactly once (exclusive create), retained as an indexed decision.

    Called by the durable status boundary inside its checkpoint transaction. An
    existing consumption record refuses: a waiver never admits a second Done.
    """
    import spec_artifacts
    if not isinstance(admission, dict) or admission.get("kind") != "waived" or admission.get("mode") != "admit":
        raise ValueError("completion waiver consumption requires a waived admission")
    spec_id = admission["spec_id"]
    reports = spec_artifacts.reports_root_for_spec_path(Path(spec_path))
    if spec_artifacts._symlinked_index_component(reports, spec_id):
        raise ValueError("completion waiver consumption refused: symlinked artifact location")
    directory = spec_artifacts.artifacts_dir(reports, spec_id)
    name = _consumption_name(admission["waiver_id"])
    created = _utc_stamp()
    summary = (f"completion admission waived (not qualified) by owner waiver {admission['waiver_id'][:16]}; "
               f"follow-up {admission['follow_up']}")
    payload = {"kind": "spec_artifact", "schema_version": 1, "spec_id": spec_id, "type": "decision",
               "created": created, "actor": actor, "summary": summary,
               "completion_waiver_consumption": {
                   "schema_version": 1, "admission": "waived", "waiver_id": admission["waiver_id"],
                   "waiver_artifact": admission["waiver_artifact"], "run_id": run_id,
                   "canonical_commit": admission["canonical_commit"], "refusal_sha256": admission["refusal_sha256"],
                   "owner": admission["owner"], "follow_up": admission["follow_up"]}}
    try:
        descriptor = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    except FileExistsError:
        _qualification_refuse(f"{admission['refusal_reason']}; owner waiver {admission['waiver_artifact']} refused: waiver_already_used")
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    spec_artifacts._append_index_entry(reports, spec_id, {"type": "decision", "created": created, "actor": actor,
                                                          "summary": summary, "path": "artifacts/" + name})
    return {"consumption_artifact": "artifacts/" + name}


# --- SPEC-NS-KIT-343-002: formal-tooling-only completion admission ------------------
# Owner decision D2: a release-impact change whose WHOLE delivered range touches no
# managed install file completes on three records bound to the exact candidate
# commit (the formal tests, the affected proofs' ordinary readers over Oracle
# evidence, an independent verifier) instead of the canonical qualification. The
# decision transcribes formal/completion_formal_only/oracle.py (SPEC-NS-KIT-343-002-001)
# and is pinned to it by tests/test_completion_policy_formal_only.py. The classifier
# is computed from Git here; no record, frontmatter field or caller states it.
# G-B4: formal sources stay in _qualification_binding, so a formal-only Done after a
# canonical seal leaves that seal stale and the next managed-change Done re-qualifies.

FORMAL_ONLY_PREFIX = "completion-formal-only-"
FORMAL_ONLY_RECORDS = ("tests", "readers", "verifier")
# Uncommitted paths a Done may carry beside the candidate: lifecycle bookkeeping only.
FORMAL_ONLY_BOOKKEEPING = ("canonical/specs/", "canonical/reports/", "canonical/metrics/")
FORMAL_ONLY_TRANSITION_EVIDENCE = ("completion-admission: formal_only (formal tests, affected readers, "
                                   "independent verifier; not qualified)")
FORMAL_ONLY_VERDICT = "verifier-verdict.json"
# Reader kinds of proof_refresh.current_packets whose evidence the Oracle queue produced.
_ORACLE_PACKET_KINDS = frozenset({"leaf", "campaign", "queue-native"})
FORMAL_ONLY_UNCLASSIFIED = {"classified": False, "examined": frozenset(), "outside": False, "managed": ()}


def formal_only_records_complete(records: dict) -> bool:
    """All three: tests passed, every affected reader passed over Oracle evidence, verifier passed."""
    return (records.get("tests") is True and records.get("readers") == "oracle"
            and records.get("verifier") is True)


def formal_only_applies(classification: dict, records: dict) -> bool:
    """A trusted whole-range classification found every path outside the managed files, and all three records."""
    return bool(classification.get("classified") and classification.get("outside")
                and formal_only_records_complete(records))


def _formal_only_git(root: Path, *args: str) -> list[str]:
    result = _run(["git", *args], cwd=root, binary=True)
    if result.returncode:
        raise ValueError("formal-only classification: git " + args[0] + " unavailable")
    return [raw.decode() for raw in result.stdout.split(b"\0") if raw]


def _formal_only_range_commits(root: Path, base: str, head: str) -> list[str]:
    """Every commit of the delivered range base..head, oldest first (side branches included)."""
    result = _run(["git", "rev-list", "--reverse", base + ".." + head], cwd=root)
    if result.returncode:
        raise ValueError("formal-only classification: delivered range unavailable")
    return result.stdout.split()


def _formal_only_commit_changes(root: Path, commit: str) -> list[tuple[str | None, set[str]]]:
    """(parent, changed paths) against EVERY parent of one commit. --no-renames reports both sides
    of a rename or copy; a merge is diffed against each parent (no history simplification), so
    whatever it brings in from any side is classified too. A root commit has parent None."""
    parents = _run(["git", "rev-list", "--parents", "-n", "1", commit], cwd=root)
    if parents.returncode:
        raise ValueError("formal-only classification: commit unavailable")
    tree = ["diff-tree", "-r", "--no-renames", "--no-commit-id", "--name-only", "-z"]
    listed = parents.stdout.split()[1:]
    if not listed:
        return [(None, set(_formal_only_git(root, *tree, "--root", commit)))]
    return [(parent, set(_formal_only_git(root, *tree, parent, commit))) for parent in listed]


def _formal_only_commit_paths(root: Path, commit: str) -> set[str]:
    """Every path one commit changes against any of its parents."""
    return set().union(*(paths for _, paths in _formal_only_commit_changes(root, commit)))


def _formal_only_blob(root: Path, revision: str | None, path: str) -> bytes | None:
    """One file at a revision (None: the working tree, ':' the index); None when absent."""
    if revision is None:
        target = Path(root) / path
        return None if target.is_symlink() or not target.is_file() else target.read_bytes()
    shown = _run(["git", "show", (revision + ":" if revision != ":" else ":") + path], cwd=root, binary=True)
    return None if shown.returncode else shown.stdout


FORMAL_ONLY_CATALOG = "canonical/domain-dependencies.json"
FORMAL_ONLY_MANIFEST = "canonical/release-manifest.json"
_CATALOG_ROW_LISTS = (("domains", "inputs"), ("suites", "test_modules"))


def _formal_only_mode(root: Path, revision: str | None, path: str) -> str | None:
    """Git file mode of one path at a revision (None: the working tree, ':' the index)."""
    if revision is None:
        target = Path(root) / path
        if target.is_symlink() or not target.is_file():
            return None
        return "100755" if target.stat().st_mode & 0o111 else "100644"
    command = (["ls-files", "-s", "-z", "--", path] if revision == ":" else ["ls-tree", "-z", revision, "--", path])
    rows = _run(["git", *command], cwd=root, binary=True)
    entries = [row for row in rows.stdout.split(b"\0") if row] if rows.returncode == 0 else []
    return entries[0].decode().split()[0] if len(entries) == 1 else None


def _formal_only_row_path_managed(path, managed) -> bool:
    """A catalog row that is not a plain repository path, or that names a managed file in any
    spelling or case, counts as managed (owner decision 2026-11-30 (a), verifier round 2 F6)."""
    if not isinstance(path, str) or not path or "\\" in path or path.startswith(("/", "./", "../")) \
            or posixpath.normpath(path) != path or ".." in path.split("/"):
        return True
    folded = path.casefold()  # normpath above already refuses a trailing slash
    return any(folded == item.casefold() or item.casefold().startswith(folded + "/") for item in managed)


def _formal_only_catalog_rows_only(old: bytes, new: bytes, managed) -> bool:
    """Owner decision 2026-11-30 (a): a catalog edit is lifecycle-only when it solely adds or
    removes rows (domain inputs, suite test modules) for non-managed paths and changes nothing else.
    The new catalog must keep its canonical serialization and sorted, unique rows; an unchanged row
    list must stay byte-for-byte the same (no reordering or duplication)."""
    try:
        before, after = json.loads(old), json.loads(new)
    except (ValueError, UnicodeError):
        return False
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    if new.decode("utf-8", "replace") != json.dumps(after, indent=2) + "\n":
        return False

    def split(data):
        skeleton, rows = copy.deepcopy(data), {}
        for group, field in _CATALOG_ROW_LISTS:
            entries = skeleton.get(group)
            if not isinstance(entries, dict):
                continue
            for name, entry in entries.items():
                if isinstance(entry, dict) and field in entry:
                    rows[(group, name)] = entry[field]
                    entry[field] = None
        return skeleton, rows
    old_skeleton, old_rows = split(before)
    new_skeleton, new_rows = split(after)
    if old_skeleton != new_skeleton or set(old_rows) != set(new_rows):
        return False
    for key in old_rows:
        first, second = old_rows[key], new_rows[key]
        if not isinstance(first, list) or not isinstance(second, list) \
                or not all(isinstance(item, str) for item in (*first, *second)):
            return False
        if first == second:
            continue
        if second != sorted(set(second)):
            return False
        if any(_formal_only_row_path_managed(path, managed) for path in set(first) ^ set(second)):
            return False
    return True


def _formal_only_manifest_reseal_only(root: Path, revision: str | None, old: bytes, new: bytes) -> bool:
    """Owner decision 2026-11-30 (a): a manifest edit is lifecycle-only when it is a pure reseal:
    the same files (path, mode, order) and metadata; only file hashes, the fingerprint and the
    source-cut changelog hash change. Every file hash must equal that file's actual bytes at the
    same revision, the fingerprint must equal its recomputation (release.build_manifest_from_payload's
    rule) and the manifest keeps its canonical serialization. A changed hash of a managed file is
    caught by that file's own path."""
    try:
        before, after = json.loads(old), json.loads(new)
    except (ValueError, UnicodeError):
        return False

    def skeleton(data):
        if not isinstance(data, dict) or not isinstance(data.get("files"), list) \
                or not all(isinstance(entry, dict) for entry in data["files"]):
            return None
        value = copy.deepcopy(data)
        value.pop("fingerprint", None)
        value["files"] = [{key: item for key, item in entry.items() if key != "sha256"} for entry in value["files"]]
        if isinstance(value.get("source_cut"), dict):
            value["source_cut"].pop("changelog_sha256", None)
        return value
    shape = skeleton(before)
    if shape is None or shape != skeleton(after):
        return False
    if new.decode("utf-8", "replace") != json.dumps(after, sort_keys=True, indent=2) + "\n":
        return False
    current = {key: value for key, value in after.items() if key != "fingerprint"}
    if after.get("fingerprint") != hashlib.sha256(
            json.dumps(current, sort_keys=True, separators=(",", ":")).encode()).hexdigest():
        return False
    source_cut = after.get("source_cut")
    if isinstance(source_cut, dict) and "changelog_sha256" in source_cut:
        changelog = _formal_only_blob(root, revision, "canonical/CHANGELOG.md")
        if changelog is None or hashlib.sha256(changelog).hexdigest() != source_cut["changelog_sha256"]:
            return False
    for entry in after["files"]:
        member = "canonical/" + str(entry.get("path"))
        body = _formal_only_blob(root, revision, member)
        if body is None or hashlib.sha256(body).hexdigest() != entry.get("sha256") \
                or (entry.get("executable") is True) != (_formal_only_mode(root, revision, member) == "100755"):
            return False
    return True


def _formal_only_lifecycle_only(root: Path, path: str, old_revision: str | None, new_revision: str | None,
                                managed) -> bool:
    """One edit of the catalog or manifest between two revisions is lifecycle-only (mode unchanged)."""
    if old_revision is None or path not in (FORMAL_ONLY_CATALOG, FORMAL_ONLY_MANIFEST):
        return False
    old, new = _formal_only_blob(root, old_revision, path), _formal_only_blob(root, new_revision, path)
    if old is None or new is None or _formal_only_mode(root, old_revision, path) != "100644" \
            or _formal_only_mode(root, new_revision, path) != "100644":
        return False
    if path == FORMAL_ONLY_CATALOG:
        return _formal_only_catalog_rows_only(old, new, managed)
    return _formal_only_manifest_reseal_only(root, new_revision, old, new)


def _formal_only_manifest_paths(root: Path, revision: str | None) -> set[str]:
    """Repository paths of one release-manifest.json 'files' set (None: the working tree, ':' the index)."""
    if revision is None:
        data = (root / "canonical/release-manifest.json").read_bytes()
    else:
        shown = _run(["git", "show", (revision + ":" if revision != ":" else ":") + "canonical/release-manifest.json"],
                     cwd=root, binary=True)
        if shown.returncode:
            raise ValueError("formal-only classification: release manifest unavailable at " + revision)
        data = shown.stdout
    try:
        return {"canonical/" + entry["path"] for entry in json.loads(data)["files"]}
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("formal-only classification: release manifest malformed") from exc


def _formal_only_managed_paths(root: Path, revisions: Iterable) -> frozenset:
    """The managed install files: the union over the range's manifests, so an in-range manifest
    edit can never shrink the set; the manifest itself is part of the payload description."""
    managed = {"canonical/release-manifest.json"}
    for revision in revisions:
        managed |= _formal_only_manifest_paths(root, revision)
    return frozenset(managed)


def _formal_only_uncommitted_paths(root: Path, *, staged: bool) -> set[str]:
    """What a Done would deliver beside the candidate commit: the index (commit check), or
    every tracked modification plus untracked files under formal/ and canonical/."""
    if staged:
        return set(_formal_only_git(root, "diff", "--cached", "--no-renames", "--name-only", "-z", "HEAD"))
    paths = set(_formal_only_git(root, "diff", "--no-renames", "--name-only", "-z", "HEAD"))
    paths |= set(_formal_only_git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", "formal", "canonical"))
    return paths


def formal_only_classification(root: Path, base: str, head: str, *, staged: bool = False,
                               uncommitted: bool = True) -> dict:
    """The trusted classifier over the WHOLE delivered range base..head (every commit, every path)."""
    root = Path(root)
    commits = _formal_only_range_commits(root, base, head)
    current = ":" if staged else None
    managed = _formal_only_managed_paths(root, (base, head, *([current] if uncommitted else [])))
    examined, managed_changes = set(), set()
    for commit in commits:
        for parent, paths in _formal_only_commit_changes(root, commit):
            examined |= paths
            for path in paths & managed:
                if not _formal_only_lifecycle_only(root, path, parent, commit, managed):
                    managed_changes.add(path)
    loose = set()
    if uncommitted:
        pending = _formal_only_uncommitted_paths(root, staged=staged)
        loose = {path for path in pending if not path.startswith(FORMAL_ONLY_BOOKKEEPING)
                 and not _formal_only_lifecycle_only(root, path, "HEAD", current, managed)}
        examined |= pending
        for path in pending & managed:
            if not _formal_only_lifecycle_only(root, path, "HEAD", current, managed):
                managed_changes.add(path)
    hits = sorted(managed_changes)
    return {"classified": True, "base": base, "head": head, "commits": commits, "examined": frozenset(examined),
            "outside": bool(commits) and not hits and not loose, "managed": tuple(hits),
            "uncommitted_outside_bookkeeping": tuple(sorted(loose))}


def formal_only_decision(*, input_valid: bool, existing_pass: bool, release_impact: bool, qualified: bool,
                         spec_id: str, commit: str, refusal_sha256: str | None, waiver,
                         root: Path, base: str | None, head: str, records: dict,
                         staged: bool = False) -> tuple[CompletionAdmission, dict]:
    """The completion decision with the FormalOnly branch: (admission, classification the gate used)."""
    classification = (formal_only_classification(root, base, head, staged=staged)
                      if release_impact and base is not None else dict(FORMAL_ONLY_UNCLASSIFIED))
    admission = completion_admission(input_valid=input_valid, existing_pass=existing_pass,
                                     release_impact=release_impact, qualified=qualified, spec_id=spec_id,
                                     commit=commit, refusal_sha256=refusal_sha256, waiver=waiver,
                                     formal_only={"classification": classification, "records": records})
    return admission, classification


def formal_only_range_base(canonical: Path, spec_path: Path, spec_id: str, head: str) -> str | None:
    """Where the delivered range starts, from the StatusStore only (never from Git-tracked files a
    worker can edit): the commit checked out when the spec's FIRST in_progress checkpoint was
    written, recorded by that transition itself (formal_only_range_start). It must be an ancestor of
    the candidate. None (fail closed) when the store, the checkpoint or the recorded start is
    missing (older specs) or unusable. Direct database forgery is residual (as SPEC-NS-KIT-336 F5)."""
    import status_store
    root = Path(canonical).resolve().parent
    specs_dir = Path(spec_path).resolve().parent
    try:
        if not Path(status_store.default_db_path_for_specs_dir(specs_dir)).is_file():
            return None
        history = status_store.StatusStore.for_specs_dir(specs_dir).get_state_history(spec_id)
    except Exception:  # an unavailable store never classifies
        return None
    started = [row for row in reversed(history or []) if row.get("status") == "in_progress"]
    if not started:
        return None
    recorded = ((started[0].get("payload") or {}).get("formal_only_range_start") or {})
    start = recorded.get("commit") if isinstance(recorded, dict) else None
    if not isinstance(start, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", start):
        return None
    if _run(["git", "merge-base", "--is-ancestor", start, head], cwd=root).returncode:
        return None
    return start


def _formal_module(root: Path, name: str):
    """Load the candidate's own formal/<name>.py under a root-unique module name."""
    import importlib.util
    path = Path(root) / "formal" / (name + ".py")
    if path.is_symlink() or not path.is_file():
        raise ValueError("formal-only readers: formal/" + name + ".py unavailable")
    key = "_ns_formal_only_" + hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16] + "_" + name
    if key in sys.modules:
        return sys.modules[key]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    spec = importlib.util.spec_from_file_location(key, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(key, None)
        raise
    return module


def _formal_only_declared_covers(entry: str, path: str) -> bool:
    if entry.endswith("/**"):
        return path.startswith(entry[:-2])
    return path == entry or path.startswith(entry.rstrip("/") + "/")


def formal_only_affected_packets(root: Path, examined) -> list[dict]:
    """Every current proof a delivered path stales: its family's declared scientific sources
    (formal/proof_refresh.py family_sources, the proof-identity inventory's per-family view)
    or its own packet. Historical packets are no current proof."""
    root = Path(root)
    refresh = _formal_module(root, "proof_refresh")
    affected = []
    for row in refresh.current_packets(root):
        if row.get("kind") == "historical":
            continue
        packet = str(row["packet"])
        directory = packet.rsplit("/", 1)[0] if packet.endswith(".json") else packet
        sources = set(refresh.family_sources(packet, row.get("producer"), row["kind"], root))
        if any(path == packet or path.startswith(directory + "/")
               or any(_formal_only_declared_covers(entry, path) for entry in sources) for path in examined):
            affected.append(row)
    return affected


def _formal_only_packet_oracle(root: Path, row: dict) -> bool:
    """Oracle-produced evidence: a queued leaf, a queue campaign or the queue-native family, or a
    portable export of a native packet that is itself an Oracle-queue leaf."""
    if row.get("kind") in _ORACLE_PACKET_KINDS:
        return True
    native = row.get("native_packet")
    if row.get("kind") != "export" or not isinstance(native, str) or not native:
        return False
    try:
        path = Path(root) / native
        return not path.is_symlink() and json.loads(path.read_text()).get("transport") == "oracle-queue"
    except (OSError, ValueError, AttributeError):
        return False


def _formal_only_packet_identity(root: Path, packet: str) -> str:
    """sha256 of the packet file, or of a packet directory's sorted (path, sha256) listing."""
    path = Path(root) / packet
    if path.is_symlink():
        raise ValueError("formal-only readers: symlinked packet " + packet)
    if path.is_file():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    if not path.is_dir():
        raise ValueError("formal-only readers: packet missing " + packet)
    listing = [(item.relative_to(path).as_posix(), hashlib.sha256(item.read_bytes()).hexdigest())
               for item in sorted(path.rglob("*")) if item.is_file() and "__pycache__" not in item.parts]
    return hashlib.sha256(json.dumps(listing).encode()).hexdigest()


def formal_only_test_selection(root: Path, head: str) -> list[dict]:
    """The formal tests at the candidate: canonical/tests/test_formal*.py (run from canonical/, as
    the canonical suite runs) and every formal/** test file, one run per directory (no basename
    collisions across directories)."""
    files = _formal_only_git(root, "ls-tree", "-r", "-z", "--name-only", head, "--", "canonical/tests", "formal")
    canonical_tests = sorted(name.removeprefix("canonical/") for name in files
                             if re.fullmatch(r"canonical/tests/test_formal[^/]*\.py", name))
    groups: dict[str, list[str]] = {}
    for name in files:
        base_name = name.rsplit("/", 1)[-1]
        if name.startswith("formal/") and re.fullmatch(r"test_[^/]*\.py|[^/]*_test\.py", base_name):
            groups.setdefault(name.rsplit("/", 1)[0], []).append(name)
    runs = [{"cwd": "canonical", "paths": canonical_tests}] if canonical_tests else []
    runs += [{"cwd": ".", "paths": sorted(paths)} for _, paths in sorted(groups.items())]
    return runs


def _formal_only_artifacts(spec_path: Path, spec_id: str) -> dict:
    """The newest indexed record of each kind: {kind: (artifact key, record or None)}."""
    import spec_artifacts
    reports = spec_artifacts.reports_root_for_spec_path(Path(spec_path))
    found = {}
    for entry in reversed(spec_artifacts.read_index(reports, spec_id)):
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("path", ""))
        name = key.rsplit("/", 1)[-1]
        for kind in FORMAL_ONLY_RECORDS:
            if kind in found or not name.startswith(FORMAL_ONLY_PREFIX + kind + "-"):
                continue
            try:
                payload = json.loads(spec_artifacts.read_indexed_artifact(reports, spec_id, key)["content"])
                record = payload.get("completion_formal_only") if isinstance(payload, dict) else None
                expected_type = "verifier" if kind == "verifier" else "validation-evidence"
                if (payload.get("kind") != "spec_artifact" or payload.get("type") != expected_type
                        or entry.get("type") != expected_type or payload.get("spec_id") != spec_id
                        or not isinstance(record, dict) or record.get("schema_version") != 1
                        or record.get("record") != kind or record.get("spec_id") != spec_id):
                    record = None
            except (spec_artifacts.ArtifactReadError, ValueError, KeyError, TypeError, AttributeError):
                record = None
            found[kind] = (key, record)
    return found


FORMAL_ONLY_TESTS_RECEIPTS = "formal-only-tests"
_GATE_ACCEPT = re.compile(r"^GATE:\s+accept\b", re.MULTILINE)


def _formal_only_test_argv(canonical: Path, spec_id: str, head: str, index: int, group: dict) -> tuple[list[str], str]:
    """(argv, receipt key) of one formal test run: the canonical suite's own runner and dependency
    set (release-manifest canonical_suite), rootdir pinned to the run directory, and a JUnit receipt
    kept under reports/<ID>/formal-only-tests/."""
    root = Path(canonical).resolve().parent
    suite = json.loads((Path(canonical) / "release-manifest.json").read_text())["canonical_suite"]
    receipt = f"{FORMAL_ONLY_TESTS_RECEIPTS}/{head[:12]}-{index}.xml"
    junit = os.path.relpath(Path(canonical).resolve() / "reports" / spec_id / receipt, root / group["cwd"])
    paths = [path.removeprefix("canonical/") if group["cwd"] == "canonical" else path for path in group["paths"]]
    argv = _suite_argv({**suite, "command": ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                            "--rootdir", ".", "--junitxml", junit, *paths]}, "command")
    return argv, receipt


def _formal_only_junit_problem(body: bytes, group: dict) -> str | None:
    """A JUnit receipt of a passed run that executed every selected file."""
    import xml.etree.ElementTree as ElementTree
    try:
        tree = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return "tests_receipt_unreadable"
    cases = list(tree.iter("testcase"))
    if not cases:
        return "tests_receipt_empty"
    if any(child.tag in ("failure", "error") for case in cases for child in case):
        return "tests_failed"
    names = {str(case.get("classname") or "") for case in cases}
    for path in group["paths"]:
        local = path.removeprefix("canonical/") if group["cwd"] == "canonical" else path
        prefix = local[:-3].replace("/", ".")
        if not any(name == prefix or name.startswith(prefix + ".") for name in names):
            return "tests_receipt_incomplete: " + path
    return None


def _formal_only_tests_problem(canonical: Path, spec_id: str, head: str, tests: dict) -> str | None:
    """Re-check the tests record against its receipts: re-derived selection and argv, exit 0, and
    the kept JUnit receipt of each run (bytes bound, no failure or error, every file executed).
    A receipt forged together with its record is residual R-forge (as SPEC-NS-KIT-336 F5)."""
    root = Path(canonical).resolve().parent
    selection = formal_only_test_selection(root, head)
    if not selection or tests.get("selection") != selection:
        return "tests_record_selection_differs"
    runs = tests.get("runs")
    if not isinstance(runs, list) or len(runs) != len(selection):
        return "tests_record_runs_differ"
    for index, (group, run) in enumerate(zip(selection, runs)):
        argv, receipt = _formal_only_test_argv(canonical, spec_id, head, index, group)
        if not isinstance(run, dict) or run.get("argv") != argv or run.get("receipt") != receipt:
            return "tests_record_argv_differs"
        if run.get("exit_code") != 0:
            return "tests_failed"
        path = Path(canonical) / "reports" / spec_id / receipt
        if path.is_symlink() or not path.is_file():
            return "tests_receipt_missing"
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != run.get("receipt_sha256"):
            return "tests_receipt_changed"
        problem = _formal_only_junit_problem(body, group)
        if problem:
            return problem
    return None


def _formal_only_validate_verdict(canonical: Path, plan: Path, verdict: Path, spec_relative: str,
                                  evidence: Path | None = None) -> tuple[int, str]:
    """The ordinary verdict validator: 'verification_report.py validate-verdict' of this kit, run as
    its own process over the dispatch plan (and containment evidence) the verifier ran under."""
    kit = Path(__file__).resolve().parents[1]  # this executing (trusted) kit, never candidate code
    root = Path(canonical).resolve().parent
    # Run from the repository root with --main-root: the validator resolves main's kit and the spec's
    # main scope relative to its trust source (from canonical/ it lists canonical/canonical/ and
    # refuses with trusted_kit_unavailable; verifier round 3 F0).
    argv = [sys.executable, "-B", str(kit / "verification_report.py"), "validate-verdict",
            "--plan", str(plan), "--verdict", str(verdict), "--spec-path", spec_relative, "--main-root", str(root)]
    if evidence is not None:
        argv += ["--evidence", str(evidence)]
    done = subprocess.run(argv, cwd=root, capture_output=True, text=True, check=False,
                          env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def _formal_only_sha(path) -> str | None:
    target = Path(path)
    return None if target.is_symlink() or not target.is_file() else hashlib.sha256(target.read_bytes()).hexdigest()


def _formal_only_verifier_problem(canonical: Path, spec_path: Path, spec_id: str, head: str, verifier: dict) -> str | None:
    """Re-check the verifier record: the verdict (validator enum 'pass') and the dispatch plan are
    bound by bytes to this spec and the candidate, and the gate RE-RUNS the ordinary validate-verdict
    over them (never the recorded exit or output)."""
    verdict = Path(canonical) / "reports" / spec_id / FORMAL_ONLY_VERDICT
    plan = Path(str(verifier.get("plan_path") or ""))
    evidence = verifier.get("evidence_path")
    if _formal_only_sha(verdict) != verifier.get("verdict_sha256") or not plan.is_absolute() \
            or _formal_only_sha(plan) != verifier.get("plan_sha256") \
            or (evidence is not None and _formal_only_sha(evidence) != verifier.get("evidence_sha256")):
        return "verifier_record_inputs_changed"
    try:
        data, plan_data = json.loads(verdict.read_bytes()), json.loads(plan.read_bytes())
    except (OSError, ValueError):
        return "verifier_record_inputs_unreadable"
    if (not isinstance(data, dict) or not isinstance(plan_data, dict) or data.get("verdict") != "pass"
            or data.get("spec_id") != spec_id or data.get("head_commit") != head
            or plan_data.get("spec_id") != spec_id or plan_data.get("head_commit") != head):
        return "verifier_verdict_not_pass_at_candidate"
    relative = Path(spec_path).absolute().relative_to(Path(canonical).resolve().parent).as_posix()
    code, output = _formal_only_validate_verdict(canonical, plan, verdict, relative,
                                                 Path(evidence) if evidence is not None else None)
    if code != 0 or not _GATE_ACCEPT.search(output):
        return "verifier_not_validated"
    return None


FORMAL_ONLY_LIFECYCLE = ("canonical/specs/", "canonical/reports/", "canonical/release-handoffs/", "canonical/metrics/")


def _formal_only_post_candidate_problem(root: Path, candidate: str, head: str) -> str | None:
    """The verified candidate may be followed by lifecycle commits only (verdict documents,
    transition artifacts, handoffs, lifecycle catalog rows and pure reseals, a merge to main): the
    tree at HEAD must equal the verified tree outside lifecycle bookkeeping, by the classifier's own
    rules. The candidate must be in HEAD's history (a rebase needs new records)."""
    if not isinstance(candidate, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", candidate):
        return "candidate_unusable"
    if candidate == head:
        return None
    if _run(["git", "merge-base", "--is-ancestor", candidate, head], cwd=root).returncode:
        return "candidate_not_in_head_history"
    managed = _formal_only_managed_paths(root, (candidate, head))
    changed = _formal_only_git(root, "diff-tree", "-r", "--no-renames", "--name-only", "-z", candidate, head)
    for path in sorted(changed):
        if path in (FORMAL_ONLY_CATALOG, FORMAL_ONLY_MANIFEST):
            if _formal_only_lifecycle_only(root, path, candidate, head, managed):
                continue
        elif path not in managed and path.startswith(FORMAL_ONLY_LIFECYCLE):
            continue
        return "post_candidate_change: " + path
    return None


def formal_only_records_view(root: Path, spec_path: Path, spec_id: str, head: str, examined) -> tuple[dict, dict, list[str], str | None]:
    """Judge the three records: (view for the decision, artifact keys, problems, verified candidate).

    All three must bind the same verified candidate commit, and every change from it to HEAD
    must be lifecycle-only. Nothing a record states is taken on trust: the test selection and
    receipts, the affected proof set and readers, and the verdict validation are re-derived here.
    """
    root = Path(root)
    found = _formal_only_artifacts(spec_path, spec_id)
    view = {"tests": False, "readers": "none", "verifier": False}
    keys = {kind: found[kind][0] for kind in found}
    problems = []
    bound = {record.get("candidate_commit") for _, record in found.values() if isinstance(record, dict)}
    candidate = next(iter(bound)) if len(bound) == 1 else None
    if len(bound) > 1:
        problems.append("records_bind_different_candidates")
    elif candidate is not None:
        problem = _formal_only_post_candidate_problem(root, candidate, head)
        if problem:
            problems.append(problem)
            candidate = None
    head = candidate  # every record is judged against the verified candidate
    tests = (found.get("tests") or (None, None))[1]
    if tests is None:
        problems.append("tests_record_missing")
    elif tests.get("candidate_commit") != head:
        problems.append("tests_record_other_commit")
    else:
        try:
            problem = _formal_only_tests_problem(Path(spec_path).resolve().parent.parent, spec_id, head, tests)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            problem = "tests_receipt_unavailable: " + str(exc)[:200]
        if problem:
            problems.append(problem)
        else:
            view["tests"] = True
    readers = (found.get("readers") or (None, None))[1]
    if readers is None:
        problems.append("readers_record_missing")
    elif readers.get("candidate_commit") != head:
        problems.append("readers_record_other_commit")
    else:
        try:
            # The readers are cheap: the gate runs every affected proof's ordinary reader itself and
            # never takes the recorded outcome (honest-edit standard).
            affected = formal_only_affected_packets(root, examined)
            driver = _formal_module(root, "proof_refresh_driver") if affected else None
            local, failed = [], []
            for row in affected:
                if list(driver.default_reader(row, root=root)):
                    failed.append(row["packet"])
                elif not _formal_only_packet_oracle(root, row):
                    local.append(row["packet"])
            if failed:
                problems.append("readers_not_passed: " + ", ".join(failed))
            elif local:
                view["readers"] = "local"
                problems.append("readers_not_oracle: " + ", ".join(local))
            else:
                view["readers"] = "oracle"
        except Exception as exc:  # an unavailable affected set never admits
            problems.append("readers_affected_set_unavailable: " + str(exc)[:200])
    verifier = (found.get("verifier") or (None, None))[1]
    if verifier is None:
        problems.append("verifier_record_missing")
    elif verifier.get("candidate_commit") != head:
        problems.append("verifier_record_other_commit")
    else:
        try:
            problem = _formal_only_verifier_problem(Path(spec_path).resolve().parent.parent, spec_path, spec_id,
                                                    head, verifier)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            problem = "verifier_validation_unavailable: " + str(exc)[:200]
        if problem:
            problems.append(problem)
        else:
            view["verifier"] = True
    return view, keys, problems, candidate


def _formal_only_context(canonical: Path, spec_path: Path, spec_id: str) -> tuple[Path, str, str, str | None]:
    root = Path(canonical).resolve().parent
    head = _canonical_head(canonical)
    relative = Path(spec_path).absolute().relative_to(root).as_posix()
    return root, head, relative, formal_only_range_base(canonical, spec_path, spec_id, head)


def _completion_formal_only_admission(canonical: Path, spec_path: Path, data: dict, *, mode: str,
                                      staged: bool) -> tuple[dict | None, str | None]:
    """Decide a refused release-impact Done on the FormalOnly branch.

    (None, None) when the spec has no formal-only record at all: the caller's refusal stays
    byte-for-byte. 'admit' (the durable transition) needs the branch to apply now; 'record'
    (committing that transition) also needs the durable formal_only Done of the same candidate.
    """
    if mode not in {"admit", "record"}:
        raise ValueError("formal-only mode must be admit or record")
    spec_id = str(data.get("id") or "")
    if not _formal_only_artifacts(spec_path, spec_id):
        return None, None
    root, head, relative, base = _formal_only_context(canonical, spec_path, spec_id)
    if base is None:
        return None, "no_durable_range_start: the spec's first in_progress checkpoint records no usable range start"
    classification = formal_only_classification(root, base, head, staged=staged)
    records, keys, problems, candidate = formal_only_records_view(root, spec_path, spec_id, head,
                                                                  classification["examined"])
    admission, used = formal_only_decision(input_valid=True, existing_pass=True, release_impact=True, qualified=False,
                                           spec_id=spec_id, commit=head, refusal_sha256=None, waiver=None,
                                           root=root, base=base, head=head, records=records, staged=staged)
    if admission.kind != "formal_only":
        if used["managed"]:
            problems.insert(0, "managed_path_changed: " + ", ".join(used["managed"][:5]))
        if used["uncommitted_outside_bookkeeping"]:
            problems.insert(0, "uncommitted_outside_bookkeeping: " + ", ".join(used["uncommitted_outside_bookkeeping"][:5]))
        if not used["commits"]:
            problems.insert(0, "empty_delivered_range")
        return None, "; ".join(problems) or admission.reason
    result = {"kind": "formal_only", "mode": mode, "spec_id": spec_id, "spec_path": str(Path(spec_path).absolute()),
              "candidate_commit": candidate, "base_commit": base,
              "records": {kind: keys.get(kind) for kind in FORMAL_ONLY_RECORDS}}
    if mode == "record":
        problem = _formal_only_transition_problem(spec_path, spec_id, result)
        if problem is not None:
            return None, problem
    return result, None


def _formal_only_transition_problem(spec_path: Path, spec_id: str, admission: dict) -> str | None:
    """Commit check: an actual durable formal_only Done of this candidate and these records."""
    import spec_artifacts
    import status_store
    specs_dir = Path(spec_path).resolve().parent
    try:
        if not Path(status_store.default_db_path_for_specs_dir(specs_dir)).is_file():
            return "formal_only_transition_not_recorded"
        state = status_store.StatusStore.for_specs_dir(specs_dir).get_state(spec_id)
    except Exception:  # an unavailable store never admits
        return "formal_only_transition_not_recorded"
    marker = ((state or {}).get("payload") or {}).get("completion_admission") or {}
    if (not state or state.get("status") != "done" or not state.get("run_id") or marker.get("kind") != "formal_only"
            or marker.get("candidate_commit") != admission["candidate_commit"]
            or marker.get("records") != admission["records"]):
        return "formal_only_transition_not_recorded"
    reports = spec_artifacts.reports_root_for_spec_path(Path(spec_path))
    for entry in reversed(spec_artifacts.read_index(reports, spec_id)):
        if not isinstance(entry, dict) or entry.get("type") != "status-transition":
            continue
        try:
            content = json.loads(spec_artifacts.read_indexed_artifact(reports, spec_id, entry.get("path"))["content"])
        except (spec_artifacts.ArtifactReadError, ValueError, TypeError):
            continue
        evidence = content.get("evidence") if isinstance(content, dict) else None
        if (isinstance(evidence, list) and content.get("to") == "done" and content.get("run_id") == state["run_id"]
                and FORMAL_ONLY_TRANSITION_EVIDENCE in evidence):
            return None
    return "formal_only_transition_artifact_missing"


def record_formal_only_evidence(spec_path: Path, record: str, *, actor: str, run=subprocess.run,
                                plan: Path | None = None, evidence: Path | None = None) -> dict:
    """Producer entrypoint: run (tests, readers) or bind (verifier) one record at the candidate HEAD.

    The candidate is the committed source: only lifecycle bookkeeping may be uncommitted. The
    tests are executed here and keep a JUnit receipt; the readers are executed here (and again by
    the gate); the verifier record binds reports/<ID>/verifier-verdict.json (PASS at this exact
    commit) by its bytes together with the ordinary validator's acceptance of it under --plan.
    """
    import spec_artifacts
    if record not in FORMAL_ONLY_RECORDS:
        raise ValueError("formal-only record must be one of " + ", ".join(FORMAL_ONLY_RECORDS))
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("formal-only record needs an actor")
    spec_path = Path(spec_path).absolute()
    data = _qualification_frontmatter(spec_path.read_bytes())
    spec_id = data.get("id")
    if not isinstance(spec_id, str) or not spec_id:
        raise ValueError("formal-only record refused: spec identity required")
    canonical = canonical_source_for_spec(spec_path)
    if canonical is None:
        raise ValueError("formal-only record refused: not a canonical source spec")
    if not _qualification_required(canonical, spec_path.relative_to(canonical).as_posix(), spec_path.read_bytes()):
        raise ValueError("formal-only record refused: the spec is release-exempt; the gate admits it without records")
    root, head, relative, base = _formal_only_context(canonical, spec_path, spec_id)
    loose = sorted(path for path in _formal_only_uncommitted_paths(root, staged=False)
                   if not path.startswith(FORMAL_ONLY_BOOKKEEPING))
    if loose:
        raise ValueError("formal-only record refused: the candidate must be committed; uncommitted " + ", ".join(loose[:5]))
    body = {"schema_version": 1, "record": record, "spec_id": spec_id, "candidate_commit": head,
            "recorded_at": _utc_stamp()}
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    if record == "tests":
        selection = formal_only_test_selection(root, head)
        if not selection:
            raise ValueError("formal-only record refused: the candidate has no formal tests")
        runs = []
        for index, group in enumerate(selection):
            argv, receipt = _formal_only_test_argv(canonical, spec_id, head, index, group)
            receipt_path = canonical / "reports" / spec_id / receipt
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            if receipt_path.exists() or receipt_path.is_symlink():
                receipt_path.unlink()
            done = run(argv, cwd=root / group["cwd"], capture_output=True, text=True, check=False, env=environment)
            output = (done.stdout or "") + (done.stderr or "")
            summary = next((line.strip() for line in reversed(output.splitlines()) if line.strip()), "")
            junit = receipt_path.read_bytes() if receipt_path.is_file() and not receipt_path.is_symlink() else b""
            runs.append({"cwd": group["cwd"], "argv": argv, "exit_code": done.returncode,
                         "summary": summary[-300:], "output_sha256": hashlib.sha256(output.encode()).hexdigest(),
                         "receipt": receipt, "receipt_sha256": hashlib.sha256(junit).hexdigest()})
        body.update(selection=selection, runs=runs)
        passed = all(item["exit_code"] == 0 for item in runs) and all(
            _formal_only_junit_problem((canonical / "reports" / spec_id / item["receipt"]).read_bytes(), group) is None
            for item, group in zip(runs, selection) if (canonical / "reports" / spec_id / item["receipt"]).is_file())
    elif record == "readers":
        if base is None:
            raise ValueError("formal-only record refused: the spec's first in_progress checkpoint records no usable range start")
        examined = formal_only_classification(root, base, head)["examined"]
        driver = _formal_module(root, "proof_refresh_driver")
        packets = {}
        for row in formal_only_affected_packets(root, examined):
            errors = list(driver.default_reader(row, root=root))
            packets[row["packet"]] = {"kind": row["kind"], "errors": [str(item)[-300:] for item in errors],
                                      "evidence": "oracle" if _formal_only_packet_oracle(root, row) else "local",
                                      "identity": _formal_only_packet_identity(root, row["packet"])}
        body.update(base_commit=base, packets=packets)
        passed = all(item["errors"] == [] and item["evidence"] == "oracle" for item in packets.values())
    else:
        verdict = spec_path.parent.parent / "reports" / spec_id / FORMAL_ONLY_VERDICT
        if verdict.is_symlink() or not verdict.is_file():
            raise ValueError("formal-only record refused: reports/" + spec_id + "/" + FORMAL_ONLY_VERDICT + " missing")
        if plan is None or Path(plan).is_symlink() or not Path(plan).is_file():
            raise ValueError("formal-only record refused: the verifier record needs the dispatch plan (--plan) "
                             "under which the ordinary validator accepts the verdict")
        plan, raw = Path(plan).resolve(), verdict.read_bytes()
        verdict_data = json.loads(raw)
        body.update(verdict_path="reports/" + spec_id + "/" + FORMAL_ONLY_VERDICT,
                    verdict_sha256=hashlib.sha256(raw).hexdigest(), verdict=verdict_data.get("verdict"),
                    verdict_head_commit=verdict_data.get("head_commit"),
                    plan_path=str(plan), plan_sha256=_formal_only_sha(plan),
                    evidence_path=str(Path(evidence).resolve()) if evidence is not None else None,
                    evidence_sha256=_formal_only_sha(evidence) if evidence is not None else None)
        problem = _formal_only_verifier_problem(canonical, spec_path, spec_id, head, body)
        body["validation_problem"] = problem
        passed = problem is None
    body["passed"] = passed
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    reports = spec_artifacts.reports_root_for_spec_path(spec_path)
    entry = spec_artifacts.write_artifact(
        reports, spec_id, type="verifier" if record == "verifier" else "validation-evidence", actor=actor.strip(),
        created=body["recorded_at"],
        summary=f"completion formal-only {record} record at {head[:12]}: {'passed' if passed else 'not passed'}",
        content={"completion_formal_only": body}, filename=FORMAL_ONLY_PREFIX + record + "-" + digest[:16])
    return {"artifact": entry["path"], **body}


def main(argv: list[str] | None = None) -> int:
    """`python3 -m nightshift_verification.completion_policy record-waiver ...` (run from canonical/)."""
    import argparse
    parser = argparse.ArgumentParser(description="SPEC-NS-KIT-336 owner-recorded completion waiver")
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record-waiver", help="record the owner's waiver for the gate's current refusal")
    record.add_argument("--spec", required=True, type=Path, help="canonical/specs/<SPEC>.md")
    record.add_argument("--owner", required=True, help="human:<name> (the owner, never an agent)")
    record.add_argument("--follow-up", required=True, help="existing spec ID that carries the waived work")
    record.add_argument("--scope-note", required=True, help="one line: what the owner accepts and why")
    formal = commands.add_parser("record-formal-only",
                                 help="SPEC-NS-KIT-343-002: run/bind one formal-only completion record at HEAD")
    formal.add_argument("--spec", required=True, type=Path, help="canonical/specs/<SPEC>.md")
    formal.add_argument("--record", required=True, choices=FORMAL_ONLY_RECORDS)
    formal.add_argument("--actor", required=True, help="who ran it (verifier, coordinator)")
    formal.add_argument("--plan", type=Path, default=None,
                        help="verifier record: the dispatch plan the ordinary validate-verdict runs under")
    formal.add_argument("--evidence", type=Path, default=None,
                        help="verifier record: the containment evidence of that dispatch, when it has one")
    args = parser.parse_args(argv)
    try:
        if args.command == "record-formal-only":
            result = record_formal_only_evidence(args.spec, args.record, actor=args.actor, plan=args.plan,
                                                 evidence=args.evidence)
            print(json.dumps({"status": "recorded", **result}, indent=2))
            return 0 if result["passed"] else 1
        result = record_completion_waiver(args.spec, owner=args.owner, follow_up=args.follow_up,
                                          scope_note=args.scope_note)
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "refused", "reason": str(exc)}))
        return 1
    print(json.dumps({"status": "recorded", **result}, indent=2))
    return 0



def _suite_argv(metadata: dict, phase: str) -> list[str]:
    """Build the declared dependency-capable suite command without a shell."""
    if metadata.get("runner") != "uv":
        raise ValueError("canonical suite runner must be uv")
    dependencies = metadata.get("dependencies")
    command = metadata.get(phase)
    if (
        not isinstance(dependencies, list)
        or not dependencies
        or not all(isinstance(item, str) and item.strip() for item in dependencies)
    ):
        raise ValueError("canonical suite dependencies must be non-empty strings")
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(item, str) and item.strip() for item in command)
    ):
        raise ValueError(f"canonical suite {phase} must be a non-empty argv list")
    argv = ["uv", "run"]
    for dependency in dependencies:
        argv.extend(("--with", dependency))
    return argv + command

def _instruction_digest(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


if __name__ == "__main__":
    sys.exit(main())
