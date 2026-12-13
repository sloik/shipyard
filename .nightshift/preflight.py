#!/usr/bin/env python3
"""preflight.py — mechanize LOOP Step 1 preflight capture (SPEC-089-001).

Checks the git baseline, selected spec status, after: dependencies, and configured
baseline commands, then writes a structured JSON artifact for reports/metrics.
The command is additive: it never edits specs or stages files.

Usage:
    python3 preflight.py --spec-id SPEC-XXX [--config .nightshift/config.yaml]
        [--specs-dir .nightshift/specs] [--metrics-dir .nightshift/metrics]
        [--repo .]
Exit code is 0 when no blocking preflight failures are found, 1 otherwise.
"""

from __future__ import annotations

import dependency_registry

import argparse
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# One implementation owner for context/preparation, with legacy API exports.

GUIDE_MAX_BYTES = 24 * 1024
RELEASE_INVENTORY_RECORD = "tests/fixtures/spec-229-006/le2-installed-allow.json"
GUIDE_FRONT_KEYS = ("Load when:", "Covers:", "Not here:", "Requires:")
GUIDE_UI_ONLY = frozenset({
    ("POST", "/api/performance/client"), ("POST", "/api/reports/read"),
    ("POST", "/api/reports/read-all"), ("POST", "/api/open/spec/{spec_id}"),
    ("POST", "/api/open/spec/{spec_id}/finder"), ("POST", "/api/open/spec/{spec_id}/terminal"),
    ("POST", "/api/open/report/{filename}"), ("GET", "/api/prompts"),
    ("GET", "/api/prompts/{scope}/{id}"), ("POST", "/api/prompts/{scope}"),
    ("PUT", "/api/prompts/{scope}/{id}"), ("DELETE", "/api/prompts/{scope}/{id}"),
    ("POST", "/api/prompts/{scope}/{id}/render"),
    ("POST", "/api/spec/{spec_id}/transfer-refusal"),
    ("DELETE", "/api/spec/{spec_id}/transfer-refusal"),
})
_ROUTE_DECORATOR_RE = re.compile(r"@app\.(get|post|put|patch|delete)\(")
_ROUTE_RE = re.compile(r'@app\.(get|post|put|patch|delete)\(\s*"([^"]+)"')


def guide_size_problems(text: str) -> list[str]:
    size = len(text.encode("utf-8"))
    return [f"guide is {size} bytes (max {GUIDE_MAX_BYTES})"] if size > GUIDE_MAX_BYTES else []


def guide_front_block_problems(text: str) -> list[str]:
    """Validate the bounded guide front block shared by release and guide tests."""
    block = []
    for line in text.splitlines():
        if not line.strip():
            break
        block.append(line)
    problems = []
    if len(block) > 5:
        problems.append(f"front block has {len(block)} lines (max 5)")
    found = [next((key for key in GUIDE_FRONT_KEYS if line.startswith(key)), None) for line in block]
    problems.extend(f"front block lacks '{key}'" for key in GUIDE_FRONT_KEYS if key not in found)
    return problems


def _normal_route(path: str) -> str:
    return re.sub(r"\{(\w+):\w+\}", r"{\1}", path)


def board_routes(board_text: str) -> set[tuple[str, str]]:
    """Read literal board routes plus inert shared-service registration."""
    found = {(match.group(1).upper(), _normal_route(match.group(2))) for match in _ROUTE_RE.finditer(board_text)}
    decorators = len(_ROUTE_DECORATOR_RE.findall(board_text))
    if not decorators or decorators != len(_ROUTE_RE.findall(board_text)) or decorators < len(found):
        raise ValueError("board route decorator parse is incomplete")
    if "prompt_snippets.register_library_routes(app," in board_text:
        from fastapi import FastAPI
        import prompt_snippets
        registered = FastAPI()
        prompt_snippets.register_library_routes(registered, lambda request: None)
        found.update((method, _normal_route(route.path))
                     for route in registered.routes if route.path.startswith("/api/prompt-library")
                     for method in route.methods)
    return found


def guide_route_problems(board_text: str, guide_text: str,
                         ui_only: frozenset[tuple[str, str]] = GUIDE_UI_ONLY) -> list[str]:
    routes = board_routes(board_text)
    table = {}
    for line in guide_text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) >= 3 and cells[0] in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            table[(cells[0], _normal_route(cells[1].strip("`")))] = line
    problems = [f"route not in the guide table: {method} {path}"
                for method, path in sorted(routes - set(table) - set(ui_only))]
    problems += [f"stale ui_only entry (no such route): {method} {path}"
                 for method, path in sorted(set(ui_only) - routes)]
    problems += [f"guide row for a route that does not exist: {method} {path}"
                 for method, path in sorted(set(table) - routes)]
    problems += [f"ui-only route not marked UI-only in the guide: {method} {path}"
                 for key, row in sorted(table.items()) if key in ui_only and "UI-only" not in row]
    return problems


