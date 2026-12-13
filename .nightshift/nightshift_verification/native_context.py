"""Native validation context: source identity, launch safety and observation.

No verifier or lifecycle owner imports. Economics remains its existing authority;
legacy full-run eligibility is the same algorithm under a narrower source owner.
"""
from __future__ import annotations
import copy
import fnmatch
import hashlib
import json
import os
import platform
import re
import shlex
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from execution_context import KitRootError, load_commands, resolve_kit_root
from .native_evidence import (LedgerError, LedgerRefusal, canonical_json,
    sha256_hex, _parse_iso, identity_digest, verify_record)

_LOADED_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def source_digest() -> str:
    source = Path(__file__)
    if source.is_symlink() or source.parent.is_symlink():
        raise ValueError('native context source is linked')
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    if digest != _LOADED_SOURCE_SHA256:
        raise ValueError('native context source changed after import')
    return digest


@dataclass(frozen=True)
class GitFootprint:
    """A read-only snapshot of the worktree assigned to a verifier.

    The caller supplies the worktree under test.  Deliberately accepting no
    parent-checkout argument prevents a dirty coordinator checkout from
    contaminating the verifier's footprint decision.
    """

    tree: str
    porcelain: str


def _run_git(worktree: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(worktree), *args],
        text=True,
        capture_output=True,
        check=False,
        env=_git_environment(),
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout


def _git_bytes(repository: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repository), *args], capture_output=True, check=False,
        env=_git_environment(),
    )
    if result.returncode:
        raise RuntimeError(
            result.stderr.decode("utf-8", "replace").strip()
            or f"git {' '.join(args)} failed"
        )
    return result.stdout


def _git_environment(**extra: str) -> dict[str, str]:
    """Return a deterministic Git environment without ambient repository links."""
    blocked = {
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_INDEX_FILE",
    }
    return {**{key: value for key, value in os.environ.items() if key not in blocked}, **extra}


def _normalise_repo_path(path: str) -> str:
    normalised = path.replace("\\", "/")
    while normalised.startswith("./"):
        normalised = normalised[2:]
    if not normalised or normalised.startswith("/") or ".." in Path(normalised).parts:
        raise ValueError(f"unsafe repository path: {path!r}")
    return normalised


