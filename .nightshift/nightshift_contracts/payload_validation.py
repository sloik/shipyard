"""Read-only managed-payload validation over explicit manifests and roots.

No release execution, lifecycle authority, managed-name registry or implicit
installation root. Syntax facts are cached; filesystem observations stay fresh.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from functools import _CacheInfo
from pathlib import Path, PurePosixPath

MARKER = "release-marker.json"


PYTHON_CACHE_SUFFIXES = frozenset({".pyc", ".pyo"})


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def is_ignored_python_cache_path(path: str | os.PathLike[str]) -> bool:
    """Return whether *path* is disposable Python bytecode cache."""
    candidate = PurePosixPath(str(path).replace("\\", "/"))
    return (
        "__pycache__" in candidate.parts
        or candidate.suffix in PYTHON_CACHE_SUFFIXES
    )


def release_entries(manifest: dict) -> list[dict]:
    """Return payload entries after enforcing the no-cache invariant."""
    entries = list(manifest.get("files", []))
    cache = [
        entry.get("path")
        for entry in entries
        if is_ignored_python_cache_path(str(entry.get("path", "")))
    ]
    if cache:
        raise ValueError(
            "release manifest contains ignored Python cache: "
            + ", ".join(sorted(map(str, cache)))
        )
    return entries


def managed_import_gaps(canonical: Path, names: list[str]) -> list[str]:
    """Report managed Python files whose local imports are absent from the release set.

    Only imports that resolve to a sibling module in ``canonical`` are relevant:
    standard-library and third-party dependencies are supplied by the target project,
    whereas a sibling module must be copied by the kit release itself.  ``ast.walk``
    deliberately visits imports in function bodies as well as module scope.
    """
    managed = set(names)
    gaps: list[str] = []
    for name in sorted(managed):
        if not name.endswith(".py"):
            continue
        source = canonical / name
        try:
            modules, _ = _managed_source_facts(source.read_text(), str(source))
        except SyntaxError as exc:
            gaps.append(f"managed Python file cannot be parsed: {name}: {exc.msg}")
            continue
        for module in modules:
            local = Path(*module.split(".")).with_suffix(".py")
            if (canonical / local).is_file() and str(local) not in managed:
                gaps.append(
                    f"managed import missing from release set: {name} imports {local}"
                )
    return sorted(set(gaps))


def _module_relative_resources(tree: ast.AST) -> set[PurePosixPath]:
    """Return literal non-Python resources read below a module directory.

    This intentionally implements a small static data-flow model instead of
    guessing from filenames.  It follows the common ``Path(__file__)`` forms,
    local aliases, helper return values, and literal ``/`` joins, then records
    paths passed to ``open``/``read_text``/``read_bytes``.
    """
    module_file = ("file", PurePosixPath("."))
    function_returns: dict[str, set[tuple[str, PurePosixPath]]] = {}

    def resolve(
        expression: ast.AST,
        bindings: dict[str, set[tuple[str, PurePosixPath]]],
    ) -> set[tuple[str, PurePosixPath]]:
        if isinstance(expression, ast.Name):
            return bindings.get(expression.id, set())
        if (
            isinstance(expression, ast.Call)
            and isinstance(expression.func, ast.Name)
            and expression.func.id == "Path"
            and len(expression.args) == 1
            and isinstance(expression.args[0], ast.Name)
            and expression.args[0].id == "__file__"
        ):
            return {module_file}
        if (
            isinstance(expression, ast.Call)
            and isinstance(expression.func, ast.Name)
            and expression.func.id in function_returns
        ):
            return function_returns[expression.func.id]
        if isinstance(expression, ast.Attribute):
            bases = resolve(expression.value, bindings)
            if expression.attr == "parent":
                return {
                    ("dir", path if kind == "file" else path.parent)
                    for kind, path in bases
                }
            return set()
        if isinstance(expression, ast.Call) and isinstance(expression.func, ast.Attribute):
            bases = resolve(expression.func.value, bindings)
            if expression.func.attr in {"resolve", "absolute"} and not expression.args:
                return bases
            if (
                expression.func.attr == "with_name"
                and len(expression.args) == 1
                and isinstance(expression.args[0], ast.Constant)
                and isinstance(expression.args[0].value, str)
            ):
                return {
                    ("dir", path.parent / expression.args[0].value)
                    for kind, path in bases
                    if kind == "file"
                }
            return set()
        if (
            isinstance(expression, ast.BinOp)
            and isinstance(expression.op, ast.Div)
            and isinstance(expression.right, ast.Constant)
            and isinstance(expression.right.value, str)
        ):
            return {
                ("dir", path / expression.right.value)
                for kind, path in resolve(expression.left, bindings)
                if kind == "dir"
            }
        if isinstance(expression, ast.BoolOp):
            return set().union(*(resolve(value, bindings) for value in expression.values))
        if isinstance(expression, ast.IfExp):
            return resolve(expression.body, bindings) | resolve(expression.orelse, bindings)
        return set()

    resources: set[PurePosixPath] = set()

    def scan(
        statements: list[ast.stmt],
        inherited: dict[str, set[tuple[str, PurePosixPath]]],
    ) -> None:
        bindings = dict(inherited)
        for statement in statements:
            if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                value = statement.value
                targets = (
                    statement.targets
                    if isinstance(statement, ast.Assign)
                    else [statement.target]
                )
                resolved = resolve(value, bindings) if value is not None else set()
                for target in targets:
                    if isinstance(target, ast.Name) and resolved:
                        bindings[target.id] = resolved

            nodes = [
                node
                for node in ast.walk(statement)
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
                or node is statement
            ]
            for node in nodes:
                opened: set[tuple[str, PurePosixPath]] = set()
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "open"
                    and node.args
                ):
                    opened = resolve(node.args[0], bindings)
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"open", "read_text", "read_bytes"}
                ):
                    opened = resolve(node.func.value, bindings)
                for kind, path in opened:
                    if (
                        kind == "dir"
                        and path.suffix != ".py"
                        and path.name
                        and ".." not in path.parts
                    ):
                        resources.add(path)

            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function_bindings = dict(bindings)
                positional = [*statement.args.posonlyargs, *statement.args.args]
                defaults = statement.args.defaults
                for argument, default in zip(positional[-len(defaults) :], defaults):
                    resolved = resolve(default, bindings)
                    if resolved:
                        function_bindings[argument.arg] = resolved
                returned = set().union(
                    *(
                        resolve(node.value, function_bindings)
                        for node in ast.walk(statement)
                        if isinstance(node, ast.Return) and node.value is not None
                    ),
                    set(),
                )
                if returned:
                    function_returns[statement.name] = returned
                scan(statement.body, function_bindings)

    scan(tree.body if isinstance(tree, ast.Module) else [], {})
    return resources


_SYNTAX_FACTS_MAX = 1024
# Insertion order is recency order: a hit is moved to the end, the oldest is evicted.
_syntax_facts: dict[str, tuple[tuple[str, ...], tuple[PurePosixPath, ...]]] = {}
_syntax_facts_counts = {"hits": 0, "misses": 0}


def _managed_source_facts(source_text: str, filename: str) -> tuple[tuple[str, ...], tuple[PurePosixPath, ...]]:
    """Cache exact syntax facts across loaded tool and execution artifacts.

    Two complete managed Python namespaces exceed 256 entries; alternating
    source/artifact checks must not evict one another on every validation.
    Filesystem observations and validation verdicts remain uncached.

    The cache key is the source text alone. The same text parses to the same
    facts under any path, so a source tree and its installed copy share one
    entry (SPEC-NS-KIT-335). A miss parses with the caller's own file name,
    and a syntax error is raised to that caller and never cached.
    """
    cached = _syntax_facts.pop(source_text, None)
    if cached is not None:
        _syntax_facts[source_text] = cached
        _syntax_facts_counts["hits"] += 1
        return cached
    _syntax_facts_counts["misses"] += 1
    tree = ast.parse(source_text, filename=filename)
    modules = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.append(node.module)
    facts = tuple(modules), tuple(sorted(_module_relative_resources(tree)))
    _syntax_facts[source_text] = facts
    while len(_syntax_facts) > _SYNTAX_FACTS_MAX:
        try:
            del _syntax_facts[next(iter(_syntax_facts))]
        except (KeyError, RuntimeError, StopIteration):
            break
    return facts


def _syntax_facts_cache_info() -> _CacheInfo:
    return _CacheInfo(_syntax_facts_counts["hits"], _syntax_facts_counts["misses"],
                      _SYNTAX_FACTS_MAX, len(_syntax_facts))


def _syntax_facts_cache_clear() -> None:
    _syntax_facts.clear()
    _syntax_facts_counts.update(hits=0, misses=0)


_managed_source_facts.cache_info = _syntax_facts_cache_info
_managed_source_facts.cache_clear = _syntax_facts_cache_clear


def managed_local_resource_gaps(canonical: Path, names: list[str]) -> list[str]:
    """Report module-relative non-Python reads absent from the managed set."""
    managed = set(names)
    gaps: list[str] = []
    for name in sorted(managed):
        if not name.endswith(".py"):
            continue
        source = canonical / name
        try:
            _, resources = _managed_source_facts(source.read_text(), str(source))
        except SyntaxError:
            # ``managed_import_gaps`` already reports this parse failure.
            continue
        for resource in resources:
            relative = str(resource)
            if relative in {"board-reads.json", "release-manifest.json"}:
                # Runtime board state is project-owned. The manifest cannot
                # contain its own digest recursively. Neither is a data source.
                continue
            if (canonical / resource).is_file() and relative not in managed:
                gaps.append(
                    f"managed local resource missing from release set: "
                    f"{name} opens {relative}"
                )
    return sorted(set(gaps))


HISTORY_KEYS = frozenset({"retained_manifests", "unretained_manifests"})


def flatten_retained(entry: dict) -> dict:
    """Empty a retained manifest's own history before it is retained again.

    A retained entry that carries its own ``retained_manifests`` duplicates
    manifests that already sit beside it in the same list, so each release
    doubles the file (measured: 12KB at 3.8.4 to 29MB at 3.11.0 across eleven
    releases). ``resolve_retained_manifest`` scans the list without recursing,
    so the nested copies were never reachable evidence in the first place.
    The keys are emptied rather than dropped so a retained entry keeps the
    shape of the manifest it came from.
    """
    if not isinstance(entry, dict):
        return entry
    if not any(entry.get(key) for key in HISTORY_KEYS):
        return entry
    return {**entry, **{key: [] for key in HISTORY_KEYS}}


def resolve_retained_manifest(
    manifest: dict, *, version: str, fingerprint: str
) -> dict | None:
    """Recover the exact current or retained release named by both identifiers."""
    if (
        manifest.get("kit_version") == version
        and manifest.get("fingerprint") == fingerprint
    ):
        return manifest
    for retained in manifest.get("retained_manifests", []):
        if not isinstance(retained, dict):
            continue
        if (
            retained.get("kit_version") == version
            and retained.get("fingerprint") == fingerprint
        ):
            return retained
    return None


def verify_install(install: Path, manifest: dict) -> tuple[bool, list[str]]:
    errors = []
    try:
        entries = release_entries(manifest)
    except ValueError as exc:
        return False, [str(exc)]
    for entry in entries:
        path = install / entry["path"]
        if not path.is_file() or sha256(path) != entry["sha256"]:
            errors.append(f"managed file mismatch: {entry['path']}")
        elif bool(path.stat().st_mode & 0o111) != entry["executable"]:
            errors.append(f"managed mode mismatch: {entry['path']}")
    marker = install / MARKER
    if not marker.exists():
        errors.append("release marker missing")
    else:
        marker_data = json.loads(marker.read_text())
        if (
            marker_data.get("fingerprint") != manifest["fingerprint"]
            or marker_data.get("kit_version") != manifest["kit_version"]
            or marker_data.get("schema_version") != manifest["schema_version"]
            or marker_data.get("release_manifest") != manifest
        ):
            errors.append("release marker is not exact")
    return not errors, errors


REQUIRED_RUNTIME_ENTRYPOINTS = ("validate_install.py", "preflight.py", "board.py", "board.sh")


RUNTIME_RESOURCE_DECLARATIONS = (
    ("nightshift-instructions.py", "PROTOCOL_FILES"),
    ("nightshift-instructions.py", "VALIDATION_FILES"),
)


def runtime_closure_gaps(install: Path, names: list[str]) -> list[str]:
    """Derive entrypoint/import/shell/resource gaps from production sources.

    ``names`` remains the sole release inventory.  Resource requirements are
    read from the owning module's literal declarations rather than copied into
    a second release list.
    """
    import ast

    managed = set(names)
    gaps = [f"runtime entrypoint missing from release set: {name}"
            for name in REQUIRED_RUNTIME_ENTRYPOINTS if name not in managed]
    gaps.extend(managed_import_gaps(install, names))

    shell = install / "board.sh"
    if "board.sh" in managed:
        try:
            shell_text = shell.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            shell_text = ""
        if "board.py" in shell_text and "board.py" not in managed:
            gaps.append("managed shell launcher board.sh invokes undeclared board.py")

    for owner, variable in RUNTIME_RESOURCE_DECLARATIONS:
        if owner not in managed:
            continue
        try:
            tree = ast.parse((install / owner).read_text(encoding="utf-8"), filename=owner)
        except (OSError, UnicodeError, SyntaxError):
            gaps.append(f"runtime resource owner cannot be parsed: {owner}")
            continue
        values: list[str] | None = None
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == variable for target in node.targets):
                try:
                    literal = ast.literal_eval(node.value)
                except (ValueError, TypeError):
                    literal = None
                if isinstance(literal, (list, tuple)) and all(isinstance(item, str) for item in literal):
                    values = list(literal)
                break
        if values is None:
            # Retained prior releases and minimal test installs may carry an
            # older owner that never declared this resource family.  Closure is
            # forward-looking: once the declaration exists, every literal is
            # required; absence is not retroactively interpreted as a list.
            continue
        for resource in values:
            if resource not in managed:
                gaps.append(f"runtime resource missing from release set: {owner} opens {resource}")
    return sorted(set(gaps))