def guide_enrollment_problems(canonical: Path, manifest: dict, guide_paths: list[Path]) -> list[tuple[str, str]]:
    """Check manifest, sync, and public classification through their authorities."""
    import observability_enroll
    from nightshift_contracts import payload_validation
    sync_path = canonical.parent / "nightshift-sync.py"
    if not sync_path.is_file():
        return []
    try:
        module_spec = importlib.util.spec_from_file_location("nightshift_sync_preflight", sync_path)
        if module_spec is None or module_spec.loader is None:
            raise ValueError("sync module unavailable")
        sync = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(sync)
        sync_paths = set(sync.CANONICAL_PROTOCOL_FILES)
    except (OSError, ValueError, ImportError) as error:
        return [("sync_enrollment", f"nightshift-sync.py: {error}")]
    manifest_paths = {str(item.get("path")) for item in payload_validation.release_entries(manifest)}
    problems = []
    for guide in guide_paths:
        relative = guide.relative_to(canonical).as_posix()
        install_path = ".nightshift/" + relative
        if relative not in manifest_paths:
            problems.append(("guide_manifest_enrollment", f"{relative} is absent from the managed manifest"))
        if relative not in sync_paths:
            problems.append(("guide_sync_enrollment", f"{relative} is absent from CANONICAL_PROTOCOL_FILES"))
        if observability_enroll.classify_path(install_path) != "managed_public_kit":
            problems.append(("guide_public_classification", f"{install_path} is not managed_public_kit"))
    return problems


def registry_guide_problems(skill_path: Path, guides_dir: Path) -> list[str]:
    import skill_tutorial
    problems = []
    for entry in skill_tutorial.load_registry(skill_path):
        guide = entry.get("guide")
        if guide is None:
            continue
        prefix = ".nightshift/guides/"
        if not isinstance(guide, str) or not guide.startswith(prefix):
            problems.append(f"{entry['name']}: guide must be an install path under {prefix}")
        elif not (guides_dir / guide[len(prefix):]).is_file():
            problems.append(f"{entry['name']}: guide file {guide} is not in canonical/guides/")
    return problems