def verification_environment_setup(command: list[str], *, root: Path, output_root: Path,
                                   timeout_s: float | None = None, previous: dict | None = None, environment: dict | None = None,
                                   materialize: bool = False, resolve_kit=None) -> dict:
    """The parent/dispatch/sample setup contract; setup is never suite evidence.

    ``resolve_kit`` is the caller's own kit-root resolver. A domain parent and
    its suite-sample child must pass the same explicit subject kit
    (validate_subject_kit_root): the uv runtime receipt is keyed by the config
    identity, and the implicit layout guess differs between them (ambiguous in
    a repository with both canonical/ and .nightshift/, the installed project
    from the producer copy), so the child never found the parent's receipt.
    """
    import execution_context as preflight
    config = {}
    config_bytes = b''
    try:
        kit = (resolve_kit or resolve_kit_root)(root)
        config_bytes = (kit / 'config.yaml').read_bytes()
        config = load_commands(kit / 'config.yaml')
    except (OSError, ValueError, KitRootError):
        pass
    limit = timeout_s if timeout_s is not None else config.get('test_timeout_s', 300)
    try:
        revision = _git_bytes(root, 'rev-parse', 'HEAD').decode().strip()
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        revision = 'unavailable'
    runtime_resolution = None
    if preflight._uv_dependency_command(command) is not None:
        env = dict(os.environ if environment is None else environment)
        identity = preflight._suite_resolution_identity(command, Path(root).resolve(), revision,
            hashlib.sha256(config_bytes).hexdigest(), env)
        key = hashlib.sha256(canonical_json(identity)).hexdigest()
        try:
            common = Path(_git_bytes(root, 'rev-parse', '--path-format=absolute', '--git-common-dir').decode().strip())
            directory = common / 'nightshift-suite-runtime'
            receipt = directory / (key + '.json')
            if directory.exists() or directory.is_symlink():
                if directory.is_symlink() or not directory.is_dir() or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
                    raise ValueError('runtime receipt directory ownership unavailable')
            if materialize:
                directory.mkdir(mode=0o700, exist_ok=True)
                if directory.is_symlink():
                    raise ValueError('runtime receipt directory symlink')
                if directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
                    raise ValueError('runtime receipt directory ownership unavailable')
                def retain_resolution(value):
                    temporary = directory / (key + '.' + uuid.uuid4().hex + '.tmp')
                    persist_private(directory, temporary.name, json.dumps(value, sort_keys=True))
                    temporary.chmod(0o600)
                    os.replace(temporary, receipt)
                # A cancelled/failed replacement must never revive an earlier success.
                preflight._suite_resolution_anchor(identity, value={'status': 'pending', 'receipt_sha256': None})
                retain_resolution({'status': 'unavailable', 'reason_codes': ['parent_resolution_in_progress']})
                runtime_resolution = preflight.materialize_suite_environment(command, arm_root=root,
                    arm_revision=revision, config_identity=hashlib.sha256(config_bytes).hexdigest(),
                    output_root=output_root, timeout_s=limit, environment=environment)
                retain_resolution(runtime_resolution)
            elif receipt.is_file():
                if receipt.is_symlink() or receipt.stat().st_mode & 0o077 or receipt.stat().st_uid != os.getuid():
                    raise ValueError('runtime receipt ownership unavailable')
                runtime_resolution = json.loads(receipt.read_text())
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            # A present but invalid/latest failed record must not become an older success.
            runtime_resolution = {'status': 'unavailable'}
    return preflight.suite_environment_preflight(command, arm_root=root, arm_revision=revision,
        config_identity=hashlib.sha256(config_bytes).hexdigest(), output_root=output_root,
        timeout_s=limit, previous=previous, environment=environment, runtime_resolution=runtime_resolution)


def capture_verifier_footprint(worktree: Path) -> GitFootprint:
    """Capture the verifier footprint from its assigned worktree only."""
    return GitFootprint(
        tree=_run_git(worktree, "rev-parse", "HEAD^{tree}").strip(),
        porcelain=_run_git(worktree, "status", "--porcelain=v1", "--untracked-files=all"),
    )


def preflight_verification_destinations(*, metrics_dir: Path, output_dir: Path | None,
                                       read_only_arms: Iterable[Path] = (),
                                       temporary_dir: Path | None = None,
                                       environment: Mapping[str, str] | None = None) -> dict[str, str]:
    """Resolve every actual sink before mkdir, setup, spool or native execution."""
    selected_environment = os.environ if environment is None else environment
    cwd = Path.cwd().resolve()
    arms = {Path(path).resolve() for path in read_only_arms}
    if cwd.name in {'verifier-head', 'verifier-baseline'}:
        arms.update((cwd.parent / name).resolve() for name in ('verifier-head', 'verifier-baseline'))
    # A wrapper can run below the arm root, too.
    for parent in (cwd, *cwd.parents):
        if parent.name in {'verifier-head', 'verifier-baseline'}:
            arms.update((parent.parent / name).resolve() for name in ('verifier-head', 'verifier-baseline'))
    sinks = {'metrics': Path(metrics_dir).resolve(),
             'output': Path(output_dir if output_dir is not None else metrics_dir / 'suite-sample').resolve(),
             'setup': (Path(metrics_dir) / '_wip' / 'suite-environment').resolve(),
             'temporary': Path(temporary_dir or tempfile.gettempdir()).resolve()}
    for key in ('TMPDIR', 'TEMP', 'TMP'):
        if selected_environment.get(key):
            sinks[key] = Path(selected_environment[key]).resolve()
    for label, sink in sinks.items():
        for arm in arms:
            if sink == arm or sink.is_relative_to(arm):
                raise ValueError(f'unsafe {label} destination {sink}: resolves inside read-only arm {arm}; '
                                 f'set an explicit external {"--metrics-dir" if label in {"metrics", "setup"} else "destination"}')
    return {key: str(path) for key, path in sinks.items()}


