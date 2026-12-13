#!/usr/bin/env python3
"""
Nightshift Phase 1 Coordinator — /nightshift run implementation

Orchestrates the delegation of specs to implementation agents, manages context
pointers, handles gap reports, validates post-merge, and records coordinator
metrics. This is the authoritative entry point for spec execution when Argo
invokes /nightshift run.

Key responsibilities:
1. Pre-flight checks (spec readiness, git state, config validity)
2. Context pointer assembly (DevKB, .argo/, Cortex pointers, knowledge/)
3. Implementation agent brief generation
4. Agent delegation (via Agent tool)
5. Outcome handling (success → post-merge validation, gap → report, failure → log)
6. Coordinator-level metrics recording

Exit codes:
  0 — All specs completed (success or documented gap)
  1 — Pre-flight check failed
  2 — Implementation agent failed (not gap report)
  3 — Post-merge validation failed
"""

import sys
if __name__ == '__main__':
    sys.dont_write_bytecode = True

import json
import dependency_registry
import re
import sys
import hashlib
import time
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple
import subprocess
import yaml

from parallel_executor import (
    BoundedWorktreeDispatcher,
    ReleaseSurfaceLease,
    SerializedIntegrationQueue,
    TrackedTerminalFrontmatterProjector,
    WorktreeHandle,
    parallel_worker_limit,
)
from integration_broker import (
    DurableIntegrationReceiptAdapter,
    IntegrationBroker,
    IntegrationBrokerFeedbackAdapter,
)
import deployment_tiers
from kickoff_preflight import (clean_main, kickoff_admission, merge_preview, recheck_launch_admission,
    open_lane_heads, KickoffRefused)
from spec_artifacts import reports_root_for_spec_path
from scope_guard import AmbiguousSpecFile, find_spec_file  # BUG-NS-KIT-007
from spec_frontmatter import parse_spec_file
from status_store import StatusStore, StatusStoreError
from worktree_janitor import run_startup_janitor
from verifier_feedback import (
    FeedbackRuntimeAdapter,
    FeedbackState,
    FeedbackValidationError,
    reconcile_feedback,
    validate_verifier_verdict,
)
import managed_payload_provenance
from verification_report import candidate_revision_digest, validate_dispatch_identity

try:
    from preflight import run_install_admission
except Exception:  # pragma: no cover - deployed install may be incomplete
    run_install_admission = None  # type: ignore[assignment]

try:
    from jsonschema import ValidationError as JsonSchemaValidationError
    from jsonschema import validate as jsonschema_validate
except ImportError:
    JsonSchemaValidationError = None
    jsonschema_validate = None

try:
    import yaml
except ImportError:
    print("Error: PyYAML required. Install with: pip install pyyaml", file=sys.stderr)
    sys.exit(1)


class CoordinatorError(Exception):
    """Raised when coordinator encounters unrecoverable error."""
    pass


class EconomicsHold(CoordinatorError):
    """Soft review hold; no failed verdict, lifecycle transition or child signal."""


class SpecReadyError(Exception):
    """Raised when a spec is not ready to run."""
    pass


class GitError(Exception):
    """Raised when git operations fail."""
    pass


class SpecContractError(CoordinatorError):
    """Raised when a spec's required input or output artifact contract fails."""

    def __init__(self, message: str, *, status: str | None, error_type: str):
        super().__init__(message)
        self.status = status
        self.error_type = error_type


class ValidationError(CoordinatorError):
    """Raised when post-merge or cross-stack integration validation fails."""


class ManagedPayloadIntegrityError(CoordinatorError):
    """Raised when the admitted control-plane payload cannot be accepted."""


class ManagedPayloadSupersededError(ManagedPayloadIntegrityError):
    """The admitted release was superseded (SPEC-NS-KIT-007): re-admit and re-run, never accept."""

    def __init__(self, message: str, *, attempt_artifact: Optional[str] = None):
        super().__init__(message)
        self.attempt_artifact = attempt_artifact


class RunTokenCeilingExceeded(CoordinatorError):
    """A run spent more tokens than its configured refusal ceiling."""


DEFAULT_RUN_TOKEN_CEILING = 90_000_000
_TOKEN_USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


def run_token_ceiling(config: Dict[str, Any]) -> int:
    """Read a positive per-run ceiling, retaining the measured default on bad input."""
    value = config.get("run_token_ceiling", DEFAULT_RUN_TOKEN_CEILING)
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return DEFAULT_RUN_TOKEN_CEILING


def observed_token_spend(agent_result: Dict[str, Any]) -> int:
    """Sum provider-reported token fields without inspecting prompt content."""
    usage = agent_result.get("tokens_used", 0)
    if isinstance(usage, dict):
        return sum(max(0, int(usage.get(field, 0) or 0)) for field in _TOKEN_USAGE_FIELDS)
    try:
        return max(0, int(usage))
    except (TypeError, ValueError):
        return 0


# SPEC-NS-KIT-001 R3: the merge-to-main step honours the same advisory freeze
# lease as the pre-commit hook.  The read side has ONE implementation,
# hooks/main-freeze.sh (exit 3 = refuse, anything else = allow, warning on
# stderr); this seam only runs it.  A coordinator outage fails open (R5).
MAIN_FREEZE_REFUSED_EXIT = 3
MAIN_FREEZE_PROBE_TIMEOUT_S = 3.0


class MainFreezeVerdict(NamedTuple):
    blocked: bool
    message: str
    warning: str = ""


def _main_freeze_script(repo_root: Path) -> Optional[Path]:
    for candidate in (
        Path(__file__).resolve().parent / "hooks" / "main-freeze.sh",
        Path(repo_root) / ".nightshift" / "hooks" / "main-freeze.sh",
    ):
        if candidate.is_file():
            return candidate
    return None