def release_invariant_preflight(canonical: Path, manifest: dict, *, previous: dict | None = None,
                                profile: str = "canonical") -> dict[str, Any]:
    """Read-only canonical release checks, never installed admission or suite evidence."""
    if profile != "canonical":
        return {"applicable": False, "status": "not_applicable", "profile": profile, "reused": False}
    import stat
    import artifact_reachability
    import observability_enroll
    import skill_tutorial
    from nightshift_contracts import payload_validation
    import release_handoff

    canonical = canonical.resolve()
    findings = []
    inputs = {}
    def finding(rule, path, detail):
        findings.append({"rule": rule, "path": path, "detail": detail})
    def bind(path):
        relative = path.relative_to(canonical).as_posix()
        if path.is_file():
            data = path.read_bytes()
            inputs[relative] = {"sha256": hashlib.sha256(data).hexdigest(),
                                "mode": stat.S_IMODE(path.stat().st_mode)}
            return data
        inputs[relative] = None
        return None
    guides = canonical / "guides"
    guide_paths = sorted(guides.rglob("*.md"))
    for path in guide_paths:
        data = bind(path)
        if len(data) > GUIDE_MAX_BYTES:
            finding("guide_byte_cap", path.relative_to(canonical).as_posix(), f"{len(data)} bytes exceeds {GUIDE_MAX_BYTES}")
        for problem in guide_front_block_problems(data.decode("utf-8")):
            finding("guide_front_block", path.relative_to(canonical).as_posix(), problem)
    skill = canonical / "Skills/nightshift/SKILL.md"
    if bind(skill) is not None:
        try:
            for problem in registry_guide_problems(skill, guides):
                finding("guide_registration", "Skills/nightshift/SKILL.md", problem)
        except (ValueError, OSError) as error:
            finding("guide_registration", "Skills/nightshift/SKILL.md", str(error))
    elif any(str(row.get("path", "")).startswith("guides/") for row in manifest.get("files", [])):
        finding("guide_registration", "Skills/nightshift/SKILL.md", "managed guides require the commands registry")
    for rule, detail in guide_enrollment_problems(canonical, manifest, guide_paths):
        finding(rule, "guides", detail)
    board = canonical / "board.py"
    board_data = bind(board)
    board_guide = guides / "board-and-api.md"
    if board_data is not None and board_guide.is_file():
        try:
            for problem in guide_route_problems(board_data.decode("utf-8"), board_guide.read_text(encoding="utf-8")):
                finding("guide_route_contract", "guides/board-and-api.md", problem)
        except (ImportError, ValueError, OSError) as error:
            finding("guide_route_contract", "guides/board-and-api.md", str(error))
    specs, errors = _load_specs(canonical / "specs")
    for error in errors:
        finding("report_reachability", "specs", error)
    handoff_reachability = release_handoff.pending_handoff_reachability(canonical, manifest)
    for item in handoff_reachability:
        handoff = canonical / "release-handoffs" / item["path"]
        bind(handoff)
        if item["classification"] in {"stranded", "unresolved"}:
            finding("handoff_reachability", f"release-handoffs/{item['path']}", item["reason"])
    tracked = subprocess.run(["git", "-C", str(canonical), "ls-files", "-z", "--", "reports"], capture_output=True)
    tracked_paths = [p.decode("utf-8", "surrogateescape") for p in tracked.stdout.split(b"\0") if p] if tracked.returncode == 0 else None
    report_findings = artifact_reachability.sweep_reports_directory(canonical, specs, tracked_paths=tracked_paths)
    for path, problems in report_findings.items():
        for problem in problems:
            finding("report_reachability", path, problem)
    report_entries = []
    if (canonical / "reports").is_dir():
        report_entries = sorted(p.name for p in (canonical / "reports").iterdir()
                                if not p.name.startswith(".") and p.name not in artifact_reachability.REPORTS_EXCLUDED_NAMES)
        if tracked_paths is None and report_entries:
            finding("report_ownership", "reports", "Git index ownership unavailable")
    entries = payload_validation.release_entries(manifest)
    inventory = {"status": "not_present", "comparison_performed": False}
    record = canonical / RELEASE_INVENTORY_RECORD
    data = bind(record)
    if data is not None:
        try:
            saved = json.loads(data)
            if saved.get("spec") == "SPEC-229-006" and saved.get("scenario") == "LE2":
                observed = saved.get("stable", {}).get("manifest_files_checked")
                expected = len(entries)  # validate_install's authoritative installed payload inventory count
                inventory = {"status": "compatible" if type(observed) is int and observed == expected else "stale",
                             "comparison_performed": True, "observed": observed, "expected": expected,
                             "admission_proved": False}
                if inventory["status"] == "stale":
                    finding("saved_inventory", RELEASE_INVENTORY_RECORD, f"stable.manifest_files_checked={observed}; sealed inventory={expected}")
            else:
                inventory = {"status": "unrelated", "comparison_performed": False, "admission_proved": False}
        except (ValueError, AttributeError, TypeError) as error:
            finding("saved_inventory", RELEASE_INVENTORY_RECORD, f"unreadable selected record: {error}")
    identity = {"schema_version": 1, "inputs": inputs, "spec_ids": sorted(specs),
                "report_entries": report_entries, "tracked_reports": sorted(tracked_paths or []),
                "sealed_inventory": sorted((row["path"], bool(row.get("executable"))) for row in entries),
                "handoff_reachability": handoff_reachability,
                "policy": {
                    **{Path(module.__file__).name: hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()
                       for module in (artifact_reachability, observability_enroll, skill_tutorial)},
                    "nightshift-sync.py": (
                        hashlib.sha256((canonical.parent / "nightshift-sync.py").read_bytes()).hexdigest()
                        if (canonical.parent / "nightshift-sync.py").is_file() else None
                    ),
                },
                "producer_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"applicable": True, "profile": "canonical", "ok": not findings, "findings": findings,
            "identity_digest": digest, "identity": identity, "inventory": inventory,
            "checks_executed": True, "reuse_scope": "validated unchanged success lineage; no native suite evidence",
            "reused": bool(not findings and previous and previous.get("ok") is True and previous.get("identity_digest") == digest)}

try:
    import yaml
except ImportError:  # pragma: no cover
    print("Error: PyYAML required.", file=sys.stderr)
    sys.exit(2)

from execution_context import (
    KitRootError,
    PROJECTION_SCHEMA_VERSION,
    _ADMISSION_VALUES,
    _GIT_OBJECT_ID_RE,
    _INVOCATION_ID_RE,
    _SHA256_RE,
    _SPEC_ID_RE,
    _SUITE_ENVIRONMENT_PROBE,
    _SUITE_MATERIALIZER_CONTROLLER,
    _SUITE_NATIVE_ENVIRONMENT_PROBE,
    _SUITE_RESOLUTION_PROBE,
    _TIMESTAMP_RE,
    _bool_or_none,
    _check_suite_resolution_anchor,
    _count_or_none,
    _pattern_or_none,
    _resolved_suite_runtime,
    _simple_suite_command,
    _suite_executable,
    _suite_native_runtime,
    _suite_resolution_anchor,
    _suite_resolution_identity,
    _uv_dependency_command,
    load_commands,
    materialize_suite_environment,
    resolve_kit_root,
    sanitized_preflight_projection,
    suite_environment_preflight,
    suite_environment_public,
)

try:
    from spec_frontmatter import FrontmatterError, parse_spec_file