def _verification_launch_admission(repository: Path, *, spec_id: str, run_id: str, command: str,
                                   arm: str, action: str, action_id: str, phase: str,
                                   spec_path: str | None = None, source_ref: str = 'HEAD',
                                   context: Mapping[str, Any] | None = None,
                                   binding: Path | None = None,
                                   environment: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    repository = Path(repository).resolve()
    working_repository = repository
    binding = binding or (Path(os.environ['NIGHTSHIFT_ECONOMICS_BINDING'])
                          if os.environ.get('NIGHTSHIFT_ECONOMICS_BINDING') else None)
    if binding is None:
        # Preserve the legacy cheap storage refusal: an opted-out/unmanaged
        # command needs no Git subprocess or newly introduced module import.
        configurations = []
        for ancestor in (repository, *repository.parents):
            configurations.extend([ancestor / '.nightshift' / 'config.yaml', ancestor / 'canonical' / 'config.yaml', ancestor / 'config.yaml'])
            if (ancestor / '.git').exists():
                break
        configuration = next((path for path in configurations if path.is_file()), None)
        if configuration is None:
            return None
        import yaml
        selected_policy = {}
        for document in yaml.safe_load_all(configuration.read_text()):
            if isinstance(document, Mapping):
                selected_policy.update(document)
        if not (selected_policy.get('verification_economics') or {}).get('enabled', False):
            return None
    import verification_economics as economics
    binding = binding or (Path(os.environ['NIGHTSHIFT_ECONOMICS_BINDING'])
                          if os.environ.get('NIGHTSHIFT_ECONOMICS_BINDING') else None)
    if binding is not None:
        # Re-read the parent context at EVERY boundary; preparation is not a
        # frozen approval of concerns/evidence that arrive before a sample.
        if binding.is_symlink() or not binding.is_file():
            raise economics.EconomicsError('parent economics binding missing or unsafe')
        transport = json.loads(binding.read_text())
        root, selected = Path(transport['root']), Path(transport['spec_file'])
        repository = Path(transport['repository'])
        run_id, source_ref = transport['run_id'], transport['source_ref']
        context = dict(transport.get('context', {}))
        if __import__('spec_frontmatter').parse_spec_file(selected).frontmatter.get('id') != spec_id:
            raise economics.EconomicsError('parent binding spec identity mismatch')
        if selected.parent.parent.resolve() != root.resolve():
            raise economics.EconomicsError('parent binding economics root differs from selected spec install')
        project_root = root.parent if root.name in {'canonical', '.nightshift'} else root
        if not repository.resolve().is_relative_to(project_root.resolve()) and repository.resolve() != project_root.resolve():
            # Worktrees are allowed only in the same original Git project.
            if (repository / _run_git(repository, 'rev-parse', '--git-common-dir').strip()).resolve() != (project_root / _run_git(project_root, 'rev-parse', '--git-common-dir').strip()).resolve():
                raise economics.EconomicsError('parent binding repository belongs to another project')
        if action != 'prepare_dispatch':
            assignment = transport.get('arms', {}).get(arm)
            if assignment is not None:
                expected_root = Path(assignment['root']).resolve()
                actual = capture_verifier_footprint(expected_root)
                if (working_repository != expected_root
                    or _run_git(expected_root, 'rev-parse', 'HEAD').strip() != assignment['commit']
                    or {'tree': actual.tree, 'porcelain': actual.porcelain} != assignment['footprint']):
                    raise economics.EconomicsError('assigned arm changed since preparation; current input identity required')
            elif working_repository != repository.resolve():
                raise economics.EconomicsError('native sample lacks parent assigned-arm identity')
            production_changes = economics.observed_production_changes(repository, selected.parent.parent, selected, source_ref)
            if production_changes:
                raise economics.EconomicsError('source production inputs changed since preparation: ' + ','.join(production_changes))
    else:
        try:
            root = configuration.parent
            repository = root.parent if root.name in {'canonical', '.nightshift'} else root
        except (NameError, AttributeError):
            raise economics.EconomicsError('enabled ancestor install root could not be resolved')
        if not economics.load_policy(root).get('enabled', False):
            return None
        candidates = [repository / _normalise_repo_path(spec_path)] if spec_path else [
            path for path in (root / 'specs').glob('*.md')
            if __import__('spec_frontmatter').parse_spec_file(path).frontmatter.get('id') == spec_id]
        if len(candidates) != 1 or not candidates[0].is_file():
            raise economics.EconomicsError(f'enabled admission requires exactly one current spec for {spec_id}; found {len(candidates)}')
        selected = candidates[0]
    if __import__('spec_frontmatter').parse_spec_file(selected).frontmatter.get('id') != spec_id:
        raise economics.EconomicsError('selected spec identity mismatch')
    if selected.parent.parent.resolve() != root.resolve():
        raise economics.EconomicsError('selected spec differs from the resolved economics install')
    policy = economics.load_policy(root)
    if not policy.get('enabled', False):
        return None
    context = dict(context or {})
    intent = context.pop('intent', {})
    proposal = economics.pinned_proposal(repository, selected, source_ref=source_ref, command=command,
        action=action, action_id=action_id,
        expected_new_evidence=intent.get('expected_new_evidence', ''),
        changed_boundary=intent.get('changed_boundary', ''), environment=environment)
    # The role is observed at the actual arm boundary, never selected by prose.
    if action != 'prepare_dispatch' and arm != 'baseline' and context.get('launch', {}).get('role') == 'baseline':
        raise economics.EconomicsError('proposed baseline role disagrees with actual assigned arm')
    if 'launch' in context:
        context['launch'] = {**context['launch'], 'role': 'baseline' if arm == 'baseline' else context['launch'].get('role', 'candidate')}
    result = economics.admit_launch(root, selected, run_id=run_id, proposal=proposal,
        context=context, policy=policy, phase=phase)
    result['source_identity'] = proposal['identity']['source']
    result['_parent_transport'] = {'root': str(root.resolve()), 'repository': str(repository.resolve()),
        'spec_file': str(selected.resolve()), 'source_ref': source_ref, 'run_id': run_id,
        'context': {**context, 'intent': intent}}
    return result


LEDGER_RELATIVE_PATH = ".nightshift/test-status-ledger.json"


_EXEMPT_RE = re.compile(r"^(?:canonical/|\.nightshift/)?(?:specs|reports)/")


DEFAULT_FORCE_FULL_PATTERNS = (
    "*.xcodeproj/*", "*.pbxproj", "*.xcworkspace/*", "*.xcconfig", "*.plist",
    "*.entitlements", "*.xcassets/*", "package.swift", "package.resolved", "podfile*",
    "pyproject.toml", "setup.py", "setup.cfg", "requirements*.txt", "*conftest.py",
    "*config.yaml", "makefile", "*/resources/*", "resources/*", "*helper*",
    "*lifecycle*", "*appdelegate*", "*persistence*", "*migration*",
)


_LEDGER_TELEMETRY_ROOTS = ('.nightshift/metrics/', '.nightshift/runs/',
                           'canonical/metrics/', 'canonical/runs/')


def _ledger_telemetry_exempt(path: str, command: str, enabled: bool) -> bool:
    if not enabled or not path.startswith(_LEDGER_TELEMETRY_ROOTS) or path in command:
        return False
    try:
        references = [word.split('=', 1)[-1].removeprefix('./').rstrip('/') for word in shlex.split(command)]
    except ValueError:
        return False  # an unresolved command never grants a new input exemption
    for value in references:
        if value.startswith('/'):
            for root in _LEDGER_TELEMETRY_ROOTS:
                marker = '/' + root.rstrip('/')
                if marker in value:
                    value = value[value.index(marker) + 1:]
                    break
        if value and (path.startswith(value + '/') or fnmatch.fnmatchcase(path, value)):
            return False
    return True


def _ledger_git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, check=False,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    )
    if result.returncode:
        raise LedgerError(result.stderr.decode("utf-8", "replace").strip() or f"git {args[0]} failed")
    return result.stdout