def probe_main_freeze(
    repo_root: Path,
    *,
    script: Optional[Path] = None,
    runner: Callable[..., Any] = subprocess.run,
    timeout: float = MAIN_FREEZE_PROBE_TIMEOUT_S,
) -> MainFreezeVerdict:
    """One bounded freeze check for a merge into the checkout at ``repo_root``."""
    script = script or _main_freeze_script(repo_root)
    if script is None:
        return MainFreezeVerdict(False, "", "main-freeze probe not installed; freeze not checked")
    try:
        done = runner(
            [str(script), "check", "--assume-main"], cwd=str(repo_root),
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return MainFreezeVerdict(False, "", f"main-freeze probe failed ({type(error).__name__}); freeze not checked")
    if done.returncode == MAIN_FREEZE_REFUSED_EXIT:
        return MainFreezeVerdict(True, (done.stderr or "").strip())
    return MainFreezeVerdict(False, "", (done.stderr or "").strip())


def main_freeze_gate(
    repo_root: Path,
    inner: Optional[Callable[..., Any]],
    *,
    probe: Optional[Callable[[Path], MainFreezeVerdict]] = None,
) -> Callable[..., Any]:
    """Wrap the integration queue's authorization gate with the freeze check.

    The queue calls the gate before every merge attempt, so a refusal holds the
    candidate (``authorization_required``) and no merge commit lands.
    """
    check = probe or probe_main_freeze

    def gate(handle: Any, candidate_sha: str, head_drift: bool) -> Any:
        verdict = check(Path(repo_root))
        if verdict.warning:
            print(f"[nightshift coordinator] {verdict.warning}", file=sys.stderr)
        if verdict.blocked:
            return deployment_tiers.AuthorizationStatus(True, False, verdict.message, "main_freeze")
        if inner is not None:
            return inner(handle, candidate_sha, head_drift)
        return deployment_tiers.AuthorizationStatus(False, True, "no main freeze", None)

    return gate


class ExactSubstepCache:
    """Exact input-hash cache for deterministic, idempotent coordinator sub-steps."""

    NEVER_CACHE_LABELS = {
        'gating_test',
        'gating_tests',
        'test',
        'tests',
        'build',
        'validation',
        'post_merge_validation',
        'integration_gate',
    }

    def __init__(self, max_entries: int = 128):
        self.max_entries = max(1, int(max_entries))
        self._entries: OrderedDict[str, Any] = OrderedDict()
        self.hits = 0
        self.misses = 0
        self.bypasses = 0

    @staticmethod
    def input_hash(inputs: Any) -> str:
        payload = json.dumps(inputs, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @classmethod
    def is_cacheable(cls, label: str, *, volatile: bool = False, cacheable: bool = True) -> bool:
        if volatile or not cacheable:
            return False
        normalized = label.strip().lower().replace(" ", "_").replace("-", "_")
        return normalized not in cls.NEVER_CACHE_LABELS and not normalized.endswith("_test_run")

    def get_or_compute(
        self,
        label: str,
        inputs: Any,
        compute: Callable[[], Any],
        *,
        volatile: bool = False,
        cacheable: bool = True,
    ) -> Any:
        """Return cached result only when the full input hash and label match exactly."""
        if not self.is_cacheable(label, volatile=volatile, cacheable=cacheable):
            self.bypasses += 1
            return compute()

        key = f"{label}:{self.input_hash(inputs)}"
        if key in self._entries:
            self.hits += 1
            self._entries.move_to_end(key)
            return self._entries[key]

        self.misses += 1
        result = compute()
        self._entries[key] = result
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
        return result


def iso8601_now() -> str:
    """Return current timestamp in ISO 8601 format."""
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def normalize_command(command: Any) -> Optional[str]:
    """Normalize config command values to executable strings."""
    if command is None:
        return None
    if not isinstance(command, str):
        command = str(command)
    command = command.strip()
    return command or None


def _seconds_text(value: Any) -> str:
    """Render a declared bound without a spurious '.0' (SPEC-NS-KIT-348)."""
    return str(int(value)) if float(value).is_integer() else str(value)


def normalize_relative_path(path_value: Optional[str]) -> str:
    """Normalize project-relative paths for stack-root comparisons."""
    if path_value is None:
        return ""
    return str(path_value).replace("\\", "/").strip().strip("/")


def path_matches_root(path_value: str, root_value: Optional[str]) -> bool:
    """Return True when a relative file path falls under the given stack root."""
    root = normalize_relative_path(root_value or ".")
    path = normalize_relative_path(path_value)
    if root in ("", "."):
        return True
    return path == root or path.startswith(f"{root}/")


def load_yaml(path: Path) -> Dict[str, Any]:
    """Load a mapping YAML stream, merging documents in source order.

    Nightshift's shipped ``config.yaml`` uses ``---`` section separators. This
    helper remains safe for ordinary single-document YAML and preserves the
    existing CoordinatorError behavior for malformed input.
    """
    try:
        with open(path) as f:
            data: Dict[str, Any] = {}
            for document in yaml.safe_load_all(f):
                if isinstance(document, dict):
                    data.update(document)
        return data
    except yaml.YAMLError as e:
        raise CoordinatorError(f"YAML parse error in {path}: {e}")
    except FileNotFoundError:
        raise CoordinatorError(f"File not found: {path}")


def save_yaml(data: Dict[str, Any], path: Path) -> None:
    """Save dict as YAML file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'w') as f:
        yaml.dump(data, f, default_flow_style=False, sort_keys=False)


def git_is_clean(project_root: Path) -> bool:
    """Check if git tree is clean (no uncommitted changes)."""
    try:
        result = subprocess.run(
            ['git', 'status', '--porcelain'],
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=5
        )
        return result.returncode == 0 and not result.stdout.strip()
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def git_get_branch() -> Optional[str]:
    """Get current git branch name."""
    try:
        result = subprocess.run(
            ['git', 'rev-parse', '--abbrev-ref', 'HEAD'],
            capture_output=True,
            text=True,
            timeout=5
        )
        return result.stdout.strip() if result.returncode == 0 else None
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None


def read_spec_frontmatter(spec_file: Path) -> Tuple[Dict[str, Any], str]:
    """
    Read spec file and extract frontmatter + status.
    Returns: (frontmatter_dict, status_value)
    Raises: CoordinatorError if spec is malformed
    """
    try:
        with open(spec_file) as f:
            content = f.read()
    except FileNotFoundError:
        raise CoordinatorError(f"Spec file not found: {spec_file}")

    # Extract YAML frontmatter
    if not content.startswith('---'):
        raise CoordinatorError(f"Spec {spec_file} has no frontmatter")

    parts = content.split('---', 2)
    if len(parts) < 3:
        raise CoordinatorError(f"Spec {spec_file} malformed frontmatter")

    try:
        frontmatter = yaml.safe_load(parts[1])
    except yaml.YAMLError as e:
        raise CoordinatorError(f"YAML parse error in {spec_file}: {e}")

    if not isinstance(frontmatter, dict):
        raise CoordinatorError(f"Spec {spec_file} frontmatter is not a dict")

    status = frontmatter.get('status', 'unknown')
    return frontmatter, status


def extract_required_inputs(frontmatter: Dict[str, Any]) -> List[str]:
    """Return required input paths from top-level or nested context frontmatter."""
    values: List[str] = []

    top_level = frontmatter.get('required_inputs')
    if isinstance(top_level, list):
        values.extend(item for item in top_level if isinstance(item, str) and item.strip())

    context = frontmatter.get('context')
    if isinstance(context, dict):
        nested = context.get('required_inputs')
        if isinstance(nested, list):
            values.extend(item for item in nested if isinstance(item, str) and item.strip())

    seen = set()
    deduped: List[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            deduped.append(value)
    return deduped


def _load_schema_document(path: Path) -> Any:
    """Load a JSON or YAML document from disk."""
    suffix = path.suffix.lower()
    text = path.read_text(encoding='utf-8')
    if suffix == '.json':
        return json.loads(text)
    return yaml.safe_load(text)


def update_spec_status(
    spec_file: Path,
    *,
    status: str,
    message: str,
    error_type: Optional[str] = None,
) -> None:
    """Persist a status transition and failure context back to the spec frontmatter."""
    from spec_frontmatter import write_spec_frontmatter

    def mutate(frontmatter: Dict[str, Any]) -> Dict[str, Any]:
        frontmatter['status'] = status
        frontmatter['blocked_reason' if status == 'blocked' else 'failure_reason'] = message
        if status != 'blocked':
            frontmatter.pop('blocked_reason', None)
        if status != 'failed':
            frontmatter.pop('failure_reason', None)
        if error_type:
            frontmatter['error_type'] = error_type
        else:
            frontmatter.pop('error_type', None)
        return frontmatter

    write_spec_frontmatter(spec_file, mutate)


def set_spec_status(spec_file: Path, status: str, *, delivery_run_id: str | None = None, store: Any = None) -> None:
    """Persist status only after the shared delivered-closeout invariant."""
    if status == 'in_progress':
        from telemetry_state import settings
        if settings(spec_file.parent.parent)['in_progress_publication'] == 'status-store':
            from status_store import StatusStore
            selected = store or StatusStore.for_specs_dir(spec_file.parent)
            selected.publish_in_progress(spec_file,
                run_id=delivery_run_id or os.environ.get('NIGHTSHIFT_RUN_ID', ''),
                actor='coordinator')
            return
    if status == 'done':
        import lifecycle
        if lifecycle.delivery_protection(spec_file):
            from status_store import StatusStore
            lifecycle.validate_delivery_closeout(spec_file,
                store=store or StatusStore.for_specs_dir(spec_file.parent),
                delivery_run_id=delivery_run_id or os.environ.get('NIGHTSHIFT_RUN_ID', ''))
    from spec_frontmatter import write_spec_frontmatter

    def mutate(frontmatter: Dict[str, Any]) -> Dict[str, Any]:
        frontmatter['status'] = status
        frontmatter.pop('blocked_reason', None)
        frontmatter.pop('failure_reason', None)
        frontmatter.pop('error_type', None)
        return frontmatter

    write_spec_frontmatter(spec_file, mutate)


def verify_required_inputs(project_root: Path, frontmatter: Dict[str, Any], *, spec_file: Path | None = None) -> List[Path]:
    """Ensure required input files exist before a spec launches."""
    from verification_report import EXTERNAL_INPUT_PREFIX, required_external_input_findings, verifier_input_readiness
    required_inputs = extract_required_inputs(frontmatter)
    findings = required_external_input_findings(frontmatter)
    external = any(value.startswith(EXTERNAL_INPUT_PREFIX) for value in required_inputs)
    if findings or external or spec_file is not None:
        if findings:
            readiness = {"eligible": False, "reason": findings[0]}
        elif spec_file is None:
            readiness = {"eligible": False, "reason": "spec_baseline_missing"}
        else:
            readiness = verifier_input_readiness(project_root, spec_file)
        if not readiness["eligible"]:
            error = SpecContractError("verifier input readiness: " + readiness["reason"],
                                      status=None, error_type=readiness["reason"])
            error.readiness = readiness
            raise error
    resolved: List[Path] = []

    for rel_path in required_inputs:
        if rel_path.startswith(EXTERNAL_INPUT_PREFIX):
            continue
        path = project_root / rel_path
        if not path.exists():
            raise SpecContractError(
                f"required_inputs file not found: '{rel_path}'",
                status='blocked',
                error_type='required_inputs_missing',
            )
        resolved.append(path)

    return resolved


def load_required_input_context(project_root: Path, frontmatter: Dict[str, Any], *, spec_file: Path | None = None) -> List[Dict[str, str]]:
    """Load required input file contents for injection into the implementation brief."""
    payloads: List[Dict[str, str]] = []
    for path in verify_required_inputs(project_root, frontmatter, spec_file=spec_file):
        payloads.append(
            {
                'path': str(path.relative_to(project_root)),
                'content': path.read_text(encoding='utf-8'),
            }
        )
    return payloads


def verify_output_artifact(project_root: Path, frontmatter: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Verify a declared output artifact exists and optionally matches its schema."""
    rel_artifact = frontmatter.get('output_artifact')
    if not rel_artifact:
        return None

    artifact_path = project_root / rel_artifact
    if not artifact_path.exists():
        raise SpecContractError(
            f"output_artifact declared at '{rel_artifact}' but file was not produced",
            status='failed',
            error_type='output_artifact_missing',
        )

    result: Dict[str, Any] = {
        'output_artifact': rel_artifact,
        'exists': True,
    }

    rel_schema = frontmatter.get('output_schema')
    if not rel_schema:
        return result

    artifact_suffix = artifact_path.suffix.lower()
    if artifact_suffix not in {'.json', '.yaml', '.yml'}:
        result['schema_validation'] = 'skipped_unsupported_format'
        return result

    if jsonschema_validate is None:
        raise CoordinatorError(
            "jsonschema is required to validate output_schema for JSON/YAML artifacts. "
            "Install it with: pip install jsonschema"
        )

    schema_path = project_root / rel_schema
    schema = _load_schema_document(schema_path)
    payload = _load_schema_document(artifact_path)

    try:
        jsonschema_validate(instance=payload, schema=schema)
    except JsonSchemaValidationError as exc:
        raise SpecContractError(
            f"output_artifact schema validation failed for '{rel_artifact}': {exc.message}",
            status='failed',
            error_type='output_artifact_schema_mismatch',
        ) from exc

    result['schema_validation'] = 'passed'
    result['output_schema'] = rel_schema
    return result


def validate_spec_readiness(spec_file: Path, spec_id: str) -> None:
    """
    Validate that a spec is ready to run.
    Raises SpecReadyError if not ready.
    """
    frontmatter, status = read_spec_frontmatter(spec_file)

    # Status must be 'ready'
    if status != 'ready':
        raise SpecReadyError(f"Spec {spec_id} status is '{status}', not 'ready'")

    # Verify required frontmatter fields
    required = ['id', 'priority', 'layer', 'type', 'status', 'created']
    for field in required:
        if field not in frontmatter:
            raise SpecReadyError(f"Spec {spec_id} missing frontmatter field: {field}")

    # WARNING (non-blocking): check template_version
    template_version = frontmatter.get('template_version')
    if template_version != 2:
        print(f"WARNING: Spec {spec_id} does not have template_version: 2 "
              f"(found: {template_version}). Consider migrating to spec template v2.")


# SPEC-373: directory-scoped context folder names, preferred name first.
CONTEXT_FOLDER_NAMES = ('.agent-context', '.argo')


class ContextPointerAssembler:
    """Builds context pointer list for implementation agent."""

    def __init__(self, project_root: Path, config: Dict[str, Any], spec: Dict[str, Any], argo_home: Path, *, spec_file: Path | None = None):
        self.project_root = project_root
        self.config = config
        self.spec = spec
        self.spec_file = spec_file
        self.argo_home = argo_home

    def assemble(self) -> Dict[str, Any]:
        """Assemble full context pointer list."""
        return {
            'devkb': self._devkb_pointers(),
            'argo_folders': self._argo_folder_pointers(),
            'cortex': self._cortex_pointers(),
            'knowledge': self._knowledge_pointers(),
            'project_files': self._project_file_pointers(),
            'required_inputs': self._required_input_payloads(),
        }

    def _devkb_pointers(self) -> List[str]:
        """Suggest DevKB files based on project language and spec domain."""
        pointers = []
        language = self.config.get('project', {}).get('language', '').lower()

        # Language-based DevKB files
        lang_map = {
            'python': 'python.md',
            'swift': 'swift.md',
            'typescript': 'typescript.md',
            'javascript': 'javascript.md',
            'rust': 'rust.md',
            'go': 'go.md',
        }

        if language in lang_map:
            pointers.append(f"Argo Home/DevKB/{lang_map[language]}")

        # Always include common files
        pointers.extend([
            'Argo Home/DevKB/architecture.md',
            'Argo Home/DevKB/git.md',
        ])

        # Check if project uses Xcode/Swift
        if any((self.project_root / f).exists() for f in ['Package.swift', '*.xcodeproj']):
            pointers.append('Argo Home/DevKB/xcode.md')

        # Add tooling-specific files if applicable
        if any((self.project_root / f).exists() for f in ['.nightshift/hooks/pre-commit', 'Makefile']):
            pointers.append('Argo Home/DevKB/shell.md')

        return list(dict.fromkeys(pointers))  # Remove duplicates, preserve order

    def _argo_folder_pointers(self) -> List[str]:
        """Suggest context folders to check (project root + spec target dirs).

        SPEC-373: both `.agent-context/` and the legacy `.argo/` are recognized
        while installations migrate; in one directory the new name comes first.
        """
        pointers = []

        def add_context_folders(directory: Path) -> None:
            for name in CONTEXT_FOLDER_NAMES:
                folder = directory / name
                if folder.exists():
                    pointers.append(str(folder.relative_to(self.project_root)))

        # Always: project root context folders
        add_context_folders(self.project_root)

        # Target directories from spec context
        target_files = self.spec.get('context', {}).get('target_files', [])
        for target in target_files:
            target_path = self.project_root / target
            add_context_folders(target_path.parent)

        return list(dict.fromkeys(pointers))

    def _cortex_pointers(self) -> Dict[str, Any]:
        """Suggest Cortex tags to query and lookback window."""
        spec_type = self.spec.get('type', 'feature')
        language = self.config.get('project', {}).get('language', '').lower()

        tags = [language, spec_type]
        if 'tech_stack' in self.spec:
            tags.extend(self.spec.get('tech_stack', []))

        return {
            'tags': list(dict.fromkeys(tags)),
            'last_sessions': 3,
        }

    def _knowledge_pointers(self) -> List[str]:
        """Point to .nightshift/knowledge/ directory."""
        knowledge_dir = self.project_root / '.nightshift' / 'knowledge'
        if knowledge_dir.exists():
            return [str(knowledge_dir.relative_to(self.project_root))]
        return []

    def _project_file_pointers(self) -> List[str]:
        """Point to project-level docs and config."""
        pointers = []

        # Project's .claude/CLAUDE.md if it exists
        claude_md = self.project_root / '.claude' / 'CLAUDE.md'
        if claude_md.exists():
            pointers.append(str(claude_md.relative_to(self.project_root)))

        # config.yaml
        if (self.project_root / 'config.yaml').exists():
            pointers.append('config.yaml')

        return pointers

    def _required_input_payloads(self) -> List[Dict[str, str]]:
        """Load required input artifacts into context so the implementation agent can read them."""
        return load_required_input_context(self.project_root, self.spec, spec_file=self.spec_file)


class CoordinatorMetrics:
    """Records coordinator-level metrics per run."""

    def __init__(self, metrics_dir: Path):
        self.metrics_dir = metrics_dir
        self.metrics_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = f"run-{datetime.now().strftime('%Y-%m-%d-%H%M%S')}"
        self.started_at = iso8601_now()
        self.data = {
            'run_id': self.run_id,
            'started_at': self.started_at,
            'completed_at': None,
            'coordinator_model': None,
            'specs_queued': 0,
            'specs_completed': 0,
            'specs_failed': 0,
            'specs_gapped': 0,
            'specs_skipped': 0,
            'post_merge_validations': [],
            'integration_gates': [],
            'warnings': [],
            'artifact_verifications': [],
            'cascade_blocks': [],
            'coordinator_overhead_s': 0,
            'total_wall_time_s': 0,
        }

    def save(self) -> Path:
        """Save metrics to .nightshift/metrics/coordinator/"""
        run_dir = self.metrics_dir / 'coordinator'
        run_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime('%Y-%m-%d_%H%M%S')
        metrics_file = run_dir / f"{timestamp}_run.yaml"
        save_yaml(self.data, metrics_file)
        return metrics_file

    def record_completion(self, wall_time_s: float, overhead_s: float):
        """Mark run complete with timing."""
        self.data['completed_at'] = iso8601_now()
        self.data['total_wall_time_s'] = int(wall_time_s)
        self.data['coordinator_overhead_s'] = int(overhead_s)


class GapReportGenerator:
    """Generates structured gap reports when implementation agent stops."""

    def __init__(self, reports_dir: Path):
        self.reports_dir = reports_dir

    def create(
        self,
        spec_id: str,
        spec_file: str,
        gap_type: str,
        phase_stopped: int,
        research_attempts: int,
        summary: str,
        what_tried: List[str],
        what_would_unblock: List[str],
        partial_work: Optional[Dict[str, str]] = None,
    ) -> Path:
        """
        Create and save a gap report.
        gap_type: spec_gap | context_gap | domain_gap | tooling_gap
        """
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime('%Y-%m-%dT%H:%M:%SZ')
        report_file = self.reports_dir / f"GAP-{spec_id}-{timestamp.replace(':', '')}.md"

        markdown = self._generate_markdown(
            spec_id, spec_file, gap_type, phase_stopped, research_attempts,
            summary, what_tried, what_would_unblock, partial_work
        )

        with open(report_file, 'w') as f:
            f.write(markdown)

        # Also save as YAML for metrics
        yaml_file = self.reports_dir / f"GAP-{spec_id}-{timestamp.replace(':', '')}.yaml"
        yaml_data = {
            'spec_id': spec_id,
            'spec_file': spec_file,
            'timestamp': timestamp,
            'gap_type': gap_type,
            'phase_stopped': phase_stopped,
            'research_attempts': research_attempts,
            'time_before_stop_s': 0,  # Would be filled by implementation agent
            'tokens_before_stop': 0,
            'summary': summary,
            'what_tried': what_tried,
            'what_would_unblock': what_would_unblock,
            'partial_work': partial_work or {},
        }
        save_yaml(yaml_data, yaml_file)

        return report_file

    def _generate_markdown(
        self, spec_id, spec_file, gap_type, phase, attempts,
        summary, tried, unblock, partial
    ) -> str:
        """Generate markdown gap report."""
        markdown = f"""---
spec_id: {spec_id}
spec_file: {spec_file}
timestamp: {iso8601_now()}
gap_type: {gap_type}
phase_stopped: {phase}
research_attempts: {attempts}
---

# Gap Report: {spec_id}

## What I was trying to do

{summary}

## What's missing or unclear

{summary}

## What I tried

"""
        for attempt in tried:
            markdown += f"- {attempt}\n"

        markdown += "\n## What would unblock this\n\n"
        for suggestion in unblock:
            markdown += f"- {suggestion}\n"

        if partial:
            markdown += f"\n## Partial work (if any)\n\n"
            if partial.get('branch'):
                markdown += f"Branch: {partial['branch']}\n"
            if partial.get('commit'):
                markdown += f"Commit: {partial['commit']}\n"
            if partial.get('description'):
                markdown += f"\n{partial['description']}\n"

        return markdown


class IntegrationFailureReportGenerator:
    """Writes cross-stack integration failure reports for main specs."""

    def __init__(self, reports_dir: Path):
        self.reports_dir = reports_dir

    def create(
        self,
        *,
        main_spec_id: str,
        child_results: List[Dict[str, Any]],
        validation_output: str,
        related_stacks: List[str],
    ) -> Path:
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime('%Y-%m-%dT%H%M%SZ')
        report_path = self.reports_dir / f"integration-failure-{main_spec_id}-{timestamp}.md"

        lines = [
            f"# Integration Failure: {main_spec_id}",
            "",
            f"- Main spec: `{main_spec_id}`",
            f"- Generated: `{iso8601_now()}`",
            f"- Related stacks checked: {', '.join(related_stacks) if related_stacks else 'none'}",
            "",
            "## Children Merged",
            "",
        ]

        for index, child in enumerate(child_results, start=1):
            changed_files = child.get('files_changed') or []
            lines.append(
                f"{index}. `{child['spec_id']}`"
                f" (stack: `{child.get('stack') or 'default'}`, branch: `{child.get('branch') or 'unknown'}`)"
            )
            if changed_files:
                for rel_path in changed_files:
                    lines.append(f"   - {rel_path}")
            else:
                lines.append("   - (no changed files reported)")

        lines.extend(
            [
                "",
                "## Validation Output",
                "",
                "```text",
                validation_output.rstrip() or "(no output)",
                "```",
                "",
            ]
        )

        report_path.write_text("\n".join(lines), encoding='utf-8')
        return report_path


class PostMergeValidator:
    """Validates that post-merge main branch still passes tests."""

    def __init__(self, project_root: Path, config: Dict[str, Any]):
        self.project_root = project_root
        self.config = config
        self.activity_context = None

    def _stack_profile(self, frontmatter: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Resolve a stack profile for the given spec frontmatter, if any."""
        if not frontmatter:
            return None
        stack_name = frontmatter.get('stack')
        if not stack_name:
            return None
        stacks = self.config.get('stacks')
        if not isinstance(stacks, dict):
            return None
        profile = stacks.get(stack_name)
        return profile if isinstance(profile, dict) else None

    def _test_timeout(self, commands: Dict[str, Any]) -> int:
        """Resolve the configured test timeout."""
        timeout = commands.get('test_timeout_s', self.config.get('commands', {}).get('test_timeout_s', 300))
        try:
            timeout_value = int(timeout)
        except (TypeError, ValueError):
            timeout_value = 300
        return 300 if timeout_value <= 0 else timeout_value

    def _run_command(self, command: Optional[str], *, label: str, timeout: int) -> Tuple[bool, str]:
        """Run one validation command and capture combined output."""
        normalized = normalize_command(command)
        if not normalized:
            return True, f"{label} skipped (not configured)"

        known_context = getattr(self, '_known_flaky_context', None)
        if known_context is not None:
            self._known_flaky_native = None
        limitation_capture = getattr(self, '_known_limitations_context', None) is not None
        if limitation_capture:
            self._known_limitations_native = None  # SPEC-NS-KIT-271: raw native exit, retained as observed
        import uuid
        episode_id = 'command-' + uuid.uuid4().hex
        category = 'tests' if 'test' in label.lower() else 'scripts' if 'build' in label.lower() else 'tool'
        def boundary(kind):
            if self.activity_context is None:
                return
            store, spec_id, run_id = self.activity_context
            try:
                store.record_activity_event(spec_id=spec_id, run_id=run_id, episode_id=episode_id,
                    event_id=episode_id + ':' + kind, category=category, kind=kind, at=datetime.now(timezone.utc).isoformat(),
                    actor='agent:coordinator', source='coordinator',
                    phase=category + ('_execution' if kind == 'start' else '_complete'), next_action='inspect_result')
            except Exception:
                pass  # Unavailable telemetry cannot change command acceptance; missing boundaries stay unclassified.
        boundary('start')
        try:
            result = subprocess.run(
                normalized,
                shell=True,
                cwd=self.project_root,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as error:
            if known_context is not None:
                self._known_flaky_native = {'native_exit': None, 'native_timed_out': True,
                    'stdout': str(error.stdout or ''), 'stderr': str(error.stderr or '')}
            return False, f"{label} timed out ({timeout}s)"
        except Exception as exc:  # pragma: no cover - defensive wrapper
            return False, f"{label} error: {exc}"
        finally:
            boundary('end')

        if known_context is not None:
            self._known_flaky_native = {'native_exit': result.returncode, 'native_timed_out': False,
                'stdout': result.stdout, 'stderr': result.stderr}
        if limitation_capture:
            self._known_limitations_native = result.returncode
        combined_output = "\n".join(
            chunk for chunk in [result.stdout.strip(), result.stderr.strip()] if chunk
        ).strip()
        if result.returncode != 0:
            failure_output = combined_output or "(no output)"
            return False, f"{label} failed:\n{failure_output}"

        success_output = combined_output or "(no output)"
        return True, f"{label} passed:\n{success_output}"

    @staticmethod
    def _suite_plan(commands: Dict[str, Any]) -> Tuple[Any, Optional[str]]:
        """SPEC-NS-KIT-348: (plan, None) for list-form commands.test, (None, error) when invalid.

        (None, None) for a string commands.test, which keeps the unchanged path.
        """
        import run_validation as suite_commands
        try:
            return suite_commands.plan_for(commands), None
        except suite_commands.TestSuitesError as error:
            return None, f"commands.test is invalid: {error}"

    def _run_test_build(self, plan: Any, *, label: str) -> Tuple[bool, str]:
        """The declared shared build: once, under its own bound, charged to no suite."""
        if plan is None or plan.build is None:
            return True, ''
        passed, output = self._run_command(plan.build.command, label=label, timeout=plan.build.timeout_s)
        if not passed:
            state = 'timed out after ' + _seconds_text(plan.build.timeout_s) + 's' if output.startswith(f"{label} timed out (") else 'failed'
            return False, f"commands.test_build {state}\n\n{output}"
        return True, output

    def _run_suite_plan(self, plan: Any, *, label: str, build_label: str) -> Tuple[bool, str, List[str]]:
        """Build once, then every suite under its own bound; (passed, named failure, outputs)."""
        passed, output = self._run_test_build(plan, label=build_label)
        outputs = [output] if output else []
        if not passed:
            return False, output.split('\n', 1)[0], outputs
        failures = []
        for suite in plan.suites:
            suite_label = f"{label} [{suite.name}]"
            passed, output = self._run_command(suite.command, label=suite_label, timeout=suite.timeout_s)
            outputs.append(output)
            if not passed:
                failures.append(self._suite_failure(suite.name, suite.timeout_s, output.startswith(f"{suite_label} timed out (")))
        return not failures, "; ".join(failures), outputs

    @staticmethod
    def _stack_list_error(stack_name: Any) -> str:
        """SPEC-NS-KIT-348 (owner decision B): list-form suites are top-level only."""
        return (f"commands.test is invalid: stacks.{stack_name}.commands.test cannot be a list; "
                "declare list-form suites in the top-level commands.test")

    @staticmethod
    def _suite_failure(name: str, timeout_s: float, timed_out: bool) -> str:
        state = 'timed out after ' + _seconds_text(timeout_s) + 's' if timed_out else 'failed'
        return f"commands.test suite {name!r} {state}"

    def validate(self, frontmatter: Optional[Dict[str, Any]] = None) -> Tuple[bool, Optional[str], Dict[str, Any]]:
        """Run post-merge build + test for one spec using stack-aware commands when present."""
        commands = self.config.get('commands', {})
        stack_profile = self._stack_profile(frontmatter)
        if stack_profile and isinstance(stack_profile.get('commands'), dict):
            commands = stack_profile['commands']

        build_cmd = normalize_command(commands.get('build'))
        plan, plan_error = self._suite_plan(commands)
        if stack_profile is not None and commands is stack_profile.get('commands') and isinstance(commands.get('test'), list):
            plan, plan_error = None, self._stack_list_error(frontmatter.get('stack'))
        test_cmd = None if plan is not None or plan_error else normalize_command(commands.get('test'))
        timeout = self._test_timeout(commands)

        metadata: Dict[str, Any] = {
            'stack': frontmatter.get('stack') if frontmatter else None,
            'build_command': build_cmd,
            'test_command': test_cmd,
        }
        if plan_error is not None:
            metadata.update(suite_status='failed', output=plan_error)
            return False, plan_error, metadata
        if plan is not None:
            metadata['test_suites'] = plan.declaration()

        suite_record = getattr(self, '_suite_selection', None)
        test_commands = (suite_record['commands'] if suite_record is not None
                         else plan.commands if plan is not None else ([test_cmd] if test_cmd else []))
        metadata.update({'suite_selection': suite_record, 'verification_lane': suite_record['verification_lane']} if suite_record is not None else {})
        metadata['test_commands'] = list(test_commands)
        metadata['test_command'] = test_commands[0] if len(test_commands) == 1 else None
        metadata['suite_status'] = 'pending' if test_commands else 'skipped'
        if suite_record is not None and not suite_record['executable']:
            metadata['suite_status'] = 'unavailable'
            return False, 'suite_full_command_unavailable', metadata

        if not build_cmd and not test_commands:
            metadata['skipped'] = True
            return True, None, metadata

        outputs: List[str] = []
        known_context = getattr(self, '_known_flaky_context', None)
        settlements = []
        # SPEC-NS-KIT-271: absent context (no catalog anywhere) keeps strict
        # behaviour and adds no metadata fields.
        limitation_context = getattr(self, '_known_limitations_context', None)
        limitation_settlements: List[Dict[str, Any]] = []
        if limitation_context is not None:
            added = limitation_context.candidate_authority_events()
            if added:
                metadata['known_limitations_candidate_authority_events'] = added
                metadata['suite_status'] = 'failed'
                return False, 'known_limitations_candidate_authority_edit', metadata
        if known_context is not None:
            metadata['known_flaky_register_findings'] = list(known_context['register'].errors)
            metadata['known_flaky_settlements'] = settlements

        if build_cmd:
            passed, output = self._run_command(build_cmd, label="Build", timeout=timeout)
            outputs.append(output)
            if not passed:
                metadata['output'] = "\n\n".join(outputs)
                return False, metadata['output'], metadata

        # Optional qualification never changes non-test command policy. The
        # absent-register command sequence and metadata stay unchanged.
        if known_context is not None and not known_context['register'].errors:
            for key, label in [('lint', 'Lint'), ('type_check', 'Type check')]:
                command = normalize_command(commands.get(key))
                if command:
                    passed, output = self._run_command(command, label=label, timeout=timeout)
                    outputs.append(output)
                    if not passed:
                        metadata['output'] = "\n\n".join(outputs)
                        return False, metadata['output'], metadata

        domain_qualification = getattr(self, '_domain_qualification', None)
        if domain_qualification is not None and test_commands and known_context is None:
            from nightshift_verification.domain_qualification import Qualification
            try:
                if type(domain_qualification) is not Qualification:
                    raise ValueError('domain_controller_qualification_required')
                result = domain_qualification.run(expected_commands=test_commands,
                    working_directory=self.project_root, timeout_s=timeout)
            except (ValueError, OSError, subprocess.SubprocessError, StatusStoreError) as error:
                metadata['suite_status'] = 'failed'
                metadata['output'] = 'Domain qualification refused: ' + str(error)
                return False, metadata['output'], metadata
            metadata['domain_qualification'] = result
            if result.get('fallback') is True:
                try:
                    suite_record = domain_qualification.full_fallback()
                except (ValueError, OSError, subprocess.SubprocessError) as error:
                    metadata['suite_status'] = 'failed'
                    metadata['output'] = 'Domain full fallback refused: ' + str(error)
                    return False, metadata['output'], metadata
                test_commands = suite_record['commands']
                metadata.update(suite_selection=suite_record, verification_lane=suite_record['verification_lane'],
                                test_commands=list(test_commands), test_command=test_commands[0])
                outputs.append('Domain reuse unavailable; running fresh full verification')
            else:
                passed = result.get('passed') is True
                metadata['suite_status'] = 'passed' if passed else 'failed'
                summary = ''
                if passed:
                    composition = result['composition']
                    labels = [row['label'] for row in composition['suites'].values()]
                    summary = (f" (cases={composition['case_count']}, executed={labels.count('executed')}, "
                               f"reused={labels.count('reused')})")
                outputs.append('Domain qualification ' + ('passed' if passed else 'failed') + summary)
                metadata['output'] = '\n\n'.join(outputs)
                return passed, None if passed else metadata['output'], metadata

        if plan is not None and test_commands:
            passed, output = self._run_test_build(plan, label="Test build")
            if output:
                outputs.append(output)
            if not passed:
                metadata['suite_status'] = 'failed'
                metadata['output'] = "\n\n".join(outputs)
                return False, metadata['output'], metadata
        suite_failures: List[Tuple[str, str]] = []
        for test_cmd in test_commands:
            capture = getattr(self, '_ledger_test_runner', None)
            if known_context is not None:
                self._known_flaky_native = None
            suite = None
            if plan is not None:
                try:
                    suite = plan.suite_for(test_cmd)
                except ValueError as error:
                    metadata['suite_status'] = 'failed'
                    metadata['output'] = str(error)
                    return False, metadata['output'], metadata
            command_timeout = suite.timeout_s if suite is not None else timeout
            label = f"Tests [{suite.name}]" if suite is not None else "Tests"
            if capture is None:
                passed, output = self._run_command(test_cmd, label=label, timeout=command_timeout)
                timed_out = output.startswith(f"{label} timed out (")
            else:
                passed, output, native = capture(test_cmd, command_timeout)
                timed_out = native.get('native_timed_out') is True
                if suite is not None:
                    metadata.setdefault('ledger_native_suites', {})[suite.name] = native
                    output = f"{label}: {output}"
                metadata['ledger_native'] = native
            if known_context is not None:
                from known_flaky import settle_native, publish_visibility, aggregate
                observation = native.get('_known_flaky_observation') if capture is not None else self._known_flaky_native
                if observation is not None:
                    settlement = settle_native(known_context, observation, command=test_cmd)
                    settlements.append(settlement)
                    metadata['known_flaky'] = aggregate([{'known_flaky': row} for row in settlements])
                    try:
                        publish_visibility(known_context, settlements)
                    except (OSError, ValueError) as error:
                        metadata['known_flaky_visibility_error'] = str(error)
                        if metadata['known_flaky']['waived_count']:
                            metadata['suite_status'] = 'failed'
                            return False, 'known_flaky_visibility_unavailable', metadata
                    if not passed and settlement['qualified_pass']:
                        passed = True  # qualification only; retain the actual native exit/output
                        output += "\nknown_flaky_waived: count=" + str(settlement['waived_count'])
            if not passed and limitation_context is not None and not timed_out:
                native_exit = (native.get('native_exit') if capture is not None
                               else getattr(self, '_known_limitations_native', None))
                limitation = limitation_context.settle_suite(
                    stage='suite:' + (suite.name if suite is not None else 'tests'), output=output,
                    native_exit=native_exit, command=test_cmd)
                limitation_settlements.append(limitation)
                metadata['known_limitations'] = limitation_context.aggregate(limitation_settlements)
                if limitation['outcome'] == 'qualified_with_limitations':
                    passed = True  # nonblocking accepted_limitation; the native exit stays nonzero
                    output += ("\nknown_limitations_accepted: count=%d native_exit=%s (not a native pass)"
                               % (limitation['accepted'], native_exit))
            outputs.append(output)
            if not passed and suite is not None:
                # R2: every declared suite runs; the gate names each failure.
                suite_failures.append((suite.name, self._suite_failure(suite.name, suite.timeout_s, timed_out)))
                continue
            if not passed:
                metadata['suite_status'] = 'failed'
                metadata['output'] = "\n\n".join(outputs)
                return False, metadata['output'], metadata
        if suite_failures:
            metadata['suite_status'] = 'failed'
            metadata['failed_suites'] = [name for name, _ in suite_failures]
            metadata['output'] = "\n\n".join(outputs)
            return False, "; ".join(message for _, message in suite_failures) + "\n\n" + metadata['output'], metadata

        if test_commands:
            metadata['suite_status'] = ('known_flaky_waived' if any(row['qualified_pass'] for row in settlements) else 'passed')
            if any(row['outcome'] == 'qualified_with_limitations' for row in limitation_settlements):
                metadata['suite_status'] = 'qualified_with_limitations'
        metadata['output'] = "\n\n".join(outputs) if outputs else None
        return True, None, metadata

    def validate_integration(
        self,
        *,
        main_spec_id: str,
        related_stack_names: List[str],
    ) -> Tuple[bool, Optional[str], Dict[str, Any]]:
        """Run the cross-stack integration gate for a main spec."""
        known_context = getattr(self, '_known_flaky_context', None)
        if known_context is not None and not known_context['register'].errors:
            from known_flaky import publish_visibility, aggregate
            passed, error, metadata = self.validate()
            records = list(metadata.get('known_flaky_settlements') or [])
            related = []
            if passed:
                stacks = self.config.get('stacks', {})
                for name in related_stack_names:
                    profile = stacks.get(name, {}) if isinstance(stacks, dict) else {}
                    if not normalize_command((profile.get('commands') or {}).get('test')):
                        related.append({'stack': name, 'status': 'skipped', 'command': None})
                        continue
                    ok, detail, result = self.validate({'stack': name})
                    records.extend(result.get('known_flaky_settlements') or [])
                    related.append({'stack': name, 'status': 'passed' if ok else 'failed',
                                    'command': result.get('test_command'), 'known_flaky': result.get('known_flaky')})
                    if not ok:
                        passed, error = False, detail
                        break
            metadata.update(spec_id=main_spec_id, related_stacks=related_stack_names,
                            related_stack_tests=related, known_flaky_settlements=records,
                            known_flaky=aggregate([{'known_flaky': row} for row in records]),
                            integration_gate='known_flaky_waived' if passed and any(row['qualified_pass'] for row in records) else 'passed' if passed else 'failed')
            try:
                publish_visibility(known_context, records)
            except (OSError, ValueError):
                if any(row['qualified_pass'] for row in records):
                    return False, 'known_flaky_visibility_unavailable', metadata
            return passed, error, metadata

        commands = self.config.get('commands', {})
        build_cmd = normalize_command(commands.get('build'))
        plan, plan_error = self._suite_plan(commands)
        test_cmd = None if plan is not None or plan_error else normalize_command(commands.get('test'))
        timeout = self._test_timeout(commands)

        metadata: Dict[str, Any] = {
            'spec_id': main_spec_id,
            'build_command': build_cmd,
            'test_command': test_cmd,
            'related_stacks': related_stack_names,
            'related_stack_tests': [],
        }

        if known_context is not None:
            metadata['known_flaky_register_findings'] = list(known_context['register'].errors)

        if plan_error is not None:
            metadata.update(integration_gate='failed', output=plan_error)
            return False, plan_error, metadata
        if plan is not None:
            metadata['test_suites'] = plan.declaration()

        if not test_cmd and plan is None:
            metadata['integration_gate'] = 'skipped'
            metadata['warning'] = "No project-wide test suite configured -- integration gate skipped"
            return True, None, metadata

        outputs: List[str] = []
        # SPEC-NS-KIT-271 integration handoff (project-wide single command only;
        # suite plans and related stacks stay strict). Absent context: unchanged.
        limitation_context = getattr(self, '_known_limitations_context', None)
        limitation_qualified = False
        if limitation_context is not None:
            added = limitation_context.candidate_authority_events()
            if added:
                metadata.update(integration_gate='failed', known_limitations_candidate_authority_events=added)
                return False, 'known_limitations_candidate_authority_edit', metadata

        if build_cmd:
            passed, output = self._run_command(build_cmd, label="Project-wide build", timeout=timeout)
            outputs.append(output)
            if not passed:
                metadata['output'] = "\n\n".join(outputs)
                metadata['integration_gate'] = 'failed'
                return False, metadata['output'], metadata

        if plan is not None:
            passed, failure, suite_outputs = self._run_suite_plan(plan, label="Project-wide tests", build_label="Project-wide test build")
            outputs.extend(suite_outputs)
            if not passed:
                metadata['output'] = "\n\n".join(outputs)
                metadata['integration_gate'] = 'failed'
                return False, failure + "\n\n" + metadata['output'], metadata
        else:
            passed, output = self._run_command(test_cmd, label="Project-wide tests", timeout=timeout)
            if (not passed and limitation_context is not None
                    and not output.startswith("Project-wide tests timed out (")):
                native_exit = getattr(self, '_known_limitations_native', None)
                limitation = limitation_context.settle_suite(stage='suite:tests', output=output, native_exit=native_exit,
                                                             command=test_cmd)
                metadata['known_limitations'] = limitation_context.aggregate([limitation])
                if limitation['outcome'] == 'qualified_with_limitations':
                    passed = limitation_qualified = True  # native exit stays nonzero; not a native pass
                    output += ("\nknown_limitations_accepted: count=%d native_exit=%s (not a native pass)"
                               % (limitation['accepted'], native_exit))
            outputs.append(output)
            if not passed:
                metadata['output'] = "\n\n".join(outputs)
                metadata['integration_gate'] = 'failed'
                return False, metadata['output'], metadata

        stacks = self.config.get('stacks', {})
        for stack_name in related_stack_names:
            profile = stacks.get(stack_name, {}) if isinstance(stacks, dict) else {}
            stack_commands = profile.get('commands', {}) if isinstance(profile, dict) else {}
            if isinstance(stack_commands, dict) and (isinstance(stack_commands.get('test'), list)
                                                     or stack_commands.get('test_build') is not None):
                # Owner decision B: list-form suites are top-level only; refuse by name.
                failure = self._stack_list_error(stack_name)
                metadata['related_stack_tests'].append({'stack': stack_name, 'status': 'failed', 'command': None})
                metadata['output'] = "\n\n".join(outputs)
                metadata['integration_gate'] = 'failed'
                return False, failure + ("\n\n" + metadata['output'] if metadata['output'] else ''), metadata
            stack_test_cmd = normalize_command(stack_commands.get('test'))
            if not stack_test_cmd:
                metadata['related_stack_tests'].append(
                    {'stack': stack_name, 'status': 'skipped', 'command': None}
                )
                continue

            passed, output = self._run_command(
                stack_test_cmd,
                label=f"Related stack tests [{stack_name}]",
                timeout=self._test_timeout(stack_commands),
            )
            outputs.append(output)
            entry = {
                'stack': stack_name,
                'status': 'passed' if passed else 'failed',
                'command': stack_test_cmd,
            }
            metadata['related_stack_tests'].append(entry)
            if not passed:
                metadata['output'] = "\n\n".join(outputs)
                metadata['integration_gate'] = 'failed'
                return False, metadata['output'], metadata

        metadata['output'] = "\n\n".join(outputs)
        metadata['integration_gate'] = 'qualified_with_limitations' if limitation_qualified else 'passed'
        return True, None, metadata


class Coordinator:
    """Main coordinator orchestrator."""

    def __init__(
        self,
        project_root: Path,
        spec_files: List[Path],
        argo_home: Path,
        config: Optional[Dict[str, Any]] = None,
        completion_evidence_provider: Optional[Callable[[WorktreeHandle], Dict[str, Any]]] = None,
        authoring_provider: Optional[managed_payload_provenance.AuthoringProvider] = None,
        integrity_install: Optional[Path] = None,
        abandonment_provider: Optional[managed_payload_provenance.AbandonmentProvider] = None,
        main_freeze_probe: Optional[Callable[[Path], MainFreezeVerdict]] = None,
        economics_context_provider: Optional[Callable[[str, str], Dict[str, Any]]] = None,
        economics_clock: Optional[Callable[[], float]] = None,
        allow_overlap: bool = False,
        startup_status_store: Optional[StatusStore] = None,
    ):
        # SPEC-NS-KIT-001: injectable seam; the default runs hooks/main-freeze.sh.
        self._economics_context_provider = economics_context_provider
        self._main_freeze_probe = main_freeze_probe
        self.project_root = project_root
        self.spec_files = spec_files
        self.argo_home = argo_home
        self.config = config or self._load_config()
        self.allow_overlap = allow_overlap
        self._startup_status_store = startup_status_store
        try:
            self._kickoff_clean = clean_main(self.project_root,
                main_branch=str((self.config.get('git') or {}).get('main_branch', 'main')))
        except KickoffRefused as refusal:
            if refusal.reason != 'kickoff_main_tracked_changes' or not self._recover_sealed_startup(refusal.observation):
                raise CoordinatorError(f"{refusal.reason}: {refusal.observation.get('tracked', [])}") from refusal
            # Recovery is an ordinary authenticated metadata commit, never a dirty allowance.
            self._kickoff_clean = clean_main(self.project_root,
                main_branch=str((self.config.get('git') or {}).get('main_branch', 'main')))
        # No metrics/report directory is created before the tracked-main check.
        self.metrics = CoordinatorMetrics(project_root / '.nightshift' / 'metrics')
        self.gap_reporter = GapReportGenerator(project_root / '.nightshift' / 'reports')
        self.integration_reporter = IntegrationFailureReportGenerator(project_root / 'reports' / '_wip')
        self.validator = PostMergeValidator(project_root, self.config)
        self._integrity_receipts: Dict[str, Dict[str, Any]] = {}
        self._shared_admission: Dict[str, Any] | None = None
        self._shared_integrity_failed = False
        # Parent-only seam. Worker results are never consulted for completion
        # acceptance; an unwired provider is an explicit fail-closed state.
        self._completion_evidence_provider = completion_evidence_provider
        self._authoring_provider = authoring_provider
        self._integrity_install = integrity_install
        self._abandonment_provider = abandonment_provider
        from loop_events import RunEventLog
        self._economics_log = RunEventLog(self._install_root(), self.metrics.run_id,
            economics_provider=self._economics_event_context, clock=economics_clock)


    def _recover_sealed_startup(self, observation: dict) -> bool:
        """Resume only an existing parent-sealed projection before kickoff cleanliness."""
        from status_store import default_db_path_for_specs_dir
        from spec_artifacts import derive_terminal_first_projection, validate_unchecked_le_recovery_worktree
        root = Path(observation['main_checkout']).resolve()
        if self.project_root.resolve() != Path(observation['project_root']).resolve():
            return False
        store = self._startup_status_store
        if store is None:
            specs_dir = self.project_root / 'specs'
            if not specs_dir.is_dir():
                specs_dir = self.project_root / '.nightshift' / 'specs'
            db = default_db_path_for_specs_dir(specs_dir)
            # A refused startup must not manufacture a new empty status authority.
            if db.is_symlink() or not db.is_file():
                return False
            store = StatusStore(db)
        store.require_repository(root)
        projector = TrackedTerminalFrontmatterProjector(root, store)
        plans = []
        owned = set()
        for path in self.spec_files:
            spec_id = read_spec_frontmatter(path)[0].get('id')
            state = store.get_state(spec_id)
            if not state or state.get('status') not in {'done', 'blocked'}:
                continue
            run_id = state.get('run_id')
            decision = store.get_terminal_decision(spec_id, run_id)
            if not decision or state.get('status') != decision.get('decision') or state.get('payload', {}).get('terminal_decision_id') != decision.get('decision_id'):
                continue
            history = store.get_terminal_projection_history(spec_id, run_id)
            unchecked = [row['payload'] for row in history if row['payload'].get('event') == 'terminal_frontmatter_unchecked_le_recovery']
            receipt = next((row['payload'] for row in reversed(history) if row['payload'].get('phase') == 'started'), None)
            relative = Path(path).resolve().relative_to(root).as_posix()
            if unchecked:
                from spec_artifacts import derive_terminal_unchecked_le_recovery
                seal = unchecked[0]
                handle = projector._unchecked_recovery_handle(seal['owner'])
                if handle.spec_id != spec_id or handle.terminal_run_id != run_id or Path(handle.canonical_spec_path).resolve() != Path(path).resolve():
                    raise StatusStoreError('startup unchecked recovery owner identity mismatch')
                projector._unchecked_recovery_owner(handle, decision, seal['owner'])
                failure = next((row for row in history if row['event_id'] == seal['request']['original_failure_event_id']), None)
                closure, trailers, binding = derive_terminal_unchecked_le_recovery(
                    root, spec_id, run_id, decision, failure, relative, seal['request'])
                from status_store import _json_dumps
                if (seal.get('decision_sha256') != hashlib.sha256(_json_dumps(decision).encode()).hexdigest()
                    or binding != seal['binding'] or binding['recovery_base_head'] != observation['main_commit']
                    or {name: hashlib.sha256(data).hexdigest() for name, data in closure.items()} != seal['closure_sha256']
                    or '\n'.join(trailers) != seal['terminal_trailers']):
                    raise StatusStoreError('startup unchecked recovery sealed target mismatch')
                validate_unchecked_le_recovery_worktree(root, binding, closure, sealed=True)
                if owned.intersection(closure):
                    raise StatusStoreError('startup projection closures overlap')
                owned.update(closure)
                plans.append((handle, decision))
                continue
            if receipt is None:
                continue
            if (receipt.get('decision_id') != decision['decision_id'] or receipt.get('spec_path') != relative
                or receipt.get('terminal') != decision['decision']
                or receipt.get('base_head') != observation['main_commit']
                or receipt.get('repo_common_dir') != projector.repository_identity['repo_common_dir']
                or receipt.get('checkout_root') != projector.repository_identity['checkout_root']):
                raise StatusStoreError('startup projection seal identity mismatch')
            base = receipt['base_head']
            if 'completion_inputs' in receipt:
                closure, _ = derive_terminal_first_projection(root, spec_id, run_id, decision,
                    relative, base, receipt['completion_inputs'], publication_store=store)
                if {name: hashlib.sha256(data).hexdigest() for name, data in closure.items()} != receipt.get('closure_sha256'):
                    raise StatusStoreError('startup projection sealed closure mismatch')
            else:
                before, target = projector._base_projection_contract(base_head=base,
                    relative=relative, terminal=decision['decision'], spec_id=spec_id)
                if before != receipt.get('before_sha256') or target != receipt.get('expected_sha256'):
                    raise StatusStoreError('startup projection target mismatch')
                body = (root / relative).read_bytes()
                if hashlib.sha256(body).hexdigest() != target:
                    raise StatusStoreError('startup projection dirty bytes mismatch')
                closure = {relative: body}
                if receipt.get('publication') is not None:
                    from telemetry_state import validate_close_publication
                    extra, _ = validate_close_publication(root, relative, spec_id, run_id, receipt['publication'], store)
                    closure.update(extra)
            validate_unchecked_le_recovery_worktree(root, {'recovery_base_head': base}, closure, sealed=True)
            if owned.intersection(closure):
                raise StatusStoreError('startup projection closures overlap')
            owned.update(closure)
            plans.append((WorktreeHandle(spec_id, root, '', root, root,
                terminal_run_id=run_id, canonical_spec_path=Path(path)), decision))
        if not plans or not set(observation['tracked']) <= owned:
            return False
        for handle, decision in plans:
            projector.project(handle, decision)
        self._startup_status_store = store
        return True

    def _install_root(self) -> Path:
        if getattr(self, "_integrity_install", None) is not None:
            return Path(self._integrity_install).resolve()
        installed = self.project_root / ".nightshift"
        return installed if installed.is_dir() else Path(__file__).resolve().parent

    def _admit_managed_payload(self, spec_id: str) -> Dict[str, Any]:
        if run_install_admission is None:
            raise ManagedPayloadIntegrityError(
                "validate_install.py is unavailable; installation admission cannot run."
            )
        admission = run_install_admission(
            spec_id, install_root=self._install_root(), invocation_kind="coordinator",
            run_id=self.metrics.run_id,
        )
        if not admission.get("ok"):
            raise ManagedPayloadIntegrityError(
                admission.get("reason") or "Managed-payload admission is indeterminate."
            )
        if not admission.get("integrity_receipt_path") or not admission.get("integrity_receipt_sha256"):
            raise ManagedPayloadIntegrityError("Managed-payload admission produced no integrity receipt.")
        self._integrity_receipts[spec_id] = admission
        return admission

    def _worker_install_root(self, handle: WorktreeHandle) -> Path:
        if getattr(self, "_integrity_install", None) is not None:
            relative = self._install_root().relative_to(self.project_root.resolve())
            return handle.worktree_path / relative
        installed = handle.worktree_path / ".nightshift"
        return installed if installed.is_dir() else Path(__file__).resolve().parent

    def _ensure_shared_admission(self, *, fresh: bool = False) -> Dict[str, Any]:
        """Control-plane receipt against the parent install (SPEC-NS-KIT-007 R1/R2)."""
        if self._shared_admission is None or fresh:
            self._shared_admission = run_install_admission(
                None, install_root=self._install_root(), invocation_kind="coordinator",
                run_id=f"{self.metrics.run_id}-shared{'-re' if fresh else ''}",
            )
        return self._shared_admission

    def _check_shared_control_plane(self) -> Dict[str, Any] | None:
        """Return a failure dict, or None when the control plane is still the admitted one.

        A superseded control plane gets exactly one fresh shared admission and one
        re-check (R2). The worker's result receipt is never touched here.
        """
        for attempt in (0, 1):
            shared = self._ensure_shared_admission(fresh=attempt == 1)
            if not shared.get("ok"):
                self._shared_integrity_failed = True
                return {"ok": False, "outcome": "indeterminate", "reason_code": "NS-MPI-SHARED-ADMISSION", "scope": "shared"}
            result = managed_payload_provenance.verify_terminal_integrity(
                self._install_root(),
                spec_id="unselected",
                receipt_ref=str(shared.get("integrity_receipt_path")),
                receipt_sha256=str(shared.get("integrity_receipt_sha256")),
                run_id=str(shared.get("integrity_run_id") or f"{self.metrics.run_id}-shared"),
            )
            if result.ok:
                return None
            if attempt == 0 and result.reason_code == managed_payload_provenance.REASON_RELEASE_SUPERSEDED:
                continue
            self._shared_integrity_failed = True
            return {**result.to_dict(), "scope": "shared"}
        return None  # pragma: no cover

    def _close_worker_superseded(self, handle: WorktreeHandle, result: Dict[str, Any], specs_dir: Path | None) -> None:
        """R3: record the `superseded` outcome and return the spec to ready; keep branch and worktree."""
        spec_id = handle.spec_id
        attempt = result.get("artifact_path")
        run_id = str(handle.integrity_run_id or handle.terminal_run_id or self.metrics.run_id)
        payload = {
            "outcome": "superseded", "reason_code": result.get("reason_code"),
            "attempt_artifact": attempt, "attempt_sha256": result.get("artifact_sha256"),
            "branch": handle.branch_name, "worktree": str(handle.worktree_path),
        }
        spec_path = (specs_dir / f"{spec_id}.md") if specs_dir is not None else None
        store = StatusStore.for_specs_dir(specs_dir) if specs_dir is not None else None
        if store is None:
            return
        state = store.get_state(spec_id) or {}
        if state.get("status") == "ready" and (state.get("payload") or {}).get("attempt_artifact") == attempt:
            return  # already closed for this attempt; the gate may be re-entered
        reason = (f"outcome superseded: result receipt superseded by a sealed release "
                  f"(attempt artifact {attempt}); re-admit and re-run, old candidate not accepted")
        if spec_path is not None and spec_path.is_file():
            store.transition_commit_backed(
                spec_path, "ready", run_id=run_id, source="coordinator", reason=reason,
                evidence=[str(attempt)] if attempt else (), extra_payload=payload,
            )
        else:
            store.update_state(spec_id, "ready", run_id=run_id, source="coordinator", note=reason, payload=payload)

    def terminal_integrity_gate(self, handle: WorktreeHandle, *, specs_dir: Path | None = None) -> Dict[str, Any]:
        """Parent-owned terminal check: control plane first, then the worker-bound result receipt."""
        failure = self._check_shared_control_plane()
        if failure is not None:
            return failure
        install = self._worker_install_root(handle)
        if not handle.integrity_receipt_path or not handle.integrity_receipt_sha256:
            return {"ok": False, "outcome": "indeterminate", "reason_code": "NS-MPI-RECEIPT-MISSING", "scope": "worker"}
        worker = managed_payload_provenance.verify_terminal_integrity(
            install,
            spec_id=handle.spec_id,
            receipt_ref=handle.integrity_receipt_path,
            receipt_sha256=handle.integrity_receipt_sha256,
            run_id=handle.integrity_run_id,
            **({"authoring_provider": self._authoring_provider}
               if getattr(self, "_authoring_provider", None) is not None else {}),
        )
        result = {**worker.to_dict(), "scope": "worker"}
        if worker.reason_code == managed_payload_provenance.REASON_RELEASE_SUPERSEDED:
            # O1: never re-admit the result receipt and never accept the old candidate.
            result["acceptance_outcome"] = worker.outcome
            result["outcome"] = "superseded"
            self._close_worker_superseded(handle, result, specs_dir)
        elif worker.ok:
            # R4: a stored allow is logged and accepted, citing its artifact and prior attempts.
            self.metrics.data.setdefault("managed_payload_acceptance", []).append({
                "spec_id": handle.spec_id, "outcome": worker.outcome, "reason_code": worker.reason_code,
                "artifact_path": worker.artifact_path, "artifact_sha256": worker.artifact_sha256,
                "receipt_check": (worker.receipt_check or {}).get("check"),
                "prior_attempts": self._prior_attempt_refs(install, worker.artifact_path),
            })
        return result

    @staticmethod
    def _prior_attempt_refs(install: Path, artifact_path: Optional[str]) -> List[str]:
        """Attempt files recorded before this allow (slot artifact `prior_attempts` digests)."""
        if not artifact_path:
            return []
        try:
            digests = json.loads((install / artifact_path).read_text(encoding="utf-8")).get("prior_attempts") or []
        except (OSError, ValueError):
            return []
        attempts = install / managed_payload_provenance.ATTEMPTS_DIR
        return sorted(
            path.relative_to(install).as_posix() for path in attempts.glob("*.json")
            if any(path.name.endswith(f"-{digest}.json") for digest in digests)
        )

    def abandon_invalid_run(self, spec_id: str) -> Dict[str, Any]:
        """Parent-owned rejected-run recovery; never invoke acceptance or merge."""
        import unblock_spec
        selected = [path for path in self.spec_files
                    if str(read_spec_frontmatter(path)[0].get("id")) == spec_id]
        if len(selected) != 1:
            raise CoordinatorError("administrative recovery requires one selected spec")
        return unblock_spec.abandon_invalid_run(selected[0], self._install_root(),
            abandonment_provider=getattr(self, "_abandonment_provider", None))

    def _accept_managed_payload(self, spec_id: str) -> Dict[str, Any]:
        admission = self._integrity_receipts.get(spec_id)
        if admission is None:
            raise ManagedPayloadIntegrityError("Managed-payload integrity receipt is unavailable.")
        result = managed_payload_provenance.verify_terminal_integrity(
            self._install_root(),
            spec_id=spec_id,
            receipt_ref=str(admission["integrity_receipt_path"]),
            receipt_sha256=str(admission["integrity_receipt_sha256"]),
            run_id=str(admission.get("integrity_run_id") or self.metrics.run_id),
            **({"authoring_provider": self._authoring_provider}
               if getattr(self, "_authoring_provider", None) is not None else {}),
        )
        if result.reason_code == managed_payload_provenance.REASON_RELEASE_SUPERSEDED:
            raise ManagedPayloadSupersededError(
                f"Managed-payload result receipt superseded ({result.reason_code}); preserve the branch and "
                "worktree, take a new admission and re-run. The old candidate is never accepted.",
                attempt_artifact=result.artifact_path,
            )
        if not result.ok:
            raise ManagedPayloadIntegrityError(
                f"Managed-payload result acceptance denied ({result.reason_code}); preserve the divergent install and route the fix through canonical release."
            )
        return result.to_dict()

    def _load_config(self) -> Dict[str, Any]:
        """Load config.yaml from project."""
        config_file = self.project_root / '.nightshift' / 'config.yaml'
        if not config_file.exists():
            raise CoordinatorError(f"Config not found: {config_file}")
        return load_yaml(config_file)

    def parallel_dispatch_enabled(self) -> bool:
        """Whether this coordinator was explicitly configured for concurrency."""
        return parallel_worker_limit(self.config) is not None

    def build_parallel_dispatcher(self, *, start_worker, poll_worker) -> BoundedWorktreeDispatcher:
        """Create the opt-in dispatcher while retaining coordinator lifecycle ownership.

        The harness supplies the worker hooks; it never receives scheduling or
        durable-status authority.  Callers that omit a valid worker limit keep
        the established sequential ``run()`` path.
        """
        if not self.parallel_dispatch_enabled():
            raise CoordinatorError("parallel dispatch is disabled or invalid; using sequential mode")
        specs_dir = self.project_root / "specs"
        if not specs_dir.exists():
            specs_dir = self.project_root / ".nightshift" / "specs"
        repo_root = Path(
            subprocess.run(
                ["git", "rev-parse", "--show-toplevel"], cwd=self.project_root,
                capture_output=True, text=True, check=True,
            ).stdout.strip()
        )
        main_branch = str((self.config.get("git") or {}).get("main_branch", "main"))
        store = self._startup_status_store or StatusStore.for_specs_dir(specs_dir)
        store.require_repository(repo_root)
        selected_spec_ids = {
            str(read_spec_frontmatter(spec_file)[0].get("id"))
            for spec_file in self.spec_files
        }

        def admit_worker(spec_id, handle, _worker_run_id):
            if self._shared_integrity_failed:
                return {"ok": False, "admission": "deny", "reason": "shared managed payload integrity is untrusted"}
            # SPEC-NS-KIT-007 R1: the control-plane receipt is taken at launch against the
            # parent install; the worker's result receipt is bound to its own install below.
            if not self._ensure_shared_admission().get("ok"):
                self._shared_integrity_failed = True
                return {"ok": False, "admission": "deny", "reason": "shared managed payload admission failed"}
            install = self._worker_install_root(handle)
            return run_install_admission(
                spec_id, install_root=install, invocation_kind="coordinator",
                run_id=_worker_run_id,
            )

        return BoundedWorktreeDispatcher(
            repo_root=repo_root,
            project_root=self.project_root,
            specs_dir=specs_dir,
            config=self.config,
            status_store=store,
            start_worker=start_worker,
            poll_worker=poll_worker,
            janitor=lambda: run_startup_janitor(
                repo_root, self.project_root, main_branch=main_branch, status_store=store,
            ),
            admit_worker=admit_worker,
            dispatch_guard=lambda: not self._shared_integrity_failed,
            selected_spec_ids=selected_spec_ids,
            allow_overlap=self.allow_overlap,
        )

    def _execute_parallel_worker(
        self, spec_id: str, handle: WorktreeHandle, _worker_run_id: str,
    ) -> Dict[str, Any]:
        """Execute one isolated worker without granting integration authority."""
        source = next(
            (
                path for path in self.spec_files
                if read_spec_frontmatter(path)[0].get("id") == spec_id
            ),
            None,
        )
        if source is None:
            raise CoordinatorError(f"parallel worker was not selected by this coordinator: {spec_id}")
        try:
            relative = source.resolve().relative_to(self.project_root.resolve())
            worker_spec = handle.worktree_path / relative
        except ValueError:
            worker_spec = source
        frontmatter, _ = read_spec_frontmatter(worker_spec)
        verify_required_inputs(handle.worktree_path, frontmatter, spec_file=worker_spec)
        context = ContextPointerAssembler(
            handle.worktree_path, self.config, frontmatter, self.argo_home, spec_file=worker_spec,
        ).assemble()
        context['kickoff_preflight'] = {'permissions': handle.permission_status,
            'board': handle.board_observation, 'heartbeat_path': handle.heartbeat_path,
            'admission': handle.kickoff_observation}
        result = self._delegate_spec(
            spec_id, worker_spec,
            self._generate_agent_brief(spec_id, worker_spec, context),
        )
        self._enforce_run_token_ceiling(spec_id, worker_spec, result)
        self._record_merge_preview(spec_id, worker_spec, handle.branch_name)
        return result

    def _record_merge_preview(self, spec_id: str, spec_file: Path, candidate: str) -> dict:
        """Advisory only: serialized integration still performs its own real check."""
        try:
            preview = merge_preview(self.project_root, candidate,
                main_branch=str((self.config.get('git') or {}).get('main_branch', 'main')),
                open_heads=open_lane_heads(self.project_root, spec_file.parent, exclude_spec=spec_id))
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            preview = {'advisory': True, 'integration_authority': False, 'branches': [], 'outcome': 'unavailable'}
        self.metrics.data.setdefault('merge_previews', {})[spec_id] = preview
        return preview

    def _start_parallel_worker(
        self, spec_id: str, handle: WorktreeHandle, worker_run_id: str,
    ) -> Future:
        """Return an in-flight future owned by this coordinator's bounded pool."""
        pool = getattr(self, '_parallel_worker_pool', None)
        if pool is None:
            raise CoordinatorError("parallel worker pool is unavailable")
        return pool.submit(self._execute_parallel_worker, spec_id, handle, worker_run_id)

    @staticmethod
    def _poll_parallel_worker(worker: object) -> Optional[Dict[str, Any]]:
        """Return a completed worker result without granting it parent-side effects."""
        if not isinstance(worker, Future):
            return {"status": "failed", "reason": "invalid parallel worker handle"}
        if not worker.done():
            return None
        try:
            result = worker.result()
        except Exception as exc:  # worker failures become coordinator-owned terminal evidence
            return {
                "status": "failed",
                "reason": f"parallel worker raised {type(exc).__name__}: {exc}",
            }
        if not isinstance(result, dict):
            return {"status": "failed", "reason": "parallel worker returned a non-mapping result"}
        return result

    def _terminalize_parallel_blocked(
        self,
        status_store: StatusStore, *, spec_id: str, run_id: str | None,
        reason: str, payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Persist one immutable blocked choice, then project it to lifecycle."""
        if not run_id:
            raise ValueError("terminal run_id is required")
        current = status_store.get_state(spec_id)
        if (
            current is not None
            and current.get('status') in {'done', 'blocked'}
            and current.get('run_id') != run_id
        ):
            return False
        decision = status_store.record_terminal_decision(
            spec_id, run_id, 'blocked', source='coordinator', reason=reason,
            payload=payload or {},
        )
        current = status_store.get_state(spec_id)
        already_projected = (
            current is not None
            and current.get('status') == 'blocked'
            and current.get('run_id') == run_id
            and (current.get('payload') or {}).get('terminal_decision_id')
                == decision['decision_id']
        )
        if not already_projected:
            status_store.update_state(
                spec_id, 'blocked', run_id=run_id, source='coordinator',
                note=reason, payload={
                    **(payload or {}),
                    'terminal_decision_id': decision['decision_id'],
                },
            )
        spec_path = next((
            path for path in self.spec_files
            if read_spec_frontmatter(path)[0].get('id') == spec_id
        ), None)
        if spec_path is None:
            raise ValueError(f"canonical spec path missing for {spec_id}")
        handle = WorktreeHandle(
            spec_id, self.project_root, "", self.project_root, self.project_root,
            terminal_run_id=run_id, canonical_spec_path=spec_path,
        )
        TrackedTerminalFrontmatterProjector(
            self.project_root, status_store,
        ).project(handle, decision)
        return not already_projected

    @staticmethod
    def _recover_persisted_terminal_decisions(
        status_store: StatusStore, spec_ids: set[str], *,
        terminal_projector: Any = None,
        spec_paths: Optional[Dict[str, Path]] = None,
    ) -> Dict[str, str]:
        """Project interrupted choices under their original logical run IDs."""
        recovered: Dict[str, str] = {}
        for spec_id in sorted(spec_ids):
            current = status_store.get_state(spec_id)
            if current is None:
                continue
            run_id = current.get('run_id')
            if not isinstance(run_id, str) or not run_id:
                continue
            decision = status_store.get_terminal_decision(spec_id, run_id)
            if decision is None:
                continue
            current_terminal = current.get('status') in {'done', 'blocked'}
            if current_terminal:
                if (
                    current.get('status') != decision.get('decision')
                    or (current.get('payload') or {}).get('terminal_decision_id')
                        != decision.get('decision_id')
                ):
                    raise StatusStoreError(
                        f"durable terminal status conflicts with immutable decision for {spec_id}"
                    )
            else:
                status_store.update_state(
                    spec_id, decision['decision'], run_id=run_id,
                    source='coordinator_recovery',
                    note=decision.get('reason') or 'recovered immutable terminal decision',
                    payload={
                        **(decision.get('payload') or {}),
                        'terminal_decision_id': decision['decision_id'],
                        'recovered_projection': True,
                    },
                )
            if terminal_projector is not None:
                spec_path = (spec_paths or {}).get(spec_id)
                if spec_path is None:
                    raise ValueError(f"canonical spec path missing for {spec_id}")
                handle = WorktreeHandle(
                    spec_id, Path(spec_path).parent, "", Path(spec_path).parent,
                    Path(spec_path).parent, terminal_run_id=run_id,
                    canonical_spec_path=spec_path,
                )
                terminal_projector.project(handle, decision)
            recovered[spec_id] = str(decision['decision'])
        return recovered

    @staticmethod
    def _completion_artifact_bytes(
        handle: WorktreeHandle, revision: str, descriptor: Any,
    ) -> tuple[bytes, str]:
        """Read one hash-bound candidate artifact from the immutable revision."""
        if not isinstance(descriptor, dict):
            raise ValueError("artifact descriptor is missing")
        path = descriptor.get('path')
        expected_sha = descriptor.get('sha256')
        pure = PurePosixPath(path) if isinstance(path, str) else PurePosixPath('..')
        if not path or pure.is_absolute() or '..' in pure.parts:
            raise ValueError("artifact path is not a safe candidate-relative path")
        result = subprocess.run(
            ['git', 'show', f'{revision}:{pure.as_posix()}'],
            cwd=handle.worktree_path, capture_output=True,
        )
        if result.returncode != 0 or not result.stdout:
            raise ValueError(f"candidate artifact is missing or empty: {path}")
        observed_sha = hashlib.sha256(result.stdout).hexdigest()
        if expected_sha != observed_sha:
            raise ValueError(f"candidate artifact hash mismatch: {path}")
        return result.stdout, pure.as_posix()

    def _completion_handoff_coverage(self, handle, receipt, *, revision, source, report_path):
        """Fresh parent acceptance recomputes the original structural handoff binding."""
        from handoff_coverage import capture, require
        relative=source.resolve().relative_to(self.project_root.resolve()).as_posix()
        record=capture(handle.worktree_path,candidate=revision,spec_id=handle.spec_id,
            spec_path=relative,report_paths=[report_path],current_text=source.read_text(),
            authority_root=self.project_root,authorities=receipt.get('coverage_authorities'))
        require(record is not None,'coverage_binding_missing')
        require(receipt.get('handoff_coverage')==record,'coverage_binding_changed')
        context=receipt.get('risk_review')
        if context is not None:
            require(context.get('evidence',{}).get('handoff_coverage')==record,'coverage_dispatch_binding_changed')
        return record

    def _completion_risk_evidence(self, handle, receipt, verdict, *, revision, main_revision, source):
        """Validate risk through the same parent-only completion provider as other evidence.

        Raw context stays private. Only public policy, original hashes and the
        native pair's bounded acceptance receipt enter durable completion data.
        An unwired high-tier parent cannot fall back to a single verdict.
        """
        import verification_report as verification
        from risk_tier import capture_committed_risk, _risk_json_hash
        from confidence_gate import bind_parent_confidence_result
        confidence_review = bind_parent_confidence_result(receipt.get('confidence_gate'))
        relative = source.resolve().relative_to(self.project_root.resolve()).as_posix()
        context = receipt.get('risk_review')
        pair = None
        if context is None:
            assessment = capture_committed_risk(handle.worktree_path, self.project_root,
                baseline_ref=main_revision, head_ref=revision, spec_path=relative, spec_id=handle.spec_id,
                main_branch=str((self.config.get('git') or {}).get('main_branch', 'main')))
            if assessment['policy']['tier'] == 'high':
                raise ValueError('risk_high_review_context_missing')
        else:
            if not isinstance(context, dict) or set(context) != {'plan', 'evidence', 'peer'}:
                raise ValueError('risk_parent_review_context_invalid')
            plan, evidence = context['plan'], context['evidence']
            verification.validate_dispatch_identity(dispatch_plan=plan, containment_evidence=evidence,
                verdict=verdict, spec_id=handle.spec_id, run_id=handle.integrity_run_id,
                candidate_revision=revision)
            assessment = evidence['risk_assessment']
            if (assessment['context']['spec_path'] != relative
                    or assessment['context']['parent_root'] != str(self.project_root.resolve())):
                raise ValueError('risk_parent_review_source_mismatch')
            if (receipt.get('implementation_head_digest') != plan['implementation_head_digest']
                    or receipt.get('verifier_head_commit') != plan['head_commit']):
                raise ValueError('risk_parent_verifier_identity_mismatch')
            if assessment['policy']['tier'] == 'high':
                assignment = evidence['risk_review_assignment']
                if (receipt.get('verifier_id') != assignment['primary_verifier_id']
                        or receipt.get('implementer_ids', []) != assignment['implementer_ids']):
                    raise ValueError('risk_parent_verifier_issuer_mismatch')
                pair = verification.validate_risk_review_pair(plan, evidence, verdict, context['peer'],
                    candidate=revision, sampling_anchors=receipt.get('risk_sampling_anchors'))
            elif context['peer'] is not None:
                raise ValueError('risk_unexpected_peer_review')
        return {'confidence_review': confidence_review,
                'risk_policy': json.loads(json.dumps(assessment['policy'], allow_nan=False)),
                'risk_spec_path': relative, 'risk_baseline_revision': main_revision,
                'risk_review_context_sha256': _risk_json_hash(context) if context is not None else None,
                'risk_review_acceptance': pair,
                'risk_primary_verdict_sha256': _risk_json_hash(verdict)}

    def _candidate_risk_authorization(self, handle, candidate_sha, head_drift):
        """Compose current committed risk/deployment requirements at the queue hold seam.

        Native pair acceptance is reused only from the existing parent completion
        decision at the same candidate and exact private review-context digest.
        Rechecking identity/authority is not represented as a fresh native audit.
        """
        import verification_report as verification
        from risk_tier import capture_committed_risk, check_risk_authorization, _risk_json_hash, _portable
        refused = lambda reason: deployment_tiers.AuthorizationStatus(True, False, reason, 'authorize')
        accepted = handle.completion_evidence_acceptance
        if (not isinstance(accepted, dict) or accepted.get('ok') is not True
                or accepted.get('candidate_revision') != candidate_sha):
            return refused('risk_current_completion_missing')
        try:
            from confidence_gate import bind_parent_confidence_result
            provider = getattr(self, '_completion_evidence_provider', None)
            confidence_review = accepted.get('confidence_review')
            receipt = None
            if provider is not None:
                receipt = provider(handle)
                if not isinstance(receipt, dict):
                    return refused('risk_parent_review_context_unavailable')
                current_confidence = bind_parent_confidence_result(receipt.get('confidence_gate'))
                if current_confidence != confidence_review:
                    return refused('confidence_review_context_changed')
                if confidence_review is not None and receipt.get('candidate_revision') != candidate_sha:
                    return refused('confidence_review_context_changed')
            elif confidence_review is not None:
                return refused('confidence_review_context_unavailable')
            if accepted.get('live_execution_completion') is not None:
                from le_contract import validate_original
                record=accepted['live_execution_completion']
                validate_original(record, handle.worktree_path, candidate=candidate_sha,
                    current_text=(self.project_root / record['spec_path']).read_text())
            if accepted.get('handoff_coverage') is not None:
                from handoff_coverage import validate_bound
                record=accepted['handoff_coverage']
                current=self.project_root / record['spec_path']
                validate_bound(record,handle.worktree_path,candidate=candidate_sha,spec_id=handle.spec_id,
                    current_text=current.read_text(),authority_root=self.project_root)
            if confidence_review is not None and confidence_review['needs_escalation']:
                return refused('confidence_review_needed')
            digest = accepted.get('risk_review_context_sha256')
            if digest is not None:
                if receipt is None:
                    return refused('risk_parent_review_context_unavailable')
                context = receipt.get('risk_review')
                if (receipt.get('candidate_revision') != candidate_sha
                        or _risk_json_hash(context) != digest):
                    return refused('risk_parent_review_context_changed')
                plan, evidence = context['plan'], context['evidence']
                # Header-only re-derivation of the already accepted immutable
                # context; original native judgments remain bound below.
                verification.validate_prepared_dispatch_identity(dispatch_plan=plan, containment_evidence=evidence,
                    spec_id=handle.spec_id, run_id=handle.integrity_run_id,
                    candidate_revision=candidate_sha)
                assessment = evidence['risk_assessment']
                if assessment['policy']['tier'] == 'high':
                    pair = accepted.get('risk_review_acceptance')
                    if (not isinstance(pair, dict) or pair.get('candidate_revision_digest') != verification.candidate_revision_digest(candidate_sha)
                            or pair.get('review_id') != evidence['risk_review_assignment']['review_id']
                            or pair.get('risk_policy_sha256') != _risk_json_hash(assessment['policy'])
                            or not isinstance(pair.get('passes'), list) or len(pair['passes']) != 2):
                        return refused('risk_required_reviews_not_accepted')
                    peer = context['peer']
                    for role, row, assigned_plan, assigned_verdict_sha in (
                        ('primary', pair['passes'][0], plan, accepted['risk_primary_verdict_sha256']),
                        ('adversarial', pair['passes'][1], peer['plan'], _risk_json_hash(peer['verdict']))):
                        if (row.get('role') != role or row.get('verifier_id') != assigned_plan['risk_review_assignment']['verifier_id']
                                or row.get('implementation_head_digest') != assigned_plan['implementation_head_digest']
                                or row.get('verdict_sha256') != assigned_verdict_sha
                                or row.get('containment_evidence_sha256') != assigned_plan['containment_evidence_sha256']):
                            return refused('risk_required_reviews_not_accepted')
                    verification.validate_dispatch_identity(dispatch_plan=peer['plan'], containment_evidence=peer['evidence'],
                        verdict=peer['verdict'], spec_id=handle.spec_id, run_id=handle.integrity_run_id,
                        candidate_revision=candidate_sha)
                    # Qualify retained operational authority without replaying
                    # samples or native verdict audits. A changed/missing parent
                    # approval or swapped role token cannot authorize this hold.
                    from collections.abc import Mapping
                    anchors = receipt.get('risk_sampling_anchors')
                    anchors = {} if anchors is None else anchors
                    if (not isinstance(anchors, Mapping) or set(anchors) - {'primary', 'adversarial'}
                            or any(type(anchor) is not verification.SamplingAnchor for anchor in anchors.values())):
                        return refused('risk_sampling_context_invalid')
                    for role, assigned in (('primary', plan), ('adversarial', peer['plan'])):
                        expected = (assigned.get('sampling') or {}).get('expected_baseline_fix')
                        if isinstance(expected, dict) and expected.get('schema_version') == '2.0.0':
                            verification._authenticate_sampling_plan(assigned, anchors.get(role))
            else:
                relative = accepted.get('risk_spec_path')
                if not _portable(relative):
                    return refused('risk_current_completion_missing')
                assessment = capture_committed_risk(handle.worktree_path, self.project_root,
                    baseline_ref=accepted['risk_baseline_revision'], head_ref=candidate_sha,
                    spec_path=relative, spec_id=handle.spec_id,
                    main_branch=str((self.config.get('git') or {}).get('main_branch', 'main')))
                if assessment['policy']['tier'] == 'high':
                    return refused('risk_high_review_context_missing')
            policy = assessment['policy']
            if policy['tier'] == 'high' and head_drift:
                return refused('risk_fresh_main_validation_stale')
            authorized, reason = check_risk_authorization(assessment, spec_id=handle.spec_id,
                parent_root=self.project_root, candidate_revision=candidate_sha)
            if not authorized:
                return refused(reason)
            # Committed deployment authority can be stricter than the current
            # coordinator config. Risk approval never covers this distinct hold.
            actual_deployment = assessment['authority'].get('deployment')
            if actual_deployment == 'authorize':
                if head_drift:
                    return refused('risk_fresh_main_validation_stale')
                reports = self.project_root / assessment['context']['kit_relative'] / 'reports'
                deployment_authorized, deployment_reason = deployment_tiers.find_authorization(reports, handle.spec_id, candidate_sha)
                if not deployment_authorized:
                    return refused(deployment_reason)
            required = policy['tier'] == 'high' or actual_deployment == 'authorize'
            return deployment_tiers.AuthorizationStatus(required, True, reason, 'authorize' if required else None)
        except Exception:
            # Missing/replaced provider context is a hold, never a permission to
            # use the worker's result or an older accepted head instead.
            return refused('risk_parent_review_context_unavailable')

    def _decide_parallel_completion_evidence(self, handle: WorktreeHandle) -> Dict[str, Any]:
        """Validate a parent-owned receipt; worker evidence claims are ignored."""
        provider = self._completion_evidence_provider
        if provider is None:
            return {
                'ok': False, 'outcome': 'indeterminate',
                'reason_code': 'NS-COMP-EVIDENCE-PROVIDER-MISSING',
            }
        try:
            receipt = provider(handle)
        except Exception as exc:
            return {
                'ok': False, 'outcome': 'indeterminate',
                'reason_code': 'NS-COMP-EVIDENCE-PROVIDER-FAILED',
                'detail': f'{type(exc).__name__}: {exc}',
            }
        try:
            if not isinstance(receipt, dict) or receipt.get('schema_version') != '1.0.0':
                raise ValueError('completion receipt schema is invalid')
            if receipt.get('spec_id') != handle.spec_id:
                raise ValueError('completion receipt spec_id mismatch')
            if not handle.integrity_run_id or receipt.get('run_id') != handle.integrity_run_id:
                raise ValueError('completion receipt run_id mismatch')

            head = subprocess.run(
                ['git', 'rev-parse', 'HEAD^{commit}'], cwd=handle.worktree_path,
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            branch = subprocess.run(
                ['git', 'rev-parse', f'{handle.branch_name}^{{commit}}'],
                cwd=handle.worktree_path, capture_output=True, text=True, check=True,
            ).stdout.strip()
            revision = receipt.get('candidate_revision')
            if revision != head or revision != branch:
                raise ValueError('completion receipt candidate revision is stale or mismatched')
            main_branch = str((self.config.get('git') or {}).get('main_branch', 'main'))
            main_revision = subprocess.run(
                ['git', 'rev-parse', f'{main_branch}^{{commit}}'],
                cwd=handle.worktree_path, capture_output=True, text=True, check=True,
            ).stdout.strip()
            if receipt.get('main_revision') != main_revision:
                raise ValueError('completion receipt main revision is stale or mismatched')
            dirty = subprocess.run(
                ['git', 'status', '--porcelain'], cwd=handle.worktree_path,
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            if dirty:
                raise ValueError('candidate worktree changed after its immutable revision')
            observed_files = sorted(filter(None, subprocess.run(
                ['git', 'diff', '--name-only', f'{main_revision}...{revision}'],
                cwd=handle.worktree_path, capture_output=True, text=True, check=True,
            ).stdout.splitlines()))
            if not observed_files or receipt.get('changed_files') != observed_files:
                raise ValueError('completion receipt changed-file observation mismatch')

            artifacts = receipt.get('artifacts')
            if not isinstance(artifacts, dict):
                raise ValueError('completion receipt artifacts are missing')
            report_bytes, report_path = self._completion_artifact_bytes(
                handle, revision, artifacts.get('report'),
            )
            if not report_bytes.strip():
                raise ValueError('parent report evidence is empty')
            tests_bytes, tests_path = self._completion_artifact_bytes(
                handle, revision, artifacts.get('tests'),
            )
            checklist_bytes, checklist_path = self._completion_artifact_bytes(
                handle, revision, artifacts.get('ac_checklist'),
            )
            tests = json.loads(tests_bytes)
            checklist = json.loads(checklist_bytes)
            if not isinstance(tests, dict) or tests.get('status') not in {'pass', 'fail'}:
                raise ValueError('test evidence is structurally invalid')
            total = tests.get('tests_total')
            passed = tests.get('tests_passed')
            commands = tests.get('commands')
            if (
                isinstance(total, bool) or not isinstance(total, int) or total < 0
                or isinstance(passed, bool) or not isinstance(passed, int) or passed < 0
                or passed > total
                or not isinstance(commands, list) or not commands
                or any(
                    not isinstance(item, dict)
                    or not isinstance(item.get('command'), str)
                    or not item['command'].strip()
                    or isinstance(item.get('exit_code'), bool)
                    or not isinstance(item.get('exit_code'), int)
                    for item in commands
                )
            ):
                raise ValueError('test counts or command evidence are invalid')
            if not isinstance(checklist, dict) or not isinstance(checklist.get('items'), list):
                raise ValueError('AC checklist is structurally invalid')
            ac_items = checklist['items']
            source = next((
                path for path in self.spec_files
                if read_spec_frontmatter(path)[0].get('id') == handle.spec_id
            ), None)
            if source is None:
                raise ValueError('selected spec is unavailable for AC coverage')
            source_text = source.read_text(encoding='utf-8')
            handoff_coverage = self._completion_handoff_coverage(handle, receipt, revision=revision,
                source=source, report_path=report_path)
            accepted_contract = None
            if (self.config.get('verification_economics') or {}).get('enabled', False):
                from ac_review import _oracle_source_requirements
                from verification_economics import indexed_owner_authority
                requirements = _oracle_source_requirements(source_text)
                relative_spec = source.resolve().relative_to(self.project_root.resolve()).as_posix()
                frozen = subprocess.run(['git', 'show', f'{revision}:{relative_spec}'],
                    cwd=handle.worktree_path, capture_output=True, text=True, check=True).stdout
                candidate_requirements = _oracle_source_requirements(frozen)
                differing = sorted(key for key in set(requirements) | set(candidate_requirements)
                    if requirements.get(key) != candidate_requirements.get(key))
                authority = receipt.get('evidence_method_authority')
                if differing:
                    if not isinstance(authority, dict):
                        raise ValueError('accepted changed contract requires original indexed evidence-method authority')
                    original = indexed_owner_authority(source.parent.parent, authority)
                    if (original.get('action') != 'evidence_method_amendment'
                        or original.get('candidate') != revision
                        or original.get('affected_obligations') != differing
                        or original.get('accepted_requirements') != requirements
                        or not original.get('instruction')):
                        raise ValueError('evidence-method authority does not cover exact accepted contract')
                elif authority is not None:
                    raise ValueError('unchanged accepted contract cannot invent amendment authority')
                accepted_contract = {'requirements': requirements, 'authority': authority}
            ac_section = source_text.partition('## Acceptance Criteria')[2].partition('\n## ')[0]
            expected_ac_ids = sorted({
                f'AC{number}' for number in re.findall(
                    r'\bAC(\d+)\s*(?:\([^\n)]*\))?\s*:', ac_section,
                )
            })
            reported_ac_ids = [
                item.get('ac_id') for item in ac_items if isinstance(item, dict)
            ]
            if (
                not expected_ac_ids
                or len(reported_ac_ids) != len(ac_items)
                or len(reported_ac_ids) != len(set(reported_ac_ids))
                or set(reported_ac_ids) != set(expected_ac_ids)
                or any(
                    not isinstance(item.get('passes'), bool)
                    or not isinstance(item.get('evidence'), str)
                    or not item['evidence'].strip()
                    for item in ac_items if isinstance(item, dict)
                )
            ):
                raise ValueError('AC checklist does not exactly cover the selected spec')

            verifier_descriptor = artifacts.get('verifier')
            if not isinstance(verifier_descriptor, dict):
                raise ValueError('verifier artifact descriptor is missing')
            verifier_path = verifier_descriptor.get('path')
            if not isinstance(verifier_path, str):
                raise ValueError('verifier artifact path is invalid')
            verifier_file = (self.project_root / verifier_path).resolve()
            evidence_root = (self.project_root / '.nightshift' / 'completion-evidence').resolve()
            if verifier_file.parent != evidence_root or not verifier_file.is_file():
                raise ValueError('verifier artifact is outside the parent-owned evidence root')
            verifier_bytes = verifier_file.read_bytes()
            if hashlib.sha256(verifier_bytes).hexdigest() != verifier_descriptor.get('sha256'):
                raise ValueError('verifier artifact hash mismatch')
            if len(verifier_bytes) > 1024 * 1024:
                raise ValueError('parent verifier evidence exceeds 1 MiB')
            verdict = json.loads(verifier_bytes)
            candidate_digest = candidate_revision_digest(revision)
            if (
                receipt.get('candidate_revision_digest') != candidate_digest
                or verdict.get('candidate_revision_digest') != candidate_digest
            ):
                raise ValueError('verifier identity is not bound to the candidate revision')
            validate_verifier_verdict(
                verdict,
                spec_id=handle.spec_id,
                implementation_head_digest=str(receipt.get('implementation_head_digest', '')),
                verifier_head_commit=str(receipt.get('verifier_head_commit', '')),
                expected_ac_ids=expected_ac_ids,
                verifier_id=str(receipt.get('verifier_id', '')),
                implementer_ids=receipt.get('implementer_ids') or (),
            )
            from known_flaky import completion_tests_qualified, aggregate
            known_review = receipt.get('known_flaky_review', receipt.get('risk_review'))
            if tests.get('status') == 'fail' and (aggregate(verdict.get('suites') or []) or {}).get('waived_count'):
                # Parent-only provider custody, never a plan supplied in worker
                # tests/verdict JSON. Low-tier risk need not invent a peer pass.
                if not isinstance(known_review, dict) or not {'plan', 'evidence'} <= set(known_review):
                    raise ValueError('known_flaky_private_dispatch_context_required')
                import verification_report as verification
                verification.validate_dispatch_identity(dispatch_plan=known_review['plan'],
                    containment_evidence=known_review['evidence'], verdict=verdict,
                    spec_id=handle.spec_id, run_id=handle.integrity_run_id, candidate_revision=revision)
                if known_review['evidence'].get('handoff_coverage') != receipt.get('handoff_coverage'):
                    raise ValueError('known_flaky_private_coverage_context_mismatch')
            known_tests_qualified = completion_tests_qualified(tests, verdict,
                review=known_review, repo=handle.worktree_path,
                main_revision=main_revision, candidate=revision, install=source.parent.parent,
                spec_path=source.resolve().relative_to(self.project_root.resolve()))

            premise_acceptance = receipt.get('premise_acceptance')
            accepted_dispute = False
            if verdict.get('verdict') == 'disputes_premise' and premise_acceptance is not None:
                def parent_proof(descriptor):
                    if not isinstance(descriptor, dict) or set(descriptor) != {'path', 'sha256'}:
                        raise ValueError('parent dispute proof descriptor is invalid')
                    unresolved = self.project_root / descriptor['path']
                    path = unresolved.resolve()
                    if path.parent != evidence_root or not path.is_file() or unresolved.is_symlink():
                        raise ValueError('parent dispute proof is outside parent evidence root')
                    data = path.read_bytes()
                    if len(data) > 1024 * 1024 or hashlib.sha256(data).hexdigest() != descriptor['sha256']:
                        raise ValueError('parent dispute proof hash mismatch')
                    return json.loads(data)
                parent_decision = parent_proof(premise_acceptance)
                common = subprocess.run(['git', 'rev-parse', '--git-common-dir'],
                    cwd=self.project_root, capture_output=True, text=True, check=True).stdout.strip()
                repository_digest = hashlib.sha256((str((self.project_root / common).resolve())
                    + '\0' + str(self.project_root.resolve())).encode()).hexdigest()
                if (not isinstance(parent_decision, dict)
                    or parent_decision.get('decision') != 'accepted'
                    or parent_decision.get('spec_id') != handle.spec_id
                    or parent_decision.get('run_id') != handle.integrity_run_id
                    or parent_decision.get('candidate_revision') != revision
                    or parent_decision.get('repository_sha256') != repository_digest
                    or parent_decision.get('verifier_sha256') != verifier_descriptor['sha256']
                    or parent_decision.get('spec_defect') is not False
                    or not isinstance(verdict.get('premise_dispute'), dict)
                    or verdict['premise_dispute'].get('spec_defect') is not False
                    or any(not isinstance(verdict['premise_dispute'].get(key), str)
                           or not verdict['premise_dispute'][key].strip() for key in ('claim', 'evidence'))):
                    raise ValueError('parent accepted-premise decision binding mismatch')
                followup = parent_proof(parent_decision.get('non_spec_followup'))
                if (not isinstance(followup, dict) or followup.get('spec_id') != handle.spec_id
                    or followup.get('run_id') != handle.integrity_run_id
                    or not isinstance(followup.get('action'), str) or not followup['action'].strip()):
                    raise ValueError('parent premise decision lacks recorded non-spec follow-up')
                accepted_dispute = True
        except (ValueError, TypeError, KeyError, json.JSONDecodeError,
                subprocess.CalledProcessError, FeedbackValidationError) as exc:
            return {
                'ok': False, 'outcome': 'indeterminate',
                'reason_code': 'NS-COMP-EVIDENCE-RECEIPT-INVALID',
                'detail': str(exc),
            }

        failed = []
        if (tests.get('status') != 'pass' or total <= 0 or passed != total
                or any(item['exit_code'] != 0 for item in commands)) and not known_tests_qualified:
            failed.append('tests_passed')
        if not checklist.get('all_pass') or any(not item.get('passes') for item in ac_items):
            failed.append('acs_covered')
        if (verdict.get('verdict') != 'pass' and not accepted_dispute) or any(
            item.get('status') != 'pass' for item in verdict.get('acs') or ()
        ):
            failed.append('verifier')
            if verdict.get('verdict') == 'fail':
                from insight_harvest import capture_run_signal
                capture_run_signal(self._install_root(),spec_id=handle.spec_id,run_id=handle.integrity_run_id,
                    kind='verifier_fail',event_key='parallel-verifier:'+candidate_digest)
        if failed:
            return {
                'ok': False, 'outcome': 'rejected',
                'reason_code': 'NS-COMP-EVIDENCE-REJECTED',
                'failed': sorted(failed),
                'candidate_revision': revision,
            }
        # A structurally validated negative result is already a rejection.
        # Authorization is required only on the path that could accept work.
        try:
            risk_evidence = self._completion_risk_evidence(handle, receipt, verdict,
                revision=revision, main_revision=main_revision, source=source)
        except (ValueError, TypeError, KeyError, json.JSONDecodeError,
                subprocess.CalledProcessError, FeedbackValidationError) as exc:
            return {'ok': False, 'outcome': 'indeterminate',
                    'reason_code': 'NS-COMP-EVIDENCE-RECEIPT-INVALID', 'detail': str(exc)}
        try:
            from le_contract import capture as capture_live_completion
            live_execution_completion = capture_live_completion(handle.worktree_path, candidate=revision,
                spec_path=source.resolve().relative_to(self.project_root.resolve()).as_posix(), current_text=source_text)
            terminal_qualification = None
            if known_tests_qualified:
                from known_flaky import issue_terminal_qualification
                terminal_qualification = issue_terminal_qualification(tests, tests_bytes, verdict,
                    review=known_review, repo=handle.worktree_path, main_revision=main_revision,
                    candidate=revision, install=source.parent.parent,
                    spec_path=source.resolve().relative_to(self.project_root.resolve()),
                    spec_id=handle.spec_id, run_id=handle.terminal_run_id or handle.integrity_run_id,
                    verifier_sha256=verifier_descriptor['sha256'])
            from known_flaky import write_completion_supplement
            known_completion_report = write_completion_supplement(verifier_file, verdict,
                spec_id=handle.spec_id, run_id=handle.terminal_run_id or handle.integrity_run_id,
                candidate=revision)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            return {'ok': False, 'outcome': 'indeterminate',
                    'reason_code': 'NS-COMP-EVIDENCE-RECEIPT-INVALID', 'detail': str(error)}
        return {
            'ok': True, 'outcome': 'accepted',
            'spec_id': handle.spec_id,
            'run_id': handle.terminal_run_id or handle.integrity_run_id,
            'integrity_run_id': handle.integrity_run_id,
            'accepted_contract': accepted_contract,
            'handoff_coverage': handoff_coverage,
            'live_execution_completion': live_execution_completion,
            **risk_evidence,
            'reason_code': 'NS-COMP-EVIDENCE-ACCEPTED',
            'candidate_revision': revision,
            'changed_files': observed_files,
            # Evidence values are product-gate outcomes. Immutable tests retain
            # status=fail/native1/counts; the separate parent receipt names that.
            'evidence_values': {'report': 'pass', 'tests': 'pass', 'code': 'pass'},
            **({'known_flaky_qualification': terminal_qualification} if terminal_qualification is not None else {}),
            **({'known_flaky_completion_report': known_completion_report} if known_completion_report is not None else {}),
            'verifier': {
                'verdict': verdict['verdict'], 'acs': verdict['acs'],
                'sha256': verifier_descriptor['sha256'],
            },
            'verifier_identity': {
                'implementation_head_digest': receipt['implementation_head_digest'],
                'verifier_head_commit': receipt['verifier_head_commit'],
                'verifier_id': receipt['verifier_id'],
                'implementer_ids': receipt.get('implementer_ids') or [],
            },
            'parent_tool_calls': receipt.get('parent_tool_calls', 'unavailable'),
            'le_evidence': receipt.get('le_evidence'),
            'premise_acceptance': premise_acceptance if accepted_dispute else None,
            'artifacts': {
                'report': report_path, 'tests': tests_path,
                'ac_checklist': checklist_path, 'verifier': verifier_path,
            },
        }

    def _first_projection_inputs(self, handle, decision, base_head):
        """Parent queue envelope from retained acceptance and immutable proof blobs."""
        from validate_specs import _live_execution_items
        from lifecycle import is_safe_relative_posix_path
        root = Path(self.project_root).resolve()
        completion = decision['payload']['completion_evidence']
        source = next(path for path in self.spec_files
                      if read_spec_frontmatter(path)[0].get('id') == handle.spec_id)
        relative = source.resolve().relative_to(root)
        def blob(path):
            return subprocess.run(['git', 'show', f'{base_head}:{path}'], cwd=root,
                                  capture_output=True, check=True).stdout
        text = blob(relative.as_posix()).decode('utf-8')
        checked, _, references = _live_execution_items(text.splitlines())
        evidence = completion.get('le_evidence')
        if evidence is None:
            evidence = {}
            for item in checked:
                reference = references.get(item)
                if not reference or not is_safe_relative_posix_path(reference):
                    raise ValueError(f'checked {item} needs parent hash-bound LE evidence')
                for prefix in (relative.parent, relative.parent.parent, relative.parent.parent.parent):
                    name = (prefix / reference).as_posix()
                    if not is_safe_relative_posix_path(name):
                        continue
                    try:
                        content = blob(name)
                    except subprocess.CalledProcessError:
                        continue
                    evidence[item] = {'path': name, 'sha256': hashlib.sha256(content).hexdigest()}
                    break
                else:
                    raise ValueError(f'checked {item} evidence is absent from accepted base')
        common = subprocess.run(['git', 'rev-parse', '--git-common-dir'], cwd=root,
                                capture_output=True, text=True, check=True).stdout.strip()
        created = datetime.fromisoformat(decision['created_at'].replace('Z', '+00:00'))
        return {
            'schema_version': 1, 'spec_id': handle.spec_id,
            'run_id': handle.terminal_run_id or handle.integrity_run_id,
            'decision_id': decision['decision_id'],
            'repo_common_dir': str((root / common).resolve()), 'checkout_root': str(root),
            'base_head': base_head, 'candidate_revision': completion['candidate_revision'],
            'reason': decision.get('reason') or completion['reason_code'],
            'created': created.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'le_evidence': evidence, 'evidence_values': completion['evidence_values'],
            'verifier': completion['verifier'],
            'parent_tool_calls': completion['parent_tool_calls'],
        }

    @staticmethod
    def _completion_evidence_recovery_payload(
        handle: WorktreeHandle, decision: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Retain the branch and exact recovery inputs for a denied decision."""
        return {
            'completion_evidence_decision': decision,
            'worker_outcome': handle.outcome or {},
            'branch_name': handle.branch_name,
            'worktree_path': str(handle.worktree_path),
            'integrity_receipt_path': handle.integrity_receipt_path,
            'integrity_receipt_sha256': handle.integrity_receipt_sha256,
            'integrity_run_id': handle.integrity_run_id,
        }

    def _run_parallel_specs(self, start_time: datetime) -> int:
        """Run the selected specs through one dispatcher and one integration queue."""
        dispatcher = self.build_parallel_dispatcher(
            start_worker=self._start_parallel_worker,
            poll_worker=self._poll_parallel_worker,
        )
        integration_queue = self.build_integration_queue()
        selected_ids = {
            str(read_spec_frontmatter(spec_file)[0].get('id'))
            for spec_file in self.spec_files
        }
        accepted_ids: set[str] = set()
        failed_ids: set[str] = set()
        integration_failed = False
        selected_spec_paths = {
            str(read_spec_frontmatter(path)[0].get('id')): path
            for path in self.spec_files
            if str(read_spec_frontmatter(path)[0].get('id')) in selected_ids
        }
        recovered = self._recover_persisted_terminal_decisions(
            dispatcher.status_store, selected_ids,
            terminal_projector=getattr(
                integration_queue, 'terminal_frontmatter_projector', None,
            ),
            spec_paths=selected_spec_paths,
        )
        self.metrics.data.setdefault('parallel_integrations', []).extend(
            {
                'spec_id': spec_id,
                'decision': 'accepted' if terminal_value == 'done' else 'reverted',
                'reason': 'immutable_terminal_projection_recovered_at_startup',
                'validation_output': '',
            }
            for spec_id, terminal_value in sorted(recovered.items())
        )
        for spec_id, terminal_value in recovered.items():
            if terminal_value != 'done':
                continue
            state = dispatcher.status_store.get_state(spec_id)
            run_id = state.get('run_id') if state is not None else None
            decision = (
                dispatcher.status_store.get_terminal_decision(spec_id, run_id)
                if isinstance(run_id, str) and run_id else None
            )
            if decision is None:
                raise ValueError(
                    f"recovered done decision missing for {spec_id}/{run_id}"
                )
            integration_queue.restore_accepted_terminal_decision(spec_id, decision)
        accepted_ids.update(
            spec_id for spec_id, decision in recovered.items() if decision == 'done'
        )
        failed_ids.update(
            spec_id for spec_id, decision in recovered.items() if decision == 'blocked'
        )
        integration_failed = any(decision == 'blocked' for decision in recovered.values())
        worker_limit = parallel_worker_limit(self.config)
        assert worker_limit is not None

        self._parallel_worker_pool = ThreadPoolExecutor(
            max_workers=worker_limit, thread_name_prefix='nightshift-worker',
        )
        try:
            while True:
                try:
                    launched = dispatcher.advance()
                except Exception as exc:
                    integration_failed = True
                    for spec_id in selected_ids:
                        if self._terminalize_parallel_blocked(
                            dispatcher.status_store, spec_id=spec_id, run_id=self.metrics.run_id,
                            reason=f"parallel dispatch failed: {type(exc).__name__}: {exc}",
                        ):
                            failed_ids.add(spec_id)
                    break
                self.metrics.data['specs_queued'] += len(launched)

                for failure in dispatcher.drain_failed():
                    spec_id = str(failure['spec_id'])
                    reason = str(failure.get('reason') or 'parallel worker failed')
                    if self._terminalize_parallel_blocked(
                        dispatcher.status_store, spec_id=spec_id,
                        run_id=failure.get('run_id'), reason=reason,
                        payload=failure.get('outcome'),
                    ):
                        failed_ids.add(spec_id)

                completed = dispatcher.drain_completed()
                if completed:
                    evidence_accepted: List[WorktreeHandle] = []
                    evidence_refused = []
                    for handle in completed:
                        decision = self._decide_parallel_completion_evidence(handle)
                        handle.completion_evidence_acceptance = decision
                        self.metrics.data.setdefault('completion_evidence_decisions', []).append({
                            'spec_id': handle.spec_id,
                            **decision,
                        })
                        if decision['ok']:
                            handle.verified_revision = decision['candidate_revision']
                            evidence_accepted.append(handle)
                            continue
                        integration_failed = True
                        evidence_refused.append((handle, decision))
                    # Classify the complete observed batch before a refusal's
                    # tracked terminal projection changes main for its sibling.
                    for handle, decision in evidence_refused:
                        if self._terminalize_parallel_blocked(
                            dispatcher.status_store, spec_id=handle.spec_id,
                            run_id=handle.terminal_run_id or handle.integrity_run_id,
                            reason=(
                                f"completion evidence {decision['outcome']}: "
                                f"{decision['reason_code']}"
                            ),
                            payload=self._completion_evidence_recovery_payload(handle, decision),
                        ):
                            failed_ids.add(handle.spec_id)
                    for handle in sorted(evidence_accepted, key=lambda item: item.spec_id):
                        try:
                            result = integration_queue.integrate([handle])
                        except Exception as exc:
                            recovered = integration_queue.recover_terminal_projection(handle)
                            if recovered == 'done':
                                accepted_ids.add(handle.spec_id)
                                self.metrics.data.setdefault('parallel_integrations', []).append({
                                    'spec_id': handle.spec_id,
                                    'decision': 'accepted',
                                    'reason': 'immutable_terminal_projection_recovered',
                                    'validation_output': '',
                                })
                                continue
                            if recovered == 'blocked':
                                integration_failed = True
                                failed_ids.add(handle.spec_id)
                                self.metrics.data.setdefault('parallel_integrations', []).append({
                                    'spec_id': handle.spec_id,
                                    'decision': 'reverted',
                                    'reason': 'immutable_terminal_projection_recovered',
                                    'validation_output': '',
                                })
                                continue
                            integration_failed = True
                            if self._terminalize_parallel_blocked(
                                dispatcher.status_store, spec_id=handle.spec_id,
                                run_id=handle.terminal_run_id or handle.integrity_run_id,
                                reason=f"serialized integration failed: {type(exc).__name__}: {exc}",
                                payload=handle.outcome,
                            ):
                                failed_ids.add(handle.spec_id)
                            continue
                        accepted_ids.update(result.accepted)
                        failed_ids.update(result.held)
                        failed_ids.update(result.reverted)
                        integration_failed = integration_failed or bool(result.held or result.reverted)
                        decisions = {decision.spec_id: decision for decision in result.decisions}
                        for spec_id in result.held:
                            decision = decisions.get(spec_id)
                            reason = decision.reason if decision else 'serialized integration held'
                            self._terminalize_parallel_blocked(
                                dispatcher.status_store, spec_id=spec_id,
                                run_id=handle.terminal_run_id or handle.integrity_run_id,
                                reason=f"serialized integration held: {reason}",
                                payload={
                                    'integration_decision': vars(decision)
                                    if decision is not None else None,
                                },
                            )
                        self.metrics.data.setdefault('parallel_integrations', []).extend(
                            {
                                'spec_id': decision.spec_id,
                                'decision': decision.outcome,
                                'reason': decision.reason,
                                'validation_output': decision.validation_output,
                            }
                            for decision in result.decisions
                        )
                if not dispatcher.active and not launched and not completed:
                    break
                if dispatcher.active and not launched and not completed:
                    delay = float(
                        (self.config.get('parallel_admission') or {}).get('poll_interval_s', 1.0)
                    )
                    time.sleep(max(0.01, min(delay, 5.0)))
        finally:
            self._parallel_worker_pool.shutdown(wait=True)
            self._parallel_worker_pool = None

        for spec_id in selected_ids:
            current = dispatcher.status_store.get_state(spec_id)
            if current is None or current.get('status') not in {'done', 'blocked'}:
                if self._terminalize_parallel_blocked(
                    dispatcher.status_store, spec_id=spec_id, run_id=self.metrics.run_id,
                    reason='parallel run ended without a terminal integration outcome',
                ):
                    failed_ids.add(spec_id)

        elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
        self.metrics.data['specs_completed'] += len(accepted_ids)
        self.metrics.data['specs_failed'] += len(failed_ids)
        self.metrics.record_completion(elapsed, 30)
        self.metrics.save()
        if integration_failed:
            return 3
        return 2 if failed_ids else 0

    def ledger_fresh_main_decision(
        self, spec_id: str, *, repo_root: Path, main_branch: str, now: Any = None,
        observation: dict | None = None,
        promotion_owner: Any = None,
        suite: Optional[str] = None,
    ) -> Dict[str, Any]:
        """SPEC-NS-KIT-002-002 R6: may the verifier's head run stand in for fresh-main?

        Opt-in (`test_status_ledger.enabled`). Reuse only when the merged tree's identity
        equals the identity recorded for the verifier's head run; the ledger update is
        staged under reports/_wip (never written into the tracked ledger here, so the
        main checkout stays clean for the next gate). Every doubt -- disabled feature,
        missing module, absent/garbled head record, any identity difference -- returns
        `run_full_fresh_main`, i.e. today's behaviour. Never raises.

        *suite* (SPEC-NS-KIT-348) decides for one declared suite of a list-form
        commands.test: its own head record, identity and transport names.
        """
        key = spec_id if suite is None else spec_id + '.' + str(suite)
        fallback: Dict[str, Any] = {"action": "run_full_fresh_main", "reuse": False}
        head_record = None
        promotion_binding = None

        def finish(decision):
            # Decisions are observable even when missing proof requires the real run.
            try:
                if not re.fullmatch(r"[A-Z][A-Z0-9-]*", spec_id):
                    return {**fallback, "reason": "invalid_spec_identity"}
                from verification_report import ledger_transport_root
                wip = ledger_transport_root(self.project_root)
                if decision.get('action') == 'run_full_fresh_main':
                    (wip / f"ledger-pending-{key}.json").unlink(missing_ok=True)
                path = wip / f"ledger-decision-{key}.json"
                temporary = path.with_suffix('.tmp')
                payload = decision
                # Advisory metadata is outside the existing ledger receipt and return value.
                try:
                    from loop_events import delivery_observation_context, normalize_delivery_observation
                    reason = 'missing_transport' if head_record is None and decision.get('reason') == 'head_proof_untrusted' else decision.get('reason')
                    native = head_record.get('native_result', {}) if isinstance(head_record, dict) and head_record.get('receipt_digest') == decision.get('record_digest') else {}
                    demand = normalize_delivery_observation({**delivery_observation_context(self.project_root),
                        'spec_id': spec_id, 'run_id': self.metrics.run_id,
                        'observation_id': 'fresh-main-demand', 'action_id': 'fresh-main',
                        'eligibility': decision.get('reuse') is True, 'reason_code': reason,
                        'source_receipt_digest': decision.get('record_digest'),
                        'demand_receipt_digest': hashlib.sha256(json.dumps(decision, sort_keys=True).encode()).hexdigest(),
                        'native_created_at': native.get('created') if isinstance(native, dict) else None})
                    if demand is not None:
                        payload = {**decision, 'delivery_demand': demand}
                        if isinstance(observation, dict):
                            observation.update(demand)
                except Exception:
                    pass
                if promotion_binding is not None:
                    payload = {**payload, 'promotion': promotion_binding}
                temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding='utf-8')
                temporary.replace(path)
            except (OSError, ImportError, ValueError):
                pass
            return decision
        settings = self.config.get('test_status_ledger')
        if not isinstance(settings, dict) or not settings.get('enabled'):
            return {**fallback, "reason": "ledger_disabled"}
        try:
            import verification_report as ledger
        except ImportError:
            return finish({**fallback, "reason": "ledger_module_unavailable"})
        try:
            wip = ledger.ledger_transport_root(self.project_root)
            head_record = ledger.load_ledger(wip / f"ledger-head-{key}.json")
            errors = ledger.head_run_errors(head_record, require_admission=True, spec_id=spec_id)
            if errors:
                return finish({**fallback, "reason": "head_proof_untrusted", "detail": errors[0]})
            if suite is None:
                extras = ledger.ledger_identity_extras(settings.get('identity'),
                    command=normalize_command((self.config.get('commands') or {}).get('test')),
                    exclude_kit_telemetry=settings.get('exclude_kit_telemetry', True),
                    **({'runner_kind': self.config['commands']['test_runner']}
                       if 'test_runner' in (self.config.get('commands') or {}) else {}))
                relative = str(settings.get('path') or ledger.LEDGER_RELATIVE_PATH)
            else:
                extras, relative = self._suite_ledger_extras(ledger, settings, Path(repo_root), suite)
            merged = ledger.identity_from_extras(
                Path(repo_root), main_branch, extras, exempt=[relative], ledger_path=relative)
            updated, decision = ledger.dedup_fresh_main(
                head_record, merged, now=now or ledger.utc_now(), run_id=self.metrics.run_id,
            )
            if updated is not None:
                (wip / f"ledger-pending-{key}.json").write_text(
                    json.dumps(updated, indent=2, sort_keys=True) + "\n", encoding='utf-8',
                )
                if promotion_owner is not None:
                    promotion_binding = ledger.ledger_promotion_binding(promotion_owner, Path(repo_root), spec_id,
                        decision=decision, source=head_record, pending=updated)
            return finish(decision)
        except Exception as exc:  # noqa: BLE001 - fail closed to the real run
            return finish({**fallback, "reason": exc.reason if isinstance(exc, ledger.LedgerRefusal) else "identity_derivation_failed"})

    def _multi_suite_plan(self) -> Any:
        """The configured list-form test plan, or None (string form, or invalid: the gate itself refuses)."""
        import run_validation
        try:
            return run_validation.plan_for(self.config.get('commands') or {})
        except run_validation.TestSuitesError:
            return None

    def _suite_ledger_extras(self, ledger: Any, settings: Dict[str, Any], repo_root: Path, suite: str) -> Tuple[Dict[str, Any], str]:
        """(extras, own ledger path) for one declared suite (SPEC-NS-KIT-348)."""
        import run_validation
        plan = run_validation.plan_for(self.config.get('commands') or {})
        if plan is None:
            raise ledger.LedgerRefusal('identity_suite_invalid')
        base = str(settings.get('path') or ledger.LEDGER_RELATIVE_PATH)
        commands = self.config.get('commands') or {}
        extras = ledger.suite_identity_extras(settings.get('identity'), plan, suite,
            config_path=ledger.ledger_config_path(repo_root), ledger_path=base,
            exclude_kit_telemetry=settings.get('exclude_kit_telemetry', True),
            **({'runner_kind': commands['test_runner']} if 'test_runner' in commands else {}))
        return extras, ledger.suite_ledger_path(base, suite)

    def build_integration_queue(self, *, request_repair=None, dependency_graph=None) -> SerializedIntegrationQueue:
        """Create the sole main-branch integration owner for parallel workers.

        This is intentionally separate from dispatch: worker hooks can report a
        completed branch, but only the coordinator's queue merges and validates
        it against the current main checkout.
        """
        repo_root = Path(
            subprocess.run(
                ["git", "rev-parse", "--show-toplevel"], cwd=self.project_root,
                capture_output=True, text=True, check=True,
            ).stdout.strip()
        )
        specs_dir = self.project_root / "specs"
        if not specs_dir.exists():
            specs_dir = self.project_root / ".nightshift" / "specs"
        main_branch = str((self.config.get("git") or {}).get("main_branch", "main"))
        attempts = int((self.config.get("parallel_integration") or {}).get("max_repair_attempts", 1))
        protected_surfaces = (self.config.get("parallel_integration") or {}).get("protected_release_surfaces", [])
        try:
            import verification_report as ledger
        except ImportError:
            ledger = None
        settings = self.config.get('test_status_ledger')
        settings = settings if isinstance(settings, dict) else {}
        ledger_owner = ledger._new_ledger_promotion_owner(repo_root, self.metrics.run_id) if ledger is not None and settings.get('enabled') else None

        def validate(handle):
            import time
            suite_started = time.monotonic()
            from suite_lanes import capture_selection
            accepted = handle.completion_evidence_acceptance or {}
            baseline = accepted.get('risk_baseline_revision')
            candidate = handle.verified_revision
            try:
                spec_path = str(handle.canonical_spec_path.relative_to(repo_root)) if handle.canonical_spec_path else None
                if not baseline or not candidate:
                    return False, 'suite_fresh_main_inputs_unavailable'
                selection_capture = capture_selection(repo_root, baseline_ref=baseline, head_ref=candidate,
                    spec_path=spec_path, main_branch=main_branch, fresh_main=True)
                selection = selection_capture['record']
            except (ValueError, OSError) as error:
                return False, 'suite_fresh_main_inputs_unavailable: ' + str(error)
            known_context = None
            try:
                from known_flaky import settlement_context
                install = handle.canonical_spec_path.parent.parent
                known_context = settlement_context(install.parent, baseline=baseline, head=candidate,
                    main_branch=main_branch, spec_id=handle.spec_id, run_id=self.metrics.run_id, install=install)
            except (ValueError, OSError):
                pass  # unavailable policy grants no waiver; original strict validation runs
            # SPEC-NS-KIT-271 integration handoff: re-read the trusted catalog now.
            # Recheck the candidate's kickoff baseline pin (verifier F4); never re-pin at integration.
            limitation_context = (self._known_limitations_run_context(handle.canonical_spec_path, pin_ref=baseline)
                                  if handle.canonical_spec_path else None)
            observation = {}
            suite_plan = self._multi_suite_plan()
            reused_suites: List[str] = []
            if suite_plan is not None:
                # SPEC-NS-KIT-348: reuse is decided per declared suite; only the full
                # lane (every declared suite, in order) may consume head runs.
                suite_reuse = ({suite.name: self.ledger_fresh_main_decision(
                                    handle.spec_id, repo_root=repo_root, main_branch=main_branch,
                                    observation=observation, promotion_owner=ledger_owner, suite=suite.name)
                                for suite in suite_plan.suites}
                               if selection['commands'] == suite_plan.commands else {})
                reused_suites = [name for name, row in suite_reuse.items() if row.get('action') == 'reuse_head_run']
                every = bool(suite_reuse) and len(reused_suites) == len(suite_plan.suites)
                reuse = {'action': 'reuse_head_run' if every else 'native_fallback', 'reuse': every,
                         'reason': 'suite_identity_match' if every else
                                   ('suite_selection_requires_native' if not suite_reuse else 'suite_partial_reuse'),
                         'suites': suite_reuse,
                         'record_digest': ','.join(str(suite_reuse[name].get('record_digest')) for name in reused_suites) or None}
                configured_test = None
            else:
                reuse = self.ledger_fresh_main_decision(
                    handle.spec_id, repo_root=repo_root, main_branch=main_branch, observation=observation,
                    promotion_owner=ledger_owner,
                )
                # Reuse only the exact selected full command. Other lanes require their native result.
                configured_test = normalize_command((self.config.get('commands') or {}).get('test'))
                if selection['commands'] != [configured_test]:
                    reuse = {'action': 'native_fallback', 'reuse': False, 'reason': 'suite_selection_requires_native'}
            def observed(disposition, passed, domain_result=None):
                try:
                    from loop_events import open_run_log, record_suite_selection
                    log = open_run_log(self.project_root, self.metrics.run_id)
                    record_suite_selection(log, handle.spec_id, selection)
                    domain_fields = {}
                    if passed and domain_result is not None:
                        composition = domain_result['composition']
                        labels = [row['label'] for row in composition['suites'].values()]
                        domain_fields = {'domain_case_count': composition['case_count'],
                                         'domain_executed_suites': labels.count('executed'),
                                         'domain_reused_suites': labels.count('reused')}
                    log.emit('fresh_main', spec_id=handle.spec_id,
                        mode=('domain_composition' if domain_result is not None else
                              'reuse' if disposition == 'consumed' else selection['verification_lane']),
                        duration_s=max(0.0, time.monotonic() - suite_started),
                        suite_selection=selection, verification_lane=selection['verification_lane'],
                        product_outcome='passed' if passed else 'failed', **domain_fields)
                except Exception:
                    pass
                try:
                    from loop_events import observe_delivery_boundary
                    fields = {key: value for key, value in observation.items()
                        if key not in {'event', 'schema_version', 'observation_id', 'spec_id', 'run_id', 'action_id', 'disposition', 'eligibility', 'product_outcome'}}
                    fields.setdefault('reason_code', reuse.get('reason'))
                    observe_delivery_boundary(self.project_root, handle.spec_id,
                        run_id=self.metrics.run_id, action_id='fresh-main', **fields,
                        disposition=disposition, eligibility=reuse.get('reuse') is True,
                        product_outcome='passed' if passed else 'failed')
                except Exception:
                    pass
            if reuse.get("action") == "reuse_head_run":
                observed('consumed', True)
                return True, (
                    "main validation reused the verifier head run (label: reused, ledger receipt "
                    f"{reuse.get('record_digest')}); merged identity equals the verified head identity"
                )
            captured_native = None
            captured_suites: Dict[str, Any] = {}
            deferred_timings: List[Path] = []
            def capture_native(command, timeout):
                nonlocal captured_native
                import tempfile
                scratch = Path(tempfile.mkdtemp(prefix='nightshift-fresh-main-'))
                extras = settings.get('identity')
                extras = {} if extras is None else dict(extras) if isinstance(extras, dict) else {'_ledger_identity_error': 'identity_file_unreadable'}
                extras['exclude_kit_telemetry'] = settings.get('exclude_kit_telemetry', True)
                if 'test_runner' in (self.config.get('commands') or {}):
                    extras['runner_kind'] = self.config['commands']['test_runner']
                ledger_path = str(settings.get('path') or ledger.LEDGER_RELATIVE_PATH)
                suite_name = None
                if suite_plan is not None and captured_suites:
                    # An earlier suite may leave the checkout dirty; the ledger's
                    # native capture then refuses before launch. The gate still
                    # needs this suite's real result, so run it plainly and record
                    # that no ledger proof was captured for it.
                    status = subprocess.run(['git', 'status', '--porcelain', '--untracked-files=all'], cwd=repo_root,
                                            capture_output=True, text=True)
                    if status.returncode != 0 or status.stdout.strip():
                        name = suite_plan.suite_for(command).name
                        label = f"Tests [{name}]"
                        passed, text = self.validator._run_command(command, label=label, timeout=timeout)
                        native = {'native_exit': None, 'record_status': 'not_captured',
                                  'reason': 'checkout_changed_by_earlier_suite',
                                  'native_timed_out': text.startswith(f"{label} timed out (")}
                        captured_suites[name] = native
                        return passed, text, native
                try:
                    if suite_plan is not None:
                        suite_name = suite_plan.suite_for(command).name
                        extras, ledger_path = self._suite_ledger_extras(ledger, settings, repo_root, suite_name)
                    native_observation = {}
                    deferred = {}
                    if suite_plan is not None:
                        # Publishing timings into the project's metrics folder would
                        # leave the checkout dirty for the next suite's capture;
                        # publish after every suite has run instead.
                        deferred = {'metrics_dir': scratch / 'deferred-metrics'}
                        deferred_timings.append(scratch)
                    native = ledger.run_ledger_fresh_main(repo_root, scratch,
                        spec_id=handle.spec_id, run_id=self.metrics.run_id, command=command,
                        extras=extras, timeout_s=timeout,
                        ledger_path=ledger_path, **deferred,
                        **({'native_observer': native_observation} if known_context is not None else {}))
                    if known_context is not None and native_observation:
                        native['_known_flaky_observation'] = {**native_observation, 'native_exit': native.get('native_exit')}

                except Exception as error:
                    native = {'native_exit': None, 'record_status': 'unavailable',
                              'reason': error.reason if isinstance(error, ledger.LedgerRefusal) else 'native_proof_unavailable'}
                passed = type(native.get('native_exit')) is int and native['native_exit'] == 0 and native.get('native_timed_out') is False
                captured_native = native
                if suite_name is not None:
                    captured_suites[suite_name] = native
                text = f"Tests {'passed' if passed else 'failed'} (native exit {native.get('native_exit')}, proof {native.get('record_status')})"
                return passed, text, native

            # Preserve validate()'s public call and all build/stack checks. The
            # validator belongs to this serial integration owner; no globals or
            # process environment are mutated and no second test run is made.
            capture = (ledger_owner is not None and type(self.validator) is PostMergeValidator
                       and (selection['commands'] == suite_plan.commands if suite_plan is not None
                            else selection['commands'] == [configured_test]))
            validator_selection = selection
            if suite_plan is not None and reused_suites:
                # Reused suites stand in for their own native run only; the rest run.
                validator_selection = {**selection, 'commands': [suite.command for suite in suite_plan.suites
                                                                 if suite.name not in reused_suites]}
            domain_qualification = None
            if (ledger is not None and type(self.validator) is PostMergeValidator and known_context is None
                    and Path(self.validator.project_root).resolve() == repo_root.resolve()
                    and (selection_capture['inputs']['config'].get('commands') or {}).get('domain_results') is not None):
                try:
                    import tempfile
                    from nightshift_verification.domain_qualification import prepare
                    from worktree_paths import worktree_base
                    domain_owner = ledger_owner or ledger._new_ledger_promotion_owner(repo_root, self.metrics.run_id)
                    domain_qualification = prepare(domain_owner, repo_root, selection_capture,
                        status_store, Path(tempfile.mkdtemp(prefix='nightshift-domain-main-')) / 'qualification',
                        spec_id=handle.spec_id, artifact_directory=worktree_base(repo_root) / '_domain-tools')
                except (ValueError, OSError, StatusStoreError) as error:
                    return False, 'domain_qualification_admission_unavailable: ' + str(error)
            previous = getattr(self.validator, '_ledger_test_runner', None)
            previous_selection = getattr(self.validator, '_suite_selection', None)
            previous_known = getattr(self.validator, '_known_flaky_context', None)
            previous_domain = getattr(self.validator, '_domain_qualification', None)
            previous_limitations = getattr(self.validator, '_known_limitations_context', None)
            self.validator._known_flaky_context = known_context
            self.validator._known_limitations_context = limitation_context
            self.validator._suite_selection = validator_selection
            self.validator._domain_qualification = domain_qualification
            if capture:
                self.validator._ledger_test_runner = capture_native
            try:
                passed, error, metadata = self.validator.validate()
            finally:
                self.validator._suite_selection = previous_selection
                self.validator._known_flaky_context = previous_known
                self.validator._domain_qualification = previous_domain
                self.validator._known_limitations_context = previous_limitations
                if capture:
                    self.validator._ledger_test_runner = previous
                metrics_target = repo_root / '.nightshift' / 'metrics'
                for scratch_dir in deferred_timings:
                    try:
                        if (repo_root / '.nightshift' / 'config.yaml').is_file():
                            ledger._publish_private_native_timings(
                                json.loads((scratch_dir / 'fresh-main-plan.json').read_text(encoding='utf-8')),
                                scratch_dir, metrics_target)
                    except (OSError, ValueError, KeyError):
                        pass  # timing telemetry never changes the gate
            if passed and ledger_owner is not None and suite_plan is not None:
                for name, suite_native in captured_suites.items():
                    if ((metadata.get('ledger_native_suites') or {}).get(name) is suite_native
                            and suite_native.get('record_status') == 'sealed' and suite_native.get('native_exit') == 0):
                        try:
                            ledger.stage_fresh_main_ledger(ledger.read_ledger_for_reuse(Path(suite_native['record'])),
                                repo_root, ledger.ledger_transport_root(self.project_root),
                                spec_id=handle.spec_id, owner=ledger_owner, suite=name)
                        except Exception:
                            pass  # as below: an unavailable reuse proof never reruns a suite
            native = metadata.get('ledger_native') or {}
            if passed and ledger_owner is not None and suite_plan is None and native is captured_native and native.get('record_status') == 'sealed' and native.get('native_exit') == 0:
                try:
                    ledger.stage_fresh_main_ledger(ledger.read_ledger_for_reuse(Path(native['record'])),
                        repo_root, ledger.ledger_transport_root(self.project_root),
                        spec_id=handle.spec_id, owner=ledger_owner)
                except Exception:
                    # The real validation passed; an unavailable reuse proof
                    # must leave the prior ledger intact, never rerun the suite.
                    pass
            output = error or metadata.get("output") or "main validation passed"
            observed('native_fallback', passed, metadata.get('domain_qualification'))
            return passed, output

        def terminal_gate(handle):
            return self.terminal_integrity_gate(handle, specs_dir=specs_dir)

        status_store = self._startup_status_store or StatusStore.for_specs_dir(specs_dir)
        status_store.require_repository(repo_root)

        def promote_ledger(handle, terminal_decision):
            # Called only after the queue's normal Done projection succeeds.
            # A bookkeeping refusal cannot change the accepted product outcome.
            if ledger_owner is None:
                return
            if not re.fullmatch(r'[A-Z][A-Z0-9-]*', handle.spec_id):
                return
            suite_plan = self._multi_suite_plan()
            if suite_plan is not None:
                # SPEC-NS-KIT-348: each declared suite promotes its own ledger.
                for suite in suite_plan.suites:
                    outcome = {'status': 'refused', 'reason': 'promotion_refused'}
                    try:
                        extras, ledger_path = self._suite_ledger_extras(ledger, settings, repo_root, suite.name)
                        outcome = ledger.promote_main_ledger(repo_root, ledger.ledger_transport_root(self.project_root),
                            spec_id=handle.spec_id, ledger_path=ledger_path, extras=extras, owner=ledger_owner,
                            main_branch=main_branch, status_store=status_store,
                            terminal_decision=terminal_decision, suite=suite.name)
                    except Exception as error:
                        outcome = {'status': 'refused', 'reason': error.reason if isinstance(error, ledger.LedgerRefusal) else 'promotion_refused'}
                    try:
                        ledger.persist_private(ledger.ledger_transport_root(self.project_root),
                            f'ledger-promotion-{handle.spec_id}.{suite.name}.json', json.dumps(outcome, sort_keys=True))
                    except (OSError, ValueError):
                        pass
                return
            outcome = {'status': 'refused', 'reason': 'promotion_refused'}
            try:
                extras = ledger.ledger_identity_extras(settings.get('identity'),
                    command=normalize_command((self.config.get('commands') or {}).get('test')),
                    exclude_kit_telemetry=settings.get('exclude_kit_telemetry', True),
                    **({'runner_kind': self.config['commands']['test_runner']}
                       if 'test_runner' in (self.config.get('commands') or {}) else {}))
                wip = ledger.ledger_transport_root(self.project_root)
                outcome = ledger.promote_main_ledger(repo_root, wip, spec_id=handle.spec_id,
                    ledger_path=str(settings.get('path') or ledger.LEDGER_RELATIVE_PATH), extras=extras,
                    owner=ledger_owner, main_branch=main_branch, status_store=status_store,
                    terminal_decision=terminal_decision)
            except Exception as error:
                outcome = {'status': 'refused', 'reason': error.reason if isinstance(error, ledger.LedgerRefusal) else 'promotion_refused'}
            try:
                ledger.persist_private(ledger.ledger_transport_root(self.project_root),
                    f'ledger-promotion-{handle.spec_id}.json', json.dumps(outcome, sort_keys=True))
            except (OSError, ValueError):
                # Unavailable bookkeeping cannot grant or revoke delivery.
                pass

        def authorization_gate(handle, candidate_sha, head_drift):
            # SPEC-294 R3/R6: the only place config/frontmatter is read for
            # this gate -- the queue itself stays policy-agnostic (mirrors
            # request_repair's injected-callable shape). Reads happen fresh
            # per call rather than being cached on the handle, so an edited
            # deploy_environment: or config.yaml is honored on the very next
            # merge attempt without a coordinator restart.
            deploy_environment = None
            spec_path = specs_dir / f"{handle.spec_id}.md"
            if spec_path.is_file():
                try:
                    deploy_environment = parse_spec_file(spec_path).frontmatter.get(
                        "deploy_environment"
                    )
                except Exception:
                    deploy_environment = None
            existing = deployment_tiers.check_candidate_authorization(
                reports_root_for_spec_path(spec_path), handle.spec_id,
                cfg=self.config, deploy_environment=deploy_environment,
                candidate_sha=candidate_sha, head_drift=head_drift,
            )
            risk_status = self._candidate_risk_authorization(handle, candidate_sha, head_drift)
            if existing.required and not existing.authorized:
                return existing
            if risk_status.required and not risk_status.authorized:
                return risk_status
            required = existing.required or risk_status.required
            return deployment_tiers.AuthorizationStatus(required, True,
                existing.reason + '; ' + risk_status.reason,
                'authorize' if required else existing.on_completion)

        return SerializedIntegrationQueue(
            repo_root=repo_root,
            main_branch=main_branch,
            validate_main=validate,
            after_integration_success=promote_ledger if ledger_owner is not None else None,
            request_repair=request_repair,
            status_store=status_store,
            dependency_graph=dependency_graph,
            max_repair_attempts=attempts,
            protected_surfaces=protected_surfaces,
            terminal_gate=terminal_gate,
            evidence_path=self.project_root / "reports" / "_wip" / f"integration-queue-{self.metrics.run_id}.json",
            release_surface_lease=ReleaseSurfaceLease(self.project_root),
            terminal_frontmatter_projector=TrackedTerminalFrontmatterProjector(
                repo_root, status_store,
                completion_inputs_provider=self._first_projection_inputs,
            ),
            authorization_gate=main_freeze_gate(
                repo_root, authorization_gate, probe=self._main_freeze_probe,
            ),
        )

    def build_integration_broker(self, *, request_repair=None, dependency_graph=None) -> IntegrationBroker:
        """Return the only parent-facing integration entry point for this run."""
        return IntegrationBroker(self.build_integration_queue(
            request_repair=request_repair, dependency_graph=dependency_graph,
        ))

    def reconcile_verifier_feedback(
        self, adapter: FeedbackRuntimeAdapter, initial_state: FeedbackState, *,
        parent_key: bytes, events=None, packet_inputs=None,
        integration_handles: Dict[str, WorktreeHandle] | None = None,
        integration_broker: IntegrationBroker | None = None,
    ) -> FeedbackState:
        """Execute SPEC-235/235-001 through the existing parent authority.

        The reducer owns policy and the supplied adapter owns only durable state,
        normalized polling, and keyed effect execution. Implementer-blocked
        diagnosis remains a source-specific admission inside that same reducer;
        it does not create another scheduler or lifecycle owner. Integration effects must
        still enter :meth:`build_integration_broker`; this method does not expose
        merge or lifecycle authority to a worker or verifier.
        """
        receipt_namespace = hashlib.sha256(
            f"{initial_state.run_id}:{initial_state.spec_id}".encode("utf-8")
        ).hexdigest()
        durable_adapter = DurableIntegrationReceiptAdapter(
            adapter,
            store_root=(
                self.project_root / "reports" / "_wip"
                / "integration-receipts" / receipt_namespace
            ),
        )
        brokered_adapter = IntegrationBrokerFeedbackAdapter(
            durable_adapter,
            broker_factory=(
                (lambda: integration_broker)
                if integration_broker is not None
                else self.build_integration_broker
            ),
            handles=integration_handles or {},
        )
        return reconcile_feedback(
            brokered_adapter, initial_state, parent_key=parent_key,
            events=events, packet_inputs=packet_inputs,
        )

    def initialize_verifier_feedback_state(
        self, *, run_id: str, spec_id: str, candidate_revision: str,
        dispatch_plan: Dict[str, Any], containment_evidence: Dict[str, Any],
        expected_ac_ids: Tuple[str, ...], original_authority: Tuple[str, ...],
        candidate_branch: str = "", candidate_worktree_ref: str = "",
        implementer_ids: Tuple[str, ...] = (),
    ) -> FeedbackState:
        """Pin the private candidate revision to its public verifier identity.

        Only the coordinator receives ``candidate_revision``.  The returned
        durable state uses its opaque implementation digest for reducer/event
        binding while retaining the exact revision solely for parent Git
        comparisons during a possible remediation transition.
        """
        from verification_report import validate_prehandoff_evidence
        validate_prehandoff_evidence(containment_evidence, candidate_revision, repository=self.project_root, require_head=True)
        # This stage binds prepared inputs, before any verifier verdict exists.
        from verification_report import validate_prepared_dispatch_identity
        identity = validate_prepared_dispatch_identity(
            dispatch_plan=dispatch_plan,
            containment_evidence=containment_evidence,
            spec_id=spec_id,
            run_id=run_id,
            candidate_revision=candidate_revision,
        )
        return FeedbackState(
            run_id=run_id,
            spec_id=spec_id,
            implementation_head_digest=identity["implementation_head_digest"],
            expected_ac_ids=expected_ac_ids,
            original_authority=original_authority,
            candidate_branch=candidate_branch,
            candidate_worktree_ref=candidate_worktree_ref,
            implementer_ids=implementer_ids,
            candidate_revision=candidate_revision,
            verifier_head_commit=str(dispatch_plan["head_commit"]),
            containment_binding_digest=identity["containment_binding_digest"],
        )

    def preflight(self) -> None:
        """Validate pre-flight checks. Raise on failure."""
        try:
            observation = clean_main(self.project_root,
                main_branch=str((self.config.get('git') or {}).get('main_branch', 'main')))
        except KickoffRefused as refusal:
            raise CoordinatorError(f"{refusal.reason}: {refusal.observation.get('tracked', [])}") from refusal
        self.metrics.data['kickoff_clean_main'] = observation
        install_root = self.project_root / ".nightshift"
        if not install_root.is_dir():
            install_root = Path(__file__).resolve().parent
        if run_install_admission is None:
            raise CoordinatorError(
                "validate_install.py is unavailable; installation admission cannot run."
            )
        admission = run_install_admission(
            None, install_root=install_root, invocation_kind="coordinator"
        )
        if not admission.get("ok"):
            raise CoordinatorError(
                admission.get("reason")
                or f"Installation admission gate result: {admission.get('admission', 'indeterminate')}."
            )
        self._shared_admission = admission

        # Check all specs are ready
        for spec_file in self.spec_files:
            if not spec_file.exists():
                raise CoordinatorError(f"Spec file not found: {spec_file}")

            frontmatter, status = read_spec_frontmatter(spec_file)
            spec_id = frontmatter.get('id', 'UNKNOWN')
            if frontmatter.get('type') != 'main':
                try:
                    admission = kickoff_admission(self.project_root, spec_file,
                        main_branch=str((self.config.get('git') or {}).get('main_branch', 'main')),
                        allow_overlap=self.allow_overlap)
                    self.__dict__.setdefault('_kickoff_admissions', {})[spec_id] = admission
                    self.metrics.data.setdefault('kickoff_preflights', {})[spec_id] = admission
                except KickoffRefused as refusal:
                    raise CoordinatorError(f'{refusal.reason}: {refusal.observation}') from refusal

            try:
                validate_spec_readiness(spec_file, spec_id)
            except SpecReadyError as e:
                raise CoordinatorError(f"Spec {spec_id} not ready: {e}")

            # Opt-in parallel dispatch already filters each consumer through
            # its frontier. A batch-level refusal here would stop independent
            # siblings (NFR-001 I4); this backstop is for the sequential path.
            if not self.parallel_dispatch_enabled():
                gate = dependency_registry.start_gate(spec_file.parent, frontmatter)
                if not gate["ok"]:
                    raise CoordinatorError("; ".join(reason["message"] for reason in gate["reasons"]))

            if frontmatter.get('type') == 'main':
                for child_spec_id in frontmatter.get('implementation_order') or frontmatter.get('children') or []:
                    child_spec_file = self._child_spec_path(spec_file, child_spec_id)
                    if not child_spec_file.exists():
                        raise CoordinatorError(f"Child spec file not found for {child_spec_id}: {child_spec_file}")
                    child_fm, _ = read_spec_frontmatter(child_spec_file)
                    if not self.parallel_dispatch_enabled():
                        gate = dependency_registry.start_gate(child_spec_file.parent, child_fm)
                        if not gate["ok"]:
                            raise CoordinatorError("; ".join(reason["message"] for reason in gate["reasons"]))
                    try:
                        validate_spec_readiness(child_spec_file, child_spec_id)
                    except SpecReadyError as e:
                        raise CoordinatorError(f"Child spec {child_spec_id} not ready: {e}")

        if 'commands' not in self.config or not isinstance(self.config.get('commands'), dict):
            raise CoordinatorError("Config must define a commands mapping")

    def run(self) -> int:
        """
        Execute coordinator flow. Return exit code.
        0 = success, 1 = preflight failed, 2 = impl agent failed, 3 = validation failed, 4 = review hold
        """
        try:
            self.preflight()
        except CoordinatorError as e:
            print(f"PREFLIGHT FAILED: {e}", file=sys.stderr)
            return 1

        start_time = datetime.now(timezone.utc)

        if self.parallel_dispatch_enabled():
            return self._run_parallel_specs(start_time)

        # Process each spec
        for spec_file in self.spec_files:
            frontmatter, _ = read_spec_frontmatter(spec_file)
            spec_id = frontmatter.get('id', 'UNKNOWN')

            try:
                self._run_spec(spec_id, spec_file, frontmatter)
                self.metrics.data['specs_completed'] += 1
            except EconomicsHold as e:
                self.metrics.data.setdefault('specs_held', []).append(spec_id)
                print(f'SPEC {spec_id} REVIEW NEEDED: {e}', file=sys.stderr)
                continue
            except ValidationError as e:
                self.metrics.data['specs_failed'] += 1
                print(f"SPEC {spec_id} FAILED VALIDATION: {e}", file=sys.stderr)
                return 3
            except Exception as e:
                self.metrics.data['specs_failed'] += 1
                print(f"SPEC {spec_id} FAILED: {e}", file=sys.stderr)
                return 2

        # Record metrics
        elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
        self.metrics.record_completion(elapsed, 30)  # Assume 30s coordinator overhead
        metrics_file = self.metrics.save()

        print(f"Coordinator complete. Metrics: {metrics_file}")
        return 4 if self.metrics.data.get('specs_held') else 0

    def _warn(self, message: str) -> None:
        """Record and emit a coordinator warning."""
        self.metrics.data.setdefault('warnings', []).append(message)
        print(f"WARNING: {message}", file=sys.stderr)

    def _delegate_spec(
        self,
        spec_id: str,
        spec_file: Path,
        brief: str,
    ) -> Dict[str, Any]:
        """Placeholder implementation-agent delegation hook.

        Completion acceptance never comes from this worker-facing result. The
        distinct parent evidence provider remains unwired by default.
        """
        raise CoordinatorError(
            'implementation_harness_unavailable: configure a real isolated worker adapter; '
            'the coordinator cannot manufacture an implementation result'
        )

    def _child_spec_path(self, parent_file: Path, child_spec_id: str) -> Path:
        """Resolve a child spec file relative to the parent spec directory.

        Real Nightshift spec files are usually named ``SPEC-123-slug.md`` rather
        than exactly ``SPEC-123.md``. Prefer an exact match, then fall back to a
        prefix glob so ``implementation_order: [SPEC-123]`` still resolves.
        """
        exact = parent_file.parent / f"{child_spec_id}.md"
        if exact.exists():
            return exact

        try:
            match = find_spec_file(parent_file.parent, child_spec_id)
        except AmbiguousSpecFile as exc:
            raise CoordinatorError(
                f"Multiple child spec files match {child_spec_id}: "
                + ", ".join(path.name for path in exc.candidates)
            ) from exc
        return match if match is not None else exact

    def _detect_related_stacks(self, child_results: List[Dict[str, Any]]) -> List[str]:
        """Detect additional stacks affected by shared-file changes."""
        stacks = self.config.get('stacks')
        if not isinstance(stacks, dict):
            return []

        related: set[str] = set()
        for child in child_results:
            child_stack = child.get('stack')
            if not child_stack or child_stack not in stacks:
                continue
            child_root = stacks[child_stack].get('root', '.')
            for rel_path in child.get('files_changed') or []:
                if path_matches_root(rel_path, child_root):
                    continue
                for stack_name, profile in stacks.items():
                    if stack_name == child_stack:
                        continue
                    if path_matches_root(rel_path, profile.get('root', '.')):
                        related.add(stack_name)
        return sorted(related)

    def _run_main_spec(self, spec_id: str, spec_file: Path, frontmatter: Dict[str, Any]) -> None:
        """Enter only actual controller ancestry; invalidate even pre-entry errors."""
        from kickoff_preflight import _ControllerSession, _PARENT_ISSUER
        session = getattr(self, '_controller_session', None)
        entered = False
        try:
            actual, _ = read_spec_frontmatter(spec_file)
            if (actual.get('id') != spec_id or actual.get('type') != 'main'
                    or (actual.get('implementation_order') or actual.get('children')) !=
                       (frontmatter.get('implementation_order') or frontmatter.get('children'))):
                raise KickoffRefused('controller_child_membership_changed')
            if session is None:
                session = _ControllerSession(self, spec_file, issuer=_PARENT_ISSUER)
            session.enter(spec_file);entered = True
            return self._run_main_spec_body(spec_id, spec_file, frontmatter)
        finally:
            selected = session or getattr(self, '_controller_session', None)
            if type(selected) is _ControllerSession:
                if entered and selected.open:selected.leave(spec_file)
                else:selected.close()
            elif selected is not None:self._controller_session = None

    def _publish_controller_status(self, spec_file: Path, status: str) -> None:
        session = getattr(self, '_controller_session', None)
        if session is None:
            return set_spec_status(spec_file, status, delivery_run_id=self.metrics.run_id)
        return session.publish_status(spec_file, status)

    def _known_limitations_run_context(self, spec_file: Path, frontmatter: Optional[Dict[str, Any]] = None,
                                       pin_ref: Optional[str] = None):
        """SPEC-NS-KIT-271 kickoff pin of the trusted catalog; None keeps strict behaviour.

        Unavailable trusted input never grants anything: errors also yield None.
        """
        try:
            from known_limitations import RunContext
            install = Path(spec_file).resolve().parent.parent
            root = Path(self.project_root).resolve()
            try:
                config_path = (install / 'config.yaml').relative_to(root).as_posix()
            except ValueError:
                config_path = 'config.yaml'
            waived = []
            for item in (frontmatter or {}).get('nfr_waivers') or []:
                name = item.get('id') if isinstance(item, dict) else item
                if isinstance(name, str):
                    waived.append(name)
            return RunContext.for_run(
                root, trusted_ref=str((self.config.get('git') or {}).get('main_branch', 'main')),
                run_id=str(self.metrics.run_id), config=self.config, config_paths=[config_path],
                receipts=install / 'reports' / '_wip' / 'known-limitations' / (str(self.metrics.run_id) + '.jsonl'),
                nfr_waived=waived, spec_id=(frontmatter or {}).get('id') or Path(spec_file).stem, pin_ref=pin_ref)
        except (ImportError, OSError, ValueError):
            return None

    def _run_main_spec_body(self, spec_id: str, spec_file: Path, frontmatter: Dict[str, Any]) -> None:
        from known_flaky import capture_baseline, owner_context
        known_baseline = capture_baseline(self.project_root)
        limitation_context = self._known_limitations_run_context(spec_file, frontmatter)
        """Process a container spec by executing its children, then the integration gate."""
        child_ids = frontmatter.get('implementation_order') or frontmatter.get('children') or []
        if not child_ids:
            raise CoordinatorError(f"Main spec {spec_id} has no children to execute")

        self._publish_controller_status(spec_file, 'in_progress')
        child_results: List[Dict[str, Any]] = []

        for child_spec_id in child_ids:
            child_spec_file = self._child_spec_path(spec_file, child_spec_id)
            if not child_spec_file.exists():
                raise CoordinatorError(f"Child spec file not found for {child_spec_id}: {child_spec_file}")

            child_frontmatter, _ = read_spec_frontmatter(child_spec_file)
            result = self._run_spec(child_spec_id, child_spec_file, child_frontmatter)
            child_results.append(result)

        # Result acceptance owns the fresh post-work comparison.  It runs
        # before integration validation or lifecycle terminalization.
        self._accept_managed_payload(spec_id)
        related_stacks = self._detect_related_stacks(child_results)
        previous_known = getattr(self.validator, '_known_flaky_context', None)
        previous_limitations = getattr(self.validator, '_known_limitations_context', None)
        self.validator._known_flaky_context = owner_context(self.project_root, spec_file, self.config,
            baseline=known_baseline, spec_id=spec_id, run_id=self.metrics.run_id)
        self.validator._known_limitations_context = limitation_context  # integration handoff recheck
        try:
            passed, error, metadata = self.validator.validate_integration(
                main_spec_id=spec_id, related_stack_names=related_stacks)
        finally:
            self.validator._known_flaky_context = previous_known
            self.validator._known_limitations_context = previous_limitations

        if metadata.get('warning'):
            self._warn(metadata['warning'])

        gate_entry = {
            'spec_id': spec_id,
            'integration_gate': metadata.get('integration_gate'),
            'related_stacks': related_stacks,
            'children': [
                {
                    'spec_id': child['spec_id'],
                    'stack': child.get('stack'),
                    'files_changed': child.get('files_changed', []),
                }
                for child in child_results
            ],
        }

        if passed:
            self._publish_controller_status(spec_file, 'done')
            self.metrics.data['integration_gates'].append(gate_entry)
            return

        report_path = self.integration_reporter.create(
            main_spec_id=spec_id,
            child_results=child_results,
            validation_output=error or metadata.get('output') or "(no output)",
            related_stacks=related_stacks,
        )
        gate_entry['report_path'] = str(report_path)
        gate_entry['failure_output'] = error
        self.metrics.data['integration_gates'].append(gate_entry)
        raise ValidationError(f"Cross-stack integration gate failed for {spec_id}: {error}")

    def _economics_event_context(self, spec_id: str, event: str) -> Optional[Dict[str, Any]]:
        if not (self.config.get('verification_economics') or {}).get('enabled', False):
            return None
        selected = next((path for path in self.spec_files if read_spec_frontmatter(path)[0].get('id') == spec_id), None)
        if selected is None:
            return None
        provider = self._economics_context_provider
        return {'root': str(selected.parent.parent), 'repository': str(self.project_root),
                'spec_file': str(selected), 'source_ref': 'HEAD', 'run_id': self.metrics.run_id,
                'context': provider(spec_id, event) if provider is not None else {}}

    def _economics_stage(self, spec_id: str, phase: str, *, finished: bool = False) -> None:
        session = getattr(self, '_controller_session', None)
        if session is not None:
            return session.emit_phase(spec_id, phase, finished)
        log = getattr(self, '_economics_log', None)
        if log is not None:
            log.emit('phase_finished' if finished else 'phase_started', spec_id=spec_id, phase=phase,
                     **({'measurement_state': 'measured'} if finished else {}))

    def _economics_admission(self, spec_id: str, spec_file: Path, action: str, command: str) -> None:
        import verification_economics as economics
        policy = self.config.get('verification_economics', {})
        if not policy.get('enabled', False):
            return
        provider = self._economics_context_provider
        context = provider(spec_id, action) if provider is not None else {}
        intent = context.get('intent', {})
        proposal = economics.pinned_proposal(self.project_root, spec_file, source_ref='HEAD',
            command=command, action=action, action_id=action,
            expected_new_evidence=intent.get('expected_new_evidence', ''),
            changed_boundary=intent.get('changed_boundary', ''))
        decision = economics.admit_launch(spec_file.parent.parent, spec_file,
            run_id=self.metrics.run_id, proposal=proposal, context=context, policy=policy,
            phase='sample')
        self.metrics.data.setdefault('verification_economics', {})[spec_id] = decision
        if not decision['launch_allowed']:
            raise EconomicsHold('verification economics review_needed: ' + ','.join(decision['reason_codes']))

    def _kickoff_launch_admission(self, spec_id: str, spec_file: Path) -> dict:
        """Refresh the existing common rule and retain its real diagnostics, never launch."""
        try:
            session = getattr(self, '_controller_session', None)
            if session is not None:
                original = session.capture_for(spec_file)
                observation = recheck_launch_admission(self.project_root, spec_file, original, allow_overlap=self.allow_overlap)
                self.metrics.data.setdefault('kickoff_preflights', {})[spec_id] = observation
                return observation
            original = self.__dict__.setdefault('_kickoff_admissions', {}).get(spec_id)
            if original is None:
                observation = kickoff_admission(self.project_root, spec_file,
                    main_branch=str((self.config.get('git') or {}).get('main_branch', 'main')),
                    allow_overlap=self.allow_overlap)
                self._kickoff_admissions[spec_id] = observation
            else:
                observation = recheck_launch_admission(self.project_root, spec_file, original,
                    allow_overlap=self.allow_overlap)
        except KickoffRefused as refusal:
            self.metrics.data.setdefault('kickoff_preflights', {})[spec_id] = refusal.observation
            raise
        self.metrics.data.setdefault('kickoff_preflights', {})[spec_id] = observation
        return observation

    def _run_spec(self, spec_id: str, spec_file: Path, frontmatter: Dict[str, Any]) -> Dict[str, Any]:
        """
        Execute a single spec through its lifecycle.
        1. Assemble context pointers
        2. Generate brief
        3. Delegate to implementation agent
        4. Handle outcome
        5. Post-merge validation if needed
        """
        try:
            actual, _ = read_spec_frontmatter(spec_file)
            if (actual.get('id') != spec_id or (actual.get('type') == 'main') != (frontmatter.get('type') == 'main')):
                raise KickoffRefused('controller_role_source_changed')
            self.metrics.data['specs_queued'] += 1
            if frontmatter.get('type') == 'main':
                from kickoff_preflight import _ControllerSession, _PARENT_ISSUER
                if getattr(self, '_controller_session', None) is None:
                    _ControllerSession(self, spec_file, issuer=_PARENT_ISSUER)
                else:
                    self._kickoff_launch_admission(spec_id, spec_file)
            else:
                self._kickoff_launch_admission(spec_id, spec_file)
            self._economics_stage(spec_id, 'admission')
            # Keep the exact admission receipt for this selected spec.  A later
            # admission would bless changed bytes and is not a terminal check.
            self._admit_managed_payload(spec_id)
            # Bind only this coordinator's owned validation subprocesses; other harness activity is not inferred.
            from status_store import StatusStore
            try:
                self.validator.activity_context = (StatusStore.for_specs_dir(spec_file.parent), spec_id, self.metrics.run_id)
            except Exception:
                self.validator.activity_context = None  # Telemetry cannot add a new execution gate.

            if frontmatter.get('type') == 'main':
                self._run_main_spec(spec_id, spec_file, frontmatter)
                return {
                    'status': 'success',
                    'spec_id': spec_id,
                    'stack': None,
                    'files_changed': [],
                }

            try:
                verify_required_inputs(self.project_root, frontmatter, spec_file=spec_file)
            except SpecContractError as exc:
                if hasattr(exc, 'readiness'):
                    self.metrics.data.setdefault('verifier_input_readiness', {})[spec_id] = exc.readiness
                if exc.status is not None:
                    update_spec_status(spec_file, status=exc.status, message=str(exc), error_type=exc.error_type)
                raise

            from verification_report import verifier_input_readiness
            self.metrics.data.setdefault('verifier_input_readiness', {})[spec_id] = verifier_input_readiness(self.project_root, spec_file)

            # Step 1: Assemble context pointers
            assembler = ContextPointerAssembler(
                self.project_root, self.config, frontmatter, self.argo_home, spec_file=spec_file
            )
            self._economics_stage(spec_id, 'context_load')
            context_pointers = assembler.assemble()

            # Step 2: Generate brief for implementation agent
            brief = self._generate_agent_brief(spec_id, spec_file, context_pointers)

            # Step 3: Recheck at launch, then delegate to implementation agent.
            verify_required_inputs(self.project_root, frontmatter, spec_file=spec_file)
            self._economics_admission(spec_id, spec_file, 'implementation', 'implementation-agent')
            self._economics_stage(spec_id, 'implementation')
            self._kickoff_launch_admission(spec_id, spec_file)
            session = getattr(self, '_controller_session', None)
            if session is not None:
                session.begin_worker(spec_file)  # controller frames can never reach delegation
            from known_flaky import capture_baseline, owner_context
            known_baseline = capture_baseline(self.project_root)
            limitation_context = self._known_limitations_run_context(spec_file, frontmatter)  # kickoff pin
            try:
                agent_result = self._delegate_spec(spec_id, spec_file, brief)
            finally:
                if session is not None:session.end_worker(spec_file)
            self._economics_stage(spec_id, 'implementation', finished=True)
            self._enforce_run_token_ceiling(spec_id, spec_file, agent_result)

            # Step 5: Post-merge validation
            if agent_result['status'] == 'success':
                acceptance = self._accept_managed_payload(spec_id)
                self.metrics.data.setdefault('managed_payload_acceptance', []).append({
                    'spec_id': spec_id,
                    'outcome': acceptance['outcome'],
                    'reason_code': acceptance['reason_code'],
                    'artifact_path': acceptance['artifact_path'],
                    'artifact_sha256': acceptance['artifact_sha256'],
                    'receipt_check': (acceptance.get('receipt_check') or {}).get('check'),
                })
                try:
                    verification = verify_output_artifact(self.project_root, frontmatter)
                except SpecContractError as exc:
                    update_spec_status(spec_file, status=exc.status, message=str(exc), error_type=exc.error_type)
                    raise
                if verification is not None:
                    self.metrics.data.setdefault('artifact_verifications', []).append(
                        {
                            'spec_id': spec_id,
                            **verification,
                        }
                    )
                self._economics_admission(spec_id, spec_file, 'candidate_validation',
                    str((self.config.get('commands') or {}).get('test') or 'candidate validation'))
                self._economics_stage(spec_id, 'validation')
                previous_known = getattr(self.validator, '_known_flaky_context', None)
                previous_limitations = getattr(self.validator, '_known_limitations_context', None)
                self.validator._known_flaky_context = owner_context(self.project_root, spec_file, self.config,
                    baseline=known_baseline, spec_id=spec_id, run_id=self.metrics.run_id)
                self.validator._known_limitations_context = limitation_context  # verification handoff recheck
                try:
                    passed, error, validation_meta = self.validator.validate(frontmatter)
                finally:
                    self.validator._known_flaky_context = previous_known
                    self.validator._known_limitations_context = previous_limitations
                self._economics_stage(spec_id, 'validation', finished=True)
                if not passed:
                    self.metrics.data['post_merge_validations'].append({
                        'spec_id': spec_id,
                        'developer_said_done': True,
                        'main_green_after_merge': False,
                        'failure_output': error,
                        'stack': validation_meta.get('stack'),
                        'build_command': validation_meta.get('build_command'),
                        'test_command': validation_meta.get('test_command'),
                    })
                    raise ValidationError(f"Post-merge validation failed for {spec_id}: {error}")
                else:
                    self.metrics.data['post_merge_validations'].append({
                        'spec_id': spec_id,
                        'developer_said_done': True,
                        'main_green_after_merge': True,
                        'stack': validation_meta.get('stack'),
                        'build_command': validation_meta.get('build_command'),
                        'test_command': validation_meta.get('test_command'),
                        'skipped': validation_meta.get('skipped', False),
                    })
                self._publish_controller_status(spec_file, 'done')
                return {
                    'status': 'success',
                    'spec_id': spec_id,
                    'stack': frontmatter.get('stack'),
                    'branch': agent_result.get('branch'),
                    'commit_hash': agent_result.get('commit_hash'),
                    'files_changed': list(agent_result.get('files_changed') or []),
                }

            raise CoordinatorError(f"Implementation agent did not complete {spec_id}: {agent_result['status']}")
        except BaseException:
            from kickoff_preflight import _ControllerSession
            session = getattr(self, '_controller_session', None)
            if type(session) is _ControllerSession:session.close()
            elif session is not None:self._controller_session = None
            raise

    def _enforce_run_token_ceiling(
        self, spec_id: str, spec_file: Path, agent_result: Dict[str, Any]
    ) -> None:
        """Refuse a breached run, retaining its reported partial work verbatim.

        This is intentionally a post-observation refusal: it records provider
        usage and stops the coordinator. It never changes a request or history
        in an attempt to continue below the ceiling.
        """
        ceiling = run_token_ceiling(self.config)
        observed = observed_token_spend(agent_result)
        if observed <= ceiling:
            return

        reason = f"run_token_ceiling {ceiling} breached: observed spend {observed}"
        partial_work = dict(agent_result)
        partial_work["description"] = reason
        gap_report = self.gap_reporter.create(
            spec_id=spec_id,
            spec_file=str(spec_file),
            gap_type="token_ceiling",
            phase_stopped=3,
            research_attempts=0,
            summary=reason,
            what_tried=["Accepted provider-reported token usage without modifying the run context."],
            what_would_unblock=["Raise run_token_ceiling after reviewing historical usage and this breach report."],
            partial_work=partial_work,
        )
        self._record_run_spend_ceiling_breach(spec_id, ceiling, observed, gap_report)
        update_spec_status(
            spec_file,
            status="blocked",
            message=reason,
            error_type="run_token_ceiling_exceeded",
        )
        raise RunTokenCeilingExceeded(f"{reason}; report: {gap_report}")

    def _record_run_spend_ceiling_breach(
        self, spec_id: str, ceiling: int, observed: int, gap_report: Path
    ) -> Path:
        """Append the refusal event to the human-facing per-day run report."""
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        report_path = self.project_root / "reports" / f"{date}-nightshift-report.md"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        if not report_path.exists():
            report_path.write_text(f"# Nightshift Report — {date}\n\n**Outcome:** blocked\n", encoding="utf-8")
        with report_path.open("a", encoding="utf-8") as report:
            report.write(
                f"\n## Run Spend Ceiling Breach\n\n"
                f"- Spec: {spec_id}\n"
                f"- Ceiling: {ceiling}\n"
                f"- Observed spend: {observed}\n"
                f"- Partial work: {gap_report}\n"
            )
        return report_path

    def _generate_agent_brief(
        self, spec_id: str, spec_file: Path, context_pointers: Dict[str, Any]
    ) -> str:
        """Generate a brief only after the parent recorded verified worktree startup."""
        startup = context_pointers.get('kickoff_preflight')
        if (not isinstance(startup, dict) or startup.get('permissions') not in {'copied', 'absent'}
                or not isinstance(startup.get('board'), dict) or not startup['board'].get('board')
                or not isinstance(startup.get('heartbeat_path'), str) or not startup['heartbeat_path']):
            raise CoordinatorError('isolated_worktree_preflights_missing: prepare permissions, board read-back and heartbeat before briefing')
        brief = f"""# Nightshift Implementation Spec: {spec_id}

You have been delegated this spec by the Nightshift Coordinator.

## Your Task

Implement the spec at: {spec_file}

Follow the LOOP.md protocol exactly. Your goal is to:
1. Read and understand the spec
2. Plan implementation with tests
3. Write tests that match acceptance criteria
4. Implement the code
5. Run static analysis and reviews
6. Validate against acceptance criteria
7. Commit and report results

## Context to Read

Before starting, read these pointers:

### DevKB Files (technology lessons)
"""
        for devkb_file in context_pointers.get('devkb', []):
            brief += f"- {devkb_file}\n"

        brief += "\n### Project context folders (.agent-context/, .argo/)\n"
        for argo_folder in context_pointers.get('argo_folders', []):
            brief += f"- {argo_folder}\n"

        brief += "\n### Cortex Tags to Query\n"
        cortex = context_pointers.get('cortex', {})
        brief += f"Tags: {', '.join(cortex.get('tags', []))}\n"
        brief += f"Last {cortex.get('last_sessions', 3)} sessions\n"

        brief += "\n### Knowledge Files\n"
        for knowledge_file in context_pointers.get('knowledge', []):
            brief += f"- {knowledge_file}\n"

        brief += "\n### Project Files\n"
        for project_file in context_pointers.get('project_files', []):
            brief += f"- {project_file}\n"

        required_inputs = context_pointers.get('required_inputs', [])
        if required_inputs:
            brief += "\n### Required Inputs (load these into working context)\n"
            for payload in required_inputs:
                brief += f"\n## Required Input: {payload['path']}\n\n"
                brief += "```text\n"
                brief += payload['content'].rstrip()
                brief += "\n```\n"

        kickoff = context_pointers.get('kickoff_preflight', {})
        if kickoff:
            brief += ("\n### Kickoff observations\n"
                f"permissions: {kickoff.get('permissions', 'unknown')}\n"
                f"board: {kickoff.get('board', {}).get('board', 'stale unknown')}\n"
                f"heartbeat: {kickoff.get('heartbeat_path') or 'parent must assign shared heartbeat'}\n")
        brief += ("\nBefore a tool call expected to need approval, and after every denied call, "
            "publish `waiting_on: owner_approval`, `waiting_command` and a UTC `waiting_since` "
            "in the assigned shared heartbeat. Clear the wait only when it is resolved.\n")
        brief += f"""

## Important Constraints

- **Read LOOP.md first** — it is the authoritative spec execution protocol
- **Do not guess** — if you hit an information gap, spawn a research subagent
- **Circuit breaker** — if you spawn 3+ research subagents on the same gap, STOP
- **Gap reports** — if you must stop, produce a structured gap report at:
  .nightshift/reports/GAP-{spec_id}-{{TIMESTAMP}}.md
- **No implementation without a spec** — the coordinator enforces this

## Success Criteria

When done:
1. All acceptance criteria are met and tested
2. Code passes lint, type check, and build
3. Tests pass and coverage is adequate
4. Git branch is clean (all changes committed)
5. Metrics YAML is complete and valid

Report your outcome to the coordinator.
"""
        from known_flaky import registration_brief
        brief += registration_brief(self.project_root, str((self.config.get('git') or {}).get('main_branch', 'main')))
        return brief


def main():
    """CLI entry point."""
    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} <project_root> <spec_file> [<spec_file> ...]", file=sys.stderr)
        print(f"       {sys.argv[0]} <project_root> --all", file=sys.stderr)
        sys.exit(1)

    arguments = list(sys.argv[1:])
    allow_overlap = '--allow-overlap' in arguments
    arguments = [argument for argument in arguments if argument != '--allow-overlap']
    economics_context_path = None
    if '--economics-context' in arguments:
        index = arguments.index('--economics-context')
        if index + 1 >= len(arguments):
            raise CoordinatorError('--economics-context requires a private JSON file')
        economics_context_path = Path(arguments[index + 1])
        del arguments[index:index + 2]
    project_root = Path(arguments[0])
    argo_home = Path.home() / 'Dropbox' / 'Argo'

    # Determine which specs to run
    if len(arguments) > 1 and arguments[1] == '--all':
        # Run all ready specs
        specs_dir = project_root / '.nightshift' / 'specs'
        if not specs_dir.exists():
            print("ERROR: .nightshift/specs/ not found", file=sys.stderr)
            sys.exit(1)
        spec_files = sorted(specs_dir.glob('SPEC-*.md'))
    else:
        # Run specified specs
        spec_files = [Path(s) for s in arguments[1:]]

    if not spec_files:
        print("ERROR: No specs to run", file=sys.stderr)
        sys.exit(1)

    # Run coordinator
    try:
        provider = (lambda spec_id, action: json.loads(economics_context_path.read_text())) if economics_context_path else None
        coordinator = Coordinator(project_root, spec_files, argo_home, economics_context_provider=provider,
            allow_overlap=allow_overlap)
        exit_code = coordinator.run()
        sys.exit(exit_code)
    except CoordinatorError as e:
        print(f"COORDINATOR ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