except ImportError:  # pragma: no cover
    FrontmatterError = ValueError  # type: ignore[assignment]
    parse_spec_file = None  # type: ignore[assignment]

try:
    import validate_install
except ImportError:  # pragma: no cover
    validate_install = None  # type: ignore[assignment]

try:
    import managed_payload_provenance
except ImportError:  # pragma: no cover
    managed_payload_provenance = None  # type: ignore[assignment]

try:
    import worktree_paths
except ImportError:  # pragma: no cover
    worktree_paths = None  # type: ignore[assignment]

try:
    import lifecycle
    import validate_specs
except ImportError:  # pragma: no cover
    lifecycle = None  # type: ignore[assignment]
    validate_specs = None  # type: ignore[assignment]


RUNNABLE_STATUSES = frozenset({"ready", "in_progress", "active"})
BLOCKING_COMMANDS = frozenset({"build", "test"})
COMMAND_KEYS = ("build", "test", "lint", "type_check", "format")


def _git_path(repo: Path, name: str) -> Path | None:
    """Resolve a git path, respecting core.hooksPath when configured."""
    code, output = _run(f"git rev-parse --git-path {name}", repo)
    if code != 0 or not output.strip():
        return None
    path = Path(output.strip())
    return path if path.is_absolute() else repo / path


def _scope_applies(repo: Path, registry_path: Path) -> bool:
    """Return whether this checkout is explicitly registered as protected.

    A guard is deliberately optional in ordinary clones and linked run worktrees.
    The protected-worktrees registry is the existing explicit opt-in for the Argo
    Home primary checkout, so a missing hook is actionable only there.
    """
    if not registry_path.is_file():
        return False
    checkout = str(repo.resolve()).rstrip("/")
    for line in registry_path.read_text(encoding="utf-8").splitlines():
        candidate = line.strip()
        if candidate and not candidate.startswith("#") and candidate.rstrip("/") == checkout:
            return True
    return False