def compute_inputs_digest(repo: Path, ref: str, *, exempt: Iterable[str] = (),
                          command: str = '', exclude_kit_telemetry: bool = True) -> str:
    """Digest every tracked path at *ref* except spec/report corpora and *exempt* paths."""
    skipped = {path.strip("/") for path in exempt}
    rows = []
    for entry in _ledger_git(repo, "ls-tree", "-r", "-z", ref).split(b"\0"):
        if not entry:
            continue
        meta, _, raw_path = entry.partition(b"\t")
        path = raw_path.decode("utf-8", "surrogateescape")
        if path in skipped or _EXEMPT_RE.match(path) or _ledger_telemetry_exempt(path, command, exclude_kit_telemetry):
            continue
        rows.append(f"{path}\0{meta.split()[2].decode()}")
    return sha256_hex("\n".join(sorted(rows)).encode("utf-8", "surrogateescape"))


def _ledger_input_policy(inputs: Any) -> dict[str, list[str]]:
    if not isinstance(inputs, dict) or len(inputs) != 1 or next(iter(inputs), None) not in {"include", "exclude"}:
        raise LedgerError("input policy needs exactly one include or exclude list")
    kind, patterns = next(iter(inputs.items()))
    if not isinstance(patterns, list) or not patterns:
        raise LedgerError("input policy needs a nonempty glob list")
    for pattern in patterns:
        if (not isinstance(pattern, str) or not pattern or pattern.startswith("/")
                or "\\" in pattern or any(c in pattern for c in "\x00\r\n")
                or any(part in {"", ".", ".."} for part in pattern.split("/"))
                or pattern.count("[") != pattern.count("]")):
            raise LedgerError("invalid repository-relative input glob")
    return {kind: sorted(set(patterns))}


# SPEC-NS-KIT-347: runner kinds a project may declare as `commands.test_runner`.
# The ledger head run parses each one per test with an existing parser: pytest
# through its JUnit report, swift and xcodebuild through XCTest "Test Case" lines.
# unittest and cargo have no per-test parser, so they are refused, never guessed.
LEDGER_RUNNER_KINDS = ("pytest", "swift", "xcodebuild")


def ledger_runner_kind(value: Any) -> str | None:
    """The declared runner kind, or None when undeclared; any other value is refused."""
    if value is None:
        return None
    if not isinstance(value, str) or value not in LEDGER_RUNNER_KINDS:
        raise LedgerRefusal("unsupported_runner_kind")
    return value


def _ledger_known_runner(command: str, runner_kind: str | None = None) -> bool:
    # No shell evaluation, arbitrary script dependency guessing or external launch.
    if any(char in command for char in ";&|`$<>\n\r"):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if not words:
        return False
    if ledger_runner_kind(runner_kind) is not None:
        # The project declared what its command drives; never inferred from the text.
        return True
    if words[:2] == ["uv", "run"]:
        words = words[2:]
        while words and words[0] == "--with" and len(words) >= 2:
            words = words[2:]
    if not words:
        return False
    executable = words[0]
    if "/" in executable or "\\" in executable:
        return False
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?", executable):
        return len(words) >= 3 and words[1:3] in (["-m", "pytest"], ["-m", "unittest"])
    return (executable in {"pytest", "pytest-3"}
            or words[:2] in (["swift", "test"], ["cargo", "test"]))