def check_guard_liveness(repo: Path, registry_path: Path) -> list[str]:
    """Return actionable warnings for unwired guards, without changing git state.

    Guard definitions live entirely in ``hooks/guard-registry.yaml``.  The checker
    only understands the generic fields shared by every entry, so another guard is
    registered by data alone.  Registries are opt-in per protected checkout: no
    registry entry for a checkout means silence, not an attempted installation.
    """
    if not registry_path.is_file():
        return []
    try:
        raw = yaml.safe_load(registry_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        return [f"Git guard liveness registry is unreadable ({registry_path}): {exc}"]
    guards = raw.get("guards", []) if isinstance(raw, dict) else []
    if not isinstance(guards, list):
        return [f"Git guard liveness registry has invalid guards data: {registry_path}"]

    hooks_dir = _git_path(repo, "hooks")
    if hooks_dir is None:
        return []
    warnings: list[str] = []
    for guard in guards:
        if not isinstance(guard, dict):
            continue
        # Activated guards are checked by their configuration-aware health
        # probe below. They must not warn in projects that did not opt in.
        if guard.get("activation") == "terminal_outcomes":
            continue
        name = str(guard.get("name", "unnamed guard"))
        scope = guard.get("scope_registry")
        if isinstance(scope, str) and scope and not _scope_applies(repo, repo / scope):
            continue
        hook_name = guard.get("hook")
        marker = guard.get("marker")
        installer = str(guard.get("installer", "the documented guard installer"))
        if not isinstance(hook_name, str) or not isinstance(marker, str):
            warnings.append(f"Git guard registry entry {name!r} is invalid; inspect {registry_path}.")
            continue
        stub = hooks_dir / hook_name
        remedy = f"Reinstall with: sh {installer}"
        if not stub.is_file():
            warnings.append(f"Git guard {name!r}: hook stub absent at {stub}. {remedy}")
            continue
        if not stub.stat().st_mode & 0o111:
            warnings.append(f"Git guard {name!r}: hook stub is not executable at {stub}. {remedy}")
            continue
        if marker not in stub.read_text(encoding="utf-8", errors="replace"):
            warnings.append(f"Git guard {name!r}: hook stub at {stub} does not wire marker {marker!r}. {remedy}")
            continue

        candidates = guard.get("target_candidates", [])
        if not isinstance(candidates, list) or not all(isinstance(item, str) for item in candidates):
            warnings.append(f"Git guard registry entry {name!r} has invalid target_candidates. {remedy}")
            continue
        targets = [repo / item for item in candidates]
        existing = [target for target in targets if target.is_file()]
        mode = guard.get("target_mode", "executable")
        if not existing:
            warnings.append(f"Git guard {name!r}: target script missing ({', '.join(map(str, targets))}). {remedy}")
        elif mode == "executable" and not any(target.stat().st_mode & 0o111 for target in existing):
            warnings.append(f"Git guard {name!r}: target script is not executable ({', '.join(map(str, existing))}). {remedy}")
    return warnings


def check_terminal_outcome_guard(repo: Path, config_path: Path) -> list[str]:
    """Report a configured-but-unwired SPEC-224 boundary as installation health."""
    commands = load_commands(config_path)  # validates the shared YAML stream shape first
    del commands
    try:
        config_documents = list(yaml.safe_load_all(config_path.read_text(encoding="utf-8"))) if config_path.is_file() else []
    except yaml.YAMLError:
        return ["Terminal outcome record guard: configuration is unreadable."]
    config: dict[str, Any] = {}
    for document in config_documents:
        if isinstance(document, dict):
            config.update(document)
    outcome_config = config.get("terminal_outcomes", {})
    if not isinstance(outcome_config, dict) or not outcome_config.get("enabled", False):
        return []
    hooks_dir = _git_path(repo, "hooks")
    if hooks_dir is None:
        return ["Terminal outcome record guard: Git hooks path is unavailable."]
    hook = hooks_dir / "commit-msg"
    if not hook.is_file() or "# SPEC-224 terminal-outcome-record" not in hook.read_text(encoding="utf-8", errors="replace"):
        return ["Terminal outcome record guard: configured enforcement is not wired into commit-msg; reinstall the canonical hook."]
    if not (repo / ".nightshift" / "terminal_outcomes.py").is_file():
        return ["Terminal outcome record guard: configured enforcement helper is missing; reinstall the canonical payload."]
    return []


def _run(cmd: str, cwd: Path, timeout: int | None = None) -> tuple[int, str]:
    """Run a shell command and return (exit_code, combined_output)."""
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout if timeout and timeout > 0 else None,
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT"
    except OSError as exc:
        return 127, str(exc)


def _repository_head(repo: Path) -> str | None:
    """Return the exact commit checked out at *repo*, or None when unavailable."""
    code, output = _run("git rev-parse --verify HEAD^{commit}", repo)
    head = output.strip()
    return head if code == 0 and _GIT_OBJECT_ID_RE.fullmatch(head) else None


def _git_status(repo: Path) -> dict[str, Any]:
    code, out = _run("git status --porcelain --untracked-files=all", repo)
    paths = [line for line in out.splitlines() if line.strip()]
    return {
        "clean": code == 0 and not paths,
        "exit": code,
        "dirty_paths": paths,
    }


def _load_specs(specs_dir: Path) -> tuple[dict[str, dict[str, Any]], list[str]]:
    specs: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    if parse_spec_file is None:
        return specs, ["spec_frontmatter.py is unavailable"]
    for path in sorted(specs_dir.glob("*.md")):
        if path.name.startswith("_"):
            continue  # Same corpus boundary as validate_specs; templates are not specs.
        try:
            parsed = parse_spec_file(path)
        except FrontmatterError as exc:
            errors.append(f"{path}: {exc}")
            continue
        spec_id = parsed.frontmatter.get("id")
        if isinstance(spec_id, str) and spec_id:
            specs[spec_id] = {"path": path, "frontmatter": parsed.frontmatter}
    return specs, errors


def _dependency_state(spec: dict[str, Any], specs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    after = spec.get("after", [])
    if after is None:
        after = []
    if not isinstance(after, list):
        after = [after]

    required = []
    unresolved = []
    for dep_id in [str(item) for item in after]:
        dep = specs.get(dep_id)
        status = dep["frontmatter"].get("status") if dep else None
        ok = status == "done"
        item = {
            "id": dep_id,
            "status": status,
            "path": str(dep["path"]) if dep else None,
            "ok": ok,
        }
        required.append(item)
        if not ok:
            unresolved.append(item)
    return {"ok": not unresolved, "required": required, "unresolved": unresolved}


def _suite_test_state(commands: dict[str, Any], repo: Path) -> dict[str, Any] | None:
    """SPEC-NS-KIT-348: list-form commands.test (or a declared test_build).

    None for a string commands.test, which keeps the unchanged path below.
    """
    import run_validation as suite_commands
    try:
        plan = suite_commands.plan_for(commands)
    except suite_commands.TestSuitesError as error:
        return {"cmd": None, "exit": None, "skipped": False, "blocking": True,
                "error": f"commands.test is invalid: {error}"}
    if plan is None:
        return None
    outcome = suite_commands.run_plan(plan, suite_commands.shell_runner(repo))
    failures = outcome.failures
    first = failures[0] if failures else None
    return {
        "cmd": plan.display(),
        "exit": 0 if first is None else (124 if first.timed_out else first.exit if first.exit is not None else 127),
        "skipped": False,
        "blocking": True,
        "output_tail": "\n".join(f"[{row.step.name}] {row.output[-1000:]}"
                                  for row in ([outcome.build] if outcome.build else []) + list(outcome.suites))[-4000:],
        "suites": outcome.to_dict(),
        **({"error": outcome.failure_message()} if first is not None else {}),
    }


def _command_state(commands: dict[str, Any], repo: Path) -> dict[str, Any]:
    results: dict[str, Any] = {}
    timeout = commands.get("test_timeout_s", 300)
    for key in COMMAND_KEYS:
        if key == "test":
            suite_state = _suite_test_state(commands, repo)
            if suite_state is not None:
                results[key] = suite_state
                continue
        cmd = str(commands.get(key, "") or "").strip()
        blocking = key in BLOCKING_COMMANDS
        if not cmd:
            results[key] = {
                "cmd": None,
                "exit": None,
                "skipped": True,
                "blocking": blocking,
            }
            continue
        code, output = _run(cmd, repo, timeout if key == "test" else None)
        results[key] = {
            "cmd": cmd,
            "exit": code,
            "skipped": False,
            "blocking": blocking,
            "output_tail": output[-4000:],
        }
    return results


def _kit_root_denial_result(spec_id: str, repo: Path, reason: str) -> dict[str, Any]:
    """Blocking denial result when no Nightshift kit root resolves (R3/AC3).

    Matches the shape of other preflight results: no successful admission is
    ever minted, and the failure carries a controlled, deterministic reason.
    """
    return {
        "schema_version": 1,
        "spec_id": spec_id,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo": str(repo),
        "checks": {
            "kit_root": {"resolved": False, "reason": reason},
            "install_admission": {"ok": False, "reason": reason, "admission": "deny"},
        },
        "blocking_failures": [reason],
        "warnings": [],
        "ok": False,
    }


def run_install_admission(
    spec_id: str | None,
    *,
    install_root: Path | None = None,
    invocation_kind: str = "preflight",
    run_id: str | None = None,
) -> dict[str, Any]:
    """SPEC-229 admission gate: the first executable action of every preflight run.

    Runs installation/integration validation before any Git status read, spec
    load, or configured command. There is no manual fallback: a missing or
    unexecutable validator, or a non-allow result, is itself a blocking
    preflight failure — it does not fall through to the checks below.
    """
    install_root = (install_root or Path(__file__).resolve().parent).resolve()
    profile = "canonical" if install_root.name == "canonical" else "installed"
    validator_path = install_root / "validate_install.py"
    if validate_install is None or not validator_path.is_file():
        return {
            "ok": False,
            "reason": "validate_install.py is unavailable; installation admission cannot run.",
            "admission": "indeterminate",
        }
    try:
        ctx, _findings, _config, config_sha = validate_install.run_validation(
            install_root, profile, invocation_kind, spec_id
        )
        artifact = validate_install.build_artifact(ctx, config_sha)
        invocation_id = str(artifact["invocation_id"])
        dest, digest, art_inv = validate_install._atomic_write_artifact(ctx.install, artifact)
        ctx.add(art_inv)
        artifact = validate_install.build_artifact(ctx, config_sha, invocation_id=invocation_id)
        admission = artifact["admission"] if dest is not None else "indeterminate"
    except Exception as exc:  # noqa: BLE001 - any internal failure denies, never crashes preflight
        return {
            "ok": False,
            "reason": f"validate_install.py raised {exc.__class__.__name__}; treated as indeterminate.",
            "admission": "indeterminate",
        }
    receipt_path = None
    receipt_sha256 = None
    if admission == "allow":
        if managed_payload_provenance is None or dest is None or digest is None:
            return {
                "ok": False,
                "reason": "Managed-payload integrity receipt could not be created; treated as indeterminate.",
                "admission": "indeterminate",
            }
        try:
            receipt_path, receipt_sha256 = managed_payload_provenance.write_integrity_receipt(
                ctx.install,
                spec_id=spec_id or "unselected",
                invocation_id=invocation_id,
                run_id=run_id,
                admitted_artifact_sha256=digest,
            )
        except Exception as exc:  # noqa: BLE001 - receipt failure denies admission
            return {
                "ok": False,
                "reason": f"Managed-payload integrity receipt failed ({exc.__class__.__name__}); treated as indeterminate.",
                "admission": "indeterminate",
            }
    return {
        "ok": admission == "allow",
        "reason": None if admission == "allow" else f"Installation admission gate result: {admission}.",
        "admission": admission,
        "artifact_path": str(dest.relative_to(install_root)) if dest else None,
        "artifact_sha256": digest,
        "integrity_receipt_path": receipt_path,
        "integrity_receipt_sha256": receipt_sha256,
        "integrity_run_id": run_id or invocation_id,
        "coverage": artifact.get("coverage"),
    }


def run_preflight(spec_id: str, repo: Path, specs_dir: Path, config_path: Path) -> dict[str, Any]:
    """Return the preflight result mapping. Writing the artifact is handled by main."""
    repo = repo.resolve()
    specs_dir = specs_dir if specs_dir.is_absolute() else repo / specs_dir
    config_path = config_path if config_path.is_absolute() else repo / config_path

    result: dict[str, Any] = {
        "schema_version": 1,
        "spec_id": spec_id,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo": str(repo),
        # SPEC-390-002: the commit this run executed against, so a retained
        # result can be bound to an exact candidate instead of an author's claim.
        "repository_head": _repository_head(repo),
        "checks": {},
        "blocking_failures": [],
        "warnings": [],
    }

    install_admission = run_install_admission(spec_id, install_root=config_path.parent)
    result["checks"]["install_admission"] = install_admission
    if not install_admission["ok"]:
        result["blocking_failures"].append(
            install_admission["reason"] or "Installation admission gate denied this start."
        )
        # No manual fallback (R5): installation admission failure stops the
        # path here. Spec/dependency/baseline checks below never run, and no
        # project command is executed.
        result["ok"] = False
        return result

    git = _git_status(repo)
    result["checks"]["git"] = git
    if not git["clean"]:
        result["blocking_failures"].append("Git working tree is dirty; commit, stash, or move unrelated changes first.")

    guard_registry = Path(__file__).with_name("hooks") / "guard-registry.yaml"
    guard_warnings = check_guard_liveness(repo, guard_registry)
    terminal_guard_failures = check_terminal_outcome_guard(repo, config_path)
    guard_warnings.extend(terminal_guard_failures)
    result["checks"]["git_guards"] = {"registry": str(guard_registry), "warnings": guard_warnings}
    result["warnings"].extend(guard_warnings)
    result["blocking_failures"].extend(terminal_guard_failures)

    specs, spec_errors = _load_specs(specs_dir)
    if spec_errors:
        result["warnings"].extend(spec_errors)

    entry = specs.get(spec_id)
    if not entry:
        result["checks"]["spec"] = {"found": False, "runnable": False}
        result["checks"]["dependencies"] = {"ok": False, "required": [], "unresolved": []}
        result["blocking_failures"].append(f"Spec {spec_id} was not found in {specs_dir}.")
    else:
        frontmatter = entry["frontmatter"]
        status = frontmatter.get("status")
        runnable = status in RUNNABLE_STATUSES
        result["checks"]["spec"] = {
            "found": True,
            "path": str(entry["path"]),
            "status": status,
            "runnable": runnable,
        }
        if not runnable:
            allowed = ", ".join(sorted(RUNNABLE_STATUSES))
            result["blocking_failures"].append(
                f"Spec {spec_id} has status {status!r}; expected one of: {allowed}."
            )

        if status in {"ready", "in_progress"}:
            cross = dependency_registry.start_gate(specs_dir, frontmatter)
            result["checks"]["cross_project_dependencies"] = cross
            result["blocking_failures"].extend(reason["message"] for reason in cross["reasons"])

        deps = _dependency_state(frontmatter, specs)
        result["checks"]["dependencies"] = deps
        if not deps["ok"]:
            unresolved = ", ".join(
                f"{item['id']} ({item['status'] or 'missing'})" for item in deps["unresolved"]
            )
            result["blocking_failures"].append(f"Unresolved after: dependencies: {unresolved}.")

        # SPEC-419: the sequential run route applies the same project spec_metadata policy
        # (version first) as promotion and parallel dispatch; an invalid policy refuses too.
        if status in {"planned", "ready", "in_progress"}:
            try:
                from spec_frontmatter import load_spec_metadata_policy, spec_metadata_problems
                metadata_problems = spec_metadata_problems(frontmatter, load_spec_metadata_policy(config_path))
            except ImportError:  # pragma: no cover - a kit without the shared policy reader
                metadata_problems = ["spec_metadata_validation_unavailable: sync the managed spec_frontmatter.py"]
            result["checks"]["spec_metadata"] = {"ok": not metadata_problems, "problems": metadata_problems}
            result["blocking_failures"].extend(metadata_problems)

        # SPEC-358 R6: route planned/ready/in_progress preflight through the
        # same '## State rationale' static rules as the CLI validator and the
        # pre-commit hook, instead of a second independent check. An unavailable
        # validator refuses admission with a repair instruction.
        if validate_specs is not None:
            try:
                spec_path = Path(entry["path"])
                body = spec_path.read_text(encoding="utf-8").split("\n---\n", 1)[-1]
                state_findings = validate_specs.validate_state_rationale_admission(
                    frontmatter, body, spec_path,
                )
            except Exception as exc:
                state_findings = [f"state_rationale_validation_unavailable: {exc}; repair the managed validator"]
            fatal = [f for f in state_findings if not f.startswith("WARNING: ")]
            result["checks"]["state_rationale"] = {"findings": state_findings}
            if fatal:
                result["blocking_failures"].extend(fatal)
            result["warnings"].extend(f for f in state_findings if f.startswith("WARNING: "))
        else:
            result["blocking_failures"].append("state_rationale_validation_unavailable: sync the managed validator")

    commands = load_commands(config_path)
    # SPEC-NS-KIT-162: canonical packaging is checked before any configured
    # command. Installed copies have their separate admission contract.
    if config_path.parent.resolve() == repo / "canonical":
        try:
            import release
            final_manifest = release.check_final_manifest(config_path.parent)
        except (ImportError, OSError, ValueError) as exc:
            final_manifest = {"ok": False, "errors": [f"final manifest check unavailable: {exc}"],
                              "affected_paths": []}
        result["checks"]["final_manifest"] = final_manifest
        if not final_manifest["ok"]:
            result["blocking_failures"].extend(final_manifest["errors"])
            result["ok"] = False
            return result

    command_results = _command_state(commands, repo)
    result["checks"]["commands"] = command_results
    if command_results["test"]["skipped"]:
        declared = commands.get("test_not_applicable")
        reason = declared.strip() if isinstance(declared, str) else ""
        if reason:
            result["warnings"].append(
                f"commands.test_not_applicable declared: {reason}; no test command run."
            )
        else:
            result["blocking_failures"].append("commands.test is not configured; baseline test gate cannot run.")
    for key, item in command_results.items():
        if item["skipped"]:
            if not item["blocking"]:
                result["warnings"].append(f"commands.{key} is not configured; skipped.")
            continue
        if item["exit"] != 0:
            message = item.get("error") or f"commands.{key} exited {item['exit']}."
            if item["blocking"]:
                result["blocking_failures"].append(message)
            else:
                result["warnings"].append(message)

    result["ok"] = not result["blocking_failures"]
    return result


PREFLIGHT_DIGEST_DIR = Path("_wip") / "preflight-digests"


def write_preflight_digest_record(
    metrics_dir: Path, spec_id: str, repository_head: str | None, body: bytes,
) -> Path | None:
    """Record the retained result's SHA-256 out of band (SPEC-390-002-002 R1).

    The record lives under ``<metrics_dir>/_wip/`` (untracked, parent-private),
    never in the spec, a report or any committed file, so the digest stays an
    out-of-band reference. Nothing is written when the head is unknown.
    """
    if not repository_head:
        return None
    record_dir = metrics_dir / PREFLIGHT_DIGEST_DIR
    record_dir.mkdir(parents=True, exist_ok=True)
    record = record_dir / f"{spec_id}.json"
    record.write_text(
        json.dumps(
            {
                "spec_id": spec_id,
                "repository_head": repository_head,
                "result_sha256": hashlib.sha256(body).hexdigest(),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Nightshift Step 1 preflight checks.")
    parser.add_argument("--spec-id", required=True)
    parser.add_argument("--repo", default=".", type=Path)
    parser.add_argument("--specs-dir", default=None, type=Path)
    parser.add_argument("--config", default=None, type=Path)
    parser.add_argument("--metrics-dir", default=None, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    repo = args.repo.resolve()

    # R1/R2: resolve the supported kit-root layout (canonical/ or .nightshift/)
    # only for whichever paths the caller did not explicitly override. An
    # explicit --specs-dir/--config/--metrics-dir always wins, unchanged from
    # prior behavior.
    kit_root: Path | None = None
    kit_root_error: str | None = None
    if args.specs_dir is None or args.config is None or args.metrics_dir is None:
        try:
            kit_root = resolve_kit_root(repo)
        except KitRootError as exc:
            kit_root_error = str(exc)

    if kit_root_error is not None:
        # R3: fail closed, no manual fallback — mints no admission result.
        result = _kit_root_denial_result(args.spec_id, repo, kit_root_error)
    else:
        specs_dir = args.specs_dir if args.specs_dir is not None else kit_root / "specs"
        config_path = args.config if args.config is not None else kit_root / "config.yaml"
        result = run_preflight(args.spec_id, repo, specs_dir, config_path)

    if args.dry_run:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result["ok"] else 1

    if args.metrics_dir is not None:
        metrics_dir = args.metrics_dir if args.metrics_dir.is_absolute() else repo / args.metrics_dir
    elif kit_root is not None:
        metrics_dir = kit_root / "metrics"
    else:
        metrics_dir = repo / ".nightshift" / "metrics"
    metrics_dir.mkdir(parents=True, exist_ok=True)
    out = metrics_dir / f"{args.spec_id}.preflight.json"
    result["artifact_path"] = str(out)
    body = (json.dumps(result, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    out.write_bytes(body)
    write_preflight_digest_record(metrics_dir, args.spec_id, result.get("repository_head"), body)

    if result["ok"]:
        print(f"Wrote {out} (preflight ok)")
    else:
        print(f"Wrote {out} (preflight failed)", file=sys.stderr)
        for failure in result["blocking_failures"]:
            print(f"- {failure}", file=sys.stderr)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())