def _ledger_mandatory_input(path: str, mode: str, command: str) -> bool:
    parts = path.split("/")
    name = parts[-1]
    # A declared non-input glob never overrides executable/source, runner/config,
    # hook, test or resource ownership, including such files below docs/.
    protected_dirs = {"app", "src", "source", "sources", "scripts", "hooks", "tests", "test",
                      "resources", "fixtures", "assets", "config", "configs", ".github", ".gitlab",
                      "testdata", "data", "res", "xcassets"}
    source_suffixes = {".py", ".pyi", ".sh", ".bash", ".zsh", ".fish", ".js", ".jsx", ".ts", ".tsx",
                       ".swift", ".m", ".mm", ".h", ".c", ".cpp", ".rs", ".go", ".java", ".kt",
                       ".rb", ".pl", ".php", ".cs", ".fs", ".ex", ".exs", ".lua", ".r", ".sql",
                       ".html", ".css", ".vue", ".svelte", ".gradle", ".cmake", ".xcscheme", ".pbxproj",
                       ".dart", ".scala", ".vb", ".clj", ".cxx", ".xcconfig"}
    config_suffixes = {".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".lock", ".plist"}
    return (mode != "100644" or bool({part.lower() for part in parts[:-1]} & protected_dirs)
            or Path(name).suffix.lower() in source_suffixes | config_suffixes
            or any(fnmatch.fnmatchcase(path.lower(), pattern) for pattern in DEFAULT_FORCE_FULL_PATTERNS)
            or name.lower() in {"makefile", "dockerfile", "jenkinsfile", "justfile", "gemfile", "rakefile",
                                "package.swift", "requirements.txt", "requirements-dev.txt", "poetry.lock"}
            or name.lower().endswith(("lock", "lockfile"))
            or path in command)


def _ledger_policy_inputs(repo: Path, ref: str, command: str, inputs: Any,
                          exempt: Iterable[str], ledger_path: str,
                          exclude_kit_telemetry: bool = True,
                          runner_kind: str | None = None,
                          projected: Iterable[str] = (),
                          ledger_paths: Iterable[str] = ()) -> tuple[str, dict[str, Any]]:
    projected = frozenset(projected)
    ledger_paths = frozenset(ledger_paths) | {ledger_path}
    declaration = _ledger_input_policy(inputs)
    kind, patterns = next(iter(declaration.items()))
    entries = []
    unresolved = not _ledger_known_runner(command, runner_kind)
    for entry in _ledger_git(repo, "ls-tree", "-r", "-z", ref).split(b"\0"):
        if not entry:
            continue
        meta, _, raw = entry.partition(b"\t")
        mode, object_type, oid = meta.decode("ascii").split()
        path = raw.decode("utf-8", "surrogateescape")
        if _ledger_telemetry_exempt(path, command, exclude_kit_telemetry) or path in projected:
            continue
        if object_type != "blob" or mode not in {"100644", "100755"}:
            unresolved = True
        # Preserve the trusted ledger's self-exclusion; other explicit exempts
        # cannot subtract protected inputs in opt-in mode.
        if path in exempt and path in ledger_paths and path.endswith(".json") and path not in command:
            # A custom path is an output exemption only when the tracked bytes
            # really are a ledger, never merely because a config names it so.
            try:
                ledger_value = json.loads(_ledger_git(repo, "cat-file", "blob", oid))
                valid_ledger = not verify_record(ledger_value)
            except (ValueError, TypeError, LedgerError):
                valid_ledger = False
            if valid_ledger:
                continue
            unresolved = True
        mandatory = _ledger_mandatory_input(path, mode, command)
        matched = any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)
        selected = matched if kind == "include" else not matched
        if mandatory or (selected and not _EXEMPT_RE.match(path) and path not in exempt):
            entries.append((path, oid))
    if unresolved:
        digest = compute_inputs_digest(repo, ref, exempt=exempt, command=command,
                                       exclude_kit_telemetry=exclude_kit_telemetry)
    else:
        digest = sha256_hex("\n".join(f"{path}\0{oid}" for path, oid in sorted(entries)).encode("utf-8", "surrogateescape"))
    return digest, {"schema_version": 1, **declaration,
                    "mode": "conservative" if unresolved else "declared",
                    "resolved_paths": sorted(path for path, _ in entries)}


def default_toolchain() -> dict[str, str]:
    return {
        "python": platform.python_version(),
        "runtime": sys.implementation.name,
        "os": f"{platform.system()} {platform.release()}",
        "arch": platform.machine(),
        "sdk": "unavailable",
    }


def build_identity(
    repo: Path,
    ref: str,
    *,
    command: str,
    selection: str = "full",
    flags: Iterable[str] = (),
    env: Mapping[str, str] | None = None,
    toolchain: Mapping[str, str] | None = None,
    device_policy: Mapping[str, str] | None = None,
    host: str | None = None,
    exempt: Iterable[str] = (),
    inputs: Mapping[str, Any] | None = None,
    ledger_path: str = LEDGER_RELATIVE_PATH,
    exclude_kit_telemetry: bool = True,
    suite: Mapping[str, Any] | None = None,
    runner_kind: str | None = None,
) -> dict[str, Any]:
    """The full identity a result is bound to (parent spec, Design decisions).

    *suite* (SPEC-NS-KIT-348, list-form commands.test only) binds one declared
    suite: its projected configuration digest replaces the configuration file's
    blob, and the suites' ledger files are outputs, not inputs (while their
    tracked bytes really are ledgers), so another suite's command, bound or
    ledger never changes this suite's identity. Absent, the
    identity is exactly the single-command identity.
    """
    if not isinstance(command, str) or not command.strip():
        raise LedgerError("identity needs the exact test command")
    if type(exclude_kit_telemetry) is not bool:
        raise LedgerRefusal('identity_policy_invalid')
    declared_runner = ledger_runner_kind(runner_kind)
    exempt = tuple(exempt)
    projected: tuple[str, ...] = ()
    ledger_paths: tuple[str, ...] = ()
    if suite is not None:
        # The configuration file is replaced by its projection; the suites'
        # ledgers are outputs exempt only while their tracked bytes are ledgers.
        projected = (suite['config_path'],)
        ledger_paths = tuple(suite['ledger_paths'])
        exempt = exempt + projected + ledger_paths
    identity = {
        "inputs_digest": compute_inputs_digest(repo, ref, exempt=exempt, command=command,
                                                exclude_kit_telemetry=exclude_kit_telemetry),
        "telemetry_exemption": {"schema_version": 1, "enabled": exclude_kit_telemetry,
                                "roots": list(_LEDGER_TELEMETRY_ROOTS)},
        "command": command,
        "selection": selection,
        "flags": list(flags),
        "env": dict(sorted((env or {}).items())),
        "toolchain": dict(sorted((toolchain or default_toolchain()).items())),
        "device_policy": dict(sorted((device_policy or {"simulator": "none", "data": "fresh-per-run"}).items())),
        "host": host if host is not None else platform.node(),
    }
    if declared_runner is not None:
        # SPEC-NS-KIT-347: bound only when declared, so undeclared identities keep their bytes.
        identity["runner_kind"] = declared_runner
    if inputs is not None:
        identity["inputs_digest"], identity["inputs"] = _ledger_policy_inputs(
            repo, ref, command, inputs, exempt, ledger_path, exclude_kit_telemetry, declared_runner,
            **({'projected': projected, 'ledger_paths': ledger_paths} if suite is not None else {}))
    if suite is not None:
        identity["suite"] = {"schema_version": 1, "name": suite['name'], "config_path": suite['config_path'],
                             "config_sha256": suite['config_sha256'], "ledger_paths": sorted(ledger_paths)}
    return identity


def reuse_decision(record: Any, identity: Mapping[str, Any], *, now: datetime) -> dict[str, Any]:
    """May this record stand in for a real full run of *identity*? (R5/R6.)"""
    if "inputs" in identity and identity["inputs"].get("mode") != "declared":
        return {"reuse": False, "reason": "input_policy_unresolved"}
    errors = verify_record(record)
    if errors:
        return {"reuse": False, "reason": "untrusted_receipt", "detail": errors[0]}
    digest = record["receipt_digest"]
    if record["identity_digest"] != identity_digest(identity):
        return {"reuse": False, "reason": "identity_changed", "record_digest": digest}
    if record.get("coverage") != "full" or record["counts"].get("unavailable"):
        return {"reuse": False, "reason": "partial_coverage", "record_digest": digest}
    expiry = _parse_iso(record["expires_at"])
    if expiry is None or expiry <= now:
        return {"reuse": False, "reason": "stale_receipt", "record_digest": digest}
    return {
        "reuse": True, "reason": "identity_match", "label": "reused",
        "record_digest": digest, "identity_digest": record["identity_digest"],
        "originating_run": record["originating_run"], "evidence_digest": record["evidence_digest"],
        **({"inputs": copy.deepcopy(identity["inputs"]), "inputs_digest": identity["inputs_digest"]}
           if "inputs" in identity else {}),
    }


def _native_timing_target(plan, out_dir, metrics_dir=None, *, install_root: Path):
    if metrics_dir is not None:
        return Path(metrics_dir)
    # The authoritative installed kit knows its own spec path. Never choose a
    # read-only verifier arm or execute a project module to discover it.
    install = Path(install_root).resolve()
    arms = [Path(path).resolve() for path in plan.get('arm_working_directories', {}).values()]
    if not any(install.is_relative_to(arm) for arm in arms) and (install / 'config.yaml').is_file():
        from spec_frontmatter import parse_spec_file
        if any(parse_spec_file(path).frontmatter.get('id') == plan.get('spec_id')
               for path in (install / 'specs').glob(str(plan.get('spec_id')) + '*.md')):
            return install / 'metrics'
    return Path(out_dir) / 'metrics'  # explicit private standalone observation


def _record_native_timing(plan, payload, *, out_dir, arm, suite, sample, invocation_identity=None, metrics_dir=None, install_root: Path | None=None):
    if plan.get('run_id'):
        from .native_timing import record_sample
    else:
        # Legacy unassigned observations retain checkpoint correlation; assigned
        # native runs carry their actual run and never query workflow state here.
        from timing_observations import record_sample
    try:
        record_sample(_native_timing_target(plan, out_dir, metrics_dir,
            install_root=install_root if install_root is not None else Path(__file__).resolve().parents[1]), str(plan['spec_id']), payload,
            arm=arm, suite=suite, sample=sample, run_id=plan.get('run_id'),
            invocation_identity=invocation_identity, budget_eligible=False)
    except (OSError, ValueError, TimeoutError) as error:
        print(f'warning: native timing observation unavailable: {error}', file=sys.stderr)


def persist_private(directory: Path, name: str, text: str) -> dict[str, Any]:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / name
    data = text.encode("utf-8", errors="replace")
    with open(path, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def bounded_summary(record: Mapping[str, Any], text: str, *, head: int = 5, tail: int = 20, width: int = 240) -> str:
    """Path, hash and a few head/tail lines: a marker can never be lost to transport truncation."""
    lines = text.splitlines()
    clip = lambda rows: [row[:width] for row in rows]  # noqa: E731
    return json.dumps({**record, "lines": len(lines), "head": clip(lines[:head]), "tail": clip(lines[-tail:])},
                      sort_keys=True)

